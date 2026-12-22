#!/usr/bin/env python3
"""Workro deploy gate and shared commit signature verifier.

Required review contexts default to 88/review and can be overridden by repeated
--review-context=CTX arguments (from WORKRO_CONFIG_DIR/deploy.json "review_contexts").
All required contexts must pass (AND): for each required context, the latest status
on that exact head must be success and its creator an allowed non-bot User.
High-tier PRs also require both 88/review and 88/blind; any 88/blind status present
on the head must be valid at any tier.
"""

import argparse
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import stat
import subprocess
import sys

sys.dont_write_bytecode = True

REPO = None
BASE_BRANCH = "main"
DEFAULT_REVIEW_CONTEXT = "88/review"
BLIND_REVIEW_CONTEXT = "88/blind"
REVIEW_CONTEXTS = (DEFAULT_REVIEW_CONTEXT,)
MAX_REVIEW_CONTEXTS = 16
MAX_REVIEW_CONTEXT_LEN = 255
DEPLOY_ROOT_ENV = "WORKRO_DEPLOY_ROOT"
MAX_FILES_API_PAGES = 50
MAX_STATUSES_API_PAGES = 20
PRODUCTION_GH_PATHS = (
    "/opt/homebrew/bin/gh",
    "/usr/local/bin/gh",
    "/usr/bin/gh",
    "/bin/gh",
)
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
SECRET_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|Bearer\s+[A-Za-z0-9._~+/=-]+)"
)
GH_TIMEOUT_SECONDS = 30
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def fail(msg: str, code: int = 3) -> None:
    sys.stderr.write(f"{msg}\n")
    sys.exit(code)


