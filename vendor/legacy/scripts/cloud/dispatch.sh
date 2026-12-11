#!/usr/bin/env bash
# dispatch.sh — 统一云端派发器底座（agy-cloud + cursor-cloud + claude-cloud；--dry-run 严格零副作用）
set -eu
HERE="$(cd "$(dirname "$0")" && pwd -P)"
exec python3 -I -B - "$HERE" "$@" <<'PY'
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit

# unverified against real CLI
CLAUDE_SESSION_ID_RE = re.compile(
    r"(?:claude\.ai/code/|session[ \t_-]?id[\"']?\s*[=:]\s*[\"']?)([A-Za-z0-9][A-Za-z0-9._-]{0,127})",
    re.IGNORECASE,
)
LANE_META = {
    "agy-cloud": ("DISPATCH_AGY_PAUSED", "agy-cloud-paused", "agy"),
    "cursor-cloud": ("DISPATCH_CURSOR_PAUSED", "cursor-cloud-paused", "cursor"),
    "claude-cloud": ("DISPATCH_CLAUDE_PAUSED", "claude-cloud-paused", "claude"),
}
BRANCH_SHORT_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
FORBIDDEN_BRANCH_EXACT = frozenset({"head", "fetch_head", "orig_head", "merge_head"})
FORBIDDEN_BRANCH_PREFIXES = ("origin/", "refs/", "remotes/", "tags/")
SHA_PIN_RE = re.compile(r"^([^@]+)@([A-Za-z0-9._-]+)$")
ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
ID_CHAR_RE = re.compile(r"[A-Za-z0-9._-]")
PROMPT_SESSION_RE = re.compile(
    r"claude\.ai/code/|session[_-]?id[\"']?[=:][\"']?[A-Za-z0-9]|session_0[0-9][A-Za-z0-9_-]{3,}",
    re.IGNORECASE,
)

here = sys.argv[1]
argv = sys.argv[2:]
env = os.environ
home = os.path.expanduser("~")
spec_file = ""
lane_opt = "auto"
dry = False
i = 0


def die(c, m):
    sys.stderr.write(f"dispatch: {m}\n")
    sys.exit(c)


def normalize_branch(raw, field, allow_sha_pin=False):
    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        die(64, f"spec.{field} 必须为字符串")
    if re.search(r"[\s\x00-\x1f\x7f]", raw):
        die(64, f"spec.{field} 含空白或控制字符")
    if "@{" in raw:
        die(64, f"spec.{field} 含非法引用语法 '@{{': {raw}")
    val = raw
    if allow_sha_pin and "@" in val:
        m_pin = SHA_PIN_RE.fullmatch(val)
        if not m_pin:
            die(64, f"spec.{field} 非法基线分支格式: {raw}")
        val = m_pin.group(1)
    if val.startswith("refs/heads/"):
        short = val[len("refs/heads/"):]
    else:
        short = val
    if not short or not BRANCH_SHORT_RE.fullmatch(short):
        die(64, f"spec.{field} 分支名不合法: {raw}")
    if short.startswith("-") or short.startswith("/") or short.endswith("/"):
        die(64, f"spec.{field} 分支名不合法: {raw}")
    if ".." in short or "//" in short or "@{" in short or short.endswith(".lock") or short.endswith("."):
        die(64, f"spec.{field} 分支名不合法: {raw}")
    segs = short.split("/")
    if any(not s or s.startswith(".") or s.endswith(".lock") for s in segs):
        die(64, f"spec.{field} 分支名不合法: {raw}")
    short_lc = short.lower()
    if short_lc in FORBIDDEN_BRANCH_EXACT:
        die(64, f"spec.{field} 禁止使用特殊引用名: {raw}")
    if short_lc.startswith(FORBIDDEN_BRANCH_PREFIXES):
        die(64, f"spec.{field} 禁止使用非 heads 引用前缀: {raw}")
    return short


def ex(p):
    if os.access(p, os.X_OK):
        return [p]
    return ["/bin/bash", p]


def run(cmd, e=None):
    try:
        return subprocess.run(
            cmd,
            env=e,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"{exc}\n")


