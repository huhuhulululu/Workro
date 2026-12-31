#!/usr/bin/env bash
set -u
set -o pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR CDPATH
export GIT_NO_REPLACE_OBJECTS=1
umask 077

refuse() {
  echo "ERROR: deploy-main 拒绝部署：$1" >&2
  exit 3
}

g() {
  env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR git -C "$src" "$@"
}

remote="origin"
branch="main"
dir=""
install_gate_sha=""
repo=""
pr=""
reviewed=""
while [ $# -gt 0 ]; do
  case "$1" in
    --help|-h)
      echo 'DEST_ROOT=/absolute/path deploy-main.sh [--repo owner/name] [--install-gate SHA | --merge-pr NUMBER --match-head-commit SHA] [source]'
      exit 0 ;;
    --repo) [ $# -ge 2 ] && [ -z "$repo" ] && [ -n "$2" ] || refuse "--repo"; repo="$2"; shift 2 ;;
    --merge-pr) [ $# -ge 2 ] && [ -z "$pr" ] && [[ "$2" =~ ^[1-9][0-9]*$ ]] || refuse "--merge-pr"; pr="$2"; shift 2 ;;
    --match-head-commit) [ $# -ge 2 ] && [ -z "$reviewed" ] && [[ "$2" =~ ^[a-fA-F0-9]{40}$ ]] || refuse "--match-head-commit"; reviewed="$2"; shift 2 ;;
    --remote) [ $# -ge 2 ] || refuse "--remote 缺值"; remote="$2"; shift 2 ;;
    --branch) [ $# -ge 2 ] || refuse "--branch 缺值"; branch="$2"; shift 2 ;;
    --install-gate) [ $# -ge 2 ] && [ -z "$install_gate_sha" ] && [[ "$2" =~ ^[a-fA-F0-9]{40}$ ]] || refuse "--install-gate 缺 40 位提交 SHA"; install_gate_sha="$2"; shift 2 ;;
    -*) refuse "未知参数: $1" ;;
    *) [ -z "$dir" ] && [ -n "$1" ] || refuse "源目录参数无效"; dir="$1"; shift ;;
  esac
done
if [ -n "$pr$reviewed" ]; then
  [ -n "$pr" ] && [ -n "$reviewed" ] && [ -z "$install_gate_sha" ] || refuse "--merge-pr 必须同时指定 --match-head-commit SHA，不能安装门禁"
fi
if [ -z "$repo" ]; then
  [ -n "${WORKRO_CONFIG_DIR:-}" ] || refuse "需要 --repo 或 WORKRO_CONFIG_DIR/deploy.json"
  repo="$(python3 -I -B - "$WORKRO_CONFIG_DIR/deploy.json" <<'PY'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as config:
    repo = json.load(config)["repo"]
    if not isinstance(repo, str) or not repo.isascii() or not repo.isprintable():
        sys.exit(3)
    print(repo)
PY
  )" || refuse "deploy.json 无效"
fi
# 审阅 context：仅 lstat 明确返回 ENOENT 才视为无 deploy.json；EACCES/ENOTDIR/ELOOP 等无法检查一律拒绝。
# deploy.json 存在即须为合法 JSON 对象；无 review_contexts 键沿用门禁默认 88/review。
review_args=()
if [ -n "${WORKRO_CONFIG_DIR:-}" ]; then
  review_contexts="$(python3 -I -B - "$WORKRO_CONFIG_DIR/deploy.json" <<'PY'
import errno
import json
import os
import sys
try:
    os.lstat(sys.argv[1])
except OSError as exc:
    sys.exit(0 if exc.errno == errno.ENOENT else 3)
try:
    with open(sys.argv[1], encoding="utf-8") as config:
        data = json.load(config)
except (OSError, ValueError):
    sys.exit(3)
if not isinstance(data, dict):
    sys.exit(3)
