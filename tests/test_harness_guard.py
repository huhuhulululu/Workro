"""Rules for the standalone harness guards.

Each test locks one rule. Removing that rule makes the test fail.
"""

import datetime
import json
import os
import tempfile
import threading
import unittest

import workro.harness_guard as guard
from workro.harness_guard import (
    DEFAULT_MAX_HOPS,
    DEFAULT_SIZE_THRESHOLD,
    MAX_SAFE_INT,
    Observation,
    atomic_write_0600,
    claim_handoff,
    decide_handoff,
    decide_stop,
    plan_nightly_wrap,
)


def _utc(hour, minute, second=0):
    moment = datetime.datetime(
        2026, 6, 1, hour, minute, second, tzinfo=datetime.timezone.utc
    )
    return moment.timestamp()


def _obs(timestamp, output, files, commit, command=None, failed=False):
    item = {
        "timestamp": timestamp,
        "output_digest": output,
        "files_digest": files,
        "commit_sha": commit,
    }
    if command is not None:
        item["command"] = command
        item["failed"] = failed
    return item


class ThresholdHandoffTests(unittest.TestCase):
    def test_equal_threshold_does_not_handoff(self):
        decision = decide_handoff(100, 100, 0, 6)
        self.assertFalse(decision.handoff)
        self.assertEqual(decision.reason, "at_or_below_threshold")
        self.assertIsNone(decision.next_hop)

        below = decide_handoff(99, 100, 0, 6)
        self.assertFalse(below.handoff)
        self.assertEqual(below.reason, "at_or_below_threshold")

        text = decide_handoff("100", "100", 0, 6)
        self.assertFalse(text.handoff)
        self.assertEqual(text.reason, "at_or_below_threshold")

    def test_greater_threshold_does_handoff(self):
        decision = decide_handoff(101, 100, 0, 6)
        self.assertTrue(decision.handoff)
        self.assertEqual(decision.reason, "over_threshold")
        self.assertEqual(decision.next_hop, 1)
        self.assertEqual(decision.threshold, 100)
        self.assertEqual(decision.measured, 101)

        spaced = decide_handoff(" 101 ", 100, 0, DEFAULT_MAX_HOPS)
        self.assertTrue(spaced.handoff)
        self.assertEqual(spaced.next_hop, 1)

    def test_hop_limit_blocks_the_next_handoff(self):
        allowed = decide_handoff(101, 100, DEFAULT_MAX_HOPS - 1, DEFAULT_MAX_HOPS)
        self.assertTrue(allowed.handoff)
        self.assertEqual(allowed.next_hop, DEFAULT_MAX_HOPS)

        blocked = decide_handoff(101, 100, DEFAULT_MAX_HOPS, DEFAULT_MAX_HOPS)
        self.assertFalse(blocked.handoff)
        self.assertEqual(blocked.reason, "hop_limit")
        self.assertEqual(blocked.next_hop, DEFAULT_MAX_HOPS + 1)

        # A size that is over the threshold still does not start another hop.
        self.assertGreater(blocked.measured, blocked.threshold)

    def test_invalid_or_unsafe_integers_fall_back(self):
        # Invalid threshold falls back to the default, so the default size is not over.
        at_default = decide_handoff(DEFAULT_SIZE_THRESHOLD, "nope", 0, 6)
        self.assertFalse(at_default.handoff)
        self.assertEqual(at_default.threshold, DEFAULT_SIZE_THRESHOLD)
        self.assertEqual(at_default.reason, "at_or_below_threshold")

        # An unsafe integer is not kept. One past the default still hands off.
        unsafe = str(MAX_SAFE_INT + 1)
        over_default = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, unsafe, 0, 6)
        self.assertTrue(over_default.handoff)
        self.assertEqual(over_default.threshold, DEFAULT_SIZE_THRESHOLD)

        # Zero and bool are not positive limits. Missing values use the defaults.
        zero_max = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, None, 0, "0")
        self.assertTrue(zero_max.handoff)
        self.assertEqual(zero_max.max_hops, DEFAULT_MAX_HOPS)

        false_threshold = decide_handoff(DEFAULT_SIZE_THRESHOLD, False, 0, 6)
        self.assertFalse(false_threshold.handoff)
        self.assertEqual(false_threshold.threshold, DEFAULT_SIZE_THRESHOLD)

        missing_max = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, 1, DEFAULT_MAX_HOPS, None)
        self.assertFalse(missing_max.handoff)
        self.assertEqual(missing_max.reason, "hop_limit")
        self.assertEqual(missing_max.max_hops, DEFAULT_MAX_HOPS)

        self.assertEqual(decide_handoff(True, 100, 0, 6).reason, "invalid_size")
        self.assertEqual(decide_handoff("+101", 100, 0, 6).reason, "invalid_size")
        self.assertEqual(decide_handoff(101.0, 100, 0, 6).reason, "invalid_size")
        self.assertEqual(decide_handoff(101, 100, True, 6).reason, "invalid_hop")

    def test_equal_size_does_not_create_state(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = os.path.realpath(directory)
            decision = claim_handoff(
                directory, "latch.json", "hop.json", 100, 100, 0, 6
            )
            self.assertFalse(decision.handoff)
            self.assertEqual(decision.reason, "at_or_below_threshold")
            self.assertEqual(os.listdir(directory), [])


class LatchAndStateTests(unittest.TestCase):
    def test_concurrent_latch_allows_one_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = os.path.realpath(directory)
            barrier = threading.Barrier(2)
            results = []

            def start():
                barrier.wait()
                decision = claim_handoff(
                    directory, "latch.json", "hop.json", 101, 100, 0, 6
                )
                results.append(decision)

            threads = [threading.Thread(target=start) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            self.assertEqual(sorted(item.handoff for item in results), [False, True])
            reasons = sorted(item.reason for item in results)
            self.assertEqual(reasons, ["inflight", "over_threshold"])

            latch_path = os.path.join(directory, "latch.json")
            inode = os.stat(latch_path).st_ino
            again = claim_handoff(
                directory, "latch.json", "hop.json", 101, 100, 0, 6
            )
            self.assertFalse(again.handoff)
            self.assertEqual(again.reason, "inflight")
            self.assertEqual(os.stat(latch_path).st_ino, inode)

            for name in ("latch.json", "hop.json"):
                mode = os.stat(os.path.join(directory, name)).st_mode & 0o777
                self.assertEqual(mode, 0o600)
            with open(latch_path, encoding="utf-8") as handle:
                latch = json.loads(handle.read())
            self.assertEqual(latch["hop"], 1)

    def test_state_file_is_mode_0600_and_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = os.path.realpath(directory)
            os.chmod(directory, 0o755)
            first = atomic_write_0600(directory, "hop.json", {"version": 1, "hop": 1})
            self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(first).st_mode & 0o777, 0o600)
            with open(first, encoding="utf-8") as handle:
                self.assertEqual(json.loads(handle.read()), {"hop": 1, "version": 1})

            os.chmod(first, 0o644)
            second = atomic_write_0600(directory, "hop.json", {"version": 1, "hop": 2})
            self.assertEqual(os.stat(second).st_mode & 0o777, 0o600)
            with open(second, "rb") as handle:
                previous = handle.read()
            self.assertEqual(json.loads(previous.decode("utf-8"))["hop"], 2)

            real_replace = guard.os.replace

            def fail_replace(src, dst):
                raise OSError("replace failed")

            guard.os.replace = fail_replace
            try:
                with self.assertRaises(OSError):
                    atomic_write_0600(directory, "hop.json", {"version": 1, "hop": 3})
            finally:
                guard.os.replace = real_replace

            with open(second, "rb") as handle:
                self.assertEqual(handle.read(), previous)
            leftovers = [name for name in os.listdir(directory) if name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            with self.assertRaises(ValueError):
                atomic_write_0600(directory, "../escape.json", {"hop": 9})
            parent = os.path.dirname(directory)
            self.assertFalse(os.path.exists(os.path.join(parent, "escape.json")))

    def test_failed_state_write_rolls_back_latch(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = os.path.realpath(directory)
            real_replace = guard.os.replace

            def fail_replace(src, dst):
                raise OSError("replace failed")

            guard.os.replace = fail_replace
            try:
                with self.assertRaises(OSError):
                    claim_handoff(directory, "latch.json", "hop.json", 101, 100, 0, 6)
            finally:
                guard.os.replace = real_replace
            self.assertFalse(os.path.exists(os.path.join(directory, "latch.json")))
            self.assertFalse(os.path.exists(os.path.join(directory, "hop.json")))
            decision = claim_handoff(directory, "latch.json", "hop.json", 101, 100, 0, 6)
            self.assertTrue(decision.handoff)
            self.assertEqual(decision.reason, "over_threshold")


class StopTests(unittest.TestCase):
    def test_single_observation_never_stops(self):
        one = _obs(100, "same", "files", "abc", command="make", failed=True)
        decision = decide_stop([one], stall_seconds=1, spin_repeat=1)
        self.assertFalse(decision.stop)
        self.assertEqual(decision.reason, "continue")

    def test_spin_repeat_below_two_does_not_stop(self):
        pair = [
            _obs(0, "a", "files-a", "sha1", command="make", failed=True),
            _obs(1, "b", "files-b", "sha2", command="other", failed=True),
        ]
        decision = decide_stop(pair, stall_seconds=1, spin_repeat=1)
        self.assertFalse(decision.stop)
        self.assertEqual(decision.reason, "continue")

    def test_stall_requires_quiet_output_and_commit(self):
        quiet = [
            _obs(0, "out", "files", "sha1"),
            _obs(11, "out", "files", "sha1"),
        ]
        stalled = decide_stop(quiet, stall_seconds=10, spin_repeat=5)
        self.assertTrue(stalled.stop)
        self.assertEqual(stalled.reason, "stall")

        exact = [
            _obs(0, "out", "files", "sha1"),
            _obs(10, "out", "files", "sha1"),
        ]
        self.assertEqual(
            decide_stop(exact, stall_seconds=10, spin_repeat=5).reason, "continue"
        )

        short = [
            _obs(0, "out", "files", "sha1"),
            _obs(9, "out", "files", "sha1"),
        ]
        self.assertFalse(decide_stop(short, stall_seconds=10, spin_repeat=5).stop)
        self.assertEqual(
            decide_stop(short, stall_seconds=10, spin_repeat=5).reason, "continue"
        )

        new_output = [
            _obs(0, "out", "files", "sha1"),
            _obs(30, "out-2", "files", "sha1"),
        ]
        self.assertEqual(
            decide_stop(new_output, stall_seconds=10, spin_repeat=5).reason, "continue"
        )

        new_commit = [
            _obs(0, "out", "files", "sha1"),
            _obs(30, "out", "files", "sha2"),
        ]
        self.assertEqual(
            decide_stop(new_commit, stall_seconds=10, spin_repeat=5).reason, "continue"
        )

    def test_spin_output_and_failing_command(self):
        polls = [_obs(tick, "same", "tree", "sha") for tick in (0, 5, 10, 15)]
        quiet_poll = decide_stop(polls, stall_seconds=90, spin_repeat=4)
        self.assertFalse(quiet_poll.stop)
        self.assertEqual(quiet_poll.reason, "continue")

        files_moved_output = [
            _obs(0, "same", "tree", "sha"),
            _obs(30, "same", "tree-2", "sha"),
        ]
        self.assertEqual(
            decide_stop(files_moved_output, stall_seconds=10, spin_repeat=2).reason,
            "continue",
        )
        commit_moved_output = [
            _obs(0, "same", "tree", "sha"),
            _obs(30, "same", "tree", "sha2"),
        ]
        self.assertEqual(
            decide_stop(commit_moved_output, stall_seconds=10, spin_repeat=2).reason,
            "continue",
        )

        held = [
            _obs(0, "same", "tree", "sha"),
            _obs(10, "same", "tree", "sha"),
            _obs(20, "same", "tree", "sha"),
        ]
        spun = decide_stop(held, stall_seconds=20, spin_repeat=3)
        self.assertTrue(spun.stop)
        self.assertEqual(spun.reason, "spin_output")

        short_repeat = held[:2]
        self.assertEqual(
            decide_stop(short_repeat, stall_seconds=20, spin_repeat=3).reason,
            "continue",
        )

        recovered = held + [_obs(40, "different", "tree", "sha")]
        self.assertEqual(
            decide_stop(recovered, stall_seconds=20, spin_repeat=3).reason, "continue"
        )

        failing = [
            _obs(0, "a", "tree", "sha1", command="pytest", failed=True),
            _obs(1, "b", "tree", "sha1", command="pytest", failed=True),
            _obs(2, "c", "tree", "sha2", command="pytest", failed=True),
        ]
        command_spin = decide_stop(failing, stall_seconds=100, spin_repeat=3)
        self.assertTrue(command_spin.stop)
        self.assertEqual(command_spin.reason, "spin_command")

        files_moved = [
            _obs(0, "a", "tree", "sha1", command="pytest", failed=True),
            _obs(1, "b", "tree", "sha1", command="pytest", failed=True),
            _obs(2, "c", "tree-2", "sha1", command="pytest", failed=True),
        ]
        self.assertEqual(
            decide_stop(files_moved, stall_seconds=100, spin_repeat=3).reason,
            "continue",
        )

        one_ok = [
            _obs(0, "a", "tree", "sha1", command="pytest", failed=True),
            _obs(1, "b", "tree", "sha1", command="pytest", failed=False),
            _obs(2, "c", "tree", "sha1", command="pytest", failed=True),
        ]
        self.assertEqual(
            decide_stop(one_ok, stall_seconds=100, spin_repeat=3).reason, "continue"
        )


class NightlyWrapTests(unittest.TestCase):
    def _tasks(self):
        return [
            {"id": "new-low", "priority": 2, "age": 5},
            {"id": "old-mid", "priority": 1, "age": 50},
            {"id": "new-mid", "priority": 1, "age": 5},
            {"id": "tie-b", "priority": 1, "age": 50},
            {"id": "tie-a", "priority": 1, "age": 50},
            {"id": "urgent", "priority": 0, "age": 1},
        ]

    def test_window_edges_park_nothing_outside(self):
        tasks = self._tasks()
        at_start = plan_nightly_wrap(
            tasks, now=_utc(8, 0, 0), window_start="08:00", window_end="09:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(at_start.in_window)
        self.assertEqual([item.action for item in at_start.wrap_up], ["checkpoint_and_park"] * 6)
        self.assertEqual(at_start.continue_tasks, ())

        before_end = plan_nightly_wrap(
            tasks, now=_utc(8, 59, 59), window_start="08:00:00", window_end="09:00:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(before_end.in_window)
        self.assertEqual(len(before_end.wrap_up), 6)

        at_end = plan_nightly_wrap(
            tasks, now=_utc(9, 0, 0), window_start="08:00", window_end="09:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(at_end.in_window)
        self.assertEqual(at_end.wrap_up, ())
        self.assertEqual(len(at_end.continue_tasks), 6)
        self.assertTrue(all(item.action == "continue" for item in at_end.continue_tasks))

        before_start = plan_nightly_wrap(
            tasks, now=_utc(7, 59, 59), window_start="08:00", window_end="09:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(before_start.in_window)
        self.assertEqual(before_start.wrap_up, ())

        overnight_inside = plan_nightly_wrap(
            tasks, now=_utc(23, 0, 0), window_start="22:00", window_end="06:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(overnight_inside.in_window)
        early = plan_nightly_wrap(
            tasks, now=_utc(5, 59, 59), window_start="22:00", window_end="06:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(early.in_window)
        at_morning = plan_nightly_wrap(
            tasks, now=_utc(6, 0, 0), window_start="22:00", window_end="06:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(at_morning.in_window)
        self.assertEqual(at_morning.wrap_up, ())
        midday = plan_nightly_wrap(
            tasks, now=_utc(12, 0, 0), window_start="22:00", window_end="06:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(midday.in_window)

        empty = plan_nightly_wrap(
            tasks, now=_utc(8, 0, 0), window_start="08:00", window_end="08:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(empty.in_window)
        self.assertEqual(empty.wrap_up, ())

    def test_ordering_and_timezone_offset(self):
        tasks = self._tasks()
        expected = ["urgent", "old-mid", "tie-a", "tie-b", "new-mid", "new-low"]
        inside = plan_nightly_wrap(
            tasks, now=_utc(8, 30, 0), window_start="08:00", window_end="09:00",
            tz_offset_minutes=0,
        )
        self.assertEqual([item.id for item in inside.wrap_up], expected)
        self.assertEqual([item.priority for item in inside.wrap_up], [0, 1, 1, 1, 1, 2])
        self.assertEqual([item.age for item in inside.wrap_up], [1, 50, 50, 50, 5, 5])

        outside = plan_nightly_wrap(
            tasks, now=_utc(12, 0, 0), window_start="08:00", window_end="09:00",
            tz_offset_minutes=0,
        )
        self.assertEqual(outside.wrap_up, ())
        self.assertEqual([item.id for item in outside.continue_tasks], expected)

        # 01:00 UTC plus two hours is 03:00 local, outside 00:00-02:00.
        shifted = plan_nightly_wrap(
            tasks, now=_utc(1, 0, 0), window_start="00:00", window_end="02:00",
            tz_offset_minutes=120,
        )
        self.assertFalse(shifted.in_window)
        self.assertEqual(shifted.wrap_up, ())

        local_inside = plan_nightly_wrap(
            tasks, now=_utc(1, 0, 0), window_start="00:00", window_end="02:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(local_inside.in_window)
        self.assertEqual([item.id for item in local_inside.wrap_up], expected)

        # The input list is not reordered or rewritten.
        self.assertEqual(tasks[0]["id"], "new-low")


class ParsingGuardTests(unittest.TestCase):
    def test_non_ascii_digits_are_rejected(self):
        # Unicode decimal digits are not sizes, limits, or clock fields.
        arabic_101 = "\u0661\u0660\u0661"
        fullwidth_100 = "\uff11\uff10\uff10"
        self.assertEqual(decide_handoff(arabic_101, 100, 0, 6).reason, "invalid_size")
        fallback = decide_handoff(101, fullwidth_100, 0, 6)
        self.assertFalse(fallback.handoff)
        self.assertEqual(fallback.threshold, DEFAULT_SIZE_THRESHOLD)
        self.assertEqual(fallback.reason, "at_or_below_threshold")

        tasks = [{"id": "one", "priority": 0, "age": 1}]
        clocks = plan_nightly_wrap(
            tasks,
            now=_utc(8, 30, 0),
            window_start="\uff10\uff18:\uff10\uff10",
            window_end="\uff10\uff19:\uff10\uff10",
            tz_offset_minutes=0,
        )
        self.assertFalse(clocks.in_window)
        self.assertEqual(clocks.wrap_up, ())

    def test_huge_digit_string_is_invalid(self):
        # Past the integer-string limit this must not raise; it is not a safe int.
        huge = "9" * 5000
        threshold = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, huge, 0, 6)
        self.assertTrue(threshold.handoff)
        self.assertEqual(threshold.threshold, DEFAULT_SIZE_THRESHOLD)
        self.assertEqual(threshold.reason, "over_threshold")
        self.assertEqual(decide_handoff(huge, 100, 0, 6).reason, "invalid_size")
        hops = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, 100, 0, huge)
        self.assertTrue(hops.handoff)
        self.assertEqual(hops.max_hops, DEFAULT_MAX_HOPS)

    def test_out_of_range_timestamp_is_invalid(self):
        # Finite values fromtimestamp cannot convert are invalid, the same as NaN.
        tasks = [{"id": "one", "priority": 0, "age": 1}]
        nan_plan = plan_nightly_wrap(
            tasks, now=float("nan"), window_start="00:00", window_end="24:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(nan_plan.in_window)
        for moment in (1e18, 1e20, 253402300800.0, -1e20, -62135596801.0):
            plan = plan_nightly_wrap(
                tasks, now=moment, window_start="00:00", window_end="24:00",
                tz_offset_minutes=0,
            )
            self.assertEqual(plan, nan_plan)
        inside = plan_nightly_wrap(
            tasks, now=_utc(8, 30, 0), window_start="00:00", window_end="24:00",
            tz_offset_minutes=0,
        )
        self.assertTrue(inside.in_window)
        self.assertEqual(inside.wrap_up[0].action, "checkpoint_and_park")

    def test_observation_inputs_are_validated(self):
        # Mappings and Observation values share one rejection path.
        def rejected(item):
            with self.assertRaises(ValueError):
                decide_stop([item])

        rejected(_obs(-1, "out", "files", "sha"))
        rejected(_obs("100", "out", "files", "sha"))
        rejected(_obs(float("nan"), "out", "files", "sha"))
        rejected({
            "timestamp": 1,
            "output_digest": 1,
            "files_digest": "files",
            "commit_sha": "sha",
        })
        rejected(Observation(-1, "out", "files", "sha"))
        rejected(Observation("100", "out", "files", "sha"))
        rejected(Observation(True, "out", "files", "sha"))
        rejected(Observation(1, 5, "files", "sha"))
        rejected(Observation(1, "out", None, "sha"))
        rejected(Observation(1, "out", "files", b"sha"))

        with self.assertRaises(ValueError) as negative:
            decide_stop([_obs(-1, "out", "files", "sha")])
        with self.assertRaises(ValueError) as textual:
            decide_stop([_obs("100", "out", "files", "sha")])
        self.assertEqual(str(negative.exception), "timestamp must be a finite number")
        self.assertEqual(str(textual.exception), str(negative.exception))

        kept = decide_stop([Observation(0, "out", "files", "sha")])
        self.assertFalse(kept.stop)
        self.assertEqual(kept.reason, "continue")


if __name__ == "__main__":
    unittest.main()
