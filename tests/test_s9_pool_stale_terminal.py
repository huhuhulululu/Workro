"""Issue 338b: a local pool slot whose worker stopped and whose Orca terminal is gone is freed."""

from __future__ import annotations

import calendar
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

from workro import host_reservations
from workro.exec_local import LANE_IMPLEMENT
from workro.host_reservations import counts, registry_path, release, reserve
from workro.ledger import Ledger


def _utc(text: str) -> float:
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))


NOW = _utc("2026-12-18T12:00:00Z")
STALE_DEADLINE = "2026-12-18T03:00:00Z"  # nine hours past
FUTURE_DEADLINE = "2026-12-18T20:00:00Z"
CAP = 3

STALE = {"token": "tok-stale-1", "node": "n-stale-1", "task": "t-stale-1",
         "dispatch": "ctx_synth_stale1", "terminal": "term_synth_stale1", "deadline": STALE_DEADLINE,
         "launch": "a" * 32}
LIVE_A = {"token": "tok-live-a", "node": "n-live-a", "task": "t-live-a",
          "dispatch": "ctx_synth_livea", "terminal": "term_synth_livea", "deadline": FUTURE_DEADLINE,
          "launch": "b" * 32}
LIVE_B = {"token": "tok-live-b", "node": "n-live-b", "task": "t-live-b",
          "dispatch": "ctx_synth_liveb", "terminal": "term_synth_liveb", "deadline": FUTURE_DEADLINE,
          "launch": "c" * 32}
REMOTE = {"token": "tok-remote-1", "node": "n-remote-1", "task": "t-remote-1",
          "dispatch": "ctx_synth_rem1", "terminal": "term_synth_remote", "deadline": STALE_DEADLINE,
          "launch": "d" * 32, "host": "remote-box", "pool": "cloud"}

STALE_CLOSE_JSON = json.dumps({"ok": False, "error": {"code": "terminal_handle_stale"}})
STALE_CLOSE_REPLY = (0, STALE_CLOSE_JSON)
STALE_CLOSE_REPLY_RC1 = (1, STALE_CLOSE_JSON)


def _entry(spec: Dict[str, str], state_dir: str) -> Dict[str, Any]:
    return {
        "host": spec.get("host", "local"), "pool": spec.get("pool", "local"),
        "attempt_token": spec["token"], "fence": 1,
        "state_dir": state_dir, "state": "live", "reserved_at": NOW - 40000.0, "heartbeat_at": NOW - 40000.0,
        "node_id": spec["node"], "task_id": spec["task"], "attempt_id": 1, "dispatch_id": spec["dispatch"],
        "launch_id": spec["launch"], "terminal_handle": spec["terminal"], "deadline_utc": spec["deadline"],
        "ledger_start": 0,
    }


def _submit(spec: Dict[str, str]) -> Dict[str, Any]:
    return {
        "type": "submit", "node": spec["node"], "graph": spec["task"], "feature": spec["task"],
        "node_type": "implement", "placement": LANE_IMPLEMENT, "agent": "codex", "model": "synth-model",
        "effort": "high", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
        "state": "submitted", "status": "submitted", "timestamp": NOW - 40000.0,
        "sample_ref": spec["dispatch"],
    }


def _worker_show(spec: Dict[str, str], liveness: str, **overrides: str) -> tuple:
    result = {"dispatchId": spec["dispatch"], "terminal": spec["terminal"], "liveness": liveness,
              "state": "stopped" if liveness == "exited" else "running"}
    result.update(overrides)
    return 0, json.dumps({"ok": True, "result": result})


class PoolStaleTerminalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(self._tmp.name))
        self.cfg = root / "cfg"
        self.state = root / "state"
        self.cfg.mkdir()
        self.state.mkdir()
        self._write_registry((STALE, LIVE_A, LIVE_B))
        ledger = Ledger(str(self.state))
        for spec in (STALE, LIVE_A, LIVE_B):
            ledger.append(_submit(spec))
        self.close_calls: List[List[str]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_registry(self, specs) -> None:
        doc = {
            "version": 1,
            "entries": {s["token"]: _entry(s, str(self.state)) for s in specs},
            "state_dirs": [str(self.state)],
            "released": [],
        }
        registry_path(self.cfg).write_text(json.dumps(doc), encoding="utf-8")

    def _runner(self, *, stale_show: Optional[tuple] = None, close_reply: tuple = STALE_CLOSE_REPLY) -> Callable[..., Any]:
        shows = {
            STALE["dispatch"]: stale_show if stale_show is not None else _worker_show(STALE, "exited"),
            LIVE_A["dispatch"]: _worker_show(LIVE_A, "alive"),
            LIVE_B["dispatch"]: _worker_show(LIVE_B, "alive"),
        }

        def runner(argv, **kwargs):
            if argv[:3] == ["orca", "orchestration", "worker-show"]:
                return shows[argv[argv.index("--dispatch") + 1]]
            if argv[:3] == ["orca", "terminal", "close"]:
                self.close_calls.append(list(argv))
                return close_reply
            raise AssertionError(f"unexpected command: {argv}")

        return runner

    def _reserve(self, runner: Optional[Callable[..., Any]]):
        return reserve("local", "local", "tok-new-1", 1, self.state, cap=CAP, config_dir=self.cfg,
                       now=NOW, runner=runner)

    def _release(self, runner: Optional[Callable[..., Any]]):
        return release(STALE["token"], 1, config_dir=self.cfg, now=NOW, runner=runner)

    def _entries(self) -> Dict[str, Any]:
        return json.loads(registry_path(self.cfg).read_text(encoding="utf-8"))["entries"]

    def _assert_held(self, runner: Optional[Callable[..., Any]]) -> None:
        self.assertEqual(self._reserve(runner), (False, "pool_cap_reached"))
        entries = self._entries()
        self.assertIn(STALE["token"], entries)
        self.assertNotIn("tok-new-1", entries)
        self.assertEqual(self._release(runner), (False, "terminal_close_failed"))
        entries = self._entries()
        self.assertIn(STALE["token"], entries)
        self.assertIn(LIVE_A["token"], entries)
        self.assertIn(LIVE_B["token"], entries)

    def _assert_freed(self, close_reply: tuple) -> None:
        expected_close = [[
            "orca", "terminal", "close", "--terminal", STALE["terminal"], "--tab", "--json",
            "--environment", "local",
        ]]
        # Reconcile caller
        self._write_registry((STALE, LIVE_A, LIVE_B))
        self.close_calls.clear()
        runner = self._runner(close_reply=close_reply)
        self.assertEqual(self._reserve(runner), (True, None))
        entries = self._entries()
        self.assertNotIn(STALE["token"], entries)
        self.assertEqual(entries[LIVE_A["token"]], _entry(LIVE_A, str(self.state)))
        self.assertEqual(entries[LIVE_B["token"]], _entry(LIVE_B, str(self.state)))
        self.assertIn("tok-new-1", entries)
        self.assertEqual(self.close_calls, expected_close)
        # Reconciling again does not close the already-freed seat a second time.
        self.assertEqual(counts("local", config_dir=self.cfg, now=NOW, runner=runner), {"local": {"local": 3}})
        self.assertEqual(self.close_calls, expected_close)

        # Release caller
        self._write_registry((STALE, LIVE_A, LIVE_B))
        self.close_calls.clear()
        runner = self._runner(close_reply=close_reply)
        self.assertEqual(self._release(runner), (True, None))
        entries = self._entries()
        self.assertNotIn(STALE["token"], entries)
        self.assertEqual(entries[LIVE_A["token"]], _entry(LIVE_A, str(self.state)))
        self.assertEqual(entries[LIVE_B["token"]], _entry(LIVE_B, str(self.state)))
        self.assertEqual(self.close_calls, expected_close)
        self.assertEqual(counts("local", config_dir=self.cfg, now=NOW, runner=runner), {"local": {"local": 2}})
        self.assertEqual(self._release(runner), (False, "not_found"))
        self.assertEqual(self.close_calls, expected_close)

    # A1 / A
    def test_stopped_worker_with_stale_terminal_frees_slot(self) -> None:
        for close_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
            with self.subTest(rc=close_reply[0]):
                self._assert_freed(close_reply)

    # A2 / B: each condition below keeps the slot held in both reconcile and release.
    def test_close_other_error_code_stays_held(self) -> None:
        for rc in (0, 1):
            with self.subTest(rc=rc):
                reply = (rc, json.dumps({"ok": False, "error": {"code": "terminal_close_failed"}}))
                self._assert_held(self._runner(close_reply=reply))

    def test_close_output_not_json_stays_held(self) -> None:
        for rc in (0, 1):
            with self.subTest(rc=rc):
                self._assert_held(self._runner(close_reply=(rc, "terminal_handle_stale")))

    def test_stale_close_with_non_json_constant_stays_held(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                reply = '{"ok":false,"error":{"code":"terminal_handle_stale","elapsed":%s}}' % token
                self._assert_held(self._runner(close_reply=(1, reply)))

    def test_stale_close_with_invalid_utf8_stays_held(self) -> None:
        orca = self.state / "orca"
        reply = b'{"ok":false,"error":{"code":"terminal_handle_stale","message":"\xff"}}'
        orca.write_text(
            "#!/usr/bin/env python3\nimport sys\n"
            "if sys.argv[1:3] == ['terminal', 'close']:\n"
            f"    sys.stdout.buffer.write({reply!r})\n    sys.exit(1)\n"
            f"print({_worker_show(STALE, 'exited')[1]!r})\n",
            encoding="utf-8",
        )
        orca.chmod(0o700)
        with patch.dict(os.environ, PATH=str(orca.parent) + os.pathsep + os.environ["PATH"]):
            self._assert_held(None)

    def test_close_nonzero_rc_stays_held(self) -> None:
        for rc in (-1, 2, 127):
            with self.subTest(rc=rc):
                self._assert_held(self._runner(close_reply=(rc, STALE_CLOSE_JSON)))

    def test_close_rc1_invalid_shapes_and_success_body_stay_held(self) -> None:
        replies = (
            ("ok_true_error", (1, json.dumps({"ok": True, "error": {"code": "terminal_handle_stale"}}))),
            ("string_error", (1, json.dumps({"ok": False, "error": "terminal_handle_stale"}))),
            ("ordinary_success", (1, json.dumps({
                "ok": True, "result": {"close": {"handle": STALE["terminal"], "ptyKilled": True}},
            }))),
        )
        for label, reply in replies:
            with self.subTest(case=label):
                self._assert_held(self._runner(close_reply=reply))

    def test_worker_show_alive_stays_held(self) -> None:
        for close_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
            with self.subTest(rc=close_reply[0]):
                self._assert_held(self._runner(stale_show=_worker_show(STALE, "alive"), close_reply=close_reply))

    def test_worker_show_different_terminal_stays_held(self) -> None:
        for close_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
            with self.subTest(rc=close_reply[0]):
                self._assert_held(self._runner(
                    stale_show=_worker_show(STALE, "exited", terminal="term_synth_other"),
                    close_reply=close_reply,
                ))

    def test_worker_show_different_dispatch_stays_held(self) -> None:
        for close_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
            with self.subTest(rc=close_reply[0]):
                self._assert_held(self._runner(
                    stale_show=_worker_show(STALE, "exited", dispatchId="ctx_synth_other"),
                    close_reply=close_reply,
                ))

    def test_worker_show_fails_stays_held(self) -> None:
        shows = (
            ("rc1_error", (1, json.dumps({"ok": False, "error": {"code": "not_found"}}))),
            ("rc1_ok_true", (1, _worker_show(STALE, "exited")[1])),
        )
        for label, stale_show in shows:
            for close_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
                with self.subTest(show=label, rc=close_reply[0]):
                    self._assert_held(self._runner(stale_show=stale_show, close_reply=close_reply))

    # A3 / B: remote host entries and non-exited local closes never take the stale-terminal path.
    def test_remote_entry_stale_close_reply_stays_held(self) -> None:
        self._write_registry((REMOTE,))
        for stale_reply in (STALE_CLOSE_REPLY_RC1, STALE_CLOSE_REPLY):
            with self.subTest(rc=stale_reply[0]):
                remote_runner = lambda argv, **kw: stale_reply
                self.assertEqual(
                    reserve("remote-box", "cloud", "tok-remote-new", 1, self.state, cap=1,
                            config_dir=self.cfg, now=NOW, runner=remote_runner),
                    (False, "pool_cap_reached"),
                )
                self.assertIn(REMOTE["token"], self._entries())
                self.assertEqual(
                    release(REMOTE["token"], 1, config_dir=self.cfg, now=NOW, runner=remote_runner),
                    (False, "terminal_close_failed"),
                )
                self.assertIn(REMOTE["token"], self._entries())
                self.assertFalse(host_reservations._close_reservation_terminal(
                    "remote-box", "term_synth_remote", runner=remote_runner, worker_exited=True,
                ))
                self.assertFalse(host_reservations._close_reservation_terminal(
                    "local", "term_synth_local", runner=remote_runner, worker_exited=False,
                ))


if __name__ == "__main__":
    unittest.main()
