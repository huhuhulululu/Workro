"""Tests for serialized host-wide OAuth Codex account rotation, lock scope, and pending guard.

Synthetic fixtures only: no real hostnames, emails, or account handles.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from tests._helpers_accept_exec import (
    E_BASE_SHA as BASE_SHA,
    SYNTH_PROJECT_ID,
    _FakeEnv,
    _make_fake_runner,
    _make_valid_dispatch,
    orca_lane,
    run_exec,
)
from tests.synthetic_shapes import mail_address
from workro import exec_local, orca_probe, readings
from workro.exec_local import CommandResult, LANE_IMPLEMENT, LANE_NON_REPO, execute_local
from workro.exec_local_model import LaneConfig
from workro.exec_local_validate import _parse_lanes_config_doc
from workro.ledger import Ledger


def _real_temp_dir():
    """Context manager yielding a realpath-resolved temporary directory (macOS symlink safe)."""
    td = tempfile.TemporaryDirectory()
    return _RealTempDir(td)


class _RealTempDir:
    def __init__(self, td: tempfile.TemporaryDirectory) -> None:
        self._td = td
        self.path = Path(os.path.realpath(td.name))

    def __enter__(self) -> Path:
        return self.path

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._td.cleanup()


def _oauth_handle(raw_id: str) -> str:
    return readings._normalize_account_handle(f"orca_oauth/{raw_id}")


def _is_flock_held_by_another_fd(lock_path: Path) -> bool:
    fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _write_lanes(cfg_dir: Path, lanes: List[Dict[str, Any]]) -> None:
    (cfg_dir / "lanes.json").write_text(json.dumps({"lanes": lanes}), encoding="utf-8")


def _oauth_lane(lane_id: str = LANE_IMPLEMENT, **extra: Any) -> Dict[str, Any]:
    doc = orca_lane(lane_id, agent="codex", reject_codes=[17, "selector_not_found"])
    doc["key"] = "oauth"
    doc.update(extra)
    return doc


def _setup_oauth_env(root: Path, *, lanes: Optional[List[Dict[str, Any]]] = None) -> _FakeEnv:
    h = _FakeEnv(root)
    if lanes is None:
        lanes = [
            _oauth_lane(LANE_IMPLEMENT),
            orca_lane("local_codex_direct", agent="codex", key="direct"),
            orca_lane("local_claude", agent="claude", key="direct"),
            {
                "id": LANE_NON_REPO,
                "agent": "codex",
                "placement": "local",
                "status": "live",
                "entry": str(h.non_repo_script),
                "submit_point": "non_repo_entry_invoked",
                "reject_codes": [19],
            },
        ]
    _write_lanes(h.config_dir, lanes)
    return h


def _wrap_oauth_runner(
    h: _FakeEnv,
    *,
    accounts: Sequence[Mapping[str, Any]],
    on_list: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    on_select: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    on_show: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    on_start: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    worker_start_result: Optional[Any] = None,
    worker_start_exc: Optional[BaseException] = None,
) -> Any:
    base = _make_fake_runner(
        h,
        worker_start_result=worker_start_result,
        worker_start_exc=worker_start_exc,
    )
    seq: List[List[str]] = []

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        cmd = list(argv)
        seq.append(cmd)
        if cmd[:3] == ["orca", "account", "list"]:
            if on_list is not None:
                res = on_list(cmd)
                if res is not None:
                    return res
            return CommandResult(
                0,
                json.dumps({"ok": True, "result": {"accounts": [dict(a) for a in accounts]}}),
                "",
            )
        if cmd[:3] == ["orca", "account", "select"]:
            if on_select is not None:
                res = on_select(cmd)
                if res is not None:
                    return res
            acct = cmd[cmd.index("--account") + 1]
            return CommandResult(
                0,
                json.dumps({"ok": True, "result": {"activeAccountId": acct}}),
                "",
            )
        if cmd[:3] == ["orca", "orchestration", "worker-show"]:
            if on_show is not None:
                res = on_show(cmd)
                if res is not None:
                    return res
            did = cmd[cmd.index("--dispatch") + 1]
            return CommandResult(
                0,
                json.dumps({"ok": True, "result": {"dispatchId": did, "state": "ready", "liveness": "live"}}),
                "",
            )
        if cmd[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in cmd:
            if on_start is not None:
                res = on_start(cmd)
                if res is not None:
                    return res
        return base(cmd, cwd=cwd, env=env, timeout=timeout)

    runner.seq = seq  # type: ignore[attr-defined]
    runner.base_calls = base.calls  # type: ignore[attr-defined]
    return runner


class FakeClock:
    """Deterministic clock/sleep pair avoiding real wall-clock waits in timeout tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.now += dt


