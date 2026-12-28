"""Per-host occupancy: host total and heavy caps across placements plus manual holds."""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import time
from types import SimpleNamespace
import unittest
from typing import Any, Dict, Iterator, Optional
from unittest.mock import patch

from tests import config_test_dir
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.test_dispatch import VMAcceptFixtureMixin
from tests.test_s9_claude_cloud_review_backup import _NOW_ISO, _backup_review_env
from workro import accept_policy, cli, dispatch, host_reservations, local_disk, rework_writer, route, slot_hold, slots
from workro.ledger import Ledger
from workro.slots import SlotError, SlotRefused, load_caps, snapshot, take

HOST = "host-a"
HOST_B = "host-b"
REMOTE = "remote-a"
OTHER_REMOTE = "remote-b"


def occupancy(**kwargs):
    return slots.occupancy(**kwargs)


def _limits(hosts: Any = None, *, include_hosts: bool = True) -> Dict[str, Any]:
    doc: Dict[str, Any] = {
        "freshness_s": {"value": 600, "source": "synthetic"},
        "local_workers": {"value": [1, 4], "source": "synthetic"},
        "plane_caps": {"value": {"cloud": 4, "remote": 4, "vm": 1, "local": 4}},
        "max_inflight_dispatches": {"value": 8, "source": "synthetic"},
    }
    if include_hosts:
        doc["hosts"] = hosts
    return doc


def _host(total: int, heavy: int, placements=("local", REMOTE)) -> Dict[str, Any]:
    return {HOST: {"placements": list(placements), "max_total": total, "max_heavy": heavy}}


@contextmanager
def _cfg(limits: Dict[str, Any]) -> Iterator[Path]:
    with config_test_dir() as td:
        cfg = Path(os.path.realpath(td)) / "cfg"
        cfg.mkdir(mode=0o700)
        (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        yield cfg


def _cli(*argv: str) -> tuple:
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(list(argv))
    return rc, json.loads(out.getvalue().strip().splitlines()[-1])


def _write_ledger(state_dir: Path, events: list) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    resolved = str(Path(os.path.realpath(state_dir)))
    ledger = Ledger(resolved)
    ledger.append_many(events)
    return resolved


def _register_state(cfg: Path, state_dir: str) -> str:
    host_reservations.register_state_dir(state_dir, config_dir=cfg)
    return state_dir


def _submit_row(
    node: str,
    placement: str,
    *,
    graph: str = "task-fixture",
    attempt: int = 1,
    fence: int = 1,
    timestamp: Any = 1_700_000_000,
    node_type: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "type": "submit",
        "node": node,
        "graph": graph,
        "attempt": attempt,
        "fence": fence,
        "placement": placement,
        "timestamp": timestamp,
        "state": "submitted",
        "status": "submitted",
    }
    if node_type is not None:
        row["node_type"] = node_type
    row.update(extra)
    return row


class _History:
    """Minimal ledger stand-in holding one route event for the driver slot owner."""

    def __init__(self, state_dir: Path, events) -> None:
        self.state_dir = str(state_dir)
        self._events = list(events)

    @contextmanager
    def exclusive_lock(self):
        yield

    def read_events(self):
        return list(self._events)


def _driver_invoke(cfg: Path, node: str, placement: str, lane: str, kind: str):
    """Run the driver's dispatch wrapper once with a synthetic launch that reports a live dispatch."""
    claim = {"attempt": 1, "fence": 1, "graph": "task-synthetic"}
    route = {"type": "route", "node": node, "fence": 1, "placement": placement, "lane": lane}
    history = _History(cfg.parent / "state", [route])
    holds = slot_hold._DriverSlots(history, cfg)
    seen: Dict[str, Optional[str]] = {}

    def sh(cmd, env):
        seen["marker"] = env.get(slot_hold.DRIVER_SLOT_ENV)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "dispatch_id": f"d-{node}"}), "")

    invoke = holds.dispatch(sh, node, claim, {"placement": placement, "lane": lane}, kind)
    result = invoke(["workro", "dispatch", node], {})
    return holds, json.loads(result.stdout), seen


