"""VM patch/commit precheck, staging, export/push, and accept helpers (Python 3.9+ stdlib only)."""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import fnmatch
import io
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .accept_core import _redact_error_text
from .schema import unique_object
from .vm_breaker import VM_PLANE

_PROTECTED_BRANCHES = frozenset({"main", "master", "head", "fetch_head", "orig_head", "merge_head"})
_FORBIDDEN_BRANCH_PREFIXES = ("origin/", "refs/", "remotes/", "tags/")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_EMBEDDED_CRED_URL_RE = re.compile(r"://[^/\s@]+@")

_SH_PORTABILITY_CHECKS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("readlink -f", re.compile(r"\breadlink\s+-f\b")),
    ("date -d", re.compile(r"\bdate\s+-d\b")),
    ("grep -P", re.compile(r"\bgrep\s+-[A-Za-z]*P\b")),
    ("find -printf", re.compile(r"\bfind\b.*-printf\b")),
    ("mapfile", re.compile(r"(?:^|[;&|]\s*)mapfile\b")),
    ("declare -A", re.compile(r"\bdeclare\s+-[A-Za-z]*A\b")),
    ("${var,,}", re.compile(r"\$\{[^}]*,,[^}]*\}")),
    ("&>>", re.compile(r"&>>")),
)
_SH_SED_I_RE = re.compile(r"\bsed\s+-i(?![.\w]|(?:\s+['\"]\s*['\"]))")
_SH_UNPROTECTED_ARR_RE = re.compile(r'"\$\{[A-Za-z_][A-Za-z0-9_]*\[@\]\}"')
_SH_PROTECTED_ARR_RE = re.compile(r'\$\{[A-Za-z_][A-Za-z0-9_]*\[@\]\+')

VM_ACCEPT_DETAIL_MAX = 256
_VM_ACCEPT_DETAIL_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_DEFAULT_MAX_OUTPUT_LIMIT = 1048576
_DEFAULT_NOW_FN = time.time
_MISSING = object()


def _vm_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve a symbol through ``workro.vm_adapter`` when loaded so monkeypatches apply."""
    adapter_mod = sys.modules.get(f"{__package__}.vm_adapter" if __package__ else "workro.vm_adapter")
    if default is _MISSING:
        default = globals().get(name, _MISSING)
    if adapter_mod is not None:
        val = getattr(adapter_mod, name, _MISSING)
        if val is not _MISSING:
            orig = _LOCAL_DEFAULTS.get(name, _MISSING)
            if orig is not _MISSING and val is orig and default is not orig:
                return default
            return val
    if default is _MISSING:
        from . import vm_adapter as adapter_mod
        return getattr(adapter_mod, name)
    return default


@dataclass(frozen=True)
class VMPrecheckResult:
    ok: bool
    reason: str = "ok"
    details: Tuple[str, ...] = ()
    changed_files: Tuple[str, ...] = ()
    smokes_skipped: bool = False


@dataclass(frozen=True)
class VMDeliveryResult:
    ok: bool
    branch: str
    sha: Optional[str] = None
    reason: str = "ok"
    precheck: Optional[VMPrecheckResult] = None


class _VMSigtermInterrupt(BaseException):
    """Scoped BaseException raised by VMWriterAdapter's SIGTERM handler."""


def _validate_branch_out(branch: Any) -> Optional[str]:
    if type(branch) is not str or not branch or not _vm_attr("_BRANCH_RE").fullmatch(branch):
        return "invalid_branch_out"
    if branch.startswith(("-", "/")) or branch.endswith(("/", ".")):
        return "invalid_branch_out"
    if ".." in branch or "//" in branch or "@{" in branch or branch.endswith(".lock"):
        return "invalid_branch_out"
    segs = branch.split("/")
    if any(not s or s.startswith(".") or s.endswith(".lock") for s in segs):
        return "invalid_branch_out"
    low = branch.lower()
    if low in _vm_attr("_PROTECTED_BRANCHES"):
        return "protected_branch_forbidden"
    if low.startswith(_vm_attr("_FORBIDDEN_BRANCH_PREFIXES")):
        return "invalid_branch_out"
    return None


def _validate_push_url(url: Any) -> Optional[str]:
    if type(url) is not str or not url or url != url.strip() or "\x00" in url:
        return "invalid_push_url"
    if url.startswith("-") or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in url):
        return "invalid_push_url"
    if _vm_attr("_EMBEDDED_CRED_URL_RE").search(url):
        return "push_url_embedded_credentials"
    return None


def _isolated_git_env(home_dir: str) -> Dict[str, str]:
    os_mod = _vm_attr("os")
    return {
        "PATH": os_mod.environ.get("PATH") or os_mod.defpath,
        "HOME": home_dir,
        "TMPDIR": home_dir,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os_mod.devnull,
        "GIT_AUTHOR_NAME": "Workro VM Writer",
        "GIT_AUTHOR_EMAIL": "workro-vm-writer.invalid",
        "GIT_COMMITTER_NAME": "Workro VM Writer",
        "GIT_COMMITTER_EMAIL": "workro-vm-writer.invalid",
    }


