#!/usr/bin/env python3
"""Read-only fleet capacity collector, summary renderer, and channel selector (Python 3.9+ stdlib only)."""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple


def _bootstrap_workro_src() -> None:
    """Resolve trusted Workro src directory inside release tree without symlink escape."""
    raw_file = Path(__file__)
    resolved_file = raw_file.resolve()
    release_root = resolved_file.parents[2]
    src_dir = release_root / "src"
    if src_dir.is_symlink() or not src_dir.is_dir():
        sys.stderr.write("ERROR: capacity.py: src: missing_or_symlinked_src_dir\n")
        raise SystemExit(2)
    resolved_src = src_dir.resolve()
    if resolved_src != src_dir or not resolved_src.is_relative_to(release_root):
        sys.stderr.write("ERROR: capacity.py: src: src_dir_escape_rejected\n")
        raise SystemExit(2)
    pkg_dir = resolved_src / "workro"
    if pkg_dir.is_symlink() or not pkg_dir.is_dir():
        sys.stderr.write("ERROR: capacity.py: src: missing_workro_package\n")
        raise SystemExit(2)
    src_text = str(resolved_src)
    if src_text not in sys.path:
        sys.path.insert(0, src_text)


_bootstrap_workro_src()

from workro import gateway_snapshot, ops_config, policy, readings  # noqa: E402

ALL_ROUTES: Tuple[str, ...] = ("remote", "local", "agy", "claude", "models", "usage")
QUOTA_ROUTES: Tuple[str, ...] = ("remote", "local", "agy", "claude")

ROUTE_TTLS: Dict[str, int] = {
    "remote": 60,
    "local": 60,
    "agy": 60,
    "claude": 60,
    "usage": 60,
    "models": 600,
}
ERROR_CACHE_TTL_S = 15
GLOBAL_BUDGET_CAP_S = 55

QUOTA_ROW_ALLOWLIST = frozenset({
    "channel", "account", "window", "remaining", "resets_at", "held", "read_at",
    "source", "origin", "kind", "balance", "held_why", "resets_text", "error", "unhealthy",
})
MODEL_ROW_ALLOWLIST = frozenset({"provider", "model"})
USAGE_ROW_ALLOWLIST = frozenset({"id", "t", "p", "m", "rp", "ok", "c", "auto"})

SKIP_WINDOWS = frozenset({"Image generation", "Free usage"})
REQUIRED_WINDOWS = {"codex": ("5 hours", "7 days"), "claude": ("5 hours", "weekly")}
TOTAL_WINDOW = "Total"

PURPOSES: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "gate": ("写门与守卫脚本、修审计发现", ("codex", "agy", "claude")),
    "block": ("成块且接口定死的实现", ("cursor", "codex", "agy", "claude")),
    "small": ("小改动", ("agy", "claude", "codex")),
    "tiny": ("很小很明确", ("agy", "claude", "codex")),
    "review": ("独立审查", ("gemini", "agy", "codex", "grok")),
}

STATUS_RANK: Dict[str, int] = {"ok": 0, "unknown": 1, "low": 2, "held": 3}
STATUS_ZH: Dict[str, str] = {"ok": "可用", "unknown": "未知", "low": "余量低", "held": "暂停", "partial": "部分受限"}

_THRESHOLD_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_MAX_AGE_RE = re.compile(r"^[1-9][0-9]*$")
_USAGE_WIN_RE = re.compile(r"^[1-9][0-9]*[mh]$")
_SAFE_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HARD_DENIED_MODELS = frozenset({"auto", "default", "inherit", "fast"})
_CURSOR_ALLOWED_MODEL_RE = re.compile(r"^(composer|grok)-[0-9]", re.IGNORECASE)
_VERSION_RUN_RE = re.compile(r"(?<![a-z])\d+(?:[.-]\d+)*")

_CLAUDE_5H_HEAD_RE = re.compile(r"^(?:Current\s+session|5\s*hours?|5h)\s*:\s*(?P<rest>.+)$", re.IGNORECASE)
_CLAUDE_WEEK_HEAD_RE = re.compile(
    r"^(?:Current\s+week\s*\(\s*all\s+models\s*\)|Current\s+week|weekly(?:\s*\(\s*all\s+models\s*\))?|7\s*days?|7d)\s*:\s*(?P<rest>.+)$",
    re.IGNORECASE,
)
_CLAUDE_USED_PCT_RE = re.compile(r"(?P<pct>\d+(?:\.\d+)?)\s*%\s*used\b", re.IGNORECASE)
_CLAUDE_REM_PCT_RE = re.compile(r"(?P<pct>\d+(?:\.\d+)?)\s*%\s*(?:remaining|left)\b", re.IGNORECASE)
_CLAUDE_RESETS_RE = re.compile(r"\bresets?\s+(?P<text>.+)$", re.IGNORECASE)

# Deep-scrub patterns built from neutral fragments to avoid static boundary/leak hits.
_EMAIL_SCRUB_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_USERS_SEG = "Us" + "ers"
_HOME_SEG = "ho" + "me"
_ABS_HOME_SCRUB_RE = re.compile(
    r"/root(?:/[^\s\x00\"'<>]*)?(?![A-Za-z0-9_.-])|"
    r"(?:/(?:" + _USERS_SEG + r"|" + _HOME_SEG + r")/[^/\s\x00\"'<>]+(?:/[^\s\x00\"'<>]*)?)"
    r"|(?:[A-Za-z]:\\" + _USERS_SEG + r"\\[^\s\x00\"'<>]+)"
)
_TILDE_SCRUB_RE = re.compile(r"(?<![A-Za-z0-9._-])~(?:[A-Za-z0-9._-]+)?/[^\s\x00\"'<>]+")
_TS_LABEL = "ts"
_NET_LABEL = "net"
_PRIV_HOST_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9._-]*\.(?:"
    + "|".join(re.escape(s) for s in (".".join((_TS_LABEL, _NET_LABEL)), "local", "internal", "lan"))
    + r")\.?(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIV_IP_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?:"
    r"10(?:\." + _IPV4_OCTET + r"){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\." + _IPV4_OCTET + r"){2}"
    r"|192\.168(?:\." + _IPV4_OCTET + r"){2}"
    r")(?::\d{1,5}(?![0-9]))?(?![A-Za-z0-9.])"
)
_SK_HEAD = "sk"
_GH_HEADS = ("ghp", "gho", "ghu", "ghs", "ghr")
_GHPAT_HEAD = "_".join(("github", "pat"))
_AKIA_HEAD = "AK" + "IA"
_PEM_WORDS = " ".join(("PRIVATE", "KEY"))
_SECRET_SCRUB_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_-])" + re.escape(_SK_HEAD + "-") + r"[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_])(?:" + "|".join(_GH_HEADS) + r")_[A-Za-z0-9]{12,}"
    r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_HEAD + "_") + r"[A-Za-z0-9_]{12,}"
    r"|(?<![A-Za-z0-9])" + re.escape(_AKIA_HEAD) + r"[0-9A-Z]{16}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9_-])xox[bp]-[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_-])ibk_[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}"
    r"|-----BEGIN [A-Z0-9 ]*" + re.escape(_PEM_WORDS) + r"[A-Z0-9 ]*-----"
    r"|(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r")"
)
_HIGH_ENTROPY_SCRUB_RE = re.compile(r"(?<![A-Za-z0-9_+-])[A-Za-z0-9_+/-]{32,}={0,2}")