class HostOccupancyTest(unittest.TestCase):
    def test_host_total_reached_across_two_placements_refuses(self) -> None:
        with _cfg(_limits(_host(total=2, heavy=2))) as cfg:
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg), \
                    take("t:remote:1", placement=REMOTE, lane="lane-r1", kind="light", config_dir=cfg):
                # Each placement is far under its own plane cap; the host as a whole is full.
                with self.assertRaises(SlotRefused) as refused:
                    take("t:remote:2", placement=REMOTE, lane="lane-r2", kind="light", config_dir=cfg)
                self.assertEqual(refused.exception.code, "host_full")
                self.assertEqual(refused.exception.cap_target, HOST)
                self.assertEqual((refused.exception.cap, refused.exception.current), (2, 2))
                # No seat is taken on refusal.
                self.assertEqual(snapshot(config_dir=cfg).total, 2)
                self.assertFalse(slots.slot_path("t:remote:2", config_dir=cfg).exists())
                # An unmapped placement on another machine is not affected.
                with take("t:other:1", placement=OTHER_REMOTE, lane="lane-o1", config_dir=cfg):
                    pass
                shown = occupancy(config_dir=cfg)["hosts"][HOST]
                self.assertEqual((shown["total"], shown["heavy"], shown["holds"], shown["full"]), (2, 1, 0, True))

    def test_driver_refusal_names_host_full_and_takes_no_seat(self) -> None:
        with _cfg(_limits(_host(total=1, heavy=1))) as cfg:
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg):
                holds, doc, seen = _driver_invoke(cfg, "fixture-impl", REMOTE, "lane-r1", "heavy")
                self.assertEqual(doc, {"dispatched": False, "dispatch_outcome": "refused",
                                       "reason": "workro_inflight_cap", "slot_reason": "host_full"})
                self.assertNotIn("marker", seen)
                self.assertEqual(holds._held, {})
                self.assertEqual(snapshot(config_dir=cfg).total, 1)

    def test_heavy_cap_refuses_implement_but_admits_review_leg(self) -> None:
        with _cfg(_limits(_host(total=3, heavy=1))) as cfg:
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg):
                holds, doc, seen = _driver_invoke(cfg, "fixture-impl", REMOTE, "lane-r1", "heavy")
                self.assertEqual(doc.get("slot_reason"), "host_heavy_full")
                self.assertEqual(doc.get("reason"), "workro_inflight_cap")
                self.assertNotIn("marker", seen)
                self.assertEqual(snapshot(config_dir=cfg).total, 1)

                holds, doc, seen = _driver_invoke(cfg, "fixture-review", REMOTE, "lane-r1", "light")
                self.assertEqual(doc, {"dispatched": True, "dispatch_id": "d-fixture-review"})
                # A non-local placement keeps the non-local marker while the driver holds its host seat.
                self.assertEqual(seen["marker"], slot_hold.NONLOCAL_DISPATCH)
                snap = snapshot(config_dir=cfg)
                self.assertEqual((snap.total, snap.placement.get(REMOTE), snap.heavy_placement.get(REMOTE)), (2, 1, None))
                shown = occupancy(config_dir=cfg)["hosts"][HOST]
                self.assertEqual((shown["total"], shown["heavy"], shown["heavy_full"]), (2, 1, True))
                for slot, _since in holds._held.values():
                    slot.close()
                holds._held.clear()

    def test_manual_hold_counts(self) -> None:
        with _cfg(_limits(_host(total=2, heavy=1))) as cfg:
            rc, doc = _cli("occupancy", "hold", "--host", HOST, "--kind", "heavy", "--ref", "manual-worker-1",
                           "--ttl-s", "600", "--config-dir", str(cfg))
            self.assertEqual(rc, 0)
            hold = doc["hold"]
            self.assertEqual((hold["host"], hold["kind"], hold["ref"]), (HOST, "heavy", "manual-worker-1"))
            # The heavy hold fills the heavy cap: an implement is refused, a review leg is admitted.
            with self.assertRaises(SlotRefused) as heavy:
                take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg)
            self.assertEqual(heavy.exception.code, "host_heavy_full")
            with take("t:review:1", placement=REMOTE, lane="lane-r1", kind="light", config_dir=cfg):
                with self.assertRaises(SlotRefused) as full:
                    take("t:review:2", placement="local", lane="lane-l2", kind="light", config_dir=cfg)
                self.assertEqual(full.exception.code, "host_full")
                rc, shown = _cli("occupancy", "show", "--config-dir", str(cfg))
                self.assertEqual(rc, 0)
                entry = shown["hosts"][HOST]
                self.assertEqual((entry["total"], entry["heavy"], entry["holds"], entry["engine_total"]), (2, 1, 1, 1))
                self.assertTrue(entry["full"])
                self.assertEqual([h["ref"] for h in entry["hold_entries"]], ["manual-worker-1"])
            rc, released = _cli("occupancy", "release", "--id", hold["id"], "--config-dir", str(cfg))
            self.assertEqual((rc, released["released"]["id"]), (0, hold["id"]))
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg):
                pass
            rc, missing = _cli("occupancy", "release", "--id", hold["id"], "--config-dir", str(cfg))
            self.assertEqual((rc, missing["ok"], missing["reason"]), (1, False, "hold_not_found"))
            rc, unknown = _cli("occupancy", "hold", "--host", "host-z", "--kind", "light", "--ref", "r",
                               "--ttl-s", "60", "--config-dir", str(cfg))
            self.assertEqual((rc, unknown["reason"]), (1, "host_unknown"))
            rc, bad_ttl = _cli("occupancy", "hold", "--host", HOST, "--kind", "light", "--ref", "r",
                               "--ttl-s", "0", "--config-dir", str(cfg))
            self.assertEqual((rc, bad_ttl["reason"]), (2, "invalid_arguments"))

    def test_expired_hold_does_not_count_and_is_pruned(self) -> None:
        with _cfg(_limits(_host(total=1, heavy=1))) as cfg:
            past = time.time() - 7200
            slots.add_hold(HOST, kind="heavy", ref="manual-worker-old", ttl_s=60, config_dir=cfg, now=past)
            holds_file = slots.capacity_dir(cfg) / slots.HOLDS_FILENAME
            self.assertEqual(len(json.loads(holds_file.read_text())["holds"]), 1)
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg):
                self.assertEqual(json.loads(holds_file.read_text())["holds"], [])
                shown = occupancy(config_dir=cfg)["hosts"][HOST]
                self.assertEqual((shown["holds"], shown["total"]), (0, 1))
            # A live hold expires once its time has passed.
            live = slots.add_hold(HOST, kind="light", ref="manual-worker-new", ttl_s=60, config_dir=cfg)
            self.assertEqual(occupancy(config_dir=cfg)["hosts"][HOST]["holds"], 1)
            later = occupancy(config_dir=cfg, now=live["expires_at"])["hosts"][HOST]
            self.assertEqual((later["holds"], later["full"]), (0, False))
            self.assertEqual(json.loads(holds_file.read_text())["holds"], [])

    def test_holds_at_byte_limit_can_be_shown_released_and_expired(self) -> None:
        at = 1700000000
        with _cfg(_limits(_host(total=256, heavy=0))) as cfg, patch.object(slots.time, "time", return_value=at):
            holds_file = slots.capacity_dir(cfg) / slots.HOLDS_FILENAME
            args = ["--config-dir", str(cfg)]
            for _ in range(104):
                slots.add_hold(HOST, kind="light", ref="\U0001f642" * 200, ttl_s=60, config_dir=cfg)
            # Fill the exact remaining bytes with a valid ref. An astral code point takes 12 JSON bytes.
            sample = slots.add_hold(HOST, kind="light", ref="x", ttl_s=60, config_dir=cfg)
            remaining = slots._MAX_HOLDS_BYTES - holds_file.stat().st_size + 1
            slots.release_hold(sample["id"], config_dir=cfg)
            wide, ascii_bytes = divmod(remaining, 12)
            ref = "\U0001f642" * wide + "x" * ascii_bytes
            hold = slots.add_hold(HOST, kind="light", ref=ref, ttl_s=60, config_dir=cfg)
            full = holds_file.read_bytes()
            self.assertEqual(len(full), slots._MAX_HOLDS_BYTES)

            rc, refusal = _cli("occupancy", "hold", "--host", HOST, "--kind", "light", "--ref", "x",
                               "--ttl-s", "60", *args)
            self.assertEqual((rc, refusal.get("reason")), (1, "holds_full"))
            self.assertEqual(holds_file.read_bytes(), full)
            rc, shown = _cli("occupancy", "show", *args)
            self.assertEqual((rc, shown["hosts"][HOST]["holds"]), (0, 105))
            rc, released = _cli("occupancy", "release", "--id", hold["id"], *args)
            self.assertEqual((rc, released["released"]["id"]), (0, hold["id"]))
            slots.add_hold(HOST, kind="light", ref=ref, ttl_s=60, config_dir=cfg)
            self.assertEqual(holds_file.stat().st_size, slots._MAX_HOLDS_BYTES)
            later = occupancy(config_dir=cfg, now=hold["expires_at"])
            self.assertEqual(later["hosts"][HOST]["holds"], 0)
            self.assertEqual(json.loads(holds_file.read_bytes())["holds"], [])

    def test_corrupt_holds_file_fails_closed_for_mapped_placements(self) -> None:
        with _cfg(_limits(_host(total=2, heavy=2))) as cfg:
            slots.add_hold(HOST, kind="light", ref="manual-worker-1", ttl_s=60, config_dir=cfg)
            holds_file = slots.capacity_dir(cfg) / slots.HOLDS_FILENAME
            holds_file.write_text("{not json")
            with self.assertRaises(SlotError) as corrupt:
                take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg)
            self.assertEqual(corrupt.exception.code, "holds_corrupt")
            self.assertEqual(snapshot(config_dir=cfg).total, 0)
            with take("t:other:1", placement=OTHER_REMOTE, lane="lane-o1", config_dir=cfg):
                pass

    def test_invalid_hosts_entries_refuse_at_load_with_named_reasons(self) -> None:
        good = {"placements": ["local"], "max_total": 2, "max_heavy": 1}
        cases = {
            "hosts_not_object": ["host-a"],
            "host_label_invalid": {"host a": good},
            "host_entry_not_object": {HOST: 3},
            "host_key_unknown": {HOST: dict(good, max_light=1)},
            "host_key_missing": {HOST: {"placements": ["local"], "max_total": 2}},
            "host_placements_invalid": {HOST: dict(good, placements=[])},
            "host_total_invalid": {HOST: dict(good, max_total=0)},
            "host_heavy_invalid": {HOST: dict(good, max_heavy=True)},
            "host_heavy_exceeds_total": {HOST: dict(good, max_heavy=3)},
            "host_placement_shared": {HOST: good, "host-b": dict(good, placements=["local", REMOTE])},
        }
        for code, hosts in cases.items():
            with self.subTest(code=code), _cfg(_limits(hosts)) as cfg:
                with self.assertRaises(SlotError) as loaded:
                    load_caps(config_dir=cfg)
                self.assertEqual(loaded.exception.code, code)
                with self.assertRaises(SlotError) as taken:
                    take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg)
                self.assertEqual(taken.exception.code, code)
                self.assertEqual(snapshot(config_dir=cfg).total, 0)
                rc, shown = _cli("occupancy", "show", "--config-dir", str(cfg))
                self.assertEqual((rc, shown["ok"], shown["reason"]), (1, False, code))
        with self.subTest(code="duplicate placement"), _cfg(_limits({HOST: dict(good, placements=["local", "local"])})) as cfg:
            with self.assertRaises(SlotError) as dup:
                load_caps(config_dir=cfg)
            self.assertEqual(dup.exception.code, "host_placements_invalid")

    def test_no_hosts_map_keeps_todays_results(self) -> None:
        with _cfg(_limits(include_hosts=False)) as cfg:
            self.assertEqual(load_caps(config_dir=cfg).hosts, {})
            with take("t:local:1", placement="local", lane="lane-l1", config_dir=cfg), \
                    take("t:local:2", placement="local", lane="lane-l2", config_dir=cfg), \
                    take("t:remote:1", placement=REMOTE, lane="lane-r1", config_dir=cfg):
                snap = snapshot(config_dir=cfg)
                self.assertEqual(snap.to_dict(), {"total": 3, "placement": {"local": 2, REMOTE: 1},
                                                  "lane": {"lane-l1": 1, "lane-l2": 1, "lane-r1": 1},
                                                  "plane": {"local": 2, "remote": 1}})
                # A non-local dispatch takes no seat without a hosts map, as before.
                holds, doc, seen = _driver_invoke(cfg, "fixture-impl", OTHER_REMOTE, "lane-o1", "heavy")
                self.assertEqual(doc, {"dispatched": True, "dispatch_id": "d-fixture-impl"})
                self.assertEqual(seen["marker"], slot_hold.NONLOCAL_DISPATCH)
                self.assertEqual(holds._held, {})
                self.assertEqual(snapshot(config_dir=cfg).total, 3)
                self.assertEqual(occupancy(config_dir=cfg), {"now": occupancy(config_dir=cfg)["now"], "hosts": {}})
            # Plane caps still bind exactly as before.
            held = [take(f"t:local:{i}", placement="local", lane=f"lane-l{i}", config_dir=cfg) for i in range(4)]
            try:
                with self.assertRaises(SlotRefused) as plane:
                    take("t:local:9", placement="local", lane="lane-l9", config_dir=cfg)
                self.assertEqual(plane.exception.code, "plane_cap_reached")
            finally:
                for slot in held:
                    slot.close()

    def test_slot_written_without_kind_counts_as_heavy(self) -> None:
        with _cfg(_limits(_host(total=3, heavy=1))) as cfg:
            with take("t:local:1", placement="local", lane="lane-l1", kind="light", config_dir=cfg) as slot:
                # Rewrite in place to the pre-host-accounting schema, keeping the same locked inode.
                legacy = json.dumps({"key": "t:local:1", "placement": "local", "lane": "lane-l1", "plane": "local"}) + "\n"
                fd = os.open(slot.path, os.O_WRONLY | os.O_TRUNC)
                try:
                    os.write(fd, legacy.encode())
                finally:
                    os.close(fd)
                self.assertEqual(snapshot(config_dir=cfg).heavy_placement, {"local": 1})
                with self.assertRaises(SlotRefused) as heavy:
                    take("t:remote:1", placement=REMOTE, lane="lane-r1", config_dir=cfg)
                self.assertEqual(heavy.exception.code, "host_heavy_full")


