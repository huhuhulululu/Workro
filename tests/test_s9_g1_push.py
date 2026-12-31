"""Publish a rejected local writer tip before dispatching non-local rework."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
import sys
import unittest

from tests._helpers_cli_run import git_identity_env
from tests._helpers_workro_run import (
    FAKE_AGY_DISPATCH,
    FAKE_CAPACITY_SCRIPT,
    PROJ_ID,
    REPO_KEY,
    SRC_DIR,
    _WorkroRunRealEndToEndBase,
    _write_exec,
)
from workro import accept, ledger

CLAUDE = "claude-fable-5-2"
GEMINI = "gemini-4-neon"
GROK = "grok-4.7"
BLOCK_FINDING = json.dumps(
    {
        "findings": [
            {
                "location": "note.txt:1",
                "invariant": "preserve trailing newline",
                "reproducer": "read note.txt and observe missing newline",
            }
        ]
    }
)


LOCAL_ORCA_TEMPLATE = '''#!{python}
from contextlib import contextmanager
import fcntl, json, os, re, subprocess, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import accept, orca_probe

cfg_path = Path({state_file!r})
lock_path = cfg_path.with_suffix(".lock")
log = Path({log_file!r})
args = sys.argv[1:]


@contextmanager
def _state_lock():
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{{path.name}}.{{os.getpid()}}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _load_cfg():
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _git_env(home_dir: str) -> dict:
    return {{
        "PATH": os.environ.get("PATH", ""),
        "HOME": home_dir,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }}


with _state_lock():
    cfg = _load_cfg()
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(orca_probe.build_fake_worker_start_help())
    raise SystemExit(0)

if args[:2] == ["repo", "list"]:
    print(orca_probe.build_fake_repo_list_json([{{"id": cfg["proj_id"], "path": cfg["repo_path"], "displayName": "repo-y"}}]))
    raise SystemExit(0)

if args[:2] == ["worktree", "create"]:
    project = args[args.index("--repo") + 1].removeprefix("id:")
    base = args[args.index("--base-branch") + 1]
    child = Path(cfg["repo_path"]).parent / args[args.index("--name") + 1]
    env = _git_env(cfg["home_dir"])
    has_base = subprocess.run(["git", "-C", cfg["repo_path"], "cat-file", "-e", base + "^{{commit}}"], env=env, check=False).returncode == 0
    if not has_base:
        subprocess.run(["git", "-C", cfg["repo_path"], "fetch", "-q", Path(cfg["remote_git"]).as_uri(), base], env=env, check=True)
    subprocess.run(["git", "-C", cfg["repo_path"], "worktree", "add", "--detach", "-q", str(child), base], env=env, check=True)
    print(json.dumps({{"ok": True, "result": {{"worktree": {{"id": f"{{project}}::{{child}}"}}}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-list"]:
    print(json.dumps({{"ok": True, "result": {{"workers": []}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-start"]:
    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")
    if err or parsed is None:
        print(f"error_code={{err or 'invalid_arguments'}}", file=sys.stderr)
        raise SystemExit(1)
    spec_text = Path(parsed["--spec-file"]).read_text(encoding="utf-8")
    m_vp = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec_text)
    env = _git_env(cfg["home_dir"])
    if not m_vp:
        # Local implement writer: commit in a linked worktree without pushing to origin.
        base_sha = parsed["--base-branch"]
        m_br = re.search(r"^branch:\\s*(\\S+)", spec_text, re.MULTILINE)
        with _state_lock():
            fresh = _load_cfg()
            attempt_no = int(fresh.get("local_writer_count", 0)) + 1
            fresh["local_writer_count"] = attempt_no
            branch = m_br.group(1) if m_br else (f"workro/r-impl" if attempt_no == 1 else f"workro/r-impl-attempt-{{attempt_no}}")
            wt = Path(fresh["worktree_root"]) / f"local-writer-{{attempt_no}}"
            subprocess.run(["git", "-C", fresh["repo_path"], "worktree", "add", "-q", "-b", branch, str(wt), base_sha], env=env, check=True)
            (wt / "note.txt").write_text(f"local writer attempt {{attempt_no}}\\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "note.txt"], env=env, check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"local writer attempt {{attempt_no}}"], env=env, check=True)
            tip = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], env=env, text=True).strip()
            did = f"ctx_local_impl_{{attempt_no}}"
            fresh.setdefault("local_tips", {{}})[str(attempt_no)] = tip
            fresh.setdefault("inbox", {{}})[did] = {{"dispatchId": did, "taskId": f"task_local_impl_{{attempt_no}}", "outcome": "succeeded"}}
            _write_atomic(cfg_path, json.dumps(fresh))
        print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
        raise SystemExit(0)

    # Local reviewer: compute real diff_sha256 from either local worktree or remote.git.
    vp = Path(m_vp.group(1))
    vp.parent.mkdir(parents=True, exist_ok=True)
    m_local = re.search(r"\\(([0-9a-f]{{40}})\\.\\.([0-9a-f]{{40}})\\)\\s+in\\s+(\\S+)", spec_text)
    m_remote = re.search(r"base\\s+\\S+\\s+\\(([0-9a-f]{{40}})\\)\\s+branch\\s+\\S+\\s+commit\\s+([0-9a-f]{{40}})", spec_text)
    if m_local:
        base, tip, diff_repo = m_local.group(1), m_local.group(2), Path(m_local.group(3))
    elif m_remote:
        base, tip, diff_repo = m_remote.group(1), m_remote.group(2), Path(cfg["remote_git"])
    else:
        print(f"unparsed review target in spec: {{spec_text}}", file=sys.stderr)
        raise SystemExit(2)
    diff_sha, _, diff_err = accept.compute_diff_sha256(diff_repo, base, tip)
    if diff_err or not diff_sha:
        print(f"diff_sha256 failed: {{diff_err}}", file=sys.stderr)
        raise SystemExit(2)
    with _state_lock():
        fresh = _load_cfg()
        rev_idx = int(fresh.get("review_count", 0))
        fresh["review_count"] = rev_idx + 1
        decision = fresh["decisions"][rev_idx]
        vp.write_text(
            json.dumps({{"repo": fresh["repo"], "base": base, "tip": tip, "diff_sha256": diff_sha, "verdict": decision}}),
            encoding="utf-8",
        )
        wt = Path(fresh["review_wt"])
        if not (wt / ".git").exists():
            staged = wt.with_name(f"{{wt.name}}.{{os.getpid()}}.tmp")
            subprocess.run(["git", "clone", "-q", fresh["repo_path"], str(staged)], env=env, check=True)
            staged.rename(wt)
        did = f"ctx_local_rev_{{rev_idx + 1}}"
        fresh.setdefault("inbox", {{}})[did] = {{"taskId": f"task_local_rev_{{rev_idx + 1}}", "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp)}}
        _write_atomic(cfg_path, json.dumps(fresh))
    print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": did, "runId": "run_local_1", "state": "succeeded"}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    with _state_lock():
        fresh = _load_cfg()
    msgs = [{{"type": "worker_done", "payload": json.dumps(payload)}} for payload in fresh.get("inbox", {{}}).values()]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

if args[:2] in (["orchestration", "worker-release"], ["orchestration", "worker-stop"]):
    print("ok")
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


class ReworkLocalPublishTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    """Verify local round-1 tips are published to origin before non-local rework dispatch."""

    def _git_env(self) -> dict[str, str]:
        return git_identity_env(self.home_dir, isolate_config=True)

    def _remote_ref(self, ref: str) -> str | None:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.remote_git), "rev-parse", "--verify", "-q", ref],
            env=self._git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else None

    def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _setup_stack(
        self,
        *,
        round1_placement: str = "local",
        round2_placement: str = "agy_cloud",
        kill_mode: str = "",
    ) -> dict[str, str]:
        """Configure synthetic lanes/routing, bare origin, git logger, workro hook, and remote dispatch wrapper."""
        self.remote_git = self.tmp / "remote.git"
        env = self._git_env()
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote_git)], env=env, check=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "push", "-q", self.remote_git.as_uri(), "HEAD:refs/heads/main"],
            env=env,
            check=True,
        )
        subprocess.run(["git", "-C", str(self.remote_git), "symbolic-ref", "HEAD", "refs/heads/main"], env=env, check=True)

        self.git_push_log = self.tmp / "git-pushes.jsonl"
        self.workro_dispatch_log = self.tmp / "workro-dispatches.jsonl"
        self.remote_pre_dispatch_log = self.tmp / "remote-pre-dispatch.jsonl"
        self.kill_marker = self.tmp / "kill-fired.json"
        self.worktree_root = self.tmp / "local-wts"
        self.worktree_root.mkdir()

        # Wrapper around real git to record every driver push (args + force-flag check).
        self.git_wrapper = self.stub_bin / "git-wrap"
        _write_exec(
            self.git_wrapper,
            f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
proc = subprocess.run(["git", *args])
if "push" in args:
    with Path({str(self.git_push_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"args": args, "returncode": proc.returncode}}) + "\\n")
raise SystemExit(proc.returncode)
''',
        )

        # Wrapper around FAKE_AGY_DISPATCH that snapshots origin's round-1 branch before returning,
        # and creates a real child commit on origin from the requested --base commit.
        remote_work_root = self.tmp / "remote-sim"
        remote_work_root.mkdir()
        dispatch_wrapper = self.tmp / "remote-rework-dispatch.sh"
        _write_exec(
            dispatch_wrapper,
            f'''#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
remote_git = Path({str(self.remote_git)!r})
git_env = {{
    "PATH": os.environ.get("PATH", ""),
    "HOME": {str(self.home_dir)!r},
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "workro-test",
    "GIT_AUTHOR_EMAIL": "workro-test.invalid",
    "GIT_COMMITTER_NAME": "workro-test",
    "GIT_COMMITTER_EMAIL": "workro-test.invalid",
}}
if args and args[0] != "wait":
    task = args[args.index("--task") + 1]
    base = args[args.index("--base") + 1]
    branch = f"workro/{{task}}"
    r1 = subprocess.run(
        ["git", "--git-dir", str(remote_git), "rev-parse", "--verify", "-q", "refs/heads/workro/r-impl"],
        env=git_env, capture_output=True, text=True, check=False,
    )
    r1_sha = r1.stdout.strip() if r1.returncode == 0 else None
    with Path({str(self.remote_pre_dispatch_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"task": task, "base": base, "origin_round1": r1_sha}}) + "\\n")
    work = Path({str(remote_work_root)!r}) / task
    subprocess.run(["git", "clone", "-q", remote_git.as_uri(), str(work)], env=git_env, check=True)
    subprocess.run(["git", "-C", str(work), "fetch", "-q", remote_git.as_uri(), base], env=git_env, check=True)
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch, base], env=git_env, check=True)
    (work / "note.txt").write_text(f"remote commit on {{branch}}\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "note.txt"], env=git_env, check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"remote {{branch}}"], env=git_env, check=True)
    tip = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=git_env, text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", remote_git.as_uri(), f"HEAD:refs/heads/{{branch}}"], env=git_env, check=True)
    Path({str(remote_work_root)!r}, f"{{task}}.tip").write_text(tip, encoding="utf-8")
    os.environ["FAKE_BRANCH"] = branch
    os.environ["FAKE_WAIT_COMMIT"] = tip
else:
    task = args[args.index("--task") + 1]
    tip = Path({str(remote_work_root)!r}, f"{{task}}.tip").read_text(encoding="utf-8").strip()
    os.environ["FAKE_BRANCH"] = f"workro/{{task}}"
    os.environ["FAKE_WAIT_COMMIT"] = tip
os.execv({str(FAKE_AGY_DISPATCH)!r}, [{str(FAKE_AGY_DISPATCH)!r}, *args])
''',
        )

        # Build ratings and lanes:
        # - Local reviewer: anthropic (claude-fable-5-2) on local (distinct from xai, openai, google; no implement rating).
        # - When round1_placement == "local":
        #     round-1 writer is xai (grok-4.7, tier S bounded_fix fast lane) on local, which wins round 1 for a small fix.
        #     round-2 writer is openai (codex) on agy_cloud/local OR google (agy) on remote-a.
        # - When round1_placement == "agy_cloud":
        #     round-1 writer is openai (codex) on agy_cloud, round-2 writer is google (agy) on remote-a.
        ratings = [
            {
                "id": "rev-claude",
                "source": f"catalog/model-info.json#{CLAUDE}/high",
                "task_type": "review",
                "agent": "claude",
                "family": "anthropic",
                "group": "anthropic",
                "model": CLAUDE,
                "effort": "high",
                "priority": 0,
            },
        ]
        groups = {"anthropic": ["anthropic"]}
        group_members = {"anthropic": ["acct-d1"]}

        def _lane(lane_id: str, agent: str, account_lane: str, placement: str, priority: int) -> dict:
            is_local = placement == "local"
            return {
                "id": lane_id,
                "agent": agent,
                "account_lane": account_lane,
                "placement": placement,
                "priority": priority,
                "key": "direct",
                "status": "live",
                "entry": "orca orchestration worker-start" if is_local else "scripts/cloud/agy-dispatch.sh",
                "submit_point": "orca_worker_start_invoked" if is_local else "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe",
                "source": "plan §7",
            }

        lane_entries = [
            _lane("local-claude-audit", "claude", "claude", "local", 1),
        ]

        if round1_placement == "local":
            ratings.append(
                {
                    "id": "impl-grok",
                    "source": f"catalog/model-info.json#{GROK}/high",
                    "task_type": "implement",
                    "agent": "grok",
                    "family": "xai",
                    "group": "xai",
                    "model": GROK,
                    "effort": "high",
                    "priority": 0,
                }
            )
            groups["xai"] = ["xai"]
            group_members["xai"] = ["acct-b1"]
            lane_entries.append(_lane("local-grok-writer", "grok", "grok", "local", 0))
        else:
            ratings.append(
                {
                    "id": "impl-codex",
                    "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                    "task_type": "implement",
                    "agent": "codex",
                    "family": "openai",
                    "group": "openai",
                    "model": "gpt-6.2-astra",
                    "effort": "xhigh",
                    "priority": 0,
                }
            )
            groups["openai"] = ["openai"]
            group_members["openai"] = ["acct-a1"]
            lane_entries.append(_lane("round1-agy-cloud", "codex", "codex", round1_placement, 0))

        if round2_placement == "remote-a":
            ratings.append(
                {
                    "id": "impl-google",
                    "source": f"catalog/model-info.json#{GEMINI}/high",
                    "task_type": "implement",
                    "agent": "agy",
                    "family": "google",
                    "group": "Gemini Models",
                    "model": GEMINI,
                    "effort": "high",
                    "priority": 2,
                }
            )
            groups["Gemini Models"] = ["google"]
            group_members["Gemini Models"] = ["acct-g1"]
            lane_entries.append(_lane("remote-a-google", "agy", "agy", "remote-a", 2))
        else:
            ratings.append(
                {
                    "id": "impl-codex",
                    "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                    "task_type": "implement",
                    "agent": "codex",
                    "family": "openai",
                    "group": "openai",
                    "model": "gpt-6.2-astra",
                    "effort": "xhigh",
                    "priority": 2,
                }
            )
            groups["openai"] = ["openai"]
            group_members["openai"] = ["acct-a1"]
            lane_entries.append(_lane(f"round2-{round2_placement}", "codex", "codex", round2_placement, 2))

        cap_body = FAKE_CAPACITY_SCRIPT + (
            "printf 'grok     acct-b1   7 days 85%%                 可用     -                 实测/grok\\n'\n"
            "printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n"
        )

        self._install_operator(
            routing={"ratings": ratings, "groups": groups, "group_members": group_members},
            lanes={
                "stages": [
                    {"name": "build", "placement_constraint": "any"},
                    {"name": "review", "placement_constraint": "any"},
                ],
                "lanes": lane_entries,
            },
            push_url=self.remote_git.as_uri(),
            dispatch_script=dispatch_wrapper,
            wait_timeout_s=60,
            pr_url=f"https://github.com/{REPO_KEY}/pull/201",
            cap_body=cap_body,
            orca_doc={
                "proj_id": PROJ_ID,
                "repo": REPO_KEY,
                "repo_path": str(self.repo_dir),
                "remote_git": str(self.remote_git),
                "home_dir": str(self.home_dir),
                "worktree_root": str(self.worktree_root),
                "review_wt": str(self.review_wt),
                "decisions": [BLOCK_FINDING, "approve"],
            },
        )
        # Replace stub_bin/orca with our local-writer-aware stub and wire git_cmd to git-wrap.
        _write_exec(
            self.stub_bin / "orca",
            LOCAL_ORCA_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
            ),
        )
        le_path = self.cfg_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["entries"]["git_cmd"] = str(self.git_wrapper)
        le_doc["agents"] = {"agy": "antigravity", "claude": "claude", "codex": "codex", "grok": "grok"}
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")

        # Install sibling bin/workro wrapper to log dispatch invocations and fire deterministic SIGKILLs.
        _write_exec(
            self.driver.with_name("workro"),
            f'''#!{sys.executable}
import json, os, signal, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
state_dir = args[1] if len(args) > 1 and args[0] == "--state-dir" else ""
cmd = args[2] if len(args) > 2 else ""
node = args[3] if len(args) > 3 else ""
kill_mode = {kill_mode!r}
kill_marker = Path({str(self.kill_marker)!r})
remote_git = Path({str(self.remote_git)!r})
git_push_log = Path({str(self.git_push_log)!r})


def _origin_round1():
    proc = subprocess.run(
        ["git", "--git-dir", str(remote_git), "rev-parse", "--verify", "-q", "refs/heads/workro/r-impl"],
        capture_output=True, text=True, check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _has_rework_reject():
    lp = Path(state_dir, "ledger.jsonl")
    if not lp.is_file():
        return False
    for line in lp.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("node") == "r-impl" and ev.get("type") == "reject" and ev.get("reason") == "review_rework":
            return True
    return False


if kill_mode == "after_reject" and not kill_marker.exists() and cmd == "next" and os.environ.get("WORKRO_NEXT_NODE") == "r-impl" and _has_rework_reject():
    kill_marker.write_text(json.dumps({{"mode": "after_reject", "origin_round1": _origin_round1()}}), encoding="utf-8")
    os.kill(os.getppid(), signal.SIGKILL)
    raise SystemExit(137)

if kill_mode == "after_publish" and not kill_marker.exists() and cmd == "dispatch" and node == "r-impl" and "--branch" in args:
    kill_marker.write_text(json.dumps({{"mode": "after_publish", "origin_round1": _origin_round1()}}), encoding="utf-8")
    os.kill(os.getppid(), signal.SIGKILL)
    raise SystemExit(137)

if cmd == "dispatch" and node == "r-impl":
    push_count = len(git_push_log.read_text(encoding="utf-8").splitlines()) if git_push_log.exists() else 0
    with Path({str(self.workro_dispatch_log)!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"args": args[2:], "origin_round1": _origin_round1(), "push_count": push_count}}) + "\\n")

proc = subprocess.run([sys.executable, "-B", "-m", "workro", *args])
raise SystemExit(proc.returncode)
''',
        )
        return {"FAKE_DISPATCH_MODE": "ok", "FAKE_WAIT_RC": "0", "FAKE_TERMINAL": "term_00000000-0000-4000-8000-000000000091"}

    def _round1_local_tip(self) -> str:
        return json.loads(self.orca_state.read_text(encoding="utf-8"))["local_tips"]["1"]

    def _assert_no_force_push(self, pushes: list[dict]) -> None:
        for entry in pushes:
            args = entry["args"]
            self.assertNotIn("-f", args, entry)
            self.assertNotIn("--force", args, entry)
            self.assertFalse(any(tok.startswith("--force-with-lease") for tok in args), entry)
            for tok in args:
                if ":refs/heads/" in tok:
                    self.assertFalse(tok.startswith("+"), entry)

    def _run_driver_small(self, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return self._run_real_driver("r", extra_env, ("--est-lines", "10"))

    def test_t1_local_round1_published_before_nonlocal_rework_dispatch(self) -> None:
        for placement in ("agy_cloud", "remote-a"):
            with self.subTest(placement=placement):
                if placement != "agy_cloud":
                    self.tearDown()
                    self.setUp()
                extra_env = self._setup_stack(round1_placement="local", round2_placement=placement)
                proc = self._run_driver_small(extra_env)
                self.assertEqual(proc.returncode, 0, proc.stderr)

                round1_tip = self._round1_local_tip()
                pre_dispatches = self._read_jsonl(self.remote_pre_dispatch_log)
                self.assertEqual(len(pre_dispatches), 1, pre_dispatches)
                self.assertEqual(pre_dispatches[0]["task"], "r-impl-attempt-2")
                self.assertEqual(pre_dispatches[0]["base"], round1_tip)
                self.assertEqual(pre_dispatches[0]["origin_round1"], round1_tip)

                events = ledger.Ledger(str(self.state_dir)).read_events()
                submits = [ev for ev in events if ev.get("node") == "r-impl" and ev.get("type") == "submit"]
                self.assertEqual(len(submits), 2, submits)
                self.assertEqual(submits[1]["attempt"], 2)
                self.assertEqual(submits[1]["placement"], placement)
                self.assertEqual(self._remote_ref("refs/heads/workro/r-impl"), round1_tip)

    def test_t2_resume_after_kill_publishes_without_force_and_dispatches_once(self) -> None:
        for kill_mode in ("after_reject", "after_publish"):
            with self.subTest(kill_mode=kill_mode):
                if kill_mode != "after_reject":
                    self.tearDown()
                    self.setUp()
                extra_env = self._setup_stack(round1_placement="local", round2_placement="agy_cloud", kill_mode=kill_mode)

                killed = self._run_driver_small(extra_env)
                self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
                self.assertTrue(self.kill_marker.exists(), f"kill hook {kill_mode} did not trigger")
                round1_tip = self._round1_local_tip()
                kill_info = json.loads(self.kill_marker.read_text(encoding="utf-8"))
                if kill_mode == "after_reject":
                    self.assertIsNone(kill_info["origin_round1"])
                else:
                    self.assertEqual(kill_info["origin_round1"], round1_tip)
                self.assertEqual(self._read_jsonl(self.remote_pre_dispatch_log), [])

                resumed = self._run_driver_small(extra_env)
                self.assertEqual(resumed.returncode, 0, resumed.stderr)

                pushes = self._read_jsonl(self.git_push_log)
                expected_pushes = 1 if kill_mode == "after_reject" else 2
                self.assertEqual(len(pushes), expected_pushes, pushes)
                self.assertTrue(all(entry["returncode"] == 0 for entry in pushes), pushes)
                self._assert_no_force_push(pushes)

                pre_dispatches = self._read_jsonl(self.remote_pre_dispatch_log)
                self.assertEqual(len(pre_dispatches), 1, pre_dispatches)
                self.assertEqual(pre_dispatches[0]["origin_round1"], round1_tip)
                self.assertEqual(self._remote_ref("refs/heads/workro/r-impl"), round1_tip)

                events = ledger.Ledger(str(self.state_dir)).read_events()
                round2_submits = [
                    ev for ev in events
                    if ev.get("node") == "r-impl" and ev.get("type") == "submit" and ev.get("attempt") == 2
                ]
                self.assertEqual(len(round2_submits), 1, round2_submits)

    def test_t3_publish_failure_stops_without_round2_dispatch(self) -> None:
        extra_env = self._setup_stack(round1_placement="local", round2_placement="agy_cloud")
        # Seed a conflicting commit on origin's round-1 branch so the non-force publish is refused.
        env = self._git_env()
        conflict_wt = self.tmp / "conflict-wt"
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(conflict_wt)], env=env, check=True)
        subprocess.run(["git", "-C", str(conflict_wt), "checkout", "-q", "-b", "workro/r-impl"], env=env, check=True)
        (conflict_wt / "note.txt").write_text("conflicting upstream commit\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(conflict_wt), "add", "note.txt"], env=env, check=True)
        subprocess.run(["git", "-C", str(conflict_wt), "commit", "-q", "-m", "conflict"], env=env, check=True)
        conflict_sha = subprocess.check_output(["git", "-C", str(conflict_wt), "rev-parse", "HEAD"], env=env, text=True).strip()
        subprocess.run(
            ["git", "-C", str(conflict_wt), "push", "-q", self.remote_git.as_uri(), "HEAD:refs/heads/workro/r-impl"],
            env=env,
            check=True,
        )

        proc = self._run_driver_small(extra_env)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("publish", proc.stderr.lower())
        self.assertIn("push refused", proc.stderr.lower())

        # No round-2 workro dispatch or remote dispatch script call occurred, and origin kept conflict_sha.
        dispatches = self._read_jsonl(self.workro_dispatch_log)
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertNotIn("--branch", dispatches[0]["args"])
        self.assertEqual(self._read_jsonl(self.remote_pre_dispatch_log), [])
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(
            any(ev.get("node") == "r-impl" and ev.get("type") == "submit" and ev.get("attempt") == 2 for ev in events)
        )
        self.assertEqual(self._remote_ref("refs/heads/workro/r-impl"), conflict_sha)

    def test_t4_guard_local_rework_and_remote_round1_publish_nothing(self) -> None:
        with self.subTest(case="rework_routed_to_local"):
            extra_env = self._setup_stack(round1_placement="local", round2_placement="local")
            proc = self._run_driver_small(extra_env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            dispatches = self._read_jsonl(self.workro_dispatch_log)
            self.assertEqual(len(dispatches), 2, dispatches)
            self.assertIsNone(dispatches[1]["origin_round1"])
            self.assertEqual(dispatches[1]["push_count"], 0)
            self.assertIsNone(self._remote_ref("refs/heads/workro/r-impl"))

        with self.subTest(case="remote_round1_writer"):
            self.tearDown()
            self.setUp()
            extra_env = self._setup_stack(round1_placement="agy_cloud", round2_placement="remote-a")
            proc = self._run_driver_small(extra_env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(self._read_jsonl(self.git_push_log), [])
            pre_dispatches = self._read_jsonl(self.remote_pre_dispatch_log)
            self.assertEqual([entry["task"] for entry in pre_dispatches], ["r-impl", "r-impl-attempt-2"])
            self.assertIsNotNone(pre_dispatches[1]["origin_round1"])

    def test_resume_with_read_only_publish_lock_stops_until_writable(self) -> None:
        extra_env = self._setup_stack(kill_mode="after_reject")
        killed = self._run_driver_small(extra_env)
        self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
        round1_tip = self._round1_local_tip()

        locks = list((self.state_dir / "clean-repos").glob("*.lock"))
        self.assertEqual(len(locks), 1, locks)
        lock = locks[0]
        original_mode = stat.S_IMODE(lock.stat().st_mode)
        lock.chmod(0o400)
        try:
            stopped = self._run_driver_small(extra_env)
            self.assertEqual(stopped.returncode, 1, stopped.stderr)
            self.assertIn("workro-run: rework local writer publish failed:", stopped.stderr)
            self.assertNotIn("Traceback", stopped.stderr)
            self.assertEqual(len(self._read_jsonl(self.workro_dispatch_log)), 1)
            self.assertEqual(self._read_jsonl(self.remote_pre_dispatch_log), [])
            self.assertEqual(self._read_jsonl(self.git_push_log), [])
            self.assertIsNone(self._remote_ref("refs/heads/workro/r-impl"))
        finally:
            lock.chmod(original_mode)

        resumed = self._run_driver_small(extra_env)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        pre_dispatches = self._read_jsonl(self.remote_pre_dispatch_log)
        self.assertEqual([entry["task"] for entry in pre_dispatches], ["r-impl-attempt-2"])
        self.assertEqual(pre_dispatches[0]["origin_round1"], round1_tip)
        self.assertEqual(self._remote_ref("refs/heads/workro/r-impl"), round1_tip)
        pushes = self._read_jsonl(self.git_push_log)
        self.assertEqual([entry["returncode"] for entry in pushes], [0])
        self._assert_no_force_push(pushes)


if __name__ == "__main__":
    unittest.main()
