"""Tests for Issue 309: concurrent runs sharing in-flight counts across state dirs."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"
FAKE_AGY_DISPATCH = REPO_ROOT / "tests" / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"

from tests._helpers_cli_run import (  # noqa: E402
    PLAN_SHA,
    SSH_STUB,
    any_stages,
    cloud_local_exec,
    ensure_bare,
    git_identity_env,
    plane_limits,
    policy_docs,
    readings_without_valid,
    write_exec,
    write_json_docs,
)
from workro import cli, dispatch as workro_dispatch, ledger, run_registry  # noqa: E402

REPO_KEY = "org-x/repo-y"
PROJ_ID = "proj_synth_s9_309"


def _isolated_checkout(root: Path, workro_log: Path | None = None) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    driver = bin_dir / "workro-run"
    shutil.copy2(DRIVER, driver)
    if workro_log is None:
        shutil.copy2(REPO_ROOT / "bin" / "workro", bin_dir / "workro")
    else:
        write_exec(
            bin_dir / "workro",
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {str(workro_log)!r}\n"
            f"exec {sys.executable!r} -B -m workro \"$@\"\n",
        )
    (root / "src").symlink_to(SRC_DIR, target_is_directory=True)
    shutil.copytree(REPO_ROOT / "config", root / "config")
    return driver


def _init_git_repo(repo_dir: Path, home_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "note.txt").write_text("base note\n", encoding="utf-8")
    (repo_dir / "other.txt").write_text("base other\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
    env = git_identity_env(home_dir)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()


FAKE_LOCAL_ORCA_TEMPLATE = '''#!{python}
from contextlib import contextmanager
import fcntl, json, os, re, subprocess, sys, time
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

if args[:2] == ["orchestration", "worker-list"]:
    print(json.dumps({{"ok": True, "result": {{"workers": []}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-start"]:
    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")
    if err or parsed is None:
        print(f"error_code={{err or 'invalid_arguments'}}", file=sys.stderr)
        raise SystemExit(1)
    spec_text = Path(parsed["--spec-file"]).read_text(encoding="utf-8")
    m_node = re.search(r"^node_id:\\s*(\\S+)", spec_text, re.M)
    node_id = m_node.group(1) if m_node else "unknown"
    safe_node = re.sub(r"[^A-Za-z0-9_]", "_", node_id)
    did = f"ctx_{{safe_node}}"
    tid = f"task_{{safe_node}}"
    m_vp = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec_text)
    if m_vp:
        vp = Path(m_vp.group(1))
        vp.parent.mkdir(parents=True, exist_ok=True)
        m_wt = re.search(r"in (\\S+) and write 5-key verdict json", spec_text)
        if not m_wt:
            print("missing writer worktree in review spec", file=sys.stderr)
            raise SystemExit(2)
        writer_wt = Path(m_wt.group(1))
        tip = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
        diff_sha, _, diff_err = accept.compute_diff_sha256(writer_wt, cfg["base_sha"], tip)
        if diff_err or not diff_sha:
            print(f"diff compute failed: {{diff_err}}", file=sys.stderr)
            raise SystemExit(2)
        vp.write_text(json.dumps({{
            "repo": cfg["repo"],
            "base": cfg["base_sha"],
            "tip": tip,
            "diff_sha256": diff_sha,
            "verdict": "approve",
        }}), encoding="utf-8")
        wt = Path(cfg["worktrees_dir"]) / f"rev-{{safe_node}}"
        with _state_lock():
            if not (wt / ".git").exists():
                wt.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
            fresh = _load_cfg()
            fresh.setdefault("inbox", {{}})[did] = {{
                "taskId": tid, "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp),
            }}
            _write_atomic(cfg_path, json.dumps(fresh))
        print(orca_probe.format_receipt_line(
            did, task_id=tid, agent=parsed["--agent"], model=parsed["--model"],
            terminal=f"term_{{safe_node}}", workspace=f"{{cfg['proj_id']}}::{{wt}}",
        ))
        raise SystemExit(0)

    # Implement worker: clone repo, edit allowed file, commit.
    m_af = re.search(r"Allowed files:\\s*(\\S+)", spec_text)
    allowed_file = m_af.group(1).rstrip(",") if m_af else "note.txt"
    wt = Path(cfg["worktrees_dir"]) / f"impl-{{safe_node}}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        import shutil
        shutil.rmtree(wt)
    subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
    (wt / allowed_file).write_text(f"change by {{node_id}}\\n", encoding="utf-8")
    git_env = dict(
        os.environ,
        GIT_AUTHOR_NAME="workro-test",
        GIT_AUTHOR_EMAIL="workro-test.invalid",
        GIT_COMMITTER_NAME="workro-test",
        GIT_COMMITTER_EMAIL="workro-test.invalid",
    )
    subprocess.run(["git", "-C", str(wt), "add", allowed_file], env=git_env, check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"impl {{node_id}}"], env=git_env, check=True)
    with _state_lock():
        fresh = _load_cfg()
        fresh.setdefault("inbox", {{}})[did] = {{"taskId": tid, "dispatchId": did, "outcome": "succeeded"}}
        _write_atomic(cfg_path, json.dumps(fresh))
    print(orca_probe.format_receipt_line(
        did, task_id=tid, agent=parsed["--agent"], model=parsed["--model"],
        terminal=f"term_{{safe_node}}", workspace=f"{{cfg['proj_id']}}::{{wt}}",
    ))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    hold_did = cfg.get("hold_did")
    high_impl_did = cfg.get("high_impl_did")
    st = "succeeded"
    if high_impl_did and did == high_impl_did:
        # Hold high-impl until norm-impl has submitted, so norm holds slot 1/2 when high enters 2-seat review.
        norm_ledger = Path(cfg["norm_ledger"])
        norm_submitted = False
        if norm_ledger.is_file():
            for line in norm_ledger.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("node") == "norm-impl" and ev.get("type") == "submit" and ev.get("status") == "submitted":
                    norm_submitted = True
                    break
        st = "succeeded" if norm_submitted else "running"
    elif (hold_did and did == hold_did) or did.endswith("_blind_primary"):
        high_ledger = Path(cfg["high_ledger"])
        workro_log = Path(cfg["workro_log"])
        mark_path = Path(cfg["poll_dir"]) / "secondary_seen.json"
        primary_submitted = False
        secondary_failed = False
        if high_ledger.is_file():
            for line in high_ledger.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                node = ev.get("node", "")
                if node.endswith("-blind_primary") and ev.get("type") == "submit" and ev.get("status") == "submitted":
                    primary_submitted = True
                if node.endswith("-blind_secondary") and ev.get("type") in ("receipt", "dispatch_failed"):
                    secondary_failed = True
        sec_attempts = 0
        if workro_log.is_file():
            for line in workro_log.read_text(encoding="utf-8").splitlines():
                if "high-rev-blind_secondary" in line and (" route " in line or " dispatch " in line):
                    sec_attempts += 1
        with _state_lock():
            if not mark_path.exists():
                state = {{"started": time.monotonic()}}
                _write_atomic(mark_path, json.dumps(state))
            else:
                state = json.loads(mark_path.read_text(encoding="utf-8"))
        elapsed = time.monotonic() - state["started"]
        # Release once blind_secondary either failed on base (pool_cap_reached) or waited & retried on fix.
        ready = secondary_failed or (primary_submitted and sec_attempts >= 3) or elapsed >= 25.0
        st = "succeeded" if ready else "running"
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": f"task_{{did}}", "runId": "run_s9_309", "state": st}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    with _state_lock():
        fresh = _load_cfg()
    msgs = [{{"type": "worker_done", "payload": json.dumps(p)}} for p in fresh.get("inbox", {{}}).values()]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-release"]:
    print("released")
    raise SystemExit(0)

if args[:2] == ["terminal", "close"]:
    th = args[args.index("--terminal") + 1] if "--terminal" in args else "term_unknown"
    print(json.dumps({{"ok": True, "result": {{"close": {{"handle": th, "ptyKilled": True}}}}}}))
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


FAKE_GH_TEMPLATE = '''#!{python}
import fcntl, json, subprocess, sys
from pathlib import Path

log = Path({log_file!r})
remote_git = Path({remote_git!r})
args = sys.argv[1:]
body = ""
if "--body-file" in args:
    bf = Path(args[args.index("--body-file") + 1])
    if bf.is_file():
        body = bf.read_text(encoding="utf-8")
with log.with_suffix(".lock").open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    try:
        count = len(log.read_text(encoding="utf-8").splitlines()) if log.is_file() else 0
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"argv": args, "body": body}}) + "\\n")
    finally:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
if args[:2] == ["pr", "view"]:
    repo = args[args.index("--repo") + 1]
    owner, name = repo.split("/")
    branch = args[2]
    tip = subprocess.check_output(
        ["git", "--git-dir", str(remote_git), "rev-parse", "--verify", f"refs/heads/{{branch}}"],
        text=True,
    ).strip()
    number = 101 if "norm" in branch else 102
    print(json.dumps({{
        "number": number,
        "url": f"https://github.com/{{owner}}/{{name}}/pull/{{number}}",
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": tip,
        "baseRefName": "main",
        "isCrossRepository": False,
        "headRepository": {{"name": name}},
        "headRepositoryOwner": {{"login": owner}},
    }}))
    raise SystemExit(0)
branch = args[args.index("--head") + 1] if "--head" in args else ""
number = 101 if "norm" in branch else (102 if "high" in branch else 100 + count)
print(f"https://github.com/org-x/repo-y/pull/{{number}}")
raise SystemExit(0)
'''


def _make_capacity_script(extra_lines: str = "") -> str:
    return (
        "#!/bin/sh\n"
        'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
        "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
        "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
        "printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/local\\n'\n"
        "printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 实测/claude\\n'\n"
        "printf 'grok     acct-b1   7 days 85%%                 可用     -                 实测/grok\\n'\n"
        + extra_lines
    )


def _cli_json(argv: list[str], *, env: dict[str, str]) -> tuple[int, dict]:
    out = io.StringIO()
    err = io.StringIO()
    with patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    raw = out.getvalue().strip()
    doc = json.loads(raw) if raw else {"stderr": err.getvalue()}
    return rc, doc


def _admit_and_claim(
    state_dir: Path,
    *,
    node_id: str,
    repo: str,
    base_sha: str,
    env: dict[str, str],
    allowed_file: str = "note.txt",
) -> Path:
    ho_path = state_dir / f"{node_id}-handover.json"
    ho_path.parent.mkdir(parents=True, exist_ok=True)
    ho_path.write_text(json.dumps({
        "item_ref": node_id,
        "repo": repo,
        "acceptance": ["true"],
        "risk_tier": "normal",
        "handed_at": "2026-12-10T12:00:00Z",
        "kind": "implement",
        "data_level": "normal",
        "source": {"plan_sha256": PLAN_SHA, "approval": f"test:{node_id}"},
        "owned_files": [allowed_file],
        "base_sha": base_sha,
    }), encoding="utf-8")
    rc, doc = _cli_json(["--state-dir", str(state_dir), "intake-handover", str(ho_path)], env=env)
    assert rc == 0, f"intake failed: {doc}"
    rc, doc = _cli_json(["--state-dir", str(state_dir), "plan", node_id], env=env)
    assert rc == 0, f"plan failed: {doc}"
    next_env = dict(env, WORKRO_NEXT_NODE=node_id)
    rc, doc = _cli_json(["--state-dir", str(state_dir), "next"], env=next_env)
    assert rc == 0 and doc.get("node") == node_id, f"next failed: {doc}"
    spec_path = state_dir / f"{node_id}-spec.md"
    spec_path.write_text(f"Goal: update {allowed_file} for {node_id}\n", encoding="utf-8")
    return spec_path


def _setup_cloud_fixture(
    tmp: Path,
    *,
    cloud_cap: int = 2,
    total_cap: int | None = None,
    lanes_list: list[dict] | None = None,
    lane_caps: dict[str, int] | None = None,
    dispatch_script: Path = FAKE_AGY_DISPATCH,
) -> tuple[Path, Path, str, dict[str, str]]:
    home_dir = tmp / "home"
    home_dir.mkdir(mode=0o700, exist_ok=True)
    repo_dir = tmp / "repo"
    base_sha = _init_git_repo(repo_dir, home_dir)
    bare = tmp / "remote.git"
    ensure_bare(bare)
    cfg_dir = tmp / "cfg"
    cfg_dir.mkdir(mode=0o700, exist_ok=True)
    stub_bin = tmp / "bin"
    stub_bin.mkdir(exist_ok=True)
    write_exec(stub_bin / "ssh", SSH_STUB)
    cap_script = tmp / "fake_capacity.sh"
    write_exec(cap_script, _make_capacity_script())

    routing = {
        "ratings": [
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
        ],
        "groups": {"openai": ["openai"]},
        "group_members": {"openai": ["acct-a1"]},
    }
    eff_lanes = lanes_list if lanes_list is not None else [
        {
            "id": "agy-cloud-codex",
            "agent": "codex",
            "account_lane": "codex",
            "placement": "agy_cloud",
            "priority": 0,
            "key": "direct",
            "status": "live",
            "entry": "scripts/cloud/agy-dispatch.sh",
            "submit_point": "remote_dispatch_invoked",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture probe",
            "source": "plan §7",
        }
    ]
    limits = plane_limits(local_workers=[2, 2], plane={"cloud": cloud_cap, "remote": 2, "vm": 2, "local": 2})
    if total_cap is not None:
        limits["max_inflight_dispatches"] = total_cap
    if lane_caps is not None:
        limits["max_inflight_dispatches_by_lane"] = lane_caps
    legacy, repo_pol = policy_docs(REPO_KEY)
    write_json_docs(cfg_dir, {
        "routing.json": routing,
        "lanes.json": {"stages": any_stages(), "lanes": eff_lanes},
        "limits.json": limits,
        "readings-map.json": readings_without_valid(),
        "local-exec.json": cloud_local_exec(REPO_KEY, repo_dir, bare.as_uri(), PROJ_ID, dispatch_script, 60),
        "legacy-policy.json": legacy,
        "config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
        "repo-policy.json": repo_pol,
    })
    env = {
        "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home_dir),
        "TMPDIR": str(tmp),
        "WORKRO_CONFIG_DIR": str(cfg_dir),
        "WORKRO_CAPACITY_SCRIPT": str(cap_script),
        "FAKE_DISPATCH_MODE": "ok",
        "FAKE_BRANCH": "workro/synth-branch",
        "FAKE_WAIT_RC": "0",
        "FAKE_WAIT_COMMIT": base_sha,
        "FAKE_TERMINAL": "term_00000000-0000-4000-8000-0000000000a1",
        "FAKE_LOG": str(tmp / "fake_dispatch.log"),
    }
    return cfg_dir, repo_dir, base_sha, env


class SharedInflightAcceptanceTests(unittest.TestCase):
    def test_a1_concurrent_normal_and_high_risk_local_runs_open_prs(self) -> None:
        """A1: normal-risk + high-risk two-seat local runs under cap=2 both finish with PRs."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-a1-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home_dir = tmp / "home"
        home_dir.mkdir(mode=0o700)
        scratch_tmp = tmp / "tmpdir"
        scratch_tmp.mkdir(mode=0o700)
        repo_dir = tmp / "repo"
        base_sha = _init_git_repo(repo_dir, home_dir)
        bare = tmp / "remote.git"
        ensure_bare(bare)

        cfg_dir = tmp / "cfg"
        cfg_dir.mkdir(mode=0o700)
        state_norm = tmp / "state-norm"
        state_high = tmp / "state-high"
        poll_dir = tmp / "polls"
        poll_dir.mkdir()
        worktrees_dir = tmp / "worktrees"
        worktrees_dir.mkdir()
        workro_log = tmp / "workro.log"
        driver = _isolated_checkout(tmp, workro_log=workro_log)
        stub_bin = tmp / "bin"

        orca_state = tmp / "orca-state.json"
        orca_log = tmp / "orca.log"
        gh_log = tmp / "gh.log"
        cap_script = tmp / "fake_capacity.sh"
        write_exec(cap_script, _make_capacity_script())

        routing = {
            "ratings": [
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
                },
                {
                    "id": "rev-claude",
                    "source": "catalog/model-info.json#claude-fable-5-2/high",
                    "task_type": "review",
                    "agent": "claude",
                    "family": "anthropic",
                    "group": "anthropic",
                    "model": "claude-fable-5-2",
                    "effort": "high",
                    "priority": 0,
                },
                {
                    "id": "rev-grok",
                    "source": "catalog/model-info.json#grok-4.7/high",
                    "task_type": "review",
                    "agent": "grok",
                    "family": "xai",
                    "group": "xai",
                    "model": "grok-4.7",
                    "effort": "high",
                    "priority": 1,
                },
            ],
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"], "xai": ["xai"]},
            "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"], "xai": ["acct-b1"]},
        }
        lanes = {
            "stages": any_stages(),
            "lanes": [
                {
                    "id": "local_orca_worker",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "local",
                    "priority": 0,
                    "key": "direct",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
                {
                    "id": "local_audit",
                    "agent": "claude",
                    "account_lane": "claude",
                    "placement": "local",
                    "priority": 1,
                    "key": "direct",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
                {
                    "id": "grok-audit",
                    "agent": "grok",
                    "account_lane": "grok",
                    "placement": "local",
                    "priority": 2,
                    "key": "direct",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                },
            ],
        }
        legacy, repo_pol = policy_docs(REPO_KEY)
        write_json_docs(cfg_dir, {
            "routing.json": routing,
            "lanes.json": lanes,
            "limits.json": plane_limits(local_workers=[2, 2], plane={"cloud": 2, "remote": 2, "vm": 2, "local": 2}),
            "readings-map.json": readings_without_valid(),
            "local-exec.json": {
                "repos": {REPO_KEY: str(repo_dir)},
                "repo_push_urls": {REPO_KEY: bare.as_uri()},
                "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
                "worktree_selectors": {REPO_KEY: "new-top-level"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            },
            "legacy-policy.json": legacy,
            "config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
            "repo-policy.json": repo_pol,
        })
        orca_state.write_text(json.dumps({
            "proj_id": PROJ_ID,
            "repo": REPO_KEY,
            "repo_path": str(repo_dir),
            "base_sha": base_sha,
            "poll_dir": str(poll_dir),
            "worktrees_dir": str(worktrees_dir),
            "hold_did": "ctx_norm_impl",
            "high_impl_did": "ctx_high_impl",
            "norm_ledger": str(state_norm / "ledger.jsonl"),
            "high_ledger": str(state_high / "ledger.jsonl"),
            "workro_log": str(workro_log),
        }), encoding="utf-8")
        write_exec(stub_bin / "orca", FAKE_LOCAL_ORCA_TEMPLATE.format(
            python=sys.executable, src_dir=str(SRC_DIR), state_file=str(orca_state), log_file=str(orca_log),
        ))
        write_exec(stub_bin / "gh", FAKE_GH_TEMPLATE.format(
            python=sys.executable, log_file=str(gh_log), remote_git=str(bare),
        ))
        write_exec(stub_bin / "ssh", SSH_STUB)

        task_norm = tmp / "task-norm.txt"
        task_norm.write_text("Update note.txt for normal-risk run.\n", encoding="utf-8")
        task_high = tmp / "task-high.txt"
        task_high.write_text("Update other.txt for high-risk run.\n", encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env.update({
            "PATH": f"{stub_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}",
            "HOME": str(home_dir),
            "TMPDIR": str(scratch_tmp),
            "WORKRO_CONFIG_DIR": str(cfg_dir),
            "WORKRO_CAPACITY_SCRIPT": str(cap_script),
            "PYTHONPATH": str(SRC_DIR),
            "ORCA_AGENT_SESSION_ID": "synthetic-s9-session",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-s9-token",
        })

        def _cmd(run_id: str, risk: str, task_file: Path, allowed_file: str, state_dir: Path) -> list[str]:
            return [
                str(driver),
                "--task-file", str(task_file),
                "--repo", REPO_KEY,
                "--allowed-file", allowed_file,
                "--verify", "true",
                "--data-level", "normal",
                "--risk", risk,
                "--title", f"feat: {run_id}",
                "--state-dir", str(state_dir),
                "--run-id", run_id,
                "--poll-interval", "0.02",
                "--timeout", "45",
            ]

        p_norm = subprocess.Popen(
            _cmd("norm", "normal", task_norm, "note.txt", state_norm),
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        p_high = subprocess.Popen(
            _cmd("high", "high", task_high, "other.txt", state_high),
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            norm_out, norm_err = p_norm.communicate(timeout=120)
            high_out, high_err = p_high.communicate(timeout=120)
        finally:
            for proc in (p_norm, p_high):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

        self.assertEqual(p_high.returncode, 0, f"high-risk run failed: {high_err}")
        self.assertEqual(p_norm.returncode, 0, f"normal-risk run failed: {norm_err}")

        norm_events = ledger.Ledger(str(state_norm)).read_events()
        high_events = ledger.Ledger(str(state_high)).read_events()
        self.assertTrue(any(ev.get("type") == "pr_opened" and ev.get("status") == "opened" for ev in norm_events))
        self.assertTrue(any(ev.get("type") == "pr_opened" and ev.get("status") == "opened" for ev in high_events))
        self.assertFalse(any(ev.get("reason") == "pool_cap_reached" for ev in high_events))

        sec_attempts = [
            line for line in workro_log.read_text(encoding="utf-8").splitlines()
            if "high-rev-blind_secondary" in line and (" route " in line or " dispatch " in line)
        ]
        self.assertGreaterEqual(len(sec_attempts), 3, "blind_secondary must hit shared cap and retry")

        gh_calls = [json.loads(line)["argv"] for line in gh_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        titles = [argv[argv.index("--title") + 1] for argv in gh_calls if argv[:2] == ["pr", "create"]]
        self.assertCountEqual(titles, ["feat: norm", "feat: high"])

    def test_a2_two_runs_same_plane_cap_never_exceeded(self) -> None:
        """A2: two runs sharing cloud plane cap=2 cannot exceed cap sequentially or concurrently."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-a2-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg_dir, _, base_sha, env = _setup_cloud_fixture(tmp, cloud_cap=2)
        state_1 = tmp / "state-1"
        state_2 = tmp / "state-2"

        # Admit and route two nodes per run before filling the cap.
        s1_a = _admit_and_claim(state_1, node_id="r1-a", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="note.txt")
        s2_a = _admit_and_claim(state_2, node_id="r2-a", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="other.txt")
        rc, doc = _cli_json(["--state-dir", str(state_1), "route", "r1-a"], env=env)
        self.assertEqual(rc, 0, doc)
        rc, doc = _cli_json(["--state-dir", str(state_2), "route", "r2-a"], env=env)
        self.assertEqual(rc, 0, doc)

        # Run 1 dispatches r1-a (combined cloud = 1), Run 2 dispatches r2-a (combined cloud = 2 == cap).
        rc1, d1 = _cli_json(
            ["--state-dir", str(state_1), "dispatch", "r1-a", "--spec-file", str(s1_a)],
            env=dict(env, FAKE_BRANCH="workro/r1-a", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000b1"),
        )
        self.assertEqual(rc1, 0, d1)
        self.assertTrue(d1.get("dispatched"))

        rc2, d2 = _cli_json(
            ["--state-dir", str(state_2), "dispatch", "r2-a", "--spec-file", str(s2_a)],
            env=dict(env, FAKE_BRANCH="workro/r2-a", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000b2"),
        )
        self.assertEqual(rc2, 0, d2)
        self.assertTrue(d2.get("dispatched"))

        # Negative check: single-ledger view in state_2 alone sees only 1 < 2.
        s2_events = ledger.Ledger(str(state_2)).read_events()
        self.assertEqual(workro_dispatch.count_inflight_dispatches(s2_events, placement="agy_cloud"), 1)
        self.assertFalse(workro_dispatch._inflight_cap_exceeded(s2_events, "agy_cloud", 10, {"cloud": 2}, shared=False))

        # Next route/dispatch from either run must be refused at combined cap=2.
        s1_b = _admit_and_claim(state_1, node_id="r1-b", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="other.txt")
        s2_b = _admit_and_claim(state_2, node_id="r2-b", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="note.txt")
        rc_rt, rt_doc = _cli_json(["--state-dir", str(state_2), "route", "r2-b"], env=env)
        self.assertNotEqual(rc_rt, 0)
        self.assertTrue(
            any(item.get("reason") == "plane_inflight_cap" for item in (rt_doc.get("excluded") or ())),
            rt_doc,
        )

        # Even if both nodes already had valid routes, dispatch from either run is refused workro_inflight_cap.
        for sd, nid, sp in ((state_1, "r1-b", s1_b), (state_2, "r2-b", s2_b)):
            led = ledger.Ledger(str(sd))
            claim_ev = next(ev for ev in reversed(led.read_events()) if ev.get("type") == "claim" and ev.get("node") == nid)
            led.append({
                "type": "route", "node": nid, "attempt": claim_ev["attempt"], "fence": claim_ev["fence"],
                "timestamp": 1700000000.0,
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "single_legal_candidate": True, "reason": "routed",
            })
            rc_ref, ref_doc = _cli_json(
                ["--state-dir", str(sd), "dispatch", nid, "--spec-file", str(sp)],
                env=dict(env, FAKE_BRANCH=f"workro/{nid}", FAKE_TERMINAL=f"term_00000000-0000-4000-8000-0000000000c{nid[-1]}"),
            )
            self.assertNotEqual(rc_ref, 0)
            self.assertEqual(ref_doc.get("reason"), "workro_inflight_cap")

        # Settle r2-a so combined cloud drops to 1; race r1-b and r2-b concurrently across both state dirs.
        ledger.Ledger(str(state_2)).append({
            "type": "receipt", "node": "r2-a", "attempt": 1, "fence": 1, "timestamp": 1700000010.0,
            "state": "completed", "status": "completed", "exit_code": 0,
            "sample_ref": "term_00000000-0000-4000-8000-0000000000b2", "placement": "agy_cloud",
        })
        # Use a per-task dispatch wrapper so concurrent threads never share mutable env vars.
        race_wrapper = tmp / "race_dispatch.sh"
        write_exec(
            race_wrapper,
            "#!/bin/sh\n"
            "set -eu\n"
            'case "$*" in\n'
            '  *r1-b*) export FAKE_BRANCH=workro/r1-b FAKE_TERMINAL=term_00000000-0000-4000-8000-0000000000d1 ;;\n'
            '  *r2-b*) export FAKE_BRANCH=workro/r2-b FAKE_TERMINAL=term_00000000-0000-4000-8000-0000000000d2 ;;\n'
            'esac\n'
            f'exec {str(FAKE_AGY_DISPATCH)!r} "$@"\n',
        )
        le_path = cfg_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["remote_dispatch"]["script"] = str(race_wrapper)
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")

        barrier = threading.Barrier(2)
        results: list[tuple[int, dict]] = []
        results_lock = threading.Lock()

        def _race_dispatch(sd: Path, nid: str, sp: Path) -> None:
            led = ledger.Ledger(str(sd))
            barrier.wait(timeout=10.0)
            res = workro_dispatch.dispatch_node(
                ledger=led,
                node_id=nid,
                spec_file=str(sp),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
            with results_lock:
                results.append(res)

        with patch.dict(os.environ, env, clear=False):
            t1 = threading.Thread(target=_race_dispatch, args=(state_1, "r1-b", s1_b))
            t2 = threading.Thread(target=_race_dispatch, args=(state_2, "r2-b", s2_b))
            t1.start()
            t2.start()
            t1.join(timeout=30.0)
            t2.join(timeout=30.0)

        self.assertEqual(len(results), 2)
        succeeded = [doc for rc_r, doc in results if rc_r == 0 and doc.get("dispatched")]
        refused = [doc for rc_r, doc in results if rc_r != 0]
        self.assertEqual(len(succeeded), 1, results)
        self.assertEqual(len(refused), 1, results)
        self.assertEqual(refused[0].get("reason"), "workro_inflight_cap")

        combined_cloud = (
            workro_dispatch.count_inflight_dispatches(ledger.Ledger(str(state_1)).read_events(), placement="agy_cloud")
            + workro_dispatch.count_inflight_dispatches(ledger.Ledger(str(state_2)).read_events(), placement="agy_cloud")
        )
        self.assertEqual(combined_cloud, 2)
        self.assertTrue((cfg_dir / run_registry.REGISTRY_FILENAME).is_file())

    def test_a3_route_sees_other_run_lane_occupancy(self) -> None:
        """A3: with run one holding lane-cloud-a, run two routes to less occupied lane-cloud-b."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-a3-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        lanes_list = [
            {
                "id": "lane-cloud-a",
                "agent": "codex",
                "account_lane": "codex",
                "placement": "agy_cloud",
                "priority": 0,
                "key": "direct",
                "status": "live",
                "entry": "scripts/cloud/agy-dispatch.sh",
                "submit_point": "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe",
                "source": "plan §7",
            },
            {
                "id": "lane-cloud-b",
                "agent": "codex",
                "account_lane": "codex",
                "placement": "agy_cloud",
                "priority": 0,
                "key": "direct",
                "status": "live",
                "entry": "scripts/cloud/agy-dispatch.sh",
                "submit_point": "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe",
                "source": "plan §7",
            },
        ]
        _, _, base_sha, env = _setup_cloud_fixture(
            tmp,
            cloud_cap=4,
            lanes_list=lanes_list,
            lane_caps={"lane-cloud-a": 2, "lane-cloud-b": 2},
        )
        state_1 = tmp / "state-1"
        state_2 = tmp / "state-2"
        state_3 = tmp / "state-3"

        # Run 1 routes & dispatches: both lanes at 0 -> picks lane-cloud-a.
        s1 = _admit_and_claim(state_1, node_id="r1-task", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc, rt1 = _cli_json(["--state-dir", str(state_1), "route", "r1-task"], env=env)
        self.assertEqual(rc, 0, rt1)
        self.assertEqual(rt1["decision"]["lane_id"], "lane-cloud-a")

        rc, d1 = _cli_json(
            ["--state-dir", str(state_1), "dispatch", "r1-task", "--spec-file", str(s1)],
            env=dict(env, FAKE_BRANCH="workro/r1-task"),
        )
        self.assertEqual(rc, 0, d1)
        self.assertTrue(d1.get("dispatched"))

        # Run 2 has an empty ledger of its own, yet route sees Run 1 holding lane-cloud-a -> picks lane-cloud-b.
        _admit_and_claim(state_2, node_id="r2-task", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc, rt2 = _cli_json(["--state-dir", str(state_2), "route", "r2-task"], env=env)
        self.assertEqual(rc, 0, rt2)
        self.assertEqual(rt2["decision"]["lane_id"], "lane-cloud-b")

        # Once Run 1 completes, lane-cloud-a is free again -> Run 3 routes back to lane-cloud-a.
        ledger.Ledger(str(state_1)).append({
            "type": "receipt", "node": "r1-task", "attempt": 1, "fence": 1, "timestamp": 1700000010.0,
            "state": "completed", "status": "completed", "exit_code": 0,
            "sample_ref": "term_00000000-0000-4000-8000-0000000000a1", "placement": "agy_cloud",
        })
        _admit_and_claim(state_3, node_id="r3-task", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc, rt3 = _cli_json(["--state-dir", str(state_3), "route", "r3-task"], env=env)
        self.assertEqual(rc, 0, rt3)
        self.assertEqual(rt3["decision"]["lane_id"], "lane-cloud-a")

    def test_a4_killed_run_stops_counting_and_slots_reclaimed(self) -> None:
        """A4: killed run process stops counting and its slots and registry entry are reclaimed."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-a4-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg_dir, _, base_sha, env = _setup_cloud_fixture(tmp, cloud_cap=1, total_cap=1)
        state_1 = tmp / "state-1"
        state_2 = tmp / "state-2"

        s1 = _admit_and_claim(state_1, node_id="r1-kill", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc, rt1 = _cli_json(["--state-dir", str(state_1), "route", "r1-kill"], env=env)
        self.assertEqual(rc, 0, rt1)

        # Spawn a real child process that dispatches r1-kill and stays alive until SIGKILLed.
        child_script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
            "from workro import cli, dispatch, ledger\n"
            f"led = ledger.Ledger({str(state_1)!r})\n"
            "code, doc = dispatch.dispatch_node(\n"
            "    ledger=led, node_id='r1-kill',\n"
            f"    spec_file={str(s1)!r},\n"
            "    find_node_context=cli._find_node_context,\n"
            "    handover_record_loader=cli._handover_record,\n"
            ")\n"
            "assert code == 0 and doc.get('dispatched'), doc\n"
            "print('READY', flush=True)\n"
            "sys.stdin.read()\n"
        )
        child_env = {**os.environ, **env, "FAKE_BRANCH": "workro/r1-kill", "PYTHONPATH": str(SRC_DIR)}
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", child_script],
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None
            ready = child.stdout.readline().strip()
            if ready != "READY":
                err_txt = child.stderr.read() if child.stderr else ""
                self.fail(f"expected READY from child, got {ready!r}; stderr={err_txt}")

            # While child is alive, state_1 is live in registry and blocks Run 2.
            live_before = run_registry.list_live_runs(config_dir=cfg_dir)
            norm_s1 = os.path.realpath(str(state_1))
            self.assertIn(norm_s1, live_before)
            self.assertEqual(live_before[norm_s1]["owner_pid"], child.pid)

            s2 = _admit_and_claim(state_2, node_id="r2-after", repo=REPO_KEY, base_sha=base_sha, env=env)
            ledger.Ledger(str(state_2)).append({
                "type": "route", "node": "r2-after", "attempt": 1, "fence": 1, "timestamp": 1700000001.0,
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "single_legal_candidate": True, "reason": "routed",
            })
            rc_blocked, doc_blocked = _cli_json(
                ["--state-dir", str(state_2), "dispatch", "r2-after", "--spec-file", str(s2)],
                env=dict(env, FAKE_BRANCH="workro/r2-after", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000e2"),
            )
            self.assertNotEqual(rc_blocked, 0)
            self.assertEqual(doc_blocked.get("reason"), "workro_inflight_cap")

            # Abrupt SIGKILL (no clean exit, no terminal receipt in state_1).
            child.kill()
            child.wait(timeout=10.0)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10.0)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()

        # Immediately after child dies, state_1 stops counting, is reclaimed, and Run 2 dispatches cleanly.
        rc_ok, doc_ok = _cli_json(
            ["--state-dir", str(state_2), "dispatch", "r2-after", "--spec-file", str(s2)],
            env=dict(env, FAKE_BRANCH="workro/r2-after", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000e2"),
        )
        self.assertEqual(rc_ok, 0, doc_ok)
        self.assertTrue(doc_ok.get("dispatched"))
        live_after = run_registry.list_live_runs(config_dir=cfg_dir)
        self.assertNotIn(os.path.realpath(str(state_1)), live_after)
        self.assertIn(os.path.realpath(str(state_2)), live_after)

        # Deterministic TTL liveness window reclamation (no sleep).
        ttl_state = tmp / "state-ttl"
        ttl_state.mkdir()
        run_registry.register_run(ttl_state, config_dir=cfg_dir, owner_pid=os.getpid(), now=1000.0, ttl_s=60.0)
        self.assertIn(os.path.realpath(str(ttl_state)), run_registry.list_live_runs(config_dir=cfg_dir, now=1059.0))
        self.assertNotIn(os.path.realpath(str(ttl_state)), run_registry.list_live_runs(config_dir=cfg_dir, now=1060.0))

    def test_a5_single_run_outputs_and_ledger_identical_to_base(self) -> None:
        """A5: single run alone produces identical dispatch outputs and ledger rows as base."""
        shared_root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-a5-")))
        self.addCleanup(lambda: shutil.rmtree(shared_root, ignore_errors=True))
        shared_home = shared_root / "home"
        shared_home.mkdir(mode=0o700)
        shared_repo = shared_root / "repo"
        shared_base_sha = _init_git_repo(shared_repo, shared_home)
        shared_bare = shared_root / "remote.git"
        ensure_bare(shared_bare)

        def _run_scenario(label: str, *, simulate_base: bool) -> tuple[list[tuple[int, dict]], list[dict]]:
            run_root = shared_root / label
            cfg_dir = run_root / "cfg"
            cfg_dir.mkdir(parents=True, mode=0o700)
            stub_bin = run_root / "bin"
            stub_bin.mkdir()
            write_exec(stub_bin / "ssh", SSH_STUB)
            cap_script = run_root / "fake_capacity.sh"
            write_exec(cap_script, _make_capacity_script())
            routing = {
                "ratings": [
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
                ],
                "groups": {"openai": ["openai"]},
                "group_members": {"openai": ["acct-a1"]},
            }
            lanes = {
                "stages": any_stages(),
                "lanes": [
                    {
                        "id": "agy-cloud-codex",
                        "agent": "codex",
                        "account_lane": "codex",
                        "placement": "agy_cloud",
                        "priority": 0,
                        "key": "direct",
                        "status": "live",
                        "entry": "scripts/cloud/agy-dispatch.sh",
                        "submit_point": "remote_dispatch_invoked",
                        "reject_codes": [17, "REJECTED_PREFLIGHT"],
                        "probe": "fixture probe",
                        "source": "plan §7",
                    }
                ],
            }
            legacy, repo_pol = policy_docs(REPO_KEY)
            write_json_docs(cfg_dir, {
                "routing.json": routing,
                "lanes.json": lanes,
                "limits.json": plane_limits(local_workers=[2, 2], plane={"cloud": 2, "remote": 2, "vm": 2, "local": 2}),
                "readings-map.json": readings_without_valid(),
                "local-exec.json": cloud_local_exec(REPO_KEY, shared_repo, shared_bare.as_uri(), PROJ_ID, FAKE_AGY_DISPATCH, 60),
                "legacy-policy.json": legacy,
                "config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
                "repo-policy.json": repo_pol,
            })
            env = {
                "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(shared_home),
                "TMPDIR": str(run_root),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "WORKRO_CAPACITY_SCRIPT": str(cap_script),
                "FAKE_DISPATCH_MODE": "ok",
                "FAKE_WAIT_RC": "0",
                "FAKE_WAIT_COMMIT": shared_base_sha,
                "FAKE_LOG": str(run_root / "fake_dispatch.log"),
            }
            sd = run_root / "state-single"
            sp1 = _admit_and_claim(sd, node_id="solo-1", repo=REPO_KEY, base_sha=shared_base_sha, env=env, allowed_file="note.txt")
            sp2 = _admit_and_claim(sd, node_id="solo-2", repo=REPO_KEY, base_sha=shared_base_sha, env=env, allowed_file="other.txt")

            outputs: list[tuple[int, dict]] = []
            with contextlib.ExitStack() as stack:
                if simulate_base:
                    stack.enter_context(patch.object(
                        run_registry,
                        "shared_inflight_totals",
                        side_effect=lambda events, totals_fn, **kw: totals_fn(events),
                    ))
                    stack.enter_context(patch.object(
                        run_registry,
                        "admit_dispatch",
                        side_effect=lambda events, totals_fn, cap_fn, **kw: (not cap_fn(*totals_fn(events)), None),
                    ))
                for nid, sp, term in (
                    ("solo-1", sp1, "term_00000000-0000-4000-8000-0000000000f1"),
                    ("solo-2", sp2, "term_00000000-0000-4000-8000-0000000000f2"),
                ):
                    rc_r, rt_doc = _cli_json(["--state-dir", str(sd), "route", nid], env=env)
                    self.assertEqual(rc_r, 0, rt_doc)
                    led = ledger.Ledger(str(sd))
                    with patch.dict(os.environ, dict(env, FAKE_BRANCH=f"workro/{nid}", FAKE_TERMINAL=term), clear=False):
                        code, payload = workro_dispatch.dispatch_node(
                            ledger=led,
                            node_id=nid,
                            spec_file=str(sp),
                            find_node_context=cli._find_node_context,
                            handover_record_loader=cli._handover_record,
                            now=1700000000.0,
                        )
                    norm_payload = dict(payload)
                    if isinstance(norm_payload.get("spec_file"), str):
                        norm_payload["spec_file"] = norm_payload["spec_file"].replace(str(run_root), "<run_root>")
                    outputs.append((code, norm_payload))

            if not simulate_base:
                self.assertIn(os.path.realpath(str(sd)), run_registry.list_live_runs(config_dir=cfg_dir))

            def _normalize_event(ev: dict) -> dict:
                copy = dict(ev)
                if "timestamp" in copy and copy["timestamp"] != 1700000000.0:
                    copy["timestamp"] = "<ts>"
                if "lease_until" in copy:
                    copy["lease_until"] = "<lease>"
                if "local_load_before" in copy:
                    copy["local_load_before"] = "<load>"
                return copy

            norm_rows = [_normalize_event(ev) for ev in ledger.Ledger(str(sd)).read_events()]
            return outputs, norm_rows

        shared_outputs, shared_rows = _run_scenario("shared", simulate_base=False)
        base_outputs, base_rows = _run_scenario("base", simulate_base=True)

        self.assertEqual([c for c, _ in shared_outputs], [0, 0])
        self.assertEqual(shared_outputs, base_outputs)
        self.assertEqual(shared_rows, base_rows)

    def test_run_registry_corrupt_fails_closed_and_pending_deduplicates(self) -> None:
        """Corrupt run-registry fails closed; pending intent counts until submit lands and never double-counts."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-edge-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg_dir, _, base_sha, env = _setup_cloud_fixture(tmp, cloud_cap=2)
        sd1 = tmp / "state-1"
        sd2 = tmp / "state-2"
        sd1.mkdir()
        sd2.mkdir()

        admitted, pid = run_registry.admit_dispatch(
            [],
            workro_dispatch._inflight_totals,
            lambda t, pl, ln: t >= 2,
            state_dir=sd1,
            placement="agy_cloud",
            lane="agy-cloud-codex",
            node_id="n1",
            attempt=1,
            fence=1,
            config_dir=cfg_dir,
        )
        self.assertTrue(admitted)
        self.assertIsNotNone(pid)

        # Peer sees pending intent as 1 inflight on agy_cloud.
        total, placements, lanes = run_registry.shared_inflight_totals(
            [], workro_dispatch._inflight_totals, state_dir=sd2, config_dir=cfg_dir,
        )
        self.assertEqual((total, placements, lanes), (1, {"agy_cloud": 1}, {"agy-cloud-codex": 1}))

        # Once matching submit lands in sd1/ledger.jsonl before release_pending runs, it is still counted ONCE.
        ledger.Ledger(str(sd1)).append({
            "type": "submit", "node": "n1", "attempt": 1, "fence": 1, "timestamp": 1700000000.0,
            "state": "submitted", "status": "submitted", "placement": "agy_cloud",
            "lane": "agy-cloud-codex", "sample_ref": "term_1",
        })
        total2, placements2, lanes2 = run_registry.shared_inflight_totals(
            [], workro_dispatch._inflight_totals, state_dir=sd2, config_dir=cfg_dir,
        )
        self.assertEqual((total2, placements2, lanes2), (1, {"agy_cloud": 1}, {"agy-cloud-codex": 1}))

        run_registry.release_pending(pid, config_dir=cfg_dir)

        # Corrupt registry fails closed on both route and dispatch.
        (cfg_dir / run_registry.REGISTRY_FILENAME).write_text("{not-json", encoding="utf-8")
        s2 = _admit_and_claim(sd2, node_id="r2-corrupt", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc_r, doc_r = _cli_json(["--state-dir", str(sd2), "route", "r2-corrupt"], env=env)
        self.assertNotEqual(rc_r, 0)
        self.assertEqual(doc_r.get("reason"), "run_registry_unreadable")

        ledger.Ledger(str(sd2)).append({
            "type": "route", "node": "r2-corrupt", "attempt": 1, "fence": 1, "timestamp": 1700000000.0,
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
            "family": "openai", "single_legal_candidate": True, "reason": "routed",
        })
        rc_d, doc_d = _cli_json(["--state-dir", str(sd2), "dispatch", "r2-corrupt", "--spec-file", str(s2)], env=env)
        self.assertNotEqual(rc_d, 0)
        self.assertEqual(doc_d.get("reason"), "run_registry_unreadable")

    def test_g1_pending_reservation_lives_with_dispatcher_pid(self) -> None:
        """G1: pending reservation stays active past 120s while dispatcher PID is alive, drops once dead."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-g1-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))

        started_marker = tmp / "slow_dispatch_started"
        gate_file = tmp / "slow_dispatch_gate"
        slow_script = tmp / "slow_agy_dispatch.sh"
        write_exec(
            slow_script,
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "${1:-}" != "wait" ]; then\n'
            '  case "$*" in\n'
            "    *r1-slow*)\n"
            f'      printf "%s\\n" "$$" > {str(started_marker)!r}\n'
            f'      exec {sys.executable!r} -I -B -c "import os, sys, time\n'
            'gate, ppid = sys.argv[1], os.getppid()\n'
            'while not os.path.exists(gate) and os.getppid() == ppid:\n'
            f'    time.sleep(0.05)" {str(gate_file)!r}\n'
            "      ;;\n"
            "  esac\n"
            "fi\n"
            f'exec {str(FAKE_AGY_DISPATCH)!r} "$@"\n',
        )

        cfg_dir, _, base_sha, env = _setup_cloud_fixture(
            tmp, cloud_cap=1, total_cap=1, dispatch_script=slow_script,
        )
        state_1 = tmp / "state-1"
        state_2 = tmp / "state-2"

        s1 = _admit_and_claim(state_1, node_id="r1-slow", repo=REPO_KEY, base_sha=base_sha, env=env)
        rc_r1, rt1 = _cli_json(["--state-dir", str(state_1), "route", "r1-slow"], env=env)
        self.assertEqual(rc_r1, 0, rt1)

        s2 = _admit_and_claim(state_2, node_id="r2-peer", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="other.txt")
        ledger.Ledger(str(state_2)).append({
            "type": "route", "node": "r2-peer", "attempt": 1, "fence": 1, "timestamp": 1700000001.0,
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
            "family": "openai", "single_legal_candidate": True, "reason": "routed",
        })

        child_script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
            "from workro import cli, dispatch, ledger\n"
            f"led = ledger.Ledger({str(state_1)!r})\n"
            "dispatch.dispatch_node(\n"
            "    ledger=led, node_id='r1-slow',\n"
            f"    spec_file={str(s1)!r},\n"
            "    find_node_context=cli._find_node_context,\n"
            "    handover_record_loader=cli._handover_record,\n"
            ")\n"
        )
        child_env = {**os.environ, **env, "FAKE_BRANCH": "workro/r1-slow", "PYTHONPATH": str(SRC_DIR)}
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", child_script],
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 15.0
            while not started_marker.is_file():
                if child.poll() is not None:
                    out_txt = child.stdout.read() if child.stdout else ""
                    err_txt = child.stderr.read() if child.stderr else ""
                    self.fail(f"slow dispatcher exited early (rc={child.returncode}): stdout={out_txt!r} stderr={err_txt!r}")
                if time.monotonic() >= deadline:
                    self.fail("timed out waiting for slow dispatch script to start")
                time.sleep(0.02)

            # Confirm first dispatcher PID is alive and ledger has write_ahead with no submit.
            # Read ledger.jsonl directly without taking state_1's exclusive lock (held by child).
            self.assertIsNone(child.poll())
            s1_events = run_registry._read_ledger_events_readonly(str(state_1))
            self.assertTrue(
                any(ev.get("type") == "claim" and "write_ahead" in (ev.get("status"), ev.get("state")) for ev in s1_events),
                s1_events,
            )
            self.assertFalse(any(ev.get("type") == "submit" for ev in s1_events), s1_events)

            reg_doc = json.loads((cfg_dir / run_registry.REGISTRY_FILENAME).read_text(encoding="utf-8"))
            self.assertTrue(
                any(entry.get("dispatcher_pid") == child.pid for entry in reg_doc.get("pending", {}).values()),
                reg_doc,
            )

            # Advance clock past the fixed 120s lifetime (150s) while first dispatcher PID is alive.
            real_now = time.time()
            with patch.object(run_registry.time, "time", return_value=real_now + 150.0):
                rc_ref, ref_doc = _cli_json(
                    ["--state-dir", str(state_2), "dispatch", "r2-peer", "--spec-file", str(s2)],
                    env=dict(env, FAKE_BRANCH="workro/r2-peer", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000g1"),
                )
                self.assertNotEqual(rc_ref, 0, ref_doc)
                self.assertEqual(ref_doc.get("reason"), "workro_inflight_cap")
                rc_rt, rt_doc = _cli_json(["--state-dir", str(state_2), "route", "r2-peer"], env=env)
                self.assertNotEqual(rc_rt, 0, rt_doc)
                self.assertTrue(
                    any(item.get("reason") == "plane_inflight_cap" for item in (rt_doc.get("excluded") or ())),
                    rt_doc,
                )

            # Even far past run liveness TTL, reservation still holds while dispatcher PID is alive.
            with patch.object(
                run_registry.time, "time", return_value=real_now + run_registry.DEFAULT_LIVENESS_TTL_S + 600.0
            ):
                rc_far, far_doc = _cli_json(
                    ["--state-dir", str(state_2), "dispatch", "r2-peer", "--spec-file", str(s2)],
                    env=dict(env, FAKE_BRANCH="workro/r2-peer", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000g1"),
                )
                self.assertNotEqual(rc_far, 0, far_doc)
                self.assertEqual(far_doc.get("reason"), "workro_inflight_cap")

            # Kill the first dispatcher process group abruptly without writing submit or releasing pending.
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=10.0)
        finally:
            try:
                gate_file.write_text("done\n", encoding="utf-8")
            except OSError:
                pass
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=10.0)
            for pipe in (child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()

        # No submit exists and dispatcher PID is dead -> second run is admitted immediately (before 120s).
        self.assertFalse(any(ev.get("type") == "submit" for ev in ledger.Ledger(str(state_1)).read_events()))
        rc_ok, ok_doc = _cli_json(
            ["--state-dir", str(state_2), "dispatch", "r2-peer", "--spec-file", str(s2)],
            env=dict(env, FAKE_BRANCH="workro/r2-peer", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000g1"),
        )
        self.assertEqual(rc_ok, 0, ok_doc)
        self.assertTrue(ok_doc.get("dispatched"))
        reg_after = json.loads((cfg_dir / run_registry.REGISTRY_FILENAME).read_text(encoding="utf-8"))
        self.assertFalse(
            any(entry.get("dispatcher_pid") == child.pid for entry in reg_after.get("pending", {}).values()),
            reg_after,
        )

    def test_g1_aborted_dispatch_cleanup_timeout_does_not_leak_reservation(self) -> None:
        """Aborted pre-submit dispatch must not keep a pending reservation when cleanup times out in a live process."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-g1-abort-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))

        bad_script = tmp / "missing_interp_dispatch.sh"
        write_exec(bad_script, "#!/nonexistent/workro-missing-interpreter\necho never\n")

        cfg_dir, _, base_sha, env = _setup_cloud_fixture(
            tmp, cloud_cap=1, total_cap=1, dispatch_script=bad_script,
        )
        state_1 = tmp / "state-1"
        state_2 = tmp / "state-2"

        s1 = _admit_and_claim(state_1, node_id="r1-abort", repo=REPO_KEY, base_sha=base_sha, env=env)
        s2 = _admit_and_claim(state_2, node_id="r2-peer", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="other.txt")
        for sd, nid in ((state_1, "r1-abort"), (state_2, "r2-peer")):
            ledger.Ledger(str(sd)).append({
                "type": "route", "node": nid, "attempt": 1, "fence": 1, "timestamp": 1700000001.0,
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "single_legal_candidate": True, "reason": "routed",
            })

        # Hold the actual registry flock when release_pending runs (lock_timeout_s=0), then release the lock.
        orig_release = run_registry.release_pending
        release_timed_out = False

        def _contended_release(pending_id, *, config_dir=None, lock_timeout_s=run_registry.DEFAULT_LOCK_TIMEOUT_S):
            nonlocal release_timed_out
            lpath = run_registry.lock_path(config_dir)
            fd = os.open(lpath, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    return orig_release(pending_id, config_dir=config_dir, lock_timeout_s=0.0)
                except run_registry.RunRegistryError as exc:
                    if exc.code == "run_registry_lock_timeout":
                        release_timed_out = True
                    raise
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        # Invoke first dispatch in this long-lived Python process (dispatcher_pid stays alive).
        with patch.dict(os.environ, dict(env, FAKE_BRANCH="workro/r1-abort"), clear=False), \
                patch.object(run_registry, "release_pending", side_effect=_contended_release):
            rc1, doc1 = workro_dispatch.dispatch_node(
                ledger=ledger.Ledger(str(state_1)),
                node_id="r1-abort",
                spec_file=str(s1),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )

        self.assertNotEqual(rc1, 0, doc1)
        self.assertEqual(doc1.get("failure_class"), "pre_submit_failure", doc1)
        self.assertTrue(release_timed_out, "expected release_pending to hit run_registry_lock_timeout")

        s1_events = ledger.Ledger(str(state_1)).read_events()
        self.assertTrue(
            any(
                ev.get("type") == "receipt"
                and ev.get("state") == "before_submit_point"
                and ev.get("status") == "submit_not_started"
                for ev in s1_events
            ),
            s1_events,
        )
        self.assertFalse(any(ev.get("type") == "submit" for ev in s1_events), s1_events)

        # Cleanup timed out, so the raw registry file still holds the abandoned pending row before reconciliation.
        reg_before = json.loads((cfg_dir / run_registry.REGISTRY_FILENAME).read_text(encoding="utf-8"))
        self.assertTrue(
            any(entry.get("node_id") == "r1-abort" for entry in reg_before.get("pending", {}).values()),
            reg_before,
        )

        # Restore a valid executable and advance the registry clock 150s while this caller PID stays alive.
        le_path = cfg_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["remote_dispatch"]["script"] = str(FAKE_AGY_DISPATCH)
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")

        real_now = time.time()
        with patch.dict(
            os.environ,
            dict(env, FAKE_BRANCH="workro/r2-peer", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000h1"),
            clear=False,
        ), patch.object(run_registry.time, "time", return_value=real_now + 150.0):
            rc2, doc2 = workro_dispatch.dispatch_node(
                ledger=ledger.Ledger(str(state_2)),
                node_id="r2-peer",
                spec_file=str(s2),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )

        self.assertEqual(rc2, 0, doc2)
        self.assertTrue(doc2.get("dispatched"), doc2)
        reg_after = json.loads((cfg_dir / run_registry.REGISTRY_FILENAME).read_text(encoding="utf-8"))
        self.assertFalse(
            any(entry.get("node_id") == "r1-abort" for entry in reg_after.get("pending", {}).values()),
            reg_after,
        )
        self.assertEqual(list(cfg_dir.glob(".run-registry-pending-*.lock")), [])

    def test_g1_ledger_abort_and_retry_offset_and_silent_reject_reconciliation(self) -> None:
        """Ledger pre-submit evidence drops abandoned pending rows immediately without breaking same-fence retries; silent reject guard releases too."""
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-g1-reconcile-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        cfg_dir, _, base_sha, env = _setup_cloud_fixture(tmp, cloud_cap=1, total_cap=1)
        sd1 = tmp / "state-1"
        sd2 = tmp / "state-2"
        sd1.mkdir()
        sd2.mkdir()

        # 1. Direct admit_dispatch (no guard_id): writing submit_not_started reclaims the pending slot immediately even while dispatcher PID is alive.
        admitted, pid1 = run_registry.admit_dispatch(
            [],
            workro_dispatch._inflight_totals,
            lambda t, pl, ln: t >= 1,
            state_dir=sd1,
            placement="agy_cloud",
            lane="agy-cloud-codex",
            node_id="n-direct",
            attempt=1,
            fence=1,
            config_dir=cfg_dir,
        )
        self.assertTrue(admitted)
        self.assertIsNotNone(pid1)
        self.assertEqual(
            run_registry.shared_inflight_totals([], workro_dispatch._inflight_totals, state_dir=sd2, config_dir=cfg_dir)[0],
            1,
        )
        ledger.Ledger(str(sd1)).append({
            "type": "receipt", "node": "n-direct", "attempt": 1, "fence": 1, "timestamp": 1700000000.0,
            "state": "before_submit_point", "status": "submit_not_started",
            "reason": "before_submit_point:remote_dispatch_exec_failed", "placement": "agy_cloud",
        })
        self.assertEqual(
            run_registry.shared_inflight_totals([], workro_dispatch._inflight_totals, state_dir=sd2, config_dir=cfg_dir)[0],
            0,
        )
        reg_mid = json.loads((cfg_dir / run_registry.REGISTRY_FILENAME).read_text(encoding="utf-8"))
        self.assertNotIn(pid1, reg_mid.get("pending", {}))

        # 2. A retry on the same (node, attempt, fence) admitted AFTER the earlier submit_not_started must stay live.
        admitted_retry, pid_retry = run_registry.admit_dispatch(
            ledger.Ledger(str(sd1)).read_events(),
            workro_dispatch._inflight_totals,
            lambda t, pl, ln: t >= 1,
            state_dir=sd1,
            placement="agy_cloud",
            lane="agy-cloud-codex",
            node_id="n-direct",
            attempt=1,
            fence=1,
            config_dir=cfg_dir,
        )
        self.assertTrue(admitted_retry)
        self.assertIsNotNone(pid_retry)
        self.assertEqual(
            run_registry.shared_inflight_totals([], workro_dispatch._inflight_totals, state_dir=sd2, config_dir=cfg_dir)[0],
            1,
        )
        run_registry.release_pending(pid_retry, config_dir=cfg_dir)

        # 3. Silent pre-submit rejection (no ledger event written) + contended release_pending timeout in a live process.
        sd3 = tmp / "state-3"
        sd4 = tmp / "state-4"
        s3 = _admit_and_claim(sd3, node_id="r3-silent", repo=REPO_KEY, base_sha=base_sha, env=env)
        s4 = _admit_and_claim(sd4, node_id="r4-peer", repo=REPO_KEY, base_sha=base_sha, env=env, allowed_file="other.txt")
        for sd, nid in ((sd3, "r3-silent"), (sd4, "r4-peer")):
            ledger.Ledger(str(sd)).append({
                "type": "route", "node": nid, "attempt": 1, "fence": 1, "timestamp": 1700000001.0,
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "single_legal_candidate": True, "reason": "routed",
            })
        before_count = len(ledger.Ledger(str(sd3)).read_events())
        orig_release = run_registry.release_pending

        def _timeout_release(pending_id, *, config_dir=None, lock_timeout_s=run_registry.DEFAULT_LOCK_TIMEOUT_S):
            lpath = run_registry.lock_path(config_dir)
            fd = os.open(lpath, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    return orig_release(pending_id, config_dir=config_dir, lock_timeout_s=0.0)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        silent_reject = lambda validated, **kw: workro_dispatch.exec_local._result_from_dispatch(
            validated, status="rejected", submitted=False, retryable=False, slot_kept=False, reason="synthetic_silent_reject",
        )
        with patch.dict(os.environ, env, clear=False), \
                patch.object(workro_dispatch.remote_dispatch, "execute_remote", side_effect=silent_reject), \
                patch.object(run_registry, "release_pending", side_effect=_timeout_release):
            rc3, doc3 = workro_dispatch.dispatch_node(
                ledger=ledger.Ledger(str(sd3)),
                node_id="r3-silent",
                spec_file=str(s3),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertNotEqual(rc3, 0, doc3)
        self.assertEqual(len(ledger.Ledger(str(sd3)).read_events()), before_count)

        # Immediately (0s elapsed) while this process stays alive, peer dispatch must succeed.
        with patch.dict(
            os.environ,
            dict(env, FAKE_BRANCH="workro/r4-peer", FAKE_TERMINAL="term_00000000-0000-4000-8000-0000000000h2"),
            clear=False,
        ):
            rc4, doc4 = workro_dispatch.dispatch_node(
                ledger=ledger.Ledger(str(sd4)),
                node_id="r4-peer",
                spec_file=str(s4),
                find_node_context=cli._find_node_context,
                handover_record_loader=cli._handover_record,
            )
        self.assertEqual(rc4, 0, doc4)
        self.assertTrue(doc4.get("dispatched"), doc4)


if __name__ == "__main__":
    unittest.main()
