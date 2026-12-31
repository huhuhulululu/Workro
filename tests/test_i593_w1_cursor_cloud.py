"""Regression tests for Card W1-2 (i593):
1. Dead/expired writer seat leaks in cursor_cloud and claude_cloud collection.
2. 3-phase lock decoupling in _dispatch_cursor_core (no git/network/_run_script under ledger.exclusive_lock).
3. Security hardening: fail-closed repo policy / PHI / denied_placements check at dispatch entry,
   HTTPS requirement for non-loopback C_API_BASE, and neutral git identity instructions for Cursor cloud.
4. Removal of dead 0-caller _verify_cursor_branch helper.

Synthetic data only; Python 3.9+ stdlib.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests import test_claude_cloud as tcc
from tests import test_cursor_cloud as tc
from tests import test_s9_cursor_done as tsd
from workro import cursor_cloud, exec_local, host_reservations, policy, remote_dispatch
from workro.ledger import Ledger, validate_event


_NEUTRAL_EMAIL = "@".join(("noreply", "users.noreply.github.com"))


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _probe_flock_free(lock_path: str) -> bool:
    """Return True if lock_path can be exclusively locked non-blockingly (meaning nobody holds it)."""
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        except BlockingIOError:
            return False
    finally:
        os.close(fd)


class CursorCloudW1DeadWriterAndSecurityTests(tsd.CursorDoneMarkerTests):
    """Cursor cloud W1-2 tests: dead writer settlement, lock decoupling, policy/HTTPS/identity guards, slimming."""

    def test_dead_cursor_writer_without_branch_settles_fast_without_1800s_hang(self) -> None:
        agent_id = "ag_dead_nobranch"
        for status in ("ERROR", "CANCELLED", "EXPIRED"):
            with self.subTest(status=status):
                port, reqs = self._start_status_standin(
                    lambda path, auth, idx, st=status: (
                        200,
                        {"Content-Type": "application/json"},
                        json.dumps({"id": agent_id, "status": st}).encode("utf-8"),
                    )
                )
                ledger, ex, _ = self._configure_status_dispatch(
                    f"dead-nb-{status.lower()}",
                    api_base=f"http://127.0.0.1:{port}",
                    agent_id=agent_id,
                    wait_timeout_s=1800.0,
                    poll_s=15.0,
                    state_tag=f"_{status.lower()}",
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, "", ""),
                    commits={},
                )
                cres, receipts, clock = self._collect(ledger, ex, fake_git)
                expected_reason = f"cursor_cloud_agent_{status.lower()}"
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("failed", expected_reason, 1, None))
                # Must settle quickly (1 poll interval), nowhere near 1800s.
                self.assertLess(clock["now"] - 100.0, 60.0)
                self.assertGreaterEqual(len(reqs), 1)
                events = ledger.read_events()
                post = [ev for ev in events if ev.get("type") in ("receipt", "worker_release", "release")]
                self.assertEqual([ev["type"] for ev in post], ["receipt", "worker_release", "release"])
                self.assertEqual((post[0]["state"], post[0]["status"], post[0]["reason"]), ("failed", "failed", expected_reason))
                self.assertEqual((post[1]["status"], post[1]["reason"]), ("released", expected_reason))
                self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
                self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events), [])

    def test_dead_cursor_writer_with_wip_commit_settles_fast_without_1800s_hang(self) -> None:
        agent_id = "ag_dead_wip"
        for status in ("ERROR", "CANCELLED", "EXPIRED"):
            with self.subTest(status=status):
                port, reqs = self._start_status_standin(
                    lambda path, auth, idx, st=status: (
                        200,
                        {"Content-Type": "application/json"},
                        json.dumps({"id": agent_id, "status": st}).encode("utf-8"),
                    )
                )
                ledger, ex, _ = self._configure_status_dispatch(
                    f"dead-wip-{status.lower()}",
                    api_base=f"http://127.0.0.1:{port}",
                    agent_id=agent_id,
                    wait_timeout_s=1800.0,
                    poll_s=15.0,
                    state_tag=f"_{status.lower()}",
                )
                fake_git = self._make_fake_git(
                    lambda *a, **kw: exec_local.CommandResult(0, f"{tsd._SHA_A}\trefs/heads/{ex.branch}\n", ""),
                    commits={tsd._SHA_A: ("wip without done marker\n", (tsd._SRC_MOD,), True)},
                )
                cres, _, clock = self._collect(ledger, ex, fake_git)
                expected_reason = f"cursor_cloud_agent_{status.lower()}"
                self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("failed", expected_reason, 1, None))
                self.assertLess(clock["now"] - 100.0, 60.0)
                self.assertEqual(len(reqs), 1)
                events = ledger.read_events()
                post = [ev for ev in events if ev.get("type") in ("receipt", "worker_release", "release")]
                self.assertEqual([ev["type"] for ev in post], ["receipt", "worker_release", "release"])
                self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
                self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events), [])

    def test_dead_cursor_writer_single_poll_timeout_still_settles_seat(self) -> None:
        agent_id = "ag_dead_short"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "EXPIRED"}).encode("utf-8"),
            )
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "dead-short",
            api_base=f"http://127.0.0.1:{port}",
            agent_id=agent_id,
            wait_timeout_s=10.0,
            poll_s=15.0,
        )
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, "", ""),
            commits={},
        )
        cres, _, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("failed", "cursor_cloud_agent_expired", 1))
        self.assertEqual(len(reqs), 1)
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)

    def test_finished_cursor_writer_without_branch_uses_60s_grace_not_1800s(self) -> None:
        agent_id = "ag_fin_nobranch"
        port, reqs = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "fin-nobranch",
            api_base=f"http://127.0.0.1:{port}",
            agent_id=agent_id,
            wait_timeout_s=1800.0,
            poll_s=15.0,
        )
        fake_git = self._make_fake_git(
            lambda *a, **kw: exec_local.CommandResult(0, "", ""),
            commits={},
        )
        cres, _, clock = self._collect(ledger, ex, fake_git)
        self.assertEqual(
            (cres.outcome, cres.reason, cres.exit_code, cres.commit),
            ("failed", "cursor_finished_without_branch", 1, None),
        )
        # 15s first poll + 60s grace = 75s, NOT 1800s.
        self.assertEqual(clock["now"], 175.0)
        self.assertEqual(len(reqs), 1)
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        post = [ev for ev in events if ev.get("type") in ("receipt", "worker_release", "release")]
        self.assertEqual([ev["type"] for ev in post], ["receipt", "worker_release", "release"])
        self.assertEqual(
            (post[0]["state"], post[0]["status"], post[0]["reason"], post[0]["exit_code"]),
            ("failed", "failed", "cursor_finished_without_branch", 1),
        )
        self.assertEqual((post[1]["status"], post[1]["reason"]), ("released", "cursor_finished_without_branch"))
        self.assertEqual((post[2]["status"], post[2]["reason"]), ("attempt_failed", "cursor_finished_without_branch"))
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(len(host_reservations._extract_unsettled_ledger_attempts(events, host_seats=True)), 0)
        self.assertEqual(len(host_reservations._extract_unsettled_ledger_attempts(events)), 0)

    def test_finished_cursor_writer_unreadable_or_previously_seen_branch_not_marked_no_branch(self) -> None:
        # 1. Previously seen branch heads followed by a failed read and absence must time out,
        #    not return cursor_finished_without_branch.
        seq = [
            exec_local.CommandResult(0, f"{tsd._SHA_A}\trefs/heads/workro/seen-then-gone\n", ""),
            exec_local.CommandResult(128, "", "synthetic failure"),
            exec_local.CommandResult(0, f"{tsd._SHA_B}\trefs/heads/workro/seen-then-gone\n", ""),
        ]
        clock = {"now": 0.0}

        def mono() -> float:
            return clock["now"]

        def slp(dt: float) -> None:
            clock["now"] += dt

        def runner(argv: Any, **kw: Any) -> exec_local.CommandResult:
            return seq.pop(0) if seq else exec_local.CommandResult(0, "", "")

        verdict, sha, reason = cursor_cloud._poll_cursor_branch(
            "git",
            "https://example.invalid/repo.git",
            "workro/seen-then-gone",
            "0" * 40,
            "seen-then-gone",
            (),
            (),
            str(self.root / "state_seen_gone"),
            (),
            runner,
            100.0,
            10.0,
            mono,
            slp,
            push_credential=None,
            status_fn=lambda: "FINISHED",
        )
        self.assertEqual((verdict, sha, reason), ("timeout", None, None))

        # 2. Five consecutive unreadable ls-remote reads after FINISHED stay refused with no receipt.
        agent_id = "ag_fin_unread"
        port, _ = self._start_status_standin(
            lambda path, auth, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8"),
            )
        )
        ledger, ex, _ = self._configure_status_dispatch(
            "fin-unread",
            api_base=f"http://127.0.0.1:{port}",
            agent_id=agent_id,
            wait_timeout_s=1800.0,
            poll_s=10.0,
        )
        ls_calls = {"n": 0}

        def ls_then_fail(*a: Any, **kw: Any) -> exec_local.CommandResult:
            ls_calls["n"] += 1
            if ls_calls["n"] <= 2:
                return exec_local.CommandResult(0, "", "")
            return exec_local.CommandResult(128, "", "synthetic failure")

        fake_git = self._make_fake_git(ls_then_fail, commits={})
        cres, receipts, _ = self._collect(ledger, ex, fake_git)
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("refused", "ls_remote_failed", None))
        self.assertEqual(receipts, [])
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)

    def test_dispatch_cursor_releases_ledger_lock_during_git_and_script_execution(self) -> None:
        self._configure_cursor_env(include_repos=False)
        ledger = Ledger(str(self.root / "state_lock_decouple"))
        rec = self._make_record(node_id="lock-1", task_id="lock-1", branch="workro/lock-1")

        git_lock_free: List[bool] = []
        script_started = threading.Event()
        script_release = threading.Event()
        script_lock_free: List[bool] = []

        orig_verify_rules = cursor_cloud._verify_remote_rules_digest

        def wrapped_verify_rules(*args: Any, **kwargs: Any):
            git_lock_free.append(_probe_flock_free(ledger.lock_path))
            return orig_verify_rules(*args, **kwargs)

        def slow_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            script_lock_free.append(_probe_flock_free(ledger.lock_path))
            script_started.set()
            script_release.wait(timeout=5.0)
            return exec_local.CommandResult(0, "agent=ag_lock_1 branch=workro/lock-1 url=https://example.invalid/a\n", "")

        result_box: List[exec_local.ExecutionResult] = []

        def run_dispatch() -> None:
            with patch.object(cursor_cloud, "_verify_remote_rules_digest", side_effect=wrapped_verify_rules):
                res = cursor_cloud.execute_cursor_cloud(
                    rec,
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": "lock-1", "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=slow_runner,
                    now=1700000000.0,
                )
                result_box.append(res)

        t = threading.Thread(target=run_dispatch)
        t.start()
        self.assertTrue(script_started.wait(timeout=5.0), "runner did not start in time")
        # While _run_script is blocked in Phase 2, another thread can acquire ledger.exclusive_lock() immediately.
        t0 = time.monotonic()
        with ledger.exclusive_lock():
            lock_wait = time.monotonic() - t0
            _ = ledger.read_events()
        self.assertLess(lock_wait, 0.2, f"ledger lock was held during _run_script ({lock_wait:.3f}s)")
        # Meanwhile, a duplicate dispatch of the SAME (task_id, node_id) is blocked by write-ahead in-flight.json.
        dup = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": "lock-1", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=lambda *a, **kw: exec_local.CommandResult(0, "agent=ag_dup branch=workro/lock-1 url=https://example.invalid/d\n", ""),
            now=1700000001.0,
        )
        self.assertEqual((dup.status, dup.submitted, dup.slot_kept, dup.reason), ("rejected", False, True, "prior_attempt_pending_claim"))

        script_release.set()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(result_box), 1)
        self.assertEqual((result_box[0].status, result_box[0].submitted, result_box[0].dispatch_id), ("submitted", True, "ag_lock_1"))
        self.assertEqual(git_lock_free, [True], "ledger lock must be free during git preflight")
        self.assertEqual(script_lock_free, [True], "ledger lock must be free during _run_script")

    def test_dispatch_phase3_idempotency_guard_skips_duplicate_append(self) -> None:
        self._configure_cursor_env(include_repos=False)
        ledger = Ledger(str(self.root / "state_phase3_idem"))
        rec = self._make_record(node_id="idem-1", task_id="idem-1", branch="workro/idem-1")

        def racing_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            # Simulate an external settlement landing while Phase 2 is running unlocked.
            with ledger.exclusive_lock():
                ledger.append(
                    remote_dispatch._event(
                        rec,
                        "cursor_cloud",
                        1700000001.0,
                        "submit",
                        state="submitted",
                        status="submitted",
                        sample_ref="ag_external_1",
                        branch="workro/idem-1",
                        exit_code=0,
                    )
                )
            return exec_local.CommandResult(0, "agent=ag_phase2_1 branch=workro/idem-1 url=https://example.invalid/p2\n", "")

        res = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": "idem-1", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=racing_runner,
            now=1700000000.0,
        )
        self.assertEqual((res.status, res.submitted, res.slot_kept, res.dispatch_id), ("submitted", True, True, "ag_external_1"))
        submits = [ev for ev in ledger.read_events() if ev.get("type") == "submit" and ev.get("node") == "idem-1"]
        self.assertEqual(len(submits), 1, submits)
        self.assertEqual(submits[0]["sample_ref"], "ag_external_1")
        self.assertFalse(cursor_cloud.has_inflight_claim(ledger.state_dir, "idem-1", "idem-1"))

    def test_dispatch_phase3_returns_settled_state_when_terminal_receipt_follows_submit(self) -> None:
        self._configure_cursor_env(include_repos=False)
        cases = [
            (
                "completed_receipt",
                "idem-done",
                "ag_ext_done",
                lambda rec: [
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000001.0, "submit",
                        state="submitted", status="submitted", sample_ref="ag_ext_done",
                        branch="workro/idem-done", exit_code=0,
                    ),
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000002.0, "receipt",
                        state="completed", status="completed", sample_ref="ag_ext_done",
                        branch="workro/idem-done", reason="pushed", exit_code=0,
                    ),
                ],
                ("completed", True, False, "ag_ext_done", "pushed", 0),
            ),
            (
                "failed_receipt_and_release",
                "idem-fail",
                "ag_ext_fail",
                lambda rec: [
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000001.0, "submit",
                        state="submitted", status="submitted", sample_ref="ag_ext_fail",
                        branch="workro/idem-fail", exit_code=0,
                    ),
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000002.0, "receipt",
                        state="failed", status="failed", sample_ref="ag_ext_fail",
                        reason="cursor_cloud_agent_expired", exit_code=1,
                    ),
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000002.0, "worker_release",
                        status="released", sample_ref="ag_ext_fail",
                        reason="cursor_cloud_agent_expired",
                    ),
                ],
                ("failed", True, False, "ag_ext_fail", "cursor_cloud_agent_expired", 1),
            ),
            (
                "operator_worker_release_after_unknown",
                "idem-rel",
                "ag_ext_rel",
                lambda rec: [
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000001.0, "submit",
                        state="submitted", status="submitted", sample_ref="ag_ext_rel",
                        branch="workro/idem-rel", exit_code=0,
                    ),
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000001.5, "unknown_submitted",
                        state="unknown_submitted", status="needs_you", sample_ref="ag_ext_rel",
                        reason="cursor_cloud_timeout",
                    ),
                    remote_dispatch._event(
                        rec, "cursor_cloud", 1700000002.0, "worker_release",
                        status="operator_override", sample_ref="ag_ext_rel",
                        reason="operator_stopped",
                    ),
                ],
                ("operator_override", True, False, "ag_ext_rel", "operator_stopped", None),
            ),
        ]
        for label, nid, expected_aid, make_rows, expected_tuple in cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state_phase3_{label}"))
                rec = self._make_record(node_id=nid, task_id=nid, branch=f"workro/{nid}")

                def racing_runner(argv: Any, cwd=None, env=None, timeout=None, _rec=rec, _ledger=ledger, _make_rows=make_rows, _nid=nid) -> exec_local.CommandResult:
                    with _ledger.exclusive_lock():
                        _ledger.append_many(_make_rows(_rec))
                    return exec_local.CommandResult(0, f"agent=ag_phase2_{_nid} branch=workro/{_nid} url=https://example.invalid/p2\n", "")

                res = cursor_cloud.execute_cursor_cloud(
                    rec,
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": nid, "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=racing_runner,
                    now=1700000000.0,
                )
                self.assertEqual(
                    (res.status, res.submitted, res.slot_kept, res.dispatch_id, res.reason, res.exit_code),
                    expected_tuple,
                )
                events = ledger.read_events()
                submits = [ev for ev in events if ev.get("type") == "submit" and ev.get("node") == nid]
                self.assertEqual(len(submits), 1, submits)
                self.assertEqual(submits[0]["sample_ref"], expected_aid)
                if label != "operator_worker_release_after_unknown":
                    self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
                self.assertEqual(len(host_reservations._extract_unsettled_ledger_attempts(events)), 0)
                self.assertEqual(len(host_reservations._extract_unsettled_ledger_attempts(events, host_seats=True)), 0)
                self.assertFalse(cursor_cloud.has_inflight_claim(ledger.state_dir, nid, nid))

    def test_dispatch_enforces_repo_policy_phi_denied_placements_and_local_only(self) -> None:
        self._configure_cursor_env(include_repos=False)
        runner_calls: List[List[str]] = []

        def spy_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            runner_calls.append(list(argv))
            return exec_local.CommandResult(0, "agent=ag_pol branch=workro/pol-1 url=https://example.invalid/p\n", "")

        cases: List[Tuple[str, Callable[[], None], str]] = [
            (
                "missing_policy",
                lambda: (self.config_dir / "repo-policy.json").unlink(),
                policy.POLICY_MISSING_REASON,
            ),
            (
                "bad_digest",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps({
                        "version": 1,
                        "repos": {self.REPO: {"local_only": False, "repo_class": "normal"}},
                        "legacy_policy": {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                        "sha256": "0" * 64,
                    }),
                    encoding="utf-8",
                ),
                policy.POLICY_DIGEST_INVALID_REASON,
            ),
            (
                "phi_repo",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": False, "repo_class": "phi"}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                policy.DATA_LEVEL_NO_MODEL_REASON,
            ),
            (
                "denied_cursor_cloud",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": False, "repo_class": "normal", "denied_placements": ["cursor_cloud"]}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                policy.PLACEMENT_DENIED_BY_POLICY_REASON,
            ),
            (
                "local_only_repo",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": True, "repo_class": "normal"}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                "repo_policy_local_only",
            ),
        ]

        for label, mutate, expected_reason in cases:
            with self.subTest(case=label):
                runner_calls.clear()
                self._configure_cursor_env(include_repos=False)
                mutate()
                ledger = Ledger(str(self.root / f"state_pol_{label}"))
                rec = self._make_record(node_id=f"pol-{label}", task_id=f"pol-{label}", branch=f"workro/pol-{label}")
                res = cursor_cloud.execute_cursor_cloud(
                    rec,
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": f"pol-{label}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    runner=spy_runner,
                    now=1700000000.0,
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, expected_reason))
                self.assertEqual(runner_calls, [], "runner must never be invoked when repo policy rejects")

    def test_dispatch_without_explicit_config_dir_enforces_configured_policy_and_real_runner_fail_closed(self) -> None:
        runner_calls: List[List[str]] = []

        def spy_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            runner_calls.append(list(argv))
            return exec_local.CommandResult(64, "", "")

        # 1. With config_dir=None and runner provided, a configured WORKRO_CONFIG_DIR/repo-policy.json still fails closed.
        configured_cases: List[Tuple[str, Callable[[], None], str]] = [
            (
                "env_bad_digest",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps({
                        "version": 1,
                        "repos": {self.REPO: {"local_only": False, "repo_class": "normal"}},
                        "legacy_policy": {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                        "sha256": "0" * 64,
                    }),
                    encoding="utf-8",
                ),
                policy.POLICY_DIGEST_INVALID_REASON,
            ),
            (
                "env_phi_repo",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": False, "repo_class": "phi"}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                policy.DATA_LEVEL_NO_MODEL_REASON,
            ),
            (
                "env_denied_cursor_cloud",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": False, "repo_class": "normal", "denied_placements": ["cursor_cloud"]}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                policy.PLACEMENT_DENIED_BY_POLICY_REASON,
            ),
            (
                "env_local_only",
                lambda: (self.config_dir / "repo-policy.json").write_text(
                    json.dumps(_signed_policy(
                        {self.REPO: {"local_only": True, "repo_class": "normal"}},
                        {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}},
                    )),
                    encoding="utf-8",
                ),
                "repo_policy_local_only",
            ),
            (
                "env_missing_legacy",
                lambda: (self.config_dir / "legacy-policy.json").unlink(),
                policy.POLICY_MISSING_REASON,
            ),
        ]
        for label, mutate, expected_reason in configured_cases:
            with self.subTest(case=label):
                runner_calls.clear()
                self._configure_cursor_env(include_repos=False)
                mutate()
                ledger = Ledger(str(self.root / f"state_{label}"))
                rec = self._make_record(node_id=f"n-{label}", task_id=f"n-{label}", branch=f"workro/n-{label}")
                res = cursor_cloud.execute_cursor_cloud(
                    rec,
                    placement="cursor_cloud",
                    ledger=ledger,
                    runner=spy_runner,
                    now=1700000000.0,
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, expected_reason))
                self.assertEqual(runner_calls, [])

        # 2. Missing WORKRO_CONFIG_DIR/repo-policy.json still fails closed for real runner=None and for pre_submit_check callers.
        self._configure_cursor_env(include_repos=False)
        (self.config_dir / "repo-policy.json").unlink()
        rec_real = self._make_record(node_id="n-real-miss", task_id="n-real-miss", branch="workro/n-real-miss")
        with patch.object(cursor_cloud, "_run_script", side_effect=AssertionError("must not exec script")):
            res_real = cursor_cloud.execute_cursor_cloud(
                rec_real,
                placement="cursor_cloud",
                ledger=Ledger(str(self.root / "state_real_miss")),
                runner=None,
                now=1700000000.0,
            )
        self.assertEqual((res_real.status, res_real.submitted, res_real.reason), ("rejected", False, policy.POLICY_MISSING_REASON))

        runner_calls.clear()
        rec_psc = self._make_record(node_id="n-psc-miss", task_id="n-psc-miss", branch="workro/n-psc-miss")
        res_psc = cursor_cloud.execute_cursor_cloud(
            rec_psc,
            placement="cursor_cloud",
            ledger=Ledger(str(self.root / "state_psc_miss")),
            runner=spy_runner,
            pre_submit_check=lambda: None,
            now=1700000000.0,
        )
        self.assertEqual((res_psc.status, res_psc.submitted, res_psc.reason), ("rejected", False, policy.POLICY_MISSING_REASON))
        self.assertEqual(runner_calls, [])

        # 3. Missing repo-policy.json MUST fail closed unconditionally even when config_dir=None and runner is provided,
        #    and explicit PHI in handover still fails closed before invoking runner.
        runner_calls.clear()
        rec_phi_ho = self._make_record(node_id="n-phi-ho", task_id="n-phi-ho", branch="workro/n-phi-ho")
        res_phi_ho = cursor_cloud.execute_cursor_cloud(
            rec_phi_ho,
            placement="cursor_cloud",
            ledger=Ledger(str(self.root / "state_phi_ho")),
            handover={"node": "n-phi-ho", "data_level": "normal", "data": {"repo_class": "phi"}},
            runner=spy_runner,
            now=1700000000.0,
        )
        self.assertEqual((res_phi_ho.status, res_phi_ho.submitted, res_phi_ho.reason), ("rejected", False, policy.DATA_LEVEL_NO_MODEL_REASON))
        self.assertEqual(runner_calls, [])

        runner_calls.clear()
        rec_runner_miss = self._make_record(node_id="n-runner-miss", task_id="n-runner-miss", branch="workro/n-runner-miss")
        res_runner_miss = cursor_cloud.execute_cursor_cloud(
            rec_runner_miss,
            placement="cursor_cloud",
            ledger=Ledger(str(self.root / "state_runner_miss")),
            runner=spy_runner,
            now=1700000000.0,
        )
        self.assertEqual((res_runner_miss.status, res_runner_miss.submitted, res_runner_miss.reason), ("rejected", False, policy.POLICY_MISSING_REASON))
        self.assertEqual(runner_calls, [])

    def test_extract_cursor_api_base_requires_https_for_non_loopback_hosts(self) -> None:
        def _script_with(base: str) -> str:
            p = self.root / f"api_base_{abs(hash(base))}.sh"
            p.write_text(f'#!/bin/sh\nC_API_BASE="{base}"\n', encoding="utf-8")
            p.chmod(0o700)
            return str(p)

        for allowed in (
            "https://api.cursor.com",
            "https://api.cursor.com:443",
            "https://127.0.0.1:8443",
            "http://127.0.0.1",
            "http://127.0.0.1:8080",
            "http://localhost",
            "http://localhost:9000",
            "http://[::1]",
            "http://[::1]:8080",
        ):
            with self.subTest(allowed=allowed):
                got = cursor_cloud._extract_cursor_api_base(_script_with(allowed))
                self.assertEqual(got, allowed.rstrip("/"))

        for rejected in (
            "http://api.cursor.com",
            "http://api.cursor.com:80",
            "http://example.invalid",
            "http://example.invalid:8080",
            "http://127.0.0.2:8080",
            "http://0.0.0.0:8080",
            "http://localhost.example.invalid",
            "http://[::2]:8080",
        ):
            with self.subTest(rejected=rejected):
                self.assertIsNone(cursor_cloud._extract_cursor_api_base(_script_with(rejected)))

        # Defense-in-depth: direct status fetch over plaintext non-loopback HTTP returns "error" without network I/O.
        self._configure_cursor_env(include_repos=False)
        with patch.object(cursor_cloud.urllib.request, "build_opener", side_effect=AssertionError("must not open HTTP")):
            self.assertEqual(
                cursor_cloud._fetch_cursor_agent_status(
                    "http://api.cursor.com",
                    "ag_plain_http",
                    config_dir=self.config_dir,
                    repo_roots=(),
                    state_roots=(),
                ),
                "error",
            )

    def test_cursor_implement_prompt_mandates_neutral_identity_and_bans_coauthored_by(self) -> None:
        self._configure_cursor_env(include_repos=False)
        ledger = Ledger(str(self.root / "state_identity_prompt"))
        captured_prompts: List[str] = []

        def cap_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            pf = Path(argv[argv.index("--prompt-file") + 1])
            captured_prompts.append(pf.read_text(encoding="utf-8"))
            return exec_local.CommandResult(0, "agent=ag_id_1 branch=workro/id-1 url=https://example.invalid/id\n", "")

        rec = self._make_record(node_id="id-1", task_id="id-1", branch="workro/id-1")
        res = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": "id-1", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=cap_runner,
            now=1700000000.0,
        )
        self.assertEqual(res.status, "submitted", res.reason)
        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]
        self.assertIn(f"Workro <{_NEUTRAL_EMAIL}>", prompt)
        self.assertIn("Co-Authored-By:", prompt)

    def test_dead_verify_cursor_branch_removed(self) -> None:
        self.assertFalse(hasattr(cursor_cloud, "_verify_cursor_branch"))


class ClaudeCloudW1ExpirySettlementAndLockTests(tcc.ClaudeCloudAdapterTests):
    """Claude cloud W1-2 tests: expiry fencing settles ledger cleanly, lock decoupling, policy enforcement."""

    def test_expired_claude_attempt_fenced_during_collect_settles_ledger_to_zero_unsettled(self) -> None:
        captured: List[Dict[str, Any]] = []
        state_dir = str(self.root / "state_claude_exp")
        ledger = Ledger(state_dir)
        rec = self._record(node_id="exp-1", task_id="exp-1", attempt_id=1)
        ex = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="claude_cloud",
            ledger=ledger,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id="sess_exp_1"),
        )
        self.assertEqual(ex.status, "submitted", ex.reason)
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)

        # Collect past deadline (deadline is 1700000060.0): fences AND settles the open submit.
        mono, slp = self._clock(10.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            placement="claude_cloud",
            config_dir=self.config_dir,
            timeout_s=10.0,
            poll_s=1.0,
            now=1700000100.0,
            sleep_fn=slp,
            monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("refused", None, "claude_cloud_stale_attempt"))
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events), [])
        post = [ev for ev in events if ev.get("type") in ("receipt", "worker_release")]
        self.assertEqual([ev["type"] for ev in post], ["receipt", "worker_release"])
        self.assertEqual((post[0]["status"], post[0]["reason"]), ("failed", "claude_cloud_stale_attempt"))
        self.assertEqual((post[1]["status"], post[1]["reason"]), ("released", "claude_cloud_stale_attempt"))

        # Second collect on the already-settled fenced attempt is idempotent and appends no duplicate rows.
        before_count = len(events)
        cres2 = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            placement="claude_cloud",
            config_dir=self.config_dir,
            timeout_s=10.0,
            poll_s=1.0,
            now=1700000110.0,
            sleep_fn=slp,
            monotonic_fn=mono,
        )
        self.assertEqual((cres2.outcome, cres2.reason), ("refused", "claude_cloud_stale_attempt"))
        self.assertEqual(len(ledger.read_events()), before_count)

    def test_reconciled_fenced_claude_attempt_settled_on_collect(self) -> None:
        captured: List[Dict[str, Any]] = []
        state_dir = str(self.root / "state_claude_reconciled_exp")
        ledger = Ledger(state_dir)
        rec = self._record(node_id="exp-rec", task_id="exp-rec", attempt_id=1)
        ex = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="claude_cloud",
            ledger=ledger,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id="sess_exp_rec"),
        )
        self.assertEqual(ex.status, "submitted")
        # Reconcile fences the attempt file on disk first (simulating restart).
        statuses = cursor_cloud.reconcile_claude_cloud(state_dir, now=1700000100.0)
        self.assertEqual(statuses.get(captured[0]["attempt_uuid"]), "stale")
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)

        mono, slp = self._clock(10.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            placement="claude_cloud",
            config_dir=self.config_dir,
            timeout_s=10.0,
            poll_s=1.0,
            now=1700000100.0,
            sleep_fn=slp,
            monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.reason), ("refused", "claude_cloud_stale_attempt"))
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(ledger.read_events()), [])

    def test_claude_attempt_expiring_during_poll_fences_and_settles_ledger(self) -> None:
        captured: List[Dict[str, Any]] = []
        state_dir = str(self.root / "state_claude_poll_exp")
        ledger = Ledger(state_dir)
        rec = self._record(node_id="exp-poll", task_id="exp-poll", attempt_id=1)
        ex = cursor_cloud.execute_cursor_cloud(
            rec,
            placement="claude_cloud",
            ledger=ledger,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id="sess_exp_poll"),
        )
        self.assertEqual(ex.status, "submitted")
        # Start collecting at t=50 with 10s left before deadline=60; poll runs out to deadline=60.
        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            placement="claude_cloud",
            config_dir=self.config_dir,
            timeout_s=20.0,
            poll_s=5.0,
            git_runner=lambda *a, **kw: exec_local.CommandResult(0, "", ""),
            now=1700000050.0,
            sleep_fn=slp,
            monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("timeout", "claude_cloud_collect_timeout", 124))
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(ledger.read_events()), [])

    def test_claude_dispatch_enforces_denied_placements_and_releases_lock_during_script(self) -> None:
        # 1. denied_placements blocks claude_cloud at dispatch entry.
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy(
                {self.REPO: {"local_only": False, "repo_class": "normal", "denied_placements": ["claude_cloud"]}},
                legacy,
            )),
            encoding="utf-8",
        )
        called: List[bool] = []
        ledger_deny = Ledger(str(self.root / "state_claude_deny"))
        res_deny = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="cl-deny", task_id="cl-deny"),
            placement="claude_cloud",
            ledger=ledger_deny,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=lambda *a, **kw: (called.append(True), exec_local.CommandResult(0, "", ""))[1],
        )
        self.assertEqual((res_deny.status, res_deny.submitted, res_deny.reason), ("rejected", False, policy.PLACEMENT_DENIED_BY_POLICY_REASON))
        self.assertEqual(called, [])

        # 2. Restore normal policy and verify lock is released during claude_cloud _run_script.
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )
        ledger_lk = Ledger(str(self.root / "state_claude_lock"))
        lock_free: List[bool] = []

        def lock_probing_runner(argv: Any, cwd=None, env=None, timeout=None) -> exec_local.CommandResult:
            lock_free.append(_probe_flock_free(ledger_lk.lock_path))
            sf = Path(argv[argv.index("--spec-file") + 1])
            doc = json.loads(sf.read_text(encoding="utf-8"))
            return exec_local.CommandResult(
                0,
                json.dumps({"ok": True, "lane": "claude-cloud", "dispatch_id": "sess_lk_1", "branch": doc["branch_out"]}) + "\n",
                "",
            )

        res_ok = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="cl-lk", task_id="cl-lk"),
            placement="claude_cloud",
            ledger=ledger_lk,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=lock_probing_runner,
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.dispatch_id), ("submitted", True, "sess_lk_1"))
        self.assertEqual(lock_free, [True], "ledger lock must be free during claude_cloud _run_script")


for _name in dir(tsd.CursorDoneMarkerTests):
    if _name.startswith("test_"):
        setattr(CursorCloudW1DeadWriterAndSecurityTests, _name, None)

for _name in dir(tcc.ClaudeCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(ClaudeCloudW1ExpirySettlementAndLockTests, _name, None)


if __name__ == "__main__":
    unittest.main()
