"""Scenario-table unit tests for workro.remote_adapter (P7 migration, synthetic only).

Maps dispatch/watch behaviours from the migration scenario table: three-way submit
mapping, no redispatch after acceptance, idempotent handle registration, and watch
timeout reconcile. Does not duplicate coverage already in tests/test_remote_adapter.py.
"""

from __future__ import annotations

from pathlib import Path
import unittest

from tests import config_test_dir
from tests.test_remote_adapter import _write_script, _write_spec
from workro import remote_adapter as ra


class ScenarioSubmitResultMapping(unittest.TestCase):
    """Definite failure vs unknown vs accepted distinctions on the submit boundary."""

    def test_scenario_silent_failed_exit_is_unknown_not_definite_failure(self) -> None:
        """Failed-class exit without an explicit not-submitted signal stays unknown (no retry slot)."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            for code in sorted(ra.DEFAULT_FAILED_RCS):
                with self.subTest(exit_code=code):
                    calls = root / f"silent-{code}.log"
                    entry = _write_script(
                        root,
                        f"cnt-{code}",
                        f'echo 1 >> "{calls}"\n:; exit "$2"',
                    )
                    tid = f"task-silent-{code}"
                    r1 = ra.submit(entry, spec, hdir, args=[str(code)], task_id=tid)
                    self.assertEqual(r1.state, "unknown")
                    self.assertIsNone(r1.handle)
                    self.assertFalse(r1.can_redispatch)
                    self.assertEqual(r1.reason, "contradictory_output")
                    r2 = ra.submit(entry, spec, hdir, args=["0"], task_id=tid)
                    self.assertEqual(r2.state, "unknown")
                    self.assertFalse(r2.invoked)
                    self.assertEqual(r2.reason, "prior_unknown")
                    self.assertEqual(len(calls.read_text(encoding="utf-8").splitlines()), 1)

    def test_scenario_quota_style_kv_rejection_is_definite_failure(self) -> None:
        """KV status=not_submitted on a failed-class exit is a definite failure (safe retry)."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            emit = _write_script(root, "emit-kv-fail", 'printf "%s" "$2"; exit "$3"')
            res = ra.submit(emit, spec, hdir, args=["status=not_submitted\n", "3"], task_id="task-kv-ns")
            self.assertEqual(res.state, "failed")
            self.assertTrue(res.can_redispatch)
            self.assertFalse(res.registered)
            self.assertEqual(ra.list_handles(hdir), [])

    def test_scenario_handle_field_aliases_accept_on_rc0(self) -> None:
        """Alternate structured handle keys are accepted when they agree."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            emit = _write_script(root, "emit-json", 'printf "%s" "$2"')
            aliases = (
                '{"dispatch_id":"rem-alias-d1"}\n',
                '{"agent_id":"rem-alias-a1","status":"accepted"}\n',
                '{"terminal_handle":"rem-alias-t1"}\n',
            )
            for payload in aliases:
                with self.subTest(payload=payload[:24]):
                    res = ra.submit(emit, spec, hdir, args=[payload])
                    self.assertEqual(res.state, "accepted")
                    self.assertIsNotNone(res.handle)
                    self.assertTrue(res.handle.startswith("rem-alias-"))
                    self.assertFalse(res.can_redispatch)

    def test_scenario_rc0_explicit_submitted_true_with_handle_accepted(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            emit = _write_script(root, "emit-ok", 'printf "%s" "$2"')
            res = ra.submit(
                emit,
                spec,
                hdir,
                args=['{"handle":"rem-explicit-1","submitted":true}\n'],
            )
            self.assertEqual(res.state, "accepted")
            self.assertEqual(res.handle, "rem-explicit-1")

    def test_scenario_emitted_handle_on_failed_class_exit_is_unknown_with_registration(self) -> None:
        """Emitting a handle on a failed-class exit is unknown (never redispatch) but retains the handle."""
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            log = root / "calls.log"
            entry = _write_script(
                root,
                "emit-handle-fail",
                f'echo 1 >> "{log}"\n'
                'printf \'{"submitted":false,"handle":"rem-orph-1"}\\n\'; exit 3',
            )
            r1 = ra.submit(entry, spec, hdir, task_id="task-orph")
            self.assertEqual(r1.state, "unknown")
            self.assertEqual(r1.handle, "rem-orph-1")
            self.assertEqual(r1.reason, "post_submit_error")
            self.assertFalse(r1.can_redispatch)
            self.assertTrue(r1.registered)
            self.assertEqual([r["handle"] for r in ra.list_handles(hdir)], ["rem-orph-1"])
            r2 = ra.submit(entry, spec, hdir, task_id="task-orph")
            self.assertFalse(r2.invoked)
            self.assertEqual(r2.reason, "prior_unknown")
            self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)


class ScenarioNoRedispatchAfterAccepted(unittest.TestCase):
    """Once submit is accepted, later local/watch failures must not re-invoke dispatch."""

    def test_scenario_accepted_then_human_hold_watch_still_refuses_dispatch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            disp_log = root / "disp.log"
            dispatch = _write_script(
                root,
                "dispatch-once",
                f'echo 1 >> "{disp_log}"\nprintf \'{{"handle":"rem-hold-1"}}\\n\'',
            )
            watch_ask = _write_script(root, "watch-ask", "exit 20")
            sub = ra.submit(dispatch, spec, hdir, task_id="task-hold")
            self.assertEqual(sub.state, "accepted")
            w = ra.watch(watch_ask, sub.handle, hdir)
            self.assertEqual(w.state, "needs_human")
            self.assertEqual(w.reason, "rc_20")
            self.assertFalse(w.can_redispatch)
            again = ra.submit(dispatch, spec, hdir, task_id="task-hold")
            self.assertEqual(again.state, "accepted")
            self.assertFalse(again.invoked)
            self.assertEqual(len(disp_log.read_text(encoding="utf-8").splitlines()), 1)


class ScenarioIdempotentHandleRegistration(unittest.TestCase):
    """Handle records are idempotent after acceptance or conservative unknown registration."""

    def test_scenario_register_skips_duplicate_after_accepted_submit(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            entry = _write_script(root, "stable", 'printf "handle=rem-dup-reg\\n"')
            first = ra.submit(entry, spec, hdir, task_id="task-dup-reg")
            self.assertEqual(first.state, "accepted")
            self.assertTrue(first.registered)
            self.assertFalse(ra.register_handle(hdir, first.handle))
            self.assertEqual(len(ra.list_handles(hdir)), 1)

    def test_scenario_register_skips_duplicate_after_unknown_handle_submit(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            entry = _write_script(
                root,
                "contradict",
                'printf \'{"submitted":false,"handle":"rem-unk-reg"}\\n\'; exit 4',
            )
            res = ra.submit(entry, spec, hdir, task_id="task-unk-reg")
            self.assertEqual(res.state, "unknown")
            self.assertEqual(res.handle, "rem-unk-reg")
            self.assertTrue(res.registered)
            self.assertFalse(ra.register_handle(hdir, "rem-unk-reg"))
            self.assertEqual(len(ra.list_handles(hdir)), 1)


class ScenarioWatchTimeoutReconcile(unittest.TestCase):
    """Watch maps hard timeout and human-hold codes; never implies redispatch."""

    def test_scenario_timeout_reconcile_rc124_and_adapter_timeout_flag(self) -> None:
        for rc, timed_out, expected_reason in (
            (124, False, "timeout"),
            (None, True, "timeout"),
        ):
            with self.subTest(rc=rc, timed_out=timed_out):
                res = ra.map_watch_result("rem-w-1", rc, timed_out=timed_out)
                self.assertEqual(res.state, "needs_human")
                self.assertEqual(res.reason, expected_reason)
                self.assertFalse(res.can_redispatch)

    def test_scenario_human_hold_rc_distinguished_from_timeout_reconcile(self) -> None:
        holds = ((11, "rc_11"), (20, "rc_20"), (21, "rc_21"), (22, "rc_22"))
        for rc, reason in holds:
            with self.subTest(hold_rc=rc):
                res = ra.map_watch_result("rem-w-2", rc)
                self.assertEqual(res.state, "needs_human")
                self.assertEqual(res.reason, reason)
                self.assertFalse(res.can_redispatch)
        running = ra.map_watch_result("rem-w-2", 75)
        self.assertEqual(running.state, "still_running")
        self.assertNotEqual(running.reason, "timeout")

    def test_scenario_watch_timeout_updates_handle_watch_state_without_redispatch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            hdir = root / "handles"
            hdir.mkdir()
            ra.register_handle(hdir, "rem-watch-ttl")
            w_entry = _write_script(root, "w-ttl", "exit 124")
            res = ra.watch(w_entry, "rem-watch-ttl", hdir)
            self.assertEqual(res.state, "needs_human")
            self.assertEqual(res.reason, "timeout")
            rec = ra.list_handles(hdir)[0]
            self.assertEqual(rec["state"], "accepted")
            self.assertEqual(rec["watch_state"], "needs_human")


class ScenarioOversizedTimeoutRejectedBeforeDispatch(unittest.TestCase):
    """Out-of-range timeouts fail cleanly before any external entry or handle state is touched."""

    def test_scenario_oversized_timeout_leaves_no_dispatch_or_task_state(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            log = root / "ran.log"
            hdir = root / "handles"
            hdir.mkdir()
            ra.register_handle(hdir, "rem-big-ttl")
            spec = _write_spec(root)
            entry = _write_script(root, "dispatch", f'echo ran >> "{log}"\nprintf "handle=rem-big\\n"')
            for value in (10**400, 1e300, ra.MAX_TIMEOUT_S + 1):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, task_id="task-big", timeout=value)
                    with self.assertRaises(ValueError):
                        ra.watch(entry, "rem-big-ttl", hdir, timeout=value)
            self.assertFalse(log.exists())
            recs = ra.list_handles(hdir)
            self.assertEqual(recs, [{"handle": "rem-big-ttl", "state": "accepted"}])
            ok = ra.submit(entry, spec, hdir, task_id="task-big", timeout=ra.MAX_TIMEOUT_S)
            self.assertEqual((ok.state, ok.handle), ("accepted", "rem-big"))


if __name__ == "__main__":
    unittest.main()