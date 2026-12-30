"""Item 577 Card 10 tests: live-board visibility, 409 rebase, staged doctor, schema probe, and Agy 15-env limit."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.test_live_board_server import _BoardBase, lbs
from tests.test_live_board_store import _StoreBase, _stub, _write_private, store_mod
from tests.test_live_board_ui import INDEX_HTML, NODE_PLUG_HARNESS, extract_non_json_scripts
from workro import ops_config, route, schema

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_DISPATCH = REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "agy-dispatch.sh"


def _find_node_bin() -> str | None:
    """Locate the `node` executable via PATH first, then standard fallback paths."""
    found = shutil.which("node")
    if found:
        return os.path.abspath(found)
    candidates: list[str] = [
        os.path.join(os.path.dirname(sys.executable), "node"),
        "/usr/local/bin/node",
        "/usr/bin/node",
        "/opt/homebrew/bin/node",
        "/opt/nvm/current/bin/node",
    ]
    nvm_bin = os.environ.get("NVM_BIN")
    if nvm_bin:
        candidates.append(os.path.join(nvm_bin, "node"))
    home = os.environ.get("HOME")
    if home:
        candidates.extend([
            os.path.join(home, ".nvm", "current", "bin", "node"),
            os.path.join(home, ".volta", "bin", "node"),
            os.path.join(home, ".asdf", "shims", "node"),
        ])
    nvm_bases = [Path("/opt/nvm/versions/node")]
    if home:
        nvm_bases.append(Path(home) / ".nvm" / "versions" / "node")
    for base in nvm_bases:
        try:
            if base.is_dir():
                for ver_dir in sorted(base.iterdir(), reverse=True):
                    candidates.append(str(ver_dir / "bin" / "node"))
        except OSError:
            continue
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


_NODE_BIN: str | None = _find_node_bin()


def _resolve_node_bin() -> str:
    """Return cached or freshly discovered absolute node path; fail loudly instead of skipping."""
    if _NODE_BIN and os.path.isfile(_NODE_BIN) and os.access(_NODE_BIN, os.X_OK):
        return _NODE_BIN
    found = _find_node_bin()
    if not found:
        raise AssertionError(
            f"node executable not found on PATH or standard fallback locations (PATH={os.environ.get('PATH')!r})"
        )
    return found


class AgyNativeCloudBoardVisibilityTests(_BoardBase):
    """D9-05: agy_native_cloud validates in ops_config and surfaces seats/caps/alerts on live board."""

    def test_plane_label_validates_and_board_surfaces_seats_caps_and_starvation_alert(self) -> None:
        self.assertIn("agy_native_cloud", ops_config.CANONICAL_PLANE_IDS)
        self.assertIn("agy_native_cloud", lbs.DEFAULT_PLANE_LABELS)

        cfg = self.load(plane_labels={"local": "本机", "agy_native_cloud": "AGY 原生云"})
        self.assertEqual(cfg["plane_labels"]["agy_native_cloud"], "AGY 原生云")

        with self.assertRaises(ops_config.OpsConfigError) as caught:
            ops_config.validate_live_board_config(self.doc(plane_labels={"agy_native_cloud": ""}))
        self.assertEqual((caught.exception.field, caught.exception.reason), ("plane_labels", "empty_string"))

        with self.assertRaises(ops_config.OpsConfigError) as bad_plane:
            ops_config.validate_live_board_config(self.doc(plane_labels={"agy_unknown_cloud": "bad"}))
        self.assertEqual((bad_plane.exception.field, bad_plane.exception.reason), ("plane_labels", "unknown_plane_id"))

        seat = {
            "node": "node-native-1",
            "placement": "agy_native_cloud",
            "kind": "heavy",
            "age_s": lbs.SEAT_STARVATION_S + 30,
        }
        self.put(
            "occupancy.json",
            {
                "ok": True,
                "hosts": {
                    "host-local": self.host_row(),
                    "host-cloud": {
                        "placements": ["agy_native_cloud"],
                        "max_total": 1,
                        "max_heavy": 1,
                        "full": True,
                        "heavy_full": True,
                        "engine_seats": [seat],
                    },
                },
            },
        )
        snap = self.app(cfg=cfg).collector.snapshot()
        by_id = {p["id"]: p for p in snap["planes"]}
        self.assertIn("agy_native_cloud", by_id)
        native = by_id["agy_native_cloud"]
        self.assertEqual(native["label"], "AGY 原生云")
        self.assertEqual((native["inflight"], native["cap"], native["heavy_inflight"], native["heavy_cap"]), (1, 1, 1, 1))
        self.assertEqual((native["full"], native["heavy_full"], native["status"]), (True, True, "full"))
        self.assertEqual(native["seats"][0]["node"], "node-native-1")

        starved = [a for a in snap["anomalies"] if a["kind"] == "seat_full_starvation" and a["subject"] == "agy_native_cloud"]
        self.assertEqual(len(starved), 1)
        self.assertGreaterEqual(starved[0]["age_s"], lbs.SEAT_STARVATION_S)


class StagedDoctorAndConfigTests(_StoreBase):
    """D9-04: stage gateway_snapshot keys, preserve WORKRO_CAPACITY_SCRIPT, and treat warn-only doctor findings as non-blocking."""

    def test_staged_config_preserves_gateway_snapshot_keys_and_excludes_secrets(self) -> None:
        gw_bin = _stub(self.bin_dir / "gw-probe", "exit 0\n")
        provider = self.root / "vendor" / "legacy" / "scripts" / "vm" / "provider.sh"
        provider.parent.mkdir(parents=True)
        _stub(provider, "exit 0\n")

        _write_private(
            self.cfg_dir / "config.json",
            {
                "vm_provider_cmd": str(provider),
                "gateway_cmd": str(gw_bin),
                "gateway_argv": [str(gw_bin), "--json"],
                "gateway_gateways": ["gw-alpha"],
                "gateway_prefix": "gw-alpha",
                "gateway_not_providers": ["auto"],
                "gateway_channel_of": {"prov-a": "chan-a"},
                "gateway_subscription_providers": ["prov-a"],
                "gateway_usage_window": "24h",
                "gateway_origin": "gateway",
                "gateway_timeout_s": 30,
                "gateway_max_output_bytes": 65536,
                "agy_quota_argv": [str(gw_bin), "--agy"],
                "agy_quota_account": "acct-a1",
                "vm_lease_entry": "/opt/x/lease",
                "secret_note": "DO-NOT-STAGE",
            },
        )
        staged = self.store._staged_provider_cmd()
        self.assertIsNotNone(staged)
        self.assertEqual(staged["vm_provider_cmd"], str(provider))
        self.assertEqual(staged["gateway_cmd"], str(gw_bin))
        self.assertEqual(staged["gateway_gateways"], ["gw-alpha"])
        self.assertEqual(staged["gateway_prefix"], "gw-alpha")
        self.assertEqual(staged["gateway_channel_of"], {"prov-a": "chan-a"})
        self.assertEqual(staged["gateway_timeout_s"], 30)
        self.assertEqual(staged["gateway_max_output_bytes"], 65536)
        self.assertEqual(staged["agy_quota_account"], "acct-a1")
        self.assertNotIn("vm_lease_entry", staged)
        self.assertNotIn("secret_note", staged)

        # Real doctor check against staged config.json sees gateway_cmd and reports no capacity_source_missing.
        code = (
            "import json, sys; from workro import doctor; "
            "rep = doctor.run_doctor(); "
            "cap = [f for f in rep['findings'] if f['check'].startswith('capacity_source_')]; "
            "print(json.dumps({'ok': not cap, 'findings': cap})); sys.exit(1 if cap else 0)"
        )
        _stub(
            self.doctor,
            'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable + '" -B -c "' + code + '"\n',
        )
        res = self.save("routing", self.bumped())
        self.assertEqual(res["revision"], 2)

    def test_child_env_preserves_workro_capacity_script_for_staged_doctor(self) -> None:
        cap_script = _stub(self.bin_dir / "cap-probe", "exit 0\n")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "WORKRO_CAPACITY_SCRIPT": str(cap_script), "EXTRA_SECRET": "nope"}
        store = self.make_store(env=env)
        child_env = store._child_env("/tmp/fake-stage", store_mod._DOCTOR_ENV_KEEP)
        self.assertEqual(child_env.get("WORKRO_CAPACITY_SCRIPT"), str(cap_script))
        self.assertNotIn("EXTRA_SECRET", child_env)

        empty_store = self.make_store(env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "WORKRO_CAPACITY_SCRIPT": ""})
        self.assertNotIn("WORKRO_CAPACITY_SCRIPT", empty_store._child_env("/tmp/fake-stage"))
        self.assertNotIn("WORKRO_CAPACITY_SCRIPT", empty_store._child_env("/tmp/fake-stage", store_mod._DOCTOR_ENV_KEEP))

        code = (
            "import json, os, sys; from workro import doctor; "
            "rep = doctor.run_doctor(); "
            "cap = [f for f in rep['findings'] if f['check'].startswith('capacity_source_')]; "
            "print(json.dumps({'ok': not cap, 'findings': cap})); sys.exit(1 if cap else 0)"
        )
        _stub(
            self.doctor,
            'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable + '" -B -c "' + code + '"\n',
        )
        res = self.save("routing", self.bumped(), store=store)
        self.assertEqual(res["revision"], 2)

    def test_doctor_warns_pass_but_errors_and_malformed_findings_still_reject_422(self) -> None:
        _stub(
            self.doctor,
            'printf \'{"ok": true, "findings": [{"check": "capacity_source_missing", "severity": "warn", "detail": "w"}]}\'\n',
        )
        res = self.save("routing", self.bumped())
        self.assertEqual(res["revision"], 2)

        for label, body, expected_checks in (
            (
                "mixed_warn_and_error",
                'printf \'{"ok": true, "findings": [{"check": "w1", "severity": "warn", "detail": "w"}, {"check": "e1", "severity": "error", "detail": "e"}]}\'\n',
                ["e1"],
            ),
            (
                "non_dict_finding",
                'printf \'{"ok": true, "findings": ["bad"]}\'\n',
                [],
            ),
            (
                "unknown_severity",
                'printf \'{"ok": true, "findings": [{"check": "c1", "severity": "info", "detail": "i"}]}\'\n',
                ["c1"],
            ),
        ):
            with self.subTest(case=label):
                _stub(self.doctor, body)
                exc = self.assert_fails(422, "doctor_rejected", lambda: self.save("routing", self.bumped(3)))
                self.assertEqual(exc.details["checks"], expected_checks)


class LiveBoardUiRebaseAndPollingSafetyTests(unittest.TestCase):
    """D9-06: 409 rebase drops locked/core-disabled entries, merges effort per-key, and guards bad snapshot frames."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.node_bin = _resolve_node_bin()
        cls.page_js = "\n".join(extract_non_json_scripts(INDEX_HTML.read_text(encoding="utf-8")))

    def _run_node(self, script: str) -> None:
        node_bin = (
            self.node_bin
            if self.node_bin and os.path.isfile(self.node_bin) and os.access(self.node_bin, os.X_OK)
            else _resolve_node_bin()
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "probe.js"
            tmp_js.write_text(script, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run(
                [node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def _run_plug(self, body: str) -> None:
        probe = (
            NODE_PLUG_HARNESS + "\n" + self.page_js
            + "\n(async () => {\n  await settle();\n  await click('tab-plug');\n" + body
            + "\n})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });\n"
        )
        self._run_node(probe)

    def test_rebase_drops_newly_locked_lane_and_core_disabled_model(self) -> None:
        self._run_plug(r"""
  // Configure a toggleable lane and a non-core disabled model, then draft edits on both.
  await toggleLane('lane-a');
  await toggleLane('lane-b');
  await toggleModel('model-x'); // remove model-x from disabled_models in draft
  await setPriority('r-a', 9);

  // Server concurrently locks lane-a as forbidden (toggleable=false) and promotes model-x to core_disabled_models.
  serverLane('lane-a').status = 'forbidden';
  serverLane('lane-a').toggleable = false;
  serverLane('lane-a').toggle_block_reason = 'lane_forbidden_locked';
  bump('lanes');

  // Override fetch to include model-x in core_disabled_models on subsequent GET /api/routing-config.
  const origFetch = global.fetch;
  global.fetch = async (url, init) => {
    const res = await origFetch(url, init);
    if (url === '/api/routing-config') {
      const origJson = res.json.bind(res);
      res.json = async () => {
        const doc = await origJson();
        doc.core_disabled_models = ['model-x'];
        return doc;
      };
    }
    return res;
  };
  bump('routing');

  // Both saves hit 409, then user clicks conflict reload.
  await click('btn-save-lanes');
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));
  await click('btn-plug-feedback-reload');

  // lane-a draft was dropped (with note) while lane-b draft remains saveable.
  const laneDiff = diff('lanes');
  assert.ok(laneDiff.some((d) => d.cls === 'diff-note' && d.text.includes('lane lane-a') && d.text.includes('锁定')), JSON.stringify(laneDiff));
  assert.ok(laneDiff.some((d) => d.cls === '' && d.text === 'lane lane-b.status: stopped -> live'), JSON.stringify(laneDiff));
  await click('btn-save-lanes');
  assert.deepStrictEqual(lastPost().body.lane_status, { 'lane-b': 'live' });
  assert.strictEqual(serverLane('lane-a').status, 'forbidden');
  assert.strictEqual(serverLane('lane-b').status, 'live');

  // model-x removal draft was dropped (with note), while r-a priority edit still saves cleanly.
  const routingDiff = diff('routing');
  assert.ok(routingDiff.some((d) => d.cls === 'diff-note' && d.text.includes('model-x')), JSON.stringify(routingDiff));
  assert.ok(!routingDiff.some((d) => d.text.includes('disabled_models - {model: model-x}')), JSON.stringify(routingDiff));
  await click('btn-save-routing');
  assert.ok(lastPost().body.disabled_models.some((d) => d.model === 'model-x'));
  assert.strictEqual(serverRating('r-a').priority, 9);
""")

    def test_rebase_merges_effort_map_per_key_without_clobbering_disjoint_server_edits(self) -> None:
        self._run_plug(r"""
  // Switch r-a to a risk-map effort on server and reload cleanly.
  serverRating('r-a').effort = { small: 'low', normal: 'medium', high: 'high' };
  bump('routing');
  await click('btn-plug-reload');

  // User edits effort.small: low -> medium.
  const smallSel = control('plug-ratings-list', 'r-a small effort');
  smallSel.value = 'medium';
  smallSel.fire('change');
  await settle();

  // Server concurrently edits disjoint key effort.high: high -> xhigh.
  serverRating('r-a').effort.high = 'xhigh';
  bump('routing');

  await click('btn-save-routing');
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));
  await click('btn-plug-feedback-reload');

  // Disjoint edits must merge cleanly with ZERO conflict!
  const d1 = diff('routing');
  assert.deepStrictEqual(d1, [{ text: 'rating r-a.effort.small: low -> medium', cls: '' }]);
  await click('btn-save-routing');
  assert.deepStrictEqual(serverRating('r-a').effort, { small: 'medium', normal: 'medium', high: 'xhigh' });

  // Now test same-key conflict on effort.small while server also edits disjoint effort.normal.
  const smallSel2 = control('plug-ratings-list', 'r-a small effort');
  smallSel2.value = 'high';
  smallSel2.fire('change');
  await settle();

  serverRating('r-a').effort.small = 'low';
  serverRating('r-a').effort.normal = 'high';
  bump('routing');

  await click('btn-save-routing');
  assert.ok(byId('plug-feedback-title').textContent.includes('409'));
  await click('btn-plug-feedback-reload');

  const d2 = diff('routing');
  assert.strictEqual(d2.length, 1);
  assert.strictEqual(d2[0].cls, 'diff-conflict');
  assert.ok(d2[0].text.includes('rating r-a.effort.small'), d2[0].text);
  await click('btn-save-routing');
  assert.deepStrictEqual(serverRating('r-a').effort, { small: 'high', normal: 'high', high: 'xhigh' });
""")

    def test_malformed_snapshot_planes_and_frames_never_kill_polling_loop(self) -> None:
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
}
const nodesById = {};
global.document = {
  readyState: 'complete', documentElement: new FakeNode('html'), addEventListener() {},
  getElementById: (id) => (nodesById[id] = nodesById[id] || new FakeNode('div')),
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = text; return n; }
};
let intervalCb = null;
let intervalCalls = 0;
global.window = {
  location: { search: '' }, localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }),
  setInterval: (fn) => { intervalCb = fn; intervalCalls += 1; return intervalCalls; },
  clearInterval() {}
};
const frames = [
  // Frame 1: non-object JSON payload (bad frame on initial bootstrap!)
  null,
  // Frame 2: planes array containing null, primitive, and malformed seat entries alongside valid agy_native_cloud
  {
    schema_version: 1, generated_at: '2026-12-29T10:00:00Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
    summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 0, workro_24h_runs: 0, anomalies_count: 0 },
    planes: [null, 'bad', 42, { id: 'agy_native_cloud', label: 'AGY 原生云端', inflight: 1, cap: 2, status: 'busy', seats: [null, { node: 'n1', kind: 'light', age_s: 12 }] }],
    anomalies: [null, { kind: 'stale_waiting', severity: 'warn', subject: 'r1', detail: 'ok', age_s: 10 }],
    mainline: { bots_queried: 1, bots_failed: [], needs_you: [null], groups: [null] },
    routing: { active_runs: [null], recent_runs: [null] },
    sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
  }
];
let idx = 0;
global.fetch = async (url) => {
  if (url.startsWith('/api/snapshot')) {
    const payload = frames[Math.min(idx, frames.length - 1)];
    idx += 1;
    return { ok: true, status: 200, json: async () => payload };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};
const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setImmediate(r)); };
"""
            + "\n" + self.page_js
            + r"""