class OrcaProbeAccountArgvTests(unittest.TestCase):
    def test_builders_and_system_account_refusal(self) -> None:
        self.assertEqual(
            orca_probe.build_account_list_argv("orca", agent="codex"),
            ["orca", "account", "list", "--agent", "codex", "--json"],
        )
        self.assertEqual(
            orca_probe.build_account_select_argv("orca", agent="codex", account="raw-acct-1"),
            ["orca", "account", "select", "--agent", "codex", "--account", "raw-acct-1", "--json"],
        )
        self.assertEqual(
            orca_probe.build_worker_show_argv("orca", "ctx_worker_0001"),
            ["orca", "orchestration", "worker-show", "--environment", "local", "--dispatch", "ctx_worker_0001", "--json"],
        )
        for bad_acct in (
            "system",
            "SYSTEM",
            "codex-system-default",
            "Codex-System-Default",
            "",
            "   ",
            "raw id",
            "raw\nid",
            " raw-1",
        ):
            with self.subTest(bad_acct=bad_acct), self.assertRaises(ValueError):
                orca_probe.build_account_select_argv("orca", agent="codex", account=bad_acct)
        with self.assertRaises(ValueError):
            orca_probe.build_account_list_argv("orca", agent="bogus")
        with self.assertRaises(ValueError):
            orca_probe.build_worker_show_argv("orca", "bad id")

    def test_lane_config_key_plumbing_and_backwards_compat(self) -> None:
        legacy = LaneConfig(
            lane_id="l1", placement="local", status="live", entry="orca", submit_point="sp",
        )
        self.assertIsNone(legacy.key)
        parsed = _parse_lanes_config_doc({"lanes": [_oauth_lane("l-oauth"), orca_lane("l-plain", agent="codex")]})
        self.assertEqual(parsed["l-oauth"].key, "oauth")
        self.assertIsNone(parsed["l-plain"].key)


