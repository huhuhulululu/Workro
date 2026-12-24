"""Unit tests for routing vm_accept onto vm_free and vm_pro VM lanes.

Synthetic fixtures only; no network calls, no real VMs, no credentials.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tests._helpers_route import (
    ROUTE_NOW,
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    verified_writer,
)
from tests.test_dispatch import VMAcceptFixtureMixin
from workro import cli as workro_cli
from workro import dispatch as workro_dispatch
from workro.route import _vm_accept_lane, route, vm_placement_refusal


def _vm_lane(placement: str = "vm_free", **overrides) -> dict:
    lane = {
        "id": "instabox-vm",
        "agent": "vm",
        "account_lane": "instabox",
        "placement": placement,
        "priority": 0,
        "key": "none",
        "status": "live",
        "entry": "scripts/vm/keyless_entry.py",
        "submit_point": "lease acquired",
        "reject_codes": [2, 3, 4, 5, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "fixture",
    }
    lane.update(overrides)
    return lane


class FreeLaneAcceptRouteTests(unittest.TestCase):
    def test_vm_accept_routes_to_vm_free_vm_lane(self) -> None:
        lane = _vm_lane("vm_free")
        self.assertIsNone(vm_placement_refusal("vm_free", "vm_accept"))
        self.assertTrue(_vm_accept_lane(lane))

        config, _ = build_env(
            [],
            [lane],
            [],
            repos={
                "org-a/repo-open": {"local_only": False},
                "org-a/repo-restricted": {"local_only": True},
            },
        )
        config.pop("routing")

        node = make_node(node_id="vm-accept-free", task_type="vm_accept", repo="org-a/repo-open")
        for constraint in (None, "vm_free", "host:vm_free", "lane:instabox-vm"):
            with self.subTest(constraint=constraint):
                res = route(node, config, {}, ROUTE_NOW, placement_constraint=constraint)
                self.assertEqual(
                    (res["placement"], res["agent"], res["lane_id"]),
                    ("vm_free", "vm", "instabox-vm"),
                    res,
                )
                self.assertTrue(res.get("single_legal_candidate"), res)
                self.assertFalse({"account", "model", "family", "effort"}.intersection(res))

        # Restricted / local_only / unlisted repos still get zero starts on vm_free vm_accept.
        for label, blocked_node, expected_reason in (
            ("policy_local_only", make_node(node_id="vm-res", task_type="vm_accept", repo="org-a/repo-restricted"), "data_level_local_only"),
            ("unlisted_repo", make_node(node_id="vm-unl", task_type="vm_accept", repo="org-a/repo-unlisted"), "data_level_local_only"),
            ("data_level_local_only", make_node(node_id="vm-dl", task_type="vm_accept", repo="org-a/repo-open", data_level="local_only"), "data_level_local_only"),
            ("data_level_phi", make_node(node_id="vm-phi", task_type="vm_accept", repo="org-a/repo-open", data_level="phi"), "data_level_phi_no_model"),
        ):
            with self.subTest(blocked_case=label):
                res = route(blocked_node, config, {}, ROUTE_NOW, placement_constraint="vm_free")
                self.assertIsNone(res["placement"], res)
                self.assertIsNone(res["lane_id"], res)
                self.assertEqual(res["reason"], expected_reason, res)

    def test_vm_accept_routes_to_vm_pro_vm_lane(self) -> None:
        lane = _vm_lane("vm_pro")
        self.assertIsNone(vm_placement_refusal("vm_pro", "vm_accept"))
        self.assertTrue(_vm_accept_lane(lane))

        config, _ = build_env(
            [],
            [lane],
            [],
            repos={"org-a/repo-open": {"local_only": False}},
        )
        config.pop("routing")

        node = make_node(node_id="vm-accept-pro", task_type="vm_accept", repo="org-a/repo-open")
        for constraint in (None, "vm_pro", "host:vm_pro", "lane:instabox-vm"):
            with self.subTest(constraint=constraint):
                res = route(node, config, {}, ROUTE_NOW, placement_constraint=constraint)
                self.assertEqual(
                    (res["placement"], res["agent"], res["lane_id"]),
                    ("vm_pro", "vm", "instabox-vm"),
                    res,
                )
                self.assertTrue(res.get("single_legal_candidate"), res)
                self.assertFalse({"account", "model", "family", "effort"}.intersection(res))

    def test_vm_pro_refused_for_implement_and_review(self) -> None:
        self.assertEqual(vm_placement_refusal("vm_pro", "implement"), "vm_implement_not_supported")
        self.assertEqual(vm_placement_refusal("vm_pro", "review"), "vm_review_not_routed")

        ratings = [
            make_rating("impl-grok", task_type="implement", agent="grok", family="xai", group="xai", model="grok-4", priority=0),
            make_rating("rev-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=0),
        ]
        lanes = [make_lane("grok-vm-pro", agent="grok", placement="vm_pro", priority=0)]
        accounts = [make_account("acct-x1", lane="grok", family="xai", group="xai")]
        config, snapshot = build_env(
            ratings,
            lanes,
            accounts,
            repos={"org-a/repo-open": {"local_only": False}},
        )

        impl_node = make_node(node_id="impl-1", task_type="implement", repo="org-a/repo-open")
        impl_res = route(impl_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_pro")
        self.assertIsNone(impl_res["placement"], impl_res)
        self.assertEqual(impl_res["reason"], "no_legal_candidate", impl_res)
        self.assertEqual(
            impl_res["excluded"],
            [{"cand": "grok-vm-pro/grok-4", "reason": "vm_implement_not_supported"}],
        )

        rev_node = make_node(
            node_id="rev-1",
            task_type="review",
            repo="org-a/repo-open",
            writer=verified_writer("openai"),
        )
        rev_res = route(rev_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_pro")
        self.assertIsNone(rev_res["placement"], rev_res)
        self.assertEqual(rev_res["reason"], "no_legal_candidate", rev_res)
        self.assertEqual(
            rev_res["excluded"],
            [{"cand": "grok-vm-pro/grok-4", "reason": "review_placement_not_deliverable"}],
        )

    def test_vm_free_is_legal_for_implement_and_never_for_review(self) -> None:
        self.assertIsNone(vm_placement_refusal("vm_free", "implement"))
        self.assertIsNone(vm_placement_refusal("vm_free", "review"))

        ratings = [
            make_rating("impl-grok", task_type="implement", agent="grok", family="xai", group="xai", model="grok-4", priority=0),
            make_rating("rev-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=0),
        ]
        lanes = [make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=0)]
        accounts = [make_account("acct-x1", lane="grok", family="xai", group="xai")]
        config, snapshot = build_env(
            ratings,
            lanes,
            accounts,
            repos={"org-a/repo-open": {"local_only": False}},
        )

        impl_node = make_node(node_id="impl-free", task_type="implement", repo="org-a/repo-open")
        impl_res = route(impl_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_free")
        self.assertEqual(
            (impl_res["placement"], impl_res["agent"], impl_res["lane_id"]),
            ("vm_free", "grok", "grok-vm-free"),
            impl_res,
        )

        rev_node = make_node(
            node_id="rev-free",
            task_type="review",
            repo="org-a/repo-open",
            writer=verified_writer("openai"),
        )
        for constraint in (None, "vm_free", "host:vm_free", "lane:grok-vm-free"):
            with self.subTest(placement_constraint=constraint):
                rev_res = route(rev_node, config, snapshot, ROUTE_NOW, placement_constraint=constraint)
                self.assertEqual((rev_res["placement"], rev_res["reason"]), (None, "no_legal_candidate"), rev_res)
                self.assertEqual(
                    rev_res["excluded"],
                    [{"cand": "grok-vm-free/grok-4", "reason": "review_placement_not_deliverable"}],
                    rev_res,
                )

    def test_non_vm_lane_refused_for_vm_accept(self) -> None:
        for placement in ("local", "agy_cloud", "remote-a"):
            with self.subTest(non_vm_placement=placement):
                self.assertEqual(vm_placement_refusal(placement, "vm_accept"), "vm_accept_requires_vm_pro")

        lanes = [
            make_lane("local-codex", agent="codex", placement="local", priority=0),
            make_lane("agy-cloud", agent="agy", placement="agy_cloud", priority=0),
            make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=0),
        ]
        config, _ = build_env(
            [],
            lanes,
            [],
            repos={"org-a/repo-open": {"local_only": False}},
        )
        config.pop("routing")
        node = make_node(node_id="vm-accept-bad", task_type="vm_accept", repo="org-a/repo-open")

        for lane_id, expected_reason in (
            ("local-codex", "vm_accept_requires_vm_pro"),
            ("agy-cloud", "vm_accept_requires_vm_pro"),
            ("grok-vm-free", "invalid_vm_accept_lane"),
        ):
            with self.subTest(lane_id=lane_id):
                res = route(node, config, {}, ROUTE_NOW, placement_constraint=f"lane:{lane_id}")
                self.assertIsNone(res["placement"], res)
                self.assertEqual(res["reason"], "no_legal_candidate", res)
                self.assertEqual(res["excluded"], [{"cand": lane_id, "reason": expected_reason}])

        # All other VM lane identity checks stay strict on vm_free.
        identity_mutations = (
            ("wrong_id", {"id": "other-vm"}),
            ("wrong_agent", {"agent": "grok"}),
            ("wrong_submit_point", {"submit_point": "dispatch accepted"}),
            ("wrong_key", {"key": "gateway"}),
            ("wrong_account_lane", {"account_lane": "grok"}),
            ("unexpected_account_ref", {"account_ref": "acct-1"}),
        )
        for label, overrides in identity_mutations:
            with self.subTest(identity_mutation=label):
                bad_lane = _vm_lane("vm_free", **overrides)
                self.assertFalse(_vm_accept_lane(bad_lane))
                bad_cfg, _ = build_env(
                    [],
                    [bad_lane],
                    [],
                    repos={"org-a/repo-open": {"local_only": False}},
                )
                bad_cfg.pop("routing")
                res = route(node, bad_cfg, {}, ROUTE_NOW, placement_constraint="vm_free")
                self.assertIsNone(res["placement"], res)
                self.assertEqual(res["reason"], "no_legal_candidate", res)
                self.assertEqual(res["excluded"], [{"cand": bad_lane["id"], "reason": "invalid_vm_accept_lane"}])


class FreeLaneAcceptDispatchTests(VMAcceptFixtureMixin, unittest.TestCase):
    """End-to-end route -> dispatch proof for vm_accept on a vm_free VM lane."""

    def setUp(self) -> None:
        self._env_tmp = tempfile.TemporaryDirectory(prefix="workro-vm-free-e2e-")
        self._env_root = Path(os.path.realpath(self._env_tmp.name))
        self._home_dir = self._env_root / "home"
        self._tmp_dir = self._env_root / "tmp"
        self._home_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self._home_dir),
                "TMPDIR": str(self._tmp_dir),
            },
        )
        self._env_patch.start()
        try:
            super().setUp()
        except BaseException:
            self._env_patch.stop()
            self._env_tmp.cleanup()
            raise

        self.root = Path(os.path.realpath(str(self.root)))
        self.state = os.path.realpath(self.state)
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self._workro_env_patch = patch.dict(
            os.environ,
            {
                "WORKRO_CONFIG_DIR": str(self.config_dir),
                "WORKRO_STATE_DIR": self.state,
            },
        )
        self._workro_env_patch.start()

        self.vm_lanes = [dict(self.vm_lanes[0], placement="vm_free")]
        self._update(
            "lanes.json",
            lanes=self.vm_lanes,
            stages=[{"name": "build", "placement_constraint": "any"}],
        )
        self._update(
            "limits.json",
            max_inflight_dispatches=4,
            max_inflight_dispatches_by_placement={"vm_free": 1, "vm_pro": 1},
        )

    def tearDown(self) -> None:
        self._workro_env_patch.stop()
        try:
            super().tearDown()
        finally:
            self._env_patch.stop()
            self._env_tmp.cleanup()

    def test_route_to_vm_free_then_dispatch_records_vm_free_and_enforces_vm_free_cap(self) -> None:
        node_id = "verify-free-e2e"
        self.handover_file.write_text(
            json.dumps(
                {
                    "item_ref": node_id,
                    "repo": self.REPO,
                    "kind": "vm_accept",
                    "base_sha": "a" * 40,
                    "acceptance": ["echo ok", "true"],
                    "data_level": "normal",
                    "risk_tier": "small",
                    "handed_at": "2026-12-09T10:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        for args in (("intake-handover", str(self.handover_file)), ("plan", node_id)):
            code, rows, err = self.invoke(*args)
            self.assertEqual(code, 0, (rows, err))
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node_id}):
            ncode, nrows, nerr = self.invoke("next")
        self.assertEqual(ncode, 0, (nrows, nerr))
        claim = nrows[0]
        self.assertEqual(claim["node"], node_id)

        # Route through the real CLI route path (no manual route event injection).
        with patch.object(workro_cli.readings, "snapshot", side_effect=AssertionError("model-free route must not read snapshot")):
            rcode, rrows, rerr = self.invoke("route", node_id)
        self.assertEqual(rcode, 0, (rrows, rerr))
        self.assertTrue(rrows and rrows[0]["routed"], rrows)
        decision = rrows[0]["decision"]
        self.assertEqual(
            (decision["placement"], decision["agent"], decision["lane_id"]),
            ("vm_free", "vm", "instabox-vm"),
            decision,
        )

        # vm_free placement cap (1) blocks dispatch while another vm_free submit is in-flight.
        now_ts = time.time()
        other_free = {
            "type": "submit",
            "state": "submitted",
            "status": "submitted",
            "node": "other-vm-free",
            "node_type": "vm_accept",
            "placement": "vm_free",
            "lane": "other-vm-lane",
            "agent": "vm",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "vm-other-free",
            "timestamp": now_ts,
        }
        self.ledger.append(other_free)
        with patch.object(workro_dispatch, "_load_allowed_models_by_agent", side_effect=AssertionError("model lookup")), \
                patch.object(workro_dispatch.vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")):
            dcode_blocked, drows_blocked, derr_blocked = self.invoke(
                "dispatch", node_id, "--spec-file", str(self.handover_file)
            )
        self.assertTrue(drows_blocked, derr_blocked)
        self.assertEqual(
            (dcode_blocked, drows_blocked[0]["dispatched"], drows_blocked[0]["reason"]),
            (1, False, "workro_inflight_cap"),
            drows_blocked,
        )
        self.assertFalse(self.calls.exists())

        # Free the vm_free slot and fill the vm_pro slot (1/1): vm_free dispatch must proceed,
        # proving the vm_free cap (and not the vm_pro cap) governs this routed node.
        self.ledger.append(
            dict(
                other_free,
                type="receipt",
                state="completed",
                status="completed",
                reason="ok",
                exit_code=0,
                timestamp=now_ts + 1.0,
            )
        )
        self.ledger.append(
            dict(
                other_free,
                node="other-vm-pro",
                placement="vm_pro",
                sample_ref="vm-other-pro",
                timestamp=now_ts + 2.0,
            )
        )
        with patch.object(workro_dispatch, "_load_allowed_models_by_agent", side_effect=AssertionError("model lookup")), \
                patch.object(workro_dispatch.vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")):
            dcode, drows, derr = self.invoke(
                "dispatch", node_id, "--spec-file", str(self.handover_file)
            )
        self.assertTrue(drows, derr)
        doc = drows[0]
        self.assertEqual(dcode, 0, doc)
        self.assertEqual(
            (doc["dispatched"], doc["submitted"], doc["status"], doc["reason"]),
            (True, True, "completed", "ok"),
            doc,
        )
        self.assertEqual(doc["route"]["placement"], "vm_free")
        self.assertEqual(doc["route"]["lane"], "instabox-vm")
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["acquire", "run", "release"])

        events = self.ledger.read_events()
        placed_events = [
            ev
            for ev in events
            if ev.get("node") == node_id
            and (
                ev.get("type") in ("route", "submit", "receipt")
                or (ev.get("type") == "claim" and ev.get("state") == "write_ahead")
            )
        ]
        self.assertEqual([ev["type"] for ev in placed_events], ["route", "claim", "submit", "receipt"], placed_events)
        for ev in placed_events:
            self.assertEqual(ev["placement"], "vm_free", ev)
            self.assertEqual(ev["lane"], "instabox-vm", ev)
            self.assertEqual(ev["agent"], "vm", ev)
            self.assertEqual((ev["attempt"], ev["fence"]), (claim["attempt"], claim["fence"]), ev)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="vm_free"), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="vm_pro"), 1)


if __name__ == "__main__":
    unittest.main()
