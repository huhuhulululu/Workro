"""Accept guard for non-local writer lanes."""
from __future__ import annotations

from .accept_core import *
from .accept_paths import *
from .accept_policy import *
from .accept_scope import *

REMOTE_ACCEPT_REASONS = frozenset({
    "ok", "invalid_sha", "base_mismatch", "scratch_unavailable", "tip_mismatch", "base_not_ancestor",
    "base_unavailable", "diff_compute_failed", "empty_diff", "missing_allowed_files", "out_of_scope_file",
    "diff_sha_mismatch", "missing_verify_commands", "verify_command_invalid", "verify_launch_failed",
    "verify_failed", "verify_timeout", "invalid_timeout", "ledger_write_failed", "decision_write_failed",
    "invalid_repo", "invalid_branch", "already_accepted",
    "insufficient_high_risk_reviews", "missing_security_review", "duplicate_reviewer_family",
    "unlabelled_high_risk_review",
})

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

def _remote_review_scheduler(ledger, events):
    from workro import cli
    from workro.scheduler import GraphError

    try:
        return cli._scheduler_for(events, ledger) if cli._accepted_handovers(events) else None, None
    except (GraphError, LedgerError, OSError, ValueError, KeyError, TypeError):
        return None, "insufficient_high_risk_reviews"

def _high_risk_review_roles(scheduler, writer):
    from .scheduler import HIGH_RISK_REVIEW_ROLES

    if scheduler is None:
        return {}
    return {node: scheduler.nodes[node]["review_role"] for node, writers in scheduler.review_upstreams.items()
            if writer in writers and scheduler.nodes[node].get("review_role") in HIGH_RISK_REVIEW_ROLES}


def _review_writer_families(writer, family, lineage, scheduler, reviews):
    """Include the current writer family and any other current-round implement upstream of the selected reviews."""
    families = {family}
    if scheduler is not None:
        for review in reviews:
            for upstream in scheduler.review_upstreams.get(review, ()) - {writer}:
                state = lineage.get(upstream, {})
                families.add(state.get("family") if state.get("receipt") else None)
    return families


def _security_receipted(ledger, lineage, roles, *, repo, base, tip):
    """Return True only when a security node has a passing receipt bound to (repo, base, tip)."""
    from . import dispatch
    from .accept_store import _load_accepted_review_record

    binding = (repo, _normalize_git_sha(base), _normalize_git_sha(tip))
    for review, role in roles.items():
        if role != "security":
            continue
        state = lineage.get(review, {})
        submit, receipt = state.get("submit", {}), state.get("receipt")
        if (not receipt or submit.get("repo") != repo
                or receipt.get("fence") != submit.get("fence")):
            continue
        if receipt.get("report_path"):
            try:
                verdict, _ = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip)
            except (OSError, ValueError):
                continue
            if verdict["verdict"].lower() in PASSING_VERDICTS:
                return True
        else:
            acc_rev, acc_err, _ = _load_accepted_review_record(ledger, review)
            if (acc_err is None and acc_rev is not None
                    and (acc_rev.get("repo"), acc_rev.get("base"), acc_rev.get("tip")) == binding
                    and receipt.get("reason") != "review_no_go"
                    and acc_rev.get("verdict", {}).get("verdict", "").lower() in PASSING_VERDICTS):
                return True
    return False


def _review_has_binding(receipt, accepted, submit):
    return (receipt is not None and accepted is not None and accepted.get("type") == "accept"
            and accepted.get("status") == "accepted" and receipt.get("reason") != "review_no_go"
            and receipt.get("fence") == submit.get("fence")
            and accepted.get("attempt") == submit.get("attempt") and accepted.get("fence") == submit.get("fence"))


def _high_risk_review_error(passed, writer_families, *, security_receipted):
    from .scheduler import HIGH_RISK_REVIEW_ROLES

    missing = set(HIGH_RISK_REVIEW_ROLES) - passed.keys()
    families = {family for family, _ in passed.values()}
    if len(families) != len(passed) or families & writer_families:
        return "duplicate_reviewer_family"
    if missing:
        if missing == {"security"} and not security_receipted:
            return "missing_security_review"
        return "insufficient_high_risk_reviews"
    return None


