#!/bin/sh
set -eu

if [ -n "${FAKE_LOG:-}" ]; then
    {
        printf 'CALL\n'
        printf 'ARGC=%s\n' "$#"
        for arg in "$@"; do
            printf 'ARG=%s\n' "$arg"
        done
        if [ -t 0 ]; then
            printf 'STDIN_TTY=1\n'
        else
            bytes=$(dd bs=1 count=1 2>/dev/null | wc -c | tr -d ' ')
            printf 'STDIN_BYTES=%s\n' "$bytes"
        fi
    } >> "$FAKE_LOG"
fi

if [ -n "${FAKE_ENV_LOG:-}" ]; then
    env > "$FAKE_ENV_LOG"
fi

if [ -n "${FAKE_SLEEP:-}" ]; then
    sleep "$FAKE_SLEEP"
fi

default_term="term_00000000-0000-4000-8000-000000000001"
default_tail_sha="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

if [ "${1:-}" = "wait" ]; then
    w_term=""
    w_task=""
    w_branch=""
    w_host=""
    w_prev=""
    for arg in "$@"; do
        case "$w_prev" in
            --terminal) w_term="$arg"; w_prev="" ;;
            --task) w_task="$arg"; w_prev="" ;;
            --branch) w_branch="$arg"; w_prev="" ;;
            --host) w_host="$arg"; w_prev="" ;;
            *)
                case "$arg" in
                    --terminal|--task|--branch|--host) w_prev="$arg" ;;
                esac
                ;;
        esac
    done
    w_rc="${FAKE_WAIT_RC:-0}"
    if [ "${FAKE_WAIT_STDOUT+x}" = "x" ]; then
        if [ -n "$FAKE_WAIT_STDOUT" ]; then
            printf '%s\n' "$FAKE_WAIT_STDOUT"
        fi
    elif [ "$w_rc" = "0" ]; then
        w_def_branch="workro/${w_task:-synth-task-1}"
        w_br="${FAKE_BRANCH:-$w_def_branch}"
        [ -z "$w_branch" ] || w_br="$w_branch"
        w_tid="${FAKE_TERMINAL:-$default_term}"
        [ -z "$w_term" ] || w_tid="$w_term"
        w_sha="${FAKE_WAIT_COMMIT:-1234567890abcdef1234567890abcdef12345678}"
        w_short="$(printf '%s' "$w_sha" | cut -c1-7)"
        printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\n' "${w_host:-synth-remote-host}"
        printf '远端候选提交 %s（等待代理停下或收尾标记）\n' "$w_short"
        printf 'ls-remote: %s\trefs/heads/%s\n' "$w_sha" "$w_br"
        printf 'status=done terminal=%s branch=%s commit=%s\n' "$w_tid" "$w_br" "$w_short"
    fi
    if [ -n "${FAKE_WAIT_STDERR:-}" ]; then
        printf '%s\n' "$FAKE_WAIT_STDERR" >&2
    fi
    exit "$w_rc"
fi

prompt_file=""
worktree=""
where_val=""
task_val=""
host_val=""
prev=""
for arg in "$@"; do
    case "$prev" in
        --prompt-file) prompt_file="$arg"; prev="" ;;
        --worktree) worktree="$arg"; prev="" ;;
        --where) where_val="$arg"; prev="" ;;
        --task) task_val="$arg"; prev="" ;;
        --host) host_val="$arg"; prev="" ;;
        *)
            case "$arg" in
                --prompt-file|--worktree|--where|--task|--host) prev="$arg" ;;
            esac
            ;;
    esac
done

case "$where_val" in
    cloud|local) ;;
    *)
        printf 'invalid --where: must be cloud or local\n' >&2
        exit 64
        ;;
esac

case "$worktree" in
    ""|-*)
        printf 'missing or invalid --worktree\n' >&2
        exit 64
        ;;
esac

if [ -z "$prompt_file" ] || [ ! -r "$prompt_file" ]; then
    printf 'missing or unreadable --prompt-file\n' >&2
    exit 64
fi

first_line=""
IFS= read -r first_line < "$prompt_file" || true
if [ "$first_line" != "真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）" ]; then
    printf 'missing or invalid real-sample first line\n' >&2
    exit 64
fi

if ! grep -q '^允许写入的文件：.' "$prompt_file"; then
    printf 'missing allowed-files line\n' >&2
    exit 64
fi

default_branch="workro/${task_val:-synth-task-1}"
term_out="${FAKE_TERMINAL:-$default_term}"
branch_out="${FAKE_BRANCH:-$default_branch}"
host_out="${host_val:-synth-remote-host}"
mode="${FAKE_DISPATCH_MODE:-ok}"
case "$mode" in
    ok)
        if [ -n "${FAKE_WARN:-}" ]; then
            printf 'WARN: %s\n' "$FAKE_WARN"
        fi
        printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\n' "$host_out"
        printf 'dispatch-record {"tail_appended":true,"tail_sha256":"%s","sample":"真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）"}\n' "$default_tail_sha"
        printf 'clone=/var/tmp/agy-work/synth-clone-1\n'
        printf 'terminal=%s branch=%s\n' "$term_out" "$branch_out"
        exit 0
        ;;
    ok_multiline)
        printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\n' "$host_out"
        printf 'dispatch-record {"tail_appended":true,"tail_sha256":"%s","sample":"真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）"}\n' "$default_tail_sha"
        printf 'clone=/var/tmp/agy-work/synth-clone-1\n'
        printf 'terminal=%s\n' "$term_out"
        printf 'branch=%s\n' "$branch_out"
        exit 0
        ;;
    ok_reordered)
        printf 'WARN: 控制台登记失败，不影响退出码\n'
        printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\n' "$host_out"
        printf 'terminal=%s branch=%s\n' "$term_out" "$branch_out"
        printf 'dispatch-record {"tail_appended":true,"tail_sha256":"%s","sample":"terminal=fake branch=main"}\n' "$default_tail_sha"
        printf 'clone=/var/tmp/agy-work/synth-clone-1\n'
        exit 0
        ;;
    missing_terminal)
        printf 'branch=%s\n' "$branch_out"
        exit 0
        ;;
    missing_branch)
        printf 'terminal=%s\n' "$term_out"
        exit 0
        ;;
    conflict_terminal)
        printf 'terminal=term_00000000-0000-4000-8000-000000000001\n'
        printf 'terminal=term_00000000-0000-4000-8000-000000000002\n'
        printf 'branch=%s\n' "$branch_out"
        exit 0
        ;;
    conflict_terminal_oneline)
        printf 'terminal=term_00000000-0000-4000-8000-000000000001 terminal=term_00000000-0000-4000-8000-000000000002 branch=%s\n' "$branch_out"
        exit 0
        ;;
    bad_branch)
        printf 'terminal=%s branch=-bad-branch\n' "$term_out"
        exit 0
        ;;
    prose_only)
        printf 'dispatched successfully without structured lines\n'
        exit 0
        ;;
    crash)
        exit "${FAKE_DISPATCH_RC:-2}"
        ;;
    *)
        printf 'unknown mode\n' >&2
        exit 99
        ;;
esac
