from dataclasses import asdict, replace

import pytest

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


@pytest.mark.parametrize("as_record", [True, False], ids=["dataclass", "mapping"])
def test_valid_records_and_boundaries(as_record):
    pack = (lambda record: record) if as_record else asdict
    assert validate_attempt(pack(ATTEMPT)) is None
    assert validate_lease(pack(LEASE)) is None
    assert lease_is_stale(pack(LEASE), 114.99) is False
    assert lease_is_stale(pack(LEASE), 115) is True
    assert validate_receipt(pack(replace(WRITE, finished_at=120)), pack(ATTEMPT)) is None
    assert validate_receipt(pack(REVIEW), pack(ATTEMPT)) is None


@pytest.mark.parametrize("changes", [
    {"lane_id": " "}, {"task_id": 1}, {"attempt": True}, {"attempt": 0},
    {"attempt_token": []}, {"base_sha": "g" * 40}, {"started_at": "100"},
    {"deadline": float("inf")}, {"deadline": 100},
])
def test_invalid_attempt_fields_have_the_same_errors(changes):
    record = replace(ATTEMPT, **changes)
    error = validate_attempt(record)
    assert isinstance(error, str)
    assert validate_attempt(asdict(record)) == error
    assert validate_receipt(WRITE, record) == validate_receipt(WRITE, asdict(record)) == "invalid current attempt"


@pytest.mark.parametrize("changes", [
    {"attempt_token": None}, {"plane": 4}, {"holder": ""},
    {"expires_at": float("nan")}, {"expires_at": True},
])
def test_invalid_lease_fields_have_the_same_errors(changes):
    record = replace(LEASE, **changes)
    error = validate_lease(record)
    assert isinstance(error, str)
    assert validate_lease(asdict(record)) == error
    assert lease_is_stale(record, 110) == lease_is_stale(asdict(record), 110) == error
    assert reconcile([ATTEMPT], [record, asdict(record)], [], 110) == {ATTEMPT.attempt_token: "orphaned"}


@pytest.mark.parametrize("record, changes", [
    (WRITE, {"finished_at": 120.01}), (WRITE, {"finished_at": 99}),
    (WRITE, {"finished_at": float("nan")}), (WRITE, {"attempt_token": "old-try"}),
    (WRITE, {"base_sha": "b" * 40}), (WRITE, {"head_sha": "b" * 39}),
    (WRITE, {"head_sha": "g" * 40}), (WRITE, {"verdict": "approve"}),
    (REVIEW, {"verdict": " "}), (REVIEW, {"base_sha": ATTEMPT.base_sha}),
    (REVIEW, {"diff_sha256": "c" * 63}), (REVIEW, {"diff_sha256": "g" * 64}),
])
def test_invalid_receipt_fields_have_the_same_errors(record, changes):
    record = replace(record, **changes)
    error = validate_receipt(record, ATTEMPT)
    assert isinstance(error, str)
    assert validate_receipt(asdict(record), ATTEMPT) == error


@pytest.mark.parametrize("changes", [
    {"kind": "unknown"}, {"kind": StringSubclass("write")}, {"kind": ["write"]},
    {"outcome": "unknown"}, {"outcome": "running"},
    {"outcome": StringSubclass("succeeded")}, {"outcome": ["succeeded"]},
])
def test_unknown_or_non_exact_kind_and_outcome_cannot_set_status(changes):
    record = replace(WRITE, **changes)
    for receipt in (record, asdict(record)):
        assert isinstance(validate_receipt(receipt, ATTEMPT), str)
        assert reconcile([ATTEMPT], [], [receipt], 110) == {ATTEMPT.attempt_token: "orphaned"}
        assert reconcile([ATTEMPT], [LEASE], [receipt], 110) == {ATTEMPT.attempt_token: "running"}


@pytest.mark.parametrize("bad", [None, {}, [], "fixture", object()])
def test_malformed_records_return_errors(bad):
    assert isinstance(validate_attempt(bad), str)
    assert isinstance(validate_lease(bad), str)
    assert isinstance(validate_receipt(bad, ATTEMPT), str)
    assert isinstance(lane_may_go_live(bad)[1], str)


