"""An unknown_submitted row with a dispatch id clears its host seat after a confirmed stop."""
from __future__ import annotations

import errno
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_s9_seat_hold import SeatHoldTests
from tests.test_s9_stop_successor import CleanOrcaStop, clean_destination_show
from workro import exec_local, host_reservations, orca_remote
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

    def _assert_origin_released(self, reason):
        self._unknown_row(reason)
        self._stop_writer()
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
        self._assert_origin_released("collect_error")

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

    def test_f1_confirmed_release_frees_remote_inflight_capacity(self):
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text())
        limits["max_inflight_dispatches"] = 1
        limits["hosts"]["fixture"]["placements"].append("remote-a")
        limits_path.write_text(json.dumps(limits))
        did, environment = "ctx_fixture1", "fixture-env"
        remote_route = dict(self.route, placement="remote-a", lane="codex-remote")
        remote_attempt = {key: remote_route[key] for key in _IDENTITY if key in remote_route}
        self.history.append_many([
            remote_route,
            dict(remote_attempt, type="submit", state="submitted", status="submitted", sample_ref=did,
                 reason=orca_remote.format_environment_binding(environment, attempt_id=self.claim["attempt"])),
            dict(remote_attempt, type="unknown_submitted", state="unknown_submitted", status="needs_you",
                 sample_ref=did, reason="collect_timeout"),
        ])
        host_reservations.register_state_dir(self.history.state_dir, config_dir=self.config_dir)

        next_claim = self.intake_plan_claim(item_ref="impl-next", owned_files=["src/other.py"])
        next_node = next_claim["node"]
        self.assertEqual(next_node, "impl-next")
        self.assertEqual(self.route_node(next_node)[0], 0)
        next_runner, _ = self.make_runner()
        dispatch_next = ("dispatch", next_node, "--spec-file", str(self.spec_file))
        code, rows, _ = self.invoke(*dispatch_next, runner=next_runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "workro_inflight_cap"))
        self.assertEqual(self._usage()["total"], 1)
        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["planes"]["remote"], 1)
        self.assertTrue(rows[0]["nodes"][self.node]["unknown_submitted"])

        stop_proof = CleanOrcaStop()

        def runner(argv, **kwargs):
            reply = stop_proof.reply(argv)
            if reply is not None:
                return reply
            self.assertEqual(argv[1:3], ["orchestration", "worker-show"])
            self.assertIn(did, argv)
            result = clean_destination_show(did, environment)
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")

        cfg = orca_remote.OrcaRemoteConfig(
            command="orca", environment=environment, enabled=True, agents=frozenset({"codex"}),
            repo_selector=None, repo_selectors={}, worker_identity=None,
        )
        with patch.object(orca_remote, "load_orca_remote_config", return_value=(cfg, None)):
            code, rows, err = self.invoke("release", self.node, "--verify-stopped", "--reason", "fixture stop",
                                          runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        self.assertEqual(self._usage()["total"], 0)

        code, rows, err = self.invoke("status", "--planes")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["planes"]["remote"], 0)
        self.assertEqual(rows[0]["nodes"][self.node]["state"], "released")
        self.assertFalse(rows[0]["nodes"][self.node]["unknown_submitted"])
        self.assertEqual(self.route_node(next_node)[0], 0)
        code, rows, err = self.invoke(*dispatch_next, runner=next_runner)
        self.assertEqual(code, 0, (rows, err))

    def test_f3_retry_completes_interrupted_verified_release(self):
        self._unknown_row("collect_timeout")
        self._stop_writer()
        start = len(self.history.read_events())
        append_many = Ledger.append_many

        def interrupt(ledger, events):
            self.assertEqual([ev["type"] for ev in events], ["receipt", "worker_release", "release"])
            append_many(ledger, events[:2])
            raise OSError(errno.EFBIG, "fixture write limit")

        with patch.object(Ledger, "append_many", interrupt):
            code, rows, err = self._verify_stopped()
        self.assertNotEqual(code, 0, (rows, err))
        self.assertEqual([ev["type"] for ev in self._released_rows(start)], ["receipt", "worker_release"])

        def no_runner(argv, **kwargs):
            self.fail("Retry should use the durable stop proof")

        retry = ("release", self.node, "--verify-stopped", "--reason", "fixture retry")
        code, rows, err = self.invoke(*retry, runner=no_runner)
        self.assertEqual((code, rows[0]["reason"]), (0, "operator_stopped"), err)
        written = self._released_rows(start)
        self.assertEqual([ev["type"] for ev in written], ["receipt", "worker_release", "release"])
        self.assertEqual(written[-1]["status"], "attempt_failed")
        self.assertEqual(written[-1]["reason"], written[-2]["reason"])
        for field in ("attempt", "fence", "sample_ref"):
            self.assertEqual(written[-1][field], self.submit[field])
        self.assertEqual(self._usage()["total"], 0)
        before = self.ledger_bytes()
        self.assertEqual(self.invoke(*retry, runner=no_runner)[0], 0)
        self.assertEqual(self.ledger_bytes(), before)


def load_tests(loader, tests, pattern):
    """Run only this module's cases; the inherited seat-hold cases run in their own module."""
    names = sorted(name for name in vars(UnknownSeatTests) if name.startswith("test_"))
    return unittest.TestSuite(UnknownSeatTests(name) for name in names)


if __name__ == "__main__":
    unittest.main()