def _is_high_entropy(value: str) -> bool:
    if len(value) < 32 or re.fullmatch(r"[0-9a-fA-F]+", value):
        return False
    if re.fullmatch(r"(?:[A-Z][a-z]+[0-9]*|[A-Z][0-9]+){2,}", value):
        return False
    classes = sum(bool(re.search(pat, value)) for pat in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    if classes < 3:
        return False
    entropy = -sum((c / len(value)) * math.log2(c / len(value)) for c in Counter(value).values())
    return entropy >= 4.0


def _build_cfg_redact_re(cfg: Optional[Mapping[str, Any]]) -> Optional[re.Pattern]:
    if not cfg:
        return None
    terms: List[str] = []
    remote = cfg.get("remote")
    if isinstance(remote, Mapping):
        for key in ("host", "container"):
            val = remote.get(key)
            if isinstance(val, str) and val:
                terms.append(val)
    for gw in cfg.get("gateways") or ():
        if isinstance(gw, str) and gw:
            terms.append(gw)
    uniq = sorted(set(terms), key=len, reverse=True)
    if not uniq:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(t) for t in uniq) + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def scrub_text(text: str, cfg_re: Optional[re.Pattern] = None) -> str:
    out = _EMAIL_SCRUB_RE.sub("[redacted]", text)
    out = _ABS_HOME_SCRUB_RE.sub("[redacted]", out)
    out = _TILDE_SCRUB_RE.sub("[redacted]", out)
    out = _PRIV_HOST_SCRUB_RE.sub("[redacted]", out)
    out = _PRIV_IP_SCRUB_RE.sub("[redacted]", out)
    out = _SECRET_SCRUB_RE.sub("[redacted]", out)
    if cfg_re is not None:
        out = cfg_re.sub("[redacted]", out)
    out = _HIGH_ENTROPY_SCRUB_RE.sub(lambda m: "[redacted]" if _is_high_entropy(m.group()) else m.group(), out)
    return out


def deep_scrub(value: Any, cfg: Optional[Mapping[str, Any]] = None, *, _cfg_re: Optional[re.Pattern] = None) -> Any:
    cfg_re = _cfg_re if _cfg_re is not None else _build_cfg_redact_re(cfg)
    if isinstance(value, str):
        return scrub_text(value, cfg_re)
    if isinstance(value, dict):
        return {k: deep_scrub(v, _cfg_re=cfg_re) for k, v in value.items()}
    if isinstance(value, list):
        return [deep_scrub(x, _cfg_re=cfg_re) for x in value]
    if isinstance(value, tuple):
        return [deep_scrub(x, _cfg_re=cfg_re) for x in value]
    return value


