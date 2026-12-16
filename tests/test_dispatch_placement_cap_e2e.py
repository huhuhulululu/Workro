"""End-to-end tests for per-placement in-flight dispatch caps through the real CLI dispatch entry."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Optional
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro import policy
from workro.ledger import Ledger, validate_event

_FAKE_REMOTE_SCRIPT = "/opt/workro-example/bin/agy-dispatch.sh"
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"
_ACCOUNTS = ("acct-a1", "acct-a2", "acct-a3", "acct-a4", "acct-a5", "acct-a6")


class DispatchPlacementCapE2ETests(CliFlowMixin, unittest.TestCase):
    """Real CLI dispatch-entry E2E coverage for per-placement and total in-flight caps."""

    def setUp(self) -> None:
        self._env_tmp = tempfile.TemporaryDirectory()
        self._env_root = Path(os.path.realpath(self._env_tmp.name))
        self.home_dir = self._env_root / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self._home_patch = patch.dict(os.environ, {"HOME": str(self.home_dir)})
        self._home_patch.start()
        try:
            super().setUp()
        except BaseException:
            self._home_patch.stop()
            self._env_tmp.cleanup()
            raise

        self.root = Path(os.path.realpath(str(self.root)))
        self.state = os.path.realpath(self.state)
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self._state_patch = patch.dict(
            os.environ,
            {
                "WORKRO_CONFIG_DIR": str(self.config_dir),
                "WORKRO_STATE_DIR": self.state,
            },
        )
        self._state_patch.start()

        self.spec_file.write_text("# Task\nSynthetic E2E placement cap task.\n", encoding="utf-8")
        self._configure_multi_placement_operator_files()

    def tearDown(self) -> None:
        self._state_patch.stop()
        try:
            super().tearDown()
        finally:
            self._home_patch.stop()
            self._env_tmp.cleanup()

    def _configure_multi_placement_operator_files(self) -> None:
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["group_members"]["openai"] = list(_ACCOUNTS)
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")

        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "build_local", "placement_constraint": "host:local"},
                {"name": "build_cloud", "placement_constraint": "host:agy_cloud"},
                {"name": "build_cursor", "placement_constraint": "host:cursor_cloud"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "local_orca_worker",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "local",
                    "priority": 1,
                    "key": "direct",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
                {
                    "id": "agy-cloud-codex",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "agy_cloud",
                    "priority": 1,
                    "key": "direct",
                    "status": "live",
                    "entry": "scripts/cloud/agy-dispatch.sh",
                    "submit_point": "remote_dispatch_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
                {
                    "id": "cursor-cloud-codex",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "cursor_cloud",
                    "priority": 1,
                    "key": "direct",
                    "status": "live",
                    "entry": "scripts/cloud/agy-dispatch.sh",
                    "submit_point": "remote_dispatch_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
                {
                    "id": "local_audit",
                    "agent": "claude",
                    "account_lane": "claude",
                    "placement": "local",
                    "priority": 1,
                    "key": "direct",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
            ],
        }
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")

        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["repos"] = {self.REPO: str(self.repo_dir)}
        local_exec["remote_dispatch"] = {
            "script": _FAKE_REMOTE_SCRIPT,
            "host": "synth-remote-host",
            "worktree": f"id:wt-1::{self.repo_dir}",
            "where": "cloud",
            "wait_timeout_s": 60,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        repo_pol = {
            "version": 1,
            "repos": {self.REPO: {"local_only": False, "repo_class": "normal"}},
            "legacy_policy": legacy,
        }
        repo_pol["sha256"] = policy.policy_digest(repo_pol)
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}),
            encoding="utf-8",
        )
        (self.config_dir / "repo-policy.json").write_text(json.dumps(repo_pol), encoding="utf-8")

        # Keep exec_local saturation limits above the dispatch caps under test.
        self._set_limits(total=5, by_placement={"local": 1})

    def _set_limits(self, *, total=5, by_placement=None) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"] = {"value": [6, 8], "source": "default-unsourced"}
        limits["plane_caps"]["value"]["local"] = 8
        if total is None:
            limits.pop("max_inflight_dispatches", None)
        else:
            limits["max_inflight_dispatches"] = total
        if by_placement is None:
            limits.pop(_PLACEMENT_CAP_KEY, None)
        else:
            limits[_PLACEMENT_CAP_KEY] = by_placement
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _snapshot_for(self, account: str = "acct-a1") -> dict:
        snap = self.fresh_snapshot()
        snap["accounts"][0]["account"] = account
        return snap

    def _make_split(self, node_specs) -> list:
        split = []
        for nid, stage in node_specs:
            split.append(
                {
                    "id": nid,
                    "type": "implement",
                    "stage": stage,
                    "risk": "small",
                    "hard_deps": [],
                    "owned_files": [f"src/{nid}.py"],
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    "data": {},
                }
            )
        return split

    def _intake_plan_claim_and_route_all(self, item_ref: str, node_specs) -> None:
        first_claim = self.intake_plan_claim(item_ref=item_ref, draft_split=self._make_split(node_specs))
        claimed_nodes = [first_claim["node"]]
        for _ in range(len(node_specs) - 1):
            code, rows, _ = self.invoke("next")
            self.assertEqual(code, 0, rows)
            claimed_nodes.append(rows[0]["node"])
        self.assertEqual(claimed_nodes, [nid for nid, _ in node_specs])

        expected_placement = {
            "build_local": "local",
            "build_cloud": "agy_cloud",
            "build_cursor": "cursor_cloud",
        }
        for idx, (nid, stage) in enumerate(node_specs):
            acct = _ACCOUNTS[idx % len(_ACCOUNTS)]
            with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for(acct)):
                rcode, rrows, _ = self.invoke("route", nid)
            self.assertEqual(rcode, 0, rrows)
            self.assertTrue(rrows[0]["routed"], rrows)
            self.assertEqual(rrows[0]["decision"]["placement"], expected_placement[stage])

    def _make_dual_runner(
        self,
        *,
        dispatch_id: str = "ctx_e2e_0001",
        remote_term: str = "term_e2e_0001",
        remote_branch: str = "workro/remote-e2e-1",
        wait_commit: Optional[str] = None,
    ):
        base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

        def runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "ssh":
                calls.append((cmd, cwd))
                proc = subprocess.run(
                    ["/bin/sh", "-c", cmd[-1]],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)
            if cmd and cmd[0] == _FAKE_REMOTE_SCRIPT:
                calls.append((cmd, cwd))
                if len(cmd) >= 2 and cmd[1] == "wait":
                    sha = wait_commit or self.base_sha
                    return exec_local.CommandResult(0, f"commit={sha}\n", "")
                return exec_local.CommandResult(0, f"terminal={remote_term} branch={remote_branch}\n", "")
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner, calls

    def _assert_all_ledger_events_valid(self) -> list:
        events = Ledger(self.state).read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        return events

    def _commit_worktree_change(self, worktree_path: str, rel_path: str, content: str) -> str:
        wt = Path(os.path.realpath(str(worktree_path)))
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_local_cap_refuses_second_local_allows_other_placement_and_releases_via_report(self) -> None:
        """limits.json {total: 5, local: 1}: second local refused, other placement proceeds, report releases slot."""
        self.assertEqual(os.environ["HOME"], os.path.realpath(str(self.home_dir)))
        self.assertEqual(self.state, os.path.realpath(self.state))

        self._set_limits(total=5, by_placement={"local": 1})
        self._intake_plan_claim_and_route_all(
            "item-e2e-local-cap",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
                ("loc-3", "build_local"),
                ("cld-1", "build_cloud"),
            ],
        )

        # 1. First local dispatch proceeds (local=1/1, total=1/5).
        r_l1, calls_l1 = self._make_dual_runner(dispatch_id="ctx_e2e_loc_1")
        code1, rows1, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(code1, 0, rows1)
        self.assertTrue(rows1[0]["dispatched"])
        self.assertEqual(rows1[0]["dispatch_outcome"], "dispatched")
        self.assertEqual(
            len([c for c, _ in calls_l1 if c[:3] == ["orca", "orchestration", "worker-start"]]),
            1,
        )

        # 2. Second concurrent local dispatch is refused with workro_inflight_cap, zero writes, zero runner calls.
        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_e2e_loc_2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual(
            (code2, rows2[0]["dispatched"], rows2[0]["dispatch_outcome"], rows2[0]["reason"]),
            (1, False, "refused", "workro_inflight_cap"),
        )
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # 3. Dispatch to another placement (agy_cloud) still proceeds (local=1/1, agy_cloud=1, total=2/5).
        r_c1, calls_c1 = self._make_dual_runner(remote_term="term_e2e_c1", remote_branch="workro/cld-1")
        code_c1, rows_c1, _ = self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)
        self.assertEqual(code_c1, 0, rows_c1)
        self.assertTrue(rows_c1[0]["dispatched"])
        self.assertEqual(rows_c1[0]["route"]["placement"], "agy_cloud")
        self.assertEqual(len([c for c, _ in calls_c1 if c[0] == _FAKE_REMOTE_SCRIPT]), 1)

        # Local is still full while cld-1 is also in-flight.
        before = self.ledger_bytes()
        code2_again, rows2_again, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code2_again, rows2_again[0]["dispatched"], rows2_again[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # 4. Release the first local slot via report (writes bound terminal receipt + worker_release).
        self._commit_worktree_change(rows1[0]["worktree_path"], "src/loc-1.py", "VALUE = 'loc-1'\n")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_e2e_loc_1", "exit_code": 0}), encoding="utf-8")
        rep_code, rep_rows, _ = self.invoke("report", "loc-1", "--file", str(self.report_file))
        self.assertEqual(rep_code, 0, rep_rows)
        self.assertTrue(rep_rows[0]["reported"])
        events_after_report = self._assert_all_ledger_events_valid()
        loc1_tail_types = [e["type"] for e in events_after_report if e.get("node") == "loc-1"][-2:]
        self.assertEqual(loc1_tail_types, ["receipt", "worker_release"])

        # 5. Next local dispatch (loc-2) now proceeds (local=1/1, agy_cloud=1, total=2/5).
        code2_ok, rows2_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual(code2_ok, 0, rows2_ok)
        self.assertTrue(rows2_ok[0]["dispatched"])
        self.assertEqual(
            len([c for c, _ in calls_l2 if c[:3] == ["orca", "orchestration", "worker-start"]]),
            1,
        )

        # 6. Third local dispatch (loc-3) is refused again now that loc-2 occupies the single local slot.
        before = self.ledger_bytes()
        r_l3, calls_l3 = self._make_dual_runner(dispatch_id="ctx_e2e_loc_3")
        code3, rows3, _ = self.invoke("dispatch", "loc-3", "--spec-file", str(self.spec_file), runner=r_l3)
        self.assertEqual((code3, rows3[0]["dispatched"], rows3[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l3, [])
        self._assert_all_ledger_events_valid()

    def test_total_cap_refuses_when_reached_across_placements_and_recovers_after_collect(self) -> None:
        """Five slots across local, agy_cloud and cursor_cloud hit the total cap."""
        self._set_limits(total=5, by_placement={"local": 1})
        path = self.config_dir / "limits.json"
        limits = json.loads(path.read_text())
        limits["plane_caps"]["value"].update(cloud=5, remote=5)
        path.write_text(json.dumps(limits))
        self._intake_plan_claim_and_route_all(
            "item-e2e-total-cap",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
                ("cld-1", "build_cloud"),
                ("cld-2", "build_cloud"),
                ("cld-3", "build_cloud"),
                ("cursor-1", "build_cursor"),
                ("cursor-2", "build_cursor"),
                ("cursor-3", "build_cursor"),
            ],
        )

        # Fill total=5 across three placements: 1 local + 2 agy_cloud + 2 cursor_cloud.
        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_tot_l1")
        rc_l1, rows_l1, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(rc_l1, 0, rows_l1)

        for idx, nid in enumerate(("cld-1", "cld-2"), 1):
            r_c, _ = self._make_dual_runner(remote_term=f"term_tot_c{idx}", remote_branch=f"workro/{nid}")
            c_rc, c_rows, _ = self.invoke("dispatch", nid, "--spec-file", str(self.spec_file), runner=r_c)
            self.assertEqual(c_rc, 0, c_rows)

        for idx, nid in enumerate(("cursor-1", "cursor-2"), 1):
            ledger = Ledger(self.state)
            route = workro_dispatch.latest_route_event(ledger.read_events(), nid)[1]
            ledger.append(dict(type="submit", node=nid, attempt=route["attempt"], fence=route["fence"],
                               placement=route["placement"], lane=route["lane"], status="submitted",
                               state="submitted", sample_ref=f"term_tot_v{idx}"))

        # Total is now 5/5: both cloud placements are refused even with a free cloud slot.
        for nid, term in (("cld-3", "term_tot_c3"), ("cursor-3", "term_tot_v3")):
            with self.subTest(blocked_node=nid):
                before = self.ledger_bytes()
                r_blk, calls_blk = self._make_dual_runner(remote_term=term, remote_branch=f"workro/{nid}")
                rc_blk, rows_blk, _ = self.invoke("dispatch", nid, "--spec-file", str(self.spec_file), runner=r_blk)
                self.assertEqual(
                    (rc_blk, rows_blk[0]["dispatched"], rows_blk[0]["reason"]),
                    (1, False, "workro_inflight_cap"),
                )
                self.assertEqual(self.ledger_bytes(), before)
                self.assertEqual(calls_blk, [])

        # Release one remote slot (cld-1) via real `workro collect` -> total drops to 4/5, local stays 1/1.
        r_col, _ = self._make_dual_runner(remote_term="term_tot_c1", remote_branch="workro/cld-1", wait_commit=self.base_sha)
        col_rc, col_rows, _ = self.invoke("collect", "cld-1", runner=r_col)
        self.assertEqual(col_rc, 0, col_rows)
        self.assertTrue(col_rows[0]["collected"])

        # Local is still 1/1 so loc-2 remains refused even though total is 4/5.
        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_tot_l2")
        rc_l2, rows_l2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((rc_l2, rows_l2[0]["dispatched"], rows_l2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # Another remote node (cld-3) can now take the freed total slot (total=5/5 again).
        r_c3, _ = self._make_dual_runner(remote_term="term_tot_c3", remote_branch="workro/cld-3")
        rc_c3, rows_c3, _ = self.invoke("dispatch", "cld-3", "--spec-file", str(self.spec_file), runner=r_c3)
        self.assertEqual(rc_c3, 0, rows_c3)
        self.assertTrue(rows_c3[0]["dispatched"])

        # Releasing loc-1 frees both the local slot (0/1) and one total slot (4/5), letting loc-2 proceed.
        self._commit_worktree_change(rows_l1[0]["worktree_path"], "src/loc-1.py", "VALUE = 'loc-1'\n")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_tot_l1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "loc-1", "--file", str(self.report_file))[0], 0)
        rc_l2_ok, rows_l2_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual(rc_l2_ok, 0, rows_l2_ok)
        self.assertTrue(rows_l2_ok[0]["dispatched"])
        self._assert_all_ledger_events_valid()

    def test_terminal_receipt_in_ledger_releases_local_slot_while_lease_release_and_backpressure_do_not(self) -> None:
        """Bound terminal receipt in ledger frees local slot; lease release or backpressure receipt does not."""
        self._set_limits(total=5, by_placement={"local": 1})
        self._intake_plan_claim_and_route_all(
            "item-e2e-receipt-release",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
            ],
        )

        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_rec_loc_1")
        self.assertEqual(self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)[0], 0)

        # Lease release + re-claim and non-terminal backpressure receipt must NOT free the occupied local slot.
        ledger = Ledger(self.state)
        ledger.append_many(
            [
                {"type": "release", "node": "loc-1", "fence": 1, "reason": "lease_expired"},
                {"type": "claim", "node": "loc-1", "attempt": 2, "fence": 3, "lease_until": 9999999999, "status": "claimed"},
                {
                    "type": "receipt",
                    "node": "loc-1",
                    "attempt": 1,
                    "fence": 1,
                    "state": "retryable_failed",
                    "status": "backpressure",
                    "exit_code": 20,
                    "sample_ref": "ctx_rec_loc_1",
                    "placement": "local_orca_worker",
                },
            ]
        )
        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_rec_loc_2")
        rc_blk, rows_blk, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((rc_blk, rows_blk[0]["dispatched"], rows_blk[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # Appending a bound terminal receipt (failed, exit_code=1) for attempt 1 frees the local slot.
        ledger.append(
            {
                "type": "receipt",
                "node": "loc-1",
                "attempt": 1,
                "fence": 1,
                "state": "failed",
                "status": "failed",
                "exit_code": 1,
                "sample_ref": "ctx_rec_loc_1",
                "placement": "local_orca_worker",
            }
        )
        rc_ok, rows_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual(rc_ok, 0, rows_ok)
        self.assertTrue(rows_ok[0]["dispatched"])
        self._assert_all_ledger_events_valid()

    def test_failed_worker_release_keeps_local_slot_occupied_while_remote_proceeds(self) -> None:
        """When worker-release fails (recording unknown_submitted), local stays capped while remote proceeds."""
        self._set_limits(total=5, by_placement={"local": 1})
        self._intake_plan_claim_and_route_all(
            "item-e2e-failed-release",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
                ("cld-1", "build_cloud"),
            ],
        )

        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_frel_loc_1")
        self.assertEqual(self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)[0], 0)

        base_runner, _ = self._make_dual_runner(dispatch_id="ctx_frel_loc_1")

        def failing_release_runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                return exec_local.CommandResult(1, "", "unsettled")
            if cmd[:3] == ["orca", "orchestration", "worker-stop"]:
                return exec_local.CommandResult(2, "", "stop_failed")
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_frel_loc_1", "exit_code": 1}), encoding="utf-8")
        rep_rc, rep_rows, _ = self.invoke(
            "report", "loc-1", "--file", str(self.report_file), runner=failing_release_runner
        )
        self.assertEqual(rep_rc, 1)
        self.assertEqual(rep_rows[0]["release_status"], "release_failed")
        self.assertTrue(rep_rows[0]["slot_kept"])
        ev_types = [e["type"] for e in Ledger(self.state).read_events() if e.get("node") == "loc-1"]
        self.assertEqual(ev_types[-3:], ["receipt", "worker_release", "unknown_submitted"])

        # Local slot remains occupied -> loc-2 refused with workro_inflight_cap.
        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_frel_loc_2")
        rc_l2, rows_l2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((rc_l2, rows_l2[0]["dispatched"], rows_l2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # Remote placement (agy_cloud) is unaffected and still proceeds.
        r_c1, _ = self._make_dual_runner(remote_term="term_frel_c1", remote_branch="workro/cld-1")
        rc_c1, rows_c1, _ = self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)
        self.assertEqual(rc_c1, 0, rows_c1)
        self.assertTrue(rows_c1[0]["dispatched"])
        self._assert_all_ledger_events_valid()

    def test_concurrent_submit_under_lock_recheck_refuses_second_local_dispatch(self) -> None:
        """Deterministic hook simulates concurrent local submit before lock re-acquire."""
        self._set_limits(total=5, by_placement={"value": {"local": 1}, "source": "ops"})
        self._intake_plan_claim_and_route_all(
            "item-e2e-race",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
            ],
        )

        real_read = workro_dispatch.read_regular_text
        ledger = Ledger(self.state)
        post_hook_bytes = []

        def inject_concurrent_local_submit(path: str) -> str:
            text = real_read(path)
            ledger.append(
                {
                    "type": "submit",
                    "node": "loc-2",
                    "attempt": 1,
                    "fence": 2,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": "ctx_race_loc_2",
                    "placement": "local_orca_worker",
                }
            )
            post_hook_bytes.append(self.ledger_bytes())
            return text

        r_l1, calls_l1 = self._make_dual_runner(dispatch_id="ctx_race_loc_1")
        with patch("workro.dispatch.read_regular_text", side_effect=inject_concurrent_local_submit):
            code, rows, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)

        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(len(post_hook_bytes), 1)
        self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
        self.assertEqual(calls_l1, [])
        self._assert_all_ledger_events_valid()

    def test_symlinked_temp_root_resolved_via_realpath_still_enforces_local_cap(self) -> None:
        """Simulates macOS symlinked temp dir resolved via os.path.realpath before dispatch."""
        link_root = self._env_root / "symlink-view"
        os.symlink(str(self.root), str(link_root))
        resolved_root = Path(os.path.realpath(str(link_root)))
        self.assertEqual(resolved_root, self.root)

        self._set_limits(total=5, by_placement={"local": 1})
        self._intake_plan_claim_and_route_all(
            "item-e2e-symlink",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
                ("cld-1", "build_cloud"),
            ],
        )

        spec_via_real = str(resolved_root / self.spec_file.name)
        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_sym_loc_1")
        code1, rows1, _ = self.invoke("dispatch", "loc-1", "--spec-file", spec_via_real, runner=r_l1)
        self.assertEqual(code1, 0, rows1)

        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_sym_loc_2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", spec_via_real, runner=r_l2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        r_c1, _ = self._make_dual_runner(remote_term="term_sym_c1", remote_branch="workro/cld-1")
        code_c1, rows_c1, _ = self.invoke("dispatch", "cld-1", "--spec-file", spec_via_real, runner=r_c1)
        self.assertEqual(code_c1, 0, rows_c1)
        self.assertTrue(rows_c1[0]["dispatched"])
        self._assert_all_ledger_events_valid()

    def test_custom_local_lane_id_routed_via_cli_counts_toward_local_cap(self) -> None:
        """Custom local lane id (not in LOCAL_LANES) still counts against the local placement cap."""
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes_doc["lanes"]:
            if lane["id"] == "local_orca_worker":
                lane["id"] = "synth-local-codex"
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        self._set_limits(total=5, by_placement={"local": 1})
        self._intake_plan_claim_and_route_all(
            "item-e2e-custom-lane",
            [
                ("loc-1", "build_local"),
                ("loc-2", "build_local"),
                ("cld-1", "build_cloud"),
            ],
        )

        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_cl_loc_1")
        code1, rows1, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(code1, 0, rows1)
        sub_ev = next(e for e in Ledger(self.state).read_events() if e["type"] == "submit" and e["node"] == "loc-1")
        self.assertEqual(sub_ev["placement"], "synth-local-codex")

        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_cl_loc_2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # Other placement still proceeds while custom local lane holds the local slot.
        r_c1, _ = self._make_dual_runner(remote_term="term_cl_c1", remote_branch="workro/cld-1")
        code_c1, rows_c1, _ = self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)
        self.assertEqual(code_c1, 0, rows_c1)
        self.assertTrue(rows_c1[0]["dispatched"])
        self._assert_all_ledger_events_valid()


if __name__ == "__main__":
    unittest.main()