if "review_contexts" in data:
    contexts = data["review_contexts"]
    if not isinstance(contexts, list) or not 1 <= len(contexts) <= 16:
        sys.exit(3)
    for ctx in contexts:
        if (not isinstance(ctx, str) or not ctx or ctx != ctx.strip() or not ctx.isascii()
                or not ctx.isprintable() or len(ctx) > 255 or contexts.count(ctx) != 1):
            sys.exit(3)
    print("\n".join(contexts))
PY
  )" || refuse "deploy.json 无效或 review_contexts 非法"
  while IFS= read -r review_context; do
    [ -n "$review_context" ] && review_args+=("--review-context=$review_context")
  done <<EOF
$review_contexts
EOF
fi
[[ "$repo" =~ ^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_][a-zA-Z0-9._-]{0,99}$ && "$repo" != *..* ]] || refuse "--repo 无效"
repo="$(printf '%s' "$repo" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
case "$remote" in ''|-*) refuse "远端名无效" ;; esac
case "$branch" in ''|-*) refuse "分支名无效" ;; esac
[ -n "$dir" ] || dir="$(dirname "$0")/.."
src="$(cd -- "$dir" 2>/dev/null && pwd -P)" || src=""
[ -n "$src" ] || refuse "源目录不存在：$dir"
[ -f "$src/scripts/drift-check.sh" ] || refuse "源目录缺 scripts/drift-check.sh：$src"
if [ -n "${SRC_ROOT:-}" ]; then
  inherited="$(cd -- "$SRC_ROOT" 2>/dev/null && pwd -P)" || inherited=""
  [ "$inherited" = "$(cd -- "$src" && pwd -P)" ] || refuse "不接受 SRC_ROOT 覆盖（${SRC_ROOT}），部署源只能是 ${src}"
fi

[ "$remote" = "origin" ] && [ "$branch" = "main" ] || refuse "只对照 origin/main，不接受 ${remote}/${branch}"
[ "$(g rev-parse --is-inside-work-tree 2>/dev/null)" = "true" ] || refuse "源目录不是 git 工作树：$src"
[ "$(g rev-parse --show-toplevel)" = "$src" ] || refuse "必须指定仓库根目录"
# 展开 insteadOf 后的抓取地址（git ls-remote --get-url，不读 remote.origin.url，不看 pushurl）。
origin_url="$(g ls-remote --get-url origin)" || refuse "无法读取 origin"
origin_norm="$(printf '%s' "$origin_url" | LC_ALL=C tr '[:upper:]' '[:lower:]' | sed -E 's#/*$##; s#\.git$##')"
ssh_user='git@'
case "$origin_norm" in
  "https://github.com/$repo"|"${ssh_user}github.com:$repo"|"ssh://${ssh_user}github.com/$repo") ;;
  *) refuse "origin 与 --repo 不一致" ;;
esac
dest_root="${DEST_ROOT:-}"
python3 -I -B - "$dest_root" "$src" <<'PY' || refuse "DEST_ROOT 必须是独立、私有、已存在的真实绝对目录"
import os
import sys
dest, src = sys.argv[1:]
if not dest or dest != os.path.realpath(dest) or os.path.commonpath([dest, src]) in (src, dest):
    sys.exit(3)
try:
    info = os.stat(dest)
except OSError:
    sys.exit(3)
if not os.path.isdir(dest) or info.st_uid != os.getuid() or info.st_mode & 0o022:
    sys.exit(3)
PY
deploy_lock_held=0
release_deploy_lock() {
  if [ "${deploy_lock_held:-0}" = 1 ]; then
    rm -f "$dest_root/.deploy-lock/pid" 2>/dev/null || true
    rmdir "$dest_root/.deploy-lock" 2>/dev/null || true
    deploy_lock_held=0
  fi
  { exec 9<&-; } 2>/dev/null || true
}
exec 9<"$dest_root" || refuse "部署目录被锁定"
python3 -I -B -c '
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
' || { { exec 9<&-; } 2>/dev/null || true; refuse "部署目录被锁定"; }
if ! mkdir "$dest_root/.deploy-lock" 2>/dev/null; then
  python3 -I -B - "$dest_root" <<'PY' || { { exec 9<&-; } 2>/dev/null || true; refuse "部署目录被锁定"; }
