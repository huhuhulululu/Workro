"""Acceptance tests A-E for cursor_cloud rework branch base and clear vendor refusals."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests import test_cursor_cloud as tc
from tests.test_s9_review_leg_deadline import _VIRTUAL_CLOCK_WRAPPER
from tests.test_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import accept, cursor_cloud, dispatch as workro_dispatch, exec_local, ledger as workro_ledger, rule_bundle

_SYNTH_KEY = "neutral-cursor-key-refusal-01"


class _LoopbackServer:
    """Small loopback HTTP server recording every POST body and serving scripted replies."""

    def __init__(self, responder: Callable[[bytes, int], Tuple[int, Dict[str, str], bytes]]) -> None:
        self.bodies: List[bytes] = []
        self.finished_agent_id: Optional[str] = None
        self._responder = responder
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                agent_id = owner.finished_agent_id
                if agent_id is None or self.path != f"/v0/agents/{agent_id}":
                    self.send_error(404)
                    return
                body = json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8")
                self._reply(200, {"Content-Type": "application/json"}, body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                idx = len(owner.bodies)
                owner.bodies.append(raw)
                self._reply(*owner._responder(raw, idx))

            def _reply(self, status: int, headers: Dict[str, str], body: bytes) -> None:
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if "Content-Length" not in headers:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _start_raw_tcp_server(raw_reply: bytes) -> Tuple[int, Callable[[], None]]:
    """Serve raw bytes (or immediate EOF when empty) over one loopback TCP accept and close cleanly."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.05)
    stop = threading.Event()

    def _loop() -> None:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                if raw_reply:
                    try:
                        conn.sendall(raw_reply)
                    except OSError:
                        pass

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()

    def _close() -> None:
        stop.set()
        try:
            srv.close()
        except OSError:
            pass
        thread.join(timeout=5)

    return srv.getsockname()[1], _close


