#!/usr/bin/env bash
# deploy-gate.sh — scripts/deploy-main.sh 审阅门禁壳库（bash 3.2 兼容）
#
# 提供（被 scripts/deploy-main.sh source）：
#   deploy_gate_verify <repo_dir> <target_sha> <dest_root> --repo owner/name [--review-context=CTX]...
#   deploy_gate_record_last_deployed <dest_root> <sha>
#
# 信任根与零生产测试缝隙：
#   在 source 时即锁定同目录的 deploy_gate.py（拒绝符号链接），不读任何绕过或 gh 覆盖开关。
#   失败关闭：缺少 python3 或 deploy_gate.py 立即返回非零。

_DEPLOY_GATE_LIB_DIR="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P)" || _DEPLOY_GATE_LIB_DIR=""

_deploy_gate_py_path() {
  local self_dir="${_DEPLOY_GATE_LIB_DIR:-}"
  if [ -z "${self_dir}" ]; then
    self_dir="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P)" || return 1
  fi
  printf '%s/deploy_gate.py' "${self_dir}"
}

deploy_gate_verify() {
  local repo_dir="${1:-}" target_sha="${2:-}" dest_root="${3:-}"
  local py_script=""
  if [ $# -ge 3 ]; then shift 3; else shift $#; fi
  py_script="$(_deploy_gate_py_path)" || {
    echo "无法定位 scripts/lib/deploy_gate.py" >&2
    return 3
  }
  if [ -L "${py_script}" ] || [ ! -f "${py_script}" ] || [ ! -r "${py_script}" ]; then
    echo "缺少部署门禁实现或为符号链接：${py_script}" >&2
    return 3
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "未找到 python3，无法执行部署审阅门禁" >&2
    return 3
  fi
  set -- verify --repo-dir "${repo_dir}" --target "${target_sha}" --dest-root "${dest_root}" "$@"
  python3 -I -B "${py_script}" "$@"
}

deploy_gate_record_last_deployed() {
  local dest_root="${1:-}" sha="${2:-}"
  local py_script=""
  if [ $# -ge 2 ]; then shift 2; else shift $#; fi
  py_script="$(_deploy_gate_py_path)" || {
    echo "ERROR: 无法定位 scripts/lib/deploy_gate.py" >&2
    return 2
  }
  if [ -L "${py_script}" ] || [ ! -f "${py_script}" ] || [ ! -r "${py_script}" ]; then
    echo "ERROR: 缺少部署门禁实现或为符号链接：${py_script}" >&2
    return 2
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: 未找到 python3，无法写入 last-deployed" >&2
    return 2
  fi
  python3 -I -B "${py_script}" record \
    --dest-root "${dest_root}" \
    --sha "${sha}" ${1+"$@"}
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  cmd="${1:-}"
  case "${cmd}" in
    verify)
      shift
      deploy_gate_verify "$@"
      exit $?
      ;;
    record)
      shift
      deploy_gate_record_last_deployed "$@"
      exit $?
      ;;
    *)
      echo "用法: deploy-gate.sh verify <repo_dir> <target_sha> <dest_root> --repo owner/name [--review-context=CTX]... | record <dest_root> <sha>" >&2
      exit 2
      ;;
  esac
fi
