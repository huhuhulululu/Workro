"""Regression tests for Card W1-5: live-board speedup, offline save preflight, secondary doctor & UI polish."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = REPO_ROOT / "scripts" / "live-board" / "index.html"
WORKRO_BIN = REPO_ROOT / "bin" / "workro"

if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT / "scripts" / "live-board") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "live-board"))

from workro import doctor, policy, route  # noqa: E402
from workro.policy import ConfigFileError  # noqa: E402
from tests.test_live_board_server import _BoardBase, lbs, rcs  # noqa: E402
from tests.test_live_board_store import _fixture_docs, _stub, _write_private  # noqa: E402
from tests.test_live_board_ui import extract_non_json_scripts  # noqa: E402

_FROZEN_NOW = 1798536600.0


class LiveBoardSpeedupAndCloudDrainTests(_BoardBase):
    """Requirement 1 & 3 (server): ledger cache scaling, journal stat-cache, dedup, executor reuse, timeout, draining cloud."""

    def _add_run(
        self,
        run_id: str,
        *,
        status: str = "running",
        events: list | None = None,
        mtime: float | None = None,
    ) -> Path:
        run_dir = self.cfg_dir / "state" / "entry" / run_id
        eng_dir = run_dir / "engine"
        eng_dir.mkdir(parents=True, exist_ok=True)
        journal_path = run_dir / "journal.json"
        journal_path.write_text(
            json.dumps({
                "repo": "org/app-alpha",
                "risk": "normal",
                "phase": "drive",
                "status": status,
                "reason": "",
                "wave": 1,
            }),
            encoding="utf-8",
        )
        if mtime is not None:
            os.utime(journal_path, (mtime, mtime))
        ledger_path = eng_dir / "ledger.jsonl"
        lines = [json.dumps(ev) for ev in (events or [])]
        ledger_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")
        return eng_dir

    def test_ledger_seat_cache_scales_for_large_candidate_sets_and_hits_cache(self) -> None:
        self.assertGreaterEqual(lbs._MAX_LEDGER_SEAT_CACHE, 2048)
        self.assertEqual(lbs._ledger_seat_cache_limit(100), 2048)
        self.assertEqual(lbs._ledger_seat_cache_limit(1500), 3000)
        self.assertEqual(lbs._ledger_seat_cache_limit(5000), 4096)

        # Populate 320 state_dirs (> old 256 limit) and confirm second scan does zero file opens.
        dirs = []
        base = self.root / "many-state-dirs"
        base.mkdir(parents=True, exist_ok=True)
        for i in range(320):
            sd = base / f"run-{i:04d}"
            sd.mkdir()
            (sd / "ledger.jsonl").write_text(
                json.dumps({"type": "done", "node": f"n-{i}", "timestamp": _FROZEN_NOW - 10}) + "\n",
                encoding="utf-8",
            )
            dirs.append(str(sd))
        _write_private(self.cfg_dir / "host-reservations.json", {"state_dirs": dirs, "entries": {}})

        collector = self.app(clock=lambda: _FROZEN_NOW).collector
        with lbs._LEDGER_SEAT_CACHE_LOCK:
            lbs._LEDGER_SEAT_CACHE.clear()
        self.addCleanup(collector.close)

        collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertGreaterEqual(len(lbs._LEDGER_SEAT_CACHE), 320)

        opened: list[str] = []
        real_open = os.open

        def tracking_open(path, flags, *args, **kwargs):
            if str(path).endswith("ledger.jsonl"):
                opened.append(str(path))
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=tracking_open):
            collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertEqual(opened, [], "second scan must hit stat-cache for all 320+ ledgers")

    def test_terminal_journal_stat_cache_skips_rereads_and_invalidates_on_change(self) -> None:
        self._add_run("run-done-old", status="done", mtime=_FROZEN_NOW - 200000)
        self._add_run("run-done-recent", status="done", mtime=_FROZEN_NOW - 120)
        self._add_run("run-active-1", status="running", mtime=_FROZEN_NOW - 30)

        collector = self.app(clock=lambda: _FROZEN_NOW).collector
        self.addCleanup(collector.close)
        deadline = time.monotonic() + 5.0
        active1, recent1, total1, _, _ = collector._collect_runs(_FROZEN_NOW, deadline)
        self.assertEqual(len(active1), 1)
        self.assertEqual(len(recent1), 1)
        self.assertEqual(total1, 2)

        journal_reads: list[str] = []
        orig_read_reg = lbs._read_regular

        def track_read(path: Path, limit: int, *, tail: bool = False):
            if path.name == "journal.json":
                journal_reads.append(path.parent.name)
            return orig_read_reg(path, limit, tail=tail)

        with mock.patch.object(lbs, "_read_regular", side_effect=track_read):
            active2, recent2, total2, _, _ = collector._collect_runs(_FROZEN_NOW, time.monotonic() + 5.0)

        self.assertEqual(len(active2), 1)
        self.assertEqual(len(recent2), 1)
        self.assertEqual(total2, 2)
        self.assertNotIn("run-done-old", journal_reads)
        self.assertNotIn("run-done-recent", journal_reads)
        self.assertIn("run-active-1", journal_reads)

        # Updating a terminal journal invalidates the cache entry.
        old_j = self.cfg_dir / "state" / "entry" / "run-done-recent" / "journal.json"
        old_j.write_text(
            json.dumps({
                "repo": "org/app-alpha", "risk": "high", "phase": "ship", "status": "done", "reason": "updated", "wave": 2,
            }),
            encoding="utf-8",
        )
        journal_reads.clear()
        with mock.patch.object(lbs, "_read_regular", side_effect=track_read):
            _, recent3, _, _, _ = collector._collect_runs(_FROZEN_NOW, time.monotonic() + 5.0)
        self.assertIn("run-done-recent", journal_reads)
        self.assertEqual(recent3[0]["reason"], "updated")

    def test_collect_deduplicates_scanned_dirs_and_reuses_bounded_executor(self) -> None:
        eng_dir = self._add_run(
            "run-shared-1",
            status="running",
            events=[
                {"type": "submit", "node": "n-cloud-1", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "claude_cloud", "lane": "claude-cloud", "timestamp": _FROZEN_NOW - 20},
            ],
            mtime=_FROZEN_NOW - 10,
        )
        _write_private(self.cfg_dir / "host-reservations.json", {"state_dirs": [str(eng_dir)], "entries": {}})

        collector = self.app(clock=lambda: _FROZEN_NOW).collector
        self.addCleanup(collector.close)

        seen_paths: list[str] = []
        orig_read_seats = lbs._read_ledger_inflight_seats

        def track_seats(path: Path, *, now=None):
            seen_paths.append(os.path.realpath(str(path)))
            return orig_read_seats(path, now=now)

        with mock.patch.object(lbs, "_read_ledger_inflight_seats", side_effect=track_seats):
            collector.collect()

        target = os.path.realpath(str(eng_dir / "ledger.jsonl"))
        self.assertEqual(seen_paths.count(target), 1, "active entry ledger must not be scanned twice per poll")

        # Repeated collect() calls must reuse the same executor instance instead of leaking a fresh pool per poll.
        pool_before = collector._pool
        self.assertIsNotNone(pool_before)
        with mock.patch.object(lbs, "ThreadPoolExecutor", side_effect=AssertionError("must not create new executor")):
            collector.collect()
            collector.collect()
        self.assertIs(collector._pool, pool_before)

    def test_handler_timeout_and_dead_helpers_removed(self) -> None:
        self.assertEqual(lbs.Handler.timeout, 10)
        self.assertFalse(hasattr(lbs, "_cap_map"))
        self.assertFalse(hasattr(lbs.Collector, "_runs"))
        self.assertFalse(hasattr(lbs, "_EXTRA_PURE_VENDOR_CLOUD_PLACEMENTS"))
        self.assertIn("codex_cloud", route.PURE_VENDOR_CLOUD_PLACEMENTS)

    def test_draining_cloud_plane_reports_busy_instead_of_disabled(self) -> None:
        lanes = copy.deepcopy(self.lanes)
        for lane in lanes["lanes"]:
            if lane.get("placement") == "claude_cloud":
                lane["status"] = "stopped"
        _write_private(self.cfg_dir / "lanes.json", lanes)

        self._add_run(
            "run-drain-cloud",
            status="running",
            events=[
                {"type": "route", "node": "n-drain-1", "placement": "claude_cloud", "lane": "claude-cloud",
                 "fence": 1, "timestamp": _FROZEN_NOW - 50},
                {"type": "submit", "node": "n-drain-1", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "claude_cloud", "lane": "claude-cloud", "timestamp": _FROZEN_NOW - 30},
            ],
            mtime=_FROZEN_NOW - 10,
        )
        collector = self.app(clock=lambda: _FROZEN_NOW).collector
        self.addCleanup(collector.close)
        snap = collector.collect()
        by_id = {p["id"]: p for p in snap["planes"]}
        claude = by_id["claude_cloud"]
        self.assertEqual(
            (claude["mode"], claude["live_lanes"], claude["inflight"], claude["status"], claude["cap"], claude["uncapped"]),
            ("cloud", 0, 1, "busy", 0, False),
        )


class DoctorNoGatewayExecAndSecondaryRoleTests(unittest.TestCase):
    """Requirement 2: --no-gateway-exec, routing_config_store stage_two preflight, ORCA_CLI_COMMAND, secondary doctor."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.cap_script = _stub(self.bin_dir / "cap.sh", 'printf "{}"\n')

    def _write_primary_base(self) -> tuple[dict, dict, dict]:
        routing, lanes, limits = _fixture_docs()
        for lane in lanes["lanes"]:
            if lane.get("id") == "grok-vm":
                lane["status"] = "stopped"
        _write_private(self.cfg_dir / "routing.json", routing)
        _write_private(self.cfg_dir / "lanes.json", lanes)
        _write_private(self.cfg_dir / "limits.json", limits)
        return routing, lanes, limits

    def test_doctor_no_gateway_exec_skips_slow_gateway_cmd_while_validating_config_json(self) -> None:
        self._write_primary_base()
        marker = self.root / "gw-ran.marker"
        slow_gw = _stub(self.bin_dir / "slow-gw", f'touch "{marker}"\nsleep 60\n')
        _write_private(self.cfg_dir / "config.json", {"gateway_cmd": str(slow_gw), "gateway_prefix": "gw"})

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "WORKRO_CAPACITY_SCRIPT": str(self.cap_script)}
        t0 = time.monotonic()
        report = doctor.run_doctor(config_dir=self.cfg_dir, env=env, no_gateway_exec=True)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertTrue(report["ok"], report)
        self.assertFalse(marker.exists(), "no_gateway_exec=True must never execute gateway_cmd")

        # Also works via WORKRO_DOCTOR_NO_GATEWAY_EXEC=1 env var (used by bin/workro doctor during stage_two).
        env_flag = {**env, "WORKRO_DOCTOR_NO_GATEWAY_EXEC": "1"}
        t1 = time.monotonic()
        report_env = doctor.run_doctor(config_dir=self.cfg_dir, env=env_flag)
        self.assertLess(time.monotonic() - t1, 2.0)
        self.assertTrue(report_env["ok"], report_env)
        self.assertFalse(marker.exists())

        # Explicit check_gateway=True overrides ambient WORKRO_DOCTOR_NO_GATEWAY_EXEC=1,
        # whereas explicit no_gateway_exec=True still wins over check_gateway=True.
        report_gw = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env_flag,
            check_gateway=True,
            gateway_runner=lambda *a, **k: (0, ""),
        )
        self.assertFalse(report_gw["ok"], report_gw)
        self.assertIn("catalog_parse_failed", [f["check"] for f in report_gw["findings"]])
        report_gw_skip = doctor.run_doctor(
            config_dir=self.cfg_dir,
            env=env_flag,
            check_gateway=True,
            no_gateway_exec=True,
            gateway_runner=lambda *a, **k: (0, ""),
        )
        self.assertTrue(report_gw_skip["ok"], report_gw_skip)
        self.assertFalse(marker.exists())

        # Standalone CLI `python3 -m workro.doctor --no-gateway-exec` works cleanly.
        proc = subprocess.run(
            [sys.executable, "-m", "workro.doctor", "--config-dir", str(self.cfg_dir), "--no-gateway-exec"],
            capture_output=True, text=True, timeout=10,
            env={**env, "PYTHONPATH": str(REPO_ROOT / "src")},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(json.loads(proc.stdout)["ok"])
        self.assertFalse(marker.exists())

        # Invalid config.json gateway_cmd is still caught locally even with no_gateway_exec=True.
        _write_private(self.cfg_dir / "config.json", {"gateway_cmd": "relative/bad"})
        bad_report = doctor.run_doctor(config_dir=self.cfg_dir, env=env, no_gateway_exec=True)
        self.assertFalse(bad_report["ok"])
        self.assertIn("config_json_invalid", [f["check"] for f in bad_report["findings"]])

    def test_routing_config_store_stage_two_succeeds_fast_with_slow_gateway_and_keeps_orca_env(self) -> None:
        self.assertIn("ORCA_CLI_COMMAND", rcs._DOCTOR_ENV_KEEP)

        # Build a valid stageable config using real bin/workro and a slow 60s gateway_cmd in config.json.
        routing, _lanes, _limits = self._write_primary_base()

        marker = self.root / "stage2-gw-ran"
        slow_gw = _stub(self.bin_dir / "slow-gw", f'touch "{marker}"\nsleep 60\n')
        _write_private(self.cfg_dir / "config.json", {"gateway_cmd": str(slow_gw), "gateway_prefix": "gw"})

        orca_stub = _stub(self.bin_dir / "custom-orca", "exit 0\n")
        for tool in ("codex", "claude", "grok", "cursor-agent", "agy"):
            _stub(self.bin_dir / tool, "exit 0\n")
        _write_private(self.cfg_dir / "local-exec.json", {"entries": {}})

        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.root),
            "WORKRO_CAPACITY_SCRIPT": str(self.cap_script),
            "ORCA_CLI_COMMAND": str(orca_stub),
        }
        store = rcs.RoutingConfigStore(
            self.cfg_dir,
            workro_bin=WORKRO_BIN,
            workro_src=REPO_ROOT / "src",
            env=env,
        )
        child_env = store._child_env(str(self.cfg_dir), rcs._DOCTOR_ENV_KEEP)
        self.assertEqual(child_env.get("ORCA_CLI_COMMAND"), str(orca_stub))
        # Preflight env (without _DOCTOR_ENV_KEEP) should not get duplicate WORKRO_CAPACITY_SCRIPT injection.
        preflight_env = store._child_env(str(self.cfg_dir))
        self.assertNotIn("WORKRO_CAPACITY_SCRIPT", preflight_env)

        state = store.get_state()
        etag = state["files"]["routing"]["etag"]
        bumped = copy.deepcopy(routing)
        bumped["ratings"][0]["priority"] = int(bumped["ratings"][0]["priority"]) + 1
        t0 = time.monotonic()
        res = store.save("routing", bumped, if_match=etag)
        elapsed = time.monotonic() - t0
        self.assertTrue(res["ok"])
        self.assertLess(elapsed, 4.0)
        self.assertFalse(marker.exists(), "stage_two must not execute 60s gateway_cmd")

    def test_secondary_host_doctor_runs_without_routing_json_and_primary_stays_fail_closed(self) -> None:
        # Secondary host directory: NO routing.json, NO lanes.json, NO limits.json!
        deploy_root = self.root / "deploy-tree"
        deploy_root.mkdir()
        orca_stub = _stub(self.bin_dir / "orca", "exit 0\n")
        _write_private(self.cfg_dir / "deploy.json", {"role": "secondary", "deploy_root": str(deploy_root)})
        _write_private(self.cfg_dir / "local-exec.json", {"entries": {"orca_cmd": str(orca_stub)}})

        env = {"PATH": f"{self.bin_dir}:/usr/bin:/bin", "HOME": str(self.root)}

        # 1. Auto-detected from deploy.json {"role": "secondary"}.
        rep = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["role"], "secondary")
        self.assertEqual(rep["start_check"], {"enforced": True, "source": "deploy.json"})
        self.assertEqual(rep["findings"], [])

        # 2. Explicit --role secondary CLI without deploy.json.
        (self.cfg_dir / "deploy.json").unlink()
        proc = subprocess.run(
            [sys.executable, "-m", "workro.doctor", "--config-dir", str(self.cfg_dir), "--role", "secondary"],
            capture_output=True, text=True, timeout=10,
            env={**env, "PYTHONPATH": str(REPO_ROOT / "src")},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        cli_rep = json.loads(proc.stdout)
        self.assertTrue(cli_rep["ok"])
        self.assertEqual(cli_rep["role"], "secondary")

        # 3. Missing orca_cmd on secondary host is caught by host CLI diagnostics.
        _write_private(self.cfg_dir / "local-exec.json", {"entries": {"orca_cmd": "/nonexistent/orca"}})
        rep_missing_cli = doctor.run_doctor(config_dir=self.cfg_dir, env=env, role="secondary")
        self.assertFalse(rep_missing_cli["ok"])
        self.assertIn("agent_command_missing", [f["check"] for f in rep_missing_cli["findings"]])

        # 4. Broken deploy_root in deploy.json is caught by start_check diagnostics.
        _write_private(self.cfg_dir / "local-exec.json", {"entries": {"orca_cmd": str(orca_stub)}})
        _write_private(self.cfg_dir / "deploy.json", {"role": "secondary", "deploy_root": "/nonexistent-deploy-root"})
        rep_bad_start = doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        self.assertFalse(rep_bad_start["ok"])
        self.assertIn("start_check_failed", [f["check"] for f in rep_bad_start["findings"]])

        # 5. Primary mode remains 100% fail-closed when routing.json is missing.
        _write_private(self.cfg_dir / "deploy.json", {"role": "primary", "deploy_root": str(deploy_root)})
        with self.assertRaises(ConfigFileError):
            doctor.run_doctor(config_dir=self.cfg_dir, env=env)
        (self.cfg_dir / "deploy.json").unlink()
        with self.assertRaises(ConfigFileError):
            doctor.run_doctor(config_dir=self.cfg_dir, env=env)

        # 6. Invalid role in deploy.json fails closed.
        _write_private(self.cfg_dir / "deploy.json", {"role": "bogus"})
        with self.assertRaises(ConfigFileError):
            doctor.run_doctor(config_dir=self.cfg_dir, env=env)


class LiveBoardUiPolishTests(unittest.TestCase):
    """Requirement 3 (UI): CSS polish, demo-snapshot fields, totalCap, warnings, focus preservation, lazy tabs, visibility."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")
        cls.page_js = "\n".join(extract_non_json_scripts(cls.html))

    def test_static_css_html_demo_snapshot_and_line_cap(self) -> None:
        lines = self.html.splitlines()
        self.assertLessEqual(len(lines), 2200, f"index.html must stay <= 2200 lines, got {len(lines)}")
        self.assertIn('<div id="plug-workspace" class="tabpanel" hidden>', self.html)
        self.assertIn("minmax(240px, 1fr)", self.html)
        self.assertRegex(self.html, r"\.plane-card\.is-disabled\s*\{")
        self.assertRegex(self.html, r"\.select[^{]*\{[^}]*max-width:\s*100%")
        self.assertNotIn("workKindsEnum", self.html)
        self.assertNotIn("plugState.groups", self.html)
        self.assertNotIn("readonly-badge", self.html)

        match = re.search(
            r"DEMO_SNAPSHOT_START.*?<script[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>.*?DEMO_SNAPSHOT_END",
            self.html,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        demo = json.loads(match.group(1))
        for plane in demo["planes"]:
            for field in ("mode", "live_lanes", "uncapped"):
                self.assertIn(field, plane, (plane["id"], field))
        by_id = {p["id"]: p for p in demo["planes"]}
        self.assertEqual(by_id["vm_pro"]["status"], "disabled")
        self.assertTrue(by_id["claude_cloud"]["uncapped"])

    def test_ui_runtime_totalcap_focus_lazy_tabs_visibility_warnings_and_loading_guard(self) -> None:
        if self.node_bin is None:
            self.fail("node must be available in test environment")

        probe = (
            r"""
const assert = require('assert');
class FakeNode {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.style = {};
    this.hidden = false; this.disabled = false; this.className = ''; this.value = ''; this.type = ''; this.ownText = '';
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) };
  }
  get textContent() { return this.ownText + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.children = []; this.ownText = String(v); }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children.splice(this.children.indexOf(c), 1); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  focus() {}
  fire(type) { if (this.disabled) return; for (const fn of this.listeners[type] || []) fn({ target: this, key: '', preventDefault() {} }); }
}
const nodesById = {};
const docListeners = {};
global.document = {
  readyState: 'complete',
  hidden: false,
  documentElement: new FakeNode('html'),
  addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  fireDoc(type) { for (const fn of docListeners[type] || []) fn({}); },
  getElementById: (id) => (nodesById[id] = nodesById[id] || new FakeNode('div')),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
let intervalCb = null;
let intervalCount = 0;
let clearCount = 0;
global.window = {
  location: { search: '' }, localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }),
  setInterval: (fn) => { intervalCb = fn; intervalCount += 1; return intervalCount; },
  clearInterval: () => { intervalCb = null; clearCount += 1; }
};
const mkSnap = (gen) => ({
  schema_version: 1, generated_at: gen, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: 0, in_progress_items: 1, waiting_items: 0, planned_items: 0, workro_active_runs: 1, workro_24h_runs: 1, anomalies_count: 0 },
  planes: [
    { id: 'local', label: '本机', placements: ['local'], inflight: 1, cap: 3, heavy_inflight: 1, heavy_cap: 1, full: false, heavy_full: true, status: 'busy', seats: [{ node: 'n1', placement: 'local', kind: 'heavy', age_s: 10 }], mode: 'host', live_lanes: 1, uncapped: false },
    { id: 'vm_pro', label: '专业虚拟机', placements: ['vm_pro'], inflight: 0, cap: 4, heavy_inflight: 0, heavy_cap: 1, full: false, heavy_full: false, status: 'disabled', seats: [], mode: 'host', live_lanes: 0, uncapped: false }
  ],
  anomalies: [],
  mainline: { bots_queried: 1, bots_failed: [], needs_you: [], groups: [{ bot: 'bot-a', repo: 'org/a', remote: false, ok: true, in_progress: [], waiting: [], planned: [] }] },
  routing: { active_runs: [{ run_id: 'run-1', repo: 'org/a', risk: 'normal', phase: 'drive', status: 'running', reason: '', wave: 1, age_s: 10, nodes: 1, rework_rounds: 0, placements: ['local'], agents: ['codex'], models: ['gpt-5.4'], pr_number: null, pr_url: null, last_event: 'route', last_event_at: gen }], recent_runs: [] },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
});
let snapCalls = 0;
let plugConfigCalls = 0;
let releasePlugConfig = null;
global.fetch = async (url, init = {}) => {
  if (url.startsWith('/api/snapshot')) {
    snapCalls += 1;
    return { ok: true, status: 200, json: async () => mkSnap(`2026-12-30T10:00:0${snapCalls}Z`) };
  }
  if (url === '/api/health') return { ok: true, status: 200, json: async () => ({ ok: true, routing_config_api: true }) };
  if (url === '/api/routing-config/catalog') return { ok: true, status: 200, json: async () => ({ ok: true, models: [] }) };
  if (url === '/api/routing-config') {
    plugConfigCalls += 1;
    if (releasePlugConfig) {
      await new Promise((r) => { releasePlugConfig = r; });
    }
    return {
      ok: true, status: 200, json: async () => ({
        ok: true, csrf_token: 'csrf-1',
        targets: { routing: { revision: 1, sha256: 'a'.repeat(64), etag: '"' + 'a'.repeat(64) + '"' }, lanes: { revision: 1, sha256: 'b'.repeat(64), etag: '"' + 'b'.repeat(64) + '"' } },
        ratings: [{ id: 'r1', source: 's', task_type: 'implement', agent: 'codex', family: 'gpt', group: 'g', model: 'm1', priority: 5, effort: 'high' }],
        disabled_models: [], lanes: [{ id: 'l1', status: 'live', toggleable: true, agent: 'codex', placement: 'local', entry: 'e' }],
        task_types: ['implement'], efforts: ['low', 'medium', 'high', 'xhigh'], core_disabled_models: [],
        backups: { routing: [], lanes: [] }
      })
    };
  }
  if (url === '/api/routing-config/save') {
    return { ok: true, status: 200, json: async () => ({ ok: true, revision: 2, backup: 'routing.bak', warnings: [{ check: 'catalog_parse_failed', severity: 'warn' }] }) };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};
const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setImmediate(r)); };
"""
            + "\n" + self.page_js
            + r"""
