"""Item 593 Wave 4 Card W4-6 tests: live-board server stat-cache + WCAG AA / keyboard UX polish."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from tests.synthetic_shapes import macos_home_path, mail_address, private_ipv4
from tests.test_live_board_server import lbs
from tests.test_live_board_ui import INDEX_HTML, extract_non_json_scripts, parse_html

_SYNTH_KEY = "sk" + "-" + "synth1234567890abcdef123456"

EXPECTED_NEW_ERROR_CODES = (
    "lock_busy",
    "commit_failed",
    "stage_unavailable",
    "backup_invalid",
    "unknown_routing_key",
    "unknown_lane",
    "invalid_payload",
    "request_timeout",
    "payload_too_large",
    "origin_mismatch",
    "cross_site_forbidden",
    "live_config_invalid",
)


def _srgb_to_linear(channel: int) -> float:
    c = channel / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    hx = hex_color.strip().lstrip("#")
    if len(hx) == 3:
        hx = "".join(ch * 2 for ch in hx)
    r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
    return 0.2126 * _srgb_to_linear(r) + 0.7152 * _srgb_to_linear(g) + 0.0722 * _srgb_to_linear(b)


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1, l2 = sorted((_relative_luminance(fg_hex), _relative_luminance(bg_hex)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _blend_rgba_over_hex(rgba_str: str, bg_hex: str) -> str:
    m = re.fullmatch(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)", rgba_str.strip())
    if m is None:
        raise ValueError(f"unsupported color format: {rgba_str!r}")
    fr, fg, fb, alpha = int(m.group(1)), int(m.group(2)), int(m.group(3)), float(m.group(4))
    bh = bg_hex.strip().lstrip("#")
    br, bg, bb = int(bh[0:2], 16), int(bh[2:4], 16), int(bh[4:6], 16)
    r = round(fr * alpha + br * (1.0 - alpha))
    g = round(fg * alpha + bg * (1.0 - alpha))
    b = round(fb * alpha + bb * (1.0 - alpha))
    return f"#{r:02x}{g:02x}{b:02x}"


def _parse_theme_vars(css: str, theme: str) -> dict[str, str]:
    match = re.search(rf'\[data-theme="{theme}"\]\s*\{{(.*?)\}}', css, re.DOTALL)
    if match is None:
        raise AssertionError(f"missing [data-theme={theme}] block")
    return {k: v.strip() for k, v in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", match.group(1))}


def _naive_ledger_facts(path: Path) -> dict:
    """Uncached reference implementation matching original _ledger_facts behavior."""
    facts = {
        "nodes": [], "placements": [], "agents": [], "models": [], "rework_rounds": 0,
        "pr_number": None, "last_event": None, "last_event_at": None, "started_at": None,
    }
    for event in lbs._read_ledger_events(path):
        kind = event["type"]
        for key, field, limit in (
            ("nodes", "node", 96),
        ):
            text = lbs.sanitize_text(event.get(field), limit)
            if text and text not in facts[key]:
                facts[key].append(text)
        if kind in ("route", "submit"):
            for key, field in (("placements", "placement"), ("agents", "agent"), ("models", "model")):
                text = lbs.sanitize_text(event.get(field), 64)
                if text and text not in facts[key]:
                    facts[key].append(text)
        elif kind == "reject":
            facts["rework_rounds"] += 1
        elif kind == "pr_opened":
            number = event.get("pr_number", event.get("pr"))
            if type(number) is int and number > 0:
                facts["pr_number"] = number
        stamp = lbs._epoch(event.get("timestamp"))
        if stamp is not None and facts["started_at"] is None:
            facts["started_at"] = stamp
        facts["last_event"], facts["last_event_at"] = lbs.sanitize_text(kind, 32), stamp
    return facts


class LedgerFactsStatCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            lbs._LEDGER_FACTS_CACHE.clear()
        with lbs._LEDGER_SEAT_CACHE_LOCK:
            lbs._LEDGER_SEAT_CACHE.clear()

    def tearDown(self) -> None:
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            lbs._LEDGER_FACTS_CACHE.clear()
        with lbs._LEDGER_SEAT_CACHE_LOCK:
            lbs._LEDGER_SEAT_CACHE.clear()
        self._tmp.cleanup()

    def _write_events(self, path: Path, events: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")

    def test_stat_cache_hit_skips_reopen_and_isolates_returned_clones(self) -> None:
        ledger = self.root / "run-1" / "ledger.jsonl"
        self._write_events(ledger, [
            {"type": "route", "node": "n-1", "placement": "local", "agent": "codex", "model": "model-a", "timestamp": 1700000000},
            {"type": "pr_opened", "node": "n-1", "pr_number": 42, "timestamp": 1700000010},
        ])
        first = lbs._ledger_facts(ledger)
        self.assertEqual(first["nodes"], ["n-1"])
        self.assertEqual(first["pr_number"], 42)
        self.assertEqual(first["last_event"], "pr_opened")

        st = os.lstat(str(ledger))
        expected_key = (str(ledger), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            self.assertIn(expected_key, lbs._LEDGER_FACTS_CACHE)

        # Mutating caller's returned lists must not poison the cache.
        first["nodes"].append("caller-injected")
        first["models"].append("caller-model")

        with mock.patch.object(os, "open", side_effect=AssertionError("cache hit must not reopen file")):
            second = lbs._ledger_facts(ledger)
        self.assertEqual(second["nodes"], ["n-1"])
        self.assertEqual(second["models"], ["model-a"])

    def test_stat_cache_invalidates_on_size_mtime_ctime_and_inode_change(self) -> None:
        ledger = self.root / "run-inv" / "ledger.jsonl"
        ev1 = {"type": "route", "node": "n-a", "placement": "local", "agent": "codex", "model": "model-a", "timestamp": 1700000000}
        self._write_events(ledger, [ev1])
        f1 = lbs._ledger_facts(ledger)
        self.assertEqual((f1["nodes"], f1["rework_rounds"], f1["last_event"]), (["n-a"], 0, "route"))

        # 1. Size change (append reject event)
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "reject", "node": "n-a", "timestamp": 1700000020}) + "\n")
        f2 = lbs._ledger_facts(ledger)
        self.assertEqual((f2["rework_rounds"], f2["last_event"]), (1, "reject"))

        # 2. Same size, mtime_ns change (rewrite equal-byte-length payload + advance mtime)
        ev_same_a = {"type": "route", "node": "n-1", "placement": "local", "agent": "codex", "model": "model-1", "timestamp": 1700000100}
        ev_same_b = {"type": "route", "node": "n-2", "placement": "local", "agent": "codex", "model": "model-2", "timestamp": 1700000100}
        raw_a = json.dumps(ev_same_a) + "\n"
        raw_b = json.dumps(ev_same_b) + "\n"
        self.assertEqual(len(raw_a), len(raw_b))
        ledger.write_text(raw_a, encoding="utf-8")
        st_a = os.lstat(str(ledger))
        self.assertEqual(lbs._ledger_facts(ledger)["nodes"], ["n-1"])
        ledger.write_text(raw_b, encoding="utf-8")
        os.utime(ledger, ns=(st_a.st_atime_ns, st_a.st_mtime_ns + 5_000_000))
        self.assertEqual(lbs._ledger_facts(ledger)["nodes"], ["n-2"])

        # 3. ctime_ns change only (same size, mtime, ino, dev) -> must invalidate and re-open
        real_lstat = os.lstat
        real_open = os.open
        opened_paths: list[str] = []

        def fake_lstat_ctime(p, *args, **kwargs):
            st = real_lstat(p, *args, **kwargs)
            if str(p) == str(ledger):
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                    st.st_size, st.st_atime, st.st_mtime, st.st_ctime + 1,
                ))
            return st

        def track_open(p, flags, *args, **kwargs):
            opened_paths.append(str(p))
            return real_open(p, flags, *args, **kwargs)

        with mock.patch.object(os, "lstat", side_effect=fake_lstat_ctime), \
                mock.patch.object(os, "open", side_effect=track_open):
            f_ctime = lbs._ledger_facts(ledger)
        self.assertEqual(f_ctime["nodes"], ["n-2"])
        self.assertIn(str(ledger), opened_paths, "ctime change must invalidate stat cache")

        # 4. Inode change via atomic replace
        tmp_new = ledger.with_suffix(".tmp")
        self._write_events(tmp_new, [
            {"type": "route", "node": "n-3", "placement": "local", "agent": "codex", "model": "model-3", "timestamp": 1700000200},
        ])
        os.replace(tmp_new, ledger)
        self.assertEqual(lbs._ledger_facts(ledger)["nodes"], ["n-3"])

    def test_stat_cache_fail_closed_on_oserror_and_symlink(self) -> None:
        ledger = self.root / "run-sec" / "ledger.jsonl"
        target = self.root / "other.jsonl"
        self._write_events(ledger, [
            {"type": "route", "node": "n-orig", "placement": "local", "agent": "codex", "model": "model-a", "timestamp": 1700000000},
        ])
        self._write_events(target, [
            {"type": "route", "node": "n-secret", "placement": "local", "agent": "codex", "model": "model-s", "timestamp": 1700000000},
        ])
        self.assertEqual(lbs._ledger_facts(ledger)["nodes"], ["n-orig"])

        # Replacing cached regular file with a symlink must fail closed (never serve stale cache or follow symlink).
        ledger.unlink()
        ledger.symlink_to(target)
        sym_facts = lbs._ledger_facts(ledger, collect_inflight=True)
        self.assertEqual(sym_facts["nodes"], [])
        self.assertEqual(sym_facts["inflight_by_plane"], {})

        # Unlinking completely (OSError) must fail closed.
        ledger.unlink()
        missing_facts = lbs._ledger_facts(ledger, collect_inflight=True)
        self.assertEqual(missing_facts["nodes"], [])
        self.assertEqual(missing_facts["inflight_by_plane"], {})

        # Direct lstat PermissionError must fail closed without hitting cache.
        self._write_events(ledger, [
            {"type": "route", "node": "n-live", "placement": "local", "agent": "codex", "model": "model-a", "timestamp": 1700000000},
        ])
        self.assertEqual(lbs._ledger_facts(ledger)["nodes"], ["n-live"])
        with mock.patch.object(os, "lstat", side_effect=PermissionError("denied")):
            denied = lbs._ledger_facts(ledger, collect_inflight=True)
        self.assertEqual(denied["nodes"], [])
        self.assertEqual(denied["inflight_by_plane"], {})

    def test_stat_cache_bounded_lru_eviction(self) -> None:
        with mock.patch.object(lbs, "_MAX_LEDGER_FACTS_CACHE", 4):
            ledgers = []
            for idx in range(6):
                p = self.root / f"run-{idx}" / "ledger.jsonl"
                self._write_events(p, [{"type": "route", "node": f"n-{idx}", "timestamp": 1700000000 + idx}])
                lbs._ledger_facts(p)
                ledgers.append(p)
            with lbs._LEDGER_FACTS_CACHE_LOCK:
                self.assertLessEqual(len(lbs._LEDGER_FACTS_CACHE), 4)
                cached_paths = {k[0] for k in lbs._LEDGER_FACTS_CACHE}
            self.assertNotIn(str(ledgers[0]), cached_paths)
            self.assertIn(str(ledgers[-1]), cached_paths)

    def test_dedup_sanitize_text_calls_and_redaction_parity(self) -> None:
        ledger = self.root / "run-dedup" / "ledger.jsonl"
        email_a = mail_address("alice", "example.org")
        email_b = mail_address("bob", "example.org")
        ip_priv = private_ipv4(10, 20, 30, 40)
        home_p = macos_home_path("synth-op", "repo")
        events: list[dict] = []
        for i in range(120):
            events.append({
                "type": "route" if i % 2 == 0 else "submit",
                "node": f"node-{i % 3}",
                "placement": "local" if i % 2 == 0 else "agy_cloud",
                "agent": "codex",
                "model": "gpt-6.2-sol",
                "timestamp": 1700000000 + i,
            })
        # Include sensitive shapes (two distinct emails that collapse to same redacted string!)
        events.append({"type": "route", "node": f"worker {email_a}", "placement": "local", "agent": "codex", "model": _SYNTH_KEY, "timestamp": 1700000500})
        events.append({"type": "route", "node": f"worker {email_b}", "placement": "local", "agent": "codex", "model": _SYNTH_KEY, "timestamp": 1700000501})
        events.append({"type": "reject", "node": f"err at {ip_priv} in {home_p}", "timestamp": 1700000502})
        events.append({"type": "pr_opened", "node": "node-0", "pr_number": 99, "timestamp": 1700000503})
        events.append({"type": f"done-{email_a}", "node": "node-0", "timestamp": 1700000504})
        self._write_events(ledger, events)

        expected = _naive_ledger_facts(ledger)
        with mock.patch.object(lbs, "sanitize_text", wraps=lbs.sanitize_text) as spy:
            actual = lbs._ledger_facts(ledger)
            sanitize_calls = spy.call_count

        self.assertEqual(actual, expected)
        # 125 events would have made ~600+ sanitize_text calls without dedup; with dedup it's <= 15!
        self.assertLessEqual(sanitize_calls, 20, f"expected <= 20 sanitize_text calls, got {sanitize_calls}")
        serialized = json.dumps(actual, ensure_ascii=False)
        for secret in (email_a, email_b, ip_priv, home_p, _SYNTH_KEY):
            self.assertNotIn(secret, serialized, secret)
        self.assertIn(lbs.REDACTED, serialized)
        # Two distinct emails collapsing to the same redacted text must appear only once in nodes.
        self.assertEqual(actual["nodes"].count(f"worker {lbs.REDACTED}"), 1)

    def test_stat_cache_speedup_on_multi_ledger_refresh(self) -> None:
        ledgers: list[Path] = []
        base_events = [
            {"type": "route", "node": f"n-{i % 4}", "placement": "local", "agent": "codex", "model": "model-fast",
             "payload": "x" * 160, "timestamp": 1700000000 + i}
            for i in range(250)
        ]
        blob = "".join(json.dumps(ev) + "\n" for ev in base_events)
        for idx in range(24):
            p = self.root / f"perf-{idx}" / "ledger.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(blob, encoding="utf-8")
            ledgers.append(p)

        t0 = time.perf_counter()
        cold = [lbs._ledger_facts(p) for p in ledgers]
        cold_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        warm = [lbs._ledger_facts(p) for p in ledgers]
        warm_s = time.perf_counter() - t1

        self.assertEqual(warm, cold)
        self.assertLess(warm_s * 5.0, cold_s, f"expected >=5x speedup, cold={cold_s:.4f}s warm={warm_s:.4f}s")

    def test_collect_inflight_recomputes_age_on_facts_cache_hit(self) -> None:
        ledger = self.root / "run-inf" / "ledger.jsonl"
        self._write_events(ledger, [
            {"type": "submit", "node": "n-cloud", "attempt": 1, "fence": 1, "status": "submitted",
             "placement": "claude_cloud", "timestamp": 1700000000},
        ])
        f1 = lbs._ledger_facts(ledger, now=1700000030.0, collect_inflight=True)
        f2 = lbs._ledger_facts(ledger, now=1700000090.0, collect_inflight=True)
        self.assertEqual(f1["inflight_by_plane"]["claude_cloud"][0]["age_s"], 30)
        self.assertEqual(f2["inflight_by_plane"]["claude_cloud"][0]["age_s"], 90)


NODE_UX_HARNESS = r"""
const assert = require('assert');

