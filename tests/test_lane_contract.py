"""Per-lane dispatch contract: attempt, lease, and receipt.

Synthetic fixtures only. This suite does not create a temporary directory.
The module path is resolved with os.path.realpath so a symlinked checkout
still loads this tree.
"""

import os
import sys
import unittest
from collections import UserString

_SRC = os.path.realpath(
    os.path.join(os.path.dirname(os.path.realpath(__file__)), os.pardir, "src")
)
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import workro.lane_contract as lane


BASE = "ab" * 20
HEAD = "cd" * 20
OTHER = "12" * 20
DIFF = "ef" * 32
TOKEN = "attempt-token-1"
TOKEN_B = "attempt-token-2"


def _attempt(**over):
    body = {
        "lane_id": "vm-lane",
        "task_id": "task-1",
        "attempt_number": 1,
        "token": TOKEN,
        "base_sha": BASE,
        "deadline": 200,
        "started_at": 100,
    }
    body.update(over)
    return body


def _lease(**over):
    body = {
        "token": TOKEN,
        "plane": "vm",
        "holder": "holder-1",
        "expires_at": 180,
    }
    body.update(over)
    return body


def _write(**over):
    body = {
        "token": TOKEN,
        "outcome": "succeeded",
        "finished_at": 150,
        "base_sha": BASE,
        "head_sha": HEAD,
    }
    body.update(over)
    return body


def _review(**over):
    body = {
        "token": TOKEN,
        "outcome": "succeeded",
        "finished_at": 150,
        "verdict": "approve",
        "diff_sha256": DIFF,
    }
    body.update(over)
    return body


class _Boom(dict):
    def get(self, *args, **kwargs):
        raise RuntimeError("bad input")

    def __contains__(self, key):
        raise RuntimeError("bad input")


class _BoomSeq(list):
    def __iter__(self):
        raise RuntimeError("bad input")


