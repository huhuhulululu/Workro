"""An unknown_submitted row with a dispatch id clears its host seat after a confirmed stop."""
from __future__ import annotations

import errno
import json
import shlex
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_s9_seat_hold import SeatHoldTests
from workro import dispatch, exec_local, host_reservations, remote_dispatch
from workro.ledger import Ledger

_IDENTITY = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent", "model", "launch_model",
    "effort", "account", "family", "attempt", "fence", "sample_ref", "branch", "repo", "sha", "rules_digest",
)


class UnknownSeatTests(SeatHoldTests):
    """Reuses the seat-hold harness: local dispatch, fake Orca runner and a live writer process."""

    def _unknown_row(self, reason, *, with_dispatch_id=True):
        self._dispatch({}, self._start_writer)
        row = {key: self.submit[key] for key in _IDENTITY if key in self.submit}
        if not with_dispatch_id:
            row.pop("sample_ref")
        row.update(type="unknown_submitted", state="unknown_submitted", status="needs_you", reason=reason,
                   exit_code=0, timestamp=datetime.now(timezone.utc).timestamp())
        self.history.append(row)
        self.assertEqual(self._usage()["total"], 1)

    def _stop_writer(self):
        self.writer.communicate(timeout=10)

    def _released_rows(self, start):
        return [ev for ev in self.history.read_events()[start:] if ev.get("node") == self.node]

    def _inflight(self):
        """Ledger-wide in-flight count and the status --planes view used by dispatch caps."""
        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, (rows, err))
        return dispatch.count_inflight_dispatches(self.history.read_events()), sum(rows[0]["planes"].values())

    def _assert_origin_released(self, reason):
        self._unknown_row(reason)
        self._stop_writer()
        self.assertEqual(self._inflight(), (1, 1))
        start = len(self.history.read_events())
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(rows[0]["dispatch_id"], self.DISPATCH_ID)
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        for ev in written:
            self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"]),
                             (self.submit["attempt"], self.submit["fence"], self.DISPATCH_ID))
        self.assertEqual(written[1]["status"], "stopped_and_released")
        self.assertEqual(self._usage()["total"], 0)
        self.assertEqual(self._inflight(), (0, 0))
        # A repeated release is idempotent and writes nothing more.
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self.ledger_bytes(), before)

    def test_u1_collect_timeout_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_timeout")

    def test_u2_unclear_orca_poll_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_orca_poll_unknown")

    def test_u3_remote_commit_not_found_releases_after_confirmed_stop(self):
        self._assert_origin_released("collect_remote_commit_not_found")

    def test_u4_agy_collect_error_releases_after_confirmed_stop(self):
        terminal, target, lane = "term_fixture", "synthetic-target", "agy-remote"
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text())
        limits["hosts"]["fixture-remote"] = {"placements": ["remote-a"], "max_total": 2, "max_heavy": 1}
        limits_path.write_text(json.dumps(limits))
        exec_path = self.config_dir / "local-exec.json"
        config = json.loads(exec_path.read_text())
        config["remote_dispatch_by_lane"] = {lane: {
            "script": str(self.root / "agy-dispatch.sh"), "host": target, "where": "local",
            "worktree": f"path:{self.repo_dir}",
        }}
        exec_path.write_text(json.dumps(config))
        host_reservations.register_state_dir(self.history.state_dir, config_dir=self.config_dir)
        identity = {
            "node": self.node, "graph": self.node, "feature": self.node,
            "node_type": "implement", "attempt": self.claim["attempt"],
            "fence": self.claim["fence"], "placement": "remote-a", "lane": lane, "agent": "agy",
        }
        submit = {**identity, "type": "submit", "state": "submitted", "status": "submitted", "sample_ref": terminal,
                  "repo": self.REPO, "sha": self.base_sha, "branch": f"workro/{self.node}",
                  "reason": remote_dispatch._host_binding(target)}
        # collect_remote records a git ls-remote failure on this lane as collect_ls_remote_failed.
        unknown = {**identity, "type": "unknown_submitted", "state": "unknown_submitted", "status": "needs_you",
                   "reason": "collect_ls_remote_failed", "sample_ref": terminal, "exit_code": 0}
        self.history.append_many([{**identity, "type": "route", "family": self.route["family"]}, submit, unknown])
        self.assertEqual(self._usage_of("fixture-remote")["total"], 1)
        self.assertEqual(self._inflight(), (1, 1))
        show = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", target,
                'PATH="$PATH:$HOME/.local/bin" ' + shlex.join(["orca", "terminal", "show", "--terminal", terminal, "--json"])]
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            closed = {"handle": terminal, "orphaned": True, "connected": False, "writable": False,
                      "exitCause": {"kind": "operator_close"}}
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"terminal": closed}}), "")

        start = len(self.history.read_events())
        code, rows, _ = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop", runner=runner)
        self.assertEqual((code, rows[0]["reason"], rows[0]["dispatch_id"]), (0, "operator_stopped", terminal))
        self.assertEqual(calls, [show])
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        for ev in written:
            self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"], ev["agent"]),
                             (submit["attempt"], submit["fence"], terminal, "agy"))
        self.assertEqual((written[1]["status"], written[1]["command"]),
                         ("stopped_and_released", "proof:remote_terminal_closed"))
        self.assertEqual(self._usage_of("fixture-remote")["total"], 0)
        self.assertEqual(self._inflight(), (0, 0))

    def _usage_of(self, host):
        code, rows, err = self.invoke("occupancy", "show")
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["hosts"][host]

    def test_u8_interrupted_release_completes_on_retry(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        start = len(self.history.read_events())
        original = Ledger.append_many

        def partial(ledger, rows):
            original(ledger, rows[:2])
            raise OSError(errno.EFBIG, "file too large")

        with patch.object(Ledger, "append_many", partial):
            code, _, _ = self._verify_stopped()
        self.assertNotEqual(code, 0)
        self.assertEqual([ev["type"] for ev in self._released_rows(start)], ["receipt", "worker_release"])
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        self.assertEqual((written[2]["attempt"], written[2]["fence"], written[2]["sample_ref"], written[2]["status"]),
                         (self.submit["attempt"], self.submit["fence"], self.DISPATCH_ID, "attempt_failed"))
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 0)
        self.assertEqual(self._inflight(), (0, 0))

    def test_u5_running_dispatch_keeps_seat_and_writes_nothing(self):
        self._unknown_row("collect_timeout")
        self.assertIsNone(self.writer.poll())
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertNotEqual(code, 0)
        self.assertFalse(rows[0]["released"])
        self.assertEqual((rows[0]["reason"], rows[0]["proof"]), ("orca_worker_show_live", "orca_worker_show"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)
        self._stop_writer()

    def test_u6_unknown_without_dispatch_id_stays_refused(self):
        self._unknown_row("collect_timeout", with_dispatch_id=False)
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self._verify_stopped()
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)

    def test_u7_plain_release_and_stop_stay_refused(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("release", self.node, "--reason", "fixture release")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        code, rows, _ = self.invoke("stop", self.node, "--reason", "fixture stop")
        self.assertEqual((code, rows[0]["reason"]), (1, "unknown_submitted"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(self._usage()["total"], 1)


def load_tests(loader, tests, pattern):
    """Run only this module's cases; the inherited seat-hold cases run in their own module."""
    names = sorted(name for name in vars(UnknownSeatTests) if name.startswith("test_"))
    return unittest.TestSuite(UnknownSeatTests(name) for name in names)


if __name__ == "__main__":
    unittest.main()
