"""Acceptance tests for ``workro split`` via a read-only local Orca worker."""
from __future__ import annotations

import contextlib, io, json, os, stat, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

from tests.cli_harness import write_synthetic_repo_policy
from tests.test_s9_intake_split import _FIXTURE_FILES, _git_env, _task
from workro import cli, exec_local, host_reservations, split_worker

_DECISION = {"placement": "local", "lane_id": "local-split", "agent": "agy", "model": "synth-model", "effort": "high"}
_FAKE_ORCA = """#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
ROOT, CFG, args = Path({root!r}), Path({cfg!r}), sys.argv[1:]
ctrl, st_p, reg_p = json.loads((ROOT / "orca-ctrl.json").read_text()), ROOT / "orca-state.json", CFG / "host-reservations.json"
st = json.loads(st_p.read_text()) if st_p.exists() else {{"n": 0, "d": {{}}}}
seat = bool(json.loads(reg_p.read_text()).get("entries")) if reg_p.exists() else False
with (ROOT / "orca-log.jsonl").open("a") as fh: fh.write(json.dumps({{"argv": args, "seat": seat}}) + "\\n")
flag, sub = (lambda k: args[args.index(k) + 1] if k in args else None), tuple(args[:2])
if sub == ("orchestration", "worker-start"):
    st["n"] += 1; n = st["n"]; did, term = f"ctx_split_{{n}}", f"term_split_{{n}}"
    rp = Path(re.search(r"^Write the plan JSON reply to: (.+)$", Path(flag("--spec-file")).read_text(), re.M).group(1).strip())
    mode = ctrl.get("mode", "ok")
    if mode in ("ok", "recover", "close_fail"): rp.write_text(json.dumps(ctrl["plan"]))
    elif mode == "deep": rp.write_text("[" * 10000 + "0" + "]" * 10000)
    elif mode == "bad_json": rp.write_text("not json")
    elif mode == "too_large": rp.write_bytes(b"x" * (1024 * 1024 + 1))
    elif mode == "symlink": t = ROOT / "sym-t.json"; t.write_text(json.dumps(ctrl["plan"])); os.symlink(t, rp)
    s, l, o = ("running", "live", "succeeded") if mode == "timeout" else (("failed", "exited", "failed") if mode == "worker_fail" else ("succeeded", "exited", "succeeded"))
    st["d"][did] = {{"state": s, "liveness": l, "outcome": o, "term": term}}; st.setdefault("terms", {{}})[term] = did; st_p.write_text(json.dumps(st))
    print(f"dispatchId={{did}} taskId=t_{{n}} runId=r_{{n}} state=ready agent={{flag('--agent')}} model={{flag('--model')}} terminal={{term}} workspace=proj_1::/tmp/wt")
    if mode == "recover": sys.exit(1)
elif sub == ("orchestration", "worker-show"):
    did = flag("--dispatch"); d = st["d"][did]
    if ctrl["mode"] == "recover":
        d["poll"] = d.get("poll", 0) + 1
        st_p.write_text(json.dumps(st))
        if d["poll"] == 1: sys.exit(1)
        if d["poll"] == 2: d.update(state="running", liveness="live")
        else: d.update(state="completed", liveness="exited")
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "runId": "r_1", "taskId": "t_1", "state": d["state"], "liveness": d["liveness"], "terminal": d["term"], "stage": "settled"}}}}))
elif sub == ("orchestration", "inbox"):
    print(json.dumps({{"ok": True, "result": {{"messages": [{{"type": "worker_done", "payload": {{"dispatchId": k, "taskId": "t_1", "outcome": v["outcome"]}}}} for k, v in st["d"].items()]}}}}))
elif sub == ("orchestration", "worker-stop"):
    (st["d"][flag("--dispatch")].update(state="stopped", liveness="exited"), st_p.write_text(json.dumps(st))) if ctrl.get("stop_confirms", True) else sys.exit(1)
elif sub == ("orchestration", "worker-release"):
    d = st["d"][flag("--dispatch")]; d["released"] = True; st.get("terms", {{}}).pop(d["term"], None); st_p.write_text(json.dumps(st))
elif sub == ("terminal", "close"):
    if ctrl["mode"] == "close_fail": sys.exit(1)
    term = flag("--terminal")
    if term not in st.get("terms", {{}}):
        print(json.dumps({{"ok": False, "error": {{"code": "terminal_handle_stale"}}}})); sys.exit(1)
    d = st["d"].get(st["terms"][term])
    print(json.dumps({{"ok": True, "result": {{"close": {{"handle": d["term"], "ptyKilled": True}}}}}})) if d and d["liveness"] == "exited" else sys.exit(1)
else: sys.exit(2)
"""