import os, re, stat, subprocess, sys, time

EMPTY_LOCK_STALE_SECONDS = 60.0

dest = sys.argv[1]
lock_dir = os.path.join(dest, ".deploy-lock")
pid_path = os.path.join(lock_dir, "pid")
try:
    lst = os.lstat(lock_dir)
    if not stat.S_ISDIR(lst.st_mode) or lst.st_uid != os.getuid():
        sys.exit(1)
    entries = os.listdir(lock_dir)
except OSError:
    sys.exit(1)

now = time.time()
unlink_pid = False
if entries == []:
    # Recover an abandoned empty lock dir once it is older than the grace window
    # (flock(9) is already held exclusively on dest_root).
    if now - lst.st_mtime < EMPTY_LOCK_STALE_SECONDS:
        sys.exit(1)
elif entries == ["pid"]:
    try:
        pst = os.lstat(pid_path)
        if not stat.S_ISREG(pst.st_mode) or pst.st_uid != os.getuid():
            sys.exit(1)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(pid_path, flags)
        try:
            raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
        finally:
            os.close(fd)
    except (OSError, UnicodeDecodeError):
        sys.exit(1)
    if raw == "":
        if now - pst.st_mtime < EMPTY_LOCK_STALE_SECONDS:
            sys.exit(1)
        unlink_pid = True
    elif re.fullmatch(r"[1-9][0-9]*", raw):
        pid = int(raw)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        except OSError:
            sys.exit(1)
        else:
            try:
                cp = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
            except OSError as exc:
                sys.stderr.write(f"deploy-main: ps check failed for live lock pid={pid}: {exc}\n")
                sys.exit(1)
            status = (cp.stdout or "").strip()
            if cp.returncode != 0 or not re.fullmatch(r"[A-Za-z][A-Za-z+<>=-]*", status):
                sys.stderr.write(
                    f"deploy-main: ps check failed for live lock pid={pid} rc={cp.returncode}; refusing to clear lock\n"
                )
                sys.exit(1)
            if not status.startswith("Z"):
                sys.exit(1)
        unlink_pid = True
    else:
        sys.exit(1)
else:
    sys.exit(1)

for entry in os.listdir(dest):
    if entry.startswith(".stage.") and os.path.lexists(os.path.join(dest, entry, "previous")):
        sys.exit(1)
try:
    if unlink_pid:
        os.unlink(pid_path)
    os.rmdir(lock_dir)
except OSError:
    sys.exit(1)
PY
  mkdir "$dest_root/.deploy-lock" 2>/dev/null || { { exec 9<&-; } 2>/dev/null || true; refuse "部署目录被锁定"; }
