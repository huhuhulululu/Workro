"""Hosted GitHub/PR, Snapshot, merge-gate, and landing helpers extracted from ship (Python 3.9+ stdlib only)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from . import accept_core, accept_decide, accept_fs, accept_paths, accept_policy
from .remote_dispatch import MISSING_READ_REASON, read_past_missing

_sys = sys
_MISSING = object()
_LOCAL_DEFAULTS: dict[str, Any] = {}


def _ship_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve a symbol through ``workro.ship`` when loaded so monkeypatches apply."""
    ship_mod = _sys.modules.get(f"{__package__}.ship" if __package__ else "workro.ship")
    if default is _MISSING:
        default = globals().get(name, _MISSING)
    if ship_mod is not None:
        val = getattr(ship_mod, name, _MISSING)
        if val is not _MISSING:
            orig = _LOCAL_DEFAULTS.get(name, _MISSING)
            if orig is not _MISSING and val is orig and default is not orig:
                return default
            return val
    if default is _MISSING:
        from . import ship as ship_mod
        return getattr(ship_mod, name)
    return default


WORKFLOW = ".github/workflows/merge-gate.yml"
CONTEXT = "workro/ship"
BASE_NOT_IN_MAIN = "task_base_not_in_main"
MERGE_BASE_MISMATCH = "task_merge_base_mismatch"
BATCH_PREFIX = "workro/batch-"
HEAD_LANDED = "head_landed"
LANDING_UNVERIFIED = "landing_unverified"
SQUASH_UNPROVEN = "squash_mismatch"  # The kind of LANDING_UNVERIFIED for a member of a batch with a wrong squash.
CHAIN_UNREAD = "chain_unread"  # The kind of LANDING_UNVERIFIED for a merged batch whose members cannot be read.
SQUASH_MISMATCH = ("merge_parent_mismatch", "merge_tree_mismatch")
SHA = re.compile(r"[a-f0-9]{40}")
GATE_SUMMARY = re.compile(r"[1-9][0-9]* passed(?:, [1-9][0-9]* (?:deselected|warnings?))*"
                          r" in [0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?")


class Refused(Exception):
    """A fixed reason for commit status and optional local diagnostics."""

    def __init__(self, reason, *, detail=""):
        super().__init__(reason)
        self.detail = detail


class GateFailed(Refused):
    """The hosted gate run completed without success (red or cancelled)."""

    def __init__(self):
        super().__init__("gate_failed")


class CommandFailed(Refused):
    """The subprocess returned a nonzero exit status."""

    def __init__(self, reason, result):
        super().__init__(reason)
        self.result = result


class ReadFailed(Refused):
    """A read without a usable answer. The detail is a fixed word, never text of the answer."""

    def __init__(self, reason, kind):
        super().__init__(reason, detail=kind)


def require(condition, reason):
    if not condition:
        raise _ship_attr("Refused")(reason)


def sha(value, reason):
    _ship_attr("require")(isinstance(value, str) and _ship_attr("SHA").fullmatch(value.lower()), reason)
    return value.lower()


def read_text(path, reason):
    raw, error = _ship_attr("accept_fs")._read_regular_bytes_nofollow(path, max_bytes=1024 * 1024)
    _ship_attr("require")(not error, reason)
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise _ship_attr("Refused")(reason) from None


def public_field(text, pattern):
    re_mod = _ship_attr("re")
    return (isinstance(text, str) and re_mod.fullmatch(pattern, text, flags=re_mod.ASCII)
            and _ship_attr("accept_core")._redact_error_text(text) == text)


def command(argv, reason, *, env, data=None, timeout=90, pass_fds=()):
    sp = _ship_attr("subprocess")
    try:
        result = sp.run(argv, env=env, input=data, stdin=sp.DEVNULL if data is None else None,
                        capture_output=True, timeout=timeout, pass_fds=pass_fds)
        if result.returncode != 0:
            raise _ship_attr("CommandFailed")(reason, result)
        return result.stdout.decode("utf-8")
    except (OSError, sp.TimeoutExpired, UnicodeError):
        raise _ship_attr("Refused")(reason) from None


READ_TIMEOUT = 90
# Kinds that another read cannot change. Every other kind is worth a repeat.
FINAL_KINDS = ("refused_credentials", "not_found", "invalid_request")
HTTP_CODE = re.compile(r"\bHTTP (\d{3})\b|returned error: (\d{3})")
FAILURE_TEXT = (
    ("refused_credentials", r"gh auth login|authentication (?:failed|required)|bad credentials|could not read (?:username|password)"
                            r"|permission denied|access denied|host key verification failed"),
    ("not_found", r"not our ref|couldn't find remote ref|repository .*not found"),
    ("invalid_request", r"does not appear to be a git repository"),
    ("timeout", r"timed? ?out|deadline exceeded"),
    ("network", r"error connecting|dial tcp|connection|could not resolve|no such host|network|\beof\b|\btls\b|\bssl\b"
                r"|rpc failed|hung up"),
    ("unreadable", r"invalid character|unexpected end of json"),
)


