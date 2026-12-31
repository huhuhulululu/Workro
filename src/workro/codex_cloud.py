"""OpenAI Codex Cloud placement backend extracted from remote_dispatch."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import accept, exec_local, exec_local_config, ledger as _ledger, load_telemetry, policy, remote_adapter, sys_io

if TYPE_CHECKING:
    from .remote_dispatch import CollectResult


CODEX_CLOUD_PLACEMENT = "codex_cloud"
CODEX_CLOUD_SUBMIT_POINT = "codex_cloud_invoked"
CODEX_CLOUD_DEFAULT_IDENTITY_NAME = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_NAME
CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL

_CODEX_CLOUD_BINDING_PREFIX = f"codex_cloud:{CODEX_CLOUD_PLACEMENT}"
_CODEX_GRPC_MIN_ERROR_CODE = 1
_CODEX_GRPC_MAX_ERROR_CODE = 16
_CODEX_GRPC_CODE_RE = re.compile(r"\bgRPC\s+code\s*[:=]?\s*([1-9]\d*)\b", re.IGNORECASE)
_CODEX_GENERIC_CODE_RE = re.compile(r"\bcode\s*=\s*([1-9]\d*)\b", re.IGNORECASE)
_CODEX_BENIGN_CODE_PREFIX_RE = re.compile(r"(?:\bexit|\bhttp(?:\s+status)?)\s+$", re.IGNORECASE)
_CODEX_GRPC_EXPLICIT_LINE_RE = re.compile(r"\b(?:grpc|tonic)\b", re.IGNORECASE)
_CODEX_GRPC_CONTEXT_RE = re.compile(r"(?:\b(?:grpc|tonic|rpc|permission_denied|error)\b|\bstatus\s*:)", re.IGNORECASE)
_CODEX_GRPC_PERM_RE = re.compile(r"\bPERMISSION_DENIED\b", re.IGNORECASE)
_CODEX_GITHUB_HTTPS_RE = re.compile(r"^https?://(?:[^/@\s]+@)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_CODEX_GITHUB_SSH_RE = re.compile(r"^(?:ssh://)?git@github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_CODEX_FENCED_BLOCK_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```$", re.DOTALL | re.IGNORECASE)
_CO_AUTHORED_BY_LINE_RE = re.compile(r"^\s*co-authored-by\s*:", re.IGNORECASE)


def _rd():
    from . import remote_dispatch
    return remote_dispatch


_ORIG_SYMS: Dict[str, Any] = {}


def _sym(name: str) -> Any:
    """Resolve a codex_cloud symbol while honoring patches on either remote_dispatch or codex_cloud."""
    rd = sys.modules.get("workro.remote_dispatch")
    if rd is not None:
        rd_val = getattr(rd, name, None)
        orig = _ORIG_SYMS.get(name)
        if rd_val is not None and orig is not None and rd_val is not orig:
            return rd_val
    return globals()[name]


def _uses_codex_cloud(placement: Optional[str]) -> bool:
    return placement == CODEX_CLOUD_PLACEMENT


def _codex_cloud_bare_model(model: Optional[str], launch_model: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Return bare model name stripped of any gateway/provider prefix for `codex exec --cloud -m`."""
    raw: Optional[str]
    if launch_model is not None and not exec_local.is_group_launch_model(launch_model):
        parsed = exec_local.parse_qualified_launch_model(launch_model)
        raw = parsed[2] if parsed is not None else (launch_model.rsplit("/", 1)[-1] if "/" in launch_model else launch_model)
    else:
        raw = (model.rsplit("/", 1)[-1] if isinstance(model, str) and "/" in model else model)
    if raw is None:
        return None, None
    if (
        not exec_local._is_canonical_str(raw)
        or raw.lower() in exec_local.FORBIDDEN_MODELS
        or raw.startswith("-")
        or any(ch.isspace() for ch in raw)
        or exec_local._contains_secret_shape(raw)
    ):
        return None, "invalid_launch_model"
    return raw, None


