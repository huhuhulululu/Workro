"""Tests for local load sampling and delta arithmetic."""

import unittest
from unittest.mock import patch

from workro import load_telemetry


class LocalLoadTests(unittest.TestCase):
    @patch.object(load_telemetry.os, "getloadavg", return_value=(1.0, 2.0, 3.0), create=True)
    @patch.object(load_telemetry, "_default_run_cmd")
    def test_sample_local_load(self, run_cmd, getloadavg):
        run_cmd.side_effect = [
            (0, "101 S codex\n102 S claude\n103 Z codex\n"),
            (0, "101 codex exec\n102 claude\n103 codex exec\n"),
        ]
        self.assertEqual(load_telemetry.sample_local_load(), {
            "loadavg": [1.0, 2.0, 3.0], "writer_processes": 1,
        })
        getloadavg.assert_called_once_with()
        self.assertEqual(run_cmd.call_count, 2)

    @patch.object(load_telemetry.os, "getloadavg", side_effect=OSError, create=True)
    @patch.object(load_telemetry, "_default_run_cmd", side_effect=FileNotFoundError)
    def test_unavailable_metrics(self, run_cmd, getloadavg):
        self.assertEqual(load_telemetry.sample_local_load(), {
            "loadavg": None, "writer_processes": None,
        })

    def test_delta_math(self):
        before = {"loadavg": [1.0, 3.0, 2.0], "writer_processes": 2}
        after = {"loadavg": [2.5, 1.0, 2.0], "writer_processes": 0}
        self.assertEqual(load_telemetry.local_load_delta(before, after), {
            "loadavg": [1.5, -2.0, 0.0], "writer_processes": -2,
        })

    def test_missing_metrics_have_independent_deltas(self):
        before = {"loadavg": [1.0, 2.0, 3.0], "writer_processes": 0}
        self.assertEqual(load_telemetry.local_load_delta(before, {
            "loadavg": None, "writer_processes": 0,
        }), {"loadavg": None, "writer_processes": 0})
        self.assertEqual(load_telemetry.local_load_delta(before, {
            "loadavg": [1.0, 2.0, 3.0], "writer_processes": None,
        }), {"loadavg": [0.0, 0.0, 0.0], "writer_processes": None})