def failure_kind(result):
    """Name the failure of gh or git from its exit status and the error text it printed."""
    text = result.stderr.decode("utf-8", errors="replace")
    match = _ship_attr("HTTP_CODE").search(text)
    code, text = int(match[1] or match[2]) if match else 0, text.lower()
    if code == 429 or "rate limit" in text or "abuse detection" in text:
        return "rate_limit"
    if code >= 500:
        return "server_error"
    if code >= 400:
        return {401: "refused_credentials", 403: "refused_credentials", 407: "refused_credentials",
                404: "not_found", 410: "not_found", 408: "timeout"}.get(code, "invalid_request")
    if result.returncode == 4:  # gh reports a missing sign-in with this status.
        return "refused_credentials"
    re_mod = _ship_attr("re")
    return next((kind for kind, pattern in _ship_attr("FAILURE_TEXT") if re_mod.search(pattern, text)), "no_answer")


def graphql_kind(errors):
    """Name the failure of an answered query. One final error makes the whole answer final."""
    re_mod = _ship_attr("re")
    final_kinds = _ship_attr("FINAL_KINDS")
    kinds = []
    for error in errors if isinstance(errors, list) else [errors]:
        error = error if isinstance(error, dict) else {}
        extensions = error.get("extensions")
        code = extensions.get("code") if isinstance(extensions, dict) else None
        kind = str(error.get("type") or code or "").lower()
        text = str(error.get("message") or "").lower()
        if kind.startswith("rate_limit") or (not kind and "rate limit" in text):
            kinds.append("rate_limit")
        elif kind in ("forbidden", "insufficient_scopes", "unauthorized"):
            kinds.append("refused_credentials")
        elif kind == "not_found":
            kinds.append("not_found")
        elif (kind in ("internal", "internal_error", "internal_server_error", "service_unavailable", "timeout")
              or (not kind and re_mod.search(r"something went wrong|timed? ?out|temporarily unavailable", text))):
            kinds.append("server_error")
        else:
            kinds.append("invalid_request")
    return next((kind for kind in kinds if kind in final_kinds), kinds[0])


def graphql_errors(raw):
    try:
        doc = _ship_attr("json").loads(raw)
    except (ValueError, RecursionError):
        return None
    return doc.get("errors") if isinstance(doc, dict) else None


def read_command(argv, reason, *, env, data=None, timeout=READ_TIMEOUT):
    """Run one read. A failure carries its kind."""
    sp = _ship_attr("subprocess")
    read_failed = _ship_attr("ReadFailed")
    try:
        result = sp.run(argv, env=env, input=data, stdin=sp.DEVNULL if data is None else None,
                        capture_output=True, timeout=timeout)
    except sp.TimeoutExpired:
        raise read_failed(reason, "timeout") from None
    except OSError:
        raise read_failed(reason, "no_answer") from None
    if result.returncode != 0:
        # gh prints the body of an answered query that holds errors, and exits with 1.
        answered = data is not None and not _ship_attr("HTTP_CODE").search(result.stderr.decode("utf-8", errors="replace"))
        errors = _ship_attr("graphql_errors")(result.stdout) if answered else None
        raise read_failed(reason, _ship_attr("graphql_kind")(errors) if errors else _ship_attr("failure_kind")(result))
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError:
        raise read_failed(reason, "unreadable") from None


def wait_for(probe, deadline, interval, reason):
    time_mod = _ship_attr("time")
    req = _ship_attr("require")
    while True:
        result = probe()
        if result:
            return result
        remaining = deadline - time_mod.monotonic()
        req(remaining > 0, reason)
        time_mod.sleep(min(interval, remaining))


