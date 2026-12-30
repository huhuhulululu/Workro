"""Accept guard for non-local writer lanes."""
from __future__ import annotations

import sys

from .accept_core import *
from .accept_paths import *
from .accept_policy import *
from .accept_policy import _review_scheduler as _remote_review_scheduler
from .accept_scope import *

REMOTE_ACCEPT_REASONS = frozenset({
    "ok", "invalid_sha", "base_mismatch", "scratch_unavailable", "tip_mismatch", "base_not_ancestor",
    "base_unavailable", "diff_compute_failed", "empty_diff", "missing_allowed_files", "out_of_scope_file",
    "diff_sha_mismatch", "missing_verify_commands", "verify_command_invalid", "verify_launch_failed",
    "verify_failed", "verify_timeout", "invalid_timeout", "ledger_write_failed", "decision_write_failed",
    "invalid_repo", "invalid_branch", "already_accepted",
    "insufficient_high_risk_reviews", "duplicate_reviewer_family", "missing_passing_review", "review_not_passing",
    "high_risk_path_below_high", "high_risk_paths_invalid",
}) | GIT_NO_ANSWER_REASONS

REMOTE_ACCEPT_DECISION_KEYS = (
    "accepted", "reason", "base_sha", "tip_sha", "diff_sha256", "diff_sha256_compared", "changed_files",
    "out_of_scope_files", "verify_commands_run", "verify_exit_code", "verify_output_bytes",
)

REMOTE_VERIFY_OUTPUT_CAP_BYTES = 256 * 1024
REMOTE_VERIFY_FAILURE_MAX_LINES = 20
REMOTE_VERIFY_FAILURE_MAX_BYTES = 4096
REMOTE_VERIFY_FAILURE_TAIL_MAX_BYTES = 16 * 1024

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VERIFY_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_VERIFY_FAILURE_LINE_RE = re.compile(r"^(?:---\s+)?(?:FAIL|ERROR|FAILED)(?:\b|:)")
_VERIFY_FAILURE_SECRET_RE = re.compile(
    r"(?i)((?:^|[\s,;(\[{])(?:[A-Za-z0-9_-]*?(?:password|passwd|token|secret|api[_-]?key|access[_-]?key|private[_-]?key|auth[_-]?key))\s*[=:]\s*['\"]?)(?!\[REDACTED\])[^\s\"',;)}\]]+"
)
_VERIFY_VERDICT_FIELD_RE = re.compile(r'(?i)"verdict"\s*:\s*"(?:[^"\\]|\\.)*"')

# Command-prefix env overrides are allowed as on the local verify path, except keys that redirect HOME,
# shell startup, the dynamic loader, git, or credentials.

_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_KEYS = frozenset({"HOME", "USERPROFILE", "BASH_ENV", "ENV", "IFS", "PYTHONSTARTUP"})

_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_PREFIXES = ("GIT_", "SSH_", "GH_", "GITHUB_", "LD_", "DYLD_")

REMOTE_ACCEPT_EVENT_KEYS = frozenset({
    "type", "timestamp", "node", "node_type", "repo", "reason", "status", "state", "attempt", "fence", "commit", "sha", "diff_sha256",
})

REMOTE_REVIEW_PROOF_KEYS = frozenset({"review_nodes", "review_families"})

def _revision_reviews(ledger, scheduler, lineage, *, node, repo, base, tip):
    """Return (family, verdict) of every completed review of (repo, base, tip) for this writer, whatever it concludes."""
    from workro import dispatch

    reviews = []
    for review, upstreams in (scheduler.review_upstreams.items() if scheduler else ()):
        if node not in upstreams:
            continue
        state = lineage.get(review, {})
        receipt = state.get("receipt")
        if not receipt or state.get("submit", {}).get("repo") != repo:
            continue
        try:
            verdict, _ = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip)
        except (OSError, ValueError):
            continue
        reviews.append((state.get("family"), verdict))
    return reviews