def _has_unlabelled_passing_review(ledger, events, scheduler, lineage, *, writer, repo, base, tip):
    """Return True if any unlabelled review bound to (writer, repo, base, tip) has a passing verdict."""
    from . import dispatch
    from .accept_store import _load_accepted_review_record
    from .scheduler import HIGH_RISK_REVIEW_ROLES

    if scheduler is None:
        return False
    norm_base, norm_tip = _normalize_git_sha(base), _normalize_git_sha(tip)
    binding = (repo, norm_base, norm_tip)
    for review, writers in scheduler.review_upstreams.items():
        if writer not in writers:
            continue
        if scheduler.nodes[review].get("review_role") in HIGH_RISK_REVIEW_ROLES:
            continue
        state = lineage.get(review, {})
        submit, receipt = state.get("submit", {}), state.get("receipt")
        if receipt and submit.get("repo") == repo and receipt.get("fence") == submit.get("fence"):
            if receipt.get("report_path"):
                try:
                    verdict, _ = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip)
                except (OSError, ValueError):
                    verdict = None
                if verdict is not None and verdict["verdict"].lower() in PASSING_VERDICTS:
                    return True
            else:
                latest = next(
                    (e for e in reversed(events)
                     if e.get("node") == review and e.get("type") in ("accept", "reject", "submit")),
                    None,
                )
                acc_rev, acc_err, _ = _load_accepted_review_record(ledger, review)
                if (acc_err is None and acc_rev is not None
                        and (acc_rev.get("repo"), acc_rev.get("base"), acc_rev.get("tip")) == binding
                        and _review_has_binding(receipt, latest, submit)
                        and acc_rev.get("verdict", {}).get("verdict", "").lower() in PASSING_VERDICTS):
                    return True
        latest_rev = next(
            (e for e in reversed(events)
             if e.get("type") in ("accept", "reject") and e.get("node_type") == "review"
             and e.get("node") == review and e.get("repo") == repo
             and _normalize_git_sha(e.get("commit")) == norm_base
             and _normalize_git_sha(e.get("sha")) == norm_tip),
            None,
        )
        if latest_rev is not None and latest_rev.get("type") == "accept":
            acc_rev, acc_err, _ = _load_accepted_review_record(ledger, review)
            if (acc_err is None and acc_rev is not None
                    and (acc_rev.get("repo"), acc_rev.get("base"), acc_rev.get("tip")) == binding
                    and acc_rev.get("verdict", {}).get("verdict", "").lower() in PASSING_VERDICTS):
                return True
    return False


def _bound_review_diff(ledger, scheduler, lineage, *, node, repo, base, tip):
    """Return the diff_sha256 every verified review of (repo, base, tip) for this writer reports, or None if none does.

    Any risk tier: two bound reviews that disagree are a mismatch, never a pick.
    """
    from workro import dispatch

    digests = set()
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
        digests.add(verdict["diff_sha256"])
    if len(digests) > 1:
        return None, "diff_sha_mismatch"
    return (digests.pop() if digests else None), None

def remote_review_diff_sha256(ledger, events, *, node, repo, base, tip):
    """The verified review report diff_sha256 for this writer revision (None when no review is bound to it)."""
    from workro.scheduler import replay_lineage

    scheduler, err = _remote_review_scheduler(ledger, events)
    if err:
        return None, err
    lineage = replay_lineage(events, scheduler.review_upstreams if scheduler else None)
    return _bound_review_diff(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)

def _review_diff_error(ledger, scheduler, lineage, *, node, repo, base, tip, diff):
    review_diff, err = _bound_review_diff(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip)
    if err or (review_diff is not None and review_diff != _normalize_sha256(diff)):
        return "diff_sha_mismatch"
    return None

@dataclass(frozen=True)
class _RemoteReview:
    node: str
    verdict: Dict[str, str]
    submit: Mapping[str, Any]
    receipt: Mapping[str, Any]
    route_model: Optional[str]


