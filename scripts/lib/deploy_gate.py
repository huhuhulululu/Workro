#!/usr/bin/env python3
"""Workro deploy gate. Verify first-parent PRs and the latest trusted review status.

Required review contexts default to 88/review and can be overridden by repeated
--review-context=CTX arguments (from WORKRO_CONFIG_DIR/deploy.json "review_contexts").
With several contexts, one satisfied context (latest status success, created by a
trusted non-bot User) is enough.
"""

import argparse
import errno
import json
import os
import re
import secrets
import stat
import subprocess
import sys

sys.dont_write_bytecode = True

REPO = None
BASE_BRANCH = "main"
DEFAULT_REVIEW_CONTEXT = "88/review"
REVIEW_CONTEXTS = (DEFAULT_REVIEW_CONTEXT,)
MAX_REVIEW_CONTEXTS = 16
MAX_REVIEW_CONTEXT_LEN = 255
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


def check_dir_no_symlink(path: str, label: str) -> bool:
    """检查目录是否真实存在且非符号链接；不存在返回 False，类型异常直接拒绝。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        fail(f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}")
    if stat.S_ISLNK(st.st_mode):
        fail(f"{label} 不得为符号链接：{path}")
    if not stat.S_ISDIR(st.st_mode):
        fail(f"{label} 不是目录：{path}")
    return True


def read_safe_owned_file(
    path: str,
    label: str,
    max_bytes: int = 65536,
    require_private: bool = False,
    exact_mode: int = None,
):
    """安全读取属主普通文件（拒 symlink、拒非普通文件、校验属主与权限）。缺失返回 None。"""
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        fail(f"无法检查 {label}（{path}）：{sanitize_err(str(exc))}")

    if stat.S_ISLNK(st.st_mode):
        fail(f"{label} 不得为符号链接：{path}")
    if not stat.S_ISREG(st.st_mode):
        fail(f"{label} 不是普通文件：{path}")
    if require_private or exact_mode is not None:
        if st.st_uid != os.getuid():
            fail(f"{label} 属主不匹配当前用户：{path}")
    if exact_mode is not None:
        actual_mode = stat.S_IMODE(st.st_mode)
        if actual_mode != exact_mode:
            fail(f"{label} 权限必须为 {exact_mode:04o}（当前 {actual_mode:04o}）：{path}")
    elif require_private:
        if (st.st_mode & 0o022) != 0:
            fail(f"{label} 权限过宽（组或他人可写）：{path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            fail(f"{label} 类型异常（非普通文件）：{path}")
        if require_private or exact_mode is not None:
            if fst.st_uid != os.getuid():
                fail(f"{label} 属主不匹配当前用户：{path}")
        if exact_mode is not None:
            f_mode = stat.S_IMODE(fst.st_mode)
            if f_mode != exact_mode:
                fail(f"{label} 权限必须为 {exact_mode:04o}（当前 {f_mode:04o}）：{path}")
        elif require_private:
            if (fst.st_mode & 0o022) != 0:
                fail(f"{label} 权限过宽（组或他人可写）：{path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except (OSError, UnicodeDecodeError) as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        fail(f"读取 {label} 失败（{path}）：{sanitize_err(str(exc))}")

    if len(data) > max_bytes:
        fail(f"{label} 超出大小上限（{max_bytes} 字节）：{path}")
    return data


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


def read_trusted_actors(dest_root: str) -> frozenset:
    """读取信任白名单：仅允许经 DEST_ROOT/state/deploy-main/trusted-actors 配置。"""
    state_dir = os.path.join(dest_root, "state")
    gate_dir = os.path.join(state_dir, "deploy-main")
    allow_file = os.path.join(gate_dir, "trusted-actors")

    if not check_dir_no_symlink(state_dir, "部署状态目录 state"):
        fail("缺少 trusted-actors 白名单")
    if not check_dir_no_symlink(gate_dir, "部署门禁状态目录 deploy-main"):
        fail("缺少 trusted-actors 白名单")

    raw = read_safe_owned_file(
        allow_file, "trusted-actors 白名单文件", max_bytes=65536, exact_mode=0o600
    )
    if raw is None:
        fail("缺少 trusted-actors 白名单")

    actors = set()
    for lineno, line in enumerate(raw.splitlines(), 1):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.lower().endswith("[bot]"):
            fail(f"trusted-actors 第 {lineno} 行禁止配置 [bot] 账户（{entry}）：{allow_file}")
        if not LOGIN_RE.match(entry):
            fail(f"trusted-actors 第 {lineno} 行包含非法 GitHub 登录名（{entry}）：{allow_file}")
        actors.add(entry.lower())

    if not actors:
        fail(f"trusted-actors 白名单文件无有效账户条目：{allow_file}")
    return frozenset(actors)


def resolve_production_gh() -> str:
    """生产环境 PATH 无关解析：只从固定系统绝对路径列表中挑选 gh。"""
    for candidate in PRODUCTION_GH_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    fail(
        f"未在固定系统路径找到 gh（{', '.join(PRODUCTION_GH_PATHS)}），无法向 GitHub 核验 PR 与审阅状态"
    )
    return ""


def gh_api_json(gh_bin: str, endpoint: str, context_sha: str, label: str):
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
        fail(f"提交 {context_sha} 的 {label} 查询超时（gh api {endpoint}）")
    except OSError as exc:
        fail(f"提交 {context_sha} 无法执行 gh（{label}）：{sanitize_err(str(exc))}")

    if cp.returncode != 0:
        err_msg = sanitize_err(cp.stderr or cp.stdout)
        low = err_msg.lower()
        if "rate limit" in low or "http 429" in low or "secondary rate" in low:
            fail(f"提交 {context_sha} 的 {label} 遇 GitHub API 限流：{err_msg}")
        fail(f"提交 {context_sha} 的 {label} 查询失败（gh api rc={cp.returncode}）：{err_msg or '未知错误'}")

    try:
        return json.loads(cp.stdout)
    except ValueError as exc:
        fail(f"提交 {context_sha} 的 {label} 返回非法 JSON：{sanitize_err(str(exc))}")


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


def verify_commit(gh_bin: str, sha: str, allowlist: frozenset) -> None:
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
            pr_detail.get("merged_by"), allowlist, f"PR #{pr_num} 合并者 merged_by", sha
        )
        if not ok_mb:
            last_reason = mb_info
            continue

        verify_review(gh_bin, head_sha, allowlist, pr_num)
        return

    fail(last_reason or f"提交 {sha} 未通过 {review_label()} 审阅与身份核验")


def review_label() -> str:
    return " / ".join(REVIEW_CONTEXTS)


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


def check_review_context(statuses, context, allowlist, head_sha, pr_num):
    """单个 context：最新一条（精确匹配，区分大小写与空白）须为 success 且创建者受信任。"""
    entries = [s for s in statuses if isinstance(s, dict) and s.get("context") == context]
    if not entries:
        return False, f"PR #{pr_num} head {head_sha} 缺少 {context} 状态"
    # GitHub REST API 按时间倒序返回 statuses，首条即最新状态
    latest = entries[0]
    latest_state = latest.get("state")
    if latest_state != "success":
        return False, (
            f"PR #{pr_num} head {head_sha} 的最新 {context} 状态为 "
            f"{latest_state or '未知'}（要求 success）"
        )
    return validate_actor(
        latest.get("creator"),
        allowlist,
        f"PR #{pr_num} head {head_sha} 的 {context} 创建者 creator",
        head_sha,
    )


def verify_review(gh_bin, head_sha, allowlist, pr_num):
    statuses_ep = f"repos/{REPO}/commits/{head_sha}/statuses?per_page=100"
    statuses = gh_api_json(
        gh_bin, statuses_ep, head_sha, f"PR #{pr_num} 头提交 {head_sha} 的 {review_label()} statuses"
    )
    if not isinstance(statuses, list):
        fail(f"PR #{pr_num} head {head_sha} 的 statuses 接口未返回 JSON 数组")
    reasons = []
    for context in REVIEW_CONTEXTS:
        ok, info = check_review_context(statuses, context, allowlist, head_sha, pr_num)
        if ok:
            return
        reasons.append(info)
    fail("；".join(reasons))


def cmd_merge(args):
    sha = args.match_head_commit.lower()
    if not SHA_RE.fullmatch(sha) or not re.fullmatch(r"[1-9][0-9]*", args.pr):
        fail("需要正整数 PR 编号与完整 --match-head-commit SHA")
    scripts = os.path.join(args.dest_root, "scripts")
    installed = os.path.join(scripts, "lib", "deploy_gate.py")
    if os.path.realpath(__file__) != installed or read_safe_owned_file(
            os.path.join(scripts, "repository"), "repository", exact_mode=0o600) != REPO + "\n":
        fail("合并必须使用目标仓库已安装的门禁")
    allowlist = read_trusted_actors(args.dest_root)
    gh_bin = resolve_production_gh()
    actor = gh_api_json(gh_bin, "user", sha, "合并者")
    trusted, reason = validate_actor(actor, allowlist, "合并者", sha)
    if not trusted:
        fail(reason)
    pr = gh_api_json(gh_bin, f"repos/{REPO}/pulls/{args.pr}", sha, "PR")
    if (not isinstance(pr, dict) or not valid_pr_base(pr) or pr.get("state") != "open"
            or pr.get("merged") is not False or not isinstance(pr.get("head"), dict)
            or pr["head"].get("sha") != sha):
        fail("PR 目标、状态或 --match-head-commit 不匹配")
    verify_review(gh_bin, sha, allowlist, args.pr)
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

    allowlist = read_trusted_actors(args.dest_root)
    gh_bin = resolve_production_gh()
    for sha in commits:
        verify_commit(gh_bin, sha, allowlist)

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