(async () => {
  await settle();
  // 1. Disabled host-mapped vm_pro (cap=4) must NOT inflate totalCap (should be 1/3, not 1/7) and must have is-disabled class.
  assert.strictEqual(document.getElementById('planes-meta').textContent, '2 个平面 · 占用 1/3');
  const cards = document.getElementById('planes-grid').children;
  assert.strictEqual(cards[0].className, 'plane-card');
  assert.strictEqual(cards[1].className, 'plane-card is-disabled');

  // 2. Inactive routing tab must NOT have rendered while mainline tab is active.
  assert.strictEqual(document.getElementById('active-runs-grid').children.length, 0);

  // 3. Focus preservation on 5s poll: option nodes & bucket buttons keep exact object identity when unchanged.
  const firstOpt = document.getElementById('filter-mainline-bot').children[0];
  const firstBtn = document.getElementById('filter-mainline-bucket').children[0];
  assert.ok(firstOpt && firstBtn);
  intervalCb();
  await settle();
  assert.strictEqual(document.getElementById('filter-mainline-bot').children[0], firstOpt, 'select options must not be rebuilt when unchanged');
  assert.strictEqual(document.getElementById('filter-mainline-bucket').children[0], firstBtn, 'bucket buttons must not be rebuilt when unchanged');

  // 4. Switching to routing tab triggers deferred render immediately.
  document.getElementById('tab-routing').fire('click');
  await settle();
  assert.strictEqual(document.getElementById('active-runs-grid').children.length, 1);

  // 5. visibilitychange pauses polling when document.hidden=true and resumes on visible.
  document.hidden = true;
  document.fireDoc('visibilitychange');
  assert.strictEqual(intervalCb, null, 'polling must stop when document.hidden is true');
  const snapsWhileHidden = snapCalls;
  document.hidden = false;
  document.fireDoc('visibilitychange');
  await settle();
  assert.ok(snapCalls > snapsWhileHidden, 'returning to visible must fetch snapshot');
  assert.ok(typeof intervalCb === 'function', 'returning to visible must restart polling');

  // 6. loadPlugConfig loading guard prevents concurrent duplicate fetches + doc.warnings rendered on save.
  releasePlugConfig = () => {};
  document.getElementById('tab-plug').fire('click');
  await settle();
  const callsDuringLoad = plugConfigCalls;
  document.getElementById('btn-plug-reload').fire('click');
  await settle();
  assert.strictEqual(plugConfigCalls, callsDuringLoad, 'concurrent loadPlugConfig must be guarded by plugState.loading');
  const done = releasePlugConfig;
  releasePlugConfig = null;
  done();
  await settle();

  // Trigger a rating change via tap stepper and save -> verify doc.warnings is surfaced in plug-feedback-banner!
  const walk = (node, pred) => { if (pred(node)) return node; for (const c of node.children) { const h = walk(c, pred); if (h) return h; } return null; };
  const prioDown = walk(document.getElementById('plug-ratings-list'), (n) => n.attrs['aria-label'] === 'r1 降低优先级');
  assert.ok(prioDown, 'missing r1 priority down stepper');
  prioDown.fire('click');
  await settle();
  document.getElementById('btn-save-routing').fire('click');
  await settle();
  assert.ok(document.getElementById('plug-feedback-detail').textContent.includes('catalog_parse_failed'), document.getElementById('plug-feedback-detail').textContent);
  assert.ok(document.getElementById('plug-feedback-banner').className.includes('banner-warn'), document.getElementById('plug-feedback-banner').className);
})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
"""
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "ui_polish_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run([self.node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_post_save_reload_queued_while_earlier_reload_in_flight(self) -> None:
        if self.node_bin is None:
            self.fail("node must be available in test environment")

        probe = (
            r"""
