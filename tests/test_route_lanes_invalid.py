"""Unit tests for inactive lane null fields and invalid lanes config reporting."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests.test_route_scenarios import (
    FAM_A,
    FAM_B,
    NOW,
    _build_env,
    _make_account,
    _make_lane,
    _make_node,
    _make_rating,
    _repo_policy,
)
from tests import test_workro_run as _workro_run_mod
from workro import ledger as ledger_mod
from workro import policy as policy_mod
from workro import schema
from workro.route import (
    may_egress,
    parse_accounts,
    parse_node_egress,
    parse_repo_policy,
    parse_stage_register,
    preflight_lanes_config,
    route,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"


def _inactive_null_lane(lane_id, *, status, agent="agent-a", placement="local", priority=0, include_probe=True):
    lane = {
        "id": lane_id,
        "agent": agent,
        "account_lane": agent,
        "placement": placement,
        "priority": priority,
        "key": "none",
        "status": status,
        "entry": None,
        "submit_point": None,
        "reject_codes": None,
        "source": "synth-source",
    }
    if include_probe:
        lane["probe"] = None
    return lane


class InactiveLaneNullFieldsTests(unittest.TestCase):
    """Lanes with status forbidden or stopped may carry null entry/submit_point/reject_codes/probe."""

    def test_committed_lanes_example_validates_and_allows_remote_egress(self):
        lanes_doc = json.loads((CONFIG_DIR / "lanes.json").read_text(encoding="utf-8"))
        self.assertTrue(schema.validate(lanes_doc, schema.LANES))
        self.assertTrue(schema.validate(lanes_doc, schema.STAGE_CONFIG))

        for lane in lanes_doc["lanes"]:
            if lane["id"] == "agy-remote":
                lane["status"] = "live"
                lane["key"] = "direct"
            elif lane["id"] == "claude-cloud":
                lane["entry"] = None
                lane["submit_point"] = None
                lane["reject_codes"] = None
                lane["probe"] = None

        ratings = [_make_rating("rate-agy", agent="agy", family=FAM_A, group="grp-a", priority=0)]
        accounts = [_make_account("acct-agy", lane="agy", family=FAM_A, group="grp-a", windows={"5h": 80, "7d": 80})]
        config, snapshot = _build_env(
            ratings,
            lanes_doc["lanes"],
            accounts,
            stages=lanes_doc["stages"],
        )
        node = _make_node(stage="build")

        self.assertIsNotNone(parse_stage_register(config["lanes"]))
        self.assertIsNotNone(parse_node_egress(node, config["lanes"]))
        self.assertTrue(
            may_egress(
                parse_node_egress(node, config["lanes"]),
                parse_repo_policy(config["repo_policy"]),
                parse_stage_register(config["lanes"]),
            )
        )
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res["lane_id"], res["placement"]), ("agy-remote", "remote-a"))

    def test_forbidden_and_stopped_null_lanes_preserve_egress_and_are_never_selected(self):
        for status, expected_reason in (("forbidden", "lane_forbidden"), ("stopped", "lane_not_live")):
            for include_probe in (True, False):
                with self.subTest(status=status, include_probe=include_probe):
                    inactive_same = _inactive_null_lane(
                        f"lane-{status}-same",
                        status=status,
                        agent="agent-a",
                        placement="local",
                        priority=0,
                        include_probe=include_probe,
                    )
                    inactive_other = _inactive_null_lane(
                        f"lane-{status}-other",
                        status=status,
                        agent="agent-b",
                        placement="remote-x",
                        priority=0,
                        include_probe=include_probe,
                    )
                    lanes = [
                        inactive_same,
                        inactive_other,
                        _make_lane("lane-remote", agent="agent-a", placement="remote-x", priority=1),
                        _make_lane("lane-local", agent="agent-a", placement="local", priority=2),
                    ]
                    ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
                    accounts = [
                        _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90})
                    ]
                    config, snapshot = _build_env(ratings, lanes, accounts)
                    node = _make_node()

                    self.assertTrue(schema.validate(config["lanes"], schema.LANES))
                    self.assertIsNotNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"]))
                    self.assertTrue(
                        may_egress(
                            parse_node_egress(node, config["lanes"]),
                            parse_repo_policy(config["repo_policy"]),
                            parse_stage_register(config["lanes"]),
                        )
                    )

                    # Knock-out: failing schema.LANE on inactive_same/other turns lane-remote local_only.
                    res = route(node, config, snapshot, NOW, inflight_by_lane={"lane-local": 1})
                    self.assertEqual((res["lane_id"], res["placement"]), ("lane-remote", "remote-x"))
                    self.assertIn({"cand": f"lane-{status}-same/model-m1", "reason": expected_reason}, res["excluded"])

                    # When only the inactive null lane exists, it must never be selected.
                    only_cfg, only_snap = _build_env(ratings, [copy.deepcopy(inactive_same)], accounts)
                    refused = route(node, only_cfg, only_snap, NOW)
                    self.assertIsNone(refused["placement"])
                    self.assertEqual(refused["reason"], "no_legal_candidate")
                    self.assertEqual(
                        refused["excluded"],
                        [{"cand": f"lane-{status}-same/model-m1", "reason": expected_reason}],
                    )


class InvalidLanesConfigReportingTests(unittest.TestCase):
    """Any other lanes config invalidity fails closed with invalid_lanes_config, never local_only."""

    def _remote_and_local_env(self, extra_lanes):
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [
            _make_lane("lane-remote", agent="agent-a", placement="remote-x", priority=0),
            _make_lane("lane-local", agent="agent-a", placement="local", priority=1),
            *extra_lanes,
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90})
        ]
        return _build_env(ratings, lanes, accounts)

    def _assert_invalid_lanes_blocked(self, node, config, snapshot, expected_cand, *, expect_egress_false=True):
        if expect_egress_false:
            self.assertFalse(
                may_egress(
                    parse_node_egress(node, config["lanes"]),
                    parse_repo_policy(config["repo_policy"]),
                    parse_stage_register(config["lanes"]),
                )
            )
            self.assertTrue(policy_mod.local_only(node, config["repo_policy"], lanes_cfg=config["lanes"]))

        res = route(node, config, snapshot, NOW)
        self.assertIsNone(res["placement"])
        self.assertIsNone(res["lane_id"])
        self.assertEqual(res["reason"], "invalid_lanes_config")
        self.assertNotEqual(res["reason"], "local_only")
        self.assertIn({"cand": expected_cand, "reason": "invalid_lanes_config"}, res["excluded"])
        self.assertFalse(any(item["reason"] == "local_only" for item in res["excluded"]), res["excluded"])

    def test_malformed_enabled_lane_fails_closed_all_candidates_without_local_only(self):
        """One malformed enabled (live) lane makes all candidates fail closed with invalid_lanes_config, never local_only."""
        ratings = [
            _make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0),
            _make_rating("rate-b", agent="agent-b", family=FAM_B, group="grp-b", model="model-m2", priority=1),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90}),
            _make_account("acct-b1", lane="agent-b", family=FAM_B, group="grp-b", windows={"5h": 90, "7d": 90}),
        ]
        for label, bad_lane in (
            ("null_entry_other_agent", dict(_make_lane("lane-bad-enabled", agent="agent-c", placement="remote-z", status="live"), entry=None)),
            ("empty_reject_codes_same_agent", dict(_make_lane("lane-bad-enabled", agent="agent-a", placement="remote-z", status="live"), reject_codes=[])),
        ):
            with self.subTest(case=label):
                lanes = [
                    _make_lane("lane-remote-a", agent="agent-a", placement="remote-x", priority=0),
                    _make_lane("lane-local-a", agent="agent-a", placement="local", priority=1),
                    _make_lane("lane-remote-b", agent="agent-b", placement="remote-y", priority=0),
                    _make_lane("lane-local-b", agent="agent-b", placement="local", priority=1),
                    bad_lane,
                ]
                config, snapshot = _build_env(ratings, lanes, accounts)
                self._assert_invalid_lanes_blocked(_make_node(), config, snapshot, "lane-bad-enabled")

    def test_live_and_unprobed_lanes_reject_null_fields(self):
        for status in ("live", "entry_present_unprobed"):
            for field in ("entry", "submit_point", "reject_codes", "probe"):
                with self.subTest(status=status, field=field):
                    bad = _make_lane("lane-bad-active", agent="agent-b", placement="local", status=status)
                    bad[field] = None
                    config, snapshot = self._remote_and_local_env([bad])
                    self._assert_invalid_lanes_blocked(_make_node(), config, snapshot, "lane-bad-active")

                    # Remote-only layout also reports invalid_lanes_config rather than local_only.
                    remote_only = copy.deepcopy(config)
                    remote_only["lanes"]["lanes"] = [
                        lane for lane in remote_only["lanes"]["lanes"] if lane["id"] != "lane-local"
                    ]
                    self._assert_invalid_lanes_blocked(_make_node(), remote_only, snapshot, "lane-bad-active")

    def test_forbidden_and_stopped_lanes_reject_malformed_non_null_values(self):
        mutations = (
            ("empty_entry", lambda lane: lane.__setitem__("entry", "")),
            ("padded_submit", lambda lane: lane.__setitem__("submit_point", "  ")),
            ("empty_reject_codes", lambda lane: lane.__setitem__("reject_codes", [])),
            ("dup_reject_codes", lambda lane: lane.__setitem__("reject_codes", [17, 17])),
            ("empty_probe", lambda lane: lane.__setitem__("probe", "")),
            ("missing_entry", lambda lane: lane.pop("entry")),
            ("extra_key", lambda lane: lane.__setitem__("unexpected", True)),
        )
        for status in ("forbidden", "stopped"):
            for label, mutate in mutations:
                with self.subTest(status=status, case=label):
                    bad = _inactive_null_lane("lane-bad-inactive", status=status, agent="agent-b")
                    mutate(bad)
                    config, snapshot = self._remote_and_local_env([bad])
                    self._assert_invalid_lanes_blocked(_make_node(), config, snapshot, "lane-bad-inactive")

    def test_other_invalid_lanes_config_shapes_report_invalid_lanes_config(self):
        cases = (
            (
                "unknown_status",
                lambda cfg: cfg["lanes"]["lanes"].append(
                    _make_lane("lane-bad-status", agent="agent-b", status="retired")
                ),
                "lane-bad-status",
                True,
            ),
            (
                "unknown_lane_field",
                lambda cfg: cfg["lanes"]["lanes"].append(
                    dict(_make_lane("lane-extra-key", agent="agent-b"), bogus=1)
                ),
                "lane-extra-key",
                True,
            ),
            (
                "non_dict_lane_entry",
                lambda cfg: cfg["lanes"]["lanes"].append("not-a-dict"),
                "lanes[2]",
                True,
            ),
            (
                "missing_lane_id",
                lambda cfg: cfg["lanes"]["lanes"].append(
                    {k: v for k, v in _make_lane("lane-noid", agent="agent-b").items() if k != "id"}
                ),
                "lanes[2]",
                True,
            ),
            (
                "duplicate_lane_entry",
                lambda cfg: cfg["lanes"]["lanes"].append(copy.deepcopy(cfg["lanes"]["lanes"][0])),
                "lane-remote",
                True,
            ),
            (
                "empty_lanes_list",
                lambda cfg: cfg["lanes"].__setitem__("lanes", []),
                "lanes",
                True,
            ),
            (
                "missing_lanes_key",
                lambda cfg: cfg["lanes"].pop("lanes"),
                "lanes",
                False,
            ),
            (
                "extra_stage_key",
                lambda cfg: cfg["lanes"]["stages"][0].__setitem__("extra", "bad"),
                "work",
                True,
            ),
            (
                "extra_top_level_key",
                lambda cfg: cfg["lanes"].__setitem__("unexpected_top", True),
                "lanes.unexpected_top",
                True,
            ),
        )
        for label, mutate, expected_cand, expect_egress_false in cases:
            with self.subTest(case=label):
                config, snapshot = self._remote_and_local_env([])
                mutate(config)
                self._assert_invalid_lanes_blocked(
                    _make_node(),
                    config,
                    snapshot,
                    expected_cand,
                    expect_egress_false=expect_egress_false,
                )

    def test_valid_lanes_with_local_only_repo_and_phi_still_behave_normally(self):
        inactive = _inactive_null_lane("lane-forbid-null", status="forbidden", agent="agent-b")
        config, snapshot = self._remote_and_local_env([inactive])

        # Local-only repo with valid lanes still reports local_only (never invalid_lanes_config).
        restricted_cfg = copy.deepcopy(config)
        restricted_cfg["repo_policy"] = _repo_policy({"org-a/repo-open": {"local_only": True}})
        res_local = route(_make_node(), restricted_cfg, snapshot, NOW)
        self.assertEqual((res_local["lane_id"], res_local["placement"]), ("lane-local", "local"))
        self.assertIn({"cand": "lane-remote/model-m1", "reason": "local_only"}, res_local["excluded"])

        # local_only node with valid forbidden null lane still routes locally.
        res_lo = route(_make_node(data_level="local_only"), config, snapshot, NOW)
        self.assertEqual((res_lo["lane_id"], res_lo["placement"]), ("lane-local", "local"))

        # PHI node stops before routing (no-model level).
        res_phi = route(_make_node(data_level="phi"), config, snapshot, NOW)
        self.assertIsNone(res_phi["placement"])
        self.assertEqual(res_phi["reason"], "data_level_phi_no_model")

        # local_only node with a malformed remote lane still surfaces invalid_lanes_config and never egresses.
        bad_lo_cfg = copy.deepcopy(config)
        bad_lo_cfg["lanes"]["lanes"][0]["entry"] = None
        res_bad_lo = route(_make_node(data_level="local_only"), bad_lo_cfg, snapshot, NOW)
        self.assertIsNone(res_bad_lo["placement"])
        self.assertEqual(res_bad_lo["reason"], "invalid_lanes_config")
        self.assertIn({"cand": "lane-remote", "reason": "invalid_lanes_config"}, res_bad_lo["excluded"])

    def test_duplicate_lane_ids_fail_closed_in_preflight_and_route(self):
        cases = (
            (
                "forbidden_and_live_same_id",
                [
                    _inactive_null_lane("lane-dup", status="forbidden", agent="agent-a", placement="remote-x", priority=0),
                    _make_lane("lane-dup", agent="agent-a", placement="remote-x", priority=1, status="live"),
                ],
            ),
            (
                "live_and_forbidden_same_id",
                [
                    _make_lane("lane-dup", agent="agent-a", placement="remote-x", priority=0, status="live"),
                    _inactive_null_lane("lane-dup", status="forbidden", agent="agent-a", placement="local", priority=1),
                ],
            ),
            (
                "two_live_same_id_diff_placement",
                [
                    _make_lane("lane-dup", agent="agent-a", placement="remote-x", priority=0, status="live"),
                    _make_lane("lane-dup", agent="agent-a", placement="local", priority=1, status="live"),
                ],
            ),
            (
                "stopped_and_live_same_id",
                [
                    _inactive_null_lane("lane-dup", status="stopped", agent="agent-a", placement="local", priority=0),
                    _make_lane("lane-dup", agent="agent-a", placement="local", priority=1, status="live"),
                ],
            ),
        )
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90})
        ]
        for label, dup_lanes in cases:
            with self.subTest(case=label):
                config, snapshot = _build_env(ratings, dup_lanes, accounts)
                self._assert_invalid_lanes_blocked(_make_node(), config, snapshot, "lane-dup")
                self.assertIsNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"]))

                with tempfile.TemporaryDirectory() as raw_tmp:
                    cfg_dir = Path(os.path.realpath(raw_tmp))
                    (cfg_dir / "lanes.json").write_text(json.dumps(config["lanes"]), encoding="utf-8")
                    err = preflight_lanes_config(cfg_dir)
                    self.assertIsNotNone(err)
                    self.assertIn("invalid_lanes_config", err)
                    self.assertIn("lane-dup", err)

        # local_only node with forbidden remote lane and live local lane sharing an id must still fail closed.
        lo_lanes = [
            _inactive_null_lane("lane-dup", status="forbidden", agent="agent-a", placement="remote-x", priority=0),
            _make_lane("lane-dup", agent="agent-a", placement="local", priority=1, status="live"),
        ]
        lo_cfg, lo_snap = _build_env(ratings, lo_lanes, accounts)
        res_lo = route(_make_node(data_level="local_only"), lo_cfg, lo_snap, NOW)
        self.assertIsNone(res_lo["placement"])
        self.assertIsNone(res_lo["lane_id"])
        self.assertEqual(res_lo["reason"], "invalid_lanes_config")
        self.assertIn({"cand": "lane-dup", "reason": "invalid_lanes_config"}, res_lo["excluded"])

    def test_distinct_lane_ids_unaffected_in_preflight_and_route(self):
        ratings = [_make_rating("rate-a", agent="agent-a", family=FAM_A, group="grp-a", priority=0)]
        lanes = [
            _inactive_null_lane("lane-forbid", status="forbidden", agent="agent-a", placement="remote-x", priority=0),
            _make_lane("lane-live", agent="agent-a", placement="remote-x", priority=1, status="live"),
            _make_lane("lane-local", agent="agent-a", placement="local", priority=2, status="live"),
        ]
        accounts = [
            _make_account("acct-a1", lane="agent-a", family=FAM_A, group="grp-a", windows={"5h": 90, "7d": 90})
        ]
        config, snapshot = _build_env(ratings, lanes, accounts)
        node = _make_node()

        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            (cfg_dir / "lanes.json").write_text(json.dumps(config["lanes"]), encoding="utf-8")
            self.assertIsNone(preflight_lanes_config(cfg_dir))

        self.assertIsNotNone(parse_accounts(snapshot["accounts"], config["routing"], config["lanes"]))
        self.assertTrue(
            may_egress(
                parse_node_egress(node, config["lanes"]),
                parse_repo_policy(config["repo_policy"]),
                parse_stage_register(config["lanes"]),
            )
        )
        res = route(node, config, snapshot, NOW)
        self.assertEqual((res["lane_id"], res["placement"]), ("lane-live", "remote-x"))
        self.assertIn({"cand": "lane-forbid/model-m1", "reason": "lane_forbidden"}, res["excluded"])


class DriverPreflightLanesTests(unittest.TestCase):
    """bin/workro-run preflight surfaces invalid_lanes_config verbatim and stops before intake."""

    def _new_driver_harness(self):
        harness = _workro_run_mod.WorkroRunDriverTests("test_driver_within_380_line_hard_budget")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        return harness

    def _new_real_e2e_harness(self):
        harness = _workro_run_mod.WorkroRunRealEndToEndTests(
            "test_real_e2e_remote_writer_collect_local_review_acceptances_and_pr"
        )
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        return harness

    def test_driver_preflight_surfaces_invalid_lanes_config_verbatim_and_stops_before_intake(self):
        cases = (
            (
                "malformed_enabled_lane",
                {
                    "stages": [{"name": "build", "placement_constraint": "any"}],
                    "lanes": [
                        _make_lane("lane-good", agent="codex", placement="remote-a", status="live"),
                        dict(_make_lane("lane-broken-live", agent="claude", placement="local", status="live"), entry=None),
                    ],
                },
                "lane-broken-live",
            ),
            (
                "invalid_stage_constraint",
                {
                    "stages": [{"name": "build", "placement_constraint": "bogus"}],
                    "lanes": [_make_lane("lane-good", agent="codex", placement="local", status="live")],
                },
                "build",
            ),
            ("corrupt_json", "{broken", "lanes.json"),
            ("symlink_lanes", "SYMLINK", "lanes.json"),
        )
        for label, payload, expected_detail in cases:
            with self.subTest(case=label):
                harness = self._new_driver_harness()
                lanes_path = harness.cfg_dir / "lanes.json"
                if payload == "SYMLINK":
                    target = harness.tmp / "outside-lanes.json"
                    target.write_text("{}", encoding="utf-8")
                    lanes_path.symlink_to(target)
                elif isinstance(payload, str):
                    lanes_path.write_text(payload, encoding="utf-8")
                else:
                    lanes_path.write_text(json.dumps(payload), encoding="utf-8")

                err = preflight_lanes_config(harness.cfg_dir)
                self.assertIsNotNone(err)
                self.assertIn("invalid_lanes_config", err)

                proc = harness._run_driver()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("invalid_lanes_config", proc.stderr)
                self.assertIn(expected_detail, proc.stderr)
                self.assertNotIn("local_only", proc.stderr)
                self.assertEqual(harness._read_log(harness.workro_log), [])
                self.assertEqual(harness._read_log(harness.orca_log), [])
                self.assertFalse((harness.cfg_dir / "accept-policy.json").exists())
                self.assertFalse((harness.state_dir / "ledger.jsonl").exists())

    def test_driver_preflight_accepts_forbidden_and_stopped_null_lanes(self):
        harness = self._new_driver_harness()
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                _make_lane("lane-live", agent="codex", placement="local", status="live"),
                _inactive_null_lane("lane-forbid-null", status="forbidden", agent="agy"),
                _inactive_null_lane("lane-stop-null", status="stopped", agent="claude"),
            ],
        }
        (harness.cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        self.assertIsNone(preflight_lanes_config(harness.cfg_dir))

        proc = harness._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

    def test_driver_preflight_rejects_duplicate_lane_ids_and_accepts_distinct_ids(self):
        dup_harness = self._new_driver_harness()
        dup_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                _inactive_null_lane("lane-dup", status="forbidden", agent="codex", placement="local", priority=0),
                _make_lane("lane-dup", agent="codex", placement="local", priority=1, status="live"),
            ],
        }
        (dup_harness.cfg_dir / "lanes.json").write_text(json.dumps(dup_doc), encoding="utf-8")
        err = preflight_lanes_config(dup_harness.cfg_dir)
        self.assertIsNotNone(err)
        self.assertIn("invalid_lanes_config", err)
        self.assertIn("lane-dup", err)

        proc_bad = dup_harness._run_driver()
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn("invalid_lanes_config", proc_bad.stderr)
        self.assertIn("lane-dup", proc_bad.stderr)
        self.assertNotIn("local_only", proc_bad.stderr)
        self.assertEqual(dup_harness._read_log(dup_harness.workro_log), [])
        self.assertEqual(dup_harness._read_log(dup_harness.orca_log), [])
        self.assertFalse((dup_harness.cfg_dir / "accept-policy.json").exists())
        self.assertFalse((dup_harness.state_dir / "ledger.jsonl").exists())

        ok_harness = self._new_driver_harness()
        ok_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                _inactive_null_lane("lane-forbid", status="forbidden", agent="codex", placement="local", priority=0),
                _make_lane("lane-live", agent="codex", placement="local", priority=1, status="live"),
            ],
        }
        (ok_harness.cfg_dir / "lanes.json").write_text(json.dumps(ok_doc), encoding="utf-8")
        self.assertIsNone(preflight_lanes_config(ok_harness.cfg_dir))

        proc_ok = ok_harness._run_driver()
        self.assertEqual(proc_ok.returncode, 0, msg=f"stderr={proc_ok.stderr}\nstdout={proc_ok.stdout}")

    def test_real_e2e_driver_egresses_with_null_inactive_lanes_and_stops_on_malformed_enabled_lane(self):
        # 1. Valid forbidden/stopped lanes with null fields do not block preflight or remote egress.
        ok_harness = self._new_real_e2e_harness()
        branch = "workro/e-null-ok-impl"
        tip_sha, _ = ok_harness._setup_real_stack(branch=branch)
        lanes_path = ok_harness.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"].extend([
            _inactive_null_lane("gemini-app", status="forbidden", agent="agy"),
            _inactive_null_lane("claude-cloud", status="stopped", agent="claude", placement="claude_cloud"),
        ])
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")

        proc_ok = ok_harness._run_real_driver("e-null-ok", {
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term_00000000-0000-4000-8000-000000000091",
            "FAKE_BRANCH": branch,
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": tip_sha,
        })
        self.assertEqual(proc_ok.returncode, 0, msg=f"stderr={proc_ok.stderr}\nstdout={proc_ok.stdout}")
        self.assertEqual(proc_ok.stdout.strip(), f"https://github.com/{_workro_run_mod.REPO_KEY}/pull/99")
        events = ledger_mod.Ledger(str(ok_harness.state_dir)).read_events()
        route_ev = next(e for e in events if e.get("node") == "e-null-ok-impl" and e.get("type") == "route")
        self.assertEqual(route_ev["placement"], "agy_cloud")

        # 2. One malformed enabled lane stops bin/workro-run before intake with invalid_lanes_config verbatim.
        bad_harness = self._new_real_e2e_harness()
        bad_harness._setup_real_stack(branch="agy/e-bad-lane")
        bad_lanes_path = bad_harness.cfg_dir / "lanes.json"
        bad_doc = json.loads(bad_lanes_path.read_text(encoding="utf-8"))
        bad_doc["lanes"].append(
            dict(_make_lane("codex-broken-live", agent="codex", placement="remote-a", status="live"), entry=None)
        )
        bad_lanes_path.write_text(json.dumps(bad_doc), encoding="utf-8")

        proc_bad = bad_harness._run_real_driver("e-bad-lane")
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn("invalid_lanes_config", proc_bad.stderr)
        self.assertIn("codex-broken-live", proc_bad.stderr)
        self.assertNotIn("local_only", proc_bad.stderr)
        self.assertFalse((bad_harness.state_dir / "ledger.jsonl").exists())
        self.assertEqual(bad_harness._parse_dispatch_calls(), [])
        self.assertFalse(bad_harness.gh_log.exists())


class PreflightCatalogLaneAndPolicyTests(unittest.TestCase):
    """Read-only startup preflight fails closed with distinct codes for catalog, lane status, and repo policy."""

    def _snapshot_dir(self, cfg_dir: Path) -> dict[str, bytes]:
        return {
            p.name: p.read_bytes()
            for p in sorted(cfg_dir.iterdir())
            if p.is_file() and not p.is_symlink()
        }

    def _write_base_config(
        self,
        cfg_dir: Path,
        *,
        ratings=None,
        lanes=None,
        repo_policy_repos=None,
        legacy_repos=None,
    ) -> None:
        if ratings is None:
            ratings = [
                {
                    "id": "impl-codex",
                    "source": "catalog/model-info.json#gpt-6.2-astra/high",
                    "task_type": "implement",
                    "agent": "codex",
                    "family": "openai",
                    "group": "openai",
                    "model": "gpt-6.2-astra",
                    "effort": "high",
                    "priority": 0,
                },
            ]
        if lanes is None:
            lanes = [
                _make_lane("codex-remote", agent="codex", placement="remote-a", status="live", priority=0),
            ]
        routing_doc = {
            "ratings": ratings,
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]},
        }
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        }
        (cfg_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
        (cfg_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        if repo_policy_repos is not None:
            legacy = {"repos": legacy_repos if legacy_repos is not None else repo_policy_repos}
            pol = {
                "version": 1,
                "repos": {k: dict(v) for k, v in repo_policy_repos.items()},
                "legacy_policy": legacy,
                "legacy_policy_path": "legacy-policy.json",
            }
            pol["sha256"] = policy_mod.policy_digest(pol)
            (cfg_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
            (cfg_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")

    def test_distinct_reason_codes_and_read_only_startup_checks(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))

            # 1. Rated model missing from catalog -> rated_model_not_in_catalog
            dir_catalog = root / "catalog-miss"
            dir_catalog.mkdir()
            self._write_base_config(
                dir_catalog,
                ratings=[
                    {
                        "id": "impl-old",
                        "source": "owner line",
                        "task_type": "implement",
                        "agent": "codex",
                        "family": "openai",
                        "group": "openai",
                        "model": "gpt-5.4",
                        "effort": "high",
                        "priority": 0,
                    }
                ],
            )
            before = self._snapshot_dir(dir_catalog)
            err_catalog = preflight_lanes_config(dir_catalog)
            self.assertEqual(self._snapshot_dir(dir_catalog), before)
            self.assertIsNotNone(err_catalog)
            self.assertTrue(err_catalog.startswith("rated_model_not_in_catalog"), err_catalog)
            self.assertIn("gpt-5.4", err_catalog)

            # 2. Rated lane status not live -> rated_lane_not_live
            dir_lane = root / "lane-not-live"
            dir_lane.mkdir()
            for status in ("entry_present_unprobed", "stopped", "forbidden"):
                with self.subTest(status=status):
                    lane = (
                        _make_lane("codex-unprobed", agent="codex", placement="local", status=status)
                        if status == "entry_present_unprobed"
                        else _inactive_null_lane(f"codex-{status}", status=status, agent="codex", placement="local")
                    )
                    self._write_base_config(dir_lane, lanes=[lane])
                    before_lane = self._snapshot_dir(dir_lane)
                    err_lane = preflight_lanes_config(dir_lane)
                    self.assertEqual(self._snapshot_dir(dir_lane), before_lane)
                    self.assertIsNotNone(err_lane)
                    self.assertTrue(err_lane.startswith("rated_lane_not_live"), err_lane)
                    self.assertIn(status, err_lane)

            # Committed config/routing.json + config/lanes.json (no live lanes) also triggers rated_lane_not_live.
            dir_examples = root / "examples-copy"
            dir_examples.mkdir()
            for fname in ("routing.json", "lanes.json"):
                (dir_examples / fname).write_bytes((CONFIG_DIR / fname).read_bytes())
            err_examples = preflight_lanes_config(dir_examples)
            self.assertIsNotNone(err_examples)
            self.assertTrue(err_examples.startswith("rated_lane_not_live"), err_examples)

            # 3. Target repo kept local-only while only non-local lanes are rated -> repo_local_only_no_local_lane
            dir_local = root / "repo-local-only"
            dir_local.mkdir()
            # Include an unrated live local lane and a stopped local lane for codex to prove only rated live lanes count.
            self._write_base_config(
                dir_local,
                lanes=[
                    _make_lane("codex-remote", agent="codex", placement="remote-a", status="live", priority=0),
                    _inactive_null_lane("codex-local-stopped", status="stopped", agent="codex", placement="local", priority=1),
                    _make_lane("claude-unrated-local", agent="claude", placement="local", status="live", priority=2),
                ],
                repo_policy_repos={"phi-repo-a": {"local_only": True, "source": "R:1139"}},
            )
            before_local = self._snapshot_dir(dir_local)
            err_local = preflight_lanes_config(dir_local, repo="phi-repo-a")
            self.assertEqual(self._snapshot_dir(dir_local), before_local)
            self.assertIsNotNone(err_local)
            self.assertTrue(err_local.startswith("repo_local_only_no_local_lane"), err_local)
            self.assertIn("phi-repo-a", err_local)
            self.assertIn("codex-remote", err_local)

            # Distinct reason code tokens across all failure modes.
            codes = {
                err_catalog.split()[0],
                err_lane.split()[0],
                err_local.split()[0],
                "invalid_lanes_config",
            }
            self.assertEqual(len(codes), 4, codes)

            # Fail-closed when repo-policy is missing or legacy restricts egress.
            (dir_local / "repo-policy.json").unlink()
            err_missing_pol = preflight_lanes_config(dir_local, repo="open/repo")
            self.assertIsNotNone(err_missing_pol)
            self.assertTrue(err_missing_pol.startswith("repo_local_only_no_local_lane"), err_missing_pol)

            self._write_base_config(
                dir_local,
                lanes=[_make_lane("codex-remote", agent="codex", placement="remote-a", status="live")],
                repo_policy_repos={"open/repo": {"local_only": False, "repo_class": "normal"}},
                legacy_repos={"open/repo": {"local_only": True}},
            )
            err_legacy_restrict = preflight_lanes_config(dir_local, repo="open/repo")
            self.assertIsNotNone(err_legacy_restrict)
            self.assertTrue(err_legacy_restrict.startswith("repo_local_only_no_local_lane"), err_legacy_restrict)

            # Positive control A: repo explicitly allowed to egress passes with non-local rated lane.
            self._write_base_config(
                dir_local,
                lanes=[_make_lane("codex-remote", agent="codex", placement="remote-a", status="live")],
                repo_policy_repos={"open/repo": {"local_only": False, "repo_class": "normal"}},
                legacy_repos={"open/repo": {"local_only": False, "repo_class": "normal"}},
            )
            self.assertIsNone(preflight_lanes_config(dir_local, repo="open/repo"))

            # Positive control B: local-only repo passes once a live local lane is rated.
            self._write_base_config(
                dir_local,
                lanes=[
                    _make_lane("codex-remote", agent="codex", placement="remote-a", status="live", priority=0),
                    _make_lane("codex-local", agent="codex", placement="local", status="live", priority=1),
                ],
                repo_policy_repos={"phi-repo-a": {"local_only": True, "source": "R:1139"}},
            )
            self.assertIsNone(preflight_lanes_config(dir_local, repo="phi-repo-a"))

    def test_real_driver_preflight_stops_before_intake_on_uncataloged_model_or_non_live_rated_lane(self):
        # 1. Uncataloged model in routing.json stops bin/workro-run before intake with rated_model_not_in_catalog.
        bad_model_harness = _workro_run_mod.WorkroRunRealEndToEndTests(
            "test_real_e2e_remote_writer_collect_local_review_acceptances_and_pr"
        )
        bad_model_harness.setUp()
        self.addCleanup(bad_model_harness.doCleanups)
        bad_model_harness._setup_real_stack(branch="agy/c6-bad-model")
        routing_path = bad_model_harness.cfg_dir / "routing.json"
        routing_doc = json.loads(routing_path.read_text(encoding="utf-8"))
        routing_doc["ratings"][0]["model"] = "gpt-5.4"
        routing_path.write_text(json.dumps(routing_doc), encoding="utf-8")
        before_bad_model = self._snapshot_dir(bad_model_harness.cfg_dir)

        proc_model = bad_model_harness._run_real_driver("c6-bad-model")
        self.assertNotEqual(proc_model.returncode, 0)
        self.assertIn("rated_model_not_in_catalog", proc_model.stderr)
        self.assertIn("gpt-5.4", proc_model.stderr)
        self.assertEqual(self._snapshot_dir(bad_model_harness.cfg_dir), before_bad_model)
        self.assertFalse((bad_model_harness.state_dir / "ledger.jsonl").exists())
        self.assertEqual(bad_model_harness._parse_dispatch_calls(), [])

        # 2. Rated lane set to entry_present_unprobed stops bin/workro-run before intake with rated_lane_not_live.
        bad_lane_harness = _workro_run_mod.WorkroRunRealEndToEndTests(
            "test_real_e2e_remote_writer_collect_local_review_acceptances_and_pr"
        )
        bad_lane_harness.setUp()
        self.addCleanup(bad_lane_harness.doCleanups)
        bad_lane_harness._setup_real_stack(branch="agy/c6-lane-unprobed")
        lanes_path = bad_lane_harness.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"][0]["status"] = "entry_present_unprobed"
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        before_bad_lane = self._snapshot_dir(bad_lane_harness.cfg_dir)

        proc_lane = bad_lane_harness._run_real_driver("c6-lane-unprobed")
        self.assertNotEqual(proc_lane.returncode, 0)
        self.assertIn("rated_lane_not_live", proc_lane.stderr)
        self.assertIn("agy-cloud-codex:entry_present_unprobed", proc_lane.stderr)
        self.assertEqual(self._snapshot_dir(bad_lane_harness.cfg_dir), before_bad_lane)
        self.assertFalse((bad_lane_harness.state_dir / "ledger.jsonl").exists())
        self.assertEqual(bad_lane_harness._parse_dispatch_calls(), [])


if __name__ == "__main__":
    unittest.main()