class AttemptContractTests(unittest.TestCase):
    def test_valid_attempt_round_trips(self):
        raw = _attempt()
        snapshot = dict(raw)
        parsed, error = lane.validate_attempt(raw)
        self.assertIsNone(error)
        self.assertEqual(raw, snapshot)
        self.assertEqual(
            parsed,
            lane.Attempt("vm-lane", "task-1", 1, TOKEN, BASE, 200, 100),
        )
        self.assertIsNone(lane.validate_attempt(_attempt(started_at=200))[1])

    def test_invalid_attempt_fields_fail_closed(self):
        cases = {
            "missing": {},
            "none": None,
            "list": [],
            "lane": _attempt(lane_id=""),
            "task": _attempt(task_id="bad task"),
            "number-zero": _attempt(attempt_number=0),
            "number-bool": _attempt(attempt_number=True),
            "number-str": _attempt(attempt_number="1"),
            "short-token": _attempt(token="short"),
            "upper-sha": _attempt(base_sha="AB" * 20),
            "short-sha": _attempt(base_sha="ab" * 19),
            "float-time": _attempt(deadline=200.0),
            "negative-time": _attempt(started_at=-1),
            "started-after-deadline": _attempt(started_at=201),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                parsed, error = lane.validate_attempt(raw)
                self.assertIsNone(parsed)
                self.assertIsInstance(error, str)
                self.assertTrue(error)

    def test_bad_attempt_does_not_raise(self):
        parsed, error = lane.validate_attempt(_Boom())
        self.assertIsNone(parsed)
        self.assertEqual(error, "malformed_attempt")


class LeaseContractTests(unittest.TestCase):
    def test_valid_lease_and_staleness_boundary(self):
        raw = _lease()
        snapshot = dict(raw)
        parsed, error = lane.validate_lease(raw)
        self.assertIsNone(error)
        self.assertEqual(raw, snapshot)
        self.assertEqual(parsed, lane.Lease(TOKEN, "vm", "holder-1", 180))
        self.assertFalse(lane.lease_is_stale(parsed, 179))
        self.assertFalse(lane.lease_is_stale(raw, 179))
        self.assertTrue(lane.lease_is_stale(parsed, 180))
        self.assertTrue(lane.lease_is_stale(raw, 181))

    def test_invalid_lease_fields_fail_closed(self):
        cases = {
            "missing": {"token": TOKEN},
            "none": None,
            "plane": _lease(plane="claude cloud"),
            "holder": _lease(holder=""),
            "token": _lease(token="short"),
            "bool-expiry": _lease(expires_at=True),
            "float-expiry": _lease(expires_at=180.5),
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                parsed, error = lane.validate_lease(raw)
                self.assertIsNone(parsed)
                self.assertIsInstance(error, str)
                self.assertTrue(error)

    def test_unreadable_lease_is_stale_and_does_not_raise(self):
        self.assertTrue(lane.lease_is_stale(_Boom(), 10))
        self.assertTrue(lane.lease_is_stale(_lease(), None))
        self.assertTrue(lane.lease_is_stale(_lease(), True))
        self.assertTrue(lane.lease_is_stale(None, 10))


class ReceiptContractTests(unittest.TestCase):
    def test_valid_write_and_review_receipts(self):
        write, write_error = lane.validate_receipt(_write(), deadline=200)
        review, review_error = lane.validate_receipt(_review(verdict="needs-attention"), deadline=150)
        failed, failed_error = lane.validate_receipt(_review(outcome="failed", verdict="reject"), deadline=200)
        self.assertIsNone(write_error)
        self.assertIsNone(review_error)
        self.assertIsNone(failed_error)
        self.assertEqual(write.kind, "write")
        self.assertEqual((write.base_sha, write.head_sha), (BASE, HEAD))
        self.assertEqual(review.kind, "review")
        self.assertEqual(review.verdict, "needs-attention")
        self.assertEqual(review.diff_sha256, DIFF)
        self.assertEqual(failed.outcome, "failed")
        self.assertIsNone(lane.validate_receipt(_write(), deadline=150)[1])

    def test_invalid_receipt_shapes_fail_closed(self):
        cases = {
            "none": (None, 200),
            "missing-deadline": (_write(), None),
            "overrun": (_write(finished_at=201), 200),
            "both-shapes": (_write(verdict="approve", diff_sha256=DIFF), 200),
            "neither-shape": ({"token": TOKEN, "outcome": "succeeded", "finished_at": 150}, 200),
            "bad-head": (_write(head_sha="cd" * 19), 200),
            "upper-head": (_write(head_sha="CD" * 20), 200),
            "bad-digest": (_review(diff_sha256="ef" * 31), 200),
            "upper-digest": (_review(diff_sha256="EF" * 32), 200),
            "bad-verdict": (_review(verdict="yes"), 200),
            "bad-outcome": (_write(outcome="approve"), 200),
            "short-token": (_write(token="short"), 200),
            "bool-finished": (_write(finished_at=True), 200),
        }
        for name, (raw, deadline) in cases.items():
            with self.subTest(name=name):
                parsed, error = lane.validate_receipt(raw, deadline=deadline)
                self.assertIsNone(parsed)
                self.assertIsInstance(error, str)
                self.assertTrue(error)

    def test_deadline_overrun_is_named(self):
        parsed, error = lane.validate_receipt(_write(finished_at=201), deadline=200)
        self.assertIsNone(parsed)
        self.assertEqual(error, "deadline_overrun")

    def test_bad_receipt_does_not_raise(self):
        parsed, error = lane.validate_receipt(_Boom(), deadline=200)
        self.assertIsNone(parsed)
        self.assertEqual(error, "malformed_receipt")

    def test_write_mapping_with_explicit_other_kind_is_rejected(self):
        raw = _write(kind="other")
        parsed, error = lane.validate_receipt(raw, deadline=200)
        self.assertIsNone(parsed)
        self.assertEqual(error, "invalid_receipt")
        self.assertEqual(lane.bind_receipt(_attempt(), raw)[1], "invalid_receipt")
        self.assertEqual(lane.reconcile([_attempt()], [], [raw], 160), ((TOKEN, "orphaned"),))
        mismatched, mismatch_error = lane.validate_receipt(_write(kind="review"), deadline=200)
        self.assertIsNone(mismatched)
        self.assertEqual(mismatch_error, "invalid_receipt")
        accepted, accept_error = lane.validate_receipt(_write(kind="write"), deadline=200)
        self.assertIsNone(accept_error)
        self.assertEqual(accepted.kind, "write")
        smuggled = _write(kind=UserString("write"))
        smuggled_receipt, smuggled_error = lane.validate_receipt(smuggled, deadline=200)
        self.assertIsNone(smuggled_receipt)
        self.assertEqual(smuggled_error, "invalid_receipt")
        self.assertEqual(lane.reconcile([_attempt()], [], [smuggled], 160), ((TOKEN, "orphaned"),))


class FenceTests(unittest.TestCase):
    def test_stale_attempt_token_is_rejected(self):
        parsed, error = lane.bind_receipt(_attempt(), _write(token=TOKEN_B))
        self.assertIsNone(parsed)
        self.assertEqual(error, "stale_attempt_token")

    def test_deadline_overrun_is_rejected_against_the_attempt(self):
        parsed, error = lane.bind_receipt(_attempt(), _write(finished_at=201))
        self.assertIsNone(parsed)
        self.assertEqual(error, "deadline_overrun")

    def test_write_base_must_match_the_attempt(self):
        parsed, error = lane.bind_receipt(_attempt(), _write(base_sha=OTHER))
        self.assertIsNone(parsed)
        self.assertEqual(error, "base_mismatch")

    def test_receipt_before_start_is_rejected(self):
        parsed, error = lane.bind_receipt(_attempt(), _write(finished_at=99))
        self.assertIsNone(parsed)
        self.assertEqual(error, "receipt_before_start")

    def test_matching_write_and_review_bind(self):
        write, write_error = lane.bind_receipt(_attempt(), _write())
        review, review_error = lane.bind_receipt(_attempt(), _review())
        self.assertIsNone(write_error)
        self.assertIsNone(review_error)
        self.assertEqual(write.token, TOKEN)
        self.assertEqual(review.kind, "review")


class ReconcileTests(unittest.TestCase):
    def test_each_class_done_running_stale_orphaned(self):
        done = _attempt(token="attempt-done-01", attempt_number=1)
        running = _attempt(token="attempt-run-0001", attempt_number=2, task_id="task-2")
        stale = _attempt(token="attempt-stale-01", attempt_number=3, task_id="task-3")
        orphan = _attempt(token="attempt-orphan-1", attempt_number=4, task_id="task-4")
        classes = lane.reconcile(
            [done, running, stale, orphan],
            [
                _lease(token="attempt-run-0001", expires_at=180),
                _lease(token="attempt-stale-01", expires_at=150),
            ],
            [_write(token="attempt-done-01")],
            160,
        )
        self.assertEqual(
            classes,
            (
                ("attempt-done-01", "done"),
                ("attempt-run-0001", "running"),
                ("attempt-stale-01", "stale"),
                ("attempt-orphan-1", "orphaned"),
            ),
        )

    def test_review_receipt_and_failed_outcome_are_done(self):
        classes = lane.reconcile(
            [_attempt(), _attempt(token=TOKEN_B, attempt_number=2, task_id="task-2")],
            [],
            [_review(), _review(token=TOKEN_B, outcome="failed", verdict="reject")],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "done"), (TOKEN_B, "done")))

    def test_stale_token_does_not_finish_the_current_attempt(self):
        previous = _attempt(token=TOKEN, attempt_number=1)
        current = _attempt(token=TOKEN_B, attempt_number=2)
        classes = lane.reconcile([previous, current], [], [_write(token=TOKEN)], 160)
        self.assertEqual(classes, ((TOKEN, "done"), (TOKEN_B, "orphaned")))

    def test_passed_deadline_without_receipt_is_stale_even_with_a_live_lease(self):
        classes = lane.reconcile(
            [_attempt()],
            [_lease(expires_at=300)],
            [],
            201,
        )
        self.assertEqual(classes, ((TOKEN, "stale"),))

    def test_receipt_after_deadline_does_not_count_as_done(self):
        classes = lane.reconcile(
            [_attempt()],
            [_lease(expires_at=150)],
            [_write(finished_at=201)],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "stale"),))

    def test_receipt_timestamped_after_now_is_not_done(self):
        classes = lane.reconcile(
            [_attempt()],
            [_lease(expires_at=180)],
            [_write(finished_at=170)],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "running"),))

    def test_duplicate_attempt_tokens_are_stale(self):
        classes = lane.reconcile(
            [_attempt(attempt_number=1), _attempt(attempt_number=2)],
            [_lease(expires_at=180)],
            [_write()],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "stale"), (TOKEN, "stale")))

    def test_malformed_rows_are_omitted_and_do_not_raise(self):
        classes = lane.reconcile(
            [_attempt(), {"token": "nope"}, None],
            [_lease(), {"plane": "vm"}, None],
            [_write(), {"outcome": "succeeded"}, None],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "done"),))
        self.assertEqual(lane.reconcile(_BoomSeq(), [], [], 160), ())
        self.assertEqual(lane.reconcile([_attempt()], [], [], "now"), ((TOKEN, "stale"),))

    def test_done_receipt_still_counts_after_the_deadline(self):
        classes = lane.reconcile([_attempt()], [], [_write(finished_at=200)], 500)
        self.assertEqual(classes, ((TOKEN, "done"),))