const assert = require('assert');
class FakeNode {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.style = {};
    this.hidden = false; this.disabled = false; this.className = ''; this.value = ''; this.type = ''; this.ownText = '';
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) };
  }
  get textContent() { return this.ownText + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.children = []; this.ownText = String(v); }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children.splice(this.children.indexOf(c), 1); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  focus() {}
  fire(type) { if (this.disabled) return; for (const fn of this.listeners[type] || []) fn({ target: this, key: '', preventDefault() {} }); }
}
const nodesById = {};
global.document = {
  readyState: 'complete', hidden: false, documentElement: new FakeNode('html'),
  addEventListener() {},
  getElementById: (id) => (nodesById[id] = nodesById[id] || new FakeNode('div')),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
global.window = {
  location: { search: '' }, localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }), setInterval: () => 1, clearInterval: () => {}
};
let serverRevision = 1;
let serverPriority = 5;
let plugConfigCalls = 0;
let holdNextConfigGet = false;
let releaseConfigGet = null;
const makeConfigDoc = (rev, prio) => ({
  ok: true, csrf_token: 'csrf-1',
  targets: {
    routing: { revision: rev, sha256: String(rev).repeat(64), etag: '"' + String(rev).repeat(64) + '"' },
    lanes: { revision: 1, sha256: 'b'.repeat(64), etag: '"' + 'b'.repeat(64) + '"' }
  },
  ratings: [{ id: 'r1', source: 's', task_type: 'implement', agent: 'codex', family: 'gpt', group: 'g', model: 'm1', priority: prio, effort: 'high' }],
  disabled_models: [], lanes: [{ id: 'l1', status: 'live', toggleable: true, agent: 'codex', placement: 'local', entry: 'e' }],
  task_types: ['implement'], efforts: ['low', 'medium', 'high', 'xhigh'], core_disabled_models: [],
  backups: { routing: [], lanes: [] }
});
global.fetch = async (url, init = {}) => {
  if (url.startsWith('/api/snapshot')) {
    return { ok: true, status: 200, json: async () => ({ schema_version: 1, generated_at: '2026-12-30T10:00:00Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-local', summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 0, workro_24h_runs: 0, anomalies_count: 0 }, planes: [], anomalies: [], mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] }, routing: { active_runs: [], recent_runs: [] }, sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] } }) };
  }
  if (url === '/api/health') return { ok: true, status: 200, json: async () => ({ ok: true, routing_config_api: true }) };
  if (url === '/api/routing-config/catalog') return { ok: true, status: 200, json: async () => ({ ok: true, models: [] }) };
  if (url === '/api/routing-config') {
    plugConfigCalls += 1;
    const capturedRev = serverRevision;
    const capturedPrio = serverPriority;
    if (holdNextConfigGet) {
      holdNextConfigGet = false;
      await new Promise((r) => { releaseConfigGet = r; });
    }
    return { ok: true, status: 200, json: async () => makeConfigDoc(capturedRev, capturedPrio) };
  }
  if (url === '/api/routing-config/save') {
    const body = JSON.parse(init.body || '{}');
    serverRevision += 1;
    serverPriority = Number(body.ratings[0].priority);
    return { ok: true, status: 200, json: async () => ({ ok: true, revision: serverRevision, backup: 'routing.bak', warnings: [] }) };
  }
  return { ok: false, status: 404, json: async () => ({}) };
};
const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((r) => setImmediate(r)); };
const walk = (node, pred) => { if (pred(node)) return node; for (const c of node.children) { const h = walk(c, pred); if (h) return h; } return null; };
const getPrioBadge = () => walk(document.getElementById('plug-ratings-list'), (n) => n.attrs['aria-label'] === 'r1 快速选择优先级');
const clickPrioDown = async () => { walk(document.getElementById('plug-ratings-list'), (n) => n.attrs['aria-label'] === 'r1 降低优先级').fire('click'); await settle(); };
"""
            + "\n" + self.page_js
            + r"""
