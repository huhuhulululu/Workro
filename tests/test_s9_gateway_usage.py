"""Acceptance and unit tests for gateway-wide usage recording on codex seats (Issue 365)."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import mail_address
from workro import accept_policy, cli, exec_local, exec_local_report, remote_dispatch
from workro.ledger import Ledger

SUBMIT_TS = 1700000100.0
RECEIPT_TS = 1700000200.0
SYNTH_REPO = "example/synth-repo"
SYNTH_BASE_SHA = "a" * 40
SYNTH_TIP_SHA = "b" * 40


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, doc) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _write_fake_gateway(
    root: Path,
    *,
    csv_text: str = "",
    exit_code: int = 0,
    sleep_s: float = 0.0,
    counter_file: Path | None = None,
    argv_file: Path | None = None,
) -> Path:
    """Create an executable synthetic gateway stub passing keyallow._is_strict_command."""
    script = root / "bin" / "fake-gateway"
    script.parent.mkdir(parents=True, exist_ok=True)
    body = (
        f"#!{sys.executable}\n"
        "import json, sys, time\n"
        f"counter = {(str(counter_file) if counter_file is not None else None)!r}\n"
        f"argv_out = {(str(argv_file) if argv_file is not None else None)!r}\n"
        "if counter is not None:\n"
        "    with open(counter, 'a', encoding='utf-8') as fh:\n"
        "        fh.write('1\\n')\n"
        "if argv_out is not None:\n"
        "    with open(argv_out, 'w', encoding='utf-8') as fh:\n"
        "        json.dump(sys.argv[1:], fh)\n"
        f"if {sleep_s!r} > 0:\n"
        f"    time.sleep({sleep_s!r})\n"
        f"sys.stdout.write({csv_text!r})\n"
        "sys.stdout.flush()\n"
        f"raise SystemExit({exit_code!r})\n"
    )
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _short_timeout_ctx(seconds: float = 0.15):
    try:
        from workro import gateway_usage  # noqa: F401
    except ImportError:
        return contextlib.nullcontext()
    return patch("workro.gateway_usage.DEFAULT_TIMEOUT_S", seconds)


def _run_cli_status(state_dir: str) -> dict:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["--state-dir", state_dir, "status"])
    if rc != 0:
        raise AssertionError(f"workro status exited {rc}: {buf.getvalue()!r}")
    return json.loads(buf.getvalue().strip())


def _ok_orca_local_runner(argv, **kwargs):
    return exec_local.CommandResult(0, "", "")


class LateReportUsageTests(CliFlowMixin, unittest.TestCase):
    def test_report_after_start_timeout_uses_fenced_submit_without_dispatch_id(self):
        self.intake_plan_claim()
        self.assertEqual(self.route_node()[0], 0)
        runner, _ = self.make_runner(worker_start_exc=subprocess.TimeoutExpired(["worker-start"], 5))
        _, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(rows[0]["reason"], "worker_start_timeout")
        ledger = Ledger(self.state)
        submit, = [e for e in ledger.read_events() if e["type"] == "submit"]
        self.assertNotIn("sample_ref", submit)
        _write_json(self.config_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
        _write_json(self.config_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})
        _write_json(self.report_file, {
            "dispatch_id": self.DISPATCH_ID, "node_id": "impl-1", "task_id": "impl-1",
            "attempt_id": 1, "fence": 1, "exit_code": 0,
        })
        csv_text = "time,requested_model,provider,served_model,status\n"
        with patch("workro.gateway_usage._default_run_cmd", return_value=(0, csv_text)) as read:
            code, rows, _ = self.invoke("report", "impl-1", "--file", str(self.report_file), runner=runner)
        self.assertEqual(code, 0, rows)
        events = ledger.read_events()
        receipt, = [e for e in events if e["type"] == "receipt"]
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(read.call_count, 1)
        usage, = [e for e in events if e["type"] == "gateway_usage"]
        self.assertEqual(usage["status"], "ok")
        self.assertEqual(usage["gateway_wide_window"], {"start": submit["timestamp"], "end": receipt["timestamp"]})


class GatewayUsageAcceptanceTests(unittest.TestCase):
    def _setup_local_codex_seat(
        self,
        root: Path,
        *,
        node_id: str = "n-codex-1",
        task_id: str = "t-codex-1",
        attempt: int = 1,
        fence: int = 1,
        lane: str = "codex-local",
        agent: str = "codex",
        model: str = "model-a",
        family: str = "openai",
    ):
        cfg_dir = root / "config"
        state_dir = root / "state"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(str(state_dir))
        dispatch_id = f"ctx_{node_id.replace('-', '_')}"
        ledger.append_many(
            [
                {
                    "type": "claim",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "agent": agent,
                    "attempt": attempt,
                    "fence": fence,
                    "timestamp": SUBMIT_TS - 5.0,
                },
                {
                    "type": "route",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "placement": "local",
                    "lane": lane,
                    "agent": agent,
                    "model": model,
                    "effort": "high",
                    "account": "acct-a1",
                    "family": family,
                    "attempt": attempt,
                    "fence": fence,
                    "timestamp": SUBMIT_TS - 1.0,
                },
                {
                    "type": "submit",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": lane,
                    "agent": agent,
                    "model": model,
                    "effort": "high",
                    "account": "acct-a1",
                    "family": family,
                    "attempt": attempt,
                    "fence": fence,
                    "repo": SYNTH_REPO,
                    "sha": SYNTH_BASE_SHA,
                    "sample_ref": dispatch_id,
                    "state": "submitted",
                    "status": "submitted",
                    "timestamp": SUBMIT_TS,
                },
            ]
        )
        execution = exec_local.ExecutionResult(
            status="submitted",
            submitted=True,
            retryable=False,
            slot_kept=True,
            lane=lane,
            node_id=node_id,
            task_id=task_id,
            attempt_id=attempt,
            dispatch_id=dispatch_id,
            worktree_path=None,
            base_sha=SYNTH_BASE_SHA,
            target_repo_key=SYNTH_REPO,
            node_type="implement",
            agent=agent,
            model=model,
            effort="high",
            account_handle="acct-a1",
            family=family,
            fence=fence,
        )
        return cfg_dir, ledger, execution

    def _setup_remote_orca_codex_seat(
        self,
        root: Path,
        *,
        node_id: str = "n-rem-codex",
        task_id: str = "t-rem-codex",
        attempt: int = 1,
        fence: int = 1,
        lane: str = "codex-remote",
        model: str = "model-a",
    ):
        cfg_dir = root / "config"
        state_dir = root / "state"
        repo_dir = root / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        cfg_dir.mkdir(parents=True, exist_ok=True)
        fake_orca = root / "bin" / "fake-orca"
        fake_orca.parent.mkdir(parents=True, exist_ok=True)
        fake_orca.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_orca.chmod(0o755)
        _write_json(
            cfg_dir / "local-exec.json",
            {
                "orca_cmd": str(fake_orca),
                "git_cmd": "git",
                "repos": {SYNTH_REPO: str(repo_dir)},
                "repo_push_urls": {SYNTH_REPO: "https://example.invalid/synth-repo.git"},
                "orca": {
                    "enabled": True,
                    "environment": "synth-remote-env",
                    "command": str(fake_orca),
                    "agents": ["codex"],
                    "repo_selectors": {SYNTH_REPO: "name:synth-repo"},
                    "worker_identity": {"name": "Synth Worker", "email": mail_address("synth-worker")},
                    "poll_interval_s": 0.01,
                    "timeouts": {"submit_s": 10, "poll_s": 10, "collect_s": 30, "release_s": 10},
                },
            },
        )
        _write_json(
            cfg_dir / "lanes.json",
            {
                "stages": [{"name": "build", "placement_constraint": "any"}],
                "lanes": [
                    {
                        "id": lane,
                        "agent": "codex",
                        "account_lane": "codex",
                        "placement": "remote-a",
                        "priority": 1,
                        "key": "gateway",
                        "status": "live",
                    }
                ],
            },
        )
        ledger = Ledger(str(state_dir))
        dispatch_id = "ctx_remcodex01"
        branch = f"workro/{task_id}"
        ledger.append_many(
            [
                {
                    "type": "claim",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "agent": "codex",
                    "attempt": attempt,
                    "fence": fence,
                    "timestamp": SUBMIT_TS - 5.0,
                },
                {
                    "type": "route",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "placement": "remote-a",
                    "lane": lane,
                    "agent": "codex",
                    "model": model,
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": attempt,
                    "fence": fence,
                    "timestamp": SUBMIT_TS - 1.0,
                },
                {
                    "type": "submit",
                    "node": node_id,
                    "graph": task_id,
                    "feature": task_id,
                    "node_type": "implement",
                    "placement": "remote-a",
                    "lane": lane,
                    "agent": "codex",
                    "model": model,
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": attempt,
                    "fence": fence,
                    "repo": SYNTH_REPO,
                    "sha": SYNTH_BASE_SHA,
                    "branch": branch,
                    "sample_ref": dispatch_id,
                    "reason": "orca_env:synth-remote-env;attempt_task=0",
                    "state": "submitted",
                    "status": "submitted",
                    "timestamp": SUBMIT_TS,
                },
            ]
        )
        execution = exec_local.ExecutionResult(
            status="submitted",
            submitted=True,
            retryable=False,
            slot_kept=True,
            lane=lane,
            node_id=node_id,
            task_id=task_id,
            attempt_id=attempt,
            dispatch_id=dispatch_id,
            worktree_path=None,
            base_sha=SYNTH_BASE_SHA,
            target_repo_key=SYNTH_REPO,
            node_type="implement",
            agent="codex",
            model=model,
            effort="high",
            account_handle="acct-a1",
            family="openai",
            fence=fence,
            branch=branch,
        )

        def remote_runner(argv, **kwargs):
            if "worker-show" in argv:
                payload = json.dumps(
                    {"ok": True, "result": {"dispatchId": dispatch_id, "state": "succeeded", "waitingOnHuman": False}}
                )
                return exec_local.CommandResult(0, payload, "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected runner argv: {argv}")

        def git_runner(argv, **kwargs):
            if "ls-remote" in argv:
                return exec_local.CommandResult(0, f"{SYNTH_TIP_SHA}\trefs/heads/{branch}\n", "")
            raise AssertionError(f"unexpected git argv: {argv}")

        return cfg_dir, ledger, execution, remote_runner, git_runner

    def test_u1_all_own_failed_fallback_200_records_counts_and_derived_line_and_status(self) -> None:
        """U1: all own-provider calls failed and fallback 200 served another model."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-u1")
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 5)},model-a,provider-a,model-a,429",
                    f"{_iso(SUBMIT_TS + 10)},model-a,provider-a,model-a,500",
                    f"{_iso(SUBMIT_TS + 15)},model-a,provider-a,model-a,500",
                    f"{_iso(SUBMIT_TS + 20)},model-a,provider-b,model-b,200",
                    f"{_iso(SUBMIT_TS + 25)},model-a,provider-b,model-b,200",
                    f"{_iso(SUBMIT_TS + 30)},model-a,provider-b,model-b,200",
                    f"{_iso(SUBMIT_TS + 35)},model-a,provider-b,model-c,200",
                ]
            ) + "\n"
            argv_file = root / "gw_argv.json"
            gw = _write_fake_gateway(root, csv_text=csv_text, argv_file=argv_file)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            events = ledger.read_events()
            gw_events = [e for e in events if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1, "expected one gateway_usage event")
            ev = gw_events[0]
            self.assertEqual((ev["node"], ev["attempt"], ev["fence"]), ("n-u1", 1, 1))
            self.assertEqual(ev["status"], "ok")
            self.assertEqual(ev["gateway_wide_scope"], "gateway_wide_model_window_not_seat_proof")
            self.assertEqual(ev["gateway_wide_window"], {"start": SUBMIT_TS, "end": RECEIPT_TS})
            self.assertEqual(
                ev["gateway_wide_counts"],
                {
                    "own": {"model-a": {"429": 1, "500": 2}},
                    "fallback": {"model-b": {"200": 3}, "model-c": {"200": 1}},
                },
            )
            self.assertEqual(ev["gateway_usage_line"], "served by fallback as model-b")
            # Raw provider names and raw CSV rows are never persisted in the ledger event.
            serialized = json.dumps(ev)
            self.assertNotIn("provider-a", serialized)
            self.assertNotIn("provider-b", serialized)
            # CLI argv followed `<gateway_cmd> usage --csv --last <duration>`.
            recorded_argv = json.loads(argv_file.read_text(encoding="utf-8"))
            self.assertEqual(recorded_argv[:3], ["usage", "--csv", "--last"])
            self.assertRegex(recorded_argv[3], r"^[1-9][0-9]*[smhd]$")
            # workro status shows the derived line for this node.
            status_doc = _run_cli_status(ledger.state_dir)
            self.assertEqual(status_doc["nodes"]["n-u1"]["gateway_usage"], "served by fallback as model-b")

    def test_u2_own_provider_200_only_records_counts_without_derived_line(self) -> None:
        """U2: own-provider 200 rows only on the remote collect path; counts only, no derived line."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution, remote_runner, git_runner = self._setup_remote_orca_codex_seat(
                root, node_id="n-u2"
            )
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 10)},model-a,provider-a,model-a,200",
                    f"{_iso(SUBMIT_TS + 50)},model-a,provider-a,model-a,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            cres = remote_dispatch.collect_remote(
                execution,
                ledger=ledger,
                placement="remote-a",
                config_dir=cfg_dir,
                runner=remote_runner,
                git_runner=git_runner,
                now=RECEIPT_TS,
            )
            self.assertEqual(cres.outcome, "pushed")
            events = ledger.read_events()
            gw_events = [e for e in events if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1, "expected one gateway_usage event")
            ev = gw_events[0]
            self.assertEqual((ev["node"], ev["attempt"], ev["fence"]), ("n-u2", 1, 1))
            self.assertEqual(ev["status"], "ok")
            self.assertEqual(ev["gateway_wide_counts"], {"own": {"model-a": {"200": 2}}})
            self.assertNotIn("gateway_usage_line", ev)
            status_doc = _run_cli_status(ledger.state_dir)
            self.assertNotIn("gateway_usage", status_doc["nodes"]["n-u2"])

    def test_u3_timeout_and_nonzero_exit_preserve_receipt_and_record_unavailable(self) -> None:
        """U3: CLI nonzero exit or timeout leaves receipt/outcome intact and records usage_unavailable once."""
        cases = (
            ("nonzero_exit", {"exit_code": 2, "sleep_s": 0.0}, "exit_2"),
            ("timeout", {"exit_code": 0, "sleep_s": 5.0}, "timeout"),
        )
        for label, gw_opts, expected_reason in cases:
            with self.subTest(case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id=f"n-u3-{label}")
                gw = _write_fake_gateway(root, **gw_opts)
                _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
                _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

                # Count launches in the parent even when the timeout interrupts interpreter startup.
                with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn, _short_timeout_ctx(
                    0.15 if label == "timeout" else 5.0
                ):
                    res = exec_local_report.record_worker_report(
                        execution,
                        {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                        ledger=ledger,
                        runner=_ok_orca_local_runner,
                        config_dir=cfg_dir,
                        now=RECEIPT_TS,
                    )
                self.assertEqual((res.status, res.exit_code), ("completed", 0))
                events = ledger.read_events()
                receipts = [e for e in events if e.get("type") == "receipt"]
                self.assertEqual(len(receipts), 1)
                self.assertEqual((receipts[0]["status"], receipts[0]["exit_code"]), ("completed", 0))
                gw_events = [e for e in events if e.get("type") == "gateway_usage"]
                self.assertEqual(len(gw_events), 1, f"expected one gateway_usage event for {label}")
                ev = gw_events[0]
                self.assertEqual(ev["status"], "usage_unavailable")
                self.assertEqual(ev["reason"], expected_reason)
                self.assertNotIn("gateway_wide_counts", ev)
                self.assertNotIn("gateway_usage_line", ev)
                # Invoked strictly once (no retry loop).
                self.assertEqual(sum(call.args[0][0] == str(gw) for call in spawn.call_args_list), 1)

    def test_u4_rows_outside_window_or_other_model_not_counted(self) -> None:
        """U4: rows before submit, after receipt, or for another requested model are excluded."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-u4")
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    # Before submit window (excluded)
                    f"{_iso(SUBMIT_TS - 1)},model-a,provider-b,model-b,200",
                    "2023-11-14T22:14:59.999999999Z,model-a,provider-b,model-b,200",
                    # After receipt window (excluded)
                    f"{_iso(RECEIPT_TS + 1)},model-a,provider-b,model-b,200",
                    "2023-11-14T22:16:40.000000900Z,model-a,provider-b,model-b,200",
                    "1700000200.000000001,model-a,provider-b,model-b,200",
                    # Inside window, different requested model (excluded)
                    f"{_iso(SUBMIT_TS + 20)},model-other,provider-b,model-c,200",
                    # Exact boundary timestamps for requested model (included)
                    f"{_iso(SUBMIT_TS)},model-a,provider-a,model-a,200",
                    f"{_iso(RECEIPT_TS)},model-a,provider-a,model-a,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1, "expected one gateway_usage event")
            ev = gw_events[0]
            self.assertEqual(ev["status"], "ok")
            self.assertEqual(ev["gateway_wide_counts"], {"own": {"model-a": {"200": 2}}})
            self.assertNotIn("gateway_usage_line", ev)

    def test_u5_malformed_csv_missing_required_column_records_unavailable_no_partial_count(self) -> None:
        """U5: malformed CSV missing a required column or with a bad row yields usage_unavailable with no counts."""
        valid_prefix = (
            "time,requested_model,provider,served_model,status\n"
            "1700000110,model-a,provider-a,model-a,200\n"
        )
        malformed_cases = (
            (
                "missing_served_model_column",
                "\n".join(
                    [
                        "time,requested_model,provider,status",
                        f"{_iso(SUBMIT_TS + 10)},model-a,provider-a,200",
                    ]
                )
                + "\n",
            ),
            (
                "truncated_second_row_no_partial_count",
                valid_prefix + "1700000120,model-a,provider-b\n",
            ),
            ("invalid_offset", valid_prefix + "2023-11-14T23:15:10+00:60,model-a,provider-b,model-b,200\n"),
            ("bare_quote", valid_prefix + '1700000120,model-a,provider-b,model-b",200\n'),
        )
        for label, csv_text in malformed_cases:
            with self.subTest(case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id=f"n-u5-{label}")
                gw = _write_fake_gateway(root, csv_text=csv_text)
                _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
                _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

                res = exec_local_report.record_worker_report(
                    execution,
                    {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                    ledger=ledger,
                    runner=_ok_orca_local_runner,
                    config_dir=cfg_dir,
                    now=RECEIPT_TS,
                )
                self.assertEqual(res.status, "completed")
                gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
                self.assertEqual(len(gw_events), 1, f"expected one gateway_usage event for {label}")
                ev = gw_events[0]
                self.assertEqual(ev["status"], "usage_unavailable")
                self.assertTrue(isinstance(ev.get("reason"), str) and ev["reason"])
                self.assertNotIn("gateway_wide_counts", ev)
                self.assertNotIn("gateway_usage_line", ev)

    def test_no_gateway_cmd_appends_no_event_and_preserves_order(self) -> None:
        """When config.json has no gateway_cmd, append no gateway_usage event on local or remote paths."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution, remote_runner, git_runner = self._setup_remote_orca_codex_seat(
                root, node_id="n-nogw"
            )
            _write_json(cfg_dir / "config.json", {"gateway_prefix": "gw"})
            cres = remote_dispatch.collect_remote(
                execution,
                ledger=ledger,
                placement="remote-a",
                config_dir=cfg_dir,
                runner=remote_runner,
                git_runner=git_runner,
                now=RECEIPT_TS,
            )
            self.assertEqual(cres.outcome, "pushed")
            events = ledger.read_events()
            self.assertEqual([e["type"] for e in events[-2:]], ["receipt", "worker_release"])
            self.assertFalse(any(e.get("type") == "gateway_usage" for e in events))

    def test_invalid_config_records_usage_unavailable(self) -> None:
        """Corrupt config.json or invalid gateway_cmd or invalid keyallow-map records usage_unavailable."""
        for label, write_cfg in (
            ("corrupt_config_json", lambda d: (d / "config.json").write_text("{not-json", encoding="utf-8")),
            ("invalid_gateway_cmd", lambda d: _write_json(d / "config.json", {"gateway_cmd": "/bin/sh"})),
            (
                "invalid_keyallow_map",
                lambda d: (
                    _write_json(d / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"}),
                    (d / "keyallow-map.json").write_text('{"wrong": {}}', encoding="utf-8"),
                ),
            ),
        ):
            with self.subTest(case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id=f"n-badcfg-{label}")
                write_cfg(cfg_dir)
                res = exec_local_report.record_worker_report(
                    execution,
                    {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                    ledger=ledger,
                    runner=_ok_orca_local_runner,
                    config_dir=cfg_dir,
                    now=RECEIPT_TS,
                )
                self.assertEqual(res.status, "completed")
                gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
                self.assertEqual(len(gw_events), 1)
                self.assertEqual(gw_events[0]["status"], "usage_unavailable")
                self.assertNotIn("gateway_wide_counts", gw_events[0])

    def test_non_codex_seat_does_not_invoke_gateway_or_append_event(self) -> None:
        """Non-codex seats do not query gateway usage or append gateway_usage events."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(
                root, node_id="n-noncodex", lane="claude-local", agent="claude", model="model-x", family="anthropic"
            )
            counter_file = root / "invocations.log"
            gw = _write_fake_gateway(root, counter_file=counter_file, csv_text="time,requested_model,provider,served_model,status\n")
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a", "claude": "provider-b"}})
            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            self.assertFalse(counter_file.exists())
            self.assertFalse(any(e.get("type") == "gateway_usage" for e in ledger.read_events()))

    def test_failed_codex_review_leg_records_gateway_usage(self) -> None:
        """A failed codex review leg receipt via ReviewLegCollection records gateway_usage."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            ledger = Ledger(str(root / "state"))
            submit_ev = {
                "type": "submit",
                "node": "rev-codex-1",
                "graph": "t-rev-1",
                "feature": "t-rev-1",
                "node_type": "review",
                "placement": "local",
                "lane": "codex-local",
                "agent": "codex",
                "model": "model-a",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "sample_ref": "ctx_rev_1",
                "state": "submitted",
                "status": "submitted",
                "timestamp": SUBMIT_TS,
            }
            ledger.append_many(
                [
                    {
                        "type": "claim",
                        "node": "rev-codex-1",
                        "node_type": "review",
                        "agent": "codex",
                        "attempt": 1,
                        "fence": 1,
                        "timestamp": SUBMIT_TS - 2.0,
                    },
                    submit_ev,
                ]
            )
            now_ts = datetime.now(timezone.utc).timestamp()
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 5)},model-a,provider-a,model-a,500",
                    f"{_iso(min(now_ts - 1.0, SUBMIT_TS + 10))},model-a,provider-b,model-b,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            leg = accept_policy.ReviewLegCollection(
                ledger,
                "rev-codex-1",
                1,
                cfg_dir=str(cfg_dir),
                placement="local",
                did="ctx_rev_1",
                is_review=True,
                pending_submit=submit_ev,
                timeout_s=60.0,
                run_deadline=None,
                clock=lambda: 0.0,
            )
            self.assertTrue(leg._record_failure("review_leg_timeout", "ctx_rev_1"))
            gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["gateway_usage_line"], "served by fallback as model-b")

    def test_injectable_runner_reordered_headers_and_extra_columns(self) -> None:
        """gateway_usage parses strictly by header name regardless of column order or extra columns."""
        from workro import gateway_usage

        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            ledger = Ledger(str(root / "state"))
            _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})
            calls = []
            csv_text = "\n".join(
                [
                    "extra_col,status,served_model,provider,requested_model,time,cost_usd",
                    f"ignored,503,model-a,provider-a,model-a,{_iso(SUBMIT_TS + 2)},0.0",
                    f'"extra, ""quoted""\nfield",200,"model-b",provider-b,model-a,{_iso(SUBMIT_TS + 3)},0.01',
                ]
            ) + "\n"

            def fake_runner(argv, timeout=None, env=None):
                calls.append((list(argv), timeout))
                return 0, csv_text

            ev = gateway_usage.record_seat_usage(
                ledger,
                node_id="n-inj",
                attempt=2,
                fence=3,
                agent="codex",
                lane="codex",
                model="model-a",
                submit_ts=SUBMIT_TS,
                receipt_ts=RECEIPT_TS,
                config_dir=cfg_dir,
                runner=fake_runner,
                timeout=5.0,
            )
            self.assertIsNotNone(ev)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][:4], ["/opt/workro-example/bin/gw", "usage", "--csv", "--last"])
            self.assertEqual(calls[0][1], 5.0)
            self.assertEqual(
                ev["gateway_wide_counts"],
                {"own": {"model-a": {"503": 1}}, "fallback": {"model-b": {"200": 1}}},
            )
            self.assertEqual(ev["gateway_usage_line"], "served by fallback as model-b")

    def test_ledger_schema_validates_gateway_usage_fields_strictly(self) -> None:
        """Ledger rejects gateway_usage fields on other event types, bad counts, bad windows, or secrets."""
        from workro.ledger import LedgerError, validate_event

        valid_ev = {
            "type": "gateway_usage",
            "node": "n-schema",
            "attempt": 1,
            "fence": 1,
            "status": "ok",
            "gateway_wide_scope": "gateway_wide_model_window_not_seat_proof",
            "gateway_wide_window": {"start": SUBMIT_TS, "end": RECEIPT_TS},
            "gateway_wide_counts": {"fallback": {"model-b": {"200": 2}}},
            "gateway_usage_line": "served by fallback as model-b",
        }
        self.assertEqual(validate_event(valid_ev), valid_ev)
        self.assertEqual(validate_event({**valid_ev, "gateway_wide_counts": {}}), {**valid_ev, "gateway_wide_counts": {}})

        sk_secret = "sk" + "-placeholder1234567890"
        bad_events = (
            {"type": "receipt", "node": "n-schema", "gateway_wide_counts": {}},
            {"type": "claim", "node": "n-schema", "gateway_usage_line": "served by fallback as model-b"},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_counts": {"provider-a": {"model-a": {"200": 1}}}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_counts": {"own": {}}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_counts": {"own": {"model-a": {"200": 0}}}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_counts": {"own": {"model-a": {"200": True}}}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_counts": {"own": {sk_secret: {"200": 1}}}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_window": {"start": RECEIPT_TS, "end": SUBMIT_TS}},
            {"type": "gateway_usage", "node": "n-schema", "gateway_wide_scope": "single_seat_proof"},
            {"type": "gateway_usage", "node": "n-schema", "gateway_usage_line": "fallback model-b"},
            {"type": "gateway_usage", "node": "n-schema", "gateway_usage_line": "served by fallback as "},
            {"type": "gateway_usage", "node": "n-schema", "gateway_usage_line": f"served by fallback as {sk_secret}"},
        )
        for bad in bad_events:
            with self.subTest(bad=bad):
                with self.assertRaises(LedgerError):
                    validate_event(bad)

    def test_relative_last_duration_reaches_submit_after_worker_release_delay(self) -> None:
        """--last must reach submit time relative to query time even after a 90s worker-release delay."""
        for mode in ("wall_clock", "monotonic_clock"):
            with self.subTest(mode=mode), config_test_dir() as tmp:
                root = Path(tmp)
                cfg_dir, ledger, execution, base_remote_runner, git_runner = self._setup_remote_orca_codex_seat(
                    root, node_id=f"n-delay-{mode}"
                )
                _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
                _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

                wall_clock = [RECEIPT_TS]
                mono_clock = [1000.0]
                row_ts = SUBMIT_TS + 5.0
                seen_last: list[str] = []

                def delayed_remote_runner(argv, **kwargs):
                    if "worker-release" in argv:
                        if mode == "wall_clock":
                            wall_clock[0] += 90.0
                        else:
                            mono_clock[0] += 90.0
                    return base_remote_runner(argv, **kwargs)

                def relative_gateway_runner(argv, timeout=None, env=None):
                    last_arg = argv[argv.index("--last") + 1]
                    seen_last.append(last_arg)
                    assert last_arg.endswith("s")
                    last_s = int(last_arg[:-1])
                    query_now = wall_clock[0] if mode == "wall_clock" else (RECEIPT_TS + (mono_clock[0] - 1000.0))
                    rows = ["time,requested_model,provider,served_model,status"]
                    if row_ts >= query_now - last_s:
                        rows.append(f"{_iso(row_ts)},model-a,provider-b,model-b,200")
                    return 0, "\n".join(rows) + "\n"

                with patch("time.time", side_effect=lambda: wall_clock[0]):
                    cres = remote_dispatch.collect_remote(
                        execution,
                        ledger=ledger,
                        placement="remote-a",
                        config_dir=cfg_dir,
                        runner=delayed_remote_runner,
                        git_runner=git_runner,
                        now=RECEIPT_TS,
                        monotonic=lambda: mono_clock[0],
                        gateway_runner=relative_gateway_runner,
                    )
                self.assertEqual(cres.outcome, "pushed")
                self.assertEqual(len(seen_last), 1)
                self.assertGreaterEqual(int(seen_last[0][:-1]), 190)
                gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
                self.assertEqual(len(gw_events), 1)
                self.assertEqual(gw_events[0]["status"], "ok")
                self.assertEqual(gw_events[0]["gateway_wide_counts"], {"fallback": {"model-b": {"200": 1}}})
                self.assertEqual(gw_events[0]["gateway_usage_line"], "served by fallback as model-b")

    def test_u4_excludes_group_prefixed_model_when_no_group_launch(self) -> None:
        """U4: a bare model-a seat must not count requested_model=group/model-a; group launches match strictly."""
        from workro import gateway_usage

        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-u4-group")
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 10)},group/model-a,provider-b,model-c,200",
                    f"{_iso(SUBMIT_TS + 15)},provider-b/model-a,provider-b,model-c,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "ok")
            self.assertEqual(gw_events[0]["gateway_wide_counts"], {})
            self.assertNotIn("gateway_usage_line", gw_events[0])

            # Conversely, a seat that explicitly launched group/model-a matches only group/model-a.
            counts, derived, err = gateway_usage.parse_usage_csv(
                "\n".join(
                    [
                        "time,requested_model,provider,served_model,status",
                        f"{_iso(SUBMIT_TS + 10)},group/model-a,provider-b,model-c,200",
                        f"{_iso(SUBMIT_TS + 12)},model-a,provider-a,model-a,200",
                    ]
                )
                + "\n",
                requested_model="model-c",
                launch_model="group/model-a",
                own_provider="provider-a",
                window_start=SUBMIT_TS,
                window_end=RECEIPT_TS,
            )
            self.assertIsNone(err)
            self.assertEqual(counts, {"fallback": {"model-c": {"200": 1}}})
            self.assertEqual(derived, "served by fallback as model-c")

    def test_provider_class_resolves_account_lane_before_lane_id(self) -> None:
        """Lane id lookup in lanes.json resolves account_lane before consulting keyallow-map.json."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-acct-lane", lane="codex-local")
            _write_json(
                cfg_dir / "lanes.json",
                {
                    "stages": [{"name": "build", "placement_constraint": "any"}],
                    "lanes": [
                        {
                            "id": "codex-local",
                            "agent": "codex",
                            "account_lane": "lane-a",
                            "placement": "local",
                            "priority": 1,
                            "key": "gateway",
                            "status": "live",
                        },
                        {
                            "id": "codex-secondary",
                            "agent": "codex",
                            "account_lane": "codex-local",
                            "placement": "local",
                            "priority": 2,
                            "key": "gateway",
                            "status": "live",
                        },
                    ],
                },
            )
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 10)},model-a,provider-a,model-a,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(
                cfg_dir / "keyallow-map.json",
                {"lanes": {"lane-a": "provider-a", "codex-local": "provider-b"}},
            )

            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "ok")
            self.assertEqual(gw_events[0]["gateway_wide_counts"], {"own": {"model-a": {"200": 1}}})
            self.assertNotIn("gateway_usage_line", gw_events[0])

    def test_unmapped_account_lane_in_lanes_json_records_unavailable(self) -> None:
        """When lanes.json binds a lane to an unmapped account_lane, do not borrow agent's mapping."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-unmapped", lane="codex-local")
            _write_json(
                cfg_dir / "lanes.json",
                {
                    "stages": [{"name": "build", "placement_constraint": "any"}],
                    "lanes": [
                        {
                            "id": "codex-local",
                            "agent": "codex",
                            "account_lane": "lane-unmapped",
                            "placement": "local",
                            "priority": 1,
                            "key": "gateway",
                            "status": "live",
                        }
                    ],
                },
            )
            _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-b"}})
            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            gw_events = [e for e in ledger.read_events() if e.get("type") == "gateway_usage"]
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "usage_unavailable")
            self.assertEqual(gw_events[0]["reason"], "missing_lane_provider")

    def test_remote_orca_crash_recovery_records_gateway_usage(self) -> None:
        """Crash-recovery branch after durable worker_release appends failed receipt, release, and one gateway_usage."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution, remote_runner, git_runner = self._setup_remote_orca_codex_seat(
                root, node_id="n-rem-crash"
            )
            # Seed durable confirmed worker_release with no receipt or attempt_failed release.
            ledger.append(
                {
                    "type": "worker_release",
                    "node": execution.node_id,
                    "graph": execution.task_id,
                    "feature": execution.task_id,
                    "node_type": "implement",
                    "placement": "remote-a",
                    "lane": execution.lane,
                    "agent": "codex",
                    "model": execution.model,
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": execution.attempt_id,
                    "fence": execution.fence,
                    "sample_ref": execution.dispatch_id,
                    "branch": execution.branch,
                    "repo": SYNTH_REPO,
                    "sha": SYNTH_BASE_SHA,
                    "state": "released",
                    "status": "released",
                    "reason": "orca_worker_failed",
                    "timestamp": SUBMIT_TS + 50.0,
                }
            )
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    f"{_iso(SUBMIT_TS + 10)},model-a,provider-a,model-a,500",
                    f"{_iso(SUBMIT_TS + 20)},model-a,provider-b,model-b,200",
                ]
            ) + "\n"
            calls = []

            def gw_runner(argv, timeout=None, env=None):
                calls.append(list(argv))
                return 0, csv_text

            _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            cres = remote_dispatch.collect_remote(
                execution,
                ledger=ledger,
                placement="remote-a",
                config_dir=cfg_dir,
                runner=remote_runner,
                git_runner=git_runner,
                now=RECEIPT_TS,
                gateway_runner=gw_runner,
            )
            self.assertEqual(cres.outcome, "failed")
            self.assertEqual(len(calls), 1)
            events = ledger.read_events()
            receipts = [e for e in events if e.get("type") == "receipt"]
            releases = [e for e in events if e.get("type") == "release" and e.get("status") == "attempt_failed"]
            gw_events = [e for e in events if e.get("type") == "gateway_usage"]
            self.assertEqual(len(receipts), 1)
            self.assertEqual(len(releases), 1)
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "ok")
            self.assertEqual(gw_events[0]["gateway_usage_line"], "served by fallback as model-b")

    def test_status_recovers_remote_usage_once_before_collect(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, ledger, execution, runner, git_runner = self._setup_remote_orca_codex_seat(
                Path(tmp), attempt=2, fence=3,
            )
            ledger.append({
                "type": "worker_release", "node": execution.node_id, "status": "released",
                "attempt": 2, "fence": 3, "sample_ref": execution.dispatch_id, "timestamp": RECEIPT_TS,
            })
            _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})
            csv_text = (
                "time,requested_model,provider,served_model,status\n"
                "1700000120,model-a,provider-b,model-b,200\n"
            )
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_dir)}), patch(
                "workro.gateway_usage._default_run_cmd", return_value=(0, csv_text),
            ) as read:
                status = _run_cli_status(ledger.state_dir)
                result = remote_dispatch.collect_remote(
                    execution, ledger=ledger, config_dir=cfg_dir, runner=runner, git_runner=git_runner,
                )
                self.assertEqual(result.reason, "already_collected")
                self.assertEqual(read.call_count, 1)
            events = ledger.read_events()
            receipt, = [e for e in events if e["type"] == "receipt"]
            self.assertEqual(receipt["status"], "failed")
            usage, = [e for e in events if e["type"] == "gateway_usage"]
            self.assertEqual((usage["node"], usage["attempt"], usage["fence"]), (execution.node_id, 2, 3))
            self.assertEqual(usage["gateway_wide_window"], {"start": SUBMIT_TS, "end": RECEIPT_TS})
            self.assertEqual(status["nodes"][execution.node_id]["gateway_usage"], "served by fallback as model-b")

    def test_concurrent_failed_review_collection_reads_and_records_once(self) -> None:
        """Concurrent failed review collection for one Codex dispatch reads the gateway and appends usage once."""
        for mode in ("threaded", "reentrant"):
            with self.subTest(mode=mode), config_test_dir() as tmp:
                root = Path(tmp)
                cfg_dir = root / "config"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                ledger = Ledger(str(root / "state"))
                submit_ev = {
                    "type": "submit",
                    "node": f"rev-conc-{mode}",
                    "graph": "t-rev-conc",
                    "feature": "t-rev-conc",
                    "node_type": "review",
                    "placement": "local",
                    "lane": "codex-local",
                    "agent": "codex",
                    "model": "model-a",
                    "effort": "high",
                    "account": "acct-a1",
                    "family": "openai",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_rev_conc",
                    "state": "submitted",
                    "status": "submitted",
                    "timestamp": SUBMIT_TS,
                }
                ledger.append_many(
                    [
                        {
                            "type": "claim",
                            "node": submit_ev["node"],
                            "node_type": "review",
                            "agent": "codex",
                            "attempt": 1,
                            "fence": 1,
                            "timestamp": SUBMIT_TS - 2.0,
                        },
                        submit_ev,
                    ]
                )
                _write_json(cfg_dir / "config.json", {"gateway_cmd": "/opt/workro-example/bin/gw"})
                _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})
                csv_text = "\n".join(
                    [
                        "time,requested_model,provider,served_model,status",
                        f"{_iso(SUBMIT_TS + 5)},model-a,provider-b,model-b,200",
                    ]
                ) + "\n"

                def _make_leg():
                    return accept_policy.ReviewLegCollection(
                        ledger,
                        submit_ev["node"],
                        1,
                        cfg_dir=str(cfg_dir),
                        placement="local",
                        did="ctx_rev_conc",
                        is_review=True,
                        pending_submit=submit_ev,
                        timeout_s=60.0,
                        run_deadline=None,
                        clock=lambda: 0.0,
                    )

                entered = threading.Event()
                release = threading.Event()
                read_count = 0
                count_lock = threading.Lock()
                leg1, leg2 = _make_leg(), _make_leg()

                def controlled_run_cmd(argv, timeout=None, env=None):
                    nonlocal read_count
                    with count_lock:
                        read_count += 1
                    if mode == "threaded":
                        entered.set()
                        release.wait(timeout=5.0)
                    else:
                        leg2._record_failure("review_leg_timeout", "ctx_rev_conc")
                    return 0, csv_text

                with patch("workro.gateway_usage._default_run_cmd", side_effect=controlled_run_cmd):
                    if mode == "threaded":
                        results: list[bool] = []
                        t1 = threading.Thread(target=lambda: results.append(leg1._record_failure("review_leg_timeout", "ctx_rev_conc")))
                        t1.start()
                        self.assertTrue(entered.wait(timeout=5.0), "first collector never entered gateway runner")
                        self.assertTrue(leg2._record_failure("review_leg_timeout", "ctx_rev_conc"))
                        release.set()
                        t1.join(timeout=5.0)
                        self.assertFalse(t1.is_alive())
                        self.assertEqual(results, [True])
                    else:
                        self.assertTrue(leg1._record_failure("review_leg_timeout", "ctx_rev_conc"))

                events = ledger.read_events()
                receipts = [e for e in events if e.get("type") == "receipt"]
                gw_events = [e for e in events if e.get("type") == "gateway_usage"]
                self.assertEqual(len(receipts), 1)
                self.assertEqual(read_count, 1)
                self.assertEqual(len(gw_events), 1)
                self.assertEqual(gw_events[0]["gateway_usage_line"], "served by fallback as model-b")

    def test_timestamp_utc_overflow_records_usage_unavailable(self) -> None:
        """An overflowing ISO timestamp in CSV records usage_unavailable instead of silently dropping the event."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-ts-overflow")
            csv_text = "\n".join(
                [
                    "time,requested_model,provider,served_model,status",
                    "9999-12-31T23:59:59-01:00,model-a,provider-a,model-a,200",
                ]
            ) + "\n"
            gw = _write_fake_gateway(root, csv_text=csv_text)
            _write_json(cfg_dir / "config.json", {"gateway_cmd": str(gw)})
            _write_json(cfg_dir / "keyallow-map.json", {"lanes": {"codex": "provider-a"}})

            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual((res.status, res.exit_code), ("completed", 0))
            events = ledger.read_events()
            receipts = [e for e in events if e.get("type") == "receipt"]
            gw_events = [e for e in events if e.get("type") == "gateway_usage"]
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["status"], "completed")
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "usage_unavailable")
            self.assertEqual(gw_events[0]["reason"], "malformed_csv")
            self.assertNotIn("gateway_wide_counts", gw_events[0])

    def test_null_gateway_cmd_records_usage_unavailable(self) -> None:
        """config.json with {'gateway_cmd': null} is invalid config and records usage_unavailable."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, ledger, execution = self._setup_local_codex_seat(root, node_id="n-null-cmd")
            _write_json(cfg_dir / "config.json", {"gateway_cmd": None})
            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": execution.dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=_ok_orca_local_runner,
                config_dir=cfg_dir,
                now=RECEIPT_TS,
            )
            self.assertEqual(res.status, "completed")
            events = ledger.read_events()
            receipts = [e for e in events if e.get("type") == "receipt"]
            gw_events = [e for e in events if e.get("type") == "gateway_usage"]
            self.assertEqual(len(receipts), 1)
            self.assertEqual(len(gw_events), 1)
            self.assertEqual(gw_events[0]["status"], "usage_unavailable")
            self.assertEqual(gw_events[0]["reason"], "invalid_gateway_cmd")
            self.assertNotIn("gateway_wide_counts", gw_events[0])


if __name__ == "__main__":
    unittest.main()
