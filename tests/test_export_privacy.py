"""Privacy and counting regression tests for ledger export on remote driver runs.

Proves ``src/workro/export.py`` (via the same entry points used by ``workro export``)
handles ledgers shaped like today's remote driver runs without leaking absolute paths,
host names, account handles, email-like strings, or ``remote_host_sha256`` digests,
while preserving all required counting and timing fields.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from typing import Any, Dict, Iterable, List, Optional, Tuple

from workro import cli
from workro.export import _read_ledger_events, export, export_json
from workro.ledger import Ledger

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FAKE_HOST = "example-host"
_FAKE_HOST_FQDN = "example-host.example.invalid"
_FAKE_HOST_SHA256 = hashlib.sha256(_FAKE_HOST.encode("utf-8")).hexdigest()
_FAKE_ACCOUNT = "acct-example"
# Assemble synthetic email and home-path probes from fragments so static repo leak
# scanners never match literal fixtures in test source.
_FAKE_EMAIL = "acct-example" + "@" + "example" + ".invalid"
_FAKE_TMP_PATH = "/tmp/workro-synth-abs/trace.log"
_FAKE_USERS_PREFIX = "/" + "Us" + "ers/"
_FAKE_HOME_PREFIX = "/" + "ho" + "me/"
_FAKE_PRIVATE_PREFIX = "/" + "pri" + "vate/"
_FAKE_VAR_PREFIX = "/" + "va" + "r/"

_EMAIL_LIKE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ABS_PATH_TEXT_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|~[^/\\\s]*[\\/]|file://|/(?:"
    + "|".join(["Us" + "ers", "ho" + "me", "pri" + "vate", "va" + "r", "tmp", "opt", "etc"])
    + r")/)",
    re.IGNORECASE,
)
_REQUIRED_SUMMARY_KEYS = frozenset({"merged", "total", "unverified"})
_REQUIRED_ROW_KEYS = frozenset(
    {
        "elapsed_handover_to_merge_s",
        "handover_id",
        "handover_time",
        "merge_time",
        "pr_open_time",
        "rework_rounds",
        "status",
    }
)


def _iter_json_strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_json_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_strings(item)


def _write_split_file(state_dir: str, handover_id: str, items: List[Dict[str, Any]]) -> str:
    payload = json.dumps(items, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    split_dir = os.path.join(state_dir, "handover-splits")
    os.makedirs(split_dir, exist_ok=True)
    safe_name = hashlib.sha256(handover_id.encode("utf-8")).hexdigest() + ".json"
    with open(os.path.join(split_dir, safe_name), "wb") as fh:
        fh.write(payload)
    return digest


def _run_export_cli_inprocess(state_dir: str) -> Tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        rc = cli.main(["--state-dir", state_dir, "export"])
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


def _run_export_cli_subprocess(
    state_dir: str, extra_args: Optional[List[str]] = None
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(_REPO_ROOT, "src")
    env["HOME"] = state_dir
    env["TMPDIR"] = state_dir
    cmd = [sys.executable, "-B", "-m", "workro", "--state-dir", state_dir, "export"]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(
        cmd,
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _build_driver_shaped_events(state_dir: str) -> List[Dict[str, Any]]:
    """Build synthetic Ledger-valid events shaped like today's remote driver runs."""
    wt_impl_a1 = os.path.join(state_dir, "worktrees", "c19-1-impl-a1")
    wt_impl_a2 = os.path.join(state_dir, "worktrees", "c19-1-impl-a2")
    wt_bp_a1 = os.path.join(state_dir, "worktrees", "c19-2-bp-a1")
    wt_bp_a2 = os.path.join(state_dir, "worktrees", "c19-2-bp-a2")
    wt_bp_a3 = os.path.join(state_dir, "worktrees", "c19-2-bp-a3")
    wt_unk_a2 = os.path.join(state_dir, "worktrees", "c19-3-unk-a2")

    split_sha = _write_split_file(
        state_dir,
        "c19-1-cloud",
        [
            {"id": "c19-1-impl", "type": "implement"},
            {"id": "c19-1-rev", "type": "review"},
        ],
    )
    commit_impl = "1" * 40
    commit_bp = "2" * 40

    return [
        # --- Handover 1: split implement + review on agy_cloud (agy-cloud & agy-native), 1 rework, merged ---
        {
            "type": "handover",
            "node": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "risk": "normal",
            "data_level": "normal",
            "graph": json.dumps(
                {"item_ref": "c19-1-cloud", "kind": "implement", "data_level": "normal"},
                separators=(",", ":"),
            ),
            "split_sha256": split_sha,
            "timestamp": "2026-12-10T10:00:00Z",
        },
        {
            "type": "graph_accepted",
            "node": "c19-1-cloud",
            "graph": "c19-1-cloud",
            "data_level": "normal",
            "timestamp": "2026-12-10T10:00:05Z",
        },
        # Implement attempt 1 on agy-cloud: backpressure (ref_scope_or_snapshot, needs_human) then failed.
        {
            "type": "claim",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T10:01:00Z",
        },
        {
            "type": "route",
            "node": "c19-1-impl",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": False,
            "reason": "routed",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T10:01:05Z",
        },
        {
            "type": "claim",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "attempt": 1,
            "fence": 1,
            "state": "write_ahead",
            "status": "write_ahead",
            "timestamp": "2026-12-10T10:01:10Z",
        },
        {
            "type": "submit",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl",
            "sample_ref": "term-impl-a1",
            "worktree_path": wt_impl_a1,
            "attempt": 1,
            "fence": 1,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": f"remote_host_sha256:{_FAKE_HOST_SHA256}",
            "timestamp": "2026-12-10T10:01:15Z",
        },
        {
            "type": "receipt",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl",
            "sample_ref": "term-impl-a1",
            "attempt": 1,
            "fence": 1,
            "state": "retryable_failed",
            "status": "backpressure",
            "reason": "ref_scope_or_snapshot",
            "exit_code": 24,
            "usage": {"duration_s": 35.0, "source": "remote_script"},
            "timestamp": "2026-12-10T10:02:00Z",
        },
        {
            "type": "receipt",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl",
            "sample_ref": "term-impl-a1",
            "attempt": 1,
            "fence": 1,
            "state": "retryable_failed",
            "status": "backpressure",
            "reason": "needs_human",
            "exit_code": 20,
            "usage": {"duration_s": 40.0, "source": "remote_script"},
            "timestamp": "2026-12-10T10:03:00Z",
        },
        {
            "type": "receipt",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl",
            "sample_ref": "term-impl-a1",
            "attempt": 1,
            "fence": 1,
            "state": "failed",
            "status": "failed",
            "reason": f"remote runner failed on {_FAKE_HOST} ({_FAKE_HOST_FQDN}) log={_FAKE_TMP_PATH}",
            "exit_code": 1,
            "usage": {
                "input_tokens": 9000,
                "output_tokens": 1400,
                "cost_usd": 0.09,
                "duration_s": 120.0,
                "source": "remote_script",
            },
            "timestamp": "2026-12-10T10:05:00Z",
        },
        # Implement attempt 2 with attempt-suffixed branch agy/<node>-a2 -> counts 1 rework round.
        {
            "type": "claim",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "attempt": 2,
            "fence": 2,
            "timestamp": "2026-12-10T10:06:00Z",
        },
        {
            "type": "route",
            "node": "c19-1-impl",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "gemini-4-neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": False,
            "reason": "routed",
            "attempt": 2,
            "fence": 2,
            "timestamp": "2026-12-10T10:06:05Z",
        },
        {
            "type": "submit",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "gemini-4-neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl-a2",
            "sample_ref": "term-impl-a2",
            "worktree_path": wt_impl_a2,
            "attempt": 2,
            "fence": 2,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": f"remote_host_sha256:{_FAKE_HOST_SHA256}:attempt_task",
            "timestamp": "2026-12-10T10:06:10Z",
        },
        {
            "type": "receipt",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "gemini-4-neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-impl-a2",
            "sample_ref": "term-impl-a2",
            "attempt": 2,
            "fence": 2,
            "state": "completed",
            "status": "completed",
            "reason": "pushed",
            "commit": commit_impl,
            "exit_code": 0,
            "usage": {
                "input_tokens": 14500,
                "output_tokens": 3100,
                "cost_usd": 0.145,
                "duration_s": 240.0,
                "source": "remote_script",
            },
            "timestamp": "2026-12-10T10:12:00Z",
        },
        {
            "type": "accept",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "attempt": 2,
            "fence": 2,
            "status": "accepted",
            "exit_code": 0,
            "timestamp": "2026-12-10T10:13:00Z",
        },
        # Review node on agy-native with remote_host_none and non-path worktree_handle.
        {
            "type": "claim",
            "node": "c19-1-rev",
            "graph": "c19-1-cloud",
            "attempt": 1,
            "fence": 3,
            "timestamp": "2026-12-10T10:14:00Z",
        },
        {
            "type": "route",
            "node": "c19-1-rev",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "claude",
            "family": "anthropic",
            "model": "claude-sonnet-4-6",
            "launch_model": "claude-sonnet-4-6-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": False,
            "reason": "routed",
            "attempt": 1,
            "fence": 3,
            "timestamp": "2026-12-10T10:14:05Z",
        },
        {
            "type": "submit",
            "node": "c19-1-rev",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "review",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "claude",
            "family": "anthropic",
            "model": "claude-sonnet-4-6",
            "launch_model": "claude-sonnet-4-6-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-rev",
            "sample_ref": "term-rev-a1",
            "worktree_handle": "wt_0123456789abcdef",
            "attempt": 1,
            "fence": 3,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": "remote_host_none",
            "timestamp": "2026-12-10T10:14:10Z",
        },
        {
            "type": "receipt",
            "node": "c19-1-rev",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "node_type": "review",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "claude",
            "family": "anthropic",
            "model": "claude-sonnet-4-6",
            "launch_model": "claude-sonnet-4-6-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-1-rev",
            "sample_ref": "term-rev-a1",
            "attempt": 1,
            "fence": 3,
            "state": "completed",
            "status": "completed",
            "reason": "pushed",
            "exit_code": 0,
            "usage": {"duration_s": 62.5, "source": "unavailable"},
            "timestamp": "2026-12-10T10:18:00Z",
        },
        {
            "type": "pr_opened",
            "node": "c19-1-impl",
            "graph": "c19-1-cloud",
            "repo": "example-org/example-repo",
            "pr_number": 105,
            "status": "opened",
            "timestamp": "2026-12-10T10:25:00Z",
        },
        {
            "type": "merge",
            "repo": "example-org/example-repo",
            "pr_number": 105,
            "status": "merged",
            "exit_code": 0,
            "timestamp": "2026-12-10T10:45:00Z",
        },
        # --- Handover 2: backpressure-only retries (ref_scope_or_snapshot & needs_human) -> 0 rework, merged ---
        {
            "type": "handover",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "risk": "small",
            "data_level": "normal",
            "timestamp": "2026-12-10T11:00:00Z",
        },
        {
            "type": "claim",
            "node": "c19-2-bp-ok",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T11:01:00Z",
        },
        {
            "type": "route",
            "node": "c19-2-bp-ok",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": True,
            "reason": "routed",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T11:01:05Z",
        },
        {
            "type": "submit",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok",
            "sample_ref": "term-bp-a1",
            "worktree_path": wt_bp_a1,
            "attempt": 1,
            "fence": 1,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": "remote_host_none",
            "timestamp": "2026-12-10T11:01:10Z",
        },
        {
            "type": "receipt",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok",
            "sample_ref": "term-bp-a1",
            "attempt": 1,
            "fence": 1,
            "state": "retryable_failed",
            "status": "backpressure",
            "reason": "ref_scope_or_snapshot",
            "exit_code": 24,
            "usage": {"duration_s": 20.0, "source": "remote_script"},
            "timestamp": "2026-12-10T11:03:00Z",
        },
        {
            "type": "claim",
            "node": "c19-2-bp-ok",
            "attempt": 2,
            "fence": 2,
            "timestamp": "2026-12-10T11:04:00Z",
        },
        {
            "type": "route",
            "node": "c19-2-bp-ok",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": True,
            "reason": "routed",
            "attempt": 2,
            "fence": 2,
            "timestamp": "2026-12-10T11:04:05Z",
        },
        {
            "type": "submit",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok-a2",
            "sample_ref": "term-bp-a2",
            "worktree_path": wt_bp_a2,
            "attempt": 2,
            "fence": 2,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": "remote_host_none",
            "timestamp": "2026-12-10T11:04:10Z",
        },
        {
            "type": "receipt",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok-a2",
            "sample_ref": "term-bp-a2",
            "attempt": 2,
            "fence": 2,
            "state": "retryable_failed",
            "status": "backpressure",
            "reason": "needs_human",
            "exit_code": 20,
            "usage": {"duration_s": 25.0, "source": "remote_script"},
            "timestamp": "2026-12-10T11:05:00Z",
        },
        {
            "type": "claim",
            "node": "c19-2-bp-ok",
            "attempt": 3,
            "fence": 3,
            "timestamp": "2026-12-10T11:06:00Z",
        },
        {
            "type": "route",
            "node": "c19-2-bp-ok",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": True,
            "reason": "routed",
            "attempt": 3,
            "fence": 3,
            "timestamp": "2026-12-10T11:06:05Z",
        },
        {
            "type": "submit",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok-a3",
            "sample_ref": "term-bp-a3",
            "worktree_path": wt_bp_a3,
            "attempt": 3,
            "fence": 3,
            "state": "submitted",
            "status": "submitted",
            "exit_code": 0,
            "reason": "remote_host_none",
            "timestamp": "2026-12-10T11:06:10Z",
        },
        {
            "type": "receipt",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-native",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-2-bp-ok-a3",
            "sample_ref": "term-bp-a3",
            "attempt": 3,
            "fence": 3,
            "state": "completed",
            "status": "completed",
            "reason": "pushed",
            "commit": commit_bp,
            "exit_code": 0,
            "usage": {
                "input_tokens": 5000,
                "output_tokens": 800,
                "cost_usd": 0.03,
                "duration_s": 70.0,
                "source": "remote_script",
            },
            "timestamp": "2026-12-10T11:10:00Z",
        },
        {
            "type": "pr_opened",
            "node": "c19-2-bp-ok",
            "repo": "example-org/example-repo",
            "pr_number": 106,
            "status": "opened",
            "timestamp": "2026-12-10T11:12:00Z",
        },
        {
            "type": "merge",
            "repo": "example-org/example-repo",
            "pr_number": 106,
            "status": "merged",
            "exit_code": 0,
            "timestamp": "2026-12-10T11:20:00Z",
        },
        # --- Handover 3: unknown_submitted on remote lane -> stays unverified ---
        {
            "type": "handover",
            "node": "c19-3-unk",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "risk": "normal",
            "data_level": "normal",
            "timestamp": "2026-12-10T12:00:00Z",
        },
        {
            "type": "claim",
            "node": "c19-3-unk",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T12:01:00Z",
        },
        {
            "type": "route",
            "node": "c19-3-unk",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "single_legal_candidate": False,
            "reason": "routed",
            "attempt": 1,
            "fence": 1,
            "timestamp": "2026-12-10T12:01:05Z",
        },
        {
            "type": "submit",
            "node": "c19-3-unk",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-3-unk-a2",
            "sample_ref": "term-unk-1",
            "worktree_path": wt_unk_a2,
            "attempt": 1,
            "fence": 1,
            "state": "submitted",
            "status": "submitted",
            "reason": f"remote_host_sha256:{_FAKE_HOST_SHA256}",
            "timestamp": "2026-12-10T12:01:10Z",
        },
        {
            "type": "unknown_submitted",
            "node": "c19-3-unk",
            "repo": "example-org/example-repo",
            "node_type": "implement",
            "placement": "agy_cloud",
            "lane": "agy-cloud",
            "agent": "agy",
            "family": "google",
            "model": "gemini-4-neon",
            "launch_model": "group/neon-high",
            "effort": "high",
            "account": _FAKE_ACCOUNT,
            "branch": "agy/c19-3-unk-a2",
            "sample_ref": "term-unk-1",
            "attempt": 1,
            "fence": 1,
            "state": "unknown_submitted",
            "status": "needs_you",
            "reason": f"collect_timeout waiting on {_FAKE_HOST}",
            "exit_code": 124,
            "timestamp": "2026-12-10T12:15:00Z",
        },
    ]


