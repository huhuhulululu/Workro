"""GitHub Actions PR CI observation and merge-recording helpers.

Extracted from ``workro.plan_check`` (Python 3.9+ stdlib only).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _pc_mod():
    """Return the live ``workro.plan_check`` module without creating a top-level import cycle."""
    mod = sys.modules.get("workro.plan_check")
    if mod is not None:
        return mod
    from . import plan_check
    return plan_check


def _pc_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve ``name`` while honoring patches on ``workro.plan_check`` and this submodule."""
    pc_mod = sys.modules.get("workro.plan_check")
    if pc_mod is not None and name in vars(pc_mod):
        pc_val = vars(pc_mod)[name]
        orig = _ORIG_ATTRS.get(name, _MISSING)
        if orig is _MISSING or pc_val is not orig:
            return pc_val
    if name in globals():
        return globals()[name]
    if default is not _MISSING:
        return default
    return getattr(_pc_mod(), name)


DEFAULT_PR_CI_WAIT_S = 300.0
DEFAULT_PR_CI_POLL_S = 5.0
DEFAULT_GH_CMD_TIMEOUT_S = 30.0
_GH_RUN_JSON_FIELDS = "databaseId,headSha,status,conclusion,startedAt,createdAt,updatedAt"
_PR_CI_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PR_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_PASSING_CI_CONCLUSIONS = frozenset({"passed", "pass", "success", "succeeded", "completed", "ok"})


def record_ci_run(history, task_id, node, record):
    """Publish a manifest task's CI binding and verifier input in one atomic write."""
    from workro import accept as _accept_mod

    accept = _pc_attr("accept", _accept_mod)
    path_cls = _pc_attr("Path")
    read_run_metadata = _pc_attr("_read_run_metadata")

    path = path_cls(history.state_dir, "run-metadata.json")
    run_id = record["run_id"]
    with history.exclusive_lock():
        metadata = read_run_metadata(path)
        node_map = metadata.get("manifest_node_map")
        if not isinstance(node_map, dict) or node_map.get(task_id) != node:
            raise ValueError("CI task does not match the batch manifest node")
        run_map = metadata.get("ci_run_map", {})
        runs = metadata.get("runs", [])
        if not isinstance(run_map, dict) or not isinstance(runs, list) or len(run_map) != len(runs):
            raise ValueError("invalid batch CI metadata")
        if any(not isinstance(row, dict) or type(row.get("task_id")) is not str
               or row["task_id"] not in run_map or row.get("run_id") != run_map[row["task_id"]] for row in runs):
            raise ValueError("CI records disagree with ci_run_map")
        if run_id in run_map.values():
            raise ValueError("CI run ID was already recorded")
        # A fresh gate attempt supersedes the prior record for the same task.
        run_map[task_id] = run_id
        metadata["ci_run_map"] = run_map
        metadata["runs"] = [row for row in runs if row["task_id"] != task_id] + [{**record, "task_id": task_id}]
        accept.write_json(path, metadata)


def _valid_ci_sha(value: Any) -> Optional[str]:
    if type(value) is not str:
        return None
    low = value.strip().lower()
    if _pc_attr("_PR_CI_SHA_RE").fullmatch(low) and low.strip("0"):
        return low
    return None


def _parse_ci_pr_number(pr_number: Any, pr_url: Any, repo: Any) -> Optional[int]:
    if type(pr_number) is int and pr_number >= 1:
        return pr_number
    if type(pr_url) is str and type(repo) is str and repo.strip():
        prefix = f"https://github.com/{repo.strip()}/pull/"
        if pr_url.startswith(prefix):
            suffix = pr_url[len(prefix):]
            if _pc_attr("_PR_POS_INT_RE").fullmatch(suffix):
                return int(suffix)
    return None


def _is_valid_ci_run_id(value: Any) -> bool:
    if type(value) is int:
        return value >= 1
    return type(value) is str and bool(value) and all(ch.isprintable() and not ch.isspace() for ch in value)


def _parse_ci_ts(value: Any) -> Optional[float]:
    from workro import export as _export_mod

    export_mod = _pc_attr("export", _export_mod)
    math_mod = _pc_attr("math")

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math_mod.isfinite(value) and value > 0 else None
    dt = export_mod._parse_timestamp(value)
    if dt is None:
        return None
    epoch = dt.timestamp()
    return float(epoch) if math_mod.isfinite(epoch) and epoch > 0 else None


