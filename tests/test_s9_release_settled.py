"""Tests for `workro release --verify-stopped` accepting settled Orca workers (Issue 338a)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests.test_s9_stop_successor import RUN_ID, clean_orca_reads
from workro import cli
from workro import exec_local
from workro import exec_local_support
from workro import host_reservations
from workro.ledger import Ledger


class ReleaseSettledWorkerTests(unittest.TestCase):
    """Acceptance tests S1-S4 for releasing settled Orca workers with --verify-stopped."""

    REPO = "example/synth-repo"
    PLAN_SHA = "a" * 64
    BASE_SHA = "b" * 40
    NODE_ID = "impl-1"
    DISPATCH_ID = "ctx_synth_settled1"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.config_dir = self.root / "config"
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.repo_dir = self.root / "repo"
        for directory in (self.state_dir, self.config_dir, self.home_dir, self.tmp_dir, self.repo_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self._saved_env = {
            key: os.environ.get(key)
            for key in ("HOME", "TMPDIR", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR", "ORCA_CLI_COMMAND")
        }
        os.environ["HOME"] = str(self.home_dir)
        os.environ["TMPDIR"] = str(self.tmp_dir)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        os.environ.pop("WORKRO_STATE_DIR", None)
        os.environ.pop("ORCA_CLI_COMMAND", None)

        self._write_configs()

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _write_configs(self) -> None:
        limits = {
            "freshness_s": {"value": 600, "source": "synthetic"},
            "local_workers": {"value": [2, 3], "source": "synthetic"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12, "source": "synthetic"},
        }
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
            "repo_selectors": {self.REPO: "id:proj_synth_0001"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

    def _invoke(self, *args: str, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--state-dir", str(self.state_dir), *args], runner=runner)
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def _ledger_bytes(self) -> bytes:
        path = self.state_dir / "ledger.jsonl"
        return path.read_bytes() if path.exists() else b""

    def _setup_open_local_submit(self, *, node_id: str = NODE_ID, dispatch_id: str = DISPATCH_ID) -> None:
        handover_path = self.root / f"{node_id}-handover.json"
        handover = {
            "item_ref": node_id,
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-18T00:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.BASE_SHA,
            "owned_files": ["src/app.py"],
        }
        handover_path.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self._invoke("intake-handover", str(handover_path))[0], 0)
        self.assertEqual(self._invoke("plan", node_id)[0], 0)
        claim_code, claim_rows, claim_err = self._invoke("next")
        self.assertEqual(claim_code, 0, (claim_rows, claim_err))
        self.assertEqual(claim_rows[0]["node"], node_id)

        ledger = Ledger(str(self.state_dir))
        ledger.append_many([
            {
                "type": "route",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": "implement",
                "placement": "local",
                "lane": "local_orca_worker",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000000.0,
            },
            {
                "type": "submit",
                "status": "submitted",
                "state": "submitted",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": "implement",
                "placement": "local",
                "lane": "local_orca_worker",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "sample_ref": dispatch_id,
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                "timestamp": 1700000001.0,
            },
        ])

        ok, err = host_reservations.reserve(
            "local",
            "local",
            f"tok-{node_id}-1",
            1,
            self.state_dir,
            cap=3,
            config_dir=self.config_dir,
            now=1700000002.0,
            node_id=node_id,
            task_id=node_id,
            attempt_id=1,
            dispatch_id=dispatch_id,
            deadline_utc="2026-12-18T00:01:00Z",
        )
        self.assertTrue(ok, err)
        self.assertEqual(
            host_reservations.counts("local", config_dir=self.config_dir, now=1700009999.0),
            {"local": {"local": 1}},
        )
        reg = json.loads(host_reservations.registry_path(self.config_dir).read_text(encoding="utf-8"))
        self.assertEqual(reg["entries"][f"tok-{node_id}-1"]["state"], "live")

    def _reset_fixture(self) -> None:
        self.tearDown()
        self.setUp()
        self._setup_open_local_submit()

    def _make_worker_show_runner(self, payload: dict):
        calls = []

        def _runner(argv, **kwargs):
            calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps(payload), "")

        return clean_orca_reads(_runner, calls), calls

    def test_s1_settled_succeeded_records_release_and_free_reservation(self) -> None:
        """S1: replay settled live/reclaimable (record 1) and exited/released (record 2) through workro release."""
        records = (
            (
                "record_1_live_reclaimable",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "settled",
                        "liveness": "live",
                        "terminalState": "reclaimable",
                        "waitingOnHuman": "unknown",
                    },
                },
            ),
            (
                "record_2_exited_released",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "settled",
                        "liveness": "exited",
                        "terminalState": "released",
                        "waitingOnHuman": "unknown",
                    },
                },
            ),
        )
        for label, payload in records:
            with self.subTest(record=label):
                self._reset_fixture()
                runner, calls = self._make_worker_show_runner(payload)
                code, rows, err = self._invoke(
                    "release",
                    self.NODE_ID,
                    "--reason",
                    "worker settled before collect",
                    "--verify-stopped",
                    runner=runner,
                )
                self.assertEqual(code, 0, (rows, err))
                self.assertEqual(
                    rows[0],
                    {
                        "released": True,
                        "node": self.NODE_ID,
                        "dispatch_id": self.DISPATCH_ID,
                        "reason": "operator_stopped",
                    },
                )
                self.assertEqual(
                    calls,
                    [["orca", "orchestration", "worker-show", "--environment", "local", "--dispatch", self.DISPATCH_ID, "--json"],
                     ["orca", "orchestration", "task-list", "--environment", "local", "--run", RUN_ID, "--json"],
                     ["orca", "orchestration", "worker-list", "--environment", "local", "--run", RUN_ID, "--json", "--full"]],
                )
                self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0), {})
                reg = json.loads(host_reservations.registry_path(self.config_dir).read_text(encoding="utf-8"))
                self.assertEqual(reg["entries"], {})

    def test_s2_unsettled_or_waiting_or_server_record_refused_and_reservation_kept(self) -> None:
        """S2: succeeded+running, waitingOnHuman=True, server_record, or settled+live+active stay refused."""
        self._setup_open_local_submit()
        before = self._ledger_bytes()
        cases = (
            (
                "succeeded_stage_running",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "running",
                        "liveness": "exited",
                        "terminalState": "released",
                    },
                },
            ),
            (
                "succeeded_settled_waiting_on_human",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "settled",
                        "liveness": "exited",
                        "terminalState": "released",
                        "waitingOnHuman": True,
                    },
                },
            ),
            (
                "succeeded_stage_server_record",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "server_record",
                        "liveness": "exited",
                        "terminalState": "released",
                    },
                },
            ),
            (
                "succeeded_settled_live_active",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "settled",
                        "liveness": "live",
                        "terminalState": "active",
                    },
                },
            ),
            (
                "succeeded_missing_stage",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "liveness": "exited",
                        "terminalState": "released",
                    },
                },
            ),
        )
        for label, payload in cases:
            with self.subTest(case=label):
                runner, _ = self._make_worker_show_runner(payload)
                code, rows, _ = self._invoke(
                    "release",
                    self.NODE_ID,
                    "--reason",
                    "check refusal",
                    "--verify-stopped",
                    runner=runner,
                )
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self._ledger_bytes(), before)
                self.assertEqual(
                    host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0),
                    {"local": {"local": 1}},
                )

    def test_s3_dispatch_id_mismatch_with_settled_succeeded_refused(self) -> None:
        """S3: settled succeeded record with mismatched dispatchId stays refused and reservation kept."""
        self._setup_open_local_submit()
        before = self._ledger_bytes()
        payload = {
            "ok": True,
            "result": {
                "dispatchId": "ctx_other_9999",
                "state": "succeeded",
                "stage": "settled",
                "liveness": "exited",
                "terminalState": "released",
            },
        }
        runner, _ = self._make_worker_show_runner(payload)
        code, rows, _ = self._invoke(
            "release",
            self.NODE_ID,
            "--reason",
            "mismatch check",
            "--verify-stopped",
            runner=runner,
        )
        self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(
            host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0),
            {"local": {"local": 1}},
        )

        sub_ev = {"sample_ref": self.DISPATCH_ID, "placement": "local"}
        stopped, reason = exec_local_support.verify_orca_worker_stopped(
            sub_ev,
            resolved_placement="local",
            runner=runner,
            config_dir=self.config_dir,
        )
        self.assertEqual((stopped, reason), (False, "worker_status_dispatch_id_mismatch"))

    def test_s4_stopped_worker_existing_path_still_releases(self) -> None:
        """S4: existing stopped state path still releases and frees the reservation."""
        self._setup_open_local_submit()
        payload = {
            "ok": True,
            "result": {
                "dispatchId": self.DISPATCH_ID,
                "state": "stopped",
                "stage": "process_stopped",
                "liveness": "exited",
                "terminalState": "released",
                "waitingOnHuman": "unknown",
            },
        }
        runner, _ = self._make_worker_show_runner(payload)
        code, rows, err = self._invoke(
            "release",
            self.NODE_ID,
            "--reason",
            "operator stopped worker",
            "--verify-stopped",
            runner=runner,
        )
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(
            rows[0],
            {
                "released": True,
                "node": self.NODE_ID,
                "dispatch_id": self.DISPATCH_ID,
                "reason": "operator_stopped",
            },
        )
        self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0), {})

    def test_settled_non_live_liveness_releases_without_reclaimable_terminal_state(self) -> None:
        """Finding 1: settled succeeded/completed with liveness != live (e.g. unverifiable) releases even with active terminalState."""
        records = (
            (
                "completed_settled_unverifiable_active",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "completed",
                        "stage": "settled",
                        "liveness": "unverifiable",
                        "terminalState": "active",
                    },
                },
            ),
            (
                "succeeded_settled_unverifiable_active",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "succeeded",
                        "stage": "settled",
                        "liveness": "unverifiable",
                        "terminalState": "active",
                    },
                },
            ),
        )
        for label, payload in records:
            with self.subTest(record=label):
                self._reset_fixture()
                runner, _ = self._make_worker_show_runner(payload)
                code, rows, err = self._invoke(
                    "release",
                    self.NODE_ID,
                    "--reason",
                    "settled non-live worker",
                    "--verify-stopped",
                    runner=runner,
                )
                self.assertEqual(code, 0, (rows, err))
                self.assertEqual(
                    rows[0],
                    {
                        "released": True,
                        "node": self.NODE_ID,
                        "dispatch_id": self.DISPATCH_ID,
                        "reason": "operator_stopped",
                    },
                )
                self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0), {})
                reg = json.loads(host_reservations.registry_path(self.config_dir).read_text(encoding="utf-8"))
                self.assertEqual(reg["entries"], {})

    def test_existing_stopped_worker_nested_fields_unchanged_from_base(self) -> None:
        """Finding 2: nested worker.waitingOnHuman/worker.stage must not regress existing stopped-state release."""
        nested_stopped_records = (
            (
                "nested_worker_stopped_waiting_on_human_only_in_worker",
                {
                    "ok": True,
                    "result": {
                        "worker": {
                            "dispatchId": self.DISPATCH_ID,
                            "state": "stopped",
                            "liveness": "exited",
                            "waitingOnHuman": True,
                        },
                    },
                },
            ),
            (
                "nested_worker_stopped_server_record_only_in_worker",
                {
                    "ok": True,
                    "result": {
                        "worker": {
                            "dispatchId": self.DISPATCH_ID,
                            "state": "stopped",
                            "liveness": "exited",
                            "stage": "server_record",
                        },
                    },
                },
            ),
        )
        for label, payload in nested_stopped_records:
            with self.subTest(record=label):
                self._reset_fixture()
                runner, _ = self._make_worker_show_runner(payload)
                code, rows, err = self._invoke(
                    "release",
                    self.NODE_ID,
                    "--reason",
                    "stopped worker nested compatibility",
                    "--verify-stopped",
                    runner=runner,
                )
                self.assertEqual(code, 0, (rows, err))
                self.assertEqual(
                    rows[0],
                    {
                        "released": True,
                        "node": self.NODE_ID,
                        "dispatch_id": self.DISPATCH_ID,
                        "reason": "operator_stopped",
                    },
                )
                self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0), {})

        # Negative cases: settled succeeded with worker-only waitingOnHuman/server_record and stopped with unverifiable liveness stay refused.
        self._reset_fixture()
        before = self._ledger_bytes()
        refused_records = (
            (
                "nested_worker_succeeded_settled_waiting_on_human",
                {
                    "ok": True,
                    "result": {
                        "worker": {
                            "dispatchId": self.DISPATCH_ID,
                            "state": "succeeded",
                            "stage": "settled",
                            "liveness": "exited",
                            "waitingOnHuman": True,
                        },
                    },
                },
            ),
            (
                "nested_worker_succeeded_server_record",
                {
                    "ok": True,
                    "result": {
                        "worker": {
                            "dispatchId": self.DISPATCH_ID,
                            "state": "succeeded",
                            "stage": "server_record",
                            "liveness": "exited",
                        },
                    },
                },
            ),
            (
                "stopped_unverifiable_liveness_stays_refused",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": self.DISPATCH_ID,
                        "state": "stopped",
                        "stage": "settled",
                        "liveness": "unverifiable",
                        "terminalState": "reclaimable",
                    },
                },
            ),
        )
        for label, payload in refused_records:
            with self.subTest(refused=label):
                runner, _ = self._make_worker_show_runner(payload)
                code, rows, _ = self._invoke(
                    "release",
                    self.NODE_ID,
                    "--reason",
                    "check nested refusal",
                    "--verify-stopped",
                    runner=runner,
                )
                self.assertEqual((code, rows[0]), (1, {"released": False, "reason": "submission_live"}))
                self.assertEqual(self._ledger_bytes(), before)
                self.assertEqual(
                    host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0),
                    {"local": {"local": 1}},
                )

    def test_completed_case_insensitive_and_unreadable_behavior(self) -> None:
        """Verify case-insensitive completed/succeeded settled rules and unreadable fail-closed behavior."""
        sub_ev = {"sample_ref": self.DISPATCH_ID, "placement": "local"}
        accepted = (
            ("Completed_Live_Reclaimable", {"dispatchId": self.DISPATCH_ID, "state": "Completed", "stage": "Settled", "liveness": "Live", "terminalState": "Reclaimable"}, "completed"),
            ("SUCCEEDED_EXITED_no_terminal", {"dispatchId": self.DISPATCH_ID, "state": "SUCCEEDED", "stage": "SETTLED", "liveness": "EXITED"}, "succeeded"),
            ("completed_live_released", {"dispatchId": self.DISPATCH_ID, "state": "completed", "stage": "settled", "liveness": "live", "terminalState": "released"}, "completed"),
            ("completed_no_liveness", {"dispatchId": self.DISPATCH_ID, "state": "completed", "stage": "settled"}, "completed"),
            ("completed_unverifiable_active", {"dispatchId": self.DISPATCH_ID, "state": "completed", "stage": "settled", "liveness": "unverifiable", "terminalState": "active"}, "completed"),
        )
        for label, result, expected_state in accepted:
            with self.subTest(accepted=label):
                runner, _ = self._make_worker_show_runner({"ok": True, "result": result})
                self.assertEqual(
                    exec_local_support.verify_orca_worker_stopped(
                        sub_ev, resolved_placement="local", runner=runner, config_dir=self.config_dir,
                    ),
                    (True, expected_state),
                )

        rejected = (
            ("completed_live_active", {"dispatchId": self.DISPATCH_ID, "state": "completed", "stage": "settled", "liveness": "live", "terminalState": "active"}, "worker_still_live"),
            ("stopped_live_reclaimable_stays_refused", {"dispatchId": self.DISPATCH_ID, "state": "stopped", "stage": "settled", "liveness": "live", "terminalState": "reclaimable"}, "worker_still_live"),
            ("stopped_unverifiable_active_stays_refused", {"dispatchId": self.DISPATCH_ID, "state": "stopped", "stage": "settled", "liveness": "unverifiable", "terminalState": "active"}, "worker_still_live"),
        )
        for label, result, expected_reason in rejected:
            with self.subTest(rejected=label):
                runner, _ = self._make_worker_show_runner({"ok": True, "result": result})
                self.assertEqual(
                    exec_local_support.verify_orca_worker_stopped(
                        sub_ev, resolved_placement="local", runner=runner, config_dir=self.config_dir,
                    ),
                    (False, expected_reason),
                )

        bad_runner = lambda argv, **kw: exec_local.CommandResult(0, "{bad-json", "")
        self.assertEqual(
            exec_local_support.verify_orca_worker_stopped(
                sub_ev, resolved_placement="local", runner=bad_runner, config_dir=self.config_dir,
            ),
            (False, "worker_status_unreadable"),
        )


if __name__ == "__main__":
    unittest.main()
