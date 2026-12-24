"""Land two to four reviewed pull requests as one batch: one pull request, one gate, one merge.

ship calls this under repo.lock, and only the call that built a batch may merge it. A batch that ends
without a merge is closed, either by its own call or by the next call of ship that may merge.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from types import SimpleNamespace

from . import accept_core, accept_policy, batch_proof, exec_local, ship, signature_request

SIGNATURE_SECONDS = 20 * 60  # How long the signature may take once the gate and the checks are green.
SIGNATURE_POLL_SECONDS = 30
UNREAD = "pr_unverified"  # A caller of ship waits on this reason when the kind of the failure may pass.
RIGHT_MISSING = "batch_right_missing"
NO_RIGHT = re.compile(r"permission|protected branch|hook declined|\bGH0\d\d\b|\bscope\b|not granted|not accessible", re.I)


def kind_of(exc):
    return exc.detail if isinstance(exc, ship.ReadFailed) else "unreadable"


def batches(hosted, state):
    """List the pull requests of this repository in this state whose head is the branch of a batch."""
    try:
        rows = hosted.pages(f"pulls?state={state}", UNREAD)
        for row in rows:
            ship.require(row["state"] == state and type(row["number"]) is int and row["number"] > 0, UNREAD)
        return [row for row in rows if ship.is_batch(hosted.repo, row)]
    except (ship.Refused, KeyError, TypeError, AttributeError) as exc:
        raise ship.ReadFailed(UNREAD, kind_of(exc)) from None


def close(hosted, number):
    """Close the pull request of a batch. Return False if it was merged or closed before."""
    row = hosted.api(f"pulls/{number}", reason=UNREAD)
    ship.require(row["number"] == number and row["state"] in ("open", "closed"), UNREAD)
    if row["state"] == "closed" or not ship.is_batch(hosted.repo, row):
        return False
    # Closing twice does no harm, so this write is repeated like a read.
    row = hosted.repeat(lambda timeout: hosted.api(f"pulls/{number}", {"state": "closed"}, reason=UNREAD,
                                                   timeout=timeout, method="PATCH"))
    ship.require(row["number"] == number and row["state"] == "closed", UNREAD)
    return True


def close_open(hosted):
    """Close every batch that a dead call left open. No other call carries one on."""
    for row in batches(hosted, "open"):
        try:
            if close(hosted, row["number"]):
                print(f"workro-ship: batch_closed #{row['number']}", file=sys.stderr)
        except (ship.Refused, KeyError, TypeError, AttributeError) as exc:
            kind = kind_of(exc)
            print(f"workro-ship: batch_still_open #{row['number']} {kind}", file=sys.stderr)
            # A person can close it too, so the caller may wait whatever the kind is.
            raise ship.ReadFailed(UNREAD, "no_answer" if kind in ship.FINAL_KINDS else kind) from None


@contextmanager
def naming(task):
    """Put the number of the pull request in front of the detail of a refusal."""
    try:
        yield
    except ship.Refused as exc:
        raise ship.Refused(str(exc), detail=f"#{task.pr} {exc.detail}".rstrip()) from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise ship.Refused("ship_unverified", detail=f"#{task.pr}") from None


MEMBER_REVIEW = """
query($owner:String!, $name:String!, $pr:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) { headRefOid isDraft reviewThreads(first:100) { totalCount nodes { isResolved } } }
  }
}
"""


def check_member(hosted, engine, task):
    ship.refuse_landed(hosted, engine, [task])
    if (Path(task.engine_state_dir).parent / "stop").exists():
        raise ship.Refused("member_stopped")
    hosted.check_open([task], queued=True)
    owner, name = hosted.repo.split("/")
    try:
        pr = hosted.graphql(MEMBER_REVIEW, owner=owner, name=name, pr=task.pr)["repository"]["pullRequest"]
        threads = pr["reviewThreads"]
        total, nodes = threads["totalCount"], threads["nodes"]
        ship.require(type(pr["isDraft"]) is bool and type(total) is int and total >= 0, UNREAD)
        ship.require(isinstance(nodes, list) and all(type(node["isResolved"]) is bool for node in nodes), UNREAD)
    except (ship.Refused, KeyError, TypeError, AttributeError) as exc:
        raise ship.ReadFailed("threads_unverified", kind_of(exc)) from None
    ship.require(pr["headRefOid"] == task.head, "pr_head_mismatch")
    ship.require(not pr["isDraft"], "pr_draft")
    ship.require(total <= 100, "too_many_threads")
    if len(nodes) != total:
        raise ship.ReadFailed("threads_unverified", "unreadable")
    ship.require(all(node["isResolved"] for node in nodes), "unresolved_threads")
    ship.require(hosted.checks(task), "required_checks_not_green")


def closed_batches(hosted, engine, main):
    """Return number, head and chain of each batch closed without a merge. The chain is None if it cannot be read."""
    rows = [row for row in batches(hosted, "closed") if row["merged_at"] is None]
    tips = [(row["number"], ship.sha(row["head"]["sha"], UNREAD)) for row in rows]
    return [(number, tip, batch_proof.read_chain(engine, main, tip, hosted.repeat)[0]) for number, tip in tips]


def check_members(hosted, engine, scratch, main, tasks):
    """Check the members in turn. Return for each the snapshot and the lines of its evidence."""
    closed, proofs = closed_batches(hosted, engine, main), []
    for task in tasks:
        with naming(task):
            check_member(hosted, engine, task)
            snapshot = ship.Snapshot(engine, scratch, main, [task], hosted.repeat,
                                     commits=[tip for _, tip, chain in closed if chain is None])
            for number, tip, chain in closed:
                # A commit on top hides the members. Then every head that the batch holds counts as one.
                held = task.head in chain.members if chain else snapshot.is_ancestor(task.head, tip)
                if held:
                    raise ship.Refused("in_closed_batch", detail=f"batch #{number}")
            proofs.append((snapshot, snapshot.validate_task(hosted.repo, task)))
    return proofs


def build(snapshot, main, tasks):
    """Chain the heads on main without a checkout. The same main and heads give the same commit."""
    date = "@" + snapshot.git("log", "-1", "--no-show-signature", "--format=%ct", main).strip() + " +0000"
    env = dict(snapshot.env, **{f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
                                for key, value in (("NAME", "Workro"), ("EMAIL", "workro"), ("DATE", date))})
    tip = main
    for task in tasks:
        try:
            tree = snapshot.git("merge-tree", "--write-tree", tip, task.head).strip()
        except ship.CommandFailed as exc:
            if exc.result.returncode != 1:
                raise
            raise ship.Refused("batch_conflict", detail=f"#{task.pr}") from None
        tip = ship.command(["git", "-C", snapshot.engine, "-c", "i18n.commitEncoding=UTF-8", "commit-tree", tree,
                            "-p", tip, "-p", task.head, "-m", f"合批成员 {task.head}"],
                           "git_commit-tree_failed", env=env).strip()
    return ship.sha(tip, "invalid_batch_commit"), ship.sha(tree, "invalid_merge_tree")


def push(repo, snapshot, tip, branch):
    """Push with the address and the credential that the engine uses for its own branches."""
    try:
        config = exec_local.load_local_exec_config()
    except exec_local.ExecLocalError as exc:
        raise ship.Refused(exc.code) from None
    url, options, credential = config.repo_push_urls.get(repo), [], None
    ship.require(accept_core._is_valid_push_url(url), "missing_push_url")
    with tempfile.TemporaryDirectory() as home:
        home = os.path.realpath(home)
        if config.push_credential is not None:
            credential, error = accept_policy.parse_push_credential(
                config.push_credential, forbidden_roots=(snapshot.engine, home), push_url=url)
            ship.require(credential and not error, error or "invalid_push_credential")
            helper = f"credential.https://{credential.host}.helper="
            options = ["-c", helper, "-c", helper + credential.helper]
        env, error = accept_core._push_git_env(home, credential)
        ship.require(env and not error, "invalid_push_credential")
        env["LC_ALL"] = "C"
        # An empty repository keeps the settings of the checkout away from the push.
        bare = os.path.join(home, "push.git")
        ship.command(["git", "init", "-q", "--bare", bare], "batch_push_failed", env=env)
        env.update({key: snapshot.env[key] for key in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")})
        try:
            ship.command(["git", "-C", bare, "-c", "protocol.ext.allow=never", *options, "push", "--no-verify", "--",
                          url, f"{tip}:refs/heads/{branch}"], "batch_push_failed", env=env)
        except ship.CommandFailed as exc:
            text = exc.result.stderr.decode("utf-8", errors="replace")
            if ship.failure_kind(exc.result) == "refused_credentials" or NO_RIGHT.search(text):
                raise ship.Refused(RIGHT_MISSING, detail="push") from None
            raise


def open_pull(hosted, branch, main, tip, tasks):
    """Open the pull request of the batch and return its number."""
    names = "、".join(f"#{task.pr}" for task in tasks)
    body = "\n".join([f"这个合并请求把 {names} 合成一批，一次上线。", "", "成员（按上线顺序）：",
                      *(f"- #{task.pr}，头提交 {task.head}" for task in tasks), "", f"主干：{main}", f"合批提交：{tip}", "",
                      "请不要向这个分支推送，也不要更新它：只有上面的合批提交可以合并。"])
    try:
        row = hosted.api("pulls", dict(title=f"合批上线：{names}", head=branch, base="main", body=body, draft=False),
                         reason="batch_pull_failed", timeout=ship.READ_TIMEOUT)
        ship.require(type(row["number"]) is int and row["number"] > 0, "batch_pull_failed")
        return row["number"]
    except (ship.Refused, KeyError, TypeError) as exc:
        if kind_of(exc) in ("refused_credentials", "not_found"):  # GitHub hides a missing right as "not found".
            raise ship.Refused(RIGHT_MISSING, detail="pull_request") from None
        # The answer can be lost although the pull request is there.
        found = [row["number"] for row in batches(hosted, "open") if row["head"]["ref"] == branch]
        if len(found) != 1:
            raise ship.Refused("batch_pull_failed", detail=kind_of(exc)) from None
        return found[0]


def wait_until_green(hosted, batch, binding, run_id, deadline, interval):
    """Wait for the gate, the required checks and the signature side by side."""
    gate = checks = signed = False
    limit, ask_at = deadline, time.monotonic()
    while True:
        if not signed and time.monotonic() >= ask_at:
            state = signature_request.request_signature(hosted.repo, batch.pr, batch.head, batch.risk, hosted,
                                                        remember=False)["state"]
            signed = state == "signed"
            if not signed and state != "awaiting_signature":
                refused = state in ("rejected", "invalid_signature")
                raise ship.Refused("signature_refused" if refused else "signature_unverified", detail=state)
            ask_at = time.monotonic() + SIGNATURE_POLL_SECONDS
        if not gate and hosted.gate_green(run_id, binding.main):
            hosted.check_tree(run_id, binding.tree)
            gate = True
        if not checks and hosted.checks(batch):
            checks = True
        if gate and checks:
            if signed:
                return
            limit = min(limit, time.monotonic() + SIGNATURE_SECONDS)
            ask_at = min(ask_at, limit)  # Ask once more at the end.
        left = limit - time.monotonic()
        ship.require(left > 0, "signature_timeout" if gate and checks else "checks_timeout" if gate else "gate_timeout")
        time.sleep(min(interval, left))


def prove(hosted, engine, batch, binding, run_id, tasks, proofs):
    """Read everything once more right before the merge. Return the durations of the checks."""
    chain, reason = batch_proof.read_chain(engine, binding.main, batch.head, hosted.repeat)
    expected = batch_proof.Chain(binding.main, tuple(task.head for task in tasks), binding.tree)
    ship.require(chain == expected, reason or "batch_members_mismatch")
    for task, (snapshot, lines) in zip(tasks, proofs):
        with naming(task):
            check_member(hosted, engine, task)
            ship.require(snapshot.validate_task(hosted.repo, task) == lines, "evidence_mismatch")
    hosted.check_open([batch])
    ship.require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
    hosted.check_tree(run_id, binding.tree)
    durations = hosted.checks(batch)
    ship.require(durations, "required_checks_changed")
    hosted.pull(batch)
    ship.require(hosted.main_sha() == binding.main, "main_moved")
    return durations


def give_up(hosted, journal, number, reason):
    """Close the batch, unless its merge was requested and may still happen. Then the next call settles that."""
    record = journal.record or {}
    if record.get("phase") in ("merging", "complete") and record.get("merge_outcome") not in ("closed", "changed"):
        return
    try:
        if close(hosted, number):
            hosted.api(f"issues/{number}/comments", {"body": f"这一批没有合并，已关闭。原因：{reason}。成员请各自单独上线。"},
                       reason="comment_unconfirmed")
    except Exception as exc:  # The reason of the call matters more. The next call closes what is still open.
        print(f"workro-ship: batch_close_unconfirmed #{number} {kind_of(exc)}", file=sys.stderr)


def land(hosted, engine, directory, main, tasks, args, lock_fds):
    """Build, open, prove and merge one batch. Return the report."""
    deadline = time.monotonic() + args.timeout
    with tempfile.TemporaryDirectory() as scratch:
        proofs = check_members(hosted, engine, os.path.realpath(scratch), main, tasks)
        snapshot, evidence = proofs[-1][0], [lines for _, lines in proofs]
        tip, tree = build(snapshot, main, tasks)
        ship.require(hosted.main_sha() == main, "main_moved")
        if args.check_only:
            return "\n".join(["would_merge", *ship.carried_ranges(evidence), ""])
        branch = ship.BATCH_PREFIX + tip
        push(hosted.repo, snapshot, tip, branch)
        batch = SimpleNamespace(pr=open_pull(hosted, branch, main, tip, tasks), head=tip, risk="high")
        journal = SimpleNamespace(record=None)
        try:
            journal = ship.Journal(directory, batch, hosted)
            binding = ship.GateBinding(hosted.repo.lower(), batch.pr, main, [tip], tree, tree,
                                       ship.evidence_digest(tasks, evidence))
            hosted.pull(batch)
            ship.merge_precheck(hosted, snapshot, binding, batch)
            journal.pin(binding)
            run_id = journal.ensure_run(binding)
            with hosted.read_deadline(deadline):
                wait_until_green(hosted, batch, binding, run_id, deadline, args.poll_interval)
                durations = prove(hosted, engine, batch, binding, run_id, tasks, proofs)
            ship.request_merge(journal, binding, hosted, snapshot, batch, run_id, durations, lock_fds)
            lines = [line for part in evidence for line in part]
            return f"batch={batch.pr}\n" + journal.complete(binding, run_id, lines, durations)
        except (Exception, KeyboardInterrupt) as exc:
            give_up(hosted, journal, batch.pr, ship.failure_reason(exc))
            raise
