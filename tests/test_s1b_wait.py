"""Acceptance and edge-case tests for ordering concurrent ``workro go`` runs."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._helpers_cli_run import git_identity_env
from tests.test_claim_hold import write_cloud_claim
from tests.test_s1b_entry import pause_after_drive
from tests.test_split_one_failure import _failing_git
from workro import cli, cursor_cloud, entry, entry_wait, host_reservations, intake_split
from workro.ledger import Ledger

REPO = entry.GO_REPOS[0]
GOAL = "Deliver one focused change."


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)


class _WaitDeps:
    """Hermetic entry deps wired to a temporary host-reservations registry."""

    def __init__(
        self,
        root: Path,
        cfg_dir: Path,
        repo_path: Path,
        *,
        clock: _FakeClock,
        specs: list[dict],
        base_sha_fn,
        deadline: float = 30.0,
        poll_interval: float = 5.0,
        on_sleep=None,
        use_lock: bool = True,
    ) -> None:
        self.root = root
        self.cfg_dir = cfg_dir
        self.repo_path = repo_path
        self._clock = clock
        self._specs = specs
        self._base_sha_fn = base_sha_fn
        self.wait_deadline = deadline
        self.wait_poll_interval = poll_interval
        self._on_sleep = on_sleep
        self._use_lock = use_lock
        self.calls: list[tuple] = []
        self.drive_journals: list[dict] = []
        self.gh_calls: list[tuple] = []
        self.phases = {"handoff": self.handoff, "ship": self.ship}

    def clock(self) -> float:
        return self._clock()

    def sleep(self, seconds: float) -> None:
        self._clock.sleep(seconds)
        if self._on_sleep is not None:
            self._on_sleep(len(self._clock.sleeps), seconds)

    def announce_state_dir(self, state_dir: str) -> None:
        host_reservations.register_state_dir(state_dir, config_dir=self.cfg_dir)

    def peer_state_dirs(self) -> list[str]:
        cfg = host_reservations._resolve_validated_config_dir(self.cfg_dir, create=False)
        if not cfg.exists():
            return []
        with host_reservations._host_lock(cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S):
            doc = host_reservations._read_registry_locked(cfg)
        return list(doc["state_dirs"])

    def lock(self, run_dir: Path):
        if not self._use_lock:
            return contextlib.nullcontext()
        create = not (run_dir / "journal.json").exists()
        return cli._GoRunLock(Path(run_dir), create=create)

    def checkout(self, repo: str) -> str:
        return str(self.repo_path)

    def base_sha(self, repo: str) -> str:
        sha = self._base_sha_fn()
        self.calls.append(("base_sha", repo, sha))
        return sha

    def handoff(self, run_dir: Path, journal: dict, *, deps) -> dict:
        self.calls.append(("handoff", journal["run"]))
        return dict(phase="handoff", status="done", reason="", next_command="", updates={})

    def split(self, goal_path, repo, checkout, base_sha, plan_dir, risk):
        self.calls.append(("split", base_sha))
        plan_dir = Path(plan_dir)
        plan_dir.mkdir(parents=True, exist_ok=True)
        out = []
        for raw in self._specs:
            prompt_text = raw.get("task_prompt", f"Update {raw['id']}.\n")
            prompt = plan_dir / f"{raw['id']}.md"
            prompt.write_text(prompt_text, encoding="utf-8")
            doc = {k: v for k, v in raw.items() if k != "task_prompt"}
            doc.setdefault("title", f"Task {raw['id']}")
            doc.setdefault("risk", risk)
            doc.setdefault("verify", ["python3 scripts/leak_scan.py"])
            doc.setdefault("depends_on", [])
            doc["task_file"] = prompt.name
            (plan_dir / f"{raw['id']}.json").write_text(json.dumps(doc), encoding="utf-8")
            out.append(dict(doc, task_file=str(prompt.relative_to(plan_dir.parent))))
        return out

    def drive(self, run_id: str, specs: list[str], journal: dict):
        self.calls.append(("drive", run_id, journal["base_sha"]))
        self.drive_journals.append(dict(journal))
        start_pr = len(journal["children"]) + 10
        return [
            dict(
                task=Path(s).stem.removesuffix(".spec"),
                child_run=f"{run_id}-{i}",
                spec=s,
                pr=start_pr + i,
                head="deadbeef" * 5,
                base_sha=journal["base_sha"],
                risk=json.loads(Path(s).read_text(encoding="utf-8"))["risk"],
            )
            for i, s in enumerate(specs, 1)
        ]

    def ship(self, run_dir: Path, journal: dict, *, deps) -> dict:
        self.calls.append(("ship", journal["run"]))
        merges = dict(journal["merges"])
        for child in journal["children"]:
            merges.setdefault(str(child["pr"]), "feedface" * 5)
        return dict(phase="ship", status="done", reason="deployed", next_command="", updates={"merges": merges})

    def pull(self, repo: str, pr: int):
        self.gh_calls.append(("pull", repo, pr))
        return {"state": "open", "merged": False}

    def resume_command(self, journal=None) -> str:
        run_id = journal["run"] if isinstance(journal, dict) and journal.get("run") else ""
        return f"workro --state-dir {self.root} go --resume {run_id}"

    def manual_command(self, phase: str, journal: dict) -> str:
        if phase == "go":
            return f"workro --state-dir {self.root} go '<req>' --repo {journal['repo']}"
        return self.resume_command(journal)


@mock.patch.object(entry, "_drive", pause_after_drive)
class EntryWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-wait-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.home = self.tmp / "home"
        self.cfg = self.tmp / "cfg"
        self.state = self.tmp / "state"
        self.repo = self.tmp / "repo"
        for d in (self.home, self.cfg, self.state, self.repo):
            d.mkdir()
        self.git_env = git_identity_env(self.home, isolate_config=True)
        self._git("init", "-q", "-b", "main")
        self._write_repo_files(
            {
                "src/pkg/__init__.py": "",
                "src/pkg/alpha.py": "def shared_helper():\n    return 1\n",
                "src/pkg/beta.py": "b = 1\n",
                "src/pkg/shared.py": "s = 1\n",
                "scripts/leak_scan.py": "import sys\nsys.exit(0)\n",
            }
        )
        self.sha1 = self._commit("initial")
        self.current_base = self.sha1

    def _git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=self.repo, env=self.git_env, text=True, timeout=15
        ).strip()

    def _write_repo_files(self, mapping: dict[str, str]) -> None:
        for rel, body in mapping.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")

    def _commit(self, msg: str) -> str:
        self._git("add", ".")
        self._git("commit", "-q", "-m", msg)
        return self._git("rev-parse", "HEAD")

    def _make_peer_run(
        self,
        run_id: str,
        *,
        started_at: float | None = 1_700_000_000.0,
        phase: str = "drive",
        status: str = "running",
        reason: str = "",
        repo: str = REPO,
        plan_specs: list[dict] | None = None,
        wave: int = 1,
        wave_spec_ids: list[str] | None = None,
        deferred: list[str] | None = None,
        children: list[dict] | None = None,
        merges: dict | None = None,
        ledger_events: list[dict] | None = None,
        register: bool = True,
        extra_engine_dirs: Sequence[str] = (),
        state_root: Path | None = None,
    ) -> Path:
        root = state_root or self.state
        run_dir = root / "entry" / run_id
        plan_dir = run_dir / "plan"
        eng_dir = run_dir / ("engine" if wave == 1 else f"engine-w{wave}")
        plan_dir.mkdir(parents=True, exist_ok=True)
        eng_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "goal.md").write_text(GOAL, encoding="utf-8")

        spec_paths: list[str] = []
        wave_paths: list[str] = []
        if plan_specs:
            for spec in plan_specs:
                tid = spec["id"]
                prompt = plan_dir / f"{tid}.md"
                prompt.write_text(spec.get("task_prompt", f"Task {tid}\n"), encoding="utf-8")
                doc = {k: v for k, v in spec.items() if k != "task_prompt"}
                doc.setdefault("title", f"Task {tid}")
                doc.setdefault("risk", "normal")
                doc.setdefault("verify", ["python3 scripts/leak_scan.py"])
                doc.setdefault("depends_on", [])
                doc["task_file"] = prompt.name
                (plan_dir / f"{tid}.json").write_text(json.dumps(doc), encoding="utf-8")
                if wave_spec_ids is None or tid in wave_spec_ids:
                    wpath = run_dir / f"{tid}.spec.json"
                    wdoc = dict(doc, task_file=f"plan/{prompt.name}")
                    wpath.write_text(json.dumps(wdoc), encoding="utf-8")
                    spec_paths.append(str(wpath))
                    wave_paths.append(str(wpath))

        journal: dict = dict(
            run=run_id,
            repo=repo,
            checkout=str(self.repo),
            base_sha=self.sha1,
            risk="normal",
            goal_file="goal.md",
            origin=None,
            phase=phase,
            status=status,
            reason=reason,
            next_command="",
            state_dir=str(eng_dir),
            plan_dir=str(plan_dir),
            specs=spec_paths,
            wave=wave,
            wave_specs=wave_paths,
            deferred=list(deferred or []),
            children=list(children or []),
            merges=dict(merges or {}),
            hosts=[],
            engine_commit="",
            engine_prepared=False,
        )
        if started_at is not None:
            journal["started_at"] = started_at
        (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")

        if ledger_events:
            lines = [json.dumps(ev) for ev in ledger_events]
            (eng_dir / "ledger.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        if register:
            host_reservations.register_state_dir(eng_dir, config_dir=self.cfg)
            for extra in extra_engine_dirs:
                ed = run_dir / extra
                ed.mkdir(parents=True, exist_ok=True)
                host_reservations.register_state_dir(ed, config_dir=self.cfg)
        return run_dir

    @contextlib.contextmanager
    def _hold_run_lock(self, run_dir: Path):
        fd = os.open(run_dir / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(fd)

    def _run_with_stderr(self, fn):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            res = fn()
        return res, err.getvalue()

    def _registry_doc(self) -> dict:
        return json.loads((self.cfg / host_reservations.REGISTRY_FILENAME).read_text(encoding="utf-8"))

    def _wait_deps(self, **overrides):
        options = dict(clock=_FakeClock(1_700_000_010), base_sha_fn=lambda: self.current_base,
                       specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}], deadline=0.0)
        return _WaitDeps(self.state, self.cfg, self.repo, **{**options, **overrides})

    def _start(self, deps):
        return self._run_with_stderr(lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps))

    def _resume(self, run, deps):
        return self._run_with_stderr(lambda: entry.resume(run, state_root=self.state, deps=deps))

    def _claimed_run(self, deps, run="earlier", *, cloud=False, node_type="implement", **options):
        peer = self._make_peer_run(run, plan_specs=deps._specs, **options)
        engine = peer / "engine"
        node = f"{run}-1-impl"
        basis = dict(node=node, graph=node, node_type=node_type, attempt=1, fence=1,
                     placement="cursor_cloud" if cloud else "local")
        if cloud:
            write_cloud_claim(engine, node, node)
        else:
            Ledger(str(engine)).append(dict(basis, type="claim", state="write_ahead", status="write_ahead"))
        return engine, basis

    def _assert_held(self, *, cloud=False, status="running"):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps, cloud=cloud, status=status)
        result, err = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertFalse(deps.drive_journals)
        self.assertIn("dead run earlier", err)
        self.assertIn(basis["node"], err)
        self.assertIn("launch result unknown", err)
        if cloud:
            self.assertFalse((engine / "ledger.jsonl").exists())

    def test_dead_peer_write_ahead_holds_files(self):
        self._assert_held()

    def test_dead_peer_cloud_claim_alone_holds_files(self):
        self._assert_held(cloud=True)

    def test_refused_peer_write_ahead_holds_files(self):
        self._assert_held(status="refused")

    def test_refused_peer_cloud_claim_alone_holds_files(self):
        self._assert_held(cloud=True, status="refused")

    def test_launch_becoming_unknown_during_wait_is_reported_once(self):
        node = "earlier-1-impl"

        def start_launch(poll, seconds):
            if poll == 1:
                write_cloud_claim(peer / "engine", node, node)

        deps = self._wait_deps(deadline=9, poll_interval=3, on_sleep=start_launch)
        peer = self._make_peer_run("earlier", plan_specs=deps._specs)
        with self._hold_run_lock(peer):
            result, err = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertEqual(err.count(f"node={node} launch result unknown"), 1)

    def test_submit_not_started_clears_write_ahead(self):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps)
        Ledger(str(engine)).append(dict(basis, type="receipt", state="before_submit_point", status="submit_not_started"))
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_completed_and_released_submit_clears_write_ahead(self):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps)
        ledger = Ledger(str(engine))
        basis["sample_ref"] = "ctx_fixture"
        ledger.append(dict(basis, type="submit", status="submitted"))
        result, err = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertNotIn("launch result unknown", err)
        ledger.append_terminal_receipt(
            dict(basis, type="receipt", state="completed", status="completed", exit_code=0, commit="a" * 40),
            release_reason="completed",
        )
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_leftover_cloud_claim_after_submit_not_started_does_not_hold(self):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps, cloud=True)
        ledger = Ledger(str(engine))
        ledger.append(dict(basis, type="route"))
        ledger.append(dict(basis, type="receipt", state="before_submit_point", status="submit_not_started"))
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def _cloud_claim_with_pre_submit_receipt(self, deps, status, **fields):
        engine, basis = self._claimed_run(deps, "cloud", cloud=True)
        ledger = Ledger(str(engine))
        ledger.append(dict(basis, type="route"))
        del basis["fence"]
        ledger.append(dict(basis, type="receipt", state="before_submit_point", status=status, **fields))

    def test_leftover_cloud_claim_after_backpressure_does_not_hold(self):
        deps = self._wait_deps()
        self._cloud_claim_with_pre_submit_receipt(deps, "backpressure", exit_code=8)
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_leftover_cloud_claim_after_exec_failure_does_not_hold(self):
        deps = self._wait_deps()
        self._cloud_claim_with_pre_submit_receipt(
            deps, "before_submit_point", reason="before_submit_point:cursor_cloud_exec_failed",
        )
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_own_cloud_backpressure_still_waits_for_an_earlier_run(self):
        deps = self._wait_deps()
        earlier = self._make_peer_run("earlier", plan_specs=deps._specs, started_at=1_699_999_999)
        self._cloud_claim_with_pre_submit_receipt(deps, "backpressure", exit_code=8)
        with self._hold_run_lock(earlier):
            result, err = self._resume("cloud", deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertIn("waiting for run earlier", err)
        self.assertFalse(deps.drive_journals)

    def test_collect_timeout_alone_does_not_settle_cloud_claim(self):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps, cloud=True)
        Ledger(str(engine)).append(dict(basis, type="receipt", state="retryable_failed", status="backpressure",
                                        exit_code=124, reason="cursor_cloud_collect_timeout", sample_ref="ctx_fixture"))
        result, err = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertIn(f"node={basis['node']} launch result unknown", err)

    def test_leftover_cloud_claim_after_submit_leaves_the_present_rules(self):
        deps = self._wait_deps()
        engine, basis = self._claimed_run(deps, cloud=True)
        ledger = Ledger(str(engine))
        basis["sample_ref"] = "ctx_fixture"
        ledger.append(dict(basis, type="claim", state="write_ahead", status="write_ahead"))
        ledger.append(dict(basis, type="submit", status="submitted"))
        result, err = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertNotIn("launch result unknown", err)
        ledger.append_terminal_receipt(
            dict(basis, type="receipt", state="completed", status="completed", exit_code=0, commit="a" * 40),
            release_reason="completed",
        )
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_result_of_an_older_launch_does_not_settle_a_cloud_claim(self):
        def older_attempt(engine, basis):
            write_cloud_claim(engine, basis["node"], basis["node"], attempt=2)

        def older_route(engine, basis):
            write_cloud_claim(engine, basis["node"], basis["node"])
            Ledger(str(engine)).append(dict(basis, type="route"))

        def unreadable_claim(engine, basis):
            write_cloud_claim(engine, basis["node"], basis["node"]).write_text("{", encoding="utf-8")

        for relaunch in (older_attempt, older_route, unreadable_claim):
            with self.subTest(case=relaunch.__name__):
                deps = self._wait_deps()
                engine, basis = self._claimed_run(deps, run=relaunch.__name__)
                Ledger(str(engine)).append(
                    dict(basis, type="receipt", state="before_submit_point", status="submit_not_started"))
                relaunch(engine, basis)
                result, err = self._start(deps)
                self.assertEqual(result["reason"], "awaiting_files")
                self.assertIn(f"node={basis['node']} launch result unknown", err)

    def test_non_writer_claims_do_not_hold_files(self):
        deps = self._wait_deps()
        for kind in ("review", "vm_accept"):
            engine, _ = self._claimed_run(deps, run=kind, node_type=kind)
            write_cloud_claim(engine, kind, f"{kind}-1-{kind}")
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_claim_on_disjoint_files_does_not_block(self):
        self._claimed_run(self._wait_deps())
        deps = self._wait_deps(specs=[dict(id="beta", allowed_files=["src/pkg/beta.py"])])
        self.assertEqual(self._start(deps)[0]["reason"], "awaiting_ship")

    def test_submit_replaces_cloud_claim_between_observations(self):
        deps = self._wait_deps()
        engine = self._make_peer_run("earlier", plan_specs=deps._specs) / "engine"
        node = "earlier-1-impl"
        claim = write_cloud_claim(engine, node, node)
        ledger = Ledger(str(engine))

        def publish_after_first_read(read):
            def snapshot(state_dir, *args):
                value = read(state_dir, *args)
                if Path(state_dir) == engine and claim.exists():
                    ledger.append(dict(type="submit", node=node, graph=node, node_type="implement",
                                       placement="cursor_cloud", status="submitted", attempt=1, fence=1))
                    claim.unlink()
                return value
            return snapshot

        read_ledger = publish_after_first_read(host_reservations._read_ledger_events_readonly)
        read_claim = publish_after_first_read(cursor_cloud.has_inflight_claim)
        with (mock.patch.object(host_reservations, "_read_ledger_events_readonly", read_ledger),
              mock.patch.object(cursor_cloud, "has_inflight_claim", read_claim)):
            result, _ = self._start(deps)
        self.assertFalse(claim.exists())
        self.assertEqual(result["reason"], "awaiting_files")
        self.assertFalse(deps.drive_journals)

    def test_own_possible_launch_skips_wait_and_keeps_base(self):
        earlier = self._make_peer_run("earlier", plan_specs=self._wait_deps()._specs)
        with self._hold_run_lock(earlier):
            for run, cloud in (("local", False), ("cloud", True)):
                with self.subTest(run=run):
                    deps = self._wait_deps(base_sha_fn=lambda: "b" * 40)
                    self._claimed_run(deps, run, cloud=cloud, started_at=deps.clock(), reason="awaiting_files")
                    result, err = self._resume(run, deps)
                    self.assertEqual(result["reason"], "awaiting_ship")
                    self.assertEqual(err, "")
                    self.assertEqual(deps.calls, [("drive", run, self.sha1)])

    def test_a_wait_on_earlier_drive_then_continue_with_new_main(self) -> None:
        run1_dir = self._make_peer_run(
            "run-0001",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        peer_jpath = run1_dir / "journal.json"
        peer_before_bytes = peer_jpath.read_bytes()
        clock = _FakeClock(1_700_000_010.0)
        lock_holder = self._hold_run_lock(run1_dir)
        lock_holder.__enter__()
        lock_released = [False]
        observations = []

        def on_sleep(poll_no: int, _secs: float) -> None:
            # Verify no host reservation seat is held and host lock is not held during sleep.
            doc = self._registry_doc()
            self.assertEqual(doc["entries"], {})
            with host_reservations._host_lock(self.cfg, 0.1):
                pass
            # Verify this run holds its own run.lock while waiting.
            run2_dirs = [p for p in (self.state / "entry").iterdir() if p.name != "run-0001"]
            self.assertEqual(len(run2_dirs), 1)
            self.assertEqual(entry_wait._probe_run_lock(run2_dirs[0]), "held")
            observations.append((poll_no, list(deps.calls)))
            self.assertFalse(any(c[0] == "drive" for c in deps.calls))
            if poll_no == 2:
                # Advance main and mark run 1 merged.
                self._write_repo_files({"src/pkg/alpha.py": "def shared_helper():\n    return 2\n"})
                self.current_base = self._commit("run1-merge")
                j1 = json.loads(peer_jpath.read_text(encoding="utf-8"))
                j1.update(
                    phase="ship",
                    status="waiting",
                    reason="deploy_by_hand",
                    children=[{"task": "alpha", "pr": 11, "spec": j1["specs"][0]}],
                    merges={"11": self.current_base},
                )
                peer_jpath.write_text(json.dumps(j1), encoding="utf-8")
                lock_holder.__exit__(None, None, None)
                lock_released[0] = True

        deps = _WaitDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
            on_sleep=on_sleep,
        )
        try:
            res, stderr = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        finally:
            if not lock_released[0]:
                lock_holder.__exit__(None, None, None)

        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(len(observations), 2)
        self.assertEqual(sum(c[0] == "split" for c in deps.calls), 1)
        self.assertEqual(sum(c[0] == "base_sha" for c in deps.calls), 2)
        self.assertEqual(deps.drive_journals[0]["base_sha"], self.current_base)
        self.assertNotEqual(self.current_base, self.sha1)
        run2_dir = next(p for p in (self.state / "entry").iterdir() if p.name != "run-0001")
        j2 = json.loads((run2_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j2["base_sha"], self.current_base)
        self.assertEqual(j2["children"][0]["base_sha"], self.current_base)
        self.assertEqual(res["updates"]["base_sha"], self.current_base)
        # Stderr printed once for the unchanging blocker set and named run-0001 + shared file.
        wait_lines = [ln for ln in stderr.splitlines() if "entry_wait:" in ln]
        self.assertEqual(len(wait_lines), 1, stderr)
        self.assertIn("run-0001", wait_lines[0])
        self.assertIn("src/pkg/alpha.py", wait_lines[0])
        # Host registry listed run 2's engine dir without creating a reservation entry.
        reg = self._registry_doc()
        self.assertEqual(reg["entries"], {})
        self.assertIn(os.path.realpath(run2_dir / "engine"), reg["state_dirs"])
        self.assertTrue(peer_before_bytes)

    def test_b_disjoint_files_both_drive_and_glob_conflicts_wait(self) -> None:
        run1_dir = self._make_peer_run(
            "run-0001",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        clock = _FakeClock(1_700_000_010.0)
        deps = _WaitDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=clock,
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        with self._hold_run_lock(run1_dir):
            res, stderr = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(sum(c[0] == "base_sha" for c in deps.calls), 1)
        self.assertEqual(stderr, "")

        # Negative case: glob allowed_files under src/pkg/* conflicts with src/pkg/beta.py via paths_conflict.
        glob_dir = self._make_peer_run(
            "run-0000",
            started_at=1_699_999_999.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "glob", "allowed_files": ["src/pkg/*"]}],
        )
        clock2 = _FakeClock(1_700_000_020.0)
        deps2 = _WaitDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=clock2,
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base,
            deadline=5.0,
            poll_interval=5.0,
        )
        with self._hold_run_lock(glob_dir):
            res2, stderr2 = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2)
            )
        self.assertEqual((res2["status"], res2["reason"]), ("waiting", "awaiting_files"))
        self.assertIn("run-0000", stderr2)

    def test_c_three_runs_start_order_same_second_and_legacy_mtime(self) -> None:
        # Three runs sharing src/pkg/alpha.py execute strictly in start order (run-1 -> run-2 -> run-3).
        r1 = self._make_peer_run(
            "run-1", started_at=1_700_000_001.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        r2 = self._make_peer_run(
            "run-2", started_at=1_700_000_002.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        r3 = self._make_peer_run(
            "run-3", started_at=1_700_000_003.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        drive_order: list[str] = []

        def resume_short(run_id: str, clock: _FakeClock) -> tuple[dict, str]:
            deps = _WaitDeps(
                self.state, self.cfg, self.repo, clock=clock,
                specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                base_sha_fn=lambda: self.current_base, deadline=0.0,
            )
            res, err = self._run_with_stderr(lambda: entry.resume(run_id, state_root=self.state, deps=deps))
            if any(c[0] == "drive" for c in deps.calls):
                drive_order.append(run_id)
            return res, err

        with self._hold_run_lock(r1), self._hold_run_lock(r2):
            res3, err3 = resume_short("run-3", _FakeClock(1_700_000_010.0))
            self.assertEqual((res3["status"], res3["reason"]), ("waiting", "awaiting_files"))
            self.assertIn("run-1", err3)
            self.assertIn("run-2", err3)
        with self._hold_run_lock(r1):
            res2, err2 = resume_short("run-2", _FakeClock(1_700_000_010.0))
            self.assertEqual((res2["status"], res2["reason"]), ("waiting", "awaiting_files"))
            self.assertIn("run-1", err2)
            self.assertNotIn("run-3", err2)
        # Run 1 sees no earlier run and drives first; merge it, then run 2 drives, then run 3 drives.
        for rid, rdir in (("run-1", r1), ("run-2", r2), ("run-3", r3)):
            res, _ = resume_short(rid, _FakeClock(1_700_000_020.0))
            self.assertEqual(res["reason"], "awaiting_ship")
            j = json.loads((rdir / "journal.json").read_text(encoding="utf-8"))
            j["merges"] = {str(j["children"][0]["pr"]): self.sha1}
            (rdir / "journal.json").write_text(json.dumps(j), encoding="utf-8")
        self.assertEqual(drive_order, ["run-1", "run-2", "run-3"])

        # Same-second tie-break by run id: smaller id drives, larger id waits (no cycle).
        ra = self._make_peer_run(
            "same-a", started_at=1_700_000_100.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        rb = self._make_peer_run(
            "same-b", started_at=1_700_000_100.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        with self._hold_run_lock(ra):
            res_b, err_b = resume_short("same-b", _FakeClock(1_700_000_101.0))
            self.assertEqual((res_b["status"], res_b["reason"]), ("waiting", "awaiting_files"))
            self.assertIn("same-a", err_b)
        with self._hold_run_lock(rb):
            res_a, err_a = resume_short("same-a", _FakeClock(1_700_000_101.0))
            self.assertEqual(res_a["reason"], "awaiting_ship")
            self.assertEqual(err_a, "")
        ja = json.loads((ra / "journal.json").read_text(encoding="utf-8"))
        ja["merges"] = {str(ja["children"][0]["pr"]): self.sha1}
        (ra / "journal.json").write_text(json.dumps(ja), encoding="utf-8")
        jb_res, _ = resume_short("same-b", _FakeClock(1_700_000_102.0))
        self.assertEqual(jb_res["reason"], "awaiting_ship")
        jb = json.loads((rb / "journal.json").read_text(encoding="utf-8"))
        jb["merges"] = {str(jb["children"][0]["pr"]): self.sha1}
        (rb / "journal.json").write_text(json.dumps(jb), encoding="utf-8")

        # Legacy journal without started_at is ordered by file mtime and never rewritten to add started_at.
        legacy_dir = self._make_peer_run(
            "legacy-0", started_at=None, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        legacy_jpath = legacy_dir / "journal.json"
        os.utime(legacy_dir / "goal.md", (1_600_000_000.0, 1_600_000_000.0))
        legacy_before = legacy_jpath.read_bytes()
        with self._hold_run_lock(legacy_dir):
            deps_new = _WaitDeps(
                self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_200.0),
                specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                base_sha_fn=lambda: self.current_base, deadline=0.0,
            )
            res_new, err_new = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps_new)
            )
        self.assertEqual((res_new["status"], res_new["reason"]), ("waiting", "awaiting_files"))
        self.assertIn("legacy-0", err_new)
        self.assertEqual(legacy_jpath.read_bytes(), legacy_before)
        self.assertNotIn("started_at", json.loads(legacy_jpath.read_text(encoding="utf-8")))

    def test_legacy_order_survives_journal_rewrites_and_resume(self):
        specs = [{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}]
        older = self._make_peer_run("older", started_at=100, plan_specs=specs)
        legacy = self._make_peer_run("legacy", started_at=None, plan_specs=specs)
        later = self._make_peer_run("later", started_at=300, plan_specs=specs)
        journal = legacy / "journal.json"
        os.utime(legacy / "goal.md", (200, 200))
        os.utime(journal, (200, 200))
        with self._hold_run_lock(older):
            result, err = self._resume(legacy.name, self._wait_deps())
        self.assertEqual(result["reason"], "awaiting_files", err)
        self.assertNotIn("started_at", json.loads(journal.read_text()))
        os.utime(journal, (400, 400))

        with self._hold_run_lock(later):
            deps = self._wait_deps()
            result, err = self._resume(legacy.name, deps)
        self.assertEqual(result["reason"], "awaiting_ship", err)
        self.assertEqual(len(deps.drive_journals), 1)

        doc = json.loads(journal.read_text())
        doc.update(phase="drive", status="running", children=[])
        entry._write_json(journal, doc)
        os.utime(journal, (400, 400))
        writer = dict(type="submit", node="legacy-1-impl", node_type="implement",
                      status="submitted", attempt=1, fence=1)
        (legacy / "engine" / "ledger.jsonl").write_text(json.dumps(writer) + "\n")
        with self._hold_run_lock(legacy):
            deps = self._wait_deps()
            result, err = self._resume(later.name, deps)
        self.assertEqual(result["reason"], "awaiting_files", err)
        self.assertIn("legacy", err)
        self.assertFalse(deps.drive_journals)

    def test_d_refused_in_split_does_not_block_but_running_split_does(self) -> None:
        # Refused in split -> finished -> run 2 does not wait.
        self._make_peer_run(
            "split-refused", started_at=1_700_000_000.0, phase="split", status="refused", reason="scope",
        )
        clock = _FakeClock(1_700_000_010.0)
        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        res, stderr = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
        )
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(stderr, "")

        # Negative case: earlier run still in split (unknown files) blocks until split finishes as refused.
        split_dir = self._make_peer_run(
            "split-live", started_at=1_699_999_999.0, phase="split", status="running",
        )
        clock2 = _FakeClock(1_700_000_020.0)

        def finish_split(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                j = json.loads((split_dir / "journal.json").read_text(encoding="utf-8"))
                j.update(status="refused", reason="scope")
                (split_dir / "journal.json").write_text(json.dumps(j), encoding="utf-8")

        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock2,
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=finish_split,
        )
        with self._hold_run_lock(split_dir):
            res2, stderr2 = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2)
            )
        self.assertEqual((res2["phase"], res2["status"], res2["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(len(clock2.sleeps), 1)
        self.assertIn("split-live", stderr2)

    def test_e_dead_process_open_pr_waits_then_closed_in_journal_goes_on(self) -> None:
        run1_dir = self._make_peer_run(
            "dead-pr-1",
            started_at=1_700_000_000.0,
            phase="ship",
            status="waiting",
            reason="awaiting_signature",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            children=[{"task": "alpha", "pr": 17, "spec": str(self.state / "entry/dead-pr-1/alpha.spec.json")}],
            merges={},
        )
        # Missing run.lock means nobody holds it (dead); wait must NOT create run.lock on peer.
        self.assertFalse((run1_dir / "run.lock").exists())
        clock = _FakeClock(1_700_000_010.0)

        def close_pr(poll_no: int, _secs: float) -> None:
            self.assertFalse((run1_dir / "run.lock").exists())
            if poll_no == 1:
                j = json.loads((run1_dir / "journal.json").read_text(encoding="utf-8"))
                j.update(phase="ship", status="refused", reason="pr_not_open")
                (run1_dir / "journal.json").write_text(json.dumps(j), encoding="utf-8")

        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=close_pr,
        )
        res, stderr = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
        )
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(len(clock.sleeps), 1)
        self.assertFalse((run1_dir / "run.lock").exists())
        self.assertIn("dead-pr-1", stderr)
        self.assertIn("17", stderr)
        self.assertIn("phase=ship", stderr)
        self.assertIn("status=waiting", stderr)
        self.assertIn("go --resume dead-pr-1", stderr)

        # A PR mentioned only in a merge attempt remains open until settled.
        run1b_dir = self._make_peer_run(
            "dead-ledger-pr",
            started_at=1_700_000_001.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            ledger_events=[
                {"type": "submit", "node": "dead-ledger-pr-1-impl", "node_type": "implement", "status": "submitted", "attempt": 1, "fence": 1, "sample_ref": "ctx_1"},
                {"type": "receipt", "node": "dead-ledger-pr-1-impl", "node_type": "implement", "status": "completed", "state": "completed", "exit_code": 0, "attempt": 1, "fence": 1, "sample_ref": "ctx_1"},
                {"type": "merge", "node": "dead-ledger-pr-1-impl", "status": "stopped", "reason": "conflict", "pr_number": 23},
            ],
        )
        clock_b = _FakeClock(1_700_000_020.0)

        def close_ledger_pr(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                j = json.loads((run1b_dir / "journal.json").read_text(encoding="utf-8"))
                j["merges"] = {"23": self.current_base}
                (run1b_dir / "journal.json").write_text(json.dumps(j), encoding="utf-8")

        deps_b = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock_b,
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=close_ledger_pr,
        )
        res_b, err_b = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps_b)
        )
        self.assertEqual(res_b["reason"], "awaiting_ship")
        self.assertEqual(len(clock_b.sleeps), 1)
        self.assertIn("23", err_b)

    def test_e2_dead_process_writer_sent_no_open_pr_vs_in_flight(self) -> None:
        # Case 1: dead, writer sent and settled with failed receipt, no open PR -> run 2 goes on without waiting.
        settled_dir = self._make_peer_run(
            "dead-settled",
            started_at=1_700_000_000.0,
            phase="drive",
            status="refused",
            reason="writer_failed",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            ledger_events=[
                {"type": "submit", "node": "dead-settled-1-impl", "node_type": "implement", "status": "submitted", "attempt": 1, "fence": 1, "sample_ref": "ctx_s1"},
                {"type": "receipt", "node": "dead-settled-1-impl", "node_type": "implement", "status": "failed", "state": "failed", "exit_code": 1, "attempt": 1, "fence": 1, "sample_ref": "ctx_s1"},
            ],
        )
        clock1 = _FakeClock(1_700_000_010.0)
        deps1 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock1,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        res1, err1 = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps1)
        )
        self.assertEqual((res1["phase"], res1["status"], res1["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(clock1.sleeps, [])
        self.assertEqual(err1, "")
        # Read-only ledger read must never create peer's ledger.jsonl.lock.
        self.assertFalse((settled_dir / "engine" / "ledger.jsonl.lock").exists())

        # Case 2: dead, writer still in flight (no terminal receipt) -> run 2 waits!
        self._make_peer_run(
            "dead-inflight",
            started_at=1_700_000_001.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            ledger_events=[
                {"type": "submit", "node": "dead-inflight-1-impl", "node_type": "implement", "status": "submitted", "attempt": 1, "fence": 1, "sample_ref": "ctx_f1"},
                {"type": "unknown_submitted", "node": "dead-inflight-1-impl", "reason": "worker_start_timeout", "attempt": 1, "fence": 1, "sample_ref": "ctx_f1"},
                {"type": "worker_release", "node": "dead-inflight-1-impl", "status": "operator_override", "attempt": 1, "fence": 1, "sample_ref": "ctx_f1"},
            ],
        )
        clock2 = _FakeClock(1_700_000_020.0)
        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock2,
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res2, err2 = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2)
        )
        self.assertEqual((res2["status"], res2["reason"]), ("waiting", "awaiting_files"))
        self.assertIn("dead-inflight", err2)
        self.assertIn("go --resume dead-inflight", err2)

        # Case 2b: dead, real unknown_submitted (worker may have been submitted) without receipt -> run 2 waits!
        self._make_peer_run(
            "dead-unknown-sub",
            started_at=1_700_000_001.5,
            phase="drive",
            status="refused",
            reason="orca_submit_timeout",
            plan_specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            ledger_events=[
                {"type": "unknown_submitted", "node": "dead-unknown-sub-1-impl", "node_type": "implement", "state": "unknown_submitted", "status": "needs_you", "reason": "orca_submit_timeout", "attempt": 1, "fence": 1},
            ],
        )
        deps2b = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_025.0),
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res2b, err2b = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2b)
        )
        self.assertEqual((res2b["status"], res2b["reason"]), ("waiting", "awaiting_files"))
        self.assertIn("dead-unknown-sub", err2b)

        # Case 2c: unreadable/symlink run.lock probe cannot tell -> treat settled dead run as not finished and name it.
        symlink_lock = settled_dir / "run.lock"
        symlink_lock.symlink_to(self.tmp / "nonexistent-lock-target")
        deps2c = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_026.0),
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res2c, err2c = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2c)
        )
        self.assertEqual((res2c["status"], res2c["reason"]), ("waiting", "awaiting_files"))
        self.assertIn("dead-settled", err2c)
        symlink_lock.unlink()

        # Case 3: dead, routing-only unknown_submitted marker (no worker submitted) does not count as a writer, so the dead run is skipped.
        self._make_peer_run(
            "dead-route-only",
            started_at=1_700_000_002.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "shared", "allowed_files": ["src/pkg/shared.py"]}],
            ledger_events=[
                {"type": "unknown_submitted", "node": "dead-route-only-1-rev", "node_type": "review", "state": "unknown_submitted", "status": "needs_you", "reason": "needs_human: no_eligible_review_lane", "attempt": 1, "fence": 1},
            ],
        )
        clock3 = _FakeClock(1_700_000_030.0)
        deps3 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock3,
            specs=[{"id": "shared", "allowed_files": ["src/pkg/shared.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res3, err3 = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps3)
        )
        self.assertEqual((res3["status"], res3["reason"]), ("waiting", "awaiting_ship"))
        self.assertNotIn("dead-route-only", err3)

    def test_f_unreadable_journal_waits_and_names_path_and_skips_non_entry_and_dedupes(self) -> None:
        # Register a non-entry state directory (must be skipped).
        non_entry = self.tmp / "plain-workro-state"
        non_entry.mkdir()
        host_reservations.register_state_dir(non_entry, config_dir=self.cfg)

        # Subtest 1: corrupt JSON journal, registered under two engine dirs (engine + engine-w2) -> deduplicated once.
        bad_dir = self._make_peer_run(
            "bad-json-1",
            started_at=1_700_000_000.0,
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            extra_engine_dirs=("engine-w2",),
        )
        bad_jpath = bad_dir / "journal.json"
        bad_jpath.write_text("{not valid json", encoding="utf-8")

        deps1 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_010.0),
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res1, err1 = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps1)
        )
        self.assertEqual((res1["status"], res1["reason"]), ("waiting", "awaiting_files"))
        self.assertIn(os.path.realpath(bad_jpath), err1)
        self.assertEqual(len([ln for ln in err1.splitlines() if "entry_wait:" in ln]), 1, err1)

        # Subtest 2: symlink journal.json -> also treated as unreadable and named.
        target_doc = self.tmp / "real-journal.json"
        target_doc.write_text(json.dumps({"run": "bad-json-1", "repo": REPO, "phase": "split", "status": "refused"}), encoding="utf-8")
        bad_jpath.unlink()
        bad_jpath.symlink_to(target_doc)

        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_020.0),
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        res2, err2 = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2)
        )
        self.assertEqual((res2["status"], res2["reason"]), ("waiting", "awaiting_files"))
        self.assertIn(os.path.join(os.path.realpath(bad_dir), "journal.json"), err2)

    def test_dead_unsent_split_and_missing_journal_follow_lock(self):
        peer = self._make_peer_run("unsent", phase="split", status="done")
        for missing in (False, True):
            if missing:
                (peer / "journal.json").unlink()
            for held in (False, True):
                with self.subTest(missing=missing, held=held):
                    deps = self._wait_deps()
                    with self._hold_run_lock(peer) if held else contextlib.nullcontext():
                        result, _ = self._start(deps)
                    self.assertEqual(result["reason"], "awaiting_files" if held else "awaiting_ship")
                    self.assertEqual(bool(deps.drive_journals), not held)
                    self.assertFalse(deps.gh_calls)
                    # The next subcase must observe only the original peer.
                    for journal in (self.state / "entry").glob("*/journal.json"):
                        if journal.parent != peer:
                            journal.unlink()

    def test_g_post_wait_new_main_fails_scope_and_plan_check_before_writer(self) -> None:
        # Scope check fails at new main after run 1 adds a reference to `shared_helper` outside run 2's allowed_files.
        run1_dir = self._make_peer_run(
            "run-g1",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        clock = _FakeClock(1_700_000_010.0)
        lock_ctx = self._hold_run_lock(run1_dir)
        lock_ctx.__enter__()
        released = [False]

        def merge_breaking_main(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                self._write_repo_files({"src/pkg/beta.py": "from pkg.alpha import shared_helper\nb = shared_helper()\n"})
                self.current_base = self._commit("add-outside-ref")
                j1 = json.loads((run1_dir / "journal.json").read_text(encoding="utf-8"))
                j1.update(
                    phase="ship",
                    status="waiting",
                    children=[{"task": "alpha", "pr": 31, "spec": j1["specs"][0]}],
                    merges={"31": self.current_base},
                )
                (run1_dir / "journal.json").write_text(json.dumps(j1), encoding="utf-8")
                lock_ctx.__exit__(None, None, None)
                released[0] = True

        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{
                "id": "alpha",
                "allowed_files": ["src/pkg/alpha.py"],
                "task_prompt": "Change `shared_helper` in alpha.\n",
            }],
            base_sha_fn=lambda: self.current_base,
            on_sleep=merge_breaking_main,
        )
        try:
            res, _ = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        finally:
            if not released[0]:
                lock_ctx.__exit__(None, None, None)

        self.assertEqual((res["phase"], res["status"], res["reason"], entry.exit_code(res)), ("drive", "refused", "scope", 1))
        run2_dir, = [p for p in (self.state / "entry").iterdir() if p != run1_dir]
        self.assertIn("go '<req>'", res["next_command"])
        self.assertNotIn(f"--resume {run2_dir.name}", res["next_command"])
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))
        self.assertEqual(sum(c[0] == "split" for c in deps.calls), 1)

        # Neither a failed scope check nor an unavailable base clears the pending check.
        run2_dir, = [p for p in (self.state / "entry").iterdir() if p != run1_dir]
        plan_spec = run2_dir / "plan" / "alpha.json"
        widened = json.loads(plan_spec.read_text())
        widened["allowed_files"].append("src/pkg/beta.py")
        entry._write_json(plan_spec, widened)
        with mock.patch.object(deps, "base_sha", side_effect=entry.PhaseRefused("base_sha_unavailable")):
            self.assertEqual(self._resume(run2_dir.name, deps)[0]["reason"], "base_sha_unavailable")
        # The plan copy allows the new reference. The effective wave copy still refuses.
        self.assertEqual(self._resume(run2_dir.name, deps)[0]["reason"], "scope")
        self.assertFalse(deps.drive_journals)
        wave_spec = run2_dir / "alpha.spec.json"
        widened["task_file"] = "plan/alpha.md"
        entry._write_json(wave_spec, widened)
        self.assertEqual(self._resume(run2_dir.name, deps)[0]["reason"], "awaiting_ship")
        self.assertEqual(deps.drive_journals[0]["base_sha"], self.current_base)

        # Plan check refusal after wait clears (corrupt spec overlap in plan_dir).
        run1b_dir = self._make_peer_run(
            "run-g2",
            started_at=1_700_000_001.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "shared", "allowed_files": ["src/pkg/shared.py"]}],
        )
        clock2 = _FakeClock(1_700_000_020.0)
        lock2 = self._hold_run_lock(run1b_dir)
        lock2.__enter__()
        rel2 = [False]

        def clear_and_break_plan(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                run2_dir = next(
                    p for p in (self.state / "entry").iterdir()
                    if p.name not in ("run-g1", "run-g2") and (p / "plan" / "s1.json").exists()
                )
                # Inject a duplicate conflicting task into plan_dir to trigger plan_check file_overlap.
                (run2_dir / "plan" / "s2.md").write_text("Overlap.\n", encoding="utf-8")
                (run2_dir / "plan" / "s2.json").write_text(json.dumps({
                    "id": "s2", "title": "S2", "task_file": "s2.md",
                    "allowed_files": ["src/pkg/shared.py"], "verify": ["python3 scripts/leak_scan.py"],
                    "risk": "normal", "depends_on": [],
                }), encoding="utf-8")
                j = json.loads((run1b_dir / "journal.json").read_text(encoding="utf-8"))
                j.update(
                    phase="ship",
                    status="waiting",
                    children=[{"task": "shared", "pr": 32, "spec": j["specs"][0]}],
                    merges={"32": self.current_base},
                )
                (run1b_dir / "journal.json").write_text(json.dumps(j), encoding="utf-8")
                lock2.__exit__(None, None, None)
                rel2[0] = True

        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock2,
            specs=[{"id": "s1", "allowed_files": ["src/pkg/shared.py"], "task_prompt": "Update shared.\n"}],
            base_sha_fn=lambda: self.current_base,
            on_sleep=clear_and_break_plan,
        )
        try:
            res2, _ = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps2)
            )
        finally:
            if not rel2[0]:
                lock2.__exit__(None, None, None)

        self.assertEqual((res2["phase"], res2["status"], res2["reason"]), ("drive", "refused", "file_overlap"))
        self.assertIn("go '<req>'", res2["next_command"])
        self.assertNotIn("--resume", res2["next_command"])
        self.assertFalse(any(c[0] == "drive" for c in deps2.calls))
        self.assertEqual(sum(c[0] == "split" for c in deps2.calls), 1)

    def test_g2_post_wait_git_failure_resumes_then_rechecks(self) -> None:
        run1_dir = self._make_peer_run(
            "run-g2-peer",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        clock = _FakeClock(1_700_000_010.0)
        lock_ctx = self._hold_run_lock(run1_dir)
        lock_ctx.__enter__()
        released = [False]
        sleeps: list[float] = []

        def clear_peer(_poll_no: int, _secs: float) -> None:
            j1 = json.loads((run1_dir / "journal.json").read_text(encoding="utf-8"))
            j1.update(
                phase="ship",
                status="waiting",
                children=[{"task": "alpha", "pr": 33, "spec": j1["specs"][0]}],
                merges={"33": self.current_base},
            )
            (run1_dir / "journal.json").write_text(json.dumps(j1), encoding="utf-8")
            lock_ctx.__exit__(None, None, None)
            released[0] = True

        deps = _WaitDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
            on_sleep=clear_peer,
        )
        patcher, git_calls = _failing_git("ls-tree", 1000)
        sleep_patch = mock.patch.object(intake_split, "_sleep", sleeps.append)
        try:
            with patcher, sleep_patch:
                res, err = self._run_with_stderr(
                    lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
                )
        finally:
            if not released[0]:
                lock_ctx.__exit__(None, None, None)

        run2_dir, = [p for p in (self.state / "entry").iterdir() if p != run1_dir]
        self.assertEqual((res["phase"], res["status"], res["reason"], entry.exit_code(res)),
                         ("drive", "refused", "scope_unverified", 1))
        self.assertIn(f"--resume {run2_dir.name}", res["next_command"])
        self.assertNotIn("go '<req>'", res["next_command"])
        self.assertIn("split refused (scope_unverified):", err)
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))
        self.assertGreaterEqual(len(git_calls), intake_split._SCOPE_TRIES)
        self.assertEqual(sleeps, [intake_split._SCOPE_PAUSE_S] * (intake_split._SCOPE_TRIES - 1))

        deps2 = _WaitDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=_FakeClock(1_700_000_020.0),
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        res2, err2 = self._run_with_stderr(lambda: entry.resume(run2_dir.name, state_root=self.state, deps=deps2))
        self.assertEqual((res2["phase"], res2["status"], res2["reason"]), ("drive", "waiting", "awaiting_ship"), err2)
        self.assertEqual(len(deps2.drive_journals), 1)
        self.assertEqual(deps2.drive_journals[0]["base_sha"], self.current_base)

    def test_h_killed_during_wait_resumes_and_keeps_started_at(self) -> None:
        class _Killed(BaseException):
            pass

        run1_dir = self._make_peer_run(
            "run-h1",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        start_ts = 1_700_000_100.0
        clock = _FakeClock(start_ts)

        def kill_on_sleep(_poll: int, _secs: float) -> None:
            raise _Killed()

        deps1 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=kill_on_sleep,
        )
        with self._hold_run_lock(run1_dir), self.assertRaises(_Killed):
            self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps1)
            )

        run2_dir = next(p for p in (self.state / "entry").iterdir() if p.name != "run-h1")
        j_before = json.loads((run2_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j_before["started_at"], start_ts)
        self.assertEqual(j_before["phase"], "drive")
        self.assertEqual((j_before["status"], j_before["reason"]), ("waiting", "awaiting_files"))

        # Another run starts AFTER run 2's original start_ts but BEFORE run 2 resumes; run 2 must NOT wait for it.
        run3_dir = self._make_peer_run(
            "run-h3",
            started_at=1_700_000_200.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        # Resume at a much later wall-clock time while run-h1 and run-h3 are both active.
        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_500.0),
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=0.0,
        )
        with self._hold_run_lock(run1_dir), self._hold_run_lock(run3_dir):
            res2, err2 = self._run_with_stderr(
                lambda: entry.resume(run2_dir.name, state_root=self.state, deps=deps2)
            )
        self.assertEqual((res2["phase"], res2["status"], res2["reason"]), ("drive", "waiting", "awaiting_files"))
        self.assertIn("run-h1", err2)
        self.assertNotIn("run-h3", err2)
        j_after = json.loads((run2_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j_after["started_at"], start_ts)

    def test_i_deadline_passes_returns_awaiting_files_and_resume_keeps_started_at(self) -> None:
        run1_dir = self._make_peer_run(
            "run-i1",
            started_at=1_700_000_000.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        start_ts = 1_700_000_050.0
        clock = _FakeClock(start_ts)
        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
            deadline=10.0,
            poll_interval=4.0,
        )
        with self._hold_run_lock(run1_dir):
            res, _ = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        run2_dir = next(p for p in (self.state / "entry").iterdir() if p.name != "run-i1")
        self.assertEqual((res["phase"], res["status"], res["reason"], entry.exit_code(res)), ("drive", "waiting", "awaiting_files", 20))
        self.assertEqual(res["next_command"], deps.resume_command({"run": run2_dir.name}))
        self.assertEqual(clock.sleeps, [4.0, 4.0, 2.0])
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))

        # Resume while still blocked -> enters wait again and preserves original started_at.
        clock2 = _FakeClock(1_700_000_200.0)
        deps2 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock2,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=4.0, poll_interval=4.0,
        )
        with self._hold_run_lock(run1_dir):
            res2, _ = self._run_with_stderr(
                lambda: entry.resume(run2_dir.name, state_root=self.state, deps=deps2)
            )
        self.assertEqual((res2["status"], res2["reason"], entry.exit_code(res2)), ("waiting", "awaiting_files", 20))
        self.assertEqual(clock2.sleeps, [4.0])
        j2 = json.loads((run2_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j2["started_at"], start_ts)

        # After run 1 merges and main advances, resuming run 2 refreshes base_sha and drives.
        self._write_repo_files({"src/pkg/alpha.py": "def shared_helper():\n    return 9\n"})
        self.current_base = self._commit("run-i1-merged")
        j1 = json.loads((run1_dir / "journal.json").read_text(encoding="utf-8"))
        j1.update(
            phase="ship",
            status="waiting",
            children=[{"task": "alpha", "pr": 41, "spec": j1["specs"][0]}],
            merges={"41": self.current_base},
        )
        (run1_dir / "journal.json").write_text(json.dumps(j1), encoding="utf-8")

        deps3 = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_300.0),
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, deadline=4.0,
        )
        res3, _ = self._run_with_stderr(
            lambda: entry.resume(run2_dir.name, state_root=self.state, deps=deps3)
        )
        self.assertEqual((res3["phase"], res3["status"], res3["reason"]), ("drive", "waiting", "awaiting_ship"))
        j3 = json.loads((run2_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual((j3["started_at"], j3["base_sha"]), (start_ts, self.current_base))

    def test_j_deferred_wave_holds_shared_file(self) -> None:
        # Run 1 wave 1 only touches alpha.py and is ALREADY merged, but deferred task beta holds shared.py.
        run1_dir = self._make_peer_run(
            "run-j1",
            started_at=1_700_000_000.0,
            phase="ship",
            status="waiting",
            reason="awaiting_ship",
            plan_specs=[
                {"id": "alpha", "allowed_files": ["src/pkg/alpha.py"], "owned_interfaces": ["pkg.alpha"]},
                {
                    "id": "beta",
                    "allowed_files": ["src/pkg/shared.py"],
                    "depends_on": [{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}],
                    "imports": ["pkg.alpha"],
                },
            ],
            wave=1,
            wave_spec_ids=["alpha"],
            deferred=["beta"],
            children=[{"task": "alpha", "pr": 51, "spec": str(self.state / "entry/run-j1/alpha.spec.json")}],
            merges={"51": self.sha1},
        )
        clock = _FakeClock(1_700_000_010.0)

        def finish_wave2(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                j1 = json.loads((run1_dir / "journal.json").read_text(encoding="utf-8"))
                j1.update(
                    wave=2,
                    deferred=[],
                    children=[*j1["children"], {"task": "beta", "pr": 52, "spec": str(run1_dir / "beta.spec.json")}],
                    merges={"51": self.sha1, "52": self.sha1},
                )
                (run1_dir / "journal.json").write_text(json.dumps(j1), encoding="utf-8")

        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "shared", "allowed_files": ["src/pkg/shared.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=finish_wave2,
        )
        with self._hold_run_lock(run1_dir):
            res, stderr = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(len(clock.sleeps), 1)
        self.assertIn("run-j1", stderr)
        self.assertIn("src/pkg/shared.py", stderr)

    def test_k_run_alone_no_extra_github_no_wait_and_godeps_wiring(self) -> None:
        clock = _FakeClock(1_700_000_000.0)
        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        res, stderr = self._run_with_stderr(
            lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
        )
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(deps.gh_calls, [])
        self.assertEqual(sum(c[0] == "base_sha" for c in deps.calls), 1)
        self.assertEqual(stderr, "")
        reg = self._registry_doc()
        self.assertEqual(reg["entries"], {})
        self.assertEqual(len(reg["state_dirs"]), 1)

        # Verify _GoDeps exposes the production wiring against WORKRO_CONFIG_DIR without taking a seat.
        args = mock.Mock(resume=None, repo=REPO, state_dir=str(self.state))
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg)}):
            godeps = cli._GoDeps(args, self.state, None, None, None, None)
            self.assertEqual(godeps.wait_deadline, entry_wait.DEFAULT_WAIT_DEADLINE_S)
            extra_eng = self.state / "entry" / "probe-run" / "engine"
            extra_eng.mkdir(parents=True)
            godeps.announce_state_dir(str(extra_eng))
            peers = godeps.peer_state_dirs()
        self.assertIn(os.path.realpath(extra_eng), peers)
        self.assertEqual(self._registry_doc()["entries"], {})

    def test_remote_pr_states_and_minute_refresh(self):
        deps = self._wait_deps(deadline=125, poll_interval=5)
        self._make_peer_run("peer", phase="ship", plan_specs=deps._specs, children=[{"pr": 17}])
        # Resume the same waiting run between cases. A disjoint peer must never be queried.
        self._make_peer_run("disjoint", phase="ship", plan_specs=[{"id": "beta", "allowed_files": ["beta.py"]}],
                            children=[{"pr": 29}])
        calls = []
        def pull(repo, pr):
            self.assertEqual((repo, pr), (REPO, 17))
            calls.append(deps.clock())
            if len(calls) == 1:
                return {"state": "open"}
            raise OSError("fixture unavailable")

        deps.pull = pull
        res, msg = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertEqual([t - calls[0] for t in calls], [0, 60, 120])
        self.assertIn("could not read pull request #17", msg)
        self.assertEqual(msg.count("entry_wait:"), 1)
        self.assertFalse(deps.drive_journals)
        waiting = next(p for p in (self.state / "entry").iterdir() if p.name not in ("peer", "disjoint"))
        for state in ({"state": "closed", "merged": True}, {"state": "closed", "merged": False}):
            with self.subTest(state=state):
                deps = self._wait_deps()
                deps.pull = mock.Mock(return_value=state)
                res, msg = self._resume(waiting.name, deps)
                deps.pull.assert_called_once_with(REPO, 17)
                self.assertEqual((res["reason"], msg, deps._clock.sleeps), ("awaiting_ship", "", []))
                # Return this synthetic caller to drive for the next case.
                jpath = waiting / "journal.json"
                doc = json.loads(jpath.read_text())
                doc.update(phase="drive", status="running", reason="", children=[])
                entry._write_json(jpath, doc)

    def test_dead_blocker_with_unreadable_ledger_and_stable_diagnostic(self):
        with contextlib.ExitStack() as stack:
            def acquire(poll, seconds):
                if poll == 1:
                    stack.enter_context(self._hold_run_lock(peer))
            deps = self._wait_deps(deadline=9, poll_interval=3, on_sleep=acquire)
            peer = self._make_peer_run("peer", phase="ship", plan_specs=deps._specs, children=[{"pr": 17}])
            ledger = peer / "engine" / "ledger.jsonl"
            ledger.write_text("{")
            res, msg = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertEqual(msg.count("entry_wait:"), 1)
        for snippet in ("dead run peer", "phase=ship", "status=running", "#17", str(ledger), "go --resume peer"):
            self.assertIn(snippet, msg)

    def test_standalone_engine_and_partial_plan(self):
        engine = self.tmp / "standalone" / "engine"
        engine.mkdir(parents=True)
        entry._write_json(engine.parent / "journal.json", {"jobs": []})
        host_reservations.register_state_dir(engine, config_dir=self.cfg)
        deps = self._wait_deps()
        peer = self._make_peer_run("partial", plan_specs=[{"id": "other", "allowed_files": ["other.py"]}], wave_spec_ids=[])
        with self._hold_run_lock(peer):
            res, msg = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertIn("partial", msg)
        self.assertNotIn("standalone", msg)
        self.assertFalse(deps.gh_calls)

    def test_dead_prior_wave_and_peer_exit_during_observation(self):
        deps = self._wait_deps()
        basis = dict(node="first-1-impl", node_type="implement", attempt=1, fence=1, sample_ref="attempt-one")
        settled = [dict(basis, type="submit", status="submitted"),
                   dict(basis, type="receipt", status="completed", state="completed", exit_code=0)]
        peer = self._make_peer_run("first", plan_specs=deps._specs, ledger_events=settled)
        inspect = entry_wait._inspect_peer_ledgers
        with contextlib.ExitStack() as stack:
            stack.enter_context(self._hold_run_lock(peer))
            def publish_then_exit(doc, dirs):
                snapshot = inspect(doc, dirs)
                with (peer / "engine/ledger.jsonl").open("a") as ledger:
                    print(json.dumps(dict(basis, type="pr_opened", pr_number=31)), file=ledger)
                entry._write_json(peer / "journal.json", dict(doc, phase="ship", children=[{"pr": 31}]))
                stack.close()
                return snapshot
            with mock.patch.object(entry_wait, "_inspect_peer_ledgers", side_effect=publish_then_exit):
                result, _ = self._start(deps)
        self.assertEqual(result["reason"], "awaiting_files")
        caller = next(p.name for p in (self.state / "entry").iterdir() if p != peer)
        res, msg = self._resume(caller, deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertIn("#31", msg)
        jpath = peer / "journal.json"
        doc = json.loads(jpath.read_text())
        new_engine = peer / "engine-w2"
        new_engine.mkdir()
        host_reservations.register_state_dir(new_engine, config_dir=self.cfg)
        entry._write_json(jpath, dict(doc, wave=2, phase="drive", state_dir=str(new_engine), merges={"31": self.sha1}))
        self.assertEqual(self._resume(caller, deps)[0]["reason"], "awaiting_ship")

    def test_registered_before_handoff_journal_publication(self):
        deps = self._wait_deps()
        other = self._wait_deps(clock=_FakeClock(deps.clock() + 5))
        write = entry._write_json
        def publish(path, journal):
            write(path, journal)
            if path.name == "journal.json" and path.parent.name == "first" and journal["phase"] == "handoff":
                with mock.patch.object(entry.secrets, "token_hex", return_value="second"):
                    res, msg = self._start(other)
                self.assertEqual(res["reason"], "awaiting_files")
                self.assertIn("first", msg)
        with mock.patch.object(entry.secrets, "token_hex", return_value="first"), mock.patch.object(entry, "_write_json", publish):
            res, _ = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertFalse(other.drive_journals)

    def test_late_wakeup_after_peer_cleared_returns_wait(self):
        def wake_late(_poll, _seconds):
            deps._clock.now += 1
            jpath = peer / "journal.json"
            entry._write_json(jpath, dict(json.loads(jpath.read_text()), status="refused"))
        deps = self._wait_deps(deadline=1, on_sleep=wake_late)
        peer = self._make_peer_run("peer", plan_specs=deps._specs)
        with self._hold_run_lock(peer):
            res, _ = self._start(deps)
        self.assertEqual((res["reason"], entry.exit_code(res)), ("awaiting_files", 20))
        self.assertFalse(deps.drive_journals)

    def test_interrupted_wait_refreshes_recorded_checkout_and_pins_base_before_dispatch(self):
        def kill(*_args):
            raise KeyboardInterrupt()

        deps = self._wait_deps(deadline=30, on_sleep=kill)
        peer = self._make_peer_run("peer", plan_specs=deps._specs)
        with self._hold_run_lock(peer), self.assertRaises(KeyboardInterrupt):
            self._start(deps)
        run_dir, = [p for p in (self.state / "entry").iterdir() if p != peer]
        journal_path = run_dir / "journal.json"
        started = json.loads(journal_path.read_text())["started_at"]

        upstream = self.tmp / "upstream"
        self._git("clone", "-q", str(self.repo), str(upstream))
        self._git("remote", "add", "origin", str(upstream))
        (upstream / "change.txt").write_text("new main")
        self._git("-C", str(upstream), "add", "change.txt")
        self._git("-C", str(upstream), "commit", "-qm", "advance main")
        sha = self._git("-C", str(upstream), "rev-parse", "HEAD")
        # The config checkout has the new commit. The checkout in the journal
        # must receive it before the scope check and dispatch.
        entry._write_json(self.cfg / "local-exec.json", {"repos": {REPO: str(upstream)}})
        peer_path = peer / "journal.json"
        entry._write_json(peer_path, dict(json.loads(peer_path.read_text()), phase="ship", children=[{"pr": 11}], merges={"11": sha}))

        def dispatch(batch, specs, journal):
            self.assertEqual(self._git("rev-parse", "--verify", f"{sha}^{{commit}}"), sha)
            self.assertEqual(json.loads(journal_path.read_text())["base_sha"], sha)
            row = dict(type="submit", node=f"{batch}-1-impl", node_type="implement", status="submitted", sha=sha)
            opened = dict(type="pr_opened", node=row["node"], status="opened", pr_number=12, repo=REPO, sha=self.sha1)
            ledger = Path(journal["state_dir"]) / "ledger.jsonl"
            ledger.write_text("".join(json.dumps(e) + "\n" for e in (row, opened)))
            return deps.drive(batch, specs, journal)

        def stop_after_result(stage, *, phase, **kwargs):
            if stage == "after_result" and phase == "drive":
                self.assertEqual(kwargs["result"]["reason"], "awaiting_ship")
                kill()

        args = mock.Mock(resume=run_dir.name, repo=None)
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg)}):
            go = cli._GoDeps(args, self.state, None, None, None, None)
            go.prepare_engine = None
            go.checkpoint = stop_after_result
            with mock.patch.object(go, "drive", side_effect=dispatch), self.assertRaises(KeyboardInterrupt):
                self._resume(run_dir.name, go)
            go.checkpoint = None
            with mock.patch.object(go, "base_sha", side_effect=AssertionError("writer already started")):
                res, _ = self._resume(run_dir.name, go)
        self.assertEqual((res["reason"], res["updates"]["base_sha"]), ("awaiting_ship", sha))
        journal = json.loads(journal_path.read_text())
        self.assertEqual((journal["started_at"], journal["base_sha"], journal["children"][0]["base_sha"]), (started, sha, sha))

    def test_hermetic_deps_without_peer_methods_and_legacy_self_resume(self) -> None:
        # When peer discovery methods are absent on deps, no registry is opened or created even if WORKRO_CONFIG_DIR is set.
        fresh_cfg = self.tmp / "unused-cfg"
        fresh_cfg.mkdir()

        class _HermeticDeps:
            def __init__(self, repo_path: Path, sha: str) -> None:
                self.repo_path = repo_path
                self.sha = sha
                self.phases = {
                    "handoff": lambda rd, j, *, deps: dict(phase="handoff", status="done", reason="", next_command="", updates={}),
                    "ship": lambda rd, j, *, deps: dict(phase="ship", status="done", reason="ok", next_command="", updates={}),
                }

            def lock(self, _run_dir: Path):
                return contextlib.nullcontext()

            def checkout(self, _repo: str) -> str:
                return str(self.repo_path)

            def base_sha(self, _repo: str) -> str:
                return self.sha

            def split(self, goal_path, repo, checkout, base_sha, plan_dir, risk):
                plan_dir = Path(plan_dir)
                plan_dir.mkdir(parents=True, exist_ok=True)
                (plan_dir / "alpha.md").write_text("Task alpha\n", encoding="utf-8")
                doc = {"id": "alpha", "title": "Alpha", "task_file": "alpha.md", "allowed_files": ["src/pkg/alpha.py"], "verify": ["python3 scripts/leak_scan.py"], "risk": risk, "depends_on": []}
                (plan_dir / "alpha.json").write_text(json.dumps(doc), encoding="utf-8")
                return [dict(doc, task_file="plan/alpha.md")]

            def drive(self, run_id, specs, journal):
                return [dict(task="alpha", child_run=f"{run_id}-1", spec=specs[0], pr=99, head="deadbeef" * 5, base_sha=journal["base_sha"], risk="normal")]

            def manual_command(self, phase, journal):
                return f"manual {phase} {journal['run']}"

        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(fresh_cfg)}):
            res = entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=_HermeticDeps(self.repo, self.sha1))
        self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertFalse((fresh_cfg / host_reservations.REGISTRY_FILENAME).exists())

        # Legacy journal (no started_at key) resumes through drive without adding started_at or raising invalid_phase_result.
        leg_dir = self._make_peer_run(
            "self-legacy",
            started_at=None,
            phase="drive",
            status="running",
            plan_specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
        )
        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=_FakeClock(1_700_000_500.0),
            specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
            base_sha_fn=lambda: self.current_base,
        )
        res_leg, _ = self._run_with_stderr(
            lambda: entry.resume("self-legacy", state_root=self.state, deps=deps)
        )
        self.assertEqual((res_leg["phase"], res_leg["status"], res_leg["reason"]), ("drive", "waiting", "awaiting_ship"))
        j_leg = json.loads((leg_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertNotIn("started_at", j_leg)


if __name__ == "__main__":
    unittest.main()
