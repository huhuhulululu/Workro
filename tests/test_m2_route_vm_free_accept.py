"""Unit tests for routing vm_accept onto vm_free and vm_pro VM lanes.

Synthetic fixtures only; no network calls, no real VMs, no credentials.
"""

from __future__ import annotations

import unittest

from tests._helpers_route import (
    ROUTE_NOW,
    build_env,
    make_account,
    make_lane,
    make_node,
    make_rating,
    verified_writer,
)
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


class VmFreeAcceptRouteTests(unittest.TestCase):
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
        for label, blocked_node in (
            ("policy_local_only", make_node(node_id="vm-res", task_type="vm_accept", repo="org-a/repo-restricted")),
            ("unlisted_repo", make_node(node_id="vm-unl", task_type="vm_accept", repo="org-a/repo-unlisted")),
            ("data_level_local_only", make_node(node_id="vm-dl", task_type="vm_accept", repo="org-a/repo-open", data_level="local_only")),
            ("data_level_phi", make_node(node_id="vm-phi", task_type="vm_accept", repo="org-a/repo-open", data_level="phi")),
        ):
            with self.subTest(blocked_case=label):
                res = route(blocked_node, config, {}, ROUTE_NOW, placement_constraint="vm_free")
                self.assertIsNone(res["placement"], res)
                self.assertIsNone(res["lane_id"], res)
                self.assertEqual(res["reason"], "data_level_local_only", res)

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

    def test_vm_free_stays_legal_for_implement_and_review(self) -> None:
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
        rev_res = route(rev_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_free")
        self.assertEqual(
            (rev_res["placement"], rev_res["agent"], rev_res["lane_id"]),
            ("vm_free", "grok", "grok-vm-free"),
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


if __name__ == "__main__":
    unittest.main()
