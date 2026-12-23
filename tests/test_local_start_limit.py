"""Regression tests for local worker start time limit, bound-seat lifetime, and nonzero receipt id."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import unittest
from typing import List, Optional

from tests import config_test_dir
from tests._helpers_accept_exec import (
    _FakeEnv,
    _make_fake_runner,
    orca_lane,
    run_exec,
    write_limits,
)
from workro import exec_local, host_reservations, orca_probe
from workro.exec_local import (
    CommandResult,
    DEFAULT_EXEC_TIMEOUT_S,
    DEFAULT_LOCAL_WORKER_START_TIMEOUT_S,
    LANE_AUDIT,
    LANE_IMPLEMENT,
    LANE_NON_REPO,
)
from workro.host_reservations import counts, registry_path, reserve


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class TestLocalStartLimit(unittest.TestCase):
    """Bound local workers never expire on the start call deadline; start limit defaults to 180s."""

    def test_bound_local_worker_stays_past_old_deadline_and_frees_on_exited_close(self) -> None:
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            write_limits(h.config_dir, local_workers=[1, 1], external_procs=12)
            base_runner = _make_fake_runner(h, local_active_workers=0, external_procs=0)

            t0 = 1700000000.0
            res = run_exec(
                h, base_runner, LANE_IMPLEMENT,
                node_id="n-bound-1", task_id="task-bound-1", attempt_id=1, fence=1,
                now=t0,
            )
            self.assertEqual(res.status, "submitted", res)
            self.assertIsNotNone(res.dispatch_id)
            did = res.dispatch_id
            assert did is not None

            reg = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
            self.assertEqual(len(reg["entries"]), 1)
            tok1, ent1 = next(iter(reg["entries"].items()))
            terminal = ent1["terminal_handle"]
            self.assertEqual(ent1["dispatch_id"], did)
            self.assertNotIn("deadline_utc", ent1)
            self.assertNotIn("owner_pid", ent1)
            self.assertNotIn("pgid", ent1)
            self.assertNotIn("expires_at", ent1)

            t_far = t0 + 86400.0
            liveness = "live"
            close_calls: List[List[str]] = []

            def check_runner(argv, **kw):
                if list(argv[:3]) == ["orca", "orchestration", "worker-show"]:
                    return 0, json.dumps({"ok": True, "result": {
                        "dispatchId": did, "terminal": terminal, "liveness": liveness,
                    }}), ""
                if list(argv[:3]) == ["orca", "terminal", "close"]:
                    cur = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
                    self.assertIn(tok1, cur["entries"])
                    close_calls.append(list(argv))
                    return 0, json.dumps({"ok": True, "result": {"close": {"handle": terminal, "ptyKilled": True}}}), ""
                raise AssertionError(f"Unexpected command: {argv}")

            other_state = Path(td) / "state-other"
            other_state.mkdir()

            self.assertEqual(
                reserve("local", "local", "tok-next", 1, other_state, cap=1, config_dir=h.config_dir, now=t_far, runner=check_runner),
                (False, "pool_cap_reached"),
            )
            self.assertEqual(close_calls, [])
            reg_still = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
            self.assertIn(tok1, reg_still["entries"])
            self.assertEqual(counts("local", config_dir=h.config_dir, now=t_far, runner=check_runner), {"local": {"local": 1}})
            self.assertEqual(close_calls, [])

            liveness = "exited"
            self.assertEqual(
                reserve("local", "local", "tok-next", 1, other_state, cap=1, config_dir=h.config_dir, now=t_far + 1.0, runner=check_runner),
                (True, None),
            )
            self.assertEqual(
                close_calls,
                [["orca", "terminal", "close", "--terminal", terminal, "--tab", "--json", "--environment", "local"]],
            )
            reg_after = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))
            self.assertNotIn(tok1, reg_after["entries"])
            self.assertIn("tok-next", reg_after["entries"])

    def test_unbound_entry_still_expires_at_deadline(self) -> None:
        with config_test_dir() as td:
            root = Path(td)
            cfg = root / "cfg"
            cfg.mkdir()
            state_a = root / "state-a"
            state_b = root / "state-b"
            state_a.mkdir()
            state_b.mkdir()

            t0 = 1700000000.0
            deadline = _iso_utc(t0 + 180.0)
            self.assertEqual(
                reserve(
                    "local", "local", "tok-unbound", 1, state_a, cap=1, config_dir=cfg,
                    now=t0, deadline_utc=deadline, reserve_ttl_s=3600.0,
                ),
                (True, None),
            )
            ent = json.loads(registry_path(cfg).read_text(encoding="utf-8"))["entries"]["tok-unbound"]
            self.assertEqual(ent["deadline_utc"], deadline)

            self.assertEqual(counts("local", config_dir=cfg, now=t0 + 179.0), {"local": {"local": 1}})
            self.assertEqual(
                reserve("local", "local", "tok-b", 1, state_b, cap=1, config_dir=cfg, now=t0 + 179.0),
                (False, "pool_cap_reached"),
            )

            self.assertEqual(counts("local", config_dir=cfg, now=t0 + 180.0), {})
            self.assertEqual(
                reserve("local", "local", "tok-b", 1, state_b, cap=1, config_dir=cfg, now=t0 + 180.0),
                (True, None),
            )

            # Unbound entry with a terminal handle also closes at its deadline.
            term_state = root / "state-term"
            term_state.mkdir()
            cfg2 = root / "cfg2"
            cfg2.mkdir()
            self.assertEqual(
                reserve(
                    "local", "local", "tok-unbound-term", 1, term_state, cap=1, config_dir=cfg2,
                    now=t0, terminal_handle="term_unbound_01", deadline_utc=deadline, reserve_ttl_s=3600.0,
                ),
                (True, None),
            )
            closed: List[List[str]] = []

            def close_runner(argv, **kw):
                closed.append(list(argv))
                return 0, json.dumps({"ok": True, "result": {"close": {"handle": "term_unbound_01", "ptyKilled": True}}}), ""

            self.assertEqual(counts("local", config_dir=cfg2, now=t0 + 179.0, runner=close_runner), {"local": {"local": 1}})
            self.assertEqual(closed, [])
            self.assertEqual(counts("local", config_dir=cfg2, now=t0 + 180.0, runner=close_runner), {})
            self.assertEqual(
                closed,
                [["orca", "terminal", "close", "--terminal", "term_unbound_01", "--tab", "--json", "--environment", "local"]],
            )

    def test_worker_start_timeout_defaults_to_180_respects_overrides_and_script_review_stays_60(self) -> None:
        self.assertEqual(DEFAULT_EXEC_TIMEOUT_S, 60.0)
        self.assertEqual(DEFAULT_LOCAL_WORKER_START_TIMEOUT_S, 180.0)

        t0 = 1700000000.0

        def _capture_worker_start(h: _FakeEnv, lane: str = LANE_IMPLEMENT, **kw):
            base = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            seen_timeout: List[Optional[float]] = []
            seen_deadline: List[Optional[str]] = []

            def spy(argv, *, cwd=None, env=None, timeout=None):
                if len(argv) >= 3 and argv[1:3] == ["orchestration", "worker-start"] and "--help" not in argv:
                    seen_timeout.append(timeout)
                    entries = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))["entries"]
                    self.assertEqual(len(entries), 1)
                    seen_deadline.append(next(iter(entries.values())).get("deadline_utc"))
                return base(argv, cwd=cwd, env=env, timeout=timeout)

            res = run_exec(h, spy, lane, now=t0, **kw)
            self.assertEqual(res.status, "submitted", res)
            self.assertEqual(len(seen_timeout), 1)
            return seen_timeout[0], seen_deadline[0]

        # 1. Local Orca worker without caller or lane timeout gets 180s and matching reservation deadline.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            timeout_val, deadline_val = _capture_worker_start(h, LANE_IMPLEMENT, node_id="n-d1", task_id="t-d1")
            self.assertEqual(timeout_val, 180.0)
            self.assertEqual(deadline_val, _iso_utc(t0 + 180.0))

        # 2. Local Orca review worker without caller or lane timeout also gets 180s.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            timeout_val, deadline_val = _capture_worker_start(h, LANE_AUDIT, node_id="n-d2", task_id="t-d2")
            self.assertEqual(timeout_val, 180.0)
            self.assertEqual(deadline_val, _iso_utc(t0 + 180.0))

        # 3. Caller timeout overrides default 180s.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            timeout_val, deadline_val = _capture_worker_start(
                h, LANE_IMPLEMENT, node_id="n-c1", task_id="t-c1", timeout_s=75.0,
            )
            self.assertEqual(timeout_val, 75.0)
            self.assertEqual(deadline_val, _iso_utc(t0 + 75.0))

        # 4. Lane timeout overrides default 180s; caller timeout still beats lane timeout.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_lanes([orca_lane(LANE_IMPLEMENT, timeout_s=125)])
            timeout_lane, deadline_lane = _capture_worker_start(
                h, LANE_IMPLEMENT, node_id="n-l1", task_id="t-l1",
            )
            self.assertEqual(timeout_lane, 125.0)
            self.assertEqual(deadline_lane, _iso_utc(t0 + 125.0))

        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            h.write_lanes([orca_lane(LANE_IMPLEMENT, timeout_s=125)])
            timeout_caller, deadline_caller = _capture_worker_start(
                h, LANE_IMPLEMENT, node_id="n-l2", task_id="t-l2", timeout_s=95.0,
            )
            self.assertEqual(timeout_caller, 95.0)
            self.assertEqual(deadline_caller, _iso_utc(t0 + 95.0))

        # 5. Direct review command (script review) still gets 60s.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            script = h.root / "fake_audit.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(script, 0o755)
            lanes = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
            for lane in lanes["lanes"]:
                if lane["id"] == LANE_AUDIT:
                    lane["entry"] = f"{script} review"
                    lane["submit_point"] = "audit_entry_invoked"
            (h.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
            h.write_exec_config(entries={"review_script": str(script), "review_reviewer": "rev-bot", "orca_cmd": "orca", "git_cmd": "git"})

            writer_wt = h.root / "writer-wt"
            writer_wt.mkdir()
            git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t.invalid")
            subprocess.run(["git", "init", "-q", str(writer_wt)], check=True)
            (writer_wt / "f.txt").write_text("a\n", encoding="utf-8")
            (writer_wt / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(writer_wt), "add", "f.txt", "AGENTS.md"], check=True)
            subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "base"], check=True, env=git_env)
            base_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()
            (writer_wt / "f.txt").write_text("b\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(writer_wt), "add", "f.txt"], check=True)
            subprocess.run(["git", "-C", str(writer_wt), "commit", "-q", "-m", "tip"], check=True, env=git_env)
            tip_s = subprocess.check_output(["git", "-C", str(writer_wt), "rev-parse", "HEAD"], text=True).strip()

            h.ledger.append({"type": "graph_accepted", "node": "n-srev-1", "writer_node_id": "n-w-1", "graph": "t-srev-1"})
            h.ledger.append({
                "type": "submit", "node": "n-w-1", "node_type": "implement", "graph": "t-w-1", "feature": "t-w-1",
                "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                "sha": base_s, "sample_ref": "ctx_w_1", "state": "submitted", "status": "submitted",
                "worktree_path": str(writer_wt),
            })
            h.ledger.append({
                "type": "receipt", "node": "n-w-1", "node_type": "implement", "graph": "t-w-1", "feature": "t-w-1",
                "placement": LANE_IMPLEMENT, "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1, "repo": "owner/demo-repo",
                "sha": base_s, "commit": tip_s, "sample_ref": "ctx_w_1", "state": "completed", "status": "completed",
                "exit_code": 0, "timestamp": t0 - 10.0,
            })

            infra = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            review_timeouts: List[Optional[float]] = []
            review_deadlines: List[Optional[str]] = []

            def sr_runner(argv, *, cwd=None, env=None, timeout=None):
                if argv[0] == str(script):
                    review_timeouts.append(timeout)
                    entries = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))["entries"]
                    review_deadlines.append(next(iter(entries.values())).get("deadline_utc"))
                    ff = argv[argv.index("--findings-file") + 1]
                    Path(ff).write_text(json.dumps({"verdict": "approve"}), encoding="utf-8")
                    return CommandResult(0, "", "")
                if argv[0] == "git":
                    return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
                return infra(argv, cwd=cwd, env=env, timeout=timeout)

            sr_res = run_exec(
                h, sr_runner, LANE_AUDIT,
                now=t0, node_id="n-srev-1", task_id="t-srev-1", base_sha=base_s,
            )
            self.assertEqual(sr_res.status, "completed", sr_res)
            self.assertEqual(review_timeouts, [60.0])
            self.assertEqual(review_deadlines, [_iso_utc(t0 + 60.0)])

        # 6. Local non-repo command also stays at 60s.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            base = _make_fake_runner(h, local_active_workers=0, external_procs=0)
            non_repo_timeouts: List[Optional[float]] = []

            def nr_spy(argv, *, cwd=None, env=None, timeout=None):
                if argv and argv[0] == str(h.non_repo_script):
                    non_repo_timeouts.append(timeout)
                return base(argv, cwd=cwd, env=env, timeout=timeout)

            nr_res = run_exec(h, nr_spy, LANE_NON_REPO, now=t0, node_id="n-nr-1", task_id="t-nr-1")
            self.assertEqual(nr_res.status, "completed", nr_res)
            self.assertEqual(non_repo_timeouts, [60.0])

    def test_worker_start_nonzero_preserves_valid_dispatch_id_or_omits_when_absent(self) -> None:
        t0 = 1700000000.0

        # 1. Exit code 1 with a valid dispatch id in the printed receipt.
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            write_limits(h.config_dir, local_workers=[1, 1], external_procs=12)
            receipt = orca_probe.format_receipt_line("ctx_nz_0001") + "\n"
            runner = _make_fake_runner(
                h, local_active_workers=0, external_procs=0,
                worker_start_result=CommandResult(returncode=1, stdout=receipt, stderr="exited after launch"),
            )
            res = run_exec(
                h, runner, LANE_IMPLEMENT,
                node_id="n-nz-1", task_id="task-nz-1", attempt_id=1, fence=1, now=t0,
            )
            self.assertEqual(res.status, "unknown_submitted", res)
            self.assertIsNone(res.submitted)
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual(res.reason, "worker_start_nonzero_after_submit")
            self.assertEqual(res.dispatch_id, "ctx_nz_0001")
            self.assertEqual(res.exit_code, 1)

            events = h.ledger.read_events()
            sub = next(ev for ev in events if ev["type"] == "submit")
            unk = next(ev for ev in events if ev["type"] == "unknown_submitted")
            self.assertEqual(sub["sample_ref"], "ctx_nz_0001")
            self.assertEqual(unk["state"], "unknown_submitted")
            self.assertEqual(unk["status"], "needs_you")
            self.assertEqual(unk["reason"], "worker_start_nonzero_after_submit")
            self.assertEqual(unk["sample_ref"], "ctx_nz_0001")
            self.assertEqual(unk["exit_code"], 1)

            # Seat stays occupied (bound without deadline_utc).
            entries = json.loads(registry_path(h.config_dir).read_text(encoding="utf-8"))["entries"]
            self.assertEqual(len(entries), 1)
            ent = next(iter(entries.values()))
            self.assertEqual(ent["dispatch_id"], "ctx_nz_0001")
            self.assertNotIn("deadline_utc", ent)

            def live_show(argv, **kw):
                self.assertEqual(list(argv[:3]), ["orca", "orchestration", "worker-show"])
                return 0, json.dumps({"ok": True, "result": {
                    "dispatchId": "ctx_nz_0001", "terminal": ent["terminal_handle"], "liveness": "live",
                }}), ""

            self.assertEqual(counts("local", config_dir=h.config_dir, now=t0 + 86400.0, runner=live_show), {"local": {"local": 1}})

        # 2. Exit code 1 without a dispatch id behaves as before (no sample_ref, unknown_submitted, seat kept).
        with config_test_dir() as td:
            h = _FakeEnv(Path(td))
            write_limits(h.config_dir, local_workers=[1, 1], external_procs=12)
            runner = _make_fake_runner(
                h, local_active_workers=0, external_procs=0,
                worker_start_result=CommandResult(returncode=1, stdout="no receipt line\n", stderr="boom"),
            )
            res = run_exec(
                h, runner, LANE_IMPLEMENT,
                node_id="n-nz-2", task_id="task-nz-2", attempt_id=1, fence=1, now=t0,
            )
            self.assertEqual(res.status, "unknown_submitted", res)
            self.assertIsNone(res.submitted)
            self.assertFalse(res.retryable)
            self.assertTrue(res.slot_kept)
            self.assertEqual(res.reason, "worker_start_nonzero_after_submit")
            self.assertIsNone(res.dispatch_id)
            self.assertEqual(res.exit_code, 1)

            events = h.ledger.read_events()
            sub = next(ev for ev in events if ev["type"] == "submit")
            unk = next(ev for ev in events if ev["type"] == "unknown_submitted")
            self.assertNotIn("sample_ref", sub)
            self.assertNotIn("sample_ref", unk)
            self.assertEqual(unk["state"], "unknown_submitted")
            self.assertEqual(unk["status"], "needs_you")
            self.assertEqual(unk["reason"], "worker_start_nonzero_after_submit")
            self.assertEqual(unk["exit_code"], 1)
            self.assertEqual(counts("local", config_dir=h.config_dir, now=t0 + 1.0), {"local": {"local": 1}})


if __name__ == "__main__":
    unittest.main()
