"""Tests for vm_free vm_accept dispatch and VMPlaneBreaker wiring in run_vm_accept."""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.test_dispatch import VMAcceptFixtureMixin
from workro import dispatch as workro_dispatch, engine_pin
from workro.ledger import Ledger
from workro.vm_adapter import (
    VM_PLANE,
    LeaseResult,
    RunResult,
    VMPlaneBreaker,
    _with_raw_rc,
    run_vm_accept,
)

_LOCK_WAIT_S = 5.0


class _StubLeaseAdapter:
    acquire_timeout = 30.0

    def __init__(self, acquire_fn, run_fn=None, release_fn=None):
        self._acquire_fn = acquire_fn
        self._run_fn = run_fn or (lambda *_args, **_kwargs: RunResult("exited", exit_code=0, stdout="{}"))
        self._release_fn = release_fn or (lambda lease, *_args, **_kwargs: LeaseResult("released", handle=lease.handle))
        self.calls: list[str] = []

    def acquire(self, *args, **kwargs):
        self.calls.append("acquire")
        return self._acquire_fn(*args, **kwargs)

    def run(self, *args, **kwargs):
        self.calls.append("run")
        return self._run_fn(*args, **kwargs)

    def release(self, *args, **kwargs):
        self.calls.append("release")
        return self._release_fn(*args, **kwargs)