class LaneLiveTests(unittest.TestCase):
    def test_deadline_and_sigterm_are_required(self):
        live, reason = lane.lane_may_go_live(
            {"id": "vm-lane", "deadline_s": 5400, "cleanup_signal": "SIGTERM", "entry": "stub"}
        )
        self.assertEqual((live, reason), (True, "ok"))

    def test_missing_or_wrong_live_fields_fail_closed(self):
        cases = {
            "none": (None, "malformed_lane"),
            "list": ([], "malformed_lane"),
            "text": ("vm-lane", "malformed_lane"),
            "missing-deadline": ({"cleanup_signal": "SIGTERM"}, "missing_deadline_s"),
            "zero-deadline": ({"deadline_s": 0, "cleanup_signal": "SIGTERM"}, "invalid_deadline_s"),
            "bool-deadline": ({"deadline_s": True, "cleanup_signal": "SIGTERM"}, "invalid_deadline_s"),
            "str-deadline": ({"deadline_s": "5400", "cleanup_signal": "SIGTERM"}, "invalid_deadline_s"),
            "missing-signal": ({"deadline_s": 5400}, "missing_cleanup_signal"),
            "sigkill": ({"deadline_s": 5400, "cleanup_signal": "SIGKILL"}, "invalid_cleanup_signal"),
            "lower": ({"deadline_s": 5400, "cleanup_signal": "sigterm"}, "invalid_cleanup_signal"),
        }
        for name, (raw, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(lane.lane_may_go_live(raw), (False, expected))

    def test_bad_lane_doc_does_not_raise(self):
        self.assertEqual(lane.lane_may_go_live(_Boom()), (False, "malformed_lane"))

    def test_cleanup_signal_must_be_an_exact_str(self):
        doc = {"deadline_s": 5400, "cleanup_signal": UserString("SIGTERM")}
        self.assertEqual(lane.lane_may_go_live(doc), (False, "invalid_cleanup_signal"))


class InstanceValidationTests(unittest.TestCase):
    def test_receipt_instances_use_the_same_field_checks(self):
        attempt = lane.Attempt("vm-lane", "task-1", 1, TOKEN, BASE, 200, 100)
        good = lane.Receipt(TOKEN, "succeeded", 150, "write", BASE, HEAD)
        bound, error = lane.bind_receipt(attempt, good)
        self.assertIsNone(error)
        self.assertEqual(bound, good)
        review = lane.Receipt(TOKEN, "failed", 150, "review", None, None, "reject", DIFF)
        bound, error = lane.bind_receipt(attempt, review)
        self.assertIsNone(error)
        self.assertEqual(bound.kind, "review")
        stale = lane.Receipt(TOKEN_B, "succeeded", 150, "write", BASE, HEAD)
        self.assertEqual(lane.bind_receipt(attempt, stale)[1], "stale_attempt_token")
        cases = {
            "kind": lane.Receipt(TOKEN, "succeeded", 150, "other", BASE, HEAD),
            "outcome": lane.Receipt(TOKEN, "approve", 150, "write", BASE, HEAD),
            "head": lane.Receipt(TOKEN, "succeeded", 150, "write", BASE, "zz"),
            "fractional": lane.Receipt(TOKEN, "succeeded", 150.5, "write", BASE, HEAD),
            "upper-head": lane.Receipt(TOKEN, "succeeded", 150, "write", BASE, "CD" * 20),
            "mixed": lane.Receipt(TOKEN, "succeeded", 150, "write", BASE, HEAD, "approve", DIFF),
            "digest": lane.Receipt(TOKEN, "succeeded", 150, "review", None, None, "approve", "zz"),
        }
        for name, receipt in cases.items():
            with self.subTest(name=name):
                parsed, err = lane.bind_receipt(attempt, receipt)
                self.assertIsNone(parsed)
                self.assertEqual(err, "invalid_receipt")
                self.assertEqual(lane.reconcile([attempt], [], [receipt], 160), ((TOKEN, "orphaned"),))
        overrun = lane.Receipt(TOKEN, "succeeded", 201, "write", BASE, HEAD)
        self.assertEqual(lane.bind_receipt(attempt, overrun)[1], "deadline_overrun")
        self.assertEqual(lane.reconcile([attempt], [], [overrun], 160), ((TOKEN, "orphaned"),))
        later = lane.Attempt("vm-lane", "task-2", 2, TOKEN_B, BASE, 200, 100)
        classes = lane.reconcile(
            [attempt, later],
            [],
            [cases["kind"], _write(token=TOKEN_B)],
            160,
        )
        self.assertEqual(classes, ((TOKEN, "orphaned"), (TOKEN_B, "done")))

    def test_lease_instances_use_the_same_field_checks(self):
        attempt = lane.Attempt("vm-lane", "task-1", 1, TOKEN, BASE, 200, 100)
        empty = lane.Lease(TOKEN, "", "", 180)
        parsed, error = lane.validate_lease(empty)
        self.assertIsNone(parsed)
        self.assertEqual(error, "invalid_lease")
        self.assertTrue(lane.lease_is_stale(empty, 100))
        self.assertEqual(lane.reconcile([attempt], [empty], [], 160), ((TOKEN, "orphaned"),))
        good = lane.Lease(TOKEN, "vm", "holder-1", 180)
        self.assertEqual(lane.validate_lease(good)[1], None)
        self.assertFalse(lane.lease_is_stale(good, 179))
        self.assertTrue(lane.lease_is_stale(good, 180))
        self.assertEqual(lane.reconcile([attempt], [good], [], 160), ((TOKEN, "running"),))

    def test_attempt_instances_use_the_same_field_checks(self):
        bad = lane.Attempt("vm lane", "task-1", 1, TOKEN, BASE, 200, 100)
        parsed, error = lane.validate_attempt(bad)
        self.assertIsNone(parsed)
        self.assertEqual(error, "invalid_attempt")
        self.assertEqual(lane.bind_receipt(bad, _write())[1], "invalid_attempt")
        good = lane.Attempt("vm-lane", "task-2", 2, TOKEN_B, BASE, 200, 100)
        classes = lane.reconcile(
            [bad, good],
            [lane.Lease(TOKEN_B, "vm", "holder-1", 180)],
            [],
            160,
        )
        self.assertEqual(classes, ((TOKEN_B, "running"),))

    def test_unreadable_receipt_row_keeps_other_classifications(self):
        done = _attempt(token="attempt-done-01")
        running = _attempt(token="attempt-run-0001", attempt_number=2, task_id="task-2")
        later = _attempt(token="attempt-later-01", attempt_number=3, task_id="task-3")
        classes = lane.reconcile(
            [done, running, later],
            [_lease(token="attempt-run-0001", expires_at=180)],
            [
                _Boom(),
                _write(token="attempt-done-01"),
                _Boom(),
                _write(token="attempt-later-01"),
            ],
            160,
        )
        self.assertEqual(
            classes,
            (
                ("attempt-done-01", "done"),
                ("attempt-run-0001", "running"),
                ("attempt-later-01", "done"),
            ),
        )


class ModuleShapeTests(unittest.TestCase):
    def test_module_stays_within_the_line_budget_and_stdlib(self):
        path = os.path.realpath(lane.__file__)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertLessEqual(len(text.splitlines()), 150)
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("import ") or stripped.startswith("from "):
                self.assertFalse(stripped.startswith("import requests"))
                self.assertNotIn("numpy", stripped)
                self.assertNotIn("pydantic", stripped)