def _run_git(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Dict[str, str],
    timeout: float,
    max_stdout_bytes: int = _DEFAULT_MAX_OUTPUT_LIMIT,
) -> Tuple[Optional[int], bytes, bytes, Optional[str]]:
    return _vm_attr("_run_proc_capped")(
        list(argv),
        timeout,
        env,
        max_stdout_bytes,
        capture_stderr=True,
        cwd=cwd,
    )


def _path_matches_owned(path: str, owned_files: Sequence[str]) -> bool:
    fnmatch_mod = _vm_attr("fnmatch")
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    for pat in owned_files:
        if type(pat) is not str or not pat.strip():
            continue
        p = pat.strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if norm == p:
            return True
        if p.endswith("/") and (norm == p.rstrip("/") or norm.startswith(p)):
            return True
        if p.endswith("/**"):
            pref = p[:-3].rstrip("/")
            if norm == pref or norm.startswith(pref + "/"):
                return True
        if fnmatch_mod.fnmatchcase(norm, p):
            return True
    return False


def _check_shell_portability_lines(rel_path: str, text: str) -> List[str]:
    """Check macOS/bash3.2 traps while avoiding false positives on indented comments and flags."""
    re_mod = _vm_attr("re")
    portability_checks = _vm_attr("_SH_PORTABILITY_CHECKS")
    sed_i_re = _vm_attr("_SH_SED_I_RE")
    unprotected_arr_re = _vm_attr("_SH_UNPROTECTED_ARR_RE")
    protected_arr_re = _vm_attr("_SH_PROTECTED_ARR_RE")
    issues: List[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if "guard-patterns:allow=" in raw_line:
            continue
        for label, pat in portability_checks:
            if pat.search(raw_line):
                issues.append(f"{rel_path}:{lineno}: {label}")
        if re_mod.search(r"\bstat\s+-c\b", raw_line) and not re_mod.search(r"\bstat\s+-f\b", raw_line):
            issues.append(f"{rel_path}:{lineno}: stat -c without stat -f")
        if sed_i_re.search(raw_line):
            issues.append(f"{rel_path}:{lineno}: sed -i without backup suffix")
        if unprotected_arr_re.search(raw_line) and not protected_arr_re.search(raw_line):
            issues.append(f"{rel_path}:{lineno}: unprotected array expansion")
    return issues


def _precheck_commit_in_repo(
    repo_dir: str,
    *,
    base_sha: str,
    head_sha: str,
    owned_files: Optional[Sequence[str]],
    env: Dict[str, str],
    timeout: float,
    git_cmd: str,
) -> VMPrecheckResult:
    time_mod = _vm_attr("time")
    os_mod = _vm_attr("os")
    path_cls = _vm_attr("Path")
    tempfile_mod = _vm_attr("tempfile")
    run_git = _vm_attr("_run_git")
    run_proc_capped = _vm_attr("_run_proc_capped")
    precheck_cls = _vm_attr("VMPrecheckResult")
    path_matches = _vm_attr("_path_matches_owned")
    redact_err = _vm_attr("_redact_error_text")
    check_sh = _vm_attr("_check_shell_portability_lines")
    deadline = time_mod.monotonic() + float(timeout)

    def _rem() -> float:
        return max(0.05, deadline - time_mod.monotonic())

    rc, _, _, err = run_git(
        [git_cmd, "-C", repo_dir, "merge-base", "--is-ancestor", base_sha, head_sha],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0:
        return precheck_cls(False, "head_not_descendant", (err or "base_sha is not ancestor of head_sha",))

    rc, raw_status, _, err = run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "--name-status", "-z", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_status is None:
        return precheck_cls(False, "diff_failed", (err or "git diff --name-status failed",))

    tokens = raw_status.decode("utf-8", errors="strict").split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if not tokens or len(tokens) % 2 != 0:
        return precheck_cls(False, "empty_patch", ("patch contains no changed files",))

    changed: List[Tuple[str, str]] = []
    for idx in range(0, len(tokens), 2):
        status_tok, rel = tokens[idx], tokens[idx + 1]
        if not rel or rel.startswith(("/", '"')) or "\\" in rel or ".." in path_cls(rel).parts:
            return precheck_cls(False, "invalid_path", (f"unsafe path: {rel}",))
        if ".git" in path_cls(rel).parts:
            return precheck_cls(False, "forbidden_git_path", (f"forbidden path: {rel}",))
        changed.append((status_tok, rel))

    changed_paths = tuple(rel for _, rel in changed)
    if owned_files is not None:
        oos = tuple(rel for rel in changed_paths if not path_matches(rel, owned_files))
        if oos:
            return precheck_cls(False, "out_of_scope", oos, changed_paths)

    rc, raw_modes, _, err = run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "--raw", "-z", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_modes is None:
        return precheck_cls(False, "diff_failed", (err or "git diff --raw failed",), changed_paths)
    allowed_modes = frozenset({"000000", "100644", "100755"})
    mode_toks = raw_modes.decode("utf-8", errors="strict").split("\x00")
    if mode_toks and mode_toks[-1] == "":
        mode_toks.pop()
    for idx in range(0, len(mode_toks) - 1, 2):
        meta = mode_toks[idx].lstrip(":").split()
        if len(meta) >= 2 and (meta[0] not in allowed_modes or meta[1] not in allowed_modes):
            return precheck_cls(False, "forbidden_file_mode", (f"disallowed git mode for {mode_toks[idx + 1]}",), changed_paths)

    rc, raw_diff, _, err = run_git(
        [git_cmd, "-C", repo_dir, "-c", "core.quotepath=off", "diff", "-U0", "--no-renames", f"{base_sha}..{head_sha}"],
        cwd=repo_dir, env=env, timeout=_rem(),
    )
    if err or rc != 0 or raw_diff is None:
        return precheck_cls(False, "diff_failed", (err or "git diff failed",), changed_paths)

    has_left_marker = False
    has_right_marker = False
    # Scan the diff as bytes: patch content is never decoded as text.
    for line in raw_diff.splitlines():
        if line.startswith(b"+++ "):
            continue
        if line.startswith(b"+"):
            body = line[1:]
            if body.startswith(b"<<<<<<<"):
                has_left_marker = True
            elif body.startswith(b">>>>>>>"):
                has_right_marker = True
    if has_left_marker or has_right_marker:
        return precheck_cls(False, "conflict_markers", ("unresolved merge conflict markers in added lines",), changed_paths)

    details: List[str] = []
    for status_tok, rel in changed:
        if status_tok.startswith("D"):
            continue
        if not (rel.endswith(".py") or rel.endswith(".sh")):
            continue
        rc, blob, _, err = run_git(
            [git_cmd, "-C", repo_dir, "show", f"{head_sha}:{rel}"],
            cwd=repo_dir, env=env, timeout=_rem(),
        )
        if err or rc != 0 or blob is None:
            return precheck_cls(False, "read_blob_failed", (f"cannot read {rel}",), changed_paths)
        if rel.endswith(".py"):
            try:
                compile(blob.decode("utf-8", errors="strict"), rel, "exec")
            except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
                details.append(redact_err(f"py_compile {rel}: {exc}"))
        elif rel.endswith(".sh"):
            with tempfile_mod.NamedTemporaryFile(mode="wb", suffix=".sh", delete=False) as tf:
                tf.write(blob)
                tmp_sh = tf.name
            try:
                src_rc, _, src_err, s_fail = run_proc_capped(
                    ["/bin/bash", "-n", tmp_sh], _rem(), env, 4096, capture_stderr=True
                )
            finally:
                try:
                    os_mod.unlink(tmp_sh)
                except OSError:
                    pass
            if s_fail or src_rc != 0:
                msg = src_err.decode("utf-8", errors="replace").strip().splitlines()[:1]
                details.append(redact_err(f"bash -n {rel}: {msg[0] if msg else (s_fail or src_rc)}"))
            else:
                details.extend(check_sh(rel, blob.decode("utf-8", errors="replace")))

    if details:
        return precheck_cls(
            False, "static_check_failed", tuple(redact_err(d) for d in details), changed_paths
        )

    # Legacy T06 fix: clean patches touching normal source files with no matching
    # legacy smoke-*.sh scripts MUST pass rather than failing with "no smoke selected".
    return precheck_cls(True, "ok", (), changed_paths, smokes_skipped=True)


def _stage_base_repo(
    stage: str, home: str, base_repo: str, base_sha: str, env: Dict[str, str], rem_fn: Callable[[], float], git_cmd: str,
    *, preserve_bytes: bool = False,
) -> Optional[str]:
    os_mod = _vm_attr("os")
    path_cls = _vm_attr("Path")
    run_git = _vm_attr("_run_git")
    redact_err = _vm_attr("_redact_error_text")
    if preserve_bytes:
        # Match the VM's index from the initial checkout through git apply, even
        # if the base or the returned patch contains its own .gitattributes.
        info = path_cls(stage, ".git", "info")
        info.mkdir(parents=True)
        (info / "attributes").write_text("* !diff !text !eol !crlf !ident !filter !working-tree-encoding\n", encoding="ascii")
    for cmd in (
        [git_cmd, "-c", f"core.hooksPath={os_mod.devnull}", "init", "-q", stage],
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os_mod.devnull}", "-c", "protocol.ext.allow=never",
         "fetch", "--no-tags", base_repo, base_sha],
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os_mod.devnull}", "checkout", "-q", "--detach", base_sha],
    ):
        rc, _, _, err = run_git(cmd, cwd=home, env=env, timeout=rem_fn())
        if err or rc != 0:
            return redact_err(err) if err else f"git setup failed: {cmd[-1]}"
    return None


