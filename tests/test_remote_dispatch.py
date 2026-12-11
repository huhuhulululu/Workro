"""Tests for non-local dispatch adapter (workro.remote_dispatch + dispatch.py hook)."""

from __future__ import annotations

import dataclasses
import datetime
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import (
    linux_home_path,
    macos_home_path,
    mail_address,
    private_host,
    private_ipv4,
    scp_remote,
    tailnet_host,
    tilde_home_path,
    windows_home_path,
)
from workro import exec_local, orca_probe, remote_dispatch
from workro.ledger import Ledger, validate_event
from workro.policy import policy_digest

FAKE_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"
_SYNTH_SECRET = "sk" + "-synthsecret1234567890"
_EXPECTED_SAMPLE_LINE = "真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）"
_EXPECTED_CADENCE_LINE = "推送节奏与时间盒：每完成一组改动即推送进展，截止时间前完成最终推送并列出未完成项而非继续推进；不做无边界扫查，仅运行指定的定向测试"
_SYNTH_COMMIT = "1234567890abcdef1234567890abcdef12345678"


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


def _parse_fake_log(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    calls: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line == "CALL":
            cur = {"argv": [], "stdin_bytes": None}
            calls.append(cur)
        elif cur is not None and line.startswith("ARG="):
            cur["argv"].append(line[4:])
        elif cur is not None and line.startswith("STDIN_BYTES="):
            cur["stdin_bytes"] = int(line.split("=", 1)[1])
    return calls


_DEFAULT_WORKTREE = object()


class RemoteDispatchAdapterTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake_log = self.root / "fake_calls.log"
        self.fake_env_log = self.root / "fake_env.log"
        self.ssh_bin = self.root / "fake_ssh_bin"
        self.ssh_bin.mkdir(exist_ok=True)
        fake_ssh = self.ssh_bin / "ssh"
        fake_ssh.write_text(
            '#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n',
            encoding="utf-8",
        )
        fake_ssh.chmod(0o700)
        path_patch = patch.dict(os.environ, {"PATH": f"{self.ssh_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)
        self.default_worktree = f"id:wt-1::{self.repo_dir}"
        self._configure_remote_env()

    def _preflight_ok_result(self) -> exec_local.CommandResult:
        from workro import rule_bundle
        return exec_local.CommandResult(0, f"rules_digest={rule_bundle.rules_digest(self.repo_dir)}\n", "")

    def _configure_remote_env(
        self,
        *,
        script: Optional[str] = str(FAKE_SCRIPT),
        host: Optional[str] = "synth-remote-host",
        worktree: Any = _DEFAULT_WORKTREE,
        wait_timeout_s: Optional[Any] = 5400,
        where: Optional[str] = "local",
        base: Optional[str] = None,
        push_url: Optional[str] = None,
        nested_all: bool = False,
        include_local_lane: bool = True,
    ) -> None:
        if worktree is _DEFAULT_WORKTREE:
            worktree = self.default_worktree
        lanes = [
            {
                "id": "codex-vm", "agent": "codex", "account_lane": "codex",
                "placement": "vm_pro", "priority": 0, "key": "direct", "status": "live",
                "entry": "scripts/cloud/agy-dispatch.sh",
                "submit_point": "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe", "source": "plan §7",
            }
        ]
        if include_local_lane:
            lanes.append({
                "id": "local_orca_worker", "agent": "codex", "account_lane": "codex",
                "placement": "local", "priority": 2, "key": "direct", "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe", "source": "plan §7",
            })
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        }
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: push_url or (self.root / "missing-remote.git").as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        rd: Dict[str, Any] = {}
        if nested_all:
            if script is not None:
                rd["script"] = script
            if host is not None:
                rd["host"] = host
        else:
            if script is not None:
                local_exec["remote_dispatch_script"] = script
            if host is not None:
                local_exec["remote_host"] = host
        if worktree is not None:
            rd["worktree"] = worktree
        if wait_timeout_s is not None:
            rd["wait_timeout_s"] = wait_timeout_s
        if where is not None:
            rd["where"] = where
        if base is not None:
            rd["base"] = base
        if rd:
            local_exec["remote_dispatch"] = rd
        self.write_operator_configs(lanes=lanes_doc, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )

    def _prepare_remote_routed_node(
        self, item_ref: str = "impl-1", owned_files: Optional[List[str]] = None
    ) -> None:
        self.intake_plan_claim(item_ref=item_ref, owned_files=owned_files or ["src/app.py"])
        code, rows, _ = self.route_node(item_ref)
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["decision"]["placement"], "vm_pro")
        self.assertEqual(rows[0]["decision"]["lane_id"], "codex-vm")

    def _execution_from_dispatch_row(self, row: dict) -> exec_local.ExecutionResult:
        fields = {k: row[k] for k in exec_local.ExecutionResult.__dataclass_fields__ if k in row}
        return exec_local.ExecutionResult(**fields)

    def test_remote_a_dispatch_rejects_old_non_agy_routes_before_submit(self) -> None:
        ledger = Ledger(self.state)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}):
            for agent, family, model in (("codex", "openai", "gpt-5.4"), ("grok", "xai", "grok-4"),
                                         ("claude", "anthropic", "claude-sonnet-4-6"),
                                         ("cursor", "openai", "composer-1"),
                                         ("agy", "google", "gemini-2.5-pro")):
                record = exec_local.DispatchRecord(
                    node_id="impl-1", task_id="impl-1", attempt_id=1, lane=f"{agent}-remote",
                    agent=agent, model=model, effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text="Bounded spec", node_type="implement", family=family, fence=1,
                )
                result = remote_dispatch.execute_remote(record, placement="remote-a", ledger=ledger)
                if agent == "agy":
                    self.assertEqual(result.status, "submitted")
                    argv, = [call["argv"] for call in _parse_fake_log(self.fake_log)]
                    self.assertEqual(argv[argv.index("--model") + 1], model)
                elif agent in ("codex", "grok"):
                    self.assertEqual((result.status, result.reason), ("rejected", "remote_a_orca_unconfigured"))
                    self.assertEqual(self.ledger_bytes(), b"")
                    self.assertFalse(self.fake_log.exists())
                else:
                    self.assertEqual((result.status, result.reason), ("rejected", "remote_a_requires_agy"))
                    self.assertEqual(self.ledger_bytes(), b"")
                    self.assertFalse(self.fake_log.exists())

    def test_remote_path_preflight_checks_git_root_before_submit(self) -> None:
        ssh = self.root / "ssh"
        ssh.write_text(
            '#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n',
            encoding="utf-8",
        )
        ssh.chmod(0o700)
        nested, non_repo = self.repo_dir / "nested", self.root / "non-repo"
        for directory in (nested, non_repo):
            directory.mkdir()
        self._prepare_remote_routed_node()
        before = self.ledger_bytes()
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}):
            for path in (nested, non_repo, self.root / "does-not-exist"):
                with self.subTest(path=path.name):
                    self._configure_remote_env(worktree=f"id:project::{path}")
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                    self.assertEqual((code, rows[0].get("reason")), (1, "remote_worktree_not_git"))
                    self.assertIs(rows[0]["submitted"], False)
                    self.assertEqual(self.ledger_bytes(), before)
                    self.assertFalse(self.fake_log.exists())
            self._configure_remote_env(worktree=f"path:{self.repo_dir}")
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
            self.assertEqual((code, rows[0]["status"]), (0, "submitted"))
            self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

    def test_remote_path_preflight_connection_error_is_safe_and_does_not_submit(self) -> None:
        ssh = self.root / "ssh"
        ssh.write_text(f"#!/bin/sh\nprintf '%s\\n' '{_SYNTH_SECRET}' >&2\nexit 255\n", encoding="utf-8")
        ssh.chmod(0o700)
        self._configure_remote_env(worktree=str(self.repo_dir))
        self._prepare_remote_routed_node()
        before = self.ledger_bytes()
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}):
            code, rows, stderr = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code, rows[0]["reason"]), (1, "remote_worktree_preflight_failed"))
        self.assertNotIn(_SYNTH_SECRET, json.dumps(rows) + stderr)
        self.assertEqual(self.ledger_bytes(), before)
        self.assertFalse(self.fake_log.exists())

    def test_dispatch_refuses_legacy_branch_before_wait(self) -> None:
        self._prepare_remote_routed_node()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "agy/impl-1"}):
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
            self.assertEqual((code, rows[0]["status"], rows[0]["reason"]), (1, "unknown_submitted", "invalid_remote_branch"))
            self.assertEqual(rows[0]["branch"], "workro/impl-1")
            self.assertEqual(self.invoke("collect", "impl-1")[0], 1)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

    def test_collect_push_failure_records_code_without_stderr(self) -> None:
        self._prepare_remote_routed_node()
        code, _, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0)
        with patch.dict(os.environ, {"FAKE_WAIT_RC": "23", "FAKE_WAIT_STDERR": f"push failed: {_SYNTH_SECRET}"}):
            code, rows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((code, rows[0]["exit_code"], rows[0]["reason"]), (1, 23, "remote_push_or_verify_failed"))
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], "remote_push_or_verify_failed")
        self.assertNotIn(_SYNTH_SECRET, self.ledger_bytes().decode())

    def test_dispatch_parse_ok_records_ledger_closes_stdin_scrubs_env_and_blocks_dup(self) -> None:
        self._prepare_remote_routed_node()
        env_patch = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_ENV_LOG": str(self.fake_env_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-remote-42",
            "FAKE_BRANCH": "workro/impl-1",
            "OPENAI_API_KEY": _SYNTH_SECRET,
            "GH_TOKEN": "gh" + "p_synth1234567890abcdef",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        row = rows[0]
        self.assertTrue(row["dispatched"])
        self.assertEqual(row["dispatch_outcome"], "dispatched")
        self.assertEqual(row["status"], "submitted")
        self.assertEqual(row["dispatch_id"], "term-remote-42")
        self.assertEqual(row["branch"], "workro/impl-1")
        self.assertEqual(row["task_id"], "impl-1")

        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["stdin_bytes"], 0)
        argv = calls[0]["argv"]
        prompt_path = Path(argv[argv.index("--prompt-file") + 1])
        # Placement vm_pro MUST yield operator-configured --where (local), never vm_pro.
        self.assertEqual(
            argv,
            [
                "--host", "synth-remote-host",
                "--where", "local",
                "--worktree", self.default_worktree,
                "--repo", self.REPO,
                "--task", "impl-1",
                "--prompt-file", str(prompt_path),
                "--model", "gpt-5.4",
                "--base", self.base_sha,
                "--purpose", "implement:impl-1",
            ],
        )
        self.assertTrue(prompt_path.is_file())
        self.assertEqual(stat.S_IMODE(prompt_path.stat().st_mode), 0o600)
        prompt_lines = prompt_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(prompt_lines[0], _EXPECTED_SAMPLE_LINE)
        self.assertEqual(prompt_lines[1], "允许写入的文件：src/app.py")
        self.assertNotIn("route_", "\n".join(prompt_lines))

        child_env = self.fake_env_log.read_text(encoding="utf-8")
        self.assertNotIn("OPENAI_API_KEY=", child_env)
        self.assertNotIn("GH_TOKEN=", child_env)

        events = Ledger(self.state).read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        submits = [ev for ev in events if ev["type"] == "submit"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0]["sample_ref"], "term-remote-42")
        self.assertEqual(submits[0]["branch"], "workro/impl-1")
        self.assertEqual(submits[0]["graph"], "impl-1")
        self.assertEqual(submits[0]["placement"], "vm_pro")
        self.assertEqual(submits[0]["lane"], "codex-vm")
        raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("synth-remote-host", raw_ledger)
        self.assertNotIn(self.default_worktree, raw_ledger)
        self.assertNotIn(str(FAKE_SCRIPT), raw_ledger)

        # Duplicate dispatch refused without re-invoking script or modifying ledger.
        before_bytes = self.ledger_bytes()
        with patch.dict(os.environ, env_patch, clear=False):
            code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "prior_attempt_pending_submit"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

    def test_prompt_header_allowed_files_where_mapping_and_operator_config_passthrough(self) -> None:
        # Routed placement vm_pro still passes configured --where (cloud) and all operator fields.
        nested_wt = f"id:wt-nested::{self.repo_dir}"
        self._configure_remote_env(
            nested_all=True,
            host="synth-nested-host",
            worktree=nested_wt,
            where="cloud",
            base="release/v1",
            wait_timeout_s=5400,
        )
        self._prepare_remote_routed_node(
            item_ref="impl-multi", owned_files=["src/app.py", "tests/test_app.py"]
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False):
            code, rows, _ = self.invoke("dispatch", "impl-multi", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["branch"], "workro/impl-multi")
        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        prompt_path = Path(argv[argv.index("--prompt-file") + 1])
        self.assertEqual(
            argv,
            [
                "--host", "synth-nested-host",
                "--where", "cloud",
                "--worktree", nested_wt,
                "--repo", self.REPO,
                "--task", "impl-multi",
                "--prompt-file", str(prompt_path),
                "--model", "gpt-5.4",
                "--base", "release/v1",
                "--purpose", "implement:impl-multi",
            ],
        )
        lines = prompt_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], _EXPECTED_SAMPLE_LINE)
        self.assertEqual(lines[1], "允许写入的文件：src/app.py, tests/test_app.py")
        self.assertEqual(lines[2], "时间预算：5400s")
        self.assertRegex(
            lines[3],
            rf"^{remote_dispatch.DEADLINE_UTC_PREFIX}\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}Z$",
        )
        self.assertEqual(lines[4], _EXPECTED_CADENCE_LINE)
        self.assertEqual(lines.count(_EXPECTED_CADENCE_LINE), 1)
        self.assertEqual(lines[5], remote_dispatch.ACCEPTANCE_ENV_LINE)
        self.assertEqual(lines.count(remote_dispatch.ACCEPTANCE_ENV_LINE), 1)
        self.assertEqual(lines[6], "验收命令：checks pass")
        self.assertEqual(sum(ln.startswith("验收命令：") for ln in lines[:8]), 1)
        generated_hdr = "\n".join(lines[: lines.index("")])
        for word in ("IMPORTANT", "MUST", "NEVER"):
            self.assertNotIn(word, generated_hdr)

        # Direct prompt helper test with explicit verify_commands, deadline, custom wait_timeout_s, and injected clock.
        rec_prompt = exec_local.DispatchRecord(
            node_id="n-style", task_id="t-style", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: implement feature", node_type="implement", family="openai", fence=1, branch="workro/n-style",
        )
        styled = remote_dispatch._compose_remote_prompt(
            rec_prompt,
            {"node": "n-style", "data_level": "normal", "verify_commands": ["python3 -m unittest"], "deadline": "2026-12-10T04:30:00Z"},
            None, [], 1800.0,
            clock=lambda: 1700000000.0,
        )
        self.assertEqual(
            styled.splitlines()[:8],
            [
                _EXPECTED_SAMPLE_LINE,
                "允许写入的文件：src/app.py",
                "时间预算：1800s",
                "截止时间（UTC）：2023-11-14T22:43:20Z",
                _EXPECTED_CADENCE_LINE,
                remote_dispatch.ACCEPTANCE_ENV_LINE,
                "验收命令：python3 -m unittest",
                "截止时间：2026-12-10T04:30:00Z",
            ],
        )
        self.assertEqual(styled.splitlines().count(remote_dispatch.ACCEPTANCE_ENV_LINE), 1)
        for word in ("IMPORTANT", "MUST", "NEVER"):
            self.assertNotIn(word, styled)

        # Negative-sample proof: fake script exits 64 without valid --where, --worktree, or prompt lines.
        good_prompt = self.root / "good_prompt.txt"
        good_prompt.write_text(f"{_EXPECTED_SAMPLE_LINE}\n允许写入的文件：src/app.py\n", encoding="utf-8")
        bad_no_sample = self.root / "bad_no_sample.txt"
        bad_no_sample.write_text("允许写入的文件：src/app.py\n\nBody\n", encoding="utf-8")
        bad_no_allow = self.root / "bad_no_allow.txt"
        bad_no_allow.write_text(f"{_EXPECTED_SAMPLE_LINE}\n\nBody\n", encoding="utf-8")
        for bad_args in (
            ["--where", "vm_pro", "--prompt-file", str(good_prompt), "--worktree", "wt-1"],
            ["--where", "local", "--prompt-file", str(bad_no_sample), "--worktree", "wt-1"],
            ["--where", "local", "--prompt-file", str(bad_no_allow), "--worktree", "wt-1"],
            ["--where", "local", "--prompt-file", str(good_prompt)],
        ):
            res = subprocess.run(
                [str(FAKE_SCRIPT), *bad_args],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 64, bad_args)

        # Direct normal-only assertion: _compose_remote_prompt refuses non-normal data levels.
        rec = exec_local.DispatchRecord(
            node_id="n-priv", task_id="t-priv", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="openai", fence=1, branch="workro/n-priv",
        )
        for bad_handover, bad_node in (
            ({"node": "n-priv", "data_level": "phi"}, None),
            ({"node": "n-priv", "data_level": "local_only"}, None),
            (None, {"id": "n-priv", "data_level": "phi"}),
        ):
            with self.assertRaises(AssertionError):
                remote_dispatch._compose_remote_prompt(rec, bad_handover, bad_node, [])

    def test_remote_prompt_states_verify_commands_once_with_acceptance_fallback(self) -> None:
        fixed_ts = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        rec = exec_local.DispatchRecord(
            node_id="n-vf", task_id="t-vf", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py", "tests/test_app.py"),
            spec_text=f"Goal: keep facts single-copy\nBase: {self.base_sha}\n",
            node_type="implement", family="openai", fence=1, branch="workro/n-vf",
        )
        from_acc = remote_dispatch._compose_remote_prompt(
            rec,
            {"node": "n-vf", "data_level": "normal", "acceptance": ["python3 -m unittest", "python3 scripts/leak_scan.py"]},
            None, [], 1800.0, now=fixed_ts,
        )
        hdr = from_acc.splitlines()[: from_acc.splitlines().index("")]
        self.assertEqual(
            hdr,
            [
                _EXPECTED_SAMPLE_LINE,
                "允许写入的文件：src/app.py, tests/test_app.py",
                "时间预算：1800s",
                "截止时间（UTC）：2026-12-10T12:30:00Z",
                _EXPECTED_CADENCE_LINE,
                remote_dispatch.ACCEPTANCE_ENV_LINE,
                "验收命令：python3 -m unittest; python3 scripts/leak_scan.py",
            ],
        )
        self.assertEqual(from_acc.count("允许写入的文件："), 1)
        self.assertEqual(from_acc.count("验收命令："), 1)
        self.assertEqual(from_acc.count("时间预算："), 1)
        self.assertEqual(from_acc.count(remote_dispatch.DEADLINE_UTC_PREFIX), 1)
        for dup in ("Allowed files:", "Verify commands:", "Deadline:", "截止时间："):
            self.assertNotIn(dup, from_acc)

        # Explicit verify_commands takes precedence over acceptance without duplicating 验收命令：.
        both = remote_dispatch._compose_remote_prompt(
            rec,
            {"node": "n-vf", "data_level": "normal", "verify_commands": ["pytest"], "acceptance": ["other"]},
            None, [], 1800.0, now=fixed_ts,
        )
        self.assertEqual(both.count("验收命令："), 1)
        self.assertIn("验收命令：pytest", both.splitlines())
        self.assertNotIn("other", both)

        # Whitespace-only verify_commands falls back cleanly to acceptance; absent both emits none.
        ws_fallback = remote_dispatch._compose_remote_prompt(
            rec,
            {"node": "n-vf", "data_level": "normal", "verify_commands": ["  "], "acceptance": ["python3 -m unittest"]},
            None, [], 1800.0, now=fixed_ts,
        )
        self.assertEqual(ws_fallback.count("验收命令："), 1)
        self.assertIn("验收命令：python3 -m unittest", ws_fallback.splitlines())

        neither = remote_dispatch._compose_remote_prompt(
            rec, {"node": "n-vf", "data_level": "normal"}, None, [], 1800.0, now=fixed_ts,
        )
        self.assertNotIn("验收命令：", neither)

    def test_remote_prompt_carries_macos_realpath_env_fact_once(self) -> None:
        env_line = remote_dispatch.ACCEPTANCE_ENV_LINE
        self.assertNotIn("\n", env_line)
        self.assertIn("macOS", env_line)
        self.assertIn("os.path.realpath", env_line)
        self.assertIn("符号链接", env_line)
        for word in ("IMPORTANT", "MUST", "NEVER"):
            self.assertNotIn(word, env_line)

        rec = exec_local.DispatchRecord(
            node_id="n-env", task_id="t-env", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: verify acceptance env fact", node_type="implement", family="openai",
            fence=1, branch="workro/n-env",
        )
        composed = remote_dispatch._compose_remote_prompt(rec, {"node": "n-env", "data_level": "normal"}, None, [])
        composed_lines = composed.splitlines()
        header_lines = composed_lines[: composed_lines.index("")]
        self.assertEqual(composed_lines[0], _EXPECTED_SAMPLE_LINE)
        self.assertEqual(composed_lines.count(env_line), 1)
        self.assertEqual(composed.count(env_line), 1)
        self.assertEqual(header_lines.count(env_line), 1)

        # End-to-end dispatch writes the exact same single fact line into --prompt-file.
        self._prepare_remote_routed_node(item_ref="impl-env")
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False):
            code, rows, _ = self.invoke("dispatch", "impl-env", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        argv = _parse_fake_log(self.fake_log)[0]["argv"]
        prompt_text = Path(argv[argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
        prompt_lines = prompt_text.splitlines()
        self.assertEqual(prompt_lines[0], _EXPECTED_SAMPLE_LINE)
        self.assertEqual(prompt_lines.count(env_line), 1)
        self.assertEqual(prompt_text.count(env_line), 1)

    def test_remote_prompt_states_push_cadence_and_timebox_once_directly_after_deadline(self) -> None:
        fixed_ts = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        for label, spec_text, handover in (
            ("plain_spec", "Goal: bounded change", {"node": "n-cad", "data_level": "normal"}),
            (
                "with_verify_and_free_text",
                "Goal: unique-marker-alpha-999\nDetails: do not interpolate into cadence line",
                {"node": "n-cad", "data_level": "normal", "verify_commands": ["python3 -m unittest tests.test_app"]},
            ),
        ):
            with self.subTest(case=label):
                rec = exec_local.DispatchRecord(
                    node_id="n-cad", task_id="t-cad", attempt_id=1, lane="codex-vm",
                    agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text=spec_text, node_type="implement", family="openai",
                    fence=1, branch="workro/n-cad",
                )
                composed = remote_dispatch._compose_remote_prompt(rec, handover, None, [], 1800.0, now=fixed_ts)
                lines = composed.splitlines()
                header = lines[: lines.index("")]
                dl_idx = [i for i, ln in enumerate(header) if ln.startswith(remote_dispatch.DEADLINE_UTC_PREFIX)]
                self.assertEqual(dl_idx, [3])
                self.assertEqual(header[dl_idx[0] + 1], _EXPECTED_CADENCE_LINE)
                self.assertEqual(lines.count(_EXPECTED_CADENCE_LINE), 1)
                self.assertEqual(composed.count(_EXPECTED_CADENCE_LINE), 1)
                self.assertEqual(composed.count("推送节奏与时间盒："), 1)
                self.assertNotIn("unique-marker-alpha-999", header[dl_idx[0] + 1])
                for word in ("IMPORTANT", "MUST", "NEVER"):
                    self.assertNotIn(word, header[dl_idx[0] + 1])

        # End-to-end dispatch writes the exact same fixed line once, directly after the UTC deadline line.
        self._prepare_remote_routed_node(item_ref="impl-cad")
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False):
            code, rows, _ = self.invoke("dispatch", "impl-cad", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        argv = _parse_fake_log(self.fake_log)[0]["argv"]
        prompt_text = Path(argv[argv.index("--prompt-file") + 1]).read_text(encoding="utf-8")
        prompt_lines = prompt_text.splitlines()
        dl_idx = next(i for i, ln in enumerate(prompt_lines) if ln.startswith(remote_dispatch.DEADLINE_UTC_PREFIX))
        self.assertEqual(prompt_lines[dl_idx + 1], _EXPECTED_CADENCE_LINE)
        self.assertEqual(prompt_lines.count(_EXPECTED_CADENCE_LINE), 1)
        self.assertEqual(prompt_text.count(_EXPECTED_CADENCE_LINE), 1)

    def test_remote_prompt_states_deterministic_utc_deadline_next_to_budget(self) -> None:
        rec = exec_local.DispatchRecord(
            node_id="n-dl", task_id="t-dl", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: plan against absolute UTC deadline", node_type="implement",
            family="openai", fence=1, branch="workro/n-dl",
        )
        handover = {"node": "n-dl", "data_level": "normal"}
        cases = (
            ("default_5400", "2026-12-10T10:00:00Z", 5400.0, "时间预算：5400s", "2026-12-10T11:30:00Z"),
            ("custom_1800", "2026-12-10T10:00:00Z", 1800.0, "时间预算：1800s", "2026-12-10T10:30:00Z"),
            ("day_rollover", "2026-12-10T23:30:00Z", 5400.0, "时间预算：5400s", "2026-12-11T01:00:00Z"),
            ("year_rollover", "2026-12-31T23:00:00Z", 5400.0, "时间预算：5400s", "2027-01-01T00:30:00Z"),
            ("fractional_wait", "2026-12-10T10:00:00Z", 1800.4, "时间预算：1801s", "2026-12-10T10:30:00Z"),
        )
        for label, start_iso, wait_s, exp_budget, exp_dl_iso in cases:
            with self.subTest(case=label):
                start_ts = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00")).timestamp()
                clock_calls: List[int] = []

                def _clock() -> float:
                    clock_calls.append(1)
                    return start_ts

                prompt = remote_dispatch._compose_remote_prompt(rec, handover, None, [], wait_s, clock=_clock)
                self.assertEqual(len(clock_calls), 1)
                lines = prompt.splitlines()
                header = lines[: lines.index("")]
                self.assertEqual(
                    header,
                    [
                        _EXPECTED_SAMPLE_LINE,
                        "允许写入的文件：src/app.py",
                        exp_budget,
                        f"{remote_dispatch.DEADLINE_UTC_PREFIX}{exp_dl_iso}",
                        _EXPECTED_CADENCE_LINE,
                        remote_dispatch.ACCEPTANCE_ENV_LINE,
                    ],
                )
                parsed = datetime.datetime.fromisoformat(exp_dl_iso.replace("Z", "+00:00"))
                self.assertEqual(parsed.tzinfo, datetime.timezone.utc)
                for word in ("IMPORTANT", "MUST", "NEVER"):
                    self.assertNotIn(word, "\n".join(header))

        # Explicit now takes precedence over clock without calling clock.
        should_not_call: List[int] = []
        now_ts = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        via_now = remote_dispatch._compose_remote_prompt(
            rec, handover, None, [], 3600.0, now=now_ts, clock=lambda: (should_not_call.append(1), 0.0)[1]
        )
        self.assertEqual(should_not_call, [])
        self.assertEqual(via_now.splitlines()[2:4], ["时间预算：3600s", "截止时间（UTC）：2026-12-10T13:00:00Z"])

        # Output is always UTC regardless of local TZ.
        orig_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Shanghai"
            if hasattr(time, "tzset"):
                time.tzset()
            tz_prompt = remote_dispatch._compose_remote_prompt(rec, handover, None, [], 5400.0, clock=lambda: now_ts)
            self.assertEqual(tz_prompt.splitlines()[3], "截止时间（UTC）：2026-12-10T13:30:00Z")
        finally:
            if orig_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = orig_tz
            if hasattr(time, "tzset"):
                time.tzset()

    def test_execute_remote_uses_injected_clock_for_prompt_deadline_and_ledger(self) -> None:
        self._configure_remote_env(wait_timeout_s=7200)
        self._prepare_remote_routed_node(item_ref="impl-clk")
        ledger = Ledger(self.state)
        fixed_ts = datetime.datetime(2026, 12, 10, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        clock_ticks: List[int] = []

        def _fake_clock() -> float:
            clock_ticks.append(1)
            return fixed_ts

        rec = exec_local.DispatchRecord(
            node_id="impl-clk", task_id="impl-clk", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: deterministic clock dispatch", node_type="implement",
            family="openai", fence=1, branch="workro/impl-clk",
        )
        env_patch = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-clk-1",
            "FAKE_BRANCH": "workro/impl-clk",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            res = remote_dispatch.execute_remote(rec, placement="vm_pro", ledger=ledger, clock=_fake_clock)
        self.assertEqual(res.status, "submitted")
        self.assertEqual(len(clock_ticks), 1)

        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        prompt_path = Path(os.path.realpath(calls[0]["argv"][calls[0]["argv"].index("--prompt-file") + 1]))
        lines = prompt_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            lines[:6],
            [
                _EXPECTED_SAMPLE_LINE,
                "允许写入的文件：src/app.py",
                "时间预算：7200s",
                "截止时间（UTC）：2026-12-10T14:00:00Z",
                _EXPECTED_CADENCE_LINE,
                remote_dispatch.ACCEPTANCE_ENV_LINE,
            ],
        )
        events = ledger.read_events()
        submits = [ev for ev in events if ev["type"] == "submit" and ev["node"] == "impl-clk"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0]["timestamp"], fixed_ts)

        # CLI dispatch path picks up clock via exec_local.time.time and writes exact UTC deadline.
        self.tearDown()
        self.setUp()
        self._configure_remote_env(wait_timeout_s=5400)
        self._prepare_remote_routed_node(item_ref="impl-cli-clk")
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False), \
                patch.object(exec_local.time, "time", return_value=fixed_ts):
            code, rows, _ = self.invoke("dispatch", "impl-cli-clk", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        cli_calls = _parse_fake_log(self.fake_log)
        cli_prompt = Path(os.path.realpath(cli_calls[0]["argv"][cli_calls[0]["argv"].index("--prompt-file") + 1]))
        self.assertEqual(
            cli_prompt.read_text(encoding="utf-8").splitlines()[2:6],
            [
                "时间预算：5400s",
                "截止时间（UTC）：2026-12-10T13:30:00Z",
                _EXPECTED_CADENCE_LINE,
                remote_dispatch.ACCEPTANCE_ENV_LINE,
            ],
        )

        # Invalid clock values fail closed with zero ledger writes and zero script invocations.
        for bad_label, bad_val in (
            ("none", None),
            ("negative", -1.0),
            ("nan", float("nan")),
            ("overflow", 1e20),
        ):
            with self.subTest(invalid_clock=bad_label):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node(item_ref="impl-bad-clk")
                bad_ledger = Ledger(self.state)
                before_bytes = self.ledger_bytes()
                bad_rec = exec_local.DispatchRecord(
                    node_id="impl-bad-clk", task_id="impl-bad-clk", attempt_id=1, lane="codex-vm",
                    agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
                    spec_text="Goal: invalid clock", node_type="implement",
                    family="openai", fence=1, branch="workro/impl-bad-clk",
                )
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    bad_res = remote_dispatch.execute_remote(
                        bad_rec, placement="vm_pro", ledger=bad_ledger, clock=lambda v=bad_val: v
                    )
                self.assertEqual((bad_res.status, bad_res.submitted, bad_res.reason), ("rejected", False, "invalid_timestamp"))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(_parse_fake_log(self.fake_log), [])

    def test_missing_terminal_branch_crash_and_timeout_record_unknown_submitted_no_redispatch(self) -> None:
        cases = (
            ("missing_terminal", {"FAKE_DISPATCH_MODE": "missing_terminal"}, None, "missing_remote_terminal", "dispatch_failed"),
            ("missing_branch", {"FAKE_DISPATCH_MODE": "missing_branch"}, None, "missing_remote_branch", "dispatch_failed"),
            ("conflict_terminal", {"FAKE_DISPATCH_MODE": "conflict_terminal"}, None, "invalid_remote_terminal", "dispatch_failed"),
            ("conflict_terminal_oneline", {"FAKE_DISPATCH_MODE": "conflict_terminal_oneline"}, None, "invalid_remote_terminal", "dispatch_failed"),
            ("bad_branch", {"FAKE_DISPATCH_MODE": "bad_branch"}, None, "invalid_remote_branch", "dispatch_failed"),
            ("prose_only", {"FAKE_DISPATCH_MODE": "prose_only"}, None, "missing_remote_terminal", "dispatch_failed"),
            ("crash_after_launch", {"FAKE_DISPATCH_MODE": "crash", "FAKE_DISPATCH_RC": "7"}, None, "remote_dispatch_orca_terminal", "dispatch_failed"),
            ("timeout_after_launch", {"FAKE_DISPATCH_MODE": "ok", "FAKE_SLEEP": "5"}, "0.2", "remote_dispatch_timeout", "timed_out"),
        )
        for label, extra_env, timeout_arg, expected_reason, expected_outcome in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                env_patch = {"FAKE_LOG": str(self.fake_log), **extra_env}
                cmd = ["dispatch", "impl-1", "--spec-file", str(self.spec_file)]
                if timeout_arg is not None:
                    cmd.extend(["--timeout-s", timeout_arg])
                with patch.dict(os.environ, env_patch, clear=False):
                    code, rows, _ = self.invoke(*cmd)
                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["dispatched"])
                self.assertEqual(rows[0]["status"], "unknown_submitted")
                self.assertTrue(rows[0]["reason"].startswith(expected_reason), rows[0]["reason"])
                self.assertEqual(rows[0]["dispatch_outcome"], expected_outcome)
                self.assertEqual(rows[0]["terminal_reason"], "submission_unknown")

                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertEqual(len([e for e in events if e["type"] == "unknown_submitted"]), 1)
                _, st_rows, _ = self.invoke("status")
                self.assertTrue(st_rows[0]["nodes"]["impl-1"]["unknown_submitted"])

                # Second dispatch MUST be refused and NEVER re-invoke script.
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False):
                    code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((code2, rows2[0]["reason"]), (1, "unknown_submitted"))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

    def test_collect_wait_maps_exit_0_20_other_and_timeout_to_ledger(self) -> None:
        cases = (
            ("exit_0_pushed", {"FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": _SYNTH_COMMIT, "FAKE_BRANCH": "workro/impl-1"}, 5.0, "pushed", "pushed", 0, _SYNTH_COMMIT, "done", False),
            ("exit_20_needs_human", {"FAKE_WAIT_RC": "20"}, 5.0, "needs_human", "needs_human", 20, None, "claimed", False),
            ("exit_1_failed", {"FAKE_WAIT_RC": "1"}, 5.0, "failed", "failed", 1, None, "claimed", False),
            ("exit_24", {"FAKE_WAIT_RC": "24"}, 5.0, "failed", "ref_scope_or_snapshot", 24, None, "claimed", False),
            ("exit_124", {"FAKE_WAIT_RC": "124"}, 5.0, "failed", "timeout", 124, None, "claimed", False),
            ("exit_255", {"FAKE_WAIT_RC": "255"}, 5.0, "failed", "failed", 255, None, "claimed", False),
            ("exit_42_failed", {"FAKE_WAIT_RC": "42"}, 5.0, "failed", "failed", 42, None, "claimed", False),
            ("wait_timeout", {"FAKE_WAIT_RC": "0", "FAKE_SLEEP": "5"}, 0.2, "needs_human", "collect_timeout", None, None, "unknown_submitted", True),
        )
        for label, wait_env, timeout_s, exp_outcome, exp_reason, exp_rc, exp_commit, exp_status, exp_unknown in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-w-1", "FAKE_BRANCH": "workro/impl-1"}, clear=False):
                    dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual(dcode, 0, drows)
                execution = self._execution_from_dispatch_row(drows[0])
                ledger = Ledger(self.state)
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), **wait_env}, clear=False):
                    cres = remote_dispatch.collect_remote(execution, ledger=ledger, timeout_s=timeout_s)
                self.assertEqual(cres.outcome, exp_outcome)
                self.assertEqual(cres.reason, exp_reason)
                self.assertEqual(cres.exit_code, exp_rc)
                self.assertEqual(cres.commit, exp_commit)
                self.assertEqual(cres.terminal, "term-w-1")
                self.assertEqual(cres.branch, "workro/impl-1")
                self.assertEqual(cres.task_id, "impl-1")

                calls = _parse_fake_log(self.fake_log)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1]["stdin_bytes"], 0)
                exp_timeout_arg = str(max(1, int(timeout_s if timeout_s >= 1 else 1)))
                self.assertEqual(
                    calls[1]["argv"],
                    ["wait", "--host", "synth-remote-host", "--terminal", "term-w-1", "--task", "impl-1", "--branch", "workro/impl-1", "--timeout", exp_timeout_arg],
                )

                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                if exp_rc is not None:
                    receipts = [e for e in events if e["type"] == "receipt"]
                    self.assertEqual(len(receipts), 1)
                    self.assertEqual(receipts[0]["exit_code"], exp_rc)
                    self.assertEqual(receipts[0]["reason"], exp_reason)
                    self.assertEqual(receipts[0]["branch"], "workro/impl-1")
                    self.assertEqual(receipts[0]["sample_ref"], "term-w-1")
                    self.assertEqual(receipts[0].get("commit"), exp_commit)
                    if exp_rc not in (0, 24):
                        self.assertEqual(receipts[0]["state"], "writer_unconfirmed")
                        self.assertEqual(receipts[0]["status"], exp_outcome)
                        self.assertFalse(any(event["type"] == "release" for event in events))
                        self.assertEqual(self.invoke("release", "impl-1", "--reason", "operator request")[1][0]["reason"], "submission_live")
                _, st_rows, _ = self.invoke("status")
                self.assertEqual(st_rows[0]["nodes"]["impl-1"]["state"], exp_status)
                self.assertEqual(st_rows[0]["nodes"]["impl-1"]["unknown_submitted"], exp_unknown)

                if exp_rc == 24:
                    self.assertEqual(receipts[0]["state"], "retryable_failed")
                    with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0", "FAKE_BRANCH": "workro/impl-1"}):
                        code, rows, _ = self.invoke("collect", "impl-1")
                    self.assertEqual((code, rows[0]["status"]), (0, "completed"), rows)
                    self.assertEqual(_parse_fake_log(self.fake_log)[-1]["argv"][:4], calls[1]["argv"][:4])
                    self.assertEqual(self.invoke("status")[1][0]["nodes"]["impl-1"]["state"], "done")
                    continue

                # Second collect_remote must be refused without re-invoking wait.
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0"}, clear=False):
                    cres2 = remote_dispatch.collect_remote(execution, ledger=ledger, timeout_s=5.0)
                self.assertEqual(cres2.outcome, "refused")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(_parse_fake_log(self.fake_log)), 2)

                if exp_unknown or exp_rc not in (0, 24):
                    ncode, nrows, _ = self.invoke("next")
                    self.assertEqual((ncode, nrows[0]["claimable"]), (0, False))

    def test_collect_host_change_and_scrubbed_wait_stderr(self) -> None:
        script = self.root / "wait-error.sh"
        script.write_text(
            '#!/bin/sh\nif [ "$1" = wait ]; then\n'
            '  printf "%s\\n" "missing refs-before snapshot: /synthetic/opaque credential=fixture" >&2\n'
            '  exit 24\nfi\n'
            f'exec "{FAKE_SCRIPT}" "$@"\n', encoding="utf-8",
        )
        script.chmod(0o700)
        self._configure_remote_env(script=str(script))
        self._prepare_remote_routed_node()
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        before = self.ledger_bytes()
        self._configure_remote_env(script=str(script), host="other-host")
        self.assertEqual(self.invoke("collect", "impl-1")[1][0]["reason"], "remote_host_changed")
        self.assertEqual(self.ledger_bytes(), before)
        self._configure_remote_env(script=str(script))
        code, rows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((code, rows[0]["exit_code"]), (1, 24))
        reason = "ref_scope_or_snapshot: missing refs-before snapshot"
        self.assertEqual(rows[0]["reason"], reason)
        self.assertEqual(Ledger(self.state).read_events()[-1]["reason"], reason)
        self.assertTrue(self.invoke("collect", "impl-1")[1][0]["retryable"])

    def test_collect_ls_remote_commit_fallback_and_missing_commit_fail_closed(self) -> None:
        # Build a local bare 'remote' repo with a real branch commit; never touch registered repo.
        bare = self.root / "remote_bare.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        scratch = self.root / "push_src"
        subprocess.run(["git", "clone", str(self.repo_dir), str(scratch)], check=True, capture_output=True)
        git_env = dict(os.environ, GIT_AUTHOR_NAME="workro-test", GIT_AUTHOR_EMAIL="workro-test.invalid", GIT_COMMITTER_NAME="workro-test", GIT_COMMITTER_EMAIL="workro-test.invalid")
        (scratch / "src").mkdir(exist_ok=True)
        (scratch / "src" / "app.py").write_text("print('remote')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(scratch), "add", "src/app.py"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(scratch), "commit", "-m", "remote change"], check=True, env=git_env, capture_output=True)
        pushed_sha = subprocess.check_output(["git", "-C", str(scratch), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(scratch), "push", str(bare), "HEAD:refs/heads/workro/impl-1"], check=True, capture_output=True)

        # 1. Wait prints no full 40-hex commit -> falls back to git ls-remote <push_url> refs/heads/<branch> without registered-repo git.
        self._configure_remote_env(push_url=bare.as_uri())
        self._prepare_remote_routed_node()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-lsr-1", "FAKE_BRANCH": "workro/impl-1"}, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        execution = self._execution_from_dispatch_row(drows[0])
        git_calls: List[Dict[str, Any]] = []
        def _spy_git(argv, *, cwd=None, env=None, timeout=None):
            git_calls.append({"argv": list(argv), "cwd": cwd, "env": dict(env or {})})
            proc = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True, check=False)
            return proc.returncode, proc.stdout, proc.stderr
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0", "FAKE_WAIT_STDOUT": f"status=done commit={pushed_sha[:7]}"}, clear=False):
            cres = remote_dispatch.collect_remote(execution, ledger=Ledger(self.state), timeout_s=5.0, git_runner=_spy_git)
        self.assertEqual((cres.outcome, cres.exit_code, cres.branch, cres.commit), ("pushed", 0, "workro/impl-1", pushed_sha))
        self.assertEqual(len(git_calls), 1)
        self.assertIn("ls-remote", git_calls[0]["argv"])
        self.assertEqual(git_calls[0]["argv"][-1], "refs/heads/workro/impl-1")
        self.assertNotIn(str(self.repo_dir), " ".join(git_calls[0]["argv"]))
        self.assertNotEqual(os.path.realpath(git_calls[0]["cwd"]), os.path.realpath(str(self.repo_dir)))
        self.assertEqual(git_calls[0]["env"].get("GIT_CONFIG_NOSYSTEM"), "1")
        receipts = [e for e in Ledger(self.state).read_events() if e["type"] == "receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual((receipts[0]["commit"], receipts[0]["branch"], receipts[0]["exit_code"]), (pushed_sha, "workro/impl-1", 0))
        _, st_rows, _ = self.invoke("status")
        self.assertEqual(st_rows[0]["nodes"]["impl-1"]["state"], "done")

        # 2. A full commit from the legacy branch cannot satisfy a missing task branch.
        self.tearDown()
        self.setUp()
        bare2 = self.root / "remote_empty.git"
        subprocess.run(["git", "init", "--bare", str(bare2)], check=True, capture_output=True)
        self._configure_remote_env(push_url=bare2.as_uri())
        self._prepare_remote_routed_node()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-lsr-2", "FAKE_BRANCH": "workro/impl-1"}, clear=False):
            dcode2, drows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode2, 0, drows2)
        exec2 = self._execution_from_dispatch_row(drows2[0])
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0", "FAKE_WAIT_STDOUT": f"status=done terminal=term-lsr-2 branch=agy/impl-1 commit={_SYNTH_COMMIT}"}, clear=False):
            cres2 = remote_dispatch.collect_remote(exec2, ledger=Ledger(self.state), timeout_s=5.0)
        self.assertEqual((cres2.outcome, cres2.reason, cres2.commit), ("failed", "collect_remote_commit_not_found", None))
        _, st_rows2, _ = self.invoke("status")
        self.assertEqual(st_rows2[0]["nodes"]["impl-1"]["state"], "unknown_submitted")

    def test_collect_prints_cloud_ask_on_failure_and_ignores_symlink(self) -> None:
        self._prepare_remote_routed_node()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-ask-1", "FAKE_BRANCH": "workro/impl-1"}, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        wt_dir = self.root / "worker_ask_dir"
        wt_dir.mkdir()
        (wt_dir / "CLOUD_ASK.md").write_text("Question: scope mismatch on file X\n", encoding="utf-8")
        execution = exec_local.ExecutionResult(**{**{k: drows[0][k] for k in exec_local.ExecutionResult.__dataclass_fields__ if k in drows[0]}, "worktree_path": str(wt_dir)})
        buf = io.StringIO()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "20"}, clear=False), patch("sys.stderr", buf):
            cres = remote_dispatch.collect_remote(execution, ledger=Ledger(self.state), timeout_s=5.0)
        self.assertEqual((cres.outcome, cres.reason), ("needs_human", "needs_human"))
        self.assertIn("Question: scope mismatch on file X", buf.getvalue())

        # Symlinked CLOUD_ASK.md must be ignored (nofollow).
        sym_dir = self.root / "worker_sym_dir"
        sym_dir.mkdir()
        outside = self.root / "outside.txt"
        outside.write_text("should-not-print\n", encoding="utf-8")
        (sym_dir / "CLOUD_ASK.md").symlink_to(outside)
        buf2 = io.StringIO()
        with patch("sys.stderr", buf2):
            remote_dispatch._print_cloud_ask(str(sym_dir))
        self.assertEqual(buf2.getvalue(), "")

    def test_collect_uses_operator_wait_timeout_default(self) -> None:
        for label, cfg_timeout, expected_arg in (
            ("configured_5400", 5400, "5400"),
            ("configured_7200", 7200, "7200"),
            ("omitted_defaults_5400", None, "5400"),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_remote_env(wait_timeout_s=cfg_timeout)
                self._prepare_remote_routed_node()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-t-1", "FAKE_BRANCH": "workro/impl-1"}, clear=False):
                    dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual(dcode, 0, drows)
                execution = self._execution_from_dispatch_row(drows[0])
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": _SYNTH_COMMIT, "FAKE_BRANCH": "workro/impl-1"}, clear=False):
                    cres = remote_dispatch.collect_remote(execution, ledger=Ledger(self.state))
                self.assertEqual((cres.outcome, cres.exit_code, cres.commit), ("pushed", 0, _SYNTH_COMMIT))
                calls = _parse_fake_log(self.fake_log)
                self.assertEqual(len(calls), 2)
                self.assertEqual(
                    calls[1]["argv"],
                    ["wait", "--host", "synth-remote-host", "--terminal", "term-t-1", "--task", "impl-1", "--branch", "workro/impl-1", "--timeout", expected_arg],
                )

    def test_missing_or_invalid_operator_config_refused_with_zero_writes(self) -> None:
        non_exec = self.root / "non_exec.sh"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        cases = (
            ("missing_exec_json", None, None, "wt-1", "local", None, None, True, "missing_exec_config"),
            ("missing_script", None, "synth-remote-host", "wt-1", "local", None, None, False, "missing_remote_dispatch_script"),
            ("missing_host", str(FAKE_SCRIPT), None, "wt-1", "local", None, None, False, "missing_remote_host"),
            ("missing_worktree", str(FAKE_SCRIPT), "synth-remote-host", None, "local", None, None, False, "missing_remote_worktree"),
            ("empty_worktree", str(FAKE_SCRIPT), "synth-remote-host", "", "local", None, None, False, "missing_remote_worktree"),
            ("missing_where", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", None, None, None, False, "missing_remote_where"),
            ("empty_where", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "", None, None, False, "missing_remote_where"),
            ("invalid_where_placement", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "vm_pro", None, None, False, "invalid_remote_where"),
            ("invalid_where_flag", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "-cloud", None, None, False, "invalid_remote_where"),
            ("invalid_worktree_flag", str(FAKE_SCRIPT), "synth-remote-host", "-bad-wt", "local", None, None, False, "invalid_remote_worktree"),
            ("invalid_worktree_space", str(FAKE_SCRIPT), "synth-remote-host", "bad wt", "local", None, None, False, "invalid_remote_worktree"),
            ("invalid_worktree_dotdot", str(FAKE_SCRIPT), "synth-remote-host", "a/../b", "local", None, None, False, "invalid_remote_worktree"),
            ("secret_in_worktree", str(FAKE_SCRIPT), "synth-remote-host", _SYNTH_SECRET, "local", None, None, False, "invalid_remote_worktree"),
            ("relative_script", "./fake_agy_dispatch.sh", "synth-remote-host", "wt-1", "local", None, None, False, "invalid_remote_dispatch_script"),
            ("blocked_shell", "/bin/sh", "synth-remote-host", "wt-1", "local", None, None, False, "invalid_remote_dispatch_script"),
            ("non_executable_script", str(non_exec), "synth-remote-host", "wt-1", "local", None, None, False, "remote_dispatch_script_not_executable"),
            ("invalid_host_flag", str(FAKE_SCRIPT), "-bad-host", "wt-1", "local", None, None, False, "invalid_remote_host"),
            ("invalid_host_space", str(FAKE_SCRIPT), "bad host", "wt-1", "local", None, None, False, "invalid_remote_host"),
            ("secret_in_host", str(FAKE_SCRIPT), _SYNTH_SECRET, "wt-1", "local", None, None, False, "invalid_remote_host"),
            ("invalid_base", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "local", "../main", None, False, "invalid_remote_base"),
            ("invalid_wait_timeout_zero", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "local", None, 0, False, "invalid_wait_timeout_s"),
            ("invalid_wait_timeout_bool", str(FAKE_SCRIPT), "synth-remote-host", "wt-1", "local", None, True, False, "invalid_wait_timeout_s"),
        )
        for label, script_val, host_val, wt_val, where_val, base_val, wto_val, unlink_cfg, expected_reason in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                if unlink_cfg:
                    (self.config_dir / "local-exec.json").unlink()
                else:
                    le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
                    for k in ("remote_dispatch_script", "remote_host", "remote_worktree", "remote_where", "remote_dispatch"):
                        le.pop(k, None)
                    if script_val is not None:
                        le["remote_dispatch_script"] = script_val
                    if host_val is not None:
                        le["remote_host"] = host_val
                    rd: Dict[str, Any] = {}
                    if wt_val is not None:
                        rd["worktree"] = wt_val
                    if where_val is not None:
                        rd["where"] = where_val
                    if base_val is not None:
                        rd["base"] = base_val
                    if wto_val is not None:
                        rd["wait_timeout_s"] = wto_val
                    if rd:
                        le["remote_dispatch"] = rd
                    (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(_parse_fake_log(self.fake_log), [])

        # Non-dict remote_dispatch and conflicting top-level vs nested keys refuse cleanly.
        for bad_label, patch_fn, exp_err in (
            ("non_dict_remote_dispatch", lambda le: le.__setitem__("remote_dispatch", "bad"), "invalid_exec_config"),
            ("conflicting_host", lambda le: le["remote_dispatch"].__setitem__("host", "other-host"), "invalid_remote_host"),
        ):
            with self.subTest(case=bad_label):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
                patch_fn(le)
                (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
                before_bytes = self.ledger_bytes()
                code_b, rows_b, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((code_b, rows_b[0]["dispatched"], rows_b[0]["reason"]), (1, False, exp_err))
                self.assertEqual(self.ledger_bytes(), before_bytes)

        # Symlinked local-exec.json and collect_remote missing config must also refuse cleanly.
        self.tearDown()
        self.setUp()
        self._prepare_remote_routed_node()
        target_cfg = self.root / "real_exec.json"
        target_cfg.write_text((self.config_dir / "local-exec.json").read_text(encoding="utf-8"), encoding="utf-8")
        (self.config_dir / "local-exec.json").unlink()
        (self.config_dir / "local-exec.json").symlink_to(target_cfg)
        before_bytes = self.ledger_bytes()
        code_s, rows_s, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code_s, rows_s[0]["dispatched"], rows_s[0]["reason"]), (1, False, "invalid_exec_config"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # collect_remote refuses when remote config missing or execution not submitted.
        (self.config_dir / "local-exec.json").unlink()
        submitted_ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="codex-vm", node_id="impl-1", task_id="impl-1", attempt_id=1,
            dispatch_id="term-cfg-1", branch="workro/impl-1", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            family="openai", fence=1, target_repo_key=self.REPO, base_sha=self.base_sha,
        )
        cres_missing = remote_dispatch.collect_remote(submitted_ex, ledger=Ledger(self.state), timeout_s=5.0)
        self.assertEqual((cres_missing.outcome, cres_missing.reason), ("refused", "missing_exec_config"))
        unsub_ex = exec_local.ExecutionResult(status="rejected", submitted=False, retryable=False, slot_kept=False)
        cres_unsub = remote_dispatch.collect_remote(unsub_ex, ledger=Ledger(self.state), timeout_s=5.0)
        self.assertEqual((cres_unsub.outcome, cres_unsub.reason), ("refused", "not_submitted"))

    def test_phi_and_local_only_never_sent_remote(self) -> None:
        # 1. Existing route egress gate blocks phi/local_only when only remote lanes exist.
        for level in ("phi", "local_only"):
            with self.subTest(layer="route_egress", data_level=level):
                self.tearDown()
                self.setUp()
                self._configure_remote_env(include_local_lane=False)
                handover = {
                    "item_ref": f"priv-{level}", "repo": self.REPO, "acceptance": ["ok"],
                    "data_level": level, "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z",
                    "kind": "implement", "source": {"plan_sha256": self.PLAN_SHA, "approval": "appr-1"},
                    "base_sha": self.base_sha, "owned_files": ["src/app.py"],
                }
                self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
                self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
                self.assertEqual(self.invoke("plan", f"priv-{level}")[0], 0)
                self.assertEqual(self.invoke("next")[0], 0)
                rcode, rrows, _ = self.route_node(f"priv-{level}")
                self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["reason"]), (1, False, "data_level_local_only"))

                # 2. Defense-in-depth: even with a forged non-local route in ledger, dispatch refuses.
                Ledger(self.state).append({
                    "type": "route", "node": f"priv-{level}", "fence": 1, "lane": "codex-vm",
                    "placement": "vm_pro", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                    "account": "acct-a1", "family": "openai", "single_legal_candidate": True, "reason": "forged",
                })
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    dcode, drows, _ = self.invoke("dispatch", f"priv-{level}", "--spec-file", str(self.spec_file))
                self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["reason"]), (1, False, "data_level_local_only"))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(_parse_fake_log(self.fake_log), [])
                self.assertFalse((Path(self.state) / "specs").exists())

    def test_local_placement_unchanged_even_when_remote_config_present(self) -> None:
        # Local lane wins when priority is lower (0 < 5) and still uses Orca worker-start, never remote script.
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes_doc["lanes"]:
            lane["priority"] = 0 if lane["placement"] == "local" else 5
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        self.intake_plan_claim(item_ref="impl-local", owned_files=["src/app.py"])
        rcode, rrows, _ = self.route_node("impl-local")
        self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "local"))

        runner, calls = self.make_runner()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-local", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self.assertTrue(drows[0]["dispatched"])
        self.assertEqual(drows[0]["dispatch_id"], self.DISPATCH_ID)
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(len([c for c, _ in calls if c[:3] == ["orca", "orchestration", "worker-start"]]), 1)

    def test_no_shell_expansion_and_secret_in_purpose_refused(self) -> None:
        pwn = self.root / "pwned_marker"
        ledger = Ledger(self.state)
        record = exec_local.DispatchRecord(
            node_id="impl-1", task_id="impl-1", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="openai", fence=1, branch="workro/impl-1",
        )
        # Secret in purpose refused with zero writes and zero invocation.
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            bad_res = remote_dispatch.execute_remote(
                record, placement="vm_pro", ledger=ledger, purpose=f"fix {_SYNTH_SECRET}"
            )
        self.assertEqual((bad_res.status, bad_res.reason), ("rejected", "invalid_purpose"))
        self.assertEqual(_parse_fake_log(self.fake_log), [])

        # Shell metacharacters passed verbatim in argv list (no shell execution).
        tricky = f"; touch {pwn} $(echo bad)"
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok"}, clear=False):
            ok_res = remote_dispatch.execute_remote(record, placement="vm_pro", ledger=ledger, purpose=tricky)
        self.assertEqual(ok_res.status, "submitted")
        self.assertFalse(pwn.exists())
        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--purpose") + 1], tricky)

    def test_parse_dispatch_stdout_one_line_multiline_and_edge_cases(self) -> None:
        uuid_term = "term_00000000-0000-4000-8000-000000000042"
        tail_sha = "0123456789abcdef" * 4
        real_dispatch_stdout = (
            "WARN: 控制台登记失败，不影响退出码\n"
            "agy-dispatch --host：转发到 synth-remote-host 执行（用对方的 orca、agy 与额度）\n"
            f'dispatch-record {{"tail_appended":true,"tail_sha256":"{tail_sha}","sample":"{_EXPECTED_SAMPLE_LINE}"}}\n'
            "clone=/var/tmp/agy-work/synth-clone-1\n"
            f"terminal={uuid_term} branch=workro/impl-1\n"
        )
        reordered_with_json_decoy = (
            "WARN: 看板回写失败（branch=main）\n"
            f"terminal={uuid_term} branch=workro/impl-1\n"
            f'dispatch-record {{"tail_appended":true,"tail_sha256":"{tail_sha}","sample":"terminal=term_fake branch=main"}}\n'
            "clone=/var/tmp/agy-work/dir with spaces\n"
        )
        valid_cases = (
            ("real_full_dispatch_stdout", real_dispatch_stdout, (uuid_term, "workro/impl-1", None)),
            ("reordered_with_json_decoy", reordered_with_json_decoy, (uuid_term, "workro/impl-1", None)),
            ("real_one_line", f"terminal={uuid_term} branch=workro/impl-1\n", (uuid_term, "workro/impl-1", None)),
            ("preamble_and_trailing_blanks", f"info: base branch=main\nterminal={uuid_term} branch=workro/impl-1\n\n  \n", (uuid_term, "workro/impl-1", None)),
            ("reversed_order_tabs_crlf", f"  branch=workro/impl-1\t  terminal={uuid_term}  \r\n", (uuid_term, "workro/impl-1", None)),
            ("extra_kv_token", f"status=ok terminal={uuid_term} branch=workro/impl-1\n", (uuid_term, "workro/impl-1", None)),
            ("separate_lines", f"terminal={uuid_term}\nbranch=workro/impl-1\n", (uuid_term, "workro/impl-1", None)),
            ("separate_lines_reversed", f"branch=workro/impl-1\nterminal={uuid_term}\n", (uuid_term, "workro/impl-1", None)),
            ("separate_lines_with_preamble", f"info: base branch=main\nterminal={uuid_term}\nbranch=workro/impl-1\n", (uuid_term, "workro/impl-1", None)),
        )
        for label, stdout, expected in valid_cases:
            with self.subTest(valid=label):
                self.assertEqual(remote_dispatch._parse_dispatch_stdout(stdout), expected)

        invalid_cases = (
            ("empty", "", (None, None, "missing_remote_terminal")),
            ("blank_only", "   \n\n", (None, None, "missing_remote_terminal")),
            ("json_dispatch_record_only", 'dispatch-record {"sample":"terminal=term_fake branch=workro/fake"}\n', (None, None, "missing_remote_terminal")),
            ("conflict_terminal_oneline", "terminal=term-1 terminal=term-2 branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("conflict_terminal_two_full_lines", "terminal=term-1 branch=workro/impl-1\nterminal=term-2 branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("conflict_branch_oneline", "terminal=term-1 branch=workro/a branch=workro/b\n", (None, None, "invalid_remote_branch")),
            ("conflict_terminal_multiline", "terminal=term-1\nterminal=term-2\nbranch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("empty_terminal_oneline", "terminal= branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("empty_branch_oneline", "terminal=term-1 branch=\n", (None, None, "invalid_remote_branch")),
            ("space_in_branch_oneline", "terminal=term-1 branch=workro/bad branch\n", (None, None, "invalid_remote_terminal")),
            ("space_in_terminal_oneline", "terminal=term 1 branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("space_in_branch_multiline", "terminal=term-1\nbranch=workro/bad branch\n", ("term-1", None, "invalid_remote_branch")),
            ("bad_branch_oneline", "terminal=term-1 branch=-bad-branch\n", ("term-1", None, "invalid_remote_branch")),
            ("dotdot_terminal", "terminal=term..1 branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("secret_terminal", f"terminal={_SYNTH_SECRET} branch=workro/impl-1\n", (None, None, "invalid_remote_terminal")),
            ("secret_branch", f"terminal=term-1 branch=workro/{_SYNTH_SECRET}\n", ("term-1", None, "invalid_remote_branch")),
        )
        for label, stdout, expected in invalid_cases:
            with self.subTest(invalid=label):
                self.assertEqual(remote_dispatch._parse_dispatch_stdout(stdout), expected)

        # Wait stdout parsing: full 40-hex commit from ls-remote line; never 7-char status commit; ignore JSON.
        other_sha = "abcdef1234567890abcdef1234567890abcdef12"
        real_wait_stdout = (
            "agy-dispatch --host：转发到 synth-remote-host 执行（用对方的 orca、agy 与额度）\n"
            f"远端候选提交 {_SYNTH_COMMIT[:7]}（等待代理停下或收尾标记）\n"
            f"ls-remote: {_SYNTH_COMMIT}\trefs/heads/workro/impl-1\n"
            f"status=done terminal={uuid_term} branch=workro/impl-1 commit={_SYNTH_COMMIT[:7]}\n"
        )
        self.assertEqual(remote_dispatch._parse_wait_commit(real_wait_stdout, "workro/impl-1"), (_SYNTH_COMMIT, False))
        self.assertEqual(
            remote_dispatch._parse_wait_commit(
                f'dispatch-record {{"note":"commit={other_sha}"}}\n{real_wait_stdout}',
                "workro/impl-1",
            ),
            (_SYNTH_COMMIT, False),
        )
        short_only_wait = (
            "agy-dispatch --host：转发到 synth-remote-host 执行（用对方的 orca、agy 与额度）\n"
            f"远端候选提交 {_SYNTH_COMMIT[:7]}（等待代理停下或收尾标记）\n"
            f"status=done terminal={uuid_term} branch=workro/impl-1 commit={_SYNTH_COMMIT[:7]}\n"
        )
        self.assertEqual(remote_dispatch._parse_wait_commit(short_only_wait, "workro/impl-1"), (None, False))
        self.assertEqual(remote_dispatch._parse_wait_commit(real_wait_stdout, "workro/other-task"), (None, False))

        # Fake script output contract check for both dispatch and wait phases.
        sample_prompt = self.root / "contract_prompt.txt"
        sample_prompt.write_text(f"{_EXPECTED_SAMPLE_LINE}\n允许写入的文件：src/app.py\n", encoding="utf-8")
        d_proc = subprocess.run(
            [str(FAKE_SCRIPT), "--where", "local", "--worktree", "wt-1", "--prompt-file", str(sample_prompt), "--task", "impl-1", "--host", "synth-remote-host"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        self.assertEqual(d_proc.returncode, 0, d_proc.stderr)
        d_lines = d_proc.stdout.splitlines()
        self.assertEqual(len(d_lines), 4, d_lines)
        self.assertEqual(d_lines[0], "agy-dispatch --host：转发到 synth-remote-host 执行（用对方的 orca、agy 与额度）")
        self.assertTrue(d_lines[1].startswith("dispatch-record {") and d_lines[1].endswith("}"), d_lines[1])
        self.assertTrue(d_lines[2].startswith("clone=/"), d_lines[2])
        self.assertRegex(d_lines[3], r"^terminal=term_[0-9a-f-]+ branch=workro/impl-1$")

        w_proc = subprocess.run(
            [str(FAKE_SCRIPT), "wait", "--terminal", uuid_term, "--task", "impl-1", "--timeout", "60"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        self.assertEqual(w_proc.returncode, 0, w_proc.stderr)
        w_lines = w_proc.stdout.splitlines()
        self.assertEqual(len(w_lines), 4, w_lines)
        self.assertEqual(w_lines[0], "agy-dispatch --host：转发到 synth-remote-host 执行（用对方的 orca、agy 与额度）")
        self.assertEqual(w_lines[1], f"远端候选提交 {_SYNTH_COMMIT[:7]}（等待代理停下或收尾标记）")
        self.assertEqual(w_lines[2], f"ls-remote: {_SYNTH_COMMIT}\trefs/heads/workro/impl-1")
        self.assertEqual(w_lines[3], f"status=done terminal={uuid_term} branch=workro/impl-1 commit={_SYNTH_COMMIT[:7]}")

        # End-to-end dispatch + collect round-trip with real shapes (incl. WARN, reordered, multiline).
        for mode, extra_env in (
            ("ok", {"FAKE_WARN": "控制台登记失败，不影响退出码"}),
            ("ok_reordered", {}),
            ("ok_multiline", {}),
        ):
            with self.subTest(e2e_mode=mode):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node(item_ref="impl-1")
                env_patch = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": mode, **extra_env}
                with patch.dict(os.environ, env_patch, clear=False):
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual(code, 0, rows)
                self.assertRegex(rows[0]["dispatch_id"], r"^term_[0-9a-f-]+$")
                self.assertEqual(rows[0]["branch"], "workro/impl-1")
                self.assertNotIn(rows[0]["branch"], ("agy/impl-1", "cursor/impl-1"))
                execution = self._execution_from_dispatch_row(rows[0])
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_WAIT_RC": "0"}, clear=False):
                    cres = remote_dispatch.collect_remote(execution, ledger=Ledger(self.state), timeout_s=5.0)
                self.assertEqual((cres.outcome, cres.exit_code, cres.branch, cres.commit), ("pushed", 0, "workro/impl-1", _SYNTH_COMMIT))
                events = Ledger(self.state).read_events()
                submits = [ev for ev in events if ev["type"] == "submit"]
                receipts = [ev for ev in events if ev["type"] == "receipt"]
                self.assertEqual(len(submits), 1)
                self.assertEqual((submits[0]["sample_ref"], submits[0]["branch"]), (rows[0]["dispatch_id"], "workro/impl-1"))
                self.assertEqual(len(receipts), 1)
                self.assertEqual((receipts[0]["branch"], receipts[0]["commit"]), ("workro/impl-1", _SYNTH_COMMIT))

    def test_cli_dispatch_then_collect_completed_uses_config_timeout_and_unlocks_review(self) -> None:
        for label, cfg_timeout, expected_timeout_arg in (
            ("configured_7200", 7200, "7200"),
            ("omitted_default_5400", None, "5400"),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_remote_env(wait_timeout_s=cfg_timeout)
                lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
                lanes_doc["lanes"][0]["placement"] = "agy_cloud"
                lanes_doc["lanes"].append({
                    "id": "local_audit", "agent": "claude", "account_lane": "claude",
                    "placement": "local", "priority": 2, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                })
                (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                rcode, rrows, _ = self.route_node("impl-1")
                self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "agy_cloud"))

                env_patch = {
                    "FAKE_LOG": str(self.fake_log),
                    "FAKE_DISPATCH_MODE": "ok",
                    "FAKE_TERMINAL": "term_cloud_01",
                    "FAKE_BRANCH": "workro/impl-1",
                    "FAKE_WAIT_RC": "0",
                    "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
                }
                with patch.dict(os.environ, env_patch, clear=False):
                    dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((dcode, drows[0]["status"], drows[0]["branch"]), (0, "submitted", "workro/impl-1"))

                with patch.dict(os.environ, env_patch, clear=False):
                    ccode, crows, _ = self.invoke("collect", "impl-1")
                self.assertEqual(ccode, 0, crows)
                self.assertEqual(crows[0]["status"], "completed")
                self.assertTrue(crows[0]["collected"])
                self.assertEqual(crows[0]["branch"], "workro/impl-1")
                self.assertEqual(crows[0]["commit"], _SYNTH_COMMIT)
                self.assertEqual(crows[0]["exit_code"], 0)
                self.assertEqual(crows[0]["terminal"], "term_cloud_01")

                calls = _parse_fake_log(self.fake_log)
                self.assertEqual(len(calls), 2)
                self.assertEqual(
                    calls[1]["argv"],
                    ["wait", "--host", "synth-remote-host", "--terminal", "term_cloud_01", "--task", "impl-1", "--branch", "workro/impl-1", "--timeout", expected_timeout_arg],
                )

                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                _, st_rows, _ = self.invoke("status")
                self.assertEqual(st_rows[0]["nodes"]["impl-1"]["state"], "done")
                self.assertFalse(st_rows[0]["nodes"]["impl-1"]["unknown_submitted"])

                # Duplicate collect refuses without touching ledger or re-invoking fake script.
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, env_patch, clear=False):
                    ccode2, crows2, _ = self.invoke("collect", "impl-1")
                self.assertEqual((ccode2, crows2[0]["status"], crows2[0]["reason"]), (1, "failed", "already_collected"))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(_parse_fake_log(self.fake_log)), 2)

                # Collected remote writer receipt unlocks standalone review with writer-family exclusion.
                rev_ho = {
                    "item_ref": "rev-1", "repo": self.REPO, "acceptance": ["review passes"],
                    "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z",
                    "kind": "review", "base_sha": self.base_sha,
                    "writer_node": {"id": "impl-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "impl-1"},
                }
                self.handover_file.write_text(json.dumps(rev_ho), encoding="utf-8")
                self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
                self.assertEqual(self.invoke("plan", "rev-1")[0], 0)
                self.assertEqual(self.invoke("next")[1][0]["node"], "rev-1")
                rev_rc, rev_rows, _ = self.route_node("rev-1")
                self.assertEqual((rev_rc, rev_rows[0]["decision"]["family"]), (0, "anthropic"))

    def test_cli_collect_wait_exit_20_exit_1_timeout_and_retry(self) -> None:
        # 1. Wait exit 20 -> terminal needs_human; do not collect the same terminal again.
        self._prepare_remote_routed_node()
        base_env = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-20", "FAKE_BRANCH": "workro/impl-1"}
        with patch.dict(os.environ, base_env, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        with patch.dict(os.environ, {**base_env, "FAKE_WAIT_RC": "20"}, clear=False):
            ccode, crows, _ = self.invoke("collect", "impl-1")
        self.assertEqual(ccode, 1, crows)
        self.assertEqual(crows[0]["status"], "needs_human")
        self.assertFalse(crows[0]["collected"])
        self.assertEqual(crows[0]["branch"], "workro/impl-1")
        self.assertIsNone(crows[0]["commit"])
        self.assertEqual(crows[0]["exit_code"], 20)
        self.assertEqual(crows[0]["reason"], "needs_human")
        _, st_rows, _ = self.invoke("status")
        self.assertFalse(st_rows[0]["nodes"]["impl-1"]["unknown_submitted"])
        self.assertFalse(crows[0]["retryable"])
        self.assertEqual(self.invoke("collect", "impl-1")[1][0]["reason"], "already_collected")
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 2)

        # 2. Wait exit 1 is a failure report, not proof the terminal stopped.
        self.tearDown()
        self.setUp()
        self._prepare_remote_routed_node()
        env_a1 = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-a1", "FAKE_BRANCH": "workro/impl-1"}
        with patch.dict(os.environ, env_a1, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        with patch.dict(os.environ, {**env_a1, "FAKE_WAIT_RC": "1"}, clear=False):
            fc, frows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((fc, frows[0]["status"], frows[0]["branch"], frows[0]["commit"], frows[0]["exit_code"]), (1, "failed", "workro/impl-1", None, 1))
        nc, nrows, _ = self.invoke("next")
        self.assertEqual((nc, nrows[0]["claimable"]), (0, False))

        # 3. Wait timeout (from operator config wait_timeout_s) -> needs_human, exit non-zero.
        self.tearDown()
        self.setUp()
        self._configure_remote_env(wait_timeout_s=0.2)
        self._prepare_remote_routed_node()
        env_to = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-to", "FAKE_BRANCH": "workro/impl-1"}
        with patch.dict(os.environ, env_to, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        with patch.dict(os.environ, {**env_to, "FAKE_WAIT_RC": "0", "FAKE_SLEEP": "5"}, clear=False):
            tc, trows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((tc, trows[0]["status"], trows[0]["branch"], trows[0]["commit"], trows[0]["reason"]), (1, "needs_human", "workro/impl-1", None, "collect_timeout"))

    def test_cli_collect_refuses_local_nodes_and_unsubmitted_nodes(self) -> None:
        # Unknown node refuses cleanly.
        before_bytes = self.ledger_bytes()
        uc, urows, _ = self.invoke("collect", "no-such-node")
        self.assertEqual((uc, urows[0]["status"], urows[0]["branch"], urows[0]["commit"], urows[0]["reason"]), (1, "failed", None, None, "unknown_node"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # Remotely routed but not yet dispatched refuses cleanly.
        self._prepare_remote_routed_node(item_ref="impl-pending")
        before_bytes = self.ledger_bytes()
        pc, prows, _ = self.invoke("collect", "impl-pending")
        self.assertEqual((pc, prows[0]["status"], prows[0]["reason"]), (1, "failed", "not_submitted"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # Local node (routed and dispatched) refuses cleanly without invoking remote script.
        self.tearDown()
        self.setUp()
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes_doc["lanes"]:
            lane["priority"] = 0 if lane["placement"] == "local" else 5
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        self.intake_plan_claim(item_ref="impl-local", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-local")[0], 0)
        before_bytes = self.ledger_bytes()
        lc1, lrows1, _ = self.invoke("collect", "impl-local")
        self.assertEqual((lc1, lrows1[0]["status"], lrows1[0]["reason"]), (1, "failed", "local_placement"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        runner, _ = self.make_runner()
        self.assertEqual(self.invoke("dispatch", "impl-local", "--spec-file", str(self.spec_file), runner=runner)[0], 0)
        before_bytes = self.ledger_bytes()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            lc2, lrows2, _ = self.invoke("collect", "impl-local")
        self.assertEqual((lc2, lrows2[0]["status"], lrows2[0]["branch"], lrows2[0]["commit"], lrows2[0]["reason"]), (1, "failed", None, None, "local_placement"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(_parse_fake_log(self.fake_log), [])

        # Direct-seeded local submit (custom local lane without route/lane) also refuses as local_placement.
        Ledger(self.state).append({
            "type": "submit", "node": "impl-seeded-local", "graph": "impl-seeded-local",
            "attempt": 1, "fence": 1, "placement": "custom_local_lane", "status": "submitted",
            "state": "submitted", "sample_ref": "ctx_local_99", "branch": "workro/impl-seeded-local",
        })
        before_bytes = self.ledger_bytes()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            lc3, lrows3, _ = self.invoke("collect", "impl-seeded-local")
        self.assertEqual((lc3, lrows3[0]["status"], lrows3[0]["reason"]), (1, "failed", "local_placement"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(_parse_fake_log(self.fake_log), [])

    def test_cli_collect_ls_remote_commit_fallback(self) -> None:
        bare = self.root / "cli_bare.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        scratch = self.root / "cli_push_src"
        subprocess.run(["git", "clone", str(self.repo_dir), str(scratch)], check=True, capture_output=True)
        git_env = dict(os.environ, GIT_AUTHOR_NAME="workro-test", GIT_AUTHOR_EMAIL="workro-test.invalid", GIT_COMMITTER_NAME="workro-test", GIT_COMMITTER_EMAIL="workro-test.invalid")
        (scratch / "src" / "app.py").write_text("print('cli-lsr')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(scratch), "add", "src/app.py"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(scratch), "commit", "-m", "cli remote change"], check=True, env=git_env, capture_output=True)
        pushed_sha = subprocess.check_output(["git", "-C", str(scratch), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(scratch), "push", str(bare), "HEAD:refs/heads/workro/impl-1"], check=True, capture_output=True)

        self._configure_remote_env(push_url=bare.as_uri())
        self._prepare_remote_routed_node()
        env_d = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-cli-lsr", "FAKE_BRANCH": "workro/impl-1"}
        with patch.dict(os.environ, env_d, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        with patch.dict(os.environ, {**env_d, "FAKE_WAIT_RC": "0", "FAKE_WAIT_STDOUT": f"status=done commit={pushed_sha[:7]}"}, clear=False):
            ccode, crows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((ccode, crows[0]["status"], crows[0]["branch"], crows[0]["commit"]), (0, "completed", "workro/impl-1", pushed_sha))

    def test_collect_remote_receipt_usage_unavailable_and_present(self) -> None:
        # 1. Real agy-dispatch.sh wait output (no tokens) -> usage.source="unavailable" with duration_s.
        self._prepare_remote_routed_node(item_ref="impl-u-unavail")
        ledger = Ledger(self.state)
        rec_u = exec_local.DispatchRecord(
            node_id="impl-u-unavail", task_id="impl-u-unavail", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="openai", fence=1, branch="workro/impl-u-unavail",
        )
        env_base = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-u1", "FAKE_BRANCH": "workro/impl-u-unavail"}
        with patch.dict(os.environ, env_base, clear=False):
            ex_u = remote_dispatch.execute_remote(rec_u, placement="vm_pro", ledger=ledger, now=1700000000.0)
        self.assertEqual(ex_u.status, "submitted")
        with patch.dict(os.environ, {**env_base, "FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": _SYNTH_COMMIT}, clear=False):
            cres_u = remote_dispatch.collect_remote(ex_u, ledger=ledger, timeout_s=5.0, now=1700000120.5)
        self.assertEqual(cres_u.outcome, "pushed")
        rcpt_u = next(e for e in ledger.read_events() if e["type"] == "receipt" and e["node"] == "impl-u-unavail")
        self.assertEqual(rcpt_u["usage"], {"duration_s": 120.5, "source": "unavailable"})

        # 2. Script output emitting JSON usage line -> recorded with tokens/cost/duration_s and source="remote_script".
        self.tearDown()
        self.setUp()
        self._prepare_remote_routed_node(item_ref="impl-u-json")
        ledger2 = Ledger(self.state)
        rec_j = exec_local.DispatchRecord(
            node_id="impl-u-json", task_id="impl-u-json", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="openai", fence=1, branch="workro/impl-u-json",
        )
        env_j = {"FAKE_LOG": str(self.fake_log), "FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": "term-u2", "FAKE_BRANCH": "workro/impl-u-json"}
        with patch.dict(os.environ, env_j, clear=False):
            ex_j = remote_dispatch.execute_remote(rec_j, placement="vm_pro", ledger=ledger2, now=1700001000.0)
        wait_stdout = (
            f"ls-remote: {_SYNTH_COMMIT}\trefs/heads/workro/impl-u-json\n"
            'usage={"input_tokens":4000,"output_tokens":900,"cost_usd":0.05}\n'
            f"status=done terminal=term-u2 branch=workro/impl-u-json commit={_SYNTH_COMMIT[:7]}\n"
        )
        with patch.dict(os.environ, {**env_j, "FAKE_WAIT_RC": "0", "FAKE_WAIT_STDOUT": wait_stdout}, clear=False):
            cres_j = remote_dispatch.collect_remote(ex_j, ledger=ledger2, timeout_s=5.0, now=1700001090.0)
        self.assertEqual(cres_j.outcome, "pushed")
        rcpt_j = next(e for e in ledger2.read_events() if e["type"] == "receipt" and e["node"] == "impl-u-json")
        self.assertEqual(rcpt_j["usage"], {"input_tokens": 4000, "output_tokens": 900, "cost_usd": 0.05, "duration_s": 90.0, "source": "remote_script"})

        # 3. Parser handles kv tokens on status line and rejects decoy / conflicting values.
        self.assertEqual(
            remote_dispatch._parse_wait_usage("status=done terminal=t1 input_tokens=100 output_tokens=50 cost_usd=0.001\n"),
            {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.001},
        )
        self.assertIsNone(remote_dispatch._parse_wait_usage('dispatch-record {"usage":{"input_tokens":999}}\n'))
        self.assertIsNone(remote_dispatch._parse_wait_usage("usage input_tokens=10\nusage input_tokens=20\n"))
        self.assertIsNone(
            remote_dispatch._parse_wait_usage(
                "ask-begin file=CLOUD_ASK.md lines=2 truncated=0\n"
                "ask| status=done input_tokens=100 output_tokens=50 cost_usd=0.001\n"
                'usage={"input_tokens":200}\n'
                "ask-end\n"
            )
        )

    def _write_stub_dispatch(self, name: str, body: str) -> Path:
        root_real = Path(os.path.realpath(str(self.root)))
        script = root_real / name
        script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        script.chmod(0o700)
        return script

    def test_dispatch_nonzero_maps_all_known_exit_codes_and_unknown_fallback(self) -> None:
        cases = (
            (2, "remote_dispatch_env", "missing jq dependency"),
            (3, "remote_dispatch_quota_low", "quota 4.2% below 10.0%"),
            (5, "remote_dispatch_orca_terminal", "orca terminal create failed"),
            (6, "remote_dispatch_orca_terminal", "orca terminal create returned non-json"),
            (7, "remote_dispatch_orca_terminal", "orca terminal handle missing"),
            (8, "remote_dispatch_orca_terminal", "selector_ambiguous for worktree"),
            (9, "remote_dispatch_model_check", "model gemini-3-pro-preview unavailable"),
            (10, "remote_dispatch_untrusted_workspace", "workspace not in trustedWorkspaces"),
            (12, "remote_dispatch_ssh_lost", "ssh connection lost"),
            (64, "remote_dispatch_usage", "invalid --where argument"),
            (65, "remote_dispatch_secret_shape", "prompt matched secret shape"),
            (66, "remote_dispatch_egress_gate", "出机门：策略文件 <未给> 读不到或不是 JSON 对象"),
            (69, "remote_dispatch_remote_version", "remote script missing nokey feature"),
            (42, "remote_dispatch_nonzero_after_submit", "unexpected failure"),
            (255, "remote_dispatch_ssh_lost", "ssh exited 255"),
            (66, "remote_dispatch_egress_gate", ""),
        )
        for rc, expected_prefix, err_line in cases:
            with self.subTest(rc=rc, has_stderr=bool(err_line)):
                self.tearDown()
                self.setUp()
                body = (f'printf "%s\\n" "$TEST_ERR_LINE" >&2\n' if err_line else "") + f"exit {rc}\n"
                stub = self._write_stub_dispatch(f"dispatch_rc_{rc}.sh", body)
                self._configure_remote_env(script=str(stub))
                self._prepare_remote_routed_node()
                env_patch = {"TEST_ERR_LINE": err_line} if err_line else {}
                with patch.dict(os.environ, env_patch, clear=False):
                    code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                expected_reason = f"{expected_prefix}: {err_line}" if err_line else expected_prefix
                if rc in remote_dispatch._PROVEN_PRE_LAUNCH_EXIT_CODES:
                    expected_reason = f"{expected_reason}:ls_remote_failed"
                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["dispatched"])
                self.assertEqual(rows[0]["status"], "unknown_submitted")
                self.assertEqual(rows[0]["exit_code"], rc)
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(rows[0]["terminal_reason"], "submission_unknown")

                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                unks = [ev for ev in events if ev["type"] == "unknown_submitted"]
                self.assertEqual(len(unks), 1)
                self.assertEqual((unks[0]["exit_code"], unks[0]["reason"]), (rc, expected_reason))

                before = self.ledger_bytes()
                code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((code2, rows2[0]["reason"]), (1, "unknown_submitted"))
                self.assertEqual(self.ledger_bytes(), before)

    def test_dispatch_nonzero_scrubs_paths_tokens_emails_hostnames_and_caps_stderr_tail(self) -> None:
        # Build synthetic sensitive-shaped samples through tests.synthetic_shapes.
        home_policy = macos_home_path("alice", ".config", "workro", "repo-policy.json")
        linux_path = linux_home_path("op", "workro", "policy.json")
        tilde_path = tilde_home_path(".config", "workro", "repo-policy.json")
        rel_path = "scripts/lib/egress-gate.sh"
        win_path = windows_home_path("bob", "policy.json")
        tok_sk = "sk" + "-synthsecret1234567890"
        tok_gh = "gh" + "p_synth1234567890abcdef"
        tok_pat = "github_" + "pat_11ABCDEF1234567890"
        tok_akia = "AK" + "IAIOSFODNN7EXAMPLE"
        tok_bearer = "Bearer " + "Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4"
        tok_entropy = "Ab3Cd6Ef9Gh2Ij5K" + "l8Mn1Op4Qr7St0Uv3Wx6"
        tok_hex = "0123456789abcdef" + "fedcba9876543210"
        priv_kv = "PRI" + "VATE_KEY=supersecretval"
        email_addr = mail_address("alice", "example.com")
        ssh_scp = scp_remote("git", "github.com", "org/repo.git")
        host_ts = tailnet_host("box", "tail123")
        host_local = private_host("macbook", "local")
        host_internal = private_host("srv01", "internal")
        host_lan = private_host("nas01", "lan")
        host_pub = "api.example.com:8443"
        host_ip4_bare = private_ipv4(10, 20, 30, 40)
        host_ip4 = private_ipv4(10, 20, 30, 40, port=22)
        host_ip6 = "2001:db8::1"
        url_val = "https://api.example.com/v1/dispatch?key=secretval"

        # 1. Real case: exit 66 egress gate missing policy file preserves message and scrubs path.
        real_egress_err = (
            f"出机门：策略文件 {home_policy} 读不到或不是 JSON 对象，失败即关闭（查：jq . {home_policy}）"
        )
        stub66 = self._write_stub_dispatch("dispatch_egress66.sh", 'printf "%s\\n" "$TEST_STDERR" >&2\nexit 66\n')
        self._configure_remote_env(script=str(stub66))
        self._prepare_remote_routed_node()
        with patch.dict(os.environ, {"TEST_STDERR": real_egress_err}, clear=False):
            code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code, rows[0]["exit_code"]), (1, 66))
        reason = rows[0]["reason"]
        self.assertTrue(reason.startswith("remote_dispatch_egress_gate: "), reason)
        self.assertIn("策略文件", reason)
        self.assertIn("读不到或不是 JSON 对象", reason)
        self.assertNotIn(home_policy, reason)
        self.assertNotIn("alice", reason)
        raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(home_policy, raw_ledger)
        self.assertNotIn("alice", raw_ledger)
        for ev in Ledger(self.state).read_events():
            self.assertEqual(validate_event(ev), ev)

        # 2. Direct scrubber + runner path: every sensitive shape is scrubbed and never leaks.
        noisy_lines = (
            f"paths {home_policy} {linux_path} {tilde_path} ./cfg/policy.json {rel_path} {win_path}",
            f"tokens {tok_sk} {tok_gh} {tok_pat} {tok_akia} Authorization: {tok_bearer} token=val99 {priv_kv} {tok_entropy} {tok_hex}",
            f"contacts {email_addr} {ssh_scp} {url_val}",
            f"hosts {host_ts} {host_local} {host_internal} {host_lan} {host_pub} {host_ip4} {host_ip6} synth-remote-host connect to host bare-box port 22",
            "\x1b[31m\x00missing policy file\x1b[0m",
        )
        forbidden = (
            home_policy, linux_path, tilde_path, "./cfg/policy.json", rel_path, win_path,
            tok_sk, tok_gh, tok_pat, tok_akia, "Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4", "val99", "supersecretval",
            tok_entropy, tok_hex, email_addr, "alice", ssh_scp, host_ts, host_local, host_internal,
            host_lan, "api.example.com", host_ip4_bare, host_ip6, "synth-remote-host", "bare-box",
            "secretval", "\x1b", "\x00",
        )
        for line in noisy_lines:
            scrubbed = remote_dispatch._scrub_stderr_tail(line, redact_literals=("synth-remote-host", "synth-wt/slot-1"))
            for bad in forbidden:
                self.assertNotIn(bad, scrubbed, msg=f"leaked {bad!r} in {scrubbed!r}")
        self.assertEqual(remote_dispatch._scrub_stderr_tail("\x1b[31m\x00missing policy file\x1b[0m"), "missing policy file")

        # 3. Huge (> 8KB) stderr with a secret crossing the 4096-byte rolling boundary stays bounded and clean.
        self.tearDown()
        self.setUp()
        boundary_secret = tok_sk + "EXTRA"
        huge_stderr = ("x" * 4088) + boundary_secret + "\n" + ("y" * 200) + "\nmissing policy file at " + home_policy + "\n"
        ledger = Ledger(self.state)
        rec = exec_local.DispatchRecord(
            node_id="impl-huge", task_id="impl-huge", attempt_id=1, lane="codex-vm",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="openai", fence=1, branch="workro/impl-huge",
        )
        res_huge = remote_dispatch.execute_remote(
            rec,
            placement="vm_pro",
            ledger=ledger,
            runner=lambda argv, **kw: self._preflight_ok_result() if argv and argv[0] == "ssh" else exec_local.CommandResult(66, "", huge_stderr),
        )
        self.assertEqual((res_huge.status, res_huge.exit_code), ("unknown_submitted", 66))
        self.assertTrue(res_huge.reason.startswith("remote_dispatch_egress_gate: "), res_huge.reason)
        self.assertIn("missing policy file", res_huge.reason)
        self.assertLessEqual(len(res_huge.reason), len("remote_dispatch_egress_gate: ") + remote_dispatch._STDERR_TAIL_LIMIT)
        for bad in (home_policy, tok_sk, boundary_secret, "alice"):
            self.assertNotIn(bad, res_huge.reason)
        for ev in ledger.read_events():
            self.assertEqual(validate_event(ev), ev)

        # 4. Real subprocess huge single-line stderr (no newlines, > 5KB) trims safely without leaking.
        self.tearDown()
        self.setUp()
        stub_big = self._write_stub_dispatch(
            "dispatch_big.sh",
            f'"{sys.executable}" -I -B -c \'import sys; sys.stderr.write("A"*4090 + "{tok_sk}" + " missing policy file " + "{home_policy}")\'\nexit 66\n',
        )
        self._configure_remote_env(script=str(stub_big))
        self._prepare_remote_routed_node()
        code_b, rows_b, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code_b, rows_b[0]["exit_code"]), (1, 66))
        self.assertTrue(rows_b[0]["reason"].startswith("remote_dispatch_egress_gate: "), rows_b[0]["reason"])
        self.assertIn("missing policy file", rows_b[0]["reason"])
        self.assertNotIn(tok_sk, rows_b[0]["reason"])
        self.assertNotIn(home_policy, rows_b[0]["reason"])
        for ev in Ledger(self.state).read_events():
            self.assertEqual(validate_event(ev), ev)

    def test_driver_workro_run_surfaces_dispatch_exit_reason_and_scrubbed_stderr(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        driver = repo_root / "bin" / "workro-run"
        root_real = Path(os.path.realpath(str(self.root)))
        fake_home = root_real / "home"
        fake_home.mkdir(exist_ok=True)
        stub_bin = root_real / "stub_bin"
        stub_bin.mkdir(exist_ok=True)
        state_dir = root_real / "driver_state"
        task_file = root_real / "task.md"
        task_file.write_text("Fix egress gate error reporting.\n", encoding="utf-8")

        home_policy = macos_home_path("alice", ".config", "workro", "repo-policy.json")
        tok_sk = "sk" + "-driverleak1234567890"
        email_addr = mail_address("driver", "example.com")
        host_ts = tailnet_host("driver-box", "tail9")
        stub_dispatch = self._write_stub_dispatch(
            "driver_egress_fail.sh",
            'printf "%s\\n" "$DRIVER_TEST_ERR" >&2\nexit 66\n',
        )
        self._configure_remote_env(script=str(stub_dispatch), include_local_lane=False)
        (self.config_dir / "routing.json").write_text(
            json.dumps({
                "ratings": [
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
                ],
                "groups": {"openai": ["openai"]},
                "group_members": {"openai": ["acct-a1"]},
            }),
            encoding="utf-8",
        )

        # Fake orca supporting only preflight (worker-start --help and repo list).
        flags_text = " ".join(sorted(orca_probe.REQUIRED_WORKER_START_FLAGS))
        agents_text = " ".join(sorted(orca_probe.VALID_ORCA_AGENTS))
        repo_real = os.path.realpath(str(self.repo_dir))
        repo_list_json = json.dumps({
            "id": "req_1",
            "ok": True,
            "result": {"repos": [{"id": self.REPO_PROJECT_ID, "path": repo_real}], "repoIconIds": {}},
        })
        fake_orca = stub_bin / "orca"
        fake_orca.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "repo" ] && [ "$2" = "list" ]; then\n'
            f"  printf '%s\\n' '{repo_list_json}'\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s %s\\n" "{flags_text}" "{agents_text}"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o700)

        cap_script = root_real / "fake_cap.sh"
        cap_script.write_text(
            "#!/bin/sh\n"
            'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
            "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
            "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
            "printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'\n",
            encoding="utf-8",
        )
        cap_script.chmod(0o700)

        err_msg = (
            f"出机门：策略文件 {home_policy} 读不到或不是 JSON 对象 "
            f"(host={host_ts} user={email_addr} {tok_sk})"
        )
        env = {
            "PATH": f"{stub_bin}{os.pathsep}{repo_root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(fake_home),
            "TMPDIR": str(root_real),
            "WORKRO_CONFIG_DIR": os.path.realpath(str(self.config_dir)),
            "WORKRO_CAPACITY_SCRIPT": str(cap_script),
            "PYTHONPATH": str(repo_root / "src"),
            "DRIVER_TEST_ERR": err_msg,
        }
        proc = subprocess.run(
            [
                sys.executable, "-B", str(driver),
                "--task-file", str(task_file),
                "--repo", self.REPO,
                "--allowed-file", "src/app.py",
                "--verify", "true",
                "--data-level", "normal",
                "--title", "test: egress gate error",
                "--run-id", "eg66",
                "--state-dir", str(state_dir),
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("remote_dispatch_egress_gate", proc.stderr)
        self.assertIn("策略文件", proc.stderr)
        self.assertIn("读不到或不是 JSON 对象", proc.stderr)
        for secret in (home_policy, "alice", tok_sk, email_addr, host_ts):
            self.assertNotIn(secret, proc.stderr)
            self.assertNotIn(secret, proc.stdout)

        events = Ledger(str(state_dir)).read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        unks = [ev for ev in events if ev["type"] == "unknown_submitted"]
        self.assertEqual(len(unks), 1)
        self.assertEqual(unks[0]["exit_code"], 66)
        self.assertTrue(unks[0]["reason"].startswith("remote_dispatch_egress_gate: "), unks[0]["reason"])
        self.assertIn("策略文件", unks[0]["reason"])
        raw_ledger = (state_dir / "ledger.jsonl").read_text(encoding="utf-8")
        for secret in (home_policy, "alice", tok_sk, email_addr, host_ts):
            self.assertNotIn(secret, raw_ledger)

    def _add_cloud_lane_and_overrides(
        self,
        by_lane: Any,
        *,
        cloud_priority: int = 0,
        vm_priority: int = 1,
        keep_default_host: bool = True,
        keep_default_worktree: bool = True,
    ) -> None:
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes_doc["lanes"]:
            if lane["id"] == "codex-vm":
                lane["priority"] = vm_priority
        if not any(lane["id"] == "agy-cloud" for lane in lanes_doc["lanes"]):
            lanes_doc["lanes"].append({
                "id": "agy-cloud", "agent": "codex", "account_lane": "codex",
                "placement": "agy_cloud", "priority": cloud_priority, "key": "direct", "status": "live",
                "entry": "scripts/cloud/agy-dispatch.sh",
                "submit_point": "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe", "source": "plan §7",
            })
        else:
            for lane in lanes_doc["lanes"]:
                if lane["id"] == "agy-cloud":
                    lane["priority"] = cloud_priority
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        if not keep_default_host:
            le.pop("remote_host", None)
            if isinstance(le.get("remote_dispatch"), dict):
                le["remote_dispatch"].pop("host", None)
        if not keep_default_worktree and isinstance(le.get("remote_dispatch"), dict):
            le["remote_dispatch"].pop("worktree", None)
        if by_lane is not None:
            le["remote_dispatch_by_lane"] = by_lane
        else:
            le.pop("remote_dispatch_by_lane", None)
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

    def test_lane_override_without_host_omits_host_for_dispatch_and_wait_while_other_lane_unchanged(self) -> None:
        # 1. Lane with no-host override omits --host for both dispatch and wait, merges defaults, and records remote_host_none.
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "wait_timeout_s": 1800}},
            cloud_priority=0,
            vm_priority=1,
        )
        self.intake_plan_claim(item_ref="impl-cloud", owned_files=["src/app.py"])
        rcode, rrows, _ = self.route_node("impl-cloud")
        self.assertEqual((rcode, rrows[0]["decision"]["lane_id"], rrows[0]["decision"]["placement"]), (0, "agy-cloud", "agy_cloud"))

        env_cloud = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-cloud-nohost-1",
            "FAKE_BRANCH": "workro/impl-cloud",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_cloud, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-cloud", "--spec-file", str(self.spec_file))
        self.assertEqual((dcode, drows[0]["status"], drows[0]["branch"]), (0, "submitted", "workro/impl-cloud"))

        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        d_argv = calls[0]["argv"]
        self.assertNotIn("--host", d_argv)
        prompt_path = Path(os.path.realpath(d_argv[d_argv.index("--prompt-file") + 1]))
        self.assertEqual(
            d_argv,
            [
                "--where", "cloud",
                "--worktree", self.default_worktree,
                "--repo", self.REPO,
                "--task", "impl-cloud",
                "--prompt-file", d_argv[d_argv.index("--prompt-file") + 1],
                "--model", "gpt-5.4",
                "--base", self.base_sha,
                "--purpose", "implement:impl-cloud",
            ],
        )
        self.assertIn("时间预算：1800s", prompt_path.read_text(encoding="utf-8").splitlines())

        events = Ledger(self.state).read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        sub_cloud = next(e for e in events if e["type"] == "submit" and e["node"] == "impl-cloud")
        self.assertEqual(sub_cloud["reason"], remote_dispatch.HOST_BINDING_NONE)
        self.assertEqual(sub_cloud["lane"], "agy-cloud")

        with patch.dict(os.environ, env_cloud, clear=False):
            ccode, crows, _ = self.invoke("collect", "impl-cloud")
        self.assertEqual((ccode, crows[0]["status"], crows[0]["commit"]), (0, "completed", _SYNTH_COMMIT))
        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--host", calls[1]["argv"])
        self.assertEqual(
            calls[1]["argv"],
            ["wait", "--terminal", "term-cloud-nohost-1", "--task", "impl-cloud", "--branch", "workro/impl-cloud", "--timeout", "1800"],
        )

        # 2. Lane WITHOUT override (codex-vm) stays completely unchanged (keeps default host, where, and wait_timeout_s).
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "wait_timeout_s": 1800}},
            cloud_priority=5,
            vm_priority=0,
        )
        self._prepare_remote_routed_node(item_ref="impl-vm")
        env_vm = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-vm-1",
            "FAKE_BRANCH": "workro/impl-vm",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_vm, clear=False):
            dcode_v, drows_v, _ = self.invoke("dispatch", "impl-vm", "--spec-file", str(self.spec_file))
            ccode_v, crows_v, _ = self.invoke("collect", "impl-vm")
        self.assertEqual((dcode_v, drows_v[0]["status"]), (0, "submitted"))
        self.assertEqual((ccode_v, crows_v[0]["status"], crows_v[0]["commit"]), (0, "completed", _SYNTH_COMMIT))
        v_calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(v_calls), 2)
        self.assertEqual(v_calls[0]["argv"][:6], ["--host", "synth-remote-host", "--where", "local", "--worktree", self.default_worktree])
        self.assertEqual(
            v_calls[1]["argv"],
            ["wait", "--host", "synth-remote-host", "--terminal", "term-vm-1", "--task", "impl-vm", "--branch", "workro/impl-vm", "--timeout", "5400"],
        )
        sub_vm = next(e for e in Ledger(self.state).read_events() if e["type"] == "submit" and e["node"] == "impl-vm")
        self.assertEqual(sub_vm["reason"], remote_dispatch._host_binding("synth-remote-host"))

        # 3. No default host at all: override lane works without host, while non-override lane still requires host.
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "worktree": "cloud-wt/slot-2", "base": "release/v2"}},
            keep_default_host=False,
            keep_default_worktree=False,
        )
        cfg_cloud, err_cloud = remote_dispatch.load_remote_config(config_dir=self.config_dir, check_exec=True, lane="agy-cloud")
        self.assertIsNone(err_cloud)
        self.assertEqual(
            cfg_cloud,
            {
                "script": str(FAKE_SCRIPT),
                "host": None,
                "worktree": "cloud-wt/slot-2",
                "where": "cloud",
                "base": "release/v2",
                "wait_timeout_s": 5400.0,
            },
        )
        cfg_vm, err_vm = remote_dispatch.load_remote_config(config_dir=self.config_dir, check_exec=True, lane="codex-vm")
        self.assertEqual((cfg_vm, err_vm), (None, "missing_remote_host"))

        # 4. Lane override WITH explicit host uses that host and binds to it, plus no-host attempt > 1 & nonzero exit work cleanly.
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": "alt-remote-host"}},
            cloud_priority=0,
            vm_priority=1,
        )
        self.intake_plan_claim(item_ref="impl-alt", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-alt")[0], 0)
        env_alt = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-alt-1",
            "FAKE_BRANCH": "workro/impl-alt",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_alt, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-alt", "--spec-file", str(self.spec_file))[0], 0)
            self.assertEqual(self.invoke("collect", "impl-alt")[0], 0)
        alt_calls = _parse_fake_log(self.fake_log)
        self.assertEqual(alt_calls[0]["argv"][:4], ["--host", "alt-remote-host", "--where", "cloud"])
        self.assertEqual(alt_calls[1]["argv"][:3], ["wait", "--host", "alt-remote-host"])

        # No-host nonzero dispatch exit does not crash on redact_literals and records unknown_submitted cleanly.
        self.tearDown()
        self.setUp()
        stub_fail = self._write_stub_dispatch("cloud_fail.sh", 'printf "cloud egress failed\\n" >&2\nexit 66\n')
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(stub_fail), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
        )
        self.intake_plan_claim(item_ref="impl-fail", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-fail")[0], 0)
        fcode, frows, _ = self.invoke("dispatch", "impl-fail", "--spec-file", str(self.spec_file))
        self.assertEqual((fcode, frows[0]["status"], frows[0]["exit_code"]), (1, "unknown_submitted", 66))
        self.assertEqual(frows[0]["reason"], "remote_dispatch_egress_gate: cloud egress failed:ls_remote_failed")
        self.assertEqual(frows[0]["terminal_reason"], "submission_unknown")

    def test_agy_cloud_pins_mutable_base_to_recorded_sha_when_main_advances(self) -> None:
        # Real-world incident regression: local-exec configures base="main" on agy-cloud,
        # while origin/main advances after the engine recorded base_sha. Dispatch must pass
        # the immutable recorded base_sha (not "main") so the cloud writer branches from the
        # recorded baseline and accept_remote_writer evaluates only the writer's own changes.
        git_home = self.root / "git-home-drift"
        git_home.mkdir()
        git_env = {
            **os.environ,
            "HOME": str(git_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
        }

        def run_git(cwd: Path, *args: str) -> str:
            p = subprocess.run(["git", "-C", str(cwd), *args], env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, f"git {args} failed: {p.stderr}")
            return p.stdout.strip()

        bare = self.root / "origin-drift.git"
        bare.mkdir()
        run_git(bare, "init", "--bare", "-q")
        run_git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        run_git(self.repo_dir, "push", "-q", str(bare), "HEAD:refs/heads/main")
        recorded_base = self.base_sha

        # Advance origin/main with two unrelated PR commits (#48, #17) touching out-of-scope files.
        upstream = self.root / "upstream-advance"
        subprocess.run(["git", "clone", "-q", str(bare), str(upstream)], env=git_env, check=True)
        (upstream / "pr48_unrelated.py").write_text("pr48 = 1\n", encoding="utf-8")
        run_git(upstream, "add", "pr48_unrelated.py")
        run_git(upstream, "commit", "-q", "-m", "merge #48")
        (upstream / "pr17_unrelated.py").write_text("pr17 = 1\n", encoding="utf-8")
        run_git(upstream, "add", "pr17_unrelated.py")
        run_git(upstream, "commit", "-q", "-m", "merge #17")
        moved_main_sha = run_git(upstream, "rev-parse", "HEAD")
        run_git(upstream, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertNotEqual(moved_main_sha, recorded_base)

        # Configure push URL to bare remote and agy-cloud lane with mutable base="main".
        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["repo_push_urls"][self.REPO] = f"file://{bare}"
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "base": "main", "wait_timeout_s": 1800}},
            cloud_priority=0,
            vm_priority=1,
        )

        self.intake_plan_claim(item_ref="impl-drift", owned_files=["src/app.py"])
        rcode, rrows, _ = self.route_node("impl-drift")
        self.assertEqual((rcode, rrows[0]["decision"]["lane_id"], rrows[0]["decision"]["placement"]), (0, "agy-cloud", "agy_cloud"))

        env_cloud = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-drift-1",
            "FAKE_BRANCH": "workro/impl-drift",
        }
        with patch.dict(os.environ, env_cloud, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-drift", "--spec-file", str(self.spec_file))
        self.assertEqual((dcode, drows[0]["status"], drows[0]["branch"]), (0, "submitted", "workro/impl-drift"))

        calls = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls), 1)
        d_argv = calls[0]["argv"]
        dispatched_base = d_argv[d_argv.index("--base") + 1]
        self.assertEqual(dispatched_base, recorded_base)
        self.assertNotEqual(dispatched_base, "main")

        # Cloud writer clones origin and branches from the dispatched --base (immutable SHA),
        # modifies only allowed file src/app.py, and pushes workro/impl-drift.
        writer_clone = self.root / "cloud-writer-clone"
        subprocess.run(["git", "clone", "-q", str(bare), str(writer_clone)], env=git_env, check=True)
        run_git(writer_clone, "checkout", "-q", "-b", "workro/impl-drift", dispatched_base)
        (writer_clone / "src" / "app.py").write_text("print('in-scope fix')\n", encoding="utf-8")
        run_git(writer_clone, "add", "src/app.py")
        run_git(writer_clone, "commit", "-q", "-m", "in-scope cloud fix")
        tip_sha = run_git(writer_clone, "rev-parse", "HEAD")
        run_git(writer_clone, "push", "-q", "origin", "HEAD:refs/heads/workro/impl-drift")

        ledger = Ledger(self.state)
        res = exec_local.accept_remote_writer(
            state_dir=self.state,
            config_dir=str(self.config_dir),
            repo_key=self.REPO,
            branch="workro/impl-drift",
            expected_base=recorded_base,
            tip_sha=tip_sha,
            allowed_files=["src/app.py"],
            verify_commands=[[sys.executable, "-c", "print('ok')"]],
            timeout_s=30.0,
            ledger=ledger,
            node="impl-drift",
        )
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual((res.decision["changed_files"], res.decision["out_of_scope_files"]), (1, 0))

        # Negative control: if a writer had instead branched from moved origin/main (old --base main bug),
        # the same single-file edit would pull in #48/#17 and fail with out_of_scope_file.
        run_git(writer_clone, "checkout", "-q", "-b", "workro/impl-drift-bad", moved_main_sha)
        (writer_clone / "src" / "app.py").write_text("print('drifted fix')\n", encoding="utf-8")
        run_git(writer_clone, "add", "src/app.py")
        run_git(writer_clone, "commit", "-q", "-m", "drifted cloud fix")
        drifted_tip = run_git(writer_clone, "rev-parse", "HEAD")
        run_git(writer_clone, "push", "-q", "origin", "HEAD:refs/heads/workro/impl-drift-bad")

        bad_ledger = Ledger(str(self.root / "state-drift-neg"))
        bad_ledger.append({
            "type": "submit", "node": "impl-drift-bad", "node_type": "implement",
            "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted",
            "sha": recorded_base, "branch": "workro/impl-drift-bad",
            "repo": self.REPO, "placement": "agy_cloud", "timestamp": 1.0,
        })
        bad_res = exec_local.accept_remote_writer(
            state_dir=str(self.root / "state-drift-neg"),
            config_dir=str(self.config_dir),
            repo_key=self.REPO,
            branch="workro/impl-drift-bad",
            expected_base=recorded_base,
            tip_sha=drifted_tip,
            allowed_files=["src/app.py"],
            verify_commands=[[sys.executable, "-c", "print('ok')"]],
            timeout_s=30.0,
            ledger=bad_ledger,
            node="impl-drift-bad",
        )
        self.assertFalse(bad_res.accepted)
        self.assertEqual(bad_res.reason, "out_of_scope_file")
        self.assertEqual(bad_res.decision["out_of_scope_files"], 2)

    def test_agy_cloud_and_remote_a_immutable_base_validation_and_normalization(self) -> None:
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "base": "main"}},
            cloud_priority=0,
            vm_priority=1,
        )
        # 1. Missing / non-40-hex / all-zero dispatch.base_sha on agy_cloud fails closed before launch.
        for bad_sha in (None, "main", "0" * 40, "a" * 64):
            with self.subTest(bad_sha=bad_sha):
                ledger_bad = Ledger(str(self.root / f"state-bad-base-{str(bad_sha)[:6]}"))
                self.fake_log.unlink(missing_ok=True)
                rec = exec_local.DispatchRecord(
                    node_id="impl-bad-base", task_id="impl-bad-base", attempt_id=1, lane="agy-cloud",
                    agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
                    target_repo_key=self.REPO, base_sha=bad_sha, owned_files=("src/app.py",),
                    spec_text="Bounded spec", node_type="implement", family="google", fence=1,
                )
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    res = remote_dispatch.execute_remote(rec, placement="agy_cloud", ledger=ledger_bad, config_dir=self.config_dir)
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "missing_base_sha"))
                self.assertEqual(_parse_fake_log(self.fake_log), [])
                self.assertEqual(ledger_bad.read_events(), [])

        # 2. Explicit conflicting 40-hex node["base"] fails closed with base_mismatch.
        other_sha = "1" * 40 if self.base_sha != "1" * 40 else "2" * 40
        ledger_mis = Ledger(str(self.root / "state-base-mismatch"))
        self.fake_log.unlink(missing_ok=True)
        rec_ok = exec_local.DispatchRecord(
            node_id="impl-mismatch", task_id="impl-mismatch", attempt_id=1, lane="agy-cloud",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="google", fence=1,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_mis = remote_dispatch.execute_remote(
                rec_ok, placement="agy_cloud", ledger=ledger_mis,
                node={"base": other_sha}, config_dir=self.config_dir,
            )
        self.assertEqual((res_mis.status, res_mis.submitted, res_mis.reason), ("rejected", False, "base_mismatch"))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_mis.read_events(), [])

        # 3. Uppercase 40-hex dispatch.base_sha + node["base"]="main" normalizes and pins to lowercase SHA.
        ledger_up = Ledger(str(self.root / "state-base-upper"))
        self.fake_log.unlink(missing_ok=True)
        rec_up = dataclasses.replace(rec_ok, node_id="impl-upper", task_id="impl-upper", base_sha=self.base_sha.upper())
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/impl-upper"}, clear=False):
            res_up = remote_dispatch.execute_remote(
                rec_up, placement="agy_cloud", ledger=ledger_up,
                node={"base": "main"}, config_dir=self.config_dir,
            )
        self.assertEqual((res_up.status, res_up.submitted), ("submitted", True))
        up_argv = _parse_fake_log(self.fake_log)[0]["argv"]
        self.assertEqual(up_argv[up_argv.index("--base") + 1], self.base_sha)
        sub_up = next(e for e in ledger_up.read_events() if e["type"] == "submit")
        self.assertEqual(sub_up["sha"], self.base_sha)

        # 4. remote-a agy with configured base="main" also pins --base to recorded dispatch.base_sha.
        self._configure_remote_env(base="main")
        ledger_ra = Ledger(str(self.root / "state-remote-a-pin"))
        self.fake_log.unlink(missing_ok=True)
        rec_ra = exec_local.DispatchRecord(
            node_id="impl-ra-pin", task_id="impl-ra-pin", attempt_id=1, lane="agy-remote",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="google", fence=1,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/impl-ra-pin"}, clear=False):
            res_ra = remote_dispatch.execute_remote(rec_ra, placement="remote-a", ledger=ledger_ra, config_dir=self.config_dir)
        self.assertEqual((res_ra.status, res_ra.submitted), ("submitted", True))
        ra_argv = _parse_fake_log(self.fake_log)[0]["argv"]
        self.assertEqual(ra_argv[ra_argv.index("--base") + 1], self.base_sha)

    def test_agy_cloud_stale_preflight_worktree_falls_back_to_origin_rules_verification(self) -> None:
        # PR #56 review Finding 2: a valid origin-reachable base SHA must not fail as
        # remote_worktree_stale merely because the separate preflight checkout lacks the
        # commit object; rules are verified directly from <base_sha>:AGENTS.md on origin,
        # staying fail-closed on genuine rules mismatch, unreachable SHA, or non-git worktree.
        import hashlib
        from workro import rule_bundle

        git_home = self.root / "git-home-stale-fb"
        git_home.mkdir()
        git_env = {
            **os.environ,
            "HOME": str(git_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
        }

        def run_git(cwd: Path, *args: str) -> str:
            p = subprocess.run(["git", "-C", str(cwd), *args], env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, f"git {args} failed: {p.stderr}")
            return p.stdout.strip()

        bare = self.root / "origin-stale-fb.git"
        bare.mkdir()
        run_git(bare, "init", "--bare", "-q")
        run_git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        run_git(bare, "config", "uploadpack.allowReachableSHA1InWant", "true")

        # Seed bare with initial commit, clone stale_wt at old_sha only.
        seed = self.root / "seed-stale-fb"
        seed.mkdir()
        run_git(seed, "init", "-q")
        run_git(seed, "checkout", "-q", "-b", "main")
        (seed / "AGENTS.md").write_text("# Old rules\n", encoding="utf-8")
        (seed / "src").mkdir()
        (seed / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        run_git(seed, "add", "-A")
        run_git(seed, "commit", "-q", "-m", "old base")
        old_sha = run_git(seed, "rev-parse", "HEAD")
        run_git(seed, "push", "-q", str(bare), "HEAD:refs/heads/main")

        stale_wt = self.root / "stale-preflight-wt"
        subprocess.run(["git", "clone", "-q", str(bare), str(stale_wt)], env=git_env, check=True)

        # Advance origin with target_sha (matching new rules) and mismatched_sha (different rules).
        new_rules = b"# New authoritative rules\n"
        new_digest = hashlib.sha256(new_rules).hexdigest()
        (seed / "AGENTS.md").write_bytes(new_rules)
        (seed / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
        run_git(seed, "add", "-A")
        run_git(seed, "commit", "-q", "-m", "target base")
        target_sha = run_git(seed, "rev-parse", "HEAD")
        run_git(seed, "push", "-q", str(bare), "HEAD:refs/heads/main")

        (seed / "AGENTS.md").write_text("# Divergent origin rules\n", encoding="utf-8")
        run_git(seed, "add", "AGENTS.md")
        run_git(seed, "commit", "-q", "-m", "mismatched rules base")
        mismatched_sha = run_git(seed, "rev-parse", "HEAD")
        run_git(seed, "push", "-q", str(bare), "HEAD:refs/heads/mismatched")

        # Put matching new_rules on disk inside stale_wt to prove fallback checks origin's
        # committed <sha>:AGENTS.md rather than trusting on-disk files in the stale checkout.
        (stale_wt / "AGENTS.md").write_bytes(new_rules)

        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["repo_push_urls"][self.REPO] = f"file://{bare}"
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        self._add_cloud_lane_and_overrides(
            {
                "agy-cloud": {
                    "script": str(FAKE_SCRIPT),
                    "where": "cloud",
                    "worktree": f"path:{stale_wt}",
                    "base": "main",
                }
            },
            cloud_priority=0,
            vm_priority=1,
        )

        # 1. Valid origin-reachable SHA succeeds even though stale_wt lacks target_sha,
        #    and stale_wt remains untouched (read-only).
        ledger_ok = Ledger(str(self.root / "state-stale-fb-ok"))
        self.fake_log.unlink(missing_ok=True)
        rec_ok = exec_local.DispatchRecord(
            node_id="impl-stale-ok", task_id="impl-stale-ok", attempt_id=1, lane="agy-cloud",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=target_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="google", fence=1,
            rules_digest=new_digest,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/impl-stale-ok"}, clear=False):
            res_ok = remote_dispatch.execute_remote(
                rec_ok, placement="agy_cloud", ledger=ledger_ok, config_dir=self.config_dir,
            )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.rules_digest), ("submitted", True, new_digest))
        argv_ok = _parse_fake_log(self.fake_log)[0]["argv"]
        self.assertEqual(argv_ok[argv_ok.index("--base") + 1], target_sha)
        self.assertEqual(run_git(stale_wt, "rev-parse", "HEAD"), old_sha)
        cat_check = subprocess.run(
            ["git", "-C", str(stale_wt), "cat-file", "-e", f"{target_sha}^{{commit}}"],
            env=git_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(cat_check.returncode, 0, "fallback must not fetch into stale preflight checkout")

        # 2. Genuinely mismatched rules at origin SHA fail closed with rules_digest_mismatch
        #    even when stale_wt has matching on-disk AGENTS.md.
        ledger_mis = Ledger(str(self.root / "state-stale-fb-mis"))
        self.fake_log.unlink(missing_ok=True)
        rec_mis = dataclasses.replace(rec_ok, node_id="impl-stale-mis", task_id="impl-stale-mis", base_sha=mismatched_sha)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_mis = remote_dispatch.execute_remote(
                rec_mis, placement="agy_cloud", ledger=ledger_mis, config_dir=self.config_dir,
            )
        self.assertEqual((res_mis.status, res_mis.submitted, res_mis.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_mis.read_events(), [])

        # 3. Unreachable SHA (absent from both stale_wt and origin) fails closed with rules_file_unreadable.
        ledger_unreach = Ledger(str(self.root / "state-stale-fb-unreach"))
        self.fake_log.unlink(missing_ok=True)
        rec_unreach = dataclasses.replace(rec_ok, node_id="impl-stale-unreach", task_id="impl-stale-unreach", base_sha="e" * 40)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_unreach = remote_dispatch.execute_remote(
                rec_unreach, placement="agy_cloud", ledger=ledger_unreach, config_dir=self.config_dir,
            )
        self.assertEqual((res_unreach.status, res_unreach.submitted, res_unreach.reason), ("rejected", False, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_unreach.read_events(), [])

        # 4. Structural preflight failure (non-git worktree) still refuses as remote_worktree_not_git without fallback.
        non_git_dir = self.root / "non-git-wt"
        non_git_dir.mkdir()
        self._add_cloud_lane_and_overrides(
            {
                "agy-cloud": {
                    "script": str(FAKE_SCRIPT),
                    "where": "cloud",
                    "worktree": f"path:{non_git_dir}",
                    "base": "main",
                }
            },
            cloud_priority=0,
            vm_priority=1,
        )
        ledger_ng = Ledger(str(self.root / "state-stale-fb-ng"))
        self.fake_log.unlink(missing_ok=True)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_ng = remote_dispatch.execute_remote(
                rec_ok, placement="agy_cloud", ledger=ledger_ng, config_dir=self.config_dir,
            )
        self.assertEqual((res_ng.status, res_ng.submitted, res_ng.reason), ("rejected", False, "remote_worktree_not_git"))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_ng.read_events(), [])

    def test_agy_cloud_stale_preflight_fallback_egress_gate_and_shared_deadline(self) -> None:
        # PR #56 re-review HIGH & MEDIUM:
        # (1) cloud pause / repo_policy_local_only must refuse before any outbound fallback git fetch;
        # (2) all fallback git subprocesses must share one shrinking deadline.
        import hashlib

        git_home = self.root / "git-home-gate-dl"
        git_home.mkdir()
        git_env = {
            **os.environ,
            "HOME": str(git_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
        }

        def run_git(cwd: Path, *args: str) -> str:
            p = subprocess.run(["git", "-C", str(cwd), *args], env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, f"git {args} failed: {p.stderr}")
            return p.stdout.strip()

        bare = self.root / "origin-gate-dl.git"
        bare.mkdir()
        run_git(bare, "init", "--bare", "-q")
        run_git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
        run_git(bare, "config", "uploadpack.allowReachableSHA1InWant", "true")

        seed = self.root / "seed-gate-dl"
        seed.mkdir()
        run_git(seed, "init", "-q")
        run_git(seed, "checkout", "-q", "-b", "main")
        (seed / "AGENTS.md").write_text("# Old rules\n", encoding="utf-8")
        (seed / "src").mkdir()
        (seed / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        run_git(seed, "add", "-A")
        run_git(seed, "commit", "-q", "-m", "old base")
        run_git(seed, "push", "-q", str(bare), "HEAD:refs/heads/main")

        stale_wt = self.root / "stale-gate-dl-wt"
        subprocess.run(["git", "clone", "-q", str(bare), str(stale_wt)], env=git_env, check=True)

        new_rules = b"# New rules for gate/deadline test\n"
        new_digest = hashlib.sha256(new_rules).hexdigest()
        (seed / "AGENTS.md").write_bytes(new_rules)
        run_git(seed, "add", "AGENTS.md")
        run_git(seed, "commit", "-q", "-m", "target base")
        target_sha = run_git(seed, "rev-parse", "HEAD")
        run_git(seed, "push", "-q", str(bare), "HEAD:refs/heads/main")

        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["repo_push_urls"][self.REPO] = f"file://{bare}"
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        self._add_cloud_lane_and_overrides(
            {
                "agy-cloud": {
                    "script": str(FAKE_SCRIPT),
                    "where": "cloud",
                    "worktree": f"path:{stale_wt}",
                    "base": "main",
                }
            },
            cloud_priority=0,
            vm_priority=1,
        )

        rec = exec_local.DispatchRecord(
            node_id="impl-gate-dl", task_id="impl-gate-dl", attempt_id=1, lane="agy-cloud",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=target_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec", node_type="implement", family="google", fence=1,
            rules_digest=new_digest,
        )
        forbidden_git_calls: List[List[str]] = []

        def forbid_git_runner(argv, **kwargs):
            forbidden_git_calls.append(list(argv))
            raise AssertionError(f"fallback must not invoke git when egress gate refuses: {argv}")

        # 1a. Explicit WORKRO_CLOUD_PAUSE_FILE present -> cloud_paused, zero git calls, zero launches.
        pause_file = self.root / "cloud-paused-flag"
        pause_file.write_text("paused\n", encoding="utf-8")
        ledger_p1 = Ledger(str(self.root / "state-gate-pause1"))
        self.fake_log.unlink(missing_ok=True)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "WORKRO_CLOUD_PAUSE_FILE": str(pause_file)}, clear=False):
            res_p1 = remote_dispatch.execute_remote(
                rec, placement="agy_cloud", ledger=ledger_p1, config_dir=self.config_dir, git_runner=forbid_git_runner,
            )
        self.assertEqual((res_p1.status, res_p1.submitted, res_p1.reason), ("rejected", False, "cloud_paused"))
        self.assertEqual(forbidden_git_calls, [])
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_p1.read_events(), [])

        # 1b. Default XDG_STATE_HOME/workro-cloud-paused present (WORKRO_CLOUD_PAUSE_FILE unset) -> cloud_paused, zero git calls.
        xdg_state = self.root / "xdg-state-paused"
        xdg_state.mkdir()
        (xdg_state / "workro-cloud-paused").write_text("paused\n", encoding="utf-8")
        ledger_p2 = Ledger(str(self.root / "state-gate-pause2"))
        self.fake_log.unlink(missing_ok=True)
        env_p2 = dict(os.environ, FAKE_LOG=str(self.fake_log), XDG_STATE_HOME=str(xdg_state))
        env_p2.pop("WORKRO_CLOUD_PAUSE_FILE", None)
        with patch.dict(os.environ, env_p2, clear=True):
            res_p2 = remote_dispatch.execute_remote(
                rec, placement="agy_cloud", ledger=ledger_p2, config_dir=self.config_dir, git_runner=forbid_git_runner,
            )
        self.assertEqual((res_p2.status, res_p2.submitted, res_p2.reason), ("rejected", False, "cloud_paused"))
        self.assertEqual(forbidden_git_calls, [])
        self.assertEqual(_parse_fake_log(self.fake_log), [])

        # 1c. Broken symlink at WORKRO_CLOUD_PAUSE_FILE -> fail closed (lstat detects symlink), zero git calls.
        broken_link = self.root / "cloud-paused-broken-link"
        broken_link.symlink_to(self.root / "does-not-exist-target")
        ledger_p3 = Ledger(str(self.root / "state-gate-pause3"))
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "WORKRO_CLOUD_PAUSE_FILE": str(broken_link)}, clear=False):
            res_p3 = remote_dispatch.execute_remote(
                rec, placement="agy_cloud", ledger=ledger_p3, config_dir=self.config_dir, git_runner=forbid_git_runner,
            )
        self.assertEqual((res_p3.status, res_p3.submitted, res_p3.reason), ("rejected", False, "cloud_paused"))
        self.assertEqual(forbidden_git_calls, [])

        # 1d. Repo policy local_only=True -> repo_policy_local_only, zero git calls, zero launches.
        legacy_lo = {"repos": {self.REPO: {"local_only": True, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy_lo), encoding="utf-8")
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": True, "repo_class": "normal"}}, legacy_lo)),
            encoding="utf-8",
        )
        ledger_lo = Ledger(str(self.root / "state-gate-local-only"))
        clear_pause = self.root / "no-such-pause-file"
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "WORKRO_CLOUD_PAUSE_FILE": str(clear_pause)}, clear=False):
            res_lo = remote_dispatch.execute_remote(
                rec, placement="agy_cloud", ledger=ledger_lo, config_dir=self.config_dir, git_runner=forbid_git_runner,
            )
        self.assertEqual((res_lo.status, res_lo.submitted, res_lo.reason), ("rejected", False, "repo_policy_local_only"))
        self.assertEqual(forbidden_git_calls, [])
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_lo.read_events(), [])

        # Restore normal repo policy for deadline tests.
        legacy_ok = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy_ok), encoding="utf-8")
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy_ok)),
            encoding="utf-8",
        )

        # 2a. Shared shrinking deadline across all 6 fallback git subprocesses (init, fetch, rev-parse, ls-tree, cat-file, show).
        now_m = [100.0]
        seen_git: List[Tuple[str, float]] = []

        def tracking_git_runner(argv, **kwargs):
            subcmd = next((tok for tok in argv[1:] if tok in ("init", "fetch", "rev-parse", "ls-tree", "cat-file", "show")), argv[1])
            seen_git.append((subcmd, float(kwargs["timeout"])))
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            now_m[0] += 0.1
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        ledger_dl_ok = Ledger(str(self.root / "state-gate-dl-ok"))
        self.fake_log.unlink(missing_ok=True)
        with patch.dict(
            os.environ,
            {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/impl-gate-dl", "WORKRO_CLOUD_PAUSE_FILE": str(clear_pause)},
            clear=False,
        ):
            res_dl_ok = remote_dispatch.execute_remote(
                rec,
                placement="agy_cloud",
                ledger=ledger_dl_ok,
                config_dir=self.config_dir,
                git_runner=tracking_git_runner,
                timeout_s=1.0,
                monotonic=lambda: now_m[0],
            )
        self.assertEqual((res_dl_ok.status, res_dl_ok.submitted, res_dl_ok.rules_digest), ("submitted", True, new_digest))
        self.assertEqual([cmd for cmd, _ in seen_git], ["init", "fetch", "rev-parse", "ls-tree", "cat-file", "show"])
        timeouts = [t for _, t in seen_git]
        for earlier, later in zip(timeouts, timeouts[1:]):
            self.assertLess(later, earlier, f"fallback timeouts must strictly shrink along shared deadline: {seen_git}")
        self.assertAlmostEqual(timeouts[0], 1.0, places=3)
        self.assertAlmostEqual(timeouts[-1], 0.5, places=3)

        # 2b. Shared deadline expiring during git init stops before git fetch (zero outbound fetch, remote_worktree_preflight_timeout).
        now_m2 = [200.0]
        seen_git2: List[str] = []

        def expire_after_init_runner(argv, **kwargs):
            subcmd = next((tok for tok in argv[1:] if tok in ("init", "fetch", "rev-parse", "ls-tree", "cat-file", "show")), argv[1])
            seen_git2.append(subcmd)
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            if subcmd == "init":
                now_m2[0] = 202.0  # exceeds 1.0s budget
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        ledger_dl_to = Ledger(str(self.root / "state-gate-dl-to"))
        self.fake_log.unlink(missing_ok=True)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "WORKRO_CLOUD_PAUSE_FILE": str(clear_pause)}, clear=False):
            res_dl_to = remote_dispatch.execute_remote(
                dataclasses.replace(rec, node_id="impl-gate-dl-to", task_id="impl-gate-dl-to"),
                placement="agy_cloud",
                ledger=ledger_dl_to,
                config_dir=self.config_dir,
                git_runner=expire_after_init_runner,
                timeout_s=1.0,
                monotonic=lambda: now_m2[0],
            )
        self.assertEqual((res_dl_to.status, res_dl_to.submitted, res_dl_to.reason), ("rejected", False, "remote_worktree_preflight_timeout"))
        self.assertEqual(seen_git2, ["init"])
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(ledger_dl_to.read_events(), [])

    def test_nonzero_dispatch_reroute_only_when_reference_is_absent(self):
        ref = "refs/heads/workro/impl-1"
        for outcome, launch_reply, ref_reply, detail in (
            ("pre_submit_failure", (9, "", ""), (0, "", ""), ""),
            ("submission_unknown", (9, "", ""), (1, "", "read failed"), "ls_remote_failed"),
            ("submission_unknown", (9, "", ""), (0, f"{_SYNTH_COMMIT}\t{ref}\n", ""), "remote_ref_exists"),
            ("submission_unknown", (9, "", ""), (0, "malformed", ""), "ls_remote_malformed"),
            ("submission_unknown", (9, "session_id=fixture-run", ""), None, "submission_evidence_present"),
            ("submission_unknown", (9, "", "run_id=fixture-run-2"), None, "submission_evidence_present"),
            ("submission_unknown", subprocess.TimeoutExpired(cmd=["fake"], timeout=1), None, "remote_dispatch_timeout"),
        ):
            with self.subTest(detail=detail or outcome):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                calls = []

                def runner(argv, **kwargs):
                    if argv and argv[0] == "ssh":
                        return self._preflight_ok_result()
                    calls.append(argv)
                    if "ls-remote" in argv:
                        return ref_reply
                    if isinstance(launch_reply, Exception):
                        raise launch_reply
                    return launch_reply

                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual((code, rows[0]["failure_class"]), (1, outcome))
                self.assertEqual(len(calls), 1 if ref_reply is None else 2)
                if ref_reply is not None:
                    self.assertEqual(calls[-1][-1], ref)
                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                if outcome == "pre_submit_failure":
                    self.assertFalse(any(event["type"] == "submit" for event in events))
                    self.assertEqual(
                        (events[-1]["type"], events[-1]["status"], events[-1]["lane"], events[-1]["attempt"], events[-1]["fence"]),
                        ("dispatch_failed", "pre_submit_failure", "codex-vm", 1, 1),
                    )
                    code, rows, _ = self.route_node("impl-1")
                    self.assertEqual(code, 0, rows)
                    self.assertNotEqual(rows[0]["decision"]["lane_id"], "codex-vm")
                    self.assertIn({"cand": "codex-vm", "reason": "lane_excluded:codex-vm:dispatch_failed"}, rows[0]["decision"]["excluded"])
                    self.assertFalse(any(e.get("reason") == "lane_paused" and str(e.get("cand", "")).startswith("codex-vm/") for e in rows[0]["decision"]["excluded"]))
                else:
                    self.assertEqual(rows[0]["terminal_reason"], "submission_unknown")
                    self.assertEqual((events[-1]["type"], events[-1]["status"]), ("dispatch_unknown", "submission_unknown"))
                    self.assertIn(detail, events[-1]["reason"])
                    self.assertTrue(any(event["type"] == "unknown_submitted" for event in events))

    def test_nonzero_dispatch_with_existing_submit_for_attempt_is_submission_unknown(self):
        self._prepare_remote_routed_node()
        ledger = Ledger(self.state)

        def runner(argv, **kwargs):
            if argv and argv[0] == "ssh":
                return self._preflight_ok_result()
            if "ls-remote" in argv:
                return 0, "", ""
            # Side-effecting launcher recorded a submit event for this attempt before exiting non-zero.
            ev = {"type": "submit", "node": "impl-1", "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "placement": "agy_cloud", "lane": "codex-vm", "sample_ref": "term-side"}
            self.assertEqual(validate_event(ev), ev)
            with open(ledger.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev) + "\n")
            return 9, "", ""

        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["failure_class"], rows[0]["terminal_reason"]), (1, "submission_unknown", "submission_unknown"))
        events = ledger.read_events()
        self.assertEqual((events[-1]["type"], events[-1]["status"]), ("dispatch_unknown", "submission_unknown"))
        self.assertIn("submission_evidence_present", events[-1]["reason"])

    def test_ssh_lost_receipt_and_post_launch_exits_classify_as_dispatch_unknown(self):
        # SSH disconnect (agy-dispatch.sh maps SSH 255 -> 12) and any exit code that can occur
        # at/after terminal launch must classify as dispatch_unknown even when ls-remote is empty,
        # never rerouting to a local writer.
        post_launch_cases = (
            (12, "服务器 synth-remote-host 不可达或 ssh 连接中断（ssh 退出 255，连接超时 10 秒）", "remote_dispatch_ssh_lost"),
            (255, "ssh: connect lost", "remote_dispatch_ssh_lost"),
            (2, "内部错误（已隐藏细节）", "remote_dispatch_env"),
            (5, "Orca 已创建终端，但驱动未确认启动", "remote_dispatch_orca_terminal"),
            (6, "orca terminal create 返回不是合法 JSON", "remote_dispatch_orca_terminal"),
            (7, "orca terminal create 返回缺终端 handle 或字符集不合格", "remote_dispatch_orca_terminal"),
            (8, "orca terminal create 选不出 Orca 工作区", "remote_dispatch_orca_terminal"),
            (42, "unexpected remote exit", "remote_dispatch_nonzero_after_submit"),
        )
        for rc, stderr_text, expected_prefix in post_launch_cases:
            with self.subTest(kind="post_launch", rc=rc):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                calls = []

                def runner(argv, **kwargs):
                    if argv and argv[0] == "ssh":
                        return self._preflight_ok_result()
                    calls.append(argv)
                    if "ls-remote" in argv:
                        return 0, "", ""
                    return rc, "", stderr_text

                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["dispatched"])
                self.assertEqual(rows[0]["status"], "unknown_submitted")
                self.assertTrue(rows[0]["slot_kept"])
                self.assertEqual(rows[0]["failure_class"], "submission_unknown")
                self.assertEqual(rows[0]["terminal_reason"], "submission_unknown")
                self.assertTrue(rows[0]["reason"].startswith(expected_prefix), rows[0]["reason"])
                self.assertEqual(len(calls), 1)

                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertFalse(any(ev["type"] == "dispatch_failed" for ev in events))
                self.assertTrue(any(ev["type"] == "unknown_submitted" for ev in events))
                self.assertEqual((events[-1]["type"], events[-1]["status"]), ("dispatch_unknown", "submission_unknown"))

                # Subsequent route and dispatch must refuse rather than rerouting to a local writer.
                rcode, rrows, _ = self.route_node("impl-1")
                self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["reason"]), (1, False, "node_not_claimed"))
                _, st_rows, _ = self.invoke("status")
                self.assertTrue(st_rows[0]["nodes"]["impl-1"]["unknown_submitted"])
                before = self.ledger_bytes()
                code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
                self.assertEqual((code2, rows2[0]["reason"]), (1, "unknown_submitted"))
                self.assertEqual(self.ledger_bytes(), before)

        # Proven pre-launch exit codes still classify as pre_submit_failure and reroute when ls-remote is empty.
        for rc in (3, 9, 10, 64, 65, 66, 69):
            with self.subTest(kind="pre_launch", rc=rc):
                self.tearDown()
                self.setUp()
                self._prepare_remote_routed_node()
                calls = []

                def pre_runner(argv, **kwargs):
                    if argv and argv[0] == "ssh":
                        return self._preflight_ok_result()
                    calls.append(argv)
                    if "ls-remote" in argv:
                        return 0, "", ""
                    return rc, "", "proven pre-launch rejection"

                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=pre_runner)
                self.assertEqual((code, rows[0]["status"], rows[0]["failure_class"]), (1, "before_submit_point", "pre_submit_failure"))
                self.assertEqual(len(calls), 2)
                events = Ledger(self.state).read_events()
                self.assertEqual((events[-1]["type"], events[-1]["status"]), ("dispatch_failed", "pre_submit_failure"))
                rcode, rrows, _ = self.route_node("impl-1")
                self.assertEqual((rcode, rrows[0]["decision"]["lane_id"]), (0, "local_orca_worker"))

    def test_cli_route_hook_scopes_by_node_fence_attempt_and_ends_all_lanes_failed(self):
        self._prepare_remote_routed_node()
        ledger = Ledger(self.state)
        # Non-matching node, fence, attempt, or dispatch_unknown must NOT exclude codex-vm.
        ledger.append_many([
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": "other-node", "lane": "codex-vm", "attempt": 1, "fence": 1, "reason": "other"},
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": "impl-1", "lane": "codex-vm", "attempt": 2, "fence": 1, "reason": "other_attempt"},
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": "impl-1", "lane": "codex-vm", "attempt": 1, "fence": 2, "reason": "other_fence"},
            {"type": "dispatch_unknown", "status": "submission_unknown", "node": "impl-1", "lane": "codex-vm", "attempt": 1, "fence": 1, "reason": "unknown"},
        ])
        code0, rows0, _ = self.route_node("impl-1")
        self.assertEqual((code0, rows0[0]["decision"]["lane_id"]), (0, "codex-vm"))

        # Matching (node, fence, attempt) pre_submit_failure excludes codex-vm and routes to local_orca_worker.
        ledger.append({"type": "dispatch_failed", "status": "pre_submit_failure", "node": "impl-1", "lane": "codex-vm", "attempt": 1, "fence": 1, "reason": "rc7"})
        code1, rows1, _ = self.route_node("impl-1")
        self.assertEqual(code1, 0, rows1)
        self.assertEqual(rows1[0]["decision"]["lane_id"], "local_orca_worker")
        self.assertIn({"cand": "codex-vm", "reason": "lane_excluded:codex-vm:dispatch_failed"}, rows1[0]["decision"]["excluded"])

        # Excluding the last eligible lane too yields terminal reason all_lanes_failed.
        ledger.append({"type": "dispatch_failed", "status": "pre_submit_failure", "node": "impl-1", "lane": "local_orca_worker", "attempt": 1, "fence": 1, "reason": "rc17"})
        code2, rows2, _ = self.route_node("impl-1")
        self.assertEqual((code2, rows2[0]["routed"], rows2[0]["reason"]), (1, False, "all_lanes_failed"))
        self.assertIn({"cand": "codex-vm", "reason": "lane_excluded:codex-vm:dispatch_failed"}, rows2[0]["excluded"])
        self.assertIn({"cand": "local_orca_worker", "reason": "lane_excluded:local_orca_worker:dispatch_failed"}, rows2[0]["excluded"])

    def test_collect_refuses_host_to_no_host_and_no_host_to_host_binding_mismatch(self) -> None:
        # Direction A: host-bound submission collected under no-host config is refused as remote_host_changed.
        self._prepare_remote_routed_node(item_ref="impl-h2n")
        env_a = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-h2n-1",
            "FAKE_BRANCH": "workro/impl-h2n",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_a, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-h2n", "--spec-file", str(self.spec_file))[0], 0)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # Switch codex-vm to a no-host lane override.
        self._add_cloud_lane_and_overrides(
            {"codex-vm": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=5,
            vm_priority=0,
        )
        before_a = self.ledger_bytes()
        with patch.dict(os.environ, env_a, clear=False):
            ccode_a, crows_a, _ = self.invoke("collect", "impl-h2n")
        self.assertEqual((ccode_a, crows_a[0]["status"], crows_a[0]["reason"]), (1, "failed", "remote_host_changed"))
        self.assertEqual(self.ledger_bytes(), before_a)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # Direction B: no-host submission collected under host-bound config (both via fallback and via explicit host) is refused.
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
        )
        self.intake_plan_claim(item_ref="impl-n2h", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-n2h")[0], 0)
        env_b = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-n2h-1",
            "FAKE_BRANCH": "workro/impl-n2h",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_b, clear=False):
            self.assertEqual(self.invoke("dispatch", "impl-n2h", "--spec-file", str(self.spec_file))[0], 0)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # B1: remove lane override so agy-cloud falls back to default host.
        self._add_cloud_lane_and_overrides(None, cloud_priority=0, vm_priority=1)
        before_b = self.ledger_bytes()
        with patch.dict(os.environ, env_b, clear=False):
            ccode_b1, crows_b1, _ = self.invoke("collect", "impl-n2h")
        self.assertEqual((ccode_b1, crows_b1[0]["status"], crows_b1[0]["reason"]), (1, "failed", "remote_host_changed"))
        self.assertEqual(self.ledger_bytes(), before_b)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # B2: add explicit host to lane override.
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": "synth-remote-host"}},
            cloud_priority=0,
            vm_priority=1,
        )
        with patch.dict(os.environ, env_b, clear=False):
            ccode_b2, crows_b2, _ = self.invoke("collect", "impl-n2h")
        self.assertEqual((ccode_b2, crows_b2[0]["status"], crows_b2[0]["reason"]), (1, "failed", "remote_host_changed"))
        self.assertEqual(self.ledger_bytes(), before_b)
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # Restoring no-host override allows collect to succeed without --host.
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
        )
        with patch.dict(os.environ, env_b, clear=False):
            ccode_ok, crows_ok, _ = self.invoke("collect", "impl-n2h")
        self.assertEqual((ccode_ok, crows_ok[0]["status"], crows_ok[0]["commit"]), (0, "completed", _SYNTH_COMMIT))
        calls_b = _parse_fake_log(self.fake_log)
        self.assertEqual(len(calls_b), 2)
        self.assertNotIn("--host", calls_b[1]["argv"])

        # Attempt >= 2 with no-host records remote_host_none:attempt_task, refuses host mismatch, and collects with attempt task.
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
        )
        ledger = Ledger(self.state)
        rec_a2 = exec_local.DispatchRecord(
            node_id="impl-a2", task_id="impl-a2", attempt_id=2, lane="agy-cloud",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: attempt 2 cloud", node_type="implement",
            family="openai", fence=2, branch="workro/impl-a2",
        )
        env_a2 = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-a2-cloud",
            "FAKE_BRANCH": "workro/impl-a2-attempt-2",
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": _SYNTH_COMMIT,
        }
        with patch.dict(os.environ, env_a2, clear=False):
            ex_a2 = remote_dispatch.execute_remote(rec_a2, placement="agy_cloud", ledger=ledger)
        self.assertEqual(ex_a2.status, "submitted")
        sub_a2 = next(e for e in ledger.read_events() if e["type"] == "submit" and e["node"] == "impl-a2")
        self.assertEqual(sub_a2["reason"], f"{remote_dispatch.HOST_BINDING_NONE}:attempt_task")
        self._add_cloud_lane_and_overrides(None, cloud_priority=0, vm_priority=1)
        cres_bad = remote_dispatch.collect_remote(ex_a2, ledger=ledger, timeout_s=5.0)
        self.assertEqual((cres_bad.outcome, cres_bad.reason), ("refused", "remote_host_changed"))
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
        )
        with patch.dict(os.environ, env_a2, clear=False):
            cres_ok = remote_dispatch.collect_remote(ex_a2, ledger=ledger, timeout_s=5.0)
        self.assertEqual((cres_ok.outcome, cres_ok.commit), ("pushed", _SYNTH_COMMIT))
        a2_calls = _parse_fake_log(self.fake_log)
        self.assertEqual(a2_calls[1]["argv"], ["wait", "--terminal", "term-a2-cloud", "--task", "impl-a2-attempt-2", "--branch", "workro/impl-a2-attempt-2", "--timeout", "5"])

    def test_malformed_and_secret_shaped_remote_dispatch_by_lane_refused_without_fallback(self) -> None:
        root_real = Path(os.path.realpath(str(self.root)))
        non_exec = root_real / "non_exec_lane_dispatch.sh"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o600)
        gh_secret = "gh" + "p_synth1234567890abcdef"
        secret_script = f"/tmp/{_SYNTH_SECRET}/agy-dispatch.sh"

        cases = (
            ("not_object_str", "bad", "invalid_exec_config"),
            ("not_object_list", ["agy-cloud"], "invalid_exec_config"),
            ("not_object_int", 42, "invalid_exec_config"),
            ("not_object_bool", True, "invalid_exec_config"),
            ("entry_not_object_str", {"agy-cloud": "bad"}, "invalid_exec_config"),
            ("entry_not_object_list", {"agy-cloud": []}, "invalid_exec_config"),
            ("entry_not_object_null", {"agy-cloud": None}, "invalid_exec_config"),
            ("bad_lane_key_empty", {"": {"script": str(FAKE_SCRIPT), "where": "cloud"}}, "invalid_exec_config"),
            ("bad_lane_key_flag", {"-agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}}, "invalid_exec_config"),
            ("bad_lane_key_space", {"agy cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}}, "invalid_exec_config"),
            ("secret_in_lane_key", {_SYNTH_SECRET: {"script": str(FAKE_SCRIPT), "where": "cloud"}}, "invalid_exec_config"),
            ("unknown_key", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "bogus": 1}}, "invalid_exec_config"),
            ("relative_script", {"agy-cloud": {"script": "./agy-dispatch.sh", "where": "cloud"}}, "invalid_remote_dispatch_script"),
            ("blocked_shell_script", {"agy-cloud": {"script": "/bin/sh", "where": "cloud"}}, "invalid_remote_dispatch_script"),
            ("empty_script", {"agy-cloud": {"script": "", "where": "cloud"}}, "missing_remote_dispatch_script"),
            ("non_exec_script", {"agy-cloud": {"script": str(non_exec), "where": "cloud"}}, "remote_dispatch_script_not_executable"),
            ("bad_where_placement", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "vm_pro"}}, "invalid_remote_where"),
            ("bad_where_flag", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "-cloud"}}, "invalid_remote_where"),
            ("empty_where", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": ""}}, "missing_remote_where"),
            ("empty_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": ""}}, "invalid_remote_host"),
            ("flag_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": "-bad-host"}}, "invalid_remote_host"),
            ("space_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": "bad host"}}, "invalid_remote_host"),
            ("int_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": 123}}, "invalid_remote_host"),
            ("bad_worktree_dotdot", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "worktree": "a/../b"}}, "invalid_remote_worktree"),
            ("bad_worktree_flag", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "worktree": "-wt"}}, "invalid_remote_worktree"),
            ("bad_base_dotdot", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "base": "../main"}}, "invalid_remote_base"),
            ("bad_timeout_zero", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "wait_timeout_s": 0}}, "invalid_wait_timeout_s"),
            ("bad_timeout_bool", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "wait_timeout_s": True}}, "invalid_wait_timeout_s"),
            ("secret_in_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": _SYNTH_SECRET}}, "invalid_remote_host"),
            ("secret_gh_in_host", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "host": gh_secret}}, "invalid_remote_host"),
            ("secret_in_script", {"agy-cloud": {"script": secret_script, "where": "cloud"}}, "invalid_remote_dispatch_script"),
            ("secret_in_worktree", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "worktree": _SYNTH_SECRET}}, "invalid_remote_worktree"),
            ("secret_in_base", {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "base": _SYNTH_SECRET}}, "invalid_remote_base"),
        )
        for label, bad_by_lane, expected_reason in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                # Re-create non_exec if tearDown deleted self.root.
                if label == "non_exec_script":
                    cur_root = Path(os.path.realpath(str(self.root)))
                    ne = cur_root / "non_exec_lane_dispatch.sh"
                    ne.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    ne.chmod(0o600)
                    bad_by_lane = {"agy-cloud": {"script": str(ne), "where": "cloud"}}
                self._add_cloud_lane_and_overrides(bad_by_lane, cloud_priority=0, vm_priority=1)
                self.intake_plan_claim(item_ref="impl-bad-lane", owned_files=["src/app.py"])
                self.assertEqual(self.route_node("impl-bad-lane")[0], 0)
                before_bytes = self.ledger_bytes()
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    code, rows, _ = self.invoke("dispatch", "impl-bad-lane", "--spec-file", str(self.spec_file))
                self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(_parse_fake_log(self.fake_log), [])

        # Malformed remote_dispatch_by_lane also refuses an unrelated lane (never silently falls back to default host).
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud", "extra": "bad"}},
            cloud_priority=5,
            vm_priority=0,
        )
        self._prepare_remote_routed_node(item_ref="impl-vm-bad")
        before_bytes = self.ledger_bytes()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            code_u, rows_u, _ = self.invoke("dispatch", "impl-vm-bad", "--spec-file", str(self.spec_file))
        self.assertEqual((code_u, rows_u[0]["dispatched"], rows_u[0]["reason"]), (1, False, "invalid_exec_config"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(_parse_fake_log(self.fake_log), [])

        # Override omitting worktree when default also omits worktree refuses as missing_remote_worktree.
        self.tearDown()
        self.setUp()
        self._add_cloud_lane_and_overrides(
            {"agy-cloud": {"script": str(FAKE_SCRIPT), "where": "cloud"}},
            cloud_priority=0,
            vm_priority=1,
            keep_default_worktree=False,
        )
        self.intake_plan_claim(item_ref="impl-nowt", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-nowt")[0], 0)
        before_bytes = self.ledger_bytes()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            code_w, rows_w, _ = self.invoke("dispatch", "impl-nowt", "--spec-file", str(self.spec_file))
        self.assertEqual((code_w, rows_w[0]["dispatched"], rows_w[0]["reason"]), (1, False, "missing_remote_worktree"))
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(_parse_fake_log(self.fake_log), [])

    def test_remote_rules_binding_refuses_missing_agents_md_and_mismatch_zero_launches(self) -> None:
        from workro import rule_bundle

        # 1. Divergent remote worktree vs coordinator local repo: SSH preflight hashes remote AGENTS.md and refuses.
        ssh = self.root / "ssh"
        ssh.write_text('#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n', encoding="utf-8")
        ssh.chmod(0o700)
        remote_wt = self.root / "remote-wt"
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(remote_wt)], check=True)
        local_digest = rule_bundle.rules_digest(self.repo_dir)

        # 1a. Non-40-hex base keeps on-disk check: divergent remote AGENTS.md -> rules_digest_mismatch.
        (remote_wt / "AGENTS.md").write_text("# Divergent remote worktree rules\n", encoding="utf-8")
        self._configure_remote_env(worktree=f"path:{remote_wt}", base="origin/main")
        self._prepare_remote_routed_node(item_ref="impl-rem-div")
        before = self.ledger_bytes()
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}, clear=False):
            code_d, rows_d, _ = self.invoke("dispatch", "impl-rem-div", "--spec-file", str(self.spec_file))
        self.assertEqual((code_d, rows_d[0]["dispatched"], rows_d[0]["reason"]), (1, False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(self.ledger_bytes(), before)

        # 1b. Remote worktree missing AGENTS.md (and symlinked AGENTS.md) while local repo has valid AGENTS.md -> rules_file_unreadable.
        (remote_wt / "AGENTS.md").unlink()
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}, clear=False):
            code_m, rows_m, _ = self.invoke("dispatch", "impl-rem-div", "--spec-file", str(self.spec_file))
        self.assertEqual((code_m, rows_m[0]["dispatched"], rows_m[0]["reason"]), (1, False, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(self.ledger_bytes(), before)

        (remote_wt / "AGENTS.md").symlink_to("src/app.py")
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}, clear=False):
            code_s, rows_s, _ = self.invoke("dispatch", "impl-rem-div", "--spec-file", str(self.spec_file))
        self.assertEqual((code_s, rows_s[0]["dispatched"], rows_s[0]["reason"]), (1, False, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(self.ledger_bytes(), before)

        # 1c. Matching remote worktree AGENTS.md succeeds and binds exact remote digest.
        (remote_wt / "AGENTS.md").unlink()
        (remote_wt / "AGENTS.md").write_bytes((self.repo_dir / "AGENTS.md").read_bytes())
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "FAKE_LOG": str(self.fake_log)}, clear=False):
            code_ok, rows_ok, _ = self.invoke("dispatch", "impl-rem-div", "--spec-file", str(self.spec_file))
        self.assertEqual((code_ok, rows_ok[0]["status"], rows_ok[0]["rules_digest"]), (0, "submitted", local_digest))
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

        # 2. Non-absolute / opaque selectors (e.g. id:wt-1) refuse fail-closed before launch
        #    with zero launches and never substitute local repo hashing, even when local AGENTS.md is valid.
        self.fake_log.unlink(missing_ok=True)
        ledger = Ledger(str(self.root / "state_direct_rem"))
        self.assertEqual(rule_bundle.rules_digest(self.repo_dir), local_digest)
        for bad_selector in ("id:wt-1", "synth-wt/slot-1", "id:wt-1::relative/path", "path:relative/path"):
            with self.subTest(selector=bad_selector):
                self._configure_remote_env(worktree=bad_selector)
                rec_opaque = exec_local.validate_dispatch(
                    {
                        "node_id": "n-rem-rules", "task_id": "t-rem-rules", "attempt_id": 1,
                        "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                        "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": self.base_sha,
                        "owned_files": ["src/app.py"], "spec_text": "Update app", "node_type": "implement",
                        "family": "openai", "fence": 1, "rules_digest": local_digest,
                    },
                    config_dir=self.config_dir,
                )
                with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
                    res_unv = remote_dispatch.execute_remote(
                        rec_opaque, placement="vm_pro", ledger=ledger,
                        handover={"node": "n-rem-rules", "data_level": "normal"},
                        config_dir=self.config_dir, now=1700000900.0,
                    )
                self.assertEqual(
                    (res_unv.status, res_unv.submitted, res_unv.reason),
                    ("rejected", False, rule_bundle.RULES_UNVERIFIABLE_REMOTE_SELECTOR_REASON),
                )
                self.assertEqual(_parse_fake_log(self.fake_log), [])
                self.assertEqual(ledger.read_events(), [])

        # 3. Absolute id:<id>::/abs selector verifies the remote worktree AGENTS.md directly.
        self._configure_remote_env(worktree=f"id:wt-1::{remote_wt}")
        rec_abs = exec_local.validate_dispatch(
            {
                "node_id": "n-rem-rules", "task_id": "t-rem-rules", "attempt_id": 1,
                "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": self.base_sha,
                "owned_files": ["src/app.py"], "spec_text": "Update app", "node_type": "implement",
                "family": "openai", "fence": 1, "rules_digest": local_digest,
            },
            config_dir=self.config_dir,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_abs = remote_dispatch.execute_remote(
                rec_abs, placement="vm_pro", ledger=ledger,
                handover={"node": "n-rem-rules", "data_level": "normal"},
                config_dir=self.config_dir, now=1700000900.0,
            )
        self.assertEqual((res_abs.status, res_abs.submitted, res_abs.rules_digest), ("submitted", True, local_digest))
        self.assertEqual(len(_parse_fake_log(self.fake_log)), 1)

    def test_remote_rules_digest_and_local_load_delta_on_receipt_and_old_ledger(self) -> None:
        from workro import load_telemetry, rule_bundle

        expected_digest = rule_bundle.rules_digest(self.repo_dir)
        before_sample = {"loadavg": [2.0, 1.5, 1.0], "writer_processes": 2}
        after_sample = {"loadavg": [1.0, 2.0, 1.25], "writer_processes": 1}
        self._prepare_remote_routed_node(item_ref="impl-rem-delta")
        with patch.object(load_telemetry, "sample_local_load", return_value=before_sample):
            dcode, drows, _ = self.invoke("dispatch", "impl-rem-delta", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        self.assertEqual(drows[0]["rules_digest"], expected_digest)
        with patch.dict(os.environ, {"FAKE_WAIT_COMMIT": _SYNTH_COMMIT}), patch.object(
            load_telemetry, "sample_local_load", return_value=after_sample
        ):
            ccode, crows, _ = self.invoke("collect", "impl-rem-delta")
        self.assertEqual(ccode, 0, crows)
        events = Ledger(self.state).read_events()
        sub_ev = next(e for e in reversed(events) if e["type"] == "submit" and e["node"] == "impl-rem-delta")
        rec_ev = next(e for e in reversed(events) if e["type"] == "receipt" and e["node"] == "impl-rem-delta")
        self.assertEqual(sub_ev["rules_digest"], expected_digest)
        self.assertEqual(sub_ev["local_load_before"], before_sample)
        self.assertEqual(rec_ev["rules_digest"], expected_digest)
        self.assertEqual(rec_ev["local_load_delta"], {"loadavg": [-1.0, 0.5, 0.25], "writer_processes": -1})

        # Legacy remote submit without rules_digest / local_load_before still collects cleanly.
        legacy_ledger = Ledger(str(self.root / "legacy_state"))
        legacy_ledger.append({
            "type": "submit", "node": "n-rem-old", "graph": "t-rem-old", "feature": "t-rem-old",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-rem-old",
            "sample_ref": "term_old_rem", "state": "submitted", "status": "submitted", "timestamp": 1700000950.0,
        })
        ex_old, pl_old, err_old = remote_dispatch.load_submitted_remote_execution(legacy_ledger.read_events(), "n-rem-old")
        self.assertIsNone(err_old)
        self.assertEqual(pl_old, "vm_pro")
        assert ex_old is not None
        with patch.dict(os.environ, {"FAKE_WAIT_COMMIT": _SYNTH_COMMIT}):
            cres_old = remote_dispatch.collect_remote(ex_old, ledger=legacy_ledger, placement=pl_old, config_dir=self.config_dir, now=1700000960.0)
        self.assertEqual(cres_old.outcome, "pushed")
        rec_old = next(e for e in legacy_ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-rem-old")
        self.assertNotIn("rules_digest", rec_old)
        self.assertNotIn("local_load_delta", rec_old)

    def test_remote_rework_verifies_remote_base_rules_and_refuses_divergent_agents_md(self) -> None:
        from workro import accept, dispatch as workro_dispatch, rule_bundle

        local_digest = rule_bundle.rules_digest(self.repo_dir)
        bare = self.root / "rework_remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }

        def _push_remote_commit(branch: str, *, agents_text: Optional[str], change_text: str) -> str:
            work = self.root / f"rw-work-{branch.replace('/', '_')}"
            subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=git_env, check=True)
            subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=git_env, check=True)
            (work / "src").mkdir(exist_ok=True)
            (work / "src" / "app.py").write_text(change_text, encoding="utf-8")
            if agents_text is None:
                (work / "AGENTS.md").unlink()
            else:
                (work / "AGENTS.md").write_text(agents_text, encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "-A"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"commit {branch}"], env=git_env, check=True)
            sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=git_env, text=True).strip()
            subprocess.run(["git", "-C", str(work), "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=git_env, check=True)
            return sha

        orig_agents = (self.repo_dir / "AGENTS.md").read_text(encoding="utf-8")
        tip_divergent = _push_remote_commit("workro/rw-div", agents_text="# Divergent remote rework rules\n", change_text="v = 1\n")
        tip_missing = _push_remote_commit("workro/rw-miss", agents_text=None, change_text="v = 2\n")
        tip_matching = _push_remote_commit("workro/rw-ok", agents_text=orig_agents, change_text="v = 3\n")

        # Confirm none of the remote rework commits exist in the local registered repo_dir.
        for sha in (tip_divergent, tip_missing, tip_matching):
            chk = subprocess.run(
                ["git", "-C", str(self.repo_dir), "cat-file", "-e", f"{sha}^{{commit}}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            self.assertNotEqual(chk.returncode, 0)

        self._configure_remote_env(push_url=bare.as_uri())

        # 1. Direct execute_remote with divergent rework base AGENTS.md refuses with zero launches,
        #    even when remote worktree still has the original matching AGENTS.md.
        div_ledger = Ledger(str(self.root / "state_rw_div_direct"))
        div_ledger.append({
            "type": "submit", "node": "rw-div", "graph": "rw-div", "feature": "rw-div",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/rw-div",
            "sample_ref": "term_rw_1", "state": "submitted", "status": "submitted", "timestamp": 1700001000.0,
        })
        div_ledger.append({
            "type": "receipt", "node": "rw-div", "graph": "rw-div", "feature": "rw-div",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/rw-div",
            "sample_ref": "term_rw_1", "state": "completed", "status": "completed",
            "commit": tip_divergent, "exit_code": 0, "timestamp": 1700001005.0,
        })
        div_ledger.append({
            "type": "reject", "node": "rw-div", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": tip_divergent, "timestamp": 1700001010.0,
        })
        events_before = div_ledger.read_events()
        observed_git: List[tuple] = []
        repo_real = os.path.realpath(str(self.repo_dir))

        def spy_git(cmd, cwd=None, env=None, timeout=None):
            observed_git.append((list(cmd), cwd))
            return accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        rec_div = exec_local.validate_dispatch(
            {
                "node_id": "rw-div", "task_id": "rw-div", "attempt_id": 2,
                "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": tip_divergent,
                "owned_files": ["src/app.py"], "spec_text": "Rework app", "node_type": "implement",
                "family": "openai", "fence": 2, "rules_digest": local_digest,
            },
            config_dir=self.config_dir,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_div = remote_dispatch.execute_remote(
                rec_div, placement="vm_pro", ledger=div_ledger,
                handover={"node": "rw-div", "data_level": "normal"},
                config_dir=self.config_dir, git_runner=spy_git, now=1700001020.0,
            )
        self.assertEqual((res_div.status, res_div.submitted, res_div.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])
        self.assertEqual(div_ledger.read_events(), events_before)
        self.assertTrue(observed_git)
        for cmd, cwd in observed_git:
            if cwd is not None:
                self.assertFalse(os.path.realpath(str(cwd)).startswith(repo_real), (cmd, cwd))
            for tok in cmd:
                self.assertNotEqual(os.path.realpath(str(tok)) if os.path.isabs(str(tok)) else tok, repo_real, cmd)

        # 2. Missing AGENTS.md on remote rework base refuses rules_file_unreadable with zero launches.
        miss_ledger = Ledger(str(self.root / "state_rw_miss"))
        miss_ledger.append({
            "type": "reject", "node": "rw-miss", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": tip_missing, "timestamp": 1700001030.0,
        })
        rec_miss = exec_local.validate_dispatch(
            {
                "node_id": "rw-miss", "task_id": "rw-miss", "attempt_id": 2,
                "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": tip_missing,
                "owned_files": ["src/app.py"], "spec_text": "Rework app", "node_type": "implement",
                "family": "openai", "fence": 2,
            },
            config_dir=self.config_dir,
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log)}, clear=False):
            res_miss = remote_dispatch.execute_remote(
                rec_miss, placement="vm_pro", ledger=miss_ledger,
                handover={"node": "rw-miss", "data_level": "normal"},
                config_dir=self.config_dir, now=1700001040.0,
            )
        self.assertEqual((res_miss.status, res_miss.submitted, res_miss.reason), ("rejected", False, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(_parse_fake_log(self.fake_log), [])

        # 3. Full workro dispatch rework path:
        #    (a) divergent remote rework base refuses rules_digest_mismatch with zero launches;
        #    (b) matching remote rework base succeeds without ever needing the commit in local repo_dir.
        self._prepare_remote_routed_node(item_ref="rw-cli-div")
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/rw-cli-div"}, clear=False):
            d1, r1, _ = self.invoke("dispatch", "rw-cli-div", "--spec-file", str(self.spec_file))
        self.assertEqual(d1, 0, r1)
        with patch.dict(os.environ, {"FAKE_WAIT_COMMIT": tip_divergent}, clear=False):
            c1, _, _ = self.invoke("collect", "rw-cli-div")
        self.assertEqual(c1, 0)
        sub1 = next(e for e in reversed(Ledger(self.state).read_events()) if e["type"] == "submit" and e["node"] == "rw-cli-div")
        verdict_path = self.root / "state" / "verdict_div.json"
        verdict_path.write_text("{}", encoding="utf-8")
        workro_dispatch.reject_for_rework(Ledger(self.state), "rw-cli-div", sub1, tip_divergent, str(verdict_path), "rev-1")
        self.assertEqual(self.invoke("next")[0], 0)
        self.assertEqual(self.route_node("rw-cli-div")[0], 0)
        calls_before = len(_parse_fake_log(self.fake_log))
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/rw-cli-div-attempt-2"}, clear=False):
            d2, r2, _ = self.invoke("dispatch", "rw-cli-div", "--spec-file", str(self.spec_file), "--base-sha", tip_divergent)
        self.assertEqual((d2, r2[0]["dispatched"], r2[0]["reason"]), (1, False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(len(_parse_fake_log(self.fake_log)), calls_before)

        # Now matching remote rework base succeeds through full CLI dispatch.
        self.tearDown()
        self.setUp()
        bare2 = self.root / "rework_remote_ok.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare2)], check=True)
        work_ok = self.root / "rw-work-ok-cli"
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work_ok)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work_ok), "checkout", "-q", "-b", "workro/rw-cli-ok"], env=git_env, check=True)
        (work_ok / "src").mkdir(exist_ok=True)
        (work_ok / "src" / "app.py").write_text("v = 4\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work_ok), "add", "-A"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work_ok), "commit", "-q", "-m", "ok rework base"], env=git_env, check=True)
        tip_ok_cli = subprocess.check_output(["git", "-C", str(work_ok), "rev-parse", "HEAD"], env=git_env, text=True).strip()
        subprocess.run(["git", "-C", str(work_ok), "push", "-q", bare2.as_uri(), "HEAD:refs/heads/workro/rw-cli-ok"], env=git_env, check=True)
        self._configure_remote_env(push_url=bare2.as_uri())
        self._prepare_remote_routed_node(item_ref="rw-cli-ok")
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/rw-cli-ok"}, clear=False):
            d1_ok, r1_ok, _ = self.invoke("dispatch", "rw-cli-ok", "--spec-file", str(self.spec_file))
        self.assertEqual(d1_ok, 0, r1_ok)
        with patch.dict(os.environ, {"FAKE_WAIT_COMMIT": tip_ok_cli}, clear=False):
            c1_ok, _, _ = self.invoke("collect", "rw-cli-ok")
        self.assertEqual(c1_ok, 0)
        sub1_ok = next(e for e in reversed(Ledger(self.state).read_events()) if e["type"] == "submit" and e["node"] == "rw-cli-ok")
        verdict_ok = Path(self.state) / "verdict_ok.json"
        verdict_ok.write_text("{}", encoding="utf-8")
        workro_dispatch.reject_for_rework(Ledger(self.state), "rw-cli-ok", sub1_ok, tip_ok_cli, str(verdict_ok), "rev-1")
        self.assertEqual(self.invoke("next")[0], 0)
        self.assertEqual(self.route_node("rw-cli-ok")[0], 0)
        with patch.dict(os.environ, {"FAKE_LOG": str(self.fake_log), "FAKE_BRANCH": "workro/rw-cli-ok-attempt-2"}, clear=False):
            d2_ok, r2_ok, _ = self.invoke("dispatch", "rw-cli-ok", "--spec-file", str(self.spec_file), "--base-sha", tip_ok_cli)
        self.assertEqual(d2_ok, 0, r2_ok)
        self.assertEqual(r2_ok[0]["rules_digest"], rule_bundle.rules_digest(self.repo_dir))
        last_call = _parse_fake_log(self.fake_log)[-1]["argv"]
        self.assertEqual(last_call[last_call.index("--base") + 1], tip_ok_cli)

    def test_same_attempt_remote_pre_submit_failure_reroutes_to_local_without_spec_collision(self) -> None:
        self._prepare_remote_routed_node(item_ref="impl-reroute")

        # First lane (codex-vm) writes its spec file and fails before submit (proven pre-launch exit 9 + absent ref).
        def remote_pre_fail(argv, **kwargs):
            if argv and argv[0] == "ssh":
                return self._preflight_ok_result()
            if "ls-remote" in argv:
                return 0, "", ""
            return 9, "", "proven pre-launch rejection"

        code1, rows1, _ = self.invoke(
            "dispatch", "impl-reroute", "--spec-file", str(self.spec_file), runner=remote_pre_fail
        )
        self.assertEqual((code1, rows1[0]["status"], rows1[0]["failure_class"]), (1, "before_submit_point", "pre_submit_failure"))
        remote_spec = rows1[0]["spec_file"]
        self.assertIsNotNone(remote_spec)
        self.assertTrue(Path(remote_spec).is_file())
        self.assertTrue(remote_spec.endswith("attempt-1-codex-vm.spec.txt"))

        # Engine reroutes within the SAME attempt (attempt=1, fence=1) to local_orca_worker.
        rcode, rrows, _ = self.route_node("impl-reroute")
        self.assertEqual((rcode, rrows[0]["decision"]["lane_id"], rrows[0]["decision"]["placement"]), (0, "local_orca_worker", "local"))

        # Second lane launches without spec_file_already_exists collision and writes its own lane-scoped spec file.
        local_runner, local_calls = self.make_runner()
        code2, rows2, _ = self.invoke(
            "dispatch", "impl-reroute", "--spec-file", str(self.spec_file), runner=local_runner
        )
        self.assertEqual(code2, 0, rows2)
        self.assertTrue(rows2[0]["dispatched"])
        self.assertEqual((rows2[0]["status"], rows2[0]["lane"], rows2[0]["attempt_id"]), ("submitted", "local_orca_worker", 1))
        local_spec = rows2[0]["spec_file"]
        self.assertIsNotNone(local_spec)
        self.assertTrue(Path(local_spec).is_file())
        self.assertTrue(local_spec.endswith("attempt-1-local_orca_worker.spec.txt"))
        self.assertNotEqual(local_spec, remote_spec)
        ws_calls = [c for c, _ in local_calls if c[:3] == ["orca", "orchestration", "worker-start"]]
        self.assertEqual(len(ws_calls), 1)
        self.assertEqual(ws_calls[0][ws_calls[0].index("--spec-file") + 1], local_spec)

    def test_remote_preflight_hashes_base_commit_agents_md_readonly_with_injectable_runner(self) -> None:
        from workro import rule_bundle

        # Build a repo with three commits:
        #   sha_no_agents: no AGENTS.md at all
        #   sha_old_rules: older AGENTS.md (on-disk HEAD of the stale/behind worktree)
        #   sha_new_rules: newer AGENTS.md (the dispatch base)
        wt = self.root / "base-preflight-wt"
        wt.mkdir()
        self.git(wt, "init")
        (wt / "src").mkdir()
        (wt / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "init without agents")
        sha_no_agents = self.git(wt, "rev-parse", "HEAD")

        old_rules = b"# Old remote worktree rules\n"
        (wt / "AGENTS.md").write_bytes(old_rules)
        self.git(wt, "add", "AGENTS.md")
        self.git(wt, "commit", "-m", "old rules")
        sha_old_rules = self.git(wt, "rev-parse", "HEAD")

        new_rules = b"# New dispatch base rules\nFollow base commit.\n"
        (wt / "AGENTS.md").write_bytes(new_rules)
        self.git(wt, "add", "AGENTS.md")
        self.git(wt, "commit", "-m", "new rules")
        sha_new_rules = self.git(wt, "rev-parse", "HEAD")
        new_digest = rule_bundle.verify_rules_bytes(new_rules)[0]
        old_digest = rule_bundle.verify_rules_bytes(old_rules)[0]
        assert new_digest is not None and old_digest is not None and new_digest != old_digest

        # Also create a worktree that is behind (missing sha_new_rules completely),
        # even though its on-disk AGENTS.md matches new_rules!
        stale_wt = self.root / "stale-remote-wt"
        subprocess.run(["git", "clone", "-q", str(wt), str(stale_wt)], check=True)
        self.git(stale_wt, "checkout", "-q", sha_old_rules)
        # Prune sha_new_rules from stale_wt so it genuinely does not exist in stale_wt's object store.
        self.git(stale_wt, "branch", "-D", self.git(wt, "rev-parse", "--abbrev-ref", "HEAD"))
        self.git(stale_wt, "remote", "remove", "origin")
        self.git(stale_wt, "reflog", "expire", "--expire=now", "--all")
        self.git(stale_wt, "gc", "--prune=now", "-q")
        (stale_wt / "AGENTS.md").write_bytes(new_rules)
        chk_absent = subprocess.run(
            ["git", "-C", str(stale_wt), "cat-file", "-e", f"{sha_new_rules}^{{commit}}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        self.assertNotEqual(chk_absent.returncode, 0)

        calls: List[List[str]] = []

        def shell_runner(argv, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            if argv[0] == "ssh":
                cmd = argv[-1]
            elif argv[:2] == ["sh", "-c"]:
                cmd = argv[2]
            else:
                # Fake dispatch script invocation for execute_remote end-to-end check.
                return exec_local.CommandResult(0, "terminal=term_pref_1 branch=workro/t-pref\n", "")
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
            return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)

        cfg_wt = {"worktree": f"id:wt-1::{wt}", "host": "synth-remote-host"}
        cfg_stale = {"worktree": f"id:wt-1::{stale_wt}", "host": "synth-remote-host"}

        # 1. Base present and matching digest passes (and shell uses git cat-file -e + git show).
        calls.clear()
        dig, err = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=new_digest, base=sha_new_rules
        )
        self.assertEqual((dig, err), (new_digest, None))
        self.assertEqual(len(calls), 1)
        self.assertIn(f"git cat-file -e '{sha_new_rules}^{{commit}}'", calls[0][-1])
        self.assertIn(f"git show {sha_new_rules}:AGENTS.md", calls[0][-1])

        # 2. Base absent -> remote_worktree_stale, read-only (no fetch/checkout/writes in stale_wt).
        calls.clear()
        head_before = self.git(stale_wt, "rev-parse", "HEAD")
        status_before = self.git(stale_wt, "status", "--porcelain")
        dig_s, err_s = remote_dispatch._check_remote_worktree(
            cfg_stale, 10.0, shell_runner, expected_digest=new_digest, base=sha_new_rules
        )
        self.assertEqual((dig_s, err_s), (None, rule_bundle.REMOTE_WORKTREE_STALE_REASON))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.git(stale_wt, "rev-parse", "HEAD"), head_before)
        self.assertEqual(self.git(stale_wt, "status", "--porcelain"), status_before)
        self.assertEqual((stale_wt / "AGENTS.md").read_bytes(), new_rules)

        # 3. AGENTS.md absent at base -> rules_file_unreadable (even though on-disk AGENTS.md exists and matches).
        calls.clear()
        self.assertTrue((wt / "AGENTS.md").is_file())
        dig_m, err_m = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=new_digest, base=sha_no_agents
        )
        self.assertEqual((dig_m, err_m), (None, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(len(calls), 1)

        # 4. On-disk AGENTS.md differs from base (checked out at old commit, and even deleted on disk),
        #    but base commit matches -> passes!
        self.git(wt, "checkout", "-q", sha_old_rules)
        self.assertEqual((wt / "AGENTS.md").read_bytes(), old_rules)
        calls.clear()
        dig_d, err_d = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=new_digest, base=sha_new_rules
        )
        self.assertEqual((dig_d, err_d), (new_digest, None))
        self.assertEqual(len(calls), 1)

        (wt / "AGENTS.md").unlink()
        calls.clear()
        dig_u, err_u = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=new_digest, base=sha_new_rules
        )
        self.assertEqual((dig_u, err_u), (new_digest, None))
        self.assertEqual(len(calls), 1)

        # Non-40-hex base keeps on-disk behaviour (with on-disk AGENTS.md missing -> rules_file_unreadable;
        # restored to old_rules -> matches old_digest without interpolating base into the shell).
        calls.clear()
        dig_ref_miss, err_ref_miss = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=old_digest, base="origin/main"
        )
        self.assertEqual((dig_ref_miss, err_ref_miss), (None, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("origin/main", calls[0][-1])
        self.assertIn("[ -f AGENTS.md ]", calls[0][-1])

        (wt / "AGENTS.md").write_bytes(old_rules)
        calls.clear()
        dig_ref_ok, err_ref_ok = remote_dispatch._check_remote_worktree(
            cfg_wt, 10.0, shell_runner, expected_digest=old_digest, base="origin/main"
        )
        self.assertEqual((dig_ref_ok, err_ref_ok), (old_digest, None))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("origin/main", calls[0][-1])

        # 5. Invalid SHA / injection payloads never reach the shell (zero runner invocations).
        for bad_base in (
            f"{sha_new_rules}; echo pwned",
            f"{sha_new_rules};id",
            f"{sha_new_rules}\n",
            "deadbeef; id",
            "$(whoami)",
            "`id`",
            "-flag",
            "../main",
            "",
        ):
            with self.subTest(bad_base=bad_base):
                calls.clear()
                dig_bad, err_bad = remote_dispatch._check_remote_worktree(
                    cfg_wt, 10.0, shell_runner, expected_digest=new_digest, base=bad_base
                )
                self.assertEqual((dig_bad, err_bad), (None, "invalid_remote_base"))
                self.assertEqual(calls, [])

        # End-to-end execute_remote with injectable runner:
        # (a) stale worktree behind dispatch base rejects as remote_worktree_stale with zero launches;
        # (b) worktree with base commit in object store but different on-disk AGENTS.md submits cleanly.
        self._configure_remote_env(worktree=f"id:wt-1::{stale_wt}")
        ledger_e2e = Ledger(str(self.root / "state_preflight_e2e"))
        rec_e2e = exec_local.validate_dispatch(
            {
                "node_id": "n-pref", "task_id": "t-pref", "attempt_id": 1,
                "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": sha_new_rules,
                "owned_files": ["src/app.py"], "spec_text": "Update app", "node_type": "implement",
                "family": "openai", "fence": 1, "rules_digest": new_digest,
            },
            config_dir=self.config_dir,
        )
        calls.clear()
        res_stale = remote_dispatch.execute_remote(
            rec_e2e, placement="vm_pro", ledger=ledger_e2e,
            handover={"node": "n-pref", "data_level": "normal"},
            config_dir=self.config_dir, runner=shell_runner, now=1700001200.0,
        )
        self.assertEqual(
            (res_stale.status, res_stale.submitted, res_stale.reason),
            ("rejected", False, rule_bundle.REMOTE_WORKTREE_STALE_REASON),
        )
        self.assertEqual(len(calls), 1)  # Only preflight ran; launch script never ran.
        self.assertEqual(ledger_e2e.read_events(), [])

        self._configure_remote_env(worktree=f"id:wt-1::{wt}")
        calls.clear()
        res_ok = remote_dispatch.execute_remote(
            rec_e2e, placement="vm_pro", ledger=ledger_e2e,
            handover={"node": "n-pref", "data_level": "normal"},
            config_dir=self.config_dir, runner=shell_runner, now=1700001210.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.rules_digest), ("submitted", True, new_digest))
        self.assertEqual(len(calls), 2)  # Preflight + dispatch script.

    def test_remote_rework_preflight_is_structural_only_and_relies_on_origin_rules_check(self) -> None:
        from workro import rule_bundle

        local_digest = rule_bundle.rules_digest(self.repo_dir)
        bare = self.root / "rework_origin_rules.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }

        def _push_rework(branch: str, *, agents_bytes: Optional[bytes], change: str) -> str:
            work = self.root / f"rw-orig-{branch.replace('/', '_')}"
            subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=git_env, check=True)
            subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=git_env, check=True)
            (work / "src" / "app.py").write_text(change, encoding="utf-8")
            if agents_bytes is None:
                (work / "AGENTS.md").unlink()
            else:
                (work / "AGENTS.md").write_bytes(agents_bytes)
            subprocess.run(["git", "-C", str(work), "add", "-A"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"commit {branch}"], env=git_env, check=True)
            sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=git_env, text=True).strip()
            subprocess.run(["git", "-C", str(work), "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=git_env, check=True)
            return sha

        orig_agents = (self.repo_dir / "AGENTS.md").read_bytes()
        sha_ok = _push_rework("workro/rw-ok", agents_bytes=orig_agents, change="v = 10\n")
        sha_div = _push_rework("workro/rw-div", agents_bytes=b"# Divergent rework rules\n", change="v = 11\n")
        sha_miss = _push_rework("workro/rw-miss", agents_bytes=None, change="v = 12\n")

        calls: List[List[str]] = []

        def shell_runner(argv, cwd=None, env=None, timeout=None):
            calls.append(list(argv))
            if argv[0] == "ssh":
                cmd = argv[-1]
            elif argv[:2] == ["sh", "-c"]:
                cmd = argv[2]
            else:
                task_arg = argv[argv.index("--task") + 1]
                return exec_local.CommandResult(0, f"terminal=term_rw_ok branch=workro/{task_arg}\n", "")
            proc = subprocess.run(
                ["/bin/sh", "-c", cmd],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
            return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)

        # 1. On rework with valid origin rework sha, _check_remote_worktree runs ONLY structural checks
        #    (no AGENTS.md hashing) — even when remote worktree's on-disk AGENTS.md is missing/divergent
        #    and rework sha is not in the remote worktree.
        rw_wt = self.root / "rw-remote-wt"
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(rw_wt)], env=git_env, check=True)
        (rw_wt / "AGENTS.md").unlink()
        self._configure_remote_env(push_url=bare.as_uri(), worktree=f"id:wt-1::{rw_wt}")
        ok_ledger = Ledger(str(self.root / "state_rw_struct_ok"))
        ok_ledger.append({
            "type": "submit", "node": "rw-ok", "graph": "rw-ok", "feature": "rw-ok",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/rw-ok",
            "sample_ref": "term_1", "state": "submitted", "status": "submitted",
            "rules_digest": local_digest, "timestamp": 1700001300.0,
        })
        ok_ledger.append({
            "type": "receipt", "node": "rw-ok", "graph": "rw-ok", "feature": "rw-ok",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/rw-ok",
            "sample_ref": "term_1", "state": "completed", "status": "completed",
            "commit": sha_ok, "exit_code": 0, "rules_digest": local_digest, "timestamp": 1700001302.0,
        })
        ok_ledger.append({
            "type": "reject", "node": "rw-ok", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": sha_ok, "timestamp": 1700001305.0,
        })
        rec_ok = exec_local.validate_dispatch(
            {
                "node_id": "rw-ok", "task_id": "rw-ok", "attempt_id": 2,
                "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": sha_ok,
                "owned_files": ["src/app.py"], "spec_text": "Rework app", "node_type": "implement",
                "family": "openai", "fence": 2,
            },
            config_dir=self.config_dir,
        )
        calls.clear()
        res_ok = remote_dispatch.execute_remote(
            rec_ok, placement="vm_pro", ledger=ok_ledger,
            handover={"node": "rw-ok", "data_level": "normal"},
            config_dir=self.config_dir, runner=shell_runner, now=1700001310.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.rules_digest), ("submitted", True, local_digest))
        self.assertEqual(len(calls), 2)
        preflight_cmd = calls[0][-1]
        self.assertIn("cd -P ", preflight_cmd)
        self.assertIn("git rev-parse --show-toplevel", preflight_cmd)
        self.assertNotIn("AGENTS.md", preflight_cmd)
        self.assertNotIn("sha256sum", preflight_cmd)
        self.assertNotIn("shasum", preflight_cmd)
        self.assertNotIn("rules_digest", preflight_cmd)

        # Structural check still fails closed when the remote worktree is not a git toplevel.
        non_git = self.root / "rw-not-git"
        non_git.mkdir()
        self._configure_remote_env(push_url=bare.as_uri(), worktree=f"id:wt-1::{non_git}")
        ng_ledger = Ledger(str(self.root / "state_rw_not_git"))
        ng_ledger.append({
            "type": "reject", "node": "rw-ok", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": sha_ok, "timestamp": 1700001312.0,
        })
        calls.clear()
        res_ng = remote_dispatch.execute_remote(
            rec_ok, placement="vm_pro", ledger=ng_ledger,
            handover={"node": "rw-ok", "data_level": "normal"},
            config_dir=self.config_dir, runner=shell_runner, now=1700001315.0,
        )
        self.assertEqual((res_ng.status, res_ng.submitted, res_ng.reason), ("rejected", False, "remote_worktree_not_git"))
        self.assertEqual(len(calls), 1)

        # 2. Matching on-disk AGENTS.md bytes in remote worktree CANNOT mask a failing rework digest
        #    (divergent rework sha -> rules_digest_mismatch; missing AGENTS.md at rework sha -> rules_file_unreadable),
        #    and fails via _verify_remote_rework_rules_digest before preflight even runs.
        (rw_wt / "AGENTS.md").write_bytes(orig_agents)
        self._configure_remote_env(push_url=bare.as_uri(), worktree=f"id:wt-1::{rw_wt}")
        for case, node_id, bad_sha, disp_digest, expected_reason in (
            ("divergent_via_prior_ledger_digest", "rw-div-prior", sha_div, None, rule_bundle.RULES_MISMATCH_REASON),
            ("divergent_via_explicit_digest", "rw-div-exp", sha_div, local_digest, rule_bundle.RULES_MISMATCH_REASON),
            ("missing_agents_at_rework_sha", "rw-miss-orig", sha_miss, None, rule_bundle.RULES_UNREADABLE_REASON),
        ):
            with self.subTest(case=case):
                bad_ledger = Ledger(str(self.root / f"state_{case}"))
                bad_ledger.append({
                    "type": "submit", "node": node_id, "graph": node_id, "feature": node_id,
                    "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
                    "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                    "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": f"workro/{node_id}",
                    "sample_ref": "term_1", "state": "submitted", "status": "submitted",
                    "rules_digest": local_digest, "timestamp": 1700001320.0,
                })
                bad_ledger.append({
                    "type": "receipt", "node": node_id, "graph": node_id, "feature": node_id,
                    "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
                    "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                    "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": f"workro/{node_id}",
                    "sample_ref": "term_1", "state": "completed", "status": "completed",
                    "commit": bad_sha, "exit_code": 0, "rules_digest": local_digest, "timestamp": 1700001322.0,
                })
                bad_ledger.append({
                    "type": "reject", "node": node_id, "attempt": 1, "fence": 1,
                    "reason": "review_rework", "commit": bad_sha, "timestamp": 1700001325.0,
                })
                before_events = bad_ledger.read_events()
                rec_payload = {
                    "node_id": node_id, "task_id": node_id, "attempt_id": 2,
                    "lane": "codex-vm", "agent": "codex", "model": "gpt-5.4", "effort": "high",
                    "account_handle": "acct-a1", "target_repo_key": self.REPO, "base_sha": bad_sha,
                    "owned_files": ["src/app.py"], "spec_text": "Rework app", "node_type": "implement",
                    "family": "openai", "fence": 2,
                }
                if disp_digest is not None:
                    rec_payload["rules_digest"] = disp_digest
                rec_bad = exec_local.validate_dispatch(rec_payload, config_dir=self.config_dir)
                calls.clear()
                res_bad = remote_dispatch.execute_remote(
                    rec_bad, placement="vm_pro", ledger=bad_ledger,
                    handover={"node": node_id, "data_level": "normal"},
                    config_dir=self.config_dir, runner=shell_runner, now=1700001330.0,
                )
                self.assertEqual((res_bad.status, res_bad.submitted, res_bad.reason), ("rejected", False, expected_reason))
                self.assertEqual(calls, [])
                self.assertEqual(bad_ledger.read_events(), before_events)

    def test_issue41_remote_dispatch_validates_qualified_launch_model_with_lane(self) -> None:
        self._configure_remote_env()
        cfg_doc = json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))
        cfg_doc["gateway_prefix"] = "acme-gw"
        (self.config_dir / "config.json").write_text(json.dumps(cfg_doc), encoding="utf-8")
        (self.config_dir / "keyallow-map.json").write_text(
            json.dumps({"lanes": {"codex": "codex", "agy": "agy-cli"}}),
            encoding="utf-8",
        )
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "untyped-vm",
            "placement": "vm_pro", "priority": 1, "key": "direct", "status": "live",
            "entry": "scripts/cloud/agy-dispatch.sh",
            "submit_point": "remote_dispatch_invoked",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture probe", "source": "plan §7",
        })
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        from workro import rule_bundle
        local_digest = rule_bundle.rules_digest(self.repo_dir)
        valid_qualified = "acme-gw/codex/gpt-5.4-high"
        rec_ok = exec_local.DispatchRecord(
            node_id="n-i41-ok", task_id="t-i41-ok", attempt_id=1,
            lane="codex-vm", agent="codex", model="gpt-5.4", effort="high",
            account_handle="acct-a1", target_repo_key=self.REPO, base_sha=self.base_sha,
            owned_files=("src/app.py",), spec_text="Qualified remote test",
            node_type="implement", family="openai", fence=1,
            launch_model=valid_qualified, rules_digest=local_digest,
        )
        calls: List[List[str]] = []

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            if argv and argv[0] == "ssh":
                return self._preflight_ok_result()
            task_val = argv[argv.index("--task") + 1]
            return exec_local.CommandResult(0, f"terminal=term-i41 branch=workro/{task_val}\n", "")

        ledger_ok = Ledger(str(self.root / "state-i41-ok"))
        res_ok = remote_dispatch.execute_remote(
            rec_ok, placement="vm_pro", ledger=ledger_ok,
            handover={"node": "n-i41-ok", "data_level": "normal"},
            config_dir=self.config_dir, runner=fake_runner, now=1700001400.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted), ("submitted", True), res_ok.reason)
        dispatch_argv = next(cmd for cmd in calls if cmd[0] == str(FAKE_SCRIPT))
        self.assertEqual(dispatch_argv[dispatch_argv.index("--model") + 1], valid_qualified)
        submit_ev = next(e for e in ledger_ok.read_events() if e["type"] == "submit")
        self.assertEqual(submit_ev["launch_model"], valid_qualified)

        # Mismatched provider and undeclared lane both fail closed with zero runner calls and zero ledger writes.
        for label, bad_rec in (
            ("wrong_provider", dataclasses.replace(rec_ok, node_id="n-i41-bad-prov", launch_model="acme-gw/agy-cli/gpt-5.4-high")),
            ("undeclared_lane", dataclasses.replace(rec_ok, node_id="n-i41-untyped", lane="untyped-vm")),
        ):
            with self.subTest(case=label):
                calls.clear()
                ledger_bad = Ledger(str(self.root / f"state-i41-{label}"))
                res_bad = remote_dispatch.execute_remote(
                    bad_rec, placement="vm_pro", ledger=ledger_bad,
                    handover={"node": bad_rec.node_id, "data_level": "normal"},
                    config_dir=self.config_dir, runner=fake_runner, now=1700001410.0,
                )
                self.assertEqual((res_bad.status, res_bad.submitted, res_bad.reason), ("rejected", False, "invalid_launch_model"))
                self.assertEqual(calls, [])
                self.assertEqual(ledger_bad.read_events(), [])


class RemoteAOrcaDispatchTests(CliFlowMixin, unittest.TestCase):
    """Tests for remote-a Codex/Grok dispatch, poll, collect, and release via Orca CLI."""

    def setUp(self) -> None:
        super().setUp()
        self.bare_remote = self.root / "remote-origin.git"
        subprocess.run(
            ["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare_remote)],
            check=True,
        )
        self.worker_email = mail_address("workro-bot", "example.invalid")
        self._write_orca_local_exec()

    def _set_repo_policy(self, *, local_only: bool = False, repo_class: str = "normal") -> None:
        entry = {"local_only": local_only, "repo_class": repo_class}
        legacy = {"repos": {self.REPO: dict(entry)}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: dict(entry)}, legacy)),
            encoding="utf-8",
        )

    def _write_orca_local_exec(
        self,
        *,
        orca_overrides: Optional[Dict[str, Any]] = None,
        include_orca: bool = True,
        include_agy_rd: bool = False,
        push_url: Optional[str] = None,
        push_credential: Optional[Dict[str, Any]] = None,
        lanes: Optional[Dict[str, Any]] = None,
    ) -> None:
        orca_block: Dict[str, Any] = {
            "enabled": True,
            "command": "orca",
            "environment": "remote-a-env",
            "repo_selectors": {self.REPO: "id:proj-remote-a"},
            "agents": ["codex", "grok"],
            "worker_identity": {"name": "Workro Bot", "email": self.worker_email},
            "poll_interval_s": 5,
            "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
        }
        if orca_overrides:
            for k, v in orca_overrides.items():
                if v is None and k == "enabled":
                    orca_block.pop("enabled", None)
                else:
                    orca_block[k] = v
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: push_url or self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        if include_orca:
            local_exec["orca"] = orca_block
        if push_credential is not None:
            local_exec["push_credential"] = push_credential
        if include_agy_rd:
            local_exec["remote_dispatch"] = {
                "script": str(FAKE_SCRIPT),
                "host": "synth-remote-host",
                "worktree": f"id:wt-1::{self.repo_dir}",
                "where": "local",
                "wait_timeout_s": 5400,
            }
        self.write_operator_configs(lanes=lanes, local_exec=local_exec)
        self._set_repo_policy(local_only=False, repo_class="normal")

    def _make_record(self, *, agent: str = "codex", model: str = "gpt-5.4", family: str = "openai",
                     node_id: str = "impl-orca-1", task_id: str = "task-orca-1", attempt_id: int = 1,
                     rules_digest: Optional[str] = None) -> exec_local.DispatchRecord:
        from workro import rule_bundle
        return exec_local.DispatchRecord(
            node_id=node_id,
            task_id=task_id,
            attempt_id=attempt_id,
            lane=f"{agent}-remote",
            agent=agent,
            model=model,
            effort="high",
            account_handle="acct-a1",
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded spec for remote-a Orca worker",
            node_type="implement",
            family=family,
            fence=1,
            rules_digest=rules_digest if rules_digest is not None else rule_bundle.rules_digest(self.repo_dir),
        )

    def _push_branch_commit(self, branch: str) -> str:
        work = self.root / f"push-work-{branch.replace('/', '_')}"
        subprocess.run(["git", "clone", "-q", str(self.bare_remote), str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Workro Bot"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "workro@localhost"], check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], check=True)
        (work / "src").mkdir(exist_ok=True)
        (work / "src" / "app.py").write_text("print('pushed')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "src/app.py"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "remote push"], check=True)
        sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], check=True)
        return sha

    def test_submit_success_stores_handle_ledger_and_spec_for_codex_and_grok(self) -> None:
        for idx, (agent, family, model, did) in enumerate((
            ("codex", "openai", "gpt-5.4", "ctx_codex001"),
            ("grok", "xai", "grok-4", "ctx_grok002"),
        ), start=1):
            with self.subTest(agent=agent):
                state_dir = self.root / f"state-sub-{idx}"
                ledger = Ledger(str(state_dir))
                calls: List[List[str]] = []

                def fake_runner(argv, **kwargs):
                    calls.append(list(argv))
                    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did}}), "")

                rec = self._make_record(agent=agent, family=family, model=model, node_id=f"n-{agent}", task_id=f"t-{agent}")
                res = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=fake_runner, now=1700000000.0
                )
                self.assertEqual((res.status, res.submitted, res.dispatch_id, res.branch), ("submitted", True, did, f"workro/t-{agent}"))
                self.assertEqual(len(calls), 1)
                argv = calls[0]
                self.assertEqual(argv[:5], ["orca", "orchestration", "worker-start", "--on", "remote-a-env"])
                self.assertEqual(argv[argv.index("--worktree") + 1], "new-child")
                self.assertEqual(argv[argv.index("--repo") + 1], "id:proj-remote-a")
                self.assertEqual(argv[argv.index("--agent") + 1], agent)
                self.assertEqual(argv[argv.index("--model") + 1], model)
                self.assertEqual(argv[argv.index("--task-title") + 1], f"workro:t-{agent}:n-{agent}:a1")
                self.assertIn("--json", argv)
                spec_path = Path(argv[argv.index("--spec-file") + 1])
                spec_text = spec_path.read_text(encoding="utf-8")
                self.assertIn("Workro Bot", spec_text)
                self.assertIn(self.worker_email, spec_text)
                self.assertIn(f"workro/t-{agent}", spec_text)
                self.assertIn("origin", spec_text)
                self.assertIn("pushed_sha", spec_text)

                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertEqual([e["type"] for e in events], ["claim", "submit"])
                sub_ev = events[1]
                self.assertEqual((sub_ev["sample_ref"], sub_ev["branch"], sub_ev["placement"]), (did, f"workro/t-{agent}", "remote-a"))
                self.assertEqual(sub_ev["reason"], "orca_env:remote-a-env;attempt_task=0")
                raw_ledger = Path(ledger.path).read_text(encoding="utf-8")
                self.assertNotIn(self.worker_email, raw_ledger)

                loaded, pl, err = remote_dispatch.load_submitted_remote_execution(events, f"n-{agent}")
                self.assertIsNone(err)
                self.assertEqual(pl, "remote-a")
                assert loaded is not None
                self.assertEqual((loaded.dispatch_id, loaded.agent, loaded.branch), (did, agent, f"workro/t-{agent}"))

    def test_submit_error_returns_rejected_and_clears_write_ahead(self) -> None:
        ledger = Ledger(str(self.root / "state-rej"))
        calls: List[List[str]] = []

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            return exec_local.CommandResult(1, json.dumps({"ok": False, "error": "repo_not_found"}), "")

        rec = self._make_record()
        res = remote_dispatch.execute_remote(
            rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=fake_runner, now=1700000000.0
        )
        self.assertEqual((res.status, res.submitted, res.slot_kept), ("rejected", False, False))
        self.assertEqual(res.reason, "orca_submit_rejected:repo_not_found")
        self.assertEqual(len(calls), 1)
        events = ledger.read_events()
        self.assertEqual([e["type"] for e in events], ["claim", "receipt"])
        self.assertEqual((events[1]["state"], events[1]["status"]), ("before_submit_point", "submit_not_started"))

    def test_unknown_submit_is_terminal_failure_records_env_and_dispatch_id_and_releases_slot(self) -> None:
        from workro import dispatch as workro_dispatch

        self.assertFalse(hasattr(remote_dispatch, "reconcile_remote"))
        self.assertFalse(hasattr(remote_dispatch, "load_unknown_remote_execution"))

        cases = (
            ("timeout", lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, kw.get("timeout", 1))), None),
            ("sigkill", lambda argv, **kw: exec_local.CommandResult(-9, "", ""), None),
            ("crash_with_seen_did", lambda argv, **kw: exec_local.CommandResult(1, "", "created dispatchId=ctx_seen99 before crash"), "ctx_seen99"),
        )
        for label, fail_runner, expected_did in cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-unk-{label}"))
                rec = self._make_record(node_id=f"n-{label}", task_id=f"t-{label}")
                start_calls: List[List[str]] = []

                def counting_runner(argv, **kwargs):
                    start_calls.append(list(argv))
                    return fail_runner(argv, **kwargs)

                res1 = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=counting_runner, now=1700000000.0
                )
                self.assertEqual(
                    (res1.status, res1.submitted, res1.slot_kept, res1.reason, res1.dispatch_id),
                    ("failed", False, False, "orca_submit_unknown", expected_did),
                )
                self.assertEqual(len(start_calls), 1)

                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertFalse(any(e["type"] in ("submit", "unknown_submitted") for e in events))
                failed_receipt = next(e for e in events if e["type"] == "receipt" and e.get("status") == "failed")
                rel_ev = next(e for e in events if e["type"] == "release")
                self.assertEqual(failed_receipt["reason"], "orca_submit_unknown:env=remote-a-env")
                self.assertEqual(rel_ev["status"], "attempt_failed")
                self.assertEqual(rel_ev["reason"], "orca_submit_unknown:env=remote-a-env")
                self.assertEqual(failed_receipt.get("sample_ref"), expected_did)
                self.assertEqual(rel_ev.get("sample_ref"), expected_did)

                # Slot and write-ahead are released through normal terminal-failure accounting.
                self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events), {})
                self.assertFalse(workro_dispatch.unresolved_write_ahead(events, rec.node_id))

                # Second execute_remote for the SAME attempt (same lane OR another lane) MUST refuse with zero worker-start calls.
                res2 = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=counting_runner, now=1700000010.0
                )
                self.assertEqual((res2.status, res2.submitted, res2.reason), ("rejected", False, "orca_submit_unknown"))
                rec_grok = self._make_record(agent="grok", family="xai", model="grok-4", node_id=rec.node_id, task_id=rec.task_id)
                res3 = remote_dispatch.execute_remote(
                    rec_grok, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=counting_runner, now=1700000020.0
                )
                self.assertEqual((res3.status, res3.submitted, res3.reason), ("rejected", False, "orca_submit_unknown"))
                self.assertEqual(len(start_calls), 1)

    def test_collect_uses_ls_remote_not_last_report_and_releases_once(self) -> None:
        ledger = Ledger(str(self.root / "state-collect-ok"))
        rec = self._make_record(node_id="n-col", task_id="t-col")
        real_sha = self._push_branch_commit("workro/t-col")
        bogus_sha = "f" * 40

        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_col001"}}), ""),
            now=1700000000.0,
        )
        self.assertEqual(sub.status, "submitted")

        calls: List[List[str]] = []
        poll_responses = [
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_col001", "state": "running", "waitingOnHuman": False}}),
            json.dumps({
                "ok": True,
                "result": {"dispatchId": "ctx_col001", "state": "succeeded", "waitingOnHuman": False, "lastReport": f"pushed_sha: {bogus_sha}"},
            }),
        ]
        clock_val = [100.0]

        def collect_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(0, poll_responses.pop(0), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub,
            ledger=ledger,
            placement="remote-a",
            config_dir=self.config_dir,
            runner=collect_runner,
            now=1700000050.0,
            sleep=lambda s: clock_val.__setitem__(0, clock_val[0] + s),
            monotonic=lambda: clock_val[0],
        )
        self.assertEqual((cres.outcome, cres.terminal, cres.commit, cres.exit_code), ("pushed", "ctx_col001", real_sha, 0))
        self.assertNotEqual(cres.commit, bogus_sha)
        self.assertEqual([c[2] for c in calls], ["worker-show", "worker-show", "worker-release"])
        for c in calls:
            self.assertIn("--environment", c)
            self.assertEqual(c[c.index("--environment") + 1], "remote-a-env")
            self.assertNotIn("--on", c)
        events = ledger.read_events()
        self.assertEqual([e["type"] for e in events[-2:]], ["receipt", "worker_release"])
        self.assertEqual(events[-2]["commit"], real_sha)
        self.assertEqual(events[-1]["status"], "released")

    def test_collect_fails_when_ls_remote_missing_even_if_last_report_has_sha(self) -> None:
        ledger = Ledger(str(self.root / "state-collect-nobase"))
        rec = self._make_record(node_id="n-miss", task_id="t-miss")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_miss01"}}), ""),
            now=1700000000.0,
        )
        calls: List[List[str]] = []

        def collect_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_miss01", "state": "succeeded", "lastReport": "pushed_sha: " + ("b" * 40)}}),
                    "",
                )
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=collect_runner, now=1700000050.0
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("failed", None, "collect_remote_commit_not_found"))
        # Finding 7: unsuccessful SHA collection MUST NOT release the worker.
        self.assertEqual([c[2] for c in calls], ["worker-show"])

    def test_collect_poll_states_failed_waiting_unknown_and_deadline(self) -> None:
        cases = [
            ("failed", {"ok": True, "result": {"dispatchId": "ctx_poll01", "state": "failed"}}, "failed", 1, True),
            ("cancelled", {"ok": True, "result": {"dispatchId": "ctx_poll01", "state": "cancelled"}}, "failed", 1, True),
            ("abandoned", {"ok": True, "result": {"dispatchId": "ctx_poll01", "state": "abandoned"}}, "failed", 1, True),
            ("waiting", {"ok": True, "result": {"dispatchId": "ctx_poll01", "state": "running", "waitingOnHuman": True}}, "needs_human", 20, False),
            ("unknown", None, "failed", 0, False),
        ]
        for label, payload, exp_outcome, exp_rc, exp_release in cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-poll-{label}"))
                rec = self._make_record(node_id=f"n-{label}", task_id=f"t-{label}")
                sub = remote_dispatch.execute_remote(
                    rec,
                    placement="remote-a",
                    ledger=ledger,
                    config_dir=self.config_dir,
                    runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_poll01"}}), ""),
                    now=1700000000.0,
                )
                calls: List[List[str]] = []

                def poll_runner(argv, **kwargs):
                    calls.append(list(argv))
                    if "worker-show" in argv:
                        out = "{corrupt" if payload is None else json.dumps(payload)
                        return exec_local.CommandResult(0, out, "")
                    if "worker-release" in argv:
                        return exec_local.CommandResult(0, "", "")
                    raise AssertionError(f"unexpected argv: {argv}")

                cres = remote_dispatch.collect_remote(
                    sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=poll_runner, now=1700000010.0
                )
                self.assertEqual((cres.outcome, cres.exit_code), (exp_outcome, exp_rc))
                release_calls = [c for c in calls if "worker-release" in c]
                self.assertEqual(len(release_calls), 1 if exp_release else 0)

        # Deadline timeout stops bounded polling loop and does not release running worker.
        ledger = Ledger(str(self.root / "state-poll-deadline"))
        rec = self._make_record(node_id="n-dl", task_id="t-dl")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_dl01"}}), ""),
            now=1700000000.0,
        )
        now_m = [0.0]
        dl_calls: List[List[str]] = []

        def running_runner(argv, **kwargs):
            dl_calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_dl01", "state": "running", "waitingOnHuman": False}}), "")

        cres = remote_dispatch.collect_remote(
            sub,
            ledger=ledger,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=10.0,
            runner=running_runner,
            now=1700000010.0,
            sleep=lambda s: now_m.__setitem__(0, now_m[0] + s),
            monotonic=lambda: now_m[0],
        )
        self.assertEqual((cres.outcome, cres.reason), ("needs_human", "collect_timeout"))
        self.assertGreaterEqual(len(dl_calls), 2)
        self.assertFalse(any("worker-release" in c for c in dl_calls))

    def test_collect_release_best_effort_records_failure_without_losing_commit(self) -> None:
        ledger = Ledger(str(self.root / "state-rel-fail"))
        rec = self._make_record(node_id="n-rf", task_id="t-rf")
        real_sha = self._push_branch_commit("workro/t-rf")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_rf01"}}), ""),
            now=1700000000.0,
        )
        rel_count = [0]

        def runner(argv, **kwargs):
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_rf01", "state": "succeeded"}}), "")
            if "worker-release" in argv:
                rel_count[0] += 1
                return exec_local.CommandResult(1, "", "release failed")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=runner, now=1700000020.0
        )
        self.assertEqual((cres.outcome, cres.commit), ("pushed", real_sha))
        self.assertEqual(rel_count[0], 1)
        rel_ev = ledger.read_events()[-1]
        self.assertEqual((rel_ev["type"], rel_ev["status"]), ("worker_release", "release_failed"))

    def test_data_level_restricted_and_rules_mismatch_refused_and_agy_unchanged(self) -> None:
        ledger = Ledger(str(self.root / "state-guard"))
        calls: List[List[str]] = []

        def guard_runner(argv, **kwargs):
            calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_never"}}), "")

        for dl in ("phi", "local_only"):
            res = remote_dispatch.execute_remote(
                self._make_record(),
                placement="remote-a",
                ledger=ledger,
                handover={"data_level": dl},
                config_dir=self.config_dir,
                runner=guard_runner,
                now=1700000000.0,
            )
            self.assertEqual((res.status, res.reason), ("rejected", "data_level_local_only"))
            self.assertEqual(calls, [])
            self.assertEqual(ledger.read_events(), [])

        # Rules digest mismatch refuses before submit
        bad_rd_res = remote_dispatch.execute_remote(
            self._make_record(rules_digest="0" * 64),
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=guard_runner,
            now=1700000000.0,
        )
        self.assertEqual((bad_rd_res.status, bad_rd_res.reason), ("rejected", "rules_digest_mismatch"))
        self.assertEqual(calls, [])

        # Agy on remote-a still uses agy-dispatch.sh even when orca config is present
        self._write_orca_local_exec(include_agy_rd=True)
        agy_calls: List[List[str]] = []

        def agy_runner(argv, **kwargs):
            agy_calls.append(list(argv))
            if argv[0] == "ssh":
                from workro import rule_bundle
                return exec_local.CommandResult(0, f"rules_digest={rule_bundle.rules_digest(self.repo_dir)}\n", "")
            return exec_local.CommandResult(0, "terminal=term_agy_01 branch=workro/t-agy\n", "")

        agy_rec = self._make_record(agent="agy", family="google", model="gemini-2.5-pro", node_id="n-agy", task_id="t-agy")
        agy_res = remote_dispatch.execute_remote(
            agy_rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=agy_runner, now=1700000000.0
        )
        self.assertEqual((agy_res.status, agy_res.dispatch_id), ("submitted", "term_agy_01"))
        self.assertTrue(any(argv[0] == str(FAKE_SCRIPT) for argv in agy_calls))
        self.assertFalse(any("worker-start" in argv for argv in agy_calls))

    def test_finding2_repo_policy_rechecked_immediately_before_submit(self) -> None:
        ledger = Ledger(str(self.root / "state-f2-pol"))
        calls: List[List[str]] = []

        def never_runner(argv, **kwargs):
            calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_never"}}), "")

        # Policy changes to local_only=True after routing -> refuse before submit
        self._set_repo_policy(local_only=True, repo_class="normal")
        res_lo = remote_dispatch.execute_remote(
            self._make_record(node_id="n-pol1", task_id="t-pol1"),
            placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=never_runner, now=1700000000.0,
        )
        self.assertEqual((res_lo.status, res_lo.reason), ("rejected", "repo_policy_local_only"))
        self.assertEqual(calls, [])
        self.assertEqual(ledger.read_events(), [])

        # Policy changes to repo_class=phi -> refuse before submit
        self._set_repo_policy(local_only=False, repo_class="phi")
        res_phi = remote_dispatch.execute_remote(
            self._make_record(node_id="n-pol2", task_id="t-pol2"),
            placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=never_runner, now=1700000000.0,
        )
        self.assertEqual((res_phi.status, res_phi.reason), ("rejected", "repo_policy_local_only"))
        self.assertEqual(calls, [])

        # Missing repo-policy.json -> fail closed
        (self.config_dir / "repo-policy.json").unlink()
        res_miss = remote_dispatch.execute_remote(
            self._make_record(node_id="n-pol3", task_id="t-pol3"),
            placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=never_runner, now=1700000000.0,
        )
        self.assertEqual((res_miss.status, res_miss.reason), ("rejected", "repo_policy_local_only"))
        self.assertEqual(calls, [])

    def test_unknown_submit_cli_reconcile_stub_and_later_attempt_resume(self) -> None:
        from workro import cli as workro_cli, dispatch as workro_dispatch

        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-remote-2", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        self.intake_plan_claim(item_ref="impl-unk-1", owned_files=["src/app.py"])
        rcode, rrows, _ = self.route_node("impl-unk-1")
        self.assertEqual(rcode, 0, rrows)
        self.assertEqual((rrows[0]["decision"]["placement"], rrows[0]["decision"]["lane_id"]), ("remote-a", "codex-remote"))

        # 1. Dispatch times out -> terminal failure orca_submit_unknown, NOT unknown_submitted lock.
        def timeout_dispatch_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))

        dcode, drows, _ = self.invoke(
            "dispatch", "impl-unk-1", "--spec-file", str(self.spec_file), runner=timeout_dispatch_runner
        )
        self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["status"], drows[0]["reason"]), (1, False, "failed", "orca_submit_unknown"))
        self.assertNotEqual(drows[0].get("failure_class"), "pre_submit_failure")

        # 2. CLI reconcile stub stays as on main (not implemented).
        rec_code, rec_rows, rec_err = self.invoke("reconcile")
        self.assertEqual((rec_code, rec_rows[0]["error"]), (1, "not implemented"))
        self.assertIn("not implemented", rec_err)

        # 3. Slot released and scheduler returns node to idle so caps & later attempt resume work cleanly.
        events = Ledger(self.state).read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events), {})
        self.assertFalse(any(e["type"] in ("unknown_submitted", "dispatch_unknown") for e in events))
        self.assertFalse(any(e["type"] == "release" and e.get("status") == "released" for e in events))
        _, st_rows, _ = self.invoke("status")
        self.assertEqual(st_rows[0]["nodes"]["impl-unk-1"]["state"], "idle")
        self.assertFalse(st_rows[0]["nodes"]["impl-unk-1"]["unknown_submitted"])

        # 4. Attempt 1 cannot be dispatched again without a fresh claim; `workro next` claims attempt 2.
        dcode_dup, drows_dup, _ = self.invoke("dispatch", "impl-unk-1", "--spec-file", str(self.spec_file), runner=timeout_dispatch_runner)
        self.assertEqual((dcode_dup, drows_dup[0]["dispatched"], drows_dup[0]["reason"]), (1, False, "node_not_claimed"))

        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["attempt"]), (0, True, 2))
        rcode2, rrows2, _ = self.route_node("impl-unk-1")
        self.assertEqual(rcode2, 0, rrows2)
        self.assertEqual((rrows2[0]["decision"]["placement"], rrows2[0]["decision"]["lane_id"]), ("remote-a", "codex-remote-2"))

        def ok_dispatch_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            if "worker-start" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_att2ok"}}), ""
            raise AssertionError(f"unexpected argv: {argv}")

        dcode2, drows2, _ = self.invoke("dispatch", "impl-unk-1", "--spec-file", str(self.spec_file), runner=ok_dispatch_runner)
        self.assertEqual((dcode2, drows2[0]["dispatched"], drows2[0]["dispatch_id"], drows2[0]["attempt_id"]), (0, True, "ctx_att2ok", 2))

        real_sha = self._push_branch_commit("workro/impl-unk-1-attempt-2")

        def collect_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            if "worker-show" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_att2ok", "state": "succeeded", "waitingOnHuman": False}}), ""
            if "worker-release" in argv:
                return 0, json.dumps({"ok": True}), ""
            raise AssertionError(f"unexpected argv: {argv}")

        ccode, crows, _ = self.invoke("collect", "impl-unk-1", runner=collect_runner)
        self.assertEqual((ccode, crows[0]["collected"], crows[0]["commit"], crows[0]["terminal"]), (0, True, real_sha, "ctx_att2ok"))

        sched = workro_cli._scheduler_for(Ledger(self.state).read_events(), Ledger(self.state))
        snap = sched._replay_locked()
        self.assertEqual((snap["states"]["impl-unk-1"]["done"], snap["states"]["impl-unk-1"]["status"]), (True, "done"))
        self.assertEqual(snap["completed_receipts"]["impl-unk-1"]["commit"], real_sha)

    def test_finding5_waiting_on_human_is_non_terminal_and_resume_repolls(self) -> None:
        ledger = Ledger(str(self.root / "state-f5-wait"))
        rec = self._make_record(node_id="n-wait", task_id="t-wait")
        real_sha = self._push_branch_commit("workro/t-wait")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_wait01"}}), ""),
            now=1700000000.0,
        )
        calls1: List[List[str]] = []

        def wait_runner(argv, **kwargs):
            calls1.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_wait01", "state": "running", "waitingOnHuman": True}}),
                    "",
                )
            raise AssertionError(f"should not release while waitingOnHuman: {argv}")

        cres1 = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=wait_runner, now=1700000010.0
        )
        self.assertEqual((cres1.outcome, cres1.reason, cres1.exit_code), ("needs_human", "waiting_on_human", 20))
        self.assertEqual([c[2] for c in calls1], ["worker-show"])

        # Resume MUST reload the pending execution (NOT already_collected!) and re-poll to completion.
        reloaded, pl, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), "n-wait")
        self.assertIsNone(err)
        self.assertEqual(pl, "remote-a")
        assert reloaded is not None
        self.assertEqual(reloaded.dispatch_id, "ctx_wait01")

        calls2: List[List[str]] = []

        def done_runner(argv, **kwargs):
            calls2.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_wait01", "state": "succeeded", "waitingOnHuman": False}}),
                    "",
                )
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres2 = remote_dispatch.collect_remote(
            reloaded, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=done_runner, now=1700000020.0
        )
        self.assertEqual((cres2.outcome, cres2.commit), ("pushed", real_sha))
        self.assertEqual([c[2] for c in calls2], ["worker-show", "worker-release"])

    def test_finding6_mismatched_dispatch_id_never_marks_pushed(self) -> None:
        ledger = Ledger(str(self.root / "state-f6-mismatch"))
        rec = self._make_record(node_id="n-mis", task_id="t-mis")
        self._push_branch_commit("workro/t-mis")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_mine01"}}), ""),
            now=1700000000.0,
        )
        calls: List[List[str]] = []

        def wrong_id_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_other99", "state": "succeeded", "waitingOnHuman": False}}),
                    "",
                )
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=wrong_id_runner, now=1700000010.0
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("failed", None, "collect_dispatch_id_mismatch"))
        self.assertEqual([c[2] for c in calls], ["worker-show"])

    def test_finding7_transient_ls_remote_never_releases_and_passes_push_credential(self) -> None:
        ledger = Ledger(str(self.root / "state-f7-lsr"))
        rec = self._make_record(node_id="n-lsr", task_id="t-lsr")
        real_sha = self._push_branch_commit("workro/t-lsr")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_lsr01"}}), ""),
            now=1700000000.0,
        )
        calls: List[List[str]] = []

        def show_ok_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_lsr01", "state": "succeeded"}}), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        # 1. Transient ls-remote error MUST NOT release worker and MUST allow retry.
        cres_fail = remote_dispatch.collect_remote(
            sub,
            ledger=ledger,
            placement="remote-a",
            config_dir=self.config_dir,
            runner=show_ok_runner,
            git_runner=lambda argv, **kw: exec_local.CommandResult(128, "", "temporary network failure"),
            now=1700000010.0,
        )
        self.assertEqual((cres_fail.outcome, cres_fail.reason), ("failed", "collect_ls_remote_failed"))
        self.assertEqual([c[2] for c in calls], ["worker-show"])

        # Retry succeeds and releases ONCE.
        reloaded, _, err = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), "n-lsr")
        self.assertIsNone(err)
        assert reloaded is not None
        cres_ok = remote_dispatch.collect_remote(
            reloaded, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=show_ok_runner, now=1700000020.0
        )
        self.assertEqual((cres_ok.outcome, cres_ok.commit), ("pushed", real_sha))
        self.assertEqual([c[2] for c in calls], ["worker-show", "worker-show", "worker-release"])
        for c in calls:
            self.assertIn("--environment", c)
            self.assertEqual(c[c.index("--environment") + 1], "remote-a-env")
            self.assertNotIn("--on", c)

        # 2. Private HTTPS repo with push_credential passes credential helper & passthrough env to git ls-remote.
        helper_bin = self.root / "fake-cred-helper"
        helper_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        helper_bin.chmod(0o700)
        self._write_orca_local_exec(
            push_url="https://git.example.com/org-x/repo-y.git",
            push_credential={
                "host": "git.example.com",
                "helper": str(helper_bin),
                "env_passthrough": ["GH_CONFIG_DIR"],
            },
        )
        seen_git: List[Dict[str, Any]] = []

        def capture_git(argv, **kwargs):
            seen_git.append({"argv": list(argv), "env": dict(kwargs.get("env") or {})})
            return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-lsr\n", "")

        with patch.dict(os.environ, {"GH_CONFIG_DIR": "/opt/synth/gh"}):
            sha, lerr = remote_dispatch._ls_remote_commit(
                self.REPO, "workro/t-lsr", config_dir=self.config_dir, git_runner=capture_git
            )
        self.assertEqual((sha, lerr), (real_sha, None))
        self.assertEqual(len(seen_git), 1)
        gargv = seen_git[0]["argv"]
        self.assertIn("credential.https://git.example.com.helper=", gargv)
        self.assertIn(f"credential.https://git.example.com.helper={helper_bin}", gargv)
        self.assertEqual(seen_git[0]["env"].get("GH_CONFIG_DIR"), "/opt/synth/gh")

    def test_finding8_deadline_clamps_poll_timeout_and_refuses_post_deadline_success(self) -> None:
        # Case A: already expired before first poll -> 0 polls issued!
        ledger_a = Ledger(str(self.root / "state-f8-a"))
        rec_a = self._make_record(node_id="n-f8a", task_id="t-f8a")
        sub_a = remote_dispatch.execute_remote(
            rec_a,
            placement="remote-a",
            ledger=ledger_a,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_f8a01"}}), ""),
            now=1700000000.0,
        )
        ticks_a = iter([100.0, 120.0])  # deadline = 100 + 5 = 105; first check sees 120 > 105!
        calls_a: List[Any] = []
        cres_a = remote_dispatch.collect_remote(
            sub_a,
            ledger=ledger_a,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=5.0,
            runner=lambda argv, **kw: (calls_a.append((list(argv), kw.get("timeout"))), exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_f8a01", "state": "succeeded"}}), ""))[1],
            now=1700000010.0,
            monotonic=lambda: next(ticks_a, 120.0),
        )
        self.assertEqual((cres_a.outcome, cres_a.reason), ("needs_human", "collect_timeout"))
        self.assertEqual(calls_a, [])

        # Case B: remaining=3s (< poll_s=15s) clamps call_timeout to 3.0s AND refuses success observed after deadline!
        ledger_b = Ledger(str(self.root / "state-f8-b"))
        rec_b = self._make_record(node_id="n-f8b", task_id="t-f8b")
        self._push_branch_commit("workro/t-f8b")
        sub_b = remote_dispatch.execute_remote(
            rec_b,
            placement="remote-a",
            ledger=ledger_b,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_f8b01"}}), ""),
            now=1700000000.0,
        )
        # deadline = 100 + 3 = 103; pre-poll sees 100 (rem=3.0); post-poll sees 104 (> 103) -> MUST refuse!
        ticks_b = iter([100.0, 100.0, 104.0])
        seen_timeouts: List[Any] = []

        def late_success_runner(argv, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return exec_local.CommandResult(
                0,
                json.dumps({"ok": True, "result": {"dispatchId": "ctx_f8b01", "state": "succeeded"}}),
                "",
            )

        cres_b = remote_dispatch.collect_remote(
            sub_b,
            ledger=ledger_b,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=3.0,
            runner=late_success_runner,
            now=1700000010.0,
            monotonic=lambda: next(ticks_b, 104.0),
        )
        self.assertEqual((cres_b.outcome, cres_b.reason, cres_b.commit), ("needs_human", "collect_timeout", None))
        self.assertEqual(seen_timeouts, [3.0])

    def test_r2_item1_collect_never_crosses_between_agy_and_orca_paths(self) -> None:
        self._write_orca_local_exec(include_agy_rd=True)
        real_sha = self._push_branch_commit("workro/t-cross")

        # 1a. Timed-out Agy attempt on remote-a (submit + unknown_submitted) MUST refuse even when
        #     caller tries to collect via Orca (placement="remote-a", agent="codex").
        ledger_to = Ledger(str(self.root / "state-r2-1a"))
        ledger_to.append({
            "type": "submit", "node": "n-agy-to", "graph": "t-cross", "feature": "t-cross",
            "node_type": "implement", "placement": "remote-a", "lane": "agy-remote", "agent": "agy",
            "model": "gemini-2.5-pro", "effort": "high", "account": "acct-a1", "family": "google",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-cross",
            "sample_ref": "term_agy_to1", "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
        })
        ledger_to.append({
            "type": "unknown_submitted", "node": "n-agy-to", "graph": "t-cross", "feature": "t-cross",
            "node_type": "implement", "placement": "remote-a", "lane": "agy-remote", "agent": "agy",
            "attempt": 1, "fence": 1, "sample_ref": "term_agy_to1",
            "state": "unknown_submitted", "status": "needs_you", "reason": "collect_timeout", "timestamp": 1700000010.0,
        })
        called: List[List[str]] = []

        def forbid_runner(argv, **kwargs):
            called.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_never", "state": "succeeded"}}), "")

        forged_ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="codex-remote", node_id="n-agy-to", task_id="t-cross", attempt_id=1,
            dispatch_id="term_agy_to1", branch="workro/t-cross", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            family="openai", fence=1, target_repo_key=self.REPO, base_sha=self.base_sha,
        )
        cres_to = remote_dispatch.collect_remote(
            forged_ex, ledger=ledger_to, placement="remote-a", config_dir=self.config_dir, runner=forbid_runner, now=1700000020.0
        )
        self.assertEqual((cres_to.outcome, cres_to.reason, cres_to.commit), ("refused", "unknown_submitted", None))
        self.assertEqual(called, [])

        # 1b. Legacy Agy submit on vm_pro (no host binding in reason) MUST refuse when caller passes placement="remote-a".
        ledger_vm = Ledger(str(self.root / "state-r2-1b"))
        ledger_vm.append({
            "type": "submit", "node": "n-vm-leg", "graph": "t-cross", "feature": "t-cross",
            "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-cross",
            "sample_ref": "ctx_vmleg01", "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
        })
        vm_ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="codex-vm", node_id="n-vm-leg", task_id="t-cross", attempt_id=1,
            dispatch_id="ctx_vmleg01", branch="workro/t-cross", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            family="openai", fence=1, target_repo_key=self.REPO, base_sha=self.base_sha,
        )
        cres_vm = remote_dispatch.collect_remote(
            vm_ex, ledger=ledger_vm, placement="remote-a", config_dir=self.config_dir, runner=forbid_runner, now=1700000020.0
        )
        self.assertEqual((cres_vm.outcome, cres_vm.reason, cres_vm.commit), ("refused", "remote_placement_mismatch", None))
        self.assertEqual(called, [])

        # 1c. Agy submit on remote-a MUST refuse when caller swaps execution.agent to "codex".
        ledger_agy = Ledger(str(self.root / "state-r2-1c"))
        ledger_agy.append({
            "type": "submit", "node": "n-agy-ra", "graph": "t-cross", "feature": "t-cross",
            "node_type": "implement", "placement": "remote-a", "lane": "agy-remote", "agent": "agy",
            "model": "gemini-2.5-pro", "effort": "high", "account": "acct-a1", "family": "google",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-cross",
            "sample_ref": "ctx_agyra01", "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
        })
        swapped_ex = dataclasses.replace(vm_ex, node_id="n-agy-ra", dispatch_id="ctx_agyra01", agent="codex")
        cres_agy = remote_dispatch.collect_remote(
            swapped_ex, ledger=ledger_agy, placement="remote-a", config_dir=self.config_dir, runner=forbid_runner, now=1700000020.0
        )
        self.assertEqual((cres_agy.outcome, cres_agy.reason, cres_agy.commit), ("refused", "remote_agent_mismatch", None))
        self.assertEqual(called, [])

        # 1d. Orca submit on remote-a MUST refuse when caller tries Agy placement="vm_pro" or agent="agy".
        ledger_orca = Ledger(str(self.root / "state-r2-1d"))
        sub_orca = remote_dispatch.execute_remote(
            self._make_record(node_id="n-orca-ok", task_id="t-cross"),
            placement="remote-a",
            ledger=ledger_orca,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_orcaok1"}}), ""),
            now=1700000000.0,
        )
        cres_pl = remote_dispatch.collect_remote(
            sub_orca, ledger=ledger_orca, placement="vm_pro", config_dir=self.config_dir, runner=forbid_runner, now=1700000020.0
        )
        self.assertEqual((cres_pl.outcome, cres_pl.reason), ("refused", "remote_placement_mismatch"))
        cres_ag = remote_dispatch.collect_remote(
            dataclasses.replace(sub_orca, agent="agy"), ledger=ledger_orca, placement="remote-a", config_dir=self.config_dir, runner=forbid_runner, now=1700000020.0
        )
        self.assertEqual((cres_ag.outcome, cres_ag.reason), ("refused", "remote_agent_mismatch"))
        self.assertEqual(called, [])
        self.assertEqual(len(real_sha), 40)

    def test_r2_item2_orca_environment_persisted_and_fail_closed_on_change(self) -> None:
        ledger = Ledger(str(self.root / "state-r2-2"))
        rec = self._make_record(node_id="n-env", task_id="t-env")
        real_sha = self._push_branch_commit("workro/t-env")
        sub = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_env001"}}), ""),
            now=1700000000.0,
        )
        sub_ev = next(e for e in ledger.read_events() if e["type"] == "submit")
        self.assertEqual(sub_ev["reason"], "orca_env:remote-a-env;attempt_task=0")

        # Config environment changes -> collect MUST fail closed and never poll or release.
        self._write_orca_local_exec(orca_overrides={"environment": "other-remote-env"})
        calls: List[List[str]] = []

        def show_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_env001", "state": "succeeded"}}), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres_changed = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=show_runner, now=1700000010.0
        )
        self.assertEqual((cres_changed.outcome, cres_changed.reason, cres_changed.commit), ("refused", "orca_environment_changed", None))
        self.assertEqual(calls, [])

        # Restore original environment -> collect succeeds.
        self._write_orca_local_exec(orca_overrides={"environment": "remote-a-env"})
        cres_ok = remote_dispatch.collect_remote(
            sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=show_runner, now=1700000020.0
        )
        self.assertEqual((cres_ok.outcome, cres_ok.commit), ("pushed", real_sha))
        self.assertEqual([c[2] for c in calls], ["worker-show", "worker-release"])

        # Missing/unparseable recorded environment (e.g. legacy hash-only reason) -> fails closed.
        ledger_missing = Ledger(str(self.root / "state-r2-2-miss"))
        ledger_missing.append({
            "type": "submit", "node": "n-env-m", "graph": "t-env", "feature": "t-env",
            "node_type": "implement", "placement": "remote-a", "lane": "codex-remote", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-env",
            "sample_ref": "ctx_envmiss1", "state": "submitted", "status": "submitted",
            "reason": "orca_env_sha256:" + ("a" * 64), "timestamp": 1700000000.0,
        })
        miss_ex = dataclasses.replace(sub, node_id="n-env-m", dispatch_id="ctx_envmiss1")
        calls_m: List[List[str]] = []
        cres_m = remote_dispatch.collect_remote(
            miss_ex, ledger=ledger_missing, placement="remote-a", config_dir=self.config_dir,
            runner=lambda argv, **kw: (calls_m.append(list(argv)), exec_local.CommandResult(0, "{}", ""))[1],
            now=1700000020.0,
        )
        self.assertEqual((cres_m.outcome, cres_m.reason), ("refused", "missing_recorded_orca_environment"))
        self.assertEqual(calls_m, [])

    def test_r2_item3_mixed_origins_only_apply_push_credential_to_matching_https_host(self) -> None:
        real_sha = self._push_branch_commit("workro/t-mix")

        # 1. Readable file:// origin with push_credential configured for a DIFFERENT HTTPS repo
        #    (even with an unavailable helper for that other host) MUST still succeed in _ls_remote_commit and Agy collect!
        self._write_orca_local_exec(
            include_agy_rd=True,
            push_url=self.bare_remote.as_uri(),
            push_credential={
                "host": "git.example.com",
                "helper": "/nonexistent/other-repo-cred-helper",
                "env_passthrough": ["GH_CONFIG_DIR"],
            },
        )
        seen_file_git: List[Dict[str, Any]] = []

        def spy_file_git(argv, **kwargs):
            seen_file_git.append({"argv": list(argv), "env": dict(kwargs.get("env") or {})})
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), timeout=kwargs.get("timeout"), capture_output=True, text=True, check=False)
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        with patch.dict(os.environ, {"GH_CONFIG_DIR": "/opt/synth/gh"}):
            sha_file, err_file = remote_dispatch._ls_remote_commit(
                self.REPO, "workro/t-mix", config_dir=self.config_dir, git_runner=spy_file_git
            )
        self.assertEqual((sha_file, err_file), (real_sha, None))
        self.assertEqual(len(seen_file_git), 1)
        self.assertFalse(any("credential.https://" in tok for tok in seen_file_git[0]["argv"]))
        self.assertEqual(seen_file_git[0]["env"].get("GIT_CONFIG_NOSYSTEM"), "1")

        # Agy collect fallback ls-remote also succeeds on the file:// origin with the unrelated HTTPS push_credential.
        ledger_agy = Ledger(str(self.root / "state-r2-3-agy"))
        ledger_agy.append({
            "type": "submit", "node": "n-mix-agy", "graph": "t-mix", "feature": "t-mix",
            "node_type": "implement", "placement": "remote-a", "lane": "agy-remote", "agent": "agy",
            "model": "gemini-2.5-pro", "effort": "high", "account": "acct-a1", "family": "google",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-mix",
            "sample_ref": "term_mix_01", "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
        })
        agy_ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="agy-remote", node_id="n-mix-agy", task_id="t-mix", attempt_id=1,
            dispatch_id="term_mix_01", branch="workro/t-mix", node_type="implement",
            agent="agy", model="gemini-2.5-pro", effort="high", account_handle="acct-a1",
            family="google", fence=1, target_repo_key=self.REPO, base_sha=self.base_sha,
        )
        cres_agy = remote_dispatch.collect_remote(
            agy_ex,
            ledger=ledger_agy,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=5.0,
            runner=lambda argv, **kw: exec_local.CommandResult(0, f"status=done commit={real_sha[:7]}\n", ""),
            now=1700000010.0,
        )
        self.assertEqual((cres_agy.outcome, cres_agy.commit), ("pushed", real_sha))

        # 2. HTTPS origin on a DIFFERENT host does NOT parse or apply git.example.com's credential helper.
        self._write_orca_local_exec(
            push_url="https://other.example.com/org-x/repo-y.git",
            push_credential={"host": "git.example.com", "helper": "/nonexistent/other-repo-cred-helper", "env_passthrough": ["GH_CONFIG_DIR"]},
        )
        seen_other: List[Dict[str, Any]] = []

        def cap_git(argv, **kwargs):
            seen_other.append({"argv": list(argv), "env": dict(kwargs.get("env") or {})})
            return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-mix\n", "")

        sha_o, err_o = remote_dispatch._ls_remote_commit(
            self.REPO, "workro/t-mix", config_dir=self.config_dir, git_runner=cap_git
        )
        self.assertEqual((sha_o, err_o), (real_sha, None))
        self.assertFalse(any("credential.https://" in tok for tok in seen_other[0]["argv"]))

    def test_r2_item4_shared_deadline_across_poll_ls_remote_and_release(self) -> None:
        real_sha = self._push_branch_commit("workro/t-shdl")

        # 4a. One shared deadline (timeout_s=10.0 from t=100 -> deadline=110):
        #     poll takes 7.5s -> ls-remote gets timeout=2.5 (clamped, NOT 120.0);
        #     ls-remote finishes at t=109.0 -> worker-release gets timeout=1.0 (clamped, NOT release_s=15.0).
        ledger_a = Ledger(str(self.root / "state-r2-4a"))
        sub_a = remote_dispatch.execute_remote(
            self._make_record(node_id="n-shdl-a", task_id="t-shdl"),
            placement="remote-a",
            ledger=ledger_a,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl01"}}), ""),
            now=1700000000.0,
        )
        now_a = [100.0]
        timeouts_a: List[Tuple[str, Any]] = []

        def runner_a(argv, **kwargs):
            if "worker-show" in argv:
                timeouts_a.append(("show", kwargs.get("timeout")))
                now_a[0] = 107.5
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl01", "state": "succeeded"}}), "")
            if "worker-release" in argv:
                timeouts_a.append(("release", kwargs.get("timeout")))
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        def git_a(argv, **kwargs):
            timeouts_a.append(("ls-remote", kwargs.get("timeout")))
            now_a[0] = 109.0
            return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-shdl\n", "")

        cres_a = remote_dispatch.collect_remote(
            sub_a, ledger=ledger_a, placement="remote-a", config_dir=self.config_dir,
            timeout_s=10.0, runner=runner_a, git_runner=git_a, now=1700000010.0, monotonic=lambda: now_a[0],
        )
        self.assertEqual((cres_a.outcome, cres_a.commit), ("pushed", real_sha))
        self.assertEqual(timeouts_a, [("show", 10.0), ("ls-remote", 2.5), ("release", 1.0)])

        # 4b. Deadline expires during ls-remote -> refuses post-deadline SHA with collect_timeout and skips release.
        ledger_b = Ledger(str(self.root / "state-r2-4b"))
        sub_b = remote_dispatch.execute_remote(
            self._make_record(node_id="n-shdl-b", task_id="t-shdl"),
            placement="remote-a",
            ledger=ledger_b,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl02"}}), ""),
            now=1700000000.0,
        )
        now_b = [100.0]
        rel_b: List[List[str]] = []

        def runner_b(argv, **kwargs):
            if "worker-show" in argv:
                now_b[0] = 108.0
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl02", "state": "succeeded"}}), "")
            rel_b.append(list(argv))
            return exec_local.CommandResult(0, "", "")

        def git_b(argv, **kwargs):
            now_b[0] = 111.0  # past deadline 110.0!
            return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-shdl\n", "")

        cres_b = remote_dispatch.collect_remote(
            sub_b, ledger=ledger_b, placement="remote-a", config_dir=self.config_dir,
            timeout_s=10.0, runner=runner_b, git_runner=git_b, now=1700000010.0, monotonic=lambda: now_b[0],
        )
        self.assertEqual((cres_b.outcome, cres_b.reason, cres_b.commit), ("needs_human", "collect_timeout", None))
        self.assertEqual(rel_b, [])

        # 4c. Deadline expires before release (after ls-remote succeeded) -> release NOT spawned, records deadline_exceeded, keeps commit.
        ledger_c = Ledger(str(self.root / "state-r2-4c"))
        sub_c = remote_dispatch.execute_remote(
            self._make_record(node_id="n-shdl-c", task_id="t-shdl"),
            placement="remote-a",
            ledger=ledger_c,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl03"}}), ""),
            now=1700000000.0,
        )
        # ticks: init=100 (dl=110), pre-show=100, post-show=105, pre-ls=105, post-ls=109.5, pre-release=110.5 (>110)
        ticks_c = iter([100.0, 100.0, 105.0, 105.0, 109.5, 110.5])
        rel_c: List[List[str]] = []

        def runner_c(argv, **kwargs):
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_shdl03", "state": "succeeded"}}), "")
            rel_c.append(list(argv))
            return exec_local.CommandResult(0, "", "")

        cres_c = remote_dispatch.collect_remote(
            sub_c, ledger=ledger_c, placement="remote-a", config_dir=self.config_dir,
            timeout_s=10.0, runner=runner_c,
            git_runner=lambda argv, **kw: exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-shdl\n", ""),
            now=1700000010.0, monotonic=lambda: next(ticks_c, 110.5),
        )
        self.assertEqual((cres_c.outcome, cres_c.commit), ("pushed", real_sha))
        self.assertEqual(rel_c, [])
        rel_ev = ledger_c.read_events()[-1]
        self.assertEqual((rel_ev["type"], rel_ev["status"], rel_ev["reason"]), ("worker_release", "release_failed", "orca_worker_release_deadline_exceeded"))

    def test_agy_late_valid_sha_collected_as_on_main(self) -> None:
        """Stop-loss item 1: late valid SHA via Agy fallback ls-remote is collected as pushed (never unknown_submitted)."""
        from workro import accept

        real_sha = self._push_branch_commit("workro/t-agy-late")
        self._write_orca_local_exec(include_orca=False, include_agy_rd=True)

        for label, placement, lane, agent, family, model in (
            ("remote_a_agy", "remote-a", "agy-remote", "agy", "google", "gemini-2.5-pro"),
            ("vm_pro_codex", "vm_pro", "codex-vm", "codex", "openai", "gpt-5.4"),
        ):
            with self.subTest(case=label):
                ledger_late = Ledger(str(self.root / f"state-agy-late-{label}"))
                ledger_late.append({
                    "type": "submit", "node": f"n-late-{label}", "graph": "t-agy-late", "feature": "t-agy-late",
                    "node_type": "implement", "placement": placement, "lane": lane, "agent": agent,
                    "model": model, "effort": "high", "account": "acct-a1", "family": family,
                    "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha, "branch": "workro/t-agy-late",
                    "sample_ref": f"term_late_{label}", "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
                })
                agy_ex = exec_local.ExecutionResult(
                    status="submitted", submitted=True, retryable=False, slot_kept=True,
                    lane=lane, node_id=f"n-late-{label}", task_id="t-agy-late", attempt_id=1,
                    dispatch_id=f"term_late_{label}", branch="workro/t-agy-late", node_type="implement",
                    agent=agent, model=model, effort="high", account_handle="acct-a1",
                    family=family, fence=1, target_repo_key=self.REPO, base_sha=self.base_sha,
                )
                # Simulate wait exiting 0 with short SHA AFTER wall/monotonic time exceeds timeout_s=5.0,
                # and fallback ls-remote returning the valid 40-hex SHA even later.
                now_m = [100.0]
                seen_git_timeouts: List[Any] = []

                def late_wait_runner(argv, **kwargs):
                    now_m[0] = 108.0  # past 100.0 + 5.0
                    return exec_local.CommandResult(0, f"status=done commit={real_sha[:7]}\n", "")

                def late_git_runner(argv, **kwargs):
                    seen_git_timeouts.append(kwargs.get("timeout"))
                    now_m[0] = 112.0
                    return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-agy-late\n", "")

                cres = remote_dispatch.collect_remote(
                    agy_ex,
                    ledger=ledger_late,
                    placement=placement,
                    config_dir=self.config_dir,
                    timeout_s=5.0,
                    runner=late_wait_runner,
                    git_runner=late_git_runner,
                    now=1700000010.0,
                    monotonic=lambda: now_m[0],
                )
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("pushed", "pushed", 0, real_sha))
                self.assertEqual(seen_git_timeouts, [accept.DEFAULT_CMD_TIMEOUT_S])
                events = ledger_late.read_events()
                self.assertFalse(any(e["type"] == "unknown_submitted" for e in events))
                receipts = [e for e in events if e["type"] == "receipt"]
                self.assertEqual(len(receipts), 1)
                self.assertEqual((receipts[0]["status"], receipts[0]["commit"]), ("completed", real_sha))

    def test_orca_hard_gate_refuses_all_entry_points_when_disabled_or_absent(self) -> None:
        """Stop-loss item 2: absent orca block, omitted enabled, or enabled=false blocks route/submit/collect/report/release."""
        from workro import orca_remote, route as workro_route

        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                }
            ],
        }
        report_file = self.root / "gate_report.json"
        report_file.write_text(
            json.dumps({"taskId": "impl-gate", "dispatchId": "ctx_gate01", "outcome": "succeeded"}),
            encoding="utf-8",
        )

        # First prepare a real claimed+submitted remote-a Orca ledger while enabled=True,
        # then flip config to disabled/absent to verify collect, report, and release refuse!
        self._write_orca_local_exec(lanes=lanes_doc)
        self.intake_plan_claim(item_ref="impl-gate", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-gate")[0], 0)

        def submit_once_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_gate01"}}), ""

        dcode_ok, drows_ok, _ = self.invoke("dispatch", "impl-gate", "--spec-file", str(self.spec_file), runner=submit_once_runner)
        self.assertEqual((dcode_ok, drows_ok[0]["dispatch_id"]), (0, "ctx_gate01"))
        submitted_ex, _, load_err = remote_dispatch.load_submitted_remote_execution(Ledger(self.state).read_events(), "impl-gate")
        self.assertIsNone(load_err)
        assert submitted_ex is not None

        for label, include_orca, orca_overrides in (
            ("orca_absent", False, None),
            ("enabled_omitted", True, {"enabled": None}),
            ("enabled_false", True, {"enabled": False}),
        ):
            with self.subTest(mode=label):
                self._write_orca_local_exec(
                    include_orca=include_orca,
                    orca_overrides=orca_overrides,
                    lanes=lanes_doc,
                )
                orca_calls: List[List[str]] = []

                def forbid_orca_runner(argv, **kwargs):
                    orca_calls.append(list(argv))
                    raise AssertionError(f"Orca command must not be called when disabled ({label}): {argv}")

                # 1. route: remote_dispatch_exclusion and loaded config refuse codex & grok on remote-a.
                cfg_loaded = workro_route.load_config(config_dir=self.config_dir)
                self.assertIsNone(cfg_loaded.get("orca_remote"))
                self.assertEqual(
                    workro_route.remote_dispatch_exclusion("codex", "remote-a", orca_config=cfg_loaded.get("orca_remote")),
                    "remote_a_orca_unconfigured",
                )
                self.assertEqual(
                    workro_route.remote_dispatch_exclusion("grok", "remote-a", orca_config=cfg_loaded.get("orca_remote")),
                    "remote_a_orca_unconfigured",
                )

                # 2. submit: execute_remote refuses with zero ledger writes and zero calls.
                sub_ledger = Ledger(str(self.root / f"state-gate-sub-{label}"))
                res_sub = remote_dispatch.execute_remote(
                    self._make_record(node_id=f"n-sub-{label}", task_id=f"t-sub-{label}"),
                    placement="remote-a",
                    ledger=sub_ledger,
                    config_dir=self.config_dir,
                    runner=forbid_orca_runner,
                    now=1700000000.0,
                )
                self.assertEqual((res_sub.status, res_sub.submitted, res_sub.reason), ("rejected", False, "remote_a_orca_unconfigured"))
                self.assertEqual(sub_ledger.read_events(), [])

                # 3. collect: both collect_remote and CLI `workro collect` refuse with zero ledger writes and zero calls.
                before_bytes = self.ledger_bytes()
                cres = remote_dispatch.collect_remote(
                    submitted_ex,
                    ledger=Ledger(self.state),
                    placement="remote-a",
                    config_dir=self.config_dir,
                    runner=forbid_orca_runner,
                    now=1700000020.0,
                )
                self.assertEqual((cres.outcome, cres.reason), ("refused", "remote_a_orca_unconfigured"))
                ccode, crows, _ = self.invoke("collect", "impl-gate", runner=forbid_orca_runner)
                self.assertEqual((ccode, crows[0]["collected"], crows[0]["reason"]), (1, False, "remote_a_orca_unconfigured"))
                self.assertEqual(self.ledger_bytes(), before_bytes)

                # 4. report: CLI `workro report` refuses remote-a Orca submit with zero ledger writes.
                rep_code, rep_rows, _ = self.invoke("report", "impl-gate", "--file", str(report_file))
                self.assertEqual((rep_code, rep_rows[0]["reported"], rep_rows[0]["reason"]), (1, False, "remote_a_orca_unconfigured"))
                self.assertEqual(self.ledger_bytes(), before_bytes)

                # 5. release: _release_orca_worker and build_worker_release_argv refuse when disabled/None with zero writes/calls.
                disabled_cfg, d_err = orca_remote.parse_orca_remote_config({
                    "enabled": False,
                    "command": "orca",
                    "environment": "remote-a-env",
                    "repo_selectors": {self.REPO: "id:proj-remote-a"},
                    "agents": ["codex", "grok"],
                    "worker_identity": {"name": "Workro Bot", "email": self.worker_email},
                })
                self.assertIsNone(d_err)
                assert disabled_cfg is not None
                rel_res = remote_dispatch._release_orca_worker(
                    disabled_cfg,
                    submitted_ex,
                    "ctx_gate01",
                    eff_placement="remote-a",
                    ledger=Ledger(self.state),
                    runner=forbid_orca_runner,
                    rec_ts=1700000030.0,
                )
                self.assertEqual((rel_res["status"], rel_res["reason"]), ("refused", "remote_a_orca_unconfigured"))
                with self.assertRaises(ValueError):
                    orca_remote.build_worker_release_argv(disabled_cfg, "ctx_gate01")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(orca_calls, [])

    def test_issue40_h1_policy_and_data_level_race_during_preflight_refused(self) -> None:
        """Issue #40 H1: policy/data_level change during git fetch, telemetry, or claim must refuse before worker-start."""
        # 1a. Repo policy flips to local_only=True DURING preflight git fetch.
        for label, flip_fn, exp_reason in (
            ("flip_local_only_during_fetch", lambda: self._set_repo_policy(local_only=True, repo_class="normal"), "repo_policy_local_only"),
            ("flip_phi_during_fetch", lambda: self._set_repo_policy(local_only=False, repo_class="phi"), "repo_policy_local_only"),
        ):
            with self.subTest(case=label):
                self._set_repo_policy(local_only=False, repo_class="normal")
                ledger = Ledger(str(self.root / f"state-h1-{label}"))
                start_calls: List[List[str]] = []
                flipped = [False]

                def racing_git(argv, **kwargs):
                    p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
                    if "fetch" in argv and not flipped[0]:
                        flipped[0] = True
                        flip_fn()
                    return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

                def forbid_start(argv, **kwargs):
                    start_calls.append(list(argv))
                    raise AssertionError(f"worker-start must not run after policy race: {argv}")

                res = remote_dispatch.execute_remote(
                    self._make_record(node_id=f"n-{label}", task_id=f"t-{label}"),
                    placement="remote-a",
                    ledger=ledger,
                    config_dir=self.config_dir,
                    runner=forbid_start,
                    git_runner=racing_git,
                    now=1700000000.0,
                )
                self.assertTrue(flipped[0])
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, exp_reason))
                self.assertEqual(start_calls, [])
                self.assertEqual(ledger.read_events(), [])

        # 1b. Handover data_level flips to local_only during preflight git fetch.
        self._set_repo_policy(local_only=False, repo_class="normal")
        ledger_dl = Ledger(str(self.root / "state-h1-dl"))
        handover: Dict[str, Any] = {"data_level": "normal"}
        dl_calls: List[List[str]] = []

        def racing_dl_git(argv, **kwargs):
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            if "fetch" in argv:
                handover["data_level"] = "local_only"
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        res_dl = remote_dispatch.execute_remote(
            self._make_record(node_id="n-h1-dl", task_id="t-h1-dl"),
            placement="remote-a",
            ledger=ledger_dl,
            handover=handover,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: (dl_calls.append(list(argv)), exec_local.CommandResult(0, "{}", ""))[1],
            git_runner=racing_dl_git,
            now=1700000000.0,
        )
        self.assertEqual((res_dl.status, res_dl.submitted, res_dl.reason), ("rejected", False, "data_level_local_only"))
        self.assertEqual(dl_calls, [])
        self.assertEqual(ledger_dl.read_events(), [])

        # 1c. Repo policy flips during sample_local_load (after spec write, before write-ahead claim & worker-start).
        self._set_repo_policy(local_only=False, repo_class="normal")
        ledger_tel = Ledger(str(self.root / "state-h1-tel"))
        tel_calls: List[List[str]] = []
        orig_sample = remote_dispatch.load_telemetry.sample_local_load

        def flip_during_sample():
            out = orig_sample()
            self._set_repo_policy(local_only=True, repo_class="normal")
            return out

        with patch.object(remote_dispatch.load_telemetry, "sample_local_load", side_effect=flip_during_sample):
            res_tel = remote_dispatch.execute_remote(
                self._make_record(node_id="n-h1-tel", task_id="t-h1-tel"),
                placement="remote-a",
                ledger=ledger_tel,
                config_dir=self.config_dir,
                runner=lambda argv, **kw: (tel_calls.append(list(argv)), exec_local.CommandResult(0, "{}", ""))[1],
                now=1700000000.0,
            )
        self.assertEqual((res_tel.status, res_tel.submitted, res_tel.reason), ("rejected", False, "repo_policy_local_only"))
        self.assertEqual(tel_calls, [])
        self.assertEqual(ledger_tel.read_events(), [])

    def test_issue40_h2_report_refuses_remote_orca_even_when_enabled_until_ls_remote_collect(self) -> None:
        """Issue #40 H2: workro report & record_worker_report refuse remote-a Orca even when enabled; only ls-remote collect records receipt & releases."""
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                }
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        self.intake_plan_claim(item_ref="impl-h2", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-h2")[0], 0)

        def submit_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h201"}}), ""

        dcode, drows, _ = self.invoke("dispatch", "impl-h2", "--spec-file", str(self.spec_file), runner=submit_runner)
        self.assertEqual((dcode, drows[0]["dispatch_id"]), (0, "ctx_h201"))

        report_file = self.root / "h2_worker_done.json"
        report_file.write_text(
            json.dumps({"taskId": "impl-h2", "dispatchId": "ctx_h201", "outcome": "succeeded"}),
            encoding="utf-8",
        )
        before_bytes = self.ledger_bytes()

        # 1. CLI `workro report` MUST refuse even though orca.enabled=True (no receipt, no worker-release!).
        rep_code, rep_rows, _ = self.invoke("report", "impl-h2", "--file", str(report_file))
        self.assertEqual((rep_code, rep_rows[0]["reported"], rep_rows[0]["reason"]), (1, False, "remote_collect_required"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # 2. Direct exec_local.record_worker_report MUST also refuse with zero writes and zero worker-release calls!
        submitted_ex, _, load_err = remote_dispatch.load_submitted_remote_execution(Ledger(self.state).read_events(), "impl-h2")
        self.assertIsNone(load_err)
        assert submitted_ex is not None
        direct_calls: List[List[str]] = []

        def forbid_release(argv, **kwargs):
            direct_calls.append(list(argv))
            raise AssertionError(f"record_worker_report must not invoke worker-release for remote execution: {argv}")

        direct_res = exec_local.record_worker_report(
            submitted_ex,
            {"dispatch_id": "ctx_h201", "exit_code": 0},
            ledger=Ledger(self.state),
            config_dir=self.config_dir,
            runner=forbid_release,
            now=1700000020.0,
        )
        self.assertEqual((direct_res.status, direct_res.reason, direct_res.slot_kept), ("rejected", "remote_collect_required", True))
        self.assertEqual(direct_calls, [])
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # 3. Verified ls-remote collection records receipt first, then releases worker.
        real_sha = self._push_branch_commit("workro/impl-h2")
        col_calls: List[List[str]] = []

        def collect_runner(argv, **kwargs):
            col_calls.append(list(argv))
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            if "worker-show" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h201", "state": "succeeded", "waitingOnHuman": False}}), ""
            if "worker-release" in argv:
                return 0, "", ""
            raise AssertionError(f"unexpected argv: {argv}")

        ccode, crows, _ = self.invoke("collect", "impl-h2", runner=collect_runner)
        self.assertEqual((ccode, crows[0]["collected"], crows[0]["commit"]), (0, True, real_sha))
        ops = ["ls-remote" if (c and c[0] == "git") else c[2] for c in col_calls]
        self.assertEqual(ops, ["worker-show", "ls-remote", "worker-release"])

    def test_issue40_h3_verified_failed_worker_releases_slot_and_claim_for_retry(self) -> None:
        """Issue #40 H3: verified failed Orca worker releases slot & claim so caps and attempt-2 retry/collect work."""
        from workro import dispatch as workro_dispatch

        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-remote-2", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        limits_doc = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits_doc["max_inflight_dispatches_by_placement"] = {"remote-a": 1}
        (self.config_dir / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")

        self.intake_plan_claim(item_ref="impl-h3", owned_files=["src/app.py"])
        rcode1, rrows1, _ = self.route_node("impl-h3")
        self.assertEqual((rcode1, rrows1[0]["decision"]["lane_id"]), (0, "codex-remote"))

        def dispatch_runner(did: str):
            def _run(argv, **kwargs):
                if argv and argv[0] == "git":
                    p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                    return p.returncode, p.stdout, p.stderr
                if "worker-start" in argv:
                    return 0, json.dumps({"ok": True, "result": {"dispatchId": did}}), ""
                raise AssertionError(f"unexpected argv: {argv}")
            return _run

        dcode1, drows1, _ = self.invoke("dispatch", "impl-h3", "--spec-file", str(self.spec_file), runner=dispatch_runner("ctx_h3a1"))
        self.assertEqual((dcode1, drows1[0]["dispatch_id"]), (0, "ctx_h3a1"))
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(Ledger(self.state).read_events()), {"remote-a": 1})

        # Attempt 1 fails on Orca and worker-release succeeds.
        def fail_collect_runner(argv, **kwargs):
            if "worker-show" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h3a1", "state": "failed", "waitingOnHuman": False}}), ""
            if "worker-release" in argv:
                return 0, "", ""
            raise AssertionError(f"unexpected argv: {argv}")

        ccode1, crows1, _ = self.invoke("collect", "impl-h3", runner=fail_collect_runner)
        self.assertEqual((ccode1, crows1[0]["status"], crows1[0]["reason"]), (1, "failed", "orca_worker_failed"))

        # Slot is released (remote-a count=0) and claim is released (state=idle), NOT stuck claimed!
        events1 = Ledger(self.state).read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events1), {})
        _, st_rows, _ = self.invoke("status")
        self.assertEqual(st_rows[0]["nodes"]["impl-h3"]["state"], "idle")
        self.assertFalse(st_rows[0]["nodes"]["impl-h3"]["unknown_submitted"])

        # Attempt 2 can be claimed, routed (excluding failed lane), dispatched under cap=1, and collected (NOT already_collected!).
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["attempt"]), (0, True, 2))
        rcode2, rrows2, _ = self.route_node("impl-h3")
        self.assertEqual((rcode2, rrows2[0]["decision"]["lane_id"]), (0, "codex-remote-2"))
        dcode2, drows2, _ = self.invoke("dispatch", "impl-h3", "--spec-file", str(self.spec_file), runner=dispatch_runner("ctx_h3a2"))
        self.assertEqual((dcode2, drows2[0]["dispatched"], drows2[0]["dispatch_id"], drows2[0]["attempt_id"]), (0, True, "ctx_h3a2", 2))

        real_sha = self._push_branch_commit("workro/impl-h3-attempt-2")

        def ok_collect_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            if "worker-show" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h3a2", "state": "succeeded", "waitingOnHuman": False}}), ""
            if "worker-release" in argv:
                return 0, "", ""
            raise AssertionError(f"unexpected argv: {argv}")

        ccode2, crows2, _ = self.invoke("collect", "impl-h3", runner=ok_collect_runner)
        self.assertEqual((ccode2, crows2[0]["collected"], crows2[0]["commit"], crows2[0]["terminal"]), (0, True, real_sha, "ctx_h3a2"))

        # Subcase: if worker-release FAILS on a failed worker, slot and claim stay held fail-closed.
        ledger_rf = Ledger(str(self.root / "state-h3-relfail"))
        sub_rf = remote_dispatch.execute_remote(
            self._make_record(node_id="n-h3-rf", task_id="t-h3-rf"),
            placement="remote-a",
            ledger=ledger_rf,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h3rf"}}), ""),
            now=1700000000.0,
        )

        def fail_rel_runner(argv, **kwargs):
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_h3rf", "state": "failed"}}), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(1, "", "release failed")
            raise AssertionError(f"unexpected argv: {argv}")

        cres_rf = remote_dispatch.collect_remote(
            sub_rf, ledger=ledger_rf, placement="remote-a", config_dir=self.config_dir, runner=fail_rel_runner, now=1700000010.0
        )
        self.assertEqual(cres_rf.outcome, "failed")
        ev_rf = ledger_rf.read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(ev_rf), {"remote-a": 1})
        self.assertFalse(any(e["type"] == "release" for e in ev_rf))

    def test_issue40_m1_deadline_exhausted_during_ls_remote_prep_skips_subprocess(self) -> None:
        """Issue #40 M1: ls-remote prep exhausting remaining budget must not launch git ls-remote; partial budget clamps timeout."""
        real_sha = self._push_branch_commit("workro/t-m1")

        # 1a. Prep exhausts remaining deadline -> 0 git ls-remote calls, collect_timeout, no worker-release.
        ledger_a = Ledger(str(self.root / "state-m1-a"))
        sub_a = remote_dispatch.execute_remote(
            self._make_record(node_id="n-m1a", task_id="t-m1"),
            placement="remote-a",
            ledger=ledger_a,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m1a"}}), ""),
            now=1700000000.0,
        )
        now_a = [100.0]  # deadline = 110.0
        git_calls_a: List[Any] = []
        rel_calls_a: List[Any] = []
        orig_load = exec_local.load_local_exec_config

        def slow_prep_exhaust(*args, **kwargs):
            now_a[0] = 110.5  # prep consumes remaining budget past deadline 110.0!
            return orig_load(*args, **kwargs)

        def runner_a(argv, **kwargs):
            if "worker-show" in argv:
                now_a[0] = 109.0  # 1.0s left when entering _ls_remote_commit
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m1a", "state": "succeeded"}}), "")
            rel_calls_a.append(list(argv))
            return exec_local.CommandResult(0, "", "")

        with patch.object(exec_local, "load_local_exec_config", side_effect=slow_prep_exhaust):
            cres_a = remote_dispatch.collect_remote(
                sub_a,
                ledger=ledger_a,
                placement="remote-a",
                config_dir=self.config_dir,
                timeout_s=10.0,
                runner=runner_a,
                git_runner=lambda argv, **kw: (git_calls_a.append((list(argv), kw.get("timeout"))), exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-m1\n", ""))[1],
                now=1700000010.0,
                monotonic=lambda: now_a[0],
            )
        self.assertEqual((cres_a.outcome, cres_a.reason, cres_a.commit), ("needs_human", "collect_timeout", None))
        self.assertEqual(git_calls_a, [])
        self.assertEqual(rel_calls_a, [])

        # 1b. Prep consumes 1.5s of 3.0s remaining -> git ls-remote receives clamped timeout=1.5 (NOT 3.0 or 120.0).
        ledger_b = Ledger(str(self.root / "state-m1-b"))
        sub_b = remote_dispatch.execute_remote(
            self._make_record(node_id="n-m1b", task_id="t-m1"),
            placement="remote-a",
            ledger=ledger_b,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m1b"}}), ""),
            now=1700000000.0,
        )
        now_b = [100.0]  # deadline = 110.0
        seen_git_to: List[Any] = []

        def slow_prep_partial(*args, **kwargs):
            now_b[0] = 108.5  # 1.5s left after prep!
            return orig_load(*args, **kwargs)

        def runner_b(argv, **kwargs):
            if "worker-show" in argv:
                now_b[0] = 107.0  # 3.0s left before prep
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m1b", "state": "succeeded"}}), "")
            return exec_local.CommandResult(0, "", "")

        def git_b(argv, **kwargs):
            seen_git_to.append(kwargs.get("timeout"))
            now_b[0] = 109.0
            return exec_local.CommandResult(0, f"{real_sha}\trefs/heads/workro/t-m1\n", "")

        with patch.object(exec_local, "load_local_exec_config", side_effect=slow_prep_partial):
            cres_b = remote_dispatch.collect_remote(
                sub_b,
                ledger=ledger_b,
                placement="remote-a",
                config_dir=self.config_dir,
                timeout_s=10.0,
                runner=runner_b,
                git_runner=git_b,
                now=1700000010.0,
                monotonic=lambda: now_b[0],
            )
        self.assertEqual((cres_b.outcome, cres_b.commit), ("pushed", real_sha))
        self.assertEqual(seen_git_to, [1.5])

        # 1c. Submit deadline exhausted during preflight git fetch -> worker-start never launched.
        ledger_c = Ledger(str(self.root / "state-m1-c"))
        now_c = [200.0]
        start_calls_c: List[List[str]] = []

        def slow_fetch_git(argv, **kwargs):
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            if "fetch" in argv:
                now_c[0] = 211.0  # past 200 + 10 = 210
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        res_c = remote_dispatch.execute_remote(
            self._make_record(node_id="n-m1c", task_id="t-m1"),
            placement="remote-a",
            ledger=ledger_c,
            config_dir=self.config_dir,
            timeout_s=10.0,
            runner=lambda argv, **kw: (start_calls_c.append(list(argv)), exec_local.CommandResult(0, "{}", ""))[1],
            git_runner=slow_fetch_git,
            now=1700000000.0,
            monotonic=lambda: now_c[0],
        )
        self.assertEqual((res_c.status, res_c.submitted, res_c.reason), ("rejected", False, "orca_submit_timeout"))
        self.assertEqual(start_calls_c, [])
        self.assertEqual(ledger_c.read_events(), [])

    def test_issue40_m2_environment_ending_with_attempt_task_roundtrip(self) -> None:
        """Issue #40 M2: valid Orca environment name ending with :attempt_task round-trips across attempt 1 and attempt 2."""
        tricky_env = "prod:attempt_task"
        self._write_orca_local_exec(orca_overrides={"environment": tricky_env})

        for att, branch, did in (
            (1, "workro/t-envcol", "ctx_envcol1"),
            (2, "workro/t-envcol-attempt-2", "ctx_envcol2"),
        ):
            with self.subTest(attempt=att):
                real_sha = self._push_branch_commit(branch)
                ledger = Ledger(str(self.root / f"state-m2-a{att}"))
                rec = self._make_record(node_id=f"n-m2-{att}", task_id="t-envcol", attempt_id=att)
                sub = remote_dispatch.execute_remote(
                    rec,
                    placement="remote-a",
                    ledger=ledger,
                    config_dir=self.config_dir,
                    runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did}}), ""),
                    now=1700000000.0,
                )
                self.assertEqual((sub.status, sub.branch), ("submitted", branch))

                def col_runner(argv, **kwargs):
                    if "worker-show" in argv:
                        return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "succeeded"}}), "")
                    if "worker-release" in argv:
                        return exec_local.CommandResult(0, "", "")
                    raise AssertionError(f"unexpected argv: {argv}")

                cres = remote_dispatch.collect_remote(
                    sub, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=col_runner, now=1700000010.0
                )
                self.assertEqual((cres.outcome, cres.commit, cres.branch), ("pushed", real_sha, branch))

    def test_issue40_m3_failed_with_waiting_on_human_does_not_release_and_keeps_slot_and_claim(self) -> None:
        """Issue #40 M3 + Rework Medium (c): failed + waitingOnHuman=true keeps polling within deadline, never releases on contradiction, and completes or times out cleanly."""
        from workro import dispatch as workro_dispatch

        real_sha = self._push_branch_commit("workro/t-m3")
        # 1. Contradictory snapshot keeps polling within deadline and completes once resolved (does NOT exit after 1 poll!).
        ledger = Ledger(str(self.root / "state-m3"))
        sub = remote_dispatch.execute_remote(
            self._make_record(node_id="n-m3", task_id="t-m3"),
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m301"}}), ""),
            now=1700000000.0,
        )
        calls: List[List[str]] = []
        poll_seq = [
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_m301", "state": "failed", "waitingOnHuman": True}}),
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_m301", "state": "cancelled", "waitingOnHuman": True}}),
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_m301", "state": "succeeded", "waitingOnHuman": False}}),
        ]
        now_m = [100.0]

        def resolving_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(0, poll_seq.pop(0), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub,
            ledger=ledger,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=30.0,
            runner=resolving_runner,
            now=1700000010.0,
            sleep=lambda s: now_m.__setitem__(0, now_m[0] + s),
            monotonic=lambda: now_m[0],
        )
        self.assertEqual((cres.outcome, cres.commit), ("pushed", real_sha))
        self.assertEqual([c[2] for c in calls], ["worker-show", "worker-show", "worker-show", "worker-release"])

        # 2. Persistent contradictory snapshot keeps polling until deadline passes -> collect_timeout, 0 release, slot & claim kept.
        ledger_to = Ledger(str(self.root / "state-m3-to"))
        sub_to = remote_dispatch.execute_remote(
            self._make_record(node_id="n-m3-to", task_id="t-m3"),
            placement="remote-a",
            ledger=ledger_to,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_m302"}}), ""),
            now=1700000000.0,
        )
        calls_to: List[List[str]] = []
        now_to = [200.0]

        def stuck_contradictory_runner(argv, **kwargs):
            calls_to.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_m302", "state": "failed", "waitingOnHuman": True}}),
                    "",
                )
            raise AssertionError(f"must not release on contradictory waitingOnHuman=true: {argv}")

        cres_to = remote_dispatch.collect_remote(
            sub_to,
            ledger=ledger_to,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=12.0,
            runner=stuck_contradictory_runner,
            now=1700000020.0,
            sleep=lambda s: now_to.__setitem__(0, now_to[0] + s),
            monotonic=lambda: now_to[0],
        )
        self.assertEqual((cres_to.outcome, cres_to.reason, cres_to.commit), ("needs_human", "collect_timeout", None))
        self.assertGreaterEqual(len(calls_to), 3)
        self.assertTrue(all(c[2] == "worker-show" for c in calls_to))
        events_to = ledger_to.read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events_to), {"remote-a": 1})
        self.assertFalse(any(e["type"] in ("worker_release", "release") for e in events_to))

    def test_collect_passes_environment_and_repolls_server_record_unknown_non_terminal(self) -> None:
        """worker-show/worker-release pass --environment; server_record and non-bool waitingOnHuman re-poll within deadline, never success/release."""
        from workro import dispatch as workro_dispatch

        real_sha = self._push_branch_commit("workro/t-sr")
        # 1. Cached server_record + waitingOnHuman="unknown" re-polls until live remote record reports succeeded.
        ledger = Ledger(str(self.root / "state-sr-ok"))
        sub = remote_dispatch.execute_remote(
            self._make_record(node_id="n-sr-ok", task_id="t-sr"),
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_sr001"}}), ""),
            now=1700000000.0,
        )
        calls: List[List[str]] = []
        poll_seq = [
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "ready",
                    "stage": "server_record",
                    "server": "remote-a-env",
                    "asOf": "2026-12-11T00:00:00Z",
                    "waitingOnHuman": "unknown",
                },
            }),
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "ready",
                    "waitingOnHuman": "unknown",
                },
            }),
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "succeeded",
                    "stage": "settled",
                    "liveness": "exited",
                    "activity": "idle",
                    "terminalState": "closed",
                },
            }),
        ]
        now_m = [100.0]

        def resolving_runner(argv, **kwargs):
            calls.append(list(argv))
            if "worker-show" in argv:
                return exec_local.CommandResult(0, poll_seq.pop(0), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            sub,
            ledger=ledger,
            placement="remote-a",
            config_dir=self.config_dir,
            timeout_s=30.0,
            runner=resolving_runner,
            now=1700000010.0,
            sleep=lambda s: now_m.__setitem__(0, now_m[0] + s),
            monotonic=lambda: now_m[0],
        )
        self.assertEqual((cres.outcome, cres.commit), ("pushed", real_sha))
        self.assertEqual([c[2] for c in calls], ["worker-show", "worker-show", "worker-show", "worker-release"])
        for c in calls:
            self.assertIn("--environment", c)
            self.assertEqual(c[c.index("--environment") + 1], "remote-a-env")
            self.assertNotIn("--on", c)

        # 2. Persistent server_record / non-bool waitingOnHuman (even with state="succeeded") keeps polling until deadline -> collect_timeout, 0 release.
        for label, payload in (
            (
                "server-record",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": "ctx_sr002",
                        "state": "succeeded",
                        "stage": "server_record",
                        "server": "remote-a-env",
                        "asOf": "2026-12-11T00:00:00Z",
                        "waitingOnHuman": "unknown",
                    },
                },
            ),
            (
                "non-bool-wait",
                {
                    "ok": True,
                    "result": {
                        "dispatchId": "ctx_sr002",
                        "state": "succeeded",
                        "waitingOnHuman": "unknown",
                    },
                },
            ),
        ):
            with self.subTest(case=label):
                ledger_to = Ledger(str(self.root / f"state-sr-to-{label}"))
                sub_to = remote_dispatch.execute_remote(
                    self._make_record(node_id=f"n-sr-to-{label}", task_id="t-sr"),
                    placement="remote-a",
                    ledger=ledger_to,
                    config_dir=self.config_dir,
                    runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_sr002"}}), ""),
                    now=1700000000.0,
                )
                calls_to: List[List[str]] = []
                now_to = [200.0]

                def stuck_runner(argv, **kwargs):
                    calls_to.append(list(argv))
                    if "worker-show" in argv:
                        return exec_local.CommandResult(0, json.dumps(payload), "")
                    raise AssertionError(f"must not release on non-terminal unknown: {argv}")

                cres_to = remote_dispatch.collect_remote(
                    sub_to,
                    ledger=ledger_to,
                    placement="remote-a",
                    config_dir=self.config_dir,
                    timeout_s=12.0,
                    runner=stuck_runner,
                    now=1700000020.0,
                    sleep=lambda s: now_to.__setitem__(0, now_to[0] + s),
                    monotonic=lambda: now_to[0],
                )
                self.assertEqual((cres_to.outcome, cres_to.reason, cres_to.commit), ("needs_human", "collect_timeout", None))
                self.assertGreaterEqual(len(calls_to), 3)
                self.assertTrue(all(c[2] == "worker-show" for c in calls_to))
                events_sr_to = ledger_to.read_events()
                self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(events_sr_to), {"remote-a": 1})
                self.assertFalse(any(e["type"] in ("worker_release", "release") for e in events_sr_to))

    def test_issue40_n1_agy_ls_remote_failure_reports_retryable_false_when_unknown_submitted(self) -> None:
        """Issue #40 N1: CLI workro collect for Agy ls-remote failure reports retryable=False (locked by unknown_submitted)."""
        self._write_orca_local_exec(include_orca=False, include_agy_rd=True)
        ledger = Ledger(self.state)
        ledger.append_many([
            {
                "type": "claim", "node": "impl-n1", "graph": "impl-n1", "feature": "impl-n1",
                "node_type": "implement", "attempt": 1, "fence": 1, "agent": "agy",
                "status": "claimed", "lease_until": 1700003600.0, "timestamp": 1700000000.0,
            },
            {
                "type": "route", "node": "impl-n1", "graph": "impl-n1", "feature": "impl-n1",
                "node_type": "implement", "attempt": 1, "fence": 1, "placement": "remote-a",
                "lane": "agy-remote", "agent": "agy", "model": "gemini-2.5-pro",
                "effort": "high", "account": "acct-a1", "family": "google",
                "single_legal_candidate": True, "reason": "routed", "timestamp": 1700000001.0,
            },
            {
                "type": "submit", "node": "impl-n1", "graph": "impl-n1", "feature": "impl-n1",
                "node_type": "implement", "attempt": 1, "fence": 1, "placement": "remote-a",
                "lane": "agy-remote", "agent": "agy", "model": "gemini-2.5-pro",
                "effort": "high", "account": "acct-a1", "family": "google",
                "repo": self.REPO, "sha": self.base_sha, "branch": "workro/impl-n1",
                "sample_ref": "term_agy_n1", "state": "submitted", "status": "submitted",
                "timestamp": 1700000002.0,
            },
        ])

        def agy_collect_lsr_fail_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                return 128, "", "temporary network failure"
            return 0, "status=done commit=abcdef1\n", ""

        ccode, crows, _ = self.invoke("collect", "impl-n1", runner=agy_collect_lsr_fail_runner)
        self.assertEqual((ccode, crows[0]["status"], crows[0]["reason"], crows[0]["retryable"]), (1, "failed", "collect_ls_remote_failed", False))
        # Agy ledger behavior is unchanged: unknown_submitted locks the attempt.
        self.assertTrue(any(e["type"] == "unknown_submitted" and e["node"] == "impl-n1" for e in Ledger(self.state).read_events()))
        ccode2, crows2, _ = self.invoke("collect", "impl-n1", runner=agy_collect_lsr_fail_runner)
        self.assertEqual((ccode2, crows2[0]["reason"]), (1, "unknown_submitted"))

    def test_issue40_n3_direct_record_worker_report_refuses_remote_when_orca_disabled(self) -> None:
        """Issue #40 N3: direct exec_local.record_worker_report refuses previously-enabled remote-a Orca execution once disabled."""
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                }
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        self.intake_plan_claim(item_ref="impl-n3", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-n3")[0], 0)

        def submit_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return p.returncode, p.stdout, p.stderr
            return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_n301"}}), ""

        self.assertEqual(self.invoke("dispatch", "impl-n3", "--spec-file", str(self.spec_file), runner=submit_runner)[0], 0)
        submitted_ex, _, load_err = remote_dispatch.load_submitted_remote_execution(Ledger(self.state).read_events(), "impl-n3")
        self.assertIsNone(load_err)
        assert submitted_ex is not None

        for label, include_orca, orca_overrides in (
            ("disabled_false", True, {"enabled": False}),
            ("orca_removed", False, None),
        ):
            with self.subTest(mode=label):
                self._write_orca_local_exec(include_orca=include_orca, orca_overrides=orca_overrides, lanes=lanes_doc)
                before_bytes = self.ledger_bytes()
                rel_calls: List[List[str]] = []

                def forbid_runner(argv, **kwargs):
                    rel_calls.append(list(argv))
                    raise AssertionError(f"record_worker_report must not invoke worker-release when Orca disabled: {argv}")

                res = exec_local.record_worker_report(
                    submitted_ex,
                    {"dispatch_id": "ctx_n301", "exit_code": 0},
                    ledger=Ledger(self.state),
                    config_dir=self.config_dir,
                    runner=forbid_runner,
                    now=1700000030.0,
                )
                self.assertEqual((res.status, res.reason, res.slot_kept), ("rejected", "remote_a_orca_unconfigured", True))
                self.assertEqual(rel_calls, [])
                self.assertEqual(self.ledger_bytes(), before_bytes)

    def test_rework1_h1_real_spawn_env_flip_and_agent_removal_during_fetch_refused(self) -> None:
        """PR #42 Rework High 1: policy flip during env setup (real subprocess) and agent removal during git fetch must refuse before spawn."""
        import shlex
        # 1a. Real subprocess path (runner=None): policy flips to local_only DURING _scrubbed_worker_env().
        marker = self.root / "spawned_marker.txt"
        fake_orca = self.root / "fake_orca_bin"
        fake_orca.write_text(
            f"#!/bin/sh\necho spawned > {shlex.quote(str(marker))}\n"
            'printf \'{"ok":true,"result":{"dispatchId":"ctx_shouldnot"}}\\n\'\n',
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca)})
        ledger_env = Ledger(str(self.root / "state-rw1-h1-env"))
        orig_env = exec_local._scrubbed_worker_env

        def flip_during_env():
            env = orig_env()
            self._set_repo_policy(local_only=True, repo_class="normal")
            return env

        with patch.object(exec_local, "_scrubbed_worker_env", side_effect=flip_during_env):
            res_env = remote_dispatch.execute_remote(
                self._make_record(node_id="n-rw1-env", task_id="t-rw1-env"),
                placement="remote-a",
                ledger=ledger_env,
                config_dir=self.config_dir,
                runner=None,
                now=1700000000.0,
            )
        self.assertEqual((res_env.status, res_env.submitted, res_env.reason), ("rejected", False, "repo_policy_local_only"))
        self.assertFalse(marker.exists(), "real worker-start subprocess must not spawn after policy flips during env setup")
        # Write-ahead claim settled cleanly by before_submit_point receipt.
        from workro import dispatch as workro_dispatch
        self.assertFalse(workro_dispatch.unresolved_write_ahead(ledger_env.read_events(), "n-rw1-env"))

        # 1b. Codex removed from orca.agents DURING git fetch -> refuses before worker-start.
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "agents": ["codex", "grok"]})
        ledger_ag = Ledger(str(self.root / "state-rw1-h1-agent"))
        removed = [False]

        def remove_codex_during_fetch(argv, **kwargs):
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            if "fetch" in argv and not removed[0]:
                removed[0] = True
                self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "agents": ["grok"]})
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        res_ag = remote_dispatch.execute_remote(
            self._make_record(agent="codex", node_id="n-rw1-ag", task_id="t-rw1-ag"),
            placement="remote-a",
            ledger=ledger_ag,
            config_dir=self.config_dir,
            runner=None,
            git_runner=remove_codex_during_fetch,
            now=1700000000.0,
        )
        self.assertTrue(removed[0])
        self.assertEqual((res_ag.status, res_ag.submitted, res_ag.reason), ("rejected", False, "remote_a_orca_unconfigured"))
        self.assertFalse(marker.exists())
        self.assertEqual(ledger_ag.read_events(), [])

        # 1c. Codex removed from orca.agents DURING _scrubbed_worker_env() -> refuses before real spawn.
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "agents": ["codex", "grok"]})
        ledger_ag2 = Ledger(str(self.root / "state-rw1-h1-agent-env"))

        def remove_codex_during_env():
            env = orig_env()
            self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "agents": ["grok"]})
            return env

        with patch.object(exec_local, "_scrubbed_worker_env", side_effect=remove_codex_during_env):
            res_ag2 = remote_dispatch.execute_remote(
                self._make_record(agent="codex", node_id="n-rw1-ag2", task_id="t-rw1-ag2"),
                placement="remote-a",
                ledger=ledger_ag2,
                config_dir=self.config_dir,
                runner=None,
                now=1700000000.0,
            )
        self.assertEqual((res_ag2.status, res_ag2.submitted, res_ag2.reason), ("rejected", False, "remote_a_orca_unconfigured"))
        self.assertFalse(marker.exists())

    def _hermetic_driver_env(
        self,
        *,
        state_dir: Path,
        repo_root: Path,
        fake_orca: Path,
        name: str,
    ) -> Tuple[Dict[str, str], str]:
        """Build a clean, self-contained env and fixture scripts for real bin/workro-run tests."""
        herm_dir = self.root / f"hermetic-{name}"
        fake_home = herm_dir / "home"
        fake_tmp = herm_dir / "tmp"
        stub_bin = herm_dir / "bin"
        for d in (fake_home, fake_tmp, stub_bin):
            d.mkdir(parents=True, exist_ok=True)
        git_bin = shutil.which("git") or "/usr/bin/git"
        cap_script = stub_bin / "fake-capacity.sh"
        cap_py = (
            "from datetime import datetime, timezone\n"
            "now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
            "print(f'实时余量（阈值 10%，生成于 {now}）')\n"
            "print('通道       账户      关键窗口剩余                                   状态     重置/恢复             来源')\n"
            "print('codex    acct-a1   5 hours 100% · 7 days 80%                可用     -                 实测/remote')\n"
        )
        cap_script.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(cap_py)}\n",
            encoding="utf-8",
        )
        cap_script.chmod(0o755)
        workro_bin = stub_bin / "workro"
        workro_bin.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.path.insert(0, {str(repo_root / 'src')!r})\n"
            "from workro import cli\n"
            "raise SystemExit(cli.main())\n",
            encoding="utf-8",
        )
        workro_bin.chmod(0o755)
        le_doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le_doc["entries"]["orca_cmd"] = str(fake_orca)
        le_doc["entries"]["git_cmd"] = git_bin
        (self.config_dir / "local-exec.json").write_text(json.dumps(le_doc), encoding="utf-8")
        limits_doc = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits_doc["external_procs"] = {"value": 9999, "source": "default-unsourced"}
        limits_doc["max_inflight_dispatches_by_placement"] = {"remote-a": 1}
        (self.config_dir / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")
        path_parts = list(dict.fromkeys([
            str(stub_bin),
            str(Path(sys.executable).parent),
            str(Path(git_bin).parent),
            "/usr/bin",
            "/bin",
        ]))
        env = {
            "PATH": os.pathsep.join(path_parts),
            "HOME": str(fake_home),
            "TMPDIR": str(fake_tmp),
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "WORKRO_STATE_DIR": str(state_dir),
            "WORKRO_CAPACITY_SCRIPT": str(cap_script),
            "PYTHONPATH": str(repo_root / "src"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        return env, "true"

    def test_rework1_h2_real_driver_retry_failed_after_verified_failed_orca_worker_at_cap_one(self) -> None:
        """PR #42 Rework High 2: real bin/workro-run --retry-failed succeeds after verified failed Orca worker releases worker & claim at cap=1."""
        repo_root = Path(__file__).resolve().parents[1]
        driver = repo_root / "bin" / "workro-run"
        run_id = "rw1h2"
        attempt2_sha = self._push_branch_commit(f"workro/{run_id}-impl-attempt-2")
        fake_state = self.root / "fake_orca_state.json"
        fake_state.write_text(json.dumps({"starts": 0, "releases": 0}), encoding="utf-8")
        fake_orca = self.root / "fake_orca_driver"
        fake_orca.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"st_path = pathlib.Path({str(fake_state)!r})\n"
            "st = json.loads(st_path.read_text())\n"
            "args = sys.argv[1:]\n"
            "if args[:3] == ['orchestration', 'worker-start', '--help']:\n"
            "    print('Usage: orca orchestration worker-start --environment <e> --worktree <w> --repo <r> --agent <antigravity|claude|codex|cursor|grok> --model <m> --spec-file <f>')\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['repo', 'list']:\n"
            f"    print(json.dumps({{'ok': True, 'result': {{'repos': [{{'id': {self.REPO_PROJECT_ID!r}, 'path': {str(self.repo_dir)!r}}}]}}}}))\n"
            "    sys.exit(0)\n"
            "if 'worker-start' in args:\n"
            "    st['starts'] += 1\n"
            "    did = f'ctx_rw1h2a{st[\"starts\"]}'\n"
            "    st_path.write_text(json.dumps(st))\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': did}}))\n"
            "    sys.exit(0)\n"
            "if 'worker-show' in args:\n"
            "    did = args[args.index('--dispatch') + 1]\n"
            "    state = 'failed' if did.endswith('a1') else 'succeeded'\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': did, 'state': state, 'waitingOnHuman': False}}))\n"
            "    sys.exit(0)\n"
            "if 'worker-release' in args:\n"
            "    st['releases'] += 1\n"
            "    fail_first = st.pop('fail_next_release', False)\n"
            "    st_path.write_text(json.dumps(st))\n"
            "    if fail_first:\n"
            "        sys.exit(1)\n"
            "    print(json.dumps({'ok': True}))\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-remote-2", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "poll_interval_s": 0.1}, lanes=lanes_doc)
        routing_doc = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing_doc["ratings"] = [
            {
                "id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "implement", "agent": "codex", "family": "openai",
                "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 0,
            },
        ]
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
        env, verify_cmd = self._hermetic_driver_env(
            state_dir=Path(self.state), repo_root=repo_root, fake_orca=fake_orca, name="rw1h2"
        )

        task_file = self.root / "rw1_h2_task.md"
        task_file.write_text("Goal: update src/app.py\n", encoding="utf-8")
        base_cmd = [
            sys.executable, "-B", str(driver),
            "--task-file", str(task_file),
            "--repo", self.REPO,
            "--allowed-file", "src/app.py",
            "--verify", verify_cmd,
            "--data-level", "normal",
            "--title", "feat: rework h2 retry",
            "--config-dir", str(self.config_dir),
            "--state-dir", str(self.state),
            "--run-id", run_id,
            "--base-sha", self.base_sha,
        ]
        # Run 1: attempt 1 fails on Orca and releases worker & claim.
        p1 = subprocess.run(base_cmd, env=env, text=True, capture_output=True, check=False)
        self.assertNotEqual(p1.returncode, 0)
        self.assertIn("orca_worker_failed", p1.stderr)
        self.assertEqual(json.loads(fake_state.read_text())["starts"], 1)
        self.assertEqual(json.loads(fake_state.read_text())["releases"], 1)

        # Run 2 with --retry-failed MUST NOT fail with "writer not confirmed stopped"!
        # It must claim attempt 2, dispatch on codex-remote-2 under cap=1, and collect attempt2_sha.
        p2 = subprocess.run([*base_cmd, "--retry-failed"], env=env, text=True, capture_output=True, check=False)
        self.assertNotIn("writer not confirmed stopped", p2.stderr)
        events = Ledger(self.state).read_events()
        impl_receipts = [e for e in events if e.get("node") == f"{run_id}-impl" and e.get("type") == "receipt"]
        self.assertTrue(
            any(e.get("attempt") == 2 and e.get("status") == "completed" and e.get("commit") == attempt2_sha for e in impl_receipts),
            msg=f"expected attempt 2 completed receipt with {attempt2_sha}; stderr={p2.stderr!r}; receipts={impl_receipts!r}",
        )
        self.assertEqual(json.loads(fake_state.read_text())["starts"], 2)
        self.assertEqual(json.loads(fake_state.read_text())["releases"], 2)

        # Also verify real bin/workro-run --retry-failed resumes a transient release_pending failure:
        # Run 3a fails worker AND fails first worker-release -> release_pending;
        # Run 3b (--retry-failed) retries release first, frees slot & claim, then completes attempt 2 at cap=1!
        run_id_rel = "rw1ma"
        state_rel = self.root / "state-rw1-ma-driver"
        attempt2_sha_rel = self._push_branch_commit(f"workro/{run_id_rel}-impl-attempt-2")
        fake_state.write_text(json.dumps({"starts": 0, "releases": 0, "fail_next_release": True}), encoding="utf-8")
        env_rel = {**env, "WORKRO_STATE_DIR": str(state_rel)}
        cmd_rel = [
            sys.executable, "-B", str(driver),
            "--task-file", str(task_file),
            "--repo", self.REPO,
            "--allowed-file", "src/app.py",
            "--verify", verify_cmd,
            "--data-level", "normal",
            "--title", "feat: rework ma driver retry",
            "--config-dir", str(self.config_dir),
            "--state-dir", str(state_rel),
            "--run-id", run_id_rel,
            "--base-sha", self.base_sha,
        ]
        pr1 = subprocess.run(cmd_rel, env=env_rel, text=True, capture_output=True, check=False)
        self.assertNotEqual(pr1.returncode, 0)
        self.assertTrue(remote_dispatch.has_pending_orca_release(Ledger(str(state_rel)).read_events(), f"{run_id_rel}-impl"))
        pr2 = subprocess.run([*cmd_rel, "--retry-failed"], env=env_rel, text=True, capture_output=True, check=False)
        self.assertNotIn("writer not confirmed stopped", pr2.stderr)
        self.assertNotIn("already_collected", pr2.stderr)
        rel_evs = Ledger(str(state_rel)).read_events()
        self.assertFalse(remote_dispatch.has_pending_orca_release(rel_evs, f"{run_id_rel}-impl"))
        self.assertTrue(
            any(e.get("node") == f"{run_id_rel}-impl" and e.get("type") == "receipt" and e.get("attempt") == 2 and e.get("status") == "completed" and e.get("commit") == attempt2_sha_rel for e in rel_evs),
            msg=f"expected attempt 2 completed after release retry; stderr={pr2.stderr!r}",
        )

    def test_rework1_ma_transient_worker_release_failure_retries_and_operator_override(self) -> None:
        """PR #42 Rework Medium (a): transient worker-release failure records release_pending, retries on next collect/resume, and honors operator_override."""
        from workro import dispatch as workro_dispatch, scheduler as workro_scheduler

        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-remote-2", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        limits_doc = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits_doc["max_inflight_dispatches_by_placement"] = {"remote-a": 1}
        (self.config_dir / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")

        self.intake_plan_claim(item_ref="impl-ma", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-ma")[0], 0)

        def disp_runner(did: str):
            def _run(argv, **kwargs):
                if argv and argv[0] == "git":
                    p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                    return p.returncode, p.stdout, p.stderr
                return 0, json.dumps({"ok": True, "result": {"dispatchId": did}}), ""
            return _run

        self.assertEqual(self.invoke("dispatch", "impl-ma", "--spec-file", str(self.spec_file), runner=disp_runner("ctx_ma01"))[0], 0)

        # Collect #1: worker failed, worker-release fails transiently -> release_pending, slot still occupied, retryable=True!
        calls1: List[List[str]] = []

        def transient_fail_rel(argv, **kwargs):
            calls1.append(list(argv))
            if "worker-show" in argv:
                return 0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_ma01", "state": "failed"}}), ""
            if "worker-release" in argv:
                return 1, "", "transient release failure"
            raise AssertionError(f"unexpected argv: {argv}")

        c1, r1, _ = self.invoke("collect", "impl-ma", runner=transient_fail_rel)
        self.assertEqual((c1, r1[0]["status"], r1[0]["retryable"]), (1, "failed", True))
        evs1 = Ledger(self.state).read_events()
        self.assertTrue(remote_dispatch.has_pending_orca_release(evs1, "impl-ma"))
        self.assertEqual(evs1[-1]["state"], "release_pending")
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(evs1), {"remote-a": 1})

        # Collect #2: MUST retry worker-release (NOT already_collected!), skip worker-show, and free slot & claim!
        calls2: List[List[str]] = []

        def ok_retry_rel(argv, **kwargs):
            calls2.append(list(argv))
            if "worker-release" in argv:
                return 0, "", ""
            raise AssertionError(f"should retry worker-release directly without polling: {argv}")

        c2, r2, _ = self.invoke("collect", "impl-ma", runner=ok_retry_rel)
        self.assertEqual((c2, r2[0]["status"], r2[0]["reason"], r2[0]["retryable"]), (1, "failed", "orca_worker_failed", False))
        self.assertEqual([c[2] for c in calls2], ["worker-release"])
        evs2 = Ledger(self.state).read_events()
        self.assertFalse(remote_dispatch.has_pending_orca_release(evs2, "impl-ma"))
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(evs2), {})
        # Attempt 2 can now be claimed and dispatched under cap=1!
        nc, nr, _ = self.invoke("next")
        self.assertEqual((nc, nr[0]["claimable"], nr[0]["attempt"]), (0, True, 2))
        self.assertEqual(self.route_node("impl-ma")[0], 0)
        d2, dr2, _ = self.invoke("dispatch", "impl-ma", "--spec-file", str(self.spec_file), runner=disp_runner("ctx_ma02"))
        self.assertEqual((d2, dr2[0]["dispatched"], dr2[0]["dispatch_id"]), (0, True, "ctx_ma02"))

        # Operator override frees slot & allows retry when worker-release is permanently unreachable.
        ledger_ov = Ledger(str(self.root / "state-ma-ov"))
        sub_ov = remote_dispatch.execute_remote(
            self._make_record(node_id="n-ma-ov", task_id="t-ma-ov"),
            placement="remote-a",
            ledger=ledger_ov,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_maov1"}}), ""),
            now=1700000000.0,
        )
        remote_dispatch.collect_remote(
            sub_ov,
            ledger=ledger_ov,
            placement="remote-a",
            config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_maov1", "state": "failed"}}), "") if "worker-show" in argv else exec_local.CommandResult(1, "", "gone"),
            now=1700000010.0,
        )
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(ledger_ov.read_events()), {"remote-a": 1})
        self.assertTrue(remote_dispatch.has_pending_orca_release(ledger_ov.read_events(), "n-ma-ov"))
        ledger_ov.append_many([
            remote_dispatch._event(sub_ov, "remote-a", 1700000020.0, "worker_release", sample_ref="ctx_maov1", state="operator_override", status="operator_override", reason="operator_verified_stopped"),
            remote_dispatch._event(sub_ov, "remote-a", 1700000020.0, "release", status="operator_override", reason="operator_verified_stopped", sample_ref="ctx_maov1", branch=sub_ov.branch),
        ])
        evs_ov = ledger_ov.read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(evs_ov), {})
        self.assertFalse(remote_dispatch.has_pending_orca_release(evs_ov, "n-ma-ov"))
        sub_ev_ov = next(e for e in evs_ov if e["type"] == "submit")
        rec_ev_ov = next(e for e in evs_ov if e["type"] == "receipt")
        self.assertFalse(workro_scheduler.is_unconfirmed_writer_receipt(rec_ev_ov, sub_ev_ov, following_events=evs_ov))

    def test_rework1_mb_legacy_attempt2_suffix_binding_collected_for_reading(self) -> None:
        """PR #42 Rework Medium (b): attempt-2 submit written with legacy `orca_env:<env>:attempt_task` format is accepted for reading."""
        real_sha = self._push_branch_commit("workro/t-leg2-attempt-2")
        ledger = Ledger(str(self.root / "state-rw1-mb"))
        ledger.append({
            "type": "submit", "node": "n-leg2", "graph": "t-leg2", "feature": "t-leg2",
            "node_type": "implement", "placement": "remote-a", "lane": "codex-remote",
            "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1",
            "family": "openai", "attempt": 2, "fence": 2, "repo": self.REPO, "sha": self.base_sha,
            "branch": "workro/t-leg2-attempt-2", "sample_ref": "ctx_leg201",
            "state": "submitted", "status": "submitted",
            "reason": "orca_env:remote-a-env:attempt_task",
            "timestamp": 1700000000.0,
        })
        ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="codex-remote", node_id="n-leg2", task_id="t-leg2", attempt_id=2,
            dispatch_id="ctx_leg201", branch="workro/t-leg2-attempt-2", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
            family="openai", fence=2, target_repo_key=self.REPO, base_sha=self.base_sha,
        )

        def ok_runner(argv, **kwargs):
            if "worker-show" in argv:
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_leg201", "state": "succeeded"}}), "")
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            raise AssertionError(f"unexpected argv: {argv}")

        cres = remote_dispatch.collect_remote(
            ex, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=ok_runner, now=1700000010.0
        )
        self.assertEqual((cres.outcome, cres.commit, cres.branch), ("pushed", real_sha, "workro/t-leg2-attempt-2"))

    def test_rework1_md_submit_preflight_stops_git_commands_after_budget_expires(self) -> None:
        """PR #42 Rework Medium (d): cursor_cloud._verify_remote_rules_digest checks deadline before each git subprocess."""
        ledger = Ledger(str(self.root / "state-rw1-md"))
        now_m = [300.0]  # deadline = 310.0
        git_subcommands: List[Tuple[str, Any]] = []
        start_calls: List[List[str]] = []

        def slow_init_git(argv, **kwargs):
            subcmd = next((tok for tok in argv[1:] if tok in ("init", "fetch", "rev-parse", "ls-tree", "cat-file", "ls-remote")), argv[1])
            git_subcommands.append((subcmd, kwargs.get("timeout")))
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            if subcmd == "init":
                now_m[0] = 311.0  # budget expires during git init -> git fetch/rev-parse/ls-tree MUST NOT start!
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        res = remote_dispatch.execute_remote(
            self._make_record(node_id="n-rw1-md", task_id="t-rw1-md"),
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            timeout_s=10.0,
            runner=lambda argv, **kw: (start_calls.append(list(argv)), exec_local.CommandResult(0, "{}", ""))[1],
            git_runner=slow_init_git,
            now=1700000000.0,
            monotonic=lambda: now_m[0],
        )
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "orca_submit_timeout"))
        self.assertEqual([cmd for cmd, _ in git_subcommands], ["init"])
        self.assertEqual(start_calls, [])
        self.assertEqual(ledger.read_events(), [])

    def test_rework2_item1_policy_flip_during_orca_config_read_refused_before_spawn(self) -> None:
        """PR #42 Rework Round 2 Item 1: repo-policy flip during final gate's Orca config read is caught before real subprocess spawn."""
        marker = self.root / "rw2_item1_spawned.marker"
        fake_orca = self.root / "fake-orca-rw2-item1"
        fake_orca.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('spawned\\n', encoding='utf-8')\n"
            "print(json.dumps({'ok': True, 'result': {'dispatchId': 'ctx_rw2i1'}}))\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca)})

        events_order: List[str] = []
        orig_load_orca = remote_dispatch.orca_remote.load_orca_remote_config
        orig_policy_snap = remote_dispatch._repo_policy_snapshot
        orig_run_wait = remote_dispatch._run_wait
        state_dir = self.root / "state-rw2-i1"
        ledger = Ledger(str(state_dir))
        flipped = [False]

        def flip_during_final_orca_read(*args, **kwargs):
            events_order.append("load_orca_config")
            res = orig_load_orca(*args, **kwargs)
            # Flip repo-policy.json to local_only during the final pre-spawn gate's Orca config read
            # (after write_ahead claim is already recorded, right before worker-start spawn).
            if not flipped[0] and any(e.get("type") == "claim" and e.get("state") == "write_ahead" for e in ledger.read_events()):
                flipped[0] = True
                self._set_repo_policy(local_only=True)
            return res

        def track_policy_snap(*args, **kwargs):
            events_order.append("repo_policy_snapshot")
            return orig_policy_snap(*args, **kwargs)

        def track_run_wait(*args, **kwargs):
            events_order.append("run_wait")
            return orig_run_wait(*args, **kwargs)

        with patch.object(remote_dispatch.orca_remote, "load_orca_remote_config", side_effect=flip_during_final_orca_read), \
             patch.object(remote_dispatch, "_repo_policy_snapshot", side_effect=track_policy_snap), \
             patch.object(remote_dispatch, "_run_wait", side_effect=track_run_wait):
            res = remote_dispatch.execute_remote(
                self._make_record(node_id="n-rw2-i1", task_id="t-rw2-i1"),
                placement="remote-a",
                ledger=ledger,
                config_dir=self.config_dir,
                runner=None,  # real subprocess path
                now=1700000000.0,
            )

        self.assertTrue(flipped[0], "expected repo-policy flip during final gate Orca config read")
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "repo_policy_local_only"))
        self.assertFalse(marker.exists(), "worker-start subprocess MUST NOT spawn after policy flip during Orca config read")
        self.assertNotIn("run_wait", events_order)
        # Verify repo_policy_snapshot ran strictly AFTER the final load_orca_config call.
        self.assertEqual(events_order[-2:], ["load_orca_config", "repo_policy_snapshot"])
        evs = ledger.read_events()
        self.assertEqual([e["type"] for e in evs], ["claim", "receipt"])
        self.assertEqual(evs[-1]["state"], "before_submit_point")

    def test_rework2_item2_crash_after_worker_release_recovered_idempotently(self) -> None:
        """PR #42 Rework Round 2 Item 2: kill right after durable worker_release=released recovers idempotently on load, collect, next, and --retry-failed."""
        from workro import dispatch as workro_dispatch

        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "codex-remote-2", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        limits_doc = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits_doc["max_inflight_dispatches_by_placement"] = {"remote-a": 1}
        (self.config_dir / "limits.json").write_text(json.dumps(limits_doc), encoding="utf-8")

        def disp_runner(did: str):
            def _run(argv, **kwargs):
                if argv and argv[0] == "git":
                    p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                    return p.returncode, p.stdout, p.stderr
                return 0, json.dumps({"ok": True, "result": {"dispatchId": did}}), ""
            return _run

        def _seed_crashed_after_worker_release(state_path: Path, item_ref: str, did: str, *, include_failed_receipt: bool) -> None:
            self.state = str(state_path)
            self.intake_plan_claim(item_ref=item_ref, owned_files=["src/app.py"])
            self.assertEqual(self.route_node(item_ref)[0], 0)
            self.assertEqual(
                self.invoke("dispatch", item_ref, "--spec-file", str(self.spec_file), runner=disp_runner(did))[0],
                0,
            )
            ld = Ledger(self.state)
            sub_ev = next(e for e in reversed(ld.read_events()) if e.get("type") == "submit" and e.get("node") == item_ref)
            base = {
                k: sub_ev[k]
                for k in ("node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest")
                if k in sub_ev
            }
            if include_failed_receipt:
                ld.append({**base, "type": "receipt", "state": "failed", "status": "failed", "reason": "orca_worker_failed", "exit_code": 1, "timestamp": 1700000010.0})
            # Simulate SIGKILL immediately after durable worker_release=released, before release(attempt_failed).
            ld.append({**base, "type": "worker_release", "state": "released", "status": "released", "reason": "released", "exit_code": 0, "timestamp": 1700000011.0})

        # Subcase A1: worker_release=released after receipt(failed), missing release(attempt_failed) -> collect recovers once (no Orca CLI call!), second collect returns already_collected.
        state_a1 = self.root / "state-rw2-i2-a1"
        _seed_crashed_after_worker_release(state_a1, "impl-rw2a1", "ctx_rw2a1", include_failed_receipt=True)
        c1, r1, _ = self.invoke("collect", "impl-rw2a1", runner=lambda argv, **kw: (_ for _ in ()).throw(AssertionError(f"unexpected CLI call: {argv}")))
        self.assertEqual((c1, r1[0]["status"], r1[0]["outcome"], r1[0]["reason"]), (1, "failed", "failed", "orca_worker_failed"))
        evs_a1 = Ledger(str(state_a1)).read_events()
        self.assertEqual(sum(1 for e in evs_a1 if e.get("type") == "release" and e.get("status") == "attempt_failed"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(evs_a1), {})
        # Second collect MUST return already_collected with zero new events appended.
        c2, r2, _ = self.invoke("collect", "impl-rw2a1", runner=lambda argv, **kw: (_ for _ in ()).throw(AssertionError(f"unexpected CLI call: {argv}")))
        self.assertEqual((c2, r2[0]["reason"]), (1, "already_collected"))
        self.assertEqual(len(Ledger(str(state_a1)).read_events()), len(evs_a1))
        # And next now claims attempt 2!
        nc1, nr1, _ = self.invoke("next")
        self.assertEqual((nc1, nr1[0]["claimable"], nr1[0]["attempt"]), (0, True, 2))

        # Subcase A2: direct `workro next` without calling `collect` first recovers idempotently once and claims attempt 2.
        state_a2 = self.root / "state-rw2-i2-a2"
        _seed_crashed_after_worker_release(state_a2, "impl-rw2a2", "ctx_rw2a2", include_failed_receipt=True)
        nc2, nr2, _ = self.invoke("next")
        self.assertEqual((nc2, nr2[0]["claimable"], nr2[0]["attempt"]), (0, True, 2))
        self.assertEqual(remote_dispatch.reconcile_released_orca_failures(Ledger(str(state_a2))), 0)

        # Subcase B: durable worker_release=released WITHOUT BOTH receipt(failed) AND release(attempt_failed) -> completes both once, frees slot & claim, and claims attempt 2.
        state_b = self.root / "state-rw2-i2-b"
        _seed_crashed_after_worker_release(state_b, "impl-rw2b", "ctx_rw2b1", include_failed_receipt=False)
        nc3, nr3, _ = self.invoke("next")
        self.assertEqual((nc3, nr3[0]["claimable"], nr3[0]["attempt"]), (0, True, 2))
        evs_b = Ledger(str(state_b)).read_events()
        self.assertEqual(sum(1 for e in evs_b if e.get("type") == "receipt" and e.get("status") == "failed"), 1)
        self.assertEqual(sum(1 for e in evs_b if e.get("type") == "release" and e.get("status") == "attempt_failed"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_placement(evs_b), {})
        self.assertEqual(remote_dispatch.reconcile_released_orca_failures(Ledger(str(state_b))), 0)

        # Subcase C: real bin/workro-run --retry-failed at cap=1 recovers from ledger killed right after worker_release=released and completes attempt 2!
        repo_root = Path(__file__).resolve().parents[1]
        driver = repo_root / "bin" / "workro-run"
        run_id = "rw2i2c"
        impl_id = f"{run_id}-impl"
        state_c = self.root / "state-rw2-i2-c"
        attempt2_sha = self._push_branch_commit(f"workro/{impl_id}-attempt-2")
        fake_state = self.root / "fake-orca-rw2i2c-state.json"
        fake_state.write_text(json.dumps({"starts": 0, "releases": 0}), encoding="utf-8")
        fake_orca = self.root / "fake-orca-rw2i2c"
        fake_orca.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            f"sf = pathlib.Path({str(fake_state)!r})\n"
            "st = json.loads(sf.read_text(encoding='utf-8'))\n"
            "args = sys.argv[1:]\n"
            "if '--help' in args:\n"
            "    print('--environment --worktree --repo --agent --model --spec-file antigravity claude codex cursor grok'); sys.exit(0)\n"
            "if args[:2] == ['repo', 'list']:\n"
            f"    print(json.dumps({{'ok': True, 'result': {{'repos': [{{'id': {self.REPO_PROJECT_ID!r}, 'path': {str(self.repo_dir)!r}}}]}}}})); sys.exit(0)\n"
            "if 'worker-start' in args:\n"
            "    st['starts'] += 1; sf.write_text(json.dumps(st), encoding='utf-8')\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': f'ctx_rw2c{st[\"starts\"]}'}})); sys.exit(0)\n"
            "if 'worker-show' in args:\n"
            "    did = args[args.index('--dispatch') + 1]\n"
            "    print(json.dumps({'ok': True, 'result': {'dispatchId': did, 'state': 'succeeded'}})); sys.exit(0)\n"
            "if 'worker-release' in args:\n"
            "    st['releases'] += 1; sf.write_text(json.dumps(st), encoding='utf-8')\n"
            "    print(json.dumps({'ok': True})); sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)
        self._write_orca_local_exec(orca_overrides={"command": str(fake_orca), "poll_interval_s": 0.1}, lanes=lanes_doc)
        routing_doc = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing_doc["ratings"] = [
            {
                "id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-sol/high",
                "task_type": "implement", "agent": "codex", "family": "openai",
                "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 0,
            },
        ]
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
        env, verify_cmd = self._hermetic_driver_env(
            state_dir=state_c, repo_root=repo_root, fake_orca=fake_orca, name="rw2i2c"
        )
        _seed_crashed_after_worker_release(state_c, impl_id, "ctx_rw2c0", include_failed_receipt=True)

        task_file = self.root / "rw2_i2_task.md"
        task_file.write_text("Goal: update src/app.py\n", encoding="utf-8")
        p = subprocess.run(
            [
                sys.executable, "-B", str(driver),
                "--task-file", str(task_file),
                "--repo", self.REPO,
                "--allowed-file", "src/app.py",
                "--verify", verify_cmd,
                "--data-level", "normal",
                "--title", "feat: rework2 i2 driver recovery",
                "--config-dir", str(self.config_dir),
                "--state-dir", str(state_c),
                "--run-id", run_id,
                "--base-sha", self.base_sha,
                "--retry-failed",
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotIn("writer not confirmed stopped", p.stderr)
        self.assertNotIn("already_collected", p.stderr)
        evs_c = Ledger(str(state_c)).read_events()
        self.assertEqual(
            sum(1 for e in evs_c if e.get("node") == impl_id and e.get("type") == "release" and e.get("status") == "attempt_failed"),
            1,
            msg=f"expected attempt_failed release; stderr={p.stderr!r}",
        )
        self.assertTrue(
            any(e.get("node") == impl_id and e.get("type") == "receipt" and e.get("attempt") == 2 and e.get("status") == "completed" and e.get("commit") == attempt2_sha for e in evs_c),
            msg=f"expected attempt 2 completed with {attempt2_sha}; stderr={p.stderr!r}",
        )
        self.assertEqual(json.loads(fake_state.read_text())["starts"], 1)
        self.assertEqual(json.loads(fake_state.read_text())["releases"], 1)

    def test_rework2_item3_agy_rework_rules_timeout_matches_origin_main(self) -> None:
        """PR #42 Rework Round 2 Item 3: cursor_cloud._verify_remote_rules_digest & Agy rework path match origin/main (no deadline_exceeded regression)."""
        import inspect
        from workro import cursor_cloud, rule_bundle

        local_rules_digest = rule_bundle.rules_digest(self.repo_dir)

        # Original cursor_cloud._verify_remote_rules_digest signature must remain unchanged from origin/main.
        params = list(inspect.signature(cursor_cloud._verify_remote_rules_digest).parameters)
        self.assertNotIn("deadline", params)
        self.assertNotIn("monotonic", params)

        # Configure Agy remote-a path (local_exec remote_dispatch + worktree).
        fake_script = self.root / "fake-agy-rw2i3.sh"
        fake_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_script.chmod(0o755)
        le_doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le_doc["remote_dispatch"] = {
            "script": str(fake_script),
            "host": "synth-host",
            "worktree": f"id:proj-agy::{self.repo_dir}",
            "where": "cloud",
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(le_doc), encoding="utf-8")
        routing_doc = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing_doc["ratings"].append({
            "id": "impl-agy", "source": "synthetic", "task_type": "implement",
            "agent": "agy", "family": "google", "group": "google",
            "model": "gemini-2.5-pro", "effort": "high", "priority": 2,
        })
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")

        rework_sha = self._push_branch_commit("workro/t-rw2-agy")
        ledger = Ledger(str(self.root / "state-rw2-i3"))
        ledger.append_many([
            {
                "type": "submit", "node": "n-rw2-agy", "graph": "t-rw2-agy", "feature": "t-rw2-agy",
                "node_type": "implement", "placement": "remote-a", "lane": "agy-remote",
                "agent": "agy", "model": "gemini-2.5-pro", "effort": "high", "account": "acct-g1",
                "family": "google", "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
                "branch": "workro/t-rw2-agy", "sample_ref": "term_agy_1", "state": "submitted", "status": "submitted",
                "timestamp": 1700000000.0,
            },
            {
                "type": "receipt", "node": "n-rw2-agy", "graph": "t-rw2-agy", "feature": "t-rw2-agy",
                "node_type": "implement", "placement": "remote-a", "lane": "agy-remote",
                "agent": "agy", "model": "gemini-2.5-pro", "effort": "high", "account": "acct-g1",
                "family": "google", "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
                "branch": "workro/t-rw2-agy", "sample_ref": "term_agy_1", "state": "completed", "status": "completed",
                "exit_code": 0, "commit": rework_sha, "timestamp": 1700000005.0,
            },
            {
                "type": "reject", "node": "n-rw2-agy", "graph": "t-rw2-agy", "feature": "t-rw2-agy",
                "node_type": "implement", "attempt": 1, "fence": 1, "commit": rework_sha,
                "reason": "review_rework", "timestamp": 1700000006.0,
            },
        ])

        rec = exec_local.validate_dispatch(
            {
                "node_id": "n-rw2-agy", "task_id": "t-rw2-agy", "attempt_id": 2,
                "lane": "agy-remote", "agent": "agy", "model": "gemini-2.5-pro", "effort": "high",
                "account_handle": "acct-g1", "target_repo_key": self.REPO, "base_sha": rework_sha,
                "owned_files": ["src/app.py"], "spec_text": "Rework app", "node_type": "implement",
                "family": "google", "fence": 2, "rules_digest": local_rules_digest,
            },
            config_dir=self.config_dir,
        )

        # Simulate clock jumping past timeout_s during git init and git fetch timing out on Agy rework:
        # On bc3a1ab, cursor_cloud._verify_remote_rules_digest aborted with deadline_exceeded;
        # matching origin/main, Agy rework MUST still run git fetch and return rules_file_unreadable.
        now_m = [100.0]
        git_cmds: List[str] = []

        def preflight_ok_runner(argv, **kwargs):
            if argv and argv[0] == "ssh":
                return exec_local.CommandResult(0, f"WORKRO_OK\n{local_rules_digest}\n", "")
            raise AssertionError(f"dispatch script must not launch on rules check failure: {argv}")

        def timeout_git_runner(argv, **kwargs):
            subcmd = next((tok for tok in argv[1:] if tok in ("init", "fetch", "rev-parse", "ls-tree", "cat-file", "ls-remote")), argv[1])
            git_cmds.append(subcmd)
            if subcmd == "init":
                now_m[0] = 200.0  # exceeds 10s budget
            if subcmd == "fetch":
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout", 1.0))
            p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True, check=False)
            return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)

        res = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            handover={"node": "n-rw2-agy", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=preflight_ok_runner,
            git_runner=timeout_git_runner,
            timeout_s=10.0,
            now=1700000010.0,
            monotonic=lambda: now_m[0],
        )
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "rules_file_unreadable"))
        self.assertIn("fetch", git_cmds)
        self.assertNotEqual(res.reason, "deadline_exceeded")

    def test_issue41_orca_remote_validates_qualified_launch_model_with_lane(self) -> None:
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "codex-remote", "agent": "codex", "account_lane": "codex",
                    "placement": "remote-a", "priority": 0, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                }
            ],
        }
        self._write_orca_local_exec(lanes=lanes_doc)
        cfg_doc = json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))
        cfg_doc["gateway_prefix"] = "acme-gw"
        (self.config_dir / "config.json").write_text(json.dumps(cfg_doc), encoding="utf-8")
        (self.config_dir / "keyallow-map.json").write_text(
            json.dumps({"lanes": {"codex": "codex", "grok": "grok"}}),
            encoding="utf-8",
        )
        valid_qualified = "acme-gw/codex/gpt-5.4-high"
        rec_ok = dataclasses.replace(
            self._make_record(node_id="n-i41-orca-ok", task_id="t-i41-orca"),
            launch_model=valid_qualified,
        )
        orca_calls: List[List[str]] = []

        def fake_orca_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                p = subprocess.run(argv, cwd=kwargs.get("cwd"), env=kwargs.get("env"), capture_output=True, text=True)
                return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)
            orca_calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_i41orca"}}), "")

        ledger_ok = Ledger(str(self.root / "state-i41-orca-ok"))
        res_ok = remote_dispatch.execute_remote(
            rec_ok, placement="remote-a", ledger=ledger_ok,
            config_dir=self.config_dir, runner=fake_orca_runner, now=1700001420.0,
        )
        self.assertEqual((res_ok.status, res_ok.submitted), ("submitted", True))
        self.assertEqual(len(orca_calls), 1)
        self.assertEqual(orca_calls[0][orca_calls[0].index("--model") + 1], valid_qualified)

        orca_calls.clear()
        ledger_bad = Ledger(str(self.root / "state-i41-orca-bad"))
        res_bad = remote_dispatch.execute_remote(
            dataclasses.replace(rec_ok, node_id="n-i41-orca-bad", launch_model="acme-gw/grok/gpt-5.4-high"),
            placement="remote-a", ledger=ledger_bad,
            config_dir=self.config_dir, runner=fake_orca_runner, now=1700001430.0,
        )
        self.assertEqual((res_bad.status, res_bad.submitted, res_bad.reason), ("rejected", False, "invalid_launch_model"))
        self.assertEqual(orca_calls, [])
        self.assertEqual(ledger_bad.read_events(), [])

    def test_orca_remote_a_pins_mutable_main_base_to_recorded_sha_when_main_advances(self) -> None:
        # PR #56 review Finding 1: Orca remote-a path must pin its worker-start spec base
        # to the recorded dispatch.base_sha even when orca.base / node["base"] is "main"
        # and origin/main has already advanced with out-of-scope commits.
        git_home = self.root / "git-home-orca-drift"
        git_home.mkdir()
        git_env = {
            **os.environ,
            "HOME": str(git_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
        }

        def run_git(cwd: Path, *args: str) -> str:
            p = subprocess.run(["git", "-C", str(cwd), *args], env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, f"git {args} failed: {p.stderr}")
            return p.stdout.strip()

        recorded_base = self.base_sha
        run_git(self.bare_remote, "config", "uploadpack.allowReachableSHA1InWant", "true")
        run_git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        # Ensure bare_remote has refs/heads/main at recorded_base, then advance origin/main.
        run_git(self.repo_dir, "push", "-q", "-f", str(self.bare_remote), "HEAD:refs/heads/main")

        upstream = self.root / "orca-upstream-advance"
        subprocess.run(["git", "clone", "-q", str(self.bare_remote), str(upstream)], env=git_env, check=True)
        (upstream / "pr48_unrelated.py").write_text("pr48 = 1\n", encoding="utf-8")
        run_git(upstream, "add", "pr48_unrelated.py")
        run_git(upstream, "commit", "-q", "-m", "merge #48")
        (upstream / "pr17_unrelated.py").write_text("pr17 = 1\n", encoding="utf-8")
        run_git(upstream, "add", "pr17_unrelated.py")
        run_git(upstream, "commit", "-q", "-m", "merge #17")
        moved_main_sha = run_git(upstream, "rev-parse", "HEAD")
        run_git(upstream, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.assertNotEqual(moved_main_sha, recorded_base)

        # Configure orca.base = "main" (mutable branch) and dispatch with base_sha = recorded_base.
        self._write_orca_local_exec(orca_overrides={"base": "main"})
        orca_calls: List[List[str]] = []

        def fake_orca_runner(argv, **kwargs):
            orca_calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_orcapin1"}}), "")

        ledger = Ledger(str(self.root / "state-orca-pin"))
        rec = self._make_record(node_id="n-orca-pin", task_id="t-orca-pin")
        res = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            node={"base": "main"},
            config_dir=self.config_dir,
            runner=fake_orca_runner,
            now=1700001500.0,
        )
        self.assertEqual((res.status, res.submitted), ("submitted", True))
        self.assertEqual(len(orca_calls), 1)
        spec_path = Path(orca_calls[0][orca_calls[0].index("--spec-file") + 1])
        spec_text = spec_path.read_text(encoding="utf-8")
        self.assertIn(f"- Base ref/commit: {recorded_base}", spec_text)
        self.assertNotIn(moved_main_sha, spec_text)
        self.assertNotIn("- Base ref/commit: main", spec_text)

        sub_ev = next(e for e in ledger.read_events() if e["type"] == "submit" and e["node"] == "n-orca-pin")
        self.assertEqual(sub_ev["sha"], recorded_base)

        # Simulate Orca worker branching from the pinned Base ref/commit in worker_spec,
        # modifying only allowed file src/app.py, pushing, and running accept_remote_writer.
        worker_clone = self.root / "orca-worker-clone"
        subprocess.run(["git", "clone", "-q", str(self.bare_remote), str(worker_clone)], env=git_env, check=True)
        run_git(worker_clone, "checkout", "-q", "-b", "workro/t-orca-pin", recorded_base)
        (worker_clone / "src" / "app.py").write_text("print('orca pinned fix')\n", encoding="utf-8")
        run_git(worker_clone, "add", "src/app.py")
        run_git(worker_clone, "commit", "-q", "-m", "orca in-scope fix")
        tip_sha = run_git(worker_clone, "rev-parse", "HEAD")
        run_git(worker_clone, "push", "-q", "origin", "HEAD:refs/heads/workro/t-orca-pin")

        acc = exec_local.accept_remote_writer(
            state_dir=str(self.root / "state-orca-pin"),
            config_dir=str(self.config_dir),
            repo_key=self.REPO,
            branch="workro/t-orca-pin",
            expected_base=recorded_base,
            tip_sha=tip_sha,
            allowed_files=["src/app.py"],
            verify_commands=[[sys.executable, "-c", "print('ok')"]],
            timeout_s=30.0,
            ledger=ledger,
            node="n-orca-pin",
        )
        self.assertTrue(acc.accepted, acc.decision)
        self.assertEqual(acc.reason, "ok")
        self.assertEqual((acc.decision["changed_files"], acc.decision["out_of_scope_files"]), (1, 0))

        # Negative controls: invalid/missing dispatch.base_sha -> missing_base_sha; conflicting 40-hex node["base"] -> base_mismatch.
        for bad_sha in (None, "main", "0" * 40):
            with self.subTest(bad_sha=bad_sha):
                orca_calls.clear()
                ledger_b = Ledger(str(self.root / f"state-orca-bad-{str(bad_sha)[:6]}"))
                bad_rec = dataclasses.replace(rec, node_id="n-orca-bad", task_id="t-orca-bad", base_sha=bad_sha)
                res_b = remote_dispatch.execute_remote(
                    bad_rec, placement="remote-a", ledger=ledger_b,
                    config_dir=self.config_dir, runner=fake_orca_runner, now=1700001510.0,
                )
                self.assertEqual((res_b.status, res_b.submitted, res_b.reason), ("rejected", False, "missing_base_sha"))
                self.assertEqual(orca_calls, [])
                self.assertEqual(ledger_b.read_events(), [])

        orca_calls.clear()
        other_sha = "1" * 40 if recorded_base != "1" * 40 else "2" * 40
        ledger_m = Ledger(str(self.root / "state-orca-mis"))
        res_m = remote_dispatch.execute_remote(
            dataclasses.replace(rec, node_id="n-orca-mis", task_id="t-orca-mis"),
            placement="remote-a",
            ledger=ledger_m,
            node={"base": other_sha},
            config_dir=self.config_dir,
            runner=fake_orca_runner,
            now=1700001520.0,
        )
        self.assertEqual((res_m.status, res_m.submitted, res_m.reason), ("rejected", False, "base_mismatch"))
        self.assertEqual(orca_calls, [])
        self.assertEqual(ledger_m.read_events(), [])


if __name__ == "__main__":
    unittest.main()
