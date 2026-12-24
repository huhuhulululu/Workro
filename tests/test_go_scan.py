"""One scan at a time finds the stopped runs of all repos, and each event of a run starts one."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from tests import test_entry_sweep as sweep
from tests._helpers_cli_run import policy_docs
from tests.test_entry_sweep_outage import OutageFixture
from workro import cli, entry, entry_bot_repo, entry_sweep, entry_wait, host_reservations
from workro.policy import policy_digest

REPO, OTHER = sweep.REPO, "example/product"
SRC = Path(__file__).resolve().parents[1] / "src"
SCAN_SOON = cli._scan_soon  # The shared setUp methods replace it.
FAILED = subprocess.CompletedProcess([], 1, b"", b"connection refused")
_HELD_SCAN = """
import sys, time
from workro import cli, entry_sweep
def hold(*args):
    print('ready', flush=True)
    time.sleep(60)
entry_sweep.sweep = hold
sys.exit(cli.main(['go', '--sweep']))
"""


class ScanFixture(unittest.TestCase):
    def setUp(self):
        self.case = sweep.SweepTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.launch, self.send, self.scan_soon = self.case.launch, self.case.send, self.case.scan_soon
        self.directory, self.command, self.cfg = self.case.directory, self.case.command, self.case.cfg
        legacy, policy = policy_docs(OTHER)
        policy["repos"][OTHER]["no_self_merge"] = True
        policy["sha256"] = policy_digest({key: value for key, value in policy.items() if key != "sha256"})
        for name, doc in (("config", {"legacy_repo_policy_path": "legacy-policy.json"}), ("legacy-policy", legacy),
                          ("repo-policy", policy)):
            entry._write_json(self.cfg / f"{name}.json", doc)

    def add(self, name, *, state=None, repo=REPO, register=False, age=1, **changes):
        directory = (state or self.case.state) / "entry" / name
        engine = directory / "engine"
        engine.mkdir(parents=True)
        if register:
            host_reservations.register_state_dir(engine)
        entry._write_json(directory / "journal.json", dict(self.case.doc, run=name, repo=repo, state_dir=str(engine), **changes))
        os.utime(directory / "journal.json", (age, age))
        return directory

    def scan(self, *options):
        rc, results, err = self.command("go", "--sweep", *options)
        self.assertEqual(rc, 0, err)
        return results

    def launched(self):
        """Map each resumed run to its state root and repo."""
        return {cmd[5]: (cmd[2], cmd[7]) for cmd in (call.args[0] for call in self.launch.call_args_list)}

    def files(self):
        rows = {}
        for path in [self.case.root, *self.case.root.rglob("*")]:
            info = path.lstat()
            rows[path] = (info.st_mtime_ns, info.st_ctime_ns, path.is_file() and path.read_bytes())
        return rows


class CoverageTests(ScanFixture):
    def test_one_scan_resumes_runs_of_two_repos(self):
        self.assertIsNone(entry_bot_repo.decide(OTHER)[1])
        self.add("second", repo=OTHER, register=True)
        root = str(self.case.state)
        for options in ((), ("--repo", REPO)):
            with self.subTest(options=options):
                self.launch.reset_mock()
                self.assertEqual(self.scan(*options), {"example": "resume", "second": "resume"})
                self.assertEqual(self.launched(), {"example": (root, REPO), "second": (root, OTHER)})

    def test_run_folder_that_was_never_registered(self):
        default = self.case.root / "caller"
        self.add("beside", phase="handoff")
        self.add("alone", state=default, phase="handoff")
        (default / "entry" / "link").symlink_to(self.directory)
        (default / "entry" / "empty").mkdir()
        self.assertEqual(self.scan(), {"example": "resume", "beside": "resume", "alone": "resume"})
        self.assertEqual(self.launched()["beside"][0], str(self.case.state))
        self.assertEqual(self.launched()["alone"][0], str(default))

    def test_repo_that_is_no_longer_admitted(self):
        self.case.save(repo="example/removed")
        reason = entry_bot_repo.decide("example/removed")[1]
        before = self.directory.stat().st_mtime_ns
        for _ in range(2):
            self.assertEqual(self.scan(), {"example": reason})
        self.launch.assert_not_called()
        self.scan_soon.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.directory.stat().st_mtime_ns, before)
        self.assertEqual(self.command("go", "--sweep", "--check")[:2], (3, {}))

    def test_rejected_options(self):
        for args in (("order", "--sweep"), ("--sweep", "--resume", "example"), ("--sweep", "--stop", "example"),
                     ("--check",), ("--detached",), ("order", "--repo", REPO, "--check"), ("--resume", "example", "--detached"),
                     ("--sweep", "--check", "--detached")):
            with self.subTest(args=args):
                self.assertEqual(self.command("go", *args)[0], 2)
        self.launch.assert_not_called()


class OneScanTests(ScanFixture):
    def test_two_scans_at_once_start_a_run_once(self):
        second = []
        self.launch.side_effect = lambda *args, **kwargs: second.append(self.command("go", "--sweep")[:2])
        self.assertEqual(self.scan(), {"example": "resume"})
        self.assertEqual(second, [(0, {})])
        self.launch.assert_called_once()
        self.assertTrue((self.cfg / cli.SCAN_LOCK_FILENAME).is_file())

    def test_scan_over_its_limit_has_shown_the_newest_run_and_frees_the_lock(self):
        self.add("newest", age=2)
        look, err = entry_sweep._look, io.StringIO()

        def hang(directory):
            if directory.name == "example":
                time.sleep(30)
            return look(directory)

        previous = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(cli, "_SCAN_LIMIT_S", 1), mock.patch.object(entry_sweep, "_look", side_effect=hang), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["go", "--sweep"])
        self.assertEqual(err.getvalue(), "workro go: newest resume\n")
        self.assertEqual(list(self.launched()), ["newest"])
        self.assertEqual((signal.alarm(0), signal.getsignal(signal.SIGALRM)), (0, previous))
        self.assertEqual(self.scan(), {"newest": "resume", "example": "resume"})
        self.assertEqual(signal.alarm(0), 0)

    def test_killed_scan_frees_the_lock(self):
        with self.case.popen([sys.executable, "-B", "-c", _HELD_SCAN], env=dict(os.environ, PYTHONPATH=str(SRC)),
                             stdout=subprocess.PIPE, text=True) as holder:
            try:
                self.assertEqual(holder.stdout.readline(), "ready\n")
                self.assertEqual(self.scan(), {})
                self.launch.assert_not_called()
            finally:
                holder.kill()
        self.assertEqual(self.scan(), {"example": "resume"})

    def test_lock_file_must_be_regular(self):
        target = self.case.root / "target"
        target.write_text("")
        lock = self.cfg / cli.SCAN_LOCK_FILENAME
        for make in (lambda: lock.symlink_to(target), lambda: os.mkfifo(lock)):
            make()
            self.assertEqual(self.command("go", "--sweep")[:2], (1, {"reason": "sweep_failed"}))
            lock.unlink()
        self.launch.assert_not_called()

    def test_no_registry_creates_nothing(self):
        host_reservations.registry_path().unlink()
        before = self.files()
        self.assertEqual(self.command("go", "--sweep")[:2], (0, {}))
        self.assertEqual(self.command("go", "--sweep", "--check")[:2], (3, {}))
        self.assertEqual(self.files(), before)


class ScanSoonTests(ScanFixture):
    def held(self):
        """Record for each scan if a run was still held when the scan was started."""
        states = []

        def record(env):
            self.assertEqual([env[name] for name in cli.ORCA_SESSION_ENV], ["caller", "synthetic"])
            states.append([entry_wait._probe_run_lock(p) for p in self.case.root.glob("*/entry/*")].count("held"))

        self.scan_soon.side_effect = record
        return states

    def test_start_and_resume_by_hand(self):
        refused = entry._refused("drive", "stopped")
        with mock.patch.object(cli._GoDeps, "checkout", return_value=""), \
                mock.patch.object(cli._GoDeps, "_note_session_bot"), mock.patch.object(entry, "_run", return_value=refused):
            for args in (("order", "--repo", REPO), ("--resume", "example")):
                with self.subTest(args=args):
                    root = () if args[0] == "order" else ("--state-dir", str(self.case.state))
                    states = self.held()
                    self.assertEqual(self.command(*root, "go", *args)[1]["reason"], "stopped")
                    # At the line with the run id, and again when run.lock is free.
                    self.assertEqual(states, [1, 0])
            states = self.held()
            self.assertEqual(self.command("go", "order", "--repo", "example/removed")[1]["run"], "")
            self.assertEqual(states, [])

    def test_start_of_ship(self):
        self.case.save(phase="ship")
        order = mock.Mock()
        self.scan_soon.side_effect = lambda env: order.scan()
        done = dict(phase="ship", status="refused", reason="checks_failed", next_command="", updates={})
        with mock.patch.object(cli.entry_ship, "run", side_effect=lambda *a, **kw: order.ship() or done):
            self.command("--state-dir", str(self.case.state), "go", "--resume", "example")
        self.assertEqual(order.mock_calls, [mock.call.scan(), mock.call.scan(), mock.call.ship(), mock.call.scan()])

    def test_automatic_resume_only_after_done(self):
        for status, expected in (("done", [0]), ("refused", []), ("waiting", [])):
            with self.subTest(status=status):
                states = self.held()
                with mock.patch.object(entry, "_run", return_value=dict(entry._refused("drive", "stopped"), status=status)):
                    self.assertEqual(self.case.resume()[1]["status"], status)
                self.assertEqual(states, expected)
                self.case.record.unlink()

    def test_the_detached_command(self):
        env = dict(os.environ)
        SCAN_SOON(env)
        (cmd,), options = self.launch.call_args
        self.assertEqual(cmd[1:], ["go", "--sweep", "--detached"])
        self.assertEqual(options, dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True))
        self.launch.side_effect = OSError
        SCAN_SOON(env)
        self.launch.reset_mock()
        for name in cli.ORCA_SESSION_ENV:
            SCAN_SOON({key: value for key, value in env.items() if key != name})
            SCAN_SOON(dict(env, **{name: " "}))
        host_reservations.registry_path().unlink()
        SCAN_SOON(env)
        self.launch.assert_not_called()


class ReportTests(ScanFixture):
    def outcome(self):
        return json.loads((self.directory / "notify.json").read_text())["outcome"]

    def test_detached_scan_whose_chat_is_the_starter(self):
        self.case.save(status="refused", reason="head_moved", origin="caller")
        self.assertEqual(self.scan("--detached"), {"example": "head_moved"})
        self.assertEqual(self.outcome(), "failed")
        self.assertFalse((self.directory / "sweep-notified").exists())
        os.utime(self.directory / "notify.json", (time.time() - 300,) * 2)
        self.assertEqual(self.scan(), {"example": "head_moved"})
        self.assertEqual(self.outcome(), "same_session")
        self.assertTrue((self.directory / "sweep-notified").exists())
        self.send.assert_not_called()

    def test_failed_warning_is_sent_again_after_300_seconds(self):
        self.case.save(status="refused", reason="head_moved")
        self.send.return_value = FAILED
        now = int(time.time())
        self.scan()
        self.send.return_value = subprocess.CompletedProcess([], 0, b'{"ok":true}')
        os.utime(self.directory / "notify.json", (now, now))
        for seconds, calls, code in ((299, 1, 3), (300, 2, 0)):
            with self.subTest(seconds=seconds), mock.patch.object(time, "time", return_value=now + seconds):
                self.assertEqual(self.command("go", "--sweep", "--check")[0], code)
                self.scan()
                self.assertEqual(self.send.call_count, calls)
                self.assertEqual((self.directory / "sweep-notified").exists(), calls == 2)


class CheckTests(ScanFixture):
    def check(self, code, due):
        before = self.files()
        # Neither a session nor any lock is needed.
        with mock.patch.dict(os.environ), host_reservations._host_lock(self.cfg, 0), \
                (self.cfg / cli.SCAN_LOCK_FILENAME).open() as scan:
            fcntl.flock(scan, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for name in cli.ORCA_SESSION_ENV:
                del os.environ[name]
            self.assertEqual(self.command("go", "--sweep", "--check"), (code, due, ""))
        self.assertEqual(self.files(), before)
        self.launch.assert_not_called()
        self.send.assert_not_called()
        self.scan_soon.assert_not_called()

    def setUp(self):
        super().setUp()
        (self.cfg / cli.SCAN_LOCK_FILENAME).touch()

    def tries(self, count, seconds):
        entry._write_json(self.case.record, dict(count=count, last_resume=time.time() - seconds, first=time.time(), total=count,
                                                 progress=dict(phase="drive", rows=0, ship={}, merges={}, deploy={})))

    def test_interrupted_run(self):
        lane = dict(id="test", status="live", placement="local", entry="orca orchestration worker-start")
        entry._write_json(self.cfg / "lanes.json", dict(lanes=[lane]))
        self.check(0, {"example": "resume"})

    def test_failed_report(self):
        self.case.save(status="done", reason="ok")
        os.utime(self.case.journal)
        for age, code, due in ((400, 0, {"example": "resend_report"}), (200, 3, {})):
            entry._write_json(self.directory / "notify.json", dict(outcome="failed"))
            os.utime(self.directory / "notify.json", (time.time() - age,) * 2)
            self.check(code, due)

    def test_stuck_run(self):
        self.tries(3, 1501)
        self.check(0, {"example": "stuck"})
        (self.directory / "stuck").touch()
        self.check(3, {})

    def test_pause_stop_hold_and_nothing(self):
        self.tries(1, 30)
        self.check(3, {})
        self.case.record.unlink()
        with cli._GoRunLock(self.directory, create=False):
            self.check(3, {})
        (self.directory / "stop").touch()
        self.check(3, {})
        (self.directory / "stop").unlink()
        self.case.save(status="done")
        self.check(3, {})


class LongBudgetTests(OutageFixture):
    CASES = (("split", "no_decompose_route"), ("drive", "task-1-impl: all_lanes_failed (x)"))

    def test_fifty_tries_then_1500_seconds(self):
        for phase, reason in self.CASES:
            with self.subTest(reason=reason):
                self.fresh()
                self.put(phase=phase, reason=reason)
                for count in range(1, 51):
                    # A slow try must not use up the budget by the clock.
                    self.clock.return_value += 600
                    self.stamp()
                    self.assertEqual(self.attempt(reason=reason)["count"], count)
                    self.clock.return_value += (60, 300, 1500)[min(count, 3) - 1] - 1
                    self.assert_left()
                    self.assertEqual(self.will_retry(), count < 50)
                    self.clock.return_value += 1
                    self.stamp()
                self.assert_left("stuck")

    def test_progress_resets_the_count_but_not_the_number_of_all_tries(self):
        phase, reason = self.CASES[1]
        self.put(phase=phase, reason=reason)
        for total in range(1, 51):
            record = self.attempt(dict(type="receipt", node=f"n{total}", status="failed"), reason=reason)
            self.assertEqual((record["count"], record["total"]), (1, total))
            self.clock.return_value += 60
            self.stamp()
        self.assert_left()
        self.clock.return_value += 1440
        self.stamp()
        self.assert_left("stuck")

    def test_other_phase_or_reason_keeps_three_tries(self):
        for phase, reason in (("split", "all_lanes_failed"), ("drive", "no_decompose_route"), ("split", "no_decompose_route x")):
            with self.subTest(phase=phase, reason=reason):
                self.fresh()
                self.put(phase=phase, reason=reason)
                self.three_tries(reason=reason)


if __name__ == "__main__":
    unittest.main()
