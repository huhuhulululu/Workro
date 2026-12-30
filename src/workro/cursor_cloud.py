"""Shared cloud placement adapter (cursor_cloud and claude_cloud) over a dispatch script and git ls-remote."""
from __future__ import annotations
import base64, contextlib, dataclasses, hashlib, hmac, http.client, json, math, os, pathlib, re, secrets, signal, stat, subprocess, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from . import accept, accept_policy, exec_local, host_reservations, lane_contract, ledger as _ledger, load_telemetry, policy, preflight_gate, remote_adapter, remote_dispatch, rule_bundle, vm_adapter
from .schema import unique_object
PLACEMENT, SUBMIT_POINT, DEFAULT_POLL_S, DEFAULT_WAIT_TIMEOUT_S = "cursor_cloud", "cursor_cloud_dispatch_invoked", 15.0, remote_dispatch.DEFAULT_COLLECT_TIMEOUT_S
MAX_RETRIES_PER_NODE, SAMPLE_PREFIX, DEFAULT_SAMPLE_LINE = 3, "真实样本：", "真实样本：不涉及，代码任务，无真机数据"
MAX_TASK_LEN = 48
CLAUDE_ATTEMPT_TRAILER_KEY, CLAUDE_CLOUD_CLEANUP_SIGNAL, _SIGTERM_GRACE_S = "Workro-Attempt-UUID", "SIGTERM", 1.5
_CLAUDE_PRE_SUBMIT_CODES = frozenset({16})
# Pauses between the at most three tries of one git read before the submit or of a delivered branch.
_PRE_SUBMIT_READ_PAUSES_S, _LS_NO_ANSWER, _FETCH_NO_ANSWER = (2.0, 5.0), "cursor_precheck_ls_remote_failed", "cursor_fetch_failed"
# Exit code for a Claude CLI that was launched but gave no unique session id: the submit may have happened.
CLAUDE_AMBIGUOUS_SUBMIT_CODE = 17
# reconcile_claude_cloud status for an ambiguous attempt whose lease holds the slot until its UUID branch is collected.
CLAUDE_HELD_STATUS = "unknown_submitted"
_CLAUDE_EXTRA_EXIT_REASONS: Mapping[int, str] = {16: "claude_cloud_unavailable", CLAUDE_AMBIGUOUS_SUBMIT_CODE: "claude_cloud_submit_ambiguous"}
_TRAILER_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):[ \t]+(.+)$")


class _SigTermReceived(BaseException):
    """Internal control-flow signal raised when SIGTERM arrives during claude_cloud cleanup-aware wait."""
_HTTP_ERR_RES: Mapping[int, re.Pattern] = {
    3: re.compile(r"\A额度或计费类拒绝（HTTP (\d{3}) (.*)）：不要去开按量计费，换模型或改用 Claude 云端\Z"),
    4: re.compile(r"\A认证失败（HTTP (\d{3}) (.*)）\Z"),
    5: re.compile(r"\A接口返回 HTTP (\d{3}) (.*)\Z"),
    8: re.compile(r"\A被限流（HTTP (\d{3}) (.*)），稍后重试\Z"),
}
_HTTP_CODE_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z", re.ASCII)
_AGENT_ID_RE, _BARE_UNINVOLVED_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"), re.compile(r"^不涉及[：:，,。；;、\s-]*$")
_EXIT_REASONS: Mapping[int, str] = {2: "cursor_cloud_env", 3: "cursor_cloud_quota", 4: "cursor_cloud_auth", 5: "cursor_cloud_http", 6: "cursor_cloud_not_json", 7: "cursor_cloud_missing_id", 8: "cursor_cloud_rate_limit", 9: "cursor_cloud_network", 64: "cursor_cloud_usage", 65: "cursor_cloud_secret_shape", 66: "cursor_cloud_egress_gate"}
# vendor/legacy/scripts/cloud/cursor-dispatch.sh:68,160-188,356-429,652-662 reject usage with 64.
# Lines 454, 686-688 and 538 reject secret-shaped input with 65 before opener.open at line 573.
# Line 206 rejects egress with 66 before the send phase, which only propagates 65 of these codes (736).
_CURSOR_PRE_SUBMIT_CODES = frozenset({64, 65, 66})
_CURSOR_REFUSED_CODE = 10
_RETRYABLE_CODES, _SYS_SYMLINKS = frozenset({8}), frozenset({"/tmp", "/var", "/etc"})
# Claude CLI uses USER to locate the subscription login in the macOS Keychain.
_ENV_ALLOW = frozenset({"PATH", "HOME", "USER", "TMPDIR", "WORKRO_CONFIG_DIR", "LANG", "LC_ALL", "LC_CTYPE", "LC_COLLATE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC", "LC_TIME"})
_CURSOR_CFG_ENV_MAP: Tuple[Tuple[str, str], ...] = (
    ("key_file", "WORKRO_CURSOR_API_KEY_FILE"),
    ("repo_policy", "WORKRO_REPO_POLICY"),
    ("cloud_lane_file", "WORKRO_CLOUD_LANE_FILE"),
    ("policy_required", "WORKRO_POLICY_REQUIRED"),
)
_POLICY_REQUIRED_TOKEN_RE = re.compile(
    r"^(?:[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)?|/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/?)$",
    re.ASCII,
)
_CURSOR_ENV_TOKEN_RE = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]{0,63}\Z", re.ASCII)
_valid_poll_s, _valid_sha = (lambda v: type(v) in (int, float) and math.isfinite(v) and 0 < v <= 3600.0), (lambda raw: s if (s := accept._normalize_git_sha(raw)) and s.strip("0") else None)
_valid_agent_id = lambda v: type(v) is str and ".." not in v and bool(_AGENT_ID_RE.fullmatch(v)) and not exec_local._contains_sensitive_ledger_value(v)
_valid_cursor_model = lambda m: exec_local._is_canonical_str(m) and m.lower().startswith(("composer", "grok")) and "fast" not in m.lower()
_CLOUD_ROWS = {"cursor_cloud": ("cursor", "cursor_cloud", "cursor_cloud_dispatch_invoked", ""), "claude_cloud": ("claude", "claude_cloud", "claude_cloud_dispatch_invoked", "claude-cloud")}
_CLAUDE_ALIAS = frozenset({"sonnet", "opus", "haiku", "opusplan", "sonnet[1m]", "opus[1m]", "haiku[1m]", "opusplan[1m]"})
def _claude_catalog():
    models = policy.load_catalog_models()
    return frozenset(m for m in models if isinstance(m, str) and m.startswith("claude-")) if models else frozenset()
def _claude_disabled(config_dir=None):
    banned = set(exec_local.FORBIDDEN_MODELS)
    doc = policy.load_json_config("routing.json", config_dir=config_dir)
    if not isinstance(doc, dict) or (raw := doc.get("disabled_models")) is None: return banned
    if not isinstance(raw, list): return None
    for item in raw:
        name = item.get("model") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name.strip(): return None
        banned.add(name.strip().lower())
    return banned
def _valid_claude_model(m, config_dir=None) -> bool:
    """Accept catalog claude-* ids and claude CLI aliases; reject unknown, fast, and disabled ids."""
    if not exec_local._is_canonical_str(m) or any(ch.isspace() for ch in m): return False
    low, banned = m.lower(), _claude_disabled(config_dir)
    if banned is None or low != m or low in banned or "fast" in low: return False
    return low in _CLAUDE_ALIAS or m in _claude_catalog()
_has_sample_line = lambda text: any(ln.startswith(SAMPLE_PREFIX) and (r := ln[len(SAMPLE_PREFIX):].strip()) and not _BARE_UNINVOLVED_RE.fullmatch(r) for ln in text.splitlines()[:20])
_clean_env = lambda base=None: {k: v for k, v in (os.environ if base is None else base).items() if k in _ENV_ALLOW and type(v) is str and "\x00" not in v}
def _child_env(base=None, *, scrub_anthropic: bool = False, config_dir=None, state_dir=None):
    """Allowlisted child env. claude_cloud also drops every ANTHROPIC_* name so only the subscription is used."""
    src = os.environ if base is None else base
    env = {k: v for k, v in src.items() if k in _ENV_ALLOW and type(v) is str and "\x00" not in v and not (scrub_anthropic and k.upper().startswith("ANTHROPIC_"))}
    if config_dir is not None and (raw_cfg := os.fspath(config_dir)) and "\x00" not in raw_cfg:
        env["WORKRO_CONFIG_DIR"] = os.path.abspath(os.path.expanduser(raw_cfg))
    if state_dir is not None and (raw_sd := os.fspath(state_dir)) and "\x00" not in raw_sd:
        # Explicit assignment: WORKRO_STATE_DIR is not allowlisted, so a parent value cannot redirect the receipt.
        env["WORKRO_STATE_DIR"] = os.path.abspath(os.path.expanduser(raw_sd))
    return env
def _cursor_child_env(cfg: Mapping[str, Any], base=None) -> Dict[str, str]:
    """Allowlisted child env for cursor_cloud plus the four explicitly configured variables only.

    Boundary note (C3): cursor_cloud.py confines these four variables strictly to the
    configured cursor_cloud dispatch child (never git or claude_cloud children), and
    vendored cursor-dispatch.sh immediately unsets WORKRO_CURSOR_API_KEY_FILE after
    reading it into C_KEY_FILE so downstream children (egress-gate.sh / jq, grep, git)
    do not inherit the key file path.
    """
    env = _clean_env(base)
    for cfg_key, env_key in _CURSOR_CFG_ENV_MAP:
        val = cfg.get(cfg_key)
        if type(val) is str and val and "\x00" not in val:
            env[env_key] = val
    return env
def _cursor_redact_literals(cfg: Mapping[str, Any], *extra: Optional[str]) -> Tuple[str, ...]:
    out: List[str] = []
    for item in (*extra, cfg.get("key_file"), cfg.get("repo_policy"), cfg.get("cloud_lane_file")):
        if isinstance(item, str) and item:
            out.append(item)
            try:
                rp = os.path.realpath(item)
            except (OSError, ValueError, UnicodeError):
                rp = ""
            if rp and rp != item:
                out.append(rp)
    return tuple(dict.fromkeys(out))
_git_env = lambda home, ceiling: {**_clean_env(), **accept._GIT_ISOLATION_ENV, "GIT_NO_LAZY_FETCH": "1", "HOME": home, "TMPDIR": home, "GIT_CEILING_DIRECTORIES": ceiling}
_wrap_git_runner = lambda fn: None if fn is None else (lambda argv, **kw: (r.returncode, r.stdout, r.stderr) if isinstance((r := fn(argv, **kw)), exec_local.CommandResult) else r)
_CRED_REFUSE_ERRORS = frozenset({"tmpdir_inside_repo", "invalid_push_credential", "push_credential_host_mismatch"})
def _remote_git_opts(url: str, push_cred, home: str, ceiling: str, forbidden: Sequence[str]) -> Tuple[Tuple[str, ...], Dict[str, str], Optional[str]]:
    if push_cred is None: return (), _git_env(home, ceiling), None
    cred, err = accept.parse_push_credential(push_cred, forbidden_roots=forbidden, push_url=url)
    git_env, env_err = (None, err or "invalid_push_credential") if (err or cred is None) else accept._push_git_env(home, cred)
    if env_err or cred is None or git_env is None: return (), {}, (err or "invalid_push_credential")
    return ("-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"), {**git_env, "TMPDIR": home, "GIT_CEILING_DIRECTORIES": ceiling}, None
def _path_owned(path: str, owned_files: Sequence[str]) -> bool:
    lit, err = accept._validate_git_literal_path(path)
    if err or not lit or not accept.path_within_owned_files(lit, owned_files): return False
    segs = tuple(lit.split("/"))
    return any((np := accept._validate_owned_pattern(pat)[0]) is not None and accept._literal_path_matches_pattern(segs, tuple(np.split("/"))) for pat in owned_files)
def _valid_script(raw: Any, check_exec: bool, *, tag: str = "cursor") -> Tuple[Optional[str], Optional[str]]:
    bad, not_exec = f"invalid_{tag}_dispatch_script", f"{tag}_dispatch_script_not_executable"
    try: script = remote_adapter.validate_entry_path(raw)
    except ValueError: return None, bad
    syms = accept._symlink_ancestors(script) if (os.path.isabs(script) and not exec_local._contains_secret_shape(script)) else None
    if syms is None or any(s not in _SYS_SYMLINKS or os.path.realpath(s) != f"/private{s}" for s in syms): return None, bad
    try: st = os.lstat(script)
    except OSError: return (None, not_exec) if check_exec else (script, None)
    if not stat.S_ISREG(st.st_mode): return None, bad
    return (None, not_exec) if (check_exec and (not (st.st_mode & 0o111) or not os.access(script, os.X_OK))) else (script, None)
def _path_within_roots(path: str, roots: Sequence[str]) -> bool:
    p = os.path.realpath(os.path.abspath(path))
    for r in roots:
        if not r:
            continue
        rr = os.path.realpath(os.path.abspath(r))
        try:
            if os.path.commonpath([p, rr]) == rr:
                return True
        except ValueError:
            continue
    return False
def _in_repo(path: str, roots: Sequence[str] = ()) -> bool:
    p = os.path.realpath(os.path.abspath(path))
    return _ledger._is_inside_git_work_tree(p) or _path_within_roots(p, roots) or any(os.path.isfile(d / "HEAD") and os.path.isdir(d / "objects") for d in (pathlib.Path(p), *pathlib.Path(p).parents))
def _is_encodable_path_str(raw: Any) -> bool:
    if type(raw) is not str or "\x00" in raw:
        return False
    try:
        raw.encode("utf-8")
        os.fsencode(raw)
    except (UnicodeEncodeError, ValueError):
        return False
    return True
def _state_dir_roots(state_dir=None) -> Tuple[str, ...]:
    roots: List[str] = []
    if state_dir is not None and isinstance(state_dir, (str, os.PathLike)):
        raw = os.fspath(state_dir)
        if isinstance(raw, str):
            raw = raw.strip()
            if raw and _is_encodable_path_str(raw):
                roots.append(os.path.realpath(os.path.abspath(os.path.expanduser(raw))))
    env_sd = (os.environ.get("WORKRO_STATE_DIR") or "").strip()
    if env_sd and _is_encodable_path_str(env_sd):
        roots.append(os.path.realpath(os.path.abspath(os.path.expanduser(env_sd))))
    roots.append(os.path.realpath(os.path.abspath(os.path.join(os.path.expanduser("~"), ".local", "state", "workro"))))
    return tuple(dict.fromkeys(roots))
def _valid_cursor_path(raw: Any, *, field: str, require_private: bool, repo_roots: Sequence[str], state_roots: Sequence[str]) -> Tuple[Optional[str], Optional[str]]:
    """Validate a cursor_cloud path from config without opening the file."""
    prefix = f"cursor_{field}"
    bad = f"invalid_{prefix}"
    if type(raw) is not str or not raw or raw != raw.strip() or not _is_encodable_path_str(raw) or "\\" in raw or _ledger.has_disallowed_control_or_format_char(raw) or any(ch.isspace() and ch != " " for ch in raw):
        return None, bad
    if not os.path.isabs(raw):
        return None, f"{prefix}_not_absolute"
    if raw.endswith("/") or any(s in (".", "..") for s in raw.split("/")) or exec_local._contains_secret_shape(raw):
        return None, bad
    try:
        syms = accept._symlink_ancestors(raw)
    except (UnicodeEncodeError, ValueError, OSError):
        return None, bad
    if syms is None:
        return None, bad
    try:
        if syms or os.path.islink(raw):
            return None, f"{prefix}_symlink"
        st = os.lstat(raw)
    except FileNotFoundError:
        return None, f"{prefix}_missing"
    except (UnicodeEncodeError, ValueError):
        return None, bad
    except OSError:
        return None, f"{prefix}_unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, f"{prefix}_symlink"
    if stat.S_ISDIR(st.st_mode):
        return None, f"{prefix}_is_dir"
    if not stat.S_ISREG(st.st_mode):
        return None, f"{prefix}_not_regular"
    if _path_within_roots(raw, state_roots):
        return None, f"{prefix}_in_state_dir"
    if _in_repo(raw, repo_roots):
        return None, f"{prefix}_in_repo"
    if require_private:
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None, f"{prefix}_wrong_owner"
        if stat.S_IMODE(st.st_mode) != 0o600:
            return None, f"{prefix}_permissions"
    return raw, None
def _valid_policy_required(raw: Any) -> Optional[str]:
    """Validate space-separated repo-policy.json entry names without control chars or shell globs."""
    if type(raw) is not str or not raw or len(raw) > 4096 or "\x00" in raw or _ledger.has_disallowed_control_or_format_char(raw) or any(ch.isspace() and ch != " " for ch in raw) or exec_local._contains_secret_shape(raw):
        return None
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return None
    tokens = [tok for tok in raw.split(" ") if tok]
    if not tokens or any(len(tok) > 256 or ".." in tok or any(s in (".", "..") for s in tok.split("/")) or not _POLICY_REQUIRED_TOKEN_RE.fullmatch(tok) for tok in tokens):
        return None
    return raw
def _valid_cursor_env_token(raw: Any) -> bool:
    return (
        type(raw) is str
        and ".." not in raw
        and bool(_CURSOR_ENV_TOKEN_RE.fullmatch(raw))
        and not exec_local._contains_secret_shape(raw)
    )
def _valid_cursor_environments(raw: Any) -> Optional[Dict[str, str]]:
    """Validate optional cursor_cloud.environments mapping lane id to environment name."""
    if type(raw) is not dict:
        return None
    out: Dict[str, str] = {}
    for lane_id, env_name in raw.items():
        if not _valid_cursor_env_token(lane_id) or not _valid_cursor_env_token(env_name):
            return None
        out[lane_id] = env_name
    return out
_unsafe_tmpdir = lambda roots=(): any(_in_repo(c, roots) for c in (tempfile.gettempdir(), os.environ.get("TMPDIR"), os.environ.get("TEMP"), os.environ.get("TMP")) if c)
def _unlink_quiet(*paths: Optional[str]) -> None:
    for p in paths:
        with contextlib.suppress(FileNotFoundError): p and os.unlink(p)
def is_rate_limit_receipt(event: Mapping[str, Any]) -> bool:
    return (
        event.get("type") == "receipt" and event.get("placement") in _CLOUD_ROWS
        and event.get("state") == "before_submit_point" and event.get("status") == "backpressure"
        and event.get("exit_code") in _RETRYABLE_CODES
    )


def _prior_retries(events: Sequence[Mapping[str, Any]], node_id: str) -> int:
    return sum(1 for event in events if event.get("node") == node_id and is_rate_limit_receipt(event))


def has_inflight_claim(state_dir, task_id, node_id):
    claim = os.path.join(state_dir, "cursor_claims", exec_local._safe_segment(task_id), exec_local._safe_segment(node_id), "in-flight.json")
    try:
        os.lstat(claim)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _meta_path(state_dir: str, task_id: str, node_id: str, attempt_id: int) -> str:
    p = os.path.join(state_dir, "cursor_meta", exec_local._safe_segment(task_id), exec_local._safe_segment(node_id), f"attempt-{attempt_id}.json")
    if not exec_local._is_within_dir(p, state_dir): raise exec_local.ExecLocalError("cursor meta escapes state_dir", code="path_escapes_state_dir")
    return p
def load_cursor_cloud_config(config_dir=None, *, require_script: bool = True, check_exec: bool = False, config_key: str = "cursor_cloud", state_dir=None, _validate_cursor_env: bool = True) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Load cursor_cloud or claude_cloud settings strictly from WORKRO_CONFIG_DIR/local-exec.json."""
    tag = "claude" if config_key == "claude_cloud" else "cursor"
    try: doc = exec_local._read_regular_json(policy.resolve_config_dir(config_dir) / "local-exec.json", missing_code="missing_exec_config", invalid_code="invalid_exec_config")
    except exec_local.ExecLocalError as exc: return None, exc.code
    cc, cfg = doc.get(config_key), {"dispatch_script": None, "base": None, "wait_timeout_s": DEFAULT_WAIT_TIMEOUT_S, "poll_s": DEFAULT_POLL_S}
    if config_key == "cursor_cloud":
        cfg.update({"key_file": None, "repo_policy": None, "cloud_lane_file": None, "policy_required": None, "environments": {}})
    if cc is None: return (None, f"missing_{tag}_cloud_config") if require_script else (cfg, None)
    if type(cc) is not dict: return None, "invalid_exec_config"
    if (raw_s := cc.get("dispatch_script")) not in (None, ""):
        cfg["dispatch_script"], serr = _valid_script(raw_s, check_exec, tag=tag)
        if serr: return None, serr
    elif require_script: return None, f"missing_{tag}_dispatch_script"
    for key, fn, ec in (("base", lambda v: v if remote_dispatch._valid_tok(v) else None, f"invalid_{tag}_base"), ("wait_timeout_s", lambda v: float(v) if remote_dispatch._valid_wait_timeout(v) else None, "invalid_wait_timeout_s"), ("poll_s", lambda v: float(v) if _valid_poll_s(v) else None, "invalid_poll_s")):
        if (raw := cc.get(key)) is not None:
            if (val := fn(raw)) is None: return None, ec
            cfg[key] = val
    if config_key == "cursor_cloud" and "environments" in cc:
        if (val_envs := _valid_cursor_environments(cc["environments"])) is None:
            return None, "invalid_cursor_environment"
        cfg["environments"] = val_envs
    if config_key == "cursor_cloud" and _validate_cursor_env:
        raw_repos = doc.get("repos")
        if raw_repos is not None and (type(raw_repos) is not dict or any(not _is_encodable_path_str(v) for v in raw_repos.values())):
            return None, "invalid_exec_config"
        repo_roots = tuple(v for v in (raw_repos or {}).values() if v)
        state_roots = _state_dir_roots(state_dir)
        for field, priv in (("key_file", True), ("repo_policy", False), ("cloud_lane_file", False)):
            if (raw_p := cc.get(field)) is not None:
                val_p, perr = _valid_cursor_path(raw_p, field=field, require_private=priv, repo_roots=repo_roots, state_roots=state_roots)
                if perr: return None, perr
                cfg[field] = val_p
        if (raw_req := cc.get("policy_required")) is not None:
            if (val_req := _valid_policy_required(raw_req)) is None:
                return None, "invalid_cursor_policy_required"
            cfg["policy_required"] = val_req
    if config_key == "claude_cloud":
        cleanup_sig = cc["cleanup_signal"] if "cleanup_signal" in cc else CLAUDE_CLOUD_CLEANUP_SIGNAL
        deadline_s = cc["deadline_s"] if "deadline_s" in cc else cfg["wait_timeout_s"]
        ok_live, _ = lane_contract.lane_may_go_live({"deadline_s": deadline_s, "cleanup_signal": cleanup_sig})
        if not ok_live: return None, "invalid_claude_lane_contract"
        cfg["cleanup_signal"], cfg["deadline_s"] = cleanup_sig, float(deadline_s)
    return cfg, None



def review_environments(config_dir=None) -> Optional[Dict[str, str]]:
    """Return the named environment of each Cursor lane, or None when no Cursor review can be started."""
    cfg, _ = load_cursor_cloud_config(config_dir, _validate_cursor_env=False)
    return None if cfg is None else cfg["environments"]


class _CursorDispatchConfig(NamedTuple):
    settings: Optional[Dict[str, Any]]
    config_error: Optional[str]
    preflight_error: Optional[str]


def _cursor_key_size_refusal(path: str) -> Optional[str]:
    """Measure the validated key file through a descriptor without reading any bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parts = pathlib.Path(path).parts
    try:
        parent_fd = os.open(parts[0], flags | os.O_DIRECTORY)
        try:
            for part in parts[1:-1]:
                child_fd = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = child_fd
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)
    except OSError:
        return "cursor_key_file_unreadable"
    if not stat.S_ISREG(st.st_mode):
        return "cursor_key_file_not_regular"
    if st.st_uid != os.getuid():
        return "cursor_key_file_wrong_owner"
    if stat.S_IMODE(st.st_mode) != 0o600:
        return "cursor_key_file_permissions"
    return "cursor_key_file_too_short" if st.st_size < 8 else None


