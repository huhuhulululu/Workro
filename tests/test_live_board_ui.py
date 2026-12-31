"""Deterministic contract tests for the aro Live Board single-page UI (no browser, no network)."""

from __future__ import annotations

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = REPO_ROOT / "scripts" / "live-board" / "index.html"
CTL_SCRIPT = REPO_ROOT / "scripts" / "live-board" / "live-board-ctl.sh"

SNAPSHOT_KEYS = frozenset({
    "schema_version", "generated_at", "cached", "cache_age_ms", "read_only", "host",
    "summary", "planes", "anomalies", "mainline", "routing", "sources",
})


class _HtmlInspector(HTMLParser):
    """Collect inline script/style blocks, brand-mark text, tabs, and tag attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[tuple[dict[str, str], str]] = []
        self.styles: list[str] = []
        self.brand_marks: list[str] = []
        self.host_badges: list[str] = []
        self.tabs: list[tuple[dict[str, str], str]] = []
        self.tabpanels: list[dict[str, str]] = []
        self.inline_event_attrs: list[tuple[str, str]] = []
        self.external_tags: list[tuple[str, str, str]] = []
        self.svgs: list[dict[str, str]] = []
        self.buttons_by_id: dict[str, dict[str, str]] = {}
        self.has_tablist = False

        self._cur_script: tuple[dict[str, str], list[str]] | None = None
        self._cur_style: list[str] | None = None
        self._capture_brand: list[str] | None = None
        self._capture_host: list[str] | None = None
        self._cur_tab: tuple[dict[str, str], list[str]] | None = None
        self._tab_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        for name, val in attr_map.items():
            if re.fullmatch(r"on[a-z]+", name):
                self.inline_event_attrs.append((tag, name))
            if tag == "script" and name == "src" and val:
                self.external_tags.append((tag, name, val))
            if tag == "link" and name == "href" and val:
                self.external_tags.append((tag, name, val))

        if tag == "svg":
            self.svgs.append(attr_map)
        if tag == "script":
            self._cur_script = (attr_map, [])
        elif tag == "style":
            self._cur_style = []

        classes = set(attr_map.get("class", "").split())
        if "brand-mark" in classes:
            self._capture_brand = []
        if attr_map.get("id") == "host-badge":
            self._capture_host = []
        if attr_map.get("role") == "tablist":
            self.has_tablist = True
        if attr_map.get("role") == "tab":
            self._cur_tab = (attr_map, [])
            self._tab_depth = 1
        elif self._cur_tab is not None:
            self._tab_depth += 1
        if attr_map.get("role") == "tabpanel":
            self.tabpanels.append(attr_map)
        if tag == "button" and attr_map.get("id"):
            self.buttons_by_id[attr_map["id"]] = attr_map

    def handle_data(self, data: str) -> None:
        if self._cur_script is not None:
            self._cur_script[1].append(data)
        if self._cur_style is not None:
            self._cur_style.append(data)
        if self._capture_brand is not None:
            self._capture_brand.append(data)
        if self._capture_host is not None:
            self._capture_host.append(data)
        if self._cur_tab is not None:
            self._cur_tab[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._cur_script is not None:
            attrs, parts = self._cur_script
            self.scripts.append((attrs, "".join(parts)))
            self._cur_script = None
        elif tag == "style" and self._cur_style is not None:
            self.styles.append("".join(self._cur_style))
            self._cur_style = None

        if self._capture_brand is not None and tag in ("span", "div"):
            self.brand_marks.append("".join(self._capture_brand).strip())
            self._capture_brand = None
        if self._capture_host is not None and tag in ("span", "div"):
            self.host_badges.append("".join(self._capture_host).strip())
            self._capture_host = None
        if self._cur_tab is not None:
            self._tab_depth -= 1
            if self._tab_depth == 0:
                attrs, parts = self._cur_tab
                self.tabs.append((attrs, "".join(parts).strip()))
                self._cur_tab = None


def parse_html(text: str) -> _HtmlInspector:
    parser = _HtmlInspector()
    parser.feed(text)
    parser.close()
    return parser


def find_forbidden_violations(text: str) -> list[str]:
    """Return every security/layout/CDN violation found in one HTML document."""
    violations: list[str] = []
    literal_bans = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
        "Function(",
        "javascript:",
    )
    for token in literal_bans:
        if token in text:
            violations.append(f"forbidden_token:{token}")

    inspector = parse_html(text)
    for tag, attr in inspector.inline_event_attrs:
        violations.append(f"inline_event:{tag}:{attr}")
    if re.search(r"<[a-z][^>]*\bon[a-z]+\s*=", text, re.IGNORECASE):
        violations.append("inline_event_regex")

    for tag, attr, val in inspector.external_tags:
        violations.append(f"external_resource:{tag}:{attr}:{val}")

    css_text = "\n".join(inspector.styles)
    if re.search(r"\b100vh\b", css_text, re.IGNORECASE):
        violations.append("css_100vh")
    if re.search(r"@import\b", css_text, re.IGNORECASE):
        violations.append("css_import")
    if re.search(r"url\(\s*['\"]?https?://", css_text, re.IGNORECASE):
        violations.append("css_external_url")
    if re.search(r"url\(\s*['\"]?data:image/svg", css_text, re.IGNORECASE):
        violations.append("css_svg_data_uri")

    for svg_attrs in inspector.svgs:
        if svg_attrs.get("aria-hidden") != "true":
            violations.append("svg_missing_aria_hidden")

    return violations


def extract_non_json_scripts(text: str) -> list[str]:
    """Extract all inline <script> blocks whose type is not application/json."""
    inspector = parse_html(text)
    blocks: list[str] = []
    for attrs, body in inspector.scripts:
        script_type = attrs.get("type", "").strip().lower()
        if script_type in ("application/json", "application/ld+json"):
            continue
        if body.strip():
            blocks.append(body)
    return blocks


def check_js_syntax_with_node(script_body: str, node_bin: str) -> subprocess.CompletedProcess[str]:
    """Run `node --check` on one script block inside a realpath-resolved temp directory."""
    with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
        real_dir = Path(os.path.realpath(tmp_dir))
        tmp_js = real_dir / "block.js"
        tmp_js.write_text(script_body, encoding="utf-8")
        return subprocess.run(
            [node_bin, "--check", str(tmp_js)],
            capture_output=True,
            text=True,
            timeout=30,
        )


class LiveBoardUiContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.inspector = parse_html(cls.html)
        cls.css = "\n".join(cls.inspector.styles)
        cls.scripts = extract_non_json_scripts(cls.html)
        cls.js_all = "\n".join(cls.scripts)

    def test_file_exists_and_line_budget(self) -> None:
        self.assertTrue(INDEX_HTML.is_file())
        line_count = len(self.html.splitlines())
        self.assertGreaterEqual(line_count, 1500, f"expected >= 1500 lines, got {line_count}")
        self.assertLessEqual(line_count, 2200, f"expected <= 2200 lines, got {line_count}")

    def test_no_forbidden_dom_css_cdn_or_svg_patterns(self) -> None:
        self.assertEqual(find_forbidden_violations(self.html), [])

    def test_forbidden_scanner_rejects_negative_samples(self) -> None:
        samples = [
            ("<script>el.innerHTML = 'x';</script>", "forbidden_token:innerHTML"),
            ("<script>el.outerHTML = 'x';</script>", "forbidden_token:outerHTML"),
            ("<script>el.insertAdjacentHTML('beforeend', 'x');</script>", "forbidden_token:insertAdjacentHTML"),
            ("<script>document.write('x');</script>", "forbidden_token:document.write"),
            ("<script>eval('1+1');</script>", "forbidden_token:eval("),
            ("<script>new Function('return 1');</script>", "forbidden_token:new Function"),
            ("<script>Function('return 1');</script>", "forbidden_token:Function("),
            ("<a href='javascript:void(0)'>x</a>", "forbidden_token:javascript:"),
            ("<button onclick='go()'>x</button>", "inline_event:button:onclick"),
            ("<img onerror='x()' alt=''>", "inline_event:img:onerror"),
            ("<body onload='init()'></body>", "inline_event:body:onload"),
            ("<style>body { min-height: 100vh; }</style>", "css_100vh"),
            ("<script src='https://cdn.example.invalid/app.js'></script>", "external_resource:script:src"),
            ("<link rel='stylesheet' href='https://fonts.example.invalid/f.css'>", "external_resource:link:href"),
            ("<style>@import url('https://fonts.example.invalid/f.css');</style>", "css_import"),
            ("<style>.hero { background: url(https://cdn.example.invalid/bg.png); }</style>", "css_external_url"),
            ("<style>.hero { background: url('data:image/svg+xml,<svg/>'); }</style>", "css_svg_data_uri"),
            ("<svg width='800' height='600'></svg>", "svg_missing_aria_hidden"),
        ]
        for snippet, expected_prefix in samples:
            found = find_forbidden_violations(snippet)
            self.assertTrue(
                any(item.startswith(expected_prefix) for item in found),
                f"expected {expected_prefix!r} for {snippet!r}, got {found!r}",
            )

    def test_brand_and_demo_snapshot_contract(self) -> None:
        self.assertIn("aro 实时指挥板", self.html)
        self.assertEqual(self.inspector.brand_marks, ["a"])
        self.assertEqual(self.inspector.host_badges, ["HOST --"])
        self.assertIn("workro_live_board_theme", self.html)
        self.assertIn("DEMO_SNAPSHOT_START", self.html)
        self.assertIn("DEMO_SNAPSHOT_END", self.html)
        self.assertIn("demo", self.js_all)
        self.assertIn("snap.host", self.js_all)

        match = re.search(
            r"DEMO_SNAPSHOT_START.*?<script[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>.*?DEMO_SNAPSHOT_END",
            self.html,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "DEMO_SNAPSHOT_START/END must wrap a JSON script block")
        demo_doc = json.loads(match.group(1))
        self.assertEqual(set(demo_doc), SNAPSHOT_KEYS)
        self.assertEqual(demo_doc["schema_version"], 1)
        self.assertTrue(demo_doc["read_only"])
        self.assertEqual(demo_doc["host"], "host-local")
        self.assertEqual(demo_doc["summary"]["anomalies_count"], len(demo_doc["anomalies"]))
        self.assertEqual(demo_doc["summary"]["needs_you_total"], len(demo_doc["mainline"]["needs_you"]))

    def test_api_routes_write_headers_preconditions_and_error_handling(self) -> None:
        for route in (
            "/api/health",
            "/api/snapshot",
            "/api/routing-config",
            "/api/routing-config/catalog",
            "/api/routing-config/save",
            "/api/routing-config/rollback",
        ):
            self.assertIn(route, self.js_all, route)

        self.assertNotIn("/api/routing-config/save?", self.js_all)
        self.assertNotIn("/api/routing-config/rollback?", self.js_all)

        for token in (
            "credentials: 'same-origin'",
            "'Content-Type': 'application/json'",
            "'X-Live-Board-CSRF'",
            "'If-Match'",
            "targets[target].etag",
            "targets[target].sha256",
            "targets[target].revision",
            "expected_version_sha256",
            "expected_revision",
            "backup_missing",
            "catalog_unavailable",
            "draftRatings",
            "draftDisabledModels",
            "draftLaneStatus",
        ):
            self.assertIn(token, self.js_all, token)

        for status_code in ("status === 409", "status === 422", "status === 404", "status === 503"):
            self.assertIn(status_code, self.js_all, status_code)

        # Ensure 409 and 422 branches do not wipe drafts.
        for code in ("409", "422"):
            branch = re.search(rf"if\s*\(status\s*===\s*{code}\)\s*\{{(.*?)\}}", self.js_all, re.DOTALL)
            self.assertIsNotNone(branch, f"missing HTTP {code} branch")
            body = branch.group(1)
            self.assertNotIn("draftRatings =", body)
            self.assertNotIn("draftDisabledModels =", body)
            self.assertNotIn("draftLaneStatus =", body)

        # Ensure save/rollback payloads use per-target sha256/revision, never combined version_sha256.
        for fn_name in ("submitSave", "submitRollback"):
            fn_match = re.search(rf"async function {fn_name}\b.*?\n  \}}", self.js_all, re.DOTALL)
            self.assertIsNotNone(fn_match, fn_name)
            fn_body = fn_match.group(0)
            self.assertIsNone(re.search(r"\bversion_sha256\b", fn_body), fn_name)
            self.assertNotIn("versionSha256", fn_body)
            self.assertIn("expected_version_sha256: plugState.targets[target].sha256", fn_body)
            self.assertIn("expected_revision: plugState.targets[target].revision", fn_body)

    def test_closed_rating_schema_and_safe_github_url_contract(self) -> None:
        self.assertIn("IMMUTABLE_RATING_KEYS", self.js_all)
        self.assertIn("core_disabled_models", self.js_all)
        self.assertIn("disabled_models", self.js_all)
        self.assertIn("lane_status", self.js_all)
        self.assertIn("toggle_block_reason", self.js_all)
        self.assertIn("safeGithubUrl", self.js_all)
        self.assertIn("noopener noreferrer", self.js_all)
        self.assertIn("target: '_blank'", self.js_all)
        # Closed rating contract: no add-rating or delete-rating controls.
        for forbidden_id in ("btn-add-rating", "btn-delete-rating", "btn-remove-rating"):
            self.assertNotIn(forbidden_id, self.html)

    def test_layout_accessibility_and_theme_tokens(self) -> None:
        self.assertRegex(self.css, r"html,\s*body\s*\{[^}]*min-height:\s*100dvh", "html/body must use 100dvh")
        self.assertRegex(self.css, r"\.board-shell\s*\{[^}]*min-height:\s*100dvh", ".board-shell must use 100dvh")
        self.assertRegex(self.css, r"\.board-shell\s*\{[^}]*max-width:\s*1440px")
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn("color-scheme: light dark", self.css)

        for theme in ("dark", "light"):
            block = re.search(rf'\[data-theme="{theme}"\]\s*\{{(.*?)\}}', self.css, re.DOTALL)
            self.assertIsNotNone(block, f"missing [data-theme={theme}] block")
            for var_name in ("--bg-canvas", "--bg-surface", "--text-primary", "--text-muted", "--border"):
                self.assertIn(var_name, block.group(1), (theme, var_name))

        self.assertTrue(self.inspector.has_tablist)
        tab_labels = [text for _, text in self.inspector.tabs]
        self.assertEqual(len(tab_labels), 3)
        self.assertIn("主线", tab_labels[0])
        self.assertIn("分流", tab_labels[1])
        self.assertIn("路由拔插", tab_labels[2])
        self.assertEqual(len(self.inspector.tabpanels), 3)
        for attrs, _ in self.inspector.tabs:
            self.assertIn(attrs.get("aria-selected"), ("true", "false"))
            self.assertTrue(attrs.get("aria-controls"))
        for attrs in self.inspector.tabpanels:
            self.assertIn(attrs.get("aria-hidden"), ("true", "false"))
        for btn_id in ("btn-pause", "btn-refresh", "btn-theme"):
            self.assertIn(btn_id, self.inspector.buttons_by_id)
            self.assertTrue(self.inspector.buttons_by_id[btn_id].get("aria-label"), btn_id)

    def test_all_non_json_inline_scripts_pass_node_check(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not available on PATH")

        self.assertGreaterEqual(len(self.scripts), 2, "expected multiple non-JSON inline script blocks")
        for idx, block in enumerate(self.scripts):
            result = check_js_syntax_with_node(block, node_bin)
            self.assertEqual(result.returncode, 0, f"script block {idx} failed node --check:\n{result.stderr}")

        # Negative sample: broken JS must fail node --check.
        bad = check_js_syntax_with_node("function broken( { return 1;", node_bin)
        self.assertNotEqual(bad.returncode, 0)

    def test_safe_github_url_runtime_in_node(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not available on PATH")

        probe = (
            "global.window = { localStorage: { getItem() { return null; }, setItem() {} } };\n"
            "global.document = { documentElement: { setAttribute() {} }, getElementById() { return null; } };\n"
            + self.scripts[0]
            + "\nconst { safeGithubUrl } = global.window.AroBoardCore;\n"
            + "const good = 'https://github.com/org/app-alpha/pull/12';\n"
            + "const cases = [\n"
            + "  [good, good],\n"
            + "  ['http://github.com/org/app-alpha/pull/12', null],\n"
            + "  ['https://github.com/org/app-alpha/pull/0', null],\n"
            + "  ['https://github.com/org/app-alpha/pull/12?x=1', null],\n"
            + "  ['https://github.com/../app-alpha/pull/12', null],\n"
            + "  ['https://github.com/./app-alpha/pull/12', null],\n"
            + "  ['https://github.com/org/../pull/12', null],\n"
            + "  ['https://github.com/org/./pull/12', null],\n"
            + "  ['https://example.invalid/org/app-alpha/pull/12', null],\n"
            + "  ['https://github.com/org/app-alpha/issues/12', null],\n"
            + "  [null, null],\n"
            + "];\n"
            + "for (const [input, want] of cases) {\n"
            + "  const got = safeGithubUrl(input);\n"
            + "  if (got !== want) {\n"
            + "    console.error('mismatch', input, got, want);\n"
            + "    process.exit(1);\n"
            + "  }\n"
            + "}\n"
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            tmp_js = Path(os.path.realpath(tmp_dir)) / "probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            result = subprocess.run([node_bin, str(tmp_js)], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_polling_isolated_from_plug_drafts(self) -> None:
        fetch_fn = re.search(r"async function fetchSnapshot\b.*?\n  \}", self.js_all, re.DOTALL)
        self.assertIsNotNone(fetch_fn)
        body = fetch_fn.group(0)
        self.assertNotIn("plugState", body)
        self.assertNotIn("draftRatings", body)
        self.assertNotIn("draftDisabledModels", body)
        self.assertNotIn("draftLaneStatus", body)
        self.assertIn("POLL_INTERVAL_MS = 5000", self.js_all)

    def test_ctl_ephemeral_smoke_prefers_real_index_html(self) -> None:
        ctl_text = CTL_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('ui_file="$SCRIPT_DIR/index.html"', ctl_text)
        self.assertIn('if [ ! -f "$ui_file" ]; then', ctl_text)
        self.assertIn('--ui-file "$ui_file"', ctl_text)


NODE_PLUG_HARNESS = r"""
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
  readyState: 'complete', documentElement: new FakeNode('html'), addEventListener() {},
  getElementById: (id) => (nodesById[id] = nodesById[id] || new FakeNode('div')),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