fi
deploy_lock_held=1
trap release_deploy_lock EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
printf '%s\n' "$$" > "$dest_root/.deploy-lock/pid" || refuse "写入部署锁失败"
if [ -z "$pr" ]; then
  fetch_delays=(1 2)
  if [ -n "${WORKRO_DEPLOY_FETCH_DELAYS:-}" ]; then
    parsed_delays=()
    delays_valid=1
    delay_pat='^[0-9]+(\.[0-9]+)?$'
    set -f
    for tok in $WORKRO_DEPLOY_FETCH_DELAYS; do
      if [[ "$tok" =~ $delay_pat ]] && [ "${#parsed_delays[@]}" -lt 4 ]; then
        parsed_delays+=("$tok")
      else
        delays_valid=0
        break
      fi
    done
    set +f
    if [ "$delays_valid" = 1 ] && [ "${#parsed_delays[@]}" -gt 0 ]; then
      fetch_delays=("${parsed_delays[@]}")
    fi
  fi
  fetch_max_attempts=$((${#fetch_delays[@]} + 1))
  fetch_attempt=1
  fetch_ok=0
  want=""
  head_now="$(g rev-parse --verify -q 'HEAD^{commit}' 2>/dev/null || true)"
  while [ "$fetch_attempt" -le "$fetch_max_attempts" ]; do
    if g fetch -q --no-tags origin "refs/heads/main"; then
      want="$(g rev-parse --verify -q 'FETCH_HEAD^{commit}')" || refuse "读不到抓取到的提交"
      fetch_ok=1
      if [ -z "$head_now" ] || [ "$want" = "$head_now" ]; then
        break
      fi
      # Only retry a succeeded fetch when origin/main appears to lag behind HEAD
      # (GitHub git-vs-REST replication lag right after gh pr merge).
      if [ "$fetch_attempt" -lt "$fetch_max_attempts" ] && g merge-base --is-ancestor "$want" "$head_now" 2>/dev/null; then
        delay="${fetch_delays[$((fetch_attempt - 1))]}"
        echo "deploy-main: git fetch origin main lagging behind HEAD (attempt ${fetch_attempt}/${fetch_max_attempts}); retrying in ${delay}s" >&2
        [ "$delay" = "0" ] || sleep "$delay"
        fetch_attempt=$((fetch_attempt + 1))
        continue
      fi
      break
    else
      fetch_rc=$?
      if [ "$fetch_attempt" -lt "$fetch_max_attempts" ]; then
        delay="${fetch_delays[$((fetch_attempt - 1))]}"
        echo "deploy-main: git fetch origin main failed rc=${fetch_rc} (attempt ${fetch_attempt}/${fetch_max_attempts}); retrying in ${delay}s" >&2
        [ "$delay" = "0" ] || sleep "$delay"
        fetch_attempt=$((fetch_attempt + 1))
        continue
      fi
      refuse "git fetch origin main 失败"
    fi
  done
  [ "$fetch_ok" = 1 ] || refuse "git fetch origin main 失败"
  dirty="$(g status --porcelain --untracked-files=all)" || refuse "git status 失败"
  [ -z "$dirty" ] || refuse "工作树不干净"
  head="$(g rev-parse --verify -q 'HEAD^{commit}')" || refuse "读不到 HEAD"
  [ "$head" = "$want" ] || refuse "HEAD（${head:-未知}）不等于 ${remote}/${branch}（${want}）"
fi
if [ -n "$install_gate_sha" ]; then
  install_gate_sha="$(printf '%s' "$install_gate_sha" | tr '[:upper:]' '[:lower:]')"
  [ "$install_gate_sha" = "$want" ] || refuse "--install-gate 指定的提交（${install_gate_sha}）不等于刚抓取的 origin/main（${want}）"
  command -v python3 >/dev/null 2>&1 || refuse "未找到 python3，无法安装审阅门禁"
  python3 -I -B - "$src" "$install_gate_sha" "$repo" "$dest_root" <<'PY' || exit 3
import errno
import hashlib
import os
import tempfile
import stat
import subprocess
import sys

src, sha, repo, dest_root = sys.argv[1:5]
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
clean_env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}


def die(msg: str) -> None:
    sys.stderr.write(f"ERROR: deploy-main --install-gate 失败：{msg}\n")
    sys.exit(3)


def read_regular_nofollow(path: str, label: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            die(f"{label} 非普通文件：{path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read()
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        die(f"无法安全读取 {label}（{path}）：{exc}")


def ensure_real_dir(path: str, mode: int, label: str) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            die(f"无法检查 {label}（{path}）：{exc}")
        try:
            os.mkdir(path, mode)
        except FileExistsError:
            st = os.lstat(path)
        except OSError as mk_exc:
            die(f"无法创建 {label}（{path}）：{mk_exc}")
        else:
            return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        die(f"{label} 非真实目录（不得为符号链接）：{path}")


files = ("scripts/lib/deploy-gate.sh", "scripts/lib/deploy_gate.py", "scripts/drift-check.sh", "scripts/deploy-main.sh")
blobs = {}
hashes = {}
for rel in files:
    git_spec = f"{sha}:{rel}"
    cp = subprocess.run(
        ["git", "-C", src, "show", git_spec],
        env=clean_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if cp.returncode != 0 or not cp.stdout:
        die(f"无法从提交 {sha} 读取 {git_spec}")
    commit_bytes = cp.stdout
    commit_hash = hashlib.sha256(commit_bytes).hexdigest()
    wt_path = os.path.join(src, rel)
    wt_bytes = read_regular_nofollow(wt_path, f"工作树文件 {rel}")
    wt_hash = hashlib.sha256(wt_bytes).hexdigest()
    if wt_hash != commit_hash:
        die(f"工作树 {rel} 的 SHA-256（{wt_hash}）与提交 {sha} 不一致（{commit_hash}）")
    blobs[rel] = commit_bytes
    hashes[rel] = commit_hash

if set(os.listdir(dest_root)) != {".deploy-lock"}:
    die("--install-gate 仅接受空部署目录")
with tempfile.TemporaryDirectory(dir=dest_root) as stage:
    scripts = os.path.join(stage, "scripts")
    ensure_real_dir(scripts, 0o700, "scripts")
    ensure_real_dir(os.path.join(scripts, "lib"), 0o700, "lib")
    for rel in files:
        target = os.path.join(stage, rel)
        with open(target, "xb") as output:
            output.write(blobs[rel])
            os.fchmod(output.fileno(), 0o700)
            os.fsync(output.fileno())
        if hashlib.sha256(read_regular_nofollow(target, rel)).hexdigest() != hashes[rel]:
            die(f"落盘校验失败：{rel}")
    with open(os.path.join(scripts, "repository"), "x", encoding="ascii") as output:
        output.write(repo + "\n")
    os.rename(scripts, os.path.join(dest_root, "scripts"))

print(
    f"deploy-main: installed gate from {sha} "
    f"(deploy-gate.sh sha256={hashes['scripts/lib/deploy-gate.sh']}, "
    f"deploy_gate.py sha256={hashes['scripts/lib/deploy_gate.py']})"
)
PY
  exit 0
fi

# 审阅门禁（fail-closed，强制仅从 DEST_ROOT 已安装副本加载，禁止首次信任候选树 / no TOFU）：先于任何候选树脚本执行
installed_scripts_dir="${dest_root}/scripts"
installed_lib_dir="${installed_scripts_dir}/lib"
installed_gate_sh="${installed_lib_dir}/deploy-gate.sh"
installed_gate_py="${installed_lib_dir}/deploy_gate.py"

if { [ ! -e "$installed_gate_sh" ] && [ ! -L "$installed_gate_sh" ]; } || \
   { [ ! -e "$installed_gate_py" ] && [ ! -L "$installed_gate_py" ]; }; then
  refuse "部署地缺少已安装的审阅门禁（${installed_gate_sh} / ${installed_gate_py}），拒绝首次信任候选工作树；请先在已审阅的 origin/main 工作树一次性执行：bash scripts/deploy-main.sh --install-gate <已审阅的 origin/main SHA>"
fi
[ ! -L "$installed_scripts_dir" ] && [ -d "$installed_scripts_dir" ] || refuse "已安装门禁目录异常（不得为符号链接）：${installed_scripts_dir}"
[ ! -L "$installed_lib_dir" ] && [ -d "$installed_lib_dir" ] || refuse "已安装门禁库目录异常（不得为符号链接）：${installed_lib_dir}"
[ ! -L "$installed_gate_sh" ] && [ -f "$installed_gate_sh" ] && [ -r "$installed_gate_sh" ] || refuse "已安装部署审阅门禁库异常或为符号链接（${installed_gate_sh}）"
[ ! -L "$installed_gate_py" ] && [ -f "$installed_gate_py" ] && [ -r "$installed_gate_py" ] || refuse "已安装部署审阅门禁实现异常或为符号链接（${installed_gate_py}）"

python3 -I -B - "$installed_scripts_dir" "$repo" <<'PY' || refuse "安装文件权限或仓库绑定异常"
import os
from pathlib import Path
import stat
import sys

scripts = Path(sys.argv[1])
for name in (".", "lib", "lib/deploy-gate.sh", "lib/deploy_gate.py", "drift-check.sh", "repository"):
    info = (scripts / name).lstat()
    expected = stat.S_ISDIR if name in (".", "lib") else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        sys.exit(3)
if (scripts / "repository").read_text(encoding="ascii") != sys.argv[2] + "\n":
    sys.exit(3)
PY
# shellcheck source=lib/deploy-gate.sh
. "$installed_gate_sh" || refuse "加载已安装部署审阅门禁库失败（${installed_gate_sh}）"
if [ -n "$pr" ]; then
  python3 -I -B "$installed_gate_py" merge --repo "$repo" --dest-root "$dest_root" --pr "$pr" --match-head-commit "$reviewed" ${review_args[@]+"${review_args[@]}"}
  exit $?
fi
gate_out="$(deploy_gate_verify "$src" "$head" "$dest_root" --repo "$repo" ${review_args[@]+"${review_args[@]}"} 2>&1)" || refuse "${gate_out:-审阅门禁校验未通过}"
if [ -n "$gate_out" ]; then
  printf '%s\n' "$gate_out"
fi
# TOCTOU 防护：门禁通过后、drift-check --apply 执行前立即复检 HEAD 与工作树状态
head_after="$(g rev-parse --verify -q 'HEAD^{commit}')" || head_after=""
head_after="$(printf '%s' "$head_after" | tr '[:upper:]' '[:lower:]')"
[ "$head_after" = "$head" ] || refuse "门禁校验后工作树 HEAD 发生变化（已校验 ${head}，当前 ${head_after:-未知}），中止部署"
dirty_after="$(g status --porcelain --untracked-files=all)" || refuse "门禁校验后 git status 失败"
[ -z "$dirty_after" ] || refuse "门禁校验后工作树不再干净，中止部署"

record_deploy_root() {
  python3 -I -B - "$dest_root" <<'PY'
import fcntl
import os
from pathlib import Path
import stat
import sys
import tempfile

home = os.environ.get("HOME", "")
if not os.path.isabs(home):
    sys.exit("ERROR: deploy-main 写入 deploy-root 失败，请将 HOME 设为绝对路径")
root = sys.argv[1]
marker = Path(home, ".local/state/workro/deploy-root")


def discard_stale_marker():
    try:
        marker.unlink(missing_ok=True)
    except PermissionError:
        # 仅为清理旧标记临时恢复本人目录的写入和进入权限，随后还原。
        info = marker.parent.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise
        mode = stat.S_IMODE(info.st_mode)
        marker.parent.chmod(mode | 0o300)
        try:
            marker.unlink(missing_ok=True)
        finally:
            marker.parent.chmod(mode)


def publish_marker():
    if "\n" in root or "\r" in root or not marker.parent.stat().st_mode & 0o222:
        raise ValueError
    fd, temporary = tempfile.mkstemp(prefix=".deploy-root-", dir=marker.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(root + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
    finally:
        Path(temporary).unlink(missing_ok=True)


try:
    marker.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    # 各部署根目录的锁彼此独立，在发布和清理同一用户标记时串行执行。
    try:
        directory = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY)
    except PermissionError:
        # 目录可能可进入但不可读，仍须清理可被启动检查读取的旧标记。
        discard_stale_marker()
        raise
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            publish_marker()
        except (OSError, ValueError):
            discard_stale_marker()
            raise
    finally:
        os.close(directory)
except (OSError, ValueError):
    sys.exit("ERROR: deploy-main 写入 deploy-root 失败，请检查用户状态目录")
PY
}

checker="$installed_scripts_dir/drift-check.sh"
[ -f "$checker" ] && [ ! -L "$checker" ] || refuse "已安装漂移检查异常"
stage="$(mktemp -d "$dest_root/.stage.XXXXXXXX")" || exit 2
release="$dest_root/release"
pointer="$dest_root/state/deploy-main/last-deployed"
published=0
complete=0
had_pointer=0
pointer_recording=0
pointer_updated=0
previous_pointer=""
cleanup() {
  local exit_rc=$?
  local cleanup_rc=0
  local backup_pointer=""
  trap '' HUP INT TERM
  if [ "$complete" = 0 ] && [ "$pointer_recording" = 1 ]; then
    # 游标回退成功后继续恢复上一版 release；无法回退时保留配套的新版本。
    if [ -n "$previous_pointer" ]; then
      if ! [ "$previous_pointer" -ef "$pointer" ]; then
        # 回退失败时保留备份供操作员恢复。
        backup_pointer="$previous_pointer"
        previous_pointer=""
        mv -f "$backup_pointer" "$pointer" 2>/dev/null || complete=1
      fi
    elif [ "$had_pointer" = 1 ]; then
      if [ "$pointer_updated" = 1 ]; then
        complete=1
      elif [ -f "$pointer" ] && [ ! -L "$pointer" ] && [ -r "$pointer" ] && [ "$(cat "$pointer" 2>/dev/null)" = "$head" ]; then
        complete=1
      fi
    else
      if ! rm -f "$pointer" 2>/dev/null || [ -e "$pointer" ] || [ -L "$pointer" ]; then
        complete=1
      fi
    fi
  fi
  if [ "$complete" = 0 ]; then
    if [ "$published" = 1 ]; then
      mv "$release" "$stage/failed" || cleanup_rc=2
    fi
    if [ "$cleanup_rc" = 0 ] && [ -d "$stage/previous" ]; then
      mv "$stage/previous" "$release" || cleanup_rc=2
    fi
  fi
  if [ -n "$previous_pointer" ]; then
    rm -f "$previous_pointer" 2>/dev/null || true
  fi
  if [ "$cleanup_rc" = 0 ]; then
    rm -rf "$stage" 2>/dev/null || true
  fi
  release_deploy_lock
  if [ "$cleanup_rc" != 0 ]; then
    exit "$cleanup_rc"
  fi
  return "$exit_rc"
}
trap cleanup EXIT
[ ! -L "$release" ] && { [ ! -e "$release" ] || [ -d "$release" ]; } || refuse "release 目录异常"
export SRC_ROOT="$src" WORKRO_DEPLOY_SHA="$head"
DEST_ROOT="$stage" WF_DEPLOY_MAIN_ROOT="$src" bash "$checker" --apply
rc=$?
echo "deploy-main: apply rc=${rc}"
[ "$rc" -eq 0 ] || exit "$rc"
if [ -d "$release" ]; then
  mv "$release" "$stage/previous" || exit 2
fi
mv "$stage/release" "$release" || exit 2
published=1
bash "$checker"
rc=$?
echo "deploy-main: drift rc=${rc}"
if [ "$rc" -eq 0 ]; then
  if [ -f "$pointer" ] && [ ! -L "$pointer" ] && [ -O "$pointer" ]; then
    had_pointer=1
    # 同目录硬链接保留旧游标的内容和权限，无需读取文件。
    # 备份不可用也继续记录游标，以保留原有的部署结果。
    backup="${pointer%/*}/${stage##*/}.previous-pointer"
    previous_pointer="$backup"
    if ! ln "$pointer" "$backup" 2>/dev/null; then
      previous_pointer=""
    fi
  fi
  pointer_recording=1
  deploy_gate_record_last_deployed "$dest_root" "$head" || exit 2
  pointer_updated=1
  record_deploy_root || exit 2
  complete=1
fi
exit "$rc"