class FakeNode {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.listeners = {}; this.style = {};
    this.hidden = false; this.disabled = false; this.className = ''; this.value = ''; this.type = ''; this.ownText = '';
    this.parentNode = null; this.id = ''; this.selectionStart = null; this.selectionEnd = null;
    this.selectionHistory = [];
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) };
  }
  get textContent() { return this.ownText + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.children = []; this.ownText = String(v); }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  removeChild(c) {
    const idx = this.children.indexOf(c);
    if (idx >= 0) { this.children.splice(idx, 1); c.parentNode = null; }
    return c;
  }
  contains(target) {
    let cur = target;
    while (cur) { if (cur === this) return true; cur = cur.parentNode; }
    return false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  focus() { global.document.activeElement = this; }
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; this.selectionHistory.push([start, end]); }
  fire(type, extra = {}) {
    if (this.disabled) return;
    for (const fn of this.listeners[type] || []) fn({ target: this, key: '', preventDefault() {}, ...extra });
  }
}

const nodesById = {};
const docListeners = {};
const ensureNode = (id) => {
  if (!nodesById[id]) {
    const n = new FakeNode('div');
    n.id = id;
    n.attrs.id = id;
    nodesById[id] = n;
  }
  return nodesById[id];
};
// Wire tab-3 containers inside plug-workspace so workspace.contains(activeElement) mirrors the real DOM!
const ws = ensureNode('plug-workspace');
for (const childId of [
  'plug-subview-tabs', 'plug-history-drawer', 'plug-target-meta',
  'plug-view-models', 'plug-models-grid',
  'plug-view-lanes', 'plug-lane-status-tabs', 'plug-lane-plane-tabs', 'plug-lanes-grid',
  'plug-view-ratings', 'plug-task-tabs', 'plug-rating-query', 'plug-ratings-list',
  'plug-diff-drawer', 'diff-routing-list', 'diff-lanes-list', 'btn-save-routing', 'btn-save-lanes',
  'backup-list-routing', 'backup-list-lanes', 'btn-rollback-routing', 'btn-rollback-lanes',
  'plug-save-bar', 'btn-plug-history', 'btn-plug-reload', 'btn-plug-toggle-diff', 'btn-plug-reset', 'btn-plug-save-all'
]) {
  ws.appendChild(ensureNode(childId));
}

