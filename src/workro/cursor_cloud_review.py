"""Cloud code-review subsystem for cursor_cloud and claude_cloud placements.

Extracted from workro.cursor_cloud so review dispatch preparation, prompt
composition, branch/nonce generation, polling, verdict blob verification,
report parsing/scrubbing, materialization, and settlement live in one cohesive
stdlib-only module while preserving 100% re-export and monkeypatch parity on
workro.cursor_cloud.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import accept, accept_policy, exec_local, ledger as _ledger, policy, remote_adapter, remote_dispatch

_MISSING = object()
_DEFAULT_PLACEMENT = "cursor_cloud"

REVIEW_NONCE_BYTES, DEFAULT_REVIEW_VERDICT_FILE, REVIEW_VERDICT_MAX_BYTES = 12, "REVIEW_VERDICT.txt", 65536
REVIEW_BRANCH_HASH_HEX, REVIEW_BRANCH_SLUG_MAX, REVIEW_BRANCH_MAX_LEN = 32, 64, 239
_REVIEW_NODE_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_REVIEW_FIRST_LINE_RE = re.compile(r"^VERDICT: (APPROVE|REJECT)$")
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_FINDING_PRIVATE_IPV4_RE = re.compile(
    rf"(?<!\d)(?:"
    rf"10(?:\.{_IPV4_OCTET}){{3}}"
    rf"|172\.(?:1[6-9]|2\d|3[01])(?:\.{_IPV4_OCTET}){{2}}"
    rf"|192\.168(?:\.{_IPV4_OCTET}){{2}}"
    rf"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.{_IPV4_OCTET}){{2}}"
    rf"|127(?:\.{_IPV4_OCTET}){{3}}"
    rf"|169\.254(?:\.{_IPV4_OCTET}){{2}}"
    rf")(?::\d{{1,5}})?(?!\d)"
)
_FINDING_ROOT_HOME_RE = re.compile(r"(?i)(?<![A-Za-z0-9._-])/" + "ro" + r"ot(?:/|(?![A-Za-z0-9_-]))")
_FINDING_MAIL_RE = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[\w-]+(?:\.[\w-]+)*", re.UNICODE)
_FINDING_SHAPE_PATTERNS = (_FINDING_PRIVATE_IPV4_RE, _FINDING_ROOT_HOME_RE, _FINDING_MAIL_RE)
# IPv6 branches of remote_dispatch._IP_RE only: its general dotted-quad branch would eat four-part version paths.
_FINDING_IPV6_RE = re.compile(
    r"(?i)\[[0-9a-f:]+:[0-9a-f:]+\](?::\d{1,5})?"
    r"|(?<![A-Za-z0-9:])(?:(?:[0-9a-f]{1,4}:){1,7}:|::)[0-9a-f:]*[0-9a-f](?![A-Za-z0-9:])"
    r"|(?<![A-Za-z0-9:])(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}(?![A-Za-z0-9:])"
)
_FINDING_SCRUB_PATTERNS = tuple(pat for kind, pat in _ledger._SENSITIVE_PATTERNS if kind != "email") + (
    _FINDING_IPV6_RE,
    *_FINDING_SHAPE_PATTERNS,
)
_has_bad_prompt_chars = _ledger.has_disallowed_control_or_format_char
_CLOUD_REVIEW_GOAL_REJECT_SENTENCE = (
    "A departure from the goal under this rule is a reason for VERDICT: REJECT, "
    "and the finding is written from line 4 on.\n"
)

_ORIGINALS: Dict[str, Any] = {}


def _cc_mod():
    mod = sys.modules.get("workro.cursor_cloud")
    if mod is None:
        from . import cursor_cloud as mod
    return mod


def _cc_attr(name: str) -> Any:
    """Resolve an attribute via workro.cursor_cloud so monkeypatches on cursor_cloud take effect."""
    mod = _cc_mod()
    if name in _ORIGINALS:
        cc_val = getattr(mod, name, _MISSING)
        if cc_val is not _MISSING and cc_val is not _ORIGINALS[name]:
            return cc_val
        return globals()[name]
    if hasattr(mod, name):
        return getattr(mod, name)
    if name in globals():
        return globals()[name]
    raise AttributeError(f"workro.cursor_cloud has no attribute {name!r}")


def review_environments(config_dir=None) -> Optional[Dict[str, str]]:
    """Return the named environment of each Cursor lane, or None when no Cursor review can be started."""
    cfg, _ = _cc_attr("load_cursor_cloud_config")(config_dir, _validate_cursor_env=False)
    return None if cfg is None else cfg["environments"]


def _valid_review_nonce(v: Any) -> bool:
    return type(v) is str and len(v) % 2 == 0 and bool(_cc_attr("_ledger")._REVIEW_NONCE_RE.fullmatch(v))


def _valid_canonical_sha(raw: Any) -> Optional[str]:
    if type(raw) is str and raw == raw.lower():
        s = _cc_attr("_valid_sha")(raw)
        if s == raw:
            return s
    return None


def _valid_review_repo(r: Any) -> bool:
    el = _cc_attr("exec_local")
    return (
        type(r) is str and "/" in r and not _cc_attr("_has_bad_prompt_chars")(r)
        and bool(el._REPO_KEY_RE.fullmatch(r))
        and not el._contains_sensitive_ledger_value(r)
    )


def _valid_review_base(b: Any) -> bool:
    return (
        type(b) is str and not _cc_attr("_has_bad_prompt_chars")(b)
        and _cc_attr("remote_dispatch")._valid_tok(b)
        and not _cc_attr("exec_local")._contains_sensitive_ledger_value(b)
    )


def _valid_review_branch_arg(b: Any) -> bool:
    return (
        type(b) is str and not _cc_attr("_has_bad_prompt_chars")(b)
        and _cc_attr("accept")._is_valid_branch_name(b) and not any(c.isspace() for c in b)
        and not _cc_attr("exec_local")._contains_sensitive_ledger_value(b)
    )


def generate_review_nonce(nbytes: int = REVIEW_NONCE_BYTES) -> str:
    """Generate a cryptographically random hex nonce with >= 96 bits of entropy."""
    min_bytes = _cc_attr("REVIEW_NONCE_BYTES")
    if type(nbytes) is not int or not (min_bytes <= nbytes <= 32):
        raise ValueError("review nonce must be between 12 (96 bits) and 32 (256 bits) bytes")
    return _cc_attr("secrets").token_hex(nbytes)


def _valid_verdict_filename(val: Any) -> bool:
    if type(val) is not str or ".." in val or _cc_attr("_has_bad_prompt_chars")(val) or not _cc_attr("_ledger")._VERDICT_FILE_RE.fullmatch(val):
        return False
    acc = _cc_attr("accept")
    lit, err = acc._validate_git_literal_path(val)
    return not err and lit == val and not acc._is_forbidden_git_config_path(lit) and not _cc_attr("exec_local")._contains_sensitive_ledger_value(val)


def review_branch_name(node_id: str, nonce: str, placement: str = "claude_cloud") -> str:
    """Build a per-dispatch cloud review branch name: rv-<slug>-<hash>-<nonce>, or a short rv-<hash>-<nonce> for the Cursor script."""
    el = _cc_attr("exec_local")
    try:
        el._validate_identifier(node_id, "node_id")
    except el.ExecLocalError as exc:
        raise ValueError("invalid_review_node_id") from exc
    if not _cc_attr("_valid_review_nonce")(nonce):
        raise ValueError("invalid_review_nonce")
    slug_re = _cc_attr("_REVIEW_NODE_SLUG_RE")
    slug_max = _cc_attr("REVIEW_BRANCH_SLUG_MAX")
    hash_hex = _cc_attr("REVIEW_BRANCH_HASH_HEX")
    max_len = _cc_attr("REVIEW_BRANCH_MAX_LEN")
    slug = (slug_re.sub("-", node_id.lower()).strip("-") or "node")[:slug_max].rstrip("-") or "node"
    nid_tag = _cc_attr("hashlib").sha256(node_id.encode("utf-8")).hexdigest()[:hash_hex]
    branch = f"workro/rv-{nid_tag[:16]}-{nonce}" if placement == _cc_attr("PLACEMENT") else f"workro/rv-{slug}-{nid_tag}-{nonce}"
    if (
        len(branch) > max_len or _cc_attr("_has_bad_prompt_chars")(branch)
        or not _cc_attr("accept")._is_valid_branch_name(branch) or el._contains_sensitive_ledger_value(branch)
    ):
        raise ValueError("invalid_review_branch")
    return branch


def compose_cloud_review_prompt(
    *, repo: str, base: str, branch_to_review: str, receipt_sha: str, nonce: str,
    verdict_file: str = DEFAULT_REVIEW_VERDICT_FILE,
) -> str:
    """Compose the fixed cloud review prompt containing only whitelisted fields."""
    if not _cc_attr("_valid_review_repo")(repo): raise ValueError("invalid_review_repo")
    if not _cc_attr("_valid_review_base")(base): raise ValueError("invalid_review_base")
    if not _cc_attr("_valid_review_branch_arg")(branch_to_review): raise ValueError("invalid_branch_to_review")
    if not _cc_attr("_valid_canonical_sha")(receipt_sha): raise ValueError("invalid_receipt_sha")
    if not _cc_attr("_valid_review_nonce")(nonce): raise ValueError("invalid_review_nonce")
    if not _cc_attr("_valid_verdict_filename")(verdict_file): raise ValueError("invalid_verdict_file")
    return "\n".join((
        _cc_attr("DEFAULT_SAMPLE_LINE"), "",
        "Cloud code review delivery instructions (fixed template):",
        f"REPO: {repo}", f"BASE: {base}", f"REVIEW_BRANCH: {branch_to_review}",
        f"RECEIPT_SHA: {receipt_sha}", f"NONCE: {nonce}", f"VERDICT_FILE: {verdict_file}", "",
        "Requirements:",
        f"2. Base your review branch directly on commit {receipt_sha} and create exactly ONE commit whose sole parent is {receipt_sha}.",
        f"3. That commit must add exactly ONE file named {verdict_file} and modify or delete nothing else. "
        "This is a review: a command that fails is something to report, never something to repair. Push once.",
        "4. The verdict file must be UTF-8 plain text with no control characters (tabs allowed) and these exact first three lines:",
        "VERDICT: APPROVE or VERDICT: REJECT", f"NONCE: {nonce}", f"SHA: {receipt_sha}",
        "5. Place concise review findings (if any) starting on line 4. "
        "A finding is a reason for VERDICT: REJECT only when it demonstrates a violation caused by this revision, "
        "or a departure from the goal when a goal is given below. "
        "Preferences, speculation about unsupported inputs, and unrelated baseline defects are notes. "
        "Write notes from line 4 on as well; with only notes write VERDICT: APPROVE.",
        f"6. {_cc_attr('accept_policy').REVIEW_TESTING_INSTRUCTION} The hosted CI runs the full suite.",
    )) + "\n"


def _validate_review_dispatch_spec(
    dispatch: exec_local.DispatchRecord, review_spec: Mapping[str, Any], eff_b: Any, default_wait_t: float, *, claude: bool,
) -> Tuple[Any, Tuple[str, str], Optional[str]]:
    eff_wait_t = default_wait_t if review_spec["wait_timeout_s"] is None else review_spec["wait_timeout_s"]
    extra_sec = (review_spec["branch_to_review"], review_spec["verdict_file"])
    rv_err = (
        "invalid_wait_timeout_s" if not _cc_attr("remote_dispatch")._valid_wait_timeout(eff_wait_t)
        else "invalid_review_node_type" if dispatch.node_type != "review"
        else "missing_repo" if not _cc_attr("_valid_review_repo")(dispatch.target_repo_key)
        else "invalid_receipt_sha" if not _cc_attr("_valid_canonical_sha")(review_spec["receipt_sha"])
        else "invalid_branch_to_review" if not _cc_attr("_valid_review_branch_arg")(review_spec["branch_to_review"])
        else "invalid_verdict_file" if not _cc_attr("_valid_verdict_filename")(review_spec["verdict_file"])
        else ("invalid_claude_base" if claude else "invalid_cursor_base") if not _cc_attr("_valid_review_base")(eff_b)
        else (
            "review_tip_mismatch"
            if (claude and dispatch.tip_sha is not None and _cc_attr("accept")._normalize_git_sha(dispatch.tip_sha) != review_spec["receipt_sha"])
            else None
        )
    )
    return eff_wait_t, extra_sec, rv_err


def _load_review_goal_block(dispatch: exec_local.DispatchRecord, state_dir: Optional[str]) -> Tuple[str, Optional[str]]:
    ap = _cc_attr("accept_policy")
    try:
        review_goal_block = ap.review_go_goal_block(state_dir)
    except ap.ReviewRejected as exc:
        return "", str(exc) or "review_goal_unreadable"
    if review_goal_block and dispatch.review_task_text is None:
        return "", "review_task_text_unavailable"
    return review_goal_block, None


def _prepare_review_dispatch_branch(
    dispatch: exec_local.DispatchRecord, review_spec: Mapping[str, Any], placement: str,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    try:
        nonce = _cc_attr("generate_review_nonce")() if review_spec["nonce_fn"] is None else review_spec["nonce_fn"]()
        if not _cc_attr("_valid_review_nonce")(nonce):
            raise ValueError("invalid_review_nonce")
        expected_br = _cc_attr("review_branch_name")(dispatch.node_id, nonce, placement)
        return nonce, expected_br, expected_br[len("workro/"):], None
    except ValueError as exc:
        return None, None, None, str(exc)


def _compose_review_dispatch_prompt(
    dispatch: exec_local.DispatchRecord, review_spec: Mapping[str, Any], eff_b: str, nonce: str, review_goal_block: str,
) -> str:
    prompt_text = _cc_attr("compose_cloud_review_prompt")(
        repo=dispatch.target_repo_key, base=eff_b, branch_to_review=review_spec["branch_to_review"],
        receipt_sha=review_spec["receipt_sha"], nonce=nonce, verdict_file=review_spec["verdict_file"],
    )
    if review_goal_block:
        task_section = f"Task acceptance instructions:\n{dispatch.review_task_text}\n"
        prompt_text = f"{prompt_text}\n{task_section}{review_goal_block}{_cc_attr('_CLOUD_REVIEW_GOAL_REJECT_SENTENCE')}"
    return prompt_text


def _review_submit_extra(
    expected_br: str, nonce: str, review_spec: Mapping[str, Any], expires_at: float, aid: Optional[str],
) -> Dict[str, Any]:
    return {
        "branch": expected_br, "review_nonce": nonce, "receipt_sha": review_spec["receipt_sha"],
        "review_verdict_file": review_spec["verdict_file"], "expires_at": expires_at,
        **({"dispatched_agent_id": aid} if (aid and _cc_attr("_valid_agent_id")(aid)) else {}),
    }


def _review_meta_document(
    dispatch: exec_local.DispatchRecord, review_spec: Mapping[str, Any], nonce: str, aid: str, expires_at: float,
) -> Dict[str, Any]:
    return {
        "base_sha": _cc_attr("_valid_sha")(dispatch.base_sha), "receipt_sha": review_spec["receipt_sha"],
        "review_nonce": nonce, "review_verdict_file": review_spec["verdict_file"],
        "branch_to_review": review_spec["branch_to_review"], "dispatched_agent_id": aid,
        "expires_at": expires_at, "pre_head": None,
    }


def _scrub_finding_shapes_uncut(line: str) -> str:
    patterns, re_mod = _cc_attr("_FINDING_SCRUB_PATTERNS"), _cc_attr("re")
    res = re_mod.sub(r"\S+", lambda m: "[redacted]" if any(p.search(m.group(0)) for p in patterns) else m.group(0), line)
    for pat in patterns:
        res = pat.sub("[redacted]", res)
    return res


def _scrub_finding_shapes(line: str) -> str:
    patterns, scrub_uncut = _cc_attr("_FINDING_SCRUB_PATTERNS"), _cc_attr("_scrub_finding_shapes_uncut")
    rd, ldg = _cc_attr("remote_dispatch"), _cc_attr("_ledger")
    out = rd._truncate_utf8_bytes(scrub_uncut(line), ldg.ASK_MAX_LINE_BYTES)
    if any(p.search(out) for p in patterns):
        out = rd._truncate_utf8_bytes(scrub_uncut(out), ldg.ASK_MAX_LINE_BYTES)
        if any(p.search(out) for p in patterns):
            return "[redacted]"
    return out


def parse_cloud_review_verdict(
    raw_bytes: bytes, *, expected_nonce: str, expected_sha: str,
) -> Tuple[Optional[str], Optional[list], Optional[str]]:
    """Strictly parse and validate a cloud review verdict blob."""
    valid_nonce, valid_sha = _cc_attr("_valid_review_nonce"), _cc_attr("_valid_canonical_sha")
    if not valid_nonce(expected_nonce): return None, None, "nonce_mismatch"
    if not valid_sha(expected_sha): return None, None, "sha_mismatch"
    if not isinstance(raw_bytes, (bytes, bytearray)): return None, None, "invalid_utf8"
    if len(raw_bytes) == 0: return None, None, "empty_verdict"
    if len(raw_bytes) > _cc_attr("REVIEW_VERDICT_MAX_BYTES"): return None, None, "oversize"
    try:
        text = bytes(raw_bytes).decode("utf-8")
    except UnicodeDecodeError:
        return None, None, "invalid_utf8"
    text = text.replace("\r\n", "\n")
    if _cc_attr("_has_bad_prompt_chars")(text, allow_tab_newline=True):
        return None, None, "control_chars"
    lines = text[:-1].split("\n") if text.endswith("\n") else text.split("\n")
    if not lines: return None, None, "empty_verdict"
    if not (m_first := _cc_attr("_REVIEW_FIRST_LINE_RE").fullmatch(lines[0])): return None, None, "bad_first_line"
    if len(lines) < 3: return None, None, "missing_or_duplicate_fields"
    fields: Dict[str, str] = {}
    for ln in lines[1:3]:
        for key in ("NONCE", "SHA"):
            if ln.startswith(f"{key}: "):
                if key in fields: return None, None, "missing_or_duplicate_fields"
                fields[key] = ln[len(key) + 2:]
                break
        else:
            return None, None, "missing_or_duplicate_fields"
    if len(fields) != 2: return None, None, "missing_or_duplicate_fields"
    sec_mod = _cc_attr("secrets")
    if not valid_nonce(fields["NONCE"]) or not sec_mod.compare_digest(fields["NONCE"], expected_nonce):
        return None, None, "nonce_mismatch"
    if not valid_sha(fields["SHA"]) or not sec_mod.compare_digest(fields["SHA"], expected_sha):
        return None, None, "sha_mismatch"
    body = lines[3:]
    if body and any(ln.strip() for ln in body):
        scrub_uncut, scrub = _cc_attr("_scrub_finding_shapes_uncut"), _cc_attr("_scrub_finding_shapes")
        pre_scrubbed = [scrub_uncut(ln) for ln in body[:_cc_attr("_ledger").ASK_MAX_LINES]]
        scrubbed = _cc_attr("remote_dispatch")._scrub_ask_lines(pre_scrubbed)
        findings = [scrub(ln) for ln in scrubbed] if scrubbed else None
    else:
        findings = None
    return m_first.group(1).lower(), findings, None


@dataclasses.dataclass(frozen=True)
class CloudReviewDispatchResult:
    status: str
    submitted: Optional[bool]
    retryable: bool
    slot_kept: bool
    node_id: str
    task_id: str
    attempt_id: int
    review_branch: Optional[str] = None
    nonce: Optional[str] = None
    receipt_sha: Optional[str] = None
    dispatched_agent_id: Optional[str] = None
    verdict_file: Optional[str] = None
    expires_at: Optional[float] = None
    reason: Optional[str] = None
    exit_code: Optional[int] = None
    execution: Optional[exec_local.ExecutionResult] = None


@dataclasses.dataclass(frozen=True)
class CloudReviewCollectResult:
    outcome: str
    approved: bool
    verdict: Optional[str]
    reason: str
    detail: Optional[str] = None
    dispatch_id: Optional[str] = None
    task_id: Optional[str] = None
    branch: Optional[str] = None
    commit: Optional[str] = None
    exit_code: Optional[int] = None
    findings: Optional[Tuple[str, ...]] = None
    ledger_recorded: bool = False
    report_path: Optional[str] = None


def _review_agent_ended(status_fn, remaining: Callable[[], float]) -> bool:
    # urllib's timeout applies to individual socket operations. Bound the whole
    # question as well, even if headers and body each arrive within that timeout.
    ended = False
    ended_statuses, status_timeout_s = _cc_attr("_CURSOR_ENDED_STATUSES"), _cc_attr("_CURSOR_STATUS_TIMEOUT_S")
    ctx_mod = _cc_attr("contextlib")

    def ask():
        nonlocal ended
        with ctx_mod.suppress(Exception):
            ended = status_fn(remaining) in ended_statuses

    reader = _cc_attr("threading").Thread(target=ask, daemon=True)
    try:
        reader.start()
    except RuntimeError:
        return False
    reader.join(max(0.0, min(status_timeout_s, remaining())))
    return False if reader.is_alive() else ended


def _poll_until_stable(
    git_cmd: str, url: str, br: str, git_runner, timeout_s: float, poll_s: float, repo_roots: Sequence[str],
    mono: Callable[[], float], slp: Callable[[float], None], *, push_credential=None,
    start_sha: Optional[str] = None, status_fn: Optional[Callable[[Callable[[], float]], str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Wait for two equal heads. A head at start_sha is only the published start commit, not a delivery.

    While no new head is there, status_fn is asked at each poll. The first ended answer leaves at most the grace time.
    It changes nothing else: a head that only the last poll sees is not delivered.
    """
    deadline, prev_sha = mono() + timeout_s, None
    poll_ls_remote = _cc_attr("_poll_ls_remote")
    acc, rd = _cc_attr("accept"), _cc_attr("remote_dispatch")

    def remaining():
        return deadline - mono()

    def read_head():
        timeout = min(acc.DEFAULT_CMD_TIMEOUT_S, max(1.0, remaining()))
        return poll_ls_remote(git_cmd, url, br, git_runner, timeout, repo_roots, push_credential=push_credential)

    while True:
        sha, poll_err = rd.read_past_missing(read_head, pause_s=poll_s, deadline=deadline, mono=mono, slp=slp)
        if poll_err == rd.COLLECT_READ_EXPIRED: return None, None
        if poll_err: return None, poll_err
        if sha == start_sha: sha = None
        if sha is not None and sha == prev_sha: return sha, None
        rem = remaining()
        if rem <= 0: return None, None
        if sha is None and status_fn is not None:
            if _cc_attr("_review_agent_ended")(status_fn, remaining):
                # A later ended answer cannot move this end: the clock only goes forward.
                deadline = min(deadline, mono() + _cc_attr("_CURSOR_FINISHED_GRACE_S"))
            rem = remaining()
            if rem <= 0: return None, None
        prev_sha = sha
        slp(min(poll_s, rem))