class EngineSeatsOccupancyTest(unittest.TestCase):
    """Acceptance for engine_seats rows on occupancy show (order s2seats)."""

    def tearDown(self) -> None:
        slots._occupancy_observation_hook = None

    def test_a_live_slot_ledger_seat_and_deduped_attempt(self) -> None:
        with _cfg(_limits(_host(total=3, heavy=3))) as cfg:
            state = cfg.parent / "state"
            node = "node-fixture"
            graph = "task-fixture"
            fenced = _submit_row(node, REMOTE, graph=graph, timestamp=1_700_000_000.5)
            resolved = _write_ledger(state, [fenced])
            key = slots.slot_key(resolved, graph, node, 1, 1)
            _register_state(cfg, resolved)
            shown = occupancy(config_dir=cfg, now=1_700_000_010)
            seats = shown["hosts"][HOST]["engine_seats"]
            self.assertEqual(len(seats), 1)
            self.assertEqual(seats[0]["node"], node)
            self.assertEqual(seats[0]["submit_time"], 1_700_000_000.5)
            self.assertEqual(seats[0]["age_s"], 9)
            with take(key, placement=REMOTE, lane="lane-r1", config_dir=cfg):
                merged = occupancy(config_dir=cfg, now=1_700_000_010)["hosts"][HOST]["engine_seats"]
                self.assertEqual(len(merged), 1)
                self.assertEqual((merged[0]["node"], merged[0]["state_dir"]), (node, resolved))
            with take("slot-only-key", placement="local", lane="lane-l1", config_dir=cfg):
                live_only = occupancy(config_dir=cfg, now=100)["hosts"][HOST]["engine_seats"]
                (row,) = [r for r in live_only if r["placement"] == "local"]
                self.assertEqual((row["node"], row["submit_time"], row["state_dir"]), ("unknown", "unknown", "unknown"))

    def test_b_submit_time_integer_fraction_future_and_missing(self) -> None:
        cases = (
            ("integer", 1_700_000_000, 1_700_000_010, 10),
            ("fraction", 1_700_000_000.5, 1_700_000_010, 9),
            ("future", 1_700_000_100, 1_700_000_010, 0),
            ("missing", None, 1_700_000_010, "unknown"),
        )
        for label, submit_ts, now_s, age in cases:
            with self.subTest(label=label), _cfg(_limits(_host(total=4, heavy=4))) as cfg:
                state = cfg.parent / "state"
                node = f"node-{label}"
                row = _submit_row(node, REMOTE, timestamp=1 if submit_ts is None else submit_ts)
                if submit_ts is None:
                    row.pop("timestamp")
                resolved = _write_ledger(state, [row])
                _register_state(cfg, resolved)
                seats = occupancy(config_dir=cfg, now=now_s)["hosts"][HOST]["engine_seats"]
                self.assertEqual(len(seats), 1)
                if submit_ts is None:
                    self.assertEqual((seats[0]["submit_time"], seats[0]["age_s"]), ("unknown", "unknown"))
                else:
                    self.assertEqual((seats[0]["submit_time"], seats[0]["age_s"]), (submit_ts, age))

    def test_c_holder_ends_and_ledger_grows_without_second_read(self) -> None:
        with _cfg(_limits(_host(total=3, heavy=3))) as cfg:
            state = cfg.parent / "state"
            node = "node-held"
            graph = "task-held"
            submit = _submit_row(node, REMOTE, graph=graph)
            resolved = _write_ledger(state, [submit])
            _register_state(cfg, resolved)
            key = slots.slot_key(resolved, graph, node, 1, 1)
            extra_state = cfg.parent / "state-extra"
            extra_resolved = _write_ledger(extra_state, [])
            _register_state(cfg, extra_resolved)
            ledger_extra = Ledger(extra_resolved)
            hook_slot: Dict[str, Any] = {}

            def hook() -> None:
                hook_slot["handle"].close()
                ledger_extra.append(_submit_row("node-added", "local", graph="task-added"))

            hook_slot["handle"] = take(key, placement=REMOTE, lane="lane-r1", config_dir=cfg)
            slots._occupancy_observation_hook = hook
            try:
                shown = occupancy(config_dir=cfg, now=1_700_000_010)
            finally:
                slots._occupancy_observation_hook = None
            entry = shown["hosts"][HOST]
            self.assertEqual(entry["engine_total"], len(entry["engine_seats"]))
            self.assertEqual(entry["engine_total"], 1)
            self.assertEqual(entry["engine_seats"][0]["node"], node)
            after = occupancy(config_dir=cfg, now=1_700_000_010)
            self.assertEqual(after["hosts"][HOST]["engine_total"], 2)
            self.assertEqual(len(after["hosts"][HOST]["engine_seats"]), 2)
            self.assertEqual(after["hosts"][HOST]["engine_seats"][0]["state_dir"], resolved)

    def test_d_identity_gap_two_hosts_empty_host_and_spaced_state_dir(self) -> None:
        hosts = {
            HOST: {"placements": ["local"], "max_total": 2, "max_heavy": 2},
            HOST_B: {"placements": [REMOTE], "max_total": 2, "max_heavy": 2},
        }
        with _cfg(_limits(hosts)) as cfg:
            spaced = cfg.parent / "state with space"
            legacy = _submit_row("node-legacy", REMOTE)
            legacy.pop("attempt")
            legacy.pop("fence")
            spaced_resolved = _write_ledger(spaced, [legacy])
            _register_state(cfg, spaced_resolved)
            only_b = occupancy(config_dir=cfg, now=1_700_000_010)["hosts"]
            self.assertEqual(only_b[HOST]["engine_seats"], [])
            self.assertEqual(only_b[HOST_B]["engine_total"], 1)
            (legacy_row,) = only_b[HOST_B]["engine_seats"]
            self.assertEqual((legacy_row["node"], legacy_row["state_dir"]), ("node-legacy", spaced_resolved))
            with take("seat-local", placement="local", lane="lane-l1", config_dir=cfg), \
                    take("seat-remote", placement=REMOTE, lane="lane-r2", config_dir=cfg):
                both = occupancy(config_dir=cfg, now=1_700_000_010)["hosts"]
                self.assertEqual(len(both[HOST]["engine_seats"]), 1)
                self.assertEqual(len(both[HOST_B]["engine_seats"]), 2)
                self.assertEqual(both[HOST]["engine_total"], len(both[HOST]["engine_seats"]))
                self.assertEqual(both[HOST_B]["engine_total"], len(both[HOST_B]["engine_seats"]))

    def test_engine_total_minus_one_row_breaks_consistency(self) -> None:
        """Negative sample: tampering engine_total away from row count is detectable."""
        with _cfg(_limits(_host(total=2, heavy=2))) as cfg:
            state = cfg.parent / "state"
            _register_state(cfg, _write_ledger(state, [_submit_row("node-one", REMOTE)]))
            shown = occupancy(config_dir=cfg, now=1_700_000_010)["hosts"][HOST]
            self.assertEqual(shown["engine_total"], len(shown["engine_seats"]))
            broken = dict(shown)
            broken["engine_total"] = shown["engine_total"] - 1
            self.assertNotEqual(broken["engine_total"], len(broken["engine_seats"]))


class HostDispatchTest(CliFlowMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.ledger = Ledger(self.state)
        self.model_fields = {
            "agent": "codex", "model": "gpt-5.4", "family": "openai", "effort": "high",
            "account": json.loads((self.config_dir / "routing.json").read_text())["group_members"]["openai"][0],
        }

    def _set_limits(self, hosts=None):
        limits = _limits(hosts, include_hosts=hosts is not None)
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _route(self, claim, placement=REMOTE, model_fields=None):
        self.ledger.append(dict(
            model_fields or self.model_fields, type="route", node=claim["node"], attempt=claim["attempt"],
            fence=claim["fence"], lane="fixture-lane", placement=placement,
        ))

    def _review_claim(self):
        common = {"risk": "small", "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {}}
        writer = self.intake_plan_claim(item_ref="fixture-graph", draft_split=[
            dict(common, id="fixture-writer", type="implement", hard_deps=[], owned_files=["src/app.py"]),
            dict(common, id="fixture-review", type="review", hard_deps=["fixture-writer"],
                 review_of="fixture-writer", owned_files=[]),
        ])
        binding = dict(node=writer["node"], graph="fixture-graph", attempt=writer["attempt"],
                       fence=writer["fence"], sample_ref="ctx_fixture_writer", placement="local")
        self.ledger.append_many([
            dict(binding, type="submit", state="submitted", status="submitted", family="openai"),
            dict(binding, type="receipt", state="completed", status="completed", exit_code=0, commit=self.base_sha),
        ])
        code, rows, err = self.invoke("next")
        self.assertEqual((code, rows[0]["node"]), (0, "fixture-review"), err)
        route_fields = json.loads((self.config_dir / "routing.json").read_text())
        review_model = next(r for r in route_fields["ratings"] if r["task_type"] == "review")
        model_fields = {k: review_model[k] for k in ("agent", "model", "family", "effort")}
        model_fields["account"] = route_fields["group_members"][review_model["group"]][0]
        self._route(rows[0], model_fields=model_fields)
        return rows[0]["node"]

    def _dispatch(self, node="impl-1"):
        code, rows, err = self.invoke("dispatch", node, "--spec-file", str(self.spec_file))
        self.assertTrue(rows, err)
        return code, rows[0]

    def _submit(self, record, *, placement, ledger, **_kwargs):
        ledger.append(dispatch.remote_dispatch._event(
            record, placement, 1700000000, "submit", state="submitted", status="submitted", sample_ref="ctx_fixture",
        ))
        return dispatch.exec_local._result_from_dispatch(
            record, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id="ctx_fixture",
        )

    def test_remote_writer_refuses_host_total_before_submit(self):
        self._set_limits(_host(total=1, heavy=1))
        self._route(self.intake_plan_claim())
        before = self.ledger.read_events()
        with (
            take("fixture-blocker", placement="local", lane="fixture-local", config_dir=self.config_dir),
            patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute,
        ):
            code, result = self._dispatch()
            self.assertEqual((code, result.get("slot_reason")), (1, "host_full"))
            execute.assert_not_called()
            self.assertEqual(self.ledger.read_events(), before)
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {"fixture-blocker"})

    def test_remote_writer_refuses_heavy_cap_and_review_uses_light_seat(self):
        self._set_limits(_host(total=3, heavy=1))
        self._route(self.intake_plan_claim())
        with take("fixture-blocker", placement="local", lane="fixture-local", config_dir=self.config_dir):
            with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute:
                code, result = self._dispatch()
                self.assertEqual((code, result.get("slot_reason")), (1, "host_heavy_full"))
                execute.assert_not_called()
            self.assertEqual(self.invoke("release", "impl-1", "--reason", "fixture reset")[0], 0)
            review = self._review_claim()

            def submit_review(record, **kwargs):
                used = occupancy(config_dir=self.config_dir)["hosts"][HOST]
                self.assertEqual((used["engine_total"], used["heavy"]), (2, 1))
                return self._submit(record, **kwargs)

            with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=submit_review) as execute:
                code, result = self._dispatch(review)
                self.assertEqual((code, result["dispatched"]), (0, True), result)
                execute.assert_called_once()
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {"fixture-blocker"})

    def test_cloud_dispatch_counts_toward_mapped_host(self):
        placement = "cursor_cloud"
        self._set_limits(_host(total=2, heavy=2, placements=("local", placement)))
        path = self.config_dir / "routing.json"
        routing = json.loads(path.read_text())
        model_fields = dict(self.model_fields, agent="cursor", model="composer-2.5", family="cursor")
        rating = dict(model_fields, id="fixture-cloud", source="synthetic", task_type="implement", group="cursor", priority=0)
        del rating["account"]
        routing["ratings"].append(rating)
        path.write_text(json.dumps(routing), encoding="utf-8")
        self._route(self.intake_plan_claim(), placement, model_fields)

        def submit_cloud(record, **kwargs):
            shown = occupancy(config_dir=self.config_dir)["hosts"][HOST]
            self.assertEqual((shown["engine_total"], shown["heavy"]), (1, 1))
            return self._submit(record, **kwargs)

        with patch.object(dispatch.cursor_cloud, "execute_cursor_cloud", side_effect=submit_cloud) as execute:
            code, result = self._dispatch()
            self.assertEqual((code, result["dispatched"]), (0, True), result)
            execute.assert_called_once()
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 0)

    def test_remote_only_run_appears_in_host_registry_count(self):
        self._set_limits(_host(total=2, heavy=2))
        self._route(self.intake_plan_claim())
        with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit):
            code, result = self._dispatch()
        self.assertEqual((code, result["dispatched"]), (0, True), result)
        self.assertEqual(host_reservations.counts(config_dir=self.config_dir), {REMOTE: {"remote": 1}})
        entry = json.loads(host_reservations.registry_path(self.config_dir).read_bytes())
        self.assertEqual((entry["state_dirs"], entry["entries"]), ([self.state], {}))

    def test_mapped_remote_dispatch_reuses_driver_seat_through_its_receipt(self):
        self._set_limits(_host(total=1, heavy=1))
        claim = self.intake_plan_claim()
        self._route(claim)
        node = claim["node"]
        holders = slot_hold._DriverSlots(self.ledger, self.config_dir)
        attempt = slot_hold.Attempt.from_event(node, claim)
        key = slot_hold.slot_key(self.state, attempt.task, node, attempt.number, attempt.fence)

        def submit_with_driver_seat(record, **kwargs):
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {key})
            return self._submit(record, **kwargs)

        def invoke_cli(cmd, env):
            with patch.dict(os.environ, env):
                code, result = self._dispatch(node)
            return subprocess.CompletedProcess(cmd, code, json.dumps(result), "")

        invoke = holders.dispatch(invoke_cli, node, claim, {"placement": REMOTE, "lane": "fixture-lane"})
        with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=submit_with_driver_seat) as execute:
            result = invoke(["workro", "dispatch", node], {})
            self.assertEqual(result.returncode, 0, result.stdout)
            execute.assert_called_once()
        self.assertEqual(snapshot(config_dir=self.config_dir).keys, {key})
        submit = self.ledger.read_events()[-1]
        self.assertEqual(submit["type"], "submit")
        self.ledger.append(dict(submit, type="receipt", state="completed", status="completed", exit_code=0))
        holders.settle(node, claim["attempt"])
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 0)

    def test_registry_failure_releases_dispatch_owned_seat_before_submit(self):
        self._set_limits(_host(total=1, heavy=1))
        self._route(self.intake_plan_claim())
        before = self.ledger.read_events()
        host_reservations.registry_path(self.config_dir).write_text("{", encoding="utf-8")
        with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute:
            code, result = self._dispatch()
            self.assertEqual((code, result.get("reason")), (1, "registry_unreadable"))
            execute.assert_not_called()
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 0)
        self.assertEqual(self.ledger.read_events(), before)

    def test_remote_dispatch_without_hosts_map_keeps_dispatch_decision(self):
        self._set_limits()
        self._route(self.intake_plan_claim())

        def submit_without_host(record, **kwargs):
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {"fixture-blocker"})
            return self._submit(record, **kwargs)

        with (
            take("fixture-blocker", placement="local", lane="fixture-local", config_dir=self.config_dir),
            patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=submit_without_host),
        ):
            code, result = self._dispatch()
        self.assertEqual((code, result["dispatched"]), (0, True), result)

    def _cap_remote(self, **updates):
        limits = dict(_limits(include_hosts=False), max_inflight_dispatches_by_placement={REMOTE: 1}, **updates)
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _other_run_submits(self):
        """Give another registered run one submission that fills the capped placement."""
        other = Ledger(str(self.root / "other-state"))
        other.append(_submit_row("other-node", REMOTE, sample_ref="ctx_other"))
        host_reservations.register_state_dir(other.state_dir, config_dir=self.config_dir)
        return other

    def test_placement_cap_counts_the_submission_of_another_run_until_its_receipt(self):
        self._cap_remote()
        other = self._other_run_submits()
        self._route(self.intake_plan_claim())
        before = self.ledger.read_events()
        with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute:
            code, result = self._dispatch()
            self.assertEqual((code, result["reason"], result.get("slot_reason")),
                             (1, "workro_inflight_cap", "placement_cap_reached"))
            execute.assert_not_called()
            self.assertEqual(self.ledger.read_events(), before)
            other.append(_submit_row("other-node", REMOTE, sample_ref="ctx_other", type="receipt",
                                     state="completed", status="completed", exit_code=0))
            code, result = self._dispatch()
        self.assertEqual((code, result["dispatched"]), (0, True), result)
        # The seat ended with the command, and the submit row now holds the place for every run.
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 0)
        self.assertEqual(slots.probe("third-run", {"lane": REMOTE}, kind="heavy")["lane"].current, 1)

    def test_adding_a_host_during_dispatch_cannot_skip_a_full_placement(self):
        self._cap_remote()
        self._other_run_submits()
        self._route(self.intake_plan_claim())
        before = self.ledger.read_events()
        path = self.config_dir / "limits.json"
        read_limits = slots._read_limits

        def add_host_after_read(*args, **kwargs):
            limits = read_limits(*args, **kwargs)
            if "hosts" not in limits:
                replacement = path.with_suffix(".tmp")
                replacement.write_text(json.dumps(dict(limits, hosts=_host(4, 4))), encoding="utf-8")
                replacement.replace(path)
            return limits

        with (
            patch.object(slots, "_read_limits", side_effect=add_host_after_read),
            patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute,
        ):
            code, result = self._dispatch()
        self.assertIn("hosts", json.loads(path.read_text()))
        self.assertEqual((code, result.get("reason"), result.get("slot_reason")),
                         (1, "workro_inflight_cap", "placement_cap_reached"))
        execute.assert_not_called()
        self.assertEqual(self.ledger.read_events(), before)
        self.assertEqual(slots.probe("third-run", {"lane": REMOTE}, kind="heavy")["lane"].current, 1)

    def test_capped_dispatch_holds_its_own_seat_under_a_driver_and_ignores_the_shared_total(self):
        self._cap_remote(max_inflight_dispatches=1)
        self._route(self.intake_plan_claim())

        def submit(record, **kwargs):
            self.assertEqual(snapshot(config_dir=self.config_dir).placement, {"local": 1, REMOTE: 1})
            used = lambda: slots.probe("second-run", {"lane": REMOTE}, kind="heavy")["lane"].current
            self.assertEqual(used(), 1)
            result = self._submit(record, **kwargs)
            self.assertEqual(used(), 1)  # The live seat and its own submit row are one attempt.
            return result

        with (
            take("fixture-blocker", placement="local", lane="fixture-local", config_dir=self.config_dir),
            patch.dict(os.environ, {slot_hold.DRIVER_SLOT_ENV: slot_hold.NONLOCAL_DISPATCH}),
            patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=submit) as execute,
        ):
            code, result = self._dispatch()
            self.assertEqual((code, result["dispatched"]), (0, True), result)
            execute.assert_called_once()
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {"fixture-blocker"})

    def test_unreadable_other_ledger_refuses_only_a_capped_placement(self):
        other = self._other_run_submits()
        Path(other.path).write_text("{\n", encoding="utf-8")
        self._cap_remote()
        self._route(self.intake_plan_claim())
        with patch.object(dispatch.remote_dispatch, "execute_remote", side_effect=self._submit) as execute:
            code, result = self._dispatch()
            self.assertEqual((code, result["reason"]), (1, "ledger_unreadable"))
            execute.assert_not_called()
            self._set_limits()
            code, result = self._dispatch()
            self.assertEqual((code, result["dispatched"]), (0, True), result)