def _proving_remote_reviews(ledger, events, *, node, repo, base, tip, diff):
    """Verify the same review evidence at remote acceptance and before PR creation.

    For every risk tier the accepted diff_sha256 must equal the digest the bound review reports.
    """
    from workro import dispatch
    from workro.scheduler import replay_lineage

    scheduler, err = _remote_review_scheduler(ledger, events)
    if err:
        return {}, err
    writer = scheduler.nodes.get(node) if scheduler else None
    lineage = replay_lineage(events, scheduler.review_upstreams if scheduler else None)
    writer_state = lineage.get(node, {})
    writer_submit = writer_state.get("submit", {})
    risk = writer.get("risk", "normal") if writer else next(
        (ev["risk"] for kind in ("handover", "submit") for ev in reversed(events)
         if ev.get("node") == node and ev.get("type") == kind and "risk" in ev), "normal"
    )
    if risk != "high":
        diff_err = _review_diff_error(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip, diff=diff)
        return {}, diff_err
    prior_missing = _prior_missing_role_reject(
        events, node=node, attempt=writer_submit.get("attempt"), fence=writer_submit.get("fence"),
    )
    if prior_missing is not None:
        return {}, prior_missing
    writer_family = writer_state.get("family")
    if not writer_family or not writer_state.get("receipt") or writer_submit.get("repo") != repo or _normalize_sha256(diff) is None:
        return {}, "insufficient_high_risk_reviews"
    recorded_tip = writer_state["receipt"].get("commit")
    if recorded_tip is None:
        recorded_tip = writer_submit.get("commit")
    if recorded_tip is not None and _normalize_git_sha(recorded_tip) != tip:
        return {}, "insufficient_high_risk_reviews"
    roles = _high_risk_review_roles(scheduler, node)
    passed = {}
    report_paths = set()
    for review, role in roles.items():
        state = lineage.get(review, {})
        receipt = state.get("receipt")
        family = state.get("family")
        if (not receipt or not family or state["submit"].get("repo") != repo
                or receipt.get("fence") != state["submit"].get("fence")):
            continue
        try:
            verdict, path = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip, diff_sha256=diff)
        except (OSError, ValueError):
            continue
        if verdict["verdict"].lower() in PASSING_VERDICTS:
            if role in passed or path in report_paths:
                return {}, "insufficient_high_risk_reviews"
            passed[role] = (family, _RemoteReview(review, verdict, state["submit"], receipt, state.get("route_model")))
            report_paths.add(path)
    reviews = [review.node for _, review in passed.values()]
    writer_families = _review_writer_families(node, writer_family, lineage, scheduler, reviews)
    if None in writer_families:
        return {}, "insufficient_high_risk_reviews"
    security_receipted = _security_receipted(ledger, lineage, roles, repo=repo, base=base, tip=tip)
    if error := _high_risk_review_error(passed, writer_families, security_receipted=security_receipted):
        return {}, error
    if _has_unlabelled_passing_review(ledger, events, scheduler, lineage, writer=node, repo=repo, base=base, tip=tip):
        return {}, "unlabelled_high_risk_review"
    if diff_err := _review_diff_error(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip, diff=diff):
        return {}, diff_err
    return dict(passed.values()), None


def remote_high_risk_review_proof(ledger, events, *, node, repo, base, tip, diff):
    """Return only the public node and family lists for the remote writer decision."""
    proof, error = _proving_remote_reviews(ledger, events, node=node, repo=repo, base=base, tip=tip, diff=diff)
    if not proof:
        return {}, error
    families = sorted(proof)
    return {"review_nodes": [proof[family].node for family in families], "review_families": families}, None

@dataclass(frozen=True)

class RemoteAcceptResult:
    """Closed-set decision of the remote writer accept guard; ``verify_output`` never reaches the ledger."""

    accepted: bool
    reason: str
    decision: Dict[str, Any]
    verify_output: bytes = b""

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
    out = fields.pop("verify_output", b"")
    doc: Dict[str, Any] = {k: None for k in REMOTE_ACCEPT_DECISION_KEYS}
    doc.update({"diff_sha256_compared": False, "changed_files": 0, "out_of_scope_files": 0, "verify_commands_run": 0, "verify_output_bytes": len(out)})
    doc.update(fields)
    doc.update(accepted=reason == "ok", reason=reason)
    return RemoteAcceptResult(accepted=reason == "ok", reason=reason, decision=doc, verify_output=out)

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

