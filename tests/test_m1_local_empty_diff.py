"""Regression tests for rejecting local writer results with empty diff (tip == base).

Offline, synthetic fixtures only, Python 3.9+ stdlib unittest.
Uses os.path.realpath on all temporary directories (macOS symlinked temp dir safe).
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Mapping, Optional, Sequence

from workro import accept, dispatch, exec_local, orca_probe
from workro.exec_local import CommandResult, LANE_IMPLEMENT, execute_local, record_worker_report
from workro.ledger import Ledger, validate_event
from workro.scheduler import Scheduler

REPO_KEY = "example/synth-repo"
SYNTH_PROJECT_ID = "proj_m1_edclean_01"
PLAN_SHA256 = "c" * 64


class _LocalWriterFixture:
    """Self-contained synthetic repo, linked worktree, config, and ledger under a realpath temp dir."""

    def __init__(self, root: Path) -> None:
        self.root = Path(os.path.realpath(str(root)))
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.state_dir = self.root / "state"
        self.config_dir = self.root / "config"
        self.repo_dir = self.root / "repos" / "synth-repo"
        self.wt_base = self.root / "worktrees"
        self.bin_dir = self.root / "bin"
        for d in (self.home_dir, self.tmp_dir, self.state_dir, self.config_dir, self.repo_dir, self.wt_base, self.bin_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.tmp_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self._init_repo()
        self._write_configs()
        self.ledger = Ledger(str(self.state_dir))

    def git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "-c", "commit.gpgsign=false", *args],
            env=self.git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def _init_repo(self) -> None:
        self.git(self.repo_dir, "init", "-q", "-b", "main")
        (self.repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        (self.repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "AGENTS.md", "src/app.py")
        self.git(self.repo_dir, "commit", "-qm", "initial base")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD")

    def _write_configs(self) -> None:
        non_repo_script = self.bin_dir / "non-repo.sh"
        non_repo_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(non_repo_script, 0o755)
        (self.config_dir / "lanes.json").write_text(json.dumps({
            "lanes": [
                {
                    "id": LANE_IMPLEMENT,
                    "agent": "codex",
                    "placement": "local",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": ["selector_not_found"],
                },
            ]
        }), encoding="utf-8")
        (self.config_dir / "local-exec.json").write_text(json.dumps({
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_selectors": {REPO_KEY: f"id:{SYNTH_PROJECT_ID}"},
            "entries": {"local_non_repo": str(non_repo_script), "orca_cmd": "orca", "git_cmd": "git"},
        }), encoding="utf-8")
        (self.config_dir / "routing.json").write_text(json.dumps({
            "ratings": [
                {
                    "id": "r-codex", "source": "owner line", "task_type": "implement",
                    "agent": "codex", "family": "openai", "group": "openai",
                    "model": "gpt-5.4", "effort": "high", "priority": 0,
                },
            ],
            "groups": {"openai": ["openai"]},
            "group_members": {"openai": ["acct-a1"]},
        }), encoding="utf-8")
        (self.config_dir / "limits.json").write_text(json.dumps({
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "external_procs": {"value": 12},
        }), encoding="utf-8")

    def make_runner(self, *, dispatch_id: str = "ctx_m1_0001", release_rc: int = 0, stop_rc: int = 0):
        calls: List[List[str]] = []
        created_worktrees: List[Path] = []

        def runner(
            argv: Sequence[str],
            *,
            cwd: Optional[str] = None,
            env: Optional[Mapping[str, str]] = None,
            timeout: Optional[float] = None,
        ) -> CommandResult:
            cmd = list(argv)
            calls.append(cmd)
            if cmd and cmd[0] == "ps":
                out = "100 S python3\n" if "comm=" in " ".join(cmd) else "100 python3 -m unittest\n"
                return CommandResult(returncode=0, stdout=out)
            if len(cmd) >= 3 and cmd[0] == "orca" and cmd[1] == "orchestration":
                subcmd = cmd[2]
                if subcmd == "worker-list":
                    return CommandResult(returncode=0, stdout=json.dumps({"ok": True, "result": {"workers": []}}))
                if subcmd == "worker-start" and "--help" in cmd:
                    return CommandResult(returncode=0, stdout=orca_probe.build_fake_worker_start_help())
                if subcmd == "worker-start":
                    wt = self.wt_base / f"wt-{dispatch_id}-{len(created_worktrees) + 1}"
                    branch = f"orca-wt-{dispatch_id}-{len(created_worktrees) + 1}"
                    self.git(self.repo_dir, "worktree", "add", "-q", "-b", branch, str(wt), self.base_sha)
                    created_worktrees.append(wt)
                    return CommandResult(
                        returncode=0,
                        stdout=f"dispatchId={dispatch_id} state=ready workspace={wt} terminal=term_m1_1\n",
                    )
                if subcmd == "worker-release":
                    return CommandResult(returncode=release_rc, stdout="" if release_rc == 0 else "", stderr="" if release_rc == 0 else "release_err")
                if subcmd == "worker-stop":
                    return CommandResult(returncode=stop_rc, stdout="", stderr="" if stop_rc == 0 else "stop_err")
            if len(cmd) >= 3 and cmd[0] == "orca" and cmd[1] == "repo" and cmd[2] == "list":
                return CommandResult(
                    returncode=0,
                    stdout=orca_probe.build_fake_repo_list_json([
                        {"id": SYNTH_PROJECT_ID, "path": str(self.repo_dir), "displayName": SYNTH_PROJECT_ID}
                    ]),
                )
            if cmd and os.path.basename(cmd[0]) == "git":
                run_env = dict(env) if env is not None else dict(self.git_env)
                run_env.setdefault("HOME", str(self.home_dir))
                run_env.setdefault("TMPDIR", str(self.tmp_dir))
                proc = subprocess.run(cmd, cwd=cwd, env=run_env, capture_output=True, text=True, timeout=timeout)
                return CommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
            raise AssertionError(f"Unexpected external command: {cmd}")

        runner.calls = calls  # type: ignore[attr-defined]
        runner.worktrees = created_worktrees  # type: ignore[attr-defined]
        return runner

    def dispatch_writer(
        self, node_id: str, runner: Any, *, fence: int, task_id: Optional[str] = None, now: float = 1700000001.0,
        owned_files: Sequence[str] = ("src/app.py",),
    ):
        return execute_local(
            {
                "node_id": node_id,
                "task_id": task_id or f"task-{node_id}",
                "attempt_id": 1,
                "lane": LANE_IMPLEMENT,
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account_handle": "acct-a1",
                "target_repo_key": REPO_KEY,
                "base_sha": self.base_sha,
                "owned_files": list(owned_files),
                "spec_text": "Update answer in src/app.py.",
                "fence": fence,
                "risk": "high",
                "branch": f"workro/{node_id}",
            },
            ledger=self.ledger,
            runner=runner,
            config_dir=self.config_dir,
            now=now,
        )


def _git_status_calls(calls: Sequence[Sequence[str]]) -> List[List[str]]:
    return [list(c) for c in calls if c and os.path.basename(c[0]) == "git" and "status" in c]


class TestLocalWriterEmptyDiff(unittest.TestCase):
    def setUp(self) -> None:
        raw_root = tempfile.mkdtemp(prefix="workro-m1-empty-diff-")
        self.root = Path(os.path.realpath(raw_root))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fx = _LocalWriterFixture(self.root)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.fx.home_dir),
                "TMPDIR": str(self.fx.tmp_dir),
                "WORKRO_STATE_DIR": str(self.fx.state_dir),
                "WORKRO_CONFIG_DIR": str(self.fx.config_dir),
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _make_scheduler(self, node_id: str) -> Scheduler:
        return Scheduler(
            [
                {
                    "id": node_id,
                    "type": "implement",
                    "risk": "high",
                    "hard_deps": [],
                    "mainline": "M1#edclean",
                    "repo": REPO_KEY,
                    "owned_files": ["src/app.py"],
                    "source": {"plan_sha256": PLAN_SHA256, "approval": "ok"},
                }
            ],
            self.fx.ledger,
            auto_generate_reviews=True,
        )

    def test_uncommitted_tip_equals_base_recorded_as_failed_empty_diff_without_review(self) -> None:
        """Uncommitted allowed changes are now committed and completed; only a clean worktree is still empty_diff."""
        sched = self._make_scheduler("impl-empty")
        review_ids = [nid for nid, node in sched.nodes.items() if node.get("type") == "review"]
        self.assertGreaterEqual(len(review_ids), 2)

        claim = sched.claim("impl-empty", now=1700000000.0)
        runner = self.fx.make_runner(dispatch_id="ctx_m1_empty_1")
        sub = self.fx.dispatch_writer("impl-empty", runner, fence=claim["fence"], now=1700000001.0)
        self.assertEqual(sub.status, "submitted")
        assert sub.worktree_path is not None

        # Leave edits uncommitted so worktree HEAD still equals dispatch base_sha.
        (Path(sub.worktree_path) / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")

        res = record_worker_report(
            sub,
            {"dispatch_id": sub.dispatch_id, "exit_code": 0},
            ledger=self.fx.ledger,
            runner=runner,
            config_dir=self.fx.config_dir,
            now=1700000010.0,
        )
        self.assertEqual(res.status, "completed")
        self.assertIsNone(res.reason)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.release_status, "released")
        self.assertFalse(res.slot_kept)

        tip = self.fx.git(Path(sub.worktree_path), "rev-parse", "HEAD")
        self.assertNotEqual(tip, self.fx.base_sha)
        events = self.fx.ledger.read_events()
        for ev in events:
            validate_event(ev)
        receipts = [ev for ev in events if ev["type"] == "receipt" and ev.get("node") == "impl-empty"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual((receipts[0]["status"], receipts[0]["state"], receipts[0]["exit_code"]), ("completed", "completed", 0))
        self.assertEqual((receipts[0]["commit"], receipts[0]["sha"]), (tip, self.fx.base_sha))
        self.assertNotIn("reason", receipts[0])
        self.assertEqual(
            [ev["type"] for ev in events if ev.get("node") == "impl-empty"],
            ["claim", "claim", "submit", "receipt", "worker_release"],
        )

        # Reviews become ready as for a writer that committed its own work.
        self.assertTrue(sched._replay_locked()["states"]["impl-empty"]["done"])
        ready_ids = {node["id"] for node in sched.ready(now=1700000011.0)}
        self.assertEqual(
            {sched.nodes[nid].get("review_role") for nid in review_ids if nid in ready_ids},
            {"blind_primary", "blind_secondary"},
        )
        self.assertEqual(
            [sched.nodes[nid].get("review_role") for nid in review_ids if nid not in ready_ids],
            ["security"],
        )

        # Defense-in-depth: accept_worker_result on a clean worktree whose tip == base also rejects as empty_diff.
        clean_wt = self.fx.wt_base / "wt-clean-empty"
        self.fx.git(self.fx.repo_dir, "worktree", "add", "-q", "--detach", str(clean_wt), self.fx.base_sha)
        acc = accept.accept_worker_result(
            ledger=self.fx.ledger,
            worker_path=clean_wt,
            repo=REPO_KEY,
            base_sha=self.fx.base_sha,
            owned_files=["src/app.py"],
            node="impl-empty",
            main_repo_path=self.fx.repo_dir,
            expected_worktree_path=clean_wt,
            expected_tip=self.fx.base_sha,
            readonly=False,
            now=1700000012.0,
        )
        self.assertFalse(acc.ok)
        self.assertEqual(acc.reason, "empty_diff")

    def test_committed_tip_differs_from_base_unchanged_and_unblocks_review(self) -> None:
        sched = self._make_scheduler("impl-ok")
        review_ids = [nid for nid, node in sched.nodes.items() if node.get("type") == "review"]
        self.assertGreaterEqual(len(review_ids), 2)

        claim = sched.claim("impl-ok", now=1700000000.0)
        runner = self.fx.make_runner(dispatch_id="ctx_m1_ok_1")
        sub = self.fx.dispatch_writer("impl-ok", runner, fence=claim["fence"], now=1700000001.0)
        self.assertEqual(sub.status, "submitted")
        assert sub.worktree_path is not None

        wt = Path(sub.worktree_path)
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.fx.git(wt, "add", "src/app.py")
        self.fx.git(wt, "commit", "-qm", "commit change")
        tip_sha = self.fx.git(wt, "rev-parse", "HEAD")
        self.assertNotEqual(tip_sha, self.fx.base_sha)

        # Untracked file left behind must NOT trigger any dirty-worktree check at report time.
        (wt / "scratch-note.txt").write_text("untracked\n", encoding="utf-8")

        res = record_worker_report(
            sub,
            {"dispatch_id": sub.dispatch_id, "exit_code": 0},
            ledger=self.fx.ledger,
            runner=runner,
            config_dir=self.fx.config_dir,
            now=1700000010.0,
        )
        self.assertEqual(res.status, "completed")
        self.assertIsNone(res.reason)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.release_status, "released")
        self.assertFalse(res.slot_kept)

        events = self.fx.ledger.read_events()
        for ev in events:
            validate_event(ev)
        receipts = [ev for ev in events if ev["type"] == "receipt" and ev.get("node") == "impl-ok"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["status"], "completed")
        self.assertEqual(receipts[0]["state"], "completed")
        self.assertEqual(receipts[0]["commit"], tip_sha)
        self.assertEqual(receipts[0]["sha"], self.fx.base_sha)
        self.assertNotIn("reason", receipts[0])

        snap = sched._replay_locked()
        self.assertEqual(snap["states"]["impl-ok"]["status"], "done")
        self.assertTrue(snap["states"]["impl-ok"]["done"])
        ready_ids = {node["id"] for node in sched.ready(now=1700000011.0)}
        self.assertEqual(
            {sched.nodes[nid].get("review_role") for nid in review_ids if nid in ready_ids},
            {"blind_primary", "blind_secondary"},
        )
        self.assertEqual(
            [sched.nodes[nid].get("review_role") for nid in review_ids if nid not in ready_ids],
            ["security"],
        )

        # Scope constraint: no git status check was invoked.
        self.assertEqual(_git_status_calls(runner.calls), [])

    def test_report_node_entry_and_release_failure_preserve_empty_diff(self) -> None:
        # 1. Through dispatch.report_node (normal CLI report entry point).
        sched = self._make_scheduler("impl-cli")
        claim = sched.claim("impl-cli", now=1700000000.0)
        self.fx.ledger.append({
            "type": "route", "node": "impl-cli", "timestamp": 1700000000.5,
            "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high",
            "account": "acct-a1", "family": "openai", "single_legal_candidate": True,
            "reason": "routed", "fence": claim["fence"], "attempt": 1,
        })
        runner = self.fx.make_runner(dispatch_id="ctx_m1_cli_1")
        sub = self.fx.dispatch_writer("impl-cli", runner, fence=claim["fence"], task_id="impl-cli", now=1700000001.0)
        self.assertEqual(sub.status, "submitted")

        report_file = self.root / "report.json"
        report_file.write_text(json.dumps({
            "taskId": "task_m1_cli_1", "dispatchId": sub.dispatch_id, "outcome": "succeeded",
        }), encoding="utf-8")

        def _find_ctx(_events, _ledger, nid):
            return {"item_ref": "impl-cli"}, sched.nodes.get(nid), sched

        orig_rwr = exec_local.record_worker_report

        def _rwr_with_runner(*args, **kwargs):
            kwargs.setdefault("runner", runner)
            kwargs.setdefault("config_dir", self.fx.config_dir)
            return orig_rwr(*args, **kwargs)

        with patch.object(exec_local, "record_worker_report", side_effect=_rwr_with_runner):
            code, payload = dispatch.report_node(
                ledger=self.fx.ledger,
                node_id="impl-cli",
                report_file=str(report_file),
                find_node_context=_find_ctx,
                now=1700000010.0,
            )
        self.assertEqual(code, 1)
        self.assertFalse(payload["reported"])
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["reason"], "empty_diff")

        # 2. If worker-release fails on an empty_diff report, slot stays kept and unknown_submitted is appended.
        runner_rel_fail = self.fx.make_runner(dispatch_id="ctx_m1_relfail_1", release_rc=1, stop_rc=1)
        sub_rf = self.fx.dispatch_writer("impl-relfail", runner_rel_fail, fence=2, now=1700000020.0)
        res_rf = record_worker_report(
            sub_rf,
            {"dispatch_id": sub_rf.dispatch_id, "exit_code": 0},
            ledger=self.fx.ledger,
            runner=runner_rel_fail,
            config_dir=self.fx.config_dir,
            now=1700000025.0,
        )
        self.assertEqual(res_rf.status, "failed")
        self.assertEqual(res_rf.reason, "empty_diff")
        self.assertEqual(res_rf.release_status, "release_failed")
        self.assertTrue(res_rf.slot_kept)
        rf_events = [ev for ev in self.fx.ledger.read_events() if ev.get("node") == "impl-relfail"]
        self.assertEqual([ev["type"] for ev in rf_events], ["claim", "submit", "receipt", "worker_release", "unknown_submitted"])
        self.assertEqual(rf_events[2]["reason"], "empty_diff")
        self.assertEqual(rf_events[2]["status"], "failed")


_COMMIT_MESSAGE = "Commit the local writer changes."


class TestEngineCommit(unittest.TestCase):
    """A local writer that reports success without committing: one engine commit, or a named failure."""

    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-m1-engine-commit-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fx = _LocalWriterFixture(self.root)
        env_patch = patch.dict(os.environ, {
            "HOME": str(self.fx.home_dir), "TMPDIR": str(self.fx.tmp_dir),
            "WORKRO_STATE_DIR": str(self.fx.state_dir), "WORKRO_CONFIG_DIR": str(self.fx.config_dir),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _seed(self, files: Mapping[str, str]) -> None:
        """Commit extra files into the base revision before dispatch."""
        for name, text in files.items():
            path = self.fx.repo_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            self.fx.git(self.fx.repo_dir, "add", "-f", "--", name)
        self.fx.git(self.fx.repo_dir, "commit", "-qm", "seed")
        self.fx.base_sha = self.fx.git(self.fx.repo_dir, "rev-parse", "HEAD")

    def _dispatch(self, node: str = "impl-a", *, owned: Sequence[str] = ("src/**",), **runner_kwargs: Any):
        runner = self.fx.make_runner(dispatch_id=f"ctx_{node.replace('-', '_')}", **runner_kwargs)
        sub = self.fx.dispatch_writer(node, runner, fence=1, owned_files=owned)
        self.assertEqual(sub.status, "submitted")
        return sub, Path(sub.worktree_path), runner

    def _report(self, sub: Any, runner: Any, **kwargs: Any):
        return record_worker_report(
            sub, {"dispatch_id": sub.dispatch_id, "exit_code": 0}, ledger=self.fx.ledger, runner=runner,
            config_dir=self.fx.config_dir, now=1700000010.0, **kwargs,
        )

    def _receipts(self, node: str = "impl-a") -> List[Dict[str, Any]]:
        return [ev for ev in self.fx.ledger.read_events() if ev["type"] == "receipt" and ev.get("node") == node]

    def _commits_after_base(self, wt: Path) -> List[str]:
        return self.fx.git(wt, "rev-list", f"{self.fx.base_sha}..HEAD").split()

    def _tree_diff(self, wt: Path) -> List[str]:
        return self.fx.git(wt, "diff", "--name-status", "--no-renames", self.fx.base_sha, "HEAD").splitlines()

    def _assert_completed(self, res: Any, wt: Path) -> str:
        self.assertEqual((res.status, res.reason, res.exit_code, res.slot_kept), ("completed", None, 0, False))
        commits = self._commits_after_base(wt)
        self.assertEqual(len(commits), 1)
        receipt, = self._receipts()
        self.assertEqual((receipt["status"], receipt["commit"], receipt["exit_code"]), ("completed", commits[0], 0))
        return commits[0]

    def _assert_failed(self, res: Any, wt: Path, reason: str) -> None:
        self.assertEqual((res.status, res.reason, res.exit_code), ("failed", reason, 1))
        self.assertEqual((res.release_status, res.slot_kept), ("released", False))
        self.assertEqual(self._commits_after_base(wt), [])
        self.assertEqual(self.fx.git(wt, "rev-parse", "HEAD"), self.fx.base_sha)
        events = [ev for ev in self.fx.ledger.read_events() if ev.get("node") == "impl-a"]
        for ev in events:
            validate_event(ev)
        self.assertEqual([ev["type"] for ev in events], ["claim", "submit", "receipt", "release", "worker_release"])
        self.assertEqual((events[2]["status"], events[2]["reason"], events[2]["exit_code"]), ("failed", reason, 1))
        self.assertEqual((events[3]["status"], events[3]["reason"]), ("ownership_released", reason))

    def test_added_modified_deleted_become_one_neutral_commit(self) -> None:
        self._seed({"src/old.py": "OLD = 1\n", "src/moved.py": "MOVED = 1\nKEEP = 2\n", "src/pkg": "a file\n"})
        sub, wt, runner = self._dispatch()
        # The index holds a stale version of app.py; the commit must take the worktree bytes.
        (wt / "src/app.py").write_text("stale = 1\n", encoding="utf-8")
        self.fx.git(wt, "add", "src/app.py")
        (wt / "src/app.py").write_bytes(b"def answer():\r\n    return 42\r\n")
        (wt / "src/old.py").unlink()
        self.fx.git(wt, "mv", "src/moved.py", "src/renamed.py")
        (wt / "src/pkg").unlink()
        (wt / "src/pkg").mkdir()
        (wt / "src/pkg/new [1].py").write_text("NEW = 1\n", encoding="utf-8")
        (wt / "src/run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(wt / "src/run.sh", 0o755)
        branch = self.fx.git(wt, "symbolic-ref", "HEAD")

        tip = self._assert_completed(self._report(sub, runner), wt)
        self.assertEqual(self.fx.git(wt, "symbolic-ref", "HEAD"), branch)
        self.assertEqual(self.fx.git(wt, "rev-parse", branch), tip)
        self.assertEqual(self._tree_diff(wt), [
            "M\tsrc/app.py", "D\tsrc/moved.py", "D\tsrc/old.py", "D\tsrc/pkg", "A\tsrc/pkg/new [1].py",
            "A\tsrc/renamed.py", "A\tsrc/run.sh",
        ])
        for name in ("src/app.py", "src/pkg/new [1].py", "src/renamed.py", "src/run.sh"):
            self.assertEqual(
                self.fx.git(wt, "rev-parse", f"HEAD:{name}"), self.fx.git(wt, "hash-object", "--no-filters", "--", name), name,
            )
        self.assertTrue(self.fx.git(wt, "ls-tree", "HEAD", "src/run.sh").startswith("100755 "))
        self.assertEqual(self.fx.git(wt, "status", "--porcelain"), "")
        ident = "Workro <" + "workro" + "@" + "example.invalid" + ">"
        self.assertEqual(self.fx.git(wt, "log", "-1", "--format=%P|%an <%ae>|%cn <%ce>|%B"), f"{self.fx.base_sha}|{ident}|{ident}|{_COMMIT_MESSAGE}")

        # Accept treats it as any completed commit.
        acc = accept.accept_worker_result(
            ledger=self.fx.ledger, worker_path=wt, repo=REPO_KEY, base_sha=self.fx.base_sha, owned_files=["src/**"], node="impl-a",
            main_repo_path=self.fx.repo_dir, expected_worktree_path=wt, expected_tip=tip, readonly=False, now=1700000012.0,
        )
        self.assertNotIn(acc.reason, ("empty_diff", "out_of_scope_change", "dirty_worktree"))

    def test_line_ending_attributes_do_not_change_recorded_bytes(self) -> None:
        self._seed({".gitattributes": "*.py text\n"})
        sub, wt, runner = self._dispatch()
        (wt / "src/app.py").write_bytes(b"A = 1\r\n")
        self._assert_completed(self._report(sub, runner), wt)
        self.assertEqual(
            self.fx.git(wt, "rev-parse", "HEAD:src/app.py"), self.fx.git(wt, "hash-object", "--no-filters", "--", "src/app.py"),
        )

    def test_outside_change_alone_or_mixed_is_not_committed(self) -> None:
        cases = {
            "alone": lambda wt: (wt / "notes.txt").write_text("x\n", encoding="utf-8"),
            "mixed": lambda wt: [(wt / n).write_text("x = 1\n", encoding="utf-8") for n in ("src/app.py", "AGENTS.md")],
            "rename_out": lambda wt: self.fx.git(wt, "mv", "src/app.py", "app.py"),
            "rename_in": lambda wt: self.fx.git(wt, "mv", "AGENTS.md", "src/AGENTS.md"),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.setUp()
                sub, wt, runner = self._dispatch()
                change(wt)
                before = self.fx.git(wt, "status", "--porcelain")
                self._assert_failed(self._report(sub, runner), wt, "uncommitted_outside_scope")
                self.assertEqual(self.fx.git(wt, "status", "--porcelain"), before)

    def test_ignored_files_do_not_count(self) -> None:
        self._seed({".gitignore": "*.log\n"})
        sub, wt, runner = self._dispatch()
        (wt / "src/run.log").write_text("x\n", encoding="utf-8")
        self._assert_failed(self._report(sub, runner), wt, "empty_diff")

        sub, wt, runner = self._dispatch("impl-b")
        (wt / "run.log").write_text("x\n", encoding="utf-8")
        (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
        self.assertEqual(self._report(sub, runner).status, "completed")
        self.assertEqual(self._tree_diff(wt), ["M\tsrc/app.py"])

    def test_clean_tree_is_empty_diff_also_without_owned_list_or_with_uppercase_base(self) -> None:
        sub, wt, runner = self._dispatch()
        shutil.rmtree(self.fx.state_dir / "owned-files")
        self._assert_failed(self._report(replace(sub, base_sha=self.fx.base_sha.upper()), runner), wt, "empty_diff")

    def test_unreadable_state_creates_no_commit(self) -> None:
        def _bad_status(runner: Any, result: Any):
            def wrapped(argv: Sequence[str], **kwargs: Any):
                if "status" in argv:
                    if isinstance(result, Exception):
                        raise result
                    return result
                return runner(argv, **kwargs)
            return wrapped

        for result in (
            CommandResult(128, "", "fatal"), CommandResult(0, " M src/app.py"),
            CommandResult(0, " M src/\ufffd.py\x00"), OSError("gone"), subprocess.TimeoutExpired("git", 1.0),
        ):
            with self.subTest(result=result):
                self.setUp()
                sub, wt, runner = self._dispatch()
                (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
                self._assert_failed(self._report(sub, _bad_status(runner, result)), wt, "worktree_state_unreadable")

    def test_changes_without_readable_owned_list_are_not_committed(self) -> None:
        for content in (None, "not json", "{}", "[1]"):
            with self.subTest(content=content):
                self.setUp()
                sub, wt, runner = self._dispatch()
                stored, = (self.fx.state_dir / "owned-files").rglob("*.json")
                self.assertEqual(stored.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(stored.read_text(encoding="utf-8")), ["src/**"])
                stored.unlink()
                if content is not None:
                    stored.write_text(content, encoding="utf-8")
                (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
                self._assert_failed(self._report(sub, runner), wt, "worktree_state_unreadable")

    def test_commit_that_does_not_land_is_engine_commit_failed(self) -> None:
        def _pretend(runner: Any, step: str):
            return lambda argv, **kw: CommandResult(0, "") if step in argv else runner(argv, **kw)

        for label in ("ref_locked", "detached", "update-ref", "commit-tree"):
            with self.subTest(label):
                self.setUp()
                sub, wt, runner = self._dispatch()
                (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
                if label == "ref_locked":
                    ref = self.fx.git(wt, "symbolic-ref", "HEAD")
                    (self.fx.repo_dir / ".git" / f"{ref}.lock").write_text("", encoding="utf-8")
                elif label == "detached":
                    self.fx.git(wt, "checkout", "-q", "--detach")
                else:
                    runner = _pretend(runner, label)
                self._assert_failed(self._report(sub, runner), wt, "engine_commit_failed")
                self.assertEqual((wt / "src/app.py").read_text(encoding="utf-8"), "x = 1\n")

    def test_commit_with_wrong_parent_is_rolled_back(self) -> None:
        sub, wt, runner = self._dispatch()
        (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")

        def _drop_parent(argv: Sequence[str], **kwargs: Any):
            argv = list(argv)
            if "commit-tree" in argv:
                at = argv.index("-p")
                del argv[at:at + 2]
            return runner(argv, **kwargs)

        self._assert_failed(self._report(sub, _drop_parent), wt, "engine_commit_failed")

    def test_release_failure_keeps_slot_and_failure_reason(self) -> None:
        sub, wt, runner = self._dispatch(release_rc=1, stop_rc=1)
        (wt / "notes.txt").write_text("x\n", encoding="utf-8")
        res = self._report(sub, runner)
        self.assertEqual((res.status, res.reason), ("failed", "uncommitted_outside_scope"))
        self.assertEqual((res.release_status, res.slot_kept), ("release_failed", True))
        events = [ev for ev in self.fx.ledger.read_events() if ev.get("node") == "impl-a"]
        self.assertEqual([ev["type"] for ev in events], ["claim", "submit", "receipt", "worker_release", "unknown_submitted"])
        self.assertEqual(events[2]["reason"], "uncommitted_outside_scope")

    def test_hooks_and_configured_programs_do_not_run_and_nothing_is_pushed(self) -> None:
        self._seed({".gitattributes": "*.py filter=trace diff=trace\n"})
        sub, wt, runner = self._dispatch()
        traces = self.root / "traces"
        traces.mkdir()

        def _script(path: Path, name: str) -> str:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!/bin/sh\necho ran >> '{traces / name}'\ncat\n", encoding="utf-8")
            os.chmod(path, 0o755)
            return str(path)

        hook_names = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit", "reference-transaction", "post-index-change", "pre-push")
        remote = self.root / "remote.git"
        self.fx.git(self.fx.repo_dir, "init", "-q", "--bare", str(remote))
        for key, value in (
            ("remote.origin.url", str(remote)), ("core.fsmonitor", _script(self.root / "p/monitor", "monitor")),
            ("commit.gpgsign", "true"), ("gpg.program", _script(self.root / "p/sign", "sign")),
            ("diff.external", _script(self.root / "p/extdiff", "extdiff")), ("diff.trace.textconv", _script(self.root / "p/textconv", "textconv")),
            ("filter.trace.clean", _script(self.root / "p/clean", "clean")), ("filter.trace.smudge", _script(self.root / "p/smudge", "smudge")),
            ("filter.trace.process", _script(self.root / "p/process", "process")), ("filter.trace.required", "true"),
            ("user.name", "Configured Name"),
        ):
            self.fx.git(self.fx.repo_dir, "config", key, value)
        (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
        for hooks_dir in (None, self.root / "configured-hooks"):
            for name in hook_names:
                _script((hooks_dir or self.fx.repo_dir / ".git" / "hooks") / name, f"hook-{name}")
        self.fx.git(self.fx.repo_dir, "config", "core.hooksPath", str(self.root / "configured-hooks"))
        # Setting up with git may itself have left traces; only the report step counts.
        for trace in traces.iterdir():
            trace.unlink()

        res = self._report(sub, runner)
        self.assertEqual(sorted(p.name for p in traces.iterdir()), [])
        self.assertEqual((res.status, res.reason), ("completed", None))
        self.assertFalse([c for c in runner.calls if "push" in c or "send-pack" in c])
        self.assertEqual(self.fx.git(remote, "for-each-ref"), "")
        receipt, = self._receipts()
        raw = subprocess.run(
            ["git", "-C", str(wt), "cat-file", "commit", receipt["commit"]], env=self.fx.git_env, capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("author Workro <", raw)
        self.assertNotIn("gpgsig", raw)
        self.assertEqual(raw.split("\n\n", 1)[1], _COMMIT_MESSAGE + "\n")
        self.assertEqual(self.fx.git(wt, "cat-file", "blob", f"{receipt['commit']}:src/app.py"), "x = 1")

        # Control: ordinary git in the same worktree does reach the configured programs and hooks.
        (wt / "src/app.py").write_text("x = 22\n", encoding="utf-8")
        for args in (
            ("add", "src/app.py"),
            ("-c", "filter.trace.process=", "-c", "filter.trace.required=false", "commit", "--allow-empty", "-qm", "control"),
        ):
            subprocess.run(["git", "-C", str(wt), "-c", "user.email=control.invalid", *args], env=self.fx.git_env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
        self.assertLessEqual({"monitor", "process", "hook-pre-commit"}, {p.name for p in traces.iterdir()})

    def test_change_inside_populated_submodule_is_outside_scope(self) -> None:
        nested = self.root / "nested"
        self.fx.git(self.fx.repo_dir, "init", "-q", str(nested))
        (nested / "f.txt").write_text("1\n", encoding="utf-8")
        self.fx.git(nested, "add", "f.txt")
        self.fx.git(nested, "commit", "-qm", "nested")
        nested_sha = self.fx.git(nested, "rev-parse", "HEAD")
        self.fx.git(self.fx.repo_dir, "update-index", "--add", "--cacheinfo", f"160000,{nested_sha},src/sub")
        self.fx.git(self.fx.repo_dir, "commit", "-qm", "gitlink")
        self.fx.base_sha = self.fx.git(self.fx.repo_dir, "rev-parse", "HEAD")
        sub, wt, runner = self._dispatch()
        self.fx.git(wt, "clone", "-q", str(nested), str(wt / "src/sub"))
        (wt / "src/sub/f.txt").write_text("2\n", encoding="utf-8")
        (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
        self._assert_failed(self._report(sub, runner), wt, "uncommitted_outside_scope")

    def test_stop_between_commit_and_receipt_then_collect_again_keeps_one_commit(self) -> None:
        sub, wt, runner = self._dispatch()
        (wt / "src/app.py").write_text("x = 1\n", encoding="utf-8")
        with patch.object(Ledger, "append_many", side_effect=OSError("stopped")):
            with self.assertRaisesRegex(OSError, "stopped"):
                self._report(sub, runner)
        tip, = self._commits_after_base(wt)
        self.assertEqual(self._receipts(), [])

        self.assertEqual(self._assert_completed(self._report(sub, runner), wt), tip)


if __name__ == "__main__":
    unittest.main()
