from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

from workro.entry_handoff import run

_SID, _TOK = "ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN"
_RESUME = "workro run resume --run-dir /tmp/synthetic-run"
_PROMPT = (
    "Run the following command, wait until it ends, and report its last lines. "
    "Because the caller may still hold the run lock, if the command ends with run_busy, "
    "wait 15 seconds and run it again, at most 8 times.\n\n" + _RESUME
)
_CHECKOUT = "/tmp/synthetic checkout"
_ARGV = ["orca", "agent", "launch", "--environment", "local", "--worktree", f"path:{_CHECKOUT}",
         "--agent", "sample-agent", "--prompt", _PROMPT]
_SUCCESS = {
    "ok": True,
    "result": {
        "operationId": "op-1",
        "outcome": {
            "kind": "synthetic-kind",
            "sessionId": "session-1",
            "handle": "synthetic-handle",
            "tabId": "synthetic-tab",
        },
    },
}
_REFUSAL_SELECTOR = {
    "id": "req-1",
    "ok": False,
    "error": {
        "code": "selector_not_found",
        "data": {
            "selector": "path:/missing",
            "validSelectorForms": ["path:<path>"],
            "suggestions": [],
            "nextSteps": [],
        },
    },
}
_REFUSAL_INVALID = {"id": "req-2", "ok": False, "error": {"code": "invalid_argument"}, "_meta": {"runtimeId": None}}


class EntryHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name)
        self.record = self.run_dir / "handoff.json"
        self.journal = {"checkout": _CHECKOUT, "phase": "handoff"}
        self.deps = SimpleNamespace(env={}, agent="sample-agent", resume_command=Mock(return_value=_RESUME),
                                    run=Mock(return_value=CompletedProcess([], 0, json.dumps(_SUCCESS), "")))

    def handoff(self) -> dict:
        return run(self.run_dir, self.journal, deps=self.deps)

    def test_env_present_no_launch_no_write(self) -> None:
        self.deps.env = {_SID: "synthetic-session", _TOK: "synthetic-token"}
        self.assertEqual(self.handoff()["status"], "done")
        self.deps.run.assert_not_called()
        self.assertEqual(list(self.run_dir.iterdir()), [])

    def test_partial_env_launches_with_exact_prompt_and_no_disclosure(self) -> None:
        value = "synthetic-only-session-value-xy9"
        self.deps.env = {_SID: value}
        out = self.handoff()
        self.deps.run.assert_called_once_with(_ARGV + ["--json"])
        self.deps.resume_command.assert_called_once_with(self.journal)
        self.assertNotIn(value, self.record.read_text() + json.dumps(out))

    def test_intent_before_launch_and_receipt_after_launch(self) -> None:
        def launch(argv):
            self.assertEqual(json.loads(self.record.read_text()), {"intent": True})
            return CompletedProcess(argv, 0, json.dumps(_SUCCESS), "")

        self.deps.run.side_effect = launch
        updates = {"status": "waiting", "reason": "handed_off:session-1", "next_command": _RESUME}
        expected = {"phase": "handoff", **updates, "updates": updates}
        self.assertEqual(self.handoff(), expected)
        self.assertEqual(json.loads(self.record.read_text()),
                         {"intent": True, "operation_id": "op-1", "session_id": "session-1"})
        self.assertEqual(self.handoff(), expected)
        self.deps.run.assert_called_once_with(_ARGV + ["--json"])

    def test_explicit_no_effects_clears_intent_for_fresh_launch(self) -> None:
        error = {"code": "seat_full", "data": {"effectsApplied": False}}
        self.deps.run.side_effect = [(1, json.dumps({"ok": False, "error": error}), ""),
                                     (0, json.dumps(_SUCCESS), "")]
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "seat_full"))
        self.assertFalse(self.record.exists())
        self.assertEqual(self.handoff()["status"], "waiting")
        self.deps.run.assert_called_with(_ARGV + ["--json"])

    def test_unknown_effects_without_id_blocks_second_launch(self) -> None:
        error = {"ok": False, "error": {"code": "gateway_timeout"}}
        self.deps.run.return_value = (1, json.dumps(error), "")
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "gateway_timeout"))
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "handoff_start_unknown"))
        self.deps.run.assert_called_once_with(_ARGV + ["--json"])

    def test_damaged_receipt_blocks_fresh_launch(self) -> None:
        self.record.write_text('{"intent":')
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "handoff_start_unknown"))
        self.deps.run.assert_not_called()

    def test_lost_reply_reuses_operation_id(self) -> None:
        for flags in ({}, {"data": {"effectsApplied": True}}):
            with self.subTest(flags=flags):
                self.record.unlink(missing_ok=True)
                self.deps.run.reset_mock()
                error = {"code": "operation_conflict", "operationId": "op-409", **flags}
                self.deps.run.side_effect = [(1, "", json.dumps({"ok": False, "error": error})),
                                             (0, json.dumps(_SUCCESS), "")]
                self.assertEqual(self.handoff()["reason"], "operation_conflict")
                self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-409"})
                self.assertEqual(self.handoff()["status"], "waiting")
                self.assertEqual([call.args[0] for call in self.deps.run.call_args_list],
                                 [_ARGV + ["--json"], _ARGV + ["--retry-launch", "op-409", "--json"]])

    def test_retry_preflight_refusal_keeps_recorded_operation_id(self) -> None:
        first = {"ok": False, "error": {"code": "operation_conflict", "operationId": "op-409",
                                        "data": {"effectsApplied": True}}}
        retry_refusal = {"ok": False, "error": {"code": "seat_full", "data": {"effectsApplied": False}}}
        retry_other_id = {"ok": False, "error": {"code": "gateway_timeout", "operationId": "op-999"}}
        self.deps.run.side_effect = [
            (1, "", json.dumps(first)),
            (1, json.dumps(retry_refusal), ""),
            (1, "", json.dumps(retry_other_id)),
            (0, json.dumps(_SUCCESS), ""),
        ]
        self.assertEqual(self.handoff()["reason"], "operation_conflict")
        self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-409"})
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "seat_full"))
        self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-409"})
        self.assertEqual(self.handoff()["reason"], "gateway_timeout")
        self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-409"})
        self.assertEqual(self.handoff()["status"], "waiting")
        retry_argv = _ARGV + ["--retry-launch", "op-409", "--json"]
        self.assertEqual([call.args[0] for call in self.deps.run.call_args_list],
                         [_ARGV + ["--json"], retry_argv, retry_argv, retry_argv])

    def test_a_real_refusal_clears_intent_and_next_launch_is_fresh(self) -> None:
        for body, code in ((_REFUSAL_SELECTOR, "selector_not_found"), (_REFUSAL_INVALID, "invalid_argument")):
            with self.subTest(code=code):
                self.record.unlink(missing_ok=True)
                self.deps.run.reset_mock()
                self.deps.run.side_effect = [(1, json.dumps(body), ""), (0, json.dumps(_SUCCESS), "")]
                out = self.handoff()
                self.assertEqual((out["status"], out["reason"]), ("refused", code))
                self.assertFalse(self.record.exists())
                self.assertEqual(self.handoff()["status"], "waiting")
                self.deps.run.assert_called_with(_ARGV + ["--json"])

    def test_b_blocked_variants_keep_record_and_block_fresh_launch(self) -> None:
        base_sel = dict(_REFUSAL_SELECTOR)
        base_inv = dict(_REFUSAL_INVALID)
        # name, run return, first reason, captured operation id if any
        cases: list[tuple[str, tuple, str, str | None]] = [
            ("rc0", (0, json.dumps(base_sel), ""), "selector_not_found", None),
            ("rc2", (2, json.dumps(base_sel), ""), "selector_not_found", None),
            ("ok_true", (1, json.dumps({**base_sel, "ok": True}), ""), "handoff_launch_failed", None),
            ("ok_missing", (1, json.dumps({k: v for k, v in base_sel.items() if k != "ok"}), ""), "handoff_launch_failed", None),
            ("error_string", (1, json.dumps({**base_sel, "error": "selector_not_found"}), ""), "selector_not_found", None),
            (
                "code_case",
                (1, json.dumps({**base_sel, "error": {**base_sel["error"], "code": "Selector_Not_Found"}}), ""),
                "Selector_Not_Found",
                None,
            ),
            (
                "code_extra",
                (1, json.dumps({**base_sel, "error": {**base_sel["error"], "code": "selector_not_found_extra"}}), ""),
                "selector_not_found_extra",
                None,
            ),
            ("not_json", (1, "not-json", ""), "handoff_launch_failed", None),
            ("two_json", (1, json.dumps(base_sel) + json.dumps(base_inv), ""), "handoff_launch_failed", None),
            ("top_operation_id", (1, json.dumps({**base_sel, "operationId": "op-top"}), ""), "selector_not_found", "op-top"),
            (
                "err_operation_id",
                (1, json.dumps({**base_sel, "error": {**base_sel["error"], "operationId": "op-err"}}), ""),
                "selector_not_found",
                "op-err",
            ),
            (
                "data_session_id",
                (
                    1,
                    json.dumps(
                        {
                            **base_sel,
                            "error": {
                                **base_sel["error"],
                                "data": {**base_sel["error"]["data"], "sessionId": "sid-deep"},
                            },
                        }
                    ),
                    "",
                ),
                "selector_not_found",
                None,
            ),
            ("result_null", (1, json.dumps({**base_inv, "result": None}), ""), "invalid_argument", None),
        ]
        for label, fx in (("null", None), ("one", 1), ("str", "x"), ("true", True)):
            cases.append((f"effects_{label}", (1, json.dumps({**base_sel, "effectsApplied": fx}), ""), "selector_not_found", None))
        cases.append(
            (
                "stderr_refusal_stdout_op",
                (1, json.dumps({"ok": True, "result": {"operationId": "op-stderr"}}), json.dumps(base_sel)),
                "handoff_launch_failed",
                "op-stderr",
            )
        )
        cases.append(("stderr_nonempty", (1, json.dumps(base_sel), "noise"), "selector_not_found", None))

        for name, first_run, first_reason, captured_op in cases:
            with self.subTest(name=name):
                self.record.unlink(missing_ok=True)
                self.deps.run.reset_mock()
                self.deps.run.side_effect = None
                if captured_op:
                    self.deps.run.side_effect = [first_run, (0, json.dumps(_SUCCESS), "")]
                else:
                    self.deps.run.return_value = first_run
                out = self.handoff()
                self.assertEqual(out["reason"], first_reason)
                self.assertTrue(self.record.exists())
                rec = json.loads(self.record.read_text())
                if captured_op:
                    self.assertEqual(rec, {"intent": True, "operation_id": captured_op})
                    self.assertEqual(self.handoff()["status"], "waiting")
                    self.assertEqual(
                        [call.args[0] for call in self.deps.run.call_args_list],
                        [_ARGV + ["--json"], _ARGV + ["--retry-launch", captured_op, "--json"]],
                    )
                else:
                    self.assertEqual(rec, {"intent": True})
                    out2 = self.handoff()
                    self.assertEqual((out2["status"], out2["reason"]), ("refused", "handoff_start_unknown"))
                    self.deps.run.assert_called_once()

    def test_c_retry_launch_refusal_keeps_recorded_operation_id(self) -> None:
        for body, code in ((_REFUSAL_SELECTOR, "selector_not_found"), (_REFUSAL_INVALID, "invalid_argument")):
            with self.subTest(code=code):
                self.record.unlink(missing_ok=True)
                self.deps.run.reset_mock()
                conflict = {"ok": False, "error": {"code": "operation_conflict", "operationId": "op-retry"}}
                self.deps.run.side_effect = [
                    (1, "", json.dumps(conflict)),
                    (1, json.dumps(body), ""),
                    (0, json.dumps(_SUCCESS), ""),
                ]
                self.assertEqual(self.handoff()["reason"], "operation_conflict")
                self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-retry"})
                out = self.handoff()
                self.assertEqual((out["status"], out["reason"]), ("refused", code))
                self.assertEqual(json.loads(self.record.read_text()), {"intent": True, "operation_id": "op-retry"})
                self.assertEqual(self.handoff()["status"], "waiting")
                retry_argv = _ARGV + ["--retry-launch", "op-retry", "--json"]
                self.assertEqual(
                    [call.args[0] for call in self.deps.run.call_args_list],
                    [_ARGV + ["--json"], retry_argv, retry_argv],
                )

    def test_d_unknown_refusal_code_blocks_fresh_launch(self) -> None:
        error = {"ok": False, "error": {"code": "seat_full"}}
        self.deps.run.return_value = (1, json.dumps(error), "")
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "seat_full"))
        out = self.handoff()
        self.assertEqual((out["status"], out["reason"]), ("refused", "handoff_start_unknown"))
        self.deps.run.assert_called_once_with(_ARGV + ["--json"])