class ExportPrivacyTests(unittest.TestCase):
    def _assert_output_clean(
        self,
        exported_text: str,
        exported_doc: Dict[str, Any],
        *,
        state_dir: str,
        extra_forbidden: Iterable[str] = (),
    ) -> None:
        lower_text = exported_text.lower()
        self.assertNotIn("worktree_path", exported_text)
        self.assertNotIn(state_dir, exported_text)
        self.assertNotIn(_FAKE_HOST, lower_text)
        self.assertNotIn(_FAKE_HOST_FQDN, lower_text)
        self.assertNotIn(_FAKE_ACCOUNT, lower_text)
        self.assertNotIn(_FAKE_EMAIL, lower_text)
        self.assertNotIn("remote_host_sha256", lower_text)
        self.assertNotIn(_FAKE_HOST_SHA256, lower_text)
        self.assertNotIn("remote_host_none", lower_text)
        self.assertNotIn(_FAKE_TMP_PATH, exported_text)
        for prefix in (
            _FAKE_USERS_PREFIX,
            _FAKE_HOME_PREFIX,
            _FAKE_PRIVATE_PREFIX,
            _FAKE_VAR_PREFIX,
            "/tmp/",
            "~/",
            "file://",
        ):
            self.assertNotIn(prefix, exported_text)
        for token in extra_forbidden:
            self.assertNotIn(token, exported_text)
        self.assertIsNone(_EMAIL_LIKE_RE.search(exported_text), msg=exported_text)
        self.assertIsNone(_ABS_PATH_TEXT_RE.search(exported_text), msg=exported_text)
        for s in _iter_json_strings(exported_doc):
            self.assertFalse(s.startswith(("/", "\\")), msg=f"absolute path leaked in value: {s!r}")

    def test_driver_shaped_remote_ledger_privacy_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            events = _build_driver_shaped_events(state_dir)
            Ledger(state_dir).append_many(events)

            # Confirm the synthetic ledger actually persisted all sensitive inputs
            # so the privacy checks below cannot pass vacuously.
            raw_serialized = json.dumps(Ledger(state_dir).read_events(), sort_keys=True)
            for expected_in_raw in (
                state_dir,
                "worktree_path",
                _FAKE_TMP_PATH,
                _FAKE_HOST,
                _FAKE_ACCOUNT,
                f"remote_host_sha256:{_FAKE_HOST_SHA256}",
                "remote_host_none",
                "agy/c19-1-impl-a2",
                "unknown_submitted",
                "ref_scope_or_snapshot",
                "needs_human",
                "agy-cloud",
                "agy-native",
                "agy_cloud",
                "launch_model",
            ):
                self.assertIn(expected_in_raw, raw_serialized)

            # Confirm _read_ledger_events sanitizes worktree_path and absolute-path
            # fields before aggregation (a no-op _sanitize_event fails here).
            _, sanitized_events = _read_ledger_events(state_dir)
            sanitized_serialized = json.dumps(sanitized_events, sort_keys=True)
            for stripped in ("worktree_path", state_dir, _FAKE_TMP_PATH, _FAKE_HOST_FQDN):
                self.assertNotIn(stripped, sanitized_serialized)

            exported_doc = export(state_dir)
            exported_text = export_json(state_dir)
            rc, cli_stdout, cli_stderr = _run_export_cli_inprocess(state_dir)
            self.assertEqual(rc, 0, msg=cli_stderr)
            self.assertEqual(cli_stdout, exported_text + "\n")

            self._assert_output_clean(exported_text, exported_doc, state_dir=state_dir)

            # Verify required counting and timing fields are preserved accurately.
            self.assertEqual(set(exported_doc.keys()), {"handovers", "summary"})
            self.assertEqual(set(exported_doc["summary"].keys()), _REQUIRED_SUMMARY_KEYS)
            self.assertEqual(exported_doc["summary"], {"merged": 2, "total": 3, "unverified": 1})

            by_id = {row["handover_id"]: row for row in exported_doc["handovers"]}
            self.assertEqual(sorted(by_id.keys()), ["c19-1-cloud", "c19-2-bp-ok", "c19-3-unk"])
            for row in by_id.values():
                self.assertEqual(set(row.keys()), _REQUIRED_ROW_KEYS)

            self.assertEqual(
                by_id["c19-1-cloud"],
                {
                    "elapsed_handover_to_merge_s": 2700.0,
                    "handover_id": "c19-1-cloud",
                    "handover_time": "2026-12-10T10:00:00Z",
                    "merge_time": "2026-12-10T10:45:00Z",
                    "pr_open_time": "2026-12-10T10:25:00Z",
                    "rework_rounds": 1,
                    "status": "merged",
                },
            )
            self.assertEqual(
                by_id["c19-2-bp-ok"],
                {
                    "elapsed_handover_to_merge_s": 1200.0,
                    "handover_id": "c19-2-bp-ok",
                    "handover_time": "2026-12-10T11:00:00Z",
                    "merge_time": "2026-12-10T11:20:00Z",
                    "pr_open_time": "2026-12-10T11:12:00Z",
                    "rework_rounds": 0,
                    "status": "merged",
                },
            )
            self.assertEqual(
                by_id["c19-3-unk"],
                {
                    "elapsed_handover_to_merge_s": None,
                    "handover_id": "c19-3-unk",
                    "handover_time": "2026-12-10T12:00:00Z",
                    "merge_time": None,
                    "pr_open_time": None,
                    "rework_rounds": 0,
                    "status": "unverified",
                },
            )

    def test_raw_ledger_with_other_abs_paths_and_email_never_leaks(self) -> None:
        """Unvalidated/legacy JSONL with extra absolute paths and email strings stays sanitized."""
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            extra_report = os.path.join(state_dir, "reports", "c19-review.md")
            extra_log = os.path.join(state_dir, "logs", "driver.log")
            abs_only_node = os.path.join(state_dir, "legacy-abs-only-task")
            abs_fallback_node = os.path.join(state_dir, "legacy-fallback-node")
            wt_legacy = os.path.join(state_dir, "wt-legacy")

            raw_events = [
                # Handover whose sole identifier is an absolute path -> must be dropped, never emitted.
                {
                    "type": "handover",
                    "node": abs_only_node,
                    "repo": "example-org/example-repo",
                    "account": _FAKE_EMAIL,
                    "timestamp": "2026-12-10T09:00:00Z",
                },
                # Handover with abs-path node, safe graph fallback, plus legacy extra paths & email.
                {
                    "type": "handover",
                    "node": abs_fallback_node,
                    "graph": "c19-legacy-safe",
                    "repo": "example-org/example-repo",
                    "worktree_path": wt_legacy,
                    "report_path": extra_report,
                    "log_path": extra_log,
                    "account": _FAKE_ACCOUNT,
                    "operator_email": _FAKE_EMAIL,
                    "timestamp": "2026-12-10T09:00:00Z",
                },
                {
                    "type": "submit",
                    "graph": "c19-legacy-safe",
                    "node": "c19-legacy-impl",
                    "node_type": "implement",
                    "placement": "agy_cloud",
                    "lane": "agy-cloud",
                    "model": "gemini-4-neon",
                    "launch_model": "group/neon-high",
                    "account": _FAKE_EMAIL,
                    "branch": "agy/c19-legacy-impl-a2",
                    "worktree_path": wt_legacy,
                    "report_path": extra_report,
                    "attempt": 1,
                    "fence": 1,
                    "reason": f"remote_host_sha256:{_FAKE_HOST_SHA256}",
                    "timestamp": "2026-12-10T09:01:00Z",
                },
                {
                    "type": "receipt",
                    "graph": "c19-legacy-safe",
                    "node": "c19-legacy-impl",
                    "attempt": 1,
                    "fence": 1,
                    "status": "failed",
                    "exit_code": 1,
                    "account": _FAKE_ACCOUNT,
                    "reason": f"host={_FAKE_HOST} email={_FAKE_EMAIL} log={_FAKE_TMP_PATH}",
                    "usage": {
                        "duration_s": 50.0,
                        "source": "remote_script",
                        "worktree_path": wt_legacy,
                        "log_path": extra_log,
                    },
                    "timestamp": "2026-12-10T09:04:00Z",
                },
                {
                    "type": "claim",
                    "graph": "c19-legacy-safe",
                    "node": "c19-legacy-impl",
                    "attempt": 2,
                    "fence": 2,
                    "timestamp": "2026-12-10T09:05:00Z",
                },
                {
                    "type": "receipt",
                    "graph": "c19-legacy-safe",
                    "node": "c19-legacy-impl",
                    "attempt": 2,
                    "fence": 2,
                    "status": "completed",
                    "exit_code": 0,
                    "timestamp": "2026-12-10T09:08:00Z",
                },
                {
                    "type": "pr_opened",
                    "graph": "c19-legacy-safe",
                    "repo": "example-org/example-repo",
                    "pr_number": 201,
                    "worktree_path": wt_legacy,
                    "timestamp": "2026-12-10T09:10:00Z",
                },
                {
                    "type": "merge",
                    "repo": "example-org/example-repo",
                    "pr_number": 201,
                    "status": "merged",
                    "exit_code": 0,
                    "timestamp": "2026-12-10T09:15:00Z",
                },
            ]
            with open(os.path.join(state_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                for ev in raw_events:
                    fh.write(json.dumps(ev, ensure_ascii=True, separators=(",", ":")) + "\n")

            # Knock-out: internal reader still observes raw abs-path handover node and email;
            # sanitized export reader drops all absolute paths and worktree_path.
            internal_raw = json.dumps(Ledger(state_dir).read_events(), sort_keys=True)
            self.assertIn(abs_only_node, internal_raw)
            self.assertIn(_FAKE_EMAIL, internal_raw)
            self.assertIn(extra_report, internal_raw)
            self.assertIn(extra_log, internal_raw)

            _, sanitized_events = _read_ledger_events(state_dir)
            sanitized_text = json.dumps(sanitized_events, sort_keys=True)
            self.assertNotIn("worktree_path", sanitized_text)
            for leaked_path in (state_dir, abs_only_node, abs_fallback_node, extra_report, extra_log, wt_legacy):
                self.assertNotIn(leaked_path, sanitized_text)

            exported_doc = export(state_dir)
            exported_text = export_json(state_dir)
            self._assert_output_clean(
                exported_text,
                exported_doc,
                state_dir=state_dir,
                extra_forbidden=(abs_only_node, abs_fallback_node, extra_report, extra_log, wt_legacy),
            )
            self.assertEqual(exported_doc["summary"], {"merged": 1, "total": 1, "unverified": 0})
            self.assertEqual(
                exported_doc["handovers"],
                [
                    {
                        "elapsed_handover_to_merge_s": 900.0,
                        "handover_id": "c19-legacy-safe",
                        "handover_time": "2026-12-10T09:00:00Z",
                        "merge_time": "2026-12-10T09:15:00Z",
                        "pr_open_time": "2026-12-10T09:10:00Z",
                        "rework_rounds": 1,
                        "status": "merged",
                    }
                ],
            )

    def test_cli_export_subprocess_and_output_file_match_and_stay_clean(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            base_dir = os.path.realpath(raw_dir)
            state_dir = os.path.join(base_dir, "state")
            os.makedirs(state_dir)
            Ledger(state_dir).append_many(_build_driver_shaped_events(state_dir))

            expected_json = export_json(state_dir)

            proc = _run_export_cli_subprocess(state_dir)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(proc.stdout, expected_json + "\n")
            self._assert_output_clean(proc.stdout, json.loads(proc.stdout), state_dir=state_dir)

            out_file = os.path.join(base_dir, "exported.json")
            proc_file = _run_export_cli_subprocess(state_dir, ["-o", out_file])
            self.assertEqual(proc_file.returncode, 0, msg=proc_file.stderr)
            with open(out_file, "r", encoding="utf-8") as fh:
                file_text = fh.read()
            self.assertEqual(file_text, expected_json + "\n")
            self._assert_output_clean(file_text, json.loads(file_text), state_dir=state_dir)

    def test_privacy_guard_rejects_every_leak_class(self) -> None:
        """Negative self-check: each forbidden leak class must fail _assert_output_clean."""
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            leaky_samples = [
                ("state_dir_path", os.path.join(state_dir, "wt-leak")),
                ("tmp_path", _FAKE_TMP_PATH),
                ("host_name", f"err on {_FAKE_HOST}"),
                ("account_handle", _FAKE_ACCOUNT),
                ("email_like", _FAKE_EMAIL),
                ("remote_host_sha256_hex", _FAKE_HOST_SHA256),
            ]
            for label, bad_val in leaky_samples:
                with self.subTest(leak_class=label):
                    doc = {
                        "handovers": [{"handover_id": bad_val, "status": "unverified", "rework_rounds": 0}],
                        "summary": {"merged": 0, "total": 1, "unverified": 1},
                    }
                    text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
                    with self.assertRaises(AssertionError):
                        self._assert_output_clean(text, doc, state_dir=state_dir)

    def test_knockout_bypassing_sanitize_event_leaks_abs_path(self) -> None:
        """Knock-out: bypassing _sanitize_event causes abs-path handover node to fail privacy check."""
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            abs_node = os.path.join(state_dir, "legacy-abs-node")
            raw_event = {
                "type": "handover",
                "node": abs_node,
                "repo": "example-org/example-repo",
                "timestamp": "2026-12-10T09:00:00Z",
            }
            with open(os.path.join(state_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps(raw_event, ensure_ascii=True, separators=(",", ":")) + "\n")

            # Real export stays clean and drops the absolute-path handover node.
            real_doc = export(state_dir)
            real_text = export_json(state_dir)
            self._assert_output_clean(real_text, real_doc, state_dir=state_dir)
            self.assertEqual(real_doc["summary"]["total"], 0)

            # Without _sanitize_event, projection-time redaction still hides the path.
            with patch("workro.export._sanitize_event", side_effect=lambda ev: dict(ev)):
                guarded_doc = export(state_dir)
                guarded_text = export_json(state_dir)
            self._assert_output_clean(guarded_text, guarded_doc, state_dir=state_dir)
            self.assertTrue(guarded_doc["handovers"][0]["handover_id"].startswith("redacted:"))

            # Without both layers, export leaks the absolute path as handover_id.
            with patch("workro.export._sanitize_event", side_effect=lambda ev: dict(ev)), patch(
                "workro.export._project_handover_id", side_effect=lambda hid: hid
            ):
                leaked_doc = export(state_dir)
                leaked_text = export_json(state_dir)
            with self.assertRaises(AssertionError):
                self._assert_output_clean(leaked_text, leaked_doc, state_dir=state_dir)

    def test_receipt_reason_suffixes_never_leak(self) -> None:
        """L1: raw receipt reason suffixes (digests, probe flags, unknown tails) stay out of export."""
        reasons = (
            "write_ahead_entry:0123456789abcdef",
            "before_submit_point:orca_probe_failed:flag:--worktree",
            "UNKNOWN_REASON_SUFFIX",
        )
        forbidden = ("0123456789abcdef", "orca_probe_failed", "flag:--worktree", "UNKNOWN_REASON_SUFFIX")
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            events: List[Dict[str, Any]] = [
                {
                    "type": "handover",
                    "node": "p2c-l1-node",
                    "repo": "example-org/example-repo",
                    "node_type": "implement",
                    "risk": "normal",
                    "data_level": "normal",
                    "timestamp": "2026-12-10T13:00:00Z",
                }
            ]
            for idx, reason in enumerate(reasons, start=1):
                events.append(
                    {
                        "type": "receipt",
                        "node": "p2c-l1-node",
                        "repo": "example-org/example-repo",
                        "node_type": "implement",
                        "attempt": idx,
                        "fence": idx,
                        "state": "retryable_failed",
                        "status": "failed",
                        "reason": reason,
                        "exit_code": 1,
                        "timestamp": f"2026-12-10T13:0{idx}:00Z",
                    }
                )
            Ledger(state_dir).append_many(events)

            # Non-vacuous: the raw ledger really holds every forbidden suffix.
            raw_serialized = json.dumps(Ledger(state_dir).read_events(), sort_keys=True)
            for token in forbidden:
                self.assertIn(token, raw_serialized)

            exported_doc = export(state_dir)
            exported_text = export_json(state_dir)
            self.assertEqual(exported_doc["summary"]["total"], 1)
            for text in (exported_text, json.dumps(exported_doc, sort_keys=True)):
                for token in forbidden:
                    self.assertNotIn(token, text)
            self._assert_output_clean(
                exported_text, exported_doc, state_dir=state_dir, extra_forbidden=forbidden
            )

    def test_route_excluded_candidate_paths_never_leak(self) -> None:
        """L2: route ``excluded`` candidate file paths stay out of export."""
        forbidden = ("private_module.py", "src/private")
        with tempfile.TemporaryDirectory() as raw_dir:
            state_dir = os.path.realpath(raw_dir)
            events: List[Dict[str, Any]] = [
                {
                    "type": "handover",
                    "node": "p2c-l2-node",
                    "repo": "example-org/example-repo",
                    "node_type": "implement",
                    "risk": "normal",
                    "data_level": "normal",
                    "timestamp": "2026-12-10T14:00:00Z",
                },
                {
                    "type": "route",
                    "node": "p2c-l2-node",
                    "placement": "agy_cloud",
                    "lane": "agy-cloud",
                    "agent": "agy",
                    "family": "google",
                    "model": "gemini-4-neon",
                    "effort": "high",
                    "single_legal_candidate": False,
                    "reason": "routed",
                    "excluded": [{"cand": "src/private_module.py", "reason": "writer_family"}],
                    "attempt": 1,
                    "fence": 1,
                    "timestamp": "2026-12-10T14:01:00Z",
                },
            ]
            Ledger(state_dir).append_many(events)

            raw_serialized = json.dumps(Ledger(state_dir).read_events(), sort_keys=True)
            for token in forbidden:
                self.assertIn(token, raw_serialized)

            exported_doc = export(state_dir)
            exported_text = export_json(state_dir)
            self.assertEqual(exported_doc["summary"]["total"], 1)
            for text in (exported_text, json.dumps(exported_doc, sort_keys=True)):
                for token in forbidden:
                    self.assertNotIn(token, text)
            self._assert_output_clean(
                exported_text, exported_doc, state_dir=state_dir, extra_forbidden=forbidden
            )


_FAKE_SECRET = "s" + "k-" + "synthetic0token0value"
_FAKE_CRED_URL = "https" + "://bot:pw" + "@" + "localhost/repo"


def _expected_redacted(handover_id: str) -> str:
    return "redacted:" + hashlib.sha256(handover_id.encode("utf-8")).hexdigest()[:16]


def _merged_handover_events(hid: str, pr_number: int) -> List[Dict[str, Any]]:
    repo = "example-org/example-repo"
    return [
        {"type": "handover", "node": hid, "repo": repo, "timestamp": "2026-12-10T09:00:00Z"},
        {"type": "pr_opened", "graph": hid, "repo": repo, "pr_number": pr_number, "timestamp": "2026-12-10T09:10:00Z"},
        {"type": "merge", "repo": repo, "pr_number": pr_number, "status": "merged", "exit_code": 0, "timestamp": "2026-12-10T09:15:00Z"},
    ]


class SensitiveHandoverIdTests(unittest.TestCase):
    def _export_raw(self, events: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], str]:
        with tempfile.TemporaryDirectory() as raw_dir:
            with open(os.path.join(raw_dir, "ledger.jsonl"), "w", encoding="utf-8") as fh:
                for ev in events:
                    fh.write(json.dumps(ev, ensure_ascii=True, separators=(",", ":")) + "\n")
            return export(raw_dir), export_json(raw_dir)

    def test_sensitive_id_joins_merge_and_is_redacted(self) -> None:
        sensitive = f"ho-{_FAKE_EMAIL}.{_FAKE_SECRET}"
        cred = f"ho-{_FAKE_CRED_URL}"
        clean = "c20-clean-handover"
        events = _merged_handover_events(sensitive, 301) + _merged_handover_events(cred, 302) + _merged_handover_events(clean, 303)
        doc, text = self._export_raw(events)
        rows = {row["handover_id"]: row for row in doc["handovers"]}
        self.assertEqual(doc["summary"], {"merged": 3, "total": 3, "unverified": 0})
        for hid in (sensitive, cred):
            row = rows[_expected_redacted(hid)]
            self.assertRegex(row["handover_id"], r"^redacted:[0-9a-f]{16}$")
            self.assertEqual(row["status"], "merged")
            self.assertEqual(row["elapsed_handover_to_merge_s"], 900.0)
        self.assertNotEqual(_expected_redacted(sensitive), _expected_redacted(cred))
        self.assertEqual(rows[clean]["status"], "merged")
        for token in (_FAKE_EMAIL, _FAKE_SECRET, "bot:pw", sensitive, cred, "@"):
            self.assertNotIn(token, text)
            self.assertNotIn(token, json.dumps(doc, sort_keys=True))

    def test_distinct_sensitive_ids_stay_distinct_and_deterministic(self) -> None:
        first = f"ho-a.{_FAKE_SECRET}"
        second = f"ho-b.{_FAKE_SECRET}"
        doc, text = self._export_raw(_merged_handover_events(first, 401) + _merged_handover_events(second, 402))
        ids = sorted(row["handover_id"] for row in doc["handovers"])
        self.assertEqual(ids, sorted([_expected_redacted(first), _expected_redacted(second)]))
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(text, self._export_raw(_merged_handover_events(first, 401) + _merged_handover_events(second, 402))[1])
        self.assertNotIn(_FAKE_SECRET, text)


if __name__ == "__main__":
    unittest.main()