def run_bounded(cmd, timeout, e=None):
    try:
        proc = subprocess.Popen(
            cmd,
            env=e,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"{exc}\n")
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        return None


def parse_ls_remote(text):
    refs = {}
    head_br = ""
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[0] == "ref:" and parts[2] == "HEAD":
            if parts[1].startswith("refs/heads/"):
                head_br = parts[1][len("refs/heads/"):]
        elif len(parts) >= 2 and parts[0] != "ref:":
            refs[parts[1]] = parts[0]
    return refs, head_br


def resolve_git_dir(repo_dir):
    dot_git = os.path.join(repo_dir, ".git")
    if os.path.isdir(dot_git):
        return dot_git, dot_git
    if os.path.isfile(dot_git):
        try:
            with open(dot_git, encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
        except OSError:
            return "", ""
        if first.startswith("gitdir:"):
            gd = first[len("gitdir:"):].strip()
            if not os.path.isabs(gd):
                gd = os.path.normpath(os.path.join(repo_dir, gd))
            cd = gd
            cd_file = os.path.join(gd, "commondir")
            if os.path.isfile(cd_file):
                try:
                    with open(cd_file, encoding="utf-8", errors="replace") as fh:
                        rel = fh.readline().strip()
                    if rel:
                        cd = rel if os.path.isabs(rel) else os.path.normpath(os.path.join(gd, rel))
                except OSError:
                    pass
            return gd, cd
    return "", ""


def read_origin_url(repo_dir):
    gd, cd = resolve_git_dir(repo_dir)
    cfg = os.path.join(cd, "config") if cd else ""
    if cfg and os.path.isfile(cfg):
        in_origin = False
        try:
            with open(cfg, encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or line.startswith(";"):
                        continue
                    if line.startswith("[") and line.endswith("]"):
                        in_origin = bool(re.fullmatch(r'\[\s*remote\s+"origin"\s*\]', line, re.IGNORECASE))
                        continue
                    if in_origin and "=" in line:
                        k, v = line.split("=", 1)
                        if k.strip().lower() == "url":
                            return v.strip().strip('"').strip("'")
        except OSError:
            pass
    return ""


def parse_github_repo(url):
    u = (url or "").strip()
    if not u:
        return ""
    m = re.fullmatch(r"(?:[^@\s]+@)?github\.com:([^/\s]+/[^/\s]+?)(?:\.git)?/?", u, re.IGNORECASE)
    if m:
        return m.group(1)
    sp_u = urlsplit(u)
    if sp_u.scheme.lower() in ("https", "http", "ssh", "git") and (sp_u.hostname or "").lower() == "github.com":
        path = sp_u.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        parts = path.split("/")
        if len(parts) == 2 and parts[0] and parts[1]:
            return f"{parts[0]}/{parts[1]}"
    return ""


def read_local_origin_head(repo_dir):
    gd, cd = resolve_git_dir(repo_dir)
    for base_d in (gd, cd):
        if not base_d:
            continue
        hp = os.path.join(base_d, "refs", "remotes", "origin", "HEAD")
        if os.path.isfile(hp):
            try:
                with open(hp, encoding="utf-8", errors="replace") as fh:
                    line = fh.readline().strip()
            except OSError:
                continue
            prefix = "ref: refs/remotes/origin/"
            if line.startswith(prefix):
                br = line[len(prefix):].strip()
                if br:
                    return br
    return ""


def write_refs_tmp(state_dir, text):
    os.makedirs(state_dir, exist_ok=True)
    fd, tpath = tempfile.mkstemp(prefix=".refs-before-", suffix=".tmp", dir=state_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        return tpath
    except OSError:
        unlink_quiet(tpath)
        raise


def unlink_quiet(path):
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


# `claude --model` short aliases. Catalog ids and placeholders such as default are not aliases.
CLAUDE_CLI_MODEL_ALIASES = frozenset({
    "sonnet",
    "opus",
    "haiku",
    "opusplan",
    "sonnet[1m]",
    "opus[1m]",
    "haiku[1m]",
})
_CLAUDE_CHILD_ENV_EXACT = frozenset({
    "CLAUDECODE",
    "CLAUDE_CONFIG_DIR",
    "BASH_ENV",
    "ENV",
    "ZDOTDIR",
})


def claude_model_args(model):
    alias = (model or "").strip().lower()
    if alias in CLAUDE_CLI_MODEL_ALIASES:
        return ["--model", alias]
    return []


def claude_child_env(parent):
    # Drop nested-session variables and metered-credential variables before exec.
    # util-linux script runs `$SHELL -c`. Pin a POSIX shell and drop startup-file
    # variables so zsh/bash rc or fish/csh cannot re-inject keys or split the prompt.
    child = {}
    for key, val in parent.items():
        if key in _CLAUDE_CHILD_ENV_EXACT or key.startswith("CLAUDE_CODE_") or key.startswith("ANTHROPIC_"):
            continue
        child[key] = val
    child["SHELL"] = "/bin/sh"
    return child


def util_linux_script():
    # `script -V` prints util-linux and exits. BSD script rejects -V without opening a typescript.
    try:
        proc = subprocess.run(
            ["script", "-V"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = ((proc.stdout or "") + (proc.stderr or "")).lower()
    return proc.returncode == 0 and "util-linux" in text


def claude_script_cmd(log_path, claude_argv):
    # BSD script runs trailing argv. util-linux script only accepts -c plus a shell string.
    if util_linux_script():
        return ["script", "-q", "-e", "-c", shlex.join(claude_argv), log_path]
    return ["script", "-q", log_path, *claude_argv]


def note_claude_log(path):
    sys.stderr.write(f"dispatch: claude log: {path}\n")


while i < len(argv):
    a = argv[i]
    if a == "--spec-file" and i + 1 < len(argv):
        spec_file = argv[i + 1]
        i += 2
    elif a == "--lane" and i + 1 < len(argv):
        lane_opt = argv[i + 1]
        i += 2
    elif a == "--dry-run":
        dry = True
        i += 1
    else:
        die(64, f"未知或残缺参数: {a}")

if (
    not spec_file.startswith("/")
    or not os.path.isfile(spec_file)
    or lane_opt not in ("auto", "agy-cloud", "cursor-cloud", "claude-cloud")
):
    die(64, "用法: dispatch.sh --spec-file <abs> [--lane auto|agy-cloud|cursor-cloud|claude-cloud] [--dry-run]")

cs_candidates = (
    os.path.normpath(os.path.join(here, "../../bots/profiles/88/skills/88-dispatch-template/check-spec.sh")),
    os.path.join(home, ".orca/bots/88/skills/88-dispatch-template/check-spec.sh"),
)
cs_sh = env.get("DISPATCH_CHECK_SPEC") or next((p for p in cs_candidates if os.path.isfile(p)), "")
if not cs_sh or not os.path.isfile(cs_sh) or not os.access(cs_sh, os.X_OK):
    die(2, f"check-spec.sh 不存在或不可执行: {cs_sh}")

with open(spec_file, encoding="utf-8") as fh:
    raw = fh.read()
pos = raw.find("{")
spec = None
spec_err = None
if pos >= 0:
    try:
        spec = json.JSONDecoder().raw_decode(raw[pos:])[0]
    except Exception as e:
        spec_err = e

base = ""
bout = ""
if isinstance(spec, dict):
    base = normalize_branch(spec.get("base"), "base", allow_sha_pin=True)
    bout = normalize_branch(spec.get("branch_out"), "branch_out", allow_sha_pin=False)

if dry:
    td = tempfile.mkdtemp(prefix="dispatch-dry-cs-")
    try:
        if env.get("CHECK_SPEC_TEST_MODE") == "1" and env.get("CHECK_SPEC_STATE"):
            rs = env.get("CHECK_SPEC_STATE")
        else:
            rs = os.path.join(home, ".orca/bots/88/state")
        rounds_src = os.path.join(rs, "rounds.jsonl")
        if os.path.isfile(rounds_src):
            shutil.copyfile(rounds_src, os.path.join(td, "rounds.jsonl"))
        ce = dict(
            env,
            CHECK_SPEC_TEST_MODE="1",
            CHECK_SPEC_STATE=td,
            CHECK_SPEC_CAPACITY_SH=os.path.join(td, "_no_cap"),
        )
        if "WF_FROZEN" not in env and env.get("CHECK_SPEC_TEST_MODE") != "1":
            ce["WF_FROZEN"] = "1"
        cp = run([cs_sh, spec_file], ce)
    finally:
        shutil.rmtree(td, ignore_errors=True)
else:
    cp = run([cs_sh, spec_file])

if cp.returncode != 0:
    sys.stderr.write(cp.stderr or cp.stdout)
    sys.exit(cp.returncode)

if spec_err is not None:
    die(64, f"spec JSON 解析失败: {spec_err}")

if not isinstance(spec, dict):
    die(64, "spec 缺少 JSON 对象")


def cs(k):
    v = str(spec.get(k) or "").strip()
    if re.search(r"[\s\x00-\x1f\x7f]", v):
        die(64, f"spec.{k} 含空白或控制字符")
    return v


repo = cs("repo")
model = cs("model")
sample = str(spec.get("sample") or "").strip()
if not repo or not model or not sample:
    die(64, "spec 缺少 repo/model/sample")

task_raw = bout.split("/", 1)[-1] if bout else str(spec.get("feature") or f"item-{spec.get('item', '')}").strip()
task = task_raw.lower()
if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", task):
    die(64, f"非法任务 id: {task}")

pl = [
    sample if sample.startswith("真实样本：") else f"真实样本：{sample}",
    f"Repo: {repo} | Base: {base or 'main'} | Branch: {bout or task} | Item: {spec.get('item', '')}",
]
ws = [str(w).strip() for w in (spec.get("write") or []) if str(w).strip()]
if ws:
    pl.append("允许写入的文件：" + ", ".join(ws))
if spec.get("goal"):
    pl.append(f"Goal: {str(spec['goal']).strip()}")
for t, k in (("Do", "do"), ("Accept", "accept"), ("Keep", "keep"), ("Limits OK", "limits_ok")):
    vs = [str(x).strip() for x in (spec.get(k) or []) if str(x).strip()]
    if vs:
        pl.extend([f"{t}:"] + [f"- {x}" for x in vs])
prompt = "\n".join(pl) + "\n"

blocked_prefixes = ("/" + "Users/", "/home/", home if len(home) > 1 else "")
if any(b and b in prompt for b in blocked_prefixes):
    die(65, "生成的云端任务书含本机路径")

egress_cmd = (
    '. "$1"\n'
    'if ! egress_gate "$2" "$3" "$4" "$5"; then\n'
    '  printf "%s\\n" "$EGRESS_DETAIL" >&2\n'
    '  exit 66\n'
    'fi\n'
)
eg = run(
    [
        "/bin/bash",
        "-c",
        egress_cmd,
        "_",
        env.get("DISPATCH_EGRESS_GATE") or os.path.normpath(os.path.join(here, "../lib/egress-gate.sh")),
        repo,
        env.get("DISPATCH_REPO_POLICY") or os.path.normpath(os.path.join(here, "../console/repo-policy.json")),
        env.get("DISPATCH_CLOUD_LANE") or os.path.join(home, ".claude/docs/cloud-lane.md"),
        env.get("DISPATCH_POLICY_REQUIRED", ""),
    ]
)
if eg.returncode != 0:
    sys.stderr.write(eg.stderr or "egress-gate deny\n")
    sys.exit(66)

cap_sh = env.get("DISPATCH_CAPACITY_SH") or os.path.normpath(os.path.join(here, "../fleet/capacity.sh"))


def lane_ok(c):
    pf_var, pf_name, req_ch = LANE_META[c]
    pf = env.get(pf_var) or os.path.join(home, ".claude/state", pf_name)
    if os.path.exists(pf):
        return False
    if not dry and os.path.isfile(cap_sh):
        cap_args = ["select", "block", "--require", req_ch]
        if req_ch in ("agy", "cursor") and not model.startswith("-"):
            cap_args.extend(["--model", model])
        if run(ex(cap_sh) + cap_args).returncode == 3:
            return False
    return True


if spec.get("lane") in ("agy-cloud", "cursor-cloud"):
    pref = spec.get("lane")
elif str(spec.get("agent", "")).lower() == "cursor":
    pref = "cursor-cloud"
else:
    pref = "agy-cloud"

lane_candidates = [pref, "cursor-cloud" if pref == "agy-cloud" else "agy-cloud"] if lane_opt == "auto" else [lane_opt]
lane = next((c for c in lane_candidates if lane_ok(c)), "")
if not lane:
    die(16, f"通道不可用（暂停或余量耗尽）: {lane_opt}")
if lane == "claude-cloud":
    prompt_norm = re.sub(r"\s+", "", re.sub(r"-[ \t]*\r?\n", "", ANSI_RE.sub("", prompt)))
    if PROMPT_SESSION_RE.search(prompt_norm):
        die(64, "claude-cloud prompt must not contain a session id or session URL")

def resolve_repo_cwd():
    sp_path = env.get("DISPATCH_AGY_SETTINGS") or os.path.join(home, ".gemini/antigravity-cli/settings.json")
    try:
        with open(sp_path, encoding="utf-8") as fh:
            tw = json.load(fh).get("trustedWorkspaces")
    except Exception:
        die(10, f"无法读取 trustedWorkspaces（绝不修改）: {sp_path}")
    if isinstance(tw, list):
        rd = [x if isinstance(x, str) else (x.get("path") or x.get("dir") or x.get("workspace")) for x in tw]
    elif isinstance(tw, dict):
        rd = [k for k, v in tw.items() if v]
    else:
        rd = []
    dirs = [
        d
        for d in dict.fromkeys(
            os.path.realpath(os.path.expanduser(p.strip()))
            for p in rd
            if isinstance(p, str) and p.strip()
        )
        if os.path.isdir(d)
    ]
    if not dirs:
        die(10, f"trustedWorkspaces 无可用目录（绝不修改）: {sp_path}")
    rn = repo.split("/", 1)[-1].lower()
    rl = repo.lower()

    def cwd_rank(d):
        if parse_github_repo(read_origin_url(d)).lower() == rl:
            return 0
        cfg = os.path.join(d, ".git", "config")
        if os.path.isfile(cfg):
            with open(cfg, encoding="utf-8", errors="ignore") as fh:
                if rl in fh.read().lower():
                    return 1
        if os.path.basename(d).lower() == rn and os.path.exists(os.path.join(d, ".git")):
            return 2
        if os.path.basename(d).lower() == rn:
            return 3
        return 4

    return min(dirs, key=cwd_rank)


cwd = None
if lane == "agy-cloud":
    cwd = resolve_repo_cwd()

default_branch = f"cloud/{task}" if lane == "claude-cloud" else f"{lane.split('-')[0]}/{task}"
if dry:
    dry_rec = {
        "ok": True,
        "dry_run": True,
        "lane": lane,
        "dispatch_id": None,
        "repo": repo,
        "branch": bout or default_branch,
        "task": task,
        "model": model,
        "item": spec.get("item"),
        "cwd": cwd,
        "dispatched_logged": False,
        "watcher_pid": None,
    }
    print(json.dumps(dry_rec, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0)

pur = re.sub(r"[\s\x00-\x1f\x7f]+", " ", str(spec.get("goal") or spec.get("task") or task)).strip()[:120]
cid = str(spec.get("chat") or env.get("ORCA_CHAT_ID") or "").strip()
sd = env.get("WATCH_STATE_DIR") or os.path.join(home, ".claude/state/cloud-watch")
refs_before_path = ""
tmp_rb = ""
registered = False
git_env = dict(env, GIT_TERMINAL_PROMPT="0")
remote_url = f"https://github.com/{repo}.git"

try:
    if lane == "claude-cloud":
        raw_timeout = env.get("DISPATCH_CLAUDE_TIMEOUT_SEC", "120")
        try:
            claude_timeout = float(raw_timeout)
        except ValueError:
            die(64, f"DISPATCH_CLAUDE_TIMEOUT_SEC 非法: {raw_timeout}")
        if claude_timeout <= 0:
            die(64, f"DISPATCH_CLAUDE_TIMEOUT_SEC 必须大于 0: {raw_timeout}")
        base_br = base or "main"
        branch = bout or f"cloud/{task}"
        lsr = run(["git", "ls-remote", "--symref", "--", remote_url], git_env)
        if lsr.returncode != 0:
            die(2, lsr.stderr.strip() or "git ls-remote 失败，无法核验基线分支与写发起前引用快照")
        remote_refs, remote_head_br = parse_ls_remote(lsr.stdout)
        protected = {"main", "master"}
        if remote_head_br:
            protected.add(remote_head_br.lower())
        base_ref = f"refs/heads/{base_br}"
        if branch.lower() in protected:
            die(2, f"目标分支 {branch} 为默认/受保护分支，拒绝派发（失败关闭）")
        if base_br.lower() in protected:
            if base_ref not in remote_refs:
                die(2, f"默认/受保护基线分支 {base_br} 在远端不存在，拒绝推送（失败关闭）")
        elif base_ref not in remote_refs:
            cwd = resolve_repo_cwd()
            origin_url = read_origin_url(cwd)
            origin_repo = parse_github_repo(origin_url)
            if origin_repo.lower() != repo.lower():
                die(2, f"仓库目录 {cwd} 的 origin（{origin_url or '缺失'}）与 spec.repo（{repo}）不匹配（失败关闭）")
            local_head_br = read_local_origin_head(cwd)
            if local_head_br and base_br.lower() == local_head_br.lower():
                die(2, f"默认/受保护基线分支 {base_br}（origin/HEAD）在远端不存在，拒绝推送（失败关闭）")
            rv = run(["git", "-C", cwd, "rev-parse", "--verify", base_ref], git_env)
            if rv.returncode != 0:
                die(2, f"本地仓库 {cwd} 缺少基线分支 {base_ref}，拒绝推送（失败关闭）")
            refspec = f"{base_ref}:{base_ref}"
            gp = run(["git", "-C", cwd, "push", "origin", refspec], git_env)
            if gp.returncode != 0:
                sys.stderr.write(gp.stderr or gp.stdout or "git push 基线分支失败\n")
                sys.exit(gp.returncode)
            lsr = run(["git", "ls-remote", "--symref", "--", remote_url], git_env)
            if lsr.returncode != 0:
                die(2, lsr.stderr.strip() or "推送基线后 git ls-remote 失败，无法写发起前引用快照")
        try:
            tmp_rb = write_refs_tmp(sd, lsr.stdout)
        except OSError as exc:
            die(2, f"无法写入 refs-before 临时快照（失败关闭）: {exc}")
        def _read_fd_all(fd):
            chunks = []
            off = 0
            while True:
                buf = os.pread(fd, 65536, off)
                if not buf:
                    break
                chunks.append(buf)
                off += len(buf)
            return b"".join(chunks).decode("utf-8", errors="replace")

        def _pg_alive(pgid):
            try:
                os.killpg(pgid, 0)
                return True
            except OSError:
                return False

        def _terminate_pg(proc, grace=1.5):
            pgid = proc.pid
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            t_grace = time.monotonic() + grace
            while time.monotonic() < t_grace:
                if proc.poll() is not None and not _pg_alive(pgid):
                    return
                time.sleep(0.02)
            if proc.poll() is None or _pg_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                t_kill = time.monotonic() + 2.0
                while time.monotonic() < t_kill:
                    if proc.poll() is not None and not _pg_alive(pgid):
                        return
                    time.sleep(0.02)
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass

        def _extract_session_candidates(streams, allow_eof):
            cands = {}
            has_incomplete = False
            for s_raw in streams:
                if not s_raw:
                    continue
                clean_s = ANSI_RE.sub(" ", s_raw)
                s_len = len(clean_s)
                for m_sid in CLAUDE_SESSION_ID_RE.finditer(clean_s):
                    raw_cand = m_sid.group(1)
                    end_pos = m_sid.end(1)
                    if raw_cand.endswith("-") and not clean_s[end_pos:].split("\n", 1)[0].strip():
                        if not allow_eof and not clean_s[end_pos:].strip():
                            has_incomplete = True
                        continue
                    cand = raw_cand.rstrip(".,;:)]>-_")
                    if not cand:
                        continue
                    if end_pos < s_len:
                        next_ch = clean_s[end_pos]
                        if ID_CHAR_RE.match(next_ch):
                            continue
                        if next_ch == "\x1b" and not allow_eof:
                            has_incomplete = True
                            continue
                    elif not allow_eof:
                        has_incomplete = True
                        continue
                    cands.setdefault(cand.lower(), cand)
            return cands, has_incomplete

        lfd, lpath = tempfile.mkstemp(prefix="dispatch-claude-", suffix=".log")
        os.close(lfd)
        log_txt = ""
        out_txt = ""
        err_txt = ""
        did = ""
        ambiguous = False
        rc = None
        timed_out = False
        proc = None
        out_fh = tempfile.TemporaryFile()
        err_fh = tempfile.TemporaryFile()
        try:
            claude_argv = ["claude", "--cloud", prompt]
            claude_argv.extend(claude_model_args(model))
            ccmd = claude_script_cmd(lpath, claude_argv)
            try:
                proc = subprocess.Popen(
                    ccmd,
                    env=claude_child_env(env),
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                    start_new_session=True,
                )
            except OSError as exc:
                rc = 127
                err_txt = f"{exc}\n"
            if proc is not None:
                deadline = time.monotonic() + claude_timeout
                poll_sec = 0.1
                while True:
                    rc = proc.poll()
                    if os.path.isfile(lpath):
                        try:
                            with open(lpath, encoding="utf-8", errors="replace") as fh:
                                log_txt = fh.read()
                        except OSError:
                            log_txt = ""
                    out_txt = _read_fd_all(out_fh.fileno())
                    err_txt = _read_fd_all(err_fh.fileno())
                    if rc is not None:
                        break
                    cands, has_incomplete = _extract_session_candidates((log_txt, out_txt, err_txt), False)
                    if len(cands) > 1:
                        ambiguous = True
                        _terminate_pg(proc)
                        break
                    if len(cands) == 1 and not has_incomplete:
                        did = next(iter(cands.values()))
                        _terminate_pg(proc)
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        _terminate_pg(proc)
                        break
                    time.sleep(min(poll_sec, remaining))
        finally:
            if proc is not None and proc.poll() is None:
                _terminate_pg(proc)
            out_fh.close()
            err_fh.close()
        if timed_out:
            note_claude_log(lpath)
            die(124, f"claude --cloud 派发超时（>{claude_timeout:g}s，失败关闭）")
        if ambiguous:
            note_claude_log(lpath)
            die(7, "claude-cloud ambiguous session id（失败关闭）")
        if not did:
            if rc != 0:
                note_claude_log(lpath)
                sys.stderr.write(err_txt or out_txt or log_txt or "claude --cloud 派发失败\n")
                sys.exit(rc)
            cands, _ = _extract_session_candidates((log_txt, out_txt, err_txt), True)
            if len(cands) > 1:
                note_claude_log(lpath)
                die(7, "claude-cloud ambiguous session id（失败关闭）")
            if len(cands) == 1:
                did = next(iter(cands.values()))
            if not did:
                note_claude_log(lpath)
                die(7, "claude-cloud 未提取到 session ID（失败关闭）")
        unlink_quiet(lpath)
        reg_sh = env.get("DISPATCH_CLOUD_REGISTER_SH") or os.path.normpath(
            os.path.join(here, "../console/cloud-task-register.sh")
        )
        reg = run(
            ex(reg_sh)
            + ["claude", did, repo, branch, pur or task, "--event", "dispatch", "--model", model, "--base", base_br]
        )
        if reg.returncode != 0:
            sys.stderr.write(reg.stderr or reg.stdout or "cloud-task-register 失败\n")
            sys.exit(reg.returncode)
        registered = True
        refs_before_path = os.path.join(sd, f"{did}.refs-before")
        try:
            os.replace(tmp_rb, refs_before_path)
            tmp_rb = ""
        except OSError as exc:
            die(9, f"registered but unwatched: 无法落盘 refs-before 快照（{did}）: {exc}")
        url = None
    else:
        if cid:
            lsr = run(["git", "ls-remote", "--symref", "--", remote_url], git_env)
            if lsr.returncode != 0:
                die(2, lsr.stderr.strip() or "git ls-remote 失败，无法写发起前引用快照")
            try:
                tmp_rb = write_refs_tmp(sd, lsr.stdout)
            except OSError as exc:
                die(2, f"无法写入 refs-before 临时快照（失败关闭）: {exc}")
        dsh_var = "DISPATCH_AGY_SH" if lane == "agy-cloud" else "DISPATCH_CURSOR_SH"
        dsh_name = "agy-dispatch.sh" if lane == "agy-cloud" else "cursor-dispatch.sh"
        dsh = env.get(dsh_var) or os.path.join(here, dsh_name)
        fd, ppath = tempfile.mkstemp(prefix="dispatch-prompt-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(prompt)
            dcmd = ex(dsh) + ["--repo", repo, "--task", task, "--prompt-file", ppath, "--model", model]
            if base:
                dcmd.extend(["--base", base])
            if pur:
                dcmd.extend(["--purpose", pur])
            if lane == "agy-cloud":
                dcmd.extend(["--cwd", cwd])
            res = run(dcmd)
        finally:
            if os.path.exists(ppath):
                os.unlink(ppath)
        if res.returncode != 0:
            sys.stderr.write(res.stderr or res.stdout)
            sys.exit(res.returncode)
        last_line = next((l.strip() for l in reversed(res.stdout.splitlines()) if l.strip()), "")
        kv = dict(tok.split("=", 1) for tok in last_line.split() if "=" in tok)
        did = kv.get("terminal" if lane == "agy-cloud" else "agent", "").strip()
        branch = normalize_branch(kv.get("branch") or bout or default_branch, "branch_out")
        url = urlunsplit(urlsplit(kv["url"])._replace(query="", fragment="")) if kv.get("url") else None
        if not did:
            die(7, "派发回执缺 dispatch_id")
        registered = True
        if tmp_rb:
            refs_before_path = os.path.join(sd, f"{did}.refs-before")
            try:
                os.replace(tmp_rb, refs_before_path)
                tmp_rb = ""
            except OSError as exc:
                die(9, f"registered but unwatched: 无法落盘 refs-before 快照（{did}）: {exc}")
finally:
    unlink_quiet(tmp_rb)

lg = run([cs_sh, "--dispatched", spec_file, did])
if lg.returncode != 0:
    if registered and cid:
        sys.stderr.write(f"dispatch: registered but unwatched: check-spec --dispatched 失败（{did}）\n")
    sys.stderr.write(lg.stderr or lg.stdout)
    sys.exit(lg.returncode)

wpid = None
armed = True
if cid:
    wsh = env.get("DISPATCH_WATCH_SH") or os.path.join(here, "dispatch-watch.sh")
    rdir = tempfile.mkdtemp(prefix="dispatch-rdy-")
    armed = False
    rpath = os.path.join(rdir, "rdy")
    wcmd = ex(wsh) + ["--dispatch-id", did, "--chat", cid, "--lane", lane, "--repo", repo, "--branch", branch]
    if refs_before_path:
        wcmd.extend(["--refs-before", refs_before_path])
    try:
        proc = subprocess.Popen(
            wcmd,
            env=dict(env, WATCH_READY_FILE=rpath),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        wpid = proc.pid
        t_end = time.monotonic() + 10.0
        while time.monotonic() < t_end:
            if os.path.isfile(rpath) or proc.poll() is not None:
                if os.path.isfile(rpath):
                    with open(rpath, encoding="utf-8") as fh:
                        armed = len(fh.read().strip().split()) >= 2
                else:
                    armed = proc.returncode == 0
                break
            time.sleep(0.02)
    except OSError:
        armed = False
    finally:
        shutil.rmtree(rdir, ignore_errors=True)

rec = {
    "ok": bool(armed),
    "dry_run": False,
    "lane": lane,
    "dispatch_id": did,
    "repo": repo,
    "branch": branch,
    "task": task,
    "model": model,
    "item": spec.get("item"),
    "cwd": cwd,
    "url": url,
    "dispatched_logged": True,
    "watcher_pid": wpid,
}
if cid:
    rec["wake"] = "armed" if armed else "unarmed"
print(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
if cid and not armed:
    if registered:
        sys.stderr.write(f"dispatch: registered but unwatched: watcher 未就绪（{did}）\n")
    sys.exit(8)
PY
