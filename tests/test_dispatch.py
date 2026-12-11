"""Tests for per-lane in-flight cap enforcement in dispatch_node (including under-lock recheck)."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import dispatch as workro_dispatch, exec_local
from workro.ledger import Ledger

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FAKE_REMOTE_SCRIPT = os.path.join(_REPO_ROOT, "tests", "fixtures", "remote_dispatch", "fake_agy_dispatch.sh")


class DispatchLaneCapUnderLockTests(CliFlowMixin, unittest.TestCase):
    def test_failed_lanes_survive_empty_attempt_and_pre_submit_refusal(self):
        from workro.dispatch import failed_lanes
        binding = {"node": "writer", "attempt": 1, "fence": 1, "sample_ref": "ctx_first"}
        events = [dict(binding, type="route", lane="lane-a"), dict(binding, type="submit", status="submitted"),
                  dict(binding, type="receipt", status="failed", exit_code=1),
                  {"type": "route", "node": "writer", "attempt": 2, "lane": "lane-unused"}]
        self.assertEqual(failed_lanes(events, "writer", 3), {"lane-a"})
        events.extend([{"type": "route", "node": "writer", "attempt": 3, "lane": "lane-b"},
                       {"type": "receipt", "node": "writer", "attempt": 3, "state": "before_submit_point"}])
        self.assertEqual(failed_lanes(events, "writer", 3), {"lane-a", "lane-b"})
        self.assertEqual(failed_lanes(events, "writer", 4), {"lane-a", "lane-b"})

        events.extend([
            dict(binding, type="dispatch_failed", status="pre_submit_failure", lane="lane-c"),
            dict(binding, type="dispatch_failed", status="pre_submit_failure", lane="lane-d", attempt=4, fence=4),
        ])
        router = unittest.mock.Mock(return_value={"placement": "local"})
        workro_dispatch.route_after_dispatch_failures(
            router, {"id": "writer"}, {}, {}, "now", events=events, fence=4, attempt=4,
            review_excluded_families={"openai", "anthropic"},
        )
        self.assertEqual(router.call_args.kwargs["excluded_lanes"], {"lane-a", "lane-b", "lane-c", "lane-d"})
        self.assertEqual(router.call_args.kwargs["review_excluded_families"], {"openai", "anthropic"})

    """Verify dispatch_node enforces max_inflight_dispatches_by_lane on pre-check and under-lock recheck."""

    def setUp(self) -> None:
        super().setUp()
        self.spec_file.write_text("# Task\nSynthetic per-lane cap task.\n", encoding="utf-8")
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["group_members"]["openai"] = ["acct-a1", "acct-a2", "acct-a3"]
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        base_lane = dict(lanes["lanes"][0])
        lanes["lanes"] = [
            dict(base_lane, id="lane-a", priority=0),
            dict(base_lane, id="lane-b", priority=1),
        ]
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_dispatch"] = {
            "script": _FAKE_REMOTE_SCRIPT,
            "host": "synth-remote-host",
            "worktree": "synth-wt/slot-1",
            "where": "cloud",
            "wait_timeout_s": 5400,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"] = {"value": [6, 8], "source": "default-unsourced"}
        limits["plane_caps"]["value"]["local"] = 8
        limits["max_inflight_dispatches"] = 6
        limits[workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY] = {"local": 4, "agy_cloud": 4}
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _set_lane_caps(self, by_lane) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        if by_lane is None:
            limits.pop(workro_dispatch.LANE_INFLIGHT_CAP_KEY, None)
        else:
            limits[workro_dispatch.LANE_INFLIGHT_CAP_KEY] = by_lane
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
            (
                e
                for e in reversed(evs)
                if e.get("type") == "claim"
                and e.get("node") == node_id
                and e.get("status") not in ("heartbeat", "write_ahead")
            ),
            None,
        )
        if claim is None:
            code, rows, _ = self.invoke("next")
            self.assertEqual((code, rows[0]["node"]), (0, node_id))
            fence, attempt = rows[0]["fence"], rows[0]["attempt"]
        else:
            fence, attempt = claim["fence"], claim["attempt"]
        ledger.append(
            {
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
            }
        )

    def _make_dual_runner(
        self,
        *,
        dispatch_id: str = "ctx_lane_0001",
        remote_term: str = "term_lane_0001",
        remote_branch: str = "workro/remote-1",
    ):
        base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

        def dual(cmd, **kwargs):
            if cmd and cmd[0] == _FAKE_REMOTE_SCRIPT:
                calls.append(list(cmd))
                out = json.dumps(
                    {
                        "state": "submitted",
                        "term_id": remote_term,
                        "branch": remote_branch,
                        "where": "cloud",
                        "reason": "submitted",
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
            return base_runner(cmd, **kwargs)

        return dual, calls

    def test_under_lock_recheck_enforces_per_lane_cap_on_concurrent_submit(self) -> None:
        real_read = workro_dispatch.read_regular_text
        for mode, placement, lane in (
            ("local_lane_race", "local", "lane-a"),
            ("remote_lane_race", "agy_cloud", "agy-lane-1"),
        ):
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                self._set_lane_caps({"value": {lane: 1}, "source": "ops"})
                self.intake_plan_claim(item_ref="item-lane-race", draft_split=self._make_split(["n-1", "n-2"]))
                self._claim_and_route("n-1", placement=placement, lane=lane, account="acct-a1")
                self._claim_and_route("n-2", placement=placement, lane=lane, account="acct-a2")
                ledger = Ledger(self.state)
                post_hook_bytes = []

                def hooked_read(path: str) -> str:
                    text = real_read(path)
                    # Concurrent submit on the same lane between initial read and under-lock recheck.
                    ev = {
                        "type": "submit",
                        "node": "n-2",
                        "attempt": 1,
                        "fence": 2,
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": "ctx_lane_race_other",
                        "placement": lane if placement == "local" else placement,
                    }
                    if placement != "local":
                        ev["lane"] = lane
                    ledger.append(ev)
                    post_hook_bytes.append(self.ledger_bytes())
                    return text

                runner, calls = self._make_dual_runner(
                    dispatch_id="ctx_lane_race_1",
                    remote_term="term_lane_race_1",
                    remote_branch="workro/n-1",
                )
                with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
                    code, rows, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner)

                self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "workro_inflight_cap"))
                self.assertEqual(len(post_hook_bytes), 1)
                self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
                self.assertEqual(calls, [])

    def test_concurrent_submit_on_other_lane_does_not_block_and_zero_cap_refuses(self) -> None:
        real_read = workro_dispatch.read_regular_text
        self._set_lane_caps({"lane-a": 1, "lane-b": 1})
        self.intake_plan_claim(item_ref="item-lane-other", draft_split=self._make_split(["n-1", "n-2"]))
        self._claim_and_route("n-1", placement="local", lane="lane-a", account="acct-a1")
        self._claim_and_route("n-2", placement="local", lane="lane-b", account="acct-a2")
        ledger = Ledger(self.state)

        def hooked_read(path: str) -> str:
            text = real_read(path)
            # Concurrent submit fills lane-b, leaving lane-a at 0/1.
            ledger.append(
                {
                    "type": "submit",
                    "node": "n-2",
                    "attempt": 1,
                    "fence": 2,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": "ctx_other_lane",
                    "placement": "lane-b",
                }
            )
            return text

        runner, _ = self._make_dual_runner(dispatch_id="ctx_lane_a_ok")
        with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
            code, rows, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"]), (0, True), rows)

        # A zero per-lane cap refuses immediately with zero writes.
        self.tearDown()
        self.setUp()
        self._set_lane_caps({"lane-a": 0})
        self.intake_plan_claim(item_ref="item-lane-zero", draft_split=self._make_split(["n-z"]))
        self._claim_and_route("n-z", placement="local", lane="lane-a", account="acct-a1")
        before = self.ledger_bytes()
        runner_z, calls_z = self._make_dual_runner(dispatch_id="ctx_lane_zero")
        code_z, rows_z, _ = self.invoke("dispatch", "n-z", "--spec-file", str(self.spec_file), runner=runner_z)
        self.assertEqual((code_z, rows_z[0]["dispatched"], rows_z[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_z, [])

    def test_cursor_cloud_review_not_reachable_from_dispatch_route(self) -> None:
        split = [
            {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
            {
                "id": "rev-1",
                "type": "review",
                "risk": "small",
                "hard_deps": ["impl-1"],
                "review_of": "impl-1",
                "owned_files": [],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
        ]
        self.intake_plan_claim(item_ref="item-rev-block", draft_split=split)
        ledger = Ledger(self.state)
        ledger.append_many(
            [
                {
                    "type": "submit",
                    "node": "impl-1",
                    "graph": "item-rev-block",
                    "attempt": 1,
                    "fence": 1,
                    "status": "submitted",
                    "state": "submitted",
                    "family": "openai",
                    "placement": "local",
                    "sample_ref": "ctx_impl1",
                },
                {
                    "type": "receipt",
                    "node": "impl-1",
                    "graph": "item-rev-block",
                    "attempt": 1,
                    "fence": 1,
                    "status": "completed",
                    "state": "completed",
                    "exit_code": 0,
                    "commit": "a" * 40,
                    "sample_ref": "ctx_impl1",
                },
            ]
        )
        code_n, rows_n, _ = self.invoke("next")
        self.assertEqual((code_n, rows_n[0]["node"]), (0, "rev-1"))
        rev_fence, rev_attempt = rows_n[0]["fence"], rows_n[0]["attempt"]
        ledger.append(
            {
                "type": "route",
                "node": "rev-1",
                "attempt": rev_attempt,
                "fence": rev_fence,
                "lane": "cursor-cloud",
                "placement": "cursor_cloud",
                "agent": "cursor",
                "model": "composer-2.5",
                "effort": "high",
                "account": "acct-c1",
                "family": "cursor",
            }
        )
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["ratings"].append(
            {
                "id": "rev-cursor",
                "source": "owner line",
                "task_type": "review",
                "agent": "cursor",
                "family": "cursor",
                "group": "cursor",
                "model": "composer-2.5",
                "effort": "high",
                "priority": 0,
            }
        )
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        before = self.ledger_bytes()
        runner, calls = self._make_dual_runner(dispatch_id="ctx_never")
        code, rows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "cloud_review_not_routed"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls, [])

    def test_plane_caps_enforced_per_plane_at_dispatch_time(self) -> None:
        # Configure ONLY plane_caps (no max_inflight_dispatches or max_inflight_dispatches_by_placement).
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits.pop("max_inflight_dispatches", None)
        limits.pop(workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY, None)
        limits["local_workers"] = {"value": [1, 1]}
        limits["plane_caps"] = {"value": {"local": 1, "remote": 2, "cloud": 1, "vm": 1}, "source": "ops"}
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

        self.intake_plan_claim(
            item_ref="item-plane-caps",
            draft_split=self._make_split(["loc-1", "loc-2", "cld-1", "vm-1", "cld-2"]),
        )
        self._claim_and_route("loc-1", placement="local", lane="lane-a", account="acct-a1")
        self._claim_and_route("loc-2", placement="local", lane="lane-b", account="acct-a2")
        self._claim_and_route("cld-1", placement="agy_cloud", lane="agy-lane-1", account="acct-a3")
        self._claim_and_route("vm-1", placement="vm_pro", lane="codex-vm", account="acct-a1")
        self._claim_and_route("cld-2", placement="agy_cloud", lane="agy-lane-1", account="acct-a2")

        def make_runner(dispatch_id: str = "ctx_p_1", term: str = "term_p_1", branch: str = "agy/remote-1"):
            base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

            def runner(cmd, **kwargs):
                if cmd and cmd[0] == _FAKE_REMOTE_SCRIPT:
                    calls.append(list(cmd))
                    return exec_local.CommandResult(0, f"terminal={term} branch={branch}\n", "")
                return base_runner(cmd, **kwargs)

            return runner, calls

        # 1. Local 1/1 succeeds (total=1/5).
        r_l1, _ = make_runner(dispatch_id="ctx_pl_l1")
        code, rows, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(code, 0, rows)

        # 2. Second local dispatch is refused below the total cap.
        before = self.ledger_bytes()
        r_l2, calls_l2 = make_runner(dispatch_id="ctx_pl_l2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # 3. Remote 1/2 (agy_cloud) and 2/2 (vm_pro) both succeed (total=3/5).
        r_c1, _ = make_runner(term="term_pl_c1", branch="agy/cld-1")
        self.assertEqual(self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)[0], 0)
        r_v1, _ = make_runner(term="term_pl_v1", branch="agy/vm-1")
        self.assertEqual(self.invoke("dispatch", "vm-1", "--spec-file", str(self.spec_file), runner=r_v1)[0], 0)

        # 4. Complete loc-1 -> frees local slot (total=2/5, local=0/1, remote=2/2).
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_pl_l1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "loc-1", "--file", str(self.report_file))[0], 0)

        # 5. Third remote dispatch is refused below the total cap.
        before = self.ledger_bytes()
        r_c2, calls_c2 = make_runner(term="term_pl_c2", branch="agy/cld-2")
        code_c2, rows_c2, _ = self.invoke("dispatch", "cld-2", "--spec-file", str(self.spec_file), runner=r_c2)
        self.assertEqual((code_c2, rows_c2[0]["dispatched"], rows_c2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_c2, [])

        # 6. Meanwhile loc-2 now succeeds (local=0/1, total=2/5).
        with patch.object(exec_local, "_count_ledger_submitted_unsettled", return_value=0):
            code_ok, rows_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code_ok, rows_ok[0]["dispatched"]), (0, True), rows_ok)


if __name__ == "__main__":
    unittest.main()
