"""Regression tests for Card 3 (D7-01, D7-02, D7-03): PHI fail-closed, case-insensitive repo slug, verify_groups hijack."""

from __future__ import annotations

from contextlib import nullcontext
import copy
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.replay_helpers import load_replay_fixture
from tests.test_accept_remote_guard import _passing_review, _remote_repo
from tests.test_review_cloud_branch import _CloudReviewHarness
from workro import accept, accept_scope, cli, doctor, policy
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER_PATH = REPO_ROOT / "bin" / "workro-run"


def _load_driver_module():
    loader = importlib.machinery.SourceFileLoader("workro_run_c3_test", str(DRIVER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _signed_policy(repos: dict, **extra) -> dict:
    doc = {"version": 1, "repos": copy.deepcopy(repos), **extra}
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _r2_base(*, remote_only: bool = False) -> dict:
    base = copy.deepcopy(load_replay_fixture("R2"))
    base["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
    for entry in base["snapshot"]["key_allow"]:
        if entry.get("key") == "key-vm":
            entry["allowed"] = entry.get("account") == "acct-a5"
    base["config"]["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
    for rating in list(base["config"]["routing"]["ratings"]):
        if rating["agent"] in ("codex", "grok"):
            impl_rating = copy.deepcopy(rating)
            impl_rating["id"] = f"impl-{rating['agent']}"
            impl_rating["task_type"] = "implement"
            base["config"]["routing"]["ratings"].append(impl_rating)
    if remote_only:
        base["config"]["lanes"]["lanes"] = [
            lane for lane in base["config"]["lanes"]["lanes"] if lane.get("placement") != "local"
        ]
    return base


class TestD702PhiFailClosed(CliFlowMixin, unittest.TestCase):
    REPO = "phi-repo-b"

    def _seed_standalone_handover(self, item_ref: str, *, repo: str, data_level: str = "normal") -> None:
        doc = {
            "item_ref": item_ref,
            "repo": repo,
            "acceptance": ["synthetic check"],
            "data_level": data_level,
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "operator:manual"},
        }
        ho_path = self.root / f"{item_ref}.handover.json"
        ho_path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(ho_path))[0], 0)
        self.assertEqual(self.invoke("plan", item_ref)[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["node"], item_ref)

    def test_post_init_repo_policy_blocks_phi_on_checked_load_and_standalone_route(self) -> None:
        fresh_cfg = self.root / "fresh-init-cfg"
        doctor.install_config_templates(fresh_cfg)

        merged, err_reason, _ = policy.load_repo_policy_checked(config_dir=fresh_cfg)
        self.assertIsNone(err_reason)
        self.assertIsNotNone(merged)
        dec = policy.classify_repo_policy("phi-repo-b", merged)
        self.assertFalse(dec.ok)
        self.assertEqual(dec.policy_level, "phi")
        self.assertEqual(dec.reason, policy.DATA_LEVEL_NO_MODEL_REASON)

        # Standalone non-driver node on post-init config must refuse PHI repo with data_level_phi_no_model.
        base = _r2_base()
        for name, content in (
            ("routing.json", base["config"]["routing"]),
            ("lanes.json", base["config"]["lanes"]),
            ("limits.json", base["config"]["limits"]),
        ):
            (fresh_cfg / name).write_text(json.dumps(content), encoding="utf-8")
        self._seed_standalone_handover("init-phi-node", repo="phi-repo-b")
        with patch.dict("os.environ", {"WORKRO_CONFIG_DIR": str(fresh_cfg)}), \
                patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", "init-phi-node")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, policy.DATA_LEVEL_NO_MODEL_REASON))
        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

    def test_no_legacy_permissive_entry_never_routes_to_cloud(self) -> None:
        no_legacy_cfg = self.root / "no-legacy-cfg"
        no_legacy_cfg.mkdir()
        pol = _signed_policy({"acme/open-repo": {"local_only": False, "repo_class": "normal"}})
        (no_legacy_cfg / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        merged, err_reason, _ = policy.load_repo_policy_checked(config_dir=no_legacy_cfg)
        self.assertIsNone(err_reason)
        dec = policy.classify_repo_policy("acme/open-repo", merged)
        self.assertTrue(dec.ok)
        self.assertEqual(dec.policy_level, "local_only")
        self.assertEqual(dec.provenance, "defensive_downgrade")
        self.assertFalse(dec.trusted_local_only)

    def test_missing_configured_legacy_still_blocks_phi_in_local_repo_policy_for_standalone_node(self) -> None:
        cfg = self.root / "missing-legacy-phi-cfg"
        cfg.mkdir()
        pol = _signed_policy(
            {"acme/clinic-phi": {"local_only": True, "repo_class": "phi"}},
            legacy_policy_path="absent-legacy.json",
        )
        (cfg / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")
        base = _r2_base()
        for name, content in (
            ("routing.json", base["config"]["routing"]),
            ("lanes.json", base["config"]["lanes"]),
            ("limits.json", base["config"]["limits"]),
        ):
            (cfg / name).write_text(json.dumps(content), encoding="utf-8")
        self._seed_standalone_handover("missing-leg-phi", repo="Acme/Clinic-PHI")
        with patch.dict("os.environ", {"WORKRO_CONFIG_DIR": str(cfg)}), \
                patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", "missing-leg-phi")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, policy.DATA_LEVEL_NO_MODEL_REASON))
        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))


class TestD701CaseInsensitiveRepoSlug(CliFlowMixin, unittest.TestCase):
    REPO = "Acme/Clinic-PHI"

    def test_case_insensitive_phi_merge_classify_and_denied_placements(self) -> None:
        workro_pol = _signed_policy(
            {
                "acme/clinic-phi": {"local_only": True, "repo_class": "phi"},
                "acme/normal-app": {"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]},
                "Acme/Mixed-Restricted": {"local_only": False, "repo_class": "normal"},
            }
        )
        legacy_pol = {
            "repos": {
                "acme/clinic-phi": {"local_only": True, "repo_class": "phi"},
                "ACME/Normal-App": {"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]},
                "acme/mixed-restricted": {"local_only": True, "repo_class": "phi"},
            }
        }
        merged = policy.merge_repo_policies(workro_pol, legacy_pol)
        self.assertIsNotNone(merged)

        # PHI detected regardless of repo slug casing.
        self.assertTrue(policy.policy_repo_is_phi("Acme/Clinic-PHI", merged))
        self.assertTrue(policy.policy_repo_is_phi("ACME/CLINIC-PHI", workro_pol))
        dec_phi = policy.classify_repo_policy("Acme/Clinic-PHI", merged)
        self.assertFalse(dec_phi.ok)
        self.assertEqual(dec_phi.reason, policy.DATA_LEVEL_NO_MODEL_REASON)
        self.assertIn("Acme/Clinic-PHI", str(dec_phi.message))

        # Legacy PHI under different casing must tighten workro entry without duplicate keys.
        self.assertTrue(policy.policy_repo_is_phi("Acme/Mixed-Restricted", merged))
        self.assertTrue(policy.policy_repo_is_phi("acme/mixed-restricted", merged))
        dec_mixed = policy.classify_repo_policy("Acme/Mixed-Restricted", merged)
        self.assertFalse(dec_mixed.ok)
        self.assertEqual(dec_mixed.reason, policy.DATA_LEVEL_NO_MODEL_REASON)
        lowered_keys = [k.lower() for k in merged["repos"]]
        self.assertEqual(len(lowered_keys), len(set(lowered_keys)))

        # Normal repo lookup across casing succeeds and unions denied_placements.
        dec_norm = policy.classify_repo_policy("Acme/Normal-App", merged)
        self.assertTrue(dec_norm.ok)
        self.assertEqual(dec_norm.policy_level, "normal")
        self.assertEqual(
            policy.policy_denied_placements("Acme/Normal-App", merged),
            frozenset({"remote-a", "agy_cloud"}),
        )

        # Exact repo_class validation remains strict ("Normal" must stay local_only).
        bad_class_node = {
            "repo": "Acme/Normal-App",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "Normal", "task_local_only": False, "no_model_read": []},
        }
        lanes_cfg = {"stages": [{"name": "review", "placement_constraint": "any"}]}
        self.assertTrue(policy.local_only(bad_class_node, merged, lanes_cfg=lanes_cfg))
        ok_node = {
            "repo": "Acme/Normal-App",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        }
        self.assertFalse(policy.local_only(ok_node, merged, lanes_cfg=lanes_cfg))

    def test_cli_route_blocks_case_variant_phi_and_preserves_original_repo_in_ledger(self) -> None:
        write_synthetic_repo_policy(
            self.config_dir,
            "acme/clinic-phi",
            entry={"local_only": True, "repo_class": "phi"},
        )
        base = _r2_base()
        for name, content in (
            ("routing.json", base["config"]["routing"]),
            ("lanes.json", base["config"]["lanes"]),
            ("limits.json", base["config"]["limits"]),
        ):
            (self.config_dir / name).write_text(json.dumps(content), encoding="utf-8")
        ho_path = self.root / "case-phi.handover.json"
        ho_path.write_text(
            json.dumps(
                {
                    "item_ref": "case-phi-1",
                    "repo": "Acme/Clinic-PHI",
                    "acceptance": ["synthetic check"],
                    "data_level": "normal",
                    "risk_tier": "small",
                    "handed_at": "2026-12-09T10:00:00Z",
                    "kind": "implement",
                    "base_sha": self.base_sha,
                    "owned_files": ["src/app.py"],
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "operator:manual"},
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(self.invoke("intake-handover", str(ho_path))[0], 0)
        self.assertEqual(self.invoke("plan", "case-phi-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        with patch("workro.cli.readings.snapshot", return_value=base["snapshot"]):
            code, rows, _ = self.invoke("route", "case-phi-1")
        self.assertEqual((code, rows[0]["routed"], rows[0]["reason"]), (1, False, policy.DATA_LEVEL_NO_MODEL_REASON))
        ho_ev = next(ev for ev in Ledger(self.state).read_events() if ev.get("type") == "handover")
        self.assertEqual(ho_ev["repo"], "Acme/Clinic-PHI")

    def test_duplicate_case_colliding_policy_keys_fail_closed(self) -> None:
        colliding_workro = _signed_policy(
            {
                "Acme/App": {"local_only": False, "repo_class": "normal"},
                "acme/app": {"local_only": True, "repo_class": "phi"},
            },
            legacy_policy_path="legacy.json",
        )
        clean_legacy = {"repos": {"acme/app": {"local_only": False, "repo_class": "normal"}}}
        self.assertIsNone(policy.merge_repo_policies(colliding_workro, clean_legacy))
        self.assertTrue(policy.policy_repo_is_phi("Acme/App", colliding_workro))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp).resolve()
            (cfg / "repo-policy.json").write_text(json.dumps(colliding_workro), encoding="utf-8")
            (cfg / "legacy.json").write_text(json.dumps(clean_legacy), encoding="utf-8")
            self.assertIsNone(policy.load_repo_policy(config_dir=cfg))
            merged, reason, _ = policy.load_repo_policy_checked(config_dir=cfg)
            self.assertIsNone(merged)
            self.assertEqual(reason, policy.POLICY_UNREADABLE_REASON)

        # Duplicate case-colliding keys in legacy policy also fail closed.
        clean_workro = _signed_policy(
            {"acme/app": {"local_only": False, "repo_class": "normal"}},
            legacy_policy_path="legacy.json",
        )
        colliding_legacy = {
            "repos": {
                "Acme/App": {"local_only": False, "repo_class": "normal"},
                "acme/app": {"local_only": True, "repo_class": "normal"},
            }
        }
        self.assertIsNone(policy.merge_repo_policies(clean_workro, colliding_legacy))


class TestD703VerifyGroupsHijack(unittest.TestCase):
    def test_run_policy_document_pops_top_level_and_repo_verify_groups(self) -> None:
        driver = _load_driver_module()
        repo = "org-synth/demo-repo"
        override_cmd = ["python3 -c 'print(1)'"]

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp).resolve()
            # Case 1: top-level verify_groups must be popped when --verify is supplied.
            (cfg_dir / "accept-policy.json").write_text(
                json.dumps({"verify_groups": [["echo hijacked-top"]]}),
                encoding="utf-8",
            )
            doc = driver.run_policy_document(str(cfg_dir), repo, override_cmd)
            self.assertNotIn("verify_groups", doc)
            self.assertNotIn("verify_commands", doc)
            self.assertEqual(doc["repos"][repo]["verify_commands"], override_cmd)
            parsed, err, _ = accept_scope._extract_trusted_verify_commands(doc, expected_repo=repo)
            self.assertIsNone(err)
            self.assertEqual(parsed, [(["python3", "-c", "print(1)"], {}, "python3 -c 'print(1)'")])
            self.assertEqual(driver.policy_commands(doc, repo), override_cmd)

            # Case 2: repo-level verify_groups must also be popped when --verify is supplied.
            (cfg_dir / "accept-policy.json").write_text(
                json.dumps({"repos": {repo: {"repo": repo, "verify_groups": [["echo hijacked-repo"]]}}}),
                encoding="utf-8",
            )
            doc2 = driver.run_policy_document(str(cfg_dir), repo, override_cmd)
            self.assertNotIn("verify_groups", doc2["repos"][repo])
            self.assertEqual(doc2["repos"][repo]["verify_commands"], override_cmd)
            parsed2, err2, _ = accept_scope._extract_trusted_verify_commands(doc2, expected_repo=repo)
            self.assertIsNone(err2)
            self.assertEqual(parsed2, [(["python3", "-c", "print(1)"], {}, "python3 -c 'print(1)'")])

    def test_accept_scope_prefers_repo_entry_over_top_level_verify_groups(self) -> None:
        repo = "org-synth/demo-repo"
        mixed_doc = {
            "verify_groups": [["echo top-hijack"]],
            "verify_timeout_s": 120,
            "repos": {
                repo: {
                    "repo": repo,
                    "verify_commands": ["python3 -c 'print(2)'"],
                    "verify_timeout_s": 45,
                }
            },
        }
        parsed, err, _ = accept_scope._extract_trusted_verify_commands(mixed_doc, expected_repo=repo)
        self.assertIsNone(err)
        self.assertEqual(parsed, [(["python3", "-c", "print(2)"], {}, "python3 -c 'print(2)'")])
        timeout_s, to_err, _ = accept_scope._extract_verify_timeout_s(mixed_doc, expected_repo=repo)
        self.assertIsNone(to_err)
        self.assertEqual(timeout_s, 45.0)

        # Metadata-only repos entry (e.g. high_risk_paths) still inherits top-level verify_commands.
        meta_doc = {
            "repo": repo,
            "verify_commands": ["python3 -c 'print(3)'"],
            "repos": {repo: {"high_risk_paths": ["docs/"]}},
        }
        parsed_meta, err_meta, _ = accept_scope._extract_trusted_verify_commands(meta_doc, expected_repo=repo)
        self.assertIsNone(err_meta)
        self.assertEqual(parsed_meta, [(["python3", "-c", "print(3)"], {}, "python3 -c 'print(3)'")])

        # Malformed repos entry fails closed instead of falling back to top-level verify_groups.
        bad_doc = {"verify_groups": [["echo top"]], "repos": {repo: "not-a-mapping"}}
        parsed_bad, err_bad, _ = accept_scope._extract_trusted_verify_commands(bad_doc, expected_repo=repo)
        self.assertIsNone(parsed_bad)
        self.assertIsNotNone(err_bad)

    def test_verify_groups_preserves_argv_commands_through_accept_revision_and_remote_guard(self) -> None:
        driver = _load_driver_module()
        repo = "owner/demo-repo"
        argv_cmd = ["python3", "-c", "x = 1; print(x)"]
        doc = {
            "verify_groups": [[["python3", "-c", "raise SystemExit(9)"]]],
            "repos": {
                repo: {
                    "repo": repo,
                    "verify_groups": [[argv_cmd]],
                }
            },
        }

        # policy_commands preserves argv form instead of shlex.join and prefers repo entry over top-level hijack.
        extracted = driver.policy_commands(doc, repo)
        self.assertEqual(extracted, [argv_cmd])
        self.assertIsInstance(extracted[0], list)

        # Tuple-form argv commands are preserved identically without string flattening.
        tuple_cmd = tuple(argv_cmd)
        tuple_doc = {"repos": {repo: {"repo": repo, "verify_groups": [[tuple_cmd]]}}}
        self.assertEqual(driver.policy_commands(tuple_doc, repo), [tuple_cmd])

        with tempfile.TemporaryDirectory(prefix="workro-r3c3-") as tmp:
            root = Path(os.path.realpath(tmp))
            info = _remote_repo(root)
            git_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root / "git-home"),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            }

            # Direct guard_remote_snapshot accepts preserved argv command (NOT verify_command_invalid).
            direct = accept.guard_remote_snapshot(
                str(root / "seed"),
                base_sha=info["base"],
                tip_sha=info["tip"],
                allowed_files=["app.txt"],
                verify_commands=extracted,
                env=git_env,
                timeout_s=30.0,
            )
            self.assertTrue(direct.accepted, direct.decision)
            self.assertEqual(direct.reason, "ok")

            # String-form semicolon and forbidden argv env overrides remain rejected.
            str_semi = accept.guard_remote_snapshot(
                str(root / "seed"),
                base_sha=info["base"],
                tip_sha=info["tip"],
                allowed_files=["app.txt"],
                verify_commands=["python3 -c 'x = 1; print(x)'"],
                env=git_env,
                timeout_s=30.0,
            )
            self.assertFalse(str_semi.accepted)
            self.assertEqual(str_semi.reason, "verify_command_invalid")

            bad_env = accept.guard_remote_snapshot(
                str(root / "seed"),
                base_sha=info["base"],
                tip_sha=info["tip"],
                allowed_files=["app.txt"],
                verify_commands=[["PYTHONSTARTUP=/tmp/x.py", *argv_cmd]],
                env=git_env,
                timeout_s=30.0,
            )
            self.assertFalse(bad_env.accepted)
            self.assertEqual(bad_env.reason, "verify_command_invalid")

            # End-to-end accept_revision -> accept_remote_writer -> guard_remote_snapshot path.
            harness = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
            (harness.env.config_dir / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")
            history = Ledger(str(harness.env.state_dir))
            writer = "r3c3-impl"
            _passing_review(history, writer, info)
            review_state_path = root / "review-state.json"
            decision_path = root / "accept-guard.json"
            rework = accept.accept_revision(
                history,
                writer,
                {"attempt": 1, "fence": 1, "branch": info["branch"]},
                info["tip"],
                info["branch"],
                decision_path,
                True,
                remote=True,
                state={},
                state_path=review_state_path,
                verify_commands=extracted,
                scoped_config=lambda: nullcontext(str(harness.env.config_dir)),
                load_commands=lambda scoped: driver.policy_commands(
                    json.loads((Path(scoped) / "accept-policy.json").read_text(encoding="utf-8")),
                    repo,
                ),
                check_pin=lambda: None,
                repo_key=repo,
                expected_base=info["base"],
                allowed_files=["app.txt"],
                timeout_s=30.0,
            )
            self.assertIsNone(rework)
            decision = json.loads(decision_path.read_text(encoding="utf-8"))
            self.assertTrue(decision["accepted"], decision)
            self.assertEqual(decision["reason"], "ok")
            self.assertTrue(
                any(ev.get("type") == "accept" and ev.get("node") == writer for ev in history.read_events())
            )


if __name__ == "__main__":
    unittest.main()