def decode_patch_b64(value: Any) -> Optional[bytes]:
    """Strictly decode a canonical base64 patch string; None when invalid.

    Only the standard alphabet with correct padding is accepted (no whitespace,
    no newlines, no non-zero trailing bits), so one string maps to one byte string.
    """
    if type(value) is not str:
        return None
    b64_mod = _vm_attr("base64")
    binascii_mod = _vm_attr("binascii")
    try:
        raw = value.encode("ascii")
        decoded = b64_mod.b64decode(raw, validate=True)
    except (UnicodeEncodeError, binascii_mod.Error, ValueError):
        return None
    if b64_mod.b64encode(decoded) != raw:
        return None
    return decoded


def _apply_patch_to_stage(
    stage: str, tmp: str, patch: Union[str, bytes], commit_message: str,
    home: str, env: Dict[str, str], rem_fn: Callable[[], float], git_cmd: str,
) -> Tuple[Optional[str], Optional[str], str]:
    os_mod = _vm_attr("os")
    run_git = _vm_attr("_run_git")
    redact_err = _vm_attr("_redact_error_text")
    hex40_re = _vm_attr("_HEX40_RE")
    pfile = os_mod.path.join(tmp, "candidate.patch")
    if type(patch) is bytes:
        # Binary patch: the exact bytes git produced are written and applied as-is.
        if not patch.strip():
            return None, "empty_patch", "patch is empty"
        with open(pfile, "wb") as bfh:
            bfh.write(patch)
    else:
        if type(patch) is not str or not patch.strip():
            return None, "empty_patch", "patch_text is empty"
        with open(pfile, "w", encoding="utf-8") as fh:
            fh.write(patch)
    for apply_flag in ("--check", "--index"):
        rc, _, stderr_b, err = run_git(
            [git_cmd, "-C", stage, "apply", apply_flag, pfile],
            cwd=home, env=env, timeout=rem_fn(),
        )
        if err or rc != 0:
            msg = stderr_b.decode("utf-8", errors="replace").strip() if stderr_b else (err or "git apply failed")
            return None, "patch_apply_failed", redact_err(msg)
    rc, _, _, err = run_git(
        [git_cmd, "-C", stage, "-c", f"core.hooksPath={os_mod.devnull}", "commit", "-q", "-m", commit_message],
        cwd=home, env=env, timeout=rem_fn(),
    )
    if err or rc != 0:
        return None, "empty_patch", redact_err(err) if err else "patch produced no staged changes"
    rc, rev_b, _, err = run_git(
        [git_cmd, "-C", stage, "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=home, env=env, timeout=rem_fn(),
    )
    new_head = (rev_b or b"").decode("utf-8", errors="replace").strip()
    if err or rc != 0 or not hex40_re.fullmatch(new_head):
        return None, "staging_failed", "failed to resolve applied commit SHA"
    return new_head, None, ""


def precheck_vm_patch(
    repo_dir: Union[str, Path],
    *,
    base_sha: str,
    head_sha: Optional[str] = None,
    patch_text: Optional[str] = None,
    owned_files: Optional[Sequence[str]] = None,
    timeout: float = 30.0,
    git_cmd: str = "git",
    patch_bytes: Optional[bytes] = None,
) -> VMPrecheckResult:
    """Validate a VM commit or patch against base_sha without legacy T06 false failures.

    patch_bytes carries the exact bytes git produced (for example a decoded
    patch_b64 export); they are applied without any text decoding.
    """
    os_mod = _vm_attr("os")
    time_mod = _vm_attr("time")
    tempfile_mod = _vm_attr("tempfile")
    precheck_cls = _vm_attr("VMPrecheckResult")
    hex40_re = _vm_attr("_HEX40_RE")
    if not _vm_attr("_valid_timeout")(timeout):
        raise ValueError("timeout must be a finite number in (0, 3600]")
    if type(base_sha) is not str or not hex40_re.fullmatch(base_sha):
        return precheck_cls(False, "invalid_base_sha", ("base_sha must be a 40-hex commit SHA",))
    repo_path = os_mod.fspath(repo_dir)
    if not os_mod.path.isdir(repo_path):
        return precheck_cls(False, "invalid_repo", ("repo_dir is missing",))
    if patch_bytes is None and (head_sha is None) == (patch_text is None):
        reason = "missing_precheck_input" if head_sha is None else "ambiguous_precheck_input"
        return precheck_cls(False, reason, ("provide exactly one of head_sha or patch_text",))
    if patch_bytes is not None:
        if head_sha is not None or patch_text is not None:
            return precheck_cls(False, "ambiguous_precheck_input",
                                ("provide exactly one of head_sha, patch_text or patch_bytes",))
        if type(patch_bytes) is not bytes:
            return precheck_cls(False, "patch_apply_failed", ("patch_bytes must be bytes",))

    with tempfile_mod.TemporaryDirectory(prefix="workro-vm-precheck-") as tmp:
        home = os_mod.path.join(tmp, "home")
        os_mod.makedirs(home, mode=0o700)
        env = _vm_attr("_isolated_git_env")(home)
        if head_sha is not None:
            if type(head_sha) is not str or not hex40_re.fullmatch(head_sha):
                return precheck_cls(False, "invalid_head_sha", ("head_sha must be a 40-hex commit SHA",))
            return _vm_attr("_precheck_commit_in_repo")(
                repo_path, base_sha=base_sha, head_sha=head_sha,
                owned_files=owned_files, env=env, timeout=timeout, git_cmd=git_cmd,
            )

        stage = os_mod.path.join(tmp, "stage")
        os_mod.makedirs(stage, mode=0o700)
        deadline = time_mod.monotonic() + float(timeout)
        rem_fn = lambda: max(0.05, deadline - time_mod.monotonic())
        setup_err = _vm_attr("_stage_base_repo")(stage, home, repo_path, base_sha, env, rem_fn, git_cmd)
        if setup_err:
            return precheck_cls(False, "staging_failed", (setup_err,))
        patch_in: Union[str, bytes, None] = patch_bytes if patch_bytes is not None else patch_text
        assert patch_in is not None
        new_head, perr, pdetail = _vm_attr("_apply_patch_to_stage")(
            stage, tmp, patch_in, "vm precheck snapshot", home, env, rem_fn, git_cmd,
        )
        if perr or not new_head:
            return precheck_cls(False, perr or "staging_failed", (pdetail,))
        return _vm_attr("_precheck_commit_in_repo")(
            stage, base_sha=base_sha, head_sha=new_head,
            owned_files=owned_files, env=env, timeout=rem_fn(), git_cmd=git_cmd,
        )


def _prepare_writer_stage(directory: str, repo: str, base: str, timeout: float, git_cmd: str) -> Optional[str]:
    """Keep the stage alive in the parent so timeout cleanup also covers a killed entry."""
    os_mod = _vm_attr("os")
    time_mod = _vm_attr("time")
    home = os_mod.path.join(directory, "home")
    stage = os_mod.path.join(directory, "stage")
    os_mod.mkdir(home, 0o700)
    os_mod.mkdir(stage, 0o700)
    deadline = time_mod.monotonic() + timeout
    error = _vm_attr("_stage_base_repo")(
        stage, home, repo, base, _vm_attr("_isolated_git_env")(home),
        lambda: max(0.05, deadline - time_mod.monotonic()), git_cmd, preserve_bytes=True,
    )
    return None if error else stage


def export_and_push_vm_commit(
    *,
    base_repo: Union[str, Path],
    base_sha: str,
    branch_out: str,
    push_url: str,
    bundle_path: Optional[Union[str, Path]] = None,
    patch_text: Optional[str] = None,
    commit_message: str = "workro: vm writer commit",
    owned_files: Optional[Sequence[str]] = None,
    timeout: float = 60.0,
    git_cmd: str = "git",
    push_credential=None,
    credential_repo_roots: Sequence[str] = (),
    patch_b64: Optional[str] = None,
    scanned_tree: Optional[Tuple[str, str]] = None,
) -> VMDeliveryResult:
    """Export a VM commit (from git bundle or patch), run precheck, and push to branch_out.

    A gateway run supplies only its private stage and scanned Git tree ID. Other
    callers supply exactly one of bundle_path, patch_text or patch_b64. patch_b64 is the
    base64 of the exact bytes git produced; it is decoded strictly (invalid base64 is a
    patch error) and the bytes are applied without any text decoding.
    """
    os_mod = _vm_attr("os")
    stat_mod = _vm_attr("stat")
    time_mod = _vm_attr("time")
    tempfile_mod = _vm_attr("tempfile")
    delivery_cls = _vm_attr("VMDeliveryResult")
    hex40_re = _vm_attr("_HEX40_RE")
    accept_sha_fn = _vm_attr("vm_accept_sha")
    run_git = _vm_attr("_run_git")

    if not _vm_attr("_valid_timeout")(timeout):
        raise ValueError("timeout must be a finite number in (0, 3600]")
    if type(base_sha) is not str or not hex40_re.fullmatch(base_sha):
        return delivery_cls(False, str(branch_out), reason="invalid_base_sha")
    br_err = _vm_attr("_validate_branch_out")(branch_out)
    if br_err is not None:
        return delivery_cls(False, str(branch_out), reason=br_err)
    url_err = _vm_attr("_validate_push_url")(push_url)
    if url_err is not None:
        return delivery_cls(False, branch_out, reason=url_err)
    base_path = os_mod.fspath(base_repo)
    if not os_mod.path.isdir(base_path):
        return delivery_cls(False, branch_out, reason="invalid_base_repo")
    if scanned_tree is not None:
        if any(value is not None for value in (bundle_path, patch_text, patch_b64)):
            return delivery_cls(False, branch_out, reason="ambiguous_vm_export_artifact")
        if not accept_sha_fn(scanned_tree[1]):
            return delivery_cls(False, branch_out, reason="vm_writer_scan_unconfirmed")
    elif patch_b64 is None:
        if (bundle_path is None) == (patch_text is None):
            return delivery_cls(False, branch_out, reason="missing_vm_export_artifact")
        patch_in: Union[str, bytes, None] = patch_text
    else:
        if bundle_path is not None or patch_text is not None:
            return delivery_cls(False, branch_out, reason="missing_vm_export_artifact")
        patch_in = _vm_attr("decode_patch_b64")(patch_b64)
        if patch_in is None:
            return delivery_cls(False, branch_out, reason="patch_apply_failed")

    deadline = time_mod.monotonic() + float(timeout)

    def _rem() -> float:
        rem = deadline - time_mod.monotonic()
        if rem <= 0:
            raise TimeoutError("deadline_exceeded")
        return rem

    try:
        with tempfile_mod.TemporaryDirectory(prefix="workro-vm-deliver-") as tmp:
            home = os_mod.path.join(tmp, "home")
            stage = scanned_tree[0] if scanned_tree else os_mod.path.join(tmp, "stage")
            os_mod.makedirs(home, mode=0o700)
            if scanned_tree is None:
                os_mod.makedirs(stage, mode=0o700)
            env = _vm_attr("_isolated_git_env")(home)
            push_env, cred_args = env, []
            if push_credential is not None:
                from . import accept

                cred, cred_err = accept.parse_push_credential(
                    push_credential, forbidden_roots=(base_path, tmp, stage, *credential_repo_roots), push_url=push_url,
                )
                if cred_err or cred is None:
                    return delivery_cls(False, branch_out, reason=cred_err or "invalid_push_credential")
                cred_env, env_err = accept._push_git_env(home, cred)
                if env_err or cred_env is None:
                    return delivery_cls(False, branch_out, reason="invalid_push_credential")
                push_env = {**env, **cred_env, "TMPDIR": home, "GIT_CEILING_DIRECTORIES": tmp}
                cred_args = ["-c", f"credential.https://{cred.host}.helper=",
                             "-c", f"credential.https://{cred.host}.helper={cred.helper}"]
            if scanned_tree is None and _vm_attr("_stage_base_repo")(stage, home, base_path, base_sha, env, _rem, git_cmd):
                return delivery_cls(False, branch_out, reason="base_fetch_failed")

            if scanned_tree is not None:
                # Reject a stale scan result, then commit that immutable tree directly.
                rc, tree, _, err = run_git(
                    [git_cmd, "-C", stage, "write-tree"], cwd=home, env=env, timeout=_rem(),
                )
                if err or rc != 0 or tree != (scanned_tree[1] + "\n").encode("ascii"):
                    return delivery_cls(False, branch_out, reason="vm_writer_scan_unconfirmed")
                rc, rev, _, err = run_git(
                    [git_cmd, "-C", stage, "commit-tree", scanned_tree[1], "-p", base_sha, "-m", commit_message],
                    cwd=home, env=env, timeout=_rem(),
                )
                head_sha = accept_sha_fn((rev or b"").decode("ascii", "replace").strip())
                if err or rc != 0 or not head_sha:
                    return delivery_cls(False, branch_out, reason="invalid_exported_commit")
            elif bundle_path is not None:
                bpath = os_mod.fspath(bundle_path)
                try:
                    bst = os_mod.lstat(bpath)
                except OSError:
                    return delivery_cls(False, branch_out, reason="invalid_bundle_path")
                if not stat_mod.S_ISREG(bst.st_mode):
                    return delivery_cls(False, branch_out, reason="invalid_bundle_path")
                rc, _, _, err = run_git([git_cmd, "-C", stage, "bundle", "verify", bpath], cwd=home, env=env, timeout=_rem())
                if err or rc != 0:
                    return delivery_cls(False, branch_out, reason="invalid_bundle")
                rc, heads_b, _, err = run_git([git_cmd, "-C", stage, "bundle", "list-heads", bpath], cwd=home, env=env, timeout=_rem())
                head_lines = [ln.strip() for ln in (heads_b or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
                if err or rc != 0 or not head_lines or len(head_lines[0].split()) < 2:
                    return delivery_cls(False, branch_out, reason="invalid_bundle")
                bundle_ref = head_lines[0].split()[1]
                rc, _, _, err = run_git(
                    [git_cmd, "-C", stage, "-c", f"core.hooksPath={os_mod.devnull}", "-c", "protocol.ext.allow=never",
                     "fetch", "--no-tags", bpath, f"{bundle_ref}:refs/heads/vm-export"],
                    cwd=home, env=env, timeout=_rem(),
                )
                if err or rc != 0:
                    return delivery_cls(False, branch_out, reason="bundle_fetch_failed")
                rc, rev_b, _, err = run_git([git_cmd, "-C", stage, "rev-parse", "--verify", "refs/heads/vm-export^{commit}"], cwd=home, env=env, timeout=_rem())
                head_sha = (rev_b or b"").decode("utf-8", errors="replace").strip()
                if err or rc != 0 or not hex40_re.fullmatch(head_sha):
                    return delivery_cls(False, branch_out, reason="invalid_exported_commit")
            else:
                assert patch_in is not None
                head_sha, perr, _ = _vm_attr("_apply_patch_to_stage")(
                    stage, tmp, patch_in, commit_message, home, env, _rem, git_cmd,
                )
                if perr or not head_sha:
                    return delivery_cls(False, branch_out, reason=perr or "invalid_exported_commit")

            if head_sha.lower() == base_sha.lower():
                return delivery_cls(False, branch_out, sha=head_sha, reason="empty_patch")

            precheck = _vm_attr("_precheck_commit_in_repo")(
                stage, base_sha=base_sha, head_sha=head_sha,
                owned_files=owned_files, env=env, timeout=_rem(), git_cmd=git_cmd,
            )
            if not precheck.ok:
                return delivery_cls(False, branch_out, sha=head_sha, reason=precheck.reason, precheck=precheck)

            rc, _, _, err = run_git(
                [git_cmd, "-C", stage, "-c", f"core.hooksPath={os_mod.devnull}", "-c", "protocol.ext.allow=never",
                 *cred_args, "push", "--", push_url, f"{head_sha}:refs/heads/{branch_out}"],
                cwd=home, env=push_env, timeout=_rem(),
            )
            if err or rc != 0:
                return delivery_cls(False, branch_out, sha=head_sha, reason="push_failed", precheck=precheck)
            return delivery_cls(True, branch_out, sha=head_sha, reason="ok", precheck=precheck)
    except TimeoutError:
        return delivery_cls(False, branch_out, reason="deadline_exceeded")


def _extract_vm_artifact_from_stdout(stdout: str) -> Tuple[Optional[str], Optional[str]]:
    if not stdout or not stdout.strip():
        return None, None
    json_mod = _vm_attr("json")
    unique_obj = _vm_attr("unique_object")
    try:
        doc = json_mod.loads(stdout.strip(), object_pairs_hook=unique_obj)
    except (ValueError, RecursionError):
        return None, None
    if type(doc) is not dict:
        return None, None
    bpath = doc.get("bundle_path") if type(doc.get("bundle_path")) is str else None
    ptext = doc.get("patch") if type(doc.get("patch")) is str else None
    return bpath, ptext


def _extract_vm_patch_b64_from_stdout(stdout: str) -> Tuple[Optional[str], bool]:
    """Return (patch_b64, malformed) for a writer stdout object.

    Documents without a patch_b64 key keep the existing text contract and yield
    (None, False). A document carrying both patch and patch_b64, or a patch_b64 that
    is not a string, is malformed. The string is returned undecoded; delivery decodes it.
    """
    if not stdout or not stdout.strip():
        return None, False
    json_mod = _vm_attr("json")
    unique_obj = _vm_attr("unique_object")
    try:
        doc = json_mod.loads(stdout.strip(), object_pairs_hook=unique_obj)
    except (ValueError, RecursionError):
        return None, False
    if type(doc) is not dict or "patch_b64" not in doc:
        return None, False
    value = doc["patch_b64"]
    if "patch" in doc or type(value) is not str:
        return None, True
    return value, False


def vm_accept_sha(value):
    hex40_re = _vm_attr("_HEX40_RE")
    return (value.lower() if isinstance(value, str) and hex40_re.fullmatch(value)
            and value.strip("0") else None)


def valid_vm_verify_commands(commands):
    return (isinstance(commands, list) and 1 <= len(commands) <= 16
            and all(isinstance(cmd, str) and cmd.strip() and "\x00" not in cmd and len(cmd) <= 4096 for cmd in commands))


def prepare_vm_accept(directory, repo, sha, commands):
    re_mod = _vm_attr("re")
    os_mod = _vm_attr("os")
    path_cls = _vm_attr("Path")
    json_mod = _vm_attr("json")
    tarfile_mod = _vm_attr("tarfile")
    io_mod = _vm_attr("io")
    if (not isinstance(repo, str) or not re_mod.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            or repo.split("/")[1] in (".", "..")):
        raise ValueError("invalid_vm_repo")
    if not _vm_attr("vm_accept_sha")(sha):
        raise ValueError("invalid_vm_sha")
    if not _vm_attr("valid_vm_verify_commands")(commands):
        raise ValueError("invalid_verify_commands")
    archive = path_cls(os_mod.path.realpath(directory)) / "task.tar"
    data = json_mod.dumps({"url": f"https://github.com/{repo}.git", "sha": sha.lower(), "commands": commands}).encode("utf-8")
    with tarfile_mod.open(archive, "w") as package:
        info = tarfile_mod.TarInfo("task.json")
        info.size = len(data)
        package.addfile(info, io_mod.BytesIO(data))
    return str(archive)


def _vm_accept_detail_text(value):
    """Bound a provider diagnostic to one printable line; callers still redact before persisting."""
    if not isinstance(value, str):
        return ""
    ctrl_re = _vm_attr("_VM_ACCEPT_DETAIL_CTRL_RE")
    detail_max = _vm_attr("VM_ACCEPT_DETAIL_MAX")
    return " ".join(ctrl_re.sub(" ", value).split())[:detail_max]


def run_vm_accept(lease_adapter, task_id, archive, budget, on_submit, *, image=None, breaker=None, now_fn=time.time):
    """Lease and run the fixed verification program, releasing on every exit path.

    Returns ``(run, reason, released, detail)`` where ``detail`` keeps the bounded
    lease ``reason`` and run ``error`` diagnostics when present.
    """
    vm_plane = _vm_attr("VM_PLANE")
    time_mod = _vm_attr("time")
    threading_mod = _vm_attr("threading")
    signal_mod = _vm_attr("signal")
    sigterm_exc = _vm_attr("_VMSigtermInterrupt")
    run_overhead_s = _vm_attr("DEFAULT_RUN_OVERHEAD_S")
    min_suite_s = _vm_attr("MIN_SUITE_TIMEOUT_S")
    max_suite_s = _vm_attr("MAX_SUITE_TIMEOUT_S")
    detail_text = _vm_attr("_vm_accept_detail_text")
    eff_now_fn = time_mod.time if now_fn is _DEFAULT_NOW_FN else now_fn

    if breaker is not None and not breaker.check(vm_plane, now=int(eff_now_fn())).allow_routing:
        return None, "vm_plane_breaker_open", False, {}
    max_runtime_s, runtime_err = _vm_attr("_resolve_acquire_max_runtime_s")(
        budget, margin_s=run_overhead_s, provider="instabox",
    )
    if runtime_err is not None:
        return None, runtime_err, False, {}
    deadline = time_mod.monotonic() + budget
    install_signal = threading_mod.current_thread() is threading_mod.main_thread()

    def interrupt(_sig, _frame):
        raise sigterm_exc()

    previous = signal_mod.signal(signal_mod.SIGTERM, interrupt) if install_signal else None
    lease, run, released = None, None, False
    reason = "vm_acquire_unconfirmed"
    try:
        args = ["--provider", "instabox", "--task-id", task_id]
        if max_runtime_s is not None:
            args.extend(["--max-runtime-s", str(max_runtime_s)])
        if image is not None:
            args.extend(["--image", image])
        lease = lease_adapter.acquire(args, timeout=min(lease_adapter.acquire_timeout, budget))
        if lease.status != "leased":
            raw_rc = getattr(lease, "_raw_rc", None)
            if breaker is not None and raw_rc is not None:
                breaker.record_provider_rc(raw_rc, now=int(eff_now_fn()))
            reason = lease.status if lease.status in ("denied", "cooling_down") else reason
        elif not (reason := on_submit()):
            rem = deadline - time_mod.monotonic()
            if rem >= min_suite_s:
                suite = min(max_suite_s, int(rem))
                run = lease_adapter.run(lease, ["--tarball", archive, "--vm-accept"],
                    suite_timeout=suite, run_overhead_s=min(run_overhead_s, rem - suite))
            reason = "vm_timeout" if run is None or run.timed_out else "vm_run_failed"
    except (OSError, ValueError, sigterm_exc):
        if lease is not None and lease.status == "leased":
            reason = "vm_run_failed"
    finally:
        if install_signal:
            signal_mod.signal(signal_mod.SIGTERM, signal_mod.SIG_IGN)
        try:
            if lease is not None and lease.status == "leased":
                released = lease_adapter.release(lease, ["--delete-timeout", "25"], timeout=30).status == "released"
        except (OSError, ValueError):
            pass
        finally:
            if install_signal:
                signal_mod.signal(signal_mod.SIGTERM, previous)
    if lease is not None and lease.status == "leased":
        if not released:
            reason = "vm_release_unconfirmed"
        elif breaker is not None:
            breaker.record_provider_rc(0, now=int(eff_now_fn()))
    detail = {}
    if lease is not None and lease.status != "leased" and (text := detail_text(lease.reason)):
        detail["reason"] = text
    if run is not None and (text := detail_text(run.error)):
        detail["error"] = text
    return run, reason, released, detail


__all__ = [
    "VMDeliveryResult",
    "VMPrecheckResult",
    "VM_ACCEPT_DETAIL_MAX",
    "_BRANCH_RE",
    "_EMBEDDED_CRED_URL_RE",
    "_FORBIDDEN_BRANCH_PREFIXES",
    "_HEX40_RE",
    "_PROTECTED_BRANCHES",
    "_SH_PORTABILITY_CHECKS",
    "_SH_PROTECTED_ARR_RE",
    "_SH_SED_I_RE",
    "_SH_UNPROTECTED_ARR_RE",
    "_VMSigtermInterrupt",
    "_VM_ACCEPT_DETAIL_CTRL_RE",
    "_apply_patch_to_stage",
    "_check_shell_portability_lines",
    "_extract_vm_artifact_from_stdout",
    "_extract_vm_patch_b64_from_stdout",
    "_isolated_git_env",
    "_path_matches_owned",
    "_precheck_commit_in_repo",
    "_prepare_writer_stage",
    "_run_git",
    "_stage_base_repo",
    "_validate_branch_out",
    "_validate_push_url",
    "_vm_accept_detail_text",
    "decode_patch_b64",
    "export_and_push_vm_commit",
    "precheck_vm_patch",
    "prepare_vm_accept",
    "run_vm_accept",
    "valid_vm_verify_commands",
    "vm_accept_sha",
]

_LOCAL_DEFAULTS: Dict[str, Any] = {
    **{name: globals()[name] for name in __all__},
    "Path": Path,
    "VM_PLANE": VM_PLANE,
    "_redact_error_text": _redact_error_text,
    "base64": base64,
    "binascii": binascii,
    "fnmatch": fnmatch,
    "io": io,
    "json": json,
    "os": os,
    "re": re,
    "signal": signal,
    "stat": stat,
    "tarfile": tarfile,
    "tempfile": tempfile,
    "threading": threading,
    "time": time,
    "unique_object": unique_object,
}
