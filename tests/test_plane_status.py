import contextlib
import os
import tempfile
import unittest


@contextlib.contextmanager
def _state_dir():
    """Yield a symlink-free temp dir; activation state reads refuse symlinked paths (O_NOFOLLOW)."""
    with tempfile.TemporaryDirectory() as path:
        yield os.path.realpath(path)


class LaneTrialTests(unittest.TestCase):
    def test_trial_cooldown_recovery_and_full_caps(self):
        from workro.plane_status import lane_limits

        events = [{"node": "writer", "lane": "first", "type": "submit", "status": "submitted", "timestamp": 10}]
        lanes = [{"id": "first"}, {"id": "new"}]
        self.assertEqual(lane_limits(events, lanes, 86409), {"first": 1, "new": 1})
        self.assertEqual(lane_limits(events, lanes, 86410), {"new": 1})
        events.append({"node": "writer", "type": "receipt", "status": "failed", "timestamp": 20})
        self.assertEqual(lane_limits(events, lanes, 21)["first"], 0)
        self.assertEqual(lane_limits(events, lanes, 86411)["first"], 1)
        self.assertNotIn("first", lane_limits(events, lanes, 172800))
        lanes[0]["paused_until"] = "1970-01-03T00:00:01Z"
        self.assertEqual(lane_limits(events, lanes, 172800)["first"], 0)
        self.assertEqual(lane_limits(events, lanes, 172801)["first"], 1)

    def test_local_pre_submit_refusals_do_not_start_trial_cooldown(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "first"}], {"first": 10}
        for reason in ("stale_fence_at_submit", "workro_inflight_cap", "lane_cooldown", "lane_paused",
                       "workro_inflight_cap: synthetic detail"):
            events = [{"node": "n", "lane": "first", "attempt": 1, "fence": 1, "type": "receipt",
                       "state": "before_submit_point", "status": "submit_not_started", "reason": reason, "timestamp": 20}]
            self.assertEqual(lane_limits(events, lanes, 21, enabled=enabled), {"first": 1}, reason)
        for reason in ("vm_acquire_failed", "vm_timeout", "failed", "denied"):
            events = [{"node": "n", "lane": "first", "attempt": 1, "fence": 1, "type": "receipt",
                       "state": "before_submit_point", "status": "submit_not_started", "reason": reason, "timestamp": 20}]
            self.assertEqual(lane_limits(events, lanes, 21, enabled=enabled), {"first": 0}, reason)
        failed = [{"node": "n", "lane": "first", "type": "receipt", "status": "failed", "reason": "stale_fence_at_submit", "timestamp": 20}]
        self.assertEqual(lane_limits(failed, lanes, 21, enabled=enabled), {"first": 0})
        unknown = [{"node": "n", "lane": "first", "type": "unknown_submitted", "status": "needs_you",
                    "reason": "workro_inflight_cap", "timestamp": 20}]
        self.assertEqual(lane_limits(unknown, lanes, 21, enabled=enabled), {"first": 0})

    def test_vm_free_clear_red_verify_failed_does_not_start_trial_cooldown(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "instabox-vm"}], {"instabox-vm": 10}
        verify_item = {"exit_code": 1, "duration_ms": 10, "output_tail": "FAILED"}
        clear_red = dict(type="receipt", state="failed", status="failed", node="verify-1", lane="instabox-vm",
                         placement="vm_free", node_type="vm_accept", reason="verify_failed", timestamp=20,
                         verification_results=[verify_item])
        self.assertEqual(lane_limits([clear_red], lanes, 21, enabled=enabled), {"instabox-vm": 1})
        with_reason = dict(clear_red, reason="verify_failed: runner detail")
        self.assertEqual(lane_limits([with_reason], lanes, 21, enabled=enabled), {"instabox-vm": 1})

    def test_other_vm_accept_failures_still_start_trial_cooldown(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "instabox-vm"}], {"instabox-vm": 10}
        verify_item = {"exit_code": 1, "duration_ms": 10, "output_tail": ""}
        base = dict(type="receipt", state="failed", status="failed", node="verify-1", lane="instabox-vm",
                    node_type="vm_accept", timestamp=20)
        cases = (
            dict(base, placement="vm_free", reason="vm_timeout", verification_results=[]),
            dict(base, placement="vm_free", reason="verify_failed", verification_results=[]),
            dict(base, placement="vm_free", reason="verify_failed",
                 verification_results=[dict(verify_item, exit_code=127)]),
            dict(base, placement="vm_free", reason="verify_failed",
                 verification_results=[dict(verify_item, exit_code=137)]),
            dict(base, placement="vm_pro", reason="verify_failed", verification_results=[verify_item]),
            dict(type="receipt", state="failed", status="failed", node="writer", lane="instabox-vm",
                 timestamp=20, reason="failed"),
            dict(base, placement="vm_free", reason="vm_run_failed", verification_results=[]),
        )
        for event in cases:
            with self.subTest(reason=event.get("reason"), placement=event.get("placement"),
                              node=event.get("node"), results=event.get("verification_results")):
                self.assertEqual(lane_limits([event], lanes, 21, enabled=enabled), {"instabox-vm": 0})