def resolve_codex_cloud_home(
    cfg: exec_local_config.CodexCloudConfig,
    dispatch: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve isolated per-account CODEX_HOME without touching global active account or auth files."""
    selected = getattr(dispatch, "selected_account", None) or getattr(dispatch, "account_handle", None)
    if isinstance(selected, str) and selected in cfg.account_homes:
        return cfg.account_homes[selected], None
    if cfg.codex_homes:
        task_id = str(getattr(dispatch, "task_id", "") or "")
        node_id = str(getattr(dispatch, "node_id", "") or "")
        attempt_raw = getattr(dispatch, "attempt_id", 1)
        attempt_id = attempt_raw if type(attempt_raw) is int and attempt_raw >= 1 else 1
        digest = hashlib.sha256(f"{task_id}:{node_id}".encode("utf-8")).digest()
        idx = (int.from_bytes(digest[:4], "big") + (attempt_id - 1)) % len(cfg.codex_homes)
        return cfg.codex_homes[idx], None
    return None, "missing_codex_home"


def build_codex_cloud_argv(
    codex_bin: str,
    prompt: str,
    *,
    model: Optional[str] = None,
    launch_model: Optional[str] = None,
    env_id: Optional[str] = None,
) -> List[str]:
    """Build `codex exec --cloud --json` argv; never emits flags rejected by `--cloud`."""
    bare_model, model_err = _sym("_codex_cloud_bare_model")(model, launch_model)
    if model_err:
        raise ValueError(model_err)
    argv: List[str] = [codex_bin, "exec", "--cloud", "--json"]
    if bare_model:
        argv.extend(["-m", bare_model])
    if env_id:
        argv.extend(["--env", env_id])
    argv.append(prompt)
    return argv


def build_codex_cloud_env(
    codex_home: str,
    *,
    base_env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Build isolated child env with CODEX_HOME set; never mutates os.environ."""
    src = dict(base_env) if base_env is not None else exec_local._scrubbed_worker_env()
    cleaned = {k: v for k, v in src.items() if not k.startswith("CODEX_")}
    cleaned["CODEX_HOME"] = codex_home
    return cleaned


def _parse_github_repo_from_url(url: str) -> Optional[str]:
    if not isinstance(url, str):
        return None
    s = url.strip()
    for pat in (_CODEX_GITHUB_HTTPS_RE, _CODEX_GITHUB_SSH_RE):
        m = pat.fullmatch(s)
        if m:
            return m.group(1)
    return None


def _normalize_local_git_url(url: str) -> Optional[str]:
    if not isinstance(url, str) or not url.strip():
        return None
    s = url.strip()
    if s.startswith("file://"):
        parsed = urlsplit(s)
        if parsed.scheme == "file" and parsed.path:
            return os.path.realpath(parsed.path)
        return None
    if os.path.isabs(s):
        return os.path.realpath(s)
    return None


def _run_codex_cloud_subprocess(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> exec_local.CommandResult:
    """Run a codex_cloud command in its own POSIX process group with finite timeout and group reaping."""
    if timeout is None or type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("codex_cloud subprocess requires a finite positive timeout")
    popen_kw: Dict[str, Any] = {
        "cwd": cwd,
        "env": dict(env) if env is not None else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "posix":
        popen_kw["start_new_session"] = True
    proc = subprocess.Popen(list(argv), **popen_kw)
    try:
        out_b, err_b = proc.communicate(timeout=float(timeout))
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            sys_io.reap_process_group(proc)
        else:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=1.0)
        except Exception:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        raise
    except BaseException:
        if proc.poll() is None:
            if os.name == "posix":
                sys_io.reap_process_group(proc)
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=1.0)
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        raise
    return exec_local.CommandResult(
        proc.returncode,
        out_b.decode("utf-8", "replace"),
        err_b.decode("utf-8", "replace"),
    )


def _verify_codex_cloud_worktree_origin(
    worktree: str,
    target_repo_key: str,
    *,
    config_dir: Any,
    git_runner: Any,
    timeout_s: float,
) -> Optional[str]:
    """Confirm `worktree` is a git repo whose `origin` remote matches `target_repo_key`."""
    if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return "codex_cloud_origin_mismatch"
    try:
        lcfg = exec_local.load_local_exec_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        return exc.code
    fn = git_runner or exec_local.default_runner
    argv = [lcfg.git_cmd, "-C", worktree, "-c", f"core.hooksPath={os.devnull}", "remote", "get-url", "origin"]
    try:
        res = exec_local._invoke_runner(fn, argv, cwd=worktree, env=accept._clean_git_env(), timeout=min(15.0, float(timeout_s)))
    except (OSError, subprocess.TimeoutExpired, exec_local.ExecLocalError):
        return "codex_cloud_origin_mismatch"
    if res.returncode != 0:
        return "codex_cloud_origin_mismatch"
    origin_url = (res.stdout or "").strip()
    if not origin_url:
        return "codex_cloud_origin_mismatch"
    gh_repo = _sym("_parse_github_repo_from_url")(origin_url)
    if gh_repo is not None:
        return None if gh_repo.lower() == target_repo_key.lower() else "codex_cloud_origin_mismatch"
    push_url = lcfg.repo_push_urls.get(target_repo_key)
    if isinstance(push_url, str) and push_url.strip():
        if origin_url == push_url.strip():
            return None
        origin_local = _sym("_normalize_local_git_url")(origin_url)
        push_local = _sym("_normalize_local_git_url")(push_url)
        if origin_local is not None and push_local is not None and origin_local == push_local:
            return None
    return "codex_cloud_origin_mismatch"


@dataclasses.dataclass(frozen=True)
class CodexCloudJsonlResult:
    thread_id: Optional[str]
    final_message: Optional[str]
    turn_started: bool
    turn_completed: bool
    turn_failed: bool
    error_message: Optional[str]
    grpc_error_code: Optional[int]
    usage: Optional[Mapping[str, Any]] = None
    grpc_error_explicit: bool = False


def _first_valid_grpc_code(
    pattern: re.Pattern,
    text: str,
    *,
    skip_benign_prefix: bool = False,
) -> Optional[int]:
    for match in pattern.finditer(text):
        if skip_benign_prefix and _CODEX_BENIGN_CODE_PREFIX_RE.search(text[:match.start()]):
            continue
        code_str = match.group(1)
        if code_str and code_str.isdecimal():
            code = int(code_str)
            if _CODEX_GRPC_MIN_ERROR_CODE <= code <= _CODEX_GRPC_MAX_ERROR_CODE:
                return code
    return None


def _extract_codex_grpc_error(
    error_parts: Sequence[str],
    stderr: str,
    non_json_lines: Sequence[str],
) -> Tuple[Optional[int], bool]:
    """Return `(grpc_code, is_explicit)` for valid non-OK gRPC error codes (1..16)."""
    error_lines = [line for part in error_parts for line in part.splitlines() if line]
    aux_lines = [*(stderr or "").splitlines(), *non_json_lines]
    all_lines = [*error_lines, *aux_lines]

    for line in all_lines:
        code = _first_valid_grpc_code(_CODEX_GRPC_CODE_RE, line)
        if code is not None:
            return code, True

    for line in all_lines:
        if _CODEX_GRPC_EXPLICIT_LINE_RE.search(line) or _CODEX_GRPC_PERM_RE.search(line):
            code = _first_valid_grpc_code(_CODEX_GENERIC_CODE_RE, line, skip_benign_prefix=True)
            if code is not None:
                return code, True

    for line in all_lines:
        if _CODEX_GRPC_PERM_RE.search(line):
            return 7, True

    for line in error_lines:
        code = _first_valid_grpc_code(_CODEX_GENERIC_CODE_RE, line, skip_benign_prefix=True)
        if code is not None:
            return code, True

    for line in aux_lines:
        if not _CODEX_GRPC_CONTEXT_RE.search(line):
            continue
        code = _first_valid_grpc_code(_CODEX_GENERIC_CODE_RE, line, skip_benign_prefix=True)
        if code is not None:
            return code, False

    return None, False


def parse_codex_cloud_jsonl(stdout: str, stderr: str = "") -> CodexCloudJsonlResult:
    """Parse JSONL stream from `codex exec --cloud --json` and classify gRPC / turn errors."""
    thread_id: Optional[str] = None
    final_answer: Optional[str] = None
    last_agent_message: Optional[str] = None
    turn_started = False
    turn_completed = False
    turn_failed = False
    error_parts: List[str] = []
    usage: Optional[Dict[str, Any]] = None
    non_json_lines: List[str] = []

    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            non_json_lines.append(line)
            continue
        if not isinstance(obj, dict):
            continue
        ev_type = obj.get("type")
        if ev_type == "thread.started":
            raw_tid = obj.get("thread_id")
            if isinstance(raw_tid, str) and raw_tid.strip():
                thread_id = raw_tid.strip()
        elif ev_type == "turn.started":
            turn_started = True
        elif ev_type == "item.completed":
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_agent_message = text
                    if item.get("phase") == "final_answer":
                        final_answer = text
        elif ev_type == "turn.completed":
            turn_completed = True
            raw_usage = obj.get("usage")
            if isinstance(raw_usage, dict):
                usage = dict(raw_usage)
        elif ev_type in ("turn.failed", "error"):
            turn_failed = True
            err_obj = obj.get("error")
            if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
                error_parts.append(err_obj["message"])
            elif isinstance(err_obj, str):
                error_parts.append(err_obj)
            elif isinstance(obj.get("message"), str):
                error_parts.append(obj["message"])

    grpc_code, grpc_explicit = _sym("_extract_codex_grpc_error")(error_parts, stderr, non_json_lines)

    final_message = final_answer if final_answer is not None else last_agent_message
    error_message = "; ".join(error_parts) if error_parts else None
    return CodexCloudJsonlResult(
        thread_id=thread_id,
        final_message=final_message,
        turn_started=turn_started,
        turn_completed=turn_completed,
        turn_failed=turn_failed,
        error_message=error_message,
        grpc_error_code=grpc_code,
        usage=usage,
        grpc_error_explicit=grpc_explicit,
    )


def _extract_codex_cloud_review_verdict(
    text: Optional[str],
    *,
    repo: str,
    base: str,
    tip: str,
    expected_diff_sha256: str,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Extract and strictly validate a 5-key Workro review verdict from Codex Cloud final_answer text."""
    from . import cursor_cloud

    if not isinstance(text, str) or not text.strip():
        return None, "codex_cloud_empty_review_output"
    candidate = text.strip()
    fenced = _CODEX_FENCED_BLOCK_RE.fullmatch(candidate)
    if fenced:
        candidate = fenced.group(1).strip()
    raw_in = candidate.encode("utf-8")
    if len(raw_in) > cursor_cloud.REVIEW_VERDICT_MAX_BYTES:
        return None, "invalid_review_verdict_size"
    try:
        doc, detail = accept._loads_json_strict(candidate)
    except ValueError:
        return None, "invalid_review_verdict"
    if detail is not None or doc is None:
        return None, "invalid_review_verdict"
    verdict, v_err_code, _ = accept._validate_strict_verdict(doc, expected_binding=(repo, base, tip))
    if verdict is None:
        if v_err_code == "invalid_binding":
            return None, "review_verdict_incomplete"
        return None, "invalid_review_verdict"
    if verdict["repo"] != repo or (verdict["base"], verdict["tip"]) != (base, tip):
        return None, "review_verdict_incomplete"
    if verdict["diff_sha256"] != expected_diff_sha256:
        return None, "review_diff_hash_mismatch"
    canonical = (json.dumps(doc, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(canonical) > cursor_cloud.REVIEW_VERDICT_MAX_BYTES:
        return None, "invalid_review_verdict_size"
    return canonical, None


def _codex_cloud_dispatch_id(dispatch: exec_local.DispatchRecord, thread_id: Optional[str]) -> str:
    if (
        isinstance(thread_id, str)
        and exec_local._is_valid_dispatch_id(thread_id)
        and not exec_local._contains_sensitive_ledger_value(thread_id)
    ):
        try:
            remote_adapter.validate_handle(thread_id)
            return thread_id
        except ValueError:
            pass
    seed = f"{dispatch.task_id}:{dispatch.node_id}:{dispatch.attempt_id}:{dispatch.fence or 0}".encode("utf-8")
    return f"codex-cloud-{hashlib.sha256(seed).hexdigest()[:12]}-a{dispatch.attempt_id}"


def _codex_cloud_review_instructions(
    repo: str,
    writer_branch: str,
    tip: str,
    base: str,
    diff_sha256: str,
) -> str:
    return "\n".join((
        "",
        "Review target (read-only; do NOT push any branch or commit):",
        f"- Repository: `{repo}`",
        f"- Writer branch: `{writer_branch}`",
        f"- Base commit: `{base}`",
        f"- Tip commit: `{tip}`",
        f"- Diff SHA-256 (`git diff {base}..{tip}`): `{diff_sha256}`",
        f"- Fetch/inspect `origin/{writer_branch}` at exact commit `{tip}` against `{base}`.",
        "- Return ONLY a single strict JSON object as your final answer with exact keys:",
        '  `{"repo": "...", "base": "...", "tip": "...", "diff_sha256": "...", "verdict": "..."}`',
        f"- Set `repo`=`{repo}`, `base`=`{base}`, `tip`=`{tip}`, `diff_sha256`=`{diff_sha256}`, and `verdict` to `approve` or `reject: <reasons>`.",
        "",
    ))


def _neutral_git_identity_instructions(
    expected_branch: str,
    base: str,
    *,
    header: str,
    identity_name: str = CODEX_CLOUD_DEFAULT_IDENTITY_NAME,
    identity_email: str = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL,
) -> str:
    clean_name, clean_email = exec_local_config._validate_codex_worker_identity(
        {"name": identity_name, "email": identity_email}
    )
    return "\n".join((
        "",
        header,
        f"- Start from commit `{base}` and commit changes only within the allowed files.",
        f"- MANDATORY neutral git identity (author and committer): `{clean_name} <{clean_email}>`.",
        "- Configure git identity BEFORE creating any commit:",
        f'  `git config user.name "{clean_name}" && git config user.email "{clean_email}"`',
        "- Commit using explicit neutral author and committer identity:",
        f'  `GIT_AUTHOR_NAME="{clean_name}" GIT_AUTHOR_EMAIL="{clean_email}" GIT_COMMITTER_NAME="{clean_name}" GIT_COMMITTER_EMAIL="{clean_email}" git commit -m "<message>"`',
        "- NEVER add `Co-authored-by:` trailers or any personal name/email to commits or files.",
        f"- Verify BEFORE pushing: `git log --format='%an <%ae> | %cn <%ce>' {base}..HEAD` must show ONLY `{clean_name} <{clean_email}>` on every new commit; if any commit has another identity, amend/rewrite locally BEFORE `git push`.",
        f"- Push ONLY branch `{expected_branch}` to `origin` (`git push origin HEAD:refs/heads/{expected_branch}`).",
        "- Never push any other branch or tag.",
        "",
    ))


def _codex_cloud_implement_instructions(
    expected_branch: str,
    base: str,
    *,
    identity_name: str = CODEX_CLOUD_DEFAULT_IDENTITY_NAME,
    identity_email: str = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL,
) -> str:
    return _sym("_neutral_git_identity_instructions")(
        expected_branch, base, header="Codex Cloud delivery instructions:",
        identity_name=identity_name, identity_email=identity_email,
    )


def _agy_native_cloud_implement_instructions(
    expected_branch: str,
    base: str,
    *,
    identity_name: str = CODEX_CLOUD_DEFAULT_IDENTITY_NAME,
    identity_email: str = CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL,
) -> str:
    return _sym("_neutral_git_identity_instructions")(
        expected_branch, base, header="AGY Native Cloud delivery instructions:",
        identity_name=identity_name, identity_email=identity_email,
    )


def _resolve_codex_cloud_expected_identity(
    config_dir: Any = None,
    *,
    lane: Optional[str] = None,
    repo: Optional[str] = None,
) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
    """Resolve expected neutral commit identity for codex_cloud verification (fail-closed on invalid config)."""
    cfg, cfg_err = exec_local_config.load_codex_cloud_config(
        config_dir=config_dir,
        lane=lane,
        repo=repo,
        check_exec=False,
        check_dirs=False,
        require_worktree=False,
    )
    if cfg is not None and cfg_err is None:
        return (cfg.identity_name, cfg.identity_email), None
    if cfg_err == "missing_codex_cloud_config":
        try:
            base = exec_local_config.resolve_config_dir(config_dir)
            doc = exec_local_config._read_regular_json(
                base / "local-exec.json",
                missing_code="missing_exec_config",
                invalid_code="invalid_exec_config",
            )
        except exec_local.ExecLocalError:
            return None, "codex_cloud_identity_check_failed"
        raw_orca = doc.get("orca")
        orca_identity = raw_orca.get("worker_identity") if type(raw_orca) is dict else None
        if orca_identity is not None:
            try:
                return exec_local_config._validate_codex_worker_identity(orca_identity), None
            except exec_local.ExecLocalError:
                pass
        return (CODEX_CLOUD_DEFAULT_IDENTITY_NAME, CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL), None
    return None, "codex_cloud_identity_check_failed"


def _verify_codex_cloud_commit_identity(
    repo_key: Optional[str],
    branch: str,
    base_sha: Optional[str],
    commit_sha: str,
    *,
    expected_name: str,
    expected_email: str,
    config_dir: Any = None,
    git_runner: Any = None,
    timeout_s: float = 60.0,
) -> Optional[str]:
    """Fetch pushed branch via _fetched_bare and verify every commit in base..tip has neutral identity."""
    from . import cursor_cloud

    norm_base = accept._normalize_git_sha(base_sha)
    norm_tip = accept._normalize_git_sha(commit_sha)
    if (
        not repo_key
        or not accept._is_valid_branch_name(branch)
        or norm_base is None
        or norm_tip is None
        or norm_base == norm_tip
        or type(timeout_s) not in (int, float)
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        return "codex_cloud_identity_check_failed"
    try:
        clean_name, clean_email = exec_local_config._validate_codex_worker_identity(
            {"name": expected_name, "email": expected_email}
        )
        lcfg = exec_local.load_local_exec_config(config_dir=config_dir)
    except exec_local.ExecLocalError:
        return "codex_cloud_identity_check_failed"
    url = lcfg.repo_push_urls.get(repo_key)
    if not accept._is_valid_push_url(url):
        return "codex_cloud_identity_check_failed"
    repo_roots = tuple(lcfg.repos.values())
    rd_mod = sys.modules.get("workro.remote_dispatch")
    time_mod = getattr(rd_mod, "time", time) if rd_mod is not None else time
    deadline = time_mod.monotonic() + float(timeout_s)
    expected_email_lower = clean_email.lower()

    def bounded_git(argv, *, cwd, env, timeout):
        rem = deadline - time_mod.monotonic()
        if rem <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        fn = git_runner or exec_local.default_runner
        eff_t = rem if (timeout is None or type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0) else min(float(timeout), rem)
        return fn(argv, cwd=cwd, env=env, timeout=eff_t)

    try:
        with tempfile.TemporaryDirectory(prefix="workro-idchk-") as tmp:
            scratch = os.path.realpath(tmp)
            if cursor_cloud._in_repo(scratch, repo_roots) or scratch == os.path.realpath(os.getcwd()):
                return "codex_cloud_identity_check_failed"
            with cursor_cloud._fetched_bare(
                lcfg.git_cmd, url, branch, norm_tip, scratch, repo_roots,
                bounded_git, float(timeout_s), push_credential=lcfg.push_credential,
            ) as (bare, _home, _sc, run, ferr):
                if ferr or not bare or not run:
                    return "codex_cloud_identity_check_failed"
                mb_res, mb_err = run("-C", bare, "merge-base", "--is-ancestor", norm_base, norm_tip)
                if mb_err or mb_res is None or mb_res.returncode != 0:
                    return "codex_cloud_identity_check_failed"
                log_res, log_err = run(
                    "-C", bare, "log", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e", f"{norm_base}..{norm_tip}",
                )
                if log_err or log_res is None or log_res.returncode != 0:
                    return "codex_cloud_identity_check_failed"
                raw_log = log_res.stdout
    except (OSError, subprocess.SubprocessError, ValueError, exec_local.ExecLocalError):
        return "codex_cloud_identity_check_failed"

    if not raw_log or not raw_log.strip():
        return "codex_cloud_identity_check_failed"
    parts = raw_log.split("\x1e")
    if parts[-1].strip() or not (records := parts[:-1]):
        return "codex_cloud_identity_check_failed"
    seen_hashes = set()
    for raw_rec in records:
        rec = raw_rec.lstrip("\r\n")
        if not rec or len(fields := rec.split("\x1f", 5)) != 6:
            return "codex_cloud_identity_check_failed"
        c_hash, author_name, author_email, committer_name, committer_email, body = fields
        norm_hash = accept._normalize_git_sha(c_hash.strip())
        if norm_hash is None:
            return "codex_cloud_identity_check_failed"
        seen_hashes.add(norm_hash)
        if (
            author_name.strip() != clean_name
            or author_email.strip().lower() != expected_email_lower
            or committer_name.strip() != clean_name
            or committer_email.strip().lower() != expected_email_lower
            or any(_CO_AUTHORED_BY_LINE_RE.match(ln) for ln in body.splitlines())
        ):
            return "codex_cloud_non_neutral_commit_identity"
    return None if norm_tip in seen_hashes else "codex_cloud_identity_check_failed"


def _codex_cloud_settled_outcome(
    events: Sequence[Mapping[str, Any]],
    sub: exec_local.DispatchRecord,
    dispatch_id: str,
) -> Optional[Tuple[str, Optional[str], Optional[int], Optional[Dict[str, Any]], Optional[bool]]]:
    """Return `(status, reason, exit_code, receipt, submitted)` if this attempt is already settled."""
    sub_idx = next(
        (
            i
            for i in range(len(events) - 1, -1, -1)
            if isinstance(events[i], Mapping)
            and events[i].get("type") == "submit"
            and (
                events[i].get("node"),
                events[i].get("attempt"),
                events[i].get("sample_ref"),
            ) == (sub.node_id, sub.attempt_id, dispatch_id)
            and (sub.fence is None or events[i].get("fence") == sub.fence)
        ),
        None,
    )
    after = [
        ev
        for ev in (events[sub_idx + 1 :] if sub_idx is not None else events)
        if isinstance(ev, Mapping) and ev.get("node") == sub.node_id
    ]

    def _matches(ev: Mapping[str, Any]) -> bool:
        ev_ref = ev.get("sample_ref")
        if ev_ref is not None and ev_ref != dispatch_id:
            return False
        if ev_ref == dispatch_id:
            return (
                ev.get("attempt") in (None, sub.attempt_id)
                and (sub.fence is None or ev.get("fence") in (None, sub.fence))
            )
        return (
            ev.get("attempt") == sub.attempt_id
            and (sub.fence is None or ev.get("fence") == sub.fence)
        )

    for ev in reversed(after):
        if ev.get("type") == "receipt" and ev.get("status") in ("completed", "failed") and _matches(ev):
            status = str(ev["status"])
            raw_reason = ev.get("reason")
            reason = (
                raw_reason
                if isinstance(raw_reason, str) and raw_reason
                else (None if status == "completed" else "already_settled")
            )
            raw_rc = ev.get("exit_code")
            exit_code = (
                raw_rc
                if isinstance(raw_rc, int) and not isinstance(raw_rc, bool)
                else (0 if status == "completed" else 1)
            )
            receipt_info: Optional[Dict[str, Any]] = None
            if status == "completed":
                rec_dict = {
                    k: ev[k]
                    for k in ("commit", "branch", "report_path")
                    if isinstance(ev.get(k), str) and ev.get(k)
                }
                receipt_info = rec_dict or None
            return status, reason, exit_code, receipt_info, True

    for ev in reversed(after):
        if ev.get("type") == "worker_release" and ev.get("status") != "release_failed" and _matches(ev):
            return "failed", "already_settled", 1, None, True

    for ev in reversed(after):
        if (
            ev.get("type") == "unknown_submitted"
            and (sub.fence is None or ev.get("fence") == sub.fence)
            and ev.get("attempt") in (None, sub.attempt_id)
            and ev.get("sample_ref") in (None, dispatch_id)
        ):
            raw_reason = ev.get("reason")
            reason = raw_reason if isinstance(raw_reason, str) and raw_reason else "unknown_submitted"
            return "unknown_submitted", reason, None, None, None

    return None


def _execute_codex_cloud(
    dispatch: exec_local.DispatchRecord,
    *,
    placement: str,
    ledger: _ledger.Ledger,
    handover=None,
    node=None,
    purpose=None,
    config_dir=None,
    runner=None,
    git_runner=None,
    now=None,
    clock: Optional[Callable[[], float]] = None,
    timeout_s=None,
    pre_submit_check=None,
    monotonic: Optional[Callable[[], float]] = None,
) -> exec_local.ExecutionResult:
    """Execute implement writer or blind/security reviewer on OpenAI Codex Cloud with isolated CODEX_HOME."""
    rd = _rd()
    if reason := rd.remote_dispatch_exclusion(dispatch.agent, placement):
        return rd._done(dispatch, "rejected", reason)
    if (lm := rd._launch_model_err(dispatch, config_dir)):
        return rd._done(dispatch, "rejected", lm)
    bare_model, model_err = _sym("_codex_cloud_bare_model")(dispatch.model, dispatch.launch_model)
    if model_err:
        return rd._done(dispatch, "rejected", model_err)

    eff_purpose = (
        purpose
        if purpose is not None
        else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    )

    # Preflight config, policy, worktree origin, base/rules, and reviewer remote revision/diff
    # OUTSIDE ledger.exclusive_lock() so zero external git/network subprocesses run under the lock.
    cfg, cfg_err = exec_local_config.load_codex_cloud_config(
        config_dir=config_dir,
        lane=dispatch.lane,
        repo=dispatch.target_repo_key,
        check_exec=(runner is None),
        check_dirs=True,
        require_worktree=True,
    )
    eff_timeout = (cfg.wait_timeout_s if cfg else rd.DEFAULT_COLLECT_TIMEOUT_S) if timeout_s is None else timeout_s
    if not rd._valid_wait_timeout(eff_timeout):
        return rd._done(dispatch, "rejected", "invalid_timeout")
    init_block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
    try:
        init_events = [] if init_block == "ledger_unreadable" else ledger.read_events()
    except (_ledger.LedgerError, OSError):
        init_block, init_events = "ledger_unreadable", []
    eff_base = (
        (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None)
        or (cfg.base if cfg else None)
        or dispatch.base_sha
    )
    pol_err, _ = rd._remote_placement_policy_error(dispatch, CODEX_CLOUD_PLACEMENT, handover, node, config_dir, phi_reason=policy.DATA_LEVEL_NO_MODEL_REASON)
    init_pre_err = (
        pol_err
        or rd._gate_prefix(exec_local.DEFAULT_EXEC_TIMEOUT_S, placement, init_block, handover, node, init_events, dispatch.node_id)
        or ((cfg_err or "invalid_codex_cloud_config") if (cfg_err or not cfg) else None)
        or rd._gate_files(dispatch, eff_base, eff_purpose)
        or init_block
    )
    if init_pre_err:
        return rd._done(dispatch, "rejected", init_pre_err, slot_kept=(init_pre_err == init_block and init_block != "ledger_unreadable"))
    assert cfg is not None and cfg.worktree is not None
    codex_home, home_err = _sym("resolve_codex_cloud_home")(cfg, dispatch)
    if home_err or not codex_home:
        return rd._done(dispatch, "rejected", home_err or "missing_codex_home")
    origin_err = _sym("_verify_codex_cloud_worktree_origin")(
        cfg.worktree,
        dispatch.target_repo_key,
        config_dir=config_dir,
        git_runner=git_runner,
        timeout_s=float(eff_timeout),
    )
    if origin_err:
        return rd._done(dispatch, "rejected", origin_err)

    mono = monotonic or rd.time.monotonic
    submit_deadline = mono() + float(eff_timeout)
    dispatch, eff_base, remote_digest, rules_fail = rd._resolve_remote_base_and_rules(
        dispatch,
        init_events,
        eff_base,
        ledger=ledger,
        config_dir=config_dir,
        git_runner=git_runner,
        eff_timeout=float(eff_timeout),
        submit_deadline=submit_deadline,
        mono=mono,
        timeout_reason="codex_cloud_timeout",
    )
    if rules_fail:
        return rd._done(dispatch, "rejected", rules_fail)
    dispatch = dataclasses.replace(dispatch, rules_digest=remote_digest)

    is_review = dispatch.node_type == "review"
    review_tip: Optional[str] = None
    review_writer_branch: Optional[str] = None
    review_diff_sha256: Optional[str] = None
    if is_review:
        writer, w_receipt = exec_local._bound_writer_completed_pair(init_events, ledger.state_dir, dispatch.node_id)
        review_tip = accept._normalize_git_sha(w_receipt.get("commit")) if w_receipt else None
        review_writer_branch, br_err = rd._resolve_writer_target_branch(writer, w_receipt)
        if br_err == "writer_branch_mismatch":
            return rd._done(dispatch, "before_submit_point", "writer_branch_mismatch")
        if review_tip is None or not writer or writer.get("repo") != dispatch.target_repo_key or br_err or not review_writer_branch:
            return rd._done(dispatch, "before_submit_point", "missing_remote_writer_revision")
        if dispatch.tip_sha is not None and accept._normalize_git_sha(dispatch.tip_sha) != review_tip:
            return rd._done(dispatch, "before_submit_point", "review_tip_mismatch")
        remote_tip, ref_err = rd._ls_remote_commit(
            dispatch.target_repo_key,
            review_writer_branch,
            config_dir=config_dir,
            git_runner=git_runner,
            deadline=submit_deadline,
            monotonic=mono,
        )
        if ref_err in ("deadline_exceeded", "ls_remote_failed", "ls_remote_malformed"):
            return rd._done(dispatch, "before_submit_point", ref_err)
        if ref_err or remote_tip != review_tip:
            return rd._done(dispatch, "before_submit_point", "remote_writer_revision_unavailable")
        review_diff_sha256, diff_err = rd._compute_remote_review_diff_sha256(
            dispatch.target_repo_key,
            review_writer_branch,
            eff_base,
            review_tip,
            state_dir=ledger.state_dir,
            config_dir=config_dir,
            git_runner=git_runner,
            expected_diff_sha256=dispatch.diff_sha256,
            deadline=submit_deadline,
            monotonic=mono,
        )
        if diff_err or not review_diff_sha256:
            return rd._done(dispatch, "before_submit_point", diff_err or "review_diff_compute_failed")
        clean_spec = rd._agy_review_spec_text(
            dispatch.spec_text,
            local_verdict_paths=rd._agy_local_verdict_paths(ledger.state_dir, dispatch),
            state_dir=ledger.state_dir,
        )
        dispatch = dataclasses.replace(
            dispatch,
            tip_sha=review_tip,
            branch=review_writer_branch,
            diff_sha256=review_diff_sha256,
            spec_text=clean_spec,
        )
        expected_branch = review_writer_branch
    else:
        task = rd._cloud_task(dispatch.task_id, dispatch.attempt_id)
        expected_branch = f"workro/{task}"

    before_load = load_telemetry.sample_local_load()

    # Phase 1: fast local ledger/policy/binding re-verification + atomic write_ahead + submit commit.
    with ledger.exclusive_lock():
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        try:
            events = [] if block == "ledger_unreadable" else ledger.read_events()
        except (_ledger.LedgerError, OSError):
            block, events = "ledger_unreadable", []
        pol_err, _ = rd._remote_placement_policy_error(dispatch, CODEX_CLOUD_PLACEMENT, handover, node, config_dir, phi_reason=policy.DATA_LEVEL_NO_MODEL_REASON)
        pre_err = (
            pol_err
            or rd._gate_prefix(exec_local.DEFAULT_EXEC_TIMEOUT_S, placement, block, handover, node, events, dispatch.node_id)
            or rd._gate_files(dispatch, eff_base, eff_purpose)
            or block
            or (pre_submit_check() if pre_submit_check else None)
        )
        if pre_err:
            return rd._done(dispatch, "rejected", pre_err, slot_kept=(pre_err == block and block != "ledger_unreadable"))
        if is_review:
            cur_writer, cur_w_receipt = exec_local._bound_writer_completed_pair(events, ledger.state_dir, dispatch.node_id)
            cur_tip = accept._normalize_git_sha(cur_w_receipt.get("commit")) if cur_w_receipt else None
            cur_branch, cur_br_err = rd._resolve_writer_target_branch(cur_writer, cur_w_receipt)
            if cur_br_err == "writer_branch_mismatch":
                return rd._done(dispatch, "before_submit_point", "writer_branch_mismatch")
            if cur_tip is None or not cur_writer or cur_writer.get("repo") != dispatch.target_repo_key or cur_br_err or not cur_branch:
                return rd._done(dispatch, "before_submit_point", "missing_remote_writer_revision")
            if cur_tip != review_tip or cur_branch != review_writer_branch:
                return rd._done(dispatch, "before_submit_point", "review_tip_mismatch")
        elif dispatch.attempt_id >= 2:
            is_rework_cur, rework_sha_cur, rework_err_cur = rd._resolve_remote_rework_base(dispatch, events)
            if is_rework_cur and (rework_err_cur or rework_sha_cur != eff_base):
                return rd._done(dispatch, "rejected", rework_err_cur or "rework_base_moved")

        try:
            ts = rd._resolve_clock_ts(now, clock)
            base_prompt = rd._compose_remote_prompt(dispatch, handover, node, events, cfg.wait_timeout_s, now=ts)
            if is_review:
                assert review_writer_branch and review_tip and review_diff_sha256
                prompt = base_prompt + _sym("_codex_cloud_review_instructions")(
                    dispatch.target_repo_key, review_writer_branch, review_tip, eff_base, review_diff_sha256,
                )
            else:
                prompt = base_prompt + _sym("_codex_cloud_implement_instructions")(
                    expected_branch,
                    eff_base,
                    identity_name=cfg.identity_name,
                    identity_email=cfg.identity_email,
                )
            spec_file = exec_local._write_spec_file(
                _ledger.resolve_state_dir(ledger.state_dir),
                dataclasses.replace(dispatch, spec_text=prompt),
                readonly_review=is_review,
            )
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
            return rd._done(dispatch, "rejected", rd._spec_setup_reason(exc))

        argv_check = (
            cfg.codex_bin,
            cfg.worktree,
            codex_home,
            dispatch.target_repo_key,
            dispatch.task_id,
            eff_base,
            eff_purpose,
            bare_model or "",
            cfg.env_id or "",
            cfg.identity_name,
            cfg.identity_email,
        )
        if any("\x00" in a or exec_local._contains_secret_shape(a) for a in argv_check if a):
            return rd._done(dispatch, "rejected", "secret_in_argv", spec_file=spec_file)

        try:
            argv = _sym("build_codex_cloud_argv")(
                cfg.codex_bin,
                prompt,
                model=dispatch.model,
                launch_model=dispatch.launch_model,
                env_id=cfg.env_id,
            )
        except ValueError as exc:
            return rd._done(dispatch, "rejected", str(exc), spec_file=spec_file)

        child_env = _sym("build_codex_cloud_env")(codex_home)
        did = _sym("_codex_cloud_dispatch_id")(dispatch, None)
        submit_reason = f"{_CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default(requested={dispatch.effort})"
        sub = dataclasses.replace(dispatch, branch=expected_branch)
        claim_ev = rd._event(
            dispatch,
            placement,
            ts,
            "claim",
            state="write_ahead",
            status="write_ahead",
            reason=exec_local._entry_binding_tag(cfg.codex_bin),
        )
        submit_ev = rd._event(
            sub,
            placement,
            ts,
            "submit",
            state="submitted",
            status="submitted",
            sample_ref=did,
            branch=expected_branch,
            exit_code=0,
            reason=submit_reason,
            local_load_before=before_load,
        )
        try:
            ledger.append_many([claim_ev, submit_ev])
        except (_ledger.LedgerError, OSError):
            submit_landed = rd._rows_landed_state(ledger, [submit_ev])
            if submit_landed is False:
                claim_landed = rd._rows_landed_state(ledger, [claim_ev])
                if claim_landed is not False:
                    try:
                        rd._append_terminal_rows(ledger, [rd._before_submit_receipt(dispatch, placement, ts, "ledger_write_failed")])
                    except (_ledger.LedgerError, OSError):
                        return rd._done(dispatch, "rejected", "ledger_write_failed", slot_kept=True, spec_file=spec_file)
                return rd._done(dispatch, "rejected", "ledger_write_failed", spec_file=spec_file)
            if submit_landed is True:
                try:
                    rd._append_terminal_rows(
                        ledger,
                        rd._failed_terminal_rows(
                            sub,
                            placement,
                            ts,
                            "ledger_write_failed",
                            sample_ref=did,
                            branch=expected_branch,
                            exit_code=1,
                            worker_release_reason="codex_cloud_released",
                        ),
                    )
                    return rd._done(
                        sub,
                        "failed",
                        "ledger_write_failed",
                        dispatch_id=did,
                        exit_code=1,
                        submitted=True,
                        spec_file=spec_file,
                        submit_point=CODEX_CLOUD_SUBMIT_POINT,
                    )
                except (_ledger.LedgerError, OSError):
                    pass
            return rd._done(
                sub,
                "unknown_submitted",
                "ledger_write_failed",
                dispatch_id=did,
                spec_file=spec_file,
                submit_point=CODEX_CLOUD_SUBMIT_POINT,
            )

    # Release ledger.exclusive_lock() before running codex exec --cloud and post-run git ls-remote
    # so concurrent readers/writers on this run's ledger are never blocked during cloud execution.
    active_runner = runner or _run_codex_cloud_subprocess
    phase2_timeout = float(eff_timeout)
    phase2_outcome = "failed"
    phase2_reason = "codex_cloud_exec_failed"
    phase2_exit_code: Optional[int] = 1
    phase2_commit: Optional[str] = None
    phase2_verdict_raw: Optional[bytes] = None
    load_delta = None
    try:
        try:
            cmd_res = exec_local._invoke_runner(
                active_runner,
                argv,
                cwd=cfg.worktree,
                env=child_env,
                timeout=phase2_timeout,
            )
        except (FileNotFoundError, PermissionError, OSError):
            phase2_outcome, phase2_reason, phase2_exit_code = "failed", "codex_cloud_exec_failed", 1
            cmd_res = None
        except subprocess.TimeoutExpired:
            phase2_outcome, phase2_reason, phase2_exit_code = "unknown_submitted", "codex_cloud_timeout", None
            cmd_res = None
        except exec_local.ExecLocalError as exc:
            phase2_outcome, phase2_reason, phase2_exit_code = "failed", exc.code, 1
            cmd_res = None

        if cmd_res is not None:
            load_delta = load_telemetry.delta_from_before(before_load)
            parsed = _sym("parse_codex_cloud_jsonl")(cmd_res.stdout, cmd_res.stderr)
            clean_turn_ok = (
                cmd_res.returncode == 0
                and parsed.turn_completed
                and not parsed.turn_failed
                and not parsed.error_message
            )
            grpc_err = (
                parsed.grpc_error_code
                if (
                    isinstance(parsed.grpc_error_code, int)
                    and not isinstance(parsed.grpc_error_code, bool)
                    and _CODEX_GRPC_MIN_ERROR_CODE <= parsed.grpc_error_code <= _CODEX_GRPC_MAX_ERROR_CODE
                    and (not clean_turn_ok or parsed.grpc_error_explicit)
                )
                else None
            )
            fail_reason: Optional[str] = None
            if grpc_err == 7:
                fail_reason = "codex_cloud_grpc_permission_denied"
            elif grpc_err is not None:
                fail_reason = f"codex_cloud_grpc_error_{grpc_err}"
            elif cmd_res.returncode != 0:
                fail_reason = f"codex_cloud_exit_{cmd_res.returncode}"
            elif parsed.turn_failed:
                fail_reason = "codex_cloud_turn_failed"

            if fail_reason is not None:
                phase2_outcome = "failed"
                phase2_reason = fail_reason
                phase2_exit_code = cmd_res.returncode if cmd_res.returncode != 0 else 1
            elif is_review:
                assert review_writer_branch and review_tip and review_diff_sha256
                verdict_raw, v_err = _sym("_extract_codex_cloud_review_verdict")(
                    parsed.final_message,
                    repo=dispatch.target_repo_key,
                    base=eff_base,
                    tip=review_tip,
                    expected_diff_sha256=review_diff_sha256,
                )
                if v_err or not verdict_raw:
                    phase2_outcome, phase2_reason, phase2_exit_code = "failed", (v_err or "invalid_review_verdict"), 1
                else:
                    cur_tip, tip_err = rd._ls_remote_commit(
                        dispatch.target_repo_key,
                        review_writer_branch,
                        config_dir=config_dir,
                        git_runner=git_runner,
                    )
                    if tip_err or cur_tip != review_tip:
                        reason_out = (
                            "remote_writer_revision_unavailable"
                            if tip_err == "remote_commit_not_found"
                            else (
                                tip_err
                                if tip_err in ("ls_remote_failed", "ls_remote_malformed", "deadline_exceeded")
                                else "review_tip_mismatch"
                            )
                        )
                        phase2_outcome, phase2_reason, phase2_exit_code = "failed", reason_out, 1
                    else:
                        phase2_outcome = "review_ready"
                        phase2_verdict_raw = verdict_raw
                        phase2_exit_code = 0
            else:
                # Implement writer: verify pushed branch SHA via git ls-remote and neutral commit identity.
                commit_sha, ref_err = rd._ls_remote_commit(
                    dispatch.target_repo_key,
                    expected_branch,
                    config_dir=config_dir,
                    git_runner=git_runner,
                )
                if ref_err in ("ls_remote_failed", "ls_remote_malformed", "deadline_exceeded"):
                    phase2_outcome, phase2_reason, phase2_exit_code = "unknown_submitted", f"codex_cloud_{ref_err}", None
                elif ref_err == "remote_commit_not_found" or not commit_sha:
                    phase2_outcome, phase2_reason, phase2_exit_code = "failed", "codex_cloud_no_delivery", 1
                elif commit_sha == eff_base:
                    phase2_outcome, phase2_reason, phase2_exit_code = "failed", "codex_cloud_no_new_commit", 1
                else:
                    id_err = _sym("_verify_codex_cloud_commit_identity")(
                        dispatch.target_repo_key,
                        expected_branch,
                        eff_base,
                        commit_sha,
                        expected_name=cfg.identity_name,
                        expected_email=cfg.identity_email,
                        config_dir=config_dir,
                        git_runner=git_runner,
                    )
                    if id_err == "codex_cloud_non_neutral_commit_identity":
                        phase2_outcome, phase2_reason, phase2_exit_code = "failed", id_err, 1
                    elif id_err is not None:
                        phase2_outcome, phase2_reason, phase2_exit_code = "unknown_submitted", id_err, None
                    else:
                        phase2_outcome = "completed"
                        phase2_commit = commit_sha
                        phase2_exit_code = 0
    except Exception:
        phase2_outcome, phase2_reason, phase2_exit_code = "failed", "codex_cloud_exec_failed", 1

    rec_ts = ts if now is not None else rd.time.time()
    try:
        with ledger.exclusive_lock():
            cur_events = ledger.read_events()
            settled = _sym("_codex_cloud_settled_outcome")(cur_events, sub, did)
            if settled is not None:
                existing_status, existing_reason, existing_rc, existing_receipt, existing_submitted = settled
                return rd._done(
                    sub,
                    existing_status,
                    existing_reason,
                    dispatch_id=did,
                    exit_code=existing_rc,
                    submitted=existing_submitted,
                    receipt=existing_receipt,
                    spec_file=spec_file,
                    submit_point=CODEX_CLOUD_SUBMIT_POINT,
                )
            if phase2_outcome == "unknown_submitted":
                rd._append_terminal_rows(
                    ledger,
                    [rd._unknown_submitted_row(sub, placement, rec_ts, phase2_reason, sample_ref=did, branch=expected_branch)],
                )
                return rd._done(
                    sub,
                    "unknown_submitted",
                    phase2_reason,
                    dispatch_id=did,
                    spec_file=spec_file,
                    submit_point=CODEX_CLOUD_SUBMIT_POINT,
                )
            if phase2_outcome == "review_ready":
                assert review_tip and phase2_verdict_raw is not None
                report_path, fin_err = rd._commit_recorded_verdict(ledger, sub, submit_ev, phase2_verdict_raw)
                if fin_err or not report_path:
                    reason_out = fin_err or "review_verdict_write_failed"
                    rd._append_terminal_rows(
                        ledger,
                        rd._failed_terminal_rows(
                            sub, placement, rec_ts, reason_out,
                            sample_ref=did, branch=expected_branch, exit_code=1,
                            worker_release_reason="codex_cloud_released",
                        ),
                    )
                    return rd._done(
                        sub, "failed", reason_out,
                        dispatch_id=did, exit_code=1, submitted=True,
                        spec_file=spec_file, submit_point=CODEX_CLOUD_SUBMIT_POINT,
                    )
                rd._append_terminal_rows(
                    ledger,
                    [
                        rd._terminal_receipt_row(
                            sub, placement, rec_ts, "completed", "ok",
                            exit_code=0, sample_ref=did, branch=expected_branch,
                            commit=review_tip, report_path=report_path, local_load_delta=load_delta,
                        ),
                        rd._worker_release_row(sub, placement, rec_ts, sample_ref=did, reason="codex_cloud_released"),
                    ],
                )
                return rd._done(
                    sub,
                    "completed",
                    None,
                    dispatch_id=did,
                    exit_code=0,
                    receipt={"commit": review_tip, "branch": expected_branch, "report_path": report_path},
                    spec_file=spec_file,
                    submit_point=CODEX_CLOUD_SUBMIT_POINT,
                )
            if phase2_outcome == "completed":
                assert phase2_commit is not None
                rd._append_terminal_rows(
                    ledger,
                    [
                        rd._terminal_receipt_row(
                            sub, placement, rec_ts, "completed", "pushed",
                            exit_code=0, sample_ref=did, branch=expected_branch,
                            commit=phase2_commit, local_load_delta=load_delta,
                        ),
                        rd._worker_release_row(sub, placement, rec_ts, sample_ref=did, reason="codex_cloud_released"),
                    ],
                )
                return rd._done(
                    sub,
                    "completed",
                    None,
                    dispatch_id=did,
                    exit_code=0,
                    receipt={"commit": phase2_commit, "branch": expected_branch},
                    spec_file=spec_file,
                    submit_point=CODEX_CLOUD_SUBMIT_POINT,
                )
            fail_rc = phase2_exit_code if phase2_exit_code not in (None, 0) else 1
            rd._append_terminal_rows(
                ledger,
                rd._failed_terminal_rows(
                    sub,
                    placement,
                    rec_ts,
                    phase2_reason,
                    sample_ref=did,
                    branch=expected_branch,
                    exit_code=fail_rc,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return rd._done(
                sub,
                "failed",
                phase2_reason,
                dispatch_id=did,
                exit_code=fail_rc,
                submitted=True,
                spec_file=spec_file,
                submit_point=CODEX_CLOUD_SUBMIT_POINT,
            )
    except (_ledger.LedgerError, OSError):
        return rd._done(
            sub,
            "unknown_submitted",
            "ledger_write_failed",
            dispatch_id=did,
            spec_file=spec_file,
            submit_point=CODEX_CLOUD_SUBMIT_POINT,
        )


def _collect_codex_cloud(
    execution: exec_local.ExecutionResult,
    *,
    ledger: _ledger.Ledger,
    timeout_s: Optional[float] = None,
    placement=None,
    config_dir=None,
    git_runner=None,
    now=None,
) -> CollectResult:
    """Crash-recovery collector for an unsettled codex_cloud submission."""
    rd = _rd()
    term, tid, br = execution.dispatch_id, execution.task_id, execution.branch
    refuse = lambda r: rd.CollectResult("refused", term, tid, br, None, r)
    try:
        ts = exec_local._resolve_now(now)
    except (ValueError, exec_local.ExecLocalError):
        return refuse("invalid_collect_args")
    if execution.status != "submitted" or execution.submitted is not True or not (term and tid and br):
        return refuse("not_submitted")
    eff_placement = CODEX_CLOUD_PLACEMENT
    # Phase 1: briefly validate ledger state under exclusive lock; settle review immediately (no network I/O).
    with ledger.exclusive_lock():
        events = ledger.read_events()
        sub_ev, st_err = rd._submit_state(events, execution)
        if st_err or not isinstance(sub_ev, Mapping):
            return refuse(st_err or "missing_submit")
        if sub_ev.get("agent") != "codex" or sub_ev.get("placement") != CODEX_CLOUD_PLACEMENT:
            return refuse("remote_backend_mismatch")
        if sub_ev.get("node_type") == "review":
            rec_ts = ts if now is not None else rd.time.time()
            reason = "codex_cloud_review_collect_unrecoverable"
            rd._append_terminal_rows(
                ledger,
                rd._failed_terminal_rows(
                    execution, eff_placement, rec_ts, reason,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return rd.CollectResult("failed", term, tid, br, 1, reason)
        sub_base_sha = sub_ev.get("sha")
        sub_lane = sub_ev.get("lane") if isinstance(sub_ev.get("lane"), str) else execution.lane
    # Phase 2: run git ls-remote and commit identity verification OUTSIDE ledger.exclusive_lock()
    # so network I/O never blocks other ledger writers.
    commit_sha, ref_err = rd._ls_remote_commit(
        execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner,
    )
    id_err: Optional[str] = None
    if ref_err is None and commit_sha and commit_sha != sub_base_sha:
        expected_id, id_cfg_err = _sym("_resolve_codex_cloud_expected_identity")(
            config_dir=config_dir,
            lane=sub_lane,
            repo=execution.target_repo_key,
        )
        if id_cfg_err or expected_id is None:
            id_err = id_cfg_err or "codex_cloud_identity_check_failed"
        else:
            exp_name, exp_email = expected_id
            verify_kw: Dict[str, Any] = {}
            if timeout_s is not None and rd._valid_wait_timeout(timeout_s):
                verify_kw["timeout_s"] = float(timeout_s)
            id_err = _sym("_verify_codex_cloud_commit_identity")(
                execution.target_repo_key,
                br,
                sub_base_sha,
                commit_sha,
                expected_name=exp_name,
                expected_email=exp_email,
                config_dir=config_dir,
                git_runner=git_runner,
                **verify_kw,
            )
    # Phase 3: re-acquire lock, re-validate submit state against concurrent settlement, then append terminal rows.
    with ledger.exclusive_lock():
        fresh_events = ledger.read_events()
        fresh_sub, fresh_err = rd._submit_state(fresh_events, execution)
        if fresh_err or not isinstance(fresh_sub, Mapping):
            return refuse(fresh_err or "already_settled")
        if fresh_sub.get("agent") != "codex" or fresh_sub.get("placement") != CODEX_CLOUD_PLACEMENT:
            return refuse("remote_backend_mismatch")
        eff_base = fresh_sub.get("sha") if fresh_sub.get("sha") is not None else sub_base_sha
        rec_ts = ts if now is not None else rd.time.time()
        if ref_err in ("ls_remote_failed", "ls_remote_malformed", "deadline_exceeded"):
            reason = f"collect_{ref_err}"
            ledger.append(rd._unknown_submitted_row(execution, eff_placement, rec_ts, reason, sample_ref=term, branch=br))
            return rd.CollectResult("failed", term, tid, br, None, reason)
        if ref_err == "remote_commit_not_found" or not commit_sha or commit_sha == eff_base:
            reason = "codex_cloud_no_delivery" if ref_err == "remote_commit_not_found" or not commit_sha else "codex_cloud_no_new_commit"
            rd._append_terminal_rows(
                ledger,
                rd._failed_terminal_rows(
                    execution, eff_placement, rec_ts, reason,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return rd.CollectResult("failed", term, tid, br, 1, reason)
        if eff_base != sub_base_sha:
            id_err = "codex_cloud_identity_check_failed"
        if id_err == "codex_cloud_non_neutral_commit_identity":
            rd._append_terminal_rows(
                ledger,
                rd._failed_terminal_rows(
                    execution, eff_placement, rec_ts, id_err,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return rd.CollectResult("failed", term, tid, br, 1, id_err)
        if id_err is not None:
            ledger.append(rd._unknown_submitted_row(execution, eff_placement, rec_ts, id_err, sample_ref=term, branch=br))
            return rd.CollectResult("failed", term, tid, br, None, id_err)
        rd._append_terminal_rows(
            ledger,
            [
                rd._terminal_receipt_row(
                    execution, eff_placement, rec_ts, "completed", "pushed",
                    exit_code=0, sample_ref=term, branch=br, commit=commit_sha,
                ),
                rd._worker_release_row(execution, eff_placement, rec_ts, sample_ref=term, reason="codex_cloud_released"),
            ],
        )
        return rd.CollectResult("pushed", term, tid, br, 0, "pushed", commit_sha)


_ORIG_SYMS.update(
    {
        name: obj
        for name, obj in list(globals().items())
        if callable(obj) and getattr(obj, "__module__", None) == __name__
    }
)
