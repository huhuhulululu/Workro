"""Item 578 Card T7 tests: cloud/VM plane status, caps, inflight seats, and UI rendering."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.test_live_board_server import _BoardBase, lbs
from tests.test_live_board_store import _write_private
from tests.test_live_board_ui import INDEX_HTML, extract_non_json_scripts
from workro import dispatch

_FROZEN_NOW = 1_700_000_000.0


def _workstation_lanes() -> dict:
    return {
        "stages": [
            {"name": "build", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
            {"name": "verify", "placement_constraint": "local_only"},
        ],
        "lanes": [
            {"id": "codex-local", "agent": "codex", "placement": "local", "status": "live"},
            {"id": "codex-remote", "agent": "codex", "placement": "remote-a", "status": "live"},
            {"id": "agy-cloud", "agent": "agy", "placement": "agy_cloud", "status": "live"},
            {"id": "claude-cloud", "agent": "claude", "placement": "claude_cloud", "status": "live"},
            {"id": "cursor-cloud", "agent": "cursor", "placement": "cursor_cloud", "status": "live"},
            {"id": "agy-native", "agent": "agy", "placement": "agy_native_cloud", "status": "live"},
            {"id": "deepseek-vm", "agent": "vm", "placement": "vm_free", "status": "live"},
            {"id": "grok-vm", "agent": "grok", "placement": "vm_pro", "status": "entry_present_unprobed"},
            {"id": "instabox-vm", "agent": "vm", "placement": "vm_pro", "status": "stopped"},
        ],
    }


def _workstation_limits() -> dict:
    return {
        "hosts": {
            "host-local": {"placements": ["local"], "max_total": 3, "max_heavy": 1},
            "host-remote": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1},
        },
        "plane_caps": {
            "value": {"local": 3, "remote": 2, "vm": 2, "cloud": None},
            "source": "fixture",
        },
        "max_inflight_dispatches_by_placement": {
            "value": {"vm_free": 2},
            "source": "fixture",
        },
        "max_inflight_dispatches_by_lane": {
            "value": {"agy-native": 4},
            "source": "fixture",
        },
    }


class CloudVmPlanesCollectorTest(_BoardBase):
    """Backend tests for non-host cloud/VM plane status, caps, inflight seats, and fallbacks."""

    def setUp(self) -> None:
        super().setUp()
        _write_private(self.cfg_dir / "lanes.json", _workstation_lanes())
        _write_private(self.cfg_dir / "limits.json", _workstation_limits())
        self.put(
            "occupancy.json",
            {
                "ok": True,
                "now": int(_FROZEN_NOW),
                "hosts": {
                    "host-local": self.host_row(),
                    "host-remote": {
                        "placements": ["remote-a", "agy_cloud"],
                        "max_total": 2,
                        "max_heavy": 1,
                        "full": False,
                        "heavy_full": False,
                        "engine_seats": [],
                    },
                },
            },
        )

    def _planes_by_id(self) -> dict:
        snap = self.app(clock=lambda: _FROZEN_NOW).collector.snapshot()
        return {plane["id"]: plane for plane in snap["planes"]}

    def test_workstation_fixture_distinguishes_host_live_cloud_capped_and_disabled_planes(self) -> None:
        by_id = self._planes_by_id()

        # Host-backed planes preserve exact host-seat behavior and report mode == "host".
        self.assertEqual(by_id["local"]["mode"], "host")
        self.assertEqual(
            (by_id["local"]["inflight"], by_id["local"]["cap"], by_id["local"]["heavy_inflight"],
             by_id["local"]["heavy_cap"], by_id["local"]["status"], by_id["local"]["uncapped"]),
            (1, 3, 1, 1, "busy", False),
        )
        self.assertEqual(by_id["local"]["live_lanes"], 1)

        for host_plane in ("remote-a", "agy_cloud"):
            self.assertEqual(by_id[host_plane]["mode"], "host")
            self.assertEqual((by_id[host_plane]["cap"], by_id[host_plane]["status"], by_id[host_plane]["uncapped"]),
                             (2, "idle", False))
            self.assertEqual(by_id[host_plane]["live_lanes"], 1)

        # Uncapped live cloud planes: never "unmapped"!
        for cloud_plane in ("claude_cloud", "cursor_cloud"):
            row = by_id[cloud_plane]
            self.assertEqual(row["mode"], "cloud")
            self.assertEqual(row["status"], "idle")
            self.assertIsNone(row["cap"])
            self.assertTrue(row["uncapped"])
            self.assertFalse(row["full"])
            self.assertGreaterEqual(row["live_lanes"], 1)

        # Capped cloud/VM planes derive cap from limits.json lane/placement caps.
        native = by_id["agy_native_cloud"]
        self.assertEqual(
            (native["mode"], native["status"], native["cap"], native["uncapped"], native["live_lanes"], native["inflight"]),
            ("cloud", "idle", 4, False, 1, 0),
        )
        vm_free = by_id["vm_free"]
        self.assertEqual(
            (vm_free["mode"], vm_free["status"], vm_free["cap"], vm_free["uncapped"], vm_free["live_lanes"], vm_free["inflight"]),
            ("cloud", "idle", 2, False, 1, 0),
        )

        # Disabled/unprobed plane with 0 live lanes reports "disabled" (never "unmapped").
        vm_pro = by_id["vm_pro"]
        self.assertEqual(
            (vm_pro["mode"], vm_pro["status"], vm_pro["cap"], vm_pro["uncapped"], vm_pro["live_lanes"], vm_pro["full"]),
            ("cloud", "disabled", 0, False, 0, False),
        )

    def test_active_inflight_dispatches_update_busy_full_and_idle_on_cloud_planes(self) -> None:
        # 1 open submit on agy_native_cloud -> busy (1 / 4)
        self.add_run(
            "run-native-1",
            events=[
                {"type": "route", "node": "n-native-1", "placement": "agy_native_cloud", "lane": "agy-native",
                 "fence": 1, "timestamp": _FROZEN_NOW - 120},
                {"type": "submit", "node": "n-native-1", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "agy_native_cloud", "node_type": "implement", "sample_ref": "ctx-1",
                 "timestamp": _FROZEN_NOW - 90},
            ],
        )
        # 1 open submit on uncapped claude_cloud -> busy (1 / uncapped), never full
        self.add_run(
            "run-claude-1",
            events=[
                {"type": "submit", "node": "n-claude-1", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "claude_cloud", "node_type": "review", "sample_ref": "ctx-c1",
                 "timestamp": _FROZEN_NOW - 30},
            ],
        )
        # Finished run in entry should not count as inflight
        self.add_run(
            "run-done-native",
            status="done",
            events=[
                {"type": "submit", "node": "n-old", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "agy_native_cloud", "sample_ref": "ctx-old", "timestamp": _FROZEN_NOW - 300},
            ],
        )
        by_id = self._planes_by_id()
        native = by_id["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["status"], native["full"]), (1, 4, "busy", False))
        self.assertEqual(native["seats"], [{"node": "n-native-1", "placement": "agy_native_cloud", "kind": "heavy", "age_s": 90}])

        claude = by_id["claude_cloud"]
        self.assertEqual((claude["inflight"], claude["cap"], claude["uncapped"], claude["status"], claude["full"]),
                         (1, None, True, "busy", False))
        self.assertEqual(claude["seats"], [{"node": "n-claude-1", "placement": "claude_cloud", "kind": "light", "age_s": 30}])

        # Fill agy_native_cloud to cap (4) -> full
        self.add_run(
            "run-native-2",
            events=[
                {"type": "submit", "node": f"n-native-{i}", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "agy_native_cloud", "lane": "agy-native", "sample_ref": f"ctx-{i}",
                 "timestamp": _FROZEN_NOW - 60}
                for i in (2, 3, 4)
            ],
        )
        by_id = self._planes_by_id()
        native = by_id["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["status"], native["full"]), (4, 4, "full", True))

        # Settling one submission with a receipt brings it back to busy (3 / 4)
        ledger_path = self.cfg_dir / "state" / "entry" / "run-native-1" / "engine" / "ledger.jsonl"
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "receipt", "node": "n-native-1", "attempt": 1, "fence": 1,
                "placement": "agy_native_cloud", "sample_ref": "ctx-1",
                "status": "completed", "exit_code": 0, "timestamp": _FROZEN_NOW - 10,
            }) + "\n")
        by_id = self._planes_by_id()
        native = by_id["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["status"], native["full"]), (3, 4, "busy", False))

    def test_host_reservations_registered_ledgers_and_deduplication(self) -> None:
        # Standalone run directory registered in host-reservations.json (not under state/entry)
        standalone = self.root / "standalone-run"
        standalone.mkdir()
        (standalone / "ledger.jsonl").write_text(
            json.dumps({
                "type": "submit", "node": "n-vm-standalone", "attempt": 1, "fence": 1,
                "status": "submitted", "placement": "vm_free", "timestamp": _FROZEN_NOW - 45,
            }) + "\n" + json.dumps({
                "type": "unknown_submitted", "node": "n-vm-unknown",
                "placement": "vm_free", "timestamp": _FROZEN_NOW - 20,
            }) + "\n",
            encoding="utf-8",
        )
        # Also create an active entry run and list BOTH in host-reservations.json to verify zero double-counting.
        self.add_run(
            "run-entry-claude",
            events=[
                {"type": "submit", "node": "n-entry-c", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "claude_cloud", "timestamp": _FROZEN_NOW - 15},
            ],
        )
        entry_engine = str(self.cfg_dir / "state" / "entry" / "run-entry-claude" / "engine")
        _write_private(
            self.cfg_dir / "host-reservations.json",
            {"state_dirs": [str(standalone), entry_engine], "entries": {}},
        )
        by_id = self._planes_by_id()
        vm_free = by_id["vm_free"]
        self.assertEqual((vm_free["inflight"], vm_free["cap"], vm_free["status"], vm_free["full"]), (2, 2, "full", True))
        self.assertEqual(sorted(s["node"] for s in vm_free["seats"]), ["n-vm-standalone", "n-vm-unknown"])
        self.assertEqual(by_id["claude_cloud"]["inflight"], 1)

    def test_cap_combination_min_of_placement_and_lane_sum_and_partial_lane_caps(self) -> None:
        lanes = copy.deepcopy(_workstation_lanes())
        lanes["lanes"].append({"id": "agy-native-2", "agent": "agy", "placement": "agy_native_cloud", "status": "live"})
        lanes["lanes"].append({"id": "deepseek-vm-2", "agent": "vm", "placement": "vm_free", "status": "live"})
        _write_private(self.cfg_dir / "lanes.json", lanes)
        # Unwrapped cap dicts:
        # - agy_native_cloud has 2 live lanes, only 1 has a lane cap and no placement cap -> uncapped
        # - vm_free has placement cap 3, and both live lanes have caps 1+1=2 -> min(3, 2) = 2
        _write_private(
            self.cfg_dir / "limits.json",
            {
                "max_inflight_dispatches_by_placement": {"vm_free": 3},
                "max_inflight_dispatches_by_lane": {"agy-native": 4, "deepseek-vm": 1, "deepseek-vm-2": 1},
            },
        )
        by_id = self._planes_by_id()
        self.assertEqual((by_id["agy_native_cloud"]["cap"], by_id["agy_native_cloud"]["uncapped"],
                          by_id["agy_native_cloud"]["live_lanes"]), (None, True, 2))
        self.assertEqual((by_id["vm_free"]["cap"], by_id["vm_free"]["uncapped"],
                          by_id["vm_free"]["live_lanes"]), (2, False, 2))

    def test_missing_corrupt_or_symlink_lanes_falls_back_to_unmapped_and_direct_planes_call(self) -> None:
        # Direct backwards-compatible call with only hosts argument works.
        collector = self.app(clock=lambda: _FROZEN_NOW).collector
        direct = {p["id"]: p for p in collector._planes({"host-local": self.host_row()})}
        self.assertEqual(direct["claude_cloud"]["status"], "idle")
        self.assertEqual(direct["vm_free"]["cap"], 2)

        # Missing lanes.json -> falls back cleanly to "unmapped"
        (self.cfg_dir / "lanes.json").unlink()
        by_id = self._planes_by_id()
        self.assertEqual(by_id["local"]["status"], "busy")
        self.assertEqual(by_id["claude_cloud"]["status"], "unmapped")
        self.assertEqual((by_id["claude_cloud"]["cap"], by_id["claude_cloud"]["uncapped"],
                          by_id["claude_cloud"]["live_lanes"]), (0, False, 0))

        # Corrupt lanes.json -> falls back cleanly to "unmapped" without breaking collect()
        _write_private(self.cfg_dir / "lanes.json", "{broken json")
        by_id = self._planes_by_id()
        self.assertEqual(by_id["claude_cloud"]["status"], "unmapped")

        # Symlinked lanes.json -> refused by _read_regular, falls back cleanly to "unmapped"
        real_lanes = self.root / "external-lanes.json"
        _write_private(real_lanes, _workstation_lanes())
        (self.cfg_dir / "lanes.json").unlink()
        (self.cfg_dir / "lanes.json").symlink_to(real_lanes)
        by_id = self._planes_by_id()
        self.assertEqual(by_id["claude_cloud"]["status"], "unmapped")

        # Occupancy failure (hosts is None) -> every plane is "unknown"
        self.put("occupancy.json", "{}")
        unknown_by_id = self._planes_by_id()
        for plane in unknown_by_id.values():
            self.assertEqual(plane["status"], "unknown")

    def test_large_ledger_over_512kib_retains_early_open_submission(self) -> None:
        # Build an active run ledger > 512 KiB with an open submission before the tail boundary.
        padding_line = json.dumps({
            "type": "heartbeat",
            "node": "n-pad",
            "detail": "x" * 900,
            "timestamp": _FROZEN_NOW - 50,
        })
        pad_count = 720  # ~700 KiB > LEDGER_TAIL_BYTES (524288)
        early_events = [
            {"type": "route", "node": "n-early-native", "placement": "agy_native_cloud", "lane": "agy-native",
             "fence": 1, "timestamp": _FROZEN_NOW - 400},
            {"type": "submit", "node": "n-early-native", "attempt": 1, "fence": 1, "status": "submitted",
             "placement": "agy_native_cloud", "node_type": "implement", "sample_ref": "ctx-early-1",
             "timestamp": _FROZEN_NOW - 300},
        ]
        self.add_run("run-large-ledger", events=early_events)
        ledger_path = self.cfg_dir / "state" / "entry" / "run-large-ledger" / "engine" / "ledger.jsonl"
        with ledger_path.open("a", encoding="utf-8") as fh:
            for _ in range(pad_count):
                fh.write(padding_line + "\n")
        self.assertGreater(ledger_path.stat().st_size, lbs.LEDGER_TAIL_BYTES)
        # Confirm the display tail alone misses the early submit, while normal snapshot retains it.
        tail_events = lbs._read_ledger_events(ledger_path)
        self.assertEqual(lbs._extract_inflight_seats(tail_events, now=_FROZEN_NOW), {})

        by_id = self._planes_by_id()
        native = by_id["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["status"], native["full"]), (1, 4, "busy", False))
        self.assertEqual(
            native["seats"],
            [{"node": "n-early-native", "placement": "agy_native_cloud", "kind": "heavy", "age_s": 300}],
        )

        # Standalone > 512 KiB ledger in host-reservations.json also replays completely and tolerates a torn tail.
        standalone = self.root / "standalone-large"
        standalone.mkdir()
        standalone_ledger = standalone / "ledger.jsonl"
        with standalone_ledger.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "submit", "node": "n-early-claude", "attempt": 1, "fence": 1, "status": "submitted",
                "placement": "claude_cloud", "node_type": "review", "sample_ref": "ctx-early-c",
                "timestamp": _FROZEN_NOW - 240,
            }) + "\n")
            for _ in range(pad_count):
                fh.write(padding_line + "\n")
            fh.write('{"type": "heartbeat", "partial": ')  # torn append fragment without newline
        self.assertGreater(standalone_ledger.stat().st_size, lbs.LEDGER_TAIL_BYTES)
        _write_private(
            self.cfg_dir / "host-reservations.json",
            {"state_dirs": [str(standalone)], "entries": {}},
        )
        by_id = self._planes_by_id()
        claude = by_id["claude_cloud"]
        self.assertEqual((claude["inflight"], claude["status"]), (1, "busy"))
        self.assertEqual(
            claude["seats"],
            [{"node": "n-early-claude", "placement": "claude_cloud", "kind": "light", "age_s": 240}],
        )

        # Appending a matching receipt to the > 512 KiB entry ledger invalidates the stat cache and settles the seat.
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "receipt", "node": "n-early-native", "attempt": 1, "fence": 1,
                "placement": "agy_native_cloud", "sample_ref": "ctx-early-1",
                "status": "completed", "exit_code": 0, "timestamp": _FROZEN_NOW - 5,
            }) + "\n")
        by_id = self._planes_by_id()
        native = by_id["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["status"], native["seats"]), (0, "idle", []))

    def test_shared_plane_caps_bound_capacity_and_shared_bucket_full_status(self) -> None:
        # Checked-in style limits.json: plane_caps.value.cloud == 3 and vm == 3, no placement/lane overrides.
        _write_private(
            self.cfg_dir / "limits.json",
            {
                "hosts": {
                    "host-local": {"placements": ["local"], "max_total": 3, "max_heavy": 1},
                    "host-remote": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1},
                },
                "plane_caps": {
                    "value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3},
                    "source": "fixture",
                },
            },
        )
        by_id = self._planes_by_id()
        for cloud_plane in ("claude_cloud", "cursor_cloud", "agy_native_cloud"):
            row = by_id[cloud_plane]
            self.assertEqual(
                (row["cap"], row["uncapped"], row["full"], row["status"]),
                (3, False, False, "idle"),
                cloud_plane,
            )
        self.assertEqual(
            (by_id["vm_free"]["cap"], by_id["vm_free"]["uncapped"], by_id["vm_free"]["status"]),
            (3, False, "idle"),
        )

        # 3 inflight cloud dispatches spread across cloud placements hit the shared cloud bucket cap (3/3 -> full).
        self.add_run(
            "run-cloud-shared",
            events=[
                {"type": "submit", "node": "n-c1", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "claude_cloud", "sample_ref": "ctx-sc1", "timestamp": _FROZEN_NOW - 60},
                {"type": "submit", "node": "n-c2", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "cursor_cloud", "sample_ref": "ctx-sc2", "timestamp": _FROZEN_NOW - 50},
                {"type": "submit", "node": "n-c3", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "agy_native_cloud", "sample_ref": "ctx-sc3", "timestamp": _FROZEN_NOW - 40},
            ],
        )
        by_id = self._planes_by_id()
        for cloud_plane in ("claude_cloud", "cursor_cloud", "agy_native_cloud"):
            row = by_id[cloud_plane]
            self.assertEqual(
                (row["inflight"], row["cap"], row["uncapped"], row["full"], row["status"]),
                (1, 3, False, True, "full"),
                cloud_plane,
            )
        # VM bucket is unaffected by cloud bucket saturation.
        self.assertEqual((by_id["vm_free"]["full"], by_id["vm_free"]["status"]), (False, "idle"))

        # Combining plane_caps with lane cap takes min(bucket_cap, lane_cap).
        _write_private(
            self.cfg_dir / "limits.json",
            {
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}, "source": "fixture"},
                "max_inflight_dispatches_by_lane": {"value": {"agy-native": 4, "claude-cloud": 2}, "source": "fixture"},
            },
        )
        by_id = self._planes_by_id()
        self.assertEqual((by_id["agy_native_cloud"]["cap"], by_id["agy_native_cloud"]["uncapped"]), (3, False))
        self.assertEqual((by_id["claude_cloud"]["cap"], by_id["claude_cloud"]["uncapped"]), (2, False))

        # Omitting cloud from plane_caps.value (pure-cloud uncapped) leaves cap=None, uncapped=True when unoverridden.
        _write_private(
            self.cfg_dir / "limits.json",
            {
                "plane_caps": {"value": {"remote": 2, "vm": 2, "local": 3}, "source": "fixture"},
            },
        )
        by_id = self._planes_by_id()
        for cloud_plane in ("claude_cloud", "cursor_cloud", "agy_native_cloud"):
            row = by_id[cloud_plane]
            self.assertEqual((row["cap"], row["uncapped"], row["full"], row["status"]), (None, True, False, "busy"))

    def test_timed_paused_until_excludes_future_or_invalid_and_allows_expired_lanes(self) -> None:
        lanes = copy.deepcopy(_workstation_lanes())
        future_ts = lbs._iso(_FROZEN_NOW + 3600)
        past_ts = lbs._iso(_FROZEN_NOW - 60)
        for row in lanes["lanes"]:
            if row["id"] == "claude-cloud":
                row["paused_until"] = future_ts
            elif row["id"] == "cursor-cloud":
                row["paused_until"] = past_ts
            elif row["id"] == "deepseek-vm":
                row["paused_until"] = "not-a-timestamp"
        # Add a second live lane on agy_native_cloud with a future paused_until and its own lane cap;
        # it must be excluded from both live_lanes and derived lane capacity.
        lanes["lanes"].append({
            "id": "agy-native-paused", "agent": "agy", "placement": "agy_native_cloud",
            "status": "live", "paused_until": future_ts,
        })
        _write_private(self.cfg_dir / "lanes.json", lanes)
        limits = copy.deepcopy(_workstation_limits())
        limits["max_inflight_dispatches_by_lane"]["value"]["agy-native-paused"] = 2
        _write_private(self.cfg_dir / "limits.json", limits)

        by_id = self._planes_by_id()
        # Future paused_until on sole live lane -> disabled (NOT idle), live_lanes == 0.
        self.assertEqual(
            (by_id["claude_cloud"]["live_lanes"], by_id["claude_cloud"]["status"],
             by_id["claude_cloud"]["cap"], by_id["claude_cloud"]["uncapped"]),
            (0, "disabled", 0, False),
        )
        # Past (expired) paused_until -> active live lane, status == idle.
        self.assertEqual(
            (by_id["cursor_cloud"]["live_lanes"], by_id["cursor_cloud"]["status"],
             by_id["cursor_cloud"]["cap"], by_id["cursor_cloud"]["uncapped"]),
            (1, "idle", None, True),
        )
        # Invalid/unparseable paused_until -> fail-closed matching route._lane_paused -> disabled.
        self.assertEqual(
            (by_id["vm_free"]["live_lanes"], by_id["vm_free"]["status"], by_id["vm_free"]["cap"]),
            (0, "disabled", 0),
        )
        # Second paused lane on agy_native_cloud excluded from both count and cap sum (4, not 6).
        self.assertEqual(
            (by_id["agy_native_cloud"]["live_lanes"], by_id["agy_native_cloud"]["cap"],
             by_id["agy_native_cloud"]["status"]),
            (1, 4, "idle"),
        )

    def test_lane_saturation_evaluates_live_lanes_separately_from_paused_or_stopped_lanes(self) -> None:
        future_ts = lbs._iso(_FROZEN_NOW + 3600)
        lanes = copy.deepcopy(_workstation_lanes())
        lanes["lanes"].append({
            "id": "agy-native-paused", "agent": "agy", "placement": "agy_native_cloud",
            "status": "live", "paused_until": future_ts,
        })
        _write_private(self.cfg_dir / "lanes.json", lanes)
        limits = copy.deepcopy(_workstation_limits())
        limits["max_inflight_dispatches_by_lane"]["value"] = {"agy-native": 1, "agy-native-paused": 1}
        _write_private(self.cfg_dir / "limits.json", limits)

        paused_events = [
            {"type": "route", "node": "n-paused-1", "placement": "agy_native_cloud", "lane": "agy-native-paused",
             "fence": 1, "timestamp": _FROZEN_NOW - 100},
            {"type": "submit", "node": "n-paused-1", "attempt": 1, "fence": 1, "status": "submitted",
             "placement": "agy_native_cloud", "lane": "agy-native-paused", "node_type": "implement",
             "sample_ref": "ctx-p1", "timestamp": _FROZEN_NOW - 80},
        ]
        self.add_run("run-paused-lane", events=paused_events)

        # Matches dispatch._inflight_cap_exceeded: empty live lane agy-native can still accept work.
        self.assertFalse(
            dispatch._inflight_cap_exceeded(
                paused_events, "agy_native_cloud", 99, {}, lane="agy-native",
                lane_caps={"agy-native": 1, "agy-native-paused": 1}, plane_caps={},
            )
        )
        native = self._planes_by_id()["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["full"], native["status"]), (1, 1, False, "busy"))
        self.assertEqual(
            native["seats"],
            [{"node": "n-paused-1", "placement": "agy_native_cloud", "kind": "heavy", "age_s": 80}],
        )

        # Same behavior when the non-live lane is stopped instead of timed-paused.
        lanes_stopped = copy.deepcopy(lanes)
        for row in lanes_stopped["lanes"]:
            if row["id"] == "agy-native-paused":
                row["status"] = "stopped"
                row.pop("paused_until", None)
        _write_private(self.cfg_dir / "lanes.json", lanes_stopped)
        native = self._planes_by_id()["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["full"], native["status"]), (1, 1, False, "busy"))

        # Restore paused lane and verify a placement cap still saturates from total plane occupancy.
        _write_private(self.cfg_dir / "lanes.json", lanes)
        limits_with_placement = copy.deepcopy(limits)
        limits_with_placement["max_inflight_dispatches_by_placement"]["value"]["agy_native_cloud"] = 1
        _write_private(self.cfg_dir / "limits.json", limits_with_placement)
        native = self._planes_by_id()["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["full"], native["status"]), (1, 1, True, "full"))
        _write_private(self.cfg_dir / "limits.json", limits)

        # Submitting on the live lane itself fills its cap (1/1) -> full.
        live_events = [
            {"type": "route", "node": "n-live-1", "placement": "agy_native_cloud", "lane": "agy-native",
             "fence": 1, "timestamp": _FROZEN_NOW - 50},
            {"type": "submit", "node": "n-live-1", "attempt": 1, "fence": 1, "status": "submitted",
             "placement": "agy_native_cloud", "lane": "agy-native", "node_type": "implement",
             "sample_ref": "ctx-l1", "timestamp": _FROZEN_NOW - 40},
        ]
        self.add_run("run-live-lane", events=live_events)
        self.assertTrue(
            dispatch._inflight_cap_exceeded(
                paused_events + live_events, "agy_native_cloud", 99, {}, lane="agy-native",
                lane_caps={"agy-native": 1, "agy-native-paused": 1}, plane_caps={},
            )
        )
        native = self._planes_by_id()["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["full"], native["status"]), (2, 1, True, "full"))

        # Adding a second empty live lane (cap=1) re-opens capacity even though total inflight == cap (2 == 2).
        lanes_two = copy.deepcopy(lanes)
        lanes_two["lanes"].append({
            "id": "agy-native-b", "agent": "agy", "placement": "agy_native_cloud", "status": "live",
        })
        _write_private(self.cfg_dir / "lanes.json", lanes_two)
        limits_two = copy.deepcopy(limits)
        limits_two["max_inflight_dispatches_by_lane"]["value"]["agy-native-b"] = 1
        _write_private(self.cfg_dir / "limits.json", limits_two)
        native = self._planes_by_id()["agy_native_cloud"]
        self.assertEqual((native["inflight"], native["cap"], native["full"], native["status"]), (2, 2, False, "busy"))

    def test_slow_reservation_ledger_replay_stays_within_collection_budget_and_reports_degradation(self) -> None:
        standalone = self.root / "standalone-slow"
        standalone.mkdir()
        standalone_ledger = standalone / "ledger.jsonl"
        standalone_ledger.write_text(
            json.dumps({
                "type": "submit", "node": "n-vm-slow", "attempt": 1, "fence": 1,
                "status": "submitted", "placement": "vm_free", "lane": "deepseek-vm",
                "timestamp": _FROZEN_NOW - 20,
            }) + "\n",
            encoding="utf-8",
        )
        _write_private(
            self.cfg_dir / "host-reservations.json",
            {"state_dirs": [str(standalone)], "entries": {}},
        )
        self.add_run(
            "run-entry-fast",
            events=[
                {"type": "submit", "node": "n-entry-native", "attempt": 1, "fence": 1, "status": "submitted",
                 "placement": "agy_native_cloud", "lane": "agy-native", "timestamp": _FROZEN_NOW - 30},
            ],
        )

        orig_read = lbs._read_ledger_inflight_seats
        target_real = os.path.realpath(str(standalone_ledger))
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_read(path: Path, *, now=None):
            if os.path.realpath(str(path)) == target_real:
                release.wait(1.5)
            return orig_read(path, now=now)

        cfg = self.load(collection_budget_s=0.5)
        collector = self.app(cfg=cfg, clock=lambda: _FROZEN_NOW).collector
        with mock.patch.object(lbs, "_read_ledger_inflight_seats", side_effect=delayed_read):
            started = time.monotonic()
            snap = collector.snapshot()
            elapsed = time.monotonic() - started

        # Snapshot assembly must return promptly at the 0.5s budget, well under the 1.5s ledger read delay.
        self.assertLess(elapsed, 1.1)
        self.assertIn({"source": "host_reservations", "reason": "timeout"}, snap["sources"]["errors"])
        self.assertTrue(snap["sources"]["workro_ok"])
        self.assertTrue(snap["sources"]["occupancy_ok"])
        degraded = [
            row for row in snap["anomalies"]
            if row["kind"] == "source_degraded" and row["subject"] == "host_reservations"
        ]
        self.assertEqual(len(degraded), 1)
        self.assertEqual((degraded[0]["severity"], degraded[0]["detail"]), ("error", "timeout"))
        by_id = {plane["id"]: plane for plane in snap["planes"]}
        self.assertEqual((by_id["agy_native_cloud"]["inflight"], by_id["agy_native_cloud"]["status"]), (1, "busy"))


class CloudVmPlanesUiRenderTest(unittest.TestCase):
    """Node DOM-harness test verifying cloud/VM plane card rendering and status labels."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.node_bin = shutil.which("node")
        cls.page_js = "\n".join(extract_non_json_scripts(INDEX_HTML.read_text(encoding="utf-8")))

    def test_plane_cards_render_uncapped_capped_disabled_and_never_unmapped_for_live_cloud(self) -> None:
        if self.node_bin is None:
            self.skipTest("node is not available on PATH")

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
global.window = {
  location: { search: '' }, localStorage: { getItem() { return null; }, setItem() {} },
  matchMedia: () => ({ matches: false }), setInterval: () => 1, clearInterval() {}
};
const snap = {
  schema_version: 1, generated_at: '2026-12-29T10:00:00Z', cached: false, cache_age_ms: 0, read_only: true, host: 'host-local',
  summary: { needs_you_total: 0, in_progress_items: 0, waiting_items: 0, planned_items: 0, workro_active_runs: 1, workro_24h_runs: 1, anomalies_count: 0 },
  planes: [
    { id: 'local', label: '本机', placements: ['local'], inflight: 1, cap: 3, heavy_inflight: 1, heavy_cap: 1, full: false, heavy_full: true, status: 'busy', seats: [{ node: 'node-local-1', placement: 'local', kind: 'heavy', age_s: 30 }], mode: 'host', live_lanes: 1, uncapped: false },
    { id: 'claude_cloud', label: 'Claude 云端', placements: ['claude_cloud'], inflight: 0, cap: null, heavy_inflight: 0, heavy_cap: 0, full: false, heavy_full: false, status: 'idle', seats: [], mode: 'cloud', live_lanes: 1, uncapped: true },
    { id: 'agy_native_cloud', label: 'AGY 原生云端', placements: ['agy_native_cloud'], inflight: 1, cap: 4, heavy_inflight: 1, heavy_cap: 0, full: false, heavy_full: false, status: 'busy', seats: [{ node: '<img src=x onerror=alert(1)>', placement: 'agy_native_cloud', kind: 'heavy', age_s: 45 }], mode: 'cloud', live_lanes: 1, uncapped: false },
    { id: 'vm_free', label: '免费虚拟机', placements: ['vm_free'], inflight: 2, cap: 2, heavy_inflight: 2, heavy_cap: 0, full: true, heavy_full: false, status: 'full', seats: [{ node: 'vm-1', placement: 'vm_free', kind: 'heavy', age_s: 10 }, { node: 'vm-2', placement: 'vm_free', kind: 'heavy', age_s: 5 }], mode: 'cloud', live_lanes: 1, uncapped: false },
    { id: 'vm_pro', label: '专业虚拟机', placements: ['vm_pro'], inflight: 0, cap: 0, heavy_inflight: 0, heavy_cap: 0, full: false, heavy_full: false, status: 'disabled', seats: [], mode: 'cloud', live_lanes: 0, uncapped: false }
  ],
  anomalies: [],
  mainline: { bots_queried: 0, bots_failed: [], needs_you: [], groups: [] },
  routing: { active_runs: [], recent_runs: [] },
  sources: { workro_ok: true, occupancy_ok: true, orca_items_ok: true, errors: [] }
};
global.fetch = async (url) => {
  if (url.startsWith('/api/snapshot')) return { ok: true, status: 200, json: async () => snap };
  return { ok: true, status: 200, json: async () => ({}) };
};
const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setImmediate(r)); };
"""
            + "\n" + self.page_js
            + r"""
