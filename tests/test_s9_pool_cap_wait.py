"""Tests for bin/workro-run waiting and rerouting on pool_cap_reached before_submit_point backpressure."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

from tests.test_workro_run import REPO_KEY, _WorkroRunDriverBase
from workro import accept, ledger


def _pool_cap_backpressure_body(node_id: str, *, reason: str = "pool_cap_reached", status: str = "backpressure") -> dict:
    return {
        "dispatched": False,
        "dispatch_outcome": "dispatch_failed",
        "status": status,
        "submitted": False,
        "retryable": True,
        "slot_kept": False,
        "reason": reason,
        "receipt": {
            "kind": "before_submit_point",
            "lane": "local_audit",
            "lane_id": "local_audit",
            "task_id": node_id,
            "node_id": node_id,
            "attempt_id": 1,
            "submit_point": "orca_worker_start",
            "reached_submit_point": False,
            "submitted": False,
            "reason": reason,
        },
        "saturation": {
            "ok": False,
            "saturated": True,
            "reason": reason,
            "state": "exhausted" if reason == "pool_cap_reached" else "unknown",
        },
    }


_VIRTUAL_CLOCK_WRAPPER = """
import json, runpy, sys, threading, time as _real_time
from pathlib import Path

driver_path = sys.argv.pop(1)
sleep_log = Path(sys.argv.pop(1))
ns = runpy.run_path(driver_path)
lock = threading.Lock()
now = [0.0]

class _VirtualClock:
    def monotonic(self):
        with lock:
            return now[0]

    def sleep(self, dt):
        step = max(0.0, float(dt))
        with lock:
            now[0] += step
            with sleep_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(round(step, 6)) + "\\n")

    def __getattr__(self, name):
        return getattr(_real_time, name)