class _SimulatedKill(BaseException): pass
class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float: return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.now += sec

class SplitWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s1b-"); self.addCleanup(tmp.cleanup); self.root = Path(os.path.realpath(tmp.name))
        self.repo, self.cfg, self.state, home = self.root / "repo", self.root / "cfg", self.root / "state", self.root / "home"
        home.mkdir(); self.cfg.mkdir(); env = _git_env(str(home))
        git = lambda *a: subprocess.run(["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *a], env=env, check=True, capture_output=True, text=True).stdout
        git("init", "-q", str(self.repo))
        for rel, body in _FIXTURE_FILES.items(): p = self.repo / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(_FIXTURE_FILES)); git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base, self.orca = git("-C", str(self.repo), "rev-parse", "HEAD").strip(), self.root / "fake-orca"
        self.orca.write_text(_FAKE_ORCA.format(root=str(self.root), cfg=str(self.cfg)), encoding="utf-8"); os.chmod(self.orca, os.stat(self.orca).st_mode | stat.S_IXUSR)
        write_synthetic_repo_policy(self.cfg, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        (self.cfg / "limits.json").write_text('{"local_workers":[1,1]}', encoding="utf-8")
        (self.cfg / "local-exec.json").write_text(json.dumps({"entries": {"orca_cmd": str(self.orca)}, "repos": {"example/repo": str(self.repo)},
            "repo_selectors": {"example/repo": "id:proj_synth_1"}, "worktree_selectors": {"example/repo": "new-child"}, "agents": {"agy": "antigravity"}}), encoding="utf-8")
        self.plan = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]), _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"])]}; self._set_orca("ok")
        p = mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)}); p.start(); self.addCleanup(p.stop)

    def _set_orca(self, mode: str, *, stop_confirms: bool = True, plan: dict | None = None) -> None:
        (self.root / "orca-ctrl.json").write_text(json.dumps({"mode": mode, "stop_confirms": stop_confirms, "plan": plan or self.plan}), encoding="utf-8")
    def _case(self, tag: str) -> tuple[Path, Path]:
        g = self.root / f"g-{tag}.md"; g.write_text(f"# Goal {tag}\n\nUpdate alpha and beta.\n", encoding="utf-8"); return g, self.root / f"o-{tag}"
    def _log(self) -> list[dict]: p = self.root / "orca-log.jsonl"; return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []
    def _starts(self) -> list[dict]: return [e for e in self._log() if e["argv"][:2] == ["orchestration", "worker-start"]]
    def _kind(self, out: str) -> str: return json.loads(out.splitlines()[-1])["kind"]
    def _clock_src(self, clock=None, *, poll_s=2.0, sleep=None, on_stage=None):
        clock = clock or _FakeClock()
        return split_worker.worker_reply_source(self.state, timeout_s=60.0, poll_s=poll_s, clock=clock,
                                               sleep=sleep or clock.sleep, on_stage=on_stage)
    def _seats(self):
        return host_reservations.counts("local", config_dir=self.cfg, runner=lambda *args, **kwargs: (1, ""))
    def _entries(self):
        # Read before counts() can reconcile an unreleased reservation away.
        return json.loads(host_reservations.registry_path(self.cfg).read_bytes())["entries"]
    def _occupy_seat(self):
        result = host_reservations.reserve("local", "local", "occupied", 1, self.state, config_dir=self.cfg)
        self.assertEqual(result, (True, None))
    def _run(self, g: Path, out_d: Path, *, route_fn=None, reply_source=None, extra=()):
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(g), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(out_d), "--repo-id", "example/repo"]
        kw = {"split_route_fn": route_fn or (lambda _n: dict(_DECISION)), **({} if reply_source is None else {"split_reply_source": reply_source})}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err): code = cli.main([*argv, *extra], **kw)
        return code, out.getvalue(), err.getvalue()

    def test_one_goal_starts_once_takes_and_frees_seat_and_writes_specs(self) -> None:
        g, out_d = self._case("one"); code, _, err = self._run(g, out_d); self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p.name for p in out_d.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        starts = self._starts(); self.assertEqual((len(starts), starts[0]["seat"]), (1, True)); argv = starts[0]["argv"]
        for k, v in (("--base-branch", self.base), ("--model", "synth-model"), ("--effort", "high"), ("--repo", "id:proj_synth_1"), ("--agent", "antigravity"), ("--worktree", "new-child"), ("--setup", "skip")): self.assertEqual(argv[argv.index(k) + 1], v)
        spec = Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("Read only, no commit, no push", spec); self.assertIn(str(self.state), spec); self.assertEqual(self._seats(), {})
        subs = [e["argv"][:2] for e in self._log()]
        self.assertIn(["orchestration", "worker-release"], subs)
        self.assertIn(["terminal", "close"], subs)
        self.assertLess(subs.index(["orchestration", "worker-release"]), subs.index(["terminal", "close"]))
        self.assertEqual(json.loads((self.root / "orca-state.json").read_text(encoding="utf-8"))["terms"], {})

    def test_missing_worktree_entry_starts_once_with_default_mode(self) -> None:
        path = self.cfg / "local-exec.json"; doc = json.loads(path.read_text(encoding="utf-8"))
        for tag, selectors in (("absent", None), ("other", {"example/other": "new-child"})):
            with self.subTest(tag=tag):
                doc.pop("worktree_selectors", None); doc.update({} if selectors is None else {"worktree_selectors": selectors})
                path.write_text(json.dumps(doc), encoding="utf-8"); before = len(self._starts()); g, out_d = self._case(tag)
                code, _, err = self._run(g, out_d); self.assertEqual((code, len(self._starts()), self._seats()), (0, before + 1, {}), err)
                argv = self._starts()[-1]["argv"]; self.assertEqual(argv[argv.index("--worktree") + 1], "new-top-level")

    def test_kill_at_three_points_never_makes_a_second_start(self) -> None:
        for stage in ("intent", "dispatched", "reply"):
            with self.subTest(stage=stage):
                g, out_d, seen = *self._case(stage), []
                with self.assertRaises(_SimulatedKill): self._run(g, out_d, reply_source=split_worker.worker_reply_source(self.state, on_stage=lambda s, wd, t=stage: (seen.append(wd), (_ for _ in ()).throw(_SimulatedKill(s))) if s == t else None))
                if stage == "dispatched": self.assertEqual(self._seats(), {"local": {"local": 1}})
                before, log_before = len(self._starts()), len(self._log()); code, out, err = self._run(g, out_d); self.assertEqual(len(self._starts()), before if stage != "intent" else before + 1)
                if stage == "intent":
                    self.assertEqual((code, sorted(p.name for p in out_d.iterdir()), self._seats()), (0, ["alpha.json", "alpha.md", "beta.json", "beta.md"], {}), err)
                else:
                    self.assertEqual((code, sorted(p.name for p in out_d.iterdir()), self._seats()), (0, ["alpha.json", "alpha.md", "beta.json", "beta.md"], {}), err)
                    if stage == "reply": self.assertEqual(len(self._log()), log_before)

    def test_runner_kill_on_worker_start_leaves_unknown_without_a_worker(self) -> None:
        g, out_d = self._case("runner-kill")

        def killing_runner(argv, **kwargs):
            if len(argv) >= 3 and argv[2] == "worker-start":
                raise _SimulatedKill("worker-start")
            return exec_local.default_runner(argv, **kwargs)

        source = split_worker.worker_reply_source(self.state, runner=killing_runner)
        with self.assertRaises(_SimulatedKill):
            self._run(g, out_d, reply_source=source)
        self.assertEqual(self._starts(), [])
        for _ in range(2):
            code, out, _ = self._run(g, out_d)
            self.assertEqual((code, self._kind(out), len(self._starts())), (1, "split_start_unknown", 0))

    def test_policy_phi_after_routing_and_non_local_placement_zero_starts(self) -> None:
        g, out_d = self._case("nolocal"); code, out, _ = self._run(g, out_d, route_fn=lambda _n: {**_DECISION, "placement": "remote-a"})
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d.exists()), (1, "split_placement_not_local", 0, False))
        g2, out_d2 = self._case("phi"); code, out, _ = self._run(g2, out_d2, route_fn=lambda _n: (write_synthetic_repo_policy(self.cfg, "example/repo", entry={"local_only": True, "repo_class": "phi"}), dict(_DECISION))[1])
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d2.exists()), (1, "data_level_phi_no_model", 0, False))

    def test_retry_and_unconfirmed_stop_semantics(self) -> None:
        for mode, stop_ok, kind, retries in (("worker_fail", True, "split_worker_failed", True), ("timeout", True, "split_worker_timeout", True),
                ("bad_json", True, "invalid_plan_reply", True), ("deep", True, "invalid_plan_reply", True), ("timeout", False, "split_worker_timeout", False)):
            with self.subTest(mode=mode, stop_ok=stop_ok):
                g, out_d = self._case(f"{mode}-{stop_ok}"); self._set_orca(mode, stop_confirms=stop_ok); before = len(self._starts())
                code, out, _ = self._run(g, out_d, reply_source=self._clock_src())
                expect_delta = 2 if mode in ("bad_json", "deep") else 1
                delta = len(self._starts()) - before
                self.assertEqual((code, self._kind(out), delta, out_d.exists()), (1, kind, expect_delta, False))
                if retries:
                    self.assertEqual(self._seats(), {})
                    self._set_orca("ok")
                    resume_before = len(self._starts())
                    self.assertEqual(self._run(g, out_d)[0], 0)
                    self.assertEqual(len(self._starts()) - resume_before, 1)
                else:
                    self.assertEqual(self._seats(), {"local": {"local": 1}})
                    code2, out2, _ = self._run(g, out_d, reply_source=self._clock_src()); self.assertEqual((code2, self._kind(out2), len(self._starts())), (1, kind, before + 1))

    def test_bad_replies_and_plan_failure_new_go_run_notice(self) -> None:
        for mode, kind in (("missing", "split_reply_missing"), ("too_large", "split_reply_too_large"), ("symlink", "split_reply_symlink")):
            with self.subTest(mode=mode):
                g, out_d = self._case(mode); self._set_orca(mode); code, out, _ = self._run(g, out_d); self.assertEqual((code, self._kind(out), out_d.exists()), (1, kind, False))
        overlap = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"]), _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"])]}
        g, out_d = self._case("overlap"); self._set_orca("ok", plan=overlap); before = len(self._starts()); code, out, err = self._run(g, out_d)
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d.exists()), (1, "file_overlap", before + 2, False))
        self.assertIn("new go run", err)
        self.assertEqual((self._run(g, out_d)[0], len(self._starts())), (1, before + 2))
        captured = self.root / "captured.json"
        captured.write_text(json.dumps(overlap))
        code, out, err = self._run(g, out_d, extra=("--reply-file", str(captured)))
        self.assertEqual((code, self._kind(out)), (1, "file_overlap"))
        self.assertNotIn("new go run", out + err)

    def test_missing_estimate_with_a_surrogate_in_the_id_gets_one_revision(self):
        goal, out = self._case("surrogate-id")
        task = dict(self.plan["tasks"][0], id="alpha\ud800")
        del task["est_lines"]
        self._set_orca("ok", plan={"tasks": [task]})

        def correct_reply(stage, _directory):
            if stage == "reply":
                self._set_orca("ok")

        code, _, err = self._run(goal, out, reply_source=self._clock_src(on_stage=correct_reply))
        self.assertEqual((code, len(self._starts()), self._entries()), (0, 2, {}), err)
        self.assertIn("missing_est_lines", err)
        self.assertTrue((out / "alpha.json").is_file())

    def test_resume_between_replies_collects_the_revision_without_a_third_worker(self):
        goal, out = self._case("revision")
        # JSON can carry a lone surrogate. The refusal must still fit in a UTF-8 worker brief.
        self._set_orca("ok", plan={"tasks": [dict(self.plan["tasks"][0], task_prompt="Update alpha \ud800")]})

        def interrupt(stage, _directory):
            if stage == "reply":
                self._set_orca("ok")  # Supply the corrected plan for the second worker.
            if stage == "dispatched" and len(self._starts()) == 2:
                raise _SimulatedKill

        with self.assertRaises(_SimulatedKill):
            self._run(goal, out, reply_source=self._clock_src(on_stage=interrupt))
        self.assertFalse(out.exists())
        self.assertEqual(len(self._starts()), 2)
        code, _, err = self._run(goal, out)
        self.assertEqual((code, len(self._starts()), self._entries()), (0, 2, {}), err)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])

    def test_resume_after_invalid_json_collects_the_dispatched_revision(self):
        (self.cfg / "limits.json").write_text('{"local_workers":[2,2]}', encoding="utf-8")
        for first, mode in (("bad_json", "ok"), ("bad_json", "timeout"), ("deep", "ok")):
            with self.subTest(first=first, revision=mode):
                goal, out = self._case(f"{first}-{mode}")
                before = len(self._starts())
                self._set_orca(first)
                dispatched = []

                def interrupt(stage, directory):
                    if stage == "dispatched":
                        dispatched.append(directory)
                        if len(dispatched) == 2:
                            raise _SimulatedKill
                        self._set_orca(mode)

                with self.assertRaises(_SimulatedKill):
                    self._run(goal, out, reply_source=self._clock_src(on_stage=interrupt))
                self.assertEqual(len(self._entries()), 1)
                if first == "deep":  # A run interrupted before split workers saved the finding.
                    state = split_worker._load_state(dispatched[0])
                    state.pop("finding", None)
                    split_worker._save_state(dispatched[0], state)
                self._set_orca("ok")
                code, result, err = self._run(goal, out, reply_source=self._clock_src(poll_s=60))
                self.assertEqual((len(self._starts()), self._entries()), (before + 2, {}), err)
                if mode == "ok":
                    self.assertEqual(code, 0, err)
                    self.assertEqual(sorted(p.name for p in out.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
                else:
                    self.assertEqual((code, self._kind(result), out.exists()), (1, "split_worker_timeout", False))

    def test_policy_must_match_at_launch(self):
        goal, out = self._case("policy")
        write_synthetic_repo_policy(self.cfg, "example/repo")
        def restrict(node):
            write_synthetic_repo_policy(self.cfg, "example/repo", entry={"local_only": True})
            return _DECISION
        self.assertEqual(self._kind(self._run(goal, out, route_fn=restrict)[1]), "split_policy_changed")
        self.assertEqual(self._entries(), {})
        def forbid(stage, _directory):
            if stage == "intent":
                write_synthetic_repo_policy(self.cfg, "example/repo", entry={"local_only": True, "repo_class": "phi"})
        source = split_worker.worker_reply_source(self.state, on_stage=forbid)
        self.assertEqual(self._kind(self._run(goal, out, reply_source=source)[1]), "data_level_phi_no_model")
        self.assertEqual(self._entries(), {})
        self.assertEqual((self._starts(), self._seats(), out.exists()), ([], {}, False))
        restrict(None)
        self.assertEqual(self._run(goal, out)[0], 0)
        self.assertEqual(json.loads((out / "alpha.json").read_text())["placement_constraint"], "host:local")

    def test_receipt_survives_exit_error_and_show_retries_to_completion(self):
        goal, out = self._case("recover")
        self._set_orca("recover")
        code, _, err = self._run(goal, out, reply_source=self._clock_src())
        self.assertEqual((code, len(self._starts()), self._seats()), (0, 1, {}), err)
        self.assertFalse(any("worker-stop" in entry["argv"] for entry in self._log()))
        remote = lambda node: dict(_DECISION, placement="remote")
        # The finished reply of this goal is recovered before any route is asked for.
        self.assertEqual((self._run(goal, self.root / "cached", route_fn=remote)[0], len(self._starts())), (0, 1))
        self.assertTrue((self.root / "cached" / "alpha.json").is_file())
        # A goal without a worker still routes, and a route off this machine is still refused.
        self.assertEqual(self._kind(self._run(*self._case("remote"), route_fn=remote)[1]), "split_placement_not_local")
        unmapped = lambda node: dict(_DECISION, agent="codex")
        self.assertEqual(self._kind(self._run(*self._case("agent"), route_fn=unmapped)[1]), "agent_unconfigured")
        self.assertEqual(len(self._starts()), 1)

    def test_cleanup_and_reply_resume_after_release(self):
        goal, out = self._case("close")
        self._set_orca("close_fail")
        self.assertEqual(self._kind(self._run(goal, out)[1]), "terminal_close_failed")
        self.assertFalse(out.exists())
        self._set_orca("ok")
        with mock.patch.object(split_worker, "parse_plan_reply", side_effect=_SimulatedKill), self.assertRaises(_SimulatedKill):
            self._run(goal, out)
        self.assertEqual(self._seats(), {})
        before = len(self._log())
        self.assertEqual((self._run(goal, out)[0], len(self._starts()), len(self._log())), (0, 1, before))

    def test_resume_after_terminal_close_failed_finishes_without_second_start(self):
        goal, out = self._case("close-resume")
        self._set_orca("close_fail")
        code, out_text, _ = self._run(goal, out)
        self.assertEqual((code, self._kind(out_text), out.exists(), len(self._starts())), (1, "terminal_close_failed", False, 1))
        self.assertEqual(self._seats(), {"local": {"local": 1}})
        st = json.loads((self.root / "orca-state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["terms"], {})
        self.assertTrue(st["d"]["ctx_split_1"]["released"])
        self._set_orca("ok")
        code2, _, err2 = self._run(goal, out)
        self.assertEqual((code2, sorted(p.name for p in out.iterdir()), self._seats(), len(self._starts())),
                         (0, ["alpha.json", "alpha.md", "beta.json", "beta.md"], {}, 1), err2)
        self.assertEqual(sum(e["argv"][:2] == ["orchestration", "worker-release"] for e in self._log()), 1)

    def test_live_seat_is_bound_when_dispatch_is_published(self):
        goal, out = self._case("live")
        self._set_orca("timeout", stop_confirms=False)
        save = split_worker._save_state
        def interrupt(directory, state):
            save(directory, state)
            if state["status"] == "running":
                raise _SimulatedKill
        with mock.patch.object(split_worker, "_save_state", interrupt), self.assertRaises(_SimulatedKill):
            self._run(goal, out)
        self.assertEqual(self._kind(self._run(goal, out, reply_source=self._clock_src())[1]), "split_worker_timeout")
        self._set_orca("ok")
        self.assertEqual(self._kind(self._run(*self._case("other"), reply_source=self._clock_src())[1]), "pool_cap_reached")
        self.assertEqual(len(self._starts()), 1)

    def test_wait_polls_until_seat_then_starts_once(self) -> None:
        self._occupy_seat()
        # Collection needs two more polls after the seat wait uses four seconds of the sixty-second deadline.
        self._set_orca("recover")
        clock = _FakeClock()

        def free_after_two_polls(seconds):
            clock.sleep(seconds)
            if len(clock.sleeps) == 2:
                self.assertEqual(host_reservations.release("occupied", 1, config_dir=self.cfg), (True, None))

        def check_dispatch(stage, directory):
            if stage == "dispatched":
                self.assertEqual(clock.sleeps, [2.0, 2.0])
                entry, = self._entries().values()
                self.assertEqual(entry["dispatch_id"], "ctx_split_1")
                self.assertFalse(host_reservations._launch_lock_held(self.cfg, entry["launch_id"]))

        source = self._clock_src(clock, sleep=free_after_two_polls, on_stage=check_dispatch)
        code, _, err = self._run(*self._case("wait-free"), reply_source=source)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)
        self.assertEqual(self._entries(), {})

    def test_pool_cap_refused_at_deadline_not_first_ask(self) -> None:
        self._occupy_seat()
        goal, output = self._case("wait-full")
        for poll, sleeps in ((2.0, [2.0] * 30), (0.0, [60.0]), (-1.0, [60.0])):
            with self.subTest(poll=poll):
                clock = _FakeClock()
                source = self._clock_src(clock, poll_s=poll)
                with mock.patch.object(host_reservations, "reserve", wraps=host_reservations.reserve) as reserve:
                    code, out, _ = self._run(goal, output, reply_source=source)
                self.assertEqual((code, self._kind(out)), (1, "pool_cap_reached"))
                self.assertEqual(clock.sleeps, sleeps)
                self.assertEqual(reserve.call_count, len(sleeps) + 1)
                self.assertEqual(self._starts(), [])
                self.assertEqual(list(self._entries()), ["occupied"])

    def test_kill_during_seat_wait_leaves_no_start_state(self) -> None:
        self._occupy_seat()
        goal, output = self._case("wait-kill")

        def kill_sleep(seconds):
            self.assertEqual(seconds, 2.0)
            self.assertFalse(host_reservations._launch_lock_held(self.cfg, reserve.call_args.kwargs["launch_id"]))
            raise _SimulatedKill

        with mock.patch.object(host_reservations, "reserve", wraps=host_reservations.reserve) as reserve:
            with self.assertRaises(_SimulatedKill):
                self._run(goal, output, reply_source=self._clock_src(sleep=kill_sleep))
        self.assertEqual(self._starts(), [])
        self.assertEqual(list(self._entries()), ["occupied"])
        self.assertEqual(host_reservations.release("occupied", 1, config_dir=self.cfg), (True, None))
        code, _, err = self._run(goal, output, reply_source=self._clock_src())
        self.assertEqual((code, len(self._starts())), (0, 1), err)

    def test_reserve_non_cap_refuses_without_wait(self) -> None:
        clock = _FakeClock()
        with mock.patch.object(host_reservations, "reserve", return_value=(False, "registry_unreadable")):
            code, out, _ = self._run(*self._case("wait-other"), reply_source=self._clock_src(clock))
        self.assertEqual((code, self._kind(out)), (1, "registry_unreadable"))
        self.assertEqual((self._starts(), clock.sleeps, clock.now), ([], [], 1000.0))

    def test_free_seat_on_first_ask_does_not_sleep(self) -> None:
        clock = _FakeClock()
        code, _, err = self._run(*self._case("wait-immediate"), reply_source=self._clock_src(clock))
        self.assertEqual((code, len(self._starts()), clock.sleeps), (0, 1, []), err)

if __name__ == "__main__": unittest.main()
