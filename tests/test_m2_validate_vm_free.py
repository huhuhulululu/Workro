"""Unit tests for vm_free / vm_pro validation on instabox-vm."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from workro.exec_local import (
    DispatchRecord,
    ExecLocalError,
    LaneConfig,
    _parse_lanes_config_doc,
    load_lanes_config,
    validate_dispatch,
)


_BASE_SHA = "a" * 40
_VM_ALLOWED_MODELS = {"vm": ("gpt-5.4",)}


def _make_vm_dispatch(**overrides):
    rec = {
        "node_id": "node-vm-1",
        "task_id": "task-vm-1",
        "attempt_id": 1,
        "lane": "instabox-vm",
        "agent": "vm",
        "model": "gpt-5.4",
        "effort": "high",
        "account_handle": "acct-vm",
        "target_repo_key": "synth/repo",
        "base_sha": _BASE_SHA,
        "owned_files": ["src/app.py"],
        "spec_text": "Verify VM lane dispatch validation.",
        "node_type": "implement",
        "family": "openai",
    }
    rec.update(overrides)
    return rec


def _make_vm_lane(
    *,
    lane_id: str = "instabox-vm",
    agent: str = "vm",
    placement: str = "vm_free",
    status: str = "live",
):
    entry = {
        "id": lane_id,
        "agent": agent,
        "placement": placement,
        "status": status,
    }
    if status == "live":
        entry["entry"] = "vm-lease"
        entry["submit_point"] = "vm_lease_acquire"
    return entry


class TestVmFreeValidation(unittest.TestCase):
    def test_validate_dispatch_accepts_vm_free(self) -> None:
        rec = validate_dispatch(
            _make_vm_dispatch(),
            allowed_models_by_agent=_VM_ALLOWED_MODELS,
            target_placement="vm_free",
        )
        self.assertIsInstance(rec, DispatchRecord)
        self.assertEqual(rec.lane, "instabox-vm")
        self.assertEqual(rec.agent, "vm")
        self.assertEqual(rec.model, "gpt-5.4")
        self.assertEqual(rec.family, "openai")
        self.assertEqual(
            validate_dispatch(
                rec,
                allowed_models_by_agent=_VM_ALLOWED_MODELS,
                target_placement="vm_free",
            ),
            rec,
        )

    def test_validate_dispatch_accepts_vm_pro(self) -> None:
        rec = validate_dispatch(
            _make_vm_dispatch(),
            allowed_models_by_agent=_VM_ALLOWED_MODELS,
            target_placement="vm_pro",
        )
        self.assertIsInstance(rec, DispatchRecord)
        self.assertEqual(rec.lane, "instabox-vm")
        self.assertEqual(rec.agent, "vm")
        self.assertEqual(rec.model, "gpt-5.4")
        self.assertEqual(rec.family, "openai")

    def test_validate_dispatch_rejects_invalid_placement_for_vm(self) -> None:
        with self.assertRaises(ExecLocalError) as default_cm:
            validate_dispatch(
                _make_vm_dispatch(),
                allowed_models_by_agent=_VM_ALLOWED_MODELS,
            )
        self.assertEqual(default_cm.exception.code, "invalid_agent")

        for placement in (
            "local",
            "vm_other",
            "vm_basic",
            "agy_cloud",
            "cursor_cloud",
            "remote-a",
            "",
            "vm_free ",
            "VM_FREE",
            None,
            ["vm_free"],
        ):
            with self.subTest(target_placement=placement):
                with self.assertRaises(ExecLocalError) as cm:
                    validate_dispatch(
                        _make_vm_dispatch(),
                        allowed_models_by_agent=_VM_ALLOWED_MODELS,
                        target_placement=placement,
                    )
                self.assertEqual(cm.exception.code, "invalid_agent")

    def test_validate_dispatch_rejects_non_vm_lane_for_vm_agent(self) -> None:
        for placement in ("vm_free", "vm_pro"):
            for lane in ("grok-vm", "codex-vm", "instabox-vm-free", "local_orca_worker", "other"):
                with self.subTest(target_placement=placement, lane=lane):
                    with self.assertRaises(ExecLocalError) as cm:
                        validate_dispatch(
                            _make_vm_dispatch(lane=lane),
                            allowed_models_by_agent=_VM_ALLOWED_MODELS,
                            target_placement=placement,
                        )
                    self.assertEqual(cm.exception.code, "invalid_agent")

    def test_validate_dispatch_rejects_invalid_agent_on_instabox_vm(self) -> None:
        for placement in ("vm_free", "vm_pro"):
            for agent in ("unknown", "vm_free", "vm_pro", "VM", "vm ", ""):
                with self.subTest(target_placement=placement, agent=agent):
                    with self.assertRaises(ExecLocalError) as cm:
                        validate_dispatch(
                            _make_vm_dispatch(agent=agent),
                            allowed_models_by_agent=_VM_ALLOWED_MODELS,
                            target_placement=placement,
                        )
                    self.assertEqual(cm.exception.code, "invalid_agent")

    def test_parse_lanes_config_accepts_vm_free(self) -> None:
        for status in ("live", "off"):
            with self.subTest(status=status):
                parsed = _parse_lanes_config_doc({"lanes": [_make_vm_lane(placement="vm_free", status=status)]})
                cfg = parsed["instabox-vm"]
                self.assertIsInstance(cfg, LaneConfig)
                self.assertEqual((cfg.lane_id, cfg.agent, cfg.placement, cfg.status), ("instabox-vm", "vm", "vm_free", status))

        real_tmp = os.path.realpath(tempfile.gettempdir())
        with tempfile.TemporaryDirectory(dir=real_tmp) as raw_td:
            cfg_dir = Path(os.path.realpath(raw_td))
            (cfg_dir / "lanes.json").write_text(
                json.dumps({"lanes": [_make_vm_lane(placement="vm_free", status="live")]}),
                encoding="utf-8",
            )
            loaded = load_lanes_config(config_dir=cfg_dir)
            self.assertIn("instabox-vm", loaded)
            self.assertEqual((loaded["instabox-vm"].agent, loaded["instabox-vm"].placement), ("vm", "vm_free"))

    def test_parse_lanes_config_accepts_vm_pro(self) -> None:
        for status in ("live", "off"):
            with self.subTest(status=status):
                parsed = _parse_lanes_config_doc({"lanes": [_make_vm_lane(placement="vm_pro", status=status)]})
                cfg = parsed["instabox-vm"]
                self.assertIsInstance(cfg, LaneConfig)
                self.assertEqual((cfg.lane_id, cfg.agent, cfg.placement, cfg.status), ("instabox-vm", "vm", "vm_pro", status))

    def test_parse_lanes_config_rejects_invalid_placement_for_vm(self) -> None:
        for placement in (
            "local",
            "vm_other",
            "vm_basic",
            "agy_cloud",
            "cursor_cloud",
            "remote-a",
            "VM_FREE",
            "vm_free ",
        ):
            with self.subTest(placement=placement):
                with self.assertRaises(ExecLocalError) as cm:
                    _parse_lanes_config_doc({"lanes": [_make_vm_lane(placement=placement, status="off")]})
                self.assertEqual(cm.exception.code, "invalid_lanes_config")

    def test_parse_lanes_config_rejects_non_vm_lane_for_vm_agent(self) -> None:
        for placement in ("vm_free", "vm_pro"):
            for lane_id in ("other", "grok-vm", "codex-vm", "instabox-vm-free", "local_orca_worker"):
                with self.subTest(placement=placement, lane_id=lane_id):
                    with self.assertRaises(ExecLocalError) as cm:
                        _parse_lanes_config_doc({"lanes": [_make_vm_lane(lane_id=lane_id, placement=placement, status="off")]})
                    self.assertEqual(cm.exception.code, "invalid_lanes_config")

    def test_parse_lanes_config_rejects_invalid_agent_on_instabox_vm(self) -> None:
        for placement in ("vm_free", "vm_pro"):
            for agent in ("unknown", "vm_free", "vm_pro", "VM", "vm ", ""):
                with self.subTest(placement=placement, agent=agent):
                    with self.assertRaises(ExecLocalError) as cm:
                        _parse_lanes_config_doc({"lanes": [_make_vm_lane(agent=agent, placement=placement, status="off")]})
                    self.assertEqual(cm.exception.code, "invalid_lanes_config")


if __name__ == "__main__":
    unittest.main()
