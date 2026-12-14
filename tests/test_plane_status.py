import unittest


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


class LaneActivationStateTests(unittest.TestCase):
    def _write_state(self, state_dir, enabled):
        import json
        from pathlib import Path

        Path(state_dir, "lane-activation.json").write_text(json.dumps({"enabled": enabled}), encoding="utf-8")

    def test_out_of_range_activation_timestamps_raise_value_error(self):
        from tests import config_test_dir
        from workro.plane_status import _activation_times

        for value in (10**400, -10**400):
            with self.subTest(value=value), config_test_dir() as state_dir:
                self._write_state(state_dir, {"first": value})
                with self.assertRaises(ValueError) as caught:
                    _activation_times(state_dir, [{"id": "first", "status": "live"}], 100)
                self.assertNotIsInstance(caught.exception, OverflowError)
                self.assertEqual(str(caught.exception), "invalid lane activation state")

    def test_invalid_activation_types_still_rejected(self):
        from tests import config_test_dir
        from workro.plane_status import _activation_times

        for value in (True, "10", -1, float("nan"), float("inf")):
            with self.subTest(value=value), config_test_dir() as state_dir:
                self._write_state(state_dir, {"first": value})
                with self.assertRaisesRegex(ValueError, "^invalid lane activation state$"):
                    _activation_times(state_dir, [{"id": "first", "status": "live"}], 100)

    def test_valid_activation_state_preserves_prior_timestamps(self):
        from tests import config_test_dir
        from workro.plane_status import _activation_times, lane_limits

        lanes = [{"id": "first", "status": "live"}, {"id": "second", "status": "live"}]
        with config_test_dir() as state_dir:
            self.assertEqual(_activation_times(state_dir, lanes, 500), {"first": 0, "second": 0})
            self._write_state(state_dir, {"first": 50, "second": 10.5})
            enabled = _activation_times(state_dir, lanes + [{"id": "third", "status": "live"}], 500)
            self.assertEqual(enabled, {"first": 50, "second": 10.5, "third": 500})
            self.assertEqual(lane_limits([], lanes, 600, enabled=enabled), {"first": 1, "second": 1})
            self.assertEqual(lane_limits([], lanes, 86460, enabled=enabled), {})

    def test_out_of_range_event_timestamps_are_ignored(self):
        from workro.plane_status import lane_limits

        events = [{"node": "w", "lane": "first", "type": "submit", "status": "submitted", "timestamp": 10**400}]
        self.assertEqual(lane_limits(events, [{"id": "first"}], 100), {"first": 1})