def sanitize_err(text: str) -> str:
    cleaned = SECRET_RE.sub("[REDACTED]", text or "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 200:
        cleaned = cleaned[:197] + "..."
    return cleaned


def clean_git_env() -> dict:
    env = os.environ.copy()
    for k in GIT_ENV_STRIP:
        env.pop(k, None)
    return env


def run_git(repo_dir: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", repo_dir, *args],
            env=clean_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fail(f"执行 git 失败（{' '.join(args)}）：{sanitize_err(str(exc))}")


def git_commit_exists(repo_dir: str, sha: str) -> bool:
    cp = run_git(repo_dir, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    return cp.returncode == 0 and cp.stdout.strip().lower() == sha.lower()


def git_is_ancestor(repo_dir: str, anc: str, desc: str) -> bool:
    cp = run_git(repo_dir, "merge-base", "--is-ancestor", anc, desc)
    if cp.returncode == 0:
        return True
    if cp.returncode == 1:
        return False
    fail(f"git merge-base 检查失败（{anc} -> {desc}）：{sanitize_err(cp.stderr)}")
    return False


def git_first_parent_commits(repo_dir: str, base_sha: str, target_sha: str) -> list:
    cp = run_git(repo_dir, "rev-list", "--first-parent", "--reverse", f"{base_sha}..{target_sha}")
    if cp.returncode != 0:
        fail(f"列出待部署提交失败（{base_sha}..{target_sha}）：{sanitize_err(cp.stderr)}")
    commits = [ln.strip().lower() for ln in cp.stdout.splitlines() if ln.strip()]
    for c in commits:
        if not SHA_RE.fullmatch(c):
            fail(f"git rev-list 返回异常提交号：{c}")
    return commits


class SignatureCheckError(Exception):
    """Structured refusal raised by the shared signature verifier and policy loaders."""

    def __init__(self, code: str, message: str, *, notices=(), tier=None, tier_reason=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.notices = tuple(notices)
        self.tier = tier
        self.tier_reason = tier_reason


@dataclass(frozen=True)
class SignaturePolicy:
    trusted_actors: frozenset
    trusted_signers: object  # frozenset or None
    high_tier_paths: object  # tuple of (segs_tuple, dir_only, raw_pattern) or None
    notices: tuple


@dataclass(frozen=True)
class SignatureCheckResult:
    tier: str
    tier_reason: str
    checked_contexts: tuple
    notices: tuple


def _check_dir_no_symlink(path: str, label: str, code: str = "policy_invalid") -> bool:
    """检查目录是否真实存在且非符号链接；不存在返回 False，类型异常抛出 SignatureCheckError。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        raise SignatureCheckError(code, f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}") from None
    if stat.S_ISLNK(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不得为符号链接：{path}")
    if not stat.S_ISDIR(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不是目录：{path}")
    return True


def check_dir_no_symlink(path: str, label: str) -> bool:
    """检查目录是否真实存在且非符号链接；不存在返回 False，类型异常直接拒绝。"""
    try:
        return _check_dir_no_symlink(path, label)
    except SignatureCheckError as exc:
        fail(exc.message)
        return False


def _read_safe_owned_file(
    path: str,
    label: str,
    max_bytes: int = 65536,
    require_private: bool = False,
    exact_mode: int = None,
    code: str = "policy_invalid",
):
    """安全读取属主普通文件（拒 symlink、拒非普通文件、校验属主与权限）。缺失返回 None。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise SignatureCheckError(code, f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}") from None

    if stat.S_ISLNK(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不得为符号链接：{path}")
    if not stat.S_ISREG(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不是普通文件：{path}")
    if require_private or exact_mode is not None:
        if st.st_uid != os.getuid():
            raise SignatureCheckError(code, f"{label} 属主不匹配当前用户：{path}")
    if exact_mode is not None:
        actual_mode = stat.S_IMODE(st.st_mode)
        if actual_mode != exact_mode:
            raise SignatureCheckError(
                code, f"{label} 权限必须为 {exact_mode:04o}（当前 {actual_mode:04o}）：{path}"
            )
    elif require_private:
        if (st.st_mode & 0o022) != 0:
            raise SignatureCheckError(code, f"{label} 权限过宽（组或他人可写）：{path}")

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise SignatureCheckError(code, f"{label} 类型异常（非普通文件）：{path}")
        if require_private or exact_mode is not None:
            if fst.st_uid != os.getuid():
                raise SignatureCheckError(code, f"{label} 属主不匹配当前用户：{path}")
        if exact_mode is not None:
            f_mode = stat.S_IMODE(fst.st_mode)
            if f_mode != exact_mode:
                raise SignatureCheckError(
                    code, f"{label} 权限必须为 {exact_mode:04o}（当前 {f_mode:04o}）：{path}"
                )
        elif require_private:
            if (fst.st_mode & 0o022) != 0:
                raise SignatureCheckError(code, f"{label} 权限过宽（组或他人可写）：{path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except SignatureCheckError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    except (OSError, UnicodeDecodeError) as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        raise SignatureCheckError(code, f"读取 {label} 失败（{path}）：{sanitize_err(str(exc))}") from None

    if len(data) > max_bytes:
        raise SignatureCheckError(code, f"{label} 超出大小上限（{max_bytes} 字节）：{path}")
    return data


def read_safe_owned_file(
    path: str,
    label: str,
    max_bytes: int = 65536,
    require_private: bool = False,
    exact_mode: int = None,
):
    """安全读取属主普通文件（拒 symlink、拒非普通文件、校验属主与权限）。缺失返回 None。"""
    try:
        return _read_safe_owned_file(
            path,
            label,
            max_bytes=max_bytes,
            require_private=require_private,
            exact_mode=exact_mode,
        )
    except SignatureCheckError as exc:
        fail(exc.message)
        return None


_DEPLOY_ROOT_GUIDANCE = "请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root"


def _read_regular_small(
    path: str,
    label: str,
    code: str,
    max_bytes: int = 65536,
    *,
    guidance: str = "",
):
    """Read a small regular file without following a final symlink or blocking on a FIFO. Missing returns None."""
    suffix = f"；{guidance}" if guidance else ""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise SignatureCheckError(
            code, f"{label} unreadable ({sanitize_err(str(exc))}){suffix}"
        ) from None
    except ValueError as exc:
        raise SignatureCheckError(
            code, f"{label} unreadable ({sanitize_err(str(exc))}){suffix}"
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SignatureCheckError(code, f"{label} is not a regular file{suffix}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
    except OSError as exc:
        raise SignatureCheckError(
            code, f"{label} unreadable ({sanitize_err(str(exc))}){suffix}"
        ) from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise SignatureCheckError(code, f"{label} exceeds {max_bytes} bytes{suffix}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SignatureCheckError(code, f"{label} is not UTF-8{suffix}") from None


def _validated_deploy_root(value, *, strip: bool = True) -> str:
    if not isinstance(value, str):
        raise SignatureCheckError(
            "deploy_config_invalid",
            "deploy_root 必须是字符串；请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root",
        )
    raw = value.strip() if strip else value
    if not os.path.isabs(raw) or "\0" in raw:
        raise SignatureCheckError(
            "deploy_config_invalid",
            "deploy_root 必须是绝对路径；请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root",
        )
    try:
        mode = os.stat(raw).st_mode
    except OSError as exc:
        raise SignatureCheckError(
            "deploy_root_unavailable",
            f"部署根目录无法访问（{exc.strerror}）；请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root",
        ) from None
    if (
        not stat.S_ISDIR(mode)
        or not (mode & 0o444)
        or not (mode & 0o111)
        or not os.access(raw, os.R_OK | os.X_OK)
    ):
        raise SignatureCheckError(
            "deploy_root_unavailable",
            "部署根目录必须是可读取、可进入的目录；请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root",
        )
    return os.path.realpath(raw)


def _marker_deploy_root(home: str):
    marker = os.path.join(home, ".local", "state", "workro", "deploy-root")
    code = "deploy_root_unset"
    detail = "部署标记无效或缺少 last-deployed；请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root"
    try:
        mode = os.lstat(marker).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise SignatureCheckError(code, detail) from None
    if not stat.S_ISREG(mode) or not (mode & 0o444):
        raise SignatureCheckError(code, detail)
    try:
        text = _read_regular_small(marker, "deploy-root", code)
        raw = (text or "")[:-1] if (text or "").endswith("\n") else (text or "")
        if not os.path.isabs(raw) or any(c in raw for c in "\0\n\r"):
            raise SignatureCheckError(code, detail)
        pointer = os.path.join(raw, "state", "deploy-main", "last-deployed")
        pmode = os.lstat(pointer).st_mode
        if not stat.S_ISREG(pmode) or not (pmode & 0o444):
            raise SignatureCheckError(code, detail)
        fd = os.open(pointer, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
    except (SignatureCheckError, OSError, ValueError):
        raise SignatureCheckError(code, detail) from None
    return _validated_deploy_root(raw, strip=False)


def _expand_home(raw: str, home) -> str:
    """Expand leading ~ identically to pathlib.Path.expanduser() using the provided HOME."""
    p = Path(raw)
    if p.parts and p.parts[0] == "~":
        if isinstance(home, str):
            base = home.rstrip("/") or "/"
        else:
            try:
                base = pwd.getpwuid(os.getuid()).pw_dir
            except (KeyError, AttributeError):
                raise SignatureCheckError(
                    "deploy_config_invalid",
                    f"WORKRO_CONFIG_DIR 无法展开主目录；{_DEPLOY_ROOT_GUIDANCE}",
                ) from None
            base = base.rstrip("/") or "/"
        return str(Path(base, *p.parts[1:])) if len(p.parts) > 1 else str(Path(base))
    try:
        return str(p.expanduser())
    except (RuntimeError, ValueError):
        raise SignatureCheckError(
            "deploy_config_invalid",
            f"WORKRO_CONFIG_DIR 无法展开主目录（{raw}）；{_DEPLOY_ROOT_GUIDANCE}",
        ) from None


def resolve_deploy_root(environ=None) -> str:
    """Resolve deploy root the same way engine_pin does; refuse with a named reason if unset."""
    env = os.environ if environ is None else environ
    if DEPLOY_ROOT_ENV in env:
        return _validated_deploy_root(env[DEPLOY_ROOT_ENV])

    home = env.get("HOME")
    raw_cfg = env.get("WORKRO_CONFIG_DIR")
    config_dir = None
    if isinstance(raw_cfg, str) and raw_cfg.strip():
        config_dir = _expand_home(raw_cfg.strip(), home)
    elif isinstance(home, str) and home and os.path.isabs(home):
        config_dir = os.path.join(home, ".config", "workro")

    if config_dir is not None:
        if "\0" in config_dir:
            raise SignatureCheckError(
                "deploy_config_invalid",
                f"WORKRO_CONFIG_DIR 包含非法字符；{_DEPLOY_ROOT_GUIDANCE}",
            )
        cfg_path = os.path.join(config_dir, "deploy.json")
        text = _read_regular_small(
            cfg_path,
            "deploy.json",
            "deploy_config_invalid",
            guidance=_DEPLOY_ROOT_GUIDANCE,
        )
        if text is not None:
            try:
                doc = json.loads(text)
            except (ValueError, RecursionError):
                raise SignatureCheckError(
                    "deploy_config_invalid",
                    f"deploy.json 不是合法 JSON；{_DEPLOY_ROOT_GUIDANCE}",
                ) from None
            if not isinstance(doc, dict):
                raise SignatureCheckError(
                    "deploy_config_invalid",
                    f"deploy.json 必须是 JSON 对象；{_DEPLOY_ROOT_GUIDANCE}",
                )
            if "deploy_root" in doc:
                return _validated_deploy_root(doc["deploy_root"])

    if isinstance(home, str) and home and os.path.isabs(home):
        root = _marker_deploy_root(home)
        if root is not None:
            return root

    raise SignatureCheckError(
        "deploy_root_unset",
        "无法解析部署根目录；请设置 WORKRO_DEPLOY_ROOT 或 WORKRO_CONFIG_DIR/deploy.json 中的 deploy_root",
    )


def resolve_cursor(dest_root: str):
    state = os.path.join(dest_root, "state")
    gate = os.path.join(state, "deploy-main")
    return [state, gate], os.path.join(gate, "last-deployed")


def read_last_deployed(dest_root: str):
    """安全读取 <dest_root>/state/deploy-main/last-deployed（强制 0600/属主/非符号链接）。

    缺失返回 None；存在但非普通文件、为符号链接、属主不匹配、权限非 0600 或内容非法均 fail-closed 拒绝。
    """
    dirs, state_file = resolve_cursor(dest_root)
    for d in dirs:
        if not check_dir_no_symlink(d, f"部署门禁状态目录 {os.path.basename(d)}"):
            return None

    raw = read_safe_owned_file(
        state_file,
        "last-deployed",
        max_bytes=256,
        require_private=True,
        exact_mode=0o600,
    )
    if raw is None:
        return None
    raw = raw.strip()
    if not SHA_RE.fullmatch(raw):
        fail(f"last-deployed 内容不是合法 40 位提交 SHA（{state_file}）")
    return raw.lower()


def _parse_login_allowlist(raw: str, name: str, path: str, code: str) -> frozenset:
    actors = set()
    for lineno, line in enumerate(raw.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.lower().endswith("[bot]"):
            raise SignatureCheckError(
                code, f"{name} 第 {lineno} 行禁止配置 [bot] 账户（{entry}）：{path}"
            )
        if not LOGIN_RE.match(entry):
            raise SignatureCheckError(
                code, f"{name} 第 {lineno} 行包含非法 GitHub 登录名（{entry}）：{path}"
            )
        actors.add(entry.lower())
    if not actors:
        raise SignatureCheckError(code, f"{name} 白名单文件无有效账户条目：{path}")
    return frozenset(actors)


def _validate_glob_segment(seg: str) -> bool:
    if not seg or seg in (".", ".."):
        return False
    if "**" in seg and seg != "**":
        return False
    i = 0
    n = len(seg)
    while i < n:
        if seg[i] == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                return False
            body_start = i + 1 + (1 if (i + 1 < n and seg[i + 1] in ("!", "^")) else 0)
            if j == body_start:
                return False
            body = seg[body_start:j]
            if "[:" in body or "[." in body or "[=" in body:
                return False
            idx = 0
            prev_was_range = False
            while idx < len(body):
                if idx + 2 < len(body) and body[idx + 1] == "-":
                    if body[idx] == "-" or body[idx + 2] == "-":
                        return False
                    lo, hi = ord(body[idx]), ord(body[idx + 2])
                    if lo > hi:
                        return False
                    idx += 3
                    prev_was_range = True
                else:
                    if body[idx] == "-" and prev_was_range:
                        return False
                    idx += 1
                    prev_was_range = False
            i = j + 1
        elif seg[i] in ("{", "}"):
            return False
        else:
            i += 1
    return True


def _parse_high_tier_paths(raw: str, path: str) -> tuple:
    patterns = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in entry) or "\\" in entry:
            raise SignatureCheckError(
                "high_tier_paths_invalid",
                f"high-tier-paths 第 {lineno} 行包含非法字符（{entry!r}）：{path}",
            )
        if entry.startswith("/"):
            raise SignatureCheckError(
                "high_tier_paths_invalid",
                f"high-tier-paths 第 {lineno} 行不得以 / 开头（{entry}）：{path}",
            )
        if entry.startswith("!"):
            raise SignatureCheckError(
                "high_tier_paths_invalid",
                f"high-tier-paths 第 {lineno} 行不支持以 ! 开头的否定模式（{entry}）：{path}",
            )
        dir_only = entry.endswith("/")
        trimmed = entry[:-1] if dir_only else entry
        if not trimmed or trimmed.endswith("/"):
            raise SignatureCheckError(
                "high_tier_paths_invalid",
                f"high-tier-paths 第 {lineno} 行路径模式非法（{entry}）：{path}",
            )
        segs = tuple(trimmed.split("/"))
        if not all(_validate_glob_segment(seg) for seg in segs):
            raise SignatureCheckError(
                "high_tier_paths_invalid",
                f"high-tier-paths 第 {lineno} 行路径模式非法（{entry}）：{path}",
            )
        patterns.append((segs, dir_only, entry))
    if not patterns:
        raise SignatureCheckError(
            "high_tier_paths_invalid",
            f"high-tier-paths 文件无有效路径模式：{path}",
        )
    return tuple(patterns)


def _segment_matches_glob(literal_seg: str, pattern_seg: str) -> bool:
    n_l, n_p = len(literal_seg), len(pattern_seg)
    memo = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n_l and j == n_p:
            res = True
        elif j < n_p and pattern_seg[j] == "*":
            res = dp(i, j + 1) or (i < n_l and dp(i + 1, j))
        elif i < n_l and j < n_p and pattern_seg[j] == "?":
            res = dp(i + 1, j + 1)
        elif i < n_l and j < n_p and pattern_seg[j] == "[":
            k = j + 1
            neg = False
            if k < n_p and pattern_seg[k] in ("!", "^"):
                neg = True
                k += 1
            if k < n_p and pattern_seg[k] == "]":
                k += 1
            while k < n_p and pattern_seg[k] != "]":
                k += 1
            if k >= n_p:
                res = literal_seg[i] == "[" and dp(i + 1, j + 1)
            else:
                body = pattern_seg[j + 1 + (1 if neg else 0) : k]
                chars = set()
                idx = 0
                while idx < len(body):
                    if idx + 2 < len(body) and body[idx + 1] == "-":
                        lo, hi = ord(body[idx]), ord(body[idx + 2])
                        if lo <= hi:
                            for code_pt in range(lo, hi + 1):
                                chars.add(chr(code_pt))
                        idx += 3
                    else:
                        chars.add(body[idx])
                        idx += 1
                matched = (literal_seg[i] not in chars) if neg else (literal_seg[i] in chars)
                res = matched and dp(i + 1, k + 1)
        elif i < n_l and j < n_p:
            res = literal_seg[i] == pattern_seg[j] and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _match_segments(lit_segs: tuple, pat_segs: tuple) -> bool:
    n1, n2 = len(lit_segs), len(pat_segs)
    memo = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif j < n2 and pat_segs[j] == "**":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _segment_matches_glob(lit_segs[i], pat_segs[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _path_matches_entry(rel_path: str, pat_segs: tuple, dir_only: bool) -> bool:
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/"):
        return False
    lit_segs = tuple(rel_path.split("/"))
    if any(not seg for seg in lit_segs):
        return False
    if dir_only:
        return len(lit_segs) >= 2 and any(
            _match_segments(lit_segs[:k], pat_segs) for k in range(1, len(lit_segs))
        )
    has_meta = any(any(ch in seg for ch in ("*", "?", "[")) for seg in pat_segs)
    if not has_meta:
        return lit_segs == pat_segs or (
            len(lit_segs) > len(pat_segs) and lit_segs[: len(pat_segs)] == pat_segs
        )
    if pat_segs[-1] == "**" and len(pat_segs) > 1:
        return _match_segments(lit_segs, pat_segs[:-1] + ("*", "**"))
    return _match_segments(lit_segs, pat_segs)


def match_high_tier_path(changed_files, high_tier_paths):
    """Return the first changed file path matching high_tier_paths, or None."""
    if not high_tier_paths:
        return None
    for rel_path in changed_files:
        for pat_segs, dir_only, _raw in high_tier_paths:
            if _path_matches_entry(rel_path, pat_segs, dir_only):
                return rel_path
    return None


def load_signature_policy(dest_root: str) -> SignaturePolicy:
    """加载 trusted-actors 及两个可选文件 trusted-signers、high-tier-paths。"""
    state_dir = os.path.join(dest_root, "state")
    gate_dir = os.path.join(state_dir, "deploy-main")
    actors_file = os.path.join(gate_dir, "trusted-actors")
    signers_file = os.path.join(gate_dir, "trusted-signers")
    paths_file = os.path.join(gate_dir, "high-tier-paths")

    if not _check_dir_no_symlink(state_dir, "部署状态目录 state", code="trusted_actors_invalid"):
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
    if not _check_dir_no_symlink(gate_dir, "部署门禁状态目录 deploy-main", code="trusted_actors_invalid"):
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")

    raw_actors = _read_safe_owned_file(
        actors_file,
        "trusted-actors 白名单文件",
        max_bytes=65536,
        exact_mode=0o600,
        code="trusted_actors_invalid",
    )
    if raw_actors is None:
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
    trusted_actors = _parse_login_allowlist(
        raw_actors, "trusted-actors", actors_file, "trusted_actors_invalid"
    )

    notices = []
    first_err = None

    trusted_signers = None
    try:
        raw_signers = _read_safe_owned_file(
            signers_file,
            "trusted-signers 签名白名单文件",
            max_bytes=65536,
            exact_mode=0o600,
            code="trusted_signers_invalid",
        )
        if raw_signers is None:
            notices.append(
                "trusted-signers absent: signer-differs rule off (using trusted-actors for 88/*)"
            )
        else:
            trusted_signers = _parse_login_allowlist(
                raw_signers, "trusted-signers", signers_file, "trusted_signers_invalid"
            )
    except SignatureCheckError as exc:
        if first_err is None:
            first_err = exc

    high_tier_paths = None
    try:
        raw_paths = _read_safe_owned_file(
            paths_file,
            "high-tier-paths 高风险路径文件",
            max_bytes=65536,
            exact_mode=0o600,
            code="high_tier_paths_invalid",
        )
        if raw_paths is None:
            notices.append("high-tier-paths absent: path-based high-tier rule off")
        else:
            high_tier_paths = _parse_high_tier_paths(raw_paths, paths_file)
    except SignatureCheckError as exc:
        if first_err is None:
            first_err = exc

    if first_err is not None:
        raise SignatureCheckError(
            first_err.code,
            first_err.message,
            notices=tuple(notices),
        ) from None

    return SignaturePolicy(
        trusted_actors=trusted_actors,
        trusted_signers=trusted_signers,
        high_tier_paths=high_tier_paths,
        notices=tuple(notices),
    )


def read_trusted_actors(dest_root: str) -> frozenset:
    """读取信任白名单：仅允许经 DEST_ROOT/state/deploy-main/trusted-actors 配置。"""
    try:
        state_dir = os.path.join(dest_root, "state")
        gate_dir = os.path.join(state_dir, "deploy-main")
        allow_file = os.path.join(gate_dir, "trusted-actors")
        if not _check_dir_no_symlink(state_dir, "部署状态目录 state", code="trusted_actors_invalid"):
            raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
        if not _check_dir_no_symlink(gate_dir, "部署门禁状态目录 deploy-main", code="trusted_actors_invalid"):
            raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
        raw = _read_safe_owned_file(
            allow_file,
            "trusted-actors 白名单文件",
            max_bytes=65536,
            exact_mode=0o600,
            code="trusted_actors_invalid",
        )
        if raw is None:
            raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
        return _parse_login_allowlist(raw, "trusted-actors", allow_file, "trusted_actors_invalid")
    except SignatureCheckError as exc:
        fail(exc.message)
        return frozenset()


def resolve_production_gh() -> str:
    """生产环境 PATH 无关解析：只从固定系统绝对路径列表中挑选 gh。"""
    for candidate in PRODUCTION_GH_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    fail(
        f"未在固定系统路径找到 gh（{', '.join(PRODUCTION_GH_PATHS)}），无法向 GitHub 核验 PR 与审阅状态"
    )
    return ""


def _gh_api_json_strict(gh_bin: str, endpoint: str, context_sha: str, label: str):
    try:
        cp = subprocess.run(
            [gh_bin, "api", endpoint, "--hostname", "github.com"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise SignatureCheckError(
            "api_failed", f"提交 {context_sha} 的 {label} 查询超时（gh api {endpoint}）"
        ) from None
    except OSError as exc:
        raise SignatureCheckError(
            "api_failed", f"提交 {context_sha} 无法执行 gh（{label}）：{sanitize_err(str(exc))}"
        ) from None

    if cp.returncode != 0:
        err_msg = sanitize_err(cp.stderr or cp.stdout)
        low = err_msg.lower()
        if "rate limit" in low or "http 429" in low or "secondary rate" in low:
            raise SignatureCheckError(
                "api_failed", f"提交 {context_sha} 的 {label} 遇 GitHub API 限流：{err_msg}"
            )
        raise SignatureCheckError(
            "api_failed",
            f"提交 {context_sha} 的 {label} 查询失败（gh api rc={cp.returncode}）：{err_msg or '未知错误'}",
        )

    try:
        return json.loads(cp.stdout)
    except (ValueError, RecursionError) as exc:
        raise SignatureCheckError(
            "api_failed", f"提交 {context_sha} 的 {label} 返回非法 JSON：{sanitize_err(str(exc))}"
        ) from None


def gh_api_json(gh_bin: str, endpoint: str, context_sha: str, label: str):
    try:
        return _gh_api_json_strict(gh_bin, endpoint, context_sha, label)
    except SignatureCheckError as exc:
        fail(exc.message)
        return None


def _call_api_json(gh_bin, endpoint: str, context_sha: str, label: str, api_json=None):
    if api_json is not None:
        return api_json(endpoint, context_sha, label)
    return _gh_api_json_strict(gh_bin, endpoint, context_sha, label)


def validate_actor(actor, allowlist: frozenset, role_label: str, sha: str):
    """校验 GitHub 账户身份：必须存在、非 [bot]/Bot、type 精确为 'User' 且在信任白名单内。"""
    if not isinstance(actor, dict):
        return False, f"提交 {sha} 的 {role_label} 缺失（拒绝未知身份）"
    login = actor.get("login")
    if not isinstance(login, str) or not login.strip():
        return False, f"提交 {sha} 的 {role_label} 缺少 login（拒绝未知身份）"
    login_clean = login.strip()
    login_low = login_clean.lower()

    actor_type = actor.get("type")
    if isinstance(actor_type, str) and actor_type.strip().lower() == "bot":
        return False, f"提交 {sha} 的 {role_label} 为 Bot 账户（{login_clean}），拒绝 [bot]/App 令牌操作"
    if login_low.endswith("[bot]"):
        return False, f"提交 {sha} 的 {role_label} 为 [bot] 账户（{login_clean}），拒绝机器人身份"
    if not isinstance(actor_type, str) or actor_type != "User":
        return (
            False,
            f"提交 {sha} 的 {role_label} 类型缺失或非 User（{login_clean}, type={actor_type!r}），仅接受精确 type='User' 账户",
        )
    if login_low not in allowlist:
        return False, f"提交 {sha} 的 {role_label}（{login_clean}）不在信任白名单中"
    return True, login_low


def valid_pr_base(pr_obj: dict) -> bool:
    """校验 PR 的 base 字段完整且指向 指定仓库 的 main 分支。"""
    base = pr_obj.get("base")
    if not isinstance(base, dict) or base.get("ref") != BASE_BRANCH:
        return False
    repo = base.get("repo")
    if not isinstance(repo, dict):
        return False
    full_name = repo.get("full_name")
    if not isinstance(full_name, str) or full_name.strip().lower() != REPO.lower():
        return False
    return True


def _fetch_status_page(gh_bin, ep: str, head_sha: str, pr_num, api_json=None) -> list:
    try:
        data = _call_api_json(
            gh_bin,
            ep,
            head_sha,
            f"PR #{pr_num} 头提交 {head_sha} statuses",
            api_json=api_json,
        )
    except SignatureCheckError as exc:
        raise SignatureCheckError("statuses_unverified", exc.message) from None
    if not isinstance(data, list):
        raise SignatureCheckError(
            "statuses_unverified",
            f"PR #{pr_num} head {head_sha} 的 statuses 接口未返回 JSON 数组",
        )
    return data


def _first_status_id(page_data: list, head_sha: str, pr_num) -> int:
    if not page_data:
        raise SignatureCheckError(
            "statuses_unverified",
            f"PR #{pr_num} head {head_sha} 的 statuses 首页为空，无法确认分页快照一致",
        )
    first = page_data[0]
    if not isinstance(first, dict):
        raise SignatureCheckError(
            "statuses_unverified",
            f"PR #{pr_num} head {head_sha} 的 statuses 首条不是 JSON 对象",
        )
    entry_id = first.get("id")
    if isinstance(entry_id, bool) or not isinstance(entry_id, int):
        raise SignatureCheckError(
            "statuses_unverified",
            f"PR #{pr_num} head {head_sha} 的 statuses 首条缺少合法整数 id（{entry_id!r}）",
        )
    return entry_id


def fetch_head_statuses(gh_bin, repo: str, head_sha: str, pr_num, api_json=None) -> list:
    page1_ep = f"repos/{repo}/commits/{head_sha}/statuses?per_page=100"
    for attempt in range(2):
        statuses = []
        page = 1
        first_page = None
        while True:
            ep = page1_ep if page == 1 else f"{page1_ep}&page={page}"
            data = _fetch_status_page(gh_bin, ep, head_sha, pr_num, api_json=api_json)
            if page == 1:
                first_page = data
            statuses.extend(data)
            if len(data) < 100:
                break
            page += 1
            if page > MAX_STATUSES_API_PAGES:
                raise SignatureCheckError(
                    "statuses_unverified",
                    f"PR #{pr_num} head {head_sha} 的 statuses 超过分页上限",
                )
        if page == 1:
            return statuses
        first_id = _first_status_id(first_page, head_sha, pr_num)
        recheck_page1 = _fetch_status_page(gh_bin, page1_ep, head_sha, pr_num, api_json=api_json)
        recheck_id = _first_status_id(recheck_page1, head_sha, pr_num)
        if first_id == recheck_id:
            return statuses
        if attempt == 1:
            raise SignatureCheckError(
                "statuses_snapshot_unstable",
                f"statuses_snapshot_unstable: PR #{pr_num} head {head_sha} 的 statuses 在分页读取期间连续两次发生变化，请稍后重试（retry later）",
            )
    raise SignatureCheckError(
        "statuses_snapshot_unstable",
        f"statuses_snapshot_unstable: PR #{pr_num} head {head_sha} 的 statuses 在分页读取期间发生变化，请稍后重试（retry later）",
    )


def fetch_pr_changed_files(gh_bin, repo: str, pr_num, head_sha: str, pr_detail: dict, api_json=None) -> list:
    """Read every page of the GitHub PR files API and verify count matches pr_detail['changed_files']."""
    if not isinstance(pr_detail, dict):
        raise SignatureCheckError(
            "changed_files_incomplete", f"PR #{pr_num} 缺少详情，无法核对 changed_files"
        )
    expected = pr_detail.get("changed_files")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"PR #{pr_num} 缺少合法的 changed_files 计数（{expected!r}）",
        )
    paths = []
    seen_filenames = set()
    page = 1
    row_idx = 0
    while True:
        ep = f"repos/{repo}/pulls/{pr_num}/files?per_page=100&page={page}"
        try:
            data = _call_api_json(
                gh_bin,
                ep,
                head_sha,
                f"PR #{pr_num} changed files page {page}",
                api_json=api_json,
            )
        except SignatureCheckError as exc:
            raise SignatureCheckError(
                "changed_files_incomplete",
                f"PR #{pr_num} 文件列表第 {page} 页读取失败：{exc.message}",
            ) from None
        if not isinstance(data, list):
            raise SignatureCheckError(
                "changed_files_incomplete",
                f"PR #{pr_num} 文件列表第 {page} 页未返回 JSON 数组",
            )
        for entry in data:
            row_idx += 1
            if not isinstance(entry, dict):
                raise SignatureCheckError(
                    "changed_files_incomplete", f"PR #{pr_num} 文件列表第 {row_idx} 项不是 JSON 对象"
                )
            filename = entry.get("filename")
            if (
                not isinstance(filename, str)
                or not filename
                or filename != filename.strip()
                or filename.startswith("/")
                or "\0" in filename
            ):
                raise SignatureCheckError(
                    "changed_files_incomplete",
                    f"PR #{pr_num} 文件列表第 {row_idx} 项 filename 非法：{filename!r}",
                )
            if filename in seen_filenames:
                raise SignatureCheckError(
                    "changed_files_incomplete",
                    f"PR #{pr_num} 文件列表包含重复条目：{filename}",
                )
            seen_filenames.add(filename)
            paths.append(filename)
            prev = entry.get("previous_filename")
            if prev is not None:
                if (
                    not isinstance(prev, str)
                    or not prev
                    or prev != prev.strip()
                    or prev.startswith("/")
                    or "\0" in prev
                ):
                    raise SignatureCheckError(
                        "changed_files_incomplete",
                        f"PR #{pr_num} 文件列表第 {row_idx} 项 previous_filename 非法：{prev!r}",
                    )
                paths.append(prev)
            elif entry.get("status") == "renamed":
                raise SignatureCheckError(
                    "changed_files_incomplete",
                    f"PR #{pr_num} 重命名条目（{filename}）缺少 previous_filename",
                )
            if len(seen_filenames) > expected:
                raise SignatureCheckError(
                    "changed_files_incomplete",
                    f"PR #{pr_num} 文件列表去重条目数（{len(seen_filenames)}）超过 changed_files（{expected}）",
                )
        if len(data) < 100:
            break
        page += 1
        if page > MAX_FILES_API_PAGES:
            raise SignatureCheckError(
                "changed_files_incomplete",
                f"PR #{pr_num} 文件列表超过分页上限（已读 {len(seen_filenames)}，期望 {expected}）",
            )
    if len(seen_filenames) != expected:
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"PR #{pr_num} 文件列表不完整（API 返回 {len(seen_filenames)} 项去重文件，PR changed_files={expected}）",
        )
    return paths


_DIFF_GIT_ENV_STRIP = (
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)


def _run_git_isolated(repo_dir: str, *args: str) -> subprocess.CompletedProcess:
    env = clean_git_env()
    for k in _DIFF_GIT_ENV_STRIP:
        env.pop(k, None)
    for k in list(env):
        if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(k, None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", repo_dir, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"执行 git 失败（{' '.join(args)}）：{sanitize_err(str(exc))}",
        ) from None


def git_commit_changed_files(repo_dir: str, sha: str) -> list:
    """List changed files for a merged commit against its first parent (renames yield old and new paths)."""
    cp_commit = _run_git_isolated(repo_dir, "cat-file", "commit", sha)
    if cp_commit.returncode != 0:
        err_text = cp_commit.stderr.decode("utf-8", errors="replace")
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"无法读取提交 {sha} 的提交对象：{sanitize_err(err_text)}",
        )
    parents = []
    for raw_line in cp_commit.stdout.split(b"\n"):
        if raw_line == b"":
            break
        if raw_line.startswith(b"parent "):
            parent_sha = raw_line[7:].decode("ascii", errors="replace").strip()
            if not SHA_RE.fullmatch(parent_sha):
                raise SignatureCheckError(
                    "changed_files_incomplete",
                    f"提交 {sha} 包含非法父提交 SHA：{parent_sha}",
                )
            parents.append(parent_sha.lower())

    diff_prefix = (
        "-c", "core.quotepath=off",
        "-c", "diff.ignoreSubmodules=none",
        "-c", "diff.renames=false",
        "-c", "diff.external=",
        "-c", "diff.relative=false",
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "diff-tree",
        "--no-commit-id",
        "-r",
        "--no-renames",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
    )
    if not parents:
        cp = _run_git_isolated(repo_dir, *diff_prefix, "--root", sha)
    else:
        parent = parents[0]
        cp_check = _run_git_isolated(repo_dir, "rev-parse", "--verify", "-q", f"{parent}^{{commit}}")
        if cp_check.returncode != 0 or cp_check.stdout.decode("ascii", errors="replace").strip().lower() != parent:
            raise SignatureCheckError(
                "commit_parent_unavailable",
                f"commit_parent_unavailable: 提交 {sha} 的第一父提交 {parent} 在本地仓库不可用（疑似浅克隆，拒绝使用根差异）",
            )
        cp = _run_git_isolated(repo_dir, *diff_prefix, parent, sha)
    if cp.returncode != 0:
        err_text = cp.stderr.decode("utf-8", errors="replace")
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"无法读取提交 {sha} 的变更文件列表：{sanitize_err(err_text)}",
        )
    raw = cp.stdout
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise SignatureCheckError(
            "changed_files_incomplete", f"提交 {sha} 的变更文件列表输出格式异常"
        )
    return [p.decode("utf-8", errors="surrogateescape") for p in raw[:-1].split(b"\0") if p]


def check_review_context(
    statuses,
    context,
    allowlist,
    head_sha,
    pr_num,
    *,
    merger_login=None,
    require_differs_from_merger: bool = False,
    case_insensitive: bool = False,
):
    """单个 context：最新一条须为 success 且创建者受信任（case_insensitive 时忽略大小写折叠）。"""
    if case_insensitive:
        ctx_low = context.lower()
        entries = [
            s
            for s in statuses
            if isinstance(s, dict)
            and isinstance(s.get("context"), str)
            and s.get("context").lower() == ctx_low
        ]
    else:
        ctx_low = context
        entries = [s for s in statuses if isinstance(s, dict) and s.get("context") == context]
    not_success_code = (
        "blind_not_success"
        if ctx_low == BLIND_REVIEW_CONTEXT
        else "review_not_success"
        if ctx_low == DEFAULT_REVIEW_CONTEXT
        else "signature_not_success"
    )
    if not entries:
        return False, not_success_code, f"PR #{pr_num} head {head_sha} 缺少 {context} 状态"
    # GitHub REST API 按时间倒序返回 statuses，首条即最新状态
    latest = entries[0]
    latest_state = latest.get("state")
    if latest_state != "success":
        return (
            False,
            not_success_code,
            f"PR #{pr_num} head {head_sha} 的最新 {context} 状态为 "
            f"{latest_state or '未知'}（要求 success）",
        )
    ok_actor, info = validate_actor(
        latest.get("creator"),
        allowlist,
        f"PR #{pr_num} head {head_sha} 的 {context} 创建者 creator",
        head_sha,
    )
    if not ok_actor:
        return False, "signature_untrusted", info
    if require_differs_from_merger:
        if not isinstance(merger_login, str) or not merger_login.strip():
            return (
                False,
                "merger_missing",
                f"PR #{pr_num} head {head_sha} 缺少合并者登录名，无法校验 {context} 签名者分离",
            )
        merger_low = merger_login.strip().lower()
        if info == merger_low:
            return (
                False,
                "signer_matches_merger",
                f"PR #{pr_num} head {head_sha} 的 {context} 创建者（{info}）不得与合并者（{merger_low}）相同",
            )
    return True, "", info


def verify_head_signatures(
    *,
    repo: str,
    pr_num,
    head_sha: str,
    policy: SignaturePolicy,
    base_contexts=(DEFAULT_REVIEW_CONTEXT,),
    caller_tier=None,
    changed_files=None,
    merger_login=None,
    statuses=None,
    gh_bin=None,
    api_json=None,
) -> SignatureCheckResult:
    """Shared commit signature verifier for ship, merge-pr.sh, and deploy_gate (verify/merge).

    Every required context must pass (AND). For high tier, both 88/review and 88/blind
    are required in addition to base_contexts. Any 88/blind status present on the head
    must be valid at any tier.
    """
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha.strip()):
        raise SignatureCheckError("invalid_head", f"非法的头提交 SHA：{head_sha!r}", notices=policy.notices)
    head_low = head_sha.strip().lower()
    if caller_tier not in (None, "small", "normal", "high"):
        raise SignatureCheckError("invalid_tier", f"非法的 tier：{caller_tier!r}", notices=policy.notices)

    files = changed_files() if callable(changed_files) else changed_files
    if files is None:
        raise SignatureCheckError(
            "changed_files_incomplete",
            f"PR #{pr_num} 缺少变更文件列表，无法核验变更完整性",
            notices=policy.notices,
        )

    if caller_tier == "high":
        tier = "high"
        tier_reason = "caller"
    elif policy.high_tier_paths is not None:
        matched = match_high_tier_path(files, policy.high_tier_paths)
        if matched is not None:
            tier = "high"
            tier_reason = f"path:{matched}"
        else:
            tier = "normal"
            tier_reason = "caller" if caller_tier in ("normal", "small") else "default"
    else:
        tier = "normal"
        tier_reason = "caller" if caller_tier in ("normal", "small") else "default"

    if policy.trusted_signers is not None:
        if not isinstance(merger_login, str) or not merger_login.strip():
            raise SignatureCheckError(
                "merger_missing",
                f"PR #{pr_num} head {head_low} 启用了 trusted-signers 但缺少合并者登录名",
                notices=policy.notices,
                tier=tier,
                tier_reason=tier_reason,
            )

    required = []
    for ctx in base_contexts:
        if ctx not in required:
            required.append(ctx)
    if tier == "high":
        for extra in (DEFAULT_REVIEW_CONTEXT, BLIND_REVIEW_CONTEXT):
            if extra not in required:
                required.append(extra)

    if statuses is None:
        try:
            statuses = fetch_head_statuses(gh_bin, repo, head_low, pr_num, api_json=api_json)
        except SignatureCheckError as exc:
            raise SignatureCheckError(
                exc.code,
                exc.message,
                notices=policy.notices,
                tier=tier,
                tier_reason=tier_reason,
            ) from None
    elif not isinstance(statuses, list):
        raise SignatureCheckError(
            "statuses_unverified",
            f"PR #{pr_num} head {head_low} 的 statuses 接口未返回 JSON 数组",
            notices=policy.notices,
            tier=tier,
            tier_reason=tier_reason,
        )

    if policy.trusted_signers is not None:
        for idx, entry in enumerate(statuses):
            if not isinstance(entry, dict):
                raise SignatureCheckError(
                    "statuses_unverified",
                    f"PR #{pr_num} head {head_low} 的 statuses 第 {idx + 1} 项不是 JSON 对象",
                    notices=policy.notices,
                    tier=tier,
                    tier_reason=tier_reason,
                )

    contexts_to_check = list(required)
    if policy.trusted_signers is not None:
        has_blind_checked = any(c.lower() == BLIND_REVIEW_CONTEXT for c in contexts_to_check)
        if not has_blind_checked and any(
            isinstance(s.get("context"), str) and s.get("context").lower() == BLIND_REVIEW_CONTEXT
            for s in statuses
        ):
            contexts_to_check.append(BLIND_REVIEW_CONTEXT)
    else:
        if BLIND_REVIEW_CONTEXT not in contexts_to_check and any(
            isinstance(s, dict) and s.get("context") == BLIND_REVIEW_CONTEXT for s in statuses
        ):
            contexts_to_check.append(BLIND_REVIEW_CONTEXT)

    first_code = None
    reasons = []
    for ctx in contexts_to_check:
        is_88 = ctx.startswith("88/")
        use_signers = is_88 and policy.trusted_signers is not None
        allow = policy.trusted_signers if use_signers else policy.trusted_actors
        ok, code, info = check_review_context(
            statuses,
            ctx,
            allow,
            head_low,
            pr_num,
            merger_login=merger_login,
            require_differs_from_merger=use_signers,
            case_insensitive=use_signers,
        )
        if not ok:
            if first_code is None:
                first_code = code
            reasons.append(info)

    if policy.trusted_signers is not None:
        merger_low = merger_login.strip().lower()
        checked_88_keys = {c.lower() for c in contexts_to_check if c.startswith("88/")}
        seen_extra_88 = set()
        for entry in statuses:
            ctx = entry.get("context")
            if not isinstance(ctx, str) or not ctx.startswith("88/"):
                continue
            ctx_key = ctx.lower()
            if ctx_key in checked_88_keys or ctx_key in seen_extra_88:
                continue
            # GitHub returns statuses newest first; fold 88/* names case-insensitively before taking newest.
            seen_extra_88.add(ctx_key)
            ok_actor, info = validate_actor(
                entry.get("creator"),
                policy.trusted_signers,
                f"PR #{pr_num} head {head_low} 的 {ctx} 创建者 creator",
                head_low,
            )
            if not ok_actor:
                if first_code is None:
                    first_code = "signature_untrusted"
                reasons.append(info)
            elif info == merger_low:
                if first_code is None:
                    first_code = "signer_matches_merger"
                reasons.append(
                    f"PR #{pr_num} head {head_low} 的 {ctx} 创建者（{info}）不得与合并者（{merger_low}）相同"
                )

    if reasons:
        raise SignatureCheckError(
            first_code or "signature_failed",
            "；".join(reasons),
            notices=policy.notices,
            tier=tier,
            tier_reason=tier_reason,
        )

    return SignatureCheckResult(
        tier=tier,
        tier_reason=tier_reason,
        checked_contexts=tuple(contexts_to_check),
        notices=policy.notices,
    )


def verify_commit(gh_bin: str, sha: str, policy: SignaturePolicy, repo_dir: str) -> None:
    pulls_ep = f"repos/{REPO}/commits/{sha}/pulls"
    pulls = gh_api_json(gh_bin, pulls_ep, sha, "PR 关联")
    if not isinstance(pulls, list):
        fail(f"提交 {sha} 的 PR 关联接口未返回 JSON 数组")

    candidates = []
    for pr in pulls:
        if not isinstance(pr, dict):
            continue
        pr_num = pr.get("number")
        if not isinstance(pr_num, int) or isinstance(pr_num, bool) or pr_num <= 0:
            continue
        merged_at = pr.get("merged_at")
        if not isinstance(merged_at, str) or not merged_at.strip():
            continue
        merge_sha = pr.get("merge_commit_sha")
        if not isinstance(merge_sha, str) or merge_sha.strip().lower() != sha.lower():
            continue
        if not valid_pr_base(pr):
            continue
        head = pr.get("head")
        if not isinstance(head, dict):
            continue
        head_sha = head.get("sha")
        if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha.strip()):
            continue
        candidates.append((pr_num, head_sha.strip().lower()))

    if not candidates:
        fail(
            f"提交 {sha} 未关联已合入 {REPO}:{BASE_BRANCH} 且 merge_commit_sha 匹配的 PR（疑似直接推送 {BASE_BRANCH}、PR 未合入或 base 仓库/分支缺失）"
        )

    last_reason = ""
    for pr_num, head_sha in candidates:
        # 1. 拉取完整 PR 详情校验 merged === true 与 merged_by 身份（commits/{sha}/pulls 不含 merged_by）
        pr_ep = f"repos/{REPO}/pulls/{pr_num}"
        pr_detail = gh_api_json(gh_bin, pr_ep, sha, f"PR #{pr_num} 详情")
        if not isinstance(pr_detail, dict):
            fail(f"提交 {sha} 的 PR #{pr_num} 详情接口未返回 JSON 对象")
        if pr_detail.get("merged") is not True:
            last_reason = f"提交 {sha}（PR #{pr_num}）详情 merged 非 true（merged={pr_detail.get('merged')!r}）"
            continue
        detail_merged_at = pr_detail.get("merged_at")
        if not isinstance(detail_merged_at, str) or not detail_merged_at.strip():
            last_reason = f"提交 {sha}（PR #{pr_num}）详情缺少 merged_at"
            continue
        detail_merge_sha = pr_detail.get("merge_commit_sha")
        if not isinstance(detail_merge_sha, str) or detail_merge_sha.strip().lower() != sha.lower():
            last_reason = f"提交 {sha}（PR #{pr_num}）详情 merge_commit_sha 不匹配"
            continue
        if not valid_pr_base(pr_detail):
            last_reason = f"提交 {sha}（PR #{pr_num}）详情目标仓库/分支不是 {REPO}:{BASE_BRANCH}"
            continue
        detail_head = pr_detail.get("head")
        if not isinstance(detail_head, dict) or str(detail_head.get("sha") or "").strip().lower() != head_sha:
            last_reason = f"提交 {sha}（PR #{pr_num}）详情 head.sha 与关联结果不一致"
            continue

        ok_mb, mb_info = validate_actor(
            pr_detail.get("merged_by"), policy.trusted_actors, f"PR #{pr_num} 合并者 merged_by", sha
        )
        if not ok_mb:
            last_reason = mb_info
            continue

        try:
            sig_res = verify_head_signatures(
                repo=REPO,
                pr_num=pr_num,
                head_sha=head_sha,
                policy=policy,
                base_contexts=REVIEW_CONTEXTS,
                caller_tier=None,
                changed_files=lambda: git_commit_changed_files(repo_dir, sha),
                merger_login=mb_info,
                gh_bin=gh_bin,
            )
        except SignatureCheckError as exc:
            if exc.tier is not None:
                print(f"deploy-gate: PR #{pr_num} tier={exc.tier} reason={exc.tier_reason}")
            fail(exc.message)
        print(f"deploy-gate: PR #{pr_num} tier={sig_res.tier} reason={sig_res.tier_reason}")
        return

    fail(last_reason or f"提交 {sha} 未通过 {review_label()} 审阅与身份核验")


def review_label() -> str:
    return " & ".join(REVIEW_CONTEXTS)


def validate_review_contexts(contexts) -> tuple:
    """校验审阅 context 列表：非空、字符串、无首尾空白、可打印 ASCII、不重复。"""
    if contexts is None:
        return (DEFAULT_REVIEW_CONTEXT,)
    if not isinstance(contexts, list) or not contexts or len(contexts) > MAX_REVIEW_CONTEXTS:
        fail("审阅 context 列表必须为 1..16 项")
    seen = []
    for ctx in contexts:
        if (not isinstance(ctx, str) or not ctx or ctx != ctx.strip() or not ctx.isascii()
                or not ctx.isprintable() or len(ctx) > MAX_REVIEW_CONTEXT_LEN or ctx in seen):
            fail(f"审阅 context 非法：{ctx!r}")
        seen.append(ctx)
    return tuple(seen)


def cmd_merge(args):
    sha = args.match_head_commit.lower()
    if not SHA_RE.fullmatch(sha) or not re.fullmatch(r"[1-9][0-9]*", args.pr):
        fail("需要正整数 PR 编号与完整 --match-head-commit SHA")
    scripts = os.path.join(args.dest_root, "scripts")
    installed = os.path.join(scripts, "lib", "deploy_gate.py")
    if os.path.realpath(__file__) != installed or read_safe_owned_file(
            os.path.join(scripts, "repository"), "repository", exact_mode=0o600) != REPO + "\n":
        fail("合并必须使用目标仓库已安装的门禁")
    try:
        policy = load_signature_policy(args.dest_root)
    except SignatureCheckError as exc:
        for notice in exc.notices:
            print(f"deploy-gate: {notice}", flush=True)
        fail(exc.message)
    for notice in policy.notices:
        print(f"deploy-gate: {notice}", flush=True)
    gh_bin = resolve_production_gh()
    actor = gh_api_json(gh_bin, "user", sha, "合并者")
    trusted, merger_info = validate_actor(actor, policy.trusted_actors, "合并者", sha)
    if not trusted:
        fail(merger_info)
    pr = gh_api_json(gh_bin, f"repos/{REPO}/pulls/{args.pr}", sha, "PR")
    if (not isinstance(pr, dict) or not valid_pr_base(pr) or pr.get("state") != "open"
            or pr.get("merged") is not False or not isinstance(pr.get("head"), dict)
            or str(pr["head"].get("sha") or "").lower() != sha):
        fail("PR 目标、状态或 --match-head-commit 不匹配")
    try:
        sig_res = verify_head_signatures(
            repo=REPO,
            pr_num=args.pr,
            head_sha=sha,
            policy=policy,
            base_contexts=REVIEW_CONTEXTS,
            caller_tier=None,
            changed_files=lambda: fetch_pr_changed_files(gh_bin, REPO, args.pr, sha, pr),
            merger_login=merger_info,
            gh_bin=gh_bin,
        )
    except SignatureCheckError as exc:
        if exc.tier is not None:
            print(f"deploy-gate: PR #{args.pr} tier={exc.tier} reason={exc.tier_reason}")
        fail(exc.message)
    print(f"deploy-gate: PR #{args.pr} tier={sig_res.tier} reason={sig_res.tier_reason}")
    try:
        subprocess.run(
            [gh_bin, "pr", "merge", args.pr, "--squash", "--match-head-commit", sha,
             "--repo", f"github.com/{REPO}"],
            stdin=subprocess.DEVNULL, check=True, timeout=GH_TIMEOUT_SECONDS,
        )
    except (subprocess.SubprocessError, OSError):
        fail("合并未确认，请核对远端状态")


def cmd_verify(args) -> None:
    target = args.target.strip()
    if not SHA_RE.fullmatch(target):
        fail(f"目标提交 SHA 非法：{target}")
    target = target.lower()
    if not git_commit_exists(args.repo_dir, target):
        fail(f"目标提交不存在于源仓库：{target}")

    try:
        policy = load_signature_policy(args.dest_root)
    except SignatureCheckError as exc:
        for notice in exc.notices:
            print(f"deploy-gate: {notice}", flush=True)
        fail(exc.message)
    for notice in policy.notices:
        print(f"deploy-gate: {notice}", flush=True)

    last_sha = read_last_deployed(args.dest_root)
    if last_sha is None:
        commits = [target]
    else:
        if not git_commit_exists(args.repo_dir, last_sha):
            fail(f"last-deployed 记录的提交（{last_sha}）不存在于源仓库历史中")
        if not git_is_ancestor(args.repo_dir, last_sha, target):
            fail(
                f"last-deployed（{last_sha}）不是目标提交（{target}）的祖先（疑似主干历史被改写或回退）"
            )
        commits = git_first_parent_commits(args.repo_dir, last_sha, target)

    if not commits:
        sys.exit(0)

    gh_bin = resolve_production_gh()
    for sha in commits:
        verify_commit(gh_bin, sha, policy, args.repo_dir)

    sys.exit(0)


def ensure_real_dir(path: str, mode: int, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            fail(f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}", code=2)
        try:
            os.mkdir(path, mode)
        except FileExistsError:
            st = os.lstat(path)
        except OSError as mk_exc:
            fail(f"无法创建 {label}（{path}）：{sanitize_err(str(mk_exc))}", code=2)
        else:
            return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        fail(f"{label} 非真实目录（拒绝写入）：{path}", code=2)


def cmd_record(args) -> None:
    sha = args.sha.strip()
    if not SHA_RE.fullmatch(sha):
        fail(f"拒绝写入非法 SHA：{sha}", code=2)
    sha = sha.lower()

    dest_root = args.dest_root
    ensure_real_dir(dest_root, 0o700, "部署根目录")
    dirs, target_file = resolve_cursor(dest_root)
    for d in dirs:
        ensure_real_dir(d, 0o700, f"部署门禁状态目录 {os.path.basename(d)}")
    gate_dir = os.path.dirname(target_file)
    try:
        st = os.lstat(target_file)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            fail(f"无法检查 last-deployed（{target_file}）：{sanitize_err(str(exc))}", code=2)
    else:
        if args.no_overwrite:
            fail(f"游标文件已存在，拒绝覆盖：{target_file}", code=3)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            fail(f"last-deployed 非普通文件（拒绝写入）：{target_file}", code=2)
        if st.st_uid != os.getuid():
            fail(f"last-deployed 属主不匹配当前用户（拒绝写入）：{target_file}", code=2)

    tmp_name = f".last-deployed.{os.getpid()}.{secrets.token_hex(6)}"
    tmp_path = os.path.join(gate_dir, tmp_name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        os.write(fd, (sha + "\n").encode("ascii"))
        os.fsync(fd)
        os.close(fd)
        fd = -1
        if args.no_overwrite:
            os.link(tmp_path, target_file)
            os.unlink(tmp_path)
        else:
            os.replace(tmp_path, target_file)
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        if args.no_overwrite and exc.errno == errno.EEXIST:
            fail(f"游标文件已存在，拒绝覆盖：{target_file}", code=3)
        fail(f"写入 last-deployed 失败（{target_file}）：{sanitize_err(str(exc))}", code=2)


def main():
    global REPO, REVIEW_CONTEXTS
    parser = argparse.ArgumentParser(description="deploy-main 审阅门禁")
    sub = parser.add_subparsers(dest="cmd", required=True)
    verify = sub.add_parser("verify", allow_abbrev=False)
    verify.add_argument("--repo-dir", required=True)
    verify.add_argument("--target", required=True)
    merge = sub.add_parser("merge", allow_abbrev=False)
    merge.add_argument("--pr", required=True)
    merge.add_argument("--match-head-commit", required=True)
    record = sub.add_parser("record", allow_abbrev=False)
    record.add_argument("--sha", required=True)
    record.add_argument("--no-overwrite", action="store_true")
    for command in (verify, merge, record):
        command.add_argument("--dest-root", required=True)
    for command in (verify, merge):
        command.add_argument("--repo", required=True)
        command.add_argument("--review-context", action="append", dest="review_contexts")
    args = parser.parse_args()
    if args.cmd == "record":
        return cmd_record(args)
    REPO = args.repo
    if not REPO_RE.fullmatch(REPO) or ".." in REPO:
        fail("仓库名非法")
    REVIEW_CONTEXTS = validate_review_contexts(args.review_contexts)
    if args.cmd == "merge":
        return cmd_merge(args)
    cmd_verify(args)


if __name__ == "__main__":
    main()
