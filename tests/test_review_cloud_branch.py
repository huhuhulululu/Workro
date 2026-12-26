"""Tests for accepting remote-written branches without a local worktree (100% offline)."""

from __future__ import annotations

import atexit
import contextlib
import errno
import inspect
import io
import json
import os
from pathlib import Path
import random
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
from workro.exec_local import CommandResult, default_runner
from tests.test_exec_local import _FakeEnv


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
            from tests.test_accept_remote_guard import _high_risk_evidence, _XAI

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
        self.addCleanup(_remove_empty_parent, str(sp))
        return sp

    def _scratch_entries(self, state_dir: Path, reg_repo: Optional[Path] = None) -> List[Path]:
        entries: List[Path] = []
        for sp in (self._scratch_parent(state_dir, reg_repo=reg_repo), state_dir / "review_scratch"):
            if sp.exists() and not sp.is_symlink():
                entries.extend(sorted(sp.iterdir()))
        return entries

    def _assert_refused(self, h, reason, runner=default_runner, *, links=()):
        git = mock.Mock(wraps=runner)
        with mock.patch("workro.accept_core._git_sleep") as pause, \
                mock.patch("workro.accept_remote.run_isolated_capped", wraps=accept.run_isolated_capped) as verify:
            res = h.accept(git)
        verify.assert_not_called()
        self.assertEqual((res.accepted, res.reason), (False, reason))
        self.assertEqual(res.decision["verify_commands_run"], 0)
        self.assertFalse(h.capture_file.exists())
        self.assertEqual(self._scratch_entries(h.env.state_dir, h.reg_repo), list(links))
        if reason == "git_no_answer_fetch":
            self.assertEqual(sum("fetch" in call.args[0] for call in git.call_args_list), 3)
            self.assertEqual(pause.call_args_list, [mock.call(2.0), mock.call(2.0)])
        return res

    def _assert_scratch_error(self, h, reason, runner=default_runner):
        state = str(h.env.state_dir)
        cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
        root, cwd, err = exec_local._materialize_review_scratch(
            state, cfg, "owner/demo-repo", str(h.reg_repo), h.branch, h.tip_sha, runner, 30.0,
        )
        try:
            self.assertEqual((cwd, err), (None, reason))
        finally:
            if root is not None:
                self.assertIsNone(exec_local._rmtree_scratch(root, state, forbidden_roots=(str(h.reg_repo),)))
        self.assertEqual(self._scratch_entries(h.env.state_dir, h.reg_repo), [])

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
                    diff_sha=git_info["expected_diff_sha"],
                )
                scratch_git_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]], Optional[float]]] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    scratch_git_calls.append((cmd, cwd, dict(env) if env is not None else None, timeout))
                    return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                res = h.accept(runner)
                self.assertTrue(res.accepted, res.reason)
                self.assertEqual(res.decision["base_sha"], git_info["base_sha"])
                self.assertEqual(res.decision["tip_sha"], git_info["tip_sha"])
                self.assertEqual(res.decision["diff_sha256"], git_info["expected_diff_sha"])
                self.assertTrue(res.decision["diff_sha256_compared"])
                events = h.env.ledger.read_events()
                accepted = events[-1]
                self.assertEqual(accepted["type"], "accept")
                self.assertEqual(accepted["sha"], git_info["tip_sha"])
                self.assertNotIn("worktree_path", accepted)
                self.assertNotIn("worktree_handle", accepted)
                rev_rec = next(e for e in events if e.get("type") == "receipt" and e.get("node") == "review-0")
                vdoc = json.loads((h.env.state_dir / rev_rec["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(set(vdoc.keys()), set(accept.VERDICT_EXACT_KEYS))
                self.assertEqual(vdoc["repo"], "owner/demo-repo")
                self.assertEqual(vdoc["base"], git_info["base_sha"])
                self.assertEqual(vdoc["tip"], git_info["tip_sha"])
                self.assertEqual(vdoc["diff_sha256"], git_info["expected_diff_sha"])
                self.assertEqual(vdoc["verdict"], "approve")

                dr_doc, _ = workro_dispatch.driver_review(
                    str(h.env.state_dir), "review-0", rev_rec, False,
                    "owner/demo-repo", git_info["base_sha"], git_info["tip_sha"],
                )
                self.assertEqual(dr_doc, vdoc)

                # Verification ran in the scratch clone (outside state_dir and reg_repo, mode 0700) with exact tip and only the single ref fetched.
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
                self.assertEqual(len(scratch_git_calls), 10)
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
                self.assertIn("rev-parse", scratch_git_calls[6][0])
                self.assertIn("HEAD^{commit}", scratch_git_calls[6][0])
                self.assertIn("merge-base", scratch_git_calls[7][0])
                self.assertIn("diff", scratch_git_calls[8][0])
                self.assertIn("diff-tree", scratch_git_calls[9][0])
                self.assertEqual(scratch_git_calls[9][0][-2:], [git_info["base_sha"], git_info["tip_sha"]])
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
        checkout_cmds: List[List[str]] = []
        ls_tree_cmds: List[List[str]] = []
        observed_worktree_entries: List[List[str]] = []
        orig_rmtree_scratch = exec_local._rmtree_scratch

        def spy_rmtree_scratch(path: str, state_dir: str, **kwargs) -> Optional[str]:
            repo_dir = Path(path) / "repo"
            if repo_dir.is_dir():
                observed_worktree_entries.append(sorted(p.name for p in repo_dir.iterdir() if p.name != ".git"))
            return orig_rmtree_scratch(path, state_dir, **kwargs)

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if "checkout" in cmd:
                checkout_cmds.append(cmd)
            if "ls-tree" in cmd:
                ls_tree_cmds.append(cmd)
            return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        with mock.patch("workro.exec_local._rmtree_scratch", side_effect=spy_rmtree_scratch):
            self._assert_refused(h, "tip_mismatch", runner)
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
                reason = "git_no_answer_fetch" if case == "missing_branch" else "scratch_unavailable"
                self._assert_refused(h, reason)
                self._assert_scratch_error(h, "review_scratch_fetch_failed")

    def test_timeout_refused_and_scratch_removed(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-timeout")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git" and "fetch" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout or 1.0)
            return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        self._assert_refused(h, "git_no_answer_fetch", runner)
        self._assert_scratch_error(h, "review_scratch_timeout", runner)

    def test_scratch_removed_on_verify_failure(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-revfail")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"], review_rc=4)
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        res = h.accept()
        self.assertEqual((res.accepted, res.reason), (False, "verify_failed"))
        self.assertEqual(res.decision["verify_exit_code"], 4)
        self.assertEqual(res.decision["verify_commands_run"], 1)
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
                    return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                if fail_fetch:
                    res = self._assert_refused(h, "git_no_answer_fetch", runner)
                    self.assertEqual(len(observed_fetch), 3)
                    self._assert_scratch_error(h, "review_scratch_fetch_failed", runner)
                else:
                    res = h.accept(runner)
                    self.assertTrue(res.accepted, res.reason)
                    self.assertEqual(len(observed_fetch), 1)
                    cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
                    self.assertFalse(cap["has_cred_env"])

                for fcmd, fenv in observed_fetch:
                    self.assertIn("protocol.ext.allow=never", fcmd)
                    self.assertIn("credential.https://git.example.com.helper=", fcmd)
                    self.assertIn(f"credential.https://git.example.com.helper={helper_val}", fcmd)
                    self.assertEqual(fenv.get("WORKRO_SYNTH_CRED_FLAG"), passthrough_val)
                    self.assertEqual(fenv.get("GIT_TERMINAL_PROMPT"), "0")

                serialized = [(h.env.state_dir / "ledger.jsonl").read_text(encoding="utf-8"), repr(res)]
                serialized.extend(p.read_text(encoding="utf-8") for p in h.env.state_dir.rglob("*.json"))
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
        git = mock.Mock(side_effect=AssertionError("credential mismatch must precede git"))
        self._assert_refused(h, "scratch_unavailable", git)
        self._assert_scratch_error(h, "push_credential_host_mismatch", git)
        git.assert_not_called()
        self.assertNotIn(helper_val, (h.env.state_dir / "ledger.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(self._scratch_entries(h.env.state_dir), [])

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
                h.script.write_text(
                    "import os, sys\n"
                    "cwd = os.getcwd()\n"
                    f"open({str(attack_marker)!r}, 'w', encoding='utf-8').write('ran\\n')\n"
                    "dirpwn = os.path.join(cwd, 'dirpwn', 'ledger.jsonl')\n"
                    "if os.path.exists(dirpwn):\n"
                    "    open(dirpwn, 'wb').write(b'PWNED\\n')\n"
                    "sys.exit(0)\n",
                    encoding="utf-8",
                )
                h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=sym_tip, branch=git_info["branch"])
                ledger_path = h.env.state_dir / "ledger.jsonl"
                ledger_before = ledger_path.read_bytes()

                checkout_cmds: List[List[str]] = []
                ls_tree_cmds: List[List[str]] = []
                materialized_symlinks: List[Tuple[str, bool]] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    if "checkout" in cmd:
                        checkout_cmds.append(cmd)
                        repo_dir = Path(cmd[cmd.index("-C") + 1])
                        for rel, _ in links:
                            materialized_symlinks.append((rel, os.path.islink(repo_dir / rel)))
                    if "ls-tree" in cmd:
                        ls_tree_cmds.append(cmd)
                    return res_cmd

                self._assert_refused(h, "scratch_unavailable", runner)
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
                self.assertEqual(json.loads(appended[0])["reason"], "remote_accept_scratch_unavailable")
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

    def test_containment_failure_symlink_swap_never_deletes_external_target(self) -> None:
        # Case 1: fake mkdtemp simulates symlink swap pointing at registered repo.
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-swap")
        reg_repo: Path = git_info["reg_repo"]
        reg_head_before = _run_git(reg_repo, git_info["home_dir"], "rev-parse", "HEAD")

        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=reg_repo)
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        orig_mkdtemp = tempfile.mkdtemp
        swapped_paths: List[Path] = []

        self._scratch_parent(h.env.state_dir)

        def fake_mkdtemp_symlink_swap(suffix=None, prefix="rev-", dir=None):
            created = orig_mkdtemp(suffix=suffix, prefix=prefix, dir=dir)
            os.rmdir(created)
            os.symlink(str(reg_repo), created)
            swapped_paths.append(Path(created))
            self.addCleanup(os.unlink, created)
            return created

        with mock.patch("workro.exec_local.tempfile.mkdtemp", side_effect=fake_mkdtemp_symlink_swap):
            self._assert_refused(h, "scratch_unavailable", links=swapped_paths)
        self.assertEqual(len(swapped_paths), 1)
        self.assertTrue(os.path.islink(swapped_paths[0]))
        cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
        with mock.patch("workro.exec_local.tempfile.mkdtemp", return_value=str(swapped_paths[0])):
            self.assertEqual(exec_local._materialize_review_scratch(
                str(h.env.state_dir), cfg, "owner/demo-repo", str(reg_repo), h.branch, h.tip_sha, default_runner, 30.0,
            ), (None, None, "review_scratch_fetch_failed"))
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
        with mock.patch("workro.exec_local.tempfile.mkdtemp", return_value=str(outside_dir)):
            self._assert_refused(h2, "scratch_unavailable")
        self.assertTrue(outside_dir.is_dir())
        self.assertEqual((outside_dir / "keep.txt").read_text(encoding="utf-8"), "must-survive\n")

        # Case 3: direct _materialize_review_scratch returns scratch_root=None on containment failure,
        # and _rmtree_scratch refuses links and directories outside the scratch parent.
        cfg2 = exec_local.load_local_exec_config(config_dir=h2.env.config_dir)
        with mock.patch("workro.exec_local.tempfile.mkdtemp", return_value=str(outside_dir)):
            s_root, s_cwd, s_err = exec_local._materialize_review_scratch(
                str(h2.env.state_dir), cfg2, "owner/demo-repo", str(git2["reg_repo"]),
                git2["branch"], git2["tip_sha"], default_runner, 30.0,
            )
        self.assertEqual((s_root, s_cwd, s_err), (None, None, "review_scratch_fetch_failed"))
        self.assertEqual(exec_local._rmtree_scratch(str(swapped_paths[0]), str(h.env.state_dir)), "review_scratch_cleanup_refused")
        self.assertEqual(exec_local._rmtree_scratch(str(outside_dir), str(h2.env.state_dir)), "review_scratch_cleanup_refused")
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

    def test_symlinked_scratch_parent_skipped_and_refused_if_forced(self) -> None:
        root = self._temp_root()
        first, second = root / "tmp-first", root / "tmp-second"
        first.mkdir()
        second.mkdir()
        git_info = _build_remote_and_registered(root)
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        target = root / "external-scratch-parent"
        old = target / "rev-external-old"
        old.mkdir(parents=True)
        (old / "stay.txt").write_text("stay\n", encoding="utf-8")
        os.utime(old, (1700000100.0 - 90000.0,) * 2)
        os.utime(target, (1700000100.0,) * 2)
        with mock.patch.dict(os.environ, {"TMPDIR": str(first)}), mock.patch("tempfile.gettempdir", return_value=str(second)):
            linked = self._scratch_parent(h.env.state_dir)
            self.assertEqual(linked.parent, first)
            linked.symlink_to(target)
            self.addCleanup(linked.unlink)
            fallback = self._scratch_parent(h.env.state_dir)
            self.assertEqual(fallback.parent, second)
            res = h.accept()
            self.assertTrue(res.accepted, res.reason)
            cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
            self.assertEqual(Path(cap["cwd"]).parent.parent, fallback)
            self.assertEqual(self._scratch_entries(h.env.state_dir), [])
            cfg = exec_local.load_local_exec_config(config_dir=h.env.config_dir)
            with mock.patch.object(exec_local, "_review_scratch_parent", return_value=(str(first), str(linked))):
                result = exec_local._materialize_review_scratch(
                    str(h.env.state_dir), cfg, "owner/demo-repo", str(h.reg_repo), h.branch, h.tip_sha, default_runner, 30.0,
                )
            self.assertEqual(result, (None, None, "review_scratch_fetch_failed"))
            self.assertTrue(linked.is_symlink())
            self.assertEqual(target.stat().st_mtime, 1700000100.0)
            self.assertEqual(list(target.iterdir()), [old])
            self.assertEqual((old / "stay.txt").read_text(encoding="utf-8"), "stay\n")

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
        ls_tree_cmds: List[List[str]] = []

        def runner_base(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if "ls-tree" in cmd:
                ls_tree_cmds.append(cmd)
            return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        self._assert_refused(h, "scratch_unavailable", runner_base)
        self._assert_scratch_error(h, "review_scratch_symlink_rejected")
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
                self._assert_refused(h_gl, "scratch_unavailable")
                self._assert_scratch_error(h_gl, "review_scratch_gitlink_rejected")

    def test_cleanup_symlink_swap_after_lstat_leaves_outside_mode_unchanged(self) -> None:
        root = self._temp_root()
        state_dir = root / "state"
        state_dir.mkdir(parents=True, mode=0o700)
        scratch_parent = self._scratch_parent(state_dir)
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

        orig_rmtree = shutil.rmtree
        swapped = False

        def swapping_rmtree(path, *args, **kwargs):
            nonlocal swapped
            if not swapped and os.path.abspath(str(path)) == str(scratch_dir):
                swapped = True
                os.rmdir(str(scratch_dir))
                os.symlink(str(outside), str(scratch_dir))
                self.addCleanup(scratch_dir.unlink)
            return orig_rmtree(path, *args, **kwargs)

        with mock.patch("os.chmod", side_effect=AssertionError("cleanup must never call os.chmod")), \
                mock.patch("workro.exec_local.shutil.rmtree", side_effect=swapping_rmtree):
            exec_local._rmtree_scratch(str(scratch_dir), str(state_dir))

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
        self.addCleanup(shutil.rmtree, ro_scratch, ignore_errors=True)
        self.addCleanup(lambda p=ro_sub: os.path.exists(p) and os.chmod(p, 0o700))
        with mock.patch("os.chmod", side_effect=AssertionError("cleanup must never call os.chmod")):
            exec_local._rmtree_scratch(str(ro_scratch), str(state_dir))

    def test_scratch_diff_digest_git_uses_isolated_env_without_driver_marker(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-diff-env")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        diff_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]], Optional[float]]] = []

        def runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "git" and "diff-tree" in cmd:
                diff_calls.append((cmd, cwd, dict(env) if env is not None else None, timeout))
            return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.dict(os.environ, {"WORKRO_LOCAL_KEEP_MARKER": "driver-only"}):
            res = h.accept(runner)
        self.assertTrue(res.accepted, res.reason)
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
        try:
            self.assertIsNone(reason)
            self.assertIsNotNone(scratch_root)
            self.assertIsNotNone(scratch_repo)
        finally:
            if scratch_root is not None:
                self.assertIsNone(exec_local._rmtree_scratch(scratch_root, state_dir, forbidden_roots=(str(reg_repo),)))
        self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo), [])

    def test_scratch_fetch_resets_rlimit_fsize_before_post_fetch_git(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-fsize-reset")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        fsize_reads: List[Optional[int]] = []
        orig_get = exec_local._FETCH_RLIMIT_FSIZE.get

        def runner(argv, *, cwd=None, env=None, timeout=None):
            limit = orig_get()
            self.assertEqual(limit, exec_local.REVIEW_SCRATCH_MAX_FETCH_BYTES if "fetch" in argv else None)
            fsize_reads.append(limit)
            return default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        res = h.accept(runner)
        self.assertTrue(res.accepted, res.reason)
        self.assertIn(exec_local.REVIEW_SCRATCH_MAX_FETCH_BYTES, fsize_reads[:2])
        self.assertIsNone(fsize_reads[-1])
        self.assertTrue(all(v is None for v in fsize_reads[2:]))
        self.assertEqual(self._scratch_entries(h.env.state_dir, h.reg_repo), [])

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
            "cwd = os.getcwd()\n"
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
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=tip_sha, branch=git_info["branch"])
        with mock.patch.dict(os.environ, {"HOME": str(op_home), "GIT_CONFIG_GLOBAL": str(op_gitconfig), "WORKRO_LOCAL_KEEP_MARKER": "keep-me"}):
            allowlist_base = {k: os.environ[k] for k in accept._SAFE_VERIFY_ENV_KEYS if k in os.environ}
            with mock.patch("workro.accept_remote.run_isolated_capped", wraps=accept.run_isolated_capped) as verify:
                res = h.accept()
        self.assertTrue(res.accepted, res.reason)
        self.assertFalse(filter_marker.exists(), "global git filter must not run during verification")
        verify.assert_called_once()
        captured_verify_env = verify.call_args.kwargs["env"]
        self.assertIsNotNone(captured_verify_env)
        cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
        scratch_parent = os.path.realpath(str(self._scratch_parent(h.env.state_dir)))
        scratch_root_actual = captured_verify_env["GIT_CEILING_DIRECTORIES"]
        self.assertEqual(os.path.dirname(scratch_root_actual), scratch_parent)
        self.assertFalse(exec_local._is_within_dir(scratch_root_actual, os.path.realpath(str(h.env.state_dir))))
        expected_verify_env = {
            **allowlist_base,
            "HOME": os.path.join(scratch_root_actual, "verify-home"),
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
        self.assertEqual(captured_verify_env, expected_verify_env)
        self.assertNotIn("WORKRO_LOCAL_KEEP_MARKER", captured_verify_env)
        self.assertIsNone(cap["WORKRO_LOCAL_KEEP_MARKER"])
        self.assertEqual(cap["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_SYSTEM"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(cap["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(cap["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(cap["HOME"], os.path.join(scratch_root_actual, "verify-home"))
        self.assertNotEqual(cap["HOME"], str(op_home))
        self.assertEqual(cap["GIT_CEILING_DIRECTORIES"], scratch_root_actual)
        self.assertEqual(cap["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(cap["GIT_CONFIG_KEY_0"], "core.hooksPath")
        self.assertEqual(cap["GIT_CONFIG_VALUE_0"], os.devnull)
        self.assertEqual(cap["GIT_CONFIG_KEY_1"], "protocol.ext.allow")
        self.assertEqual(cap["GIT_CONFIG_VALUE_1"], "never")
        self.assertEqual(cap["effective_hooks_path"], os.devnull)
        self.assertEqual(cap["effective_ext_allow"], "never")

    def test_post_checkout_lstat_walk_refuses_planted_worktree_symlink(self) -> None:
        root = self._temp_root()
        git_info = _build_remote_and_registered(root, branch="workro/impl-walk-sym")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        planted = False

        def runner(argv, *, cwd=None, env=None, timeout=None):
            nonlocal planted
            cmd = list(argv)
            res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if "checkout" in cmd:
                planted = True
                repo_dir = Path(cmd[cmd.index("-C") + 1])
                os.symlink(str(h.env.state_dir / "ledger.jsonl"), repo_dir / "planted_link")
            return res_cmd

        self._assert_refused(h, "scratch_unavailable", runner)
        self.assertTrue(planted)
        self._assert_scratch_error(h, "review_scratch_symlink_rejected", runner)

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
                with mock.patch.dict(os.environ, {"TMPDIR": str(bad_tmp)}):
                    res = h.accept()
                    self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo=reg_repo), [])
                self.assertTrue(res.accepted, res.reason)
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

        payload_rng = random.Random(42)
        cases = (
            ("pack_or_object_bytes", [payload_rng.randbytes(4096) for _ in range(5)], {"REVIEW_SCRATCH_MAX_FETCH_BYTES": 12288}, True),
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
                checkout_cmds: List[List[str]] = []
                count_objects_cmds: List[List[str]] = []
                fetch_rcs: List[int] = []

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if "checkout" in cmd:
                        checkout_cmds.append(cmd)
                    if "count-objects" in cmd:
                        count_objects_cmds.append(cmd)
                    res_cmd = default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    if "fetch" in cmd:
                        fetch_rcs.append(res_cmd.returncode)
                    return res_cmd

                with mock.patch.multiple(exec_local, **overrides):
                    self._assert_refused(h, "scratch_unavailable", runner)
                    self._assert_scratch_error(h, "review_scratch_fetch_too_large")
                self.assertEqual(checkout_cmds, [])
                self.assertEqual(len(fetch_rcs), 1)
                if expect_abort_mid_fetch:
                    self.assertNotEqual(fetch_rcs[0], 0, "RLIMIT_FSIZE must abort git fetch mid-transfer")
                    self.assertEqual(count_objects_cmds, [], "RLIMIT_FSIZE must abort fetch mid-transfer before count-objects")
                self.assertFalse(h.capture_file.exists())
                self.assertEqual(self._scratch_entries(h.env.state_dir, reg_repo=git_info["reg_repo"]), [])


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
        self.addCleanup(_remove_empty_parent, str(sp))
        sp.mkdir(mode=0o700, exist_ok=True)
        os.chmod(sp, 0o700)
        return sp

    def _state_with_child(self) -> Tuple[Path, Path, Path]:
        root = self._temp_root()
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        sp = self._private_scratch(state_dir)
        child = sp / "rev-1"
        child.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, child, ignore_errors=True)
        (child / "f.txt").write_text("x\n", encoding="utf-8")
        return state_dir, sp, child

    def _run_accept(self, rmtree=None):
        root = self._temp_root()
        stamp = "2025-01-01T00:00:00Z"
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}):
            git_info = _build_remote_and_registered(root, branch="workro/impl-scratch-rm")
        h = _CloudReviewHarness(root / "env", push_url=git_info["bare_url"], reg_repo=git_info["reg_repo"])
        h.append_remote_writer(base_sha=git_info["base_sha"], tip_sha=git_info["tip_sha"], branch=git_info["branch"])
        sp = self._private_scratch(h.env.state_dir)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(shutil, "rmtree", rmtree or shutil.rmtree):
            res = h.accept()
        self.assertTrue(res.accepted, res.reason)
        cap = json.loads(h.capture_file.read_text(encoding="utf-8"))
        child = Path(cap["cwd"]).parent
        self.assertEqual(child.parent, sp)
        self.addCleanup(exec_local._rmtree_scratch, str(child), str(h.env.state_dir))
        self.assertEqual(list(sp.iterdir()), [child] if rmtree is not None else [])
        self.assertEqual(h.env.ledger.read_events()[-1]["type"], "accept")
        self.assertEqual(err.getvalue(), "")
        return res, (h.env.state_dir / "ledger.jsonl").read_bytes()

    @staticmethod
    def _raising_rmtree(exc: BaseException) -> Any:
        def fn(*_a: Any, **_k: Any) -> None:
            raise exc
        fn.avoids_symlink_attacks = True  # type: ignore[attr-defined]
        return fn

    def test_cleanup_refused_when_platform_unsupported(self) -> None:
        state_dir, _sp, child = self._state_with_child()
        calls: List[Any] = []
        real = shutil.rmtree

        def spy(path: Any, *a: Any, **k: Any) -> Any:
            calls.append(path)
            return real(path, *a, **k)
        spy.avoids_symlink_attacks = False  # type: ignore[attr-defined]
        buf = io.StringIO()
        with mock.patch("workro.exec_local.shutil.rmtree", spy), mock.patch("sys.stderr", buf):
            self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_unsupported")
        self.assertEqual(calls, [])
        self.assertTrue((child / "f.txt").is_file())
        self.assertEqual(buf.getvalue(), "")

    def test_cleanup_failure_recorded_without_masking_accept(self) -> None:
        self.assertEqual(self._run_accept(self._raising_rmtree(OSError("boom"))), self._run_accept())
        # A real per-entry error goes through onerror and is also recorded as failed.
        state_dir, _sp, child = self._state_with_child()
        sub = child / "locked"
        sub.mkdir()
        (sub / "keep.txt").write_text("k\n", encoding="utf-8")
        os.chmod(sub, 0o500)
        self.addCleanup(lambda p=sub: os.path.exists(p) and os.chmod(p, 0o700))
        self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_failed")
        self.assertTrue((sub / "keep.txt").is_file())

    def test_cleanup_failure_does_not_change_accept_outcome(self) -> None:
        expected = self._run_accept()
        for exc in (OSError("boom"), MemoryError(), RuntimeError("x")):
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(self._run_accept(self._raising_rmtree(exc)), expected)

    def test_cleanup_recursion_limit_returns_failed_not_raises(self) -> None:
        real = shutil.rmtree
        state_dir, _sp, child = self._state_with_child()
        with mock.patch("workro.exec_local.shutil.rmtree", _shallow_limit_rmtree(real)):
            self.assertEqual(exec_local._rmtree_scratch(str(child), str(state_dir)), "review_scratch_cleanup_failed")
        self.assertEqual(self._run_accept(_shallow_limit_rmtree(real)), self._run_accept())

    def test_cleanup_no_marker_or_fd_leak(self) -> None:
        fn = exec_local._rmtree_scratch
        src = inspect.getsource(fn)
        for banned in ("os.open(", "os.unlink", "os.rmdir", "os.fstat", "dir_fd", ".open(", "write_text", "write_bytes", "touch("):
            self.assertNotIn(banned, src, fn.__name__)
        self.assertIsNone(re.search(r"(?<![\w.])open\(", src), fn.__name__)
        self.assertEqual(src.count("os.listdir"), 0, fn.__name__)

        def fd_count() -> int:
            return len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0

        for label, rm in (("real", None), ("raises", self._raising_rmtree(OSError("boom")))):
            with self.subTest(rmtree=label):
                state_dir, sp, child = self._state_with_child()
                before_names = set(os.listdir(sp))
                before = fd_count()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch("sys.stderr", io.StringIO()))
                    if rm is not None:
                        stack.enter_context(mock.patch("workro.exec_local.shutil.rmtree", rm))
                    exec_local._rmtree_scratch(str(child), str(state_dir))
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
        self.addCleanup(link.unlink)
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
        with mock.patch("workro.exec_local.shutil.rmtree", spy):
            self.assertIsNone(exec_local._rmtree_scratch(str(child), str(state_dir)))
        self.assertEqual(len(calls), 1)
        for a, k in calls:
            self.assertFalse(k.get("ignore_errors", False))
            self.assertFalse(bool(a[0]) if a else False)
            self.assertTrue(callable(k.get("onerror")))

    def test_cleanup_silent_and_no_note_in_ledger(self) -> None:
        res, ledger_bytes = self._run_accept(self._raising_rmtree(OSError("boom")))
        self.assertNotIn(b"review_scratch_cleanup", ledger_bytes)
        self.assertNotIn("review_scratch_cleanup", repr(res))
        self.assertEqual((res, ledger_bytes), self._run_accept())


if __name__ == "__main__":
    unittest.main()
