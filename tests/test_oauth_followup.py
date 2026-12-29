"""Tests for item 561: split OAuth Codex rotation, OAuth shadow paid fallback, and guard hygiene.

Synthetic fixtures only: no real hostnames, emails, or account handles.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import unittest
from unittest.mock import patch
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from tests._helpers_accept_exec import (
    E_BASE_SHA as BASE_SHA,
    SYNTH_PROJECT_ID,
    _make_valid_dispatch,
    orca_lane,
    run_exec,
)
from tests._helpers_route import build_env, make_lane, make_node, make_rating
from tests.cli_harness import write_synthetic_repo_policy
import tests.test_oauth_codex_select as oauth_select_mod
import tests.test_route_bundle as route_bundle_mod
from workro import exec_local, host_reservations, orca_probe, readings, route, split_worker
from workro.exec_local import CommandResult, LANE_IMPLEMENT, execute_local
from workro.intake_split import SplitRefused
from workro.ledger import Ledger

_NOW_ISO = "2026-12-20T12:00:00Z"
_REPLY_PATH_RE = re.compile(r"^Write the plan JSON reply to: (.+)$", re.MULTILINE)


def _synth_plan() -> Dict[str, Any]:
    return {
        "tasks": [
            {
                "id": "alpha",
                "title": "Update alpha",
                "task_prompt": "Change alpha module and its unit test only.",
                "allowed_files": ["src/pkg/alpha.py", "tests/test_alpha.py"],
                "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha"],
                "risk": "small",
                "est_lines": 40,
                "depends_on": [],
            },
        ],
    }


def _brief(tag: str = "one") -> str:
    return f"Base commit: {BASE_SHA}\n\n# Goal\n\nSynthetic split goal {tag}.\n"


def _write_split_env(
    root: Path,
    *,
    lanes: Optional[List[Dict[str, Any]]] = None,
    agents: Optional[Dict[str, str]] = None,
    orca_cmd: str = "orca",
) -> tuple[Path, Path]:
    cfg_dir = root / "cfg"
    state_dir = root / "state"
    repo_dir = root / "repo"
    cfg_dir.mkdir(mode=0o700, exist_ok=True)
    state_dir.mkdir(mode=0o700, exist_ok=True)
    repo_dir.mkdir(mode=0o700, exist_ok=True)
    write_synthetic_repo_policy(cfg_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
    (cfg_dir / "limits.json").write_text(json.dumps({"local_workers": [1, 1]}), encoding="utf-8")
    (cfg_dir / "local-exec.json").write_text(
        json.dumps({
            "entries": {"orca_cmd": orca_cmd},
            "repos": {"example/repo": str(repo_dir)},
            "repo_selectors": {"example/repo": "id:proj_synth_1"},
            "worktree_selectors": {"example/repo": "new-child"},
            "agents": agents if agents is not None else {"codex": "codex", "agy": "antigravity", "claude": "claude"},
        }),
        encoding="utf-8",
    )
    if lanes is None:
        lanes = [
            oauth_select_mod._oauth_lane("codex-oauth-local"),
            orca_lane("codex-direct-local", agent="codex", key="direct"),
            orca_lane("agy-local", agent="agy", orca_agent="antigravity", key="direct"),
        ]
    (cfg_dir / "lanes.json").write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
    return cfg_dir, state_dir


def _make_split_runner(
    *,
    accounts: Sequence[Mapping[str, Any]],
    receipt_state: str = "ready",
    on_list: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    on_select: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
    on_start: Optional[Callable[[List[str], int], Optional[CommandResult]]] = None,
    on_show: Optional[Callable[[List[str], int], Optional[CommandResult]]] = None,
    on_release: Optional[Callable[[List[str]], Optional[CommandResult]]] = None,
) -> Any:
    seq: List[List[str]] = []
    counts = {"start": 0, "show": 0}
    dispatches: Dict[str, str] = {}

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        cmd = list(argv)
        seq.append(cmd)
        sub = tuple(cmd[1:3])
        if sub == ("account", "list"):
            if on_list is not None:
                res = on_list(cmd)
                if res is not None:
                    return res
            return CommandResult(
                0, json.dumps({"ok": True, "result": {"accounts": [dict(a) for a in accounts]}}), "",
            )
        if sub == ("account", "select"):
            if on_select is not None:
                res = on_select(cmd)
                if res is not None:
                    return res
            acct = cmd[cmd.index("--account") + 1]
            return CommandResult(0, json.dumps({"ok": True, "result": {"activeAccountId": acct}}), "")
        if sub == ("orchestration", "worker-start"):
            counts["start"] += 1
            if on_start is not None:
                res = on_start(cmd, counts["start"])
                if res is not None:
                    return res
            spec_path = Path(cmd[cmd.index("--spec-file") + 1])
            m = _REPLY_PATH_RE.search(spec_path.read_text(encoding="utf-8"))
            assert m is not None
            Path(m.group(1).strip()).write_text(json.dumps(_synth_plan()), encoding="utf-8")
            did = f"ctx_split_{counts['start']}"
            term = f"term_split_{counts['start']}"
            dispatches[did] = term
            line = (
                f"dispatchId={did} taskId=t_{counts['start']} runId=r_{counts['start']} "
                f"state={receipt_state} agent={cmd[cmd.index('--agent') + 1]} "
                f"model={cmd[cmd.index('--model') + 1]} terminal={term} workspace={SYNTH_PROJECT_ID}::/tmp/wt"
            )
            return CommandResult(0, line + "\n", "")
        if sub == ("orchestration", "worker-show"):
            counts["show"] += 1
            if on_show is not None:
                res = on_show(cmd, counts["show"])
                if res is not None:
                    return res
            did = cmd[cmd.index("--dispatch") + 1]
            term = dispatches.get(did, "term_split_1")
            return CommandResult(
                0,
                json.dumps({
                    "ok": True,
                    "result": {
                        "dispatchId": did,
                        "runId": "r_1",
                        "taskId": "t_1",
                        "state": "completed",
                        "liveness": "exited",
                        "terminal": term,
                        "stage": "settled",
                    },
                }),
                "",
            )
        if sub == ("orchestration", "inbox"):
            msgs = [
                {"type": "worker_done", "payload": {"dispatchId": d, "taskId": "t_1", "outcome": "succeeded"}}
                for d in dispatches
            ]
            return CommandResult(0, json.dumps({"ok": True, "result": {"messages": msgs}}), "")
        if sub == ("orchestration", "worker-release"):
            if on_release is not None:
                res = on_release(cmd)
                if res is not None:
                    return res
            return CommandResult(0, json.dumps({"ok": True, "result": {}}), "")
        if sub == ("terminal", "close"):
            term = cmd[cmd.index("--terminal") + 1]
            return CommandResult(
                0, json.dumps({"ok": True, "result": {"close": {"handle": term, "ptyKilled": True}}}), "",
            )
        return CommandResult(1, "", f"unexpected cmd: {cmd}")

    runner.seq = seq  # type: ignore[attr-defined]
    runner.counts = counts  # type: ignore[attr-defined]
    return runner


def _seat_count(cfg_dir: Path) -> int:
    counts = host_reservations.counts(
        "local", config_dir=cfg_dir, runner=lambda *a, **kw: CommandResult(1, "", ""),
    )
    return sum(counts.values()) if isinstance(counts, Mapping) else int(counts)


def _split_state_files(state_dir: Path) -> List[Path]:
    root = state_dir / "split-workers"
    return sorted(root.glob("*/state.json")) if root.exists() else []


class SplitWorkerOAuthSelectTests(unittest.TestCase):
    def test_routed_diagnose_selects_member_holds_lock_writes_guard_and_rotates_four_accounts(self) -> None:
        pool = [f"raw-codex-pool-{i}" for i in range(1, 5)]
        handles = [oauth_select_mod._oauth_handle(raw_id) for raw_id in pool]
        accounts_payload = [{"id": "codex-system-default"}, *({"id": raw_id} for raw_id in pool)]

        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            pending_path = cfg_dir / ".orca-oauth-pending.json"
            rating = make_rating(
                "diag-codex", task_type="diagnose", agent="codex", family="openai",
                group="openai-synth", model="gpt-5.4", effort="high", priority=0, source="owner line",
            )
            lanes = [
                make_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", priority=0, key="oauth"),
            ]
            node = dict(
                make_node(task_type="diagnose", stage="work", risk="normal"),
                repo="example/repo",
                data_level="local_only",
            )

            # Rotate through all four members, starting with member 0 at 5h=0 so member 1 is picked first.
            rotation_orders = [
                (1, [0, 80, 60, 40]),
                (2, [0, 0, 70, 50]),
                (3, [0, 0, 0, 90]),
                (0, [95, 0, 0, 0]),
            ]
            for step_idx, (expected_idx, w5h_list) in enumerate(rotation_orders, start=1):
                snap_accounts = []
                for h, w5h in zip(handles, w5h_list):
                    snap_accounts.append({
                        "lane": "codex",
                        "account": h,
                        "family": "openai",
                        "group": "openai-synth",
                        "paid": False,
                        "state": "enough" if w5h > 0 else "exhausted",
                        "windows": {"5h": w5h, "7d": 80},
                        "cooldown_until": None,
                        "reset_at": None,
                        "account_source": "orca_oauth",
                    })
                cfg_route, snap_route = build_env(
                    [rating], lanes, snap_accounts,
                    groups={"openai-synth": ["openai"]},
                    group_members={"openai-synth": handles},
                    account_windows={
                        "subscription": {"required": ["5h", "7d"], "optional": []},
                        "paid": {"required": ["balance"], "optional": []},
                    },
                    taken_at=_NOW_ISO,
                )
                decision = route.route(node, cfg_route, snap_route, _NOW_ISO)
                self.assertEqual(decision["account"], handles[expected_idx], decision)
                self.assertEqual(decision["lane_id"], "codex-oauth-local")

                obs: Dict[str, Any] = {}

                def _on_list(_cmd: List[str]) -> Optional[CommandResult]:
                    obs["list_locked"] = oauth_select_mod._is_flock_held_by_another_fd(lock_path)
                    return None

                def _on_select(cmd: List[str]) -> Optional[CommandResult]:
                    obs["select_locked"] = oauth_select_mod._is_flock_held_by_another_fd(lock_path)
                    obs["selected"] = cmd[cmd.index("--account") + 1]
                    return None

                def _on_start(_cmd: List[str], _n: int) -> Optional[CommandResult]:
                    obs["start_locked"] = oauth_select_mod._is_flock_held_by_another_fd(lock_path)
                    obs["pending_exists"] = pending_path.exists()
                    if pending_path.exists():
                        raw_txt = pending_path.read_text(encoding="utf-8")
                        obs["pending_txt"] = raw_txt
                        obs["pending_doc"] = json.loads(raw_txt)
                    return None

                runner = _make_split_runner(
                    accounts=accounts_payload,
                    on_list=_on_list,
                    on_select=_on_select,
                    on_start=_on_start,
                )
                clock = oauth_select_mod.FakeClock()
                src = split_worker.worker_reply_source(
                    state_dir, config_dir=cfg_dir, runner=runner,
                    timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                )
                reply = src(_brief(f"rot-{step_idx}"), {"repo": "example/repo", "data_level": "local_only"}, decision)
                self.assertEqual(json.loads(reply), _synth_plan())
                self.assertTrue(obs.get("list_locked"))
                self.assertTrue(obs.get("select_locked"))
                self.assertTrue(obs.get("start_locked"))
                self.assertEqual(obs.get("selected"), pool[expected_idx])
                self.assertTrue(obs.get("pending_exists"))
                self.assertIsNone(obs["pending_doc"]["dispatch_id"])
                self.assertEqual(obs["pending_doc"]["account_handle"], handles[expected_idx])
                self.assertEqual(obs["pending_doc"]["reason"], "orca_oauth_launch_in_progress")
                self.assertNotIn(pool[expected_idx], obs["pending_txt"])
                self.assertFalse(pending_path.exists())
                self.assertFalse(oauth_select_mod._is_flock_held_by_another_fd(lock_path))
                self.assertEqual(_seat_count(cfg_dir), 0)
                cmds = [tuple(c[1:3]) for c in runner.seq]
                self.assertLess(cmds.index(("account", "list")), cmds.index(("account", "select")))
                self.assertLess(cmds.index(("account", "select")), cmds.index(("orchestration", "worker-start")))

    def test_starting_receipt_polls_under_lock_and_releases_before_bind_local_worker(self) -> None:
        raw_id = "raw-codex-poll-1"
        handle = oauth_select_mod._oauth_handle(raw_id)
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            pending_path = cfg_dir / ".orca-oauth-pending.json"
            obs: Dict[str, Any] = {"show_states": [], "lock_during_bind": None}

            def _on_show(cmd: List[str], n: int) -> Optional[CommandResult]:
                did = cmd[cmd.index("--dispatch") + 1]
                if n <= 2:
                    obs["show_states"].append((n, oauth_select_mod._is_flock_held_by_another_fd(lock_path), pending_path.exists()))
                    st_name = "starting" if n == 1 else "running"
                    return CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": st_name, "liveness": "live"}}), "",
                    )
                return None

            orig_bind = host_reservations.bind_local_worker

            def _wrapped_bind(*args: Any, **kwargs: Any) -> Any:
                obs["lock_during_bind"] = oauth_select_mod._is_flock_held_by_another_fd(lock_path)
                obs["pending_during_bind"] = pending_path.exists()
                return orig_bind(*args, **kwargs)

            runner = _make_split_runner(accounts=[{"id": raw_id}], receipt_state="starting", on_show=_on_show)
            clock = oauth_select_mod.FakeClock()
            decision = {
                "placement": "local", "lane_id": "codex-oauth-local", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": handle,
            }
            with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                    patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                    patch.object(host_reservations, "bind_local_worker", side_effect=_wrapped_bind):
                src = split_worker.worker_reply_source(
                    state_dir, config_dir=cfg_dir, runner=runner,
                    timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                )
                reply = src(_brief("poll"), {"repo": "example/repo", "data_level": "local_only"}, decision)

            self.assertEqual(json.loads(reply), _synth_plan())
            self.assertEqual(obs["show_states"], [(1, True, True), (2, True, True)])
            self.assertFalse(obs["lock_during_bind"])
            self.assertFalse(obs["pending_during_bind"])
            self.assertFalse(pending_path.exists())

    def test_refused_start_clears_guard_and_allows_retry(self) -> None:
        raw_id = "raw-codex-refuse-1"
        handle = oauth_select_mod._oauth_handle(raw_id)
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            pending_path = cfg_dir / ".orca-oauth-pending.json"
            seen_pending_on_retry: List[bool] = []

            def _on_start(_cmd: List[str], n: int) -> Optional[CommandResult]:
                if n == 1:
                    return CommandResult(
                        1, json.dumps({"ok": False, "error": {"code": "selector_not_found", "data": {"requestSent": False}}}), "",
                    )
                seen_pending_on_retry.append(pending_path.exists())
                return None

            runner = _make_split_runner(accounts=[{"id": raw_id}], on_start=_on_start)
            clock = oauth_select_mod.FakeClock()
            decision = {
                "placement": "local", "lane_id": "codex-oauth-local", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": handle,
            }
            src = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=runner,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            reply = src(_brief("retry"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertEqual(json.loads(reply), _synth_plan())
            self.assertEqual(runner.counts["start"], 2)
            self.assertEqual(seen_pending_on_retry, [True])
            self.assertFalse(pending_path.exists())

    def test_non_oauth_codex_skips_account_cli_and_agy_creates_no_lock(self) -> None:
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            pending_path = cfg_dir / ".orca-oauth-pending.json"

            # 1. agy split does NOT create the OAuth select lock.
            runner_agy = _make_split_runner(accounts=[])
            clock = oauth_select_mod.FakeClock()
            src_agy = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=runner_agy,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            reply_agy = src_agy(
                _brief("agy"),
                {"repo": "example/repo", "data_level": "local_only"},
                {"placement": "local", "lane_id": "agy-local", "agent": "agy", "model": "gemini-2.5-pro", "effort": "high"},
            )
            self.assertEqual(json.loads(reply_agy), _synth_plan())
            self.assertFalse(lock_path.exists())
            self.assertFalse(pending_path.exists())

            # 2. Non-oauth codex split without account field starts cleanly, holds lock, skips account CLI.
            seen_guard: Dict[str, Any] = {}

            def _on_start(_cmd: List[str], _n: int) -> Optional[CommandResult]:
                seen_guard["locked"] = oauth_select_mod._is_flock_held_by_another_fd(lock_path)
                seen_guard["doc"] = json.loads(pending_path.read_text(encoding="utf-8"))
                return None

            runner_dir = _make_split_runner(accounts=[], on_start=_on_start)
            src_dir = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=runner_dir,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            reply_dir = src_dir(
                _brief("direct-codex"),
                {"repo": "example/repo", "data_level": "local_only"},
                {"placement": "local", "lane_id": "codex-direct-local", "agent": "codex", "model": "gpt-5.4", "effort": "high"},
            )
            self.assertEqual(json.loads(reply_dir), _synth_plan())
            self.assertTrue(seen_guard.get("locked"))
            self.assertEqual(seen_guard["doc"]["account_handle"], "split-worker")
            self.assertFalse(pending_path.exists())
            self.assertFalse(any(c[1] == "account" for c in runner_dir.seq))

    def test_oauth_prestart_failures_refuse_cleanly_without_raw_id_leak(self) -> None:
        raw_secret = "raw-codex-secret-91"
        handle_ok = oauth_select_mod._oauth_handle(raw_secret)
        handle_sys = oauth_select_mod._oauth_handle("codex-system-default")
        cases = [
            ("missing_account", None, [{"id": raw_secret}], None, None, "orca_oauth_account_not_found"),
            ("system_default", handle_sys, [{"id": "codex-system-default"}], None, None, "orca_oauth_account_not_found"),
            ("list_failed", handle_ok, [], lambda _c: CommandResult(2, "", f"err {raw_secret}"), None, "orca_oauth_account_list_failed"),
            ("select_mismatch", handle_ok, [{"id": raw_secret}], None,
             lambda _c: CommandResult(0, json.dumps({"ok": True, "result": {"activeAccountId": "raw-wrong"}}), ""),
             "orca_oauth_select_mismatch"),
        ]
        for label, acct, accts, on_list, on_select, expected_kind in cases:
            with self.subTest(case=label), oauth_select_mod._real_temp_dir() as root:
                cfg_dir, state_dir = _write_split_env(root)
                runner = _make_split_runner(accounts=accts, on_list=on_list, on_select=on_select)
                clock = oauth_select_mod.FakeClock()
                decision: Dict[str, Any] = {
                    "placement": "local", "lane_id": "codex-oauth-local", "agent": "codex",
                    "model": "gpt-5.4", "effort": "high",
                }
                if acct is not None:
                    decision["account"] = acct
                src = split_worker.worker_reply_source(
                    state_dir, config_dir=cfg_dir, runner=runner,
                    timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                )
                with self.assertRaises(SplitRefused) as ctx:
                    src(_brief(label), {"repo": "example/repo", "data_level": "local_only"}, decision)
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertEqual(ctx.exception.message, expected_kind)
                self.assertEqual(runner.counts["start"], 0)
                self.assertEqual(_seat_count(cfg_dir), 0)
                state_files = _split_state_files(state_dir)
                self.assertEqual(len(state_files), 1)
                st_text = state_files[0].read_text(encoding="utf-8")
                st_doc = json.loads(st_text)
                self.assertEqual((st_doc["status"], st_doc["closed_reason"]), ("closed", expected_kind))
                self.assertNotIn(raw_secret, st_text)
                self.assertNotIn(raw_secret, str(ctx.exception))

    def test_existing_guard_blocks_oauth_and_non_oauth_codex_and_lock_timeout_refuses(self) -> None:
        raw_id = "raw-codex-g1"
        handle = oauth_select_mod._oauth_handle(raw_id)
        for label, lane_id, acct in (
            ("oauth", "codex-oauth-local", handle),
            ("non_oauth", "codex-direct-local", None),
        ):
            with self.subTest(guard_lane=label), oauth_select_mod._real_temp_dir() as root:
                cfg_dir, state_dir = _write_split_env(root)
                (cfg_dir / ".orca-oauth-pending.json").write_text(
                    json.dumps({
                        "dispatch_id": None,
                        "account_handle": "acct-prev01",
                        "reason": "orca_oauth_launch_in_progress",
                        "recorded_at": 1700000000.0,
                    }),
                    encoding="utf-8",
                )
                runner = _make_split_runner(accounts=[{"id": raw_id}])
                clock = oauth_select_mod.FakeClock()
                decision: Dict[str, Any] = {
                    "placement": "local", "lane_id": lane_id, "agent": "codex",
                    "model": "gpt-5.4", "effort": "high",
                }
                if acct is not None:
                    decision["account"] = acct
                src = split_worker.worker_reply_source(
                    state_dir, config_dir=cfg_dir, runner=runner,
                    timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                )
                with self.assertRaises(SplitRefused) as ctx:
                    src(_brief(label), {"repo": "example/repo", "data_level": "local_only"}, decision)
                self.assertEqual(ctx.exception.kind, "orca_oauth_binding_unconfirmed")
                self.assertEqual(runner.counts["start"], 0)
                self.assertEqual(_seat_count(cfg_dir), 0)

        # Lock held by another fd times out with orca_oauth_select_lock_failed.
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                runner = _make_split_runner(accounts=[{"id": raw_id}])
                clock = oauth_select_mod.FakeClock()
                with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                        patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                        patch.object(exec_local, "_ORCA_OAUTH_SELECT_LOCK_TIMEOUT_S", 0.05):
                    src = split_worker.worker_reply_source(
                        state_dir, config_dir=cfg_dir, runner=runner,
                        timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                    )
                    with self.assertRaises(SplitRefused) as ctx:
                        src(
                            _brief("lockto"),
                            {"repo": "example/repo", "data_level": "local_only"},
                            {
                                "placement": "local", "lane_id": "codex-oauth-local", "agent": "codex",
                                "model": "gpt-5.4", "effort": "high", "account": handle,
                            },
                        )
                self.assertEqual(ctx.exception.kind, "orca_oauth_select_lock_failed")
                self.assertEqual(runner.counts["start"], 0)
                self.assertEqual(_seat_count(cfg_dir), 0)
            finally:
                os.close(fd)

    def test_no_receipt_keeps_guard_and_blocks_next_split_and_policy_or_lane_checks_reject(self) -> None:
        raw_id = "raw-codex-unk-1"
        handle = oauth_select_mod._oauth_handle(raw_id)

        # 1. No receipt -> split_start_unknown, guard stays and blocks next split.
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            pending_path = cfg_dir / ".orca-oauth-pending.json"
            r1 = _make_split_runner(
                accounts=[{"id": raw_id}],
                on_start=lambda _c, _n: CommandResult(0, "no receipt here\n", ""),
            )
            clock = oauth_select_mod.FakeClock()
            decision = {
                "placement": "local", "lane_id": "codex-oauth-local", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": handle,
            }
            src1 = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=r1,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            with self.assertRaises(SplitRefused) as ctx1:
                src1(_brief("unk1"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertEqual(ctx1.exception.kind, "split_start_unknown")
            self.assertTrue(pending_path.exists())
            doc = json.loads(pending_path.read_text(encoding="utf-8"))
            self.assertIsNone(doc["dispatch_id"])
            self.assertEqual(doc["reason"], "orca_oauth_worker_unknown_submitted")

            # Free local seat from unknown attempt so the second split reaches the OAuth guard check.
            reg = host_reservations.registry_path(cfg_dir)
            if reg.exists():
                reg.unlink()

            r2 = _make_split_runner(accounts=[{"id": raw_id}])
            src2 = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=r2,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            with self.assertRaises(SplitRefused) as ctx2:
                src2(_brief("unk2"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertEqual(ctx2.exception.kind, "orca_oauth_binding_unconfirmed")
            self.assertEqual(r2.counts["start"], 0)

        # 2. Lane key changed during intent stage -> split_policy_changed.
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)

            def _mutate_key(stage: str, _work_dir: Path) -> None:
                if stage == "intent":
                    lanes_p = cfg_dir / "lanes.json"
                    doc = json.loads(lanes_p.read_text(encoding="utf-8"))
                    doc["lanes"][0]["key"] = "direct"
                    lanes_p.write_text(json.dumps(doc), encoding="utf-8")

            r3 = _make_split_runner(accounts=[{"id": raw_id}])
            clock = oauth_select_mod.FakeClock()
            src3 = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=r3,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep, on_stage=_mutate_key,
            )
            with self.assertRaises(SplitRefused) as ctx3:
                src3(_brief("keychg"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertEqual(ctx3.exception.kind, "split_policy_changed")
            self.assertEqual(r3.counts["start"], 0)
            self.assertEqual(_seat_count(cfg_dir), 0)

        # 3. OAuth lane resolving to non-codex agent or non-live/non-local -> invalid_split_config.
        for label, bad_lane in (
            ("non_codex_orca_agent", oauth_select_mod._oauth_lane("codex-oauth-bad", orca_agent="claude")),
            ("paused_lane", oauth_select_mod._oauth_lane("codex-oauth-bad", status="paused")),
            ("remote_lane", oauth_select_mod._oauth_lane("codex-oauth-bad", placement="remote-a")),
        ):
            with self.subTest(bad_oauth_lane=label), oauth_select_mod._real_temp_dir() as root:
                cfg_dir, state_dir = _write_split_env(root, lanes=[bad_lane])
                r4 = _make_split_runner(accounts=[{"id": raw_id}])
                clock = oauth_select_mod.FakeClock()
                src4 = split_worker.worker_reply_source(
                    state_dir, config_dir=cfg_dir, runner=r4,
                    timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
                )
                with self.assertRaises(SplitRefused) as ctx4:
                    src4(
                        _brief(label),
                        {"repo": "example/repo", "data_level": "local_only"},
                        {
                            "placement": "local", "lane_id": "codex-oauth-bad", "agent": "codex",
                            "model": "gpt-5.4", "effort": "high", "account": handle,
                        },
                    )
                self.assertEqual(ctx4.exception.kind, "invalid_split_config")
                self.assertEqual(r4.counts["start"], 0)

        # 4. Unexpected exception during worker-start releases lock and leaves write-ahead guard on disk.
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = _write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            pending_path = cfg_dir / ".orca-oauth-pending.json"

            class _Crash(BaseException):
                pass

            def _boom(_cmd: List[str], _n: int) -> Optional[CommandResult]:
                raise _Crash("boom")

            r5 = _make_split_runner(accounts=[{"id": raw_id}], on_start=_boom)
            clock = oauth_select_mod.FakeClock()
            src5 = split_worker.worker_reply_source(
                state_dir, config_dir=cfg_dir, runner=r5,
                timeout_s=60.0, poll_s=1.0, clock=clock.monotonic, sleep=clock.sleep,
            )
            with self.assertRaises(_Crash):
                src5(_brief("crash"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertFalse(oauth_select_mod._is_flock_held_by_another_fd(lock_path))
            self.assertTrue(pending_path.exists())
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["reason"], "orca_oauth_launch_in_progress")


class OAuthShadowPaidFallbackTests(unittest.TestCase):
    def _build_four_member_fixture(
        self,
        *,
        member_states: Sequence[str] = ("exhausted", "exhausted", "exhausted", "exhausted"),
        member_sources: Sequence[Optional[str]] = ("orca_oauth", "orca_oauth", "orca_oauth", "orca_oauth"),
        extra_rows: Sequence[Dict[str, Any]] = (),
        oauth_lane_extra: Optional[Dict[str, Any]] = None,
        include_oauth_lane: bool = True,
        register_paid: bool = True,
        allow_paid_key: bool = True,
        extra_lanes: Sequence[Dict[str, Any]] = (),
    ) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], List[str], str]:
        members = [oauth_select_mod._oauth_handle(f"raw-codex-m{i}") for i in range(1, 5)]
        paid_acct = "acct-p1"
        accounts: List[Dict[str, Any]] = []
        for idx, (acct, st, src) in enumerate(zip(members, member_states, member_sources)):
            if st == "MISSING":
                continue
            windows = {"5h": 0, "7d": 0} if st == "exhausted" else ({"5h": 80, "7d": 80} if st == "enough" else {"5h": None, "7d": None})
            row: Dict[str, Any] = {
                "lane": "codex", "account": acct, "family": "openai", "group": "openai-synth",
                "paid": False, "state": st, "windows": windows,
                "cooldown_until": None, "reset_at": None,
            }
            if src is not None:
                row["account_source"] = src
            accounts.append(row)
        accounts.extend(dict(r) for r in extra_rows)
        accounts.append({
            "lane": "openai", "account": paid_acct, "family": "openai", "group": "openai-synth",
            "paid": True, "state": "enough", "windows": {"balance": 25},
            "cooldown_until": None, "reset_at": None,
        })

        rating = make_rating(
            "impl-codex", task_type="implement", agent="codex", family="openai",
            group="openai-synth", model="gpt-5.4", effort="high", priority=0, source="owner line",
        )
        rating["launch_model"] = "gw-sub/prov-a/gpt-5.4"
        paid_lane = make_lane("openai-paid-local", agent="codex", account_lane="openai", priority=1, key="key-gw")
        paid_lane["launch_model"] = "gw-paid/prov-a/gpt-5.4-high"
        lanes: List[Dict[str, Any]] = []
        if include_oauth_lane:
            ol = make_lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", priority=0, key="oauth")
            if oauth_lane_extra:
                ol.update(oauth_lane_extra)
            lanes.append(ol)
        lanes.append(paid_lane)
        lanes.extend(extra_lanes)

        cfg, snap = build_env(
            [rating], lanes, accounts,
            groups={"openai-synth": ["openai"]},
            group_members={"openai-synth": members},
            paid_accounts={"openai-synth": [paid_acct]} if register_paid else {},
            account_windows={
                "subscription": {"required": ["5h", "7d"], "optional": []},
                "paid": {"required": ["balance"], "optional": []},
            },
            key_allow=([{"key": "key-gw", "account": paid_acct, "model": "gpt-5.4", "allowed": True}] if allow_paid_key else []),
            taken_at=_NOW_ISO,
        )
        node = dict(make_node(task_type="implement", stage="work", risk="normal"), owned_files=["src/app.py"], est_lines=40)
        return cfg, snap, node, members, paid_acct

    def _paid_exclusion_reasons(self, res: Mapping[str, Any], paid_acct: str) -> List[str]:
        return [
            e["reason"]
            for e in res.get("excluded", [])
            if str(e.get("cand", "")).endswith("/" + paid_acct)
        ]

    def test_shadow_row_enough_unknown_or_bad_windows_does_not_block_paid_fallback(self) -> None:
        shadows = [
            ("enough", {"lane": "codex", "account": "acct-shadow-1", "family": "openai", "group": "openai-synth",
                        "paid": False, "state": "enough", "windows": {"5h": 95, "7d": 95}, "cooldown_until": None, "reset_at": None}),
            ("unknown", {"lane": "codex", "account": "acct-shadow-1", "family": "openai", "group": "openai-synth",
                         "paid": False, "state": "unknown", "windows": {"5h": None, "7d": None}, "cooldown_until": None, "reset_at": None}),
            ("invalid_windows", {"lane": "codex", "account": "acct-shadow-1", "family": "openai", "group": "openai-synth",
                                 "paid": False, "state": "enough", "windows": {"5h": "bad-num"}, "cooldown_until": None, "reset_at": None}),
        ]
        for label, shadow in shadows:
            with self.subTest(shadow=label):
                cfg, snap, node, _members, paid_acct = self._build_four_member_fixture(extra_rows=[shadow])
                res = route.route(node, cfg, snap, _NOW_ISO)
                self.assertEqual(res.get("lane_id"), "openai-paid-local", res)
                self.assertEqual(res.get("account"), paid_acct, res)
                self.assertIs(res.get("paid"), True, res)

    def test_shadow_paid_fallback_negatives_all_refuse_paid(self) -> None:
        shadow_row = {
            "lane": "codex", "account": "acct-shadow-1", "family": "openai", "group": "openai-synth",
            "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90}, "cooldown_until": None, "reset_at": None,
        }

        # (a) Member enough, unknown, or missing.
        for label, states in (
            ("member_enough", ("enough", "exhausted", "exhausted", "exhausted")),
            ("member_unknown", ("unknown", "exhausted", "exhausted", "exhausted")),
            ("member_missing", ("MISSING", "exhausted", "exhausted", "exhausted")),
        ):
            with self.subTest(case=label):
                cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(member_states=states, extra_rows=[shadow_row])
                res = route.route(node, cfg, snap, _NOW_ISO)
                self.assertNotEqual(res.get("account"), paid_acct, res)
                self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (b) In-member gateway row enough.
        with self.subTest(case="in_member_gateway_enough"):
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                member_states=("enough", "exhausted", "exhausted", "exhausted"),
                member_sources=(None, "orca_oauth", "orca_oauth", "orca_oauth"),
                extra_rows=[shadow_row],
            )
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (c) Extra non-member orca_oauth row.
        with self.subTest(case="extra_nonmember_oauth"):
            extra_oauth = dict(shadow_row, account="acct-extra-oauth", state="exhausted", windows={"5h": 0, "7d": 0}, account_source="orca_oauth")
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(extra_rows=[shadow_row, extra_oauth])
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (d) Extra non-member row on another lane.
        with self.subTest(case="extra_other_lane"):
            other_lane = make_lane("codex-alt-local", agent="codex", account_lane="codex-alt", priority=2, key="direct")
            extra_other = dict(shadow_row, lane="codex-alt", account="acct-other-lane", state="exhausted", windows={"5h": 0, "7d": 0})
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                extra_rows=[shadow_row, extra_other], extra_lanes=[other_lane],
            )
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (e) Duplicate shadow row, unknown account_source, or group == "unknown".
        for label, extras in (
            ("dup_shadow", [shadow_row, dict(shadow_row)]),
            ("unknown_account_source", [dict(shadow_row, account_source="mystery_src")]),
            ("unknown_group", [dict(shadow_row, group="unknown")]),
        ):
            with self.subTest(case=label):
                cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(extra_rows=extras)
                res = route.route(node, cfg, snap, _NOW_ISO)
                self.assertNotEqual(res.get("account"), paid_acct, res)
                self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (f) Plain deployment with no OAuth rows + extra non-member row.
        with self.subTest(case="plain_no_oauth_rows"):
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                member_sources=(None, None, None, None),
                extra_rows=[shadow_row],
            )
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (g) OAuth rows present, but no trusted live OAuth lane.
        for label, lane_extra in (
            ("stopped_oauth_lane", {"status": "stopped"}),
            ("unprobed_oauth_lane", {"status": "entry_present_unprobed"}),
            ("direct_lane", {"key": "direct"}),
        ):
            with self.subTest(case=label):
                cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                    oauth_lane_extra=lane_extra, extra_rows=[shadow_row],
                )
                res = route.route(node, cfg, snap, _NOW_ISO)
                self.assertNotEqual(res.get("account"), paid_acct, res)
                self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (h) Paid account not registered in paid_accounts.
        with self.subTest(case="paid_unregistered"):
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                extra_rows=[shadow_row], register_paid=False,
            )
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("subscription_not_exhausted", self._paid_exclusion_reasons(res, paid_acct))

        # (i) key_allow does not allow paid account.
        with self.subTest(case="key_not_allowed"):
            cfg, snap, node, _m, paid_acct = self._build_four_member_fixture(
                extra_rows=[shadow_row], allow_paid_key=False,
            )
            res = route.route(node, cfg, snap, _NOW_ISO)
            self.assertNotEqual(res.get("account"), paid_acct, res)
            self.assertIn("key_not_allowed", self._paid_exclusion_reasons(res, paid_acct))

    def test_bundle_assign_shadow_respects_paid_allow(self) -> None:
        members = [oauth_select_mod._oauth_handle(f"raw-codex-b{i}") for i in range(1, 5)]
        for allow_paid in (True, False):
            with self.subTest(paid_allow=allow_paid):
                task = route_bundle_mod.base_task()
                rules = route_bundle_mod.synth_rules()
                if not allow_paid:
                    rules["paid_allow"] = []
                pool = [
                    route_bundle_mod.cand(
                        "w-paid", family="openai", paid=True, quota_group="paid-oai",
                        model="gpt-5.4", roles=["writer"], priority=0,
                    ),
                    route_bundle_mod.cand("w-free", family="google", roles=["writer"], priority=1),
                    route_bundle_mod.cand("r-a", family="anthropic", roles=["reviewer"]),
                ]
                config, snapshot = route_bundle_mod._pool_to_fixtures(pool, rules)
                config["routing"]["group_members"]["paid-oai"] = list(members)
                config["lanes"]["lanes"].append({
                    "id": "codex-oauth-local",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "local",
                    "status": "live",
                    "entry": "entry",
                    "submit_point": "submit",
                    "probe": "probe",
                    "reject_codes": ["blocked"],
                    "key": "oauth",
                })
                config["readings_map"]["lanes"]["codex"] = {"required_windows": ["5h", "7d"]}
                snapshot["accounts"] = [a for a in snapshot["accounts"] if a.get("account") != "acct-sub-exhausted"]
                for m in members:
                    snapshot["accounts"].append({
                        "lane": "codex", "account": m, "group": "paid-oai", "family": "openai",
                        "state": "exhausted", "paid": False, "windows": {"5h": 0, "7d": 0},
                        "account_source": "orca_oauth",
                    })
                snapshot["accounts"].append({
                    "lane": "codex", "account": "acct-shadow-bundle", "group": "paid-oai", "family": "openai",
                    "state": "enough", "paid": False, "windows": {"5h": 95, "7d": 95},
                })
                res = route.route(route_bundle_mod._task_to_node(task), config, snapshot, route_bundle_mod.BUNDLE_NOW)
                if allow_paid:
                    self.assertEqual((res.get("writer") or {}).get("cand"), "w-paid", res)
                else:
                    self.assertNotEqual((res.get("writer") or {}).get("cand"), "w-paid", res)
                    self.assertTrue(
                        any(e.get("cand") == "w-paid" and e.get("reason") == "paid_not_allowed"
                            for e in res.get("excluded", [])),
                        res,
                    )


class ServerRecordAndGuardHygieneTests(unittest.TestCase):
    def test_server_record_never_confirms_binding_and_settled_or_absent_stage_still_confirms(self) -> None:
        did = "ctx_srv_0001"
        for label, result_obj in (
            ("absent_stage", {"dispatchId": did, "state": "ready"}),
            ("settled_stage", {"dispatchId": did, "state": "ready", "stage": "settled"}),
        ):
            with self.subTest(pos=label):
                res = CommandResult(0, json.dumps({"ok": True, "result": result_obj}), "")
                self.assertEqual(exec_local._classify_orca_worker_show(res, did), "bound")

        neg_results = [
            ("stage_ready", {"dispatchId": did, "state": "ready", "stage": "server_record"}),
            ("stage_upper_ws_ready", {"dispatchId": did, "state": "ready", "stage": "  SERVER_RECORD  "}),
            ("stage_exited", {"dispatchId": did, "state": "starting", "liveness": "exited", "stage": "server_record"}),
            ("worker_stage", {"dispatchId": did, "state": "ready", "worker": {"stage": "server_record"}}),
            ("source_marker", {"dispatchId": did, "state": "ready", "source": "Server_Record"}),
            ("status_marker", {"dispatchId": did, "state": "ready", "status": " server_record "}),
        ]
        for label, result_obj in neg_results:
            with self.subTest(neg=label):
                res = CommandResult(0, json.dumps({"ok": True, "result": result_obj}), "")
                self.assertEqual(exec_local._classify_orca_worker_show(res, did), "unconfirmed")

        # Polling: server_record first, then real ready -> confirms and clears guard.
        raw1, raw2 = "raw-codex-srv1", "raw-codex-srv2"
        handle1, handle2 = oauth_select_mod._oauth_handle(raw1), oauth_select_mod._oauth_handle(raw2)
        accounts = [{"id": raw1}, {"id": raw2}]
        with oauth_select_mod._real_temp_dir() as root:
            h = oauth_select_mod._setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            fake_ws = root / "orca-workspaces" / "ws-srv-ok"
            fake_ws.mkdir(parents=True, exist_ok=True)
            receipt = orca_probe.format_receipt_line(did, state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}")
            calls = {"n": 0}

            def _on_show_then_ready(_cmd: List[str]) -> CommandResult:
                calls["n"] += 1
                if calls["n"] == 1:
                    return CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "ready", "stage": "server_record"}}), "")
                return CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "ready", "stage": "settled"}}), "")

            clock = oauth_select_mod.FakeClock()
            r_ok = oauth_select_mod._wrap_oauth_runner(
                h, accounts=accounts, on_show=_on_show_then_ready,
                worker_start_result=CommandResult(0, receipt + "\n", ""),
            )
            with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                    patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 1.0), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                res_ok = run_exec(h, r_ok, task_id="t-srv-ok", node_id="n-srv-ok", account_handle=handle1, now=1700000001.0)
            self.assertEqual(res_ok.status, "submitted", res_ok)
            self.assertEqual(calls["n"], 2)
            self.assertFalse(pending_path.exists())

        # Via execute_local: post-start polling timeout on server_record keeps submitted + guard with dispatch_id,
        # and pre-launch recheck on server_record refuses with orca_oauth_binding_unconfirmed + zero select/start.
        with oauth_select_mod._real_temp_dir() as root:
            h = oauth_select_mod._setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            fake_ws = root / "orca-workspaces" / "ws-srv-to"
            fake_ws.mkdir(parents=True, exist_ok=True)
            receipt = orca_probe.format_receipt_line(did, state="starting", workspace=f"{SYNTH_PROJECT_ID}::{fake_ws}")
            srv_reply = CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": "ready", "stage": "server_record"}}), "",
            )
            clock = oauth_select_mod.FakeClock()
            r1 = oauth_select_mod._wrap_oauth_runner(
                h, accounts=accounts, on_show=lambda _c: srv_reply,
                worker_start_result=CommandResult(0, receipt + "\n", ""),
            )
            with patch.object(exec_local, "_oauth_monotonic", clock.monotonic), \
                    patch.object(exec_local, "_oauth_sleep", clock.sleep), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 0.5), \
                    patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                res1 = run_exec(h, r1, task_id="t-srv-to", node_id="n-srv-to", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res1.status, res1.submitted, res1.dispatch_id), ("submitted", True, did))
            self.assertTrue(pending_path.exists())
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["dispatch_id"], did)

            r2 = oauth_select_mod._wrap_oauth_runner(h, accounts=accounts, on_show=lambda _c: srv_reply)
            res2 = execute_local(
                _make_valid_dispatch(LANE_IMPLEMENT, task_id="t-srv-pre", node_id="n-srv-pre", account_handle=handle2),
                ledger=Ledger(str(root / "state2")), runner=r2, config_dir=h.config_dir, now=1700000002.0,
            )
            self.assertEqual((res2.status, res2.reason, res2.submitted, res2.slot_kept),
                             ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in r2.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in r2.seq))

    def test_config_dir_hygiene_tightens_on_lock_and_rejects_bad_dirs(self) -> None:
        raw1 = "raw-codex-dir1"
        handle1 = oauth_select_mod._oauth_handle(raw1)

        # Positive: 0700 dir works directly; 0755 and 0775 dirs are tightened to 0700 via execute_local.
        with oauth_select_mod._real_temp_dir() as root:
            d0700 = root / "cfg0700"
            d0700.mkdir(mode=0o700)
            os.chmod(d0700, 0o700)
            with exec_local._orca_oauth_select_lock(d0700):
                self.assertEqual(exec_local._read_orca_oauth_pending(d0700), ("absent", None))
                exec_local._write_orca_oauth_pending(
                    d0700, dispatch_id=None, account_handle="acct-ok1", reason="r", recorded_at=1.0,
                )
                self.assertEqual(exec_local._read_orca_oauth_pending(d0700)[0], "present")
                exec_local._clear_orca_oauth_pending(d0700)
                self.assertEqual(exec_local._read_orca_oauth_pending(d0700), ("absent", None))

        for mode in (0o755, 0o775):
            with self.subTest(tighten_mode=oct(mode)), oauth_select_mod._real_temp_dir() as root:
                h = oauth_select_mod._setup_oauth_env(root)
                os.chmod(h.config_dir, mode)
                self.assertEqual(stat.S_IMODE(os.stat(h.config_dir).st_mode), mode)
                # Direct read on 0755/0775 must fail closed as invalid without changing mode.
                self.assertEqual(exec_local._read_orca_oauth_pending(h.config_dir), ("invalid", None))
                self.assertEqual(stat.S_IMODE(os.stat(h.config_dir).st_mode), mode)
                runner = oauth_select_mod._wrap_oauth_runner(h, accounts=[{"id": raw1}])
                res = run_exec(h, runner, task_id=f"t-m-{mode}", node_id=f"n-m-{mode}", account_handle=handle1, now=1700000001.0)
                self.assertEqual(res.status, "submitted", res)
                self.assertEqual(stat.S_IMODE(os.stat(h.config_dir).st_mode), 0o700)

        # Negative: fchmod failure during execute_local -> orca_oauth_select_lock_failed, zero start.
        with oauth_select_mod._real_temp_dir() as root:
            h = oauth_select_mod._setup_oauth_env(root)
            os.chmod(h.config_dir, 0o755)
            runner = oauth_select_mod._wrap_oauth_runner(h, accounts=[{"id": raw1}])
            with patch.object(os, "fchmod", side_effect=OSError(errno.EPERM, "fchmod denied")):
                res = run_exec(h, runner, task_id="t-fchmod", node_id="n-fchmod", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                             ("before_submit_point", "orca_oauth_select_lock_failed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))

        # Negative: symlink, regular file, missing, wrong owner -> lock fails, read invalid, write/clear OSError.
        with oauth_select_mod._real_temp_dir() as root:
            target = root / "real-target"
            target.mkdir(mode=0o755)
            os.chmod(target, 0o755)
            sentinel = target / ".orca-oauth-pending.json"
            sentinel.write_text('{"keep":"yes"}\n', encoding="utf-8")
            sym_dir = root / "sym-cfg"
            os.symlink(target, sym_dir)
            reg_file = root / "reg-cfg"
            reg_file.write_text("x", encoding="utf-8")
            missing_dir = root / "no-such-cfg"
            owner_dir = root / "owner-cfg"
            owner_dir.mkdir(mode=0o700)
            os.chmod(owner_dir, 0o700)

            bad_cases = [
                ("symlink", sym_dir, None),
                ("regular_file", reg_file, None),
                ("missing", missing_dir, None),
                ("wrong_owner", owner_dir, os.geteuid() + 1),
            ]
            for label, cfg_path, fake_uid in bad_cases:
                with self.subTest(bad_dir=label):
                    ctx_mgr = patch.object(os, "geteuid", return_value=fake_uid) if fake_uid is not None else patch.dict(os.environ, {})
                    with ctx_mgr:
                        with self.assertRaises(exec_local.ExecLocalError) as lctx:
                            with exec_local._orca_oauth_select_lock(cfg_path):
                                pass
                        self.assertEqual(lctx.exception.code, "orca_oauth_select_lock_failed")
                        self.assertEqual(exec_local._read_orca_oauth_pending(cfg_path), ("invalid", None))
                        with self.assertRaises(OSError):
                            exec_local._write_orca_oauth_pending(
                                cfg_path, dispatch_id=None, account_handle="acct-x1", reason="r", recorded_at=1.0,
                            )
                        with self.assertRaises(OSError):
                            exec_local._clear_orca_oauth_pending(cfg_path)
            # Symlink target content and permissions must be untouched.
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o755)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), '{"keep":"yes"}\n')

    def test_recorded_at_huge_int_and_invalid_values(self) -> None:
        with oauth_select_mod._real_temp_dir() as root:
            cfg = root / "cfg"
            cfg.mkdir(mode=0o700)
            os.chmod(cfg, 0o700)
            pending_path = cfg / ".orca-oauth-pending.json"

            for good in (0, 1700000000, 1700000000.5):
                with self.subTest(good=good):
                    pending_path.write_text(
                        json.dumps({
                            "dispatch_id": None, "account_handle": "acct-ok1",
                            "reason": "orca_oauth_launch_in_progress", "recorded_at": good,
                        }),
                        encoding="utf-8",
                    )
                    state, doc = exec_local._read_orca_oauth_pending(cfg)
                    self.assertEqual(state, "present")
                    assert doc is not None
                    self.assertEqual(doc["recorded_at"], float(good))

            bad_raw_tokens = [
                ("huge_pos", str(10 ** 400)),
                ("huge_neg", str(-(10 ** 400))),
                ("nan", "NaN"),
                ("inf", "Infinity"),
                ("bool_true", "true"),
            ]
            for label, tok in bad_raw_tokens:
                with self.subTest(bad=label):
                    raw_json = (
                        '{"dispatch_id":null,"account_handle":"acct-ok1",'
                        f'"reason":"orca_oauth_launch_in_progress","recorded_at":{tok}}}'
                    )
                    pending_path.write_text(raw_json, encoding="utf-8")
                    self.assertEqual(exec_local._read_orca_oauth_pending(cfg), ("invalid", None))

        # End-to-end via execute_local: huge recorded_at fails closed as orca_oauth_binding_unconfirmed,
        # zero select/start, guard file untouched.
        raw1 = "raw-codex-big1"
        handle1 = oauth_select_mod._oauth_handle(raw1)
        with oauth_select_mod._real_temp_dir() as root:
            h = oauth_select_mod._setup_oauth_env(root)
            os.chmod(h.config_dir, 0o700)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            huge_raw = (
                '{"dispatch_id":null,"account_handle":"acct-ok1",'
                f'"reason":"orca_oauth_launch_in_progress","recorded_at":{10 ** 400}}}'
            )
            pending_path.write_text(huge_raw, encoding="utf-8")
            runner = oauth_select_mod._wrap_oauth_runner(h, accounts=[{"id": raw1}])
            res = run_exec(h, runner, task_id="t-huge", node_id="n-huge", account_handle=handle1, now=1700000001.0)
            self.assertEqual((res.status, res.reason, res.submitted, res.slot_kept),
                             ("before_submit_point", "orca_oauth_binding_unconfirmed", False, False))
            self.assertFalse(any(c[:3] == ["orca", "account", "select"] for c in runner.seq))
            self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c for c in runner.seq))
            self.assertEqual(pending_path.read_text(encoding="utf-8"), huge_raw)


if __name__ == "__main__":
    unittest.main()
