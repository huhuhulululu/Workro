"""Acceptance tests for Order goplaces (denied_placements in repo-policy.json)."""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import SSH_STUB
from tests.cli_harness import write_synthetic_repo_policy
from tests.replay_helpers import REPLAY_READINGS_MAP, load_replay_fixture
from workro import cli, dispatch, ledger, orca_remote, policy, rework_writer, route
from workro.readings import DEFAULT_PLACEMENT_EXEC_HOST, REMOTE_LOAD_HOST

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_KEY = "org-goplaces/synth-repo"
NOW_ISO = "2026-12-23T12:00:00Z"


def _signed_policy(repos: dict, *, legacy_policy: dict | None = None, version: object = 1, **extra) -> dict:
    doc: dict = {"version": version, "repos": copy.deepcopy(repos), **extra}
    if legacy_policy is not None:
        doc["legacy_policy"] = copy.deepcopy(legacy_policy)
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _example_live_config(
    *,
    main_entry: dict | None = None,
    legacy_entry: dict | None = None,
) -> tuple[dict, dict]:
    """Load the committed example config with every non-forbidden lane set live."""
    routing = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))
    lanes = json.loads((REPO_ROOT / "config" / "lanes.json").read_text(encoding="utf-8"))
    limits = json.loads((REPO_ROOT / "config" / "limits.json").read_text(encoding="utf-8"))

    for lane in lanes["lanes"]:
        if lane.get("status") != "forbidden":
            lane["status"] = "live"
            if lane.get("key") != "none":
                lane["key"] = "direct"

    routing["group_members"] = {
        "openai": ["acct-o1"],
        "anthropic": ["acct-c1"],
        "Gemini Models": ["acct-g1"],
        "google": ["acct-g1"],
        "xai": ["acct-x1"],
        "cursor": ["acct-u1"],
    }
    routing["ratings"].append({
        "id": "plan-codex",
        "source": "catalog/model-info.json#gpt-6.2-sol/high",
        "task_type": "plan",
        "agent": "codex",
        "family": "openai",
        "group": "openai",
        "model": "gpt-6.2-sol",
        "effort": {"small": "medium", "normal": "high", "high": "xhigh"},
        "priority": 0,
    })
    routing["ratings"].append({
        "id": "plan-grok",
        "source": "catalog/model-info.json#grok-4.7/high",
        "task_type": "plan",
        "agent": "grok",
        "family": "xai",
        "group": "xai",
        "model": "grok-4.7",
        "effort": {"small": "medium", "normal": "high", "high": "xhigh"},
        "priority": 1,
    })
    routing["ratings"].append({
        "id": "plan-agy",
        "source": "catalog/model-info.json#gemini-4-neon/high",
        "task_type": "plan",
        "agent": "agy",
        "family": "google",
        "group": "Gemini Models",
        "model": "gemini-4-neon",
        "effort": {"small": "medium", "normal": "high", "high": "xhigh"},
        "priority": 2,
    })

    m_entry = {"local_only": False, "repo_class": "normal"} if main_entry is None else copy.deepcopy(main_entry)
    l_entry = copy.deepcopy(m_entry) if legacy_entry is None else copy.deepcopy(legacy_entry)
    legacy_doc = {"repos": {REPO_KEY: l_entry}}
    repo_policy = policy.merge_repo_policies(_signed_policy({REPO_KEY: m_entry}), legacy_doc)

    config = {
        "routing": routing,
        "lanes": lanes,
        "limits": limits,
        "repo_policy": repo_policy,
        "readings_map": copy.deepcopy(REPLAY_READINGS_MAP),
        "orca_remote": orca_remote.OrcaRemoteConfig(
            command="orca",
            environment="synth-remote",
            repo_selector=None,
            repo_selectors={},
            agents=frozenset({"codex", "grok"}),
            worker_identity=orca_remote.WorkerIdentity(name="workro-test", email="".join(("bot", "@", "example.invalid"))),
            enabled=True,
        ),
    }

    snapshot = {
        "taken_at": NOW_ISO,
        "local": {"state": "enough", "active_workers": 0, "external_procs": 0},
        "remote_load": {"state": "ok", "host": REMOTE_LOAD_HOST, "load_1m": 1.0, "taken_at": NOW_ISO},
        "accounts": [
            {"lane": "agy", "account": "acct-g1", "family": "google", "group": "Gemini Models", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}},
            {"lane": "cursor", "account": "acct-u1", "family": "cursor", "group": "cursor", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}},
            {"lane": "grok", "account": "acct-x1", "family": "xai", "group": "xai", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}},
            {"lane": "codex", "account": "acct-o1", "family": "openai", "group": "openai", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}},
            {"lane": "claude", "account": "acct-c1", "family": "anthropic", "group": "anthropic", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}},
        ],
        "key_allow": [],
    }
    return config, snapshot


def _normal_node(
    node_type: str,
    *,
    stage: str = "build",
    risk: str = "normal",
    **extra,
) -> dict:
    node = {
        "id": f"n-{node_type}",
        "type": node_type,
        "repo": REPO_KEY,
        "stage": stage,
        "risk": risk,
        "data_level": "normal",
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
    }
    node.update(extra)
    return node


def _writer_fact(family: str) -> dict:
    return {
        "actual_family": family,
        "verified": True,
        "verified_by": "ledger",
        "status": "verified",
    }


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "note.txt").write_text("base\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Synthetic Rules\nFollow task scope.\n", encoding="utf-8")
    env = _git_env(repo_dir.parent)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()


