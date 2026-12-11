#!/bin/bash
# with-timeout.sh : 给任意命令套硬超时，超时杀整个进程组（macOS 没有 timeout 命令，这里用 perl 看门）
#
# 用法：
#   bash scripts/lib/with-timeout.sh [--expect 秒] [--label 名字] <硬上限秒> -- <命令> [参数...]
#
#   --expect  预期时长（秒）。命令仍在跑且已超过预期的 2 倍时打印一行 WARN（stderr，一次），便于监控 grep：
#             grep 'WARN: with-timeout'
#   --label   日志里的步骤名，缺省取命令名
#   硬上限    0 = 不设硬上限（只做 WARN）
#
# 行为：
#   - 命令放进自己的新进程组（setpgrp），超时先 TERM 整组、等宽限（缺省 3 秒，环境变量 WT_GRACE_S 可调）、仍有存活成员再 KILL 整组
#   - 只杀自己拉起的那一组，不按进程名匹配（不用 pgrep / pkill，避免互相匹配误杀与死锁）
#   - 收到 TERM / INT / HUP 时同样先杀整组再退出
# 退出码：命令自己的退出码；被信号杀死 = 128+信号；超时 124（stderr 打印 ERROR 与原因）；命令无法执行 127；用法错 64
# 依赖：perl（macOS 自带）；bash 3.2 兼容
set -u
expect=0; label=""
while [ $# -gt 0 ]; do
  case "$1" in
    --expect) expect="${2:-}"; shift 2 2>/dev/null || { echo "with-timeout: --expect 缺参数" >&2; exit 64; } ;;
    --label) label="${2:-}"; shift 2 2>/dev/null || { echo "with-timeout: --label 缺参数" >&2; exit 64; } ;;
    *) break ;;
  esac
done
limit="${1:-}"
[ $# -ge 1 ] && shift
[ "${1:-}" = "--" ] && shift
case "$limit" in ''|*[!0-9]*) echo "用法: with-timeout.sh [--expect 秒] [--label 名] <硬上限秒> -- <命令> [参数...]（硬上限须是非负整数，得到 '${limit}'）" >&2; exit 64 ;; esac
case "$expect" in ''|*[!0-9]*) echo "with-timeout: --expect 须是非负整数，得到 '${expect}'" >&2; exit 64 ;; esac
# TERM 到 KILL 的宽限（秒，缺省 3）：环境变量 WT_GRACE_S 覆盖；非法值回落到 3
grace="${WT_GRACE_S:-3}"
case "$grace" in ''|*[!0-9]*) grace=3 ;; esac
[ $# -ge 1 ] || { echo "with-timeout: 缺命令" >&2; exit 64; }
[ -n "$label" ] || label="${1##*/}"

exec perl -e '
use strict; use warnings;
use POSIX qw(WNOHANG);
use Time::HiRes qw(time sleep);
my ($limit, $expect, $label, $grace, @cmd) = @ARGV;
$| = 1;
my $pid = fork();
die "with-timeout: fork 失败: $!\n" unless defined $pid;
if ($pid == 0) {
  setpgrp(0, 0);
  { exec { $cmd[0] } @cmd; }
  print STDERR "ERROR: with-timeout: 无法执行 ${\ $cmd[0]}: $!\n";
  POSIX::_exit(127);
}
setpgrp($pid, $pid);
my ($status, $done) = (0, 0);
sub terminate {
  kill("TERM", -$pid);
  my $t = time;
  while (time - $t < $grace) {
    if (!$done && waitpid($pid, WNOHANG) == $pid) { $done = 1; $status = $?; }
    last if $done && !kill(0, -$pid);
    sleep(0.1);
  }
  kill("KILL", -$pid) if kill(0, -$pid);
  if (!$done) { waitpid($pid, 0); $done = 1; $status = $?; }
}
for my $s (qw(TERM INT HUP)) {
  $SIG{$s} = sub { my $n = { TERM => 15, INT => 2, HUP => 1 }->{$s}; terminate(); exit(128 + $n); };
}
my $start = time; my $warned = 0;
while (1) {
  my $r = waitpid($pid, WNOHANG);
  if ($r == $pid) { $status = $?; $done = 1; last; }
  my $el = time - $start;
  if ($expect > 0 && !$warned && $el > 2 * $expect) {
    my $e = int($el);
    print STDERR "WARN: with-timeout [${label}] 已运行 ${e}s，超过预期 ${expect}s 的 2 倍（硬上限 ${limit}s）\n";
    $warned = 1;
  }
  if ($limit > 0 && $el >= $limit) {
    print STDERR "ERROR: with-timeout [${label}] 超时：运行超过硬上限 ${limit}s，已终止整个进程组\n";
    terminate();
    exit 124;
  }
  sleep(0.1);
}
# 命令的 leader 退出后，同组遗留的后台子进程不放过：整组清掉
kill("KILL", -$pid) if kill(0, -$pid);
my $sig = $status & 127;
exit($sig ? 128 + $sig : ($status >> 8));
' -- "$limit" "$expect" "$label" "$grace" "$@"
