"""Wait for full GitHub CI on a pull request head; rerun once on first red, then surface test names."""
from __future__ import annotations

import re
import sys
import time
from types import SimpleNamespace

from . import accept_policy, accept_remote, ship

_POLL_S = 30
_LIMIT_S = 45 * 60
_CI_FAILED_COMMAND = "full CI on GitHub"

_LOG_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
_FAILURES_HDR = re.compile(r"^=+ FAILURES =+$")
_TEST_FAIL_LINE = re.compile(r"^(?:FAILED|ERROR)\b.*tests/\S+\.py")


def settle(hosted, number, result):
    """Wait for CI on the accepted tip; on a second red with named tests return verify_failed."""
    tip = result.decision.get("tip_sha")
    if not isinstance(tip, str):
        return result
    task = SimpleNamespace(pr=number, head=tip)
    rerun_sent = False
    deadline = time.monotonic() + _LIMIT_S

    while time.monotonic() < deadline:
        kind, value = _safe_checks(hosted, task)
        if kind == "ok" and value is not None:
            return result
        if kind == "red":
            try:
                pr = hosted.pull_info(number)
            except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
                pr = None
            if isinstance(pr, dict):
                node_id = pr.get("node_id")
                if isinstance(node_id, str) and node_id.strip():
                    action = _red_action(hosted, tip, node_id, result, rerun_sent=rerun_sent)
                    if action == "rerun":
                        rerun_sent = True
                        deadline = time.monotonic() + _LIMIT_S
                        print("workro: ci rerun requested", file=sys.stderr)
                        continue
                    if action is not None and action is not result:
                        return action
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_S)

    print("workro: ci settle limit reached", file=sys.stderr)
    return result


def failed_tests_text(hosted, number, tip):
    """Read red job logs once and return bounded verify-failure feedback text, or ""."""
    try:
        pr = hosted.pull_info(number)
        node_id = pr["node_id"]
    except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
        return ""
    if not isinstance(node_id, str) or not node_id.strip():
        return ""
    output = _collect_failure_output(hosted, tip, node_id)
    if not output:
        return ""
    summary = accept_remote._summarize_verify_failure(1, output)
    if not (isinstance(summary, dict) and summary.get("lines")):
        return ""
    decision = {
        "verify_exit_code": 1,
        "verify_commands_run": 1,
        "verify_failure_summary": summary,
        "verify_output_tail": accept_remote._verify_failure_tail(output),
    }
    text, _ = accept_policy.format_verify_failure_feedback(decision, failed_command=_CI_FAILED_COMMAND)
    return text


def _safe_checks(hosted, task):
    try:
        answer = hosted.checks(task)
    except ship.ReadFailed:
        return "miss", None
    except ship.Refused as exc:
        if exc.args and exc.args[0] == "required_check_failed":
            return "red", None
        return "miss", None
    except (KeyError, TypeError, AttributeError):
        return "miss", None
    return "ok", answer


def _failed_required_check(hosted, head, node_id):
    try:
        for check in hosted.check_contexts(head, node_id):
            if check.get("__typename") != "CheckRun":
                continue
            if check.get("isRequired") and check.get("status") == "COMPLETED":
                if check.get("conclusion") != "SUCCESS":
                    return check
    except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
        return None
    return None


def _failure_checks(hosted, head, node_id):
    rows = []
    try:
        for check in hosted.check_contexts(head, node_id):
            if check.get("__typename") != "CheckRun":
                continue
            if check.get("status") != "COMPLETED" or check.get("conclusion") != "FAILURE":
                continue
            name = check.get("name")
            if not isinstance(name, str) or "macos" in name.lower():
                continue
            job_id = check.get("databaseId")
            if type(job_id) is int and job_id > 0:
                rows.append(check)
    except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
        return []
    return rows


def _red_action(hosted, tip, node_id, result, *, rerun_sent):
    check = _failed_required_check(hosted, tip, node_id)
    if check is None:
        return None
    job_id = check.get("databaseId")
    if type(job_id) is not int:
        return None
    try:
        job = hosted.api(f"actions/jobs/{job_id}", reason="checks_unverified")
    except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(job, dict) or job.get("head_sha") != tip:
        return None
    run_id, attempt = job.get("run_id"), job.get("run_attempt")
    if type(run_id) is not int or type(attempt) is not int:
        return None
    if attempt >= 2:
        return _failure_decision(hosted, tip, node_id, result)
    if rerun_sent:
        return None
    try:
        run = hosted.api(f"actions/runs/{run_id}", reason="checks_unverified")
    except (ship.ReadFailed, ship.Refused, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(run, dict) or run.get("status") != "completed" or run.get("run_attempt") != 1:
        return None
    try:
        hosted.api(f"actions/runs/{run_id}/rerun", {}, reason="ci_rerun_unconfirmed")
    except (ship.ReadFailed, ship.Refused):
        pass
    return "rerun"


def _failure_decision(hosted, tip, node_id, result):
    output = _collect_failure_output(hosted, tip, node_id)
    if not output:
        return result
    prior = result.decision.get("verify_commands_run")
    idx = (prior + 1) if isinstance(prior, int) else 1
    fields = {
        k: v
        for k, v in result.decision.items()
        if k not in ("accepted", "reason", "verify_commands_run", "verify_exit_code")
    }
    return accept_remote._remote_decision(
        "verify_failed",
        verify_commands_run=idx,
        verify_exit_code=1,
        failed_command=_CI_FAILED_COMMAND,
        verify_failure_summary=accept_remote._summarize_verify_failure(idx, output),
        verify_output_tail=accept_remote._verify_failure_tail(output),
        **fields,
    )


def _collect_failure_output(hosted, tip, node_id):
    parts = []
    for check in _failure_checks(hosted, tip, node_id):
        blob = _read_job_log(hosted, check["databaseId"])
        if blob is None:
            continue
        extracted = _extract_failure_blob(blob)
        if extracted:
            parts.append(extracted)
    return b"".join(parts)


def _read_job_log(hosted, job_id):
    endpoint = f"repos/{hosted.repo}/actions/jobs/{job_id}/logs"
    flag = "--allow-escape-sequences"
    variants = (
        ["gh", "api", endpoint, "--hostname", hosted.host, flag],
        ["gh", "api", endpoint, "--hostname", hosted.host],
        ["gh", "api", endpoint, "--hostname", hosted.host, flag],
    )
    for args in variants:
        try:
            raw = ship.read_command(args, "ci_log_unread", env=hosted.env)
        except ship.ReadFailed:
            continue
        if isinstance(raw, str):
            return raw.encode("utf-8", "replace")
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw)
    print("workro: ci job log unread", file=sys.stderr)
    return None


def _extract_failure_blob(log_bytes):
    text = log_bytes.decode("utf-8", "replace").lstrip("\ufeff")
    lines = [_LOG_TS_RE.sub("", line) for line in text.splitlines()]
    start = None
    for index, line in enumerate(lines):
        if _FAILURES_HDR.match(line.strip()):
            start = index
            break
    named = [index for index, line in enumerate(lines) if _TEST_FAIL_LINE.match(line.strip())]
    if not named:
        return b""
    end = named[-1]
    if start is None:
        start = named[0]
    if start > end:
        start = named[0]
    chunk = "\n".join(lines[start : end + 1])
    if chunk:
        chunk += "\n"
    return chunk.encode("utf-8")