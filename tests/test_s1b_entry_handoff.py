from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from workro.entry_handoff import run

_SID, _TOK = "ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN"
_CHECKOUT = "/tmp/synthetic-workro-checkout-path"
_RESUME = "workro run resume --run-dir /tmp/synthetic-run"
_LEAD = (
    "Run the following command, wait until it ends, and report its last lines. "
    "Because the caller may still hold the run lock, if the command ends with run_busy, "
    "wait 15 seconds and run it again, at most 8 times.\n\n"
)


@dataclass
class _Res:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class _Deps:
    def __init__(self, *, env=None, handler=None) -> None:
        self.env = env or {}
        self.agent = "grok"
        self.run_calls: list[list[str]] = []
        self._handler = handler

    def resume_command(self, _journal) -> str:
        return _RESUME

    def run(self, argv: list[str]) -> _Res:
        self.run_calls.append(list(argv))
        return self._handler(argv) if self._handler else _Res(0)


def _journal() -> dict:
    return {"checkout": _CHECKOUT, "phase": "handoff"}


def _ok(sid: str, op: str) -> str:
    return json.dumps({"ok": True, "result": {"operationId": op, "outcome": {"sessionId": sid}}})


def _ref(code: str, *, fx: bool) -> str:
    return json.dumps({"ok": False, "error": {"code": code, "data": {"effectsApplied": fx}}})


class EntryHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="handoff-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()

    def _argv(self, *, retry: str | None = None) -> list[str]:
        cmd = ["orca", "agent", "launch", "--environment", "local", "--worktree", f"path:{_CHECKOUT}", "--agent", "grok", "--prompt", _LEAD + _RESUME]
        if retry:
            cmd += ["--retry-launch", retry]
        return cmd + ["--json"]

    def test_1_env_present_no_launch_no_file(self) -> None:
        deps = _Deps(env={_SID: "s1", _TOK: "t1"})
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(out["status"], "done")
        self.assertEqual(deps.run_calls, [])
        self.assertFalse((self.run_dir / "handoff.json").exists())

    def test_2_launch_argv_and_prompt(self) -> None:
        deps = _Deps(handler=lambda _a: _Res(0, _ok("sess-1", "op-1")))
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(out["status"], "waiting")
        self.assertEqual(out["reason"], "handed_off:sess-1")
        self.assertEqual(deps.run_calls, [self._argv()])
        p = deps.run_calls[0][deps.run_calls[0].index("--prompt") + 1]
        self.assertIn("run_busy", p)
        self.assertIn("15 seconds", p)
        self.assertIn("8 times", p)

    def test_4_retry_and_unknown_intent(self) -> None:
        (self.run_dir / "handoff.json").write_text(json.dumps({"intent": True, "session_id": "s-old"}), encoding="utf-8")
        out0 = run(self.run_dir, _journal(), deps=_Deps())
        self.assertEqual(out0["status"], "waiting")
        self.assertEqual(out0["reason"], "handed_off:s-old")
        (self.run_dir / "handoff.json").write_text(json.dumps({"intent": True, "operation_id": "op-retry"}), encoding="utf-8")
        deps = _Deps(handler=lambda _a: _Res(0, _ok("sess-r", "op-r")))
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(out["status"], "waiting")
        self.assertEqual(deps.run_calls, [self._argv(retry="op-retry")])

        (self.run_dir / "handoff.json").write_text(json.dumps({"intent": True}), encoding="utf-8")
        deps2 = _Deps()
        out2 = run(self.run_dir, _journal(), deps=deps2)
        self.assertEqual(out2["status"], "refused")
        self.assertEqual(out2["reason"], "handoff_start_unknown")
        self.assertEqual(deps2.run_calls, [])

    def test_5_refusal_clears_intent(self) -> None:
        deps = _Deps(handler=lambda _a: _Res(1, _ref("seat_full", fx=False)))
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(out["reason"], "seat_full")
        self.assertFalse((self.run_dir / "handoff.json").exists())

    def test_partial_env_leaks_neither_handoff_nor_result(self) -> None:
        secret = "synthetic-only-session-value-xy9"
        deps = _Deps(env={_SID: secret}, handler=lambda _a: _Res(0, _ok("s-p", "o-p")))
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(len(deps.run_calls), 1)
        blob = (self.run_dir / "handoff.json").read_text(encoding="utf-8") + json.dumps(out)
        self.assertNotIn(secret, blob)

    def test_lost_reply_operation_id_saved_from_error(self) -> None:
        err = json.dumps({"ok": False, "error": {"code": "operation_conflict", "operationId": "op-err", "data": {"effectsApplied": True}}})
        deps = _Deps(handler=lambda _a: _Res(1, err))
        out = run(self.run_dir, _journal(), deps=deps)
        self.assertEqual(out["reason"], "operation_conflict")
        self.assertEqual(json.loads((self.run_dir / "handoff.json").read_text())["operation_id"], "op-err")

