from dataclasses import asdict, replace

import unittest
from unittest.mock import patch

from workro.lane_contract import (
    Attempt,
    Lease,
    Receipt,
    lane_may_go_live,
    lease_is_stale,
    reconcile,
    validate_attempt,
    validate_lease,
    validate_receipt,
)


ATTEMPT = Attempt("lane-a", "task-a", 1, "a" * 40, 120, 100, "try-a")
LEASE = Lease(ATTEMPT.attempt_token, "fixture-plane", "fixture-holder", 115)
WRITE = Receipt(ATTEMPT.attempt_token, "write", "succeeded", 110, ATTEMPT.base_sha, "b" * 40)
REVIEW = Receipt(ATTEMPT.attempt_token, "review", "failed", 110, verdict="reject", diff_sha256="c" * 64)


class StringSubclass(str):
    pass


class SignalLookalike:
    def __eq__(self, other):
        raise AssertionError("signal must be type-checked before comparison")


class UnreadableMapping(dict):
    def __getitem__(self, key):
        raise RuntimeError("fixture read failure")


class UnreadableReceipt(Receipt):
    def __getattribute__(self, name):
        if name == "kind":
            raise RuntimeError("fixture read failure")
        return super().__getattribute__(name)


class LaneContractTests(unittest.TestCase):
    def test_valid_records_and_boundaries(self):
        for pack in (lambda record: record, asdict):
            with self.subTest(pack=pack):
                self.assertIsNone(validate_attempt(pack(ATTEMPT)))
                self.assertIsNone(validate_lease(pack(LEASE)))
                self.assertIs(lease_is_stale(pack(LEASE), 114.99), False)
                self.assertIs(lease_is_stale(pack(LEASE), 115), True)
                self.assertIsNone(validate_receipt(pack(replace(WRITE, finished_at=120)), pack(ATTEMPT)))
                self.assertIsNone(validate_receipt(pack(REVIEW), pack(ATTEMPT)))

    def test_invalid_attempt_fields_have_the_same_errors(self):
        for changes in (
            {"lane_id": " "}, {"lane_id": " lane-a"}, {"lane_id": "lane-a "},
            {"lane_id": "lane-a\n"}, {"lane_id": "lane\na"}, {"task_id": "task\x00a"},
            {"task_id": 1}, {"attempt": True}, {"attempt": 0}, {"attempt_token": []},
            {"base_sha": "g" * 40}, {"started_at": "100"}, {"deadline": float("inf")},
            {"deadline": 100},
        ):
            with self.subTest(changes=changes):
                record = replace(ATTEMPT, **changes)
                error = validate_attempt(record)
                self.assertIsInstance(error, str)
                self.assertEqual(validate_attempt(asdict(record)), error)
                for attempt in (record, asdict(record)):
                    self.assertEqual(validate_receipt(WRITE, attempt), "invalid current attempt")

    def test_invalid_lease_fields_have_the_same_errors(self):
        for changes in (
            {"attempt_token": None}, {"plane": 4}, {"holder": ""},
            {"expires_at": float("nan")}, {"expires_at": True},
        ):
            with self.subTest(changes=changes):
                record = replace(LEASE, **changes)
                error = validate_lease(record)
                self.assertIsInstance(error, str)
                self.assertEqual(validate_lease(asdict(record)), error)
                for lease in (record, asdict(record)):
                    self.assertEqual(lease_is_stale(lease, 110), error)
                    self.assertEqual(reconcile([ATTEMPT], [lease], [], 110), {ATTEMPT.attempt_token: "orphaned"})

    def test_invalid_receipt_fields_have_the_same_errors(self):
        for receipt, changes in (
            (WRITE, {"finished_at": 120.01}), (WRITE, {"finished_at": 99}),
            (WRITE, {"finished_at": float("nan")}), (WRITE, {"attempt_token": "old-try"}),
            (WRITE, {"base_sha": "b" * 40}), (WRITE, {"head_sha": "b" * 39}),
            (WRITE, {"head_sha": "g" * 40}), (WRITE, {"verdict": "approve"}),
            (REVIEW, {"verdict": " "}), (REVIEW, {"base_sha": ATTEMPT.base_sha}),
            (REVIEW, {"diff_sha256": "c" * 63}), (REVIEW, {"diff_sha256": "g" * 64}),
        ):
            with self.subTest(changes=changes):
                record = replace(receipt, **changes)
                error = validate_receipt(record, ATTEMPT)
                self.assertIsInstance(error, str)
                self.assertEqual(validate_receipt(asdict(record), ATTEMPT), error)

    def test_invalid_kind_and_outcome_cannot_set_status(self):
        for changes in (
            {"kind": "unknown"}, {"kind": StringSubclass("write")}, {"kind": ["write"]},
            {"outcome": "unknown"}, {"outcome": "running"},
            {"outcome": StringSubclass("succeeded")}, {"outcome": ["succeeded"]},
        ):
            with self.subTest(changes=changes):
                record = replace(WRITE, **changes)
                error = validate_receipt(record, ATTEMPT)
                self.assertIsInstance(error, str)
                for receipt in (record, asdict(record)):
                    self.assertEqual(validate_receipt(receipt, ATTEMPT), error)
                    self.assertEqual(reconcile([ATTEMPT], [], [receipt], 110), {ATTEMPT.attempt_token: "orphaned"})
                    self.assertEqual(reconcile([ATTEMPT], [LEASE], [receipt], 110), {ATTEMPT.attempt_token: "running"})

    def test_malformed_records_return_errors(self):
        for bad in (None, {}, [], "fixture", object()):
            with self.subTest(value=bad):
                self.assertIsInstance(validate_attempt(bad), str)
                self.assertIsInstance(validate_lease(bad), str)
                self.assertIsInstance(validate_receipt(bad, ATTEMPT), str)
                self.assertIsInstance(lane_may_go_live(bad)[1], str)

    def test_missing_required_mapping_fields(self):
        for record, field, validate in (
            (ATTEMPT, "attempt_token", validate_attempt), (LEASE, "holder", validate_lease),
            (WRITE, "kind", lambda value: validate_receipt(value, ATTEMPT)),
            (REVIEW, "outcome", lambda value: validate_receipt(value, ATTEMPT)),
        ):
            with self.subTest(field=field):
                values = asdict(record)
                del values[field]
                self.assertIsInstance(validate(values), str)

    def test_invalid_now_and_collections(self):
        self.assertIsInstance(lease_is_stale(LEASE, False), str)
        self.assertIsInstance(reconcile([ATTEMPT], [], [], "110"), str)
        for invalid in (None, {}, "", b"", bytearray(), b"x", bytearray(b"x")):
            for position in range(3):
                with self.subTest(invalid=invalid, position=position):
                    collections = [[ATTEMPT], [LEASE], [WRITE]]
                    collections[position] = invalid
                    self.assertIsInstance(reconcile(*collections, now=110), str)

    def test_retry_requires_a_new_token_and_rejects_old_receipt(self):
        issued = iter(["mock-first-attempt", "mock-retry-attempt"])

        class StubUuid:
            def __init__(self):
                self.hex = next(issued)

        with patch("workro.lane_contract.uuid4", StubUuid):
            first = Attempt("lane-a", "task-a", 1, ATTEMPT.base_sha, 120, 100)
            retry = Attempt("lane-a", "task-a", 2, ATTEMPT.base_sha, 140, 110)
        self.assertNotEqual(first.attempt_token, retry.attempt_token)
        old_receipt = replace(WRITE, attempt_token=first.attempt_token)
        self.assertIsNone(validate_receipt(old_receipt, first))
        self.assertIn("attempt_token", validate_receipt(old_receipt, retry))
        old_lease = replace(LEASE, attempt_token=first.attempt_token)
        self.assertEqual(reconcile([retry], [old_lease], [old_receipt], 112), {retry.attempt_token: "orphaned"})
        self.assertIsInstance(reconcile([first, replace(retry, attempt_token=first.attempt_token)], [], [], 112), str)

    def test_reconcile_all_statuses_with_mixed_inputs(self):
        running = replace(ATTEMPT, task_id="task-running", attempt_token="try-running", deadline=130)
        expired_lease = replace(ATTEMPT, task_id="task-expired-lease", attempt_token="try-expired-lease", deadline=130)
        expired_attempt = replace(ATTEMPT, task_id="task-expired-attempt", attempt_token="try-expired-attempt")
        orphan = replace(ATTEMPT, task_id="task-orphan", attempt_token="try-orphan", deadline=130)
        leases = [
            replace(LEASE, attempt_token=running.attempt_token),
            asdict(replace(LEASE, attempt_token=running.attempt_token, expires_at=125)),
            replace(LEASE, attempt_token=expired_lease.attempt_token, expires_at=120),
            replace(LEASE, attempt_token=expired_attempt.attempt_token, expires_at=125),
        ]
        receipts = [asdict(WRITE), replace(WRITE, attempt_token=expired_attempt.attempt_token, finished_at=121)]
        self.assertEqual(
            reconcile([ATTEMPT, asdict(running), expired_lease, expired_attempt, orphan], leases, receipts, 120),
            {
                ATTEMPT.attempt_token: "done",
                running.attempt_token: "running",
                expired_lease.attempt_token: "stale",
                expired_attempt.attempt_token: "stale",
                orphan.attempt_token: "orphaned",
            },
        )

    def test_reconcile_only_uses_receipts_finished_as_of_now(self):
        for receipt in (WRITE, asdict(WRITE)):
            for now, status in ((50, "orphaned"), (105, "running"), (110, "done")):
                with self.subTest(as_mapping=isinstance(receipt, dict), now=now):
                    self.assertEqual(reconcile([ATTEMPT], [LEASE], [receipt], now), {ATTEMPT.attempt_token: status})
            self.assertEqual(reconcile([ATTEMPT], [], [receipt], 105), {ATTEMPT.attempt_token: "orphaned"})

    def test_unreadable_receipt_does_not_discard_other_results(self):
        other = replace(ATTEMPT, task_id="task-b", attempt_token="try-b")
        for unreadable in (UnreadableMapping(**asdict(WRITE)), UnreadableReceipt(**asdict(WRITE))):
            with self.subTest(record_type=type(unreadable)):
                self.assertIsInstance(validate_receipt(unreadable, ATTEMPT), str)
                self.assertEqual(
                    reconcile([ATTEMPT, other], [], [unreadable, replace(REVIEW, attempt_token=other.attempt_token)], 110),
                    {ATTEMPT.attempt_token: "orphaned", other.attempt_token: "done"},
                )

    def test_lane_go_live_rejects_missing_or_invalid_declarations(self):
        for lane_doc in (
            {}, {"cleanup_signal": "SIGTERM"}, {"deadline_s": 30},
            UnreadableMapping(deadline_s=30, cleanup_signal="SIGTERM"),
            *({"deadline_s": value, "cleanup_signal": "SIGTERM"} for value in (0, -1, "30", True, float("inf"), float("nan"))),
            *({"deadline_s": 30, "cleanup_signal": value} for value in (
                "SIGKILL", "sigterm", StringSubclass("SIGTERM"), 15, b"SIGTERM", SignalLookalike(),
            )),
        ):
            with self.subTest(lane_doc=lane_doc):
                allowed, reason = lane_may_go_live(lane_doc)
                self.assertIs(allowed, False)
                self.assertTrue(reason)

    def test_lane_go_live_accepts_valid_declarations(self):
        allowed, reason = lane_may_go_live({"deadline_s": 30, "cleanup_signal": "SIGTERM"})
        self.assertIs(allowed, True)
        self.assertIsInstance(reason, str)
