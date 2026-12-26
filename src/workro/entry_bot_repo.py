"""Admit repos whose own bot merges, and end their ship phase at the open pull requests."""

import os
import re
import time

from . import entry, entry_ship, policy, ship
from .accept_core import _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES


def decide(repo):
    """Return (bot_merged, refusal reason or None). A workflow repo skips the policy read."""
    if repo in entry.GO_REPOS:
        return False, None
    merged, reason, _ = policy.load_repo_policy_checked()
    if merged is None:
        # The loader rejects a non-boolean flag as an unreadable policy. Name the flag instead.
        try:
            repos = policy.read_config_object(policy.resolve_config_dir() / "repo-policy.json").get("repos")
        except (OSError, ValueError, TypeError, RuntimeError):
            return False, reason
        row = repos.get(repo) if isinstance(repos, dict) else None
        if isinstance(row, dict) and "no_self_merge" in row and type(row["no_self_merge"]) is not bool:
            return False, "bot_repo_flag_not_bool"
        return False, reason
    row = merged["repos"].get(repo)
    if row is None:
        return False, policy.POLICY_REPO_MISSING_REASON
    if "no_self_merge" not in row:
        return False, "bot_repo_flag_missing"
    if row["no_self_merge"] is not True:
        return False, "bot_repo_flag_false"
    level = policy.classify_repo_policy(repo, merged)
    if not level.ok:
        return False, level.reason
    return (True, None) if level.policy_level in ("local_only", "normal") else (False, "bot_repo_level_not_enabled")


def pr_links(repo, children):
    return [child.get("pr_url") or f"https://{ship.Hosted(repo).host}/{repo}/pull/{child['pr']}" for child in children]


def _keep_merge_time(child, info):
    merged_at = info.get("merged_at")
    if info.get("merged") is True and isinstance(merged_at, str) and merged_at.strip():
        child["merged_at"] = merged_at


def pull_child(repo, child, deps):
    info = deps.pull(repo, child["pr"])
    if not isinstance(info, dict):
        raise entry.PhaseRefused("pr_unverified", deps.resume_command())
    url = info.get("html_url")
    if isinstance(url, str) and url.strip():
        child["pr_url"] = url
    _keep_merge_time(child, info)
    return info


def add_links(fields, repo, children):
    # The report has no link field, so its next step names the pull requests.
    if links := pr_links(repo, children):
        fields["next_step"] = " ".join(links)


def _clean_name(name):
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", "", name)


def _workflow_name(check):
    try:
        name = check["checkSuite"]["workflowRun"]["workflow"]["name"]
    except (KeyError, TypeError):
        return None
    return name if isinstance(name, str) and name else None


def _no_machine(hosted, head, check, proven):
    job_id, name = check.get("databaseId"), check["name"]
    if type(job_id) is not int or job_id <= 0:
        return False
    key = (job_id, head, name)
    if key in proven:
        return True
    try:
        job = hosted.api(f"actions/jobs/{job_id}", reason="checks_unverified")
        ok = (isinstance(job, dict) and type(job["id"]) is int and job["id"] == job_id
              and job["head_sha"] == head and job["name"] == name
              and job["status"] == "completed" and job["conclusion"] == "cancelled"
              and job["steps"] == []
              and (job["runner_id"] is None or (type(job["runner_id"]) is int and job["runner_id"] == 0))
              and job["runner_name"] in (None, ""))
    except (ship.Refused, KeyError):
        return False
    if ok:
        proven.add(key)
    return ok


def _check_state(hosted, head, node_id, red, missing, proven):
    ship.require(isinstance(node_id, str) and node_id.strip(), "checks_unverified")
    state, green, cancelled = "empty", set(), []
    for check in hosted.check_contexts(head, node_id):
        if check["__typename"] == "CheckRun":
            pending = check["status"] != "COMPLETED"
            if not pending:
                workflow = _workflow_name(check)
                if check["conclusion"] in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                    if check["conclusion"] == "SUCCESS" and workflow is not None:
                        green.add((check["name"], workflow))
                elif check["conclusion"] == "CANCELLED" and _no_machine(hosted, head, check, proven):
                    cancelled.append((check["name"], workflow))
                else:
                    red.add(_clean_name(check["name"]))
        else:
            ship.require(check["__typename"] == "StatusContext", "checks_unverified")
            pending = check["state"] in ("PENDING", "EXPECTED")
            if not pending and check["state"] != "SUCCESS":
                red.add(_clean_name(check["context"]))
        state = "pending" if pending or state == "pending" else "green"
    missing.update(_clean_name(name) for name, workflow in cancelled if (name, workflow) not in green)
    return "no_machine" if state == "green" and missing else state


