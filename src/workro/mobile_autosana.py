"""Public-safe, fail-closed adapter for external mobile acceptance runs.

Invokes an external acceptance runner script (``autosana-run.sh``, not part of
this repository) only for explicitly opted-in, non-PHI repositories after all
policy, runner-file, and API-key-file metadata checks pass.

Zero credential reads: the API key file is checked exclusively with ``os.stat``
(without following symlinks) for regular-file status and exact mode ``0600``;
the adapter never opens, reads, or logs the key file.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Optional, Tuple, Union

from .schema import unique_object

RUNNER_ENV_VAR: str = "WORKRO_AUTOSANA_RUNNER"
ALLOWED_DATA_LEVELS: FrozenSet[str] = frozenset({"normal", "public"})
REQUIRED_API_KEY_MODE: int = 0o600
DEFAULT_TIMEOUT_S: float = 300.0
MAX_TIMEOUT_S: float = 3600.0
MAX_OUTPUT_BYTES: int = 262144

URL_REDACTED_PLACEHOLDER: str = "[REDACTED_URL]"
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>)\]}]*", re.IGNORECASE)

EXIT_CODE_REASONS: Mapping[int, str] = MappingProxyType({
    0: "pass",
    1: "flow_failed",
    2: "wait_timeout",
    3: "api_or_pending_error",
    4: "config_or_arg_error",
    5: "pre_upload_check_failed",
    6: "local_lock_held",
    7: "pending_run_unterminated",
})


def strip_urls_from_text(text: str) -> Tuple[str, int]:
    """Replace any http/https URL in ``text`` with a fixed redaction token."""
    cleaned, count = _HTTP_URL_RE.subn(URL_REDACTED_PLACEHOLDER, text)
    return cleaned, count


def strip_urls_from_value(value: Any) -> Tuple[Any, int]:
    """Recursively strip http/https URLs from JSON-like values and dict keys."""
    if isinstance(value, str):
        return strip_urls_from_text(value)
    if isinstance(value, Mapping):
        total = 0
        cleaned_dict: Dict[str, Any] = {}
        for raw_key, raw_item in value.items():
            key_str = raw_key if isinstance(raw_key, str) else str(raw_key)
            clean_key, key_count = strip_urls_from_text(key_str)
            clean_item, item_count = strip_urls_from_value(raw_item)
            total += key_count + item_count
            if clean_key in cleaned_dict:
                suffix = 2
                while f"{clean_key}#{suffix}" in cleaned_dict:
                    suffix += 1
                clean_key = f"{clean_key}#{suffix}"
            cleaned_dict[clean_key] = clean_item
        return cleaned_dict, total
    if isinstance(value, (list, tuple)):
        total = 0
        cleaned_items: List[Any] = []
        for item in value:
            clean_item, item_count = strip_urls_from_value(item)
            total += item_count
            cleaned_items.append(clean_item)
        return cleaned_items, total
    return value, 0


def contains_http_url(value: Any) -> bool:
    """Return True if any string or mapping key inside ``value`` has an http/https URL."""
    if isinstance(value, str):
        return _HTTP_URL_RE.search(value) is not None
    if isinstance(value, Mapping):
        for key, item in value.items():
            if contains_http_url(str(key)) or contains_http_url(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(contains_http_url(item) for item in value)
    return False


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_value(item) for item in value]
    return value


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _is_nonneg_strict_int(value: Any) -> bool:
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class MobileAcceptResult:
    """Immutable structured result of a mobile acceptance run or refusal."""

    passed: bool
    reason: str
    exit_code: Optional[int] = None
    verdict: Optional[str] = None
    passed_count: Optional[int] = None
    failed_count: Optional[int] = None
    error_count: Optional[int] = None
    actions: Optional[int] = None
    run_status: Optional[str] = None
    summary: Optional[Mapping[str, Any]] = None
    timed_out: bool = False
    refused: bool = False
    urls_stripped: int = 0

    def __post_init__(self) -> None:
        for field_val in (self.reason, self.verdict, self.run_status, self.summary):
            if field_val is not None and contains_http_url(field_val):
                raise ValueError("MobileAcceptResult must not contain http or https URLs")

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable dict with all http/https URLs stripped."""
        raw: Dict[str, Any] = {
            "passed": self.passed,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "verdict": self.verdict,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "error_count": self.error_count,
            "actions": self.actions,
            "run_status": self.run_status,
            "summary": _thaw_value(self.summary) if self.summary is not None else None,
            "timed_out": self.timed_out,
            "refused": self.refused,
            "urls_stripped": self.urls_stripped,
        }
        cleaned, _ = strip_urls_from_value(raw)
        return cleaned


def serialize_result(result: MobileAcceptResult) -> str:
    """Serialize ``result`` to JSON after verifying zero http/https URLs remain."""
    payload = result.to_dict()
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if contains_http_url(encoded):
        raise ValueError("serialized mobile acceptance result contains an http/https URL")
    return encoded


