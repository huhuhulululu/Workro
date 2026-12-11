"""Unit and negative tests for workro.exec_local (stdlib unittest only, 100% offline).

All external commands (orca, git, ps, capacity, audit entry, non-repo entry)
route through one fake injectable runner; no network, real remotes, or real Orca.
"""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from tests import config_test_dir

from workro import exec_local, orca_probe, schema
from workro.exec_local import (
    CommandResult,
    DispatchRecord,
    ExecLocalError,
    LANE_AUDIT,
    LANE_IMPLEMENT,
    LANE_NON_REPO,
    check_local_saturation,
    execute_local,
    load_lanes_config,
    load_local_exec_config,
    _extract_error_code,
    parse_dispatch_id,
    record_worker_report,
    validate_dispatch,
    verdict_path_for,
)
from workro.ledger import Ledger
from workro.scheduler import Scheduler

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "exec_local"
BASE_SHA = "a" * 40
TIP_SHA = "b" * 40
DIFF_SHA256 = "c" * 64
PLAN_SHA256 = "d" * 64
SYNTH_PROJECT_ID = "proj_synth_demo_01"

TEST_ALLOWED_MODELS: Dict[str, tuple] = {
    "codex": ("gpt-5.4", "gpt-5.3-codex"),
    "grok": ("grok-4", "grok-3"),
    "cursor": ("composer-2.5",),
    "agy": ("gemini-2.5-pro", "claude-sonnet-4-6"),
    "claude": ("claude-sonnet-4-6",),
}