def guard_remote_snapshot(
    scratch_repo: str,
    *,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any],
    env: Mapping[str, str],
    timeout_s: float,
    verify_timeout_s: Optional[float] = None,
    git_cmd: str = "git",
    recorded_diff_sha256: Optional[str] = None,
    recorded_by_driver: bool = False,
    git_runner: Optional[RunnerFn] = None,
    output_cap_bytes: int = REMOTE_VERIFY_OUTPUT_CAP_BYTES,
) -> RemoteAcceptResult:
    """Guard a remote writer's receipt SHA using only objects fetched into ``scratch_repo`` by the driver.

    Never consumes a file list or diff hash reported by the remote side; any failure is a closed-set refusal.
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

    def _git(*args: str) -> Optional[CommandResult]:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        res, err = _invoke_runner(git_runner, [git_cmd, "-C", scratch_repo, "-c", f"core.hooksPath={os.devnull}", *args],
                                  cwd=scratch_repo, env=env, timeout=min(rem, DEFAULT_CMD_TIMEOUT_S))
        return None if err is not None else res

    head = _git("rev-parse", "--verify", "HEAD^{commit}")
    if head is None or head.returncode != 0 or _normalize_git_sha(head.stdout.strip()) != tip:
        return _remote_decision("tip_mismatch", **fields)
    anc = _git("merge-base", "--is-ancestor", base, tip)
    if anc is None:
        return _remote_decision("base_unavailable", **fields)
    if anc.returncode != 0:
        # The scratch holds the receipt SHA's full history, so a base it lacks cannot be an ancestor.
        has_base = _git("cat-file", "-e", f"{base}^{{commit}}")
        if has_base is None or (anc.returncode != 1 and has_base.returncode == 0):
            return _remote_decision("base_unavailable", **fields)
        return _remote_decision("base_not_ancestor", **fields)
    names = _git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, tip)
    if names is None or names.returncode != 0:
        return _remote_decision("diff_compute_failed", **fields)
    paths = [p for p in names.stdout.split("\x00") if p]
    diff = _git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base}..{tip}")
    if diff is None or diff.returncode != 0:
        return _remote_decision("diff_compute_failed", **fields)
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
    if recorded_by_driver and recorded_diff_sha256 is not None:
        fields["diff_sha256_compared"] = True
        if _normalize_sha256(recorded_diff_sha256) != fields["diff_sha256"]:
            return _remote_decision("diff_sha_mismatch", **fields)
    if not verify_commands:
        return _remote_decision("missing_verify_commands", **fields)
    parsed: List[Tuple[List[str], Dict[str, str], str]] = []
    for raw in verify_commands:
        argv, env_ov, err = _parse_policy_command(raw)
        if err is not None or argv is None or any(
            k in _REMOTE_VERIFY_FORBIDDEN_OVERRIDE_KEYS or k.startswith(_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_PREFIXES) for k in env_ov
        ):
            return _remote_decision("verify_command_invalid", **fields)
        display = raw.strip() if isinstance(raw, str) else shlex.join(argv)
        parsed.append((argv, env_ov, display))
    out = b""
    for idx, (argv, env_ov, display) in enumerate(parsed, 1):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return _remote_decision(
                "verify_timeout",
                verify_commands_run=idx - 1,
                verify_output=out,
                **fields,
            )
        cmd_limit = min(rem, eff_verify_timeout_s)
        remaining_output = max(0, output_cap_bytes - len(out))
        # Keep failure context even after the aggregate buffer fills, plus one byte to check the first line.
        capture_limit = max(remaining_output, 2 * REMOTE_VERIFY_FAILURE_TAIL_MAX_BYTES)
        t0 = time.monotonic()
        rc, timed_out, chunk = run_isolated_capped(argv, cwd=scratch_repo, env={**env, **env_ov}, timeout_s=cmd_limit,
                                                   cap_bytes=capture_limit + 1)
        elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
        failure_output = chunk
        if rc and len(chunk) > capture_limit:
            preceding, chunk = chunk[:1], chunk[1:]
            # A partial first line may be missing the key or prefix needed to redact a value.
            failure_output = chunk if preceding == b"\n" else chunk.partition(b"\n")[2]
        retained = chunk[:remaining_output]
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
            return _remote_decision("verify_launch_failed", verify_commands_run=idx, verify_output=out, **fields)
        if rc != 0:
            summary_output = failure_output[:remaining_output]
            if failure_output[remaining_output:remaining_output + 1] not in (b"", b"\n"):
                summary_output = summary_output.rpartition(b"\n")[0]
            return _remote_decision(
                "verify_failed",
                verify_commands_run=idx,
                verify_exit_code=rc,
                verify_output=out,
                verify_failure_summary=_summarize_verify_failure(idx, summary_output),
                verify_output_tail=_verify_failure_tail(failure_output),
                **fields,
            )
    return _remote_decision("ok", verify_commands_run=len(parsed), verify_exit_code=0, verify_output=out, **fields)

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
    d = result.decision
    kw: Dict[str, Any] = {"node": node, "node_type": "implement", "repo": repo, "reason": f"remote_accept_{result.reason}",
                          "attempt": attempt, "fence": fence}
    for key, src in (("commit", "base_sha"), ("sha", "tip_sha"), ("diff_sha256", "diff_sha256")):
        if isinstance(d.get(src), str):
            kw[key] = d[src]
    if not result.accepted:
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
