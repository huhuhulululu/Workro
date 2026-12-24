"""Wait for the full GitHub CI of a pull request head: rerun once on the first red, name the tests on the second."""
from __future__ import annotations

import re
import sys
import time
from types import SimpleNamespace

from . import accept_policy, accept_remote, ship

_POLL_S = 30
_LIMIT_S = 45 * 60
_CI_COMMAND = "full CI on GitHub"
# A failed read, a refusal and an answer of an unexpected shape all mean: ask again.
_NO_ANSWER = (ship.Refused, LookupError, TypeError, AttributeError, ValueError)

_LOG_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
_FAILURES_LINE = re.compile(r"^=+ FAILURES =+$")
_NAMED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+tests/\S+\.py")


def settle(hosted, number, result):
    """Return the result to record: the given one, or verify_failed when a second red names a test."""
    tip = result.decision["tip_sha"]
    task = SimpleNamespace(pr=number, head=tip)
    rerun_sent = False
    deadline = time.monotonic() + _LIMIT_S
    while time.monotonic() < deadline:
        checks = None
        try:
            if hosted.checks(task) is not None:
                return result
        except _NO_ANSWER as exc:
            if isinstance(exc, ship.Refused) and str(exc) == "required_check_failed":
                checks = _check_runs(hosted, number, tip)
        job = _red_job(hosted, checks, tip) if checks else None
        if job and job["run_attempt"] >= 2:
            return _second_red(result, _failure_output(hosted, checks))
        if job and not rerun_sent and _request_rerun(hosted, job["run_id"]):
            rerun_sent = True
            deadline = time.monotonic() + _LIMIT_S
            continue
        time.sleep(_POLL_S)
    print("workro: full CI gave no final answer within the limit", file=sys.stderr)
    return result


def failed_tests_text(hosted, number, tip):
    """Read the logs of the jobs that are red now, once. Return the feedback text, or "" when no test is named."""
    output = _failure_output(hosted, _check_runs(hosted, number, tip) or [])
    if not output:
        return ""
    return accept_policy.format_verify_failure_feedback(_verify_fields(1, output), failed_command=_CI_COMMAND)[0]


def _check_runs(hosted, number, tip):
    """List the check runs of the commit, or None when they cannot be read."""
    try:
        node_id = hosted.pull_info(number)["node_id"]
        return [check for check in hosted.check_contexts(tip, node_id) if check["__typename"] == "CheckRun"]
    except _NO_ANSWER:
        return None


def _red_job(hosted, checks, tip):
    """Read the job of a red required check, or None when there is none for this commit."""
    try:
        job_id = next((check["databaseId"] for check in checks if check["isRequired"]
                       and check["status"] == "COMPLETED" and check["conclusion"] != "SUCCESS"), None)
        if type(job_id) is not int:
            return None
        job = hosted.api(f"actions/jobs/{job_id}", reason="checks_unverified")
        bound = job["head_sha"] == tip and type(job["run_id"]) is int and type(job["run_attempt"]) is int
        return job if bound else None
    except _NO_ANSWER:
        return None


def _request_rerun(hosted, run_id):
    """Send the rerun request when attempt 1 has ended. True means sent, also when its answer was lost."""
    try:
        run = hosted.api(f"actions/runs/{run_id}", reason="checks_unverified")
        if run["status"] != "completed" or run["run_attempt"] != 1:
            return False
    except _NO_ANSWER:
        return False
    print("workro: full CI is red; requesting one rerun", file=sys.stderr)
    try:
        hosted.api(f"actions/runs/{run_id}/rerun", {}, reason="ci_rerun_unconfirmed")
    except _NO_ANSWER:
        pass  # The next reads show whether attempt 2 has started.
    return True


def _verify_fields(index, output):
    return {
        "verify_exit_code": 1,
        "verify_commands_run": index,
        "verify_failure_summary": accept_remote._summarize_verify_failure(index, output),
        "verify_output_tail": accept_remote._verify_failure_tail(output),
    }


def _second_red(result, output):
    if not output:
        return result
    fields = {key: value for key, value in result.decision.items() if key not in ("accepted", "reason")}
    fields.update(_verify_fields((fields.get("verify_commands_run") or 0) + 1, output))
    return accept_remote._remote_decision("verify_failed", failed_command=_CI_COMMAND, **fields)


def _failure_output(hosted, checks):
    """Join the failure parts of the logs of all failed jobs, except macOS jobs."""
    parts = []
    for check in checks:
        name, job_id = check.get("name"), check.get("databaseId")
        if check.get("conclusion") == "FAILURE" and type(job_id) is int and "macos" not in str(name).lower():
            parts.append(_failure_part(_read_log(hosted, job_id)))
    return "".join(parts).encode("utf-8", "replace")


def _read_log(hosted, job_id):
    argv = ["gh", "api", f"repos/{hosted.repo}/actions/jobs/{job_id}/logs", "--hostname", hosted.host]
    flag = ["--allow-escape-sequences"]  # gh 2.97 needs it; an older gh does not know it.
    for extra in (flag, [], flag):
        try:
            return ship.read_command(argv + extra, "ci_log_unread", env=hosted.env)
        except ship.Refused:
            continue
    print(f"workro: the log of CI job {job_id} could not be read", file=sys.stderr)
    return ""


def _failure_part(log):
    """Keep the log from its FAILURES line, or else its first named test, to its last named test."""
    lines = [_LOG_TIME.sub("", line) for line in log.lstrip("\ufeff").splitlines()]
    plain = [accept_remote._ANSI_ESCAPE_RE.sub("", line).rstrip() for line in lines]
    named = [index for index, line in enumerate(plain) if _NAMED_LINE.match(line)]
    if not named:
        return ""
    start = next((index for index, line in enumerate(plain[:named[-1]]) if _FAILURES_LINE.match(line)), named[0])
    return "\n".join(lines[start:named[-1] + 1]) + "\n"
