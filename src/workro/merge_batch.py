"""Fail-closed batch delivery of approved, conflict-free pull requests.

Given two or more eligible pull requests, each with its approved head SHA,
``merge_batch`` stacks them in the given order onto the current base inside a
scratch repository, separately computes the ordered squash result (each PR
squashed onto the running result, as each squash merge lands) and refuses the
batch unless both final trees are equal. It then runs the full suite exactly
once on that tree via ``remote_suite.run_remote_suite`` and only then merges
the pull requests one by one with
``gh pr merge --squash --match-head-commit <approved head>``.

Every input PR's head and base ref are checked before any filtering; a PR
with any failed, errored or pending check, or whose mergeable state is not
MERGEABLE (UNKNOWN included), stops the whole batch before any merge. Before
each merge the head, approval, checks and base must still hold (base: the
tested base, then the previous landed squash commit); after each merge the
base branch is fetched and its fetched tip itself must be the new squash
commit, with that base as its only parent and the precomputed squash prefix
tree. Every git and gh step checks its exit status. The suite input tarball is
written from the exact stacked tree object by object (``git ls-tree`` and
``git unpack-file``), never with ``git archive``, so ``.gitattributes``
``export-ignore``/``export-subst`` cannot drop or rewrite files. The batch stops
at the first failure, naming the failed step and PR; nothing after the failing
step merges. Auto-merge is never used. This module is not wired into any
default path.

Stated limit: a push to the base branch between the last base check and the
merge call, or between the merge and its verification, cannot be prevented
without server-side support; it is detected by the landed check right after
that merge, and the batch stops.
"""
import hashlib, io, json, os, re, subprocess, tarfile, tempfile
from pathlib import Path
from threading import Lock
from . import accept, automerge, remote_suite, schema

_LOCK = Lock()
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
_VIEW_FIELDS = "number,state,baseRefName,headRefOid,reviewDecision,mergeable,statusCheckRollup"
_OK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_OK_STATES = frozenset({"SUCCESS"})
_POST_MERGE_STEPS = frozenset({"gh_pr_merge", "gh_merge_commit", "git_fetch_landed", "git_landed_tip", "git_landed_parents", "git_landed_tree"})
_LS_TREE_RE = re.compile(r"(040000 tree|100644 blob|100755 blob|120000 blob|160000 commit) ([0-9a-f]{40})\t(.+)", re.S)
_UNPACKED_RE = re.compile(r"\.merge_file_[A-Za-z0-9_]{1,64}")


class _Stop(Exception):
    def __init__(self, step, reason, number=None):
        super().__init__(reason)
        self.step, self.reason, self.number = step, reason, number


def _parse_prs(prs):
    if not isinstance(prs, (list, tuple)): return None
    out, seen = [], set()
    for item in prs:
        if type(item) is not dict: return None
        num, head = item.get("number"), item.get("head")
        if type(num) is not int or num < 1 or num in seen: return None
        if type(head) is not str or not _SHA40_RE.fullmatch(head): return None
        seen.add(num); out.append((num, head))
    return out


def _checks_failed(rollup):
    """Return True when any reported status check is not a success."""
    if rollup is None: return False
    if type(rollup) is not list: return True
    for check in rollup:
        if type(check) is not dict: return True
        if "conclusion" in check or check.get("__typename") == "CheckRun":
            if check.get("status") not in (None, "COMPLETED") or check.get("conclusion") not in _OK_CONCLUSIONS: return True
        elif check.get("state") not in _OK_STATES: return True
    return False


def _step_failure(step, res, number=None):
    rc = getattr(res, "returncode", None)
    return f"step {step} failed (exit {rc})" + (f" for #{number}" if number is not None else "")