def _load_cursor_dispatch_config(config_dir=None, *, check_exec: bool, state_dir) -> _CursorDispatchConfig:
    cfg, err = load_cursor_cloud_config(config_dir, check_exec=check_exec, state_dir=state_dir)
    if cfg is None:
        return _CursorDispatchConfig(None, err, None)
    for field in ("key_file", "repo_policy", "cloud_lane_file"):
        if cfg[field] is None:
            return _CursorDispatchConfig(cfg, None, f"cursor_{field}_not_configured")
    return _CursorDispatchConfig(cfg, None, _cursor_key_size_refusal(cfg["key_file"]))


def _compose_prompt(dispatch: exec_local.DispatchRecord, handover, node, events) -> str:
    assert not remote_dispatch._is_restricted(handover, node, events, dispatch.node_id), "cursor_cloud requires normal data_level"
    return dispatch.spec_text if _has_sample_line(dispatch.spec_text) else f"{DEFAULT_SAMPLE_LINE}\n\n{dispatch.spec_text}"


_CURSOR_IDENTITY_NAME = remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_NAME
_CURSOR_IDENTITY_EMAIL = remote_dispatch.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL
_CURSOR_IDENTITY_LINE = f"MANDATORY neutral git identity (author and committer): `{_CURSOR_IDENTITY_NAME} <{_CURSOR_IDENTITY_EMAIL}>`."
_CURSOR_IDENTITY_INSTRUCTIONS = "\n".join((
    "Cursor Cloud git identity instructions:",
    f"- {_CURSOR_IDENTITY_LINE}",
    f'- Configure git identity BEFORE creating any commit: `git config user.name "{_CURSOR_IDENTITY_NAME}" && git config user.email "{_CURSOR_IDENTITY_EMAIL}"`',
    f'- Commit using explicit neutral author and committer identity: `git -c user.name="{_CURSOR_IDENTITY_NAME}" -c user.email="{_CURSOR_IDENTITY_EMAIL}" commit -m "<message>"`',
    "- NEVER add `Co-Authored-By:` trailers or any personal name/email to commits or files.",
    f"- Verify BEFORE pushing: `git log -1 --format='%an <%ae> | %cn <%ce>'` must show ONLY `{_CURSOR_IDENTITY_NAME} <{_CURSOR_IDENTITY_EMAIL}> | {_CURSOR_IDENTITY_NAME} <{_CURSOR_IDENTITY_EMAIL}>`.",
))


def _append_cursor_identity_instructions(text: str) -> str:
    """Append neutral git identity instructions once for Cursor cloud implementation writers."""
    if _CURSOR_IDENTITY_LINE in text:
        return text
    base = text.rstrip("\n")
    return f"{base}\n\n{_CURSOR_IDENTITY_INSTRUCTIONS}\n" if base else f"{_CURSOR_IDENTITY_INSTRUCTIONS}\n"
