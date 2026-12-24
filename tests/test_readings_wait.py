"""Regression tests for local reading command wait limits."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import Mock

from workro import gateway_snapshot
from workro import keyallow
from workro import readings


class ReadingWaitTests(unittest.TestCase):
    def test_default_wait_limits_are_pinned(self):
        self.assertEqual(keyallow.DEFAULT_GATEWAY_TIMEOUT_S, 60.0)
        self.assertEqual(gateway_snapshot.DEFAULT_TIMEOUT_S, 90.0)
        self.assertEqual(readings.DEFAULT_ORCA_TIMEOUT_S, 30)
        self.assertEqual(readings.DEFAULT_PS_TIMEOUT_S, 15)

    def test_gateway_command_receives_extended_limit(self):
        runner = Mock(return_value=(0, "  Group   group   smart   prefix/provider/model\n"))
        catalog = keyallow.fetch_gateway_catalog(
            "/tmp/tool", runner=runner, env={},
        )

        self.assertIsNotNone(catalog)
        runner.assert_called_once_with(["/tmp/tool", "groups"], 60.0, {})

    def test_gateway_timeout_produces_no_allowed_entry(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired("tool", 60.0))
        rows = keyallow.collect_key_allow(
            [{"lane": "provider", "account": "account"}],
            lanes_cfg={"lanes": [{"status": "live", "agent": "provider",
                                   "account_lane": "provider", "key": "token"}]},
            rated_models={"provider": ["model"]},
            runner=runner,
            _gateway_config=({"gateway_cmd": "/tmp/tool", "gateway_prefix": "prefix"},
                             {"provider": "provider"}),
        )

        self.assertTrue(rows)
        self.assertEqual({row["allowed"] for row in rows}, {None})


if __name__ == "__main__":
    unittest.main()