class SeatProbeTest(unittest.TestCase):
    def _codes(self, cfg, lanes, kind="heavy", key="fixture-probe"):
        return {lane: (exc.code, exc.cap_kind) for lane, exc in slots.probe(key, lanes, kind=kind, config_dir=cfg).items()}

    def test_inflight_loads_preserve_a_limits_only_directory(self) -> None:
        with _cfg(_limits(include_hosts=False)) as cfg:
            before = {path.name: path.read_bytes() for path in cfg.iterdir()}
            self.assertEqual(slots.inflight_loads(config_dir=cfg), ({}, {}))
            self.assertEqual({path.name: path.read_bytes() for path in cfg.iterdir()}, before)

    def test_uncapped_cloud_route_creates_no_reservation_files(self) -> None:
        node, config, readings = _backup_review_env()
        lanes = config["lanes"]["lanes"]
        config["lanes"]["lanes"] = [lane for lane in lanes if lane["placement"] == "claude_cloud"]
        with _cfg(config["limits"]) as cfg:
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg), "WORKRO_STATE_DIR": str(cfg.parent / "state")}):
                decision = dispatch.route_after_dispatch_failures(
                    route.route, node, config, readings, _NOW_ISO, events=[], fence=1, attempt=1)
            self.assertEqual(decision["placement"], "claude_cloud", decision)
            self.assertEqual(list(cfg.iterdir()), [cfg / "limits.json"])

    def test_mapped_placement_can_fill_while_the_host_still_has_room(self):
        limits = dict(_limits(_host(total=4, heavy=4)), max_inflight_dispatches_by_placement={REMOTE: 1})
        with _cfg(limits) as cfg:
            state = _write_ledger(cfg.parent / "other-state", [_submit_row("other-node", REMOTE)])
            _register_state(cfg, state)
            lanes = {"lane-a": REMOTE, "lane-b": REMOTE, "lane-c": "local"}
            self.assertEqual(self._codes(cfg, lanes), {
                "lane-a": ("placement_cap_reached", "placement"),
                "lane-b": ("placement_cap_reached", "placement"),
            })
            with self.assertRaises(SlotRefused) as refused:
                take("writer", placement=REMOTE, lane="lane-a", config_dir=cfg)
            self.assertEqual((refused.exception.code, refused.exception.current), ("placement_cap_reached", 1))

    def test_probe_reports_the_refusal_take_raises_for_every_cap(self) -> None:
        cases = {
            "total": (dict(max_inflight_dispatches=1), "total_cap_reached"),
            "plane": (dict(plane_caps={"value": {"cloud": 4, "remote": 1, "vm": 1, "local": 4}}), "plane_cap_reached"),
            "placement": (dict(max_inflight_dispatches_by_placement={REMOTE: 1}), "placement_cap_reached"),
            "lane": (dict(max_inflight_dispatches_by_lane={"lane-r1": 1}), "lane_cap_reached"),
            "host": (dict(hosts=_host(total=1, heavy=1)), "host_full"),
            "host_heavy": (dict(hosts=_host(total=2, heavy=1)), "host_heavy_full"),
        }
        for cap_kind, (updates, code) in cases.items():
            limits = dict(_limits(_host(total=4, heavy=4)), **updates)
            with self.subTest(cap_kind=cap_kind), _cfg(limits) as cfg:
                self.assertEqual(self._codes(cfg, {"lane-r1": REMOTE}), {})
                with take("other-run", placement=REMOTE, lane="lane-r1", config_dir=cfg):
                    self.assertEqual(self._codes(cfg, {"lane-r1": REMOTE}), {"lane-r1": (code, cap_kind)})
                    with self.assertRaises(SlotRefused) as refused:
                        take("fixture-probe", placement=REMOTE, lane="lane-r1", config_dir=cfg)
                    self.assertEqual((refused.exception.code, refused.exception.cap_kind), (code, cap_kind))
                    light = {} if cap_kind == "host_heavy" else {"lane-r1": (code, cap_kind)}
                    self.assertEqual(self._codes(cfg, {"lane-r1": REMOTE}, kind="light"), light)

    def test_probe_publishes_and_prunes_nothing(self) -> None:
        with _cfg(_limits(_host(total=2, heavy=1))) as cfg:
            slots.add_hold(HOST, kind="heavy", ref="manual-old", ttl_s=60, config_dir=cfg, now=time.time() - 7200)
            slots.add_hold(HOST, kind="heavy", ref="manual-live", ttl_s=600, config_dir=cfg)
            take("ended-run", placement="local", lane="lane-l1", kind="light", config_dir=cfg).close()
            # The take above pruned the expired hold, so record another one.
            slots.add_hold(HOST, kind="light", ref="manual-old", ttl_s=60, config_dir=cfg, now=time.time() - 7200)
            store = slots.capacity_dir(cfg)
            before = {path.name: path.read_bytes() for path in store.iterdir()}
            self.assertEqual(self._codes(cfg, {"lane-l1": "local"}), {"lane-l1": ("host_heavy_full", "host_heavy")})
            self.assertEqual(self._codes(cfg, {"lane-l1": "local"}, kind="light"), {})
            self.assertEqual({path.name: path.read_bytes() for path in store.iterdir()}, before)

    def test_probe_ignores_own_key_and_lanes_that_take_no_seat(self) -> None:
        with _cfg(_limits(_host(total=1, heavy=1))) as cfg:
            with take("same-claim", placement="local", lane="lane-l1", config_dir=cfg):
                self.assertEqual(self._codes(cfg, {"lane-l1": "local"}, key="same-claim"), {})
                self.assertEqual(self._codes(cfg, {"lane-l1": "local", "lane-o1": OTHER_REMOTE}),
                                 {"lane-l1": ("host_full", "host")})


