"""Retry host-reservation lock failures while reading peer run lists during go wait."""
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
from tests.test_s1b_entry import pause_after_drive
from workro import cli, entry, entry_wait, host_reservations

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


class _PeerRetryGoDeps:
    """Entry deps with production peer-list retry wired through :class:`cli._GoDeps`."""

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
    ) -> None:
        self._state_root = str(root)
        self._test_clock = clock
        self._repo_path = repo_path
        self._specs = specs
        self._base_sha_fn = base_sha_fn
        self.wait_deadline = deadline
        self.wait_poll_interval = poll_interval
        self.calls: list[tuple] = []
        self.peer_reads: list[float] = []
        self.phases = {"handoff": self.handoff, "ship": self.ship}
        args = mock.Mock(resume=None, repo=REPO)
        self._go = cli._GoDeps(args, root, None, None, None, None)
        self._go.wait_deadline = deadline
        self._go.wait_poll_interval = poll_interval

    def clock(self) -> float:
        return self._test_clock()

    def sleep(self, seconds: float) -> None:
        self._test_clock.sleep(seconds)

    def _wire_go(self) -> None:
        self._go.clock = self.clock
        self._go.sleep = self.sleep
        self._go.wait_deadline = self.wait_deadline
        self._go.wait_poll_interval = self.wait_poll_interval

    def announce_state_dir(self, state_dir: str) -> None:
        self._wire_go()
        self._go.announce_state_dir(state_dir)

    def peer_state_dirs(self):
        self.peer_reads.append(self.clock())
        self._wire_go()
        return self._go.peer_state_dirs()

    def lock(self, run_dir: Path):
        create = not (run_dir / "journal.json").exists()
        return cli._GoRunLock(Path(run_dir), create=create)

    def checkout(self, repo: str) -> str:
        return str(self._repo_path)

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
        return [
            dict(
                task=Path(s).stem.removesuffix(".spec"),
                child_run=f"{run_id}-{i}",
                spec=s,
                pr=10 + i,
                head="deadbeef" * 5,
                base_sha=journal["base_sha"],
                risk=json.loads(Path(s).read_text(encoding="utf-8"))["risk"],
            )
            for i, s in enumerate(specs, 1)
        ]

    def ship(self, run_dir: Path, journal: dict, *, deps) -> dict:
        return dict(phase="ship", status="done", reason="deployed", next_command="", updates={})

    def pull(self, repo: str, pr: int):
        return {"state": "open", "merged": False}

    def resume_command(self, journal=None) -> str:
        run_id = journal["run"] if isinstance(journal, dict) and journal.get("run") else ""
        return f"workro --state-dir {self._state_root} go --resume {run_id}"

    def manual_command(self, phase: str, journal: dict) -> str:
        if phase == "go":
            return f"workro --state-dir {self._state_root} go '<req>' --repo {journal['repo']}"
        return self.resume_command(journal)


class GoPeerListRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-peer-retry-")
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
                "src/pkg/alpha.py": "a = 1\n",
                "scripts/leak_scan.py": "import sys\nsys.exit(0)\n",
            }
        )
        self.sha1 = self._commit("initial")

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

    def _make_peer(
        self,
        run_id: str,
        *,
        started_at: float = 1_700_000_000.0,
        allowed_files: list[str],
    ) -> Path:
        run_dir = self.state / "entry" / run_id
        plan_dir = run_dir / "plan"
        eng_dir = run_dir / "engine"
        plan_dir.mkdir(parents=True)
        eng_dir.mkdir(parents=True)
        (run_dir / "goal.md").write_text(GOAL, encoding="utf-8")
        spec_id = "peer_task"
        prompt = plan_dir / f"{spec_id}.md"
        prompt.write_text("peer\n", encoding="utf-8")
        doc = {
            "id": spec_id,
            "title": "Peer",
            "risk": "normal",
            "verify": ["python3 scripts/leak_scan.py"],
            "depends_on": [],
            "allowed_files": allowed_files,
            "task_file": prompt.name,
        }
        (plan_dir / f"{spec_id}.json").write_text(json.dumps(doc), encoding="utf-8")
        wpath = run_dir / f"{spec_id}.spec.json"
        wpath.write_text(json.dumps({**doc, "task_file": f"plan/{prompt.name}"}), encoding="utf-8")
        journal = dict(
            run=run_id,
            repo=REPO,
            checkout=str(self.repo),
            base_sha=self.sha1,
            risk="normal",
            goal_file="goal.md",
            origin=None,
            phase="drive",
            status="running",
            reason="",
            next_command="",
            state_dir=str(eng_dir),
            plan_dir=str(plan_dir),
            specs=[str(wpath)],
            wave=1,
            wave_specs=[str(wpath)],
            deferred=[],
            children=[],
            merges={},
            hosts=[],
            engine_commit="",
            engine_prepared=False,
            started_at=started_at,
        )
        (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
        host_reservations.register_state_dir(eng_dir, config_dir=self.cfg)
        return run_dir

    def _deps(self, clock: _FakeClock, **kw):
        specs = kw.pop("specs", [{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}])
        return _PeerRetryGoDeps(
            self.state,
            self.cfg,
            self.repo,
            clock=clock,
            specs=specs,
            base_sha_fn=lambda: self.sha1,
            **kw,
        )

    @contextlib.contextmanager
    def _hold_run_lock(self, run_dir: Path):
        fd = os.open(run_dir / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(fd)

    def _run(self, deps, *, resume: str | None = None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg)}, clear=False):
                if resume is None:
                    res = entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
                else:
                    res = entry.resume(resume, state_root=self.state, deps=deps)
        return res, err.getvalue()

    def _install_peer_list_lock_gate(
        self,
        deps,
        *,
        failures: int | None = None,
        fail_until_deadline: bool = False,
        on_peer_attempt=None,
    ):
        """Gate only host-lock attempts made while :meth:`peer_state_dirs` runs."""
        peer_list_read = [False]
        remaining = [failures] if failures is not None else None
        peer_lock_attempts = [0]
        real_lock = host_reservations._host_lock
        real_peer = deps.peer_state_dirs

        def peer_list():
            if on_peer_attempt is not None:
                on_peer_attempt(remaining)
            peer_list_read[0] = True
            try:
                return real_peer()
            finally:
                peer_list_read[0] = False

        deps.peer_state_dirs = peer_list

        @contextlib.contextmanager
        def gated_lock(cfg_dir, timeout):
            if peer_list_read[0]:
                peer_lock_attempts[0] += 1
            if peer_list_read[0] and (fail_until_deadline or (remaining is not None and remaining[0] > 0)):
                if remaining is not None:
                    remaining[0] -= 1
                raise host_reservations.HostReservationError(
                    "timed out acquiring reservation lock", code="reservation_lock_timeout"
                )
            with real_lock(cfg_dir, timeout):
                yield

        return peer_list_read, remaining, peer_lock_attempts, gated_lock

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_a_two_blocked_reads_then_continue(self) -> None:
        clock = _FakeClock(1_700_000_100.0)
        deps = self._deps(clock, deadline=60.0, poll_interval=5.0)
        _watch, remaining, attempts, gated_lock = self._install_peer_list_lock_gate(deps, failures=2)

        with mock.patch.object(host_reservations, "_host_lock", gated_lock):
            res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(attempts[0], 3)
        self.assertEqual(remaining[0], 0)
        self.assertEqual(sum(1 for c in deps.calls if c[0] == "drive"), 1)
        self.assertEqual(stderr.count("reservation_lock_timeout"), 1)
        self.assertEqual(stderr.count("workro go:"), 1)

    def test_b_lock_held_until_deadline(self) -> None:
        clock = _FakeClock(1_700_000_100.0)
        deadline = 20.0
        poll = 5.0
        deps = self._deps(clock, deadline=deadline, poll_interval=poll)
        _watch, _rem, _att, gated_lock = self._install_peer_list_lock_gate(deps, fail_until_deadline=True)

        with mock.patch.object(host_reservations, "_host_lock", gated_lock):
            res, stderr = self._run(deps)
        self.assertIn(res["reason"], ("awaiting_files",))
        self.assertEqual(res["status"], "refused")
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))
        self.assertLessEqual(sum(clock.sleeps), deadline)
        self.assertGreaterEqual(clock.now - 1_700_000_100.0, deadline)
        self.assertEqual(stderr.count("workro go:"), 1)

    def test_c_no_dispatch_until_list_readable_then_wait_peer(self) -> None:
        clock = _FakeClock(1_700_000_200.0)
        peer_dir = self._make_peer("older", started_at=1_700_000_000.0, allowed_files=["src/pkg/alpha.py"])
        deps = self._deps(clock, deadline=40.0, poll_interval=4.0)
        drive_during_fail: list[bool] = []

        def on_peer(remaining):
            if remaining is not None and remaining[0] > 0:
                drive_during_fail.append(any(c[0] == "drive" for c in deps.calls))

        _watch, remaining, _att, gated_lock = self._install_peer_list_lock_gate(
            deps, failures=2, on_peer_attempt=on_peer
        )

        with self._hold_run_lock(peer_dir):
            with mock.patch.object(host_reservations, "_host_lock", gated_lock):
                res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertEqual(res["status"], "waiting")
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))
        self.assertFalse(any(drive_during_fail))
        self.assertIn("older", stderr)
        self.assertEqual(remaining[0], 0)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_d_damaged_registry_once_then_continue(self) -> None:
        clock = _FakeClock(1_700_000_300.0)
        deps = self._deps(clock, deadline=30.0, poll_interval=3.0)
        peer_list_read, _remaining, _att, _gate = self._install_peer_list_lock_gate(deps)
        real_read = host_reservations._read_registry_locked
        fails = [1]

        def flaky_read(cfg_dir):
            if not peer_list_read[0]:
                return real_read(cfg_dir)
            if fails[0] > 0:
                fails[0] -= 1
                raise host_reservations.HostReservationError("corrupt", code="registry_unreadable")
            return real_read(cfg_dir)

        with mock.patch.object(host_reservations, "_read_registry_locked", flaky_read):
            res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(sum(1 for c in deps.calls if c[0] == "drive"), 1)
        self.assertEqual(stderr.count("registry_unreadable"), 1)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_e_announce_lock_once_then_other_failure_refused(self) -> None:
        clock = _FakeClock(1_700_000_400.0)
        deps = self._deps(clock, deadline=25.0, poll_interval=5.0)
        real_reg = host_reservations.register_state_dir
        attempts = {"n": 0}
        lock_failed_once = [False]

        def flaky_register(state_dir, **kwargs):
            attempts["n"] += 1
            if not lock_failed_once[0]:
                lock_failed_once[0] = True
                raise host_reservations.HostReservationError(
                    "timed out acquiring reservation lock", code="reservation_lock_timeout"
                )
            return real_reg(state_dir, **kwargs)

        with mock.patch.object(host_reservations, "register_state_dir", flaky_register):
            res, _ = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertGreaterEqual(attempts["n"], 2)
        self.assertTrue(lock_failed_once[0])

        attempts["n"] = 0
        clock2 = _FakeClock(1_700_000_500.0)
        deps2 = self._deps(clock2, deadline=25.0, poll_interval=5.0)

        def bad_register(state_dir, **kwargs):
            raise host_reservations.HostReservationError("corrupt", code="registry_unreadable")

        with mock.patch.object(host_reservations, "register_state_dir", bad_register):
            res2, _ = self._run(deps2)
        self.assertEqual((res2["status"], res2["reason"]), ("refused", "registry_unreadable"))

    def test_f_resume_after_deadline_wait_when_lock_free(self) -> None:
        clock = _FakeClock(1_700_000_600.0)
        deadline = 15.0
        deps = self._deps(clock, deadline=deadline, poll_interval=5.0)
        peer_list_read, _rem, _att, _gated = self._install_peer_list_lock_gate(deps, fail_until_deadline=True)
        busy = [True]
        real_lock_ref = host_reservations._host_lock

        @contextlib.contextmanager
        def lock_while_busy(cfg_dir, timeout):
            if peer_list_read[0] and busy[0]:
                raise host_reservations.HostReservationError(
                    "timed out acquiring reservation lock", code="reservation_lock_timeout"
                )
            with real_lock_ref(cfg_dir, timeout):
                yield

        with mock.patch.object(host_reservations, "_host_lock", lock_while_busy):
            res, _ = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        run_id = next(p.name for p in (self.state / "entry").iterdir())

        busy[0] = False
        clock2 = _FakeClock(clock.now)
        deps2 = self._deps(clock2, deadline=deadline, poll_interval=5.0)
        with mock.patch.object(entry, "_drive", pause_after_drive):
            with mock.patch.object(host_reservations, "_host_lock", real_lock_ref):
                res2, _ = self._run(deps2, resume=run_id)
        self.assertEqual(res2["reason"], "awaiting_ship")


if __name__ == "__main__":
    unittest.main()