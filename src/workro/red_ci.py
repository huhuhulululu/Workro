"""Wait for the full GitHub CI of a pull request head.

A first red in which two Python versions fail the same test names the tests at once.
Any other first red gets one rerun, and a second red names the tests.
"""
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
_REPORT_LINE = re.compile(r"^=+ (?:ERRORS|FAILURES) =+$")
_NAMED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+tests/[^:\s]+\.py(?=::|\s|$)")
_PY_VERSION = re.compile(r"\bpy\d+\.\d+")  # As in "part (py3.9, 1)".
_PART_JOB = re.compile(r"^part \((py\d+\.\d+),\s*(\d+)\)$")


def _now_before(deadline):
    """Check the clock between reads, especially before sending a write."""
    now = time.monotonic()
    if now >= deadline:
        raise TimeoutError
    return now


def settle(hosted, number, result):
    """Return the result to record: the given one, or verify_failed when a red names a test.

    A second red needs one named test. A first red needs the same named test in two Python
    versions, or a named py3.9 test when py3.12 was narrowed and completed green; otherwise
    it gets one rerun. Its logs are read once per call.
    """
    tip = result.decision["tip_sha"]
    task = SimpleNamespace(pr=number, head=tip)
    requested_at = None
    first_red_read = False
    deadline = time.monotonic() + _LIMIT_S
    while time.monotonic() < deadline:
        try:
            checks = None
            try:
                answer = hosted.checks(task)
                if isinstance(answer, list) and answer and all(isinstance(item, str) for item in answer):
                    _now_before(deadline)
                    return result
            except _NO_ANSWER as exc:
                if isinstance(exc, ship.Refused) and str(exc) == "required_check_failed":
                    checks = _check_runs(hosted, number, tip, deadline)
            _now_before(deadline)
            job = _red_job(hosted, checks, tip) if checks else None
            if job and job["run_attempt"] >= 2:
                decision = _red_decision(result, _failure_output(hosted, checks, deadline))
                _now_before(deadline)
                return decision
            if job and requested_at is None:
                if not first_red_read:
                    two_versions = len({version for version, _ in _failed_jobs(checks)} - {None}) >= 2
                    narrowed_py39 = not two_versions and _py312_narrowed_green(checks)
                    if two_versions or narrowed_py39:
                        first_red_read = True
                        output = _failure_output(hosted, checks, deadline, require_agreement=two_versions)
                        if output:
                            decision = _red_decision(result, output)
                            _now_before(deadline)
                            return decision
                _now_before(deadline)
                requested_at = _request_rerun(hosted, job["run_id"], deadline)
                if requested_at is not None:
                    deadline = requested_at + _LIMIT_S
                    continue
            time.sleep(min(_POLL_S, deadline - _now_before(deadline)))
        except TimeoutError:
            break
    print("workro: full CI gave no final answer within the limit", file=sys.stderr)
    return result


def failed_tests_text(hosted, number, tip):
    """Read the logs of the jobs that are red now, once. Return the feedback text, or "" when no test is named."""
    output = _failure_output(hosted, _check_runs(hosted, number, tip) or [])
    if not output:
        return ""
    return accept_policy.format_verify_failure_feedback(_verify_fields(1, output), failed_command=_CI_COMMAND)[0]


def _check_runs(hosted, number, tip, deadline=float("inf")):
    """List the check runs of the commit, or None when they cannot be read."""
    try:
        _now_before(deadline)
        node_id = hosted.pull_info(number)["node_id"]
        _now_before(deadline)
        checks = []
        for check in hosted.check_contexts(tip, node_id):
            _now_before(deadline)
            if check["__typename"] == "CheckRun":
                checks.append(check)
        return checks
    except _NO_ANSWER:
        return None


def _positive_int(value):
    return type(value) is int and value > 0


def _red_job(hosted, checks, tip):
    """Read the job of a red required check, or None when there is none for this commit."""
    try:
        job_id = next((check["databaseId"] for check in checks if check["isRequired"] is True
                       and check["status"] == "COMPLETED" and isinstance(check["conclusion"], str)
                       and check["conclusion"] and check["conclusion"] != "SUCCESS"), None)
        if not _positive_int(job_id):
            return None
        job = hosted.api(f"actions/jobs/{job_id}", reason="checks_unverified")
        bound = job["head_sha"] == tip and _positive_int(job["run_id"]) and _positive_int(job["run_attempt"])
        return job if bound else None
    except _NO_ANSWER:
        return None


def _request_rerun(hosted, run_id, deadline):
    """Return the time of the request even when the reply was lost, or None if no request was sent."""
    try:
        run = hosted.api(f"actions/runs/{run_id}", reason="checks_unverified")
        if run["status"] != "completed" or type(run["run_attempt"]) is not int or run["run_attempt"] != 1:
            return None
    except _NO_ANSWER:
        return None
    requested_at = _now_before(deadline)
    print("workro: full CI is red; requesting one rerun", file=sys.stderr)
    try:
        hosted.api(f"actions/runs/{run_id}/rerun", {}, reason="ci_rerun_unconfirmed")
    except _NO_ANSWER:
        pass  # The next reads show whether attempt 2 has started.
    return requested_at