ns["main"].__globals__["time"] = _VirtualClock()
ns["main"]()
"""


class PoolCapWaitDriverTests(_WorkroRunDriverBase, unittest.TestCase):
    def _run_driver_virtual_clock(self, extra_args: list[str], *, process_timeout: float = 60) -> tuple[subprocess.CompletedProcess[str], list[float]]:
        sleep_log = self.tmp / "driver-sleeps.jsonl"
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        cmd = [
            sys.executable, "-I", "-B", "-c", _VIRTUAL_CLOCK_WRAPPER,
            str(self.driver), str(sleep_log),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -I -B -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: synthetic note update",
            "--state-dir", str(self.state_dir),
            "--run-id", "t1",
            "--poll-interval", "0.01",
            "--timeout", "30",
            *extra_args,
        ]
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=process_timeout)
        sleeps = [json.loads(line) for line in sleep_log.read_text(encoding="utf-8").splitlines() if line.strip()] if sleep_log.exists() else []
        return proc, sleeps

    def test_a1_high_risk_two_seat_review_waits_and_resubmits_on_pool_cap_reached(self) -> None:
        primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
        self._write_stubs(
            workro_overrides={
                "fail_at": {
                    "cmd": "dispatch",
                    "node": secondary,
                    "rc": 1,
                    "fail_times": 1,
                    "body": _pool_cap_backpressure_body(secondary),
                }
            }
        )
        proc = self._run_driver(["--risk", "high", "--no-rework", "--timeout", "10"], process_timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self._read_log(self.workro_log)
        self.assertEqual([c for c in calls if c[:2] == ["route", secondary]], [["route", secondary], ["route", secondary]])
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", secondary]]), 2)
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", primary]]), 1)
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, writer])
        self.assertEqual(calls[-1][:2], ["open-pr", writer])

        events = ledger.Ledger(str(self.state_dir)).read_events()
        review_receipts = {
            ev["node"]: ev
            for ev in events
            if ev.get("type") == "receipt" and ev.get("node") in (primary, secondary) and ev.get("status") == "completed"
        }
        self.assertEqual(set(review_receipts), {primary, secondary})
        for node in (primary, secondary):
            verdict_path = self.state_dir / review_receipts[node]["report_path"]
            verdict_doc = json.loads(verdict_path.read_text(encoding="utf-8"))
            self.assertEqual(verdict_doc["verdict"], "approve")

    def test_a2_pool_stays_full_past_capacity_deadline_fails_naming_pool_cap_reached(self) -> None:
        secondary = "t1-rev-blind_secondary"
        self._write_stubs(
            workro_overrides={
                "fail_at": {
                    "cmd": "dispatch",
                    "node": secondary,
                    "rc": 1,
                    "body": _pool_cap_backpressure_body(secondary),
                }
            }
        )
        proc, sleeps = self._run_driver_virtual_clock(["--risk", "high", "--no-rework", "--timeout", "0.6"])
        self.assertEqual(proc.returncode, 1, proc.stderr)
        failure_lines = [ln for ln in proc.stderr.splitlines() if ln.startswith("workro-run:")]
        self.assertTrue(any("pool_cap_reached" in ln for ln in failure_lines), proc.stderr)

        self.assertEqual(sleeps, [0.25, 0.25, 0.1])
        calls = self._read_log(self.workro_log)
        self.assertEqual(len([c for c in calls if c[:2] == ["route", secondary]]), 3, calls)
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", secondary]]), 3, calls)
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls), calls)

    def test_a3_implement_dispatch_waits_and_resubmits_on_pool_cap_reached(self) -> None:
        writer = "t1-impl"
        self._write_stubs(
            workro_overrides={
                "fail_at": {
                    "cmd": "dispatch",
                    "node": writer,
                    "rc": 1,
                    "fail_times": 1,
                    "body": _pool_cap_backpressure_body(writer),
                }
            }
        )
        proc = self._run_driver(["--risk", "small", "--timeout", "10"], process_timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self._read_log(self.workro_log)
        self.assertEqual([c for c in calls if c[:2] == ["route", writer]], [["route", writer], ["route", writer]])
        self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", writer]]), 2)
        self.assertEqual(calls[-1][:2], ["open-pr", writer])

    def test_a4_other_before_submit_point_reasons_fail_at_once(self) -> None:
        cases = (
            ("launch-fail", "before_submit_point", "worker_start_exec_failed"),
            ("backpressure-other", "backpressure", "reservation_lock_failed"),
        )
        for run_id, status, reason in cases:
            with self.subTest(status=status, reason=reason):
                self.workro_log.unlink(missing_ok=True)
                self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
                secondary = f"{run_id}-rev-blind_secondary"
                self._write_stubs(
                    workro_overrides={
                        "fail_at": {
                            "cmd": "dispatch",
                            "node": secondary,
                            "rc": 1,
                            "fail_times": 1,
                            "body": _pool_cap_backpressure_body(secondary, reason=reason, status=status),
                        }
                    }
                )
                proc = self._run_driver(
                    ["--run-id", run_id, "--risk", "high", "--no-rework", "--timeout", "10"],
                    process_timeout=60,
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                failure_lines = [ln for ln in proc.stderr.splitlines() if ln.startswith("workro-run:")]
                self.assertTrue(any(reason in ln for ln in failure_lines), proc.stderr)
                calls = self._read_log(self.workro_log)
                self.assertEqual(len([c for c in calls if c[:2] == ["dispatch", secondary]]), 1, calls)
                self.assertEqual(len([c for c in calls if c[:2] == ["route", secondary]]), 1, calls)

    def test_pool_cap_backpressure_predicate_rejects_non_matching_or_post_submit_docs(self) -> None:
        base = _pool_cap_backpressure_body("n1")
        self.assertTrue(accept.is_pool_cap_backpressure(base))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "submitted": True}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "submitted": None}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "dispatched": True}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "dispatch_id": "ctx_1"}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "status": "before_submit_point"}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "reason": "worker_start_exec_failed"}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "receipt": None}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "receipt": {**base["receipt"], "reached_submit_point": True}}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "receipt": {**base["receipt"], "submitted": True}}))
        self.assertFalse(accept.is_pool_cap_backpressure({**base, "receipt": {**base["receipt"], "reason": "other"}}))


if __name__ == "__main__":
    unittest.main()