def _bound_review_diff(ledger, scheduler, lineage, *, node, repo, base, tip):
    """Return the diff_sha256 every verified review of (repo, base, tip) for this writer reports, or None if none does.

    Any risk tier: two bound reviews that disagree are a mismatch, never a pick.
    """
    digests = {verdict["diff_sha256"] for _, verdict in
               _revision_reviews(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)}
    if len(digests) > 1:
        return None, "diff_sha_mismatch"
    return (digests.pop() if digests else None), None

def remote_review_diff_sha256(ledger, events, *, node, repo, base, tip):
    """The verified review report diff_sha256 for this writer revision (None when no review is bound to it)."""
    digest, error, _ = _remote_review_context(ledger, events, node=node, repo=repo, base=base, tip=tip)
    return digest, error

def _remote_review_context(ledger, events, *, node, repo, base, tip):
    """Resolve the review digest and writer tier from the same plan before verification."""
    scheduler, err = _remote_review_scheduler(ledger, events)
    writer = scheduler.nodes.get(node) if scheduler else None
    high_risk = _writer_requires_high_risk_reviews(events, node, writer)
    if err:
        return None, err, high_risk
    lineage = replay_lineage(events, scheduler.review_upstreams if scheduler else None)
    digest, err = _bound_review_diff(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)
    return digest, err, high_risk

def _review_diff_error(ledger, scheduler, lineage, *, node, repo, base, tip, diff):
    review_diff, err = _bound_review_diff(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)
    if err or (review_diff is not None and review_diff != _normalize_sha256(diff)):
        return "diff_sha_mismatch"
    return None

def _writer_tier(events, node, writer):
    """The writer's tier from the plan, else from its latest handover or submit row with a risk, else normal."""
    if writer and writer.get("risk"):
        return writer["risk"]
    return next((event["risk"] for event in reversed(events)
                 if event.get("node") == node and event.get("type") in ("handover", "submit") and event.get("risk")), "normal")

def _submitted_writer_family(events, completed, current, *, node, repo, tip):
    """Resolve the writer of the submission whose attempt and fence the remote guard records."""
    submit = next((event for event in reversed(events) if event.get("node") == node
                   and event.get("type") == "submit" and event.get("status") == "submitted"), None)
    if not submit or submit.get("repo") != repo or current.get("unknown"):
        return None
    # A later claim replaces the live lineage even before the new writer submits.
    # Keep the completed identity, and never carry it across a newer submission.
    writer = next((row for nid, row in reversed(completed) if nid == node), current)
    if writer.get("submit") is not submit:
        return None
    recorded_tip = (writer.get("receipt") or {}).get("commit") or submit.get("commit")
    if recorded_tip is not None and _normalize_git_sha(recorded_tip) != tip:
        return None
    return writer.get("family")

def _ordinary_review_error(ledger, scheduler, events, *, tier, node, repo, base, tip, diff):
    """The review rule below tier high: no bound review may refuse, and only tier small may go without a passing one."""
    completed = []
    lineage = replay_lineage(events, scheduler.review_upstreams if scheduler else None, completed=completed)
    reviews = _revision_reviews(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)
    if any(verdict["diff_sha256"] != _normalize_sha256(diff) for _, verdict in reviews):
        return "diff_sha_mismatch"
    if any(verdict["verdict"].lower() not in PASSING_VERDICTS for _, verdict in reviews):
        return "review_not_passing"
    if tier == "small":
        return None
    # Without a known writer family no review can be shown to come from another one.
    writer_family = _submitted_writer_family(events, completed, lineage.get(node, {}), node=node, repo=repo, tip=tip)
    if not writer_family or not any(family and family != writer_family for family, _ in reviews):
        return "missing_passing_review"
    return None

@dataclass(frozen=True)
class _RemoteReview:
    node: str
    verdict: Dict[str, str]
    submit: Mapping[str, Any]
    receipt: Mapping[str, Any]
    route_model: Optional[str]