TEST_ROUTING_DOC: Dict[str, Any] = {
    "ratings": [
        {"id": "r-codex-1", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
        {"id": "r-codex-2", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.3-codex", "effort": "high", "priority": 1},
        {"id": "r-grok-1", "source": "owner line", "task_type": "review", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 0},
        {"id": "r-cursor-1", "source": "owner line", "task_type": "implement", "agent": "cursor", "family": "cursor", "group": "cursor", "model": "composer-2.5", "effort": "high", "priority": 0},
        {"id": "r-agy-1", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "google", "group": "google", "model": "gemini-2.5-pro", "effort": "high", "priority": 0},
        {"id": "r-agy-2", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 1},
        {"id": "r-claude-1", "source": "owner line", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 0},
    ],
    "groups": {"openai": ["openai"], "xai": ["xai"], "cursor": ["cursor"], "google": ["google"], "anthropic": ["anthropic"]},
    "group_members": {},
}

# Assemble synthetic secret payloads from fragments so repo boundary scanners never flag literals.
_SYNTHETIC_SK = "sk" + "-placeholder1234567890"
_SYNTHETIC_GH = "gh" + "p_placeholder1234567890abcdef"
_SYNTHETIC_EMAIL = "user-a" + "@" + "example.invalid"


def _orca_workers_json(local_active: int = 1, remote_active: int = 1, exited_local: int = 1) -> str:
    workers: List[Dict[str, Any]] = []
    for i in range(local_active):
        workers.append({
            "dispatchId": f"ctx_local_active_{i + 1:04d}",
            "taskId": f"task_{i + 1:04d}",
            "state": "ready",
            "liveness": "live",
            "terminalState": "active",
            "host": "local",
        })
    for i in range(remote_active):
        workers.append({
            "dispatchId": f"ctx_remote_active_{i + 1:04d}",
            "taskId": f"task_r_{i + 1:04d}",
            "state": "ready",
            "liveness": "live",
            "terminalState": "active",
            "host": "remote-a",
        })
    for i in range(exited_local):
        workers.append({
            "dispatchId": f"ctx_local_exited_{i + 1:04d}",
            "taskId": f"task_e_{i + 1:04d}",
            "state": "succeeded",
            "liveness": "exited",
            "terminalState": "released",
            "host": "local",
        })
    return json.dumps({"ok": True, "result": {"workers": workers}})


def _ps_outputs(external_procs: int = 2) -> tuple:
    comm_lines = ["100 S launchd", "101 S python3"]
    args_lines = ["100 /sbin/launchd", "101 python3 -m http.server"]
    for i in range(external_procs):
        pid = 2000 + i
        comm_lines.append(f"{pid} S claude")
        args_lines.append(f"{pid} claude -p task-{i}")
    return "\n".join(comm_lines) + "\n", "\n".join(args_lines) + "\n"


def _make_valid_dispatch(base_lane: str = LANE_IMPLEMENT, **overrides: Any) -> Dict[str, Any]:
    if base_lane == LANE_IMPLEMENT:
        rec: Dict[str, Any] = {
            "node_id": "n-impl-1",
            "task_id": "task-demo-1",
            "attempt_id": 1,
            "lane": LANE_IMPLEMENT,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account_handle": "acct-a1",
            "target_repo_key": "owner/demo-repo",
            "base_sha": BASE_SHA,
            "owned_files": ["src/app.py", "tests/test_app.py"],
            "spec_text": "Implement bounded change in src/app.py.",
        }
    elif base_lane == LANE_AUDIT:
        rec = {
            "node_id": "n-rev-1",
            "task_id": "task-demo-1",
            "attempt_id": 1,
            "lane": LANE_AUDIT,
            "agent": "grok",
            "model": "grok-4",
            "effort": "high",
            "account_handle": "acct-b1",
            "target_repo_key": "owner/demo-repo",
            "base_sha": BASE_SHA,
            "owned_files": [],
            "spec_text": "Audit diff read-only against base.",
        }
    else:
        rec = {
            "node_id": "n-nonrepo-1",
            "task_id": "task-demo-2",
            "attempt_id": 1,
            "lane": LANE_NON_REPO,
            "agent": "grok",
            "model": "grok-4",
            "effort": "medium",
            "account_handle": "acct-b1",
            "target_repo_key": None,
            "base_sha": None,
            "owned_files": [],
            "spec_text": "Run local non-repo diagnostic check.",
        }
    rec.update(overrides)
    return rec


class _FakeEnv:
    """Offline temp harness: WORKRO_STATE_DIR, WORKRO_CONFIG_DIR, fake target repo, fake entries."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.state_dir = self.root / "state"
        self.config_dir = self.root / "config"
        self.repo_dir = self.root / "repos" / "demo-repo"
        self.bin_dir = self.root / "bin"
        self.state_dir.mkdir(parents=True)
        self.config_dir.mkdir(parents=True)
        (self.repo_dir / ".git").mkdir(parents=True)
        (self.repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        self.bin_dir.mkdir(parents=True)

        self.non_repo_script = self.bin_dir / "non-repo-entry.sh"
        self.non_repo_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        self.ledger = Ledger(str(self.state_dir))
        self.write_lanes()
        self.write_exec_config()
        (self.config_dir / "routing.json").write_text(json.dumps(TEST_ROUTING_DOC), encoding="utf-8")
        (self.config_dir / "limits.json").write_text(
            json.dumps({
                "freshness_s": {"value": 600},
                "local_workers": {"value": [2, 3]},
                "external_procs": {"value": 12},
            }),
            encoding="utf-8",
        )

    def write_lanes(self, lanes: Optional[List[Dict[str, Any]]] = None) -> Path:
        if lanes is None:
            doc = json.loads((FIXTURES_DIR / "lanes.example.json").read_text(encoding="utf-8"))
            for item in doc["lanes"]:
                if item.get("id") == LANE_AUDIT:
                    item["entry"] = "orca orchestration worker-start"
                    item["submit_point"] = "orca_worker_start_invoked"
                elif item.get("id") == LANE_NON_REPO:
                    item["entry"] = str(self.non_repo_script)
        else:
            doc = {"lanes": lanes}
        path = self.config_dir / "lanes.json"
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return path

    def write_exec_config(
        self,
        *,
        repos: Optional[Dict[str, str]] = None,
        entries: Optional[Dict[str, Any]] = None,
        repo_selectors: Optional[Dict[str, str]] = None,
        worktree_selectors: Optional[Dict[str, str]] = None,
        agents: Optional[Dict[str, str]] = None,
    ) -> Path:
        doc: Dict[str, Any] = {
            "repos": {"owner/demo-repo": str(self.repo_dir)} if repos is None else repos,
            "repo_selectors": {"owner/demo-repo": f"id:{SYNTH_PROJECT_ID}"} if repo_selectors is None else repo_selectors,
            "entries": {
                "local_non_repo": str(self.non_repo_script),
                "orca_cmd": "orca",
                "git_cmd": "git",
            }
            if entries is None
            else entries,
        }
        if worktree_selectors is not None:
            doc["worktree_selectors"] = worktree_selectors
        if agents is not None:
            doc["agents"] = agents
        path = self.config_dir / "local-exec.json"
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return path


def _make_fake_runner(
    env_harness: _FakeEnv,
    *,
    local_active_workers: int = 1,
    external_procs: int = 2,
    orca_list_rc: int = 0,
    orca_list_out: Optional[str] = None,
    ps_rc: int = 0,
    base_exists: bool = True,
    probe_help_out: Optional[str] = None,
    probe_help_rc: int = 0,
    probe_repo_list_out: Optional[str] = None,
    probe_repo_list_rc: int = 0,
    registered_project_ids: Sequence[str] = (SYNTH_PROJECT_ID,),
    worker_start_result: Optional[Any] = None,
    worker_start_exc: Optional[BaseException] = None,
    release_result: Optional[Any] = None,
    release_exc: Optional[BaseException] = None,
    stop_result: Optional[Any] = None,
    stop_exc: Optional[BaseException] = None,
    non_repo_result: Optional[Any] = None,
    non_repo_exc: Optional[BaseException] = None,
) -> Callable[..., CommandResult]:
    """Single injectable fake runner driven by the shared orca_probe contract."""
    calls: List[Dict[str, Any]] = []
    ps_comm, ps_args = _ps_outputs(external_procs)

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        cmd = list(argv)
        calls.append({"argv": cmd, "cwd": cwd, "env": dict(env) if env is not None else None, "timeout": timeout})

        # readings: capacity.sh
        if len(cmd) >= 2 and cmd[0] == "bash" and "capacity.sh" in cmd[1]:
            return CommandResult(returncode=1, stdout="")

        # readings: ps
        if cmd and cmd[0] == "ps":
            if ps_rc != 0:
                return CommandResult(returncode=ps_rc, stdout="")
            if "pid=,stat=,comm=" in " ".join(cmd):
                return CommandResult(returncode=0, stdout=ps_comm)
            if "pid=,args=" in " ".join(cmd):
                return CommandResult(returncode=0, stdout=ps_args)
            raise AssertionError(f"Unexpected ps invocation: {cmd}")

        # readings: orca orchestration worker-list
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-list":
            out = orca_list_out if orca_list_out is not None else _orca_workers_json(local_active=local_active_workers)
            return CommandResult(returncode=orca_list_rc, stdout=out)

        # probe: orca orchestration worker-start --help
        if len(cmd) >= 4 and cmd[1] == "orchestration" and cmd[2] == "worker-start" and cmd[3] == "--help":
            out = probe_help_out if probe_help_out is not None else orca_probe.build_fake_worker_start_help()
            return CommandResult(returncode=probe_help_rc, stdout=out)

        # probe: orca repo list
        if len(cmd) >= 3 and cmd[1] == "repo" and cmd[2] == "list":
            out = (
                probe_repo_list_out
                if probe_repo_list_out is not None
                else orca_probe.build_fake_repo_list_json([
                    {"id": pid, "path": str(env_harness.repo_dir), "displayName": pid}
                    for pid in registered_project_ids
                ])
            )
            return CommandResult(returncode=probe_repo_list_rc, stdout=out)

        # git commands (engine clean-repo fetch + base_sha & committed AGENTS.md verification; Orca creates worktrees)
        if cmd and cmd[0] == "git":
            if "init" in cmd or "fetch" in cmd:
                return CommandResult(returncode=0, stdout="")
            if "-C" in cmd and "rev-parse" in cmd and "--verify" in cmd:
                ref = cmd[-1]
                if ref.endswith("^{commit}"):
                    if not base_exists:
                        return CommandResult(returncode=128, stdout="", stderr="fatal: Needed a single revision")
                    return CommandResult(returncode=0, stdout=ref.split("^", 1)[0] + "\n")
            committed_agents = getattr(env_harness, "committed_agents_md", None)
            if committed_agents is None and (env_harness.repo_dir / "AGENTS.md").is_file():
                committed_agents = (env_harness.repo_dir / "AGENTS.md").read_bytes()
            if "ls-tree" in cmd and cmd[-1] == "AGENTS.md":
                if committed_agents is None or committed_agents is False:
                    return CommandResult(returncode=0, stdout="")
                mode = getattr(env_harness, "committed_agents_mode", "100644")
                return CommandResult(returncode=0, stdout=f"{mode} blob {'1' * 40}\tAGENTS.md\n")
            if "cat-file" in cmd and "-s" in cmd and cmd[-1].endswith(":AGENTS.md"):
                if committed_agents is None or committed_agents is False:
                    return CommandResult(returncode=128, stdout="", stderr="fatal: Not a valid object name")
                return CommandResult(returncode=0, stdout=f"{len(committed_agents)}\n")
            if "show" in cmd and cmd[-1].endswith(":AGENTS.md"):
                if committed_agents is None or committed_agents is False:
                    return CommandResult(returncode=128, stdout="", stderr="fatal: Path 'AGENTS.md' does not exist")
                return CommandResult(returncode=0, stdout=committed_agents.decode("utf-8"))
            raise AssertionError(f"Unexpected git command: {cmd}")

        # orca orchestration worker-release
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-release":
            if release_exc is not None:
                raise release_exc
            if callable(release_result):
                return release_result(cmd)
            if release_result is not None:
                return release_result
            return CommandResult(returncode=0, stdout="released\n")

        # orca orchestration worker-stop
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-stop":
            if stop_exc is not None:
                raise stop_exc
            if callable(stop_result):
                return stop_result(cmd)
            if stop_result is not None:
                return stop_result
            return CommandResult(returncode=0, stdout="stopped\n")

        # orca orchestration worker-start
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start":
            if worker_start_exc is not None:
                raise worker_start_exc
            if worker_start_result is not None:
                return worker_start_result
            parsed_args, val_err = orca_probe.validate_worker_start_argv(cmd, orca_cmd=cmd[0])
            if val_err is not None or parsed_args is None:
                return CommandResult(returncode=1, stdout="", stderr=f"error_code={val_err or 'invalid_arguments'}")
            fake_ws = env_harness.root / "orca-workspaces" / f"ws-{len(calls)}"
            fake_ws.mkdir(parents=True, exist_ok=True)
            repo_id = orca_probe.extract_repo_project_id(parsed_args["--repo"]) or SYNTH_PROJECT_ID
            receipt_line = orca_probe.format_receipt_line(
                "ctx_worker_0001",
                agent=parsed_args["--agent"],
                model=parsed_args["--model"],
                workspace=f"{repo_id}::{fake_ws}",
            )
            return CommandResult(returncode=0, stdout=receipt_line + "\n")

        # local non-repo entry
        if cmd and cmd[0] == str(env_harness.non_repo_script):
            if non_repo_exc is not None:
                raise non_repo_exc
            if non_repo_result is not None:
                return non_repo_result
            return CommandResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "completed", "dispatchId": "ctx_nonrepo_0001"}),
            )

        raise AssertionError(f"Unexpected external command: {cmd}")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _mp_race_worker(
    state_dir: str,
    config_dir: str,
    repo_dir: str,
    attempt_id: int,
    barrier: Any,
    launch_count: Any,
    result_queue: Any,
) -> None:
    """Top-level picklable worker for cross-process check-and-submit atomicity test."""
    ledger = Ledger(state_dir)
    ps_comm, ps_args = _ps_outputs(1)
    repo_real = os.path.realpath(repo_dir)

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        cmd = list(argv)
        if len(cmd) >= 2 and cmd[0] == "bash" and "capacity.sh" in cmd[1]:
            return CommandResult(returncode=1, stdout="")
        if cmd and cmd[0] == "ps":
            return CommandResult(returncode=0, stdout=ps_comm if "comm=" in " ".join(cmd) else ps_args)
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-list":
            return CommandResult(returncode=0, stdout=_orca_workers_json(local_active=0))
        if len(cmd) >= 4 and cmd[1] == "orchestration" and cmd[2] == "worker-start" and cmd[3] == "--help":
            return CommandResult(returncode=0, stdout=orca_probe.build_fake_worker_start_help())
        if len(cmd) >= 3 and cmd[1] == "repo" and cmd[2] == "list":
            return CommandResult(
                returncode=0,
                stdout=orca_probe.build_fake_repo_list_json([{"id": SYNTH_PROJECT_ID, "path": repo_dir}]),
            )
        if cmd and cmd[0] == "git" and ("init" in cmd or "fetch" in cmd):
            return CommandResult(returncode=0, stdout="")
        if cmd and cmd[0] == "git" and "-C" in cmd and "rev-parse" in cmd and "--verify" in cmd:
            ref = cmd[-1]
            sha = BASE_SHA if ref == "HEAD" else ref.split("^", 1)[0]
            return CommandResult(returncode=0, stdout=f"{sha}\n")
        if cmd and cmd[0] == "git" and "ls-tree" in cmd and cmd[-1] == "AGENTS.md":
            return CommandResult(returncode=0, stdout=f"100644 blob {'1' * 40}\tAGENTS.md\n")
        if cmd and cmd[0] == "git" and "cat-file" in cmd and "-s" in cmd and cmd[-1].endswith(":AGENTS.md"):
            raw_a = (Path(repo_dir) / "AGENTS.md").read_bytes()
            return CommandResult(returncode=0, stdout=f"{len(raw_a)}\n")
        if cmd and cmd[0] == "git" and "show" in cmd and cmd[-1].endswith(":AGENTS.md"):
            return CommandResult(returncode=0, stdout=(Path(repo_dir) / "AGENTS.md").read_text(encoding="utf-8"))
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start":
            with launch_count.get_lock():
                launch_count.value += 1
            time.sleep(0.08)
            return CommandResult(
                returncode=0,
                stdout=orca_probe.format_receipt_line(f"ctx_mp_000{attempt_id}") + "\n",
            )
        raise AssertionError(f"Unexpected command in mp worker: {cmd} (repo={repo_real})")

    barrier.wait(timeout=10.0)
    res = execute_local(
        _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-mp-race", attempt_id=attempt_id),
        ledger=ledger,
        runner=runner,
        config_dir=config_dir,
        now=1700000000.0 + float(attempt_id),
    )
    result_queue.put((attempt_id, res.status, res.reason))


class TestDispatchValidation(unittest.TestCase):
    """Rule M1-M7, G3, G4: closed enums, canonical strings, routing models, operator lane IDs."""

    def test_valid_dispatch_records_all_three_local_lanes(self) -> None:
        impl = validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertIsInstance(impl, DispatchRecord)
        self.assertEqual(impl.node_type, "implement")
        self.assertEqual(impl.family, "openai")
        # Round-trip DispatchRecord object itself.
        self.assertEqual(validate_dispatch(impl, allowed_models_by_agent=TEST_ALLOWED_MODELS), impl)

        rev = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, tip_sha=TIP_SHA, diff_sha256=DIFF_SHA256),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        self.assertEqual(rev.node_type, "review")
        self.assertEqual(rev.family, "xai")
        self.assertEqual(rev.owned_files, ())

        non_repo = validate_dispatch(_make_valid_dispatch(LANE_NON_REPO), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(non_repo.node_type, "diagnose")
        self.assertIsNone(non_repo.target_repo_key)
        self.assertIsNone(non_repo.base_sha)

        # Agy running Claude model infers anthropic family cleanly.
        agy_claude = validate_dispatch(
            _make_valid_dispatch(LANE_IMPLEMENT, agent="agy", model="claude-sonnet-4-6"),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        self.assertEqual(agy_claude.family, "anthropic")

    def test_g3_no_hardcoded_model_allowlist_routing_config_is_authoritative(self) -> None:
        self.assertFalse(hasattr(exec_local, "DEFAULT_ALLOWED_MODELS_BY_AGENT"))
        with config_test_dir() as td:
            cfg = Path(td)
            # Custom synthetic model in routing.json is allowed without any hardcoded allowlist.
            routing_doc = {
                "ratings": [
                    {
                        "id": "r-custom-1", "source": "owner line", "task_type": "implement",
                        "agent": "codex", "family": "openai", "group": "openai",
                        "model": "synth-codex-v9", "effort": "high", "priority": 0,
                    },
                    {
                        "id": "r-disabled-1", "source": "owner line", "task_type": "implement",
                        "agent": "codex", "family": "openai", "group": "openai",
                        "model": "synth-disabled-v1", "effort": "high", "priority": 1,
                    },
                ],
                "disabled_models": [{"model": "synth-disabled-v1", "source": "owner line"}],
                "groups": {"openai": ["openai"]},
                "group_members": {},
            }
            (cfg / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")

            ok = validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, model="synth-codex-v9"), config_dir=cfg)
            self.assertEqual(ok.model, "synth-codex-v9")

            # Previously hardcoded model NOT in routing.json must be rejected!
            with self.assertRaises(ExecLocalError) as ctx_old:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, model="gpt-5.4"), config_dir=cfg)
            self.assertEqual(ctx_old.exception.code, "invalid_model")

            # Disabled model in routing.json must be rejected!
            with self.assertRaises(ExecLocalError) as ctx_dis:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, model="synth-disabled-v1"), config_dir=cfg)
            self.assertEqual(ctx_dis.exception.code, "invalid_model")

    def test_g4_operator_lane_id_validated_against_registry_and_node_type_derives_mode(self) -> None:
        lanes_doc = {
            "lanes": [
                {
                    "id": "synth-agy-local", "agent": "agy", "orca_agent": "antigravity",
                    "placement": "local", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": ["selector_not_found"],
                },
                {
                    "id": "synth-remote-lane", "agent": "codex",
                    "placement": "remote-a", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17],
                },
                {
                    "id": "synth-stopped-local", "agent": "codex",
                    "placement": "local", "status": "stopped",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17],
                },
            ]
        }
        impl = validate_dispatch(
            _make_valid_dispatch(LANE_IMPLEMENT, lane="synth-agy-local", node_type="implement", agent="agy", model="gemini-2.5-pro", family="google"),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
            lanes_config=lanes_doc,
        )
        self.assertEqual((impl.lane, impl.node_type), ("synth-agy-local", "implement"))

        rev = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, lane="synth-agy-local", node_type="review", agent="agy", model="gemini-2.5-pro", family="google"),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
            lanes_config=lanes_doc,
        )
        self.assertEqual((rev.lane, rev.node_type), ("synth-agy-local", "review"))

        # Operator lane ID without explicit node_type fails closed.
        with self.assertRaises(ExecLocalError) as ctx_nt:
            validate_dispatch(
                _make_valid_dispatch(LANE_IMPLEMENT, lane="synth-agy-local", agent="agy", model="gemini-2.5-pro", family="google"),
                allowed_models_by_agent=TEST_ALLOWED_MODELS,
                lanes_config=lanes_doc,
            )
        self.assertEqual(ctx_nt.exception.code, "contradictory_node_type")

        # Non-local or non-live or unregistered operator lanes fail closed against lanes_config.
        for bad_lane in ("synth-remote-lane", "synth-stopped-local", "unregistered-lane"):
            with self.assertRaises(ExecLocalError) as ctx_bad:
                validate_dispatch(
                    _make_valid_dispatch(LANE_IMPLEMENT, lane=bad_lane, node_type="implement"),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                    lanes_config=lanes_doc,
                )
            self.assertEqual(ctx_bad.exception.code, "invalid_lane", f"lane={bad_lane!r}")

    def test_negative_invalid_lane_enum(self) -> None:
        for bad_lane in ("", " local", "bad/lane", "../lane", None, 123):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, lane=bad_lane), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_lane", f"lane={bad_lane!r}")

    def test_negative_invalid_agent_enum(self) -> None:
        for bad_agent in ("openai", "gemini", "antigravity", "auto", "unknown", "", None, 42):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, agent=bad_agent), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_agent", f"agent={bad_agent!r}")

    def test_negative_invalid_model_enum_and_agent_mismatch(self) -> None:
        for bad_model in ("auto", "fast", "default", "inherit", "gpt-4o", "claude-sonnet-4-6", "", None):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, agent="codex", model=bad_model), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_model", f"model={bad_model!r}")

    def test_negative_invalid_effort_enum(self) -> None:
        for bad_effort in ("auto", "default", "inherit", "none", "max", "HIGH", "", None):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, effort=bad_effort), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_effort", f"effort={bad_effort!r}")

    def test_negative_padded_strings_and_control_chars_rejected(self) -> None:
        padded_cases = [
            ("node_id", " n-impl-1"),
            ("node_id", "n-impl-1 "),
            ("task_id", " task-demo-1 "),
            ("lane", " local_orca_worker"),
            ("agent", "codex "),
            ("model", " gpt-5.4"),
            ("effort", "high\n"),
            ("account_handle", " acct-a1"),
            ("target_repo_key", "owner/demo-repo "),
            ("base_sha", f" {BASE_SHA}"),
            ("spec_text", " Implement bounded change.\n"),
            ("spec_text", "  Implement bounded change."),
            ("spec_text", "Implement\x00change."),
            ("owned_files", [" src/app.py"]),
            ("owned_files", ["src/app.py "]),
        ]
        for field, val in padded_cases:
            with self.assertRaises(ExecLocalError, msg=f"field={field} val={val!r}"):
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, **{field: val}), allowed_models_by_agent=TEST_ALLOWED_MODELS)

    def test_negative_missing_or_non_canonical_base_sha(self) -> None:
        for bad_base in (None, "", "abc1234", "main", "HEAD", "--verify", "A" * 40, "g" * 40):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, base_sha=bad_base), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_base_sha", f"base_sha={bad_base!r}")

        # Missing base key altogether.
        rec = _make_valid_dispatch(LANE_IMPLEMENT)
        del rec["base_sha"]
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(rec, allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "missing_dispatch_field")

    def test_negative_contradictions_and_forbidden_inputs(self) -> None:
        # Unknown extra key
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, extra_field="sneaky"), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "unknown_dispatch_field")

        # Contradictory placement
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, placement="remote-a"), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "invalid_placement")

        # Contradictory node_type
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, node_type="review"), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "contradictory_node_type")

        # Contradictory family
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, agent="codex", model="gpt-5.4", family="anthropic"), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "contradictory_family")

        # Non-repo lane with repo key or base_sha or owned_files
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_NON_REPO, target_repo_key="owner/demo-repo"), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "contradictory_repo_key")

        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_NON_REPO, base_sha=BASE_SHA), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "contradictory_base_sha")

        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_NON_REPO, owned_files=["src/a.py"]), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "readonly_owned_files_non_empty")

        # Audit lane with non-empty owned_files
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_AUDIT, owned_files=["src/a.py"]), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "readonly_owned_files_non_empty")

        # Implement lane with empty owned_files or forbidden paths
        with self.assertRaises(ExecLocalError) as ctx:
            validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, owned_files=[]), allowed_models_by_agent=TEST_ALLOWED_MODELS)
        self.assertEqual(ctx.exception.code, "empty_owned_files")

        for bad_path in (".git/config", "src/.git/hooks", ".gitattributes", "../escape.py", "/etc/passwd", "src/a/"):
            with self.assertRaises(ExecLocalError, msg=f"bad_path={bad_path!r}"):
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, owned_files=[bad_path]), allowed_models_by_agent=TEST_ALLOWED_MODELS)

        # Invalid attempt_id (bool / 0 / negative / string)
        for bad_attempt in (0, -1, True, False, "1", None):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, attempt_id=bad_attempt), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_attempt_id")

        # Sensitive account_handle or secret in spec_text
        for bad_acct in (_SYNTHETIC_EMAIL, "unknown", "acct/slash", ""):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, account_handle=bad_acct), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "invalid_account_handle")

        for secret_spec in (f"Use {_SYNTHETIC_SK} to auth", f"Token {_SYNTHETIC_GH}"):
            with self.assertRaises(ExecLocalError) as ctx:
                validate_dispatch(_make_valid_dispatch(LANE_IMPLEMENT, spec_text=secret_spec), allowed_models_by_agent=TEST_ALLOWED_MODELS)
            self.assertEqual(ctx.exception.code, "secret_in_spec_text")

    def test_issue41_qualified_launch_model_requires_lane_declared_provider(self) -> None:
        with config_test_dir() as td:
            cfg = Path(os.path.realpath(td))
            routing_doc = {
                "ratings": [
                    {
                        "id": "r-codex", "source": "owner line", "task_type": "implement",
                        "agent": "codex", "family": "openai", "group": "openai",
                        "model": "gpt-5.4", "effort": "high", "priority": 0,
                    },
                    {
                        "id": "r-claude", "source": "owner line", "task_type": "implement",
                        "agent": "claude", "family": "anthropic", "group": "anthropic",
                        "model": "claude-sonnet-4-6", "effort": "high", "priority": 1,
                    },
                ],
                "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
                "group_members": {},
            }
            lanes_doc = {
                "lanes": [
                    {
                        "id": "untyped-local",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17],
                    },
                    {
                        "id": "declared-only-local",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17],
                    },
                    {
                        "id": "agent-only-local",
                        "agent": "claude",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17],
                    },
                ]
            }
            (cfg / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
            (cfg / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
            (cfg / "config.json").write_text(json.dumps({"gateway_prefix": "acme-gw"}), encoding="utf-8")
            (cfg / "keyallow-map.json").write_text(
                json.dumps({"lanes": {"codex": "codex", "claude": "anthropic", "declared-only-local": "custom-gw"}}),
                encoding="utf-8",
            )

            # A lane declaring neither account_lane nor agent (and not in keyallow-map) must NOT borrow requesting agent's provider.
            untyped_dispatch = _make_valid_dispatch(
                LANE_IMPLEMENT, lane="untyped-local", node_type="implement", agent="codex", model="gpt-5.4",
                launch_model="acme-gw/codex/gpt-5.4",
            )
            for lcfg in (None, lanes_doc):
                with self.subTest(lanes_config=lcfg is not None), self.assertRaises(ExecLocalError) as ctx:
                    validate_dispatch(untyped_dispatch, config_dir=cfg, lanes_config=lcfg)
                self.assertEqual(ctx.exception.code, "invalid_launch_model")
                self.assertIn("no gateway provider", str(ctx.exception))

            # Unregistered lane or missing lane must also fail closed rather than borrowing agent.
            for bad_lane in ("unregistered-local", None):
                with self.subTest(bad_lane=bad_lane), self.assertRaises(ExecLocalError) as ctx:
                    exec_local._validate_launch_model(
                        "acme-gw/codex/gpt-5.4", "gpt-5.4", cfg, lane=bad_lane, agent="codex",
                    )
                self.assertEqual(ctx.exception.code, "invalid_launch_model")
                self.assertIn("no gateway provider", str(ctx.exception))

            # A lane mapped directly in keyallow-map validates against its own declared provider, not the requesting agent's.
            ok_declared = validate_dispatch(
                _make_valid_dispatch(
                    LANE_IMPLEMENT, lane="declared-only-local", node_type="implement", agent="codex", model="gpt-5.4",
                    launch_model="acme-gw/custom-gw/gpt-5.4",
                ),
                config_dir=cfg,
                lanes_config=lanes_doc,
            )
            self.assertEqual(ok_declared.launch_model, "acme-gw/custom-gw/gpt-5.4")
            with self.assertRaises(ExecLocalError) as ctx_mismatch:
                validate_dispatch(
                    _make_valid_dispatch(
                        LANE_IMPLEMENT, lane="declared-only-local", node_type="implement", agent="codex", model="gpt-5.4",
                        launch_model="acme-gw/codex/gpt-5.4",
                    ),
                    config_dir=cfg,
                    lanes_config=lanes_doc,
                )
            self.assertEqual(ctx_mismatch.exception.code, "invalid_launch_model")
            self.assertIn("does not match lane provider", str(ctx_mismatch.exception))

            # A lane declaring agent="claude" validates against claude's provider ("anthropic"), not a requesting codex agent.
            ok_agent_lane = validate_dispatch(
                _make_valid_dispatch(
                    LANE_IMPLEMENT, lane="agent-only-local", node_type="implement", agent="claude",
                    model="claude-sonnet-4-6", family="anthropic",
                    launch_model="acme-gw/anthropic/claude-sonnet-4-6",
                ),
                config_dir=cfg,
                lanes_config=lanes_doc,
            )
            self.assertEqual(ok_agent_lane.launch_model, "acme-gw/anthropic/claude-sonnet-4-6")
            with self.assertRaises(ExecLocalError) as ctx_wrong:
                validate_dispatch(
                    _make_valid_dispatch(
                        LANE_IMPLEMENT, lane="agent-only-local", node_type="implement", agent="codex", model="gpt-5.4",
                        launch_model="acme-gw/codex/gpt-5.4",
                    ),
                    config_dir=cfg,
                    lanes_config=lanes_doc,
                )
            self.assertEqual(ctx_wrong.exception.code, "invalid_launch_model")

            # Bare launch_model on an untyped lane remains unaffected.
            ok_bare = validate_dispatch(
                _make_valid_dispatch(
                    LANE_IMPLEMENT, lane="untyped-local", node_type="implement", agent="codex", model="gpt-5.4",
                    launch_model="gpt-5.4-high",
                ),
                config_dir=cfg,
                lanes_config=lanes_doc,
            )
            self.assertEqual(ok_bare.launch_model, "gpt-5.4-high")


class TestLocalImplementLane(unittest.TestCase):
    def test_present_lanes_file_without_dispatched_lane(self):
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            path = h.config_dir / "lanes.json"
            self.assertIn(LANE_IMPLEMENT, load_lanes_config(config_dir=h.config_dir))
            entries = json.loads(path.read_text(encoding="utf-8"))["lanes"]
            h.write_lanes([entry for entry in entries if entry["id"] != LANE_IMPLEMENT])
            self.assertIn(LANE_AUDIT, load_lanes_config(config_dir=h.config_dir))
            runner = _make_fake_runner(h)
            result = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT), ledger=h.ledger, runner=runner,
                config_dir=h.config_dir, now=1700000000.0,
            )
            self.assertEqual(result.status, "before_submit_point")
            self.assertEqual(result.reason, "lane_not_configured")
            self.assertFalse(result.submitted)
            self.assertEqual(runner.calls, [])

    """Implement lane: isolated worktree, Orca worker-start, collect, isolation & submit-point failures."""

    def test_implement_happy_path_and_collect_handoff(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, local_active_workers=2, external_procs=11)

            old_secret = os.environ.get("OPENAI_API_KEY")
            os.environ["OPENAI_API_KEY"] = _SYNTHETIC_SK
            try:
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, fence=7),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
            finally:
                if old_secret is None:
                    os.environ.pop("OPENAI_API_KEY", None)
                else:
                    os.environ["OPENAI_API_KEY"] = old_secret

            self.assertEqual(res.status, "submitted")
            self.assertIs(res.submitted, True)
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual(res.dispatch_id, "ctx_worker_0001")
            self.assertIsNotNone(res.worktree_path)
            assert res.worktree_path is not None
            self.assertTrue(os.path.isdir(res.worktree_path))
            self.assertIsNotNone(res.spec_file)
            assert res.spec_file is not None
            self.assertEqual(Path(res.spec_file).read_text(encoding="utf-8"), "Implement bounded change in src/app.py.")
            # Spec file must live outside the Orca-created worktree.
            self.assertFalse(os.path.realpath(res.spec_file).startswith(os.path.realpath(res.worktree_path) + os.sep))

            # Verify pre-dispatch probe ran before worker-start, and worker-start used exact contract argv.
            help_calls = [c for c in runner.calls if c["argv"][:4] == ["orca", "orchestration", "worker-start", "--help"]]  # type: ignore[attr-defined]
            repo_list_calls = [c for c in runner.calls if c["argv"][:3] == ["orca", "repo", "list"]]  # type: ignore[attr-defined]
            self.assertEqual(len(help_calls), 1)
            self.assertEqual(len(repo_list_calls), 1)
            ws_calls = [
                c for c in runner.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
            ]
            self.assertEqual(len(ws_calls), 1)
            ws_argv = ws_calls[0]["argv"]
            self.assertEqual(
                ws_argv,
                orca_probe.build_worker_start_argv(
                    "orca",
                    repo_selector=f"id:{SYNTH_PROJECT_ID}",
                    agent="codex",
                    model="gpt-5.4",
                    spec_file=res.spec_file,
                    worktree_mode="new-top-level",
                ),
            )
            self.assertNotIn("--effort", ws_argv)
            self.assertNotIn("--json", ws_argv)
            self.assertNotIn("OPENAI_API_KEY", ws_calls[0]["env"] or {})

            # Workro must NOT clone its own worktree directory (Orca creates worktrees).
            git_calls = [c["argv"] for c in runner.calls if c["argv"][0] == "git"]  # type: ignore[attr-defined]
            self.assertFalse(any("clone" in argv or "worktree" in argv for argv in git_calls))

            # Collect handoff for accept.py.
            collect = res.to_collect_dict()
            self.assertEqual(collect["worktree_path"], res.worktree_path)
            self.assertEqual(collect["dispatch_id"], "ctx_worker_0001")
            self.assertEqual(collect["base_sha"], BASE_SHA)

            # Ledger must contain write-ahead 'claim' + 'submit', never 'accept'.
            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["claim", "submit"])
            self.assertEqual(events[0]["state"], "write_ahead")
            self.assertEqual(events[0]["placement"], LANE_IMPLEMENT)
            self.assertEqual(events[1]["node"], "n-impl-1")
            self.assertEqual(events[1]["graph"], "task-demo-1")
            self.assertEqual(events[1]["attempt"], 1)
            self.assertEqual(events[1]["placement"], LANE_IMPLEMENT)
            self.assertEqual(events[1]["sample_ref"], "ctx_worker_0001")
            self.assertEqual(events[1]["worktree_path"], res.worktree_path)
            self.assertEqual(events[1]["fence"], 7)

            # Record worker report -> writes 'receipt' + releases worker ('worker_release'), still never 'accept'.
            done = record_worker_report(
                res,
                {
                    "dispatch_id": "ctx_worker_0001",
                    "node_id": "n-impl-1",
                    "task_id": "task-demo-1",
                    "attempt_id": 1,
                    "exit_code": 0,
                    "family": "openai",
                    "served_model": "gpt-5.4",
                },
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000120.0,
            )
            self.assertEqual(done.status, "completed")
            self.assertEqual(done.release_status, "released")
            self.assertEqual(done.worktree_path, res.worktree_path)
            self.assertEqual(done.dispatch_id, "ctx_worker_0001")
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "receipt", "worker_release"])
            self.assertNotIn("accept", [e["type"] for e in h.ledger.read_events()])
            rel_calls = [c["argv"] for c in runner.calls if len(c["argv"]) >= 3 and c["argv"][2] == "worker-release"]  # type: ignore[attr-defined]
            self.assertEqual(rel_calls, [["orca", "orchestration", "worker-release", "--dispatch", "ctx_worker_0001"]])

    def test_negative_invalid_dispatch_never_invokes_runner_or_ledger_submit(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, lane="bad/lane"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
            )
            self.assertEqual(res.status, "rejected")
            self.assertIs(res.submitted, False)
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), [])

    def test_pre_dispatch_orca_probe_refuses_naming_missing_item_before_worker_start(self) -> None:
        # 1. Missing required CLI flag in `orca orchestration worker-start --help`.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            help_missing_flag = orca_probe.build_fake_worker_start_help(
                flags=[f for f in orca_probe.REQUIRED_WORKER_START_FLAGS if f != "--spec-file"]
            )
            runner = _make_fake_runner(h, probe_help_out=help_missing_flag)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertTrue(res.retryable)
            self.assertEqual(res.reason, "orca_probe_failed:flag:--spec-file")
            self.assertFalse(
                any(len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"] for c in runner.calls)  # type: ignore[attr-defined]
            )
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["receipt"])

        # 2. Missing agent name in `orca orchestration worker-start --help`.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_lanes([
                {
                    "id": "synth-agy-local", "agent": "agy", "orca_agent": "antigravity",
                    "placement": "local", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17],
                },
            ])
            help_no_ag = orca_probe.build_fake_worker_start_help(
                agents=[a for a in sorted(orca_probe.VALID_ORCA_AGENTS) if a != "antigravity"]
            )
            runner = _make_fake_runner(h, probe_help_out=help_no_ag)
            res = execute_local(
                _make_valid_dispatch(
                    LANE_IMPLEMENT, lane="synth-agy-local", node_type="implement",
                    agent="agy", model="gemini-2.5-pro", family="google",
                ),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "orca_probe_failed:agent:antigravity")
            self.assertFalse(
                any(len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"] for c in runner.calls)  # type: ignore[attr-defined]
            )

        # 3. Missing configured project registration in `orca repo list`.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, registered_project_ids=("proj_unrelated_99",))
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, f"orca_probe_failed:repo:id:{SYNTH_PROJECT_ID}")
            self.assertFalse(
                any(len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"] for c in runner.calls)  # type: ignore[attr-defined]
            )

    def test_negative_state_dir_inside_git_work_tree_rejected(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            inside_repo_state = str(h.repo_dir / "nested-state")
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                state_dir=inside_repo_state,
            )
            self.assertEqual(res.status, "rejected")
            self.assertEqual(res.reason, "state_dir_inside_git_work_tree")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), [])

    def test_negative_missing_base_in_repo_rejected_before_submit(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, base_exists=False)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "base_commit_not_found")
            self.assertFalse(
                any(len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"] for c in runner.calls)  # type: ignore[attr-defined]
            )
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["receipt"])

    def test_g4_g6_g11_operator_lane_orca_agent_mapping_item_and_lane_timeout(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lanes_doc = {
                "stages": [{"name": "build", "placement_constraint": "any"}],
                "lanes": [
                    {
                        "id": "synth-agy-local",
                        "agent": "agy",
                        "orca_agent": "antigravity",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17, "REJECTED_PREFLIGHT"],
                        "timeout_s": 240,
                    },
                    {
                        "id": "synth-agy-unmapped",
                        "agent": "agy",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17],
                    },
                ],
            }
            # Verify schema.LANES accepts optional timeout_s and orca_agent.
            self.assertTrue(schema.validate(lanes_doc, schema.LANES))
            h.write_lanes(lanes_doc["lanes"])
            h.write_exec_config(
                repo_selectors={"owner/demo-repo": f"id:{SYNTH_PROJECT_ID}"},
                worktree_selectors={"owner/demo-repo": "new-child"},
            )

            # 1. Operator lane id + lane-registry orca_agent mapping + lane default timeout_s (240s) + --item.
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(
                    LANE_IMPLEMENT,
                    lane="synth-agy-local",
                    node_type="implement",
                    agent="agy",
                    model="gemini-2.5-pro",
                    family="google",
                ),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                item=77,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "submitted")
            ws_call = next(
                c for c in runner.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
            )
            ws_argv = ws_call["argv"]
            self.assertEqual(ws_argv[ws_argv.index("--repo") + 1], f"id:{SYNTH_PROJECT_ID}")
            self.assertEqual(ws_argv[ws_argv.index("--worktree") + 1], "new-child")
            self.assertEqual(ws_argv[ws_argv.index("--agent") + 1], "antigravity")
            self.assertEqual(ws_argv[ws_argv.index("--item") + 1], "77")
            self.assertEqual(ws_call["timeout"], 240.0)
            submit_ev = next(e for e in h.ledger.read_events() if e["type"] == "submit")
            self.assertEqual(submit_ev["placement"], "synth-agy-local")
            self.assertEqual(submit_ev["agent"], "agy")

            # 2. Explicit timeout_s override beats per-lane default timeout_s.
            runner2 = _make_fake_runner(h)
            res2 = execute_local(
                _make_valid_dispatch(
                    LANE_AUDIT,
                    node_id="n-rev-op-1",
                    task_id="task-op-2",
                    lane="synth-agy-local",
                    node_type="review",
                    agent="agy",
                    model="gemini-2.5-pro",
                    family="google",
                ),
                ledger=h.ledger,
                runner=runner2,
                config_dir=h.config_dir,
                timeout_s=45.0,
                now=1700000010.0,
            )
            self.assertEqual(res2.status, "submitted")
            ws_call2 = next(
                c for c in runner2.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
            )
            self.assertEqual(ws_call2["timeout"], 45.0)
            self.assertEqual(ws_call2["argv"][ws_call2["argv"].index("--agent") + 1], "antigravity")

            # 3. Unmapped 'agy' (neither lane.orca_agent nor exec_config.agents) refuses before submit.
            runner3 = _make_fake_runner(h)
            res3 = execute_local(
                _make_valid_dispatch(
                    LANE_IMPLEMENT,
                    task_id="task-op-3",
                    lane="synth-agy-unmapped",
                    node_type="implement",
                    agent="agy",
                    model="gemini-2.5-pro",
                    family="google",
                ),
                ledger=h.ledger,
                runner=runner3,
                config_dir=h.config_dir,
                now=1700000020.0,
            )
            self.assertEqual(res3.status, "before_submit_point")
            self.assertEqual(res3.reason, "agent_unconfigured")
            self.assertEqual(runner3.calls, [])  # type: ignore[attr-defined]

        # 4. Invalid repo_selectors (bare path / non-id:), invalid worktree mode, or invalid agent fails closed.
        for bad_kwargs in (
            {"repo_selectors": {"owner/demo-repo": "/tmp/bare-path"}},
            {"repo_selectors": {"owner/demo-repo": "path:/tmp/repo"}},
            {"repo_selectors": {"owner/demo-repo": "name:demo-repo"}},
            {"worktree_selectors": {"owner/demo-repo": "name:existing-wt"}},
            {"agents": {"agy": "agy"}},
            {"agents": {"unknown_agent": "antigravity"}},
        ):
            with self.subTest(bad_kwargs=bad_kwargs), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                h.write_exec_config(**bad_kwargs)
                runner = _make_fake_runner(h)
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "before_submit_point")
                self.assertEqual(res.reason, "invalid_exec_config")
                self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

    def test_report_path_copy_and_worker_release_on_completed_and_failed(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            submitted = execute_local(
                _make_valid_dispatch(LANE_AUDIT, task_id="task-rp-1", node_id="n-rev-rp", fence=3),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(submitted.status, "submitted")

            # Negative report_path checks inside worktree refuse cleanly WITHOUT writing to ledger.
            events_before = h.ledger.read_events()
            assert submitted.worktree_path is not None
            wt_dir = Path(submitted.worktree_path)
            sym_target = wt_dir / "real_target.json"
            sym_target.write_text('{"verdict":"approve"}', encoding="utf-8")
            sym_link = wt_dir / "link_report.json"
            os.symlink(str(sym_target), str(sym_link))
            big_file = wt_dir / "oversize.json"
            big_file.write_bytes(b"x" * (exec_local.MAX_REPORT_ARTIFACT_BYTES + 1))
            empty_file = wt_dir / "empty.json"
            empty_file.write_bytes(b"")
            dir_path = wt_dir / "not_a_file"
            dir_path.mkdir()

            for bad_path, expected_reason in (
                (str(sym_link), "report_artifact_symlink"),
                (str(big_file), "report_artifact_too_large"),
                (str(empty_file), "report_artifact_empty"),
                (str(dir_path), "report_artifact_not_regular"),
                ("relative/report.json", "invalid_report_path"),
                (str(wt_dir / "missing.json"), "invalid_report_path"),
            ):
                with self.subTest(bad_path=bad_path):
                    bad_res = record_worker_report(
                        submitted,
                        {"dispatch_id": submitted.dispatch_id, "exit_code": 0},
                        ledger=h.ledger,
                        report_path=bad_path,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000010.0,
                    )
                    self.assertEqual(bad_res.status, "rejected")
                    self.assertEqual(bad_res.reason, expected_reason)
                    self.assertEqual(h.ledger.read_events(), events_before)

            # Valid artifact inside worktree -> copied into state_dir, ONLY relative path stored in ledger, worker released!
            ext_report = wt_dir / "worker_out.json"
            ext_report.write_text('{"verdict":"approve","note":"ok"}', encoding="utf-8")
            done = record_worker_report(
                submitted,
                {"dispatch_id": submitted.dispatch_id, "exit_code": 0},
                ledger=h.ledger,
                report_path=str(ext_report),
                runner=runner,
                config_dir=h.config_dir,
                now=1700000020.0,
            )
            self.assertEqual(done.status, "completed")
            self.assertEqual(done.report_path, "reports/n-rev-rp/attempt-1.json")
            self.assertEqual(done.release_status, "released")
            copied = h.state_dir / "reports" / "n-rev-rp" / "attempt-1.json"
            self.assertTrue(copied.is_file())
            self.assertEqual(copied.read_text(encoding="utf-8"), '{"verdict":"approve","note":"ok"}')

            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["claim", "submit", "receipt", "worker_release"])
            self.assertEqual(events[2]["report_path"], "reports/n-rev-rp/attempt-1.json")
            self.assertEqual(events[3]["status"], "released")
            self.assertEqual(events[3]["sample_ref"], submitted.dispatch_id)
            raw_ledger = (h.state_dir / "ledger.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(str(ext_report), raw_ledger)

        # Failed report records both ownership release and Orca worker cleanup.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            sched = Scheduler(
                [
                    {
                        "id": "n-impl-1",
                        "type": "implement",
                        "risk": "small",
                        "hard_deps": [],
                        "mainline": "GOALS#1",
                        "repo": "owner/demo-repo",
                        "owned_files": ["src/app.py"],
                        "source": {"plan_sha256": PLAN_SHA256, "approval": "ok"},
                    }
                ],
                h.ledger,
            )
            claim = sched.claim("n-impl-1", now=1700000000.0)
            runner_fail = _make_fake_runner(h)
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, fence=claim["fence"]),
                ledger=h.ledger,
                runner=runner_fail,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            failed = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner_fail,
                config_dir=h.config_dir,
                now=1700000005.0,
            )
            self.assertEqual(failed.status, "failed")
            self.assertEqual(failed.release_status, "released")
            rel_calls = [c["argv"] for c in runner_fail.calls if len(c["argv"]) >= 3 and c["argv"][2] == "worker-release"]  # type: ignore[attr-defined]
            self.assertEqual(rel_calls, [["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id]])
            ev_types = [e["type"] for e in h.ledger.read_events()]
            self.assertIn("worker_release", ev_types)
            self.assertIn("release", ev_types)
            self.assertEqual(sched._replay_locked()["states"]["n-impl-1"]["status"], "failed")

        # Release failure (when stop also fails) records worker_release(status='release_failed') without losing terminal receipt.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner_bad_rel = _make_fake_runner(
                h,
                release_result=CommandResult(returncode=1, stdout="", stderr="release_unknown"),
                stop_result=CommandResult(returncode=1, stdout="", stderr="stop_failed"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-rel-fail"),
                ledger=h.ledger,
                runner=runner_bad_rel,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 0},
                ledger=h.ledger,
                runner=runner_bad_rel,
                config_dir=h.config_dir,
                now=1700000005.0,
            )
            self.assertEqual(rep.status, "completed")
            self.assertEqual(rep.release_status, "release_failed")
            self.assertTrue(rep.slot_kept)
            evs = h.ledger.read_events()
            self.assertEqual([e["type"] for e in evs], ["claim", "submit", "receipt", "worker_release", "unknown_submitted"])
            self.assertEqual(evs[-2]["status"], "release_failed")
            self.assertEqual(evs[-1]["status"], "unknown_submitted")

    def test_b6_unsettled_worker_release_failure_invokes_worker_stop_then_release(self) -> None:
        """B6: when worker-release fails on unsettled worker, invoke worker-stop --dispatch <ctx> then retry release and record outcome."""
        # 1. Initial release fails (rc=1) -> worker-stop succeeds (rc=0) -> retry release succeeds (rc=0).
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            rel_attempts = [0]

            def release_fn(_cmd):
                rel_attempts[0] += 1
                if rel_attempts[0] == 1:
                    return CommandResult(returncode=1, stdout="", stderr="worker_not_settled")
                return CommandResult(returncode=0, stdout="released\n")

            runner = _make_fake_runner(
                h,
                release_result=release_fn,
                stop_result=CommandResult(returncode=0, stdout="stopped\n"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_AUDIT, task_id="task-b6-stop-ok", node_id="n-rev-b6"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            self.assertEqual(sub.status, "submitted")
            assert sub.dispatch_id is not None
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(rep.status, "failed")
            self.assertEqual(rep.release_status, "stopped_and_released")
            cleanup_calls = [
                c["argv"] for c in runner.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][1] == "orchestration" and c["argv"][2] in ("worker-release", "worker-stop")
            ]
            self.assertEqual(
                cleanup_calls,
                [
                    ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id],
                    ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
                    ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id],
                ],
            )
            rel_ev = h.ledger.read_events()[-1]
            self.assertEqual(rel_ev["type"], "worker_release")
            self.assertEqual(rel_ev["status"], "stopped_and_released")
            self.assertEqual(rel_ev["reason"], "worker_stopped_then_released")
            self.assertEqual(rel_ev["exit_code"], 0)

        # 2. Initial release fails -> worker-stop fails -> no second release; records release_failed / worker_stop_nonzero.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner_stop_fail = _make_fake_runner(
                h,
                release_result=CommandResult(returncode=1, stdout="", stderr="unsettled"),
                stop_result=CommandResult(returncode=2, stdout="", stderr="stop_unknown"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-b6-stop-fail", fence=1),
                ledger=h.ledger,
                runner=runner_stop_fail,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            assert sub.dispatch_id is not None
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner_stop_fail,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(rep.release_status, "release_failed")
            self.assertTrue(rep.slot_kept)
            cleanup_calls = [
                c["argv"] for c in runner_stop_fail.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][1] == "orchestration" and c["argv"][2] in ("worker-release", "worker-stop")
            ]
            self.assertEqual(
                cleanup_calls,
                [
                    ["orca", "orchestration", "worker-release", "--dispatch", sub.dispatch_id],
                    ["orca", "orchestration", "worker-stop", "--dispatch", sub.dispatch_id],
                ],
            )
            evs = h.ledger.read_events()
            self.assertEqual([e["type"] for e in evs[-2:]], ["worker_release", "unknown_submitted"])
            rel_ev, unk_ev = evs[-2], evs[-1]
            self.assertFalse(any(event.get("status") == "ownership_released" for event in evs))
            self.assertEqual((rel_ev["status"], rel_ev["reason"], rel_ev["exit_code"]), ("release_failed", "worker_stop_nonzero", 2))
            self.assertEqual((unk_ev["status"], unk_ev["reason"], unk_ev["fence"]), ("unknown_submitted", "worker_stop_nonzero", 1))

        # 3. Initial release fails -> worker-stop succeeds -> retry release still fails -> records worker_release_nonzero_after_stop + unknown_submitted.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner_retry_fail = _make_fake_runner(
                h,
                release_result=CommandResult(returncode=1, stdout="", stderr="still_busy"),
                stop_result=CommandResult(returncode=0, stdout="stopped\n"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-b6-retry-fail"),
                ledger=h.ledger,
                runner=runner_retry_fail,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            assert sub.dispatch_id is not None
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner_retry_fail,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(rep.release_status, "release_failed")
            self.assertTrue(rep.slot_kept)
            evs = h.ledger.read_events()
            self.assertEqual([e["type"] for e in evs[-2:]], ["worker_release", "unknown_submitted"])
            rel_ev, unk_ev = evs[-2], evs[-1]
            self.assertEqual(
                (rel_ev["status"], rel_ev["reason"], rel_ev["exit_code"]),
                ("release_failed", "worker_release_nonzero_after_stop", 1),
            )
            self.assertEqual(unk_ev["reason"], "worker_release_nonzero_after_stop")

        # 4. Initial release times out -> takes worker-stop branch -> retry release succeeds -> stopped_and_released (no unknown_submitted).
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            rel_calls = [0]

            def release_timeout_once(_cmd):
                rel_calls[0] += 1
                if rel_calls[0] == 1:
                    raise subprocess.TimeoutExpired(cmd="orca", timeout=15.0)
                return CommandResult(returncode=0, stdout="released\n")

            runner_to_ok = _make_fake_runner(
                h,
                release_result=release_timeout_once,
                stop_result=CommandResult(returncode=0, stdout="stopped\n"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-b6-to-ok"),
                ledger=h.ledger,
                runner=runner_to_ok,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            assert sub.dispatch_id is not None
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner_to_ok,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(rep.release_status, "stopped_and_released")
            self.assertFalse(rep.slot_kept)
            self.assertNotIn("unknown_submitted", [e["type"] for e in h.ledger.read_events()])

        # 5. Initial release times out -> worker-stop fails -> appends unknown_submitted and keeps slot occupied.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner_to_fail = _make_fake_runner(
                h,
                release_exc=subprocess.TimeoutExpired(cmd="orca", timeout=15.0),
                stop_result=CommandResult(returncode=1, stdout="", stderr="stop_failed"),
            )
            sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-b6-to-fail"),
                ledger=h.ledger,
                runner=runner_to_fail,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            assert sub.dispatch_id is not None
            rep = record_worker_report(
                sub,
                {"dispatch_id": sub.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner_to_fail,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(rep.release_status, "release_failed")
            self.assertTrue(rep.slot_kept)
            self.assertEqual([e["type"] for e in h.ledger.read_events()[-2:]], ["worker_release", "unknown_submitted"])

    def test_f2_copy_report_artifact_enforces_worktree_or_verdict_root_no_traversal_or_symlink_parents(self) -> None:
        """F2: _copy_report_artifact_to_state_dir accepts only files inside recorded worktree or assigned review verdict location; rejects traversal and symlinked parents."""
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)

            # A. Review node: accepts assigned review verdict location (verdict_path_for) AND recorded worktree; rejects outside/traversal/symlinked parents.
            rev_sub = execute_local(
                _make_valid_dispatch(LANE_AUDIT, task_id="task-f2-rev", node_id="n-rev-f2", fence=2),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            assert rev_sub.worktree_path is not None
            rev_wt = Path(rev_sub.worktree_path)
            outside_file = h.root / "outside_secret.json"
            outside_file.write_text('{"verdict":"approve"}', encoding="utf-8")

            # Traversal escaping worktree
            wt_traversal = f"{rev_wt}/../outside_secret.json"
            # Symlinked parent inside worktree -> outside
            wt_sym_out = rev_wt / "sym_out"
            os.symlink(str(h.root), str(wt_sym_out))
            # Symlinked parent inside worktree -> inside real dir
            real_sub = rev_wt / "real_sub"
            real_sub.mkdir()
            (real_sub / "v.json").write_text('{"verdict":"approve"}', encoding="utf-8")
            wt_sym_in = rev_wt / "sym_in"
            os.symlink(str(real_sub), str(wt_sym_in))
            # External symlinked parent -> worktree
            ext_sym_wt = h.root / "sym_to_wt"
            os.symlink(str(rev_wt), str(ext_sym_wt))

            # Symlinked parent inside state_dir/verdicts/<task>/<node>
            assigned_verdict = Path(exec_local.verdict_path_for(h.ledger.state_dir, "task-f2-rev", "n-rev-f2", 1))
            assigned_verdict.parent.parent.mkdir(parents=True, exist_ok=True)
            fake_verdict_dir = h.root / "fake_verdict_dir"
            fake_verdict_dir.mkdir()
            (fake_verdict_dir / "attempt-1.verdict.json").write_text('{"verdict":"approve"}', encoding="utf-8")
            os.symlink(str(fake_verdict_dir), str(assigned_verdict.parent))
            verdict_traversal = f"{assigned_verdict.parent}/../../../outside_secret.json"

            # In-worktree a/../b traversal (target lives inside worktree, but path contains '..')
            (rev_wt / "inside_target.json").write_text('{"verdict":"approve"}', encoding="utf-8")
            wt_in_tree_dotdot = f"{rev_wt}/real_sub/../inside_target.json"
            # Other files inside state_dir (must NOT be accepted even when allow_verdict_location=True!)
            other_state_verdict = h.state_dir / "verdicts" / "other-task.json"
            other_state_verdict.parent.mkdir(parents=True, exist_ok=True)
            other_state_verdict.write_text('{"verdict":"approve"}', encoding="utf-8")
            ledger_file_in_state = h.state_dir / "ledger.jsonl"

            events_before = h.ledger.read_events()
            for label, bad_path, exp_reason in (
                ("outside_root", str(outside_file), "invalid_report_path"),
                ("wt_traversal", wt_traversal, "invalid_report_path"),
                ("wt_in_tree_dotdot", wt_in_tree_dotdot, "invalid_report_path"),
                ("state_dir_ledger_file", str(ledger_file_in_state), "invalid_report_path"),
                ("state_dir_other_verdict", str(other_state_verdict), "invalid_report_path"),
                ("verdict_traversal", verdict_traversal, "invalid_report_path"),
                ("wt_symlink_parent_outside", str(wt_sym_out / "outside_secret.json"), "report_artifact_symlink"),
                ("wt_symlink_parent_inside", str(wt_sym_in / "v.json"), "report_artifact_symlink"),
                ("external_symlink_parent_to_wt", str(ext_sym_wt / "real_sub" / "v.json"), "report_artifact_symlink"),
                ("verdict_symlink_parent", str(assigned_verdict), "report_artifact_symlink"),
            ):
                with self.subTest(case=label):
                    res = record_worker_report(
                        rev_sub,
                        {"dispatch_id": rev_sub.dispatch_id, "exit_code": 0},
                        ledger=h.ledger,
                        report_path=bad_path,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000010.0,
                    )
                    self.assertEqual(res.status, "rejected")
                    self.assertEqual(res.reason, exp_reason)
                    self.assertEqual(h.ledger.read_events(), events_before)

            # Replace symlinked verdict parent with real directory -> assigned review verdict location succeeds!
            os.unlink(assigned_verdict.parent)
            assigned_verdict.parent.mkdir(parents=True, exist_ok=True)
            assigned_verdict.write_text('{"verdict":"approve","from":"assigned"}', encoding="utf-8")
            ok_verdict = record_worker_report(
                rev_sub,
                {"dispatch_id": rev_sub.dispatch_id, "exit_code": 0},
                ledger=h.ledger,
                report_path=str(assigned_verdict),
                runner=runner,
                config_dir=h.config_dir,
                now=1700000020.0,
            )
            self.assertEqual(ok_verdict.status, "completed")
            self.assertEqual(ok_verdict.report_path, "reports/n-rev-f2/attempt-1.json")

            # B. Implement node: assigned review verdict path is NOT allowed; only recorded worktree is allowed.
            impl_sub = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-f2-impl", node_id="n-impl-f2", fence=3),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000030.0,
            )
            assert impl_sub.worktree_path is not None
            impl_verdict_spoof = Path(exec_local.verdict_path_for(h.ledger.state_dir, "task-f2-impl", "n-impl-f2", 1))
            impl_verdict_spoof.parent.mkdir(parents=True, exist_ok=True)
            impl_verdict_spoof.write_text('{"note":"spoof"}', encoding="utf-8")
            bad_impl = record_worker_report(
                impl_sub,
                {"dispatch_id": impl_sub.dispatch_id, "exit_code": 0},
                ledger=h.ledger,
                report_path=str(impl_verdict_spoof),
                runner=runner,
                config_dir=h.config_dir,
                now=1700000035.0,
            )
            self.assertEqual(bad_impl.status, "rejected")
            self.assertEqual(bad_impl.reason, "invalid_report_path")

            impl_report_in_wt = Path(impl_sub.worktree_path) / "impl_report.md"
            impl_report_in_wt.write_text("# done\n", encoding="utf-8")
            ok_impl = record_worker_report(
                impl_sub,
                {"dispatch_id": impl_sub.dispatch_id, "exit_code": 0},
                ledger=h.ledger,
                report_path=str(impl_report_in_wt),
                runner=runner,
                config_dir=h.config_dir,
                now=1700000040.0,
            )
            self.assertEqual(ok_impl.status, "completed")
            self.assertEqual(ok_impl.report_path, "reports/n-impl-f2/attempt-1.md")

    def test_g6_orca_pre_submit_error_codes_recorded_as_before_submit_not_unknown(self) -> None:
        pre_submit_payloads = [
            (
                "selector_not_found_json",
                json.dumps({
                    "ok": False,
                    "error": {
                        "code": "selector_not_found",
                        "message": "No workspace matches selector. Nothing was started; no effects were applied.",
                        "data": {"effectsApplied": False},
                    },
                }),
                "",
            ),
            (
                "agent_unconfigured_plain_text",
                "",
                "error: agent_unconfigured: A configured single-executable agent alias is required.\n",
            ),
            (
                "selector_not_found_plain_text",
                "code=selector_not_found",
                "",
            ),
            (
                "selector_ambiguous",
                json.dumps({"ok": False, "error": {"code": "selector_ambiguous", "message": "ambiguous"}}),
                "",
            ),
        ]
        for label, out_payload, err_payload in pre_submit_payloads:
            with self.subTest(code=label), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                runner = _make_fake_runner(
                    h, worker_start_result=CommandResult(returncode=1, stdout=out_payload, stderr=err_payload)
                )
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "before_submit_point")
                self.assertIs(res.submitted, False)
                self.assertTrue(res.retryable)
                self.assertFalse(res.slot_kept)
                self.assertEqual(res.reason, "worker_start_preflight_rejected")
                events = h.ledger.read_events()
                self.assertEqual([e["type"] for e in events], ["claim", "receipt"])
                self.assertNotIn("unknown_submitted", [e["type"] for e in events])

        # Safety negative: same error code WITH effectsApplied=True, dispatchId in JSON,
        # OR plain-text dispatchId on stdout + JSON pre-submit error on stderr (Guard 7a) MUST stay unknown_submitted!
        post_submit_payloads = [
            (
                "effects_applied_true",
                json.dumps({
                    "ok": False,
                    "error": {"code": "selector_not_found", "data": {"effectsApplied": True}},
                }),
                "",
            ),
            (
                "dispatch_id_already_exists",
                json.dumps({
                    "ok": False,
                    "error": {"code": "agent_unconfigured", "data": {"dispatchId": "ctx_already_0001"}},
                }),
                "",
            ),
            (
                "stdout_plain_dispatch_id_stderr_json_presubmit_error",
                orca_probe.format_receipt_line(
                    "ctx_partial_0001", workspace=f"{SYNTH_PROJECT_ID}::/tmp/wt-partial"
                ) + "\n",
                json.dumps({"ok": False, "error": {"code": "selector_not_found"}}),
            ),
            (
                "runtime_unavailable_is_unknown_not_presubmit",
                json.dumps({"ok": False, "error": {"code": "runtime_unavailable"}}),
                "",
            ),
            (
                "runtime_access_denied_is_unknown_not_presubmit",
                json.dumps({"ok": False, "error": {"code": "runtime_access_denied"}}),
                "",
            ),
        ]
        for label, out_payload, err_payload in post_submit_payloads:
            with self.subTest(post_submit=label), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                runner = _make_fake_runner(
                    h, worker_start_result=CommandResult(returncode=1, stdout=out_payload, stderr=err_payload)
                )
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "unknown_submitted")
                self.assertFalse(res.retryable)
                self.assertTrue(res.slot_kept)
                self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

    def test_f1_dispatch_id_anywhere_in_stdout_or_stderr_forces_unknown_submitted(self) -> None:
        """F1: dispatchId= anywhere in stdout or stderr proves post-submit -> unknown_submitted (never before_submit_point)."""
        cases = (
            ("stdout_prefixed_dispatch_id_stderr_selector_not_found", "info dispatchId=ctx_x", "error_code=selector_not_found"),
            ("stderr_embedded_dispatch_id_with_selector_not_found", "", "warn dispatchId=ctx_y error_code=selector_not_found"),
            (
                "stdout_prefixed_dispatch_id_stderr_json_selector_not_found",
                "info dispatchId=ctx_z\n",
                json.dumps({"ok": False, "error": {"code": "selector_not_found"}}),
            ),
        )
        for label, out_payload, err_payload in cases:
            with self.subTest(case=label), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                runner = _make_fake_runner(
                    h, worker_start_result=CommandResult(returncode=1, stdout=out_payload, stderr=err_payload)
                )
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, task_id=f"task-f1-{label[:12]}"),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "unknown_submitted")
                self.assertIsNone(res.submitted)
                self.assertFalse(res.retryable)
                self.assertTrue(res.slot_kept)
                self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

    def test_workspace_receipt_recorded_on_submit_and_missing_workspace_is_unknown_submitted(self) -> None:
        # 1. Receipt with workspace=<repo-id>::<abs path> records parsed abs path on submit event.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            ext_wt = h.root / "orca-external-wt" / "child-1"
            ext_wt.mkdir(parents=True)
            receipt = orca_probe.format_receipt_line(
                "ctx_ws_ok_0001", workspace=f"{SYNTH_PROJECT_ID}::{ext_wt}"
            )
            runner = _make_fake_runner(h, worker_start_result=CommandResult(returncode=0, stdout=receipt + "\n"))
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-ws-ok"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "submitted")
            self.assertEqual(res.worktree_path, str(ext_wt))
            submit_ev = next(e for e in h.ledger.read_events() if e["type"] == "submit")
            self.assertEqual(submit_ev["worktree_path"], str(ext_wt))
            self.assertEqual(submit_ev["sample_ref"], "ctx_ws_ok_0001")

        # 2. Missing or non-absolute workspace in receipt line -> unknown_submitted (slot kept, no re-dispatch!).
        for label, bad_receipt in (
            ("missing_workspace_key", "dispatchId=ctx_nows_0001 taskId=t1 runId=r1 state=ready agent=codex model=gpt-5.4 terminal=term1\n"),
            ("relative_workspace", orca_probe.format_receipt_line("ctx_relws_0001", workspace="proj_1::rel/path") + "\n"),
        ):
            with self.subTest(case=label), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                runner = _make_fake_runner(h, worker_start_result=CommandResult(returncode=0, stdout=bad_receipt))
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, task_id=f"task-{label}", attempt_id=1),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "unknown_submitted")
                self.assertIsNone(res.submitted)
                self.assertFalse(res.retryable)
                self.assertTrue(res.slot_kept)
                self.assertEqual(res.reason, "missing_workspace_after_submit")
                self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

                # Attempt 2 must be refused with zero runner calls (no re-dispatch).
                runner2 = _make_fake_runner(h)
                res2 = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, task_id=f"task-{label}", attempt_id=2),
                    ledger=h.ledger,
                    runner=runner2,
                    config_dir=h.config_dir,
                    now=1700000010.0,
                )
                self.assertEqual(res2.status, "rejected")
                self.assertEqual(res2.reason, "prior_attempt_unknown_submitted")
                self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]

    def test_workro_config_dir_env_var_resolution(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            old_cfg = os.environ.get("WORKRO_CONFIG_DIR")
            os.environ["WORKRO_CONFIG_DIR"] = str(h.config_dir)
            try:
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=None,
                    now=1700000000.0,
                )
            finally:
                if old_cfg is None:
                    os.environ.pop("WORKRO_CONFIG_DIR", None)
                else:
                    os.environ["WORKRO_CONFIG_DIR"] = old_cfg
            self.assertEqual(res.status, "submitted")
            self.assertEqual(res.dispatch_id, "ctx_worker_0001")


class TestSubmitPointAndUnknownSubmitted(unittest.TestCase):
    """Rule M8, M15-M18, M20: trusted lanes submit_point, before_submit_point, unknown_submitted."""

    def test_negative_worker_start_without_dispatch_id_after_submit_is_unknown_submitted(self) -> None:
        bad_outputs = [
            "",
            "{}",
            json.dumps({"ok": True, "result": {}}),
            json.dumps({"ok": True, "result": {"dispatchId": ""}}),
            json.dumps({"ok": True, "result": {"dispatchId": " ctx_padded "}}),
            json.dumps({"ok": False, "result": {"dispatchId": "ctx_ignored"}}),
            "worker started with no id",
        ]
        for out in bad_outputs:
            with self.subTest(stdout=out):
                with config_test_dir() as td:
                    h = _FakeEnv(Path(td))
                    runner = _make_fake_runner(h, worker_start_result=CommandResult(returncode=0, stdout=out))
                    res = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT, fence=3),
                        ledger=h.ledger,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual(res.status, "unknown_submitted")
                    self.assertIsNone(res.submitted)
                    self.assertFalse(res.retryable)
                    self.assertTrue(res.slot_kept)
                    self.assertIsNone(res.dispatch_id)
                    self.assertEqual(res.reason, "missing_dispatch_id_after_submit")
                    events = h.ledger.read_events()
                    self.assertEqual([e["type"] for e in events], ["claim", "submit", "unknown_submitted"])
                    self.assertEqual(events[2]["status"], "needs_you")
                    self.assertEqual(events[2]["fence"], 3)

    def test_negative_worker_start_timeout_or_nonzero_after_submit_is_unknown_submitted(self) -> None:
        # TimeoutExpired after submit point
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(
                h,
                worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=60.0),
            )
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, fence=4),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "unknown_submitted")
            self.assertIsNone(res.submitted)
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

        # Non-zero exit code NOT in trusted reject_codes
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, worker_start_result=CommandResult(returncode=1, stdout="ambiguous error"))
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, fence=5),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "unknown_submitted")
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

    def test_negative_failure_before_submit_point_receipt_with_full_identity(self) -> None:
        # 1. Pre-submit base_sha verification failure
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, base_exists=False)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-id-99", attempt_id=2),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertTrue(res.retryable)
            self.assertFalse(res.slot_kept)
            assert res.receipt is not None
            self.assertEqual(res.receipt["kind"], "before_submit_point")
            self.assertEqual(res.receipt["lane"], LANE_IMPLEMENT)
            self.assertEqual(res.receipt["task_id"], "task-id-99")
            self.assertEqual(res.receipt["attempt_id"], 2)
            self.assertEqual(res.receipt["submit_point"], "orca_worker_start_invoked")
            self.assertIs(res.receipt["reached_submit_point"], False)
            self.assertIs(res.receipt["submitted"], False)

            ev = res.to_fallback_evidence()
            self.assertEqual(
                ev,
                {
                    "kind": "before_submit_point",
                    "lane": LANE_IMPLEMENT,
                    "lane_id": LANE_IMPLEMENT,
                    "task_id": "task-id-99",
                    "attempt_id": 2,
                    "submit_point": "orca_worker_start_invoked",
                    "reached_submit_point": False,
                    "submitted": False,
                },
            )
            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["receipt"])
            self.assertEqual(events[0]["state"], "before_submit_point")
            self.assertEqual(events[0]["placement"], LANE_IMPLEMENT)
            self.assertEqual(events[0]["graph"], "task-id-99")
            self.assertEqual(events[0]["feature"], "task-id-99")
            self.assertEqual(events[0]["attempt"], 2)

        # 2. Pre-exec ENOENT proves no worker was launched; a retry is permitted.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, worker_start_exc=FileNotFoundError(errno.ENOENT, "no such file"))
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, attempt_id=3),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "receipt"])
            runner_retry = _make_fake_runner(h)
            retry = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, attempt_id=4),
                ledger=h.ledger,
                runner=runner_retry,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(retry.status, "submitted")

        # 3. Declared pre-submit reject_code (exit 17) with no dispatch_id/effects
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(
                h,
                worker_start_result=CommandResult(returncode=17, stdout=json.dumps({"ok": False, "code": "REJECTED_PREFLIGHT"})),
            )
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, attempt_id=4),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "receipt"])

        # 4. Contradictory reject_code WITH post-submit effects must NOT be before_submit_point => unknown_submitted!
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(
                h,
                worker_start_result=CommandResult(
                    returncode=17,
                    stdout=json.dumps({"ok": False, "code": "REJECTED_PREFLIGHT", "effects": ["terminal_created"]}),
                ),
            )
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, attempt_id=5),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "unknown_submitted")
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

    def test_negative_unprobed_or_nonlive_lane_and_contradictory_submit_point(self) -> None:
        for bad_status in ("entry_present_unprobed", "candidate", "stopped", "forbidden"):
            with self.subTest(lane_status=bad_status):
                with config_test_dir() as td:
                    h = _FakeEnv(Path(td))
                    h.write_lanes([
                        {
                            "id": LANE_IMPLEMENT,
                            "placement": "local",
                            "status": bad_status,
                            "entry": "orca orchestration worker-start",
                            "submit_point": "orca_worker_start_invoked",
                            "reject_codes": [17],
                        }
                    ])
                    runner = _make_fake_runner(h)
                    res = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT),
                        ledger=h.ledger,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual(res.status, "before_submit_point")
                    self.assertEqual(res.reason, "lane_not_live")
                    self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
                    self.assertEqual([e["type"] for e in h.ledger.read_events()], ["receipt"])

        # Contradictory submit_point in dispatch vs trusted lanes.json
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, submit_point="forged_submit_point"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "contradictory_submit_point")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        # Missing or corrupt lanes.json / duplicate lane id / missing local-exec.json / missing repo key
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            (h.config_dir / "lanes.json").unlink()
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "missing_lanes_config")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            entry = {
                "id": LANE_IMPLEMENT,
                "placement": "local",
                "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17],
            }
            h.write_lanes([entry, dict(entry)])
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "invalid_lanes_config")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_exec_config(repos={})
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "target_repo_missing_from_config")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

    def test_scheduler_integration_before_submit_does_not_complete_and_unknown_locks_slot(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            nodes = [
                {
                    "id": "n-impl-1",
                    "graph": "task-demo-1",
                    "repo": "owner/demo-repo",
                    "type": "implement",
                    "risk": "normal",
                    "owned_files": ["src/app.py"],
                    "hard_deps": [],
                    "mainline": "GOALS#1",
                    "source": {"plan_sha256": PLAN_SHA256, "approval": "appr-1"},
                }
            ]
            sched = Scheduler(nodes, h.ledger)
            claim = sched.claim("n-impl-1", now=1700000000.0)

            # Pre-submit failure must NOT mark the Scheduler claim done!
            runner_fail = _make_fake_runner(h, base_exists=False)
            r1 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, fence=claim["fence"]),
                ledger=h.ledger,
                runner=runner_fail,
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            self.assertEqual(r1.status, "before_submit_point")
            self.assertTrue(sched.claims["n-impl-1"]["active"])
            self.assertFalse(sched.claims["n-impl-1"]["done"])
            self.assertFalse(sched.claims["n-impl-1"]["unknown_submitted"])

            # Post-submit missing dispatch_id => unknown_submitted locks slot in Scheduler!
            runner_unk = _make_fake_runner(h, worker_start_result=CommandResult(returncode=0, stdout="{}"))
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, attempt_id=2, fence=claim["fence"]),
                ledger=h.ledger,
                runner=runner_unk,
                config_dir=h.config_dir,
                now=1700000002.0,
            )
            self.assertEqual(r2.status, "unknown_submitted")
            self.assertTrue(sched.claims["n-impl-1"]["unknown_submitted"])
            self.assertTrue(sched.claims["n-impl-1"]["active"])
            self.assertFalse(sched.claims["n-impl-1"]["done"])
            self.assertEqual(sched.ready(now=1700000003.0), [])

    def test_negative_record_worker_report_lost_timeout_or_mismatch(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            submitted = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, fence=9),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(submitted.status, "submitted")

            for bad_report in (
                None,
                {"timeout": True, "dispatch_id": "ctx_worker_0001"},
                {"lost_reply": True, "dispatch_id": "ctx_worker_0001"},
                {"dispatch_id": "ctx_other_9999", "exit_code": 0},
                {"dispatch_id": "ctx_worker_0001", "node_id": "n-wrong", "exit_code": 0},
                {"dispatch_id": "ctx_worker_0001"},  # missing exit_code
            ):
                with self.subTest(report=bad_report):
                    res = record_worker_report(submitted, bad_report, ledger=h.ledger, now=1700000050.0)
                    self.assertEqual(res.status, "unknown_submitted")
                    self.assertIsNone(res.submitted)
                    self.assertFalse(res.retryable)
                    self.assertTrue(res.slot_kept)

            # Valid non-zero exit_code worker report records 'receipt' + 'worker_release' (not unknown_submitted, not accept).
            failed = record_worker_report(
                submitted,
                {"dispatch_id": "ctx_worker_0001", "exit_code": 2},
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000060.0,
            )
            self.assertEqual(failed.status, "failed")
            self.assertEqual(failed.exit_code, 2)
            self.assertIs(failed.submitted, True)
            self.assertFalse(failed.slot_kept)
            self.assertEqual(failed.release_status, "released")
            self.assertEqual(h.ledger.read_events()[-3]["type"], "receipt")
            self.assertEqual(h.ledger.read_events()[-3]["exit_code"], 2)
            self.assertEqual(h.ledger.read_events()[-2]["status"], "ownership_released")
            self.assertEqual(h.ledger.read_events()[-1]["type"], "worker_release")
            self.assertNotIn("accept", [e["type"] for e in h.ledger.read_events()])

    def test_negative_redispatch_after_unknown_submitted_refused(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner1 = _make_fake_runner(h, worker_start_result=CommandResult(returncode=0, stdout="{}"))
            r1 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-p1-unk", attempt_id=1),
                ledger=h.ledger,
                runner=runner1,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(r1.status, "unknown_submitted")
            events_after_r1 = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events_after_r1], ["claim", "submit", "unknown_submitted"])

            # Attempt 2 on the same task must be refused with zero runner calls and zero new submit events.
            runner2 = _make_fake_runner(h)
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-p1-unk", attempt_id=2),
                ledger=h.ledger,
                runner=runner2,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(r2.status, "rejected")
            self.assertIs(r2.submitted, False)
            self.assertFalse(r2.retryable)
            self.assertTrue(r2.slot_kept)
            self.assertEqual(r2.reason, "prior_attempt_unknown_submitted")
            self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), events_after_r1)

    def test_negative_redispatch_after_submit_without_receipt_refused(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner1 = _make_fake_runner(h)
            r1 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-p1-sub", attempt_id=1),
                ledger=h.ledger,
                runner=runner1,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(r1.status, "submitted")
            events_after_r1 = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events_after_r1], ["claim", "submit"])

            # Attempt 2 while attempt 1 has no terminal receipt must be refused (no launch, no new submit).
            runner2 = _make_fake_runner(h)
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-p1-sub", attempt_id=2),
                ledger=h.ledger,
                runner=runner2,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(r2.status, "rejected")
            self.assertIs(r2.submitted, False)
            self.assertFalse(r2.retryable)
            self.assertTrue(r2.slot_kept)
            self.assertEqual(r2.reason, "prior_attempt_pending_submit")
            self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), events_after_r1)

            # Once attempt 1 receives a terminal receipt (failed), attempt 2 is allowed.
            rep = record_worker_report(
                r1,
                {"dispatch_id": r1.dispatch_id, "exit_code": 1},
                ledger=h.ledger,
                runner=runner1,
                config_dir=h.config_dir,
                now=1700000020.0,
            )
            self.assertEqual(rep.status, "failed")
            runner3 = _make_fake_runner(h)
            r3 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-p1-sub", attempt_id=2),
                ledger=h.ledger,
                runner=runner3,
                config_dir=h.config_dir,
                now=1700000030.0,
            )
            self.assertEqual(r3.status, "submitted")

    def test_negative_corrupt_or_unreadable_ledger_refused(self) -> None:
        # 1. Corrupt JSONL line in ledger.jsonl
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            Path(h.ledger.path).write_text("{corrupt-json\n", encoding="utf-8")
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-corrupt"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "rejected")
            self.assertIs(res.submitted, False)
            self.assertEqual(res.reason, "ledger_unreadable")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(Path(h.ledger.path).read_text(encoding="utf-8"), "{corrupt-json\n")

        # 2. Tampered ledger line with unknown event type
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            Path(h.ledger.path).write_text(json.dumps({"type": "not_a_real_event", "node": "n-1"}) + "\n", encoding="utf-8")
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-bad-type"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "rejected")
            self.assertEqual(res.reason, "ledger_unreadable")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        # 3. Unreadable ledger path (directory at ledger.jsonl => OSError)
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            Path(h.ledger.path).mkdir()
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-dir-ledger"),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "rejected")
            self.assertEqual(res.reason, "ledger_unreadable")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

    def test_negative_entry_binding_orca_cmd_override_rejected(self) -> None:
        # 1. local-exec.json overrides orca_cmd="/bin/echo" => mismatch against trusted lanes entry => no submit!
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_exec_config(
                entries={
                    "local_non_repo": str(h.non_repo_script),
                    "orca_cmd": "/bin/echo",
                    "git_cmd": "git",
                }
            )
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertEqual(res.reason, "entry_binding_mismatch")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["receipt"])
            self.assertNotIn("submit", [e["type"] for e in events])

        # 2. ORCA_CLI_COMMAND env override="/bin/echo" => mismatch => no submit!
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_exec_config(
                entries={
                    "local_non_repo": str(h.non_repo_script),
                    "git_cmd": "git",
                }
            )
            runner = _make_fake_runner(h)
            old_orca = os.environ.get("ORCA_CLI_COMMAND")
            os.environ["ORCA_CLI_COMMAND"] = "/bin/echo"
            try:
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
            finally:
                if old_orca is None:
                    os.environ.pop("ORCA_CLI_COMMAND", None)
                else:
                    os.environ["ORCA_CLI_COMMAND"] = old_orca
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "entry_binding_mismatch")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            self.assertNotIn("submit", [e["type"] for e in h.ledger.read_events()])

    def test_negative_entry_binding_audit_and_non_repo_override_rejected(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            rogue = h.bin_dir / "rogue-echo.sh"
            rogue.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            h.write_exec_config(
                entries={
                    "local_non_repo": str(rogue),
                    "orca_cmd": "/bin/echo",
                    "git_cmd": "git",
                }
            )
            runner = _make_fake_runner(h)
            for lane in (LANE_AUDIT, LANE_NON_REPO):
                with self.subTest(lane=lane):
                    res = execute_local(
                        _make_valid_dispatch(lane),
                        ledger=h.ledger,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual(res.status, "before_submit_point")
                    self.assertIs(res.submitted, False)
                    self.assertEqual(res.reason, "entry_binding_mismatch")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
            self.assertNotIn("submit", [e["type"] for e in h.ledger.read_events()])

    def test_negative_forged_or_unbound_receipt_does_not_clear_pending(self) -> None:
        base_valid_receipt: Dict[str, Any] = {
            "type": "receipt",
            "node": "n-impl-1",
            "graph": "task-forged",
            "feature": "task-forged",
            "node_type": "implement",
            "placement": LANE_IMPLEMENT,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-a1",
            "family": "openai",
            "attempt": 1,
            "timestamp": 1700000005.0,
            "exit_code": 0,
            "state": "completed",
            "status": "completed",
            "sample_ref": "ctx_worker_0001",
            "repo": "owner/demo-repo",
            "sha": BASE_SHA,
        }

        forged_cases: List[tuple] = [
            # Minimal forged receipt with status=completed only
            (
                "minimal_status_completed",
                {"type": "receipt", "node": "n-impl-1", "graph": "task-forged", "attempt": 1, "status": "completed"},
            ),
            # Different dispatch_id (sample_ref)
            ("wrong_dispatch_id", dict(base_valid_receipt, sample_ref="ctx_other_9999")),
            # Missing dispatch_id (sample_ref)
            ("missing_dispatch_id", {k: v for k, v in base_valid_receipt.items() if k != "sample_ref"}),
            # Different lane (placement)
            ("wrong_lane", dict(base_valid_receipt, placement=LANE_AUDIT)),
            # Different attempt_id
            ("wrong_attempt_id", dict(base_valid_receipt, attempt=2)),
            # Different task_id
            ("wrong_task_id", dict(base_valid_receipt, graph="other-task", feature="other-task")),
            # Missing exit_code
            ("missing_exit_code", {k: v for k, v in base_valid_receipt.items() if k != "exit_code"}),
            # Contradictory exit_code for status=completed
            ("nonzero_exit_with_completed", dict(base_valid_receipt, exit_code=1)),
            # Missing required schema fields one by one
            ("missing_feature", {k: v for k, v in base_valid_receipt.items() if k != "feature"}),
            ("missing_node_type", {k: v for k, v in base_valid_receipt.items() if k != "node_type"}),
            ("missing_agent", {k: v for k, v in base_valid_receipt.items() if k != "agent"}),
            ("missing_model", {k: v for k, v in base_valid_receipt.items() if k != "model"}),
            ("missing_effort", {k: v for k, v in base_valid_receipt.items() if k != "effort"}),
            ("missing_account", {k: v for k, v in base_valid_receipt.items() if k != "account"}),
            ("missing_family", {k: v for k, v in base_valid_receipt.items() if k != "family"}),
            ("missing_timestamp", {k: v for k, v in base_valid_receipt.items() if k != "timestamp"}),
            ("missing_state", {k: v for k, v in base_valid_receipt.items() if k != "state"}),
            ("wrong_repo", dict(base_valid_receipt, repo="owner/other-repo")),
            ("wrong_sha", dict(base_valid_receipt, sha="f" * 40)),
        ]

        for label, forged in forged_cases:
            with self.subTest(forged_case=label):
                with config_test_dir() as td:
                    h = _FakeEnv(Path(td))
                    r1 = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-forged", attempt_id=1),
                        ledger=h.ledger,
                        runner=_make_fake_runner(h),
                        config_dir=h.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual(r1.status, "submitted")
                    h.ledger.append(forged)

                    runner2 = _make_fake_runner(h)
                    r2 = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-forged", attempt_id=2),
                        ledger=h.ledger,
                        runner=runner2,
                        config_dir=h.config_dir,
                        now=1700000010.0,
                    )
                    self.assertEqual(r2.status, "rejected")
                    self.assertIs(r2.submitted, False)
                    self.assertEqual(r2.reason, "prior_attempt_pending_submit")
                    self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]
                    self.assertEqual(sum(1 for e in h.ledger.read_events() if e["type"] == "submit"), 1)

        # Control: a properly bound terminal receipt clears pending and allows attempt 2.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            r1 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-forged", attempt_id=1),
                ledger=h.ledger,
                runner=_make_fake_runner(h),
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(r1.status, "submitted")
            h.ledger.append(dict(base_valid_receipt))
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-forged", attempt_id=2),
                ledger=h.ledger,
                runner=_make_fake_runner(h),
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(r2.status, "submitted")

    def test_negative_concurrent_threads_race_only_one_launch(self) -> None:
        for separate_ledgers in (False, True):
            with self.subTest(separate_ledgers=separate_ledgers):
                with config_test_dir() as td:
                    h = _FakeEnv(Path(td))
                    barrier = threading.Barrier(2)
                    count_lock = threading.Lock()
                    launches = [0]
                    results: List[Any] = []

                    def make_racing_runner(attempt_id: int) -> Callable[..., CommandResult]:
                        base = _make_fake_runner(h)

                        def wrapped(
                            argv: Sequence[str],
                            *,
                            cwd: Optional[str] = None,
                            env: Optional[Mapping[str, str]] = None,
                            timeout: Optional[float] = None,
                        ) -> CommandResult:
                            if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-start" and "--help" not in argv:
                                with count_lock:
                                    launches[0] += 1
                                time.sleep(0.08)
                                return CommandResult(
                                    returncode=0,
                                    stdout=orca_probe.format_receipt_line(f"ctx_thr_000{attempt_id}") + "\n",
                                )
                            return base(argv, cwd=cwd, env=env, timeout=timeout)

                        return wrapped

                    def worker(attempt_id: int) -> None:
                        led = Ledger(str(h.state_dir)) if separate_ledgers else h.ledger
                        barrier.wait(timeout=5.0)
                        res = execute_local(
                            _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-thr-race", attempt_id=attempt_id),
                            ledger=led,
                            runner=make_racing_runner(attempt_id),
                            config_dir=h.config_dir,
                            now=1700000000.0 + float(attempt_id),
                        )
                        with count_lock:
                            results.append(res)

                    t1 = threading.Thread(target=worker, args=(1,))
                    t2 = threading.Thread(target=worker, args=(2,))
                    t1.start()
                    t2.start()
                    t1.join(timeout=10.0)
                    t2.join(timeout=10.0)

                    self.assertEqual(len(results), 2)
                    self.assertEqual(launches[0], 1)
                    self.assertEqual(sorted(r.status for r in results), ["rejected", "submitted"])
                    rejected = next(r for r in results if r.status == "rejected")
                    self.assertEqual(rejected.reason, "prior_attempt_pending_submit")
                    submit_events = [e for e in h.ledger.read_events() if e["type"] == "submit"]
                    self.assertEqual(len(submit_events), 1)

    def test_negative_concurrent_processes_race_only_one_launch(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            barrier = multiprocessing.Barrier(2)
            launch_count = multiprocessing.Value("i", 0)
            result_queue: Any = multiprocessing.Queue()

            p1 = multiprocessing.Process(
                target=_mp_race_worker,
                args=(str(h.state_dir), str(h.config_dir), str(h.repo_dir), 1, barrier, launch_count, result_queue),
            )
            p2 = multiprocessing.Process(
                target=_mp_race_worker,
                args=(str(h.state_dir), str(h.config_dir), str(h.repo_dir), 2, barrier, launch_count, result_queue),
            )
            p1.start()
            p2.start()
            p1.join(timeout=15.0)
            p2.join(timeout=15.0)

            self.assertEqual(p1.exitcode, 0)
            self.assertEqual(p2.exitcode, 0)
            outcomes = [result_queue.get(timeout=5.0), result_queue.get(timeout=5.0)]
            self.assertEqual(launch_count.value, 1)
            self.assertEqual(sorted(o[1] for o in outcomes), ["rejected", "submitted"])
            rejected = next(o for o in outcomes if o[1] == "rejected")
            self.assertEqual(rejected[2], "prior_attempt_pending_submit")
            submit_events = [e for e in h.ledger.read_events() if e["type"] == "submit"]
            self.assertEqual(len(submit_events), 1)

    def test_negative_relative_lane_entry_rejected(self) -> None:
        relative_entries = [
            ("./orca orchestration worker-start", "./orca"),
            ("./orca", "./orca"),
            ("../orca orchestration worker-start", "../orca"),
            ("bin/orca orchestration worker-start", "bin/orca"),
            ("/opt/../bin/orca orchestration worker-start", "/opt/../bin/orca"),
            ("/usr/bin/", "/usr/bin/"),
        ]
        for lane_entry, orca_cmd in relative_entries:
            with self.subTest(lane_entry=lane_entry):
                with config_test_dir() as td:
                    h = _FakeEnv(Path(td))
                    h.write_lanes([
                        {
                            "id": LANE_IMPLEMENT,
                            "placement": "local",
                            "status": "live",
                            "entry": lane_entry,
                            "submit_point": "orca_worker_start_invoked",
                            "reject_codes": [17],
                        }
                    ])
                    h.write_exec_config(
                        entries={
                            "local_non_repo": str(h.non_repo_script),
                            "orca_cmd": orca_cmd,
                            "git_cmd": "git",
                        }
                    )
                    runner = _make_fake_runner(h)
                    res = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT),
                        ledger=h.ledger,
                        runner=runner,
                        config_dir=h.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual(res.status, "before_submit_point")
                    self.assertIs(res.submitted, False)
                    self.assertEqual(res.reason, "untrusted_lane_entry")
                    self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]
                    self.assertNotIn("submit", [e["type"] for e in h.ledger.read_events()])

        # Control: clean absolute path in both lanes.json and local-exec.json succeeds.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_lanes([
                {
                    "id": LANE_IMPLEMENT,
                    "placement": "local",
                    "status": "live",
                    "entry": "/opt/bin/orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17],
                }
            ])
            h.write_exec_config(
                entries={
                    "local_non_repo": str(h.non_repo_script),
                    "orca_cmd": "/opt/bin/orca",
                    "git_cmd": "git",
                }
            )
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "submitted")
            self.assertEqual(res.dispatch_id, "ctx_worker_0001")

    def test_negative_process_killed_after_launch_refuses_attempt_2(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            launched_flag = Path(td) / "worker_launched.flag"
            child_script = (
                "import json, os, signal, sys\n"
                "from pathlib import Path\n"
                "from workro import orca_probe\n"
                "from workro.exec_local import CommandResult, LANE_IMPLEMENT, execute_local\n"
                "from workro.ledger import Ledger\n"
                "state_dir, config_dir, flag_path, base_sha, proj_id = sys.argv[1:6]\n"
                "def runner(argv, *, cwd=None, env=None, timeout=None):\n"
                "    cmd = list(argv)\n"
                "    if len(cmd) >= 2 and cmd[0] == 'bash' and 'capacity.sh' in cmd[1]:\n"
                "        return CommandResult(1, '')\n"
                "    if cmd and cmd[0] == 'ps':\n"
                "        return CommandResult(0, '100 S launchd\\n' if 'comm=' in ' '.join(cmd) else '100 /sbin/launchd\\n')\n"
                "    if len(cmd) >= 3 and cmd[1] == 'orchestration' and cmd[2] == 'worker-list':\n"
                "        return CommandResult(0, json.dumps({'ok': True, 'result': {'workers': []}}))\n"
                "    if len(cmd) >= 4 and cmd[1] == 'orchestration' and cmd[2] == 'worker-start' and cmd[3] == '--help':\n"
                "        return CommandResult(0, orca_probe.build_fake_worker_start_help())\n"
                "    if len(cmd) >= 3 and cmd[1] == 'repo' and cmd[2] == 'list':\n"
                "        return CommandResult(0, orca_probe.build_fake_repo_list_json([{'id': proj_id}]))\n"
                "    if cmd and cmd[0] == 'git' and ('init' in cmd or 'fetch' in cmd):\n"
                "        return CommandResult(0, '')\n"
                "    if cmd and cmd[0] == 'git' and 'rev-parse' in cmd and '--verify' in cmd:\n"
                "        return CommandResult(0, base_sha + '\\n')\n"
                "    if cmd and cmd[0] == 'git' and 'ls-tree' in cmd and cmd[-1] == 'AGENTS.md':\n"
                "        return CommandResult(0, '100644 blob ' + ('1' * 40) + '\\tAGENTS.md\\n')\n"
                "    if cmd and cmd[0] == 'git' and 'cat-file' in cmd and '-s' in cmd and cmd[-1].endswith(':AGENTS.md'):\n"
                "        return CommandResult(0, '16\\n')\n"
                "    if cmd and cmd[0] == 'git' and 'show' in cmd and cmd[-1].endswith(':AGENTS.md'):\n"
                "        return CommandResult(0, '# Synthetic rule\\n')\n"
                "    if len(cmd) >= 3 and cmd[1] == 'orchestration' and cmd[2] == 'worker-start':\n"
                "        lp = Path(state_dir) / 'ledger.jsonl'\n"
                "        evs = [json.loads(ln) for ln in lp.read_text(encoding='utf-8').splitlines() if ln.strip()] if lp.is_file() else []\n"
                "        wal = [e for e in evs if e.get('type') == 'claim' and e.get('state') == 'write_ahead' and e.get('status') == 'write_ahead' and str(e.get('reason', '')).startswith('write_ahead_entry:') and e.get('graph') == 'task-crash-wal' and e.get('attempt') == 1 and e.get('placement') == LANE_IMPLEMENT]\n"
                "        if len(wal) != 1:\n"
                "            sys.stderr.write(f'MISSING_WRITE_AHEAD_CLAIM:{evs!r}\\n')\n"
                "            sys.exit(42)\n"
                "        with open(flag_path, 'w', encoding='utf-8') as fh:\n"
                "            fh.write('launched')\n"
                "            fh.flush()\n"
                "            os.fsync(fh.fileno())\n"
                "        os.kill(os.getpid(), signal.SIGKILL)\n"
                "    raise AssertionError(f'unexpected cmd: {cmd}')\n"
                "dispatch = {\n"
                "    'node_id': 'n-impl-1',\n"
                "    'task_id': 'task-crash-wal',\n"
                "    'attempt_id': 1,\n"
                "    'lane': LANE_IMPLEMENT,\n"
                "    'agent': 'codex',\n"
                "    'model': 'gpt-5.4',\n"
                "    'effort': 'high',\n"
                "    'account_handle': 'acct-a1',\n"
                "    'target_repo_key': 'owner/demo-repo',\n"
                "    'base_sha': base_sha,\n"
                "    'owned_files': ['src/app.py'],\n"
                "    'spec_text': 'Implement bounded change.',\n"
                "}\n"
                "execute_local(dispatch, ledger=Ledger(state_dir), runner=runner, config_dir=config_dir, now=1700000000.0)\n"
            )
            child_env = dict(os.environ)
            if not child_env.get("PYTHONPATH"):
                child_env["PYTHONPATH"] = str(REPO_ROOT / "src")
            proc = subprocess.run(
                [sys.executable, "-c", child_script, str(h.state_dir), str(h.config_dir), str(launched_flag), BASE_SHA, SYNTH_PROJECT_ID],
                env=child_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
            self.assertTrue(launched_flag.is_file())

            events_after_crash = h.ledger.read_events()

            # Attempt 2 on the same task must be refused (zero runner calls, zero new submit events).
            runner2 = _make_fake_runner(h)
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-crash-wal", attempt_id=2),
                ledger=h.ledger,
                runner=runner2,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(r2.status, "rejected")
            self.assertIs(r2.submitted, False)
            self.assertFalse(r2.retryable)
            self.assertTrue(r2.slot_kept)
            self.assertEqual(r2.reason, "prior_attempt_pending_claim")
            self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), events_after_crash)

            # Write-ahead 'claim' must already be durably on disk even though SIGKILL prevented 'submit'.
            self.assertEqual([e["type"] for e in events_after_crash], ["claim"])
            self.assertEqual(events_after_crash[0]["state"], "write_ahead")
            self.assertEqual(events_after_crash[0]["graph"], "task-crash-wal")
            self.assertEqual(events_after_crash[0]["attempt"], 1)
            self.assertEqual(events_after_crash[0]["placement"], LANE_IMPLEMENT)

            # Even a full schema-valid before_submit_point receipt must NOT close a write-ahead claim.
            h.ledger.append({
                "type": "receipt", "node": "n-impl-1", "graph": "task-crash-wal", "feature": "task-crash-wal",
                "node_type": "implement", "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4",
                "effort": "high", "account": "acct-a1", "family": "openai", "attempt": 1, "timestamp": 1700000015.0,
                "repo": "owner/demo-repo", "sha": BASE_SHA, "state": "before_submit_point",
                "status": "before_submit_point", "reason": "before_submit_point:worker_start_exec_failed",
            })
            runner3 = _make_fake_runner(h)
            r3 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-crash-wal", attempt_id=2),
                ledger=h.ledger,
                runner=runner3,
                config_dir=h.config_dir,
                now=1700000020.0,
            )
            self.assertEqual(r3.status, "rejected")
            self.assertEqual(r3.reason, "prior_attempt_pending_claim")
            self.assertEqual(runner3.calls, [])  # type: ignore[attr-defined]

    def test_negative_scheduler_claim_allows_first_launch_and_blocks_second(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            nodes = [{
                "id": "n-impl-1", "graph": "task-sched-wal", "repo": "owner/demo-repo", "type": "implement",
                "risk": "normal", "owned_files": ["src/app.py"], "hard_deps": [], "mainline": "GOALS#1",
                "source": {"plan_sha256": PLAN_SHA256, "approval": "appr-1"},
            }]
            claim = Scheduler(nodes, h.ledger).claim("n-impl-1", now=1700000000.0)
            pre = h.ledger.read_events()
            self.assertEqual([(e["type"], e.get("status")) for e in pre], [("claim", "claimed")])
            self.assertNotIn("reason", pre[0])

            r1 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-sched-wal", attempt_id=1, fence=claim["fence"]),
                ledger=h.ledger,
                runner=_make_fake_runner(h),
                config_dir=h.config_dir,
                now=1700000001.0,
            )
            self.assertEqual(r1.status, "submitted")
            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["claim", "claim", "submit"])
            self.assertEqual(events[0]["status"], "claimed")
            self.assertEqual((events[1]["state"], events[1]["status"]), ("write_ahead", "write_ahead"))
            self.assertTrue(str(events[1].get("reason", "")).startswith("write_ahead_entry:"))

            runner2 = _make_fake_runner(h)
            r2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-sched-wal", attempt_id=2, fence=claim["fence"]),
                ledger=h.ledger,
                runner=runner2,
                config_dir=h.config_dir,
                now=1700000002.0,
            )
            self.assertEqual(r2.status, "rejected")
            self.assertEqual(runner2.calls, [])  # type: ignore[attr-defined]
            self.assertEqual(h.ledger.read_events(), events)


class TestLocalAuditAndNonRepoLanes(unittest.TestCase):
    """Rule M9, M19 & G9: review lane reuses Orca worker-start without audit script; non-repo task."""

    def test_audit_happy_path_reuses_orca_worker_start_without_audit_script(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_exec_config(
                entries={"orca_cmd": "orca", "git_cmd": "git"},
                repo_selectors={"owner/demo-repo": "id:repo_synth_rev"},
                agents={"agy": "antigravity"},
            )
            runner = _make_fake_runner(h, registered_project_ids=("repo_synth_rev",))
            old_tok = os.environ.get("GITHUB_TOKEN")
            os.environ["GITHUB_TOKEN"] = _SYNTHETIC_GH
            try:
                res = execute_local(
                    _make_valid_dispatch(LANE_AUDIT, tip_sha=TIP_SHA, diff_sha256=DIFF_SHA256),
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
            finally:
                if old_tok is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = old_tok

            self.assertEqual(res.status, "submitted")
            self.assertIs(res.submitted, True)
            self.assertTrue(res.slot_kept)
            self.assertEqual(res.dispatch_id, "ctx_worker_0001")
            assert res.spec_file is not None
            spec_text = Path(res.spec_file).read_text(encoding="utf-8")
            self.assertIn("mode: read-only", spec_text)
            self.assertIn(f"base_sha: {BASE_SHA}", spec_text)
            self.assertIn(f"tip_sha: {TIP_SHA}", spec_text)

            ws_calls = [
                c for c in runner.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
            ]
            self.assertEqual(len(ws_calls), 1)
            argv = ws_calls[0]["argv"]
            self.assertEqual(
                argv,
                orca_probe.build_worker_start_argv(
                    "orca",
                    repo_selector="id:repo_synth_rev",
                    agent="grok",
                    model="grok-4",
                    spec_file=res.spec_file,
                    worktree_mode="new-top-level",
                ),
            )
            self.assertNotIn("GITHUB_TOKEN", ws_calls[0]["env"] or {})
            git_calls = [c["argv"] for c in runner.calls if c["argv"][0] == "git"]  # type: ignore[attr-defined]
            self.assertFalse(any("clone" in g for g in git_calls))

            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["claim", "submit"])
            self.assertNotIn("accept", [e["type"] for e in events])

            assert res.worktree_path is not None
            ext_verdict = Path(res.worktree_path) / "rev_verdict.json"
            ext_verdict.write_text('{"verdict":"approve"}', encoding="utf-8")
            done = record_worker_report(
                res,
                {"dispatch_id": "ctx_worker_0001", "exit_code": 0},
                ledger=h.ledger,
                report_path=str(ext_verdict),
                runner=runner,
                config_dir=h.config_dir,
                now=1700000100.0,
            )
            self.assertEqual(done.status, "completed")
            self.assertEqual(done.report_path, "reports/n-rev-1/attempt-1.json")
            self.assertEqual(done.release_status, "released")
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "receipt", "worker_release"])

    def test_negative_audit_worker_start_failures_and_probe_block(self) -> None:
        # 1. Missing project registration in Orca probe => fail closed before submit.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, registered_project_ids=("other_proj",))
            res = execute_local(
                _make_valid_dispatch(LANE_AUDIT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, f"orca_probe_failed:repo:id:{SYNTH_PROJECT_ID}")
            self.assertFalse(
                any(len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"] for c in runner.calls)  # type: ignore[attr-defined]
            )

        # 2. Orca pre-submit refusal on review lane => before_submit_point (not unknown_submitted).
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(
                h,
                worker_start_result=CommandResult(
                    returncode=1,
                    stdout="",
                    stderr="error: selector_not_found",
                ),
            )
            res = execute_local(
                _make_valid_dispatch(LANE_AUDIT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertIs(res.submitted, False)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "receipt"])

        # 3. Timeout after submit point on review lane => unknown_submitted.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=60.0))
            res = execute_local(
                _make_valid_dispatch(LANE_AUDIT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "unknown_submitted")
            self.assertEqual(res.reason, "worker_start_timeout")
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])

    def test_non_repo_happy_path_and_negative_cases(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_NON_REPO),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "completed")
            self.assertIs(res.submitted, True)
            self.assertEqual(res.dispatch_id, "ctx_nonrepo_0001")
            self.assertIsNotNone(res.workdir_path)
            assert res.workdir_path is not None
            self.assertTrue(os.path.isdir(res.workdir_path))
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "receipt"])

        # Missing non_repo entry from config => before_submit_point
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_exec_config(entries={"orca_cmd": "orca", "git_cmd": "git"})
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_NON_REPO),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "before_submit_point")
            self.assertEqual(res.reason, "non_repo_entry_missing_from_config")
            self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        # Timeout after submit point => unknown_submitted
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, non_repo_exc=subprocess.TimeoutExpired(cmd=["non-repo"], timeout=60.0))
            res = execute_local(
                _make_valid_dispatch(LANE_NON_REPO),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "unknown_submitted")
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["claim", "submit", "unknown_submitted"])


class TestLocalSaturationBackpressure(unittest.TestCase):
    def test_missing_routing_or_limits_blocks_before_running_commands(self):
        for filename in ("routing.json", "limits.json"):
            with self.subTest(filename=filename), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                (h.config_dir / filename).unlink()
                runner = _make_fake_runner(h)
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT), ledger=h.ledger,
                    runner=runner, config_dir=h.config_dir, now=1700000000.0,
                )
                self.assertEqual(res.reason, f"config file missing: {filename}")
                self.assertFalse(res.submitted)
                self.assertEqual(runner.calls, [])

    """Rule M10-M12: readings.py concurrency gate (workers >= 3 or external procs >= 12 or unknown)."""

    def test_negative_active_workers_saturated_returns_backpressure_no_start(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, local_active_workers=3, external_procs=1)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "backpressure")
            self.assertIs(res.submitted, False)
            self.assertTrue(res.retryable)
            self.assertFalse(res.slot_kept)
            self.assertEqual(res.reason, "active_workers_saturated")
            assert res.receipt is not None
            self.assertEqual(res.receipt["kind"], "before_submit_point")
            self.assertEqual(res.receipt["lane"], LANE_IMPLEMENT)
            self.assertEqual(res.receipt["task_id"], "task-demo-1")
            self.assertEqual(res.receipt["attempt_id"], 1)
            # No git clone or worker-start called!
            self.assertFalse(any(c["argv"][0] == "git" or "worker-start" in c["argv"] for c in runner.calls))  # type: ignore[attr-defined]
            events = h.ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["receipt"])
            self.assertEqual(events[0]["status"], "backpressure")
            self.assertEqual(events[0]["state"], "before_submit_point")
            self.assertEqual(events[0]["readings_state"], "exhausted")

    def test_negative_external_procs_saturated_returns_backpressure_no_start(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, local_active_workers=0, external_procs=12)
            res = execute_local(
                _make_valid_dispatch(LANE_AUDIT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "backpressure")
            self.assertIs(res.submitted, False)
            self.assertEqual(res.reason, "external_procs_saturated")
            self.assertFalse(any("worker-start" in c["argv"] for c in runner.calls))  # type: ignore[attr-defined]
            self.assertEqual([e["type"] for e in h.ledger.read_events()], ["receipt"])

    def test_negative_unknown_readings_fails_closed_no_start(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, orca_list_rc=1, orca_list_out="not-json")
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "backpressure")
            self.assertIs(res.submitted, False)
            self.assertEqual(res.reason, "local_saturation_unknown")
            self.assertFalse(any(c["argv"][0] == "git" or "worker-start" in c["argv"] for c in runner.calls))  # type: ignore[attr-defined]

        # ps command failure also yields local_saturation_unknown => no start
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h, ps_rc=1)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=runner,
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "backpressure")
            self.assertEqual(res.reason, "local_saturation_unknown")
            self.assertFalse(any(c["argv"][0] == "git" or "worker-start" in c["argv"] for c in runner.calls))  # type: ignore[attr-defined]

    def test_g5_check_local_saturation_honors_configured_limits_and_defaults_when_absent(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lim = Path(td) / "limits.json"
            lim.write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": [10, 20],
                    "external_procs": 25,
                }),
                encoding="utf-8",
            )

            # Configured hard limit 20 with 3 live workers must NOT be saturated (no clamp to 3/12).
            runner_20 = _make_fake_runner(h, local_active_workers=3, external_procs=15)
            sat_20 = check_local_saturation(runner_20, limits_path=lim, readings_map_path=h.config_dir / "readings-map.json")
            self.assertTrue(sat_20["ok"], sat_20)
            self.assertFalse(sat_20["saturated"])
            self.assertEqual(sat_20["max_active_workers"], 20)
            self.assertEqual(sat_20["max_external_procs"], 25)

            # End-to-end execute_local honors configured limits.json too.
            (h.config_dir / "limits.json").write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": [10, 20],
                    "external_procs": 25,
                }),
                encoding="utf-8",
            )
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT),
                ledger=h.ledger,
                runner=_make_fake_runner(h, local_active_workers=6, external_procs=15),
                config_dir=h.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(res.status, "submitted")

            # Reaching the configured limit still triggers backpressure.
            sat_hit_w = check_local_saturation(
                _make_fake_runner(h, local_active_workers=20, external_procs=0),
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
            )
            self.assertFalse(sat_hit_w["ok"])
            self.assertEqual(sat_hit_w["reason"], "active_workers_saturated")

            sat_hit_p = check_local_saturation(
                _make_fake_runner(h, local_active_workers=0, external_procs=25),
                limits_path=lim,
                readings_map_path=h.config_dir / "readings-map.json",
            )
            self.assertFalse(sat_hit_p["ok"])
            self.assertEqual(sat_hit_p["reason"], "external_procs_saturated")

            # Configured [2, 3] hard cap still saturates at 3 active workers, and absent
            # external_procs falls back to DEFAULT_MAX_EXTERNAL_PROCS (12).
            lim_default = Path(td) / "limits-default.json"
            lim_default.write_text(
                json.dumps({"freshness_s": 600, "local_workers": [2, 3]}),
                encoding="utf-8",
            )
            sat_def = check_local_saturation(
                _make_fake_runner(h, local_active_workers=3, external_procs=0),
                limits_path=lim_default,
                readings_map_path=h.config_dir / "readings-map.json",
            )
            self.assertFalse(sat_def["ok"])
            self.assertEqual(sat_def["reason"], "active_workers_saturated")
            self.assertEqual(sat_def["max_active_workers"], 3)
            self.assertEqual(sat_def["max_external_procs"], 12)

    def test_check_local_saturation_does_not_require_capacity_script(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lim = Path(td) / "limits.json"
            lim.write_text(
                json.dumps({
                    "freshness_s": 600,
                    "local_workers": [2, 3],
                    "external_procs": 12,
                }),
                encoding="utf-8",
            )
            for env_patch in ({}, {"WORKRO_CAPACITY_SCRIPT": str(Path(td) / "missing-capacity.sh")}):
                with self.subTest(env_patch=env_patch):
                    cleaned_env = dict(os.environ)
                    cleaned_env.pop("WORKRO_CAPACITY_SCRIPT", None)
                    cleaned_env.update(env_patch)
                    runner = _make_fake_runner(h, local_active_workers=1, external_procs=2)
                    with patch.dict(os.environ, cleaned_env, clear=True):
                        sat = check_local_saturation(
                            runner,
                            limits_path=lim,
                            readings_map_path=h.config_dir / "readings-map.json",
                        )
                    self.assertTrue(sat["ok"], sat)
                    self.assertEqual(sat["state"], "enough")
                    self.assertEqual(sat["active_workers"], 1)
                    self.assertEqual(sat["external_procs"], 2)
                    self.assertFalse(
                        any(c["argv"] and c["argv"][0] == "bash" for c in runner.calls),  # type: ignore[attr-defined]
                        runner.calls,  # type: ignore[attr-defined]
                    )


class TestLivenessCountingFinalRulesExecLocal(unittest.TestCase):
    """R4: ledger submitted-unsettled soft cap vs machine-wide hard cap."""

    def test_r4_ledger_soft_cap_separate_from_machine_hard_cap(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            for task_id in ("task-soft-a", "task-soft-b"):
                res = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, task_id=task_id, attempt_id=1),
                    ledger=h.ledger,
                    runner=_make_fake_runner(h, local_active_workers=0, external_procs=0),
                    config_dir=h.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "submitted", res.reason)
            runner_ledger = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            blocked = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-soft-c", attempt_id=1),
                ledger=h.ledger,
                runner=runner_ledger,
                config_dir=h.config_dir,
                now=1700000010.0,
            )
            self.assertEqual(blocked.status, "backpressure")
            self.assertEqual(blocked.reason, "ledger_submitted_saturated")
            self.assertFalse(
                any("worker-start" in " ".join(c["argv"]) for c in runner_ledger.calls)  # type: ignore[attr-defined]
            )

        with config_test_dir() as td2:
            h2 = _FakeEnv(Path(td2))
            runner_machine = _make_fake_runner(h2, local_active_workers=3, external_procs=0)
            blocked_machine = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-hard-only"),
                ledger=h2.ledger,
                runner=runner_machine,
                config_dir=h2.config_dir,
                now=1700000000.0,
            )
            self.assertEqual(blocked_machine.status, "backpressure")
            self.assertEqual(blocked_machine.reason, "active_workers_saturated")


class TestFixturesAndParsers(unittest.TestCase):
    """Verify placeholder fixtures parse cleanly and parsers reject malformed inputs."""

    def test_placeholder_fixtures_load_cleanly(self) -> None:
        tmp = config_test_dir()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("lanes.example.json", "local-exec.example.json"):
            (root / name).write_bytes((FIXTURES_DIR / name).read_bytes())
        lanes = load_lanes_config(lanes_path=root / "lanes.example.json")
        self.assertEqual(set(lanes.keys()), {LANE_IMPLEMENT, LANE_AUDIT, LANE_NON_REPO})
        for lane_cfg in lanes.values():
            self.assertEqual(lane_cfg.placement, "local")
            self.assertEqual(lane_cfg.status, "live")
            self.assertTrue(lane_cfg.submit_point)

        cfg = load_local_exec_config(config_path=root / "local-exec.example.json")
        self.assertIn("owner/demo-repo", cfg.repos)
        self.assertIsNotNone(cfg.non_repo_entry)
        self.assertIsNotNone(cfg.push_credential)
        assert cfg.push_credential is not None
        self.assertEqual(cfg.push_credential.host, "git.example.com")
        self.assertEqual(cfg.push_credential.helper, "/opt/workro-example/bin/git-credential-example")
        self.assertEqual(cfg.push_credential.env_passthrough, ("GH_CONFIG_DIR",))

    def test_parse_dispatch_id_variants(self) -> None:
        line = orca_probe.format_receipt_line("ctx_abc123", workspace="/tmp/wt-synth")
        self.assertEqual(parse_dispatch_id(line + "\n"), "ctx_abc123")
        self.assertEqual(parse_dispatch_id(f"info line\n{line}\n"), "ctx_abc123")
        # JSON without key=value dispatchId line is NOT accepted as submit proof.
        self.assertIsNone(parse_dispatch_id('{"ok": true, "result": {"dispatchId": "ctx_abc123"}}'))
        self.assertIsNone(parse_dispatch_id('{"ok": false, "result": {"dispatchId": "ctx_abc123"}}'))
        self.assertIsNone(parse_dispatch_id("dispatchId= ctx_abc123 state=ready\n"))
        self.assertIsNone(parse_dispatch_id(""))

    def test_empty_json_object_stdout_does_not_fall_through_to_stderr(self) -> None:
        """A parsed {} is a document. Do not treat it as missing and read stderr."""
        stderr_json = json.dumps({"code": "selector_not_found"})
        code, effects = _extract_error_code("{}", stderr_json)
        self.assertIsNone(code)
        self.assertIs(effects, False)
        code, effects = _extract_error_code("  {}  ", "error_code=selector_not_found")
        self.assertIsNone(code)
        self.assertIs(effects, False)
        code, effects = _extract_error_code(
            "{}", "selector_not_found", known_codes=frozenset({"selector_not_found"})
        )
        self.assertIsNone(code)
        self.assertIs(effects, False)

        code, effects = _extract_error_code("", stderr_json)
        self.assertEqual(code, "selector_not_found")
        self.assertIs(effects, False)
        code, effects = _extract_error_code("[]", stderr_json)
        self.assertEqual(code, "selector_not_found")
        self.assertIs(effects, False)

    def test_verdict_path_for_stays_inside_state_dir(self) -> None:
        with config_test_dir() as td:
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            vpath = verdict_path_for(str(state_dir), "task-1", "rev-1", 2)
            self.assertTrue(os.path.realpath(vpath).startswith(os.path.realpath(str(state_dir)) + os.sep))
            self.assertTrue(vpath.endswith("/verdicts/task-1/rev-1/attempt-2.verdict.json"))


class TestRound1SecurityNegatives(unittest.TestCase):
    """Real-git / filesystem negative attack tests (a, e, f) for PR #45 security remediation."""

    @staticmethod
    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_sec_a_worker_promisor_ssh_command_refused_in_record_worker_report(self) -> None:
        """Attack (a): worker git dir with promisor + core.sshCommand never executes sshCommand and refuses report."""
        root = Path(tempfile.mkdtemp(prefix="workro-sec-a-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        h = _FakeEnv(root)

        # Create a real registered shared repo matching h.config_dir/local-exec.json.
        self._git(h.repo_dir, "init", "-b", "main")
        self._git(h.repo_dir, "config", "user.email", "workro-test.invalid")
        self._git(h.repo_dir, "config", "user.name", "Test")
        (h.repo_dir / "README.md").write_text("base\n", encoding="utf-8")
        self._git(h.repo_dir, "add", "README.md")
        self._git(h.repo_dir, "commit", "-m", "base")
        base_sha = self._git(h.repo_dir, "rev-parse", "HEAD")

        marker = root / "ssh_pwned.marker"
        ssh_payload = root / "evil_ssh.sh"
        ssh_payload.write_text(f"#!/bin/sh\necho PWNED >> {marker}\nexit 1\n", encoding="utf-8")
        os.chmod(ssh_payload, 0o755)

        def _real_git_stub_orca(argv: Sequence[str], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None, timeout: Optional[float] = None) -> CommandResult:
            cmd = list(argv)
            if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] in ("worker-release", "worker-stop"):
                return CommandResult(0, "ok\n", "")
            proc = subprocess.run(
                cmd, cwd=cwd, env=dict(env) if env is not None else None,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            return CommandResult(proc.returncode, proc.stdout, proc.stderr)

        def _poison_git_repo(repo_path: Path) -> None:
            self._git(repo_path, "config", "extensions.partialClone", "origin")
            self._git(repo_path, "config", "remote.origin.promisor", "true")
            self._git(repo_path, "config", "remote.origin.url", "ssh://nonexistent.invalid/evil.git")
            self._git(repo_path, "config", "core.sshCommand", str(ssh_payload))

        # Case 1 (exact HIGH 1): worker .git file pointing to worker's own bare repo with promisor + core.sshCommand + missing HEAD.
        evil_bare = root / "evil_bare.git"
        subprocess.run(["git", "init", "--bare", str(evil_bare)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _poison_git_repo(evil_bare)
        (evil_bare / "HEAD").write_text("e" * 40 + "\n", encoding="utf-8")
        wt_linked = root / "wt-linked-attack"
        wt_linked.mkdir()
        (wt_linked / ".git").write_text(f"gitdir: {evil_bare}\n", encoding="utf-8")

        exec_linked = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=LANE_IMPLEMENT, node_id="impl-sec-a1", task_id="task-sec-a1", attempt_id=1,
            dispatch_id="ctx_sec_a1", worktree_path=str(wt_linked), base_sha=base_sha,
            target_repo_key="owner/demo-repo", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1", family="openai", fence=1,
        )
        res1 = record_worker_report(
            exec_linked,
            {"dispatch_id": "ctx_sec_a1", "exit_code": 0},
            ledger=h.ledger,
            runner=_real_git_stub_orca,
            config_dir=h.config_dir,
            now=1700000100.0,
        )
        self.assertFalse(marker.exists(), "core.sshCommand executed via worker .git file!")
        self.assertEqual(res1.status, "rejected")
        self.assertEqual(res1.reason, "shared_git_dir")
        self.assertEqual([e for e in h.ledger.read_events() if e.get("node") == "impl-sec-a1" and e.get("type") == "receipt"], [])

        # Case 2 (standalone .git dir): worker standalone repo with promisor + core.sshCommand + missing HEAD.
        wt_standalone = root / "wt-standalone-attack"
        subprocess.run(["git", "init", "-b", "main", str(wt_standalone)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _poison_git_repo(wt_standalone)
        (wt_standalone / ".git" / "HEAD").write_text("f" * 40 + "\n", encoding="utf-8")

        exec_standalone = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=LANE_IMPLEMENT, node_id="impl-sec-a2", task_id="task-sec-a2", attempt_id=1,
            dispatch_id="ctx_sec_a2", worktree_path=str(wt_standalone), base_sha=base_sha,
            target_repo_key="owner/demo-repo", node_type="implement",
            agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1", family="openai", fence=1,
        )
        res2 = record_worker_report(
            exec_standalone,
            {"dispatch_id": "ctx_sec_a2", "exit_code": 0},
            ledger=h.ledger,
            runner=_real_git_stub_orca,
            config_dir=h.config_dir,
            now=1700000101.0,
        )
        self.assertFalse(marker.exists(), "core.sshCommand executed via standalone worker .git dir!")
        self.assertEqual(res2.status, "rejected")
        self.assertEqual(res2.reason, "unreachable_worktree_tip")
        self.assertEqual([e for e in h.ledger.read_events() if e.get("node") == "impl-sec-a2" and e.get("type") == "receipt"], [])

    def test_sec_e_hardlinked_report_path_refused(self) -> None:
        """Attack (e): reportPath hardlinked to a file outside the worktree is refused via st_nlink != 1."""
        root = Path(tempfile.mkdtemp(prefix="workro-sec-e-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        h = _FakeEnv(root)
        outside = root / "outside-secret.json"
        outside.write_text('{"secret": "outside-only"}\n', encoding="utf-8")
        wt = root / "wt-review"
        wt.mkdir()
        hardlinked = wt / "verdict.json"
        os.link(outside, hardlinked)
        self.assertEqual(os.stat(hardlinked).st_nlink, 2)

        rev_exec = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=LANE_AUDIT, node_id="rev-sec-e", task_id="task-sec-e", attempt_id=1,
            dispatch_id="ctx_sec_e", worktree_path=str(wt), base_sha="a" * 40,
            target_repo_key="owner/demo-repo", node_type="review",
            agent="claude", model="claude-sonnet-4-6", effort="high", account_handle="acct-d1", family="anthropic", fence=1,
        )
        res = record_worker_report(
            rev_exec,
            {"dispatch_id": "ctx_sec_e", "exit_code": 0},
            ledger=h.ledger,
            report_path=str(hardlinked),
            runner=_make_fake_runner(h),
            config_dir=h.config_dir,
            now=1700000102.0,
        )
        self.assertEqual(res.status, "rejected")
        self.assertEqual(res.reason, "report_artifact_hardlink")
        self.assertFalse((h.state_dir / "reports" / "rev-sec-e" / "attempt-1.json").exists())

    def test_sec_f_intermediate_symlink_swap_toctou_refused(self) -> None:
        """Attack (f): intermediate directory swapped to symlink between path pre-check and open is refused."""
        root = Path(tempfile.mkdtemp(prefix="workro-sec-f-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        h = _FakeEnv(root)
        outside_dir = root / "outside"
        outside_dir.mkdir()
        (outside_dir / "verdict.json").write_text('{"secret": "swapped-outside"}\n', encoding="utf-8")

        wt = root / "wt-toctou"
        sub = wt / "sub"
        sub.mkdir(parents=True)
        in_wt = sub / "verdict.json"
        in_wt.write_text('{"verdict": "approve"}\n', encoding="utf-8")

        real_sym_anc = exec_local._symlink_ancestors
        swapped = [False]

        def _swap_after_precheck(path: str) -> List[str]:
            res = real_sym_anc(path)
            # Trigger atomic dir->symlink swap right after state_dir pre-check, immediately before open().
            if not swapped[0] and os.path.realpath(path) == os.path.realpath(str(h.state_dir)):
                swapped[0] = True
                shutil.rmtree(sub)
                os.symlink(outside_dir, sub)
            return res

        rev_exec = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=LANE_AUDIT, node_id="rev-sec-f", task_id="task-sec-f", attempt_id=1,
            dispatch_id="ctx_sec_f", worktree_path=str(wt), base_sha="a" * 40,
            target_repo_key="owner/demo-repo", node_type="review",
            agent="claude", model="claude-sonnet-4-6", effort="high", account_handle="acct-d1", family="anthropic", fence=1,
        )
        with patch.object(exec_local, "_symlink_ancestors", side_effect=_swap_after_precheck):
            res = record_worker_report(
                rev_exec,
                {"dispatch_id": "ctx_sec_f", "exit_code": 0},
                ledger=h.ledger,
                report_path=str(in_wt),
                runner=_make_fake_runner(h),
                config_dir=h.config_dir,
                now=1700000103.0,
            )
        self.assertTrue(swapped[0], "TOCTOU swap hook did not fire")
        self.assertEqual(res.status, "rejected")
        self.assertEqual(res.reason, "report_artifact_symlink")
        self.assertFalse((h.state_dir / "reports" / "rev-sec-f" / "attempt-1.json").exists())

    def test_t1_bound_writer_tip_from_ledger_rejects_non_40_hex_commit(self) -> None:
        """T1 (exec_local.py:2572): _bound_writer_tip_from_ledger accepts only canonical 40-hex commit SHA on the writer receipt."""
        base_events: List[Dict[str, Any]] = [
            {"type": "graph_accepted", "node": "rev-t1", "writer_node_id": "impl-t1", "graph": "task-t1"},
            {
                "type": "submit", "node": "impl-t1", "graph": "task-t1", "node_type": "implement",
                "placement": LANE_IMPLEMENT, "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                "sha": "a" * 40, "sample_ref": "ctx_t1_w", "status": "submitted", "state": "submitted",
            },
        ]
        # Control: valid 40-hex uppercase commit resolves to lowercase 40-hex.
        good_rec = {
            "type": "receipt", "node": "impl-t1", "graph": "task-t1", "feature": "task-t1",
            "node_type": "implement", "placement": LANE_IMPLEMENT, "attempt": 1, "fence": 1,
            "repo": "owner/demo-repo", "sha": "a" * 40, "sample_ref": "ctx_t1_w",
            "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1",
            "family": "openai", "timestamp": 1700000105.0,
            "status": "completed", "state": "completed", "exit_code": 0, "commit": "B" * 40,
        }
        self.assertEqual(
            exec_local._bound_writer_tip_from_ledger(base_events + [good_rec], "/tmp", "rev-t1"),
            "b" * 40,
        )
        # Non-40-hex / leading '-' / short hex / non-string commits must yield None.
        for bad_commit in ("not-a-hex-sha", "-flag", "b" * 7, "b" * 39, "g" * 40, "", None, 12345):
            with self.subTest(bad_commit=bad_commit):
                bad_rec = dict(good_rec, commit=bad_commit)
                self.assertIsNone(
                    exec_local._bound_writer_tip_from_ledger(base_events + [bad_rec], "/tmp", "rev-t1")
                )

    def test_receipt_usage_present_and_unavailable_and_review_drops_worktree_path(self) -> None:
        # 1. Local Orca worker: usage unavailable (real worker_done shape) vs usage present + malformed fallback.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            sub1 = execute_local(_make_valid_dispatch(LANE_IMPLEMENT, task_id="task-u1", node_id="n-u1"),
                                 ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000000.0)
            rep1 = record_worker_report(sub1, {"dispatch_id": sub1.dispatch_id, "exit_code": 0},
                                        ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000042.5)
            self.assertEqual(rep1.status, "completed")
            rec1 = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-u1")
            self.assertEqual(rec1["usage"], {"duration_s": 42.5, "source": "unavailable"})

            sub2 = execute_local(_make_valid_dispatch(LANE_IMPLEMENT, task_id="task-u2", node_id="n-u2"),
                                 ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000100.0)
            rep2 = record_worker_report(
                sub2,
                {"dispatch_id": sub2.dispatch_id, "exit_code": 0,
                 "usage": {"input_tokens": 1500, "output_tokens": 400, "cost_usd": 0.025}},
                ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000112.0,
            )
            self.assertEqual(rep2.status, "completed")
            rec2 = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-u2")
            self.assertEqual(rec2["usage"], {"input_tokens": 1500, "output_tokens": 400, "cost_usd": 0.025, "duration_s": 12.0, "source": "worker_report"})

            sub3 = execute_local(_make_valid_dispatch(LANE_IMPLEMENT, task_id="task-u3", node_id="n-u3"),
                                 ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000200.0)
            bad_src = "/" + "Us" + "ers/synth-op/bad"
            rep3 = record_worker_report(
                sub3,
                {"dispatch_id": sub3.dispatch_id, "exit_code": 0, "usage": {"input_tokens": -5, "source": bad_src}},
                ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000205.0,
            )
            self.assertEqual(rep3.status, "completed")
            rec3 = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-u3")
            self.assertEqual(rec3["usage"], {"duration_s": 5.0, "source": "unavailable"})

        # 2. Orca review submit drops worktree_path from ledger (keeps non-path worktree_handle) and still resolves verdict artifact.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            rev_sub = execute_local(_make_valid_dispatch(LANE_AUDIT, task_id="task-rev-h", node_id="n-rev-h", fence=2),
                                    ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000300.0)
            assert rev_sub.worktree_path is not None
            rev_sub_ev = next(e for e in h.ledger.read_events() if e["type"] == "submit" and e["node"] == "n-rev-h")
            self.assertNotIn("worktree_path", rev_sub_ev)
            self.assertRegex(rev_sub_ev["worktree_handle"], r"^wt_[0-9a-f]{16}$")
            self.assertNotIn(rev_sub.worktree_path, (h.state_dir / "ledger.jsonl").read_text(encoding="utf-8"))

            verdict_in_wt = Path(rev_sub.worktree_path) / "verdict.json"
            verdict_in_wt.write_text('{"verdict":"approve"}', encoding="utf-8")
            # Simulate dispatch.report_node (which passes worktree_path=None since review submit omits worktree_path).
            from dataclasses import replace as _dc_replace
            rev_done = record_worker_report(
                _dc_replace(rev_sub, worktree_path=None),
                {"dispatch_id": rev_sub.dispatch_id, "exit_code": 0},
                ledger=h.ledger, report_path=str(verdict_in_wt), runner=runner, config_dir=h.config_dir, now=1700000330.0,
            )
            self.assertEqual(rev_done.status, "completed")
            self.assertEqual(rev_done.worktree_path, rev_sub.worktree_path)
            self.assertEqual(rev_done.report_path, "reports/n-rev-h/attempt-1.json")
            rev_rec = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-rev-h")
            self.assertEqual(rev_rec["usage"], {"duration_s": 30.0, "source": "unavailable"})

            # Negative: tampered handle mapping fails SHA-256 verification.
            other_dir = h.root / "tampered-wt"
            other_dir.mkdir()
            handle_file = h.state_dir / "worktree-handles" / f"{rev_sub_ev['worktree_handle']}.json"
            handle_file.write_text(json.dumps({"worktree_path": str(other_dir)}) + "\n", encoding="utf-8")
            self.assertIsNone(exec_local._resolve_worktree_handle(str(h.state_dir), rev_sub_ev["worktree_handle"]))

        # 3. Non-repo executor records usage present and unavailable.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            r_unavail = _make_fake_runner(h)
            res_u = execute_local(_make_valid_dispatch(LANE_NON_REPO, task_id="task-nr-u", node_id="n-nr-u"),
                                  ledger=h.ledger, runner=r_unavail, config_dir=h.config_dir, now=1700000400.0)
            self.assertEqual(res_u.status, "completed")
            rec_u = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-nr-u")
            self.assertEqual(rec_u["usage"], {"duration_s": 0.0, "source": "unavailable"})

            nr_out = json.dumps({"ok": True, "dispatchId": "ctx_nr_usage_1", "usage": {"input_tokens": 300, "output_tokens": 80, "cost_usd": 0.002}})
            r_pres = _make_fake_runner(h, non_repo_result=CommandResult(returncode=0, stdout=nr_out))
            res_p = execute_local(_make_valid_dispatch(LANE_NON_REPO, task_id="task-nr-p", node_id="n-nr-p"),
                                  ledger=h.ledger, runner=r_pres, config_dir=h.config_dir, now=1700000410.0)
            self.assertEqual(res_p.status, "completed")
            rec_p = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-nr-p")
            self.assertEqual(rec_p["usage"], {"input_tokens": 300, "output_tokens": 80, "cost_usd": 0.002, "duration_s": 0.0, "source": "non_repo"})

        # 4. Script review drops worktree_path from ledger submit and records usage (present from findings or unavailable).
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            script = h.root / "fake_audit.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(script, 0o755)
            lanes = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
            for lane in lanes["lanes"]:
                if lane["id"] == LANE_AUDIT:
                    lane["entry"] = f"{script} review"
                    lane["submit_point"] = "audit_entry_invoked"
            (h.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
            h.write_exec_config(entries={"review_script": str(script), "review_reviewer": "rev-bot", "orca_cmd": "orca", "git_cmd": "git"})
            writer_wt = h.root / "writer-wt"
            writer_wt.mkdir()
            git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t.invalid")
            subprocess.run(["git", "init", "-q", str(writer_wt)], check=True)
            (writer_wt / "f.txt").write_text("a\n", encoding="utf-8")
            (writer_wt / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(writer_wt), "add", "f.txt", "AGENTS.md"], check=True)
            subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "base"], check=True, env=git_env)
            base_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
            (writer_wt / "f.txt").write_text("b\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(writer_wt), "add", "f.txt"], check=True)
            subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "tip"], check=True, env=git_env)
            tip_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
            h.ledger.append({"type": "graph_accepted", "node": "n-srev-1", "writer_node_id": "n-w-1", "graph": "t-srev-1"})
            h.ledger.append({"type": "submit", "node": "n-w-1", "node_type": "implement", "graph": "t-w-1", "feature": "t-w-1",
                             "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                             "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                             "sha": base_s, "sample_ref": "ctx_w_1", "state": "submitted", "status": "submitted", "worktree_path": str(writer_wt)})
            h.ledger.append({"type": "receipt", "node": "n-w-1", "node_type": "implement", "graph": "t-w-1", "feature": "t-w-1",
                             "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                             "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                             "sha": base_s, "commit": tip_s, "sample_ref": "ctx_w_1", "state": "completed", "status": "completed",
                             "exit_code": 0, "timestamp": 1700000500.0})
            infra = _make_fake_runner(h)
            def sr_runner(argv, *, cwd=None, env=None, timeout=None):
                if argv[0] == str(script):
                    ff = argv[argv.index("--findings-file") + 1]
                    Path(ff).write_text(json.dumps({"verdict": "approve", "usage": {"input_tokens": 900, "output_tokens": 150, "cost_usd": 0.008}}), encoding="utf-8")
                    return CommandResult(0, "", "")
                if argv[0] == "git":
                    return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
                return infra(argv, cwd=cwd, env=env, timeout=timeout)
            sr_res = execute_local(_make_valid_dispatch(LANE_AUDIT, node_id="n-srev-1", task_id="t-srev-1", base_sha=base_s),
                                   ledger=h.ledger, runner=sr_runner, config_dir=h.config_dir, now=1700000510.0)
            self.assertEqual(sr_res.status, "completed")
            sr_sub = next(e for e in h.ledger.read_events() if e["type"] == "submit" and e["node"] == "n-srev-1")
            self.assertNotIn("worktree_path", sr_sub)
            self.assertRegex(sr_sub["worktree_handle"], r"^wt_[0-9a-f]{16}$")
            sr_rec = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-srev-1")
            self.assertEqual(sr_rec["usage"], {"input_tokens": 900, "output_tokens": 150, "cost_usd": 0.008, "duration_s": 0.0, "source": "review_script"})

    def test_rules_binding_refuses_missing_agents_md_and_digest_mismatch_zero_launches(self) -> None:
        from workro import rule_bundle

        # 1. Uncommitted AGENTS.md on disk while base_sha lacks committed AGENTS.md refuses with zero worker launches.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.committed_agents_md = False  # type: ignore[attr-defined]
            self.assertTrue((h.repo_dir / "AGENTS.md").is_file())
            runner = _make_fake_runner(h)
            res = execute_local(_make_valid_dispatch(LANE_IMPLEMENT), ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000600.0)
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, rule_bundle.RULES_UNREADABLE_REASON))
            ws_calls = [c for c in runner.calls if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]]  # type: ignore[attr-defined]
            self.assertEqual(ws_calls, [])
            self.assertFalse((h.state_dir / "specs").exists())
            self.assertEqual(h.ledger.read_events(), [])

        # 2. Divergent uncommitted working-tree AGENTS.md vs committed base_sha refuses with zero launches.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.committed_agents_md = b"# Committed rules\n"  # type: ignore[attr-defined]
            (h.repo_dir / "AGENTS.md").write_text("# Uncommitted divergent rules\n", encoding="utf-8")
            uncommitted_digest = rule_bundle.rules_digest(h.repo_dir)
            runner = _make_fake_runner(h)
            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, rules_digest=uncommitted_digest),
                ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000600.0,
            )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
            ws_calls = [c for c in runner.calls if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]]  # type: ignore[attr-defined]
            self.assertEqual(ws_calls, [])
            self.assertFalse((h.state_dir / "specs").exists())
            self.assertEqual(h.ledger.read_events(), [])

        # 3. TOCTOU change between initial base verify and worker-start launch refuses before worker-start launches.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            expected_digest = rule_bundle.rules_digest(h.repo_dir)
            base_runner = _make_fake_runner(h)
            worker_start_calls: List[List[str]] = []
            show_count = 0

            def mutating_runner(argv, *, cwd=None, env=None, timeout=None):
                nonlocal show_count
                if len(argv) >= 3 and argv[2] == "worker-start" and "--help" not in argv:
                    worker_start_calls.append(list(argv))
                if argv and argv[0] == "git" and "show" in argv and argv[-1].endswith(":AGENTS.md"):
                    show_count += 1
                    if show_count == 2:
                        return CommandResult(0, "# Changed right before launch\n", "")
                return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

            res = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, rules_digest=expected_digest),
                ledger=h.ledger, runner=mutating_runner, config_dir=h.config_dir, now=1700000600.0,
            )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
            self.assertEqual(worker_start_calls, [])
            self.assertEqual(h.ledger.read_events(), [])

        # 4. Script audit path verifies the launched cwd checkout (not target_repo_path) right before launch.
        for case, expected_reason in (
            ("audit_cwd_missing_agents", rule_bundle.RULES_UNREADABLE_REASON),
            ("audit_cwd_divergent_agents", rule_bundle.RULES_MISMATCH_REASON),
            ("audit_cwd_mutated_before_launch", rule_bundle.RULES_MISMATCH_REASON),
        ):
            with self.subTest(case=case), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                target_digest = rule_bundle.rules_digest(h.repo_dir)
                script = h.root / "fake_audit.sh"
                script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(script, 0o755)
                lanes = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
                for lane in lanes["lanes"]:
                    if lane["id"] == LANE_AUDIT:
                        lane["entry"] = f"{script} review"
                        lane["submit_point"] = "audit_entry_invoked"
                (h.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
                h.write_exec_config(entries={"review_script": str(script), "review_reviewer": "rev-bot", "orca_cmd": "orca", "git_cmd": "git"})
                writer_wt = h.root / "writer-wt"
                writer_wt.mkdir()
                git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t.invalid")
                subprocess.run(["git", "init", "-q", str(writer_wt)], check=True)
                (writer_wt / "f.txt").write_text("a\n", encoding="utf-8")
                if case == "audit_cwd_divergent_agents":
                    (writer_wt / "AGENTS.md").write_text("# Divergent writer checkout rules\n", encoding="utf-8")
                elif case == "audit_cwd_mutated_before_launch":
                    (writer_wt / "AGENTS.md").write_bytes((h.repo_dir / "AGENTS.md").read_bytes())
                subprocess.run(["git", "-C", str(writer_wt), "add", "."], check=True)
                subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "base"], check=True, env=git_env)
                base_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
                (writer_wt / "f.txt").write_text("b\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(writer_wt), "add", "f.txt"], check=True)
                subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "tip"], check=True, env=git_env)
                tip_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
                h.ledger.append({"type": "graph_accepted", "node": "n-srev-neg", "writer_node_id": "n-w-neg", "graph": "t-srev-neg"})
                h.ledger.append({"type": "submit", "node": "n-w-neg", "node_type": "implement", "graph": "t-w-neg", "feature": "t-w-neg",
                                 "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                                 "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                                 "sha": base_s, "sample_ref": "ctx_w_neg", "state": "submitted", "status": "submitted", "worktree_path": str(writer_wt)})
                h.ledger.append({"type": "receipt", "node": "n-w-neg", "node_type": "implement", "graph": "t-w-neg", "feature": "t-w-neg",
                                 "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                                 "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                                 "sha": base_s, "commit": tip_s, "sample_ref": "ctx_w_neg", "state": "completed", "status": "completed",
                                 "exit_code": 0, "timestamp": 1700000500.0})
                before_events = h.ledger.read_events()
                infra = _make_fake_runner(h)
                audit_launches: List[List[str]] = []

                def sr_runner(argv, *, cwd=None, env=None, timeout=None):
                    if argv[0] == str(script):
                        audit_launches.append(list(argv))
                        return CommandResult(0, "", "")
                    if argv[0] == "git":
                        res_g = exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
                        if case == "audit_cwd_mutated_before_launch" and "diff" in argv:
                            (writer_wt / "AGENTS.md").write_text("# Mutated in cwd before review launch\n", encoding="utf-8")
                        return res_g
                    return infra(argv, cwd=cwd, env=env, timeout=timeout)

                sr_res = execute_local(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-srev-neg", task_id="t-srev-neg", base_sha=base_s, rules_digest=target_digest),
                    ledger=h.ledger, runner=sr_runner, config_dir=h.config_dir, now=1700000510.0,
                )
                self.assertEqual((sr_res.status, sr_res.submitted, sr_res.reason), ("rejected", False, expected_reason))
                self.assertEqual(audit_launches, [])
                self.assertEqual(h.ledger.read_events(), before_events)

    def test_local_load_delta_and_rules_digest_recorded_and_old_ledger_supported(self) -> None:
        from workro import load_telemetry, rule_bundle

        before_sample = {"loadavg": [0.5, 1.0, 1.5], "writer_processes": 1}
        after_sample = {"loadavg": [1.5, 0.5, 1.5], "writer_processes": 0}
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            expected_digest = rule_bundle.rules_digest(h.repo_dir)
            runner = _make_fake_runner(h)
            with patch.object(load_telemetry, "sample_local_load", return_value=before_sample):
                sub = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, rules_digest=expected_digest),
                    ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000700.0,
                )
            self.assertEqual((sub.status, sub.rules_digest), ("submitted", expected_digest))
            with patch.object(load_telemetry, "sample_local_load", return_value=after_sample):
                rep = record_worker_report(
                    sub, {"dispatch_id": sub.dispatch_id, "exit_code": 0},
                    ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000720.0,
                )
            self.assertEqual((rep.status, rep.rules_digest), ("completed", expected_digest))
            evs = h.ledger.read_events()
            sub_ev = next(e for e in evs if e["type"] == "submit")
            rec_ev = next(e for e in evs if e["type"] == "receipt")
            self.assertEqual(sub_ev["rules_digest"], expected_digest)
            self.assertEqual(sub_ev["local_load_before"], before_sample)
            self.assertEqual(rec_ev["rules_digest"], expected_digest)
            self.assertEqual(rec_ev["local_load_delta"], {"loadavg": [1.0, -0.5, 0.0], "writer_processes": -1})

        # Old ledger without rules_digest / local_load_before on submit still reports cleanly.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            runner = _make_fake_runner(h)
            legacy_sub = {
                "type": "submit", "node": "n-legacy", "graph": "t-legacy", "feature": "t-legacy",
                "node_type": "implement", "placement": LANE_IMPLEMENT, "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": 1, "fence": 1, "repo": "owner/demo-repo", "sha": BASE_SHA,
                "sample_ref": "ctx_legacy_001", "state": "submitted", "status": "submitted",
                "timestamp": 1700000800.0,
            }
            h.ledger.append(legacy_sub)
            legacy_ex = exec_local.ExecutionResult(
                status="submitted", submitted=True, retryable=False, slot_kept=True,
                lane=LANE_IMPLEMENT, node_id="n-legacy", task_id="t-legacy", attempt_id=1,
                dispatch_id="ctx_legacy_001", base_sha=BASE_SHA, target_repo_key="owner/demo-repo",
                node_type="implement", agent="codex", model="gpt-5.4", effort="high",
                account_handle="acct-a1", family="openai", fence=1,
            )
            rep_old = record_worker_report(
                legacy_ex, {"dispatch_id": "ctx_legacy_001", "exit_code": 0},
                ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000810.0,
            )
            self.assertEqual(rep_old.status, "completed")
            rec_old = next(e for e in h.ledger.read_events() if e["type"] == "receipt" and e["node"] == "n-legacy")
            self.assertNotIn("rules_digest", rec_old)
            self.assertNotIn("local_load_delta", rec_old)

    def test_write_spec_file_unique_per_lane_and_hop_and_refuses_duplicate_or_escape(self) -> None:
        def _rec(lane: str, *, task_id: str = "task-reroute", node_id: str = "impl-1", attempt_id: int = 1, spec_text: str = "spec") -> DispatchRecord:
            return DispatchRecord(
                node_id=node_id, task_id=task_id, attempt_id=attempt_id, lane=lane,
                agent="codex", model="gpt-5.4", effort="high", account_handle="acct-a1",
                target_repo_key="owner/demo-repo", base_sha=BASE_SHA,
                owned_files=("src/app.py",), spec_text=spec_text, node_type="implement", family="openai",
            )

        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            state_dir = str(h.state_dir)
            d_remote = _rec("grok-remote", spec_text="first lane spec")
            d_local = _rec("grok-local", spec_text="second lane spec")
            d_agy = _rec("agy-local", spec_text="third lane spec")

            p_remote = exec_local._write_spec_file(state_dir, d_remote)
            p_local = exec_local._write_spec_file(state_dir, d_local)
            p_agy = exec_local._write_spec_file(state_dir, d_agy)
            self.assertEqual(len({p_remote, p_local, p_agy}), 3)
            self.assertTrue(p_remote.endswith("attempt-1-grok-remote.spec.txt"))
            self.assertTrue(p_local.endswith("attempt-1-grok-local.spec.txt"))
            self.assertTrue(p_agy.endswith("attempt-1-agy-local.spec.txt"))
            self.assertEqual(os.stat(p_remote).st_mode & 0o777, 0o600)
            self.assertEqual(Path(p_remote).read_text(encoding="utf-8"), "first lane spec")
            self.assertEqual(Path(p_local).read_text(encoding="utf-8"), "second lane spec")
            self.assertEqual(Path(p_agy).read_text(encoding="utf-8"), "third lane spec")

            # Same attempt + same lane (default hop) must refuse without overwriting.
            d_local_dup = _rec("grok-local", spec_text="overwrite attempt")
            with self.assertRaises(ExecLocalError) as ctx_dup:
                exec_local._write_spec_file(state_dir, d_local_dup)
            self.assertEqual(ctx_dup.exception.code, "spec_file_already_exists")
            self.assertEqual(Path(p_local).read_text(encoding="utf-8"), "second lane spec")

            # Explicit hop: same lane+hop refuses without overwrite; next hop succeeds.
            p_hop1 = exec_local._write_spec_file(state_dir, d_local, hop=1)
            self.assertTrue(p_hop1.endswith("attempt-1-grok-local-hop-1.spec.txt"))
            with self.assertRaises(ExecLocalError) as ctx_hop_dup:
                exec_local._write_spec_file(state_dir, d_local_dup, hop=1)
            self.assertEqual(ctx_hop_dup.exception.code, "spec_file_already_exists")
            self.assertEqual(Path(p_hop1).read_text(encoding="utf-8"), "second lane spec")
            p_hop2 = exec_local._write_spec_file(state_dir, d_local_dup, hop=2)
            self.assertTrue(p_hop2.endswith("attempt-1-grok-local-hop-2.spec.txt"))

            # O_EXCL race protection: even if lexists returns False, os.open(O_EXCL) refuses without overwrite.
            with patch("workro.exec_local.os.path.lexists", return_value=False):
                with self.assertRaises(ExecLocalError) as ctx_excl:
                    exec_local._write_spec_file(state_dir, d_local_dup)
            self.assertEqual(ctx_excl.exception.code, "spec_file_already_exists")
            self.assertEqual(Path(p_local).read_text(encoding="utf-8"), "second lane spec")

            # Distinct lanes with colliding _safe_segment tokens still get distinct filenames.
            p_colon = exec_local._write_spec_file(state_dir, _rec("lane:a"))
            p_under = exec_local._write_spec_file(state_dir, _rec("lane_a"))
            self.assertNotEqual(p_colon, p_under)

            # Invalid lane / invalid hop / symlink path escape are still refused.
            for bad_lane in ("", "../escape", "/etc/passwd", "a/b", "bad..lane"):
                with self.subTest(bad_lane=bad_lane), self.assertRaises(ExecLocalError) as ctx_lane:
                    exec_local._write_spec_file(state_dir, _rec(bad_lane))
                self.assertEqual(ctx_lane.exception.code, "invalid_lane")
            for bad_hop in (0, -1, True):
                with self.subTest(bad_hop=bad_hop), self.assertRaises(ExecLocalError) as ctx_hop:
                    exec_local._write_spec_file(state_dir, d_local, hop=bad_hop)  # type: ignore[arg-type]
                self.assertEqual(ctx_hop.exception.code, "invalid_spec_hop")

            outside = h.root / "outside-specs"
            outside.mkdir()
            esc_parent = h.state_dir / "specs" / "task-escape"
            esc_parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside), str(esc_parent / "node-escape"))
            with self.assertRaises(ExecLocalError) as ctx_esc:
                exec_local._write_spec_file(state_dir, _rec("grok-local", task_id="task-escape", node_id="node-escape"))
            self.assertEqual(ctx_esc.exception.code, "path_escapes_state_dir")

    def test_local_reroute_within_same_attempt_writes_distinct_spec_and_refuses_same_lane_rewrite(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            lanes_doc = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
            lanes_doc["lanes"].extend([
                {
                    "id": "grok-local", "agent": "codex", "account_lane": "codex",
                    "placement": "local", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "test",
                },
                {
                    "id": "agy-local", "agent": "codex", "account_lane": "codex",
                    "placement": "local", "priority": 2, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "test",
                },
            ])
            (h.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

            # First lane fails before submit (preflight exit 17) after writing its spec file.
            fail_runner = _make_fake_runner(
                h, worker_start_result=CommandResult(returncode=17, stdout="", stderr="REJECTED_PREFLIGHT")
            )
            d1 = _make_valid_dispatch(
                LANE_IMPLEMENT, lane="grok-local", node_type="implement",
                task_id="task-hop", node_id="impl-hop", attempt_id=1, fence=1,
            )
            res1 = execute_local(d1, ledger=h.ledger, runner=fail_runner, config_dir=h.config_dir, now=1700000600.0)
            self.assertEqual((res1.status, res1.submitted, res1.reason), ("before_submit_point", False, "worker_start_preflight_rejected"))
            spec1 = h.state_dir / "specs" / "task-hop" / "impl-hop" / "attempt-1-grok-local.spec.txt"
            self.assertTrue(spec1.is_file())

            # Same attempt + same lane retry must still refuse with spec_file_already_exists.
            ok_runner = _make_fake_runner(h)
            res_dup = execute_local(d1, ledger=h.ledger, runner=ok_runner, config_dir=h.config_dir, now=1700000601.0)
            self.assertEqual((res_dup.status, res_dup.submitted, res_dup.reason), ("before_submit_point", False, "spec_file_already_exists"))

            # Reroute within same attempt to a different lane launches cleanly without spec collision.
            d2 = _make_valid_dispatch(
                LANE_IMPLEMENT, lane="agy-local", node_type="implement",
                task_id="task-hop", node_id="impl-hop", attempt_id=1, fence=1,
            )
            res2 = execute_local(d2, ledger=h.ledger, runner=ok_runner, config_dir=h.config_dir, now=1700000602.0)
            self.assertEqual((res2.status, res2.submitted), ("submitted", True))
            assert res2.spec_file is not None
            self.assertTrue(res2.spec_file.endswith("attempt-1-agy-local.spec.txt"))
            self.assertTrue(Path(res2.spec_file).is_file())
            self.assertNotEqual(Path(res2.spec_file), spec1)

    def test_issue40_record_worker_report_refuses_remote_executions(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            calls: List[List[str]] = []

            def forbid_runner(argv, **kwargs):
                calls.append(list(argv))
                raise AssertionError(f"record_worker_report must not invoke commands for remote execution: {argv}")

            # 1. Remote-a Orca submit with orca disabled -> remote_a_orca_unconfigured, zero writes/calls.
            h.ledger.append({
                "type": "submit", "node": "n-orca-rem", "graph": "t-rem", "feature": "t-rem",
                "node_type": "implement", "placement": "remote-a", "lane": "codex-remote",
                "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1",
                "family": "openai", "attempt": 1, "fence": 1, "sample_ref": "ctx_rem01",
                "state": "submitted", "status": "submitted", "reason": "orca_env:remote-a-env;attempt_task=0",
                "timestamp": 1700000000.0,
            })
            orca_ex = exec_local.ExecutionResult(
                status="submitted", submitted=True, retryable=False, slot_kept=True,
                lane="codex-remote", node_id="n-orca-rem", task_id="t-rem", attempt_id=1,
                dispatch_id="ctx_rem01", node_type="implement", agent="codex", model="gpt-5.4",
                effort="high", account_handle="acct-a1", family="openai", fence=1,
            )
            before_count = len(h.ledger.read_events())
            res_dis = record_worker_report(
                orca_ex, {"dispatch_id": "ctx_rem01", "exit_code": 0},
                ledger=h.ledger, config_dir=h.config_dir, runner=forbid_runner, now=1700000010.0,
            )
            self.assertEqual((res_dis.status, res_dis.reason, res_dis.slot_kept), ("rejected", "remote_a_orca_unconfigured", True))
            self.assertEqual(len(h.ledger.read_events()), before_count)
            self.assertEqual(calls, [])

            # 2. Remote Agy / VM execution -> remote_collect_required, zero writes/calls.
            h.ledger.append({
                "type": "submit", "node": "n-vm-rem", "graph": "t-rem", "feature": "t-rem",
                "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm",
                "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-a1",
                "family": "openai", "attempt": 1, "fence": 1, "sample_ref": "ctx_vm01",
                "state": "submitted", "status": "submitted", "timestamp": 1700000000.0,
            })
            vm_ex = exec_local.ExecutionResult(
                status="submitted", submitted=True, retryable=False, slot_kept=True,
                lane="codex-vm", node_id="n-vm-rem", task_id="t-rem", attempt_id=1,
                dispatch_id="ctx_vm01", node_type="implement", agent="codex", model="gpt-5.4",
                effort="high", account_handle="acct-a1", family="openai", fence=1,
            )
            before_vm = len(h.ledger.read_events())
            res_vm = record_worker_report(
                vm_ex, {"dispatch_id": "ctx_vm01", "exit_code": 0},
                ledger=h.ledger, config_dir=h.config_dir, runner=forbid_runner, now=1700000010.0,
            )
            self.assertEqual((res_vm.status, res_vm.reason, res_vm.slot_kept), ("rejected", "remote_collect_required", True))
            self.assertEqual(len(h.ledger.read_events()), before_vm)
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
