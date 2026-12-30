"""Thin non-local dispatch and wait adapter over operator-configured agy-dispatch.sh."""
from __future__ import annotations
import collections, dataclasses, datetime, errno, fcntl, hashlib, json, math, os, pathlib, re, selectors, shlex, signal, stat, subprocess, sys, tempfile, threading, time, uuid
from contextlib import contextmanager
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit
from . import accept, automerge, exec_local, exec_local_config, gateway_usage, ledger as _ledger, load_telemetry, orca_probe, orca_remote, policy, preflight_gate, readings, remote_adapter, rule_bundle, vm_adapter
from .host_reservations import unknown_submitted_nodes
from .route import remote_dispatch_exclusion
from .scheduler import is_needs_human_receipt
DEFAULT_COLLECT_TIMEOUT_S, SUBMIT_POINT, VALID_WHERES, NO_REAL_SAMPLES_LINE, ALLOWED_FILES_PREFIX = 5400.0, "remote_dispatch_invoked", ("cloud", "local"), "真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）", "允许写入的文件："
DEADLINE_UTC_PREFIX = "截止时间（UTC）："
ACCEPTANCE_ENV_LINE = "验收环境：macOS，临时目录位于符号链接下，测试使用临时目录前需用 os.path.realpath 解析为真实路径"
CollectResult = collections.namedtuple("CollectResult", "outcome terminal task_id branch exit_code reason commit", defaults=(None, None, None))
_valid_tok = lambda v: exec_local._is_canonical_str(v) and ".." not in v and not v.startswith("-") and not any(c.isspace() for c in v) and not exec_local._contains_secret_shape(v)
_valid_wait_timeout = lambda v: type(v) in (int, float) and 0 < v <= 86400.0
HOST_BINDING_NONE = "remote_host_none"
# Stall window for a remote wait (live run w4live), overridable as stall_timeout_s in config.
# agy-dispatch.sh wait prints nothing until the first push, so output silence is not a reliable
# progress signal: the window never fires before the wait timeout (see _run_wait).
DEFAULT_STALL_TIMEOUT_S = 900.0
REMOTE_STALL_REASON = "remote_stall_no_progress"
# Only the cloud launch mode of agy-dispatch.sh starts Agy with pre-approved tool permissions
# (--dangerously-skip-permissions); the local mode can stop at an interactive permission prompt.
AGY_CLOUD_PREAPPROVED_WHERE = "cloud"
AGY_CLOUD_LANE = "agy-cloud"
AGY_NATIVE_CLOUD_PLACEMENT = "agy_native_cloud"
AGY_CLOUD_PLACEMENTS = frozenset({"agy_cloud", AGY_NATIVE_CLOUD_PLACEMENT})
CODEX_CLOUD_PLACEMENT = "codex_cloud"
CODEX_CLOUD_SUBMIT_POINT = "codex_cloud_invoked"
CODEX_CLOUD_DEFAULT_IDENTITY_NAME = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_NAME
CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL = exec_local_config.CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL
CLOUD_BRANCH_PLACEMENTS = frozenset({"agy_cloud", AGY_NATIVE_CLOUD_PLACEMENT, CODEX_CLOUD_PLACEMENT})
CLOUD_ASK_FILE = "CLOUD_ASK.md"
_RESPONSE_MAX_LINES = 20
_IMMUTABLE_BASE_PLACEMENTS = frozenset({"agy_cloud", AGY_NATIVE_CLOUD_PLACEMENT, CODEX_CLOUD_PLACEMENT, "remote-a"})
def _validate_remote_field(fn: Callable[[Any], Any], raw: Any) -> Any:
    try:
        val = fn(raw)
    except ValueError:
        return None
    if val is None or (isinstance(val, str) and exec_local._contains_secret_shape(val)):
        return None
    return val
def load_remote_config(config_dir=None, *, check_exec: bool = False, lane: Optional[str] = None,
                       repo: Optional[str] = None, require_worktree: bool = True) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Prefer lane worktree_by_repo, global worktree_by_repo, then the inherited worktree."""
    try:
        doc = exec_local._read_regular_json(policy.resolve_config_dir(config_dir) / "local-exec.json", missing_code="missing_exec_config", invalid_code="invalid_exec_config")
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    if (rd := doc.get("remote_dispatch")) is not None and type(rd) is not dict:
        return None, "invalid_exec_config"
    if (by_lane := doc.get("remote_dispatch_by_lane")) is not None and type(by_lane) is not dict:
        return None, "invalid_exec_config"
    rd, cfg, tok = (rd or {}), {"host": None, "base": None, "wait_timeout_s": DEFAULT_COLLECT_TIMEOUT_S}, (lambda v: v if _valid_tok(v) else None)
    fields = (("remote_dispatch_script", "script", True, remote_adapter.validate_entry_path, "remote_dispatch_script"), ("remote_host", "host", True, remote_adapter.validate_handle, "remote_host"), ("remote_worktree", "worktree", True, tok, "remote_worktree"), ("remote_where", "where", True, lambda v: v if v in VALID_WHERES else None, "remote_where"), ("remote_base", "base", False, tok, "remote_base"), ("remote_wait_timeout_s", "wait_timeout_s", False, lambda v: float(v) if _valid_wait_timeout(v) else None, "wait_timeout_s"), ("remote_stall_timeout_s", "stall_timeout_s", False, lambda v: float(v) if _valid_wait_timeout(v) else None, "stall_timeout_s"))
    by_sub = {sub: (req, fn, ek) for _, sub, req, fn, ek in fields}
    top_map = doc.get("remote_worktree_by_repo")
    nested_map = rd.get("worktree_by_repo")
    if top_map is not None and nested_map is not None and top_map != nested_map:
        return None, "invalid_remote_worktree"
    try:
        raw_worktrees = nested_map if nested_map is not None else top_map
        repo_worktrees = exec_local_config._parse_remote_worktrees({} if raw_worktrees is None else raw_worktrees, _valid_tok)
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    for lk, lv in (by_lane or {}).items():
        if not _valid_tok(lk) or type(lv) is not dict:
            return None, "invalid_exec_config"
        if exec_local_config.is_codex_cloud_lane_entry(lk, lv):
            try:
                exec_local_config.parse_codex_cloud_lane_config(lv, check_exec=False, check_dirs=False, require_worktree=False)
            except exec_local.ExecLocalError:
                return None, "invalid_exec_config"
            continue
        if set(lv).difference(by_sub, {"worktree_by_repo"}):
            return None, "invalid_exec_config"
        for sub, val in lv.items():
            if sub == "worktree_by_repo":
                try:
                    overrides = exec_local_config._parse_remote_worktrees(val, _valid_tok)
                except exec_local.ExecLocalError as exc:
                    return None, exc.code
                if lk == lane:
                    repo_worktrees.update(overrides)
                continue
            if val is None:
                continue
            req, fn, ek = by_sub[sub]
            if val == "" and req and sub != "host":
                return None, f"missing_{ek}"
            if _validate_remote_field(fn, val) is None:
                return None, f"invalid_{ek}"
    ov = by_lane.get(lane) if (by_lane and isinstance(lane, str)) else None
    if ov is not None and exec_local_config.is_codex_cloud_lane_entry(lane, ov):
        ov = None
    for top, sub, req, fn, ek in fields:
        a, b = doc.get(top), rd.get(sub)
        if a is not None and b is not None and (isinstance(a, bool) != isinstance(b, bool) or a != b):
            return None, f"invalid_{ek}"
        default_raw = b if b is not None else a
        raw = (ov.get("host") if sub == "host" else (ov[sub] if sub in ov else default_raw)) if ov is not None else default_raw
        if sub == "worktree":
            if raw not in (None, "") and _validate_remote_field(fn, raw) is None:
                return None, f"invalid_{ek}"
            raw = repo_worktrees.get(repo, raw) if isinstance(repo, str) else raw
            req = require_worktree
            if not req and raw == "":
                raw = None
        if raw in (None, "") and req and not (ov is not None and sub == "host"):
            return None, f"missing_{ek}"
        if raw is not None:
            if (val := _validate_remote_field(fn, raw)) is None:
                return None, f"invalid_{ek}"
            cfg[sub] = val
    return (None, "remote_dispatch_script_not_executable") if (check_exec and (not os.path.isfile(cfg["script"]) or not os.access(cfg["script"], os.X_OK))) else (cfg, None)
def stall_timeout_s(cfg: Optional[Mapping[str, Any]]) -> Optional[float]:
    """Configured stall window (stall_timeout_s), else DEFAULT_STALL_TIMEOUT_S; None without config."""
    return None if not cfg else cfg.get("stall_timeout_s", DEFAULT_STALL_TIMEOUT_S)


def _agy_cloud_where(dispatch: exec_local.DispatchRecord, placement: str, cfg: Mapping[str, Any]) -> str:
    """The agy-cloud lane without an explicit host launches pre-approved; other lanes keep their where."""
    if placement == "agy_cloud" and dispatch.lane == AGY_CLOUD_LANE and cfg["host"] is None:
        return AGY_CLOUD_PREAPPROVED_WHERE
    return cfg["where"]


def _parse_dispatch_stdout(stdout: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    kv: Dict[str, str] = {}
    for raw in stdout.splitlines():
        if not (s := raw.strip()) or s.startswith(("dispatch-record", "{")):
            continue
        parts = s.split()
        toks = parts if all(k and sep for k, sep, _ in (p.partition("=") for p in parts)) else (s,)
        for k, sep, v in (tok.partition("=") for tok in toks):
            if sep and k in ("terminal", "branch") and (not v or kv.setdefault(k, v) != v):
                return None, None, f"invalid_remote_{k}"
    return ((None, None, "missing_remote_terminal" if not t else "invalid_remote_terminal") if (not (t := kv.get("terminal")) or ".." in t or not remote_adapter._TOKEN_RE.fullmatch(t) or exec_local._contains_sensitive_ledger_value(t))
            else (t, None, "missing_remote_branch" if not b else "invalid_remote_branch") if (not (b := kv.get("branch")) or not accept._is_valid_branch_name(b) or exec_local._contains_sensitive_ledger_value(b)) else (t, b, None))
def _parse_wait_frames(stdout: str) -> Tuple[List[str], Optional[List[str]], Optional[str], Optional[List[str]]]:
    """Split wait stdout into (outside, ask_lines, ask_file, response_lines), suppressing framed blocks from outside."""
    outside: List[str] = []
    ask: Optional[List[str]] = None
    ask_file: Optional[str] = None
    response: Optional[List[str]] = None
    cur_kind: Optional[str] = None
    cur_lines: Optional[List[str]] = None
    cur_ask_file: Optional[str] = None
    for raw in stdout.replace("\r\n", "\n").split("\n"):
        if cur_kind == "ask":
            if raw == "ask-end":
                if ask is None:
                    ask = cur_lines
                    ask_file = cur_ask_file
                cur_kind, cur_lines, cur_ask_file = None, None, None
            elif raw.startswith("ask| ") and cur_lines is not None:
                cur_lines.append(raw[5:])
        elif cur_kind == "response":
            if raw == "response-end":
                if response is None:
                    response = cur_lines
                cur_kind, cur_lines = None, None
            elif raw.startswith("response| ") and cur_lines is not None:
                cur_lines.append(raw[10:])
        elif raw == "ask-begin" or raw.startswith("ask-begin "):
            cur_kind, cur_lines = "ask", []
            toks = raw.split()[1:]
            kv = dict(t.split("=", 1) for t in toks if "=" in t)
            cur_ask_file = CLOUD_ASK_FILE if (kv.get("file") == CLOUD_ASK_FILE and kv.get("unreadable") != "1") else None
        elif raw == "response-begin" or raw.startswith("response-begin "):
            cur_kind, cur_lines = "response", []
        else:
            outside.append(raw)
    return outside, ask, ask_file, response


def _split_wait_stdout(stdout: str) -> Tuple[List[str], Optional[List[str]]]:
    outside, ask, _, _ = _parse_wait_frames(stdout)
    return outside, ask


def _parse_wait_commit(stdout: str, branch: str) -> Tuple[Optional[str], bool]:
    ref, found = f"refs/heads/{branch}", set()
    for parts in ((s[10:].strip() if s.startswith("ls-remote:") else s).split() for raw in _split_wait_stdout(stdout)[0] if (s := raw.strip()) and not s.startswith(("dispatch-record", "{", "ask| ", "response| "))):
        if any(t.startswith("branch=") and t[7:] != branch for t in parts):
            continue
        found.update(sha for c in (([parts[0]] if len(parts) == 2 and parts[1] == ref else []) + [t.split("=", 1)[1] for t in parts if t.startswith(("commit=", "sha="))]) if (sha := accept._normalize_git_sha(c)))
    return (None, True) if len(found) > 1 else ((next(iter(found)), False) if found else (None, False))


def _parse_wait_usage(stdout: str) -> Optional[Dict[str, Any]]:
    parsed: Dict[str, Any] = {}
    for raw in _split_wait_stdout(stdout)[0]:
        if not (s := raw.strip()) or s.startswith("dispatch-record"): continue
        if s.startswith("usage={") and s.endswith("}") and (doc := exec_local._try_parse_json_obj(s[6:])) is not None:
            items = [(k, v) for k, v in doc.items() if k in ("input_tokens", "output_tokens", "cost_usd", "duration_s", "source")]
        elif s.startswith(("status=", "usage ")):
            items = [("source" if k == "usage_source" else k, v) for k, sep, v in (t.partition("=") for t in s.split()) if sep and k in ("input_tokens", "output_tokens", "cost_usd", "duration_s", "usage_source")]
        else: continue
        for key, raw_v in items:
            if isinstance(raw_v, bool): return None
            if isinstance(raw_v, str) and key != "source":
                try: val: Any = int(raw_v) if (key in ("input_tokens", "output_tokens") and raw_v.isdigit()) else (float(raw_v) if key in ("cost_usd", "duration_s") else None)
                except ValueError: val = None
            else: val = raw_v
            if val is None or parsed.setdefault(key, val) != val: return None
    return parsed or None
def _ls_remote_commit(repo: Optional[str], branch: str, *, config_dir, git_runner, timeout_s: Optional[float] = None, deadline: Optional[float] = None, monotonic: Optional[Callable[[], float]] = None) -> Tuple[Optional[str], Optional[str]]:
    from . import cursor_cloud
    mono = monotonic or time.monotonic
    def _expired():
        return deadline is not None and (deadline - mono()) <= 0
    try:
        lcfg = exec_local.load_local_exec_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        return None, ("deadline_exceeded" if _expired() else exc.code)
    if not repo or not accept._is_valid_push_url(url := lcfg.repo_push_urls.get(repo)):
        return None, ("deadline_exceeded" if _expired() else "missing_push_url")
    repo_roots = tuple(lcfg.repos.values())
    with tempfile.TemporaryDirectory(prefix="workro-lsr-") as tmp:
        home = os.path.realpath(tmp)
        if cursor_cloud._in_repo(home, repo_roots):
            return None, "tmpdir_inside_repo"
        cred_args, git_env = (), accept._clean_git_env(home)
        url_https_host = accept._https_push_url_host(url)
        raw_cred_host = lcfg.push_credential.get("host") if isinstance(lcfg.push_credential, Mapping) else getattr(lcfg.push_credential, "host", None)
        if (lcfg.push_credential is not None and url_https_host is not None and isinstance(raw_cred_host, str) and raw_cred_host.strip().lower() == url_https_host):
            cred, cred_err = accept.parse_push_credential(lcfg.push_credential, forbidden_roots=(*repo_roots, home))
            if cred_err or cred is None:
                return None, ("deadline_exceeded" if _expired() else (cred_err or "invalid_push_credential"))
            push_env, env_err = accept._push_git_env(home, cred)
            if env_err or push_env is None:
                return None, ("deadline_exceeded" if _expired() else (env_err or "invalid_push_credential"))
            cred_args = ("-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}")
            git_env = {**push_env, "TMPDIR": home}
        wrapped_runner = None if git_runner is None else (lambda argv, **kw: (r.returncode, r.stdout, r.stderr) if isinstance((r := git_runner(argv, **kw)), exec_local.CommandResult) else r)
        eff_timeout = accept.DEFAULT_CMD_TIMEOUT_S if timeout_s is None else float(timeout_s)
        if deadline is not None:
            rem = deadline - mono()
            if rem <= 0:
                return None, "deadline_exceeded"
            eff_timeout = min(eff_timeout, rem)
        elif eff_timeout <= 0:
            return None, "deadline_exceeded"
        res, err = accept._invoke_runner(wrapped_runner, [lcfg.git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--", url, f"refs/heads/{branch}"], cwd=home, env=git_env, timeout=eff_timeout)
    lines = [ln.strip().split() for ln in res.stdout.splitlines() if ln.strip()] if (not err and res and res.returncode == 0) else None
    if lines is None:
        return None, ("deadline_exceeded" if _expired() else "ls_remote_failed")
    if not lines:
        return None, "remote_commit_not_found"
    if len(lines) == 1 and len(lines[0]) == 2 and lines[0][1] == f"refs/heads/{branch}" and (sha := accept._normalize_git_sha(lines[0][0])):
        return sha, None
    return None, "ls_remote_malformed"
# During a collection a failed ls-remote is a missing observation, not an answer: this many in a row end it.
MISSING_READ_REASON, MAX_MISSING_READS, _COLLECT_READ_PAUSE_S = "ls_remote_failed", 5, 2.0
COLLECT_READ_EXPIRED = "collect_read_expired"  # Internal marker; callers map it to their own deadline outcome.
def read_past_missing(read: Callable[[], Tuple[Any, Optional[str]]], *, pause_s: float, deadline: float, mono: Callable[[], float], slp: Callable[[float], None]) -> Tuple[Any, Optional[str]]:
    """Repeat a collection read while it is missing, up to MAX_MISSING_READS in a row or the deadline."""
    missing = 0
    while True:
        value, err = read()
        if err != MISSING_READ_REASON:
            return value, err
        missing += 1
        if missing >= MAX_MISSING_READS:
            return value, err
        if (rem := deadline - mono()) <= 0:
            return None, COLLECT_READ_EXPIRED
        slp(min(pause_s, rem))
def _ls_remote_commit_at_collect(repo: Optional[str], branch: str, *, config_dir, git_runner, deadline: float, mono: Callable[[], float], slp: Callable[[float], None], pause_s: float = _COLLECT_READ_PAUSE_S, bound_first: bool = True) -> Tuple[Optional[str], Optional[str]]:
    """Collect-side _ls_remote_commit. bound_first=False leaves the first read outside the deadline."""
    bounded = {"timeout_s": float(accept.DEFAULT_CMD_TIMEOUT_S), "deadline": deadline, "monotonic": mono}
    kw = bounded if bound_first else {}
    def read():
        nonlocal kw
        result = _ls_remote_commit(repo, branch, config_dir=config_dir, git_runner=git_runner, **kw)
        kw = bounded
        return result
    sha, err = read_past_missing(read, pause_s=pause_s, deadline=deadline, mono=mono, slp=slp)
    return sha, ("deadline_exceeded" if err == COLLECT_READ_EXPIRED else err)
_DISPATCH_EXIT_REASONS: Mapping[int, str] = {
    2: "remote_dispatch_env", 3: "remote_dispatch_quota_low",
    5: "remote_dispatch_orca_terminal", 6: "remote_dispatch_orca_terminal",
    7: "remote_dispatch_orca_terminal", 8: "remote_dispatch_orca_terminal",
    9: "remote_dispatch_model_check", 10: "remote_dispatch_untrusted_workspace",
    12: "remote_dispatch_ssh_lost", 64: "remote_dispatch_usage",
    65: "remote_dispatch_secret_shape", 66: "remote_dispatch_egress_gate",
    69: "remote_dispatch_remote_version", 255: "remote_dispatch_ssh_lost",
}
# Exit codes in agy-dispatch.sh proven to happen strictly before `orca terminal create` runs.
# Any exit code that can occur at or after launch (e.g. 2=write_meta/env, 5/6/7/8=orca terminal
# create/parse/ready, 12/255=SSH lost, signals, or unknown rc) must classify as unknown_submitted /
# dispatch_unknown even when ls-remote has no branch yet.
_PROVEN_PRE_LAUNCH_EXIT_CODES = frozenset({3, 9, 10, 64, 65, 66, 69})
_QUOTA_LOW_EXIT_CODE = 3
_QUOTA_RESET_RE = re.compile(r"（([^（）]+) 重置）")
_SUBMISSION_ID_RE = re.compile(
    r'(?i)(?:["\']|\b)(?:terminal(?:[_-]?id)?|(?:run|session|dispatch|agent)[_-]?id)["\']?\s*[:=]\s*'
    r'(?!(?:null|none)\b|""(?![^"])|\'\'(?![^\'])|[,}\]]|$)\S'
)
_STDERR_TAIL_LIMIT = 160
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ASK_SEP_SPACE_RE = re.compile(r"[\u2028\u2029]")
_ASK_LINE_SEP_RE = re.compile(r"\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_STOP = r"\s\"'`<>()\[\]{}（）【】《》，。；：,;:"
_PSTOP = rf"[^{_STOP}]"
_URL_RE = re.compile(rf"(?i)\b(?:https?|ssh|git|ftp|sftp|file)://[^\s\"'`<>()\[\]{{}}（）【】《》，。；：]+")
_PEM_RE = re.compile(r"(?i)-----BEGIN[^-\r\n]*-----|" + "PRI" + "VATE" + r"[\s_-]+" + "KE" + "Y")
_SECRET_TOK_RE = re.compile(
    r"(?<![A-Za-z0-9])" + "sk" + r"-[\w-]+"
    r"|(?<![A-Za-z0-9_])(?:" + "|".join(["gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r"]) + r")_[\w]+"
    r"|(?<![A-Za-z0-9_])" + "github_" + "pat_" + r"[\w]+"
    r"|(?<![A-Za-z0-9])" + "AK" + "IA" + r"[0-9A-Za-z]{4,}"
    r"|(?<![A-Za-z0-9])" + "AI" + "za" + r"[0-9A-Za-z_-]{16,}"
    r"|(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]+"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?\b"
)
_AUTH_HDR_RE = re.compile(r"(?i)\b(?:Bearer|Basic|Token)\s+[A-Za-z0-9._+/=-]+")
_AUTH_KV_RE = re.compile(rf"(?i)\b(?:token|secret|password|passwd|private[_-]?key|api[_-]?key|access[_-]?key|auth(?:orization)?|credential|cookie|session[_-]?id)\s*[=:]\s*{_PSTOP}+")
_EMAIL_RE = re.compile(
    rf"(?<![A-Za-z0-9_])[\w.%+-]+@[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?)*(?::{_PSTOP}+)?"
)
_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_])~[^/{_STOP}]*/{_PSTOP}*"
    rf"|(?<![A-Za-z0-9_])\.{{1,2}}/{_PSTOP}+"
    rf"|(?<![A-Za-z0-9_])/{_PSTOP}+"
    rf"|(?<![A-Za-z0-9_])[A-Za-z]:[\\/]{_PSTOP}+"
    r"|(?:[A-Za-z0-9._-]+/){2,}[A-Za-z0-9._-]+"
    r"|\b[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,10}\b"
)
_IP_RE = re.compile(
    r"(?i)\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b"
    r"|\[[0-9a-f:]+:[0-9a-f:]+\](?::\d{1,5})?"
    r"|(?<![A-Za-z0-9:])(?:(?:[0-9a-f]{1,4}:){1,7}:|::)[0-9a-f:]*[0-9a-f](?![A-Za-z0-9:])"
    r"|(?<![A-Za-z0-9:])(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}(?![A-Za-z0-9:])"
)
_HOST_CTX_RE = re.compile(r"(?i)((?:--host|resolve\s+hostname|to\s+host)\s+|\b(?:host|hostname|server)\s*[=:]\s*|(?:转发到|服务器)\s*)([A-Za-z0-9][A-Za-z0-9._-]*)")
_HOST_TLDS = "|".join((
    "ts" + r"\." + "net", "local", "internal", "lan", "corp", "home", "arpa", "intranet", "localdomain",
    "invalid", "test", "example", "localhost", "com", "net", "org", "io", "dev", "app", "cloud", "ai", "co",
    "me", "edu", "gov", "mil", "int", "info", "biz", "xyz", "site", "online", "tech", "systems", "services",
    "network", "host", "server", "cn", "uk", "de", "jp", "fr", "ca", "au", "us", "eu", "ru", "kr", "in", "sg", "hk", "tw", "nl", "se", "ch",
))
_HOST_TLD_RE = re.compile(r"(?i)(?<![A-Za-z0-9_.-])(?:localhost|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.(?:" + _HOST_TLDS + r"))(?::\d{1,5})?(?![A-Za-z0-9_.-])")
_FILE_EXTS = frozenset({"json", "jsonl", "md", "sh", "py", "txt", "yaml", "yml", "toml", "log", "exp", "cfg", "ini", "conf", "env", "csv", "tsv"})
_DOTTED_HOST_RE = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?){2,}(?::\d{1,5})?(?![A-Za-z0-9_.-])")
_OPAQUE_TOK_RE = re.compile(r"[A-Za-z0-9_+/=-]{20,}")


def _redact_dotted_host(match: re.Match) -> str:
    tld = match.group(0).split(":", 1)[0].rsplit(".", 1)[-1].lower()
    return "[redacted]" if (tld.isalpha() and len(tld) >= 2 and tld not in _FILE_EXTS) else match.group(0)


def _redact_opaque_token(match: re.Match) -> str:
    val = match.group(0)
    if re.fullmatch(r"[0-9a-fA-F]{20,}", val):
        return "[redacted]"
    has_u, has_l, has_d = any(c.isupper() for c in val), any(c.islower() for c in val), any(c.isdigit() for c in val)
    if has_d and (has_u or has_l) and (has_u or max((len(p) for p in val.split("-")), default=0) >= 16):
        return "[redacted]"
    if len(val) >= 32 and has_u and has_l and not re.fullmatch(r"(?:[A-Z][a-z]+){2,}", val):
        return "[redacted]"
    return val


def _scrub_stderr_line(line: str, redact_literals: Sequence[str] = ()) -> str:
    text = _CTRL_RE.sub(" ", _ANSI_RE.sub("", line))
    for lit in sorted({s for s in redact_literals if isinstance(s, str) and s}, key=len, reverse=True):
        pat = re.escape(lit) if ("/" in lit or "\\" in lit) else (rf"(?<![A-Za-z0-9._-]){re.escape(lit)}(?![A-Za-z0-9._-])" if len(lit) >= 2 else "")
        if pat:
            text = re.sub(pat, "[redacted]", text)
    for rx in (_URL_RE, _AUTH_HDR_RE, _AUTH_KV_RE, _PEM_RE, _SECRET_TOK_RE, _EMAIL_RE, _PATH_RE, _IP_RE):
        text = rx.sub("[redacted]", text)
    text = _DOTTED_HOST_RE.sub(_redact_dotted_host, _HOST_TLD_RE.sub("[redacted]", _HOST_CTX_RE.sub(r"\1[redacted]", text)))
    return " ".join(_OPAQUE_TOK_RE.sub(_redact_opaque_token, text).split())


def _scrub_stderr_tail(stderr: str, redact_literals: Sequence[str] = (), *, limit: int = _STDERR_TAIL_LIMIT) -> str:
    lines = [s for raw in stderr.splitlines() if (s := _scrub_stderr_line(raw, redact_literals))]
    if not lines:
        return "[redacted]" if stderr.strip() else ""
    picked, total = [], 0
    for ln in reversed(lines):
        add = len(ln) + (2 if picked else 0)
        if picked and total + add > limit:
            break
        picked.append(ln)
        total += add
    tail = "; ".join(reversed(picked))
    if len(tail) > limit:
        tail = tail[: max(1, limit - 3)].rstrip() + "..."
    if any(pat.search(tail) for _, pat in _ledger._SENSITIVE_PATTERNS) or exec_local._contains_sensitive_ledger_value(tail):
        return "[redacted]"
    return tail


def _truncate_utf8_bytes(text: str, max_bytes: int = _ledger.ASK_MAX_LINE_BYTES) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8")
    cut = max_bytes
    while cut > 0 and (encoded[cut] & 0xC0) == 0x80:
        cut -= 1
    return encoded[:cut].decode("utf-8")


def _scrub_ask_lines(lines: Optional[Sequence[str]]) -> Optional[List[str]]:
    if not lines:
        return None
    cleaned: List[str] = []
    for raw in lines[:_ledger.ASK_MAX_LINES]:
        text = _ASK_SEP_SPACE_RE.sub(" ", _ANSI_RE.sub("", raw))
        text = "".join(ch for ch in text if not _ledger.is_disallowed_ask_char(ch))
        for rx in (_AUTH_HDR_RE, _AUTH_KV_RE, _PEM_RE, _SECRET_TOK_RE):
            text = rx.sub("[redacted]", text)
        if any(pat.search(text) for kind, pat in _ledger._SENSITIVE_PATTERNS if kind.startswith("secret_")):
            text = "[redacted]"
        text = _truncate_utf8_bytes(text, _ledger.ASK_MAX_LINE_BYTES)
        if any(pat.search(text) for kind, pat in _ledger._SENSITIVE_PATTERNS if kind.startswith("secret_")):
            text = "[redacted]"
        cleaned.append(text)
    return cleaned


def scrub_ask_text(raw: bytes | str) -> Optional[List[str]]:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    text = _ASK_LINE_SEP_RE.sub("\n", text)
    lines = text[:-1].split("\n") if text.endswith("\n") else ([] if not text else text.split("\n"))
    return _scrub_ask_lines(lines)


def _agy_ask_pointer(branch: str, commit_sha: str, *, ask_file: Optional[str] = None) -> str:
    """Fixed pointer line matching PR 327's claude_cloud format, validated against ledger ask_lines schema."""
    if ask_file:
        line = f"question in {ask_file} on branch {branch} at {commit_sha}"
        fallback = f"question in {ask_file} at {commit_sha}; branch name too long or fails ledger validation, not recorded"
    else:
        line = f"unpushed commits pushed on branch {branch} at {commit_sha}"
        fallback = f"unpushed commits pushed at {commit_sha}; branch name too long or fails ledger validation, not recorded"
    try:
        _ledger._validate_dict_against_schema({"ask_lines": [line]}, _ledger._FIELD_SCHEMAS)
    except _ledger.LedgerError:
        return fallback
    return line


def _build_exit20_ask_lines(
    branch: str,
    commit_sha: Optional[str],
    ask_file: Optional[str],
    raw_ask: Optional[Sequence[str]],
    raw_response: Optional[Sequence[str]],
) -> Optional[List[str]]:
    if commit_sha is None:
        if raw_ask:
            return _scrub_ask_lines(raw_ask)
        if raw_response:
            return _scrub_ask_lines(list(raw_response)[:_RESPONSE_MAX_LINES])
        return None
    pointer = _agy_ask_pointer(branch, commit_sha, ask_file=ask_file)
    scrubbed_ask = _scrub_ask_lines(raw_ask) or []
    scrubbed_resp = (_scrub_ask_lines(list(raw_response)[:_RESPONSE_MAX_LINES]) or []) if raw_response else []
    resp_block = (
        ["headless response:"] + scrubbed_resp[:_RESPONSE_MAX_LINES]
        if (scrubbed_resp and any(ln.strip() for ln in scrubbed_resp))
        else []
    )
    ask_budget = max(0, _ledger.ASK_MAX_LINES - 1 - len(resp_block))
    return [pointer] + scrubbed_ask[:ask_budget] + resp_block


def is_valid_task_branch(branch: Any) -> bool:
    return accept._is_valid_branch_name(branch) and not branch.startswith(("agy/", "cursor/"))