def _proving_remote_reviews(ledger, events, *, node, repo, base, tip, diff):
    """Return (family, review) pairs in the same order at acceptance and PR creation.

    For every risk tier the accepted diff_sha256 must equal the digest the bound review reports.
    Tiers small and normal yield no pairs, only the refusal of ``_ordinary_review_error``.
    """
    scheduler, err = _remote_review_scheduler(ledger, events)
    if err:
        return [], err
    writer = scheduler.nodes.get(node) if scheduler else None
    if not _writer_requires_high_risk_reviews(events, node, writer):
        return [], _ordinary_review_error(ledger, scheduler, events, tier=_writer_tier(events, node, writer),
                                          node=node, repo=repo, base=base, tip=tip, diff=diff)
    lineage = replay_lineage(events, scheduler.review_upstreams if scheduler else None)
    writer_state = lineage.get(node, {})
    writer_submit = writer_state.get("submit", {})
    writer_family = writer_state.get("family")
    writer_receipt = writer_state.get("receipt")
    if not writer or not writer_family or not writer_receipt or writer_submit.get("repo") != repo or _normalize_sha256(diff) is None:
        return [], "insufficient_high_risk_reviews"
    recorded_tip = writer_receipt.get("commit") or writer_submit.get("commit")
    if recorded_tip is not None and _normalize_git_sha(recorded_tip) != tip:
        return [], "tip_mismatch"
    reports = _passing_review_reports(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip, diff=diff)
    families = {review: lineage[review].get("family") for review in reports}
    error = _high_risk_review_error(events, scheduler, reports, families, node=node, repo=repo, base=base,
                                    tip=tip, diff=diff, writer_family=writer_family)
    if error:
        return [], error
    if diff_err := _review_diff_error(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip, diff=diff):
        return [], diff_err
    proof = []
    for review in sorted(reports, key=lambda node: (families[node], node)):
        state = lineage[review]
        evidence = _RemoteReview(review, reports[review], state["submit"], state["receipt"], state.get("route_model"))
        proof.append((families[review], evidence))
    return proof, None


def remote_high_risk_review_proof(ledger, events, *, node, repo, base, tip, diff):
    """Return only the public node and family lists for the remote writer decision."""
    proof, error = _proving_remote_reviews(ledger, events, node=node, repo=repo, base=base, tip=tip, diff=diff)
    if not proof:
        return {}, error
    return {"review_nodes": [review.node for _, review in proof], "review_families": [family for family, _ in proof]}, None

@dataclass(frozen=True)

class RemoteAcceptResult:
    """Closed-set decision of the remote writer accept guard; ``verify_output`` never reaches the ledger."""

    accepted: bool
    reason: str
    decision: Dict[str, Any]
    verify_output: bytes = b""
    failed_command: Optional[str] = None  # For the ledger row only: the decision file keeps scrubbed text.

def _scrub_verify_failure_line(line: str) -> str:
    cleaned = _VERIFY_CTRL_RE.sub(" ", _ANSI_ESCAPE_RE.sub("", line)).strip()
    scrubbed = _redact_error_text(cleaned)
    return _VERIFY_FAILURE_SECRET_RE.sub(r"\1[REDACTED]", scrubbed)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", "ignore")


def _summarize_verify_failure(command_index: int, output: bytes) -> Dict[str, Any]:
    """Extract a bounded, secret-scrubbed summary of failing test lines from one failing command's output."""
    text = output.decode("utf-8", "replace")
    matched: List[str] = []
    for raw_line in text.splitlines():
        cleaned = _VERIFY_CTRL_RE.sub(" ", _ANSI_ESCAPE_RE.sub("", raw_line)).strip()
        if not cleaned or not _VERIFY_FAILURE_LINE_RE.match(cleaned):
            continue
        matched.append(_scrub_verify_failure_line(cleaned))

    tail = matched[-REMOTE_VERIFY_FAILURE_MAX_LINES:]
    kept: List[str] = []
    used_bytes = 0
    for line in reversed(tail):
        sep = 1 if kept else 0
        line_bytes = len(line.encode("utf-8"))
        if used_bytes + sep + line_bytes <= REMOTE_VERIFY_FAILURE_MAX_BYTES:
            kept.append(line)
            used_bytes += sep + line_bytes
        elif not kept:
            kept.append(_truncate_utf8(line, REMOTE_VERIFY_FAILURE_MAX_BYTES))
            break
        else:
            break
    kept.reverse()
    return {"command_index": command_index, "lines": kept}