class CursorRefusalTests(tc.CursorCloudAdapterTests):
    """Acceptance A, B, C, E against the real vendored cursor-dispatch.sh and loopback server."""

    def _start_server(self, responder: Callable[[bytes, int], Tuple[int, Dict[str, str], bytes]]) -> _LoopbackServer:
        srv = _LoopbackServer(responder)
        self.addCleanup(srv.close)
        return srv

    def _configure_two_writer_lanes(self, script_path: Path) -> None:
        self._configure_cursor_env(dispatch_script=str(script_path), base="main", wait_timeout_s=60, poll_s=1)
        routing_p = self.config_dir / "routing.json"
        routing = json.loads(routing_p.read_text(encoding="utf-8"))
        routing["ratings"].append({
            "id": "impl-codex", "source": "owner line", "task_type": "implement",
            "agent": "codex", "family": "openai", "group": "openai",
            "model": "gpt-5.4", "effort": "high", "priority": 1,
        })
        routing["groups"]["openai"] = ["openai"]
        routing["group_members"]["openai"] = ["acct-a1"]
        routing_p.write_text(json.dumps(routing), encoding="utf-8")

        lanes_p = self.config_dir / "lanes.json"
        lanes = json.loads(lanes_p.read_text(encoding="utf-8"))
        lanes["lanes"].append({
            "id": "local_orca_worker", "agent": "codex", "account_lane": "codex",
            "placement": "local", "priority": 1, "key": "direct", "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "orca_worker_start_invoked",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture probe", "source": "plan §7",
        })
        lanes_p.write_text(json.dumps(lanes), encoding="utf-8")

    def _route_impl(self, node_id: str = "impl-1") -> Tuple[int, List[Dict[str, Any]]]:
        with patch("workro.cli.readings.snapshot", return_value=self._cursor_snapshot()):
            code, rows, _ = self.invoke("route", node_id)
        return code, rows

    # ------------------------------------------------------------------
    # Acceptance A: rework sends prior branch name in source.ref; moved
    # before launch refuses with no call; moved after check fails collect.
    # ------------------------------------------------------------------
    def test_a_rework_sends_prior_branch_ref_and_guards_moved_branch(self) -> None:
        # 1. Refused writer reviewed -> repeated round on cursor_cloud puts prior branch in source.ref.
        srv = self._start_server(
            lambda raw, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": f"bc-ok-{idx}", "target": {"url": f"https://cursor.example/agents/bc-ok-{idx}"}}).encode("utf-8"),
            )
        )
        script = self._make_real_cursor_dispatch_copy(srv.port, synth_key=_SYNTH_KEY, tag="acc_a_ok")
        tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
        self._configure_cursor_env(dispatch_script=str(script), base="main", wait_timeout_s=60, poll_s=1)

        dcode, drows, _ = self.invoke(
            "dispatch", "impl-1",
            "--spec-file", str(self.spec_file),
            "--base-sha", tip1,
            "--branch", "workro/impl-1-attempt-2",
        )
        self.assertEqual(dcode, 0, drows)
        self.assertEqual((drows[0]["status"], drows[0]["branch"]), ("submitted", "workro/impl-1-attempt-2"))
        self.assertEqual(len(srv.bodies), 1)
        sent = json.loads(srv.bodies[0].decode("utf-8"))
        self.assertEqual(sent["source"], {"repository": f"https://github.com/{self.REPO}", "ref": "workro/impl-1"})
        self.assertEqual(sent["target"], {"branchName": "workro/impl-1-attempt-2", "autoCreatePr": False})

        # 2. Prior branch moves before launch -> refused, zero HTTP calls.
        for label, move_at in (("before_verify", "before_verify"), ("before_launch_check", "before_launch_check")):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                srv_m = self._start_server(
                    lambda raw, idx: (200, {"Content-Type": "application/json"}, b'{"id":"bc-should-not-run"}')
                )
                script_m = self._make_real_cursor_dispatch_copy(srv_m.port, synth_key=_SYNTH_KEY, tag=f"acc_a_{label}")
                tip_m = self._setup_attempt1_rejected_for_rework(base_cfg="main")
                self._configure_cursor_env(dispatch_script=str(script_m), base="main", wait_timeout_s=60, poll_s=1)
                moved_sha = self._make_clone_and_push(
                    "workro/impl-1-alt", files={"src/app.py": "print('moved')\n"}, parent_ref=self.base_sha, tag=f"mv_{label}",
                )
                if move_at == "before_verify":
                    self.git(self.bare_remote, "update-ref", "refs/heads/workro/impl-1", moved_sha)
                    dc, dr, _ = self.invoke(
                        "dispatch", "impl-1", "--spec-file", str(self.spec_file),
                        "--base-sha", tip_m, "--branch", "workro/impl-1-attempt-2",
                    )
                    expected_reason = "rework_base_moved"
                else:
                    orig_invoke = accept._invoke_runner
                    seen_prior = [0]

                    def race_prior(fn, argv, *, cwd=None, env=None, timeout=None):
                        res_pair = orig_invoke(fn, argv, cwd=cwd, env=env, timeout=timeout)
                        if argv and "ls-remote" in argv and argv[-1] == "refs/heads/workro/impl-1":
                            seen_prior[0] += 1
                            if seen_prior[0] == 2:
                                return exec_local.CommandResult(0, f"{moved_sha}\trefs/heads/workro/impl-1\n", ""), None
                        return res_pair

                    with patch("workro.accept._invoke_runner", side_effect=race_prior):
                        dc, dr, _ = self.invoke(
                            "dispatch", "impl-1", "--spec-file", str(self.spec_file),
                            "--base-sha", tip_m, "--branch", "workro/impl-1-attempt-2",
                        )
                    expected_reason = rule_bundle.RULES_MISMATCH_REASON
                self.assertEqual((dc, dr[0]["dispatched"], dr[0]["status"], dr[0]["reason"]), (1, False, "rejected", expected_reason))
                self.assertEqual(srv_m.bodies, [])

        # 3. Prior branch moves after the pre-launch check -> delivery not descending from start_sha refused by collector.
        self.tearDown()
        self.setUp()
        srv_after = self._start_server(
            lambda raw, idx: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"id": "bc-after-1", "target": {"url": "https://cursor.example/agents/bc-after-1"}}).encode("utf-8"),
            )
        )
        script_after = self._make_real_cursor_dispatch_copy(srv_after.port, synth_key=_SYNTH_KEY, tag="acc_a_after")
        tip_a = self._setup_attempt1_rejected_for_rework(base_cfg="main")
        self._configure_cursor_env(dispatch_script=str(script_after), base="main", wait_timeout_s=60, poll_s=1)
        dc_a, dr_a, _ = self.invoke(
            "dispatch", "impl-1", "--spec-file", str(self.spec_file),
            "--base-sha", tip_a, "--branch", "workro/impl-1-attempt-2",
        )
        self.assertEqual((dc_a, dr_a[0]["status"]), (0, "submitted"), dr_a)
        moved_after = self._make_clone_and_push(
            "workro/impl-1", files={"src/app.py": "print('force moved')\n"}, parent_ref=self.base_sha, tag="moved_after",
        )
        self._make_clone_and_push(
            "workro/impl-1-attempt-2",
            files={"src/app.py": "print('off start_sha')\n"},
            parent_ref=moved_after,
            tag="off_start",
        )
        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            cc, cr, _ = self.invoke("collect", "impl-1")
        self.assertEqual((cc, cr[0]["outcome"], cr[0]["reason"]), (1, "failed", "cursor_head_not_descendant"))

    def _reset_state_dir(self, tag: str) -> None:
        self.state = str(self.root / f"state_{tag}")
        Path(self.state).mkdir(parents=True, exist_ok=True)
        os.environ["WORKRO_STATE_DIR"] = self.state

    # ------------------------------------------------------------------
    # Acceptance B & Goal 6: clear 4xx JSON refusals free seat, record
    # pre_submit_failure, exclude cursor_cloud now and in later rounds.
    # ------------------------------------------------------------------
    def test_b_clear_refusals_exclude_lane_without_holding_seat_and_extract_bracket_code(self) -> None:
        cases = (
            ("400_bracket", 400, {"error": "[invalid_argument] Error"}, "invalid_argument", "接口返回 HTTP 400 invalid_argument"),
            ("401_auth", 401, {"error": {"code": "unauthorized", "message": "vendor_secret_401"}}, "unauthorized", "认证失败（HTTP 401 unauthorized）"),
            ("402_billing", 402, {"error": {"code": "payment_required", "message": "vendor_secret_402"}}, "payment_required", "额度或计费类拒绝（HTTP 402 payment_required）"),
            ("403_forbidden", 403, {"error": {"code": "forbidden", "message": "vendor_secret_403"}}, "forbidden", "认证失败（HTTP 403 forbidden）"),
            ("404_not_found", 404, {"error": {"code": "not_found", "message": "vendor_secret_404"}}, "not_found", "接口返回 HTTP 404 not_found"),
            ("422_unproc", 422, {"error": {"code": "unprocessable_entity", "message": "vendor_secret_422"}}, "unprocessable_entity", "接口返回 HTTP 422 unprocessable_entity"),
            ("400_quota", 400, {"error": {"code": "insufficient_quota", "message": "vendor_secret_q"}}, "insufficient_quota", "额度或计费类拒绝（HTTP 400 insufficient_quota）"),
            ("400_bracket_bad_chars", 400, {"error": "[bad/code] vendor_secret_bc"}, "unknown", "接口返回 HTTP 400 unknown"),
            ("400_bracket_too_long", 400, {"error": f"[{'x' * 65}] Error"}, "unknown", "接口返回 HTTP 400 unknown"),
            ("400_bracket_key_echo", 400, {"error": f"[{_SYNTH_KEY}] Error"}, "unknown", "接口返回 HTTP 400 unknown"),
        )
        reply: Dict[str, Any] = {"status": 400, "payload": {}}
        srv = self._start_server(
            lambda raw, idx: (reply["status"], {"Content-Type": "application/json"}, json.dumps(reply["payload"]).encode("utf-8"))
        )
        script = self._make_real_cursor_dispatch_copy(srv.port, synth_key=_SYNTH_KEY, tag="acc_b_shared")
        self._configure_two_writer_lanes(script)
        prompt_p = self.root / "p_acc_b.md"
        prompt_p.write_text(f"{cursor_cloud.DEFAULT_SAMPLE_LINE}\nGoal: refusal check\n", encoding="utf-8")
        direct_env = {"PATH": os.environ["PATH"], "HOME": str(self.fake_home), "TMPDIR": str(self.root), "LC_ALL": "C"}

        for label, status_code, payload, exp_code, exp_stderr_frag in cases:
            with self.subTest(case=label):
                reply["status"] = status_code
                reply["payload"] = payload
                self._reset_state_dir(f"acc_b_{label}")
                self.intake_plan_claim(
                    item_ref="impl-1-handover",
                    draft_split=[{
                        "id": "impl-1", "type": "implement", "owned_files": ["src/app.py"],
                        "size": {"estimate_lines": 50, "reuses": ["src/app.py patterns"]},
                        "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    }],
                )
                rcode, rrows = self._route_impl("impl-1")
                self.assertEqual((rcode, rrows[0]["decision"]["lane_id"]), (0, "cursor-cloud"), rrows)

                # Direct script run verifies exit 10 and preserved stderr classification without vendor prose/key.
                direct = subprocess.run(
                    [str(script), "--repo", self.REPO, "--task", "t-direct", "--prompt-file", str(prompt_p), "--model", "composer-2.5", "--base", "main"],
                    cwd=str(self.root), env=direct_env, capture_output=True, text=True, timeout=30, check=False,
                )
                self.assertEqual(direct.returncode, 10, direct.stderr)
                self.assertEqual(direct.stdout, "")
                self.assertIn(exp_stderr_frag, direct.stderr)
                self.assertNotIn(_SYNTH_KEY, direct.stderr)
                self.assertNotIn("vendor_secret_", direct.stderr)

                # Full CLI dispatch through dispatch.py.
                dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                row = drows[0]
                exp_reason = f"cursor_cloud_refused: HTTP {status_code} {exp_code}"
                self.assertEqual(dcode, 1, row)
                self.assertEqual(
                    (row["dispatched"], row["status"], row["submitted"], row["dispatch_id"], row["exit_code"], row["reason"], row["failure_class"]),
                    (False, "before_submit_point", False, None, 10, exp_reason, "pre_submit_failure"),
                )
                events = workro_ledger.Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(workro_ledger.validate_event(ev), ev)
                self.assertFalse(any(ev["type"] == "submit" for ev in events))
                self.assertFalse(any(ev["type"] == "unknown_submitted" for ev in events))
                self.assertEqual(workro_dispatch.count_inflight_dispatches(events, "cursor_cloud"), 0)
                self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "impl-1"))
                self.assertFalse(cursor_cloud.has_inflight_claim(self.state, "impl-1", "impl-1"))
                self.assertEqual([p for p in (Path(self.state) / "specs").rglob("*") if p.is_file()] if (Path(self.state) / "specs").exists() else [], [])
                raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
                self.assertNotIn(_SYNTH_KEY, raw_ledger)
                self.assertNotIn("vendor_secret_", raw_ledger)

                # Re-dispatching on the same lane without re-routing is refused (no second call on this lane).
                calls_so_far = len(srv.bodies)
                d2, r2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((d2, r2[0]["reason"]), (1, "lane_already_failed"))
                self.assertEqual(len(srv.bodies), calls_so_far)

                # Next route excludes cursor-cloud and picks the fallback writer lane.
                rc2, rr2 = self._route_impl("impl-1")
                self.assertEqual(rc2, 0, rr2)
                self.assertEqual(rr2[0]["decision"]["lane_id"], "local_orca_worker")
                self.assertIn(
                    {"cand": "cursor-cloud", "reason": "lane_excluded:cursor-cloud:dispatch_failed"},
                    rr2[0]["decision"]["excluded"],
                )
                # Also excluded in a later round (attempt 2).
                self.assertIn("cursor-cloud", workro_dispatch.failed_lanes(events, "impl-1", attempt=2, fence=2))

        # Exit 10 with any stdout stays unknown_submitted.
        self._reset_state_dir("acc_b_stdout")
        self._configure_cursor_env()
        self._prepare_cursor_routed_node()
        self._set_fake_ctrl(FAKE_EXIT="10", FAKE_STDOUT=" ", FAKE_STDERR="接口返回 HTTP 400 invalid_argument")
        dc_out, dr_out, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((dc_out, dr_out[0]["status"], dr_out[0]["slot_kept"]), (1, "unknown_submitted", True))

    # ------------------------------------------------------------------
    # Acceptance C: ambiguous / non-refusal cases stay unknown_submitted
    # and hold the seat; 429 is rate limit; pre-call capacity exit 3 stays.
    # ------------------------------------------------------------------
    def test_c_ambiguous_errors_stay_unknown_429_rate_limits_and_capacity_exit_3_stays(self) -> None:
        http_unknown_cases: Tuple[Tuple[str, int, Any, int], ...] = (
            ("http_500", 500, {"error": {"code": "internal_error"}}, 5),
            ("http_502_json", 502, {"error": {"code": "bad_gateway"}}, 5),
            ("http_400_plain_text", 400, "plain text error", 5),
            ("http_400_json_list", 400, [{"error": "list"}], 5),
            ("http_400_cut_json", 400, b'{"error":"cut', 5),
            ("http_400_top_id", 400, {"id": "ag_top_1", "error": "bad"}, 5),
            ("http_400_top_agentId", 400, {"agentId": "ag_top_2", "error": "bad"}, 5),
            ("http_400_nested_id", 400, {"error": {"details": [{"agentId": "ag_nested_1"}]}}, 5),
            ("http_400_text_bc_prefix", 400, {"error": "already started bc-inline123"}, 5),
            ("http_408_json", 408, {"error": {"code": "request_timeout"}}, 5),
            ("http_409_json", 409, {"error": {"code": "conflict"}}, 5),
            ("http_425_json", 425, {"error": {"code": "too_early"}}, 5),
        )
        reply: Dict[str, Any] = {"status": 500, "body": b"{}"}
        srv = self._start_server(lambda raw, idx: (reply["status"], {"Content-Type": "application/json"}, reply["body"]))
        script = self._make_real_cursor_dispatch_copy(srv.port, synth_key=_SYNTH_KEY, tag="acc_c_shared")
        self._configure_cursor_env(dispatch_script=str(script), base="main", wait_timeout_s=60, poll_s=1)

        for label, status_code, payload, exp_rc in http_unknown_cases:
            with self.subTest(case=label):
                reply["status"] = status_code
                reply["body"] = (
                    payload if isinstance(payload, bytes)
                    else (payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8"))
                )
                self._reset_state_dir(f"acc_c_{label}")
                self._prepare_cursor_routed_node()
                dc, dr, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((dc, dr[0]["status"], dr[0]["exit_code"], dr[0]["slot_kept"]), (1, "unknown_submitted", exp_rc, True), dr)
                events = workro_ledger.Ledger(self.state).read_events()
                self.assertEqual(workro_dispatch.count_inflight_dispatches(events, "cursor_cloud"), 1)
                self.assertTrue(any(ev["type"] == "unknown_submitted" for ev in events))

        # Raw TCP: closed connection (exit 9) and truncated Content-Length body (exit 5) both stay unknown_submitted.
        for label, raw_bytes, exp_rc in (
            ("closed_connection", b"", 9),
            ("truncated_content_length", b"HTTP/1.1 400 Bad Request\r\nContent-Length: 40\r\nConnection: close\r\n\r\n{\"error\":\"ok\"}", 5),
        ):
            with self.subTest(case=label):
                port, close_tcp = _start_raw_tcp_server(raw_bytes)
                try:
                    script_tcp = self._make_real_cursor_dispatch_copy(port, synth_key=_SYNTH_KEY, tag=f"acc_c_{label}")
                    self._configure_cursor_env(dispatch_script=str(script_tcp), base="main", wait_timeout_s=60, poll_s=1)
                    self._reset_state_dir(f"acc_c_{label}")
                    self._prepare_cursor_routed_node()
                    dc, dr, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                    self.assertEqual((dc, dr[0]["status"], dr[0]["exit_code"], dr[0]["slot_kept"]), (1, "unknown_submitted", exp_rc, True), dr)
                    self.assertEqual(workro_dispatch.count_inflight_dispatches(workro_ledger.Ledger(self.state).read_events(), "cursor_cloud"), 1)
                finally:
                    close_tcp()

        # 429 stays rate limit (exit 8, backpressure, retryable, seat free).
        reply["status"] = 429
        reply["body"] = b'{"error":{"code":"rate_limit_exceeded"}}'
        self._configure_cursor_env(dispatch_script=str(script), base="main", wait_timeout_s=60, poll_s=1)
        self._reset_state_dir("acc_c_429")
        self._prepare_cursor_routed_node()
        dc_429, dr_429, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((dc_429, dr_429[0]["status"], dr_429[0]["exit_code"], dr_429[0]["retryable"]), (1, "backpressure", 8, True))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(workro_ledger.Ledger(self.state).read_events(), "cursor_cloud"), 0)

        # Capacity precheck before the call exiting 3 stays exit 3 / unknown_submitted with zero HTTP calls.
        calls_before = len(srv.bodies)
        script_cap = self._make_real_cursor_dispatch_copy(srv.port, synth_key=_SYNTH_KEY, tag="acc_c_cap3")
        fleet_dir = script_cap.parent.parent / "fleet"
        fleet_dir.mkdir(parents=True, exist_ok=True)
        cap_sh = fleet_dir / "capacity.sh"
        cap_sh.write_text("#!/bin/sh\nprintf 'quota low\\n' >&2\nexit 3\n", encoding="utf-8")
        cap_sh.chmod(0o700)
        self._configure_cursor_env(dispatch_script=str(script_cap), base="main", wait_timeout_s=60, poll_s=1)
        self._reset_state_dir("acc_c_cap3")
        self._prepare_cursor_routed_node()
        dc_cap, dr_cap, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((dc_cap, dr_cap[0]["status"], dr_cap[0]["exit_code"]), (1, "unknown_submitted", 3), dr_cap)
        self.assertTrue(dr_cap[0]["reason"].startswith("cursor_cloud_quota"), dr_cap[0]["reason"])
        self.assertEqual(len(srv.bodies), calls_before)

    # ------------------------------------------------------------------
    # Acceptance E: arguments of first attempt, named environment, and
    # review (plus claude_cloud rework) stay identical to before.
    # ------------------------------------------------------------------
    def test_e_first_attempt_named_environment_review_and_claude_rework_unchanged(self) -> None:
        # 1. First attempt on cursor_cloud passes commit SHA in --base.
        self._prepare_cursor_routed_node()
        c1, r1, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((c1, r1[0]["status"]), (0, "submitted"), r1)
        att1_argv = tc._parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(att1_argv[att1_argv.index("--base") + 1], self.base_sha)
        self.assertNotIn("--environment", att1_argv)

        # 2. Launch with a named environment passes commit SHA (both first attempt and repeated round).
        self.tearDown()
        self.setUp()
        tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
        le_p = self.config_dir / "local-exec.json"
        le_doc = json.loads(le_p.read_text(encoding="utf-8"))
        le_doc["cursor_cloud"]["environments"] = {"cursor-cloud": "env-fixture"}
        le_p.write_text(json.dumps(le_doc), encoding="utf-8")
        dcode, drows, _ = self.invoke(
            "dispatch", "impl-1", "--spec-file", str(self.spec_file),
            "--base-sha", tip1, "--branch", "workro/impl-1-attempt-2",
        )
        self.assertEqual((dcode, drows[0]["status"]), (0, "submitted"), drows)
        env_argv = tc._parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(env_argv[env_argv.index("--base") + 1], tip1)
        self.assertEqual(env_argv[env_argv.index("--environment") + 1], "env-fixture")

        # 3. Review launch passes commit SHA in --base (never a branch name).
        self.tearDown()
        self.setUp()
        rev_ledger = workro_ledger.Ledger(str(self.root / "state_rev_e"))
        rev_calls: List[List[str]] = []
        rev_res = cursor_cloud.execute_cursor_cloud_review(
            self._make_record(node_id="rev-1", task_id="rev-1", node_type="review", owned_files=()),
            receipt_sha=self.base_sha,
            branch_to_review="workro/impl-1",
            placement="cursor_cloud",
            ledger=rev_ledger,
            handover={"node": "rev-1", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=lambda argv, **kw: (
                rev_calls.append(list(argv)),
                exec_local.CommandResult(0, f"agent=bc_rev_1 branch=workro/{argv[argv.index('--task') + 1]} url=https://cursor.example/r1\n"),
            )[1],
            nonce_fn=lambda: "a" * 24,
            now=1700000000.0,
        )
        self.assertEqual((rev_res.status, rev_res.submitted), ("submitted", True), rev_res)
        self.assertEqual(rev_calls[0][rev_calls[0].index("--base") + 1], self.base_sha)

        # 4. claude_cloud rework still puts commit SHA in spec base.
        le_p = self.config_dir / "local-exec.json"
        le_doc = json.loads(le_p.read_text(encoding="utf-8"))
        le_doc["claude_cloud"] = {"dispatch_script": str(self.fake_script), "base": "main", "wait_timeout_s": 60, "poll_s": 1}
        le_p.write_text(json.dumps(le_doc), encoding="utf-8")
        cl_tip = self._make_clone_and_push("workro/cl-1", files={"src/app.py": "print('cl1')\n"}, tag="cl1")
        cl_ledger = workro_ledger.Ledger(str(self.root / "state_cl_rw"))
        cl_ledger.append_many([
            {"type": "receipt", "node": "cl-1", "attempt": 1, "fence": 1, "status": "completed", "commit": cl_tip, "branch": "workro/cl-1"},
            {"type": "reject", "node": "cl-1", "attempt": 1, "fence": 1, "reason": "review_rework", "commit": cl_tip},
        ])
        cl_specs: List[Dict[str, Any]] = []

        def capture_claude(argv, **kw):
            spec_p = Path(argv[argv.index("--spec-file") + 1])
            doc = json.loads(spec_p.read_text(encoding="utf-8"))
            cl_specs.append(doc)
            return exec_local.CommandResult(0, json.dumps({"dispatch_id": "cl_rw_1", "branch": doc["branch_out"]}) + "\n")

        with patch.object(cursor_cloud, "_claude_plane_refusal", return_value=None):
            cl_res = cursor_cloud.execute_cursor_cloud(
                self._make_record(
                    node_id="cl-1", task_id="cl-1", attempt_id=2, fence=2, lane="claude-cloud",
                    agent="claude", model="sonnet", family="anthropic", base_sha=cl_tip, branch="workro/cl-1-attempt-2",
                ),
                placement="claude_cloud", ledger=cl_ledger,
                handover={"node": "cl-1", "data_level": "normal"},
                config_dir=self.config_dir, runner=capture_claude, now=1700000100.0,
            )
        self.assertEqual((cl_res.status, cl_res.submitted), ("submitted", True), cl_res)
        self.assertEqual(cl_specs[0]["base"], cl_tip)

    def test_writer_binding_skips_before_submit_receipt_but_rejects_real_family_conflict(self) -> None:
        from workro import cli as workro_cli

        base_events = [
            {"type": "claim", "node": "w-1", "attempt": 2, "fence": 3, "status": "claimed"},
            {"type": "route", "node": "w-1", "attempt": 2, "fence": 3, "lane": "cursor-cloud", "placement": "cursor_cloud", "agent": "cursor", "model": "composer-2.5", "effort": "high", "account": "acct-c1", "family": "cursor"},
            {"type": "receipt", "node": "w-1", "attempt": 2, "fence": 3, "lane": "cursor-cloud", "placement": "cursor_cloud", "family": "cursor", "state": "before_submit_point", "status": "submit_not_started", "reason": "before_submit_point:cursor_cloud_refused: HTTP 400 invalid_argument", "exit_code": 10},
            {"type": "route", "node": "w-1", "attempt": 2, "fence": 3, "lane": "agy-cloud-codex", "placement": "agy_cloud", "agent": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai"},
            {"type": "submit", "node": "w-1", "attempt": 2, "fence": 3, "lane": "agy-cloud-codex", "placement": "agy_cloud", "agent": "codex", "model": "gpt-6.2-astra", "family": "openai", "state": "submitted", "status": "submitted", "sample_ref": "term_ok_2"},
            {"type": "receipt", "node": "w-1", "attempt": 2, "fence": 3, "lane": "agy-cloud-codex", "placement": "agy_cloud", "family": "openai", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "term_ok_2"},
        ]
        self.assertFalse(workro_cli._writer_binding_mismatched(base_events, "w-1", "openai"))

        # A real submit or completed receipt of another family at the same attempt and fence is still a mismatch.
        with_other_submit = [
            *base_events[:2],
            {"type": "submit", "node": "w-1", "attempt": 2, "fence": 3, "lane": "cursor-cloud", "placement": "cursor_cloud", "agent": "cursor", "model": "composer-2.5", "family": "cursor", "state": "submitted", "status": "submitted", "sample_ref": "bc-other"},
            *base_events[3:],
        ]
        self.assertTrue(workro_cli._writer_binding_mismatched(with_other_submit, "w-1", "openai"))

        with_other_completed = [
            *base_events,
            {"type": "receipt", "node": "w-1", "attempt": 2, "fence": 3, "lane": "cursor-cloud", "placement": "cursor_cloud", "family": "cursor", "state": "completed", "status": "completed", "exit_code": 0, "sample_ref": "bc-other"},
        ]
        self.assertTrue(workro_cli._writer_binding_mismatched(with_other_completed, "w-1", "openai"))


for _name in dir(tc.CursorCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(CursorRefusalTests, _name, None)


class CursorDriverRefusalFallbackTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    """Acceptance D: driver routes a 400-refused Cursor rework to another lane and reaches PR."""

    def _make_cursor_dispatch_copy(self, port: int, bare_remote: Path) -> Tuple[Path, Path, Path, Path]:
        repo_root = Path(__file__).resolve().parents[1]
        vendor_root = repo_root / "vendor" / "legacy"
        layout = self.tmp / "cursor_vendor_layout"
        cloud = layout / "scripts" / "cloud"
        lib = layout / "scripts" / "lib"
        legion = layout / "scripts" / "legion"
        for d in (cloud, lib, legion):
            d.mkdir(parents=True, exist_ok=True)
        key_file = layout / "cursor-api-key"
        key_file.write_text(_SYNTH_KEY + "\n", encoding="utf-8")
        key_file.chmod(0o600)
        policy_file = layout / "policy.json"
        lane_file = layout / "lane.md"
        policy_file.write_text(json.dumps({REPO_KEY: {"local_only": False}}) + "\n", encoding="utf-8")
        lane_file.write_text(f"|{REPO_KEY}|\n", encoding="utf-8")
        fake_git = layout / "fake-git.sh"
        fake_git.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = ls-remote ]; then exec git ls-remote --symref -- {shlex.quote(bare_remote.as_uri())}; fi\n'
            "exit 1\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o700)
        refs_dir = layout / "refs"
        refs_dir.mkdir(parents=True, exist_ok=True)
        text = (vendor_root / "scripts" / "cloud" / "cursor-dispatch.sh").read_text(encoding="utf-8")
        for old, new in (
            ('C_API_BASE="https://api.cursor.com"', f'C_API_BASE="http://127.0.0.1:{port}"'),
            ('C_API_SCHEME="https"', 'C_API_SCHEME="http"'),
            ('C_API_HOST="api.cursor.com"', 'C_API_HOST="127.0.0.1"'),
            ('C_GIT="git"', f'C_GIT="{fake_git}"'),
            ('REFS_DIR=".claude-state/cloud"', f'REFS_DIR="{refs_dir}"'),
        ):
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        script = cloud / "cursor-dispatch.sh"
        script.write_text(text, encoding="utf-8")
        script.chmod(0o700)
        shutil.copyfile(vendor_root / "scripts" / "cloud" / "prompt-tail.md", cloud / "prompt-tail.md")
        shutil.copyfile(vendor_root / "scripts" / "lib" / "egress-gate.sh", lib / "egress-gate.sh")
        shutil.copyfile(vendor_root / "scripts" / "legion" / "policy.sh", legion / "policy.sh")
        return script, key_file, policy_file, lane_file

    def _patch_throwaway_workro_virtual_sleep(self) -> None:
        """Replace real sleeps inside the throwaway bin/workro copy with a virtual monotonic clock."""
        workro_bin = self.tmp / "bin" / "workro"
        text = workro_bin.read_text(encoding="utf-8")
        needle = 'runpy.run_module("workro", run_name="__main__", alter_sys=True)'
        self.assertIn(needle, text)
        # Keep real sleep and monotonic time for child waits before virtualizing Workro's clock.
        patch_code = (
            "import subprocess, threading, time as _t, types; "
            "subprocess.time = types.SimpleNamespace(sleep=_t.sleep, monotonic=_t.monotonic); "
            "_v = [0.0]; _t.monotonic = lambda: _v[0]; "
            "_t.sleep = lambda dt: _v.__setitem__(0, _v[0] + max(0.0, float(dt))); "
        )
        workro_bin.write_text(text.replace(needle, patch_code + needle, 1), encoding="utf-8")

    def test_d_driver_recovers_from_400_refused_rework_on_other_lane_and_opens_pr(self) -> None:
        self._assert_driver_recovers_from_refused_rework()

    def test_d_driver_recovers_with_lingering_ls_remote(self) -> None:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        _write_exec(
            self.stub_bin / "git",
            f'#!/bin/sh\n{shlex.quote(real_git)} "$@"\nstatus=$?\n'
            'for arg do\n  if [ "$arg" = ls-remote ]; then exec 1>&- 2>&-; sleep 0.3; break; fi\ndone\n'
            'exit "$status"\n',
        )
        self._assert_driver_recovers_from_refused_rework()

    def test_d_driver_goes_on_with_the_next_lane_after_the_egress_gate_refuses(self) -> None:
        self._assert_driver_recovers_from_refused_rework(gate_refuses=True)

    def _assert_driver_recovers_from_refused_rework(self, *, gate_refuses: bool = False) -> None:
        wrapper = self.tmp / "agy-standin.sh"
        # Seed main + attempt 1 commit on workro/r-impl with Cursor-Task done marker.
        self._setup_real_stack(branch="workro/r-impl", dispatch_script=wrapper)
        bare = self.tmp / "remote.git"
        env_git = {"PATH": os.environ["PATH"], "HOME": str(self.home_dir),
                   "GIT_AUTHOR_NAME": "workro-test", "GIT_AUTHOR_EMAIL": "workro-test.invalid",
                   "GIT_COMMITTER_NAME": "workro-test", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}
        subprocess.run(["git", "-C", str(self.repo_dir), "push", "-q", bare.as_uri(), "HEAD:refs/heads/main"], env=env_git, check=True)
        subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env_git, check=True)
        work1 = self.tmp / "cursor-att1-commit"
        subprocess.run(["git", "clone", "-q", bare.as_uri(), str(work1)], env=env_git, check=True)
        subprocess.run(["git", "-C", str(work1), "checkout", "-q", "-b", "workro/r-impl", self.base_sha], env=env_git, check=True)
        (work1 / "note.txt").write_text("attempt 1 by cursor\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work1), "add", "note.txt"], env=env_git, check=True)
        subprocess.run(["git", "-C", str(work1), "commit", "-qm", "attempt 1\n\nCursor-Task: r-impl done"], env=env_git, check=True)
        tip1 = subprocess.check_output(["git", "-C", str(work1), "rev-parse", "HEAD"], env=env_git, text=True).strip()
        subprocess.run(["git", "-C", str(work1), "push", "-q", "-f", bare.as_uri(), f"{tip1}:refs/heads/workro/r-impl"], env=env_git, check=True)
        tip2 = self._push_child(tip1, "workro/r-impl-attempt-2")
        # Remove workro/r-impl before attempt 1 dispatch so cursor_cloud does not see it as pre_head;
        # the loopback server publishes tip1 when attempt 1's create call arrives, then refuses attempt 2 with 400.
        subprocess.run(["git", "-C", str(bare), "update-ref", "-d", "refs/heads/workro/r-impl"], env=env_git, check=True)

        def _respond(raw: bytes, idx: int) -> Tuple[int, Dict[str, str], bytes]:
            if idx == 0:
                subprocess.run(
                    ["git", "-C", str(work1), "push", "-q", "-f", bare.as_uri(), f"{tip1}:refs/heads/workro/r-impl"],
                    env=env_git, check=True,
                )
                srv.finished_agent_id = "bc-d1"
                if gate_refuses:
                    policy_file.write_text(json.dumps({REPO_KEY: {"local_only": True}}) + "\n", encoding="utf-8")
                return 200, {"Content-Type": "application/json"}, json.dumps(
                    {"id": "bc-d1", "target": {"url": "https://cursor.example/agents/bc-d1"}}
                ).encode("utf-8")
            return 400, {"Content-Type": "application/json"}, json.dumps(
                {"error": "[invalid_argument] Error"}
            ).encode("utf-8")

        srv = _LoopbackServer(_respond)
        self.addCleanup(srv.close)
        cursor_script, key_file, policy_file, lane_file = self._make_cursor_dispatch_copy(srv.port, bare)

        # Configure cursor-cloud (priority 0) ahead of agy-cloud-codex (priority 1).
        routing_p = self.cfg_dir / "routing.json"
        routing = json.loads(routing_p.read_text(encoding="utf-8"))
        for r in routing["ratings"]:
            if r["id"] == "impl-codex":
                r["priority"] = 1
        routing["ratings"].append({
            "id": "impl-cursor", "source": "owner line", "task_type": "implement",
            "agent": "cursor", "family": "cursor", "group": "cursor",
            "model": "composer-2.5", "effort": "high", "priority": 0,
        })
        routing["groups"]["cursor"] = ["cursor"]
        routing["group_members"]["cursor"] = ["acct-c1"]
        routing_p.write_text(json.dumps(routing), encoding="utf-8")

        lanes_p = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_p.read_text(encoding="utf-8"))
        for lane in lanes["lanes"]:
            if lane["id"] == "agy-cloud-codex":
                lane["priority"] = 1
        lanes["lanes"].append({
            "id": "cursor-cloud", "agent": "cursor", "account_lane": "cursor",
            "placement": "cursor_cloud", "priority": 0, "key": "direct", "status": "live",
            "entry": "scripts/cloud/cursor-dispatch.sh",
            "submit_point": "cursor_cloud_dispatch_invoked",
            "reject_codes": [8, 10, 64, 65, 66],
            "probe": "fixture probe", "source": "plan §7",
        })
        lanes_p.write_text(json.dumps(lanes), encoding="utf-8")

        le_p = self.cfg_dir / "local-exec.json"
        le_doc = json.loads(le_p.read_text(encoding="utf-8"))
        le_doc["cursor_cloud"] = {
            "dispatch_script": str(cursor_script),
            "base": "main",
            "wait_timeout_s": 60,
            "poll_s": 5,
            "key_file": str(key_file),
            "repo_policy": str(policy_file),
            "cloud_lane_file": str(lane_file),
        }
        le_p.write_text(json.dumps(le_doc), encoding="utf-8")

        with self.cap_script.open("a", encoding="utf-8") as cap_fh:
            cap_fh.write("printf 'cursor   acct-c1   Cursor Models 90%%                            可用     -                 实测/cursor\\n'\n")

        _write_exec(
            wrapper,
            f"#!/bin/sh\nexport FAKE_WAIT_COMMIT={tip2}\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n",
        )
        orca_cfg = json.loads(self.orca_state.read_text(encoding="utf-8"))
        self.orca_state.write_text(json.dumps(dict(orca_cfg, decisions=["reject:", "approve"])), encoding="utf-8")
        self._patch_throwaway_workro_virtual_sleep()

        sleep_log = self.tmp / "driver-sleeps.jsonl"
        proc = subprocess.run(
            [
                sys.executable, "-B", "-c", _VIRTUAL_CLOCK_WRAPPER, str(self.driver), str(sleep_log),
                "--task-file", str(self.task_file), "--repo", REPO_KEY, "--allowed-file", "note.txt",
                "--verify", "true", "--data-level", "normal", "--title", "feat: cursor refusal fallback",
                "--est-lines", "50", "--state-dir", str(self.state_dir), "--run-id", "r",
                "--poll-interval", "0.01", "--timeout", "60",
            ],
            env=self._e2e_env(), capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"https://github.com/{REPO_KEY}/pull/99", proc.stdout)

        # Loopback server got attempt 1 (base_sha) and attempt 2 (prior branch workro/r-impl), refused attempt 2.
        # The egress gate refuses attempt 2 before the script sends a request.
        self.assertEqual(len(srv.bodies), 1 if gate_refuses else 2)
        req1 = json.loads(srv.bodies[0].decode("utf-8"))
        self.assertEqual(req1["source"]["ref"], self.base_sha)
        if not gate_refuses:
            req2 = json.loads(srv.bodies[1].decode("utf-8"))
            self.assertEqual(req2["source"]["ref"], "workro/r-impl")

        events = workro_ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in events))
        df = [ev for ev in events if ev.get("type") == "dispatch_failed" and ev.get("node") == "r-impl"]
        self.assertEqual(len(df), 1)
        if gate_refuses:
            self.assertEqual((df[0]["lane"], df[0]["attempt"], df[0]["status"], df[0]["exit_code"]),
                             ("cursor-cloud", 2, "pre_submit_failure", 66))
            self.assertTrue(df[0]["reason"].startswith("cursor_cloud_egress_gate"), df[0]["reason"])
        else:
            self.assertEqual((df[0]["lane"], df[0]["attempt"], df[0]["status"], df[0]["reason"]),
                             ("cursor-cloud", 2, "pre_submit_failure", "cursor_cloud_refused: HTTP 400 invalid_argument"))
        submits = [ev for ev in events if ev.get("type") == "submit" and ev.get("node") == "r-impl"]
        self.assertEqual([(s["attempt"], s["lane"]) for s in submits], [(1, "cursor-cloud"), (2, "agy-cloud-codex")])
        self.assertTrue(any(ev.get("type") == "pr_opened" and ev.get("node") == "r-impl" for ev in events))


if __name__ == "__main__":
    unittest.main()
