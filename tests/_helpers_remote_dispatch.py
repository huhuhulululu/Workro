"""Shared fixtures for tests/test_remote_dispatch.py.

No test_* functions and no TestCase with test methods, so discovery skips it.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence
from unittest.mock import patch

from workro import exec_local, remote_dispatch
from workro.policy import policy_digest

FAKE_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"
SYNTH_SECRET = "sk" + "-synthsecret1234567890"
EXPECTED_SAMPLE_LINE = "真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）"
SYNTH_COMMIT = "1234567890abcdef1234567890abcdef12345678"

FAKE_SSH_LOADAVG_PROBE = "cat /proc/loadavg"
FAKE_SSH_LOADAVG_LINE = "0.5 0.5 0.5"
FAKE_SSH = (
    "#!/bin/sh\n"
    "for arg do command=$arg; done\n"
    f'if [ "$command" = "{FAKE_SSH_LOADAVG_PROBE}" ]; then printf "{FAKE_SSH_LOADAVG_LINE}\\n"; exit 0; fi\n'
    'exec /bin/sh -c "$command"\n'
)
AGY_DISPATCH_ENTRY = "scripts/cloud/agy-dispatch.sh"
REMOTE_DISPATCH_SUBMIT = "remote_dispatch_invoked"
ORCA_WORKER_ENTRY = "orca orchestration worker-start"
ORCA_WORKER_SUBMIT = "orca_worker_start_invoked"
ORCA_REMOTE_SUBMIT = "orca_remote_worker_start_invoked"

IMPL_CODEX_SOL_RATING = {
    "id": "impl-codex",
    "source": "catalog/model-info.json#gpt-6.2-sol/high",
    "task_type": "implement",
    "agent": "codex",
    "family": "openai",
    "group": "openai",
    "model": "gpt-6.2-sol",
    "effort": "high",
    "priority": 0,
}

_SUBMIT_KEYS = (
    "type", "node", "graph", "feature", "node_type", "placement", "lane", "agent",
    "model", "effort", "account", "family", "attempt", "fence", "repo", "sha",
    "branch", "sample_ref", "state", "status", "timestamp",
)


def signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


def parse_fake_log(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    calls: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line == "CALL":
            cur = {"argv": [], "stdin_bytes": None}
            calls.append(cur)
        elif cur is not None and line.startswith("ARG="):
            cur["argv"].append(line[4:])
        elif cur is not None and line.startswith("STDIN_BYTES="):
            cur["stdin_bytes"] = int(line.split("=", 1)[1])
    return calls


def write_executable(path: Path, text: str, mode: int = 0o700) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


_LAUNCH_THEN_SLEEP_DISPATCH_SCRIPT = """#!/bin/sh
set -eu
if [ -n "${FAKE_STARTUP_DELAY:-}" ]; then
    sleep "$FAKE_STARTUP_DELAY"
fi
if [ -n "${FAKE_LOG:-}" ]; then
    {
        printf 'CALL\\n'
        printf 'ARGC=%s\\n' "$#"
        for arg in "$@"; do
            printf 'ARG=%s\\n' "$arg"
        done
        if [ -t 0 ]; then
            printf 'STDIN_TTY=1\\n'
        else
            bytes=$(dd bs=1 count=1 2>/dev/null | wc -c | tr -d ' ')
            printf 'STDIN_BYTES=%s\\n' "$bytes"
        fi
    } >> "$FAKE_LOG"
fi
host_out="synth-remote-host"
task_val=""
prev=""
for arg in "$@"; do
    case "$prev" in
        --host) host_out="$arg"; prev="" ;;
        --task) task_val="$arg"; prev="" ;;
        *)
            case "$arg" in
                --host|--task) prev="$arg" ;;
            esac
            ;;
    esac
