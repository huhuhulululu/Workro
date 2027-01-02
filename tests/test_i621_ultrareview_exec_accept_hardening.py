"""Regression tests for Item 621 PR B (exec, stop-confirm, accept & reservation hardening)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workro import (  # noqa: E402
    accept_core,
    accept_decide,
    exec_local,
    exec_local_model,
    exec_local_support,
    exec_local_worker,
    host_reservations,
    intake_split,
    ledger as ledger_mod,
    orca_probe,
    orca_stop_confirm,
    rule_bundle,
    split_worker,
)

BASE_SHA = "1" * 40
TIP_SHA = "2" * 40
OTHER_SHA = "3" * 40
DIFF_SHA = "a" * 64
RULES_DIGEST = "b" * 64
REPO_NAME = "example-org/example-repo"
PUSH_URL = "https://github.com/example-org/example-repo.git"


def _make_local_dispatch() -> exec_local_model.DispatchRecord:
    return exec_local_model.DispatchRecord(
        task_id="task-i621",
        node_id="n-writer",
        node_type="implement",
        attempt_id=1,
        fence=1,
        lane="local",
        agent="codex",
        family="openai",
        account_handle="acct-synth",
        model="gpt-5.4",
        effort="medium",
        spec_text="Implement feature safely.",
        target_repo_key=REPO_NAME,
        base_sha=BASE_SHA,
        rules_digest=RULES_DIGEST,
        owned_files=("src/app.py",),
    )


def _make_local_cfg() -> exec_local_model.LocalExecConfig:
    return exec_local_model.LocalExecConfig(
        orca_cmd="orca",
        git_cmd="git",
        repos={REPO_NAME: "/nonexistent/repo"},
        repo_selectors={REPO_NAME: "id:proj_synth_1"},
        worktree_selectors={REPO_NAME: orca_probe.DEFAULT_WORKTREE_MODE},
        agents={"codex": "codex"},
    )


def _make_lane_cfg() -> exec_local_model.LaneConfig:
    return exec_local_model.LaneConfig(
        key="local",
        lane_id="local",
        placement="local",
        status="live",
        entry="orca",
        submit_point="orca_worker_start",
        agent="codex",
    )


class SecondRulesRecheckTests(unittest.TestCase):
    """[S2-1] Second _reverify_rules_at_base preserves retryable non-rules ExecLocalError."""

    def _run_second_reverify(self, second_exc: exec_local_model.ExecLocalError) -> tuple:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-1-") as tmp:
            state_dir = Path(os.path.realpath(tmp)) / "state"
            state_dir.mkdir(mode=0o700)
            repo_dir = Path(os.path.realpath(tmp)) / "repo"
            repo_dir.mkdir(mode=0o700)
            led = ledger_mod.Ledger(str(state_dir))
            dispatch = _make_local_dispatch()
            cfg = _make_local_cfg()
            lane_cfg = _make_lane_cfg()
            saturation = {"ok": True, "saturated": False, "state": "normal", "active_workers": 0, "external_procs": 0}

            calls = {"count": 0}

            def _fake_reverify(*_args, **_kwargs):
                calls["count"] += 1
                if calls["count"] == 1:
                    return RULES_DIGEST
                raise second_exc

            launch_calls = []

            def _launch_runner(argv, **_kwargs):
                launch_calls.append(list(argv))
                return exec_local_model.CommandResult(0, "", "")

            probe_ok = orca_probe.ProbeResult(ok=True, missing_item=None, detail="ok")
            with mock.patch.object(orca_probe, "probe_orca_contract", return_value=probe_ok), \
                    mock.patch.object(exec_local_worker, "_reverify_rules_at_base", side_effect=_fake_reverify):
                res = exec_local_worker._execute_local_orca_worker(
                    dispatch=dispatch,
                    lane_cfg=lane_cfg,
                    cfg=cfg,
                    target_repo_path=str(repo_dir),
                    state_dir=str(state_dir),
                    ledger=led,
                    runner=_launch_runner,
                    launch_runner=_launch_runner,
                    saturation=saturation,
                    ts=1000.0,
                    timeout_s=30.0,
                )
            return res, led.read_events(), launch_calls, calls["count"]

    def test_transient_non_rules_errors_emit_retryable_pre_launch(self) -> None:
        for code in ("base_commit_unverified", "target_repo_missing", "base_fetch_failed"):
            with self.subTest(code=code):
                exc = exec_local_model.ExecLocalError("transient git error", code=code)
                res, events, launch_calls, count = self._run_second_reverify(exc)
                self.assertEqual(count, 2)
                self.assertEqual(launch_calls, [])
                self.assertEqual(res.status, "before_submit_point")
                self.assertFalse(res.submitted)
                self.assertTrue(res.retryable)
                self.assertEqual(res.reason, code)
                self.assertIsNotNone(res.receipt)
                self.assertEqual(res.receipt["kind"], "before_submit_point")
                self.assertEqual(res.receipt["reason"], code)
                self.assertIsNotNone(res.to_fallback_evidence())
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["type"], "receipt")
                self.assertEqual(events[0]["state"], "before_submit_point")
                self.assertEqual(events[0]["reason"], f"before_submit_point:{code}")

    def test_genuine_rules_errors_remain_non_retryable_rejected(self) -> None:
        for code in (rule_bundle.RULES_UNREADABLE_REASON, rule_bundle.RULES_MISMATCH_REASON):
            with self.subTest(code=code):
                exc = exec_local_model.ExecLocalError("rules violation", code=code)
                res, events, launch_calls, count = self._run_second_reverify(exc)
                self.assertEqual(count, 2)
                self.assertEqual(launch_calls, [])
                self.assertEqual(res.status, "rejected")
                self.assertFalse(res.submitted)
                self.assertFalse(res.retryable)
                self.assertEqual(res.reason, code)
                self.assertEqual(events, [])


class ReadWorkerListBoundsTests(unittest.TestCase):
    """[S2-2] _read_worker_list enforces max page limit and total wall-clock deadline."""

    def test_multipage_within_bounds_succeeds(self) -> None:
        pages = [
            {"workers": [{"dispatchId": "ctx_1"}], "nextCursor": "cur_2"},
            {"workers": [{"dispatchId": "ctx_2"}], "nextCursor": "cur_3"},
            {"workers": [{"dispatchId": "ctx_3"}]},
        ]
        seen_cursors = []

        def runner(argv, **_kwargs):
            cur = argv[argv.index("--cursor") + 1] if "--cursor" in argv else None
            seen_cursors.append(cur)
            page = pages[len(seen_cursors) - 1]
            return exec_local_model.CommandResult(0, json.dumps({"ok": True, "result": page}), "")

        err: list[str] = []
        rows = orca_stop_confirm._read_worker_list(
            runner, "orca", "local", "run_1", timeout_s=5.0, max_pages=3, deadline_s=30.0, error_out=err,
        )
        self.assertEqual(rows, [{"dispatchId": "ctx_1"}, {"dispatchId": "ctx_2"}, {"dispatchId": "ctx_3"}])
        self.assertEqual(seen_cursors, [None, "cur_2", "cur_3"])
        self.assertEqual(err, [])

    def test_exceeding_max_pages_fails_closed(self) -> None:
        calls = 0

        def runner(argv, **_kwargs):
            nonlocal calls
            calls += 1
            payload = {
                "ok": True,
                "result": {"workers": [{"dispatchId": f"ctx_{calls}"}], "nextCursor": f"cur_{calls}"},
            }
            return exec_local_model.CommandResult(0, json.dumps(payload), "")

        err: list[str] = []
        rows = orca_stop_confirm._read_worker_list(
            runner, "orca", "local", "run_1", timeout_s=5.0, max_pages=3, deadline_s=30.0, error_out=err,
        )
        self.assertIsNone(rows)
        self.assertEqual(calls, 3)
        self.assertEqual(err, [orca_stop_confirm._WORKER_LIST_PAGE_LIMIT_EXCEEDED])

    def test_exceeding_total_deadline_fails_closed_before_next_page(self) -> None:
        now = [100.0]
        fake_time = types.SimpleNamespace(monotonic=lambda: now[0])
        timeouts = []

        def runner(argv, *, timeout=None, **_kwargs):
            timeouts.append(timeout)
            now[0] += 7.0
            payload = {
                "ok": True,
                "result": {"workers": [{"dispatchId": f"ctx_{len(timeouts)}"}], "nextCursor": f"cur_{len(timeouts)}"},
            }
            return exec_local_model.CommandResult(0, json.dumps(payload), "")

        err: list[str] = []
        with mock.patch.object(exec_local_support, "time", fake_time):
            rows = orca_stop_confirm._read_worker_list(
                runner, "orca", "local", "run_1", timeout_s=15.0, max_pages=10, deadline_s=10.0, error_out=err,
            )
        self.assertIsNone(rows)
        self.assertEqual(timeouts, [10.0, 3.0])
        self.assertEqual(err, [orca_stop_confirm._WORKER_LIST_DEADLINE_EXCEEDED])

    def test_slow_final_page_exceeding_deadline_fails_closed(self) -> None:
        now = [500.0]
        fake_time = types.SimpleNamespace(monotonic=lambda: now[0])
        calls = 0

        def runner(_argv, *, timeout=None, **_kwargs):
            nonlocal calls
            calls += 1
            now[0] += 1.1
            payload = {"ok": True, "result": {"workers": [{"dispatchId": "ctx_final"}]}}
            return exec_local_model.CommandResult(0, json.dumps(payload), "")

        err: list[str] = []
        with mock.patch.object(exec_local_support, "time", fake_time):
            rows = orca_stop_confirm._read_worker_list(
                runner, "orca", "local", "run_1", timeout_s=15.0, max_pages=10, deadline_s=1.0, error_out=err,
            )
        self.assertIsNone(rows)
        self.assertEqual(calls, 1)
        self.assertEqual(err, [orca_stop_confirm._WORKER_LIST_DEADLINE_EXCEEDED])

    def test_confirm_stop_surfaces_page_limit_and_deadline_reason_codes(self) -> None:
        submit = {"sample_ref": "ctx_own", "placement": "local"}

        def _base_runner(page_handler):
            def runner(argv, *, timeout=None, **_kwargs):
                verb = argv[2]
                if verb == "worker-show":
                    return exec_local_model.CommandResult(
                        0,
                        json.dumps({
                            "ok": True,
                            "result": {
                                "dispatchId": "ctx_own",
                                "state": "stopped",
                                "liveness": "exited",
                                "taskId": "task_own",
                                "runId": "run_own",
                                "terminal": "term_own",
                            },
                        }),
                        "",
                    )
                if verb == "task-list":
                    return exec_local_model.CommandResult(
                        0,
                        json.dumps({"ok": True, "result": {"tasks": [{"id": "task_own", "status": "failed"}]}}),
                        "",
                    )
                if verb == "worker-list":
                    return page_handler(argv, timeout)
                raise AssertionError(f"unexpected argv: {argv}")
            return runner

        page_count = [0]

        def infinite_pages(_argv, _timeout):
            page_count[0] += 1
            return exec_local_model.CommandResult(
                0,
                json.dumps({
                    "ok": True,
                    "result": {
                        "workers": [{
                            "dispatchId": "ctx_own",
                            "taskId": "task_own",
                            "agentTerminalHandle": "term_own",
                            "resource": {"worktreeId": "wt_own"},
                            "terminalState": "released",
                        }],
                        "nextCursor": f"cur_{page_count[0]}",
                    },
                }),
                "",
            )

        with mock.patch.object(exec_local_support, "load_local_exec_config", side_effect=exec_local_model.ExecLocalError("no cfg")), \
                mock.patch.object(orca_stop_confirm, "_WORKER_LIST_MAX_PAGES", 2):
            status, reason = orca_stop_confirm.confirm_orca_operator_stop(submit, runner=_base_runner(infinite_pages))
        self.assertEqual((status, reason), (orca_stop_confirm.STOP_UNCONFIRMED, "orca_worker_list_page_limit_exceeded"))
        self.assertEqual(page_count[0], 2)

        now = [200.0]
        fake_time = types.SimpleNamespace(monotonic=lambda: now[0])

        def slow_pages(_argv, _timeout):
            now[0] += 12.0
            return exec_local_model.CommandResult(
                0,
                json.dumps({
                    "ok": True,
                    "result": {"workers": [], "nextCursor": f"cur_slow_{now[0]}"},
                }),
                "",
            )

        with mock.patch.object(exec_local_support, "load_local_exec_config", side_effect=exec_local_model.ExecLocalError("no cfg")), \
                mock.patch.object(exec_local_support, "time", fake_time), \
                mock.patch.object(orca_stop_confirm, "_WORKER_LIST_DEADLINE_SECONDS", 10.0):
            status2, reason2 = orca_stop_confirm.confirm_orca_operator_stop(submit, runner=_base_runner(slow_pages))
        self.assertEqual((status2, reason2), (orca_stop_confirm.STOP_UNCONFIRMED, "orca_worker_list_deadline_exceeded"))


class OpenPrLsRemoteTests(unittest.TestCase):
    """[S2-3] open_pr passes void_accept=False on remote_branch_missing/ls_remote_malformed/ls_remote_ambiguous."""

    def _seed_accept(self, led: ledger_mod.Ledger) -> None:
        led.append({
            "type": "accept",
            "timestamp": 100.0,
            "node": "n-1",
            "node_type": "implement",
            "repo": REPO_NAME,
            "sha": TIP_SHA,
            "diff_sha256": DIFF_SHA,
            "status": "accepted",
        })

    def _make_runner(self, ls_remote_stdout: str):
        def runner(argv, **_kwargs):
            if argv[0] == "git":
                verb = next((tok for tok in argv[1:] if tok in ("push", "ls-remote")), "")
                if verb == "push":
                    return accept_core.CommandResult(0, "", "")
                if verb == "ls-remote":
                    return accept_core.CommandResult(0, ls_remote_stdout, "")
            if argv[0] == "gh" and argv[1:3] == ["pr", "create"]:
                return accept_core.CommandResult(0, f"https://github.com/{REPO_NAME}/pull/42\n", "")
            if argv[0] == "gh" and argv[1:3] == ["pr", "view"]:
                owner, short = REPO_NAME.split("/", 1)
                payload = {
                    "number": 42,
                    "url": f"https://github.com/{REPO_NAME}/pull/42",
                    "state": "OPEN",
                    "headRefName": "feat/i621",
                    "baseRefName": "main",
                    "headRefOid": TIP_SHA,
                    "isCrossRepository": False,
                    "headRepository": {"id": "R_1", "name": short, "nameWithOwner": REPO_NAME},
                    "headRepositoryOwner": {"id": "U_1", "login": owner},
                }
                return accept_core.CommandResult(0, json.dumps(payload), "")
            raise AssertionError(f"unexpected command: {argv}")

        return runner

    def test_non_conflict_ls_remote_failures_preserve_accept_for_retry(self) -> None:
        cases = [
            ("remote_branch_missing", ""),
            ("ls_remote_malformed", "not-a-valid-ls-remote-line\n"),
            (
                "ls_remote_ambiguous",
                f"{TIP_SHA}\trefs/heads/feat/i621\n{OTHER_SHA}\trefs/heads/feat/i621\n",
            ),
        ]
        for expected_reason, bad_stdout in cases:
            with self.subTest(reason=expected_reason), tempfile.TemporaryDirectory(prefix="workro-i621-s2-3-") as tmp:
                root = Path(os.path.realpath(tmp))
                led = ledger_mod.Ledger(str(root / "state"))
                worker = root / "worker"
                worker.mkdir()
                self._seed_accept(led)

                res_fail = accept_decide.open_pr(
                    worker,
                    REPO_NAME,
                    "feat/i621",
                    "main",
                    TIP_SHA,
                    "Title",
                    "Body",
                    push_url=PUSH_URL,
                    ledger=led,
                    node="n-1",
                    diff_sha256=DIFF_SHA,
                    verify_head=False,
                    runner=self._make_runner(bad_stdout),
                    now=200.0,
                )
                self.assertFalse(res_fail.ok)
                self.assertEqual(res_fail.reason, expected_reason)
                events = led.read_events()
                self.assertEqual(events[-1]["type"], "pr_open_failed")
                self.assertEqual(events[-1]["reason"], expected_reason)

                # Retry immediately without re-accepting succeeds because accept was preserved.
                res_ok = accept_decide.open_pr(
                    worker,
                    REPO_NAME,
                    "feat/i621",
                    "main",
                    TIP_SHA,
                    "Title",
                    "Body",
                    push_url=PUSH_URL,
                    ledger=led,
                    node="n-1",
                    diff_sha256=DIFF_SHA,
                    verify_head=False,
                    runner=self._make_runner(f"{TIP_SHA}\trefs/heads/feat/i621\n"),
                    now=201.0,
                )
                self.assertTrue(res_ok.ok, res_ok.detail)
                self.assertEqual(res_ok.pr_number, 42)

    def test_genuine_sha_mismatch_still_voids_accept(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-3-div-") as tmp:
            root = Path(os.path.realpath(tmp))
            led = ledger_mod.Ledger(str(root / "state"))
            worker = root / "worker"
            worker.mkdir()
            self._seed_accept(led)

            res_div = accept_decide.open_pr(
                worker,
                REPO_NAME,
                "feat/i621",
                "main",
                TIP_SHA,
                "Title",
                "Body",
                push_url=PUSH_URL,
                ledger=led,
                node="n-1",
                diff_sha256=DIFF_SHA,
                verify_head=False,
                runner=self._make_runner(f"{OTHER_SHA}\trefs/heads/feat/i621\n"),
                now=200.0,
            )
            self.assertFalse(res_div.ok)
            self.assertEqual(res_div.reason, "remote_branch_sha_mismatch")
            self.assertEqual(led.read_events()[-1]["type"], "reject")


class SplitWorkerBindRetryTests(unittest.TestCase):
    """[S2-4] & [S2-6] Bounded bind_local_worker retry, state persistence, launch_guard cleanup & codex finalize."""

    def _setup_split_env(self, root: Path):
        cfg_dir = root / "cfg"
        cfg_dir.mkdir(mode=0o700)
        work_dir = root / "state" / "split-workers" / "run-a"
        work_dir.mkdir(parents=True, mode=0o700)
        cfg = exec_local_model.LocalExecConfig(
            orca_cmd="orca",
            git_cmd="git",
            repos={REPO_NAME: str(root / "repo")},
            repo_selectors={REPO_NAME: "id:proj_synth_1"},
            worktree_selectors={REPO_NAME: orca_probe.DEFAULT_WORKTREE_MODE},
            agents={"codex": "codex", "claude": "claude"},
        )
        node = {"repo": REPO_NAME, "data_level": "internal"}
        decision = {"placement": "local", "agent": "claude", "model": "claude-sonnet-4-6", "effort": "medium"}
        return cfg_dir, work_dir, cfg, node, decision

    def test_persistent_lock_busy_stop_confirmed_closes_state_cleans_worktree_and_releases_seat(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-4-stop-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir, work_dir, cfg, node, _ = self._setup_split_env(root)
            cfg = exec_local_model.LocalExecConfig(
                orca_cmd="orca",
                git_cmd="git",
                repos={REPO_NAME: str(root / "repo")},
                repo_selectors={REPO_NAME: "id:proj_synth_1"},
                worktree_selectors={REPO_NAME: orca_probe.DEFAULT_WORKTREE_MODE},
                agents={"opencode": "opencode"},
            )
            decision = {"placement": "local", "agent": "opencode", "model": "magpie/gpt-5.4", "effort": "medium"}
            now = [0.0]
            sleeps: list[float] = []

            def clock() -> float:
                return now[0]

            def sleep(dt: float) -> None:
                sleeps.append(dt)
                now[0] += dt

            did = "ctx_split_bind_1"
            term = "term_split_bind_1"
            wt_id = "wt_split_bind_1"
            runner_calls: list[tuple] = []
            observed_launch_id: list[str] = []
            guard_held_during_stop: list[bool] = []

            def fake_runner(argv, *, cwd=None, env=None, timeout=None):
                runner_calls.append((list(argv), timeout))
                if argv[1:3] == ["worktree", "create"]:
                    return exec_local_model.CommandResult(
                        0, json.dumps({"ok": True, "result": {"worktree": {"id": wt_id, "path": str(root / "wt")}}}), "",
                    )
                if argv[1:3] == ["orchestration", "worker-start"]:
                    return exec_local_model.CommandResult(
                        0, f"dispatchId={did} terminal={term} workspace=/tmp/wt\n", "",
                    )
                if argv[1:3] == ["orchestration", "worker-stop"]:
                    guard_held_during_stop.append(host_reservations._launch_lock_held(cfg_dir, observed_launch_id[0]))
                    return exec_local_model.CommandResult(0, json.dumps({"ok": True}), "")
                if argv[1:3] == ["orchestration", "worker-show"]:
                    return exec_local_model.CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "stopped", "liveness": "exited"}}), "",
                    )
                if argv[1:3] == ["worktree", "rm"]:
                    return exec_local_model.CommandResult(0, json.dumps({"ok": True}), "")
                raise AssertionError(f"unexpected argv: {argv}")

            bind_calls = []
            call_times: list[float] = []
            saved_before_retry = {}

            def always_busy(token, fence, launch_id, dispatch_id, terminal_handle, *, config_dir):
                call_times.append(clock())
                bind_calls.append((token, fence, launch_id, dispatch_id, terminal_handle))
                if len(bind_calls) == 1:
                    observed_launch_id.append(launch_id)
                    self.assertTrue(host_reservations._launch_lock_held(Path(config_dir), launch_id))
                elif len(bind_calls) == 2:
                    saved_before_retry.update(json.loads((work_dir / "state.json").read_text(encoding="utf-8")))
                raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")

            released_calls = []

            def spy_release(token, fence, **kwargs):
                released_calls.append((token, fence, kwargs.get("launch_id")))
                return True, None

            with mock.patch.object(split_worker, "_BIND_TIMEOUT_S", 1.0), \
                    mock.patch.object(split_worker, "_BIND_RETRY_BASE_S", 0.1), \
                    mock.patch.object(split_worker, "_BIND_RETRY_MAX_S", 0.4), \
                    mock.patch.object(split_worker, "_derive_split_data_level", return_value=("internal", {})), \
                    mock.patch.object(split_worker, "_load_split_ban_map", return_value={}), \
                    mock.patch.object(exec_local, "load_local_exec_config", return_value=cfg), \
                    mock.patch.object(host_reservations, "reserve", return_value=(True, None)), \
                    mock.patch.object(host_reservations, "bind_local_worker", side_effect=always_busy), \
                    mock.patch.object(host_reservations, "release", side_effect=spy_release):
                with self.assertRaises(intake_split.SplitRefused) as caught:
                    split_worker._start(
                        work_dir,
                        1,
                        f"Base commit: {BASE_SHA}\n# Goal\nTest",
                        BASE_SHA,
                        node,
                        decision,
                        cfg,
                        cfg_dir,
                        fake_runner,
                        fake_runner,
                        seat_timeout_s=10.0,
                        worker_timeout_s=30.0,
                        poll_s=2.0,
                        clock=clock,
                        sleep=sleep,
                        on_stage=None,
                    )

            self.assertEqual(caught.exception.kind, "reservation_lock_timeout")
            self.assertIn("worker stopped", caught.exception.message)
            # Persisted dispatch_id BEFORE retrying bind_local_worker contention.
            self.assertEqual(saved_before_retry.get("status"), "running")
            self.assertEqual(saved_before_retry.get("dispatch_id"), did)
            self.assertEqual(saved_before_retry.get("terminal"), term)
            # Bounded retry with backoff sleeps summing to the bind timeout,
            # and no new bind_local_worker attempt started at or past the deadline.
            self.assertEqual([round(t, 6) for t in call_times], [0.0, 0.1, 0.3, 0.7])
            self.assertTrue(all(t < 1.0 for t in call_times))
            self.assertEqual(len(bind_calls), 4)
            self.assertAlmostEqual(sum(sleeps), 1.0, places=6)
            self.assertAlmostEqual(clock(), 1.0, places=6)
            # worker-stop ran while launch_guard was still held, then worktree was removed.
            self.assertEqual(guard_held_during_stop, [True])
            stop_calls = [(argv, t) for argv, t in runner_calls if argv[1:3] == ["orchestration", "worker-stop"]]
            self.assertEqual(stop_calls, [(["orca", "orchestration", "worker-stop", "--environment", "local", "--dispatch", did], 15.0)])
            rm_calls = [argv for argv, _ in runner_calls if argv[1:3] == ["worktree", "rm"]]
            self.assertEqual(len(rm_calls), 1)
            self.assertIn(f"id:{wt_id}", rm_calls[0])
            # Final state is closed cleanly and the reservation seat was released after launch_guard exited.
            final_state = json.loads((work_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(final_state.get("status"), "closed")
            self.assertEqual(final_state.get("closed_reason"), "split_bind_timeout_stopped")
            self.assertNotIn("worktree_id", final_state)
            self.assertEqual(len(released_calls), 1)
            self.assertEqual(released_calls[0][2], observed_launch_id[0])
            self.assertFalse(host_reservations._launch_lock_held(cfg_dir, observed_launch_id[0]))

    def test_persistent_lock_busy_stop_unconfirmed_attempts_final_bind_and_keeps_running_state(self) -> None:
        for final_bind_succeeds in (False, True):
            with self.subTest(final_bind_succeeds=final_bind_succeeds), \
                    tempfile.TemporaryDirectory(prefix="workro-i621-s2-4-unconf-") as tmp:
                root = Path(os.path.realpath(tmp))
                cfg_dir, work_dir, cfg, node, decision = self._setup_split_env(root)
                now = [0.0]
                sleeps: list[float] = []

                def clock() -> float:
                    return now[0]

                def sleep(dt: float) -> None:
                    sleeps.append(dt)
                    now[0] += dt

                did = "ctx_split_bind_2"
                term = "term_split_bind_2"
                stop_invoked = [False]
                observed_launch_id: list[str] = []

                def fake_runner(argv, *, cwd=None, env=None, timeout=None):
                    if argv[1:3] == ["orchestration", "worker-start"]:
                        return exec_local_model.CommandResult(
                            0, f"dispatchId={did} terminal={term} workspace=/tmp/wt\n", "",
                        )
                    if argv[1:3] == ["orchestration", "worker-stop"]:
                        stop_invoked[0] = True
                        return exec_local_model.CommandResult(1, "", "stop rpc failed")
                    if argv[1:3] == ["orchestration", "worker-show"]:
                        return exec_local_model.CommandResult(
                            0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "running", "liveness": "live"}}), "",
                        )
                    raise AssertionError(f"unexpected argv: {argv}")

                retry_call_times: list[float] = []
                final_bind_calls: list[bool] = []

                def flaky_until_post_stop(token, fence, launch_id, dispatch_id, terminal_handle, *, config_dir):
                    if not observed_launch_id:
                        observed_launch_id.append(launch_id)
                    if stop_invoked[0]:
                        # Final bind attempt must run while launch_guard is still held.
                        final_bind_calls.append(host_reservations._launch_lock_held(Path(config_dir), launch_id))
                        if final_bind_succeeds:
                            return
                        raise host_reservations.HostReservationError("still busy", code="reservation_lock_timeout")
                    retry_call_times.append(clock())
                    raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")

                released_calls = []

                with mock.patch.object(split_worker, "_BIND_TIMEOUT_S", 1.0), \
                        mock.patch.object(split_worker, "_BIND_RETRY_BASE_S", 0.1), \
                        mock.patch.object(split_worker, "_BIND_RETRY_MAX_S", 0.4), \
                        mock.patch.object(split_worker, "_derive_split_data_level", return_value=("internal", {})), \
                        mock.patch.object(split_worker, "_load_split_ban_map", return_value={}), \
                        mock.patch.object(exec_local, "load_local_exec_config", return_value=cfg), \
                        mock.patch.object(host_reservations, "reserve", return_value=(True, None)), \
                        mock.patch.object(host_reservations, "bind_local_worker", side_effect=flaky_until_post_stop), \
                        mock.patch.object(host_reservations, "release", side_effect=lambda *a, **k: (released_calls.append(a), (True, None))[1]):
                    with self.assertRaises(intake_split.SplitRefused) as caught:
                        split_worker._start(
                            work_dir,
                            1,
                            f"Base commit: {BASE_SHA}\n# Goal\nTest",
                            BASE_SHA,
                            node,
                            decision,
                            cfg,
                            cfg_dir,
                            fake_runner,
                            fake_runner,
                            seat_timeout_s=10.0,
                            worker_timeout_s=30.0,
                            poll_s=2.0,
                            clock=clock,
                            sleep=sleep,
                            on_stage=None,
                        )

                self.assertEqual(caught.exception.kind, "reservation_lock_timeout")
                self.assertIn("stop_unconfirmed", caught.exception.message)
                self.assertIn("worker_still_live", caught.exception.message)
                self.assertIn("final_bind=bound" if final_bind_succeeds else "final_bind=unbound", caught.exception.message)
                # Retry loop never started an attempt at or past deadline.
                self.assertEqual([round(t, 6) for t in retry_call_times], [0.0, 0.1, 0.3, 0.7])
                # Exactly one final bind attempt occurred after unconfirmed stop while launch_guard was held.
                self.assertEqual(final_bind_calls, [True])
                # Seat was NOT released, and state.json preserves running + dispatch_id for recovery.
                self.assertEqual(released_calls, [])
                persisted = json.loads((work_dir / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(persisted.get("status"), "running")
                self.assertEqual(persisted.get("dispatch_id"), did)
                self.assertEqual(persisted.get("terminal"), term)
                self.assertFalse(host_reservations._launch_lock_held(cfg_dir, observed_launch_id[0]))

    def test_transient_lock_busy_retries_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-4-ok-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir, work_dir, cfg, node, decision = self._setup_split_env(root)
            now = [0.0]
            sleeps: list[float] = []
            did, term = "ctx_split_ok_1", "term_split_ok_1"

            def fake_start(argv, **_kwargs):
                return exec_local_model.CommandResult(0, f"dispatchId={did} terminal={term}\n", "")

            attempts = [0]

            def flaky_bind(*_args, **_kwargs):
                attempts[0] += 1
                if attempts[0] <= 2:
                    raise host_reservations.HostReservationError("busy", code="reservation_lock_timeout")

            with mock.patch.object(split_worker, "_derive_split_data_level", return_value=("internal", {})), \
                    mock.patch.object(split_worker, "_load_split_ban_map", return_value={}), \
                    mock.patch.object(exec_local, "load_local_exec_config", return_value=cfg), \
                    mock.patch.object(host_reservations, "reserve", return_value=(True, None)), \
                    mock.patch.object(host_reservations, "bind_local_worker", side_effect=flaky_bind):
                state = split_worker._start(
                    work_dir,
                    1,
                    f"Base commit: {BASE_SHA}\n# Goal\nTest",
                    BASE_SHA,
                    node,
                    decision,
                    cfg,
                    cfg_dir,
                    fake_start,
                    fake_start,
                    seat_timeout_s=10.0,
                    worker_timeout_s=30.0,
                    poll_s=2.0,
                    clock=lambda: now[0],
                    sleep=lambda dt: (sleeps.append(dt), now.__setitem__(0, now[0] + dt)),
                    on_stage=None,
                )
            self.assertEqual(attempts[0], 3)
            self.assertEqual(sleeps, [0.1, 0.2])
            self.assertEqual(state["dispatch_id"], did)

    def test_codex_finalize_closure_covers_all_exit_paths(self) -> None:
        scenarios = [
            (
                "submitted",
                exec_local_model.CommandResult(0, "dispatchId=ctx_cdx_1 terminal=term_cdx_1\n", ""),
                None,
                ("submitted", True, "ctx_cdx_1"),
            ),
            (
                "refused",
                exec_local_model.CommandResult(
                    1,
                    json.dumps({"ok": False, "error": {"code": "runtime_unavailable", "message": "Could not read Orca runtime metadata"}}),
                    "",
                ),
                split_worker._StartNotMade,
                ("rejected", False, None),
            ),
            (
                "unknown_submitted",
                exec_local_model.CommandResult(0, "unparseable-output\n", ""),
                intake_split.SplitRefused,
                ("unknown_submitted", None, None),
            ),
        ]
        for label, cmd_res, expected_exc, expected_fin in scenarios:
            with self.subTest(scenario=label), tempfile.TemporaryDirectory(prefix="workro-i621-s2-6-") as tmp:
                root = Path(os.path.realpath(tmp))
                cfg_dir, work_dir, cfg, node, _ = self._setup_split_env(root)
                decision = {"placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "medium"}
                finalized = []

                class _DummyLock:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_a):
                        return False

                def spy_finalize(cdir, **kwargs):
                    finalized.append((cdir, kwargs))

                with mock.patch.object(split_worker, "_derive_split_data_level", return_value=("internal", {})), \
                        mock.patch.object(split_worker, "_load_split_ban_map", return_value={}), \
                        mock.patch.object(exec_local, "load_local_exec_config", return_value=cfg), \
                        mock.patch.object(exec_local, "_orca_oauth_select_lock", return_value=_DummyLock()), \
                        mock.patch.object(exec_local, "_prepare_orca_oauth_codex_launch", return_value=(None, None)), \
                        mock.patch.object(exec_local, "_finalize_orca_oauth_codex_launch", side_effect=spy_finalize), \
                        mock.patch.object(host_reservations, "reserve", return_value=(True, None)), \
                        mock.patch.object(host_reservations, "bind_local_worker"), \
                        mock.patch.object(host_reservations, "release", return_value=(True, None)):
                    call = lambda: split_worker._start(
                        work_dir,
                        1,
                        f"Base commit: {BASE_SHA}\n# Goal\nTest",
                        BASE_SHA,
                        node,
                        decision,
                        cfg,
                        cfg_dir,
                        lambda *_a, **_k: cmd_res,
                        lambda *_a, **_k: cmd_res,
                        seat_timeout_s=10.0,
                        worker_timeout_s=30.0,
                        poll_s=2.0,
                        clock=lambda: 0.0,
                        sleep=lambda _dt: None,
                        on_stage=None,
                    )
                    if expected_exc is None:
                        call()
                    else:
                        with self.assertRaises(expected_exc):
                            call()

                self.assertEqual(len(finalized), 1)
                got_dir, got_kw = finalized[0]
                self.assertEqual(got_dir, cfg_dir)
                self.assertEqual(
                    (got_kw["status"], got_kw["submitted"], got_kw["dispatch_id"]),
                    expected_fin,
                )
                self.assertEqual(got_kw["orca_cmd"], "orca")
                self.assertEqual(got_kw["account_handle"], "split-worker")
                self.assertEqual(got_kw["timeout_s"], 30.0)

        # Also exercise the finally-block finalize path when _save_state fails before runner_invoked.
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-6-fin-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir, work_dir, cfg, node, _ = self._setup_split_env(root)
            decision = {"placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "medium"}
            finalized = []

            class _DummyLock:
                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            with mock.patch.object(split_worker, "_derive_split_data_level", return_value=("internal", {})), \
                    mock.patch.object(split_worker, "_load_split_ban_map", return_value={}), \
                    mock.patch.object(exec_local, "load_local_exec_config", return_value=cfg), \
                    mock.patch.object(exec_local, "_orca_oauth_select_lock", return_value=_DummyLock()), \
                    mock.patch.object(exec_local, "_prepare_orca_oauth_codex_launch", return_value=(None, None)), \
                    mock.patch.object(exec_local, "_finalize_orca_oauth_codex_launch", side_effect=lambda cdir, **kw: finalized.append((cdir, kw))), \
                    mock.patch.object(split_worker, "_save_state", side_effect=OSError("disk full")), \
                    mock.patch.object(host_reservations, "reserve", return_value=(True, None)), \
                    mock.patch.object(host_reservations, "release", return_value=(True, None)):
                with self.assertRaises(OSError):
                    split_worker._start(
                        work_dir,
                        1,
                        f"Base commit: {BASE_SHA}\n# Goal\nTest",
                        BASE_SHA,
                        node,
                        decision,
                        cfg,
                        cfg_dir,
                        lambda *_a, **_k: exec_local_model.CommandResult(0, "", ""),
                        lambda *_a, **_k: exec_local_model.CommandResult(0, "", ""),
                        seat_timeout_s=10.0,
                        worker_timeout_s=30.0,
                        poll_s=2.0,
                        clock=lambda: 0.0,
                        sleep=lambda _dt: None,
                        on_stage=None,
                    )
            self.assertEqual(len(finalized), 1)
            self.assertEqual(
                (finalized[0][1]["status"], finalized[0][1]["submitted"], finalized[0][1]["dispatch_id"]),
                ("rejected", False, None),
            )


class StopIdentityBatchFlushTests(unittest.TestCase):
    """[S2-7] _StopIdentityLookups batches persistence into a single atomic write on flush()."""

    def test_multiple_remembers_perform_single_atomic_write_on_flush(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-7-") as tmp:
            state_dir = Path(os.path.realpath(tmp))
            writes = []
            real_write = exec_local_support._atomic_write_bytes

            def spy_write(dest: str, payload: bytes) -> None:
                writes.append(dest)
                real_write(dest, payload)

            lookups = orca_stop_confirm._StopIdentityLookups(
                runner=lambda *a, **k: exec_local_model.CommandResult(0, '{"ok":true}', ""),
                command="orca",
                environment="local",
                run_id="run_1",
                timeout_s=5.0,
                state_dir=state_dir,
            )
            lookups.identities = {}
            with mock.patch.object(exec_local_support, "_atomic_write_bytes", side_effect=spy_write):
                for idx in range(5):
                    lookups._remember(f"ctx_batch_{idx}", (f"task_{idx}", f"term_{idx}", f"wt_{idx}"))
                self.assertEqual(len(writes), 0)
                lookups.flush()
                self.assertEqual(len(writes), 1)
                # Second flush with no new updates is a no-op.
                lookups.flush()
                self.assertEqual(len(writes), 1)

            persisted = json.loads((state_dir / "orca-stop-identities.json").read_text(encoding="utf-8"))
            self.assertEqual(
                persisted,
                {"local": {f"ctx_batch_{i}": [f"task_{i}", f"term_{i}", f"wt_{i}"] for i in range(5)}},
            )

    def test_confirm_stop_flushes_once_for_multiple_sparse_dispatches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s2-7-e2e-") as tmp:
            state_dir = Path(os.path.realpath(tmp))
            submit = {"sample_ref": "ctx_own", "placement": "local"}
            sparse_ids = [f"ctx_other{i}" for i in range(4)]

            def runner(argv, **_kwargs):
                verb = argv[2]
                if verb == "worker-show":
                    did = argv[argv.index("--dispatch") + 1]
                    if did == "ctx_own":
                        return exec_local_model.CommandResult(
                            0,
                            json.dumps({
                                "ok": True,
                                "result": {
                                    "dispatchId": "ctx_own",
                                    "state": "stopped",
                                    "liveness": "exited",
                                    "taskId": "task_own",
                                    "runId": "run_own",
                                    "terminal": "term_own",
                                },
                            }),
                            "",
                        )
                    return exec_local_model.CommandResult(
                        0,
                        json.dumps({
                            "ok": True,
                            "result": {
                                "dispatchId": did,
                                "taskId": f"task_{did}",
                                "agentTerminalHandle": f"term_{did}",
                                "worktreeId": f"wt_{did}",
                            },
                        }),
                        "",
                    )
                if verb == "task-list":
                    return exec_local_model.CommandResult(
                        0,
                        json.dumps({"ok": True, "result": {"tasks": [{"id": "task_own", "status": "failed"}]}}),
                        "",
                    )
                if verb == "worker-list":
                    workers = [{
                        "dispatchId": "ctx_own",
                        "taskId": "task_own",
                        "agentTerminalHandle": "term_own",
                        "resource": {"worktreeId": "wt_own"},
                        "terminalState": "released",
                    }]
                    for did in sparse_ids:
                        workers.append({"dispatchId": did, "terminalState": "active"})
                    return exec_local_model.CommandResult(
                        0, json.dumps({"ok": True, "result": {"workers": workers}}), "",
                    )
                raise AssertionError(f"unexpected argv: {argv}")

            writes = []
            real_write = exec_local_support._atomic_write_bytes

            def spy_write(dest: str, payload: bytes) -> None:
                writes.append(dest)
                real_write(dest, payload)

            with mock.patch.object(exec_local_support, "load_local_exec_config", side_effect=exec_local_model.ExecLocalError("no cfg")), \
                    mock.patch.object(exec_local_support, "_atomic_write_bytes", side_effect=spy_write):
                status, detail = orca_stop_confirm.confirm_orca_operator_stop(
                    submit, runner=runner, state_dir=state_dir,
                )

            self.assertEqual((status, detail), (orca_stop_confirm.STOP_CONFIRMED, "stopped"))
            self.assertEqual(len(writes), 1)
            persisted = json.loads((state_dir / "orca-stop-identities.json").read_text(encoding="utf-8"))
            self.assertEqual(set(persisted["local"].keys()), set(sparse_ids))


class PushCredentialArgsTests(unittest.TestCase):
    """[S2-5] Shared _push_git_credential_args helper in accept_core used by accept_decide."""

    def test_helper_output_and_accept_decide_usage(self) -> None:
        self.assertEqual(accept_core._push_git_credential_args(None), [])
        cred = accept_core.PushCredential(host="github.com", helper="/usr/local/bin/git-helper")
        self.assertEqual(
            accept_core._push_git_credential_args(cred),
            [
                "-c", "credential.https://github.com.helper=",
                "-c", "credential.https://github.com.helper=/usr/local/bin/git-helper",
            ],
        )
        self.assertIs(accept_decide._push_git_credential_args, accept_core._push_git_credential_args)
        src = (SRC_DIR / "workro" / "accept_decide.py").read_text(encoding="utf-8")
        self.assertNotIn("credential.https://", src)
        self.assertGreaterEqual(src.count("_push_git_credential_args("), 2)


class HostReservationsDedupTests(unittest.TestCase):
    """[S1-8], [S1-9], [S1-10] Env scrubber reuse, shared _flock_file, and _release_marker_for_entry reuse."""

    def test_s1_8_scrubbed_orca_env_delegates_without_cycle_or_regression(self) -> None:
        secret_keys = (
            "OPENAI" + "_API_KEY",
            "GITHUB" + "_TOKEN",
            "AWS" + "_SECRET_ACCESS_KEY",
            "WORKRO_PUSH_" + "CREDENTIAL",
            "ORCA_" + "COOKIE",
            "PG" + "PASSWORD",
            "DATABASE" + "PASSWORD",
            "Authori" + "zation",
            "MY" + "TOKEN",
            "MY" + "SECRET",
            "MY" + "PASSWD",
            "MY" + "PRIVATE_KEY",
            "MY" + "API_KEY",
            "MY" + "ACCESS_KEY",
            "AUTH" + "HEADER",
        )
        fake_env = {
            "HOME": "/tmp/home-synth",
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            **{k: f"synthetic-val-{idx}" for idx, k in enumerate(secret_keys)},
        }
        with mock.patch.dict(os.environ, fake_env, clear=True), \
                mock.patch.object(
                    exec_local_support,
                    "_scrubbed_worker_env",
                    wraps=exec_local_support._scrubbed_worker_env,
                ) as spy_scrub:
            out = host_reservations._scrubbed_orca_env()

        spy_scrub.assert_called_once_with()
        self.assertEqual(out["LANG"], "C.UTF-8")
        self.assertEqual(out["PATH"], "/usr/bin:/bin:/tmp/home-synth/.local/bin")
        for secret_key in secret_keys:
            self.assertNotIn(secret_key, out)

        # Standalone import order independence check (no circular import).
        env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import workro.host_reservations as hr; assert isinstance(hr._scrubbed_orca_env(), dict)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_s1_9_host_lock_and_entry_peers_lock_share_flock_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s1-9-") as tmp:
            cfg_dir = Path(os.path.realpath(tmp))
            seen_labels = []
            real_flock = host_reservations._flock_file

            def spy_flock(lock_file, timeout_s, *, label):
                seen_labels.append((lock_file.name, label))
                return real_flock(lock_file, timeout_s, label=label)

            with mock.patch.object(host_reservations, "_flock_file", side_effect=spy_flock):
                with host_reservations._host_lock(cfg_dir, 0.5):
                    with host_reservations._entry_peers_lock(cfg_dir, 0.5):
                        pass

            self.assertEqual(
                seen_labels,
                [
                    (host_reservations.LOCK_FILENAME, "reservation lock"),
                    (host_reservations.ENTRY_PEERS_LOCK_FILENAME, "entry-peers lock"),
                ],
            )

            # Contention timeout preserves exact error code and label.
            with host_reservations._host_lock(cfg_dir, 0.5):
                with self.assertRaises(host_reservations.HostReservationError) as host_err:
                    with host_reservations._host_lock(cfg_dir, 0.0):
                        pass
            self.assertEqual(host_err.exception.code, "reservation_lock_timeout")
            self.assertIn("reservation lock", str(host_err.exception))

            with host_reservations._entry_peers_lock(cfg_dir, 0.5):
                with self.assertRaises(host_reservations.HostReservationError) as peers_err:
                    with host_reservations._entry_peers_lock(cfg_dir, 0.0):
                        pass
            self.assertEqual(peers_err.exception.code, "reservation_lock_timeout")
            self.assertIn("entry-peers lock", str(peers_err.exception))

            # Symlink lock file is rejected fail-closed.
            sym_dir = cfg_dir / "sym"
            sym_dir.mkdir()
            target = cfg_dir / "target.lock"
            target.write_text("", encoding="utf-8")
            os.symlink(str(target), str(sym_dir / host_reservations.ENTRY_PEERS_LOCK_FILENAME))
            with self.assertRaises(host_reservations.HostReservationError) as sym_err:
                with host_reservations._entry_peers_lock(sym_dir, 0.1):
                    pass
            self.assertEqual(sym_err.exception.code, "reservation_lock_invalid")

    def test_s1_10_release_calls_release_marker_for_entry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-i621-s1-10-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir(mode=0o700)
            state_dir = root / "state"
            state_dir.mkdir(mode=0o700)
            led = ledger_mod.Ledger(str(state_dir))

            ok, reason = host_reservations.reserve(
                "local",
                "local",
                "tok-s1-10",
                1,
                state_dir,
                cap=4,
                config_dir=cfg_dir,
                node_id="n-1",
                task_id="task-1",
                attempt_id=1,
                now=1000.0,
            )
            self.assertTrue(ok, reason)
            led.append({
                "type": "submit",
                "timestamp": 1001.0,
                "node": "n-1",
                "graph": "task-1",
                "attempt": 1,
                "fence": 1,
                "status": "submitted",
                "placement": "local",
            })

            with mock.patch.object(
                host_reservations,
                "_release_marker_for_entry",
                wraps=host_reservations._release_marker_for_entry,
            ) as spy_marker:
                rel_ok, rel_reason = host_reservations.release(
                    "tok-s1-10", 1, config_dir=cfg_dir, now=1002.0,
                )

            self.assertTrue(rel_ok, rel_reason)
            spy_marker.assert_called_once()
            doc = json.loads((cfg_dir / host_reservations.REGISTRY_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(
                doc["released"],
                [{
                    "attempt_token": "tok-s1-10",
                    "fence": 1,
                    "state_dir": str(state_dir),
                    "node_id": "n-1",
                    "task_id": "task-1",
                    "attempt_id": 1,
                }],
            )


if __name__ == "__main__":
    unittest.main()
