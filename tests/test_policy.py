import json
import os
from pathlib import Path
import tempfile
import unittest
from tests import config_test_dir

from workro.policy import (
    classify_repo_policy,
    load_catalog_models,
    load_repo_policy,
    local_only as actual_local_only,
    merge_repo_policies,
    policy_denied_placements,
    policy_digest,
    resolve_config_dir,
    validate_routing_catalog,
)


def make_policy(repos, **extra):
    policy = {"version": 1, "sha256": "", "repos": repos}
    policy.update(extra)
    policy["sha256"] = policy_digest(policy)
    return policy


def local_only(node, policies, legacy_policies=None):
    node = dict(node)
    node["stages"] = [{"name": "review"}]
    data = dict(node.get("data", {}))
    data["no_model_read"] = []
    node["data"] = data
    if isinstance(policies, dict) and "legacy_policy" not in policies and legacy_policies is None:
        legacy_policies = {"repos": {name: {"local_only": False} for name in policies.get("repos", {})}}
    return actual_local_only(node, policies, legacy_policies, {"stages": [{"name": "review", "placement_constraint": "any"}]})

def trusted_migration_extra():
    return {
        "legacy_policy_required": False,
        "legacy_migration": {"verified": True, "source": "owner_approval"},
    }


def normal_node(**overrides):
    node = {
        "repo": "x/y",
        "data": {"repo_class": "normal", "task_local_only": False},
    }
    node.update(overrides)
    return node