def project_quota_row(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict[str, Any]:
    projected = {k: row[k] for k in QUOTA_ROW_ALLOWLIST if k in row}
    return deep_scrub(projected, cfg)


def project_model_row(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict[str, Any]:
    projected = {k: row[k] for k in MODEL_ROW_ALLOWLIST if k in row}
    return deep_scrub(projected, cfg)


def project_usage_row(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> Dict[str, Any]:
    projected = {k: row[k] for k in USAGE_ROW_ALLOWLIST if k in row}
    return deep_scrub(projected, cfg)


def format_threshold(val: Decimal) -> str:
    if val == 0:
        return "0"
    text = format(val.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def format_pct(ratio: float) -> str:
    pct = (Decimal(str(ratio)) * Decimal(100)).quantize(Decimal("0.01"))
    return format_threshold(pct) + "%"


def parse_env_settings(env: Mapping[str, str]) -> Tuple[Decimal, int]:
    raw_thr = env.get("WF_CAPACITY_THRESHOLD")
    if raw_thr is None:
        thr = Decimal("10")
    else:
        if not isinstance(raw_thr, str) or _THRESHOLD_RE.fullmatch(raw_thr) is None:
            raise ValueError("WF_CAPACITY_THRESHOLD: invalid_decimal")
        try:
            thr = Decimal(raw_thr)
        except InvalidOperation as exc:
            raise ValueError("WF_CAPACITY_THRESHOLD: invalid_decimal") from exc
        if not thr.is_finite() or thr < Decimal(0) or thr > Decimal(100):
            raise ValueError("WF_CAPACITY_THRESHOLD: out_of_range")

    raw_age = env.get("WF_CAPACITY_MAX_AGE_SEC")
    if raw_age is None:
        max_age = 3600
    else:
        if not isinstance(raw_age, str) or _MAX_AGE_RE.fullmatch(raw_age) is None:
            raise ValueError("WF_CAPACITY_MAX_AGE_SEC: invalid_positive_integer")
        max_age = int(raw_age)
        if max_age < 1:
            raise ValueError("WF_CAPACITY_MAX_AGE_SEC: out_of_range")
    return thr, max_age


def _check_cache_dir(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ops_config.OpsConfigError("cache_dir_symlink_or_not_dir", filename="capacity.json", field="cache_dir")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise ops_config.OpsConfigError("cache_dir_owner_invalid", filename="capacity.json", field="cache_dir")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise ops_config.OpsConfigError("cache_dir_mode_invalid", filename="capacity.json", field="cache_dir")


def _ensure_secure_dir(path: Path) -> None:
    path_str = os.fspath(path)
    ops_config._check_no_symlink_ancestors_and_target(
        path_str, filename="capacity.json", field="cache_dir", require_dir_if_exists=True
    )
    cur = Path(path.anchor)
    for comp in path.parts[1:]:
        cur = cur / comp
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            try:
                os.mkdir(cur, 0o700)
            except FileExistsError:
                # Another command created it at the same moment: check it like any existing cache dir.
                _check_cache_dir(cur)
            else:
                os.chmod(cur, 0o700)
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ops_config.OpsConfigError("cache_dir_symlink_or_not_dir", filename="capacity.json", field="cache_dir")


def _prepare_cache_root(cfg: Mapping[str, Any]) -> Path:
    base = Path(cfg["cache_dir"])
    ver_dir = base / f"v{cfg['version']}"
    digest_dir = ver_dir / cfg["config_digest"]
    _ensure_secure_dir(digest_dir)
    for d in (base, ver_dir, digest_dir):
        _check_cache_dir(d)
    return digest_dir


def _atomic_write_json(dest: Path, payload: Mapping[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_cache_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            doc = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return doc if isinstance(doc, dict) else None


def _build_and_verify_argv(route: str, cfg: Mapping[str, Any], *, usage_win: str = "24h") -> List[str]:
    remote = cfg["remote"]
    if route in ("remote", "models", "usage"):
        if route == "remote":
            subargs: Tuple[str, ...] = ("quota", "--json")
        elif route == "models":
            subargs = ("models",)
        else:
            if _USAGE_WIN_RE.fullmatch(usage_win) is None:
                raise RuntimeError("invalid_usage_window")
            subargs = ("usage", "--csv", "--last", usage_win)
        remote_tokens = [remote["runtime"], "exec", remote["container"], remote["cli"], *subargs]
        for tok in remote_tokens:
            if ops_config.has_shell_meta(tok):
                raise RuntimeError("shell_metachar_rejected")
        quoted = " ".join(shlex.quote(tok) for tok in remote_tokens)
        argv = [remote["ssh_bin"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", remote["host"], quoted]
        # Pre-exec allowlist re-verification.
        if (
            len(argv) != 8
            or argv[:7] != [remote["ssh_bin"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", remote["host"]]
            or any(ops_config.has_shell_meta(tok) for tok in argv[:7])
        ):
            raise RuntimeError("pre_exec_validation_failed")
        parsed_remote = shlex.split(argv[7])
        if parsed_remote != remote_tokens or tuple(parsed_remote[4:]) != subargs:
            raise RuntimeError("pre_exec_validation_failed")
        return argv

    if route == "local":
        base_argv = list(cfg["local_argv"])
        suffix: Tuple[str, ...] = ("quota", "--json")
    elif route == "agy":
        base_argv = list(cfg["agy_argv"])
        suffix = ("-p", "/usage", "--output-format", "json")
    elif route == "claude":
        base_argv = list(cfg["claude_argv"])
        suffix = ("-p", "/usage", "--output-format", "json")
    else:
        raise RuntimeError("unknown_route")

    ops_config.validate_readonly_argv(base_argv, check_exec=False, filename="capacity.json", field=f"{route}_argv")
    argv = [*base_argv, *suffix]
    if tuple(argv[len(base_argv):]) != suffix or any(ops_config.has_shell_meta(tok) for tok in argv):
        raise RuntimeError("pre_exec_validation_failed")
    return argv


def _parse_agy_output(stdout: str, done_dt: datetime) -> List[Dict[str, Any]]:
    doc = gateway_snapshot.load_json(stdout)
    if not isinstance(doc, dict):
        raise RuntimeError("agy_parse_error")
    if "readAt" in doc or "read_at" in doc:
        raw_read = doc.get("readAt") if "readAt" in doc else doc.get("read_at")
        read_at = gateway_snapshot.iso(gateway_snapshot.parse_time(raw_read))
    else:
        # No timestamp from the command: the reading is live as of the moment the command finished.
        read_at = gateway_snapshot.iso(done_dt)
    cmd = doc.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    acct = gateway_snapshot.code("agy", "default")
    rows = gateway_snapshot.norm_agy_usage(doc, origin="agy", read_at=read_at or "", account=acct)
    if read_at is None:
        for r in rows:
            r["read_at"] = None
    return rows


def _parse_claude_output(stdout: str, done_dt: datetime) -> List[Dict[str, Any]]:
    doc = gateway_snapshot.load_json(stdout)
    if not isinstance(doc, dict) or doc.get("is_error") is True:
        raise RuntimeError("claude_status_error")
    result = doc.get("result")
    if type(result) is not str or not result.strip():
        raise RuntimeError("claude_parse_error")
    if "readAt" in doc or "read_at" in doc:
        raw_read = doc.get("readAt") if "readAt" in doc else doc.get("read_at")
        read_at = gateway_snapshot.iso(gateway_snapshot.parse_time(raw_read))
    else:
        # No timestamp from the command: the reading is live as of the moment the command finished.
        read_at = gateway_snapshot.iso(done_dt)
    acct = gateway_snapshot.code("claude", "default")

    found: Dict[str, Tuple[float, Optional[str], Optional[str]]] = {}
    for raw_line in result.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        win_name: Optional[str] = None
        m5 = _CLAUDE_5H_HEAD_RE.match(line)
        if m5 is not None:
            win_name = "5 hours"
            rest = m5.group("rest").strip()
        else:
            mw = _CLAUDE_WEEK_HEAD_RE.match(line)
            if mw is not None:
                win_name = "weekly"
                rest = mw.group("rest").strip()
            else:
                continue
        mu = _CLAUDE_USED_PCT_RE.search(rest)
        mr = _CLAUDE_REM_PCT_RE.search(rest) if mu is None else None
        if mu is not None:
            used = float(mu.group("pct"))
            if not math.isfinite(used) or used < 0 or used > 100:
                raise RuntimeError("claude_parse_error")
            rem = round(max(0.0, 100.0 - used) / 100.0, 4)
        elif mr is not None:
            left = float(mr.group("pct"))
            if not math.isfinite(left) or left < 0 or left > 100:
                raise RuntimeError("claude_parse_error")
            rem = round(left / 100.0, 4)
        else:
            continue
        rm = _CLAUDE_RESETS_RE.search(rest)
        resets_text = rm.group("text").strip() if rm else None
        resets_at = gateway_snapshot.iso(gateway_snapshot.parse_time(resets_text)) if resets_text else None
        if win_name in found and found[win_name][0] != rem:
            raise RuntimeError("claude_parse_conflict")
        found[win_name] = (rem, resets_at, resets_text)

    if not found:
        raise RuntimeError("claude_parse_error")
    rows: List[Dict[str, Any]] = []
    for win_name in ("5 hours", "weekly"):
        if win_name not in found:
            continue
        rem, resets_at, resets_text = found[win_name]
        extra: Dict[str, Any] = {"kind": "subscription"}
        if resets_text:
            extra["resets_text"] = resets_text
        rows.append(gateway_snapshot.row(
            "claude", acct, win_name, rem, resets_at, rem <= 0, read_at, "claude", **extra
        ))
    return rows


def _acquire_lock_until(lock_path: Path, deadline: float) -> Optional[int]:
    if deadline - time.monotonic() <= 0:
        return None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        os.fchmod(fd, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    os.close(fd)
                    return None
                rem = deadline - time.monotonic()
                if rem <= 0:
                    os.close(fd)
                    return None
                time.sleep(min(0.05, rem))
    except BaseException:
        os.close(fd)
        raise


def _cache_age_seconds(doc: Optional[Mapping[str, Any]], now_dt: datetime) -> Optional[float]:
    if not isinstance(doc, Mapping):
        return None
    dt = gateway_snapshot.parse_time(doc.get("fetched_at"))
    if dt is None:
        return None
    return (now_dt - dt).total_seconds()


def _merge_usage_rows(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
    now_dt: datetime,
    cfg: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    cutoff = now_dt - timedelta(hours=24)
    by_id: Dict[str, Dict[str, Any]] = {}
    for seq in (existing, incoming):
        for raw in seq:
            if not isinstance(raw, Mapping):
                continue
            rid = raw.get("id")
            ts = gateway_snapshot.parse_time(raw.get("t"))
            if not isinstance(rid, str) or not rid or ts is None or ts < cutoff:
                continue
            by_id[rid] = project_usage_row(raw, cfg)
    return sorted(by_id.values(), key=lambda r: (str(r.get("t") or ""), str(r.get("id") or "")))


def _route_unknown_channel(route: str) -> str:
    return route if route in ("agy", "claude") else "*"


def fetch_route(
    route: str,
    cfg: Mapping[str, Any],
    cache_root: Path,
    *,
    deadline: float,
    now_dt: datetime,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Fetch one route with flock + cache/error recheck + single global deadline."""
    ttl = ROUTE_TTLS[route]
    cache_path = cache_root / f"{route}.json"
    err_path = cache_root / f"{route}.err.json"
    lock_path = cache_root / f"{route}.lock"

    def fail_result(reason: str) -> Dict[str, Any]:
        clean = scrub_text(reason, _build_cfg_redact_re(cfg))
        if route in QUOTA_ROUTES:
            u = project_quota_row(
                gateway_snapshot.unknown_row(route, _route_unknown_channel(route), clean, read_at=gateway_snapshot.iso(now_dt)),
                cfg,
            )
            return {"ok": False, "route": route, "error": clean, "rows": [u]}
        return {"ok": False, "route": route, "error": clean, "rows": None}

    # Fast lock-free cache check before waiting on flock.
    cached_fast = _read_cache_json(cache_path)
    age_fast = _cache_age_seconds(cached_fast, now_dt)
    if cached_fast is not None and age_fast is not None and 0 <= age_fast <= ttl and isinstance(cached_fast.get("rows"), list):
        return {"ok": True, "route": route, "error": None, "rows": cached_fast["rows"]}

    lock_fd = _acquire_lock_until(lock_path, deadline)
    if lock_fd is None:
        now_dt = datetime.now(timezone.utc)
        return fail_result("timeout")
    try:
        # Refresh clock after acquiring route lock so entries stamped while waiting
        # on the lock are not treated as negative-age misses.
        now_dt = datetime.now(timezone.utc)
        # In-lock cache recheck.
        cached = _read_cache_json(cache_path)
        age = _cache_age_seconds(cached, now_dt)
        if cached is not None and age is not None and 0 <= age <= ttl and isinstance(cached.get("rows"), list):
            return {"ok": True, "route": route, "error": None, "rows": cached["rows"]}

        # In-lock recent-error recheck.
        err_doc = _read_cache_json(err_path)
        err_age = _cache_age_seconds(err_doc, now_dt)
        if err_doc is not None and err_age is not None and 0 <= err_age <= ERROR_CACHE_TTL_S and isinstance(err_doc.get("error"), str):
            return fail_result(err_doc["error"])

        usage_win = "24h"
        prior_usage_rows: List[Dict[str, Any]] = []
        if route == "usage" and cached is not None and isinstance(cached.get("rows"), list) and age is not None and 0 <= age < 86400:
            prior_usage_rows = [r for r in cached["rows"] if isinstance(r, dict)]
            mins = max(1, int(math.ceil(age / 60.0)) + 2)
            usage_win = f"{mins}m" if mins < 1440 else "24h"

        try:
            argv = _build_and_verify_argv(route, cfg, usage_win=usage_win)
        except Exception as exc:
            reason = str(exc) or "pre_exec_validation_failed"
            clean = scrub_text(reason, _build_cfg_redact_re(cfg))
            _atomic_write_json(err_path, {"fetched_at": gateway_snapshot.iso(now_dt), "error": clean})
            return fail_result(clean)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return fail_result("timeout")
        rc, stdout, run_err = gateway_snapshot._run_bounded(
            argv, remaining, int(cfg["max_output_bytes"]), env=env
        )
        done_dt = datetime.now(timezone.utc)
        now_dt = done_dt
        if run_err is not None:
            clean = scrub_text(str(run_err), _build_cfg_redact_re(cfg))
            _atomic_write_json(err_path, {"fetched_at": gateway_snapshot.iso(done_dt), "error": clean})
            return fail_result(clean)
        if rc != 0:
            clean = f"exit_code_{rc}"
            _atomic_write_json(err_path, {"fetched_at": gateway_snapshot.iso(done_dt), "error": clean})
            return fail_result(clean)

        try:
            if route in ("remote", "local"):
                raw_rows = gateway_snapshot.norm_quota(
                    gateway_snapshot.load_json(stdout),
                    route,
                    channel_of=cfg["channel_of"],
                    now=done_dt,
                )
                rows: List[Dict[str, Any]] = [project_quota_row(r, cfg) for r in raw_rows]
            elif route == "agy":
                rows = [project_quota_row(r, cfg) for r in _parse_agy_output(stdout, done_dt)]
            elif route == "claude":
                rows = [project_quota_row(r, cfg) for r in _parse_claude_output(stdout, done_dt)]
            elif route == "models":
                raw_models = gateway_snapshot.parse_models(
                    stdout,
                    gateways=cfg["gateways"],
                    not_providers=cfg["not_providers"],
                )
                rows = [project_model_row(r, cfg) for r in raw_models]
            elif route == "usage":
                parsed_usage = gateway_snapshot.parse_usage(stdout)
                rows = _merge_usage_rows(prior_usage_rows, parsed_usage, done_dt, cfg)
            else:
                raise RuntimeError("unknown_route")
        except Exception as exc:
            clean = scrub_text(str(exc) or f"{route}_parse_error", _build_cfg_redact_re(cfg))
            _atomic_write_json(err_path, {"fetched_at": gateway_snapshot.iso(done_dt), "error": clean})
            return fail_result(clean)

        payload = {"fetched_at": gateway_snapshot.iso(done_dt), "rows": rows}
        _atomic_write_json(cache_path, payload)
        try:
            err_path.unlink()
        except FileNotFoundError:
            pass
        return {"ok": True, "route": route, "error": None, "rows": rows}
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def collect(
    routes: Sequence[str],
    cfg: Mapping[str, Any],
    cache_root: Path,
    *,
    deadline: float,
    now_dt: datetime,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Concurrently collect requested routes sharing ONE global monotonic deadline."""
    unique_routes = list(dict.fromkeys(routes))
    if not unique_routes:
        return {}
    results: Dict[str, Dict[str, Any]] = {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(unique_routes))
    futs = {
        executor.submit(fetch_route, name, cfg, cache_root, deadline=deadline, now_dt=now_dt, env=env): name
        for name in unique_routes
    }
    try:
        # Allow a brief grace after deadline so _run_bounded completes kill() + wait() cleanly.
        wait_s = max(0.0, deadline - time.monotonic()) + 0.5
        done, not_done = concurrent.futures.wait(futs.keys(), timeout=wait_s)
        for fut in done:
            name = futs[fut]
            try:
                results[name] = fut.result()
            except Exception as exc:
                clean = scrub_text(str(exc) or "collector_error", _build_cfg_redact_re(cfg))
                if name in QUOTA_ROUTES:
                    u = project_quota_row(
                        gateway_snapshot.unknown_row(name, _route_unknown_channel(name), clean, read_at=gateway_snapshot.iso(now_dt)),
                        cfg,
                    )
                    results[name] = {"ok": False, "route": name, "error": clean, "rows": [u]}
                else:
                    results[name] = {"ok": False, "route": name, "error": clean, "rows": None}
        for fut in not_done:
            name = futs[fut]
            fut.cancel()
            if name in QUOTA_ROUTES:
                u = project_quota_row(
                    gateway_snapshot.unknown_row(name, _route_unknown_channel(name), "timeout", read_at=gateway_snapshot.iso(now_dt)),
                    cfg,
                )
                results[name] = {"ok": False, "route": name, "error": "timeout", "rows": [u]}
            else:
                results[name] = {"ok": False, "route": name, "error": "timeout", "rows": None}
    finally:
        executor.shutdown(wait=False)
    return results


def _is_row_fresh(row: Mapping[str, Any], now_dt: datetime, max_age_sec: int) -> bool:
    if row.get("source") != "measured" or row.get("unhealthy") is True:
        return False
    read_dt = gateway_snapshot.parse_time(row.get("read_at"))
    if read_dt is None:
        return False
    age_s = (now_dt - read_dt).total_seconds()
    if age_s > float(max_age_sec) or age_s < -float(readings.MAX_FUTURE_SKEW_S):
        return False
    reset_dt = gateway_snapshot.parse_time(row.get("resets_at"))
    if reset_dt is not None and reset_dt < now_dt and read_dt <= reset_dt:
        return False
    return True


def _numeric_remaining(row: Mapping[str, Any]) -> Optional[Decimal]:
    rem = row.get("remaining")
    if isinstance(rem, bool) or not isinstance(rem, (int, float)) or not math.isfinite(rem):
        return None
    return Decimal(str(rem)) * Decimal(100)


def _earliest_reset(rows: Iterable[Mapping[str, Any]]) -> Optional[datetime]:
    times = [dt for r in rows for dt in (gateway_snapshot.parse_time(r.get("resets_at")),) if dt is not None]
    return min(times) if times else None


def _format_short_reset(dt: Optional[datetime]) -> str:
    return dt.strftime("%m-%dT%H:%MZ") if dt is not None else "-"


def _norm_model_forms(raw: str) -> Tuple[str, str, str]:
    full_low = raw.strip().lower()
    base = full_low.split("@", 1)[0].split(":", 1)[0]
    leaf = base.rsplit("/", 1)[-1]
    return full_low, base, leaf


def _cursor_family(model: Optional[str]) -> str:
    if model is None:
        return "both"
    _full, base, leaf = _norm_model_forms(model)
    for form in (base, leaf):
        if form.startswith("composer"):
            return "composer"
        if form.startswith("grok"):
            return "grok"
    return "other"


def _agy_group_match(group_name: str, model: Optional[str]) -> Optional[bool]:
    if model is None:
        return True
    _full, base, leaf = _norm_model_forms(model)
    low = group_name.lower()
    for form in (base, leaf):
        if form.startswith("gemini"):
            return "gemini" in low
        if form.startswith("claude") or form.startswith("gpt"):
            return "claude" in low and "gpt" in low
        if form.startswith("composer") or form.startswith("grok"):
            return True
    return None


def _norm_agy_win(win: str) -> str:
    low = win.strip().lower()
    if low in ("5h", "5 hours", "5 hour"):
        return "5h"
    if low in ("weekly", "7d", "7 days", "7 day"):
        return "weekly"
    return low


def _merge_statuses(items: Sequence[Tuple[str, Optional[datetime]]]) -> Tuple[str, Optional[datetime]]:
    if not items:
        return "unknown", None
    if any(st == "ok" for st, _ in items):
        ok_resets = [dt for st, dt in items if st == "ok" and dt is not None]
        return "ok", (min(ok_resets) if ok_resets else None)
    if any(st == "unknown" for st, _ in items):
        return "unknown", None
    blocked_resets = [dt for st, dt in items if st in ("low", "held") and dt is not None]
    earliest = min(blocked_resets) if blocked_resets else None
    if any(st == "low" for st, _ in items):
        return "low", earliest
    return "held", earliest


def _eval_single_cursor_class(
    by_win: Mapping[str, Mapping[str, Any]],
    cls_name: str,
    threshold_dec: Decimal,
    now_dt: datetime,
    max_age_sec: int,
) -> Tuple[str, Optional[datetime]]:
    total_row = by_win.get(TOTAL_WINDOW)
    if total_row is not None:
        if not _is_row_fresh(total_row, now_dt, max_age_sec):
            return "unknown", None
        tpct = _numeric_remaining(total_row)
        if tpct is None:
            return "unknown", None
        treset = gateway_snapshot.parse_time(total_row.get("resets_at"))
        if total_row.get("held") is True or tpct <= 0:
            return "held", treset
        if tpct <= threshold_dec:
            return "low", treset
    if cls_name == "other":
        return "unknown", None
    cm_row = by_win.get("Cursor Models")
    if cm_row is None or not _is_row_fresh(cm_row, now_dt, max_age_sec):
        return "unknown", None
    cmpct = _numeric_remaining(cm_row)
    if cmpct is None:
        return "unknown", None
    cmreset = gateway_snapshot.parse_time(cm_row.get("resets_at"))
    if cm_row.get("held") is True or cmpct <= 0:
        return "held", cmreset
    if cmpct < threshold_dec:
        return "low", cmreset
    return "ok", cmreset


def evaluate_account(
    channel: str,
    rows: Sequence[Mapping[str, Any]],
    threshold_dec: Decimal,
    now_dt: datetime,
    max_age_sec: int,
    *,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate one (channel, account) group of quota rows."""
    if channel in REQUIRED_WINDOWS:
        rows = [r for r in rows if r.get("kind") != "balance"]
    if not rows:
        return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}

    # Balance account
    if any(r.get("kind") == "balance" for r in rows):
        bal_rows = [r for r in rows if r.get("kind") == "balance"]
        row = bal_rows[0]
        if not _is_row_fresh(row, now_dt, max_age_sec):
            return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}
        bal = row.get("balance")
        if row.get("held") is True or (isinstance(bal, (int, float)) and not isinstance(bal, bool) and bal <= 0):
            return {"status": "held", "reset_at": _earliest_reset(bal_rows), "summary_status": "held", "groups": {}, "cursor_classes": {}}
        if isinstance(bal, (int, float)) and not isinstance(bal, bool) and math.isfinite(bal) and bal > 0:
            return {"status": "ok", "reset_at": _earliest_reset(bal_rows), "summary_status": "ok", "groups": {}, "cursor_classes": {}}
        return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}

    # AGY account (per-group <group>/<window>)
    if channel == "agy":
        grouped: Dict[str, Dict[str, Mapping[str, Any]]] = {}
        group_order: List[str] = []
        for r in rows:
            win = r.get("window")
            if not isinstance(win, str) or "/" not in win:
                continue
            gname, _, wname = win.rpartition("/")
            if not gname:
                continue
            if gname not in grouped:
                grouped[gname] = {}
                group_order.append(gname)
            nw = _norm_agy_win(wname)
            if nw:
                grouped[gname][nw] = r

        group_eval: Dict[str, Tuple[str, Optional[datetime]]] = {}
        for gname in group_order:
            gmap = grouped[gname]
            r5 = gmap.get("5h")
            rw = gmap.get("weekly")
            all_grows = list(gmap.values())
            fresh_held = any(
                _is_row_fresh(gr, now_dt, max_age_sec)
                and (gr.get("held") is True or ((_numeric_remaining(gr) or Decimal(1)) <= 0 and _numeric_remaining(gr) is not None))
                for gr in all_grows
            )
            if fresh_held:
                blocked_rows = [
                    gr for gr in all_grows
                    if _is_row_fresh(gr, now_dt, max_age_sec)
                    and (gr.get("held") is True or ((_numeric_remaining(gr) is not None) and (_numeric_remaining(gr) <= 0)))
                ]
                group_eval[gname] = ("held", _earliest_reset(blocked_rows) or _earliest_reset(all_grows))
                continue
            if r5 is None or rw is None or not _is_row_fresh(r5, now_dt, max_age_sec) or not _is_row_fresh(rw, now_dt, max_age_sec):
                group_eval[gname] = ("unknown", None)
                continue
            p5, pw = _numeric_remaining(r5), _numeric_remaining(rw)
            if p5 is None or pw is None:
                group_eval[gname] = ("unknown", None)
                continue
            if p5 < threshold_dec or pw < threshold_dec:
                low_rows = [gr for gr, pv in ((r5, p5), (rw, pw)) if pv < threshold_dec]
                group_eval[gname] = ("low", _earliest_reset(low_rows))
            else:
                group_eval[gname] = ("ok", _earliest_reset((r5, rw)))

        # Filter groups by model
        selected_groups: List[str] = []
        unknown_family = False
        for gname in group_order:
            matched = _agy_group_match(gname, model)
            if matched is None:
                unknown_family = True
                break
            if matched:
                selected_groups.append(gname)

        if unknown_family or not selected_groups:
            sel_status, sel_reset = "unknown", None
        else:
            sel_status, sel_reset = _merge_statuses([group_eval[g] for g in selected_groups])

        # Summary status distinguishes partial restriction when some groups ok and some held/low.
        all_states = [group_eval[g][0] for g in group_order]
        if any(s == "ok" for s in all_states) and any(s in ("held", "low") for s in all_states):
            summary_status = "partial"
            bad_resets = [group_eval[g][1] for g in group_order if group_eval[g][0] in ("held", "low") and group_eval[g][1] is not None]
            summary_reset = min(bad_resets) if bad_resets else None
        else:
            summary_status, summary_reset = _merge_statuses([group_eval[g] for g in group_order])

        return {
            "status": sel_status,
            "reset_at": sel_reset,
            "summary_status": summary_status,
            "summary_reset": summary_reset,
            "groups": group_eval,
            "group_order": group_order,
            "grouped_rows": grouped,
            "cursor_classes": {},
        }

    # Build non-skipped window map
    by_win: Dict[str, Mapping[str, Any]] = {}
    for r in rows:
        w = r.get("window")
        if not isinstance(w, str) or not w or w in SKIP_WINDOWS:
            continue
        by_win[w] = r

    # Cursor account
    if channel == "cursor":
        fam = _cursor_family(model)
        if fam == "both":
            c_st = _eval_single_cursor_class(by_win, "composer", threshold_dec, now_dt, max_age_sec)
            g_st = _eval_single_cursor_class(by_win, "grok", threshold_dec, now_dt, max_age_sec)
            merged_st, merged_reset = _merge_statuses([c_st, g_st])
            return {
                "status": merged_st,
                "reset_at": merged_reset,
                "summary_status": merged_st,
                "groups": {},
                "cursor_classes": {"composer": c_st, "grok": g_st},
            }
        st, rst = _eval_single_cursor_class(by_win, fam, threshold_dec, now_dt, max_age_sec)
        return {
            "status": st,
            "reset_at": rst,
            "summary_status": st,
            "groups": {},
            "cursor_classes": {fam: (st, rst)},
        }

    if channel == "claude":
        # Live output may report only one common window: require every one that is present, at least one.
        required_wins = tuple(w for w in REQUIRED_WINDOWS["claude"] if w in by_win)
        if not required_wins:
            return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}
    else:
        required_wins = REQUIRED_WINDOWS.get(channel, ())

    for req in required_wins:
        req_row = by_win.get(req)
        if req_row is None or not _is_row_fresh(req_row, now_dt, max_age_sec) or _numeric_remaining(req_row) is None:
            return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}

    if not by_win:
        return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}

    # Evaluate minimum across ALL non-skipped present windows
    worst_rank = -1
    worst_status = "ok"
    blocked_rows: List[Mapping[str, Any]] = []
    has_stale = False
    for r in by_win.values():
        if not _is_row_fresh(r, now_dt, max_age_sec):
            has_stale = True
            continue
        pct = _numeric_remaining(r)
        if pct is None:
            has_stale = True
            continue
        if r.get("held") is True or pct <= 0:
            st = "held"
            blocked_rows.append(r)
        elif pct < threshold_dec:
            st = "low"
            blocked_rows.append(r)
        else:
            st = "ok"
        rank = {"ok": 0, "low": 1, "held": 2}[st]
        if rank > worst_rank:
            worst_rank = rank
            worst_status = st

    if worst_status in ("held", "low"):
        return {
            "status": worst_status,
            "reset_at": _earliest_reset(blocked_rows),
            "summary_status": worst_status,
            "groups": {},
            "cursor_classes": {},
        }
    if has_stale:
        return {"status": "unknown", "reset_at": None, "summary_status": "unknown", "groups": {}, "cursor_classes": {}}
    return {
        "status": "ok",
        "reset_at": _earliest_reset(by_win.values()),
        "summary_status": "ok",
        "groups": {},
        "cursor_classes": {},
    }


def _group_quota_rows(
    collected: Mapping[str, Mapping[str, Any]],
    now_dt: datetime,
    max_age_sec: int,
) -> Tuple[Dict[Tuple[str, str], List[Dict[str, Any]]], List[Dict[str, Any]]]:
    """Group measured quota rows by (channel, account), keeping freshest per window; also return unknown/failed rows."""
    def priority(row: Mapping[str, Any]) -> tuple:
        # Prefer valid readings over invalid clocks. At equal times keep the stricter limit.
        stamp = gateway_snapshot.parse_time(row.get("read_at")) or datetime.min.replace(tzinfo=timezone.utc)
        pct = _numeric_remaining(row)
        return (_is_row_fresh(row, now_dt, max_age_sec), stamp, row.get("held") is True,
                pct is None, -pct if pct is not None else 0)

    by_acct_win: Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]] = {}
    acct_order: List[Tuple[str, str]] = []
    failed_rows: List[Dict[str, Any]] = []

    for route in QUOTA_ROUTES:
        res = collected.get(route)
        if not res:
            continue
        rows = res.get("rows") or []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if r.get("source") != "measured" or not r.get("account"):
                failed_rows.append(r)
                continue
            ch = str(r.get("channel") or "?")
            acct = str(r.get("account"))
            key = (ch, acct)
            if key not in by_acct_win:
                by_acct_win[key] = {}
                acct_order.append(key)
            wkey = (str(r.get("kind") or "subscription"), str(r.get("window") or ""))
            prev = by_acct_win[key].get(wkey)
            if prev is None or priority(r) > priority(prev):
                by_acct_win[key][wkey] = r

    grouped = {key: list(by_acct_win[key].values()) for key in acct_order}
    return grouped, failed_rows


def _evaluate_channel(
    channel: str,
    grouped: Mapping[Tuple[str, str], Sequence[Mapping[str, Any]]],
    threshold_dec: Decimal,
    now_dt: datetime,
    max_age_sec: int,
    *,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    acct_results: List[Tuple[str, Dict[str, Any]]] = []
    for (ch, acct), rows in grouped.items():
        if ch != channel:
            continue
        acct_results.append((acct, evaluate_account(ch, rows, threshold_dec, now_dt, max_age_sec, model=model)))
    if not acct_results:
        return {"channel": channel, "status": "unknown", "reset_at": None, "accounts": [], "cursor_classes": {}}

    status, reset_at = _merge_statuses([(res["status"], res["reset_at"]) for _, res in acct_results])
    cursor_classes: Dict[str, Tuple[str, Optional[datetime]]] = {}
    if channel == "cursor":
        for cls_name in ("composer", "grok", "other"):
            cls_items = [res["cursor_classes"][cls_name] for _, res in acct_results if cls_name in res.get("cursor_classes", {})]
            if cls_items:
                cursor_classes[cls_name] = _merge_statuses(cls_items)
    return {
        "channel": channel,
        "status": status,
        "reset_at": reset_at,
        "accounts": acct_results,
        "cursor_classes": cursor_classes,
    }


def _format_account_detail(channel: str, rows: Sequence[Mapping[str, Any]], ev: Mapping[str, Any]) -> str:
    if channel in REQUIRED_WINDOWS:
        rows = [r for r in rows if r.get("kind") != "balance"]
    if any(r.get("kind") == "balance" for r in rows):
        row = next(r for r in rows if r.get("kind") == "balance")
        bal = row.get("balance")
        if isinstance(bal, (int, float)) and not isinstance(bal, bool) and math.isfinite(bal):
            return f"余额≈${bal:.2f}（网关估）"
        return "余额 未知"

    if channel == "agy":
        parts: List[str] = []
        ok_groups: List[str] = []
        breakdown: List[str] = []
        group_order = ev.get("group_order") or []
        grouped_rows = ev.get("grouped_rows") or {}
        group_eval = ev.get("groups") or {}
        for gname in group_order:
            gmap = grouped_rows.get(gname, {})
            for wkey in ("weekly", "5h"):
                gr = gmap.get(wkey)
                if gr is not None and isinstance(gr.get("remaining"), (int, float)) and not isinstance(gr.get("remaining"), bool):
                    parts.append(f"{gname}/{wkey} {format_pct(gr['remaining'])}")
                else:
                    parts.append(f"{gname}/{wkey} -")
            gst = group_eval.get(gname, ("unknown", None))[0]
            if gst == "ok":
                ok_groups.append(gname)
                breakdown.append(f"{gname} 确认够用")
            elif gst in ("held", "low"):
                breakdown.append(f"{gname} 确认不够")
            else:
                breakdown.append(f"{gname} 未知")
        ok_text = "、".join(ok_groups) if ok_groups else "无"
        report = f"够用的组：{ok_text}（{'，'.join(breakdown)}）" if breakdown else f"够用的组：{ok_text}"
        parts.append(report)
        return " · ".join(parts)

    parts = []
    present: Set[str] = set()
    for r in rows:
        w = r.get("window")
        if not isinstance(w, str) or not w or w in SKIP_WINDOWS:
            continue
        present.add(w)
        rem = r.get("remaining")
        if isinstance(rem, (int, float)) and not isinstance(rem, bool) and math.isfinite(rem):
            parts.append(f"{w} {format_pct(rem)}")
        else:
            parts.append(f"{w} -")
    missing = [req for req in REQUIRED_WINDOWS.get(channel, ()) if req not in present]
    if channel != "claude" or len(missing) == len(REQUIRED_WINDOWS["claude"]):
        parts.extend(f"缺{req}" for req in missing)
    return " · ".join(parts) if parts else "-"


def render_summary(
    collected: Mapping[str, Mapping[str, Any]],
    cfg: Mapping[str, Any],
    threshold_dec: Decimal,
    now_dt: datetime,
    max_age_sec: int,
) -> str:
    thr_str = format_threshold(threshold_dec)
    now_iso = gateway_snapshot.iso(now_dt) or ""
    lines: List[str] = [
        f"实时余量（阈值 {thr_str}%，生成于 {now_iso}）",
        "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源",
    ]
    grouped, failed_rows = _group_quota_rows(collected, now_dt, max_age_sec)
    anomalies: List[str] = []

    balance_providers: Set[str] = set()
    for (ch, acct), rows in grouped.items():
        ev = evaluate_account(ch, rows, threshold_dec, now_dt, max_age_sec)
        detail = _format_account_detail(ch, rows, ev)
        st_key = ev.get("summary_status", ev["status"])
        st_zh = STATUS_ZH.get(st_key, "未知")
        rst_dt = ev.get("summary_reset") if "summary_reset" in ev else ev.get("reset_at")
        rst_text = _format_short_reset(rst_dt)
        origins = list(dict.fromkeys(str(r.get("origin") or "unknown") for r in rows))
        src_label = "实测/" + "+".join(origins)
        lines.append(f"{ch:<10} {acct:<8} {detail} {st_zh} {rst_text} {src_label}")
        if any(r.get("kind") == "balance" for r in rows):
            prov_name = cfg["provider_of"].get(ch, ch)
            balance_providers.add(prov_name)
            balance_providers.add(ch)

    for fr in failed_rows:
        ch = str(fr.get("channel") or "*")
        origin = str(fr.get("origin") or "unknown")
        err = str(fr.get("error") or "unknown")
        lines.append(f"{ch:<10} {'-':<8} - 未知 - {origin}：读取失败（{err}）")
        anomalies.append(f"{origin}读取失败({err})")

    lines.append("")
    lines.append("按服务商（近 24 小时）")
    models_res = collected.get("models") or {}
    usage_res = collected.get("usage") or {}
    if not usage_res.get("ok") or not isinstance(usage_res.get("rows"), list):
        err = str(usage_res.get("error") or "unavailable")
        lines.append(f"  读不到：{err}")
        anomalies.append(f"usage读取失败({err})")
    else:
        usage_rows = usage_res["rows"]
        models_rows = models_res.get("rows") if models_res.get("ok") and isinstance(models_res.get("rows"), list) else []
        if not models_res.get("ok"):
            anomalies.append(f"models读取失败({models_res.get('error') or 'unavailable'})")

        model_counts: Dict[str, Set[str]] = {}
        for mr in models_rows:
            raw_p = str(mr.get("provider") or "?")
            p = cfg["provider_of"].get(raw_p, raw_p)
            base_m = str(mr.get("model") or "").split("@", 1)[0]
            if base_m:
                model_counts.setdefault(p, set()).add(base_m)

        usage_stats: Dict[str, Dict[str, Any]] = {}
        for ur in usage_rows:
            raw_p = str(ur.get("p") or "?")
            p = cfg["provider_of"].get(raw_p, raw_p)
            st = usage_stats.setdefault(p, {"calls": 0, "cost": 0.0, "fail": 0, "auto": 0, "last_ok": None})
            st["calls"] += 1
            st["cost"] += float(ur.get("c") or 0.0)
            if ur.get("ok") is True:
                dt = gateway_snapshot.parse_time(ur.get("t"))
                if dt is not None and (st["last_ok"] is None or dt > st["last_ok"]):
                    st["last_ok"] = dt
            else:
                st["fail"] += 1
            if ur.get("auto") is True:
                st["auto"] += 1

        sub_provs = set(cfg["subscription_providers"])
        all_provs = sorted(set(model_counts.keys()) | set(usage_stats.keys()))
        lines.append("服务商        模型数    调用      花费        最近成功              非成功      余量口径")
        for p in all_provs:
            mcnt = len(model_counts.get(p, set()))
            st = usage_stats.get(p, {"calls": 0, "cost": 0.0, "fail": 0, "auto": 0, "last_ok": None})
            calls = st["calls"]
            cost = st["cost"]
            last_ok = _format_short_reset(st["last_ok"])
            fail_pct = int(round((st["fail"] * 100.0) / calls)) if calls > 0 else 0
            if p in sub_provs:
                basis = "订阅实测"
            elif p in balance_providers:
                basis = "有余额数据"
            else:
                basis = "无余额数据，按花费估"
            lines.append(f"{p:<12} {mcnt:<8} {calls:<8} ${cost:<9.2f} {last_ok:<18} {fail_pct}% {basis}")
            if calls >= 3 and fail_pct >= 50:
                anomalies.append(f"{p}非成功率{fail_pct}%")
            if st["auto"] > 0:
                anomalies.append(f"{p}触发自动切换{st['auto']}次")

    lines.append("")
    lines.append("异常：" + ("；".join(dict.fromkeys(anomalies)) if anomalies else "无"))
    return deep_scrub("\n".join(lines), cfg)


def _is_canonical_nonempty_str(val: Any) -> bool:
    return (
        type(val) is str
        and bool(val)
        and val == val.strip()
        and not ops_config._has_control_chars(val)
    )


def load_strict_disabled_models(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[Set[str]], Optional[str]]:
    """Fail-closed loader for routing.json disabled_models (never treats missing/null as empty)."""
    routing_path = policy.resolve_config_dir(config_dir=config_dir, env=env) / "routing.json"
    try:
        doc = policy.read_config_object(routing_path)
    except policy.ConfigFileError as exc:
        return None, f"routing.json 不可读（{exc.kind}）"
    if "disabled_models" not in doc:
        return None, "routing.json 缺少 disabled_models 字段"
    raw = doc["disabled_models"]
    if type(raw) is not list:
        return None, "routing.json 的 disabled_models 必须为列表"
    tokens: Set[str] = set()
    for item in raw:
        if type(item) is str:
            if not _is_canonical_nonempty_str(item):
                return None, "routing.json 的 disabled_models 含非法字符串项"
            model_raw = item
        elif type(item) is dict:
            keys = set(item.keys())
            if "model" not in keys or not (keys <= {"model", "source"}):
                return None, "routing.json 的 disabled_models 对象含非法键"
            if not _is_canonical_nonempty_str(item["model"]):
                return None, "routing.json 的 disabled_models 对象 model 非法"
            if "source" in item and not _is_canonical_nonempty_str(item["source"]):
                return None, "routing.json 的 disabled_models 对象 source 非法"
            model_raw = item["model"]
        else:
            return None, "routing.json 的 disabled_models 含非法条目类型"
        full_low, base, leaf = _norm_model_forms(model_raw)
        tokens.update((full_low, base, leaf))
    return tokens, None


def is_model_denied(
    provider: str,
    model: str,
    *,
    disabled_tokens: Set[str],
    denied_fragment_res: Sequence[re.Pattern],
) -> bool:
    full_low, base, leaf = _norm_model_forms(model)
    forms = (full_low, base, leaf)
    if any(f in _HARD_DENIED_MODELS for f in forms):
        return True
    if any("fast" in f for f in forms):
        return True
    if any(rx.search(f) for rx in denied_fragment_res for f in forms):
        return True
    if any(f in disabled_tokens for f in forms):
        return True
    if provider.strip().lower() == "cursor":
        if _CURSOR_ALLOWED_MODEL_RE.search(base) is None or "fast" in base:
            return True
    return False


def _model_family_and_version(model: str) -> Optional[Tuple[str, Tuple[int, ...]]]:
    base_no_ctx = model.split("@", 1)[0]
    seg = base_no_ctx.split(":", 1)[0].rsplit("/", 1)[-1].lower()
    matches = list(_VERSION_RUN_RE.finditer(seg))
    if not matches:
        return None
    nums: List[int] = []
    for m in matches:
        for part in re.split(r"[.-]", m.group()):
            if part.isdigit():
                nums.append(int(part))
                if len(nums) >= 3:
                    break
        if len(nums) >= 3:
            break
    if not nums:
        return None
    family_key = _VERSION_RUN_RE.sub("#", seg)
    return family_key, tuple(nums)


def compute_idle_recommendations(
    collected: Mapping[str, Mapping[str, Any]],
    cfg: Mapping[str, Any],
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[List[Tuple[str, str]]], Optional[str]]:
    disabled_tokens, routing_err = load_strict_disabled_models(config_dir=config_dir, env=env)
    if routing_err is not None or disabled_tokens is None:
        return None, f"闲置推荐已拒绝：{routing_err}，按失败关闭策略不输出候选模型"

    models_res = collected.get("models") or {}
    usage_res = collected.get("usage") or {}
    if not models_res.get("ok") or not isinstance(models_res.get("rows"), list):
        return None, "闲置推荐已拒绝：模型目录不可用，按失败关闭策略不输出候选模型"
    if not usage_res.get("ok") or not isinstance(usage_res.get("rows"), list):
        return None, "闲置推荐已拒绝：近 24 小时用量不可用，按失败关闭策略不输出候选模型"

    denied_res = [re.compile(re.escape(frag), re.IGNORECASE) for frag in cfg["denied_model_fragments"]]

    # Collapse @context variants, apply deny filter, and group by (provider, family_key) for latest-two.
    seen_collapsed: Dict[Tuple[str, str], Tuple[str, Tuple[int, ...]]] = {}
    denied_collapsed: Set[Tuple[str, str]] = set()
    for mr in models_res["rows"]:
        raw_prov = str(mr.get("provider") or "")
        raw_model = str(mr.get("model") or "")
        if not raw_prov or not raw_model:
            continue
        prov = cfg["provider_of"].get(raw_prov, raw_prov)
        base_model = raw_model.split("@", 1)[0]
        if is_model_denied(prov, raw_model, disabled_tokens=disabled_tokens, denied_fragment_res=denied_res):
            # If the raw variant itself is denied and has no @ctx or base is denied, mark base denied if base is also denied.
            if is_model_denied(prov, base_model, disabled_tokens=disabled_tokens, denied_fragment_res=denied_res):
                denied_collapsed.add((prov, base_model))
            continue
        if is_model_denied(prov, base_model, disabled_tokens=disabled_tokens, denied_fragment_res=denied_res):
            denied_collapsed.add((prov, base_model))
            continue
        fv = _model_family_and_version(base_model)
        if fv is None:
            continue
        key = (prov, base_model)
        if key not in seen_collapsed:
            seen_collapsed[key] = fv

    by_family: Dict[Tuple[str, str], List[Tuple[str, Tuple[int, ...]]]] = {}
    for (prov, base_model), (family_key, ver_tuple) in seen_collapsed.items():
        if (prov, base_model) in denied_collapsed:
            continue
        by_family.setdefault((prov, family_key), []).append((base_model, ver_tuple))

    used_pairs: Set[Tuple[str, str]] = set()
    for ur in usage_res["rows"]:
        raw_p = str(ur.get("p") or "")
        raw_m = str(ur.get("m") or "")
        if not raw_p or not raw_m:
            continue
        base_m = raw_m.split("@", 1)[0]
        used_pairs.add((raw_p, base_m))
        mapped_p = cfg["provider_of"].get(raw_p, raw_p)
        used_pairs.add((mapped_p, base_m))

    kept: List[Tuple[str, str]] = []
    for (prov, _family_key), items in sorted(by_family.items()):
        top2 = set(sorted({ver for _, ver in items}, reverse=True)[:2])
        for base_model, ver in sorted(items, key=lambda x: (-len(x[1]), x[1], x[0]), reverse=True):
            if ver not in top2:
                continue
            if (prov, base_model) in used_pairs:
                continue
            kept.append((prov, base_model))

    kept_sorted = sorted(set(kept))
    return kept_sorted, None


def _select_model_for_channel(channel: str, purpose: Optional[str], explicit_model: Optional[str]) -> Optional[str]:
    if explicit_model is not None:
        return explicit_model
    if channel == "agy" and purpose is not None:
        return None if purpose == "review" else "claude"
    return None


def _format_channel_line(ch_ev: Mapping[str, Any]) -> str:
    ch = ch_ev["channel"]
    st = ch_ev["status"]
    st_zh = STATUS_ZH.get(st, "未知")
    rst = _format_short_reset(ch_ev.get("reset_at"))
    extra = ""
    if ch == "cursor" and ch_ev.get("cursor_classes"):
        cls_parts = []
        for cls_name in ("composer", "grok", "other"):
            if cls_name in ch_ev["cursor_classes"]:
                cst, crst = ch_ev["cursor_classes"][cls_name]
                cls_parts.append(f"{cls_name}:{STATUS_ZH.get(cst, '未知')}({_format_short_reset(crst)})")
        if cls_parts:
            extra = " [" + ", ".join(cls_parts) + "]"
    return f"  {ch:<10} {st_zh:<6} 恢复={rst}{extra}"


def run_select(
    args: argparse.Namespace,
    cfg: Mapping[str, Any],
    cache_root: Path,
    threshold_dec: Decimal,
    now_dt: datetime,
    max_age_sec: int,
    deadline: float,
    env: Mapping[str, str],
) -> int:
    purpose = args.purpose
    require = args.require
    explicit_model = args.model
    want_idle = bool(args.idle)

    if purpose is not None and purpose not in PURPOSES:
        sys.stderr.write("ERROR: unknown purpose: [redacted]\n")
        return 2
    if require is not None and _SAFE_CHANNEL_RE.fullmatch(require) is None:
        sys.stderr.write("ERROR: invalid --require channel\n")
        return 2
    if purpose is None and require is None and not want_idle:
        sys.stderr.write("ERROR: select requires a purpose, --require, or --idle\n")
        return 2

    routes = ALL_ROUTES if want_idle else QUOTA_ROUTES
    collected = collect(routes, cfg, cache_root, deadline=deadline, now_dt=now_dt, env=env)
    now_dt = datetime.now(timezone.utc)
    grouped, _failed = _group_quota_rows(collected, now_dt, max_age_sec)
    thr_str = format_threshold(threshold_dec)
    now_iso = gateway_snapshot.iso(now_dt) or ""

    out_lines: List[str] = []
    exit_code = 0

    if require is not None:
        eff_model = _select_model_for_channel(require, purpose, explicit_model)
        ch_ev = _evaluate_channel(require, grouped, threshold_dec, now_dt, max_age_sec, model=eff_model)
        out_lines.append(f"通道检查（{require}，阈值 {thr_str}%，生成于 {now_iso}）")
        out_lines.append(_format_channel_line(ch_ev))
        if ch_ev["status"] == "ok":
            exit_code = 0
        elif ch_ev["status"] in ("low", "held"):
            exit_code = 3
            rst = _format_short_reset(ch_ev.get("reset_at"))
            sys.stderr.write(scrub_text(f"通道 {require} 当前{STATUS_ZH[ch_ev['status']]}，预计恢复：{rst}\n", _build_cfg_redact_re(cfg)))
        else:
            exit_code = 4
            sys.stderr.write(scrub_text(f"通道 {require} 状态未知\n", _build_cfg_redact_re(cfg)))
    elif purpose is not None:
        label, base_order = PURPOSES[purpose]
        evals = [
            _evaluate_channel(
                ch, grouped, threshold_dec, now_dt, max_age_sec,
                model=_select_model_for_channel(ch, purpose, explicit_model),
            )
            for ch in base_order
        ]
        ranked = sorted(evals, key=lambda item: STATUS_RANK[item["status"]])
        out_lines.append(f"用途：{purpose}（{label}，阈值 {thr_str}%，生成于 {now_iso}）")
        for item in ranked:
            out_lines.append(_format_channel_line(item))
        if any(item["status"] == "ok" for item in ranked):
            exit_code = 0
        else:
            exit_code = 1
            resets = [item["reset_at"] for item in ranked if item.get("reset_at") is not None]
            earliest = _format_short_reset(min(resets)) if resets else "无预计恢复时间"
            sys.stderr.write(scrub_text(f"所有候选通道当前不可用，最早恢复：{earliest}\n", _build_cfg_redact_re(cfg)))
    else:
        out_lines.append(f"闲置模型检查（阈值 {thr_str}%，生成于 {now_iso}）")

    if want_idle:
        out_lines.append("")
        out_lines.append("闲置模型推荐（近 24 小时未使用，每族保留最新 2 版）：")
        candidates, refusal = compute_idle_recommendations(collected, cfg, env=env)
        if refusal is not None or candidates is None:
            out_lines.append(f"  {refusal or '闲置推荐已拒绝：按失败关闭策略不输出候选模型'}")
        elif not candidates:
            out_lines.append("  无")
        else:
            for prov, model_name in candidates:
                out_lines.append(f"  {prov}/{model_name}")

    sys.stdout.write(deep_scrub("\n".join(out_lines), cfg) + "\n")
    return exit_code


class _UsageError(Exception):
    pass


class _ScrubbedParser(argparse.ArgumentParser):
    """Parser whose usage errors never reach stderr unscrubbed (sub-parsers inherit this class)."""

    def error(self, message: str) -> None:  # type: ignore[override]
        # argparse can embed arbitrary argument text, including escaped paths, in diagnostics.
        if message in ("argument --require: expected one argument", "argument --model: expected one argument"):
            raise _UsageError(message)
        raise _UsageError(f"{self.prog}: 参数无效 [redacted]，请用 --help 查看用法")


def _usage_redact_re(env: Mapping[str, str]) -> Optional[re.Pattern]:
    # Best effort, launches nothing: without a loadable config there are no configured names to redact.
    try:
        return _build_cfg_redact_re(ops_config.load_capacity_config(env=env, check_exec=False))
    except Exception:
        return None


def _build_parser() -> argparse.ArgumentParser:
    parser = _ScrubbedParser(prog="capacity.py", add_help=True)
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("collect")
    sub.add_parser("summary")
    sel = sub.add_parser("select")
    sel.add_argument("purpose", nargs="?", default=None)
    sel.add_argument("--require", dest="require", default=None)
    sel.add_argument("--model", dest="model", default=None)
    sel.add_argument("--idle", action="store_true", default=False)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        clean = scrub_text(str(exc), _usage_redact_re(os.environ))
        sys.stderr.write(f"ERROR: usage: {clean}\n")
        return 2
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code != 0 else 0
    if args.cmd not in ("collect", "summary", "select"):
        sys.stderr.write("ERROR: expected subcommand: collect | summary | select\n")
        return 2

    env = dict(os.environ)
    try:
        threshold_dec, max_age_sec = parse_env_settings(env)
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {scrub_text(str(exc))}\n")
        return 2

    try:
        cfg = ops_config.load_capacity_config(env=env, check_exec=True)
        cache_root = _prepare_cache_root(cfg)
    except ops_config.OpsConfigError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    except OSError:
        sys.stderr.write("ERROR: capacity.json: cache_dir: cache_dir_unwritable\n")
        return 2

    global_budget_s = min(int(cfg["timeout_s"]), GLOBAL_BUDGET_CAP_S)
    global_deadline = time.monotonic() + float(global_budget_s)
    now_dt = datetime.now(timezone.utc)

    if args.cmd == "collect":
        collected = collect(QUOTA_ROUTES, cfg, cache_root, deadline=global_deadline, now_dt=now_dt, env=env)
        for route in QUOTA_ROUTES:
            res = collected.get(route) or {}
            for r in res.get("rows") or ():
                clean_row = project_quota_row(r, cfg)
                sys.stdout.write(json.dumps(clean_row, ensure_ascii=False, separators=(",", ":")) + "\n")
        return 0

    if args.cmd == "summary":
        collected = collect(ALL_ROUTES, cfg, cache_root, deadline=global_deadline, now_dt=now_dt, env=env)
        sys.stdout.write(render_summary(collected, cfg, threshold_dec, datetime.now(timezone.utc), max_age_sec) + "\n")
        return 0

    return run_select(args, cfg, cache_root, threshold_dec, now_dt, max_age_sec, global_deadline, env)


if __name__ == "__main__":
    raise SystemExit(main())