(async () => {
  await settle();
  // 1. Initial load on plug tab -> rev 1, priority 5.
  document.getElementById('tab-plug').fire('click');
  await settle();
  assert.strictEqual(plugConfigCalls, 1);
  assert.strictEqual(getPrioBadge().textContent, 'P5');

  // 2. Edit r1 priority to 9 (unsaved draft) via tap stepper.
  for (let i = 0; i < 4; i += 1) await clickPrioDown();
  assert.strictEqual(getPrioBadge().textContent, 'P9');
  assert.strictEqual(document.getElementById('btn-save-routing').disabled, false);

  // 3. Start an earlier reload and hold its pre-save GET (rev 1, priority 5) in flight.
  holdNextConfigGet = true;
  document.getElementById('btn-plug-reload').fire('click');
  await settle();
  assert.strictEqual(plugConfigCalls, 2);
  assert.strictEqual(typeof releaseConfigGet, 'function');

  // 4. While the stale reload is still in flight, click Save (priority 9 -> rev 2).
  document.getElementById('btn-save-routing').fire('click');
  await settle();
  assert.strictEqual(serverRevision, 2);
  assert.strictEqual(serverPriority, 9);
  assert.strictEqual(plugConfigCalls, 2, 'must not start a concurrent GET while earlier reload is still in flight');
  assert.strictEqual(document.getElementById('btn-save-routing').textContent, '提交 routing 中...', 'save must await queued post-save reload');

  // 5. Release the stale pre-save GET -> queued post-save GET must immediately follow and apply rev 2 / priority 9!
  const releaseStale = releaseConfigGet;
  releaseConfigGet = null;
  releaseStale();
  await settle();
  assert.strictEqual(plugConfigCalls, 3, 'mandatory post-save GET must run after in-flight reload completes');
  assert.strictEqual(getPrioBadge().textContent, 'P9', 'UI must show saved priority 9, not stale pre-save priority 5');
  assert.ok(document.getElementById('plug-target-meta').textContent.includes('routing rev 2'), document.getElementById('plug-target-meta').textContent);
  assert.strictEqual(document.getElementById('tab-count-plug').textContent, '已同步');
  assert.strictEqual(document.getElementById('btn-save-routing').textContent, '保存 routing');
  assert.strictEqual(document.getElementById('btn-save-routing').disabled, true);
  assert.ok(document.getElementById('plug-feedback-title').textContent.includes('保存 routing 成功（revision 2）'));

  // 6. Overlapping ordinary non-mandatory reload (btn-plug-feedback-reload -> { rebase: true }) is suppressed without queuing an extra GET.
  holdNextConfigGet = true;
  document.getElementById('btn-plug-feedback-reload').fire('click');
  await settle();
  assert.strictEqual(plugConfigCalls, 4);
  document.getElementById('btn-plug-feedback-reload').fire('click');
  await settle();
  assert.strictEqual(plugConfigCalls, 4);
  const releaseManual = releaseConfigGet;
  releaseConfigGet = null;
  releaseManual();
  await settle();
  assert.strictEqual(plugConfigCalls, 4, 'overlapping ordinary manual reload must stay suppressed');
})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
"""
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "ui_post_save_reload_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run([self.node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
