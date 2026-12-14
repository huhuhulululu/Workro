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
    def _write_state(self, directory, text):
        from pathlib import Path

        Path(directory, "lane-activation.json").write_text(text, encoding="utf-8")

    def test_out_of_range_integer_timestamps_raise_invalid_state(self):
        import tempfile
        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for raw in ("1" + "0" * 400, "-1" + "0" * 400):
            with self.subTest(raw=raw[:3]), tempfile.TemporaryDirectory() as tmp:
                self._write_state(tmp, '{"enabled": {"first": %s}}' % raw)
                with self.assertRaises(ValueError) as ctx:
                    _activation_times(tmp, lanes, 100)
                self.assertNotIsInstance(ctx.exception, OverflowError)
                self.assertEqual(str(ctx.exception), "invalid lane activation state")

    def test_invalid_types_and_values_still_rejected(self):
        import tempfile
        from workro.plane_status import _activation_times

        lanes = [{"id": "first", "status": "live"}]
        for raw in ("true", '"10"', "-1", "NaN", "Infinity", "1e400"):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                self._write_state(tmp, '{"enabled": {"first": %s}}' % raw)
                with self.assertRaisesRegex(ValueError, "^invalid lane activation state$"):
                    _activation_times(tmp, lanes, 100)

    def test_valid_state_preserves_prior_timestamps_and_limits(self):
        import json
        import tempfile
        from pathlib import Path
        from workro.plane_status import _activation_times, lane_limits

        lanes = [{"id": "first", "status": "live"}, {"id": "second", "status": "live"}]
        with tempfile.TemporaryDirectory() as tmp:
            self._write_state(tmp, '{"enabled": {"first": 50, "second": 60.5}}')
            enabled = _activation_times(tmp, lanes, 1000)
            self.assertEqual(enabled, {"first": 50, "second": 60.5})
            self.assertEqual(lane_limits([], lanes, 1000, enabled=enabled), {"first": 1, "second": 1})
            self.assertEqual(lane_limits([], lanes, 50 + 86400, enabled=enabled), {"second": 1})
            stored = json.loads(Path(tmp, "lane-activation.json").read_text(encoding="utf-8"))
            self.assertEqual(stored, {"enabled": {"first": 50, "second": 60.5}})

    def test_missing_state_file_starts_lanes_at_zero(self):
        import tempfile
        from workro.plane_status import _activation_times

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_activation_times(tmp, [{"id": "first", "status": "live"}], 1000), {"first": 0})

    def test_out_of_range_event_and_pause_timestamps_do_not_overflow(self):
        from workro.plane_status import lane_limits

        huge = 10 ** 400
        events = [{"lane": "first", "type": "submit", "status": "submitted", "timestamp": huge}]
        self.assertEqual(lane_limits(events, [{"id": "first"}], 100), {"first": 1})
        self.assertEqual(lane_limits([], [{"id": "first", "paused_until": -huge}], 100), {"first": 0})