def merge_batch(prs, *, repo, remote, config_dir, base_branch="main", git="git", env=None,
                ledger=None, node=None, runner=None, suite_runner=None, timeout_s=None):
    """Stack, test once, then merge ``prs`` in order; return a report dict.

    ``prs`` is an ordered sequence of ``{"number": int, "head": <approved sha40>}``.
    ``runner(args, *, cwd, env, timeout, step)`` executes git and gh commands
    (default ``automerge._run_cmd``); ``suite_runner`` is forwarded to
    ``remote_suite.run_remote_suite`` as its ``runner``.
    """
    with _LOCK:
        report = {"status": "stopped", "step": None, "reason": None, "pr_number": None,
                  "eligible": [], "tree_sha": None, "merged": [], "commits": {}}
        run = automerge._run_cmd if runner is None else runner
        cmd_env = dict(env) if env else {"PATH": os.environ.get("PATH") or os.defpath}
        heads, decided = {}, set()
        current = {"step": None, "number": None}

        def record(status, number, reason=None, commit=None):
            decided.add(number)
            try:
                automerge._record_decision(ledger, status, node=node, repo=repo, branch=base_branch,
                                           tip=heads.get(number), pr_num=number, risk=None,
                                           reason=reason, commit=commit)
            except (OSError, ValueError):
                raise _Stop("ledger", "ALERT: batch ledger recording failed; inspect manually"
                            if report["merged"] else "batch ledger recording failed", number) from None

        try:
            parsed = _parse_prs(prs)
            if parsed is None: raise _Stop("input", "invalid pull request list")
            if type(repo) is not str or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo): raise _Stop("input", "invalid repository")
            if type(base_branch) is not str or not _BRANCH_RE.fullmatch(base_branch) or ".." in base_branch: raise _Stop("input", "invalid base branch")
            if type(remote) is not str or not remote or "\x00" in remote: raise _Stop("input", "invalid remote")
            heads.update(parsed)
            if len(parsed) < 2:
                for number, _head in parsed: record("skipped", number, "batch_noop:fewer_than_two_pull_requests")
                report.update(status="noop", step="input", reason="fewer than two eligible pull requests; nothing to do")
                return report
            with tempfile.TemporaryDirectory(prefix="workro-batch-") as work_dir:
                work = str(Path(work_dir).resolve())
                git_env = {k: v for k, v in cmd_env.items() if k not in accept._STRIPPED_GIT_ENV_KEYS and not k.startswith(accept._STRIPPED_GIT_ENV_PREFIXES)}
                git_env.update(accept._GIT_ISOLATION_ENV, GIT_CEILING_DIRECTORIES=str(Path(work).parent))

                # Every runner call records its step and PR (for exception reports) and,
                # unless the caller handles the exit status itself, stops on non-zero.
                def call(argv, *, env, timeout, step, number, check):
                    current.update(step=step, number=number)
                    res = run(argv, cwd=work, env=env, timeout=timeout, step=step)
                    if check and res.returncode: raise _Stop(step, _step_failure(step, res, number), number)
                    return res

                def g(*args, step, number=None, check=True):
                    return call([git, "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never", *args],
                                env=git_env, timeout=automerge.GIT_TIMEOUT_S, step=step, number=number, check=check)

                def gh(*args, step, number=None, check=True):
                    return call(["gh", *args], env=cmd_env, timeout=automerge.HOST_TIMEOUT_S, step=step, number=number, check=check)

                def sha_of(res, step, number=None, what="object"):
                    out = res.stdout.strip() if isinstance(res.stdout, str) else ""
                    if not _SHA40_RE.fullmatch(out): raise _Stop(step, f"{what} unavailable at step {step}" + (f" for #{number}" if number is not None else ""), number)
                    return out

                def view(number, step):
                    res = gh("pr", "view", str(number), "--repo", repo, "--json", _VIEW_FIELDS, step=step, number=number, check=False)
                    if res.returncode: raise _Stop(step, f"gh pr view failed for #{number} (exit {res.returncode})", number)
                    try: info = json.loads(res.stdout, object_pairs_hook=schema.unique_object)
                    except (ValueError, TypeError): info = None
                    if type(info) is not dict or info.get("number") != number: raise _Stop(step, f"invalid gh pr view response for #{number}", number)
                    return info

                def base_tip(step, number):
                    res = g("ls-remote", "--heads", "--", remote, f"refs/heads/{base_branch}", step=step, number=number, check=False)
                    if res.returncode: raise _Stop(step, f"base branch could not be read: {_step_failure(step, res, number)}", number)
                    line = res.stdout.strip()
                    sha, _, ref = line.partition("\t")
                    if "\n" in line or ref != f"refs/heads/{base_branch}" or not _SHA40_RE.fullmatch(sha): raise _Stop(step, "base branch could not be read", number)
                    return sha

                def blob_bytes(sha):
                    # ``git unpack-file`` writes the raw blob (no filters, no attributes)
                    # to a temporary file in the scratch work tree.
                    name = g("unpack-file", sha, step="suite_tree_blob").stdout.strip()
                    if not _UNPACKED_RE.fullmatch(name): raise _Stop("suite_tree_blob", "blob could not be read from the stacked tree")
                    path = os.path.join(work, name)
                    try:
                        with open(path, "rb") as fh: data = fh.read()
                    finally:
                        try: os.unlink(path)
                        except FileNotFoundError: pass
                    if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != sha:
                        raise _Stop("suite_tree_blob", "blob content does not match the stacked tree")
                    return data

                def write_tree_tar(tree_sha, out_path):
                    """Write every entry of ``tree_sha`` to ``out_path``; nothing honours .gitattributes."""
                    listing = g("ls-tree", "-r", "-t", "-z", "--full-tree", tree_sha, step="suite_tree_list").stdout
                    with open(out_path, "xb") as fh, tarfile.open(fileobj=fh, mode="w", format=tarfile.PAX_FORMAT) as tar:
                        for entry in listing.split("\0"):
                            if not entry: continue
                            m = _LS_TREE_RE.fullmatch(entry)
                            if m is None: raise _Stop("suite_tree_list", "unexpected entry in the stacked tree listing")
                            kind, sha, path = m.groups()
                            parts = path.split("/")
                            if "\ufffd" in path or path.startswith("/") or any(p in ("", ".", "..") for p in parts):
                                raise _Stop("suite_tree_list", "unsupported path in the stacked tree")
                            info = tarfile.TarInfo(path)
                            info.mtime, info.uname, info.gname = 0, "root", "root"
                            if kind in ("040000 tree", "160000 commit"):
                                info.type, info.mode = tarfile.DIRTYPE, 0o755
                                tar.addfile(info)
                                continue
                            data = blob_bytes(sha)
                            if kind == "120000 blob":
                                info.type, info.mode, info.linkname = tarfile.SYMTYPE, 0o777, os.fsdecode(data)
                                tar.addfile(info)
                                continue
                            info.mode, info.size = (0o755 if kind == "100755 blob" else 0o644), len(data)
                            tar.addfile(info, io.BytesIO(data))

                suite_errors = []

                def suite_run(argv, *, cwd=None, env=None, timeout=None):
                    argv = list(argv)
                    if argv and argv[0] == "git":
                        # The suite's tree archive request: answered with the exact tree,
                        # built here instead of by ``git archive``.
                        try:
                            if (len(argv) != 8 or argv[1] != "-C" or argv[3:6] != ["archive", "--format=tar", "--output"]
                                    or os.path.realpath(argv[2]) != work or argv[7] != report["tree_sha"]
                                    or cwd is None or os.path.dirname(argv[6]) != os.path.realpath(cwd)):
                                raise _Stop("suite_tree", "unexpected suite tree request")
                            write_tree_tar(argv[7], argv[6])
                        except Exception as exc:  # re-raised once run_remote_suite returns
                            suite_errors.append(exc)
                            return subprocess.CompletedProcess(argv, 1, "", "")
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    current.update(step="suite", number=None)
                    if suite_runner is not None: return suite_runner(argv, cwd=cwd, env=env, timeout=timeout)
                    cfg, _err = remote_suite._load_suite_config(config_dir)
                    limit = cfg["log_limit_bytes"] if cfg else remote_suite.DEFAULT_LOG_LIMIT_BYTES
                    rc, out, timed_out, err = remote_suite._exec_cmd(argv, cwd, env, timeout, limit, None)
                    if timed_out: raise subprocess.TimeoutExpired(argv, timeout, output=out)
                    if err: raise OSError(err)
                    return subprocess.CompletedProcess(argv, rc, out, "")

                # 1. Eligibility and approved-head check before any tree is built.
                # Head and base ref are checked before any filtering: a moved head or a
                # retargeted base stops the batch instead of silently dropping the PR.
                eligible = []
                for number, head in parsed:
                    info = view(number, "eligibility")
                    if info.get("headRefOid") != head:
                        raise _Stop("head_check", f"#{number} head differs from approved head", number)
                    if info.get("baseRefName") != base_branch:
                        raise _Stop("base_ref_check", f"#{number} base ref differs from the batch base branch", number)
                    if info.get("state") != "OPEN":
                        record("not_eligible", number, "batch_not_eligible:not_open_against_base"); continue
                    # A failed, errored or pending check, or any mergeable state other than
                    # MERGEABLE (UNKNOWN included), stops the whole batch before any merge.
                    if _checks_failed(info.get("statusCheckRollup")):
                        raise _Stop("checks", f"#{number} has a failed or pending check", number)
                    if info.get("mergeable") != "MERGEABLE":
                        raise _Stop("mergeable_check", f"#{number} mergeable state is not MERGEABLE", number)
                    if info.get("reviewDecision") != "APPROVED":
                        record("not_eligible", number, "batch_not_eligible:not_approved"); continue
                    eligible.append((number, head))
                report["eligible"] = [n for n, _ in eligible]
                if len(eligible) < 2:
                    for number, _head in eligible: record("skipped", number, "batch_noop:fewer_than_two_eligible")
                    report.update(status="noop", step="eligibility", reason="fewer than two eligible pull requests; nothing to do")
                    return report

                # 2. Build one stacked merge tree on the current base.
                g("init", "-q", step="git_init")
                refspecs = [f"+refs/heads/{base_branch}:refs/remotes/workro/base"] + [f"+refs/pull/{n}/head:refs/remotes/workro/pr/{n}" for n, _ in eligible]
                g("fetch", "-q", "--no-tags", "--", remote, *refspecs, step="git_fetch")
                base = sha_of(g("rev-parse", "--verify", "-q", "refs/remotes/workro/base^{commit}", step="git_rev_parse_base"), "git_rev_parse_base", what="base")
                report["base_sha"] = base
                for number, head in eligible:
                    fetched = g("rev-parse", "--verify", "-q", f"refs/remotes/workro/pr/{number}^{{commit}}", step="git_rev_parse_head", number=number)
                    if sha_of(fetched, "git_rev_parse_head", number, "fetched head") != head: raise _Stop("head_check", f"#{number} fetched head differs from approved head", number)
                g("checkout", "-q", "--detach", base, step="git_checkout")
                # 2a. Ordered squash result: each PR is squashed onto the running result
                # exactly as ``gh pr merge --squash`` lands it (three-way merge against
                # merge-base(result, head), committed with a single parent). Each prefix
                # tree is what main must carry after the corresponding merge.
                ident = ("-c", "user.name=Workro", "-c", "user.email=workro@localhost")
                step_trees = []
                for number, head in eligible:
                    if g(*ident, "merge", "--squash", "-q", head, step="git_merge_squash", number=number, check=False).returncode:
                        raise _Stop("stack", f"stacking conflict at #{number}", number)
                    g(*ident, "commit", "-q", "--allow-empty", "--no-verify", "-m", f"batch squash #{number}", step="git_commit", number=number)
                    res = g("rev-parse", "--verify", "-q", "HEAD^{tree}", step="git_rev_parse_step_tree", number=number)
                    step_trees.append(sha_of(res, "git_rev_parse_step_tree", number, "squash prefix tree"))
                # 2b. Stacked tree: the PR heads merged in order with their ancestry.
                # This is the tree the suite tests.
                g("checkout", "-q", "--detach", base, step="git_checkout")
                for number, head in eligible:
                    if g(*ident, "merge", "--no-ff", "--no-edit", "--no-verify", "-q", "-m", f"batch stack #{number}", head,
                         step="git_merge_stack", number=number, check=False).returncode:
                        raise _Stop("stack", f"stacking conflict at #{number}", number)
                tree = sha_of(g("rev-parse", "--verify", "-q", "HEAD^{tree}", step="git_rev_parse_tree"), "git_rev_parse_tree", what="stacked tree")
                report["tree_sha"] = tree
                # 2c. The ordered squash merges must deliver exactly the tested tree;
                # otherwise (e.g. a PR descending from an earlier one and reverting part
                # of it) refuse the whole batch before anything merges.
                if step_trees[-1] != tree:
                    raise _Stop("squash_check", "ordered squash result differs from the stacked tree; refusing the whole batch")

                # 3. Run the full suite exactly once on that exact tree.
                rs = remote_suite.run_remote_suite(tree, repo_path=work, config_dir=config_dir,
                                                   runner=suite_run, timeout_s=automerge.SUITE_TIMEOUT_S if timeout_s is None else timeout_s)
                current.update(step="suite", number=None)
                if suite_errors: raise suite_errors[0]
                if not isinstance(rs, tuple) or len(rs) != 4: raise _Stop("suite", "suite unavailable")
                rs_status, rs_rc = rs[0], rs[1]
                if rs_status == "refused": raise _Stop("suite", "suite unavailable")
                if rs_status == "timeout": raise _Stop("suite", "suite timed out")
                if rs_status != "passed" or rs_rc != 0: raise _Stop("suite", "full suite failed")

                # 4. Merge one by one, re-checking the head immediately before each merge.
                expected_base = base
                for (number, head), step_tree in zip(eligible, step_trees):
                    info = view(number, "pre_merge_check")
                    if info.get("headRefOid") != head: raise _Stop("head_check", f"#{number} head differs from approved head immediately before merge", number)
                    if info.get("state") != "OPEN" or info.get("baseRefName") != base_branch: raise _Stop("pre_merge_check", f"#{number} is no longer open against base", number)
                    if info.get("reviewDecision") != "APPROVED": raise _Stop("approval_check", f"#{number} is no longer approved immediately before merge", number)
                    if _checks_failed(info.get("statusCheckRollup")): raise _Stop("checks", f"#{number} has a failed or pending check", number)
                    if base_tip("base_check", number) != expected_base: raise _Stop("base_check", f"base moved before merging #{number}", number)
                    res = gh("pr", "merge", str(number), "--repo", repo, "--squash", "--match-head-commit", head, step="gh_pr_merge", number=number, check=False)
                    if res.returncode:
                        detail = accept._redact_error_text(res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")
                        raise _Stop("merge", f"gh pr merge failed for #{number}: {detail}", number)
                    report["merged"].append(number)
                    res = gh("pr", "view", str(number), "--repo", repo, "--json", "mergeCommit", step="gh_merge_commit", number=number, check=False)
                    if res.returncode:
                        record("merged", number, "merge commit unverified")
                        raise _Stop("gh_merge_commit", f"ALERT: #{number} merged but {_step_failure('gh_merge_commit', res)}; inspect manually", number)
                    try: data = json.loads(res.stdout, object_pairs_hook=schema.unique_object)
                    except (ValueError, TypeError): data = None
                    commit = data["mergeCommit"].get("oid") if type(data) is dict and type(data.get("mergeCommit")) is dict else None
                    if type(commit) is not str or not _SHA40_RE.fullmatch(commit):
                        record("merged", number, "merge commit unverified")
                        raise _Stop("merge_verify", f"ALERT: #{number} merged but merge commit could not be verified; inspect manually", number)
                    report["commits"][number] = commit
                    # Verify against the fetched base tip itself: it must be the new squash
                    # commit, sit directly on the expected base and carry exactly the tree
                    # tested at this position of the stack. A base that moved after the
                    # squash (even by an unrelated commit) stops the batch.
                    try:
                        g("fetch", "-q", "--no-tags", "--", remote, f"+refs/heads/{base_branch}:refs/remotes/workro/landed", step="git_fetch_landed", number=number)
                        tip = sha_of(g("rev-parse", "--verify", "-q", "refs/remotes/workro/landed^{commit}", step="git_landed_tip", number=number), "git_landed_tip", number, "fetched base tip")
                        if tip != commit:
                            raise _Stop("landed_check", "the fetched base tip is not the merge commit (base moved after the merge)", number)
                        parents = g("rev-list", "--parents", "-n", "1", tip, "--", step="git_landed_parents", number=number)
                        landed_tree = sha_of(g("rev-parse", "--verify", "-q", f"{tip}^{{tree}}", step="git_landed_tree", number=number), "git_landed_tree", number, "landed tree")
                        if parents.stdout.split() != [commit, expected_base]:
                            raise _Stop("landed_check", "merge commit does not sit directly on the tested base", number)
                        if landed_tree != step_tree:
                            raise _Stop("landed_check", "landed tree differs from the tested stacked tree", number)
                    except _Stop as problem:
                        record("merged", number, f"landed_unverified:{problem.reason}", commit=commit)
                        raise _Stop(problem.step, f"ALERT: #{number} merged but {problem.reason}; inspect manually", number) from None
                    record("merged", number, commit=commit)
                    expected_base = commit
                report.update(status="merged", step="done")
                return report
        except _Stop as stop:
            report.update(status="stopped", step=stop.step, reason=automerge._safe_text(stop.reason), pr_number=stop.number)
        except automerge._StepTimeout as exc:
            alert = "ALERT: merge state uncertain; inspect manually: " if exc.step in _POST_MERGE_STEPS else ""
            number = current["number"]
            where = f" for #{number}" if number is not None else ""
            report.update(status="stopped", step=exc.step, pr_number=number, reason=automerge._safe_text(f"{alert}timeout:{exc.step}{where}"))
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
            step, number = current["step"] or "internal", current["number"]
            alert = "ALERT: merge state uncertain; inspect manually: " if step in _POST_MERGE_STEPS else ""
            where = f" for #{number}" if number is not None else ""
            report.update(status="stopped", step=step, pr_number=number,
                          reason=automerge._safe_text(f"{alert}batch failed at step {step}{where}: {type(exc).__name__}"))
        report["status"] = "stopped"
        stopped_at = report["pr_number"]
        for number in heads:
            if number in decided: continue
            try:
                if number in report["merged"]:
                    automerge._record_decision(ledger, "merged", node=node, repo=repo, branch=base_branch, tip=heads.get(number),
                                               pr_num=number, risk=None, reason="merge state uncertain", commit=report["commits"].get(number))
                    continue
                automerge._record_decision(ledger, "stopped", node=node, repo=repo, branch=base_branch, tip=heads.get(number),
                                           pr_num=number, risk=None, reason=report["reason"] if number == stopped_at or stopped_at is None else f"batch stopped at {report['step']}")
            except (OSError, ValueError):
                report["reason"] = automerge._safe_text(f"{report['reason']}; ledger recording failed")
                break
        return report
