"""Tests for local load sampling and delta arithmetic."""

import unittest
from unittest.mock import patch

from workro import load_telemetry


class LocalLoadTests(unittest.TestCase):
    @patch.object(load_telemetry.os, "getloadavg", return_value=(1.0, 2.0, 3.0), create=True)
    @patch.object(load_telemetry, "_default_run_cmd")
    def test_sample_local_load(self, run_cmd, getloadavg):
        writer_pid = load_telemetry.os.getpid() + 1
        run_cmd.side_effect = [
            (0, f"{writer_pid} S codex\n{writer_pid + 1} S claude\n{writer_pid + 2} Z codex\n"),
            (0, f"{writer_pid} codex exec\n{writer_pid + 1} claude\n{writer_pid + 2} codex exec\n"),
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

    @patch.object(load_telemetry, "os", spec=[])
    @patch.object(load_telemetry, "_collect_external_procs", return_value=2)
    def test_missing_getloadavg_keeps_process_count(self, collect_procs, os_without_getloadavg):
        self.assertEqual(load_telemetry.sample_local_load(), {
            "loadavg": None, "writer_processes": 2,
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

    def test_malformed_loadavg_lengths_keep_process_delta(self):
        valid = [1.0, 2.0, 3.0]
        for malformed in ([], [1.0, 2.0], [1.0, 2.0, 3.0, 4.0]):
            for before_load, after_load in ((valid, malformed), (malformed, valid), (malformed, malformed)):
                with self.subTest(before=before_load, after=after_load):
                    before = {"loadavg": before_load, "writer_processes": 2}
                    after = {"loadavg": after_load, "writer_processes": 3}
                    self.assertEqual(load_telemetry.local_load_delta(before, after), {
                        "loadavg": None, "writer_processes": 1,
                    })
