"""Rules for the standalone harness guards.

Each test locks one rule. Removing that rule makes the test fail.
"""

import datetime
import json
import multiprocessing
import os
import queue
import stat
import sys
import tempfile
import threading
import unittest

import workro.harness_guard as guard
from workro.harness_guard import (
    DEFAULT_MAX_HOPS,
    DEFAULT_SIZE_THRESHOLD,
    MAX_SAFE_INT,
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


def _claim_handoff_race_worker(directory, rounds, barrier, results):
    # One OS process. Each round waits until the latch is clear, then races claim_handoff.
    for round_index in range(rounds):
        barrier.wait(10)
        status = "ok"
        handoff = None
        detail = ""
        try:
            decision = claim_handoff(
                directory, "latch.json", "hop.json", 101, 100, 0, 6
            )
            handoff = bool(decision.handoff)
            detail = decision.reason
        except Exception as exc:
            status = "error"
            detail = "%s: %s" % (type(exc).__name__, exc)
        try:
            results.put((round_index, status, handoff, detail))
        finally:
            barrier.wait(10)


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

    def test_non_ascii_digits_are_rejected(self):
        # Arabic-Indic ١٠١ is 101. It must not count as a measured size.
        arabic = "\u0661\u0660\u0661"
        measured = decide_handoff(" %s " % arabic, 100, 0, 6)
        self.assertFalse(measured.handoff)
        self.assertEqual(measured.reason, "invalid_size")
        self.assertIsNone(measured.measured)

        # Fullwidth １００ must not become the threshold. 101 is under the 6 MiB default.
        fullwidth = "\uff11\uff10\uff10"
        fallback = decide_handoff(101, fullwidth, 0, 6)
        self.assertFalse(fallback.handoff)
        self.assertEqual(fallback.threshold, DEFAULT_SIZE_THRESHOLD)
        self.assertEqual(fallback.reason, "at_or_below_threshold")

    def test_oversized_digit_string_is_invalid(self):
        # Past the interpreter's digit limit this must not raise ValueError.
        # The helper is 3.11+ and only some 3.9/3.10 patches (not 3.9.6).
        getter = getattr(sys, "get_int_max_str_digits", None)
        limit = getter() if getter is not None else 0
        # Stay past MAX_SAFE_INT when the cap is missing or smaller than 16 digits.
        width = (limit + 1) if limit else 4301
        if width < 17:
            width = 17
        huge = "9" * width
        rejected = decide_handoff(huge, 100, 0, 6)
        self.assertFalse(rejected.handoff)
        self.assertEqual(rejected.reason, "invalid_size")
        self.assertIsNone(rejected.measured)

        fallback = decide_handoff(DEFAULT_SIZE_THRESHOLD + 1, huge, 0, huge)
        self.assertTrue(fallback.handoff)
        self.assertEqual(fallback.threshold, DEFAULT_SIZE_THRESHOLD)
        self.assertEqual(fallback.max_hops, DEFAULT_MAX_HOPS)
        self.assertEqual(fallback.reason, "over_threshold")

    def test_equal_size_does_not_create_state(self):
        with tempfile.TemporaryDirectory() as directory:
            decision = claim_handoff(
                directory, "latch.json", "hop.json", 100, 100, 0, 6
            )
            self.assertFalse(decision.handoff)
            self.assertEqual(decision.reason, "at_or_below_threshold")
            self.assertEqual(os.listdir(directory), [])


class LatchAndStateTests(unittest.TestCase):
    def test_concurrent_latch_allows_one_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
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

    def test_process_race_allows_one_handoff_each_round(self):
        workers = 4
        rounds = 3
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(workers + 1)
        results = ctx.Queue()
        started = []
        with tempfile.TemporaryDirectory() as raw:
            # Temp roots may be symlinks (macOS /var -> /private/var). The latch
            # refuses a symlink state directory, so resolve before any child opens it.
            root = os.path.realpath(raw)
            real_state = os.path.join(root, "state")
            os.mkdir(real_state, 0o700)
            alias = os.path.join(root, "alias")
            os.symlink(real_state, alias)
            directory = os.path.realpath(alias)
            self.assertEqual(directory, real_state)
            self.assertFalse(os.path.islink(directory))
            self.assertTrue(stat.S_ISDIR(os.lstat(directory).st_mode))
            processes = [
                ctx.Process(
                    target=_claim_handoff_race_worker,
                    args=(directory, rounds, barrier, results),
                )
                for _ in range(workers)
            ]
            try:
                for process in processes:
                    process.start()
                    started.append(process)
                for round_index in range(rounds):
                    barrier.wait(10)
                    barrier.wait(10)
                    round_results = [results.get(timeout=5) for _ in range(workers)]
                    self.assertEqual(
                        {item[0] for item in round_results},
                        {round_index},
                    )
                    self.assertTrue(all(item[1] == "ok" for item in round_results))
                    winners = [item for item in round_results if item[2] is True]
                    losers = [item for item in round_results if item[2] is False]
                    self.assertEqual(len(winners), 1)
                    self.assertEqual(winners[0][3], "over_threshold")
                    self.assertEqual(len(losers), workers - 1)
                    self.assertTrue(all(item[3] == "inflight" for item in losers))
                    names = sorted(os.listdir(directory))
                    self.assertEqual(names, ["hop.json", "latch.json"])
                    for name in names:
                        path = os.path.join(directory, name)
                        info = os.lstat(path)
                        self.assertTrue(stat.S_ISREG(info.st_mode))
                        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
                        with open(path, encoding="utf-8") as handle:
                            payload = json.loads(handle.read())
                        self.assertEqual(payload["hop"], 1)
                        self.assertEqual(payload["measured"], 101)
                        self.assertEqual(payload["threshold"], 100)
                    for name in names:
                        os.unlink(os.path.join(directory, name))
                    self.assertEqual(os.listdir(directory), [])
            finally:
                for process in started:
                    process.join(timeout=3)
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=3)
                while True:
                    try:
                        results.get_nowait()
                    except queue.Empty:
                        break
                results.close()
                results.cancel_join_thread()
        for process in started:
            self.assertEqual(process.exitcode, 0)

    def test_state_file_is_mode_0600_and_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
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

    def test_invalid_observation_fields_are_rejected(self):
        good = _obs(0, "out", "files", "sha")
        bad_times = (
            _obs("1", "out", "files", "sha"),
            _obs(None, "out", "files", "sha"),
            _obs(-1, "out", "files", "sha"),
            _obs(-0.1, "out", "files", "sha"),
            _obs(10 ** 400, "out", "files", "sha"),
            _obs(-(10 ** 400), "out", "files", "sha"),
            guard.Observation(-1, "out", "files", "sha"),
            guard.Observation(float("nan"), "out", "files", "sha"),
            guard.Observation(10 ** 400, "out", "files", "sha"),
            guard.Observation(-(10 ** 400), "out", "files", "sha"),
        )
        for item in bad_times:
            with self.assertRaises(ValueError):
                decide_stop([good, item])
        bad_digests = (
            _obs(1, 1, "files", "sha"),
            _obs(1, "out", None, "sha"),
            _obs(1, "out", "files", b"sha"),
            guard.Observation(1.0, "out", "files", None),
            guard.Observation(1.0, None, "files", "sha"),
        )
        for item in bad_digests:
            with self.assertRaises(ValueError):
                decide_stop([good, item])

    def test_observation_instance_checks_command_and_failed(self):
        # A built Observation must reject the same fields a mapping rejects.
        # Non-bool failed used to count as a command spin instead of ValueError.
        built = [
            guard.Observation(1.0, "out", "files", "sha", command=123, failed="no"),
            guard.Observation(2.0, "out", "files", "sha", command=123, failed="no"),
        ]
        mapped = []
        for item in built:
            row = _obs(item.timestamp, item.output_digest, item.files_digest, item.commit_sha)
            row["command"] = item.command
            row["failed"] = item.failed
            mapped.append(row)
        with self.assertRaises(ValueError) as built_error:
            decide_stop(built, spin_repeat=2)
        with self.assertRaises(ValueError) as mapped_error:
            decide_stop(mapped, spin_repeat=2)
        self.assertEqual(str(built_error.exception), "failed must be a bool")
        self.assertEqual(str(built_error.exception), str(mapped_error.exception))

        bad_command = guard.Observation(1.0, "out", "files", "sha", command=123, failed=True)
        mapped_command = _obs(1.0, "out", "files", "sha", command=123, failed=True)
        with self.assertRaises(ValueError) as built_command:
            decide_stop([bad_command], spin_repeat=2)
        with self.assertRaises(ValueError) as map_command:
            decide_stop([mapped_command], spin_repeat=2)
        self.assertEqual(str(built_command.exception), "command must be a string")
        self.assertEqual(str(built_command.exception), str(map_command.exception))

        valid = [
            guard.Observation(0.0, "a", "tree", "sha", command="pytest", failed=True),
            guard.Observation(1.0, "b", "tree", "sha", command="pytest", failed=True),
        ]
        decision = decide_stop(valid, stall_seconds=100, spin_repeat=2)
        self.assertTrue(decision.stop)
        self.assertEqual(decision.reason, "spin_command")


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

    def test_non_ascii_clock_digits_park_nothing(self):
        # Fullwidth 08:00-09:00 must not match. 08:30 would be inside ASCII bounds.
        tasks = self._tasks()
        plan = plan_nightly_wrap(
            tasks, now=_utc(8, 30, 0),
            window_start="\uff10\uff18:\uff10\uff10",
            window_end="\uff10\uff19:\uff10\uff10",
            tz_offset_minutes=0,
        )
        self.assertFalse(plan.in_window)
        self.assertEqual(plan.wrap_up, ())
        self.assertEqual(len(plan.continue_tasks), len(tasks))

    def test_out_of_range_timestamp_parks_nothing(self):
        # Any successful conversion falls inside 00:00-24:00. NaN and infinity do not.
        tasks = self._tasks()
        baseline = plan_nightly_wrap(
            tasks, now=float("nan"), window_start="00:00", window_end="24:00",
            tz_offset_minutes=0,
        )
        self.assertFalse(baseline.in_window)
        self.assertEqual(baseline.wrap_up, ())
        self.assertEqual(len(baseline.continue_tasks), len(tasks))
        for raw in (
            float("nan"), float("inf"), float("-inf"),
            1e20, -1e20, 253402300800.0, -(2 ** 63),
            10 ** 400, -(10 ** 400),
        ):
            plan = plan_nightly_wrap(
                tasks, now=raw, window_start="00:00", window_end="24:00",
                tz_offset_minutes=0,
            )
            self.assertEqual(plan, baseline, raw)


if __name__ == "__main__":
    unittest.main()