global.document = {
  readyState: 'complete',
  hidden: false,
  activeElement: null,
  documentElement: new FakeNode('html'),
  addEventListener: (type, fn) => { (docListeners[type] = docListeners[type] || []).push(fn); },
  dispatchKey: (key) => { for (const fn of docListeners.keydown || []) fn({ key, preventDefault() {} }); },
  getElementById: (id) => ensureNode(id),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
global.window = {
  location: { search: '' },
  localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }),
  setInterval: () => 1,
  clearInterval() {}
};

const clone = (v) => JSON.parse(JSON.stringify(v));
const rating = (id, model, priority, effort, taskType = 'implement') => ({
  id, source: 'fixture', task_type: taskType, agent: 'agent-a', family: 'fam-a', group: 'group-a', model, priority, effort
});
const lane = (id, status) => ({ id, status, toggleable: true, agent: 'agent-a', placement: 'local', entry: 'entry-a' });
const server = {
  routing: { revision: 1, ratings: [rating('r-a', 'model-a', 5, 'high', 'implement'), rating('r-b', 'model-b', 3, 'medium', 'review')], disabled: [] },
  lanes: { revision: 1, lanes: [lane('lane-a', 'live'), lane('lane-b', 'stopped')] },
  hangNextSnapshot: false,
  nextSaveStatus: 200,
  nextSaveDoc: null,
  snapshotCount: 0,
  snapshotDoc: {
    schema_version: 1, generated_at: '2026-12-30T12:00:00Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
    summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 1, workro_24h_runs: 2, anomalies_count: 0 },
    planes: [], anomalies: [], mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
    routing: {
      active_runs: [],
      recent_runs: [{
        run_id: 'run-refused-1', repo: 'org/app-alpha', risk: 'normal', phase: 'gate', status: 'refused',
        reason: 'policy denied', wave: 1, age_s: 30, nodes: 1, rework_rounds: 0, placements: ['local'], agents: ['codex'], models: ['model-a']
      }]
    },
    sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
  }
};
const sha = (t) => `${t}-sha-${server[t].revision}`;
const version = (t) => ({ revision: server[t].revision, sha256: sha(t), etag: `"${sha(t)}"` });
const reply = (status, doc) => ({ ok: status >= 200 && status < 300, status, json: async () => clone(doc) });

