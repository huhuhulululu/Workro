"""Ship one reviewed PR using a recorded hosted merge gate.

ship, merge-pr.sh and the deploy gate share the same signature verifier in
scripts/lib/deploy_gate.py. All required contexts must pass (AND): 88/review
for every tier, plus 88/blind for high tier (and any 88/blind status present
on the head must be valid at any tier).

Main can advance between the last read and the hosted squash. The merge
request pins the PR head only. A server-side control is needed to close that
window. A squash with an unexpected parent or tree receives a failure status.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
import errno
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from . import accept_core, accept_decide, accept_fs, accept_paths, accept_policy, accept_store
from .ledger import Ledger, resolve_state_dir
from .model_lineage import infer_family_from_model
from .remote_dispatch import MISSING_READ_REASON, read_past_missing


ROOT = Path(__file__).resolve().parents[2]
MERGE_SCRIPT = ROOT / "scripts/ops/merge-pr.sh"
DEPLOY_GATE_SCRIPT = ROOT / "scripts/lib/deploy_gate.py"
WORKFLOW = ".github/workflows/merge-gate.yml"
CONTEXT = "workro/ship"
_DEPLOY_GATE_MODULE = None


def _load_deploy_gate():
    global _DEPLOY_GATE_MODULE
    if _DEPLOY_GATE_MODULE is not None:
        return _DEPLOY_GATE_MODULE
    require(not DEPLOY_GATE_SCRIPT.is_symlink() and DEPLOY_GATE_SCRIPT.is_file(), "deploy_gate_unavailable")
    spec = importlib.util.spec_from_file_location("_workro_deploy_gate", str(DEPLOY_GATE_SCRIPT))
    require(spec is not None and spec.loader is not None, "deploy_gate_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _DEPLOY_GATE_MODULE = module
    return module
BASE_NOT_IN_MAIN = "task_base_not_in_main"
MERGE_BASE_MISMATCH = "task_merge_base_mismatch"
SHA = re.compile(r"[a-f0-9]{40}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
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

    def __init__(self, reason, kind, *, again=True, record=None):
        super().__init__(reason, detail=kind)
        self.again = again
        self.record = record


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def sha(value, reason):
    require(isinstance(value, str) and SHA.fullmatch(value.lower()), reason)
    return value.lower()


def read_text(path, reason):
    raw, error = accept_fs._read_regular_bytes_nofollow(path, max_bytes=1024 * 1024)
    require(not error, reason)
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise Refused(reason) from None


def read_json(path, reason):
    doc, error = accept_core._loads_json_strict(read_text(path, reason))
    require(not error, reason)
    return doc


def public_field(text, pattern):
    return (isinstance(text, str) and re.fullmatch(pattern, text, flags=re.ASCII)
            and accept_core._redact_error_text(text) == text)


@dataclass(frozen=True)
class Task:
    pr: int
    head: str
    base_sha: str
    risk: str
    allowed_files: list[str]
    engine_state_dir: str
    verdicts: list[str]

    @classmethod
    def parse(cls, doc, parent):
        require(set(doc) <= set(cls.__annotations__) | {"task_file"}, "invalid_task")
        pr, risk = doc.get("pr"), doc.get("risk")
        require(type(pr) is int and pr > 0, "invalid_pr")
        require(risk in ("normal", "high", "small"), "invalid_risk")
        head = sha(doc.get("head"), "invalid_head")
        base, allowed = doc.get("base_sha"), doc.get("allowed_files")
        if doc.get("task_file") is not None:
            require(not allowed and isinstance(doc["task_file"], str), "ambiguous_scope")
            text = read_text(parent / doc["task_file"], "invalid_task_file")
            scopes = re.findall(r"(?im)^Allowed files:[ \t]*(.+)$", text)
            bases = re.findall(r"(?im)^Base:[ \t]*(.*)$", text)
            require(len(scopes) == 1 and len(bases) <= 1, "ambiguous_task")
            allowed = [item.strip() for item in scopes[0].split(",")]
            if bases:
                task_base = sha(bases[0].strip(), "invalid_base")
                require(base is None or sha(base, "invalid_base") == task_base, "task_base_mismatch")
                base = task_base
        require(isinstance(allowed, list) and allowed and all(
            not accept_paths._validate_owned_pattern(item)[1] for item in allowed), "invalid_allowed_files")
        state = doc.get("engine_state_dir")
        require(isinstance(state, str) and state.strip(), "invalid_engine_state")
        directory = resolve_state_dir(str(parent / state))
        paths = doc.get("verdicts")
        require(isinstance(paths, list) and paths, "missing_verdict_file")
        reports = []
        for path in paths:
            require(isinstance(path, str), "invalid_report_file")
            if os.path.isabs(path):
                path = os.path.relpath(path, directory)
            require(not accept_paths._validate_git_literal_path(path)[1] and public_field(path, r"[\w./-]+"),
                    "invalid_report_file")
            reports.append(path)
        return cls(pr, head, sha(base, "invalid_base"), risk, allowed, directory, reports)


def coverage(repo, task, diff):
    """Bind identical approval documents to distinct nodes via their recorded report paths."""
    directory = Path(task.engine_state_dir)
    for name in ("ledger.jsonl", "ledger.jsonl.lock"):
        path = directory / name
        require(path.is_file() and not path.is_symlink(), "invalid_engine_state")
    for name in ("evidence", "evidence/accepted_reviews"):
        path = directory / name
        require(path.is_dir() and not path.is_symlink(), "invalid_engine_state")
    ledger = Ledger(task.engine_state_dir)
    binding = (repo, task.base_sha, task.head)
    with ledger.exclusive_lock():
        events, error, _ = accept_core._safe_read_ledger_events(ledger)
        require(not error, "invalid_engine_ledger")
        decisions, receipts, submissions = {}, {}, {}
        for event in events:
            event_type = event.get("type")
            node = event.get("node")
            if event_type == "submit" and event.get("status") == "submitted":
                submissions[node] = event
                receipts.pop(node, None)
            if event_type == "receipt":
                receipts[node] = event
            if event_type in ("accept", "reject", "submit"):
                decisions[node] = event
        writers = [event for event in decisions.values()
                   if event.get("type") == "accept" and event.get("node_type") == "implement"
                   and (event.get("repo"), event.get("commit"), event.get("sha")) == binding
                   and event.get("diff_sha256") == diff]
        require(len(writers) == 1, "writer_proof_mismatch")
        writer_event = writers[0]
        writer_node = writer_event["node"]
        writer_receipt = receipts.get(writer_node, {})
        writer_submit = submissions.get(writer_node, {})
        writer = accept_policy.normalize_family(writer_event.get("family"))
        if not writer and writer_event.get("reason") == "remote_accept_ok":
            writer, _, error, _ = accept_decide._resolve_trusted_writer_actual_family(
                ledger=ledger, node=writer_node, repo=repo, attempt=writer_event.get("attempt"),
                fence=writer_event.get("fence"), writer_actual=None, writer_family=None)
            require(not error and writer_receipt.get("commit") == task.head
                    and writer_receipt.get("status") == "completed", "writer_proof_mismatch")
        require(writer and writer_event.get("status") == "accepted", "writer_proof_mismatch")
        if task.risk != "high":
            require("high" not in (writer_event.get("risk"), writer_submit.get("risk"))
                    and not accept_policy._recorded_high_risk(ledger, events, writer_node), "risk_mismatch")
        lines = {}
        reviewer_families = {}
        for path in task.verdicts:
            verdict, _, error, detail = accept_policy.read_bound_review(task.engine_state_dir, path, binding)
            if error == "invalid_binding":
                field = detail.split()[1]
                raise Refused(f"verdict_{field}_mismatch")
            require(not error, error)
            require(verdict["diff_sha256"] == diff, "diff_hash_mismatch")
            require(verdict["verdict"] == "approve", "verdict_not_approve")
            nodes = [node for node, receipt in receipts.items()
                     if receipt.get("node_type") == "review" and receipt.get("report_path") == path
                     and receipt.get("status") == "completed" and receipt.get("exit_code", 0) == 0]
            require(len(nodes) == 1 and isinstance(nodes[0], str), "review_proof_mismatch")
            node = nodes[0]
            record, error, _ = accept_store._load_accepted_review_record(ledger, node)
            digest = accept_core._canonical_sha256(verdict)
            require(not error and record["verdict_sha256"] == digest and record["diff_sha256"] == diff
                    and (record["repo"], record["base"], record["tip"]) == binding, "review_proof_mismatch")
            family, model = record["served_family"], record["served_model"]
            require(infer_family_from_model(model) == family and public_field(model, r"[\w./:+-]+")
                    and decisions.get(node, {}).get("type") == "accept"
                    and decisions[node].get("status") == "accepted"
                    and accept_decide._has_bound_reviewer_intake_proof(
                        events, review_node=node, repo=repo, base_sha=task.base_sha, tip_sha=task.head,
                        diff_sha256=diff, verdict_sha256=digest, served_family=family, served_model=model),
                    "review_proof_mismatch")
            reviewer_families[node] = family
            if family != writer:
                lines[family] = (f"family={family} range={task.base_sha}..{task.head} "
                                 f"diff={diff} verdict={path} model={model}")
        if task.risk == "high":
            require(len(task.verdicts) == len(accept_policy.HIGH_RISK_REVIEW_ROLES), "insufficient_families")
            error = accept_policy._accepted_review_error(
                ledger, events, reviewer_families, node=writer_node, repo=repo, base=task.base_sha,
                tip=task.head, diff=diff, writer_family=writer,
            )
            require(not error, "insufficient_families")
        require(lines, "insufficient_families")
        return sorted(lines.values())


def command(argv, reason, *, env, data=None, timeout=90, pass_fds=()):
    try:
        result = subprocess.run(argv, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
                                capture_output=True, timeout=timeout, pass_fds=pass_fds)
        if result.returncode != 0:
            raise CommandFailed(reason, result)
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise Refused(reason) from None


# Kinds that another read cannot change. Every other kind is worth a repeat.
FINAL_KINDS = ("refused_credentials", "not_found", "invalid_request")
HTTP_CODE = re.compile(r"\bHTTP (\d{3})\b|returned error: (\d{3})")
FAILURE_TEXT = (
    ("refused_credentials", r"gh auth login|authentication (?:failed|required)|bad credentials|could not read (?:username|password)"
                            r"|permission denied|access denied|host key verification failed"),
    ("not_found", r"not our ref|couldn't find remote ref|repository .*not found|no artifact matches|no valid artifacts found"),
    ("invalid_request", r"does not appear to be a git repository"),
    ("timeout", r"timed? ?out|deadline exceeded"),
    ("network", r"error connecting|dial tcp|connection|could not resolve|no such host|network|\beof\b|\btls\b|\bssl\b"
                r"|rpc failed|hung up"),
    ("unreadable", r"invalid character|unexpected end of json"),
)


def failure_kind(returncode, stderr):
    """Name the failure of gh or git from its exit status and the error text it printed."""
    text = stderr.decode("utf-8", errors="replace").lower()
    match = HTTP_CODE.search(stderr.decode("utf-8", errors="replace"))
    code = int(match[1] or match[2]) if match else 0
    if code == 429 or "rate limit" in text or "abuse detection" in text:
        return "rate_limit"
    if code >= 500:
        return "server_error"
    if code >= 400:
        return {401: "refused_credentials", 403: "refused_credentials", 407: "refused_credentials",
                404: "not_found", 410: "not_found", 408: "timeout"}.get(code, "invalid_request")
    if returncode == 4:  # gh reports a missing sign-in with this status.
        return "refused_credentials"
    return next((kind for kind, pattern in FAILURE_TEXT if re.search(pattern, text)), "no_answer")


def graphql_kind(errors):
    """Name the failure of a query. One error that is final makes the whole answer final."""
    kinds = []
    for error in errors if isinstance(errors, list) else [errors]:
        kind, text = (value.lower() if isinstance(value, str) else ""
                      for value in (field(error, "type"), field(error, "message")))
        if not (kind or text):
            kinds.append("unreadable")
            continue
        if "rate_limit" in kind or "rate limit" in text:
            kinds.append("rate_limit")
        elif kind in ("forbidden", "insufficient_scopes", "unauthorized"):
            kinds.append("refused_credentials")
        elif kind == "not_found":
            kinds.append("not_found")
        elif (kind in ("internal", "internal_error", "service_unavailable")
              or re.search(r"something went wrong|timed? ?out|temporar|try again", text)):
            kinds.append("server_error")
        else:
            kinds.append("invalid_request")
    return next((kind for kind in kinds if kind in FINAL_KINDS), kinds[0])


def read_command(argv, reason, *, env, data=None, deadline=None):
    """Run one read. A failure carries its kind."""
    timeout = 90 if deadline is None else min(90, deadline - time.monotonic())
    if timeout <= 0:
        raise ReadFailed(reason, "timeout")
    try:
        result = subprocess.run(argv, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
                                capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ReadFailed(reason, "timeout") from None
    except OSError:
        raise ReadFailed(reason, "no_answer") from None
    if result.returncode != 0:
        kind = failure_kind(result.returncode, result.stderr)
        if kind not in FINAL_KINDS and not HTTP_CODE.search(result.stderr.decode("utf-8", errors="replace")):
            # gh prints the body of an answered query that holds errors, and exits with 1.
            try:
                errors = field(json.loads(result.stdout), "errors")
            except (ValueError, RecursionError):
                errors = None
            kind = graphql_kind(errors) if errors else kind
        raise ReadFailed(reason, kind, again=kind not in FINAL_KINDS)
    if deadline is not None and time.monotonic() >= deadline:
        raise ReadFailed(reason, "timeout")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError:
        raise ReadFailed(reason, "unreadable") from None


def field(value, name):
    """Return the named field, or None when any part of its path is missing."""
    for key in name.split("."):
        if isinstance(value, list):
            value = value[int(key)] if key.isdigit() and int(key) < len(value) else None
        elif isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def empty(value):
    return value is None or value in ("", [], {})


def is_text(expected):
    return lambda value: isinstance(value, str) and value.lower() == expected.lower()


def check_record(record, reason, *fields, missing_reasons=None):
    """Refuse a wrong field at once. Report an empty one as a failed read when no field is wrong."""
    if not isinstance(record, dict):
        raise ReadFailed(reason, "unreadable")
    missing = None
    for name, accept, wrong in fields:
        value = field(record, name)
        if empty(value):
            missing = missing or name
        else:
            require(accept(value), wrong)
    if missing:
        raise ReadFailed((missing_reasons or {}).get(missing, reason), f"empty_field {missing}")
    return record


class Snapshot:
    """Fetch and construct temporary trees without changing the operator's checkout or refs."""

    def __init__(self, engine, scratch, main, tasks, repeat):
        self.engine = engine
        self.env = dict(accept_core._clean_git_env(), GIT_NO_REPLACE_OBJECTS="1")
        objects = self.git("rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        require(os.path.isabs(objects) and os.pathsep not in objects, "invalid_checkout")
        self.env.update(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        fetch = ["git", "-C", engine, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                 "--no-auto-maintenance", "--refmap=", "origin", main, *(task.head for task in tasks)]
        repeat(lambda: read_command(fetch, "git_fetch_failed", env=dict(self.env, LC_ALL="C")))
        self.ranges = {task.head: self.check_ancestry(main, task) for task in tasks}

    def git(self, *args, reason=None, data=None):
        return command(["git", "-C", self.engine, *args], reason or f"git_{args[0]}_failed", env=self.env, data=data)

    def diff(self, base, head, reason="diff_compute_failed"):
        def runner(argv, *, cwd, env, timeout):
            result = subprocess.run(argv, cwd=cwd, env=self.env, timeout=timeout,
                                    stdin=subprocess.DEVNULL, capture_output=True)
            return result.returncode, result.stdout.decode("utf-8"), ""

        digest, patch, error = accept_fs.compute_diff_sha256(self.engine, base, head, runner=runner)
        require(not error, reason)
        return digest, patch

    def patch_id(self, patch):
        output = self.git("patch-id", "--verbatim", data=patch.encode("utf-8"), reason=MERGE_BASE_MISMATCH)
        fields = output.split()
        require(len(fields) == 2 and fields[1] == "0" * 40, MERGE_BASE_MISMATCH)
        return sha(fields[0], MERGE_BASE_MISMATCH)

    def validate_task(self, repo, task):
        merge_base, reviewed = self.ranges[task.head]
        digest, patch = self.diff(merge_base, task.head)
        carried = None
        if merge_base != task.base_sha:
            # The original digest still binds every receipt, verdict and ledger decision.
            digest, original = self.diff(reviewed.base_sha, reviewed.head, MERGE_BASE_MISMATCH)
            verdict_id, head_id = self.patch_id(original), self.patch_id(patch)
            require(verdict_id == head_id, MERGE_BASE_MISMATCH)
            carried = (f"carried_verdict_range={reviewed.base_sha}..{reviewed.head} head_range={merge_base}..{task.head} "
                       f"verdict_patch_id_verbatim={verdict_id} head_patch_id_verbatim={head_id}")

        names = self.git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z",
                         f"{merge_base}..{task.head}")
        require(names.endswith("\0"), "missing_changed_files")
        for name in names[:-1].split("\0"):
            require(accept_paths.path_within_owned_files(name, task.allowed_files), "out_of_scope_file")
        lines = coverage(repo, reviewed, digest)
        if carried:
            lines.append(carried)
        return lines

    def check_ancestry(self, main, task):
        require(self.is_ancestor(task.base_sha, task.head), "task_base_not_ancestor")
        require(not self.is_ancestor(task.head, main), "head_already_in_main")
        bases = self.git("merge-base", "--all", main, task.head, reason=MERGE_BASE_MISMATCH).splitlines()
        require(len(bases) == 1, MERGE_BASE_MISMATCH)
        merge_base = sha(bases[0], MERGE_BASE_MISMATCH)
        reviewed = task
        if merge_base != task.base_sha:
            # Discover a candidate tip only. coverage rechecks all reports against it under the ledger lock.
            verdict, _, error, _ = accept_policy.read_bound_review(task.engine_state_dir, task.verdicts[0], None)
            require(not error and verdict["base"] == task.base_sha, MERGE_BASE_MISMATCH)
            tip = sha(verdict["tip"], MERGE_BASE_MISMATCH)
            if tip != task.head:
                require(self.is_ancestor(tip, task.head, MERGE_BASE_MISMATCH)
                        and self.is_ancestor(task.base_sha, tip, MERGE_BASE_MISMATCH), MERGE_BASE_MISMATCH)
                reviewed = replace(task, head=tip)
        require(self.is_ancestor(task.base_sha, main),
                BASE_NOT_IN_MAIN if reviewed.head == task.head else MERGE_BASE_MISMATCH)
        return merge_base, reviewed

    def is_ancestor(self, base, head, reason="ancestry_unverified"):
        try:
            result = subprocess.run(["git", "-C", self.engine, "merge-base", "--is-ancestor", base, head],
                                    env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired):
            raise Refused(reason) from None
        require(result.returncode in (0, 1), reason)
        return result.returncode == 0

    def trees(self, base, heads):
        """Return the squash tree for the first head and the full ordered batch tree."""
        for index, head in enumerate(heads):
            tree = sha(self.git("merge-tree", "--write-tree", base, head).strip(), "invalid_merge_tree")
            if index == 0:
                first = tree
            if index + 1 < len(heads):
                commit = self.git("-c", "user.name=Workro", "-c", "user.email=workro", "commit-tree", tree,
                                  "-p", base, "-p", head, "-m", "batch-check")
                base = sha(commit.strip(), "invalid_batch_commit")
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
              name status conclusion startedAt completedAt isRequired(pullRequestId:$prId)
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
        self.env = accept_core._clean_git_env()
        for key in ("GH_REPO", "GH_DEBUG", "DEBUG", "BASH_ENV", "ENV"):
            self.env.pop(key, None)
        # Reuse accept's public service host, matching the pinned merge script.
        self.host = accept_decide._validate_pr_url.__kwdefaults__["expected_host"]
        self.env.update(GH_HOST=self.host, GH_PROMPT_DISABLED="1", GIT_NO_REPLACE_OBJECTS="1")
        self._printed_notices = set()
        # Ship sets its poll interval here. Other callers of Hosted poll on their own and read once.
        self.interval = None
        self.deadline = None
        self._cmd_deadline = None
        self.dispatched_run = None

    def repeat(self, probe):
        """Repeat a failed read, up to five failures in a row or the deadline of the current wait."""
        if self.interval is None:
            return probe()
        failure = None

        def read():
            nonlocal failure
            if failure is not None and self.deadline is not None and time.monotonic() >= self.deadline:
                raise failure
            previous = self._cmd_deadline
            # Leave the first attempt outside the wait deadline, matching the base single read.
            self._cmd_deadline = self.deadline if failure is not None else None
            try:
                return probe(), None
            except ReadFailed as exc:
                failure = exc
                return None, MISSING_READ_REASON if exc.again else "final"
            finally:
                self._cmd_deadline = previous

        value, error = read_past_missing(read, pause_s=self.interval, mono=time.monotonic, slp=time.sleep,
                                         deadline=math.inf if self.deadline is None else self.deadline)
        if error:
            raise failure
        return value

    @contextmanager
    def until(self, deadline):
        previous = self.deadline
        self.deadline = deadline
        try:
            yield
        finally:
            self.deadline = previous

    def wait(self, probe, deadline, interval, reason):
        with self.until(deadline):
            return wait_for(probe, deadline, interval, reason)

    def fetch(self, full_endpoint, body=None, *, reason="api_failed"):
        args = ["gh", "api", full_endpoint, "--hostname", self.host]
        data = None
        if body is not None:
            args.extend(["--method", "POST", "--input", "-"])
            data = accept_core._canonical_json_bytes(body)
        raw = read_command(args, reason, env=self.env, data=data, deadline=self._cmd_deadline)
        try:
            return json.loads(raw, object_pairs_hook=accept_core._no_dup_object_pairs_hook,
                              parse_constant=accept_core._reject_json_constant)
        except (ValueError, RecursionError):
            raise ReadFailed(reason, "unreadable") from None

    def api_endpoint(self, full_endpoint, body=None, *, reason="api_failed"):
        """Send one request once."""
        try:
            return self.fetch(full_endpoint, body, reason=reason)
        except ReadFailed:
            raise Refused(reason) from None

    def read(self, endpoint, check, *, reason="api_failed"):
        return self.repeat(lambda: check(self.fetch(f"repos/{self.repo}/{endpoint}", reason=reason)))

    def api(self, endpoint, body=None, *, reason="api_failed"):
        url = endpoint if endpoint == "graphql" else f"repos/{self.repo}/{endpoint}"
        return self.api_endpoint(url, body, reason=reason)

    def graphql(self, query, check, **variables):
        def probe():
            response = self.fetch("graphql", {"query": query, "variables": variables}, reason="checks_unverified")
            if errors := field(response, "errors"):
                kind = graphql_kind(errors)
                raise ReadFailed("checks_unverified", kind, again=kind not in FINAL_KINDS)
            return check(response)

        return self.repeat(probe)

    def main_sha(self):
        ref = self.read("git/ref/heads/main", lambda doc: check_record(
            doc, "invalid_main",
            ("ref", lambda value: value == "refs/heads/main", "invalid_main"),
            ("object.type", lambda value: value == "commit", "invalid_main"),
            ("object.sha", lambda value: sha(value, "invalid_main"), "invalid_main")))
        return ref["object"]["sha"].lower()

    def pull(self, task, *, queued=False, merged=False, files=False):
        unread = "queued_head_not_open" if queued else "pr_unverified"
        state = "queued_head_not_open" if queued else "merge_unverified" if merged else "pr_not_open"
        fields = [("number", lambda value: value == task.pr, "pr_mismatch"),
                  ("base.ref", lambda value: value == "main", "pr_mismatch"),
                  ("base.repo.full_name", is_text(self.repo), "pr_mismatch"),
                  ("state", lambda value: value == ("closed" if merged else "open"), state),
                  ("merged", lambda value: value is merged, state),
                  ("head.sha", lambda value: value == task.head, "queued_head_not_open" if queued else "pr_head_mismatch")]
        if merged:
            fields.append(("merge_commit_sha", lambda value: sha(value, "merge_unverified"), "merge_unverified"))
        if files:
            # The changed-files verifier binds its pages to the PR count and base SHA.
            fields.append(("changed_files", lambda value: True, unread))
            fields.append(("base.sha", lambda value: sha(value, "changed_files_incomplete"), unread))
        return self.read(f"pulls/{task.pr}", lambda doc: check_record(
            doc, unread, *fields, missing_reasons={"merge_commit_sha": "merge_unverified"}), reason=unread)

    def _emit_stderr_once(self, line):
        if line not in self._printed_notices:
            self._printed_notices.add(line)
            print(line, file=sys.stderr)

    def check_open(self, tasks):
        gate = _load_deploy_gate()
        try:
            droot = gate.resolve_deploy_root(self.env)
            policy = gate.load_signature_policy(droot)
        except gate.SignatureCheckError as exc:
            for notice in exc.notices:
                self._emit_stderr_once(f"workro-ship: {notice}")
            raise Refused(exc.code, detail=exc.message) from None
        for notice in policy.notices:
            self._emit_stderr_once(f"workro-ship: {notice}")

        def signed_in():
            user = self.fetch("user", reason="merger_missing")
            login = field(user, "login")
            if isinstance(login, str) and login and login.lower() not in policy.trusted_actors:
                return user  # The verifier refuses this account, whatever else is empty.
            return check_record(user, "merger_missing", *((name, lambda value: True, "") for name in ("login", "type")))

        try:
            merger_login = gate.validate_merger_user(self.repeat(signed_in), policy, tasks[-1].head)
        except gate.SignatureCheckError as exc:
            raise Refused(exc.code) from None

        for task in tasks:
            pr = self.pull(task, queued=task != tasks[-1], files=bool(policy.high_tier_paths))
            read_failure = None

            def _api_json(endpoint, _context_sha, _label):
                nonlocal read_failure
                if read_failure is not None:
                    raise gate.SignatureCheckError("api_failed", read_failure.detail)

                def probe():
                    doc = self.fetch(endpoint, reason="api_failed")
                    if not isinstance(doc, list if "?" in endpoint else dict):
                        raise ReadFailed("api_failed", "unreadable")
                    if gap := signature_gap(endpoint, doc, pr, policy):
                        raise ReadFailed("api_failed", f"empty_field {gap}", record=doc)
                    return doc

                try:
                    return self.repeat(probe)
                except ReadFailed as exc:
                    read_failure = exc
                    if exc.record is not None:
                        # Let the verifier supply its historical refusal for this field.
                        # Even if it skips an incomplete row, the read failure is final below.
                        return exc.record
                    raise gate.SignatureCheckError("api_failed", exc.detail) from None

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
                refusal = Refused(exc.code, detail=read_failure.detail if read_failure else "")
                refusal.tier = exc.tier
                raise refusal from None
            if read_failure is not None:
                raise Refused("statuses_unverified", detail=read_failure.detail)

    def status(self, head, state, reason):
        require(not CONTEXT.startswith("88/"), "status_write_failed")
        body = {"context": CONTEXT, "state": state, "description": reason}
        result = self.api(f"statuses/{head}", body, reason="status_write_failed")
        require(result.get("context") == CONTEXT and result.get("state") == state, "status_write_failed")

    def dispatch(self, main, heads):
        body = {"ref": "main", "return_run_details": True,
                "inputs": {"base_sha": main, "head_shas": " ".join(heads)}}
        response = self.api("actions/workflows/merge-gate.yml/dispatches", body, reason="dispatch_unconfirmed")
        run_id = response.get("workflow_run_id")
        require(type(run_id) is int and run_id > 0, "dispatch_unconfirmed")
        self.dispatched_run = run_id
        return run_id

    def gate_run(self, endpoint, run_id, main, *, inspect_rerun=False, allow_failure=False):
        reason = "run_binding_mismatch"
        fields = [(name, accept, reason) for name, accept in (
            ("id", lambda value: type(value) is int and value == run_id),
            ("head_sha", lambda value: value == main),
            ("head_branch", lambda value: value == "main"),
            ("event", lambda value: value == "workflow_dispatch"),
            ("path", lambda value: value in (WORKFLOW, WORKFLOW + "@main", WORKFLOW + "@refs/heads/main")),
            ("repository.full_name", is_text(self.repo)),
            ("head_repository.full_name", is_text(self.repo)),
            ("run_attempt", lambda value: type(value) is int and (value == 1 or inspect_rerun and value > 1)))]
        fields.append(("status", lambda value: value in ("completed", "queued", "in_progress", "waiting",
                                                        "pending", "requested"), "gate_failed"))

        def probe():
            try:
                run = self.fetch(f"repos/{self.repo}/{endpoint}", reason=reason)
            except ReadFailed as exc:
                # A run that this call has just dispatched may not be readable yet.
                exc.again |= (exc.detail == "not_found" and run_id == self.dispatched_run
                              and endpoint == f"actions/runs/{run_id}")
                raise
            try:
                check_record(run, reason, *fields)
            except ReadFailed:
                # A failed gate stops at once when it is terminal for this read.
                # During legacy rerun inspection, failure can authorize a new dispatch, so retry missing bindings.
                conclusion = field(run, "conclusion")
                if (not (allow_failure or inspect_rerun) and field(run, "status") == "completed"
                        and not empty(conclusion) and conclusion != "success"):
                    raise Refused("gate_failed") from None
                raise
            if run["status"] == "completed":
                check_record(run, reason, ("conclusion", lambda value: True, reason))
            return run

        return self.repeat(probe)

    def gate_green(self, run_id, main, *, inspect_rerun=False):
        endpoint = f"actions/runs/{run_id}"
        run = self.gate_run(endpoint, run_id, main, inspect_rerun=inspect_rerun, allow_failure=inspect_rerun)
        if inspect_rerun and run["run_attempt"] > 1:
            # A legacy journal may lack an outcome. The original attempt can prove
            # failure and trigger a new dispatch. Only the latest attempt can pass below.
            first = self.gate_run(f"{endpoint}/attempts/1", run_id, main, allow_failure=True)
            if first["status"] == "completed" and first["conclusion"] != "success":
                raise GateFailed()
        require(run["run_attempt"] == 1, "run_binding_mismatch")
        if run["status"] != "completed":
            return False
        if run["conclusion"] != "success":
            raise GateFailed()
        return True

    def check_tree(self, run_id, expected):
        self.repeat(lambda: self.read_gate_record(run_id, expected))

    def read_gate_record(self, run_id, expected):
        name, unread = "merge-gate-record", "gate_record_missing"
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(os.path.realpath(scratch))
            read_command(["gh", "run", "download", str(run_id), "-R", f"{self.host}/{self.repo}", "-n", name,
                          "-D", str(directory)], unread, env=self.env, deadline=self._cmd_deadline)
            path, found = directory / name, list(directory.iterdir())
            if not found:
                raise ReadFailed(unread, f"empty_field {name}")
            require(found == [path], "gate_record_invalid")
            try:
                lines = read_text(path, unread).splitlines()
            except Refused:
                raise ReadFailed(unread, "unreadable") from None
        require(len(lines) <= 5, "gate_record_invalid")
        for index, line in enumerate(lines):
            if line and index == 0:
                require(line == expected, "gate_tree_mismatch")
            elif line:
                pattern = (GATE_SUMMARY, GATE_SUMMARY, r"leak=0", r"suite_seconds=(?:0|[1-9][0-9]*)")[index - 1]
                require(re.fullmatch(pattern, line), "gate_record_invalid")
        if len(lines) < 5 or not all(lines):
            raise ReadFailed(unread, f"empty_field {name}")

    def checks(self, task):
        owner, name = self.repo.split("/")
        reason, path = "checks_unverified", "data.repository.pullRequest"

        def check(response):
            require(field(response, f"{path}.autoMergeRequest") is None, "automatic_merge_enabled")
            check_record(response, reason,
                         (f"{path}.headRefOid", lambda value: value == task.head, "pr_head_mismatch"),
                         *((f"{path}.{key}", lambda value: value is False, "automatic_merge_enabled")
                           for key in ("isInMergeQueue", "isMergeQueueEnabled")),
                         (f"{path}.id", lambda value: True, reason))
            pr = field(response, path)
            # Null means that no automatic merge is requested. An absent key says nothing.
            if "autoMergeRequest" not in pr:
                raise ReadFailed(reason, "empty_field autoMergeRequest")
            return pr

        pr = self.graphql(PR_CHECK_ID, check, owner=owner, name=name, pr=task.pr)
        pending = False
        durations, jobs = [], set()
        for check in self.check_contexts(task.head, pr["id"]):
            if check["__typename"] == "StatusContext":
                pending |= check["isRequired"] and check["state"] != "SUCCESS"
                continue
            complete = check["status"] == "COMPLETED"
            pending |= check["isRequired"] and not complete
            if not (complete and "ubuntu" in check["name"].lower()):
                continue
            name = check["name"]
            require(public_field(name, r"[\w .(),/+:-]+"), "invalid_job_name")
            try:
                start, end = (datetime.fromisoformat(check[key].replace("Z", "+00:00"))
                              for key in ("startedAt", "completedAt"))
            except (ValueError, AttributeError):
                raise Refused("invalid_job_duration") from None
            require(start.tzinfo and end.tzinfo and end >= start, "invalid_job_duration")
            jobs.add(name)
            durations.append(f"{name} {int((end - start).total_seconds())}s")
        expected_jobs = {"test (ubuntu-latest, py3.9)", "test (ubuntu-latest, py3.12)"}
        return None if pending or not expected_jobs <= jobs else sorted(durations)

    def check_contexts(self, head, pr_id):
        cursor, seen = None, set()
        while True:
            nodes, cursor = self.graphql(CHECK_QUERY, lambda response: check_page(response, head, seen),
                                         prId=pr_id, after=cursor)
            yield from nodes
            if cursor is None:
                return
            seen.add(cursor)

    def verify_merge(self, task, main, tree):
        commit = self.pull(task, merged=True)["merge_commit_sha"].lower()
        self.read(f"git/commits/{commit}", lambda squash: check_record(
            squash, "api_failed",
            ("sha", lambda value: value == commit, "merge_unverified"),
            ("parents", lambda value: isinstance(value, list) and len(value) == 1, "merge_parent_mismatch"),
            ("parents.0.sha", lambda value: value == main, "merge_parent_mismatch"),
            ("tree.sha", lambda value: value == tree, "merge_tree_mismatch")))
        return commit


def signature_gap(endpoint, doc, pr, policy):
    """Name an empty field that the signature verifier needs. It judges every value itself."""
    gap = None
    if "/statuses?" in endpoint:
        seen = set()
        if len(doc) == 100 and empty(field(doc, "0.id")):
            gap = "id"  # Compared after a further page.
        for entry in doc:
            context = field(entry, "context")
            if empty(context):
                gap = gap or "context"
                continue
            if not isinstance(context, str):
                continue
            key = context if policy.trusted_signers is None else context.casefold()
            if key in seen:
                continue
            seen.add(key)  # Only the newest status of a context counts.
            names = ("creator.login", "creator.type")
            if key in ("88/review", "88/blind"):
                if not empty(entry.get("state")) and entry["state"] != "success":
                    return None
                names = ("state", *names)
            elif policy.trusted_signers is None or not key.startswith("88/"):
                continue
            gap = gap or next((name for name in names if empty(field(entry, name))), None)
    elif "/files?" in endpoint:
        for entry in doc:
            names = ("filename", "status")
            if field(entry, "status") == "renamed" or isinstance(entry, dict) and "previous_filename" in entry:
                names += ("previous_filename",)
            gap = gap or next((name for name in names if empty(field(entry, name))), None)
    else:
        for name in ("state", "merged", "changed_files", "head.sha", "base.ref", "base.sha"):
            value, expected = field(doc, name), field(pr, name)
            if empty(value) and not empty(expected):
                gap = gap or name
            elif value != expected:
                return None
    return gap


def check_gap(check):
    """Refuse a check with a wrong value, or name an empty field that its state needs."""
    for name in ("__typename", "isRequired"):
        if empty(field(check, name)):
            return name
    required = field(check, "isRequired")
    require(type(required) is bool and check["__typename"] in ("StatusContext", "CheckRun"), "checks_unverified")
    if check["__typename"] == "StatusContext":
        require(not required or check.get("context") != CONTEXT, "ship_status_required_before_merge")
        require(not required or empty(check.get("state")) or check["state"] in ("SUCCESS", "PENDING", "EXPECTED"),
                "required_check_failed")
        needed = ("context", "state") if required else ()
    else:
        needed = ("status",)
        if check.get("status") == "COMPLETED":  # Otherwise it has no conclusion and no end time yet.
            require(not required or empty(check.get("conclusion")) or check["conclusion"] == "SUCCESS",
                    "required_check_failed")
            needed = ("name", "conclusion") if required else ("name",)
            if "ubuntu" in str(check.get("name")).lower():
                needed += ("startedAt", "completedAt")
    return next((name for name in needed if empty(check.get(name))), None)


def check_page(response, head, seen):
    """Return the checks of one page and the cursor of the next page, or None after the last page."""
    reason, path = "checks_unverified", "data.node.commits.nodes.0.commit"
    check_record(response, reason, *((name, lambda value: value == head, "pr_head_mismatch")
                                     for name in ("data.node.headRefOid", f"{path}.oid")))
    commit = field(response, path)
    if "statusCheckRollup" in commit and commit["statusCheckRollup"] is None:
        return [], None  # The commit has no checks.
    nodes, more, cursor = (field(commit, f"statusCheckRollup.contexts.{name}")
                           for name in ("nodes", "pageInfo.hasNextPage", "pageInfo.endCursor"))
    gap = None if isinstance(nodes, list) else "nodes"
    for check in nodes if isinstance(nodes, list) else ():
        gap = check_gap(check) or gap
    if empty(more):
        gap = gap or "hasNextPage"
    else:
        require(type(more) is bool, "checks_incomplete")
        if more and empty(cursor):
            gap = gap or "endCursor"
        require(not more or empty(cursor) or isinstance(cursor, str) and cursor not in seen, "checks_incomplete")
    if gap:
        raise ReadFailed(reason, f"empty_field {gap}")
    return nodes, cursor if more else None


@dataclass(frozen=True)
class GateBinding:
    repo: str
    pr: int
    main: str
    heads: list[str]
    tree: str
    squash_tree: str
    evidence: str

    @classmethod
    def parse(cls, record):
        try:
            binding = cls(**record["binding"])
            require(type(binding.pr) is int and binding.pr > 0 and isinstance(binding.repo, str)
                    and isinstance(binding.heads, list) and bool(binding.heads) and len(set(binding.heads)) == len(binding.heads)
                    and all(SHA.fullmatch(value) for value in (binding.main, binding.tree, binding.squash_tree, *binding.heads))
                    and re.fullmatch(r"[a-f0-9]{64}", binding.evidence), "invalid_ship_state")
            return binding
        except (KeyError, TypeError, AttributeError):
            raise Refused("invalid_ship_state") from None


def save_file(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                os.fsync(directory)
            except OSError as exc:
                # Some filesystems implement fsync for regular files only.
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


class Journal:
    """One record for this head, plus a repo-wide mapping of run IDs to dispatches."""

    def __init__(self, directory, task, hosted):
        self.directory = directory
        self.path = directory / f"ship-{task.head}.json"
        self.task = task
        self.hosted = hosted
        self.record = read_json(self.path, "invalid_ship_state") if os.path.lexists(self.path) else None
        self.rebound = False

    def save(self, **values):
        next_record = {**(self.record or {}), **values}
        save_file(self.path, accept_core._canonical_json_bytes(next_record))
        self.record = next_record

    def pin(self, binding):
        if self.rebound:
            # Persist the fresh record only once the retry passes its prechecks. The
            # in-memory record stays set if the write fails, so a failure status follows.
            self.save()
            self.rebound = False
            return
        if self.record is None:
            self.save(binding=asdict(binding), dispatch=uuid.uuid4().hex, phase="new", run_id=None)
            return
        self.match(binding)

    def stale(self, previous, main, phase):
        """Allow a fresh gate on a main move or a recorded terminal gate failure."""
        if phase == "dispatching":
            return previous.main != main and self.find_dispatched_run(previous, required=False) is not None
        if phase not in ("new", "gating", "commenting", "commented"):
            return False
        return previous.main != main or self.record.get("outcome") == "gate_failed"

    def rebind(self, binding):
        # A new dispatch ID gives the new gate its own run claim and comment marker.
        self.record = dict(binding=asdict(binding), dispatch=uuid.uuid4().hex, phase="new", run_id=None)
        self.rebound = True

    def match(self, binding, *, allow_main_change=False):
        previous = GateBinding.parse(self.record)
        same_main = previous.main == binding.main
        require((previous.repo, previous.pr) == (binding.repo, binding.pr), "pr_mismatch")
        require(same_main or allow_main_change, "main_moved")
        require(previous.heads == binding.heads, "heads_mismatch")
        if same_main:
            require((previous.tree, previous.squash_tree) == (binding.tree, binding.squash_tree), "tree_mismatch")
        require(previous.evidence == binding.evidence, "evidence_mismatch")

    def phase(self):
        if self.record is None:
            return "new"
        phase = self.record.get("phase")
        require(phase in ("new", "dispatching", "gating", "commenting", "commented", "merging", "complete")
                and isinstance(self.record.get("dispatch"), str)
                and re.fullmatch(r"[a-f0-9]{32}", self.record["dispatch"]), "invalid_ship_state")
        return phase

    def ensure_run(self, binding):
        phase = self.record.get("phase")
        if phase == "new":
            self.hosted.status(self.task.head, "pending", "merge_gate_pending")
            # Persist the intent before dispatch so an ambiguous request cannot
            # cause a second dispatch.
            self.save(phase="dispatching")
            run_id = self.hosted.dispatch(binding.main, binding.heads)
            self.claim_run(run_id, binding)
            self.save(phase="gating", run_id=run_id)
        if phase == "dispatching":
            self.save(phase="gating", run_id=self.find_dispatched_run(binding))
        return self.verify_run(binding)

    def claim_run(self, run_id, binding):
        path = self.directory / f"run-{run_id}.json"
        require(not os.path.lexists(path), "run_id_reused")
        save_file(path, accept_core._canonical_json_bytes(self.run_record(run_id, binding)))

    def run_record(self, run_id, binding):
        return dict(run_id=run_id, dispatch=self.record["dispatch"], binding=asdict(binding))

    def verify_run(self, binding):
        run_id = self.record.get("run_id")
        reason = "run_binding_mismatch"
        require(type(run_id) is int and run_id > 0, reason)
        path = self.directory / f"run-{run_id}.json"
        require(read_json(path, reason) == self.run_record(run_id, binding), reason)
        return run_id

    def find_dispatched_run(self, binding, *, required=True):
        """Recover a received ID if interrupted between the two durable writes."""
        matches = []
        for path in self.directory.glob("run-*.json"):
            match = re.fullmatch(r"run-([1-9][0-9]*)\.json", path.name)
            if match:
                run_id = int(match[1])
                if read_json(path, "invalid_ship_state") == self.run_record(run_id, binding):
                    matches.append(run_id)
        if len(matches) == 1:
            return matches[0]
        require(not required, "dispatch_unconfirmed")
        return None

    def comment_body(self, lines):
        marker = f"<!-- workro/ship {self.record['dispatch']} -->"
        return "\n".join([marker, "", *("    " + line for line in lines), ""])

    def verify_comment(self, lines):
        reason, body = "comment_unconfirmed", self.comment_body(lines)

        def found(comments):
            if not isinstance(comments, list):
                raise ReadFailed(reason, "unreadable")
            bodies = [field(comment, "body") for comment in comments]
            if body in bodies:
                return True
            if any(map(empty, bodies)):
                raise ReadFailed(reason, "empty_field body")
            require(len(comments) == 100, reason)
            return False

        page = 1
        while not self.hosted.read(f"issues/{self.task.pr}/comments?per_page=100&page={page}", found, reason=reason):
            page += 1

    def comment(self, lines):
        if self.record["phase"] == "commenting":
            # A prior POST can have succeeded before its result was saved.
            self.verify_comment(lines)
        else:
            endpoint = f"issues/{self.task.pr}/comments"
            body = self.comment_body(lines)
            self.save(phase="commenting")
            comment = self.hosted.api(endpoint, {"body": body}, reason="comment_unconfirmed")
            require(comment.get("body") == body, "comment_unconfirmed")
        self.save(phase="commented")

    def complete(self, binding, run_id, lines, durations):
        require(isinstance(durations, list) and durations and all(
            public_field(value, r"[\w .(),/+:-]+ [0-9]+s") for value in durations), "invalid_job_duration")
        commit = self.hosted.verify_merge(self.task, binding.main, binding.squash_tree)
        mail = "\n".join([f"gate_run={run_id}", f"merge_commit={commit}", f"tree={binding.squash_tree}",
                          *lines, *(f"ubuntu_job={duration}" for duration in durations), ""])
        save_file(self.path.with_suffix(".mail"), mail.encode("utf-8"))
        if self.record["phase"] != "complete":
            self.hosted.status(self.task.head, "success", "merged_with_expected_tree")
            self.save(phase="complete")
        return mail


def wait_for(probe, deadline, interval, reason):
    while True:
        result = probe()
        if result:
            return result
        remaining = deadline - time.monotonic()
        require(remaining > 0, reason)
        time.sleep(min(interval, remaining))


def validate_tasks(repo, snapshot, tasks):
    return [snapshot.validate_task(repo, task) for task in tasks]


def carried_ranges(lines):
    return [line for evidence in lines for line in evidence if line.startswith("carried_verdict_range=")]


def evidence_digest(tasks, lines):
    return accept_core._canonical_sha256([
        dict(pr=task.pr, head=task.head, base=task.base_sha, risk=task.risk,
             covered=scope, allowed_files=sorted(set(task.allowed_files))) for task, scope in zip(tasks, lines)
    ])


def binding_for(hosted, snapshot, main, tasks, lines):
    target = tasks[-1]
    heads = [task.head for task in tasks]
    first, script_tree = snapshot.trees(main, [target.head, *heads[:-1]])
    tree = snapshot.trees(main, heads)[1] if len(heads) > 1 else first
    require(tree == script_tree, "batch_order_tree_mismatch")
    return GateBinding(hosted.repo.lower(), target.pr, main, heads, tree, first, evidence_digest(tasks, lines))


def prepare(hosted, journal, engine, scratch, main, tasks, *, retry=True):
    """Bind this invocation to main. Only a real run (retry) re-binds a stale record;
    the read-only preflight keeps checking the recorded attempt as it stands."""
    phase = journal.phase()
    previous = GateBinding.parse(journal.record) if journal.record is not None else None
    recovering = phase in ("merging", "complete")
    basis = previous.main if recovering else main
    stale = False
    if not recovering:
        if previous is not None:
            stale = retry and journal.stale(previous, main, phase)
            require(stale or previous.main == main, "main_moved")
        hosted.check_open(tasks)
    snapshot = Snapshot(engine, scratch, basis, tasks, hosted.repeat)
    lines = validate_tasks(hosted.repo, snapshot, tasks)
    binding = binding_for(hosted, snapshot, basis, tasks, lines)
    if previous is not None:
        comparison = binding
        if stale and previous.main != main and previous.evidence != binding.evidence:
            # A new merge base can change the carried range in the evidence digest.
            # Revalidate against the old main to distinguish that from changed evidence or risk.
            previous_snapshot = Snapshot(engine, scratch, previous.main, tasks, hosted.repeat)
            previous_lines = validate_tasks(hosted.repo, previous_snapshot, tasks)
            comparison = replace(binding, evidence=evidence_digest(tasks, previous_lines))
        journal.match(comparison, allow_main_change=stale)
        if stale:
            journal.rebind(binding)
    if not recovering:
        require(hosted.main_sha() == main, "main_moved")
    return snapshot, binding, lines


def check_gate(hosted, binding, run_id, deadline, interval, *, ready=False):
    with hosted.until(deadline):
        if not ready:
            wait_for(lambda: hosted.gate_green(run_id, binding.main), deadline, interval, "gate_timeout")
        hosted.check_tree(run_id, binding.tree)


def merge_precheck(hosted, snapshot, binding, task):
    # The snapshot's commits and trees may exist only in its temporary object store.
    env = dict(hosted.env, WORKRO_OPS_ENGINE=snapshot.engine, WORKRO_OPS_REPO=hosted.repo,
               GIT_OBJECT_DIRECTORY=snapshot.env["GIT_OBJECT_DIRECTORY"],
               GIT_ALTERNATE_OBJECT_DIRECTORIES=snapshot.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"])
    try:
        command([str(MERGE_SCRIPT), str(task.pr), task.head, "--pre-check-only", binding.main],
                "merge_precheck_unverified", env=env, timeout=600)
    except CommandFailed as exc:
        if exc.result.returncode == 9:
            output = exc.result.stdout.decode("utf-8", errors="replace").removesuffix("\n")
            if output == "unresolved_threads":
                raise Refused(output) from None
            reason, _, paths = output.partition(" ")
            if reason == "denylist_hit" and (not paths or paths.isprintable()):
                raise Refused(reason, detail=paths) from None
        raise


def check_only(journal, binding, hosted, snapshot, tasks, lines, deadline, interval):
    task = tasks[-1]
    phase = journal.phase()
    if phase in ("merging", "complete"):
        run_id = journal.verify_run(binding)
        if phase == "merging":
            with hosted.until(deadline):
                require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
        hosted.verify_merge(task, binding.main, binding.squash_tree)
        return "already_merged\n"
    if phase != "new":
        run_id = journal.find_dispatched_run(binding) if phase == "dispatching" else journal.verify_run(binding)
        check_gate(hosted, binding, run_id, deadline, interval)
    hosted.wait(lambda: hosted.checks(task), deadline, interval, "checks_timeout")
    if phase == "commenting":
        journal.verify_comment(lines[-1] + carried_ranges(lines[:-1]))
    merge_precheck(hosted, snapshot, binding, task)
    hosted.check_open(tasks)
    require(hosted.main_sha() == binding.main, "main_moved")
    return "\n".join(["would_merge", *carried_ranges(lines), ""])


def operate(journal, binding, hosted, snapshot, tasks, lines, deadline, interval, lock_fds):
    task = tasks[-1]
    decision = lines[-1] + carried_ranges(lines[:-1])
    phase = journal.phase()
    if phase in ("merging", "complete"):
        run_id = journal.verify_run(binding)
        if phase == "merging":
            with hosted.until(deadline):
                require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
        return journal.complete(binding, run_id, decision, journal.record["durations"])

    merge_precheck(hosted, snapshot, binding, task)
    journal.pin(binding)
    run_id = journal.ensure_run(binding)
    gate_ready = False
    if phase != "new":
        try:
            with hosted.until(deadline):
                gate_ready = hosted.gate_green(run_id, binding.main, inspect_rerun=True)
        except GateFailed:
            # A journal written before gate outcomes were recorded can still have a known failure.
            journal.rebind(binding)
            journal.pin(binding)
            run_id = journal.ensure_run(binding)
    try:
        check_gate(hosted, binding, run_id, deadline, interval, ready=gate_ready)
    except GateFailed:
        # Record the known outcome so a retry dispatches a new gate instead of
        # rereading this run (a hosted rerun has run_attempt 2 and is never accepted).
        journal.save(outcome="gate_failed")
        raise
    durations = hosted.wait(lambda: hosted.checks(task), deadline, interval, "checks_timeout")
    if journal.record["phase"] != "commented":
        journal.comment(decision)
    # Review decisions and queued heads can change while the gate is running.
    hosted.check_open(tasks)
    require(validate_tasks(hosted.repo, snapshot, tasks) == lines, "evidence_mismatch")
    require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
    durations = hosted.checks(task)
    require(durations, "required_checks_changed")
    hosted.pull(task)
    require(hosted.main_sha() == binding.main, "main_moved")
    journal.save(phase="merging", durations=durations)
    env = dict(hosted.env, WORKRO_OPS_ENGINE=snapshot.engine, WORKRO_OPS_REPO=hosted.repo)
    tier_arg = "high" if task.risk == "high" else "normal"
    try:
        command([str(MERGE_SCRIPT), "--tier", tier_arg, str(task.pr), task.head, "--run", str(run_id), *binding.heads[:-1]],
                "merge_failed", env=env, timeout=600, pass_fds=lock_fds)
    except CommandFailed as exc:
        # A signal can leave a merge child running. Retry only after a normal exit.
        if exc.result.returncode < 0:
            raise
        try:
            hosted.pull(task)
        except ReadFailed as failed:
            exc.detail = failed.detail
        except Refused:
            pass
        else:
            journal.save(phase="commented")
        raise
    return journal.complete(binding, run_id, decision, durations)


@contextmanager
def ship_lock(directory, main, *, readonly):
    if not readonly:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    # The repo lock also covers transitions to a new main and run ID ownership.
    fds = []
    try:
        for name in ("repo.lock", f"main-{main}.lock"):
            flags = os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT
            try:
                fd = os.open(directory / name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            except FileNotFoundError:
                if readonly:
                    continue
                raise
            fds.append(fd)
            require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid_ship_state")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield tuple(fds)
    except BlockingIOError:
        raise Refused("ship_busy") from None
    finally:
        for fd in fds:
            os.close(fd)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Ship one reviewed PR using a recorded hosted merge gate.",
        epilog="ship, merge-pr.sh and the deploy gate share the same signature verifier "
               "(AND across all required contexts; high tier requires both 88/review and 88/blind).")
    parser.add_argument("--repo", required=True, metavar="OWNER/REPO")
    parser.add_argument("--engine", default=os.environ.get("WORKRO_OPS_ENGINE", str(ROOT)), help="trusted Git checkout")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/workro-ship"),
                        help="shared ship state directory for all invocations on this machine")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True)
    parser.add_argument("--base-sha", help="task base, also accepted from a Base line in --task-file")
    parser.add_argument("--risk", required=True, choices=("small", "normal", "high"))
    parser.add_argument("--engine-state-dir", required=True, help="engine run's ledger and evidence directory")
    parser.add_argument("--verdict", action="append", required=True, help="verdict path relative to the engine state directory")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--allowed-file", action="append", help="allowed path or pattern (repeatable)")
    scope.add_argument("--task-file", type=Path, help="task text with one comma-separated Allowed files line")
    parser.add_argument("--queued", action="append", default=[], type=Path, metavar="JSON",
                        help="ordered queued PR specifications with pr, head, base_sha, risk, engine_state_dir, "
                             "verdicts, and either allowed_files or task_file")
    parser.add_argument("--timeout", type=float, default=3600, help="seconds to wait for gate and checks")
    parser.add_argument("--poll-interval", type=float, default=10, help="seconds between polls")
    parser.add_argument("--check-only", action="store_true",
                        help="read-only preflight, including any recorded gate and current required checks")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        require(REPO.fullmatch(args.repo) and ".." not in args.repo, "invalid_repo")
        require(math.isfinite(args.timeout) and args.timeout > 0 and math.isfinite(args.poll_interval)
                and args.poll_interval >= 0, "invalid_timeout")
        engine = os.path.realpath(args.engine)
        require(Path(engine).is_dir(), "invalid_checkout")
        state = Path(resolve_state_dir(args.state_dir))
        target = Task.parse(dict(pr=args.pr, head=args.head, base_sha=args.base_sha, risk=args.risk,
                                 allowed_files=args.allowed_file, task_file=str(args.task_file) if args.task_file else None,
                                 engine_state_dir=args.engine_state_dir, verdicts=args.verdict), Path.cwd())
        queue = [path.absolute() for path in args.queued]
        tasks = [*(Task.parse(read_json(path, "invalid_queue"), path.parent) for path in queue), target]
        require(len({task.head for task in tasks}) == len({task.pr for task in tasks}) == len(tasks), "duplicate_queued_head")
        hosted = Hosted(args.repo)
        hosted.interval = args.poll_interval
        main_sha = hosted.main_sha()
        directory = state / accept_core._canonical_sha256(args.repo.lower())
        require(not directory.is_symlink(), "invalid_ship_state")
        journal = Journal(directory, target, hosted)
        if journal.record is None:
            with tempfile.TemporaryDirectory() as scratch:
                prepare(hosted, journal, engine, os.path.realpath(scratch), main_sha, tasks)
        with ship_lock(directory, main_sha, readonly=args.check_only) as lock_fds:
            # Reopen state under lock to observe dispatches made during preflight.
            journal = Journal(directory, target, hosted)
            try:
                deadline = time.monotonic() + args.timeout
                with tempfile.TemporaryDirectory() as scratch:
                    snapshot, binding, lines = prepare(hosted, journal, engine, os.path.realpath(scratch), main_sha, tasks,
                                                       retry=not args.check_only)
                    if args.check_only:
                        mail = check_only(journal, binding, hosted, snapshot, tasks, lines, deadline, args.poll_interval)
                    else:
                        mail = operate(journal, binding, hosted, snapshot, tasks, lines, deadline,
                                       args.poll_interval, lock_fds)
            except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, KeyboardInterrupt) as exc:
                reason = str(exc) if isinstance(exc, Refused) else "ship_interrupted" if isinstance(exc, KeyboardInterrupt) else "ship_unverified"
                if (not args.check_only and journal.record is not None
                        and reason not in (BASE_NOT_IN_MAIN, MERGE_BASE_MISMATCH)):
                    try:
                        hosted.status(target.head, "failure", reason)
                    except (Refused, KeyError, TypeError, AttributeError):
                        print("workro-ship: failure_status_unconfirmed", file=sys.stderr)
                raise
        print(mail, end="")
        return 0
    except Refused as exc:
        detail = f" {exc.detail}" if exc.detail else ""
        print(f"workro-ship: {exc}{detail}", file=sys.stderr)
    except KeyboardInterrupt:
        print("workro-ship: ship_interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        print("workro-ship: ship_unverified", file=sys.stderr)
    return 1
