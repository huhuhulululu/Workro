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
from tests.test_entry_sweep_outage import DAY, DELAYS, OutageFixture
from tests.test_s9_stop_successor import clean_stop_calls, clean_stop_responses
from workro import cli, dispatch, entry, entry_bot_repo, entry_sweep, entry_wait, exec_local, host_reservations
from workro.ledger import Ledger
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

    def failed_report(self, directory, seconds=400):
        path = directory / "notify.json"
        entry._write_json(path, dict(outcome="failed"))
        os.utime(path, (time.time() - seconds,) * 2)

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

    def test_background_runs_outlive_the_chat_that_started_them(self):
        with mock.patch.dict(os.environ, dict(ORCA_PROVIDER_TREE="chat-tree")):
            self.launch.reset_mock()
            self.assertEqual(self.scan(), {"example": "resume"})
            resume_env = self.launch.call_args.kwargs["env"]
            self.assertNotIn("ORCA_PROVIDER_TREE", resume_env)
            self.assertEqual([resume_env[name] for name in cli.ORCA_SESSION_ENV], ["caller", "synthetic"])
            args = cli._build_parser().parse_args(["go", "--resume", "example"])
            deps = cli._GoDeps(args, self.case.state, None, None, None, None)
            deps.start_part(self.directory)
            part_env = self.launch.call_args.kwargs["env"]
            self.assertNotIn("ORCA_PROVIDER_TREE", part_env)
            self.assertEqual([part_env[name] for name in cli.ORCA_SESSION_ENV], ["caller", "synthetic"])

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

    def test_newest_report_sent_and_printed_before_older_run_times_out(self):
        newest = self.add("newest", age=time.time(), status="done", reason="ok")
        self.failed_report(newest)
        self.case.save(status="waiting", reason="checks_timeout")
        err = io.StringIO()
        # Only the older run needs to wait between idle probes.
        with mock.patch.object(entry_sweep.time, "sleep", side_effect=lambda _: signal.raise_signal(signal.SIGALRM)), \
                contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["go", "--sweep"])
        self.send.assert_called_once()
        self.assertEqual(json.loads((newest / "notify.json").read_text())["outcome"], "sent")
        self.assertEqual(err.getvalue(), "workro go: newest resend_report\n")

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

    def test_automatic_ship_refused_after_head_moved_starts_no_scan(self):
        self.case.save(phase="ship", children=[dict(pr=7, head="a" * 40, risk="normal")])
        with mock.patch.object(cli._GoDeps, "pull", return_value=dict(state="open", head=dict(sha="b" * 40))):
            result = self.case.resume()[1]
        self.assertEqual((result["status"], result["reason"]), ("refused", "head_moved"))
        self.scan_soon.assert_not_called()

    def test_the_detached_command(self):
        link = self.case.root / "config-link"
        link.symlink_to(self.cfg)
        others = {key: value for key, value in os.environ.items()
                  if not key.startswith("WORKRO_") and key != "ORCA_PROVIDER_TREE"}
        env = dict(others, WORKRO_CONFIG_DIR=str(link), WORKRO_STATE_DIR=str(self.case.root / "driver"),
                   WORKRO_DEPLOY_ROOT="other", ORCA_PROVIDER_TREE="chat-tree")
        SCAN_SOON(env)
        (cmd,), options = self.launch.call_args
        self.assertEqual(cmd[1:], ["go", "--sweep", "--detached"])
        self.assertEqual(options, dict(env=dict(others, WORKRO_CONFIG_DIR=str(self.cfg.resolve())),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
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
        marker = self.directory / "sweep-notified"
        for _ in range(2):
            self.assertEqual(self.scan("--detached"), {"example": "head_moved"})
            self.assertFalse((self.directory / "notify.json").exists())
            self.assertFalse(marker.exists())
            self.assertEqual(self.command("go", "--sweep", "--check")[:2], (0, {"example": "head_moved"}))
            os.utime(self.case.journal, (time.time() - 400,) * 2)
        self.assertEqual(self.scan(), {"example": "head_moved"})
        self.assertEqual(self.outcome(), "same_session")
        self.assertTrue(marker.exists())
        self.send.assert_not_called()

    def test_detached_scan_skips_own_chat_failed_reports(self):
        self.case.save(status="done", reason="ok")
        os.utime(self.case.journal)
        own_old = self.add("own-old", register=True, status="done", reason="ok", origin="caller", age=time.time() - 600)
        own_newer = self.add("own-newer", register=True, status="done", reason="ok", origin="caller", age=time.time() - 500)
        other = self.add("other", register=True, status="done", reason="ok", origin="starter", age=time.time() - 400)
        for directory, seconds in ((own_old, 500), (own_newer, 450), (other, 350)):
            self.failed_report(directory, seconds)
        before = {path: path.read_bytes() for path in (own_old / "notify.json", own_newer / "notify.json")}
        rc, _, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, err), (0, "workro go: other resend_report\n"))
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual(self.command("go", "--sweep", "--check")[1],
                         {"own-old": "resend_report", "own-newer": "resend_report"})
        self.send.assert_called_once()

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
            with mock.patch.object(fcntl, "flock", wraps=fcntl.flock) as flock:
                self.assertEqual(self.command("go", "--sweep", "--check"), (code, due, ""))
                flock.assert_not_called()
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
        (self.directory / "run.lock").touch()
        self.check(0, {"example": "resume"})

    def test_failed_report(self):
        self.case.save(status="done", reason="ok")
        os.utime(self.case.journal)
        for age, code, due in ((400, 0, {"example": "resend_report"}), (200, 3, {})):
            self.failed_report(self.directory, age)
            self.check(code, due)

    def test_failed_report_cannot_bypass_a_pause_or_a_held_lock(self):
        self.case.save(phase="split", status="refused", reason="no_decompose_route", next_command="go --resume example")
        os.utime(self.case.journal, (time.time() - 400,) * 2)
        self.failed_report(self.directory)
        entry._write_json(self.case.record, dict(count=3, total=3, last_resume=time.time() - 400,
                                                 progress=dict(phase="split", rows=0, ship={}, merges={}, deploy={})))
        self.check(3, {})
        self.assertEqual(self.scan(), {})
        self.case.record.unlink()
        for path in ("", "engine/runs/child", "engine-w2/batch-locks/child"):
            with self.subTest(path=path), cli._GoRunLock(self.directory / path, create=True):
                self.check(3, {})
                self.assertEqual(self.scan(), {})
        self.check(0, {"example": "resume"})
        self.case.save(status="done", reason="ok")
        os.utime(self.case.journal)
        with cli._GoRunLock(self.directory / "engine/runs/child", create=True):
            self.check(3, {})
            self.assertEqual(self.scan(), {})
        self.check(0, {"example": "resend_report"})

    def test_incomplete_journals_leave_slots_for_deliverable_reports(self):
        self.case.save(status="done", reason="ok")
        os.utime(self.case.journal, (time.time() - 500,) * 2)
        self.failed_report(self.directory)
        for seconds, field in ((600, "repo"), (500, "repo"), (450, "next_command")):
            broken = self.add(f"broken-{seconds}", register=True, status="done", reason="ok")
            path = broken / "journal.json"
            doc = json.loads(path.read_text())
            del doc[field]
            entry._write_json(path, doc)
            self.failed_report(broken, seconds)
        self.check(0, {"example": "resend_report"})
        self.assertEqual(self.command("go", "--sweep")[2], "workro go: example resend_report\n")
        self.send.assert_called_once()
        self.send.reset_mock()
        self.check(3, {})

    def test_stuck_run(self):
        self.tries(5, 1801)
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

    def test_fifty_tries_until_the_day_ends(self):
        for phase, reason in self.CASES:
            with self.subTest(reason=reason):
                self.fresh()
                self.put(phase=phase, reason=reason)
                for count in range(1, 51):
                    self.assertEqual(self.attempt(reason=reason)["count"], count)
                    if count < 50:
                        self.clock.return_value += DELAYS[min(count, 5) - 1] - 1
                        self.assert_left()
                        self.assertTrue(self.will_retry())
                        self.clock.return_value += 1
                        self.stamp()
                self.assertEqual(self.clock.return_value, self.start + 84660)
                self.clock.return_value = self.start + DAY
                self.stamp()
                self.assert_left()
                self.assertFalse(self.will_retry())
                self.clock.return_value += 1
                self.assert_left("stuck")

    def test_first_attempt_horizon_applies_even_with_a_fresh_journal(self):
        for phase, reason in self.CASES:
            with self.subTest(reason=reason):
                self.fresh()
                self.put(phase=phase, reason=reason)
                self.stamp(1600)
                entry._write_json(self.record, dict(count=2, total=2, first=self.start - 87000,
                                                    last_resume=self.start - 1600,
                                                    progress=dict(phase=phase, rows=0, ship={}, merges={}, deploy={})))
                self.assertFalse(self.will_retry())
                self.assertEqual(self.command("go", "--sweep", "--check")[:2], (0, {"example": "stuck"}))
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
        self.clock.return_value += 1740
        self.stamp()
        self.assert_left("stuck")

    def test_other_phase_or_reason_keeps_five_tries(self):
        for phase, reason in (("split", "all_lanes_failed"), ("drive", "no_decompose_route"), ("split", "no_decompose_route x")):
            with self.subTest(phase=phase, reason=reason):
                self.fresh()
                self.put(phase=phase, reason=reason)
                self.five_tries(reason=reason)