global.fetch = async (url, init = {}) => {
  if (url.startsWith('/api/snapshot')) {
    server.snapshotCount += 1;
    if (server.hangNextSnapshot) {
      server.hangNextSnapshot = false;
      return new Promise((_resolve, reject) => {
        assert.ok(init.signal, 'fetchSnapshot must pass AbortController signal');
        const onAbort = () => { const e = new Error('aborted'); e.name = 'AbortError'; reject(e); };
        if (init.signal.aborted) onAbort();
        else init.signal.addEventListener('abort', onAbort);
      });
    }
    return reply(200, server.snapshotDoc);
  }
  if (url === '/api/health') return reply(200, { ok: true, routing_config_api: true });
  if (url === '/api/routing-config/catalog') return reply(503, { error: 'catalog_unavailable' });
  if (url === '/api/routing-config') {
    return reply(200, {
      ok: true, csrf_token: 'csrf-ux', targets: { routing: version('routing'), lanes: version('lanes') },
      ratings: server.routing.ratings, disabled_models: server.routing.disabled, lanes: server.lanes.lanes,
      task_types: ['implement', 'review'], efforts: ['low', 'medium', 'high', 'xhigh'], core_disabled_models: [],
      backups: { routing: ['routing-backup-1'], lanes: ['lanes-backup-1'] }
    });
  }
  if (url === '/api/routing-config/save') {
    const status = server.nextSaveStatus;
    const doc = server.nextSaveDoc || { ok: true, revision: server.routing.revision + 1, backup: 'routing-backup-2' };
    if (status === 200) server.routing.revision += 1;
    return reply(status, doc);
  }
  return reply(404, {});
};

