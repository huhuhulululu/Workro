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
from unittest.mock import patch

from tests import config_test_dir
from tests.cli_harness import CliFlowMixin
from tests.test_dispatch import VMAcceptFixtureMixin
from workro import cli, dispatch, host_reservations, slot_hold, slots
from workro.ledger import Ledger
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
        cfg = Path(os.path.realpath(td)) / "cfg"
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


if __name__ == "__main__":
    unittest.main()
