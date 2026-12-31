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
from tests._helpers_s1b_entry import pause_after_drive
from workro import cli, entry, host_reservations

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
        self.wait_poll_interval = poll_interval
        self.calls: list[tuple] = []
        self.peer_patch = contextlib.nullcontext()
        self.phases = {"handoff": self.handoff, "ship": self.ship}
        args = mock.Mock(resume=None, repo=REPO)
        self._go = cli._GoDeps(args, root, None, None, None, None)
        self._go.wait_deadline = deadline
        self._go.wait_poll_interval = poll_interval
        self._go.clock, self._go.sleep = self.clock, self.sleep

    def clock(self) -> float:
        return self._test_clock()

    def sleep(self, seconds: float) -> None:
        self._test_clock.sleep(seconds)

    @property
    def wait_deadline(self):
        return self._go.wait_deadline

    def announce_state_dir(self, state_dir: str) -> None:
        self._go.announce_state_dir(state_dir)

    def peer_state_dirs(self):
        with self.peer_patch:
            return self._go.peer_state_dirs()

    def lock(self, run_dir: Path):
        self._go._resuming = (run_dir / "journal.json").exists()
        return self._go.lock(run_dir)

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

    def _fail_peer_locks(self, deps, failures):
        real_lock = host_reservations._host_lock

        def acquire(cfg_dir, timeout):
            if lock.call_count <= failures:
                raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")
            return real_lock(cfg_dir, timeout)

        lock = mock.Mock(side_effect=acquire)
        deps.peer_patch = mock.patch.object(host_reservations, "_host_lock", lock)
        return lock

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_a_two_blocked_reads_then_continue(self) -> None:
        clock = _FakeClock()
        deps = self._deps(clock)
        lock = self._fail_peer_locks(deps, 2)
        res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(lock.call_count, 3)
        self.assertEqual(sum(c[0] == "drive" for c in deps.calls), 1)
        self.assertEqual(stderr.splitlines(), ["workro go: reservation_lock_timeout"])

    def test_b_lock_held_until_deadline(self) -> None:
        for announcing in (False, True):
            # The next lock would be free exactly at expiry, a successful lock
            # returns late, or the first failure consumes the entire budget.
            for failures, cost, poll in ((2, 0, 5), (1, 5, 4), (1, 10, 5)):
                with self.subTest(announcing=announcing, failures=failures, cost=cost):
                    clock = _FakeClock(0)
                    deps = self._deps(clock, deadline=10, poll_interval=poll)
                    starts = []

                    def acquire(cfg_dir, timeout):
                        starts.append(clock())
                        clock.now += cost if len(starts) <= failures else 2
                        if len(starts) <= failures:
                            raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")
                        return contextlib.nullcontext()

                    lock_patch = mock.patch.object(host_reservations, "_host_lock", acquire)
                    if not announcing:
                        deps.peer_patch = lock_patch
                    with lock_patch if announcing else contextlib.nullcontext():
                        res, stderr = self._run(deps)
                    self.assertEqual(res["reason"], "awaiting_files")
                    self.assertEqual(res["phase"], "handoff" if announcing else "drive")
                    self.assertEqual(starts, {0: [0, 5], 5: [0, 9], 10: [0]}[cost])
                    self.assertEqual(clock.sleeps, {0: [5, 5], 5: [4], 10: []}[cost])
                    self.assertFalse(any(c[0] == "drive" for c in deps.calls))
                    self.assertEqual(stderr.splitlines(), ["workro go: reservation_lock_timeout"])

    def test_c_no_dispatch_until_list_readable_then_wait_peer(self) -> None:
        clock = _FakeClock(1_700_000_200.0)
        peer_dir = self._make_peer("older", allowed_files=["src/pkg/alpha.py"])
        deps = self._deps(clock, deadline=40, poll_interval=4)
        lock = self._fail_peer_locks(deps, 2)
        with self._hold_run_lock(peer_dir), mock.patch.object(entry, "_drive", wraps=entry._drive) as drive:
            res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertGreater(lock.call_count, 2)
        self.assertIn("waiting for run older", stderr)
        drive.assert_not_called()
        self.assertEqual([c[0] for c in deps.calls if c[0] in ("split", "drive")], ["split"])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_d_damaged_registry_once_then_continue(self) -> None:
        deps = self._deps(_FakeClock())
        error = host_reservations.HostReservationError("corrupt", code="registry_unreadable")
        deps.peer_patch = mock.patch.object(host_reservations, "_read_registry_locked",
                                            side_effect=[error, {"state_dirs": []}])
        res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(sum(c[0] == "drive" for c in deps.calls), 1)
        self.assertEqual(stderr.splitlines(), ["workro go: registry_unreadable"])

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
        self._fail_peer_locks(deps, 3)
        res, _ = self._run(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        run_id, = (p.name for p in (self.state / "entry").iterdir())
        self.assertTrue(res["next_command"].endswith(f"go --resume {run_id}"))
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))

        deps2 = self._deps(clock, deadline=deadline)
        with mock.patch.object(entry, "_drive", pause_after_drive):
            res2, _ = self._run(deps2, resume=run_id)
        self.assertEqual(res2["reason"], "awaiting_ship")
        self.assertEqual([c[0] for c in deps2.calls if c[0] in ("split", "drive")], ["drive"])

    def test_announcement_and_older_run_share_deadline(self):
        peer = self._make_peer("older", started_at=0, allowed_files=["src/pkg/alpha.py"])
        clock = _FakeClock(1)
        deps = self._deps(clock, deadline=10, poll_interval=5)
        real_register, real_sleep = host_reservations.register_state_dir, clock.sleep

        def register(*args, **kwargs):
            if clock() == 1:
                clock.now += 2
                raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")
            return real_register(*args, **kwargs)

        def sleep(seconds):
            real_sleep(seconds)
            if len(clock.sleeps) == 2:
                fcntl.flock(peer_fd, fcntl.LOCK_UN)

        with self._hold_run_lock(peer) as peer_fd, mock.patch.object(clock, "sleep", sleep):
            with mock.patch.object(host_reservations, "register_state_dir", register):
                res, stderr = self._run(deps)
        self.assertIn("waiting for run older", stderr)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertEqual(clock.sleeps, [5, 3])
        self.assertFalse(any(c[0] == "drive" for c in deps.calls))

    def test_second_wave_reads_peers_after_long_ship(self):
        clock = _FakeClock(0)
        deps = self._deps(clock, deadline=10, specs=[
            {"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]},
            {"id": "beta", "allowed_files": ["src/pkg/beta.py"], "depends_on": ["alpha"]},
        ])
        deps.base_contains = lambda repo, base, commits: commits == [base]
        reads = mock.Mock(wraps=host_reservations._host_lock)
        deps.peer_patch = mock.patch.object(host_reservations, "_host_lock", reads)

        def ship(run_dir, journal, *, deps):
            result = deps.ship(run_dir, journal, deps=deps)
            if journal["wave"] == 1:
                clock.now += 11
                result["updates"]["merges"] = {str(journal["children"][0]["pr"]): self.sha1}
            return result

        deps.phases["ship"] = ship
        res, stderr = self._run(deps)
        self.assertEqual(res["reason"], "deployed", stderr)
        run_id, = (p.name for p in (self.state / "entry").iterdir())
        self.assertEqual([c[1] for c in deps.calls if c[0] == "drive"], [run_id, f"{run_id}-w2"])
        self.assertEqual(reads.call_args_list, [mock.call(self.cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S)] * 2)

    def test_announcement_after_deadline_waits_for_brief_lock_contention(self):
        clock = _FakeClock(0)
        deps = self._deps(clock, deadline=10)

        def briefly_busy(cfg_dir, timeout):
            if timeout < 1:
                raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")
            clock.now += 1
            return contextlib.nullcontext()

        with mock.patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.cfg)):
            deps.announce_state_dir(str(self.state))
            clock.now += 11
            with mock.patch.object(host_reservations, "_host_lock", side_effect=briefly_busy) as lock:
                deps.announce_state_dir(str(self.state))
        lock.assert_called_once_with(self.cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S)
        self.assertEqual(clock.sleeps, [])

    def test_missing_config_dir_ends_failure_series(self):
        clock = _FakeClock()
        deps = self._deps(clock)
        moved = self.tmp / "moved"
        stderr = io.StringIO()
        real_sleep = clock.sleep

        def remove_during_pause(seconds):
            real_sleep(seconds)
            self.cfg.rename(moved)

        with mock.patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.cfg)), contextlib.redirect_stderr(stderr):
            self._fail_peer_locks(deps, 1)
            with mock.patch.object(clock, "sleep", remove_during_pause):
                self.assertEqual(deps.peer_state_dirs(), [])
            moved.rename(self.cfg)
            self._fail_peer_locks(deps, 1)
            self.assertEqual(deps.peer_state_dirs(), [])
        self.assertEqual(stderr.getvalue().splitlines(), ["workro go: reservation_lock_timeout"] * 2)


if __name__ == "__main__":
    unittest.main()
