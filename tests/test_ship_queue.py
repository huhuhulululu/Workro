"""Signed runs share the real ship lock, gate and merge against the synthetic Hub."""

from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import _helpers_ship as test_ship, test_ship_batch
from tests.test_batch_proof import REPO
from tests.test_s2_entry_ship import landing_deps
from workro import accept_core, entry_ship, ship


class ShipQueueTests(unittest.TestCase):
    member = test_ship_batch.ShipBatchTests.member
    counts = test_ship_batch.ShipBatchTests.counts

    def evidence(self, pr, *args, **kwargs):
        return test_ship.ShipTestBase.evidence(self, pr, *args, child_run=f"run-{pr}", **kwargs)

    def setUp(self):
        test_ship_batch.ShipBatchTests.setUp(self)
        self.directory = self.root / ".local/state/workro-ship" / accept_core._canonical_sha256(REPO.lower())
        self.queue = self.directory / "queue"
        self.err, self.waits, self.deps = io.StringIO(), [], {}
        for number in self.tasks:
            deps = landing_deps(self.run_dir(number), self.hub)
            deps.ship = Mock(wraps=deps.ship)
            deps.pull = Mock(wraps=deps.pull)
            deps.landing = Mock(wraps=deps.landing)
            self.deps[number] = deps

    def run_dir(self, number):
        return Path(self.tasks[number]["engine_state_dir"]).parent

    def path(self, number):
        return self.queue / f"{self.tasks[number]['head']}.json"

    def enqueue(self, number, age=1):
        """A run that died after publishing its file."""
        self.queue.mkdir(parents=True, exist_ok=True)
        path = self.path(number)
        path.write_text(json.dumps(self.tasks[number]), encoding="utf-8")
        os.utime(path, (age, age))

    def phase(self, number, *later, pause=None):
        children = []
        for pr in (number, *later):
            task = self.tasks[pr]
            spec = self.run_dir(pr) / "spec.json"
            spec.write_text(json.dumps(dict(allowed_files=task["allowed_files"])), encoding="utf-8")
            children.append(dict(task, child_run=f"run-{pr}", spec=str(spec)))
        journal = dict(repo=REPO, state_dir=self.tasks[number]["engine_state_dir"], children=children,
                       merges={}, hosts=[], origin=None)

        def sleep(seconds):
            self.waits.append(number)
            self.clock.sleep(seconds)
            if pause:
                pause()

        with redirect_stderr(self.err):
            return entry_ship.run(self.run_dir(number), journal, deps=self.deps[number], wait_seconds=180,
                                  monotonic=self.clock.monotonic, sleep=sleep)

    def finish(self, number, **options):
        result = self.phase(number, **options)
        self.assertEqual((result["status"], result["reason"]), ("done", "ok"), self.err.getvalue())
        merge = result["updates"]["merges"][str(number)]
        self.assertEqual(self.deps[number].deploy.call_args.args[:2], (REPO, merge))
        self.assertEqual(self.hub.prs[number]["state"], "closed")
        self.assertFalse(self.path(number).exists())
        return merge

    def behind_holder(self):
        commits = []
        with ExitStack() as holder:
            holder.enter_context(ship.repo_lock(self.directory, readonly=False))

            def release():
                self.assertEqual(self.counts(), (0, 0, 0, 0))
                self.assertEqual(set(self.queue.iterdir()), {self.path(7), self.path(8)})
                holder.close()

            def second():
                self.assertEqual(list(self.queue.iterdir()), [self.path(7)])
                commits.append(self.finish(8, pause=release))

            commits.append(self.finish(7, pause=second))
        self.assertEqual(self.waits, [7, 8])
        self.assertEqual(list(self.queue.iterdir()), [])
        return commits

    def test_two_signed_runs_behind_a_third_holder(self):
        commits = self.behind_holder()
        self.assertEqual(self.counts(), (1, 1, 1, 1))
        self.assertEqual(commits, [self.hub.prs[90]["merge_commit_sha"]] * 2)
        for number in (7, 8):
            self.assertFalse(self.hub.prs[number]["merged"])
            self.assertIn("#90", self.hub.comments[number][0]["body"])

    def test_refused_batch_lands_both_alone(self):
        self.hub.checks["batch"] = "FAILURE"
        commits = self.behind_holder()
        self.assertEqual(self.counts(), (1, 1, 3, 2))
        self.assertEqual(commits, [self.hub.prs[n]["merge_commit_sha"] for n in (8, 7)])
        self.assertEqual(len(self.err.getvalue().splitlines()), 1)
        self.assertIn("required_check_failed", self.err.getvalue())

    def hold(self, holder):
        holder.enter_context(ship.repo_lock(self.directory, readonly=False))

    def ship_8_between_two_holders(self, holder):
        self.assertEqual(self.waits, [7])
        holder.close()
        merge = self.finish(8)
        self.assertEqual(list(self.queue.iterdir()), [])
        self.hold(holder)
        return merge

    def assert_locked(self):
        with self.assertRaisesRegex(ship.Refused, "ship_busy"):
            with ship.repo_lock(self.directory, readonly=False):
                pass

    def test_member_sees_its_landing_while_the_lock_is_busy(self):
        commits = []
        with ExitStack() as holder:
            self.hold(holder)
            commits.append(self.finish(7, pause=lambda: commits.append(self.ship_8_between_two_holders(holder))))
            self.assert_locked()
        self.assertEqual((self.waits, self.counts()), ([7], (1, 1, 1, 1)))
        self.assertEqual(commits, [self.hub.prs[90]["merge_commit_sha"]] * 2)

    def test_member_looks_again_after_a_failed_look_while_the_lock_is_busy(self):
        commits = []
        with ExitStack() as holder:
            self.hold(holder)

            def pause():
                if not commits:
                    commits.append(self.ship_8_between_two_holders(holder))
                    self.hub.faults.append((r"GET commits/\w+/pulls", None))

            commits.append(self.finish(7, pause=pause))
            self.assert_locked()
        self.assertEqual((self.waits, self.hub.faults, self.counts()), ([7, 7], [], (1, 1, 1, 1)))
        self.assertEqual(commits, [self.hub.prs[90]["merge_commit_sha"]] * 2)

    def test_member_removed_as_the_bad_one_ships_alone_when_the_lock_is_free(self):
        looks = []
        with ExitStack() as holder:
            self.hold(holder)

            def pause():
                looks.append(self.deps[7].landing.call_count)
                if len(looks) == 1:
                    self.hub.prs[7]["draft"] = True
                    self.ship_8_between_two_holders(holder)
                    self.hub.prs[7]["draft"] = False
                else:
                    holder.close()

            merge = self.finish(7, pause=pause)
        self.assertIn("pr_draft #7", self.err.getvalue())
        self.assertEqual((self.waits, self.counts()), ([7, 7], (0, 0, 2, 2)))
        self.assertEqual([count - looks[0] for count in looks], [0, 1])
        self.assertEqual(merge, self.hub.prs[7]["merge_commit_sha"])
        self.assertNotIn("--batch", self.deps[7].ship.call_args.args[0])

    def green(self):
        self.hub.conclusion = "success"

    def test_red_gate_of_a_lone_run_gets_a_new_gate_after_one_pause(self):
        self.hub.conclusion = "failure"
        self.finish(7, pause=self.green)
        self.assertEqual((self.waits, self.counts()), ([7], (0, 0, 2, 1)))

    def test_red_batch_goes_alone_and_then_repeats_alone(self):
        self.enqueue(8)
        self.hub.conclusion = "failure"
        self.finish(7, pause=self.green)
        self.assertEqual((self.waits, self.counts()), ([7], (1, 1, 3, 1)))
        self.assertEqual(len(self.err.getvalue().splitlines()), 1)
        self.assertIn("gate_failed", self.err.getvalue())

    def test_busy_batch_reads_the_queue_again(self):
        self.member(9, "c")
        self.enqueue(8)
        with ExitStack() as holder:
            holder.enter_context(ship.repo_lock(self.directory, readonly=False))

            def replace_waiter():
                self.assertIn(str(self.path(8)), self.deps[7].ship.call_args.args[0])
                self.path(8).unlink()
                self.enqueue(9)
                holder.close()

            self.finish(7, pause=replace_waiter)
        self.assertEqual((self.waits, self.hub.prs[90]["title"]), ([7], "合批上线：#9、#7"))

    def test_both_choose_the_batch_before_either_takes_the_lock(self):
        self.enqueue(8)
        lock = ship.repo_lock

        def before_lock(*args, **kwargs):
            # The first call has already read both files. Let the second win the race.
            with patch.object(ship, "repo_lock", lock):
                self.finish(8)
            return lock(*args, **kwargs)

        with patch.object(ship, "repo_lock", before_lock):
            self.finish(7)
        for deps in self.deps.values():
            self.assertEqual(deps.ship.call_args.args[0].count("--batch"), 2)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_lone_run(self):
        self.finish(7)
        deps = self.deps[7]
        self.assertEqual((self.waits, deps.ship.call_count, deps.pull.call_count, deps.landing.call_count), ([], 1, 2, 2))
        deps.request_signature.assert_called_once()
        self.assertNotIn("--batch", deps.ship.call_args.args[0])
        self.assertEqual(self.counts(), (0, 0, 1, 1))

    def test_only_the_next_child_is_offered(self):
        real_ship = self.deps[7].ship

        def inspect(argv):
            number = int(argv[argv.index("--pr") + 1])
            self.assertEqual(list(self.queue.iterdir()), [self.path(number)])
            self.assertEqual(json.loads(self.path(number).read_text(encoding="utf-8")), self.tasks[number])
            return real_ship(argv)

        self.deps[7].ship = inspect
        result = self.phase(7, 8)
        self.assertEqual((result["status"], self.counts(), list(self.queue.iterdir())), ("done", (0, 0, 2, 2), []))

    def test_stopped_run_is_skipped_before_reading_its_pull_request(self):
        self.enqueue(8)
        (self.run_dir(8) / "stop").touch()
        self.finish(7)
        self.assertEqual(self.deps[7].pull.call_count, 2)
        self.assertEqual(self.counts(), (0, 0, 1, 1))
        self.assertTrue(self.path(8).exists())

    def test_oldest_three_others_even_if_their_runs_have_died(self):
        for number, name in ((9, "c"), (10, "d"), (11, "e")):
            self.member(number, name)
        for age, number in enumerate((10, 8, 11, 9), 1):
            self.enqueue(number, age)
        self.finish(7)
        self.assertEqual(self.hub.prs[90]["title"], "合批上线：#10、#8、#11、#7")
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_named_bad_member_is_removed_and_retry_stays_alone(self):
        self.member(9, "c")
        self.enqueue(8)
        self.enqueue(9, 2)
        self.hub.prs[8]["draft"] = True
        real_ship = self.deps[7].ship

        def retry_once(argv):
            if "--batch" not in argv:
                self.assertEqual(list(self.queue.iterdir()), [self.path(9)])
                if not self.waits:
                    return 1, "workro-ship: main_moved\n"
            return real_ship(argv)

        self.deps[7].ship = retry_once
        self.finish(7)
        self.assertIn("pr_draft #8", self.err.getvalue())
        self.assertEqual((self.waits, self.counts()), ([7], (0, 0, 1, 1)))

    def test_failed_look_after_success_repeats_only_the_look(self):
        self.enqueue(8)
        self.hub.after["merge"] = lambda: self.hub.faults.extend([(r"GET commits/\w+/pulls", None)] * 2)
        self.finish(7)
        self.assertEqual((self.waits, self.deps[7].ship.call_count, self.counts()), ([7, 7], 1, (1, 1, 1, 1)))

    def test_failed_look_stops_at_the_existing_deadline(self):
        self.enqueue(8)
        self.hub.after["merge"] = lambda: self.hub.faults.extend([(r"GET commits/\w+/pulls", None)] * 3)
        result = self.phase(7)
        self.assertEqual((result["status"], result["reason"]), ("waiting", "landing_unverified"))
        self.assertEqual((self.clock.now, self.deps[7].ship.call_count), (180, 1))
        self.assertFalse(self.path(7).exists())
        self.finish(7)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_empty_look_after_batch_merge_retries_without_shipping_alone(self):
        self.enqueue(8)
        real = self.deps[7].landing._mock_wraps
        answers = iter([None, None])
        def delayed(repo, head):
            try:
                return next(answers)
            except StopIteration:
                return real(repo, head)
        self.deps[7].landing.side_effect = delayed
        self.finish(7)
        self.assertEqual((self.deps[7].ship.call_count, self.counts()), (1, (1, 1, 1, 1)))

    def test_empty_look_after_batch_merge_waits_until_limit_without_second_merge(self):
        self.enqueue(8)
        self.deps[7].landing.return_value = None
        result = self.phase(7)
        self.assertEqual((result["status"], result["reason"], self.counts()), ("waiting", "landing_unverified", (1, 1, 1, 1)))

    def test_kill_during_batch_and_resume(self):
        self.enqueue(8)
        self.hub.kill = "merge"
        with self.assertRaises(test_ship_batch.Killed):
            self.phase(7)
        self.assertEqual(list(self.queue.iterdir()), [self.path(8)])
        self.assertEqual(self.finish(7), self.finish(8))
        self.assertEqual((self.counts(), list(self.queue.iterdir())), ((1, 1, 1, 1), []))

    def test_kill_before_batch_merge_and_resume(self):
        self.enqueue(8)
        self.hub.kill = "before_merge"
        with self.assertRaises(test_ship_batch.Killed):
            self.phase(7)
        self.finish(7)
        self.finish(8)
        self.assertEqual(self.counts(), (1, 1, 3, 3))

    def test_queue_unavailable(self):
        self.directory.mkdir(parents=True)
        self.queue.touch()
        self.finish(7)
        self.assertEqual(self.counts(), (0, 0, 1, 1))

    def test_unreadable_member_moved_head_and_closed_pull_are_skipped(self):
        self.member(9, "c")
        self.enqueue(8)
        self.enqueue(9)
        self.hub.prs[8]["state"] = "closed"
        self.hub.move(9, self.hub.start)
        bad = self.queue / ("f" * 40 + ".json")
        bad.write_text("unreadable", encoding="utf-8")
        self.finish(7)
        self.assertEqual(self.err.getvalue().splitlines(), [f"workro go: unreadable queue file {bad.name!r}"])
        self.assertEqual(self.counts(), (0, 0, 1, 1))
