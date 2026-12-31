"""Replay bin/workro-run with auto-merge on: ten tasks, real merges and a VM acceptance."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PYTHON = sys.executable or "/usr/bin/python3"
REPO_KEY = "org-x/repo-y"
RUN_ID = "w4regate"
RESOURCE = "generated_artifact:build/regate.json"
INTERFACE = "api.t01"
PARENT_FILE = "docs/t01.md"
BARRIER_POLL_S = 0.02
BARRIER_TIMEOUT_S = 60.0
WAVE1_IDS = ("t01", "t02", "t03", "t04", "t05")
WAVE1_LOCAL_NODES = tuple(f"{RUN_ID}-{idx}-impl" for idx in (2, 3, 4, 5))
WAVE2_IDS = ("t06", "t07", "t08", "t09")

# id, title, owned doc, expected plane, pin, barrier mode for the writer collect.
_TASKS = (
    {"id": "t01", "title": "Document alpha note", "doc": "docs/t01.md", "plane": "agy_cloud", "pin": None, "barrier": "wave1_slow", "prebuild": True,
     "owned_interfaces": [INTERFACE], "shared_resources": [RESOURCE]},
    {"id": "t02", "title": "Document beta note", "doc": "docs/t02.md", "plane": "local", "pin": "local", "barrier": "wave1"},
    {"id": "t03", "title": "Document gamma note", "doc": "docs/t03.md", "plane": "local", "pin": "local", "barrier": "wave1"},
    {"id": "t04", "title": "Document delta note", "doc": "docs/t04.md", "plane": "local", "pin": "local", "barrier": "wave1"},
    {"id": "t05", "title": "Document epsilon note", "doc": "docs/t05.md", "plane": "local", "pin": "local", "barrier": "wave1"},
    {"id": "t06", "title": "Document zeta note", "doc": "docs/t06.md", "plane": "agy_cloud", "pin": "agy_cloud", "barrier": "wave2", "prebuild": True,
     "reads": [PARENT_FILE], "edge": ("t01", "file", PARENT_FILE)},
    {"id": "t07", "title": "Document eta note", "doc": "docs/t07.md", "plane": "agy_cloud", "pin": "agy_cloud", "barrier": "wave2", "prebuild": True,
     "imports": [INTERFACE], "edge": ("t01", "interface", INTERFACE)},
    {"id": "t08", "title": "Document theta note", "doc": "docs/t08.md", "plane": "local", "pin": "local", "barrier": "wave2",
     "shared_resources": [RESOURCE], "edge": ("t01", "resource", RESOURCE)},
    {"id": "t09", "title": "Document iota note", "doc": "docs/t09.md", "plane": "local", "pin": "local", "barrier": "wave2",
     "reads": [PARENT_FILE], "edge": ("t01", "file", PARENT_FILE)},
    {"id": "t10", "title": "Document kappa note", "doc": "docs/t10.md", "plane": "vm", "pin": None, "vm": True,
     "reads": [PARENT_FILE], "edge": ("t01", "file", PARENT_FILE)},
)


def _git_env(home: Path) -> dict[str, str]:
    from tests._helpers_cli_run import git_identity_env
    env = git_identity_env(home)
    env["PATH"] = os.environ.get("PATH") or "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return env


def _run(args, *, env, cwd=None, check=True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=check)


def _git(repo, *args, env) -> None:
    proc = _run(["git", "-C", str(repo), *args], env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")


def _rev(repo, env, rev="HEAD") -> str:
    return _run(["git", "-C", str(repo), "rev-parse", rev], env=env).stdout.strip()


def _lock(path: str):
    handle = open(path + ".lock", "a", encoding="utf-8")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _unlock(handle) -> None:
    fcntl.flock(handle, fcntl.LOCK_UN)
    handle.close()


def _read_json(path: str) -> dict:
    file = Path(path)
    if not file.exists():
        return {}
    return json.loads(file.read_text(encoding="utf-8"))


def _write_json(path: str, doc: dict) -> None:
    target = Path(path)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(doc), encoding="utf-8")
    os.replace(temporary, target)


def _flags(argv: list[str]) -> tuple[list[str], dict[str, str]]:
    positional: list[str] = []
    flags: dict[str, str] = {}
    index = 0
    while index < len(argv):
        item = argv[index]
        if item.startswith("--") and index + 1 < len(argv) and not argv[index + 1].startswith("--"):
            flags[item] = argv[index + 1]
            index += 2
        else:
            positional.append(item)
            index += 1
    return positional, flags


def _git_identity(env: dict[str, str]) -> dict[str, str]:
    copied = dict(env)
    copied["GIT_AUTHOR_NAME"] = "workro-test"
    copied["GIT_AUTHOR_EMAIL"] = "workro-test.invalid"
    copied["GIT_COMMITTER_NAME"] = "workro-test"
    copied["GIT_COMMITTER_EMAIL"] = "workro-test.invalid"
    return copied


def serve_lease() -> int:
    """Fake vm lease entry: acquire, run the tarball commands, release."""
    import tarfile

    command = sys.argv[1] if len(sys.argv) > 1 else ""
    repo = os.environ.get("PROVIDER_REPO", "")
    if not repo or not os.path.isdir(repo):
        print(json.dumps({"status": "denied", "reason": "missing_provider_repo"}))
        return 2
    if command == "acquire":
        print(json.dumps({"status": "leased", "handle": "synthetic_lease"}))
        return 0
    if command == "run":
        archive = sys.argv[sys.argv.index("--tarball") + 1]
        with tarfile.open(archive) as package:
            task = json.loads(package.extractfile("task.json").read().decode("utf-8"))
        results = [
            {"exit_code": 0, "duration_ms": 4, "output_tail": "ok"}
            for _ in task["commands"]
        ]
        print(json.dumps({
            "status": "exited",
            "exit_code": 0,
            "stdout": json.dumps({"sha": task["sha"], "results": results}),
        }))
        return 0
    if command == "release":
        print(json.dumps({"status": "released"}))
        return 0
    print(json.dumps({"status": "denied", "reason": "unknown_command"}))
    return 2


def _ref_sha(bare: str, ref: str) -> str:
    proc = subprocess.run(
        ["git", "--git-dir", bare, "rev-parse", "--verify", ref],
        text=True, capture_output=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"missing {ref}")
    return proc.stdout.strip()


def _git_retry(args: list[str], env: dict[str, str], attempts: int = 6):
    last = None
    for attempt in range(attempts):
        last = subprocess.run(args, env=env, text=True, capture_output=True, check=False)
        if last.returncode == 0:
            return last
        time.sleep(0.15 * (attempt + 1))
    detail = (last.stderr or last.stdout or "").strip() if last else "git failed"
    raise RuntimeError(detail)


def _noff_main(bare: str, tip: str) -> str:
    work = os.path.realpath(tempfile.mkdtemp(prefix="w4-gh-merge-"))
    env = _git_identity(os.environ)
    try:
        _git_retry(["git", "clone", "-q", "-b", "main", bare, work], env)
        _git_retry([
            "git", "-C", work, "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid",
            "merge", "--no-ff", "--no-edit", tip,
        ], env)
        _git_retry(["git", "-C", work, "push", "-q", "origin", "HEAD:refs/heads/main"], env)
        return subprocess.check_output(["git", "-C", work, "rev-parse", "HEAD"], env=env, text=True).strip()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def serve_gh(state_file: str) -> int:
    """Fake gh that records unique PRs and lands a real no-ff merge on the bare main."""
    positional, flags = _flags(sys.argv[1:])
    handle = _lock(state_file)
    try:
        state = _read_json(state_file)
        bare = state["bare"]
        repo = flags.get("--repo", REPO_KEY)
        owner, name = repo.split("/")
        if positional[:2] == ["pr", "create"]:
            branch = flags["--head"]
            tip = _ref_sha(bare, "refs/heads/" + branch)
            number = int(state.get("next", 1))
            state["next"] = number + 1
            url = f"https://github.com/{repo}/pull/{number}"
            record = {"number": number, "branch": branch, "tip": tip, "url": url, "merge": None}
            state.setdefault("by_branch", {})[branch] = record
            state.setdefault("by_number", {})[str(number)] = record
            _write_json(state_file, state)
            print(url)
            return 0
        if positional[:2] == ["pr", "view"]:
            target = positional[2]
            record = state["by_number" if target.isdigit() else "by_branch"][target if target.isdigit() else target]
            requested = flags.get("--json", "")
            if requested == "mergeCommit":
                oid = record.get("merge")
                if not oid:
                    print("merge commit missing", file=sys.stderr)
                    return 1
                print(json.dumps({"mergeCommit": {"oid": oid}}))
                return 0
            if requested == "baseRefName,state":
                print(json.dumps({"baseRefName": "main", "state": "OPEN"}))
                return 0
            tip = _ref_sha(bare, "refs/heads/" + record["branch"])
            print(json.dumps({
                "number": record["number"],
                "url": record["url"],
                "state": "OPEN",
                "headRefName": record["branch"],
                "headRefOid": tip,
                "baseRefName": "main",
                "isCrossRepository": False,
                "headRepository": {"name": name},
                "headRepositoryOwner": {"login": owner},
            }))
            return 0
        if positional[:2] == ["pr", "merge"]:
            number = positional[2]
            record = state["by_number"][number]
            tip = flags.get("--match-head-commit")
            head = _ref_sha(bare, "refs/heads/" + record["branch"])
            if tip and head != tip:
                print("head mismatch", file=sys.stderr)
                return 1
            record["merge"] = _noff_main(bare, head)
            state["by_branch"][record["branch"]] = record
            state["by_number"][number] = record
            _write_json(state_file, state)
            print("merged")
            return 0
    except Exception as exc:
        print(f"gh stub failed: {exc}", file=sys.stderr)
        return 1
    finally:
        _unlock(handle)
    print(f"unexpected gh args: {sys.argv[1:]}", file=sys.stderr)
    return 2


def _diff_repo(spec: str, tip: str, bare: str) -> str:
    match = re.search(r" in (/\S+)", spec)
    if match:
        candidate = match.group(1)
        probe = subprocess.run(
            ["git", "-C", candidate, "cat-file", "-e", f"{tip}^{{commit}}"],
            capture_output=True, check=False,
        )
        if probe.returncode == 0:
            return candidate
    return bare


def _review_binding(spec: str) -> tuple[str, str] | None:
    remote = re.search(r"base \S+ \(([0-9a-f]{40})\) branch \S+ commit ([0-9a-f]{40})", spec)
    if remote:
        return remote.group(1), remote.group(2)
    local = re.search(r"\(([0-9a-f]{40})\.\.([0-9a-f]{40})\)", spec)
    if local:
        return local.group(1), local.group(2)
    return None


def _implement_commit(state: dict, spec: str) -> tuple[str, str]:
    filename = re.search(r"Allowed files: (\S+)", spec)
    base = re.search(r"Base: ([0-9a-f]{40})", spec)
    if not filename or not base:
        raise RuntimeError("implement spec missing Allowed files or Base")
    relative = filename.group(1)
    work = os.path.realpath(tempfile.mkdtemp(prefix="w4-writer-", dir=state["clones"]))
    env = _git_identity(os.environ)
    _git_retry(["git", "clone", "-q", state["bare"], work], env)
    _git_retry(["git", "-C", work, "checkout", "-q", "-B", "w4tip", base.group(1)], env)
    destination = Path(work) / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(f"note for {relative}\n", encoding="utf-8")
    _git_retry(["git", "-C", work, "add", relative], env)
    _git_retry([
        "git", "-C", work, "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid",
        "commit", "-qm", "note",
    ], env)
    return work, relative


def _ledger_node_events(ledger_path: Path) -> set[tuple[str, str]]:
    if not ledger_path.is_file():
        return set()
    seen: set[tuple[str, str]] = set()
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        node = row.get("node")
        kind = row.get("type")
        if isinstance(node, str) and isinstance(kind, str):
            seen.add((node, kind))
    return seen


def barrier_ready(barrier_dir: str, ledger_path: str, task_id: str, mode: str) -> bool:
    """Record arrival and return True once the deterministic wave barrier is satisfied."""
    bdir = Path(barrier_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    ledger = Path(ledger_path)
    wave = "wave1" if mode in ("wave1", "wave1_slow") else "wave2"
    wave_ids = WAVE1_IDS if wave == "wave1" else WAVE2_IDS
    wave_nodes = tuple(
        f"{RUN_ID}-{idx}-impl"
        for idx, task in enumerate(_TASKS, 1)
        if task["id"] in wave_ids
    )
    marker = bdir / f"{wave}.{task_id}"
    if not marker.exists():
        tmp_marker = bdir / f".{wave}.{task_id}.{os.getpid()}.tmp"
        tmp_marker.write_text("1", encoding="utf-8")
        os.replace(tmp_marker, marker)

    if not all((bdir / f"{wave}.{tid}").exists() for tid in wave_ids):
        return False
    events = _ledger_node_events(ledger)
    if not all((node, "submit") in events for node in wave_nodes):
        return False
    if mode == "wave1_slow":
        return all((node, "receipt") in events for node in WAVE1_LOCAL_NODES)
    return True


def wait_barrier(
    barrier_dir: str,
    ledger_path: str,
    task_id: str,
    mode: str,
    *,
    timeout: float | None = None,
) -> None:
    """Block until barrier_ready() is True; fail closed with TimeoutError on timeout."""
    effective_timeout = BARRIER_TIMEOUT_S if timeout is None else timeout
    deadline = time.monotonic() + effective_timeout
    while True:
        if barrier_ready(barrier_dir, ledger_path, task_id, mode):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"wave barrier timed out after {effective_timeout:.2f}s for task={task_id} mode={mode}"
            )
        time.sleep(min(BARRIER_POLL_S, remaining))


def serve_barrier() -> int:
    """CLI wrapper for agy-wrapper.sh wait to synchronize at the deterministic wave barrier."""
    if len(sys.argv) != 5:
        print(f"unexpected barrier args: {sys.argv[1:]}", file=sys.stderr)
        return 2
    try:
        wait_barrier(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
    except TimeoutError as exc:
        print(f"barrier timeout: {exc}", file=sys.stderr)
        return 124
    return 0


def serve_orca(state_file: str) -> int:
    """Local orca stub: clone-and-commit implement writers, and bound review verdicts."""
    args = sys.argv[1:]
    log = _read_json(state_file).get("log")
    if log:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(args) + "\n")
    if args[:3] == ["orchestration", "worker-start", "--help"]:
        from workro import orca_probe
        print(orca_probe.build_fake_worker_start_help())
        return 0
    if args[:2] == ["repo", "list"]:
        from workro import orca_probe
        state = _read_json(state_file)
        print(orca_probe.build_fake_repo_list_json([
            {"id": state["proj_id"], "path": state["repo_path"], "displayName": "repo-y"},
        ]))
        return 0
    if args[:2] == ["orchestration", "worker-list"]:
        print(json.dumps({"ok": True, "result": {"workers": []}}))
        return 0
    if args[:2] == ["orchestration", "worker-release"]:
        print("released")
        return 0
    if args[:2] == ["worktree", "create"]:
        state = _read_json(state_file)
        print(json.dumps({"ok": True, "result": {"worktree": {"id": f"{state['proj_id']}::{state['review_wt']}"}}}))
        return 0
    if args[:2] == ["orchestration", "worker-show"]:
        did = args[args.index("--dispatch") + 1]
        handle = _lock(state_file)
        try:
            state = _read_json(state_file)
            barrier_spec = state.get("barriers", {}).get(did)
            barrier_dir = state.get("barrier_dir", "")
            ledger_path = state.get("ledger_path", "")
            task_id = state.get("tasks", {}).get(did, "task_w4_regate")
            run_id = "run_w4_regate"
        finally:
            _unlock(handle)
        worker_state = "succeeded"
        if barrier_spec and barrier_dir and ledger_path:
            if not barrier_ready(barrier_dir, ledger_path, barrier_spec["task_id"], barrier_spec["mode"]):
                worker_state = "running"
        print(json.dumps({"ok": True, "result": {
            "dispatchId": did, "taskId": task_id, "runId": run_id, "state": worker_state,
        }}))
        return 0
    if args[:2] == ["orchestration", "inbox"]:
        handle = _lock(state_file)
        try:
            state = _read_json(state_file)
            messages = [{"type": "worker_done", "payload": json.dumps(payload)} for payload in state.get("inbox", {}).values()]
        finally:
            _unlock(handle)
        print(json.dumps({"ok": True, "result": {"messages": messages, "count": len(messages)}}))
        return 0
    if args[:2] != ["orchestration", "worker-start"]:
        print(f"unexpected orca args: {args}", file=sys.stderr)
        return 2
    from workro import orca_probe
    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")
    if err or parsed is None:
        print(f"error_code={err or 'invalid_arguments'}", file=sys.stderr)
        return 1
    spec = Path(parsed["--spec-file"]).read_text(encoding="utf-8")
    state = _read_json(state_file)
    verdict = re.search(r"verdict json to (\S+\.verdict\.json)", spec)
    try:
        if verdict:
            from workro import accept
            path = Path(verdict.group(1))
            path.parent.mkdir(parents=True, exist_ok=True)
            binding = _review_binding(spec)
            if binding is None:
                print("review spec missing base and tip", file=sys.stderr)
                return 2
            base, tip = binding
            diff, diff_err = accept.compute_diff_sha256(_diff_repo(spec, tip, state["bare"]), base, tip)[:2]
            if not diff:
                print(f"diff failed: {diff_err}", file=sys.stderr)
                return 2
            path.write_text(json.dumps({
                "repo": state["repo"], "base": base, "tip": tip, "diff_sha256": diff, "verdict": "approve",
            }), encoding="utf-8")
            did = "ctx_rev_" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
            payload = {"taskId": "task_w4_review", "dispatchId": did, "outcome": "succeeded", "reportPath": str(path)}
            workspace = f"{state['proj_id']}::{state['review_wt']}"
            barrier_spec = None
        else:
            workspace_path, relative = _implement_commit(state, spec)
            did = "ctx_local_" + hashlib.sha256(relative.encode("utf-8")).hexdigest()[:16]
            payload = {"taskId": "task_w4_regate", "dispatchId": did, "outcome": "succeeded"}
            workspace = f"{state['proj_id']}::{workspace_path}"
            barrier_spec = state.get("barrier_by_file", {}).get(relative)
    except Exception as exc:
        print(f"worker-start failed: {exc}", file=sys.stderr)
        return 1
    handle = _lock(state_file)
    try:
        current = _read_json(state_file)
        current.setdefault("inbox", {})[did] = payload
        current.setdefault("tasks", {})[did] = payload["taskId"]
        if barrier_spec:
            current.setdefault("barriers", {})[did] = barrier_spec
        _write_json(state_file, current)
    finally:
        _unlock(handle)
    print(orca_probe.format_receipt_line(
        did, agent=parsed["--agent"], model=parsed["--model"], workspace=workspace,
        task_id=payload["taskId"], run_id="run_w4_regate",
    ))
    return 0


def _edge(task: dict) -> list[dict]:
    edge = task.get("edge")
    if not edge:
        return []
    parent, kind, ref = edge
    return [{"id": parent, "evidence": {"kind": kind, "ref": ref}}]


def _run_spec(task: dict) -> dict:
    spec = {"id": task["id"], "verify": ["true"], "est_lines": 40, "depends_on": _edge(task)}
    for field in ("reads", "imports", "owned_interfaces", "shared_resources"):
        if task.get(field):
            spec[field] = list(task[field])
    if task.get("vm"):
        spec["type"] = "vm_accept"
        return spec
    spec.update(task_file="task.txt", title=task["title"], allowed_files=[task["doc"]])
    if task.get("pin"):
        spec["placement_constraint"] = task["pin"]
    return spec


def _stub(path: Path, call: str) -> None:
    from tests._helpers_cli_run import write_exec
    write_exec(path, f"#!{PYTHON}\nimport sys\nsys.path.insert(0, {str(REPO_ROOT)!r})\nfrom tests import test_w4_regate as mod\nraise SystemExit({call})\n")


def _events(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


class W4RealEntrypointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests._helpers_cli_run import materialize_e2e_operator, write_exec
        from tests._helpers_workro_run import (
            DRIVER,
            FAKE_AGY_DISPATCH,
            FAKE_CAPACITY_SCRIPT,
            PROJ_ID,
        )
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="w4-regate-")))
        cls.addClassCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = _git_env(tmp)
        repo = tmp / "repo"
        bare = tmp / "remote.git"
        repo.mkdir()
        (repo / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        (repo / "docs").mkdir()
        (repo / "docs" / "note.md").write_text("seed\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_export.py").write_text(
            "from pathlib import Path\nfrom unittest import TestCase\n\n"
            "class ExportTest(TestCase):\n"
            "    def test_docs_exported(self):\n"
            "        self.assertTrue(Path('docs/note.md').is_file())\n",
            encoding="utf-8",
        )
        _git(repo, "init", "-q", "-b", "main", env=env)
        _git(repo, "add", ".", env=env)
        _git(repo, "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "commit", "-qm", "init", env=env)
        _run(["git", "init", "-q", "--bare", str(bare)], env=env)
        _run(["git", "--git-dir", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env)
        base = _rev(repo, env)
        _git(repo, "push", "-q", bare.as_uri(), "HEAD:refs/heads/main", env=env)
        shas = {"main": base}
        for task in _TASKS:
            if not task.get("prebuild"):
                continue
            parent = shas["t01"] if task["id"] != "t01" else base
            index = _TASKS.index(task) + 1
            branch = f"workro/{RUN_ID}-{index}-impl"
            work = tmp / f"pre-{task['id']}"
            _run(["git", "clone", "-q", bare.as_uri(), str(work)], env=env)
            _git(work, "checkout", "-q", "-B", branch, parent, env=env)
            destination = work / task["doc"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(f"prebuilt {task['id']}\n", encoding="utf-8")
            _git(work, "add", task["doc"], env=env)
            _git(work, "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "commit", "-qm", task["id"], env=env)
            _git(work, "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}", env=env)
            shas[task["id"]] = _rev(work, env)

        cfg = tmp / "cfg"
        cfg.mkdir()
        state_dir = tmp / "state"
        stub = tmp / "bin"
        stub.mkdir()
        review_wt = tmp / "review-wt"
        review_wt.mkdir()
        clones = tmp / "clones"
        clones.mkdir()
        orca_state = tmp / "orca-state.json"
        gh_state = tmp / "gh-state.json"
        orca_log = tmp / "orca.log"
        task_file = tmp / "task.txt"
        task_file.write_text("Write the note for this task.\n", encoding="utf-8")
        suite = REPO_ROOT / "tests" / "fixtures" / "remote_suite" / "fake_entry.sh"
        lease = tmp / "vm-lease.py"
        _stub(lease, "mod.serve_lease()")
        barriers_dir = tmp / "barriers"
        barriers_dir.mkdir()
        ledger_file = state_dir / "ledger.jsonl"
        barrier_cmd = tmp / "barrier-wait.py"
        _stub(barrier_cmd, "mod.serve_barrier()")
        wrapper = tmp / "agy-wrapper.sh"
        cases = []
        for task in _TASKS:
            if not task.get("prebuild"):
                continue
            index = _TASKS.index(task) + 1
            node = f"{RUN_ID}-{index}-impl"
            term = f"term_00000000-0000-4000-8000-{index:012d}"
            cases.append(
                f"*{node}*) export FAKE_BRANCH=workro/{node} FAKE_WAIT_COMMIT={shas[task['id']]} "
                f"FAKE_TERMINAL={term} W4_TASK_ID={task['id']} W4_BARRIER_MODE={task['barrier']} ;;\n"
            )
        write_exec(
            wrapper,
            "#!/bin/sh\nset -eu\ncase \"$*\" in\n" + "".join(cases) + "esac\n"
            f"if [ \"$1\" != wait ]; then git --git-dir {shlex_bare(bare)} update-ref "
            f"\"refs/heads/$FAKE_BRANCH\" \"$FAKE_WAIT_COMMIT\"; else "
            f"{shlex_bare(barrier_cmd)} {shlex_bare(barriers_dir)} {shlex_bare(ledger_file)} "
            f"\"$W4_TASK_ID\" \"$W4_BARRIER_MODE\"; fi\n"
            f"exec {shlex_bare(FAKE_AGY_DISPATCH)} \"$@\"\n",
        )
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement",
                 "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review",
                 "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1", "acct-q1"], "anthropic": ["acct-d1"]},
        }
        lane_tail = {"status": "live", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"}
        lanes = {"stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}], "lanes": [
            {"id": "claude-cloud", "agent": "codex", "account_lane": "quota", "placement": "claude_cloud", "priority": 0,
             "key": "direct", "entry": str(FAKE_AGY_DISPATCH), "submit_point": "remote_dispatch_invoked", **lane_tail},
            {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud", "priority": 1,
             "key": "direct", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", **lane_tail},
            {"id": "local_orca_worker", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 2,
             "key": "direct", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", **lane_tail},
            {"id": "local_audit", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 3,
             "key": "direct", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", **lane_tail},
            {"id": "instabox-vm", "agent": "vm", "account_lane": "instabox", "placement": "vm_pro", "priority": 4,
             "key": "none", "entry": "vm-lease", "submit_point": "lease acquired", **lane_tail},
        ]}
        cap_script = tmp / "capacity.sh"
        cap_body = FAKE_CAPACITY_SCRIPT + (
            "printf 'quota    acct-q1   none                                      "
            "暂停     2099-01-01T00:00:00Z 实测/quota\\n'\n"
        )
        placeholder = "#!/bin/sh\nexit 0\n"
        materialize_e2e_operator(
            cfg_dir=cfg, stub_bin=stub, routing=routing, lanes=lanes, repo_key=REPO_KEY, repo_dir=repo,
            push_url=bare.as_uri(), proj_id=PROJ_ID, dispatch_script=wrapper, wait_timeout_s=150,
            orca_state=orca_state, gh_state=gh_state, orca_log=orca_log, gh_log=tmp / "gh.log",
            orca_doc={"proj_id": PROJ_ID, "repo_path": str(repo)}, pr_url=f"https://github.com/{REPO_KEY}/pull/1",
            python=PYTHON, src_dir=SRC_DIR, orca_template=placeholder, gh_template=placeholder,
            cap_script=cap_script, cap_body=cap_body,
        )
        barrier_by_file = {
            task["doc"]: {"task_id": task["id"], "mode": task["barrier"]}
            for task in _TASKS
            if task.get("pin") == "local"
        }
        _write_json(str(orca_state), {
            "proj_id": PROJ_ID, "repo": REPO_KEY, "repo_path": str(repo), "bare": str(bare),
            "review_wt": str(review_wt), "clones": str(clones), "log": str(orca_log),
            "barrier_dir": str(barriers_dir), "ledger_path": str(ledger_file),
            "barrier_by_file": barrier_by_file, "inbox": {}, "tasks": {}, "barriers": {},
        })
        _write_json(str(gh_state), {"bare": str(bare), "next": 1, "by_branch": {}, "by_number": {}})
        _stub(stub / "orca", f"mod.serve_orca({str(orca_state)!r})")
        _stub(stub / "gh", f"mod.serve_gh({str(gh_state)!r})")
        limits = json.loads((cfg / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"]["value"] = [6, 6]
        # "remote" caps every non-local placement, so two agy writers need it above 1.
        limits["plane_caps"]["value"] = {"cloud": 4, "remote": 4, "vm": 2, "local": 6}
        (cfg / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        (cfg / "accept-policy.json").write_text(json.dumps({
            "repos": {REPO_KEY: {"auto_merge": True}},
        }), encoding="utf-8")
        local_exec = json.loads((cfg / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_suite"] = {"script": str(suite)}
        (cfg / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        config = json.loads((cfg / "config.json").read_text(encoding="utf-8"))
        config["vm_lease_entry"] = str(lease)
        (cfg / "config.json").write_text(json.dumps(config), encoding="utf-8")
        readings = json.loads((cfg / "readings-map.json").read_text(encoding="utf-8"))
        readings.setdefault("providers", {})["quota"] = {
            "lane": "quota", "family": "openai", "group": "openai", "paid": False,
        }
        (cfg / "readings-map.json").write_text(json.dumps(readings), encoding="utf-8")
        specs = []
        for task in _TASKS:
            path = tmp / f"{task['id']}.json"
            path.write_text(json.dumps(_run_spec(task)), encoding="utf-8")
            specs.extend(["--task-spec", str(path)])
        driver_env = dict(env)
        driver_env["PATH"] = f"{stub}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{driver_env['PATH']}"
        driver_env["WORKRO_CONFIG_DIR"] = str(cfg)
        driver_env["WORKRO_STATE_DIR"] = str(state_dir)
        driver_env["WORKRO_CAPACITY_SCRIPT"] = str(cap_script)
        driver_env["PYTHONPATH"] = str(SRC_DIR)
        driver_env["WORKRO_EARLY_PR"] = "off"  # The fake gh of this fixture has no gh api.
        driver_env["FAKE_DISPATCH_MODE"] = "ok"
        driver_env["FAKE_LOG"] = str(tmp / "fake-dispatch.log")
        # Hermetic fake-Orca harness sets synthetic Orca session values consistently with other driver e2e suites.
        driver_env["ORCA_AGENT_SESSION_ID"] = "synthetic-w4-session"
        driver_env["ORCA_AGENT_SESSION_SPAWN_TOKEN"] = "synthetic-w4-token"
        proc = subprocess.run(
            [str(DRIVER), *specs, "--repo", REPO_KEY, "--data-level", "normal", "--state-dir", str(state_dir),
             "--run-id", RUN_ID, "--poll-interval", "0.1", "--timeout", "240", "--base-sha", base, "--risk", "small"],
            env=driver_env, text=True, capture_output=True, check=False, timeout=360,
        )
        ledger_path = state_dir / "ledger.jsonl"
        detail = (proc.stderr or "")[-4000:]
        if proc.returncode != 0 or not ledger_path.is_file():
            raise AssertionError(f"rc={proc.returncode}\n{detail}\n--- orca ---\n{_tail(orca_log)}")
        _git(repo, "fetch", "-q", bare.as_uri(), "main", env=env)
        _git(repo, "merge", "--ff-only", "FETCH_HEAD", env=env)
        cls.base, cls.t01_tip = base, shas["t01"]
        history = _run(["git", "-C", str(repo), "rev-list", "--parents", "HEAD"], env=env).stdout
        cls.main_parents = {sha: parents for sha, *parents in map(str.split, history.splitlines())}
        cls.state_dir = str(state_dir)
        cls.rows = _events(ledger_path)
        cls.metadata = json.loads((state_dir / "run-metadata.json").read_text(encoding="utf-8"))

    def _event(self, node, kind):
        matches = [row for row in self.rows if row.get("node") == node and row["type"] == kind]
        self.assertEqual(len(matches), 1, (node, kind))
        return matches[0]

    def _completed_worker(self, node, node_type, placement):
        submit = self._event(node, "submit")
        receipt = self._event(node, "receipt")
        for row in (submit, receipt):
            self.assertEqual((row["node_type"], row["placement"], row["repo"]), (node_type, placement, REPO_KEY))
        for key in ("attempt", "fence", "sample_ref", "sha"):
            self.assertEqual(receipt[key], submit[key], key)
        self.assertEqual((submit["status"], receipt["status"], receipt["exit_code"]), ("submitted", "completed", 0))
        self.assertLess(submit["timestamp"], receipt["timestamp"])
        return submit, receipt

    def test_every_writer_is_reviewed_tested_and_merged_in_order(self) -> None:
        from workro import accept
        from workro.export import _parse_timestamp
        node_map = {task["id"]: f"{RUN_ID}-{index}-{'vm-accept' if task.get('vm') else 'impl'}"
                    for index, task in enumerate(_TASKS, 1)}
        self.assertEqual(self.metadata["manifest_node_map"], node_map)
        vm, verified = self._completed_worker(node_map["t10"], "vm_accept", "vm_pro")
        self.assertEqual(vm["sha"], self.t01_tip)
        self.assertEqual([result["exit_code"] for result in verified["verification_results"]], [0])

        runs = self.metadata["runs"]
        planes = {task["id"]: task["plane"] for task in _TASKS if not task.get("vm")}
        self.assertCountEqual([run["task_id"] for run in runs], planes.keys())
        self.assertEqual(self.metadata["ci_run_map"], {run["task_id"]: run["run_id"] for run in runs})
        self.assertEqual(len({run["run_id"] for run in runs}), len(runs))
        self.assertCountEqual([run["pr_number"] for run in runs], range(1, len(planes) + 1))
        for run in runs:
            tid = run["task_id"]
            with self.subTest(task=tid):
                node = node_map[tid]
                placement = "local_orca_worker" if planes[tid] == "local" else planes[tid]
                submit, receipt = self._completed_worker(node, "implement", placement)
                accepted = self._event(node, "accept")
                base, tip = submit["sha"], receipt["commit"]
                self.assertEqual(self.main_parents[tip], [base])
                reviews = [row["node"] for row in self.rows if row["type"] == "graph_accepted"
                           and row.get("writer_node_id") == node]
                self.assertEqual(len(reviews), 1)
                review, report = self._completed_worker(reviews[0], "review", "local_audit")
                self.assertEqual((review["sha"], review["commit"]), (base, tip))
                approved = self._event(reviews[0], "accept")
                verdict, _, error, detail = accept.read_bound_review(
                    self.state_dir, report["report_path"], (REPO_KEY, base, tip)
                )
                self.assertIsNone(error, detail)
                self.assertEqual(verdict["verdict"], "approve")
                self.assertEqual(approved["sample_ref"], "verdict:" + accept._canonical_sha256(verdict))
                for worker, decision in ((submit, accepted), (review, approved)):
                    self.assertEqual(decision["status"], "accepted")
                    self.assertEqual((decision["attempt"], decision["fence"]), (worker["attempt"], worker["fence"]))
                    self.assertEqual((decision["repo"], decision["commit"], decision["sha"]), (REPO_KEY, base, tip))
                    self.assertEqual(decision["diff_sha256"], verdict["diff_sha256"])

                opened, merged = self._event(node, "pr_opened"), self._event(node, "merge")
                self.assertEqual((opened["status"], merged["status"], run["status"]), ("opened", "merged", "passed"))
                self.assertTrue(run["run_id"].strip())
                self.assertEqual(self.main_parents[merged["commit"]][1:], [tip])
                binding = (accepted["sha"], opened["pr_number"], REPO_KEY)
                for row, head in ((opened, "sha"), (run, "head_sha"), (merged, "sha")):
                    self.assertEqual((row[head], row["pr_number"], row["repo"]), binding)
                intake = _parse_timestamp(self._event(node, "handover")["timestamp"])
                self.assertLess(intake.timestamp(), submit["timestamp"])
                # Remote review acceptance and PR opening share a timestamp.
                self.assertLess(report["timestamp"], approved["timestamp"])
                if planes[tid] == "local":
                    self.assertLess(approved["timestamp"], accepted["timestamp"])
                else:
                    self.assertLessEqual(approved["timestamp"], opened["timestamp"])
                self.assertLess(receipt["timestamp"], review["timestamp"])
                times = [report["timestamp"], accepted["timestamp"], opened["timestamp"],
                         run["started_at"], run["completed_at"], merged["timestamp"]]
                for earlier, later in zip(times, times[1:]):
                    self.assertLess(earlier, later)

    def test_batch_fills_its_slots_and_starts_each_task_on_its_recorded_base(self) -> None:
        inflight = peak = 0
        for row in self.rows:
            if row.get("node_type") == "implement" and row["type"] in ("submit", "receipt"):
                inflight += 1 if row["type"] == "submit" else -1
                peak = max(peak, inflight)
        self.assertIn(peak, (4, 5, 6))
        self.assertEqual(inflight, 0)
        pins = [row for row in self.rows if row.get("status") == "base_pinned"]
        writers = {task["id"]: task for task in _TASKS if not task.get("vm")}
        self.assertCountEqual([pin["feature"] for pin in pins], writers.keys())
        nodes = self.metadata["manifest_node_map"]
        for pin in pins:
            task = writers[pin["feature"]]
            submit = self._event(nodes[task["id"]], "submit")
            self.assertEqual((pin["type"], pin["graph"]), ("supervisor_message", RUN_ID))
            stacked = "edge" in task and task["edge"][1] != "resource"
            self.assertEqual(pin["sha"], self.t01_tip if stacked else self.base, task["id"])
            self.assertEqual(submit["sha"], pin["sha"], task["id"])
            self.assertLess(pin["timestamp"], submit["timestamp"])
            if "edge" in task:
                parent = self._event(nodes[task["edge"][0]], "receipt")
                self.assertLess(parent["timestamp"], submit["timestamp"])
        route = self._event(nodes["t01"], "route")
        submit = self._event(nodes["t01"], "submit")
        self.assertLessEqual(route["timestamp"], submit["timestamp"])
        for key in ("attempt", "fence", "lane", "placement"):
            self.assertEqual(route[key], submit[key], key)
        exhausted = {item["cand"].split("/", 1)[0] for item in route["excluded"]
                     if item["reason"] == "capacity_exhausted"}
        self.assertIn("claude-cloud", exhausted)
        self.assertNotIn(submit["lane"], exhausted)


class W4BarrierFailClosedTests(unittest.TestCase):
    def test_barrier_timeout_fails_closed(self) -> None:
        from contextlib import redirect_stderr
        import io
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="w4-barrier-timeout-") as td:
            bdir = Path(td) / "barriers"
            ledger = Path(td) / "ledger.jsonl"
            with self.assertRaises(TimeoutError):
                wait_barrier(str(bdir), str(ledger), "t01", "wave1", timeout=0.03)
            err = io.StringIO()
            with patch.object(sys, "argv", ["barrier-wait.py", str(bdir), str(ledger), "t01", "wave1"]), \
                    patch(f"{__name__}.BARRIER_TIMEOUT_S", 0.03), \
                    redirect_stderr(err):
                rc = serve_barrier()
            self.assertEqual(rc, 124)
            self.assertIn("timed out", err.getvalue())


def _tail(path: Path, limit: int = 2000) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")[-limit:]


def shlex_bare(path: Path) -> str:
    import shlex
    return shlex.quote(str(path))


if __name__ == "__main__":
    unittest.main()