def _verify_fields(index, lines):
    # The feedback keeps the first 240 bytes of each test line. Reserve those
    # across jobs even when one assertion alone would fill the whole summary.
    named, tail = [], []
    for line in lines:
        if _NAMED_LINE.match(line):
            cleaned = accept_remote._scrub_verify_failure_line(line)
            named.append(accept_remote._truncate_utf8(cleaned, 240))
        elif accept_remote._VERIFY_FAILURE_LINE_RE.match(line.strip()):
            # Feedback also scans the tail for failures. Quote ordinary ERROR logs.
            line = "| " + line
        tail.append(line)
    summary = "\n".join(dict.fromkeys(named)).encode("utf-8", "replace")
    output = ("\n".join(tail) + "\n").encode("utf-8", "replace")
    return {
        "verify_exit_code": 1,
        "verify_commands_run": index,
        "verify_failure_summary": accept_remote._summarize_verify_failure(index, summary),
        "verify_output_tail": accept_remote._verify_failure_tail(output),
    }


def _red_decision(result, output):
    if not output:
        return result
    fields = {key: value for key, value in result.decision.items() if key not in ("accepted", "reason")}
    fields.update(_verify_fields((fields.get("verify_commands_run") or 0) + 1, output))
    return accept_remote._remote_decision("verify_failed", failed_command=_CI_COMMAND, **fields)


def _failed_jobs(checks):
    """List the Python version (or None) and the id of each failed job, except macOS jobs."""
    jobs = []
    for check in checks:
        name, job_id = check.get("name"), check.get("databaseId")
        if (check.get("conclusion") == "FAILURE" and _positive_int(job_id)
                and isinstance(name, str) and "macos" not in name.lower()):
            version = _PY_VERSION.search(name)
            jobs.append((version and version.group(), job_id))
    return jobs


def _py312_narrowed_green(checks):
    """True when py3.12 completed green on fewer parts than py3.9 while only py3.9 failed."""
    failed = _failed_jobs(checks)
    if not failed or any(version != "py3.9" for version, _ in failed):
        return False
    py39_parts = set()
    py312_parts = set()
    py312_required = False
    py312_checks = []
    for check in checks:
        name = check.get("name")
        if not isinstance(name, str) or "macos" in name.lower():
            continue
        part = _PART_JOB.match(name)
        if part:
            if part.group(1) == "py3.9":
                py39_parts.add(int(part.group(2)))
            elif part.group(1) == "py3.12":
                py312_parts.add(int(part.group(2)))
        version = _PY_VERSION.search(name)
        if version and version.group() == "py3.12":
            py312_checks.append(check)
            if check.get("isRequired") is True:
                py312_required = True
    if not py312_parts or not py312_required or len(py312_parts) >= len(py39_parts):
        return False
    return all(
        check.get("status") == "COMPLETED" and check.get("conclusion") == "SUCCESS"
        for check in py312_checks
    )


def _failure_output(hosted, checks, deadline=float("inf"), *, require_agreement=False):
    """Join all failure excerpts, optionally requiring a shared test across Python versions."""
    output = []
    versions = {}
    for version, job_id in _failed_jobs(checks):
        names, part = _parse_failures(_read_log(hosted, job_id, deadline))
        output.extend(part)
        if require_agreement and version:
            for name in names:
                versions.setdefault(name, set()).add(version)
    if require_agreement and not any(len(found) >= 2 for found in versions.values()):
        return []
    return output


def _read_log(hosted, job_id, deadline):
    argv = ["gh", "api", f"repos/{hosted.repo}/actions/jobs/{job_id}/logs", "--hostname", hosted.host]
    flag = ["--allow-escape-sequences"]  # gh 2.97 needs it; an older gh does not know it.
    for extra in (flag, [], flag):
        _now_before(deadline)
        try:
            log = ship.read_command(argv + extra, "ci_log_unread", env=hosted.env)
            _now_before(deadline)
            if isinstance(log, str):
                return log
        except ship.Refused:
            continue
    print(f"workro: the log of CI job {job_id} could not be read", file=sys.stderr)
    return ""


def _parse_failures(log):
    """Return all test names and the failure excerpt used for feedback."""
    lines = [accept_remote._ANSI_ESCAPE_RE.sub("", _LOG_TIME.sub("", line)).rstrip()
             for line in log.lstrip("\ufeff").splitlines()]
    named = [index for index, line in enumerate(lines) if _NAMED_LINE.match(line)]
    if not named:
        return set(), []
    # A suite ERROR can precede the FAILURES header of a later serial pytest run.
    names = {lines[index].split(" - ", 1)[0] for index in named}
    start = next((index for index, line in enumerate(lines[:named[-1]]) if _REPORT_LINE.match(line)), named[0])
    return names, lines[start:named[-1] + 1]