class SharedSeatRouteTest(CliFlowMixin, unittest.TestCase):
    """Route through the command while other runs hold shared seats."""

    WRITER_LANES = ("local_orca_worker", "writer_b")
    REVIEW_LANES = ("local_audit", "review_b")

    def setUp(self):
        super().setUp()
        self.ledger = Ledger(self.state)
        self._edit("lanes.json", lambda doc: doc["lanes"].extend(
            dict(row, id=lane, priority=2) for row, lane in zip(list(doc["lanes"]), ("writer_b", "review_b"))))

    def _edit(self, name, change):
        path = self.config_dir / name
        doc = json.loads(path.read_text())
        change(doc)
        path.write_text(json.dumps(doc), encoding="utf-8")

    def _limit(self, **updates):
        self._edit("limits.json", lambda doc: doc.update(updates))

    def _cap_lanes(self, *lanes):
        self._limit(max_inflight_dispatches_by_lane={lane: 1 for lane in lanes})

    def _other_run(self, lane, *, placement="local", kind="heavy"):
        slot = take(f"other-run:{lane}", placement=placement, lane=lane, kind=kind, config_dir=self.config_dir)
        self.addCleanup(slot.close)
        return slot

    def _claim_review(self):
        """Complete a writer, then claim its review."""
        common = {"risk": "small", "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {}}
        writer = self.intake_plan_claim(item_ref="fixture-graph", draft_split=[
            dict(common, id="fixture-writer", type="implement", hard_deps=[], owned_files=["src/app.py"]),
            dict(common, id="fixture-review", type="review", hard_deps=["fixture-writer"],
                 review_of="fixture-writer", owned_files=[]),
        ])
        binding = dict(node=writer["node"], graph="fixture-graph", attempt=writer["attempt"], fence=writer["fence"],
                       sample_ref="ctx_fixture_writer", placement="local")
        self.ledger.append_many([
            dict(binding, type="submit", state="submitted", status="submitted", family="openai"),
            dict(binding, type="receipt", state="completed", status="completed", exit_code=0, commit=self.base_sha),
        ])
        code, rows, err = self.invoke("next")
        self.assertEqual((code, rows[0].get("node")), (0, "fixture-review"), err)
        return rows[0]["node"]

    def _route_process(self, node, state_dir=None):
        """Route in this process with the command line that a driver gives its route command."""
        with patch("sys.argv", ["workro", "--state-dir", state_dir or self.state, "route", node]):
            return self.invoke("route", node)

    def _routed(self, node, snapshot=None):
        with patch("workro.cli.readings.snapshot", return_value=snapshot or self.fresh_snapshot()):
            code, rows, err = self._route_process(node)
        self.assertEqual(code, 0, err)
        return rows[0]["decision"]

    def _refused(self, node, snapshot=None, *, state_dir=None):
        with patch("workro.cli.readings.snapshot", return_value=snapshot or self.fresh_snapshot()):
            code, rows, _ = self._route_process(node, state_dir)
        self.assertEqual((code, rows[0]["routed"]), (1, False))
        return rows[0]

    @staticmethod
    def _rows(decision):
        return {row["cand"].split("/")[0]: row["reason"] for row in decision["excluded"]}

    def _waits(self):
        return [ev for ev in self.ledger.read_events() if ev["type"] == "supervisor_message"]

    def test_writer_and_review_take_the_second_lane_when_another_run_fills_the_best(self):
        limits = {"max_inflight_dispatches_by_lane": {"local_orca_worker": 1, "local_audit": 1}}
        self._limit(**limits)
        self._other_run("local_orca_worker")
        self._other_run("local_audit", kind="light")
        before = {name: (self.config_dir / name).read_bytes() for name in ("limits.json", "lanes.json")}
        writer = self.intake_plan_claim()["node"]
        decision = self._routed(writer)
        self.assertEqual(decision["lane_id"], "writer_b")
        self.assertEqual(self._rows(decision)["local_orca_worker"], "lane_inflight_cap")
        self.assertEqual(self.invoke("release", writer, "--reason", "fixture reset")[0], 0)
        review = self._claim_review()
        decision = self._routed(review)
        self.assertEqual(decision["lane_id"], "review_b")
        self.assertEqual(self._rows(decision)["local_audit"], "lane_inflight_cap")
        self.assertEqual(self._waits(), [])
        self.assertEqual({name: (self.config_dir / name).read_bytes() for name in before}, before)
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 2)

    def test_router_skips_the_lane_of_a_placement_that_another_run_filled(self):
        placement = "claude_cloud"
        write_synthetic_repo_policy(self.config_dir, self.REPO)
        self._edit("lanes.json", lambda doc: doc["lanes"][0].update(placement=placement))
        self._limit(max_inflight_dispatches_by_placement={placement: 1})
        node = self.intake_plan_claim()["node"]
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")
        other = Ledger(str(self.root / "other-state"))
        other.append(_submit_row("other-node", placement, sample_ref="ctx_other"))
        host_reservations.register_state_dir(other.state_dir, config_dir=self.config_dir)
        decision = self._routed(node)
        self.assertEqual(decision["lane_id"], "writer_b")
        self.assertEqual(self._rows(decision)["local_orca_worker"], "lane_inflight_cap")
        other.append(_submit_row("other-node", placement, sample_ref="ctx_other", type="receipt",
                                 state="completed", status="completed", exit_code=0))
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")

    def test_writer_takes_the_lane_that_no_other_run_loads(self):
        node = self.intake_plan_claim()["node"]
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")
        other = Ledger(str(self.root / "other-state"))
        row = dict(lane="local_orca_worker", sample_ref="ctx_other")
        other.append(_submit_row("other-node", "local", **row))
        host_reservations.register_state_dir(other.state_dir, config_dir=self.config_dir)
        decision = self._routed(node)
        self.assertEqual(decision["lane_id"], "writer_b")
        self.assertNotIn("local_orca_worker", self._rows(decision))
        other.append(_submit_row("other-node", "local", type="receipt", state="completed", status="completed",
                                 exit_code=0, **row))
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")
        with self._other_run("local_orca_worker"):
            self.assertEqual(self._routed(node)["lane_id"], "writer_b")
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")

    def test_every_router_call_gets_the_loads_unless_they_are_empty_or_unreadable(self):
        self._cap_lanes("local_orca_worker")
        calls = []

        def router(*args, excluded_lanes, **kwargs):
            calls.append({name: kwargs[name] for name in kwargs if name.startswith("load_")})
            # Name the full lane first, then none, so that every kind of call is made.
            free = "local_orca_worker" not in excluded_lanes
            return {"placement": "local" if free else None, "lane_id": "local_orca_worker"}

        self._helper_route(router)
        self.assertEqual(calls, [{}])
        calls.clear()
        self._other_run("local_orca_worker")
        self._helper_route(router)
        self.assertGreater(len(calls), 2)
        loads = {"load_by_lane": {"local_orca_worker": 1}, "load_by_plane": {"local": 1}}
        self.assertEqual(calls, [loads] * len(calls))
        for error in (SlotError("fixture"), OSError("fixture")):
            calls.clear()
            with patch.object(slots, "inflight_loads", side_effect=error):
                self._helper_route(router)
            self.assertEqual(calls, [{}] * len(calls))
            self.assertTrue(calls)

    def test_unreadable_ledger_refuses_a_route_with_a_capped_live_lane(self):
        write_synthetic_repo_policy(self.config_dir, self.REPO)
        self._edit("lanes.json", lambda doc: doc["lanes"][0].update(placement="claude_cloud"))
        node = self.intake_plan_claim()["node"]
        other = Ledger(str(self.root / "other-state"))
        other.append(_submit_row("other-node", "claude_cloud"))
        host_reservations.register_state_dir(other.state_dir, config_dir=self.config_dir)
        Path(other.path).write_text("{\n", encoding="utf-8")
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")
        self._limit(max_inflight_dispatches_by_placement={"claude_cloud": 1})
        self.assertEqual(self._refused(node)["reason"], "seats_unreadable")

    def test_full_lane_is_no_candidate_for_the_backup_ranking(self):
        node, config, readings = _backup_review_env(priorities={"codex": 0, "claude": 1, "grok": 2})
        for account in readings["accounts"]:
            if account["family"] == "openai":
                account["windows"] = {"5h": 80, "7d": 19}
        config["limits"].update(
            max_inflight_dispatches_by_lane={"codex-remote": 1}, hosts=_host(4, 4, placements=(REMOTE,)),
        )
        (self.config_dir / "limits.json").write_text(json.dumps(config["limits"]), encoding="utf-8")
        self._other_run("codex-remote", placement=REMOTE, kind="light")
        decision = dispatch.route_after_dispatch_failures(
            route.route, node, config, readings, _NOW_ISO, events=[], fence=1, attempt=1)
        self.assertEqual(decision["placement"], "claude_cloud", decision)
        self.assertEqual(self._rows(decision)["codex-remote"], "lane_inflight_cap")

    def test_full_second_writer_leaves_a_single_legal_candidate(self):
        self._cap_lanes("writer_b")
        node = self.intake_plan_claim()["node"]
        self.assertFalse(self._routed(node)["single_legal_candidate"])
        self._other_run("writer_b")
        decision = self._routed(node)
        self.assertEqual((decision["lane_id"], decision["single_legal_candidate"]), ("local_orca_worker", True))

    def test_wait_writes_one_line_then_takes_the_first_free_lane(self):
        self._cap_lanes(*self.WRITER_LANES)
        best, second = (self._other_run(lane) for lane in self.WRITER_LANES)
        claim = self.intake_plan_claim()
        node = claim["node"]
        before = self.ledger.read_events()
        for _ in range(3):
            doc = self._refused(node)
            self.assertEqual(doc["reason"], "no_legal_candidate")
            self.assertEqual({self._rows(doc)[lane] for lane in self.WRITER_LANES}, {"lane_inflight_cap"})
        (line,) = self.ledger.read_events()[len(before):]
        self.assertGreater(line.pop("timestamp"), 0)
        self.assertEqual(line, {"type": "supervisor_message", "node": node, "attempt": claim["attempt"],
                                "fence": claim["fence"], "status": "waiting", "reason": "lane_inflight_cap"})
        second.close()
        self.assertEqual(self._routed(node)["lane_id"], "writer_b")
        best.close()
        self.assertEqual(self._routed(node)["lane_id"], "local_orca_worker")
        # A route was recorded, so a later wait of the same claim is a new one.
        self._other_run(self.WRITER_LANES[0])
        self._other_run(self.WRITER_LANES[1])
        self._refused(node)
        self._refused(node)
        self.assertEqual(len(self._waits()), 2)

    def test_wait_line_changes_no_replayed_state(self):
        self._cap_lanes(*self.WRITER_LANES)
        for lane in self.WRITER_LANES:
            self._other_run(lane)
        node = self.intake_plan_claim()["node"]
        before = self.ledger.read_events()
        self._refused(node)
        after = self.ledger.read_events()
        self.assertEqual(len(after), len(before) + 1)
        for read in (dispatch.replay_ledger_nodes, dispatch._inflight_totals,
                     lambda events: dispatch.latest_route_event(events, node),
                     lambda events: dispatch.failed_lanes(events, node, 1, fence=1)):
            self.assertEqual(read(after), read(before))

    def test_wait_line_is_not_written_to_a_ledger_the_route_did_not_read(self):
        self._cap_lanes(*self.WRITER_LANES)
        for lane in self.WRITER_LANES:
            self._other_run(lane)
        node = self.intake_plan_claim()["node"]
        other = Ledger(str(self.root / "other-state"))
        other.append({"type": "claim", "node": node, "attempt": 1, "fence": 1, "status": "claimed"})
        before = other.read_events()
        with patch.dict(os.environ, WORKRO_STATE_DIR=other.state_dir):
            self._refused(node, state_dir=other.state_dir)
        self.assertEqual((other.read_events(), self._waits()), (before, []))

    def test_full_heavy_seats_stop_the_writer_and_admit_the_review(self):
        self._limit(hosts=_host(total=3, heavy=1, placements=("local",)))
        self._other_run("other-lane")
        writer = self.intake_plan_claim()["node"]
        self.assertEqual({self._rows(self._refused(writer))[lane] for lane in self.WRITER_LANES}, {"lane_inflight_cap"})
        self.assertEqual(self.invoke("release", writer, "--reason", "fixture reset")[0], 0)
        self.assertEqual(self._routed(self._claim_review())["lane_id"], "local_audit")

    def test_unreadable_seats_refuse_the_route(self):
        self._limit(hosts=_host(total=3, heavy=3, placements=("local",)))
        slots.add_hold(HOST, kind="light", ref="manual-worker", ttl_s=60, config_dir=self.config_dir)
        (slots.capacity_dir(self.config_dir) / slots.HOLDS_FILENAME).write_text("{")
        node = self.intake_plan_claim()["node"]
        before = self.ledger.read_events()
        doc = self._refused(node)
        self.assertEqual((doc["reason"], doc["excluded"]), ("seats_unreadable", []))
        self.assertEqual(self.ledger.read_events(), before)

    def test_local_plane_cap_is_a_lane_cap_and_invalid_limits_stay_with_the_router(self):
        self._limit(local_workers={"value": [1, 1]}, plane_caps={"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 1}})
        self._other_run("other-lane")
        node = self.intake_plan_claim()["node"]
        self.assertEqual({self._rows(self._refused(node))[lane] for lane in self.WRITER_LANES}, {"lane_inflight_cap"})
        self._limit(max_inflight_dispatches_by_lane={"writer_b": -1})
        self.assertEqual(self._refused(node)["reason"], "invalid threshold in limits.json")

    def _present(self, limits, lanes, full):
        config = {"limits": limits, "lanes": {"lanes": []}}
        return dispatch._present_full_lanes(config, lanes, full, {}, {})

    def test_plane_cap_uses_the_plane_count_unless_another_lane_there_is_open(self):
        limits, full = _limits(), {"lane-r1": "plane_inflight_cap"}
        config, by_lane, by_plane = self._present(limits, {"lane-r1": REMOTE}, full)
        self.assertEqual((by_lane, by_plane), ({}, {"remote": 4}))
        config, by_lane, by_plane = self._present(limits, {"lane-r1": REMOTE, "lane-o1": OTHER_REMOTE}, full)
        self.assertEqual((by_lane, by_plane), ({"lane-r1": 1}, {}))
        self.assertEqual(config["limits"][route.LANE_INFLIGHT_CAP_KEY], {"value": {"lane-r1": 1}})
        self.assertEqual(limits, _limits())
        named = dispatch._name_full_lanes({"excluded": [{"cand": "lane-r1/model", "reason": "lane_inflight_cap"}]}, full, set())
        self.assertEqual(named["excluded"], [{"cand": "lane-r1/model", "reason": "plane_inflight_cap"}])

    def _helper_route(self, router):
        lanes = json.loads((self.config_dir / "lanes.json").read_text())
        return dispatch.route_after_dispatch_failures(
            router, {"id": "fixture-node", "type": "implement"}, {"lanes": lanes, "limits": {}}, {}, "now",
            events=[], fence=1, attempt=1)

    def test_a_full_lane_the_router_still_returns_is_excluded_and_asked_again(self):
        self._cap_lanes("local_orca_worker")
        self._other_run("local_orca_worker")

        def router(node, config, snap, now, *, excluded_lanes, **kwargs):
            # These in-memory limits are invalid, so only the exclusion can remove the full lane.
            rows = [{"cand": lane, "reason": "previous_attempt_failed"} for lane in sorted(excluded_lanes)]
            lane = next(lane for lane in self.WRITER_LANES if lane not in excluded_lanes)
            return {"placement": "local", "lane_id": lane, "excluded": rows}

        result = self._helper_route(router)
        self.assertEqual(result["lane_id"], "writer_b")
        self.assertEqual(result["excluded"], [{"cand": "local_orca_worker", "reason": "lane_inflight_cap"}])
        stuck = self._helper_route(lambda *args, **kwargs: {"placement": "local", "lane_id": "local_orca_worker"})
        self.assertEqual((stuck["placement"], stuck["reason"]), (None, "no_legal_candidate"))
        self.assertEqual(
            stuck["excluded"],
            [{"cand": "local_orca_worker", "reason": "lane_inflight_cap", "legal_with_free_seat": True}],
        )

    def _check_peer_stop(self, doc, *, expect_seat_wait):
        cmd = ["workro", "route", "impl-1", "--exclude-writer-family", "anthropic"]
        detail = dispatch.format_failure_detail(doc, SimpleNamespace(returncode=1, stdout="", stderr=""))
        with self.assertRaises(rework_writer._PeerRouteRefused) as refused:
            rework_writer.check_route_failure(cmd, str(self.config_dir), doc, detail)
        self.assertIs(refused.exception.seat_wait, expect_seat_wait, doc)

        events = [
            {"type": "claim", "node": "impl-1", "attempt": 1, "fence": 1},
            {"type": "route", "node": "impl-1", "attempt": 1, "fence": 1, "family": "anthropic",
             "model": "claude-sonnet-4-6", "effort": "high", "placement": "local"},
            {"type": "submit", "node": "impl-1", "attempt": 1, "fence": 1, "family": "anthropic",
             "model": "claude-sonnet-4-6", "effort": "high", "placement": "local",
             "status": "submitted", "state": "submitted", "sample_ref": "ctx_1"},
            {"type": "receipt", "node": "impl-1", "attempt": 1, "fence": 1,
             "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": "ctx_1"},
            {"type": "reject", "node": "impl-1", "attempt": 1, "fence": 1, "reason": "review_rework"},
        ]

        def fail_request(*_flags):
            rework_writer.check_route_failure(cmd, str(self.config_dir), doc, detail)

        rejected = {"family": "anthropic", "model": "claude-sonnet-4-6", "effort": "high"}
        state_path = self.root / "review-state.json"
        initial = {"escalation": "escalated", "started": accept_policy.time.time() - 100.0}
        accept_policy.write_json(state_path, initial)
        failed = []

        def fake_fail(reason, status_cmd, rc=1):
            failed.append((reason, rc))

        with self.assertRaises(accept_policy.ReviewNeedsHuman) as stopped:
            rework_writer._peer_decision(fail_request, events, "impl-1", rejected, None, None)
        rework_writer.stop_review(state_path, dict(initial), stopped.exception, "workro status", fake_fail)
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(failed), 1)
        reason, rc = failed[0]
        self.assertEqual(rc, 20)
        if expect_seat_wait:
            self.assertEqual(saved, initial)
            self.assertIn("no_legal_candidate", reason)
            self.assertFalse(reason.startswith("needs_human"), reason)
        else:
            self.assertEqual((saved.get("status"), saved.get("escalation")), ("needs_human", "needs_human"))
            self.assertIn("stronger_writer_placement", saved)
            self.assertTrue(reason.startswith("needs_human: "), reason)

    def _refused_peer(self, node, snap):
        with patch("sys.argv", ["workro", "--state-dir", self.state, "route", node,
                                "--exclude-writer-family", "anthropic"]), \
                patch("workro.cli.readings.snapshot", return_value=snap):
            code, rows, _ = self.invoke("route", node, "--exclude-writer-family", "anthropic")
        self.assertEqual((code, rows[0]["routed"]), (1, False), rows)
        return rows[0]

    def test_rework_seat_wait_proof_combined_cases_on_real_router(self):
        # Leave one local writer lane so every test exercises the same full seat on the real router.
        self._edit("lanes.json", lambda doc: doc.__setitem__(
            "lanes", [row for row in doc["lanes"] if row["id"] != "writer_b"]))
        self._limit(local_host_load_max={"value": {"writer": 4.0, "review": 8.0}, "source": "synthetic"})
        node = self.intake_plan_claim()["node"]
        base_routing = (self.config_dir / "routing.json").read_text(encoding="utf-8")
        base_limits = (self.config_dir / "limits.json").read_text(encoding="utf-8")

        def reset_cfg():
            (self.config_dir / "routing.json").write_text(base_routing, encoding="utf-8")
            (self.config_dir / "limits.json").write_text(base_limits, encoding="utf-8")

        with patch.object(local_disk, "local_free_bytes", return_value=local_disk.MIN_LOCAL_FREE_BYTES + 1024) as disk_mock, \
                patch.object(os, "getloadavg", return_value=(1.0, 0.0, 0.0), create=True) as load_mock, \
                patch.object(route, "_local_memory_pressure", return_value=False) as mem_mock:
            # 1. Seat full and nothing else is wrong -> seat wait.
            self._cap_lanes("local_orca_worker")
            with take("other-run:full", placement="local", lane="local_orca_worker", config_dir=self.config_dir):
                doc = self._refused_peer(node, self.fresh_snapshot())
                self.assertEqual(doc["reason"], "no_legal_candidate")
                cap_rows = [r for r in doc["excluded"] if r.get("reason") == "lane_inflight_cap"]
                self.assertTrue(cap_rows and all(r.get("legal_with_free_seat") is True for r in cap_rows), doc)
                self._check_peer_stop(doc, expect_seat_wait=True)

            # 2-9. Seat full combined with another blocker: cap row still appears, so any-cap-row would fail.
            def make_below_tier():
                self._edit("routing.json", lambda d: d["ratings"][0].update(tier="S"))
                self._edit("routing.json", lambda d: d.__setitem__("state_machine_paths", ["src/app.py"]))
                return self.fresh_snapshot()

            def make_no_account():
                snap = self.fresh_snapshot()
                snap["accounts"] = []
                return snap

            def make_exhausted():
                snap = self.fresh_snapshot()
                for acct in snap["accounts"]:
                    acct["state"] = "exhausted"
                    acct["windows"] = {"5h": 0, "7d": 0}
                return snap

            combined = (
                ("below_tier", make_below_tier, {}),
                ("no_account", make_no_account, {}),
                ("all_exhausted", make_exhausted, {}),
                ("disk_unreadable", self.fresh_snapshot, {"disk": None}),
                ("disk_low", self.fresh_snapshot, {"disk": local_disk.MIN_LOCAL_FREE_BYTES - 1}),
                ("load_unreadable", self.fresh_snapshot, {"load": OSError("unreadable")}),
                ("load_high", self.fresh_snapshot, {"load": (10.0, 0.0, 0.0)}),
                ("memory_pressure", self.fresh_snapshot, {"mem": True}),
            )
            for label, snap_fn, env_overrides in combined:
                with self.subTest(case=label):
                    reset_cfg()
                    self._cap_lanes("local_orca_worker")
                    disk_mock.return_value = env_overrides.get("disk", local_disk.MIN_LOCAL_FREE_BYTES + 1024)
                    load_override = env_overrides.get("load", (1.0, 0.0, 0.0))
                    if isinstance(load_override, Exception):
                        load_mock.side_effect = load_override
                    else:
                        load_mock.side_effect = None
                        load_mock.return_value = load_override
                    mem_mock.return_value = env_overrides.get("mem", False)
                    snap = snap_fn()
                    with take(f"other-run:{label}", placement="local", lane="local_orca_worker", config_dir=self.config_dir):
                        doc = self._refused_peer(node, snap)
                    self.assertEqual(doc["reason"], "no_legal_candidate", doc)
                    # Negative control: a cap row is present, so checking only for a cap row would misclassify this.
                    self.assertTrue(any(r.get("reason") in dispatch._SEAT_CAP_REASONS for r in doc["excluded"]), doc)
                    self.assertFalse(any("legal_with_free_seat" in r for r in doc["excluded"]), doc)
                    self._check_peer_stop(doc, expect_seat_wait=False)

            disk_mock.return_value = local_disk.MIN_LOCAL_FREE_BYTES + 1024
            load_mock.side_effect = None
            load_mock.return_value = (1.0, 0.0, 0.0)
            mem_mock.return_value = False

            # 10. max_heavy 0 alone -> no seat wait.
            with self.subTest(case="max_heavy_zero_alone"):
                reset_cfg()
                self._limit(hosts=_host(total=2, heavy=0, placements=("local",)))
                doc = self._refused_peer(node, self.fresh_snapshot())
                self.assertEqual(doc["reason"], "no_legal_candidate", doc)
                self.assertTrue(any(r.get("reason") in dispatch._SEAT_CAP_REASONS for r in doc["excluded"]), doc)
                self.assertFalse(any("legal_with_free_seat" in r for r in doc["excluded"]), doc)
                self._check_peer_stop(doc, expect_seat_wait=False)

            # 11. max_heavy 0 behind a full lane with a positive cap -> first refusal has cap=1, still no seat wait.
            with self.subTest(case="max_heavy_zero_behind_positive_lane_cap"):
                reset_cfg()
                self._limit(
                    max_inflight_dispatches_by_lane={"local_orca_worker": 1},
                    hosts=_host(total=2, heavy=0, placements=("local",)),
                )
                with take("other-run:light", placement="local", lane="local_orca_worker", kind="light", config_dir=self.config_dir):
                    first_refusal = slots.probe("probe-key", {"local_orca_worker": "local"}, kind="heavy",
                                                config_dir=self.config_dir)["local_orca_worker"]
                    self.assertEqual((first_refusal.cap_kind, first_refusal.cap), ("lane", 1))
                    doc = self._refused_peer(node, self.fresh_snapshot())
                self.assertEqual(doc["reason"], "no_legal_candidate", doc)
                self.assertTrue(any(r.get("reason") in dispatch._SEAT_CAP_REASONS for r in doc["excluded"]), doc)
                self.assertFalse(any("legal_with_free_seat" in r for r in doc["excluded"]), doc)
                self._check_peer_stop(doc, expect_seat_wait=False)

            # 12. Remote host load (missing, invalid, high) with a full remote seat -> no seat wait.
            write_synthetic_repo_policy(self.config_dir, self.REPO)
            self._edit("lanes.json", lambda d: d["lanes"][0].update(placement=REMOTE))
            for label, remote_load in (
                ("remote_load_missing", None),
                ("remote_load_invalid", {"state": "error", "host": REMOTE}),
                ("remote_load_high", {"state": "ok", "host": REMOTE, "load_1m": 99.0, "taken_at": self.fresh_snapshot()["taken_at"]}),
            ):
                with self.subTest(case=label):
                    reset_cfg()
                    self._limit(
                        hosts=_host(total=4, heavy=4, placements=(REMOTE,)),
                        max_inflight_dispatches_by_lane={"local_orca_worker": 1},
                    )
                    snap = self.fresh_snapshot()
                    if remote_load is None:
                        snap.pop("remote_load", None)
                    else:
                        snap["remote_load"] = remote_load
                    with take(f"other-run:{label}", placement=REMOTE, lane="local_orca_worker", config_dir=self.config_dir):
                        doc = self._refused_peer(node, snap)
                    self.assertEqual(doc["reason"], "no_legal_candidate", doc)
                    self.assertFalse(any("legal_with_free_seat" in r for r in doc["excluded"]), doc)
                    self._check_peer_stop(doc, expect_seat_wait=False)

            # 13. All six zero-cap kinds make a writer seat permanently unreachable.
            for cap_kind, caps in (
                ("total", slots.SlotCaps(total=0)),
                ("plane", slots.SlotCaps(plane={"local": 0})),
                ("placement", slots.SlotCaps(placement={"local": 0})),
                ("lane", slots.SlotCaps(lane={"local_orca_worker": 0})),
                ("host_total", slots.SlotCaps(hosts={HOST: slots.HostCap(("local",), total=0, heavy=1)})),
                ("host_heavy", slots.SlotCaps(hosts={HOST: slots.HostCap(("local",), total=2, heavy=0)})),
            ):
                with self.subTest(zero_cap=cap_kind):
                    self.assertTrue(dispatch._writer_seat_never_free("local_orca_worker", "local", caps))
            self.assertFalse(dispatch._writer_seat_never_free(
                "local_orca_worker", "local",
                slots.SlotCaps(total=2, plane={"local": 2}, placement={"local": 2}, lane={"local_orca_worker": 1},
                               hosts={HOST: slots.HostCap(("local",), total=2, heavy=1)}),
            ))

    def test_free_seat_proof_only_adds_the_field_for_a_lane_id_with_a_slash(self):
        def one_slash_writer(doc):
            doc["lanes"] = [row for row in doc["lanes"] if row["id"] != "writer_b"]
            next(row for row in doc["lanes"] if row["id"] == "local_orca_worker")["id"] = "a/b"

        self._edit("lanes.json", one_slash_writer)
        self._cap_lanes("a/b")
        node = self.intake_plan_claim()["node"]
        snap = self.fresh_snapshot()
        with take("other-run:full", placement="local", lane="a/b", config_dir=self.config_dir):
            with patch.object(dispatch, "_mark_legal_with_free_seat", side_effect=lambda result, *_: result):
                plain = self._refused_peer(node, snap)
            marked = self._refused_peer(node, snap)
        cap_rows = [row for row in plain["excluded"] if row["reason"] == "lane_inflight_cap"]
        self.assertEqual([row["cand"] for row in cap_rows], ["a/b/gpt-5.4", "a/b"], plain)
        self.assertEqual(marked["excluded"], [
            dict(row, legal_with_free_seat=True) if row in cap_rows else row for row in plain["excluded"]])
        self.assertEqual({**marked, "excluded": None}, {**plain, "excluded": None})
        self._check_peer_stop(marked, expect_seat_wait=True)

    def test_proof_marks_exact_candidate_rows_with_slash_in_lane_id(self):
        lanes_cfg = {"lanes": [
            {"id": "a", "placement": "local", "status": "live"},
            {"id": "a/b", "placement": "local", "status": "live"},
        ]}
        self._limit(max_inflight_dispatches_by_lane={"a": 1, "a/b": 1})
        with take("other-run:a", placement="local", lane="a", config_dir=self.config_dir), \
                take("other-run:ab", placement="local", lane="a/b", config_dir=self.config_dir):
            def router(node, config, snap, now, *, inflight_by_lane, excluded_lanes, **kwargs):
                if inflight_by_lane:
                    return {
                        "placement": None, "reason": "no_legal_candidate",
                        "excluded": [
                            {"cand": "a", "reason": "lane_inflight_cap"},
                            {"cand": "a/m", "reason": "lane_inflight_cap"},
                            {"cand": "a/b/m", "reason": "lane_inflight_cap"},
                            {"cand": "a/n", "reason": "lane_inflight_cap"},
                            {"cand": "a/m", "reason": "below_min_tier"},
                        ],
                    }
                return {"placement": "local", "lane_id": "a", "model": "m"}

            result = dispatch.route_after_dispatch_failures(
                router, {"id": "fixture-node", "type": "implement"},
                {"lanes": lanes_cfg, "limits": json.loads((self.config_dir / "limits.json").read_text())},
                {}, "now", events=[], fence=1, attempt=1,
            )
        self.assertEqual(result["excluded"], [
            {"cand": "a", "reason": "lane_inflight_cap", "legal_with_free_seat": True},
            {"cand": "a/m", "reason": "lane_inflight_cap", "legal_with_free_seat": True},
            {"cand": "a/b/m", "reason": "lane_inflight_cap"},
            {"cand": "a/n", "reason": "lane_inflight_cap"},
            {"cand": "a/m", "reason": "below_min_tier"},
        ])

    def _finish_high_risk_writer(self):
        """Set up two reviewer families for a completed high-risk writer."""
        def add_family(doc):
            doc["ratings"].append(dict(doc["ratings"][1], id="rev-second", agent="agy", family="google",
                                       group="Gemini Models", model="gemini-2.5-pro", priority=1))
        self._edit("routing.json", add_family)
        self._edit("lanes.json", lambda doc: doc["lanes"].append(
            dict(doc["lanes"][1], id="review_google", agent="agy", account_lane="agy")))
        self.pair_snapshot = self.fresh_snapshot()
        self.pair_snapshot["accounts"].append(dict(
            self.pair_snapshot["accounts"][1], lane="agy", account="acct-g1", family="google", group="Gemini Models"))
        self._claim_handover("fixture-writer", kind="implement", owned_files=["src/app.py"],
                             source={"plan_sha256": self.PLAN_SHA, "approval": "approval-1"})
        binding = dict(node="fixture-writer", attempt=1, fence=1, sample_ref="ctx_fixture_writer", placement="local",
                       family="openai", model="gpt-5.4")
        self.ledger.append_many([
            dict(binding, type="submit", state="submitted", status="submitted"),
            dict(binding, type="receipt", state="completed", status="completed", exit_code=0, commit=self.base_sha),
        ])

    def _claim_handover(self, node, **fields):
        doc = {"item_ref": node, "repo": self.REPO, "acceptance": ["checks pass"], "data_level": "normal",
               "risk_tier": "high", "handed_at": "2026-12-09T10:00:00Z", "base_sha": self.base_sha, **fields}
        self.handover_file.write_text(json.dumps(doc), encoding="utf-8")
        for args in (("intake-handover", str(self.handover_file)), ("plan", node)):
            code, rows, err = self.invoke(*args)
            self.assertEqual(code, 0, (rows, err))
        with patch.dict(os.environ, WORKRO_NEXT_NODE=node):
            code, rows, err = self.invoke("next")
        self.assertEqual((code, rows[0].get("node")), (0, node), err)
        return node

    def _claim_reviewer(self, role):
        return self._claim_handover(f"fixture-{role}", kind="review", review_role=role, writer_node={
            "id": "fixture-writer", "type": "implement", "risk": "high", "actual_family": "openai",
            "mainline": "fixture-writer"})

    def test_two_reviewers_keep_distinct_families_when_one_family_is_full(self):
        lanes = (*self.REVIEW_LANES, "review_google")
        self._cap_lanes(*lanes)
        self._finish_high_risk_writer()
        first = self._claim_reviewer("blind_primary")
        self.assertEqual(self._routed(first, self.pair_snapshot)["family"], "anthropic")
        # Another run takes the seats of that family before dispatch, so the review is routed again.
        held = [self._other_run(lane, kind="light") for lane in self.REVIEW_LANES]
        self.assertEqual(self._routed(first, self.pair_snapshot)["lane_id"], "review_google")
        second = self._claim_reviewer("blind_secondary")
        # The other family stays excluded for the second reviewer. It waits although that lane is free.
        doc = self._refused(second, self.pair_snapshot)
        self.assertEqual((doc["reason"], self._rows(doc)["review_google"]), ("no_legal_candidate", "writer_family"))
        self.assertEqual([ev["node"] for ev in self._waits()], [second])
        held[1].close()
        decision = self._routed(second, self.pair_snapshot)
        self.assertEqual((decision["family"], decision["lane_id"]), ("anthropic", "review_b"))

    def _last_resort_review(self, role, *, illegal=None):
        self._finish_high_risk_writer()
        self._edit("routing.json", lambda doc: doc["ratings"][1].update(last_resort=True))
        lane = "local_audit"
        self._edit("lanes.json", lambda doc: doc["lanes"].remove(
            next(row for row in doc["lanes"] if row["id"] == "review_b")))
        account = next(row for row in self.pair_snapshot["accounts"] if row["lane"] == "claude")
        if illegal == "quota":
            account.update(state="exhausted", windows={"5h": 0, "7d": 0})

        def finish_blind(seat, family, model, sibling_account):
            node = self._claim_reviewer(seat)
            claim = next(ev for ev in reversed(self.ledger.read_events()) if ev["type"] == "claim" and ev["node"] == node)
            binding = dict(node=node, attempt=claim["attempt"], fence=claim["fence"], placement="local",
                           family=family, model=model, account=sibling_account, lane="fixture-blind-lane")
            submission = dict(binding, sample_ref=f"ctx_{seat}")
            self.ledger.append_many([
                dict(binding, type="route"),
                dict(submission, type="submit", status="submitted", state="submitted"),
                dict(submission, type="receipt", status="completed", state="completed", exit_code=0),
            ])

        finish_blind("blind_primary", "google", "gemini-2.5-pro",
                     account["account"] if illegal == "account" else "fixture-primary")
        if role == "security":
            family, model = ("anthropic", "claude-sonnet-4-6") if illegal == "family" else ("xai", "grok-4.7")
            finish_blind("blind_secondary", family, model, "fixture-secondary")
        return self._claim_reviewer(role), lane

    def _check_last_resort_wait(self, role):
        node, lane = self._last_resort_review(role)
        if role == "security":
            # The other blind family has no lane in this fixture.
            for account in self.pair_snapshot["accounts"]:
                if account["family"] == "google":
                    account.update(state="exhausted", windows={"5h": 0, "7d": 0})
        self._cap_lanes(lane)
        other = self._other_run(lane, kind="light")
        base = ["workro", "--state-dir", self.state]
        run_json = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "workro-run"))["run_json"]
        refusals = []

        def sh(cmd, env):
            with patch.object(cli.readings, "snapshot", return_value=self.pair_snapshot):
                code, rows, err = self._route_process(node)
            if code:
                refusals.append(rows[0])
                if len(refusals) == 2:
                    other.close()
            return subprocess.CompletedProcess(cmd, code, json.dumps(rows[0]), err)

        now, pauses = [0.0], []

        def sleep(seconds):
            pauses.append(seconds)
            now[0] += seconds

        with patch.dict(run_json.__globals__, sh=sh, time=SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)):
            result = run_json([*base, "route", node], {}, str(self.config_dir), f"route {node}", [*base, "status"],
                              capacity_wait=15)
        self.assertEqual(pauses, [5.0, 5.0])
        self.assertEqual([self._rows(doc).get(lane) for doc in refusals], ["lane_inflight_cap"] * 2)
        (line,) = self._waits()
        self.assertEqual((line["node"], line["status"], line["reason"]), (node, "waiting", "lane_inflight_cap"))
        self.assertEqual(result["decision"]["lane_id"], lane)
        self.assertIs(result["decision"]["last_resort"], True)
        runner, calls = self.make_runner()
        code, rows, err = self.invoke("dispatch", node, "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0].get("status")), (0, "submitted"), (rows, err))
        self.assertEqual(sum(argv[:3] == ["orca", "orchestration", "worker-start"] for argv, _ in calls), 1)

    def test_last_resort_blind_seat_waits_for_capacity(self):
        self._check_last_resort_wait("blind_secondary")

    def test_last_resort_security_seat_waits_for_capacity(self):
        self._check_last_resort_wait("security")

    def test_security_uses_a_blind_family_immediately_when_the_third_lane_is_full(self):
        node, lane = self._last_resort_review("security")
        self._cap_lanes(lane)
        with self._other_run(lane, kind="light"):
            decision = self._routed(node, self.pair_snapshot)
            self.assertEqual((decision["family"], decision["lane_id"]), ("google", "review_google"))
            self.assertNotIn("last_resort", decision)
        self.assertEqual(self._routed(node, self.pair_snapshot)["family"], "anthropic")

    def test_security_refuses_the_only_free_writer_family(self):
        node, lane = self._last_resort_review("security")
        self._edit("routing.json", lambda doc: doc["ratings"].append(
            dict(doc["ratings"][0], id="review-writer", task_type="review")))
        self._cap_lanes(lane, "review_google")
        with self._other_run(lane, kind="light"), self._other_run("review_google", kind="light"):
            doc = self._refused(node, self.pair_snapshot)
        self.assertEqual(doc["reason"], "no_legal_candidate")
        self.assertEqual({self._rows(doc)[name] for name in self.WRITER_LANES}, {"writer_family"})
        self.assertFalse(any(ev["type"] == "route" and ev["node"] == node for ev in self.ledger.read_events()))

    def _check_illegal_last_resort(self, role, illegal):
        node, lane = self._last_resort_review(role, illegal=illegal)
        self._cap_lanes(lane)
        with self._other_run(lane, kind="light"):
            doc = self._refused(node, self.pair_snapshot)
        self.assertEqual(doc, self._refused(node, self.pair_snapshot))
        self.assertEqual(doc["reason"], "no_legal_candidate")
        self.assertEqual(self._waits(), [])

    def test_full_last_resort_seat_still_refuses_exhausted_quota(self):
        self._check_illegal_last_resort("blind_secondary", "quota")

    def test_full_last_resort_seat_allows_the_other_blind_family(self):
        node, lane = self._last_resort_review("security", illegal="family")
        self._cap_lanes(lane)
        with self._other_run(lane, kind="light"):
            decision = self._routed(node, self.pair_snapshot)
        self.assertEqual((decision["family"], decision["lane_id"]), ("google", "review_google"))
        self.assertEqual(self._routed(node, self.pair_snapshot)["family"], "google")
        self.assertEqual(self._waits(), [])

    def test_full_last_resort_seat_still_refuses_sibling_account(self):
        self._check_illegal_last_resort("blind_secondary", "account")


class VMHostDispatchTest(VMAcceptFixtureMixin, unittest.TestCase):
    def test_vm_accept_refuses_host_heavy_cap_before_lease(self):
        self._claim_accept()
        self._update("limits.json", hosts=_host(total=3, heavy=1, placements=("local", "vm_pro")))
        before = self.ledger.read_events()
        with take("fixture-blocker", placement="local", lane="fixture-local", config_dir=self.config_dir):
            code, result = self._dispatch_accept()
            self.assertEqual((code, result.get("slot_reason")), (1, "host_heavy_full"))
            self.assertFalse(self.calls.exists())
            self.assertEqual(self.ledger.read_events(), before)
            self.assertEqual(snapshot(config_dir=self.config_dir).keys, {"fixture-blocker"})

    def test_vm_accept_holds_heavy_seat_while_provider_runs(self):
        self._claim_accept()
        self._update("limits.json", hosts=_host(total=1, heavy=1, placements=("vm_pro",)))
        run = dispatch.vm_adapter.run_vm_accept

        def run_with_seat(*args, **kwargs):
            used = occupancy(config_dir=self.config_dir)["hosts"][HOST]
            self.assertEqual((used["engine_total"], used["heavy"]), (1, 1))
            return run(*args, **kwargs)

        with patch.object(dispatch.vm_adapter, "run_vm_accept", side_effect=run_with_seat) as execute:
            code, result = self._dispatch_accept()
            self.assertEqual((code, result["dispatched"]), (0, True), result)
            execute.assert_called_once()
        self.assertEqual(snapshot(config_dir=self.config_dir).total, 0)

    def test_vm_accept_holds_the_seat_of_a_capped_placement_without_a_host(self):
        self._claim_accept()
        self._update("limits.json", max_inflight_dispatches_by_placement={"vm_pro": 1})
        run = dispatch.vm_adapter.run_vm_accept

        def run_with_seat(*args, **kwargs):
            self.assertIn("lane", slots.probe("second-run", {"lane": "vm_pro"}, kind="heavy"))
            return run(*args, **kwargs)

        with take("other-run", placement="vm_pro", lane="fixture-vm", config_dir=self.config_dir):
            code, result = self._dispatch_accept()
            self.assertEqual((code, result.get("slot_reason")), (1, "placement_cap_reached"))
        with patch.object(dispatch.vm_adapter, "run_vm_accept", side_effect=run_with_seat) as execute:
            code, result = self._dispatch_accept()
            self.assertEqual((code, result["dispatched"]), (0, True), result)
            execute.assert_called_once()
        self.assertEqual(slots.probe("second-run", {"lane": "vm_pro"}, kind="heavy"), {})


if __name__ == "__main__":
    unittest.main()