def _parse_dispatch_stdout(stdout: str, expected_branch: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if not (lines := [ln.strip() for ln in stdout.splitlines() if ln.strip()]): return None, None, "missing_cursor_output"
    kv: Dict[str, str] = {}
    for tok in lines[-1].split():
        k, sep, v = tok.partition("=")
        if not (sep and k and v) or kv.setdefault(k, v) != v: return None, None, "invalid_cursor_output"
    aid, br, url = kv.get("agent"), kv.get("branch"), kv.get("url")
    if not aid or not _valid_agent_id(aid): return None, None, ("missing_cursor_agent" if not aid else "invalid_cursor_agent")
    if not br or br != expected_branch or not accept._is_valid_branch_name(br) or exec_local._contains_sensitive_ledger_value(br): return aid, None, ("missing_cursor_branch" if not br else "invalid_cursor_branch")
    return (aid, None, ("missing_cursor_url" if not url else "invalid_cursor_url")) if (not url or not url.startswith(("https://", "http://")) or any(ord(c) < 33 for c in url)) else (aid, br, None)
def _claude_acceptance_commands(dispatch: exec_local.DispatchRecord, handover, node) -> Tuple[Tuple[str, ...], Optional[str]]:
    """Explicit handover acceptance commands for a Claude writer, picked like the remote header (node first, verify_commands before acceptance)."""
    if dispatch.node_type == "review": return (), None
    pick = lambda k: (node.get(k) if isinstance(node, Mapping) and node.get(k) else None) or (handover.get(k) if isinstance(handover, Mapping) and handover.get(k) else None)
    for key in ("verify_commands", "acceptance"):
        raw = pick(key)
        if raw is None: continue
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or any(not isinstance(v, str) for v in raw): return (), "invalid_verify_commands"
        cmds = tuple(v.strip() for v in raw if v.strip())
        if any("\x00" in c or "\n" in c or "\r" in c or exec_local._contains_secret_shape(c) for c in cmds): return (), "invalid_verify_commands"
        if cmds: return cmds, None
    return (), None
CLOUD_ASK_FILE = "CLOUD_ASK.md"
CLAUDE_ASK_PARAGRAPH = (
    f"If you cannot complete the task, write your question to {CLOUD_ASK_FILE} at the repository root, "
    "commit only that file with the required attempt trailer, push the branch, and stop. "
    f"{CLOUD_ASK_FILE} is the one file allowed outside the listed files, and only for a question. "
    "The acceptance-before-push rule applies only to a completed task."
)
CLAUDE_BASE_FAILURE_PARAGRAPH = (
    "If an acceptance command fails, run the same command on the base commit without any change for this task "
    "(for a revision, the commit before the first commit of this task). If it fails there in the same way, "
    "the changes for this task cannot be the cause, and the task does not ask you to make it pass, push the "
    "finished work, and name the command and its failure in the body of your last commit message, in a paragraph "
    "above the trailer. Never change a test or a file outside the listed files because of such a failure. "
    "Such a failure is not a reason to stop with a question; a question is only for a task that cannot be finished."
)
def _claude_ask_pointer(branch: str, commit_sha: str) -> Tuple[List[str], bool]:
    """Fixed pointer ask_lines for an ask-only branch; (lines, adopted). Branch and SHA come from git, never writer text.

    The branch is adopted only when the whole pointer line, full branch name and full SHA, passes ledger validation
    unchanged as one ask line. Otherwise the line names the SHA only: the branch is never split, truncated or redacted.
    """
    line = f"question in {CLOUD_ASK_FILE} on branch {branch} at {commit_sha}"
    try:
        _ledger._validate_dict_against_schema({"ask_lines": [line]}, _ledger._FIELD_SCHEMAS)
    except _ledger.LedgerError:
        return [f"question in {CLOUD_ASK_FILE} at {commit_sha}; branch name too long or fails ledger validation, not recorded"], False
    return [line], True
def _claude_spec_document(dispatch: exec_local.DispatchRecord, start_sha: str, branch: str, prompt: str, *, attempt_uuid: Optional[str] = None, acceptance: Sequence[str] = (), write_files: Optional[Sequence[str]] = None, ask_route: bool = False) -> str:
    sample = DEFAULT_SAMPLE_LINE.split("：", 1)[-1]
    goal = prompt + (
        "\n\nAcceptance commands (run each from the repository root before pushing; all must pass, with the one exception below the list):\n"
        + "\n".join(f"- {c}" for c in acceptance)
        + f"\n\n{CLAUDE_BASE_FAILURE_PARAGRAPH}"
        if acceptance
        else ""
    )
    if ask_route and dispatch.node_type == "implement":
        # Keep acceptance adjacent to the goal. Without commands, keep the
        # goal, question instructions and trailer together below the sample.
        if preflight_gate.WRITER_SELF_CHECK_BLOCK not in goal:
            if not acceptance and goal.startswith(SAMPLE_PREFIX):
                header, _, body = goal.partition("\n")
                goal = preflight_gate.append_writer_self_check(header) + "\n" + body.lstrip("\n")
            else:
                goal = preflight_gate.append_writer_self_check(goal).rstrip("\n")
        goal = f"{goal}\n\n{CLAUDE_ASK_PARAGRAPH}"
    goal = f"{goal}\n\nCommit trailer (required): {CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}" if attempt_uuid else goal
    doc: Dict[str, Any] = {"repo": dispatch.target_repo_key, "model": dispatch.model, "sample": sample, "base": start_sha, "branch_out": branch, "goal": goal, "write": list(dispatch.owned_files if write_files is None else write_files), "agent": "claude"}
    if acceptance:
        doc["acceptance"] = list(acceptance)
    if attempt_uuid:
        doc["attempt_uuid"] = attempt_uuid
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
def _parse_claude_stdout(stdout: str, expected_branch: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Read dispatch.sh JSON. The write result is the pushed branch, not stdout prose."""
    if not (lines := [ln.strip() for ln in stdout.splitlines() if ln.strip()]): return None, None, "missing_claude_output"
    try: obj = json.loads(lines[-1])
    except json.JSONDecodeError: return None, None, "invalid_claude_output"
    if type(obj) is not dict: return None, None, "invalid_claude_output"
    aid, br = obj.get("dispatch_id"), obj.get("branch")
    if not isinstance(aid, str) or not aid or not _valid_agent_id(aid): return None, None, ("missing_claude_agent" if not aid else "invalid_claude_agent")
    if not isinstance(br, str) or not br or br != expected_branch or not accept._is_valid_branch_name(br) or exec_local._contains_sensitive_ledger_value(br): return aid, None, ("missing_claude_branch" if not isinstance(br, str) or not br else "invalid_claude_branch")
    return aid, br, None
def _failure_reason(rc: int, stderr: str, *, redact_literals: Sequence[str] = (), prefix: str = "cursor_cloud") -> str:
    b = (_CLAUDE_EXTRA_EXIT_REASONS.get(rc) if prefix == "claude_cloud" else None) or (
        "cursor_cloud_refused" if (prefix == "cursor_cloud" and rc == _CURSOR_REFUSED_CODE) else _EXIT_REASONS.get(rc, "cursor_cloud_nonzero_after_submit")
    )
    if prefix != "cursor_cloud" and b.startswith("cursor_cloud"): b = prefix + b[len("cursor_cloud"):]
    if rc == 9:
        return b
    pats = (_HTTP_ERR_RES[3], _HTTP_ERR_RES[4], _HTTP_ERR_RES[5]) if (prefix == "cursor_cloud" and rc == _CURSOR_REFUSED_CODE) else ((p,) if (p := _HTTP_ERR_RES.get(rc)) is not None else ())
    if pats and (lines := [ln.rstrip("\r") for ln in stderr.split("\n") if ln.strip()]):
        for pat in pats:
            if (m := pat.fullmatch(lines[-1])) is not None:
                code = m.group(2) if (_HTTP_CODE_RE.fullmatch(m.group(2)) and not any(p.search(m.group(2)) for _, p in _ledger._SENSITIVE_PATTERNS)) else "unknown"
                return f"{b}: HTTP {m.group(1)} {code}"
    return f"{b}: {t}" if (t := remote_dispatch._scrub_stderr_tail(stderr, redact_literals)) else b
def _pg_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except OSError:
        return False
def _terminate_process_group(proc: subprocess.Popen, grace_s: float = _SIGTERM_GRACE_S) -> None:
    """Send SIGTERM to a child process group, wait briefly for cleanup, then SIGKILL if still alive."""
    pgid = proc.pid
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGTERM)
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
    deadline = time.monotonic() + max(0.0, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pg_alive(pgid):
            break
        time.sleep(0.01)
    if proc.poll() is None or _pg_alive(pgid):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            proc.kill()
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline:
            if proc.poll() is not None and not _pg_alive(pgid):
                break
            time.sleep(0.01)
    with contextlib.suppress(Exception):
        proc.communicate(timeout=1.0)
def _run_script(argv: Sequence[str], timeout: float, runner, script_id: Optional[Tuple[int, int]] = None, env: Optional[Mapping[str, str]] = None, *, sigterm_cleanup: bool = False) -> Tuple[Optional[int], str, str, Optional[str]]:
    env, trim = (_clean_env() if env is None else dict(env)), (lambda raw: raw if len(raw) <= 4096 else ((s := raw[-4096:]).split("\n", 1)[1] if "\n" in s else (s.split(None, 1)[1] if any(c.isspace() for c in s) else "[redacted]")))
    try:
        if runner is not None:
            res = exec_local._invoke_runner(runner, argv, cwd=None, env=env, timeout=timeout); return res.returncode, res.stdout or "", trim(res.stderr or ""), None
        if _valid_script(argv[0], True)[1] or (script_id is not None and ((st := os.lstat(argv[0])).st_dev, st.st_ino) != script_id): return None, "", "", "entry_exec_failed"
        if not sigterm_cleanup:
            proc = subprocess.run(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=timeout, check=False)
            return (None, "", "", "output_too_large") if len(proc.stdout) > remote_adapter.DEFAULT_MAX_OUTPUT_BYTES else (proc.returncode, proc.stdout.decode(), trim(proc.stderr.decode(errors="replace")), None)
        is_main = threading.current_thread() is threading.main_thread()
        prev_handler = None
        child: Optional[subprocess.Popen] = None
        def _on_sigterm(_signum, _frame):
            raise _SigTermReceived()
        if is_main:
            prev_handler = signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            child = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
            out_b, err_b = child.communicate(timeout=timeout)
            return (None, "", "", "output_too_large") if len(out_b) > remote_adapter.DEFAULT_MAX_OUTPUT_BYTES else (child.returncode, out_b.decode(), trim(err_b.decode(errors="replace")), None)
        except subprocess.TimeoutExpired:
            if is_main:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if child is not None:
                _terminate_process_group(child)
            return None, "", "", "timeout"
        except _SigTermReceived:
            if is_main:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if child is not None:
                _terminate_process_group(child)
            return None, "", "", "sigterm"
        finally:
            if child is not None and child.poll() is None:
                if is_main:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                _terminate_process_group(child)
            if is_main and prev_handler is not None:
                signal.signal(signal.SIGTERM, prev_handler)
    except Exception as exc:
        return None, "", "", ("invalid_utf8" if isinstance(exc, UnicodeDecodeError) else "timeout" if isinstance(exc, subprocess.TimeoutExpired) else ("entry_exec_failed" if exec_local._is_pre_exec_os_error(exc) else "exec_error") if isinstance(exc, OSError) else "runner_error")
def _read_once(read, no_answer: str, timeout: float): return read(timeout)


def _reread_before(deadline: float, mono: Callable[[], float], slp: Callable[[float], None]):
    """Repeat a missing read. Only repeats get the extra arguments and a reduced timeout."""
    def reread(read, no_answer: str, timeout: float, **retry_kwargs):
        result = read(timeout)
        for pause in _PRE_SUBMIT_READ_PAUSES_S:
            if result[-1] != no_answer or mono() + pause >= deadline:
                break
            slp(pause)
            if (left := deadline - mono()) <= 0:
                break
            result = read(min(timeout, left), **retry_kwargs)
        return result

    return reread


class _DeliveryUnanswered(Exception):
    """No try of a read of the delivered branch had an answer, so nothing is known about the delivery."""


def _reread_delivery(deadline: float, mono: Callable[[], float], slp: Callable[[float], None]):
    """Repeat like _reread_before, but raise when the last try has no answer either.

    An exception cannot be taken for a reason or be remembered as a decision about a head.
    """
    reread = _reread_before(deadline, mono, slp)

    def answered(read, no_answer: str, timeout: float):
        def retry_timeout():
            # Scratch setup and git init also spend the repeat's budget.
            left = deadline - mono()
            if left <= 0:
                raise _DeliveryUnanswered(no_answer)
            return min(timeout, left)

        result = reread(read, no_answer, timeout, retry_timeout=retry_timeout)
        if result[-1] == no_answer:
            raise _DeliveryUnanswered(no_answer)
        return result

    return answered


def _git_read_timeout(per_try: float, **kw) -> float:
    rt = kw.get("retry_timeout")
    return rt() if rt is not None else per_try


def _reread_git_read(reread, timeout, read_fn):
    """read_fn(cmd_timeout) -> (payload, err) with err None or _FETCH_NO_ANSWER when git gave no usable answer."""

    def read(per_try, **kw):
        return read_fn(_git_read_timeout(per_try, **kw))

    got = reread(read, _FETCH_NO_ANSWER, timeout)
    if got[-1] == _FETCH_NO_ANSWER:
        return None, _FETCH_NO_ANSWER
    return got[0], None


def _read_commit_message(run, bare: str, commit_sha: str, reread, timeout: float) -> Tuple[Optional[str], Optional[str]]:
    def read(cmd_t):
        res, err = run("-C", bare, "cat-file", "-p", commit_sha, _git_timeout=cmd_t)
        # A blank line always ends the header of a commit; output without one was cut off.
        if err or res is None or res.returncode != 0 or "\n\n" not in res.stdout:
            return None, _FETCH_NO_ANSWER
        return res.stdout.split("\n\n", 1)[1], None

    return _reread_git_read(reread, timeout, read)


def _read_is_descendant(run, bare: str, base_sha: str, commit_sha: str, reread, timeout: float) -> Tuple[Optional[bool], Optional[str]]:
    def read(cmd_t):
        res, err = run("-C", bare, "merge-base", "--is-ancestor", base_sha, commit_sha, _git_timeout=cmd_t)
        # 1 is "no"; 128 is a base that the fetch of the task branch did not bring. Any other code is a git that broke off.
        if err or res is None or res.returncode not in (0, 1, 128):
            return None, _FETCH_NO_ANSWER
        return res.returncode == 0, None

    return _reread_git_read(reread, timeout, read)


def _read_diff_rows(run, bare: str, base_sha: str, commit_sha: str, reread, timeout: float) -> Tuple[Optional[List[Tuple[str, str, str, str]]], Optional[str]]:
    def read(cmd_t):
        res, err = run("-C", bare, "-c", "core.quotepath=off", "diff", "--raw", "-z", "--no-renames", f"{base_sha}..{commit_sha}", _git_timeout=cmd_t)
        if err or res is None or res.returncode != 0 or (res.stdout and not res.stdout.endswith("\x00")):
            return None, _FETCH_NO_ANSWER
        rows, perr = accept._parse_git_diff_raw_z(res.stdout)
        return (None, _FETCH_NO_ANSWER) if perr else (rows, None)

    return _reread_git_read(reread, timeout, read)


@contextlib.contextmanager
def _fetch_scratch_bare(
    git_cmd: str, url: str, fetch_args: Sequence[str], parent: str, prefix: str,
    repo_roots: Sequence[str], fn, timeout: float, *, push_credential=None, reread=_read_once,
):
    """Initialize a fresh scratch bare repo for each fetch try; clean up failed tries immediately."""
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if _in_repo(parent, repo_roots):
        yield None, None, None, None, "tmpdir_inside_repo"
        return
    ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
    init_failed = object()

    def attempt(t: float, *, retry_timeout: Optional[Callable[[], float]] = None):
        tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
        try:
            scratch = os.path.realpath(tmp.name)
            home, bare = os.path.join(scratch, "home"), os.path.join(scratch, "repo.git")
            os.mkdir(home, 0o700)
            os.mkdir(bare, 0o700)
            if _in_repo(scratch, repo_roots) or home == os.path.realpath(os.getcwd()):
                tmp.cleanup()
                return None, "tmpdir_inside_repo"
            cred_args, fetch_env, cred_err = _remote_git_opts(url, push_credential, home, scratch, (*repo_roots, scratch))
            if cred_err:
                tmp.cleanup()
                return None, cred_err
            init_argv = [git_cmd, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", "init", "--bare", "-q", bare]
            init = accept._invoke_runner(
                fn, init_argv, cwd=home, env=_git_env(home, scratch), timeout=retry_timeout() if retry_timeout else t,
            )
            fetch_timeout = retry_timeout() if retry_timeout else t
            if not ok(init):
                tmp.cleanup()
                return None, init_failed
            fetch_argv = [
                git_cmd, "-C", bare, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", "-c", "transfer.fsckObjects=true",
                *cred_args, "fetch", *fetch_args,
            ]
            res, err = accept._invoke_runner(fn, fetch_argv, cwd=home, env=fetch_env, timeout=fetch_timeout)
            if err or res is None or res.returncode != 0:
                tmp.cleanup()
                return None, _FETCH_NO_ANSWER
            return (tmp, bare, home, scratch), None
        except BaseException:
            tmp.cleanup()
            raise

    got, err = reread(attempt, _FETCH_NO_ANSWER, timeout)
    if err or got is None:
        yield None, None, None, None, ("cursor_fetch_failed" if (err is init_failed or err is None) else err)
        return
    tmp, bare, home, scratch = got
    try:
        def run(*a, _git_timeout=None):
            cmd_t = timeout if _git_timeout is None else _git_timeout
            return accept._invoke_runner(fn, [git_cmd, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", *a], cwd=home, env=_git_env(home, scratch), timeout=cmd_t)
        yield bare, home, scratch, run, None
    finally:
        tmp.cleanup()

def _poll_ls_remote(
    git_cmd: str, url: str, branch: str, git_runner, timeout: float, repo_roots: Sequence[str] = (), *,
    strict: bool = False, push_credential=None, retry_timeout: Optional[Callable[[], float]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    if _unsafe_tmpdir(repo_roots): return None, "tmpdir_inside_repo"
    fn, full_ref = _wrap_git_runner(git_runner), f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="workro-lsr-") as tmp:
        home = os.path.realpath(tmp)
        if _in_repo(home, repo_roots) or home == os.path.realpath(os.getcwd()): return None, "tmpdir_inside_repo"
        cred_args, git_env, cred_err = _remote_git_opts(url, push_credential, home, os.path.dirname(home), (*repo_roots, home))
        if cred_err: return None, cred_err
        if retry_timeout:
            timeout = retry_timeout()
        res, err = accept._invoke_runner(fn, [git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--", url, full_ref], cwd=home, env=git_env, timeout=timeout)
    if err or not res or res.returncode != 0: return None, ("cursor_precheck_ls_remote_failed" if strict else "ls_remote_failed")
    if not (raw_lines := [ln for ln in res.stdout.splitlines() if ln.strip()]): return None, None
    sha = _valid_sha(parts[0]) if (len(raw_lines) == 1 and len(parts := raw_lines[0].split("\t")) == 2 and parts[1] == full_ref) else None
    return (sha, None) if sha is not None else (None, "cursor_precheck_invalid_ref" if strict else None)
@contextlib.contextmanager
def _fetched_bare(
    git_cmd: str, url: str, branch: str, commit_sha: str, state_dir: str, repo_roots: Sequence[str],
    git_runner, timeout: float, *, push_credential=None, extra_fetch_args: Sequence[str] = (),
    reread=_read_once, reread_fetch=None,
):
    fn, parent = _wrap_git_runner(git_runner), os.path.join(state_dir, "cursor_scratch")
    fetch_args = ("--no-tags", *extra_fetch_args, "--", url, f"+refs/heads/{branch}:refs/heads/fetched")
    with _fetch_scratch_bare(
        git_cmd, url, fetch_args, parent, "bare-", repo_roots, fn, timeout, push_credential=push_credential,
        reread=reread if reread_fetch is None else reread_fetch,
    ) as (bare, home, scratch, run, ferr):
        if ferr or not bare or not run:
            yield None, None, None, None, (ferr or "cursor_fetch_failed"); return
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0

        def read_rev(cmd_t):
            rev = run("-C", bare, "rev-parse", "--verify", "refs/heads/fetched^{commit}", _git_timeout=cmd_t)
            sha = _valid_sha(rev[0].stdout.strip()) if ok(rev) else None
            return sha, (None if sha else _FETCH_NO_ANSWER)

        tip_sha, rev_err = _reread_git_read(reread, timeout, read_rev)
        if rev_err == _FETCH_NO_ANSWER:
            yield None, None, None, None, "cursor_fetch_failed"; return
        if tip_sha != commit_sha:
            yield None, None, None, None, "cursor_stale_head"; return
        yield bare, home, scratch, run, None
def _extract_attempt_uuid_trailers(commit_msg: str) -> Tuple[str, ...]:
    """Return all Workro-Attempt-UUID values from a commit message's trailing git trailer paragraph."""
    if not isinstance(commit_msg, str):
        return ()
    text = commit_msg.replace("\r\n", "\n").rstrip("\n")
    paragraphs = [p for p in re.split(r"\n[ \t]*\n+", text) if p.strip()]
    if len(paragraphs) < 2:
        return ()
    lines = [ln for ln in paragraphs[-1].splitlines() if ln.strip()]
    if not lines:
        return ()
    found: List[str] = []
    for ln in lines:
        if ln[0] in (" ", "\t"):
            continue
        m = _TRAILER_LINE_RE.fullmatch(ln)
        if m is None:
            return ()
        if m.group(1).lower() == CLAUDE_ATTEMPT_TRAILER_KEY.lower():
            found.append(m.group(2).strip())
    return tuple(found)
def _trailer_matches_attempt(commit_msg: str, expected_uuid: str) -> bool:
    vals = _extract_attempt_uuid_trailers(commit_msg)
    return len(vals) == 1 and bool(expected_uuid) and hmac.compare_digest(vals[0].lower(), expected_uuid.lower())
def _ls_remote_claude_branches(git_cmd: str, url: str, git_runner, timeout: float, repo_roots: Sequence[str] = (), *, push_credential=None) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    if _unsafe_tmpdir(repo_roots): return [], "tmpdir_inside_repo"
    fn = _wrap_git_runner(git_runner)
    with tempfile.TemporaryDirectory(prefix="workro-lsr-") as tmp:
        home = os.path.realpath(tmp)
        if _in_repo(home, repo_roots) or home == os.path.realpath(os.getcwd()): return [], "tmpdir_inside_repo"
        cred_args, git_env, cred_err = _remote_git_opts(url, push_credential, home, os.path.dirname(home), (*repo_roots, home))
        if cred_err: return [], cred_err
        res, err = accept._invoke_runner(fn, [git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--", url, "refs/heads/claude/*"], cwd=home, env=git_env, timeout=timeout)
    if err or not res or res.returncode != 0: return [], "ls_remote_failed"
    out: List[Tuple[str, str]] = []
    for raw_ln in res.stdout.splitlines():
        if not raw_ln.strip(): continue
        parts = raw_ln.split("\t")
        if len(parts) != 2 or not parts[1].startswith("refs/heads/claude/"): continue
        sha, cand_br = _valid_sha(parts[0]), parts[1][len("refs/heads/"):]
        if sha is None or cand_br in accept.PROTECTED_DEFAULT_BRANCHES or not accept._is_valid_branch_name(cand_br) or exec_local._contains_sensitive_ledger_value(cand_br):
            continue
        out.append((cand_br, sha))
    return out, None
def _inspect_claude_branch_trailer(git_cmd: str, url: str, branch: str, commit_sha: str, expected_uuid: str, state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float, *, push_credential=None, reread=_read_once) -> Tuple[bool, Optional[str]]:
    ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
    with _fetched_bare(git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout, push_credential=push_credential, extra_fetch_args=("--depth=1", "--filter=blob:none"), reread=reread) as (bare, _, _, run, ferr):
        if ferr: return False, ferr
        if not ok(cat := run("-C", bare, "cat-file", "-p", commit_sha)): return False, "cursor_fetch_failed"
        raw = cat[0].stdout
        if "\n\n" not in raw: return False, None
        return _trailer_matches_attempt(raw.split("\n\n", 1)[1], expected_uuid), None
def _verify_branch(git_cmd: str, url: str, branch: str, commit_sha: str, base_sha: str, owned_files: Sequence[str], state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float, *, push_credential=None, require_changes: bool = True, expected_attempt_uuid: Optional[str] = None, reread=_read_once) -> Optional[str]:
    with _fetched_bare(git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout, push_credential=push_credential, extra_fetch_args=("--filter=blob:none",), reread=reread) as (bare, _, _, run, ferr):
        if ferr: return ferr
        if expected_attempt_uuid is not None:
            msg, err = _read_commit_message(run, bare, commit_sha, reread, timeout)
            if err: return err
            if not _trailer_matches_attempt(msg, expected_attempt_uuid): return "claude_cloud_trailer_mismatch"
        descendant, err = _read_is_descendant(run, bare, base_sha, commit_sha, reread, timeout)
        if err: return err
        if not descendant: return "cursor_head_not_descendant"
        rows, err = _read_diff_rows(run, bare, base_sha, commit_sha, reread, timeout)
        if err: return err
        if not rows: return "cursor_empty_change" if require_changes else None
        if any(om not in accept.ALLOWED_GIT_FILE_MODES or nm not in accept.ALLOWED_GIT_FILE_MODES for om, nm, _, _ in rows): return "cursor_link_entry"
        return "cursor_out_of_scope" if any(accept._is_forbidden_git_config_path(p) or not _path_owned(p, owned_files) for _, _, _, p in rows) else None
def _diff_capturing_runner(git_runner, base_sha: str, commit_sha: str):
    """Pass each git call through unchanged and keep the raw result of _verify_branch's own last base..commit diff.

    A diff is only read again when the one before gave no usable answer, so the last one is the one that was judged.

    No git call is added, so every runner sequence sees the same calls as before.
    """
    inner, rng, seen = (_wrap_git_runner(git_runner) or accept.default_runner), f"{base_sha}..{commit_sha}", []
    def run(argv, **kw):
        is_diff = list(argv[-5:]) == ["diff", "--raw", "-z", "--no-renames", rng]
        if is_diff: seen.clear()
        raw = inner(argv, **kw)
        if is_diff: seen.append(raw)
        return raw
    return run, seen
_CLOUD_ASK_ADD_ROWS = frozenset({
    ("000000", "100644", "A", CLOUD_ASK_FILE),
    ("000000", "100755", "A", CLOUD_ASK_FILE),
})
_CO_AUTHORED_BY_LINE_RE = re.compile(r"^\s*Co-authored-by\s*:", re.IGNORECASE)
_CURSOR_API_BASE_ASSIGN_RE = re.compile(
    r'^[ \t]*C_API_BASE=(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([^\s"\'\r\n]+))(?:[ \t]+#.*)?[ \t]*$'
)
_CURSOR_STATUS_TIMEOUT_S = 5.0
_CURSOR_STATUS_MAX_BYTES = 1 << 20
_CURSOR_FINISHED_GRACE_S = 60.0
_CURSOR_ENDED_STATUSES = frozenset({"FINISHED", "ERROR", "CANCELLED", "EXPIRED"})
_CURSOR_TERMINAL_FAILURE_STATUSES = _CURSOR_ENDED_STATUSES - {"FINISHED"}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CURSOR_FINISHED_WITHOUT_MARKER_REASON = "cursor_finished_without_marker"
_CURSOR_FINISHED_WITHOUT_BRANCH_REASON = "cursor_finished_without_branch"


def _cursor_terminal_failure_reason(status: str) -> str:
    return f"cursor_cloud_agent_{status.lower()}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _cursor_task_marker(commit_msg: str, expected_task: str, *, allow_trailing_coauthor: bool = False) -> Optional[str]:
    """Return 'done' or 'ask' for an exact last-line Cursor-Task marker, or (when allowed) one followed only by Co-authored-by and blank lines."""
    if not isinstance(commit_msg, str) or not expected_task:
        return None
    # Drop the final line terminator while preserving any stored blank line.
    text = commit_msg.replace("\r\n", "\n").removesuffix("\n")
    if not text:
        return None
    done_line = f"Cursor-Task: {expected_task} done"
    ask_line = f"Cursor-Task: {expected_task} ask"
    lines = text.split("\n")
    last_line = lines[-1]
    if last_line == done_line:
        return "done"
    if last_line == ask_line:
        return "ask"
    if not allow_trailing_coauthor:
        return None
    idx = len(lines) - 1
    while idx >= 0 and (not lines[idx].strip() or _CO_AUTHORED_BY_LINE_RE.match(lines[idx])):
        idx -= 1
    if idx < 0:
        return None
    if lines[idx] == done_line:
        return "done"
    if lines[idx] == ask_line:
        return "ask"
    return None


def _extract_cursor_api_base(script_path: Optional[str]) -> Optional[str]:
    """Read the C_API_BASE assignment from the configured dispatch script text without executing it."""
    if not script_path:
        return None
    validated, err = _valid_script(script_path, False, tag="cursor")
    if err or not validated:
        return None
    fd = -1
    try:
        fd = os.open(validated, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _CURSOR_STATUS_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(_CURSOR_STATUS_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(raw) > _CURSOR_STATUS_MAX_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    base: Optional[str] = None
    for line in text.replace("\r\n", "\n").split("\n"):
        m = _CURSOR_API_BASE_ASSIGN_RE.match(line)
        if m is not None:
            base = m.group(1) or m.group(2) or m.group(3)
    if not base or any(ch.isspace() for ch in base) or _ledger.has_disallowed_control_or_format_char(base):
        return None
    try:
        parsed = urllib.parse.urlsplit(base)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or (parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS)
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.path not in ("", "/")
        or "?" in base
        or "#" in base
    ):
        return None
    return base.rstrip("/")


def _cursor_status_agent_id(
    events: Sequence[Mapping[str, Any]],
    execution: exec_local.ExecutionResult,
    branch: str,
) -> Optional[str]:
    """Return the current ledger submit's agent id when attempt, fence, and branch match this collect."""
    if (
        not execution.node_id
        or type(execution.attempt_id) is not int
        or type(execution.fence) is not int
        or not branch
    ):
        return None
    current = next(
        (
            ev
            for ev in reversed(events)
            if ev.get("type") == "submit"
            and ev.get("node") == execution.node_id
            and ev.get("placement") in (None, PLACEMENT)
            and ev.get("attempt") == execution.attempt_id
            and ev.get("fence") == execution.fence
            and ev.get("branch") == branch
            and ev.get("status") in (None, "submitted")
            and ev.get("state") in (None, "submitted")
        ),
        None,
    )
    if current is None:
        return None
    aid = current.get("sample_ref")
    return aid if _valid_agent_id(aid) else None


def _read_cursor_api_key_for_status(
    config_dir: Any,
    *,
    repo_roots: Sequence[str],
    state_roots: Sequence[str],
) -> Optional[str]:
    """Load the cursor_cloud key file lazily for status GET using the lane's regular/owner/0600 checks."""
    try:
        doc = exec_local._read_regular_json(
            policy.resolve_config_dir(config_dir) / "local-exec.json",
            missing_code="missing_exec_config",
            invalid_code="invalid_exec_config",
        )
    except exec_local.ExecLocalError:
        return None
    cc = doc.get("cursor_cloud")
    if type(cc) is not dict:
        return None
    raw_key_file = cc.get("key_file")
    if raw_key_file is None:
        return None
    val_p, perr = _valid_cursor_path(
        raw_key_file,
        field="key_file",
        require_private=True,
        repo_roots=repo_roots,
        state_roots=state_roots,
    )
    if perr or not val_p:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    parts = pathlib.Path(val_p).parts
    try:
        st0 = os.lstat(val_p)
        if stat.S_ISLNK(st0.st_mode) or not stat.S_ISREG(st0.st_mode):
            return None
        parent_fd = os.open(parts[0], flags | os.O_DIRECTORY)
        try:
            for part in parts[1:-1]:
                child_fd = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = child_fd
            fd = os.open(parts[-1], flags | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
            try:
                st = os.fstat(fd)
                if (
                    not stat.S_ISREG(st.st_mode)
                    or (hasattr(os, "getuid") and st.st_uid != os.getuid())
                    or stat.S_IMODE(st.st_mode) != 0o600
                    or st.st_ino != st0.st_ino
                    or st.st_dev != st0.st_dev
                    or st.st_size > 4096
                ):
                    return None
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    raw = fh.read(4097)
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(parent_fd)
        st2 = os.lstat(val_p)
        if (
            stat.S_ISLNK(st2.st_mode)
            or not stat.S_ISREG(st2.st_mode)
            or (hasattr(os, "getuid") and st2.st_uid != os.getuid())
            or stat.S_IMODE(st2.st_mode) != 0o600
            or st2.st_ino != st.st_ino
            or st2.st_dev != st.st_dev
        ):
            return None
        if len(raw) > 4096:
            return None
        key = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return key if len(key) >= 8 else None


def _json_echoes_secret(obj: Any, key: str, b64: str) -> bool:
    pending = [obj]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and (key in value or b64 in value):
            return True
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _fetch_cursor_agent_status(
    api_base: str,
    agent_id: str,
    *,
    config_dir: Any,
    repo_roots: Sequence[str],
    state_roots: Sequence[str],
    remaining: Optional[Callable[[], float]] = None,
) -> str:
    """Send one fixed GET <api_base>/v0/agents/<agent_id>; return an ended status, 'RUNNING', or 'error'."""
    if not _valid_agent_id(agent_id):
        return "error"
    key = _read_cursor_api_key_for_status(config_dir, repo_roots=repo_roots, state_roots=state_roots)
    if not key:
        return "error"
    b64 = base64.b64encode((key + ":").encode("utf-8")).decode("ascii")
    parsed = urllib.parse.urlparse(api_base)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or (parsed.scheme == "http" and parsed.hostname not in _LOOPBACK_HOSTS)
    ):
        return "error"
    url = f"{api_base}/v0/agents/{agent_id}"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", "Basic " + b64)
    handlers: List[Any] = [_NoRedirectHandler]
    if parsed.hostname in _LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        timeout = _CURSOR_STATUS_TIMEOUT_S if remaining is None else min(_CURSOR_STATUS_TIMEOUT_S, remaining())
        if timeout <= 0:
            return "error"
        with opener.open(req, timeout=timeout) as resp:
            length = resp.headers.get("Content-Length")
            expected = None
            if length is not None:
                if not re.fullmatch(r"[0-9]+", length):
                    return "error"
                expected = int(length)
                if expected > _CURSOR_STATUS_MAX_BYTES:
                    return "error"
            data = resp.read(_CURSOR_STATUS_MAX_BYTES)
            if expected is not None and len(data) != expected:
                return "error"
            # Without a declared length a full buffer could be a truncated prefix.
            if expected is None and len(data) == _CURSOR_STATUS_MAX_BYTES:
                return "error"
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(Exception):
            exc.close()
        return "error"
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError):
        return "error"
    if key.encode("utf-8") in data or b64.encode("ascii") in data:
        return "error"
    try:
        obj = json.loads(data.decode("utf-8"), parse_constant=accept._reject_json_constant, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return "error"
    if type(obj) is not dict:
        return "error"
    if _json_echoes_secret(obj, key, b64):
        return "error"
    resp_id = obj.get("id")
    resp_status = obj.get("status")
    if type(resp_id) is not str or type(resp_status) is not str:
        return "error"
    if resp_id != agent_id:
        return "error"
    if resp_status == "RUNNING" or resp_status in _CURSOR_ENDED_STATUSES:
        return resp_status
    return "error"


def _cursor_status_fn(cfg: Mapping[str, Any], agent_id: Optional[str], *, config_dir: Any, repo_roots: Sequence[str], state_dir: str) -> Optional[Callable[..., str]]:
    """Return the status question for one recorded agent, or None without an address or agent id."""
    api_base = _extract_cursor_api_base(cfg.get("dispatch_script")) if agent_id is not None else None
    if api_base is None:
        return None
    state_roots = _state_dir_roots(state_dir)

    def query(remaining: Optional[Callable[[], float]] = None) -> str:
        return _fetch_cursor_agent_status(api_base, agent_id, config_dir=config_dir, repo_roots=repo_roots,
                                          state_roots=state_roots, remaining=remaining)

    return query


def _review_agent_ended(status_fn, remaining: Callable[[], float]) -> bool:
    # urllib's timeout applies to individual socket operations. Bound the whole
    # question as well, even if headers and body each arrive within that timeout.
    ended = False

    def ask():
        nonlocal ended
        with contextlib.suppress(Exception):
            ended = status_fn(remaining) in _CURSOR_ENDED_STATUSES

    reader = threading.Thread(target=ask, daemon=True)
    try:
        reader.start()
    except RuntimeError:
        return False
    reader.join(max(0.0, min(_CURSOR_STATUS_TIMEOUT_S, remaining())))
    return False if reader.is_alive() else ended


def _inspect_cursor_branch(
    git_cmd: str, url: str, branch: str, commit_sha: str, base_sha: str, expected_task: str,
    owned_files: Sequence[str], state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float,
    *, push_credential=None, require_changes: bool = True, allow_trailing_coauthor: bool = False,
    reread=_read_once,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Inspect a stable cursor_cloud head in one blobless fetch; CLOUD_ASK.md content is never read."""
    with _fetched_bare(
        git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout,
        push_credential=push_credential, extra_fetch_args=("--filter=blob:none",), reread=reread,
    ) as (bare, _, _, run, ferr):
        if ferr:
            return ("refused" if ferr in _CRED_REFUSE_ERRORS else "failed"), ferr, None

        msg, err = _read_commit_message(run, bare, commit_sha, reread, timeout)
        if err:
            return "failed", err, None
        marker = _cursor_task_marker(msg, expected_task, allow_trailing_coauthor=allow_trailing_coauthor)
        trailing_marker = (
            None
            if (marker is not None or allow_trailing_coauthor)
            else _cursor_task_marker(msg, expected_task, allow_trailing_coauthor=True)
        )
        descendant, err = _read_is_descendant(run, bare, base_sha, commit_sha, reread, timeout)
        if err:
            return "failed", err, None
        if not descendant:
            # Fetching only the task ref can leave an off-base tip without the base object.
            return ("pending", None, trailing_marker) if marker is None else ("failed", "cursor_head_not_descendant", None)
        if marker == "ask":
            return "needs_human", None, None
        rows, err = _read_diff_rows(run, bare, base_sha, commit_sha, reread, timeout)
        if err:
            return "failed", err, None
        if any(row in _CLOUD_ASK_ADD_ROWS for row in rows):
            return "needs_human", None, None
        if marker != "done":
            return "pending", None, trailing_marker
        if not rows:
            return ("failed", "cursor_empty_change", None) if require_changes else ("pushed", None, None)
        if any(om not in accept.ALLOWED_GIT_FILE_MODES or nm not in accept.ALLOWED_GIT_FILE_MODES for om, nm, _, _ in rows):
            return "failed", "cursor_link_entry", None
        if any(accept._is_forbidden_git_config_path(p) or not _path_owned(p, owned_files) for _, _, _, p in rows):
            return "failed", "cursor_out_of_scope", None
        return "pushed", None, None


def _ask_only_diff(seen: Sequence[Any]) -> bool:
    """True when the one captured diff is exactly one added regular CLOUD_ASK.md. File content is never read."""
    if len(seen) != 1: return False
    raw = seen[0]
    res, err = accept._invoke_runner(lambda argv, **kw: raw, ("diff",))
    if err or res is None or res.returncode != 0 or not res.stdout.endswith("\x00"): return False
    rows, perr = accept._parse_git_diff_raw_z(res.stdout)
    return not perr and len(rows) == 1 and rows[0] in _CLOUD_ASK_ADD_ROWS
def _resolve_rework_base_spec(dispatch: exec_local.DispatchRecord, events: Sequence[Mapping[str, Any]], expected_br: str) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Identify rework dispatches (attempt >= 2) from ledger reject/receipt only; return (is_rework, prior_branch, receipt_sha, err)."""
    if dispatch.attempt_id < 2 or not (disp_sha := _valid_sha(dispatch.base_sha)): return False, None, None, None
    rej = next((e for e in reversed(events) if e.get("node") == dispatch.node_id and e.get("type") == "reject" and e.get("reason") == "review_rework" and (type(e.get("attempt")) is not int or e["attempt"] < dispatch.attempt_id)), None)
    comp_rec = next((e for e in reversed(events) if e.get("node") == dispatch.node_id and e.get("type") == "receipt" and e.get("status") == "completed" and type(e.get("attempt")) is int and 1 <= e["attempt"] < dispatch.attempt_id and _valid_sha(e.get("commit")) == disp_sha), None)
    if rej is not None:
        receipt_sha = _valid_sha(rej.get("commit"))
        if not receipt_sha or receipt_sha != disp_sha: return True, None, None, "rework_base_moved"
        prior_att = rej["attempt"] if (type(rej.get("attempt")) is int and 1 <= rej["attempt"] < dispatch.attempt_id) else (dispatch.attempt_id - 1)
    elif comp_rec is not None:
        receipt_sha = _valid_sha(comp_rec.get("commit"))
        if not receipt_sha or receipt_sha != disp_sha: return True, None, None, "rework_base_moved"
        prior_att = comp_rec["attempt"]
    else:
        return False, None, None, None
    rec_br = None
    for ev_type in ("receipt", "submit"):
        ev = next((e for e in reversed(events) if e.get("node") == dispatch.node_id and e.get("type") == ev_type and e.get("attempt") == prior_att and isinstance(e.get("branch"), str) and e["branch"] and (ev_type == "submit" or (e.get("status") == "completed" and _valid_sha(e.get("commit")) == receipt_sha))), None)
        if ev is not None: rec_br = ev["branch"]; break
    rework_br = rec_br if rec_br is not None else f"workro/{remote_dispatch._cloud_task(dispatch.task_id, prior_att)}"
    if rework_br == expected_br or rework_br in accept.PROTECTED_DEFAULT_BRANCHES or not remote_dispatch.is_valid_task_branch(rework_br) or not remote_dispatch._valid_tok(rework_br) or exec_local._contains_sensitive_ledger_value(rework_br) or "\x00" in rework_br or exec_local._contains_secret_shape(rework_br):
        return True, None, None, "rework_base_moved"
    return True, rework_br, receipt_sha, None
def _verify_rework_base(git_cmd: str, url: str, branch: str, receipt_sha: str, state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float, *, expected_rules_digest: Optional[str] = None, push_credential=None, reread=_read_once) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    tip_sha, tip_err = reread(lambda t: _poll_ls_remote(git_cmd, url, branch, git_runner, t, repo_roots, strict=True, push_credential=push_credential), _LS_NO_ANSWER, timeout)
    if tip_err in _CRED_REFUSE_ERRORS: return None, None, tip_err
    if tip_err or not tip_sha: return None, None, "rework_base_moved"
    ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
    blob_filter = f"--filter=blob:limit={rule_bundle.MAX_RULE_BYTES + 1}"
    fetch_args = ("--depth=1", blob_filter) if tip_sha == receipt_sha else (blob_filter,)
    # Rework dispatch may retry the fetch but verifies the fetched tip only once.
    with _fetched_bare(
        git_cmd, url, branch, tip_sha, state_dir, repo_roots, git_runner, timeout,
        push_credential=push_credential, extra_fetch_args=fetch_args, reread_fetch=reread,
    ) as (bare, home, scratch, run, ferr):
        if ferr in _CRED_REFUSE_ERRORS: return None, None, ferr
        if ferr: return None, None, "rework_base_moved"
        if tip_sha != receipt_sha:
            if not ok(run("-C", bare, "rev-parse", "--verify", f"{receipt_sha}^{{commit}}")): return None, None, "rework_base_moved"
            if not ok(rt := run("-C", bare, "rev-parse", "--verify", f"{receipt_sha}^{{tree}}")) or not (receipt_tree := _valid_sha(rt[0].stdout.strip())): return None, None, "rework_base_moved"
            if not ok(run("-C", bare, "merge-base", "--is-ancestor", receipt_sha, tip_sha)): return None, None, "rework_base_moved"
            if not ok(lg := run("-C", bare, "log", "--format=%H %T %P", f"{receipt_sha}..{tip_sha}")): return None, None, "rework_base_moved"
            lines = [ln.strip() for ln in lg[0].stdout.splitlines() if ln.strip()]
            if not lines: return None, None, "rework_base_moved"
            commits: Dict[str, Tuple[str, ...]] = {}
            for ln in lines:
                toks = ln.split()
                if len(toks) < 3: return None, None, "rework_base_moved"
                cid, tid = _valid_sha(toks[0]), _valid_sha(toks[1])
                parents = tuple(_valid_sha(p) for p in toks[2:])
                if not cid or not tid or tid != receipt_tree or any(p is None for p in parents) or cid in commits: return None, None, "rework_base_moved"
                commits[cid] = tuple(p for p in parents if p is not None)
            allowed = set(commits) | {receipt_sha}
            if tip_sha not in commits or any(p not in allowed for ps in commits.values() for p in ps):
                return None, None, "rework_base_moved"
        verified_digest, rules_err = rule_bundle.verify_git_commit_rules(
            bare, tip_sha, expected_rules_digest,
            runner=_wrap_git_runner(git_runner), git_cmd=git_cmd, cwd=home, env=_git_env(home, scratch), timeout=timeout,
        )
        if rules_err or not verified_digest:
            return None, None, (rules_err or rule_bundle.RULES_UNREADABLE_REASON)
        return tip_sha, verified_digest, None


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

    def remaining():
        return deadline - mono()

    def read_head():
        timeout = min(accept.DEFAULT_CMD_TIMEOUT_S, max(1.0, remaining()))
        return _poll_ls_remote(git_cmd, url, br, git_runner, timeout, repo_roots, push_credential=push_credential)

    while True:
        sha, poll_err = remote_dispatch.read_past_missing(
            read_head, pause_s=poll_s, deadline=deadline, mono=mono, slp=slp,
        )
        if poll_err == remote_dispatch.COLLECT_READ_EXPIRED: return None, None
        if poll_err: return None, poll_err
        if sha == start_sha: sha = None
        if sha is not None and sha == prev_sha: return sha, None
        rem = remaining()
        if rem <= 0: return None, None
        if sha is None and status_fn is not None:
            if _review_agent_ended(status_fn, remaining):
                # A later ended answer cannot move this end: the clock only goes forward.
                deadline = min(deadline, mono() + _CURSOR_FINISHED_GRACE_S)
            rem = remaining()
            if rem <= 0:
                return None, None
        prev_sha = sha
        slp(min(poll_s, rem))


def _poll_cursor_branch(
    git_cmd: str, url: str, br: str, base_sha: str, expected_task: str, stale_shas: Sequence[str],
    owned_files: Sequence[str], state_dir: str, repo_roots: Sequence[str], git_runner,
    timeout_s: float, poll_s: float, mono: Callable[[], float], slp: Callable[[float], None],
    *, push_credential=None, require_changes: bool = True,
    status_fn: Optional[Callable[[], str]] = None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """Poll until a stable head carries the task's done/ask marker or adds CLOUD_ASK.md, else wait until timeout."""
    orig_deadline = mono() + timeout_s
    finished_deadline: Optional[float] = None
    absent_finished_deadline: Optional[float] = None
    absent_finished_grace_end: Optional[float] = None
    prev_sha: Optional[str] = None
    stale_set = set(stale_shas)
    pending_shas: Dict[str, Optional[str]] = {}
    completed_shas = set()
    def active_deadline() -> float:
        deadlines = [orig_deadline]
        if finished_deadline is not None:
            deadlines.append(finished_deadline)
        if absent_finished_deadline is not None:
            deadlines.append(absent_finished_deadline)
        return min(deadlines)
    def read_head(until: float) -> Tuple[Optional[str], Optional[str]]:
        return remote_dispatch.read_past_missing(
            lambda: _poll_ls_remote(git_cmd, url, br, git_runner, min(accept.DEFAULT_CMD_TIMEOUT_S, max(1.0, until - mono())), repo_roots, push_credential=push_credential),
            pause_s=poll_s, deadline=until, mono=mono, slp=slp,
        )
    def inspect(head: str, until: float, **kw) -> Tuple[str, Optional[str], Optional[str]]:
        try:
            return _inspect_cursor_branch(
                git_cmd, url, br, head, base_sha, expected_task, owned_files,
                state_dir, repo_roots, git_runner, accept.DEFAULT_CMD_TIMEOUT_S,
                push_credential=push_credential, require_changes=require_changes,
                reread=_reread_delivery(until, mono, slp), **kw,
            )
        except _DeliveryUnanswered:
            return "refused", _FETCH_NO_ANSWER, None
    def timed_out() -> Tuple[str, Optional[str], Optional[str]]:
        return "timeout", None, (_CURSOR_FINISHED_WITHOUT_MARKER_REASON if finished_deadline is not None else None)
    seen_absent = False
    saw_branch = False
    while True:
        cur_deadline = active_deadline()
        sha, poll_err = read_head(cur_deadline)
        if poll_err == remote_dispatch.COLLECT_READ_EXPIRED: return timed_out()
        if poll_err: return "refused", None, poll_err
        if sha is None:
            if seen_absent and status_fn is not None and finished_deadline is None and absent_finished_deadline is None and (cur_deadline - mono()) > 1e-9:
                try:
                    agent_status = status_fn()
                except Exception:
                    agent_status = "error"
                if agent_status in _CURSOR_TERMINAL_FAILURE_STATUSES:
                    fresh_sha, fresh_err = read_head(cur_deadline)
                    if fresh_err == remote_dispatch.COLLECT_READ_EXPIRED: return timed_out()
                    if fresh_err:
                        return "refused", None, fresh_err
                    if fresh_sha is None:
                        return "failed", None, _cursor_terminal_failure_reason(agent_status)
                    sha = fresh_sha
                elif agent_status == "FINISHED":
                    grace_end = mono() + _CURSOR_FINISHED_GRACE_S
                    if not saw_branch:
                        absent_finished_grace_end = grace_end
                    absent_finished_deadline = min(orig_deadline, grace_end)
            seen_absent = sha is None
        else:
            seen_absent = False
        if sha is not None:
            saw_branch = True
        # During the grace period the final poll can be the first to see the
        # delivery. The inspection itself verifies the fetched tip against sha.
        if sha is not None and (sha == prev_sha or finished_deadline is not None or absent_finished_deadline is not None):
            # Publishing the base can be the first step of a new dispatch.
            if sha in stale_set and sha != base_sha:
                return "failed", sha, "cursor_stale_head"
            if sha not in pending_shas and sha not in completed_shas:
                verdict, fail_reason, trailing_marker = inspect(sha, cur_deadline)
                if fail_reason == "cursor_stale_head":
                    # The fetch observed a different tip, so stability must be established anew.
                    sha = None
                elif verdict == "pending":
                    pending_shas[sha] = trailing_marker
                elif verdict == "pushed" and status_fn is not None and require_changes:
                    completed_shas.add(sha)
                else:
                    if sha in stale_set and verdict != "refused":
                        return "failed", sha, "cursor_stale_head"
                    return verdict, sha, fail_reason
            if sha is not None and (sha in pending_shas or sha in completed_shas) and status_fn is not None:
                trailing_marker = pending_shas.get(sha)
                if finished_deadline is None or trailing_marker is not None or sha in completed_shas:
                    try:
                        agent_status = status_fn()
                    except Exception:
                        agent_status = "error"
                    if agent_status == "FINISHED":
                        fresh_sha, fresh_err = read_head(cur_deadline)
                        if fresh_err == remote_dispatch.COLLECT_READ_EXPIRED: return timed_out()
                        if fresh_err:
                            return "refused", None, fresh_err
                        head_matches = fresh_sha == sha
                        if head_matches:
                            if sha in completed_shas:
                                return "pushed", sha, None
                            if trailing_marker is not None:
                                verdict, fail_reason, _ = inspect(sha, cur_deadline, allow_trailing_coauthor=True)
                                if fail_reason == "cursor_stale_head":
                                    sha = None
                                elif verdict != "pending":
                                    if sha in stale_set and verdict != "refused":
                                        return "failed", sha, "cursor_stale_head"
                                    return verdict, sha, fail_reason
                        else:
                            # The writer may have amended or replaced the candidate before stopping.
                            completed_shas.discard(sha)
                            pending_shas.pop(sha, None)
                            sha = fresh_sha
                        if trailing_marker is None and head_matches and finished_deadline is None:
                            finished_deadline = min(orig_deadline, mono() + _CURSOR_FINISHED_GRACE_S)
                    elif agent_status in _CURSOR_TERMINAL_FAILURE_STATUSES:
                        fresh_sha, fresh_err = read_head(cur_deadline)
                        if fresh_err == remote_dispatch.COLLECT_READ_EXPIRED: return timed_out()
                        if fresh_err:
                            return "refused", None, fresh_err
                        if fresh_sha == sha:
                            return "failed", sha, _cursor_terminal_failure_reason(agent_status)
                        completed_shas.discard(sha)
                        pending_shas.pop(sha, None)
                        sha = fresh_sha
        cur_deadline = active_deadline()
        if (rem := cur_deadline - mono()) <= 0:
            if (
                sha is None
                and not saw_branch
                and finished_deadline is None
                and absent_finished_grace_end is not None
                and mono() >= absent_finished_grace_end - 1e-9
            ):
                return "failed", None, _CURSOR_FINISHED_WITHOUT_BRANCH_REASON
            return timed_out()
        prev_sha = sha
        slp(min(poll_s, rem))
_CLAUDE_SESSION_ACTIVE = frozenset({"running", "queued", "pending", "in_progress", "starting"})
_CLAUDE_SESSION_TERMINAL = frozenset({"ended", "finished", "stopped"})
def _claude_session_doc(state_dir: str, dispatch_id: Optional[str]) -> Optional[Mapping[str, Any]]:
    if not isinstance(dispatch_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", dispatch_id) or ".." in dispatch_id:
        return None
    try:
        path = os.path.join(state_dir, "claude_sessions", f"{exec_local._safe_segment(dispatch_id)}.json")
        if os.path.islink(path) or not os.path.isfile(path) or not exec_local._is_within_dir(path, state_dir):
            return None
        doc = policy.read_config_object(pathlib.Path(path), allow_checkout=True)
    except (exec_local.ExecLocalError, policy.ConfigFileError, OSError, ValueError):
        return None
    if not isinstance(doc, Mapping) or doc.get("dispatch_id") != dispatch_id:
        return None
    return doc
def _claude_session_phase(state_dir: str, dispatch_id: Optional[str]) -> Optional[str]:
    """Return running or ended from the session receipt. Missing or unreadable keeps the two-poll rule."""
    doc = _claude_session_doc(state_dir, dispatch_id)
    if doc is None:
        return None
    status = doc.get("status")
    if not isinstance(status, str):
        return None
    return "running" if status in _CLAUDE_SESSION_ACTIVE else "ended" if status in _CLAUDE_SESSION_TERMINAL else None
def _claude_session_status(state_dir: str, dispatch_id: Optional[str]) -> Optional[str]:
    """Return the raw terminal session status when the dispatch script reports one."""
    doc = _claude_session_doc(state_dir, dispatch_id)
    if doc is None:
        return None
    status = doc.get("status")
    return status if isinstance(status, str) and status in _CLAUDE_SESSION_TERMINAL else None
def _poll_claude_branch(git_cmd: str, url: str, br: str, expected_uuid: str, stale_shas: Sequence[str], state_dir: str, git_runner, timeout_s: float, poll_s: float, repo_roots: Sequence[str], mono: Callable[[], float], slp: Callable[[float], None], *, push_credential=None, session_phase: Optional[Callable[[], Optional[str]]] = None, clean_stop_absent: bool = False, had_pre_head: bool = False) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Poll expected branch and claude/* branches; adopt the unique commit whose UUID trailer matches this attempt.

    A running session receipt blocks the lock so a later push in the same session is not review_tip_mismatch.
    Once the receipt is ended, two consecutive identical observations are still required while remaining budget > poll_s;
    when remaining budget <= poll_s, a single observation is adopted so a push seen near expiry is not lost.
    The local CLI can exit before the cloud writer pushes. An absent or stale branch only qualifies for
    no_delivery at the end of the polling budget.
    No receipt keeps the two consecutive observations.
    A failed read is a missing observation: the round is repeated after the interval with prev_matched kept.
    An unanswered trailer fetch leaves the uniqueness of any match unknown.
    """
    deadline, prev_matched = mono() + timeout_s, None
    stale_set = set(stale_shas)
    trailer_cache: Dict[Tuple[str, str], bool] = {}
    # missing counts failed reads in a row. missing_lists counts the listing's own failures, because the good
    # branch read before each listing would otherwise hide a listing that never succeeds.
    missing = missing_lists = 0
    while True:
        phase = session_phase() if session_phase is not None else None
        cmd_t = min(accept.DEFAULT_CMD_TIMEOUT_S, max(1.0, deadline - mono()))
        sha, poll_err = _poll_ls_remote(git_cmd, url, br, git_runner, cmd_t, repo_roots, push_credential=push_credential)
        cands: List[Tuple[str, str]] = []
        read_err = poll_err
        if not poll_err:
            missing = 0
            cands, read_err = _ls_remote_claude_branches(git_cmd, url, git_runner, cmd_t, repo_roots, push_credential=push_credential)
            missing_lists = missing_lists + 1 if read_err else 0
        if read_err:
            missing += 1
            if read_err != remote_dispatch.MISSING_READ_REASON or max(missing, missing_lists) >= remote_dispatch.MAX_MISSING_READS:
                return None, None, read_err
            # The branch read of this round may still have seen the matched branch change.
            if not poll_err and prev_matched is not None and prev_matched[0] == br and prev_matched[1] != sha:
                prev_matched = None
            if (rem := deadline - mono()) <= 0: return None, None, None
            slp(min(poll_s, rem))
            continue
        missing = 0
        candidates: List[Tuple[str, str]] = []
        if sha is not None and sha not in stale_set:
            candidates.append((br, sha))
        for cand_br, cand_sha in cands:
            if cand_sha in stale_set or cand_br == br:
                continue
            candidates.append((cand_br, cand_sha))
        matched: List[Tuple[str, str]] = []
        pending_inspection = False
        for cand_br, cand_sha in candidates:
            key = (cand_br, cand_sha)
            if key not in trailer_cache:
                try:
                    is_match, insp_err = _inspect_claude_branch_trailer(
                        git_cmd, url, cand_br, cand_sha, expected_uuid, state_dir, repo_roots, git_runner, cmd_t,
                        push_credential=push_credential, reread=_reread_delivery(deadline, mono, slp),
                    )
                except _DeliveryUnanswered:
                    return None, None, _FETCH_NO_ANSWER
                if insp_err in _CRED_REFUSE_ERRORS: return None, None, insp_err
                if insp_err is None:
                    trailer_cache[key] = is_match
                else:
                    pending_inspection = True
                    continue
            if trailer_cache.get(key):
                matched.append(key)
        if len(matched) > 1:
            return None, None, "claude_cloud_ambiguous_branch"
        if len(matched) == 1 and phase != "running":
            if prev_matched == matched[0]:
                return matched[0][0], matched[0][1], None
            rem = deadline - mono()
            # ended: still require two consecutive observations while budget > poll_s; adopt once when budget <= poll_s.
            if phase == "ended" and rem <= poll_s:
                return matched[0][0], matched[0][1], None
            prev_matched = matched[0]
        else:
            prev_matched = None
            rem = deadline - mono()
        if rem <= 0 and not matched and phase == "ended" and not pending_inspection:
            if sha is not None and sha in stale_set:
                return br, sha, "claude_cloud_no_delivery"
            if sha is None and (clean_stop_absent or had_pre_head):
                return br, None, "claude_cloud_no_delivery"
        if rem <= 0: return None, None, None
        slp(min(poll_s, rem))
def _claude_pause_path(env: Optional[Mapping[str, str]] = None) -> str:
    src = os.environ if env is None else env
    raw = (src.get("DISPATCH_CLAUDE_PAUSED") or "").strip()
    if raw: return raw
    home = (src.get("HOME") or "").strip() or os.path.expanduser("~")
    return os.path.join(home, ".claude", "state", "claude-cloud-paused")
def _claude_plane_refusal(dispatch: exec_local.DispatchRecord, config_dir) -> Optional[str]:
    """Return a typed refusal reason if the claude_cloud plane is paused or unavailable; never fall back."""
    if os.path.lexists(_claude_pause_path()):
        return "claude_cloud_paused"
    try:
        lanes_path = policy.resolve_config_dir(config_dir) / "lanes.json"
        if lanes_path.exists():
            doc = policy.read_config_object(lanes_path)
            lanes = doc.get("lanes") if isinstance(doc, Mapping) else None
            if isinstance(lanes, list):
                for item in lanes:
                    if isinstance(item, Mapping) and (item.get("id") == dispatch.lane or item.get("placement") == "claude_cloud"):
                        st = item.get("status")
                        if st == "paused": return "claude_cloud_paused"
                        if st is not None and st != "live": return "claude_cloud_unavailable"
                        if "cleanup_signal" in item or "deadline_s" in item:
                            ok_l, _ = lane_contract.lane_may_go_live({"deadline_s": item.get("deadline_s", DEFAULT_WAIT_TIMEOUT_S), "cleanup_signal": item.get("cleanup_signal", CLAUDE_CLOUD_CLEANUP_SIGNAL)})
                            if not ok_l: return "invalid_claude_lane_contract"
                        break
    except (policy.ConfigFileError, OSError, ValueError):
        pass
    return None
def _before_submit_receipt(dispatch: exec_local.DispatchRecord, submit_point: str, reason: str) -> Dict[str, Any]:
    return {"kind": "before_submit_point", "lane": dispatch.lane, "lane_id": dispatch.lane, "task_id": dispatch.task_id, "attempt_id": dispatch.attempt_id, "submit_point": submit_point, "reached_submit_point": False, "submitted": False, "reason": reason}
def _claude_contract_path(state_dir: str, bucket: str, token: str) -> str:
    p = os.path.join(state_dir, "claude_contracts", bucket, f"{exec_local._safe_segment(token)}.json")
    if not exec_local._is_within_dir(p, state_dir):
        raise exec_local.ExecLocalError("claude contract escapes state_dir", code="path_escapes_state_dir")
    return p
def _load_claude_contracts(state_dir: str) -> Tuple[Dict[str, Dict[str, Any]], List[Mapping[str, Any]], List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    base = os.path.join(state_dir, "claude_contracts")
    attempt_docs: Dict[str, Dict[str, Any]] = {}
    attempts: List[Mapping[str, Any]] = []
    leases: List[Mapping[str, Any]] = []
    receipts: List[Mapping[str, Any]] = []
    for bucket, target in (("attempts", attempts), ("leases", leases), ("receipts", receipts)):
        bdir = os.path.join(base, bucket)
        if not os.path.isdir(bdir) or os.path.islink(bdir): continue
        for name in sorted(os.listdir(bdir)):
            if not name.endswith(".json"): continue
            fpath = os.path.join(bdir, name)
            if not exec_local._is_within_dir(fpath, state_dir): continue
            try: doc = policy.read_config_object(pathlib.Path(fpath), allow_checkout=True)
            except (policy.ConfigFileError, OSError): continue
            if bucket == "attempts":
                att = doc.get("attempt") if isinstance(doc, Mapping) else None
                if isinstance(att, Mapping) and lane_contract.validate_attempt(att) is None:
                    tok = att["attempt_token"]
                    attempt_docs[tok] = dict(doc)
                    attempts.append(att)
            else:
                target.append(doc)
    return attempt_docs, attempts, leases, receipts
def _save_claude_attempt_and_lease(state_dir: str, attempt_rec: lane_contract.Attempt, lease_rec: Optional[lane_contract.Lease], *, node_id: str, branch: str, fenced: bool = False, ambiguous: bool = False) -> None:
    if (aerr := lane_contract.validate_attempt(attempt_rec)) is not None:
        raise ValueError(aerr)
    if lease_rec is not None and (lerr := lane_contract.validate_lease(lease_rec)) is not None:
        raise ValueError(lerr)
    apath = _claude_contract_path(state_dir, "attempts", attempt_rec.attempt_token)
    os.makedirs(os.path.dirname(apath), mode=0o700, exist_ok=True)
    doc = {"attempt": dataclasses.asdict(attempt_rec), "node_id": node_id, "branch": branch, "fenced": fenced}
    if ambiguous:
        doc["ambiguous"] = True
    remote_adapter._write_json(pathlib.Path(apath), doc)
    if lease_rec is not None:
        lpath = _claude_contract_path(state_dir, "leases", lease_rec.attempt_token)
        os.makedirs(os.path.dirname(lpath), mode=0o700, exist_ok=True)
        remote_adapter._write_json(pathlib.Path(lpath), dataclasses.asdict(lease_rec))
def _fence_claude_attempt(state_dir: str, token: str) -> None:
    try: apath = _claude_contract_path(state_dir, "attempts", token)
    except exec_local.ExecLocalError: return
    if not os.path.lexists(apath): return
    try: doc = policy.read_config_object(pathlib.Path(apath), allow_checkout=True)
    except (policy.ConfigFileError, OSError): return
    if not doc.get("fenced"):
        doc["fenced"] = True
        remote_adapter._write_json(pathlib.Path(apath), doc)
def _save_claude_receipt(state_dir: str, receipt_rec: lane_contract.Receipt, attempt_rec: lane_contract.Attempt) -> Optional[str]:
    if (rerr := lane_contract.validate_receipt(receipt_rec, attempt_rec)) is not None:
        return rerr
    rpath = _claude_contract_path(state_dir, "receipts", receipt_rec.attempt_token)
    os.makedirs(os.path.dirname(rpath), mode=0o700, exist_ok=True)
    remote_adapter._write_json(pathlib.Path(rpath), dataclasses.asdict(receipt_rec))
    return None
def reconcile_claude_cloud(state_dir: str, *, now: Optional[float] = None) -> Dict[str, str]:
    """Reconcile persisted claude_cloud Attempt/Lease/Receipt contracts and durably fence stale attempts on restart."""
    sd = _ledger.resolve_state_dir(state_dir)
    eff_now = exec_local._resolve_now(now)
    attempt_docs, attempts, leases, receipts = _load_claude_contracts(sd)
    statuses = lane_contract.reconcile(attempts, leases, receipts, eff_now)
    if isinstance(statuses, str):
        raise ValueError(statuses)
    for tok, st in statuses.items():
        if _claude_attempt_held(attempt_docs.get(tok, {}), st):
            # A post-launch ambiguous submit may still have a live cloud writer: hold its slot, never time it out.
            statuses[tok] = CLAUDE_HELD_STATUS
        elif st in ("stale", "orphaned") and not attempt_docs.get(tok, {}).get("fenced"):
            _fence_claude_attempt(sd, tok)
    return statuses
def _claude_attempt_held(doc: Mapping[str, Any], status: Optional[str]) -> bool:
    """True for an unfenced ambiguous attempt that has no receipt yet: only its Workro-Attempt-UUID branch settles it."""
    return bool(doc.get("ambiguous")) and not doc.get("fenced") and status != "done"
def _settle_stale_claude_submit(ledger: _ledger.Ledger, events: Sequence[Mapping[str, Any]], task_id: str, node_id: str, prior_attempt: int, ts: float) -> bool:
    """Append a bound failed receipt + worker_release for a fenced stale claude_cloud submit so a newer attempt can proceed."""
    sub = next((ev for ev in reversed(events) if ev.get("type") == "submit" and ev.get("placement") == "claude_cloud" and ev.get("node") == node_id and ev.get("attempt") == prior_attempt and (ev.get("graph") == task_id or ev.get("feature") == task_id)), None)
    if sub is None:
        return False
    sub_did, sub_fence = sub.get("sample_ref"), sub.get("fence")
    same_id = lambda ev: ev.get("node") == node_id and ev.get("attempt") == prior_attempt and ev.get("sample_ref") == sub_did and ev.get("fence") == sub_fence
    has_completed = any(ev.get("type") == "receipt" and same_id(ev) and ev.get("status") == "completed" for ev in events)
    has_release = any(ev.get("type") == "worker_release" and same_id(ev) and ev.get("status") in ("released", "stopped_and_released", "operator_override") for ev in events)
    # An ambiguous submit may still have a live cloud writer: only Workro-Attempt-UUID reconciliation may settle it.
    unknown = any(ev.get("type") == "unknown_submitted" and same_id(ev) for ev in events)
    if has_completed or has_release or unknown:
        return False
    copied = {k: sub[k] for k in ("node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "launch_model", "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest") if k in sub and sub[k] is not None}
    to_append: List[Dict[str, Any]] = []
    if not any(ev.get("type") == "receipt" and same_id(ev) and ev.get("status") == "failed" for ev in events):
        to_append.append({**copied, "type": "receipt", "state": "failed", "status": "failed", "reason": "claude_cloud_stale_attempt", "exit_code": 124, "timestamp": ts})
    to_append.append({**copied, "type": "worker_release", "status": "released", "reason": "claude_cloud_stale_attempt", "timestamp": ts})
    ledger.append_many(to_append)
    return True
def _reconcile_claude_for_dispatch(state_dir: str, ledger: _ledger.Ledger, dispatch: exec_local.DispatchRecord, ts: float) -> Optional[str]:
    statuses = reconcile_claude_cloud(state_dir, now=ts)
    attempt_docs, _, _, _ = _load_claude_contracts(state_dir)
    events = ledger.read_events()
    for tok, doc in attempt_docs.items():
        att = doc.get("attempt") or {}
        if att.get("task_id") != dispatch.task_id or doc.get("node_id") != dispatch.node_id:
            continue
        st = statuses.get(tok)
        if st == CLAUDE_HELD_STATUS:
            return "prior_attempt_unknown_submitted"
        if st == "running" and not doc.get("fenced"):
            return "claude_cloud_attempt_in_flight"
        if st in ("stale", "orphaned") or doc.get("fenced"):
            _fence_claude_attempt(state_dir, tok)
            prior_att = att.get("attempt")
            if type(prior_att) is int and prior_att < dispatch.attempt_id:
                if _settle_stale_claude_submit(ledger, events, dispatch.task_id, dispatch.node_id, prior_att, ts):
                    events = ledger.read_events()
    return None
def _check_claude_attempt_fenced(state_dir: str, execution: exec_local.ExecutionResult) -> bool:
    if not (execution.task_id and execution.node_id and execution.attempt_id):
        return False
    try: mp = _meta_path(state_dir, execution.task_id, execution.node_id, execution.attempt_id)
    except exec_local.ExecLocalError: return False
    if not os.path.lexists(mp): return False
    try: meta = policy.read_config_object(pathlib.Path(mp), allow_checkout=True)
    except (policy.ConfigFileError, OSError): return False
    tok = meta.get("attempt_token")
    if not isinstance(tok, str) or not tok: return False
    try: ap = _claude_contract_path(state_dir, "attempts", tok)
    except exec_local.ExecLocalError: return False
    if not os.path.lexists(ap): return False
    try: doc = policy.read_config_object(pathlib.Path(ap), allow_checkout=True)
    except (policy.ConfigFileError, OSError): return False
    return bool(doc.get("fenced"))
def _prepare_collect(execution: exec_local.ExecutionResult, *, ledger: _ledger.Ledger, timeout_s: Optional[float], poll_s: Optional[float], placement: Optional[str], config_dir, now, branch_override: Optional[str] = None, aid_override: Optional[str] = None, status_ok: Optional[bool] = None, require_submit: bool = False):
    aid, tid, br = (execution.dispatch_id if aid_override is None else aid_override), execution.task_id, (execution.branch if branch_override is None else branch_override)
    cfg, cfg_err = load_cursor_cloud_config(config_dir=config_dir, require_script=False, config_key=("claude_cloud" if placement == "claude_cloud" else "cursor_cloud"), _validate_cursor_env=False)
    try: lcfg, lcfg_err = exec_local.load_local_exec_config(config_dir=config_dir), None
    except exec_local.ExecLocalError as exc: lcfg, lcfg_err = None, exc.code
    br_ok = bool(br and (br.startswith("workro/") or (placement == "claude_cloud" and br.startswith("claude/"))) and accept._is_valid_branch_name(br) and not exec_local._contains_sensitive_ledger_value(br))
    try: ts, ids_ok = exec_local._resolve_now(now), bool(aid and tid and _valid_agent_id(aid) and exec_local._validate_identifier(tid, "task_id") and br_ok)
    except (ValueError, exec_local.ExecLocalError): ts, ids_ok = None, False
    try: state_dir, sd_err = _ledger.resolve_state_dir(ledger.state_dir), None
    except _ledger.LedgerError: state_dir, sd_err = None, "state_dir_inside_git_work_tree"
    url, repo_roots = (lcfg.repo_push_urls.get(execution.target_repo_key) if (lcfg and execution.target_repo_key) else None), (tuple(lcfg.repos.values()) if lcfg else ())
    ok_st = (execution.status == "submitted" and execution.submitted is True) if status_ok is None else status_ok
    err = ("not_submitted" if (not ok_st or not (aid and tid and br)) else "invalid_timeout" if (timeout_s is not None and not remote_dispatch._valid_wait_timeout(timeout_s)) else "invalid_poll_s" if (poll_s is not None and not _valid_poll_s(poll_s)) else "invalid_collect_args" if (not ids_ok or ts is None) else sd_err if sd_err else (cfg_err or lcfg_err or "invalid_exec_config") if (cfg_err or lcfg_err or not cfg or not lcfg) else "missing_push_url" if not accept._is_valid_push_url(url) else "tmpdir_inside_repo" if _unsafe_tmpdir(repo_roots) else None)
    if err: return None, err
    with ledger.exclusive_lock():
        events = ledger.read_events()
        sub_ev, st_err = remote_dispatch._submit_state(events, execution)
        if st_err:
            if st_err == "already_collected" and (placement == "claude_cloud" or (sub_ev and sub_ev.get("placement") == "claude_cloud")) and _check_claude_attempt_fenced(state_dir, execution):
                return None, "claude_cloud_stale_attempt"
            return None, st_err
        if require_submit and sub_ev is None: return None, "missing_submit"
        eff_pl, submit_ts = (placement or (sub_ev.get("placement") if sub_ev else None) or PLACEMENT), (sub_ev.get("timestamp") if sub_ev else None)
        status_aid = _cursor_status_agent_id(events, execution, br) if eff_pl == PLACEMENT else None
    return (sub_ev, cfg, lcfg, state_dir, url, repo_roots, ts, eff_pl, submit_ts, aid, tid, br, status_aid), None
def _verify_remote_rules_digest(git_cmd: str, url: str, base_ref: Optional[str], base_sha: Optional[str], state_dir: Optional[str], repo_roots: Sequence[str], git_runner, timeout: float, *, expected_digest: Optional[str] = None, push_credential=None, scratch_dir_name: str = "cursor_scratch", reread=_read_once) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if not state_dir or not url: return None, None, rule_bundle.RULES_UNREADABLE_REASON
    start_sha = _valid_sha(base_ref) if isinstance(base_ref, str) else None
    fetch_ref: Optional[str] = start_sha
    if start_sha is None:
        if not isinstance(base_ref, str) or not base_ref:
            start_sha = _valid_sha(base_sha)
            fetch_ref = start_sha
        else:
            resolved_sha, ls_err = reread(lambda t: _poll_ls_remote(git_cmd, url, base_ref, git_runner, t, repo_roots, strict=True, push_credential=push_credential), _LS_NO_ANSWER, timeout)
            if ls_err in _CRED_REFUSE_ERRORS: return None, None, ls_err
            if ls_err or not resolved_sha: return None, None, rule_bundle.RULES_UNREADABLE_REASON
            start_sha, fetch_ref = resolved_sha, f"refs/heads/{base_ref}"
    if not start_sha or not fetch_ref: return None, None, rule_bundle.RULES_UNREADABLE_REASON
    fn, parent = _wrap_git_runner(git_runner), os.path.join(state_dir, scratch_dir_name)
    fetch_args = ("--depth=1", "--no-tags", f"--filter=blob:limit={rule_bundle.MAX_RULE_BYTES + 1}", "--", url, fetch_ref)
    with _fetch_scratch_bare(git_cmd, url, fetch_args, parent, "rules-", repo_roots, fn, timeout, push_credential=push_credential, reread=reread) as (bare, home, scratch, run, ferr):
        if ferr or not bare or not home or not scratch or not run:
            return None, None, (ferr if ferr in _CRED_REFUSE_ERRORS else rule_bundle.RULES_UNREADABLE_REASON)
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
        if not ok(rev := run("-C", bare, "rev-parse", "--verify", "FETCH_HEAD^{commit}")) or _valid_sha(rev[0].stdout.strip()) != start_sha:
            return None, None, rule_bundle.RULES_MISMATCH_REASON
        digest, rerr = rule_bundle.verify_git_commit_rules(
            bare, start_sha, expected_digest,
            runner=fn, git_cmd=git_cmd, cwd=home, env=_git_env(home, scratch), timeout=timeout,
        )
        if rerr or not digest: return None, None, (rerr or rule_bundle.RULES_UNREADABLE_REASON)
        return start_sha, digest, None
def _record_collect_receipt(ledger: _ledger.Ledger, execution: exec_local.ExecutionResult, eff_pl: str, submit_ts: Any, rec_ts: float, start_m: float, mono: Callable[[], float], ev_kw: Dict[str, Any], *, sub_ev: Optional[Mapping[str, Any]] = None, release_reason: Optional[str] = None) -> Optional[str]:
    usage = exec_local._build_usage(None, duration_s=(dur if (dur := exec_local._compute_duration_s(submit_ts, rec_ts)) is not None else round(max(0.0, mono() - start_m), 6)))
    load_delta = load_telemetry.delta_from_before(sub_ev.get("local_load_before") if sub_ev else None)
    raw_rd = execution.rules_digest or (sub_ev.get("rules_digest") if sub_ev else None)
    eff_rd = raw_rd if (isinstance(raw_rd, str) and exec_local._HEX64_RE.match(raw_rd)) else None
    with ledger.exclusive_lock():
        if (re_err := remote_dispatch._submit_state(ledger.read_events(), execution)[1]): return re_err
        rec_ev = remote_dispatch._event(execution, eff_pl, rec_ts, "receipt", usage=usage, rules_digest=eff_rd, local_load_delta=load_delta, **ev_kw)
        if release_reason is None:
            ledger.append(rec_ev)
        else:
            # The writer is provably stopped: pair the receipt with its confirmed worker_release. Only a failed
            # attempt also gets the release that lets a retry start; a question must not start a next writer.
            rows = [rec_ev, remote_dispatch._event(execution, eff_pl, rec_ts, "worker_release", status="released", reason=release_reason)]
            if ev_kw.get("status") != "needs_human":
                rows.append(remote_dispatch._event(execution, eff_pl, rec_ts, "release", status="attempt_failed", reason=release_reason))
            ledger.append_many(rows)
    return None
def _fence_and_settle_claude_attempt(
    state_dir: str,
    ledger: _ledger.Ledger,
    execution: exec_local.ExecutionResult,
    token: str,
    ts: float,
) -> None:
    """Fence a non-ambiguous expired/stale claude_cloud attempt and settle its open ledger submit."""
    _fence_claude_attempt(state_dir, token)
    if not (execution.task_id and execution.node_id and type(execution.attempt_id) is int):
        return
    with ledger.exclusive_lock():
        events = ledger.read_events()
        _settle_stale_claude_submit(ledger, events, execution.task_id, execution.node_id, execution.attempt_id, ts)


def _cloud_repo_policy_error(
    dispatch: exec_local.DispatchRecord,
    placement: str,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    config_dir: Any,
) -> Optional[str]:
    """Fail-closed repo-policy.json, PHI, denied_placements, and egress check for cloud dispatch."""
    for src in (handover, node):
        if isinstance(src, Mapping):
            raw_data = src.get("data")
            if isinstance(raw_data, Mapping) and policy._is_phi_token(raw_data.get("repo_class")):
                return policy.DATA_LEVEL_NO_MODEL_REASON
    if policy.local_repo_policy_is_phi(dispatch.target_repo_key, config_dir=config_dir):
        return policy.DATA_LEVEL_NO_MODEL_REASON
    merged_policy, policy_err, _ = policy.load_repo_policy_checked(config_dir=config_dir)
    if policy_err is not None or merged_policy is None:
        return policy_err or policy.POLICY_UNREADABLE_REASON
    if policy.policy_repo_is_phi(dispatch.target_repo_key, merged_policy):
        return policy.DATA_LEVEL_NO_MODEL_REASON
    if placement in policy.policy_denied_placements(dispatch.target_repo_key, merged_policy):
        return policy.PLACEMENT_DENIED_BY_POLICY_REASON
    raw_policy = policy.load_repo_policy(config_dir=config_dir)
    if raw_policy is None:
        return policy.POLICY_UNREADABLE_REASON
    if policy.policy_repo_is_phi(dispatch.target_repo_key, raw_policy):
        return policy.DATA_LEVEL_NO_MODEL_REASON
    if placement in policy.policy_denied_placements(dispatch.target_repo_key, raw_policy):
        return policy.PLACEMENT_DENIED_BY_POLICY_REASON
    policy_ok, policy_snap = remote_dispatch._repo_policy_snapshot(dispatch.target_repo_key, config_dir=config_dir)
    if not policy_ok or policy_snap is None:
        return "repo_policy_local_only"
    return None


def _cursor_phase3_existing_outcome(
    new_events: Sequence[Mapping[str, Any]],
    dispatch: exec_local.DispatchRecord,
    placement: str,
    submit_point: str,
    *,
    default_branch: Optional[str] = None,
) -> Optional[exec_local.ExecutionResult]:
    """Return an ExecutionResult if another caller already settled this attempt while Phase 2 ran unlocked."""
    matched = [
        ev
        for ev in new_events
        if ev.get("node") == dispatch.node_id
        and ev.get("attempt") == dispatch.attempt_id
        and (
            ev.get("fence") == dispatch.fence
            or (ev.get("fence") is None and ev.get("type") == "receipt" and ev.get("state") == "before_submit_point")
        )
        and (
            ev.get("placement") == placement
            or (ev.get("placement") is None and ev.get("type") in ("receipt", "worker_release"))
        )
        and ev.get("type") in ("submit", "unknown_submitted", "receipt", "worker_release")
    ]
    if not matched:
        return None
    sub_ev = next((ev for ev in reversed(matched) if ev.get("type") == "submit"), None)
    unk_ev = next((ev for ev in reversed(matched) if ev.get("type") == "unknown_submitted"), None)
    rec_ev = next((ev for ev in reversed(matched) if ev.get("type") == "receipt"), None)
    rel_ev = next(
        (
            ev
            for ev in reversed(matched)
            if ev.get("type") == "worker_release"
            and ev.get("status") in host_reservations._CONFIRMED_RELEASES
        ),
        None,
    )
    is_pre_submit_rec = rec_ev is not None and (
        rec_ev.get("state") == "before_submit_point"
        or rec_ev.get("status") in ("submit_not_started", "before_submit_point")
    )
    is_terminal_rec = rec_ev is not None and (
        is_pre_submit_rec
        or (
            rec_ev.get("status") != "backpressure"
            and rec_ev.get("state") != "retryable_failed"
            and (
                host_reservations._is_explicit_terminal_receipt(rec_ev, sub_ev)
                or rec_ev.get("status") in ("completed", "failed", "needs_human", "rejected")
            )
        )
    )
    if is_terminal_rec or rel_ev is not None:
        ref_ev = rec_ev if is_terminal_rec else rel_ev
        assert ref_ev is not None
        br = (
            (ref_ev.get("branch") if isinstance(ref_ev.get("branch"), str) else None)
            or (sub_ev.get("branch") if sub_ev is not None and isinstance(sub_ev.get("branch"), str) else None)
            or default_branch
        )
        disp = dataclasses.replace(dispatch, branch=br) if br else dispatch
        did = ref_ev.get("sample_ref") or (sub_ev.get("sample_ref") if sub_ev is not None else None)
        st = ref_ev.get("status") if isinstance(ref_ev.get("status"), str) else ("released" if ref_ev is rel_ev else "rejected")
        was_submitted = sub_ev is not None and not is_pre_submit_rec
        still_unconfirmed = (
            is_terminal_rec
            and rec_ev is not None
            and rec_ev.get("state") == "writer_unconfirmed"
            and rel_ev is None
        )
        return exec_local._result_from_dispatch(
            disp,
            status=st,
            submitted=was_submitted,
            retryable=False,
            slot_kept=still_unconfirmed,
            dispatch_id=did,
            submit_point=submit_point,
            reason=ref_ev.get("reason") or (rel_ev.get("reason") if rel_ev is not None else None) or "already_settled",
            exit_code=ref_ev.get("exit_code") if ref_ev is rec_ev else None,
        )
    if unk_ev is not None:
        br = unk_ev.get("branch") if isinstance(unk_ev.get("branch"), str) else default_branch
        disp = dataclasses.replace(dispatch, branch=br) if br else dispatch
        return exec_local._result_from_dispatch(
            disp,
            status="unknown_submitted",
            submitted=None,
            retryable=False,
            slot_kept=True,
            dispatch_id=unk_ev.get("sample_ref"),
            submit_point=submit_point,
            reason=unk_ev.get("reason") or "already_settled",
            exit_code=unk_ev.get("exit_code"),
        )
    if sub_ev is not None:
        br = sub_ev.get("branch") if isinstance(sub_ev.get("branch"), str) else default_branch
        disp = dataclasses.replace(dispatch, branch=br) if br else dispatch
        return exec_local._result_from_dispatch(
            disp,
            status="submitted",
            submitted=True,
            retryable=False,
            slot_kept=True,
            dispatch_id=sub_ev.get("sample_ref"),
            submit_point=submit_point,
            exit_code=sub_ev.get("exit_code") if type(sub_ev.get("exit_code")) is int else 0,
        )
    if rec_ev is not None:
        st = rec_ev.get("status") if isinstance(rec_ev.get("status"), str) else "rejected"
        return exec_local._result_from_dispatch(
            dispatch,
            status=st,
            submitted=False,
            retryable=False,
            slot_kept=False,
            submit_point=submit_point,
            reason=rec_ev.get("reason") or "already_settled",
            exit_code=rec_ev.get("exit_code"),
        )
    return None


def _dispatch_cursor_core(dispatch: exec_local.DispatchRecord, *, placement: str, ledger: _ledger.Ledger, handover=None, node=None, eff_p: str, config_dir=None, runner=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, pre_submit_check=None, review_spec: Optional[Dict[str, Any]] = None, cursor_config: Optional[_CursorDispatchConfig] = None, sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None) -> Tuple[exec_local.ExecutionResult, Dict[str, Any]]:
    eff_t, out_info = (exec_local.DEFAULT_EXEC_TIMEOUT_S if timeout_s is None else timeout_s), {}
    claude = placement == "claude_cloud"
    claude_writer = claude and review_spec is None
    submit_point = "claude_cloud_dispatch_invoked" if claude else SUBMIT_POINT
    reason_prefix = "claude_cloud" if claude else "cursor_cloud"
    parse_out = _parse_claude_stdout if claude else _parse_dispatch_stdout

    # Preflight: load config, validate policy/args, and run remote git checks OUTSIDE ledger.exclusive_lock()
    # so zero external git/network subprocesses run under the lock.
    if placement == PLACEMENT:
        cfg, cfg_err, preflight_err = cursor_config or _load_cursor_dispatch_config(
            config_dir, check_exec=runner is None, state_dir=ledger.state_dir,
        )
    else:
        cfg, cfg_err = load_cursor_cloud_config(config_dir=config_dir, check_exec=(runner is None), config_key=("claude_cloud" if claude else "cursor_cloud"), state_dir=(ledger.state_dir if not claude else None))
        preflight_err = None
    try: lcfg, lcfg_err = exec_local.load_local_exec_config(config_dir=config_dir), None
    except exec_local.ExecLocalError as exc: lcfg, lcfg_err = None, exc.code
    try: state_dir, claim_file, claim_err = (sd := _ledger.resolve_state_dir(ledger.state_dir)), (cf := exec_local._attempt_subpath(sd, "cursor_claims", dispatch, "in-flight.json")), ("prior_attempt_pending_claim" if os.path.lexists(cf) else None)
    except (exec_local.ExecLocalError, _ledger.LedgerError) as exc: state_dir, claim_file, claim_err = None, None, (exc.code if isinstance(exc, exec_local.ExecLocalError) else "state_dir_inside_git_work_tree")
    claude_fence_err: Optional[str] = None
    if claude_writer and state_dir is not None:
        with ledger.exclusive_lock():
            block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
            if block != "ledger_unreadable":
                try:
                    ts_fence = remote_dispatch._resolve_clock_ts(now, clock)
                    claude_fence_err = _reconcile_claude_for_dispatch(state_dir, ledger, dispatch, ts_fence)
                    if claude_fence_err is None:
                        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
                except (ValueError, OSError, _ledger.LedgerError):
                    pass
            events = [] if block == "ledger_unreadable" else ledger.read_events()
    else:
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        try:
            events = [] if block == "ledger_unreadable" else ledger.read_events()
        except (_ledger.LedgerError, OSError):
            block, events = "ledger_unreadable", []
    eff_b = (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or dispatch.base_sha or (cfg["base"] if cfg else None)
    prior_n, url, repo_roots = _prior_retries(events, dispatch.node_id), (lcfg.repo_push_urls.get(dispatch.target_repo_key) if (lcfg and dispatch.target_repo_key) else None), (tuple(lcfg.repos.values()) if lcfg else ())
    rv_err, extra_sec, eff_wait_t = None, (), (cfg["wait_timeout_s"] if cfg else DEFAULT_WAIT_TIMEOUT_S)
    if review_spec is not None:
        eff_wait_t = (cfg["wait_timeout_s"] if cfg else DEFAULT_WAIT_TIMEOUT_S) if review_spec["wait_timeout_s"] is None else review_spec["wait_timeout_s"]
        extra_sec = (review_spec["branch_to_review"], review_spec["verdict_file"])
        rv_err = ("invalid_wait_timeout_s" if not remote_dispatch._valid_wait_timeout(eff_wait_t) else "invalid_review_node_type" if dispatch.node_type != "review" else "missing_repo" if not _valid_review_repo(dispatch.target_repo_key) else "invalid_receipt_sha" if not _valid_canonical_sha(review_spec["receipt_sha"]) else "invalid_branch_to_review" if not _valid_review_branch_arg(review_spec["branch_to_review"]) else "invalid_verdict_file" if not _valid_verdict_filename(review_spec["verdict_file"]) else ("invalid_claude_base" if claude else "invalid_cursor_base") if not _valid_review_base(eff_b) else ("review_tip_mismatch" if (claude and dispatch.tip_sha is not None and accept._normalize_git_sha(dispatch.tip_sha) != review_spec["receipt_sha"]) else None))
    raw_envs = cfg.get("environments") if (placement == PLACEMENT and isinstance(cfg, Mapping)) else None
    cursor_env = raw_envs.get(dispatch.lane) if isinstance(raw_envs, Mapping) else None
    err = ("invalid_timeout" if not vm_adapter._valid_timeout(eff_t) else "invalid_cursor_placement" if placement not in _CLOUD_ROWS else "invalid_cursor_agent" if (placement == PLACEMENT and dispatch.agent != "cursor") else "invalid_claude_agent" if (claude and dispatch.agent != "claude") else "invalid_cursor_model" if (placement == PLACEMENT and not _valid_cursor_model(dispatch.model)) else "invalid_claude_model" if (claude and not _valid_claude_model(dispatch.model, config_dir)) else "ledger_unreadable" if block == "ledger_unreadable" else "data_level_local_only" if remote_dispatch._is_restricted(handover, node, events, dispatch.node_id) else (cfg_err or lcfg_err or "invalid_exec_config") if (cfg_err or lcfg_err or not cfg or not lcfg) else rv_err if rv_err else "missing_repo" if not dispatch.target_repo_key else "missing_base_sha" if not _valid_sha(dispatch.base_sha) else "missing_push_url" if not accept._is_valid_push_url(url) else "invalid_cursor_base" if (not claude and eff_b is not None and not remote_dispatch._valid_tok(eff_b)) else "invalid_claude_base" if (claude and eff_b is not None and not remote_dispatch._valid_tok(eff_b)) else "invalid_purpose" if (not exec_local._is_canonical_str(eff_p) or "\n" in eff_p or "\r" in eff_p or exec_local._contains_secret_shape(eff_p)) else "invalid_cursor_environment" if (cursor_env is not None and (review_spec is not None or type(cursor_env) is not str or not cursor_env)) else _cloud_repo_policy_error(dispatch, placement, handover, node, config_dir) or (f"{reason_prefix}_retry_cap" if prior_n >= MAX_RETRIES_PER_NODE else claude_fence_err or block or claim_err or ("secret_in_argv" if any("\x00" in a or exec_local._contains_secret_shape(a) for a in (cfg["dispatch_script"], dispatch.target_repo_key, dispatch.task_id, dispatch.model, eff_b or "", eff_p, cursor_env or "", *extra_sec)) else None)))
    # An earlier start may still be open behind another error; a Cursor review must not leave the lane then.
    maybe_started = review_spec is not None and not claude and bool(block or claim_err)
    if err: return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=((maybe_started or err in (block, claude_fence_err, "prior_attempt_pending_claim")) and err != "ledger_unreadable"), reason=err), out_info
    if preflight_err:
        return exec_local._result_from_dispatch(
            dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=preflight_err,
        ), out_info
    review_goal_block = ""
    if review_spec is not None:
        try:
            review_goal_block = accept_policy.review_go_goal_block(state_dir)
        except accept_policy.ReviewRejected as exc:
            return exec_local._result_from_dispatch(
                dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False,
                reason=str(exc) or "review_goal_unreadable",
            ), out_info
        if review_goal_block and dispatch.review_task_text is None:
            return exec_local._result_from_dispatch(
                dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False,
                reason="review_task_text_unavailable",
            ), out_info
    claude_acceptance: Tuple[str, ...] = ()
    if claude:
        if claude_writer:
            claude_acceptance, acc_err = _claude_acceptance_commands(dispatch, handover, node)
            if acc_err: return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=acc_err), out_info
        plane_err = _claude_plane_refusal(dispatch, config_dir)
        if plane_err == "invalid_claude_lane_contract":
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=plane_err), out_info
        if plane_err:
            try: ts_ref = remote_dispatch._resolve_clock_ts(now, clock)
            except ValueError: return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="spec_setup_failed"), out_info
            with ledger.exclusive_lock():
                ledger.append(remote_dispatch._event(dispatch, placement, ts_ref, "receipt", include_fence=False, state="before_submit_point", status="before_submit_point", reason=f"before_submit_point:{plane_err}"))
            return exec_local._result_from_dispatch(dispatch, status="before_submit_point", submitted=False, retryable=False, slot_kept=False, submit_point=submit_point, reason=plane_err, receipt=_before_submit_receipt(dispatch, submit_point, plane_err)), out_info
    start_sha: Optional[str] = None
    verified_digest: Optional[str] = None
    is_rw, rw_br, rw_sha = False, None, None
    mono, read_t = (time.monotonic if monotonic_fn is None else monotonic_fn), min(accept.DEFAULT_CMD_TIMEOUT_S, float(eff_t))
    reread = _reread_before(mono() + float(eff_t), mono, time.sleep if sleep_fn is None else sleep_fn)
    if review_spec is not None:
        try:
            nonce = generate_review_nonce() if review_spec["nonce_fn"] is None else review_spec["nonce_fn"]()
            if not _valid_review_nonce(nonce): raise ValueError("invalid_review_nonce")
            expected_br = review_branch_name(dispatch.node_id, nonce, placement); task = expected_br[len("workro/"):]
            out_info.update({"nonce": nonce, "review_branch": expected_br})
        except ValueError as exc:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=str(exc)), out_info
    else:
        task = remote_dispatch._cloud_task(dispatch.task_id, dispatch.attempt_id + prior_n); expected_br = f"workro/{task}"
        if len(task) > MAX_TASK_LEN:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="cursor_task_id_too_long"), out_info
        is_rw, rw_br, rw_sha, rw_err = _resolve_rework_base_spec(dispatch, events, expected_br)
        if is_rw:
            if rw_err or not rw_br or not rw_sha or state_dir is None:
                return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(rw_err or "rework_base_moved")), out_info
            start_sha, verified_digest, verr = _verify_rework_base(lcfg.git_cmd, url, rw_br, rw_sha, state_dir, repo_roots, git_runner, read_t, expected_rules_digest=dispatch.rules_digest, push_credential=lcfg.push_credential, reread=reread)
            if verr or not start_sha or not verified_digest:
                return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(verr or rule_bundle.RULES_UNREADABLE_REASON)), out_info
            eff_b = rw_br
    if verified_digest is None:
        start_sha, verified_digest, rules_err = _verify_remote_rules_digest(lcfg.git_cmd, url, eff_b, dispatch.base_sha, state_dir, repo_roots, git_runner, read_t, expected_digest=dispatch.rules_digest, push_credential=lcfg.push_credential, reread=reread)
        if rules_err or not start_sha or not verified_digest:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(rules_err or rule_bundle.RULES_UNREADABLE_REASON)), out_info
    dispatch = dataclasses.replace(dispatch, rules_digest=verified_digest)
    pre_sha, pre_err = reread(lambda t: _poll_ls_remote(lcfg.git_cmd, url, expected_br, git_runner, t, repo_roots, strict=True, push_credential=lcfg.push_credential), _LS_NO_ANSWER, read_t)
    if pre_err or (review_spec is not None and pre_sha is not None):
        return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(pre_err or "cursor_review_branch_exists")), out_info
    if isinstance(eff_b, str) and eff_b and not _valid_sha(eff_b):
        live_sha, live_err = reread(lambda t: _poll_ls_remote(lcfg.git_cmd, url, eff_b, git_runner, t, repo_roots, strict=True, push_credential=lcfg.push_credential), _LS_NO_ANSWER, read_t)
        if live_err in _CRED_REFUSE_ERRORS:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=live_err), out_info
        if live_err or live_sha != start_sha:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=rule_bundle.RULES_MISMATCH_REASON), out_info

    # Phase 1: short exclusive lock for final ledger/policy/pre_submit re-verification and atomic write-ahead claim.
    spec_file = None
    attempt_rec: Optional[lane_contract.Attempt] = None
    lease_rec: Optional[lane_contract.Lease] = None
    eff_deadline_s = float(cfg.get("deadline_s", eff_wait_t)) if claude else float(eff_wait_t)
    with ledger.exclusive_lock():
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        claim_err = "prior_attempt_pending_claim" if os.path.lexists(claim_file) else None
        claude_fence_err = None
        if claude_writer and block != "ledger_unreadable" and state_dir is not None:
            try:
                ts_fence = remote_dispatch._resolve_clock_ts(now, clock)
                claude_fence_err = _reconcile_claude_for_dispatch(state_dir, ledger, dispatch, ts_fence)
                if claude_fence_err is None:
                    block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
            except (ValueError, OSError, _ledger.LedgerError):
                pass
        events = [] if block == "ledger_unreadable" else ledger.read_events()
        prior_n_cur = _prior_retries(events, dispatch.node_id)
        p1_err = (
            "ledger_unreadable" if block == "ledger_unreadable"
            else "data_level_local_only" if remote_dispatch._is_restricted(handover, node, events, dispatch.node_id)
            else _cloud_repo_policy_error(dispatch, placement, handover, node, config_dir)
            or (f"{reason_prefix}_retry_cap" if prior_n_cur >= MAX_RETRIES_PER_NODE else None)
            or ("prior_attempt_pending_claim" if (review_spec is None and prior_n_cur != prior_n) else None)
            or claude_fence_err
            or block
            or claim_err
            or (pre_submit_check() if pre_submit_check else None)
        )
        maybe_started = review_spec is not None and not claude and bool(block or claim_err)
        if p1_err:
            return exec_local._result_from_dispatch(
                dispatch, status="rejected", submitted=False, retryable=False,
                slot_kept=((maybe_started or p1_err in (block, claude_fence_err, "prior_attempt_pending_claim")) and p1_err != "ledger_unreadable"),
                reason=p1_err,
            ), out_info
        if review_spec is None and dispatch.attempt_id >= 2:
            cur_is_rw, cur_rw_br, cur_rw_sha, cur_rw_err = _resolve_rework_base_spec(dispatch, events, expected_br)
            if cur_is_rw != is_rw or cur_rw_br != rw_br or cur_rw_sha != rw_sha or cur_rw_err:
                return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(cur_rw_err or "rework_base_moved")), out_info
        if claude:
            plane_err = _claude_plane_refusal(dispatch, config_dir)
            if plane_err == "invalid_claude_lane_contract":
                return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=plane_err), out_info
            if plane_err:
                try: ts_ref = remote_dispatch._resolve_clock_ts(now, clock)
                except ValueError: return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="spec_setup_failed"), out_info
                ledger.append(remote_dispatch._event(dispatch, placement, ts_ref, "receipt", include_fence=False, state="before_submit_point", status="before_submit_point", reason=f"before_submit_point:{plane_err}"))
                return exec_local._result_from_dispatch(dispatch, status="before_submit_point", submitted=False, retryable=False, slot_kept=False, submit_point=submit_point, reason=plane_err, receipt=_before_submit_receipt(dispatch, submit_point, plane_err)), out_info
        phase1_event_count = len(events)
        try:
            script_id, ts = (None if runner is not None else ((st := os.lstat(cfg["dispatch_script"])).st_dev, st.st_ino)), remote_dispatch._resolve_clock_ts(now, clock)
            if claude_writer:
                norm_base = _valid_sha(dispatch.base_sha) or ""
                attempt_rec = lane_contract.Attempt(lane_id=dispatch.lane, task_id=dispatch.task_id, attempt=dispatch.attempt_id, base_sha=norm_base, deadline=ts + eff_deadline_s, started_at=ts, attempt_token=str(uuid.uuid4()))
                lease_rec = lane_contract.Lease(attempt_token=attempt_rec.attempt_token, plane="claude_cloud", holder=f"{dispatch.node_id}:{dispatch.attempt_id}", expires_at=attempt_rec.deadline)
                if lane_contract.validate_attempt(attempt_rec) is not None or lane_contract.validate_lease(lease_rec) is not None:
                    return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="invalid_claude_lane_contract"), out_info
            if review_spec is not None:
                prompt_text = compose_cloud_review_prompt(repo=dispatch.target_repo_key, base=eff_b, branch_to_review=review_spec["branch_to_review"], receipt_sha=review_spec["receipt_sha"], nonce=out_info["nonce"], verdict_file=review_spec["verdict_file"])
                if review_goal_block:
                    task_section = f"Task acceptance instructions:\n{dispatch.review_task_text}\n"
                    prompt_text = f"{prompt_text}\n{task_section}{review_goal_block}{_CLOUD_REVIEW_GOAL_REJECT_SENTENCE}"
            else:
                prompt_text = _compose_prompt(dispatch, handover, node, events)
                if not claude and dispatch.node_type == "implement":
                    prompt_text = preflight_gate.append_writer_self_check(prompt_text)
                    prompt_text = _append_cursor_identity_instructions(prompt_text)
            if claude:
                if review_spec is not None:
                    prompt_text = _claude_spec_document(dispatch, review_spec["receipt_sha"], expected_br, prompt_text, write_files=(review_spec["verdict_file"],))
                else:
                    prompt_text = _claude_spec_document(dispatch, start_sha or "", expected_br, prompt_text, attempt_uuid=(attempt_rec.attempt_token if attempt_rec is not None else None), acceptance=claude_acceptance, ask_route=True)
            spec_file = exec_local._write_spec_file(state_dir, dataclasses.replace(dispatch, spec_text=prompt_text), readonly_review=(dispatch.node_type == "review" and review_spec is None))
            os.makedirs(os.path.dirname(claim_file), mode=0o700, exist_ok=True)
            if not remote_adapter._write_json(pathlib.Path(claim_file), {"state": "write_ahead", "node": dispatch.node_id, "task": dispatch.task_id, "attempt": dispatch.attempt_id, "entry": exec_local._entry_binding_tag(cfg["dispatch_script"])}, exclusive=True): raise FileExistsError(claim_file)
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
            _unlink_quiet(spec_file); is_cl = not isinstance(exc, (exec_local.ExecLocalError, _ledger.LedgerError)) and isinstance(exc, (FileExistsError, ValueError))
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=is_cl, reason=(exc.code if isinstance(exc, exec_local.ExecLocalError) else ("state_dir_inside_git_work_tree" if isinstance(exc, _ledger.LedgerError) else ("prior_attempt_pending_claim" if is_cl else "spec_setup_failed")))), out_info
        ev_disp = dataclasses.replace(dispatch, branch=expected_br, tip_sha=review_spec["receipt_sha"]) if review_spec is not None else dispatch
        claim_ev, redacts = remote_dispatch._event(ev_disp, placement, ts, "claim", state="write_ahead", status="write_ahead", reason=exec_local._entry_binding_tag(cfg["dispatch_script"])), _cursor_redact_literals(cfg, cfg["dispatch_script"], spec_file)
        # The vendor refuses a commit that is not on main, but starts at a branch name.
        cursor_base = review_spec["branch_to_review"] if review_spec is not None else rw_br if (not claude and is_rw and rw_br and cursor_env is None) else start_sha
        review_args = () if review_spec is None else ("--no-tail", "--no-tail-reason", "review delivers one verdict file")
        argv = ([cfg["dispatch_script"], "--spec-file", spec_file, "--lane", "claude-cloud"] if claude else [cfg["dispatch_script"], "--repo", dispatch.target_repo_key, "--task", task, "--prompt-file", spec_file, "--model", dispatch.model, "--base", cursor_base, "--purpose", eff_p, *review_args, *(("--environment", cursor_env) if cursor_env is not None else ())])
        before_load = load_telemetry.sample_local_load()
        run_timeout = min(float(eff_t), eff_deadline_s) if claude else float(eff_t)
        child_env = _child_env(scrub_anthropic=True, config_dir=policy.resolve_config_dir(config_dir), state_dir=state_dir) if claude else _cursor_child_env(cfg)

    # Phase 2: execute the dispatch script OUTSIDE ledger.exclusive_lock() so concurrent ledger operations are not blocked.
    rc, stdout, stderr, run_err = _run_script(argv, run_timeout, runner, script_id, child_env, sigterm_cleanup=claude)

    # Phase 3: re-acquire ledger.exclusive_lock() for idempotent settlement and cleanup of write-ahead claim.
    with ledger.exclusive_lock():
        cur_events = ledger.read_events()
        if (existing := _cursor_phase3_existing_outcome(cur_events[phase1_event_count:], dispatch, placement, submit_point, default_branch=expected_br)) is not None:
            _unlink_quiet(claim_file, spec_file if existing.submitted is False else None)
            return existing, out_info
        # These exits have no stdout in the vendored launch path. Treat conflicting output as ambiguous.
        if placement == PLACEMENT and run_err is None and rc in _CURSOR_PRE_SUBMIT_CODES and not stdout.strip():
            reason = _failure_reason(rc, stderr, redact_literals=redacts)
            ledger.append(remote_dispatch._event(
                dispatch, placement, ts, "receipt", state="before_submit_point",
                status="submit_not_started", reason=f"before_submit_point:{reason}", exit_code=rc,
            ))
            _unlink_quiet(claim_file, spec_file)
            return exec_local._result_from_dispatch(
                dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False,
                submit_point=submit_point, reason=reason, exit_code=rc,
            ), out_info
        if placement == PLACEMENT and run_err is None and rc == _CURSOR_REFUSED_CODE and not stdout:
            reason = _failure_reason(rc, stderr, redact_literals=redacts)
            ledger.append(remote_dispatch._event(
                dispatch, placement, ts, "receipt", state="before_submit_point",
                status="submit_not_started", reason=f"before_submit_point:{reason}", exit_code=rc,
            ))
            _unlink_quiet(claim_file, spec_file)
            return exec_local._result_from_dispatch(
                dispatch, status="before_submit_point", submitted=False, retryable=False, slot_kept=False,
                dispatch_id=None, submit_point=submit_point, reason=reason, exit_code=rc,
            ), out_info
        is_claude_pre = claude and run_err is None and rc in _CLAUDE_PRE_SUBMIT_CODES and not parse_out(stdout, expected_br)[0]
        if run_err == "entry_exec_failed" or is_claude_pre or (run_err is None and rc in _RETRYABLE_CODES and not parse_out(stdout, expected_br)[0]):
            if run_err == "entry_exec_failed":
                st_n, rsn, ex_kw, can_retry = "before_submit_point", f"{reason_prefix}_exec_failed", {}, True
            elif is_claude_pre:
                st_n, rsn, ex_kw, can_retry = "before_submit_point", _failure_reason(rc, stderr, redact_literals=redacts, prefix=reason_prefix), {"exit_code": rc}, False
            else:
                st_n, rsn, ex_kw, can_retry = "backpressure", _failure_reason(rc, stderr, redact_literals=redacts, prefix=reason_prefix), {"exit_code": rc}, (prior_n + 1 < MAX_RETRIES_PER_NODE)
            ledger.append(remote_dispatch._event(dispatch, placement, ts, "receipt", include_fence=False, state="before_submit_point", status=st_n, reason=f"before_submit_point:{rsn}", **ex_kw)); _unlink_quiet(claim_file, spec_file)
            rec_kw = {"receipt": _before_submit_receipt(dispatch, submit_point, rsn)} if (claude and st_n == "before_submit_point") else {}
            return exec_local._result_from_dispatch(dispatch, status=st_n, submitted=False, retryable=can_retry, slot_kept=False, submit_point=submit_point, reason=rsn, **ex_kw, **rec_kw), out_info
        aid, br, perr = parse_out(stdout, expected_br) if (run_err is None and rc == 0) else (None, None, None)
        unk = f"{reason_prefix}_{run_err or 'error'}" if (run_err is not None or rc is None) else (_failure_reason(rc, stderr, redact_literals=redacts, prefix=reason_prefix) if rc != 0 else (perr or (None if (aid and br) else ("invalid_claude_output" if claude else "invalid_cursor_output"))))
        closed_extra: Dict[str, Any] = {}
        if review_spec is not None:
            out_info["expires_at"] = ts + float(eff_wait_t)
            closed_extra = {"branch": expected_br, "review_nonce": out_info["nonce"], "receipt_sha": review_spec["receipt_sha"], "review_verdict_file": review_spec["verdict_file"], "expires_at": out_info["expires_at"], **({"dispatched_agent_id": aid} if (aid and _valid_agent_id(aid)) else {})}
        if unk or not aid or not br:
            if claude_writer and attempt_rec is not None and lease_rec is not None and state_dir is not None:
                # The cloud submit may exist: record a leased open submit bound to the Workro-Attempt-UUID so the slot
                # stays held and only collecting the matching trailer branch can settle it.
                held_aid = aid if (aid and _valid_agent_id(aid)) else f"claude-attempt-{attempt_rec.attempt_token}"
                try:
                    os.makedirs(os.path.dirname(mf := _meta_path(state_dir, dispatch.task_id, dispatch.node_id, dispatch.attempt_id)), mode=0o700, exist_ok=True)
                    _save_claude_attempt_and_lease(state_dir, attempt_rec, lease_rec, node_id=dispatch.node_id, branch=expected_br, fenced=False, ambiguous=True)
                    if not remote_adapter._write_json(pathlib.Path(mf), {"owned_files": list(dispatch.owned_files), "base_sha": _valid_sha(dispatch.base_sha), "pre_head": pre_sha, "attempt_token": attempt_rec.attempt_token}):
                        raise OSError(mf)
                except (exec_local.ExecLocalError, OSError, ValueError):
                    held_aid = None
                if held_aid is not None:
                    sub = dataclasses.replace(dispatch, branch=expected_br)
                    ledger.append_many([claim_ev, remote_dispatch._event(sub, placement, ts, "submit", state="submitted", status="submitted", sample_ref=held_aid, branch=expected_br, reason=(f"pre_head:{pre_sha}" if pre_sha else "pre_head:absent"), local_load_before=before_load)])
                    _unlink_quiet(claim_file, spec_file if run_err == "sigterm" else None)
                    return exec_local._result_from_dispatch(sub, status="unknown_submitted", submitted=None, retryable=False, slot_kept=True, dispatch_id=held_aid, submit_point=submit_point, reason=unk, exit_code=rc), out_info
            if claude_writer and attempt_rec is not None and state_dir is not None:
                _save_claude_attempt_and_lease(state_dir, attempt_rec, None, node_id=dispatch.node_id, branch=expected_br, fenced=True)
            ledger.append_many([claim_ev, remote_dispatch._event(ev_disp, placement, ts, "submit", state="submitted", status="submitted", sample_ref=aid, **closed_extra), remote_dispatch._event(ev_disp, placement, ts, "unknown_submitted", state="unknown_submitted", status="needs_you", reason=unk, sample_ref=aid, exit_code=rc, **closed_extra)])
            _unlink_quiet(claim_file, spec_file if run_err == "sigterm" else None)
            return exec_local._result_from_dispatch(ev_disp, status="unknown_submitted", submitted=None, retryable=False, slot_kept=True, dispatch_id=aid, submit_point=submit_point, reason=unk, exit_code=rc), out_info
        os.makedirs(os.path.dirname(mf := _meta_path(state_dir, dispatch.task_id, dispatch.node_id, dispatch.attempt_id)), mode=0o700, exist_ok=True)
        meta_doc = ({"base_sha": _valid_sha(dispatch.base_sha), "receipt_sha": review_spec["receipt_sha"], "review_nonce": out_info["nonce"], "review_verdict_file": review_spec["verdict_file"], "branch_to_review": review_spec["branch_to_review"], "dispatched_agent_id": aid, "expires_at": out_info["expires_at"], "pre_head": None} if review_spec is not None else {"owned_files": list(dispatch.owned_files), "base_sha": _valid_sha(dispatch.base_sha), "pre_head": pre_sha})
        if claude_writer and attempt_rec is not None and lease_rec is not None:
            _save_claude_attempt_and_lease(state_dir, attempt_rec, lease_rec, node_id=dispatch.node_id, branch=br, fenced=False)
            meta_doc["attempt_token"] = attempt_rec.attempt_token
        remote_adapter._write_json(pathlib.Path(mf), meta_doc)
        sub = dataclasses.replace(dispatch, branch=br, **({"tip_sha": review_spec["receipt_sha"]} if review_spec is not None else {}))
        ledger.append_many([claim_ev, remote_dispatch._event(sub, placement, ts, "submit", state="submitted", status="submitted", sample_ref=aid, branch=br, exit_code=0, reason=(f"pre_head:{pre_sha}" if pre_sha else "pre_head:absent"), local_load_before=before_load, **{k: v for k, v in closed_extra.items() if k != "branch"})]); _unlink_quiet(claim_file)
        return exec_local._result_from_dispatch(sub, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=aid, submit_point=submit_point, exit_code=0), out_info
def execute_cursor_cloud(dispatch: exec_local.DispatchRecord, *, placement: str, ledger: _ledger.Ledger, handover=None, node=None, purpose=None, config_dir=None, runner=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, pre_submit_check=None, _cursor_config: Optional[_CursorDispatchConfig] = None, sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None) -> exec_local.ExecutionResult:
    """Invoke operator-configured cursor_cloud dispatch script and record in ledger."""
    eff_p = purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    return _dispatch_cursor_core(dispatch, placement=placement, ledger=ledger, handover=handover, node=node, eff_p=eff_p, config_dir=config_dir, runner=runner, git_runner=git_runner, now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check, cursor_config=_cursor_config, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)[0]
def collect_cursor_cloud(execution: exec_local.ExecutionResult, *, ledger: _ledger.Ledger, timeout_s: Optional[float] = None, poll_s: Optional[float] = None, placement: Optional[str] = None, config_dir=None, git_runner=None, now=None, sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None, owned_files: Optional[Sequence[str]] = None) -> remote_dispatch.CollectResult:
    """Poll git ls-remote until branch head is stable, verify ancestry and owned_files in a scratch bare clone, and record receipt.

    The engine never sends a follow-up to an agent: a rework is a new agent with its own submit,
    and the dispatch script only creates agents. This acceptance must not run while a follow-up is
    open, should one ever be added.
    """
    refuse = lambda r: remote_dispatch.CollectResult("refused", execution.dispatch_id, execution.task_id, execution.branch, None, r)
    slp, mono = (time.sleep if sleep_fn is None else sleep_fn), (time.monotonic if monotonic_fn is None else monotonic_fn)
    prep, err = _prepare_collect(execution, ledger=ledger, timeout_s=timeout_s, poll_s=poll_s, placement=placement, config_dir=config_dir, now=now)
    if err or prep is None: return refuse(err or "invalid_collect_args")
    sub_ev, cfg, lcfg, state_dir, url, repo_roots, ts, eff_pl, submit_ts, aid, tid, br, status_aid = prep
    meta: Dict[str, Any] = {}
    if execution.node_id and execution.attempt_id and os.path.lexists(mp := _meta_path(state_dir, tid, execution.node_id, execution.attempt_id)):
        try: meta = policy.read_config_object(pathlib.Path(mp), allow_checkout=True)
        except policy.ConfigFileError: return refuse("invalid_cursor_meta")
    base_sha, raw_pre = _valid_sha(execution.base_sha or (sub_ev.get("sha") if sub_ev else None) or meta.get("base_sha")), ((sub_ev.get("reason") if sub_ev else None) or "")
    pre_sha = (None if raw_pre == "pre_head:absent" else _valid_sha(raw_pre[9:])) if raw_pre.startswith("pre_head:") else _valid_sha(meta.get("pre_head"))
    if (raw_pre.startswith("pre_head:") and raw_pre != "pre_head:absent" and not pre_sha) or not base_sha: return refuse("missing_base_sha" if not base_sha else "invalid_collect_args")
    raw_owned = owned_files if owned_files is not None else meta.get("owned_files")
    if isinstance(raw_owned, (str, bytes)) or not isinstance(raw_owned, (list, tuple)) or (execution.node_type != "review" and not raw_owned) or any(accept._validate_owned_pattern(p)[1] for p in raw_owned): return refuse("missing_owned_files" if raw_owned is None else "invalid_owned_files")
    eff_owned, stale_shas = tuple(raw_owned), {s for s in (pre_sha, base_sha if execution.node_type != "review" else None) if s}
    start_m = mono()
    adopted_br = br
    if eff_pl == "claude_cloud":
        tok = meta.get("attempt_token")
        if not isinstance(tok, str) or not tok:
            return refuse("missing_claude_attempt_contract")
        try:
            ap, lp = _claude_contract_path(state_dir, "attempts", tok), _claude_contract_path(state_dir, "leases", tok)
            att_doc = policy.read_config_object(pathlib.Path(ap), allow_checkout=True)
            lease_doc = policy.read_config_object(pathlib.Path(lp), allow_checkout=True)
            att_map = att_doc.get("attempt") if isinstance(att_doc, Mapping) else None
            if not isinstance(att_map, Mapping) or lane_contract.validate_attempt(att_map) is not None or lane_contract.validate_lease(lease_doc) is not None:
                return refuse("invalid_claude_attempt_contract")
            attempt_rec = lane_contract.Attempt(**{f.name: att_map[f.name] for f in dataclasses.fields(lane_contract.Attempt)})
            lease_rec = lane_contract.Lease(**{f.name: lease_doc[f.name] for f in dataclasses.fields(lane_contract.Lease)})
        except (exec_local.ExecLocalError, policy.ConfigFileError, KeyError, TypeError, ValueError):
            return refuse("invalid_claude_attempt_contract")
        cur_ts = ts if now is not None else time.time()
        if att_doc.get("fenced"):
            _fence_and_settle_claude_attempt(state_dir, ledger, execution, tok, cur_ts)
            return refuse("claude_cloud_stale_attempt")
        statuses = reconcile_claude_cloud(state_dir, now=cur_ts)
        all_docs, _, _, _ = _load_claude_contracts(state_dir)
        superseded = any(
            doc.get("node_id") == execution.node_id and (doc.get("attempt") or {}).get("task_id") == tid
            and type((doc.get("attempt") or {}).get("attempt")) is int and doc["attempt"]["attempt"] > attempt_rec.attempt
            for doc in all_docs.values()
        )
        if statuses.get(tok) == "done":
            return refuse("already_collected")
        # An ambiguous submit's lease holds the slot past its deadline until the Workro-Attempt-UUID branch is collected.
        held = statuses.get(tok) == CLAUDE_HELD_STATUS and not superseded
        if not held and (superseded or statuses.get(tok) in ("stale", "orphaned") or lane_contract.lease_is_stale(lease_rec, cur_ts) is not False):
            _fence_and_settle_claude_attempt(state_dir, ledger, execution, tok, cur_ts)
            return refuse("claude_cloud_stale_attempt")
        rem_deadline = attempt_rec.deadline - cur_ts
        if rem_deadline <= 0 and not held:
            _fence_and_settle_claude_attempt(state_dir, ledger, execution, tok, cur_ts)
            return refuse("claude_cloud_stale_attempt")
        eff_timeout = float(cfg["wait_timeout_s"] if timeout_s is None else timeout_s)
        if not held:
            eff_timeout = min(eff_timeout, rem_deadline)
        matched_br, commit_sha, poll_err = _poll_claude_branch(
            lcfg.git_cmd, url, br, attempt_rec.attempt_token, tuple(stale_shas), state_dir, git_runner,
            eff_timeout, float(cfg["poll_s"] if poll_s is None else poll_s), repo_roots, mono, slp,
            push_credential=lcfg.push_credential,
            session_phase=lambda: _claude_session_phase(state_dir, execution.dispatch_id),
            clean_stop_absent=(raw_pre == "pre_head:absent"),
            had_pre_head=(pre_sha is not None),
        )
        clean_stop = False
        clean_stop_branch_sha: Optional[str] = None
        fail_reason: Optional[str] = None
        if poll_err == "claude_cloud_no_delivery":
            clean_stop, clean_stop_branch_sha, poll_err = True, commit_sha, None
            commit_sha = None
        elif poll_err == "claude_cloud_ambiguous_branch":
            fail_reason, commit_sha = poll_err, None
        elif poll_err:
            return refuse(poll_err)
        asked = False
        if commit_sha is not None:
            adopted_br = matched_br or br
            reread = _reread_delivery(start_m + eff_timeout, mono, slp)
            if commit_sha in stale_shas:
                fail_reason = "cursor_stale_head"
            else:
                verify_runner, seen_diffs = _diff_capturing_runner(git_runner, base_sha, commit_sha)
                try:
                    fail_reason = _verify_branch(
                        lcfg.git_cmd, url, adopted_br, commit_sha, base_sha, eff_owned, state_dir, repo_roots, verify_runner,
                        accept.DEFAULT_CMD_TIMEOUT_S, push_credential=lcfg.push_credential,
                        require_changes=(execution.node_type != "review"), expected_attempt_uuid=attempt_rec.attempt_token,
                        reread=reread,
                    )
                except _DeliveryUnanswered:
                    return refuse(_FETCH_NO_ANSWER)
                # _verify_branch reaches its diff only after the trailer and ancestry checks pass, so a captured
                # ask-only diff means a matching-trailer descendant whose sole change adds CLOUD_ASK.md.
                asked = execution.node_type == "implement" and fail_reason in (None, "cursor_out_of_scope") and _ask_only_diff(seen_diffs)
                if asked: fail_reason = None
            if fail_reason in _CRED_REFUSE_ERRORS: return refuse(fail_reason)
            def read_delivered() -> Tuple[Optional[str], Optional[str]]:
                return reread(
                    lambda t, **kw: _poll_ls_remote(
                        lcfg.git_cmd, url, adopted_br, git_runner, t, repo_roots,
                        strict=True, push_credential=lcfg.push_credential, **kw,
                    ),
                    _LS_NO_ANSWER, accept.DEFAULT_CMD_TIMEOUT_S,
                )
            if fail_reason is None and not asked:
                try:
                    # An empty answer is an answer: the branch is gone, so the delivery is unverified.
                    deliv_sha, deliv_err = read_delivered()
                except _DeliveryUnanswered:
                    return refuse(remote_dispatch.MISSING_READ_REASON)
                if deliv_err in _CRED_REFUSE_ERRORS: return refuse(deliv_err)
                if deliv_err or deliv_sha != commit_sha:
                    fail_reason = "claude_cloud_delivery_unverified"
        rec_ts = (ts + max(0.0, mono() - start_m)) if now is not None else time.time()
        # A held attempt is settled late by design; its contract receipt stays inside the attempt window.
        fin_ts = min(max(rec_ts, attempt_rec.started_at), attempt_rec.deadline) if held else rec_ts
        contract_receipt: Optional[lane_contract.Receipt] = None
        expired_fenced = False
        # A terminal Claude session proves an implement writer cannot push again after a result refusal.
        writer_stopped = clean_stop or bool(
            execution.node_type == "implement" and fail_reason in ("cursor_head_not_descendant", "cursor_empty_change", "cursor_out_of_scope")
            and _claude_session_phase(state_dir, execution.dispatch_id) == "ended"
        )
        if asked and _claude_session_phase(state_dir, execution.dispatch_id) == "ended":
            # The local CLI can end before the cloud writer's last push, so only a read after that answer proves the end.
            try:
                writer_stopped = read_delivered() == (commit_sha, None)
            except (_DeliveryUnanswered, OSError):
                writer_stopped = False
        if asked:
            # Same receipt shape as the agy ask path; the pointer names the branch and commit, never the file content.
            # Not passed through the free-text scrub: branch and SHA come from git, and the branch already passed the
            # sensitive-value filter when it was listed as a candidate.
            ask_lines, br_fits = _claude_ask_pointer(adopted_br, commit_sha)
            # A branch the pointer cannot carry whole is not adopted: no part of its name reaches the ledger.
            adopted_br = adopted_br if br_fits else br
            outcome, ev_kw, out_sha = "needs_human", dict(state="writer_unconfirmed", status="needs_human", reason="needs_human", exit_code=20, branch=adopted_br, ask_lines=ask_lines), None
            if attempt_rec.started_at <= fin_ts <= attempt_rec.deadline:
                contract_receipt = lane_contract.Receipt(attempt_token=tok, kind="write", outcome="failed", finished_at=fin_ts, base_sha=attempt_rec.base_sha, head_sha=commit_sha)
        elif fail_reason:
            outcome, ev_kw, out_sha = "failed", dict(state=("failed" if writer_stopped else "writer_unconfirmed"), status="failed", reason=fail_reason, exit_code=1), None
            if attempt_rec.started_at <= fin_ts <= attempt_rec.deadline:
                contract_receipt = lane_contract.Receipt(attempt_token=tok, kind="write", outcome="failed", finished_at=fin_ts, base_sha=attempt_rec.base_sha, head_sha=(commit_sha or attempt_rec.base_sha))
        elif commit_sha:
            contract_receipt = lane_contract.Receipt(attempt_token=tok, kind="write", outcome="succeeded", finished_at=fin_ts, base_sha=attempt_rec.base_sha, head_sha=commit_sha)
            if lane_contract.validate_receipt(contract_receipt, attempt_rec) is not None:
                _fence_and_settle_claude_attempt(state_dir, ledger, execution, tok, rec_ts)
                return refuse("claude_cloud_stale_attempt")
            outcome, ev_kw, out_sha = "pushed", dict(state="completed", status="completed", reason="pushed", exit_code=0, branch=adopted_br, commit=commit_sha), commit_sha
        elif clean_stop:
            session_phase = _claude_session_status(state_dir, execution.dispatch_id) or "ended"
            tip = clean_stop_branch_sha if isinstance(clean_stop_branch_sha, str) else None
            tip_label = tip if tip else "absent"
            reason = f"claude_cloud_no_delivery:session={session_phase}:branch_sha={tip_label}"
            outcome, ev_kw, out_sha = "failed", dict(state="failed", status="failed", reason=reason, exit_code=1), None
            if attempt_rec.started_at <= fin_ts <= attempt_rec.deadline:
                contract_receipt = lane_contract.Receipt(
                    attempt_token=tok, kind="write", outcome="failed", finished_at=fin_ts,
                    base_sha=attempt_rec.base_sha, head_sha=(tip or attempt_rec.base_sha),
                )
        else:
            outcome, ev_kw, out_sha = "timeout", dict(state="retryable_failed", status="backpressure", reason="claude_cloud_collect_timeout", exit_code=124), None
            if rec_ts >= attempt_rec.deadline and not held:
                _fence_claude_attempt(state_dir, tok)
                expired_fenced = True
                ev_kw = dict(state="failed", status="failed", reason="claude_cloud_collect_timeout", exit_code=124)
        with ledger.exclusive_lock():
            if outcome in ("pushed", "needs_human") and _check_claude_attempt_fenced(state_dir, execution):
                return refuse("claude_cloud_stale_attempt")
            release_reason = (
                (fail_reason or ev_kw.get("reason"))
                if writer_stopped
                else ("claude_cloud_stale_attempt" if expired_fenced else None)
            )
            if (re_err := _record_collect_receipt(ledger, execution, eff_pl, submit_ts, rec_ts, start_m, mono, ev_kw, sub_ev=sub_ev, release_reason=release_reason if isinstance(release_reason, str) else None)): return refuse(re_err)
            if contract_receipt is not None:
                _save_claude_receipt(state_dir, contract_receipt, attempt_rec)
        return remote_dispatch.CollectResult(outcome, aid, tid, adopted_br, ev_kw["exit_code"], ev_kw["reason"], out_sha)
    expected_task = br[len("workro/"):] if br.startswith("workro/") else ""
    if not expected_task: return refuse("invalid_collect_args")
    status_fn: Optional[Callable[[], str]] = None
    if eff_pl == PLACEMENT and execution.node_type != "review":
        status_fn = _cursor_status_fn(cfg, status_aid, config_dir=config_dir, repo_roots=repo_roots, state_dir=state_dir)
    last_agent_status: List[Optional[str]] = []
    poll_status_fn = status_fn
    if status_fn is not None:
        def poll_status_fn() -> str:
            try:
                status = status_fn()
            except Exception:
                status = "error"
            last_agent_status.append(status)
            return status
    verdict, commit_sha, fail_reason = _poll_cursor_branch(
        lcfg.git_cmd, url, br, base_sha, expected_task, tuple(stale_shas), eff_owned, state_dir, repo_roots, git_runner,
        float(cfg["wait_timeout_s"] if timeout_s is None else timeout_s),
        float(cfg["poll_s"] if poll_s is None else poll_s),
        mono, slp, push_credential=lcfg.push_credential, require_changes=(execution.node_type != "review"),
        status_fn=poll_status_fn,
    )
    asked, ask_release = verdict == "needs_human" and bool(commit_sha), None
    if (execution.node_type == "implement" and eff_pl == PLACEMENT and (asked or verdict in ("failed", "refused", "timeout"))
            and status_fn is not None):
        needs_proof = asked or fail_reason in ("cursor_head_not_descendant", "cursor_empty_change", "cursor_out_of_scope")
        if needs_proof:
            try:
                terminal_status = status_fn()
            except Exception:
                terminal_status = "error"
        elif last_agent_status:
            terminal_status = last_agent_status[-1]
        else:
            try:
                terminal_status = status_fn()
            except Exception:
                terminal_status = "error"
        if terminal_status == "FINISHED" and needs_proof:
            try:
                same_head = _poll_ls_remote(
                    lcfg.git_cmd, url, br, git_runner, accept.DEFAULT_CMD_TIMEOUT_S, repo_roots,
                    strict=True, push_credential=lcfg.push_credential,
                ) == (commit_sha, None)
            except OSError:
                # Scratch setup can fail before Git runs. Keep the receipt without confirming a release.
                same_head = False
            if same_head and asked:
                ask_release = "needs_human"
            elif same_head:
                terminal = fail_reason
                rec_ts = ts if now is not None else time.time()
                ev_kw = dict(state="failed", status="failed", reason=terminal, exit_code=1)
                if (re_err := _record_collect_receipt(ledger, execution, eff_pl, submit_ts, rec_ts, start_m, mono, ev_kw, sub_ev=sub_ev, release_reason=terminal)):
                    return refuse(re_err)
                return remote_dispatch.CollectResult("failed", aid, tid, br, 1, terminal, None)
        elif (
            terminal_status == "FINISHED"
            and verdict == "failed"
            and fail_reason == _CURSOR_FINISHED_WITHOUT_BRANCH_REASON
            and commit_sha is None
        ):
            rec_ts = ts if now is not None else time.time()
            ev_kw = dict(state="failed", status="failed", reason=fail_reason, exit_code=1)
            if (re_err := _record_collect_receipt(ledger, execution, eff_pl, submit_ts, rec_ts, start_m, mono, ev_kw, sub_ev=sub_ev, release_reason=fail_reason)):
                return refuse(re_err)
            return remote_dispatch.CollectResult("failed", aid, tid, br, 1, fail_reason, None)
        elif terminal_status in _CURSOR_TERMINAL_FAILURE_STATUSES and not needs_proof:
            terminal = _cursor_terminal_failure_reason(terminal_status)
            confirmed_dead = verdict == "failed" and fail_reason == terminal
            if not confirmed_dead and verdict == "timeout":
                try:
                    confirmed_dead = _poll_ls_remote(
                        lcfg.git_cmd, url, br, git_runner, accept.DEFAULT_CMD_TIMEOUT_S, repo_roots,
                        strict=True, push_credential=lcfg.push_credential,
                    ) == (commit_sha, None)
                except OSError:
                    confirmed_dead = False
            if confirmed_dead:
                rec_ts = ts if now is not None else time.time()
                ev_kw = dict(state="failed", status="failed", reason=terminal, exit_code=1)
                if (re_err := _record_collect_receipt(ledger, execution, eff_pl, submit_ts, rec_ts, start_m, mono, ev_kw, sub_ev=sub_ev, release_reason=terminal)):
                    return refuse(re_err)
                return remote_dispatch.CollectResult("failed", aid, tid, br, 1, terminal, None)
    if verdict == "refused": return refuse(fail_reason or "ls_remote_failed")
    rec_ts = ts if now is not None else time.time()
    if asked:
        ask_lines, _ = _claude_ask_pointer(br, commit_sha)
        outcome, ev_kw, out_sha = "needs_human", dict(state="writer_unconfirmed", status="needs_human", reason="needs_human", exit_code=20, branch=br, ask_lines=ask_lines), None
    elif verdict == "failed" and fail_reason:
        outcome, ev_kw, out_sha = "failed", dict(state="writer_unconfirmed", status="failed", reason=fail_reason, exit_code=1), None
    elif verdict == "pushed" and commit_sha:
        outcome, ev_kw, out_sha = "pushed", dict(state="completed", status="completed", reason="pushed", exit_code=0, branch=br, commit=commit_sha), commit_sha
    else:
        timeout_reason = fail_reason if fail_reason == _CURSOR_FINISHED_WITHOUT_MARKER_REASON else "cursor_cloud_collect_timeout"
        outcome, ev_kw, out_sha = "timeout", dict(state="retryable_failed", status="backpressure", reason=timeout_reason, exit_code=124), None
    if (re_err := _record_collect_receipt(ledger, execution, eff_pl, submit_ts, rec_ts, start_m, mono, ev_kw, sub_ev=sub_ev, release_reason=ask_release)): return refuse(re_err)
    return remote_dispatch.CollectResult(outcome, aid, tid, br, ev_kw["exit_code"], ev_kw["reason"], out_sha)

REVIEW_NONCE_BYTES, DEFAULT_REVIEW_VERDICT_FILE, REVIEW_VERDICT_MAX_BYTES = 12, "REVIEW_VERDICT.txt", 65536
REVIEW_BRANCH_HASH_HEX, REVIEW_BRANCH_SLUG_MAX, REVIEW_BRANCH_MAX_LEN = 32, 64, 239
_REVIEW_NODE_SLUG_RE, _REVIEW_FIRST_LINE_RE = re.compile(r"[^a-z0-9-]+"), re.compile(r"^VERDICT: (APPROVE|REJECT)$")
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
_valid_review_nonce = lambda v: type(v) is str and len(v) % 2 == 0 and bool(_ledger._REVIEW_NONCE_RE.fullmatch(v))
_valid_canonical_sha = lambda raw: s if (type(raw) is str and raw == raw.lower() and (s := _valid_sha(raw)) == raw) else None
_valid_review_repo = lambda r: type(r) is str and "/" in r and not _has_bad_prompt_chars(r) and bool(exec_local._REPO_KEY_RE.fullmatch(r)) and not exec_local._contains_sensitive_ledger_value(r)
_valid_review_base = lambda b: type(b) is str and not _has_bad_prompt_chars(b) and remote_dispatch._valid_tok(b) and not exec_local._contains_sensitive_ledger_value(b)
_valid_review_branch_arg = lambda b: type(b) is str and not _has_bad_prompt_chars(b) and accept._is_valid_branch_name(b) and not any(c.isspace() for c in b) and not exec_local._contains_sensitive_ledger_value(b)

def generate_review_nonce(nbytes: int = REVIEW_NONCE_BYTES) -> str:
    """Generate a cryptographically random hex nonce with >= 96 bits of entropy."""
    if type(nbytes) is not int or not (REVIEW_NONCE_BYTES <= nbytes <= 32):
        raise ValueError("review nonce must be between 12 (96 bits) and 32 (256 bits) bytes")
    return secrets.token_hex(nbytes)

def _valid_verdict_filename(val: Any) -> bool:
    if type(val) is not str or ".." in val or _has_bad_prompt_chars(val) or not _ledger._VERDICT_FILE_RE.fullmatch(val):
        return False
    lit, err = accept._validate_git_literal_path(val)
    return not err and lit == val and not accept._is_forbidden_git_config_path(lit) and not exec_local._contains_sensitive_ledger_value(val)

def review_branch_name(node_id: str, nonce: str, placement: str = "claude_cloud") -> str:
    """Build a per-dispatch cloud review branch name: rv-<slug>-<hash>-<nonce>, or a short rv-<hash>-<nonce> for the Cursor script."""
    try: exec_local._validate_identifier(node_id, "node_id")
    except exec_local.ExecLocalError as exc: raise ValueError("invalid_review_node_id") from exc
    if not _valid_review_nonce(nonce): raise ValueError("invalid_review_nonce")
    slug = (_REVIEW_NODE_SLUG_RE.sub("-", node_id.lower()).strip("-") or "node")[:REVIEW_BRANCH_SLUG_MAX].rstrip("-") or "node"
    nid_tag = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:REVIEW_BRANCH_HASH_HEX]
    branch = f"workro/rv-{nid_tag[:16]}-{nonce}" if placement == PLACEMENT else f"workro/rv-{slug}-{nid_tag}-{nonce}"
    if len(branch) > REVIEW_BRANCH_MAX_LEN or _has_bad_prompt_chars(branch) or not accept._is_valid_branch_name(branch) or exec_local._contains_sensitive_ledger_value(branch): raise ValueError("invalid_review_branch")
    return branch

_CLOUD_REVIEW_GOAL_REJECT_SENTENCE = (
    "A departure from the goal under this rule is a reason for VERDICT: REJECT, "
    "and the finding is written from line 4 on.\n"
)

def compose_cloud_review_prompt(*, repo: str, base: str, branch_to_review: str, receipt_sha: str, nonce: str, verdict_file: str = DEFAULT_REVIEW_VERDICT_FILE) -> str:
    """Compose the fixed cloud review prompt containing only whitelisted fields."""
    if not _valid_review_repo(repo): raise ValueError("invalid_review_repo")
    if not _valid_review_base(base): raise ValueError("invalid_review_base")
    if not _valid_review_branch_arg(branch_to_review): raise ValueError("invalid_branch_to_review")
    if not _valid_canonical_sha(receipt_sha): raise ValueError("invalid_receipt_sha")
    if not _valid_review_nonce(nonce): raise ValueError("invalid_review_nonce")
    if not _valid_verdict_filename(verdict_file): raise ValueError("invalid_verdict_file")
    return "\n".join((
        DEFAULT_SAMPLE_LINE, "",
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
        f"6. {accept_policy.REVIEW_TESTING_INSTRUCTION} The hosted CI runs the full suite.",
    )) + "\n"

def parse_cloud_review_verdict(raw_bytes: bytes, *, expected_nonce: str, expected_sha: str) -> Tuple[Optional[str], Optional[list], Optional[str]]:
    """Strictly parse and validate a cloud review verdict blob."""
    if not _valid_review_nonce(expected_nonce): return None, None, "nonce_mismatch"
    if not _valid_canonical_sha(expected_sha): return None, None, "sha_mismatch"
    if not isinstance(raw_bytes, (bytes, bytearray)): return None, None, "invalid_utf8"
    if len(raw_bytes) == 0: return None, None, "empty_verdict"
    if len(raw_bytes) > REVIEW_VERDICT_MAX_BYTES: return None, None, "oversize"
    try: text = bytes(raw_bytes).decode("utf-8")
    except UnicodeDecodeError: return None, None, "invalid_utf8"
    text = text.replace("\r\n", "\n")
    if _has_bad_prompt_chars(text, allow_tab_newline=True):
        return None, None, "control_chars"
    lines = text[:-1].split("\n") if text.endswith("\n") else text.split("\n")
    if not lines: return None, None, "empty_verdict"
    if not (m_first := _REVIEW_FIRST_LINE_RE.fullmatch(lines[0])): return None, None, "bad_first_line"
    if len(lines) < 3: return None, None, "missing_or_duplicate_fields"
    fields: Dict[str, str] = {}
    for ln in lines[1:3]:
        for key in ("NONCE", "SHA"):
            if ln.startswith(f"{key}: "):
                if key in fields: return None, None, "missing_or_duplicate_fields"
                fields[key] = ln[len(key) + 2:]; break
        else:
            return None, None, "missing_or_duplicate_fields"
    if len(fields) != 2: return None, None, "missing_or_duplicate_fields"
    if not _valid_review_nonce(fields["NONCE"]) or not secrets.compare_digest(fields["NONCE"], expected_nonce): return None, None, "nonce_mismatch"
    if not _valid_canonical_sha(fields["SHA"]) or not secrets.compare_digest(fields["SHA"], expected_sha): return None, None, "sha_mismatch"
    body = lines[3:]
    if body and any(ln.strip() for ln in body):
        pre_scrubbed = [_scrub_finding_shapes_uncut(ln) for ln in body[:_ledger.ASK_MAX_LINES]]
        scrubbed = remote_dispatch._scrub_ask_lines(pre_scrubbed)
        findings = [_scrub_finding_shapes(ln) for ln in scrubbed] if scrubbed else None
    else:
        findings = None
    return m_first.group(1).lower(), findings, None

def _scrub_finding_shapes_uncut(line: str) -> str:
    res = re.sub(r"\S+", lambda m: "[redacted]" if any(p.search(m.group(0)) for p in _FINDING_SCRUB_PATTERNS) else m.group(0), line)
    for pat in _FINDING_SCRUB_PATTERNS:
        res = pat.sub("[redacted]", res)
    return res

def _scrub_finding_shapes(line: str) -> str:
    out = remote_dispatch._truncate_utf8_bytes(_scrub_finding_shapes_uncut(line), _ledger.ASK_MAX_LINE_BYTES)
    if any(p.search(out) for p in _FINDING_SCRUB_PATTERNS):
        out = remote_dispatch._truncate_utf8_bytes(_scrub_finding_shapes_uncut(out), _ledger.ASK_MAX_LINE_BYTES)
        if any(p.search(out) for p in _FINDING_SCRUB_PATTERNS):
            return "[redacted]"
    return out

@dataclasses.dataclass(frozen=True)
class CloudReviewDispatchResult:
    status: str; submitted: Optional[bool]; retryable: bool; slot_kept: bool; node_id: str; task_id: str; attempt_id: int
    review_branch: Optional[str] = None; nonce: Optional[str] = None; receipt_sha: Optional[str] = None
    dispatched_agent_id: Optional[str] = None; verdict_file: Optional[str] = None; expires_at: Optional[float] = None
    reason: Optional[str] = None; exit_code: Optional[int] = None; execution: Optional[exec_local.ExecutionResult] = None

@dataclasses.dataclass(frozen=True)
class CloudReviewCollectResult:
    outcome: str; approved: bool; verdict: Optional[str]; reason: str; detail: Optional[str] = None
    dispatch_id: Optional[str] = None; task_id: Optional[str] = None; branch: Optional[str] = None
    commit: Optional[str] = None; exit_code: Optional[int] = None; findings: Optional[Tuple[str, ...]] = None; ledger_recorded: bool = False
    report_path: Optional[str] = None

def execute_cursor_cloud_review(dispatch: exec_local.DispatchRecord, *, receipt_sha: str, branch_to_review: str, placement: str = PLACEMENT, verdict_file: str = DEFAULT_REVIEW_VERDICT_FILE, ledger: _ledger.Ledger, handover=None, node=None, config_dir=None, runner=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, wait_timeout_s=None, pre_submit_check=None, nonce_fn: Optional[Callable[[], str]] = None, sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None) -> CloudReviewDispatchResult:
    """Dispatch a cloud review via shared cursor_cloud launch plumbing with a >=96-bit nonce and closed ledger record."""
    ex, info = _dispatch_cursor_core(dispatch, placement=placement, ledger=ledger, handover=handover, node=node, eff_p=f"review:{dispatch.node_id}", config_dir=config_dir, runner=runner, git_runner=git_runner, now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check, review_spec={"receipt_sha": receipt_sha, "branch_to_review": branch_to_review, "verdict_file": verdict_file, "wait_timeout_s": wait_timeout_s, "nonce_fn": nonce_fn}, sleep_fn=sleep_fn, monotonic_fn=monotonic_fn)
    return CloudReviewDispatchResult(ex.status, ex.submitted, ex.retryable, ex.slot_kept, ex.node_id, ex.task_id, ex.attempt_id, info.get("review_branch"), info.get("nonce"), _valid_canonical_sha(receipt_sha), ex.dispatch_id, verdict_file, info.get("expires_at"), ex.reason, ex.exit_code, ex)

def _read_git_blob_bytes(git_cmd: str, bare: str, obj_spec: str, home: str, scratch: str, git_runner, timeout: float) -> Tuple[Optional[bytes], Optional[str]]:
    argv, env = [git_cmd, "-C", bare, "-c", f"core.hooksPath={os.devnull}", "cat-file", "blob", obj_spec], _git_env(home, scratch)
    try:
        if git_runner is None:
            p = subprocess.run(argv, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            return (p.stdout, None) if p.returncode == 0 else (None, "fetch_failed")
        raw = git_runner(argv, cwd=home, env=env, timeout=timeout)
        rc, out = (raw.returncode, raw.stdout) if isinstance(raw, (exec_local.CommandResult, accept.CommandResult)) else ((raw[0], raw[1]) if isinstance(raw, tuple) and len(raw) >= 2 else (None, None))
        if type(rc) is not int or rc != 0: return None, "fetch_failed"
        if isinstance(out, (bytes, bytearray)): return bytes(out), None
        return (None, "invalid_utf8") if (isinstance(out, str) and "\ufffd" in out) else ((out.encode("utf-8"), None) if isinstance(out, str) else (None, "fetch_failed"))
    except Exception:
        return None, "fetch_failed"

def _verify_and_read_review_verdict(git_cmd: str, url: str, branch: str, commit_sha: str, receipt_sha: str, verdict_file: str, state_dir: str, repo_roots: Sequence[str], git_runner, timeout: float, *, push_credential=None, cursor_review: bool = False) -> Tuple[Optional[bytes], Optional[str], Optional[str]]:
    ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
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
        if not ok(csize := run("-C", bare, "cat-file", "-s", obj_spec)) or not csize[0].stdout.strip().isdigit(): return None, "fetch_failed", None
        bsize = int(csize[0].stdout.strip())
        if bsize <= 0 or bsize > REVIEW_VERDICT_MAX_BYTES: return None, ("empty_verdict" if bsize <= 0 else "oversize"), None
        raw_bytes, rerr = _read_git_blob_bytes(git_cmd, bare, obj_spec, home, scratch, git_runner, timeout)
        if rerr or raw_bytes is None: return None, rerr or "fetch_failed", None
        return (None, ("empty_verdict" if not raw_bytes else "oversize"), None) if not (0 < len(raw_bytes) <= REVIEW_VERDICT_MAX_BYTES) else (raw_bytes, None, None)

    with _fetched_bare(git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout, push_credential=push_credential, extra_fetch_args=("--depth=2", "--filter=blob:none")) as (bare, home, scratch, run, ferr):
        if ferr in _CRED_REFUSE_ERRORS: return None, None, ferr
        if ferr: return None, ("fetch_failed" if ferr == "cursor_fetch_failed" else "stale_or_wrong_tip"), None
        if commit_sha == receipt_sha: return None, "stale_or_wrong_tip", None
        if not ok(cat_c := run("-C", bare, "cat-file", "-p", commit_sha)): return None, "fetch_failed", None
        parents = [ln[7:].strip() for ln in cat_c[0].stdout.split("\n\n", 1)[0].splitlines() if ln.startswith("parent ")]
        if len(parents) != 1 or _valid_sha(parents[0]) != receipt_sha: return None, "invalid_commit_parent", None
        if not ok(dif := run("-C", bare, "-c", "core.quotepath=off", "diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id", receipt_sha, commit_sha)): return None, "fetch_failed", None
        out = dif[0].stdout
        if not out or not out.endswith("\x00"): return None, "extra_or_missing_files", None
        rows, perr = accept._parse_git_diff_raw_z(out)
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

    with _fetched_bare(git_cmd, url, branch, commit_sha, state_dir, repo_roots, git_runner, timeout, push_credential=push_credential, extra_fetch_args=("--depth=1", f"--filter=blob:limit={REVIEW_VERDICT_MAX_BYTES + 1}")) as (bare2, home2, scratch2, run2, ferr2):
        if ferr2 in _CRED_REFUSE_ERRORS: return None, None, ferr2
        if ferr2: return None, ("fetch_failed" if ferr2 == "cursor_fetch_failed" else "stale_or_wrong_tip"), None
        if not ok(probe := run2("-C", bare2, "cat-file", "-e", obj_spec)):
            if cursor_review and not filtered_out(bare2, run2, probe, blob_sha):
                return None, "fetch_failed", None
            return None, "oversize", None
        return _read_checked(bare2, home2, scratch2, run2)

def _claude_review_unparseable_reason(detail: Optional[str]) -> str:
    """Map cloud review parse/structure failures to existing MALFORMED_VERDICT reasons for claude_cloud."""
    if detail == "oversize":
        return "invalid_review_verdict_size"
    if detail == "wrong_verdict_file":
        return "missing_verdict_file"
    return "invalid_review_verdict"


def _materialize_claude_review_verdict(
    *,
    ledger: _ledger.Ledger,
    ex: exec_local.ExecutionResult,
    sub_ev: Mapping[str, Any],
    lcfg: exec_local.LocalExecConfig,
    url: str,
    rec_branch: str,
    commit_sha: str,
    rec_sha: str,
    state_dir: str,
    repo_roots: Sequence[str],
    git_runner: Any,
    approved: bool,
    findings: Optional[List[str]],
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Write a strict 5-key verdict JSON bound to base..receipt_sha so existing review acceptance can consume it."""
    events_now = ledger.read_events()
    writer_id = exec_local.resolve_writer_node_id(events_now, ex.node_id, state_dir=state_dir)
    if writer_id is not None:
        writer_sub, writer_rec = exec_local._bound_writer_completed_pair(events_now, state_dir, ex.node_id)
        trusted = lambda claimed, model: fam if (fam := accept.normalize_family(claimed)) and fam == accept.infer_family_from_model(model) else None
        w_fam = trusted(writer_sub.get("family"), writer_sub.get("model")) if isinstance(writer_sub, Mapping) else None
        r_fam = trusted(sub_ev.get("family"), sub_ev.get("model"))
        tip_ok = bool(writer_rec) and accept._normalize_git_sha(writer_rec.get("commit")) == rec_sha
        if not (w_fam and r_fam and w_fam != r_fam and tip_ok):
            fam_err = (
                "review_tip_mismatch" if (w_fam and r_fam and not tip_ok)
                else ("same_family_reviewer" if (w_fam and w_fam == r_fam and tip_ok) else "unknown_reviewer_family")
            )
            return None, fam_err, None
    base_sha = _valid_sha(ex.base_sha or sub_ev.get("sha"))
    repo_key = ex.target_repo_key or sub_ev.get("repo")
    if not base_sha or not _valid_review_repo(repo_key):
        return None, "invalid_review_verdict", None
    with _fetched_bare(
        lcfg.git_cmd, url, rec_branch, commit_sha, state_dir, repo_roots, git_runner,
        accept.DEFAULT_CMD_TIMEOUT_S, push_credential=lcfg.push_credential,
    ) as (bare, _, _, run, ferr):
        if ferr in _CRED_REFUSE_ERRORS:
            return None, None, ferr
        if ferr == _FETCH_NO_ANSWER:
            return None, None, ferr
        if ferr or not bare:
            return None, "invalid_review_verdict", None
        diff_sha256, _, diff_err = accept.compute_diff_sha256(
            bare, base_sha, rec_sha, runner=lambda argv, **_: run(*argv[1:])[0],
        )
        if diff_err or not diff_sha256:
            return None, None, _FETCH_NO_ANSWER
    pinned_diff = sub_ev.get("diff_sha256")
    if pinned_diff is not None and accept._normalize_sha256(pinned_diff) != diff_sha256:
        return None, "review_diff_hash_mismatch", None
    findings_text = "\n".join(findings).strip() if findings else ""
    verdict_val = "approve" if approved else (f"reject: {findings_text}" if findings_text else "reject")
    verdict_doc = {
        "repo": repo_key,
        "base": base_sha,
        "tip": rec_sha,
        "diff_sha256": diff_sha256,
        "verdict": verdict_val,
    }
    clean_v, v_err, _ = accept._validate_strict_verdict(verdict_doc, expected_binding=(repo_key, base_sha, rec_sha))
    if clean_v is None or v_err is not None:
        return None, "invalid_review_verdict", None
    raw_json = (json.dumps(verdict_doc, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    try:
        vpath = exec_local.verdict_path_for(state_dir, ex.task_id, ex.node_id, ex.attempt_id)
        if accept._validate_verdict_path(vpath, state_dir=state_dir)[2] or os.path.islink(vpath) or (os.path.isfile(vpath) and pathlib.Path(vpath).read_bytes() != raw_json):
            return None, "review_verdict_write_failed", None
        if not os.path.isfile(vpath):
            exec_local._atomic_write_bytes(vpath, raw_json)
        return os.path.relpath(vpath, state_dir), None, None
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None, "review_verdict_write_failed", None


def _cursor_review_head(state_dir, ex, submit, *, head=None, seen_at=None) -> Tuple[Optional[str], Optional[str]]:
    """Read the pinned head, or save the first on-time observation under the caller's ledger lock."""
    try:
        path = pathlib.Path(_meta_path(state_dir, ex.task_id, ex.node_id, ex.attempt_id))
        meta = policy.read_config_object(path, allow_checkout=True)
        binding = ("review_nonce", "receipt_sha", "review_verdict_file", "dispatched_agent_id", "expires_at")
        if any(meta.get(key) != submit.get(key) for key in binding):
            return None, "invalid_cursor_meta"
        if "review_head" in meta:
            head, seen_at = meta["review_head"], meta.get("review_head_seen_at")
        elif head is None:
            return None, None
        if (not _valid_canonical_sha(head) or head == submit["receipt_sha"]
                or type(seen_at) not in (int, float) or type(submit.get("timestamp")) not in (int, float)
                or not submit["timestamp"] <= seen_at <= submit["expires_at"]):
            return None, "invalid_cursor_meta"
        if "review_head" not in meta:
            meta.update(review_head=head, review_head_seen_at=seen_at)
            remote_adapter._write_json(path, meta)
        return head, None
    except (OSError, ValueError):
        return None, "invalid_cursor_meta"


def collect_cursor_cloud_review(dispatch_result: Any, *, ledger: _ledger.Ledger, timeout_s: Optional[float] = None, poll_s: Optional[float] = None, placement: Optional[str] = None, config_dir=None, git_runner=None, now=None, sleep_fn: Optional[Callable[[float], None]] = None, monotonic_fn: Optional[Callable[[], float]] = None, reported_agent_id: Optional[str] = None) -> CloudReviewCollectResult:
    """Collect a cloud review verdict from the recorded branch via shared poll/fetch plumbing and cat-file."""
    if isinstance(dispatch_result, CloudReviewDispatchResult):
        ex, caller_br, aid, tid, st_ok = dispatch_result.execution, dispatch_result.review_branch, (dispatch_result.dispatched_agent_id or (dispatch_result.execution.dispatch_id if dispatch_result.execution else None)), dispatch_result.task_id, (dispatch_result.status == "submitted" and dispatch_result.submitted is True and dispatch_result.execution is not None)
    elif isinstance(dispatch_result, exec_local.ExecutionResult):
        ex, caller_br, aid, tid, st_ok = dispatch_result, dispatch_result.branch, dispatch_result.dispatch_id, dispatch_result.task_id, (dispatch_result.status == "submitted" and dispatch_result.submitted is True)
    else:
        return CloudReviewCollectResult("refused", False, None, "invalid_collect_args")
    refuse = lambda r, d=None: CloudReviewCollectResult("refused", False, None, r, d, aid, tid, caller_br)
    if ex is None or not st_ok: return refuse("not_submitted")
    if ex.node_type != "review": return refuse("invalid_review_node_type")
    slp, mono = (time.sleep if sleep_fn is None else sleep_fn), (time.monotonic if monotonic_fn is None else monotonic_fn)
    prep, err = _prepare_collect(ex, ledger=ledger, timeout_s=timeout_s, poll_s=poll_s, placement=placement, config_dir=config_dir, now=now, branch_override=caller_br, aid_override=aid, status_ok=st_ok, require_submit=True)
    if err or prep is None: return refuse(err or "invalid_collect_args")
    sub_ev, cfg, lcfg, state_dir, url, repo_roots, ts, eff_pl, submit_ts, aid, tid, caller_br, status_aid = prep
    claude = eff_pl == "claude_cloud"
    rec_branch, rec_nonce, rec_sha, rec_aid, rec_vf, raw_exp = sub_ev.get("branch"), sub_ev.get("review_nonce"), sub_ev.get("receipt_sha"), sub_ev.get("dispatched_agent_id"), (sub_ev.get("review_verdict_file") or DEFAULT_REVIEW_VERDICT_FILE), sub_ev.get("expires_at")
    rec_exp = float(raw_exp) if (type(raw_exp) in (int, float) and math.isfinite(raw_exp) and raw_exp >= 0) else None
    if not _valid_review_nonce(rec_nonce) or not _valid_canonical_sha(rec_sha) or not _valid_agent_id(rec_aid) or rec_aid != sub_ev.get("sample_ref") or rec_aid != aid or not _valid_verdict_filename(rec_vf):
        return refuse("invalid_review_dispatch_record")
    try: expected_br = review_branch_name(ex.node_id, rec_nonce, eff_pl)
    except ValueError: return refuse("invalid_review_dispatch_record")
    if rec_branch != expected_br: return refuse("invalid_review_dispatch_record")
    if caller_br != rec_branch: return refuse("review_branch_mismatch", "wrong_branch")
    start_m, closed = mono(), {"branch": rec_branch, "review_nonce": rec_nonce, "receipt_sha": rec_sha, "dispatched_agent_id": rec_aid, "review_verdict_file": rec_vf}
    def _record(rec_ts_val: float, outcome: str, approved: bool, out_v: str, reason: str, exit_code: int, ev_st: str, detail: Optional[str] = None, out_commit: Optional[str] = None, out_findings: Optional[list] = None, report_path: Optional[str] = None) -> CloudReviewCollectResult:
        ev_kw: Dict[str, Any] = dict(state=ev_st, status=ev_st, reason=reason, exit_code=exit_code, review_verdict=out_v, **closed, **({"commit": out_commit} if out_commit is not None else {}), **({"review_findings": out_findings} if out_findings else {}), **({"report_path": report_path} if report_path is not None else {}))
        if (re_err := _record_collect_receipt(ledger, ex, eff_pl, submit_ts, rec_ts_val, start_m, mono, ev_kw, sub_ev=sub_ev)): return refuse(re_err)
        return CloudReviewCollectResult(outcome, approved, out_v, reason, detail, aid, tid, rec_branch, out_commit, exit_code, (tuple(out_findings) if out_findings else None), True, report_path)
    commit_sha = None
    if not claude and rec_exp is not None:
        commit_sha, err = _cursor_review_head(state_dir, ex, sub_ev)
        if err: return refuse(err)
    if rec_exp is None or (ts > rec_exp and commit_sha is None):
        return _record((ts if now is not None else time.time()), "late", False, "late", "review_verdict_late", 1, "failed")
    if reported_agent_id is not None and (not _valid_agent_id(reported_agent_id) or not secrets.compare_digest(reported_agent_id, rec_aid)):
        bad_reason = _claude_review_unparseable_reason("agent_mismatch") if claude else "review_unparseable"
        return _record((ts if now is not None else time.time()), "unparseable", False, "unparseable", bad_reason, 1, "failed", "agent_mismatch")
    rec_ts = ts
    if commit_sha is None:
        wait = float(cfg["wait_timeout_s"] if timeout_s is None else timeout_s)
        if not claude and timeout_s is None:
            wait = min(wait, rec_exp - ts)
        commit_sha, poll_err = _poll_until_stable(
            lcfg.git_cmd, url, rec_branch, git_runner, wait, float(cfg["poll_s"] if poll_s is None else poll_s),
            repo_roots, mono, slp, push_credential=lcfg.push_credential, start_sha=None if claude else rec_sha,
            status_fn=None if claude else _cursor_status_fn(cfg, status_aid, config_dir=config_dir, repo_roots=repo_roots, state_dir=state_dir),
        )
        if poll_err: return refuse(poll_err)
        rec_ts = (ts + max(0.0, mono() - start_m)) if now is not None else time.time()
        late = rec_ts > rec_exp and (claude or commit_sha is not None)
        if late:
            commit_sha = None
        # Another collector may have seen a stable Cursor head while this one was polling.
        with ledger.exclusive_lock():
            if not claude:
                commit_sha, err = _cursor_review_head(state_dir, ex, sub_ev, head=commit_sha, seen_at=rec_ts)
                if err: return refuse(err)
            if commit_sha is None:
                if late:
                    return _record(rec_ts, "late", False, "late", "review_verdict_late", 1, "failed")
                return _record(rec_ts, "missing", False, "missing", "review_verdict_missing", 124, "failed")
    raw_bytes, udetail, cred_err = _verify_and_read_review_verdict(
        lcfg.git_cmd, url, rec_branch, commit_sha, rec_sha, rec_vf, state_dir, repo_roots, git_runner,
        accept.DEFAULT_CMD_TIMEOUT_S, push_credential=lcfg.push_credential, cursor_review=not claude,
    )
    if udetail == "stale_or_wrong_tip" and rec_ts > rec_exp:
        return _record(rec_ts, "late", False, "late", "review_verdict_late", 1, "failed")
    if cred_err in _CRED_REFUSE_ERRORS: return refuse(cred_err)
    # The pushed verdict is still there: write no row, so that the next collect reads it again.
    if udetail == "fetch_failed" and not claude: return refuse(_FETCH_NO_ANSWER)
    verdict, findings = (None, None)
    if udetail is None and raw_bytes is not None:
        verdict, findings, udetail = parse_cloud_review_verdict(raw_bytes, expected_nonce=rec_nonce, expected_sha=rec_sha)
    if udetail is not None or verdict not in ("approve", "reject"):
        eff_detail = udetail or "bad_first_line"
        bad_reason = _claude_review_unparseable_reason(eff_detail) if claude else "review_unparseable"
        return _record(rec_ts, "unparseable", False, "unparseable", bad_reason, 1, "failed", eff_detail)
    approved = verdict == "approve"
    rel_report_path, mat_err, mat_read_err = _materialize_claude_review_verdict(
        ledger=ledger, ex=ex, sub_ev=sub_ev, lcfg=lcfg, url=url,
        rec_branch=rec_branch, commit_sha=commit_sha, rec_sha=rec_sha,
        state_dir=state_dir, repo_roots=repo_roots, git_runner=git_runner,
        approved=approved, findings=findings,
    )
    if mat_read_err in _CRED_REFUSE_ERRORS or (mat_read_err == _FETCH_NO_ANSWER and not claude):
        return refuse(mat_read_err)
    if mat_err or rel_report_path is None:
        bad_reason = mat_err or "invalid_review_verdict"
        if bad_reason == "invalid_review_verdict" and not claude: bad_reason = "review_unparseable"
        return _record(rec_ts, "unparseable", False, "unparseable", bad_reason, 1, "failed", mat_err or "invalid_review_verdict")
    return _record(rec_ts, verdict, approved, verdict, ("review_approved" if approved else "review_rejected"), 0, "completed", None, commit_sha, findings, rel_report_path)