(async () => {
  await settle();
  assert.strictEqual(window.AroBoardCore.PLANE_STATUS_LABELS.disabled, '未启用');
  const cards = document.getElementById('planes-grid').children;
  assert.strictEqual(cards.length, 5);
  const byTitle = {};
  for (const card of cards) {
    const title = card.children[0].children[0].textContent;
    byTitle[title] = card.textContent;
  }

  // Host plane keeps exact host metrics.
  assert.ok(byTitle['本机'].includes('总席位 1/3'), byTitle['本机']);
  assert.ok(byTitle['本机'].includes('重型 1/1'), byTitle['本机']);

  // Uncapped cloud plane shows "0 / 不限" and live lanes count, never "未映射" or "重型 0/0".
  assert.ok(byTitle['Claude 云端'].includes('空闲'), byTitle['Claude 云端']);
  assert.ok(byTitle['Claude 云端'].includes('0 / 不限'), byTitle['Claude 云端']);
  assert.ok(byTitle['Claude 云端'].includes('1 条活跃车道'), byTitle['Claude 云端']);
  assert.ok(!byTitle['Claude 云端'].includes('未映射'), byTitle['Claude 云端']);
  assert.ok(!byTitle['Claude 云端'].includes('重型'), byTitle['Claude 云端']);

  // Capped cloud planes show "inflight / cap" and live lanes count.
  assert.ok(byTitle['AGY 原生云端'].includes('忙碌'), byTitle['AGY 原生云端']);
  assert.ok(byTitle['AGY 原生云端'].includes('1 / 4'), byTitle['AGY 原生云端']);
  assert.ok(byTitle['AGY 原生云端'].includes('1 条活跃车道'), byTitle['AGY 原生云端']);
  assert.ok(byTitle['AGY 原生云端'].includes('<img src=x onerror=alert(1)>'), byTitle['AGY 原生云端']);

  assert.ok(byTitle['免费虚拟机'].includes('满载'), byTitle['免费虚拟机']);
  assert.ok(byTitle['免费虚拟机'].includes('2 / 2'), byTitle['免费虚拟机']);
  assert.ok(byTitle['免费虚拟机'].includes('1 条活跃车道'), byTitle['免费虚拟机']);

  // Disabled plane shows "未启用" and "0 条活跃车道", never "未映射" or "不限".
  assert.ok(byTitle['专业虚拟机'].includes('未启用'), byTitle['专业虚拟机']);
  assert.ok(byTitle['专业虚拟机'].includes('0 条活跃车道'), byTitle['专业虚拟机']);
  assert.ok(!byTitle['专业虚拟机'].includes('未映射'), byTitle['专业虚拟机']);
  assert.ok(!byTitle['专业虚拟机'].includes('不限'), byTitle['专业虚拟机']);
})().catch((err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
"""
        )
        with tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir())) as tmp_dir:
            real_dir = os.path.realpath(tmp_dir)
            tmp_js = Path(real_dir) / "plane_ui_probe.js"
            tmp_js.write_text(probe, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": real_dir, "TMPDIR": real_dir}
            result = subprocess.run(
                [self.node_bin, str(tmp_js)], capture_output=True, text=True, timeout=60, cwd=real_dir, env=env,
            )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
