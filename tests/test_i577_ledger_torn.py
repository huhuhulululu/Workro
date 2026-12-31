"""Item 577 Card 2A (D5-01): torn trailing append recovery tests for Ledger.read_events."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_stop_successor import CleanOrcaStop
from workro import cli, exec_local
from workro.ledger import Ledger, LedgerError

VALID_SHA = "a" * 64


def _event_bytes(event):
    return json.dumps(event, separators=(",", ":")).encode("utf-8")


def _make_handover(root: Path, item_ref: str = "item-torn") -> Path:
    handover = root / "handover.json"
    handover.write_text(
        json.dumps(
            {
                "item_ref": item_ref,
                "repo": "example/synth-repo",
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "normal",
                "handed_at": "2026-12-23T00:00:00Z",
                "kind": "implement",
                "draft_split": [
                    {
                        "id": "w",
                        "type": "implement",
                        "risk": "normal",
                        "owned_files": ["src/synth.py"],
                        "source": {"plan_sha256": VALID_SHA, "approval": "appr-synth"},
                    },
                    {
                        "id": "r",
                        "type": "review",
                        "risk": "normal",
                        "hard_deps": ["w"],
                        "review_of": "w",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return handover


class TornLedgerTailSelfHealTests(unittest.TestCase):
    def _new_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = os.path.realpath(os.path.join(tmp.name, "state"))
        ledger = Ledger(state_dir)
        return ledger, Path(ledger.path)

    def test_read_events_skips_incomplete_trailing_fragment_without_newline(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        e3 = {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0}
        committed = _event_bytes(e1) + b"\n" + _event_bytes(e2) + b"\n"

        fragments = (
            b'{"type":"receipt","node":"n-1"',
            b"{",
            b"\xff",
            b"\x00\x00",
            b"12",
            b"[1, 2]",
        )
        for frag in fragments:
            with self.subTest(prefix="with_committed", frag=frag):
                ledger, path = self._new_ledger()
                raw = committed + frag
                path.write_bytes(raw)
                events = ledger.read_events()
                self.assertEqual(events, [e1, e2])
                # Reading must not mutate bytes on disk; next append trims the fragment cleanly.
                self.assertEqual(path.read_bytes(), raw)
                ledger.append(e3)
                self.assertEqual(ledger.read_events(), [e1, e2, e3])

    def test_read_events_raises_on_unreadable_ledger_without_prior_valid_events(self):
        cases = (
            b"{",
            b'{"type":"receipt","node":"n-1"',
            b"\xff",
            b"\x00\x00",
            b"12",
            b"[1, 2]",
            b"\n{",
            b"   \n{",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                ledger, path = self._new_ledger()
                path.write_bytes(raw)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_read_events_keeps_complete_json_object_without_trailing_newline(self):
        ledger, path = self._new_ledger()
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        path.write_bytes(_event_bytes(e1) + b"\n" + _event_bytes(e2))
        self.assertEqual(ledger.read_events(), [e1, e2])

    def test_read_events_fail_closed_on_newline_terminated_corrupt_line(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        head = _event_bytes(e1) + b"\n"
        bad_lines = (
            b"{corrupt\n",
            b'{"type":"claim","node":"n-2"\n',
            b"[1, 2]\n",
            b"12\n",
            b"\xff\n",
            b"{corrupt\r\n",
        )
        for bad in bad_lines:
            with self.subTest(bad=bad):
                ledger, path = self._new_ledger()
                path.write_bytes(head + bad)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_read_events_fail_closed_on_corrupt_non_final_line_even_with_torn_tail(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        cases = (
            b"{corrupt\n" + _event_bytes(e1) + b"\n",
            _event_bytes(e1) + b"\n{corrupt\n" + _event_bytes(e2) + b"\n",
            _event_bytes(e1) + b"\n{corrupt\n" + b'{"type":"sub',
            _event_bytes(e1) + b"\n[1]\n" + b'{"type":"sub',
            _event_bytes(e1) + b"\n\xff\n" + b'{"type":"sub',
        )
        for raw in cases:
            with self.subTest(raw=raw):
                ledger, path = self._new_ledger()
                path.write_bytes(raw)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_cli_next_and_release_unblocked_with_torn_tail(self):
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(os.path.realpath(raw_root))
            state = root / "state"
            cfg = root / "cfg"
            state.mkdir()
            cfg.mkdir()
            handover = _make_handover(root)
            env = {"HOME": str(root), "WORKRO_CONFIG_DIR": str(cfg)}

            def invoke(*args):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()), patch.dict(os.environ, env):
                    code = cli.main(["--state-dir", str(state), *args])
                return code, json.loads(out.getvalue().splitlines()[-1])

            self.assertEqual(invoke("intake-handover", str(handover))[0], 0)
            self.assertEqual(invoke("plan", "item-torn")[0], 0)
            # Append a torn trailing fragment without newline, simulating crash mid-append.
            ledger_path = state / "ledger.jsonl"
            with ledger_path.open("ab") as fh:
                fh.write(b'{"type":"claim","node":"w"')

            code, row = invoke("next")
            self.assertEqual(code, 0)
            self.assertEqual(row.get("node"), "w")
            self.assertEqual(row.get("attempt"), 1)

            # Append another torn trailing fragment and verify release also succeeds.
            with ledger_path.open("ab") as fh:
                fh.write(b'{"type":"submit","node":"w"')

            code_rel, row_rel = invoke("release", "w", "--reason", "operator_cleanup")
            self.assertEqual(code_rel, 0)
            self.assertTrue(row_rel.get("released"))
            self.assertEqual(row_rel.get("node"), "w")

    def test_cli_stop_unblocked_with_torn_tail(self):
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(os.path.realpath(raw_root))
            state = root / "state"
            cfg = root / "cfg"
            state.mkdir()
            cfg.mkdir()
            handover = _make_handover(root, item_ref="item-torn-stop")
            env = {"HOME": str(root), "WORKRO_CONFIG_DIR": str(cfg)}

            def invoke(*args, runner=None):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()), patch.dict(os.environ, env):
                    code = cli.main(["--state-dir", str(state), *args], runner=runner)
                return code, json.loads(out.getvalue().splitlines()[-1])

            self.assertEqual(invoke("intake-handover", str(handover))[0], 0)
            self.assertEqual(invoke("plan", "item-torn-stop")[0], 0)
            code_next, claimed = invoke("next")
            self.assertEqual(code_next, 0)

            dispatch_id = "ctx_synth_torn_stop_1"
            ledger = Ledger(str(state))
            ledger.append(
                {
                    "type": "submit",
                    "node": "w",
                    "graph": "item-torn-stop",
                    "feature": "item-torn-stop",
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-synth-w",
                    "family": "openai",
                    "attempt": claimed["attempt"],
                    "fence": claimed["fence"],
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": dispatch_id,
                    "timestamp": 1700000001.0,
                }
            )
            # Simulate a crash mid-append leaving a non-newline trailing fragment on disk.
            ledger_path = state / "ledger.jsonl"
            with ledger_path.open("ab") as fh:
                fh.write(b'{"type":"receipt","node":"w"')

            clean = CleanOrcaStop()
            stopped_state = {"current": "running"}

            def fake_runner(argv, **kwargs):
                clean_reply = clean.reply(argv)
                if clean_reply is not None:
                    return clean_reply
                if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-stop":
                    stopped_state["current"] = "stopped"
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": dispatch_id, "stopped": True}}), ""
                    )
                if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-show":
                    res = {"dispatchId": dispatch_id, "state": stopped_state["current"]}
                    if stopped_state["current"] == "stopped":
                        res.update(
                            stage="process_stopped",
                            liveness="exited",
                            terminalState="released",
                            waitingOnHuman="unknown",
                        )
                    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": res}), "")
                raise AssertionError(f"unexpected runner argv: {argv}")

            code_stop, row_stop = invoke(
                "stop", "w", "--reason", "operator_stop_after_torn_tail", "--config-dir", str(cfg), runner=fake_runner
            )
            self.assertEqual(code_stop, 0, row_stop)
            self.assertTrue(row_stop.get("stopped"))
            self.assertTrue(row_stop.get("released"))
            self.assertEqual(row_stop.get("node"), "w")
            self.assertEqual(row_stop.get("dispatch_id"), dispatch_id)
            self.assertEqual(row_stop.get("reason"), "operator_stopped")

            # Fragment was trimmed cleanly on append and the ledger ends with a newline.
            raw_after = ledger_path.read_bytes()
            self.assertTrue(raw_after.endswith(b"\n"))
            events_after = ledger.read_events()
            self.assertTrue(
                any(
                    ev.get("type") == "worker_release"
                    and ev.get("node") == "w"
                    and ev.get("status") == "stopped_and_released"
                    for ev in events_after
                )
            )


if __name__ == "__main__":
    unittest.main()
