"""Admit repos whose own bot merges, and end their ship phase at the open pull requests."""

import time

from . import entry, entry_ship, policy, ship
from .accept_core import _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES

CHECK_WAIT_SECONDS = 3600
CHECK_POLL_SECONDS = 10
NO_CHECKS_CONFIRM_SECONDS = 60
_monotonic = time.monotonic
_sleep = time.sleep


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


def pull_child(repo, child, deps):
    info = deps.pull(repo, child["pr"])
    if not isinstance(info, dict):
        raise entry.PhaseRefused("pr_unverified", deps.resume_command())
    url = info.get("html_url")
    if isinstance(url, str) and url.strip():
        child["pr_url"] = url
    return info


def add_links(fields, repo, children):
    # The report has no link field, so its next step names the pull requests.
    if links := pr_links(repo, children):
        fields["next_step"] = " ".join(links)


def _pr_node_id(info):
    node_id = info.get("node_id")
    return node_id if isinstance(node_id, str) and node_id.strip() else None


def _check_label(name):
    if not isinstance(name, str):
        return ""
    return "".join(ch for ch in name if ch not in "\n\r\t" and (ch == " " or ord(ch) >= 32))


def _checks_failed_reason(names):
    labels = sorted({label for name in names if (label := _check_label(name).strip())})
    body = ", ".join(labels)
    if len(body) > 300:
        body = body[:300]
    return f"checks_failed:{body}"


def _classify_checks(checks):
    red_names, pending = [], False
    for check in checks:
        kind = check.get("__typename")
        if kind == "StatusContext":
            state, name = check.get("state"), check.get("context") or ""
            if state == "SUCCESS":
                continue
            if state in ("PENDING", "EXPECTED"):
                pending = True
                continue
            red_names.append(name)
            continue
        if kind != "CheckRun":
            raise ship.Refused("checks_unverified")
        name = check.get("name") or ""
        if check.get("status") != "COMPLETED":
            pending = True
            continue
        if check.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            continue
        red_names.append(name)
    if red_names:
        return "red", red_names
    if pending:
        return "pending", []
    return "green", []


def _read_checks(hosted, head, pr_node_id):
    def read():
        return list(hosted.check_contexts(head, pr_node_id))

    return hosted.repeat(read)


def _wait_until(deadline, interval, reason, hosted, probe):
    with hosted.read_deadline(deadline):
        while True:
            if probe():
                return
            remaining = deadline - _monotonic()
            ship.require(remaining > 0, reason)
            _sleep(min(interval, remaining))


def _pull_outcome(info, head, merges, journal):
    if (info.get("head") or {}).get("sha") != head:
        return "head_moved", dict(merges=journal["merges"])
    if info.get("merged"):
        commit = _normalize_git_sha(info.get("merge_commit_sha"))
        if not commit:
            return "missing_merge", None
        return "merged", commit
    if info.get("state") != "open":
        return "pr_not_open", None
    return None, None