class Snapshot:
    """Fetch and construct temporary trees without changing the operator's checkout or refs."""

    def __init__(self, engine, scratch, main, tasks, repeat, *, commits=()):
        self.engine = engine
        self.env = dict(_ship_attr("accept_core")._clean_git_env(), GIT_NO_REPLACE_OBJECTS="1")
        objects = self.git("rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        os_mod = _ship_attr("os")
        _ship_attr("require")(os_mod.path.isabs(objects) and os_mod.pathsep not in objects, "invalid_checkout")
        self.env.update(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        fetch = ["git", "-C", engine, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                 "--no-auto-maintenance", "--refmap=", "origin", main, *(task.head for task in tasks), *commits]
        # The kind of a failure is read from the untranslated error text.
        repeat(lambda timeout: _ship_attr("read_command")(
            fetch, "git_fetch_failed", env=dict(self.env, LC_ALL="C"), timeout=timeout))
        self.ranges = {task.head: self.check_ancestry(main, task) for task in tasks}

    def git(self, *args, reason=None, data=None):
        return _ship_attr("command")(
            ["git", "-C", self.engine, *args], reason or f"git_{args[0]}_failed", env=self.env, data=data)

    def diff(self, base, head, reason="diff_compute_failed"):
        def runner(argv, *, cwd, env, timeout):
            sp = _ship_attr("subprocess")
            result = sp.run(argv, cwd=cwd, env=self.env, timeout=timeout,
                            stdin=sp.DEVNULL, capture_output=True)
            return result.returncode, result.stdout.decode("utf-8"), ""

        digest, patch, error = _ship_attr("accept_fs").compute_diff_sha256(self.engine, base, head, runner=runner)
        _ship_attr("require")(not error, reason)
        return digest, patch

    def patch_id(self, patch):
        mismatch = _ship_attr("MERGE_BASE_MISMATCH")
        output = self.git("patch-id", "--verbatim", data=patch.encode("utf-8"), reason=mismatch)
        fields = output.split()
        _ship_attr("require")(len(fields) == 2 and fields[1] == "0" * 40, mismatch)
        return _ship_attr("sha")(fields[0], mismatch)

    def validate_task(self, repo, task):
        req = _ship_attr("require")
        mismatch = _ship_attr("MERGE_BASE_MISMATCH")
        merge_base, reviewed = self.ranges[task.head]
        digest, patch = self.diff(merge_base, task.head)
        carried = None
        if merge_base != task.base_sha:
            # The original digest still binds every receipt, verdict and ledger decision.
            digest, original = self.diff(reviewed.base_sha, reviewed.head, mismatch)
            verdict_id, head_id = self.patch_id(original), self.patch_id(patch)
            req(verdict_id == head_id, mismatch)
            carried = (f"carried_verdict_range={reviewed.base_sha}..{reviewed.head} head_range={merge_base}..{task.head} "
                       f"verdict_patch_id_verbatim={verdict_id} head_patch_id_verbatim={head_id}")

        names = self.git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z",
                         f"{merge_base}..{task.head}")
        req(names.endswith("\0"), "missing_changed_files")
        paths_mod = _ship_attr("accept_paths")
        for name in names[:-1].split("\0"):
            req(paths_mod.path_within_owned_files(name, task.allowed_files), "out_of_scope_file")
        lines = _ship_attr("coverage")(repo, reviewed, digest)
        if carried:
            lines.append(carried)
        return lines

    def check_ancestry(self, main, task):
        req = _ship_attr("require")
        mismatch = _ship_attr("MERGE_BASE_MISMATCH")
        sha_fn = _ship_attr("sha")
        req(self.is_ancestor(task.base_sha, task.head), "task_base_not_ancestor")
        req(not self.is_ancestor(task.head, main), "head_already_in_main")
        bases = self.git("merge-base", "--all", main, task.head, reason=mismatch).splitlines()
        req(len(bases) == 1, mismatch)
        merge_base = sha_fn(bases[0], mismatch)
        reviewed = task
        if merge_base != task.base_sha:
            # Discover a candidate tip only. coverage rechecks all reports against it under the ledger lock.
            verdict, _, error, _ = _ship_attr("accept_policy").read_bound_review(
                task.engine_state_dir, task.verdicts[0], None)
            req(not error and verdict["base"] == task.base_sha, mismatch)
            tip = sha_fn(verdict["tip"], mismatch)
            if tip != task.head:
                req(self.is_ancestor(tip, task.head, mismatch)
                    and self.is_ancestor(task.base_sha, tip, mismatch), mismatch)
                reviewed = _ship_attr("replace")(task, head=tip)
        req(self.is_ancestor(task.base_sha, main),
            _ship_attr("BASE_NOT_IN_MAIN") if reviewed.head == task.head else mismatch)
        return merge_base, reviewed

    def is_ancestor(self, base, head, reason="ancestry_unverified"):
        sp = _ship_attr("subprocess")
        try:
            result = sp.run(["git", "-C", self.engine, "merge-base", "--is-ancestor", base, head],
                            env=self.env, stdin=sp.DEVNULL, capture_output=True, timeout=90)
        except (OSError, sp.TimeoutExpired):
            raise _ship_attr("Refused")(reason) from None
        _ship_attr("require")(result.returncode in (0, 1), reason)
        return result.returncode == 0

    def trees(self, base, heads):
        """Return the squash tree for the first head and the full ordered batch tree."""
        sha_fn = _ship_attr("sha")
        for index, head in enumerate(heads):
            tree = sha_fn(self.git("merge-tree", "--write-tree", base, head).strip(), "invalid_merge_tree")
            if index == 0:
                first = tree
            if index + 1 < len(heads):
                commit = self.git("-c", "user.name=Workro", "-c", "user.email=workro", "commit-tree", tree,
                                  "-p", base, "-p", head, "-m", "batch-check")
                base = sha_fn(commit.strip(), "invalid_batch_commit")
        return first, tree


# Fetch the check results and their commit together. A PR-number-only list can
# otherwise describe a different tip while the branch is being updated.
PR_CHECK_ID = """
query($owner:String!, $name:String!, $pr:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) { id headRefOid isInMergeQueue isMergeQueueEnabled autoMergeRequest { enabledAt } }
  }
}
"""
CHECK_QUERY = """
query($prId:ID!, $after:String) {
  node(id:$prId) {
    ... on PullRequest {
      headRefOid
      commits(last:1) { nodes { commit {
        oid
        statusCheckRollup { contexts(first:100, after:$after) {
          pageInfo { hasNextPage endCursor }
          nodes {
            __typename
            ... on CheckRun {
              databaseId name status conclusion startedAt completedAt isRequired(pullRequestId:$prId)
              checkSuite { workflowRun { workflow { name } } }
            }
            ... on StatusContext { context state isRequired(pullRequestId:$prId) }
          }
        } }
      } } }
    }
  }
}
"""


class Hosted:
    def __init__(self, repo):
        self.repo = repo
        self.env = _ship_attr("accept_core")._clean_git_env()
        for key in ("GH_REPO", "GH_DEBUG", "DEBUG", "BASH_ENV", "ENV"):
            self.env.pop(key, None)
        # Reuse accept's public service host, matching the pinned merge script.
        self.host = _ship_attr("accept_decide")._validate_pr_url.__kwdefaults__["expected_host"]
        self.env.update(GH_HOST=self.host, GH_PROMPT_DISABLED="1", GIT_NO_REPLACE_OBJECTS="1")
        self._printed_notices = set()
        # Ship sets its poll interval here. Other callers of Hosted read once.
        self.interval = None
        self.deadline = None
        self.dispatched_run = None

    def repeat(self, read):
        """Repeat a failed read, up to five failures in a row or the deadline of the current wait."""
        read_timeout = _ship_attr("READ_TIMEOUT")
        if self.interval is None:
            return read(read_timeout)
        time_mod = _ship_attr("time")
        read_failed_cls = _ship_attr("ReadFailed")
        final_kinds = _ship_attr("FINAL_KINDS")
        missing_reason = _ship_attr("MISSING_READ_REASON")
        failure = None

        def attempt():
            nonlocal failure
            timeout = read_timeout
            if failure is not None and self.deadline is not None:
                # Only a repeat is new, so only a repeat is held to the deadline.
                timeout = min(timeout, self.deadline - time_mod.monotonic())
                if timeout <= 0:
                    return None, "final"
            try:
                return read(timeout), None
            except read_failed_cls as exc:
                failure = exc
                return None, "final" if exc.detail in final_kinds else missing_reason

        math_mod = _ship_attr("math")
        value, error = _ship_attr("read_past_missing")(
            attempt, pause_s=self.interval, mono=time_mod.monotonic, slp=time_mod.sleep,
            deadline=math_mod.inf if self.deadline is None else self.deadline)
        if error:
            raise failure
        return value

    @contextmanager
    def read_deadline(self, deadline):
        previous = self.deadline
        self.deadline = deadline
        try:
            yield
        finally:
            self.deadline = previous

    def wait(self, probe, deadline, interval, reason):
        with self.read_deadline(deadline):
            return _ship_attr("wait_for")(probe, deadline, interval, reason)

    def api_endpoint(self, full_endpoint, body=None, *, reason="api_failed", missing_head=None, timeout=None,
                     method="POST"):
        core = _ship_attr("accept_core")
        json_mod = _ship_attr("json")
        read_failed_cls = _ship_attr("ReadFailed")
        args = ["gh", "api", full_endpoint, "--hostname", self.host]
        data = None
        if body is not None:
            args.extend(["--method", method, "--input", "-"])
            data = core._canonical_json_bytes(body)

        def parse(raw):
            return json_mod.loads(raw, object_pairs_hook=core._no_dup_object_pairs_hook,
                                  parse_constant=core._reject_json_constant)

        def read(timeout):
            try:
                doc = parse(_ship_attr("read_command")(args, reason, env=self.env, data=data, timeout=timeout))
            except read_failed_cls as exc:
                if missing_head is not None and exc.detail == "not_found":
                    raise read_failed_cls(reason, "run_not_found") from None
                raise
            except (ValueError, RecursionError):
                raise read_failed_cls(reason, "unreadable") from None
            if not isinstance(doc, dict):
                return doc
            if full_endpoint == "graphql" and doc.get("errors"):
                raise read_failed_cls(reason, _ship_attr("graphql_kind")(doc["errors"]))
            if missing_head is not None and missing_head(doc):
                raise read_failed_cls(reason, "empty_head")
            return doc

        # A request with a body writes, except for a query. A write is sent once.
        if timeout is not None:
            return read(timeout)
        if self.interval is not None and (body is None or full_endpoint == "graphql"):
            return self.repeat(read)
        raw = _ship_attr("command")(args, reason, env=self.env, data=data)
        try:
            return parse(raw)
        except (ValueError, RecursionError):
            raise _ship_attr("Refused")(reason) from None

    def api(self, endpoint, body=None, **options):
        url = endpoint if endpoint == "graphql" else f"repos/{self.repo}/{endpoint}"
        return self.api_endpoint(url, body, **options)

    def pages(self, endpoint, reason):
        """Read every page of a list. One page that cannot be understood spoils the whole answer."""
        read_failed_cls = _ship_attr("ReadFailed")
        rows, page = [], 1
        while True:
            part = self.api(f"{endpoint}{'&' if '?' in endpoint else '?'}per_page=100&page={page}", reason=reason)
            if not (isinstance(part, list) and len(part) <= 100 and all(isinstance(row, dict) for row in part)):
                raise read_failed_cls(reason, "unreadable")
            rows.extend(part)
            if len(part) < 100:
                return rows
            page += 1

    def graphql(self, query, **variables):
        response = self.api("graphql", {"query": query, "variables": variables}, reason="checks_unverified")
        _ship_attr("require")(not response.get("errors"), "checks_unverified")
        return response["data"]

    def main_sha(self, *, timeout=None):
        ref = self.api("git/ref/heads/main", timeout=timeout)
        _ship_attr("require")(ref["ref"] == "refs/heads/main" and ref["object"]["type"] == "commit", "invalid_main")
        return _ship_attr("sha")(ref["object"]["sha"], "invalid_main")

    def pull_info(self, number, *, reason="pr_unverified", timeout=None):
        pr = self.api(f"pulls/{number}", reason=reason, timeout=timeout)
        _ship_attr("require")(type(pr["number"]) is int and pr["number"] == number and pr["base"]["ref"] == "main"
                              and pr["base"]["repo"]["full_name"].lower() == self.repo.lower(), "pr_mismatch")
        return pr

    def pull(self, task, *, queued=False, merged=False, allow_open=False):
        req = _ship_attr("require")
        pr = self.pull_info(task.pr, reason="queued_head_not_open" if queued else "pr_unverified")
        if allow_open and pr["state"] == "open" and pr["merged"] is False and pr["head"]["sha"] == task.head:
            return pr
        expected_state = "closed" if merged else "open"
        reason = "merge_unverified" if merged else "pr_not_open"
        req(pr["state"] == expected_state and pr["merged"] is merged, "queued_head_not_open" if queued else reason)
        req(pr["head"]["sha"] == task.head, "queued_head_not_open" if queued else "pr_head_mismatch")
        return pr

    def _emit_stderr_once(self, line):
        if line not in self._printed_notices:
            self._printed_notices.add(line)
            _ship_attr("print", print)(line, file=_ship_attr("sys").stderr)

    def check_open(self, tasks, *, queued=False):
        """Check the pull requests and signatures. The last task is the target, unless all of them are queued."""
        refused_cls = _ship_attr("Refused")
        read_failed_cls = _ship_attr("ReadFailed")
        gate = _ship_attr("_load_deploy_gate")()
        try:
            droot = gate.resolve_deploy_root(self.env)
            policy = gate.load_signature_policy(droot)
        except gate.SignatureCheckError as exc:
            for notice in exc.notices:
                self._emit_stderr_once(f"workro-ship: {notice}")
            raise refused_cls(exc.code, detail=exc.message) from None
        for notice in policy.notices:
            self._emit_stderr_once(f"workro-ship: {notice}")

        try:
            merger_user = self.api_endpoint("user", reason="merger_missing")
        except read_failed_cls:
            raise
        except refused_cls:
            raise refused_cls("merger_missing", detail="gh signed-in user unavailable") from None
        try:
            merger_login = gate.validate_merger_user(merger_user, policy, tasks[-1].head)
        except gate.SignatureCheckError as exc:
            raise refused_cls(exc.code, detail=exc.message) from None

        failed_kind = ""

        def _api_json(endpoint, _context_sha, _label):
            nonlocal failed_kind
            try:
                return self.api_endpoint(endpoint, reason="api_failed")
            except refused_cls as exc:
                failed_kind = exc.detail
                raise gate.SignatureCheckError("api_failed", str(exc)) from None

        for task in tasks:
            pr = self.pull(task, queued=queued or task != tasks[-1])
            try:
                gate.verify_head_signatures(
                    repo=self.repo,
                    pr_num=task.pr,
                    head_sha=task.head,
                    policy=policy,
                    pr_detail=pr,
                    base_contexts=(gate.DEFAULT_REVIEW_CONTEXT,),
                    caller_tier="high" if task.risk == "high" else "normal",
                    merger_login=merger_login,
                    api_json=_api_json,
                )
            except gate.SignatureCheckError as exc:
                refusal = refused_cls(exc.code, detail=failed_kind or exc.message)
                refusal.tier = exc.tier
                raise refusal from None

    def status(self, head, state, reason):
        req = _ship_attr("require")
        context = _ship_attr("CONTEXT")
        req(not context.startswith("88/"), "status_write_failed")
        body = {"context": context, "state": state, "description": reason}
        result = self.api(f"statuses/{head}", body, reason="status_write_failed")
        req(result.get("context") == context and result.get("state") == state, "status_write_failed")

    def dispatch(self, main, heads):
        body = {"ref": "main", "return_run_details": True,
                "inputs": {"base_sha": main, "head_shas": " ".join(heads)}}
        response = self.api("actions/workflows/merge-gate.yml/dispatches", body, reason="dispatch_unconfirmed")
        run_id = response.get("workflow_run_id")
        _ship_attr("require")(type(run_id) is int and run_id > 0, "dispatch_unconfirmed")
        self.dispatched_run = run_id
        return run_id

    def gate_run(self, endpoint, run_id, main):
        workflow = _ship_attr("WORKFLOW")
        refused_cls = _ship_attr("Refused")

        def bound(run, *, check_head=True):
            return (type(run["id"]) is int and run["id"] == run_id and (not check_head or run["head_sha"] == main)
                    and run["head_branch"] == "main" and run["event"] == "workflow_dispatch"
                    and run["path"] in (workflow, workflow + "@main", workflow + "@refs/heads/main")
                    and run["repository"]["full_name"].lower() == self.repo.lower()
                    and run["head_repository"]["full_name"].lower() == self.repo.lower()
                    and type(run["run_attempt"]) is int)

        def missing_head(run):
            if run.get("head_sha") not in (None, ""):
                return False
            try:
                if bound(run, check_head=False):
                    self.gate_result(run)  # A pending or green run can still acquire its head.
                    return True
            except (refused_cls, KeyError, TypeError, AttributeError):
                pass  # Let ordinary validation report its original refusal.
            return False

        fresh = run_id == self.dispatched_run and endpoint == f"actions/runs/{run_id}"
        run = self.api(endpoint, reason="run_binding_mismatch", missing_head=missing_head if fresh else None)
        _ship_attr("require")(bound(run), "run_binding_mismatch")
        return run

    def gate_green(self, run_id, main, *, inspect_rerun=False):
        endpoint = f"actions/runs/{run_id}"
        run = self.gate_run(endpoint, run_id, main)
        if inspect_rerun and run["run_attempt"] > 1:
            # A legacy journal may lack an outcome. The original attempt can prove
            # failure and trigger a new dispatch. Only the latest attempt can pass below.
            first = self.gate_run(f"{endpoint}/attempts/1", run_id, main)
            _ship_attr("require")(first["run_attempt"] == 1, "run_binding_mismatch")
            if first["status"] == "completed" and first["conclusion"] != "success":
                raise _ship_attr("GateFailed")()
        return self.gate_result(run)

    @staticmethod
    def gate_result(run):
        req = _ship_attr("require")
        req(run["run_attempt"] == 1, "run_binding_mismatch")
        if run["status"] != "completed":
            req(run["status"] in ("queued", "in_progress", "waiting", "pending", "requested"), "gate_failed")
            return False
        if run["conclusion"] != "success":
            raise _ship_attr("GateFailed")()
        return True

    def check_tree(self, run_id, expected):
        req = _ship_attr("require")
        path_cls = _ship_attr("Path")
        os_mod = _ship_attr("os")
        re_mod = _ship_attr("re")
        gate_summary = _ship_attr("GATE_SUMMARY")
        with _ship_attr("tempfile").TemporaryDirectory() as scratch:
            directory = path_cls(os_mod.path.realpath(scratch))
            _ship_attr("command")(
                ["gh", "run", "download", str(run_id), "-R", f"{self.host}/{self.repo}", "-n", "merge-gate-record",
                 "-D", str(directory)], "gate_record_missing", env=self.env)
            path = directory / "merge-gate-record"
            req(list(directory.iterdir()) == [path], "gate_record_invalid")
            lines = _ship_attr("read_text")(path, "gate_record_missing").splitlines()
            req(len(lines) == 5, "gate_record_invalid")
            req(lines[0] == expected, "gate_tree_mismatch")
            req(all(gate_summary.fullmatch(line) for line in lines[1:3]) and lines[3] == "leak=0"
                and re_mod.fullmatch(r"suite_seconds=(?:0|[1-9][0-9]*)", lines[4]), "gate_record_invalid")

    def checks(self, task):
        req = _ship_attr("require")
        context = _ship_attr("CONTEXT")
        pub_field = _ship_attr("public_field")
        dt_cls = _ship_attr("datetime")
        owner, name = self.repo.split("/")
        pr = self.graphql(_ship_attr("PR_CHECK_ID"), owner=owner, name=name, pr=task.pr)["repository"]["pullRequest"]
        req(pr["headRefOid"] == task.head, "pr_head_mismatch")
        req(pr["isInMergeQueue"] is False and pr["isMergeQueueEnabled"] is False
            and pr["autoMergeRequest"] is None, "automatic_merge_enabled")
        checks = self.check_contexts(task.head, pr["id"])
        pending = False
        durations, jobs = [], set()
        for check in checks:
            req(type(check["isRequired"]) is bool, "checks_unverified")
            if check["__typename"] == "StatusContext":
                if check["isRequired"]:
                    req(check["context"] != context, "ship_status_required_before_merge")
                    req(check["state"] in ("SUCCESS", "PENDING", "EXPECTED"), "required_check_failed")
                    pending |= check["state"] != "SUCCESS"
                continue
            req(check["__typename"] == "CheckRun", "checks_unverified")
            complete = check["status"] == "COMPLETED"
            if check["isRequired"] and complete:
                req(check["conclusion"] == "SUCCESS", "required_check_failed")
            pending |= check["isRequired"] and not complete
            if not (complete and "ubuntu" in check["name"].lower()):
                continue
            name = check["name"]
            req(pub_field(name, r"[\w .(),/+:-]+"), "invalid_job_name")
            try:
                start, end = (dt_cls.fromisoformat(check[key].replace("Z", "+00:00"))
                              for key in ("startedAt", "completedAt"))
            except (ValueError, AttributeError, KeyError):
                raise _ship_attr("Refused")("invalid_job_duration") from None
            req(start.tzinfo and end.tzinfo and end >= start, "invalid_job_duration")
            jobs.add(name)
            durations.append(f"{name} {int((end - start).total_seconds())}s")
        expected_jobs = {"test (ubuntu-latest, py3.9)", "test (ubuntu-latest, py3.12)"}
        return None if pending or not expected_jobs <= jobs else sorted(durations)

    def check_contexts(self, head, pr_id):
        req = _ship_attr("require")
        check_query = _ship_attr("CHECK_QUERY")
        cursor, seen = None, set()
        while True:
            pr = self.graphql(check_query, prId=pr_id, after=cursor)["node"]
            commit = pr["commits"]["nodes"][0]["commit"]
            req(pr["headRefOid"] == commit["oid"] == head, "pr_head_mismatch")
            if not commit["statusCheckRollup"]:
                return
            contexts = commit["statusCheckRollup"]["contexts"]
            yield from contexts["nodes"]
            page = contexts["pageInfo"]
            req(type(page["hasNextPage"]) is bool, "checks_incomplete")
            if not page["hasNextPage"]:
                return
            cursor = page["endCursor"]
            req(isinstance(cursor, str) and cursor and cursor not in seen, "checks_incomplete")
            seen.add(cursor)

    def verify_merge(self, task, main, tree):
        return self.verify_squash(self.pull(task, merged=True), main, tree)

    def verify_squash(self, pr, main, tree, *, timeout=None):
        req = _ship_attr("require")
        commit = _ship_attr("sha")(pr["merge_commit_sha"], "merge_unverified")
        squash = self.api(f"git/commits/{commit}", timeout=timeout)
        req(squash["sha"] == commit, "merge_unverified")
        req(len(squash["parents"]) == 1 and squash["parents"][0]["sha"] == main, "merge_parent_mismatch")
        req(squash["tree"]["sha"] == tree, "merge_tree_mismatch")
        return commit


def check_gate(hosted, binding, run_id, deadline, interval, *, ready=False):
    if not ready:
        hosted.wait(lambda: hosted.gate_green(run_id, binding.main), deadline, interval, "gate_timeout")
    hosted.check_tree(run_id, binding.tree)


@dataclass(frozen=True)
class Landing:
    """The merged batch that carried a head."""

    batch: int
    commit: str


def is_batch(repo, pr):
    head = pr["head"]
    batch_prefix = _ship_attr("BATCH_PREFIX")
    sha_re = _ship_attr("SHA")
    # GitHub names no repository for the head of a deleted fork.
    return (head["repo"] is not None and head["repo"]["full_name"].lower() == repo.lower()
            and head["ref"].startswith(batch_prefix) and sha_re.fullmatch(head["ref"][len(batch_prefix):]) is not None
            and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"].lower() == repo.lower())


def find_landing(hosted, engine, head):
    """Return the landing of this head, or None if it is in no merged batch.

    Every other end raises LANDING_UNVERIFIED with the kind of the failure.
    """
    req = _ship_attr("require")
    landing_unverified = _ship_attr("LANDING_UNVERIFIED")
    is_batch_fn = _ship_attr("is_batch")
    sha_fn = _ship_attr("sha")
    refused_cls = _ship_attr("Refused")
    read_failed_cls = _ship_attr("ReadFailed")
    squash_mismatch = _ship_attr("SQUASH_MISMATCH")
    try:
        numbers = []
        for row in hosted.pages(f"commits/{head}/pulls", landing_unverified):
            number, merged_at = row["number"], row["merged_at"]
            req(type(number) is int and number > 0 and (merged_at is None or merged_at and isinstance(merged_at, str)),
                landing_unverified)
            if merged_at and is_batch_fn(hosted.repo, row):
                numbers.append(number)
        unproven = None
        for number in dict.fromkeys(numbers):
            pr = hosted.pull_info(number, reason=landing_unverified)
            req(pr["merged"] is True and is_batch_fn(hosted.repo, pr), landing_unverified)
            # Main is read after the merge was seen, so it holds the start of the chain.
            chain, _ = _ship_attr("batch_proof").read_chain(
                engine, hosted.main_sha(), sha_fn(pr["head"]["sha"], landing_unverified), hosted.repeat)
            if chain is None:
                unproven = _ship_attr("CHAIN_UNREAD")  # GitHub names this batch for the head, so it may have carried it.
                continue
            if head not in chain.members:
                continue
            try:
                return _ship_attr("Landing")(number, hosted.verify_squash(pr, chain.start, chain.tree))
            except refused_cls as exc:
                if str(exc) not in squash_mismatch:
                    raise
                unproven = _ship_attr("SQUASH_UNPROVEN")
    except (refused_cls, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        kind = exc.detail if isinstance(exc, read_failed_cls) else "unreadable"
        raise read_failed_cls(landing_unverified, kind) from None
    if unproven:
        raise read_failed_cls(landing_unverified, unproven)
    return None


def refuse_landed(hosted, engine, tasks):
    """The squash of a batch leaves its members outside main. Another merge of one could undo a later change."""
    req = _ship_attr("require")
    find_landing_fn = _ship_attr("find_landing")
    head_landed = _ship_attr("HEAD_LANDED")
    for task in tasks:
        req(find_landing_fn(hosted, engine, task.head) is None, head_landed)


__all__ = [
    "BASE_NOT_IN_MAIN",
    "BATCH_PREFIX",
    "CHAIN_UNREAD",
    "CHECK_QUERY",
    "CONTEXT",
    "CommandFailed",
    "FAILURE_TEXT",
    "FINAL_KINDS",
    "GATE_SUMMARY",
    "GateFailed",
    "HEAD_LANDED",
    "HTTP_CODE",
    "Hosted",
    "LANDING_UNVERIFIED",
    "Landing",
    "MERGE_BASE_MISMATCH",
    "PR_CHECK_ID",
    "READ_TIMEOUT",
    "ReadFailed",
    "Refused",
    "SHA",
    "SQUASH_MISMATCH",
    "SQUASH_UNPROVEN",
    "Snapshot",
    "WORKFLOW",
    "check_gate",
    "command",
    "failure_kind",
    "find_landing",
    "graphql_errors",
    "graphql_kind",
    "is_batch",
    "public_field",
    "read_command",
    "read_text",
    "refuse_landed",
    "require",
    "sha",
    "wait_for",
]

_LOCAL_DEFAULTS.update({
    name: globals()[name]
    for name in (
        *__all__,
        "MISSING_READ_REASON",
        "Path",
        "accept_core",
        "accept_decide",
        "accept_fs",
        "accept_paths",
        "accept_policy",
        "datetime",
        "json",
        "math",
        "os",
        "re",
        "read_past_missing",
        "replace",
        "subprocess",
        "sys",
        "tempfile",
        "time",
    )
})