class StoppedReviewTests(ScanFixture):
    NODE, WORKER = "review-1", "ctx_synth_review1"
    OWN_SHOW = ["orca", "orchestration", "worker-show", "--environment", "local", "--dispatch", WORKER, "--json"]
    TAKEN = {"example": "unknown_submitted"}

    def setUp(self):
        super().setUp()
        (self.directory / "stop").touch()
        self.engine = self.case.engine
        self.ledger = Ledger(str(self.engine))

    def row(self, kind="submit", **changes):
        state = "submitted" if kind == "submit" else kind
        row = dict(type=kind, status=state, state=state, node=self.NODE, graph=self.NODE, feature=self.NODE,
                   node_type="review", placement="local", lane="local_audit", agent="claude", attempt=1, fence=1,
                   sample_ref=self.WORKER)
        self.ledger.append({**row, **changes})

    def finish(self, **changes):
        """Write the rows of a worker that delivered its result and kept its seat."""
        self.row(**changes)
        self.row("receipt", **{**changes, "status": "completed", "state": "completed", "exit_code": 0})
        self.row("worker_release", **{**changes, "status": "release_failed", "state": "release_failed"})
        self.row("unknown_submitted", **changes)

    def refuse(self, age=400):
        (self.directory / "stop").unlink(missing_ok=True)
        self.case.save(status="refused", reason=f"{self.NODE} did not complete cleanly in ledger")
        os.utime(self.case.journal, (time.time() - age,) * 2)
        os.utime(self.case.ledger, (1, 1))

    def starts(self, results=None):
        """Scan once. Return the started commands without the executable, and the last environment."""
        self.launch.reset_mock()
        self.assertEqual(self.scan(), results or {})
        self.send.assert_not_called()
        calls = self.launch.call_args_list
        for call in calls:
            options = {key: value for key, value in call.kwargs.items() if key != "env"}
            self.assertEqual(options, dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, start_new_session=True))
        return [call.args[0][1:] for call in calls], calls[-1].kwargs["env"] if calls else None

    def release(self, *replies, reason="the run was stopped", results=None):
        """Run the command of the next scan against the replies of Orca. Return its exit code and the calls."""
        (child,), env = self.starts(results)
        self.assertEqual(child[:5], ["-I", "-B", "-c", entry_sweep._RELEASE, str(SRC)])
        version, cmd = child[5], child[6:]
        self.assertEqual(cmd, ["--state-dir", str(self.engine), "release", self.NODE, "--verify-stopped",
                               "--reason", reason])
        replies, calls = list(replies), []

        def orca(argv, **kwargs):
            calls.append(list(argv))
            code, doc = replies.pop(0)
            return exec_local.CommandResult(code, json.dumps(doc), "")

        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            code = entry_sweep._release_if_current(version, cmd, runner=orca)
        self.assertEqual(replies, [])
        return code, calls

    def seats(self):
        with host_reservations._host_lock(self.cfg, 5):
            return len(list(host_reservations.unsettled_submissions_locked(self.cfg)))

    def show(self, **state):
        return 0, dict(ok=True, result=dict(dispatchId=self.WORKER, **state))

    def claim(self):
        """Claim the review through the CLI. Return its fence."""
        entry._write_json(self.cfg / "local-exec.json", dict(
            repos={OTHER: str(self.case.root)}, repo_push_urls={OTHER: f"https://github.com/{OTHER}.git"},
            repo_selectors={OTHER: "id:proj_synth_0001"}, entries=dict(orca_cmd="orca", git_cmd="git")))
        handover = self.case.root / "handover.json"
        entry._write_json(handover, dict(
            item_ref=self.NODE, repo=OTHER, acceptance=["checks pass"], data_level="normal", risk_tier="small",
            handed_at="2026-12-09T10:00:00Z", kind="review",
            writer_node=dict(id="writer-1", type="implement", risk="small", actual_family="google", mainline="writer-main"),
            writer=dict(actual_family="google", verified=True, verified_by="ledger", status="verified")))
        writer = dict(node="writer-1", graph="writer-1", feature="writer-1", node_type="implement", family="google",
                      sample_ref="ctx_synth_writer1")
        self.row(**writer)
        self.row("receipt", **dict(writer, status="completed", state="completed", exit_code=0))
        for args in (("intake-handover", str(handover)), ("plan", self.NODE), ("next",)):
            code, row, err = self.command("--state-dir", str(self.engine), *args)
            self.assertEqual(code, 0, (row, err))
        self.assertEqual((row["node"], row["attempt"]), (self.NODE, 1))
        return row["fence"]

    def test_seat_is_free_once_orca_proves_the_end_of_the_worker(self):
        self.row(fence=self.claim())
        for _ in range(2):
            self.assertEqual(self.release(self.show(state="running", liveness="live")), (1, [self.OWN_SHOW]))
            self.assertEqual(self.seats(), 1)
        ended = self.show(state="stopped", liveness="exited")
        self.assertEqual(self.release(ended, *clean_stop_responses(self.WORKER)),
                         (0, [self.OWN_SHOW, *clean_stop_calls("orca", self.WORKER, "local", end_task=False)]))
        self.assertEqual(self.seats(), 0)
        self.assertEqual(self.starts()[0], [])

    def test_other_seats_are_left_alone(self):
        second = dict(attempt=2, fence=2, sample_ref="ctx_synth_review2")
        for name, rows, count in (
                ("open review", [{}], 1),
                ("writer", [dict(node_type="implement")], 0),
                ("remote review", [dict(placement="remote-a", lane="remote-a")], 0),
                ("start timed out", [{}, dict(kind="unknown_submitted")], 0),
                ("second start timed out", [{}, dict(kind="unknown_submitted", **second)], 0)):
            with self.subTest(name):
                self.case.ledger.unlink(missing_ok=True)
                for row in rows:
                    self.row(**row)
                self.assertGreaterEqual(self.seats(), 1)
                self.assertEqual(len(self.starts()[0]), count)
                if count:
                    with cli._GoRunLock(self.directory, create=True):
                        self.assertEqual(self.starts()[0], [])
        self.case.ledger.unlink()
        self.row()
        lock, late = Ledger.exclusive_lock, [dict(kind="unknown_submitted")]

        def wait(ledger):
            # A start by hand holds the lock first and writes its timeout before the scan gets it.
            while late:
                self.row(**late.pop())
            return lock(ledger)

        with mock.patch.object(Ledger, "exclusive_lock", wait):
            self.assertEqual(self.starts()[0], [])

    def test_run_goes_on_once_orca_proves_the_end_of_its_finished_reviewer(self):
        self.finish(fence=self.claim())
        self.refuse()
        before = self.ledger.read_events()
        asked = dict(reason="the worker has finished", results=self.TAKEN)
        # An answer that cannot be read is asked for once more in full.
        for replies, calls in (([self.show(state="running", liveness="live")], [self.OWN_SHOW]),
                               ([(0, dict(ok=False))] * 2, [self.OWN_SHOW, [*self.OWN_SHOW, "--full"]])):
            self.assertEqual(self.release(*replies, **asked), (1, calls))
            self.assertEqual((self.ledger.read_events(), self.seats()), (before, 1))
        ended = self.show(state="stopped", liveness="exited")
        self.assertEqual(self.release(ended, *clean_stop_responses(self.WORKER), **asked),
                         (0, [self.OWN_SHOW, *clean_stop_calls("orca", self.WORKER, "local", end_task=False)]))
        self.assertEqual((self.seats(), *dispatch.latest_node(self.ledger.read_events(), self.NODE)[1:]), (0, before[-3], False))
        # Another release freed the seat after the first look of this scan.
        os.utime(self.case.ledger, (1, 1))
        old = json.loads(self.case.journal.read_text()), "unknown_submitted"
        with mock.patch.object(entry_sweep, "_look", wraps=entry_sweep._look, side_effect=[old, mock.DEFAULT]):
            self.assertEqual(self.starts(self.TAKEN)[0], [])
        self.assertEqual(self.scan(), {"example": "resume"})
        self.assertEqual(self.launched(), {"example": (str(self.case.state), REPO)})
        self.send.assert_not_called()

    def test_release_start_failure_rechecks_and_reports_the_still_taken_seat(self):
        self.finish(fence=self.claim())
        self.refuse()
        self.launch.side_effect = FileNotFoundError
        with mock.patch.object(entry_sweep, "_look", wraps=entry_sweep._look) as look:
            self.assertEqual(self.scan(), self.TAKEN)
        self.launch.assert_called_once()
        self.assertEqual(look.call_count, 2)
        self.send.assert_called_once()
        self.assertEqual(self.seats(), 1)

    def test_delayed_release_cannot_override_the_next_writer_start_timeout(self):
        from tests.test_s9_unknown_seat import UnknownSeatTests

        with mock.patch.object(subprocess, "Popen", self.case.popen):
            writer = UnknownSeatTests()
            writer.setUp()
            self.addCleanup(writer.tearDown)
            receipt, _, _ = writer._report_with_failed_cleanup()
            first = writer.history.read_events()
            self.assertEqual(writer._verify_reported_worker()[0], 0)
            dispatch.reject_for_rework(writer.history, writer.node, writer.submit, receipt["commit"],
                                       Path(writer.state) / "review.json", self.NODE)
            self.assertEqual(writer.invoke("next")[1][0]["attempt"], 2)
            self.assertEqual(writer.route_node(writer.node)[0], 0)
            runner, _ = writer.make_runner(worker_start_exc=subprocess.TimeoutExpired(["worker-start"], 5))
            _, rows, _ = writer.invoke("dispatch", writer.node, "--spec-file", str(writer.spec_file), runner=runner)
            self.assertEqual(rows[0]["reason"], "worker_start_timeout")
        self.ledger.append_many(first)
        self.refuse()
        with mock.patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.cfg)):
            (_,), env = self.starts(self.TAKEN)
        self.ledger.append_many(writer.history.read_events()[len(first):])
        before = self.ledger.read_events()
        self.assertIsNotNone(cli._timed_out_local_worker(before, self.ledger, writer.node, cli._find_release_node_context))
        with self.case.popen(self.launch.call_args.args[0], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            self.assertEqual(child.communicate(timeout=10), (b"", b""))
        self.assertEqual((child.returncode, self.ledger.read_events(), self.seats()), (1, before, 1))

    def test_only_a_finished_worker_is_released_in_a_run_without_a_stop(self):
        writer, remote = dict(node_type="implement"), dict(placement="remote-a", lane="remote-a")
        second, timeout = dict(attempt=2, fence=2, sample_ref="ctx_synth_second"), dict(kind="unknown_submitted")
        freed = dict(kind="worker_release", status="stopped_and_released", command="proof:orca_worker_show")
        for name, worker, rows, age, counts in (
                ("finished review", {}, [], 400, {False: 1, True: 1}),
                ("finished writer", writer, [], 400, {False: 1, True: 1}),
                ("journal older than a day", {}, [], DAY + 400, {False: 0, True: 1}),
                ("remote review", remote, [], 400, {False: 0, True: 0}),
                ("second start timed out", {}, [dict(timeout, **second)], 400, {False: 0, True: 0}),
                ("open review beside an unknown node", None, [{}, dict(timeout, node="other-1", **second)], 400, {False: 0, True: 1}),
                ("next attempt of a released writer", writer, [dict(freed, **writer), dict(writer, **second)], 400, {True: 0})):
            for stopped, count in counts.items():
                with self.subTest(name, stopped=stopped):
                    for path in (self.case.ledger, self.directory / "notify.json", self.directory / "sweep-notified"):
                        path.unlink(missing_ok=True)
                    if worker is not None:
                        self.finish(**worker)
                    for row in rows:
                        self.row(**row)
                    self.refuse(age)
                    if stopped:
                        (self.directory / "stop").touch()
                    self.launch.reset_mock()
                    self.send.reset_mock()
                    self.assertEqual(self.scan(), {} if stopped else self.TAKEN)
                    self.assertEqual((self.launch.call_count, self.send.call_count), (count, int(not stopped and not count)))


if __name__ == "__main__":
    unittest.main()