class DeniedPlacementsRoutingTests(unittest.TestCase):
    """Acceptances A, B, C, E, F, G."""

    def test_a_two_denied_placements_never_routed_across_tasks_and_writer_families(self) -> None:
        # Negative control: without denied_placements, example live config routes writer, review, and plan
        # onto remote-a / agy_cloud.
        ctrl_cfg, snap = _example_live_config()
        ctrl_writer_small = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), ctrl_cfg, snap, NOW_ISO)
        self.assertEqual(ctrl_writer_small.get("placement"), "remote-a")
        ctrl_writer_large = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=400), ctrl_cfg, snap, NOW_ISO)
        self.assertEqual(ctrl_writer_large.get("placement"), "agy_cloud")
        ctrl_plan = route.route(_normal_node("diagnose"), ctrl_cfg, snap, NOW_ISO)
        self.assertEqual(ctrl_plan.get("placement"), "remote-a")
        ctrl_rev = route.route(
            _normal_node("review", stage="review", risk="high", writer=_writer_fact("google")),
            ctrl_cfg, snap, NOW_ISO,
        )
        self.assertEqual(ctrl_rev.get("placement"), "remote-a")

        # Case 1: deny remote-a and agy_cloud (the two paired-host placements).
        denied_pair = ["remote-a", "agy_cloud"]
        cfg, snap = _example_live_config(main_entry={"local_only": False, "repo_class": "normal", "denied_placements": denied_pair})

        # Writer over every writer family choice.
        for excluded_fams in ((), ("google",), ("google", "cursor"), ("google", "cursor", "xai")):
            with self.subTest(kind="implement", excluded=excluded_fams):
                node = _normal_node("implement", owned_files=["src/a.py"], est_lines=40,
                                    **({"excluded_writer_families": list(excluded_fams)} if excluded_fams else {}))
                res = route.route(node, cfg, snap, NOW_ISO)
                if res.get("placement") is not None:
                    self.assertNotIn(res["placement"], denied_pair, res)
                reasons = {row["reason"] for row in res.get("excluded") or ()}
                self.assertIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON, reasons)

        # Both blind seats (high-risk 2-seat + individual blind seats) and security seat for every writer family.
        other_remote_seen = set()
        for writer_family in ("google", "cursor", "xai", "openai", "anthropic"):
            with self.subTest(kind="blind_pair", writer_family=writer_family):
                node = _normal_node("review", stage="review", risk="high", writer=_writer_fact(writer_family))
                res = route.route(node, cfg, snap, NOW_ISO)
                self.assertIsNotNone(res.get("placement"), res)
                self.assertNotIn(res["placement"], denied_pair, res)
                second = res.get("second_reviewer")
                self.assertIsInstance(second, dict, res)
                self.assertNotIn(second["placement"], denied_pair, second)
                for pl in (res["placement"], second["placement"]):
                    if pl != "local":
                        other_remote_seen.add(pl)
                self.assertIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON,
                              {row["reason"] for row in res.get("excluded") or ()})

            for role in ("blind_primary", "blind_secondary", "security"):
                with self.subTest(kind=role, writer_family=writer_family):
                    node = _normal_node("review", stage="review", risk="high",
                                        review_role=role, writer=_writer_fact(writer_family))
                    res = route.route(node, cfg, snap, NOW_ISO, required_reviewer_families=1)
                    self.assertIsNotNone(res.get("placement"), res)
                    self.assertNotIn(res["placement"], denied_pair, res)
                    if res["placement"] != "local":
                        other_remote_seen.add(res["placement"])

        self.assertIn("claude_cloud", other_remote_seen, "other remote place claude_cloud must still be chosen")

        # Plan (diagnose + explicit plan) and check (vm_accept).
        for plan_type in ("diagnose", "plan"):
            with self.subTest(kind=plan_type):
                res = route.route(_normal_node(plan_type), cfg, snap, NOW_ISO)
                self.assertIsNotNone(res.get("placement"), res)
                self.assertNotIn(res["placement"], denied_pair, res)
                self.assertIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON,
                              {row["reason"] for row in res.get("excluded") or ()})

        vm_check = route.route(_normal_node("vm_accept"), cfg, snap, NOW_ISO)
        self.assertEqual(vm_check.get("placement"), "vm_pro")

        # Case 2: deny remote-a and vm_pro -> agy_cloud and claude_cloud are still chosen as remote places,
        # while vm_accept check on vm_pro is excluded with placement_denied_by_policy.
        denied_pair_2 = ["remote-a", "vm_pro"]
        cfg2, snap2 = _example_live_config(main_entry={"local_only": False, "repo_class": "normal", "denied_placements": denied_pair_2})
        w2 = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=400), cfg2, snap2, NOW_ISO)
        self.assertEqual(w2.get("placement"), "agy_cloud")
        r2 = route.route(_normal_node("review", stage="review", risk="high", writer=_writer_fact("xai")), cfg2, snap2, NOW_ISO)
        self.assertIn(r2.get("placement"), ("agy_cloud", "claude_cloud"))
        self.assertNotIn(r2["placement"], denied_pair_2)
        self.assertNotIn(r2["second_reviewer"]["placement"], denied_pair_2)
        p2 = route.route(_normal_node("plan"), cfg2, snap2, NOW_ISO)
        self.assertEqual(p2.get("placement"), "agy_cloud")
        chk2 = route.route(_normal_node("vm_accept"), cfg2, snap2, NOW_ISO)
        self.assertIsNone(chk2.get("placement"))
        self.assertIn({"cand": "instabox-vm", "reason": policy.PLACEMENT_DENIED_BY_POLICY_REASON}, chk2["excluded"])

    def test_b_wrong_values_count_as_local_only_and_legacy_union_applies(self) -> None:
        wrong_values = [
            ("string", "remote-a"),
            ("int", 123),
            ("bool_true", True),
            ("bool_false", False),
            ("none", None),
            ("dict", {"remote-a": True}),
            ("empty_list", []),
            ("duplicate", ["remote-a", "remote-a"]),
            ("duplicate_spaced", ["agy_cloud", "remote-a", "agy_cloud"]),
            ("unknown_name", ["remote-b"]),
            ("unknown_case", ["REMOTE-A"]),
            ("padded_name", [" remote-a "]),
            ("empty_name", [""]),
            ("local", ["local"]),
            ("local_with_valid", ["remote-a", "local"]),
            ("local_upper", ["LOCAL"]),
            ("int_item", [123]),
            ("none_item", [None]),
            ("bool_item", [True]),
            ("nested_list", [["remote-a"]]),
            ("over_16", [f"p{i}" for i in range(17)]),
        ]
        good_entry = {"local_only": False, "repo_class": "normal"}
        for side in ("workro", "legacy"):
            for label, bad_val in wrong_values:
                with self.subTest(side=side, case=label):
                    bad_entry = {"local_only": False, "repo_class": "normal", "denied_placements": bad_val}
                    main_e = bad_entry if side == "workro" else good_entry
                    leg_e = bad_entry if side == "legacy" else good_entry
                    cfg, snap = _example_live_config(main_entry=main_e, legacy_entry=leg_e)
                    merged = cfg["repo_policy"]
                    self.assertIsNotNone(merged)
                    decision = policy.classify_repo_policy(REPO_KEY, merged)
                    self.assertTrue(decision.ok, decision)
                    self.assertEqual(decision.policy_level, "local_only")
                    self.assertTrue(policy.local_only(_normal_node("implement"), merged, lanes_cfg=cfg["lanes"]))
                    routed = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg, snap, NOW_ISO)
                    self.assertEqual(routed.get("placement"), "local", routed)

        # Key in legacy file alone: merged policy keeps it and router denies it.
        cfg_leg_only, snap = _example_live_config(
            main_entry=good_entry,
            legacy_entry={"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]},
        )
        self.assertEqual(cfg_leg_only["repo_policy"]["repos"][REPO_KEY]["denied_placements"], ["agy_cloud"])
        res_leg = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg_leg_only, snap, NOW_ISO)
        self.assertNotEqual(res_leg.get("placement"), "agy_cloud")
        self.assertIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON, {r["reason"] for r in res_leg["excluded"]})

        # Key in both files with different names: union applies and merged policy keeps both.
        cfg_both, snap = _example_live_config(
            main_entry={"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]},
            legacy_entry={"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]},
        )
        self.assertEqual(cfg_both["repo_policy"]["repos"][REPO_KEY]["denied_placements"], ["agy_cloud", "remote-a"])
        self.assertEqual(policy.policy_denied_placements(REPO_KEY, cfg_both["repo_policy"]), frozenset({"remote-a", "agy_cloud"}))
        res_both = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg_both, snap, NOW_ISO)
        self.assertNotIn(res_both.get("placement"), ("remote-a", "agy_cloud"))
        rev_both = route.route(_normal_node("review", stage="review", risk="high", writer=_writer_fact("xai")), cfg_both, snap, NOW_ISO)
        self.assertNotIn(rev_both.get("placement"), ("remote-a", "agy_cloud"))
        self.assertNotIn(rev_both["second_reviewer"]["placement"], ("remote-a", "agy_cloud"))

        # Key never opens local_only or phi.
        cfg_lo, snap = _example_live_config(
            main_entry={"local_only": True, "repo_class": "normal", "denied_placements": ["remote-a"]},
            legacy_entry={"local_only": False, "repo_class": "normal"},
        )
        self.assertEqual(policy.classify_repo_policy(REPO_KEY, cfg_lo["repo_policy"]).policy_level, "local_only")
        res_lo = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg_lo, snap, NOW_ISO)
        self.assertEqual(res_lo.get("placement"), "local")

        cfg_phi, snap = _example_live_config(
            main_entry={"local_only": False, "repo_class": "phi", "denied_placements": ["remote-a"]},
            legacy_entry=good_entry,
        )
        dec_phi = policy.classify_repo_policy(REPO_KEY, cfg_phi["repo_policy"])
        self.assertEqual((dec_phi.ok, dec_phi.policy_level, dec_phi.reason), (False, "phi", policy.DATA_LEVEL_NO_MODEL_REASON))
        res_phi = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg_phi, snap, NOW_ISO)
        self.assertEqual(res_phi.get("reason"), policy.DATA_LEVEL_NO_MODEL_REASON)

    def test_c_pin_to_denied_place_refused_with_reason_and_no_wait(self) -> None:
        cfg, snap = _example_live_config(
            main_entry={"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a", "vm_pro"]},
        )
        # Also saturate remote-a load and plane caps to prove pin refusal is placement_denied_by_policy, never waitable.
        snap_loaded = copy.deepcopy(snap)
        snap_loaded["remote_load"] = {"state": "ok", "host": REMOTE_LOAD_HOST, "load_1m": 99.0, "taken_at": NOW_ISO}

        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-goplaces-c-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        (tmp / "lanes.json").write_text(json.dumps(cfg["lanes"]), encoding="utf-8")
        (tmp / "limits.json").write_text(json.dumps(cfg["limits"]), encoding="utf-8")
        (tmp / "routing.json").write_text(json.dumps(cfg["routing"]), encoding="utf-8")
        write_synthetic_repo_policy(tmp, REPO_KEY, entry={"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a", "vm_pro"]})

        for pin in ("remote-a", "host:remote-a", "lane:codex-remote", "codex@remote-a"):
            with self.subTest(pin=pin):
                res = route.route(
                    _normal_node("implement", owned_files=["src/a.py"], est_lines=40),
                    cfg, snap_loaded, NOW_ISO,
                    placement_constraint=pin,
                    inflight_by_plane={"remote": 99},
                )
                self.assertIsNone(res.get("placement"))
                self.assertEqual(res.get("reason"), policy.PLACEMENT_DENIED_BY_POLICY_REASON)
                self.assertTrue(res["excluded"])
                self.assertTrue(all(r["reason"] == policy.PLACEMENT_DENIED_BY_POLICY_REASON for r in res["excluded"]))
                self.assertFalse(rework_writer.capacity_exclusion_can_clear(res["excluded"], str(tmp)))

                # Preflight also refuses with placement_denied_by_policy.
                pre_err = route.preflight_lanes_config(tmp, repo=REPO_KEY, placement_constraint=pin, data_level="normal")
                self.assertIsNotNone(pre_err)
                self.assertTrue(pre_err.startswith(policy.PLACEMENT_DENIED_BY_POLICY_REASON), pre_err)

        # Pin through dispatch.route_after_dispatch_failures does not record a cap wait even if seats are full.
        sd = tmp / "state-pin"
        hist = ledger.Ledger(str(sd))
        hist.append({"type": "claim", "node": "n-pin", "attempt": 1, "fence": 1, "timestamp": 1.0})
        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(tmp)}, clear=False):
            out = dispatch.route_after_dispatch_failures(
                route.route,
                _normal_node("implement", id="n-pin", owned_files=["src/a.py"], est_lines=40),
                cfg, snap_loaded, NOW_ISO,
                events=hist.read_events(), fence=1, attempt=1, node_id="n-pin",
                placement_constraint="remote-a",
            )
        self.assertIsNone(out.get("placement"))
        self.assertEqual(out.get("reason"), policy.PLACEMENT_DENIED_BY_POLICY_REASON)
        self.assertFalse(any(ev.get("type") == "supervisor_message" for ev in hist.read_events()))

        # vm_accept pinned to denied vm_pro is also refused with placement_denied_by_policy.
        vm_pin = route.route(_normal_node("vm_accept"), cfg, snap, NOW_ISO, placement_constraint="vm_pro")
        self.assertIsNone(vm_pin.get("placement"))
        self.assertEqual(vm_pin.get("reason"), policy.PLACEMENT_DENIED_BY_POLICY_REASON)

    def test_e_all_remote_places_denied_routes_only_to_local(self) -> None:
        all_remote = sorted(policy.DENIABLE_PLACEMENTS)
        cfg, snap = _example_live_config(
            main_entry={"local_only": False, "repo_class": "normal", "denied_placements": all_remote},
        )
        w = route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=40), cfg, snap, NOW_ISO)
        self.assertEqual(w.get("placement"), "local", w)
        r = route.route(_normal_node("review", stage="review", risk="high", writer=_writer_fact("openai")), cfg, snap, NOW_ISO)
        self.assertEqual(r.get("placement"), "local", r)
        self.assertEqual(r["second_reviewer"]["placement"], "local", r)
        p = route.route(_normal_node("diagnose"), cfg, snap, NOW_ISO)
        self.assertEqual(p.get("placement"), "local", p)
        self.assertIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON, {row["reason"] for row in w["excluded"]})

    def test_f_digest_and_version_checks_work_with_denied_placements(self) -> None:
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-goplaces-f-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        legacy_doc = {"repos": {REPO_KEY: {"local_only": False, "repo_class": "normal"}}}
        (tmp / "legacy.json").write_text(json.dumps(legacy_doc), encoding="utf-8")

        # Valid version=1 and version=2 with denied_placements.
        for ver in (1, 2):
            doc = _signed_policy(
                {REPO_KEY: {"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]}},
                version=ver,
                legacy_policy_path="legacy.json",
            )
            (tmp / "repo-policy.json").write_text(json.dumps(doc), encoding="utf-8")
            merged, reason, _ = policy.load_repo_policy_checked(config_dir=tmp)
            self.assertIsNone(reason)
            self.assertEqual(merged["repos"][REPO_KEY]["denied_placements"], ["remote-a"])

        # Tampering with denied_placements without updating sha256 fails digest check.
        tampered = _signed_policy(
            {REPO_KEY: {"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]}},
            legacy_policy_path="legacy.json",
        )
        tampered["repos"][REPO_KEY]["denied_placements"] = ["agy_cloud"]
        (tmp / "repo-policy.json").write_text(json.dumps(tampered), encoding="utf-8")
        self.assertIsNone(policy.load_repo_policy(config_dir=tmp))
        merged, reason, _ = policy.load_repo_policy_checked(config_dir=tmp)
        self.assertIsNone(merged)
        self.assertEqual(reason, policy.POLICY_DIGEST_INVALID_REASON)

        # Invalid versions fail with policy unreadable even when sha256 matches.
        for bad_ver in (0, -1, True, "1", None):
            with self.subTest(version=bad_ver):
                bad_doc = _signed_policy(
                    {REPO_KEY: {"local_only": False, "repo_class": "normal", "denied_placements": ["remote-a"]}},
                    version=bad_ver,
                    legacy_policy_path="legacy.json",
                )
                (tmp / "repo-policy.json").write_text(json.dumps(bad_doc), encoding="utf-8")
                self.assertIsNone(policy.load_repo_policy(config_dir=tmp))
                merged, reason, _ = policy.load_repo_policy_checked(config_dir=tmp)
                self.assertIsNone(merged)
                self.assertEqual(reason, policy.POLICY_UNREADABLE_REASON)

    def test_g_without_key_replay_fixtures_unchanged(self) -> None:
        expected = {
            ("R1", "n-replay-r1"): ("local", None),
            ("R2", "n-replay-r2"): ("local", None),
            ("S1", "n-replay-s1"): ("local", None),
            ("S2", "n-replay-s2-phi"): (None, "no_legal_candidate"),
            ("S2", "n-replay-s2-review"): (None, "backpressure"),
        }
        for name in ("R1", "R2", "S1", "S2"):
            fx = load_replay_fixture(name)
            nodes = list(fx["nodes"].values()) if "nodes" in fx else [fx["node"]]
            for node in nodes:
                with self.subTest(fixture=name, node=node.get("id")):
                    res = route.route(node, fx["config"], fx["snapshot"], fx["now"])
                    self.assertEqual((res.get("placement"), res.get("reason")), expected[(name, node["id"])], res)
                    self.assertNotIn(policy.PLACEMENT_DENIED_BY_POLICY_REASON,
                                     {row["reason"] for row in res.get("excluded") or ()})


def _host(*placements: str) -> dict:
    return {"placements": list(placements), "max_total": 4, "max_heavy": 2}


class DeniedHostTests(unittest.TestCase):
    """One denied placement of a machine denies the other placements of that machine."""

    DENIED = policy.PLACEMENT_DENIED_BY_POLICY_REASON

    def _config(self, denied: list | None, hosts: object = policy.HOSTS_ABSENT) -> tuple[dict, dict]:
        entry = {"local_only": False, "repo_class": "normal", **({"denied_placements": denied} if denied else {})}
        cfg, snap = _example_live_config(main_entry=entry)
        if hosts is not policy.HOSTS_ABSENT:
            cfg["limits"]["hosts"] = hosts
        return cfg, snap

    def _implement(self, cfg: dict, snap: dict, *, est_lines: int = 400, **kwargs) -> dict:
        # 400 lines: agy_cloud is the first choice when nothing denies it.
        return route.route(_normal_node("implement", owned_files=["src/a.py"], est_lines=est_lines), cfg, snap, NOW_ISO, **kwargs)

    def _review(self, cfg: dict, snap: dict) -> dict:
        node = _normal_node("review", stage="review", review_role="blind_primary", writer=_writer_fact("openai"))
        return route.route(node, cfg, snap, NOW_ISO, required_reviewer_families=1)

    def _config_dir(self, cfg: dict, denied: list | None) -> Path:
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-denied-host-")))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for name in ("lanes", "limits", "routing"):
            (tmp / f"{name}.json").write_text(json.dumps(cfg[name]), encoding="utf-8")
        entry = {"local_only": False, "repo_class": "normal", **({"denied_placements": denied} if denied else {})}
        write_synthetic_repo_policy(tmp, REPO_KEY, entry=entry)
        return tmp

    def test_rule(self) -> None:
        hosts = {"m1": _host("remote-a", "agy_cloud", "local"), "m2": _host("vm_pro", "vm_free")}
        rule = policy.deny_whole_hosts
        self.assertEqual(rule({"remote-a"}, hosts), {"remote-a", "agy_cloud"})
        self.assertEqual(rule({"remote-a", "vm_free"}, hosts), {"remote-a", "agy_cloud", "vm_pro", "vm_free"})
        self.assertEqual(rule({"claude_cloud"}, hosts), {"claude_cloud"})
        self.assertEqual(rule({"remote-a"}), {"remote-a"})
        self.assertEqual(rule({"remote-a"}, {}), {"remote-a"})
        for wrong in (None, [], "m1", {"m1": ["remote-a"]}, {"m1": {"placements": ["remote-a"]}},
                      {"m1": _host("remote-a"), "m2": _host("remote-a")}):
            with self.subTest(wrong=wrong):
                self.assertEqual(rule(set(), wrong), frozenset())
                everything = rule({"remote-a"}, wrong)
                self.assertTrue(everything)
                self.assertNotIn("local", everything)
                for placement in ("remote-a", "agy_cloud", "a-placement-of-no-list"):
                    self.assertIn(placement, everything)

    def test_implement_and_review_skip_the_machine_and_choose_elsewhere(self) -> None:
        hosts = {"m1": _host("remote-a", "agy_cloud")}
        cfg, snap = self._config(["remote-a"])
        self.assertEqual(self._implement(cfg, snap).get("placement"), "agy_cloud", "without a map only the name is denied")
        self.assertEqual(self._review(cfg, snap).get("placement"), "agy_cloud", "without a map only the name is denied")

        cfg, snap = self._config(["remote-a"], hosts)
        for lane in cfg["lanes"]["lanes"]:
            if lane["id"] == "grok-vm":
                lane["placement"] = "vm_free"
        written, reviewed = self._implement(cfg, snap, est_lines=60), self._review(cfg, snap)
        self.assertEqual(written.get("placement"), "vm_free", written)
        self.assertEqual(reviewed.get("placement"), "claude_cloud", reviewed)
        for res in (written, reviewed):
            self.assertIn({"cand": "agy-cloud/gemini-4-neon", "reason": self.DENIED}, res["excluded"])

    def test_vm_accept_skips_the_machine(self) -> None:
        node = _normal_node("vm_accept")
        cfg, snap = self._config(["vm_free"], {"m1": _host("vm_pro", "vm_free")})
        res = route.route(node, cfg, snap, NOW_ISO)
        self.assertIsNone(res.get("placement"), res)
        self.assertIn({"cand": "instabox-vm", "reason": self.DENIED}, res["excluded"])
        pinned = route.route(node, cfg, snap, NOW_ISO, placement_constraint="vm_pro")
        self.assertEqual(pinned.get("reason"), self.DENIED, pinned)
        for hosts in (policy.HOSTS_ABSENT, {"m1": _host("vm_free", "remote-a"), "m2": _host("vm_pro")}):
            cfg, snap = self._config(["vm_free"], hosts)
            self.assertEqual(route.route(node, cfg, snap, NOW_ISO).get("placement"), "vm_pro")

    def test_local_stays_when_its_machine_holds_a_denied_placement(self) -> None:
        cfg, snap = self._config(["remote-a"], {"m1": _host("local", "remote-a", "agy_cloud", "claude_cloud")})
        for res in (self._implement(cfg, snap), self._review(cfg, snap),
                    self._implement(cfg, snap, placement_constraint="local")):
            self.assertEqual(res.get("placement"), "local", res)

    def test_map_of_a_wrong_form(self) -> None:
        for wrong in (None, [], {"m1": {"placements": ["remote-a"]}}):
            with self.subTest(wrong=wrong):
                cfg, snap = self._config(["vm_free"], wrong)
                self.assertEqual(self._implement(cfg, snap).get("placement"), "local")
                self.assertEqual(self._review(cfg, snap).get("placement"), "local")
                self.assertIsNone(route.route(_normal_node("vm_accept"), cfg, snap, NOW_ISO).get("placement"))
                tmp = self._config_dir(cfg, ["vm_free"])
                err = route.preflight_lanes_config(tmp, repo=REPO_KEY, placement_constraint="agy_cloud")
                self.assertTrue((err or "").startswith(self.DENIED), err)

                cfg, snap = self._config(None, wrong)
                self.assertEqual(self._implement(cfg, snap).get("placement"), "agy_cloud")
                self.assertEqual(route.route(_normal_node("vm_accept"), cfg, snap, NOW_ISO).get("placement"), "vm_pro")
                err = route.preflight_lanes_config(self._config_dir(cfg, None), repo=REPO_KEY, placement_constraint="agy_cloud")
                self.assertFalse((err or "").startswith(self.DENIED), err)

    def test_constraints_and_preflight_refuse_the_other_placement(self) -> None:
        hosts = {"m1": _host("remote-a", "agy_cloud")}
        cfg, snap = self._config(["remote-a"], hosts)
        tmp = self._config_dir(cfg, ["remote-a"])
        for pin in ("agy_cloud", "host:agy_cloud", "lane:agy-cloud"):
            with self.subTest(pin=pin):
                res = self._implement(cfg, snap, placement_constraint=pin)
                self.assertEqual((res.get("placement"), res.get("reason")), (None, self.DENIED), res)
                err = route.preflight_lanes_config(tmp, repo=REPO_KEY, placement_constraint=pin)
                self.assertTrue((err or "").startswith(self.DENIED), err)

        staged = copy.deepcopy(cfg)
        for stage in staged["lanes"]["stages"]:
            if stage["name"] == "build":
                stage["placement_constraint"] = "host:agy_cloud"
        self.assertEqual(self._implement(staged, snap).get("reason"), self.DENIED)

        (tmp / "limits.json").write_text("{", encoding="utf-8")
        err = route.preflight_lanes_config(tmp, repo=REPO_KEY, placement_constraint="agy_cloud")
        self.assertTrue((err or "").startswith(self.DENIED), err)
        (tmp / "limits.json").unlink()
        err = route.preflight_lanes_config(tmp, repo=REPO_KEY, placement_constraint="agy_cloud")
        self.assertFalse((err or "").startswith(self.DENIED), err)

    def test_preflight_without_a_constraint_refuses_when_every_rated_lane_is_on_the_machine(self) -> None:
        for hosts, refused in ((policy.HOSTS_ABSENT, False), ({"m1": _host("remote-a", "agy_cloud")}, True)):
            with self.subTest(refused=refused):
                cfg, _snap = self._config(["remote-a"], hosts)
                cfg["lanes"]["lanes"] = [lane for lane in cfg["lanes"]["lanes"] if lane["id"] == "agy-cloud"]
                cfg["routing"]["ratings"] = [r for r in cfg["routing"]["ratings"] if r["agent"] == "agy"]
                err = route.preflight_lanes_config(self._config_dir(cfg, ["remote-a"]), repo=REPO_KEY)
                self.assertEqual((err or "").startswith(self.DENIED), refused, err)


class DeniedPlacementsDispatchTests(unittest.TestCase):
    """Acceptance D: dispatch re-checks current policy before send and again under the ledger lock."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-goplaces-d-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.stub_bin = self.tmp / "bin"
        self.stub_bin.mkdir()
        ssh_stub = self.stub_bin / "ssh"
        ssh_stub.write_text(SSH_STUB, encoding="utf-8")
        ssh_stub.chmod(ssh_stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.launch_log = self.tmp / "launch.log"
        self.fake_launch = self.tmp / "fake_launch.sh"
        self.fake_launch.write_text(
            "#!/bin/sh\n"
            f'echo "LAUNCHED" >> "{self.launch_log}"\n'
            'task=""\n'
            'prev=""\n'
            'for arg in "$@"; do\n'
            '  if [ "$prev" = "--task" ]; then task="$arg"; prev=""; continue; fi\n'
            '  if [ "$arg" = "--task" ]; then prev="--task"; fi\n'
            'done\n'
            'printf "terminal=term_00000000-0000-4000-8000-000000000001 branch=workro/%s\\n" "$task"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        self.fake_launch.chmod(self.fake_launch.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                 "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai",
                 "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
            ],
            "groups": {"openai": ["openai"]},
            "group_members": {"openai": ["acct-a1"]},
        }
        lanes = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud",
                 "priority": 0, "key": "direct", "status": "live", "entry": str(self.fake_launch),
                 "submit_point": "remote_dispatch_invoked", "reject_codes": [17], "probe": "fixture", "source": "plan"},
                {"id": "instabox-vm", "agent": "vm", "account_lane": "instabox", "placement": "vm_pro",
                 "priority": 0, "key": "none", "status": "live", "entry": str(self.fake_launch),
                 "submit_point": "lease acquired", "reject_codes": [2], "probe": "fixture", "source": "plan"},
            ],
        }
        limits = {
            "freshness_s": {"value": 600, "source": "fixture"},
            "placement_exec_host": {"value": dict(DEFAULT_PLACEMENT_EXEC_HOST), "source": "fixture"},
            "local_workers": {"value": [4, 4], "source": "fixture"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 4}},
            "external_procs": {"value": 9999, "source": "fixture"},
        }
        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "remote_dispatch": {
                "script": str(self.fake_launch),
                "host": "synth-host",
                "worktree": f"id:wt-1::{self.repo_dir}",
                "where": "cloud",
                "wait_timeout_s": 60,
            },
        }
        readings_map = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
        for name, doc in (
            ("routing.json", routing),
            ("lanes.json", lanes),
            ("limits.json", limits),
            ("readings-map.json", readings_map),
            ("local-exec.json", local_exec),
        ):
            (self.cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)

    def _seed_routed_node(
        self,
        tag: str,
        *,
        kind: str = "implement",
        placement: str = "agy_cloud",
        lane: str = "agy-cloud-codex",
        repo: str = REPO_KEY,
        state_dir: Path | None = None,
    ) -> tuple[ledger.Ledger, str, Path]:
        sd = state_dir or self.tmp / f"state-{tag}"
        node_id = f"node-{tag}"
        ho: dict = {
            "item_ref": node_id,
            "repo": repo,
            "acceptance": ["true"],
            "handed_at": NOW_ISO,
            "kind": kind,
            "data_level": "normal",
            "risk_tier": "small",
            "base_sha": self.base_sha,
        }
        if kind == "implement":
            ho["owned_files"] = ["note.txt"]
            ho["source"] = {"plan_sha256": "a" * 64, "approval": f"workro-run:{tag}"}
        ho_file = self.tmp / f"{node_id}-ho.json"
        ho_file.write_text(json.dumps(ho), encoding="utf-8")
        with patch.dict(os.environ, self._env(), clear=False), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--state-dir", str(sd), "intake-handover", str(ho_file)]), 0)
            self.assertEqual(cli.main(["--state-dir", str(sd), "plan", node_id]), 0)
            self.assertEqual(cli.main(["--state-dir", str(sd), "next"]), 0)
        hist = ledger.Ledger(str(sd))
        claim = next(ev for ev in hist.read_events() if ev["type"] == "claim" and ev["node"] == node_id)
        route_ev: dict = {
            "type": "route", "node": node_id, "timestamp": 1_700_000_000.0,
            "attempt": claim["attempt"], "fence": claim["fence"], "reason": "routed", "single_legal_candidate": False,
            "placement": placement, "lane": lane,
            "agent": "vm" if kind == "vm_accept" else "codex",
        }
        if kind != "vm_accept":
            route_ev.update({"model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai"})
        hist.append(route_ev)
        spec_file = ho_file if kind == "vm_accept" else (self.tmp / f"{node_id}-spec.txt")
        if kind != "vm_accept":
            spec_file.write_text("Synthetic dispatch spec\n", encoding="utf-8")
        return hist, node_id, spec_file

    def _env(self) -> dict[str, str]:
        return {
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "HOME": str(self.tmp),
            "PATH": f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }

    def _run_dispatch(self, hist: ledger.Ledger, node_id: str, spec_file: Path) -> tuple[int, dict]:
        with patch.dict(os.environ, self._env(), clear=False):
            return dispatch.dispatch_node(
                ledger=hist,
                node_id=node_id,
                spec_file=str(spec_file),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
                now=1_700_000_010.0,
            )

    def test_d_policy_denies_after_route_and_between_checks_refuses_without_submit_or_launch(self) -> None:
        # Control (negative sample): when agy_cloud is NOT denied, dispatch reaches launch script.
        hist_ctrl, nid_ctrl, spec_ctrl = self._seed_routed_node("ctrl")
        self.launch_log.unlink(missing_ok=True)
        rc_c, out_c = self._run_dispatch(hist_ctrl, nid_ctrl, spec_ctrl)
        self.assertEqual((rc_c, out_c["dispatched"]), (0, True), out_c)
        self.assertTrue(self.launch_log.exists(), "control dispatch must invoke launch script")

        # D1: route to agy_cloud, then policy denies agy_cloud, then dispatch -> refused before submit/launch.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        hist1, nid1, spec1 = self._seed_routed_node("d1")
        write_synthetic_repo_policy(
            self.cfg_dir, REPO_KEY,
            entry={"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]},
        )
        self.launch_log.unlink(missing_ok=True)
        rc1, out1 = self._run_dispatch(hist1, nid1, spec1)
        self.assertEqual((rc1, out1["dispatched"], out1["reason"]), (1, False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        self.assertEqual([ev for ev in hist1.read_events() if ev.get("type") == "submit"], [])
        self.assertFalse(self.launch_log.exists())

        # D2: change comes between the first check and the check under the ledger lock -> refused, no submit/launch.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        hist2, nid2, spec2 = self._seed_routed_node("d2")
        self.launch_log.unlink(missing_ok=True)
        real_load_checked = policy.load_repo_policy_checked
        policy_checks = [0]

        def flip_after_first_check(*args, **kwargs):
            policy_checks[0] += 1
            result = real_load_checked(*args, **kwargs)
            if policy_checks[0] == 1:
                write_synthetic_repo_policy(
                    self.cfg_dir, REPO_KEY,
                    entry={"local_only": False, "repo_class": "normal", "denied_placements": ["agy_cloud"]},
                )
            return result

        with patch.object(policy, "load_repo_policy_checked", side_effect=flip_after_first_check):
            rc2, out2 = self._run_dispatch(hist2, nid2, spec2)
        self.assertEqual(policy_checks[0], 2, "must pass first check and refuse in second check under ledger lock")
        self.assertEqual((rc2, out2["dispatched"], out2["reason"]), (1, False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        self.assertEqual([ev for ev in hist2.read_events() if ev.get("type") == "submit"], [])
        self.assertFalse(self.launch_log.exists())

        # D3: unreadable policy after route still refuses as today.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        hist3, nid3, spec3 = self._seed_routed_node("d3")
        (self.cfg_dir / "repo-policy.json").write_text("{corrupt", encoding="utf-8")
        self.launch_log.unlink(missing_ok=True)
        rc3, out3 = self._run_dispatch(hist3, nid3, spec3)
        self.assertEqual((rc3, out3["dispatched"], out3["reason"]), (1, False, policy.POLICY_UNREADABLE_REASON))
        self.assertEqual([ev for ev in hist3.read_events() if ev.get("type") == "submit"], [])
        self.assertFalse(self.launch_log.exists())

        # D4: vm_accept routed to vm_pro, then policy denies vm_pro -> refused without submit or VM call.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        hist4, nid4, spec4 = self._seed_routed_node("d4", kind="vm_accept", placement="vm_pro", lane="instabox-vm")
        write_synthetic_repo_policy(
            self.cfg_dir, REPO_KEY,
            entry={"local_only": False, "repo_class": "normal", "denied_placements": ["vm_pro"]},
        )
        (self.cfg_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json", "vm_lease_entry": str(self.fake_launch)}),
            encoding="utf-8",
        )
        self.launch_log.unlink(missing_ok=True)
        rc4, out4 = self._run_dispatch(hist4, nid4, spec4)
        self.assertEqual((rc4, out4["dispatched"], out4["reason"]), (1, False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        self.assertEqual([ev for ev in hist4.read_events() if ev.get("type") == "submit"], [])
        self.assertFalse(self.launch_log.exists())

    def test_vm_policy_changes_after_first_check_before_acquire(self) -> None:
        hist, node_id, spec = self._seed_routed_node(
            "vm-change", kind="vm_accept", placement="vm_pro", lane="instabox-vm",
        )
        (self.cfg_dir / "config.json").write_text(
            json.dumps({"vm_lease_entry": str(self.fake_launch)}), encoding="utf-8",
        )
        original_events = hist.read_events()
        load_policy = route.load_repo_policy

        def change_after_read(*args, **kwargs):
            current = load_policy(*args, **kwargs)
            if read_policy.call_count == 1:
                write_synthetic_repo_policy(
                    self.cfg_dir, REPO_KEY,
                    entry={"local_only": False, "repo_class": "normal", "denied_placements": ["vm_pro"]},
                )
            else:
                self.assertGreater(hist._lock_depth, 0, "recheck must hold the ledger lock")
            return current

        with patch.object(route, "load_repo_policy", side_effect=change_after_read) as read_policy:
            rc, out = self._run_dispatch(hist, node_id, spec)

        self.assertEqual((rc, out["dispatched"], out["reason"]), (1, False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        self.assertFalse(self.launch_log.exists())
        self.assertEqual(hist.read_events(), original_events)

    def _set_hosts(self, hosts: object) -> None:
        path = self.cfg_dir / "limits.json"
        limits = json.loads(path.read_text(encoding="utf-8"))
        limits.pop("hosts", None)
        if hosts is not policy.HOSTS_ABSENT:
            limits["hosts"] = hosts
        path.write_text(json.dumps(limits), encoding="utf-8")

    def _deny(self, *placements: str) -> None:
        entry = {"local_only": False, "repo_class": "normal", **({"denied_placements": list(placements)} if placements else {})}
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry=entry)

    def _dispatch_fresh(self, tag: str, change=lambda: None, *, during: tuple | None = None, **seed) -> tuple:
        """Dispatch a new node; ``change`` runs after the route, or after the first policy read of ``during``."""
        self.launch_log.unlink(missing_ok=True)
        hist, node_id, spec = self._seed_routed_node(tag, **seed)
        if during is None:
            change()
            return hist, *self._run_dispatch(hist, node_id, spec), 0
        real = getattr(*during)

        def change_after_first_read(*args, **kwargs):
            result = real(*args, **kwargs)
            if read.call_count == 1:
                change()
            return result

        with patch.object(*during, side_effect=change_after_first_read) as read:
            rc, out = self._run_dispatch(hist, node_id, spec)
        return hist, rc, out, read.call_count

    def _assert_refused(self, hist: ledger.Ledger, rc: int, out: dict) -> None:
        self.assertEqual((rc, out["dispatched"], out["reason"]), (1, False, policy.PLACEMENT_DENIED_BY_POLICY_REASON), out)
        self.assertEqual([ev for ev in hist.read_events() if ev.get("type") == "submit"], [])
        self.assertFalse(self.launch_log.exists())

    def test_other_placement_of_the_machine_denied_after_route_is_refused(self) -> None:
        self._set_hosts({"m1": _host("agy_cloud", "remote-a")})
        hist, rc, out, _ = self._dispatch_fresh("host-before", lambda: self._deny("remote-a"))
        self._assert_refused(hist, rc, out)

        self._deny()
        hist, rc, out, reads = self._dispatch_fresh(
            "host-between", lambda: self._deny("remote-a"), during=(policy, "load_repo_policy_checked"))
        self.assertEqual(reads, 2, "must pass the first check and refuse in the check under the ledger lock")
        self._assert_refused(hist, rc, out)

    def test_other_machine_or_no_map_still_launches(self) -> None:
        for tag, hosts in (("apart", {"m1": _host("agy_cloud"), "m2": _host("remote-a")}), ("no-map", policy.HOSTS_ABSENT)):
            with self.subTest(tag=tag):
                self._set_hosts(hosts)
                self._deny()
                _, rc, out, _ = self._dispatch_fresh(tag, lambda: self._deny("remote-a"))
                self.assertEqual((rc, out["dispatched"]), (0, True), out)
                self.assertTrue(self.launch_log.exists())

    def test_wrong_map_or_unreadable_limits_refuses_only_a_repo_that_denies(self) -> None:
        # Limits change during the first policy read: the checks before it need limits.json themselves.
        limits_file = self.cfg_dir / "limits.json"
        good = limits_file.read_text(encoding="utf-8")
        for tag, change in (("wrong-map", lambda: self._set_hosts([])),
                            ("corrupt", lambda: limits_file.write_text("{", encoding="utf-8")),
                            ("missing", limits_file.unlink)):
            for during, seed in (((policy, "load_repo_policy_checked"), {}),
                                 ((route, "load_repo_policy"), self.VM_SEED)):
                with self.subTest(tag=tag, seed=seed):
                    limits_file.write_text(good, encoding="utf-8")
                    self._vm_entry()
                    self._deny("remote-a")
                    hist, rc, out, reads = self._dispatch_fresh(f"{tag}-{len(seed)}", change, during=during, **seed)
                    self.assertEqual(reads, 1)
                    self._assert_refused(hist, rc, out)
            with self.subTest(tag=tag, denied=None):
                limits_file.write_text(good, encoding="utf-8")
                self._deny()
                _, _, out, _ = self._dispatch_fresh(f"{tag}-free", change, during=(policy, "load_repo_policy_checked"))
                self.assertNotEqual(out.get("reason"), policy.PLACEMENT_DENIED_BY_POLICY_REASON, out)

    VM_SEED = {"kind": "vm_accept", "placement": "vm_pro", "lane": "instabox-vm"}

    def _vm_entry(self) -> None:
        (self.cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(self.fake_launch)}), encoding="utf-8")

    def test_vm_accept_other_placement_of_the_machine_denied_after_route_is_refused(self) -> None:
        self._vm_entry()
        self._set_hosts({"m1": _host("vm_pro", "remote-a")})
        hist, rc, out, _ = self._dispatch_fresh("vm-before", lambda: self._deny("remote-a"), **self.VM_SEED)
        self._assert_refused(hist, rc, out)

        self._deny()
        hist, rc, out, reads = self._dispatch_fresh(
            "vm-between", lambda: self._deny("remote-a"), during=(route, "load_repo_policy"), **self.VM_SEED)
        self.assertEqual(reads, 2)
        self._assert_refused(hist, rc, out)

        self._set_hosts({"m1": _host("vm_pro"), "m2": _host("remote-a")})
        self._deny()
        _, _, out, _ = self._dispatch_fresh("vm-apart", lambda: self._deny("remote-a"), **self.VM_SEED)
        self.assertNotEqual(out.get("reason"), policy.PLACEMENT_DENIED_BY_POLICY_REASON, out)
        self.assertTrue(self.launch_log.exists(), out)

    def test_vm_host_denial_during_acquire_keeps_trial_lane_open_for_another_repo(self) -> None:
        self._vm_entry()
        self._set_hosts({"m1": _host("vm_pro", "remote-a")})
        other_repo = "org-goplaces/second-repo"
        allowed = {"local_only": False, "repo_class": "normal"}
        extra_repos = {other_repo: allowed}
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, extra_repos=extra_repos)
        local_exec = self.cfg_dir / "local-exec.json"
        config = json.loads(local_exec.read_text(encoding="utf-8"))
        config["repos"][other_repo] = str(self.repo_dir)
        local_exec.write_text(json.dumps(config), encoding="utf-8")

        state = self.tmp / "shared-state"
        hist, first, first_spec = self._seed_routed_node("first", state_dir=state, **self.VM_SEED)
        _, second, second_spec = self._seed_routed_node("second", repo=other_repo, state_dir=state, **self.VM_SEED)
        (state / "lane-activation.json").write_text(
            json.dumps({"enabled": {self.VM_SEED["lane"]: 1_700_000_000.0}}), encoding="utf-8")

        calls = []
        result = {"sha": self.base_sha, "results": [{"exit_code": 0, "duration_ms": 1, "output_tail": ""}]}
        responses = {
            "acquire": {"status": "leased", "handle": "synthetic-lease"},
            "run": {"status": "exited", "exit_code": 0, "stdout": json.dumps(result)},
            "release": {"status": "released"},
        }

        def provider(argv, *_args):
            calls.append(argv[1])
            if calls == ["acquire"]:
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, extra_repos=extra_repos,
                                            entry=dict(allowed, denied_placements=["remote-a"]))
            return 0, json.dumps(responses[argv[1]]).encode(), None

        with patch.object(dispatch.vm_adapter, "_run_capped_detail", side_effect=provider):
            rc, out = self._run_dispatch(hist, first, first_spec)
            self._assert_refused(hist, rc, out)
            self.assertEqual(calls, ["acquire", "release"])
            self.assertEqual(out["receipt"]["status"], "submit_not_started")
            self.assertEqual(out["receipt"]["reason"], f"lane_paused:{policy.PLACEMENT_DENIED_BY_POLICY_REASON}")
            events = hist.read_events()
            self.assertIn(out["receipt"], events)
            self.assertFalse(dispatch.unresolved_write_ahead(events, first))

            rc, out = self._run_dispatch(hist, second, second_spec)
            self.assertEqual((rc, out["dispatched"], out.get("status")), (0, True, "completed"), out)
            self.assertEqual(calls, ["acquire", "release", "acquire", "run", "release"])


if __name__ == "__main__":
    unittest.main()
