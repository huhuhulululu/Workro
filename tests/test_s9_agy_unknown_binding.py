"""Agy can lose SSH after printing a terminal but before confirming dispatch."""

import json
import os
import shlex
import unittest
from unittest.mock import Mock, patch

from tests._helpers_remote_dispatch import FAKE_SSH, install_agy_orca_stub, write_executable, write_repo_policy
from tests._helpers_route import review_delivery_env
from tests.cli_harness import CliFlowMixin
from workro import exec_local, remote_dispatch
from workro.ledger import Ledger


class AgyUnknownBindingTests(CliFlowMixin, unittest.TestCase):
    NODE = "impl-1"
    TARGET = "fixture"
    TERMINAL = "term_fixture"

    def setUp(self):
        super().setUp()
        install_agy_orca_stub(self)
        write_executable(self.root / "ssh", FAKE_SSH)
        self.script = self.root / "agy-dispatch.sh"
        _, config, self.snapshot = review_delivery_env(
            now=self.fresh_snapshot()["taken_at"], node_type="implement", include_local_review_lanes=False,
        )
        config["limits"]["hosts"] = {self.TARGET: {"placements": ["agy_cloud"], "max_total": 1, "max_heavy": 1}}
        self.write_operator_configs(
            routing=config["routing"], lanes=config["lanes"], limits=config["limits"],
            local_exec={
                "repos": {self.REPO: str(self.repo_dir)},
                "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
                "remote_dispatch_by_lane": {"agy-cloud": {
                    "script": str(self.script), "host": self.TARGET, "where": "cloud",
                    "worktree": f"id:{self.REPO_PROJECT_ID}::{self.repo_dir}",
                }},
            },
        )
        write_repo_policy(self.config_dir, self.REPO)
        self.claim = self.intake_plan_claim(item_ref=self.NODE)
        self.ledger = Ledger(self.state)

    def tearDown(self):
        # Restore the stub's PATH patch before the harness restores WORKRO_CONFIG_DIR.
        self.doCleanups()
        super().tearDown()

    def _second_attempt(self):
        self.ledger.append({
            "type": "release", "status": "attempt_failed", "node": self.NODE, "graph": self.NODE,
            "attempt": self.claim["attempt"], "fence": self.claim["fence"], "reason": "fixture retry",
        })
        code, rows, err = self.invoke("next")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0].get("attempt"), 2, rows)

    def _assert_seats(self, count):
        code, rows, err = self.invoke("occupancy", "show")
        self.assertEqual(code, 0, err)
        self.assertEqual(rows[0]["hosts"][self.TARGET]["engine_heavy"], count)

    def _dispatch(self, stdout, rc=255):
        write_executable(self.script, f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(stdout)}\nexit {rc}\n")
        with patch("workro.cli.readings.snapshot", return_value=self.snapshot):
            code, rows, err = self.invoke("route", self.NODE, "--placement", "agy-cloud")
        self.assertEqual(code, 0, (rows, err))
        with patch.dict(os.environ, {"PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}"}):
            code, rows, err = self.invoke("dispatch", self.NODE, "--spec-file", str(self.spec_file))
        self.assertEqual(code, 1 if rc else 0, (rows, err))
        self.assertEqual(rows[0]["status"], "unknown_submitted" if rc else "submitted")
        events = self.ledger.read_events()
        submit, = [event for event in events if event["type"] == "submit"]
        self.assertEqual((submit["agent"], submit["placement"], submit["status"]), ("agy", "agy_cloud", "submitted"))
        if rc:
            unknown, = [event for event in events if event["type"] == "unknown_submitted"]
            self.assertEqual((unknown["status"], unknown["reason"], unknown["exit_code"]),
                             ("needs_you", "remote_dispatch_ssh_lost", rc))
            self.assertEqual(unknown.get("sample_ref"), submit.get("sample_ref"))
        self._assert_seats(1)
        return submit

    def _verify_stopped(self, runner):
        code, rows, _ = self.invoke("release", self.NODE, "--verify-stopped", "--reason", "fixture stop", runner=runner)
        return code, rows[0]

    def _assert_released(self):
        terminal = {"handle": self.TERMINAL, "connected": False, "writable": False, "exitCause": {"kind": "exited"}}
        response = json.dumps({"ok": True, "result": {"terminal": terminal}})
        runner = Mock(return_value=exec_local.CommandResult(0, response, ""))
        code, row = self._verify_stopped(runner)
        self.assertEqual((code, row["released"], row["reason"]), (0, True, "operator_stopped"))
        runner.assert_called_once()
        argv = runner.call_args.args[0]
        self.assertEqual((argv[0], argv[-2]), ("ssh", self.TARGET))
        self.assertEqual(shlex.split(argv[-1])[1:], ["orca", "terminal", "show", "--terminal", self.TERMINAL, "--json"])
        self._assert_seats(0)

    def _assert_refused(self, reason):
        before = self.ledger_bytes()
        runner = Mock()
        code, row = self._verify_stopped(runner)
        self.assertEqual((code, row["released"], row["reason"]), (1, False, reason))
        runner.assert_not_called()
        self.assertEqual(self.ledger_bytes(), before)
        self._assert_seats(1)

    def test_t1_ssh_loss_after_terminal_allows_verified_release(self):
        submit = self._dispatch(f"terminal={self.TERMINAL}")
        self.assertEqual(submit["sample_ref"], self.TERMINAL)
        self.assertEqual(submit.get("reason"), remote_dispatch._host_binding(self.TARGET))
        self._assert_released()

    def test_t2_ssh_loss_on_retry_preserves_attempt_binding(self):
        self._second_attempt()
        submit = self._dispatch(f"terminal={self.TERMINAL} branch=workro/{self.NODE}-attempt-2")
        self.assertEqual(submit["attempt"], 2)
        self.assertEqual(submit.get("reason"), remote_dispatch._host_binding(self.TARGET) + ":attempt_task")
        self._assert_released()

    def test_t3_empty_terminal_refuses_release_before_checking_binding(self):
        submit = self._dispatch("terminal=")
        self.assertNotIn("sample_ref", submit)
        self.assertNotIn("reason", submit)
        with patch.object(exec_local, "verify_agy_cloud_terminal_stopped") as verify:
            self._assert_refused("unknown_submitted")
            verify.assert_not_called()

    def test_t4_success_records_host_binding(self):
        submit = self._dispatch(f"terminal={self.TERMINAL} branch=workro/{self.NODE}", rc=0)
        self.assertEqual(submit["reason"], remote_dispatch._host_binding(self.TARGET))
        self.assertEqual(submit["sample_ref"], self.TERMINAL)

    def test_t5_previous_attempt_branch_refuses_release(self):
        self._second_attempt()
        submit = self._dispatch(f"terminal={self.TERMINAL} branch=workro/{self.NODE}")
        self.assertEqual(submit["sample_ref"], self.TERMINAL)
        self.assertEqual(submit["branch"], f"workro/{self.NODE}-attempt-2")
        self.assertNotIn("reason", submit)
        self._assert_refused("missing_remote_host_binding")
