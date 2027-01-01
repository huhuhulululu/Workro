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
        self.inputs_by_id: dict[str, dict[str, str]] = {}
        self._script_buf: list[str] | None = None
        self._style_buf: list[str] | None = None
        self._mainline_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t == "select":
            self.selects.append(amap)
        if t == "input" and amap.get("id"):
            self.inputs_by_id[amap["id"]] = amap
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
  contains(target) { let cur = target; while (cur) { if (cur === this) return true; cur = cur.parentNode; } return false; }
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
for (const [panelId, childIds] of [
  ['panel-mainline', ['kpi-strip', 'needs-section', 'needs-grid', 'planes-section', 'planes-grid', 'anomalies-section', 'anomalies-filters', 'anomalies-list', 'groups-section', 'filter-mainline-bot', 'filter-mainline-bucket', 'filter-mainline-query', 'btn-toggle-empty-bots', 'groups-grid']],
  ['panel-routing', ['filter-routing-scope', 'filter-routing-query', 'btn-routing-reset', 'filter-routing-status', 'routing-repo-row', 'filter-routing-repo', 'routing-plane-row', 'filter-routing-plane', 'active-runs-section', 'active-runs-grid', 'recent-runs-section', 'recent-runs-summary', 'recent-runs-meta', 'recent-runs-grid', 'recent-runs-more']]
]) {
  const panel = ensureNode(panelId);
  for (const cid of childIds) panel.appendChild(ensureNode(cid));
}
ensureNode('btn-toggle-empty-bots').setAttribute('data-focus-key', 'ml:empty-bots');
ensureNode('btn-routing-reset').setAttribute('data-focus-key', 'rt:reset');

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
const assertZeroRuntimeSelects = () => {
  const found = [];
  const seen = new Set();
  const visit = (n) => {
    if (!n || seen.has(n)) return;
    seen.add(n);
    if (n.tagName === 'select') found.push(n.id || '(anonymous select)');
    for (const c of n.children || []) visit(c);
  };
  for (const root of Object.values(nodesById)) visit(root);
  assert.deepStrictEqual(found, [], `runtime DOM must contain zero <select> across all nodesById subtrees: ${found.join(', ')}`);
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

    def test_static_zero_selects_vertical_hierarchy_line_budget_css_and_contrast(self) -> None:
        lines = self.html.splitlines()
        self.assertGreaterEqual(len(lines), 1500)
        self.assertLessEqual(len(lines), 2200, f"index.html exceeded 2200 lines: {len(lines)}")
        self.assertEqual(self.scanner.selects, [], f"zero <select> allowed in page, found: {self.scanner.selects}")
        self.assertNotIn("fillSelect", self.js_all)
        self.assertEqual(
            self.scanner.mainline_direct_ids,
            ["kpi-strip", "needs-section", "planes-section", "anomalies-section", "groups-section"],
        )

        # V2: Separate labeled rows for Bot & Status in mainline groups
        self.assertIn('<span class="filter-group-label">Bot</span><div id="filter-mainline-bot"', self.html)
        self.assertIn('<span class="filter-group-label">状态</span><div id="filter-mainline-bucket"', self.html)

        # V3: Concise routing search placeholder & desktop min-width
        self.assertEqual(self.scanner.inputs_by_id["filter-routing-query"].get("placeholder"), "搜索 run_id / 模型 / 原因")
        input_search_css = re.search(r"\.input-search\s*\{([^}]*)\}", self.css)
        self.assertIsNotNone(input_search_css)
        self.assertIn("min-width: 220px", input_search_css.group(1))

        # P2: Long filter pill ellipsis protection for 390px mobile
        pill_tab_css = re.search(r"\.pill-tab\s*\{([^}]*)\}", self.css)
        self.assertIsNotNone(pill_tab_css)
        for decl in ("display: inline-block", "max-width: 100%", "overflow: hidden", "text-overflow: ellipsis"):
            self.assertIn(decl, pill_tab_css.group(1))

        # Verify WCAG AA >= 4.5:1 contrast for Tab 1 & Tab 2 tokens/states in BOTH dark and light themes.
        for theme in ("dark", "light"):
            tv = _theme_vars(self.css, theme)
            for fg in ("--text-primary", "--text-secondary", "--text-muted", "--accent", "--status-err", "--status-warn"):
                ratio = _contrast(tv[fg], tv["--bg-surface-alt"])
                self.assertGreaterEqual(ratio, 4.5, f"{theme} {fg} on --bg-surface-alt ratio={ratio:.2f}")
            self.assertGreaterEqual(_contrast(tv["--accent-text"], tv["--accent"]), 4.5, f"{theme} pressed pill")
            chip_bg = _blend(tv["--accent-soft"], tv["--bg-surface"])
            self.assertGreaterEqual(_contrast(tv["--accent"], chip_bg), 4.5, f"{theme} active chip-toggle")
            self.assertGreaterEqual(_contrast(tv["--text-secondary"], tv["--bg-elevated"]), 4.5, f"{theme} run-id-chip")
            self.assertGreaterEqual(_contrast(tv["--text-primary"], tv["--bg-elevated"]), 4.5, f"{theme} run-id-chip:hover")
            for bg_tok in ("--status-warn-bg", "--status-err-bg"):
                reason_bg = _blend(tv[bg_tok], tv["--bg-surface-alt"])
                self.assertGreaterEqual(_contrast(tv["--text-primary"], reason_bg), 4.5, f"{theme} reason text on {bg_tok}")
                self.assertGreaterEqual(_contrast(tv["--accent"], reason_bg), 4.5, f"{theme} reason toggle on {bg_tok}")

    def test_tab1_kpi_command_strip_filter_reset_needs_you_planes_and_anomalies(self) -> None:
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
    { kind: 'source_degraded', severity: 'warn', subject: 'limits', detail: 'timeout', age_s: 2000 },
    { kind: 404, severity: 'warn', subject: '104', detail: 'custom raw diagnostic text', age_s: 100000 }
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
  assertZeroRuntimeSelects();

  // 1. KPI command strip renders 7 interactive buttons with data-focus-key.
  const kpis = byId('kpi-strip').children;
  assert.strictEqual(kpis.length, 7);
  assert.ok(kpis.every((k) => k.tagName === 'button' && Boolean(k.getAttribute('data-focus-key'))));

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

  // 4. Anomalies: error sorted first, 4h overdue + source_degraded translations applied, non-string kind safe, collapsed to 3 by default.
  const anomalyRows = byId('anomalies-list').children.filter((n) => n.className.includes('anomaly-row'));
  assert.strictEqual(anomalyRows.length, 3);
  assert.ok(anomalyRows[0].className.includes('is-error'));
  assert.ok(anomalyRows[0].textContent.includes('待你处理事项已等待超过 4 小时'), anomalyRows[0].textContent);
  assert.ok(anomalyRows[1].textContent.includes('102') && anomalyRows[1].textContent.includes('事项已等待超过 24 小时'));
  assert.ok(anomalyRows[2].textContent.includes('104') && anomalyRows[2].textContent.includes('custom raw diagnostic text'));
  assert.strictEqual(window.AroBoardCore.translateAnomalyDetail('timeout'), '采集超时');
  assert.strictEqual(window.AroBoardCore.translateAnomalyDetail('failed'), '采集失败');
  assert.strictEqual(window.AroBoardCore.translateAnomalyDetail('unreadable'), '状态不可读');

  // 4b. Filtering anomalies to one category then clicking 异常数 KPI resets anomalyKind to 'all' and expands all!
  byId('anomalies-filters').children.find((b) => b.getAttribute('data-val') === 'source_degraded').fire('click');
  await settle();
  const degRows = byId('anomalies-list').children.filter((n) => n.className.includes('anomaly-row'));
  assert.strictEqual(degRows.length, 1);
  assert.ok(degRows[0].textContent.includes('采集超时'), degRows[0].textContent);
  kpis.find((b) => b.getAttribute('data-kpi-action') === 'anomalies').fire('click');
  await settle();
  assert.strictEqual(byId('anomalies-filters').children[0].getAttribute('aria-pressed'), 'true', '异常数 KPI must reset anomalyKind to all');
  assert.strictEqual(byId('anomalies-list').children.filter((n) => n.className.includes('anomaly-row')).length, 6, '异常数 KPI must expand all anomalies');
  assert.ok(byId('anomalies-section').scrollCalls >= 1);

  // 5. KPI click on 进行中事项 resets conflicting bot & search query filters!
  byId('filter-mainline-bot').children.find((b) => b.getAttribute('data-val') === 'bot-empty').fire('click');
  byId('filter-mainline-query').value = 'nonexistent-query';
  byId('filter-mainline-query').fire('input');
  await settle();
  assert.ok(byId('groups-grid').textContent.includes('没有匹配'));

  kpis.find((b) => b.getAttribute('data-kpi-action') === 'in_progress').fire('click');
  await settle();
  assert.strictEqual(byId('filter-mainline-bot').children[0].getAttribute('aria-pressed'), 'true', 'KPI bucket jump must reset bot filter to all');
  assert.strictEqual(byId('filter-mainline-query').value, '', 'KPI bucket jump must clear mainline query input');
  assert.strictEqual(byId('filter-mainline-bucket').children.find((b) => b.getAttribute('data-val') === 'in_progress').getAttribute('aria-pressed'), 'true');
  assert.ok(byId('groups-grid').textContent.includes('进行中1'));
  assert.ok(byId('groups-section').scrollCalls >= 1);

  // 6. KPI click on 活跃 Run / 24h Run resets conflicting Tab 2 filters (status, repo, plane, query)!
  byId('tab-routing').fire('click');
  await settle();
  byId('filter-routing-status').children.find((b) => b.getAttribute('data-val') === 'err').fire('click');
  byId('filter-routing-repo').children.find((b) => b.getAttribute('data-val') === 'org/app-beta').fire('click');
  byId('filter-routing-plane').children.find((b) => b.getAttribute('data-val') === 'claude_cloud').fire('click');
  byId('filter-routing-query').value = 'nope';
  byId('filter-routing-query').fire('input');
  await settle();
  assert.ok(byId('active-runs-grid').textContent.includes('暂无匹配的活跃 Run'));

  byId('tab-mainline').fire('click');
  await settle();
  byId('kpi-strip').children.find((b) => b.getAttribute('data-kpi-action') === 'active_runs').fire('click');
  await settle();
  assert.strictEqual(byId('panel-routing').hidden, false);
  assert.strictEqual(byId('active-runs-section').hidden, false);
  assert.strictEqual(byId('recent-runs-section').hidden, true);
  assert.strictEqual(byId('filter-routing-status').children[0].getAttribute('aria-pressed'), 'true', 'KPI routing jump must reset status to all');
  assert.strictEqual(byId('filter-routing-repo').children[0].getAttribute('aria-pressed'), 'true', 'KPI routing jump must reset repo to all');
  assert.strictEqual(byId('filter-routing-plane').children[0].getAttribute('aria-pressed'), 'true', 'KPI routing jump must reset plane to all');
  assert.strictEqual(byId('filter-routing-query').value, '', 'KPI routing jump must clear routing query');
  assert.ok(byId('active-runs-grid').textContent.includes('app-alpha'));

  // Empty Needs You renders sleek single-line compact OK strip.
  byId('tab-mainline').fire('click');
  emptyNeeds = true;
  pollCb();
  await settle();
  assert.strictEqual(byId('needs-grid').className, 'needs-grid is-empty');
  assert.strictEqual(byId('needs-grid').children[0].className, 'needs-ok-strip');
  assertZeroRuntimeSelects();
""")

    def test_focus_preservation_across_5s_polls_on_tab1_and_tab2(self) -> None:
        self._run_node(r"""
buildSnapshot = (seq) => ({
  schema_version: 1, generated_at: `2026-12-31T11:00:0${seq}Z`, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: 0, in_progress_items: 2, waiting_items: 3, planned_items: 2, workro_active_runs: 1, workro_24h_runs: 12, anomalies_count: 4 },
  planes: [{ id: 'local', label: '本机', status: 'busy', inflight: 1, cap: 3, mode: 'host', live_lanes: 1 }],
  anomalies: [
    { kind: 'stale_waiting', severity: 'warn', subject: 'a1', detail: 'item has been waiting for over a day', age_s: 90000 },
    { kind: 'stale_waiting', severity: 'warn', subject: 'a2', detail: 'item has been waiting for over a day', age_s: 95000 },
    { kind: 'stale_waiting', severity: 'warn', subject: 'a3', detail: 'item has been waiting for over a day', age_s: 96000 },
    { kind: 'stale_waiting', severity: 'warn', subject: 'a4', detail: 'item has been waiting for over a day', age_s: 97000 }
  ],
  mainline: {
    bots_queried: 2, bots_failed: [],
    needs_you: [
      { id: '90', bot: 'bot-a', repo: 'org/app-alpha', title: '确认发布', status: 'needs_you', age_s: 600, pr_url: 'https://github.com/org/app-alpha/pull/90' },
      { id: '90', bot: 'bot-b', repo: 'org/app-beta', title: '确认第二仓库', status: 'needs_you', age_s: 500, pr_url: 'https://github.com/org/app-beta/pull/90' }
    ],
    groups: [
      {
        bot: 'bot-a', repo: 'org/app-alpha', remote: false, ok: true,
        in_progress: [{ id: '1', title: 'P1', status: 'in_progress', age_s: 10, pr_url: 'https://github.com/org/app-alpha/pull/1' }, { id: '2', title: 'P2', status: 'in_progress', age_s: 20 }],
        waiting: [{ id: '3', title: 'W1', status: 'waiting', age_s: 30 }, { id: '4', title: 'W2', status: 'waiting', age_s: 40 }, { id: '5', title: 'W3', status: 'waiting', age_s: 50 }],
        planned: [{ id: '6', title: 'L1', status: 'planned', age_s: 60 }, { id: '7', title: 'L2', status: 'planned', age_s: 70 }]
      },
      { bot: 'bot-empty', repo: 'org/app-beta', remote: true, ok: true, in_progress: [], waiting: [], planned: [] }
    ]
  },
  routing: {
    active_runs: [{ run_id: 'run-act-11111111', repo: 'org/app-alpha', risk: 'normal', phase: 'drive', status: 'running', reason: '', wave: 1, age_s: 30, nodes: 1, rework_rounds: 0, placements: ['local'], agents: ['codex'], models: ['gpt-5'] }],
    recent_runs: Array.from({ length: 12 }, (_, idx) => ({
      run_id: `run-rec-${String(idx + 1).padStart(2, '0')}-abcdef`, repo: 'org/app-alpha', risk: 'small', phase: 'ship', status: 'done',
      reason: '', wave: 1, age_s: 200 + idx, nodes: 1, rework_rounds: 0, placements: ['local'], agents: ['codex'], models: ['gpt-5'],
      pr_number: idx === 0 ? 55 : null, pr_url: idx === 0 ? 'https://github.com/org/app-alpha/pull/55' : null
    }))
  },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
});
// __RUN_AFTER_LOAD__
  const findKey = (rootId, key) => walkAll(byId(rootId), (n) => n.getAttribute('data-focus-key') === key)[0] || null;

  // 1. Tab 1: KPI button focus survives 5s snapshot rebuild!
  const kpiBefore = findKey('kpi-strip', 'kpi:waiting');
  assert.ok(kpiBefore);
  kpiBefore.focus();
  pollCb();
  await settle();
  const kpiAfter = findKey('kpi-strip', 'kpi:waiting');
  assert.notStrictEqual(kpiAfter, kpiBefore, 'KPI DOM rebuilt on new snapshot');
  assert.strictEqual(document.activeElement, kpiAfter, 'KPI focus must be restored after 5s poll');

  // 2. Tab 1: anomaly expand & bot expand focus survive 5s poll; bot/bucket buttons are reused in place!
  const botExpandBefore = findKey('groups-grid', 'ml-expand:bot-a');
  const botBtnRef = byId('filter-mainline-bot').children[0];
  const bucketBtnRef = byId('filter-mainline-bucket').children[0];
  assert.ok(botExpandBefore);
  botExpandBefore.focus();
  pollCb();
  await settle();
  const botExpandAfter = findKey('groups-grid', 'ml-expand:bot-a');
  assert.strictEqual(document.activeElement, botExpandAfter, 'bot expand focus must survive 5s poll');
  assert.strictEqual(byId('filter-mainline-bot').children[0], botBtnRef, 'bot pill must be reused in place');
  assert.strictEqual(byId('filter-mainline-bucket').children[0], bucketBtnRef, 'bucket pill must be reused in place');

  // 2b. Tab 1: Needs You PR links (bot-scoped keys, no collision on same item id) & group item PR link focus survive 5s poll!
  for (const [rootId, key] of [['needs-grid', 'needs-pr:bot-a:90'], ['needs-grid', 'needs-pr:bot-b:90'], ['groups-grid', 'group-pr:bot-a:1']]) {
    const linkBefore = findKey(rootId, key);
    assert.ok(linkBefore, `missing PR link ${key}`);
    linkBefore.focus();
    pollCb();
    await settle();
    const linkAfter = findKey(rootId, key);
    assert.notStrictEqual(linkAfter, linkBefore);
    assert.strictEqual(document.activeElement, linkAfter, `PR link focus must survive 5s poll: ${key}`);
  }

  // 3. External focus (e.g. #btn-refresh) is NEVER stolen by 5s poll!
  const extBtn = byId('btn-refresh');
  extBtn.focus();
  pollCb();
  await settle();
  assert.strictEqual(document.activeElement, extBtn, 'external focus must not be stolen');

  // 4. Tab 2: run detail button, run PR link, and recent-expand button focus survive 5s poll!
  byId('tab-routing').fire('click');
  await settle();
  for (const [rootId, key] of [['recent-runs-grid', 'run:run-rec-01-abcdef:detail'], ['recent-runs-grid', 'run-pr:run-rec-01-abcdef'], ['recent-runs-more', 'rt:recent-expand']]) {
    const before = findKey(rootId, key);
    assert.ok(before, `missing focus control ${key}`);
    before.focus();
    pollCb();
    await settle();
    const after = findKey(rootId, key);
    assert.notStrictEqual(after, before);
    assert.strictEqual(document.activeElement, after, `Tab 2 focus must survive 5s poll: ${key}`);
  }
  assertZeroRuntimeSelects();