done
term_out="${FAKE_TERMINAL:-term_00000000-0000-4000-8000-000000000001}"
branch_out="${FAKE_BRANCH:-workro/${task_val:-synth-task-1}}"
printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\\n' "$host_out"
printf 'terminal=%s branch=%s\\n' "$term_out" "$branch_out"
exec sleep "${FAKE_SLEEP:-30}"
"""


def write_launch_then_sleep_dispatch_script(path: Path) -> Path:
    real_path = Path(os.path.realpath(path.parent)) / path.name
    return write_executable(real_path, _LAUNCH_THEN_SLEEP_DISPATCH_SCRIPT)


@contextmanager
def trigger_timeout_after_stdout_marker(marker: bytes, *, jump_s: float = 60.0) -> Iterator[Dict[str, Any]]:
    """Advance remote_dispatch's monotonic clock past its timeout once ``marker`` is read from a child pipe."""
    state: Dict[str, Any] = {"observed": False, "offset": 0.0}
    real_os = remote_dispatch.os
    real_time = remote_dispatch.time
    real_read = real_os.read
    real_monotonic = real_time.monotonic
    buffers: Dict[int, bytearray] = {}

    class _OsProxy:
        def read(self, fd: int, n: int) -> bytes:
            chunk = real_read(fd, n)
            if chunk:
                buf = buffers.setdefault(fd, bytearray())
                buf.extend(chunk)
                if not state["observed"] and marker in buf:
                    state["observed"] = True
                    state["offset"] = float(jump_s)
            else:
                buffers.pop(fd, None)
            return chunk

        def __getattr__(self, name: str) -> Any:
            return getattr(real_os, name)

    class _TimeProxy:
        def monotonic(self) -> float:
            return real_monotonic() + state["offset"]

        def __getattr__(self, name: str) -> Any:
            return getattr(real_time, name)

    with patch.object(remote_dispatch, "os", _OsProxy()), patch.object(remote_dispatch, "time", _TimeProxy()):
        yield state


def install_agy_orca_stub(test) -> None:
    """Stub Orca metadata while creating real linked Git worktrees in the fixture."""
    root = Path(os.path.realpath(test.root))
    bin_dir = root / "fake-orca-bin"
    bin_dir.mkdir()
    write_executable(bin_dir / "orca", f"#!{sys.executable}\n" + '''
import json
import os
import subprocess
import sys

args = sys.argv[1:]

def flag(name):
    return args[args.index(name) + 1]

if args[:2] == ["worktree", "show"]:
    project = "fixture-project"
    path = flag("--worktree").removeprefix("path:")
    result = {"worktree": {"id": f"{project}::{path}"}}
elif args[:2] == ["worktree", "create"]:
    project = flag("--repo").removeprefix("id:")
    parent = flag("--parent-worktree")
    parent = parent.split("::", 1)[1] if parent.startswith("id:") else parent.removeprefix("path:")
    assert flag("--setup") == "skip"
    path = os.path.realpath(os.path.join(os.path.dirname(parent), flag("--name")))
    subprocess.run(["git", "-C", parent, "worktree", "add", "--detach", "-q", path, flag("--base-branch")], check=True)
    result = {"worktree": {"id": f"{project}::{path}"}}
elif args[:2] == ["worktree", "rm"]:
    selector = flag("--worktree")
    path = selector.split("::", 1)[1] if selector.startswith("id:") and "::" in selector else selector.removeprefix("path:")
    if os.path.exists(path):
        common = subprocess.check_output(
            ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True,
        ).strip()
        parent = os.path.dirname(common)
        subprocess.run(["git", "-C", parent, "worktree", "remove", path], check=True)
    if log_path := os.environ.get("FAKE_ORCA_WORKTREE_RM_LOG"):
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"{selector}\\n")
    result = {"removed": True, "worktree": selector}
elif args[:2] == ["terminal", "close"]:
    assert "--tab" in args
    handle = flag("--terminal")
    if path := os.environ.get("FAKE_ORCA_CLOSE_LOG"):
        with open(path, "a", encoding="utf-8") as log:
            log.write(f"{handle}\\n")
    mode = os.environ.get("FAKE_ORCA_STOP_MODE", "")
    if os.environ.get("FAKE_ORCA_STOP_UNCONFIRMED") == "1" or mode == "close_failed":
        print(json.dumps({"ok": False, "error": {"code": "terminal_close_failed"}}))
        sys.exit(1)
    if mode == "stale":
        print(json.dumps({"ok": False, "error": {"code": "terminal_handle_stale"}}))
        sys.exit(1)
    result = {"close": {"handle": handle, "ptyKilled": mode != "already_exited"}}
else:
    sys.exit(2)
print(json.dumps({"ok": True, "result": result}))
''')
    path_patch = patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"})
    path_patch.start()
    test.addCleanup(path_patch.stop)


def stages_any() -> List[Dict[str, str]]:
    return [
        {"name": "build", "placement_constraint": "any"},
        {"name": "review", "placement_constraint": "any"},
    ]


