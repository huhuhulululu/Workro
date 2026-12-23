"""Admit repos whose own bot merges, and end their ship phase at the open pull requests."""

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


def run(run_dir, journal, *, deps):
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

    if not journal["deferred"]:
        return finish("done", "prs_open")
    if still_open:
        return finish("waiting", "awaiting_bot_merge", deps.resume_command())
    return finish("done", "wave_merged")