def _actions_off(hosted):
    try:
        # An explicit timeout makes this one try without a repeat.
        answer = hosted.api("actions/permissions", reason="checks_unverified", timeout=30)
    except ship.Refused:
        return False
    return isinstance(answer, dict) and answer.get("enabled") is False


def run(run_dir, journal, *, deps):
    deadline = time.monotonic() + 3600
    repo, merges = journal["repo"], dict(journal["merges"])
    _, refusal = decide(repo)
    if refusal:
        return dict(entry._refused("ship", refusal), next_command=deps.resume_command())
    children = [dict(child) for child in journal["children"]]
    fields = {"phase": "ship", "repo": repo}

    def finish(status, reason, command=""):
        fields.update(state="succeeded" if status == "done" else status, reason=reason, resume_command=command or None)
        try:
            add_links(fields, repo, children)
            deps.notify(run_dir, fields, journal["origin"], "status")
        except Exception:
            pass  # Notification delivery must not change the recorded phase outcome.
        return dict(phase="ship", status=status, reason=reason, next_command=command,
                    updates=dict(merges=merges, children=children))

    def refuse(reason):
        return finish("refused", reason, deps.resume_command())

    def inspect_pull(child):
        nonlocal merges
        pr, head = child["pr"], child["head"]
        fields.update(pr=pr, head=head, merge_commit=None)
        info = pull_child(repo, child, deps)
        merged = info.get("merged")
        if not merged and info.get("state") != "open":
            raise entry.PhaseRefused("pr_not_open")
        if (info.get("head") or {}).get("sha") != head:
            # Discard merges observed during this pass, keeping those already recorded.
            merges = journal["merges"]
            raise entry.PhaseRefused("head_moved")
        if merged:
            commit = _normalize_git_sha(info.get("merge_commit_sha"))
            if not commit:
                raise entry.PhaseRefused("missing_merge")
            merges[str(pr)] = fields["merge_commit"] = commit
        else:
            return info

    open_nodes = {}
    for child in children:
        try:
            info = inspect_pull(child)
        except entry.PhaseRefused as exc:
            return refuse(exc.reason)
        if info is None:
            continue
        try:
            verdicts = entry_ship._verdicts(child.get("engine_state_dir") or journal["state_dir"], repo, child)
        except (OSError, ValueError):
            return refuse("invalid_engine_ledger")
        if len(verdicts) < (len(HIGH_RISK_REVIEW_ROLES) if child["risk"] == "high" else 1):
            return refuse("missing_verdict_file")
        open_nodes[child["pr"]] = info.get("node_id")

    empty_since, states, no_machine, proven = {}, set(), set(), set()
    switch_read = False

    def probe():
        nonlocal switch_read
        states.clear()
        no_machine.clear()
        failed, lists = set(), set()
        for child in children:
            pr = child["pr"]
            if pr not in open_nodes:
                continue
            red, missing = set(), set()
            try:
                state = _check_state(hosted, child["head"], open_nodes[pr], red, missing, proven)
            except (ship.Refused, KeyError, TypeError, IndexError, AttributeError):
                state = "unverified"
            if state in ("green", "pending", "no_machine") or red:
                empty_since.pop(pr, None)
            # Recheck the PR even on pr_head_mismatch, and before accepting its checks.
            try:
                info = inspect_pull(child)
            except entry.PhaseRefused as exc:
                if exc.reason != "pr_unverified":
                    raise
                state = "unverified"
            else:
                if info is None:
                    del open_nodes[pr]
                    continue
                open_nodes[pr] = info.get("node_id")
            failed.update(red)
            if state == "no_machine":
                no_machine.update(missing)
            lists.add(state)
            if state == "empty":
                now = time.monotonic()
                if now - empty_since.setdefault(pr, now) < 60:
                    state = "pending"
            states.add(state)
        if failed:
            raise entry.PhaseRefused(("checks_failed:" + ", ".join(sorted(failed)))[:300])
        if states <= {"green", "empty"}:
            return "prs_open: no checks" if states == {"empty"} else "prs_open"
        # Without Actions no workflow can report, and no open pull request shows another reporter.
        if lists == {"empty"} and not switch_read:
            switch_read = True
            if _actions_off(hosted):
                return "prs_open: no checks"

    reason = "prs_open"
    if open_nodes:
        hosted = ship.Hosted(repo)
        hosted.interval = 10  # The pause before a failed read is repeated.
        try:
            reason = hosted.wait(probe, deadline, 30, "checks_timeout")
        except ship.Refused:
            if "unverified" in states:
                reason = "checks_unverified"
            elif "pending" not in states and no_machine:
                reason = ("checks_no_machine:" + ", ".join(sorted(no_machine)))[:300]
            else:
                reason = "checks_timeout"
            return finish("waiting", reason, deps.resume_command())
        except entry.PhaseRefused as exc:
            return refuse(exc.reason)

    if not journal["deferred"]:
        return finish("done", reason)
    if open_nodes:
        return finish("waiting", "awaiting_bot_merge", deps.resume_command())
    return finish("done", "wave_merged")


