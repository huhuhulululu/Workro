"""CLI route egress projection, review inheritance, and fail-closed regressions."""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.replay_helpers import load_replay_fixture

from workro import cli
from workro import schema as schema_mod
from workro.ledger import Ledger
from workro.policy import policy_digest


def _r2_base(*, allow_vm_enough: bool = False, remote_only: bool = False, with_implement: bool = False) -> dict:
    base = copy.deepcopy(load_replay_fixture("R2"))
    base["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
    if allow_vm_enough:
        for entry in base["snapshot"]["key_allow"]:
            if entry.get("key") == "key-vm":
                entry["allowed"] = entry.get("account") == "acct-a5"
    if remote_only:
        base["config"]["lanes"]["lanes"] = [
            lane for lane in base["config"]["lanes"]["lanes"] if lane.get("placement") != "local"
        ]
    if with_implement:
        lanes = base["config"]["lanes"]["lanes"]
        vm = next(lane for lane in lanes if lane["id"] == "codex-vm")
        lanes.append(dict(vm, id="codex-cloud", placement="cursor_cloud", entry="fixture cloud entry", submit_point="fixture cloud submit"))
        base["config"]["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
        for rating in list(base["config"]["routing"]["ratings"]):
            if rating["agent"] in ("codex", "grok"):
                impl_rating = copy.deepcopy(rating)
                impl_rating["id"] = f"impl-{rating['agent']}"
                impl_rating["task_type"] = "implement"
                base["config"]["routing"]["ratings"].append(impl_rating)
    return base


def _signed_policy(repos: dict, legacy_policy: dict | None = None) -> dict:
    doc: dict = {"version": 1, "repos": copy.deepcopy(repos)}
    if legacy_policy is not None:
        doc["legacy_policy"] = copy.deepcopy(legacy_policy)
    doc["sha256"] = policy_digest(doc)
    return doc


class CliRouteEgressTests(CliFlowMixin, unittest.TestCase):
    REPO = "example/repo"

    def _fresh_state(self, tag: str) -> str:
        self.state = str(self.root / f"state-{tag}")
        return self.state

    def _configure_disk_policy(
        self,
        config: dict,
        *,
        repos: dict | None = None,
        legacy: dict | None = None,
    ) -> None:
        self.write_operator_configs(
            routing=config["routing"],
            lanes=config["lanes"],
            limits=config["limits"],
        )
        for name in ("repo-policy.json", "legacy-policy.json", "config.json"):
            path = self.config_dir / name
            if path.exists():
                path.unlink()
        if repos is not None:
            (self.config_dir / "repo-policy.json").write_text(
                json.dumps(_signed_policy(repos)), encoding="utf-8"
            )
        if legacy is not None:
            (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
            (self.config_dir / "config.json").write_text(
                json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
            )

    def _seed_writer_done(
        self,
        writer_id: str,
        family: str = "google",
        *,
        repo: str = "example/repo",
        data_level: str = "normal",
        seed_handover: bool = True,
    ) -> None:
        events = []
        if seed_handover:
            rec = {
                "item_ref": writer_id,
                "kind": "implement",
                "acceptance": ["synthetic writer acceptance"],
                "data_level": data_level,
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-writer"},
            }
            events.append(
                {
                    "type": "handover",
                    "node": writer_id,
                    "repo": repo,
                    "node_type": "implement",
                    "risk": "small",
                    "timestamp": "2026-12-09T09:00:00Z",
                    "graph": json.dumps(rec, ensure_ascii=True, separators=(",", ":")),
                    "acceptance": ["synthetic writer acceptance"],
                    "data_level": data_level,
                }
            )
        sample_ref = f"ctx_{writer_id}_1"
        events.extend(
            [
                {
                    "type": "submit",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 1,
                    "placement": "local_orca_worker",
                    "family": family,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": sample_ref,
                },
                {
                    "type": "receipt",
                    "node": writer_id,
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": 2,
                    "placement": "local_orca_worker",
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": sample_ref,
                    "family": family,
                },
            ]
        )
        Ledger(self.state).append_many(events)

    def _intake_handover_doc(self, tag: str, doc: dict, *, plan_and_next: bool = True) -> dict | None:
        path = self.root / f"{tag}.handover.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(path))[0], 0)
        if not plan_and_next:
            return None
        self.assertEqual(self.invoke("plan", doc["item_ref"])[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["claimable"], rows)
        return rows[0]

    def _prepare_review_handover(
        self,
        tag: str,
        *,
        item_ref: str = "replay-r2",
        repo: str = "example/repo",
        data_level: str = "normal",
        writer_family: str = "google",
        writer_data_level: str = "normal",
        writer_repo: str | None = None,
        seed_writer_handover: bool = True,
    ) -> str:
        self._fresh_state(tag)
        writer_id = f"writer-{tag}"
        self._seed_writer_done(
            writer_id,
            writer_family,
            repo=repo if writer_repo is None else writer_repo,
            data_level=writer_data_level,
            seed_handover=seed_writer_handover,
        )
        self._intake_handover_doc(
            tag,
            {
                "item_ref": item_ref,
                "repo": repo,
                "acceptance": ["synthetic replay R2"],
                "data_level": data_level,
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:00:00Z",
                "kind": "review",
                "writer_node": {
                    "id": writer_id,
                    "type": "implement",
                    "risk": "small",
                    "actual_family": writer_family,
                    "mainline": "replay-main",
                },
                "writer": {
                    "actual_family": writer_family,
                    "verified": True,
                    "verified_by": "ledger",
                    "status": "verified",
                },
            },
        )
        return item_ref

    def _prepare_split_handover(
        self,
        tag: str,
        split_nodes: list,
        *,
        item_ref: str = "split-item",
        repo: str = "example/repo",
        data_level: str = "normal",
    ) -> str:
        self._fresh_state(tag)
        claim = self._intake_handover_doc(
            tag,
            {
                "item_ref": item_ref,
                "repo": repo,
                "acceptance": ["synthetic split acceptance"],
                "data_level": data_level,
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:00:00Z",
                "kind": "implement",
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-split"},
                "base_sha": self.base_sha,
                "required_checks": ["unit"],
                "draft_split": split_nodes,
            },
        )
        return claim["node"]

    def _route_with_base(self, node_id: str, base: dict):
        with patch("workro.cli.load_config", return_value=base["config"]), patch(
            "workro.cli.readings.snapshot", return_value=base["snapshot"]
        ):
            return self.invoke("route", node_id)

    def _rewrite_ledger_handovers(self, mutate) -> None:
        ledger_path = Path(self.state) / "ledger.jsonl"
        updated = []
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("type") == "handover":
                mutate(ev)
            updated.append(json.dumps(ev, separators=(",", ":")))
        ledger_path.write_text("\n".join(updated) + "\n", encoding="utf-8")

    def _tamper_split_file(self, item_ref: str, split_nodes: list) -> None:
        raw = json.dumps(split_nodes, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        Path(cli._split_path(item_ref, self.state)).write_bytes(raw)
        self._rewrite_ledger_handovers(
            lambda ev: ev.update(split_sha256=digest) if ev.get("node") == item_ref else None
        )

    def _sample_split_impl(self, node_id: str = "impl-s1", *, data: dict | None = None, **extra) -> dict:
        node = {
            "id": node_id,
            "type": "implement",
            "risk": "small",
            "hard_deps": [],
            "owned_files": ["src/app.py"],
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-split"},
        }
        if data is not None:
            node["data"] = copy.deepcopy(data)
        node.update(extra)
        return node

    def test_r2_replay_cli_codex_vm_key_allows_only_exhausted_and_remote_selection(self) -> None:
        """Review stays on grok-local; implement picks the off-machine codex-cloud lane once its key allows it.

        Cloud-first implement ranking puts off-machine lanes ahead of local ones within the same
        payment tier, so the r2-impl-rem implement node now routes to codex-cloud on cursor_cloud
        instead of grok-local. Review routing (codex-vm not deliverable) is unchanged.
        """
        item_ref = self._prepare_review_handover("r2-base")
        code, rows, _ = self._route_with_base(item_ref, _r2_base(allow_vm_enough=False))
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual((decision["agent"], decision["lane_id"], decision["placement"], decision["account"]), ("grok", "grok-local", "local", "acct-b1"))
        excluded = decision.get("excluded") or []
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, excluded)
        self.assertNotIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, excluded)

        item_ref_remote = self._prepare_review_handover("r2-remote")
        code, rows, _ = self._route_with_base(item_ref_remote, _r2_base(allow_vm_enough=True))
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual((decision["agent"], decision["lane_id"], decision["placement"], decision["account"]), ("grok", "grok-local", "local", "acct-b1"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, decision.get("excluded") or [])
        events = Ledger(self.state).read_events()
        self.assertEqual((events[-1]["type"], events[-1]["placement"], events[-1]["lane"]), ("route", "local", "grok-local"))

        impl_exh = self._prepare_split_handover("r2-impl-exh", [self._sample_split_impl("impl-r2-exh")])
        code, rows, _ = self._route_with_base(impl_exh, _r2_base(allow_vm_enough=False, with_implement=True))
        self.assertEqual(code, 0, rows)
        self.assertIn({"cand": "codex-cloud/gpt-5.4", "reason": "key_allows_only_exhausted"}, rows[0]["decision"]["excluded"])

        impl_rem = self._prepare_split_handover("r2-impl-rem", [self._sample_split_impl("impl-r2-rem")])
        code, rows, _ = self._route_with_base(impl_rem, _r2_base(allow_vm_enough=True, with_implement=True))
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual((decision["lane_id"], decision["placement"], decision["account"]), ("codex-cloud", "cursor_cloud", "acct-a5"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "vm_implement_not_supported"}, decision["excluded"])

        impl_vm = self._prepare_split_handover("r2-impl-vm", [self._sample_split_impl("impl-r2-vm")])
        code, rows, _ = self._route_with_base(
            impl_vm, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True)
        )
        self.assertEqual(code, 0, rows)
        decision = rows[0]["decision"]
        self.assertEqual((decision["agent"], decision["lane_id"], decision["placement"], decision["account"]), ("codex", "codex-cloud", "cursor_cloud", "acct-a5"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "vm_implement_not_supported"}, decision["excluded"])
        events = Ledger(self.state).read_events()
        self.assertEqual((events[-1]["type"], events[-1]["placement"], events[-1]["lane"]), ("route", "cursor_cloud", "codex-cloud"))

    def test_cli_route_remote_via_real_on_disk_repo_policy_and_draft_split(self) -> None:
        base = _r2_base(allow_vm_enough=True, with_implement=True)
        vm_account = next(row for row in base["snapshot"]["accounts"] if row["account"] == "acct-a5")
        vm_account["windows"] = {"5h": 95, "7d": 95}
        self._configure_disk_policy(
            base["config"],
            repos={"example/repo": {"local_only": False, "repo_class": "normal"}},
            legacy={"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}},
        )
        item_ref = self._prepare_review_handover("real-disk-single")
        with patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", item_ref)
        self.assertEqual(code, 0, rows)
        self.assertEqual((rows[0]["decision"]["lane_id"], rows[0]["decision"]["placement"]), ("grok-local", "local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, rows[0]["decision"].get("excluded") or [])
        self.assertNotIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["decision"].get("excluded") or [])

        split_node = self._sample_split_impl(
            "impl-remote-1",
            size={"estimate_lines": 50, "budget_lines": 100, "reuses": ["src/app.py patterns"]},
            data={"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        )
        node_id = self._prepare_split_handover("split-remote", [split_node])
        with patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", node_id)
        self.assertEqual(code, 0, rows)
        self.assertEqual((rows[0]["decision"]["lane_id"], rows[0]["decision"]["placement"]), ("codex-cloud", "cursor_cloud"))

    def test_cli_route_non_normal_data_level_stays_local_only(self) -> None:
        # Normal review control stays local via review_placement_not_deliverable (not data_level_local_only or local_only).
        ctrl_id = self._prepare_review_handover("dl-ctrl", data_level="normal")
        code, rows, _ = self._route_with_base(ctrl_id, _r2_base(allow_vm_enough=True))
        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, rows[0]["decision"].get("excluded") or [])

        for level in ("phi", "local_only"):
            with self.subTest(data_level=level, lanes="mixed"):
                nid = self._prepare_review_handover(f"dl-mixed-{level}", data_level=level)
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True))
                if level == "phi":
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_phi_no_model"))
                    self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                else:
                    self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
            with self.subTest(data_level=level, lanes="remote_only"):
                nid = self._prepare_review_handover(f"dl-rem-{level}", data_level=level)
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True))
                expected_reason = "data_level_phi_no_model" if level == "phi" else "data_level_local_only"
                self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

        for bad_event_level in ("phi", None):
            with self.subTest(conflict_event_data_level=bad_event_level):
                nid = self._prepare_review_handover(f"dl-conflict-{bad_event_level}", data_level="normal")
                self._rewrite_ledger_handovers(
                    lambda ev, lvl=bad_event_level: ev.update(data_level=lvl) if ev.get("node") == nid else None
                )
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True))
                expected_conflict_reason = "data_level_phi_no_model" if bad_event_level == "phi" else "data_level_local_only"
                self.assertEqual((code, rows[0]["reason"]), (1, expected_conflict_reason))

    def test_cli_route_uses_estimate_and_owned_files_for_writer_tier(self) -> None:
        base = _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True)
        base["config"]["routing"]["model_tiers"] = {"gpt-5.4": "M"}
        for label, fields, expected_code in (
            ("sized-and-scoped", {"size": {"estimate_lines": 50, "reuses": ["src/app.py patterns"]}}, 0),
            ("missing-estimate", {}, 1),
        ):
            with self.subTest(case=label):
                node_id = self._prepare_split_handover(label, [self._sample_split_impl(**fields)])
                code, rows, _ = self._route_with_base(node_id, base)
                self.assertEqual(code, expected_code, rows)
                if expected_code == 0:
                    self.assertEqual(rows[0]["decision"]["lane_id"], "codex-cloud")
                else:
                    self.assertEqual(rows[0]["reason"], "no_legal_candidate")
                    self.assertIn({"cand": "codex-cloud/gpt-5.4", "reason": "below_min_tier"}, rows[0]["excluded"])

    def test_cli_route_split_non_normal_data_level_never_routes_to_vm_pro(self) -> None:
        """Direct CLI test: draft_split with phi/local_only and permissive self-reported data never picks vm_pro."""
        permissive = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}
        ctrl_nid = self._prepare_split_handover(
            "split-dl-ctrl", [self._sample_split_impl("impl-dl-ctrl", data=permissive)], data_level="normal"
        )
        code, rows, _ = self._route_with_base(
            ctrl_nid, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True)
        )
        self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "cursor_cloud"))

        for level in ("phi", "local_only"):
            with self.subTest(data_level=level, lanes="mixed"):
                nid = self._prepare_split_handover(
                    f"split-dl-mix-{level}", [self._sample_split_impl(f"impl-mix-{level}", data=permissive)], data_level=level
                )
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, with_implement=True))
                if level == "phi":
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_phi_no_model"))
                    self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                else:
                    self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
            with self.subTest(data_level=level, lanes="remote_only"):
                nid = self._prepare_split_handover(
                    f"split-dl-rem-{level}", [self._sample_split_impl(f"impl-rem-{level}", data=permissive)], data_level=level
                )
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True))
                expected_reason = "data_level_phi_no_model" if level == "phi" else "data_level_local_only"
                self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

    def test_cli_route_local_only_repo_stays_local_only(self) -> None:
        # Normal review control excludes vm_pro via review_placement_not_deliverable (not local_only), contrasting with restricted repos below.
        ctrl_id = self._prepare_review_handover("repo-ctrl", repo="example/repo")
        code, rows, _ = self._route_with_base(ctrl_id, _r2_base(allow_vm_enough=True))
        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, rows[0]["decision"].get("excluded") or [])
        self.assertNotIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["decision"].get("excluded") or [])

        cases = (
            ("policy_local_only_true", "phi-repo-a", None),
            (
                "policy_repo_class_phi",
                "example/repo",
                _signed_policy(
                    {"example/repo": {"local_only": False, "repo_class": "phi"}},
                    {"repos": {"example/repo": {"local_only": False, "repo_class": "phi"}}},
                ),
            ),
            (
                "legacy_restricts_repo",
                "example/repo",
                _signed_policy(
                    {"example/repo": {"local_only": False, "repo_class": "normal"}},
                    {"repos": {"example/repo": {"local_only": True}}},
                ),
            ),
            (
                "legacy_omits_repo",
                "example/repo",
                _signed_policy(
                    {"example/repo": {"local_only": False, "repo_class": "normal"}},
                    {"repos": {"other/repo": {"local_only": False}}},
                ),
            ),
            ("unlisted_repo", "unlisted/repo", None),
        )
        for label, repo_name, custom_policy in cases:
            for remote_only in (False, True):
                with self.subTest(case=label, remote_only=remote_only):
                    nid = self._prepare_review_handover(f"repo-{label}-{'rem' if remote_only else 'mix'}", repo=repo_name)
                    base = _r2_base(allow_vm_enough=True, remote_only=remote_only)
                    if custom_policy is not None:
                        base["config"]["repo_policy"] = custom_policy
                    code, rows, _ = self._route_with_base(nid, base)
                    if label == "policy_repo_class_phi":
                        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_phi_no_model"))
                        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                    elif remote_only:
                        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "no_legal_candidate"))
                        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])
                    else:
                        self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "local"))
                        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["decision"]["excluded"])

    def test_cli_route_missing_or_corrupt_repo_policy_stays_local_only(self) -> None:
        # Valid-policy review control excludes vm_pro via review_placement_not_deliverable (not local_only), contrasting with missing/corrupt policy.
        base = _r2_base(allow_vm_enough=True)
        self._configure_disk_policy(
            base["config"],
            repos={"example/repo": {"local_only": False, "repo_class": "normal"}},
            legacy={"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}},
        )
        ctrl_id = self._prepare_review_handover("ok-disk-policy")
        with patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", ctrl_id)
        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, rows[0]["decision"].get("excluded") or [])
        self.assertNotIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["decision"].get("excluded") or [])

        self._configure_disk_policy(base["config"], repos=None, legacy=None)
        nid = self._prepare_review_handover("missing-disk-policy")
        with patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", nid)
        self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["decision"]["excluded"])

        bad_sha_policy = copy.deepcopy(base["config"]["repo_policy"])
        bad_sha_policy["sha256"] = "0" * 64
        no_legacy_policy = copy.deepcopy(base["config"]["repo_policy"])
        no_legacy_policy.pop("legacy_policy")
        no_legacy_policy["sha256"] = policy_digest(no_legacy_policy)

        bad_configs = (
            ("policy_none", lambda cfg: cfg.update(repo_policy=None)),
            ("policy_missing_key", lambda cfg: cfg.pop("repo_policy", None)),
            ("policy_bad_sha256", lambda cfg: cfg.update(repo_policy=bad_sha_policy)),
            ("policy_missing_legacy", lambda cfg: cfg.update(repo_policy=no_legacy_policy)),
            ("legacy_repo_policy_none", lambda cfg: cfg.update(legacy_repo_policy=None)),
            ("legacy_repo_policy_conflict", lambda cfg: cfg.update(legacy_repo_policy={"repos": {"example/repo": {"local_only": True}}})),
        )
        for label, mutate in bad_configs:
            with self.subTest(case=label):
                nid = self._prepare_review_handover(f"bad-pol-{label}")
                test_base = _r2_base(allow_vm_enough=True, remote_only=True)
                mutate(test_base["config"])
                code, rows, _ = self._route_with_base(nid, test_base)
                self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "no_legal_candidate"))
                self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])
                self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

    def test_cli_route_draft_split_never_widens_empty_or_restricted_data(self) -> None:
        ok_nid = self._prepare_split_handover(
            "split-ok",
            [self._sample_split_impl(data={"repo_class": "normal", "task_local_only": False, "no_model_read": []})],
        )
        code, rows, _ = self._route_with_base(
            ok_nid, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True)
        )
        self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "cursor_cloud"))

        for label, node_data in (
            ("task_local_only_true", {"repo_class": "normal", "task_local_only": True, "no_model_read": []}),
            ("repo_class_phi", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}),
        ):
            with self.subTest(case=label):
                nid = self._prepare_split_handover(f"split-{label}", [self._sample_split_impl(data=node_data)])
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True))
                if label == "repo_class_phi":
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_phi_no_model"))
                else:
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "no_legal_candidate"))
                    self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])
                    self.assertIn({"cand": "codex-cloud/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])

        for label, dl, repo_name in (
            ("empty_data_phi", "phi", "example/repo"),
            ("empty_data_local_only_repo", "normal", "phi-repo-a"),
        ):
            with self.subTest(case=label):
                nid = self._prepare_split_handover(
                    f"split-{label}", [self._sample_split_impl(data={})], repo=repo_name, data_level=dl
                )
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True))
                self.assertEqual((code, rows[0]["routed"]), (1, False))

    def test_cli_route_retried_and_rejected_implement_nodes_not_blocked_by_actual(self) -> None:
        """Real retry/re-dispatch loops must not fail route with invalid_node due to scheduler `actual`."""
        impl_base = _r2_base(allow_vm_enough=True, with_implement=True)
        vm_account = next(row for row in impl_base["snapshot"]["accounts"] if row["account"] == "acct-a5")
        vm_account["windows"] = {"5h": 95, "7d": 95}
        with self.subTest(case="failed_receipt_retry"):
            self._fresh_state("retry-failed")
            claim1 = self.intake_plan_claim(item_ref="impl-retry-1")
            self.assertEqual((claim1["node"], claim1["attempt"], claim1["fence"]), ("impl-retry-1", 1, 1))
            code, rows, _ = self._route_with_base("impl-retry-1", impl_base)
            self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "cursor_cloud"))
            Ledger(self.state).append_many(
                [
                    {
                        "type": "submit", "node": "impl-retry-1", "attempt": 1, "fence": 1, "timestamp": 10,
                        "placement": "cursor_cloud", "family": "openai", "state": "submitted", "status": "submitted",
                        "sample_ref": "ctx_retry_1",
                    },
                    {
                        "type": "receipt", "node": "impl-retry-1", "attempt": 1, "fence": 1, "timestamp": 11,
                        "placement": "cursor_cloud", "family": "openai", "state": "failed", "status": "failed",
                        "exit_code": 1, "sample_ref": "ctx_retry_1",
                    },
                ]
            )
            ncode, nrows, _ = self.invoke("next")
            self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["attempt"]), (0, True, 2))
            rcode, rrows, _ = self._route_with_base("impl-retry-1", impl_base)
            self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "local"))

        # 2. Completed receipt on attempt 1 + reject -> next claims attempt 2 -> route succeeds remotely.
        with self.subTest(case="completed_then_rejected_redispatch"):
            self._fresh_state("retry-rejected")
            claim1 = self.intake_plan_claim(item_ref="impl-rej-1")
            self.assertEqual((claim1["node"], claim1["attempt"], claim1["fence"]), ("impl-rej-1", 1, 1))
            code, rows, _ = self._route_with_base("impl-rej-1", impl_base)
            self.assertEqual((code, rows[0]["decision"]["placement"]), (0, "cursor_cloud"))
            Ledger(self.state).append_many(
                [
                    {
                        "type": "submit", "node": "impl-rej-1", "attempt": 1, "fence": 1, "timestamp": 10,
                        "placement": "cursor_cloud", "family": "openai", "state": "submitted", "status": "submitted",
                        "sample_ref": "ctx_rej_1",
                    },
                    {
                        "type": "receipt", "node": "impl-rej-1", "attempt": 1, "fence": 1, "timestamp": 11,
                        "placement": "cursor_cloud", "family": "openai", "state": "completed", "status": "completed",
                        "exit_code": 0, "sample_ref": "ctx_rej_1",
                    },
                ]
            )
            # Without reject, completed node is refused as node_not_claimed (never invalid_node).
            dcode, drows, _ = self._route_with_base("impl-rej-1", impl_base)
            self.assertEqual((dcode, drows[0]["reason"]), (1, "node_not_claimed"))
            # After reject with matching fence, next re-claims and route succeeds remotely.
            Ledger(self.state).append(
                {"type": "reject", "node": "impl-rej-1", "attempt": 1, "fence": 1, "timestamp": 12, "reason": "test_red"}
            )
            ncode, nrows, _ = self.invoke("next")
            self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["attempt"]), (0, True, 2))
            rcode, rrows, _ = self._route_with_base("impl-rej-1", impl_base)
            self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "cursor_cloud"))

    def test_cli_route_malformed_nodes_refused_or_local(self) -> None:
        good_split = self._sample_split_impl(
            "impl-mal", data={"repo_class": "normal", "task_local_only": False, "no_model_read": []}
        )
        impl_mixed = _r2_base(allow_vm_enough=True, with_implement=True)
        impl_rem = _r2_base(allow_vm_enough=True, remote_only=True, with_implement=True)

        for label, extra_field in (
            ("caller_placement_constraint", {"placement_constraint": "any"}),
            ("unexpected_top_key", {"unexpected_key": True}),
        ):
            with self.subTest(case=label):
                nid = self._prepare_split_handover(f"mal-{label}", [copy.deepcopy(good_split)])
                self._tamper_split_file("split-item", [dict(copy.deepcopy(good_split), **extra_field)])
                code, rows, _ = self._route_with_base(nid, impl_mixed)
                self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "invalid_node"))
                self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

        with self.subTest(case="stage_dict_placement_constraint"):
            nid = self._prepare_split_handover("mal-stage", [copy.deepcopy(good_split)])
            tampered = dict(copy.deepcopy(good_split), stages=[{"name": "build", "placement_constraint": "any"}])
            self._tamper_split_file("split-item", [tampered])
            code, rows, _ = self._route_with_base(nid, impl_mixed)
            self.assertEqual((code, rows[0]["reason"]), (1, "invalid_placement_constraint"))

        with self.subTest(case="data_unknown_key"):
            nid = self._prepare_split_handover("mal-data-extra", [copy.deepcopy(good_split)])
            tampered = copy.deepcopy(good_split)
            tampered["data"]["extra"] = "unknown"
            self._tamper_split_file("split-item", [tampered])
            code, rows, _ = self._route_with_base(nid, impl_mixed)
            self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "invalid_node"))
            self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

        with self.subTest(case="size_unknown_key"):
            nid = self._prepare_split_handover("mal-size-extra", [copy.deepcopy(good_split)])
            tampered = dict(
                copy.deepcopy(good_split),
                size={"estimate_lines": 50, "reuses": ["src/app.py patterns"], "extra": 1},
            )
            self._tamper_split_file("split-item", [tampered])
            code, rows, _ = self._route_with_base(nid, impl_rem)
            self.assertEqual((code, rows[0]["reason"]), (1, "no_legal_candidate"))
            self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])

        with self.subTest(case="empty_acceptance"):
            nid = self._prepare_review_handover("mal-acceptance")
            def _clear_acceptance(ev):
                if ev.get("node") == nid:
                    rec = json.loads(ev["graph"])
                    rec["acceptance"] = []
                    ev["graph"] = json.dumps(rec, separators=(",", ":"))
            self._rewrite_ledger_handovers(_clear_acceptance)
            code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True))
            self.assertEqual((code, rows[0]["reason"]), (1, "no_legal_candidate"))
            self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "local_only"}, rows[0]["excluded"])

        with self.subTest(case="invalid_data_level"):
            nid = self._prepare_review_handover("mal-data-level")
            def _corrupt_level(ev):
                if ev.get("node") == nid:
                    rec = json.loads(ev["graph"])
                    rec["data_level"] = "secret"
                    ev["data_level"] = "secret"
                    ev["graph"] = json.dumps(rec, separators=(",", ":"))
            self._rewrite_ledger_handovers(_corrupt_level)
            code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True))
            self.assertEqual((code, rows[0]["reason"]), (1, "data_level_local_only"))

        for label, bad_data in (
            ("non_dict_data", "not-a-dict"),
            ("no_model_read_present", {"repo_class": "normal", "task_local_only": False, "no_model_read": ["secret.env"]}),
        ):
            with self.subTest(case=label):
                nid = self._prepare_split_handover(f"mal-{label}", [copy.deepcopy(good_split)])
                self._tamper_split_file("split-item", [dict(copy.deepcopy(good_split), data=bad_data)])
                code, rows, _ = self._route_with_base(nid, impl_mixed)
                self.assertNotEqual(code, 0, rows)
                self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

        for bad_node in (None, [], "bad", 42):
            with self.subTest(bad_node=bad_node):
                self.assertIsNone(cli._project_node_for_route(bad_node, {}, {}, {}))

    def test_projection_reuses_schema_node_keys_and_validates(self) -> None:
        expected_allowed = frozenset(schema_mod.NODE["keys"]) | frozenset(schema_mod.NODE["optional"])
        self.assertEqual(cli._NODE_ALLOWED_KEYS, expected_allowed)

        base = _r2_base(allow_vm_enough=True)
        raw_scheduler_node = {
            "id": "replay-r2", "type": "review", "risk": "small",
            "hard_deps": [], "owned_files": [], "data": {}, "mainline": "replay-r2",
            "repo": "example/repo", "base_sha": self.base_sha, "required_checks": ["unit"],
            "stages": [{"name": "review"}],
            "writer": {"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"},
        }
        record = {"item_ref": "replay-r2", "kind": "review", "data_level": "normal", "acceptance": ["ok"]}
        event = {"type": "handover", "node": "replay-r2", "repo": "example/repo", "data_level": "normal"}
        projected = cli._project_node_for_route(raw_scheduler_node, record, event, base["config"])
        self.assertIsNotNone(projected)
        self.assertTrue(set(projected) <= expected_allowed)
        self.assertTrue(schema_mod.validate(projected, schema_mod.NODE))
        self.assertEqual(projected["data"], {"repo_class": "normal", "task_local_only": False, "no_model_read": []})

    def test_single_node_data_derivation_never_widens_egress(self) -> None:
        good_policy = _r2_base(allow_vm_enough=True)["config"]["repo_policy"]
        bad_sha = dict(copy.deepcopy(good_policy), sha256="0" * 64)
        no_legacy = copy.deepcopy(good_policy)
        no_legacy.pop("legacy_policy")
        no_legacy["sha256"] = policy_digest(no_legacy)

        cases = (
            ("phi_data_level", "example/repo", "phi", {"repo_policy": good_policy}, "phi"),
            ("local_only_data_level", "example/repo", "local_only", {"repo_policy": good_policy}, "local_only"),
            ("missing_data_level", "example/repo", None, {"repo_policy": good_policy}, "local_only"),
            ("invalid_data_level", "example/repo", "secret", {"repo_policy": good_policy}, "local_only"),
            ("local_only_repo", "phi-repo-a", "normal", {"repo_policy": good_policy}, "local_only"),
            (
                "non_normal_repo_class",
                "example/repo",
                "normal",
                {"repo_policy": _signed_policy({"example/repo": {"local_only": False, "repo_class": "phi"}}, {"repos": {"example/repo": {"local_only": False, "repo_class": "phi"}}})},
                "local_only",
            ),
            (
                "legacy_restricts_repo",
                "example/repo",
                "normal",
                {"repo_policy": _signed_policy({"example/repo": {"local_only": False, "repo_class": "normal"}}, {"repos": {"example/repo": {"local_only": True}}})},
                "local_only",
            ),
            ("unlisted_repo", "unlisted/repo", "normal", {"repo_policy": good_policy}, "local_only"),
            ("missing_policy", "example/repo", "normal", {}, "local_only"),
            ("none_policy", "example/repo", "normal", {"repo_policy": None}, "local_only"),
            ("bad_sha_policy", "example/repo", "normal", {"repo_policy": bad_sha}, "local_only"),
            ("missing_legacy_policy", "example/repo", "normal", {"repo_policy": no_legacy}, "local_only"),
            ("blank_repo", "", "normal", {"repo_policy": good_policy}, "local_only"),
            ("padded_repo", " example/repo ", "normal", {"repo_policy": good_policy}, "local_only"),
        )
        for label, repo, data_level, cfg, expected_class in cases:
            with self.subTest(case=label):
                derived = cli._derive_node_data(repo, data_level, cfg)
                self.assertEqual(derived, {"repo_class": expected_class, "task_local_only": True, "no_model_read": []})
                self.assertTrue(schema_mod.validate(derived, schema_mod.NODE_DATA))

        for level in ("phi", "local_only"):
            with self.subTest(nodes_from_handover_level=level):
                rec = {"item_ref": f"h-{level}", "kind": "review", "data_level": level, "acceptance": ["ok"]}
                ev = {"type": "handover", "node": f"h-{level}", "repo": "example/repo", "risk": "small", "data_level": level, "graph": json.dumps(rec, separators=(",", ":"))}
                self.assertEqual(cli._nodes_from_handover(ev)[0]["data"], {"repo_class": level, "task_local_only": True, "no_model_read": []})

    def test_cli_route_review_inherits_writer_phi_and_local_only(self) -> None:
        # Normal review control stays local via review_placement_not_deliverable while preserving accepted data_level=normal.
        ctrl_id = self._prepare_review_handover("rev-inherit-ctrl", writer_data_level="normal")
        code, rows, _ = self._route_with_base(ctrl_id, _r2_base(allow_vm_enough=True))
        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))
        self.assertIn({"cand": "codex-vm/gpt-5.4", "reason": "review_placement_not_deliverable"}, rows[0]["decision"].get("excluded") or [])
        accepted_ctrl = next(ev for ev in Ledger(self.state).read_events() if ev.get("type") == "graph_accepted" and ev.get("node") == ctrl_id)
        self.assertEqual(accepted_ctrl.get("data_level"), "normal")

        for writer_level in ("phi", "local_only"):
            for remote_only in (False, True):
                with self.subTest(writer_level=writer_level, remote_only=remote_only):
                    tag = f"rev-inh-{writer_level}-{'rem' if remote_only else 'mix'}"
                    self._fresh_state(tag)
                    writer_id = f"w-{tag}"
                    self._intake_handover_doc(
                        writer_id,
                        {
                            "item_ref": writer_id, "repo": "example/repo", "acceptance": ["writer acceptance"],
                            "data_level": writer_level, "risk_tier": "small", "handed_at": "2026-12-09T09:00:00Z",
                            "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-w1"},
                        },
                        plan_and_next=False,
                    )
                    self._seed_writer_done(writer_id, "google", seed_handover=False)
                    rev_id = f"rev-{tag}"
                    self._intake_handover_doc(
                        rev_id,
                        {
                            "item_ref": rev_id, "repo": "example/repo", "acceptance": ["review acceptance"],
                            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
                            "kind": "review",
                            "writer_node": {"id": writer_id, "type": "implement", "risk": "small", "actual_family": "google", "mainline": "replay-main"},
                        },
                    )
                    accepted = next(ev for ev in Ledger(self.state).read_events() if ev.get("type") == "graph_accepted" and ev.get("node") == rev_id)
                    self.assertEqual(accepted.get("data_level"), writer_level)
                    code, rows, _ = self._route_with_base(rev_id, _r2_base(allow_vm_enough=True, remote_only=remote_only))
                    if writer_level == "phi":
                        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_phi_no_model"))
                        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                    elif remote_only:
                        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_local_only"))
                        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                    else:
                        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))

        with self.subTest(case="writer_in_phi_draft_split"):
            self._fresh_state("rev-inh-split-phi")
            self._intake_handover_doc(
                "h-split-phi",
                {
                    "item_ref": "h-split-phi", "repo": "example/repo", "acceptance": ["split acceptance"],
                    "data_level": "phi", "risk_tier": "small", "handed_at": "2026-12-09T09:00:00Z",
                    "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-sp"},
                    "draft_split": [self._sample_split_impl("w-split-phi", data={"repo_class": "normal", "task_local_only": False, "no_model_read": []})],
                },
                plan_and_next=False,
            )
            self._seed_writer_done("w-split-phi", "google", seed_handover=False)
            self._intake_handover_doc(
                "rev-split-phi",
                {
                    "item_ref": "rev-split-phi", "repo": "example/repo", "acceptance": ["review acceptance"],
                    "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
                    "kind": "review",
                    "writer_node": {"id": "w-split-phi", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "replay-main"},
                },
            )
            code, rows, _ = self._route_with_base("rev-split-phi", _r2_base(allow_vm_enough=True, remote_only=True))
            self.assertEqual((code, rows[0]["reason"]), (1, "data_level_phi_no_model"))

        with self.subTest(case="writer_repo_mismatch"):
            nid = self._prepare_review_handover("rev-repo-mismatch", repo="example/repo", writer_repo="phi-repo-a", writer_data_level="normal")
            code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=True))
            self.assertEqual((code, rows[0]["reason"]), (1, "data_level_local_only"))

        with self.subTest(case="draft_split_review_inherits_sibling_phi_data"):
            split_nodes = [
                self._sample_split_impl("impl-sib-phi", data={"repo_class": "phi", "task_local_only": True, "no_model_read": []}),
                {
                    "id": "rev-sib-norm", "type": "review", "risk": "small", "graph": "g-sib",
                    "hard_deps": ["impl-sib-phi"], "review_of": "impl-sib-phi", "owned_files": [],
                    "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
                },
            ]
            self.assertEqual(self._prepare_split_handover("split-sib-phi", split_nodes, data_level="normal"), "impl-sib-phi")
            self._seed_writer_done("impl-sib-phi", "google", seed_handover=False)
            ncode, nrows, _ = self.invoke("next")
            self.assertEqual((ncode, nrows[0]["node"]), (0, "rev-sib-norm"))
            code, rows, _ = self._route_with_base("rev-sib-norm", _r2_base(allow_vm_enough=True, remote_only=True))
            self.assertEqual((code, rows[0]["reason"]), (1, "data_level_phi_no_model"))

    def test_cli_route_review_missing_writer_handover_stays_local_only(self) -> None:
        for remote_only in (False, True):
            with self.subTest(remote_only=remote_only):
                nid = self._prepare_review_handover(
                    f"rev-no-wh-{'rem' if remote_only else 'mix'}", data_level="normal", seed_writer_handover=False
                )
                accepted = next(ev for ev in Ledger(self.state).read_events() if ev.get("type") == "graph_accepted" and ev.get("node") == nid)
                self.assertEqual(accepted.get("data_level"), "local_only")
                code, rows, _ = self._route_with_base(nid, _r2_base(allow_vm_enough=True, remote_only=remote_only))
                if remote_only:
                    self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_local_only"))
                    self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                else:
                    self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))

    def test_unconditional_node_data_derivation_for_split_and_single_nodes(self) -> None:
        good_policy = _r2_base(allow_vm_enough=True)["config"]["repo_policy"]
        permissive = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}

        for is_split in (False, True):
            for label, repo, dl, cfg, expected_class in (
                ("phi_data_level", "example/repo", "phi", {"repo_policy": good_policy}, "phi"),
                ("local_only_data_level", "example/repo", "local_only", {"repo_policy": good_policy}, "local_only"),
                ("local_only_repo", "phi-repo-a", "normal", {"repo_policy": good_policy}, "local_only"),
                ("missing_policy", "example/repo", "normal", {}, "local_only"),
            ):
                with self.subTest(is_split=is_split, case=label):
                    raw_node = {
                        "id": "n-uncond", "type": "implement", "risk": "small", "hard_deps": [],
                        "owned_files": ["src/app.py"], "mainline": "ml-1", "repo": repo,
                        "stages": [{"name": "build"}], "data": copy.deepcopy(permissive),
                    }
                    rec = {"item_ref": "h-uncond", "kind": "implement", "data_level": dl, "acceptance": ["ok"]}
                    ev = {"type": "handover", "node": "h-uncond", "repo": repo, "data_level": dl}
                    if is_split:
                        rec["draft_split"] = [raw_node]
                    projected = cli._project_node_for_route(raw_node, rec, ev, cfg)
                    self.assertIsNotNone(projected)
                    self.assertEqual(projected["data"], {"repo_class": expected_class, "task_local_only": True, "no_model_read": []})

        for is_split in (False, True):
            for label, self_data, expected_data in (
                ("tighten_task_local_only", {"repo_class": "normal", "task_local_only": True, "no_model_read": []}, {"repo_class": "normal", "task_local_only": True, "no_model_read": []}),
                ("tighten_repo_class_phi", {"repo_class": "phi", "task_local_only": False, "no_model_read": []}, {"repo_class": "phi", "task_local_only": True, "no_model_read": []}),
                ("preserve_no_model_read", {"repo_class": "normal", "task_local_only": False, "no_model_read": ["secret.env"]}, {"repo_class": "normal", "task_local_only": False, "no_model_read": ["secret.env"]}),
            ):
                with self.subTest(is_split=is_split, case=label):
                    raw_node = {
                        "id": "n-tight", "type": "implement", "risk": "small", "hard_deps": [],
                        "owned_files": ["src/app.py"], "mainline": "ml-1", "repo": "example/repo",
                        "stages": [{"name": "build"}], "data": copy.deepcopy(self_data),
                    }
                    rec = {"item_ref": "h-tight", "kind": "implement", "data_level": "normal", "acceptance": ["ok"]}
                    ev = {"type": "handover", "node": "h-tight", "repo": "example/repo", "data_level": "normal"}
                    if is_split:
                        rec["draft_split"] = [raw_node]
                    projected = cli._project_node_for_route(raw_node, rec, ev, {"repo_policy": good_policy})
                    self.assertIsNotNone(projected)
                    self.assertEqual(projected["data"], expected_data)

    def test_cli_route_review_fails_closed_when_any_prior_handover_split_unreadable(self) -> None:
        """Exact round-2 repro: unreadable phi split parent pp must force review of w1 local_only."""
        for corruption in ("missing_split_file", "corrupt_split_file"):
            for remote_only in (False, True):
                with self.subTest(corruption=corruption, remote_only=remote_only):
                    tag = f"r2-unreadable-{corruption}-{'rem' if remote_only else 'mix'}"
                    self._fresh_state(tag)
                    # 1. Intake unplanned phi draft_split parent handover `pp` with child `w1`.
                    self._intake_handover_doc(
                        f"pp-{tag}",
                        {
                            "item_ref": "pp", "repo": "example/repo", "acceptance": ["phi parent"],
                            "data_level": "phi", "risk_tier": "small", "handed_at": "2026-12-09T08:00:00Z",
                            "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-pp"},
                            "draft_split": [
                                self._sample_split_impl("w1", data={"repo_class": "phi", "task_local_only": True, "no_model_read": []})
                            ],
                        },
                        plan_and_next=False,
                    )
                    # 2. Ledger also has a separate normal single-node handover with item_ref `w1` + receipt.
                    self._seed_writer_done("w1", "google", repo="example/repo", data_level="normal", seed_handover=True)
                    # 3. Review handover for `w1` with data_level=normal is intaken; then `pp`'s split file
                    #    becomes missing/corrupt before `pp` is planned.
                    rev_id = f"rev-w1-{tag}"
                    self._intake_handover_doc(
                        rev_id,
                        {
                            "item_ref": rev_id, "repo": "example/repo", "acceptance": ["review w1"],
                            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
                            "kind": "review",
                            "writer_node": {"id": "w1", "type": "implement", "risk": "small", "actual_family": "google", "mainline": "ml-w1"},
                        },
                        plan_and_next=False,
                    )
                    pp_split = Path(cli._split_path("pp", self.state))
                    if corruption == "missing_split_file":
                        pp_split.unlink()
                    else:
                        pp_split.write_bytes(b"{corrupt")
                    # 4. Plan, claim, and route review of `w1` while `pp` is unplanned and unreadable.
                    self.assertEqual(self.invoke("plan", rev_id)[0], 0)
                    ncode, nrows, _ = self.invoke("next")
                    self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["node"]), (0, True, rev_id))
                    accepted = next(
                        ev for ev in Ledger(self.state).read_events()
                        if ev.get("type") == "graph_accepted" and ev.get("node") == rev_id
                    )
                    self.assertEqual(accepted.get("data_level"), "local_only")
                    code, rows, _ = self._route_with_base(rev_id, _r2_base(allow_vm_enough=True, remote_only=remote_only))
                    if remote_only:
                        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, "data_level_local_only"))
                        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))
                    else:
                        self.assertEqual((code, rows[0]["decision"]["placement"], rows[0]["decision"]["lane_id"]), (0, "local", "grok-local"))

    def test_intake_rejects_split_child_id_colliding_with_item_ref_both_directions(self) -> None:
        """intake-handover must reject split child id == existing item_ref and vice versa (even unplanned)."""
        # Direction 1: unplanned split parent `pp` with child `w1`, then single-node handover item_ref=`w1`.
        with self.subTest(direction="existing_unplanned_split_child_vs_new_item_ref"):
            self._fresh_state("col-split-then-item")
            self._intake_handover_doc(
                "pp-col1",
                {
                    "item_ref": "pp", "repo": "example/repo", "acceptance": ["parent"],
                    "data_level": "phi", "risk_tier": "small", "handed_at": "2026-12-09T08:00:00Z",
                    "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-pp"},
                    "draft_split": [self._sample_split_impl("w1")],
                },
                plan_and_next=False,
            )
            before = self.ledger_bytes()
            clash_path = self.root / "w1-col1.handover.json"
            clash_path.write_text(
                json.dumps(
                    {
                        "item_ref": "w1", "repo": "example/repo", "acceptance": ["single"],
                        "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T09:00:00Z",
                        "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-w1"},
                    }
                ),
                encoding="utf-8",
            )
            code, rows, _ = self.invoke("intake-handover", str(clash_path))
            self.assertEqual(code, 2, rows)
            self.assertIn("item_ref_collision", rows[0]["error"])
            self.assertEqual(self.ledger_bytes(), before)

        # Direction 2: existing single-node handover item_ref=`w1`, then split parent `pp` with child `w1`.
        with self.subTest(direction="existing_item_ref_vs_new_split_child"):
            self._fresh_state("col-item-then-split")
            self._intake_handover_doc(
                "w1-col2",
                {
                    "item_ref": "w1", "repo": "example/repo", "acceptance": ["single"],
                    "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T08:00:00Z",
                    "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-w1"},
                },
                plan_and_next=False,
            )
            before = self.ledger_bytes()
            clash_path = self.root / "pp-col2.handover.json"
            clash_path.write_text(
                json.dumps(
                    {
                        "item_ref": "pp", "repo": "example/repo", "acceptance": ["parent"],
                        "data_level": "phi", "risk_tier": "small", "handed_at": "2026-12-09T09:00:00Z",
                        "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-pp"},
                        "draft_split": [self._sample_split_impl("w1")],
                    }
                ),
                encoding="utf-8",
            )
            code, rows, _ = self.invoke("intake-handover", str(clash_path))
            self.assertEqual(code, 2, rows)
            self.assertIn("item_ref_collision", rows[0]["error"])
            self.assertEqual(self.ledger_bytes(), before)


if __name__ == "__main__":
    unittest.main()
