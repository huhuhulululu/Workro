"""Item 603 tests: Tap-first overhaul of Tab 3 (#panel-plug) — zero dropdowns/number inputs, 3 sub-views, unified save."""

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


class _NonJsonScriptExtractor(HTMLParser):
    """Extract inline non-JSON <script> blocks without importing other test modules."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._buf: list[str] | None = None
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            if attr_map.get("type", "").strip().lower() != "application/json":
                self._buf = []

    def handle_data(self, data: str) -> None:
        if self._buf is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._buf is not None:
            self.scripts.append("".join(self._buf))
            self._buf = None


def extract_non_json_scripts(html_text: str) -> list[str]:
    parser = _NonJsonScriptExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.scripts


class _PanelPlugTagCollector(HTMLParser):
    """Collect all HTML tags inside <section id="panel-plug">."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._depth = 0
        self.tags: list[tuple[str, dict[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if self._depth == 0 and attr_map.get("id") == "panel-plug":
            self._depth = 1
            return
        if self._depth > 0:
            self.tags.append((tag.lower(), attr_map))
            if tag.lower() not in ("input", "br", "hr", "img", "meta", "link"):
                self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._depth > 0 and tag.lower() not in ("input", "br", "hr", "img", "meta", "link"):
            self._depth -= 1


NODE_I603_HARNESS = r"""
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
  fire(type, extra = {}) {
    if (this.disabled) return;
    for (const fn of this.listeners[type] || []) {
      fn({ target: this, key: '', preventDefault() {}, stopPropagation() {}, ...extra });
    }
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
const ws = ensureNode('plug-workspace');
for (const childId of [
  'plug-subview-tabs', 'plug-history-drawer', 'plug-target-meta',
  'plug-view-models', 'plug-models-grid',
  'plug-view-lanes', 'plug-lane-status-tabs', 'plug-lane-plane-tabs', 'plug-lanes-grid',
  'plug-view-ratings', 'plug-task-tabs', 'plug-rating-query', 'plug-ratings-list',
  'plug-diff-drawer', 'diff-routing-list', 'diff-lanes-list', 'btn-save-routing', 'btn-save-lanes',
  'backup-list-routing', 'backup-list-lanes', 'btn-rollback-routing', 'btn-rollback-lanes',
  'plug-save-bar', 'plug-save-summary', 'plug-save-conflicts',
  'btn-plug-history', 'btn-plug-reload', 'btn-plug-toggle-diff', 'btn-plug-reset', 'btn-plug-save-all'
]) {
  ws.appendChild(ensureNode(childId));
}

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
  setInterval: () => 1,
  clearInterval() {}
};

const clone = (v) => JSON.parse(JSON.stringify(v));
const server = {
  routing: {
    revision: 1,
    ratings: [
      { id: 'r-imp-1', source: 's1', task_type: 'implement', agent: 'codex', family: 'openai', group: 'g1', model: 'gpt-5', priority: 2, effort: 'high', launch_model: 'gpt-5-launch' },
      { id: 'r-imp-0', source: 's1', task_type: 'implement', agent: 'agy', family: 'google', group: 'g2', model: 'gemini-pro', priority: 0, effort: { small: 'low', normal: 'medium', high: 'high' } },
      { id: 'r-rev-1', source: 's2', task_type: 'review', agent: 'claude', family: 'anthropic', group: 'g3', model: 'claude-opus', priority: 1, effort: 'medium' },
      { id: 'r-diag-1', source: 's3', task_type: 'diagnose', agent: 'agy', family: 'google', group: 'g2', model: 'gemini-pro', priority: 0, effort: 'high' }
    ],
    disabled: [{ model: 'auto', source: 'core' }, { model: 'fast', source: 'core' }]
  },
  lanes: {
    revision: 1,
    lanes: [
      { id: 'cloud-1', status: 'live', toggleable: true, agent: 'claude', placement: 'claude_cloud', entry: '/opt/cloud.sh', account_lane: 'acct-1', priority: 1 },
      { id: 'remote-1', status: 'stopped', toggleable: true, agent: 'codex', placement: 'remote-a', entry: '/opt/remote.sh', account_lane: 'acct-2', priority: 2 },
      { id: 'vm-1', status: 'live', toggleable: true, agent: 'grok', placement: 'vm_free', entry: '/opt/vm.sh', priority: 3 },
      { id: 'local-1', status: 'forbidden', toggleable: false, toggle_block_reason: 'lane_forbidden_locked', agent: 'agy', placement: 'local', entry: '/opt/local.sh' }
    ]
  },
  catalog: [
    { model: 'gemini-pro', vendor: 'google', positioning: 'Fast balanced model' },
    { model: 'catalog-unused', vendor: 'other', positioning: 'Unused catalog item' }
  ],
  failNextTarget: null,
  failNextStatus: 422,
  failNextCode: 'doctor_rejected',
  posts: []
};
const sha = (t) => `${t}-sha-${server[t].revision}`;
const version = (t) => ({ revision: server[t].revision, sha256: sha(t), etag: `"${sha(t)}"` });
const reply = (status, doc) => ({ ok: status >= 200 && status < 300, status, json: async () => clone(doc) });

global.fetch = async (url, init = {}) => {
  if (url.startsWith('/api/snapshot')) {
    return reply(200, {
      schema_version: 1, generated_at: '2026-12-31T10:00:00Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
      summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 0, workro_24h_runs: 0, anomalies_count: 0 },
      planes: [], anomalies: [], mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
      routing: { active_runs: [], recent_runs: [] }, sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
    });
  }
  if (url === '/api/health') return reply(200, { ok: true, routing_config_api: true });
  if (url === '/api/routing-config/catalog') return reply(200, { ok: true, models: server.catalog });
  if (url === '/api/routing-config') {
    return reply(200, {
      ok: true, csrf_token: 'csrf-603',
      targets: { routing: version('routing'), lanes: version('lanes') },
      ratings: server.routing.ratings,
      disabled_models: server.routing.disabled,
      lanes: server.lanes.lanes,
      task_types: ['implement', 'review', 'diagnose'],
      efforts: ['low', 'medium', 'high', 'xhigh'],
      core_disabled_models: ['auto', 'fast'],
      agent_placement_bans: [{ agent: 'agy', placement: 'vm_free', source: 'policy' }],
      backups: { routing: ['routing-bak-2', 'routing-bak-1'], lanes: ['lanes-bak-2', 'lanes-bak-1'] },
      latest_backups: { routing: 'routing-bak-2', lanes: 'lanes-bak-2' }
    });
  }
  if (url === '/api/routing-config/save' || url === '/api/routing-config/rollback') {
    const body = JSON.parse(init.body || '{}');
    const t = body.target;
    const headers = init.headers || {};
    server.posts.push({ url, body, ifMatch: headers['If-Match'], csrf: headers['X-Live-Board-CSRF'] });
    if (server.failNextTarget === t) {
      server.failNextTarget = null;
      return reply(server.failNextStatus, { code: server.failNextCode, error: server.failNextCode, message: 'rejected by test' });
    }
    if (url.endsWith('/save') && t === 'routing') {
      server.routing.ratings = body.ratings;
      server.routing.disabled = body.disabled_models;
    }
    if (url.endsWith('/save') && t === 'lanes') {
      for (const [id, st] of Object.entries(body.lane_status)) {
        const lane = server.lanes.lanes.find((l) => l.id === id);
        if (lane) lane.status = st;
      }
    }
    server[t].revision += 1;
    return reply(200, { ok: true, revision: server[t].revision, backup: `${t}-bak-new` });
  }
  return reply(404, {});
};

const settle = async (n = 8) => { for (let i = 0; i < n; i += 1) await new Promise((r) => setImmediate(r)); };
const byId = (id) => document.getElementById(id);
const walkAll = (node, pred, out = []) => {
  if (pred(node)) out.push(node);
  for (const c of node.children || []) walkAll(c, pred, out);
  return out;
};
const byFocusKey = (key) => walkAll(ws, (n) => n.getAttribute('data-focus-key') === key)[0] || null;
"""


class Tab3PlugTapFirstUxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.js_all = "\n".join(extract_non_json_scripts(cls.html))
        cls.node_bin = shutil.which("node")

    def _run_node(self, body: str) -> None:
        self.assertIsNotNone(self.node_bin, "node is required to execute UI runtime verification")
        probe = (
            NODE_I603_HARNESS + "\n" + self.js_all
            + "\n(async () => {\n  await settle();\n  byId('tab-plug').fire('click');\n  await settle();\n"
            + body
            + "\n})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });\n"
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "i603_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run([self.node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_static_panel_plug_has_zero_selects_and_zero_number_inputs(self) -> None:
        collector = _PanelPlugTagCollector()
        collector.feed(self.html)
        collector.close()
        self.assertTrue(len(collector.tags) > 0, "failed to parse #panel-plug")
        selects = [attrs for tag, attrs in collector.tags if tag == "select"]
        num_inputs = [attrs for tag, attrs in collector.tags if tag == "input" and attrs.get("type") == "number"]
        self.assertEqual(selects, [], f"found forbidden <select> in #panel-plug: {selects}")
        self.assertEqual(num_inputs, [], f"found forbidden <input type=number> in #panel-plug: {num_inputs}")

    def test_static_hover_excludes_pressed_pills_and_sticky_clip_enabled(self) -> None:
        style_match = re.search(r"<style>(.*?)</style>", self.html, re.DOTALL)
        self.assertIsNotNone(style_match, "missing <style> block in index.html")
        css = style_match.group(1)

        html_body = re.search(r"html,\s*body\s*\{([^}]*)\}", css)
        self.assertIsNotNone(html_body, "missing html, body rule")
        self.assertIn("overflow-x: clip", html_body.group(1))
        self.assertNotIn("overflow-x: hidden", html_body.group(1))

        models_grid = re.search(r"\.models-grid\s*\{([^}]*)\}", css)
        self.assertIsNotNone(models_grid, "missing .models-grid rule")
        self.assertIn("minmax(280px, 1fr)", models_grid.group(1))

        for cls in (".effort-pill", ".pill-tab", ".backup-chip", ".subview-btn"):
            # Every non-pressed :hover selector on these pill buttons must exclude [aria-pressed="true"].
            bare_hovers = re.findall(rf"{re.escape(cls)}:hover(?![^{{,]*:not\(\[aria-pressed=\"true\"\]\))", css)
            self.assertEqual(bare_hovers, [], f"found unguarded :hover rule on {cls}: {bare_hovers}")
            self.assertIn(f'{cls}[aria-pressed="true"]:hover:not(:disabled)', css)

    def test_default_models_subview_hides_extra_models_and_drawer_until_expanded(self) -> None:
        self._run_node(r"""
  // Default subview is models; lanes, ratings, history drawer, diff drawer, save bar all hidden.
  assert.strictEqual(byId('plug-view-models').hidden, false);
  assert.strictEqual(byId('plug-view-lanes').hidden, true);
  assert.strictEqual(byId('plug-view-ratings').hidden, true);
  assert.strictEqual(byId('plug-history-drawer').hidden, true);
  assert.strictEqual(byId('plug-diff-drawer').hidden, true);
  assert.strictEqual(byId('plug-save-bar').hidden, true);

  // Subview count badges reflect active models (3), live/total lanes (2/4), ratings (4).
  assert.ok(byFocusKey('subview:models').textContent.includes('3'), byFocusKey('subview:models').textContent);
  assert.ok(byFocusKey('subview:lanes').textContent.includes('2/4'), byFocusKey('subview:lanes').textContent);
  assert.ok(byFocusKey('subview:ratings').textContent.includes('4'), byFocusKey('subview:ratings').textContent);

  // Primary grid contains ONLY active rating models (gpt-5, gemini-pro, claude-opus).
  const primaryGrid = walkAll(byId('plug-models-grid'), (n) => n.id === 'plug-models-primary')[0];
  assert.ok(primaryGrid, 'missing #plug-models-primary');
  const primaryText = primaryGrid.textContent;
  for (const m of ['gpt-5', 'gemini-pro', 'claude-opus']) assert.ok(primaryText.includes(m), primaryText);
  assert.ok(primaryText.includes('google · 实现/诊断'), primaryText);
  for (const extraM of ['auto', 'fast', 'catalog-unused']) assert.ok(!primaryText.includes(extraM), `extra model leaked into primary: ${extraM}`);

  // Extra models & bans container is collapsed by default and expands on tap.
  const extraBox = walkAll(byId('plug-models-grid'), (n) => n.id === 'plug-models-extra')[0];
  assert.ok(extraBox, 'missing #plug-models-extra');
  assert.strictEqual(extraBox.hidden, true);
  assert.ok(extraBox.textContent.includes('auto'));
  assert.ok(extraBox.textContent.includes('catalog-unused'));
  assert.ok(extraBox.textContent.includes('agy !@ vm_free'));

  byFocusKey('models:toggle-extra').fire('click');
  await settle();
  const extraBoxAfter = walkAll(byId('plug-models-grid'), (n) => n.id === 'plug-models-extra')[0];
  assert.strictEqual(extraBoxAfter.hidden, false);
  assert.strictEqual(byFocusKey('model-switch:auto').disabled, true);
""")

    def test_lanes_default_live_filter_plane_pills_grouping_and_details(self) -> None:
        self._run_node(r"""
  byFocusKey('subview:lanes').fire('click');
  await settle();
  assert.strictEqual(byId('plug-view-lanes').hidden, false);
  assert.strictEqual(byId('plug-view-models').hidden, true);

  // Default status filter is live -> shows cloud-1 and vm-1, hides stopped remote-1 and forbidden local-1.
  assert.strictEqual(byFocusKey('lane-status:live').getAttribute('aria-pressed'), 'true');
  const gridText = byId('plug-lanes-grid').textContent;
  assert.ok(gridText.includes('cloud-1') && gridText.includes('vm-1'), gridText);
  assert.ok(!gridText.includes('remote-1') && !gridText.includes('local-1'), gridText);
  // Developer entry path is hidden until detail chip is tapped.
  assert.ok(!gridText.includes('/opt/cloud.sh'), gridText);

  // Tap detail chip on cloud-1 -> reveals entry/acct/prio.
  byFocusKey('lane-detail:cloud-1').fire('click');
  await settle();
  assert.ok(byId('plug-lanes-grid').textContent.includes('/opt/cloud.sh'));
  assert.ok(byId('plug-lanes-grid').textContent.includes('acct-1'));

  // Tap status filter '全部' -> shows all 4 plane groups cleanly.
  byFocusKey('lane-status:all').fire('click');
  await settle();
  const groups = walkAll(byId('plug-lanes-grid'), (n) => Boolean(n.getAttribute('data-plane-group'))).map((n) => n.getAttribute('data-plane-group'));
  assert.deepStrictEqual(groups, ['cloud', 'remote', 'vm', 'local']);
  // Locked lane local-1 visibly shows lock reason and disabled switch.
  assert.strictEqual(byFocusKey('lane-switch:local-1').disabled, true);
  assert.ok(byId('plug-lanes-grid').textContent.includes('禁止态已锁定'));

  // Tap plane filter '远端' -> only remote-1 shown.
  byFocusKey('lane-plane:remote').fire('click');
  await settle();
  assert.ok(byId('plug-lanes-grid').textContent.includes('remote-1'));
  assert.ok(!byId('plug-lanes-grid').textContent.includes('cloud-1'));
""")

    def test_ratings_tap_first_steppers_effort_pills_zero_selects_and_focus(self) -> None:
        self._run_node(r"""
  byFocusKey('subview:ratings').fire('click');
  await settle();
  assert.strictEqual(byId('plug-view-ratings').hidden, false);

  // Default task type is first task type ('implement' -> '实现'), with '全部' LAST.
  const taskBtns = byId('plug-task-tabs').children;
  assert.strictEqual(taskBtns[0].textContent, '实现');
  assert.strictEqual(taskBtns[0].getAttribute('aria-pressed'), 'true');
  assert.strictEqual(taskBtns[taskBtns.length - 1].textContent, '全部');

  // Sorted by priority ascending: r-imp-0 (P0) before r-imp-1 (P2).
  const cards = byId('plug-ratings-list').children;
  assert.strictEqual(cards.length, 2);
  assert.ok(cards[0].textContent.includes('gemini-pro'));
  assert.ok(cards[1].textContent.includes('gpt-5'));

  // Clamping at 0: r-imp-0 priority up button is disabled.
  assert.strictEqual(byFocusKey('rating:r-imp-0:prio-up').disabled, true);

  // Tap ↓ on r-imp-1 (P2 -> P3) with focus preserved.
  const downBtn = byFocusKey('rating:r-imp-1:prio-down');
  downBtn.focus();
  downBtn.fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-1:prio-pick').textContent, 'P3');
  assert.strictEqual(document.activeElement, byFocusKey('rating:r-imp-1:prio-down'));

  // Quick-pick priority badge (P3 -> P1 in 1 tap).
  byFocusKey('rating:r-imp-1:prio-pick').fire('click');
  await settle();
  byFocusKey('rating:r-imp-1:prio-set:1').fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-1:prio-pick').textContent, 'P1');

  // Step P1 -> P0 via prio-up: prio-up becomes disabled, focus falls back seamlessly to prio-down!
  const upBtn = byFocusKey('rating:r-imp-1:prio-up');
  assert.strictEqual(upBtn.disabled, false);
  upBtn.focus();
  upBtn.fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-1:prio-pick').textContent, 'P0');
  assert.strictEqual(byFocusKey('rating:r-imp-1:prio-up').disabled, true);
  assert.strictEqual(document.activeElement, byFocusKey('rating:r-imp-1:prio-down'));

  // Step back P0 -> P1 via prio-down so subsequent assertions keep original ordering.
  byFocusKey('rating:r-imp-1:prio-down').fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-1:prio-pick').textContent, 'P1');

  // String effort tap pill (high -> xhigh) preserves focus.
  const xhighBtn = byFocusKey('rating:r-imp-1:effort:xhigh');
  xhighBtn.focus();
  xhighBtn.fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-1:effort:xhigh').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(document.activeElement, byFocusKey('rating:r-imp-1:effort:xhigh'));

  // Risk-map effort tap pill on r-imp-0 (small: low -> high) works with zero <select>.
  byFocusKey('rating:r-imp-0:effort:small:high').fire('click');
  await settle();
  assert.strictEqual(byFocusKey('rating:r-imp-0:effort:small:high').getAttribute('aria-pressed'), 'true');

  // Expand 详情 on r-imp-1 and switch effort mode via tap pill.
  byFocusKey('rating:r-imp-1:detail').fire('click');
  await settle();
  assert.ok(byId('plug-ratings-list').textContent.includes('gpt-5-launch'));
  byFocusKey('rating:r-imp-1:effort-mode:risk_map').fire('click');
  await settle();
  assert.ok(byFocusKey('rating:r-imp-1:effort:normal:xhigh'));

  // Open history & diff drawers too and verify ZERO <select> or <input type="number"> anywhere in plug-workspace!
  byId('btn-plug-history').fire('click');
  byId('btn-plug-toggle-diff').fire('click');
  await settle();
  const badSelects = walkAll(ws, (n) => n.tagName === 'select');
  const badNumbers = walkAll(ws, (n) => n.tagName === 'input' && n.type === 'number');
  assert.deepStrictEqual(badSelects, [], 'runtime DOM in #plug-workspace must have ZERO <select>');
  assert.deepStrictEqual(badNumbers, [], 'runtime DOM in #plug-workspace must have ZERO <input type=number>');
""")

    def test_unified_save_bar_sequential_save_and_error_preservation(self) -> None:
        self._run_node(r"""
  // Dirty BOTH routing (model toggle) and lanes (lane toggle).
  byFocusKey('model-switch:claude-opus').fire('click');
  await settle();
  byFocusKey('subview:lanes').fire('click');
  await settle();
  byFocusKey('lane-switch:cloud-1').fire('click');
  await settle();

  assert.strictEqual(byId('plug-save-bar').hidden, false);
  assert.strictEqual(byId('plug-save-summary').textContent, '2 项改动待生效');

  // Case 1: routing fails with 422 -> stops immediately, lanes NOT posted, BOTH drafts preserved!
  server.failNextTarget = 'routing';
  server.failNextStatus = 422;
  server.failNextCode = 'doctor_rejected';
  byId('btn-plug-save-all').fire('click');
  await settle();
  assert.strictEqual(server.posts.length, 1);
  assert.strictEqual(server.posts[0].body.target, 'routing');
  assert.strictEqual(server.posts[0].csrf, 'csrf-603');
  assert.strictEqual(server.posts[0].ifMatch, '"routing-sha-1"');
  assert.strictEqual(byId('plug-save-bar').hidden, false);
  assert.strictEqual(byId('plug-save-summary').textContent, '2 项改动待生效');
  assert.ok(byId('plug-feedback-title').textContent.includes('422'));

  // Case 1b: routing fails with 409 -> stops immediately, lanes NOT posted, BOTH drafts preserved!
  server.failNextTarget = 'routing';
  server.failNextStatus = 409;
  server.failNextCode = 'version_conflict';
  byId('btn-plug-save-all').fire('click');
  await settle();
  assert.strictEqual(server.posts.length, 2);
  assert.strictEqual(server.posts[1].body.target, 'routing');
  assert.strictEqual(server.posts[1].csrf, 'csrf-603');
  assert.strictEqual(server.posts[1].ifMatch, '"routing-sha-1"');
  assert.strictEqual(server.routing.revision, 1);
  assert.strictEqual(server.lanes.revision, 1);
  assert.strictEqual(byId('plug-save-bar').hidden, false);
  assert.strictEqual(byId('plug-save-summary').textContent, '2 项改动待生效');
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));

  // Case 2: routing succeeds (200) -> lanes fails (409) -> routing saved, partial-failure feedback shown, lanes draft preserved!
  server.failNextTarget = 'lanes';
  server.failNextStatus = 409;
  server.failNextCode = 'version_conflict';
  byId('btn-plug-save-all').fire('click');
  await settle();
  assert.strictEqual(server.posts.length, 4);
  assert.strictEqual(server.posts[2].body.target, 'routing');
  assert.strictEqual(server.posts[2].csrf, 'csrf-603');
  assert.strictEqual(server.posts[2].ifMatch, '"routing-sha-1"');
  assert.strictEqual(server.posts[3].body.target, 'lanes');
  assert.strictEqual(server.posts[3].csrf, 'csrf-603');
  assert.strictEqual(server.posts[3].ifMatch, '"lanes-sha-1"');
  assert.strictEqual(server.routing.revision, 2);
  assert.strictEqual(server.lanes.revision, 1);
  assert.strictEqual(byId('plug-save-bar').hidden, false);
  assert.strictEqual(byId('plug-save-summary').textContent, '1 项改动待生效');
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));
  assert.ok(byId('plug-feedback-detail').textContent.includes('routing 已保存生效'), byId('plug-feedback-detail').textContent);
  assert.ok(byId('plug-feedback-detail').textContent.includes('lanes 未保存'), byId('plug-feedback-detail').textContent);
  assert.strictEqual(byId('btn-plug-feedback-reload').hidden, false);

  // Case 3: dirty routing again too, then save-all succeeds sequentially for both targets!
  byFocusKey('subview:models').fire('click');
  await settle();
  byFocusKey('model-switch:claude-opus').fire('click');
  await settle();
  assert.strictEqual(byId('plug-save-summary').textContent, '2 项改动待生效');
  byId('btn-plug-save-all').fire('click');
  await settle();
  assert.strictEqual(server.posts.length, 6);
  assert.strictEqual(server.posts[4].body.target, 'routing');
  assert.strictEqual(server.posts[4].csrf, 'csrf-603');
  assert.strictEqual(server.posts[4].ifMatch, '"routing-sha-2"');
  assert.strictEqual(server.posts[5].body.target, 'lanes');
  assert.strictEqual(server.posts[5].csrf, 'csrf-603');
  assert.strictEqual(server.posts[5].ifMatch, '"lanes-sha-1"');
  assert.strictEqual(server.routing.revision, 3);
  assert.strictEqual(server.lanes.revision, 2);
  assert.strictEqual(byId('plug-save-bar').hidden, true);
  assert.ok(byId('plug-feedback-title').textContent.includes('routing (rev 3) 与 lanes (rev 2)'));
""")

    def test_duplicate_model_agent_ratings_render_concise_disambiguator_tag(self) -> None:
        self._run_node(r"""
  // Inject duplicate (model, agent) entries in the same task_type ('implement') and reload config.
  server.routing.ratings = [
    { id: 'implement-codex-astra-high', source: 's1', task_type: 'implement', agent: 'codex', family: 'openai', group: 'g1', model: 'gpt-5', priority: 1, effort: 'xhigh' },
    { id: 'implement-codex-astra', source: 's1', task_type: 'implement', agent: 'codex', family: 'openai', group: 'g1', model: 'gpt-5', priority: 2, effort: 'high' },
    { id: 'implement-codex-bob', source: 's1', task_type: 'implement', agent: 'codex', family: 'openai', group: 'g1', model: 'gpt-5', priority: 6, effort: 'medium' },
    { id: 'implement-agy-unique', source: 's2', task_type: 'implement', agent: 'agy', family: 'google', group: 'g2', model: 'gemini-pro', priority: 0, effort: 'high' }
  ];
  byId('btn-plug-reload').fire('click');
  await settle();
  byFocusKey('subview:ratings').fire('click');
  await settle();

  const cards = byId('plug-ratings-list').children;
  assert.strictEqual(cards.length, 4);
  const disambigs = cards.map((card) => {
    const tags = walkAll(card, (n) => (n.className || '').includes('rating-disambig'));
    return tags.map((t) => t.textContent);
  });
  // P0 (unique agy/gemini-pro) has no disambiguator; P1/P2/P6 (duplicate codex/gpt-5) show stripped suffixes.
  assert.deepStrictEqual(disambigs, [[], ['astra-high'], ['astra'], ['bob']]);
""")

    def test_tap_first_history_drawer_backup_selection_and_rollback(self) -> None:
        self._run_node(r"""
  // History drawer hidden by default; clicking #btn-plug-history opens it.
  assert.strictEqual(byId('plug-history-drawer').hidden, true);
  byId('btn-plug-history').fire('click');
  await settle();
  assert.strictEqual(byId('plug-history-drawer').hidden, false);
  assert.strictEqual(byId('btn-plug-history').getAttribute('aria-expanded'), 'true');
  assert.ok(byId('plug-target-meta').textContent.includes('routing rev 1'));

  // Latest backup selected by default; tap older backup chip routing-bak-1 and rollback.
  assert.strictEqual(byFocusKey('backup:routing:routing-bak-2').getAttribute('aria-pressed'), 'true');
  const olderChip = byFocusKey('backup:routing:routing-bak-1');
  olderChip.focus();
  olderChip.fire('click');
  await settle();
  assert.strictEqual(byFocusKey('backup:routing:routing-bak-1').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(document.activeElement, byFocusKey('backup:routing:routing-bak-1'));

  byId('btn-rollback-routing').fire('click');
  await settle();
  const rbPost = server.posts[server.posts.length - 1];
  assert.strictEqual(rbPost.url, '/api/routing-config/rollback');
  assert.strictEqual(rbPost.body.target, 'routing');
  assert.strictEqual(rbPost.body.backup_name, 'routing-bak-1');
  assert.strictEqual(rbPost.csrf, 'csrf-603');
  assert.strictEqual(rbPost.ifMatch, '"routing-sha-1"');
  assert.strictEqual(server.routing.revision, 2);
""")


if __name__ == "__main__":
    unittest.main()
