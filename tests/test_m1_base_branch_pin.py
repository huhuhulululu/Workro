"""Module 1 base-branch pin tests: local and remote Orca worker-start argv pinning.

Proves that:
1. Local (`orca_probe` / `exec_local_worker`) and remote (`orca_remote`) worker-start
   argvs carry `--base-branch <base_sha>` for `new-top-level` and `new-child` starts.
2. Missing or malformed (short, uppercase, non-hex, branch-name, padded) `base_sha`
   is refused fail-closed with zero worker starts.
3. Advancing the parent branch after recording `base_sha` no longer shifts a newly
   created child worktree's HEAD because the worker-start argv pins the commit SHA.
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Sequence

from tests._helpers_accept_exec import (
    E_BASE_SHA as BASE_SHA,
    SYNTH_PROJECT_ID,
    _make_fake_runner,
    _make_valid_dispatch,
    fake_env,
    run_exec,
)
from tests.synthetic_shapes import mail_address
from workro import exec_local, exec_local_worker, orca_probe, orca_remote


_ALT_BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
_BAD_BASE_SHAS: Sequence[Any] = (
    "",
    "deadbeef",
    "a" * 39,
    "a" * 41,
    "A" * 40,
    "0123456789ABCDEF0123456789abcdef01234567",
    "g" * 40,
    "main",
    "HEAD",
    "refs/heads/main",
    f" {_ALT_BASE_SHA}",
    f"{_ALT_BASE_SHA}\n",
    12345,
)


def _valid_remote_cfg() -> orca_remote.OrcaRemoteConfig:
    cfg, err = orca_remote.parse_orca_remote_config({
        "enabled": True,
        "command": "orca",
        "environment": "remote-a-env",
        "repo_selectors": {"org-x/repo-y": "id:proj-remote-1"},
        "agents": ["codex", "grok"],
        "worker_identity": {
            "name": "Workro Bot",
            "email": mail_address("workro-bot", "example.invalid"),
        },
        "poll_interval_s": 5,
    })
    assert err is None and cfg is not None, f"unexpected config error: {err}"
    return cfg


def _flag_value(argv: Sequence[str], flag: str) -> Optional[str]:
    if flag not in argv:
        return None
    idx = argv.index(flag)
    return argv[idx + 1] if idx + 1 < len(argv) else None


def _git_env(home_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "Workro Test"
    env["GIT_AUTHOR_EMAIL"] = "workro-test.invalid"
    env["GIT_COMMITTER_NAME"] = "Workro Test"
    env["GIT_COMMITTER_EMAIL"] = "workro-test.invalid"
    return env


def _run_git(repo: Path, env: Dict[str, str], *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class TestM1BaseBranchPin(unittest.TestCase):
    def test_local_orca_probe_contract_and_argv_carry_base_branch_for_both_modes(self) -> None:
        self.assertIn("--base-branch", orca_probe.REQUIRED_WORKER_START_FLAGS)
        self.assertIn("--base-branch", orca_probe.ALL_WORKER_START_FLAGS)

        for mode in ("new-top-level", "new-child"):
            with self.subTest(worktree_mode=mode):
                argv = orca_probe.build_worker_start_argv(
                    "orca",
                    repo_selector="id:proj_synth_1",
                    agent="codex",
                    model="gpt-5.4",
                    spec_file="/tmp/synth.spec.txt",
                    base_sha=_ALT_BASE_SHA,
                    worktree_mode=mode,
                )
                self.assertIn("--base-branch", argv)
                self.assertEqual(_flag_value(argv, "--worktree"), mode)
                self.assertEqual(_flag_value(argv, "--base-branch"), _ALT_BASE_SHA)
                parsed, err = orca_probe.validate_worker_start_argv(argv)
                self.assertIsNone(err)
                assert parsed is not None
                self.assertEqual(parsed["--base-branch"], _ALT_BASE_SHA)
                self.assertEqual(parsed["--worktree"], mode)

        # Probe fails closed when Orca --help lacks --base-branch.
        flags_without_base = [f for f in orca_probe.REQUIRED_WORKER_START_FLAGS if f != "--base-branch"]

        def runner_missing_flag(argv: Sequence[str], *, cwd=None, env=None, timeout=None):
            if list(argv)[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                return (0, orca_probe.build_fake_worker_start_help(flags=flags_without_base), "")
            return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_synth_1"}]), "")

        probe = orca_probe.probe_orca_contract(
            runner=runner_missing_flag,
            required_agents=("codex",),
            required_repo_selectors=("id:proj_synth_1",),
        )
        self.assertFalse(probe.ok)
        self.assertEqual(probe.missing_item, "flag:--base-branch")

    def test_local_orca_probe_refuses_missing_or_malformed_base_sha(self) -> None:
        with self.assertRaises(TypeError):
            orca_probe.build_worker_start_argv(  # type: ignore[call-arg]
                "orca",
                repo_selector="id:proj_synth_1",
                agent="codex",
                model="gpt-5.4",
                spec_file="/tmp/synth.spec.txt",
            )

        for bad_sha in (None, *_BAD_BASE_SHAS):
            with self.subTest(bad_sha=bad_sha):
                with self.assertRaises(ValueError):
                    orca_probe.build_worker_start_argv(
                        "orca",
                        repo_selector="id:proj_synth_1",
                        agent="codex",
                        model="gpt-5.4",
                        spec_file="/tmp/synth.spec.txt",
                        base_sha=bad_sha,  # type: ignore[arg-type]
                    )

        # Missing --base-branch fails argv validation.
        argv_missing_base = [
            "orca", "orchestration", "worker-start",
            "--environment", "local",
            "--worktree", "new-top-level",
            "--repo", "id:proj_synth_1",
            "--agent", "codex",
            "--model", "gpt-5.4",
            "--spec-file", "/tmp/synth.spec.txt",
        ]
        parsed, err = orca_probe.validate_worker_start_argv(argv_missing_base)
        self.assertIsNone(parsed)
        self.assertEqual(err, "missing_required_arg")

        # Malformed --base-branch fails argv validation.
        for bad_val in ("", "deadbeef", "A" * 40, "main", "refs/heads/main"):
            with self.subTest(validate_bad=bad_val):
                bad_argv = argv_missing_base + ["--base-branch", bad_val]
                parsed2, err2 = orca_probe.validate_worker_start_argv(bad_argv)
                self.assertIsNone(parsed2)
                self.assertEqual(err2, "invalid_arguments")

    def test_remote_orca_worker_start_argv_pins_base_sha_and_rejects_malformed(self) -> None:
        cfg = _valid_remote_cfg()

        argv = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="codex",
            task_title="workro:task-1:node-1:a1",
            spec_file="/tmp/spec.md",
            model="gpt-5.4",
            base_sha=_ALT_BASE_SHA,
        )
        self.assertEqual(
            argv,
            [
                "orca", "orchestration", "worker-start",
                "--on", "remote-a-env",
                "--worktree", "new-child",
                "--base-branch", _ALT_BASE_SHA,
                "--repo", "id:proj-remote-1",
                "--agent", "codex",
                "--model", "gpt-5.4",
                "--task-title", "workro:task-1:node-1:a1",
                "--spec-file", "/tmp/spec.md",
                "--json",
            ],
        )

        argv_no_model = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="grok",
            task_title="workro:task-1:node-1:a1",
            spec_file="/tmp/spec.md",
            base_sha=_ALT_BASE_SHA,
        )
        self.assertNotIn("--model", argv_no_model)
        self.assertEqual(_flag_value(argv_no_model, "--base-branch"), _ALT_BASE_SHA)

        # Existing callers passing no base_sha (None) keep working unchanged.
        argv_legacy = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="codex",
            task_title="workro:task-1:node-1:a1",
            spec_file="/tmp/spec.md",
        )
        self.assertNotIn("--base-branch", argv_legacy)

        # Provided but malformed base_sha raises ValueError.
        for bad_sha in _BAD_BASE_SHAS:
            with self.subTest(bad_sha=bad_sha):
                with self.assertRaises(ValueError):
                    orca_remote.build_worker_start_argv(
                        cfg,
                        repo_key="org-x/repo-y",
                        agent="codex",
                        task_title="workro:task-1:node-1:a1",
                        spec_file="/tmp/spec.md",
                        base_sha=bad_sha,  # type: ignore[arg-type]
                    )

    def test_exec_local_worker_passes_base_branch_and_refuses_bad_base_with_zero_starts(self) -> None:
        # Both new-top-level and new-child pass --base-branch <base_sha>.
        for mode in ("new-top-level", "new-child"):
            with self.subTest(worktree_mode=mode), fake_env() as h:
                h.write_exec_config(worktree_selectors={"owner/demo-repo": mode})
                runner = _make_fake_runner(h)
                res = run_exec(h, runner, now=1700000000.0)
                self.assertEqual(res.status, "submitted", res)
                ws_calls = [
                    c["argv"] for c in runner.calls  # type: ignore[attr-defined]
                    if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
                ]
                self.assertEqual(len(ws_calls), 1)
                self.assertEqual(_flag_value(ws_calls[0], "--worktree"), mode)
                self.assertEqual(_flag_value(ws_calls[0], "--base-branch"), BASE_SHA)

        # Missing or malformed base_sha via execute_local refuses with zero starts.
        for bad_sha in (None, "", "deadbeef", "A" * 40, "main"):
            with self.subTest(execute_local_bad_sha=bad_sha), fake_env() as h:
                runner = _make_fake_runner(h)
                res = run_exec(h, runner, now=1700000000.0, base_sha=bad_sha)
                self.assertEqual(res.status, "rejected")
                self.assertFalse(res.submitted)
                self.assertEqual(res.reason, "invalid_base_sha")
                self.assertEqual(runner.calls, [])  # type: ignore[attr-defined]

        # Direct call to _execute_local_orca_worker also refuses missing/malformed base_sha with zero starts.
        for bad_sha in (None, "", "deadbeef", "A" * 40, "main"):
            with self.subTest(direct_worker_bad_sha=bad_sha), fake_env() as h:
                valid_disp = exec_local.validate_dispatch(
                    _make_valid_dispatch(exec_local.LANE_IMPLEMENT),
                    config_dir=h.config_dir,
                )
                bad_disp = replace(valid_disp, base_sha=bad_sha)  # type: ignore[arg-type]
                lanes = exec_local.load_lanes_config(config_dir=h.config_dir)
                cfg = exec_local.load_local_exec_config(config_dir=h.config_dir)
                probe_calls: List[List[str]] = []
                launch_calls: List[List[str]] = []

                def _fail_probe(argv: Sequence[str], *, cwd=None, env=None, timeout=None):
                    probe_calls.append(list(argv))
                    raise AssertionError("probe runner must not be called for invalid base_sha")

                def _fail_launch(argv: Sequence[str], *, cwd=None, env=None, timeout=None):
                    launch_calls.append(list(argv))
                    raise AssertionError("launch runner must not be called for invalid base_sha")

                res = exec_local_worker._execute_local_orca_worker(
                    dispatch=bad_disp,
                    lane_cfg=lanes[exec_local.LANE_IMPLEMENT],
                    cfg=cfg,
                    target_repo_path=str(h.repo_dir),
                    state_dir=str(h.state_dir),
                    ledger=h.ledger,
                    runner=_fail_probe,
                    launch_runner=_fail_launch,
                    saturation={"ok": True, "state": "enough"},
                    ts=1700000000.0,
                    timeout_s=30.0,
                )
                self.assertEqual(res.status, "rejected")
                self.assertFalse(res.submitted)
                self.assertFalse(res.retryable)
                self.assertEqual(res.reason, "invalid_base_sha")
                self.assertEqual(probe_calls, [])
                self.assertEqual(launch_calls, [])

        # Local Orca --help without --base-branch refuses before any start.
        with fake_env() as h:
            help_no_base = orca_probe.build_fake_worker_start_help(
                flags=[f for f in orca_probe.REQUIRED_WORKER_START_FLAGS if f != "--base-branch"]
            )
            runner = _make_fake_runner(h, probe_help_out=help_no_base)
            res = run_exec(h, runner, now=1700000000.0)
            self.assertEqual(res.status, "before_submit_point")
            self.assertFalse(res.submitted)
            self.assertEqual(res.reason, "orca_probe_failed:flag:--base-branch")
            ws_calls = [
                c["argv"] for c in runner.calls  # type: ignore[attr-defined]
                if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
            ]
            self.assertEqual(ws_calls, [])

    def test_moved_parent_branch_does_not_shift_pinned_child_worktree_base(self) -> None:
        with tempfile.TemporaryDirectory() as raw_td:
            root = Path(os.path.realpath(raw_td))
            home_dir = root / "home"
            home_dir.mkdir(mode=0o700)
            git_env = _git_env(home_dir)

            # Real git repo where parent advances after pinned base_sha is recorded.
            parent_repo = root / "parent-repo"
            parent_repo.mkdir()
            _run_git(parent_repo, git_env, "init", "-q", "-b", "main")
            (parent_repo / "AGENTS.md").write_text("# Synthetic repo rules\n", encoding="utf-8")
            (parent_repo / "app.txt").write_text("base version\n", encoding="utf-8")
            _run_git(parent_repo, git_env, "add", "AGENTS.md", "app.txt")
            _run_git(parent_repo, git_env, "commit", "-q", "-m", "base commit")
            pinned_base_sha = _run_git(parent_repo, git_env, "rev-parse", "HEAD")

            # Advance parent main to a newer commit.
            (parent_repo / "parent_moved.txt").write_text("moved parent content\n", encoding="utf-8")
            _run_git(parent_repo, git_env, "add", "parent_moved.txt")
            _run_git(parent_repo, git_env, "commit", "-q", "-m", "advance parent main")
            moved_head_sha = _run_git(parent_repo, git_env, "rev-parse", "HEAD")
            self.assertNotEqual(pinned_base_sha, moved_head_sha)

            # Negative control: without --base-branch, a worktree from parent HEAD lands on moved_head_sha.
            unpinned_wt = root / "wt-unpinned-control"
            _run_git(parent_repo, git_env, "worktree", "add", "--detach", "-q", str(unpinned_wt), "HEAD")
            self.assertEqual(_run_git(unpinned_wt, git_env, "rev-parse", "HEAD"), moved_head_sha)
            self.assertTrue((unpinned_wt / "parent_moved.txt").is_file())

            # Local path (both new-top-level and new-child): fake Orca honors --base-branch (or HEAD if omitted).
            for mode in ("new-top-level", "new-child"):
                with self.subTest(local_mode=mode), fake_env() as h:
                    h.repo_dir = parent_repo
                    h.committed_agents_md = (parent_repo / "AGENTS.md").read_bytes()
                    h.write_exec_config(
                        repos={"owner/demo-repo": str(parent_repo)},
                        worktree_selectors={"owner/demo-repo": mode},
                    )
                    base_runner = _make_fake_runner(h)
                    created_wt = root / f"wt-local-{mode}"
                    captured_argvs: List[List[str]] = []

                    def orca_worktree_runner(argv: Sequence[str], *, cwd=None, env=None, timeout=None):
                        cmd = list(argv)
                        if len(cmd) >= 3 and cmd[0] == "orca" and cmd[1] == "orchestration" and cmd[2] == "worker-start" and "--help" not in cmd:
                            captured_argvs.append(cmd)
                            parsed, err = orca_probe.validate_worker_start_argv(cmd, orca_cmd=cmd[0])
                            if err or parsed is None:
                                return exec_local.CommandResult(1, "", f"error_code={err or 'invalid_arguments'}")
                            target_ref = parsed.get("--base-branch") or "HEAD"
                            _run_git(parent_repo, git_env, "worktree", "add", "--detach", "-q", str(created_wt), target_ref)
                            receipt = orca_probe.format_receipt_line(
                                f"ctx_pin_{mode.replace('-', '_')}",
                                agent=parsed["--agent"],
                                model=parsed["--model"],
                                workspace=f"{SYNTH_PROJECT_ID}::{created_wt}",
                            )
                            return exec_local.CommandResult(0, receipt + "\n", "")
                        return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                    res = run_exec(h, orca_worktree_runner, now=1700000000.0, base_sha=pinned_base_sha)
                    self.assertEqual(res.status, "submitted", res)
                    self.assertEqual(len(captured_argvs), 1)
                    self.assertEqual(_flag_value(captured_argvs[0], "--base-branch"), pinned_base_sha)
                    self.assertEqual(_run_git(created_wt, git_env, "rev-parse", "HEAD"), pinned_base_sha)
                    self.assertNotEqual(_run_git(created_wt, git_env, "rev-parse", "HEAD"), moved_head_sha)
                    self.assertFalse((created_wt / "parent_moved.txt").exists())

            # Remote path: orca_remote.build_worker_start_argv pins --base-branch so moved parent does not shift child.
            remote_cfg = _valid_remote_cfg()
            remote_spec = root / "remote.spec.md"
            remote_spec.write_text("Synthetic remote spec\n", encoding="utf-8")
            remote_argv = orca_remote.build_worker_start_argv(
                remote_cfg,
                repo_key="org-x/repo-y",
                agent="codex",
                task_title="workro:task-pin:node-pin:a1",
                spec_file=str(remote_spec),
                model="gpt-5.4",
                base_sha=pinned_base_sha,
            )
            remote_ref = _flag_value(remote_argv, "--base-branch") or "HEAD"
            self.assertEqual(remote_ref, pinned_base_sha)
            remote_wt = root / "wt-remote-new-child"
            _run_git(parent_repo, git_env, "worktree", "add", "--detach", "-q", str(remote_wt), remote_ref)
            self.assertEqual(_run_git(remote_wt, git_env, "rev-parse", "HEAD"), pinned_base_sha)
            self.assertNotEqual(_run_git(remote_wt, git_env, "rev-parse", "HEAD"), moved_head_sha)
            self.assertFalse((remote_wt / "parent_moved.txt").exists())


if __name__ == "__main__":
    unittest.main()