""")

    def test_tab2_clipboard_honesty_reason_clamp_recent_meta_and_malformed_snapshot_resilience(self) -> None:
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
  wave: 2, age_s: 300 + i * 60, nodes: i + 1, rework_rounds: i === 2 ? 2 : 0,
  placements: i === 1 ? ['local', 'agy-local', 'agy_cloud'] : ['claude_cloud'],
  agents: ['codex', 'agy'], models: ['gpt-5', 'gpt-5', 'gemini-pro'],
  pr_number: i === 1 ? 42 : null, pr_url: i === 1 ? 'https://github.com/org/app-alpha/pull/42' : null, last_event: 'receipt'
});
let frameMode = 'normal';
buildSnapshot = (seq) => {
  if (frameMode === 'throw_render') {
    const bad = {
      schema_version: 1, generated_at: '2026-12-31T12:59:59Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-bad',
      planes: [], anomalies: [], mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
      routing: { active_runs: [], recent_runs: [] }, sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
    };
    Object.defineProperty(bad, 'summary', { get() { throw new Error('boom-summary'); }, enumerable: true });
    return bad;
  }
  const activeRuns = [{
    run_id: 'run-active-99999999', repo: 'org/app-alpha', risk: 'normal', phase: 'drive', status: 'running',
    reason: '', wave: 1, age_s: 90, nodes: 3, rework_rounds: 0, placements: ['local', 'agy-local'],
    agents: ['codex'], models: ['gpt-5'], pr_number: 10, pr_url: 'https://github.com/org/app-alpha/pull/10', last_event: 'route'
  }];
  if (frameMode === 'malformed_run') {
    activeRuns.push({
      run_id: 'run-malformed-1', repo: 12345, risk: 'normal', phase: 'drive', status: 'running',
      reason: { nested: true }, wave: 1, age_s: 15, nodes: 1, rework_rounds: 0,
      placements: 'not-an-array', agents: 99, models: { bad: 1 }
    });
  }
  return {
    schema_version: 1, generated_at: `2026-12-31T12:00:0${seq}Z`, cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
    summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: activeRuns.length, workro_24h_runs: 12, anomalies_count: 0 },
    planes: [
      { id: 'local', label: '本机', status: 'busy', inflight: 1, cap: 3 },
      { id: 'agy_cloud', label: 'AGY 云端', status: 'idle', inflight: 0, cap: 2 },
      { id: 'claude_cloud', label: 'Claude 云端', status: 'idle', inflight: 0, cap: null, mode: 'cloud', uncapped: true },
      { id: 'vm_pro', label: '专业虚拟机', status: 'disabled', inflight: 0, cap: 0, mode: 'cloud' }
    ],
    anomalies: [], mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
    routing: { active_runs: activeRuns, recent_runs: Array.from({ length: 12 }, (_, idx) => makeRecent(idx + 1)) },
    sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
  };
};
// __RUN_AFTER_LOAD__
  byId('tab-routing').fire('click');
  await settle();
  assertZeroRuntimeSelects();

  // V3: Recent runs meta shows actual displayed count (10 / 12) when capped, and 12 / 12 when expanded!
  assert.strictEqual(byId('recent-runs-meta').textContent, '显示 10 / 12');
  assert.strictEqual(byId('recent-runs-summary').textContent, '完成 10 · 失败/拒绝 2 · 返工 1');
  assert.strictEqual(byId('recent-runs-grid').children.length, 10);
  walkAll(byId('recent-runs-more'), (n) => n.getAttribute('data-action') === 'toggle-recent-runs')[0].fire('click');
  await settle();
  assert.strictEqual(byId('recent-runs-grid').children.length, 12);
  assert.strictEqual(byId('recent-runs-meta').textContent, '显示 12 / 12');

  // Card 1: accent stripe, exact refused pill, deduped models/planes, detail drawer & reason clamp.
  const card1 = byId('recent-runs-grid').children[0];
  assert.ok(card1.className.includes('is-status-err'));
  assert.ok(walkAll(card1, (n) => n.className.includes('pill-err') && n.textContent === 'refused')[0]);
  assert.deepStrictEqual(walkAll(card1, (n) => n.className === 'run-tags')[0].children.map((t) => t.textContent), ['gpt-5', 'gemini-pro', '本机', 'AGY 云端']);

  // P1 Clipboard copy honesty:
  // (a) Missing navigator.clipboard -> NEVER shows '已复制', shows '复制失败'.
  const idChip = walkAll(card1, (n) => n.className === 'run-id-chip')[0];
  assert.strictEqual(idChip.textContent, 'run-rece');
  Object.defineProperty(global, 'navigator', { value: {}, configurable: true });
  idChip.fire('click');
  await settle();
  assert.notStrictEqual(idChip.textContent, '已复制', 'missing clipboard must NEVER show 已复制');
  assert.strictEqual(idChip.textContent, '复制失败');

  // (b) Rejecting clipboard.writeText -> NEVER shows '已复制', shows '复制失败'.
  Object.defineProperty(global, 'navigator', { value: { clipboard: { writeText: async () => { throw new Error('denied'); } } }, configurable: true });
  idChip.fire('click');
  await settle();
  assert.notStrictEqual(idChip.textContent, '已复制', 'rejected clipboard must NEVER show 已复制');
  assert.strictEqual(idChip.textContent, '复制失败');

  // (c) Resolving clipboard.writeText -> shows '已复制' and writes full run_id.
  Object.defineProperty(global, 'navigator', { value: { clipboard: { writeText: async (txt) => { copied.push(txt); } } }, configurable: true });
  idChip.fire('click');
  await settle();
  assert.strictEqual(idChip.textContent, '已复制');
  assert.deepStrictEqual(copied, ['run-recent-01-abcdef']);

  // P1 Malformed routing run fields never crash render or search filtering!
  frameMode = 'malformed_run';
  pollCb();
  await settle();
  assert.strictEqual(byId('offline-banner').hidden, true);
  assert.strictEqual(byId('active-runs-grid').children.length, 2);
  byId('filter-routing-query').value = 'run-malformed-1';
  byId('filter-routing-query').fire('input');
  await settle();
  assert.strictEqual(byId('active-runs-grid').children.length, 1);
  byId('btn-routing-reset').fire('click');
  await settle();

  // P1 lastGoodSnapshot promotion order: a snapshot throwing during render keeps previous lastGoodSnapshot intact!
  const goodUpdatedFooter = byId('footer-updated').textContent;
  assert.ok(goodUpdatedFooter.includes('2026-12-31T12:00:02Z'), goodUpdatedFooter);
  frameMode = 'throw_render';
  pollCb();
  await settle();
  assert.strictEqual(byId('offline-banner').hidden, false, 'render throw must display offline/error banner');
  assert.ok(byId('offline-detail').textContent.includes('渲染快照失败'), byId('offline-detail').textContent);
  assert.strictEqual(byId('host-badge').textContent, 'HOST host-local', 'lastGoodSnapshot must stay host-local, never promoted to host-bad');
  assert.strictEqual(byId('footer-updated').textContent, goodUpdatedFooter, 'footer must keep previous lastGoodSnapshot timestamp');

  // Recovery on next valid poll clears error banner cleanly.
  frameMode = 'normal';
  pollCb();
  await settle();
  assert.strictEqual(byId('offline-banner').hidden, true);
  assertZeroRuntimeSelects();
""")


if __name__ == "__main__":
    unittest.main()