def test_missing_required_mapping_fields_and_invalid_times():
    for record, field, validate in (
        (ATTEMPT, "attempt_token", validate_attempt), (LEASE, "holder", validate_lease),
        (WRITE, "kind", lambda value: validate_receipt(value, ATTEMPT)),
        (REVIEW, "outcome", lambda value: validate_receipt(value, ATTEMPT)),
    ):
        values = asdict(record)
        del values[field]
        assert isinstance(validate(values), str)
    assert isinstance(lease_is_stale(LEASE, False), str)
    assert isinstance(reconcile([ATTEMPT], [], [], "110"), str)
    assert isinstance(reconcile([ATTEMPT], [], None, 110), str)


def test_retry_requires_a_new_token_and_rejects_old_receipt(monkeypatch):
    issued = iter(["mock-first-attempt", "mock-retry-attempt"])

    class StubUuid:
        def __init__(self):
            self.hex = next(issued)

    monkeypatch.setattr("workro.lane_contract.uuid4", StubUuid)
    first = Attempt("lane-a", "task-a", 1, ATTEMPT.base_sha, 120, 100)
    retry = Attempt("lane-a", "task-a", 2, ATTEMPT.base_sha, 140, 110)
    assert first.attempt_token != retry.attempt_token
    old_receipt = replace(WRITE, attempt_token=first.attempt_token)
    assert validate_receipt(old_receipt, first) is None
    assert "attempt_token" in validate_receipt(old_receipt, retry)
    assert reconcile([retry], [replace(LEASE, attempt_token=first.attempt_token)], [old_receipt], 112) == {
        retry.attempt_token: "orphaned",
    }
    assert isinstance(reconcile([first, replace(retry, attempt_token=first.attempt_token)], [], [], 112), str)


def test_reconcile_all_statuses_with_mixed_inputs():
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
    assert reconcile([ATTEMPT, asdict(running), expired_lease, expired_attempt, orphan], leases,
                     [asdict(WRITE), replace(WRITE, attempt_token=expired_attempt.attempt_token, finished_at=121)],
                     120) == {
        ATTEMPT.attempt_token: "done",
        running.attempt_token: "running",
        expired_lease.attempt_token: "stale",
        expired_attempt.attempt_token: "stale",
        orphan.attempt_token: "orphaned",
    }


@pytest.mark.parametrize("unreadable", [UnreadableMapping(**asdict(WRITE)), UnreadableReceipt(**asdict(WRITE))])
def test_unreadable_receipt_does_not_discard_other_results(unreadable):
    other = replace(ATTEMPT, task_id="task-b", attempt_token="try-b")
    assert isinstance(validate_receipt(unreadable, ATTEMPT), str)
    assert reconcile([ATTEMPT, other], [], [unreadable, replace(REVIEW, attempt_token=other.attempt_token)], 110) == {
        ATTEMPT.attempt_token: "orphaned",
        other.attempt_token: "done",
    }


@pytest.mark.parametrize("lane_doc", [
    {}, {"cleanup_signal": "SIGTERM"}, {"deadline_s": 30},
    UnreadableMapping(deadline_s=30, cleanup_signal="SIGTERM"),
    *[{"deadline_s": value, "cleanup_signal": "SIGTERM"} for value in (0, -1, "30", True, float("inf"), float("nan"))],
    *[{"deadline_s": 30, "cleanup_signal": value} for value in (
        "SIGKILL", "sigterm", StringSubclass("SIGTERM"), 15, b"SIGTERM", SignalLookalike(),
    )],
])
def test_lane_go_live_rejects_missing_or_invalid_declarations(lane_doc):
    allowed, reason = lane_may_go_live(lane_doc)
    assert allowed is False
    assert reason


def test_lane_go_live_accepts_valid_declarations():
    allowed, reason = lane_may_go_live({"deadline_s": 30, "cleanup_signal": "SIGTERM"})
    assert allowed is True
    assert isinstance(reason, str)
