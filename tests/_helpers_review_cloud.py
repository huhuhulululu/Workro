"""Shared helpers for cloud-branch remote review acceptance tests.

No TestCase subclasses and no test_* functions, so unittest discovery ignores
this module.
"""

from __future__ import annotations

import atexit
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, Optional

from tests._helpers_accept_exec import _FakeEnv
from workro import accept, exec_local
from workro.exec_local import default_runner


def _remove_empty_parent(path: str) -> None:
    try:
        os.rmdir(path)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def _git_env(home_dir: Path) -> Dict[str, str]:
    return {
        **os.environ,
        "HOME": str(home_dir),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }


def _run_git(cwd: Path, home_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(home_dir),
    )
    return proc.stdout.strip()


def _build_remote_and_registered(
    root: Path,
    *,
    branch: str = "workro/impl-cloud-1",
) -> Dict[str, Any]:
    """Create a local bare repo (standing in for remote) and a separate registered repo."""
    home_dir = root / "git-home"
    home_dir.mkdir(parents=True, exist_ok=True)
    seed = root / "seed"
    seed.mkdir()
    _run_git(seed, home_dir, "init", "-q")
    (seed / "app.txt").write_text("base\n", encoding="utf-8")
    (seed / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
    _run_git(seed, home_dir, "add", "app.txt", "AGENTS.md")
    _run_git(seed, home_dir, "commit", "-q", "-m", "base")
    base_sha = _run_git(seed, home_dir, "rev-parse", "HEAD")

    bare = root / "remote.git"
    bare.mkdir()
    _run_git(bare, home_dir, "init", "--bare", "-q")
    _run_git(seed, home_dir, "push", "-q", str(bare), f"HEAD:refs/heads/main")

    # Plant an extra branch and tag on the remote to confirm only the single ref is fetched.
    _run_git(seed, home_dir, "checkout", "-q", "-b", "other-branch")
    (seed / "extra.txt").write_text("other\n", encoding="utf-8")
    _run_git(seed, home_dir, "add", "extra.txt")
    _run_git(seed, home_dir, "commit", "-q", "-m", "other")
    _run_git(seed, home_dir, "tag", "v1.0")
    _run_git(seed, home_dir, "push", "-q", str(bare), "HEAD:refs/heads/other-branch", "refs/tags/v1.0")

    # Create writer branch from base_sha and push two commits so base_sha is an ancestor.
    _run_git(seed, home_dir, "checkout", "-q", "-b", branch, base_sha)
    (seed / "app.txt").write_text("mid\n", encoding="utf-8")
    _run_git(seed, home_dir, "add", "app.txt")
    _run_git(seed, home_dir, "commit", "-q", "-m", "step 1")
    (seed / "app.txt").write_text("cloud tip\n", encoding="utf-8")
    _run_git(seed, home_dir, "add", "app.txt")
    _run_git(seed, home_dir, "commit", "-q", "-m", "step 2")
    tip_sha = _run_git(seed, home_dir, "rev-parse", "HEAD")
    _run_git(seed, home_dir, "push", "-q", str(bare), f"HEAD:refs/heads/{branch}")

    expected_diff_sha = accept.compute_diff_sha256(seed, base_sha, tip_sha)[0]

    # Build a separate registered repo at base_sha (does NOT have tip_sha or writer branch).
    reg_repo = root / "registered-repo"
    reg_repo.mkdir()
    _run_git(reg_repo, home_dir, "init", "-q")
    _run_git(reg_repo, home_dir, "fetch", "-q", "--no-tags", str(bare), "refs/heads/main:refs/heads/main")
    _run_git(reg_repo, home_dir, "checkout", "-q", "main")

    return {
        "home_dir": home_dir,
        "seed": seed,
        "bare": bare,
        "bare_url": f"file://{bare}",
        "reg_repo": reg_repo,
        "base_sha": base_sha,
        "tip_sha": tip_sha,
        "branch": branch,
        "expected_diff_sha": expected_diff_sha,
    }


def _write_verify_script(root: Path, rc: int, capture_file: Path) -> Path:
    script = root / "bin" / "verify.py"
    code = f"""import json, os, stat, subprocess, sys
cwd = os.getcwd()
head = subprocess.check_output(["git", "-C", cwd, "rev-parse", "HEAD"], text=True).strip()
refs = subprocess.check_output(["git", "-C", cwd, "for-each-ref", "--format=%(refname)"], text=True).splitlines()
app_text = open(os.path.join(cwd, "app.txt"), encoding="utf-8").read()
with open({str(capture_file)!r}, "w", encoding="utf-8") as fh:
    json.dump({{
        "cwd": cwd,
        "head": head,
        "refs": sorted(refs),
        "app_text": app_text,
        "has_cred_env": "WORKRO_SYNTH_CRED_FLAG" in os.environ,
        "scratch_root_mode": stat.S_IMODE(os.lstat(os.path.dirname(cwd)).st_mode),
        "scratch_parent_mode": stat.S_IMODE(os.lstat(os.path.dirname(os.path.dirname(cwd))).st_mode),
    }}, fh)
sys.exit({rc})
"""
    script.write_text(code, encoding="utf-8")
    return script


class _CloudReviewHarness:
    def __init__(
        self,
        root: Path,
        *,
        push_url: Optional[str],
        reg_repo: Path,
        review_rc: int = 0,
        push_credential: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.root = root.resolve()
        self.env = _FakeEnv(self.root)
        reg_repo = reg_repo.resolve()
        self.reg_repo = reg_repo
        self.capture_file = self.root / "verify-capture.json"
        self.script = _write_verify_script(self.root, review_rc, self.capture_file)
        loc = exec_local._review_scratch_parent(str(self.env.state_dir), forbidden_roots=(str(reg_repo),))
        if loc is not None:
            atexit.register(_remove_empty_parent, loc[1])

        exec_doc: Dict[str, Any] = {
            "repos": {"owner/demo-repo": str(reg_repo)},
            "repo_selectors": {"owner/demo-repo": "id:proj_synth_demo_01"},
            "entries": {
                "local_non_repo": str(self.env.non_repo_script),
                "orca_cmd": "orca",
                "git_cmd": "git",
            },
        }
        if push_url is not None:
            exec_doc["repo_push_urls"] = {"owner/demo-repo": push_url}
        if push_credential is not None:
            exec_doc["push_credential"] = push_credential
        (self.env.config_dir / "local-exec.json").write_text(json.dumps(exec_doc), encoding="utf-8")

    def append_remote_writer(
        self,
        *,
        base_sha: str,
        tip_sha: str,
        branch: str,
        placement: str = "example-host.invalid",
        agent: str = "agy",
        model: str = "gemini-2.5-pro",
        family: str = "google",
        dispatch_id: str = "term_synth_001",
        diff_sha: Optional[str] = None,
    ) -> None:
        self.base_sha, self.tip_sha, self.branch = base_sha, tip_sha, branch
        common = {
            "node": "n-impl-1",
            "node_type": "implement",
            "graph": "task-demo-1",
            "feature": "task-demo-1",
            "placement": placement,
            "lane": f"{placement}_impl",
            "agent": agent,
            "model": model,
            "effort": "high",
            "account": "acct-a1",
            "family": family,
            "attempt": 1,
            "fence": 1,
            "repo": "owner/demo-repo",
            "sha": base_sha,
            "branch": branch,
            "sample_ref": dispatch_id,
        }
        if diff_sha is not None:
            from tests._helpers_accept_remote import _high_risk_evidence, _XAI

            info = {"base": base_sha, "tip": tip_sha, "diff_sha": diff_sha}
            overrides = {"n-impl-1": {kind: common for kind in ("route", "submit", "receipt")}}
            _high_risk_evidence(self.env.ledger, "n-impl-1", info, [_XAI], risk="normal", dispatch_overrides=overrides)
            return
        self.env.ledger.append({"type": "submit", "risk": "small", "state": "submitted", "status": "submitted", **common})
        self.env.ledger.append({"type": "receipt", "state": "completed", "status": "completed", "exit_code": 0, "commit": tip_sha, "timestamp": 1700000005.0, **common})

    def accept(self, runner=default_runner):
        return exec_local.accept_remote_writer(
            state_dir=str(self.env.state_dir), config_dir=self.env.config_dir, repo_key="owner/demo-repo",
            branch=self.branch, expected_base=self.base_sha, tip_sha=self.tip_sha, node="n-impl-1",
            allowed_files=["app.txt", ".gitattributes"], verify_commands=[[sys.executable, str(self.script)]],
            timeout_s=30, ledger=self.env.ledger, runner=runner, now=1700000100.0,
        )

