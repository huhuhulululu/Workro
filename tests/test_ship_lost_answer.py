"""A lost answer before the gate, the comment or the merge is settled by reading, never by sending twice."""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import json
import os
import stat
import subprocess
import unittest
from unittest.mock import patch

from tests import test_ship
from tests.test_ship import BASE, HEAD, MAIN, OTHER, QUEUED, REPO, RUN, Interrupted
from tests.test_ship_read_retry import Clock
from workro import ship

API = f"repos/{REPO}/"
RUNS = API + "actions/workflows/merge-gate.yml/runs"
DISPATCH = API + "actions/workflows/merge-gate.yml/dispatches"
COMMENTS = API + "issues/7/comments"
EPOCH = 1_750_000_000
LOST = ("error", "timeout", "empty", "kill")


class ShipLostAnswer(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self):
        self.cli = test_ship.ShipTest()
        self.addCleanup(self.cli.doCleanups)
        self.cli.setUp()
        self.fake_run, self.gh = self.cli.fake_run, self.cli.gh
        self.cli.fake_run, self.cli.gh = self.run_process, self.answer
        self.clock = Clock()
        self.runs = {}
        self.lost, self.started = None, True
        self.kill_before_merge = False
        self.failing = lambda endpoint: False
        self.reads = []
        self.on_list = None

    def start_run(self, run_id, base=MAIN, heads=HEAD, at=None, **values):
        stamp = datetime.fromtimestamp(EPOCH + (self.clock.now if at is None else at), timezone.utc)
        self.runs[run_id] = dict(self.cli.run, **{
            "id": run_id, "head_sha": base, "display_title": f"Merge gate base={base} heads={heads}",
            "created_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), **values})
        self.cli.listed_runs = sorted(self.runs.values(), key=lambda run: run["created_at"], reverse=True)

    def run_process(self, argv, **kwargs):
        if "--tier" in argv and self.kill_before_merge:
            self.kill_before_merge = False
            raise Interrupted()
        if argv[0] == "gh" and argv[1] == "api":
            if not kwargs.get("input"):
                self.reads.append(argv[2])
                if self.failing(argv[2]):
                    return subprocess.CompletedProcess(argv, 1, b"", b"gh: Server Error (HTTP 502)")
            elif argv[2] in (DISPATCH, COMMENTS) and self.lost:
                lost, self.lost = self.lost, None
                if self.started:
                    self.fake_run(argv, **kwargs)
                elif argv[2] == DISPATCH:
                    self.cli.dispatches.append(None)
                if lost == "kill":
                    raise Interrupted()
                if lost == "timeout":
                    raise subprocess.TimeoutExpired(argv, 90)
                return subprocess.CompletedProcess(argv, int(lost == "error"), b"", b"")
        return self.fake_run(argv, **kwargs)

    def answer(self, args, payload):
        if args[:2] == ["run", "download"]:
            self.assertIn(int(args[2]), self.runs)
            return self.gh([*args[:2], str(RUN), *args[3:]], payload)
        if args[1] == DISPATCH:
            self.gh(args, payload)
            run_id = RUN + len(self.runs)
            inputs = self.cli.dispatches[-1]
            self.start_run(run_id, inputs["base_sha"], inputs["head_shas"])
            return {"workflow_run_id": run_id}
        if args[1].startswith(API + "actions/runs/"):
            return self.runs[int(args[1].rsplit("/", 1)[1])]
        if args[1].startswith(RUNS) and self.on_list:
            self.on_list()
        return self.gh(args, payload)

    def ship(self, **options):
        self.reads, self.clock.pauses = [], []
        parse_args = ship.parse_args

        def parsed(argv):
            args = parse_args(argv)
            args.timeout, args.poll_interval = 1000, 7
            return args

        with patch.object(ship, "parse_args", parsed), patch.object(ship, "time", self.clock), \
                patch.object(ship, "wall_clock", lambda: EPOCH + self.clock.now):
            return self.cli.invoke(**options)

    def lose(self, how, *, started, after=60):
        """Lose the answer of the next dispatch or comment, then let some time pass."""
        self.lost, self.started = how, started
        if how == "kill":
            with self.assertRaises(Interrupted):
                self.ship()
        else:
            self.assertEqual(self.ship().returncode, 1)
        self.assertIsNone(self.lost)
        self.clock.now += after

    def record(self):
        path, = self.cli.state.rglob(f"ship-{HEAD}.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def sent(self):
        return len(self.cli.dispatches), len(self.cli.comments), len(self.cli.merges)

    def list_reads(self):
        return sum(read.startswith(RUNS) for read in self.reads)

    def assert_merged(self, result, *, dispatches=1, run_id=RUN):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), (dispatches, 1, 1))
        self.assertIn(f"gate_run={run_id}\n", result.stdout)
        self.assertEqual(self.record()["phase"], "complete")

    def assert_unconfirmed(self):
        before = self.record()
        result = self.ship()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr.splitlines()[-1],
                         f"workro-ship: dispatch_unconfirmed {ship.DispatchUnrecorded().detail}")
        self.assertEqual(self.cli.statuses[-1]["description"], "dispatch_unconfirmed")
        self.assertEqual(self.sent(), (1, 0, 0))
        self.assertEqual(self.record(), before)

    def test_a_started_run_is_found_and_taken(self):
        for how in LOST:
            with self.subTest(how=how):
                self.start()
                self.lose(how, started=True, after=0)  # A run that is found needs no waiting time.
                self.assert_merged(self.ship())
                self.assertEqual((self.list_reads(), self.clock.pauses), (1, []))

    def test_a_newest_run_is_taken_and_a_run_of_another_dispatch_is_not(self):
        self.lose("kill", started=True)
        self.start_run(RUN + 1, at=5)
        self.start_run(RUN + 2, at=9)
        directory = next(self.cli.state.rglob(f"ship-{HEAD}.json")).parent
        (directory / f"run-{RUN + 2}.json").write_text("{}", encoding="utf-8")
        self.assert_merged(self.ship(), run_id=RUN + 1)

    def test_a_found_run_keeps_every_check(self):
        for values, reason in ((dict(head_sha=OTHER), "run_binding_mismatch"),
                               (dict(run_attempt=2), "run_binding_mismatch"),
                               (dict(status="completed", conclusion="success"), "gate_tree_mismatch")):
            with self.subTest(values=values):
                self.start()
                self.lose("kill", started=True)
                self.runs[RUN].update(values)
                if reason == "gate_tree_mismatch":
                    self.cli.gate_tree = OTHER
                if "run_attempt" in values:  # The first attempt was green, so this is no known failure.
                    self.runs[1] = dict(self.runs[RUN], id=RUN, run_attempt=1)
                self.assertIn(reason, self.ship().stderr)
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_b_no_run_is_proved_by_two_readings_and_sent_once(self):
        for how in LOST:
            with self.subTest(how=how):
                self.start()
                self.lose(how, started=False)
                first = self.record()["dispatch"]
                self.assert_merged(self.ship(), dispatches=2)
                self.assertEqual((self.list_reads(), self.clock.pauses), (2, [20]))
                self.assertNotEqual(self.record()["dispatch"], first)
                self.assertEqual(len(self.runs), 1)

    def test_b_red_new_gate_is_not_replaced_in_the_same_call(self):
        self.lose("kill", started=False)
        self.cli.run["conclusion"] = "failure"
        self.assertIn("gate_failed", self.ship().stderr)
        self.assertEqual((self.sent(), self.record()["outcome"]), ((2, 0, 0), "gate_failed"))

    def test_b_run_that_appears_for_the_second_reading_is_taken(self):
        self.lose("kill", started=False)

        def appear():
            if self.list_reads() == 2:
                self.start_run(RUN)

        self.on_list = appear
        self.assert_merged(self.ship())

    def test_b_records_of_other_dispatches_do_not_hide_the_proof(self):
        self.cli.run["conclusion"] = "failure"
        self.assertIn("gate_failed", self.ship().stderr)
        self.cli.run["conclusion"] = "success"
        self.lose("kill", started=False)
        self.assert_merged(self.ship(), dispatches=3, run_id=RUN + 1)

    def test_c_no_proof_sends_nothing(self):
        cases = dict(base=dict(base=OTHER), heads=dict(heads=f"{QUEUED} {HEAD}"), cut=dict(heads=HEAD[:9]),
                     workflow=dict(path=".github/workflows/other.yml"), event=dict(event="push"),
                     branch=dict(head_branch="other"), unnamed=dict(display_title="Merge gate"))
        for name, values in cases.items():
            with self.subTest(name=name):
                self.start()
                self.lose("kill", started=False)
                self.start_run(RUN + 5, at=1, **values)
                self.assert_unconfirmed()

    def test_c_short_list_early_call_and_old_journal(self):
        for name in ("short", "early", "journal", "malformed"):
            with self.subTest(name=name):
                self.start()
                self.lose("kill", started=False, after=59 if name == "early" else 60)
                if name == "short":
                    self.cli.listed_runs = type("Cut", (list,), {"__len__": lambda runs: 1})()
                elif name == "malformed":
                    self.cli.listed_runs = [{"id": RUN}]
                elif name == "journal":
                    path, = self.cli.state.rglob(f"ship-{HEAD}.json")
                    record = self.record()
                    del record["dispatching_at"]
                    path.write_text(json.dumps(record), encoding="utf-8")
                self.assert_unconfirmed()
                self.assertNotIn(20, self.clock.pauses)

    def test_c_failed_reading_is_repeated_and_is_no_proof(self):
        for reading in (1, 2):
            for count in (4, 5):
                with self.subTest(reading=reading, count=count):
                    self.start()
                    self.lose("kill", started=False)
                    self.failing = lambda endpoint: (endpoint.startswith(RUNS)
                                                     and reading <= self.list_reads() < reading + count)
                    if count == 5:
                        self.assert_unconfirmed()
                    else:
                        self.assert_merged(self.ship(), dispatches=2)
                    self.assertEqual(self.clock.pauses.count(7), 4)

    def test_c_list_is_read_back_over_pages(self):
        self.lose("kill", started=False)
        for index in range(230):  # All of them are older than the phase; the second page is not needed.
            self.start_run(2000 + index, base=OTHER, at=-1000 - index)
        self.assert_merged(self.ship(), dispatches=2, run_id=RUN + 230)
        self.assertEqual(self.list_reads(), 2)
        self.start()
        self.lose("kill", started=True)
        directory = next(self.cli.state.rglob(f"ship-{HEAD}.json")).parent
        for index in range(100):  # Later gates with their own records fill the first page.
            self.start_run(2000 + index, base=OTHER, at=10 + index)
            (directory / f"run-{2000 + index}.json").write_text("{}", encoding="utf-8")
        self.assert_merged(self.ship())
        self.assertEqual(self.list_reads(), 2)

    def stop_before_merge(self):
        self.kill_before_merge = True
        with self.assertRaises(Interrupted):
            self.ship()
        self.assertEqual((self.record()["phase"], self.sent()), ("merging", (1, 1, 0)))

    def test_d_stopped_before_the_merge_checks_again_and_merges_once(self):
        self.stop_before_merge()
        self.assert_merged(self.ship())
        for part in ("/statuses", f"actions/runs/{RUN}", "git/ref/heads/main"):
            self.assertTrue(any(part in read for read in self.reads), part)

    def test_d_withdrawn_signature_stops_the_merge(self):
        self.stop_before_merge()
        self.cli.blind = "failure"
        self.assertIn("blind_not_success", self.ship().stderr)
        self.assertEqual((self.record()["phase"], self.sent()), ("commented", (1, 1, 0)))

    def test_d_withdrawn_signature_after_main_moved_stops_before_rebind(self):
        self.stop_before_merge()
        self.cli.main = self.cli.parent = OTHER
        self.cli.merge_bases[OTHER, HEAD] = BASE
        self.cli.blind = "failure"
        result = self.ship()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("blind_not_success", result.stderr)
        record = self.record()
        self.assertEqual((record["phase"], record["binding"]["main"], record["run_id"], self.sent()),
                         ("commented", MAIN, RUN, (1, 1, 0)))
        self.cli.blind = "success"
        result = self.ship()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.record()["phase"], self.record()["binding"]["main"], self.record()["run_id"], self.sent()),
                         ("complete", OTHER, RUN + 1, (2, 2, 1)))

    def test_e_merged_pull_request_is_recovered(self):
        self.cli.stop_at = "after_merge"
        with self.assertRaises(Interrupted):
            self.ship()
        self.assert_merged(self.ship())

    def test_e_other_answers_do_not_merge(self):
        for name in ("head", "closed", "unreadable"):
            with self.subTest(name=name):
                self.start()
                self.stop_before_merge()
                if name == "unreadable":
                    self.failing = lambda endpoint: endpoint == API + "pulls/7"
                else:
                    self.cli.prs[7] = OTHER if name == "head" else None
                self.assertEqual(self.ship().returncode, 1)
                self.assertEqual((self.record()["phase"], self.sent()), ("merging", (1, 1, 0)))

    def stop_at_comment(self, *, started):
        run_process = self.cli.fake_run

        def arm(argv, **kwargs):
            if argv[0] == "gh" and argv[2] == COMMENTS and kwargs.get("input"):
                self.lost, self.started = "error", started
            return run_process(argv, **kwargs)

        self.cli.fake_run = arm
        self.assertIn("comment_unconfirmed", self.ship().stderr)
        self.cli.fake_run = run_process
        self.assertEqual((self.record()["phase"], self.sent()), ("commenting", (1, int(started), 0)))

    def test_f_comment_is_posted_exactly_once(self):
        for started in (False, True):
            with self.subTest(started=started):
                self.start()
                self.stop_at_comment(started=started)
                self.assert_merged(self.ship())

    def test_f_unreadable_page_or_changed_comment_posts_nothing(self):
        for name in ("first", "second", "changed"):
            with self.subTest(name=name):
                self.start()
                self.stop_at_comment(started=name == "changed")
                if name == "changed":
                    self.cli.comments[0]["body"] += "edited"
                else:
                    self.cli.comments = [{"body": None}] * 100
                    page = "&page=1" if name == "first" else "&page=2"
                    self.failing = lambda endpoint: endpoint.startswith(COMMENTS) and endpoint.endswith(page)
                count = len(self.cli.comments)
                self.assertIn("comment_unconfirmed", self.ship().stderr)
                self.assertEqual((self.record()["phase"], self.sent()), ("commenting", (1, count, 0)))

    def test_g_failed_folder_sync_is_named_and_the_call_goes_on(self):
        fsync = os.fsync

        def refuse(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "synthetic")
            fsync(fd)

        with patch.object(os, "fsync", refuse):
            result = self.ship()
        self.assert_merged(result)
        self.assertIn("workro-ship: state_folder_sync_failed\n", result.stderr)

    def test_g_failed_replacement_still_fails(self):
        path = self.cli.root / "record"
        path.write_bytes(b"before")
        before = sorted(self.cli.root.iterdir())
        with patch.object(os, "replace", side_effect=OSError(errno.EIO, "synthetic")), self.assertRaises(OSError):
            ship.save_file(path, b"after")
        self.assertEqual((path.read_bytes(), sorted(self.cli.root.iterdir())), (b"before", before))

    def test_h_main_moved_after_a_lost_answer(self):
        for started in (True, False):
            with self.subTest(started=started):
                self.start()
                self.lose("kill", started=started)
                self.cli.main = self.cli.parent = OTHER
                self.cli.merge_bases[OTHER, HEAD] = BASE
                run_id = RUN + int(started)
                self.assert_merged(self.ship(), dispatches=2, run_id=run_id)
                self.assertEqual(self.cli.dispatches[-1], {"base_sha": OTHER, "head_shas": HEAD})
                self.assertEqual(self.record()["binding"]["main"], OTHER)
                self.assertEqual(self.clock.pauses, [] if started else [20])

    def test_check_only_sends_and_writes_nothing(self):
        def files():
            return {path: path.read_bytes() for path in self.cli.state.rglob("*") if path.is_file()}

        for stop, reason in ((lambda: self.lose("kill", started=True), "dispatch_unconfirmed"),
                             (self.stop_before_merge, "merge_unverified"),
                             (lambda: self.stop_at_comment(started=False), "comment_unconfirmed")):
            with self.subTest(reason=reason):
                self.start()
                stop()
                before, calls, sent = files(), self.cli.calls[:], self.sent()
                self.assertIn(reason, self.ship(check_only=True).stderr)
                self.assertEqual((files(), self.cli.calls, self.sent()), (before, calls, sent))
                self.assertEqual(self.list_reads(), 0)


if __name__ == "__main__":
    unittest.main()