_HANDED_IN = "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
_MERGE_SCAN_AGE = 14 * 24 * 3600
_MERGE_READ_LIMIT = 20


def _merge_scan_fresh(directory):
    try:
        return (directory / "journal.json").stat().st_mtime >= time.time() - _MERGE_SCAN_AGE
    except OSError:
        return False


def _children_fully_merged(journal):
    children = journal.get("children") or []
    if not children:
        return False
    merges = journal.get("merges") or {}
    return all(str(child.get("pr")) in merges for child in children)


def _part_landed_told(doc):
    return dict(phase=doc["phase"], status=doc["status"], reason=doc["reason"], note="landed")


def _eligible_record_merges(directory, journal):
    if journal.get("repo") in entry.GO_REPOS:
        return False
    if (journal.get("phase"), journal.get("status")) != ("ship", "done"):
        return False
    if not _merge_scan_fresh(directory):
        return False
    if decide(journal["repo"])[1] is not None:
        return False
    if entry.outcome(journal, journal) != _HANDED_IN:
        return False
    return True


def _record_merges_updates(journal, pull):
    """Return journal fields to write, or None when nothing may change."""
    from . import entry_parts

    if journal.get("parts"):
        parts_told = dict(journal.get("parts_told") or {})
        changed = False
        for name, folder in entry_parts.folders(journal).items():
            try:
                doc = entry_parts._read_journal(folder)
                if doc is None or (doc.get("phase"), doc.get("status")) != ("ship", "done"):
                    continue
                if not _children_fully_merged(doc):
                    continue
                told = _part_landed_told(doc)
            except Exception:
                continue  # A damaged part keeps its note and does not hold up the others.
            if parts_told.get(name) != told:
                parts_told[name] = told
                changed = True
        return dict(parts_told=parts_told) if changed else None
    if not journal.get("children"):
        return None
    work = dict(journal, merges=dict(journal.get("merges") or {}))
    children = [dict(child) for child in journal["children"]]
    answers = {}

    def keep(repo, pr):
        answers[pr] = pull(repo, pr)
        return answers[pr]

    commits, _ = entry_parts._landing(work, keep)
    if commits is None:
        return None
    for child in children:
        _keep_merge_time(child, answers.get(child["pr"], {}))
    merges = {str(child["pr"]): commit for child, commit in zip(children, commits)}
    return dict(merges=merges, children=children)


def _write_merged_journal(deps, directory, journal, updates):
    from . import entry_sweep, entry_wait, notify

    merged = dict(journal, **updates)
    result = {key: merged.get(key, "") for key in ("phase", "status", "reason", "next_command")}
    path = directory / "journal.json"
    with deps.lock(directory) as lock:
        if lock.refusal is not None or not entry_sweep._locks_free(directory, locked=True):
            return False
        if journal != entry_wait._read_regular_json(path):
            return False
        # Keep the age of the journal: a renewed one would send an expired failed letter again.
        before = path.stat()
        entry._write_json(path, merged)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        notify.write_report(directory, entry._report_fields(merged, result))
    return True


def record_merges(folders, deps):
    """After bot merges, record landing on finished runs that still say handed in. Never affect the sweep result."""
    from . import entry_parts, entry_sweep, entry_wait

    reads, stop = 0, False

    def pull(repo, pr):
        nonlocal reads, stop
        if stop or reads >= _MERGE_READ_LIMIT:
            stop = True
            raise ship.Refused("merge_scan_limit")
        reads += 1
        try:
            return deps.pull(repo, pr)
        except Exception:
            stop = True
            raise

    for directory in folders:
        if stop:
            break
        try:
            if entry_parts.stopped(directory) or entry_sweep._observe_run_lock(directory) != "not_held":
                continue
            journal = entry_wait._read_regular_json(directory / "journal.json")
            if not _eligible_record_merges(directory, journal):
                continue
            updates = _record_merges_updates(journal, pull)
            if updates:
                _write_merged_journal(deps, directory, journal, updates)
        except Exception:
            continue  # A local fault costs only this folder. pull() sets stop for a failed read or the limit.
