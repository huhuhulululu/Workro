"""W11-3: live-board fail-closed on unreadable host-reservations and corrupt ledger replay."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

from tests import config_test_dir
from tests._helpers_fake_cli import write_sh_script as _stub
from workro import ops_config

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARD_DIR = REPO_ROOT / "scripts" / "live-board"
EXAMPLES = REPO_ROOT / "config"
_FROZEN_NOW = 1798536600.0


def _load_server_module():
    spec = importlib.util.spec_from_file_location("live_board_server_i598", BOARD_DIR / "live_board_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lbs = _load_server_module()


def _write_private(path: Path, data) -> None:
    raw = data if isinstance(data, bytes) else (
        data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    path.write_bytes(raw)
    path.chmod(0o600)


def _fixture_docs():
    routing = json.loads((EXAMPLES / "routing.json").read_text(encoding="utf-8"))
    lanes = json.loads((EXAMPLES / "lanes.json").read_text(encoding="utf-8"))
    limits = json.loads((EXAMPLES / "limits.json").read_text(encoding="utf-8"))
    for lane in lanes["lanes"]:
        if lane["id"] == "claude-cloud" or (
            lane["status"] == "entry_present_unprobed" and lane["id"] not in ("instabox-vm", "grok-vm")
        ):
            lane["status"] = "live"
    return routing, lanes, limits


class LiveBoardFailClosedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o755)

        root = str(self.root)
        self.workro_bin = _stub(self.bin_dir / "workro", (
            'case "$*" in\n'
            '  *"occupancy show"*) cat "' + root + '/occupancy.json" ;;\n'
            "  doctor*) printf '{\"ok\": true, \"findings\": []}' ;;\n"
            "  *) exit 2 ;;\nesac\n"
        ))
        self.orca_cmd = _stub(self.bin_dir / "orca", 'printf \'{"items": []}\'\n')
        (self.root / "occupancy.json").write_text(
            json.dumps({"ok": True, "now": 0, "hosts": {}}),
            encoding="utf-8",
        )
        for bot in ("bot-alpha",):
            (self.root / f"items-{bot}.json").write_text('{"items": []}', encoding="utf-8")

        routing, lanes, limits = _fixture_docs()
        for name, doc in (("routing.json", routing), ("lanes.json", lanes), ("limits.json", limits)):
            _write_private(self.cfg_dir / name, doc)

        ui_file = self.root / "page.html"
        ui_file.write_text("<!doctype html><title>synthetic</title>", encoding="utf-8")

        _write_private(self.cfg_dir / "live-board.json", {
            "version": 1,
            "host_label": "host-local",
            "bind_host": "127.0.0.1",
            "port": 18030,
            "state_dir": str(self.root / "board-state"),
            "launchd_label": "org.example.aro.live-board",
            "workro_bin": str(self.workro_bin),
            "orca_cmd": str(self.orca_cmd),
            "local_bots": ["bot-alpha"],
            "remote_bots": [],
            "bot_repo_map": {"bot-alpha": "org/app-alpha"},
            "plane_labels": {"local": "本机"},
            "allowed_hosts": [],
            "allowed_host_suffixes": [],
            "cache_ttl_s": 30.0,
            "collection_budget_s": 5.0,
        })
        self.cfg = ops_config.load_live_board_config(config_dir=self.cfg_dir)
        self.collector = lbs.Collector(self.cfg, self.cfg_dir, clock=lambda: _FROZEN_NOW)
        self.addCleanup(self.collector.close)

        with lbs._LEDGER_SEAT_CACHE_LOCK:
            lbs._LEDGER_SEAT_CACHE.clear()
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            lbs._LEDGER_FACTS_CACHE.clear()

    def _open_submit_line(self, *, node: str = "n-reserved") -> str:
        return json.dumps({
            "type": "submit",
            "node": node,
            "attempt": 1,
            "fence": 1,
            "status": "submitted",
            "placement": "claude_cloud",
            "node_type": "review",
            "timestamp": _FROZEN_NOW - 30,
        }) + "\n"

    def _seed_active_entry_engine(self, run_id: str = "active-run-1") -> Path:
        run_dir = self.cfg_dir / "state" / "entry" / run_id
        engine = run_dir / "engine"
        engine.mkdir(parents=True)
        _write_private(run_dir / "journal.json", {
            "run": run_id,
            "repo": "org/app-alpha",
            "risk": "normal",
            "phase": "drive",
            "status": "running",
            "reason": "",
            "wave": 1,
        })
        return engine

    def test_missing_host_reservations_returns_clean_empty(self) -> None:
        path = self.cfg_dir / "host-reservations.json"
        self.assertFalse(os.path.lexists(str(path)))
        self.assertEqual(self.collector._reservation_inflight_seats(now=_FROZEN_NOW), {})

    def test_corrupt_host_reservations_surfaces_reservations_unreadable(self) -> None:
        reg = self.cfg_dir / "host-reservations.json"
        _write_private(reg, "{not-json")
        with self.assertRaises(lbs.CollectError) as exc:
            self.collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "reservations_unreadable")

        snap = self.collector.collect()
        self.assertIn(
            {"source": "host_reservations", "reason": "reservations_unreadable"},
            snap["sources"]["errors"],
        )

    def test_symlink_host_reservations_surfaces_reservations_unreadable(self) -> None:
        target = self.root / "other-registry.json"
        _write_private(target, {"state_dirs": [], "entries": {}})
        reg = self.cfg_dir / "host-reservations.json"
        reg.symlink_to(target)
        with self.assertRaises(lbs.CollectError) as exc:
            self.collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "reservations_unreadable")

    def test_corrupt_ledger_jsonl_surfaces_ledger_unreadable(self) -> None:
        sd = self.root / "peer-state"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line() + "{corrupt-json}\n", encoding="utf-8")
        _write_private(self.cfg_dir / "host-reservations.json", {"state_dirs": [str(sd)], "entries": {}})

        with self.assertRaises(lbs.CollectError) as exc:
            self.collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

        snap = self.collector.collect()
        self.assertIn(
            {"source": "host_reservations", "reason": "ledger_unreadable"},
            snap["sources"]["errors"],
        )

    def test_ledger_replay_exception_surfaces_ledger_unreadable(self) -> None:
        sd = self.root / "replay-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")
        _write_private(self.cfg_dir / "host-reservations.json", {"state_dirs": [str(sd)], "entries": {}})

        with mock.patch.object(lbs.host_reservations, "replay_activity", side_effect=RuntimeError("boom")):
            with self.assertRaises(lbs.CollectError) as exc:
                lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

    def test_corrupt_ledger_does_not_poison_stat_cache(self) -> None:
        sd = self.root / "cache-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(node="n-good"), encoding="utf-8")
        raw = str(ledger)

        first = lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(len(first.get("claude_cloud", [])), 1)

        with open(ledger, "ab") as fh:
            fh.write(b"\n{corrupt-json-line}\n")

        with self.assertRaises(lbs.CollectError):
            lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)

        with lbs._LEDGER_SEAT_CACHE_LOCK:
            cached = lbs._LEDGER_SEAT_CACHE.get(raw)
        self.assertIsNotNone(cached)
        self.assertEqual(len(cached[1]), 1)
        self.assertEqual(cached[1][0][1], "n-good")

        ledger.write_text(self._open_submit_line(node="n-fresh"), encoding="utf-8")
        healed = lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(healed["claude_cloud"][0]["node"], "n-fresh")

    def test_torn_trailing_fragment_without_newline_still_replays_valid_prefix(self) -> None:
        sd = self.root / "torn-tail-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        with ledger.open("wb") as fh:
            fh.write(self._open_submit_line().encode("utf-8"))
            fh.write(b'{"type": "heartbeat", "partial": ')
        seats = lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(len(seats.get("claude_cloud", [])), 1)

    def test_active_entry_symlink_ledger_surfaces_ledger_unreadable_on_collect(self) -> None:
        engine = self._seed_active_entry_engine()
        target = self.root / "other-ledger.jsonl"
        target.write_text(self._open_submit_line(), encoding="utf-8")
        ledger = engine / "ledger.jsonl"
        ledger.symlink_to(target)
        engine_resolved = os.path.realpath(str(engine))
        _write_private(self.cfg_dir / "host-reservations.json", {
            "state_dirs": [engine_resolved],
            "entries": {},
        })

        snap = self.collector.collect()
        self.assertIn(
            {"source": "workro", "reason": "ledger_unreadable"},
            snap["sources"]["errors"],
        )

    def test_active_entry_unopenable_ledger_surfaces_ledger_unreadable_on_collect(self) -> None:
        engine = self._seed_active_entry_engine("active-run-2")
        ledger = engine / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")
        ledger.chmod(0o000)
        self.addCleanup(lambda: ledger.chmod(0o600) if ledger.exists() else None)
        engine_resolved = os.path.realpath(str(engine))
        _write_private(self.cfg_dir / "host-reservations.json", {
            "state_dirs": [engine_resolved],
            "entries": {},
        })

        snap = self.collector.collect()
        self.assertIn(
            {"source": "workro", "reason": "ledger_unreadable"},
            snap["sources"]["errors"],
        )

    def test_lstat_permission_error_raises_ledger_unreadable(self) -> None:
        sd = self.root / "lstat-denied-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")

        with mock.patch.object(os, "lstat", side_effect=PermissionError("denied")):
            with self.assertRaises(lbs.CollectError) as exc:
                lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

    def test_newline_terminated_non_dict_json_raises_ledger_unreadable(self) -> None:
        sd = self.root / "array-line-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line() + "[]\n", encoding="utf-8")
        with self.assertRaises(lbs.CollectError) as exc:
            lbs._read_ledger_inflight_seats(ledger, now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

    def test_failed_inflight_replay_does_not_poison_ledger_facts_cache(self) -> None:
        sd = self.root / "facts-cache-peer"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(node="n-facts"), encoding="utf-8")
        lst = os.lstat(str(ledger))
        facts_key = lbs._ledger_facts_stat_key(str(ledger), lst)

        with mock.patch.object(lbs, "_read_ledger_inflight_seats", side_effect=lbs.CollectError("ledger_unreadable")):
            with self.assertRaises(lbs.CollectError):
                lbs._ledger_facts(ledger, now=_FROZEN_NOW, collect_inflight=True)

        with lbs._LEDGER_FACTS_CACHE_LOCK:
            self.assertNotIn(facts_key, lbs._LEDGER_FACTS_CACHE)
        with lbs._LEDGER_SEAT_CACHE_LOCK:
            self.assertNotIn(str(ledger), lbs._LEDGER_SEAT_CACHE)

    def test_non_object_host_reservations_surfaces_reservations_unreadable_on_collect(self) -> None:
        reg = self.cfg_dir / "host-reservations.json"
        _write_private(reg, "[]")
        snap = self.collector.collect()
        self.assertIn(
            {"source": "host_reservations", "reason": "reservations_unreadable"},
            snap["sources"]["errors"],
        )

    def test_ledger_facts_collect_inflight_raises_on_symlink_without_precheck(self) -> None:
        sd = self.root / "ledger-facts-symlink"
        sd.mkdir()
        target = self.root / "ledger-target.jsonl"
        target.write_text(self._open_submit_line(), encoding="utf-8")
        ledger = sd / "ledger.jsonl"
        ledger.symlink_to(target)
        with self.assertRaises(lbs.CollectError) as exc:
            lbs._ledger_facts(
                ledger, now=_FROZEN_NOW, collect_inflight=True, raise_on_unreadable=True,
            )
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

    def test_ledger_facts_collect_inflight_raises_on_lstat_eio(self) -> None:
        sd = self.root / "ledger-facts-eio"
        sd.mkdir()
        ledger = sd / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")
        real_lstat = os.lstat

        def _lstat(path, *args, **kwargs):
            if os.path.normpath(str(path)) == os.path.normpath(str(ledger)):
                raise OSError(errno.EIO, "I/O error")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", side_effect=_lstat):
            with self.assertRaises(lbs.CollectError) as exc:
                lbs._ledger_facts(
                    ledger, now=_FROZEN_NOW, collect_inflight=True, raise_on_unreadable=True,
                )
        self.assertEqual(exc.exception.reason, "ledger_unreadable")

    def _seed_host_reservations_for_engine(self, engine: Path) -> None:
        engine_resolved = os.path.realpath(str(engine))
        _write_private(self.cfg_dir / "host-reservations.json", {
            "state_dirs": [engine_resolved],
            "entries": {},
        })

    def test_warm_cached_active_run_symlink_ledger_surfaces_ledger_unreadable(self) -> None:
        engine = self._seed_active_entry_engine("warm-cache-symlink")
        ledger = engine / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")
        self._seed_host_reservations_for_engine(engine)

        snap_ok = self.collector.collect()
        self.assertEqual(snap_ok["sources"]["errors"], [])
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            self.assertTrue(any(key[0] == str(ledger) for key in lbs._LEDGER_FACTS_CACHE))

        target = self.root / "warm-cache-symlink-target.jsonl"
        target.write_text(self._open_submit_line(), encoding="utf-8")
        ledger.unlink()
        ledger.symlink_to(target)

        snap_bad = self.collector.collect()
        self.assertIn(
            {"source": "workro", "reason": "ledger_unreadable"},
            snap_bad["sources"]["errors"],
        )

    def test_warm_cached_active_run_lstat_denied_surfaces_ledger_unreadable(self) -> None:
        engine = self._seed_active_entry_engine("warm-cache-lstat")
        ledger = engine / "ledger.jsonl"
        ledger.write_text(self._open_submit_line(), encoding="utf-8")
        self._seed_host_reservations_for_engine(engine)

        snap_ok = self.collector.collect()
        self.assertEqual(snap_ok["sources"]["errors"], [])
        with lbs._LEDGER_FACTS_CACHE_LOCK:
            self.assertTrue(any(key[0] == str(ledger) for key in lbs._LEDGER_FACTS_CACHE))

        real_lstat = os.lstat

        def _lstat(path, *args, **kwargs):
            if os.path.normpath(str(path)) == os.path.normpath(str(ledger)):
                raise PermissionError("denied")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", side_effect=_lstat):
            snap_bad = self.collector.collect()
        self.assertIn(
            {"source": "workro", "reason": "ledger_unreadable"},
            snap_bad["sources"]["errors"],
        )

    def test_completed_run_unreadable_ledger_does_not_abort_active_collect(self) -> None:
        active_engine = self._seed_active_entry_engine("active-healthy")
        active_ledger = active_engine / "ledger.jsonl"
        active_ledger.write_text(self._open_submit_line(node="n-active"), encoding="utf-8")

        done_dir = self.cfg_dir / "state" / "entry" / "done-run-1"
        done_engine = done_dir / "engine"
        done_engine.mkdir(parents=True)
        _write_private(done_dir / "journal.json", {
            "run": "done-run-1",
            "repo": "org/app-alpha",
            "risk": "normal",
            "phase": "done",
            "status": "succeeded",
            "reason": "",
            "wave": 1,
        })
        done_ledger = done_engine / "ledger.jsonl"
        done_ledger.write_text(self._open_submit_line(node="n-done"), encoding="utf-8")
        done_ledger.chmod(0o000)
        self.addCleanup(lambda: done_ledger.chmod(0o600) if done_ledger.exists() else None)

        snap = self.collector.collect()
        self.assertEqual(
            snap["sources"]["errors"],
            [],
            "completed unreadable ledger must not fail closed over healthy active runs",
        )
        active_cards = [c for c in snap["routing"]["active_runs"] if c["run_id"] == "active-healthy"]
        self.assertEqual(len(active_cards), 1)

    def test_host_reservations_lstat_eio_surfaces_reservations_unreadable(self) -> None:
        reg = self.cfg_dir / "host-reservations.json"
        _write_private(reg, {"state_dirs": [], "entries": {}})
        real_lstat = os.lstat

        def _lstat(path, *args, **kwargs):
            if os.path.normpath(str(path)) == os.path.normpath(str(reg)):
                raise OSError(errno.EIO, "I/O error")
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(lbs, "_read_regular", return_value=None):
            with mock.patch.object(os, "lstat", side_effect=_lstat):
                with self.assertRaises(lbs.CollectError) as exc:
                    self.collector._reservation_inflight_seats(now=_FROZEN_NOW)
        self.assertEqual(exc.exception.reason, "reservations_unreadable")


if __name__ == "__main__":
    unittest.main()