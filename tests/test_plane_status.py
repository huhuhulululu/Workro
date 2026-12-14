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

        Path(state_dir, "lane-activation.json").write_text(json.dumps({"enabled": enabled}))

    def test_out_of_range_activation_timestamps_raise_value_error(self):
        import tempfile
        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for value in (10**400, -10**400):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as state_dir:
                self._write_state(state_dir, {"first": value})
                with self.assertRaises(ValueError) as ctx:
                    _activation_times(state_dir, lanes, 100)
                self.assertNotIsInstance(ctx.exception, OverflowError)
                self.assertEqual(str(ctx.exception), "invalid lane activation state")

    def test_invalid_activation_types_still_rejected(self):
        import tempfile
        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for value in (True, "10", -1, float("nan"), float("inf")):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as state_dir:
                self._write_state(state_dir, {"first": value})
                with self.assertRaisesRegex(ValueError, "^invalid lane activation state$"):
                    _activation_times(state_dir, lanes, 100)

    def test_valid_activation_state_preserved_and_limits_computed(self):
        import json
        import tempfile
        from pathlib import Path
        from workro.plane_status import _activation_times, lane_limits

        lanes = [{"id": "first", "status": "live"}, {"id": "second", "status": "live"}]
        with tempfile.TemporaryDirectory() as state_dir:
            self.assertEqual(_activation_times(state_dir, lanes, 500), {"first": 0, "second": 0})
            self._write_state(state_dir, {"first": 10})
            enabled = _activation_times(state_dir, lanes, 500)
            self.assertEqual(enabled, {"first": 10, "second": 500})
            stored = json.loads(Path(state_dir, "lane-activation.json").read_text())
            self.assertEqual(stored, {"enabled": {"first": 10, "second": 500}})
            self.assertEqual(lane_limits([], lanes, 86409, enabled=enabled), {"first": 1, "second": 1})
            self.assertEqual(lane_limits([], lanes, 86410, enabled=enabled), {"second": 1})

    def test_out_of_range_event_and_pause_timestamps_are_invalid(self):
        from workro.plane_status import lane_limits

        events = [{"lane": "first", "type": "submit", "status": "submitted", "timestamp": 10**400}]
        self.assertEqual(lane_limits(events, [{"id": "first"}], 100), {"first": 1})
        self.assertEqual(lane_limits([], [{"id": "first", "paused_until": 10**400}], 100), {"first": 0})


if __name__ == "__main__":
    unittest.main()
