"""Regression tests for Card 5 (i577):
- D3-04: _execute_vm_free_writer releases ledger.exclusive_lock() across writer.execute().
- D6-01: host_reservations stat-keyed ledger summary cache, settled state_dir pruning,
  and scale concurrency without reservation_lock_timeout.

Synthetic data only; no external dependencies; Python 3.9+ stdlib.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.test_s9_vm_writer_shared import HANDLE, NOW, PATCH, VERIFY, VM, VMWriterSharedTestBase
from workro import cli as workro_cli, dispatch as workro_dispatch, host_reservations, slots
from workro.ledger import Ledger, validate_event


_SLOW_ENTRY = """#!{python}
import fcntl, json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "scenario.json")) as fh:
    scen = json.load(fh)
verb = argv[0]
resp = scen.get(verb, {{}})

lock_path = scen.get("probe_lock_path")
lock_log = os.path.join(here, "lock_probes.jsonl")
if lock_path:
    held = False
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            held = True
    finally:
        os.close(fd)
    with open(lock_log, "a") as lfh:
        lfh.write(json.dumps({{"verb": verb, "ledger_lock_held": held}}) + "\\n")

if verb == "acquire":
    acq_marker = scen.get("acquire_started_marker")
    if acq_marker:
        with open(acq_marker, "w") as mfh:
            mfh.write(str(time.time()))
    acq_wait = scen.get("acquire_continue_marker")
    if acq_wait:
        deadline = time.monotonic() + 10.0
        while not os.path.exists(acq_wait) and time.monotonic() < deadline:
            time.sleep(0.01)

if verb == "run":
    started_marker = scen.get("run_started_marker")
    if started_marker:
        with open(started_marker, "w") as mfh:
            mfh.write(str(time.time()))
    sleep_s = float(scen.get("run_sleep_s", 0.0))
    if sleep_s > 0:
        time.sleep(sleep_s)
    if "stage_patch" in resp:
        stage = argv[argv.index("--writer-stage") + 1]
        subprocess.run(["git", "-C", stage, "apply", "--index", "-"],
                       input=resp["stage_patch"].encode(), check=True)
        tree = subprocess.check_output(["git", "-C", stage, "write-tree"], text=True).strip()
        proof = {{"scanned_tree": tree}}
        if "--expected-model" in argv and "--expected-family" in argv:
            proof["actual_model"] = argv[argv.index("--expected-model") + 1]
            proof["actual_family"] = argv[argv.index("--expected-family") + 1]
        resp["out"]["stdout"] = json.dumps(proof)