def execute_cursor_cloud_review(
    dispatch: exec_local.DispatchRecord, *, receipt_sha: str, branch_to_review: str,
    placement: str = _DEFAULT_PLACEMENT, verdict_file: str = DEFAULT_REVIEW_VERDICT_FILE,
    ledger: _ledger.Ledger, handover=None, node=None, config_dir=None, runner=None, git_runner=None,
    now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, wait_timeout_s=None,
    pre_submit_check=None, nonce_fn: Optional[Callable[[], str]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None,
) -> CloudReviewDispatchResult:
    """Dispatch a cloud review via shared cursor_cloud launch plumbing with a >=96-bit nonce and closed ledger record."""
    ex, info = _cc_attr("_dispatch_cursor_core")(
        dispatch, placement=placement, ledger=ledger, handover=handover, node=node,
        eff_p=f"review:{dispatch.node_id}", config_dir=config_dir, runner=runner, git_runner=git_runner,
        now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check,
        review_spec={
            "receipt_sha": receipt_sha, "branch_to_review": branch_to_review,
            "verdict_file": verdict_file, "wait_timeout_s": wait_timeout_s, "nonce_fn": nonce_fn,
        },
        sleep_fn=sleep_fn, monotonic_fn=monotonic_fn,
    )
    return _cc_attr("CloudReviewDispatchResult")(
        ex.status, ex.submitted, ex.retryable, ex.slot_kept, ex.node_id, ex.task_id, ex.attempt_id,
        info.get("review_branch"), info.get("nonce"), _cc_attr("_valid_canonical_sha")(receipt_sha),
        ex.dispatch_id, verdict_file, info.get("expires_at"), ex.reason, ex.exit_code, ex,
    )


def _read_git_blob_bytes(
    git_cmd: str, bare: str, obj_spec: str, home: str, scratch: str, git_runner, timeout: float,
) -> Tuple[Optional[bytes], Optional[str]]:
    argv = [git_cmd, "-C", bare, "-c", f"core.hooksPath={_cc_attr('os').devnull}", "cat-file", "blob", obj_spec]
    env = _cc_attr("_git_env")(home, scratch)
    try:
        if git_runner is None:
            sub_mod = _cc_attr("subprocess")
            p = sub_mod.run(
                argv, cwd=home, env=env, stdin=sub_mod.DEVNULL,
                stdout=sub_mod.PIPE, stderr=sub_mod.PIPE, timeout=timeout, check=False,
            )
            return (p.stdout, None) if p.returncode == 0 else (None, "fetch_failed")
        raw = git_runner(argv, cwd=home, env=env, timeout=timeout)
        rc, out = (
            (raw.returncode, raw.stdout)
            if isinstance(raw, (_cc_attr("exec_local").CommandResult, _cc_attr("accept").CommandResult))
            else ((raw[0], raw[1]) if isinstance(raw, tuple) and len(raw) >= 2 else (None, None))
        )
        if type(rc) is not int or rc != 0: return None, "fetch_failed"
        if isinstance(out, (bytes, bytearray)): return bytes(out), None
        if isinstance(out, str) and "\ufffd" in out: return None, "invalid_utf8"
        return (out.encode("utf-8"), None) if isinstance(out, str) else (None, "fetch_failed")
    except Exception:
        return None, "fetch_failed"


def _verify_and_read_review_verdict(
    git_cmd: str, url: str, branch: str, commit_sha: str, receipt_sha: str, verdict_file: str,
    state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float, *,
    push_credential=None, cursor_review: bool = False,
) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
    ok, fetched_bare = _cc_attr("_git_ok"), _cc_attr("_fetched_bare")
    cred_refuse, max_bytes = _cc_attr("_CRED_REFUSE_ERRORS"), _cc_attr("REVIEW_VERDICT_MAX_BYTES")
    read_blob, valid_sha = _cc_attr("_read_git_blob_bytes"), _cc_attr("_valid_sha")
    obj_spec = f"{commit_sha}:{verdict_file}"

    def filtered_out(bare, run, probe, blob_sha):
        # A failed cat-file -e alone cannot distinguish an omitted blob from a read error.
        if probe[1] or probe[0] is None or probe[0].returncode not in (1, 128):
            return False
        listing = run("-C", bare, "rev-list", "--objects", "--missing=print", "--no-object-names", commit_sha, "--", verdict_file)
        return ok(listing) and f"?{blob_sha}" in listing[0].stdout.splitlines()

    def _read_checked(bare: str, home: str, scratch: str, run) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
        if not ok(ctype := run("-C", bare, "cat-file", "-t", obj_spec)): return None, "fetch_failed", None
        if ctype[0].stdout.strip() != "blob": return None, "not_blob", None
        if not ok(csize := run("-C", bare, "cat-file", "-s", obj_spec)) or not csize[0].stdout.strip().isdigit():
            return None, "fetch_failed", None
        bsize = int(csize[0].stdout.strip())
        if bsize <= 0 or bsize > max_bytes: return None, ("empty_verdict" if bsize <= 0 else "oversize"), None
        raw_bytes, rerr = read_blob(git_cmd, bare, obj_spec, home, scratch, git_runner, timeout)
        if rerr or raw_bytes is None: return None, rerr or "fetch_failed", None
        if not (0 < len(raw_bytes) <= max_bytes):
            return None, ("empty_verdict" if not raw_bytes else "oversize"), None
        return raw_bytes, None, None

    with fetched_bare(
        git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout,
        push_credential=push_credential, extra_fetch_args=("--depth=2", "--filter=blob:none"),
    ) as (bare, home, scratch, run, ferr):
        if ferr in cred_refuse: return None, None, ferr
        if ferr: return None, ("fetch_failed" if ferr == "cursor_fetch_failed" else "stale_or_wrong_tip"), None
        if commit_sha == receipt_sha: return None, "stale_or_wrong_tip", None
        if not ok(cat_c := run("-C", bare, "cat-file", "-p", commit_sha)): return None, "fetch_failed", None
        parents = [ln[7:].strip() for ln in cat_c[0].stdout.split("\n\n", 1)[0].splitlines() if ln.startswith("parent ")]
        if len(parents) != 1 or valid_sha(parents[0]) != receipt_sha: return None, "invalid_commit_parent", None
        if not ok(dif := run("-C", bare, "-c", "core.quotepath=off", "diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id", receipt_sha, commit_sha)):
            return None, "fetch_failed", None
        out = dif[0].stdout
        if not out or not out.endswith("\x00"): return None, "extra_or_missing_files", None
        rows, perr = _cc_attr("accept")._parse_git_diff_raw_z(out)
        if perr or len(rows) != 1: return None, "extra_or_missing_files", None
        old_mode, new_mode, status, path = rows[0]
        if old_mode != "000000" or status != "A": return None, "extra_or_missing_files", None
        if path != verdict_file: return None, "wrong_verdict_file", None
        if new_mode != "100644": return None, "wrong_file_mode", None
        if ok(probe := run("-C", bare, "cat-file", "-e", obj_spec)):
            return _read_checked(bare, home, scratch, run)
        blob_sha = out.partition("\x00")[0].split()[3]  # New object in the sole validated raw diff row.
        if cursor_review and not filtered_out(bare, run, probe, blob_sha):
            return None, "fetch_failed", None

    with fetched_bare(
        git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout,
        push_credential=push_credential, extra_fetch_args=("--depth=1", f"--filter=blob:limit={max_bytes + 1}"),
    ) as (bare2, home2, scratch2, run2, ferr2):
        if ferr2 in cred_refuse: return None, None, ferr2
        if ferr2: return None, ("fetch_failed" if ferr2 == "cursor_fetch_failed" else "stale_or_wrong_tip"), None
        if not ok(probe := run2("-C", bare2, "cat-file", "-e", obj_spec)):
            if cursor_review and not filtered_out(bare2, run2, probe, blob_sha):
                return None, "fetch_failed", None
            return None, "oversize", None
        return _read_checked(bare2, home2, scratch2, run2)


def _claude_review_unparseable_reason(detail: Optional[str]) -> str:
    """Map cloud review parse/structure failures to existing MALFORMED_VERDICT reasons for claude_cloud."""
    if detail == "oversize": return "invalid_review_verdict_size"
    if detail == "wrong_verdict_file": return "missing_verdict_file"
    return "invalid_review_verdict"


def _materialize_claude_review_verdict(
    *, ledger: _ledger.Ledger, ex: exec_local.ExecutionResult, sub_ev: Mapping[str, Any],
    lcfg: exec_local.LocalExecConfig, url: str, rec_branch: str, commit_sha: str, rec_sha: str,
    state_dir: str, repo_roots: Sequence[str], git_runner: Any, approved: bool, findings: Optional[List[str]],
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Write a strict 5-key verdict JSON bound to base..receipt_sha so existing review acceptance can consume it."""
    el, acc = _cc_attr("exec_local"), _cc_attr("accept")
    events_now = ledger.read_events()
    writer_id = el.resolve_writer_node_id(events_now, ex.node_id, state_dir=state_dir)
    if writer_id is not None:
        writer_sub, writer_rec = el._bound_writer_completed_pair(events_now, state_dir, ex.node_id)
        trusted = lambda claimed, model: fam if (fam := acc.normalize_family(claimed)) and fam == acc.infer_family_from_model(model) else None
        w_fam = trusted(writer_sub.get("family"), writer_sub.get("model")) if isinstance(writer_sub, Mapping) else None
        r_fam = trusted(sub_ev.get("family"), sub_ev.get("model"))
        tip_ok = bool(writer_rec) and acc._normalize_git_sha(writer_rec.get("commit")) == rec_sha
        if not (w_fam and r_fam and w_fam != r_fam and tip_ok):
            fam_err = (
                "review_tip_mismatch" if (w_fam and r_fam and not tip_ok)
                else ("same_family_reviewer" if (w_fam and w_fam == r_fam and tip_ok) else "unknown_reviewer_family")
            )
            return None, fam_err, None
    base_sha = _cc_attr("_valid_sha")(ex.base_sha or sub_ev.get("sha"))
    repo_key = ex.target_repo_key or sub_ev.get("repo")
    if not base_sha or not _cc_attr("_valid_review_repo")(repo_key):
        return None, "invalid_review_verdict", None
    cred_refuse, fetch_no_answer = _cc_attr("_CRED_REFUSE_ERRORS"), _cc_attr("_FETCH_NO_ANSWER")
    with _cc_attr("_fetched_bare")(
        lcfg.git_cmd, url, rec_branch, commit_sha, state_dir, repo_roots, git_runner,
        acc.DEFAULT_CMD_TIMEOUT_S, push_credential=lcfg.push_credential,
    ) as (bare, _, _, run, ferr):
        if ferr in cred_refuse or ferr == fetch_no_answer:
            return None, None, ferr
        if ferr or not bare:
            return None, "invalid_review_verdict", None
        diff_sha256, _, diff_err = acc.compute_diff_sha256(
            bare, base_sha, rec_sha, runner=lambda argv, **_: run(*argv[1:])[0],
        )
        if diff_err or not diff_sha256:
            return None, None, fetch_no_answer
    pinned_diff = sub_ev.get("diff_sha256")
    if pinned_diff is not None and acc._normalize_sha256(pinned_diff) != diff_sha256:
        return None, "review_diff_hash_mismatch", None
    findings_text = "\n".join(findings).strip() if findings else ""
    verdict_val = "approve" if approved else (f"reject: {findings_text}" if findings_text else "reject")
    verdict_doc = {"repo": repo_key, "base": base_sha, "tip": rec_sha, "diff_sha256": diff_sha256, "verdict": verdict_val}
    clean_v, v_err, _ = acc._validate_strict_verdict(verdict_doc, expected_binding=(repo_key, base_sha, rec_sha))
    if clean_v is None or v_err is not None:
        return None, "invalid_review_verdict", None
    raw_json = (_cc_attr("json").dumps(verdict_doc, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    os_mod, pathlib_mod = _cc_attr("os"), _cc_attr("pathlib")
    try:
        vpath = el.verdict_path_for(state_dir, ex.task_id, ex.node_id, ex.attempt_id)
        if (
            acc._validate_verdict_path(vpath, state_dir=state_dir)[2]
            or os_mod.path.islink(vpath)
            or (os_mod.path.isfile(vpath) and pathlib_mod.Path(vpath).read_bytes() != raw_json)
        ):
            return None, "review_verdict_write_failed", None
        if not os_mod.path.isfile(vpath):
            el._atomic_write_bytes(vpath, raw_json)
        return os_mod.path.relpath(vpath, state_dir), None, None
    except (OSError, ValueError, el.ExecLocalError):
        return None, "review_verdict_write_failed", None


def _cursor_review_head(state_dir, ex, submit, *, head=None, seen_at=None) -> Tuple[Optional[str], Optional[str]]:
    """Read the pinned head, or save the first on-time observation under the caller's ledger lock."""
    try:
        path = _cc_attr("pathlib").Path(_cc_attr("_meta_path")(state_dir, ex.task_id, ex.node_id, ex.attempt_id))
        meta = _cc_attr("policy").read_config_object(path, allow_checkout=True)
        binding = ("review_nonce", "receipt_sha", "review_verdict_file", "dispatched_agent_id", "expires_at")
        if any(meta.get(key) != submit.get(key) for key in binding):
            return None, "invalid_cursor_meta"
        if "review_head" in meta:
            head, seen_at = meta["review_head"], meta.get("review_head_seen_at")
        elif head is None:
            return None, None
        if (
            not _cc_attr("_valid_canonical_sha")(head) or head == submit["receipt_sha"]
            or type(seen_at) not in (int, float) or type(submit.get("timestamp")) not in (int, float)
            or not submit["timestamp"] <= seen_at <= submit["expires_at"]
        ):
            return None, "invalid_cursor_meta"
        if "review_head" not in meta:
            meta.update(review_head=head, review_head_seen_at=seen_at)
            _cc_attr("remote_adapter")._write_json(path, meta)
        return head, None
    except (OSError, ValueError):
        return None, "invalid_cursor_meta"


def collect_cursor_cloud_review(
    dispatch_result: Any, *, ledger: _ledger.Ledger, timeout_s: Optional[float] = None,
    poll_s: Optional[float] = None, placement: Optional[str] = None, config_dir=None, git_runner=None,
    now=None, sleep_fn: Optional[Callable[[float], None]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None, reported_agent_id: Optional[str] = None,
) -> CloudReviewCollectResult:
    """Collect a cloud review verdict from the recorded branch via shared poll/fetch plumbing and cat-file."""
    if isinstance(dispatch_result, _cc_attr("CloudReviewDispatchResult")):
        ex, caller_br = dispatch_result.execution, dispatch_result.review_branch
        aid = dispatch_result.dispatched_agent_id or (dispatch_result.execution.dispatch_id if dispatch_result.execution else None)
        tid = dispatch_result.task_id
        st_ok = dispatch_result.status == "submitted" and dispatch_result.submitted is True and dispatch_result.execution is not None
    elif isinstance(dispatch_result, _cc_attr("exec_local").ExecutionResult):
        ex, caller_br, aid, tid = dispatch_result, dispatch_result.branch, dispatch_result.dispatch_id, dispatch_result.task_id
        st_ok = dispatch_result.status == "submitted" and dispatch_result.submitted is True
    else:
        return _cc_attr("CloudReviewCollectResult")("refused", False, None, "invalid_collect_args")
    refuse = lambda r, d=None: _cc_attr("CloudReviewCollectResult")("refused", False, None, r, d, aid, tid, caller_br)
    if ex is None or not st_ok: return refuse("not_submitted")
    if ex.node_type != "review": return refuse("invalid_review_node_type")
    time_mod = _cc_attr("time")
    slp, mono = (time_mod.sleep if sleep_fn is None else sleep_fn), (time_mod.monotonic if monotonic_fn is None else monotonic_fn)
    prep, err = _cc_attr("_prepare_collect")(
        ex, ledger=ledger, timeout_s=timeout_s, poll_s=poll_s, placement=placement, config_dir=config_dir,
        now=now, branch_override=caller_br, aid_override=aid, status_ok=st_ok, require_submit=True,
    )
    if err or prep is None: return refuse(err or "invalid_collect_args")
    sub_ev, cfg, lcfg, state_dir, url, repo_roots, ts, eff_pl, submit_ts, aid, tid, caller_br, status_aid = prep
    claude = eff_pl == "claude_cloud"
    rec_branch, rec_nonce, rec_sha, rec_aid = sub_ev.get("branch"), sub_ev.get("review_nonce"), sub_ev.get("receipt_sha"), sub_ev.get("dispatched_agent_id")
    rec_vf = sub_ev.get("review_verdict_file") or _cc_attr("DEFAULT_REVIEW_VERDICT_FILE")
    raw_exp = sub_ev.get("expires_at")
    rec_exp = float(raw_exp) if (type(raw_exp) in (int, float) and _cc_attr("math").isfinite(raw_exp) and raw_exp >= 0) else None
    valid_agent_id = _cc_attr("_valid_agent_id")
    if (
        not _cc_attr("_valid_review_nonce")(rec_nonce) or not _cc_attr("_valid_canonical_sha")(rec_sha)
        or not valid_agent_id(rec_aid) or rec_aid != sub_ev.get("sample_ref") or rec_aid != aid
        or not _cc_attr("_valid_verdict_filename")(rec_vf)
    ):
        return refuse("invalid_review_dispatch_record")
    try:
        expected_br = _cc_attr("review_branch_name")(ex.node_id, rec_nonce, eff_pl)
    except ValueError:
        return refuse("invalid_review_dispatch_record")
    if rec_branch != expected_br: return refuse("invalid_review_dispatch_record")
    if caller_br != rec_branch: return refuse("review_branch_mismatch", "wrong_branch")
    start_m = mono()
    closed = {
        "branch": rec_branch, "review_nonce": rec_nonce, "receipt_sha": rec_sha,
        "dispatched_agent_id": rec_aid, "review_verdict_file": rec_vf,
    }

    def _record(
        rec_ts_val: float, outcome: str, approved: bool, out_v: str, reason: str, exit_code: int, ev_st: str,
        detail: Optional[str] = None, out_commit: Optional[str] = None, out_findings: Optional[list] = None,
        report_path: Optional[str] = None,
    ) -> CloudReviewCollectResult:
        ev_kw: Dict[str, Any] = dict(
            state=ev_st, status=ev_st, reason=reason, exit_code=exit_code, review_verdict=out_v, **closed,
            **({"commit": out_commit} if out_commit is not None else {}),
            **({"review_findings": out_findings} if out_findings else {}),
            **({"report_path": report_path} if report_path is not None else {}),
        )
        if (re_err := _cc_attr("_record_collect_receipt")(ledger, ex, eff_pl, submit_ts, rec_ts_val, start_m, mono, ev_kw, sub_ev=sub_ev)):
            return refuse(re_err)
        return _cc_attr("CloudReviewCollectResult")(
            outcome, approved, out_v, reason, detail, aid, tid, rec_branch, out_commit, exit_code,
            (tuple(out_findings) if out_findings else None), True, report_path,
        )

    commit_sha, review_head = None, _cc_attr("_cursor_review_head")
    if not claude and rec_exp is not None:
        commit_sha, err = review_head(state_dir, ex, sub_ev)
        if err: return refuse(err)
    if rec_exp is None or (ts > rec_exp and commit_sha is None):
        return _record((ts if now is not None else time_mod.time()), "late", False, "late", "review_verdict_late", 1, "failed")
    if reported_agent_id is not None and (not valid_agent_id(reported_agent_id) or not _cc_attr("secrets").compare_digest(reported_agent_id, rec_aid)):
        bad_reason = _cc_attr("_claude_review_unparseable_reason")("agent_mismatch") if claude else "review_unparseable"
        return _record((ts if now is not None else time_mod.time()), "unparseable", False, "unparseable", bad_reason, 1, "failed", "agent_mismatch")
    rec_ts = ts
    if commit_sha is None:
        wait = float(cfg["wait_timeout_s"] if timeout_s is None else timeout_s)
        if not claude and timeout_s is None:
            wait = min(wait, rec_exp - ts)
        commit_sha, poll_err = _cc_attr("_poll_until_stable")(
            lcfg.git_cmd, url, rec_branch, git_runner, wait, float(cfg["poll_s"] if poll_s is None else poll_s),
            repo_roots, mono, slp, push_credential=lcfg.push_credential, start_sha=None if claude else rec_sha,
            status_fn=None if claude else _cc_attr("_cursor_status_fn")(
                cfg, status_aid, config_dir=config_dir, repo_roots=repo_roots, state_dir=state_dir,
            ),
        )
        if poll_err: return refuse(poll_err)
        rec_ts = (ts + max(0.0, mono() - start_m)) if now is not None else time_mod.time()
        late = rec_ts > rec_exp and (claude or commit_sha is not None)
        if late:
            commit_sha = None
        # Another collector may have seen a stable Cursor head while this one was polling.
        with ledger.exclusive_lock():
            if not claude:
                commit_sha, err = review_head(state_dir, ex, sub_ev, head=commit_sha, seen_at=rec_ts)
                if err: return refuse(err)
            if commit_sha is None:
                if late:
                    return _record(rec_ts, "late", False, "late", "review_verdict_late", 1, "failed")
                return _record(rec_ts, "missing", False, "missing", "review_verdict_missing", 124, "failed")
    cred_refuse, fetch_no_answer = _cc_attr("_CRED_REFUSE_ERRORS"), _cc_attr("_FETCH_NO_ANSWER")
    raw_bytes, udetail, cred_err = _cc_attr("_verify_and_read_review_verdict")(
        lcfg.git_cmd, url, rec_branch, commit_sha, rec_sha, rec_vf, state_dir, repo_roots, git_runner,
        _cc_attr("accept").DEFAULT_CMD_TIMEOUT_S, push_credential=lcfg.push_credential, cursor_review=not claude,
    )
    if udetail == "stale_or_wrong_tip" and rec_ts > rec_exp:
        return _record(rec_ts, "late", False, "late", "review_verdict_late", 1, "failed")
    if cred_err in cred_refuse: return refuse(cred_err)
    # The pushed verdict is still there: write no row, so that the next collect reads it again.
    if udetail == "fetch_failed" and not claude: return refuse(fetch_no_answer)
    verdict, findings = (None, None)
    if udetail is None and raw_bytes is not None:
        verdict, findings, udetail = _cc_attr("parse_cloud_review_verdict")(raw_bytes, expected_nonce=rec_nonce, expected_sha=rec_sha)
    if udetail is not None or verdict not in ("approve", "reject"):
        eff_detail = udetail or "bad_first_line"
        bad_reason = _cc_attr("_claude_review_unparseable_reason")(eff_detail) if claude else "review_unparseable"
        return _record(rec_ts, "unparseable", False, "unparseable", bad_reason, 1, "failed", eff_detail)
    approved = verdict == "approve"
    rel_report_path, mat_err, mat_read_err = _cc_attr("_materialize_claude_review_verdict")(
        ledger=ledger, ex=ex, sub_ev=sub_ev, lcfg=lcfg, url=url,
        rec_branch=rec_branch, commit_sha=commit_sha, rec_sha=rec_sha,
        state_dir=state_dir, repo_roots=repo_roots, git_runner=git_runner,
        approved=approved, findings=findings,
    )
    if mat_read_err in cred_refuse or (mat_read_err == fetch_no_answer and not claude):
        return refuse(mat_read_err)
    if mat_err or rel_report_path is None:
        bad_reason = mat_err or "invalid_review_verdict"
        if bad_reason == "invalid_review_verdict" and not claude:
            bad_reason = "review_unparseable"
        return _record(rec_ts, "unparseable", False, "unparseable", bad_reason, 1, "failed", mat_err or "invalid_review_verdict")
    return _record(
        rec_ts, verdict, approved, verdict, ("review_approved" if approved else "review_rejected"),
        0, "completed", None, commit_sha, findings, rel_report_path,
    )


_REEXPORT_NAMES: Tuple[str, ...] = (
    "REVIEW_NONCE_BYTES", "DEFAULT_REVIEW_VERDICT_FILE", "REVIEW_VERDICT_MAX_BYTES",
    "REVIEW_BRANCH_HASH_HEX", "REVIEW_BRANCH_SLUG_MAX", "REVIEW_BRANCH_MAX_LEN",
    "_REVIEW_NODE_SLUG_RE", "_REVIEW_FIRST_LINE_RE", "_IPV4_OCTET",
    "_FINDING_PRIVATE_IPV4_RE", "_FINDING_ROOT_HOME_RE", "_FINDING_MAIL_RE",
    "_FINDING_SHAPE_PATTERNS", "_FINDING_IPV6_RE", "_FINDING_SCRUB_PATTERNS",
    "_has_bad_prompt_chars", "_CLOUD_REVIEW_GOAL_REJECT_SENTENCE",
    "review_environments", "_valid_review_nonce", "_valid_canonical_sha",
    "_valid_review_repo", "_valid_review_base", "_valid_review_branch_arg",
    "generate_review_nonce", "_valid_verdict_filename", "review_branch_name",
    "compose_cloud_review_prompt", "_validate_review_dispatch_spec", "_load_review_goal_block",
    "_prepare_review_dispatch_branch", "_compose_review_dispatch_prompt",
    "_review_submit_extra", "_review_meta_document",
    "_scrub_finding_shapes_uncut", "_scrub_finding_shapes", "parse_cloud_review_verdict",
    "CloudReviewDispatchResult", "CloudReviewCollectResult",
    "_review_agent_ended", "_poll_until_stable", "execute_cursor_cloud_review",
    "_read_git_blob_bytes", "_verify_and_read_review_verdict", "_claude_review_unparseable_reason",
    "_materialize_claude_review_verdict", "_cursor_review_head", "collect_cursor_cloud_review",
)

_MODULE_ATTR_NAMES: Tuple[str, ...] = (
    "contextlib", "hashlib", "json", "math", "os", "pathlib", "re", "secrets", "subprocess", "threading", "time",
    "accept", "accept_policy", "exec_local", "_ledger", "policy", "remote_adapter", "remote_dispatch",
)

_ORIGINALS.update({name: globals()[name] for name in (*_REEXPORT_NAMES, *_MODULE_ATTR_NAMES)})