const settle = async (n = 6) => { for (let i = 0; i < n; i += 1) await new Promise((r) => setImmediate(r)); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const byId = (id) => document.getElementById(id);
const walk = (node, pred) => { if (pred(node)) return node; for (const c of node.children) { const hit = walk(c, pred); if (hit) return hit; } return null; };
const byFocusKey = (key) => walk(ws, (n) => n.getAttribute('data-focus-key') === key);
"""


class LiveBoardUxContractAndContrastTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.inspector = parse_html(cls.html)
        cls.css = "\n".join(cls.inspector.styles)
        cls.scripts = extract_non_json_scripts(cls.html)
        cls.js_all = "\n".join(cls.scripts)
        cls.node_bin = shutil.which("node")

    def test_wcag_aa_contrast_ratios_dark_and_light_modes(self) -> None:
        # Ensure low-contrast opacity hacks were removed from disabled states.
        for selector, bad_opacity in (
            (r"\.btn:disabled\s*\{[^}]*\}", r"opacity\s*:\s*0\.48"),
            (r"\.plane-card\.is-disabled\s*\{[^}]*\}", r"opacity\s*:\s*0\.62"),
            (r"\.rating-card\.is-model-off\s*\{[^}]*\}", r"opacity\s*:\s*0\.78"),
            (r"\.switch-btn:disabled[^{]*\{[^}]*\}", r"opacity\s*:\s*0\.55"),
        ):
            m = re.search(selector, self.css)
            self.assertIsNotNone(m, selector)
            self.assertIsNone(re.search(bad_opacity, m.group(0)), (selector, m.group(0)))

        # .btn-danger:hover must use --danger-hover-text rather than hardcoded #ffffff.
        danger_hover = re.search(r"\.btn-danger:hover:not\(:disabled\)\s*\{[^}]*\}", self.css)
        self.assertIsNotNone(danger_hover)
        self.assertIn("var(--danger-hover-text)", danger_hover.group(0))

        # Check exact WCAG AA >= 4.5:1 contrast ratios across BOTH dark and light themes!
        for theme in ("dark", "light"):
            tv = _parse_theme_vars(self.css, theme)
            for req in ("--danger-hover-text", "--bg-disabled", "--text-disabled", "--border-disabled"):
                self.assertIn(req, tv, (theme, req))

            # 1. .btn-danger:hover
            r_danger = _contrast_ratio(tv["--danger-hover-text"], tv["--status-err"])
            self.assertGreaterEqual(r_danger, 4.5, f"{theme} .btn-danger:hover ratio={r_danger:.2f}")

            # 2. .btn:disabled and .switch-btn:disabled
            r_btn_dis = _contrast_ratio(tv["--text-disabled"], tv["--bg-disabled"])
            self.assertGreaterEqual(r_btn_dis, 4.5, f"{theme} .btn:disabled ratio={r_btn_dis:.2f}")

            # 3. .plane-card.is-disabled and .rating-card.is-model-off text & pills on --bg-disabled
            for token_name in ("--text-muted", "--text-secondary", "--text-primary"):
                r_txt = _contrast_ratio(tv[token_name], tv["--bg-disabled"])
                self.assertGreaterEqual(r_txt, 4.5, f"{theme} {token_name} on --bg-disabled ratio={r_txt:.2f}")

            for fg_tok, bg_tok in (
                ("--status-muted", "--status-muted-bg"),
                ("--status-err", "--status-err-bg"),
                ("--status-info", "--status-info-bg"),
                ("--status-ok", "--status-ok-bg"),
            ):
                eff_bg = _blend_rgba_over_hex(tv[bg_tok], tv["--bg-disabled"])
                r_pill = _contrast_ratio(tv[fg_tok], eff_bg)
                self.assertGreaterEqual(r_pill, 4.5, f"{theme} {fg_tok} pill on disabled card ratio={r_pill:.2f}")

    def test_static_contracts_abort_refused_errors_focus_and_banner(self) -> None:
        self.assertIn("SNAPSHOT_TIMEOUT_MS", self.js_all)
        self.assertIn("AbortController", self.js_all)
        self.assertIn("refused: 'err'", self.js_all)
        self.assertIn("capturePlugFocus", self.js_all)
        self.assertIn("restorePlugFocus", self.js_all)
        self.assertIn("data-focus-key", self.js_all)
        self.assertIn("btn-plug-feedback-dismiss", self.html)
        self.assertIn("Escape", self.js_all)
        for code in EXPECTED_NEW_ERROR_CODES:
            self.assertIn(f"{code}:", self.js_all, f"missing ERROR_CODE_LABELS entry for {code}")

    def test_runtime_focus_timeout_refused_errors_and_banner_in_node(self) -> None:
        self.assertIsNotNone(self.node_bin, "node is required to execute UI runtime verification")
        scenario = r"""
(async () => {
  await settle();

  // 1. Verify all 12 new backend ERROR_CODE_LABELS exist and have non-empty strings.
  const requiredCodes = [
    'lock_busy', 'commit_failed', 'stage_unavailable', 'backup_invalid',
    'unknown_routing_key', 'unknown_lane', 'invalid_payload', 'request_timeout',
    'payload_too_large', 'origin_mismatch', 'cross_site_forbidden', 'live_config_invalid'
  ];
  for (const code of requiredCodes) {
    assert.strictEqual(typeof window.AroBoardCore.ERROR_CODE_LABELS[code], 'string', `missing ${code}`);
    assert.ok(window.AroBoardCore.ERROR_CODE_LABELS[code].length > 0, `empty ${code}`);
  }

  // 2. Verify refused run renders with pill-err on Tab 2.
  byId('tab-routing').fire('click');
  await settle();
  const refusedPill = walk(byId('recent-runs-grid'), (n) => n.textContent === 'refused' && n.className.includes('pill-'));
  assert.ok(refusedPill, 'expected refused run status pill');
  assert.ok(refusedPill.className.includes('pill-err'), `expected pill-err, got ${refusedPill.className}`);

  // 3. Verify AbortController timeout unwedges snapState.inFlight and next refresh succeeds.
  window.AroBoardCore.SNAPSHOT_TIMEOUT_MS = 40;
  server.hangNextSnapshot = true;
  const countBefore = server.snapshotCount;
  byId('btn-refresh').fire('click');
  await sleep(90);
  await settle();
  assert.strictEqual(server.snapshotCount, countBefore + 1);
  assert.strictEqual(byId('offline-banner').hidden, false);
  assert.ok(byId('offline-detail').textContent.includes('超时'), byId('offline-detail').textContent);
  // Next refresh must NOT be blocked by a stuck inFlight flag.
  byId('btn-refresh').fire('click');
  await settle();
  assert.strictEqual(server.snapshotCount, countBefore + 2);
  assert.strictEqual(byId('offline-banner').hidden, true);

  // 4. Switch to Tab 3 and verify keyboard focus preservation across full DOM rebuilds.
  byId('tab-plug').fire('click');
  await settle();

  // 4a. Switch to ratings sub-view and verify priority stepper rebuild preserves focus
  byFocusKey('subview:ratings').fire('click');
  await settle();
  const prioBefore = byFocusKey('rating:r-a:prio-down');
  assert.ok(prioBefore, 'missing priority stepper focus key');
  prioBefore.focus();
  prioBefore.fire('click');
  await settle();
  const prioAfter = byFocusKey('rating:r-a:prio-down');
  assert.notStrictEqual(prioAfter, prioBefore, 'expected DOM rebuild');
  assert.strictEqual(document.activeElement, prioAfter, 'focus must stay on rebuilt priority stepper');

  // 4b. Effort tap pill rebuild preserves focus
  const effBefore = byFocusKey('rating:r-a:effort:xhigh');
  assert.ok(effBefore);
  effBefore.focus();
  effBefore.fire('click');
  await settle();
  const effAfter = byFocusKey('rating:r-a:effort:xhigh');
  assert.notStrictEqual(effAfter, effBefore);
  assert.strictEqual(document.activeElement, effAfter, 'focus must stay on rebuilt effort pill');

  // 4c. Model switch rebuild preserves focus
  byFocusKey('subview:models').fire('click');
  await settle();
  const modBefore = byFocusKey('model-switch:model-b');
  assert.ok(modBefore);
  modBefore.focus();
  modBefore.fire('click');
  await settle();
  const modAfter = byFocusKey('model-switch:model-b');
  assert.notStrictEqual(modAfter, modBefore);
  assert.strictEqual(document.activeElement, modAfter, 'focus must stay on rebuilt model switch');

  // 4d. Lane switch rebuild preserves focus
  byFocusKey('subview:lanes').fire('click');
  await settle();
  const laneBefore = byFocusKey('lane-switch:lane-a');
  assert.ok(laneBefore);
  laneBefore.focus();
  laneBefore.fire('click');
  await settle();
  const laneAfter = byFocusKey('lane-switch:lane-a');
  assert.notStrictEqual(laneAfter, laneBefore);
  assert.strictEqual(document.activeElement, laneAfter, 'focus must stay on rebuilt lane switch');

  // 4e. Task-type filter button preserves focus
  byFocusKey('subview:ratings').fire('click');
  await settle();
  const taskBefore = byFocusKey('task-tab:review');
  assert.ok(taskBefore);
  taskBefore.focus();
  taskBefore.fire('click');
  await settle();
  const taskAfter = byFocusKey('task-tab:review');
  assert.notStrictEqual(taskAfter, taskBefore);
  assert.strictEqual(document.activeElement, taskAfter, 'focus must stay on rebuilt task-tab button');

  // 4f. Focus outside plug-workspace is never stolen by renderPlugWorkspace
  const externalBtn = byId('btn-refresh');
  externalBtn.focus();
  byFocusKey('lane-switch:lane-a').fire('click');
  await settle();
  assert.strictEqual(document.activeElement, externalBtn, 'external focus must not be stolen');

  // 5. Feedback banner ARIA roles (role="status" for warn/ok, role="alert" for err) + dismiss button & Escape.
  const fb = byId('plug-feedback-banner');
  server.nextSaveStatus = 409;
  server.nextSaveDoc = { code: 'version_conflict', error: 'version_conflict', message: 'stale' };
  byId('btn-save-routing').fire('click');
  await settle();
  assert.strictEqual(fb.hidden, false);
  assert.strictEqual(fb.getAttribute('role'), 'status', 'warn banner must use role=status');
  byId('btn-plug-feedback-dismiss').fire('click');
  await settle();
  assert.strictEqual(fb.hidden, true, 'dismiss button must hide feedback banner');

  server.nextSaveStatus = 422;
  server.nextSaveDoc = { code: 'unknown_routing_key', error: 'unknown_routing_key', message: 'bad key' };
  byId('btn-save-routing').fire('click');
  await settle();
  assert.strictEqual(fb.hidden, false);
  assert.strictEqual(fb.getAttribute('role'), 'alert', 'error banner must use role=alert');
  assert.ok(byId('plug-feedback-detail').textContent.includes('routing.json 包含未知顶层字段'));
  document.dispatchKey('Escape');
  await settle();
  assert.strictEqual(fb.hidden, true, 'Escape must dismiss feedback banner');

  server.nextSaveStatus = 200;
  server.nextSaveDoc = { ok: true, revision: 2, backup: 'routing-backup-2' };
  byId('btn-save-routing').fire('click');
  await settle();
  assert.strictEqual(fb.hidden, false);
  assert.strictEqual(fb.getAttribute('role'), 'status', 'ok banner must use role=status');
})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
"""
        probe = NODE_UX_HARNESS + "\n" + self.js_all + "\n" + scenario
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "ux_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run(
                [self.node_bin, str(tmp_js)],
                capture_output=True,
                text=True,
                timeout=60,
                cwd=real_dir,
                env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
