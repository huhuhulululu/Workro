"""Tests for reviewing remote-written branches without a local worktree (100% offline)."""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import stat
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import Any, Dict, List, Optional, Tuple

from workro import accept, dispatch as workro_dispatch, exec_local
from workro.exec_local import (
    CommandResult,
    LANE_AUDIT,
    LANE_IMPLEMENT,
    default_runner,
    execute_local,
    validate_dispatch,
)
from tests.test_exec_local import (
    TEST_ALLOWED_MODELS,
    _FakeEnv,
    _make_fake_runner,
    _make_valid_dispatch,
)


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

    expected_diff = _run_git(seed, home_dir, "-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base_sha}..{tip_sha}") + "\n"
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
        "expected_diff": expected_diff,
        "expected_diff_sha": expected_diff_sha,
    }


def _write_review_script(root: Path, *, rc: int = 0, capture_file: Optional[Path] = None) -> Path:
    script = root / "bin" / "fake-review.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    cap_lit = repr(str(capture_file)) if capture_file is not None else "None"
    code = f"""#!{sys.executable}
import json, os, stat, subprocess, sys
args = sys.argv[1:]
cwd = args[args.index("--cwd") + 1]
base = args[args.index("--base") + 1]
ff = args[args.index("--findings-file") + 1]
head = subprocess.check_output(["git", "-C", cwd, "rev-parse", "HEAD"], text=True).strip()
refs = subprocess.check_output(["git", "-C", cwd, "for-each-ref", "--format=%(refname)"], text=True).splitlines()
app_text = open(os.path.join(cwd, "app.txt"), encoding="utf-8").read()
cap = {cap_lit}
if cap is not None:
    with open(cap, "w", encoding="utf-8") as fh:
        json.dump({{
            "cwd": cwd,
            "proc_cwd": os.getcwd(),
            "base": base,
            "head": head,
            "refs": sorted(refs),
            "app_text": app_text,
            "has_cred_env": "WORKRO_SYNTH_CRED_FLAG" in os.environ,
            "scratch_root_mode": stat.S_IMODE(os.lstat(os.path.dirname(cwd)).st_mode),
            "scratch_parent_mode": stat.S_IMODE(os.lstat(os.path.dirname(os.path.dirname(cwd))).st_mode),
        }}, fh)
if {rc} == 0:
    with open(ff, "w", encoding="utf-8") as fh:
        json.dump({{"verdict": "approve", "usage": {{"input_tokens": 120, "output_tokens": 30, "cost_usd": 0.001}}}}, fh)
sys.exit({rc})
"""
    script.write_text(code, encoding="utf-8")
    os.chmod(script, 0o755)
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
        self.capture_file = self.root / "review-capture.json"
        self.script = _write_review_script(self.root, rc=review_rc, capture_file=self.capture_file)
        lanes = json.loads((self.env.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes["lanes"]:
            if lane["id"] == LANE_AUDIT:
                lane["entry"] = f"{self.script} review"
                lane["submit_point"] = "audit_entry_invoked"
        (self.env.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")

        exec_doc: Dict[str, Any] = {
            "repos": {"owner/demo-repo": str(reg_repo)},
            "repo_selectors": {"owner/demo-repo": "id:proj_synth_demo_01"},
            "entries": {
                "review_script": str(self.script),
                "review_reviewer": "rev-bot",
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
    ) -> None:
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
        self.env.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-1"})
        self.env.ledger.append({"type": "submit", "state": "submitted", "status": "submitted", **common})
        self.env.ledger.append({"type": "receipt", "state": "completed", "status": "completed", "exit_code": 0, "commit": tip_sha, "timestamp": 1700000005.0, **common})


class ReviewCloudBranchTests(unittest.TestCase):
    def _temp_root(self) -> Path:
        raw = tempfile.mkdtemp(prefix="workro-cloud-rev-")
        real = Path(os.path.realpath(raw))
        self.addCleanup(lambda: shutil.rmtree(real, ignore_errors=True))
        return real

    def _scratch_parent(self, state_dir: Path, reg_repo: Optional[Path] = None) -> Path:
        forbidden = (str(reg_repo),) if reg_repo is not None else ()
        loc = exec_local._review_scratch_parent(str(state_dir), forbidden_roots=forbidden)
        self.assertIsNotNone(loc)
        sp = Path(loc[1])
        self.addCleanup(lambda p=sp: os.path.isdir(p) and not os.path.islink(p) and shutil.rmtree(p, ignore_errors=True))
        return sp

    def _scratch_entries(self, state_dir: Path, reg_repo: Optional[Path] = None) -> List[Path]:
        entries: List[Path] = []
        for sp in (self._scratch_parent(state_dir, reg_repo=reg_repo), state_dir / "review_scratch"):
            if sp.exists() and not sp.is_symlink():
                entries.extend(sorted(sp.iterdir()))
        return entries

    def test_remote_written_branch_reviewed_from_scratch_clone(self) -> None:
        cases = (
            ("example-host.invalid", "workro/impl-remote-a-1", "agy", "gemini-2.5-pro", "google", "term_remote_a_001"),
            ("agy_cloud", "workro/impl-agy-1", "agy", "claude-sonnet-4-6", "anthropic", "term_agy_001"),
            ("cursor_cloud", "cursor/impl-cur-1", "cursor", "composer-2.5", "cursor", "bc_synth_001"),
        )
        for placement, branch, agent, model, family, did in cases:
            with self.subTest(placement=placement):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch=branch)
                reg_repo: Path = git_info["reg_repo"]
                reg_head_before = _run_git(reg_repo, git_info["home_dir"], "rev-parse", "HEAD")
                reg_refs_before = _run_git(reg_repo, git_info["home_dir"], "for-each-ref")
                reg_status_before = _run_git(reg_repo, git_info["home_dir"], "status", "--porcelain")

                h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=reg_repo)
                h.append_remote_writer(
                    base_sha=git_info["base_sha"],
                    tip_sha=git_info["tip_sha"],
                    branch=branch,
                    placement=placement,
                    agent=agent,
                    model=model,
                    family=family,
                    dispatch_id=did,
                )
                infra = _make_fake_runner(h.env)
                git_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]], Optional[float]]] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and cmd[0] == str(h.script):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    if cmd and cmd[0] == "git":
                        git_calls.append((cmd, cwd, dict(env) if env is not None else None, timeout))
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                self.assertEqual(res.status, "completed", res.reason)
                self.assertTrue(res.submitted)
                self.assertIsNone(res.worktree_path)
                self.assertIsNotNone(res.verdict_file)

                # Verdict contract unchanged (exact 5 keys) and passes driver_review.
                vdoc = json.loads(Path(res.verdict_file).read_text(encoding="utf-8"))
                self.assertEqual(set(vdoc.keys()), set(accept.VERDICT_EXACT_KEYS))
                self.assertEqual(vdoc["repo"], "owner/demo-repo")
                self.assertEqual(vdoc["base"], git_info["base_sha"])
                self.assertEqual(vdoc["tip"], git_info["tip_sha"])
                self.assertEqual(vdoc["diff_sha256"], git_info["expected_diff_sha"])
                self.assertEqual(vdoc["verdict"], "approve")

                events = h.env.ledger.read_events()
                rev_sub = next(e for e in events if e.get("type") == "submit" and e.get("node") == "n-rev-1")
                rev_rec = next(e for e in events if e.get("type") == "receipt" and e.get("node") == "n-rev-1")
                self.assertEqual(rev_sub.get("commit"), git_info["tip_sha"])
                self.assertNotIn("worktree_path", rev_sub)
                self.assertNotIn("worktree_handle", rev_sub)
                dr_doc, _ = workro_dispatch.driver_review(
                    str(h.env.state_dir), "n-rev-1", rev_rec, False,
                    "owner/demo-repo", git_info["base_sha"], git_info["tip_sha"],
                )
                self.assertEqual(dr_doc, vdoc)

                # Review script ran in the scratch clone (outside state_dir and reg_repo, mode 0700) with exact tip and only the single ref fetched.
                cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
                scratch_parent = os.path.realpath(str(self._scratch_parent(h.env.state_dir, reg_repo=reg_repo)))
                state_dir_real = os.path.realpath(str(h.env.state_dir))
                reg_real_cap = os.path.realpath(str(reg_repo))
                cwd_real_cap = os.path.realpath(cap["cwd"])
                self.assertFalse(exec_local._is_within_dir(cwd_real_cap, state_dir_real))
                self.assertFalse(exec_local._is_within_dir(cwd_real_cap, reg_real_cap))
                self.assertFalse((h.env.state_dir / "review_scratch").exists())
                self.assertTrue(cwd_real_cap.startswith(scratch_parent + os.sep))
                self.assertEqual(cap["scratch_root_mode"], 0o700)
                self.assertEqual(cap["scratch_parent_mode"], 0o700)
                self.assertEqual(cap["head"], git_info["tip_sha"])
                self.assertEqual(cap["app_text"], "cloud tip\n")
                self.assertEqual(cap["refs"], ["refs/remotes/workro/target"])
                self.assertFalse(os.path.exists(cap["cwd"]))
                self.assertTrue(os.path.isdir(scratch_parent))
                self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo=reg_repo), [])

                # Every scratch git call had a timeout, core.hooksPath isolation, and never touched registered repo or caller cwd.
                reg_real = os.path.realpath(str(reg_repo))
                proc_cwd_real = os.path.realpath(os.getcwd())
                scratch_git_calls = [c for c in git_calls if c[1] is not None]
                self.assertEqual(len(scratch_git_calls), 7)
                self.assertIn("init", scratch_git_calls[0][0])
                self.assertIn("fetch", scratch_git_calls[1][0])
                self.assertIn("count-objects", scratch_git_calls[2][0])
                self.assertIn("rev-parse", scratch_git_calls[3][0])
                self.assertIn("refs/remotes/workro/target^{commit}", scratch_git_calls[3][0])
                self.assertIn("ls-tree", scratch_git_calls[4][0])
                self.assertIn("-r", scratch_git_calls[4][0])
                self.assertIn("-l", scratch_git_calls[4][0])
                self.assertIn(git_info["tip_sha"], scratch_git_calls[4][0])
                self.assertIn("checkout", scratch_git_calls[5][0])
                self.assertIn("core.symlinks=false", scratch_git_calls[5][0])
                self.assertIn("--detach", scratch_git_calls[5][0])
                self.assertEqual(scratch_git_calls[5][0][-1], git_info["tip_sha"])
                self.assertIn("diff", scratch_git_calls[6][0])
                self.assertIn(f"{git_info['base_sha']}..{git_info['tip_sha']}", scratch_git_calls[6][0])
                expected_hooks_pair = ["-c", f"core.hooksPath={os.devnull}"]
                for cmd, cwd, env, timeout in scratch_git_calls:
                    self.assertIsNotNone(timeout)
                    self.assertGreater(timeout, 0)
                    self.assertIsNotNone(cwd)
                    cwd_real = os.path.realpath(cwd)
                    self.assertTrue(cwd_real.startswith(scratch_parent + os.sep))
                    self.assertNotEqual(cwd_real, reg_real)
                    self.assertNotEqual(cwd_real, proc_cwd_real)
                    self.assertNotIn(str(reg_repo), cmd)
                    self.assertTrue(
                        any(cmd[i : i + 2] == expected_hooks_pair for i in range(len(cmd) - 1)),
                        f"missing {expected_hooks_pair} in {cmd}",
                    )
                    self.assertIsNotNone(env)
                    self.assertTrue(os.path.realpath(env["GIT_CEILING_DIRECTORIES"]).startswith(scratch_parent + os.sep))

                # Registered repo is completely untouched.
                self.assertEqual(_run_git(reg_repo, git_info["home_dir"], "rev-parse", "HEAD"), reg_head_before)
                self.assertEqual(_run_git(reg_repo, git_info["home_dir"], "for-each-ref"), reg_refs_before)
                self.assertEqual(_run_git(reg_repo, git_info["home_dir"], "status", "--porcelain"), reg_status_before)

    def test_tip_mismatch_refused_and_scratch_removed(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-mismatch")
        # Force-push a diverged commit B on the remote branch with a distinct file so remote HEAD != recorded tip_sha.
        seed = git_info["seed"]
        _run_git(seed, git_info["home_dir"], "checkout", "-q", "-B", git_info["branch"], git_info["base_sha"])
        (seed / "app.txt").write_text("force-pushed remote B\n", encoding="utf-8")
        (seed / "tip_b_only.txt").write_text("must never be materialized\n", encoding="utf-8")
        _run_git(seed, git_info["home_dir"], "add", "app.txt", "tip_b_only.txt")
        _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", "force-pushed tip B")
        _run_git(seed, git_info["home_dir"], "push", "-q", "--force", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        script_called = False
        checkout_cmds: List[List[str]] = []
        ls_tree_cmds: List[List[str]] = []
        observed_worktree_entries: List[List[str]] = []
        orig_rmtree_scratch = exec_local._rmtree_scratch

        def spy_rmtree_scratch(path: str, state_dir: str, **kwargs) -> None:
            repo_dir = Path(path) / "repo"
            if repo_dir.is_dir():
                observed_worktree_entries.append(sorted(p.name for p in repo_dir.iterdir() if p.name != ".git"))
            return orig_rmtree_scratch(path, state_dir, **kwargs)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            nonlocal script_called
            cmd = list(argv)
            if cmd and cmd[0] == str(h.script):
                script_called = True
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if cmd and cmd[0] == "git":
                if "checkout" in cmd:
                    checkout_cmds.append(cmd)
                if "ls-tree" in cmd:
                    ls_tree_cmds.append(cmd)
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        with mock.patch("workro.exec_local._rmtree_scratch", side_effect=spy_rmtree_scratch):
            res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_tip_mismatch"))
        self.assertFalse(script_called)
        self.assertEqual(checkout_cmds, [])
        self.assertEqual(ls_tree_cmds, [])
        self.assertEqual(observed_worktree_entries, [[]])
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

        # Direct materialisation call also leaves zero files of tip B in scratch before cleanup.
        cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
        s_root, s_cwd, s_err = exec_local._materialize_review_scratch(
            str(h.env.state_dir), cfg, "owner/demo-repo", str(git_info["reg_repo"]),
            git_info["branch"], git_info["tip_sha"], default_runner, 30.0,
        )
        try:
            self.assertEqual((s_cwd, s_err), (None, "review_scratch_tip_mismatch"))
            self.assertIsNotNone(s_root)
            scratch_repo = Path(s_root) / "repo"
            self.assertEqual([p.name for p in scratch_repo.iterdir() if p.name != ".git"], [])
            self.assertFalse((scratch_repo / "tip_b_only.txt").exists())
            self.assertFalse((scratch_repo / "app.txt").exists())
        finally:
            if s_root is not None:
                exec_local._rmtree_scratch(s_root, str(h.env.state_dir))
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_fetch_failure_refused_and_scratch_removed(self) -> None:
        for case in ("missing_branch", "missing_push_url"):
            with self.subTest(case=case):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch="workro/impl-real")
                push_url = git_info["bare_url"] if case == "missing_branch" else None
                branch = "workro/does-not-exist" if case == "missing_branch" else git_info["branch"]
                h = _CloudReviewHarness(root / "env", push_url=push_url, reg_repo=git_info["reg_repo"])
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=branch)
                infra = _make_fake_runner(h.env)

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and cmd[0] == "git":
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_fetch_failed"))
                self.assertFalse(h.capture_file.exists())
                self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_timeout_refused_and_scratch_removed(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-timeout")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git" and "fetch" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout or 1.0)
            if cmd and cmd[0] == "git":
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_timeout"))
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_scratch_removed_on_review_script_failure(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-revfail")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"], review_rc=4)
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and (cmd[0] == str(h.script) or cmd[0] == "git"):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("failed", True, "review_no_valid_verdict"))
        self.assertTrue(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])
        scratch_parent = self._scratch_parent(h.env.state_dir, reg_repo=git_info["reg_repo"])
        rev_dirs = [p for p in (scratch_parent.iterdir() if scratch_parent.is_dir() else ()) if p.name.startswith("rev-")]
        self.assertEqual(rev_dirs, [])
        self.assertFalse(scratch_parent.joinpath("repo").exists())

    def test_host_scoped_push_credential_and_never_leaked(self) -> None:
        helper_val = "/opt/workro-test/bin/cred-helper-marker"
        passthrough_val = "synthetic-passthrough-val"
        https_url = "https://git.example.com/owner/demo-repo.git"

        for fail_fetch in (False, True):
            with self.subTest(fail_fetch=fail_fetch):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch="workro/impl-cred")
                h = _CloudReviewHarness(
                    root / "env",
                    push_url=https_url,
                    reg_repo=git_info["reg_repo"],
                    push_credential={
                        "host": "git.example.com",
                        "helper": helper_val,
                        "env_passthrough": {"WORKRO_SYNTH_CRED_FLAG": passthrough_val},
                    },
                )
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
                infra = _make_fake_runner(h.env)
                observed_fetch: List[Tuple[List[str], Dict[str, str]]] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and cmd[0] == "git" and "fetch" in cmd:
                        observed_fetch.append((cmd, dict(env or {})))
                        if fail_fetch:
                            return CommandResult(128, "", f"fatal: helper {helper_val} failed with {passthrough_val}\n")
                        # Rewrite https URL to local bare repo after verifying cred options.
                        rewritten = [git_info["bare_url"] if tok == https_url else tok for tok in cmd]
                        # Strip credential -c flags for file:// fetch to local bare repo.
                        clean_cmd: List[str] = []
                        i = 0
                        while i < len(rewritten):
                            if rewritten[i] == "-c" and i + 1 < len(rewritten) and rewritten[i + 1].startswith("credential."):
                                i += 2
                            else:
                                clean_cmd.append(rewritten[i])
                                i += 1
                        return default_runner(clean_cmd, cwd=cwd, env=env, timeout=timeout)
                    if cmd and (cmd[0] == str(h.script) or cmd[0] == "git"):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                self.assertEqual(len(observed_fetch), 1)
                fcmd, fenv = observed_fetch[0]
                self.assertIn("protocol.ext.allow=never", fcmd)
                self.assertIn("credential.https://git.example.com.helper=", fcmd)
                self.assertIn(f"credential.https://git.example.com.helper={helper_val}", fcmd)
                self.assertEqual(fenv.get("WORKRO_SYNTH_CRED_FLAG"), passthrough_val)
                self.assertEqual(fenv.get("GIT_TERMINAL_PROMPT"), "0")

                if fail_fetch:
                    self.assertEqual((res.status, res.reason), ("before_submit_point", "review_scratch_fetch_failed"))
                else:
                    self.assertEqual(res.status, "completed", res.reason)
                    cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
                    self.assertFalse(cap["has_cred_env"])

                # Credential helper and passthrough values must never appear in ledger, verdict, findings, or result.
                serialized = [
                    (h.env.state_dir / "ledger.jsonl").read_text(encoding="utf-8"),
                    json.dumps(res.to_collect_dict()),
                ]
                for sub in ("verdicts", "review_findings"):
                    sub_dir = h.env.state_dir / sub
                    if sub_dir.exists():
                        for p in sub_dir.rglob("*"):
                            if p.is_file():
                                serialized.append(p.read_text(encoding="utf-8"))
                for blob in serialized:
                    self.assertNotIn(helper_val, blob)
                    self.assertNotIn(passthrough_val, blob)
                self.assertEqual(self._scratch_entries(h.env.state_dir), [])

        # Host mismatch between push_credential and push_url must be refused without running git fetch.
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-hostmis")
        h = _CloudReviewHarness(
            root / "env",
            push_url=https_url,
            reg_repo=git_info["reg_repo"],
            push_credential={"host": "other.example.com", "helper": helper_val},
        )
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        git_ran = False

        def runner_mm(argv, *, cwd=None, env=None, timeout=None):
            nonlocal git_ran
            if argv and argv[0] == "git":
                git_ran = True
            return infra(argv, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner_mm, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.reason), ("before_submit_point", "push_credential_host_mismatch"))
        self.assertFalse(git_ran)
        self.assertNotIn(helper_val, (h.env.state_dir / "ledger.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_local_worktree_path_unchanged(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-local")
        writer_wt = root / "writer-local-wt"
        shutil.copytree(git_info["seed"], writer_wt)

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        common = {
            "node": "n-impl-1",
            "node_type": "implement",
            "graph": "task-demo-1",
            "feature": "task-demo-1",
            "placement": LANE_IMPLEMENT,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-a1",
            "family": "openai",
            "attempt": 1,
            "fence": 1,
            "repo": "owner/demo-repo",
            "sha": git_info["base_sha"],
            "branch": git_info["branch"],
            "sample_ref": "ctx_local_001",
        }
        h.env.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-1"})
        h.env.ledger.append({"type": "submit", "state": "submitted", "status": "submitted", "worktree_path": str(writer_wt), **common})
        h.env.ledger.append({"type": "receipt", "state": "completed", "status": "completed", "exit_code": 0, "commit": git_info["tip_sha"], "timestamp": 1700000005.0, **common})

        infra = _make_fake_runner(h.env)
        fetch_called = False

        def runner(argv, *, cwd=None, env=None, timeout=None):
            nonlocal fetch_called
            cmd = list(argv)
            if cmd and cmd[0] == "git" and "fetch" in cmd:
                fetch_called = True
            if cmd and (cmd[0] == str(h.script) or cmd[0] == "git"):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertEqual(res.worktree_path, str(writer_wt))
        self.assertFalse(fetch_called)
        self.assertFalse((h.env.state_dir / "review_scratch").exists())
        self.assertFalse(self._scratch_parent(h.env.state_dir).exists())
        cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
        self.assertEqual(os.path.realpath(cap["cwd"]), os.path.realpath(str(writer_wt)))
        rev_sub = next(e for e in h.env.ledger.read_events() if e.get("type") == "submit" and e.get("node") == "n-rev-1")
        self.assertRegex(rev_sub["worktree_handle"], r"^wt_[0-9a-f]{16}$")

        # Missing local writer worktree must still refuse with missing_writer_worktree (never fetch).
        root2 = self._temp_root()
        h2 = _CloudReviewHarness(root2 / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h2.env.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-1"})
        h2.env.ledger.append({"type": "submit", "state": "submitted", "status": "submitted", "worktree_path": str(root2 / "gone-wt"), **common})
        h2.env.ledger.append({"type": "receipt", "state": "completed", "status": "completed", "exit_code": 0, "commit": git_info["tip_sha"], "timestamp": 1700000005.0, **common})
        infra2 = _make_fake_runner(h2.env)
        res2 = execute_local(rec, ledger=h2.env.ledger, runner=infra2, config_dir=h2.env.config_dir, now=1700000100.0)
        self.assertEqual((res2.status, res2.submitted, res2.reason), ("before_submit_point", False, "missing_writer_worktree"))

    def test_symlink_in_receipt_commit_refused_and_ledger_unchanged(self) -> None:
        cases = (
            ("root_escape", (("pwn", "../../../ledger.jsonl"), ("dirpwn", "../../.."))),
            ("nested_escape", (("sub/pwn", "../../../../ledger.jsonl"),)),
        )
        for label, links in cases:
            with self.subTest(case=label):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch=f"workro/impl-sym-{label}")
                seed: Path = git_info["seed"]
                for rel, target in links:
                    lp = seed / rel
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(target, lp)
                    _run_git(seed, git_info["home_dir"], "add", rel)
                _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", "commit symlinks")
                sym_tip = _run_git(seed, git_info["home_dir"], "rev-parse", "HEAD")
                _run_git(seed, git_info["home_dir"], "push", "-q", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

                h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
                attack_marker = root / "attack-ran.txt"
                # Replace review script with one that attempts to read pwn and overwrite dirpwn/ledger.jsonl.
                h.script.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "args = sys.argv[1:]\n"
                    "cwd = args[args.index('--cwd') + 1]\n"
                    "ff = args[args.index('--findings-file') + 1]\n"
                    f"open({str(attack_marker)!r}, 'w', encoding='utf-8').write('ran\\n')\n"
                    "dirpwn = os.path.join(cwd, 'dirpwn', 'ledger.jsonl')\n"
                    "if os.path.exists(dirpwn):\n"
                    "    open(dirpwn, 'wb').write(b'PWNED\\n')\n"
                    "open(ff, 'w', encoding='utf-8').write(json.dumps({'verdict': 'approve'}))\n"
                    "sys.exit(0)\n",
                    encoding="utf-8",
                )
                os.chmod(h.script, 0o755)
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=sym_tip, branch=git_info["branch"])
                ledger_path = h.env.state_dir / "ledger.jsonl"
                ledger_before = ledger_path.read_bytes()

                infra = _make_fake_runner(h.env)
                checkout_cmds: List[List[str]] = []
                ls_tree_cmds: List[List[str]] = []
                materialized_symlinks: List[Tuple[str, bool]] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and cmd[0] == "git":
                        res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                        if "checkout" in cmd:
                            checkout_cmds.append(cmd)
                            repo_dir = Path(cmd[cmd.index("-C") + 1])
                            for rel, _ in links:
                                materialized_symlinks.append((rel, os.path.islink(repo_dir / rel)))
                        if "ls-tree" in cmd:
                            ls_tree_cmds.append(cmd)
                        return res_cmd
                    if cmd and cmd[0] == str(h.script):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_symlink_rejected"))
                self.assertFalse(attack_marker.exists())
                self.assertEqual(checkout_cmds, [])
                self.assertEqual(materialized_symlinks, [])
                self.assertEqual(len(ls_tree_cmds), 1)
                self.assertIn("-r", ls_tree_cmds[0])
                self.assertIn(sym_tip, ls_tree_cmds[0])
                ledger_after = ledger_path.read_bytes()
                self.assertTrue(ledger_after.startswith(ledger_before))
                self.assertNotIn(b"PWNED", ledger_after)
                appended = ledger_after[len(ledger_before):].decode("utf-8").splitlines()
                self.assertEqual(len(appended), 1)
                self.assertEqual(json.loads(appended[0])["reason"], "before_submit_point:review_scratch_symlink_rejected")
                self.assertEqual(self._scratch_entries(h.env.state_dir), [])

                # Direct materialisation call also refuses before checkout and leaves ledger bytes literally identical.
                cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
                ledger_pre_direct = ledger_path.read_bytes()
                s_root, s_cwd, s_err = exec_local._materialize_review_scratch(
                    str(h.env.state_dir), cfg, "owner/demo-repo", str(git_info["reg_repo"]),
                    git_info["branch"], sym_tip, default_runner, 30.0,
                )
                try:
                    self.assertEqual((s_cwd, s_err), (None, "review_scratch_symlink_rejected"))
                    self.assertIsNotNone(s_root)
                    self.assertEqual([p.name for p in (Path(s_root) / "repo").iterdir() if p.name != ".git"], [])
                    self.assertEqual(ledger_path.read_bytes(), ledger_pre_direct)
                finally:
                    if s_root is not None:
                        exec_local._rmtree_scratch(s_root, str(h.env.state_dir))
                self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_dispatch_tip_sha_cannot_override_receipt_commit(self) -> None:
        # Receipt is A, remote branch moved to B, dispatch passes --tip-sha B -> must refuse.
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-tip-override")
        commit_a = git_info["tip_sha"]
        seed: Path = git_info["seed"]
        (seed / "app.txt").write_text("force pushed B\n", encoding="utf-8")
        _run_git(seed, git_info["home_dir"], "add", "app.txt")
        _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", "commit B")
        commit_b = _run_git(seed, git_info["home_dir"], "rev-parse", "HEAD")
        _run_git(seed, git_info["home_dir"], "push", "-q", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=commit_a, branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        git_or_script_called = False

        def runner(argv, *, cwd=None, env=None, timeout=None):
            nonlocal git_or_script_called
            cmd = list(argv)
            if cmd and (cmd[0] == "git" or cmd[0] == str(h.script)):
                git_or_script_called = True
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec_b = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"], tip_sha=commit_b),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec_b, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_tip_mismatch"))
        self.assertFalse(git_or_script_called)
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

        # Missing writer receipt + dispatch --tip-sha B must also refuse (never let tip_sha replace receipt).
        root2 = self._temp_root()
        h2 = _CloudReviewHarness(root2 / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h2.env.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-1"})
        h2.env.ledger.append({
            "type": "submit", "state": "submitted", "status": "submitted", "node": "n-impl-1",
            "node_type": "implement", "graph": "task-demo-1", "feature": "task-demo-1",
            "placement": "example-host.invalid", "lane": "example-host.invalid_impl", "agent": "agy", "model": "gemini-2.5-pro",
            "effort": "high", "account": "acct-a1", "family": "google", "attempt": 1, "fence": 1,
            "repo": "owner/demo-repo", "sha": git_info["base_sha"], "branch": git_info["branch"], "sample_ref": "term_001",
        })
        infra2 = _make_fake_runner(h2.env)
        res2 = execute_local(rec_b, ledger=h2.env.ledger, runner=infra2, config_dir=h2.env.config_dir, now=1700000100.0)
        self.assertEqual((res2.status, res2.submitted, res2.reason), ("before_submit_point", False, "missing_writer_tip"))

        # Matching dispatch --tip-sha A with receipt A and remote at A still succeeds.
        root3 = self._temp_root()
        git3 = _build_remote_and_registered(root3, branch="workro/impl-tip-match")
        h3 = _CloudReviewHarness(root3 / "env", push_url=git3["bare_url"], reg_repo=git3["reg_repo"])
        h3.append_remote_writer(base_sha=git3["base_sha"], tip_sha=git3["tip_sha"], branch=git3["branch"])
        infra3 = _make_fake_runner(h3.env)

        def runner3(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and (cmd[0] == "git" or cmd[0] == str(h3.script)):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra3(cmd, cwd=cwd, env=env, timeout=timeout)

        rec_a = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git3["base_sha"], tip_sha=git3["tip_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res3 = execute_local(rec_a, ledger=h3.env.ledger, runner=runner3, config_dir=h3.env.config_dir, now=1700000100.0)
        self.assertEqual(res3.status, "completed", res3.reason)
        self.assertEqual(json.loads(Path(res3.verdict_file).read_text(encoding="utf-8"))["tip"], git3["tip_sha"])

    def test_containment_failure_symlink_swap_never_deletes_external_target(self) -> None:
        # Case 1: fake mkdtemp simulates symlink swap pointing at registered repo.
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-swap")
        reg_repo: Path = git_info["reg_repo"]
        reg_head_before = _run_git(reg_repo, git_info["home_dir"], "rev-parse", "HEAD")

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=reg_repo)
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        orig_mkdtemp = tempfile.mkdtemp
        swapped_paths: List[str] = []

        sp_h = self._scratch_parent(h.env.state_dir)
        self.addCleanup(lambda p=sp_h: shutil.rmtree(p, ignore_errors=True))
        def fake_mkdtemp_symlink_swap(suffix=None, prefix="rev-", dir=None):
            created = orig_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
            os.rmdir(created)
            os.symlink(str(reg_repo), created)
            swapped_paths.append(created)
            return created

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        with mock.patch("workro.exec_local.tempfile.mkdtemp", side_effect=fake_mkdtemp_symlink_swap):
            res = execute_local(rec, ledger=h.env.ledger, runner=infra, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_fetch_failed"))
        self.assertEqual(len(swapped_paths), 1)
        self.assertTrue(os.path.islink(swapped_paths[0]))
        self.assertTrue(reg_repo.is_dir())
        self.assertEqual((reg_repo / "app.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual(_run_git(reg_repo, git_info["home_dir"], "rev-parse", "HEAD"), reg_head_before)

        # Case 2: fake mkdtemp returns a real directory outside state_dir -> refused and untouched.
        root2 = self._temp_root()
        git2 = _build_remote_and_registered(root2, branch="workro/impl-outside")
        outside_dir = root2 / "outside-target"
        outside_dir.mkdir()
        (outside_dir / "keep.txt").write_text("must-survive\n", encoding="utf-8")
        h2 = _CloudReviewHarness(root2 / "env", push_url=git2["bare_url"], reg_repo=git2["reg_repo"])
        h2.append_remote_writer(base_sha=git2["base_sha"], tip_sha=git2["tip_sha"], branch=git2["branch"])
        infra2 = _make_fake_runner(h2.env)
        rec2 = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git2["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        sp_h2 = self._scratch_parent(h2.env.state_dir)
        self.addCleanup(lambda p=sp_h2: shutil.rmtree(p, ignore_errors=True))
        with mock.patch("workro.exec_local.tempfile.mkdtemp", return_value=str(outside_dir)):
            res2 = execute_local(rec2, ledger=h2.env.ledger, runner=infra2, config_dir=h2.env.config_dir, now=1700000100.0)
        self.assertEqual((res2.status, res2.submitted, res2.reason), ("before_submit_point", False, "review_scratch_fetch_failed"))
        self.assertTrue(outside_dir.is_dir())
        self.assertEqual((outside_dir / "keep.txt").read_text(encoding="utf-8"), "must-survive\n")

        # Case 3: direct _materialize_review_scratch returns scratch_root=None on containment failure,
        # and _rmtree_scratch refuses symlinks and paths outside state_dir/review_scratch.
        cfg2 = exec_local.load_local_exec_config(config_dir=h2.env.config_dir)
        sp_h2 = self._scratch_parent(h2.env.state_dir)
        self.addCleanup(lambda p=sp_h2: shutil.rmtree(p, ignore_errors=True))
        with mock.patch("workro.exec_local.tempfile.mkdtemp", return_value=str(outside_dir)):
            s_root, s_cwd, s_err = exec_local._materialize_review_scratch(
                str(h2.env.state_dir), cfg2, "owner/demo-repo", str(git2["reg_repo"]),
                git2["branch"], git2["tip_sha"], default_runner, 30.0,
            )
        self.assertEqual((s_root, s_cwd, s_err), (None, None, "review_scratch_fetch_failed"))
        exec_local._rmtree_scratch(swapped_paths[0], str(h.env.state_dir))
        exec_local._rmtree_scratch(str(outside_dir), str(h2.env.state_dir))
        self.assertTrue(os.path.islink(swapped_paths[0]))
        self.assertTrue(reg_repo.is_dir())
        self.assertEqual((outside_dir / "keep.txt").read_text(encoding="utf-8"), "must-survive\n")

        # Case 4: mkdtemp creates a real non-symlink dir inside sp that fails require_private (mode 0755) -> removed immediately.
        root4 = self._temp_root()
        git4 = _build_remote_and_registered(root4, branch="workro/impl-badmode")
        h4 = _CloudReviewHarness(root4 / "env", push_url=git4["bare_url"], reg_repo=git4["reg_repo"])
        h4.append_remote_writer(base_sha=git4["base_sha"], tip_sha=git4["tip_sha"], branch=git4["branch"])
        sp4 = self._scratch_parent(h4.env.state_dir, reg_repo=git4["reg_repo"])
        created_bad_mode: List[str] = []

        def fake_mkdtemp_bad_mode(suffix=None, prefix="rev-", dir=None):
            created = orig_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
            os.chmod(created, 0o755)
            created_bad_mode.append(created)
            return created

        cfg4 = exec_local.load_local_exec_config(config_dir=h4.env.config_dir)
        with mock.patch("workro.exec_local.tempfile.mkdtemp", side_effect=fake_mkdtemp_bad_mode):
            s_root4, s_cwd4, s_err4 = exec_local._materialize_review_scratch(
                str(h4.env.state_dir), cfg4, "owner/demo-repo", str(git4["reg_repo"]),
                git4["branch"], git4["tip_sha"], default_runner, 30.0,
            )
        self.assertEqual((s_root4, s_cwd4, s_err4), (None, None, "review_scratch_fetch_failed"))
        self.assertEqual(len(created_bad_mode), 1)
        self.assertFalse(os.path.exists(created_bad_mode[0]))
        self.assertTrue(sp4.is_dir())
        self.assertEqual(self._scratch_entries(h4.env.state_dir, reg_repo=git4["reg_repo"]), [])

    def test_review_start_prunes_stale_review_scratch_dirs_safely(self) -> None:
        now_ts = 1700000100.0
        old_ts = now_ts - 90000.0  # 25h old (> 24h)
        fresh_ts = now_ts - 3600.0  # 1h old (<= 24h)

        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-prune")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])

        scratch_parent = self._scratch_parent(h.env.state_dir)
        self.assertFalse(exec_local._is_within_dir(os.path.realpath(str(scratch_parent)), os.path.realpath(str(h.env.state_dir))))
        self.addCleanup(lambda p=scratch_parent: shutil.rmtree(p, ignore_errors=True))
        scratch_parent.mkdir(mode=0o700, exist_ok=True)

        # Outside directories referenced by symlinks must never be touched.
        outside_target = root / "outside-symlink-target"
        outside_target.mkdir()
        (outside_target / "safe.txt").write_text("safe\n", encoding="utf-8")
        os.utime(outside_target, (old_ts, old_ts))

        outside_inner = root / "outside-inner-target"
        outside_inner.mkdir()
        (outside_inner / "inner.txt").write_text("inner-safe\n", encoding="utf-8")

        # 1. Stale real directory (>24h) containing a file and an internal symlink -> removed, internal symlink target untouched.
        stale_dir = scratch_parent / "rev-stale-25h"
        stale_dir.mkdir(mode=0o700)
        (stale_dir / "junk.txt").write_text("old\n", encoding="utf-8")
        os.symlink(str(outside_inner), stale_dir / "escape")
        os.utime(stale_dir, (old_ts, old_ts))

        # 2. Fresh real directory (1h) -> kept.
        fresh_dir = scratch_parent / "rev-fresh-1h"
        fresh_dir.mkdir(mode=0o700)
        (fresh_dir / "keep.txt").write_text("fresh\n", encoding="utf-8")
        os.utime(fresh_dir, (fresh_ts, fresh_ts))

        # 3. Stale regular file (>24h) -> kept (only real directories removed).
        stale_file = scratch_parent / "stale-note.txt"
        stale_file.write_text("note\n", encoding="utf-8")
        os.utime(stale_file, (old_ts, old_ts))

        # 4. Symlink inside review_scratch pointing to an old outside dir -> never followed or removed.
        stale_symlink = scratch_parent / "rev-stale-link"
        os.symlink(str(outside_target), stale_symlink)
        try:
            os.utime(stale_symlink, (old_ts, old_ts), follow_symlinks=False)
        except (NotImplementedError, OSError):
            pass

        infra = _make_fake_runner(h.env)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and (cmd[0] == "git" or cmd[0] == str(h.script)):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=now_ts)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertFalse(stale_dir.exists())
        self.assertEqual((outside_inner / "inner.txt").read_text(encoding="utf-8"), "inner-safe\n")
        self.assertTrue(fresh_dir.is_dir())
        self.assertEqual((fresh_dir / "keep.txt").read_text(encoding="utf-8"), "fresh\n")
        self.assertTrue(stale_file.is_file())
        self.assertTrue(os.path.islink(stale_symlink))
        self.assertEqual((outside_target / "safe.txt").read_text(encoding="utf-8"), "safe\n")

        # Symlinked review_scratch parent itself must never be followed or pruned.
        root2 = self._temp_root()
        git2 = _build_remote_and_registered(root2, branch="workro/impl-prune-symparent")
        h2 = _CloudReviewHarness(root2 / "env", push_url=git2["bare_url"], reg_repo=git2["reg_repo"])
        h2.append_remote_writer(base_sha=git2["base_sha"], tip_sha=git2["tip_sha"], branch=git2["branch"])
        ext_parent = root2 / "external-scratch-parent"
        ext_old = ext_parent / "rev-external-old"
        ext_old.mkdir(parents=True)
        (ext_old / "stay.txt").write_text("stay\n", encoding="utf-8")
        os.utime(ext_old, (old_ts, old_ts))
        sp2 = self._scratch_parent(h2.env.state_dir)
        self.addCleanup(lambda p=sp2: os.path.islink(p) and os.unlink(p))
        os.symlink(str(ext_parent), sp2)
        infra2 = _make_fake_runner(h2.env)
        rec2 = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git2["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res2 = execute_local(rec2, ledger=h2.env.ledger, runner=infra2, config_dir=h2.env.config_dir, now=now_ts)
        self.assertEqual((res2.status, res2.submitted, res2.reason), ("before_submit_point", False, "review_scratch_fetch_failed"))
        self.assertTrue(ext_old.is_dir())
        self.assertEqual((ext_old / "stay.txt").read_text(encoding="utf-8"), "stay\n")

    def test_whole_tree_base_symlink_and_gitlink_refused(self) -> None:
        # 1. Symlink already present at base (unchanged in diff base..tip) must still be refused via whole-tree ls-tree -r.
        root = self._temp_root()
        home_dir = root / "git-home"
        home_dir.mkdir(parents=True, exist_ok=True)
        seed = root / "seed"
        seed.mkdir()
        _run_git(seed, home_dir, "init", "-q")
        (seed / "app.txt").write_text("base\n", encoding="utf-8")
        (seed / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        os.symlink("../../../ledger.jsonl", seed / "base_pwn")
        _run_git(seed, home_dir, "add", "app.txt", "AGENTS.md", "base_pwn")
        _run_git(seed, home_dir, "commit", "-q", "-m", "base with symlink")
        base_sha = _run_git(seed, home_dir, "rev-parse", "HEAD")

        bare = root / "remote.git"
        bare.mkdir()
        _run_git(bare, home_dir, "init", "--bare", "-q")
        _run_git(seed, home_dir, "push", "-q", str(bare), "HEAD:refs/heads/main")

        branch = "workro/impl-base-sym"
        _run_git(seed, home_dir, "checkout", "-q", "-b", branch, base_sha)
        (seed / "app.txt").write_text("only regular file changed\n", encoding="utf-8")
        _run_git(seed, home_dir, "add", "app.txt")
        _run_git(seed, home_dir, "commit", "-q", "-m", "change regular file only")
        tip_sha = _run_git(seed, home_dir, "rev-parse", "HEAD")
        _run_git(seed, home_dir, "push", "-q", str(bare), f"HEAD:refs/heads/{branch}")
        # Confirm base_pwn is NOT part of diff base..tip.
        self.assertEqual(_run_git(seed, home_dir, "diff", "--name-only", f"{base_sha}..{tip_sha}").splitlines(), ["app.txt"])

        reg_repo = root / "registered-repo"
        reg_repo.mkdir()
        _run_git(reg_repo, home_dir, "init", "-q")
        _run_git(reg_repo, home_dir, "fetch", "-q", "--no-tags", str(bare), "refs/heads/main:refs/heads/main")
        _run_git(reg_repo, home_dir, "checkout", "-q", "main")

        h = _CloudReviewHarness(root / "env", push_url=f"file://{bare}", reg_repo=reg_repo)
        h.append_remote_writer(base_sha=base_sha, tip_sha=tip_sha, branch=branch)
        ledger_path = h.env.state_dir / "ledger.jsonl"
        ledger_before = ledger_path.read_bytes()
        infra = _make_fake_runner(h.env)
        ls_tree_cmds: List[List[str]] = []

        def runner_base(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git":
                if "ls-tree" in cmd:
                    ls_tree_cmds.append(cmd)
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if cmd and cmd[0] == str(h.script):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=base_sha),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner_base, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_symlink_rejected"))
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(len(ls_tree_cmds), 1)
        self.assertIn("-r", ls_tree_cmds[0])
        self.assertTrue(ledger_path.read_bytes().startswith(ledger_before))
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

        # 2. Gitlink entries (mode 160000) in the reviewed commit tree (root or nested) must also be refused.
        for gl_path in ("submod", "vendor/submod"):
            with self.subTest(gitlink=gl_path):
                root_gl = self._temp_root()
                git_gl = _build_remote_and_registered(root_gl, branch="workro/impl-gitlink")
                seed_gl: Path = git_gl["seed"]
                _run_git(
                    seed_gl, git_gl["home_dir"],
                    "update-index", "--add", "--cacheinfo", f"160000,{git_gl['base_sha']},{gl_path}",
                )
                _run_git(seed_gl, git_gl["home_dir"], "commit", "-q", "-m", "add gitlink")
                gl_tip = _run_git(seed_gl, git_gl["home_dir"], "rev-parse", "HEAD")
                _run_git(seed_gl, git_gl["home_dir"], "push", "-q", str(git_gl["bare"]), f"HEAD:refs/heads/{git_gl['branch']}")

                h_gl = _CloudReviewHarness(root_gl / "env", push_url=git_gl["bare_url"], reg_repo=git_gl["reg_repo"])
                h_gl.append_remote_writer(base_sha=git_gl["base_sha"], tip_sha=gl_tip, branch=git_gl["branch"])
                infra_gl = _make_fake_runner(h_gl.env)

                def runner_gl(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and (cmd[0] == "git" or cmd[0] == str(h_gl.script)):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra_gl(cmd, cwd=cwd, env=env, timeout=timeout)

                rec_gl = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_gl["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res_gl = execute_local(rec_gl, ledger=h_gl.env.ledger, runner=runner_gl, config_dir=h_gl.env.config_dir, now=1700000100.0)
                self.assertEqual((res_gl.status, res_gl.submitted, res_gl.reason), ("before_submit_point", False, "review_scratch_gitlink_rejected"))
                self.assertFalse(h_gl.capture_file.exists())
                self.assertEqual(self._scratch_entries(h_gl.env.state_dir), [])

    def test_tip_sha_mismatch_refused_before_any_fetch(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-prefetch-refuse")
        commit_a = git_info["tip_sha"]
        seed: Path = git_info["seed"]
        (seed / "app.txt").write_text("commit B\n", encoding="utf-8")
        _run_git(seed, git_info["home_dir"], "add", "app.txt")
        _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", "commit B")
        commit_b = _run_git(seed, git_info["home_dir"], "rev-parse", "HEAD")
        _run_git(seed, git_info["home_dir"], "push", "-q", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=commit_a, branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        git_calls: List[List[str]] = []
        fetch_calls: List[List[str]] = []

        def fake_git_runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git":
                git_calls.append(cmd)
                if "fetch" in cmd:
                    fetch_calls.append(cmd)
                raise AssertionError(f"unexpected git invocation before tip_sha refusal: {cmd}")
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"], tip_sha=commit_b),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=fake_git_runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_tip_mismatch"))
        self.assertEqual(fetch_calls, [])
        self.assertEqual(git_calls, [])
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_cleanup_symlink_swap_after_lstat_leaves_outside_mode_unchanged(self) -> None:
        for mode_label in ("rmtree", "prune"):
            with self.subTest(path=mode_label):
                root = self._temp_root()
                state_dir = root / "state"
                state_dir.mkdir(parents=True, mode=0o700)
                scratch_parent = self._scratch_parent(state_dir)
                self.addCleanup(lambda p=scratch_parent: shutil.rmtree(p, ignore_errors=True))
                scratch_parent.mkdir(mode=0o700, exist_ok=True)
                scratch_dir = scratch_parent / "rev-race-1"
                scratch_dir.mkdir(mode=0o700)

                outside = root / "outside-ro"
                outside_sub = outside / "sub"
                outside_sub.mkdir(parents=True)
                (outside_sub / "keep.txt").write_text("intact\n", encoding="utf-8")
                os.chmod(outside_sub, 0o555)
                os.chmod(outside, 0o555)
                self.addCleanup(lambda p=outside_sub: os.path.exists(p) and os.chmod(p, 0o700))
                self.addCleanup(lambda p=outside: os.path.exists(p) and os.chmod(p, 0o700))

                now_ts = 1700000100.0
                if mode_label == "prune":
                    old_ts = now_ts - 90000.0
                    os.utime(scratch_dir, (old_ts, old_ts))

                orig_rmtree = shutil.rmtree
                swapped = False

                def swapping_rmtree(path, *args, **kwargs):
                    nonlocal swapped
                    if not swapped and os.path.abspath(str(path)) == str(scratch_dir):
                        swapped = True
                        os.rmdir(str(scratch_dir))
                        os.symlink(str(outside), str(scratch_dir))
                    return orig_rmtree(path, *args, **kwargs)

                with mock.patch("os.chmod", side_effect=AssertionError("cleanup must never call os.chmod")), \
                        mock.patch("workro.exec_local.shutil.rmtree", side_effect=swapping_rmtree):
                    if mode_label == "rmtree":
                        exec_local._rmtree_scratch(str(scratch_dir), str(state_dir))
                    else:
                        exec_local._prune_stale_review_scratch(str(state_dir), now_ts)

                self.assertTrue(swapped)
                self.assertTrue(os.path.islink(scratch_dir))
                self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o555)
                self.assertEqual(stat.S_IMODE(os.lstat(outside_sub).st_mode), 0o555)
                self.assertEqual((outside_sub / "keep.txt").read_text(encoding="utf-8"), "intact\n")

                # Read-only subdir inside a real scratch dir must also never trigger os.chmod during cleanup.
                scratch_parent.mkdir(mode=0o700, exist_ok=True)
                ro_scratch = scratch_parent / "rev-ro-1"
                ro_sub = ro_scratch / "sub"
                ro_sub.mkdir(parents=True, mode=0o700)
                (ro_sub / "locked.txt").write_text("locked\n", encoding="utf-8")
                os.chmod(ro_sub, 0o555)
                self.addCleanup(lambda p=ro_sub: os.path.exists(p) and os.chmod(p, 0o700))
                if mode_label == "prune":
                    os.utime(ro_scratch, (now_ts - 90000.0, now_ts - 90000.0))
                with mock.patch("os.chmod", side_effect=AssertionError("cleanup must never call os.chmod")):
                    if mode_label == "rmtree":
                        exec_local._rmtree_scratch(str(ro_scratch), str(state_dir))
                    else:
                        exec_local._prune_stale_review_scratch(str(state_dir), now_ts)

    def test_scratch_diff_digest_git_uses_isolated_env_without_driver_marker(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-diff-env")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        diff_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]], Optional[float]]] = []

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git" and "diff" in cmd:
                diff_calls.append((cmd, cwd, dict(env) if env is not None else None, timeout))
            if cmd and (cmd[0] == str(h.script) or cmd[0] == "git"):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        with mock.patch.dict(os.environ, {"WORKRO_LOCAL_KEEP_MARKER": "driver-only"}):
            res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertEqual(len(diff_calls), 1)
        cmd, cwd, env, timeout = diff_calls[0]
        self.assertIsNotNone(timeout)
        self.assertIsNotNone(env)
        self.assertNotIn("WORKRO_LOCAL_KEEP_MARKER", env)
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "protocol.ext.allow")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "never")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], os.devnull)
        scratch_parent = os.path.realpath(str(self._scratch_parent(h.env.state_dir, reg_repo=git_info["reg_repo"])))
        self.assertTrue(os.path.realpath(env["GIT_CEILING_DIRECTORIES"]).startswith(scratch_parent + os.sep))
        self.assertIsNotNone(cwd)
        self.assertTrue(os.path.realpath(cwd).startswith(scratch_parent + os.sep))
        expected_hooks_pair = ["-c", f"core.hooksPath={os.devnull}"]
        self.assertTrue(any(cmd[i : i + 2] == expected_hooks_pair for i in range(len(cmd) - 1)), cmd)

    def test_scratch_fetch_prevents_maintenance_lock_race(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root)
        reg_repo = git_info["reg_repo"]
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=reg_repo)
        state_dir = str(h.env.state_dir)
        self._scratch_parent(h.env.state_dir, reg_repo=reg_repo)
        cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
        real_lstat = os.lstat
        maintenance_lock = None

        def runner(argv, **kwargs):
            nonlocal maintenance_lock
            if "fetch" not in argv or "--no-auto-gc" in argv:
                return default_runner(argv, **kwargs)
            separator = argv.index("--")
            result = default_runner([*argv[:separator], "--no-auto-gc", *argv[separator:]], **kwargs)
            if result.returncode == 0:
                repo = Path(argv[argv.index("-C") + 1])
                maintenance_lock = repo / ".git" / "objects" / "maintenance.lock"
                maintenance_lock.touch()
            return result

        def lstat_after_walk(path, *args, **kwargs):
            if maintenance_lock is not None and path == str(maintenance_lock):
                maintenance_lock.unlink()
            return real_lstat(path, *args, **kwargs)

        with mock.patch("workro.exec_local.os.lstat", side_effect=lstat_after_walk):
            scratch_root, scratch_repo, reason = exec_local._materialize_review_scratch(
                state_dir, cfg, "owner/demo-repo", str(reg_repo), git_info["branch"],
                git_info["tip_sha"], runner, 30,
            )
        self.assertIsNone(reason)
        self.assertIsNotNone(scratch_root)
        self.assertIsNotNone(scratch_repo)

    def test_scratch_fetch_resets_rlimit_fsize_before_post_fetch_git(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-fsize-reset")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        fsize_reads: List[Optional[int]] = []
        orig_get = exec_local._FETCH_RLIMIT_FSIZE.get

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git":
                fsize_reads.append(orig_get())
            if cmd and (cmd[0] == str(h.script) or cmd[0] == "git"):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertIn(exec_local.REVIEW_SCRATCH_MAX_FETCH_BYTES, fsize_reads[:2])
        self.assertIsNone(fsize_reads[-1])
        self.assertTrue(all(v is None for v in fsize_reads[2:]))

    def test_scratch_review_isolates_git_config_and_blocks_global_filter(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-filter")
        seed: Path = git_info["seed"]
        (seed / ".gitattributes").write_text("* filter=workrotrap\n", encoding="utf-8")
        (seed / "app.txt").write_text("filtered tip\n", encoding="utf-8")
        _run_git(seed, git_info["home_dir"], "add", ".gitattributes", "app.txt")
        _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", "add gitattributes filter")
        tip_sha = _run_git(seed, git_info["home_dir"], "rev-parse", "HEAD")
        _run_git(seed, git_info["home_dir"], "push", "-q", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

        # Operator global git config fixture defining filter.workrotrap.
        op_home = root / "operator-home"
        op_home.mkdir(mode=0o700)
        filter_marker = root / "filter-triggered.txt"
        trap_filter = root / "trap-filter.py"
        trap_filter.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"open({str(filter_marker)!r}, 'a', encoding='utf-8').write('triggered\\n')\n"
            "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
            encoding="utf-8",
        )
        os.chmod(trap_filter, 0o755)
        op_gitconfig = op_home / ".gitconfig"
        op_gitconfig.write_text(
            "[filter \"workrotrap\"]\n"
            f"    clean = {trap_filter} clean\n"
            f"    smudge = {trap_filter} smudge\n"
            "    required = true\n",
            encoding="utf-8",
        )

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "cwd = args[args.index('--cwd') + 1]\n"
            "ff = args[args.index('--findings-file') + 1]\n"
            "subprocess.run(['git', '-C', cwd, 'status', '--porcelain'], check=True, stdout=subprocess.DEVNULL)\n"
            "os.remove(os.path.join(cwd, 'app.txt'))\n"
            "subprocess.run(['git', '-C', cwd, 'checkout', '--', 'app.txt'], check=True, stdout=subprocess.DEVNULL)\n"
            "eff_hooks = subprocess.check_output(['git', '-C', cwd, 'config', '--get', 'core.hooksPath'], text=True).strip()\n"
            "eff_ext = subprocess.check_output(['git', '-C', cwd, 'config', '--get', 'protocol.ext.allow'], text=True).strip()\n"
            f"with open({str(h.capture_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    doc = {k: os.environ.get(k) for k in ("
            "'HOME', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM', "
            "'GIT_NO_LAZY_FETCH', 'GIT_TERMINAL_PROMPT', 'GIT_CEILING_DIRECTORIES', "
            "'GIT_CONFIG_COUNT', 'GIT_CONFIG_KEY_0', 'GIT_CONFIG_VALUE_0', 'GIT_CONFIG_KEY_1', 'GIT_CONFIG_VALUE_1', "
            "'WORKRO_LOCAL_KEEP_MARKER')}\n"
            "    doc['effective_hooks_path'] = eff_hooks\n"
            "    doc['effective_ext_allow'] = eff_ext\n"
            "    json.dump(doc, fh)\n"
            "with open(ff, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'verdict': 'approve'}, fh)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(h.script, 0o755)
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=tip_sha, branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        captured_review_envs: List[Optional[Dict[str, str]]] = []

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == str(h.script):
                captured_review_envs.append(dict(env) if env is not None else None)
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if cmd and cmd[0] == "git":
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        with mock.patch.dict(os.environ, {"HOME": str(op_home), "GIT_CONFIG_GLOBAL": str(op_gitconfig), "WORKRO_LOCAL_KEEP_MARKER": "keep-me"}):
            allowlist_base = {k: os.environ[k] for k in accept._SAFE_VERIFY_ENV_KEYS if k in os.environ}
            res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertEqual(res.status, "completed", res.reason)
        self.assertFalse(filter_marker.exists(), "global git filter must not run during scratch review")
        self.assertEqual(len(captured_review_envs), 1)
        captured_review_env = captured_review_envs[0]
        self.assertIsNotNone(captured_review_env)
        cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
        scratch_parent = os.path.realpath(str(self._scratch_parent(h.env.state_dir)))
        scratch_root_actual = captured_review_env["GIT_CEILING_DIRECTORIES"]
        self.assertEqual(os.path.dirname(scratch_root_actual), scratch_parent)
        self.assertFalse(exec_local._is_within_dir(scratch_root_actual, os.path.realpath(str(h.env.state_dir))))
        expected_review_env = {
            **allowlist_base,
            "HOME": os.path.join(scratch_root_actual, "home"),
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": scratch_root_actual,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull,
            "GIT_CONFIG_KEY_1": "protocol.ext.allow",
            "GIT_CONFIG_VALUE_1": "never",
        }
        self.assertEqual(captured_review_env, expected_review_env)
        self.assertNotIn("WORKRO_LOCAL_KEEP_MARKER", captured_review_env)
        self.assertIsNone(cap["WORKRO_LOCAL_KEEP_MARKER"])
        self.assertEqual(cap["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_SYSTEM"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(cap["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(cap["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(cap["HOME"], os.path.join(scratch_root_actual, "home"))
        self.assertNotEqual(cap["HOME"], str(op_home))
        self.assertEqual(cap["GIT_CEILING_DIRECTORIES"], scratch_root_actual)
        self.assertEqual(cap["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(cap["GIT_CONFIG_KEY_0"], "core.hooksPath")
        self.assertEqual(cap["GIT_CONFIG_VALUE_0"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_KEY_1"], "protocol.ext.allow")
        self.assertEqual(cap["GIT_CONFIG_VALUE_1"], "never")
        self.assertEqual(cap["effective_hooks_path"], os.devnull)
        self.assertEqual(cap["effective_ext_allow"], "never")

        # Local-writer reviews must keep today's environment unchanged.
        root_loc = self._temp_root()
        git_loc = _build_remote_and_registered(root_loc, branch="workro/impl-local-env")
        writer_wt = root_loc / "writer-wt"
        shutil.copytree(git_loc["seed"], writer_wt)
        h_loc = _CloudReviewHarness(root_loc / "env", push_url=git_loc["bare_url"], reg_repo=git_loc["reg_repo"])
        h_loc.script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "ff = args[args.index('--findings-file') + 1]\n"
            f"with open({str(h_loc.capture_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'HOME': os.environ.get('HOME'), 'GIT_CONFIG_GLOBAL': os.environ.get('GIT_CONFIG_GLOBAL'), 'WORKRO_LOCAL_KEEP_MARKER': os.environ.get('WORKRO_LOCAL_KEEP_MARKER')}, fh)\n"
            "with open(ff, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'verdict': 'approve'}, fh)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(h_loc.script, 0o755)
        common = {
            "node": "n-impl-1", "node_type": "implement", "graph": "task-demo-1", "feature": "task-demo-1",
            "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
            "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
            "repo": "owner/demo-repo", "sha": git_loc["base_sha"], "branch": git_loc["branch"], "sample_ref": "ctx_loc_env",
        }
        h_loc.env.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-1"})
        h_loc.env.ledger.append({"type": "submit", "state": "submitted", "status": "submitted", "worktree_path": str(writer_wt), **common})
        h_loc.env.ledger.append({"type": "receipt", "state": "completed", "status": "completed", "exit_code": 0, "commit": git_loc["tip_sha"], "timestamp": 1700000005.0, **common})
        infra_loc = _make_fake_runner(h_loc.env)

        def runner_loc(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and (cmd[0] == "git" or cmd[0] == str(h_loc.script)):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra_loc(cmd, cwd=cwd, env=env, timeout=timeout)

        rec_loc = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_loc["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        with mock.patch.dict(os.environ, {"HOME": str(op_home), "GIT_CONFIG_GLOBAL": str(op_gitconfig), "WORKRO_LOCAL_KEEP_MARKER": "keep-me"}):
            res_loc = execute_local(rec_loc, ledger=h_loc.env.ledger, runner=runner_loc, config_dir=h_loc.env.config_dir, now=1700000100.0)
        self.assertEqual(res_loc.status, "completed", res_loc.reason)
        cap_loc = json.loads(h_loc.capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap_loc["HOME"], str(op_home))
        self.assertEqual(cap_loc["GIT_CONFIG_GLOBAL"], str(op_gitconfig))
        self.assertEqual(cap_loc["WORKRO_LOCAL_KEEP_MARKER"], "keep-me")

    def test_post_checkout_lstat_walk_refuses_planted_worktree_symlink(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-walk-sym")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        infra = _make_fake_runner(h.env)
        planted = False

        def runner(argv, *, cwd=None, env=None, timeout=None):
            nonlocal planted
            cmd = list(argv)
            if cmd and cmd[0] == "git":
                res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if "checkout" in cmd and not planted:
                    planted = True
                    repo_dir = Path(cmd[cmd.index("-C") + 1])
                    os.symlink(str(h.env.state_dir / "ledger.jsonl"), repo_dir / "planted_link")
                return res_cmd
            if cmd and cmd[0] == str(h.script):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        self.assertTrue(planted)
        self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_symlink_rejected"))
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

    def test_scratch_root_outside_state_dir_even_when_tmpdir_inside_state_dir(self) -> None:
        cases = (
            ("inside_state_dir", lambda root, h, git_info: h.env.state_dir / "inner-tmp", 0o700),
            ("equal_reg_repo", lambda root, h, git_info: git_info["reg_repo"], None),
            ("inside_reg_repo", lambda root, h, git_info: git_info["reg_repo"] / "nested-tmp", 0o700),
            ("contains_reg_repo", lambda root, h, git_info: root, None),
            ("world_writable_no_sticky", lambda root, h, git_info: root / "ww-no-sticky", 0o777),
        )
        for label, make_tmp, mode in cases:
            with self.subTest(case=label):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch=f"workro/impl-tmp-{label}")
                reg_repo: Path = git_info["reg_repo"]
                h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=reg_repo)
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
                bad_tmp = make_tmp(root, h, git_info)
                if mode is not None:
                    bad_tmp.mkdir(parents=True, exist_ok=True)
                    os.chmod(bad_tmp, mode)
                    self.addCleanup(lambda p=bad_tmp: p.exists() and os.chmod(p, 0o700))
                reg_status_before = _run_git(reg_repo, git_info["home_dir"], "status", "--porcelain")
                infra = _make_fake_runner(h.env)

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and (cmd[0] == "git" or cmd[0] == str(h.script)):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                with mock.patch.dict(os.environ, {"TMPDIR": str(bad_tmp)}):
                    res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                    self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo=reg_repo), [])
                self.assertEqual(res.status, "completed", res.reason)
                cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
                cwd_real = os.path.realpath(cap["cwd"])
                state_dir_real = os.path.realpath(str(h.env.state_dir))
                reg_repo_real = os.path.realpath(str(reg_repo))
                bad_tmp_real = os.path.realpath(str(bad_tmp))
                self.assertFalse(exec_local._is_within_dir(cwd_real, state_dir_real))
                self.assertFalse(exec_local._is_within_dir(cwd_real, reg_repo_real))
                self.assertFalse(exec_local._is_within_dir(cwd_real, bad_tmp_real))
                self.assertFalse((h.env.state_dir / "review_scratch").exists())
                self.assertEqual(cap["scratch_root_mode"], 0o700)
                self.assertEqual(cap["scratch_parent_mode"], 0o700)
                self.assertEqual(_run_git(reg_repo, git_info["home_dir"], "status", "--porcelain"), reg_status_before)

    def test_oversize_fetch_refused_by_bytes_objects_and_tree_size(self) -> None:
        self.assertEqual(exec_local.REVIEW_SCRATCH_MAX_FETCH_BYTES, 200 * 1024 * 1024)
        self.assertEqual(exec_local.REVIEW_SCRATCH_MAX_FETCH_OBJECTS, 200_000)

        cases = (
            ("pack_or_object_bytes", [os.urandom(4096) for _ in range(5)], {"REVIEW_SCRATCH_MAX_FETCH_BYTES": 12288}, True),
            ("object_count", [b"small\n"], {"REVIEW_SCRATCH_MAX_FETCH_OBJECTS": 2}, False),
            ("zip_bomb_tree_bytes", [b"A" * 131072], {"REVIEW_SCRATCH_MAX_FETCH_BYTES": 49152}, False),
        )
        for label, payloads, overrides, expect_abort_mid_fetch in cases:
            with self.subTest(case=label):
                root = self._temp_root()
                git_info = _build_remote_and_registered(root, branch=f"workro/impl-big-{label}")
                seed: Path = git_info["seed"]
                for idx, payload in enumerate(payloads):
                    name = f"payload_{idx}.bin"
                    (seed / name).write_bytes(payload)
                    _run_git(seed, git_info["home_dir"], "add", name)
                _run_git(seed, git_info["home_dir"], "commit", "-q", "-m", f"add {label}")
                big_tip = _run_git(seed, git_info["home_dir"], "rev-parse", "HEAD")
                _run_git(seed, git_info["home_dir"], "push", "-q", str(git_info["bare"]), f"HEAD:refs/heads/{git_info['branch']}")

                h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=big_tip, branch=git_info["branch"])
                infra = _make_fake_runner(h.env)
                checkout_cmds: List[List[str]] = []
                count_objects_cmds: List[List[str]] = []
                fetch_rcs: List[int] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and cmd[0] == "git":
                        if "checkout" in cmd:
                            checkout_cmds.append(cmd)
                        if "count-objects" in cmd:
                            count_objects_cmds.append(cmd)
                        res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                        if "fetch" in cmd:
                            fetch_rcs.append(res_cmd.returncode)
                        return res_cmd
                    if cmd and cmd[0] == str(h.script):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra(cmd, cwd=cwd, env=env, timeout=timeout)

                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                with mock.patch.multiple(exec_local, **overrides):
                    res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
                self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "review_scratch_fetch_too_large"))
                self.assertEqual(checkout_cmds, [])
                self.assertEqual(len(fetch_rcs), 1)
                if expect_abort_mid_fetch:
                    self.assertNotEqual(fetch_rcs[0], 0, "RLIMIT_FSIZE must abort git fetch mid-transfer")
                    self.assertEqual(count_objects_cmds, [], "RLIMIT_FSIZE must abort fetch mid-transfer before count-objects")
                self.assertFalse(h.capture_file.exists())
                self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo=git_info["reg_repo"]), [])


_SCRATCH_REASONS = ("review_scratch_cleanup_unsupported", "review_scratch_cleanup_refused", "review_scratch_cleanup_failed")


def _frame_depth() -> int:
    f, n = sys._getframe(), 0
    while f is not None:
        n, f = n + 1, f.f_back
    return n


def _make_deep_tree(root: str, depth: int) -> None:
    os.makedirs(os.path.join(root, *(["d"] * depth)), exist_ok=True)


def _rmtree_walk_is_iterative() -> bool:
    """3.13+ and some 3.12 patch releases walk by an explicit stack instead of recursion."""
    walk = getattr(shutil, "_rmtree_safe_fd", None)
    return walk is None or "stack" in inspect.signature(walk).parameters


def _shallow_limit_rmtree(real_rmtree: Any) -> Any:
    """Call the real rmtree under a recursion limit far below the tree depth when the stdlib walk recurses."""
    def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
        _make_deep_tree(str(path), 200)
        if _rmtree_walk_is_iterative():
            raise RecursionError("simulated: this stdlib walks by explicit stack")
        old = sys.getrecursionlimit()
        sys.setrecursionlimit(_frame_depth() + 40)
        try:
            return real_rmtree(path, *args, **kwargs)
        finally:
            sys.setrecursionlimit(old)
    wrapper.avoids_symlink_attacks = True  # type: ignore[attr-defined]
    return wrapper


class _RaisingStderr:
    def write(self, *_a: Any, **_k: Any) -> int:
        raise OSError("stderr closed")

    def flush(self) -> None:
        raise OSError("stderr closed")


class ScratchRemovalTests(unittest.TestCase):
    def _temp_root(self) -> Path:
        raw = tempfile.mkdtemp(prefix="workro-scratch-rm-")
        real = Path(os.path.realpath(raw))
        self.addCleanup(lambda: shutil.rmtree(real, ignore_errors=True))
        return real

    def _private_scratch(self, state_dir: Path) -> Path:
        loc = exec_local._review_scratch_parent(str(state_dir))
        self.assertIsNotNone(loc)
        sp = Path(loc[1])
        self.addCleanup(lambda p=sp: os.path.isdir(p) and not os.path.islink(p) and shutil.rmtree(p, ignore_errors=True))
        sp.mkdir(mode=0o700, exist_ok=True)
        os.chmod(sp, 0o700)
        return sp

    def _state_with_child(self, name: str = "rev-1", *, stale: bool = False, mode: int = 0o700) -> Tuple[Path, Path, Path]:
        root = self._temp_root()
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        sp = self._private_scratch(state_dir)
        child = sp / name
        child.mkdir(mode=mode)
        os.chmod(child, mode)
        (child / "f.txt").write_text("x\n", encoding="utf-8")
        if stale:
            os.utime(child, (1700000100.0 - 90000.0, 1700000100.0 - 90000.0))
        return state_dir, sp, child

    def _run_review(self, *, rmtree: Any = None, stderr: Any = None, stderr_none: bool = False,
                    stdout: Any = None) -> Tuple[Any, List[Dict[str, Any]], bytes, str]:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-scratch-rm")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        loc = exec_local._review_scratch_parent(str(h.env.state_dir), forbidden_roots=(str(git_info["reg_repo"]),))
        self.assertIsNotNone(loc)
        self.addCleanup(lambda p=loc[1]: os.path.isdir(p) and not os.path.islink(p) and shutil.rmtree(p, ignore_errors=True))
        infra = _make_fake_runner(h.env)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and (cmd[0] == "git" or cmd[0] == str(h.script)):
                return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            return infra(cmd, cwd=cwd, env=env, timeout=timeout)

        rec = validate_dispatch(
            _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-1", base_sha=git_info["base_sha"]),
            allowed_models_by_agent=TEST_ALLOWED_MODELS,
        )
        buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch("sys.stderr", None if stderr_none else (stderr if stderr is not None else buf)))
            if stdout is not None:
                stack.enter_context(mock.patch("sys.stdout", stdout))
            if rmtree is not None:
                stack.enter_context(mock.patch("workro.exec_local.shutil.rmtree", rmtree))
            res = execute_local(rec, ledger=h.env.ledger, runner=runner, config_dir=h.env.config_dir, now=1700000100.0)
        ledger_bytes = b"".join(p.read_bytes() for p in Path(h.env.state_dir).rglob("*.jsonl"))
        events = [e for e in h.env.ledger.read_events() if e.get("node") == "n-rev-1" and e.get("type") in ("submit", "receipt")]
        return res, events, ledger_bytes, buf.getvalue()

    @staticmethod
    def _shape(res: Any, events: List[Dict[str, Any]]) -> Tuple[Any, ...]:
        keys = ("type", "state", "status", "exit_code", "reason", "verdict")
        return (res.status, res.submitted, res.reason, tuple(tuple(e.get(k) for k in keys) for e in events))

    @staticmethod
    def _raising_rmtree(exc: BaseException) -> Any:
        def fn(*_a: Any, **_k: Any) -> None:
            raise exc
        fn.avoids_symlink_attacks = True  # type: ignore[attr-defined]
        return fn

    def test_cleanup_refused_when_platform_unsupported(self) -> None:
        state_dir, _sp, child = self._state_with_child(stale=True)
        calls: List[Any] = []
        real = shutil.rmtree

        def spy(path: Any, *a: Any, **k: Any) -> Any:
            calls.append(path)
            return real(path, *a, **k)
        spy.avoids_symlink_attacks = False  # type: ignore[attr-defined]
        buf = io.StringIO()
        with mock.patch("workro.exec_local.shutil.rmtree", spy), mock.patch("sys.stderr", buf):
            self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_unsupported")
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        self.assertEqual(calls, [])
        self.assertTrue((child / "f.txt").is_file())
        self.assertEqual(buf.getvalue(), "review scratch note: review_scratch_cleanup_unsupported\n")

    def test_cleanup_failure_recorded_without_masking_submit(self) -> None:
        ok_res, ok_events, _, _ = self._run_review()
        res, events, _, err = self._run_review(rmtree=self._raising_rmtree(OSError("boom")))
        self.assertEqual(res.status, "completed", res.reason)
        self.assertEqual([e["type"] for e in events], ["submit", "receipt"])
        self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))
        self.assertEqual(err, "review scratch note: review_scratch_cleanup_failed\n")
        # A real per-entry error goes through onerror and is also recorded as failed.
        state_dir, _sp, child = self._state_with_child()
        sub = child / "locked"
        sub.mkdir()
        (sub / "keep.txt").write_text("k\n", encoding="utf-8")
        os.chmod(sub, 0o500)
        self.addCleanup(lambda p=sub: os.path.exists(p) and os.chmod(p, 0o700))
        self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_failed")
        self.assertTrue((sub / "keep.txt").is_file())

    def test_cleanup_failure_does_not_change_review_outcome(self) -> None:
        ok_res, ok_events, _, _ = self._run_review()
        for exc in (OSError("boom"), MemoryError(), RuntimeError("x")):
            with self.subTest(exc=type(exc).__name__):
                res, events, _, _ = self._run_review(rmtree=self._raising_rmtree(exc))
                self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))

    def test_cleanup_recursion_limit_returns_failed_not_raises(self) -> None:
        real = shutil.rmtree
        state_dir, _sp, child = self._state_with_child()
        with mock.patch("workro.exec_local.shutil.rmtree", _shallow_limit_rmtree(real)):
            self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_failed")
        state_dir2, _sp2, child2 = self._state_with_child(stale=True)
        buf = io.StringIO()
        with mock.patch("workro.exec_local.shutil.rmtree", _shallow_limit_rmtree(real)), mock.patch("sys.stderr", buf):
            exec_local._prune_stale_review_scratch(str(state_dir2), 1700000100.0)
        self.assertEqual(buf.getvalue(), "review scratch note: review_scratch_cleanup_failed\n")
        ok_res, ok_events, _, _ = self._run_review()
        res, events, _, err = self._run_review(rmtree=_shallow_limit_rmtree(real))
        self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))
        self.assertEqual(err, "review scratch note: review_scratch_cleanup_failed\n")

    def test_cleanup_no_marker_or_fd_leak(self) -> None:
        for fn, listdir_allowed in ((exec_local._rmtree_scratch, 0), (exec_local._prune_stale_review_scratch, 1)):
            src = inspect.getsource(fn)
            for banned in ("os.open(", "os.unlink", "os.rmdir", "os.fstat", "dir_fd", ".open(", "write_text", "write_bytes", "touch("):
                self.assertNotIn(banned, src, fn.__name__)
            self.assertIsNone(re.search(r"(?<![\w.])open\(", src), fn.__name__)
            self.assertEqual(src.count("os.listdir"), listdir_allowed, fn.__name__)

        def fd_count() -> int:
            return len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0

        for label, rm in (("real", None), ("raises", self._raising_rmtree(OSError("boom")))):
            with self.subTest(rmtree=label):
                state_dir, sp, child = self._state_with_child(stale=True)
                before_names = set(os.listdir(sp))
                before = fd_count()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch("sys.stderr", io.StringIO()))
                    if rm is not None:
                        stack.enter_context(mock.patch("workro.exec_local.shutil.rmtree", rm))
                    exec_local._rmtree_scratch(str(child), str(state_dir))
                    exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
                self.assertEqual(fd_count(), before)
                self.assertTrue(set(os.listdir(sp)) <= before_names)

    def test_cleanup_parent_check_failure_not_silent(self) -> None:
        state_dir, sp, child = self._state_with_child()
        with mock.patch("workro.exec_local._review_scratch_parent", return_value=None):
            self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_refused")
        os.chmod(sp, 0o755)
        self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_refused")
        os.chmod(sp, 0o700)
        link = sp / "rev-link"
        os.symlink(str(child), str(link))
        self.assertEqual(exec_local._rmtree_scratch(str(link), str(state_dir)), "review_scratch_cleanup_refused")
        self.assertTrue((child / "f.txt").is_file())
        self.assertIsNone(exec_local._rmtree_scratch(str(child), str(state_dir)))
        self.assertFalse(child.exists())

    def test_cleanup_never_passes_ignore_errors(self) -> None:
        calls: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
        real = shutil.rmtree

        def spy(path: Any, *a: Any, **k: Any) -> Any:
            calls.append((a, dict(k)))
            return real(path, *a, **k)
        spy.avoids_symlink_attacks = True  # type: ignore[attr-defined]
        state_dir, sp, child = self._state_with_child()
        stale = sp / "rev-old"
        stale.mkdir(mode=0o700)
        os.utime(stale, (1700000100.0 - 90000.0, 1700000100.0 - 90000.0))
        with mock.patch("workro.exec_local.shutil.rmtree", spy):
            self.assertIsNone(exec_local._rmtree_scratch(str(child), str(state_dir)))
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        self.assertEqual(len(calls), 2)
        self.assertFalse(stale.exists())
        for a, k in calls:
            self.assertFalse(k.get("ignore_errors", False))
            self.assertFalse(bool(a[0]) if a else False)
            self.assertTrue(callable(k.get("onerror")))

    def test_stale_prune_uses_same_rmtree_scratch_gate(self) -> None:
        state_dir, sp, fresh = self._state_with_child(name="rev-fresh")
        stale = sp / "rev-stale"
        stale.mkdir(mode=0o755)
        os.chmod(stale, 0o755)
        os.utime(stale, (1700000100.0 - 90000.0, 1700000100.0 - 90000.0))
        orig = exec_local._rmtree_scratch
        seen: List[str] = []

        def spy(path: str, sd: str, **kw: Any) -> Optional[str]:
            seen.append(path)
            return orig(path, sd, **kw)
        # Unsupported platform: same gate refuses in prune.
        unsupported = mock.MagicMock(avoids_symlink_attacks=False)
        buf = io.StringIO()
        with mock.patch("workro.exec_local.shutil.rmtree", unsupported), mock.patch("sys.stderr", buf):
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        unsupported.assert_not_called()
        self.assertTrue(stale.is_dir())
        self.assertEqual(buf.getvalue(), "review scratch note: review_scratch_cleanup_unsupported\n")
        # Non-private sp: nothing removed.
        os.chmod(sp, 0o755)
        with mock.patch("workro.exec_local._rmtree_scratch", side_effect=spy):
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        self.assertEqual(seen, [])
        self.assertTrue(stale.is_dir())
        # Private sp: stale non-private child removed through the helper; fresh child kept.
        os.chmod(sp, 0o700)
        with mock.patch("workro.exec_local._rmtree_scratch", side_effect=spy):
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        self.assertEqual(seen, [str(stale)])
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.is_dir())

    def test_cleanup_note_on_stderr_not_in_ledger(self) -> None:
        ok_res, ok_events, ok_ledger, ok_err = self._run_review()
        self.assertEqual(ok_err, "")
        res, events, ledger_bytes, err = self._run_review(rmtree=self._raising_rmtree(OSError("boom")))
        self.assertEqual(err, "review scratch note: review_scratch_cleanup_failed\n")
        for reason in _SCRATCH_REASONS:
            self.assertNotIn(reason.encode("utf-8"), ledger_bytes)
            self.assertNotIn(reason, json.dumps(events))
            self.assertNotIn(reason, repr(res))
        res2, events2, _, _ = self._run_review(rmtree=self._raising_rmtree(OSError("boom")), stderr=_RaisingStderr())
        self.assertEqual(self._shape(res2, events2), self._shape(ok_res, ok_events))
        self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))


    def test_cleanup_note_skipped_when_stderr_is_none(self) -> None:
        out = io.StringIO()
        with mock.patch("sys.stderr", None), mock.patch("sys.stdout", out):
            exec_local._scratch_note("review_scratch_cleanup_failed")
        self.assertEqual(out.getvalue(), "")
        ok_res, ok_events, _, _ = self._run_review()
        out2 = io.StringIO()
        res, events, _, _ = self._run_review(rmtree=self._raising_rmtree(OSError("boom")), stderr_none=True, stdout=out2)
        self.assertEqual(out2.getvalue(), "")
        self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))

    def test_cleanup_note_closed_stderr_does_not_escape_finally(self) -> None:
        closed = io.StringIO()
        closed.close()
        with self.assertRaises(ValueError):
            closed.write("x")
        ok_res, ok_events, _, _ = self._run_review()
        res, events, _, _ = self._run_review(rmtree=self._raising_rmtree(OSError("boom")), stderr=closed)
        self.assertEqual([e["type"] for e in events], ["submit", "receipt"])
        self.assertEqual(self._shape(res, events), self._shape(ok_res, ok_events))

    def test_stale_prune_continues_after_first_child_fails(self) -> None:
        state_dir, sp, first = self._state_with_child(name="rev-a", stale=True)
        second = sp / "rev-b"
        second.mkdir(mode=0o700)
        (second / "f.txt").write_text("y\n", encoding="utf-8")
        os.utime(second, (1700000100.0 - 90000.0, 1700000100.0 - 90000.0))
        real = shutil.rmtree
        calls: List[str] = []

        def first_fails(path: Any, *a: Any, **k: Any) -> Any:
            calls.append(str(path))
            if len(calls) == 1:
                raise OSError("boom")
            return real(path, *a, **k)
        first_fails.avoids_symlink_attacks = True  # type: ignore[attr-defined]
        buf = io.StringIO()
        with mock.patch("workro.exec_local.shutil.rmtree", first_fails), mock.patch("sys.stderr", buf):
            exec_local._prune_stale_review_scratch(str(state_dir), 1700000100.0)
        self.assertEqual(sorted(calls), sorted([str(first), str(second)]))
        failed, removed = Path(calls[0]), Path(calls[1])
        self.assertTrue(failed.is_dir())
        self.assertFalse(removed.exists())
        self.assertEqual(buf.getvalue(), "review scratch note: review_scratch_cleanup_failed\n")


if __name__ == "__main__":
    unittest.main()