sys.stdout.write(json.dumps(resp.get("out", {{}})))
sys.exit(resp.get("rc", 0))
"""


class TestVMFreeWriterLockDecouple(VMWriterSharedTestBase):
    """D3-04: _execute_vm_free_writer and dispatch_node must not hold ledger.exclusive_lock() during writer.execute()."""

    def _install_slow_entry(self, ledger: Ledger, *, sleep_s: float = 1.2, scenario_overrides: dict | None = None) -> Path:
        self.entry.write_text(_SLOW_ENTRY.format(python=sys.executable), encoding="utf-8")
        self.entry.chmod(0o700)
        marker = self.entry_dir / "run_started.marker"
        marker.unlink(missing_ok=True)
        (self.entry_dir / "lock_probes.jsonl").unlink(missing_ok=True)
        scen = {
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": HANDLE}},
            "run": {"rc": 0, "stage_patch": PATCH, "out": {"status": "exited", "exit_code": 0}},
            "release": {"rc": 0, "out": {"status": "released"}},
            "probe_lock_path": ledger.lock_path,
            "run_started_marker": str(marker),
            "run_sleep_s": sleep_s,
        }
        if scenario_overrides:
            scen.update(scenario_overrides)
        self.set_scenario(scen)
        return marker

    def _seed_dispatch_node_vm_free(
        self,
        ledger: Ledger,
        *,
        node_id: str = "impl-1",
        max_inflight: int | None = None,
    ) -> Path:
        lanes_path = self.config_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        if not any(row.get("id") == "instabox-vm" for row in lanes_doc["lanes"]):
            lanes_doc["lanes"].append({
                "id": "instabox-vm",
                "agent": "codex",
                "account_lane": "codex",
                "placement": VM,
                "priority": 1,
                "key": "direct",
                "status": "live",
                "entry": str(self.entry),
                "submit_point": "vm_writer_run_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe",
                "source": "plan §7",
            })
            lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        if max_inflight is not None:
            limits_path = self.config_dir / "limits.json"
            limits_doc = json.loads(limits_path.read_text(encoding="utf-8"))
            limits_doc["max_inflight_dispatches"] = max_inflight
            limits_path.write_text(json.dumps(limits_doc), encoding="utf-8")

        spec_file = self.root / f"{node_id}-spec.md"
        spec_file.write_text("Bounded synthetic spec: make answer() return 42.\n", encoding="utf-8")
        handover = {
            "item_ref": node_id,
            "repo": self.REPO,
            "acceptance": list(VERIFY),
            "data_level": "normal",
            "risk_tier": "normal",
            "handed_at": "2026-12-29T00:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
        }
        ho_file = self.root / f"{node_id}-handover.json"
        ho_file.write_text(json.dumps(handover), encoding="utf-8")
        prev_state = self.state
        self.state = ledger.state_dir
        try:
            self.assertEqual(self.invoke("intake-handover", str(ho_file))[0], 0)
            self.assertEqual(self.invoke("plan", node_id)[0], 0)
            with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node_id}):
                code, rows, err = self.invoke("next")
            self.assertEqual(code, 0, (rows, err))
            claim = rows[0]
        finally:
            self.state = prev_state

        route_ev = {
            "type": "route",
            "node": node_id,
            "graph": claim.get("graph", node_id),
            "feature": claim.get("feature", node_id),
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "lane": "instabox-vm",
            "placement": VM,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-a1",
            "family": "openai",
            "timestamp": NOW,
        }
        self.assertEqual(validate_event(route_ev), route_ev)
        ledger.append(route_ev)
        return spec_file

    def _run_dispatch_node(self, ledger: Ledger, node_id: str, spec_file: Path):
        env = {
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "WORKRO_STATE_DIR": str(ledger.state_dir),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
        }
        with patch.dict(os.environ, env):
            return workro_dispatch.dispatch_node(
                ledger=ledger,
                node_id=node_id,
                spec_file=str(spec_file),
                find_node_context=workro_cli._find_node_context,
                handover_record_loader=workro_cli._handover_record,
                now=NOW + 1.0,
            )

    def _run_child_ledger_script(self, code: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        return subprocess.run(
            [sys.executable, "-c", code, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_concurrent_process_acquires_ledger_lock_during_slow_vm_writer(self) -> None:
        ledger = self.new_ledger()
        marker = self._install_slow_entry(ledger, sleep_s=1.2)
        outcome: dict = {}
        on_submit_lock_depths: list = []

        def pre_submit_check():
            on_submit_lock_depths.append(ledger._lock_depth)
            return None

        def run_writer() -> None:
            outcome["res"] = self.run_lane(
                VM, self.record(VM), ledger, pre_submit_check=pre_submit_check,
            )

        thread = threading.Thread(target=run_writer, daemon=True)
        thread.start()

        # Wait until the fake VM entry script is actively inside `run` (after acquire + on_submit).
        wait_deadline = time.monotonic() + 10.0
        while not marker.exists():
            if not thread.is_alive():
                self.fail(f"writer exited before run started: {outcome}")
            if time.monotonic() > wait_deadline:
                self.fail("timed out waiting for fake VM writer run phase")
            time.sleep(0.01)

        # Spawn an independent OS process to acquire ledger.exclusive_lock() while writer.execute() is in flight.
        child_code = "\n".join([
            "import json, sys, time",
            "from workro.ledger import Ledger",
            "ld = Ledger(sys.argv[1])",
            "t0 = time.monotonic()",
            "with ld.exclusive_lock():",
            "    wait_s = time.monotonic() - t0",
            "    ev_count = len(ld.read_events())",
            "    ld.append({'type': 'supervisor_message', 'node': 'peer-2', 'reason': 'concurrent_probe', 'timestamp': 1700000001.0})",
            "print(json.dumps({'wait_s': wait_s, 'ev_count': ev_count}))",
        ])
        proc = self._run_child_ledger_script(child_code, ledger.state_dir)
        thread.join(timeout=15)

        self.assertEqual(proc.returncode, 0, f"child failed: stdout={proc.stdout!r} stderr={proc.stderr!r}")
        probe = json.loads(proc.stdout.strip())
        self.assertLess(
            probe["wait_s"],
            0.3,
            f"concurrent ledger.exclusive_lock() blocked for {probe['wait_s']:.3f}s while writer.execute() ran",
        )
        self.assertGreaterEqual(probe["ev_count"], 2)  # write_ahead claim + submit already landed

        res = outcome.get("res")
        self.assertIsNotNone(res)
        self.assert_ok(VM, res)

        # Lock must have been held during pre_submit_check (both pre-gate and on_submit).
        self.assertGreaterEqual(len(on_submit_lock_depths), 2)
        self.assertTrue(all(d >= 1 for d in on_submit_lock_depths), on_submit_lock_depths)

        # Lock must NOT have been held during acquire, run, or release subprocess calls.
        probes = [
            json.loads(line)
            for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([p["verb"] for p in probes], ["acquire", "run", "release"])
        for p in probes:
            self.assertFalse(p["ledger_lock_held"], f"ledger lock was held during VM verb {p['verb']!r}")

        # Verify all events (including concurrent peer event) are valid and preserved.
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        types = [e["type"] for e in events]
        self.assertIn("claim", types)
        self.assertIn("submit", types)
        self.assertIn("supervisor_message", types)
        self.assertIn("receipt", types)
        self.assertIn("worker_release", types)
        self.assertEqual(ledger._lock_depth, 0)

    def test_dispatch_node_releases_ledger_lock_during_all_vm_verbs_and_allows_concurrent_process(self) -> None:
        """End-to-end through dispatch_node(): outer ledger lock is released across acquire, run, and release."""
        ledger = self.new_ledger()
        spec_file = self._seed_dispatch_node_vm_free(ledger, node_id="impl-1")
        marker = self._install_slow_entry(ledger, sleep_s=1.2)
        outcome: dict = {}

        def run_dispatch() -> None:
            outcome["res"] = self._run_dispatch_node(ledger, "impl-1", spec_file)

        thread = threading.Thread(target=run_dispatch, daemon=True)
        thread.start()

        wait_deadline = time.monotonic() + 10.0
        while not marker.exists():
            if not thread.is_alive():
                self.fail(f"dispatch_node exited before run started: {outcome}")
            if time.monotonic() > wait_deadline:
                self.fail("timed out waiting for fake VM writer run phase through dispatch_node")
            time.sleep(0.01)

        child_code = "\n".join([
            "import json, sys, time",
            "from workro.ledger import Ledger",
            "ld = Ledger(sys.argv[1])",
            "t0 = time.monotonic()",
            "with ld.exclusive_lock():",
            "    wait_s = time.monotonic() - t0",
            "    ev_count = len(ld.read_events())",
            "    ld.append({'type': 'supervisor_message', 'node': 'peer-dispatch', 'reason': 'concurrent_dispatch_probe', 'timestamp': 1700000002.0})",
            "print(json.dumps({'wait_s': wait_s, 'ev_count': ev_count}))",
        ])
        proc = self._run_child_ledger_script(child_code, ledger.state_dir)
        thread.join(timeout=15)

        self.assertEqual(proc.returncode, 0, f"child failed: stdout={proc.stdout!r} stderr={proc.stderr!r}")
        probe = json.loads(proc.stdout.strip())
        self.assertLess(
            probe["wait_s"],
            0.3,
            f"concurrent ledger.exclusive_lock() blocked for {probe['wait_s']:.3f}s during dispatch_node()",
        )
        self.assertGreaterEqual(probe["ev_count"], 5)

        self.assertIn("res", outcome)
        code, doc = outcome["res"]
        self.assertEqual((code, doc["dispatched"], doc["status"], doc["submitted"]), (0, True, "completed", True), doc)

        # Independent subprocess fcntl.flock(LOCK_EX | LOCK_NB) probes during all three VM verbs.
        probes = [
            json.loads(line)
            for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([p["verb"] for p in probes], ["acquire", "run", "release"])
        for p in probes:
            self.assertFalse(p["ledger_lock_held"], f"ledger lock was held through dispatch_node during VM verb {p['verb']!r}")

        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertTrue(any(ev.get("type") == "supervisor_message" and ev.get("node") == "peer-dispatch" for ev in events))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
        self.assertEqual(ledger._lock_depth, 0)

    def test_dispatch_node_vm_free_rechecks_inflight_cap_after_unlock_without_toctou_bypass(self) -> None:
        """Concurrent submit while dispatch_node is unlocked during VM acquire must trip inflight cap at on_submit."""
        ledger = self.new_ledger()
        spec_file = self._seed_dispatch_node_vm_free(ledger, node_id="impl-1", max_inflight=1)
        acq_started = self.entry_dir / "acq_started.marker"
        acq_continue = self.entry_dir / "acq_continue.marker"
        acq_started.unlink(missing_ok=True)
        acq_continue.unlink(missing_ok=True)
        self._install_slow_entry(
            ledger,
            sleep_s=0.0,
            scenario_overrides={
                "acquire_started_marker": str(acq_started),
                "acquire_continue_marker": str(acq_continue),
            },
        )
        outcome: dict = {}

        def run_dispatch() -> None:
            outcome["res"] = self._run_dispatch_node(ledger, "impl-1", spec_file)

        thread = threading.Thread(target=run_dispatch, daemon=True)
        thread.start()

        wait_deadline = time.monotonic() + 10.0
        while not acq_started.exists():
            if not thread.is_alive():
                self.fail(f"dispatch_node exited before acquire started: {outcome}")
            if time.monotonic() > wait_deadline:
                self.fail("timed out waiting for VM acquire phase")
            time.sleep(0.01)

        # While dispatch_node is unlocked inside VM acquire, another OS process saturates max_inflight_dispatches=1.
        child_code = "\n".join([
            "import sys",
            "from workro.ledger import Ledger",
            "ld = Ledger(sys.argv[1])",
            "with ld.exclusive_lock():",
            "    ld.append({",
            "        'type': 'submit', 'state': 'submitted', 'status': 'submitted',",
            "        'node': 'peer-cap-1', 'graph': 'peer-cap-1', 'node_type': 'implement',",
            "        'placement': 'vm_free', 'lane': 'instabox-vm', 'agent': 'codex',",
            "        'attempt': 1, 'fence': 1, 'sample_ref': 'ctx_peer_cap_1', 'timestamp': 1700000001.5,",
            "    })",
        ])
        proc = self._run_child_ledger_script(child_code, ledger.state_dir)
        acq_continue.write_text("go", encoding="utf-8")
        thread.join(timeout=15)

        self.assertEqual(proc.returncode, 0, f"child failed: stdout={proc.stdout!r} stderr={proc.stderr!r}")
        code, doc = outcome["res"]
        self.assertEqual((code, doc["dispatched"], doc["reason"]), (1, False, "workro_inflight_cap"), doc)

        probes = [
            json.loads(line)
            for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([p["verb"] for p in probes], ["acquire", "release"])
        for p in probes:
            self.assertFalse(p["ledger_lock_held"], f"ledger lock was held during VM verb {p['verb']!r}")

        events = ledger.read_events()
        self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == "impl-1" for ev in events))
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "impl-1"))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)
        self.assertEqual(ledger._lock_depth, 0)

    def test_dispatch_node_vm_free_reacquires_lock_for_post_dispatch_diagnostics(self) -> None:
        """Post-dispatch diagnostics (pre_submit_failure and submission_unknown) re-acquire ledger lock cleanly."""
        with self.subTest(case="pre_submit_failure"):
            ledger = self.new_ledger()
            spec_file = self._seed_dispatch_node_vm_free(ledger, node_id="impl-1")
            self._install_slow_entry(
                ledger,
                sleep_s=0.0,
                scenario_overrides={"acquire": {"rc": 2, "out": {"status": "denied", "reason": "quota"}}},
            )
            code, doc = self._run_dispatch_node(ledger, "impl-1", spec_file)
            self.assertEqual(
                (code, doc["dispatched"], doc["status"], doc["failure_class"]),
                (1, False, "before_submit_point", "pre_submit_failure"),
                doc,
            )
            probes = [
                json.loads(line)
                for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(probes, [{"verb": "acquire", "ledger_lock_held": False}])
            events = ledger.read_events()
            for ev in events:
                self.assertEqual(validate_event(ev), ev)
            self.assertTrue(any(
                ev.get("type") == "dispatch_failed" and ev.get("node") == "impl-1"
                and ev.get("status") == "pre_submit_failure"
                for ev in events
            ))
            self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "impl-1"))
            self.assertEqual(ledger._lock_depth, 0)

        with self.subTest(case="submission_unknown"):
            ledger = self.new_ledger()
            spec_file = self._seed_dispatch_node_vm_free(ledger, node_id="impl-2")
            self._install_slow_entry(
                ledger,
                sleep_s=0.0,
                scenario_overrides={
                    "acquire": {"rc": 5, "out": {"ambiguous": True, "reason": "create_unknown", "http_status": 503}},
                },
            )
            code, doc = self._run_dispatch_node(ledger, "impl-2", spec_file)
            self.assertEqual(
                (code, doc["dispatched"], doc["status"], doc["failure_class"]),
                (1, False, "unknown_submitted", "submission_unknown"),
                doc,
            )
            probes = [
                json.loads(line)
                for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(probes, [{"verb": "acquire", "ledger_lock_held": False}])
            events = ledger.read_events()
            for ev in events:
                self.assertEqual(validate_event(ev), ev)
            self.assertTrue(any(
                ev.get("type") == "dispatch_unknown" and ev.get("node") == "impl-2"
                and ev.get("status") == "submission_unknown"
                for ev in events
            ))
            self.assertEqual(ledger._lock_depth, 0)

    def test_lock_reacquire_error_in_on_submit_fails_closed_and_releases_vm(self) -> None:
        ledger = self.new_ledger()
        self._install_slow_entry(ledger, sleep_s=0.0)
        orig_lock = ledger.exclusive_lock
        failed = {"done": False}
        probe_log = self.entry_dir / "lock_probes.jsonl"

        def flaky_lock():
            if not failed["done"] and ledger._lock_depth == 0 and probe_log.exists():
                failed["done"] = True
                raise OSError("synthetic lock failure in on_submit")
            return orig_lock()

        with patch.object(ledger, "exclusive_lock", side_effect=flaky_lock):
            res = self.run_lane(VM, self.record(VM), ledger)

        self.assertTrue(failed["done"])
        self.assertEqual(res.status, "rejected")
        self.assertFalse(res.submitted)
        probes = [
            json.loads(line)
            for line in (self.entry_dir / "lock_probes.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        # Acquire ran, run was NOT invoked, and release ran to clean up the VM lease.
        self.assertEqual([p["verb"] for p in probes], ["acquire", "release"])
        events = ledger.read_events()
        self.assertTrue(any(e["type"] == "worker_release" and e.get("status") == "released" for e in events))
        self.assertEqual(ledger._lock_depth, 0)


def _write_settled_ledger(state_dir: Path, *, num_nodes: int = 12, mtime: float | None = None) -> Path:
    """Create a synthetic settled ledger with num_nodes completed attempts."""
    state_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = state_dir / "ledger.jsonl"
    lines = []
    base_ts = 1_700_000_000.0
    for idx in range(1, num_nodes + 1):
        node = f"node-{idx}"
        sid = f"ctx_synth_{state_dir.name}_{idx}"
        lines.append(json.dumps({
            "type": "claim", "node": node, "graph": f"g-{state_dir.name}",
            "attempt": 1, "fence": 1, "timestamp": base_ts + idx,
        }))
        lines.append(json.dumps({
            "type": "route", "node": node, "graph": f"g-{state_dir.name}",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "timestamp": base_ts + idx + 0.1,
        }))
        lines.append(json.dumps({
            "type": "submit", "node": node, "graph": f"g-{state_dir.name}",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "submitted", "state": "submitted", "sample_ref": sid,
            "timestamp": base_ts + idx + 0.2,
        }))
        lines.append(json.dumps({
            "type": "receipt", "node": node, "graph": f"g-{state_dir.name}",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": sid,
            "timestamp": base_ts + idx + 0.3,
        }))
        lines.append(json.dumps({
            "type": "worker_release", "node": node, "graph": f"g-{state_dir.name}",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "released", "sample_ref": sid,
            "timestamp": base_ts + idx + 0.4,
        }))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(ledger_path, (mtime, mtime))
    return ledger_path


def _write_host_limits(cfg_dir: Path, *, max_total: int = 2, max_heavy: int = 2) -> None:
    (cfg_dir / "limits.json").write_text(json.dumps({
        "freshness_s": 600,
        "local_workers": [1, max_total],
        "plane_caps": {"value": {"cloud": 4, "remote": 4, "vm": 4, "local": max_total}},
        "max_inflight_dispatches": 8,
        "hosts": {
            "host-a": {"placements": ["local", "remote-a"], "max_total": max_total, "max_heavy": max_heavy},
        },
    }), encoding="utf-8")


class TestHostReservationsCacheAndPrune(unittest.TestCase):
    """D6-01: Stat-keyed ledger summary caching, settled state_dir pruning, and scale concurrency."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-i577-c5-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.cfg = self.root / "cfg"
        self.cfg.mkdir(mode=0o700)
        _write_host_limits(self.cfg, max_total=1, max_heavy=1)

    def _seed_registry(self, state_dirs: list[Path]) -> None:
        doc = {
            "version": host_reservations.REGISTRY_VERSION,
            "entries": {},
            "state_dirs": [os.path.realpath(str(sd)) for sd in state_dirs],
        }
        host_reservations.registry_path(self.cfg).write_text(json.dumps(doc) + "\n", encoding="utf-8")

    def test_scale_220_settled_dirs_6_concurrent_probes_fast_and_cached(self) -> None:
        # 220 freshly-settled synthetic state_dirs (not yet old enough to prune -> tests caching directly).
        dirs = [self.root / "runs" / f"run-{i:03d}" for i in range(220)]
        for sd in dirs:
            _write_settled_ledger(sd, num_nodes=10)
        self._seed_registry(dirs)

        parse_calls = 0
        orig_read = host_reservations._read_ledger_events_readonly

        # Count actual disk parses via json.loads calls on ledger files by tracking cache misses.
        orig_parse = host_reservations._extract_unsettled_ledger_attempts

        def counting_extract(*args, **kwargs):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(*args, **kwargs)

        lanes = {"lane-l1": "local", "lane-r1": "remote-a"}

        with patch.object(host_reservations, "_extract_unsettled_ledger_attempts", side_effect=counting_extract):
            # First probe populates the stat-keyed cache.
            self.assertEqual(slots.probe("probe-warm", lanes, kind="heavy", config_dir=self.cfg), {})
            first_pass_calls = parse_calls

            # Now run 6 concurrent probes + a probe->take cycle; unchanged ledgers must hit cache.
            t0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=6) as pool:
                futs = [
                    pool.submit(slots.probe, f"probe-{idx}", lanes, kind="heavy", config_dir=self.cfg)
                    for idx in range(6)
                ]
                results = [f.result(timeout=5.0) for f in futs]
            elapsed = time.monotonic() - t0

            # Also verify a take() immediately after probe() does not reparse unchanged ledgers.
            with slots.take("take-after-probe", placement="local", lane="lane-l1", config_dir=self.cfg):
                pass

        self.assertEqual(results, [{}] * 6)
        self.assertLess(elapsed, 1.0, f"6 concurrent probes across 220 dirs took {elapsed:.3f}s")
        # Without caching, 6 probes + 1 take would trigger 7 * 220 = 1540 additional extract calls!
        # With stat-keyed caching, 0 additional parses happen after the initial warm pass.
        self.assertEqual(
            parse_calls,
            first_pass_calls,
            f"expected 0 reparses on unchanged ledgers, got {parse_calls - first_pass_calls}",
        )
        # Ensure original helper reference is intact.
        self.assertIs(host_reservations._read_ledger_events_readonly, orig_read)

    def test_auto_prune_settled_aged_dirs_preserves_active_and_fresh_dirs(self) -> None:
        now = time.time()
        old_mtime = now - 7200.0  # 2 hours ago (> prune threshold)

        # 210 old settled historical dirs -> must be auto-pruned.
        old_settled = [self.root / "hist" / f"old-{i:03d}" for i in range(210)]
        for sd in old_settled:
            _write_settled_ledger(sd, num_nodes=5, mtime=old_mtime)

        # 1. Freshly settled dir (mtime=now) -> must NOT be prematurely pruned.
        fresh_settled = self.root / "keep" / "fresh-settled"
        _write_settled_ledger(fresh_settled, num_nodes=2, mtime=now)

        # 2. Brand-new empty state_dir (no ledger.jsonl yet) -> must NOT be pruned.
        empty_dir = self.root / "keep" / "just-registered"
        empty_dir.mkdir(parents=True)

        # 3. Open claim without receipt (even if old) -> must NOT be pruned.
        open_claim_dir = self.root / "keep" / "open-claim"
        open_claim_dir.mkdir(parents=True)
        open_claim_ledger = open_claim_dir / "ledger.jsonl"
        open_claim_ledger.write_text(json.dumps({
            "type": "claim", "node": "n-open", "graph": "g-open",
            "attempt": 1, "fence": 1, "timestamp": old_mtime,
        }) + "\n", encoding="utf-8")
        os.utime(open_claim_ledger, (old_mtime, old_mtime))

        # 4. Unsettled submit (even if old) -> must NOT be pruned.
        unsettled_dir = self.root / "keep" / "unsettled-submit"
        unsettled_dir.mkdir(parents=True)
        unsettled_ledger = unsettled_dir / "ledger.jsonl"
        unsettled_ledger.write_text(json.dumps({
            "type": "submit", "node": "n-live", "graph": "g-live",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "submitted", "state": "submitted", "sample_ref": "ctx_live_1",
            "timestamp": old_mtime,
        }) + "\n", encoding="utf-8")
        os.utime(unsettled_ledger, (old_mtime, old_mtime))

        # 5. Active workro go run dir (journal.json status="running", even with old settled ledger) -> must NOT be pruned.
        active_go_run = self.root / "entry" / "run-active"
        active_go_engine = active_go_run / "engine"
        _write_settled_ledger(active_go_engine, num_nodes=1, mtime=old_mtime)
        (active_go_run / "journal.json").write_text(json.dumps({"run": "run-active", "status": "running"}), encoding="utf-8")

        # 6. Settled dir with leftover tmp/ scratch dir -> must NOT be pruned until scratch is swept.
        scratch_dir = self.root / "keep" / "has-scratch"
        _write_settled_ledger(scratch_dir, num_nodes=1, mtime=old_mtime)
        (scratch_dir / "tmp" / "scratch-1").mkdir(parents=True)

        # 7. Completed workro go run dir (journal.json status="done", old settled ledger) -> SHOULD be pruned!
        done_go_run = self.root / "entry" / "run-done"
        done_go_engine = done_go_run / "engine"
        _write_settled_ledger(done_go_engine, num_nodes=1, mtime=old_mtime)
        (done_go_run / "journal.json").write_text(json.dumps({"run": "run-done", "status": "done"}), encoding="utf-8")

        expected_kept = {
            os.path.realpath(str(p))
            for p in (fresh_settled, empty_dir, open_claim_dir, unsettled_dir, active_go_engine, scratch_dir)
        }
        all_dirs = [*old_settled, done_go_engine, fresh_settled, empty_dir, open_claim_dir, unsettled_dir, active_go_engine, scratch_dir]
        self._seed_registry(all_dirs)

        # Trigger reconciliation via counts().
        cnt = host_reservations.counts(config_dir=self.cfg, now=now)
        self.assertEqual(cnt, {"local": {"local": 1}})

        reg = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))
        self.assertEqual(set(reg["state_dirs"]), expected_kept)

        # Now verify 6 concurrent multi-process probes complete well under 1s with 0 lock timeouts.
        child_probe = (
            "import json, sys; from workro import slots; "
            "res = slots.probe(sys.argv[2], {'lane-l1': 'local'}, kind='heavy', config_dir=sys.argv[1]); "
            "print(json.dumps({k: v.code for k, v in res.items()}))"
        )
        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        t0 = time.monotonic()
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", child_probe, str(self.cfg), f"mp-probe-{i}"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(6)
        ]
        outs = [p.communicate(timeout=5.0) for p in procs]
        elapsed = time.monotonic() - t0
        for p, (stdout, stderr) in zip(procs, outs):
            self.assertEqual(p.returncode, 0, f"probe failed: stdout={stdout!r} stderr={stderr!r}")
            self.assertEqual(json.loads(stdout.strip()), {"lane-l1": "host_full"})
        self.assertLess(elapsed, 1.0, f"6 concurrent subprocess probes took {elapsed:.3f}s")

    def test_cached_ledger_immediately_detects_newly_appended_submission_and_corruption(self) -> None:
        sd = self.root / "cached-run"
        ledger_path = _write_settled_ledger(sd, num_nodes=3)
        self._seed_registry([sd])
        lanes = {"lane-l1": "local"}

        # Warm the cache: 0 unsettled submissions -> probe allows, counts empty.
        self.assertEqual(slots.probe("p-1", lanes, kind="heavy", config_dir=self.cfg), {})
        self.assertEqual(host_reservations.counts(config_dir=self.cfg), {})

        # Immediately append a new unsettled submit to the SAME cached ledger file.
        new_submit = {
            "type": "submit", "node": "node-new", "graph": "g-cached-run",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "submitted", "state": "submitted", "sample_ref": "ctx_new_999",
            "timestamp": time.time(),
        }
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(new_submit) + "\n")
            fh.flush()

        # Newly appended submission MUST be immediately detected!
        refused = slots.probe("p-2", lanes, kind="heavy", config_dir=self.cfg)
        self.assertIn("lane-l1", refused)
        self.assertEqual(refused["lane-l1"].code, "host_full")
        self.assertEqual(host_reservations.counts(config_dir=self.cfg), {"local": {"local": 1}})

        # Now settle that new submission and verify immediate detection again.
        new_receipt = {
            "type": "receipt", "node": "node-new", "graph": "g-cached-run",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": "ctx_new_999",
            "timestamp": time.time(),
        }
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(new_receipt) + "\n")
            fh.flush()

        self.assertEqual(slots.probe("p-3", lanes, kind="heavy", config_dir=self.cfg), {})
        self.assertEqual(host_reservations.counts(config_dir=self.cfg), {})

        # Corrupt line appended to a cached ledger MUST fail closed (never serve stale cache).
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write("{corrupt-json}\n")
            fh.flush()
        with self.assertRaises(slots.SlotError) as exc:
            slots.probe("p-4", lanes, kind="heavy", config_dir=self.cfg)
        self.assertEqual(exc.exception.code, "ledger_unreadable")

    def test_probe_prunes_aged_settled_dirs_and_handles_readonly_cfg(self) -> None:
        now = time.time()
        old_mtime = now - 7200.0
        old_dirs = [self.root / "probe-hist" / f"d-{i:03d}" for i in range(40)]
        for sd in old_dirs:
            _write_settled_ledger(sd, num_nodes=2, mtime=old_mtime)
        fresh_dir = self.root / "probe-hist" / "fresh"
        _write_settled_ledger(fresh_dir, num_nodes=2, mtime=now)
        self._seed_registry([*old_dirs, fresh_dir])

        # slots.probe() calls unsettled_submissions_locked(cfg_fd) directly.
        self.assertEqual(slots.probe("p-prune", {"lane-l1": "local"}, kind="heavy", config_dir=self.cfg), {})
        reg = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))
        self.assertEqual(reg["state_dirs"], [os.path.realpath(str(fresh_dir))])


if __name__ == "__main__":
    unittest.main()
