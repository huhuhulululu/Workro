"""Exercise the round-three rewrite and capacity wait through bin/workro-run."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import unittest

from tests.test_s9_review_leg_deadline import _VIRTUAL_CLOCK_WRAPPER
from tests.test_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import ledger


def use_virtual_clock(driver):
    """Run the fixture driver with the shared virtual clock and return its sleep log."""
    original = driver.with_suffix(".py")
    driver.rename(original)
    sleep_log = driver.with_name("sleeps.jsonl")
    _write_exec(driver, f"#!{sys.executable}\nimport sys\nsys.argv[1:1] = {[str(original), str(sleep_log)]!r}\n"
                + _VIRTUAL_CLOCK_WRAPPER)
    return sleep_log


class ReworkWriterFallbackTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    WRITER = "lane:fixture-writer"
    REWRITE = "lane:fixture-rewrite"

    def _configure_rework(self, final_verdict="approve", blocks=2):
        wrapper = self.tmp / "fixture-dispatch.sh"
        tips, _ = self._setup_multi_lane_stack(branches={"initial": "workro/r-impl"}, dispatch_script=wrapper)
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        for rating in routing["ratings"]:
            if rating["id"] == "impl-codex":
                rating["priority"] = 2
        routing_path.write_text(json.dumps(routing))

        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        writer_lanes = {"codex": self.REWRITE, "agy": self.WRITER}
        for lane in lanes["lanes"]:
            if lane["status"] == "live" and lane["agent"] in writer_lanes:
                lane["id"] = writer_lanes[lane["agent"]].split(":", 1)[1]
        lanes_path.write_text(json.dumps(lanes))

        self.first_tip = tips["initial"]
        second = self._push_child(self.first_tip, "workro/r-impl-attempt-2")
        third = self._push_child(second, "workro/r-impl-attempt-3")
        _write_exec(wrapper, "#!/bin/sh\ncase \"$*\" in\n" +
                    f"*attempt-2*) export FAKE_WAIT_COMMIT={second} ;;\n"
                    f"*attempt-3*) export FAKE_WAIT_COMMIT={third} ;;\n"
                    f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        block = json.dumps({"findings": [{"location": "note.txt:1", "invariant": "keep whitespace",
                                          "reproducer": "compare indent"}]})
        orca = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(orca, decisions=[block] * blocks + [final_verdict])))

    def _run_rework(self, placement=None, *args):
        pin = () if placement is None else ("--implement-placement", placement)
        return self._run_real_driver("r", {"FAKE_WAIT_COMMIT": self.first_tip}, (*pin, *args))

    def _writer_events(self, kind):
        return [event for event in ledger.Ledger(str(self.state_dir)).read_events()
                if event["node"] == "r-impl" and event["type"] == kind]

    def _reroutes(self):
        return [row for row in self._writer_events("route") if row.get("reason") == "implement_placement_changed"]

    def test_w1_round_three_uses_codex_rewrite(self):
        self._configure_rework()
        proc = self._run_rework()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([(row["attempt"], row["agent"], row["family"]) for row in self._writer_events("route")],
                         [(1, "agy", "google"), (2, "codex", "openai"), (3, "agy", "google")])
        self.assertFalse(self._reroutes())

    def test_w3_pin_conflict_names_the_pin(self):
        self._configure_rework()
        proc = self._run_rework(self.WRITER)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn(f"--implement-placement {self.WRITER!r} conflicts with the stronger rewrite", proc.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1])

    def test_w5_changed_pin_reroutes_the_same_round(self):
        self._configure_rework(blocks=1)
        stopped = self._run_rework(self.WRITER)
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        for flags in ((), ("--retry-failed",)):
            same = self._run_rework(self.WRITER, *flags)
            self.assertEqual(same.returncode, 20, same.stderr)
            start = "workro-run: engine source=unenforced"
            self.assertEqual(stopped.stderr.splitlines().count(start), 1)
            self.assertEqual(stopped.stderr.partition("\n"), (start, "\n", same.stderr))
        self.assertFalse(self._reroutes())
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1])

        resumed = self._run_rework(self.REWRITE)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1, 2])
        self.assertEqual(self._writer_events("route")[-1]["agent"], "codex")
        self.assertEqual(self._reroutes(), [{"type": "route", "node": "r-impl",
                                           "reason": "implement_placement_changed", "review_round": 2,
                                           "previous_placement": self.WRITER, "new_placement": self.REWRITE}])

    def test_w5_changed_pin_keeps_the_round_three_stop_latched(self):
        self._configure_rework(final_verdict="reject: final finding")
        stopped = self._run_rework()
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        self.assertIn("three reviewed revisions exhausted", stopped.stderr)
        resumed = self._run_rework(self.REWRITE, "--retry-failed")
        self.assertEqual(resumed.returncode, 20, resumed.stderr)
        start = "workro-run: engine source=unenforced"
        self.assertEqual(stopped.stderr.splitlines().count(start), 1)
        self.assertEqual(stopped.stderr.partition("\n"), (start, "\n", resumed.stderr))
        self.assertEqual([row["attempt"] for row in self._writer_events("submit")], [1, 2, 3])
        self.assertFalse(self._reroutes())

    def test_unclassified_load_exclusion_fails_without_waiting(self):
        self._setup_real_stack(branch="workro/r-impl")
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"][0].update(id="fixture-unclassified", placement="fixture-unclassified")
        lanes_path.write_text(json.dumps(lanes))
        sleep_log = self.tmp / "capacity-sleeps.jsonl"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", _VIRTUAL_CLOCK_WRAPPER, str(self.driver), str(sleep_log),
             "--task-file", str(self.task_file), "--repo", REPO_KEY, "--allowed-file", "note.txt",
             "--verify", "true", "--data-level", "normal", "--title", "Synthetic update",
             "--state-dir", str(self.state_dir), "--run-id", "r", "--timeout", "1"],
            env=self._e2e_env(), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("remote_host_load", proc.stderr)
        self.assertFalse(sleep_log.exists(), sleep_log.read_text() if sleep_log.exists() else "")
        self.assertFalse(self._writer_events("submit"))