def _verify_failure_tail(output: bytes) -> str:
    text = output.decode("utf-8", "replace")
    scrubbed = "\n".join(
        _VERIFY_VERDICT_FIELD_RE.sub("[REDACTED]", _scrub_verify_failure_line(line))
        for line in text.split("\n")
    )
    return scrubbed.encode("utf-8")[-REMOTE_VERIFY_FAILURE_TAIL_MAX_BYTES:].decode("utf-8", "ignore")


def _remote_decision(reason: str, **fields: Any) -> RemoteAcceptResult:
    assert reason in REMOTE_ACCEPT_REASONS
    out, failed_command = fields.pop("verify_output", b""), fields.pop("failed_command", None)
    doc: Dict[str, Any] = {k: None for k in REMOTE_ACCEPT_DECISION_KEYS}
    doc.update({"diff_sha256_compared": False, "changed_files": 0, "out_of_scope_files": 0, "verify_commands_run": 0, "verify_output_bytes": len(out)})
    doc.update(fields)
    doc.update(accepted=reason == "ok", reason=reason)
    return RemoteAcceptResult(accepted=reason == "ok", reason=reason, decision=doc, verify_output=out, failed_command=failed_command)

def run_isolated_capped(
    argv: Sequence[str], *, cwd: str, env: Mapping[str, str], timeout_s: float, cap_bytes: int = REMOTE_VERIFY_OUTPUT_CAP_BYTES,
) -> Tuple[Optional[int], bool, bytes]:
    """Run untrusted argv in its own process group; return (rc or None on launch failure, timed_out, capped output).

    The capped output is the prefix on success or timeout and the suffix on failure.
    Output is read with non-blocking ``os.read`` in this thread, so a descendant that keeps the pipe open (even
    after ``setsid``) cannot stretch the call past ``timeout_s``: an open pipe at the deadline is a timeout, as with
    ``subprocess.run(timeout=...)`` on the local verify path.
    """
    import selectors
    import signal

    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, False, b""
    assert proc.stdout is not None
    deadline = time.monotonic() + max(0.0, timeout_s)
    buf, tail, timed_out, fd = bytearray(), bytearray(), False, proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    try:
        os.set_blocking(fd, False)
        sel.register(fd, selectors.EVENT_READ)
        eof = False
        while not eof:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            if not sel.select(min(rem, 0.5)):
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                eof = True
            elif cap_bytes > 0:
                buf.extend(chunk[:max(0, cap_bytes - len(buf))])
                tail.extend(chunk[-cap_bytes:])
                del tail[:-cap_bytes]
        if not timed_out:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
    except OSError:
        timed_out = True
    finally:
        sel.close()
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10.0)
        with contextlib.suppress(OSError, ValueError):
            proc.stdout.close()
    rc = None if timed_out else proc.returncode
    return rc, timed_out, bytes(tail if rc else buf)

def _parse_remote_verify_command(raw: Any) -> Optional[Tuple[List[str], Dict[str, str], str]]:
    argv, env_ov, err = _parse_policy_command(raw)
    if err is not None or argv is None or any(
        k in _REMOTE_VERIFY_FORBIDDEN_OVERRIDE_KEYS or k.startswith(_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_PREFIXES)
        for k in env_ov
    ):
        return None
    display = raw.strip() if isinstance(raw, str) else shlex.join(argv)
    return argv, env_ov, display


