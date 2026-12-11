#!/usr/bin/env bash
# install-sandbox.sh — 把 sandbox.toml.template 渲染到用户级 ~/.grok/sandbox.toml（ADR-051）
#
# 用法: install-sandbox.sh          先备份旧文件到 ~/.claude/state/settings-backups/grok-sandbox.toml.bak-<时间戳>，再写入
#       install-sandbox.sh --check  只比对：一致 exit 0，不一致或不存在 exit 1
# 退出码: 0 成功 / 1 不一致（--check）/ 2 用法 / 22 渲染或写入失败
#
# 审计门与 runner 不读用户级文件（它们每次在私有 GROK_HOME 里渲染），用户级文件给手动 `grok --sandbox grok-runner[-ro]` 用。
# 用户级模式的 GROK_HOME 就是 ~/.grok，minimal 基底会放行它（含带刷新令牌的凭据与会话记录）：手动使用只对可信仓库。
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
. "$HERE/grok-home.sh" || { echo "ERROR: 缺 ${HERE}/grok-home.sh" >&2; exit 22; }
TPL="$HERE/sandbox.toml.template"
DEST="${WORKRO_GROK_SANDBOX_DEST:-}"
RT="${WORKRO_GROK_SANDBOX_TMP:-}"
for _req in "$DEST" "$RT"; do
  case "$_req" in
    /*) ;;
    *) echo "ERROR: 须设置 WORKRO_GROK_SANDBOX_DEST 与 WORKRO_GROK_SANDBOX_TMP 为绝对路径" >&2; exit 22 ;;
  esac
  case "$_req" in
    /|*..*) echo "ERROR: WORKRO_GROK_SANDBOX_DEST / WORKRO_GROK_SANDBOX_TMP 非法" >&2; exit 22 ;;
  esac
done

MODE="${1:-install}"
case "$MODE" in install|--check) ;; *) echo "用法: install-sandbox.sh [--check]" >&2; exit 2 ;; esac

NEW=$(mktemp "${TMPDIR:-/tmp}/grok-sandbox.XXXXXX") || exit 22
trap 'rm -f "$NEW"' EXIT
gh_render_profiles "$TPL" "$RT" > "$NEW" || { echo "ERROR: 模板渲染失败（${TPL}）" >&2; exit 22; }

if [ "$MODE" = "--check" ]; then
  if cmp -s "$NEW" "$DEST"; then echo "sandbox.toml 与模板一致"; exit 0; fi
  echo "sandbox.toml 与模板不一致（或不存在）：bash ${HERE}/install-sandbox.sh" >&2
  exit 1
fi

( umask 077 && mkdir -p "$RT" ) && chmod 700 "$RT" || { echo "ERROR: 建 ${RT} 失败" >&2; exit 22; }
mkdir -p "$(dirname "$DEST")" || exit 22
if [ -e "$DEST" ]; then
  BK_DIR="${WORKRO_GROK_BACKUP_DIR:-}"
  case "$BK_DIR" in
    /*) ;;
    *) echo "ERROR: 目标已存在时须设置 WORKRO_GROK_BACKUP_DIR（绝对路径，无 ..）" >&2; exit 22 ;;
  esac
  case "$BK_DIR" in
    /|*..*) echo "ERROR: WORKRO_GROK_BACKUP_DIR 非法" >&2; exit 22 ;;
  esac
  mkdir -p "$BK_DIR" || exit 22
  BK="$BK_DIR/grok-sandbox.toml.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$DEST" "$BK" || { echo "ERROR: 备份失败" >&2; exit 22; }
  echo "已备份: ${BK}" >&2
fi
cp "$NEW" "$DEST.tmp.$$" && mv "$DEST.tmp.$$" "$DEST" || { rm -f "$DEST.tmp.$$"; echo "ERROR: 写入 ${DEST} 失败" >&2; exit 22; }
cmp -s "$NEW" "$DEST" || { echo "ERROR: 写入后比对不一致" >&2; exit 22; }
echo "已安装: ${DEST}"
echo "手动使用须把临时目录指到放行处，否则工具报 workspace session not found：TMPDIR=${RT}/ grok --sandbox grok-runner-ro …"
