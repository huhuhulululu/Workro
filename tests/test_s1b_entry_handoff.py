from __future__ import annotations

import json
import os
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
        self.run_dir = Path(os.path.realpath(tmp.name))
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
                resumed = self.handoff()
                self.assertEqual((resumed["status"], resumed["reason"]), ("waiting", "handed_off:session-1"))
                self.assertEqual([call.args[0] for call in self.deps.run.call_args_list],
                                 [_ARGV + ["--json"], _ARGV + ["--json"]])

    def test_nested_request_id_allows_fresh_launch(self) -> None:
        for body in (_REFUSAL_SELECTOR, _REFUSAL_INVALID):
            with self.subTest(code=body["error"]["code"]):
                nested_id = {**body, "details": [{"id": body["id"]}]}
                self.deps.run.return_value = (1, json.dumps(nested_id), "")
                self.assertEqual(self.handoff()["reason"], body["error"]["code"])
                self.assertFalse(self.record.exists())

    def assert_blocked_reply(self, reply, reason, operation_id=None) -> None:
        self.record.unlink(missing_ok=True)
        self.deps.run.reset_mock()
        self.deps.run.return_value = reply
        first = self.handoff()
        self.assertEqual((first["status"], first["reason"]), ("refused", reason))
        self.deps.run.assert_called_once_with(_ARGV + ["--json"])
        expected_record = {"intent": True}
        if operation_id is not None:
            expected_record["operation_id"] = operation_id
        self.assertEqual(json.loads(self.record.read_text()), expected_record)

        second = self.handoff()
        if operation_id is None:
            self.assertEqual((second["status"], second["reason"]), ("refused", "handoff_start_unknown"))
            self.deps.run.assert_called_once_with(_ARGV + ["--json"])
        else:
            self.assertEqual((second["status"], second["reason"]), ("refused", reason))
            self.assertEqual(self.deps.run.call_count, 2)
            self.deps.run.assert_called_with(_ARGV + ["--retry-launch", operation_id, "--json"])
        self.assertEqual(json.loads(self.record.read_text()), expected_record)

    def test_b_blocked_variants_keep_record_and_block_fresh_launch(self) -> None:
        for body in (_REFUSAL_SELECTOR, _REFUSAL_INVALID):
            code = body["error"]["code"]
            stdout = json.dumps(body)
            without_ok = body.copy()
            del without_ok["ok"]
            for rc in (0, 2, True, 1.0):
                with self.subTest(code=code, exit_code=repr(rc)):
                    self.assert_blocked_reply((rc, stdout, ""), code)
            for wrong_code in (code.upper(), code + "_extra", code + " "):
                changed = {**body, "error": {**body["error"], "code": wrong_code}}
                with self.subTest(code=code, wrong_code=wrong_code):
                    self.assert_blocked_reply((1, json.dumps(changed), ""), wrong_code.strip())

            cases = [
                ("ok_true", json.dumps({**body, "ok": True}), "", "handoff_launch_failed", None),
                ("ok_missing", json.dumps(without_ok), "", "handoff_launch_failed", None),
                ("error_string", json.dumps({**body, "error": code}), "", code, None),
                ("not_json", "truncated " + stdout, "", "handoff_launch_failed", None),
                ("non_json_number", json.dumps({**body, "detail": float("nan")}), "", code, None),
                ("overwritten_result", '{"detail":{"result":null},"detail":{},' + stdout[1:], "", code, None),
                ("two_objects", stdout + "\n" + stdout, "", "handoff_launch_failed", None),
                ("stderr_refusal", 'launch output: "operationId": "op-text"', stdout, code, "op-text"),
                ("stderr_text", stdout, "warning", code, None),
                ("stderr_whitespace", stdout, "\n", code, None),
                ("stderr_uncaptured", stdout, None, code, None),
            ]
            for name, out, err, reason, operation_id in cases:
                with self.subTest(code=code, variant=name):
                    self.assert_blocked_reply((1, out, err), reason, operation_id)

    def test_b_blocking_keys_at_every_location(self) -> None:
        for body in (_REFUSAL_SELECTOR, _REFUSAL_INVALID):
            error = body["error"]
            code = error["code"]
            data = error.get("data", {})
            fields = [
                ("operationId", None), ("operationId", "op-nested"),
                ("sessionId", None), ("result", None),
                ("effectsApplied", None), ("effectsApplied", 1),
                ("effectsApplied", "false"), ("effectsApplied", True),
            ]
            for key, value in fields:
                field = {key: value}
                locations = {
                    "top": {**body, **field},
                    "error": {**body, "error": {**error, **field}},
                    "error.data": {**body, "error": {**error, "data": {**data, **field}}},
                    "deeper_object": {**body, "error": {**error, "data": {**data, "detail": field}}},
                    "nested_list": {**body, "details": [None, [{"detail": field}]]},
                }
                for location, changed in locations.items():
                    with self.subTest(code=code, location=location, key=key, value=value):
                        operation_id = value if key == "operationId" else None
                        self.assert_blocked_reply((1, json.dumps(changed), ""), code, operation_id)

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
