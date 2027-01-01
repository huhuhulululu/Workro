"""Item 614 tests: Tap-first & visual hierarchy overhaul for Tab 1 (#panel-mainline) and Tab 2 (#panel-routing)."""

from __future__ import annotations

from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

INDEX_HTML = Path(__file__).resolve().parents[1] / "scripts" / "live-board" / "index.html"


class _HtmlScanner(HTMLParser):
    """Self-contained HTML scanner (no cross-test imports)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.selects: list[dict[str, str]] = []
        self.scripts: list[str] = []
        self.styles: list[str] = []
        self.mainline_direct_ids: list[str] = []
        self._script_buf: list[str] | None = None
        self._style_buf: list[str] | None = None
        self._mainline_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t == "select":
            self.selects.append(amap)
        if t == "script" and amap.get("type", "").strip().lower() != "application/json":
            self._script_buf = []
        elif t == "style":
            self._style_buf = []

        if self._mainline_depth == 0 and amap.get("id") == "panel-mainline":
            self._mainline_depth = 1
        elif self._mainline_depth > 0:
            if self._mainline_depth == 1 and amap.get("id"):
                self.mainline_direct_ids.append(amap["id"])
            if t not in ("input", "br", "hr", "img", "meta", "link"):
                self._mainline_depth += 1

    def handle_data(self, data: str) -> None:
        if self._script_buf is not None:
            self._script_buf.append(data)
        if self._style_buf is not None:
            self._style_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script" and self._script_buf is not None:
            self.scripts.append("".join(self._script_buf))
            self._script_buf = None
        elif t == "style" and self._style_buf is not None:
            self.styles.append("".join(self._style_buf))
            self._style_buf = None
        if self._mainline_depth > 0 and t not in ("input", "br", "hr", "img", "meta", "link"):
            self._mainline_depth -= 1


def _srgb_linear(ch: int) -> float:
    c = ch / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _luminance(hex_color: str) -> float:
    hx = hex_color.strip().lstrip("#")
    if len(hx) == 3:
        hx = "".join(c * 2 for c in hx)
    return 0.2126 * _srgb_linear(int(hx[0:2], 16)) + 0.7152 * _srgb_linear(int(hx[2:4], 16)) + 0.0722 * _srgb_linear(int(hx[4:6], 16))


def _contrast(fg: str, bg: str) -> float:
    l1, l2 = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _blend(rgba_str: str, bg_hex: str) -> str:
    m = re.fullmatch(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)", rgba_str.strip())
    assert m is not None, f"unexpected color: {rgba_str!r}"
    fr, fg, fb, a = int(m.group(1)), int(m.group(2)), int(m.group(3)), float(m.group(4))
    bh = bg_hex.strip().lstrip("#")
    br, bg, bb = int(bh[0:2], 16), int(bh[2:4], 16), int(bh[4:6], 16)
    return f"#{round(fr * a + br * (1 - a)):02x}{round(fg * a + bg * (1 - a)):02x}{round(fb * a + bb * (1 - a)):02x}"


def _theme_vars(css: str, theme: str) -> dict[str, str]:
    m = re.search(rf'\[data-theme="{theme}"\]\s*\{{(.*?)\}}', css, re.DOTALL)
    assert m is not None, f"missing theme block {theme}"
    return {k: v.strip() for k, v in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", m.group(1))}


NODE_I614_HARNESS = r"""
const assert = require('assert');

class FakeNode {
  constructor(tag) {
    this.tagName = tag.toLowerCase();
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.className = '';
    this.value = '';
    this.type = '';
    this.ownText = '';
    this.parentNode = null;
    this.id = '';
    this.scrollCalls = 0;
    const classes = new Set();
    this.classList = { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) };
  }
  get textContent() { return this.ownText + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.children = []; this.ownText = String(v); }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  removeChild(c) { const idx = this.children.indexOf(c); if (idx >= 0) { this.children.splice(idx, 1); c.parentNode = null; } return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  scrollIntoView() { this.scrollCalls += 1; }
  focus() { global.document.activeElement = this; }
  fire(type, extra = {}) {
    if (this.disabled) return;
    for (const fn of this.listeners[type] || []) fn({ target: this, key: '', preventDefault() {}, stopPropagation() {}, ...extra });
  }
}