def _select_completed_gh_ci_run(
    rows: Any,
    *,
    head_sha: str,
    pr_number: int,
    repo: str,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    valid_ci_sha = _pc_attr("_valid_ci_sha")
    is_valid_run_id = _pc_attr("_is_valid_ci_run_id")
    parse_ci_ts = _pc_attr("_parse_ci_ts")
    passing_conclusions = _pc_attr("_PASSING_CI_CONCLUSIONS")

    if not isinstance(rows, list):
        return "invalid", None, "gh run list output must be a JSON list"
    matching: List[Mapping[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            return "invalid", None, "gh run list entry must be a JSON object"
        raw_sha = item.get("headSha") if "headSha" in item else item.get("head_sha")
        if valid_ci_sha(raw_sha) == head_sha:
            matching.append(item)
    if not matching:
        return "pending", None, "no GitHub Actions run found for PR head"

    completed_candidates: List[Tuple[bool, float, str, Dict[str, Any]]] = []
    invalid_detail: Optional[str] = None
    for item in matching:
        status_raw = item.get("status")
        status = status_raw.strip().lower() if isinstance(status_raw, str) else ""
        if status != "completed":
            return "pending", None, f"GitHub Actions run still {status or 'in_progress'}"
        run_id = item.get("databaseId") if "databaseId" in item else item.get("run_id")
        if not is_valid_run_id(run_id):
            invalid_detail = "completed CI run missing valid run_id"
            continue
        raw_conclusion = item.get("conclusion")
        conclusion = raw_conclusion.strip() if isinstance(raw_conclusion, str) and raw_conclusion.strip() else None
        if conclusion is None:
            invalid_detail = "completed CI run missing conclusion"
            continue
        started_raw = next(
            (item.get(k) for k in ("startedAt", "started_at", "createdAt", "created_at") if item.get(k) is not None),
            None,
        )
        completed_raw = next(
            (item.get(k) for k in ("completedAt", "completed_at", "updatedAt", "updated_at") if item.get(k) is not None),
            None,
        )
        started_ts = parse_ci_ts(started_raw)
        completed_ts = parse_ci_ts(completed_raw)
        if started_ts is None or completed_ts is None or completed_ts < started_ts:
            invalid_detail = "completed CI run missing valid start/end timestamps"
            continue
        record: Dict[str, Any] = {
            "run_id": run_id,
            "head_sha": head_sha,
            "pr_number": pr_number,
            "repo": repo,
            "status": "completed",
            "conclusion": conclusion,
            "started_at": started_raw,
            "completed_at": completed_raw,
        }
        is_failed = conclusion.lower() not in passing_conclusions
        completed_candidates.append((is_failed, completed_ts, str(run_id), record))

    if not completed_candidates:
        return "invalid", None, invalid_detail or "completed CI run had invalid fields"
    completed_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return "ready", completed_candidates[-1][3], None


def observe_pr_ci_run(
    *,
    repo: str,
    head_sha: str,
    on_ci_complete: Callable[[Dict[str, Any]], None],
    pr_number: Optional[int] = None,
    pr_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_s: float = DEFAULT_PR_CI_WAIT_S,
    poll_interval_s: float = DEFAULT_PR_CI_POLL_S,
    gh_cmd: str = "gh",
    runner: Any = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None,
    err_stream: Any = None,
) -> Optional[Dict[str, Any]]:
    """Wait (bounded) for a PR head's GitHub Actions CI run via gh and record it once completed.

    Never invents a run: when gh is unavailable, fails, returns malformed data, or the
    run does not complete within ``timeout_s``, records nothing and prints why.
    """
    from workro import accept as _accept_mod

    accept = _pc_attr("accept", _accept_mod)
    sys_mod = _pc_attr("sys")
    math_mod = _pc_attr("math")
    os_mod = _pc_attr("os")
    shutil_mod = _pc_attr("shutil")
    time_mod = _pc_attr("time")
    tempfile_mod = _pc_attr("tempfile")
    subprocess_mod = _pc_attr("subprocess")
    json_mod = _pc_attr("json")
    valid_ci_sha = _pc_attr("_valid_ci_sha")
    parse_ci_pr_number = _pc_attr("_parse_ci_pr_number")
    gh_run_json_fields = _pc_attr("_GH_RUN_JSON_FIELDS")
    default_gh_timeout = _pc_attr("DEFAULT_GH_CMD_TIMEOUT_S")
    no_dup_pairs = _pc_attr("_no_dup_object_pairs")
    select_completed_run = _pc_attr("_select_completed_gh_ci_run")

    err = err_stream if err_stream is not None else sys_mod.stderr
    norm_repo = repo.strip() if isinstance(repo, str) else ""
    norm_head = valid_ci_sha(head_sha)
    pr_num = parse_ci_pr_number(pr_number, pr_url, norm_repo)

    def skip(reason: str) -> None:
        safe = accept._redact_error_text(reason)
        label = f"{norm_repo or '?'} PR #{pr_num}" if pr_num is not None else (norm_repo or "?")
        print(f"workro: ci_run_map not recorded for {label}: {safe}", file=err)

    if not norm_repo or norm_head is None or pr_num is None:
        skip("missing valid repo, PR number, or head SHA")
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math_mod.isfinite(timeout_s) or timeout_s < 0:
        skip("invalid CI wait timeout")
        return None
    if isinstance(poll_interval_s, bool) or not isinstance(poll_interval_s, (int, float)) or not math_mod.isfinite(poll_interval_s) or poll_interval_s < 0:
        skip("invalid CI poll interval")
        return None

    run_env = dict(os_mod.environ if env is None else env)
    if runner is None and shutil_mod.which(gh_cmd, path=run_env.get("PATH")) is None:
        skip(f"gh unavailable ({gh_cmd!r} not found on PATH)")
        return None

    clock = monotonic_fn if monotonic_fn is not None else time_mod.monotonic
    sleeper = sleep_fn if sleep_fn is not None else time_mod.sleep
    deadline = clock() + float(timeout_s)
    cmd = [
        gh_cmd, "run", "list",
        "--repo", norm_repo,
        "--commit", norm_head,
        "--json", gh_run_json_fields,
        "--limit", "20",
    ]
    timeout_exc = getattr(subprocess_mod, "TimeoutExpired", subprocess.TimeoutExpired)

    while True:
        remaining = deadline - clock()
        cmd_timeout = default_gh_timeout if timeout_s == 0 else max(0.1, min(default_gh_timeout, remaining))
        try:
            if runner is not None:
                raw_res = runner(list(cmd), env=run_env, timeout=cmd_timeout)
                if hasattr(raw_res, "returncode"):
                    rc, out, stderr_text = raw_res.returncode, raw_res.stdout or "", raw_res.stderr or ""
                elif isinstance(raw_res, tuple) and len(raw_res) == 3:
                    rc, out, stderr_text = raw_res
                else:
                    skip("gh runner returned invalid result")
                    return None
            else:
                with tempfile_mod.TemporaryDirectory(prefix="workro-gh-ci-") as scratch:
                    proc = subprocess_mod.run(
                        cmd,
                        cwd=scratch,
                        env=run_env,
                        stdin=subprocess_mod.DEVNULL,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=cmd_timeout,
                    )
                rc, out, stderr_text = proc.returncode, proc.stdout or "", proc.stderr or ""
        except FileNotFoundError:
            skip(f"gh unavailable ({gh_cmd!r} not found)")
            return None
        except timeout_exc:
            skip(f"gh run list timed out for {norm_head[:12]}")
            return None
        except OSError as exc:
            skip(f"gh unavailable ({exc})")
            return None

        if rc != 0:
            detail = (stderr_text.strip() or out.strip() or f"exit {rc}")
            skip(f"gh run list failed (rc={rc}): {detail}")
            return None

        try:
            rows = json_mod.loads(out, object_pairs_hook=no_dup_pairs)
        except (json_mod.JSONDecodeError, ValueError) as exc:
            skip(f"gh run list returned invalid JSON: {exc}")
            return None

        state, record, detail = select_completed_run(
            rows, head_sha=norm_head, pr_number=pr_num, repo=norm_repo,
        )
        if state == "ready" and record is not None:
            try:
                on_ci_complete(record)
            except (OSError, ValueError) as exc:
                skip(f"failed to persist CI run {record['run_id']}: {exc}")
                return None
            return record
        if state == "invalid":
            skip(detail or "gh run list returned malformed run data")
            return None

        remaining = deadline - clock()
        if remaining <= 0:
            skip(f"timed out after {float(timeout_s):g}s waiting for completed CI run ({detail or 'pending'})")
            return None
        sleeper(min(float(poll_interval_s), remaining))


def merge_and_record_ci(
    automerge_mod: Any,
    config_path: str,
    repo: str,
    base_branch: str,
    branch: Any,
    base_sha: str,
    tip: str,
    pr_url: str,
    pr_number: Optional[int],
    risk: str,
    git_cmd: str,
    push_url: str,
    env: Mapping[str, str],
    remote_options: Any,
    stop: Any,
    *,
    ledger: Any,
    node: str,
    on_ci_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
    timeout_s: float = DEFAULT_PR_CI_WAIT_S,
    poll_interval_s: float = DEFAULT_PR_CI_POLL_S,
) -> Optional[str]:
    """Run auto-merge when enabled, or observe GitHub Actions CI when auto-merge is off."""
    ci_recorded = False

    def _record(record: Dict[str, Any]) -> None:
        nonlocal ci_recorded
        assert on_ci_complete is not None
        on_ci_complete(record)
        ci_recorded = True

    reason = automerge_mod.merge_if_enabled(
        config_path, repo, base_branch, branch, base_sha, tip, pr_url, risk,
        git_cmd, push_url, env, remote_options, stop,
        ledger=ledger, node=node, on_ci_complete=_record if on_ci_complete is not None else None,
    )
    if reason:
        return reason
    if on_ci_complete is not None and not ci_recorded:
        default_wait = _pc_attr("DEFAULT_PR_CI_WAIT_S")
        default_poll = _pc_attr("DEFAULT_PR_CI_POLL_S")
        _pc_attr("observe_pr_ci_run")(
            repo=repo,
            head_sha=tip,
            pr_number=pr_number,
            pr_url=pr_url,
            on_ci_complete=_record,
            env=env,
            timeout_s=min(default_wait, float(timeout_s)),
            poll_interval_s=min(default_poll, float(poll_interval_s)),
        )
    return None


_ORIG_ATTRS.update(globals())
