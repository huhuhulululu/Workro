"""Ship reviewed child PRs in journal order, then deploy the last merge."""

import json
import os
import time
from pathlib import Path

from . import entry, entry_bot_repo, ship
from .accept_core import _canonical_sha256, _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES, write_json
from .host_reservations import replay_activity
from .ledger import Ledger
from .plan_check import _spec_allowed_files

SIGNATURE_WAIT_SECONDS = 12 * 60 * 60
SIGNATURE_POLL_SECONDS = 60.0
MERGED_READ_FAILURES = 5  # Failed reads in a row after ship has confirmed the merge.
# A failed read is a missing observation. The wait reports it when the limit is reached.
_READ_FAILED = {"changed_files_incomplete", "api_failed", "signature_request_unverified"}
_SIGNATURE_PENDING = _READ_FAILED | {"awaiting_signature", "statuses_unverified", "comments_unverified",
                                     "pr_unverified", "merger_missing", "statuses_snapshot_unstable"}
SHIP_BUSY = "workro-ship: ship_busy"
_MAIN_MOVED = "workro-ship: main_moved"
_SHIP_TAG = "workro-ship: "
# Read failures attach a fixed kind as the trailing word; see ship.FINAL_KINDS and ship failure kinds.
_RETRY_KINDS = frozenset({"rate_limit", "server_error", "timeout", "network", "no_answer", "unreadable"})
_KIND_WORDS = _RETRY_KINDS | frozenset(ship.FINAL_KINDS)
# Writes and other failures without a kind may hide a real refusal; each reason is retried at most this many times in a row.
_RETRY_REASONS_NO_KIND = frozenset({
    "merge_failed", "merge_precheck_unverified", "status_write_failed", "gate_record_missing",
    "comment_unconfirmed", "gate_timeout",
})
_LIMITED_REASON_ATTEMPTS = 3
# These refusals never repeat, with or without a kind.
_SHIP_NEVER_RETRY = frozenset({
    "gate_failed", "required_check_failed", "dispatch_unconfirmed", "merge_tree_mismatch",
})
# Only these ship reasons may take a trailing failure kind, never free-text detail such as a denylist path.
_SHIP_READ_REASONS = frozenset({
    "api_failed", "pr_unverified", "merger_missing", "statuses_unverified", "checks_unverified",
    "run_binding_mismatch", "git_fetch_failed", "queued_head_not_open", "merge_unverified", "pr_head_mismatch",
    "pr_mismatch", "pr_not_open", "main_unconfirmed", "invalid_main", "ancestry_unverified", "diff_compute_failed",
    "checks_page_unverified", "squash_unverified", "merge_unconfirmed", "run_not_found", "changed_files_incomplete",
    "comment_unconfirmed", "merge_failed",
})
_monotonic = time.monotonic
_sleep = time.sleep


class _WaitExpired(Exception):
    pass


def _parse_ship_refusal(line):
    """Return reason, kind, and whether a trailing detail was present from a final workro-ship line."""
    if not line.startswith(_SHIP_TAG):
        return None, None, False
    body = line[len(_SHIP_TAG):]
    if not body:
        return None, None, False
    parts = body.split(None, 1)
    reason = parts[0]
    has_detail = len(parts) > 1
    kind = None
    if has_detail and reason in _SHIP_READ_REASONS and parts[1] in _KIND_WORDS:
        kind = parts[1]
    return reason, kind, has_detail


def _ship_busy_line(output, last_line):
    """True when ship asked to wait for the merge lock or for main to settle."""
    lines = output.splitlines()
    return last_line == SHIP_BUSY or (lines[-1] if lines else "") == _MAIN_MOVED


def _ship_retry_policy(output, last_line, *, limited_streak):
    """Return whether ship may be called again and which retry table matched."""
    if not last_line:
        return False, None
    if _ship_busy_line(output, last_line):
        return True, "busy"
    reason, kind, has_detail = _parse_ship_refusal(last_line)
    if reason is None:
        return False, None
    if reason in _SHIP_NEVER_RETRY:
        return False, None
    if kind in ship.FINAL_KINDS:
        return False, None
    if kind in _RETRY_KINDS:
        return True, "kind"
    if has_detail:
        return False, None
    if reason in _RETRY_REASONS_NO_KIND:
        return limited_streak < _LIMITED_REASON_ATTEMPTS, "limited"
    return False, None