const nodesById = {};
const ensureNode = (id) => {
  if (!nodesById[id]) {
    const n = new FakeNode('div');
    n.id = id;
    n.attrs.id = id;
    nodesById[id] = n;
  }
  return nodesById[id];
};

let pollCb = null;
global.document = {
  readyState: 'complete',
  hidden: false,
  activeElement: null,
  documentElement: new FakeNode('html'),
  addEventListener() {},
  getElementById: (id) => ensureNode(id),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
global.window = {
  location: { search: '' },
  localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }),
  setInterval: (fn) => { pollCb = fn; return 1; },
  clearInterval: () => { pollCb = null; }
};

let snapSeq = 0;
let buildSnapshot = () => ({});
global.fetch = async (url) => {
  if (url.startsWith('/api/snapshot')) {
    snapSeq += 1;
    return { ok: true, status: 200, json: async () => buildSnapshot(snapSeq) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const settle = async (n = 8) => { for (let i = 0; i < n; i += 1) await new Promise((r) => setImmediate(r)); };
const byId = (id) => document.getElementById(id);
const walkAll = (node, pred, out = []) => {
  if (pred(node)) out.push(node);
  for (const c of node.children || []) walkAll(c, pred, out);
  return out;
};
"""


class MainlineAndRoutingTapFirstUxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.scanner = _HtmlScanner()
        cls.scanner.feed(cls.html)
        cls.scanner.close()
        cls.css = "\n".join(cls.scanner.styles)
        cls.js_all = "\n".join(cls.scanner.scripts)
        cls.node_bin = shutil.which("node")

    def _run_node(self, setup_and_assertions: str) -> None:
        self.assertIsNotNone(self.node_bin, "node is required to run UI runtime tests")
        probe = (
            NODE_I614_HARNESS
            + "\n"
            + setup_and_assertions.split("// __RUN_AFTER_LOAD__")[0]
            + "\n"
            + self.js_all
            + "\n(async () => {\n  await settle();\n"
            + setup_and_assertions.split("// __RUN_AFTER_LOAD__")[1]
            + "\n})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });\n"
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "i614_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run([self.node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_static_zero_selects_vertical_hierarchy_line_budget_and_contrast(self) -> None:
        lines = self.html.splitlines()
        self.assertGreaterEqual(len(lines), 1500)
        self.assertLessEqual(len(lines), 2200, f"index.html exceeded 2200 lines: {len(lines)}")
        self.assertEqual(self.scanner.selects, [], f"zero <select> allowed in page, found: {self.scanner.selects}")
        self.assertNotIn("fillSelect", self.js_all)
        self.assertEqual(
            self.scanner.mainline_direct_ids,
            ["kpi-strip", "needs-section", "planes-section", "anomalies-section", "groups-section"],
        )

        # Verify WCAG AA >= 4.5:1 contrast for Tab 1 & Tab 2 tokens/states in BOTH dark and light themes.
        for theme in ("dark", "light"):
            tv = _theme_vars(self.css, theme)
            # KPI hover surface & editorial Needs You card (--bg-surface-alt)
            for fg in ("--text-primary", "--text-secondary", "--text-muted", "--accent", "--status-err", "--status-warn"):
                ratio = _contrast(tv[fg], tv["--bg-surface-alt"])
                self.assertGreaterEqual(ratio, 4.5, f"{theme} {fg} on --bg-surface-alt ratio={ratio:.2f}")
            # Active pill-tab / subview-btn ([aria-pressed="true"])
            self.assertGreaterEqual(_contrast(tv["--accent-text"], tv["--accent"]), 4.5, f"{theme} pressed pill")
            # Active chip-toggle ([aria-pressed="true"] / [aria-expanded="true"]) on --accent-soft over --bg-surface
            chip_bg = _blend(tv["--accent-soft"], tv["--bg-surface"])
            self.assertGreaterEqual(_contrast(tv["--accent"], chip_bg), 4.5, f"{theme} active chip-toggle")
            # Run ID chip on --bg-elevated
            self.assertGreaterEqual(_contrast(tv["--text-secondary"], tv["--bg-elevated"]), 4.5, f"{theme} run-id-chip")
            self.assertGreaterEqual(_contrast(tv["--text-primary"], tv["--bg-elevated"]), 4.5, f"{theme} run-id-chip:hover")
            # Reason alert strip & inline expand link on blended warn/err bg over --bg-surface-alt
            for bg_tok in ("--status-warn-bg", "--status-err-bg"):
                reason_bg = _blend(tv[bg_tok], tv["--bg-surface-alt"])
                self.assertGreaterEqual(_contrast(tv["--text-primary"], reason_bg), 4.5, f"{theme} reason text on {bg_tok}")
                self.assertGreaterEqual(_contrast(tv["--accent"], reason_bg), 4.5, f"{theme} reason toggle on {bg_tok}")

    def test_tab1_kpi_command_strip_needs_you_planes_sorting_and_anomalies(self) -> None:
        self._run_node(r"""
let emptyNeeds = false;
buildSnapshot = (seq) => ({
  schema_version: 1, generated_at: `2026-12-31T10:00:0${seq}Z`, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: emptyNeeds ? 0 : 1, in_progress_items: 2, waiting_items: 3, planned_items: 1, workro_active_runs: 1, workro_24h_runs: 2, anomalies_count: 5 },
  planes: [
    { id: 'vm_pro', label: '专业虚拟机', placements: ['vm_pro'], inflight: 0, cap: 0, heavy_inflight: 0, heavy_cap: 0, full: false, heavy_full: false, status: 'disabled', seats: [], mode: 'cloud', live_lanes: 0, uncapped: false },
    { id: 'claude_cloud', label: 'Claude 云端', placements: ['claude_cloud'], inflight: 0, cap: null, heavy_inflight: 0, heavy_cap: 0, full: false, heavy_full: false, status: 'idle', seats: [], mode: 'cloud', live_lanes: 1, uncapped: true },
    { id: 'local', label: '本机', placements: ['local'], inflight: 1, cap: 3, heavy_inflight: 1, heavy_cap: 1, full: false, heavy_full: true, status: 'busy', seats: [{ node: 'n1', kind: 'heavy', age_s: 60 }], mode: 'host', live_lanes: 1, uncapped: false },
    { id: 'vm_free', label: '免费虚拟机', placements: ['vm_free'], inflight: 2, cap: 2, heavy_inflight: 0, heavy_cap: 0, full: true, heavy_full: false, status: 'full', seats: [{ node: 'n2', kind: 'light', age_s: 30 }], mode: 'cloud', live_lanes: 1, uncapped: false }
  ],
  anomalies: [
    { kind: 'stale_waiting', severity: 'warn', subject: '101', detail: 'item has been waiting for over a day', age_s: 90000 },
    { kind: 'stale_waiting', severity: 'warn', subject: '102', detail: 'item has been waiting for over a day', age_s: 120000 },
    { kind: 'needs_you_overdue', severity: 'error', subject: '103', detail: 'item has needed a person for hours', age_s: 18000 },
    { kind: 'rework_churn', severity: 'warn', subject: 'run-churn', detail: '4 rejected rounds', age_s: 3600 },
    { kind: 'stale_waiting', severity: 'warn', subject: '104', detail: 'custom raw diagnostic text', age_s: 100000 }
  ],
  mainline: {
    bots_queried: 2, bots_failed: [],
    needs_you: emptyNeeds ? [] : [
      { id: '103', bot: 'bot-a', repo: 'org/app-alpha', title: '确认发布计划', status: 'needs_you', bucket: 'needs_you', age_s: 18000, pr_url: 'https://github.com/org/app-alpha/pull/5' }
    ],
    groups: [
      {
        bot: 'bot-a', repo: 'org/app-alpha', remote: false, ok: true,
        in_progress: [{ id: '1', title: '进行中1', status: 'in_progress', age_s: 60 }, { id: '2', title: '进行中2', status: 'in_progress', age_s: 120 }],
        waiting: [{ id: '3', title: '等待1', status: 'waiting', age_s: 300 }, { id: '4', title: '等待2', status: 'waiting', age_s: 400 }, { id: '5', title: '等待3', status: 'waiting', age_s: 500 }],
        planned: [{ id: '6', title: '计划1', status: 'planned', age_s: 600 }]
      },
      { bot: 'bot-empty', repo: 'org/app-beta', remote: true, ok: true, in_progress: [], waiting: [], planned: [] }
    ]
  },
  routing: {
    active_runs: [{ run_id: 'run-act-123456', repo: 'org/app-alpha', risk: 'normal', phase: 'drive', status: 'running', reason: '', wave: 1, age_s: 40, nodes: 2, rework_rounds: 0, placements: ['local'], agents: ['codex'], models: ['gpt-5'] }],
    recent_runs: [{ run_id: 'run-rec-123456', repo: 'org/app-beta', risk: 'small', phase: 'ship', status: 'done', reason: '', wave: 1, age_s: 400, nodes: 1, rework_rounds: 0, placements: ['claude_cloud'], agents: ['claude'], models: ['claude-opus'] }]
  },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
});
// __RUN_AFTER_LOAD__
  // 1. KPI command strip renders 7 interactive buttons.
  const kpis = byId('kpi-strip').children;
  assert.strictEqual(kpis.length, 7);
  assert.ok(kpis.every((k) => k.tagName === 'button'));

  // 2. Needs You card omits redundant "状态：needs_you" and renders title/PR.
  const needsCard = byId('needs-grid').children[0];
  assert.strictEqual(needsCard.className, 'needs-card');
  assert.ok(needsCard.textContent.includes('确认发布计划'));
  assert.ok(!needsCard.textContent.includes('状态：needs_you'));

  // 3. Planes visually sorted: active/busy/full first (local, vm_free), then idle (claude_cloud), then disabled (vm_pro).
  const planeCards = byId('planes-grid').children;
  assert.deepStrictEqual(planeCards.map((c) => c.children[0].children[0].textContent), ['本机', '免费虚拟机', 'Claude 云端', '专业虚拟机']);
  assert.strictEqual(planeCards[0].className, 'plane-card');
  assert.strictEqual(planeCards[1].className, 'plane-card');
  assert.strictEqual(planeCards[2].className, 'plane-card is-idle');
  assert.strictEqual(planeCards[3].className, 'plane-card is-disabled');

  // 4. Anomalies: error sorted first, then descending age_s; collapsed to 3 by default; Chinese translations applied.
  const anomalyChildren = byId('anomalies-list').children;
  const anomalyRows = anomalyChildren.filter((n) => n.className.includes('anomaly-row'));
  assert.strictEqual(anomalyRows.length, 3, 'anomalies must default-collapse to 3 rows');
  assert.ok(anomalyRows[0].className.includes('is-error'), 'error severity must sort first');
  assert.ok(anomalyRows[0].textContent.includes('待你处理事项已超时等待数小时'), anomalyRows[0].textContent);
  assert.ok(anomalyRows[1].textContent.includes('102') && anomalyRows[1].textContent.includes('事项已等待超过 24 小时'), anomalyRows[1].textContent);
  assert.ok(anomalyRows[2].textContent.includes('104') && anomalyRows[2].textContent.includes('custom raw diagnostic text'), anomalyRows[2].textContent);

  // Filter pills present with counts and tap-filterable.
  const aFilterBtns = byId('anomalies-filters').children;
  assert.strictEqual(aFilterBtns[0].textContent, '全部 (5)');
  const reworkPill = aFilterBtns.find((b) => b.getAttribute('data-val') === 'rework_churn');
  assert.ok(reworkPill && reworkPill.textContent.includes('返工抖动 (1)'));
  reworkPill.fire('click');
  await settle();
  const rwRows = byId('anomalies-list').children.filter((n) => n.className.includes('anomaly-row'));
  assert.strictEqual(rwRows.length, 1);
  assert.ok(rwRows[0].textContent.includes('已返工 4 轮'), rwRows[0].textContent);
  aFilterBtns[0].fire('click');
  await settle();

  // KPI click on 异常数 expands anomalies and scrolls to #anomalies-section.
  const anomaliesKpi = kpis.find((b) => b.getAttribute('data-kpi-action') === 'anomalies');
  anomaliesKpi.fire('click');
  await settle();
  assert.strictEqual(byId('anomalies-list').children.filter((n) => n.className.includes('anomaly-row')).length, 5);
  assert.ok(byId('anomalies-section').scrollCalls >= 1);

  // KPI click on 待你处理 scrolls to #needs-section.
  kpis.find((b) => b.getAttribute('data-kpi-action') === 'needs').fire('click');
  assert.ok(byId('needs-section').scrollCalls >= 1);

  // KPI click on 进行中事项 sets bucket to in_progress and scrolls to #groups-section.
  kpis.find((b) => b.getAttribute('data-kpi-action') === 'in_progress').fire('click');
  await settle();
  const progBucketBtn = byId('filter-mainline-bucket').children.find((b) => b.getAttribute('data-val') === 'in_progress');
  assert.strictEqual(progBucketBtn.getAttribute('aria-pressed'), 'true');
  assert.ok(byId('groups-section').scrollCalls >= 1);

  // Empty Needs You renders sleek single-line compact OK strip.
  emptyNeeds = true;
  pollCb();
  await settle();
  assert.strictEqual(byId('needs-grid').className, 'needs-grid is-empty');
  assert.strictEqual(byId('needs-grid').children[0].className, 'needs-ok-strip');

  // KPI clicks on 活跃 Run / 24h Run switch to Tab 2 with exact scope and hide the other section.
  byId('kpi-strip').children.find((b) => b.getAttribute('data-kpi-action') === 'active_runs').fire('click');
  await settle();
  assert.strictEqual(byId('panel-routing').hidden, false);
  assert.strictEqual(byId('active-runs-section').hidden, false);
  assert.strictEqual(byId('recent-runs-section').hidden, true);

  byId('tab-mainline').fire('click');
  await settle();
  byId('kpi-strip').children.find((b) => b.getAttribute('data-kpi-action') === 'recent_runs').fire('click');
  await settle();
  assert.strictEqual(byId('panel-routing').hidden, false);
  assert.strictEqual(byId('active-runs-section').hidden, true);
  assert.strictEqual(byId('recent-runs-section').hidden, false);
""")

    def test_tab1_mainline_groups_pill_reuse_empty_bot_toggle_and_collapse_persistence(self) -> None:
        self._run_node(r"""
buildSnapshot = (seq) => ({
  schema_version: 1, generated_at: `2026-12-31T11:00:0${seq}Z`, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: 0, in_progress_items: 2, waiting_items: 3, planned_items: 2, workro_active_runs: 0, workro_24h_runs: 0, anomalies_count: 0 },
  planes: [], anomalies: [],
  mainline: {
    bots_queried: 2, bots_failed: [], needs_you: [],
    groups: [
      {
        bot: 'bot-a', repo: 'org/app-alpha', remote: false, ok: true,
        in_progress: [{ id: '1', title: 'P1', status: 'in_progress', age_s: 10 }, { id: '2', title: 'P2', status: 'in_progress', age_s: 20 }],
        waiting: [{ id: '3', title: 'W1', status: 'waiting', age_s: 30 }, { id: '4', title: 'W2', status: 'waiting', age_s: 40 }, { id: '5', title: 'W3', status: 'waiting', age_s: 50 }],
        planned: [{ id: '6', title: 'L1', status: 'planned', age_s: 60 }, { id: '7', title: 'L2', status: 'planned', age_s: 70 }]
      },
      { bot: 'bot-empty', repo: 'org/app-beta', remote: true, ok: true, in_progress: [], waiting: [], planned: [] }
    ]
  },
  routing: { active_runs: [], recent_runs: [] },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
});
// __RUN_AFTER_LOAD__
  // Zero <select> in runtime DOM for bot/bucket filters; bot pills show counts.
  const botBtns = byId('filter-mainline-bot').children;
  assert.strictEqual(botBtns.length, 3);
  assert.ok(botBtns.every((b) => b.tagName === 'button' && b.className.includes('pill-tab')));
  assert.strictEqual(botBtns[0].textContent, '全部 (7)');
  assert.strictEqual(botBtns[1].textContent, 'bot-a (7)');
  assert.strictEqual(botBtns[2].textContent, 'bot-empty (0)');

  // Bucket pills show live counts.
  const bucketBtns = byId('filter-mainline-bucket').children;
  assert.deepStrictEqual(bucketBtns.map((b) => b.textContent), ['全部 (7)', '进行中 (2)', '等待中 (3)', '计划中 (2)']);

  // Empty bot is hidden by default!
  assert.strictEqual(byId('groups-grid').children.length, 1);
  assert.strictEqual(byId('groups-grid').children[0].getAttribute('data-bot'), 'bot-a');

  // Bot group with 7 items defaults to showing top 5 items + expand button "展开其余 2 条".
  const itemRowsBefore = walkAll(byId('groups-grid').children[0], (n) => n.className === 'item-row');
  assert.strictEqual(itemRowsBefore.length, 5);
  const expandBtn = walkAll(byId('groups-grid').children[0], (n) => n.getAttribute('data-bot-expand') === 'bot-a')[0];
  assert.ok(expandBtn && expandBtn.textContent === '展开其余 2 条');
  assert.strictEqual(expandBtn.getAttribute('aria-expanded'), 'false');

  // Expand bot-a -> shows all 7 items, and state persists across 5s snapshot poll!
  expandBtn.fire('click');
  await settle();
  assert.strictEqual(walkAll(byId('groups-grid').children[0], (n) => n.className === 'item-row').length, 7);

  const firstBotBtnRef = byId('filter-mainline-bot').children[0];
  const firstBucketBtnRef = byId('filter-mainline-bucket').children[0];
  pollCb();
  await settle();
  assert.strictEqual(byId('filter-mainline-bot').children[0], firstBotBtnRef, 'bot pill button must be reused in place');
  assert.strictEqual(byId('filter-mainline-bucket').children[0], firstBucketBtnRef, 'bucket pill button must be reused in place');
  assert.strictEqual(walkAll(byId('groups-grid').children[0], (n) => n.className === 'item-row').length, 7, 'expanded bot state must survive 5s poll');

  // Toggling 显示空 Bot reveals bot-empty.
  byId('btn-toggle-empty-bots').fire('click');
  await settle();
  assert.strictEqual(byId('groups-grid').children.length, 2);
  assert.strictEqual(byId('btn-toggle-empty-bots').textContent, '隐藏空 Bot');
""")

    def test_tab2_routing_tap_filters_run_cards_clipboard_reason_clamp_and_recent_cap(self) -> None:
        self._run_node(r"""
const copied = [];
const longReason = 'policy_denied: ' + 'detail-segment-'.repeat(12);
const makeRecent = (i) => ({
  run_id: `run-recent-${String(i).padStart(2, '0')}-abcdef`,
  repo: i % 3 === 0 ? 'org/app-beta' : 'org/app-alpha',
  risk: i === 1 ? 'high' : 'small',
  phase: i === 1 ? 'gate' : 'ship',
  status: i === 1 ? 'refused' : (i === 2 ? 'failed' : 'done'),
  reason: i === 1 ? longReason : '',
  wave: 2,
  age_s: 300 + i * 60,
  nodes: i + 1,
  rework_rounds: i === 2 ? 2 : 0,
  placements: i === 1 ? ['local', 'agy-local', 'agy_cloud'] : ['claude_cloud'],
  agents: ['codex', 'agy'],
  models: ['gpt-5', 'gpt-5', 'gemini-pro'],
  pr_number: i === 1 ? 42 : null,
  pr_url: i === 1 ? 'https://github.com/org/app-alpha/pull/42' : null,
  last_event: 'receipt'
});
buildSnapshot = (seq) => ({
  schema_version: 1, generated_at: `2026-12-31T12:00:0${seq}Z`, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 1, workro_24h_runs: 12, anomalies_count: 0 },
  planes: [
    { id: 'local', label: '本机', status: 'busy', inflight: 1, cap: 3 },
    { id: 'agy_cloud', label: 'AGY 云端', status: 'idle', inflight: 0, cap: 2 },
    { id: 'claude_cloud', label: 'Claude 云端', status: 'idle', inflight: 0, cap: null, mode: 'cloud', uncapped: true },
    { id: 'vm_pro', label: '专业虚拟机', status: 'disabled', inflight: 0, cap: 0, mode: 'cloud' }
  ],
  anomalies: [],
  mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
  routing: {
    active_runs: [{
      run_id: 'run-active-99999999', repo: 'org/app-alpha', risk: 'normal', phase: 'drive', status: 'running',
      reason: '', wave: 1, age_s: 90, nodes: 3, rework_rounds: 0, placements: ['local', 'agy-local'],
      agents: ['codex'], models: ['gpt-5'], pr_number: 10, pr_url: 'https://github.com/org/app-alpha/pull/10', last_event: 'route'
    }],
    recent_runs: Array.from({ length: 12 }, (_, idx) => makeRecent(idx + 1))
  },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
});
// __RUN_AFTER_LOAD__
  byId('tab-routing').fire('click');
  await settle();

  // Zero <select> in runtime Tab 2 DOM.
  assert.strictEqual(walkAll(byId('panel-routing'), (n) => n.tagName === 'select').length, 0);

  // Scope tabs show exact counts (13 / 1 / 12).
  const scopeBtns = byId('filter-routing-scope').children;
  assert.strictEqual(scopeBtns.length, 3);
  assert.ok(scopeBtns[0].textContent.includes('全部运行') && scopeBtns[0].textContent.includes('13'));
  assert.ok(scopeBtns[1].textContent.includes('活跃中') && scopeBtns[1].textContent.includes('1'));
  assert.ok(scopeBtns[2].textContent.includes('24h 近期') && scopeBtns[2].textContent.includes('12'));

  // Plane chips show ONLY planes present in runs (local, agy_cloud, claude_cloud, agy-local), NOT unused vm_pro, with Chinese labels.
  const planeBtns = byId('filter-routing-plane').children;
  assert.ok(planeBtns.some((b) => b.textContent.includes('本机')));
  assert.ok(planeBtns.some((b) => b.textContent.includes('Claude 云端')));
  assert.ok(!planeBtns.some((b) => b.textContent.includes('专业虚拟机')), 'unused plane must not appear in routing plane chips');

  // Repo chips show short repo names sorted by count descending.
  const repoBtns = byId('filter-routing-repo').children;
  assert.strictEqual(repoBtns[0].textContent, '全部仓库');
  assert.ok(repoBtns[1].textContent.startsWith('app-alpha ('), repoBtns[1].textContent);
  assert.ok(repoBtns[2].textContent.startsWith('app-beta ('), repoBtns[2].textContent);

  // Reset button hidden when default; appears when filtered and resets all filters.
  assert.strictEqual(byId('btn-routing-reset').hidden, true);

  // Recent runs summary strip & default cap of 10 cards with expand button.
  assert.strictEqual(byId('recent-runs-summary').textContent, '完成 10 · 失败/拒绝 2 · 返工 1');
  assert.strictEqual(byId('recent-runs-grid').children.length, 10);
  const expandRecent = walkAll(byId('recent-runs-more'), (n) => n.getAttribute('data-action') === 'toggle-recent-runs')[0];
  assert.ok(expandRecent && expandRecent.textContent === '展开全部 12 条');
  expandRecent.fire('click');
  await settle();
  assert.strictEqual(byId('recent-runs-grid').children.length, 12);

  // Card 1 in recent runs is refused (run-recent-01-abcdef): verify accent stripe, exact status pill, phase badge, deduped models/planes, detail drawer & reason clamp!
  const card1 = byId('recent-runs-grid').children[0];
  assert.ok(card1.className.includes('is-status-err'), card1.className);
  const statusPill = walkAll(card1, (n) => n.className.includes('pill-err') && n.textContent === 'refused')[0];
  assert.ok(statusPill, 'exact refused status pill must be preserved');
  assert.ok(card1.textContent.includes('app-alpha') && card1.textContent.includes('门禁中') && card1.textContent.includes('高风险'));

  // Main face tags: deduplicated models ('gpt-5' once, 'gemini-pro' once) + human-readable planes ('本机', 'AGY 云端'), filtering out redundant 'agy-local' and hiding wave/agents/last_event!
  const tagsRow = walkAll(card1, (n) => n.className === 'run-tags')[0];
  const tagTexts = tagsRow.children.map((t) => t.textContent);
  assert.deepStrictEqual(tagTexts, ['gpt-5', 'gemini-pro', '本机', 'AGY 云端']);
  assert.ok(!card1.textContent.includes('last_event: receipt'), 'raw technical metadata must be hidden until detail expanded');

  // Tap 详情 drawer -> reveals raw metadata and persists across 5s snapshot poll!
  const detailBtn = walkAll(card1, (n) => n.getAttribute('data-run-detail') === 'run-recent-01-abcdef')[0];
  detailBtn.fire('click');
  await settle();
  const card1AfterDetail = byId('recent-runs-grid').children[0];
  assert.ok(card1AfterDetail.textContent.includes('run_id: run-recent-01-abcdef'));
  assert.ok(card1AfterDetail.textContent.includes('wave: 2'));
  assert.ok(card1AfterDetail.textContent.includes('last_event: receipt'));
  assert.ok(card1AfterDetail.textContent.includes('agents: codex, agy'));

  // Long reason (>100 chars) is clamped by default and toggles open via 展开全文.
  const reasonSpanBefore = walkAll(card1AfterDetail, (n) => n.className.includes('run-reason-text'))[0];
  assert.ok(reasonSpanBefore.className.includes('is-clamped'));
  const reasonBtn = walkAll(card1AfterDetail, (n) => n.getAttribute('data-reason-toggle') === 'run-recent-01-abcdef')[0];
  assert.strictEqual(reasonBtn.textContent, '展开全文');
  reasonBtn.fire('click');
  await settle();
  const card1AfterReason = byId('recent-runs-grid').children[0];
  assert.ok(!walkAll(card1AfterReason, (n) => n.className.includes('run-reason-text'))[0].className.includes('is-clamped'));

  // Clickable 8-char run_id chip: safe no-op without navigator.clipboard, and copies when clipboard exists.
  const idChip = walkAll(card1AfterReason, (n) => n.className === 'run-id-chip')[0];
  assert.strictEqual(idChip.textContent, 'run-rece');
  idChip.fire('click');
  assert.strictEqual(idChip.textContent, '已复制');
  Object.defineProperty(global, 'navigator', { value: { clipboard: { writeText: async (txt) => { copied.push(txt); } } }, configurable: true });
  idChip.fire('click');
  await settle();
  assert.deepStrictEqual(copied, ['run-recent-01-abcdef']);

  // State persistence across 5s snapshot poll: recent runs expansion + detail drawer + reason expansion all survive!
  pollCb();
  await settle();
  assert.strictEqual(byId('recent-runs-grid').children.length, 12);
  assert.ok(byId('recent-runs-grid').children[0].textContent.includes('wave: 2'));
  assert.ok(!walkAll(byId('recent-runs-grid').children[0], (n) => n.className.includes('run-reason-text'))[0].className.includes('is-clamped'));

  // Quick status filter: '失败·拒绝' shows 2 recent runs & 0 active runs; '有返工' shows 1 recent run.
  const errStatusBtn = byId('filter-routing-status').children.find((b) => b.getAttribute('data-val') === 'err');
  errStatusBtn.fire('click');
  await settle();
  assert.strictEqual(byId('btn-routing-reset').hidden, false);
  assert.strictEqual(byId('recent-runs-grid').children.length, 2);

  const reworkStatusBtn = byId('filter-routing-status').children.find((b) => b.getAttribute('data-val') === 'rework');
  reworkStatusBtn.fire('click');
  await settle();
  assert.strictEqual(byId('recent-runs-grid').children.length, 1);

  // Clicking 清空筛选 restores default state and hides reset button.
  byId('btn-routing-reset').fire('click');
  await settle();
  assert.strictEqual(byId('btn-routing-reset').hidden, true);
  assert.strictEqual(byId('recent-runs-grid').children.length, 12);
""")


if __name__ == "__main__":
    unittest.main()
