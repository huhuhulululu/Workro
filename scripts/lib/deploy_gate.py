#!/usr/bin/env python3
"""Workro deploy gate and shared commit signature verifier.

Required review contexts default to 88/review and can be overridden by repeated
--review-context=CTX arguments (from WORKRO_CONFIG_DIR/deploy.json "review_contexts").
All required contexts must pass (AND): for each required context, the latest status
on that exact head must be success and its creator an allowed non-bot User.
Caller-declared high-tier PRs require both 88/review and 88/blind; any 88/blind
status present on the head must be valid at any tier.
"""

import argparse
from dataclasses import dataclass
import errno
from functools import lru_cache
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import unicodedata

sys.dont_write_bytecode = True

REPO = None
BASE_BRANCH = "main"
DEFAULT_REVIEW_CONTEXT = "88/review"
BLIND_REVIEW_CONTEXT = "88/blind"
REVIEW_CONTEXTS = (DEFAULT_REVIEW_CONTEXT,)
MAX_REVIEW_CONTEXTS = 16
MAX_REVIEW_CONTEXT_LEN = 255
DEPLOY_ROOT_ENV = "WORKRO_DEPLOY_ROOT"
MAX_STATUSES_API_PAGES = 20
CALLER_TIER_REASONS = {
    "merge-pr": "merge_pr_tier_option",
}
PRODUCTION_GH_PATHS = (
    "/opt/homebrew/bin/gh",
    "/usr/local/bin/gh",
    "/usr/bin/gh",
    "/bin/gh",
)
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
LOGIN_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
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
        self.code, self.message, self.notices = code, message, tuple(notices)
        self.tier, self.tier_reason = tier, tier_reason


@dataclass(frozen=True)
class SignaturePolicy:
    trusted_actors: frozenset
    trusted_signers: object = None
    notices: tuple = ()
    high_tier_paths: tuple = ()


@dataclass(frozen=True)
class SignatureCheckResult:
    tier: str
    tier_reason: str
    checked_contexts: tuple
    notices: tuple


def _check_dir_no_symlink(path: str, label: str, code: str = "policy_invalid") -> bool:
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
    try:
        return _check_dir_no_symlink(path, label)
    except SignatureCheckError as exc:
        fail(exc.message)
        return False


