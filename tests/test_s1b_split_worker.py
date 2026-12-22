"""Acceptance tests for ``workro split`` via a read-only local Orca worker."""
from __future__ import annotations

import contextlib, io, json, os, stat, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

from tests.cli_harness import write_synthetic_repo_policy
from tests.test_s9_intake_split import _FIXTURE_FILES, _git_env, _task
from workro import cli, host_reservations, split_worker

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
    if mode == "ok": rp.write_text(json.dumps(ctrl["plan"]))
    elif mode == "bad_json": rp.write_text("not json")
    elif mode == "too_large": rp.write_bytes(b"x" * (1024 * 1024 + 1))
    elif mode == "symlink": t = ROOT / "sym-t.json"; t.write_text(json.dumps(ctrl["plan"])); os.symlink(t, rp)
    s, l, o = ("running", "live", "succeeded") if mode == "timeout" else (("failed", "exited", "failed") if mode == "worker_fail" else ("succeeded", "exited", "succeeded"))
    st["d"][did] = {{"state": s, "liveness": l, "outcome": o, "term": term}}; st_p.write_text(json.dumps(st))
    print(f"dispatchId={{did}} taskId=t_{{n}} runId=r_{{n}} state=ready agent={{flag('--agent')}} model={{flag('--model')}} terminal={{term}} workspace=proj_1::/tmp/wt")
elif sub == ("orchestration", "worker-show"):
    did = flag("--dispatch"); d = st["d"][did]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "runId": "r_1", "taskId": "t_1", "state": d["state"], "liveness": d["liveness"], "terminal": d["term"], "stage": "settled"}}}}))
elif sub == ("orchestration", "inbox"):
    print(json.dumps({{"ok": True, "result": {{"messages": [{{"type": "worker_done", "payload": {{"dispatchId": k, "taskId": "t_1", "outcome": v["outcome"]}}}} for k, v in st["d"].items()]}}}}))
elif sub == ("orchestration", "worker-stop"):
    (st["d"][flag("--dispatch")].update(state="stopped", liveness="exited"), st_p.write_text(json.dumps(st))) if ctrl.get("stop_confirms", True) else sys.exit(1)
elif sub == ("orchestration", "worker-release"): st["d"][flag("--dispatch")]["released"] = True; st_p.write_text(json.dumps(st))
elif sub == ("terminal", "close"):
    d = next((v for v in st["d"].values() if v["term"] == flag("--terminal")), None)
    print(json.dumps({{"ok": True, "result": {{"close": {{"handle": d["term"], "ptyKilled": True}}}}}})) if d and d["liveness"] == "exited" else sys.exit(1)