class ActivationStateTests(unittest.TestCase):
    def _write_state(self, state_dir, text):
        from pathlib import Path

        Path(state_dir, "lane-activation.json").write_text(text, encoding="utf-8")

    def test_out_of_range_activation_timestamps_raise_value_error(self):
        import json

        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for value in (10**400, -10**400):
            with self.subTest(value=value), _state_dir() as state_dir:
                self._write_state(state_dir, json.dumps({"enabled": {"first": value}}))
                with self.assertRaises(ValueError) as caught:
                    _activation_times(state_dir, lanes, 100)
                self.assertNotIsInstance(caught.exception, OverflowError)
                self.assertEqual(str(caught.exception), "invalid lane activation state")

    def test_invalid_activation_types_still_rejected(self):
        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for text in ('{"enabled": {"first": true}}', '{"enabled": {"first": "5"}}',
                     '{"enabled": {"first": -1}}', '{"enabled": {"first": NaN}}',
                     '{"enabled": {"first": Infinity}}', '{"enabled": []}'):
            with self.subTest(text=text), _state_dir() as state_dir:
                self._write_state(state_dir, text)
                with self.assertRaisesRegex(ValueError, "^invalid lane activation state$"):
                    _activation_times(state_dir, lanes, 100)

    def test_valid_activation_state_preserves_prior_times_and_limits(self):
        import json
        from pathlib import Path

        from workro.plane_status import _activation_times, lane_limits

        lanes = [{"id": "first", "status": "live"}, {"id": "second", "status": "live"},
                 {"id": "idle", "status": "disabled"}]
        with _state_dir() as state_dir:
            enabled = _activation_times(state_dir, lanes, 500)
            self.assertEqual(enabled, {"first": 0, "second": 0})
            self._write_state(state_dir, json.dumps({"enabled": {"first": 10, "second": 20.5}}))
            enabled = _activation_times(state_dir, lanes, 500)
            self.assertEqual(enabled, {"first": 10, "second": 20.5})
            self.assertEqual(json.loads(Path(state_dir, "lane-activation.json").read_text()),
                             {"enabled": {"first": 10, "second": 20.5}})
            lanes.append({"id": "third", "status": "live"})
            enabled = _activation_times(state_dir, lanes, 500)
            self.assertEqual(enabled, {"first": 10, "second": 20.5, "third": 500})
            self.assertEqual(lane_limits([], lanes, 600, enabled=enabled),
                             {"first": 1, "second": 1, "third": 1, "idle": 1})
            self.assertEqual(lane_limits([], lanes, 86421, enabled=enabled), {"third": 1, "idle": 1})

    def test_missing_activation_state_starts_at_zero(self):
        from workro.plane_status import _activation_times

        with _state_dir() as state_dir:
            self.assertEqual(_activation_times(state_dir, [{"id": "first", "status": "live"}], 100), {"first": 0})

    def test_out_of_range_event_and_pause_timestamps_are_ignored(self):
        from workro.plane_status import lane_limits

        events = [{"node": "writer", "lane": "first", "type": "submit", "status": "submitted", "timestamp": 10**400}]
        lanes = [{"id": "first", "paused_until": -10**400}]
        self.assertEqual(lane_limits(events, lanes, 100), {"first": 0})
