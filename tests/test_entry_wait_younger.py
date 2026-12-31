"""Tests for entry_wait ordering against later-started peer runs."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._helpers_cli_run import git_identity_env
from tests._helpers_s1b_entry import pause_after_drive
from tests.test_s1b_wait import GOAL, REPO, EntryWaitTests, _FakeClock, _WaitDeps
from workro import entry, entry_wait, host_reservations

ALLOWED_ALPHA = "Allowed files: src/pkg/alpha.py"
ALLOWED_BETA = "Allowed files: src/pkg/beta.py"


@mock.patch.object(entry, "_drive", pause_after_drive)
class EntryWaitYoungerTests(EntryWaitTests):
    def _goal(self, allowed_line: str | None = None) -> str:
        if allowed_line is None:
            return GOAL
        return f"{GOAL}\n{allowed_line}\n"

    def _make_peer_run(self, run_id: str, *, goal_body: str | None = None, **kwargs):
        run_dir = super()._make_peer_run(run_id, **kwargs)
        if goal_body is not None:
            (run_dir / "goal.md").write_text(goal_body, encoding="utf-8")
        return run_dir

    def test_older_waits_for_younger_active_writer_then_continues(self) -> None:
        younger = self._make_peer_run(
            "young-w",
            started_at=200.0,
            phase="drive",
            status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            ledger_events=[
                {"type": "submit", "node": "young-w-1-impl", "node_type": "implement",
                 "status": "submitted", "attempt": 1, "fence": 1},
            ],
        )
        clock = _FakeClock(150.0)
        released = [False]

        def settle_writer(poll_no: int, _secs: float) -> None:
            if poll_no == 1:
                ledger = younger / "engine" / "ledger.jsonl"
                receipt = {"type": "receipt", "node": "young-w-1-impl", "node_type": "implement",
                           "status": "completed", "state": "completed", "exit_code": 0, "attempt": 1, "fence": 1}
                ledger.write_text(ledger.read_text(encoding="utf-8") + json.dumps(receipt) + "\n", encoding="utf-8")
                j = json.loads((younger / "journal.json").read_text(encoding="utf-8"))
                j.update(phase="ship", status="waiting", children=[{"task": "alpha", "pr": 18, "spec": j["specs"][0]}],
                          merges={"18": self.current_base})
                (younger / "journal.json").write_text(json.dumps(j), encoding="utf-8")
                released[0] = True

        deps = _WaitDeps(
            self.state, self.cfg, self.repo, clock=clock,
            specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            base_sha_fn=lambda: self.current_base, on_sleep=settle_writer, deadline=30.0,
        )
        with self._hold_run_lock(younger):
            res, err = self._run_with_stderr(
                lambda: entry.start(GOAL, REPO, risk="normal", state_root=self.state, deps=deps)
            )
        self.assertEqual(res["reason"], "awaiting_ship", err)
        self.assertIn("young-w", err)

    def test_younger_dead_open_pr_blocks(self) -> None:
        self._make_peer_run(
            "young-dead-pr",
            started_at=300.0,
            phase="ship",
            status="waiting",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            children=[{"task": "alpha", "pr": 44}],
        )
        deps = self._wait_deps(clock=_FakeClock(100.0), deadline=0.0)
        res, err = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertIn("young-dead-pr", err)
        self.assertIn("44", err)

    def test_younger_dead_without_writer_or_pr_does_not_block(self) -> None:
        self._make_peer_run(
            "young-dead-quiet",
            started_at=310.0,
            phase="drive",
            status="refused",
            reason="writer_failed",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            ledger_events=[
                {"type": "submit", "node": "young-dead-quiet-1-impl", "node_type": "implement",
                 "status": "submitted", "attempt": 1, "fence": 1},
                {"type": "receipt", "node": "young-dead-quiet-1-impl", "node_type": "implement",
                 "status": "failed", "state": "failed", "exit_code": 1, "attempt": 1, "fence": 1},
            ],
        )
        res, err = self._start(self._wait_deps(clock=_FakeClock(105.0)))
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn("young-dead-quiet", err)

    def test_younger_lock_in_drive_blocks(self) -> None:
        drive_locked = self._make_peer_run(
            "young-drive-lock", started_at=400.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        deps = self._wait_deps(clock=_FakeClock(100.0), deadline=0.0)
        with self._hold_run_lock(drive_locked):
            res, err = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_files")
        self.assertIn("young-drive-lock", err)

    def test_younger_handoff_with_lock_does_not_block(self) -> None:
        peer = self._make_peer_run(
            "young-handoff", started_at=410.0, phase="handoff", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        with self._hold_run_lock(peer):
            res, err = self._start(self._wait_deps(clock=_FakeClock(110.0)))
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn(peer.name, err)

    def test_younger_split_with_lock_does_not_block(self) -> None:
        peer = self._make_peer_run(
            "young-split", started_at=410.0, phase="split", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        with self._hold_run_lock(peer):
            res, err = self._start(self._wait_deps(clock=_FakeClock(110.0)))
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn(peer.name, err)

    def test_younger_disjoint_files_do_not_block(self) -> None:
        peer = self._make_peer_run(
            "young-beta", started_at=500.0, phase="drive", status="running",
            plan_specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}],
        )
        with self._hold_run_lock(peer):
            res, err = self._start(self._wait_deps(clock=_FakeClock(100.0)))
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(err, "")

    def test_younger_unreadable_ledger_dead_does_not_block(self) -> None:
        dead = self._make_peer_run(
            "young-bad-ledger", started_at=510.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        (dead / "engine" / "ledger.jsonl").write_text("{", encoding="utf-8")
        res, err = self._start(self._wait_deps(clock=_FakeClock(105.0)))
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn("young-bad-ledger", err)

    def test_younger_failed_refresh_older_does_not_wait_both_finish(self) -> None:
        older = self._make_peer_run("older-refresh", started_at=50.0, phase="drive", status="running",
                                    plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}])
        younger = self._make_peer_run(
            "young-refresh", started_at=600.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        younger_j = younger / "journal.json"
        entry._write_json(
            younger_j,
            dict(json.loads(younger_j.read_text(encoding="utf-8")), base_sha="", next_command="workro go --resume young-refresh"),
        )

        failed = _WaitDeps(self.state, self.cfg, self.repo, clock=_FakeClock(100.0),
                           specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                           base_sha_fn=lambda: (_ for _ in ()).throw(OSError("refresh failed")), deadline=0.0)
        res_failed, _ = self._run_with_stderr(
            lambda: entry.resume("young-refresh", state_root=self.state, deps=failed)
        )
        self.assertEqual(res_failed["status"], "refused")
        self.assertEqual(json.loads(younger_j.read_text(encoding="utf-8"))["base_sha"], "")

        clock = _FakeClock(100.0)
        sleeping = []

        def inspect_sleep(_poll: int, _secs: float) -> None:
            sleeping.append(json.loads(younger_j.read_text(encoding="utf-8")))

        deps_y = _WaitDeps(self.state, self.cfg, self.repo, clock=clock,
                           specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                           base_sha_fn=lambda: self.current_base, deadline=5.0,
                           on_sleep=inspect_sleep)
        with self._hold_run_lock(older):
            res_y, _ = self._run_with_stderr(
                lambda: entry.resume("young-refresh", state_root=self.state, deps=deps_y)
            )
        j_y = json.loads(younger_j.read_text(encoding="utf-8"))
        self.assertEqual((j_y["status"], j_y["reason"], j_y["base_sha"]), ("waiting", "awaiting_files", ""))
        self.assertEqual(res_y["reason"], "awaiting_files")
        self.assertEqual(len(sleeping), 1)
        self.assertEqual((sleeping[0]["status"], sleeping[0]["reason"], sleeping[0]["base_sha"]),
                         ("waiting", "awaiting_files", ""))

        deps_o = self._wait_deps(clock=_FakeClock(200.0))
        res_o, err_o = self._resume("older-refresh", deps_o)
        self.assertEqual(res_o["reason"], "awaiting_ship", err_o)
        self.assertNotIn("young-refresh", err_o)

        older_j = older / "journal.json"
        entry._write_json(
            older_j,
            dict(json.loads(older_j.read_text(encoding="utf-8")), phase="ship", status="waiting",
                 children=[{"task": "alpha", "pr": 50, "spec": json.loads(older_j.read_text())["specs"][0]}],
                 merges={"50": self.current_base}),
        )
        res_y2, _ = self._resume("young-refresh", self._wait_deps(clock=_FakeClock(250.0)))
        self.assertEqual(res_y2["reason"], "awaiting_ship")

    def test_older_waits_while_younger_fetches_main(self) -> None:
        younger = self._make_peer_run(
            "young-fetch", started_at=700.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        entry._write_json(
            younger / "journal.json",
            dict(json.loads((younger / "journal.json").read_text()), status="running", reason="", base_sha=""),
        )
        older = self._make_peer_run("older-fetch", started_at=70.0, phase="drive", status="running",
                                    plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}])
        deps = self._wait_deps(clock=_FakeClock(80.0), deadline=0.0)
        with self._hold_run_lock(younger):
            res_o, err_o = self._resume("older-fetch", deps)
        self.assertEqual(res_o["reason"], "awaiting_files")
        self.assertIn("young-fetch", err_o)

    def test_kill_during_fetch_keeps_empty_base_and_retries(self) -> None:
        class _Kill(BaseException):
            pass

        peer = self._make_peer_run("older-alone", started_at=10.0, phase="drive", status="running",
                                   plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        lock_holder = self._hold_run_lock(peer)
        lock_holder.__enter__()
        released = [False]

        def release_peer(_poll: int, _secs: float) -> None:
            if not released[0]:
                lock_holder.__exit__(None, None, None)
                released[0] = True

        deps = _WaitDeps(self.state, self.cfg, self.repo, clock=_FakeClock(100.0),
                         specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                         base_sha_fn=lambda: self.current_base, deadline=30.0, on_sleep=release_peer)

        def kill_base_sha(repo: str) -> str:
            jpath = next(p for p in (self.state / "entry").iterdir() if p != peer) / "journal.json"
            j = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertEqual((j["status"], j["reason"], j["base_sha"]), ("running", "", ""))
            raise _Kill()

        try:
            with mock.patch.object(deps, "base_sha", side_effect=kill_base_sha), self.assertRaises(_Kill):
                self._start(deps)
        finally:
            if not released[0]:
                lock_holder.__exit__(None, None, None)
        run_dir, = [p for p in (self.state / "entry").iterdir() if p != peer]
        j = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j["base_sha"], "")

        jpath = peer / "journal.json"
        entry._write_json(jpath, dict(json.loads(jpath.read_text()), phase="ship", children=[{"pr": 70}],
                                      merges={"70": self.current_base}))
        deps2 = _WaitDeps(self.state, self.cfg, self.repo, clock=_FakeClock(200.0),
                          specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
                          base_sha_fn=lambda: self.current_base)
        res, _ = self._resume(run_dir.name, deps2)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertEqual(json.loads((run_dir / "journal.json").read_text())["base_sha"], self.current_base)

    def test_writer_started_never_waits(self) -> None:
        run_dir = self._make_peer_run(
            "self-writer", started_at=100.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
            ledger_events=[
                {"type": "submit", "node": "self-writer-1-impl", "node_type": "implement",
                 "status": "submitted", "attempt": 1, "fence": 1},
            ],
        )
        self._make_peer_run(
            "younger-block", started_at=900.0, phase="drive", status="running",
            plan_specs=[{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}],
        )
        deps = self._wait_deps()
        with self._hold_run_lock(self.state / "entry" / "younger-block"):
            res, err = self._resume("self-writer", deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn("younger-block", err)

    def test_split_declared_files_only_block_shared(self) -> None:
        goal_shared = self._goal(ALLOWED_ALPHA)
        goal_free = self._goal()
        goal_dup = self._goal(f"{ALLOWED_ALPHA}\n{ALLOWED_BETA}")
        goal_space = self._goal("Allowed files: src/pkg/a b.py")

        split_ok = self._make_peer_run(
            "split-alpha", started_at=5.0, phase="split", status="running", goal_body=goal_shared,
        )
        deps = self._wait_deps(specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}])
        with self._hold_run_lock(split_ok):
            res, err = self._start(deps)
        self.assertEqual(res["reason"], "awaiting_ship")
        self.assertNotIn("split-alpha", err)

        deps_a = self._wait_deps()
        with self._hold_run_lock(split_ok):
            res_a, err_a = self._start(deps_a)
        self.assertEqual(res_a["reason"], "awaiting_files")
        self.assertIn("split-alpha", err_a)

        split_unknown = self._make_peer_run(
            "split-free", started_at=6.0, phase="split", status="running", goal_body=goal_free,
        )
        with self._hold_run_lock(split_unknown):
            res_u, err_u = self._start(self._wait_deps(specs=[{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}]))
        self.assertEqual(res_u["reason"], "awaiting_files")
        self.assertIn("split-free", err_u)

        split_dup = self._make_peer_run("split-dup", started_at=7.0, phase="split", status="running", goal_body=goal_dup)
        with self._hold_run_lock(split_dup):
            res_d, _ = self._start(self._wait_deps())
        self.assertEqual(res_d["reason"], "awaiting_files")

        split_bad = self._make_peer_run("split-space", started_at=8.0, phase="split", status="running",
                                        goal_body=goal_space)
        with self._hold_run_lock(split_bad):
            res_s, _ = self._start(self._wait_deps())
        self.assertEqual(res_s["reason"], "awaiting_files")

    def test_declared_files_helper(self) -> None:
        run_dir = self._make_peer_run("parse", phase="split", status="running",
                                      goal_body=self._goal(ALLOWED_ALPHA))
        j = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(entry_wait.declared_files(run_dir, j), {"src/pkg/alpha.py"})
        self.assertEqual(entry_wait.declared_files(run_dir, dict(j, phase="handoff")), {"src/pkg/alpha.py"})
        self.assertIsNone(entry_wait.declared_files(run_dir, dict(j, status="refused")))

        malformed = (
            "Allowed files: src/pkg/alpha.py,src/pkg/beta.py",
            "Allowed files: src/pkg/alpha.py,",
            "Allowed files: src/pkg/alpha.py" + chr(10) + "Allowed files:src/pkg/beta.py",
        )
        for body in malformed:
            run_dir.joinpath("goal.md").write_text(self._goal(body), encoding="utf-8")
            self.assertIsNone(entry_wait.declared_files(run_dir, j), body)


if __name__ == "__main__":
    unittest.main()