def _github_quota_pause(repo, *, deadline, now, pause, mark_waited=None):
    """Pause for an exhausted GitHub quota, bounded by the phase deadline. None means use the ordinary pause."""
    try:
        doc = ship.Hosted(repo).api_endpoint("rate_limit", reason="api_failed")
    except (ship.Refused, ship.ReadFailed, OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(doc, dict):
        return None
    resources = doc.get("resources")
    if not isinstance(resources, dict):
        return None
    resets = []
    for name in ("core", "graphql"):
        block = resources.get(name)
        if not isinstance(block, dict) or block.get("remaining") != 0:
            continue
        reset = block.get("reset")
        if isinstance(reset, (int, float)):
            resets.append(reset)
    if not resets:
        return None
    wait_seconds = max(resets) + 5 - time.time()
    if wait_seconds <= 0:
        return None
    remaining = deadline - now()
    if remaining <= 0:
        return None
    if mark_waited is not None:
        mark_waited()
    pause(min(wait_seconds, remaining))
    return now() < deadline


def _pause_before_ship_retry(repo, reason, kind, *, deadline, now, pause, interval, wait, mark_waited=None):
    if kind == "rate_limit" or (kind is None and reason in _RETRY_REASONS_NO_KIND):
        quota = _github_quota_pause(repo, deadline=deadline, now=now, pause=pause, mark_waited=mark_waited)
        if quota is not None:
            return quota
    return wait()


def _limited_streak_before_policy(reason, kind, limited_streak, last_limited_reason):
    """Return the streak to use when checking the no-kind retry limit for this refusal."""
    if kind is not None or reason not in _RETRY_REASONS_NO_KIND:
        return limited_streak, last_limited_reason
    if reason != last_limited_reason:
        return 0, reason
    return limited_streak, last_limited_reason


def _pr_outcome(info, head):
    if (info.get("head") or {}).get("sha") != head:
        return "head_moved"
    if info.get("merged"):
        return "merged"
    if info.get("state") == "closed":
        return "pr_not_open"
    return None


def _signature_check(deps, repo, child, check_deadline):
    pr, head = child["pr"], child["head"]
    check_deadline()
    try:
        info = entry_bot_repo.pull_child(repo, child, deps)
    except entry.PhaseRefused as exc:
        if exc.reason == "pr_unverified":
            return None, exc.reason
        raise
    if outcome := _pr_outcome(info, head):
        return info, outcome
    check_deadline()
    response = deps.request_signature(repo, pr, head, child["risk"])
    return info, (response.get("state") if isinstance(response, dict) else None) or "signature_request_unverified"


def _verdicts(state_dir, repo, child):
    # workro-run names its review slots <child_run>-rev, with attempt/role/retry suffixes.
    binding = (repo, child["base_sha"], child["head"])
    receipts, approvals = {}, {}
    for _, event in replay_activity(Ledger(state_dir).read_events()):
        node, kind = event.get("node", ""), event.get("type")
        owner, separator, suffix = node.rpartition("-rev")
        if owner != child["child_run"] or not separator or (suffix and not suffix.startswith("-")):
            continue
        if kind == "receipt" and event.get("status") in ("before_submit_point", "backpressure"):
            continue
        if kind in ("submit", "reject", "unknown_submitted", "receipt"):
            approvals.pop(node, None)
            receipts.pop(node, None)
        if kind == "receipt" and event.get("node_type") == "review" and event.get("status") == "completed":
            if event.get("exit_code", 0) == 0 and event.get("report_path"):
                receipts[node] = event
        if kind != "accept":
            continue
        approvals.pop(node, None)
        receipt = receipts.get(node)
        if not receipt or any(k in event and k in receipt and receipt[k] != event[k] for k in ("repo", "attempt", "fence")):
            continue
        if (event.get("node_type") == "review" and event.get("status") == "accepted"
                and (event.get("repo"), event.get("commit"), event.get("sha")) == binding):
            approvals[node] = receipt["report_path"]
    return list(dict.fromkeys(approvals[node] for node in sorted(approvals)))


def _ship_record_exists(repo, child):
    # The parser gives the default state folder and Journal the file name. The placeholders are not used.
    args = ship.parse_args(["--repo", repo, "--pr", str(child["pr"]), "--head", child["head"], "--risk", "normal",
                            "--engine-state-dir", ".", "--verdict", ".", "--allowed-file", "."])
    # Journal reads a record that it finds, so it gets a folder that cannot hold one.
    name = ship.Journal(Path(os.devnull), args, None).path.name
    try:
        os.lstat(Path(args.state_dir) / _canonical_sha256(repo.lower()) / name)
    except FileNotFoundError:
        return False
    except OSError:
        pass  # Unknown is not absent: ship decides.
    return True


def _deploy(run_dir, repo, commit, deps, hosts):
    # Reserve before dispatch. An empty reservation is an interrupted deployment. Repeating it is safe:
    # the same commit gives the same result, and a deployment that still runs answers host_busy.
    receipt = run_dir / f"deploy-{commit}.json"
    try:
        receipt.touch(exist_ok=False)
    except FileExistsError:
        try:
            text = receipt.read_text(encoding="utf-8")
            answers = json.loads(text) if text else None
        except (OSError, ValueError, RecursionError):
            return "deploy_unconfirmed"
        if text:
            if not isinstance(answers, dict):
                return "deploy_unconfirmed"
            hosts.update(answers)
            return "ok"

    def record(name, answer):
        hosts[name] = dict(name=name, **answer)

    try:
        reason = deps.deploy(repo, commit, record)
    except (OSError, RuntimeError):
        return "deploy_unconfirmed"
    if reason == "ok":
        write_json(receipt, hosts)
    else:
        receipt.unlink()
    return reason


def run(
    run_dir: Path, journal: dict, *, deps,
    wait_seconds=None, poll_seconds=None, monotonic=None, sleep=None,
) -> dict:
    if journal["repo"] not in entry.GO_REPOS:
        return entry_bot_repo.run(run_dir, journal, deps=deps)
    repo, state_dir = journal["repo"], journal["state_dir"]
    children = [dict(child) for child in journal["children"]]
    merges = dict(journal["merges"])
    hosts = {answer["name"]: answer for answer in journal["hosts"]}
    fields = {"phase": "ship", "repo": repo}

    def finish(status, reason, command=""):
        if status == "refused" and not command:
            command = deps.resume_command()
        fields.update(state="succeeded" if status == "done" else status, reason=reason, resume_command=command or None)
        fields["hosts"] = [dict(label=h["name"], commit=h["commit"], drift=int(h["drift"]),
                               release_hash=h["release_sha256"] or "unknown") for h in hosts.values()]
        try:
            entry_bot_repo.add_links(fields, repo, children)
            deps.notify(run_dir, fields, journal["origin"], "status")
        except Exception:
            pass  # Notification delivery must not change the recorded phase outcome.
        updates = dict(merges=merges, hosts=list(hosts.values()))
        if children != journal["children"]:
            updates["children"] = children
        return dict(phase="ship", status=status, reason=reason, next_command=command, updates=updates)

    def check_later(children):
        for child in children:
            _, state = _signature_check(deps, repo, child, check_deadline)
            if state not in _SIGNATURE_PENDING and state not in ("signed", "merged"):
                fields.update(pr=child["pr"], head=child["head"])
                return state
        return None

    def check_deadline():
        # The limit bounds waits: a pull request that has not waited itself is still read and shipped.
        if waited and now() >= deadline:
            raise _WaitExpired

    def read_current(child):
        nonlocal wait_status, wait_reason
        info, state = _signature_check(deps, repo, child, check_deadline)
        if state in _SIGNATURE_PENDING:
            wait_status = "waiting"
            wait_reason = state if state in _READ_FAILED else "awaiting_signature"
        return info, state

    def finish_wait():
        return finish(wait_status, wait_reason, deps.resume_command())

    def _set_waited_true():
        nonlocal waited
        waited = True

    def wait():
        """Pause once. Return False when the limit shared by all waits of this phase is reached."""
        _set_waited_true()
        remaining = deadline - now()
        if remaining <= 0:
            return False
        pause(min(max(0.0, float(interval)), remaining))
        return now() < deadline

    def ship_args(child):
        """Return the arguments of ship and no reason, or no arguments and the reason."""
        risk, child_state_dir = child["risk"], child.get("engine_state_dir") or state_dir
        try:
            spec = json.loads(Path(child["spec"]).read_text(encoding="utf-8"))
            allowed = _spec_allowed_files(spec, child["spec"]) if isinstance(spec, dict) else []
            if not allowed:
                raise ValueError
        except (OSError, ValueError, RecursionError):
            return None, "invalid_spec"
        try:
            paths = _verdicts(child_state_dir, repo, child)
        except (OSError, ValueError):
            return None, "invalid_engine_ledger"
        if len(paths) < (len(HIGH_RISK_REVIEW_ROLES) if risk == "high" else 1):
            return None, "missing_verdict_file"
        argv = ["--repo", repo, "--pr", str(child["pr"]), "--head", child["head"], "--base-sha", child["base_sha"],
                "--risk", risk, "--engine-state-dir", child_state_dir]
        for name in allowed:
            argv.extend(["--allowed-file", name])
        for path in paths:
            argv.extend(["--verdict", path])
        return argv, None

    def confirm(argv):
        """Let ship check parent and tree of a merge that was read. Return the reason if it does not confirm."""
        nonlocal deadline
        limited_streak, last_limited_reason = 0, None
        mark_waited = lambda: _set_waited_true()
        while True:
            rc, output = deps.ship(argv)
            if not rc:
                return None
            lines = output.rstrip().splitlines()
            last_line = lines[-1] if lines else ""
            refused = f"ship_refused: {last_line}" if lines else "ship_refused"
            reason, kind, _has_detail = _parse_ship_refusal(last_line)
            streak, last_limited_reason = _limited_streak_before_policy(
                reason, kind, limited_streak, last_limited_reason)
            may_retry, mode = _ship_retry_policy(output, last_line, limited_streak=streak)
            if not may_retry:
                return refused
            if mode == "limited":
                limited_streak = streak + 1
                if limited_streak > _LIMITED_REASON_ATTEMPTS:
                    return refused
            elif mode != "busy":
                limited_streak, last_limited_reason = 0, None
            if deadline is None:
                deadline = started + max(0.0, float(limit))
            if not _pause_before_ship_retry(repo, reason, kind, deadline=deadline, now=now, pause=pause,
                                            interval=interval, wait=wait, mark_waited=mark_waited):
                return refused

    def read_after_ship(child, shipped):
        failures = 0
        while True:
            try:
                return entry_bot_repo.pull_child(repo, child, deps)
            except entry.PhaseRefused as exc:
                failures += 1
                if not shipped or exc.reason != "pr_unverified" or failures >= MERGED_READ_FAILURES:
                    raise
            pause(max(0.0, float(interval)))  # The count bounds this, not the deadline: the merge is done.

    commit = None
    deadline = None
    waited = False  # Whether the current pull request has waited in this phase.
    wait_status, wait_reason = "waiting", "awaiting_signature"
    now = _monotonic if monotonic is None else monotonic
    pause = _sleep if sleep is None else sleep
    limit = SIGNATURE_WAIT_SECONDS if wait_seconds is None else wait_seconds
    interval = SIGNATURE_POLL_SECONDS if poll_seconds is None else poll_seconds
    index = 0
    limited_streak, last_limited_reason = 0, None
    while index < len(children):  # A busy merge lock or a moved main repeats the same child from here.
        child = children[index]
        pr, head = child["pr"], child["head"]
        fields.update(pr=pr, head=head, merge_commit=None)
        try:
            started = now()
            info, signature = read_current(child)
            later = children[index + 1:]
            if signature in _SIGNATURE_PENDING or signature == "signed":
                # Ask the whole remaining wave before sleeping or shipping its first PR.
                if refusal := check_later(later):
                    return finish("refused", refusal)
                if later and signature == "signed":
                    info, signature = read_current(child)
            while signature in _SIGNATURE_PENDING:
                if deadline is None:
                    deadline = started + max(0.0, float(limit))
                if not wait():
                    return finish_wait()
                if refusal := check_later(later):
                    return finish("refused", refusal)
                info, signature = read_current(child)
            if signature == "signed":
                check_deadline()
        except _WaitExpired:
            return finish_wait()
        except entry.PhaseRefused as exc:
            return finish("refused", exc.reason, exc.next_command)
        if signature not in ("signed", "merged"):
            return finish("refused", signature)
        unconfirmed = False
        if signature == "signed":
            argv, refusal = ship_args(child)
            if refusal:
                return finish("refused", refusal)
            reship_pending = False
            merged_on_refresh = False
            while True:
                # Refreshing the wave and its evidence can exhaust the remaining wait.
                if waited and now() >= deadline:
                    return finish_wait()
                rc, output = deps.ship(argv)
                lines = output.rstrip().splitlines()
                last_line = lines[-1] if lines else ""
                reason, kind, _has_detail = _parse_ship_refusal(last_line)
                streak, last_limited_reason = _limited_streak_before_policy(
                    reason, kind, limited_streak, last_limited_reason)
                may_retry, mode = (_ship_retry_policy(output, last_line, limited_streak=streak)
                                   if rc else (False, None))
                try:
                    info = read_after_ship(child, not rc)
                except entry.PhaseRefused as exc:
                    if may_retry and exc.reason == "pr_unverified":
                        info = None
                    elif rc and not may_retry:
                        return finish("refused", f"ship_refused: {last_line}" if lines else "ship_refused")
                    else:
                        return finish("refused", exc.reason, exc.next_command)
                outcome = _pr_outcome(info, head) if info is not None else None
                if outcome == "merged":
                    break
                if not may_retry:
                    if rc:
                        return finish("refused", f"ship_refused: {last_line}" if lines else "ship_refused")
                    return finish("refused", "missing_merge")
                if outcome:
                    return finish("refused", outcome)
                wait_status, wait_reason = "refused", f"ship_refused: {last_line}"
                if mode == "limited":
                    limited_streak = streak + 1
                    if limited_streak > _LIMITED_REASON_ATTEMPTS:
                        return finish("refused", f"ship_refused: {last_line}" if lines else "ship_refused",
                                      deps.resume_command())
                elif mode != "busy":
                    limited_streak, last_limited_reason = 0, None
                if deadline is None:
                    deadline = started + max(0.0, float(limit))
                if not _pause_before_ship_retry(repo, reason, kind, deadline=deadline, now=now, pause=pause,
                                                interval=interval, wait=wait, mark_waited=_set_waited_true):
                    wait_status, wait_reason = "refused", f"ship_refused: {last_line}"
                    return finish_wait() if waited and now() >= deadline else finish("refused", wait_reason,
                                                                                     deps.resume_command())
                try:
                    info, signature = read_current(child)
                except _WaitExpired:
                    return finish_wait()
                except entry.PhaseRefused as exc:
                    return finish("refused", exc.reason, exc.next_command)
                try:
                    if refusal := check_later(later):
                        return finish("refused", refusal)
                except _WaitExpired:
                    return finish_wait()
                if signature == "merged":
                    merged_on_refresh = True
                    break
                if signature in _SIGNATURE_PENDING:
                    reship_pending = True
                    wait_status, wait_reason = "waiting", (
                        signature if signature in _READ_FAILED else "awaiting_signature")
                    break
                if signature != "signed":
                    return finish("refused", signature)
                argv, refusal = ship_args(child)
                if refusal:
                    return finish("refused", refusal)
            if reship_pending:
                continue
            unconfirmed = bool(rc) and not merged_on_refresh
        commit = _normalize_git_sha(info.get("merge_commit_sha"))
        if not commit:
            return finish("refused", "missing_merge")
        fields["merge_commit"] = commit
        if signature == "merged" and merges.get(str(pr)) != commit and _ship_record_exists(repo, child):
            argv, refusal = ship_args(child)
            if refusal:
                return finish("refused", refusal)
            unconfirmed = True
        # A busy retry shares the phase deadline with any PR and evidence reads.
        if unconfirmed and waited and now() >= deadline:
            return finish_wait()
        if unconfirmed and (refusal := confirm(argv)):
            return finish("refused", refusal)
        merges[str(pr)] = commit
        index += 1
        limited_streak, last_limited_reason = 0, None
        waited = False
        wait_status, wait_reason = "waiting", "awaiting_signature"

    if journal.get("deferred"):
        return finish("done", "wave_merged")
    if commit is None:
        return finish("done", "ok")
    reason = _deploy(run_dir, repo, commit, deps, hosts)
    if reason == "stops_at_merge":
        return finish("waiting", "deploy_by_hand", deps.deploy_command(commit))
    return finish("done" if reason == "ok" else "refused", reason)