def make_lane(
    *,
    lane_id: str,
    placement: str,
    priority: int,
    entry: str,
    submit_point: str,
    agent: Optional[str] = None,
    account_lane: Optional[str] = None,
    key: str = "direct",
    status: str = "live",
    reject_codes: Optional[Sequence[Any]] = None,
    probe: str = "fixture probe",
    source: str = "plan §7",
) -> Dict[str, Any]:
    row: Dict[str, Any] = {"id": lane_id}
    if agent is not None:
        row["agent"] = agent
    if account_lane is not None:
        row["account_lane"] = account_lane
    row["placement"] = placement
    row["priority"] = priority
    row["key"] = key
    row["status"] = status
    row["entry"] = entry
    row["submit_point"] = submit_point
    row["reject_codes"] = [17, "REJECTED_PREFLIGHT"] if reject_codes is None else list(reject_codes)
    row["probe"] = probe
    row["source"] = source
    return row


def lanes_document(lanes: Sequence[Mapping[str, Any]], stages: Optional[Sequence[Mapping[str, str]]] = None) -> Dict[str, Any]:
    return {"stages": list(stages_any() if stages is None else stages), "lanes": list(lanes)}


def codex_remote_lane(lane_id: str = "codex-remote", priority: int = 0, *, agent: str = "codex", account_lane: str = "codex") -> Dict[str, Any]:
    return make_lane(
        lane_id=lane_id,
        agent=agent,
        account_lane=account_lane,
        placement="remote-a",
        priority=priority,
        entry=ORCA_WORKER_ENTRY,
        submit_point=ORCA_REMOTE_SUBMIT,
    )


def codex_remote_lanes(*, failover: bool = False) -> Dict[str, Any]:
    rows = [codex_remote_lane()]
    if failover:
        rows.append(codex_remote_lane("codex-remote-2", 1))
    return lanes_document(rows)


def write_repo_policy(config_dir: Path, repo: str, *, local_only: bool = False, repo_class: str = "normal") -> None:
    entry = {"local_only": local_only, "repo_class": repo_class}
    legacy = {"repos": {repo: dict(entry)}}
    (config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
    (config_dir / "config.json").write_text(
        json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}),
        encoding="utf-8",
    )
    (config_dir / "repo-policy.json").write_text(
        json.dumps(signed_policy({repo: dict(entry)}, legacy)),
        encoding="utf-8",
    )


def set_placement_inflight_cap(config_dir: Path, caps: Mapping[str, int]) -> None:
    path = config_dir / "limits.json"
    limits_doc = json.loads(path.read_text(encoding="utf-8"))
    limits_doc["max_inflight_dispatches_by_placement"] = dict(caps)
    path.write_text(json.dumps(limits_doc), encoding="utf-8")


def set_routing_ratings(config_dir: Path, ratings: Sequence[Mapping[str, Any]]) -> None:
    path = config_dir / "routing.json"
    routing_doc = json.loads(path.read_text(encoding="utf-8"))
    routing_doc["ratings"] = list(ratings)
    path.write_text(json.dumps(routing_doc), encoding="utf-8")


def git_author_env(
    home: Path | str,
    *,
    inherit: Optional[Mapping[str, str]] = None,
    path: Optional[str] = None,
    name: str = "fixture",
    email: str = "fixture.invalid",
    include_global_devnull: bool = False,
) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if inherit is not None:
        env.update(inherit)
    if path is not None:
        env["PATH"] = path
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if include_global_devnull:
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_AUTHOR_NAME"] = name
    env["GIT_AUTHOR_EMAIL"] = email
    env["GIT_COMMITTER_NAME"] = name
    env["GIT_COMMITTER_EMAIL"] = email
    return env


def init_bare_with_git_env(root: Path, name: str) -> tuple[Path, Dict[str, str]]:
    bare = root / name
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    env = git_author_env(root, path=os.environ.get("PATH", ""), name="workro-test", email="workro-test.invalid")
    return bare, env


def make_run_git(env: Mapping[str, str], testcase: Any) -> Callable[..., str]:
    def run_git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        testcase.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    return run_git


def advance_origin_main(upstream: Path, run_git: Callable[..., str]) -> str:
    (upstream / "pr48_unrelated.py").write_text("pr48 = 1\n", encoding="utf-8")
    run_git(upstream, "add", "pr48_unrelated.py")
    run_git(upstream, "commit", "-q", "-m", "merge #48")
    (upstream / "pr17_unrelated.py").write_text("pr17 = 1\n", encoding="utf-8")
    run_git(upstream, "add", "pr17_unrelated.py")
    run_git(upstream, "commit", "-q", "-m", "merge #17")
    moved = run_git(upstream, "rev-parse", "HEAD")
    run_git(upstream, "push", "-q", "origin", "HEAD:refs/heads/main")
    return moved


def sh_c_result(cmd: str, *, cwd: Any = None, env: Any = None, timeout: Any = None) -> exec_local.CommandResult:
    proc = subprocess.run(
        ["/bin/sh", "-c", cmd],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)