class PolicyTest(unittest.TestCase):
    def test_legacy_policy_path_must_be_plain_relative_filename(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            (root / "nested").mkdir()
            (root / "linked").symlink_to(root / "nested", target_is_directory=True)
            legacy = {"repos": {"open/repo": {"local_only": False, "repo_class": "normal"}}}
            for path in (root / "legacy.json", root / "nested" / "legacy.json", root / "legacy..json"):
                path.write_text(json.dumps(legacy), encoding="utf-8")
            for name in ("linked/legacy.json", "nested/legacy.json", "nested/../legacy.json",
                         str(root / "legacy.json"), "legacy..json", "legacy.json"):
                for use_settings in (False, True):
                    with self.subTest(name=name, use_settings=use_settings):
                        extra = {} if use_settings else {"legacy_policy_path": name}
                        settings = {"legacy_repo_policy_path": name} if use_settings else {}
                        policy = make_policy(legacy["repos"], **extra)
                        (root / "repo-policy.json").write_text(json.dumps(policy), encoding="utf-8")
                        (root / "config.json").write_text(json.dumps(settings), encoding="utf-8")
                        result = load_repo_policy(config_dir=root)
                        if name == "legacy.json":
                            self.assertEqual(result["legacy_policy"], legacy)
                        else:
                            self.assertIsNone(result)

    def test_normal_registered_repo_allowed(self):
        policy = make_policy({"x/y": {"local_only": False}})
        self.assertFalse(local_only(normal_node(), policy))
        node = normal_node(remote_repo="x/y", target_repo="x/y")
        self.assertFalse(local_only(node, policy))

    def test_fail_closed_missing_or_corrupt_policy(self):
        node = normal_node()
        for bad in (
            None,
            {},
            {"version": 1, "sha256": "digest", "repos": {}},
            {"version": True, "sha256": "digest", "repos": {"x/y": {"local_only": False}}},
            {"version": 1, "sha256": "", "repos": {"x/y": {"local_only": False}}},
            make_policy({"other/repo": {"local_only": False}}),
            make_policy({"x/y": {"local_only": True}}),
            make_policy({"x/y": {"local_only": None}}),
            make_policy({"x/y": {"local_only": 0}}),
            make_policy({"x/y": {"local_only": False, "repo_class": "sensitive"}}),
            make_policy({"x/y": "invalid"}),
        ):
            self.assertTrue(local_only(node, bad), f"expected fail-closed for {bad!r}")

    def test_corrupt_digest_is_local_only(self):
        node = normal_node()
        policy = {"version": 1, "sha256": "wrong", "repos": {"x/y": {"local_only": False}}}
        self.assertTrue(local_only(node, policy))

    def test_repo_class_allowlist_only_exact_normal(self):
        policy = make_policy({"x/y": {"local_only": False}})
        for bad_class in ("sensitive", "phi", "unknown", "", "Normal", "NORMAL", " normal ", None, False, 123):
            node = {"repo": "x/y", "data": {"repo_class": bad_class, "task_local_only": False}}
            self.assertTrue(local_only(node, policy), f"expected local_only for repo_class={bad_class!r}")
        missing = {"repo": "x/y", "data": {"task_local_only": False}}
        self.assertTrue(local_only(missing, policy))

    def test_task_local_only_must_be_exact_false(self):
        policy = make_policy({"x/y": {"local_only": False}})
        for bad_flag in (True, None, 0, "", "false", [], {}):
            node = {"repo": "x/y", "data": {"repo_class": "normal", "task_local_only": bad_flag}}
            self.assertTrue(local_only(node, policy), f"expected local_only for task_local_only={bad_flag!r}")
        missing = {"repo": "x/y", "data": {"repo_class": "normal"}}
        self.assertTrue(local_only(missing, policy))

    def test_repo_identities_must_be_strings_and_agree(self):
        policy = make_policy({
            "x/y": {"local_only": False},
            "other/repo": {"local_only": False},
        })
        self.assertTrue(local_only(normal_node(remote_repo="other/repo"), policy))
        self.assertTrue(local_only(normal_node(target_repo="other/repo"), policy))
        self.assertTrue(local_only(normal_node(remote_repo="x/y", target_repo="other/repo"), policy))
        for bad_id in (123, False, True, ["x/y"], {"repo": "x/y"}, "   "):
            self.assertTrue(local_only(normal_node(repo=bad_id), policy), f"repo={bad_id!r}")
            self.assertTrue(local_only(normal_node(remote_repo=bad_id), policy), f"remote_repo={bad_id!r}")
            self.assertTrue(local_only(normal_node(target_repo=bad_id), policy), f"target_repo={bad_id!r}")
        self.assertTrue(local_only(normal_node(repo=""), policy))
        self.assertTrue(local_only(normal_node(repo=None), policy))
        for field in ("remote_repo", "target_repo"):
            for value in (None, ""):
                self.assertTrue(local_only(normal_node(**{field: value}), policy))

    def test_config_repo_policy_example_valid_and_all_local_only(self):
        policy = json.loads(Path("config/repo-policy.json").read_text())
        self.assertEqual(policy["sha256"], policy_digest(policy))
        repos = policy["repos"]
        self.assertTrue(repos["phi-repo-a"]["local_only"])
        self.assertIn("R:1139", repos["phi-repo-a"]["source"])
        self.assertTrue(repos["phi-repo-b"]["local_only"])
        self.assertTrue(repos["phi-repo-c"]["local_only"])
        for name, entry in repos.items():
            self.assertTrue(entry["local_only"], f"committed example repo {name} must stay local_only")
            self.assertIsInstance(entry.get("source"), str, f"missing source for {name}")
            self.assertTrue(entry["source"].strip(), f"empty source for {name}")
            self.assertTrue(
                name.startswith("phi-repo-") or name.startswith("example/"),
                f"committed example repo {name!r} must use placeholder name",
            )
            self.assertTrue(local_only(normal_node(repo=name), policy))

    def test_resolve_config_dir_env_and_default(self):
        self.assertEqual(resolve_config_dir(env={}), Path.home() / ".config" / "workro")
        self.assertEqual(
            resolve_config_dir(env={"WORKRO_CONFIG_DIR": "custom-workro-cfg"}),
            Path("custom-workro-cfg"),
        )

    def test_no_local_config_every_repo_is_local_only(self):
        with config_test_dir() as empty_local:
            policy = load_repo_policy(env={"WORKRO_CONFIG_DIR": empty_local})
            for repo_name in ("phi-repo-a", "phi-repo-b", "phi-repo-c", "example/repo", "open/repo"):
                self.assertTrue(
                    local_only(normal_node(repo=repo_name), policy),
                    f"with no local config, {repo_name} must be local_only",
                )
            with config_test_dir() as permissive_example:
                ex_policy = make_policy({"open/repo": {"local_only": False, "source": "example"}})
                (Path(permissive_example) / "repo-policy.json").write_text(json.dumps(ex_policy))
                loaded = load_repo_policy(
                    example_dir=permissive_example,
                    env={"WORKRO_CONFIG_DIR": empty_local},
                )
                self.assertTrue(local_only(normal_node(repo="open/repo"), loaded))

    def test_legacy_entry_allowlist_table(self):
        # P0-2 table: every legacy repo entry without explicit decidable egress-allow (local_only=False & normal) => local_only.
        workro_policy = make_policy({
            "example/repo": {"local_only": False, "source": "local"},
            "phi-repo-a": {"local_only": True, "source": "R:1139"},
        })
        cases = [
            ("empty entry {} (no decidable field)", {"repos": {"example/repo": {}}}, "example/repo", True),
            ("metadata-only entry", {"repos": {"example/repo": {"owner": "team"}}}, "example/repo", True),
            ("repo_class normal without local_only", {"repos": {"example/repo": {"repo_class": "normal"}}}, "example/repo", True),
            ("local_only=None", {"repos": {"example/repo": {"local_only": None}}}, "example/repo", True),
            ("local_only=0 (non-bool)", {"repos": {"example/repo": {"local_only": 0}}}, "example/repo", True),
            ("local_only=True", {"repos": {"example/repo": {"local_only": True}}}, "example/repo", True),
            ("sensitive class with local_only=False", {"repos": {"example/repo": {"local_only": False, "repo_class": "sensitive"}}}, "example/repo", True),
            ("unknown class with local_only=False", {"repos": {"example/repo": {"local_only": False, "repo_class": "unknown"}}}, "example/repo", True),
            ("local_only list restricts repo", {"local_only": ["example/repo"]}, "example/repo", True),
            ("legacy allows phi-repo-a (ignored)", {"repos": {"phi-repo-a": {"local_only": False, "repo_class": "normal"}}}, "phi-repo-a", True),
            ("legacy allows unregistered repo (ignored)", {"repos": {"unregistered/repo": {"local_only": False, "repo_class": "normal"}}}, "unregistered/repo", True),
            ("explicit local_only=False with normal class allows", {"repos": {"example/repo": {"local_only": False, "repo_class": "normal"}}}, "example/repo", False),
            ("explicit local_only=False without conflicting class allows", {"repos": {"example/repo": {"local_only": False}}}, "example/repo", False),
            ("repo absent from legacy repos allows when workro allows", {"repos": {"other/repo": {"local_only": True}}}, "example/repo", True),
        ]
        for label, legacy, repo_name, expected_local in cases:
            merged = merge_repo_policies(workro_policy, legacy)
            if merged is None:
                self.assertTrue(expected_local, label)
                continue
            self.assertEqual(
                local_only(normal_node(repo=repo_name), merged),
                expected_local,
                f"case failed: {label}",
            )

        # Corrupt Workro digest fails closed.
        bad_workro = dict(workro_policy, sha256="corrupt")
        self.assertIsNone(merge_repo_policies(bad_workro, {"repos": {"example/repo": {"local_only": False}}}))

    def test_load_repo_policy_legacy_requirement_and_migration_waiver_table(self):
        # P0-2 table: legacy policy not configured => local_only UNLESS explicit trusted migration flag is present.
        cases = [
            # (label, workro_extra, legacy_file_content, settings_content, expected_local)
            ("no legacy configured and no migration flag => local_only", {}, None, None, True),
            ("bare legacy_policy_required=False without trusted migration => local_only", {"legacy_policy_required": False}, None, None, True),
            ("untrusted migration source => local_only", {"legacy_policy_required": False, "legacy_migration": {"verified": True, "source": "self_report"}}, None, None, True),
            ("migration verified=False => local_only", {"legacy_policy_required": False, "legacy_migration": {"verified": False, "source": "owner_approval"}}, None, None, True),
            ("conflicting config.json legacy_policy_required=True => local_only", trusted_migration_extra(), None, {"legacy_policy_required": True}, True),
            ("conflicting waiver AND legacy_policy_path => local_only", dict(trusted_migration_extra(), legacy_policy_path="legacy.json"), {"repos": {"open/repo": {"local_only": False}}}, None, True),
            ("trusted migration flag cannot waive legacy", trusted_migration_extra(), None, None, True),
            ("configured legacy missing => local_only", {"legacy_policy_path": "missing.json"}, None, None, True),
            ("configured legacy corrupt JSON => local_only", {"legacy_policy_path": "legacy.json"}, "{corrupt", None, True),
            ("configured legacy has empty entry {} => local_only", {"legacy_policy_path": "legacy.json"}, {"repos": {"open/repo": {}}}, None, True),
            ("configured legacy restricts open/repo => local_only", {"legacy_policy_path": "legacy.json"}, {"repos": {"open/repo": {"local_only": True}}}, None, True),
            ("configured legacy explicitly permits open/repo => egress allowed", {"legacy_policy_path": "legacy.json"}, {"repos": {"open/repo": {"local_only": False, "repo_class": "normal"}}}, None, False),
            ("config.json legacy_repo_policy_path restricts open/repo => local_only", {}, {"local_only": ["open/repo"]}, {"legacy_repo_policy_path": "legacy.json"}, True),
            ("config.json legacy_repo_policy_path permits open/repo => egress allowed", {}, {"repos": {"open/repo": {"local_only": False, "repo_class": "normal"}}}, {"legacy_repo_policy_path": "legacy.json"}, False),
        ]
        for label, extra, legacy_content, settings_content, expected_local in cases:
            with config_test_dir() as local_dir:
                local_path = Path(local_dir)
                workro_policy = make_policy({"open/repo": {"local_only": False, "source": "local"}}, **extra)
                (local_path / "repo-policy.json").write_text(json.dumps(workro_policy))
                if legacy_content is not None:
                    text = legacy_content if isinstance(legacy_content, str) else json.dumps(legacy_content)
                    (local_path / "legacy.json").write_text(text)
                if settings_content is not None:
                    (local_path / "config.json").write_text(json.dumps(settings_content))
                loaded = load_repo_policy(env={"WORKRO_CONFIG_DIR": local_dir})
                self.assertEqual(
                    local_only(normal_node(repo="open/repo"), loaded),
                    expected_local,
                    f"case failed: {label}",
                )

        # Corrupt local repo-policy.json fails closed.
        with config_test_dir() as local_dir:
            (Path(local_dir) / "repo-policy.json").write_text("{corrupt")
            self.assertIsNone(load_repo_policy(env={"WORKRO_CONFIG_DIR": local_dir}))

    def test_validate_routing_catalog_accepts_committed_routing_and_rejects_unknown_models(self):
        models = load_catalog_models()
        self.assertIsInstance(models, frozenset)
        self.assertTrue({"gemini-4-neon", "gpt-6.2-astra", "claude-fable-5-2", "grok-4.7", "composer-2.5"} <= models)

        committed = json.loads(Path("config/routing.json").read_text(encoding="utf-8"))
        self.assertIsNone(validate_routing_catalog(committed))

        for bad_model in ("gpt-5.4", "gemini-2.5-pro", "claude-sonnet-4-6", "grok-4", "unknown-x", " gpt-6.2-astra ", "", None):
            with self.subTest(bad_model=bad_model):
                bad_routing = {
                    "ratings": [
                        {"id": "rate-bad", "model": bad_model, "effort": "high"},
                    ]
                }
                err = validate_routing_catalog(bad_routing)
                self.assertIsNotNone(err)
                self.assertIn("rated_model_not_in_catalog", err)
                self.assertIn("rate-bad", err)

        self.assertIn("invalid_routing_config", validate_routing_catalog("not-a-dict"))
        self.assertIn("invalid_routing_config", validate_routing_catalog({"ratings": "not-a-list"}))

    def test_load_catalog_models_fails_closed_on_missing_symlink_or_corrupt_catalog(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            good = root / "good-catalog.json"
            good.write_text(json.dumps([{"model": "gpt-6.2-astra", "effort": "high"}]), encoding="utf-8")
            self.assertEqual(load_catalog_models(good), frozenset({"gpt-6.2-astra"}))

            routing = {"ratings": [{"id": "r1", "model": "gpt-6.2-astra", "effort": "high"}]}
            self.assertIsNone(validate_routing_catalog(routing, catalog_path=good))

            missing = root / "missing-catalog.json"
            self.assertIsNone(load_catalog_models(missing))
            self.assertIn("rated_model_not_in_catalog", validate_routing_catalog(routing, catalog_path=missing))

            link = root / "linked-catalog.json"
            link.symlink_to(good)
            self.assertIsNone(load_catalog_models(link))
            self.assertIn("rated_model_not_in_catalog", validate_routing_catalog(routing, catalog_path=link))

            for label, content in (
                ("corrupt_json", "{broken"),
                ("empty_list", "[]"),
                ("object_instead_of_list", "{}"),
                ("missing_model_field", '[{"effort": "high"}]'),
                ("padded_model", '[{"model": " gpt-6.2-astra "}]'),
            ):
                with self.subTest(case=label):
                    bad_file = root / f"{label}.json"
                    bad_file.write_text(content, encoding="utf-8")
                    self.assertIsNone(load_catalog_models(bad_file))
                    self.assertIn("rated_model_not_in_catalog", validate_routing_catalog(routing, catalog_path=bad_file))

    def test_denied_placements_merge_and_fail_closed(self):
        main = make_policy({"x/y": {"local_only": False, "denied_placements": ["remote-a"]}})
        legacy = {"repos": {"x/y": {"local_only": False, "denied_placements": ["agy_cloud"]}}}
        merged = merge_repo_policies(main, legacy)
        self.assertIsNotNone(merged)
        self.assertFalse(local_only(normal_node(), merged))
        self.assertEqual(merged["repos"]["x/y"]["denied_placements"], ["agy_cloud", "remote-a"])
        self.assertEqual(policy_denied_placements("x/y", merged), frozenset({"remote-a", "agy_cloud"}))

        for bad in ("remote-a", [], ["local"], ["remote-a", "remote-a"], ["unknown_place"], [123]):
            with self.subTest(bad=bad):
                bad_main = make_policy({"x/y": {"local_only": False, "denied_placements": bad}})
                bad_merged = merge_repo_policies(bad_main, {"repos": {"x/y": {"local_only": False}}})
                self.assertIsNotNone(bad_merged)
                self.assertTrue(local_only(normal_node(), bad_merged))
                self.assertEqual(classify_repo_policy("x/y", bad_merged).policy_level, "local_only")