else: sys.exit(2)
"""

class _SimulatedKill(BaseException): pass
class _FakeClock:
    def __init__(self) -> None: self.now = 1000.0
    def __call__(self) -> float: return self.now
    def sleep(self, sec: float) -> None: self.now += sec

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
    def _clock_src(self): clk = _FakeClock(); return split_worker.worker_reply_source(self.state, timeout_s=5.0, poll_s=2.0, clock=clk, sleep=clk.sleep)
    def _seats(self): return host_reservations.counts("local", config_dir=self.cfg)
    def _run(self, g: Path, out_d: Path, *, route_fn=None, reply_source=None):
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(g), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(out_d), "--repo-id", "example/repo"]
        kw = {"split_route_fn": route_fn or (lambda _n: dict(_DECISION)), **({} if reply_source is None else {"split_reply_source": reply_source})}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err): code = cli.main(argv, **kw)
        return code, out.getvalue(), err.getvalue()

    def test_one_goal_starts_once_takes_and_frees_seat_and_writes_specs(self) -> None:
        g, out_d = self._case("one"); code, _, err = self._run(g, out_d); self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p.name for p in out_d.iterdir()), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        starts = self._starts(); self.assertEqual((len(starts), starts[0]["seat"]), (1, True)); argv = starts[0]["argv"]
        for k, v in (("--base-branch", self.base), ("--model", "synth-model"), ("--effort", "high"), ("--repo", "id:proj_synth_1"), ("--agent", "antigravity"), ("--worktree", "new-child")): self.assertEqual(argv[argv.index(k) + 1], v)
        spec = Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("Read only, no commit, no push", spec); self.assertIn(str(self.state), spec); self.assertEqual(self._seats(), {})
        self.assertTrue(any(e["argv"][:2] == ["orchestration", "worker-release"] for e in self._log()))

    def test_kill_at_three_points_makes_zero_further_starts(self) -> None:
        for stage in ("intent", "dispatched", "reply"):
            with self.subTest(stage=stage):
                g, out_d, seen = *self._case(stage), []
                with self.assertRaises(_SimulatedKill): self._run(g, out_d, reply_source=split_worker.worker_reply_source(self.state, on_stage=lambda s, wd, t=stage: (seen.append(wd), (_ for _ in ()).throw(_SimulatedKill(s))) if s == t else None))
                if stage == "dispatched": self.assertEqual(self._seats(), {"local": {"local": 1}})
                before, log_before = len(self._starts()), len(self._log()); code, out, err = self._run(g, out_d); self.assertEqual(len(self._starts()), before)
                if stage == "intent":
                    self.assertEqual((code, self._kind(out)), (1, "split_start_unknown")); self.assertIn(str(seen[0]), err)
                    code2, out2, _ = self._run(g, out_d); self.assertEqual((code2, self._kind(out2), len(self._starts())), (1, "split_start_unknown", before))
                else:
                    self.assertEqual((code, sorted(p.name for p in out_d.iterdir()), self._seats()), (0, ["alpha.json", "alpha.md", "beta.json", "beta.md"], {}), err)
                    if stage == "reply": self.assertEqual(len(self._log()), log_before)

    def test_policy_phi_after_routing_and_non_local_placement_zero_starts(self) -> None:
        g, out_d = self._case("nolocal"); code, out, _ = self._run(g, out_d, route_fn=lambda _n: {**_DECISION, "placement": "remote-a"})
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d.exists()), (1, "split_placement_not_local", 0, False))
        g2, out_d2 = self._case("phi"); code, out, _ = self._run(g2, out_d2, route_fn=lambda _n: (write_synthetic_repo_policy(self.cfg, "example/repo", entry={"local_only": True, "repo_class": "phi"}), dict(_DECISION))[1])
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d2.exists()), (1, "data_level_phi_no_model", 0, False))

    def test_retry_and_unconfirmed_stop_semantics(self) -> None:
        for mode, stop_ok, kind, retries in (("worker_fail", True, "split_worker_failed", True), ("timeout", True, "split_worker_timeout", True), ("bad_json", True, "invalid_plan_reply", True), ("timeout", False, "split_worker_timeout", False)):
            with self.subTest(mode=mode, stop_ok=stop_ok):
                g, out_d = self._case(f"{mode}-{stop_ok}"); self._set_orca(mode, stop_confirms=stop_ok); before = len(self._starts())
                code, out, _ = self._run(g, out_d, reply_source=self._clock_src())
                self.assertEqual((code, self._kind(out), len(self._starts()), out_d.exists()), (1, kind, before + 1, False))
                if retries: self.assertEqual(self._seats(), {}); self._set_orca("ok"); self.assertEqual((self._run(g, out_d)[0], len(self._starts())), (0, before + 2))
                else:
                    self.assertEqual(self._seats(), {"local": {"local": 1}})
                    code2, out2, _ = self._run(g, out_d, reply_source=self._clock_src()); self.assertEqual((code2, self._kind(out2), len(self._starts())), (1, kind, before + 1))

    def test_bad_replies_and_plan_failure_new_go_run_notice(self) -> None:
        for mode, kind in (("missing", "split_reply_missing"), ("too_large", "split_reply_too_large"), ("symlink", "split_reply_symlink")):
            with self.subTest(mode=mode):
                g, out_d = self._case(mode); self._set_orca(mode); code, out, _ = self._run(g, out_d); self.assertEqual((code, self._kind(out), out_d.exists()), (1, kind, False))
        overlap = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"]), _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"])]}
        g, out_d = self._case("overlap"); self._set_orca("ok", plan=overlap); before = len(self._starts()); code, out, err = self._run(g, out_d)
        self.assertEqual((code, self._kind(out), len(self._starts()), out_d.exists()), (1, "file_overlap", before + 1, False))
        self.assertIn("new go run", err); self.assertEqual((self._run(g, out_d)[0], len(self._starts())), (1, before + 1))

if __name__ == "__main__": unittest.main()