def persist_result(path: Union[str, os.PathLike[str]], result: MobileAcceptResult) -> Path:
    """Persist a sanitized ``MobileAcceptResult`` atomically without following symlinks."""
    try:
        dest_str = os.fspath(path)
    except TypeError as exc:
        raise ValueError("destination path must be a valid path") from exc
    if type(dest_str) is not str or not dest_str or "\x00" in dest_str:
        raise ValueError("destination path must be a non-empty NUL-free string")
    dest = Path(dest_str)
    if dest.is_symlink():
        raise ValueError("refusing to persist result to a symlink")
    encoded = serialize_result(result) + "\n"
    parent = dest.parent
    fd, tmp_name = tempfile.mkstemp(prefix=".mobile-autosana-", suffix=".tmp", dir=str(parent))
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        if dest.is_symlink():
            raise ValueError("refusing to persist result to a symlink")
        os.replace(tmp_name, dest)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


def _refuse(reason: str) -> MobileAcceptResult:
    return MobileAcceptResult(passed=False, reason=reason, exit_code=None, refused=True)


def _coerce_path_str(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    try:
        path_str = os.fspath(raw)
    except TypeError:
        return None
    if type(path_str) is not str or not path_str or path_str != path_str.strip() or "\x00" in path_str:
        return None
    return path_str


def validate_repo_policy(repo_policy: Any) -> Optional[str]:
    """Validate repo policy fail-closed; return refusal reason or None when allowed."""
    if not isinstance(repo_policy, Mapping):
        return "policy_invalid"
    if repo_policy.get("local_only") is not False:
        return "policy_local_only"
    data_level = repo_policy.get("data_level")
    if type(data_level) is not str or data_level not in ALLOWED_DATA_LEVELS:
        return "policy_restricted_data"
    if "repo_class" in repo_policy:
        repo_class = repo_policy.get("repo_class")
        if type(repo_class) is not str or repo_class != "normal":
            return "policy_restricted_data"
    if repo_policy.get("allow_mobile_autosana") is not True:
        return "policy_opt_in_missing"
    return None


def validate_runner_path(
    runner_path: Union[str, os.PathLike[str], None] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve and validate the external runner path; return ``(path, refusal_reason)``."""
    if runner_path is None:
        environ = os.environ if env is None else env
        raw_path: Any = environ.get(RUNNER_ENV_VAR)
    else:
        raw_path = runner_path
    path_str = _coerce_path_str(raw_path)
    if path_str is None:
        return None, "runner_missing"
    try:
        st = os.stat(path_str, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None, "runner_missing"
    except OSError:
        return None, "runner_unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, "runner_symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "runner_not_regular_file"
    if st.st_mode & stat.S_IWOTH:
        return None, "runner_world_writable"
    if not (st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)) or not os.access(path_str, os.X_OK):
        return None, "runner_not_executable"
    return path_str, None


def validate_api_key_path(api_key_path: Union[str, os.PathLike[str], None]) -> Optional[str]:
    """Validate API key file via ``os.stat`` only; never open, read, or log the key."""
    path_str = _coerce_path_str(api_key_path)
    if path_str is None:
        return "api_key_missing"
    try:
        st = os.stat(path_str, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return "api_key_missing"
    except OSError:
        return "api_key_stat_error"
    if stat.S_ISLNK(st.st_mode):
        return "api_key_symlink"
    if not stat.S_ISREG(st.st_mode):
        return "api_key_not_regular_file"
    if stat.S_IMODE(st.st_mode) != REQUIRED_API_KEY_MODE:
        return "api_key_bad_mode"
    return None


def _validate_timeout(timeout_s: Any) -> Optional[float]:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        return None
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0.0 or val > MAX_TIMEOUT_S:
        return None
    return val


def _validate_runner_args(runner_args: Any) -> Optional[List[str]]:
    if isinstance(runner_args, (str, bytes, bytearray)) or not isinstance(runner_args, Sequence):
        return None
    validated: List[str] = []
    for item in runner_args:
        if type(item) is not str or "\x00" in item:
            return None
        validated.append(item)
    return validated


def _validate_env(env: Any) -> Tuple[Optional[Dict[str, str]], bool]:
    if env is None:
        return None, True
    if not isinstance(env, Mapping):
        return None, False
    cleaned: Dict[str, str] = {}
    for k, v in env.items():
        if type(k) is not str or type(v) is not str or "\x00" in k or "\x00" in v:
            return None, False
        cleaned[k] = v
    return cleaned, True


def _validate_cwd(cwd: Any) -> Tuple[Optional[str], bool]:
    if cwd is None:
        return None, True
    path_str = _coerce_path_str(cwd)
    if path_str is None or not os.path.isdir(path_str):
        return None, False
    return path_str, True


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _parse_last_json_summary(stdout: str) -> Optional[Dict[str, Any]]:
    last_line: Optional[str] = None
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped:
            last_line = stripped
            break
    if last_line is None:
        return None
    try:
        parsed = json.loads(
            last_line,
            object_pairs_hook=unique_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        return None
    if type(parsed) is not dict:
        return None
    return parsed


def _build_result_from_run(exit_code: int, stdout: str) -> MobileAcceptResult:
    raw_summary = _parse_last_json_summary(stdout)
    sanitized_summary: Optional[Dict[str, Any]] = None
    frozen_summary: Optional[Mapping[str, Any]] = None
    urls_stripped = 0
    verdict: Optional[str] = None
    passed_count: Optional[int] = None
    failed_count: Optional[int] = None
    error_count: Optional[int] = None
    actions: Optional[int] = None
    run_status: Optional[str] = None

    if raw_summary is not None:
        sanitized_summary, urls_stripped = strip_urls_from_value(raw_summary)
        frozen_summary = _freeze_value(sanitized_summary)
        raw_verdict = sanitized_summary.get("verdict")
        if type(raw_verdict) is str:
            verdict = raw_verdict
        raw_passed = sanitized_summary.get("passed")
        if _is_nonneg_strict_int(raw_passed):
            passed_count = raw_passed
        raw_failed = sanitized_summary.get("failed")
        if _is_nonneg_strict_int(raw_failed):
            failed_count = raw_failed
        raw_error = sanitized_summary.get("error")
        if _is_nonneg_strict_int(raw_error):
            error_count = raw_error
        raw_actions = sanitized_summary.get("actions")
        if _is_nonneg_strict_int(raw_actions):
            actions = raw_actions
        raw_status = sanitized_summary.get("run_status")
        if type(raw_status) is str:
            run_status = raw_status

    if exit_code != 0:
        reason = EXIT_CODE_REASONS.get(exit_code, "unknown_exit_code")
        return MobileAcceptResult(
            passed=False,
            reason=reason,
            exit_code=exit_code,
            verdict=verdict,
            passed_count=passed_count,
            failed_count=failed_count,
            error_count=error_count,
            actions=actions,
            run_status=run_status,
            summary=frozen_summary,
            urls_stripped=urls_stripped,
        )

    if sanitized_summary is None:
        return MobileAcceptResult(
            passed=False,
            reason="invalid_summary_json",
            exit_code=0,
        )

    is_pass = (
        verdict == "pass"
        and type(sanitized_summary.get("failed")) is int
        and sanitized_summary.get("failed") == 0
        and type(sanitized_summary.get("error")) is int
        and sanitized_summary.get("error") == 0
    )
    return MobileAcceptResult(
        passed=is_pass,
        reason="pass" if is_pass else "verdict_mismatch",
        exit_code=0,
        verdict=verdict,
        passed_count=passed_count,
        failed_count=failed_count,
        error_count=error_count,
        actions=actions,
        run_status=run_status,
        summary=frozen_summary,
        urls_stripped=urls_stripped,
    )


def run_mobile_acceptance(
    repo_policy: Mapping[str, Any],
    api_key_path: Union[str, os.PathLike[str], None],
    *,
    runner_path: Union[str, os.PathLike[str], None] = None,
    runner_args: Sequence[str] = (),
    timeout_s: float = DEFAULT_TIMEOUT_S,
    cwd: Optional[Union[str, os.PathLike[str]]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> MobileAcceptResult:
    """Validate policy, runner, and key metadata fail-closed, then execute the runner."""
    policy_err = validate_repo_policy(repo_policy)
    if policy_err is not None:
        return _refuse(policy_err)

    eff_timeout = _validate_timeout(timeout_s)
    if eff_timeout is None:
        return _refuse("invalid_timeout")

    validated_args = _validate_runner_args(runner_args)
    if validated_args is None:
        return _refuse("invalid_args")

    child_env, env_ok = _validate_env(env)
    if not env_ok:
        return _refuse("invalid_env")

    resolved_cwd, cwd_ok = _validate_cwd(cwd)
    if not cwd_ok:
        return _refuse("invalid_cwd")

    resolved_runner, runner_err = validate_runner_path(runner_path, env=child_env)
    if runner_err is not None or resolved_runner is None:
        return _refuse(runner_err or "runner_missing")

    key_err = validate_api_key_path(api_key_path)
    if key_err is not None:
        return _refuse(key_err)

    argv: List[str] = [resolved_runner, *validated_args]
    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=resolved_cwd,
            env=child_env,
            start_new_session=True,
        )
    except OSError:
        return MobileAcceptResult(passed=False, reason="runner_exec_error", exit_code=None)

    try:
        out_b, _err_b = proc.communicate(timeout=eff_timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        return MobileAcceptResult(
            passed=False,
            reason="runner_timeout",
            exit_code=None,
            timed_out=True,
        )

    if out_b and len(out_b) > MAX_OUTPUT_BYTES:
        out_b = out_b[-MAX_OUTPUT_BYTES:]
    stdout = out_b.decode("utf-8", errors="replace") if out_b else ""
    return _build_result_from_run(proc.returncode, stdout)
