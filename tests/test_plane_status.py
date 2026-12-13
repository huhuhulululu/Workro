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
    def _routing(self, state_dir, enabled):
        import json
        from pathlib import Path
        from workro.plane_status import routing_config

        Path(state_dir, "lane-activation.json").write_text(json.dumps({"enabled": enabled}))
        config = {"limits": {}, "lanes": {"lanes": [{"id": "first", "status": "live"}]}}
        return routing_config(config, [], 100, state_dir)

    def test_out_of_range_activation_timestamp_is_invalid_state(self):
        import tempfile

        for value in (10**400, 10**20, -1):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as state_dir:
                with self.assertRaisesRegex(ValueError, "invalid lane activation state"):
                    self._routing(state_dir, {"first": value})

    def test_in_range_activation_timestamp_is_retained(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as state_dir:
            self._routing(state_dir, {"first": 50})
            saved = json.loads(Path(state_dir, "lane-activation.json").read_text())
            self.assertEqual(saved, {"enabled": {"first": 50}})