def make_ssh_sh_runner(calls: List[List[str]], on_script: Callable[[Sequence[str]], exec_local.CommandResult]):
    def shell_runner(argv, cwd=None, env=None, timeout=None):
        calls.append(list(argv))
        if argv[0] == "ssh":
            cmd = argv[-1]
        elif argv[:2] == ["sh", "-c"]:
            cmd = argv[2]
        else:
            return on_script(argv)
        if cmd == FAKE_SSH_LOADAVG_PROBE:
            return exec_local.CommandResult(0, f"{FAKE_SSH_LOADAVG_LINE}\n", "")
        return sh_c_result(cmd, cwd=cwd, env=env, timeout=timeout)

    return shell_runner


def _git_stdio_proc(argv, **kwargs):
    return subprocess.run(
        argv,
        cwd=kwargs.get("cwd"),
        env=kwargs.get("env"),
        capture_output=True,
        text=True,
        check=False,
    )


def git_stdio_tuple(argv, **kwargs):
    proc = _git_stdio_proc(argv, **kwargs)
    return proc.returncode, proc.stdout, proc.stderr


def git_stdio_result(argv, **kwargs) -> exec_local.CommandResult:
    proc = _git_stdio_proc(argv, **kwargs)
    return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)


def ok_command(dispatch_id: str, **result_extra: Any) -> exec_local.CommandResult:
    result: Dict[str, Any] = {"dispatchId": dispatch_id, **result_extra}
    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")


def ok_runner(dispatch_id: str, **result_extra: Any):
    def _run(argv, **kwargs):
        return ok_command(dispatch_id, **result_extra)

    return _run


def submit_ok(record, ledger, config_dir, dispatch_id, *, now: float = 1700000000.0, placement: str = "remote-a", runner=None, **kwargs):
    if runner is None:
        runner = ok_runner(dispatch_id)
    return remote_dispatch.execute_remote(
        record,
        placement=placement,
        ledger=ledger,
        config_dir=config_dir,
        runner=runner,
        now=now,
        **kwargs,
    )


def remote_submit_event(
    *,
    node: str,
    graph: str,
    feature: str,
    branch: str,
    sample_ref: str,
    timestamp: float,
    repo: str,
    sha: str,
    placement: str = "vm_pro",
    lane: str = "codex-vm",
    agent: str = "codex",
    model: str = "gpt-5.4",
    effort: str = "high",
    account: str = "acct-a1",
    family: str = "openai",
    attempt: int = 1,
    fence: int = 1,
    node_type: str = "implement",
    state: str = "submitted",
    status: str = "submitted",
) -> Dict[str, Any]:
    return {
        "type": "submit",
        "node": node,
        "graph": graph,
        "feature": feature,
        "node_type": node_type,
        "placement": placement,
        "lane": lane,
        "agent": agent,
        "model": model,
        "effort": effort,
        "account": account,
        "family": family,
        "attempt": attempt,
        "fence": fence,
        "repo": repo,
        "sha": sha,
        "branch": branch,
        "sample_ref": sample_ref,
        "state": state,
        "status": status,
        "timestamp": timestamp,
    }


def push_cloned_branch(
    root: Path,
    source: Path,
    dest_url: str,
    branch: str,
    git_env: Mapping[str, str],
    *,
    app_text: str,
    agents: Any,
    work_prefix: str,
    mkdir_src: bool = False,
) -> str:
    work = root / f"{work_prefix}-{branch.replace('/', '_')}"
    subprocess.run(["git", "clone", "-q", str(source), str(work)], env=git_env, check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=git_env, check=True)
    if mkdir_src:
        (work / "src").mkdir(exist_ok=True)
    (work / "src" / "app.py").write_text(app_text, encoding="utf-8")
    agents_path = work / "AGENTS.md"
    if agents is None:
        agents_path.unlink()
    elif isinstance(agents, bytes):
        agents_path.write_bytes(agents)
    else:
        agents_path.write_text(agents, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "-A"], env=git_env, check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"commit {branch}"], env=git_env, check=True)
    sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=git_env, text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", dest_url, f"HEAD:refs/heads/{branch}"], env=git_env, check=True)
    return sha


def submit_event_call(values: Mapping[str, str]) -> str:
    """Build a remote_submit_event(...) call from source expressions keyed by field."""
    ordered = [key for key in _SUBMIT_KEYS if key not in ("type", "node_type")]
    parts = [f"{key}={values[key]}" for key in ordered if key in values]
    return "remote_submit_event(" + ", ".join(parts) + ")"
