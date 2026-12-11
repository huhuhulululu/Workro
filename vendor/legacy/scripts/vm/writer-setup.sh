#!/usr/bin/env bash
# writer-setup.sh : 与服务商无关的写者镜像准备脚本（在 VM 里运行；2026-11-17 简化：不再锁出站，只装钉版本的 pi）。
# 用法（客体内）：writer-setup.sh <cli> [--dry-run] [--pi-pin <包名>@<版本>]       cli 目前只有 pi（opencode / codex 属第二期）
#      本机预检（不改任何东西，只读本机 pi / npm）：writer-setup.sh pi --print-pi-pin      打印「包名@版本」，供制作镜像时作 --pi-pin 传入
# 做的事：npm install -g 钉版本的 pi（版本取本机 `pi --version`，包名取本机 npm 全局安装里版本相同的那个包；WORKRO_PI_BIN / WORKRO_NPM_BIN 供测试指向桩，PI_NPM_PKG 可显式覆盖包名）。
#   在 VM 里（非 --dry-run）必须给 --pi-pin 或环境变量 PI_PIN（VM 里没有本机的 pi），不给则拒绝，不装「最新版」。--dry-run 在本机跑，缺 pin 时自动按本机探测。
# 没有 agent 用户、nftables 出口规则、systemd 单元、转发代理：写者以机器用户的登录 shell 运行（instabox exec 即 bash -lc，自动带 Secret 占位值与沙箱 CA），出站不锁（与 Cursor 云端一致）。
# 本脚本不在本机运行（除 --dry-run / --print-pi-pin）：由服务商的建机流程把它送进 VM 执行一次，随后固化为镜像
#   （instabox：snapshot save <沙箱> --name legion-writer-pi15；placement.image 指这个快照的名称或 ID，提供者按 snapshotId 创建）。镜像须有 bash、tar、timeout（coreutils）；pi 在 /opt/npm/bin（npm 全局前缀）。
set -eu
CLI="${1:-}"; DRY=0; PRINT_PIN=0; PIN="${PI_PIN:-}"
case "$CLI" in pi) ;; *) echo "用法: writer-setup.sh pi [--dry-run] [--pi-pin <包名>@<版本>] | writer-setup.sh pi --print-pi-pin" >&2; exit 2 ;; esac
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --print-pi-pin) PRINT_PIN=1; shift ;;
    --pi-pin) [ $# -ge 2 ] || { echo "writer-setup: --pi-pin 缺值" >&2; exit 2; }; PIN="$2"; shift 2 ;;
    *) echo "writer-setup: 未知参数 $1" >&2; exit 2 ;;
  esac
done

# 本机探测：版本 = 本机 pi --version；包名 = 本机 npm 全局安装里版本相同的包（以本机安装为准）
local_pi_pin() {
  local ver pkg names n
  ver=$("${WORKRO_PI_BIN:-pi}" --version 2>/dev/null </dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?' | head -n 1) || ver=""
  [ -n "$ver" ] || { echo "writer-setup: 读不到本机 pi --version，无法钉版本" >&2; return 1; }
  pkg="${PI_NPM_PKG:-}"
  if [ -z "$pkg" ]; then
    names=$("${WORKRO_NPM_BIN:-npm}" ls -g --depth=0 --json 2>/dev/null </dev/null | jq -r --arg v "$ver" '(.dependencies // {}) | to_entries[] | select(.value.version == $v) | .key' 2>/dev/null) || names=""
    n=$(printf '%s\n' "$names" | sed '/^$/d' | wc -l | tr -d ' ')
    if [ "$n" = 1 ]; then pkg=$(printf '%s\n' "$names" | sed '/^$/d')
    elif [ "$n" -gt 1 ]; then pkg=$(printf '%s\n' "$names" | grep 'pi' | head -n 1)
    fi
  fi
  [ -n "$pkg" ] || { echo "writer-setup: 本机 npm 全局安装里找不到版本 ${ver} 的 pi 包（可用 PI_NPM_PKG 显式指定包名）" >&2; return 1; }
  case "$pkg" in *[!A-Za-z0-9@/._-]*) echo "writer-setup: 包名含非法字符" >&2; return 1 ;; esac
  printf '%s@%s\n' "$pkg" "$ver"
}
if [ "$PRINT_PIN" = 1 ]; then local_pi_pin; exit $?; fi
if [ -z "$PIN" ]; then
  if [ "$DRY" = 1 ]; then PIN=$(local_pi_pin) || exit 2
  else echo "writer-setup: 需要 --pi-pin <包名>@<版本>（先在本机跑 writer-setup.sh pi --print-pi-pin）；不装未钉版本的最新版" >&2; exit 2; fi
fi
case "$PIN" in *@[0-9]*) ;; *) echo "writer-setup: --pi-pin 须形如 <包名>@<版本>：${PIN}" >&2; exit 2 ;; esac
case "$PIN" in *[!A-Za-z0-9@/._+-]*) echo "writer-setup: --pi-pin 含非法字符" >&2; exit 2 ;; esac

run() { if [ "$DRY" = 1 ]; then printf 'DRY: %s\n' "$*"; else "$@"; fi; }
run npm install -g "${PIN}"   # 钉版本：与本机 pi 一致（本机装的是什么版本，镜像里就是什么版本）
echo "writer-setup: ${CLI} 完成（${PIN}）"
