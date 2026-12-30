"""Deterministic synthetic tests for the live-board server, its control script, and the grok-vm stage fix."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from xml.etree import ElementTree

from tests.synthetic_shapes import macos_home_path, mail_address, private_host, private_ipv4, tailnet_host, tilde_home_path
from tests.test_live_board_store import _TmpBase, _fixture_docs, _stub, _write_private
from workro import ops_config

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARD_DIR = REPO_ROOT / "scripts" / "live-board"
CTL = BOARD_DIR / "live-board-ctl.sh"
_SYNTH_SK = "sk" + "-" + "synth0000000000000000"
_NAVIGATION = [("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Mode", "navigate"), ("Sec-Fetch-Dest", "document")]


def _load_server_module():
    spec = importlib.util.spec_from_file_location("live_board_server_under_test", BOARD_DIR / "live_board_server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


lbs = _load_server_module()
rcs = lbs.rcs


class _BoardBase(_TmpBase):
    """A config directory with stub workro and orca commands that replay JSON files from the fixture root."""

    def setUp(self) -> None:
        super().setUp()
        root = str(self.root)
        self.workro_bin = _stub(self.bin_dir / "workro", (
            'case "$*" in\n'
            '  *"occupancy show"*) cat "' + root + '/occupancy.json" ;;\n'
            "  doctor*) printf '{\"ok\": true, \"findings\": []}' ;;\n"
            "  *) exit 2 ;;\nesac\n"))
        self.orca_cmd = _stub(self.bin_dir / "orca", (
            'bot="$5"; page=""\n'
            'while [ $# -gt 0 ]; do [ "$1" = --cursor ] && page="-$2"; shift; done\n'
            'echo "$bot$page" >> "' + root + '/orca-calls.txt"\n'
            'if [ -f "' + root + '/slow-$bot" ]; then sleep "$(cat "' + root + '/slow-$bot")"; fi\n'
            'cat "' + root + '/items-$bot$page.json"\n'))
        self.put("occupancy.json", {"ok": True, "now": 0, "hosts": {"host-local": self.host_row()}})
        for bot in ("bot-alpha", "bot-remote"):
            self.put(f"items-{bot}.json", {"items": []})
        self.routing, self.lanes, limits = _fixture_docs()
        for name, doc in (("routing.json", self.routing), ("lanes.json", self.lanes), ("limits.json", limits)):
            _write_private(self.cfg_dir / name, doc)
        self.ui_file = self.root / "page.html"
        self.ui_file.write_text("<!doctype html><title>synthetic</title>", encoding="utf-8")

    def host_row(self, **changes):
        row = {"placements": ["local"], "max_total": 3, "max_heavy": 1, "full": False, "heavy_full": False,
               "engine_seats": [{"node": "node-1", "placement": "local", "kind": "heavy", "age_s": 5}]}
        row.update(changes)
        return row

    def put(self, name: str, doc) -> None:
        (self.root / name).write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")

    def doc(self, **changes):
        base = {
            "version": 1, "host_label": "host-local", "bind_host": "127.0.0.1", "port": 18030,
            "state_dir": str(self.root / "board-state"), "launchd_label": "org.example.aro.live-board",
            "workro_bin": str(self.workro_bin), "orca_cmd": str(self.orca_cmd),
            "local_bots": ["bot-alpha"], "remote_bots": [{"bot": "bot-remote", "environment": "remote-host"}],
            "bot_repo_map": {"bot-alpha": "org/app-alpha"}, "plane_labels": {"local": "本机"},
            "allowed_hosts": ["board.example.org"], "allowed_host_suffixes": ["example.net"],
            "cache_ttl_s": 30.0, "collection_budget_s": 5.0,
        }
        base.update(changes)
        return base

    def load(self, **changes):
        _write_private(self.cfg_dir / "live-board.json", self.doc(**changes))
        return ops_config.load_live_board_config(config_dir=self.cfg_dir)

    def app(self, write: bool = False, **options):
        cfg = options.pop("cfg", None) or self.load()
        options.setdefault("workro_src", str(REPO_ROOT / "src"))
        options.setdefault("catalog_file", str(REPO_ROOT / "catalog" / "model-info.json"))
        app = lbs.BoardApp(cfg, self.cfg_dir, ui_file=options.pop("ui_file", self.ui_file),
                           enable_routing_write=write, **options)
        app.quiet = True
        return app

    def serve(self, app=None, **options):
        self.board = app or self.app(**options)
        server = lbs.make_server(self.board, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.assertEqual(server.server_address[0], "127.0.0.1")
        return server

    def call(self, method, path, headers=(), body=None, host=None):
        """One raw request. Every response, whatever its status, must carry all five security headers."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            names = {name.lower() for name, _ in headers}
            if "host" not in names and host is not False:
                conn.putheader("Host", host or f"127.0.0.1:{self.port}")
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders(body)
            response = conn.getresponse()
            data = response.read()
        finally:
            conn.close()
        for name, value in lbs.SECURITY_HEADERS:
            self.assertEqual(response.getheader(name), value, (method, path, response.status, name))
        return response.status, response, data

    def get_json(self, path, headers=(), host=None):
        status, _, data = self.call("GET", path, headers, host=host)
        return status, json.loads(data)

    def add_run(self, run_id, *, status="running", reason="", phase="drive", events=(), age_s=0):
        run = self.cfg_dir / "state" / "entry" / run_id
        (run / "engine").mkdir(parents=True)
        (run / "goal.md").write_text("GOAL-MARKER " + mail_address(), encoding="utf-8")
        (run / "journal.json").write_text(json.dumps({
            "run": run_id, "repo": "org/app-alpha", "risk": "normal", "phase": phase, "status": status,
            "reason": reason, "wave": 1}), encoding="utf-8")
        (run / "engine" / "ledger.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        stamp = time.time() - age_s
        os.utime(run / "journal.json", (stamp, stamp))


class FailClosedStartTest(_BoardBase):
    def run_main(self, *argv):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = lbs.main(["--workro-config", str(self.cfg_dir), "--once-json", *argv])
        self.assertNotIn(str(self.root), err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_bad_config_stops_the_start_without_echoing_values(self):
        path = self.cfg_dir / "live-board.json"
        self.assertEqual(self.run_main()[0], 2)
        _write_private(path, self.doc(), mode=0o644)
        self.assertIn("file_mode_invalid", self.run_main()[2])
        path.unlink()
        real = self.root / "real.json"
        _write_private(real, self.doc())
        path.symlink_to(real)
        self.assertIn("file_symlink_rejected", self.run_main()[2])
        path.unlink()
        _write_private(path, '{"version": 1,')
        self.assertEqual(self.run_main()[0], 2)
        _write_private(path, self.doc(bind_host="0.0.0.0"))
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("bind_host_not_loopback", err)
        self.assertNotIn("0.0.0.0", err)
        _write_private(path, self.doc(host_label=_SYNTH_SK))
        self.assertNotIn(_SYNTH_SK, self.run_main()[2])

    def test_cli_overrides_pass_the_same_checks(self):
        self.load()
        for argv in (("--host", "0.0.0.0"), ("--bind", "198.51.100.7"), ("--port", "70000"),
                     ("--allowed-hosts", "*.example.org"), ("--workro-bin", "/bin/sh"), ("--cache-ttl", "0.1")):
            self.assertEqual(self.run_main(*argv)[0], 2, argv)

    def test_cli_port_refuses_zero_and_accepts_valid_bounds(self):
        self.load()
        code, _, err = self.run_main("--port", "0")
        self.assertEqual(code, 2)
        self.assertIn("--port", err)
        for bad in ("-1", "65536"):
            self.assertEqual(self.run_main("--port", bad)[0], 2, bad)
        for good in ("1", "65535"):
            self.assertEqual(self.run_main("--port", good)[0], 0, good)

    def test_once_json_prints_the_frozen_snapshot(self):
        self.load()
        code, out, _ = self.run_main("--host", "localhost", "--cache-ttl", "1", "--allowed-hosts", "a.example.org")
        self.assertEqual(code, 0)
        snap = json.loads(out)
        self.assertEqual(set(snap), {"schema_version", "generated_at", "cached", "cache_age_ms", "read_only", "host",
                                     "summary", "planes", "anomalies", "mainline", "routing", "sources"})
        self.assertEqual((snap["schema_version"], snap["read_only"], snap["host"]), (1, True, "host-local"))
        self.assertRegex(snap["generated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual([plane["id"] for plane in snap["planes"]], list(ops_config.CANONICAL_PLANE_IDS))
        by_plane = {plane["id"]: plane for plane in snap["planes"]}
        self.assertEqual(
            (by_plane["local"]["label"], by_plane["codex_cloud"]["label"],
             by_plane["agy_native_cloud"]["label"], by_plane["remote-a"]["label"]),
            ("本机", "GPT 云端", "AGY 原生云端", "远端节点"),
        )
        self.assertEqual(set(snap["planes"][0]), {"id", "label", "placements", "inflight", "cap", "heavy_inflight",
                                                  "heavy_cap", "full", "heavy_full", "status", "seats",
                                                  "mode", "live_lanes", "uncapped"})
        self.assertEqual((snap["planes"][0]["inflight"], snap["planes"][0]["heavy_inflight"],
                          snap["planes"][0]["cap"], snap["planes"][0]["status"]), (1, 1, 3, "busy"))
        self.assertEqual(snap["sources"], {"workro_ok": True, "occupancy_ok": True, "orca_items_ok": True, "errors": []})


class GuardTest(_BoardBase):
    def test_loopback_bind_only(self):
        for good in ("127.0.0.1", "::1", "localhost", " LocalHost "):
            self.assertIn(lbs.validate_loopback_bind(good), lbs.LOOPBACK_HOSTS)
        for bad in ("0.0.0.0", "::", "198.51.100.7", "", None, "board.example.org", "127.0.0.2"):
            with self.assertRaises(ValueError):
                lbs.validate_loopback_bind(bad)
            with self.assertRaises(ValueError):
                lbs.make_server(mock.Mock(), bad, 0)
        with mock.patch.object(lbs.ThreadingHTTPServer, "__init__", return_value=None) as init:
            server = lbs.make_server(mock.Mock(), "::1", 0)
            init.assert_called_once_with(("::1", 0), lbs.Handler)
            self.assertEqual(server.address_family, socket.AF_INET6)

    def test_host_guard(self):
        self.serve()
        long_host = ".".join(["a" * 60] * 4) + ".example.net"
        for host in (f"127.0.0.1:{self.port}", "localhost", "[::1]:65535", "LOCALHOST:80", "board.example.org",
                     "board.example.org:443", "app.example.net", "a.b.example.net:8443"):
            self.assertEqual(self.call("GET", "/api/health", host=host)[0], 200, host)
        for host in ("example.net", "*.example.net", "evil.example.org", "xexample.net", "-bad.example.net",
                     "a..example.net", "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:080", "[::2]", long_host,
                     "board.example.org.", "user@localhost"):
            status, doc = self.get_json("/api/health", host=host)
            self.assertEqual((status, doc["error"]), (403, "forbidden_host"), host)
        twice = [("Host", "localhost"), ("Host", "localhost")]
        self.assertEqual(self.call("GET", "/api/health", twice)[0], 403)
        self.assertEqual(self.call("POST", "/api/snapshot", host="evil.example.org")[0], 403)

    def test_cross_site_reads(self):
        self.serve()
        cross = [("Sec-Fetch-Site", "cross-site")]
        for path in ("/api/health", "/api/snapshot", "/", "/index.html"):
            status, doc = self.get_json(path, cross)
            self.assertEqual((status, doc["error"]), (403, "cross_site_forbidden"), path)
        for path in ("/", "/index.html"):
            status, response, data = self.call("GET", path, _NAVIGATION)
            self.assertEqual((status, response.getheader("Content-Type")), (200, "text/html; charset=utf-8"))
            self.assertIn(b"synthetic", data)
            self.assertEqual(self.call("HEAD", path, _NAVIGATION)[::2], (200, b""))
        self.assertEqual(self.call("GET", "/api/health", _NAVIGATION)[0], 403)
        self.assertEqual(self.call("GET", "/", _NAVIGATION + cross)[0], 403)
        self.assertEqual(self.call("GET", "/", _NAVIGATION + [("Sec-Fetch-Dest", "document")])[0], 403)
        self.assertEqual(self.call("GET", "/", cross + [("Sec-Fetch-Mode", "navigate"), ("Sec-Fetch-Dest", "iframe")])[0], 403)
        self.assertEqual(self.call("POST", "/api/snapshot", cross)[0], 403)
        self.assertEqual(self.call("GET", "/api/health", [("Sec-Fetch-Site", "same-origin")])[0], 200)

    def test_cross_site_case_and_substring_variants_refused(self):
        self.serve()
        for value in ("Cross-Site", "CROSS-SITE", "same-origin, cross-site", "cross-site, same-origin",
                      "x-cross-site-y", "Cross-Site;v=1"):
            status, doc = self.get_json("/api/health", [("Sec-Fetch-Site", value)])
            self.assertEqual((status, doc.get("error")), (403, "cross_site_forbidden"), value)
            nav = [("Sec-Fetch-Site", value), ("Sec-Fetch-Mode", "navigate"), ("Sec-Fetch-Dest", "document")]
            status, _, data = self.call("GET", "/", nav)
            self.assertEqual(status, 403, value)
            self.assertEqual(json.loads(data).get("error"), "cross_site_forbidden", value)
        self.assertEqual(self.call("GET", "/", _NAVIGATION)[0], 200)

    def test_missing_page_methods_and_health(self):
        self.serve(ui_file=self.root / "absent.html")
        status, doc = self.get_json("/")
        self.assertEqual((status, doc["ok"], doc["error"]), (404, False, "ui_missing"))
        self.assertEqual(self.get_json("/api/nothing")[0], 404)
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            status, response, data = self.call(method, "/api/snapshot")
            self.assertEqual((status, response.getheader("Allow")), (405, "GET, HEAD"), method)
            self.assertEqual(json.loads(data)["error"], "method_not_allowed")
        self.assertEqual(self.call("BREW", "/api/health")[0], 501)
        status, health = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual({k: v for k, v in health.items() if k != "uptime_s"}, {
            "ok": True, "read_only": True, "schema_version": 1, "routing_config_api": False, "host": "host-local"})
        self.assertIsInstance(health["uptime_s"], float)
        status, response, data = self.call("HEAD", "/api/health")
        self.assertEqual((status, data), (200, b""))
        self.assertGreater(int(response.getheader("Content-Length")), 0)


class SnapshotTest(_BoardBase):
    def test_cache_refresh_throttle_and_single_flight(self):
        self.serve()
        collector = self.board.collector
        first = self.get_json("/api/snapshot")[1]
        second = self.get_json("/api/snapshot")[1]
        self.assertEqual((first["cached"], second["cached"], collector.collections), (False, True, 1))
        self.assertGreaterEqual(second["cache_age_ms"], 0)
        self.assertEqual(self.get_json("/api/snapshot?refresh=1")[1]["cached"], True)
        self.assertEqual(self.get_json("/api/snapshot?refresh=0")[1]["cached"], True)
        self.assertEqual(collector.collections, 1)
        time.sleep(lbs.MIN_REFRESH_INTERVAL_S + 0.05)
        for flag in ("true", "yes"):
            time.sleep(lbs.MIN_REFRESH_INTERVAL_S + 0.05)
            self.assertEqual(self.get_json("/api/snapshot?refresh=" + flag)[1]["cached"], False)
        self.assertEqual(collector.collections, 3)

        self.put("slow-bot-alpha", "0.4")
        collector.invalidate_cache()
        results = []
        threads = [threading.Thread(target=lambda: results.append(collector.snapshot())) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual((len(results), collector.collections), (6, 4))
        self.assertEqual(sorted(snap["cached"] for snap in results), [False] + [True] * 5)

    def test_slow_remote_bot_is_isolated(self):
        self.put("slow-bot-remote", "30")
        self.put("items-bot-alpha.json", {"items": [{"id": "i1", "title": "t", "status": "in_progress"}]})
        with mock.patch.object(lbs, "REMOTE_BOT_TIMEOUT_S", 0.5):
            started = time.monotonic()
            snap = self.app().collector.snapshot()
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(snap["mainline"]["bots_failed"], ["bot-remote"])
        self.assertEqual(snap["mainline"]["bots_queried"], 2)
        self.assertEqual(snap["summary"]["in_progress_items"], 1)
        self.assertEqual(snap["sources"]["errors"], [{"source": "orca_items:bot-remote", "reason": "timeout"}])
        self.assertEqual((snap["sources"]["orca_items_ok"], snap["sources"]["workro_ok"]), (False, True))
        self.assertEqual([g["ok"] for g in snap["mainline"]["groups"]], [True, False])

    def test_pagination_follows_cursors_once(self):
        self.put("items-bot-alpha.json", {"items": [{"id": "a", "status": "planned"}], "nextCursor": "p2"})
        self.put("items-bot-alpha-p2.json", {"items": [{"id": "b", "status": "todo"}], "next_cursor": "p3"})
        self.put("items-bot-alpha-p3.json", {"items": [{"id": "c", "status": "done"}], "nextCursor": "p2"})
        self.put("items-bot-remote.json", [{"id": "r", "state": "Blocked"}])
        snap = self.app().collector.snapshot()
        calls = (self.root / "orca-calls.txt").read_text().split()
        self.assertEqual(sorted(calls), ["bot-alpha", "bot-alpha-p2", "bot-alpha-p3", "bot-remote"])
        self.assertEqual((snap["summary"]["planned_items"], snap["summary"]["waiting_items"]), (2, 1))
        self.put("items-bot-alpha.json", {"items": [], "nextCursor": "loop"})
        self.put("items-bot-alpha-loop.json", {"items": [], "nextCursor": "loop"})
        (self.root / "orca-calls.txt").unlink()
        self.app().collector.snapshot()
        self.assertEqual((self.root / "orca-calls.txt").read_text().split().count("bot-alpha-loop"), 1)

    def test_all_six_anomaly_kinds(self):
        now = time.time()
        seat = {"node": "node-old", "placement": "local", "kind": "light", "age_s": lbs.SEAT_STARVATION_S + 5}
        self.put("occupancy.json", {"ok": True, "hosts": {"host-local": self.host_row(full=True, engine_seats=[seat])}})
        self.add_run("run-files", status="waiting", reason="awaiting_files", age_s=lbs.FILES_LOCK_S + 60)
        self.add_run("run-churn", events=[{"type": "reject", "node": "n1", "timestamp": now}] * 3)
        self.add_run("run-done", status="done", phase="ship", age_s=60)
        self.add_run("run-old", status="done", phase="ship", age_s=3 * lbs.DAY_S)
        self.put("items-bot-alpha.json", {"items": [
            {"id": "w1", "title": "parked", "status": "waiting", "updatedAt": now - 2 * lbs.DAY_S},
            {"id": "n1", "title": "question", "needsYou": True, "updated_at": int((now - 5 * 3600) * 1000)},
            {"id": "n2", "title": "fresh", "status": "needs-you", "updatedAt": "2999-01-01T00:00:00Z"},
        ]})
        self.put("items-bot-remote.json", "not json")
        snap = self.app().collector.snapshot()
        kinds = sorted(row["kind"] for row in snap["anomalies"])
        self.assertEqual(kinds, ["awaiting_files_lock", "needs_you_overdue", "rework_churn", "seat_full_starvation",
                                 "source_degraded", "stale_waiting"])
        summary = snap["summary"]
        self.assertEqual(summary["anomalies_count"], len(snap["anomalies"]))
        self.assertEqual(summary["needs_you_total"], len(snap["mainline"]["needs_you"]))
        self.assertEqual((summary["needs_you_total"], summary["waiting_items"], summary["workro_active_runs"],
                          summary["workro_24h_runs"]), (2, 1, 2, 3))
        self.assertEqual([card["id"] for card in snap["mainline"]["needs_you"]], ["n1", "n2"])
        self.assertEqual([run["run_id"] for run in snap["routing"]["recent_runs"]], ["run-done"])
        churn = next(run for run in snap["routing"]["active_runs"] if run["run_id"] == "run-churn")
        self.assertEqual(set(churn), {
            "run_id", "repo", "risk", "phase", "status", "reason", "wave", "started_at", "updated_at", "age_s",
            "nodes", "rework_rounds", "placements", "agents", "models", "pr_number", "pr_url", "last_event",
            "last_event_at"})
        self.assertEqual((churn["rework_rounds"], churn["nodes"], churn["last_event"]), (3, 1, "reject"))
        self.assertEqual((snap["planes"][0]["status"], snap["planes"][1]["status"]), ("full", "idle"))
        self.put("occupancy.json", "{}")
        self.assertEqual(self.app().collector.snapshot()["planes"][0]["status"], "unknown")

    def test_pr_url_allowlist(self):
        good = "https://github.com/org/app-alpha/pull/12"
        self.assertEqual(lbs.safe_pr_url(good), good)
        for bad in ("http://github.com/org/app/pull/1", good + "/files", good + "?x=1", good + "#a", " " + good,
                    "https://github.com/org/app/pull/0", "https://github.com/org/app/issues/1",
                    "https://example.org/org/app/pull/1", "https://github.com/acct-77/app/pull/1",
                    "https://github.com/org/app/pull/1\n", "https://" + mail_address("user", "github.com") + "/org/app/pull/1", None, 5):
            self.assertIsNone(lbs.safe_pr_url(bad), bad)
        self.put("items-bot-alpha.json", {"items": [
            {"id": "a", "status": "running", "links": [{"kind": "pr", "ref": "org/app-alpha#12"}]},
            {"id": "b", "status": "running", "pr_url": "https://example.org/org/app/pull/1"},
            {"id": "c", "status": "running", "prUrl": good}]})
        self.add_run("run-pr", events=[{"type": "pr_opened", "node": "n1", "pr_number": 7}])
        snap = self.app().collector.snapshot()
        self.assertEqual([c["pr_url"] for c in snap["mainline"]["groups"][0]["in_progress"]], [good, None, None])
        run = snap["routing"]["active_runs"][0]
        self.assertEqual((run["pr_number"], run["pr_url"]), (7, "https://github.com/org/app-alpha/pull/7"))

    def test_snapshot_redacts_and_skips_private_sources(self):
        shapes = [mail_address(), private_ipv4(), private_ipv4(192, 168, 4, 5, port=8080), tailnet_host(),
                  macos_home_path("synth-op", "work"), tilde_home_path(".ssh", "id_synth"), _SYNTH_SK,
                  "acct-synthetic-77", "MRN 12345678", "123-45-6789", "fd12:3456::1", "Bearer synthetic-token-value",
                  "/tmp/synthetic-dir/file", "-----BEGIN SYNTH BLOCK----- abc -----END SYNTH BLOCK-----"]
        for shape in shapes:
            self.assertNotIn(shape, lbs.sanitize_text("see " + shape + " now"), shape)
        self.assertEqual(lbs.sanitize_text("plain\x00 text\x1b[0m\nnext"), "plain text[0m next")
        self.assertEqual(lbs.sanitize_text("修复 看板 item-12 at 10:30"), "修复 看板 item-12 at 10:30")
        self.assertEqual(lbs.sanitize_text(7), "")
        self.assertEqual(len(lbs.sanitize_text("x" * 500, 40)), 40)
        self.put("items-bot-alpha.json", {"items": [{
            "id": "leak-1", "status": "in_progress", "title": "fix " + " ".join(shapes),
            "description": "DESC-MARKER " + mail_address()}]})
        self.add_run("run-leak", reason="blocked at " + macos_home_path("synth-op", "repo"), events=[
            {"type": "route", "node": "node " + mail_address(), "placement": "local", "agent": "codex",
             "model": "model-x", "account": "ACCOUNT-MARKER", "timestamp": time.time()}])
        seat = {"node": tailnet_host("seat"), "placement": "local", "kind": "light", "age_s": 1,
                "state_dir": macos_home_path("synth-op", "state")}
        self.put("occupancy.json", {"ok": True, "hosts": {"host-local": self.host_row(engine_seats=[seat])}})
        text = json.dumps(self.app().collector.snapshot(), ensure_ascii=False)
        for marker in shapes + ["DESC-MARKER", "GOAL-MARKER", "ACCOUNT-MARKER", "state_dir", str(self.root)]:
            self.assertNotIn(marker, text, marker)
        self.assertIn(lbs.REDACTED, text)
        self.assertIn("model-x", text)

    def test_recent_limit_does_not_hide_waiting_runs_or_reduce_totals(self):
        self.add_run("blocked", status="waiting", reason="awaiting_files", age_s=3600)
        self.add_run("old", status="running", age_s=lbs.DAY_S + 60)
        for i in range(200):
            self.add_run(f"done-{i}", status="done")
        snap = self.app().collector.snapshot()
        self.assertTrue(snap["sources"]["workro_ok"])
        self.assertEqual(snap["summary"]["workro_active_runs"], 2)
        self.assertEqual(snap["summary"]["workro_24h_runs"], 201)
        self.assertEqual(len(snap["routing"]["recent_runs"]), lbs.MAX_RECENT_RUNS)
        self.assertEqual([r["run_id"] for r in snap["routing"]["active_runs"]], ["blocked", "old"])
        self.assertIn(("awaiting_files_lock", "blocked"), [(a["kind"], a["subject"]) for a in snap["anomalies"]])

    def test_runs_read_from_entry_not_runs(self):
        now = time.time()
        self.add_run("run-entry-1", events=[{
            "type": "route", "node": "n1", "placement": "local", "agent": "codex",
            "model": "model-x", "timestamp": now,
        }])
        legacy = self.cfg_dir / "state" / "runs" / "run-legacy-decoy"
        (legacy / "engine").mkdir(parents=True)
        (legacy / "journal.json").write_text(json.dumps({
            "run": "run-legacy-decoy", "repo": "org/app-alpha", "risk": "normal",
            "phase": "drive", "status": "running", "reason": "", "wave": 1,
        }), encoding="utf-8")
        (legacy / "engine" / "ledger.jsonl").write_text("", encoding="utf-8")
        snap = self.app().collector.snapshot()
        self.assertEqual([run["run_id"] for run in snap["routing"]["active_runs"]], ["run-entry-1"])
        self.assertEqual(snap["routing"]["active_runs"][0]["models"], ["model-x"])

    def test_orca_result_envelope_and_next_cursor(self):
        now_ms = int(time.time() * 1000)
        self.put("items-bot-alpha.json", {
            "id": "rpc-1",
            "ok": True,
            "result": {
                "botId": "bot-uid-alpha",
                "botName": "bot-alpha",
                "items": [{
                    "number": 201, "uid": "item-uid-201", "title": "first page item",
                    "status": "in_progress", "createdAt": now_ms - 60_000, "updatedAt": now_ms - 30_000,
                }],
                "counts": {"in_progress": 1, "planned": 1},
                "nextCursor": "page-2",
            },
            "_meta": {"version": 1},
        })
        self.put("items-bot-alpha-page-2.json", {
            "id": "rpc-2",
            "ok": True,
            "result": {
                "botId": "bot-uid-alpha",
                "botName": "bot-alpha",
                "items": [{
                    "number": 202, "uid": "item-uid-202", "title": "second page item",
                    "status": "planned", "createdAt": now_ms - 120_000, "updatedAt": now_ms - 60_000,
                }],
                "counts": {"in_progress": 1, "planned": 1},
                "nextCursor": None,
            },
            "_meta": {"version": 1},
        })
        self.put("items-bot-remote.json", {
            "items": [{
                "number": 301, "uid": "item-uid-301", "title": "top level item",
                "status": "waiting", "createdAt": now_ms - 10_000, "updatedAt": now_ms - 5_000,
            }],
        })
        snap = self.app().collector.snapshot()
        self.assertTrue(snap["sources"]["orca_items_ok"])
        self.assertEqual(snap["mainline"]["bots_failed"], [])
        self.assertEqual((snap["summary"]["in_progress_items"], snap["summary"]["planned_items"],
                          snap["summary"]["waiting_items"]), (1, 1, 1))
        calls = (self.root / "orca-calls.txt").read_text().split()
        self.assertIn("bot-alpha-page-2", calls)
        self.put("items-bot-remote.json", {"id": "rpc-err", "ok": False, "result": {"items": []}, "_meta": {}})
        degraded = self.app().collector.snapshot()
        self.assertEqual(degraded["mainline"]["bots_failed"], ["bot-remote"])
        self.assertFalse(degraded["sources"]["orca_items_ok"])

    def test_real_item_shape_uses_number_as_id_and_ms_timestamps(self):
        frozen_now = 1_700_000_000.0
        now_ms = int(frozen_now * 1000)
        self.put("items-bot-alpha.json", {
            "id": "rpc-items",
            "ok": True,
            "result": {
                "botId": "bot-uid-alpha",
                "botName": "bot-alpha",
                "items": [
                    {"number": 571, "uid": "u-571", "title": "active item", "status": "in_progress",
                     "createdAt": now_ms - 300_000, "updatedAt": now_ms - 120_000},
                    {"number": 572, "uid": "u-572", "title": "waiting item", "status": "waiting",
                     "createdAt": now_ms - 60_000, "updatedAt": None},
                    {"number": 573, "uid": "u-573", "title": "planned item", "status": "planned",
                     "createdAt": now_ms - 90_000, "updatedAt": now_ms - 90_000},
                    {"number": 574, "uid": "u-574", "title": "human check", "status": "needs_you",
                     "createdAt": now_ms - 6 * 3600 * 1000, "updatedAt": now_ms - 5 * 3600 * 1000},
                    {"number": 575, "uid": "u-575", "title": "closed item", "status": "closed",
                     "createdAt": now_ms - 10_000, "updatedAt": now_ms - 5_000},
                    {"number": 576, "uid": "u-576", "title": "done item", "status": "done",
                     "createdAt": now_ms - 10_000, "updatedAt": now_ms - 5_000},
                ],
                "counts": {"in_progress": 1, "waiting": 1, "planned": 1, "needs_you": 1, "closed": 2},
                "nextCursor": None,
            },
            "_meta": {},
        })
        snap = self.app(clock=lambda: frozen_now).collector.snapshot()
        group = snap["mainline"]["groups"][0]
        self.assertEqual((group["in_progress"][0]["id"], group["in_progress"][0]["age_s"],
                          group["in_progress"][0]["updated_at"]), ("571", 120, "2023-11-14T22:11:20Z"))
        self.assertEqual((group["waiting"][0]["id"], group["waiting"][0]["age_s"]), ("572", 60))
        self.assertEqual((group["planned"][0]["id"], group["planned"][0]["age_s"]), ("573", 90))
        self.assertEqual((snap["mainline"]["needs_you"][0]["id"], snap["mainline"]["needs_you"][0]["age_s"]),
                         ("574", 5 * 3600))
        self.assertEqual((snap["summary"]["in_progress_items"], snap["summary"]["waiting_items"],
                          snap["summary"]["planned_items"], snap["summary"]["needs_you_total"]), (1, 1, 1, 1))
        overdue = [row for row in snap["anomalies"] if row["kind"] == "needs_you_overdue"]
        self.assertEqual([row["subject"] for row in overdue], ["574"])

    def test_item_pr_url_from_links(self):
        now_ms = int(time.time() * 1000)
        self.put("items-bot-alpha.json", {
            "id": "rpc-links",
            "ok": True,
            "result": {
                "botId": "bot-uid-alpha",
                "botName": "bot-alpha",
                "items": [
                    {"number": 601, "uid": "u-601", "title": "two prs", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [
                         {"kind": "pr", "ref": "org/app-alpha#10"},
                         {"kind": "doc", "ref": "org/app-alpha#99"},
                         {"kind": "pr", "ref": "org/app-alpha#42"},
                     ]},
                    {"number": 602, "uid": "u-602", "title": "no pr", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "prUrl": "https://github.com/org/app-alpha/pull/12",
                     "links": [{"kind": "issue", "ref": "org/app-alpha#12"}]},
                    {"number": 603, "uid": "u-603", "title": "short ref", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [{"kind": "pr", "ref": "#12"}]},
                    {"number": 604, "uid": "u-604", "title": "url ref", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [{"kind": "pr", "ref": "https://github.com/org/app-alpha/pull/12"}]},
                    {"number": 605, "uid": "u-605", "title": "zero pr", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [{"kind": "pr", "ref": "org/app-alpha#0"}]},
                    {"number": 606, "uid": "u-606", "title": "redacted owner", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [{"kind": "pr", "ref": "acct-77/app-alpha#12"}]},
                    {"number": 607, "uid": "u-607", "title": "last pr bad", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [
                         {"kind": "pr", "ref": "org/app-alpha#12"},
                         {"kind": "pr", "ref": "not-a-pr"},
                     ]},
                    {"number": 608, "uid": "u-608", "title": "dotdot owner", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms,
                     "links": [{"kind": "pr", "ref": "../app-alpha#12"}]},
                    {"number": 609, "uid": "u-609", "title": "empty links", "status": "in_progress",
                     "createdAt": now_ms, "updatedAt": now_ms, "links": [],
                     "pr_url": "https://github.com/org/app-alpha/pull/12"},
                ],
                "counts": {"in_progress": 9},
                "nextCursor": None,
            },
            "_meta": {},
        })
        snap = self.app().collector.snapshot()
        by_id = {card["id"]: card["pr_url"] for card in snap["mainline"]["groups"][0]["in_progress"]}
        self.assertEqual(by_id, {
            "601": "https://github.com/org/app-alpha/pull/42",
            "602": None,
            "603": None,
            "604": None,
            "605": None,
            "606": None,
            "607": None,
            "608": None,
            "609": None,
        })

    def test_sanitize_text_redacts_private_ipv4_before_full_stop(self):
        ip1 = private_ipv4(10, 20, 30, 40)
        ip2 = private_ipv4(192, 168, 4, 5, port=8080)
        ip3 = private_ipv4(172, 16, 1, 2)
        ip4 = private_ipv4(169, 254, 10, 20)
        self.assertEqual(lbs.sanitize_text(f"failed on {ip1}."), f"failed on {lbs.REDACTED}.")
        self.assertEqual(lbs.sanitize_text(f"failed on {ip1}. retry later"), f"failed on {lbs.REDACTED}. retry later")
        self.assertEqual(lbs.sanitize_text(f"seen {ip2}."), f"seen {lbs.REDACTED}.")
        self.assertEqual(lbs.sanitize_text(f"seen {ip2}. next"), f"seen {lbs.REDACTED}. next")
        self.assertEqual(lbs.sanitize_text(f"{ip3}."), f"{lbs.REDACTED}.")
        self.assertEqual(lbs.sanitize_text(f"{ip4}. done"), f"{lbs.REDACTED}. done")
        self.assertEqual(lbs.sanitize_text(f"oid {ip1}.5"), f"oid {ip1}.5")


class RoutingWriteTest(_BoardBase):
    def live(self, target):
        return (self.cfg_dir / rcs.TARGET_FILES[target]).read_bytes()

    def etag(self, target):
        return '"' + hashlib.sha256(self.live(target)).hexdigest() + '"'

    def write_headers(self, body, *, host=None, scheme="http", **changes):
        host = host or f"127.0.0.1:{self.port}"
        headers = {"Host": host, "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors",
                   "Origin": f"{scheme}://{host}", "Content-Type": "application/json; charset=utf-8",
                   "Content-Length": str(len(body)), lbs.CSRF_HEADER: self.board.csrf_token}
        headers.update(changes)
        pairs = []
        for name, value in headers.items():
            pairs += [(name, item) for item in (value if isinstance(value, list) else [value])]
        return [(name, value) for name, value in pairs if value is not None]

    def post(self, action, payload, *, if_match=None, **changes):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        if if_match is not None:
            changes["If-Match"] = if_match
        status, response, data = self.call("POST", "/api/routing-config/" + action,
                                           self.write_headers(body, **changes), body, host=False)
        return status, json.loads(data), response

    def bumped(self):
        ratings = copy.deepcopy(self.routing["ratings"])
        ratings[0]["priority"] += 1
        return ratings

    def test_api_is_off_by_default(self):
        self.serve()
        self.assertFalse(self.get_json("/api/health")[1]["routing_config_api"])
        for path in ("/api/routing-config", "/api/routing-config/catalog"):
            self.assertEqual(self.get_json(path)[0], 404)
        for action in ("save", "rollback"):
            status, doc, _ = self.post(action, {"target": "routing"})
            self.assertEqual((status, doc["error"]), (403, "routing_config_disabled"))
        self.assertEqual(self.board.csrf_token, "")

    def test_read_projection_and_catalog_never_write(self):
        self.serve(write=True)
        before = sorted((p.name, p.stat().st_mtime_ns) for p in self.cfg_dir.iterdir())
        status, view = self.get_json("/api/routing-config")
        self.assertEqual(status, 200)
        self.assertEqual(set(view), {
            "ok", "schema_version", "csrf_token", "version_sha256", "routing_sha256", "lanes_sha256",
            "routing_revision", "lanes_revision", "targets", "backups", "latest_backups", "task_types", "efforts",
            "work_kinds_enum", "groups", "core_disabled_models", "disabled_models", "agent_placement_bans",
            "ratings", "lanes"})
        self.assertRegex(view["csrf_token"], r"^[0-9a-f]{64}$")
        self.assertEqual(view["targets"]["routing"], {"revision": 1, "sha256": view["routing_sha256"],
                                                      "etag": self.etag("routing")})
        self.assertEqual((view["backups"], view["latest_backups"]),
                         ({"routing": [], "lanes": []}, {"routing": None, "lanes": None}))
        self.assertEqual(view["ratings"], self.routing["ratings"])
        self.assertEqual(view["core_disabled_models"], ["auto", "fast", "default", "inherit"])
        self.assertEqual(view["task_types"][:3], ["implement", "review", "diagnose"])
        lanes = {lane["id"]: (lane["toggleable"], lane["toggle_block_reason"]) for lane in view["lanes"]}
        self.assertEqual(lanes["gemini-app"], (False, "lane_forbidden_locked"))
        self.assertEqual(lanes["instabox-vm"], (False, "lane_unprobed_locked"))
        self.assertEqual(lanes["spare-stopped"], (False, "lane_contract_missing"))
        self.assertEqual(lanes["claude-cloud"], (True, None))
        self.assertNotIn("paid_accounts", view)
        status, _, raw = self.call("GET", "/api/routing-config/catalog")
        catalog = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertTrue(catalog["models"])
        self.assertTrue(all(set(row) <= set(lbs.CATALOG_FIELDS) and row["model"] for row in catalog["models"]))
        self.assertFalse(any("evidence" in row or "gaps" in row for row in catalog["models"]))
        self.assertNotIn(b"https://", raw)
        self.assertEqual(before, sorted((p.name, p.stat().st_mtime_ns) for p in self.cfg_dir.iterdir()))
        self.assertTrue(self.get_json("/api/health")[1]["routing_config_api"])

    def test_unreadable_catalog_is_a_503_with_headers(self):
        self.serve(write=True, catalog_file=str(self.root / "absent.json"))
        status, doc = self.get_json("/api/routing-config/catalog")
        self.assertEqual((status, doc["error"]), (503, "catalog_unavailable"))

    def test_each_write_gate_refuses_in_order(self):
        self.serve(write=True)
        payload = {"target": "routing", "ratings": self.bumped()}
        local = f"127.0.0.1:{self.port}"
        cases = [
            ({"Host": "evil.example.org", "Origin": "http://evil.example.org"}, 403, "forbidden_host"),
            ({"Host": [local, local]}, 403, "forbidden_host"),
            ({"Sec-Fetch-Site": None}, 403, "cross_site_forbidden"),
            ({"Sec-Fetch-Site": "cross-site"}, 403, "cross_site_forbidden"),
            ({"Sec-Fetch-Site": "same-site"}, 403, "cross_site_forbidden"),
            ({"Sec-Fetch-Site": ["same-origin", "same-origin"]}, 403, "cross_site_forbidden"),
            ({"Sec-Fetch-Mode": "navigate"}, 403, "cross_site_forbidden"),
            ({"Sec-Fetch-Mode": ["cors", "cors"]}, 403, "cross_site_forbidden"),
            ({"Origin": None}, 403, "origin_mismatch"),
            ({"Origin": "null"}, 403, "origin_mismatch"),
            ({"Origin": "http://localhost:1"}, 403, "origin_mismatch"),
            ({"Origin": f"http://{local}/"}, 403, "origin_mismatch"),
            ({"Origin": f"http://{local}?x=1"}, 403, "origin_mismatch"),
            ({"Origin": f"http://user@{local}"}, 403, "origin_mismatch"),
            ({"Origin": f"ftp://{local}"}, 403, "origin_mismatch"),
            ({"Origin": [f"http://{local}"] * 2}, 403, "origin_mismatch"),
            ({"host": "board.example.org"}, 403, "origin_mismatch"),
            ({"host": "app.example.net"}, 403, "origin_mismatch"),
            ({"Transfer-Encoding": "chunked"}, 411, "length_required"),
            ({"Content-Type": "text/plain"}, 415, "unsupported_media_type"),
            ({"Content-Type": "application/json; charset=latin-1"}, 415, "unsupported_media_type"),
            ({"Content-Type": ["application/json"] * 2}, 415, "unsupported_media_type"),
            ({"Content-Type": None}, 415, "unsupported_media_type"),
            ({"Content-Length": None}, 411, "length_required"),
            ({"Content-Length": "abc"}, 400, "invalid_content_length"),
            ({"Content-Length": "0"}, 400, "invalid_content_length"),
            ({"Content-Length": ["5", "5"]}, 400, "invalid_content_length"),
            ({"Content-Length": str(lbs.MAX_BODY_BYTES + 1)}, 413, "payload_too_large"),
            ({lbs.CSRF_HEADER: None}, 403, "csrf_invalid"),
            ({lbs.CSRF_HEADER: "0" * 64}, 403, "csrf_invalid"),
            ({lbs.CSRF_HEADER: [self.board.csrf_token] * 2}, 403, "csrf_invalid"),
        ]
        before = self.live("routing")
        for changes, want_status, want_code in cases:
            status, doc, _ = self.post("save", payload, if_match=self.etag("routing"), **changes)
            self.assertEqual((status, doc["error"], doc["ok"]), (want_status, want_code, False), changes)
        for raw, code in ((b"{", "invalid_json"), (b'{"target": "routing", "target": "lanes"}', "duplicate_json_key"),
                          (b"[1]", "expected_json_object"), (b'{"a": NaN}', "non_finite_number")):
            status, doc, _ = self.post("save", raw, if_match=self.etag("routing"))
            self.assertEqual((status, doc["error"]), (400, code))
        for path in ("/api/routing-config/save?x=1", "/api/routing-config/save;x", "/api/routing-config/rollback?"):
            body = json.dumps(payload).encode()
            status, response, _ = self.call("POST", path, self.write_headers(body), body, host=False)
            self.assertEqual((status, response.getheader("Allow")), (405, "GET, HEAD"), path)
        self.assertEqual(self.call("PUT", "/api/routing-config/save")[0], 405)
        self.assertEqual(before, self.live("routing"))
        self.assertEqual(self.board.store.list_backups("routing"), [])

    def test_non_loopback_hosts_need_https_origin(self):
        self.serve(write=True)
        for host in ("board.example.org", "app.example.net", "a.b.example.net:8443"):
            self.assertEqual(self.post("save", {"target": "routing"}, host=host)[0], 403, host)
            status, doc, _ = self.post("save", {"target": "routing", "ratings": self.bumped()}, host=host, scheme="https")
            self.assertEqual((status, doc["error"]), (428, "precondition_required"), host)
        status, doc, _ = self.post("save", {"target": "routing", "ratings": self.bumped()},
                                   host=f"localhost:{self.port}", **{"Sec-Fetch-Mode": None})
        self.assertEqual(status, 428)

    def test_preconditions_and_payload_shape(self):
        self.serve(write=True)
        patch = {"target": "routing", "ratings": self.bumped()}
        self.assertEqual(self.post("save", patch)[0], 428)
        stale = '"' + "0" * 64 + '"'
        status, doc, _ = self.post("save", patch, if_match=stale)
        self.assertEqual((status, doc["error"], doc["code"]), (409, "version_conflict", "version_conflict"))
        self.assertEqual(self.post("save", {**patch, "expected_version_sha256": "0" * 64})[0], 409)
        self.assertEqual(self.post("save", {**patch, "expected_revision": 9})[0], 409)
        for bad in ("*", 'W/' + self.etag("routing"), [self.etag("routing")] * 2):
            status, doc, _ = self.post("save", patch, if_match=bad)
            self.assertEqual((status, doc["error"]), (400, "invalid_if_match"), bad)
        etag = self.etag("routing")
        for payload, code in (
            ({"target": "other"}, "invalid_target"), ({"ratings": []}, "invalid_target"),
            ({"target": "routing", "extra": 1}, "unknown_key"), ({"target": "routing"}, "invalid_payload"),
            ({"target": "routing", "doc": []}, "invalid_payload"),
            ({"target": "routing", "doc": self.routing, "ratings": []}, "invalid_payload"),
            ({"target": "routing", "lane_status": {"agy-remote": "live"}}, "invalid_payload"),
            ({"target": "lanes", "ratings": []}, "invalid_payload"),
            ({"target": "routing", "ratings": {}}, "invalid_payload"),
            ({"target": "lanes", "lane_status": {}}, "invalid_payload"),
            ({"target": "lanes", "lane_status": {"agy-remote": 1}}, "invalid_payload"),
            ({"target": "lanes", "lane_status": {"no-such-lane": "live"}}, "unknown_lane"),
        ):
            status, doc, _ = self.post("save", payload, if_match=etag)
            self.assertEqual((status, doc["error"]), (400, code), payload)
        status, doc, _ = self.post("save", {"target": "lanes", "lane_status": {"gemini-app": "stopped"}},
                                   if_match=self.etag("lanes"))
        self.assertEqual((status, doc["error"]), (422, "lane_forbidden_locked"))
        self.assertEqual(self.board.store.list_backups("routing") + self.board.store.list_backups("lanes"), [])

    def test_save_during_collection_invalidates_result_for_waiters(self):
        self.serve(write=True)
        collector = self.board.collector
        collect = collector.collect
        ready, release = threading.Event(), threading.Event()

        def paused_collect():
            snap = collect()
            ready.set()
            if not release.wait(10):
                raise TimeoutError
            return snap

        with mock.patch.object(collector, "collect", paused_collect), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.get_json, "/api/snapshot")
            try:
                self.assertTrue(ready.wait(5))
                self.add_run("after-save")
                status, saved, _ = self.post("save", {"target": "routing", "ratings": self.bumped()},
                                             if_match=self.etag("routing"))
                self.assertEqual(status, 200, saved)
                wait = collector._flight.wait

                def wait_for_first(timeout):
                    release.set()
                    return wait(timeout)

                with mock.patch.object(collector._flight, "wait", wait_for_first):
                    second = self.get_json("/api/snapshot")[1]
            finally:
                release.set()
            self.assertEqual(first.result()[1]["summary"]["workro_active_runs"], 0)
            self.assertEqual(second["summary"]["workro_active_runs"], 1)
            self.assertFalse(second["cached"])
            self.assertTrue(self.get_json("/api/snapshot")[1]["cached"])

    def test_save_invalidates_cache_and_rollback_restores(self):
        self.serve(write=True)
        original = self.live("routing")
        self.assertFalse(self.get_json("/api/snapshot")[1]["cached"])
        self.assertTrue(self.get_json("/api/snapshot")[1]["cached"])
        status, saved, response = self.post("save", {"target": "routing", "ratings": self.bumped()},
                                            if_match=self.etag("routing"))
        self.assertEqual(status, 200, saved)
        self.assertEqual(set(saved), {"ok", "target", "revision", "sha256", "etag", "backup", "pruned"})
        self.assertEqual((saved["revision"], saved["etag"], response.getheader("ETag")),
                         (2, self.etag("routing"), self.etag("routing")))
        self.assertEqual(json.loads(self.live("routing"))["ratings"], self.bumped())
        self.assertEqual({k: v for k, v in json.loads(self.live("routing")).items() if k != "ratings"},
                         {k: v for k, v in self.routing.items() if k != "ratings"})
        self.assertFalse(self.get_json("/api/snapshot")[1]["cached"])
        view = self.get_json("/api/routing-config")[1]
        self.assertEqual((view["latest_backups"]["routing"], view["routing_revision"]), (saved["backup"], 2))

        lanes = copy.deepcopy(self.lanes)
        next(lane for lane in lanes["lanes"] if lane["id"] == "agy-remote")["paused_until"] = None
        status, doc, _ = self.post("save", {"target": "lanes", "doc": lanes, "expected_revision": 1})
        self.assertEqual((status, json.loads(self.live("lanes"))), (200, lanes), doc)

        status, doc, _ = self.post("rollback", {"target": "routing", "backup_ts": "20200101T000000Z"},
                                   if_match=self.etag("routing"))
        self.assertEqual((status, doc["error"]), (404, "backup_missing"))
        for bad in ({"backup_ts": "../x"}, {"backup_name": "lanes.json.bak-ui-20200101T000000Z"}, {"backup_ts": 5},
                    {"backup_name": saved["backup"], "backup_ts": "20200101T000000Z"}, {"extra": 1}):
            self.assertEqual(self.post("rollback", {"target": "routing", **bad}, if_match=self.etag("routing"))[0], 400)
        self.assertEqual(self.post("rollback", {"target": "routing"})[0], 428)
        status, back, _ = self.post("rollback", {"target": "routing", "expected_version_sha256": saved["sha256"]})
        self.assertEqual((status, back["revision"]), (200, 3), back)
        self.assertEqual(self.live("routing"), original)
        stamp = saved["backup"].split(rcs.BACKUP_MARK, 1)[1]
        status, again, _ = self.post("rollback", {"target": "routing", "backup_ts": stamp}, if_match=self.etag("routing"))
        self.assertEqual((status, self.live("routing")), (200, original), again)

    def test_rollback_without_any_backup_is_404(self):
        self.serve(write=True)
        status, doc, _ = self.post("rollback", {"target": "lanes"}, if_match=self.etag("lanes"))
        self.assertEqual((status, doc["error"]), (404, "backup_missing"))

    def test_adding_or_removing_a_rating_is_refused(self):
        self.serve(write=True)
        extra = copy.deepcopy(self.routing["ratings"])
        extra.append({**extra[0], "id": "synthetic-added"})
        removed = [r for r in self.routing["ratings"] if r["id"] != "review-grok"]
        full = {**self.routing, "ratings": extra}
        for payload in ({"ratings": extra}, {"ratings": removed}, {"doc": full}):
            status, doc, _ = self.post("save", {"target": "routing", **payload}, if_match=self.etag("routing"))
            self.assertEqual((status, doc["error"], doc["code"]), (422, "immutable_rating_field", "immutable_rating_field"))
            self.assertTrue(doc["details"]["ratings"])
        self.assertEqual(json.loads(self.live("routing")), self.routing)

    def test_routing_round_trip_preserves_sanitized_sources_without_leaking_secrets(self):
        docs_ban = private_host("docs", "internal") + "/ban"
        docs_rating = private_host("docs", "internal") + "/rating"
        acct_ban = "acct-x"
        acct_rating = "acct-rating-1"
        secret_ban = "ref " + _SYNTH_SK + " " + mail_address()
        path_rating = macos_home_path("synth-op", "routing.md") + " " + private_ipv4()
        routing = copy.deepcopy(self.routing)
        routing["disabled_models"].extend([
            {"model": "legacy-docs-model", "source": docs_ban},
            {"model": "legacy-acct-model", "source": acct_ban},
            {"model": "legacy-secret-model", "source": secret_ban},
        ])
        routing["ratings"][0]["source"] = docs_rating
        routing["ratings"][1]["source"] = acct_rating
        routing["ratings"][2]["source"] = path_rating
        _write_private(self.cfg_dir / "routing.json", routing)

        self.serve(write=True)
        status, view = self.get_json("/api/routing-config")
        self.assertEqual(status, 200)
        view_text = json.dumps(view, ensure_ascii=False)
        for sensitive in (_SYNTH_SK, mail_address(), macos_home_path("synth-op", "routing.md"),
                          private_ipv4(), private_host("docs", "internal"), acct_ban, acct_rating):
            self.assertNotIn(sensitive, view_text, sensitive)

        # Round-trip 1: edit disabled_models only using GET payload verbatim (catches silent source corruption).
        draft_disabled = copy.deepcopy(view["disabled_models"])
        draft_disabled.append({"model": "synthetic-unused-model", "source": "ui-live-board"})
        status, saved, _ = self.post(
            "save",
            {"target": "routing", "disabled_models": draft_disabled,
             "expected_version_sha256": view["targets"]["routing"]["sha256"],
             "expected_revision": view["targets"]["routing"]["revision"]},
            if_match=view["targets"]["routing"]["etag"],
        )
        self.assertEqual(status, 200, saved)
        after_first = json.loads(self.live("routing"))
        by_model = {entry["model"]: entry["source"] for entry in after_first["disabled_models"]}
        self.assertEqual(by_model["legacy-docs-model"], docs_ban)
        self.assertEqual(by_model["legacy-acct-model"], acct_ban)
        self.assertEqual(by_model["legacy-secret-model"], secret_ban)
        self.assertEqual(by_model["synthetic-unused-model"], "ui-live-board")

        # Round-trip 2: edit an unrelated rating's priority and submit both ratings & disabled_models from GET.
        status, view2 = self.get_json("/api/routing-config")
        self.assertEqual(status, 200)
        draft_ratings = copy.deepcopy(view2["ratings"])
        draft_ratings[3]["priority"] += 1
        status, saved2, _ = self.post(
            "save",
            {"target": "routing", "ratings": draft_ratings, "disabled_models": copy.deepcopy(view2["disabled_models"]),
             "expected_version_sha256": view2["targets"]["routing"]["sha256"],
             "expected_revision": view2["targets"]["routing"]["revision"]},
            if_match=view2["targets"]["routing"]["etag"],
        )
        self.assertEqual(status, 200, saved2)
        after_second = json.loads(self.live("routing"))
        self.assertEqual(after_second["ratings"][0]["source"], docs_rating)
        self.assertEqual(after_second["ratings"][1]["source"], acct_rating)
        self.assertEqual(after_second["ratings"][2]["source"], path_rating)
        self.assertEqual(after_second["ratings"][3]["priority"], routing["ratings"][3]["priority"] + 1)
        by_model2 = {entry["model"]: entry["source"] for entry in after_second["disabled_models"]}
        self.assertEqual(by_model2["legacy-docs-model"], docs_ban)
        self.assertEqual(by_model2["legacy-acct-model"], acct_ban)
        self.assertEqual(by_model2["legacy-secret-model"], secret_ban)
        self.assertNotIn(lbs.REDACTED, json.dumps(after_second, ensure_ascii=False))

    def test_routing_save_still_rejects_tampered_immutable_source_and_allows_explicit_disabled_edits(self):
        docs_ban = private_host("docs", "internal") + "/ban"
        docs_rating = private_host("docs", "internal") + "/rating"
        routing = copy.deepcopy(self.routing)
        routing["disabled_models"].append({"model": "legacy-docs-model", "source": docs_ban})
        routing["ratings"][0]["source"] = docs_rating
        _write_private(self.cfg_dir / "routing.json", routing)

        self.serve(write=True)
        _, view = self.get_json("/api/routing-config")
        before = self.live("routing")

        # Tampering with a redacted immutable rating source must still be rejected with 422.
        tampered = copy.deepcopy(view["ratings"])
        tampered[0]["source"] = "tampered-source"
        status, doc, _ = self.post("save", {"target": "routing", "ratings": tampered}, if_match=self.etag("routing"))
        self.assertEqual((status, doc["error"]), (422, "immutable_rating_field"))

        # Replacing an unredacted rating source with [redacted] must also be rejected with 422.
        tampered_unredacted = copy.deepcopy(view["ratings"])
        tampered_unredacted[1]["source"] = lbs.REDACTED
        status, doc, _ = self.post("save", {"target": "routing", "ratings": tampered_unredacted},
                                   if_match=self.etag("routing"))
        self.assertEqual((status, doc["error"]), (422, "immutable_rating_field"))
        self.assertEqual(self.live("routing"), before)

        # Explicitly editing a disabled model's source to a new value must still succeed.
        edited_disabled = copy.deepcopy(view["disabled_models"])
        for entry in edited_disabled:
            if entry["model"] == "legacy-docs-model":
                entry["source"] = "explicit-policy"
        status, saved, _ = self.post("save", {"target": "routing", "disabled_models": edited_disabled},
                                     if_match=self.etag("routing"))
        self.assertEqual(status, 200, saved)
        after_edit = {e["model"]: e["source"] for e in json.loads(self.live("routing"))["disabled_models"]}
        self.assertEqual(after_edit["legacy-docs-model"], "explicit-policy")

        # Removing that disabled model must still succeed.
        pruned = [e for e in edited_disabled if e["model"] != "legacy-docs-model"]
        status, saved2, _ = self.post("save", {"target": "routing", "disabled_models": pruned},
                                      if_match=self.etag("routing"))
        self.assertEqual(status, 200, saved2)
        after_prune = {e["model"] for e in json.loads(self.live("routing"))["disabled_models"]}
        self.assertNotIn("legacy-docs-model", after_prune)


class GrokVmStageTest(_BoardBase):
    """Regression for the grok-vm doctor prerequisite gap noted on the store change."""

    _SAFE = ("PROVIDER_CMD", "LEGION_CLOUD_LANE_FILE", "WORKRO_CLOUD_LANE_FILE",
             "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX", "WORKRO_INSTABOX_KEY_DIR", "WORKRO_VM_STATE_BASE")

    def setUp(self) -> None:
        super().setUp()
        self.record = self.root / "record"
        self.record.mkdir()
        _stub(self.workro_bin, (
            'rec="' + str(self.record) + '"\n'
            'env > "$rec/doctor-env"\nls -a "$WORKRO_CONFIG_DIR" > "$rec/stage-files"\n'
            'if [ -f "$WORKRO_CONFIG_DIR/config.json" ]; then cp "$WORKRO_CONFIG_DIR/config.json" "$rec/config.json"\n'
            '  ls -l "$WORKRO_CONFIG_DIR/config.json" | cut -c1-10 > "$rec/config-mode"; fi\n'
            "printf '{\"ok\": true, \"findings\": []}'\n"))
        self.python_stub = _stub(self.bin_dir / "preflight-python", (
            'env > "' + str(self.record) + '/preflight-env"\n'
            "printf '{\"ok\": true, \"error\": null}'\n"))
        self.provider = self.root / "vendor" / "legacy" / "scripts" / "vm" / "provider.sh"
        self.provider.parent.mkdir(parents=True)
        _stub(self.provider, "exit 0\n")
        self.lane_file = self.root / "cloud-lanes.txt"
        self.lane_file.write_text("org/app-alpha\n", encoding="utf-8")
        self.key_dir = self.root / "keys"
        self.key_dir.mkdir(mode=0o700)
        self.key_dir.chmod(0o700)
        _write_private(self.key_dir / "acct1", "synthetic\n")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PROVIDER_CMD": str(self.provider),
            "LEGION_CLOUD_LANE_FILE": str(self.lane_file), "WORKRO_CLOUD_LANE_FILE": str(self.lane_file),
            "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX": "synthetic.prefix", "WORKRO_INSTABOX_KEY_DIR": str(self.key_dir),
            "WORKRO_VM_STATE_BASE": str(self.root / "vm-state"),
            "GATEWAY_CREDENTIAL": "synthetic-value", "WORKRO_SRC": "/opt/workro-example/src", "SSH_AUTH_SOCK": "/opt/x/sock",
            "WORKRO_CONFIG_DIR": "/opt/workro-example/live", "VM_STATE": "/opt/workro-example/vm",
        }

    def store(self, **options):
        options.setdefault("env", self.env)
        return rcs.RoutingConfigStore(self.cfg_dir, workro_bin=self.workro_bin, workro_src=REPO_ROOT / "src",
                                      catalog_file=REPO_ROOT / "catalog" / "model-info.json", **options)

    def save(self, store, step=1):
        doc = copy.deepcopy(self.routing)
        doc["ratings"][0]["priority"] += step
        sha = hashlib.sha256((self.cfg_dir / "routing.json").read_bytes()).hexdigest()
        return store.save("routing", doc, expected_version_sha256=sha)

    def env_names(self, name):
        return {line.split("=", 1)[0] for line in (self.record / name).read_text().splitlines() if "=" in line}

    def test_only_vm_provider_cmd_is_staged_from_config_json(self):
        _write_private(self.cfg_dir / "config.json", {
            "vm_provider_cmd": str(self.provider), "vm_lease_entry": "/opt/x/lease", "gateway_cmd": "/opt/x/gateway",
            "gateway_prefix": "synthetic", "note": "SECRET-MARKER"})
        self.save(self.store(python_bin=str(self.python_stub)))
        self.assertEqual(
            json.loads((self.record / "config.json").read_text()),
            {"vm_provider_cmd": str(self.provider), "gateway_cmd": "/opt/x/gateway", "gateway_prefix": "synthetic"},
        )
        self.assertEqual((self.record / "config-mode").read_text().strip(), "-rw-------")
        self.assertEqual(rcs.STAGE_COPY_ALLOWLIST[0], "routing.json")
        self.assertNotIn("config.json", rcs.STAGE_COPY_ALLOWLIST)
        shell_noise = {"PWD", "SHLVL", "_", "OLDPWD"}
        base = {"PATH", "WORKRO_CONFIG_DIR"}
        self.assertEqual(
            self.env_names("doctor-env") - shell_noise,
            base | set(self._SAFE) | {"WORKRO_DOCTOR_NO_GATEWAY_EXEC"},
        )
        self.assertEqual(self.env_names("preflight-env") - shell_noise, base)
        doctor_env = (self.record / "doctor-env").read_text()
        self.assertNotIn("synthetic-value", doctor_env)
        self.assertNotIn("/opt/workro-example/live", doctor_env)
        self.assertEqual(rcs._CHILD_ENV_KEEP, ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"))

    def test_config_json_without_the_key_or_unsafe_is_not_staged(self):
        for doc in ({}, {"note": "SECRET-MARKER"}, {"vm_lease_entry": "/opt/x/lease"},
                    {"vm_provider_cmd": ""}, {"vm_provider_cmd": 5}, {"gateway_cmd": ""}):
            _write_private(self.cfg_dir / "config.json", doc)
            self.save(self.store(python_bin=str(self.python_stub)))
            self.assertNotIn("config.json", (self.record / "stage-files").read_text().split(), doc)
        before = (self.cfg_dir / "routing.json").read_bytes()
        for mode, raw, code in ((0o644, "{}", "file_mode_invalid"), (0o600, "{", "invalid_json")):
            _write_private(self.cfg_dir / "config.json", raw, mode)
            with self.assertRaises(rcs.RoutingConfigError) as caught:
                self.save(self.store(python_bin=str(self.python_stub)))
            self.assertEqual(caught.exception.code, code)
        (self.cfg_dir / "config.json").unlink()
        (self.cfg_dir / "config.json").symlink_to(self.cfg_dir / "limits.json")
        with self.assertRaises(rcs.RoutingConfigError) as caught:
            self.save(self.store(python_bin=str(self.python_stub)))
        self.assertEqual(caught.exception.code, "symlink_rejected")
        self.assertEqual(before, (self.cfg_dir / "routing.json").read_bytes())

    def test_real_doctor_accepts_the_grok_vm_lane_through_the_stage(self):
        self.assertIn("grok-vm", [lane["id"] for lane in self.lanes["lanes"]])
        _write_private(self.cfg_dir / "config.json", {"vm_provider_cmd": str(self.provider), "note": "x"})
        code = ("import json, sys; from workro import doctor; "
                "rows = [f for f in doctor.run_doctor()['findings'] if f['check'] == 'grok_vm_prerequisites']; "
                "print(json.dumps({'ok': not rows, 'findings': rows})); sys.exit(1 if rows else 0)")
        _stub(self.workro_bin, 'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable
              + '" -B -c "' + code + '"\n')
        self.assertEqual(self.save(self.store())["revision"], 2)
        for missing in ("WORKRO_INSTABOX_KEY_DIR", "LEGION_CLOUD_LANE_FILE"):
            env = {k: v for k, v in self.env.items() if k != missing and k != "WORKRO_CLOUD_LANE_FILE"}
            with self.assertRaises(rcs.RoutingConfigError) as caught:
                self.save(self.store(env=env), step=2)
            self.assertEqual((caught.exception.code, caught.exception.details["checks"]),
                             ("doctor_rejected", ["grok_vm_prerequisites"]))
        _write_private(self.cfg_dir / "config.json", {"note": "x"})
        with self.assertRaises(rcs.RoutingConfigError) as caught:
            self.save(self.store(), step=2)
        self.assertEqual(caught.exception.code, "doctor_rejected")


class ControlScriptTest(_BoardBase):
    def setUp(self) -> None:
        super().setUp()
        self.put("items-bot-remote.json", {"items": []})
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.free_port = probe.getsockname()[1]
        self.load(port=self.free_port)
        self.state_dir = self.root / "board-state"

    def ctl(self, *argv, env=None, timeout=90):
        base = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_BOARD_")}
        base.update(env or {})
        return subprocess.run(["bash", str(CTL), *argv, "--workro-config", str(self.cfg_dir)],
                              capture_output=True, text=True, timeout=timeout, env=base)

    def test_script_mode_and_help(self):
        self.assertEqual(CTL.stat().st_mode & 0o111, 0o111)
        out = subprocess.run(["bash", str(CTL), "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0)
        for word in ("start", "stop", "restart", "status", "smoke", "print-plist", "--ephemeral",
                     "--disable-routing-write", "LIVE_BOARD_SERVER_SCRIPT"):
            self.assertIn(word, out.stdout)
        self.assertEqual(subprocess.run(["bash", str(CTL), "explode"], capture_output=True, timeout=30).returncode, 64)

    def test_print_plist_is_valid_and_materializes(self):
        home = self.root / "home"
        tools = {"agy": ".local/bin", "claude": ".local/bin", "cursor-agent": ".local/bin", "grok": ".local/bin",
                 "codex": ".local/bin", "orca": ".config/orca/cli/bin"}
        for name, folder in tools.items():
            (home / folder).mkdir(parents=True, exist_ok=True)
            _stub(home / folder / name, "exit 0\n")
        out = self.ctl("print-plist", "--state-dir", str(home / "state"), env={"HOME": str(home)})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(ElementTree.fromstring(out.stdout).tag, "plist")
        doc = plistlib.loads(out.stdout.encode("utf-8"))
        self.assertEqual((doc["Label"], doc["Umask"]), ("org.example.aro.live-board", 63))
        args = doc["ProgramArguments"]
        self.assertEqual(args[args.index("--port") + 1], str(self.free_port))
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertNotIn("--enable-routing-write", args)
        path = doc["EnvironmentVariables"]["PATH"]
        self.assertTrue(path.startswith("$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"))
        self.assertEqual(doc["StandardOutPath"], "$HOME/state/server.log")
        self.assertNotIn(str(home), out.stdout)
        self.assertIn("launchd does not expand $HOME", out.stdout)
        self.assertFalse((home / "Library").exists())

        def materialize(value):
            if isinstance(value, str):
                return value.replace("$HOME", str(home))
            if isinstance(value, list):
                return [materialize(item) for item in value]
            if isinstance(value, dict):
                return {key: materialize(item) for key, item in value.items()}
            return value

        real = plistlib.loads(plistlib.dumps(materialize(doc)))
        self.assertNotIn("$HOME", json.dumps(real))
        real_path = real["EnvironmentVariables"]["PATH"]
        parts = real_path.split(":")
        self.assertTrue(all(os.path.isabs(part) for part in parts))
        for required in (str(home / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                         str(home / ".config/orca/cli/bin")):
            self.assertIn(required, parts)
        probe = _stub(home / ".config/orca/cli/bin" / "orca-synth-probe", "exit 0\n")
        self.assertIsNone(shutil.which(probe.name, path=path))
        self.assertEqual(shutil.which(probe.name, path=real_path), str(probe))
        home_path = ":".join(part for part in parts if part == str(home) or part.startswith(str(home) + os.sep))
        for name, folder in tools.items():
            self.assertEqual(shutil.which(name, path=home_path), str(home / folder / name))
            found = shutil.which(name, path=real_path)
            self.assertIsNotNone(found, name)
            self.assertIn(os.path.dirname(found), parts[:parts.index(str(home / folder)) + 1], (name, found))
        on = self.ctl("print-plist", "--enable-routing-write", env={"HOME": str(home)})
        self.assertIn("--enable-routing-write", plistlib.loads(on.stdout.encode("utf-8"))["ProgramArguments"])

    def test_refuses_non_loopback_host_bad_port_and_bad_config(self):
        for argv in (("status", "--host", "0.0.0.0"), ("start", "--host", "198.51.100.7"), ("status", "--port", "0"),
                     ("status", "--port", "70000"), ("print-plist", "--port", "x")):
            out = self.ctl(*argv)
            self.assertEqual(out.returncode, 1, argv)
            self.assertFalse(self.state_dir.exists())
        self.assertIn("loopback", self.ctl("status", "--host", "0.0.0.0").stderr)
        (self.cfg_dir / "live-board.json").chmod(0o644)
        out = self.ctl("status")
        self.assertEqual(out.returncode, 2)
        self.assertIn("file_mode_invalid", out.stderr)
        self.assertNotIn(str(self.root), out.stderr)

    def test_stop_never_signals_a_process_it_cannot_verify(self):
        self.state_dir.mkdir(mode=0o700)
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lstart = subprocess.run(["ps", "-o", "lstart=", "-p", str(other.pid)], capture_output=True, text=True).stdout
        for port, started in ((self.free_port, " ".join(lstart.split())), (self.free_port + 1, "never"),
                              (self.free_port, "Thu Jan  1 00:00:00 1970")):
            (self.state_dir / "server.pid").write_text(f"{other.pid}\n{port}\n{started}\n", encoding="utf-8")
            out = self.ctl("stop")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("no signal sent", out.stdout)
            self.assertIsNone(other.poll())
            self.assertFalse((self.state_dir / "server.pid").exists())
        self.assertEqual(self.ctl("status").returncode, 3)
        self.assertFalse((self.state_dir / "ctl.lock").exists())

    def test_stale_lock_recovery_is_exclusive_through_cleanup(self):
        lock = self.state_dir / "ctl.lock"
        lock.mkdir(parents=True, mode=0o700)
        _write_private(lock / "pid", "99999999")
        _write_private(self.state_dir / "server.pid", "invalid")
        probe = self.root / "probe.py"
        probe.write_text("""import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("locked")
else:
    print("unlocked")
""", encoding="utf-8")
        _stub(self.bin_dir / "rm", f'python3 -I -B "{probe}" "{self.state_dir}" >> "{self.root}/checks"\n'
              'exec /bin/rm "$@"\n')
        result = self.ctl("stop", env={"PATH": str(self.bin_dir) + os.pathsep + os.environ["PATH"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "checks").read_text().splitlines(), ["locked"] * 3)
        self.assertFalse(lock.exists())

    def test_stop_refuses_archive_script_with_matching_port_and_lstart(self):
        self.state_dir.mkdir(mode=0o700)
        archive = self.root / "archive_live_board_server.py"
        archive.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        spaced = self.root / "archive live_board_server.py"
        shutil.copyfile(archive, spaced)
        other = self.root / "other_runner.py"
        other.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        cases = (
            [sys.executable, "-I", "-B", str(archive), "--host", "127.0.0.1", "--port", str(self.free_port)],
            [sys.executable, "-I", "-B", str(spaced), "--host", "127.0.0.1", "--port", str(self.free_port)],
            [sys.executable, "-I", "-B", str(other), "--arg", str(self.root / "live_board_server.py"),
             "--port", str(self.free_port)],
        )
        for argv in cases:
            proc = subprocess.Popen(argv)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            lstart = subprocess.run(
                ["ps", "-ww", "-o", "lstart=", "-p", str(proc.pid)], capture_output=True, text=True,
            ).stdout
            started = " ".join(lstart.split())
            (self.state_dir / "server.pid").write_text(f"{proc.pid}\n{self.free_port}\n{started}\n", encoding="utf-8")
            self.assertEqual(self.ctl("status").returncode, 3, argv)
            out = self.ctl("stop")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("no signal sent", out.stdout, argv)
            self.assertIsNone(proc.poll(), argv)
            self.assertFalse((self.state_dir / "server.pid").exists())

    def test_ephemeral_smoke_passes_without_the_page_file(self):
        self.assertTrue((BOARD_DIR / "index.html").is_file())
        scratch = self.root / "scratch"
        scratch.mkdir()
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("LIVE_BOARD_")}
        clean_env["TMPDIR"] = str(scratch)
        out = subprocess.run(["bash", str(CTL), "smoke", "--ephemeral"], capture_output=True, text=True, timeout=120,
                             env=clean_env)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "smoke ok"), out.stderr)
        self.assertEqual(list(scratch.iterdir()), [])
        with_cfg = self.ctl("smoke", "--ephemeral", "--enable-routing-write", env={"TMPDIR": str(scratch)})
        self.assertEqual(with_cfg.returncode, 0, with_cfg.stderr)
        self.assertEqual(list(scratch.iterdir()), [])
        self.assertFalse(self.state_dir.exists())

    def assert_process_gone(self, pid: int) -> None:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        self.assertTrue(not state or state.startswith("Z"), f"pid {pid} still alive with state {state!r}")

    @mock.patch.dict(os.environ, COLUMNS="40")
    def test_start_status_stop_lifecycle(self):
        self.addCleanup(self.ctl, "stop")
        started = self.ctl("start")
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertIn(f"port={self.free_port}", started.stdout)
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode), 0o700)
        for name in ("server.pid", "server.log"):
            self.assertEqual(stat.S_IMODE((self.state_dir / name).stat().st_mode), 0o600, name)
        pid = int((self.state_dir / "server.pid").read_text().splitlines()[0])
        status = self.ctl("status")
        self.assertEqual((status.returncode, status.stdout.strip()), (0, f"running pid={pid} port={self.free_port}"))
        self.assertIn("already running", self.ctl("start").stdout)
        self.port = self.free_port
        self.assertEqual(self.get_json("/api/health")[1]["routing_config_api"], False)
        page_status, page_response, _ = self.call("GET", "/")
        self.assertEqual((page_status, page_response.getheader("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertEqual(self.ctl("smoke").returncode, 0)
        stopped = self.ctl("stop")
        self.assertEqual((stopped.returncode, stopped.stdout.strip()), (0, "stopped"))
        self.assert_process_gone(pid)
        self.assertEqual(self.ctl("status").returncode, 3)
        self.assertEqual(self.ctl("stop").stdout.strip(), "not running")
        self.assertEqual(sorted(p.name for p in self.state_dir.iterdir()), ["server.log"])


if __name__ == "__main__":
    unittest.main()
