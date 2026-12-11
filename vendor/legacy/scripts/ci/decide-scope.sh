#!/usr/bin/env bash
# decide-scope.sh — 前置 scope 作业的范围判定脚本：
#   逐组判定 legion / vm / console / misc 是否需要运行（含 main 同树沿用、改动范围判定与 main 跳组前提校验），
#   向 GITHUB_OUTPUT 写入 <组>=true|false。拿不准一律输出 true。
#   安全：不把 PR 可控的改动路径逐行写进标准输出日志，仅打印改动文件数量，路径清单只经标准输入交给 ci-scope.sh。
set -u

WF_CI_SCRIPTS_DIR="${WF_CI_SCRIPTS_DIR:-.github/scripts}"
EVENT="${EVENT:-}"
BEFORE="${BEFORE:-}"
REF="${REF:-}"
GITHUB_OUTPUT="${GITHUB_OUTPUT:-/dev/null}"
GITHUB_STEP_SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"

pr_diff() {
  # The PR merge commit's first parent is the base used for this check.
  git rev-parse -q --verify 'HEAD^2' >/dev/null 2>&1 || return 2
  git -c core.quotepath=off diff --no-renames "$@"
}

if [ "${1:-}" = --docs-only ]; then
  docs_only=false
  if [ "$EVENT" = pull_request ]; then
    diff_status=0
    pr_diff --quiet --ignore-submodules=none 'HEAD^1' HEAD || diff_status=$?
    # Reject any diff outside the allowlist, including either side of a rename.
    if [ "$diff_status" -eq 1 ] &&
      pr_diff --quiet --ignore-submodules=none 'HEAD^1' HEAD -- \
        ':(exclude,top,glob)docs/**' ':(exclude,top,glob)*.md' \
        ':(exclude,top,glob)skills/**/*.md'; then
      docs_only=true
    fi
  fi
  printf 'docs_only=%s\n' "$docs_only" >> "$GITHUB_OUTPUT"
  exit $?
fi

files=""
files_loaded=0
file_count=0

for GROUP in legion vm console misc; do
  run=true
  # 合并后主线不重复跑：main 的 push 运行，若本提交与某个已合并 PR 的头提交同树、且那个头提交上本组检查最新一次是 success，
  # 就沿用那次结论（ci-main-reuse.sh）。判断不了、接口失败、树不同一律照跑。
  if [ "$EVENT" = push ] && [ "$REF" = refs/heads/main ]; then
    reuse=$(bash "${WF_CI_SCRIPTS_DIR}"/ci-main-reuse.sh "$GROUP") || reuse="run 判定脚本异常"
    echo "main 沿用判定（${GROUP}）：$reuse"
    case "$reuse" in
      "reuse "*)
        set -- $reuse
        echo "沿用 PR #$3 头提交 $2 上 smoke (${GROUP}) 的通过结论（同一棵树），本次不重跑" >> "$GITHUB_STEP_SUMMARY"
        echo "scope: group=${GROUP} run=false（沿用 $2）"
        echo "${GROUP}=false" >> "$GITHUB_OUTPUT"
        continue
        ;;
    esac
  fi

  if [ "$files_loaded" -eq 0 ]; then
    files_loaded=1
    case "$EVENT" in
      pull_request)
        files=$(pr_diff --name-only 'HEAD^1' HEAD) || files=""
        ;;
      push)
        case "$BEFORE" in
          ''|0000000000000000000000000000000000000000) ;;
          *)
            if git fetch -q --depth=1 origin "$BEFORE"; then
              files=$(git -c core.quotepath=off diff --name-only --no-renames "$BEFORE" HEAD) || files=""
            fi
            ;;
        esac
        ;;
    esac
    if [ -n "$files" ]; then
      file_count=$(printf '%s\n' "$files" | awk 'NF { c++ } END { print c + 0 }')
      echo "改动文件数量：${file_count}"
    else
      echo "改动清单取不到，照跑"
    fi
  fi

  if [ -n "$files" ]; then
    decision=$(printf '%s\n' "$files" | bash "${WF_CI_SCRIPTS_DIR}"/ci-scope.sh "$GROUP") || decision="run"
    if [ "$decision" = skip ]; then
      run=false
      # main：被跳过的区间起点（before）须有本组已成功完成的检查，否则照跑（含 before 被取消、未完成等情况）
      if [ "$EVENT" = push ] && [ "$REF" = refs/heads/main ]; then
        guard=$(bash "${WF_CI_SCRIPTS_DIR}"/ci-main-push-skip-guard.sh "$GROUP" "$BEFORE") || guard="run 判定脚本异常"
        echo "main 跳组前提（${GROUP}）：$guard"
        case "$guard" in
          ok) ;;
          *) run=true ;;
        esac
      fi
    fi
  fi

  echo "scope: group=${GROUP} run=${run}"
  echo "${GROUP}=${run}" >> "$GITHUB_OUTPUT"
done