def print_cloud_ask(
    sd: str,
    nid: str,
    git_cmd: str,
    push_url: str,
    push_cred: Any,
    env: Mapping[str, str],
    repo_path: str,
    latest_node_fn: Callable[[List[Dict[str, Any]], str], Tuple[Dict[str, Any], Dict[str, Any], bool]],
    git_remote_opts_fn: Callable[[str, Any, Dict[str, str], str, Tuple[str, ...]], Tuple[List[str], Dict[str, str], Optional[str]]],
) -> None:
    try:
        sub, rec, _ = latest_node_fn(_ledger.Ledger(sd).read_events(), nid)
        wt = sub.get("worktree_path")
        if isinstance(wt, str) and os.path.isabs(wt) and not os.path.islink(wt):
            raw, err = accept._read_regular_bytes_nofollow(pathlib.Path(wt, "CLOUD_ASK.md"), max_bytes=65536, anchor_dir=pathlib.Path(wt))
            if err is None and raw:
                lines = scrub_ask_text(raw)
                if lines and any(ln.strip() for ln in lines):
                    print(f"CLOUD_ASK.md ({nid}):\n" + "\n".join(lines), file=sys.stderr)
            return
        branch = rec.get("branch") or sub.get("branch")
        if is_valid_task_branch(branch) and accept._is_valid_push_url(push_url):
            with tempfile.TemporaryDirectory(prefix="workro-ask-") as tmp_dir:
                cred_args, git_env, cred_err = git_remote_opts_fn(push_url, push_cred, dict(env), tmp_dir, (repo_path, tmp_dir))
                if not cred_err:
                    init_p = subprocess.run([git_cmd, "-c", f"core.hooksPath={os.devnull}", "init", "-q", "--bare", tmp_dir], cwd=tmp_dir, env=git_env, capture_output=True, check=False, timeout=5)
                    fetch_p = subprocess.run([git_cmd, "--git-dir", tmp_dir, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", "-c", "transfer.fsckObjects=true", *cred_args, "fetch", "-q", "--depth=1", "--no-tags", "--", push_url, f"refs/heads/{branch}"], cwd=tmp_dir, env=git_env, capture_output=True, check=False, timeout=10) if init_p.returncode == 0 else None
                    if fetch_p is not None and fetch_p.returncode == 0:
                        cat = subprocess.run([git_cmd, "--git-dir", tmp_dir, "-c", f"core.hooksPath={os.devnull}", "cat-file", "-p", "FETCH_HEAD:CLOUD_ASK.md"], cwd=tmp_dir, env=git_env, capture_output=True, check=False, timeout=5)
                        if cat.returncode == 0 and cat.stdout:
                            lines = scrub_ask_text(cat.stdout[:65536])
                            if lines and any(ln.strip() for ln in lines):
                                print(f"CLOUD_ASK.md ({nid}):\n" + "\n".join(lines), file=sys.stderr)
    except Exception:
        pass


def latest_ask_lines(events: Sequence[Mapping[str, Any]], node_id: str) -> Optional[List[str]]:
    si = next((i for i in range(len(events) - 1, -1, -1) if events[i].get("node") == node_id and events[i].get("type") == "submit" and events[i].get("status") == "submitted"), -1)
    last = next((e for e in reversed(events[si + 1:] if si >= 0 else events) if e.get("node") == node_id and e.get("type") in ("receipt", "unknown_submitted")), None)
    ask = last.get("ask_lines") if last and last.get("type") == "receipt" and last.get("exit_code") == 20 else None
    return list(ask) if isinstance(ask, list) and ask and all(isinstance(x, str) for x in ask) else None


def _dispatch_failure_reason(rc: int, stderr: str, *, redact_literals: Sequence[str] = ()) -> str:
    base = _DISPATCH_EXIT_REASONS.get(rc, "remote_dispatch_nonzero_after_submit")
    tail = _scrub_stderr_tail(stderr, redact_literals)
    return f"{base}: {tail}" if tail else base


def _cloud_task(task_id: str, attempt: int) -> str:
    return task_id if attempt == 1 else f"{task_id}-attempt-{attempt}"


def _orca_review_branch(node_id: str, attempt: int) -> str:
    suffix = "" if attempt == 1 else f"%a{attempt}"
    return f"workro/rev-{node_id.replace(':', '%3A')}{suffix}"


_AGY_REVIEW_TASK_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_AGY_REVIEW_LONG_NODE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def _agy_review_task(node_id: str, attempt: int) -> Optional[str]:
    """agy-dispatch.sh only pushes refs/heads/workro/<task> and rejects other task tokens."""
    # High-risk review roles like blind_primary need hyphens to form a task token.
    hyphenated = node_id.replace("_", "-")
    task, stem = f"rev-{node_id}", hyphenated[:32]
    fits = _AGY_REVIEW_TASK_RE.fullmatch(f"rev-{hyphenated}") is not None
    if not fits:
        if _AGY_REVIEW_LONG_NODE_RE.fullmatch(hyphenated) is None:
            return None
        # Only ids too long for "rev-" drop the hyphen: names of ids that fit must stay as published.
        stem = stem.rstrip("-")
    if not fits or hyphenated != node_id:
        # The "revu-" namespace plus a node-id digest keeps underscored or long ids from colliding with
        # their hyphenated spelling or with each other; the bounded stem always fits 48 characters.
        task = f"revu-{stem}-{hashlib.sha256(node_id.encode()).hexdigest()[:10]}"
    if attempt == 1:
        return task
    # A fixed-width name fits even when the first attempt used the full task length.
    return "rev-retry-" + hashlib.sha256(f"{node_id}:{attempt}".encode()).hexdigest()[:32]


def _resolve_writer_target_branch(writer: Optional[Mapping[str, Any]], receipt: Optional[Mapping[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Resolve the branch the bound writer actually pushed, supporting adopted claude/* branches."""
    if not writer or not receipt:
        return None, "missing_remote_writer_revision"
    submit_branch = writer.get("branch")
    receipt_branch = receipt.get("branch")
    if submit_branch is not None and receipt_branch is not None and submit_branch != receipt_branch:
        if exec_local._is_adopted_claude_branch(writer, receipt, receipt_branch):
            return receipt_branch, None
        return None, "writer_branch_mismatch"
    writer_branch = receipt_branch if receipt_branch is not None else submit_branch
    if not accept._is_valid_branch_name(writer_branch) or exec_local._contains_sensitive_ledger_value(writer_branch):
        return None, "missing_remote_writer_revision"
    return writer_branch, None


def _compute_remote_review_diff_sha256(
    repo_key: str,
    writer_branch: str,
    base_sha: str,
    tip: str,
    *,
    state_dir: str,
    config_dir: Any,
    git_runner: Any,
    expected_diff_sha256: Optional[str] = None,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Recompute base..tip diff SHA-256 in an isolated scratch bare repo (never touches registered repos)."""
    from . import cursor_cloud

    mono = monotonic or time.monotonic
    norm_base = accept._normalize_git_sha(base_sha)
    norm_tip = accept._normalize_git_sha(tip)
    if norm_base is None or norm_tip is None:
        return None, "missing_base_sha"
    try:
        cfg = exec_local.load_local_exec_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    url = cfg.repo_push_urls.get(repo_key)
    if not accept._is_valid_push_url(url):
        return None, "missing_push_url"

    def bounded_git(argv, *, cwd, env, timeout):
        if deadline is not None:
            remaining = deadline - mono()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            timeout = min(timeout, remaining)
        fn = git_runner or exec_local.default_runner
        return fn(argv, cwd=cwd, env=env, timeout=timeout)

    timeout = float(accept.DEFAULT_CMD_TIMEOUT_S)
    if deadline is not None:
        rem = deadline - mono()
        if rem <= 0:
            return None, "deadline_exceeded"
        timeout = min(timeout, rem)
    try:
        with cursor_cloud._fetched_bare(
            cfg.git_cmd, url, writer_branch, norm_tip, state_dir, tuple(cfg.repos.values()),
            bounded_git, timeout, push_credential=cfg.push_credential,
        ) as (bare, _, _, run, err):
            if err:
                if deadline is not None and (deadline - mono()) <= 0:
                    return None, "deadline_exceeded"
                return None, "review_fetch_failed" if err == "cursor_fetch_failed" else err
            digest, _, diff_err = accept.compute_diff_sha256(bare, norm_base, norm_tip, runner=lambda argv, **_: run(*argv[1:])[0])
            if diff_err or not digest:
                if deadline is not None and (deadline - mono()) <= 0:
                    return None, "deadline_exceeded"
                return None, "review_diff_compute_failed"
            if expected_diff_sha256 is not None and accept._normalize_sha256(expected_diff_sha256) != digest:
                return None, "review_diff_hash_mismatch"
            return digest, None
    except subprocess.TimeoutExpired:
        return None, "deadline_exceeded"
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None, "review_diff_compute_failed"


def _verify_writer_ref_at_collect(
    events: Sequence[Mapping[str, Any]],
    state_dir: str,
    sub_ev: Mapping[str, Any],
    *,
    config_dir: Any,
    git_runner: Any,
    deadline: float,
    mono: Callable[[], float],
    slp: Callable[[float], None],
) -> Optional[str]:
    """Confirm via ls-remote that the bound writer ref still points to the pinned tip before accepting a verdict."""
    writer, receipt = exec_local._bound_writer_completed_pair(events, state_dir, sub_ev.get("node"))
    pinned_tip = accept._normalize_git_sha(sub_ev.get("commit"))
    receipt_tip = accept._normalize_git_sha(receipt.get("commit")) if receipt else None
    if writer is None or receipt is None or pinned_tip is None:
        return "missing_remote_writer_revision"
    if receipt_tip != pinned_tip:
        return "review_tip_mismatch"
    writer_branch, br_err = _resolve_writer_target_branch(writer, receipt)
    if br_err or not writer_branch:
        return br_err or "missing_remote_writer_revision"
    remote_tip, w_err = _ls_remote_commit_at_collect(
        sub_ev.get("repo"), writer_branch, config_dir=config_dir, git_runner=git_runner,
        deadline=deadline, mono=mono, slp=slp,
    )
    if w_err in ("deadline_exceeded", "ls_remote_failed", "ls_remote_malformed"):
        return w_err
    if w_err == "remote_commit_not_found":
        return "remote_writer_revision_unavailable"
    if w_err or remote_tip != pinned_tip:
        return "review_tip_mismatch"
    return None


def _review_target(dispatch, events, state_dir, review_branch, config_dir, git_runner, *, branch_collision, **ls_kw):
    """Return (tip, writer_branch, reason). branch_collision is 'missing' for agy-cloud and 'invalid' for Orca."""
    writer, receipt = exec_local._bound_writer_completed_pair(events, state_dir, dispatch.node_id)
    tip = accept._normalize_git_sha(receipt.get("commit")) if receipt else None
    writer_branch, br_err = _resolve_writer_target_branch(writer, receipt)
    if br_err == "writer_branch_mismatch":
        return tip, None, "writer_branch_mismatch"
    missing = (tip is None or not writer or writer.get("repo") != dispatch.target_repo_key or br_err is not None or not writer_branch)
    tip_bad = dispatch.tip_sha is not None and accept._normalize_git_sha(dispatch.tip_sha) != tip
    if branch_collision == "missing":
        reason = "missing_remote_writer_revision" if missing or writer_branch == review_branch else ("review_tip_mismatch" if tip_bad else None)
    elif missing:
        reason = "missing_remote_writer_revision"
    elif tip_bad:
        reason = "review_tip_mismatch"
    elif not accept._is_valid_branch_name(review_branch) or writer_branch == review_branch:
        reason = "invalid_remote_branch"
    else:
        reason = None
    if reason:
        return tip, writer_branch, reason
    remote_tip, ref_err = _ls_remote_commit(dispatch.target_repo_key, writer_branch, config_dir=config_dir, git_runner=git_runner, **ls_kw)
    if ref_err in ("deadline_exceeded", "ls_remote_failed", "ls_remote_malformed"):
        return tip, writer_branch, ref_err
    if ref_err or remote_tip != tip:
        return tip, writer_branch, "remote_writer_revision_unavailable"
    _, ref_err = _ls_remote_commit(dispatch.target_repo_key, review_branch, config_dir=config_dir, git_runner=git_runner, **ls_kw)
    if ref_err in ("deadline_exceeded", "ls_remote_failed", "ls_remote_malformed"):
        return tip, writer_branch, ref_err
    return tip, writer_branch, (None if ref_err == "remote_commit_not_found" else "remote_review_branch_unavailable")


def _agy_review_checkout_instructions(writer_branch: str, tip: str, base: Optional[str]) -> str:
    """Pin the agy-cloud reviewer to the writer tip; the verdict commit's only parent must be the tip."""
    return "\n".join((
        f"- Review commit (writer tip): `{tip}`. Start from this commit, not from the base `{base}`.",
        f"- Before reviewing: `git fetch origin refs/heads/{writer_branch}`, then `git checkout --detach {tip}`, "
        f"then confirm `git rev-parse HEAD` prints exactly `{tip}`. If HEAD is not `{tip}`, stop and report the "
        "failure without committing or pushing anything.",
        f"- The verdict commit must have exactly one parent, `{tip}`. A verdict committed on any other commit "
        "(including the base) is rejected.",
    ))


def _bind_agy_cloud_review(dispatch, events, ledger, config_dir, git_runner):
    """Point an agy-cloud review at the #70 verdict branch with pinned diff_sha256, or return a fail-closed reason."""
    task = _agy_review_task(dispatch.node_id, dispatch.attempt_id)
    if task is None:
        return None, "", "invalid_remote_branch"
    branch = f"workro/{task}"
    tip, writer_branch, reason = _review_target(dispatch, events, ledger.state_dir, branch, config_dir, git_runner, branch_collision="missing")
    if reason:
        return None, "", reason
    diff_sha256, diff_err = _compute_remote_review_diff_sha256(
        dispatch.target_repo_key, writer_branch, dispatch.base_sha, tip,
        state_dir=ledger.state_dir, config_dir=config_dir, git_runner=git_runner,
        expected_diff_sha256=dispatch.diff_sha256,
    )
    if diff_err or not diff_sha256:
        return None, "", (diff_err or "review_diff_compute_failed")
    push = (f"- Push ONLY branch `{branch}` to `origin` (`git push origin HEAD:refs/heads/{branch}`). " "Never push any other branch or tag.")
    extra = (
        "\n\n" + _agy_review_checkout_instructions(writer_branch, tip, dispatch.base_sha) + "\n" + push + "\n"
        + orca_remote.review_verdict_instructions(
            dispatch.target_repo_key, writer_branch, tip, dispatch.base_sha,
            diff_sha256=diff_sha256, verdict_branch=branch,
        )
        + "\n\n" + _agy_review_final_steps(branch)
        + "\n"
    )
    files = dispatch.owned_files if orca_remote.REVIEW_VERDICT_FILE in dispatch.owned_files else (*dispatch.owned_files, orca_remote.REVIEW_VERDICT_FILE)
    spec_text = _agy_review_spec_text(
        dispatch.spec_text,
        local_verdict_paths=_agy_local_verdict_paths(ledger.state_dir, dispatch),
        state_dir=ledger.state_dir,
    )
    return dataclasses.replace(dispatch, tip_sha=tip, branch=branch, diff_sha256=diff_sha256, owned_files=files, spec_text=spec_text), extra, None


def _agy_local_verdict_paths(state_dir: str, dispatch: exec_local.DispatchRecord) -> Tuple[str, ...]:
    """Return exact local verdict path(s) the engine writes for this review attempt."""
    paths: List[str] = []
    for task_id in (dispatch.task_id, dispatch.node_id):
        if not isinstance(task_id, str) or not task_id:
            continue
        try:
            path = exec_local.verdict_path_for(state_dir, task_id, dispatch.node_id, dispatch.attempt_id)
        except exec_local.ExecLocalError:
            continue
        if path not in paths:
            paths.append(path)
    return tuple(paths)


# A local Workro state verdict path (<state>/verdicts/<task>/<node>/attempt-N.verdict.json) in a review spec.
_LOCAL_VERDICT_PATH_RE = re.compile(r"[^\s`'\"]*verdicts/[^\s`'\"]+/attempt-\d+\.verdict\.json")


def _agy_review_spec_text(
    spec_text: str,
    *,
    local_verdict_paths: Sequence[str] = (),
    state_dir: Optional[str] = None,
) -> str:
    """An agy-cloud reviewer delivers its verdict only via the repo-root file, never a local state path."""
    replacement = f"`{orca_remote.REVIEW_VERDICT_FILE}` at the repository root"
    text = spec_text
    for path in sorted({p for p in local_verdict_paths if p}, key=len, reverse=True):
        text = text.replace(path, replacement)
    if state_dir:
        verdicts_prefix = os.path.join(state_dir, "verdicts") + os.sep
        text = re.sub(
            re.escape(verdicts_prefix) + r"[^\s`'\"]+/attempt-\d+\.verdict\.json",
            replacement,
            text,
        )
    return _LOCAL_VERDICT_PATH_RE.sub(replacement, text)


def _agy_review_final_steps(branch: str) -> str:
    vf = orca_remote.REVIEW_VERDICT_FILE
    return "\n".join((
        "Final steps (do these last, in this order):",
        f"1. Write only `{vf}` at the repository root; do not create or change any other file.",
        f'2. Run `git add {vf} && git commit -m "review verdict"` using the Workro identity already required above.',
        "3. Confirm `git status --short` prints nothing; the verdict file must not be left untracked or uncommitted.",
        f"4. Push as already instructed (`git push origin HEAD:refs/heads/{branch}`).",
        "5. Then print the done marker.",
    ))


def _review_record_reason(execution, sub_ev, branch) -> Optional[str]:
    """Shared review-collect gate for the Orca and agy-cloud paths. None when not a review."""
    if execution.node_type != "review" and not (isinstance(sub_ev, Mapping) and sub_ev.get("node_type") == "review"):
        return None
    if not isinstance(sub_ev, Mapping):
        return "missing_submit"
    mismatch = branch != sub_ev.get("branch")
    record_bad = (sub_ev.get("node_type") != "review" or (execution.node_type, execution.target_repo_key, execution.base_sha, execution.fence) != ("review", sub_ev.get("repo"), sub_ev.get("sha"), sub_ev.get("fence"))
        or not accept._is_valid_repo_name(sub_ev.get("repo")) or any(accept._normalize_git_sha(sub_ev.get(key)) is None for key in ("sha", "commit")))
    return "invalid_remote_branch" if mismatch and not record_bad else ("invalid_review_dispatch_record" if record_bad or mismatch else None)

def _commit_recorded_verdict(ledger, execution, sub_ev, raw: bytes):
    """Under the caller's exclusive lock: cross-check recorded families, then write the verdict once."""
    writer, receipt = exec_local._bound_writer_completed_pair(ledger.read_events(), ledger.state_dir, sub_ev.get("node"))
    trusted = lambda claimed, model: fam if (fam := accept.normalize_family(claimed)) and fam == accept.infer_family_from_model(model) else None
    writer_fam = trusted(writer.get("family"), writer.get("model")) if isinstance(writer, Mapping) else None
    reviewer_fam = trusted(sub_ev.get("family"), sub_ev.get("model"))
    tip_ok = bool(receipt) and accept._normalize_git_sha(receipt.get("commit")) == accept._normalize_git_sha(sub_ev.get("commit"))
    fam = None if writer_fam and reviewer_fam and writer_fam != reviewer_fam and tip_ok else ("review_tip_mismatch" if writer_fam and reviewer_fam and not tip_ok else ("same_family_reviewer" if writer_fam and writer_fam == reviewer_fam and tip_ok else "unknown_reviewer_family"))
    if fam:
        return None, fam
    try:
        path = exec_local.verdict_path_for(ledger.state_dir, execution.task_id, execution.node_id, execution.attempt_id)
        if accept._validate_verdict_path(path, state_dir=ledger.state_dir)[2] or os.path.islink(path) or (os.path.isfile(path) and pathlib.Path(path).read_bytes() != raw):
            raise ValueError("verdict already recorded")
        if not os.path.isfile(path):
            exec_local._atomic_write_bytes(path, raw)
        return os.path.relpath(path, ledger.state_dir), None
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None, "review_verdict_write_failed"


def _host_binding(host: Optional[str]) -> str:
    return HOST_BINDING_NONE if host is None else "remote_host_sha256:" + hashlib.sha256(host.encode()).hexdigest()


def _decode_wait_stdout(raw: bytes) -> str:
    """Decode stdout strictly as UTF-8 outside framed ask/response blocks, replacing invalid bytes only inside them."""
    out: List[str] = []
    frame: Optional[str] = None
    for raw_line in raw.split(b"\n"):
        stripped = raw_line[:-1] if raw_line.endswith(b"\r") else raw_line
        if frame == "ask":
            if stripped == b"ask-end":
                frame = None
                out.append(raw_line.decode("utf-8"))
            else:
                out.append(raw_line.decode("utf-8", errors="replace"))
        elif frame == "response":
            if stripped == b"response-end":
                frame = None
                out.append(raw_line.decode("utf-8"))
            else:
                out.append(raw_line.decode("utf-8", errors="replace"))
        elif stripped == b"ask-begin" or stripped.startswith(b"ask-begin "):
            frame = "ask"
            out.append(raw_line.decode("utf-8"))
        elif stripped == b"response-begin" or stripped.startswith(b"response-begin "):
            frame = "response"
            out.append(raw_line.decode("utf-8"))
        else:
            out.append(raw_line.decode("utf-8"))
    return "\n".join(out)


_WAIT_PGRP_GRACE_S = 0.5


def _reap_wait_pgrp(proc, pgid, grace_s=_WAIT_PGRP_GRACE_S):
    """SIGTERM the owned process group, wait a short grace period, then SIGKILL it.

    Runs even when the group leader has already exited: liveness is judged by
    os.killpg(pgid, 0), as automerge._kill_pgrp does, not by the leader alone.
    The SIGKILL escalation sits in finally blocks so an interruption during the
    grace period (KeyboardInterrupt, another BaseException) cannot skip it.
    """
    try:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        else:
            deadline = time.monotonic() + grace_s
            while time.monotonic() < deadline:
                proc.poll()  # reap the leader so a zombie does not keep the group "alive"
                try:
                    os.killpg(pgid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                time.sleep(0.01)
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            automerge._kill_pgrp(pgid)


class WaitTerminated(SystemExit):
    """SIGTERM converted into an exit so the wait's finally block reaps its process group."""


@contextmanager
def _sigterm_as_exit():
    """Raise WaitTerminated on the first SIGTERM; later ones are ignored while reaping."""
    previous = None
    if threading.current_thread() is threading.main_thread():
        current = signal.getsignal(signal.SIGTERM)
        if current is not signal.SIG_IGN:
            fired = []

            def handler(signum, _frame):
                if not fired:
                    fired.append(signum)
                    raise WaitTerminated(128 + signum)

            previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _run_wait(argv, timeout, runner, *, require_complete_stderr=False, env=None, stall_s=None):
    """Keep stdout bounded and drain only a rolling tail of untrusted stderr.

    With stall_s, a child that is still silent on stdout and stderr when the overall timeout
    expires, and has been silent for at least stall_s, is reported as "stall" instead of
    "timeout". Silence alone never ends a wait early: agy-dispatch.sh wait prints nothing
    until the first push, so a healthy run can be silent for longer than stall_s.
    """
    eff_env = exec_local._scrubbed_worker_env() if env is None else env
    try:
        if runner is not None:
            res = exec_local._invoke_runner(runner, argv, cwd=None, env=eff_env, timeout=timeout)
            raw_err = res.stderr or ""
            if len(raw_err) > 4096:
                raw_err = raw_err[-4096:]
                raw_err = raw_err.split("\n", 1)[1] if "\n" in raw_err else (raw_err.split(None, 1)[1] if any(c.isspace() for c in raw_err) else "[redacted]")
                return res.returncode, res.stdout, raw_err, "stderr_incomplete" if require_complete_stderr else None
            return res.returncode, res.stdout, raw_err, None
        deadline = time.monotonic() + timeout
        last_progress = time.monotonic()
        stdout, stderr, stderr_trimmed = bytearray(), bytearray(), False
        # A SIGTERM from a bounded caller must still run the reaping finally block below.
        with _sigterm_as_exit(), subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                  stderr=subprocess.PIPE, env=eff_env, start_new_session=True) as proc:
            try:
                with selectors.DefaultSelector() as sel:
                    for stream in (proc.stdout, proc.stderr):
                        sel.register(stream, selectors.EVENT_READ)
                    while sel.get_map():
                        now_m = time.monotonic()
                        remaining = deadline - now_m
                        if remaining <= 0:
                            if stall_s is not None and now_m - last_progress >= stall_s:
                                return None, "", "", "stall"
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if not (ready := sel.select(remaining)):
                            continue
                        for key, _ in ready:
                            chunk = os.read(key.fd, 8192)
                            if chunk:
                                last_progress = time.monotonic()
                            if not chunk:
                                sel.unregister(key.fd)
                            elif key.fileobj is proc.stderr:
                                stderr.extend(chunk)
                                if len(stderr) > 4096:
                                    stderr_trimmed = True
                                    del stderr[:-4096]
                            else:
                                stdout.extend(chunk)
                                if len(stdout) > remote_adapter.DEFAULT_MAX_OUTPUT_BYTES:
                                    return None, "", "", "output_too_large"
                rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
                err_text = stderr.decode(errors="replace")
                if stderr_trimmed:
                    err_text = err_text.split("\n", 1)[1] if "\n" in err_text else (err_text.split(None, 1)[1] if any(c.isspace() for c in err_text) else "[redacted]")
                return rc, _decode_wait_stdout(bytes(stdout)), err_text, "stderr_incomplete" if stderr_trimmed and require_complete_stderr else None
            finally:
                # The child leads its own session: clean up every descendant, not just the child.
                _reap_wait_pgrp(proc, proc.pid)
    except UnicodeDecodeError:
        return None, "", "", "invalid_utf8"
    except subprocess.TimeoutExpired:
        return None, "", "", "timeout"
    except OSError as exc:
        return None, "", "", "entry_exec_failed" if exec_local._is_pre_exec_os_error(exc) else "exec_error"
    except Exception:
        return None, "", "", "runner_error"


def _wait_failure_reason(rc: int, stderr: str) -> str:
    if rc == 23:
        return "remote_push_or_verify_failed"
    reason = {20: "needs_human", 24: "ref_scope_or_snapshot", 124: "timeout"}.get(rc, "failed")
    # Copy only fixed diagnostic phrases. Paths, identifiers and arbitrary tokens
    # may occur anywhere in legacy stderr, including in seemingly ordinary text.
    phrases = ("缺少发起前引用快照", "missing refs-before snapshot", "远端引用越权变更或无法核查",
               "需要人工介入", "连接中断", "connection refused", "permission denied", "超时")
    for line in reversed(stderr.lower().splitlines()):
        for phrase in phrases:
            if phrase in line:
                return f"{reason}: {phrase}"
    return reason + (": [redacted]" if stderr.strip() else "")


_SAFE_REMOTE_BASE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z")
_HOST_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _selector_path(selector: str) -> str:
    return selector.split("::", 1)[1] if selector.startswith("id:") and "::" in selector else selector.removeprefix("path:")


def _run_on_dispatch_host(host, argv, timeout, runner):
    env = None
    if host is not None:
        if not _HOST_ALIAS_RE.fullmatch(host):
            return None, "", "", "invalid_remote_host"
        command = shlex.join(argv)
        if argv[0] == "orca":
            # Match the dispatch script's fallback for non-login SSH shells.
            command = 'PATH="$PATH:$HOME/.local/bin" ' + command
        argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, command]
    elif argv[0] == "orca":
        env = exec_local._scrubbed_worker_env()
        if env.get("HOME"):
            env["PATH"] = os.pathsep.join((env.get("PATH", os.defpath), os.path.join(env["HOME"], ".local", "bin")))
    return _run_wait(argv, min(30.0, timeout), runner, env=env)


def _orca_result(stdout):
    doc = exec_local._try_parse_json_obj(stdout)
    result = doc.get("result") if doc and doc.get("ok") is True else None
    return result if isinstance(result, dict) else {}


def _orca_workspace(stdout):
    workspace = _orca_result(stdout).get("worktree")
    raw_id = workspace.get("id") if isinstance(workspace, dict) else None
    if not _valid_tok(raw_id):
        return None
    project, sep, path = raw_id.partition("::")
    if not sep or not orca_probe.is_valid_repo_selector(f"id:{project}") or not os.path.isabs(path):
        return None
    return project, path


def _prepare_agy_rework_base(host, path, base, push_url, timeout, runner):
    # The verified rework object may only exist on origin. Import it without
    # moving a ref or writing FETCH_HEAD in the shared repository.
    url = urlsplit(push_url) if push_url.startswith(("https://", "ssh://", "file://")) else None
    if exec_local._contains_secret_shape(push_url) or (url and (
        url.password is not None or (url.scheme == "https" and url.username is not None) or url.query or url.fragment
    )):
        return False
    command = '''
        export GIT_NO_LAZY_FETCH=1
        git -C "$1" cat-file -e "$2^{commit}" 2>/dev/null ||
            git -C "$1" -c protocol.ext.allow=never -c transfer.fsckObjects=true fetch --no-tags --no-write-fetch-head -- "$3" "$2"
    '''
    rc, _, _, err = _run_on_dispatch_host(host, ["sh", "-c", command, "workro", path, base, push_url], timeout, runner)
    return rc == 0 and err is None


# Git can discover another child while its linked-worktree metadata is only
# partially written. Lock the common directory across callers and parent aliases
# on the dispatch host, holding the lock only until Orca finishes creating it.
_AGY_WORKTREE_CREATE_LOCK = """
import fcntl
import os
import stat
import subprocess
import sys

parent, *argv = sys.argv[1:]
common = os.fsdecode(subprocess.check_output([
    "git", "-C", parent, "rev-parse", "--path-format=absolute", "--git-common-dir",
])).removesuffix("\\n")
lock_path = os.path.join(common, "workro-agy-create.lock")
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
if not stat.S_ISREG(os.fstat(fd).st_mode):
    sys.exit(1)
fcntl.flock(fd, fcntl.LOCK_EX)
home = os.environ.get("HOME")
if home:
    os.environ["PATH"] = os.pathsep.join((os.environ.get("PATH", os.defpath), os.path.join(home, ".local", "bin")))
os.set_inheritable(fd, True)
os.execvp(argv[0], argv)
"""


def _create_agy_worktree(cfg, base, expected_digest, timeout, runner, *, rework_url=None):
    """Create a registered child on the host that will run agy-dispatch."""
    selector, host = cfg["worktree"], cfg["host"]
    parent_path = _selector_path(selector)
    parent_selector = selector if selector.startswith("id:") else f"path:{parent_path}"
    if selector.startswith("id:"):
        project = orca_probe.extract_repo_project_id(selector.split("::", 1)[0])
    else:
        rc, stdout, _, err = _run_on_dispatch_host(host, ["orca", "worktree", "show", "--worktree", parent_selector, "--json"], timeout, runner)
        parent = _orca_workspace(stdout) if rc == 0 and err is None else None
        project = parent[0] if parent else None
    if project is None:
        return None, "remote_parent_worktree_unavailable"
    if rework_url and not _prepare_agy_rework_base(host, parent_path, base, rework_url, timeout, runner):
        return None, "remote_child_worktree_base_unavailable"

    name = f"workro-agy-{uuid.uuid4().hex}"
    argv = ["python3", "-I", "-c", _AGY_WORKTREE_CREATE_LOCK, parent_path,
            "orca", "worktree", "create", "--repo", f"id:{project}", "--parent-worktree", parent_selector,
            "--name", name, "--base-branch", base, "--setup", "skip", "--json"]
    rc, stdout, _, err = _run_on_dispatch_host(host, argv, timeout, runner)
    child = _orca_workspace(stdout) if rc == 0 and err is None else None
    if not child or child[0] != project or child[1] == parent_path:
        return None, "remote_child_worktree_create_failed"

    child_path = child[1]
    # Check physical directories to reject aliases of the parent, and compare the
    # actual checkout to the requested commit before sending the worker prompt.
    command = '''
        parent=$1 child=$2 base=$3
        [ ! "$parent" -ef "$child" ] && [ -f "$child/.git" ] || exit 44
        common=$(git -C "$parent" rev-parse --path-format=absolute --git-common-dir) &&
            pinned=$(git -C "$parent" rev-parse --verify "$base^{commit}") &&
            cd -P "$child" && child_common=$(git rev-parse --path-format=absolute --git-common-dir) &&
            [ "$common" -ef "$child_common" ] && [ "$(git rev-parse --show-toplevel)" = "$PWD" ] &&
            head=$(git rev-parse --verify HEAD) && [ "$head" = "$pinned" ] || exit 44
    '''
    command += rule_bundle.remote_worktree_rules_shell_check()
    rc, stdout, _, err = _run_on_dispatch_host(host, ["sh", "-c", command, "workro", parent_path, child_path, base], timeout, runner)
    if err is not None or rc != 0:
        return None, "remote_child_worktree_check_failed"
    _, digest_err = rule_bundle.parse_remote_preflight_digest(stdout, expected_digest)
    return (None, digest_err) if digest_err else (f"id:{project}::{child_path}", None)


def _stop_agy_review(host, terminal, timeout, runner):
    """True only when Orca positively reports the terminal gone.

    Confirmed: ok=false with error.code terminal_handle_stale (already closed), or ok=true with
    close.handle == terminal (ptyKilled true, or false for a pty that had already exited).
    Every other reply, including other errors, stays unconfirmed.
    """
    argv = ["orca", "terminal", "close", "--terminal", terminal, "--tab", "--json"]
    rc, stdout, _, err = _run_on_dispatch_host(host, argv, timeout, runner)
    if err is not None:
        return False
    doc = exec_local._try_parse_json_obj(stdout or "")
    if doc and doc.get("ok") is False:
        error = doc.get("error")
        return isinstance(error, dict) and error.get("code") == "terminal_handle_stale"
    close = _orca_result(stdout).get("close") if rc == 0 else None
    return isinstance(close, dict) and close.get("handle") == terminal


_AGY_LIVE_WAIT_STATUSES = frozenset({"running", "working", "pending", "starting", "live", "active", "unknown", "in_progress", "queued"})
_AGY_HEADLESS_EXIT_RE = re.compile(
    r"^headless status=(ERROR|DENIED|FAILED|EXITED|STOPPED|CANCELLED|CANCELED|WAITING) exit=(-?\d+)(?:\s+denied_actions=\S+)?$"
)


def _agy_cloud_exit_confirmed(stdout: str, stderr: str, *, terminal: str, rc: Optional[int]) -> bool:
    """Confirm cloud worker exit from agy-dispatch.sh wait output (outside ask frames) without running local orca."""
    if type(rc) is not int or rc <= 0 or rc in (24, 124) or not terminal:
        return False
    outside, _, _, _ = _parse_wait_frames(stdout or "")
    status_matched = False
    for raw in outside:
        line = raw.strip()
        if not line:
            continue
        kv: Dict[str, str] = {}
        for tok in line.split():
            k, sep, v = tok.partition("=")
            if sep and k in ("status", "terminal") and v:
                kv[k] = v
        if "terminal" in kv and kv["terminal"] != terminal:
            return False
        if kv.get("terminal") == terminal and (st := kv.get("status", "").strip()):
            if st.lower() not in _AGY_LIVE_WAIT_STATUSES:
                status_matched = True
    if status_matched:
        return True
    return any(_AGY_HEADLESS_EXIT_RE.fullmatch(ln.strip()) for ln in (stderr or "").splitlines() if ln.strip())


def _confirm_agy_stop(host, terminal, timeout, runner, *, eff_placement: str, rc: Optional[int] = None, stdout: str = "", stderr: str = "") -> bool:
    """Confirm Agy worker stop; for agy_native_cloud with host=None never invoke local orca."""
    if eff_placement == AGY_NATIVE_CLOUD_PLACEMENT and host is None:
        if rc is None:
            return False
        return rc == 0 or _agy_cloud_exit_confirmed(stdout, stderr, terminal=terminal, rc=rc)
    if rc == 0:
        return True
    return _stop_agy_review(host, terminal, min(30.0, timeout), runner)


def _remote_worktree_record_path(state_dir: str, task_id: str, node_id: str, attempt_id: int) -> str:
    leaf = f"{exec_local._safe_segment(task_id)}_{exec_local._safe_segment(node_id)}_a{attempt_id}.json"
    return exec_local._require_under_state(
        os.path.join(state_dir, "remote-worktrees", leaf), state_dir, "computed remote worktree record path",
    )


def _save_remote_worktree_record(
    state_dir: str, task_id: str, node_id: str, attempt_id: int,
    *, worktree: str, parent: str, host: Optional[str], branch: str, base_sha: Optional[str],
    status: str = "active", reason: Optional[str] = None,
) -> Optional[str]:
    try:
        dest = _remote_worktree_record_path(state_dir, task_id, node_id, attempt_id)
        doc: Dict[str, Any] = {
            "worktree": worktree,
            "parent": parent,
            "host": host,
            "branch": branch,
            "base_sha": base_sha,
            "status": status,
        }
        if reason is not None:
            doc["reason"] = reason
        exec_local._atomic_write_bytes(dest, (json.dumps(doc, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8"))
        return dest
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None


def _load_remote_worktree_record(state_dir: str, task_id: str, node_id: str, attempt_id: int) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    try:
        path = _remote_worktree_record_path(state_dir, task_id, node_id, attempt_id)
        raw, err = accept._read_regular_bytes_nofollow(pathlib.Path(path), max_bytes=16384, anchor_dir=pathlib.Path(os.path.realpath(state_dir)))
        if err or raw is None:
            return path, None
        doc = exec_local._try_parse_json_obj(raw.decode("utf-8", "replace"))
        return path, doc
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None, None


def reap_remote_worktree(
    host: Optional[str],
    child_selector: str,
    parent_selector: str,
    *,
    base_sha: Optional[str] = None,
    expected_commit: Optional[str] = None,
    allow_unpushed_if_at_base: bool = False,
    timeout: float = 30.0,
    runner: Any = None,
) -> Tuple[str, Optional[str]]:
    """Reap a clean remote child worktree; keep and report dirty/unpushed ones."""
    child_path = _selector_path(child_selector)
    parent_path = _selector_path(parent_selector)
    if not child_path.startswith("/") or not parent_path.startswith("/"):
        return "reap_failed", "invalid_remote_worktree_selector"
    if host is not None and not _HOST_ALIAS_RE.fullmatch(host):
        return "reap_failed", "invalid_remote_host"
    norm_commit = accept._normalize_git_sha(expected_commit) if expected_commit else ""
    norm_base = accept._normalize_git_sha(base_sha) if base_sha else ""
    check_cmd = '''
        parent=$1 child=$2 exp_commit=$3 base_sha=$4 allow_base=$5
        if [ ! -e "$child" ]; then
            printf 'worktree_state=already_absent\n'
            exit 0
        fi
        [ ! "$parent" -ef "$child" ] && [ -f "$child/.git" ] || exit 51
        dirty=$(git -C "$child" status --porcelain --untracked-files=all 2>/dev/null) || exit 51
        if [ -n "$dirty" ]; then
            exit 52
        fi
        head=$(git -C "$child" rev-parse --verify HEAD 2>/dev/null) || exit 51
        if [ -n "$exp_commit" ]; then
            if [ "$head" = "$exp_commit" ]; then
                printf 'worktree_state=clean\n'
                exit 0
            fi
            if [ -n "$base_sha" ] && [ "$head" = "$base_sha" ]; then
                printf 'worktree_state=clean\n'
                exit 0
            fi
            if git -C "$child" merge-base --is-ancestor "$head" "$exp_commit" 2>/dev/null; then
                printf 'worktree_state=clean\n'
                exit 0
            fi
            exit 53
        fi
        if [ "$allow_base" = "1" ] && [ -n "$base_sha" ] && [ "$head" = "$base_sha" ]; then
            printf 'worktree_state=clean\n'
            exit 0
        fi
        exit 53
    '''
    rc, stdout, _, err = _run_on_dispatch_host(
        host,
        ["sh", "-c", check_cmd, "workro", parent_path, child_path, norm_commit or "", norm_base or "", "1" if allow_unpushed_if_at_base else "0"],
        timeout,
        runner,
    )
    if err is not None:
        return "reap_failed", f"reap_check_{err}"
    if rc == 52:
        return "kept_dirty", "uncommitted_changes"
    if rc == 53:
        return "kept_dirty", "branch_not_pushed"
    if rc != 0:
        return "reap_failed", "remote_worktree_check_failed"
    if "worktree_state=already_absent" in stdout:
        return "already_absent", None
    rm_argv = ["orca", "worktree", "rm", "--worktree", child_selector, "--json"]
    rm_rc, rm_stdout, _, rm_err = _run_on_dispatch_host(host, rm_argv, timeout, runner)
    if rm_err is None and rm_rc == 0 and _orca_result(rm_stdout):
        return "reaped", None
    return "reap_failed", "orca_worktree_rm_failed"


def _reap_tracked_remote_worktree(
    state_dir: str,
    execution: exec_local.ExecutionResult,
    host: Optional[str],
    *,
    expected_commit: Optional[str],
    timeout: float,
    runner: Any,
) -> Tuple[Optional[str], Optional[str]]:
    path, doc = _load_remote_worktree_record(state_dir, execution.task_id, execution.node_id, execution.attempt_id)
    if not doc or not isinstance(doc.get("worktree"), str) or not isinstance(doc.get("parent"), str):
        return None, None
    eff_host = doc.get("host") if "host" in doc else host
    status, detail = reap_remote_worktree(
        eff_host,
        doc["worktree"],
        doc["parent"],
        base_sha=doc.get("base_sha") or execution.base_sha,
        expected_commit=expected_commit,
        timeout=min(30.0, timeout),
        runner=runner,
    )
    if status in ("reaped", "already_absent"):
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    else:
        _save_remote_worktree_record(
            state_dir, execution.task_id, execution.node_id, execution.attempt_id,
            worktree=doc["worktree"], parent=doc["parent"], host=eff_host,
            branch=str(doc.get("branch") or execution.branch or ""),
            base_sha=doc.get("base_sha") or execution.base_sha,
            status=status, reason=detail,
        )
        if status == "kept_dirty":
            leaf = os.path.basename(_selector_path(doc["worktree"])) or "remote-worktree"
            print(f"WARN: kept dirty remote worktree {leaf} ({execution.node_id}): {detail}", file=sys.stderr)
    return status, detail


def _prefetch_agy_parent_origin(cfg: Mapping[str, Any], base: Optional[str], timeout: float, runner: Any) -> Optional[str]:
    """Fetch origin in the agy-cloud remote parent checkout before remote_worktree_stale preflight."""
    selector, host = cfg["worktree"], cfg["host"]
    path = _selector_path(selector)
    if not path.startswith("/"):
        return rule_bundle.RULES_UNVERIFIABLE_REMOTE_SELECTOR_REASON
    if host is not None and not _HOST_ALIAS_RE.fullmatch(host):
        return "invalid_remote_host"
    norm_base = accept._normalize_git_sha(base) if isinstance(base, str) else ""
    command = '''
        parent=$1 base=$2
        cd -P "$parent" 2>/dev/null || exit 41
        top=$(git rev-parse --show-toplevel 2>/dev/null) || exit 41
        [ "$PWD" = "$top" ] || exit 41
        if git remote get-url origin >/dev/null 2>&1; then
            git -c protocol.ext.allow=never fetch --no-tags origin >/dev/null 2>&1 || exit 45
        elif [ -n "$base" ] && ! git cat-file -e "$base^{commit}" 2>/dev/null; then
            exit 45
        fi
    '''
    rc, _, _, err = _run_on_dispatch_host(host, ["sh", "-c", command, "workro", path, norm_base or ""], min(30.0, timeout), runner)
    if err == "timeout":
        return "remote_worktree_fetch_timeout"
    if err is not None:
        return "remote_worktree_fetch_failed"
    if rc == 41:
        return "remote_worktree_not_git"
    if rc != 0:
        return "remote_worktree_fetch_failed"
    return None


def _run_remote_worktree_preflight(cfg: Mapping[str, Any], timeout: float, runner, *, rules_command: str = "") -> Tuple[Optional[str], Optional[str]]:
    selector, host = cfg["worktree"], cfg["host"]
    path = _selector_path(selector)
    if not path.startswith("/"):
        return None, rule_bundle.RULES_UNVERIFIABLE_REMOTE_SELECTOR_REASON
    command = (f"cd -P {shlex.quote(path)} 2>/dev/null || exit 41; top=$(git rev-parse --show-toplevel 2>/dev/null) || exit 41; " '[ "$PWD" = "$top" ] || exit 41')
    if rules_command:
        command += "; " + rules_command
    if host is not None and not _HOST_ALIAS_RE.fullmatch(host):
        return None, "invalid_remote_host"
    argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, command] if host is not None else ["sh", "-c", command]
    rc, stdout, _, err = _run_wait(argv, min(10.0, timeout), runner)
    if err == "timeout":
        return None, "remote_worktree_preflight_timeout"
    mapped = {41: "remote_worktree_not_git", 42: rule_bundle.RULES_UNREADABLE_REASON, 43: rule_bundle.REMOTE_WORKTREE_STALE_REASON}.get(rc)
    if mapped:
        return None, mapped
    if rc != 0:
        return None, "remote_worktree_preflight_failed"
    return stdout, None


def _check_remote_worktree(cfg: Mapping[str, Any], timeout: float, runner, *, expected_digest: Optional[str] = None, base: Optional[str] = None, check_rules: bool = True) -> Tuple[Optional[str], Optional[str]]:
    rules_command = ""
    if check_rules:
        use_sha = rule_bundle.is_hex40_sha(base)
        if not (base is None or use_sha or (isinstance(base, str) and _valid_tok(base) and _SAFE_REMOTE_BASE_RE.fullmatch(base))):
            return None, "invalid_remote_base"
        rules_command = rule_bundle.remote_worktree_rules_shell_check(**({"base_sha": base} if use_sha else {}))
    stdout, preflight_err = _run_remote_worktree_preflight(cfg, timeout, runner, rules_command=rules_command)
    if preflight_err:
        return None, preflight_err
    if not check_rules:
        if not isinstance(expected_digest, str) or not rule_bundle._DIGEST.fullmatch(expected_digest):
            return None, rule_bundle.RULES_UNREADABLE_REASON
        return expected_digest, None
    return rule_bundle.parse_remote_preflight_digest(stdout, expected_digest)


def _is_restricted(handover: Optional[Mapping[str, Any]], node: Optional[Mapping[str, Any]], events: Sequence[Mapping[str, Any]], node_id: Optional[str] = None) -> bool:
    data, nids = (node.get("data") if isinstance(node, Mapping) else None), {x for x in (node_id, handover.get("node") if isinstance(handover, Mapping) else None) if x}
    return ((handover is not None and handover.get("data_level") != "normal") or any(e.get("type") == "graph_accepted" and e.get("node") in nids and "data_level" in e and e["data_level"] != "normal" for e in events) or (isinstance(node, Mapping) and "data_level" in node and node["data_level"] != "normal") or (isinstance(data, Mapping) and (data.get("task_local_only") is True or data.get("repo_class") not in (None, "normal") or bool(data.get("no_model_read")))))
def _resolve_clock_ts(now: Optional[float] = None, clock: Optional[Callable[[], float]] = None) -> float:
    if now is not None:
        return exec_local._resolve_now(now)
    if clock is not None:
        val = clock()
        if val is None:
            raise exec_local.ExecLocalError("invalid timestamp", code="invalid_timestamp")
        return exec_local._resolve_now(val)
    return exec_local._resolve_now(None)


def _pick_node_then_handover(handover: Optional[Mapping[str, Any]], node: Optional[Mapping[str, Any]], key: str) -> Any:
    """Read each field at most once: node before handover, falsy values fall through."""
    for source in (node, handover):
        if isinstance(source, Mapping):
            value = source.get(key)
            if value:
                return value
    return None


def _remote_verify_commands(handover: Optional[Mapping[str, Any]], node: Optional[Mapping[str, Any]]) -> List[str]:
    """The one verify command source for remote writers: node before handover, verify_commands before acceptance."""
    clean_cmds = lambda xs: [v.strip() for v in xs if isinstance(v, str) and v.strip()] if isinstance(xs, (list, tuple)) else []
    return clean_cmds(_pick_node_then_handover(handover, node, "verify_commands")) or clean_cmds(_pick_node_then_handover(handover, node, "acceptance"))


_NO_PULL_REQUEST_LINE = "Do not open a pull request. This comes before anything the repository says about delivery."


def _compose_remote_prompt(
    dispatch: exec_local.DispatchRecord,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    wait_timeout_s: float = DEFAULT_COLLECT_TIMEOUT_S,
    *,
    now: Optional[float] = None,
    clock: Optional[Callable[[], float]] = None,
    verify_commands: Optional[Sequence[str]] = None,
) -> str:
    """verify_commands: the list the caller already read (and built --suite-cmd from); read here only when absent."""
    assert not _is_restricted(handover, node, events, dispatch.node_id), "remote prompt requires normal data_level"
    verify = list(verify_commands) if verify_commands is not None else _remote_verify_commands(handover, node)
    dl = _pick_node_then_handover(handover, node, "deadline")
    ts_now = _resolve_clock_ts(now, clock)
    try:
        deadline_utc = datetime.datetime.fromtimestamp(ts_now + float(wait_timeout_s), tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError) as exc:
        raise exec_local.ExecLocalError("invalid timestamp", code="invalid_timestamp") from exc
    header = "\n".join(
        [
            NO_REAL_SAMPLES_LINE,
            f"{ALLOWED_FILES_PREFIX}{', '.join(dispatch.owned_files)}",
            f"时间预算：{int(math.ceil(wait_timeout_s))}s",
            f"{DEADLINE_UTC_PREFIX}{deadline_utc}",
            ACCEPTANCE_ENV_LINE,
        ]
        + ([f"验收命令：{'; '.join(verify)}"] if verify and dispatch.node_type != "review" else [])
        + ([f"截止时间：{dl.strip()}"] if isinstance(dl, str) and dl.strip() else [])
    )
    if dispatch.node_type == "review":
        return f"{header}\n\n{dispatch.spec_text}"
    self_check = (
        ""
        if preflight_gate.WRITER_SELF_CHECK_BLOCK in dispatch.spec_text
        else f"\n\n{preflight_gate.WRITER_SELF_CHECK_BLOCK}"
    )
    return f"{header}\n\n{_NO_PULL_REQUEST_LINE}{self_check}\n\n{dispatch.spec_text}"
def _print_cloud_ask(wt: Optional[str]) -> None:
    if wt and not (pair := accept._read_regular_bytes_nofollow(pathlib.Path(wt) / "CLOUD_ASK.md", max_bytes=65536, anchor_dir=pathlib.Path(wt)))[1] and pair[0]:
        lines = scrub_ask_text(pair[0])
        if lines and any(ln.strip() for ln in lines):
            print("\n".join(lines), file=sys.stderr)
def _event(rec: Any, placement: str, ts: float, ev_type: str, **extra: Any) -> Dict[str, Any]:
    inc = extra.pop("include_fence", True)
    base = exec_local._base_ledger_event(ev_type, rec, ts, include_fence=inc) if isinstance(rec, exec_local.DispatchRecord) else {"type": ev_type, "node": rec.node_id, "graph": rec.task_id, "feature": rec.task_id, "node_type": rec.node_type, "agent": rec.agent, "model": rec.model, "effort": rec.effort, "account": rec.account_handle, "family": rec.family, "attempt": rec.attempt_id, "timestamp": ts, "sample_ref": rec.dispatch_id, "branch": rec.branch, "repo": rec.target_repo_key, "sha": rec.base_sha, "rules_digest": rec.rules_digest, "fence": rec.fence if inc else None}
    return {k: v for k, v in {**base, "placement": placement, "lane": rec.lane, "launch_model": rec.launch_model, **extra}.items() if v is not None}
_CONFIRMED_RELEASE_STATUSES = frozenset({"released", "stopped_and_released", "operator_override"})
_AGY_REVIEW_STOP_UNCONFIRMED = "agy_review_stop_unconfirmed"
_AGY_REVIEW_STOP_EXIT_CODES = frozenset({20, 22, 23})


def _latest_claim_submit(events: Sequence[Mapping[str, Any]], node_id: str):
    """Return (tail after the latest scheduler claim, that claim's fence, bound submit pair)."""
    from .dispatch import latest_scheduler_claim_index
    claim_idx = latest_scheduler_claim_index(events, node_id)
    claim_ev = events[claim_idx] if claim_idx >= 0 else None
    claim_fence, claim_attempt = (claim_ev.get("fence"), claim_ev.get("attempt")) if claim_ev is not None else (None, None)
    tail = events[claim_idx + 1:] if claim_idx >= 0 else events
    sub_pair = next(((i, ev) for i in range(len(tail) - 1, -1, -1) for ev in (tail[i],) if ev.get("type") == "submit" and ev.get("node") == node_id and ev.get("status") == "submitted" and ev.get("state") in (None, "submitted") and (claim_fence is None or ev.get("fence") == claim_fence) and (claim_attempt is None or ev.get("attempt") == claim_attempt)), None)
    return tail, claim_fence, sub_pair


def _bound_failed_receipt(after_events: Sequence[Mapping[str, Any]], sub_att, sub_did, sub_fence) -> Optional[Mapping[str, Any]]:
    return next((ev for ev in reversed(after_events) if ev.get("type") == "receipt" and ev.get("status") == "failed" and ev.get("state") != "writer_unconfirmed" and (ev.get("attempt"), ev.get("sample_ref"), ev.get("fence")) == (sub_att, sub_did, sub_fence)), None)


def _confirmed_orca_release(after_events: Sequence[Mapping[str, Any]], sub_att, sub_did, sub_fence) -> Optional[Mapping[str, Any]]:
    return next((ev for ev in reversed(after_events) if ev.get("type") == "worker_release" and ev.get("status") in _CONFIRMED_RELEASE_STATUSES and (sub_att is None or ev.get("attempt") == sub_att) and (sub_did is None or ev.get("sample_ref") == sub_did) and (sub_fence is None or ev.get("fence") == sub_fence)), None)


def _has_attempt_failed_release(after_events: Sequence[Mapping[str, Any]], sub_fence) -> bool:
    return any(ev.get("type") == "release" and ev.get("status") in ("attempt_failed", "operator_override") and (sub_fence is None or ev.get("fence") in (None, sub_fence)) for ev in after_events)


def _pending_orca_failed_release_receipt(
    after_events: Sequence[Mapping[str, Any]],
    sub_ev: Optional[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    """Return the bound failed receipt if an Orca submit still has a pending worker-release."""
    if not isinstance(sub_ev, Mapping) or not orca_remote.is_orca_submit_event(sub_ev):
        return None
    sub_att, sub_did, sub_fence = sub_ev.get("attempt"), sub_ev.get("sample_ref"), sub_ev.get("fence")
    if _confirmed_orca_release(after_events, sub_att, sub_did, sub_fence) is not None or _has_attempt_failed_release(after_events, sub_fence):
        return None
    return _bound_failed_receipt(after_events, sub_att, sub_did, sub_fence)


def has_pending_orca_release(events: Sequence[Mapping[str, Any]], node_id: str) -> bool:
    """Include cleanup refusals recorded while the submit still holds its seat."""
    if not exec_local._is_canonical_str(node_id):
        return False
    if node_id in unknown_submitted_nodes(events):
        return False
    tail, _, sub_pair = _latest_claim_submit(events, node_id)
    if sub_pair is None:
        return False
    sub_idx, sub_ev = sub_pair
    after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == node_id]
    if _pending_orca_failed_release_receipt(after, sub_ev) is not None:
        return True
    # A terminal review receipt would settle the seat. A refusal alone keeps it
    # open for a fresh collect, which must poll again before attempting release.
    if not orca_remote.is_orca_submit_event(sub_ev) or _has_attempt_failed_release(after, sub_ev.get("fence")):
        return False
    for ev in reversed(after):
        if any(ev.get(key) != sub_ev.get(key) for key in ("graph", "attempt", "fence", "sample_ref")):
            continue
        if ev.get("type") == "worker_release" and ev.get("status") in _CONFIRMED_RELEASE_STATUSES:
            return False
        if ev.get("type") == "receipt" and ev.get("status") == "completed":
            return False
    return any(
        ev.get("type") == "worker_release" and ev.get("status") == "release_failed"
        and ev.get("state") == "release_pending"
        and all(ev.get(key) == sub_ev.get(key) for key in ("graph", "attempt", "fence", "sample_ref"))
        for ev in after
    )


def record_orca_cleanup_refusal(ledger, node_id, attempt, reason, *, now=None):
    """Only copy dispatch identity from the ledger, even if polling used a fallback id."""
    from . import dispatch

    with ledger.exclusive_lock():
        _, _, pair = _latest_claim_submit(ledger.read_events(), node_id)
        submit = pair[1] if pair and pair[1].get("attempt") == attempt else {}
        fields = {key: submit[key] for key in dispatch._REVIEW_LEG_FAILURE_COPY_FIELDS if key in submit}
        row = {
            **fields, "type": "worker_release", "node": node_id, "attempt": attempt,
            "state": "release_pending", "status": "release_failed", "reason": reason,
            "timestamp": exec_local._resolve_now(now),
        }
        _append_terminal_rows(ledger, [row])


def _unsettled_released_orca_failure(after_events: Sequence[Mapping[str, Any]], sub_ev: Optional[Mapping[str, Any]]) -> Optional[Tuple[Optional[Mapping[str, Any]], Mapping[str, Any]]]:
    """Return (failed_receipt_or_None, worker_release_ev) when a confirmed Orca worker_release lacks its follow-up receipt/release."""
    if not isinstance(sub_ev, Mapping) or not orca_remote.is_orca_submit_event(sub_ev):
        return None
    sub_att, sub_did, sub_fence = sub_ev.get("attempt"), sub_ev.get("sample_ref"), sub_ev.get("fence")
    rel_ev = _confirmed_orca_release(after_events, sub_att, sub_did, sub_fence)
    if rel_ev is None:
        return None
    same = lambda ev: (ev.get("attempt"), ev.get("sample_ref"), ev.get("fence")) == (sub_att, sub_did, sub_fence)
    loose = lambda ev: sub_fence is None or ev.get("fence") in (None, sub_fence)
    if any(ev.get("type") == "receipt" and ev.get("status") == "completed" and same(ev) for ev in after_events):
        return None
    if any(((ev.get("type") == "release" and ev.get("status") == "released") or ev.get("type") == "reject") and loose(ev) for ev in after_events):
        return None
    failed_rec = _bound_failed_receipt(after_events, sub_att, sub_did, sub_fence)
    if failed_rec is not None and _has_attempt_failed_release(after_events, sub_fence):
        return None
    return failed_rec, rel_ev


def _collect_unsettled_released_orca_events(
    events: Sequence[Mapping[str, Any]],
    *,
    node_id: Optional[str] = None,
    now: Optional[float] = None,
    usage_windows: Optional[List[Tuple[Mapping[str, Any], Any]]] = None,
) -> List[Dict[str, Any]]:
    target_nodes = [node_id] if isinstance(node_id, str) and node_id else sorted({ev["node"] for ev in events if isinstance(ev.get("node"), str) and ev["node"]})
    to_append: List[Dict[str, Any]] = []
    kept = ("node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "launch_model", "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest")
    unknown_nodes = unknown_submitted_nodes(events)
    for nid in target_nodes:
        if nid in unknown_nodes:
            continue
        tail, _, sub_pair = _latest_claim_submit(events, nid)
        if sub_pair is None:
            continue
        sub_idx, sub_ev = sub_pair
        after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == nid]
        unsettled = _unsettled_released_orca_failure(after, sub_ev)
        if unsettled is None:
            continue
        failed_rec, rel_ev = unsettled
        ts_val = now if now is not None else (rel_ev.get("timestamp") if isinstance(rel_ev.get("timestamp"), (int, float)) else time.time())
        fail_reason = str((failed_rec.get("reason") if failed_rec else None) or rel_ev.get("reason") or "orca_worker_failed")
        base_fields = {k: sub_ev[k] for k in kept if k in sub_ev and sub_ev[k] is not None}
        if failed_rec is None:
            to_append.append({**base_fields, "type": "receipt", "state": "failed", "status": "failed", "reason": fail_reason, "exit_code": 1, "timestamp": ts_val})
        if not _has_attempt_failed_release(after, sub_ev.get("fence")):
            to_append.append({**base_fields, "type": "release", "status": "attempt_failed", "reason": fail_reason, "timestamp": ts_val})
        if usage_windows is not None and sub_ev.get("agent") == "codex":
            receipt_ts = failed_rec.get("timestamp") if failed_rec is not None else None
            usage_windows.append((sub_ev, receipt_ts if receipt_ts is not None else ts_val))
    return to_append


def reconcile_released_orca_failures(
    ledger: _ledger.Ledger,
    *,
    node_id: Optional[str] = None,
    now: Optional[float] = None,
    config_dir=None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
) -> int:
    """Idempotently complete missing failed receipt / attempt_failed release after a durable Orca worker_release."""
    if not os.path.exists(ledger.path):
        return 0
    if not _collect_unsettled_released_orca_events(ledger.read_events(), node_id=node_id, now=now):
        return 0
    usage_windows: List[Tuple[Mapping[str, Any], Any]] = []
    with ledger.exclusive_lock():
        to_append = _collect_unsettled_released_orca_events(
            ledger.read_events(), node_id=node_id, now=now, usage_windows=usage_windows,
        )
        if not to_append:
            return 0
        ledger.append_many(to_append)
    # Status and the run driver can settle these seats before collect gets a turn.
    # Read only after persisting the recovery and releasing the reconciliation lock.
    for submit, receipt_ts in usage_windows:
        _record_remote_gateway_usage(
            ledger, None, submit, receipt_ts, config_dir=config_dir, gateway_runner=gateway_runner, query_ts=now,
        )
    return len(to_append)


def _submit_state(events: Sequence[Mapping[str, Any]], ex: exec_local.ExecutionResult) -> Tuple[Optional[Mapping[str, Any]], Optional[str]]:
    sub = next(((i, e) for i in range(len(events) - 1, -1, -1) for e in (events[i],) if e.get("type") == "submit" and (e.get("node"), e.get("attempt"), e.get("sample_ref")) == (ex.node_id, ex.attempt_id, ex.dispatch_id)), None)
    if not sub:
        return None, None
    after = [e for e in events[sub[0] + 1 :] if e.get("node") == ex.node_id]
    if any(e.get("type") == "unknown_submitted" and e.get("fence") == ex.fence for e in after):
        return sub[1], "unknown_submitted"
    if any(e.get("type") == "receipt" and (e.get("status") != "backpressure" or is_needs_human_receipt(e)) and (e.get("attempt"), e.get("sample_ref"), e.get("fence")) == (ex.attempt_id, ex.dispatch_id, ex.fence) for e in after):
        if _pending_orca_failed_release_receipt(after, sub[1]) is not None or _unsettled_released_orca_failure(after, sub[1]) is not None:
            return sub[1], None
        return sub[1], "already_collected"
    return sub[1], None
def _resolve_remote_rework_base(dispatch: exec_local.DispatchRecord, events: Sequence[Mapping[str, Any]]) -> Tuple[bool, Optional[str], Optional[str]]:
    """Identify remote rework dispatches (attempt >= 2) from ledger reject/receipt; return (is_rework, rework_sha, err)."""
    if dispatch.node_type != "implement" or dispatch.attempt_id < 2:
        return False, None, None
    from . import cursor_cloud
    disp_sha, nid, att = cursor_cloud._valid_sha(dispatch.base_sha), dispatch.node_id, dispatch.attempt_id
    rej = next((e for e in reversed(events) if e.get("node") == nid and e.get("type") == "reject" and e.get("reason") == "review_rework" and (type(e.get("attempt")) is not int or e["attempt"] < att)), None)
    comp = next((e for e in reversed(events) if e.get("node") == nid and e.get("type") == "receipt" and e.get("status") == "completed" and type(e.get("attempt")) is int and 1 <= e["attempt"] < att and disp_sha is not None and cursor_cloud._valid_sha(e.get("commit")) == disp_sha), None)
    if rej is not None:
        rej_sha = cursor_cloud._valid_sha(rej.get("commit"))
        return (True, rej_sha, None) if disp_sha and rej_sha == disp_sha else (True, None, "rework_base_moved")
    return (True, disp_sha, None) if comp is not None else (False, None, None)


def _pin_immutable_base(
    dispatch: exec_local.DispatchRecord,
    eff_base: str,
) -> Tuple[Optional[str], Optional[exec_local.DispatchRecord], Optional[str]]:
    """Bind a non-rework remote dispatch to the engine's recorded immutable 40-hex base_sha."""
    pinned_base = accept._normalize_git_sha(dispatch.base_sha)
    if not (rule_bundle.is_hex40_sha(pinned_base) and pinned_base.strip("0")):
        return None, None, "missing_base_sha"
    norm_eff = accept._normalize_git_sha(eff_base)
    if norm_eff is not None and norm_eff != pinned_base:
        return None, None, "base_mismatch"
    updated = dataclasses.replace(dispatch, base_sha=pinned_base) if dispatch.base_sha != pinned_base else dispatch
    return pinned_base, updated, None


def _load_remote_push(dispatch: exec_local.DispatchRecord, ledger: _ledger.Ledger, config_dir):
    """Return ((state_dir, lcfg, url), None) or (None, reason) for a remote rules check."""
    try:
        state_dir = _ledger.resolve_state_dir(ledger.state_dir)
    except _ledger.LedgerError:
        return None, "state_dir_inside_git_work_tree"
    try:
        lcfg = exec_local.load_local_exec_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    url = lcfg.repo_push_urls.get(dispatch.target_repo_key) if dispatch.target_repo_key else None
    if not accept._is_valid_push_url(url):
        return None, "missing_push_url"
    return (state_dir, lcfg, url), None


def _verify_remote_rework_rules_digest(loaded, rework_sha: str, *, git_runner, timeout_s: float, expected_digest: Optional[str]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Verify committed <rework_sha>:AGENTS.md from remote push URL in an isolated scratch bare repo."""
    from . import cursor_cloud
    state_dir, lcfg, url = loaded
    return cursor_cloud._verify_remote_rules_digest(lcfg.git_cmd, url, rework_sha, rework_sha, state_dir, tuple(lcfg.repos.values()), git_runner, min(accept.DEFAULT_CMD_TIMEOUT_S, timeout_s), expected_digest=expected_digest, push_credential=lcfg.push_credential, scratch_dir_name="remote_scratch")


def _uses_orca_remote(agent: Optional[str], placement: Optional[str]) -> bool:
    return placement == orca_remote.PLACEMENT and agent in orca_remote.SUPPORTED_AGENTS


@dataclasses.dataclass(frozen=True)
class _OrcaSubmitGateSnapshot:
    repo_policy_snap: Tuple[Tuple[str, bool], ...]
    orca_environment: str
    orca_agents: frozenset
    orca_command: str
    repo_selector: str
    oauth_remote_account_id: Optional[str] = None
    oauth_select_ssh_host: Optional[str] = None


def _repo_policy_snapshot(repo_key: Optional[str], *, config_dir=None) -> Tuple[bool, Optional[Tuple[Tuple[str, bool], ...]]]:
    """Load and parse repo-policy.json (+ legacy policy); return (allows_egress, canonical_snapshot)."""
    if not isinstance(repo_key, str) or not repo_key.strip():
        return False, None
    from .route import parse_repo_policy
    raw_policy = policy.load_repo_policy(config_dir=config_dir)
    parsed = parse_repo_policy(raw_policy)
    if parsed is None:
        return False, None
    repos = dict(parsed.repos)
    snapshot = tuple(sorted((str(k), bool(v)) for k, v in repos.items()))
    _, local_only, ambig = policy._lookup_repo_entry(repos, repo_key)
    return (not ambig and local_only is False), snapshot


def _has_configured_repo_policy(config_dir: Any) -> bool:
    """True when repo-policy.json exists (even broken/symlink) or config.json configures legacy_repo_policy_path (or is unreadable)."""
    try:
        local_dir = policy.resolve_config_dir(config_dir)
    except (OSError, ValueError, TypeError, RuntimeError):
        return True
    try:
        policy.read_config_object(local_dir / "repo-policy.json")
        return True
    except policy.ConfigFileError as exc:
        if exc.kind != "missing":
            return True
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        return True
    try:
        settings = policy.read_optional_config_object(local_dir / "config.json")
    except (policy.ConfigFileError, OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        return True
    return isinstance(settings, dict) and "legacy_repo_policy_path" in settings


def _remote_placement_policy_error(
    dispatch: exec_local.DispatchRecord,
    placement: str,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    config_dir: Any,
    *,
    phi_reason: Optional[str] = None,
) -> Tuple[Optional[str], Optional[Tuple[Tuple[str, bool], ...]]]:
    """Centralized fail-closed PHI, denied_placements, and egress repo-policy check."""
    if phi_reason is not None:
        for src in (handover, node):
            if isinstance(src, Mapping):
                if src.get("data_level") == policy.NO_MODEL_LEVEL:
                    return phi_reason, None
                raw_data = src.get("data")
                if isinstance(raw_data, Mapping) and policy._is_phi_token(raw_data.get("repo_class")):
                    return phi_reason, None
    raw_policy = policy.load_repo_policy(config_dir=config_dir)
    if phi_reason is not None and (
        policy.policy_repo_is_phi(dispatch.target_repo_key, raw_policy)
        or policy.local_repo_policy_is_phi(dispatch.target_repo_key, config_dir=config_dir)
    ):
        return phi_reason, None
    if placement in policy.policy_denied_placements(dispatch.target_repo_key, raw_policy):
        return policy.PLACEMENT_DENIED_BY_POLICY_REASON, None
    policy_ok, policy_snap = _repo_policy_snapshot(dispatch.target_repo_key, config_dir=config_dir)
    if not policy_ok or policy_snap is None:
        return "repo_policy_local_only", None
    return None, policy_snap


def _recheck_orca_egress_policy(dispatch: exec_local.DispatchRecord, *, handover: Optional[Mapping[str, Any]], node: Optional[Mapping[str, Any]], ledger: _ledger.Ledger, config_dir: Any, snapshot: _OrcaSubmitGateSnapshot, placement: str = orca_remote.PLACEMENT) -> Optional[str]:
    """Re-read every other input first; repo policy read and comparison are the VERY LAST operation before spawn."""
    def _orca_backend() -> Optional[str]:
        cur, err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if err or cur is None or not cur.enabled:
            return "remote_a_orca_unconfigured"
        if cur.environment != snapshot.orca_environment:
            return "orca_environment_changed"
        if dispatch.agent not in cur.agents or cur.agents != snapshot.orca_agents or cur.command != snapshot.orca_command or cur.resolve_repo_selector(dispatch.target_repo_key) != snapshot.repo_selector:
            return "remote_a_orca_unconfigured"
        if snapshot.oauth_remote_account_id is not None:
            cur_remote_id = cur.oauth_remote_accounts.get(dispatch.account_handle)
            cur_ssh_host = cur.oauth_select_ssh_host if cur.oauth_select_ssh_host is not None else cur.environment
            if cur_remote_id != snapshot.oauth_remote_account_id or cur_ssh_host != snapshot.oauth_select_ssh_host:
                return "remote_a_orca_unconfigured"
        return None
    return _recheck_remote_egress_policy(dispatch, handover=handover, node=node, ledger=ledger, config_dir=config_dir, repo_policy_snap=snapshot.repo_policy_snap, backend_check=_orca_backend, placement=placement)


def _spawn_orca_subprocess(argv: Sequence[str], *, runner: Any, timeout_s: float, deadline: Optional[float] = None, monotonic: Optional[Callable[[], float]] = None, require_complete_stderr: bool = False, pre_spawn_gate: Optional[Callable[[], Optional[str]]] = None, env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[int], str, str, Optional[str]]:
    """Unified Orca spawn helper: build env and compute deadline first; final gate (ending in repo policy check) is last before spawn."""
    if env is None:
        env = exec_local._scrubbed_worker_env()
    mono, eff = monotonic or time.monotonic, float(timeout_s)
    if deadline is not None:
        rem = deadline - mono()
        if rem <= 0:
            return None, "", "", "deadline_exceeded"
        eff = min(eff, rem)
    elif eff <= 0:
        return None, "", "", "deadline_exceeded"
    if pre_spawn_gate is not None and (gate_err := pre_spawn_gate()):
        return None, "", "", f"pre_spawn_gate:{gate_err}"
    return _run_wait(argv, eff, runner, require_complete_stderr=require_complete_stderr, env=env)


def _verify_orca_rules_digest_bounded(git_cmd: str, url: str, base_ref: Optional[str], base_sha: Optional[str], state_dir: Optional[str], repo_roots: Sequence[str], git_runner, timeout: float, *, expected_digest: Optional[str] = None, push_credential=None, deadline: Optional[float] = None, monotonic: Optional[Callable[[], float]] = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Orca-only deadline-aware remote rules verifier (leaves cursor_cloud._verify_remote_rules_digest untouched for Agy/Cursor)."""
    from . import cursor_cloud
    if not state_dir or not url:
        return None, None, rule_bundle.RULES_UNREADABLE_REASON
    mono = monotonic or time.monotonic
    eff_deadline = (mono() + float(timeout)) if deadline is None else deadline
    expired = [False]
    def _rem():
        rem = eff_deadline - mono()
        if rem <= 0:
            expired[0] = True
            return None
        return min(float(timeout), rem)
    def _fail(reason):
        return None, None, ("deadline_exceeded" if expired[0] else reason)
    start_sha = cursor_cloud._valid_sha(base_ref) if isinstance(base_ref, str) else None
    fetch_ref = start_sha
    if start_sha is None:
        if not isinstance(base_ref, str) or not base_ref:
            start_sha = fetch_ref = cursor_cloud._valid_sha(base_sha)
        else:
            ls_t = _rem()
            if ls_t is None:
                return None, None, "deadline_exceeded"
            resolved_sha, ls_err = cursor_cloud._poll_ls_remote(git_cmd, url, base_ref, git_runner, ls_t, repo_roots, strict=True, push_credential=push_credential)
            if ls_err in cursor_cloud._CRED_REFUSE_ERRORS:
                return None, None, ls_err
            if ls_err or not resolved_sha:
                return None, None, ("deadline_exceeded" if (expired[0] or eff_deadline - mono() <= 0) else rule_bundle.RULES_UNREADABLE_REASON)
            start_sha, fetch_ref = resolved_sha, f"refs/heads/{base_ref}"
    if not start_sha or not fetch_ref:
        return None, None, rule_bundle.RULES_UNREADABLE_REASON
    fn = cursor_cloud._wrap_git_runner(git_runner)
    parent = os.path.join(state_dir, "remote_scratch")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if cursor_cloud._in_repo(parent, repo_roots):
        return None, None, "tmpdir_inside_repo"
    with tempfile.TemporaryDirectory(prefix="rules-", dir=parent) as tmp:
        scratch = os.path.realpath(tmp)
        home, bare = os.path.join(scratch, "home"), os.path.join(scratch, "repo.git")
        os.mkdir(home, 0o700); os.mkdir(bare, 0o700)
        if cursor_cloud._in_repo(scratch, repo_roots) or home == os.path.realpath(os.getcwd()):
            return None, None, "tmpdir_inside_repo"
        cred_args, fetch_env, cred_err = cursor_cloud._remote_git_opts(url, push_credential, home, scratch, (*repo_roots, scratch))
        if cred_err:
            return None, None, (cred_err if cred_err in cursor_cloud._CRED_REFUSE_ERRORS else rule_bundle.RULES_UNREADABLE_REASON)
        def _invoke_git(argv, *, env):
            t = _rem()
            return (None, "timeout") if t is None else accept._invoke_runner(fn, argv, cwd=home, env=env, timeout=t)
        run = lambda *a: _invoke_git([git_cmd, "-c", f"core.hooksPath={os.devnull}", *a], env=cursor_cloud._git_env(home, scratch))
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
        fetch_argv = [git_cmd, "-C", bare, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", "-c", "transfer.fsckObjects=true", *cred_args, "fetch", "--depth=1", "--no-tags", f"--filter=blob:limit={rule_bundle.MAX_RULE_BYTES + 1}", "--", url, fetch_ref]
        if not ok(run("init", "--bare", "-q", bare)) or not ok(_invoke_git(fetch_argv, env=fetch_env)):
            return _fail(rule_bundle.RULES_UNREADABLE_REASON)
        if not ok(rev := run("-C", bare, "rev-parse", "--verify", "FETCH_HEAD^{commit}")):
            return _fail(rule_bundle.RULES_MISMATCH_REASON)
        if cursor_cloud._valid_sha(rev[0].stdout.strip()) != start_sha:
            return None, None, rule_bundle.RULES_MISMATCH_REASON
        def _rules_runner(argv, **kw):
            t = _rem()
            if t is None:
                raise subprocess.TimeoutExpired(argv, 0)
            clamped = min(float(kw.get("timeout", t)), t)
            if fn is not None:
                return fn(argv, **{**kw, "timeout": clamped})
            proc = subprocess.run(list(argv), cwd=kw.get("cwd"), env=kw.get("env"), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=clamped, check=False)
            return proc.returncode, proc.stdout, proc.stderr
        t_rules = _rem()
        if t_rules is None:
            return None, None, "deadline_exceeded"
        digest, rerr = rule_bundle.verify_git_commit_rules(bare, start_sha, expected_digest, runner=_rules_runner, git_cmd=git_cmd, cwd=home, env=cursor_cloud._git_env(home, scratch), timeout=t_rules)
        if expired[0]:
            return None, None, "deadline_exceeded"
        if rerr or not digest:
            return None, None, (rerr or rule_bundle.RULES_UNREADABLE_REASON)
        return start_sha, digest, None


def _verify_orca_base_rules_digest(dispatch: exec_local.DispatchRecord, base_ref: str, *, ledger: _ledger.Ledger, config_dir: Optional[str], git_runner, timeout_s: float, expected_digest: Optional[str], base_sha_override: Optional[str] = None, deadline: Optional[float] = None, monotonic: Optional[Callable[[], float]] = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Verify committed AGENTS.md on remote push URL for base_ref in an isolated scratch bare repo (Orca-only bounded verifier)."""
    loaded, err = _load_remote_push(dispatch, ledger, config_dir)
    if err:
        return None, None, err
    state_dir, lcfg, url = loaded
    return _verify_orca_rules_digest_bounded(lcfg.git_cmd, url, base_ref, base_sha_override if base_sha_override is not None else dispatch.base_sha, state_dir, tuple(lcfg.repos.values()), git_runner, min(accept.DEFAULT_CMD_TIMEOUT_S, timeout_s), expected_digest=expected_digest, push_credential=lcfg.push_credential, deadline=deadline, monotonic=monotonic)


_DONE_FLAGS = {
    "rejected": (False, False, False),
    "before_submit_point": (False, True, False),
    "submitted": (True, False, True),
    "unknown_submitted": (None, False, True),
    "failed": (False, False, False),
    "completed": (True, False, False),
}


def _done(rec, status, reason=None, **kw):
    submitted, retryable, slot_kept = _DONE_FLAGS[status]
    return exec_local._result_from_dispatch(rec, status=status, submitted=kw.pop("submitted", submitted), retryable=kw.pop("retryable", retryable), slot_kept=kw.pop("slot_kept", slot_kept), reason=reason, **kw)
def _launch_model_err(dispatch, config_dir):
    is_deepseek = exec_local._is_deepseek_dispatch(
        model=dispatch.model, family=dispatch.family, lane=dispatch.lane,
    )
    if dispatch.launch_model is None and not is_deepseek:
        return None
    if not is_deepseek and not exec_local.valid_launch_model(dispatch.launch_model, dispatch.model):
        return "invalid_launch_model"
    try:
        exec_local._validate_launch_model(
            dispatch.launch_model,
            dispatch.model,
            config_dir,
            lane=dispatch.lane,
            agent=dispatch.agent,
            family=dispatch.family,
        )
    except exec_local.ExecLocalError as exc:
        return exc.code
    return None
def _gate_prefix(timeout, placement, block, handover, node, events, node_id):
    return ("invalid_timeout" if not vm_adapter._valid_timeout(timeout) else "invalid_remote_placement" if (not _valid_tok(placement) or placement == "local" or exec_local._contains_sensitive_ledger_value(placement)) else "ledger_unreadable" if block == "ledger_unreadable" else "data_level_local_only" if _is_restricted(handover, node, events, node_id) else None)
def _gate_files(dispatch, eff_base, purpose, *, before_base=None, before_files=None):
    if not dispatch.target_repo_key or not eff_base: return "missing_repo_or_base"
    if before_base: return before_base
    if not _valid_tok(eff_base): return "invalid_remote_base"
    if before_files: return before_files
    if dispatch.node_type == "implement" and not dispatch.owned_files: return "missing_owned_files"
    if any(not _valid_tok(f) or f.startswith("/") for f in dispatch.owned_files): return "invalid_owned_files"
    if not exec_local._is_canonical_str(purpose) or exec_local._contains_secret_shape(purpose): return "invalid_purpose"
def _prior_digest(events, dispatch):
    return next((e.get("rules_digest") for e in reversed(events) if e.get("node") == dispatch.node_id and e.get("type") in ("submit", "receipt") and type(e.get("attempt")) is int and 1 <= e["attempt"] < dispatch.attempt_id and isinstance(e.get("rules_digest"), str) and exec_local._HEX64_RE.match(e["rules_digest"])), None)


# ---------------------------------------------------------------------------
# Shared remote writer steps. The orca-remote lane and the vm_free writer lane both
# run these exact functions for the pre-claim gate, rework base and committed rules
# check, spec writing, unlink-on-reject, the final policy gate and ledger rows.
# ---------------------------------------------------------------------------

_FINAL_GATE_IO_REASON = "final_gate_unreadable"
_FINAL_GATE_ERRORS = (OSError, ValueError, _ledger.LedgerError, exec_local.ExecLocalError)


def _prior_attempt_terminal(events: Sequence[Mapping[str, Any]], dispatch: exec_local.DispatchRecord) -> bool:
    return any(
        ev.get("node") == dispatch.node_id and ev.get("attempt") == dispatch.attempt_id and (dispatch.fence is None or ev.get("fence") == dispatch.fence)
        and ((ev.get("type") == "receipt" and ev.get("status") == "failed") or (ev.get("type") == "release" and ev.get("status") == "attempt_failed"))
        for ev in events
    )


def _remote_pre_gate(dispatch, *, placement, block, handover, node, events, eff_timeout, eff_base, eff_purpose, policy_ok=True, policy_err: Optional[str] = None, before_files, terminal_reason, pre_submit_check) -> Optional[str]:
    """First gate under the ledger lock, before any network, spec or ledger write."""
    eff_policy_err = policy_err if policy_err is not None else ("repo_policy_local_only" if not policy_ok else None)
    return (_gate_prefix(eff_timeout, placement, block, handover, node, events, dispatch.node_id)
            or _gate_files(dispatch, eff_base, eff_purpose, before_base=eff_policy_err, before_files=before_files)
            or (terminal_reason if _prior_attempt_terminal(events, dispatch) else None)
            or block or (pre_submit_check() if pre_submit_check else None))


def _recheck_remote_egress_policy(dispatch: exec_local.DispatchRecord, *, handover, node, ledger: _ledger.Ledger, config_dir: Any, repo_policy_snap, backend_check: Optional[Callable[[], Optional[str]]] = None, placement: Optional[str] = None) -> Optional[str]:
    """Data level first, then the lane backend, then the repo policy read as the VERY LAST operation."""
    if _is_restricted(handover, node, ledger.read_events(), dispatch.node_id):
        return "data_level_local_only"
    if backend_check is not None and (err := backend_check()):
        return err
    if placement is not None:
        raw_policy = policy.load_repo_policy(config_dir=config_dir)
        if placement in policy.policy_denied_placements(dispatch.target_repo_key, raw_policy):
            return policy.PLACEMENT_DENIED_BY_POLICY_REASON
    allows, cur_snap = _repo_policy_snapshot(dispatch.target_repo_key, config_dir=config_dir)
    _, cur_local_only, cur_ambig = policy._lookup_repo_entry(dict(cur_snap or ()), dispatch.target_repo_key)
    if not allows or cur_snap is None or cur_snap != repo_policy_snap or cur_ambig or cur_local_only is not False:
        return "repo_policy_local_only"
    return None


def _safe_final_gate(gate: Callable[[], Optional[str]]) -> Callable[[], Optional[str]]:
    """An I/O failure while re-reading policy refuses instead of escaping past cleanup."""
    def _run() -> Optional[str]:
        try:
            return gate()
        except _FINAL_GATE_ERRORS:
            return _FINAL_GATE_IO_REASON
    return _run


def _gate_and_deadline(final_gate: Callable[[], Optional[str]], submit_deadline: float, mono: Callable[[], float], timeout_reason: str) -> Optional[str]:
    """Final policy gate, then the pre-claim deadline."""
    if err := final_gate():
        return err
    return timeout_reason if submit_deadline - mono() <= 0 else None


def _resolve_remote_base_and_rules(dispatch: exec_local.DispatchRecord, events: Sequence[Mapping[str, Any]], eff_base: str, *, ledger: _ledger.Ledger, config_dir, git_runner, eff_timeout: float, submit_deadline: float, mono: Callable[[], float], timeout_reason: str):
    """Rework base (moved base rejects) or immutable pin, then the committed AGENTS.md check.

    Returns (dispatch, eff_base, remote_digest, reason)."""
    is_rework, rework_sha, rework_err = _resolve_remote_rework_base(dispatch, events)
    expected_digest = dispatch.rules_digest

    def _rules_digest_or_reason(rec, base_ref: str, *, override: Optional[str] = None):
        rem_rules = submit_deadline - mono()
        if rem_rules <= 0:
            return None, timeout_reason
        verified_sha, digest, rules_err = _verify_orca_base_rules_digest(rec, base_ref, ledger=ledger, config_dir=config_dir, git_runner=git_runner, timeout_s=min(float(eff_timeout), rem_rules), expected_digest=expected_digest, deadline=submit_deadline, monotonic=mono, base_sha_override=override)
        if rules_err == "deadline_exceeded":
            return None, timeout_reason
        if rules_err or not digest or verified_sha != (override if override is not None else base_ref):
            return None, (rules_err or "rules_file_unreadable")
        return digest, None

    if is_rework:
        if rework_err or not rework_sha:
            return dispatch, eff_base, None, (rework_err or "rework_base_moved")
        if not (orca_probe.is_valid_base_sha(rework_sha) and rework_sha.strip("0")):
            return dispatch, eff_base, None, "invalid_base_sha"
        remote_digest, rules_fail = _rules_digest_or_reason(dispatch, rework_sha, override=rework_sha)
        eff_base = rework_sha
    else:
        pinned_base, updated_dispatch, base_err = _pin_immutable_base(dispatch, eff_base)
        if base_err or not pinned_base or updated_dispatch is None:
            return dispatch, eff_base, None, (base_err or "missing_base_sha")
        dispatch, eff_base = updated_dispatch, pinned_base
        remote_digest, rules_fail = _rules_digest_or_reason(dispatch, eff_base)
    return dispatch, eff_base, remote_digest, rules_fail


def _unlink_quiet(*paths: Optional[str]) -> None:
    for path in paths:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _spec_setup_reason(exc: BaseException) -> str:
    if isinstance(exc, exec_local.ExecLocalError):
        return exc.code
    if isinstance(exc, _ledger.LedgerError):
        return "state_dir_inside_git_work_tree"
    if isinstance(exc, ValueError) and str(exc) == "secret_in_argv":
        return "secret_in_argv"
    return "spec_setup_failed"


def _write_remote_spec(ledger: _ledger.Ledger, dispatch: exec_local.DispatchRecord, spec_text: str, *, readonly_review: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Write the attempt spec with exclusive create; a failed write removes the file it created.

    Returns (spec_file, None) or (None, reason)."""
    rec = dataclasses.replace(dispatch, spec_text=spec_text)
    created: Optional[str] = None
    try:
        state_dir = _ledger.resolve_state_dir(ledger.state_dir)
        path = exec_local._attempt_subpath(state_dir, "specs", rec, exec_local._spec_leaf(rec))
        created = None if os.path.lexists(path) else path
        return exec_local._write_spec_file(state_dir, rec, readonly_review=readonly_review), None
    except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
        if created is not None:
            _unlink_quiet(created)
        return None, _spec_setup_reason(exc)


def _reject_unlinking(dispatch: exec_local.DispatchRecord, reason: str, *paths: Optional[str]) -> exec_local.ExecutionResult:
    """Unlink-on-reject: a refusal before the write-ahead claim leaves no spec or staged file."""
    _unlink_quiet(*paths)
    return _done(dispatch, "rejected", reason)


def _write_ahead_claim_row(dispatch: exec_local.DispatchRecord, placement: str, ts: float, entry: str) -> Dict[str, Any]:
    return _event(dispatch, placement, ts, "claim", state="write_ahead", status="write_ahead", reason=exec_local._entry_binding_tag(entry))


def _append_write_ahead_claim(ledger: _ledger.Ledger, dispatch: exec_local.DispatchRecord, placement: str, ts: float, entry: str) -> None:
    ledger.append(_write_ahead_claim_row(dispatch, placement, ts, entry))


def _before_submit_receipt(dispatch: Any, placement: str, ts: float, reason: str, **extra: Any) -> Dict[str, Any]:
    return _event(dispatch, placement, ts, "receipt", state="before_submit_point", status="submit_not_started", reason=f"before_submit_point:{reason}", **extra)


def _submit_row(dispatch: exec_local.DispatchRecord, placement: str, ts: float, *, sample_ref: str, branch: str, binding: str, before_load: Any) -> Tuple[exec_local.DispatchRecord, Dict[str, Any]]:
    sub = dataclasses.replace(dispatch, branch=branch)
    return sub, _event(sub, placement, ts, "submit", state="submitted", status="submitted", sample_ref=sample_ref, branch=branch, exit_code=0, reason=binding, local_load_before=before_load)


def _append_submit(ledger: _ledger.Ledger, dispatch: exec_local.DispatchRecord, placement: str, ts: float, *, sample_ref: str, branch: str, binding: str, before_load: Any) -> exec_local.DispatchRecord:
    sub, row = _submit_row(dispatch, placement, ts, sample_ref=sample_ref, branch=branch, binding=binding, before_load=before_load)
    ledger.append(row)
    return sub


_LEDGER_READ_TRIES = 2
_TERMINAL_WRITE_TRIES = 4


def _rows_landed_state(ledger: _ledger.Ledger, rows: Sequence[Mapping[str, Any]]) -> Optional[bool]:
    """Whether rows are the ledger's last committed events (an append that wrote and then raised).

    None when the ledger could not be read back: the caller must not treat that as "not written"."""
    if not rows:
        return True
    try:
        want = [json.loads(json.dumps(r, ensure_ascii=True, allow_nan=False, separators=(",", ":"))) for r in rows]
    except (ValueError, TypeError):
        return False
    n = len(want)
    for _ in range(_LEDGER_READ_TRIES):
        try:
            events = ledger.read_events()
        except (_ledger.LedgerError, OSError, ValueError, TypeError):
            continue
        return any(events[i:i + n] == want for i in range(len(events) - n, -1, -1))
    return None


def _rows_landed(ledger: _ledger.Ledger, rows: Sequence[Mapping[str, Any]]) -> bool:
    return _rows_landed_state(ledger, rows) is True


def _append_terminal_rows(ledger: _ledger.Ledger, rows: Sequence[Mapping[str, Any]]) -> None:
    """The one terminal ledger writer for the orca-remote and vm_free writer lanes.

    Failure and success receipts, worker releases, attempt releases and unknown_submitted rows all
    go through here, in one atomic batch. A ledger error is retried (a bounded number of times) so
    transient write errors after the claim or submit do not leave the outcome unrecorded; rows that
    already landed before the error are not written twice. The last failure propagates."""
    batch = list(rows)
    for attempt in range(1, _TERMINAL_WRITE_TRIES + 1):
        try:
            ledger.append_many(batch)
            return
        except (_ledger.LedgerError, OSError):
            if _rows_landed(ledger, batch):
                return
            if attempt == _TERMINAL_WRITE_TRIES:
                raise


from .exec_local_validate import _vm_receipt_writer_agent


def _terminal_receipt_row(rec: Any, placement: str, ts: float, status: str, reason: Optional[str], *, exit_code: Optional[int], **extra: Any) -> Dict[str, Any]:
    """A completed or failed terminal receipt carrying the dispatch's writer agent and family.

    A vm_free dispatch with agent "vm" records its family's writer agent (see _vm_receipt_writer_agent)."""
    if placement == VM_FREE_PLACEMENT and getattr(rec, "agent", None) == "vm" and "agent" not in extra:
        if (writer_agent := _vm_receipt_writer_agent(getattr(rec, "family", None))) is not None:
            extra["agent"] = writer_agent
    return _event(rec, placement, ts, "receipt", state=status, status=status, reason=reason, exit_code=exit_code, **extra)


def _worker_release_row(rec: Any, placement: str, ts: float, *, sample_ref: Optional[str], reason: Optional[str], state: str = "released", status: str = "released", exit_code: Optional[int] = None) -> Dict[str, Any]:
    return _event(rec, placement, ts, "worker_release", sample_ref=sample_ref, state=state, status=status, reason=reason, exit_code=exit_code)


def _attempt_failed_release_row(rec: Any, placement: str, ts: float, reason: Optional[str], *, sample_ref: Optional[str], branch: Optional[str]) -> Dict[str, Any]:
    return _event(rec, placement, ts, "release", status="attempt_failed", reason=reason, sample_ref=sample_ref, branch=branch)


def _unknown_submitted_row(rec: Any, placement: str, ts: float, reason: str, **extra: Any) -> Dict[str, Any]:
    return _event(rec, placement, ts, "unknown_submitted", state="unknown_submitted", status="needs_you", reason=reason, **extra)


def _failed_terminal_rows(rec: Any, placement: str, ts: float, reason: str, *, sample_ref: Optional[str], branch: Optional[str], exit_code: int, before_submit: bool = False, worker_release_reason: Optional[str] = None) -> List[Dict[str, Any]]:
    """Failed receipt and attempt release; a confirmed worker release frees the slot with them."""
    rows: List[Dict[str, Any]] = []
    if before_submit:
        rows.append(_event(rec, placement, ts, "receipt", state="before_submit_point", status="submit_not_started", reason=reason, sample_ref=sample_ref, branch=branch, exit_code=exit_code))
    rows.append(_terminal_receipt_row(rec, placement, ts, "failed", reason, exit_code=exit_code, sample_ref=sample_ref, branch=branch))
    if worker_release_reason is not None:
        rows.append(_worker_release_row(rec, placement, ts, sample_ref=sample_ref, reason=worker_release_reason))
    rows.append(_attempt_failed_release_row(rec, placement, ts, reason, sample_ref=sample_ref, branch=branch))
    return rows


def _completed_terminal_rows(rec: Any, placement: str, ts: float, *, sample_ref: str, branch: str, commit: str, worker_release_reason: str) -> List[Dict[str, Any]]:
    return [
        _terminal_receipt_row(rec, placement, ts, "completed", "ok", exit_code=0, sample_ref=sample_ref, branch=branch, commit=commit),
        _worker_release_row(rec, placement, ts, sample_ref=sample_ref, reason=worker_release_reason),
    ]


class _RemoteOAuthLockTimeout(Exception):
    pass


def _remote_orca_oauth_lock_path(config_dir: pathlib.Path, environment: str) -> pathlib.Path:
    env_val, err = orca_remote.validate_environment(environment)
    if err or env_val is None:
        raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed")
    return config_dir / f".remote-codex-oauth-{env_val}.lock"


@contextmanager
def _remote_orca_oauth_select_lock(
    config_dir: pathlib.Path,
    environment: str,
    *,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    timeout_s: Optional[float] = None,
):
    """Acquire exclusive host-wide flock protecting remote-a Orca Codex OAuth account selection and spawn."""
    mono = monotonic or time.monotonic
    slp = sleep or time.sleep
    eff_timeout = exec_local._ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S if timeout_s is None else float(timeout_s)
    lock_deadline = mono() + eff_timeout
    if deadline is not None:
        lock_deadline = min(lock_deadline, deadline)
    lock_path = _remote_orca_oauth_lock_path(config_dir, environment)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        exec_local._check_orca_oauth_config_dir(config_dir, tighten_mode=True)
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
        if not stat.S_ISREG(st.st_mode):
            raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed")
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, InterruptedError):
                remaining = lock_deadline - mono()
                if remaining <= 0:
                    if deadline is not None and (deadline - mono()) <= 0:
                        raise _RemoteOAuthLockTimeout() from None
                    raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
                slp(min(exec_local._ORCA_OAUTH_LOCK_POLL_INTERVAL_S, remaining))
            except OSError:
                raise exec_local.ExecLocalError("remote_oauth_select_lock_failed", code="remote_oauth_select_lock_failed") from None
        yield
    finally:
        os.close(fd)


_REMOTE_ORCA_WORKER_BOUND_STATES = (
    exec_local._ORCA_WORKER_BOUND_STATES
    | frozenset({"done", "cancelled", "canceled", "abandoned"})
)


def _remote_orca_oauth_pending_path(config_dir: pathlib.Path, environment: str) -> pathlib.Path:
    env_val, err = orca_remote.validate_environment(environment)
    if err or env_val is None:
        raise exec_local.ExecLocalError("remote_oauth_pending_unconfirmed", code="remote_oauth_pending_unconfirmed")
    return config_dir / f".remote-orca-oauth-pending-{env_val}.json"


def _read_remote_orca_oauth_pending(config_dir: pathlib.Path, environment: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Read .remote-orca-oauth-pending-<env>.json safely (O_NOFOLLOW + regular file + schema check)."""
    try:
        exec_local._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
        pending_path = _remote_orca_oauth_pending_path(config_dir, environment)
    except (OSError, exec_local.ExecLocalError):
        return "invalid", None
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(pending_path, flags)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > exec_local._ORCA_OAUTH_PENDING_MAX_BYTES:
            return "invalid", None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(exec_local._ORCA_OAUTH_PENDING_MAX_BYTES + 1)
    except OSError:
        return "invalid", None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > exec_local._ORCA_OAUTH_PENDING_MAX_BYTES:
        return "invalid", None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError, TypeError):
        return "invalid", None
    if not isinstance(doc, dict) or "dispatch_id" not in doc:
        return "invalid", None
    dispatch_id = doc.get("dispatch_id")
    if dispatch_id is not None and not orca_remote.is_valid_dispatch_id(dispatch_id):
        return "invalid", None
    account_handle = doc.get("account_handle")
    if not exec_local._is_valid_orca_oauth_account_handle(account_handle):
        return "invalid", None
    reason = doc.get("reason")
    recorded_at = doc.get("recorded_at")
    try:
        if not exec_local._is_canonical_str(reason) or not exec_local._is_nonneg_num(recorded_at):
            return "invalid", None
        recorded_at_f = float(recorded_at)
    except OverflowError:
        return "invalid", None
    return "present", {
        "dispatch_id": dispatch_id,
        "account_handle": account_handle,
        "reason": reason,
        "recorded_at": recorded_at_f,
    }


def _write_remote_orca_oauth_pending(
    config_dir: pathlib.Path,
    environment: str,
    *,
    dispatch_id: Optional[str],
    account_handle: str,
    reason: str,
    recorded_at: float,
) -> None:
    """Atomically write sanitized .remote-orca-oauth-pending-<env>.json, refusing symlinks/non-regular files."""
    exec_local._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = _remote_orca_oauth_pending_path(config_dir, environment)
    if os.path.lexists(pending_path):
        st = os.lstat(pending_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(errno.ELOOP, "pending guard must be a regular file")
    safe_did = dispatch_id if (dispatch_id is not None and orca_remote.is_valid_dispatch_id(dispatch_id)) else None
    payload = (
        json.dumps(
            {
                "dispatch_id": safe_did,
                "account_handle": account_handle,
                "reason": reason,
                "recorded_at": float(recorded_at),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    exec_local._atomic_write_bytes(str(pending_path), payload)


def _clear_remote_orca_oauth_pending(config_dir: pathlib.Path, environment: str) -> None:
    """Remove .remote-orca-oauth-pending-<env>.json if present."""
    exec_local._check_orca_oauth_config_dir(config_dir, tighten_mode=False)
    pending_path = _remote_orca_oauth_pending_path(config_dir, environment)
    try:
        os.unlink(pending_path)
    except FileNotFoundError:
        pass


def _remote_worker_start_is_bound(stdout: str, dispatch_id: str) -> bool:
    """Return True only when worker-start --json explicitly confirms dispatch_id is already bound."""
    doc = exec_local._try_parse_orca_oauth_json_obj(stdout)
    if not isinstance(doc, dict) or doc.get("ok") is False:
        return False
    if doc.get("ok") is not None and doc.get("ok") is not True:
        return False
    container = doc.get("result") if "result" in doc else doc
    if not isinstance(container, dict):
        return False
    if exec_local._server_record(container):
        return False
    if container.get("dispatchId") != dispatch_id:
        return False
    state = container.get("state")
    if state is None and isinstance(container.get("worker"), dict):
        state = container["worker"].get("state")
    return exec_local._is_canonical_str(state) and state.lower() in _REMOTE_ORCA_WORKER_BOUND_STATES


def _classify_remote_orca_worker_show(
    rc: Optional[int],
    stdout: str,
    stderr: str,
    run_err: Optional[str],
    dispatch_id: str,
) -> str:
    """Classify remote `worker-show --json` into 'bound', 'absent', 'pending', or 'unconfirmed'."""
    if run_err is not None or type(rc) is not int or not isinstance(stdout, str):
        return "unconfirmed"
    doc = exec_local._try_parse_orca_oauth_json_obj(stdout)
    if doc is None and rc != 0 and isinstance(stderr, str) and stderr:
        doc = exec_local._try_parse_orca_oauth_json_obj(stderr)
    if not isinstance(doc, dict):
        return "unconfirmed"
    if rc == 0 and doc.get("ok") is True:
        result = doc.get("result")
        if not isinstance(result, dict):
            return "unconfirmed"
        for cand in (
            result.get("dispatchId"),
            result["dispatch"].get("id") if isinstance(result.get("dispatch"), dict) else None,
            result["worker"].get("dispatchId") if isinstance(result.get("worker"), dict) else None,
        ):
            if cand is not None and (type(cand) is not str or cand != dispatch_id):
                return "unconfirmed"
        if exec_local._server_record(result):
            return "unconfirmed"
        worker = result.get("worker") if isinstance(result.get("worker"), dict) else None
        state = result.get("state")
        if state is None and worker is not None:
            state = worker.get("state")
        liveness = result.get("liveness")
        if liveness is None and worker is not None:
            liveness = worker.get("liveness")
        if (state is not None and type(state) is not str) or (liveness is not None and type(liveness) is not str):
            return "unconfirmed"
        if (exec_local._is_canonical_str(state) and state.lower() in _REMOTE_ORCA_WORKER_BOUND_STATES) or (
            exec_local._is_canonical_str(liveness) and liveness.lower() == "exited"
        ):
            return "bound"
        return "pending"
    if doc.get("ok") is False:
        err = doc.get("error")
        code = err.get("code") if isinstance(err, dict) else None
        if type(code) is str and code in exec_local._ORCA_WORKER_ABSENT_ERROR_CODES:
            return "absent"
    return "unconfirmed"


def _query_remote_orca_worker_show(
    runner: Any,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    dispatch_id: str,
    *,
    timeout_s: float,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
) -> str:
    """Query remote `orca orchestration worker-show` and return 'bound', 'absent', 'pending', or 'unconfirmed'."""
    try:
        argv = orca_remote.build_worker_show_argv(orca_cfg, dispatch_id)
        rc, stdout, stderr, run_err = _spawn_orca_subprocess(
            argv,
            runner=runner,
            timeout_s=float(timeout_s),
            deadline=deadline,
            monotonic=monotonic,
            require_complete_stderr=False,
        )
        return _classify_remote_orca_worker_show(rc, stdout, stderr, run_err, dispatch_id)
    except Exception:
        return "unconfirmed"


def _wait_for_remote_orca_worker_bound(
    runner: Any,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    dispatch_id: str,
    *,
    timeout_s: float,
    monotonic: Optional[Callable[[], float]] = None,
    sleep: Optional[Callable[[float], None]] = None,
) -> bool:
    """Poll remote `worker-show` inside the selector lock until bound/exited or timeout expires."""
    mono = monotonic or time.monotonic
    slp = sleep or time.sleep
    deadline = mono() + float(timeout_s)
    while True:
        remaining = deadline - mono()
        if remaining <= 0:
            return False
        status = _query_remote_orca_worker_show(
            runner,
            orca_cfg,
            dispatch_id,
            timeout_s=min(exec_local._ORCA_OAUTH_CMD_TIMEOUT_S, remaining),
            deadline=deadline,
            monotonic=mono,
        )
        if status == "bound":
            return True
        remaining = deadline - mono()
        if remaining <= 0:
            return False
        slp(min(exec_local._ORCA_OAUTH_READY_POLL_INTERVAL_S, remaining))


def _check_remote_orca_oauth_pending_before_select(
    config_dir: pathlib.Path,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    *,
    runner: Any,
    submit_deadline: float,
    monotonic: Callable[[], float],
) -> Optional[str]:
    """Fail closed before `account select` if a prior remote-a Codex OAuth launch is unconfirmed."""
    guard_state, pending_doc = _read_remote_orca_oauth_pending(config_dir, orca_cfg.environment)
    if guard_state == "absent":
        return None
    if guard_state != "present" or pending_doc is None:
        return "remote_oauth_pending_unconfirmed"
    pending_did = pending_doc["dispatch_id"]
    if pending_did is None:
        return "remote_oauth_pending_unconfirmed"
    remaining = submit_deadline - monotonic()
    if remaining <= 0:
        return "remote_oauth_pending_unconfirmed"
    show_status = _query_remote_orca_worker_show(
        runner,
        orca_cfg,
        pending_did,
        timeout_s=min(exec_local._ORCA_OAUTH_CMD_TIMEOUT_S, remaining),
        deadline=submit_deadline,
        monotonic=monotonic,
    )
    if show_status not in ("bound", "absent"):
        return "remote_oauth_pending_unconfirmed"
    try:
        _clear_remote_orca_oauth_pending(config_dir, orca_cfg.environment)
    except (OSError, exec_local.ExecLocalError):
        return "remote_oauth_pending_unconfirmed"
    return None


def _finalize_remote_orca_oauth_codex_launch(
    config_dir: pathlib.Path,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    *,
    runner: Any,
    status: str,
    submitted: Optional[bool],
    dispatch_id: Optional[str],
    stdout: str,
    account_handle: str,
    recorded_at: float,
    submit_deadline: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    """Clear or persist .remote-orca-oauth-pending-<env>.json according to worker-start outcome (caller holds select lock)."""
    if (
        status in ("before_submit_point", "rejected")
        and submitted is False
        and not dispatch_id
    ):
        try:
            _clear_remote_orca_oauth_pending(config_dir, orca_cfg.environment)
        except (OSError, exec_local.ExecLocalError):
            pass
    elif (
        status == "submitted"
        and dispatch_id
        and orca_remote.is_valid_dispatch_id(dispatch_id)
    ):
        fast_ready = _remote_worker_start_is_bound(stdout, dispatch_id)
        remaining_s = max(0.0, submit_deadline - monotonic())
        confirmed = fast_ready or _wait_for_remote_orca_worker_bound(
            runner,
            orca_cfg,
            dispatch_id,
            timeout_s=min(exec_local._ORCA_OAUTH_READY_TIMEOUT_S, remaining_s),
            monotonic=monotonic,
            sleep=sleep,
        )
        if confirmed:
            try:
                _clear_remote_orca_oauth_pending(config_dir, orca_cfg.environment)
            except (OSError, exec_local.ExecLocalError):
                pass
        else:
            try:
                _write_remote_orca_oauth_pending(
                    config_dir,
                    orca_cfg.environment,
                    dispatch_id=dispatch_id,
                    account_handle=account_handle,
                    reason="remote_oauth_binding_unconfirmed",
                    recorded_at=recorded_at,
                )
            except (OSError, exec_local.ExecLocalError):
                pass
    else:
        pending_did = dispatch_id if orca_remote.is_valid_dispatch_id(dispatch_id) else None
        pending_reason = (
            "remote_oauth_worker_unknown_submitted"
            if status == "unknown_submitted"
            else "remote_oauth_binding_unconfirmed"
        )
        try:
            _write_remote_orca_oauth_pending(
                config_dir,
                orca_cfg.environment,
                dispatch_id=pending_did,
                account_handle=account_handle,
                reason=pending_reason,
                recorded_at=recorded_at,
            )
        except (OSError, exec_local.ExecLocalError):
            pass


def _resolve_remote_codex_oauth_account(
    dispatch: exec_local.DispatchRecord,
    orca_cfg: orca_remote.OrcaRemoteConfig,
    config_dir: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(remote_account_id, err)`` for a remote-a Codex OAuth dispatch, or ``(None, None)`` otherwise."""
    if dispatch.agent != "codex" or dispatch.launch_model is not None:
        return None, None
    lane_key: Optional[str] = None
    try:
        lanes_map = exec_local.load_lanes_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        if exc.code != "missing_lanes_config":
            return None, exc.code
        lanes_map = None
    if lanes_map is not None:
        lane_entry = lanes_map.get(dispatch.lane)
        if lane_entry is not None:
            lane_key = lane_entry.key
    is_oauth_handle = orca_remote.is_valid_oauth_account_handle(dispatch.account_handle)
    if lane_key != "oauth" and not is_oauth_handle:
        return None, None
    if not is_oauth_handle:
        return None, "remote_oauth_account_unmapped"
    remote_id = orca_cfg.oauth_remote_accounts.get(dispatch.account_handle)
    if remote_id is None or not orca_remote.is_valid_remote_oauth_account_id(remote_id):
        return None, "remote_oauth_account_unmapped"
    return remote_id, None


def _execute_orca_remote(dispatch: exec_local.DispatchRecord, *, placement: str, ledger: _ledger.Ledger, handover=None, node=None, purpose=None, config_dir=None, runner=None, account_select_runner=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, pre_submit_check=None, monotonic: Optional[Callable[[], float]] = None, sleep: Optional[Callable[[float], None]] = None) -> exec_local.ExecutionResult:
    """Invoke Orca supervised worker CLI for remote-a Codex/Grok and record in ledger."""
    orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=(runner is None))
    if orca_err == "orca_command_not_executable":
        return _done(dispatch, "rejected", orca_err)
    if reason := remote_dispatch_exclusion(dispatch.agent, placement, orca_config=orca_cfg):
        return _done(dispatch, "rejected", reason)
    if orca_err or orca_cfg is None or not orca_cfg.enabled:
        return _done(dispatch, "rejected", orca_err or "remote_a_orca_unconfigured")
    if (lm := _launch_model_err(dispatch, config_dir)):
        return _done(dispatch, "rejected", lm)
    eff_timeout = orca_cfg.timeouts.submit_s if timeout_s is None else timeout_s
    eff_purpose = purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    with ledger.exclusive_lock():
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        events = [] if block == "ledger_unreadable" else ledger.read_events()
        eff_base = (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or orca_cfg.base or dispatch.base_sha
        repo_selector = orca_cfg.resolve_repo_selector(dispatch.target_repo_key)
        policy_err, initial_policy_snap = _remote_placement_policy_error(dispatch, placement, handover, node, config_dir)
        err = _remote_pre_gate(dispatch, placement=placement, block=block, handover=handover, node=node, events=events, eff_timeout=eff_timeout, eff_base=eff_base, eff_purpose=eff_purpose, policy_err=policy_err, before_files=("missing_orca_repo_selector" if not repo_selector else None), terminal_reason="orca_submit_unknown", pre_submit_check=pre_submit_check)
        if err:
            return _done(dispatch, "rejected", err, slot_kept=(err == block and block != "ledger_unreadable"))
        # Fail closed before any remote fetch, spec write, write-ahead claim, or spawn if a Codex OAuth account is unmapped.
        remote_oauth_account_id, oauth_err = _resolve_remote_codex_oauth_account(dispatch, orca_cfg, config_dir)
        if oauth_err:
            return _done(dispatch, "rejected", oauth_err)
        select_argv: Optional[List[str]] = None
        oauth_ssh_host: Optional[str] = None
        if remote_oauth_account_id is not None:
            try:
                select_argv = orca_remote.build_remote_account_select_argv(orca_cfg, remote_oauth_account_id)
            except ValueError:
                return _done(dispatch, "rejected", "invalid_orca_config")
            oauth_ssh_host = orca_cfg.oauth_select_ssh_host if orca_cfg.oauth_select_ssh_host is not None else orca_cfg.environment
        # The verify command list is read once; the prompt header uses this same list. A dispatched
        # implement handover without verify commands is refused like the vm_free writer lane refuses it.
        verify = _remote_verify_commands(handover, node)
        if dispatch.node_type == "implement" and isinstance(handover, Mapping) and not verify:
            return _done(dispatch, "rejected", "missing_verify_commands")
        assert initial_policy_snap is not None and repo_selector is not None
        gate_snapshot = _OrcaSubmitGateSnapshot(repo_policy_snap=initial_policy_snap, orca_environment=orca_cfg.environment, orca_agents=orca_cfg.agents, orca_command=orca_cfg.command, repo_selector=repo_selector, oauth_remote_account_id=remote_oauth_account_id, oauth_select_ssh_host=oauth_ssh_host)
        final_gate = _safe_final_gate(lambda: _recheck_orca_egress_policy(dispatch, handover=handover, node=node, ledger=ledger, config_dir=config_dir, snapshot=gate_snapshot, placement=placement))
        mono = monotonic or time.monotonic
        slp = sleep or time.sleep
        submit_deadline = mono() + float(eff_timeout)
        review, expected_branch = None, f"workro/{_cloud_task(dispatch.task_id, dispatch.attempt_id)}"
        if dispatch.node_type == "review":
            expected_branch = _orca_review_branch(dispatch.node_id, dispatch.attempt_id)
            tip, writer_branch, reason = _review_target(dispatch, events, ledger.state_dir, expected_branch, config_dir, git_runner, branch_collision="invalid", deadline=submit_deadline, monotonic=mono)
            if reason:
                return _done(dispatch, "before_submit_point", reason)
            review = (dispatch.target_repo_key, writer_branch, tip)
            dispatch = dataclasses.replace(dispatch, tip_sha=tip)
        dispatch, eff_base, remote_digest, rules_fail = _resolve_remote_base_and_rules(dispatch, events, eff_base, ledger=ledger, config_dir=config_dir, git_runner=git_runner, eff_timeout=float(eff_timeout), submit_deadline=submit_deadline, mono=mono, timeout_reason="orca_submit_timeout")
        if rules_fail:
            return _done(dispatch, "rejected", rules_fail)
        if dispatch.node_type == "review":
            assert review is not None
            r_repo, r_writer_branch, r_tip = review[:3]
            review_diff_sha256, diff_err = _compute_remote_review_diff_sha256(
                r_repo, r_writer_branch, eff_base, r_tip,
                state_dir=ledger.state_dir, config_dir=config_dir, git_runner=git_runner,
                expected_diff_sha256=dispatch.diff_sha256, deadline=submit_deadline, monotonic=mono,
            )
            if diff_err == "deadline_exceeded":
                return _done(dispatch, "rejected", "orca_submit_timeout")
            if diff_err or not review_diff_sha256:
                return _done(dispatch, "before_submit_point", diff_err or "review_diff_compute_failed")
            review = (r_repo, r_writer_branch, r_tip, review_diff_sha256)
            dispatch = dataclasses.replace(dispatch, diff_sha256=review_diff_sha256)
        # Re-check policy, data_level, Orca enabled/agents, and deadline right after git fetch (before writing spec).
        if post_fetch_err := _gate_and_deadline(final_gate, submit_deadline, mono, "orca_submit_timeout"):
            return _done(dispatch, "rejected", post_fetch_err)
        dispatch = dataclasses.replace(dispatch, rules_digest=remote_digest)
        if not (orca_probe.is_valid_base_sha(eff_base) and eff_base.strip("0")):
            return _done(dispatch, "rejected", "invalid_base_sha")
        try:
            ts = _resolve_clock_ts(now, clock)
            base_prompt = dispatch.spec_text if review else _compose_remote_prompt(dispatch, handover, node, events, orca_cfg.timeouts.collect_s, now=ts, verify_commands=verify)
            worker_spec = orca_remote.compose_worker_spec(base_prompt, branch=expected_branch, base_ref=eff_base, identity=orca_cfg.worker_identity, review=review)
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
            return _done(dispatch, "rejected", _spec_setup_reason(exc))
        spec_file, spec_err = _write_remote_spec(ledger, dispatch, worker_spec, readonly_review=(dispatch.node_type == "review"))
        if spec_err or spec_file is None:
            return _done(dispatch, "rejected", spec_err or "spec_setup_failed")
        try:
            argv = orca_remote.build_worker_start_argv(orca_cfg, repo_key=dispatch.target_repo_key, agent=dispatch.agent, task_title=orca_remote.build_task_title(dispatch.task_id, dispatch.node_id, dispatch.attempt_id), spec_file=spec_file, model=dispatch.launch_model or dispatch.model, base_sha=eff_base, effort=dispatch.effort)
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
            return _reject_unlinking(dispatch, _spec_setup_reason(exc), spec_file)
        binding = orca_remote.format_environment_binding(orca_cfg.environment, attempt_id=dispatch.attempt_id)
        before_load = load_telemetry.sample_local_load()
        # Re-check policy, data_level, Orca enabled/agents, and deadline after spec/telemetry I/O and before write-ahead claim.
        if pre_claim_err := _gate_and_deadline(final_gate, submit_deadline, mono, "orca_submit_timeout"):
            return _reject_unlinking(dispatch, pre_claim_err, spec_file)
        # Lock order is ledger.exclusive_lock() -> remote_orca_oauth_select_lock; inside the selector lock
        # we check the pending guard, run remote account select, persist the write-ahead pending guard,
        # record the ledger write_ahead claim, spawn worker-start, and confirm binding (or persist pending)
        # before releasing the selector lock.
        select_lock_cm = None
        resolved_oauth_cfg_dir: Optional[pathlib.Path] = None
        if remote_oauth_account_id is not None:
            resolved_oauth_cfg_dir = policy.resolve_config_dir(config_dir)
            try:
                select_lock_cm = _remote_orca_oauth_select_lock(
                    resolved_oauth_cfg_dir,
                    orca_cfg.environment,
                    deadline=submit_deadline,
                    monotonic=mono,
                    sleep=slp,
                )
                select_lock_cm.__enter__()
            except _RemoteOAuthLockTimeout:
                return _reject_unlinking(dispatch, "orca_submit_timeout", spec_file)
            except exec_local.ExecLocalError:
                return _reject_unlinking(dispatch, "remote_oauth_select_lock_failed", spec_file)
        worker_start_entered = False
        oauth_guard_written = False
        oauth_finalized = False
        observed_dispatch_id: Optional[str] = None
        try:
            if remote_oauth_account_id is not None:
                assert select_argv is not None and resolved_oauth_cfg_dir is not None
                if post_lock_err := _gate_and_deadline(final_gate, submit_deadline, mono, "orca_submit_timeout"):
                    return _reject_unlinking(dispatch, post_lock_err, spec_file)
                pending_err = _check_remote_orca_oauth_pending_before_select(
                    resolved_oauth_cfg_dir,
                    orca_cfg,
                    runner=runner,
                    submit_deadline=submit_deadline,
                    monotonic=mono,
                )
                if pending_err is not None:
                    return _reject_unlinking(dispatch, pending_err, spec_file)
                sel_runner = account_select_runner if account_select_runner is not None else runner
                sel_rc, sel_stdout, _sel_stderr, sel_run_err = _spawn_orca_subprocess(
                    select_argv,
                    runner=sel_runner,
                    timeout_s=float(eff_timeout),
                    deadline=submit_deadline,
                    monotonic=mono,
                    require_complete_stderr=False,
                    pre_spawn_gate=final_gate,
                )
                if isinstance(sel_run_err, str) and sel_run_err.startswith("pre_spawn_gate:"):
                    return _reject_unlinking(dispatch, sel_run_err.split(":", 1)[1], spec_file)
                if sel_run_err in ("deadline_exceeded", "timeout"):
                    return _reject_unlinking(dispatch, "orca_submit_timeout", spec_file)
                if sel_run_err is not None or sel_rc != 0:
                    return _reject_unlinking(dispatch, "remote_oauth_account_select_failed", spec_file)
                sel_parse_err = orca_remote.parse_remote_account_select_output(sel_stdout, remote_oauth_account_id)
                if sel_parse_err is not None:
                    return _reject_unlinking(dispatch, sel_parse_err, spec_file)
                if post_select_err := _gate_and_deadline(final_gate, submit_deadline, mono, "orca_submit_timeout"):
                    return _reject_unlinking(dispatch, post_select_err, spec_file)
                try:
                    _write_remote_orca_oauth_pending(
                        resolved_oauth_cfg_dir,
                        orca_cfg.environment,
                        dispatch_id=None,
                        account_handle=dispatch.account_handle,
                        reason="remote_oauth_launch_in_progress",
                        recorded_at=ts,
                    )
                    oauth_guard_written = True
                except (OSError, exec_local.ExecLocalError):
                    return _reject_unlinking(dispatch, "remote_oauth_pending_unconfirmed", spec_file)
            _append_write_ahead_claim(ledger, dispatch, placement, ts, orca_cfg.command)
            worker_start_entered = True
            # Spawn builds scrubbed env, then runs final_gate and the deadline check as the last step before Popen.
            rc, stdout, stderr, run_err = _spawn_orca_subprocess(argv, runner=runner, timeout_s=float(eff_timeout), deadline=submit_deadline, monotonic=mono, require_complete_stderr=True, pre_spawn_gate=final_gate)

            def _finalize_oauth(status: str, *, submitted: Optional[bool], dispatch_id: Optional[str], out: str = "") -> None:
                nonlocal oauth_finalized
                if remote_oauth_account_id is not None:
                    assert resolved_oauth_cfg_dir is not None
                    oauth_finalized = True
                    _finalize_remote_orca_oauth_codex_launch(
                        resolved_oauth_cfg_dir,
                        orca_cfg,
                        runner=runner,
                        status=status,
                        submitted=submitted,
                        dispatch_id=dispatch_id,
                        stdout=out,
                        account_handle=dispatch.account_handle,
                        recorded_at=ts,
                        submit_deadline=submit_deadline,
                        monotonic=mono,
                        sleep=slp,
                    )

            def _gate_reject(reason, *, exit_code=None, oauth_status="rejected"):
                _finalize_oauth(oauth_status, submitted=False, dispatch_id=None)
                extra = {} if exit_code is None else {"exit_code": exit_code}
                _append_terminal_rows(ledger, [_before_submit_receipt(dispatch, placement, ts, reason, **extra)])
                return _done(dispatch, "rejected", reason, spec_file=spec_file, submit_point=orca_remote.SUBMIT_POINT, **extra)

            if isinstance(run_err, str) and run_err.startswith("pre_spawn_gate:"):
                return _gate_reject(run_err.split(":", 1)[1], oauth_status="before_submit_point")
            if run_err == "deadline_exceeded":
                return _gate_reject("orca_submit_timeout", oauth_status="before_submit_point")
            verdict = orca_remote.classify_submit_outcome(rc, stdout, stderr, run_err)
            if verdict.dispatch_id and orca_remote.is_valid_dispatch_id(verdict.dispatch_id):
                observed_dispatch_id = verdict.dispatch_id
            if verdict.outcome == "rejected":
                return _gate_reject(verdict.reason or "orca_submit_rejected", exit_code=rc, oauth_status="rejected")
            if verdict.outcome == "submitted" and verdict.dispatch_id:
                sub = _append_submit(ledger, dispatch, placement, ts, sample_ref=verdict.dispatch_id, branch=expected_branch, binding=binding, before_load=before_load)
                _finalize_oauth("submitted", submitted=True, dispatch_id=verdict.dispatch_id, out=stdout)
                return _done(sub, "submitted", dispatch_id=verdict.dispatch_id, spec_file=spec_file, submit_point=orca_remote.SUBMIT_POINT, exit_code=0)
            # Terminal failure: record dispatch_id (if seen) and Orca environment, never resubmit, release the slot.
            unk_ledger_reason, fail_rc = f"orca_submit_unknown:env={orca_cfg.environment}", (rc if (isinstance(rc, int) and rc != 0) else 1)
            failed_disp = dataclasses.replace(dispatch, branch=expected_branch)
            _append_terminal_rows(ledger, _failed_terminal_rows(failed_disp, placement, ts, unk_ledger_reason, sample_ref=verdict.dispatch_id, branch=expected_branch, exit_code=fail_rc, before_submit=True))
            _finalize_oauth("unknown_submitted", submitted=None, dispatch_id=verdict.dispatch_id, out=stdout)
            return _done(failed_disp, "failed", "orca_submit_unknown", dispatch_id=verdict.dispatch_id, spec_file=spec_file, submit_point=orca_remote.SUBMIT_POINT, exit_code=rc)
        except BaseException:
            if remote_oauth_account_id is not None and oauth_guard_written and not oauth_finalized:
                assert resolved_oauth_cfg_dir is not None
                if not worker_start_entered:
                    try:
                        _clear_remote_orca_oauth_pending(resolved_oauth_cfg_dir, orca_cfg.environment)
                    except (OSError, exec_local.ExecLocalError):
                        pass
                else:
                    try:
                        _write_remote_orca_oauth_pending(
                            resolved_oauth_cfg_dir,
                            orca_cfg.environment,
                            dispatch_id=observed_dispatch_id,
                            account_handle=dispatch.account_handle,
                            reason="remote_oauth_binding_unconfirmed",
                            recorded_at=ts,
                        )
                    except (OSError, exec_local.ExecLocalError):
                        pass
            raise
        finally:
            if select_lock_cm is not None:
                select_lock_cm.__exit__(None, None, None)


VM_FREE_PLACEMENT = "vm_free"
VM_WRITER_SUBMIT_POINT = "vm_writer_lease_acquired"
_VM_WRITER_TIMEOUT_REASON = "vm_submit_timeout"
# VMWriterResult statuses reached before any VM was leased; the provider text that comes with them is
# sanitized before it reaches the ledger.
_VM_WRITER_STATUS_REASONS = MappingProxyType({
    "denied": "vm_acquire_denied", "cooling_down": "vm_acquire_cooling_down", "unknown": "vm_acquire_unconfirmed",
    "breaker_open": "vm_plane_breaker_open", "breaker_tripped": "vm_plane_breaker_open", "refused": "vm_unsuitable",
    "timeout": "vm_writer_timeout", "terminated": "vm_writer_terminated", "failed": "vm_writer_failed",
    "rejected": "vm_writer_rejected", "reviewed": "vm_writer_failed",
})
_VM_WRITER_UNCERTAIN_STATUSES = frozenset({"breaker_tripped", "terminated"})


def _uses_vm_free_writer(dispatch: exec_local.DispatchRecord, placement: Optional[str]) -> bool:
    return placement == VM_FREE_PLACEMENT and dispatch.node_type == "implement"


class _VMWriterRunLease(vm_adapter.VMLeaseAdapter):
    """Track create and release outcomes across the writer's lease lifecycle.

    An acquire that answered rc 5 comes back as breaker_tripped without a lease
    although the VM may exist."""

    acquire_started = False
    last_acquire: Optional[vm_adapter.LeaseResult] = None
    last_release: Optional[vm_adapter.LeaseResult] = None

    def acquire(self, args=(), **kwargs):
        self.acquire_started, self.last_acquire = True, None
        res = super().acquire(args, **kwargs)
        self.last_acquire = res
        return res

    def release(self, lease, args=(), **kwargs):
        self.last_release = None
        res = super().release(lease, args, **kwargs)
        self.last_release = res
        return res

    def vm_state(self, res: vm_adapter.VMWriterResult) -> Tuple[bool, bool]:
        """(leased, uncertain): uncertain when an acquire did not answer clearly or a leased VM's release is unconfirmed.

        breaker_tripped (acquire or run exit 5) and terminated (SIGTERM mid-call) without a contract
        lease and without a confirmed release are uncertain whatever the acquire body said: exit 5
        is the provider's ambiguous-create answer, so the VM may exist."""
        acq = self.last_acquire
        leased = res.contract_lease is not None or (acq is not None and acq.status == "leased")
        released = res.released or (self.last_release is not None and self.last_release.status == "released")
        if leased:
            return True, not released
        if res.status in _VM_WRITER_UNCERTAIN_STATUSES and not released:
            return False, True
        return False, self.acquire_started and (acq is None or acq.status == "unknown")


def _vm_writer_components(config_dir, repo_path: str, state_dir: str):
    """Lease adapter, plane breaker and writer adapter for the vm_free writer lane."""
    lease = _VMWriterRunLease(config_dir=config_dir, env=dict(os.environ, PROVIDER_REPO=repo_path), env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST)
    lease._validated_entry()
    breaker = vm_adapter.VMPlaneBreaker(state_base=state_dir)
    return lease, breaker, vm_adapter.VMWriterAdapter(lease_adapter=lease, breaker=breaker)


def _vm_provider_text(*values: Any) -> str:
    """Provider reason/error text through the existing vm_accept sanitizer (one bounded, redacted line)."""
    from .dispatch import _vm_accept_error
    texts = [v for v in values if isinstance(v, str) and v.strip()]
    return _vm_accept_error({"reason": texts[0] if texts else None, "error": texts[1] if len(texts) > 1 else None})


def _vm_ledger_reason(code: str, detail: str) -> str:
    from .dispatch import _vm_receipt_reason
    return _vm_receipt_reason(code, detail)


def _ensure_vm_pinned_base(lcfg, repo_path: str, push_url: str, base_sha: str, *, state_dir: str, git_runner, timeout_s: float) -> bool:
    """Make the pinned base commit readable in the checkout the tarball builder reads.

    A base that is already a local commit is used as is. Otherwise the exact commit is fetched from
    the configured push URL into repo_path's object store: no refs or FETCH_HEAD are written, hooks
    are off, objects are fsck-checked and push credentials stay scoped to a scratch HOME."""
    from . import cursor_cloud
    if not (orca_probe.is_valid_base_sha(base_sha) and base_sha.strip("0")):
        return False
    fn, git = cursor_cloud._wrap_git_runner(git_runner), lcfg.git_cmd
    parent = os.path.join(state_dir, "vm_fetch_scratch")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    repo_roots = tuple(lcfg.repos.values())
    with tempfile.TemporaryDirectory(prefix="base-", dir=parent) as tmp:
        scratch = os.path.realpath(tmp)
        home = os.path.join(scratch, "home")
        os.mkdir(home, 0o700)
        if cursor_cloud._in_repo(scratch, repo_roots):
            return False
        env = cursor_cloud._git_env(home, scratch)
        ok = lambda pair: not pair[1] and pair[0] is not None and pair[0].returncode == 0
        has_commit = lambda: ok(accept._invoke_runner(fn, [git, "-C", repo_path, "-c", f"core.hooksPath={os.devnull}", "cat-file", "-e", f"{base_sha}^{{commit}}"], cwd=home, env=env, timeout=timeout_s))
        if has_commit():
            return True
        cred_args, fetch_env, cred_err = cursor_cloud._remote_git_opts(push_url, lcfg.push_credential, home, scratch, (*repo_roots, scratch))
        if cred_err:
            return False
        fetched = accept._invoke_runner(fn, [git, "-C", repo_path, "-c", f"core.hooksPath={os.devnull}", "-c", "protocol.ext.allow=never", "-c", "transfer.fsckObjects=true", *cred_args, "fetch", "--no-tags", "--no-write-fetch-head", "--", push_url, base_sha], cwd=home, env=fetch_env, timeout=timeout_s)
        return ok(fetched) and has_commit()


def _derived_vm_writer_data_level(
    dispatch: exec_local.DispatchRecord,
    handover: Optional[Mapping[str, Any]],
    node: Optional[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    *,
    config_dir: Any = None,
    state_dir: Optional[str] = None,
) -> Any:
    """Derive the effective data_level for vm_free writer_task from handover/node/events and current policy."""
    from . import cli

    levels: List[str] = []
    if isinstance(handover, Mapping):
        if "graph" in handover:
            try:
                lv = cli._effective_handover_data_level(cli._handover_record(handover, state_dir), handover)
            except (OSError, ValueError, KeyError, TypeError, cli.GraphError):
                return None
            if type(lv) is not str or lv not in policy.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
        elif "data_level" in handover:
            lv = handover["data_level"]
            if type(lv) is not str or lv not in policy.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
    if isinstance(node, Mapping):
        if "data_level" in node:
            lv = node["data_level"]
            if type(lv) is not str or lv not in policy.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
        if (nd := cli._data_restriction_level(node.get("data"))) is not None:
            levels.append(nd)
    nids = {x for x in (dispatch.node_id, handover.get("node") if isinstance(handover, Mapping) else None) if x}
    for ev in events:
        if ev.get("type") in ("handover", "graph_accepted") and ev.get("node") in nids and "data_level" in ev:
            lv = ev["data_level"]
            if type(lv) is not str or lv not in policy.VALID_DATA_LEVELS:
                return lv
            levels.append(lv)
    merged, _, _ = policy.load_repo_policy_checked(config_dir=config_dir)
    if merged is None:
        return policy._stricter_data_level(*levels) if any(lv in ("local_only", "phi") for lv in levels) else None
    pdec = policy.classify_repo_policy(dispatch.target_repo_key, merged)
    if pdec.policy_level in policy.VALID_DATA_LEVELS:
        levels.append(pdec.policy_level)
    else:
        return policy._stricter_data_level(*levels) if any(lv in ("local_only", "phi") for lv in levels) else None
    return policy._stricter_data_level(*levels)


def _execute_vm_free_writer(dispatch: exec_local.DispatchRecord, *, placement: str, ledger: _ledger.Ledger, handover=None, node=None, purpose=None, config_dir=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, pre_submit_check=None, monotonic: Optional[Callable[[], float]] = None) -> exec_local.ExecutionResult:
    """vm_free implement writer: the orca-remote lane steps, with a leased free VM as the worker."""
    from . import vm_writer_cmd
    if (lm := _launch_model_err(dispatch, config_dir)):
        return _done(dispatch, "rejected", lm)
    eff_timeout = vm_adapter.VM_WRITER_DEFAULT_DEADLINE_S if timeout_s is None else timeout_s
    eff_purpose = purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}")
    with ledger.exclusive_lock():
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        events = [] if block == "ledger_unreadable" else ledger.read_events()
        eff_base = (node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or dispatch.base_sha
        policy_err, initial_policy_snap = _remote_placement_policy_error(dispatch, placement, handover, node, config_dir)
        err = _remote_pre_gate(dispatch, placement=placement, block=block, handover=handover, node=node, events=events, eff_timeout=eff_timeout, eff_base=eff_base, eff_purpose=eff_purpose, policy_err=policy_err, before_files=None, terminal_reason="vm_submit_unknown", pre_submit_check=pre_submit_check)
        if err:
            return _done(dispatch, "rejected", err, slot_kept=(err == block and block != "ledger_unreadable"))
        # Validation before any write: push URL, branch, VM task id, verify commands, local repo, VM entry.
        try:
            lcfg = exec_local.load_local_exec_config(config_dir=config_dir)
        except exec_local.ExecLocalError as exc:
            return _done(dispatch, "rejected", exc.code)
        push_url = lcfg.repo_push_urls.get(dispatch.target_repo_key)
        if push_url is None:
            return _done(dispatch, "rejected", "missing_push_url")
        branch_out = f"workro/{_cloud_task(dispatch.task_id, dispatch.attempt_id)}"
        if bad := (vm_adapter._validate_push_url(push_url) or vm_adapter._validate_branch_out(branch_out)):
            return _done(dispatch, "rejected", bad)
        try:
            vm_task_id = vm_adapter.build_vm_task_id(dispatch.task_id, attempt=dispatch.attempt_id, fence=dispatch.fence or 1)
        except ValueError:
            return _done(dispatch, "rejected", "invalid_task_id")
        # The same source and order as the prompt header (_compose_remote_prompt), so they cannot diverge.
        verify = _remote_verify_commands(handover, node)
        if not verify:
            return _done(dispatch, "rejected", "missing_verify_commands")
        if not vm_adapter.valid_vm_verify_commands(verify) or any(exec_local._contains_secret_shape(cmd) for cmd in verify):
            return _done(dispatch, "rejected", "invalid_verify_commands")
        try:
            suite_cmd = vm_writer_cmd.build_vm_writer_suite_cmd(verify)
        except ValueError:
            return _done(dispatch, "rejected", "invalid_verify_commands")
        writer_task = {
            "type": "implement",
            "repo": dispatch.target_repo_key,
            "verify_commands": list(verify),
            "data_level": _derived_vm_writer_data_level(
                dispatch, handover, node, events, config_dir=config_dir, state_dir=ledger.state_dir,
            ),
        }
        suitability = vm_adapter.check_vm_suitability(writer_task, config_dir=config_dir)
        if not suitability.suitable:
            return _done(dispatch, "rejected", suitability.reason or "vm_unsuitable")
        repo_path = lcfg.repos.get(dispatch.target_repo_key)
        if not isinstance(repo_path, str) or not os.path.isabs(repo_path) or not os.path.isdir(repo_path):
            return _done(dispatch, "rejected", "missing_repo")
        try:
            state_dir = _ledger.resolve_state_dir(ledger.state_dir)
            lease, breaker, writer = _vm_writer_components(config_dir, repo_path, state_dir)
        except _ledger.LedgerError:
            return _done(dispatch, "rejected", "state_dir_inside_git_work_tree")
        except (ValueError, OSError):
            return _done(dispatch, "rejected", "vm_entry_failed")
        expected_launch_group: Optional[str] = None
        if exec_local._is_deepseek_dispatch(model=dispatch.model, family=dispatch.family, lane=dispatch.lane):
            try:
                lanes_map = exec_local.load_lanes_config(config_dir=config_dir)
            except exec_local.ExecLocalError as exc:
                return _done(dispatch, "rejected", exc.code)
            lane_entry = lanes_map.get(dispatch.lane)
            if (
                lane_entry is None
                or lane_entry.key != "gateway"
                or lane_entry.account_lane != "deepseek"
                or lane_entry.agent != dispatch.agent
                or lane_entry.placement != placement
                or not exec_local.is_group_launch_model(lane_entry.launch_model)
                or not exec_local.group_launch_model_matches(dispatch.launch_model, lane_entry.launch_model)
            ):
                return _done(dispatch, "rejected", "invalid_launch_model")
            expected_launch_group = lane_entry.launch_model
        try:
            writer_config = vm_writer_cmd.load_vm_writer_config(
                lease.config_dir,
                repo_path,
                expected_model=dispatch.model,
                expected_family=dispatch.family,
                require_expected=True,
                launch_model=dispatch.launch_model,
                expected_launch_group=expected_launch_group,
            )
        except ValueError as exc:
            return _done(dispatch, "rejected", str(exc))
        assert initial_policy_snap is not None
        final_gate = _safe_final_gate(lambda: _recheck_remote_egress_policy(dispatch, handover=handover, node=node, ledger=ledger, config_dir=config_dir, repo_policy_snap=initial_policy_snap, placement=placement))
        mono = monotonic or time.monotonic
        submit_deadline = mono() + float(eff_timeout)
        dispatch, eff_base, remote_digest, rules_fail = _resolve_remote_base_and_rules(dispatch, events, eff_base, ledger=ledger, config_dir=config_dir, git_runner=git_runner, eff_timeout=float(eff_timeout), submit_deadline=submit_deadline, mono=mono, timeout_reason=_VM_WRITER_TIMEOUT_REASON)
        if rules_fail:
            return _done(dispatch, "rejected", rules_fail)
        if post_fetch_err := _gate_and_deadline(final_gate, submit_deadline, mono, _VM_WRITER_TIMEOUT_REASON):
            return _done(dispatch, "rejected", post_fetch_err)
        dispatch = dataclasses.replace(dispatch, rules_digest=remote_digest)
        if not (orca_probe.is_valid_base_sha(eff_base) and eff_base.strip("0")):
            return _done(dispatch, "rejected", "invalid_base_sha")
        try:
            breaker_ok = breaker.check(vm_adapter.VM_PLANE, now=int(_resolve_clock_ts(now, clock)), dry_run=True).allow_routing
        except (ValueError, OSError):
            breaker_ok = False
        if not breaker_ok:
            return _done(dispatch, "rejected", "vm_plane_breaker_open")
        try:
            ts = _resolve_clock_ts(now, clock)
            prompt = _compose_remote_prompt(dispatch, handover, node, events, float(eff_timeout), now=ts, verify_commands=verify)
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
            return _done(dispatch, "rejected", _spec_setup_reason(exc))
        spec_file, spec_err = _write_remote_spec(ledger, dispatch, prompt)
        if spec_err or spec_file is None:
            return _done(dispatch, "rejected", spec_err or "spec_setup_failed")
        tarball: Optional[str] = None
        try:
            tarball = exec_local._attempt_subpath(state_dir, "vm_tarballs", dispatch, f"attempt-{dispatch.attempt_id}.tar.gz")
            os.makedirs(os.path.dirname(tarball), mode=0o700, exist_ok=True)
            # A pinned (rework) base that exists only on the remote is fetched into the checkout the builder reads.
            built = (not os.path.lexists(tarball)) and _ensure_vm_pinned_base(lcfg, repo_path, push_url, eff_base, state_dir=state_dir, git_runner=git_runner, timeout_s=min(float(eff_timeout), float(accept.DEFAULT_CMD_TIMEOUT_S))) and vm_writer_cmd.build_vm_writer_tarball(repo_path, eff_base, tarball, timeout_s=min(float(eff_timeout), vm_writer_cmd.DEFAULT_TARBALL_TIMEOUT_S))
        except (exec_local.ExecLocalError, OSError, ValueError):
            built = False
        if not built:
            # The builder never leaves a partial tarball, and a pre-existing one is not this call's to remove.
            return _reject_unlinking(dispatch, "vm_missing_pinned_base", spec_file)
        before_load = load_telemetry.sample_local_load()
        if pre_claim_err := _gate_and_deadline(final_gate, submit_deadline, mono, _VM_WRITER_TIMEOUT_REASON):
            return _reject_unlinking(dispatch, pre_claim_err, spec_file, tarball)
        try:
            _append_write_ahead_claim(ledger, dispatch, placement, ts, lease.entry)
        except (_ledger.LedgerError, OSError):
            # No VM call is made. A claim that landed before the error is closed durably so a retry of
            # this attempt is not blocked by its own write-ahead claim; if that cannot be recorded
            # either, the slot is reported as kept.
            claim_state = _rows_landed_state(ledger, [_write_ahead_claim_row(dispatch, placement, ts, lease.entry)])
            if claim_state is not False:
                try:
                    _append_terminal_rows(ledger, [_before_submit_receipt(dispatch, placement, ts, "ledger_write_failed")])
                except (_ledger.LedgerError, OSError):
                    _unlink_quiet(spec_file, tarball)
                    return _done(dispatch, "rejected", "ledger_write_failed", slot_kept=True)
            return _reject_unlinking(dispatch, "ledger_write_failed", spec_file, tarball)

    # Release ledger.exclusive_lock() before invoking writer.execute() so concurrent readers/writers
    # on this run's ledger are never blocked during VM acquire, execution, or release.
    submit_kw = dict(sample_ref=vm_task_id, branch=branch_out, binding=f"vm_writer:{VM_FREE_PLACEMENT}", before_load=before_load)
    # submitted: True (submit row durable), False (not written) or None (written state unknown).
    state: Dict[str, Any] = {"submitted": False, "sub": dispatch, "ledger_error": None, "ledger_fault": False}

    def on_submit() -> Optional[str]:
        # The last gate before the VM runs: engine recheck, then the shared final policy gate.
        try:
            with ledger.exclusive_lock():
                if pre_submit_check is not None and (gate_err := pre_submit_check()):
                    return gate_err
                if gate_err := _gate_and_deadline(final_gate, submit_deadline, mono, _VM_WRITER_TIMEOUT_REASON):
                    state["ledger_fault"] = gate_err == _FINAL_GATE_IO_REASON
                    return gate_err
                try:
                    state["sub"] = _append_submit(ledger, dispatch, placement, ts, **submit_kw)
                except (_ledger.LedgerError, OSError):
                    # Never run the VM on a ledger that just failed. A submit row that landed before the
                    # error is settled against the VM release like any other submitted attempt.
                    state["ledger_error"], state["ledger_fault"] = "ledger_write_failed", True
                    sub, row = _submit_row(dispatch, placement, ts, **submit_kw)
                    landed = _rows_landed_state(ledger, [row])
                    state["sub"], state["submitted"] = (sub if landed is not False else dispatch), landed
                    return "ledger_write_failed"
                state["submitted"] = True
                return None
        except (_ledger.LedgerError, OSError):
            state["ledger_fault"] = True
            return _FINAL_GATE_IO_REASON

    started = _resolve_clock_ts(now, clock)
    attempt = vm_adapter.Attempt(lane_id=dispatch.lane, task_id=dispatch.task_id, attempt=dispatch.attempt_id, base_sha=eff_base, deadline=started + float(eff_timeout), started_at=started)
    try:
        res = writer.execute(
            attempt, task=writer_task, branch_out=branch_out, base_repo=repo_path, push_url=push_url,
            fence=dispatch.fence or 1, writer_spec=spec_file, image=writer_config.image,
            extra_run_args=["--tarball", tarball, "--suite-cmd", suite_cmd],
            owned_files=list(dispatch.owned_files), now_fn=lambda: _resolve_clock_ts(now, clock), git_cmd=lcfg.git_cmd,
            on_submit=on_submit, push_credential=lcfg.push_credential, credential_repo_roots=tuple(lcfg.repos.values()),
            expected_model=dispatch.model, expected_family=dispatch.family, require_identity=True,
            launch_model=dispatch.launch_model,
        )
    except (OSError, ValueError):
        # The adapter's own cleanup ran; the lease adapter's recorded acquire/release outcomes decide the slot.
        res = vm_adapter.VMWriterResult(status="failed", reason="vm_entry_failed", vm_task_id=vm_task_id)
    finally:
        _unlink_quiet(tarball)
    if res.status == "succeeded":
        id_ok, id_reason, canon_model, canon_family = vm_writer_cmd.verify_vm_writer_identity(
            expected_model=dispatch.model,
            expected_family=dispatch.family,
            actual_model=res.actual_model,
            actual_family=res.actual_family,
        )
        if not id_ok or not canon_model or not canon_family:
            res = dataclasses.replace(
                res,
                status="failed",
                reason=id_reason or vm_writer_cmd.VM_WRITER_IDENTITY_MISSING,
                receipt=None,
                delivery=None,
                actual_model=canon_model,
                actual_family=canon_family,
            )
        else:
            res = dataclasses.replace(res, actual_model=canon_model, actual_family=canon_family)
    if (lease.last_acquire is not None
            and lease.last_acquire.status == "leased"
            and not lease.last_acquire._consumed):
        try:
            rel = lease.release(lease.last_acquire, timeout=writer.cleanup_timeout_s)
            if rel.status == "released":
                res = dataclasses.replace(res, released=True)
        except (OSError, ValueError):
            pass
    elif (lease.last_acquire is None and lease.last_release is None
          and not res.released and res.contract_lease is not None
          and vm_adapter._clean_token(res.contract_lease.holder)):
        try:
            rel = lease.release(
                vm_adapter.LeaseResult("leased", handle=res.contract_lease.holder),
                timeout=writer.cleanup_timeout_s,
            )
            if rel.status == "released":
                res = dataclasses.replace(res, released=True)
        except (OSError, ValueError):
            pass
    try:
        with ledger.exclusive_lock():
            if state["submitted"] is None:
                # The submit append raised and the ledger could not be read back then: read it again now.
                state["submitted"] = _rows_landed_state(ledger, [_submit_row(dispatch, placement, ts, **submit_kw)[1]])
            return _record_vm_writer_outcome(res, lease=lease, dispatch=dispatch, sub=state["sub"], submitted=state["submitted"], ledger_error=state["ledger_error"], ledger_fault=state["ledger_fault"], ledger=ledger, placement=placement, ts=ts, vm_task_id=vm_task_id, branch_out=branch_out, spec_file=spec_file)
    except (_ledger.LedgerError, OSError):
        _, vm_uncertain = lease.vm_state(res)
        if state["submitted"] is None:
            vm_uncertain = True
        rec = state["sub"] if state["submitted"] is not False else dispatch
        held = state["submitted"] or vm_uncertain
        return _done(rec, "unknown_submitted" if held else "before_submit_point", "ledger_write_failed", dispatch_id=vm_task_id if held else None, spec_file=spec_file, submit_point=VM_WRITER_SUBMIT_POINT)


def _record_vm_writer_outcome(res, *, lease: _VMWriterRunLease, dispatch, sub, submitted: Optional[bool], ledger_error: Optional[str], ledger: _ledger.Ledger, placement: str, ts: float, vm_task_id: str, branch_out: str, spec_file: str, ledger_fault: bool = False) -> exec_local.ExecutionResult:
    """Receipt rows for a VM writer run through the shared terminal writer; provider text is sanitized first.

    submitted is None when a submit append raised and whether its row landed is still unknown: the
    slot is then held like an uncertain VM."""
    from . import vm_writer_cmd

    leased, vm_uncertain = lease.vm_state(res)
    if submitted is None:
        vm_uncertain = True
    identity_reasons = (
        vm_writer_cmd.VM_WRITER_IDENTITY_MISSING,
        vm_writer_cmd.VM_WRITER_IDENTITY_MISMATCH,
    )
    code = (
        res.reason
        if res.reason in {vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON, "vm_writer_key_hit_rotate_key",
                          "vm_writer_config_invalid", "vm_writer_image_invalid",
                          "vm_writer_key_invalid", "vm_writer_key_has_slash",
                          "vm_writer_model_not_allowed", "vm_writer_cli_unverified",
                          "vm_writer_key_write_failed", "vm_writer_scan_unconfirmed",
                          *identity_reasons}
        else _VM_WRITER_STATUS_REASONS.get(res.status, "vm_writer_failed")
    )
    detail = _vm_provider_text(res.reason, res.detail)
    common = dict(spec_file=spec_file, submit_point=VM_WRITER_SUBMIT_POINT)
    rec = sub if submitted is not False else dispatch
    try:
        if vm_uncertain:
            # The VM may still exist: keep the slot until an operator confirms.
            uncertain = "vm_release_unconfirmed" if leased else "vm_acquire_unconfirmed"
            _append_terminal_rows(ledger, [_unknown_submitted_row(rec, placement, ts, _vm_ledger_reason(uncertain, detail), sample_ref=vm_task_id)])
            return _done(rec, "unknown_submitted", uncertain, dispatch_id=vm_task_id, **common)
        if submitted and ledger_error:
            # The submit row landed but its append raised; the VM never ran and its release is confirmed.
            _append_terminal_rows(ledger, _failed_terminal_rows(sub, placement, ts, ledger_error, sample_ref=vm_task_id, branch=branch_out, exit_code=1, worker_release_reason="vm_released"))
            return _done(sub, "failed", ledger_error, dispatch_id=vm_task_id, exit_code=1, submitted=True, **common)
        if not submitted:
            if res.status == "rejected" and leased:
                # Refused by on_submit (engine recheck, final policy gate, deadline or ledger write).
                reason = ledger_error or res.reason or code
                rows = [_before_submit_receipt(dispatch, placement, ts, reason)]
                if ledger_fault:
                    # A ledger fault between acquire and submit: the confirmed VM release is recorded too.
                    rows.append(_worker_release_row(dispatch, placement, ts, sample_ref=vm_task_id, reason="vm_released"))
                _append_terminal_rows(ledger, rows)
                return _done(dispatch, "rejected", reason, **common)
            if res.status == "failed" and code in identity_reasons:
                _append_terminal_rows(
                    ledger,
                    _failed_terminal_rows(
                        dispatch, placement, ts, _vm_ledger_reason(code, detail),
                        sample_ref=vm_task_id, branch=branch_out, exit_code=1,
                        before_submit=True,
                        worker_release_reason=("vm_released" if res.released else None),
                    ),
                )
                return _done(dispatch, "failed", code, dispatch_id=vm_task_id, exit_code=1, **common)
            _append_terminal_rows(ledger, [_before_submit_receipt(dispatch, placement, ts, _vm_ledger_reason(code, detail))])
            return _done(dispatch, "before_submit_point", code, **common)
        delivery = res.delivery
        if res.status == "succeeded" and delivery is not None and delivery.ok and delivery.sha:
            if not (isinstance(res.actual_model, str) and res.actual_model
                    and isinstance(res.actual_family, str) and res.actual_family):
                code = vm_writer_cmd.VM_WRITER_IDENTITY_MISSING
                detail = _vm_provider_text(code, res.detail)
            else:
                _append_terminal_rows(ledger, _completed_terminal_rows(sub, placement, ts, sample_ref=vm_task_id, branch=branch_out, commit=delivery.sha, worker_release_reason="vm_released"))
                receipt_meta = {
                    "actual_model": res.actual_model,
                    "actual_family": res.actual_family,
                    "commit": delivery.sha,
                    "branch": branch_out,
                }
                return _done(sub, "completed", None, dispatch_id=vm_task_id, exit_code=0, receipt=receipt_meta, **common)
        _append_terminal_rows(ledger, _failed_terminal_rows(sub, placement, ts, _vm_ledger_reason(code, detail), sample_ref=vm_task_id, branch=branch_out, exit_code=1, worker_release_reason="vm_released"))
        return _done(sub, "failed", code, dispatch_id=vm_task_id, exit_code=1, **common)
    except (_ledger.LedgerError, OSError):
        # The writer adapter ran its release on every exit path; the ledger cannot record the outcome.
        held = submitted or vm_uncertain
        return _done(rec, "unknown_submitted" if held else "before_submit_point", "ledger_write_failed", dispatch_id=vm_task_id if held else None, **common)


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
    bare_model, model_err = _codex_cloud_bare_model(model, launch_model)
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


def _verify_codex_cloud_worktree_origin(
    worktree: str,
    target_repo_key: str,
    *,
    config_dir: Any,
    git_runner: Any,
    timeout_s: float,
) -> Optional[str]:
    """Confirm `worktree` is a git repo whose `origin` remote matches `target_repo_key`."""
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
    gh_repo = _parse_github_repo_from_url(origin_url)
    if gh_repo is not None:
        return None if gh_repo.lower() == target_repo_key.lower() else "codex_cloud_origin_mismatch"
    push_url = lcfg.repo_push_urls.get(target_repo_key)
    if isinstance(push_url, str) and push_url.strip():
        if origin_url == push_url.strip():
            return None
        origin_local = _normalize_local_git_url(origin_url)
        push_local = _normalize_local_git_url(push_url)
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

    grpc_code, grpc_explicit = _extract_codex_grpc_error(error_parts, stderr, non_json_lines)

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


_CO_AUTHORED_BY_LINE_RE = re.compile(r"^\s*co-authored-by\s*:", re.IGNORECASE)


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
    return _neutral_git_identity_instructions(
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
    return _neutral_git_identity_instructions(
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
    deadline = time.monotonic() + float(timeout_s)
    expected_email_lower = clean_email.lower()

    def bounded_git(argv, *, cwd, env, timeout):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        fn = git_runner or exec_local.default_runner
        return fn(argv, cwd=cwd, env=env, timeout=min(timeout, rem))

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
    if reason := remote_dispatch_exclusion(dispatch.agent, placement):
        return _done(dispatch, "rejected", reason)
    if (lm := _launch_model_err(dispatch, config_dir)):
        return _done(dispatch, "rejected", lm)
    bare_model, model_err = _codex_cloud_bare_model(dispatch.model, dispatch.launch_model)
    if model_err:
        return _done(dispatch, "rejected", model_err)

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
    eff_timeout = (cfg.wait_timeout_s if cfg else DEFAULT_COLLECT_TIMEOUT_S) if timeout_s is None else timeout_s
    if not _valid_wait_timeout(eff_timeout):
        return _done(dispatch, "rejected", "invalid_timeout")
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
    pol_err, _ = _remote_placement_policy_error(dispatch, CODEX_CLOUD_PLACEMENT, handover, node, config_dir, phi_reason=policy.DATA_LEVEL_NO_MODEL_REASON)
    init_pre_err = (
        pol_err
        or _gate_prefix(exec_local.DEFAULT_EXEC_TIMEOUT_S, placement, init_block, handover, node, init_events, dispatch.node_id)
        or ((cfg_err or "invalid_codex_cloud_config") if (cfg_err or not cfg) else None)
        or _gate_files(dispatch, eff_base, eff_purpose)
        or init_block
    )
    if init_pre_err:
        return _done(dispatch, "rejected", init_pre_err, slot_kept=(init_pre_err == init_block and init_block != "ledger_unreadable"))
    assert cfg is not None and cfg.worktree is not None
    codex_home, home_err = resolve_codex_cloud_home(cfg, dispatch)
    if home_err or not codex_home:
        return _done(dispatch, "rejected", home_err or "missing_codex_home")
    origin_err = _verify_codex_cloud_worktree_origin(
        cfg.worktree,
        dispatch.target_repo_key,
        config_dir=config_dir,
        git_runner=git_runner,
        timeout_s=float(eff_timeout),
    )
    if origin_err:
        return _done(dispatch, "rejected", origin_err)

    mono = monotonic or time.monotonic
    submit_deadline = mono() + float(eff_timeout)
    dispatch, eff_base, remote_digest, rules_fail = _resolve_remote_base_and_rules(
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
        return _done(dispatch, "rejected", rules_fail)
    dispatch = dataclasses.replace(dispatch, rules_digest=remote_digest)

    is_review = dispatch.node_type == "review"
    review_tip: Optional[str] = None
    review_writer_branch: Optional[str] = None
    review_diff_sha256: Optional[str] = None
    if is_review:
        writer, w_receipt = exec_local._bound_writer_completed_pair(init_events, ledger.state_dir, dispatch.node_id)
        review_tip = accept._normalize_git_sha(w_receipt.get("commit")) if w_receipt else None
        review_writer_branch, br_err = _resolve_writer_target_branch(writer, w_receipt)
        if br_err == "writer_branch_mismatch":
            return _done(dispatch, "before_submit_point", "writer_branch_mismatch")
        if review_tip is None or not writer or writer.get("repo") != dispatch.target_repo_key or br_err or not review_writer_branch:
            return _done(dispatch, "before_submit_point", "missing_remote_writer_revision")
        if dispatch.tip_sha is not None and accept._normalize_git_sha(dispatch.tip_sha) != review_tip:
            return _done(dispatch, "before_submit_point", "review_tip_mismatch")
        remote_tip, ref_err = _ls_remote_commit(
            dispatch.target_repo_key,
            review_writer_branch,
            config_dir=config_dir,
            git_runner=git_runner,
        )
        if ref_err in ("deadline_exceeded", "ls_remote_failed", "ls_remote_malformed"):
            return _done(dispatch, "before_submit_point", ref_err)
        if ref_err or remote_tip != review_tip:
            return _done(dispatch, "before_submit_point", "remote_writer_revision_unavailable")
        review_diff_sha256, diff_err = _compute_remote_review_diff_sha256(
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
            return _done(dispatch, "before_submit_point", diff_err or "review_diff_compute_failed")
        clean_spec = _agy_review_spec_text(
            dispatch.spec_text,
            local_verdict_paths=_agy_local_verdict_paths(ledger.state_dir, dispatch),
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
        task = _cloud_task(dispatch.task_id, dispatch.attempt_id)
        expected_branch = f"workro/{task}"

    before_load = load_telemetry.sample_local_load()

    # Phase 1: fast local ledger/policy/binding re-verification + atomic write_ahead + submit commit.
    with ledger.exclusive_lock():
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        try:
            events = [] if block == "ledger_unreadable" else ledger.read_events()
        except (_ledger.LedgerError, OSError):
            block, events = "ledger_unreadable", []
        pol_err, _ = _remote_placement_policy_error(dispatch, CODEX_CLOUD_PLACEMENT, handover, node, config_dir, phi_reason=policy.DATA_LEVEL_NO_MODEL_REASON)
        pre_err = (
            pol_err
            or _gate_prefix(exec_local.DEFAULT_EXEC_TIMEOUT_S, placement, block, handover, node, events, dispatch.node_id)
            or _gate_files(dispatch, eff_base, eff_purpose)
            or block
            or (pre_submit_check() if pre_submit_check else None)
        )
        if pre_err:
            return _done(dispatch, "rejected", pre_err, slot_kept=(pre_err == block and block != "ledger_unreadable"))
        if is_review:
            cur_writer, cur_w_receipt = exec_local._bound_writer_completed_pair(events, ledger.state_dir, dispatch.node_id)
            cur_tip = accept._normalize_git_sha(cur_w_receipt.get("commit")) if cur_w_receipt else None
            cur_branch, cur_br_err = _resolve_writer_target_branch(cur_writer, cur_w_receipt)
            if cur_br_err == "writer_branch_mismatch":
                return _done(dispatch, "before_submit_point", "writer_branch_mismatch")
            if cur_tip is None or not cur_writer or cur_writer.get("repo") != dispatch.target_repo_key or cur_br_err or not cur_branch:
                return _done(dispatch, "before_submit_point", "missing_remote_writer_revision")
            if cur_tip != review_tip or cur_branch != review_writer_branch:
                return _done(dispatch, "before_submit_point", "review_tip_mismatch")
        elif dispatch.attempt_id >= 2:
            is_rework_cur, rework_sha_cur, rework_err_cur = _resolve_remote_rework_base(dispatch, events)
            if is_rework_cur and (rework_err_cur or rework_sha_cur != eff_base):
                return _done(dispatch, "rejected", rework_err_cur or "rework_base_moved")

        try:
            ts = _resolve_clock_ts(now, clock)
            base_prompt = _compose_remote_prompt(dispatch, handover, node, events, cfg.wait_timeout_s, now=ts)
            if is_review:
                assert review_writer_branch and review_tip and review_diff_sha256
                prompt = base_prompt + _codex_cloud_review_instructions(
                    dispatch.target_repo_key, review_writer_branch, review_tip, eff_base, review_diff_sha256,
                )
            else:
                prompt = base_prompt + _codex_cloud_implement_instructions(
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
            return _done(dispatch, "rejected", _spec_setup_reason(exc))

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
            return _done(dispatch, "rejected", "secret_in_argv", spec_file=spec_file)

        try:
            argv = build_codex_cloud_argv(
                cfg.codex_bin,
                prompt,
                model=dispatch.model,
                launch_model=dispatch.launch_model,
                env_id=cfg.env_id,
            )
        except ValueError as exc:
            return _done(dispatch, "rejected", str(exc), spec_file=spec_file)

        child_env = build_codex_cloud_env(codex_home)
        did = _codex_cloud_dispatch_id(dispatch, None)
        submit_reason = f"{_CODEX_CLOUD_BINDING_PREFIX}:effort=cloud_default(requested={dispatch.effort})"
        sub = dataclasses.replace(dispatch, branch=expected_branch)
        claim_ev = _event(
            dispatch,
            placement,
            ts,
            "claim",
            state="write_ahead",
            status="write_ahead",
            reason=exec_local._entry_binding_tag(cfg.codex_bin),
        )
        submit_ev = _event(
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
            submit_landed = _rows_landed_state(ledger, [submit_ev])
            if submit_landed is False:
                claim_landed = _rows_landed_state(ledger, [claim_ev])
                if claim_landed is not False:
                    try:
                        _append_terminal_rows(ledger, [_before_submit_receipt(dispatch, placement, ts, "ledger_write_failed")])
                    except (_ledger.LedgerError, OSError):
                        return _done(dispatch, "rejected", "ledger_write_failed", slot_kept=True, spec_file=spec_file)
                return _done(dispatch, "rejected", "ledger_write_failed", spec_file=spec_file)
            if submit_landed is True:
                try:
                    _append_terminal_rows(
                        ledger,
                        _failed_terminal_rows(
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
                    return _done(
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
            return _done(
                sub,
                "unknown_submitted",
                "ledger_write_failed",
                dispatch_id=did,
                spec_file=spec_file,
                submit_point=CODEX_CLOUD_SUBMIT_POINT,
            )

    # Release ledger.exclusive_lock() before running codex exec --cloud and post-run git ls-remote
    # so concurrent readers/writers on this run's ledger are never blocked during cloud execution.
    active_runner = runner or exec_local.default_runner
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
                timeout=float(eff_timeout),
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
            parsed = parse_codex_cloud_jsonl(cmd_res.stdout, cmd_res.stderr)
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
                verdict_raw, v_err = _extract_codex_cloud_review_verdict(
                    parsed.final_message,
                    repo=dispatch.target_repo_key,
                    base=eff_base,
                    tip=review_tip,
                    expected_diff_sha256=review_diff_sha256,
                )
                if v_err or not verdict_raw:
                    phase2_outcome, phase2_reason, phase2_exit_code = "failed", (v_err or "invalid_review_verdict"), 1
                else:
                    cur_tip, tip_err = _ls_remote_commit(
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
                commit_sha, ref_err = _ls_remote_commit(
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
                    id_err = _verify_codex_cloud_commit_identity(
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

    rec_ts = ts if now is not None else time.time()
    try:
        with ledger.exclusive_lock():
            cur_events = ledger.read_events()
            settled = _codex_cloud_settled_outcome(cur_events, sub, did)
            if settled is not None:
                existing_status, existing_reason, existing_rc, existing_receipt, existing_submitted = settled
                return _done(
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
                _append_terminal_rows(
                    ledger,
                    [_unknown_submitted_row(sub, placement, rec_ts, phase2_reason, sample_ref=did, branch=expected_branch)],
                )
                return _done(
                    sub,
                    "unknown_submitted",
                    phase2_reason,
                    dispatch_id=did,
                    spec_file=spec_file,
                    submit_point=CODEX_CLOUD_SUBMIT_POINT,
                )
            if phase2_outcome == "review_ready":
                assert review_tip and phase2_verdict_raw is not None
                report_path, fin_err = _commit_recorded_verdict(ledger, sub, submit_ev, phase2_verdict_raw)
                if fin_err or not report_path:
                    reason_out = fin_err or "review_verdict_write_failed"
                    _append_terminal_rows(
                        ledger,
                        _failed_terminal_rows(
                            sub, placement, rec_ts, reason_out,
                            sample_ref=did, branch=expected_branch, exit_code=1,
                            worker_release_reason="codex_cloud_released",
                        ),
                    )
                    return _done(
                        sub, "failed", reason_out,
                        dispatch_id=did, exit_code=1, submitted=True,
                        spec_file=spec_file, submit_point=CODEX_CLOUD_SUBMIT_POINT,
                    )
                _append_terminal_rows(
                    ledger,
                    [
                        _terminal_receipt_row(
                            sub, placement, rec_ts, "completed", "ok",
                            exit_code=0, sample_ref=did, branch=expected_branch,
                            commit=review_tip, report_path=report_path, local_load_delta=load_delta,
                        ),
                        _worker_release_row(sub, placement, rec_ts, sample_ref=did, reason="codex_cloud_released"),
                    ],
                )
                return _done(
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
                _append_terminal_rows(
                    ledger,
                    [
                        _terminal_receipt_row(
                            sub, placement, rec_ts, "completed", "pushed",
                            exit_code=0, sample_ref=did, branch=expected_branch,
                            commit=phase2_commit, local_load_delta=load_delta,
                        ),
                        _worker_release_row(sub, placement, rec_ts, sample_ref=did, reason="codex_cloud_released"),
                    ],
                )
                return _done(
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
            _append_terminal_rows(
                ledger,
                _failed_terminal_rows(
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
            return _done(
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
        return _done(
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
    term, tid, br = execution.dispatch_id, execution.task_id, execution.branch
    refuse = lambda r: CollectResult("refused", term, tid, br, None, r)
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
        sub_ev, st_err = _submit_state(events, execution)
        if st_err or not isinstance(sub_ev, Mapping):
            return refuse(st_err or "missing_submit")
        if sub_ev.get("agent") != "codex" or sub_ev.get("placement") != CODEX_CLOUD_PLACEMENT:
            return refuse("remote_backend_mismatch")
        if sub_ev.get("node_type") == "review":
            rec_ts = ts if now is not None else time.time()
            reason = "codex_cloud_review_collect_unrecoverable"
            _append_terminal_rows(
                ledger,
                _failed_terminal_rows(
                    execution, eff_placement, rec_ts, reason,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return CollectResult("failed", term, tid, br, 1, reason)
        sub_base_sha = sub_ev.get("sha")
        sub_lane = sub_ev.get("lane") if isinstance(sub_ev.get("lane"), str) else execution.lane
    # Phase 2: run git ls-remote and commit identity verification OUTSIDE ledger.exclusive_lock()
    # so network I/O never blocks other ledger writers.
    commit_sha, ref_err = _ls_remote_commit(
        execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner,
    )
    id_err: Optional[str] = None
    if ref_err is None and commit_sha and commit_sha != sub_base_sha:
        expected_id, id_cfg_err = _resolve_codex_cloud_expected_identity(
            config_dir=config_dir,
            lane=sub_lane,
            repo=execution.target_repo_key,
        )
        if id_cfg_err or expected_id is None:
            id_err = id_cfg_err or "codex_cloud_identity_check_failed"
        else:
            exp_name, exp_email = expected_id
            verify_kw: Dict[str, Any] = {}
            if timeout_s is not None and _valid_wait_timeout(timeout_s):
                verify_kw["timeout_s"] = float(timeout_s)
            id_err = _verify_codex_cloud_commit_identity(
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
        fresh_sub, fresh_err = _submit_state(fresh_events, execution)
        if fresh_err or not isinstance(fresh_sub, Mapping):
            return refuse(fresh_err or "already_settled")
        if fresh_sub.get("agent") != "codex" or fresh_sub.get("placement") != CODEX_CLOUD_PLACEMENT:
            return refuse("remote_backend_mismatch")
        eff_base = fresh_sub.get("sha") if fresh_sub.get("sha") is not None else sub_base_sha
        rec_ts = ts if now is not None else time.time()
        if ref_err in ("ls_remote_failed", "ls_remote_malformed", "deadline_exceeded"):
            reason = f"collect_{ref_err}"
            ledger.append(_unknown_submitted_row(execution, eff_placement, rec_ts, reason, sample_ref=term, branch=br))
            return CollectResult("failed", term, tid, br, None, reason)
        if ref_err == "remote_commit_not_found" or not commit_sha or commit_sha == eff_base:
            reason = "codex_cloud_no_delivery" if ref_err == "remote_commit_not_found" or not commit_sha else "codex_cloud_no_new_commit"
            _append_terminal_rows(
                ledger,
                _failed_terminal_rows(
                    execution, eff_placement, rec_ts, reason,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return CollectResult("failed", term, tid, br, 1, reason)
        if eff_base != sub_base_sha:
            id_err = "codex_cloud_identity_check_failed"
        if id_err == "codex_cloud_non_neutral_commit_identity":
            _append_terminal_rows(
                ledger,
                _failed_terminal_rows(
                    execution, eff_placement, rec_ts, id_err,
                    sample_ref=term, branch=br, exit_code=1,
                    worker_release_reason="codex_cloud_released",
                ),
            )
            return CollectResult("failed", term, tid, br, 1, id_err)
        if id_err is not None:
            ledger.append(_unknown_submitted_row(execution, eff_placement, rec_ts, id_err, sample_ref=term, branch=br))
            return CollectResult("failed", term, tid, br, None, id_err)
        _append_terminal_rows(
            ledger,
            [
                _terminal_receipt_row(
                    execution, eff_placement, rec_ts, "completed", "pushed",
                    exit_code=0, sample_ref=term, branch=br, commit=commit_sha,
                ),
                _worker_release_row(execution, eff_placement, rec_ts, sample_ref=term, reason="codex_cloud_released"),
            ],
        )
        return CollectResult("pushed", term, tid, br, 0, "pushed", commit_sha)


_VM_COLLECT_PLACEMENTS = frozenset({VM_FREE_PLACEMENT, "vm_pro"})
_VM_WRITER_BINDING_PREFIX = "vm_writer:"


def _classify_collect_backend(execution: exec_local.ExecutionResult, placement: Optional[str], sub_ev: Optional[Mapping[str, Any]]) -> Tuple[str, Optional[str]]:
    """Route collection strictly from the submit event's recorded placement/agent; never cross Agy, Orca, VM, and Codex Cloud."""
    if not isinstance(sub_ev, Mapping):
        if _uses_codex_cloud(placement):
            return ("codex_cloud", None)
        if placement in _VM_COLLECT_PLACEMENTS:
            return ("vm_free", None)
        return ("orca", None) if _uses_orca_remote(execution.agent, placement) else ("agy", None)
    sub_pl, sub_agent, bound = sub_ev.get("placement"), sub_ev.get("agent"), sub_ev.get("reason", "")
    if placement is not None and isinstance(sub_pl, str) and placement != sub_pl:
        return "refuse", "remote_placement_mismatch"
    if execution.agent is not None and isinstance(sub_agent, str) and execution.agent != sub_agent:
        return "refuse", "remote_agent_mismatch"
    uses_codex = _uses_codex_cloud(sub_pl)
    codex_b = isinstance(bound, str) and bound.startswith(_CODEX_CLOUD_BINDING_PREFIX)
    if uses_codex or codex_b:
        return ("codex_cloud", None) if (uses_codex and sub_agent == "codex") else ("refuse", "remote_backend_mismatch")
    uses_vm = sub_pl in _VM_COLLECT_PLACEMENTS
    vm_b = isinstance(bound, str) and bound.startswith(_VM_WRITER_BINDING_PREFIX)
    uses = _uses_orca_remote(sub_agent, sub_pl)
    orca_b = isinstance(bound, str) and bound.startswith(orca_remote.ENV_RECORD_PREFIX)
    agy_b = isinstance(bound, str) and (bound.startswith("remote_host_sha256:") or bound == HOST_BINDING_NONE)
    if uses_vm or vm_b:
        if orca_b or agy_b or not uses_vm:
            return ("refuse", "remote_backend_mismatch")
        return ("vm_free", None)
    if orca_b:
        return ("refuse", "remote_backend_mismatch") if not uses else ("orca", None)
    if agy_b:
        return ("refuse", "remote_backend_mismatch") if uses else ("agy", None)
    return ("orca", None) if uses else ("agy", None)


def _release_orca_worker(
    orca_cfg: orca_remote.OrcaRemoteConfig, execution: exec_local.ExecutionResult, dispatch_id: str, *,
    eff_placement: str, ledger: _ledger.Ledger, runner, rec_ts: float, timeout_s: Optional[float] = None,
    deadline: Optional[float] = None, monotonic: Optional[Callable[[], float]] = None, config_dir: Any = None,
    release_claim_reason: Optional[str] = None, receipt: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if orca_cfg is None or not orca_cfg.enabled:
        return {"released": False, "status": "refused", "reason": "remote_a_orca_unconfigured"}
    eff_timeout = float(orca_cfg.timeouts.release_s) if timeout_s is None else float(timeout_s)
    def _release_gate() -> Optional[str]:
        if config_dir is None:
            return None if orca_cfg.enabled else "remote_a_orca_unconfigured"
        cur_orca, cur_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if cur_err or cur_orca is None or not cur_orca.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_orca.environment != orca_cfg.environment else None
    run_err = None

    def spawn(argv, env):
        nonlocal run_err
        rc, _, _, run_err = _spawn_orca_subprocess(
            argv, runner=runner, timeout_s=eff_timeout, deadline=deadline, monotonic=monotonic,
            pre_spawn_gate=_release_gate, env=env,
        )
        return rc

    if dispatch_id != execution.dispatch_id or eff_placement != orca_remote.PLACEMENT:
        rc, refusal = None, "dispatch_not_in_ledger"
    else:
        rc, refusal = orca_remote.run_worker_cleanup(
            orca_cfg, events=ledger.read_events(), graph=execution.task_id, node=execution.node_id,
            attempt=execution.attempt_id, fence=execution.fence, dispatch_id=dispatch_id, verb="worker-release",
            env=exec_local._scrubbed_worker_env(), spawn=spawn,
        )
    if run_err and run_err.startswith("pre_spawn_gate:"):
        refusal = run_err.split(":", 1)[1]
    if refusal:
        record_orca_cleanup_refusal(ledger, execution.node_id, execution.attempt_id, refusal, now=rec_ts)
        return {"released": False, "status": "refused", "reason": refusal}
    if run_err == "deadline_exceeded":
        rc, rel_state, rel_status, rel_reason = None, "release_pending", "release_failed", "orca_worker_release_deadline_exceeded"
    elif run_err is None and rc == 0:
        rel_state, rel_status, rel_reason = "released", "released", None
    else:
        rel_state, rel_status, rel_reason = "release_pending", "release_failed", f"orca_worker_release_{run_err or f'exit_{rc}'}"
    ev = _worker_release_row(execution, eff_placement, rec_ts, sample_ref=dispatch_id, state=rel_state, status=rel_status, reason=rel_reason, exit_code=rc)
    rows = [receipt, ev] if receipt is not None else [ev]
    if release_claim_reason is not None and rel_status == "released":
        rows.append(_attempt_failed_release_row(execution, eff_placement, rec_ts, release_claim_reason, sample_ref=dispatch_id, branch=execution.branch))
    _append_terminal_rows(ledger, rows)
    return ev


def _read_orca_review_verdict(sub, branch, commit, state_dir, config_dir, git_runner, deadline, mono):
    """Read the verdict and rehash the writer diff from an isolated collect clone."""
    from . import cursor_cloud

    try:
        cfg = exec_local.load_local_exec_config(config_dir=config_dir)
        url = cfg.repo_push_urls.get(sub["repo"])
        if not accept._is_valid_push_url(url):
            return None, "missing_push_url"

        def bounded_git(argv, *, cwd, env, timeout):
            remaining = deadline - mono()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, 0)
            fn = git_runner or exec_local.default_runner
            return fn(argv, cwd=cwd, env=env, timeout=min(timeout, remaining))

        tip, filename = sub["commit"], orca_remote.REVIEW_VERDICT_FILE
        obj = f"{commit}:{filename}"
        timeout = float(accept.DEFAULT_CMD_TIMEOUT_S)
        with cursor_cloud._fetched_bare(cfg.git_cmd, url, branch, commit, state_dir, tuple(cfg.repos.values()),
                bounded_git, timeout, push_credential=cfg.push_credential) as (bare, home, scratch, run, err):
            if err:
                return None, "review_fetch_failed" if err == "cursor_fetch_failed" else err

            def git_output(*args):
                result, err = run("-C", bare, *args)
                return result.stdout if not err and result.returncode == 0 else ""

            if git_output("rev-list", "--parents", "-n", "1", commit).split() != [commit, tip]:
                return None, "review_verdict_wrong_parent"
            changes = git_output("diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id", tip, commit)
            rows, err = accept._parse_git_diff_raw_z(changes)
            if err or rows != [("000000", "100644", "A", filename)]:
                return None, "review_verdict_wrong_files"
            size = git_output("cat-file", "-s", obj).strip()
            if not size.isdecimal() or not 0 < int(size) <= cursor_cloud.REVIEW_VERDICT_MAX_BYTES:
                return None, "invalid_review_verdict_size"
            raw, err = cursor_cloud._read_git_blob_bytes(cfg.git_cmd, bare, obj, home, scratch, bounded_git, timeout)
            if err or raw is None:
                return None, "invalid_review_verdict" if err == "invalid_utf8" else "review_fetch_failed"
            if len(raw) != int(size):
                return None, "invalid_review_verdict_size"
            doc, _ = accept._loads_json_strict(raw.decode("utf-8"))
            verdict, v_err_code, _ = accept._validate_strict_verdict(doc, expected_binding=(sub["repo"], sub["sha"], tip))
            if verdict is None:
                if v_err_code == "invalid_binding":
                    return None, "review_verdict_incomplete"
                return None, "invalid_review_verdict"
            if verdict["repo"] != sub["repo"] or (verdict["base"], verdict["tip"]) != (sub["sha"], tip):
                return None, "review_verdict_incomplete"
            digest, _, err = accept.compute_diff_sha256(bare, sub["sha"], tip, runner=lambda argv, **_: run(*argv[1:])[0])
            if err or digest != verdict["diff_sha256"] or sub.get("diff_sha256", digest) != digest:
                return None, "review_diff_hash_mismatch"
            return raw, None
    except (OSError, ValueError, exec_local.ExecLocalError):
        return None, "invalid_review_verdict"


def _record_remote_gateway_usage(
    ledger: _ledger.Ledger,
    execution: Optional[exec_local.ExecutionResult],
    sub_ev: Optional[Mapping[str, Any]],
    rec_ts: Any,
    *,
    config_dir: Any = None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
    query_ts: Optional[float] = None,
) -> None:
    submit = sub_ev or {}
    gateway_usage.record_seat_usage(
        ledger,
        node_id=execution.node_id if execution else submit.get("node"),
        attempt=execution.attempt_id if execution else submit.get("attempt"),
        fence=execution.fence if execution else submit.get("fence"),
        agent=(execution.agent if execution else None) or submit.get("agent"),
        lane=submit.get("lane") or (execution.lane if execution else None),
        model=submit.get("model") or (execution.model if execution else None),
        launch_model=submit.get("launch_model") or (execution.launch_model if execution else None),
        submit_ts=submit.get("timestamp"),
        receipt_ts=rec_ts,
        query_ts=query_ts,
        config_dir=config_dir,
        runner=gateway_runner,
    )


# During a collection a failed worker-show is a missing observation, not an answer: this long in a row ends it.
MAX_MISSING_POLL_S = 120.0
_NO_DISPATCH_CODES = frozenset({"dispatch_not_found", "worker_not_found", "unknown_dispatch"})
_MESSAGE_DISPATCH_ID = r"[\"'`]?ctx_[a-z0-9]{1,64}[\"'`]?"
_NO_DISPATCH_TEXT_RE = re.compile(
    r"(?:(?:no such|unknown) dispatch(?: id)?"
    rf"|dispatch(?: context)?(?: id)?(?::? {_MESSAGE_DISPATCH_ID})? (?:was )?(?:not found|does not exist))"
    rf"(?::? {_MESSAGE_DISPATCH_ID})?[.!]?",
    re.IGNORECASE,
)


_DEAD_REVIEW_STATES = frozenset({"errored", "dead", "stopped", "failed", "cancelled", "canceled"})
_DEAD_WRITER_STATES = _DEAD_REVIEW_STATES | {"exited"}
_WRITER_DEAD_POLLS = 2  # A writer session that is just being restarted is not dead: one such answer does not count.


def _is_missing_poll(rc: Optional[int], run_err: Optional[str], stdout: str, poll: orca_remote.WorkerPollResult) -> bool:
    """True when a worker-show call told nothing about the dispatch; another dispatch or "no such dispatch" is an answer."""
    if run_err is not None or rc is None:
        return True
    if poll.dispatch_id is not None:
        if poll.reason == "dispatch_id_mismatch":
            return False
        return rc != 0 or poll.reason == "missing_worker_state"
    doc, _ = orca_remote._parse_bounded_json_obj(stdout)
    if doc is None or doc.get("ok") is not False:
        return True
    error = doc.get("error")
    text = error.get("message") if isinstance(error, Mapping) else error
    return not (orca_remote._extract_error_code(doc) in _NO_DISPATCH_CODES
                or (isinstance(text, str) and _NO_DISPATCH_TEXT_RE.fullmatch(text.strip())))


def _collect_orca_remote(execution: exec_local.ExecutionResult, *, ledger: _ledger.Ledger, timeout_s: Optional[float] = None, placement=None, config_dir=None, runner=None, git_runner=None, now=None, sleep: Optional[Callable[[float], None]] = None, monotonic: Optional[Callable[[], float]] = None, gateway_runner: Optional[gateway_usage.RunnerFn] = None) -> CollectResult:
    """Poll Orca worker-show within one shared deadline, resolve SHA via ls-remote, record receipt, and release worker."""
    did, tid, br = execution.dispatch_id, execution.task_id, execution.branch
    refuse = lambda r: CollectResult("refused", did, tid, br, None, r)
    orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=(runner is None))
    try:
        ts = exec_local._resolve_now(now)
        ids_ok = bool(did and tid and br and orca_remote.is_valid_dispatch_id(did) and exec_local._validate_identifier(tid, "task_id") and accept._is_valid_branch_name(br) and not exec_local._contains_sensitive_ledger_value(br))
    except (ValueError, exec_local.ExecLocalError):
        ts, ids_ok = None, False
    eff_t = (orca_cfg.timeouts.collect_s if orca_cfg else None) if timeout_s is None else timeout_s
    err = (
        "not_submitted" if (execution.status != "submitted" or execution.submitted is not True or not (did and tid and br))
        else "invalid_timeout" if (timeout_s is not None and not _valid_wait_timeout(timeout_s))
        else "invalid_collect_args" if (not ids_ok or ts is None)
        else ("remote_a_orca_unconfigured" if (orca_err in (None, "missing_orca_config") or not orca_cfg or not orca_cfg.enabled) else orca_err) if (orca_err or not orca_cfg or not orca_cfg.enabled)
        else None
    )
    if err:
        return refuse(err)
    assert orca_cfg is not None and did is not None and tid is not None and br is not None and eff_t is not None and ts is not None

    def refuse_cleanup(reason):
        record_orca_cleanup_refusal(ledger, execution.node_id, execution.attempt_id, reason, now=ts)
        return refuse(reason)

    pending_failed_rec: Optional[Mapping[str, Any]] = None
    unsettled_released: Optional[Tuple[Optional[Mapping[str, Any]], Mapping[str, Any]]] = None
    with ledger.exclusive_lock():
        all_events = ledger.read_events()
        sub_ev, st_err = _submit_state(all_events, execution)
        if st_err:
            return refuse(st_err)
        if sub_ev is None:
            return refuse("missing_submit")
        sub_pl, sub_agent = sub_ev.get("placement"), sub_ev.get("agent")
        if not _uses_orca_remote(sub_agent, sub_pl):
            return refuse("remote_backend_mismatch")
        if placement is not None and placement != sub_pl:
            return refuse("remote_placement_mismatch")
        if execution.agent is not None and execution.agent != sub_agent:
            return refuse("remote_agent_mismatch")
        if orca_remote.cleanup_submit(
            all_events, graph=tid, node=execution.node_id, attempt=execution.attempt_id,
            fence=execution.fence, dispatch_id=did,
        ) is not sub_ev:
            return refuse_cleanup("dispatch_not_in_ledger")
        recorded_env, is_attempt_task = orca_remote.parse_environment_binding(sub_ev.get("reason"), expected_env=orca_cfg.environment)
        if recorded_env is None:
            return refuse_cleanup("missing_recorded_orca_environment")
        if recorded_env != orca_cfg.environment:
            return refuse_cleanup("orca_environment_changed")
        task = _cloud_task(tid, execution.attempt_id) if is_attempt_task else tid
        is_review = sub_ev.get("node_type") == "review"
        expected_branch = _orca_review_branch(execution.node_id, execution.attempt_id) if is_review else f"workro/{task}"
        if br != expected_branch or (is_review and br != sub_ev.get("branch")):
            return refuse("invalid_remote_branch")
        if (record_err := _review_record_reason(execution, sub_ev, br)):
            return refuse(record_err)
        eff_cfg, eff_placement = dataclasses.replace(orca_cfg, environment=recorded_env), sub_pl
        submit_ts, before_load = sub_ev.get("timestamp"), sub_ev.get("local_load_before")
        raw_rd = execution.rules_digest or sub_ev.get("rules_digest")
        eff_rules_digest = raw_rd if (isinstance(raw_rd, str) and exec_local._HEX64_RE.match(raw_rd)) else None
        sub_idx = next((i for i in range(len(all_events) - 1, -1, -1) if all_events[i] is sub_ev or all_events[i] == sub_ev), -1)
        after_sub = [e for e in all_events[sub_idx + 1:] if e.get("node") == execution.node_id] if sub_idx >= 0 else []
        unsettled_released = _unsettled_released_orca_failure(after_sub, sub_ev)
        pending_failed_rec = None if unsettled_released is not None else _pending_orca_failed_release_receipt(after_sub, sub_ev)
    mono, slp = monotonic or time.monotonic, sleep or time.sleep
    deadline = mono() + float(eff_t)

    def _release(when, reason, receipt=None):
        return _release_orca_worker(
            eff_cfg, execution, did, eff_placement=eff_placement, ledger=ledger, runner=runner, rec_ts=when,
            timeout_s=float(eff_cfg.timeouts.release_s), deadline=deadline, monotonic=mono, config_dir=config_dir,
            release_claim_reason=reason, receipt=receipt,
        )

    # Crash recovery: durable worker_release=released without its follow-up receipt/release. Complete once, do not re-invoke Orca.
    if unsettled_released is not None:
        rec_ts = ts if now is not None else time.time()
        failed_rec, rel_ev_prev = unsettled_released
        fail_reason = str((failed_rec.get("reason") if failed_rec else None) or rel_ev_prev.get("reason") or "orca_worker_failed")
        reconcile_released_orca_failures(
            ledger, node_id=execution.node_id, now=rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
        )
        return CollectResult("failed", did, tid, br, 1, fail_reason)
    # A verified failed receipt whose worker-release stayed release_pending: retry release and free the slot once confirmed.
    if pending_failed_rec is not None:
        rec_ts = ts if now is not None else time.time()
        fail_reason = str(pending_failed_rec.get("reason") or "orca_worker_failed")
        rel_t0 = mono()
        rel_ev = _release(rec_ts, fail_reason)
        rel_elapsed = max(0.0, mono() - rel_t0)
        if rel_ev.get("status") == "refused":
            return refuse(str(rel_ev.get("reason") or "remote_a_orca_unconfigured"))
        eff_rec_ts = pending_failed_rec.get("timestamp") if pending_failed_rec.get("timestamp") is not None else rec_ts
        _record_remote_gateway_usage(
            ledger, execution, sub_ev, eff_rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
            query_ts=max(time.time(), rec_ts + rel_elapsed),
        )
        if rel_ev.get("status") == "released":
            return CollectResult("failed", did, tid, br, 1, fail_reason)
        return CollectResult("failed", did, tid, br, 1, str(rel_ev.get("reason") or "orca_worker_release_failed"))

    def _collect_gate() -> Optional[str]:
        cur_orca, cur_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if cur_err or cur_orca is None or not cur_orca.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_orca.environment != recorded_env else None

    show_argv = orca_remote.build_worker_show_argv(eff_cfg, did)
    poll, poll_rc, poll_err, timed_out, early_commit_err, early_commit_sha = None, None, None, False, None, None
    poll_deadline, dead_polls, dead_state = deadline, 0, None
    missing_poll_exhausted, last_missing_reason = False, None
    dead_states = _DEAD_REVIEW_STATES if is_review else _DEAD_WRITER_STATES
    while True:
        rc, stdout, _, run_err = _spawn_orca_subprocess(show_argv, runner=runner, timeout_s=float(eff_cfg.timeouts.poll_s), deadline=poll_deadline, monotonic=mono, pre_spawn_gate=_collect_gate)
        if isinstance(run_err, str) and run_err.startswith("pre_spawn_gate:"):
            return refuse(run_err.split(":", 1)[1])
        if run_err == "deadline_exceeded":
            # No command was started: poll and poll_err still describe the last one that was.
            if poll_deadline < deadline:
                missing_poll_exhausted = True
            timed_out = poll_deadline == deadline
            break
        observation = orca_remote.parse_worker_show_response(stdout, expected_dispatch_id=did)
        missing = _is_missing_poll(rc, run_err, stdout, observation)
        seen_at = mono()
        timed_out = seen_at >= poll_deadline and poll_deadline == deadline
        if seen_at >= poll_deadline and not timed_out and not missing:
            # This answer arrived after the missing observations had already expired.
            if poll_deadline < deadline:
                missing_poll_exhausted = True
            break
        poll, poll_rc, poll_err = observation, rc, None
        if run_err is not None or rc is None:
            poll_err = f"orca_poll_{run_err or 'error'}"
        elif rc != 0:
            poll_err = f"orca_poll_exit_{rc}"
        if timed_out:
            break
        if missing:
            dead_polls = 0
            dead_state = None
            last_missing_reason = f"collect_{poll_err or (poll.reason if poll else 'orca_poll_unknown') or 'orca_poll_unknown'}"
            poll_deadline = min(poll_deadline, seen_at + MAX_MISSING_POLL_S)
            if seen_at >= poll_deadline:
                if poll_deadline < deadline:
                    missing_poll_exhausted = True
                break
            slp(min(float(eff_cfg.poll_interval_s), poll_deadline - seen_at))
            continue
        if poll_err is not None:
            break
        poll_deadline = deadline
        # Workers that are already dead must not wait out collect_timeout. A pushed branch still collects; a missing one reuses the failed-receipt path.
        # waitingOnHuman "unknown" hides a dead state as a non-terminal poll; treat that the same way. Live running/working stays on the re-poll path.
        dead_unknown = poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"
        dead = poll.raw_state in dead_states and (poll.status == "running" or dead_unknown)
        if is_review:
            dead_polls = dead_polls + 1 if dead else 0
        elif dead and poll.liveness_allows_death:
            dead_polls = dead_polls + 1 if poll.raw_state == dead_state else 1
            dead_state = poll.raw_state
        else:
            dead_polls, dead_state = 0, None
        if dead_polls >= (1 if is_review else _WRITER_DEAD_POLLS):
            sha, sha_err = _ls_remote_commit_at_collect(execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp, pause_s=float(eff_cfg.poll_interval_s))
            if sha_err == "deadline_exceeded" or mono() > deadline:
                timed_out = True
                break
            unreadable = sha_err is not None and sha_err != "remote_commit_not_found"
            if sha_err in ("ls_remote_failed", "ls_remote_malformed") or (unreadable and not is_review):
                early_commit_err = sha_err
                poll = orca_remote.WorkerPollResult(status="done", raw_state=poll.raw_state, dispatch_id=poll.dispatch_id, task_title=poll.task_title)
                break
            if sha or sha_err == "remote_commit_not_found":
                if not is_review:
                    early_commit_sha = sha
                poll = orca_remote.WorkerPollResult(status="done" if sha else "failed", raw_state=poll.raw_state, dispatch_id=poll.dispatch_id, task_title=poll.task_title, reason=None if sha else f"orca_worker_{poll.raw_state}")
                break
        contradictory_waiting = poll.status == "needs_human" and poll.raw_state in orca_remote._FAILED_STATES
        non_terminal_unknown = orca_remote.is_non_terminal_unknown_poll(poll)
        if poll.status != "running" and not contradictory_waiting and not non_terminal_unknown and not (not is_review and dead):
            break
        remaining = deadline - mono()
        if remaining <= 0:
            timed_out = True
            break
        slp(min(float(eff_cfg.poll_interval_s), remaining))
    rec_ts = ts if now is not None else time.time()
    load_delta = load_telemetry.delta_from_before(before_load)
    usage = exec_local._build_usage(None, duration_s=exec_local._compute_duration_s(submit_ts, rec_ts), default_source="remote_script")
    commit_sha, commit_err, verdict_raw = None, early_commit_err, None
    if not timed_out and poll_err is None and poll is not None and poll.status == "done" and commit_err is None:
        if early_commit_sha is not None:
            commit_sha = early_commit_sha
        else:
            commit_sha, commit_err = _ls_remote_commit_at_collect(execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp)
        if is_review and commit_sha and commit_err is None:
            writer_err = _verify_writer_ref_at_collect(
                all_events, ledger.state_dir, sub_ev, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp,
            )
            if writer_err:
                commit_err = writer_err
            else:
                verdict_raw, commit_err = _read_orca_review_verdict(sub_ev, br, commit_sha, ledger.state_dir, config_dir, git_runner, deadline, mono)
        if commit_err == "deadline_exceeded" or mono() > deadline:
            timed_out, commit_sha, commit_err = True, None, None
    receipt, release_claim_reason = None, None
    with ledger.exclusive_lock():
        if (re_err := _submit_state(ledger.read_events(), execution)[1]):
            return refuse(re_err)
        report: Dict[str, Any] = {}
        if verdict_raw is not None and not timed_out and commit_err is None:
            stored, fin_err = _commit_recorded_verdict(ledger, execution, sub_ev, verdict_raw)
            commit_err, verdict_raw, report["report_path"] = (fin_err, None, None) if fin_err else (None, verdict_raw, stored)
        common = {"usage": usage, "rules_digest": eff_rules_digest, "local_load_delta": load_delta}
        if timed_out:
            if (not is_review and poll_err is None and poll is not None and poll.raw_state not in dead_states
                    and (poll.status == "running" or (poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"))
                    and not poll.liveness_allows_death):
                # The last poll saw the writer at work: keep the attempt open, so that a resume collects the same dispatch.
                ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason="collect_timeout", exit_code=20, **common))
            else:
                _append_terminal_rows(ledger, [_unknown_submitted_row(execution, eff_placement, rec_ts, "collect_timeout", exit_code=poll_rc)])
            result = CollectResult("needs_human", did, tid, br, poll_rc, "collect_timeout")
        elif missing_poll_exhausted:
            reason = last_missing_reason or "collect_orca_poll_unknown"
            exit_code = 24
            ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason=reason, exit_code=exit_code, **common))
            result = CollectResult("failed", did, tid, br, exit_code, reason)
        elif poll_err is not None or poll is None or poll.status == "unknown":
            reason = f"collect_{poll_err or (poll.reason if poll else 'orca_poll_unknown') or 'orca_poll_unknown'}"
            _append_terminal_rows(ledger, [_unknown_submitted_row(execution, eff_placement, rec_ts, reason, exit_code=poll_rc)])
            result = CollectResult("failed", did, tid, br, poll_rc, reason)
        elif poll.status == "needs_human":
            # Non-terminal resumable receipt: backpressure/waiting_on_human stays re-pollable and unreleased.
            ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason="waiting_on_human", exit_code=20, **common))
            result = CollectResult("needs_human", did, tid, br, 20, "waiting_on_human")
        elif poll.status == "failed":
            fail_reason = poll.reason or "orca_worker_failed"
            receipt = _terminal_receipt_row(execution, eff_placement, rec_ts, "failed", fail_reason, exit_code=1, **common)
            result, release_claim_reason = CollectResult("failed", did, tid, br, 1, fail_reason), fail_reason
        elif commit_err in ("ls_remote_failed", "ls_remote_malformed", "review_fetch_failed", "review_verdict_write_failed"):
            reason, exit_code = f"collect_{commit_err}", (23 if commit_err in ("ls_remote_failed", "ls_remote_malformed") else 24)
            ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="retryable_failed", status="backpressure", reason=reason, exit_code=exit_code, **common))
            result = CollectResult("failed", did, tid, br, exit_code, reason)
        elif is_review and commit_err:
            receipt = _terminal_receipt_row(execution, eff_placement, rec_ts, "failed", commit_err, exit_code=1, **common)
            result, release_claim_reason = CollectResult("failed", did, tid, br, 1, commit_err), commit_err
        elif commit_err is not None or not commit_sha:
            # Unsuccessful SHA collection: fail closed and never release the worker.
            reason = f"collect_{commit_err or 'remote_commit_not_found'}"
            _append_terminal_rows(ledger, [_unknown_submitted_row(execution, eff_placement, rec_ts, reason, exit_code=0)])
            result = CollectResult("failed", did, tid, br, 0, reason)
        else:
            receipt = _terminal_receipt_row(execution, eff_placement, rec_ts, "completed", "pushed", exit_code=0, commit=commit_sha, **common, **report)
            result = CollectResult("pushed", did, tid, br, 0, "pushed", commit_sha)
        if receipt is not None:
            # A completed or failed review receipt settles the seat. Commit it with
            # the cleanup outcome only after authorization and the final gate pass.
            rel_t0 = mono()
            release = _release(rec_ts, release_claim_reason, receipt)
            rel_elapsed = max(0.0, mono() - rel_t0)
            if release.get("status") == "refused":
                return refuse(release["reason"])
    if receipt is not None:
        _record_remote_gateway_usage(
            ledger, execution, sub_ev, rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
            query_ts=max(time.time(), rec_ts + rel_elapsed),
        )
    return result


def parse_quota_time(raw: str) -> Optional[datetime.datetime]:
    try:
        return readings._parse_iso(raw)
    except OverflowError:  # The UTC offset can push the date outside the datetime range.
        return None


def read_quota_holds(config_dir, after: float) -> Dict[str, float]:
    """Return the lanes whose quota hold ends strictly later than after; a bad file holds none."""
    try:
        directory = policy.resolve_config_dir() if config_dir is None else policy.resolve_config_dir(config_dir)
        doc = policy.read_config_object(directory / "quota-holds.json")
        # The config reader accepts NaN and Infinity, even inside nested values.
        json.dumps(doc, allow_nan=False)
    except (OSError, ValueError, RuntimeError):
        return {}
    return {lane: until for lane, until in doc.items() if type(until) in (int, float) and until > after}


def _hold_quota_lane(lane: str, stderr: str, config_dir, ts: float) -> None:
    """Hold a refused lane until the latest reset time that the refusal names."""
    resets = [dt for raw in _QUOTA_RESET_RE.findall(stderr) if (dt := parse_quota_time(raw)) is not None]
    if not resets or (until := max(resets).timestamp()) <= ts:
        return
    try:
        holds = read_quota_holds(config_dir, ts)
        holds[lane] = int(until)
        accept.write_json(policy.resolve_config_dir(config_dir) / "quota-holds.json", holds)
    except OSError:
        pass


def execute_remote(dispatch: exec_local.DispatchRecord, *, placement: str, ledger: _ledger.Ledger, handover=None, node=None, purpose=None, config_dir=None, runner=None, account_select_runner=None, git_runner=None, now=None, clock: Optional[Callable[[], float]] = None, timeout_s=None, pre_submit_check=None, monotonic: Optional[Callable[[], float]] = None, sleep: Optional[Callable[[float], None]] = None) -> exec_local.ExecutionResult:
    """Invoke operator-configured remote backend (Orca supervised worker for remote-a Codex/Grok, Codex Cloud, vm_free, else agy-dispatch.sh) and record in ledger."""
    if _uses_orca_remote(dispatch.agent, placement):
        return _execute_orca_remote(dispatch, placement=placement, ledger=ledger, handover=handover, node=node, purpose=purpose, config_dir=config_dir, runner=runner, account_select_runner=account_select_runner, git_runner=git_runner, now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check, monotonic=monotonic, sleep=sleep)
    if _uses_vm_free_writer(dispatch, placement):
        return _execute_vm_free_writer(dispatch, placement=placement, ledger=ledger, handover=handover, node=node, purpose=purpose, config_dir=config_dir, git_runner=git_runner, now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check, monotonic=monotonic)
    if _uses_codex_cloud(placement):
        return _execute_codex_cloud(dispatch, placement=placement, ledger=ledger, handover=handover, node=node, purpose=purpose, config_dir=config_dir, runner=runner, git_runner=git_runner, now=now, clock=clock, timeout_s=timeout_s, pre_submit_check=pre_submit_check, monotonic=monotonic)
    # A fenced route can predate the remote-a routing restriction.
    if reason := remote_dispatch_exclusion(dispatch.agent, placement):
        return _done(dispatch, "rejected", reason)
    if (lm := _launch_model_err(dispatch, config_dir)):
        return _done(dispatch, "rejected", lm)
    eff_timeout, eff_purpose = (exec_local.DEFAULT_EXEC_TIMEOUT_S if timeout_s is None else timeout_s), (purpose if purpose is not None else ((node.get("purpose") if isinstance(node, Mapping) and node.get("purpose") is not None else None) or f"{dispatch.node_type}:{dispatch.node_id}"))
    with ledger.exclusive_lock():
        cfg, cfg_err = load_remote_config(config_dir=config_dir, check_exec=(runner is None), lane=dispatch.lane, repo=dispatch.target_repo_key)
        block = exec_local._check_ledger_dispatch_allowed(ledger, dispatch)
        events, eff_base = ([] if block == "ledger_unreadable" else ledger.read_events()), ((node.get("base") if isinstance(node, Mapping) and node.get("base") is not None else None) or (cfg["base"] if cfg else None) or dispatch.base_sha)
        pol_err: Optional[str] = None
        if placement in (AGY_NATIVE_CLOUD_PLACEMENT, orca_remote.PLACEMENT):
            if _has_configured_repo_policy(config_dir):
                pol_err, _ = _remote_placement_policy_error(dispatch, placement, handover, node, config_dir)
        elif dispatch.target_repo_key:
            raw_policy = policy.load_repo_policy(config_dir=config_dir)
            if (
                policy.policy_repo_is_phi(dispatch.target_repo_key, raw_policy)
                or policy.local_repo_policy_is_phi(dispatch.target_repo_key, config_dir=config_dir)
            ):
                pol_err = "repo_policy_local_only"
            elif placement in policy.policy_denied_placements(dispatch.target_repo_key, raw_policy):
                pol_err = policy.PLACEMENT_DENIED_BY_POLICY_REASON
        err = _gate_prefix(eff_timeout, placement, block, handover, node, events, dispatch.node_id) or ((cfg_err or "invalid_exec_config") if (cfg_err or not cfg) else None) or ("agy_native_cloud_requires_where_cloud" if (placement == AGY_NATIVE_CLOUD_PLACEMENT and cfg["where"] != AGY_CLOUD_PREAPPROVED_WHERE) else None) or _gate_files(dispatch, eff_base, eff_purpose, before_base=pol_err) or block or (pre_submit_check() if pre_submit_check else None) or ("secret_in_argv" if any("\x00" in a or exec_local._contains_secret_shape(a) for a in (cfg["script"], dispatch.target_repo_key, dispatch.task_id, dispatch.model, dispatch.launch_model or dispatch.model, eff_base, eff_purpose, cfg["where"], cfg["worktree"]) + ((cfg["host"],) if cfg["host"] is not None else ())) else None)
        if err:
            return _done(dispatch, "rejected", err, slot_kept=(err == block and block != "ledger_unreadable"))
        is_rework, rework_sha, rework_err = _resolve_remote_rework_base(dispatch, events)
        rework_url = None
        expected_digest = dispatch.rules_digest
        if is_rework:
            if rework_err or not rework_sha:
                return _done(dispatch, "rejected", rework_err or "rework_base_moved")
            expected_digest = dispatch.rules_digest if expected_digest is not None else _prior_digest(events, dispatch)
            push_config, push_err = _load_remote_push(dispatch, ledger, config_dir)
            if push_err:
                return _done(dispatch, "rejected", push_err)
            verified_sha, rework_digest, rules_err = _verify_remote_rework_rules_digest(push_config, rework_sha, git_runner=git_runner, timeout_s=float(eff_timeout), expected_digest=expected_digest)
            if rules_err or not rework_digest or verified_sha != rework_sha:
                return _done(dispatch, "rejected", rules_err or rule_bundle.RULES_UNREADABLE_REASON)
            expected_digest, eff_base = rework_digest, rework_sha
            _, _, rework_url = push_config
        elif placement in _IMMUTABLE_BASE_PLACEMENTS:
            pinned_base, updated_dispatch, base_err = _pin_immutable_base(dispatch, eff_base)
            if base_err or not pinned_base or updated_dispatch is None:
                return _done(dispatch, "rejected", base_err or "missing_base_sha")
            dispatch, eff_base = updated_dispatch, pinned_base
        if placement in AGY_CLOUD_PLACEMENTS:
            _, preflight_err = _run_remote_worktree_preflight(cfg, float(eff_timeout), runner)
            if preflight_err:
                return _done(dispatch, "rejected", preflight_err)
            fetch_err = _prefetch_agy_parent_origin(cfg, None if is_rework else eff_base, float(eff_timeout), runner)
            if fetch_err:
                return _done(dispatch, "rejected", fetch_err)
        # Rework rules were checked against origin; worktree preflight is structural only.
        remote_digest, preflight_err = _check_remote_worktree(cfg, float(eff_timeout), runner, expected_digest=expected_digest, base=(None if is_rework else eff_base), check_rules=(not is_rework))
        if preflight_err or not remote_digest:
            return _done(dispatch, "rejected", preflight_err or rule_bundle.RULES_UNREADABLE_REASON)
        dispatch = dataclasses.replace(dispatch, rules_digest=remote_digest)
        review_extra = ""
        if dispatch.node_type == "review" and placement in AGY_CLOUD_PLACEMENTS:
            bound, review_extra, review_err = _bind_agy_cloud_review(dispatch, events, ledger, config_dir, git_runner)
            if review_err or bound is None:
                return exec_local._result_from_dispatch(dispatch, status="before_submit_point", submitted=False, retryable=True, slot_kept=False, reason=(review_err or "missing_remote_writer_revision"))
            dispatch = bound
        if dispatch.node_type == "review" and placement in AGY_CLOUD_PLACEMENTS:
            expected_branch = dispatch.branch or ""
            task = expected_branch[len("workro/"):] if expected_branch.startswith("workro/") else ""
        else:
            task = _cloud_task(dispatch.task_id, dispatch.attempt_id)
            expected_branch = f"workro/{task}"
        try:
            ts = _resolve_clock_ts(now, clock)
            impl_extra = (
                _agy_native_cloud_implement_instructions(expected_branch, eff_base)
                if (dispatch.node_type == "implement" and placement == AGY_NATIVE_CLOUD_PLACEMENT)
                else ""
            )
            prompt = _compose_remote_prompt(dispatch, handover, node, events, cfg["wait_timeout_s"], now=ts) + impl_extra + review_extra
            spec_file = exec_local._write_spec_file(_ledger.resolve_state_dir(ledger.state_dir), dataclasses.replace(dispatch, spec_text=prompt), readonly_review=(dispatch.node_type == "review"))
        except (exec_local.ExecLocalError, _ledger.LedgerError, OSError) as exc:
            return exec_local._result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=(exc.code if isinstance(exc, exec_local.ExecLocalError) else ("state_dir_inside_git_work_tree" if isinstance(exc, _ledger.LedgerError) else "spec_setup_failed")))
        worktree = cfg["worktree"]
        created_child_worktree = False
        # An agy-cloud reviewer starts on the writer tip so its verdict commit's parent is the tip.
        review_tip = dispatch.tip_sha if (dispatch.node_type == "review" and placement in AGY_CLOUD_PLACEMENTS) else None
        wt_base = review_tip or eff_base
        if dispatch.agent == "agy":
            import_url = rework_url
            if review_tip:
                push_config, push_err = _load_remote_push(dispatch, ledger, config_dir)
                if push_err or push_config is None:
                    return _done(dispatch, "before_submit_point", push_err or "missing_push_url", spec_file=spec_file)
                import_url = push_config[2]
            worktree, child_err = _create_agy_worktree(cfg, wt_base, remote_digest, eff_timeout, runner, rework_url=import_url)
            if child_err:
                return _done(dispatch, "before_submit_point", child_err, spec_file=spec_file)
            created_child_worktree = True
            _save_remote_worktree_record(
                ledger.state_dir, dispatch.task_id, dispatch.node_id, dispatch.attempt_id,
                worktree=worktree, parent=cfg["worktree"], host=cfg["host"], branch=expected_branch, base_sha=wt_base,
            )
            if pre_submit_check and (err := pre_submit_check()):
                reap_remote_worktree(cfg["host"], worktree, cfg["worktree"], base_sha=wt_base, allow_unpushed_if_at_base=True, timeout=min(30.0, float(eff_timeout)), runner=runner)
                return _done(dispatch, "rejected", err, spec_file=spec_file)
        binding = _host_binding(cfg["host"])
        if dispatch.attempt_id > 1:
            binding += ":attempt_task"
        host_args = ["--host", cfg["host"]] if cfg["host"] is not None else []
        eff_where = _agy_cloud_where(dispatch, placement, cfg)
        argv = [cfg["script"], *host_args, "--where", eff_where, "--worktree", worktree, "--repo", dispatch.target_repo_key, "--task", task, "--prompt-file", spec_file, "--model", dispatch.launch_model or dispatch.model, "--base", wt_base, "--purpose", eff_purpose]
        before_load = load_telemetry.sample_local_load()
        ledger.append(_event(dispatch, placement, ts, "claim", state="write_ahead", status="write_ahead", reason=exec_local._entry_binding_tag(cfg["script"])))
        rc, stdout, stderr, run_err = _run_wait(argv, float(eff_timeout), runner, require_complete_stderr=True)
        if run_err == "entry_exec_failed":
            if created_child_worktree:
                reap_remote_worktree(cfg["host"], worktree, cfg["worktree"], base_sha=wt_base, allow_unpushed_if_at_base=True, timeout=min(30.0, float(eff_timeout)), runner=runner)
            ledger.append(_event(dispatch, placement, ts, "receipt", state="before_submit_point", status="submit_not_started", reason="before_submit_point:remote_dispatch_exec_failed"))
            return exec_local._result_from_dispatch(dispatch, status="before_submit_point", submitted=False, retryable=True, slot_kept=False, spec_file=spec_file, submit_point=SUBMIT_POINT, reason="remote_dispatch_exec_failed")
        term, br, parse_err = _parse_dispatch_stdout(stdout)
        branch_mismatch = br is not None and br != expected_branch
        if branch_mismatch:
            parse_err = "invalid_remote_branch"
        unk = (
            f"remote_dispatch_{run_err or 'error'}" if rc is None
            else (_dispatch_failure_reason(rc, stderr, redact_literals=tuple(x for x in (cfg["host"], cfg["worktree"], worktree, cfg["script"]) if x)) if rc != 0
                  else (parse_err or (None if (term and br) else "invalid_remote_output")))
        )
        if run_err == "stderr_incomplete" and rc:
            unk = f"{unk}:stderr_incomplete"
        if run_err is None and rc in _PROVEN_PRE_LAUNCH_EXIT_CODES:
            has_id = bool(term) or bool(_SUBMISSION_ID_RE.search(stdout + "\n" + stderr))
            has_submit = any(ev.get("type") == "submit" and ev.get("node") == dispatch.node_id
                             and ev.get("attempt") == dispatch.attempt_id for ev in ledger.read_events())
            if has_id or has_submit:
                unk = f"{unk}:submission_evidence_present"
            else:
                ls_runner = runner if git_runner is None else git_runner
                _, ref_error = _ls_remote_commit(dispatch.target_repo_key, expected_branch, config_dir=config_dir, git_runner=ls_runner)
                if ref_error == "remote_commit_not_found":
                    ledger.append(_event(dispatch, placement, ts, "receipt", state="before_submit_point", status="submit_not_started", reason=f"before_submit_point:{unk}", exit_code=rc))
                    if rc == _QUOTA_LOW_EXIT_CODE:
                        _hold_quota_lane(dispatch.lane, stderr, config_dir, ts)
                    return exec_local._result_from_dispatch(dispatch, status="before_submit_point", submitted=False, retryable=True, slot_kept=False, spec_file=spec_file, submit_point=SUBMIT_POINT, reason=unk, exit_code=rc)
                unk = f"{unk}:{ref_error or 'remote_ref_exists'}"
        if unk or not term or not br:
            uncertain = dataclasses.replace(dispatch, branch=expected_branch)
            # SSH can drop after the terminal is printed but before the branch arrives.
            ledger.append_many([
                _event(uncertain, placement, ts, "submit", state="submitted", status="submitted",
                       sample_ref=term, reason=binding if term and not branch_mismatch else None),
                _event(uncertain, placement, ts, "unknown_submitted", state="unknown_submitted",
                       status="needs_you", reason=unk, sample_ref=term, exit_code=rc),
            ])
            return exec_local._result_from_dispatch(uncertain, status="unknown_submitted", submitted=None, retryable=False, slot_kept=True, dispatch_id=term, spec_file=spec_file, submit_point=SUBMIT_POINT, reason=unk, exit_code=rc)
        ledger.append(_event(sub := dataclasses.replace(dispatch, branch=br), placement, ts, "submit", state="submitted", status="submitted", sample_ref=term, branch=br, exit_code=0, reason=binding, local_load_before=before_load))
        return exec_local._result_from_dispatch(sub, status="submitted", submitted=True, retryable=False, slot_kept=True, dispatch_id=term, spec_file=spec_file, submit_point=SUBMIT_POINT, exit_code=0)
def _record_remote_stall(execution, ledger, host, term, tid, br, *, eff_placement, rec_ts, timeout, runner, rules_digest, load_delta) -> CollectResult:
    """Close the stalled remote terminal and record a terminal failed receipt; a stall is never success.

    Caller holds the ledger lock. When the close is confirmed, the worker and attempt are released
    so the slot frees; otherwise the failed receipt keeps the slot until an operator confirms.
    """
    stopped = _confirm_agy_stop(host, term, timeout, runner, eff_placement=eff_placement)
    reason = REMOTE_STALL_REASON if stopped else f"{REMOTE_STALL_REASON}:stop_unconfirmed"
    receipt = _event(execution, eff_placement, rec_ts, "receipt", state="failed", status="failed", reason=reason,
                     exit_code=1, rules_digest=rules_digest, local_load_delta=load_delta)
    if stopped:
        ledger.append_many([
            receipt,
            _event(execution, eff_placement, rec_ts, "worker_release", state="released",
                   status="stopped_and_released", reason=reason),
            _event(execution, eff_placement, rec_ts, "release", status="attempt_failed", reason=reason),
        ])
    else:
        ledger.append(receipt)
    return CollectResult("failed", term, tid, br, 1, reason)


def collect_remote(execution: exec_local.ExecutionResult, *, ledger: _ledger.Ledger, timeout_s: Optional[float] = None, placement=None, config_dir=None, runner=None, git_runner=None, now=None, sleep: Optional[Callable[[float], None]] = None, monotonic: Optional[Callable[[], float]] = None, gateway_runner: Optional[gateway_usage.RunnerFn] = None) -> CollectResult:
    """Collect a remote submission (Orca supervised worker for remote-a Codex/Grok, else agy-dispatch.sh wait)."""
    term, tid, br, refuse = execution.dispatch_id, execution.task_id, execution.branch, (lambda r: CollectResult("refused", execution.dispatch_id, execution.task_id, execution.branch, None, r))
    peek_sub: Optional[Mapping[str, Any]] = None
    peek_err: Optional[str] = None
    if execution.status == "submitted" and execution.submitted is True and term and tid and br:
        try:
            with ledger.exclusive_lock():
                peek_sub, peek_err = _submit_state(ledger.read_events(), execution)
        except Exception:
            peek_sub, peek_err = None, None
    backend, backend_err = _classify_collect_backend(execution, placement, peek_sub)
    if backend == "refuse":
        return refuse(peek_err or backend_err or "remote_backend_mismatch")
    if backend == "orca":
        if peek_err is not None:
            return refuse(peek_err)
        return _collect_orca_remote(
            execution, ledger=ledger, timeout_s=timeout_s, placement=placement,
            config_dir=config_dir, runner=runner, git_runner=git_runner, now=now,
            sleep=sleep, monotonic=monotonic, gateway_runner=gateway_runner,
        )
    if backend == "codex_cloud":
        if peek_err is not None:
            return refuse(peek_err)
        return _collect_codex_cloud(
            execution, ledger=ledger, timeout_s=timeout_s, placement=placement,
            config_dir=config_dir, git_runner=git_runner, now=now,
        )
    if backend == "vm_free":
        return refuse(peek_err or "vm_free_collect_unsupported")
    cfg, cfg_err = load_remote_config(config_dir=config_dir, check_exec=(runner is None), lane=execution.lane,
                                      repo=execution.target_repo_key, require_worktree=False)
    try:
        ts, ids_ok = exec_local._resolve_now(now), bool(term and tid and br and remote_adapter.validate_handle(term) and exec_local._validate_identifier(tid, "task_id") and accept._is_valid_branch_name(br) and not exec_local._contains_sensitive_ledger_value(br))
    except (ValueError, exec_local.ExecLocalError):
        ts, ids_ok = None, False
    eff_t = (cfg["wait_timeout_s"] if cfg else None) if timeout_s is None else timeout_s
    eff_stall = stall_timeout_s(cfg)
    if (err := ("not_submitted" if (execution.status != "submitted" or execution.submitted is not True or not (term and tid and br)) else "invalid_timeout" if (timeout_s is not None and not _valid_wait_timeout(timeout_s)) else "invalid_collect_args" if (not ids_ok or ts is None) else (cfg_err or "invalid_exec_config") if (cfg_err or not cfg) else None)):
        return refuse(err)
    with ledger.exclusive_lock():
        events = ledger.read_events()
        sub_ev, st_err = _submit_state(events, execution)
        if st_err:
            return refuse(st_err)
        # Old submissions predate host binding and use the operator-configured host.
        bound_host = sub_ev.get("reason", "") if sub_ev else ""
        # Earlier versions used the unsuffixed task even for attempts >= 2.
        task = tid
        if bound_host.endswith(":attempt_task"):
            bound_host = bound_host.removesuffix(":attempt_task")
            task = _cloud_task(tid, execution.attempt_id)
        if (record_err := _review_record_reason(execution, sub_ev, br)):
            return refuse(record_err)
        agy_review = isinstance(sub_ev, Mapping) and sub_ev.get("node_type") == "review" and sub_ev.get("placement") in AGY_CLOUD_PLACEMENTS
        if agy_review:
            task = _agy_review_task(execution.node_id, execution.attempt_id)
            if task is None or br != f"workro/{task}":
                return refuse("invalid_remote_branch")
        elif br != f"workro/{task}":
            return refuse("invalid_remote_branch")
        if (bound_host.startswith("remote_host_sha256:") or bound_host == HOST_BINDING_NONE) and bound_host != _host_binding(cfg["host"]):
            return refuse("remote_host_changed")
        eff_placement, wt_path = (placement or (sub_ev.get("placement") if sub_ev else None) or execution.lane or "remote"), (execution.worktree_path or (sub_ev.get("worktree_path") if sub_ev else None))
        submit_ts = sub_ev.get("timestamp") if sub_ev else None
        before_load = sub_ev.get("local_load_before") if sub_ev else None
        raw_rd = execution.rules_digest or (sub_ev.get("rules_digest") if sub_ev else None)
        eff_rules_digest = raw_rd if (isinstance(raw_rd, str) and exec_local._HEX64_RE.match(raw_rd)) else None
        pending_stop = next((ev for ev in reversed(events) if agy_review and ev.get("type") == "receipt"
                             and (ev.get("node"), ev.get("attempt"), ev.get("sample_ref"), ev.get("fence"))
                             == (execution.node_id, execution.attempt_id, term, execution.fence)
                             and ev.get("reason") == _AGY_REVIEW_STOP_UNCONFIRMED), None)
    host_args = ["--host", cfg["host"]] if cfg["host"] is not None else []
    # Only an operator-configured stall window is forwarded; otherwise the script keeps its own default.
    stall_args = ["--stall", str(max(1, int(cfg["stall_timeout_s"])))] if cfg.get("stall_timeout_s") is not None else []
    argv = [cfg["script"], "wait", *host_args, "--terminal", term, "--task", task, "--branch", br,
            "--timeout", str(max(1, math.ceil(eff_t))), *stall_args]
    if any("\x00" in arg or exec_local._contains_secret_shape(arg) for arg in argv):
        return refuse("secret_in_argv")
    mono, slp = monotonic or time.monotonic, sleep or time.sleep
    deadline = mono() + float(eff_t)
    # Only repeated reads are held to the wait budget; the first read after wait returns always runs.
    read_commit = lambda: _ls_remote_commit_at_collect(execution.target_repo_key, br, config_dir=config_dir, git_runner=git_runner, deadline=deadline, mono=mono, slp=slp, bound_first=False)
    if pending_stop:
        rc, stdout, stderr, run_err = pending_stop["exit_code"], "", "", None
    else:
        rc, stdout, stderr, run_err = _run_wait(argv, float(eff_t), runner, stall_s=eff_stall)
    rec_ts = ts if now is not None else time.time()
    load_delta = load_telemetry.delta_from_before(before_load)
    sha, bad = _parse_wait_commit(stdout, br) if (run_err is None and rc in (0, 20)) else (None, False)
    if run_err is None and rc == 0:
        commit_sha, commit_err = (None, "conflicting_remote_commit") if bad else ((sha, None) if sha else read_commit())
    elif run_err is None and rc == 20 and not agy_review and not bad and sha:
        # A handoff can report a local commit even when nothing was pushed.
        remote_tip, _ = read_commit()
        commit_sha, commit_err = (sha if remote_tip == sha else None), None
    else:
        commit_sha, commit_err = None, None
    read_expired = commit_err == "deadline_exceeded"
    resolved_commit_sha = commit_sha if (not agy_review and run_err is None and rc == 0 and commit_err is None and commit_sha) else None
    verdict_raw = None
    report_path = None
    if agy_review and run_err is None and rc == 0 and commit_err is None:
        if sha:
            commit_sha, commit_err = read_commit()
            read_expired = commit_err == "deadline_exceeded"
            if commit_err is None and commit_sha != sha:
                commit_err = "conflicting_remote_commit"
        if commit_sha and commit_err is None:
            resolved_commit_sha = commit_sha
            writer_err = _verify_writer_ref_at_collect(
                events, ledger.state_dir, sub_ev, config_dir=config_dir, git_runner=git_runner,
                deadline=mono() + float(eff_t), mono=mono, slp=slp,
            )
            if writer_err:
                commit_err = writer_err
            else:
                verdict_raw, v_err = _read_orca_review_verdict(
                    sub_ev, br, commit_sha, ledger.state_dir, config_dir, git_runner,
                    time.monotonic() + float(eff_t), time.monotonic,
                )
                if v_err or not verdict_raw:
                    commit_err, verdict_raw = (v_err or "invalid_review_verdict"), None
    if read_expired:
        # The wait budget ran out while the branch could not be read: same result as a wait that timed out.
        rc, run_err, commit_sha, commit_err = None, "timeout", None, None
    _, raw_ask, ask_file, raw_response = _parse_wait_frames(stdout) if (run_err is None and rc == 20) else ([], None, None, None)
    if (run_err is not None or rc != 0 or commit_err is not None) and raw_ask is None and not (rc == 20 and commit_sha is not None):
        _print_cloud_ask(wt_path)
    if run_err == "stall":
        with ledger.exclusive_lock():
            if (re_err := _submit_state(ledger.read_events(), execution)[1]):
                return refuse(re_err)
            result = _record_remote_stall(execution, ledger, cfg["host"], term, tid, br, eff_placement=eff_placement,
                                          rec_ts=rec_ts, timeout=float(eff_t), runner=runner,
                                          rules_digest=eff_rules_digest, load_delta=load_delta)
        # Reap as the other terminal failed paths do once the remote close is confirmed; an
        # unconfirmed close keeps the slot (and the worktree) like the review stop-unconfirmed path.
        reap_t0 = time.monotonic()
        if result.reason == REMOTE_STALL_REASON:
            _reap_tracked_remote_worktree(ledger.state_dir, execution, cfg["host"], expected_commit=None,
                                          timeout=float(eff_t), runner=runner)
        reap_elapsed = max(0.0, time.monotonic() - reap_t0)
        _record_remote_gateway_usage(
            ledger, execution, sub_ev, rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
            query_ts=max(time.time(), rec_ts + reap_elapsed),
        )
        return result
    with ledger.exclusive_lock():
        if (re_err := _submit_state(ledger.read_events(), execution)[1]):
            return refuse(re_err)
        if agy_review and run_err is None and (rc in _AGY_REVIEW_STOP_EXIT_CODES or (rc == 0 and commit_err == "remote_commit_not_found")):
            # The cloud wait success path already confirms termination. Early
            # exit codes keep the terminal open and need a positive Orca reply
            # (or cloud exit proof when host is None on agy_native_cloud).
            stop_confirmed = _confirm_agy_stop(cfg["host"], term, float(eff_t), runner, eff_placement=eff_placement, rc=rc, stdout=stdout, stderr=stderr)
            if not stop_confirmed:
                if pending_stop is None:
                    ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="retryable_failed",
                                         status="backpressure", reason=_AGY_REVIEW_STOP_UNCONFIRMED, exit_code=rc,
                                         rules_digest=eff_rules_digest))
                return CollectResult("failed", term, tid, br, rc, _AGY_REVIEW_STOP_UNCONFIRMED)
            reason = "orca_worker_stopped"
            ledger.append_many([
                _event(execution, eff_placement, rec_ts, "receipt", state="failed", status="failed", reason=reason,
                       exit_code=rc or 1, rules_digest=eff_rules_digest, local_load_delta=load_delta),
                _event(execution, eff_placement, rec_ts, "worker_release", state="released",
                       status="stopped_and_released", reason=reason),
                _event(execution, eff_placement, rec_ts, "release", status="attempt_failed", reason=reason),
            ])
            return CollectResult("failed", term, tid, br, rc or 1, reason)
        if agy_review and verdict_raw is not None and commit_err is None:
            stored, fin_err = _commit_recorded_verdict(ledger, execution, sub_ev, verdict_raw)
            commit_err, verdict_raw, report_path = (fin_err, None, None) if fin_err else (None, verdict_raw, stored)
        if agy_review and rc == 0 and run_err is None and (commit_err or not verdict_raw):
            reason = f"collect_{commit_err}" if commit_err in ("ls_remote_failed", "ls_remote_malformed") else (commit_err or "invalid_review_verdict")
            ledger.append(_event(execution, eff_placement, rec_ts, "receipt", state="failed", status="failed", reason=reason, exit_code=1, rules_digest=eff_rules_digest, local_load_delta=load_delta))
            result = CollectResult("failed", term, tid, br, 1, reason)
        elif run_err is not None or rc is None or commit_err is not None:
            ledger.append(_event(execution, eff_placement, rec_ts, "unknown_submitted", state="unknown_submitted", status="needs_you", reason=(reason := f"collect_{commit_err or run_err or 'error'}"), exit_code=rc))
            return CollectResult("needs_human" if run_err == "timeout" else "failed", term, tid, br, rc, reason)
        else:
            outcome, st = ("pushed", "completed") if rc == 0 else (("needs_human", "needs_human") if rc == 20 else ("failed", "failed"))
            reason = "pushed" if rc == 0 else _wait_failure_reason(rc, stderr)
            # Exit 24 remains collectable on the original terminal.
            retry_wait = rc == 24
            usage = exec_local._build_usage(_parse_wait_usage(stdout), duration_s=exec_local._compute_duration_s(submit_ts, rec_ts), default_source="remote_script")
            if rc == 20 and not agy_review and commit_sha is not None and ask_file == CLOUD_ASK_FILE:
                report_path = CLOUD_ASK_FILE
            ask_lines = (
                _build_exit20_ask_lines(br, commit_sha, ask_file, raw_ask, raw_response)
                if (rc == 20 and not agy_review)
                else (_scrub_ask_lines(raw_ask) if rc == 20 else None)
            )
            exit_confirmed = False
            if not retry_wait and rc != 0:
                if rc == 20:
                    exit_confirmed = (
                        eff_placement == AGY_NATIVE_CLOUD_PLACEMENT
                        and cfg["host"] is None
                        and _agy_cloud_exit_confirmed(stdout, stderr, terminal=term, rc=rc)
                    )
                else:
                    exit_confirmed = _confirm_agy_stop(
                        cfg["host"], term, float(eff_t), runner,
                        eff_placement=eff_placement, rc=rc, stdout=stdout, stderr=stderr,
                    )
            receipt_ev = _event(
                execution, eff_placement, rec_ts, "receipt",
                state="retryable_failed" if retry_wait else (st if (not rc or exit_confirmed) else "writer_unconfirmed"),
                status="backpressure" if retry_wait else st,
                reason=reason, exit_code=rc, commit=commit_sha, usage=usage, ask_lines=ask_lines,
                rules_digest=eff_rules_digest, local_load_delta=load_delta, report_path=report_path,
            )
            if exit_confirmed:
                rows = [
                    receipt_ev,
                    _event(execution, eff_placement, rec_ts, "worker_release", state="released",
                           status="stopped_and_released", reason=reason),
                ]
                if rc != 20:
                    rows.append(_event(execution, eff_placement, rec_ts, "release", status="attempt_failed", reason=reason))
                ledger.append_many(rows)
            else:
                ledger.append(receipt_ev)
            result = CollectResult(outcome, term, tid, br, rc, reason, commit_sha)
    reap_t0 = time.monotonic()
    if result.outcome in ("pushed", "failed") and result.exit_code != 24:
        _reap_tracked_remote_worktree(
            ledger.state_dir, execution, cfg["host"],
            expected_commit=(result.commit if result.outcome == "pushed" else resolved_commit_sha),
            timeout=float(eff_t), runner=runner,
        )
    reap_elapsed = max(0.0, time.monotonic() - reap_t0)
    if result.exit_code != 24:
        _record_remote_gateway_usage(
            ledger, execution, sub_ev, rec_ts, config_dir=config_dir, gateway_runner=gateway_runner,
            query_ts=max(time.time(), rec_ts + reap_elapsed),
        )
    return result


def load_submitted_remote_execution(events: Sequence[Mapping[str, Any]], node_id: str) -> Tuple[Optional[exec_local.ExecutionResult], Optional[str], Optional[str]]:
    """Load the pending non-local submitted ExecutionResult for node_id from ledger events."""
    if not exec_local._is_canonical_str(node_id):
        return None, None, "invalid_node_id"
    tail, claim_fence, sub_pair = _latest_claim_submit(events, node_id)
    route_ev = next((ev for ev in reversed(tail) if ev.get("type") == "route" and ev.get("node") == node_id and (claim_fence is None or ev.get("fence") in (None, claim_fence))), None)
    if route_ev is not None and route_ev.get("placement") == "local":
        return None, None, "local_placement"
    if sub_pair is None:
        if node_id in unknown_submitted_nodes(events):
            return None, None, "unknown_submitted"
        return None, None, ("not_submitted" if any(ev.get("node") == node_id for ev in events) else "unknown_node")
    sub_idx, sub_ev = sub_pair
    placement, lane = sub_ev.get("placement"), sub_ev.get("lane")
    localish = placement == "local" or placement in exec_local.LOCAL_LANES or not exec_local._is_canonical_str(lane)
    bad_submit = not _valid_tok(placement) or (route_ev is not None and (route_ev.get("placement") != placement or route_ev.get("lane") != lane))
    if localish or bad_submit:
        return None, None, ("local_placement" if localish else "invalid_remote_submit")
    after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == node_id]
    sub_fence, sub_att, sub_did = sub_ev.get("fence"), sub_ev.get("attempt"), sub_ev.get("sample_ref")
    if node_id in unknown_submitted_nodes(events):
        return None, None, "unknown_submitted"
    bound_ids = lambda ev: (ev.get("attempt"), ev.get("sample_ref"), ev.get("fence")) == (sub_att, sub_did, sub_fence)
    if any(ev.get("type") == "receipt" and bound_ids(ev) and (ev.get("status") not in ("before_submit_point", "backpressure") or is_needs_human_receipt(ev)) for ev in after):
        if _pending_orca_failed_release_receipt(after, sub_ev) is None and _unsettled_released_orca_failure(after, sub_ev) is None:
            return None, None, "already_collected"
    if any(ev.get("type") in ("release", "reject") and (sub_fence is None or ev.get("fence") in (None, sub_fence)) for ev in after):
        if _unsettled_released_orca_failure(after, sub_ev) is None:
            return None, None, "not_submitted"
    task_id, branch = sub_ev.get("graph") or sub_ev.get("feature"), sub_ev.get("branch")
    if not (exec_local._is_canonical_str(sub_did) and exec_local._is_canonical_str(task_id) and exec_local._is_canonical_str(branch) and exec_local._is_strict_int(sub_att) and sub_att >= 1):
        return None, None, "invalid_remote_submit"
    raw_wt = sub_ev.get("worktree_path")
    return exec_local.ExecutionResult(status="submitted", submitted=True, retryable=False, slot_kept=True, lane=lane, node_id=node_id, task_id=task_id, attempt_id=sub_att, dispatch_id=sub_did, worktree_path=(raw_wt if exec_local._is_canonical_str(raw_wt) else None), base_sha=sub_ev.get("sha"), target_repo_key=sub_ev.get("repo"), node_type=sub_ev.get("node_type"), agent=sub_ev.get("agent"), model=sub_ev.get("model"), effort=sub_ev.get("effort"), launch_model=sub_ev.get("launch_model"), rules_digest=sub_ev.get("rules_digest"), account_handle=sub_ev.get("account"), family=sub_ev.get("family"), fence=sub_fence, branch=branch), placement, None
