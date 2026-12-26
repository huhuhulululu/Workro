"""Failed remote verify diagnostics written by the accept guard."""

import json
from pathlib import Path
import tempfile
import unittest

from tests.test_accept_remote_guard import _CloudReviewHarness, _passing_review, _py, _remote_repo
from workro import accept, exec_local
from workro.ledger import Ledger


class RemoteVerifyTailTests(unittest.TestCase):
    def _run_verify(self, *scripts):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        info = _remote_repo(root)
        harness = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
        ledger = Ledger(str(harness.env.state_dir))
        ledger.append({
            "type": "submit", "node": "run-impl", "node_type": "implement", "attempt": 1, "fence": 1,
            "status": "submitted", "state": "submitted", "sha": info["base"], "timestamp": 1.0,
        })
        _passing_review(ledger, "run-impl", info)
        path = root / "run-impl-accept-guard.json"
        result = exec_local.accept_remote_writer(
            state_dir=str(harness.env.state_dir), config_dir=harness.env.config_dir, repo_key="owner/demo-repo",
            branch=info["branch"], expected_base=info["base"], tip_sha=info["tip"], allowed_files=["app.txt"],
            verify_commands=[_py(script) for script in scripts], timeout_s=30.0, ledger=ledger,
            node="run-impl", now=2.0, decision_path=path,
        )
        return result, info, path.read_bytes(), ledger.read_events()

    def test_failed_verify_keeps_scrubbed_utf8_tail_even_after_capture_fills(self):
        token = "gh" + "p_" + "x" * 36
        private_words = "private" + " key"
        last_line = "synthetic verify diagnostic"
        result, _, written, events = self._run_verify(
            f"print('earlier command output'); print('p' * {accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES})",
            "import sys\n"
            "sys.stdout.buffer.write((chr(233) * 47 + chr(10)).encode('utf-8') * 4000)\n"
            f"print({f'credential {token}; {private_words}'!r}, flush=True)\n"
            f"print({last_line!r}, file=sys.stderr)\n"
            "sys.exit(3)",
        )
        self.assertEqual(result.reason, "verify_failed")
        decision = json.loads(written)
        self.assertEqual(decision["verify_exit_code"], 3)
        self.assertEqual(decision["verify_output_bytes"], accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES)
        tail = decision.get("verify_output_tail")
        self.assertIsInstance(tail, str)
        self.assertTrue(tail.rstrip().endswith(last_line))
        self.assertLessEqual(len(tail.encode("utf-8")), 16 * 1024)
        self.assertIn("credential [REDACTED]; [REDACTED]", tail)
        self.assertNotIn(token.encode(), written)
        self.assertNotIn(private_words.encode(), written)
        self.assertNotIn("earlier command output", tail)
        self.assertNotIn(last_line, json.dumps(events))

    def test_passing_verify_preserves_decision_file_bytes(self):
        line = "synthetic passing output"
        result, info, written, _ = self._run_verify(f"print({line!r})")
        self.assertTrue(result.accepted)
        expected = {
            "accepted": True,
            "reason": "ok",
            "base_sha": info["base"],
            "tip_sha": info["tip"],
            "diff_sha256": info["diff_sha"],
            "diff_sha256_compared": True,
            "changed_files": 1,
            "out_of_scope_files": 0,
            "verify_commands_run": 1,
            "verify_exit_code": 0,
            "verify_output_bytes": len(line.encode("utf-8")) + 1,
        }
        self.assertEqual(written, (json.dumps(expected, sort_keys=True) + "\n").encode("utf-8"))

    def test_truncated_verify_output_keeps_only_complete_failure_lines(self):
        secret = "FAIL:synth_guard_value"
        report = "FAIL: synthetic test failed"
        footer = "synthetic verify diagnostic"
        lines = f"{secret}\n{report}\n"
        padding_bytes = accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES - len(lines) - len(footer) - 1
        padding_rows, padding_remainder = divmod(padding_bytes, 3)
        result, _, written, _ = self._run_verify(
            "import sys\n"
            # The capture boundary falls immediately after the credential key.
            f"sys.stdout.write({('token=' + lines)!r})\n"
            f"sys.stdout.write('ok\\n' * {padding_rows} + 'x' * {padding_remainder})\n"
            f"print({footer!r})\n"
            "sys.exit(1)",
        )
        self.assertEqual(result.reason, "verify_failed")
        decision = json.loads(written)
        self.assertEqual(decision["verify_failure_summary"]["lines"], [report])
        self.assertTrue(decision["verify_output_tail"].rstrip().endswith(footer))
        self.assertNotIn(secret.encode(), written)

    def test_verify_output_at_capture_limit_keeps_its_first_line(self):
        report = "FAIL: synthetic test failed"
        padding_bytes = accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES - len(report) - 1
        result, _, written, _ = self._run_verify(
            "import sys\n"
            f"print({report!r})\n"
            f"sys.stdout.write(' ' * {padding_bytes})\n"
            "sys.exit(1)",
        )
        self.assertEqual(result.reason, "verify_failed")
        decision = json.loads(written)
        self.assertEqual(decision["verify_output_tail"], report + "\n")
