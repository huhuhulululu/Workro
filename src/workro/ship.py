"""Ship one reviewed PR, or one batch of them, using a recorded hosted merge gate.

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

from . import accept_core, accept_decide, accept_fs, accept_paths, accept_policy, accept_store, batch_proof, entry_wait, ship_batch
from .ledger import Ledger, resolve_state_dir
from .model_lineage import infer_family_from_model
from .remote_dispatch import MISSING_READ_REASON, read_past_missing


ROOT = Path(__file__).resolve().parents[2]
MERGE_SCRIPT = ROOT / "scripts/ops/merge-pr.sh"
DEPLOY_GATE_SCRIPT = ROOT / "scripts/lib/deploy_gate.py"
WORKFLOW = ".github/workflows/merge-gate.yml"
CONTEXT = "workro/ship"
MERGE_OUTCOME_SECONDS = 120
MERGE_UNKNOWN_FILE = "merge-unknown.json"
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
BATCH_PREFIX = "workro/batch-"
HEAD_LANDED = "head_landed"
LANDING_UNVERIFIED = "landing_unverified"
SQUASH_UNPROVEN = "squash_mismatch"  # The kind of LANDING_UNVERIFIED for a member of a batch with a wrong squash.
CHAIN_UNREAD = "chain_unread"  # The kind of LANDING_UNVERIFIED for a merged batch whose members cannot be read.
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


class DispatchUnrecorded(Refused):
    """An earlier dispatch left no single matching run record. Only a person can settle that."""

    def __init__(self):
        super().__init__("dispatch_unconfirmed", detail=(
            "no merge gate run is recorded for the last dispatch; a person has to look in the runs of the "
            "merge gate workflow for one started for this pull request before anything is sent again"))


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
                lines[node] = (f"family={family} range={task.base_sha}..{task.head} "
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
    match = HTTP_CODE.search(text)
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
    return next((kind for kind, pattern in FAILURE_TEXT if re.search(pattern, text)), "no_answer")


def graphql_kind(errors):
    """Name the failure of an answered query. One final error makes the whole answer final."""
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
              or (not kind and re.search(r"something went wrong|timed? ?out|temporarily unavailable", text))):
            kinds.append("server_error")
        else:
            kinds.append("invalid_request")
    return next((kind for kind in kinds if kind in FINAL_KINDS), kinds[0])


def graphql_errors(raw):
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return doc.get("errors") if isinstance(doc, dict) else None


def read_command(argv, reason, *, env, data=None, timeout=READ_TIMEOUT):
    """Run one read. A failure carries its kind."""
    try:
        result = subprocess.run(argv, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
                                capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ReadFailed(reason, "timeout") from None
    except OSError:
        raise ReadFailed(reason, "no_answer") from None
    if result.returncode != 0:
        # gh prints the body of an answered query that holds errors, and exits with 1.
        answered = data is not None and not HTTP_CODE.search(result.stderr.decode("utf-8", errors="replace"))
        errors = graphql_errors(result.stdout) if answered else None
        raise ReadFailed(reason, graphql_kind(errors) if errors else failure_kind(result))
    try:
        return result.stdout.decode("utf-8")
    except UnicodeError:
        raise ReadFailed(reason, "unreadable") from None


class Snapshot:
    """Fetch and construct temporary trees without changing the operator's checkout or refs."""

    def __init__(self, engine, scratch, main, tasks, repeat, *, commits=()):
        self.engine = engine
        self.env = dict(accept_core._clean_git_env(), GIT_NO_REPLACE_OBJECTS="1")
        objects = self.git("rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        require(os.path.isabs(objects) and os.pathsep not in objects, "invalid_checkout")
        self.env.update(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        fetch = ["git", "-C", engine, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                 "--no-auto-maintenance", "--refmap=", "origin", main, *(task.head for task in tasks), *commits]
        # The kind of a failure is read from the untranslated error text.
        repeat(lambda timeout: read_command(fetch, "git_fetch_failed", env=dict(self.env, LC_ALL="C"), timeout=timeout))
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
        self.env = accept_core._clean_git_env()
        for key in ("GH_REPO", "GH_DEBUG", "DEBUG", "BASH_ENV", "ENV"):
            self.env.pop(key, None)
        # Reuse accept's public service host, matching the pinned merge script.
        self.host = accept_decide._validate_pr_url.__kwdefaults__["expected_host"]
        self.env.update(GH_HOST=self.host, GH_PROMPT_DISABLED="1", GIT_NO_REPLACE_OBJECTS="1")
        self._printed_notices = set()
        # Ship sets its poll interval here. Other callers of Hosted read once.
        self.interval = None
        self.deadline = None
        self.dispatched_run = None

    def repeat(self, read):
        """Repeat a failed read, up to five failures in a row or the deadline of the current wait."""
        if self.interval is None:
            return read(READ_TIMEOUT)
        failure = None

        def attempt():
            nonlocal failure
            timeout = READ_TIMEOUT
            if failure is not None and self.deadline is not None:
                # Only a repeat is new, so only a repeat is held to the deadline.
                timeout = min(timeout, self.deadline - time.monotonic())
                if timeout <= 0:
                    return None, "final"
            try:
                return read(timeout), None
            except ReadFailed as exc:
                failure = exc
                return None, "final" if exc.detail in FINAL_KINDS else MISSING_READ_REASON

        value, error = read_past_missing(attempt, pause_s=self.interval, mono=time.monotonic, slp=time.sleep,
                                         deadline=math.inf if self.deadline is None else self.deadline)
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
            return wait_for(probe, deadline, interval, reason)

    def api_endpoint(self, full_endpoint, body=None, *, reason="api_failed", missing_head=None, timeout=None,
                     method="POST"):
        args = ["gh", "api", full_endpoint, "--hostname", self.host]
        data = None
        if body is not None:
            args.extend(["--method", method, "--input", "-"])
            data = accept_core._canonical_json_bytes(body)

        def parse(raw):
            return json.loads(raw, object_pairs_hook=accept_core._no_dup_object_pairs_hook,
                              parse_constant=accept_core._reject_json_constant)

        def read(timeout):
            try:
                doc = parse(read_command(args, reason, env=self.env, data=data, timeout=timeout))
            except ReadFailed as exc:
                if missing_head is not None and exc.detail == "not_found":
                    raise ReadFailed(reason, "run_not_found") from None
                raise
            except (ValueError, RecursionError):
                raise ReadFailed(reason, "unreadable") from None
            if not isinstance(doc, dict):
                return doc
            if full_endpoint == "graphql" and doc.get("errors"):
                raise ReadFailed(reason, graphql_kind(doc["errors"]))
            if missing_head is not None and missing_head(doc):
                raise ReadFailed(reason, "empty_head")
            return doc

        # A request with a body writes, except for a query. A write is sent once.
        if timeout is not None:
            return read(timeout)
        if self.interval is not None and (body is None or full_endpoint == "graphql"):
            return self.repeat(read)
        raw = command(args, reason, env=self.env, data=data)
        try:
            return parse(raw)
        except (ValueError, RecursionError):
            raise Refused(reason) from None

    def api(self, endpoint, body=None, **options):
        url = endpoint if endpoint == "graphql" else f"repos/{self.repo}/{endpoint}"
        return self.api_endpoint(url, body, **options)

    def pages(self, endpoint, reason):
        """Read every page of a list. One page that cannot be understood spoils the whole answer."""
        rows, page = [], 1
        while True:
            part = self.api(f"{endpoint}{'&' if '?' in endpoint else '?'}per_page=100&page={page}", reason=reason)
            if not (isinstance(part, list) and len(part) <= 100 and all(isinstance(row, dict) for row in part)):
                raise ReadFailed(reason, "unreadable")
            rows.extend(part)
            if len(part) < 100:
                return rows
            page += 1

    def graphql(self, query, **variables):
        response = self.api("graphql", {"query": query, "variables": variables}, reason="checks_unverified")
        require(not response.get("errors"), "checks_unverified")
        return response["data"]

    def main_sha(self, *, timeout=None):
        ref = self.api("git/ref/heads/main", timeout=timeout)
        require(ref["ref"] == "refs/heads/main" and ref["object"]["type"] == "commit", "invalid_main")
        return sha(ref["object"]["sha"], "invalid_main")

    def pull_info(self, number, *, reason="pr_unverified", timeout=None):
        pr = self.api(f"pulls/{number}", reason=reason, timeout=timeout)
        require(type(pr["number"]) is int and pr["number"] == number and pr["base"]["ref"] == "main"
                and pr["base"]["repo"]["full_name"].lower() == self.repo.lower(), "pr_mismatch")
        return pr

    def pull(self, task, *, queued=False, merged=False, allow_open=False):
        pr = self.pull_info(task.pr, reason="queued_head_not_open" if queued else "pr_unverified")
        if allow_open and pr["state"] == "open" and pr["merged"] is False and pr["head"]["sha"] == task.head:
            return pr
        expected_state = "closed" if merged else "open"
        reason = "merge_unverified" if merged else "pr_not_open"
        require(pr["state"] == expected_state and pr["merged"] is merged, "queued_head_not_open" if queued else reason)
        require(pr["head"]["sha"] == task.head, "queued_head_not_open" if queued else "pr_head_mismatch")
        return pr

    def _emit_stderr_once(self, line):
        if line not in self._printed_notices:
            self._printed_notices.add(line)
            print(line, file=sys.stderr)

    def check_open(self, tasks, *, queued=False):
        """Check the pull requests and signatures. The last task is the target, unless all of them are queued."""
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

        try:
            merger_user = self.api_endpoint("user", reason="merger_missing")
        except ReadFailed:
            raise
        except Refused:
            raise Refused("merger_missing", detail="gh signed-in user unavailable") from None
        try:
            merger_login = gate.validate_merger_user(merger_user, policy, tasks[-1].head)
        except gate.SignatureCheckError as exc:
            raise Refused(exc.code, detail=exc.message) from None

        failed_kind = ""

        def _api_json(endpoint, _context_sha, _label):
            nonlocal failed_kind
            try:
                return self.api_endpoint(endpoint, reason="api_failed")
            except Refused as exc:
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
                refusal = Refused(exc.code, detail=failed_kind or exc.message)
                refusal.tier = exc.tier
                raise refusal from None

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

    def gate_run(self, endpoint, run_id, main):
        def bound(run, *, check_head=True):
            return (type(run["id"]) is int and run["id"] == run_id and (not check_head or run["head_sha"] == main)
                    and run["head_branch"] == "main" and run["event"] == "workflow_dispatch"
                    and run["path"] in (WORKFLOW, WORKFLOW + "@main", WORKFLOW + "@refs/heads/main")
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
            except (Refused, KeyError, TypeError, AttributeError):
                pass  # Let ordinary validation report its original refusal.
            return False

        fresh = run_id == self.dispatched_run and endpoint == f"actions/runs/{run_id}"
        run = self.api(endpoint, reason="run_binding_mismatch", missing_head=missing_head if fresh else None)
        require(bound(run), "run_binding_mismatch")
        return run

    def gate_green(self, run_id, main, *, inspect_rerun=False):
        endpoint = f"actions/runs/{run_id}"
        run = self.gate_run(endpoint, run_id, main)
        if inspect_rerun and run["run_attempt"] > 1:
            # A legacy journal may lack an outcome. The original attempt can prove
            # failure and trigger a new dispatch. Only the latest attempt can pass below.
            first = self.gate_run(f"{endpoint}/attempts/1", run_id, main)
            require(first["run_attempt"] == 1, "run_binding_mismatch")
            if first["status"] == "completed" and first["conclusion"] != "success":
                raise GateFailed()
        return self.gate_result(run)

    @staticmethod
    def gate_result(run):
        require(run["run_attempt"] == 1, "run_binding_mismatch")
        if run["status"] != "completed":
            require(run["status"] in ("queued", "in_progress", "waiting", "pending", "requested"), "gate_failed")
            return False
        if run["conclusion"] != "success":
            raise GateFailed()
        return True

    def check_tree(self, run_id, expected):
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(os.path.realpath(scratch))
            command(["gh", "run", "download", str(run_id), "-R", f"{self.host}/{self.repo}", "-n", "merge-gate-record",
                     "-D", str(directory)], "gate_record_missing", env=self.env)
            path = directory / "merge-gate-record"
            require(list(directory.iterdir()) == [path], "gate_record_invalid")
            lines = read_text(path, "gate_record_missing").splitlines()
            require(len(lines) == 5, "gate_record_invalid")
            require(lines[0] == expected, "gate_tree_mismatch")
            require(all(GATE_SUMMARY.fullmatch(line) for line in lines[1:3]) and lines[3] == "leak=0"
                    and re.fullmatch(r"suite_seconds=(?:0|[1-9][0-9]*)", lines[4]), "gate_record_invalid")

    def checks(self, task):
        owner, name = self.repo.split("/")
        pr = self.graphql(PR_CHECK_ID, owner=owner, name=name, pr=task.pr)["repository"]["pullRequest"]
        require(pr["headRefOid"] == task.head, "pr_head_mismatch")
        require(pr["isInMergeQueue"] is False and pr["isMergeQueueEnabled"] is False
                and pr["autoMergeRequest"] is None, "automatic_merge_enabled")
        checks = self.check_contexts(task.head, pr["id"])
        pending = False
        durations, jobs = [], set()
        for check in checks:
            require(type(check["isRequired"]) is bool, "checks_unverified")
            if check["__typename"] == "StatusContext":
                if check["isRequired"]:
                    require(check["context"] != CONTEXT, "ship_status_required_before_merge")
                    require(check["state"] in ("SUCCESS", "PENDING", "EXPECTED"), "required_check_failed")
                    pending |= check["state"] != "SUCCESS"
                continue
            require(check["__typename"] == "CheckRun", "checks_unverified")
            complete = check["status"] == "COMPLETED"
            if check["isRequired"] and complete:
                require(check["conclusion"] == "SUCCESS", "required_check_failed")
            pending |= check["isRequired"] and not complete
            if not (complete and "ubuntu" in check["name"].lower()):
                continue
            name = check["name"]
            require(public_field(name, r"[\w .(),/+:-]+"), "invalid_job_name")
            try:
                start, end = (datetime.fromisoformat(check[key].replace("Z", "+00:00"))
                              for key in ("startedAt", "completedAt"))
            except (ValueError, AttributeError, KeyError):
                raise Refused("invalid_job_duration") from None
            require(start.tzinfo and end.tzinfo and end >= start, "invalid_job_duration")
            jobs.add(name)
            durations.append(f"{name} {int((end - start).total_seconds())}s")
        expected_jobs = {"test (ubuntu-latest, py3.9)", "test (ubuntu-latest, py3.12)"}
        return None if pending or not expected_jobs <= jobs else sorted(durations)

    def check_contexts(self, head, pr_id):
        cursor, seen = None, set()
        while True:
            pr = self.graphql(CHECK_QUERY, prId=pr_id, after=cursor)["node"]
            commit = pr["commits"]["nodes"][0]["commit"]
            require(pr["headRefOid"] == commit["oid"] == head, "pr_head_mismatch")
            if not commit["statusCheckRollup"]:
                return
            contexts = commit["statusCheckRollup"]["contexts"]
            yield from contexts["nodes"]
            page = contexts["pageInfo"]
            require(type(page["hasNextPage"]) is bool, "checks_incomplete")
            if not page["hasNextPage"]:
                return
            cursor = page["endCursor"]
            require(isinstance(cursor, str) and cursor and cursor not in seen, "checks_incomplete")
            seen.add(cursor)

    def verify_merge(self, task, main, tree):
        return self.verify_squash(self.pull(task, merged=True), main, tree)

    def verify_squash(self, pr, main, tree, *, timeout=None):
        commit = sha(pr["merge_commit_sha"], "merge_unverified")
        squash = self.api(f"git/commits/{commit}", timeout=timeout)
        require(squash["sha"] == commit, "merge_unverified")
        require(len(squash["parents"]) == 1 and squash["parents"][0]["sha"] == main, "merge_parent_mismatch")
        require(squash["tree"]["sha"] == tree, "merge_tree_mismatch")
        return commit


@dataclass(frozen=True)
class Landing:
    """The merged batch that carried a head."""

    batch: int
    commit: str


def is_batch(repo, pr):
    head = pr["head"]
    # GitHub names no repository for the head of a deleted fork.
    return (head["repo"] is not None and head["repo"]["full_name"].lower() == repo.lower()
            and head["ref"].startswith(BATCH_PREFIX) and SHA.fullmatch(head["ref"][len(BATCH_PREFIX):]) is not None
            and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"].lower() == repo.lower())


def find_landing(hosted, engine, head):
    """Return the landing of this head, or None if it is in no merged batch.

    Every other end raises LANDING_UNVERIFIED with the kind of the failure.
    """
    try:
        numbers = []
        for row in hosted.pages(f"commits/{head}/pulls", LANDING_UNVERIFIED):
            number, merged_at = row["number"], row["merged_at"]
            require(type(number) is int and number > 0 and (merged_at is None or merged_at and isinstance(merged_at, str)),
                    LANDING_UNVERIFIED)
            if merged_at and is_batch(hosted.repo, row):
                numbers.append(number)
        unproven = None
        for number in dict.fromkeys(numbers):
            pr = hosted.pull_info(number, reason=LANDING_UNVERIFIED)
            require(pr["merged"] is True and is_batch(hosted.repo, pr), LANDING_UNVERIFIED)
            # Main is read after the merge was seen, so it holds the start of the chain.
            chain, _ = batch_proof.read_chain(engine, hosted.main_sha(), sha(pr["head"]["sha"], LANDING_UNVERIFIED),
                                              hosted.repeat)
            if chain is None:
                unproven = CHAIN_UNREAD  # GitHub names this batch for the head, so it may have carried it.
                continue
            if head not in chain.members:
                continue
            try:
                return Landing(number, hosted.verify_squash(pr, chain.start, chain.tree))
            except Refused as exc:
                if str(exc) not in SQUASH_MISMATCH:
                    raise
                unproven = SQUASH_UNPROVEN
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        kind = exc.detail if isinstance(exc, ReadFailed) else "unreadable"
        raise ReadFailed(LANDING_UNVERIFIED, kind) from None
    if unproven:
        raise ReadFailed(LANDING_UNVERIFIED, unproven)
    return None


def refuse_landed(hosted, engine, tasks):
    """The squash of a batch leaves its members outside main. Another merge of one could undo a later change."""
    for task in tasks:
        require(find_landing(hosted, engine, task.head) is None, HEAD_LANDED)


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
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    # The replacement is visible even if its directory cannot be synced.
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        print("workro-ship: state_folder_sync_failed", file=sys.stderr)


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
            run_id = self.find_dispatched_run(binding, required=False)
            if run_id is None:
                raise DispatchUnrecorded()
            self.save(phase="gating", run_id=run_id)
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

    def comment_posted(self, lines):
        endpoint = f"issues/{self.task.pr}/comments"
        body = self.comment_body(lines)
        marker = body.splitlines()[0]
        page, step = 1, 1
        while page:
            comments = self.hosted.api(f"{endpoint}?per_page=100&page={page}", reason="comment_unconfirmed")
            require(isinstance(comments, list) and len(comments) <= 100, "comment_unconfirmed")
            for comment in comments:
                require(isinstance(comment, dict) and isinstance(comment.get("body"), str), "comment_unconfirmed")
                if comment["body"] == body:
                    return True
                require(marker not in comment["body"], "comment_unconfirmed")
            if len(comments) < 100:
                # Comments are ordered by ascending ID. A deletion can move the marker
                # to an earlier page, so prove absence by walking back from the end.
                step = -1
            page += step
        return False

    def comment(self, lines):
        if self.record["phase"] != "commenting" or not self.comment_posted(lines):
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
    if retry and phase == "merging" and journal.record.get("merge_outcome") != "merged":
        # A live merge child still holds the lock. Only the same open head can retry.
        require((previous.repo, previous.pr) == (hosted.repo.lower(), tasks[-1].pr), "pr_mismatch")
        require(previous.heads == [task.head for task in tasks], "heads_mismatch")
        if not hosted.pull(tasks[-1], merged=True, allow_open=True)["merged"]:
            outcome = settle_merge(journal.directory, hosted, previous)
            require(outcome in ("open", "merged"), "merge_unverified")
            if outcome == "open":
                journal.save(phase="commented")
                phase = "commented"
    recovering = phase in ("merging", "complete")
    basis = previous.main if recovering else main
    stale = False
    if not recovering:
        if previous is not None:
            stale = retry and journal.stale(previous, main, phase)
            if retry and phase == "dispatching" and previous.main != main and not stale:
                # No later call can leave this state, so do not report it as a main move to wait for.
                raise DispatchUnrecorded()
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
    if not ready:
        hosted.wait(lambda: hosted.gate_green(run_id, binding.main), deadline, interval, "gate_timeout")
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


# A silent gh exit can leave a successful tier summary as the final stdout line.
# Only recognize refusals printed before merge-pr.sh issues the request.
MERGE_PRE_REQUEST = re.compile(
    r"merge-pr: (?:gate record missing"
    r"|invalid (?:tier|PR number|head SHA|run id|batch head SHA)(?:: .+)?"
    r"|duplicate head SHA: .+|(?:batch )?fetch failed(?: for .+)?(?: \(batch: .+\))?"
    r"|(?:batch )?merge-tree conflict(?: for .+)?(?: \(batch: .+\))?"
    r"|batch commit-tree failed(?: \(batch: .+\))?|cannot check ancestry for .+|head already in origin/main: .+"
    r"|gh not found|cannot read workflow run [0-9]+|workflow run [0-9]+ refused: .+"
    r"|artifact merge-gate-record .+|cannot verify GitHub main SHA"
    r"|fetched origin/main [a-f0-9]{40} != GitHub main [a-f0-9]{40}, refusing"
    r"|gate record refused: .+|hosted gate record refused: .+|cannot read PR [0-9]+(?: title)?"
    r"|head is .*, expected [a-f0-9]{40}|PR [0-9]+ base or state invalid|cannot read review threads"
    r"|more than 100 threads, refusing|incomplete review threads, refusing"
    r"|[0-9]+ unresolved review thread\(s\) on PR [0-9]+, refusing|cannot read head commit message"
    r"|denylist unavailable|denylist refused: .+|cannot scan merge tree for denylist|cannot read PR commits for denylist"
    r"|(?:deploy_config_invalid|deploy_tilde_unsupported|deploy_root_unavailable|deploy_root_unset"
    r"|deploy_home_invalid|trusted_actors_invalid|trusted_signers_invalid|high_tier_paths_invalid"
    r"|merger_missing|merger_invalid|merger_untrusted|invalid_head|invalid_tier|invalid_caller"
    r"|api_failed|changed_files_incomplete|statuses_unverified|statuses_page_limit_exceeded|statuses_snapshot_unstable"
    r"|review_not_success|blind_not_success|signature_not_success|signature_failed|signature_untrusted"
    r"|signer_matches_merger): .+|main moved before merge \([a-f0-9]{40} -> [a-f0-9]{40}\), refusing)"
)


_MERGE_PRE_REQUEST_STDERR = (
    "merge-pr: missing scripts/lib/deploy_gate.py",
    "merge-pr: cannot load scripts/lib/deploy_gate.py",
)


def merge_refused_before_request(exc):
    if not isinstance(exc, CommandFailed) or exc.result.returncode != 9:
        return False
    stdout = exc.result.stdout.decode("utf-8", errors="replace")
    if stdout:
        lines = stdout.splitlines()
        return bool(lines and MERGE_PRE_REQUEST.fullmatch(lines[-1]))
    lines = exc.result.stderr.decode("utf-8", errors="replace").splitlines()
    return bool(lines and lines[-1] in _MERGE_PRE_REQUEST_STDERR)


SQUASH_MISMATCH = ("merge_parent_mismatch", "merge_tree_mismatch")


def settle_merge(directory, hosted, binding, *, recovering=False):
    """Wait under repo.lock, even if the earlier gate consumed the ship timeout."""
    head = binding.heads[-1]
    deadline = time.monotonic() + MERGE_OUTCOME_SECONDS
    while True:
        final = time.monotonic() >= deadline
        # Start a fresh observation at the deadline. This loop owns retries so a
        # failed final observation cannot borrow an earlier open result.
        read_until = time.monotonic() + READ_TIMEOUT if final else deadline

        def timeout():
            left = read_until - time.monotonic()
            require(left > 0, "merge_unknown")
            return min(READ_TIMEOUT, left)

        try:
            pr = hosted.pull_info(binding.pr, timeout=timeout())
            if pr["state"] == "closed" and pr["merged"] is False:
                return "closed"
            if sha(pr["head"]["sha"], "pr_unverified") != head:
                return "changed"
            if pr["state"] == "closed" and pr["merged"] is True:
                if recovering:
                    hosted.verify_squash(pr, binding.main, binding.squash_tree, timeout=timeout())
                return "merged"
            require(pr["state"] == "open" and pr["merged"] is False, "pr_unverified")
            if hosted.main_sha(timeout=timeout()) == binding.main and final:
                return "open"
        except (Refused, KeyError, TypeError, AttributeError, IndexError) as exc:
            if isinstance(exc, Refused) and str(exc) in SQUASH_MISMATCH:
                return str(exc)
        if final:
            break
        time.sleep(min(hosted.interval, max(0, deadline - time.monotonic())))

    marker = directory / MERGE_UNKNOWN_FILE
    if not os.path.lexists(marker):
        data = dict(pr=binding.pr, head=head, main=binding.main, time=datetime.now().timestamp())
        try:
            save_file(marker, accept_core._canonical_json_bytes(data))
        except OSError:
            # The durable merging record still guards the next call.
            print(f"workro-ship: cannot write {marker.name}", file=sys.stderr)
    print(f"workro-ship: merge_unknown_waits_for #{binding.pr}", file=sys.stderr)
    raise Refused("merge_unknown")


def recover_merges(directory, hosted, target):
    """Resolve the marker first, then any other merges interrupted before writing one."""
    marker = directory / MERGE_UNKNOWN_FILE
    marked = None
    if os.path.lexists(marker):
        try:
            data = read_json(marker, "merge_unknown")
            require(type(data.get("pr")) is int and data["pr"] > 0 and type(data.get("time")) in (int, float)
                    and 0 < data["time"] < math.inf, "merge_unknown")
            marked = directory / f"ship-{sha(data.get('head'), 'merge_unknown')}.json"
        except Refused:
            raise Refused("merge_unknown", detail=marker.name) from None

    paths = [marked] if marked else []
    paths.extend(p for p in directory.iterdir() if p != marked and re.fullmatch(r"ship-[a-f0-9]{40}\.json", p.name))
    for path in paths:
        try:
            record = read_json(path, "merge_unknown")
            settled = record.get("merge_outcome") in ("closed", "changed", "merged")
            if path != marked and (record.get("phase") != "merging" or settled):
                continue
            binding = GateBinding.parse(record)
            head = binding.heads[-1]
            require(binding.repo == hosted.repo.lower() and path.name == f"ship-{head}.json", "merge_unknown")
            if path == marked:
                require((data["pr"], data["head"], data.get("main")) == (binding.pr, head, binding.main), "merge_unknown")
            elif target is not None and (binding.pr, head) == (target.pr, target.head):
                continue  # prepare resumes this journal under both locks.
        except Refused:
            raise Refused("merge_unknown", detail=marker.name if path == marked else path.name) from None

        outcome = settle_merge(directory, hosted, binding, recovering=True)
        if outcome == "open":
            record.update(phase="commented")
        else:
            # Only the original task has the evidence needed to finish its mail and status.
            record.update(merge_outcome="merged" if outcome in SQUASH_MISMATCH else outcome)
        save_file(path, accept_core._canonical_json_bytes(record))
        if path == marked:
            marker.unlink()
        if outcome in SQUASH_MISMATCH:
            raise Refused(outcome)


def check_only(journal, binding, hosted, snapshot, tasks, lines, deadline, interval):
    task = tasks[-1]
    phase = journal.phase()
    if phase in ("merging", "complete"):
        run_id = journal.verify_run(binding)
        if phase == "merging":
            with hosted.read_deadline(deadline):
                require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
        hosted.verify_merge(task, binding.main, binding.squash_tree)
        return "already_merged\n"
    if phase != "new":
        run_id = journal.find_dispatched_run(binding) if phase == "dispatching" else journal.verify_run(binding)
        check_gate(hosted, binding, run_id, deadline, interval)
    hosted.wait(lambda: hosted.checks(task), deadline, interval, "checks_timeout")
    if phase == "commenting":
        require(journal.comment_posted(lines[-1] + carried_ranges(lines[:-1])), "comment_unconfirmed")
    merge_precheck(hosted, snapshot, binding, task)
    hosted.check_open(tasks)
    require(hosted.main_sha() == binding.main, "main_moved")
    return "\n".join(["would_merge", *carried_ranges(lines), ""])


def operate(journal, binding, hosted, snapshot, tasks, lines, deadline, interval, lock_fds, known_stop):
    task = tasks[-1]
    decision = lines[-1] + carried_ranges(lines[:-1])
    phase = journal.phase()
    if phase in ("merging", "complete"):
        run_id = journal.verify_run(binding)
        if phase == "merging":
            with hosted.read_deadline(deadline):
                require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
        return journal.complete(binding, run_id, decision, journal.record["durations"])

    merge_precheck(hosted, snapshot, binding, task)
    journal.pin(binding)
    run_id = journal.ensure_run(binding)
    gate_ready = False
    if phase != "new":
        try:
            with hosted.read_deadline(deadline):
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
        # A batch can land while the gate runs. Its members get no evidence of another landing.
        refuse_landed(hosted, snapshot.engine, tasks)
        journal.comment(decision)
    # Review decisions and queued heads can change while the gate is running.
    hosted.check_open(tasks)
    require(validate_tasks(hosted.repo, snapshot, tasks) == lines, "evidence_mismatch")
    with hosted.read_deadline(deadline):
        require(hosted.gate_green(run_id, binding.main), "run_binding_mismatch")
        durations = hosted.checks(task)
    require(durations, "required_checks_changed")
    # A batch that lands after this read moves main, which the last read of main finds.
    refuse_landed(hosted, snapshot.engine, tasks)
    hosted.pull(task)
    require(hosted.main_sha() == binding.main, "main_moved")
    # A stop file that was there when this call began does not count.
    require(entry_wait.stop_time(Path(task.engine_state_dir).parent) in (None, known_stop), "stop_requested")
    request_merge(journal, binding, hosted, snapshot, task, run_id, durations, lock_fds)
    return journal.complete(binding, run_id, decision, durations)


def request_merge(journal, binding, hosted, snapshot, task, run_id, durations, lock_fds):
    """Send the one merge request. Return only when the pull request is known to be merged."""
    journal.save(phase="merging", durations=durations, merge_outcome=None)
    env = dict(hosted.env, WORKRO_OPS_ENGINE=snapshot.engine, WORKRO_OPS_REPO=hosted.repo)
    tier_arg = "high" if task.risk == "high" else "normal"
    try:
        command([str(MERGE_SCRIPT), "--tier", tier_arg, str(task.pr), task.head, "--run", str(run_id), *binding.heads[:-1]],
                "merge_failed", env=env, timeout=600, pass_fds=lock_fds)
    except Refused as exc:
        if merge_refused_before_request(exc):
            journal.save(phase="commented")
            raise
        outcome = settle_merge(journal.directory, hosted, binding)
        if outcome == "open":
            journal.save(phase="commented")
            raise
        if outcome != "merged":
            journal.save(merge_outcome=outcome)
            raise


@contextmanager
def file_lock(path, *, readonly):
    """Hold one lock file. Yield its descriptor, or nothing if a read-only call finds no file."""
    flags = os.O_RDONLY if readonly else os.O_RDWR | os.O_CREAT
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        if not readonly:
            raise
        fd = None
    if fd is None:
        yield ()
        return
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid_ship_state")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("ship_busy") from None
        yield (fd,)
    finally:
        os.close(fd)


@contextmanager
def repo_lock(directory, *, readonly):
    """The repo lock needs no hosted read. It also covers transitions to a new main and run ID ownership."""
    if not readonly:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with file_lock(directory / "repo.lock", readonly=readonly) as fds:
        yield fds


def main_lock(directory, main, *, readonly):
    return file_lock(directory / f"main-{main}.lock", readonly=readonly)


@contextmanager
def ship_lock(directory, main, *, readonly):
    """Hold both locks for a main commit that is known already."""
    with repo_lock(directory, readonly=readonly) as repo_fds, main_lock(directory, main, readonly=readonly) as main_fds:
        yield repo_fds + main_fds


def parse_args(argv):
    # A batch names each pull request in a file, so nothing about a single one is required then.
    batch = any(arg.partition("=")[0] == "--batch" for arg in (sys.argv[1:] if argv is None else argv))
    parser = argparse.ArgumentParser(
        description="Ship one reviewed PR, or two to four as one batch, using a recorded hosted merge gate.",
        epilog="ship, merge-pr.sh and the deploy gate share the same signature verifier "
               "(AND across all required contexts; high tier requires both 88/review and 88/blind).")
    parser.add_argument("--repo", required=True, metavar="OWNER/REPO")
    parser.add_argument("--engine", default=os.environ.get("WORKRO_OPS_ENGINE", str(ROOT)), help="trusted Git checkout")
    parser.add_argument("--state-dir", default=str(Path.home() / ".local/state/workro-ship"),
                        help="shared ship state directory for all invocations on this machine")
    parser.add_argument("--pr", required=not batch, type=int)
    parser.add_argument("--head", required=not batch)
    parser.add_argument("--base-sha", help="task base, also accepted from a Base line in --task-file")
    parser.add_argument("--risk", required=not batch, choices=("small", "normal", "high"))
    parser.add_argument("--engine-state-dir", required=not batch, help="engine run's ledger and evidence directory")
    parser.add_argument("--verdict", action="append", required=not batch, help="verdict path relative to the engine state directory")
    scope = parser.add_mutually_exclusive_group(required=not batch)
    scope.add_argument("--allowed-file", action="append", help="allowed path or pattern (repeatable)")
    scope.add_argument("--task-file", type=Path, help="task text with one comma-separated Allowed files line")
    parser.add_argument("--queued", action="append", default=[], type=Path, metavar="JSON",
                        help="ordered queued PR specifications with pr, head, base_sha, risk, engine_state_dir, "
                             "verdicts, and either allowed_files or task_file")
    parser.add_argument("--batch", action="append", default=[], type=Path, metavar="JSON",
                        help="land two to four PR specifications in the form of --queued as one batch, in the order "
                             "of landing; not allowed with the arguments of a single PR")
    parser.add_argument("--timeout", type=float, default=3600, help="seconds to wait for gate and checks")
    parser.add_argument("--poll-interval", type=float, default=10, help="seconds between polls")
    parser.add_argument("--check-only", action="store_true",
                        help="read-only preflight, including any recorded gate and current required checks")
    args = parser.parse_args(argv)
    if args.batch:
        given = [name for name in ("pr", "head", "base_sha", "risk", "engine_state_dir", "verdict", "allowed_file",
                                   "task_file", "queued") if getattr(args, name) not in (None, [])]
        if given:
            parser.error("not allowed with --batch: " + ", ".join("--" + name.replace("_", "-") for name in given))
    return args


def ship_one(hosted, engine, directory, main_sha, tasks, args, lock_fds, known_stop):
    target = tasks[-1]
    journal = Journal(directory, target, hosted)
    try:
        deadline = time.monotonic() + args.timeout
        refuse_landed(hosted, engine, tasks)
        with tempfile.TemporaryDirectory() as scratch:
            snapshot, binding, lines = prepare(hosted, journal, engine, os.path.realpath(scratch), main_sha, tasks,
                                               retry=not args.check_only)
            if args.check_only:
                return check_only(journal, binding, hosted, snapshot, tasks, lines, deadline, args.poll_interval)
            return operate(journal, binding, hosted, snapshot, tasks, lines, deadline, args.poll_interval, lock_fds,
                           known_stop)
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, KeyboardInterrupt) as exc:
        reason = failure_reason(exc)
        if (not args.check_only and journal.record is not None
                and reason not in (BASE_NOT_IN_MAIN, MERGE_BASE_MISMATCH, HEAD_LANDED)):
            try:
                hosted.status(target.head, "failure", reason)
            except (Refused, KeyError, TypeError, AttributeError):
                print("workro-ship: failure_status_unconfirmed", file=sys.stderr)
        raise


def failure_reason(exc):
    if isinstance(exc, Refused):
        return str(exc)
    return "ship_interrupted" if isinstance(exc, KeyboardInterrupt) else "ship_unverified"


def main(argv=None):
    args = parse_args(argv)
    try:
        require(REPO.fullmatch(args.repo) and ".." not in args.repo, "invalid_repo")
        require(math.isfinite(args.timeout) and args.timeout > 0 and math.isfinite(args.poll_interval)
                and args.poll_interval >= 0, "invalid_timeout")
        engine = os.path.realpath(args.engine)
        require(Path(engine).is_dir(), "invalid_checkout")
        state = Path(resolve_state_dir(args.state_dir))
        files = [path.absolute() for path in args.batch or args.queued]
        require(not args.batch or 2 <= len(files) <= batch_proof.MAX_MEMBERS, "invalid_batch_size")
        target = None if args.batch else Task.parse(
            dict(pr=args.pr, head=args.head, base_sha=args.base_sha, risk=args.risk,
                 allowed_files=args.allowed_file, task_file=str(args.task_file) if args.task_file else None,
                 engine_state_dir=args.engine_state_dir, verdicts=args.verdict), Path.cwd())
        known_stop = entry_wait.stop_time(Path(target.engine_state_dir).parent) if target else None
        tasks = [Task.parse(read_json(path, "invalid_queue"), path.parent) for path in files]
        if target is not None:
            tasks.append(target)
        require(len({task.head for task in tasks}) == len({task.pr for task in tasks}) == len(tasks), "duplicate_queued_head")
        hosted = Hosted(args.repo)
        hosted.interval = args.poll_interval
        directory = state / accept_core._canonical_sha256(args.repo.lower())
        require(not directory.is_symlink(), "invalid_ship_state")
        # A taken lock must cost no hosted read, so main is read under the repo lock.
        with repo_lock(directory, readonly=args.check_only) as repo_fds:
            if not args.check_only:
                recover_merges(directory, hosted, target)
                ship_batch.close_open(hosted)
            main_sha = hosted.main_sha()
            with main_lock(directory, main_sha, readonly=args.check_only) as main_fds:
                call = (hosted, engine, directory, main_sha, tasks, args, repo_fds + main_fds)
                mail = ship_batch.land(*call) if args.batch else ship_one(*call, known_stop)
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
