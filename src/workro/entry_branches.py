"""Delete the remote branches that a landed run no longer needs."""
import fcntl
import random
import shutil
import sys

from . import cli, dispatch, entry_sweep, exec_local, host_reservations, plan_check, ship


def delete_branches(deps):
    """Clean one landed run whose branches are left. A random one, so that a run that always fails holds up no other."""
    try:
        for run in sorted(entry_sweep._run_folders(deps.read_state_dirs(), deps.default_entry_dir()), key=lambda _: random.random()):
            marker, home, journal = run / "branches-deleted", run / "branches-git", cli._go_journal(run.parent.parent, run.name)
            prs = {str(child["pr"]) for child in journal.get("children") or ()}
            if journal.get("status") != "done" or not prs or prs - set(journal["merges"]) or marker.exists():
                continue
            with open(run / "journal.json") as lock:  # Two scans can pick the same run.
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    _delete_branches(run, home, journal)
                finally:
                    shutil.rmtree(home, ignore_errors=True)
                return marker.touch()
    except Exception as exc:
        print(f"workro go: could not delete remote branches ({type(exc).__name__}: {exc})", file=sys.stderr)


def _delete_branches(run, home, journal):
    """Delete each branch that is still at its recorded commit, if that commit is kept elsewhere."""
    reason, tips = f"branches_unverified: {run.name}", {}
    for row in (row for path in entry_sweep._engines(run) for row in host_reservations._read_ledger_events_readonly(str(path))):
        if (row["type"], row.get("status")) == ("receipt", "completed") and row.get("commit"):
            tips[row.get("branch") or ""] = row["commit"]
        elif row["type"] == "pr_opened":  # No row names the branch of the early pull request.
            tips[dispatch.default_branch_for_node(row["node"]) + "-pr"] = row["sha"]
    # GitHub closes an open pull request that loses its head or its base branch.
    used = {row[side]["ref"] for row in ship.Hosted(journal["repo"]).pages("pulls?state=open", reason) for side in ("head", "base")}
    url = (config := exec_local.load_local_exec_config()).repo_push_urls[journal["repo"]]
    home.mkdir(0o700, exist_ok=True)  # A killed scan can have left it.
    options, env, error = plan_check.git_remote_opts(url, config.push_credential, {}, str(home), (str(home),))
    ship.require(not error, error)
    git = lambda *args: ship.command(["git", "-C", str(home), "-c", "protocol.ext.allow=never", *options, *args], reason,
                                     env=dict(env, LC_ALL="C"), timeout=60).split()
    git("init", "-q", "--bare")
    git("fetch", "-q", "--no-tags", "--filter=tree:0", "--", url,
        *(f"refs/pull/{child['pr']}/head:refs/kept/{child['pr']}" for child in journal["children"]))
    kept = set(git("rev-list", "--glob=refs/kept/*"))  # A writer commit outside these heads never landed.
    gone = {name: tip for name, tip in tips.items() if name.startswith(("workro/rev-", "workro/revu-"))  # Only rv- has more than the run folder.
            or tip in kept and name.startswith(("workro/", "claude/"))}
    refs = {f"refs/heads/{name}": tip for name, tip in gone.items() if name not in used}
    try:
        if refs:  # The remote refuses a branch that has moved or is gone, and deletes the others.
            git("push", "--porcelain", "--no-verify", *(f"--force-with-lease={ref}:{tip}" for ref, tip in refs.items()),
                "--", url, *(f":{ref}" for ref in refs))
    except ship.CommandFailed as exc:
        ship.require(b"\nDone\n" in exc.result.stdout and b"[remote " not in exc.result.stdout, reason)
    ship.require(len(refs) == len(gone), f"branches_in_use: {run.name}")  # Ask again when that pull request is closed.
