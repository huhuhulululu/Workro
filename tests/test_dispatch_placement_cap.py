"""Tests for per-placement in-flight dispatch caps in workro.dispatch."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro.ledger import Ledger

_FAKE_REMOTE_SCRIPT = "/opt/workro-example/bin/agy-dispatch.sh"
_PLACEMENT_CAP_KEY = "max_inflight_dispatches_by_placement"


class PlacementCapUnitTests(unittest.TestCase):
    """Unit tests for per-placement counting and limits.json cap parsing."""

    def test_count_inflight_dispatches_tracks_placements_and_receipt_lifecycle(self) -> None:
        events = [
            # Local standard lane (via route + submit).
            {"type": "route", "node": "n-loc-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker"},
            {"type": "submit", "node": "n-loc-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_l1", "placement": "local_orca_worker"},
            # Local operator custom lane id resolved through its route event.
            {"type": "route", "node": "n-loc-2", "attempt": 1, "fence": 1, "placement": "local", "lane": "synth-codex-lane"},
            {"type": "submit", "node": "n-loc-2", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_l2", "placement": "synth-codex-lane"},
            # Local audit lane with sample_ref=None, later cleared by bound terminal receipt.
            {"type": "route", "node": "n-aud-1", "attempt": 1, "fence": 1, "placement": "local", "lane": "local_audit"},
            {"type": "submit", "node": "n-aud-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "placement": "local_audit"},
            {"type": "receipt", "node": "n-aud-1", "attempt": 1, "fence": 1, "state": "completed", "status": "completed", "exit_code": 0, "placement": "local_audit"},
            # Remote placement agy_cloud with backpressure receipt (must stay inflight).
            {"type": "route", "node": "n-cld-1", "attempt": 1, "fence": 1, "placement": "agy_cloud", "lane": "agy-cloud"},
            {"type": "submit", "node": "n-cld-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_c1", "placement": "agy_cloud", "lane": "agy-cloud"},
            {"type": "receipt", "node": "n-cld-1", "attempt": 1, "fence": 1, "state": "retryable_failed", "status": "backpressure", "exit_code": 20, "sample_ref": "term_c1", "placement": "agy_cloud"},
            # Remote placement without preceding route event (synthetic minimal submit).
            {"type": "submit", "node": "n-vm-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_v1", "placement": "vm_pro"},
            # Lease release + re-claim never frees an occupied slot on its placement.
            {"type": "release", "node": "n-cld-1", "fence": 1, "reason": "lease_expired"},
            {"type": "claim", "node": "n-cld-1", "attempt": 2, "fence": 2, "status": "claimed"},
            # Legacy/placement-less submit counts in total only.
            {"type": "submit", "node": "n-legacy", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_old"},
        ]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 5)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="local"), 2)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="agy_cloud"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="vm_pro"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="cursor_cloud"), 0)
        self.assertEqual(
            workro_dispatch.count_inflight_dispatches_by_placement(events),
            {"local": 2, "agy_cloud": 1, "vm_pro": 1},
        )

    def test_folded_plane_cap_blocks_cloud_while_remote_cap_remains(self) -> None:
        def submit(node: str, placement: str) -> dict:
            return {
                "type": "submit", "node": node, "attempt": 1, "fence": 1,
                "state": "submitted", "status": "submitted", "sample_ref": node,
                "placement": placement,
            }

        events = [submit("c1", "cursor_cloud"), submit("c2", "agy_cloud")]
        caps = {"cloud": 2, "remote": 5, "vm": 3, "local": 6}
        self.assertTrue(workro_dispatch._inflight_cap_exceeded(events, "cursor_cloud", 99, caps, None, {}))
        self.assertFalse(workro_dispatch._inflight_cap_exceeded(events, "vm_pro", 99, caps, None, {}))

    def test_unknown_submitted_keeps_placement_occupied_even_after_receipt_or_rogue_route(self) -> None:
        events = [
            # Submit on agy_cloud -> rogue post-submit route to local -> unknown_submitted without placement.
            {"type": "route", "node": "n-c", "attempt": 1, "fence": 1, "placement": "agy_cloud", "lane": "agy-cloud"},
            {"type": "submit", "node": "n-c", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "term_1", "placement": "agy_cloud", "lane": "agy-cloud"},
            {"type": "route", "node": "n-c", "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker"},
            {"type": "unknown_submitted", "node": "n-c", "attempt": 1, "fence": 1, "reason": "collect_timeout"},
            # Local custom lane submit -> terminal receipt -> cleanup failure appends unknown_submitted.
            {"type": "route", "node": "n-l", "attempt": 1, "fence": 1, "placement": "local", "lane": "synth-codex-lane"},
            {"type": "submit", "node": "n-l", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_1", "placement": "synth-codex-lane"},
            {"type": "receipt", "node": "n-l", "attempt": 1, "fence": 1, "state": "failed", "status": "failed", "exit_code": 1, "sample_ref": "ctx_1", "placement": "synth-codex-lane"},
            {"type": "unknown_submitted", "node": "n-l", "attempt": 1, "fence": 1, "reason": "release_failed", "placement": "synth-codex-lane"},
        ]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 2)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="agy_cloud"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="local"), 1)
        self.assertEqual(
            workro_dispatch.count_inflight_dispatches_by_placement(events),
            {"agy_cloud": 1, "local": 1},
        )

    def test_load_inflight_caps_accepts_absent_flat_wrapped_and_empty_maps(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            limits_path = cfg_dir / "limits.json"
            base = {
                "freshness_s": {"value": 600},
                "local_workers": {"value": [2, 3]},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12},
            }
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir)}):
                # Absent placement map leaves the plane defaults in effect.
                self.assertEqual(workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY, _PLACEMENT_CAP_KEY)
                limits_path.write_text(json.dumps(base), encoding="utf-8")
                plane_caps = base["plane_caps"]["value"]
                self.assertEqual(workro_dispatch._load_inflight_caps(), (12, plane_caps, None))
                self.assertEqual(workro_dispatch._load_max_inflight_dispatches(), (12, None))

                # Flat map + explicit total.
                limits_path.write_text(
                    json.dumps({**base, "max_inflight_dispatches": 6, workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"local": 3, "agy_cloud": 5}}),
                    encoding="utf-8",
                )
                self.assertEqual(workro_dispatch._load_inflight_caps(), (6, dict(plane_caps, agy_cloud=5), None))

                # {value, source} wrapper map.
                limits_path.write_text(
                    json.dumps({
                        **base,
                        "max_inflight_dispatches": {"value": 4, "source": "ops"},
                        workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {
                            "value": {"local": 2, "agy_cloud": 5},
                            "source": "ops",
                        },
                    }),
                    encoding="utf-8",
                )
                self.assertEqual(workro_dispatch._load_inflight_caps(), (4, dict(plane_caps, local=2, agy_cloud=5), None))

                # Empty map is valid and applies no placement caps.
                limits_path.write_text(
                    json.dumps({**base, workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {}}),
                    encoding="utf-8",
                )
                self.assertEqual(workro_dispatch._load_inflight_caps(), (12, plane_caps, None))

                limits_path.write_text(
                    json.dumps({
                        **base,
                        "local_workers": [1, 1],
                        "plane_caps": {"value": {"local": 1, "remote": 2, "cloud": 3, "vm": 4}, "source": "ops"},
                        workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"local": 3, "agy_cloud": 2},
                    }),
                    encoding="utf-8",
                )
                self.assertEqual(
                    workro_dispatch._load_inflight_caps(),
                    (10, {"local": 1, "agy_cloud": 2, "remote": 2, "cloud": 3, "vm": 4}, None),
                )

                limits_path.write_text(
                    json.dumps({**base, "plane_caps": {"value": dict(plane_caps, local=-1)}}),
                    encoding="utf-8",
                )
                self.assertEqual(
                    workro_dispatch._load_inflight_caps(),
                    (None, None, "invalid threshold in limits.json: plane_caps.value: local must be a positive integer"),
                )

    def test_load_inflight_caps_fails_closed_on_malformed_map(self) -> None:
        bad_maps = (
            ("null", None),
            ("int", 3),
            ("bool", True),
            ("str", "local"),
            ("list", ["local"]),
            ("zero_cap", {"local": 0}),
            ("negative_cap", {"local": -2}),
            ("bool_true_cap", {"local": True}),
            ("bool_false_cap", {"local": False}),
            ("float_cap", {"local": 2.0}),
            ("str_cap", {"local": "2"}),
            ("null_cap", {"local": None}),
            ("list_cap", {"local": [2]}),
            ("nested_entry_dict", {"local": {"value": 2}}),
            ("empty_key", {"": 2}),
            ("whitespace_key", {"   ": 2}),
            ("padded_key", {" local": 2}),
            ("space_in_key", {"agy cloud": 2}),
            ("newline_in_key", {"local\n": 2}),
            ("wrapper_scalar_value", {"value": 3}),
            ("wrapper_null_value", {"value": None}),
            ("wrapper_list_value", {"value": [1, 2]}),
            ("wrapper_mixed_sibling", {"value": {"local": 1}, "agy_cloud": 2}),
            ("wrapper_bad_source", {"value": {"local": 1}, "source": 123}),
            ("wrapper_missing_value", {"source": "ops"}),
            ("one_bad_entry_among_valid", {"local": 3, "agy_cloud": 0}),
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            limits_path = cfg_dir / "limits.json"
            base = {
                "freshness_s": {"value": 600},
                "local_workers": {"value": [2, 3]},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12},
                "max_inflight_dispatches": 5,
            }
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir)}):
                for label, bad_val in bad_maps:
                    with self.subTest(bad_map=label):
                        limits_path.write_text(
                            json.dumps({**base, workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: bad_val}),
                            encoding="utf-8",
                        )
                        total_cap, pl_caps, err = workro_dispatch._load_inflight_caps()
                        self.assertIsNone(total_cap)
                        self.assertIsNone(pl_caps)
                        self.assertEqual(err, "invalid threshold in limits.json")
                        self.assertEqual(
                            workro_dispatch._load_max_inflight_dispatches(),
                            (None, "invalid threshold in limits.json"),
                        )


class PlacementCapDispatchFlowTests(CliFlowMixin, unittest.TestCase):
    """End-to-end dispatch tests for per-placement + total caps."""

    def setUp(self) -> None:
        super().setUp()
        self.spec_file.write_text("# Task\nSynthetic placement cap task.\n", encoding="utf-8")
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["group_members"]["openai"] = ["acct-a1", "acct-a2", "acct-a3", "acct-a4", "acct-a5"]
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_dispatch"] = {
            "script": _FAKE_REMOTE_SCRIPT,
            "host": "synth-remote-host",
            "worktree": f"id:wt-1::{self.repo_dir}",
            "where": "cloud",
            "wait_timeout_s": 5400,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        # Raise local_workers soft/hard thresholds so exec_local saturation does not mask dispatch inflight caps.
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"] = {"value": [6, 8], "source": "default-unsourced"}
        limits["plane_caps"]["value"]["local"] = 8
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _set_limits(self, *, total=None, by_placement=None) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        if total is None:
            limits.pop("max_inflight_dispatches", None)
        else:
            limits["max_inflight_dispatches"] = total
        if by_placement is None:
            limits.pop(_PLACEMENT_CAP_KEY, None)
        else:
            limits[_PLACEMENT_CAP_KEY] = by_placement
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _make_split(self, node_ids) -> list:
        return [
            {
                "id": nid,
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": [f"src/{nid}.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            }
            for nid in node_ids
        ]

    def _claim_and_route(self, node_id: str, *, placement: str, lane: str, account: str = "acct-a1") -> None:
        ledger = Ledger(self.state)
        evs = ledger.read_events()
        claim = next(
            (e for e in reversed(evs) if e.get("type") == "claim" and e.get("node") == node_id and e.get("status") not in ("heartbeat", "write_ahead")),
            None,
        )
        if claim is None:
            code, rows, _ = self.invoke("next")
            self.assertEqual((code, rows[0]["node"]), (0, node_id))
            fence = rows[0]["fence"]
            attempt = rows[0]["attempt"]
        else:
            fence = claim["fence"]
            attempt = claim["attempt"]
        ledger.append({
            "type": "route",
            "node": node_id,
            "attempt": attempt,
            "fence": fence,
            "lane": lane,
            "placement": placement,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": account,
            "family": "openai",
            "single_legal_candidate": True,
            "reason": "routed",
        })

    def _make_dual_runner(self, *, dispatch_id: str = "ctx_cap_0001", remote_term: str = "term_cap_0001", remote_branch: str = "workro/remote-1"):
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
                return exec_local.CommandResult(0, f"terminal={remote_term} branch={remote_branch}\n", "")
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner, calls

    def _commit_worktree_change(self, worktree_path: str, rel_path: str, content: str) -> str:
        wt = Path(worktree_path).resolve()
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_placement_cap_blocks_same_placement_allows_other_and_total_still_enforced(self) -> None:
        # Total cap 3, local cap 1, agy_cloud cap 2.
        self._set_limits(total=3, by_placement={"local": 1, "agy_cloud": 2})
        self.intake_plan_claim(
            item_ref="item-pl-cap",
            draft_split=self._make_split(["loc-1", "loc-2", "cld-1", "cld-2", "cld-3", "remote-1"]),
        )
        self._claim_and_route("loc-1", placement="local", lane="local_orca_worker", account="acct-a1")
        self._claim_and_route("loc-2", placement="local", lane="local_orca_worker", account="acct-a2")
        self._claim_and_route("cld-1", placement="agy_cloud", lane="agy-cloud", account="acct-a3")
        self._claim_and_route("cld-2", placement="agy_cloud", lane="agy-cloud", account="acct-a4")
        self._claim_and_route("cld-3", placement="agy_cloud", lane="agy-cloud", account="acct-a5")
        self._claim_and_route("remote-1", placement="remote-a", lane="codex-remote", account="acct-a1")

        # 1. Dispatch loc-1 -> succeeds (local=1/1, total=1/3).
        r_l1, _ = self._make_dual_runner(dispatch_id="ctx_loc_1")
        code, rows, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(code, 0, rows)
        loc1_wt = rows[0]["worktree_path"]

        # 2. Dispatch loc-2 -> refused with workro_inflight_cap (local=1>=1 even though total=1<3), zero writes.
        before = self.ledger_bytes()
        r_l2, calls_l2 = self._make_dual_runner(dispatch_id="ctx_loc_2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # 3. Dispatch cld-1 on agy_cloud -> succeeds (agy_cloud=1/2, total=2/3).
        r_c1, _ = self._make_dual_runner(remote_term="term_c1", remote_branch="workro/cld-1")
        code_c1, rows_c1, _ = self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)
        self.assertEqual(code_c1, 0, rows_c1)

        # 4. Dispatch cld-2 on agy_cloud -> succeeds (agy_cloud=2/2, total=3/3).
        r_c2, _ = self._make_dual_runner(remote_term="term_c2", remote_branch="workro/cld-2")
        code_c2, rows_c2, _ = self.invoke("dispatch", "cld-2", "--spec-file", str(self.spec_file), runner=r_c2)
        self.assertEqual(code_c2, 0, rows_c2)

        # 5. Total is now 3/3: even an unmapped placement (remote-a, 0 inflight) is refused with workro_inflight_cap.
        before = self.ledger_bytes()
        runner, calls = self._make_dual_runner(remote_term="term_r1", remote_branch="workro/remote-1")
        code, rows, _ = self.invoke("dispatch", "remote-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls, [])

        # 6. Complete loc-1 -> frees local slot and drops total to 2/3.
        self._commit_worktree_change(loc1_wt, "src/loc-1.py", "VALUE = 'loc-1'\n")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_loc_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "loc-1", "--file", str(self.report_file))[0], 0)

        # 7. cld-3 is STILL refused because agy_cloud is 2/2 (even though total is now 2/3).
        before = self.ledger_bytes()
        r_c3, calls_c3 = self._make_dual_runner(remote_term="term_c3", remote_branch="workro/cld-3")
        code_c3, rows_c3, _ = self.invoke("dispatch", "cld-3", "--spec-file", str(self.spec_file), runner=r_c3)
        self.assertEqual((code_c3, rows_c3[0]["dispatched"], rows_c3[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_c3, [])

        # 8. Meanwhile loc-2 now SUCCEEDS because local=0/1 and total=2/3!
        code_l2_ok, rows_l2_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual(code_l2_ok, 0, rows_l2_ok)
        self.assertTrue(rows_l2_ok[0]["dispatched"])

    def test_total_cap_refuses_even_when_placement_is_below_its_own_cap(self) -> None:
        # Total cap 2, but both local and agy_cloud have placement cap 5.
        self._set_limits(total=2, by_placement={"local": 5, "agy_cloud": 5})
        self.intake_plan_claim(item_ref="item-tot", draft_split=self._make_split(["loc-1", "cld-1", "cld-2"]))
        self._claim_and_route("loc-1", placement="local", lane="local_orca_worker", account="acct-a1")
        self._claim_and_route("cld-1", placement="agy_cloud", lane="agy-cloud", account="acct-a2")
        self._claim_and_route("cld-2", placement="agy_cloud", lane="agy-cloud", account="acct-a3")

        r1, _ = self._make_dual_runner(dispatch_id="ctx_t_1")
        self.assertEqual(self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r1)[0], 0)
        r2, _ = self._make_dual_runner(remote_term="term_t_1", remote_branch="workro/cld-1")
        self.assertEqual(self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r2)[0], 0)

        # Total=2/2 while agy_cloud=1/5 -> must refuse with workro_inflight_cap.
        before = self.ledger_bytes()
        r3, calls3 = self._make_dual_runner(remote_term="term_t_2", remote_branch="workro/cld-2")
        code3, rows3, _ = self.invoke("dispatch", "cld-2", "--spec-file", str(self.spec_file), runner=r3)
        self.assertEqual((code3, rows3[0]["dispatched"], rows3[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls3, [])

    def test_custom_operator_local_lane_counts_toward_local_placement_cap(self) -> None:
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"][0]["id"] = "synth-codex-lane"
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        self._set_limits(total=4, by_placement={"value": {"local": 1, "agy_cloud": 3}, "source": "ops"})

        self.intake_plan_claim(item_ref="item-custom", draft_split=self._make_split(["loc-1", "loc-2"]))
        self._claim_and_route("loc-1", placement="local", lane="synth-codex-lane", account="acct-a1")
        self._claim_and_route("loc-2", placement="local", lane="synth-codex-lane", account="acct-a2")

        r1, _ = self._make_dual_runner(dispatch_id="ctx_cust_1")
        c1, rows1, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r1)
        self.assertEqual(c1, 0, rows1)
        # Verify submit event carries the operator lane id (not literal "local") while cap still counts it as "local".
        sub_ev = next(e for e in Ledger(self.state).read_events() if e["type"] == "submit" and e["node"] == "loc-1")
        self.assertEqual(sub_ev["placement"], "synth-codex-lane")

        before = self.ledger_bytes()
        r2, calls2 = self._make_dual_runner(dispatch_id="ctx_cust_2")
        c2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r2)
        self.assertEqual((c2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls2, [])

    def test_absent_placement_map_still_enforces_plane_cap(self) -> None:
        self._set_limits(total=None, by_placement=None)
        path = self.config_dir / "limits.json"
        limits = json.loads(path.read_text())
        limits["local_workers"] = [3, 3]
        limits["plane_caps"]["value"]["local"] = 3
        path.write_text(json.dumps(limits))
        self.intake_plan_claim(item_ref="item-absent", draft_split=self._make_split(["n-1", "n-2", "n-3", "n-4"]))
        for idx, nid in enumerate(("n-1", "n-2", "n-3", "n-4"), 1):
            self._claim_and_route(nid, placement="local", lane="local_orca_worker", account=f"acct-a{idx}")

        for idx, nid in enumerate(("n-1", "n-2", "n-3"), 1):
            r, _ = self._make_dual_runner(dispatch_id=f"ctx_def_{idx}")
            code, rows, _ = self.invoke("dispatch", nid, "--spec-file", str(self.spec_file), runner=r)
            self.assertEqual(code, 0, rows)

        before = self.ledger_bytes()
        r4, calls4 = self._make_dual_runner(dispatch_id="ctx_def_4")
        code4, rows4, _ = self.invoke("dispatch", "n-4", "--spec-file", str(self.spec_file), runner=r4)
        self.assertEqual((code4, rows4[0]["dispatched"], rows4[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls4, [])

    def test_malformed_placement_map_refuses_dispatch_closed_with_zero_writes(self) -> None:
        cases = (
            ("non_dict_list", ["local"]),
            ("zero_entry_on_other_placement", {"local": 3, "agy_cloud": 0}),
            ("bool_entry", {"local": True}),
            ("float_entry", {"local": 1.5}),
            ("str_entry", {"local": "2"}),
            ("bad_key_whitespace", {" local ": 2}),
            ("bad_wrapper_scalar", {"value": 3}),
        )
        for label, bad_map in cases:
            with self.subTest(malformed=label):
                self.tearDown()
                self.setUp()
                self._set_limits(total=5, by_placement=bad_map)
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                self._claim_and_route("impl-1", placement="local", lane="local_orca_worker", account="acct-a1")
                before = self.ledger_bytes()
                runner, calls = self._make_dual_runner()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual((code, rows[0]["dispatched"]), (1, False))
                self.assertEqual(rows[0]["reason"], "invalid threshold in limits.json")
                self.assertEqual(self.ledger_bytes(), before)
                self.assertEqual(calls, [])

    def test_under_lock_recheck_enforces_placement_cap_on_concurrent_submit(self) -> None:
        real_read = workro_dispatch.read_regular_text
        for mode, placement, lane in (
            ("local_race", "local", "local_orca_worker"),
            ("remote_race", "agy_cloud", "agy-cloud"),
        ):
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                self._set_limits(total=5, by_placement={"local": 1, "agy_cloud": 1})
                self.intake_plan_claim(item_ref="item-race", draft_split=self._make_split(["n-1", "n-2"]))
                self._claim_and_route("n-1", placement=placement, lane=lane, account="acct-a1")
                self._claim_and_route("n-2", placement=placement, lane=lane, account="acct-a2")
                ledger = Ledger(self.state)
                post_hook_bytes = []

                def hooked_read(path: str) -> str:
                    text = real_read(path)
                    # Simulate concurrent submit on the same placement between initial check and lock re-acquire.
                    ev = {
                        "type": "submit",
                        "node": "n-2",
                        "attempt": 1,
                        "fence": 2,
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": "ctx_race_other",
                        "placement": lane if placement == "local" else placement,
                    }
                    if placement != "local":
                        ev["lane"] = lane
                    ledger.append(ev)
                    post_hook_bytes.append(self.ledger_bytes())
                    return text

                runner, calls = self._make_dual_runner(dispatch_id="ctx_race_1", remote_term="term_race_1", remote_branch="workro/n-1")
                with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
                    code, rows, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner)

                self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "workro_inflight_cap"))
                self.assertEqual(len(post_hook_bytes), 1)
                self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
