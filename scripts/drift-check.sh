#!/usr/bin/env bash
set -u
set -o pipefail
umask 077
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR CDPATH
export GIT_NO_REPLACE_OBJECTS=1

APPLY=0
case "$#" in
  0) ;;
  1) [ "$1" = "--apply" ] || { echo "ERROR: 未知参数: $1" >&2; exit 2; }; APPLY=1 ;;
  *) echo "ERROR: 未知参数: $*" >&2; exit 2 ;;
esac
DIRS="bin catalog config scripts skills src vendor"
SRC_ROOT="${SRC_ROOT:-$(dirname "$0")/..}"
[[ "${DEST_ROOT:-}" = /* && "$DEST_ROOT" != / && ! -L "$DEST_ROOT" ]] || { echo 'ERROR: DEST_ROOT' >&2; exit 2; }
DEST_ROOT="$DEST_ROOT/release"
[ ! -L "$DEST_ROOT" ] || exit 2
path_real() { # 两侧统一物理路径（macOS /var → /private/var）；不可 cd 时去尾斜杠退回
  local p="$1" r=""
  r="$(cd -- "$p" 2>/dev/null && pwd -P)" || r=""
  if [ -n "$r" ]; then
    printf '%s' "$r"
  else
    while [ "$p" != "/" ] && [ "${p%/}" != "$p" ]; do p="${p%/}"; done
    printf '%s' "$p"
  fi
}
# 单一部署入口（防失手）：--apply 须带 deploy-main.sh 设的标记，且部署源就是它抓取并核验过的工作树
if [ "$APPLY" = 1 ]; then
  if [ -z "${WF_DEPLOY_MAIN_ROOT:-}" ] || [ "$(path_real "$SRC_ROOT")" != "$(path_real "$WF_DEPLOY_MAIN_ROOT")" ]; then
    echo "ERROR: 不接受直接 --apply（SRC_ROOT=${SRC_ROOT}）；部署请用 scripts/deploy-main.sh" >&2
    exit 3
  fi
fi
unset WF_DEPLOY_MAIN_ROOT
head="$(git -C "$SRC_ROOT" rev-parse --verify 'HEAD^{commit}')" || exit 2
[ "$head" = "${WORKRO_DEPLOY_SHA:-$head}" ] || exit 3
if [ "$APPLY" = 1 ]; then
  mkdir "$DEST_ROOT" || exit 2
elif [ -d "$DEST_ROOT" ]; then
  python3 -I -B - "$DEST_ROOT" $DIRS <<'PY' || exit 1
import os
import sys
if set(os.listdir(sys.argv[1])) != set(sys.argv[2:]):
    sys.exit("DRIFT: release directory list")
PY
fi
snapshot="$(mktemp -d)" || exit 2
trap 'rm -rf "$snapshot"' EXIT
python3 -I -B - "$SRC_ROOT" "$head" "$snapshot" $DIRS <<'PY' || exit 2
import os
from pathlib import Path
import subprocess
import sys

root, head, snapshot, *dirs = sys.argv[1:]
git = ["git", "-C", root]
tree = subprocess.check_output([*git, "ls-tree", "-rz", head, "--", *dirs])
with subprocess.Popen([*git, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as blobs:
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        relative = Path(os.fsdecode(name))
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or relative.parts[0] not in dirs or ".." in relative.parts):
            sys.exit("ERROR: unsupported deployment entry")
        target = Path(snapshot) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        blobs.stdin.write(oid + b"\n")
        blobs.stdin.flush()
        actual, obj_type, size = blobs.stdout.readline().split()
        data = blobs.stdout.read(int(size))
        if actual != oid or obj_type != kind or len(data) != int(size) or blobs.stdout.read(1) != b"\n":
            sys.exit("ERROR: invalid Git object")
        with target.open("xb") as output:
            output.write(data)
        target.chmod(int(mode, 8) & 0o777)
    blobs.stdin.close()
    if blobs.wait():
        sys.exit(2)
PY
SRC_ROOT="$snapshot"
missing=""
for d in $DIRS; do
  [ -d "$SRC_ROOT/$d" ] || missing="$missing $d"
done
if [ -n "$missing" ]; then
  echo "ERROR: 源目录缺失:${missing}（SRC_ROOT=${SRC_ROOT}）" >&2
  exit 2
fi
sync_tree() {
  local src="$1" dest="$2" prefix="$3" out
  if [ "$APPLY" = 1 ]; then
    rsync -a "$src/" "$dest/" || { echo "ERROR: rsync 失败于 $prefix" >&2; exit 2; }
  fi
  [ -d "$dest" ] && [ ! -L "$dest" ] || exit 1
  out="$(find "$dest" ! -type d ! -type f -print)" || exit 2
  [ -z "$out" ] || exit 1
  if ! diff -qr "$src" "$dest"; then
    drift="$drift $prefix"
  fi
  python3 -I -B - "$src" "$dest" <<'PY' || exit 1
from pathlib import Path
import sys
source, dest = map(Path, sys.argv[1:])
for path in source.rglob("*"):
    other = dest / path.relative_to(source)
    if not other.exists() or (path.stat().st_mode ^ other.stat().st_mode) & 0o111:
        sys.exit("DRIFT: " + str(path.relative_to(source)))
PY
}
drift=""
# 只读且目标目录不存在：不创建，源文件都算 drift（rsync 干跑也会 mkdir）。
note_missing_tree() {
  local d="$1" rel
  drift="$drift
  $d/"
  while IFS= read -r rel; do
    [ -n "$rel" ] || continue
    drift="$drift
  $d/$rel"
  done <<EOF
$(cd "$SRC_ROOT/$d" && find . -mindepth 1 \( -type f -o -type l \) | sed 's#^\./##')
EOF
}
for d in $DIRS; do
  if [ "$APPLY" = 1 ]; then
    mkdir -p "$DEST_ROOT/$d" || { echo "ERROR: 无法创建 $DEST_ROOT/$d" >&2; exit 2; }
  fi
  if [ -e "$DEST_ROOT/$d" ] || [ -L "$DEST_ROOT/$d" ]; then
    sync_tree "$SRC_ROOT/$d" "$DEST_ROOT/$d" "$d"
  elif [ "$APPLY" = 1 ]; then
    echo "ERROR: 无法创建 $DEST_ROOT/$d" >&2
    exit 2
  else
    note_missing_tree "$d"
  fi
done
if [ -n "$drift" ]; then
  echo "DRIFT: 以下文件仓内容未同步到部署地（${DEST_ROOT}）:$drift"
  echo ""
  echo "修复: scripts/deploy-main.sh"
  exit 1
fi
echo "drift=0 $head"
exit 0
