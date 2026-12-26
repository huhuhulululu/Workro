"""Delete the remote branches of a landed run, each only while its recorded commit is kept elsewhere."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import random

from . import dispatch, entry, entry_bot_repo, entry_parts, entry_sweep, exec_local, host_reservations, plan_check, ship
from .accept_core import _normalize_git_sha, default_runner

_GIT_LIMIT_S = 60


def _landed(journal):
    repo, children, merges = journal.get("repo"), journal.get("children"), journal.get("merges")
    if repo in entry.GO_REPOS:
        repo_ok = True
    else:
        bot_merged, refusal = entry_bot_repo.decide(repo)
        repo_ok = bot_merged and refusal is None
    return (repo_ok and journal.get("status") == "done"
            and isinstance(children, list) and bool(children) and isinstance(merges, dict)
            and all(type(child.get("pr")) is int and child["pr"] > 0 and str(child["pr"]) in merges
                    for child in children))


def _tips(directory):
    """Map each branch that the ledgers of a run name to the commit that they recorded for it."""
    tips = {}
    for engine in entry_sweep._engines(directory):
        for row in host_reservations._read_ledger_events_readonly(str(engine), ignore_fragment=True):
            if row["type"] == "receipt" and row.get("status") == "completed":
                branch, commit = row.get("branch"), row.get("commit")
            elif row["type"] == "pr_opened":
                branch, commit = dispatch.default_branch_for_node(row["node"]) + "-pr", row.get("sha")
            else:
                continue
            # An empty commit in a lease would not mean "at this commit".
            commit = _normalize_git_sha(commit)
            if commit and isinstance(branch, str) and branch.startswith(("workro/", "claude/")):
                tips[branch] = commit
    return tips


def _delete(directory, folder, journal):
    """Delete what may go. Return the branches that only an open pull request still holds."""
    tips, repo = _tips(directory), journal["repo"]
    pulls = ship.Hosted(repo).pages("pulls?state=open", "pulls_unverified")
    used = {pull[side]["ref"] for pull in pulls for side in ("head", "base")}
    cfg = exec_local.load_local_exec_config()
    url = cfg.repo_push_urls[repo]
    options, env, error = plan_check.git_remote_opts(url, cfg.push_credential, {}, str(folder),
                                                     (*cfg.repos.values(), str(folder)))
    if error:
        raise OSError(errno.EACCES, error)

    def git(*args):
        command = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}", *options, *args]
        return default_runner(command, cwd=str(folder), env=dict(env, LC_ALL="C"), timeout=_GIT_LIMIT_S)

    def checked(*args):
        result = git(*args)
        if result.returncode != 0:
            raise OSError(errno.EIO, f"git {args[0]} failed")
        return result.stdout

    checked("init", "-q", "--bare")
    heads = {f"refs/pull/{child['pr']}/head": f"refs/kept/{child['pr']}" for child in journal["children"]}
    # Maintenance in the background would write into a folder that is about to go.
    checked("fetch", "-q", "--no-tags", "--filter=tree:0", "--no-write-fetch-head", "--no-recurse-submodules",
            "--no-auto-maintenance", "--", url, *(f"+{head}:{ref}" for head, ref in heads.items()))
    kept = set(checked("rev-list", *heads.values()).split())
    ready = {branch: commit for branch, commit in tips.items()
             if branch.startswith(("workro/rev-", "workro/revu-")) or commit in kept}
    refs = {f"refs/heads/{branch}": commit for branch, commit in ready.items() if branch not in used}
    # A stop can arrive while the scan reads pull requests and fetches their heads.
    if entry_parts.stopped(directory):
        raise OSError(errno.ECANCELED, "run stopped")
    if refs:
        lines = git("push", "--porcelain", "--no-verify", *(f"--force-with-lease={ref}:{commit}" for ref, commit in refs.items()),
                    "--", url, *(f":{ref}" for ref in refs)).stdout.splitlines()
        # Git exits with 1 also when only a lease refused, for a branch that moved or is gone. A push that was cut
        # over HTTPS prints Done too, but no line for any branch.
        if sum(line.startswith("-\t") or line.endswith("[rejected] (stale info)") for line in lines) != len(refs):
            raise OSError(errno.EIO, "git push failed")
    return used.intersection(ready)


def _clean(directory, journal):
    folder = directory / "branches-git"
    folder.mkdir(exist_ok=True)  # A killed scan can have left it.
    try:
        held = _delete(directory, folder, journal)
    finally:
        entry_sweep._delete_folder(folder)
    if held:
        raise OSError(errno.EBUSY, "an open pull request uses one")
    (directory / "branches-deleted").touch()


def delete_branches(deps):
    """Clean at most five landed runs. Never raise."""
    try:
        state_dirs = deps.read_state_dirs()
    except Exception:
        return  # delete_scratch has just printed the line for a registry that cannot be read.
    what = "branches"
    try:
        folders = entry_sweep._run_folders(state_dirs, deps.default_entry_dir())
        cfg = exec_local.load_local_exec_config()
        # In a fixed order, a run that always fails would hold up all others.
        slots = 0
        for directory in random.sample(folders, len(folders)):
            if slots >= 5:
                break
            try:
                stream = open(directory / "journal.json", encoding="utf-8")
            except OSError:
                continue  # The scan itself reports a journal that it cannot read.
            with stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    journal = json.load(stream)
                    repo = journal.get("repo")
                    if repo not in entry.GO_REPOS:
                        _, refusal = entry_bot_repo.decide(repo)
                        if refusal is not None or not cfg.repo_push_urls.get(repo):
                            continue
                    if (not _landed(journal) or (directory / "branches-deleted").exists()
                            or entry_parts.stopped(directory)):
                        continue
                except entry_sweep._READ_ERRORS:
                    continue  # Another scan cleans this run, or the journal is damaged.
                what = f"{directory.name} branches"
                slots += 1
                try:
                    _clean(directory, journal)
                except Exception as exc:
                    entry_sweep._scratch_kept(what, exc)
    except Exception as exc:
        entry_sweep._scratch_kept(what, exc)
