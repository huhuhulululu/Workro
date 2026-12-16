"""Module 1 remote Orca base-branch pin tests.

Proves that:
1. Remote Orca worker-start dispatches (implement, rework, review) pass
   ``--base-branch <eff_base>`` so remote worktrees branch directly from the
   pinned commit even when the parent branch advances.
2. Missing or malformed ``eff_base`` / ``base_sha`` is refused fail-closed with
   zero worker starts and a named reason instead of starting unpinned.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence
import unittest
from unittest.mock import patch

from tests._helpers_remote_dispatch import (
    advance_origin_main,
    git_author_env,
    make_run_git,
    remote_submit_event,
    write_repo_policy,
)
from tests.synthetic_shapes import mail_address
from workro import exec_local, remote_dispatch, rule_bundle
from workro.ledger import Ledger


def _flag_value(argv: Sequence[str], flag: str) -> Optional[str]:
    if flag not in argv:
        return None
    idx = argv.index(flag)
    return argv[idx + 1] if idx + 1 < len(argv) else None


class TestM1RemoteBasePin(unittest.TestCase):
    REPO = "owner/demo-repo"
    REPO_PROJECT_ID = "proj-demo-1"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._td.name))
        self.home_dir = self.root / "home"
        self.home_dir.mkdir(mode=0o700)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir(mode=0o700)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir()
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        self.git_env = git_author_env(
            self.home_dir,
            inherit=os.environ,
            name="Workro Test",
            email="workro-test.invalid",
            include_global_devnull=True,
        )
        self.run_git = make_run_git(self.git_env, self)

        self.run_git(self.repo_dir, "init", "-q", "-b", "main")
        (self.repo_dir / "AGENTS.md").write_text("# Synthetic repo rules\n", encoding="utf-8")
        (self.repo_dir / "src").mkdir()
        (self.repo_dir / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
        self.run_git(self.repo_dir, "add", "AGENTS.md", "src/app.py")
        self.run_git(self.repo_dir, "commit", "-q", "-m", "base commit")
        self.base_sha = self.run_git(self.repo_dir, "rev-parse", "HEAD")
        self.rules_digest = rule_bundle.rules_digest(self.repo_dir)

        proc = subprocess.run(
            ["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare_remote)],
            env=self.git_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.run_git(self.bare_remote, "config", "uploadpack.allowReachableSHA1InWant", "true")
        self.run_git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self._write_config()

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write_config(self, *, orca_base: Optional[str] = None) -> None:
        orca_block: Dict[str, Any] = {
            "enabled": True,
            "command": "orca",
            "environment": "remote-a-env",
            "repo_selectors": {self.REPO: "id:proj-remote-a"},
            "agents": ["codex", "grok"],
            "worker_identity": {"name": "Workro Bot", "email": self.worker_email},
            "poll_interval_s": 5,
            "timeouts": {"submit_s": 15, "poll_s": 5, "collect_s": 60, "release_s": 5},
        }
        if orca_base is not None:
            orca_block["base"] = orca_base
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": orca_block,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        write_repo_policy(self.config_dir, self.REPO, local_only=False, repo_class="normal")

    def _make_record(
        self,
        *,
        agent: str = "codex",
        model: str = "gpt-5.4",
        family: str = "openai",
        node_id: str = "impl-pin-1",
        task_id: str = "task-pin-1",
        attempt_id: int = 1,
        node_type: str = "implement",
        base_sha: Any = None,
        owned_files: Sequence[str] = ("src/app.py",),
    ) -> exec_local.DispatchRecord:
        eff_sha = self.base_sha if base_sha is None else base_sha
        return exec_local.DispatchRecord(
            node_id=node_id,
            task_id=task_id,
            attempt_id=attempt_id,
            lane=f"{agent}-remote",
            agent=agent,
            model=model,
            effort="high",
            account_handle="acct-a1",
            target_repo_key=self.REPO,
            base_sha=eff_sha,
            owned_files=tuple(owned_files),
            spec_text="Bounded synthetic spec for remote Orca base pin",
            node_type=node_type,
            family=family,
            fence=1,
            rules_digest=self.rules_digest,
        )

    def test_remote_orca_worker_start_argv_pins_base_branch_when_parent_moves(self) -> None:
        upstream = self.root / "upstream-advance"
        subprocess.run(
            ["git", "clone", "-q", str(self.bare_remote), str(upstream)],
            env=self.git_env,
            check=True,
        )
        moved_head_sha = advance_origin_main(upstream, self.run_git)
        self.assertNotEqual(moved_head_sha, self.base_sha)

        # Configure mutable branch name "main" in both orca.base and node["base"].
        self._write_config(orca_base="main")

        for idx, (agent, family, model, did) in enumerate((
            ("codex", "openai", "gpt-5.4", "ctx_pin001"),
            ("grok", "xai", "grok-4", "ctx_pin002"),
        ), start=1):
            with self.subTest(agent=agent):
                ledger = Ledger(str(self.root / f"state-impl-{idx}"))
                captured: List[List[str]] = []

                def fake_runner(argv, **kwargs):
                    captured.append(list(argv))
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": did}}), "",
                    )

                rec = self._make_record(
                    agent=agent,
                    family=family,
                    model=model,
                    node_id=f"n-pin-{agent}",
                    task_id=f"t-pin-{agent}",
                )
                res = remote_dispatch.execute_remote(
                    rec,
                    placement="remote-a",
                    ledger=ledger,
                    node={"base": "main"},
                    config_dir=self.config_dir,
                    runner=fake_runner,
                    now=1700001000.0,
                )
                self.assertEqual((res.status, res.submitted), ("submitted", True), res)
                self.assertEqual(len(captured), 1)
                argv = captured[0]
                self.assertEqual(argv[:5], ["orca", "orchestration", "worker-start", "--on", "remote-a-env"])
                self.assertEqual(_flag_value(argv, "--worktree"), "new-child")
                self.assertEqual(_flag_value(argv, "--base-branch"), self.base_sha)

                # Creating a child worktree from the emitted --base-branch lands at self.base_sha,
                # not the moved origin/main head.
                target_ref = _flag_value(argv, "--base-branch") or "HEAD"
                child_wt = self.root / f"child-wt-{agent}"
                self.run_git(upstream, "worktree", "add", "--detach", "-q", str(child_wt), target_ref)
                self.assertEqual(self.run_git(child_wt, "rev-parse", "HEAD"), self.base_sha)
                self.assertFalse((child_wt / "pr48_unrelated.py").exists())

        # Uppercase 40-hex dispatch.base_sha normalizes to lowercase --base-branch.
        ledger_up = Ledger(str(self.root / "state-impl-upper"))
        captured_up: List[List[str]] = []

        def fake_runner_up(argv, **kwargs):
            captured_up.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_pin003"}}), "",
            )

        rec_up = self._make_record(
            node_id="n-pin-upper",
            task_id="t-pin-upper",
            base_sha=self.base_sha.upper(),
        )
        res_up = remote_dispatch.execute_remote(
            rec_up,
            placement="remote-a",
            ledger=ledger_up,
            node={"base": "main"},
            config_dir=self.config_dir,
            runner=fake_runner_up,
            now=1700001005.0,
        )
        self.assertEqual((res_up.status, res_up.submitted), ("submitted", True), res_up)
        self.assertEqual(len(captured_up), 1)
        self.assertEqual(_flag_value(captured_up[0], "--base-branch"), self.base_sha)

    def test_remote_orca_rework_worker_start_argv_pins_rework_base(self) -> None:
        work = self.root / "rework-clone"
        subprocess.run(
            ["git", "clone", "-q", str(self.bare_remote), str(work)],
            env=self.git_env,
            check=True,
        )
        self.run_git(work, "checkout", "-q", "-b", "workro/t-rework-1")
        (work / "src" / "app.py").write_text("print('attempt 1')\n", encoding="utf-8")
        self.run_git(work, "add", "src/app.py")
        self.run_git(work, "commit", "-q", "-m", "attempt 1 commit")
        rework_sha = self.run_git(work, "rev-parse", "HEAD")
        self.run_git(work, "push", "-q", "origin", "HEAD:refs/heads/workro/t-rework-1")
        self.assertNotEqual(rework_sha, self.base_sha)

        ledger = Ledger(str(self.root / "state-rework"))
        ledger.append_many([
            remote_submit_event(
                node="n-rework-1",
                graph="t-rework-1",
                feature="t-rework-1",
                branch="workro/t-rework-1",
                sample_ref="ctx_rw001",
                timestamp=1700001000.0,
                repo=self.REPO,
                sha=self.base_sha,
                placement="remote-a",
                lane="codex-remote",
            ),
            {
                "type": "receipt",
                "node": "n-rework-1",
                "graph": "t-rework-1",
                "feature": "t-rework-1",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "repo": self.REPO,
                "sha": self.base_sha,
                "branch": "workro/t-rework-1",
                "sample_ref": "ctx_rw001",
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "commit": rework_sha,
                "timestamp": 1700001005.0,
            },
            {
                "type": "reject",
                "node": "n-rework-1",
                "graph": "t-rework-1",
                "feature": "t-rework-1",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "commit": rework_sha,
                "reason": "review_rework",
                "timestamp": 1700001010.0,
            },
        ])

        captured: List[List[str]] = []

        def fake_runner(argv, **kwargs):
            captured.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_rw002"}}), "",
            )

        rec = self._make_record(
            node_id="n-rework-1",
            task_id="t-rework-1",
            attempt_id=2,
            base_sha=rework_sha,
        )
        res = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=fake_runner,
            now=1700001020.0,
        )
        self.assertEqual((res.status, res.submitted), ("submitted", True), res)
        self.assertEqual(len(captured), 1)
        self.assertEqual(_flag_value(captured[0], "--base-branch"), rework_sha)

    def test_remote_orca_review_worker_start_argv_pins_base_branch(self) -> None:
        work = self.root / "review-writer-clone"
        subprocess.run(
            ["git", "clone", "-q", str(self.bare_remote), str(work)],
            env=self.git_env,
            check=True,
        )
        self.run_git(work, "checkout", "-q", "-b", "workro/t-rev-writer")
        (work / "src" / "app.py").write_text("print('writer change')\n", encoding="utf-8")
        self.run_git(work, "add", "src/app.py")
        self.run_git(work, "commit", "-q", "-m", "writer change")
        writer_tip = self.run_git(work, "rev-parse", "HEAD")
        self.run_git(work, "push", "-q", "origin", "HEAD:refs/heads/workro/t-rev-writer")

        ledger = Ledger(str(self.root / "state-review"))
        ledger.append_many([
            remote_submit_event(
                node="n-writer-pin",
                graph="t-rev-writer",
                feature="t-rev-writer",
                branch="workro/t-rev-writer",
                sample_ref="ctx_w001",
                timestamp=1700001000.0,
                repo=self.REPO,
                sha=self.base_sha,
                placement="remote-a",
                lane="codex-remote",
            ),
            {
                "type": "receipt",
                "node": "n-writer-pin",
                "graph": "t-rev-writer",
                "feature": "t-rev-writer",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "repo": self.REPO,
                "sha": self.base_sha,
                "branch": "workro/t-rev-writer",
                "sample_ref": "ctx_w001",
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "commit": writer_tip,
                "timestamp": 1700001010.0,
            },
            {"type": "graph_accepted", "node": "n-rev-pin", "writer_node_id": "n-writer-pin"},
        ])

        captured: List[List[str]] = []

        def fake_runner(argv, **kwargs):
            captured.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_rev001"}}), "",
            )

        rec = self._make_record(
            agent="grok",
            model="grok-4",
            family="xai",
            node_id="n-rev-pin",
            task_id="t-rev-writer",
            node_type="review",
            owned_files=(),
        )
        res = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=fake_runner,
            now=1700001020.0,
        )
        self.assertEqual((res.status, res.submitted), ("submitted", True), res)
        self.assertEqual(len(captured), 1)
        self.assertEqual(_flag_value(captured[0], "--base-branch"), self.base_sha)

    def test_missing_or_malformed_eff_base_refuses_with_zero_starts(self) -> None:
        orca_calls: List[List[str]] = []

        def fail_if_started(argv, **kwargs):
            orca_calls.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_unexpected"}}), "",
            )

        # 1. End-to-end dispatch with missing or malformed dispatch.base_sha refuses with zero starts
        #    both when orca.base is unset and when orca.base is configured to mutable "main".
        bad_dispatch_bases_common: Sequence[Any] = (
            None,
            "",
            "deadbeef",
            "a" * 39,
            "a" * 41,
            "main",
            "HEAD",
            "refs/heads/main",
            "0" * 40,
            "g" * 40,
            "a" * 64,
        )
        for cfg_base, cases in (
            (None, (*bad_dispatch_bases_common, f" {self.base_sha}", f"{self.base_sha}\n")),
            ("main", bad_dispatch_bases_common),
        ):
            self._write_config(orca_base=cfg_base)
            for idx, bad_base in enumerate(cases):
                with self.subTest(orca_base=cfg_base, end_to_end_bad_base=bad_base):
                    orca_calls.clear()
                    state_dir = self.root / f"state-e2e-bad-{cfg_base or 'none'}-{idx}"
                    ledger = Ledger(str(state_dir))
                    rec = dataclasses.replace(
                        self._make_record(node_id=f"n-bad-{idx}", task_id=f"t-bad-{idx}"),
                        base_sha=bad_base,
                    )
                    res = remote_dispatch.execute_remote(
                        rec,
                        placement="remote-a",
                        ledger=ledger,
                        config_dir=self.config_dir,
                        runner=fail_if_started,
                        now=1700001100.0,
                    )
                    self.assertEqual(res.status, "rejected")
                    self.assertFalse(res.submitted)
                    self.assertIn(
                        res.reason,
                        ("missing_repo_or_base", "missing_base_sha", "invalid_remote_base", "invalid_base_sha"),
                    )
                    self.assertEqual(orca_calls, [])
                    self.assertEqual(ledger.read_events(), [])
                    self.assertEqual(list(state_dir.rglob("*spec*")), [])
        self._write_config()

        # 2. If eff_base reaching worker-start setup is missing or malformed (e.g. non-40-hex,
        #    branch name, uppercase, all-zero, 64-hex, padded), dispatch refuses with invalid_base_sha
        #    and zero starts instead of starting unpinned.
        malformed_eff_bases: Sequence[Any] = (
            "main",
            "deadbeef",
            "A" * 40,
            "0" * 40,
            "g" * 40,
            "a" * 64,
            f" {self.base_sha}",
            f"{self.base_sha}\n",
        )
        for idx, bad_eff in enumerate(malformed_eff_bases):
            with self.subTest(malformed_eff_base=bad_eff):
                orca_calls.clear()
                state_dir = self.root / f"state-eff-bad-{idx}"
                ledger = Ledger(str(state_dir))
                rec = self._make_record(node_id=f"n-eff-{idx}", task_id=f"t-eff-{idx}")
                with patch.object(
                    remote_dispatch,
                    "_pin_immutable_base",
                    return_value=(bad_eff, rec, None),
                ), patch.object(
                    remote_dispatch,
                    "_verify_orca_base_rules_digest",
                    return_value=(bad_eff, self.rules_digest, None),
                ):
                    res = remote_dispatch.execute_remote(
                        rec,
                        placement="remote-a",
                        ledger=ledger,
                        config_dir=self.config_dir,
                        runner=fail_if_started,
                        now=1700001200.0,
                    )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "invalid_base_sha"))
                self.assertEqual(orca_calls, [])
                self.assertEqual(ledger.read_events(), [])
                self.assertEqual(list(state_dir.rglob("*spec*")), [])

        # 3. Rework path with 64-hex commit SHA (accepted by _valid_sha, invalid for 40-hex --base-branch)
        #    refuses with invalid_base_sha and zero starts.
        sha64 = "a" * 64
        orca_calls.clear()
        ledger_rw64 = Ledger(str(self.root / "state-rw-sha64"))
        ledger_rw64.append_many([
            remote_submit_event(
                node="n-rw64",
                graph="t-rw64",
                feature="t-rw64",
                branch="workro/t-rw64",
                sample_ref="ctx_rw64",
                timestamp=1700001000.0,
                repo=self.REPO,
                sha=self.base_sha,
                placement="remote-a",
                lane="codex-remote",
            ),
            {
                "type": "receipt",
                "node": "n-rw64",
                "graph": "t-rw64",
                "feature": "t-rw64",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "repo": self.REPO,
                "sha": self.base_sha,
                "branch": "workro/t-rw64",
                "sample_ref": "ctx_rw64",
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "commit": sha64,
                "timestamp": 1700001005.0,
            },
            {
                "type": "reject",
                "node": "n-rw64",
                "graph": "t-rw64",
                "feature": "t-rw64",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "commit": sha64,
                "reason": "review_rework",
                "timestamp": 1700001010.0,
            },
        ])
        rec_rw64 = self._make_record(
            node_id="n-rw64",
            task_id="t-rw64",
            attempt_id=2,
            base_sha=sha64,
        )
        with patch.object(
            remote_dispatch,
            "_verify_orca_base_rules_digest",
            return_value=(sha64, self.rules_digest, None),
        ):
            res_rw64 = remote_dispatch.execute_remote(
                rec_rw64,
                placement="remote-a",
                ledger=ledger_rw64,
                config_dir=self.config_dir,
                runner=fail_if_started,
                now=1700001210.0,
            )
        self.assertEqual((res_rw64.status, res_rw64.submitted, res_rw64.reason), ("rejected", False, "invalid_base_sha"))
        self.assertEqual(orca_calls, [])


if __name__ == "__main__":
    unittest.main()