class _VMFreeMixin(VMAcceptFixtureMixin):
    """VMAcceptFixtureMixin configured for a vm_free instabox-vm lane with rc=5 stub hook."""

    def setUp(self) -> None:
        super().setUp()
        # Inject an acquire-rc5 trigger right after the acquire args dump so tests stay fast and offline.
        script = self.entry.read_text(encoding="utf-8")
        needle = "    (root / 'acquire-args').write_text(json.dumps(sys.argv[2:]))\n"
        inject = (
            needle
            + "    if (root / 'acquire-rc5').exists():\n"
            + "        print(json.dumps(dict(status='unknown', reason='synthetic_provider_env_fail')))\n"
            + "        sys.exit(5)\n"
        )
        assert needle in script
        self.entry.write_text(script.replace(needle, inject, 1), encoding="utf-8")
        self.entry.chmod(0o700)

        self.vm_lanes = [dict(self.vm_lanes[0], placement="vm_free")]
        self._update("lanes.json", lanes=self.vm_lanes, stages=[dict(name="build", placement_constraint="any")])

    def _claim_vm_accept(
        self,
        node_id: str = "verify-1",
        *,
        placement: str = "vm_free",
        data_level: str = "normal",
        sha: str = "a" * 40,
    ) -> tuple[dict, Path]:
        handover_path = self.root / f"{node_id}-handover.json"
        handover_path.write_text(
            json.dumps(
                dict(
                    item_ref=node_id,
                    repo=self.REPO,
                    kind="vm_accept",
                    base_sha=sha,
                    acceptance=["echo ok", "true"],
                    data_level=data_level,
                    risk_tier="small",
                    handed_at="2026-01-01T00:00:00Z",
                )
            ),
            encoding="utf-8",
        )
        for args in (("intake-handover", str(handover_path)), ("plan", node_id)):
            code, rows, err = self.invoke(*args)
            self.assertEqual(code, 0, (rows, err))
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node_id}):
            code, rows, err = self.invoke("next")
        self.assertEqual(code, 0, (rows, err))
        claim = rows[0]
        self.assertEqual(claim["node"], node_id)
        self.ledger.append(
            dict(
                type="route",
                node=node_id,
                attempt=claim["attempt"],
                fence=claim["fence"],
                lane="instabox-vm",
                placement=placement,
                agent="vm",
            )
        )
        return claim, handover_path

    def _dispatch_vm_accept(
        self,
        node_id: str = "verify-1",
        handover_path: Path | None = None,
        *args: str,
        now: float | None = None,
    ) -> tuple[int, dict]:
        spec = handover_path if handover_path is not None else self.handover_file
        orig_resolve_now = workro_dispatch.exec_local._resolve_now

        def fake_now(value=None):
            if value is not None:
                return orig_resolve_now(value)
            return float(now) if now is not None else orig_resolve_now(None)

        with patch.object(workro_dispatch, "_load_allowed_models_by_agent", side_effect=AssertionError("model lookup")), \
                patch.object(workro_dispatch.vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")), \
                patch.object(workro_dispatch.exec_local, "_resolve_now", side_effect=fake_now):
            code, rows, err = self.invoke("dispatch", node_id, "--spec-file", str(spec), *args)
        self.assertTrue(rows, err)
        return code, rows[0]

    def _concurrent_append(self, build_event):
        done = threading.Event()
        errors: list[Exception] = []

        def worker():
            try:
                other = Ledger(self.state)
                with other.exclusive_lock():
                    other.append(build_event(other.read_events()))
                done.set()
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        finished = done.wait(_LOCK_WAIT_S)
        return thread, finished, errors


class VMFreeDispatchTests(_VMFreeMixin, unittest.TestCase):
    def test_vm_free_end_to_end_through_dispatch(self) -> None:
        claim, hpath = self._claim_vm_accept("verify-free-1", placement="vm_free")
        code, doc = self._dispatch_vm_accept("verify-free-1", hpath, "--placement", "vm_free", now=1_700_000_100.0)
        self.assertEqual(code, 0, doc)
        self.assertEqual((doc["dispatched"], doc["submitted"], doc["status"], doc["reason"]), (True, True, "completed", "ok"))
        self.assertEqual(doc["route"]["placement"], "vm_free")
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire", "run", "release"])

        events = self.ledger.read_events()
        node_events = [
            ev for ev in events
            if ev.get("node") == "verify-free-1"
            and (
                ev.get("type") in ("submit", "receipt")
                or (ev.get("type") == "claim" and ev.get("state") == "write_ahead")
            )
        ]
        self.assertEqual([ev["type"] for ev in node_events], ["claim", "submit", "receipt"])
        for ev in node_events:
            self.assertEqual(ev["placement"], "vm_free", ev)
            self.assertEqual((ev["attempt"], ev["fence"]), (claim["attempt"], claim["fence"]))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="vm_free"), 0)

    def test_vm_free_inflight_cap_pre_acquire_and_on_submit(self) -> None:
        # Pre-acquire: vm_free placement cap of 1 blocks when a vm_free submit is open,
        # while vm_pro cap of 2 does not interfere.
        claim1, hpath1 = self._claim_vm_accept("verify-cap-1", placement="vm_free")
        self._update(
            "limits.json",
            max_inflight_dispatches=4,
            max_inflight_dispatches_by_placement={"vm_free": 1, "vm_pro": 2},
        )
        other_free = dict(
            type="submit",
            state="submitted",
            status="submitted",
            node="other-vm-free",
            node_type="vm_accept",
            placement="vm_free",
            lane="other-vm-lane",
            agent="vm",
            attempt=1,
            fence=1,
            sample_ref="vm-other-free",
            timestamp=1_700_000_200.0,
        )
        self.ledger.append(other_free)
        code, doc = self._dispatch_vm_accept("verify-cap-1", hpath1, now=1_700_000_201.0)
        self.assertEqual((code, doc["dispatched"], doc["reason"]), (1, False, "workro_inflight_cap"), doc)
        self.assertFalse(self.calls.exists())

        # Free the vm_free slot, open a vm_pro slot instead: vm_free must not be blocked by vm_pro.
        self.ledger.append(
            dict(other_free, type="receipt", state="completed", status="completed", reason="ok", exit_code=0, timestamp=1_700_000_202.0)
        )
        self.ledger.append(
            dict(other_free, node="other-vm-pro", placement="vm_pro", sample_ref="vm-other-pro", timestamp=1_700_000_203.0)
        )

        # on_submit re-check: concurrent vm_free submit appended while ledger lock is released during acquire.
        concurrent_free = dict(
            other_free,
            node="concurrent-vm-free",
            placement="vm_free",
            lane="other-vm-lane",
            fence=claim1["fence"] + 10,
            sample_ref="vm-concurrent-free",
            timestamp=1_700_000_204.0,
        )
        original_acquire = workro_dispatch.vm_adapter.VMLeaseAdapter.acquire
        observed: dict = {}

        def acquire_hook(adapter, *args, **kwargs):
            thread, finished, errors = self._concurrent_append(lambda _evs: dict(concurrent_free))
            observed.update(thread=thread, finished=finished, errors=errors)
            return original_acquire(adapter, *args, **kwargs)

        with patch.object(workro_dispatch.vm_adapter.VMLeaseAdapter, "acquire", acquire_hook):
            code2, doc2 = self._dispatch_vm_accept("verify-cap-1", hpath1, now=1_700_000_205.0)
        if observed.get("thread") is not None:
            observed["thread"].join(_LOCK_WAIT_S * 2)
        self.assertTrue(observed.get("finished"))
        self.assertEqual(observed.get("errors"), [])
        self.assertEqual((code2, doc2["dispatched"], doc2["reason"]), (1, False, "workro_inflight_cap"), doc2)
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire", "release"])
        events = self.ledger.read_events()
        self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == "verify-cap-1" for ev in events))
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "verify-cap-1"))

    def test_vm_free_uncertain_slot_retention_acquire_and_release(self) -> None:
        # 1. Acquire rc=5 (uncertain lease) -> vm_acquire_unconfirmed + unknown_submitted retains vm_free slot.
        _, hpath1 = self._claim_vm_accept("verify-unc-acq", placement="vm_free")
        (self.root / "acquire-rc5").touch()
        code1, doc1 = self._dispatch_vm_accept("verify-unc-acq", hpath1, now=1_700_000_300.0)
        self.assertEqual((code1, doc1["status"], doc1["reason"]), (1, "unknown_submitted", "vm_acquire_unconfirmed"), doc1)
        events1 = self.ledger.read_events()
        unk1 = [ev for ev in events1 if ev.get("type") == "unknown_submitted" and ev.get("node") == "verify-unc-acq"]
        self.assertEqual(len(unk1), 1)
        self.assertEqual(unk1[0]["placement"], "vm_free")
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events1, placement="vm_free"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events1, placement="vm_pro"), 0)

        # 2. Failed release on a fresh node (after cooldown expires) -> vm_release_unconfirmed + unknown_submitted retains slot.
        (self.root / "acquire-rc5").unlink()
        (self.root / "release-failure").touch()
        _, hpath2 = self._claim_vm_accept("verify-unc-rel", placement="vm_free")
        code2, doc2 = self._dispatch_vm_accept("verify-unc-rel", hpath2, now=1_700_001_000.0)
        self.assertEqual((code2, doc2["status"], doc2["reason"]), (1, "unknown_submitted", "vm_release_unconfirmed"), doc2)
        events2 = self.ledger.read_events()
        unk2 = [ev for ev in events2 if ev.get("type") == "unknown_submitted" and ev.get("node") == "verify-unc-rel"]
        self.assertEqual(len(unk2), 1)
        self.assertEqual(unk2[0]["placement"], "vm_free")
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events2, placement="vm_free"), 2)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events2, placement="vm_pro"), 0)

    def test_drive_vm_accept_default_vm_pro_and_explicit_vm_free(self) -> None:
        args_ns = SimpleNamespace(repo=self.REPO, risk="small", config_dir=str(self.config_dir), timeout=60)

        for idx, (spec_extra, expected_placement) in enumerate(
            (
                ({}, "vm_pro"),
                ({"placement_constraint": None}, "vm_pro"),
                ({"placement_constraint": "vm_free"}, "vm_free"),
            ),
            start=1,
        ):
            with self.subTest(spec_extra=spec_extra, expected=expected_placement):
                recorded: list[list[str]] = []

                def fake_run_json(cmd, _env, _cfg_dir, _label, _status, **_kw):
                    recorded.append(list(cmd))
                    if "next" in cmd:
                        return {"node": f"b{idx}-1-vm-accept"}
                    return {"ok": True}

                spec = {
                    "id": f"v-{idx}",
                    "type": "vm_accept",
                    "sha": "a" * 40,
                    "verify": ["echo ok"],
                    **spec_extra,
                }
                ok = workro_dispatch.drive_vm_accept((1, f"spec-{idx}.json", spec), ({}, {}), f"b{idx}", args_ns, self.ledger, fake_run_json)
                self.assertTrue(ok)
                route_cmds = [cmd for cmd in recorded if "route" in cmd]
                dispatch_cmds = [cmd for cmd in recorded if "dispatch" in cmd]
                self.assertEqual(len(route_cmds), 1)
                self.assertEqual(len(dispatch_cmds), 1)
                for cmd in (route_cmds[0], dispatch_cmds[0]):
                    pos = cmd.index("--placement")
                    self.assertEqual(cmd[pos + 1], expected_placement, cmd)

    def test_drive_vm_accept_run_lock_exclusion_and_same_process_reentry(self) -> None:
        args_ns = SimpleNamespace(repo=self.REPO, risk="small", config_dir=str(self.config_dir), timeout=60)
        spec = {
            "id": "v-lock",
            "type": "vm_accept",
            "sha": "a" * 40,
            "verify": ["echo ok"],
        }
        run_dir = Path(self.state, "runs", "vmlock-1")
        holder_script = (
            "import fcntl, os, pathlib, sys\n"
            "d = pathlib.Path(sys.argv[1])\n"
            "d.mkdir(mode=0o700, parents=True, exist_ok=True)\n"
            "fd = os.open(d / 'run.lock', os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('ready', flush=True)\n"
            "sys.stdin.readline()\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", holder_script, str(run_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def cleanup() -> None:
            if holder.poll() is None:
                holder.kill()
            holder.communicate(timeout=10)

        self.addCleanup(cleanup)
        self.assertEqual(holder.stdout.readline().strip(), "ready")

        ledger_path = Path(self.state, "ledger.jsonl")

        def ledger_snapshot():
            return (ledger_path.exists(), ledger_path.read_bytes() if ledger_path.exists() else None)

        before_ledger = ledger_snapshot()
        recorded: list[list[str]] = []

        def fake_run_json(cmd, _env, _cfg_dir, _label, _status, **_kw):
            recorded.append(list(cmd))
            if "next" in cmd:
                return {"node": "vmlock-1-vm-accept"}
            return {"ok": True}

        with patch.object(engine_pin, "check_start", side_effect=AssertionError("check_start must not be called")), \
                patch.object(self.ledger, "read_events", side_effect=AssertionError("read_events must not be called while busy")):
            with self.assertRaises(engine_pin.EngineStartRefused) as caught:
                workro_dispatch.drive_vm_accept(
                    (1, "spec-lock.json", spec), ({}, {}), "vmlock", args_ns, self.ledger, fake_run_json
                )
        self.assertEqual(caught.exception.reason, "run_busy")
        self.assertEqual(ledger_snapshot(), before_ledger)
        self.assertEqual(recorded, [])
        self.assertFalse((run_dir / "vmlock-1-vm-accept-handover.json").exists())

        _, stderr = holder.communicate(input="\n", timeout=10)
        self.assertEqual(holder.returncode, 0, stderr)

        with patch.object(engine_pin, "check_start", side_effect=AssertionError("check_start must not be called")):
            ok1 = workro_dispatch.drive_vm_accept(
                (1, "spec-lock.json", spec), ({}, {}), "vmlock", args_ns, self.ledger, fake_run_json
            )
            self.assertTrue(ok1)
            first_count = len(recorded)
            self.assertGreater(first_count, 0)

            ok2 = workro_dispatch.drive_vm_accept(
                (1, "spec-lock.json", spec), ({}, {}), "vmlock", args_ns, self.ledger, fake_run_json
            )
            self.assertTrue(ok2)
            self.assertGreater(len(recorded), first_count)
        self.assertFalse((run_dir / "engine.json").exists())


class VMPlaneBreakerDispatchTests(_VMFreeMixin, unittest.TestCase):
    def test_rc5_trips_vm_plane_only_and_non_vm_routing_and_dispatch_unaffected(self) -> None:
        t0 = 1_700_010_000.0
        _, hpath1 = self._claim_vm_accept("verify-rc5-1", placement="vm_free")
        (self.root / "acquire-rc5").touch()
        code1, doc1 = self._dispatch_vm_accept("verify-rc5-1", hpath1, now=t0)
        self.assertEqual((code1, doc1["status"], doc1["reason"]), (1, "unknown_submitted", "vm_acquire_unconfirmed"), doc1)
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire"])

        breaker = VMPlaneBreaker(state_base=self.state)
        vm_st = breaker.check(VM_PLANE, now=int(t0 + 5))
        self.assertTrue(vm_st.open)
        self.assertFalse(vm_st.allow_routing)
        self.assertFalse(vm_st.global_abort)
        self.assertEqual(vm_st.reason, "vm_plane_breaker_open")

        for non_vm in ("cloud", "remote", "local"):
            st = breaker.check(non_vm, now=int(t0 + 5))
            self.assertFalse(st.open, non_vm)
            self.assertTrue(st.allow_routing, non_vm)
            self.assertTrue(breaker.can_route_plane(non_vm, now=int(t0 + 5)), non_vm)

        sample_lanes = [
            {"id": "instabox-vm-free", "placement": "vm_free"},
            {"id": "instabox-vm-pro", "placement": "vm_pro"},
            {"id": "codex-local", "placement": "local"},
            {"id": "agy-cloud", "placement": "agy_cloud"},
            {"id": "agy-remote", "placement": "remote-a"},
        ]
        routable, skipped = breaker.filter_routable_lanes(sample_lanes, now=int(t0 + 5))
        self.assertEqual([row["id"] for row in routable], ["codex-local", "agy-cloud", "agy-remote"])
        self.assertEqual([row["lane_id"] for row in skipped], ["instabox-vm-free", "instabox-vm-pro"])

        # Subsequent VM dispatch is refused before acquire while breaker is open.
        (self.root / "acquire-rc5").unlink()
        _, hpath2 = self._claim_vm_accept("verify-rc5-2", placement="vm_free")
        code2, doc2 = self._dispatch_vm_accept("verify-rc5-2", hpath2, now=t0 + 10)
        self.assertEqual((code2, doc2["dispatched"], doc2["reason"]), (1, False, "vm_plane_breaker_open"), doc2)
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire"])

        # Non-VM local lane routing and dispatch still succeed while the VM plane breaker is open.
        local_lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        local_lanes["lanes"].append(
            dict(
                id="local_orca_worker",
                agent="codex",
                placement="local",
                priority=1,
                status="live",
                key="direct",
                account_lane="codex",
                entry="orca orchestration worker-start",
                submit_point="orca_worker_start_invoked",
                reject_codes=[17, "REJECTED_PREFLIGHT"],
                probe="fixture probe",
            )
        )
        (self.config_dir / "lanes.json").write_text(json.dumps(local_lanes), encoding="utf-8")
        self.intake_plan_claim(item_ref="impl-local-ok", owned_files=["src/app.py"])
        rcode, rrows, rerr = self.route_node("impl-local-ok")
        self.assertEqual(rcode, 0, (rrows, rerr))
        self.assertEqual(rrows[0]["decision"]["placement"], "local")
        runner, _ = self.make_runner(dispatch_id="ctx_local_ok_01")
        dcode, drows, derr = self.invoke("dispatch", "impl-local-ok", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, (drows, derr))
        self.assertTrue(drows[0]["dispatched"])

    def test_open_breaker_refuses_before_acquire_in_dispatch(self) -> None:
        t0 = 1_700_020_000.0
        VMPlaneBreaker(state_base=self.state).record_provider_rc(5, now=int(t0))
        _, hpath = self._claim_vm_accept("verify-open-1", placement="vm_free")
        before = len(self.ledger.read_events())
        code, doc = self._dispatch_vm_accept("verify-open-1", hpath, now=t0 + 15)
        self.assertEqual((code, doc["dispatched"], doc["dispatch_outcome"], doc["reason"]), (1, False, "refused", "vm_plane_breaker_open"), doc)
        self.assertFalse(self.calls.exists())
        events = self.ledger.read_events()
        # Refused before any claim: no write_ahead, receipt or submit is written for the node.
        self.assertEqual(events[before:], [])
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "verify-open-1"))

    def _activate_lane(self, at: float) -> None:
        (Path(self.state) / "lane-activation.json").write_text(json.dumps({"enabled": {"instabox-vm": at}}), encoding="utf-8")

    def _lane_cap(self, at: float):
        from workro import plane_status

        lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))["lanes"]
        enabled = json.loads((Path(self.state) / "lane-activation.json").read_text(encoding="utf-8"))["enabled"]
        return plane_status.lane_limits(self.ledger.read_events(), lanes, at, enabled=enabled).get("instabox-vm")

    def _close_breaker(self) -> None:
        breaker = VMPlaneBreaker(state_base=self.state)
        breaker.state_file.write_text("0\n\n", encoding="utf-8")
        self.assertTrue(breaker.check(VM_PLANE, dry_run=True).allow_routing)

    def test_open_breaker_refusal_leaves_lane_trial_cooldown_unchanged(self) -> None:
        t0 = 1_700_025_000.0
        self._activate_lane(t0 - 60)
        VMPlaneBreaker(state_base=self.state).record_provider_rc(5, now=int(t0))
        _, hpath1 = self._claim_vm_accept("verify-trial-1", placement="vm_free")
        code1, doc1 = self._dispatch_vm_accept("verify-trial-1", hpath1, now=t0 + 15)
        self.assertEqual((code1, doc1["reason"]), (1, "vm_plane_breaker_open"), doc1)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self._lane_cap(t0 + 20), 1)

        self._close_breaker()
        _, hpath2 = self._claim_vm_accept("verify-trial-2", placement="vm_free")
        code2, doc2 = self._dispatch_vm_accept("verify-trial-2", hpath2, now=t0 + 30)
        self.assertEqual((code2, doc2["dispatched"], doc2["status"]), (0, True, "completed"), doc2)
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire", "run", "release"])

    def test_breaker_opening_after_claim_resolves_claim_without_lane_cooldown(self) -> None:
        # The breaker trips between the pre-claim check and run_vm_accept's own check.
        t0 = 1_700_026_000.0
        self._activate_lane(t0 - 60)
        VMPlaneBreaker(state_base=self.state).record_provider_rc(5, now=int(t0))
        original_check = VMPlaneBreaker.check

        def racy_check(breaker, plane=VM_PLANE, *, now=None, dry_run=False):
            if dry_run:
                return original_check(breaker, plane, now=int(t0) + 10_000, dry_run=True)
            return original_check(breaker, plane, now=now, dry_run=dry_run)

        _, hpath1 = self._claim_vm_accept("verify-race-1", placement="vm_free")
        with patch.object(VMPlaneBreaker, "check", racy_check):
            code1, doc1 = self._dispatch_vm_accept("verify-race-1", hpath1, now=t0 + 15)
        self.assertEqual((code1, doc1["status"], doc1["reason"]), (1, "before_submit_point", "vm_plane_breaker_open"), doc1)
        self.assertFalse(self.calls.exists())
        events = self.ledger.read_events()
        receipts = [ev for ev in events if ev.get("node") == "verify-race-1" and ev.get("type") == "receipt"]
        self.assertEqual([(ev["status"], ev["placement"]) for ev in receipts], [("submit_not_started", "vm_free")])
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "verify-race-1"))
        self.assertEqual(self._lane_cap(t0 + 20), 1)

        self._close_breaker()
        _, hpath2 = self._claim_vm_accept("verify-race-2", placement="vm_free")
        code2, doc2 = self._dispatch_vm_accept("verify-race-2", hpath2, now=t0 + 30)
        self.assertEqual((code2, doc2["dispatched"], doc2["status"]), (0, True, "completed"), doc2)

    def test_clean_dispatch_resets_breaker_window(self) -> None:
        t0 = 1_700_030_000.0
        seeded = VMPlaneBreaker(state_base=self.state, threshold=2, cooldown_s=300)
        st1 = seeded.record_provider_rc(5, now=int(t0))
        self.assertFalse(st1.open)
        self.assertEqual(seeded.state_file.read_text(encoding="utf-8").splitlines(), ["0", str(int(t0))])

        _, hpath = self._claim_vm_accept("verify-reset-1", placement="vm_free")
        code, doc = self._dispatch_vm_accept("verify-reset-1", hpath, now=t0 + 10)
        self.assertEqual((code, doc["dispatched"], doc["status"]), (0, True, "completed"), doc)
        self.assertEqual(seeded.state_file.read_text(encoding="utf-8"), "0\n\n")

        # Because clean dispatch reset the failure window via rc=0, one more rc=5 does not trip threshold=2.
        st2 = seeded.record_provider_rc(5, now=int(t0 + 20))
        self.assertFalse(st2.open)
        self.assertTrue(st2.allow_routing)


class RunVMAcceptBreakerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_base = os.path.realpath(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_open_breaker_refuses_before_acquire(self) -> None:
        breaker = VMPlaneBreaker(state_base=self.state_base, threshold=1, cooldown_s=300)
        breaker.record_provider_rc(5, now=1000)

        def fail_acquire(*_args, **_kwargs):
            raise AssertionError("acquire must not be called when breaker is open")

        def fail_submit():
            raise AssertionError("on_submit must not be called when breaker is open")

        adapter = _StubLeaseAdapter(fail_acquire)
        run, reason, released, detail = run_vm_accept(
            adapter,
            "task-open",
            "task.tar",
            60.0,
            fail_submit,
            breaker=breaker,
            now_fn=lambda: 1050.0,
        )
        self.assertEqual((run, reason, released, detail), (None, "vm_plane_breaker_open", False, {}))
        self.assertEqual(adapter.calls, [])

    def test_rc5_trips_vm_plane_only_and_non_env_failures_do_not_trip(self) -> None:
        breaker = VMPlaneBreaker(state_base=self.state_base, threshold=1, cooldown_s=300)

        # rc=2 denied does not trip the VM breaker.
        denied_adapter = _StubLeaseAdapter(lambda *_a, **_kw: _with_raw_rc(LeaseResult("denied", reason="bad_arg"), 2))
        run_d, reason_d, rel_d, detail_d = run_vm_accept(
            denied_adapter, "task-rc2", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 2000.0
        )
        self.assertEqual((run_d, reason_d, rel_d, detail_d), (None, "denied", False, {"reason": "bad_arg"}))
        self.assertTrue(breaker.can_route_plane(VM_PLANE, now=2001))

        # Lease with _raw_rc=None does not trip the breaker and stays vm_acquire_unconfirmed.
        none_rc_adapter = _StubLeaseAdapter(lambda *_a, **_kw: LeaseResult("unknown", reason="no_rc"))
        _, reason_n, _, _ = run_vm_accept(
            none_rc_adapter, "task-none-rc", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 2002.0
        )
        self.assertEqual(reason_n, "vm_acquire_unconfirmed")
        self.assertTrue(breaker.can_route_plane(VM_PLANE, now=2003))

        # rc=5 trips VM plane only and keeps vm_acquire_unconfirmed.
        rc5_adapter = _StubLeaseAdapter(lambda *_a, **_kw: _with_raw_rc(LeaseResult("unknown", reason="env_broken"), 5))
        run5, reason5, rel5, detail5 = run_vm_accept(
            rc5_adapter, "task-rc5", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 2010.0
        )
        self.assertEqual((run5, reason5, rel5, detail5), (None, "vm_acquire_unconfirmed", False, {"reason": "env_broken"}))
        self.assertFalse(breaker.can_route_plane(VM_PLANE, now=2011))
        for plane in ("cloud", "remote", "local"):
            self.assertTrue(breaker.can_route_plane(plane, now=2011), plane)

    def test_rc0_resets_breaker_only_on_clean_lease_and_release(self) -> None:
        breaker = VMPlaneBreaker(state_base=self.state_base, threshold=2, cooldown_s=300)
        rc5_adapter = _StubLeaseAdapter(lambda *_a, **_kw: _with_raw_rc(LeaseResult("unknown", reason="env_fail"), 5))
        ok_adapter = _StubLeaseAdapter(lambda *_a, **_kw: _with_raw_rc(LeaseResult("leased", handle="h-ok"), 0))
        bad_rel_adapter = _StubLeaseAdapter(
            lambda *_a, **_kw: _with_raw_rc(LeaseResult("leased", handle="h-bad-rel"), 0),
            release_fn=lambda lease, *_a, **_kw: _with_raw_rc(LeaseResult("denied", handle=lease.handle, reason="rel_denied"), 2),
        )

        # 1st rc=5: recorded, below threshold=2.
        run_vm_accept(rc5_adapter, "t-1", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 3000.0)
        self.assertTrue(breaker.can_route_plane(VM_PLANE, now=3001))

        # Clean lease + run + release calls record_provider_rc(0) and clears the failure window.
        _, _, released_ok, _ = run_vm_accept(
            ok_adapter, "t-2", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 3010.0
        )
        self.assertTrue(released_ok)
        self.assertEqual(breaker.state_file.read_text(encoding="utf-8"), "0\n\n")

        # Next rc=5 is again failure #1 (not #2), so breaker remains closed.
        run_vm_accept(rc5_adapter, "t-3", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 3020.0)
        self.assertTrue(breaker.can_route_plane(VM_PLANE, now=3021))

        # Failed release returns vm_release_unconfirmed and must NOT reset the breaker.
        _, reason_bad_rel, released_bad, _ = run_vm_accept(
            bad_rel_adapter, "t-4", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 3030.0
        )
        self.assertEqual((reason_bad_rel, released_bad), ("vm_release_unconfirmed", False))

        # Subsequent rc=5 is now failure #2 in the window and trips the breaker.
        run_vm_accept(rc5_adapter, "t-5", "task.tar", 60.0, lambda: None, breaker=breaker, now_fn=lambda: 3040.0)
        self.assertFalse(breaker.can_route_plane(VM_PLANE, now=3041))

    def test_existing_callers_without_breaker_args_behave_as_before(self) -> None:
        sig = inspect.signature(run_vm_accept)
        self.assertIn("breaker", sig.parameters)
        self.assertIsNone(sig.parameters["breaker"].default)
        self.assertIn("now_fn", sig.parameters)
        self.assertIs(sig.parameters["now_fn"].default, time.time)

        # Clean positional call without breaker or now_fn.
        ok_adapter = _StubLeaseAdapter(lambda *_a, **_kw: _with_raw_rc(LeaseResult("leased", handle="h-legacy"), 0))
        run, reason, released, detail = run_vm_accept(ok_adapter, "t-leg-ok", "task.tar", 60.0, lambda: None)
        self.assertEqual((run.status, run.exit_code, released, detail), ("exited", 0, True, {}))
        self.assertEqual(ok_adapter.calls, ["acquire", "run", "release"])

        # image-only keyword call with rc=5 unknown lease still yields vm_acquire_unconfirmed.
        seen_args: list[list[str]] = []

        def capture_acquire(args, **_kw):
            seen_args.append(list(args))
            return _with_raw_rc(LeaseResult("unknown", reason="legacy_env"), 5)

        rc5_adapter = _StubLeaseAdapter(capture_acquire)
        run2, reason2, released2, detail2 = run_vm_accept(
            rc5_adapter, "t-leg-rc5", "task.tar", 60.0, lambda: None, image="snap_legacy"
        )
        self.assertEqual((run2, reason2, released2, detail2), (None, "vm_acquire_unconfirmed", False, {"reason": "legacy_env"}))
        self.assertEqual(seen_args[0][-2:], ["--image", "snap_legacy"])

        # Failed release without breaker still yields vm_release_unconfirmed.
        bad_rel = _StubLeaseAdapter(
            lambda *_a, **_kw: LeaseResult("leased", handle="h-leg-rel"),
            release_fn=lambda lease, *_a, **_kw: LeaseResult("unknown", handle=lease.handle, reason="rel_unknown"),
        )
        _, reason3, released3, _ = run_vm_accept(bad_rel, "t-leg-rel", "task.tar", 60.0, lambda: None)
        self.assertEqual((reason3, released3), ("vm_release_unconfirmed", False))


if __name__ == "__main__":
    unittest.main()