def _await_open_pr_checks(repo, open_prs, *, deps, finish, merges, journal, tick):
    """Wait for hosted checks on still-open pull requests. Return a phase dict, or None and no_checks_all."""
    hosted = ship.Hosted(repo)
    hosted.interval = CHECK_POLL_SECONDS
    deadline = tick() + CHECK_WAIT_SECONDS
    empty_since = {child["pr"]: None for child, _ in open_prs}
    saw_check_activity = False
    read_ok = False
    no_checks_all = False

    def open_count():
        return sum(1 for child, _ in open_prs if str(child["pr"]) not in merges)

    def probe():
        nonlocal saw_check_activity, read_ok, no_checks_all
        if not open_count():
            no_checks_all = False
            return True
        red_names = []
        need_wait = False
        confirmed_empty = 0
        for child, pr_node_id in open_prs:
            pr, head = child["pr"], child["head"]
            if str(pr) in merges:
                continue
            try:
                info = pull_child(repo, child, deps)
            except entry.PhaseRefused:
                raise
            outcome, extra = _pull_outcome(info, head, merges, {"merges": merges})
            if outcome == "head_moved":
                merges.clear()
                merges.update(journal["merges"])
                raise entry.PhaseRefused("head_moved", deps.resume_command())
            if outcome == "pr_not_open":
                raise entry.PhaseRefused("pr_not_open", deps.resume_command())
            if outcome == "merged":
                if not extra:
                    raise entry.PhaseRefused("missing_merge", deps.resume_command())
                merges[str(pr)] = extra
                continue
            if not pr_node_id:
                need_wait = True
                continue
            try:
                checks = _read_checks(hosted, head, pr_node_id)
            except ship.Refused:
                need_wait = True
                continue
            read_ok = True
            if not checks:
                since = empty_since[pr]
                if since is None:
                    empty_since[pr] = tick()
                    need_wait = True
                elif tick() - since >= NO_CHECKS_CONFIRM_SECONDS:
                    confirmed_empty += 1
                else:
                    need_wait = True
                continue
            empty_since[pr] = None
            saw_check_activity = True
            state, bad = _classify_checks(checks)
            if state == "red":
                red_names.extend(bad)
            elif state == "pending":
                need_wait = True
        if not open_count():
            no_checks_all = False
            return True
        if red_names:
            raise entry.PhaseRefused(_checks_failed_reason(red_names), deps.resume_command())
        still = open_count()
        if need_wait:
            return False
        no_checks_all = confirmed_empty == still and still > 0 and not saw_check_activity
        return True

    try:
        _wait_until(deadline, CHECK_POLL_SECONDS, "checks_timeout", hosted, probe)
    except ship.Refused as exc:
        if str(exc) == "checks_timeout":
            reason = "checks_unverified" if not read_ok else "checks_timeout"
            return finish("waiting", reason, deps.resume_command())
        raise
    except entry.PhaseRefused as exc:
        return finish("refused", exc.reason, exc.next_command or deps.resume_command())
    return None, no_checks_all


def run(run_dir, journal, *, deps, monotonic=None, sleep=None):
    tick = monotonic or _monotonic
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

    still_open = False
    open_prs = []
    for child in children:
        pr, head = child["pr"], child["head"]
        fields.update(pr=pr, head=head, merge_commit=None)
        try:
            info = pull_child(repo, child, deps)
        except entry.PhaseRefused as exc:
            return refuse(exc.reason)
        merged = info.get("merged")
        if not merged and info.get("state") != "open":
            return refuse("pr_not_open")
        if (info.get("head") or {}).get("sha") != head:
            # Discard merges observed during this pass, keeping those already recorded.
            merges = journal["merges"]
            return refuse("head_moved")
        if merged:
            commit = _normalize_git_sha(info.get("merge_commit_sha"))
            if not commit:
                return refuse("missing_merge")
            merges[str(pr)] = fields["merge_commit"] = commit
            continue
        try:
            verdicts = entry_ship._verdicts(child.get("engine_state_dir") or journal["state_dir"], repo, child)
        except (OSError, ValueError):
            return refuse("invalid_engine_ledger")
        if len(verdicts) < (len(HIGH_RISK_REVIEW_ROLES) if child["risk"] == "high" else 1):
            return refuse("missing_verdict_file")
        still_open = True
        open_prs.append((child, _pr_node_id(info)))

    prs_open_reason = "prs_open"

    if open_prs:
        outcome = _await_open_pr_checks(
            repo, open_prs, deps=deps, finish=finish, merges=merges, journal=journal, tick=tick,
        )
        if isinstance(outcome, dict):
            return outcome
        _, no_checks_all = outcome
        if no_checks_all:
            prs_open_reason = "prs_open: no checks"
        still_open = any(str(child["pr"]) not in merges for child, _ in open_prs)

    if not journal["deferred"]:
        return finish("done", prs_open_reason)
    if still_open:
        return finish("waiting", "awaiting_bot_merge", deps.resume_command())
    return finish("done", "wave_merged")