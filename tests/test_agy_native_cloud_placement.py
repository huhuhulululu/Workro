"""Tests for pure vendor cloud placement `agy_native_cloud` decoupled from remote host caps."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import unittest
from unittest.mock import Mock, patch

from tests import config_test_dir
from tests._helpers_remote_dispatch import (
    FAKE_SCRIPT, FAKE_SSH, install_agy_orca_stub, parse_fake_log, write_executable, write_repo_policy,
)
from tests._helpers_route import (
    build_env, make_account, make_lane, make_node, make_rating, orca_remote, verified_writer,
)
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.synthetic_shapes import mail_address
from workro import (
    accept, dispatch, doctor, exec_local, exec_local_report, host_reservations,
    orca_remote as orca_remote_mod, policy, readings, remote_dispatch, rework_writer,
    route, slot_hold, slots,
)
from workro.accept_policy import WRITER_NO_DELIVERY
from workro.ledger import Ledger

NOW = "2026-12-09T12:00:00Z"
REPO_KEY = "org-a/repo-open"


def _limits_doc(*, cloud="OMIT", hosts=None, extra=None) -> dict:
    plane_val = {"local": 2, "remote": 3, "vm": 2}
    if cloud != "OMIT":
        plane_val["cloud"] = cloud
    doc = {
        "freshness_s": {"value": 600},
        "remote_host_load_max": {"value": {"writer": 3, "review": 4}},
        "local_workers": {"value": [1, 2]},
        "external_procs": {"value": 12},
        "plane_caps": {"value": plane_val},
    }
    if hosts is not None:
        doc["hosts"] = hosts
    if extra:
        doc.update(extra)
    return doc


def _route_env(lanes_spec, *, task_type="implement", cloud="OMIT", hosts=None, extra_limits=None,
               remote_load=None, denied_placements=None):
    ratings, lanes, accounts, seen = [], [], [], set()
    for idx, (lid, placement, agent, family, model, priority) in enumerate(lanes_spec):
        group = f"grp-{family}"
        ratings.append({**make_rating(f"rate-{idx}", task_type=task_type, agent=agent, family=family,
                                      group=group, model=model, priority=priority), "tier": "S"})
        lanes.append(make_lane(lid, agent=agent, placement=placement, priority=0, account_lane=agent))
        key = (agent, family, group)
        if key not in seen:
            seen.add(key)
            accounts.append(make_account(f"acct-{agent}", lane=agent, family=family, group=group))
    repos = ({REPO_KEY: {"local_only": False, "repo_class": "normal", "denied_placements": list(denied_placements)}}
             if denied_placements is not None else None)
    config, snapshot = build_env(ratings, lanes, accounts, repos=repos)
    config["limits"] = _limits_doc(cloud=cloud, hosts=hosts, extra=extra_limits)
    config["orca_remote"] = orca_remote(agents=("codex",), repo=REPO_KEY)
    if remote_load is not None:
        snapshot["remote_load"] = remote_load
    writer = {"writer": verified_writer("xai")} if task_type == "review" else {}
    node = {**make_node(task_type=task_type, risk="small", repo=REPO_KEY, **writer),
            "est_lines": 45, "owned_files": ["src/a.py"]}
    return node, config, snapshot


class AgyNativeCloudRoutingAndConcurrencyTests(unittest.TestCase):
    def test_uncapped_pure_cloud_routing_and_remote_load_exemption(self) -> None:
        self.assertIn("agy_native_cloud", route.PURE_VENDOR_CLOUD_PLACEMENTS)
        self.assertNotIn("agy_cloud", route.PURE_VENDOR_CLOUD_PLACEMENTS)
        self.assertIn("agy_native_cloud", route.OFF_REMOTE_HOST_PLACEMENTS)
        self.assertNotIn("agy_cloud", route.OFF_REMOTE_HOST_PLACEMENTS)
        self.assertIn("agy_native_cloud", route.DELIVERABLE_REVIEW_PLACEMENTS)
        self.assertTrue(route._review_placement_deliverable({"placement": "agy_native_cloud", "agent": "agy"}, None))
        self.assertEqual(remote_dispatch.AGY_NATIVE_CLOUD_PLACEMENT, "agy_native_cloud")
        self.assertEqual(remote_dispatch.AGY_CLOUD_PLACEMENTS, frozenset({"agy_cloud", "agy_native_cloud"}))
        self.assertEqual(readings.DEFAULT_PLACEMENT_EXEC_HOST.get("agy_cloud"), readings.REMOTE_LOAD_HOST)
        self.assertNotIn("agy_native_cloud", readings.DEFAULT_PLACEMENT_EXEC_HOST)

        host_pool = {"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}}
        hot_load = {"host": "remote-a", "state": "ok", "load_1m": 9.5, "taken_at": NOW, "reason": None}
        for cloud_val in ("OMIT", None):
            with self.subTest(cloud=cloud_val):
                limits = _limits_doc(cloud=cloud_val, hosts=host_pool)
                parsed, err = route._parse_plane_caps(limits)
                self.assertIsNone(err)
                mapped, map_err = route._parse_host_mapped_placements(limits)
                self.assertIsNone(map_err)
                self.assertTrue(route._is_uncapped_pure_vendor_cloud("agy_native_cloud", parsed, host_mapped_placements=mapped))
                self.assertFalse(route._is_uncapped_pure_vendor_cloud("agy_cloud", parsed, host_mapped_placements=frozenset()))
                for task_type in ("implement", "review"):
                    node, cfg, snap = _route_env(
                        [("agy-native", "agy_native_cloud", "agy", "google", "gemini-4-neon", 0),
                         ("agy-cloud", "agy_cloud", "agy", "google", "gemini-4-neon", 0),
                         ("codex-remote", "remote-a", "codex", "openai", "gpt-6.2-sol", 0)],
                        task_type=task_type, cloud=cloud_val, hosts=host_pool, remote_load=hot_load,
                    )
                    res = route.route(node, cfg, snap, NOW,
                                      inflight_by_lane={"agy-native": 15, "codex-remote": 1},
                                      inflight_by_plane={"cloud": 15, "remote": 1})
                    self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-native", "agy_native_cloud"), res)
                    excl = {(e["cand"].split("/")[0], e["reason"]) for e in res["excluded"]}
                    self.assertIn(("agy-cloud", route.REMOTE_HOST_LOAD_EXCLUSION), excl)
                    self.assertNotIn(("agy-native", route.REMOTE_HOST_LOAD_EXCLUSION), excl)
                    self.assertNotIn(("agy-native", "plane_inflight_cap"), excl)

    def test_explicit_host_or_caps_constrain_agy_native_cloud_and_hosts_pool_decoupled(self) -> None:
        plane_uncapped = {"local": 2, "remote": 3, "vm": 2}
        mapped_exec, _ = route._parse_host_mapped_placements(
            _limits_doc(cloud=None, extra={"placement_exec_host": {"value": {"agy_native_cloud": "remote-a"}}}),
        )
        self.assertFalse(route._is_uncapped_pure_vendor_cloud("agy_native_cloud", plane_uncapped, host_mapped_placements=mapped_exec))
        mapped_hosts, _ = route._parse_host_mapped_placements(
            _limits_doc(cloud=None, hosts={"host-peer": {"placements": ["remote-a", "agy_cloud", "agy_native_cloud"], "max_total": 2, "max_heavy": 1}}),
        )
        self.assertFalse(route._is_uncapped_pure_vendor_cloud("agy_native_cloud", plane_uncapped, host_mapped_placements=mapped_hosts))
        self.assertFalse(route._is_uncapped_pure_vendor_cloud("agy_native_cloud", plane_uncapped, host_mapped_placements=frozenset(), placement_caps={"agy_native_cloud": 2}))
        self.assertFalse(route._is_uncapped_pure_vendor_cloud("agy_native_cloud", plane_uncapped, host_mapped_placements=frozenset(), lane="agy-native", lane_caps={"agy-native": 1}))

        hot_load = {"host": "remote-a", "state": "ok", "load_1m": 9.0, "taken_at": NOW, "reason": None}
        node, cfg, snap = _route_env(
            [("agy-native", "agy_native_cloud", "agy", "google", "gemini-4-neon", 0)],
            cloud=None, extra_limits={"placement_exec_host": {"value": {"agy_native_cloud": "remote-a"}}}, remote_load=hot_load,
        )
        blocked_res = route.route(node, cfg, snap, NOW)
        self.assertIsNone(blocked_res.get("placement"))
        self.assertTrue(any(e["reason"] == route.REMOTE_HOST_LOAD_EXCLUSION for e in blocked_res["excluded"]))

        with config_test_dir() as td:
            cfg_dir = Path(os.path.realpath(td)) / "cfg"
            cfg_dir.mkdir(mode=0o700)
            limits = _limits_doc(cloud=None, hosts={"host-peer": {"placements": ["remote-a", "agy_cloud"], "max_total": 2, "max_heavy": 1}})
            lanes = {"lanes": [make_lane("agy-native", agent="agy", placement="agy_native_cloud", priority=0, account_lane="agy")]}
            (cfg_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
            (cfg_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
            write_synthetic_repo_policy(cfg_dir, REPO_KEY)

            self.assertTrue(rework_writer._remote_load_can_clear(["agy-native/gemini-4-neon"], cfg_dir))
            specs = [(0, "item-1", {"placement_constraint": "agy_native_cloud"})]
            self.assertEqual(dispatch.count_cloud_eligible_specs(specs, REPO_KEY, str(cfg_dir), data_level="normal"), 1)

            caps = slots.load_caps(config_dir=cfg_dir)
            self.assertFalse(slots.placement_has_host("agy_native_cloud", config_dir=cfg_dir))
            self.assertFalse(slots.placement_takes_cap_seat("agy_native_cloud", caps=caps))
            self.assertTrue(slots.placement_has_host("agy_cloud", config_dir=cfg_dir))
            with slots.take("k:agy:1", placement="agy_cloud", lane="agy-cloud", kind="heavy", config_dir=cfg_dir):
                with slots.take("k:rem:2", placement="remote-a", lane="codex-remote", kind="light", config_dir=cfg_dir):
                    with self.assertRaises(slots.SlotRefused) as full_exc:
                        slots.take("k:agy:3", placement="agy_cloud", lane="agy-cloud", kind="light", config_dir=cfg_dir)
                    self.assertEqual(full_exc.exception.code, "host_full")
                    self.assertFalse(slots.placement_has_host("agy_native_cloud", config_dir=cfg_dir))

    def test_agent_restriction_and_policy_denial(self) -> None:
        self.assertIsNone(route.remote_dispatch_exclusion("agy", "agy_native_cloud"))
        for bad_agent in ("codex", "grok", "claude", "cursor", "vm"):
            self.assertEqual(route.remote_dispatch_exclusion(bad_agent, "agy_native_cloud"), "agy_native_cloud_requires_agy")
            self.assertIn("remote_dispatch_exclusion:agy_native_cloud_requires_agy",
                          doctor._lane_exclusion_rules(bad_agent, "agy_native_cloud", {}))
        self.assertEqual(doctor._lane_exclusion_rules("agy", "agy_native_cloud", {}), ())

        for agent, fam, model, want_reason in (
            ("codex", "openai", "gpt-6.2-sol", "agy_native_cloud_requires_agy"),
            ("grok", "xai", "grok-4.7", "agy_native_cloud_requires_agy"),
            ("claude", "anthropic", "claude-sonnet-4-6", "agent_placement_banned"),
            ("cursor", "openai", "composer-2", "agent_placement_banned"),
        ):
            with self.subTest(agent=agent):
                node, cfg, snap = _route_env([(f"{agent}-native", "agy_native_cloud", agent, fam, model, 0)], cloud=None)
                res = route.route(node, cfg, snap, NOW)
                self.assertIsNone(res.get("placement"), res)
                self.assertTrue(any(e["reason"] == want_reason for e in res["excluded"]), res)

        self.assertIn("agy_native_cloud", policy.DENIABLE_PLACEMENTS)
        node, cfg, snap = _route_env(
            [("agy-native", "agy_native_cloud", "agy", "google", "gemini-4-neon", 0),
             ("agy-cloud", "agy_cloud", "agy", "google", "gemini-4-neon", 1)],
            cloud=None, denied_placements=["agy_native_cloud"],
        )
        res = route.route(node, cfg, snap, NOW)
        self.assertEqual((res.get("lane_id"), res.get("placement")), ("agy-cloud", "agy_cloud"), res)
        self.assertTrue(any(e["cand"].startswith("agy-native") and e["reason"] == policy.PLACEMENT_DENIED_BY_POLICY_REASON
                            for e in res["excluded"]), res)


class AgyNativeCloudDispatchReviewAndLifecycleTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        install_agy_orca_stub(self)
        ssh_bin = self.root / "fake_ssh_bin"
        ssh_bin.mkdir(exist_ok=True)
        write_executable(ssh_bin / "ssh", FAKE_SSH)
        path_patch = patch.dict(os.environ, {"PATH": f"{ssh_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)

    def _write_local_exec(self, *, top_where="local", by_lane=None, bare_url=None) -> None:
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["remote_dispatch"] = {
            "script": str(FAKE_SCRIPT), "host": "host-peer", "worktree": str(self.repo_dir),
            "where": top_where, "wait_timeout_s": 60,
        }
        if by_lane is not None:
            doc["remote_dispatch_by_lane"] = by_lane
        else:
            doc.pop("remote_dispatch_by_lane", None)
        if bare_url is not None:
            doc["repo_push_urls"] = {self.REPO: bare_url}
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")

    def _record(self, **overrides) -> exec_local.DispatchRecord:
        base = dict(
            node_id="n-native", task_id="t-native", attempt_id=1, lane="agy-native", agent="agy",
            model="gemini-2.5-pro", effort="high", account_handle="acct-a1", target_repo_key=self.REPO,
            base_sha=self.base_sha, owned_files=("src/app.py",), spec_text="Goal: native cloud",
            node_type="implement", family="google", fence=1,
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def test_fail_closed_where_local_and_non_agy_agent_zero_side_effects(self) -> None:
        for label, by_lane in (
            ("explicit_local", {"agy-native": {"script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir), "where": "local"}}),
            ("inherited_local", None),
        ):
            with self.subTest(case=label):
                self._write_local_exec(top_where="local", by_lane=by_lane)
                ledger = Ledger(str(self.root / f"state-fail-{label}"))
                runner = Mock(side_effect=AssertionError("subprocess must not run on rejected dispatch"))
                res = remote_dispatch.execute_remote(
                    self._record(), placement="agy_native_cloud", ledger=ledger,
                    handover={"node": "n-native", "data_level": "normal"},
                    config_dir=self.config_dir, runner=runner, now=1700000000.0,
                )
                self.assertEqual(
                    (res.status, res.submitted, res.retryable, res.slot_kept, res.reason),
                    ("rejected", False, False, False, "agy_native_cloud_requires_where_cloud"),
                )
                runner.assert_not_called()
                self.assertEqual(ledger.read_events(), [])
                self.assertIsNone(remote_dispatch._load_remote_worktree_record(ledger.state_dir, "t-native", "n-native", 1)[1])

        self._write_local_exec(
            top_where="cloud",
            by_lane={"agy-native": {"script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir), "where": "cloud"}},
        )
        for bad_agent in ("codex", "claude"):
            with self.subTest(bad_agent=bad_agent):
                ledger = Ledger(str(self.root / f"state-bad-agent-{bad_agent}"))
                runner = Mock(side_effect=AssertionError("subprocess must not run for non-agy"))
                res = remote_dispatch.execute_remote(
                    self._record(agent=bad_agent), placement="agy_native_cloud", ledger=ledger,
                    handover={"node": "n-native", "data_level": "normal"},
                    config_dir=self.config_dir, runner=runner, now=1700000005.0,
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "agy_native_cloud_requires_agy"))
                runner.assert_not_called()
                self.assertEqual(ledger.read_events(), [])

        self.assertEqual(remote_dispatch._agy_cloud_where(self._record(lane="agy-cloud"), "agy_cloud", {"host": None, "where": "local"}), "cloud")
        self.assertEqual(remote_dispatch._agy_cloud_where(self._record(lane="agy-native"), "agy_native_cloud", {"host": None, "where": "local"}), "local")

    def test_implement_dispatch_immutable_base_prefetch_and_host_modes(self) -> None:
        self.assertIn("agy_native_cloud", remote_dispatch._IMMUTABLE_BASE_PLACEMENTS)
        self._write_local_exec(by_lane={"agy-native": {"script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir), "where": "cloud"}})
        bad_res = remote_dispatch.execute_remote(
            self._record(base_sha="main"), placement="agy_native_cloud",
            ledger=Ledger(str(self.root / "state-bad-base")),
            handover={"node": "n-native", "data_level": "normal"}, config_dir=self.config_dir, now=1700000010.0,
        )
        self.assertEqual((bad_res.status, bad_res.submitted, bad_res.reason), ("rejected", False, "missing_base_sha"))

        bare_origin, remote_parent, pusher = self.root / "origin.git", self.root / "remote-parent", self.root / "pusher"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(bare_origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare_origin), str(remote_parent)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare_origin), str(pusher)], check=True)
        self.git(pusher, "config", "user.name", "Workro Bot")
        self.git(pusher, "config", "user.email", mail_address("workro-bot", "example.invalid"))
        (pusher / "src" / "app.py").write_text("print('native base')\n", encoding="utf-8")
        self.git(pusher, "add", "src/app.py")
        self.git(pusher, "commit", "-qm", "Fresh base")
        new_base = self.git(pusher, "rev-parse", "HEAD")
        self.git(pusher, "push", "-q", "origin", "HEAD")

        for idx, host_val in enumerate((None, "host-peer")):
            with self.subTest(host=host_val):
                self._write_local_exec(by_lane={"agy-native": {
                    "script": str(FAKE_SCRIPT), "host": host_val, "worktree": str(remote_parent),
                    "where": "cloud", "wait_timeout_s": 60,
                }})
                ledger = Ledger(str(self.root / f"state-ok-{idx}"))
                log_file = self.root / f"native-ok-{idx}.log"
                env = {"FAKE_LOG": str(log_file), "FAKE_BRANCH": f"workro/t-ok-{idx}", "FAKE_TERMINAL": f"term-ok-{idx}"}
                with patch.dict(os.environ, env, clear=False):
                    ex = remote_dispatch.execute_remote(
                        self._record(task_id=f"t-ok-{idx}", node_id=f"n-ok-{idx}", base_sha=new_base),
                        placement="agy_native_cloud", ledger=ledger,
                        handover={"node": f"n-ok-{idx}", "data_level": "normal"},
                        config_dir=self.config_dir, now=1700000020.0 + idx,
                    )
                self.assertEqual((ex.status, ex.submitted), ("submitted", True), ex)
                argv = parse_fake_log(log_file)[0]["argv"]
                self.assertEqual((argv[argv.index("--where") + 1], argv[argv.index("--base") + 1]), ("cloud", new_base))
                if host_val is None:
                    self.assertNotIn("--host", argv)
                else:
                    self.assertEqual(argv[argv.index("--host") + 1], host_val)
                sub_ev = [e for e in ledger.read_events() if e["type"] == "submit"][-1]
                self.assertEqual((sub_ev["placement"], sub_ev["reason"]), ("agy_native_cloud", remote_dispatch._host_binding(host_val)))

        self.git(remote_parent, "remote", "set-url", "origin", str(self.root / "missing-origin.git"))
        self._write_local_exec(by_lane={"agy-native": {
            "script": str(FAKE_SCRIPT), "host": None, "worktree": str(remote_parent), "where": "cloud", "wait_timeout_s": 60,
        }})
        ex_fetch_fail = remote_dispatch.execute_remote(
            self._record(task_id="t-pf-fail", node_id="n-pf-fail", base_sha=new_base),
            placement="agy_native_cloud", ledger=Ledger(str(self.root / "state-fetch-fail")),
            handover={"node": "n-pf-fail", "data_level": "normal"}, config_dir=self.config_dir, now=1700000030.0,
        )
        self.assertEqual((ex_fetch_fail.status, ex_fetch_fail.submitted, ex_fetch_fail.reason), ("rejected", False, "remote_worktree_fetch_failed"))

    def test_review_binding_tip_checkout_and_collect_verdict(self) -> None:
        bare_origin, worker = self.root / "rev-origin.git", self.root / "rev-worker"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(bare_origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare_origin), str(worker)], check=True)
        self.git(worker, "config", "user.name", "Workro Bot")
        self.git(worker, "config", "user.email", mail_address("workro-bot", "example.invalid"))
        (worker / "src" / "app.py").write_text("print('writer change')\n", encoding="utf-8")
        self.git(worker, "add", "src/app.py")
        self.git(worker, "commit", "-qm", "Writer commit")
        tip = self.git(worker, "rev-parse", "HEAD")
        self.git(worker, "push", "-q", "origin", "HEAD:refs/heads/workro/writer")
        digest, _, err = accept.compute_diff_sha256(worker, self.base_sha, tip)
        self.assertIsNone(err)

        self._write_local_exec(
            by_lane={"agy-native": {"script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir), "where": "cloud", "wait_timeout_s": 60}},
            bare_url=bare_origin.as_uri(),
        )
        ledger, now = Ledger(str(self.root / "state-review")), 1700000100.0
        writer_ev = dict(
            node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
            placement="agy_native_cloud", sample_ref="ctx_writerxai", repo=self.REPO, sha=self.base_sha,
            branch="workro/writer", agent="grok", model="grok-4", effort="high", account="acct-b1", family="xai", timestamp=now,
        )
        ledger.append_many([
            dict(writer_ev, type="submit", state="submitted", status="submitted"),
            dict(writer_ev, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
            {"type": "graph_accepted", "node": "rev-native", "writer_node_id": "writer"},
        ])
        rev_rec = self._record(node_id="rev-native", task_id="review-task", node_type="review", owned_files=())
        log_file = self.root / "rev-native.log"
        expected_branch = f"workro/{remote_dispatch._agy_review_task('rev-native', 1)}"
        with patch.dict(os.environ, {"FAKE_LOG": str(log_file), "FAKE_BRANCH": expected_branch, "FAKE_TERMINAL": "term-rev-1"}, clear=False):
            ex = remote_dispatch.execute_remote(
                rev_rec, placement="agy_native_cloud", ledger=ledger,
                handover={"node": "rev-native", "data_level": "normal"}, config_dir=self.config_dir, now=now + 1,
            )
        self.assertEqual((ex.status, ex.submitted, ex.branch), ("submitted", True, expected_branch), ex)
        argv = parse_fake_log(log_file)[0]["argv"]
        self.assertEqual((argv[argv.index("--where") + 1], argv[argv.index("--base") + 1]), ("cloud", tip))

        self.git(worker, "checkout", "-q", "--detach", tip)
        verdict_doc = dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=digest, verdict="approve")
        (worker / orca_remote_mod.REVIEW_VERDICT_FILE).write_text(json.dumps(verdict_doc), encoding="utf-8")
        self.git(worker, "add", orca_remote_mod.REVIEW_VERDICT_FILE)
        self.git(worker, "commit", "-qm", "Review verdict")
        verdict_sha = self.git(worker, "rev-parse", "HEAD")
        self.git(worker, "push", "-q", "origin", f"HEAD:refs/heads/{expected_branch}")

        with patch.dict(os.environ, {"FAKE_LOG": str(log_file), "FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": verdict_sha}, clear=False):
            cres = remote_dispatch.collect_remote(ex, ledger=ledger, placement="agy_native_cloud", config_dir=self.config_dir, now=now + 10)
        self.assertEqual(cres.outcome, "pushed", cres)
        _, receipt, bad = dispatch.latest_node(ledger.read_events(), "rev-native")
        collected, _ = dispatch.driver_review(ledger.state_dir, "rev-native", receipt, bad, self.REPO, self.base_sha, tip, diff_sha256=digest)
        self.assertEqual(collected["verdict"], "approve")

    def test_report_refusal_verified_release_and_undelivered_tracking(self) -> None:
        self.assertIn("agy_native_cloud", exec_local_report._KNOWN_REMOTE_PLACEMENTS)
        ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id="term-native-1",
            lane="agy_native_cloud", node_id="n-rep", task_id="t-rep", attempt_id=1, node_type="implement",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1", family="google",
            target_repo_key=self.REPO, base_sha=self.base_sha, branch="workro/t-rep", fence=1,
        )
        refused = exec_local_report.record_worker_report(ex, {"verdict": "ok"}, ledger=Ledger(str(self.root / "state-report")), now=1700000200.0)
        self.assertEqual((refused.status, refused.reason), ("rejected", "remote_collect_required"))

        write_repo_policy(self.config_dir, self.REPO)
        self.intake_plan_claim(item_ref="impl-1")
        self._write_local_exec(by_lane={"agy-native": {
            "script": "/path/to/agy-dispatch.sh", "host": "host-peer", "where": "cloud", "worktree": f"path:{self.repo_dir}",
        }})
        ledger = Ledger(self.state)
        sub_id = {"node": "impl-1", "graph": "impl-1", "node_type": "implement", "attempt": 1, "fence": 1,
                  "placement": "agy_native_cloud", "lane": "agy-native", "agent": "agy"}
        ledger.append_many([
            {**sub_id, "type": "route"},
            {**sub_id, "type": "submit", "state": "submitted", "status": "submitted", "sample_ref": "term_native_rel",
             "repo": self.REPO, "sha": self.base_sha, "branch": "workro/impl-1", "reason": remote_dispatch._host_binding("host-peer")},
            {**sub_id, "type": "unknown_submitted", "state": "unknown_submitted", "status": "needs_you",
             "sample_ref": "term_native_rel", "reason": "remote_dispatch_ssh_lost"},
        ])
        self.assertEqual(host_reservations.reserve(
            "agy_native_cloud", "cloud", "seat-native", 1, self.state, config_dir=self.config_dir, cap=1,
            now=1700000300.0, node_id="impl-1", task_id="impl-1", attempt_id=1, dispatch_id="term_native_rel",
        ), (True, None))

        live_resp = json.dumps({"ok": True, "result": {"terminal": {"handle": "term_native_rel", "connected": True, "writable": True, "exitCause": None}}})
        code_live, rows_live, _ = self.invoke("release", "impl-1", "--verify-stopped", "--reason", "check stop",
                                              runner=Mock(return_value=exec_local.CommandResult(0, live_resp, "")))
        self.assertEqual((code_live, rows_live[0]["released"], rows_live[0]["reason"], rows_live[0]["proof"]),
                         (1, False, "remote_terminal_live", "agy_terminal_show"))

        closed_resp = json.dumps({"ok": True, "result": {"terminal": {"handle": "term_native_rel", "connected": False, "writable": False, "exitCause": {"kind": "exited"}}}})
        closed_runner = Mock(return_value=exec_local.CommandResult(0, closed_resp, ""))
        code_ok, rows_ok, _ = self.invoke("release", "impl-1", "--verify-stopped", "--reason", "confirmed stop", runner=closed_runner)
        self.assertEqual((code_ok, rows_ok[0]["released"], rows_ok[0]["reason"]), (0, True, "operator_stopped"))
        argv = closed_runner.call_args.args[0]
        self.assertEqual((argv[0], argv[-2]), ("ssh", "host-peer"))
        self.assertEqual(shlex.split(argv[-1])[1:], ["orca", "terminal", "show", "--terminal", "term_native_rel", "--json"])

        stall_ledger = Ledger(str(self.root / "state-stall"))
        stall_base = {"node": "w-native", "graph": "w-native", "node_type": "implement", "attempt": 1, "fence": 1,
                      "placement": "agy_native_cloud", "lane": "agy-native", "agent": "agy", "sample_ref": "term_stall_native",
                      "repo": self.REPO, "sha": self.base_sha, "branch": "workro/w-native", "timestamp": 1700000400.0}
        stall_ledger.append_many([
            {**stall_base, "type": "submit", "state": "submitted", "status": "submitted"},
            {**stall_base, "type": "receipt", "state": "failed", "status": "failed", "reason": remote_dispatch.REMOTE_STALL_REASON, "exit_code": 1},
            {**stall_base, "type": "worker_release", "state": "released", "status": "stopped_and_released", "reason": remote_dispatch.REMOTE_STALL_REASON},
            {**stall_base, "type": "release", "status": "attempt_failed", "reason": remote_dispatch.REMOTE_STALL_REASON},
        ])
        with patch.object(remote_dispatch, "_ls_remote_commit", return_value=(None, "remote_commit_not_found")):
            undel = slot_hold.record_undelivered(stall_ledger, "w-native", self.config_dir)
        self.assertEqual(undel, remote_dispatch.REMOTE_STALL_REASON)
        self.assertTrue(any(ev.get("type") == "supervisor_message" and ev.get("status") == WRITER_NO_DELIVERY for ev in stall_ledger.read_events()))


if __name__ == "__main__":
    unittest.main()
