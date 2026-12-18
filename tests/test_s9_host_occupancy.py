"""Per-host occupancy: host total and heavy caps across placements plus manual holds."""

from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from typing import Any, Dict, Iterator, Optional

from tests import config_test_dir
from workro import cli, slot_hold, slots
from workro.slots import SlotError, SlotRefused, load_caps, snapshot, take

HOST = "host-a"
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
        cfg = Path(td) / "cfg"
        cfg.mkdir(mode=0o700)
        (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        yield cfg


def _cli(*argv: str) -> tuple:
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli.main(list(argv))
    return rc, json.loads(out.getvalue().strip().splitlines()[-1])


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


if __name__ == "__main__":
    unittest.main()
