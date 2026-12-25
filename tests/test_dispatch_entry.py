"""Package 2 tests: dispatch WAL, submit-once idempotency, stateless spec, and C3 recheck."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import cli
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro import host_reservations
from workro.ledger import Ledger, validate_event


class DispatchEntryTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.spec_file.write_text("# Task\nBounded spec from --spec-file only.\n", encoding="utf-8")
        # Allow both acct-a1 and acct-a2 for multi-attempt stateless spec tests.
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["group_members"]["openai"] = ["acct-a1", "acct-a2"]
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")

    def _snapshot_for(self, account: str = "acct-a1"):
        snap = self.fresh_snapshot()
        snap["accounts"][0]["account"] = account
        return snap

    def _prepare_routed_node(self, account: str = "acct-a1") -> None:
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for(account)):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)

    def _commit_worktree_change(
        self,
        worktree_path: str,
        rel_path: str = "src/app.py",
        content: str = "def answer():\n    return 42\n",
    ) -> str:
        wt = Path(worktree_path).resolve()
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_dispatch_writes_wal_before_runner_and_emits_one_submit(self) -> None:
        self._prepare_routed_node()
        observed_before_runner = []
        observed_spec_text = []

        def inspect_during_runner(cmd, _cwd, _env):
            raw_lines = Path(self.state, "ledger.jsonl").read_text(encoding="utf-8").splitlines()
            events_on_disk = [json.loads(line) for line in raw_lines if line.strip()]
            observed_before_runner.extend(
                ev for ev in events_on_disk
                if ev.get("type") == "claim" and ev.get("state") == "write_ahead" and ev.get("node") == "impl-1"
            )
            observed_spec_text.append(Path(cmd[cmd.index("--spec-file") + 1]).read_text(encoding="utf-8"))

        runner, calls = self.make_runner(on_worker_start=inspect_during_runner)
        code, rows, _ = self.invoke(
            "dispatch", "impl-1", "--spec-file", str(self.spec_file), "--branch", "feat/pkg2-demo", runner=runner
        )
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["dispatched"])
        self.assertEqual(rows[0]["dispatch_outcome"], "dispatched")
        self.assertEqual(rows[0]["branch"], "feat/pkg2-demo")

        self.assertEqual(len(observed_before_runner), 1)
        wal_ev = observed_before_runner[0]
        self.assertEqual((wal_ev["node"], wal_ev["graph"], wal_ev["attempt"], wal_ev["branch"]), ("impl-1", "impl-1", 1, "feat/pkg2-demo"))
        self.assertTrue(isinstance(wal_ev.get("dispatched_at"), str) and wal_ev["dispatched_at"].endswith("Z"))

        events = Ledger(self.state).read_events()
        submits = [ev for ev in events if ev["type"] == "submit"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0]["branch"], "feat/pkg2-demo")
        self.assertTrue(submits[0]["dispatched_at"].endswith("Z"))
        for ev in events:
            self.assertEqual(validate_event(ev), ev)

        self.assertIn("Bounded spec from --spec-file only.", observed_spec_text[0])
        self.assertEqual(observed_spec_text[0].strip().split("---\n")[-1].splitlines(), [
            "node_id: impl-1", "task_id: impl-1", "attempt_id: 1", "branch: feat/pkg2-demo",
        ])
        self.assertEqual(len([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]), 1)

    def test_lost_submit_response_unknown_submitted_and_duplicate_run_idempotent(self) -> None:
        cases = (
            ("timeout", subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5), None, "timed_out"),
            ("missing_dispatch_id", None, exec_local.CommandResult(0, json.dumps({"ok": True}), ""), "dispatch_failed"),
            ("nonzero_exit", None, exec_local.CommandResult(1, "", "boom"), "dispatch_failed"),
        )
        for label, exc, res_obj, expected_outcome in cases:
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                self._prepare_routed_node()
                runner, calls = self.make_runner(worker_start_exc=exc, worker_start_result=res_obj)

                code1, rows1, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code1, 1)
                self.assertFalse(rows1[0]["dispatched"])
                self.assertEqual(rows1[0]["status"], "unknown_submitted")
                self.assertEqual(rows1[0]["dispatch_outcome"], expected_outcome)

                events_after_1 = Ledger(self.state).read_events()
                bytes_after_1 = self.ledger_bytes()
                self.assertEqual(len([ev for ev in events_after_1 if ev["type"] == "submit"]), 1)
                self.assertEqual(len([ev for ev in events_after_1 if ev["type"] == "unknown_submitted"]), 1)
                self.assertFalse(any(ev["type"] == "receipt" for ev in events_after_1))
                _, status_rows, _ = self.invoke("status")
                self.assertNotEqual(status_rows[0]["nodes"]["impl-1"]["state"], "done")
                self.assertTrue(status_rows[0]["nodes"]["impl-1"]["unknown_submitted"])

                code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code2, 1)
                self.assertEqual(rows2[0]["reason"], "unknown_submitted")
                self.assertEqual(self.ledger_bytes(), bytes_after_1)
                self.assertEqual(len([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]), 1)

    def test_duplicate_dispatch_after_successful_submit_calls_runner_once(self) -> None:
        self._prepare_routed_node()
        runner, calls = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        before_bytes = self.ledger_bytes()

        code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code2, 1)
        self.assertEqual(rows2[0]["reason"], "prior_attempt_pending_submit")
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(len([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]), 1)

    def test_stateless_spec_no_copy_from_prior_route_and_missing_lane_or_account_refuses(self) -> None:
        self._prepare_routed_node(account="acct-a1")
        ledger = Ledger(self.state)
        ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "requeue"})
        self.assertEqual(self.invoke("next")[1][0]["fence"], 2)
        runner, calls = self.make_runner()

        for missing_key, ev_body, expected_reason in (
            ("lane", {"placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a2", "family": "openai"}, "missing_route_lane"),
            ("account", {"lane": "local_orca_worker", "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high", "family": "openai"}, "missing_route_account"),
        ):
            with self.subTest(missing=missing_key):
                ledger.append({"type": "route", "node": "impl-1", "fence": 2, "single_legal_candidate": True, "reason": "routed", **ev_body})
                before_bytes = self.ledger_bytes()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(calls, [])

        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a2")):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)
        captured = []
        runner2, _ = self.make_runner(
            on_worker_start=lambda cmd, _c, _e: captured.append(Path(cmd[cmd.index("--spec-file") + 1]).read_text(encoding="utf-8"))
        )
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner2)
        self.assertEqual(code, 0, rows)
        self.assertNotIn("acct-a2", captured[0])
        self.assertNotIn("route_fence:", captured[0])
        self.assertNotIn("acct-a1", captured[0])

    def test_route_consumed_whole_and_cli_override_mismatch_refused(self) -> None:
        self._prepare_routed_node()
        ledger = Ledger(self.state)
        review_plan = {"second_reviewer": {"agent": "claude", "family": "anthropic", "model": "claude-sonnet-4-6"}}
        ledger.append({
            "type": "route", "node": "impl-1", "fence": 1, "lane": "local_orca_worker",
            "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high",
            "account": "acct-a1", "family": "openai",
            "review_plan": json.dumps(review_plan, sort_keys=True, separators=(",", ":")),
            "single_legal_candidate": True, "reason": "routed",
        })
        runner, calls = self.make_runner()
        for flag, value, expected_reason in (
            ("--lane", "local_audit", "route_lane_mismatch"),
            ("--agent", "claude", "route_agent_mismatch"),
            ("--account", "acct-a2", "route_account_mismatch"),
            ("--model", "gpt-5.3-codex", "route_model_mismatch"),
        ):
            with self.subTest(flag=flag, value=value):
                before_bytes = self.ledger_bytes()
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), flag, value, runner=runner)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(calls, [])

        captured = []
        runner_ok, _ = self.make_runner(
            on_worker_start=lambda cmd, _c, _e: captured.append(Path(cmd[cmd.index("--spec-file") + 1]).read_text(encoding="utf-8"))
        )
        code, rows, _ = self.invoke(
            "dispatch", "impl-1", "--spec-file", str(self.spec_file),
            "--lane", "local_orca_worker", "--agent", "codex", runner=runner_ok,
        )
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["route"]["review_plan"], review_plan)
        self.assertNotIn("second_reviewer", captured[0])

    def test_c3_recheck_under_lock_refuses_requeue_or_reroute_between_spec_read_and_submit(self) -> None:
        real_read = workro_dispatch.read_regular_text

        for mode, expected_reason in (("requeue", "stale_fence_at_submit"), ("reroute", "route_changed_at_submit")):
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                self._prepare_routed_node(account="acct-a1")
                ledger = Ledger(self.state)
                runner, calls = self.make_runner()
                post_hook_bytes = []

                def hooked_read(path: str) -> str:
                    text = real_read(path)
                    if mode == "requeue":
                        ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "concurrent_requeue"})
                        ledger.append({"type": "claim", "node": "impl-1", "fence": 2, "attempt": 2, "lease_until": 9999999999})
                    else:
                        ledger.append({
                            "type": "route", "node": "impl-1", "fence": 1, "lane": "local_orca_worker",
                            "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                            "account": "acct-a2", "family": "openai", "single_legal_candidate": True, "reason": "rerouted",
                        })
                    post_hook_bytes.append(self.ledger_bytes())
                    return text

                with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)

                self.assertEqual(code, 1)
                self.assertFalse(rows[0]["dispatched"])
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(len(post_hook_bytes), 1)
                self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
                self.assertEqual([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]], [])

    def test_d5_dispatch_resolves_base_sha_using_configured_git_cmd(self) -> None:
        custom_git = "/opt/workro-example/bin/custom-git"
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["entries"]["git_cmd"] = custom_git
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        # Handover omits base_sha so dispatch must resolve HEAD via cfg.git_cmd (never bare "git").
        handover = {
            "item_ref": "impl-1", "repo": self.REPO, "acceptance": ["checks pass"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "owned_files": ["src/app.py"],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "impl-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a1")):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)

        base_runner, base_calls = self.make_runner()
        seen_cmds = []

        def strict_git_runner(argv, cwd=None, env=None, timeout=None):
            argv = list(argv)
            seen_cmds.append(argv)
            if argv[:1] == ["git"]:
                return exec_local.CommandResult(1, "", "bare git forbidden when cfg.git_cmd is set")
            if argv[:1] == [custom_git]:
                return base_runner(["git", *argv[1:]], cwd=cwd, env=env, timeout=timeout)
            return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=strict_git_runner)
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["base_sha"], self.base_sha)
        self.assertFalse(any(cmd[:1] == ["git"] for cmd in seen_cmds))
        self.assertTrue(
            any(cmd[:1] == [custom_git] and "rev-parse" in cmd for cmd in seen_cmds),
            seen_cmds,
        )
        self.assertFalse(
            any("-C" in cmd and cmd[cmd.index("-C") + 1] == str(self.repo_dir) for cmd in seen_cmds),
            seen_cmds,
        )

    def test_g3_dispatch_uses_routing_config_models_not_hardcoded_list(self) -> None:
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["ratings"][0]["model"] = "gpt-99-synth"
        routing.setdefault("model_tiers", {})["gpt-99-synth"] = "L"
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")

        self._prepare_routed_node()
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["dispatched"])
        self.assertEqual(rows[0]["model"], "gpt-99-synth")
        ws_calls = [c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]
        self.assertEqual(len(ws_calls), 1)
        self.assertEqual(ws_calls[0][ws_calls[0].index("--model") + 1], "gpt-99-synth")

        # Model in DEFAULT_ALLOWED_MODELS_BY_AGENT but absent from routing.json must be refused.
        self.tearDown()
        self.setUp()
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["ratings"][0]["model"] = "gpt-99-synth"
        routing.setdefault("model_tiers", {})["gpt-99-synth"] = "L"
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        Ledger(self.state).append({
            "type": "route", "node": "impl-1", "fence": 1, "lane": "local_orca_worker",
            "placement": "local", "agent": "codex", "model": "gpt-5.3-codex", "effort": "high",
            "account": "acct-a1", "family": "openai", "single_legal_candidate": True, "reason": "routed",
        })
        runner2, calls2 = self.make_runner()
        before_bytes = self.ledger_bytes()
        code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "invalid_model"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(calls2, [])

    def test_g4_dispatch_passes_operator_lane_id_unchanged_without_rewrite(self) -> None:
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"][0]["id"] = "synth-codex-lane"
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        self._prepare_routed_node()
        captured_validate = []
        captured_exec = []

        def fake_validate(record, *, allowed_models_by_agent=None):
            captured_validate.append((record, allowed_models_by_agent))
            return record

        def fake_resolve(dispatch, *, exec_config=None, require_limits=False):
            lane_cfg = exec_local.LaneConfig(
                lane_id=dispatch.lane, placement="local", status="live",
                entry="orca orchestration worker-start", submit_point="dispatch accepted",
                reject_codes=(17, "REJECTED_PREFLIGHT"),
            )
            return lane_cfg, exec_local.load_local_exec_config(), str(self.repo_dir), ["orca", "orchestration", "worker-start"], None

        def fake_execute(record, **kwargs):
            captured_exec.append((record, kwargs))
            return exec_local.ExecutionResult(
                status="submitted", submitted=True, retryable=False, slot_kept=True,
                lane=record.lane, node_id=record.node_id, task_id=record.task_id,
                attempt_id=record.attempt_id, dispatch_id=self.DISPATCH_ID,
                base_sha=record.base_sha, target_repo_key=record.target_repo_key,
                node_type=record.node_type, agent=record.agent, model=record.model,
                effort=record.effort, account_handle=record.account_handle,
                family=record.family, fence=record.fence, branch=record.branch,
            )

        with patch("workro.dispatch.exec_local.validate_dispatch", side_effect=fake_validate), \
                patch("workro.dispatch.exec_local.resolve_dispatch_environment", side_effect=fake_resolve), \
                patch("workro.dispatch.exec_local.execute_local", side_effect=fake_execute):
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))

        self.assertEqual(code, 0, rows)
        self.assertEqual(len(captured_validate), 1)
        self.assertEqual(len(captured_exec), 1)
        self.assertEqual(captured_validate[0][0].lane, "synth-codex-lane")
        self.assertEqual(captured_validate[0][0].node_type, "implement")
        self.assertEqual(captured_exec[0][0].lane, "synth-codex-lane")
        self.assertIn("synth-codex-lane", captured_exec[0][1]["lanes_config"])
        self.assertEqual(rows[0]["lane"], "synth-codex-lane")

        # find_bound_submit_and_receipt also recognizes operator lane ids on submit events.
        events = [
            {"type": "claim", "node": "impl-1", "attempt": 1, "fence": 1, "status": "claimed"},
            {
                "type": "submit", "node": "impl-1", "graph": "impl-1", "feature": "impl-1",
                "node_type": "implement", "placement": "synth-codex-lane", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted",
                "sample_ref": self.DISPATCH_ID,
            },
        ]
        sub_ev, rec_ev, sub_err = workro_dispatch.find_bound_submit_and_receipt(events, "impl-1", "impl-1", 1, 1, 0)
        self.assertIsNone(sub_err)
        self.assertIsNone(rec_ev)
        self.assertIsNotNone(sub_ev)
        self.assertEqual(sub_ev["placement"], "synth-codex-lane")

        # Non-repo diagnose node keeps operator lane id and derives target_repo_key=None, base_sha=None from node_type.
        self.tearDown()
        self.setUp()
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"][0]["id"] = "synth-diag-lane"
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        routing_doc = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing_doc["ratings"].append({
            "id": "diag-codex", "source": "owner line", "task_type": "diagnose",
            "agent": "codex", "family": "openai", "group": "openai",
            "model": "gpt-5.4", "effort": "high", "priority": 0,
        })
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
        diag_handover = {
            "item_ref": "diag-1", "repo": self.REPO, "acceptance": ["diagnose ok"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
            "kind": "diagnose", "stage": "build",
        }
        self.handover_file.write_text(json.dumps(diag_handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "diag-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a1")):
            self.assertEqual(self.invoke("route", "diag-1")[0], 0)
        captured_diag = []

        def fake_val_diag(record, *, allowed_models_by_agent=None):
            captured_diag.append(record)
            return record

        with patch("workro.dispatch.exec_local.validate_dispatch", side_effect=fake_val_diag), \
                patch("workro.dispatch.exec_local.resolve_dispatch_environment", side_effect=fake_resolve), \
                patch("workro.dispatch.exec_local.execute_local", side_effect=fake_execute):
            dcode, drows, _ = self.invoke("dispatch", "diag-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        self.assertEqual(captured_diag[0].lane, "synth-diag-lane")
        self.assertEqual(captured_diag[0].node_type, "diagnose")
        self.assertIsNone(captured_diag[0].target_repo_key)
        self.assertNotIn("Temporary files:", captured_diag[0].spec_text)
        self.assertIsNone(captured_diag[0].base_sha)

    def test_g11_dispatch_timeout_s_override_default_and_bounds(self) -> None:
        self._prepare_routed_node()
        # 1. Invalid / out-of-bounds CLI --timeout-s values fail with RC=2 and zero writes.
        before_bytes = self.ledger_bytes()
        runner, calls = self.make_runner()
        for bad in ("0", "-1", "nan", "inf", "3601", "abc"):
            with self.subTest(bad_timeout=bad):
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), "--timeout-s", bad, runner=runner)
                self.assertEqual(code, 2, rows)
                self.assertEqual(rows[0]["reason"], "invalid_arguments")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(calls, [])

        # Direct dispatch_node call rejects invalid timeout_s cleanly.
        for bad_val in (0, -2.5, True, float("nan"), float("inf"), 3601.0):
            with self.subTest(direct_bad_timeout=bad_val):
                code_d, payload_d = workro_dispatch.dispatch_node(
                    ledger=Ledger(self.state), node_id="impl-1", spec_file=str(self.spec_file),
                    find_node_context=lambda *_a: (None, None, None),
                    handover_record_loader=lambda *_a: {},
                    timeout_s=bad_val,
                )
                self.assertEqual((code_d, payload_d["dispatched"], payload_d["reason"]), (1, False, "invalid_timeout"))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # 2. Valid --timeout-s is forwarded to execute_local and the runner.
        seen_timeouts = []
        base_runner, _ = self.make_runner()

        def tracking_runner(argv, cwd=None, env=None, timeout=None):
            if list(argv)[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in argv:
                seen_timeouts.append(timeout)
            return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), "--timeout-s", "7.5", runner=tracking_runner)
        self.assertEqual(code, 0, rows)
        self.assertEqual(seen_timeouts, [7.5])

        # 3. Omitting --timeout-s does NOT pass timeout_s to execute_local (preserving per-lane default).
        self.tearDown()
        self.setUp()
        self._prepare_routed_node()
        real_exec = exec_local.execute_local
        seen_exec_kwargs = []

        def spy_exec(record, **kwargs):
            seen_exec_kwargs.append(dict(kwargs))
            return real_exec(record, **kwargs)

        runner2, _ = self.make_runner()
        with patch("workro.dispatch.exec_local.execute_local", side_effect=spy_exec):
            code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner2)
        self.assertEqual(code2, 0, rows2)
        self.assertEqual(len(seen_exec_kwargs), 1)
        self.assertNotIn("timeout_s", seen_exec_kwargs[0])

    def test_workro_inflight_cap_refuses_when_full_and_allows_after_receipt_or_release(self) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["max_inflight_dispatches"] = 1
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

        split = [
            {
                "id": "impl-1", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "impl-2", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/part2.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
        ]
        self.intake_plan_claim(item_ref="item-cap", draft_split=split)
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a1")):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)
        next2 = self.invoke("next")
        self.assertEqual((next2[0], next2[1][0]["node"]), (0, "impl-2"))
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a2")):
            self.assertEqual(self.invoke("route", "impl-2")[0], 0)

        # Dispatch impl-1 -> succeeds (slots = 1 == cap).
        runner1, _ = self.make_runner(dispatch_id="ctx_cap_0001")
        code1, rows1, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner1)
        self.assertEqual(code1, 0, rows1)

        # Second dispatch while impl-1 is inflight -> refused with workro_inflight_cap, no write.
        runner2, calls2 = self.make_runner(dispatch_id="ctx_cap_0002")
        before_bytes = self.ledger_bytes()
        code2, rows2, _ = self.invoke("dispatch", "impl-2", "--spec-file", str(self.spec_file), runner=runner2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(calls2, [])

        # After impl-1 receives a bound terminal receipt -> slot freed -> impl-2 allowed.
        self._commit_worktree_change(rows1[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_cap_0001", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        code3, rows3, _ = self.invoke("dispatch", "impl-2", "--spec-file", str(self.spec_file), runner=runner2)
        self.assertEqual(code3, 0, rows3)
        self.assertTrue(rows3[0]["dispatched"])

        # unknown_submitted counts as occupied even if release follows.
        events_unk = [
            {"type": "submit", "node": "n-a", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_u_1"},
            {"type": "unknown_submitted", "node": "n-a", "attempt": 1, "fence": 1, "reason": "timeout"},
            {"type": "release", "node": "n-a", "fence": 1, "reason": "ignored"},
        ]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events_unk), 1)
        # Ruling 4: a scheduler release or a new claim NEVER clears an occupied inflight slot!
        events_claim_and_rel = [
            {"type": "claim", "node": "n-b", "attempt": 1, "fence": 1, "status": "claimed"},
            {"type": "submit", "node": "n-b", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "sample_ref": "ctx_r_1"},
            {"type": "release", "node": "n-b", "fence": 1, "reason": "lease_expired"},
            {"type": "claim", "node": "n-b", "attempt": 2, "fence": 2, "status": "claimed"},
        ]
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events_claim_and_rel), 1)

        # Even end-to-end: cap=1, impl-1 submitted, then a lease release + new claim on impl-1
        # must still block impl-2 with workro_inflight_cap until impl-1 gets a terminal receipt.
        self.tearDown()
        self.setUp()
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["max_inflight_dispatches"] = 1
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        self.intake_plan_claim(item_ref="item-cap-claim", draft_split=split)
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a1")):
            self.assertEqual(self.invoke("route", "impl-1")[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "impl-2")
        with patch("workro.cli.readings.snapshot", return_value=self._snapshot_for("acct-a2")):
            self.assertEqual(self.invoke("route", "impl-2")[0], 0)
        runner_a, _ = self.make_runner(dispatch_id="ctx_cap_claim_1")
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner_a)[0], 0)
        Ledger(self.state).append_many([
            {"type": "release", "node": "impl-1", "fence": 1, "reason": "lease_released"},
            {"type": "claim", "node": "impl-1", "attempt": 2, "fence": 3, "lease_until": 9999, "status": "claimed"},
        ])
        before_bytes = self.ledger_bytes()
        runner_b, calls_b = self.make_runner(dispatch_id="ctx_cap_claim_2")
        c_blk, r_blk, _ = self.invoke("dispatch", "impl-2", "--spec-file", str(self.spec_file), runner=runner_b)
        self.assertEqual((c_blk, r_blk[0]["dispatched"], r_blk[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(calls_b, [])

        # Invalid max_inflight_dispatches (<= 0) in limits.json refuses cleanly with zero writes.
        self.tearDown()
        self.setUp()
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["max_inflight_dispatches"] = 0
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        self._prepare_routed_node()
        before_bytes = self.ledger_bytes()
        runner_bad, calls_bad = self.make_runner()
        bcode, brows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner_bad)
        self.assertEqual((bcode, brows[0]["dispatched"]), (1, False))
        self.assertIn("limits.json", brows[0]["reason"])
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(calls_bad, [])

    def test_report_accepts_orca_worker_done_payload_and_refuses_malformed(self) -> None:
        self._prepare_routed_node()
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        wt = Path(drows[0]["worktree_path"])
        before_bytes = self.ledger_bytes()
        valid_impl_report = wt / "worker-report.md"
        valid_impl_report.write_text("# impl report\n", encoding="utf-8")
        abs_report = str(valid_impl_report)

        bad_cases = (
            ("wrong_dispatch_id", {"taskId": "task_synth_1", "dispatchId": "ctx_wrong_9999", "outcome": "succeeded", "reportPath": abs_report}, "worker_report_dispatch_id_mismatch"),
            ("missing_taskId", {"dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": abs_report}, "invalid_report_file"),
            ("missing_dispatchId", {"taskId": "task_synth_1", "outcome": "succeeded", "reportPath": abs_report}, "invalid_report_file"),
            ("missing_outcome", {"taskId": "task_synth_1", "dispatchId": self.DISPATCH_ID, "reportPath": abs_report}, "invalid_report_file"),
            ("extra_field", {"taskId": "task_synth_1", "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": abs_report, "extra": 1}, "invalid_report_file"),
            ("non_str_taskId", {"taskId": 42, "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": abs_report}, "invalid_report_file"),
            ("empty_taskId", {"taskId": "", "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": abs_report}, "invalid_report_file"),
            ("non_str_dispatchId", {"taskId": "task_synth_1", "dispatchId": 42, "outcome": "succeeded", "reportPath": abs_report}, "invalid_report_file"),
            ("invalid_outcome", {"taskId": "task_synth_1", "dispatchId": self.DISPATCH_ID, "outcome": "cancelled", "reportPath": abs_report}, "invalid_report_file"),
            ("relative_reportPath", {"taskId": "task_synth_1", "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": "relative/report.md"}, "invalid_report_file"),
            ("non_str_reportPath", {"taskId": "task_synth_1", "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", "reportPath": 123}, "invalid_report_file"),
        )
        for label, doc, expected_reason in bad_cases:
            with self.subTest(bad_case=label):
                self.report_file.write_text(json.dumps(doc), encoding="utf-8")
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual((code, rows[0]["reported"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Valid succeeded worker_done payload writes standard completed receipt, copies reportPath, and echoes taskId/reportPath.
        self._commit_worktree_change(drows[0]["worktree_path"])
        ok_doc = {
            "taskId": "task_synth_1",
            "dispatchId": self.DISPATCH_ID,
            "outcome": "succeeded",
            "reportPath": abs_report,
        }
        self.report_file.write_text(json.dumps(ok_doc), encoding="utf-8")
        code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["reported"])
        self.assertEqual((rows[0]["status"], rows[0]["exit_code"]), ("completed", 0))
        self.assertEqual(rows[0]["taskId"], "task_synth_1")
        self.assertEqual(rows[0]["reportPath"], abs_report)
        self.assertEqual(rows[0]["report_path"], "reports/impl-1/attempt-1.md")
        events = Ledger(self.state).read_events()
        self.assertEqual((events[-2]["type"], events[-2]["status"], events[-2]["exit_code"]), ("receipt", "completed", 0))
        self.assertEqual(events[-2]["report_path"], "reports/impl-1/attempt-1.md")
        self.assertEqual(events[-1]["type"], "worker_release")
        self.assertNotIn("reportPath", events[-2])
        self.assertNotIn("taskId", events[-2])
        for ev in events:
            self.assertEqual(validate_event(ev), ev)

        # Valid failed worker_done payload writes standard failed receipt (exit_code != 0, not done).
        self.tearDown()
        self.setUp()
        self._prepare_routed_node()
        runner_f, _ = self.make_runner()
        fdcode, fdrows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner_f)
        self.assertEqual(fdcode, 0, fdrows)
        fail_report_path = Path(fdrows[0]["worktree_path"]) / "failed-report.md"
        fail_report_path.write_text("# failed report\n", encoding="utf-8")
        fail_report = str(fail_report_path)
        self.report_file.write_text(
            json.dumps({
                "taskId": "task_synth_2",
                "dispatchId": self.DISPATCH_ID,
                "outcome": "failed",
                "reportPath": fail_report,
            }),
            encoding="utf-8",
        )
        fcode, frows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(fcode, 1, frows)
        self.assertFalse(frows[0]["reported"])
        self.assertEqual((frows[0]["status"], frows[0]["exit_code"]), ("failed", 1))
        self.assertEqual(frows[0]["taskId"], "task_synth_2")
        self.assertEqual(frows[0]["reportPath"], fail_report)
        fevents = Ledger(self.state).read_events()
        self.assertEqual((fevents[-3]["type"], fevents[-3]["status"], fevents[-3]["exit_code"]), ("receipt", "failed", 1))
        self.assertEqual((fevents[-2]["type"], fevents[-2]["status"], fevents[-2]["reason"]), ("release", "ownership_released", "failed"))
        self.assertEqual(fevents[-1]["type"], "worker_release")
        for ev in fevents:
            self.assertEqual(validate_event(ev), ev)
        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "failed")

    def _prepare_dispatched_review_node(self) -> Path:
        split = [
            {
                "id": "impl-1", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-1", "type": "review", "risk": "small", "hard_deps": ["impl-1"],
                "review_of": "impl-1", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-rev", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)
        impl_runner, _ = self.make_runner(dispatch_id="ctx_impl_rev_1")
        id_code, id_rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(id_code, 0, id_rows)
        self._commit_worktree_change(id_rows[0]["worktree_path"])
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_impl_rev_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-1")
        self.assertEqual(self.route_node("rev-1")[0], 0)
        rev_runner, _ = self.make_runner(dispatch_id="ctx_rev_only_1")
        rc, rrows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual(rc, 0, rrows)
        return Path(rrows[0]["worktree_path"])

    def test_b2_report_cli_passes_worker_done_report_path_to_state_dir_and_receipt(self) -> None:
        """B2: cli.main report passes worker_done reportPath to record_worker_report, copying verdict into state_dir/reports and setting receipt.report_path."""
        rev_wt = self._prepare_dispatched_review_node()
        verdict_body = json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": self.base_sha,
            "diff_sha256": "a" * 64, "verdict": "approve",
        })
        verdict_src = rev_wt / "rev-verdict.json"
        verdict_src.write_text(verdict_body, encoding="utf-8")
        self.report_file.write_text(json.dumps({
            "taskId": "task_rev_b2",
            "dispatchId": "ctx_rev_only_1",
            "outcome": "succeeded",
            "reportPath": str(verdict_src),
        }), encoding="utf-8")
        code, rows, _ = self.invoke("report", "rev-1", "--file", str(self.report_file))
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["reported"])
        self.assertEqual(rows[0]["report_path"], "reports/rev-1/attempt-1.json")
        copied = Path(self.state) / "reports" / "rev-1" / "attempt-1.json"
        self.assertEqual(rows[0]["verdict_file"], str(copied))
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), verdict_body)
        events = Ledger(self.state).read_events()
        rec_ev = next(e for e in reversed(events) if e["type"] == "receipt" and e.get("node") == "rev-1")
        self.assertEqual(rec_ev["report_path"], "reports/rev-1/attempt-1.json")
        self.assertNotIn(str(verdict_src), (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8"))

    def test_b4_report_optional_report_path_for_implement_required_for_review(self) -> None:
        """B4: worker_done without reportPath succeeds for implement nodes and is rejected for review nodes."""
        # Implement node: omitted reportPath and null reportPath both accepted.
        for label, payload_extra in (("omitted", {}), ("null", {"reportPath": None})):
            with self.subTest(impl_report_path=label):
                self.tearDown()
                self.setUp()
                self._prepare_routed_node()
                runner, _ = self.make_runner()
                dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(dcode, 0, drows)
                self._commit_worktree_change(drows[0]["worktree_path"])
                doc = {"taskId": "task_impl_b4", "dispatchId": self.DISPATCH_ID, "outcome": "succeeded", **payload_extra}
                self.report_file.write_text(json.dumps(doc), encoding="utf-8")
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual(code, 0, rows)
                self.assertTrue(rows[0]["reported"])
                self.assertEqual(rows[0]["status"], "completed")
                self.assertIsNone(rows[0]["report_path"])

        # Review node: omitted reportPath and null reportPath must be rejected with zero ledger writes.
        self.tearDown()
        self.setUp()
        self._prepare_dispatched_review_node()
        before_bytes = self.ledger_bytes()
        for label, payload_extra in (("omitted", {}), ("null", {"reportPath": None})):
            with self.subTest(review_report_path=label):
                doc = {"taskId": "task_rev_b4", "dispatchId": "ctx_rev_only_1", "outcome": "succeeded", **payload_extra}
                self.report_file.write_text(json.dumps(doc), encoding="utf-8")
                code, rows, _ = self.invoke("report", "rev-1", "--file", str(self.report_file))
                self.assertEqual((code, rows[0]["reported"], rows[0]["reason"]), (1, False, "invalid_report_file"))
                self.assertEqual(self.ledger_bytes(), before_bytes)

    def test_b7_report_node_stdout_worktree_path_matches_submit_event(self) -> None:
        """B7: report_node stdout worktree_path must match the submit event's recorded worktree_path."""
        self._prepare_routed_node()
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        recorded_wt = drows[0]["worktree_path"]
        self.assertNotEqual(recorded_wt, workro_dispatch.worktree_path_for(self.state, "impl-1", "impl-1", 1))
        self._commit_worktree_change(recorded_wt)
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        rcode, rrows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(rcode, 0, rrows)
        self.assertEqual(rrows[0]["worktree_path"], recorded_wt)

    def test_report_refuses_worker_family_different_from_routed_family(self) -> None:
        self._prepare_routed_node()
        runner, _ = self.make_runner()
        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        before_bytes = self.ledger_bytes()

        # Worker self-reporting a family different from the submit record's family ("openai") must be refused
        # even if a rogue post-submit route event exists with that other family.
        Ledger(self.state).append({
            "type": "route", "node": "impl-1", "attempt": 1, "fence": 1,
            "placement": "local", "lane": "local_orca_worker", "agent": "agy",
            "model": "gemini-2.5-pro", "effort": "high", "account": "acct-a1",
            "family": "google", "single_legal_candidate": True, "reason": "rogue_reroute",
        })
        before_bytes = self.ledger_bytes()
        for bad_family in ("google", "anthropic"):
            with self.subTest(bad_family=bad_family):
                self.report_file.write_text(
                    json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "family": bad_family}),
                    encoding="utf-8",
                )
                code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
                self.assertEqual((code, rows[0]["reported"], rows[0]["reason"]), (1, False, "worker_report_family_mismatch"))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Orca worker_done payload attempting to inject a spoofed family field is also refused with no write.
        self.report_file.write_text(
            json.dumps({
                "taskId": "task_synth_spoof",
                "dispatchId": self.DISPATCH_ID,
                "outcome": "succeeded",
                "reportPath": str(self.root / "report.md"),
                "family": "google",
            }),
            encoding="utf-8",
        )
        wcode, wrows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((wcode, wrows[0]["reported"], wrows[0]["reason"]), (1, False, "invalid_report_file"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # Matching routed family ("openai") is accepted and recorded cleanly.
        self._commit_worktree_change(drows[0]["worktree_path"])
        self.report_file.write_text(
            json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0, "family": "openai"}),
            encoding="utf-8",
        )
        ok_code, ok_rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual((ok_code, ok_rows[0]["reported"], ok_rows[0]["family"]), (0, True, "openai"))

    def test_b6_stop_failure_and_release_timeout_append_unknown_submitted_and_block_next(self) -> None:
        """B6 Blocker 1: when release+stop fail (nonzero or timeout) or post-stop release fails on exit_code=1, unknown_submitted keeps node occupied and next never re-issues it."""
        modes = (
            ("stop_nonzero", "nonzero", "nonzero", "nonzero"),
            ("release_timeout_stop_fails", "timeout", "nonzero", "nonzero"),
            ("retry_release_fails_after_stop", "nonzero", "ok", "nonzero"),
        )
        for mode, rel1_mode, stop_mode, rel2_mode in modes:
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                self._prepare_routed_node()
                base_runner, _ = self.make_runner()
                self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=base_runner)[0], 0)
                rel_count = [0]

                def failing_cleanup_runner(argv, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                        rel_count[0] += 1
                        cur = rel1_mode if rel_count[0] == 1 else rel2_mode
                        if cur == "timeout":
                            raise subprocess.TimeoutExpired(cmd=cmd, timeout=15.0)
                        if cur == "nonzero":
                            return exec_local.CommandResult(1, "", "unsettled")
                        return exec_local.CommandResult(0, "released\n", "")
                    if cmd[:3] == ["orca", "orchestration", "worker-stop"]:
                        if stop_mode == "nonzero":
                            return exec_local.CommandResult(2, "", "stop_failed")
                        return exec_local.CommandResult(0, "stopped\n", "")
                    return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                self.report_file.write_text(
                    json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 1}),
                    encoding="utf-8",
                )
                rc, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file), runner=failing_cleanup_runner)
                self.assertEqual(rc, 1)
                self.assertEqual(rows[0]["release_status"], "release_failed")
                self.assertTrue(rows[0]["slot_kept"])
                ev_types = [e["type"] for e in Ledger(self.state).read_events()]
                self.assertEqual(ev_types[-3:], ["receipt", "worker_release", "unknown_submitted"])
                # Critical assertion: next MUST NOT re-issue impl-1 as attempt 2!
                nxt_code, nxt_rows, _ = self.invoke("next")
                self.assertEqual(nxt_code, 0)
                self.assertNotIn("impl-1", [r.get("node") for r in nxt_rows])
                self.assertEqual(nxt_rows, [{"claimable": False, "message": "nothing claimable"}])

    def _dispatched_with_scratch(self, answers):
        """Dispatch impl-1 and fill the folder its spec names. Orca gives the answers to release, stop and release."""
        self._prepare_routed_node()
        specs, left = [], list(answers)
        base_runner, _ = self.make_runner(
            on_worker_start=lambda cmd, _c, _e: specs.append(Path(cmd[cmd.index("--spec-file") + 1]).read_text(encoding="utf-8")))

        def runner(argv, cwd=None, env=None, timeout=None):
            if list(argv)[:3] in (["orca", "orchestration", "worker-release"], ["orca", "orchestration", "worker-stop"]):
                return exec_local.CommandResult(left.pop(0), "", "")
            return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        self._commit_worktree_change(rows[0]["worktree_path"])
        folder = Path(re.search(r"create it first: (.+)", specs[0]).group(1))
        self.assertEqual(folder.parent, Path(self.state, "tmp"))
        self.assertFalse(folder.exists())
        (folder / "cache").mkdir(parents=True)
        (folder / "cache" / "module").write_text("kept", encoding="utf-8")
        (folder / "cache").chmod(0o500)
        return folder, runner, left

    def test_sweep_deletes_the_temporary_files_of_a_released_worker_only(self) -> None:
        def sweep(*options, code=0):
            got, rows, err = self.invoke("go", "--sweep", *options)
            self.assertEqual((got, rows), (code, [{}]), err)
            return err.splitlines()

        def assert_kept(folder):
            self.assertEqual((folder / "cache" / "module").read_text(encoding="utf-8"), "kept")
            self.assertEqual((folder / "cache").stat().st_mode & 0o777, 0o500)

        for answers, status in (([0], "released"), ([1, 0, 0], "stopped_and_released"), ([1, 1], "release_failed")):
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                with patch.dict(os.environ, {"WORKRO_STATE_DIR": self.state}):
                    folder, runner, left = self._dispatched_with_scratch(answers)
                    self.assertEqual(sweep("--detached"), [])
                    assert_kept(folder)
                    self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
                    _, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file), runner=runner)
                    self.assertEqual((rows[0]["release_status"], left), (status, []))
                    ledger = Ledger(self.state)
                    row = next(ev for ev in ledger.read_events() if ev["type"] == "worker_release")
                    ledger.append({**row, "attempt": 2, "status": "operator_override", "state": "operator_override"})
                    own = (row["graph"], row["node"], row["attempt"], row["placement"])
                    self.assertEqual(exec_local.scratch_path(self.state, *own), str(folder))
                    others = [Path(exec_local.scratch_path(self.state, *own[:i], other, *own[i + 1:]))
                              for i, other in enumerate(("other", "other", 2, "other"))]
                    self.assertEqual(len({folder, *others}), 5)
                    for other in others:
                        other.mkdir()
                    before = self.ledger_bytes()
                    sweep("--check", code=3)
                    self.assertEqual(sweep(), [])
                    assert_kept(folder)
                    if status == "released":
                        self._assert_scratch_faults_are_harmless(folder, sweep, assert_kept)
                    self.assertEqual(sweep("--detached"), [])
                    if status == "release_failed":
                        assert_kept(folder)
                        (folder / "cache").chmod(0o700)
                    else:
                        self.assertFalse(os.path.lexists(folder))
                    self.assertTrue(all(other.is_dir() for other in others))
                    self.assertEqual(self.ledger_bytes(), before)

    def _assert_scratch_faults_are_harmless(self, folder, sweep, assert_kept):
        tmp, away = folder.parent, self.root / "away"
        # tmp is a link, then the folder itself is one.
        for link, target in ((tmp, away / folder.name), (folder, away)):
            link.rename(away)
            link.symlink_to(away, target_is_directory=True)
            self.assertEqual(sweep("--detached"), [])
            self.assertTrue(link.is_symlink())
            assert_kept(target)
            link.unlink()
            away.rename(link)

        with patch("os.path.ismount", side_effect=lambda path: str(path) == str(folder / "cache")):
            self.assertEqual(len(sweep("--detached")), 1)
        assert_kept(folder)

        # A link inside the folder leads to a folder of someone else.
        away.mkdir()
        away.chmod(0o500)
        (folder / "link").symlink_to(away, target_is_directory=True)
        seen = []

        def refuse(path, *_args, **_kwargs):
            with cli._scan_lock() as alone:
                seen.append((str(path), alone, signal.alarm(0), sys.stdout.getvalue(), (folder / "cache").stat().st_mode & 0o777))
            raise PermissionError(13, "Permission denied")

        with patch.object(shutil, "rmtree", side_effect=refuse):
            self.assertEqual(len(sweep("--detached")), 1)
        self.assertEqual(seen, [(str(folder), True, 0, "{}\n", 0o700)])
        self.assertEqual(away.stat().st_mode & 0o777, 0o500)
        (folder / "cache").chmod(0o500)

        for target, name in ((cli._GoDeps, "read_state_dirs"), (exec_local, "scratch_path")):
            with patch.object(target, name, side_effect=OSError("synthetic")):
                self.assertEqual(len(sweep("--detached")), 1)
            assert_kept(folder)

    def test_detached_sweep_flushes_before_cleanup_and_continues_after_a_path_error(self) -> None:
        ledger = Ledger(self.state)
        host_reservations.register_state_dir(self.state)
        scratch_path = exec_local.scratch_path
        folders = []
        for attempt in (1, 2):
            ledger.append({"type": "worker_release", "graph": "task", "node": "impl-1", "attempt": attempt,
                           "placement": "local_orca_worker", "status": "released"})
            folder = Path(scratch_path(self.state, "task", "impl-1", attempt, "local_orca_worker"))
            folder.mkdir(parents=True)
            folders.append(folder)
        before = self.ledger_bytes()
        output = self.root / "sweep.json"
        seen = []

        def fail_first(state, task, node, attempt, lane):
            if attempt == 1:
                seen.append(output.read_bytes())
                raise OSError("synthetic")
            return scratch_path(state, task, node, attempt, lane)

        err = io.StringIO()
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": self.state}), patch.object(exec_local, "scratch_path", fail_first):
            with output.open("w", encoding="utf-8") as out, patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
                code = cli.main(["go", "--sweep", "--detached"])
        self.assertEqual((code, output.read_bytes(), len(err.getvalue().splitlines())), (0, b"{}\n", 1))
        self.assertTrue(folders[0].is_dir())
        self.assertFalse(folders[1].exists())
        self.assertEqual(seen, [b"{}\n"])
        self.assertEqual(self.ledger_bytes(), before)

    def test_detached_sweep_cleanup_error_with_unusable_stderr(self) -> None:
        # A regular file in place of tmp makes listdir fail even as root.
        Path(self.state).mkdir(exist_ok=True)
        Path(self.state, "tmp").touch()
        host_reservations.register_state_dir(self.state)
        workro = Path(__file__).resolve().parents[1] / "bin" / "workro"
        command = [str(workro), "go", "--sweep", "--detached"]
        env = dict(os.environ, WORKRO_STATE_DIR=self.state)
        for redirect in ("", "2>&-", "2</dev/null"):
            with self.subTest(redirect=redirect):
                proc = subprocess.run(["sh", "-c", 'exec "$@" ' + redirect, "sh", *command],
                                      env=env, capture_output=True, timeout=15)
                self.assertEqual((proc.returncode, proc.stdout), (0, b"{}\n"), proc.stderr)
                if not redirect:
                    self.assertEqual(len(proc.stderr.splitlines()), 1)
                    self.assertIn(b"not deleted", proc.stderr)

    def test_remote_spec_names_no_folder_for_temporary_files(self) -> None:
        self._prepare_routed_node()
        Ledger(self.state).append({
            "type": "route", "node": "impl-1", "fence": 1, "lane": "remote_lane", "placement": "remote_a",
            "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "single_legal_candidate": True, "reason": "routed",
        })
        records = []

        def capture(record, **_kwargs):
            records.append(record)
            raise exec_local.ExecLocalError("synthetic stop", code="synthetic_stop")

        with patch("workro.dispatch.exec_local.validate_dispatch", side_effect=capture):
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=self.make_runner()[0])
        self.assertEqual((code, rows[0]["reason"]), (1, "synthetic_stop"))
        self.assertNotIn("Temporary files:", records[0].spec_text)


if __name__ == "__main__":
    unittest.main()