global.window = {
  location: { search: '' }, localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }), setInterval: () => 1, clearInterval() {}
};
const clone = (v) => JSON.parse(JSON.stringify(v));
const rating = (id, model, priority, effort) => ({ id, source: 'fixture', task_type: 'implement', agent: 'agent-a', family: 'fam-a', group: 'group-a', model, priority, effort });
const lane = (id, status) => ({ id, status, toggleable: true, agent: 'agent-a', placement: 'local', entry: 'entry-a' });
const server = {
  routing: { revision: 1, ratings: [rating('r-a', 'model-a', 5, 'high'), rating('r-b', 'model-b', 3, 'medium'), rating('r-c', 'model-c', 1, 'low')], disabled: [{ model: 'model-x', source: 'ops' }] },
  lanes: { revision: 1, lanes: [lane('lane-a', 'live'), lane('lane-b', 'stopped'), lane('lane-c', 'live')] },
  failLoads: 0
};
const sha = (t) => `${t}-sha-${server[t].revision}`;
const bump = (t) => { server[t].revision += 1; };
const version = (t) => ({ revision: server[t].revision, sha256: sha(t), etag: `"${sha(t)}"` });
const serverRating = (id) => server.routing.ratings.find((r) => r.id === id);
const serverLane = (id) => server.lanes.lanes.find((l) => l.id === id);
const posts = [];
const reply = (status, doc) => ({ ok: status >= 200 && status < 300, status, json: async () => clone(doc) });
global.fetch = async (url, init = {}) => {
  if (url === '/api/health') return reply(200, { ok: true, routing_config_api: true });
  if (url === '/api/routing-config/catalog') return reply(503, { error: 'catalog_unavailable' });
  if (url === '/api/routing-config') {
    if (server.failLoads > 0) { server.failLoads -= 1; return reply(500, { message: 'load failed' }); }
    return reply(200, {
      ok: true, csrf_token: 'csrf-fixture', targets: { routing: version('routing'), lanes: version('lanes') },
      ratings: server.routing.ratings, disabled_models: server.routing.disabled, lanes: server.lanes.lanes,
      task_types: ['implement'], efforts: ['low', 'medium', 'high', 'xhigh'], core_disabled_models: [],
      backups: { routing: ['routing-backup-1'], lanes: ['lanes-backup-1'] }
    });
  }
  if (url === '/api/routing-config/save' || url === '/api/routing-config/rollback') {
    const body = JSON.parse(init.body);
    const t = body.target;
    posts.push({ url, body, ifMatch: init.headers['If-Match'] });
    if (init.headers['If-Match'] !== `"${sha(t)}"` || body.expected_version_sha256 !== sha(t) || body.expected_revision !== server[t].revision) {
      return reply(409, { error: 'version_conflict', code: 'version_conflict' });
    }
    if (url.endsWith('/save') && t === 'routing') { server.routing.ratings = body.ratings; server.routing.disabled = body.disabled_models; }
    if (url.endsWith('/save') && t === 'lanes') for (const [id, status] of Object.entries(body.lane_status)) serverLane(id).status = status;
    bump(t);
    return reply(200, { ok: true, revision: server[t].revision, backup: `${t}-backup-2` });
  }
  return reply(503, {});
};
const settle = async () => { for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r)); };
const byId = (id) => document.getElementById(id);
const walk = (node, pred) => { if (pred(node)) return node; for (const c of node.children) { const hit = walk(c, pred); if (hit) return hit; } return null; };
const control = (rootId, label) => { const n = walk(byId(rootId), (x) => x.attrs['aria-label'] === label); assert.ok(n, `missing control ${label}`); return n; };
const click = async (id) => { byId(id).fire('click'); await settle(); };
const setPriority = async (rid, value) => {
  for (let i = 0; i < 20; i += 1) {
    const cur = Number(String(control('plug-ratings-list', `${rid} 快速选择优先级`).textContent || '').replace(/^P/, ''));
    if (cur === value) return;
    control('plug-ratings-list', cur > value ? `${rid} 提高优先级` : `${rid} 降低优先级`).fire('click');
    await settle();
  }
  throw new Error(`failed to set priority ${rid} -> ${value}`);
};
const toggleLane = async (lid) => {
  let btn = walk(byId('plug-lanes-grid'), (x) => x.attrs['aria-label'] === `切换车道 ${lid} 状态`);
  if (!btn) { control('plug-lane-status-tabs', '筛选全部车道').fire('click'); await settle(); btn = control('plug-lanes-grid', `切换车道 ${lid} 状态`); }
  btn.fire('click'); await settle();
};
const toggleModel = async (m) => { control('plug-models-grid', `切换模型 ${m} 启停状态`).fire('click'); await settle(); };
const diff = (t) => byId(`diff-${t}-list`).children.map((li) => ({ text: li.textContent, cls: li.className }));
const diffTexts = (t) => diff(t).map((x) => x.text);
const lastPost = () => posts[posts.length - 1];
const SYNCED = ['当前草稿与服务端一致。'];
"""


class LiveBoardRoutingDraftRuntimeTest(unittest.TestCase):
    """Run the page's own scripts in node against a stub document and a stub routing-config server."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.node_bin = shutil.which("node")
        cls.page_js = "\n".join(extract_non_json_scripts(INDEX_HTML.read_text(encoding="utf-8")))

    def run_scenario(self, body: str) -> None:
        if self.node_bin is None:
            self.skipTest("node is not available on PATH")
        probe = (
            NODE_PLUG_HARNESS + "\n" + self.page_js
            + "\n(async () => {\n  await settle();\n  await click('tab-plug');\n" + body
            + "\n})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });\n"
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "plug_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run([self.node_bin, str(tmp_js)], capture_output=True, text=True,
                                    timeout=60, cwd=real_dir, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_routing_draft_keeps_its_version_across_lanes_save(self) -> None:
        self.run_scenario(r"""
  await setPriority('r-a', 9);
  serverRating('r-b').priority = 8; bump('routing');
  await toggleLane('lane-a');
  await click('btn-save-lanes');
  assert.strictEqual(server.lanes.revision, 2);
  assert.deepStrictEqual(diffTexts('lanes'), SYNCED);
  assert.deepStrictEqual(diffTexts('routing'), ['rating r-a.priority: 5 -> 9']);
  await click('btn-save-routing');
  const post = lastPost();
  assert.strictEqual(post.body.target, 'routing');
  assert.strictEqual(post.body.expected_revision, 1);
  assert.strictEqual(post.body.expected_version_sha256, 'routing-sha-1');
  assert.strictEqual(post.ifMatch, '"routing-sha-1"');
  assert.strictEqual(server.routing.revision, 2);
  assert.strictEqual(serverRating('r-b').priority, 8);
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));
  assert.strictEqual(byId('btn-plug-feedback-reload').hidden, false);
""")

    def test_lanes_draft_keeps_its_version_across_routing_save(self) -> None:
        self.run_scenario(r"""
  await toggleLane('lane-a');
  serverLane('lane-b').status = 'live'; bump('lanes');
  await setPriority('r-a', 9);
  await click('btn-save-routing');
  assert.strictEqual(server.routing.revision, 2);
  assert.strictEqual(serverRating('r-a').priority, 9);
  assert.deepStrictEqual(diffTexts('routing'), SYNCED);
  assert.deepStrictEqual(diffTexts('lanes'), ['lane lane-a.status: live -> stopped']);
  await click('btn-save-lanes');
  const post = lastPost();
  assert.strictEqual(post.body.target, 'lanes');
  assert.strictEqual(post.body.expected_revision, 1);
  assert.strictEqual(post.body.expected_version_sha256, 'lanes-sha-1');
  assert.strictEqual(post.ifMatch, '"lanes-sha-1"');
  assert.strictEqual(server.lanes.revision, 2);
  assert.strictEqual(serverLane('lane-a').status, 'live');
""")

    def test_target_without_draft_follows_server_after_rollback(self) -> None:
        self.run_scenario(r"""
  serverRating('r-b').priority = 8; bump('routing');
  await click('btn-rollback-lanes');
  assert.strictEqual(server.lanes.revision, 2);
  assert.ok(byId('plug-target-meta').textContent.includes('routing rev 2'));
  await setPriority('r-a', 9);
  await click('btn-save-routing');
  assert.strictEqual(lastPost().body.expected_revision, 2);
  assert.strictEqual(server.routing.revision, 3);
  assert.strictEqual(serverRating('r-a').priority, 9);
  assert.strictEqual(serverRating('r-b').priority, 8);
""")

    def test_conflict_reload_keeps_edits_and_takes_untouched_server_values(self) -> None:
        self.run_scenario(r"""
  await setPriority('r-a', 9);
  await toggleModel('model-b');
  await toggleLane('lane-a');
  serverRating('r-a').effort = 'xhigh'; serverRating('r-b').priority = 8; server.routing.disabled = []; bump('routing');
  serverLane('lane-b').status = 'live'; bump('lanes');
  await click('btn-save-routing');
  assert.strictEqual(server.routing.revision, 2);
  const sentBefore = posts.length;
  await click('btn-plug-feedback-reload');
  assert.strictEqual(posts.length, sentBefore);
  assert.deepStrictEqual(diff('routing'), [
    { text: 'rating r-a.priority: 5 -> 9', cls: '' },
    { text: 'disabled_models + {model: model-b, source: ui-live-board}', cls: '' }
  ]);
  assert.deepStrictEqual(diff('lanes'), [{ text: 'lane lane-a.status: live -> stopped', cls: '' }]);
  await click('btn-save-routing');
  const post = lastPost();
  assert.strictEqual(post.body.expected_revision, 2);
  assert.strictEqual(post.ifMatch, '"routing-sha-2"');
  const sent = Object.fromEntries(post.body.ratings.map((r) => [r.id, r]));
  assert.strictEqual(sent['r-a'].priority, 9);
  assert.strictEqual(sent['r-a'].effort, 'xhigh');
  assert.strictEqual(sent['r-b'].priority, 8);
  assert.deepStrictEqual(post.body.disabled_models.map((d) => d.model), ['model-b']);
  assert.strictEqual(server.routing.revision, 3);
  await click('btn-save-lanes');
  assert.strictEqual(lastPost().body.expected_revision, 2);
  assert.deepStrictEqual(lastPost().body.lane_status, { 'lane-a': 'stopped' });
  assert.strictEqual(serverLane('lane-b').status, 'live');
  assert.strictEqual(server.lanes.revision, 3);
""")

    def test_same_field_changed_on_both_sides_is_marked_conflict(self) -> None:
        self.run_scenario(r"""
  await setPriority('r-a', 9);
  await toggleLane('lane-a');
  serverRating('r-a').priority = 7; bump('routing');
  serverLane('lane-a').status = 'unprobed'; bump('lanes');
  await click('btn-save-routing');
  await click('btn-plug-feedback-reload');
  const routing = diff('routing');
  assert.strictEqual(routing.length, 1);
  assert.strictEqual(routing[0].cls, 'diff-conflict');
  for (const part of ['rating r-a.priority', '原基线 5', '服务端现值 7', '草稿 9']) assert.ok(routing[0].text.includes(part), routing[0].text);
  assert.ok(byId('diff-routing-badge').textContent.includes('冲突'));
  const lanes = diff('lanes');
  assert.strictEqual(lanes.length, 1);
  assert.strictEqual(lanes[0].cls, 'diff-conflict');
  for (const part of ['lane lane-a.status', '原基线 live', '服务端现值 unprobed', '草稿 stopped']) assert.ok(lanes[0].text.includes(part), lanes[0].text);
  await click('btn-save-routing');
  assert.strictEqual(lastPost().body.expected_revision, 2);
  assert.strictEqual(serverRating('r-a').priority, 9);
""")

    def test_removed_rating_or_lane_is_named_and_not_sent(self) -> None:
        self.run_scenario(r"""
  await setPriority('r-a', 9);
  await setPriority('r-c', 4);
  await toggleLane('lane-a');
  await toggleLane('lane-c');
  server.routing.ratings = server.routing.ratings.filter((r) => r.id !== 'r-c'); bump('routing');
  server.lanes.lanes = server.lanes.lanes.filter((l) => l.id !== 'lane-c'); bump('lanes');
  await click('btn-save-lanes');
  assert.strictEqual(server.lanes.revision, 2);
  await click('btn-plug-feedback-reload');
  const notes = (t) => diff(t).filter((x) => x.cls === 'diff-note').map((x) => x.text);
  assert.deepStrictEqual(notes('routing'), ['rating r-c 已不在服务端，草稿改动不会提交']);
  assert.deepStrictEqual(notes('lanes'), ['lane lane-c 已不在服务端，草稿改动不会提交']);
  await click('btn-save-routing');
  assert.deepStrictEqual(lastPost().body.ratings.map((r) => r.id), ['r-a', 'r-b']);
  assert.strictEqual(serverRating('r-a').priority, 9);
  await click('btn-save-lanes');
  assert.deepStrictEqual(lastPost().body.lane_status, { 'lane-a': 'stopped' });
  assert.strictEqual(server.lanes.revision, 3);
""")

    def test_general_reload_and_reset_drop_drafts_failed_load_keeps_them(self) -> None:
        self.run_scenario(r"""
  await setPriority('r-a', 9);
  await toggleLane('lane-a');
  serverRating('r-b').priority = 8; bump('routing');
  server.failLoads = 1;
  await click('btn-plug-reload');
  assert.ok(byId('plug-feedback-title').textContent.includes('加载路由配置失败'));
  assert.deepStrictEqual(diffTexts('routing'), ['rating r-a.priority: 5 -> 9']);
  assert.deepStrictEqual(diffTexts('lanes'), ['lane lane-a.status: live -> stopped']);
  assert.ok(byId('plug-target-meta').textContent.includes('routing rev 1'));
  await click('btn-plug-reload');
  assert.deepStrictEqual(diffTexts('routing'), SYNCED);
  assert.deepStrictEqual(diffTexts('lanes'), SYNCED);
  assert.strictEqual(byId('btn-save-routing').disabled, true);
  assert.ok(byId('plug-target-meta').textContent.includes('routing rev 2'));
  await setPriority('r-a', 9);
  await toggleLane('lane-a');
  await click('btn-plug-reset');
  assert.deepStrictEqual(diffTexts('routing'), SYNCED);
  assert.deepStrictEqual(diffTexts('lanes'), SYNCED);
  assert.strictEqual(posts.length, 0);
""")


if __name__ == "__main__":
    unittest.main()