def _restore_isolated_home_permissions(root: str) -> None:
    """Restore owner permissions inside an isolated temp HOME without following symlinks."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            st = os.lstat(current)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue
        if stat.S_ISDIR(st.st_mode):
            with contextlib.suppress(OSError):
                os.chmod(current, 0o700)
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                with contextlib.suppress(OSError):
                                    os.chmod(entry.path, 0o600)
                        except OSError:
                            continue
            except OSError:
                continue
        elif stat.S_ISREG(st.st_mode):
            with contextlib.suppress(OSError):
                os.chmod(current, 0o600)


def _rmtree_isolated_home(path: str) -> None:
    """Remove an isolated temporary HOME directory without masking verification outcomes."""
    for _ in range(3):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            _restore_isolated_home_permissions(path)
    with contextlib.suppress(OSError):
        shutil.rmtree(path, ignore_errors=True)


def _prepare_remote_group_home_root(env: Mapping[str, str]) -> Optional[str]:
    raw_home = env.get("HOME")
    if not isinstance(raw_home, str) or not raw_home.strip():
        return None
    if os.path.islink(raw_home):
        raise OSError("HOME must not be a symlink")
    os.makedirs(raw_home, exist_ok=True, mode=0o700)
    if os.path.islink(raw_home) or not os.path.isdir(raw_home):
        raise OSError("HOME is not a directory")
    return os.path.realpath(raw_home)


def guard_remote_snapshot(
    scratch_repo: str,
    *,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any] = (),
    env: Mapping[str, str],
    timeout_s: float,
    verify_timeout_s: Optional[float] = None,
    git_cmd: str = "git",
    recorded_diff_sha256: Optional[str] = None,
    recorded_by_driver: bool = False,
    git_runner: Optional[RunnerFn] = None,
    output_cap_bytes: int = REMOTE_VERIFY_OUTPUT_CAP_BYTES,
    high_risk_check: Optional[Callable[[Sequence[str]], Tuple[Optional[str], Optional[str]]]] = None,
    verify_groups: Optional[Sequence[Sequence[Any]]] = None,
) -> RemoteAcceptResult:
    """Guard a remote writer's receipt SHA using only objects fetched into ``scratch_repo`` by the driver.

    Never consumes a file list or diff hash reported by the remote side; any failure is a closed-set refusal.
    A git call without an answer, after its repeats, ends with one of ``GIT_NO_ANSWER_REASONS``.
    ``high_risk_check`` maps the changed paths to (reason, listed path); a writer at tier high has none.
    When ``verify_groups`` is provided, each group runs in its own fresh isolated temporary ``HOME`` directory.
    """
    base, tip = _normalize_git_sha(base_sha), _normalize_git_sha(tip_sha)
    if base is None or tip is None:
        return _remote_decision("invalid_sha")
    fields: Dict[str, Any] = {"base_sha": base, "tip_sha": tip}
    if verify_timeout_s is not None:
        eff_verify_timeout_s, to_err = validate_verify_timeout_s(verify_timeout_s)
        if to_err is not None or eff_verify_timeout_s is None:
            return _remote_decision("invalid_timeout", **fields)
    else:
        eff_verify_timeout_s = DEFAULT_VERIFY_TIMEOUT_S
    overall_timeout_s = _finite_float_or_none(timeout_s)
    if overall_timeout_s is None:
        return _remote_decision("invalid_timeout", **fields)
    deadline = time.monotonic() + max(0.0, overall_timeout_s)

    def _git(*args: str) -> CommandResult:
        res, _ = _invoke_runner(_AcceptGit(git_runner, budget_s=deadline - time.monotonic()),
                                [git_cmd, "-C", scratch_repo, "-c", f"core.hooksPath={os.devnull}", *args], cwd=scratch_repo, env=env)
        assert res is not None
        return res

    try:
        if _normalize_git_sha(_git("rev-parse", "--verify", "HEAD^{commit}").stdout.strip()) != tip:
            return _remote_decision("tip_mismatch", **fields)
        # The scratch holds the receipt SHA's full history, so a base it lacks cannot be an ancestor.
        if _git("merge-base", "--is-ancestor", base, tip).returncode != 0:
            return _remote_decision("base_not_ancestor", **fields)
        names = _git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, tip)
        diff = _git(*diff_digest_args(base, tip))
    except _GitNoAnswer as exc:
        return _remote_decision(exc.reason, **fields)
    paths = [p for p in names.stdout.split("\x00") if p]
    fields.update(diff_sha256=hashlib.sha256(diff.stdout.encode("utf-8")).hexdigest(), changed_files=len(paths))
    if not paths:
        return _remote_decision("empty_diff", **fields)
    allowed = [a for a in allowed_files if isinstance(a, str) and a.strip()]
    if not allowed:
        return _remote_decision("missing_allowed_files", **fields)
    outside = sum(1 for p in paths if not path_within_owned_files(p, allowed))
    fields["out_of_scope_files"] = outside
    if outside:
        return _remote_decision("out_of_scope_file", **fields)
    path_reason, listed_path = high_risk_check(paths) if high_risk_check is not None else (None, None)
    if path_reason is not None:
        # The listed path comes from the policy of the operator, never from the branch.
        return _remote_decision(path_reason, **fields, **({} if listed_path is None else {"high_risk_path": listed_path}))
    if recorded_by_driver and recorded_diff_sha256 is not None:
        fields["diff_sha256_compared"] = True
        if _normalize_sha256(recorded_diff_sha256) != fields["diff_sha256"]:
            return _remote_decision("diff_sha_mismatch", **fields)

    isolate_group_homes = verify_groups is not None
    command_groups: List[List[Tuple[List[str], Dict[str, str], str]]] = []
    if verify_groups is not None:
        if _not_str_sequence(verify_groups):
            return _remote_decision("verify_command_invalid", **fields)
        if not verify_groups:
            return _remote_decision("missing_verify_commands", **fields)
        for raw_group in verify_groups:
            if _not_str_sequence(raw_group) or not raw_group:
                return _remote_decision("verify_command_invalid", **fields)
            parsed_group: List[Tuple[List[str], Dict[str, str], str]] = []
            for raw in raw_group:
                item = _parse_remote_verify_command(raw)
                if item is None:
                    return _remote_decision("verify_command_invalid", **fields)
                parsed_group.append(item)
            command_groups.append(parsed_group)
    else:
        if _not_str_sequence(verify_commands):
            return _remote_decision("verify_command_invalid", **fields)
        if not verify_commands:
            return _remote_decision("missing_verify_commands", **fields)
        parsed: List[Tuple[List[str], Dict[str, str], str]] = []
        for raw in verify_commands:
            item = _parse_remote_verify_command(raw)
            if item is None:
                return _remote_decision("verify_command_invalid", **fields)
            parsed.append(item)
        command_groups.append(parsed)

    group_home_root: Optional[str] = None
    if isolate_group_homes:
        try:
            group_home_root = _prepare_remote_group_home_root(env)
        except OSError:
            return _remote_decision("scratch_unavailable", **fields)

    out = b""
    idx = 0
    for group_idx, group_cmds in enumerate(command_groups):
        group_home: Optional[str] = None
        try:
            if isolate_group_homes:
                try:
                    group_home = os.path.realpath(
                        tempfile.mkdtemp(prefix=f"workro-verify-group-{group_idx}-", dir=group_home_root)
                    )
                except OSError:
                    return _remote_decision("scratch_unavailable", verify_commands_run=idx, verify_output=out, **fields)
                group_env: Mapping[str, str] = {
                    **env,
                    "HOME": group_home,
                    **({"USERPROFILE": group_home} if "USERPROFILE" in env else {}),
                }
            else:
                group_env = env

            for argv, env_ov, display in group_cmds:
                idx += 1
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return _remote_decision(
                        "verify_timeout",
                        verify_commands_run=idx - 1,
                        verify_output=out,
                        **fields,
                    )
                cmd_limit = min(rem, eff_verify_timeout_s)
                cmd_env = {**group_env, **env_ov}
                if group_home is not None:
                    cmd_env["HOME"] = group_home
                for attempt in (0, 1):
                    if attempt == 1:
                        sys.stderr.write("verify command repeated\n")
                        cmd_limit = eff_verify_timeout_s
                    remaining_output = max(0, output_cap_bytes - len(out))
                    # Keep failure context even after the aggregate buffer fills, plus one byte to check the first line.
                    capture_limit = max(remaining_output, 2 * REMOTE_VERIFY_FAILURE_TAIL_MAX_BYTES)
                    t0 = time.monotonic()
                    rc, timed_out, chunk = run_isolated_capped(
                        argv, cwd=scratch_repo, env=cmd_env, timeout_s=cmd_limit, cap_bytes=capture_limit + 1,
                    )
                    elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
                    failure_output = chunk
                    if rc and len(chunk) > capture_limit:
                        preceding, chunk = chunk[:1], chunk[1:]
                        # A partial first line may be missing the key or prefix needed to redact a value.
                        failure_output = chunk if preceding == b"\n" else chunk.partition(b"\n")[2]
                    retained = chunk[:remaining_output]
                    if (
                        timed_out
                        and attempt == 0
                        and cmd_limit == eff_verify_timeout_s
                        and (deadline - time.monotonic()) >= eff_verify_timeout_s
                    ):
                        continue
                    break
                out += retained
                if timed_out:
                    reported_limit = (
                        eff_verify_timeout_s
                        if cmd_limit == eff_verify_timeout_s
                        else (round(cmd_limit, 3) if cmd_limit >= 0.001 else cmd_limit)
                    )
                    return _remote_decision(
                        "verify_timeout",
                        verify_commands_run=idx,
                        verify_output=out,
                        command=display,
                        timeout_s=reported_limit,
                        elapsed_s=elapsed_s,
                        **fields,
                    )
                if rc is None:
                    return _remote_decision(
                        "verify_launch_failed", verify_commands_run=idx, verify_output=out, failed_command=display, **fields
                    )
                if rc != 0:
                    summary_output = failure_output[:remaining_output]
                    if failure_output[remaining_output:remaining_output + 1] not in (b"", b"\n"):
                        summary_output = summary_output.rpartition(b"\n")[0]
                    return _remote_decision(
                        "verify_failed",
                        verify_commands_run=idx,
                        verify_exit_code=rc,
                        verify_output=out,
                        failed_command=display,
                        verify_failure_summary=_summarize_verify_failure(idx, summary_output),
                        verify_output_tail=_verify_failure_tail(failure_output),
                        **fields,
                    )
        finally:
            if group_home is not None:
                _rmtree_isolated_home(group_home)
    return _remote_decision("ok", verify_commands_run=idx, verify_exit_code=0, verify_output=out, **fields)

def record_remote_accept_decision(
    ledger: Ledger, *, node: str, repo: Optional[str], attempt: Any, fence: Any, result: RemoteAcceptResult, timestamp: float,
) -> Optional[Dict[str, Any]]:
    """Append the guard decision as accept/reject with fixed fields only (never branch-controlled text).

    Same field convention as the local accept path: ``commit`` = base, ``sha`` = tip. ``state`` carries the
    driver-computed scope file count as ``scope_files=<n>``. An accept is written only with exactly
    ``REMOTE_ACCEPT_EVENT_KEYS``; returns None when nothing was appended (callers must then fail closed).
    """
    if result.reason not in REMOTE_ACCEPT_REASONS or result.accepted != (result.reason == "ok"):
        return None
    if result.reason in GIT_NO_ANSWER_REASONS:
        return None  # A missing observation is no decision.
    d = result.decision
    kw: Dict[str, Any] = {"node": node, "node_type": "implement", "repo": repo, "reason": f"remote_accept_{result.reason}",
                          "attempt": attempt, "fence": fence}
    for key, src in (("commit", "base_sha"), ("sha", "tip_sha"), ("diff_sha256", "diff_sha256")):
        if isinstance(d.get(src), str):
            kw[key] = d[src]
    if not result.accepted:
        kw["command"] = result.failed_command
        if result.reason == "verify_timeout":
            cmd = d.get("command")
            to_val = _finite_float_or_none(d.get("timeout_s"))
            el_val = _finite_float_or_none(d.get("elapsed_s"))
            if (
                _is_strict_int(d.get("verify_commands_run"))
                and d["verify_commands_run"] >= 1
                and isinstance(cmd, str)
                and cmd.strip()
                and to_val is not None
                and to_val > 0
                and el_val is not None
                and el_val >= 0
            ):
                kw["timed_out"] = True
                kw["command"] = cmd.strip()
                kw["timeout_s"] = to_val
                kw["elapsed_s"] = el_val
        return _record_reject(ledger, timestamp=timestamp, status="rejected", **kw)
    scope = d.get("changed_files")
    try:
        ev = _build_whitelisted_event("accept", timestamp=timestamp, status="accepted", **kw)
        if not (_is_strict_int(scope) and scope >= 1):
            return None
        ev["state"] = f"scope_files={scope}"
        proof = {key: d[key] for key in REMOTE_REVIEW_PROOF_KEYS if key in d}
        ev.update(proof)
        validate_event(ev)
        expected_keys = REMOTE_ACCEPT_EVENT_KEYS | (REMOTE_REVIEW_PROOF_KEYS if proof else set())
        if set(ev) != expected_keys:
            return None
        ledger.append(ev)
        return ev
    except (LedgerError, OSError):
        return None

def find_remote_accept(events: Sequence[Mapping[str, Any]], *, node: str, repo: str, base_sha: str, tip_sha: str) -> Optional[Mapping[str, Any]]:
    """Return the node's latest accept/reject/submit if it is a remote guard accept bound to (repo, base, tip)
    with exactly ``REMOTE_ACCEPT_EVENT_KEYS``, else None."""
    latest: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("node") == node and ev.get("type") in ("accept", "reject", "submit") and ev.get("node_type") != "review":
            latest = ev
    if latest is None or latest.get("type") != "accept" or latest.get("reason") != "remote_accept_ok":
        return None
    if set(latest) not in (REMOTE_ACCEPT_EVENT_KEYS, REMOTE_ACCEPT_EVENT_KEYS | REMOTE_REVIEW_PROOF_KEYS) or latest.get("repo") != repo:
        return None
    if _normalize_git_sha(latest.get("commit")) != base_sha or _normalize_git_sha(latest.get("sha")) != tip_sha:
        return None
    return latest

def _prior_pr_outcome(prior_pr: Mapping[str, Any], repo: str) -> "OpenPRResult":
    """A pr_opened row already binds this node, repo and tip: refuse, never create a second PR."""
    return OpenPRResult(ok=False, reason="pr_already_opened", detail="a pull request for this tip is already recorded", ledger_event=dict(prior_pr))

def find_remote_pr_opened(events: Sequence[Mapping[str, Any]], *, after: int, node: str, repo: str, tip_sha: str) -> Optional[Mapping[str, Any]]:
    """Return a ``pr_opened`` row after index ``after`` bound to (node, repo, tip) with a pr_number >= 1, else None."""
    for ev in events[after + 1:]:
        if (ev.get("type") == "pr_opened" and ev.get("node") == node and ev.get("repo") == repo
                and _normalize_git_sha(ev.get("sha")) == tip_sha and _is_strict_int(ev.get("pr_number")) and ev["pr_number"] >= 1):
            return ev
    return None

__all__ = [name for name in globals() if not name.startswith("__")]