def _read_fd_utf8(fd: int, max_bytes: int, label: str, code: str, suffix: str = "") -> str:
    chunks, total = [], 0
    while total <= max_bytes:
        chunk = os.read(fd, max_bytes + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise SignatureCheckError(code, f"{label} 超出大小上限（{max_bytes} 字节）{suffix}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise SignatureCheckError(code, f"{label} 非合法 UTF-8{suffix}") from None


def _check_owned_stat(st, path: str, label: str, code: str, require_private: bool, exact_mode) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不是普通文件：{path}")
    if (require_private or exact_mode is not None) and st.st_uid != os.getuid():
        raise SignatureCheckError(code, f"{label} 属主不匹配当前用户：{path}")
    if exact_mode is not None and stat.S_IMODE(st.st_mode) != exact_mode:
        raise SignatureCheckError(code, f"{label} 权限必须为 {exact_mode:04o}（当前 {stat.S_IMODE(st.st_mode):04o}）：{path}")
    if exact_mode is None and require_private and (st.st_mode & 0o022) != 0:
        raise SignatureCheckError(code, f"{label} 权限过宽（组或他人可写）：{path}")


def _read_safe_owned_file(path: str, label: str, max_bytes: int = 65536, require_private: bool = False,
                          exact_mode: int = None, code: str = "policy_invalid"):
    """安全读取属主普通文件（拒 symlink、拒非普通文件、校验属主与权限）。缺失返回 None。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise SignatureCheckError(code, f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}") from None
    if stat.S_ISLNK(st.st_mode):
        raise SignatureCheckError(code, f"{label} 不得为符号链接：{path}")
    _check_owned_stat(st, path, label, code, require_private, exact_mode)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SignatureCheckError(code, f"读取 {label} 失败（{path}）：{sanitize_err(str(exc))}") from None
    try:
        _check_owned_stat(os.fstat(fd), path, label, code, require_private, exact_mode)
        return _read_fd_utf8(fd, max_bytes, label, code, suffix=f"：{path}")
    except OSError as exc:
        raise SignatureCheckError(code, f"读取 {label} 失败（{path}）：{sanitize_err(str(exc))}") from None
    finally:
        os.close(fd)


def read_safe_owned_file(path: str, label: str, max_bytes: int = 65536, require_private: bool = False, exact_mode: int = None):
    try:
        return _read_safe_owned_file(path, label, max_bytes=max_bytes, require_private=require_private, exact_mode=exact_mode)
    except SignatureCheckError as exc:
        fail(exc.message)
        return None


_DEPLOY_ROOT_GUIDANCE = "请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root"


def _read_regular_small(path: str, label: str, code: str, max_bytes: int = 65536, *, guidance: str = ""):
    """Read a small regular file without following a final symlink or blocking on a FIFO. Missing returns None."""
    suffix = f"；{guidance}" if guidance else ""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ENOENT:
            return None
        raise SignatureCheckError(code, f"{label} unreadable ({sanitize_err(str(exc))}){suffix}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SignatureCheckError(code, f"{label} is not a regular file{suffix}")
        return _read_fd_utf8(fd, max_bytes, label, code, suffix=suffix)
    except OSError as exc:
        raise SignatureCheckError(code, f"{label} unreadable ({sanitize_err(str(exc))}){suffix}") from None
    finally:
        os.close(fd)


def _validated_deploy_root(value, *, strip: bool = True, check_tilde: bool = True) -> str:
    if not isinstance(value, str):
        raise SignatureCheckError("deploy_config_invalid", f"deploy_root 必须是字符串；{_DEPLOY_ROOT_GUIDANCE}")
    raw = value.strip() if strip else value
    if check_tilde and "~" in raw:
        raise SignatureCheckError("deploy_tilde_unsupported", f"deploy_root 不得包含 ~（请使用不含 ~ 的绝对路径）；{_DEPLOY_ROOT_GUIDANCE}")
    if not os.path.isabs(raw) or "\0" in raw:
        raise SignatureCheckError("deploy_config_invalid", f"deploy_root 必须是绝对路径；{_DEPLOY_ROOT_GUIDANCE}")
    try:
        mode = os.stat(raw).st_mode
    except OSError as exc:
        raise SignatureCheckError("deploy_root_unavailable", f"部署根目录无法访问（{exc.strerror}）；{_DEPLOY_ROOT_GUIDANCE}") from None
    if not stat.S_ISDIR(mode) or not (mode & 0o444) or not (mode & 0o111) or not os.access(raw, os.R_OK | os.X_OK):
        raise SignatureCheckError("deploy_root_unavailable", f"部署根目录必须是可读取、可进入的目录；{_DEPLOY_ROOT_GUIDANCE}")
    return os.path.realpath(raw)


def _require_abs_home(env, label: str) -> str:
    home = env.get("HOME")
    if not isinstance(home, str) or not home or not os.path.isabs(home) or "\0" in home:
        raise SignatureCheckError("deploy_home_invalid", f"HOME 缺失或不是绝对路径（无法定位{label}）；{_DEPLOY_ROOT_GUIDANCE}")
    return home


def _marker_deploy_root(home: str):
    marker = os.path.join(home, ".local", "state", "workro", "deploy-root")
    code, detail = "deploy_root_unset", f"部署标记无效或缺少 last-deployed；{_DEPLOY_ROOT_GUIDANCE}"
    try:
        mode = os.lstat(marker).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        raise SignatureCheckError(code, detail) from None
    if not stat.S_ISREG(mode) or not (mode & 0o444):
        raise SignatureCheckError(code, detail)
    try:
        text = _read_regular_small(marker, "deploy-root", code) or ""
        raw = text[:-1] if text.endswith("\n") else text
        if not os.path.isabs(raw) or any(c in raw for c in "\0\n\r"):
            raise SignatureCheckError(code, detail)
        pointer = os.path.join(raw, "state", "deploy-main", "last-deployed")
        pmode = os.lstat(pointer).st_mode
        if not stat.S_ISREG(pmode) or not (pmode & 0o444):
            raise SignatureCheckError(code, detail)
        fd = os.open(pointer, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
    except (SignatureCheckError, OSError, ValueError):
        raise SignatureCheckError(code, detail) from None
    return _validated_deploy_root(raw, strip=False, check_tilde=False)


def resolve_deploy_root(environ=None) -> str:
    """Resolve deploy root from WORKRO_DEPLOY_ROOT, deploy.json, or HOME marker.

    Deliberately stricter than engine_pin: never expands '~' itself (any tilde in
    WORKRO_CONFIG_DIR, WORKRO_DEPLOY_ROOT or deploy_root refuses with a named reason),
    and refuses when HOME is needed (default config directory or marker) but missing or
    not absolute. For absolute paths, resolution matches engine_pin (links and '..' included).
    """
    env = os.environ if environ is None else environ
    raw_cfg = env.get("WORKRO_CONFIG_DIR")
    config_dir = None
    if isinstance(raw_cfg, str) and raw_cfg.strip():
        config_dir = raw_cfg.strip()
        if "~" in config_dir:
            raise SignatureCheckError("deploy_tilde_unsupported", f"WORKRO_CONFIG_DIR 不得包含 ~（请使用不含 ~ 的绝对路径）；{_DEPLOY_ROOT_GUIDANCE}")
        if "\0" in config_dir:
            raise SignatureCheckError("deploy_config_invalid", f"WORKRO_CONFIG_DIR 包含非法字符；{_DEPLOY_ROOT_GUIDANCE}")
    if DEPLOY_ROOT_ENV in env:
        return _validated_deploy_root(env[DEPLOY_ROOT_ENV])
    if config_dir is None:
        config_dir = os.path.join(_require_abs_home(env, "默认配置目录"), ".config", "workro")
    text = _read_regular_small(os.path.join(config_dir, "deploy.json"), "deploy.json", "deploy_config_invalid", guidance=_DEPLOY_ROOT_GUIDANCE)
    if text is not None:
        try:
            doc = json.loads(text)
        except (ValueError, RecursionError):
            raise SignatureCheckError("deploy_config_invalid", f"deploy.json 不是合法 JSON；{_DEPLOY_ROOT_GUIDANCE}") from None
        if not isinstance(doc, dict):
            raise SignatureCheckError("deploy_config_invalid", f"deploy.json 必须是 JSON 对象；{_DEPLOY_ROOT_GUIDANCE}")
        if "deploy_root" in doc:
            return _validated_deploy_root(doc["deploy_root"])
    root = _marker_deploy_root(_require_abs_home(env, "部署标记"))
    if root is not None:
        return root
    raise SignatureCheckError("deploy_root_unset", f"无法解析部署根目录；{_DEPLOY_ROOT_GUIDANCE}")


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
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.lower().endswith("[bot]"):
            raise SignatureCheckError(code, f"{name} 第 {lineno} 行禁止配置 [bot] 账户（{line}）：{path}")
        if not LOGIN_RE.fullmatch(line):
            raise SignatureCheckError(code, f"{name} 第 {lineno} 行包含非法 GitHub 登录名（{line!r}）：{path}")
        actors.add(line.lower())
    if not actors:
        raise SignatureCheckError(code, f"{name} 白名单文件无有效账户条目：{path}")
    return frozenset(actors)


def _norm_nfc(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


@lru_cache(maxsize=None)
def _load_high_tier_paths(gate_dir):
    code = "high_tier_paths_invalid"
    raw = _read_safe_owned_file(os.path.join(gate_dir, "high-tier-paths"), "high-tier-paths",
                                exact_mode=0o600, code=code)
    if raw is None:
        return ()
    entries = []
    for line_no, line in enumerate(raw.split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        path = line.removesuffix("/")
        if (line != line.strip() or line.startswith("~") or any(c in line for c in "*?[]{}!\\\0")
                or not line.isprintable()
                or any(part in ("", ".", "..") for part in path.split("/"))):
            raise SignatureCheckError(code, f"high-tier-paths line {line_no}: invalid path")
        entries.append((line, _norm_nfc(path)))
    if not entries:
        raise SignatureCheckError(code, "high-tier-paths has no entries")
    return tuple(entries)


def first_path_match(entries, changed_files):
    paths = {_norm_nfc(path) for path in changed_files}
    directories = set()
    for path in paths:
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            if path in directories:
                break
            directories.add(path)
    for entry, path in entries:
        if path in paths or (entry.endswith("/") and path in directories):
            return entry
    return None


def load_signature_policy(dest_root: str) -> SignaturePolicy:
    """Reload the actor and signer files; snapshot the optional path list once."""
    state_dir = os.path.join(dest_root, "state")
    gate_dir = os.path.join(state_dir, "deploy-main")
    actors_file = os.path.join(gate_dir, "trusted-actors")
    if not _check_dir_no_symlink(state_dir, "部署状态目录 state", code="trusted_actors_invalid"):
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
    if not _check_dir_no_symlink(gate_dir, "部署门禁状态目录 deploy-main", code="trusted_actors_invalid"):
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
    raw_actors = _read_safe_owned_file(actors_file, "trusted-actors 白名单文件", exact_mode=0o600, code="trusted_actors_invalid")
    if raw_actors is None:
        raise SignatureCheckError("trusted_actors_invalid", "缺少 trusted-actors 白名单")
    trusted_actors = _parse_login_allowlist(raw_actors, "trusted-actors", actors_file, "trusted_actors_invalid")
    signers_file = os.path.join(gate_dir, "trusted-signers")
    raw_signers = _read_safe_owned_file(signers_file, "trusted-signers 签名白名单文件", exact_mode=0o600, code="trusted_signers_invalid")
    notices = []
    signers = None
    if raw_signers is None:
        notices.append("trusted-signers absent: signer-differs rule off (using trusted-actors for 88/*)")
    else:
        signers = _parse_login_allowlist(raw_signers, "trusted-signers", signers_file, "trusted_signers_invalid")
    paths = _load_high_tier_paths(gate_dir)
    if not paths:
        notices.append("high-tier-paths absent: path tiers are off")
    return SignaturePolicy(trusted_actors, signers, tuple(notices), paths)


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
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise SignatureCheckError("api_failed", f"提交 {context_sha} 的 {label} 查询超时（gh api {endpoint}）") from None
    except OSError as exc:
        raise SignatureCheckError("api_failed", f"提交 {context_sha} 无法执行 gh（{label}）：{sanitize_err(str(exc))}") from None
    if cp.returncode != 0:
        err_msg = sanitize_err(cp.stderr or cp.stdout)
        low = err_msg.lower()
        if "rate limit" in low or "http 429" in low or "secondary rate" in low:
            raise SignatureCheckError("api_failed", f"提交 {context_sha} 的 {label} 遇 GitHub API 限流：{err_msg}")
        raise SignatureCheckError("api_failed", f"提交 {context_sha} 的 {label} 查询失败（gh api rc={cp.returncode}）：{err_msg or '未知错误'}")
    try:
        return json.loads(cp.stdout)
    except (ValueError, RecursionError) as exc:
        raise SignatureCheckError("api_failed", f"提交 {context_sha} 的 {label} 返回非法 JSON：{sanitize_err(str(exc))}") from None


def gh_api_json(gh_bin: str, endpoint: str, context_sha: str, label: str):
    try:
        return _gh_api_json_strict(gh_bin, endpoint, context_sha, label)
    except SignatureCheckError as exc:
        fail(exc.message)
        return None


def validate_merger_user(merger_user, policy: SignaturePolicy, sha: str) -> str:
    """Validate gh signed-in user for ship and merge-pr.sh; return raw login."""
    if not isinstance(merger_user, dict) or not isinstance(merger_user.get("login"), str) or not merger_user["login"]:
        raise SignatureCheckError("merger_missing", "gh signed-in login missing")
    ok, info = validate_actor(merger_user, policy.trusted_actors, "合并者", sha)
    if not ok:
        raise SignatureCheckError("merger_untrusted", info)
    return merger_user["login"]


def validate_actor(actor, allowlist: frozenset, role_label: str, sha: str):
    """校验 GitHub 账户身份：必须存在、不裁剪空白、符合 LOGIN_RE、非 Bot、type 精确为 'User' 且在白名单内。"""
    if not isinstance(actor, dict):
        return False, f"提交 {sha} 的 {role_label} 缺失（拒绝未知身份）"
    login = actor.get("login")
    if not isinstance(login, str) or not login:
        return False, f"提交 {sha} 的 {role_label} 缺少 login（拒绝未知身份）"
    login_low = login.lower()

    actor_type = actor.get("type")
    if isinstance(actor_type, str) and actor_type.lower() == "bot":
        return False, f"提交 {sha} 的 {role_label} 为 Bot 账户（{login!r}），拒绝 [bot]/App 令牌操作"
    if login_low.endswith("[bot]"):
        return False, f"提交 {sha} 的 {role_label} 为 [bot] 账户（{login!r}），拒绝机器人身份"
    if not LOGIN_RE.fullmatch(login):
        return False, f"提交 {sha} 的 {role_label} 登录名格式非法（{login!r}）"
    if not isinstance(actor_type, str) or actor_type != "User":
        return (
            False,
            f"提交 {sha} 的 {role_label} 类型缺失或非 User（{login}, type={actor_type!r}），仅接受精确 type='User' 账户",
        )
    if login_low not in allowlist:
        return False, f"提交 {sha} 的 {role_label}（{login}）不在信任白名单中"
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
    label = f"PR #{pr_num} 头提交 {head_sha} statuses"
    try:
        data = api_json(ep, head_sha, label) if api_json is not None else _gh_api_json_strict(gh_bin, ep, head_sha, label)
    except SignatureCheckError as exc:
        raise SignatureCheckError("statuses_unverified", exc.message) from None
    if not isinstance(data, list):
        raise SignatureCheckError("statuses_unverified", f"PR #{pr_num} head {head_sha} 的 statuses 接口未返回 JSON 数组")
    return data


def _first_status_id(page_data: list, head_sha: str, pr_num) -> int:
    if not page_data:
        raise SignatureCheckError("statuses_unverified", f"PR #{pr_num} head {head_sha} 的 statuses 首页为空，无法确认分页快照一致")
    first = page_data[0]
    if not isinstance(first, dict):
        raise SignatureCheckError("statuses_unverified", f"PR #{pr_num} head {head_sha} 的 statuses 首条不是 JSON 对象")
    entry_id = first.get("id")
    if isinstance(entry_id, bool) or not isinstance(entry_id, int):
        raise SignatureCheckError("statuses_unverified", f"PR #{pr_num} head {head_sha} 的 statuses 首条缺少合法整数 id（{entry_id!r}）")
    return entry_id


def fetch_head_statuses(gh_bin, repo: str, head_sha: str, pr_num, api_json=None) -> list:
    page1_ep = f"repos/{repo}/commits/{head_sha}/statuses?per_page=100"
    for attempt in range(2):
        statuses, page, first_page = [], 1, None
        while True:
            ep = page1_ep if page == 1 else f"{page1_ep}&page={page}"
            data = _fetch_status_page(gh_bin, ep, head_sha, pr_num, api_json=api_json)
            if page == 1:
                first_page = data
            statuses.extend(data)
            if len(statuses) > MAX_STATUSES_API_PAGES * 100:
                raise SignatureCheckError(
                    "statuses_page_limit_exceeded",
                    f"statuses_page_limit_exceeded: PR #{pr_num} head {head_sha} 的 statuses 超过 {MAX_STATUSES_API_PAGES} 页（{MAX_STATUSES_API_PAGES * 100} 条）上限",
                )
            if len(data) < 100:
                break
            page += 1
        # Exactly 100 statuses (page 1 full, page 2 empty) counts as one page:
        # had a new status been inserted between the two reads, the last entry of
        # page 1 would have moved to page 2, so an empty page 2 proves that
        # nothing was inserted; no page-1 re-check or id is needed.
        if page == 1 or (page == 2 and not data):
            return statuses
        first_id = _first_status_id(first_page, head_sha, pr_num)
        recheck_id = _first_status_id(_fetch_status_page(gh_bin, page1_ep, head_sha, pr_num, api_json=api_json), head_sha, pr_num)
        if first_id == recheck_id:
            return statuses
        if attempt == 1:
            raise SignatureCheckError(
                "statuses_snapshot_unstable",
                f"statuses_snapshot_unstable: PR #{pr_num} head {head_sha} 的 statuses 在分页读取期间连续两次发生变化，请稍后重试（retry later）",
            )
    raise SignatureCheckError("statuses_snapshot_unstable", f"statuses_snapshot_unstable: PR #{pr_num} head {head_sha} 请稍后重试（retry later）")


def _validate_merger_login(merger_login, head_sha: str, pr_num: str, context_label: str = ""):
    if not isinstance(merger_login, str) or not merger_login:
        return None, "merger_missing", f"PR #{pr_num} head {head_sha} 缺少合并者登录名{context_label}"
    if not LOGIN_RE.fullmatch(merger_login):
        return None, "merger_invalid", f"PR #{pr_num} head {head_sha} 合并者登录名格式非法（{merger_login!r}）"
    return merger_login.lower(), "", ""


def check_review_context(statuses, context, allowlist, head_sha, pr_num, *,
                         merger_login=None, require_differs_from_merger: bool = False, case_insensitive: bool = False):
    """单个 context：最新一条须为 success 且创建者受信任（case_insensitive 时按 casefold 折叠）。"""
    ctx_key = context.casefold() if case_insensitive else context
    entries = [
        s for s in statuses
        if isinstance(s, dict) and (
            (isinstance(s.get("context"), str) and s["context"].casefold() == ctx_key)
            if case_insensitive else (s.get("context") == context)
        )
    ]
    not_success_code = ("blind_not_success" if ctx_key == BLIND_REVIEW_CONTEXT
                        else "review_not_success" if ctx_key == DEFAULT_REVIEW_CONTEXT
                        else "signature_not_success")
    if not entries:
        return False, not_success_code, f"PR #{pr_num} head {head_sha} 缺少 {context} 状态"
    # GitHub REST API 按时间倒序返回 statuses，首条即最新状态
    latest = entries[0]
    if latest.get("state") != "success":
        return False, not_success_code, f"PR #{pr_num} head {head_sha} 的最新 {context} 状态为 {latest.get('state') or '未知'}（要求 success）"
    ok_actor, info = validate_actor(latest.get("creator"), allowlist, f"PR #{pr_num} head {head_sha} 的 {context} 创建者 creator", head_sha)
    if not ok_actor:
        return False, "signature_untrusted", info
    if require_differs_from_merger:
        merger_low, mcode, mmsg = _validate_merger_login(merger_login, head_sha, pr_num, f"，无法校验 {context} 签名者分离")
        if merger_low is None:
            return False, mcode, mmsg
        if info == merger_low:
            return False, "signer_matches_merger", f"PR #{pr_num} head {head_sha} 的 {context} 创建者（{info}）不得与合并者（{merger_low}）相同"
    return True, "", info


def fetch_pr_changed_files(repo, pr_num, head_sha, pr, api_json):
    endpoint = f"repos/{repo}/pulls/{pr_num}"
    expected = pr.get("changed_files")

    def incomplete(detail):
        raise SignatureCheckError("changed_files_incomplete", f"PR #{pr_num}: {detail}")

    def get(url):
        try:
            return api_json(url, head_sha, "changed files")
        except SignatureCheckError as exc:
            incomplete(exc.message)

    if type(expected) is not int or not 0 <= expected <= 3000:
        incomplete("invalid or unavailable changed_files count")
    names, paths = set(), []
    page, count = 1, 0
    while True:
        rows = get(f"{endpoint}/files?per_page=100&page={page}")
        if not isinstance(rows, list) or len(rows) > 100:
            incomplete(f"invalid files page {page}")
        for row in rows:
            if not isinstance(row, dict) or row.get("status") not in (
                    "added", "modified", "removed", "renamed", "copied", "changed", "unchanged"):
                incomplete("invalid file status")
            fields = ["filename"]
            if row["status"] == "renamed" or "previous_filename" in row:
                fields.append("previous_filename")
            for field in fields:
                path = row.get(field)
                if (not isinstance(path, str) or "\0" in path
                        or any(part in ("", ".", "..") for part in path.split("/"))):
                    incomplete(f"invalid {field}")
                paths.append(path)
            if row["filename"] in names:
                incomplete("duplicate filename")
            names.add(row["filename"])
        count += len(rows)
        if len(rows) < 100 or count > expected:
            break
        page += 1
    if count != expected:
        incomplete("file count mismatch")
    # The files endpoint is keyed by PR number, not by commit. Bind the pages
    # to the open PR observed before the first request.
    current = get(endpoint)
    if (not isinstance(current, dict) or current.get("state") != "open" or current.get("merged") is not False
            or current.get("changed_files") != expected or not isinstance(current.get("head"), dict)
            or current["head"].get("sha") != pr["head"]["sha"] or not isinstance(current.get("base"), dict)
            or current["base"].get("ref") != pr["base"]["ref"] or current["base"].get("sha") != pr["base"].get("sha")):
        incomplete("PR changed while reading files")
    return paths


def commit_changed_files(repo_dir, sha):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

    def git(*args, code="changed_files_incomplete"):
        try:
            return subprocess.run(["git", "-C", repo_dir, *args], env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=30, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            raise SignatureCheckError(code, f"cannot read {sha} first-parent diff ({args[0]})") from None

    # Read the object itself, even when Git's shallow boundary hides its parent.
    headers = git("cat-file", "commit", sha).partition(b"\n\n")[0]
    parent = next((line[7:].decode("ascii") for line in headers.split(b"\n") if line.startswith(b"parent ")), None)
    revisions = ["--root", sha]
    if parent is not None:
        git("cat-file", "-e", parent + "^{commit}", code="commit_parent_unavailable")
        revisions = [parent, sha]
    raw = git("diff-tree", "-r", "--no-commit-id", "--no-renames", "--no-ext-diff", "--no-textconv",
              "--ignore-submodules=none", "--no-relative", "-O" + os.devnull, "--name-only", "-z", *revisions, "--")
    if raw and not raw.endswith(b"\0"):
        raise SignatureCheckError("changed_files_incomplete", f"truncated diff for {sha}")
    return [name.decode("utf-8", "surrogateescape") for name in raw.split(b"\0")[:-1]]


def format_tier_line(tool: str, pr_num, tier: str, tier_reason: str) -> str:
    return f"{tool}: PR #{pr_num} tier={tier} reason={tier_reason}"


def verify_head_signatures(*, repo: str, pr_num, head_sha: str, policy: SignaturePolicy,
                           base_contexts=(DEFAULT_REVIEW_CONTEXT,), caller_tier=None, caller=None,
                           merger_login=None, statuses=None, gh_bin=None, api_json=None,
                           pr_detail=None, commit=None) -> SignatureCheckResult:
    """Shared commit signature verifier for ship, merge-pr.sh, and deploy_gate (verify/merge)."""
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha.strip()):
        raise SignatureCheckError("invalid_head", f"非法的头提交 SHA：{head_sha!r}", notices=policy.notices)
    head_low = head_sha.strip().lower()
    if caller_tier not in (None, "small", "normal", "high"):
        raise SignatureCheckError("invalid_tier", f"非法的 tier：{caller_tier!r}", notices=policy.notices)
    if caller not in (None, "deploy-gate", *CALLER_TIER_REASONS):
        raise SignatureCheckError("invalid_caller", f"非法的 caller：{caller!r}", notices=policy.notices)
    if caller_tier in ("high", "normal", "small"):
        tier = "high" if caller_tier == "high" else "normal"
        tier_reason = CALLER_TIER_REASONS.get(caller, "caller")
    else:
        tier, tier_reason = "unknown", "tier_not_known"

    if policy.high_tier_paths and (pr_detail is not None or commit is not None):
        if commit is not None:
            paths = commit_changed_files(*commit)
        else:
            read = api_json or (lambda ep, sha, label: _gh_api_json_strict(gh_bin, ep, sha, label))
            paths = fetch_pr_changed_files(repo, pr_num, head_low, pr_detail, read)
        if tier != "high":
            match = first_path_match(policy.high_tier_paths, paths)
            tier, tier_reason = ("high", match) if match else ("normal", "no_path_match")

    def _err(code: str, msg: str):
        raise SignatureCheckError(code, msg, notices=policy.notices, tier=tier, tier_reason=tier_reason)

    merger_low = None
    if policy.trusted_signers is not None:
        merger_low, mcode, mmsg = _validate_merger_login(merger_login, head_low, pr_num)
        if merger_low is None:
            _err(mcode, mmsg)

    required = list(dict.fromkeys(list(base_contexts) + ([DEFAULT_REVIEW_CONTEXT, BLIND_REVIEW_CONTEXT] if tier == "high" else [])))
    if statuses is None:
        try:
            statuses = fetch_head_statuses(gh_bin, repo, head_low, pr_num, api_json=api_json)
        except SignatureCheckError as exc:
            _err(exc.code, exc.message)
    elif not isinstance(statuses, list):
        _err("statuses_unverified", f"PR #{pr_num} head {head_low} 的 statuses 接口未返回 JSON 数组")

    if policy.trusted_signers is not None:
        for idx, entry in enumerate(statuses):
            if not isinstance(entry, dict):
                _err("statuses_unverified", f"PR #{pr_num} head {head_low} 的 statuses 第 {idx + 1} 项不是 JSON 对象")

    contexts_to_check = list(required)
    if policy.trusted_signers is not None:
        if not any(c.casefold() == BLIND_REVIEW_CONTEXT for c in contexts_to_check) and any(
            isinstance(s.get("context"), str) and s["context"].casefold() == BLIND_REVIEW_CONTEXT for s in statuses
        ):
            contexts_to_check.append(BLIND_REVIEW_CONTEXT)
    elif BLIND_REVIEW_CONTEXT not in contexts_to_check and any(
        isinstance(s, dict) and s.get("context") == BLIND_REVIEW_CONTEXT for s in statuses
    ):
        contexts_to_check.append(BLIND_REVIEW_CONTEXT)

    first_code, reasons = None, []
    for ctx in contexts_to_check:
        use_signers = ctx.startswith("88/") and policy.trusted_signers is not None
        ok, code, info = check_review_context(
            statuses, ctx, policy.trusted_signers if use_signers else policy.trusted_actors,
            head_low, pr_num, merger_login=merger_login,
            require_differs_from_merger=use_signers, case_insensitive=use_signers,
        )
        if not ok:
            first_code = first_code or code
            reasons.append(info)

    if policy.trusted_signers is not None:
        checked_88 = {c.casefold() for c in contexts_to_check if c.startswith("88/")}
        seen_extra = set()
        for entry in statuses:
            ctx = entry.get("context")
            if not isinstance(ctx, str) or not ctx.startswith("88/"):
                continue
            key = ctx.casefold()
            if key in checked_88 or key in seen_extra:
                continue
            # GitHub returns statuses newest first; fold 88/* names with casefold before taking newest.
            seen_extra.add(key)
            ok_actor, info = validate_actor(entry.get("creator"), policy.trusted_signers, f"PR #{pr_num} head {head_low} 的 {ctx} 创建者 creator", head_low)
            if not ok_actor:
                first_code = first_code or "signature_untrusted"
                reasons.append(info)
            elif info == merger_low:
                first_code = first_code or "signer_matches_merger"
                reasons.append(f"PR #{pr_num} head {head_low} 的 {ctx} 创建者（{info}）不得与合并者（{merger_low}）相同")

    if reasons:
        _err(first_code or "signature_failed", "；".join(reasons))
    return SignatureCheckResult(tier=tier, tier_reason=tier_reason, checked_contexts=tuple(contexts_to_check), notices=policy.notices)


def _load_policy_or_fail(dest_root: str) -> SignaturePolicy:
    try:
        policy = load_signature_policy(dest_root)
    except SignatureCheckError as exc:
        for notice in exc.notices:
            print(f"deploy-gate: {notice}", flush=True)
        fail(f"{exc.code}: {exc.message}")
    for notice in policy.notices:
        print(f"deploy-gate: {notice}", flush=True)
    if policy.trusted_signers is not None and DEFAULT_REVIEW_CONTEXT not in (c.casefold() for c in REVIEW_CONTEXTS):
        fail("required_review_missing: review_contexts must contain 88/review")
    return policy


def _verify_gate_signatures(gh_bin: str, pr_num, head_sha: str, policy: SignaturePolicy, merger_login: str,
                            *, pr_detail=None, commit=None) -> None:
    try:
        sig_res = verify_head_signatures(
            repo=REPO,
            pr_num=pr_num,
            head_sha=head_sha,
            policy=policy,
            base_contexts=REVIEW_CONTEXTS,
            pr_detail=pr_detail, commit=commit,
            caller="deploy-gate",
            merger_login=merger_login,
            gh_bin=gh_bin,
        )
    except SignatureCheckError as exc:
        if exc.tier is not None:
            print(format_tier_line("deploy-gate", pr_num, exc.tier, exc.tier_reason))
        fail(f"{exc.code}: {exc.message}")
    print(format_tier_line("deploy-gate", pr_num, sig_res.tier, sig_res.tier_reason))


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

        _verify_gate_signatures(gh_bin, pr_num, head_sha, policy, mb_info, commit=(repo_dir, sha))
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
    policy = _load_policy_or_fail(args.dest_root)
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
    _verify_gate_signatures(gh_bin, args.pr, sha, policy, merger_info, pr_detail=pr)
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

    policy = _load_policy_or_fail(args.dest_root)

    last_sha = read_last_deployed(args.dest_root)
    if last_sha is None:
        commits = [target]
    else:
        if not git_commit_exists(args.repo_dir, last_sha):
            reason = "deploy_history_incomplete: " if policy.high_tier_paths else ""
            fail(f"{reason}last-deployed 记录的提交（{last_sha}）不存在于源仓库历史中")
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