(async () => {
  await settle();
  // Even after bad Frame 1, polling timer MUST have started and offline banner shown.
  assert.ok(typeof intervalCb === 'function', 'polling timer was not started after bad initial frame');
  assert.strictEqual(document.getElementById('offline-banner').hidden, false);

  // Trigger next poll tick with Frame 2 containing null plane/seat/anomaly/group/run entries.
  intervalCb();
  await settle();
  assert.strictEqual(document.getElementById('offline-banner').hidden, true);
  assert.ok(document.getElementById('planes-grid').textContent.includes('AGY 原生云端'));
  assert.ok(document.getElementById('planes-meta').textContent.includes('1 个平面'));
})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
"""
        )
        self._run_node(probe)


class SchemaLiveProbeRouteIntegrationTests(unittest.TestCase):
    """D9-02: route._valid_lanes_config and preflight reject live lanes omitting probe."""

    def test_live_lane_without_probe_fails_closed_in_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            lanes_doc = {
                "stages": [{"name": "build", "placement_constraint": "any"}],
                "lanes": [
                    {
                        "id": "codex-live-noprobes",
                        "agent": "codex",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "dispatch accepted",
                        "reject_codes": [17],
                    }
                ],
            }
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
            self.assertFalse(schema.validate(lanes_doc["lanes"][0], schema.LANE))
            err = route.preflight_lanes_config(cfg_dir)
            self.assertIsNotNone(err)
            self.assertIn("invalid_lanes_config", err)
            self.assertIn("codex-live-noprobes", err)

            lanes_doc["lanes"][0]["probe"] = "entry connectivity"
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
            self.assertTrue(schema.validate(lanes_doc["lanes"][0], schema.LANE))
            self.assertIsNone(route.preflight_lanes_config(cfg_dir))


class Agy15EnvLimitDetectionTests(unittest.TestCase):
    """OPS-AGY15: agy-dispatch.sh recognizes 15-running-environments cap phrases for early exit."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.script_text = AGY_DISPATCH.read_text(encoding="utf-8")
        lim = re.search(r'^C_LIMIT_PHRASES="([^"]+)"$', cls.script_text, re.MULTILINE)
        fat = re.search(r'^C_FATAL_PHRASES="([^"]+)"$', cls.script_text, re.MULTILINE)
        pyw = re.search(r"read -r -d '' PY_WAIT <<'EOT'\n(.*?)\nEOT", cls.script_text, re.DOTALL)
        assert lim and fat and pyw
        cls.limit_phrases = lim.group(1)
        cls.fatal_phrases = fat.group(1)
        cls.py_wait = pyw.group(1)

    def test_bash_syntax_and_phrases_registered(self) -> None:
        chk = subprocess.run(["bash", "-n", str(AGY_DISPATCH)], capture_output=True, text=True, timeout=30)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        low = self.limit_phrases.lower()
        self.assertIn("limit of 15 running environments", low)
        self.assertIn("delete a conversation", low)

    def _parse_screen(self, screen_text: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_txt = str(Path(tmp_dir) / "screen.txt")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "_AW_KEY_SENT": "0",
                "_AW_SECRET_RE": "",
            }
            payload = json.dumps({"ok": True, "result": {"terminal": {"tail": screen_text.splitlines()}}})
            proc = subprocess.run(
                [
                    sys.executable, "-I", "-B", "-c", self.py_wait,
                    "parse_term_read", "AGY-SHIP-OK", out_txt, "workro/t1", "", "",
                    self.limit_phrases, self.fatal_phrases,
                ],
                input=payload, capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout.strip().split()

    def test_parse_term_read_triggers_limit_on_15_env_phrases_and_ignores_busy_or_unrelated(self) -> None:
        for sample in (
            "Error: You have reached the limit of 15 running environments.\n? for shortcuts\n",
            "Limit Of 15 Running Environments reached for this account.\n? for shortcuts\n",
            "Please delete a conversation before starting a new remote agent.\n? for shortcuts\n",
            "Action needed: DELETE A CONVERSATION to free a slot.\n? for shortcuts\n",
        ):
            with self.subTest(sample=sample):
                parts = self._parse_screen(sample)
                self.assertEqual(parts[1], "idle", parts)
                self.assertEqual(parts[3], "limit", parts)

        # Busy screen must NOT trigger limit alert.
        busy_parts = self._parse_screen("limit of 15 running environments\nesc to cancel\n")
        self.assertEqual((busy_parts[1], busy_parts[3]), ("busy", "none"))

        # Unrelated idle screen must NOT trigger limit alert.
        clean_parts = self._parse_screen("All checks passed cleanly.\n? for shortcuts\n")
        self.assertEqual((clean_parts[1], clean_parts[3]), ("idle", "none"))


if __name__ == "__main__":
    unittest.main()