class OAuthCodexSelectTests(unittest.TestCase):
    def test_four_account_pool_rotation_lock_write_ahead_and_fast_clear(self) -> None:
        pool = [f"raw-codex-pool-{i}" for i in range(1, 5)]
        handles = [_oauth_handle(raw_id) for raw_id in pool]
        self.assertEqual(len(set(handles)), 4)

        accounts_payload = [
            {"id": "codex-system-default"},
            {"id": pool[0]},
            {"accountId": pool[1]},
            {"id": f" {pool[2]} "},
            {"id": pool[3]},
        ]

        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            lock_path = h.config_dir / ".orca-oauth-select.lock"
            pending_path = h.config_dir / ".orca-oauth-pending.json"

            for idx, (raw_id, handle) in enumerate(zip(pool, handles), start=1):
                observed: Dict[str, Any] = {}

                def _on_list(_cmd: List[str]) -> Optional[CommandResult]:
                    observed["list_locked"] = _is_flock_held_by_another_fd(lock_path)
                    return None

                def _on_select(cmd: List[str]) -> Optional[CommandResult]:
                    observed["select_locked"] = _is_flock_held_by_another_fd(lock_path)
                    observed["selected"] = cmd[cmd.index("--account") + 1]
                    return None

                def _on_start(cmd: List[str]) -> Optional[CommandResult]:
                    observed["start_locked"] = _is_flock_held_by_another_fd(lock_path)
                    observed["pending_exists_at_start"] = pending_path.exists()
                    if pending_path.exists():
                        raw_txt = pending_path.read_text(encoding="utf-8")
                        observed["pending_raw_text"] = raw_txt
                        observed["pending_doc"] = json.loads(raw_txt)
                    return None

                runner = _wrap_oauth_runner(
                    h,
                    accounts=accounts_payload,
                    on_list=_on_list,
                    on_select=_on_select,
                    on_start=_on_start,
                )
                res = run_exec(
                    h,
                    runner,
                    task_id=f"task-rot-{idx}",
                    node_id=f"n-rot-{idx}",
                    account_handle=handle,
                    now=1700000000.0 + idx,
                )
                self.assertEqual(res.status, "submitted", res)
                self.assertTrue(observed.get("list_locked"))
                self.assertTrue(observed.get("select_locked"))
                self.assertTrue(observed.get("start_locked"))
                self.assertEqual(observed.get("selected"), raw_id)
                self.assertTrue(observed.get("pending_exists_at_start"))
                self.assertEqual(
                    observed["pending_doc"],
                    {
                        "dispatch_id": None,
                        "account_handle": handle,
                        "reason": "orca_oauth_launch_in_progress",
                        "recorded_at": 1700000000.0 + idx,
                    },
                )
                self.assertNotIn(raw_id, observed["pending_raw_text"])
                self.assertFalse(pending_path.exists())
                # Fast path (state=ready) must make zero worker-show calls.
                shows = [c for c in runner.seq if c[:3] == ["orca", "orchestration", "worker-show"]]
                self.assertEqual(shows, [])
                # Release slot by recording a completed report so subsequent pool dispatches do not hit soft cap.
                exec_local.record_worker_report(
                    res,
                    {"dispatch_id": res.dispatch_id, "exit_code": 0},
                    ledger=h.ledger,
                    runner=runner,
                    config_dir=h.config_dir,
                    now=1700000100.0 + idx,
                )

    def test_resolved_orca_agent_override_and_non_codex_skip(self) -> None:
        with _real_temp_dir() as root:
            h = _setup_oauth_env(
                root,
                lanes=[
                    orca_lane("lane_agy_to_codex_override", agent="agy", orca_agent="codex", key="direct"),
                    orca_lane("lane_agy_cfg_map", agent="agy", key="direct"),
                    orca_lane("lane_claude_local", agent="claude", key="direct"),
                    {
                        "id": LANE_NON_REPO,
                        "agent": "codex",
                        "placement": "local",
                        "status": "live",
                        "entry": str(root / "bin" / "non-repo.sh"),
                        "submit_point": "non_repo_entry_invoked",
                        "reject_codes": [19],
                    },
                ],
            )
            # Fix non_repo entry path to h.non_repo_script and map agy->codex in local-exec.json for lane_agy_cfg_map.
            lanes_doc = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
            lanes_doc["lanes"][-1]["entry"] = str(h.non_repo_script)
            (h.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

            local_exec_doc = json.loads((h.config_dir / "local-exec.json").read_text(encoding="utf-8"))
            local_exec_doc["agents"] = {"agy": "codex"}
            (h.config_dir / "local-exec.json").write_text(json.dumps(local_exec_doc), encoding="utf-8")

            pending_path = h.config_dir / ".orca-oauth-pending.json"
            pending_path.write_text(
                json.dumps({
                    "dispatch_id": None,
                    "account_handle": "acct-prev01",
                    "reason": "orca_oauth_launch_in_progress",
                    "recorded_at": 1700000000.0,
                }),
                encoding="utf-8",
            )

            # 1. lane_cfg.orca_agent="codex" with logical agent="agy" MUST honor pending guard.
            r1 = _wrap_oauth_runner(h, accounts=[])
            res1 = run_exec(
                h, r1, base_lane=LANE_IMPLEMENT, lane="lane_agy_to_codex_override",
                agent="agy", model="gemini-2.5-pro", node_type="implement",
                task_id="task-ovr-1", node_id="n-ovr-1", now=1700000010.0,
            )
            self.assertEqual((res1.status, res1.reason, res1.submitted, res1.slot_kept),
                             ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in r1.seq))

            # 2. cfg.agents["agy"] == "codex" MUST also honor pending guard.
            r2 = _wrap_oauth_runner(h, accounts=[])
            res2 = run_exec(
                h, r2, base_lane=LANE_IMPLEMENT, lane="lane_agy_cfg_map",
                agent="agy", model="gemini-2.5-pro", node_type="implement",
                task_id="task-ovr-2", node_id="n-ovr-2", now=1700000011.0,
            )
            self.assertEqual((res2.status, res2.reason), ("before_submit_point", "orca_oauth_binding_unconfirmed"))

            # 3. resolved_orca_agent == "claude" skips lock and pending guard completely.
            r3 = _wrap_oauth_runner(h, accounts=[])
            res3 = run_exec(
                h, r3, base_lane=LANE_IMPLEMENT, lane="lane_claude_local",
                agent="claude", model="claude-sonnet-4-6", node_type="implement",
                task_id="task-claude-1", node_id="n-claude-1", now=1700000012.0,
            )
            self.assertEqual(res3.status, "submitted", res3)
            self.assertFalse(any(c[:2] == ["orca", "account"] for c in r3.seq))
            self.assertTrue(pending_path.exists())

            # 4. local_non_repo skips lock and pending guard even with agent="codex".
            r4 = _wrap_oauth_runner(h, accounts=[])
            res4 = run_exec(
                h, r4, base_lane=LANE_NON_REPO,
                agent="codex", model="gpt-5.4",
                task_id="task-nonrepo-1", node_id="n-nonrepo-1", now=1700000013.0,
            )
            self.assertEqual(res4.status, "completed", res4)
            self.assertFalse(any(c[:2] == ["orca", "account"] for c in r4.seq))
            self.assertTrue(pending_path.exists())

    def test_non_ready_starting_holds_lock_until_worker_show_confirms_ready(self) -> None:
        with _real_temp_dir() as root:
            h1 = _setup_oauth_env(root)
            state2 = root / "state2"
            ledger2 = Ledger(str(state2))
            handle1 = _oauth_handle("raw-codex-1")
            handle2 = _oauth_handle("raw-codex-2")
            accounts = [{"id": "raw-codex-1"}, {"id": "raw-codex-2"}]
            lock_path = h1.config_dir / ".orca-oauth-select.lock"
            pending_path = h1.config_dir / ".orca-oauth-pending.json"

            in_poll = threading.Event()
            release_ready = threading.Event()
            timeline: List[str] = []
            show_calls = {"n": 0}
            fake_ws = root / "orca-workspaces" / "ws-starting"
            fake_ws.mkdir(parents=True, exist_ok=True)
            starting_receipt = orca_probe.format_receipt_line(
                "ctx_starting_0001", state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}",
            )

            def _on_show1(_cmd: List[str]) -> CommandResult:
                show_calls["n"] += 1
                self.assertTrue(_is_flock_held_by_another_fd(lock_path))
                self.assertTrue(pending_path.exists())
                if show_calls["n"] == 1:
                    timeline.append("launch1_show_starting")
                    in_poll.set()
                    release_ready.wait(timeout=10.0)
                    return CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_starting_0001", "state": "starting"}}), "",
                    )
                timeline.append("launch1_show_ready")
                return CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_starting_0001", "state": "ready"}}), "",
                )

            runner1 = _wrap_oauth_runner(
                h1,
                accounts=accounts,
                on_show=_on_show1,
                worker_start_result=CommandResult(0, starting_receipt + "\n", ""),
            )
            runner2 = _wrap_oauth_runner(
                h1,
                accounts=accounts,
                on_select=lambda _cmd: timeline.append("launch2_select") or None,
            )

            results: Dict[str, Any] = {}

            def _run1() -> None:
                results["r1"] = run_exec(
                    h1, runner1, task_id="task-start-1", node_id="n-start-1",
                    account_handle=handle1, now=1700000001.0,
                )

            def _run2() -> None:
                results["r2"] = execute_local(
                    _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-start-2", node_id="n-start-2", account_handle=handle2),
                    ledger=ledger2, runner=runner2, config_dir=h1.config_dir, now=1700000002.0,
                )

            with patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.01):
                t1 = threading.Thread(target=_run1)
                t1.start()
                self.assertTrue(in_poll.wait(timeout=5.0))
                t2 = threading.Thread(target=_run2)
                t2.start()
                # Wait briefly for t2 to contend on the flock, then verify it has NOT run select yet.
                deadline = exec_local.time.monotonic() + 0.15
                while exec_local.time.monotonic() < deadline:
                    exec_local.time.sleep(0.01)
                self.assertNotIn("launch2_select", timeline)
                release_ready.set()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)

            self.assertEqual(results["r1"].status, "submitted", results["r1"])
            self.assertEqual(results["r2"].status, "submitted", results["r2"])
            self.assertLess(timeline.index("launch1_show_ready"), timeline.index("launch2_select"))
            self.assertFalse(pending_path.exists())
            self.assertTrue(any(e["type"] == "submit" and e["sample_ref"] == "ctx_starting_0001" for e in h1.ledger.read_events()))

    def test_readiness_timeout_blocks_subsequent_switch_until_confirmed_or_absent(self) -> None:
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            raw1, raw2 = "raw-codex-t1", "raw-codex-t2"
            handle1, handle2 = _oauth_handle(raw1), _oauth_handle(raw2)
            accounts = [
                {"id": raw1, "email": mail_address("acct1", "example.invalid")},
                {"id": raw2, "email": mail_address("acct2", "example.invalid")},
            ]
            fake_ws = root / "orca-workspaces" / "ws-timeout"
            fake_ws.mkdir(parents=True, exist_ok=True)
            starting_receipt = orca_probe.format_receipt_line(
                "ctx_slow_0001", state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}",
            )

            clock = FakeClock()
            r1 = _wrap_oauth_runner(
                h,
                accounts=accounts,
                on_show=lambda _cmd: CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_slow_0001", "state": "starting"}}), "",
                ),
                worker_start_result=CommandResult(0, starting_receipt + "\n", ""),
            )
            with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                    patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 0.5), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                res1 = run_exec(h, r1, task_id="task-slow-1", node_id="n-slow-1", account_handle=handle1, now=1700000001.0)

            self.assertEqual(res1.status, "submitted", res1)
            self.assertEqual(res1.dispatch_id, "ctx_slow_0001")
            self.assertTrue(pending_path.exists())
            raw_guard = pending_path.read_text(encoding="utf-8")
            self.assertNotIn(raw1, raw_guard)
            self.assertNotIn(mail_address("acct1", "example.invalid"), raw_guard)
            self.assertEqual(
                json.loads(raw_guard),
                {
                    "dispatch_id": "ctx_slow_0001",
                    "account_handle": handle1,
                    "reason": "orca_oauth_binding_unconfirmed",
                    "recorded_at": 1700000001.0,
                },
            )

            # Launch 2 while worker-show still reports starting -> fail closed, ZERO select, ZERO start.
            r2 = _wrap_oauth_runner(
                h,
                accounts=accounts,
                on_show=lambda _cmd: CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_slow_0001", "state": "starting"}}), "",
                ),
            )
            res2 = run_exec(h, r2, task_id="task-slow-2", node_id="n-slow-2", account_handle=handle2, now=1700000002.0)
            self.assertEqual((res2.status, res2.reason, res2.submitted, res2.slot_kept),
                             ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in r2.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in r2.seq))
            self.assertTrue(pending_path.exists())

            # Recovery across ready, liveness=exited, and dispatch_not_found.
            for idx, (label, show_reply) in enumerate((
                ("ready", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_slow_0001", "state": "ready"}}), "")),
                ("exited_liveness", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_slow_0001", "state": "starting", "liveness": "exited"}}), "")),
                ("dispatch_not_found", CommandResult(1, json.dumps({"ok": False, "error": {"code": "dispatch_not_found"}}), "")),
            ), start=3):
                with self.subTest(recovery=label):
                    pending_path.write_text(raw_guard, encoding="utf-8")
                    rec_runner = _wrap_oauth_runner(h, accounts=accounts, on_show=lambda _cmd, rep=show_reply: rep)
                    rec_ledger = Ledger(str(root / f"state-rec-{idx}"))
                    res_ok = execute_local(
                        _make_valid_dispatch(LANE_IMPLEMENT, task_id=f"task-rec-{idx}", node_id=f"n-rec-{idx}", account_handle=handle2),
                        ledger=rec_ledger, runner=rec_runner, config_dir=h.config_dir, now=1700000000.0 + idx,
                    )
                    self.assertEqual(res_ok.status, "submitted", (label, res_ok))
                    self.assertFalse(pending_path.exists())
                    exec_local.record_worker_report(
                        res_ok,
                        {"dispatch_id": res_ok.dispatch_id, "exit_code": 0},
                        ledger=rec_ledger, runner=rec_runner, config_dir=h.config_dir, now=1700000100.0 + idx,
                    )

    def test_malformed_worker_show_responses_fail_closed_without_raising(self) -> None:
        did = "ctx_mal_0001"
        malformed = (
            ("state_list", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": ["starting"]}}), "")),
            ("state_dict", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": {"ready": 1}}}), "")),
            ("state_list_liveness_exited", CommandResult(0, json.dumps({"ok": True, "result": {"state": ["ready"], "liveness": "exited"}}), "")),
            ("liveness_list", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "starting", "liveness": ["exited"]}}), "")),
            ("dispatch_id_list", CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": [did], "state": "ready"}}), "")),
            ("result_list", CommandResult(0, json.dumps({"ok": True, "result": ["ready"]}), "")),
            ("error_code_dict", CommandResult(1, json.dumps({"ok": False, "error": {"code": {"nested": 1}}}), "")),
            ("error_code_list", CommandResult(1, json.dumps({"ok": False, "error": {"code": ["dispatch_not_found"]}}), "")),
            ("error_list", CommandResult(1, json.dumps({"ok": False, "error": ["dispatch_not_found"]}), "")),
            ("stdout_none", CommandResult(0, None, "")),  # type: ignore[arg-type]
        )
        accounts = [{"id": "raw-codex-m1"}, {"id": "raw-codex-m2"}]
        handle1, handle2 = _oauth_handle("raw-codex-m1"), _oauth_handle("raw-codex-m2")

        for label, reply in malformed:
            # 1. Post-start readiness polling: submitted result preserved, guard keeps dispatch_id.
            with self.subTest(phase="post_start", case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                pending_path = h.config_dir / ".orca-oauth-pending.json"
                fake_ws = root / "orca-workspaces" / "ws-mal"
                fake_ws.mkdir(parents=True, exist_ok=True)
                receipt = orca_probe.format_receipt_line(
                    did, state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}",
                )
                clock = FakeClock()
                r1 = _wrap_oauth_runner(
                    h, accounts=accounts, on_show=lambda _cmd, rep=reply: rep,
                    worker_start_result=CommandResult(0, receipt + "\n", ""),
                )
                with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                        patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                        patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 0.5), \
                        patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                    res1 = run_exec(h, r1, task_id="task-mal-1", node_id="n-mal-1", account_handle=handle1, now=1700000001.0)
                self.assertEqual((res1.status, res1.submitted, res1.dispatch_id), ("submitted", True, did), res1)
                self.assertTrue(any(c[:3] == ["orca", "orchestration", "worker-show"] for c in r1.seq))
                self.assertEqual(
                    json.loads(pending_path.read_text(encoding="utf-8")),
                    {
                        "dispatch_id": did,
                        "account_handle": handle1,
                        "reason": "orca_oauth_binding_unconfirmed",
                        "recorded_at": 1700000001.0,
                    },
                )
                self.assertTrue(any(e["type"] == "submit" and e["sample_ref"] == did for e in h.ledger.read_events()))

            # 2. Pre-launch guard check: fail closed, ZERO select, ZERO worker-start, guard kept.
            with self.subTest(phase="pre_launch", case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                pending_path = h.config_dir / ".orca-oauth-pending.json"
                guard = json.dumps({
                    "dispatch_id": did, "account_handle": handle1,
                    "reason": "orca_oauth_binding_unconfirmed", "recorded_at": 1700000001.0,
                })
                pending_path.write_text(guard, encoding="utf-8")
                r2 = _wrap_oauth_runner(h, accounts=accounts, on_show=lambda _cmd, rep=reply: rep)
                res2 = run_exec(h, r2, task_id="task-mal-2", node_id="n-mal-2", account_handle=handle2, now=1700000002.0)
                self.assertEqual((res2.status, res2.reason, res2.submitted, res2.slot_kept),
                                 ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
                self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in r2.seq))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in r2.seq))
                self.assertEqual(pending_path.read_text(encoding="utf-8"), guard)

    def test_write_ahead_initial_failure_and_enospc_on_post_start_update(self) -> None:
        raw1, raw2 = "raw-codex-e1", "raw-codex-e2"
        handle1, handle2 = _oauth_handle(raw1), _oauth_handle(raw2)
        accounts = [{"id": raw1}, {"id": raw2}]

        # 1. Initial write-ahead failure (ENOSPC before worker-start) -> fail closed, zero worker-start.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            runner = _wrap_oauth_runner(h, accounts=accounts)
            orig_atomic = exec_local._atomic_write_bytes

            def _fail_pending(dest: str, payload: bytes) -> None:
                if dest.endswith(".orca-oauth-pending.json"):
                    raise OSError(errno.ENOSPC, "no space left on device")
                return orig_atomic(dest, payload)

            with patch.object(exec_local, "_atomic_write_bytes", side_effect=_fail_pending):
                res = run_exec(h, runner, task_id="task-enospc-init", node_id="n-enospc-init", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                             ("before_submit_point", "orca_oauth_guard_write_failed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # 2. ENOSPC on post-start guard update after unknown_submitted -> keeps write-ahead guard & preserves result.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            orig_atomic = exec_local._atomic_write_bytes
            write_count = {"n": 0}

            def _fail_second_pending(dest: str, payload: bytes) -> None:
                if dest.endswith(".orca-oauth-pending.json"):
                    write_count["n"] += 1
                    if write_count["n"] >= 2:
                        raise OSError(errno.ENOSPC, "no space left on device")
                return orig_atomic(dest, payload)

            runner1 = _wrap_oauth_runner(
                h, accounts=accounts, worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=30.0),
            )
            with patch.object(exec_local, "_atomic_write_bytes", side_effect=_fail_second_pending):
                res1 = run_exec(h, runner1, task_id="task-enospc-unk", node_id="n-enospc-unk", account_handle=handle1, now=1700000001.0)
            self.assertEqual(res1.status, "unknown_submitted", res1)
            self.assertIsNone(res1.submitted)
            self.assertTrue(res1.slot_kept)
            self.assertEqual(res1.reason, "worker_start_timeout")
            self.assertTrue(pending_path.exists())
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["reason"], "orca_oauth_launch_in_progress")

            # Subsequent Codex launch must be blocked with orca_oauth_binding_unconfirmed.
            runner2 = _wrap_oauth_runner(h, accounts=accounts)
            res2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-enospc-next", node_id="n-enospc-next", account_handle=handle2),
                ledger=Ledger(str(root / "state2")), runner=runner2, config_dir=h.config_dir, now=1700000002.0,
            )
            self.assertEqual((res2.status, res2.reason), ("before_submit_point", "orca_oauth_binding_unconfirmed"))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner2.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner2.seq))

        # 3. ENOSPC on post-start guard update after readiness polling timeout -> keeps write-ahead guard & preserves submitted result.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            fake_ws = root / "orca-workspaces" / "ws-enospc-ready"
            fake_ws.mkdir(parents=True, exist_ok=True)
            starting_receipt = orca_probe.format_receipt_line(
                "ctx_enospc_0001", state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}",
            )
            orig_atomic = exec_local._atomic_write_bytes
            write_count = {"n": 0}

            def _fail_second_pending2(dest: str, payload: bytes) -> None:
                if dest.endswith(".orca-oauth-pending.json"):
                    write_count["n"] += 1
                    if write_count["n"] >= 2:
                        raise OSError(errno.ENOSPC, "no space left on device")
                return orig_atomic(dest, payload)

            clock = FakeClock()
            runner1 = _wrap_oauth_runner(
                h,
                accounts=accounts,
                on_show=lambda _cmd: CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_enospc_0001", "state": "starting"}}), "",
                ),
                worker_start_result=CommandResult(0, starting_receipt + "\n", ""),
            )
            with patch.object(exec_local, "_atomic_write_bytes", side_effect=_fail_second_pending2), \
                    patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                    patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 0.5), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                res1 = run_exec(h, runner1, task_id="task-enospc-rto", node_id="n-enospc-rto", account_handle=handle1, now=1700000001.0)
            self.assertEqual(res1.status, "submitted", res1)
            self.assertIs(res1.submitted, True)
            self.assertEqual(res1.dispatch_id, "ctx_enospc_0001")
            self.assertTrue(pending_path.exists())
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["reason"], "orca_oauth_launch_in_progress")

            runner2 = _wrap_oauth_runner(h, accounts=accounts)
            res2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-enospc-rto-2", node_id="n-enospc-rto-2", account_handle=handle2),
                ledger=Ledger(str(root / "state2")), runner=runner2, config_dir=h.config_dir, now=1700000002.0,
            )
            self.assertEqual((res2.status, res2.reason), ("before_submit_point", "orca_oauth_binding_unconfirmed"))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner2.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner2.seq))

    def test_confirmed_not_started_clears_write_ahead_guard(self) -> None:
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            handle = _oauth_handle("raw-codex-pre")
            accounts = [{"id": "raw-codex-pre"}]

            r_fail = _wrap_oauth_runner(
                h,
                accounts=accounts,
                worker_start_result=CommandResult(17, "", "error_code=selector_not_found"),
            )
            res1 = run_exec(h, r_fail, task_id="task-pre-1", node_id="n-pre-1", account_handle=handle, now=1700000001.0)
            self.assertEqual((res1.status, res1.reason, res1.submitted), ("before_submit_point", "worker_start_preflight_rejected", False))
            self.assertFalse(pending_path.exists())

            r_ok = _wrap_oauth_runner(h, accounts=accounts)
            res2 = run_exec(h, r_ok, task_id="task-pre-2", node_id="n-pre-2", account_handle=handle, now=1700000002.0)
            self.assertEqual(res2.status, "submitted", res2)
            self.assertFalse(pending_path.exists())

    def test_unknown_submitted_with_and_without_dispatch_id_and_corrupt_or_symlink_guard(self) -> None:
        raw1, raw2 = "raw-codex-u1", "raw-codex-u2"
        handle1, handle2 = _oauth_handle(raw1), _oauth_handle(raw2)
        accounts = [{"id": raw1}, {"id": raw2}]

        # 1. unknown_submitted WITHOUT dispatchId.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            r1 = _wrap_oauth_runner(
                h, accounts=accounts, worker_start_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=30.0),
            )
            res1 = run_exec(h, r1, task_id="task-u-nodid", node_id="n-u-nodid", account_handle=handle1, now=1700000001.0)
            self.assertEqual(res1.status, "unknown_submitted")
            self.assertIsNone(res1.dispatch_id)
            doc = json.loads(pending_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["dispatch_id"], None)
            self.assertEqual(doc["reason"], "orca_oauth_worker_unknown_submitted")

            r2 = _wrap_oauth_runner(h, accounts=accounts)
            res2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-u-next", node_id="n-u-next", account_handle=handle2),
                ledger=Ledger(str(root / "state2")), runner=r2, config_dir=h.config_dir, now=1700000002.0,
            )
            self.assertEqual((res2.status, res2.reason), ("before_submit_point", "orca_oauth_binding_unconfirmed"))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-show"] for c in r2.seq))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in r2.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in r2.seq))

        # 2. unknown_submitted WITH dispatchId in timeout stdout.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            timeout_exc = subprocess.TimeoutExpired(
                cmd=["orca"], timeout=30.0, output="dispatchId=ctx_unk_did_0001 state=starting\n",
            )
            r1 = _wrap_oauth_runner(h, accounts=accounts, worker_start_exc=timeout_exc)
            res1 = run_exec(h, r1, task_id="task-u-did", node_id="n-u-did", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res1.status, res1.dispatch_id), ("unknown_submitted", "ctx_unk_did_0001"))
            doc = json.loads(pending_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["dispatch_id"], "ctx_unk_did_0001")
            self.assertEqual(doc["reason"], "orca_oauth_worker_unknown_submitted")

            # While worker-show is still starting -> blocked.
            r2 = _wrap_oauth_runner(
                h, accounts=accounts,
                on_show=lambda _cmd: CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_unk_did_0001", "state": "starting"}}), ""),
            )
            res2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-u-did-2", node_id="n-u-did-2", account_handle=handle2),
                ledger=Ledger(str(root / "state2")), runner=r2, config_dir=h.config_dir, now=1700000002.0,
            )
            self.assertEqual((res2.status, res2.reason), ("before_submit_point", "orca_oauth_binding_unconfirmed"))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in r2.seq))

        # 3. Symlinked or corrupt .orca-oauth-pending.json fails closed.
        for label in ("symlink", "corrupt_json", "bad_schema"):
            with self.subTest(guard_case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                pending_path = h.config_dir / ".orca-oauth-pending.json"
                if label == "symlink":
                    target = root / "target.json"
                    target.write_text("{}", encoding="utf-8")
                    os.symlink(target, pending_path)
                elif label == "corrupt_json":
                    pending_path.write_text("{not-valid-json", encoding="utf-8")
                else:
                    pending_path.write_text(json.dumps({"dispatch_id": "bad id!"}), encoding="utf-8")
                runner = _wrap_oauth_runner(h, accounts=accounts)
                res = run_exec(h, runner, task_id=f"task-badg-{label}", node_id=f"n-badg-{label}", account_handle=handle1, now=1700000001.0)
                self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                                 ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
                self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner.seq))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

    def test_cross_ledger_mutual_exclusion_and_symlink_lock_refusal(self) -> None:
        raw1, raw2 = "raw-codex-m1", "raw-codex-m2"
        handle1, handle2 = _oauth_handle(raw1), _oauth_handle(raw2)
        accounts = [{"id": raw1}, {"id": raw2}]

        # 1. Cross-ledger OAuth vs OAuth AND OAuth vs non-OAuth resolved-Codex mutual exclusion.
        for label, lane1, acct1, lane2, acct2 in (
            ("oauth_vs_oauth", LANE_IMPLEMENT, handle1, LANE_IMPLEMENT, handle2),
            ("direct_vs_oauth", "local_codex_direct", "acct-d1", LANE_IMPLEMENT, handle2),
            ("oauth_vs_direct", LANE_IMPLEMENT, handle1, "local_codex_direct", "acct-d2"),
        ):
            with self.subTest(pair=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                ledger2 = Ledger(str(root / "state2"))
                in_start1 = threading.Event()
                allow_finish1 = threading.Event()
                overlap = {"second_entered_during_first": False}
                first_active = {"v": False}

                def _on_start1(_cmd: List[str]) -> Optional[CommandResult]:
                    first_active["v"] = True
                    in_start1.set()
                    allow_finish1.wait(timeout=10.0)
                    first_active["v"] = False
                    return None

                def _check_second(_cmd: List[str]) -> Optional[CommandResult]:
                    if first_active["v"]:
                        overlap["second_entered_during_first"] = True
                    return None

                r1 = _wrap_oauth_runner(h, accounts=accounts, on_start=_on_start1)
                r2 = _wrap_oauth_runner(h, accounts=accounts, on_list=_check_second, on_select=_check_second, on_start=_check_second)
                out: Dict[str, Any] = {}

                t1 = threading.Thread(target=lambda: out.__setitem__(
                    "r1", run_exec(
                        h, r1, base_lane=LANE_IMPLEMENT, lane=lane1, node_type="implement",
                        task_id="t1", node_id="n1", account_handle=acct1, now=1700000001.0,
                    ),
                ))
                t2 = threading.Thread(target=lambda: out.__setitem__(
                    "r2", execute_local(
                        _make_valid_dispatch(
                            LANE_IMPLEMENT, lane=lane2, node_type="implement",
                            task_id="t2", node_id="n2", account_handle=acct2,
                        ),
                        ledger=ledger2, runner=r2, config_dir=h.config_dir, now=1700000002.0,
                    ),
                ))
                t1.start()
                self.assertTrue(in_start1.wait(timeout=5.0))
                t2.start()
                exec_local.time.sleep(0.08)
                self.assertFalse(overlap["second_entered_during_first"])
                allow_finish1.set()
                t1.join(timeout=10.0)
                t2.join(timeout=10.0)
                self.assertFalse(overlap["second_entered_during_first"])
                self.assertEqual(out["r1"].status, "submitted", out["r1"])
                self.assertEqual(out["r2"].status, "submitted", out["r2"])

        # 2. Symlinked .orca-oauth-select.lock fails closed with orca_oauth_select_lock_failed.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            target = root / "lock-target"
            target.write_text("", encoding="utf-8")
            os.symlink(target, h.config_dir / ".orca-oauth-select.lock")
            runner = _wrap_oauth_runner(h, accounts=accounts)
            res = run_exec(h, runner, task_id="task-symlock", node_id="n-symlock", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                             ("before_submit_point", "orca_oauth_select_lock_failed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # 3. Lock contention timeout fails closed with orca_oauth_select_lock_failed.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            lock_path = h.config_dir / ".orca-oauth-select.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                clock = FakeClock()
                runner = _wrap_oauth_runner(h, accounts=accounts)
                with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                        patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                        patch.object(exec_local, "_ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S", 0.05):
                    res = run_exec(h, runner, task_id="task-lockto", node_id="n-lockto", account_handle=handle1, now=1700000001.0)
                self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                                 ("before_submit_point", "orca_oauth_select_lock_failed", False, False))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))
            finally:
                os.close(fd)

    def test_fail_closed_account_list_match_and_select_negatives(self) -> None:
        raw1 = "raw-codex-neg-1"
        handle1 = _oauth_handle(raw1)

        list_fail_cases = [
            ("list_nonzero", lambda _c: CommandResult(2, "", "boom")),
            ("list_timeout", lambda _c: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["orca"], timeout=5.0))),
            ("list_invalid_json", lambda _c: CommandResult(0, "{bad", "")),
            ("list_ok_false", lambda _c: CommandResult(0, json.dumps({"ok": False, "error": {"code": "err"}}), "")),
            ("list_wrong_schema_nested_codex", lambda _c: CommandResult(0, json.dumps({"ok": True, "result": {"codex": {"accounts": [{"id": raw1}]}}}), "")),
        ]
        for label, on_list in list_fail_cases:
            with self.subTest(case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                runner = _wrap_oauth_runner(h, accounts=[], on_list=on_list)
                res = run_exec(h, runner, task_id=f"t-{label}", node_id=f"n-{label}", account_handle=handle1, now=1700000001.0)
                self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                                 ("before_submit_point", "orca_oauth_account_list_failed", False, False))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # Account handle not found (including when only system sentinels are listed).
        for label, accts in (
            ("not_found_other", [{"id": "raw-codex-other"}]),
            ("only_system_sentinels", [{"id": "system"}, {"id": "codex-system-default"}]),
        ):
            with self.subTest(case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                target_handle = _oauth_handle("codex-system-default") if label == "only_system_sentinels" else handle1
                runner = _wrap_oauth_runner(h, accounts=accts)
                res = run_exec(h, runner, task_id=f"t-{label}", node_id=f"n-{label}", account_handle=target_handle, now=1700000001.0)
                self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                                 ("before_submit_point", "orca_oauth_account_not_found", False, False))
                self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner.seq))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # Ambiguous hash collision across two distinct raw IDs.
        with _real_temp_dir() as root:
            h = _setup_oauth_env(root)
            runner = _wrap_oauth_runner(h, accounts=[{"id": "raw-dup-a"}, {"id": "raw-dup-b"}])
            with patch.object(readings, "_normalize_account_handle", return_value=handle1):
                res = run_exec(h, runner, task_id="t-ambig", node_id="n-ambig", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                             ("before_submit_point", "orca_oauth_account_ambiguous", False, False))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # Account select failures and mismatch.
        select_cases = [
            ("select_nonzero", "orca_oauth_select_failed", lambda _c: CommandResult(3, "", "failed")),
            ("select_timeout", "orca_oauth_select_failed", lambda _c: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["orca"], timeout=5.0))),
            ("select_invalid_json", "orca_oauth_select_failed", lambda _c: CommandResult(0, "not-json", "")),
            ("select_ok_false", "orca_oauth_select_failed", lambda _c: CommandResult(0, json.dumps({"ok": False, "error": {"code": "account_select_failed"}}), "")),
            ("select_missing_active", "orca_oauth_select_mismatch", lambda _c: CommandResult(0, json.dumps({"ok": True, "result": {}}), "")),
            ("select_wrong_active", "orca_oauth_select_mismatch", lambda _c: CommandResult(0, json.dumps({"ok": True, "result": {"activeAccountId": "raw-other"}}), "")),
        ]
        for label, expected_reason, on_select in select_cases:
            with self.subTest(case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                runner = _wrap_oauth_runner(h, accounts=[{"id": raw1}], on_select=on_select)
                res = run_exec(h, runner, task_id=f"t-{label}", node_id=f"n-{label}", account_handle=handle1, now=1700000001.0)
                self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                                 ("before_submit_point", expected_reason, False, False))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

    def test_strict_error_sanitization_leaks_zero_raw_ids_emails_or_stderr(self) -> None:
        raw_secret = "raw-codex-sensitive-99"
        synth_email = mail_address("leakproof", "example.invalid")
        handle = _oauth_handle(raw_secret)
        stderr_sentinel = f"STDERR_LEAK {raw_secret} {synth_email}"
        exc_sentinel = f"EXC_LEAK {raw_secret} {synth_email}"

        scenarios = [
            (
                "list_err_json",
                lambda _c: CommandResult(
                    1,
                    json.dumps({"ok": False, "error": {"code": "list_failed", "message": f"bad {raw_secret} {synth_email}"}}),
                    stderr_sentinel,
                ),
                None,
                "orca_oauth_account_list_failed",
            ),
            (
                "list_exc",
                lambda _c: (_ for _ in ()).throw(RuntimeError(exc_sentinel)),
                None,
                "orca_oauth_account_list_failed",
            ),
            (
                "select_err_json",
                None,
                lambda _c: CommandResult(
                    1,
                    json.dumps({"ok": False, "error": {"code": "account_not_found", "message": f"unknown {raw_secret} {synth_email}"}}),
                    stderr_sentinel,
                ),
                "orca_oauth_select_failed",
            ),
            (
                "select_exc",
                None,
                lambda _c: (_ for _ in ()).throw(RuntimeError(exc_sentinel)),
                "orca_oauth_select_failed",
            ),
        ]

        for label, on_list, on_select, expected_reason in scenarios:
            with self.subTest(case=label), _real_temp_dir() as root:
                h = _setup_oauth_env(root)
                runner = _wrap_oauth_runner(
                    h, accounts=[{"id": raw_secret, "email": synth_email}], on_list=on_list, on_select=on_select,
                )
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    res = run_exec(h, runner, task_id=f"t-san-{label}", node_id=f"n-san-{label}", account_handle=handle, now=1700000001.0)
                self.assertEqual(res.reason, expected_reason)
                pending_path = h.config_dir / ".orca-oauth-pending.json"
                pending_text = pending_path.read_text(encoding="utf-8") if pending_path.exists() else ""
                combined = "\n".join([
                    repr(res),
                    json.dumps(h.ledger.read_events()),
                    pending_text,
                    out_buf.getvalue(),
                    err_buf.getvalue(),
                ])
                for forbidden in (raw_secret, synth_email, "STDERR_LEAK", "EXC_LEAK"):
                    self.assertNotIn(forbidden, combined)


if __name__ == "__main__":
    unittest.main()
