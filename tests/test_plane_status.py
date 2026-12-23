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


class VmFreeRedTestLaneTests(unittest.TestCase):
    def _vm_red_receipt(self, **fields):
        row = {"node": "verify-1", "lane": "vm-lane", "type": "receipt", "status": "failed",
               "node_type": "vm_accept", "placement": "vm_free", "reason": "verify_failed",
               "verification_results": [
                   {"exit_code": 0, "duration_ms": 1, "output_tail": ""},
                   {"exit_code": 7, "duration_ms": 2, "output_tail": "fail"},
               ], "timestamp": 20}
        row.update(fields)
        return row

    def test_vm_free_red_verify_failed_does_not_start_trial_cooldown(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "vm-lane"}], {"vm-lane": 10}
        submit = [{"node": "verify-1", "lane": "vm-lane", "type": "submit", "status": "submitted", "timestamp": 10}]
        events = submit + [self._vm_red_receipt()]
        self.assertEqual(lane_limits(events, lanes, 21, enabled=enabled), {"vm-lane": 1})
        cooled = submit + [self._vm_red_receipt(reason="vm_timeout", verification_results=[])]
        self.assertEqual(lane_limits(cooled, lanes, 25, enabled=enabled), {"vm-lane": 0})

    def test_vm_free_red_verify_negative_control_triggers_cooldown(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "vm-lane"}], {"vm-lane": 10}
        submit = [{"node": "verify-1", "lane": "vm-lane", "type": "submit", "status": "submitted", "timestamp": 10}]
        for fields, note in (
            ({"reason": "vm_timeout"}, "other reason"),
            ({"placement": "vm_pro"}, "vm_pro placement"),
            ({"node_type": "implement"}, "other node type"),
            ({"verification_results": []}, "empty results"),
            ({"verification_results": None}, "missing results"),
            ({"verification_results": [{"exit_code": "bad", "duration_ms": 1, "output_tail": ""}]}, "malformed"),
            ({"verification_results": [{"exit_code": 0, "duration_ms": 1, "output_tail": ""}]}, "all green"),
            ({"verification_results": [{"exit_code": 126, "duration_ms": 1, "output_tail": ""}]}, "126"),
            ({"verification_results": [{"exit_code": 127, "duration_ms": 1, "output_tail": ""}]}, "127"),
            ({"verification_results": [{"exit_code": 124, "duration_ms": 1, "output_tail": ""}]}, "124"),
            ({"verification_results": [{"exit_code": 128, "duration_ms": 1, "output_tail": ""}]}, "128"),
            ({"verification_results": [{"exit_code": -1, "duration_ms": 1, "output_tail": ""}]}, "negative"),
            ({"verification_results": [
                {"exit_code": 7, "duration_ms": 1, "output_tail": ""},
                {"exit_code": 124, "duration_ms": 1, "output_tail": ""},
            ]}, "mixed red and 124"),
            ({"verification_results": [
                {"exit_code": 7, "duration_ms": 1, "output_tail": ""},
                {"exit_code": 137, "duration_ms": 1, "output_tail": ""},
            ]}, "mixed red and 137"),
            ({"verification_results": [
                {"exit_code": -9, "duration_ms": 1, "output_tail": ""},
                {"exit_code": 7, "duration_ms": 2, "output_tail": ""},
            ]}, "mixed negative and red"),
        ):
            with self.subTest(note=note):
                events = submit + [self._vm_red_receipt(**fields)]
                self.assertEqual(lane_limits(events, lanes, 21, enabled=enabled)["vm-lane"], 0, note)

    def test_vm_free_red_then_lane_failure_still_cools_down(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "vm-lane"}], {"vm-lane": 10}
        events = [
            {"node": "verify-1", "lane": "vm-lane", "type": "submit", "status": "submitted", "timestamp": 10},
            self._vm_red_receipt(timestamp=20),
            {"node": "writer", "lane": "vm-lane", "type": "receipt", "status": "failed", "timestamp": 30},
        ]
        self.assertEqual(lane_limits(events, lanes, 31, enabled=enabled), {"vm-lane": 0})

    def test_unknown_submitted_still_counts_as_today(self):
        from workro.plane_status import lane_limits

        lanes, enabled = [{"id": "vm-lane"}], {"vm-lane": 10}
        events = [{"node": "verify-1", "lane": "vm-lane", "type": "unknown_submitted", "status": "needs_you",
                   "node_type": "vm_accept", "placement": "vm_free", "reason": "vm_release_unconfirmed", "timestamp": 20}]
        self.assertEqual(lane_limits(events, lanes, 21, enabled=enabled), {"vm-lane": 0})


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
