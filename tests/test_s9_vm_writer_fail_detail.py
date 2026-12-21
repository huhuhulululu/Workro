"""Tests for VM writer failure detail in keyless_entry._scan_writer_return (item 349)."""

from __future__ import annotations

import base64
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.test_keyless_entry import SHIM_PATH
from tests.test_s9_vm_writer_shared import HANDLE, NOW, VM, VMWriterSharedTestBase
from tests.test_vm_adapter import _synthetic_writer_value
from workro import ledger as _ledger, remote_dispatch, vm_adapter


def _load_keyless_entry():
    spec = importlib.util.spec_from_file_location("workro_ke_fail_detail_mod", str(SHIM_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clean_report(**overrides):
    report = {
        "writer_status_read": True,
        "key_hit": False,
        "output_b64": ["", ""],
    }
    report.update(overrides)
    return report


def _synthetic_sk_token() -> str:
    return "sk" + "-" + "".join(chr(97 + (i * 5) % 26) for i in range(28))


def _synthetic_gh_token() -> str:
    return "gh" + "p_" + "".join(chr(97 + (i * 3) % 26) for i in range(28))


class VMWriterFailDetailUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ke = _load_keyless_entry()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-vmdet-")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.stage = self.root / "stage"
        self.stage.mkdir(mode=0o700)
        self.key = bytearray(_synthetic_writer_value())
        self.deadline = time.monotonic() + 30.0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _scan(self, result, report=None, key=None):
        return self.ke._scan_writer_return(
            str(self.stage),
            result,
            _clean_report() if report is None else report,
            self.key if key is None else key,
            self.deadline,
        )

    def _assert_valid_ledger_reason(self, reason: str) -> None:
        _ledger._validate_scalar("reason", reason, "str", None)
        event = {
            "type": "receipt",
            "node": "impl-1",
            "graph": "task-1",
            "attempt": 1,
            "fence": 1,
            "placement": VM,
            "state": "failed",
            "status": "failed",
            "reason": reason,
            "exit_code": 1,
            "timestamp": NOW,
        }
        self.assertEqual(_ledger.validate_event(event), event)
        scrubbed = remote_dispatch._vm_provider_text(reason)
        self.assertTrue(scrubbed)
        _ledger._validate_scalar("reason", scrubbed, "str", None)

    def test_exit_1_with_python_traceback_keeps_error_line(self) -> None:
        tb = (
            "Traceback (most recent call last):\n"
            '  File "/tmp/work/runner.py", line 12, in <module>\n'
            "    import workro\n"
            "ModuleNotFoundError: No module named 'workro'\n"
        )
        tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": tb})
        self.assertIsNone(tree)
        self.assertTrue(reason.startswith("vm_writer_failed:exit=1 stderr: "), reason)
        self.assertIn("ModuleNotFoundError: No module named 'workro'", reason)
        self.assertNotIn("/tmp/work/runner.py", reason)
        self._assert_valid_ledger_reason(reason)

    def test_exit_without_stderr_omits_stderr_section(self) -> None:
        for label, stderr_val in (("empty", ""), ("none", None), ("spaces", "  \n\t  ")):
            with self.subTest(case=label):
                tree, reason = self._scan({"status": "exited", "exit_code": 7, "stderr": stderr_val})
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_failed:exit=7")
                self._assert_valid_ledger_reason(reason)
        # Non-int bool exit_code is treated as none, never "True".
        tree, reason = self._scan({"status": "exited", "exit_code": True, "stderr": ""})
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_failed:exit=none")
        self._assert_valid_ledger_reason(reason)

    def test_key_shaped_tokens_never_appear_in_reason(self) -> None:
        writer_key_text = bytes(self.key).decode("ascii")
        writer_key_b64 = base64.b64encode(bytes(self.key)).decode("ascii")
        sk_tok = _synthetic_sk_token()
        gh_tok = _synthetic_gh_token()
        bearer_tok = "Bearer " + "".join(chr(65 + (i * 11) % 26) for i in range(28))

        # Case 1: actual writer key (raw or base64 variant) in stderr -> existing key-hit path triggers.
        for label, secret_text in (("raw_writer_key", writer_key_text), ("b64_writer_key", writer_key_b64)):
            with self.subTest(hit=label):
                tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": f"boom {secret_text}\n"})
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_key_hit_rotate_key")
                self.assertNotIn(secret_text, reason)

        # Case 2: synthetic key-shaped tokens (standalone) -> redacted to detail_redacted.
        for label, token in (("sk", sk_tok), ("gh", gh_tok), ("bearer", bearer_tok)):
            with self.subTest(token=label):
                tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": token + "\n"})
                self.assertIsNone(tree)
                self.assertNotIn(token, reason)
                self.assertEqual(reason, "vm_writer_failed:exit=1 stderr: detail_redacted")
                self._assert_valid_ledger_reason(reason)

        # Case 3: synthetic key-shaped token mixed with error text -> token never appears.
        tree, reason = self._scan({
            "status": "exited",
            "exit_code": 1,
            "stderr": f"AuthError: rejected {sk_tok}\n",
        })
        self.assertIsNone(tree)
        self.assertNotIn(sk_tok, reason)
        self.assertTrue(reason.startswith("vm_writer_failed:exit=1 stderr: "), reason)
        self._assert_valid_ledger_reason(reason)

    def test_run_flags_show_in_reason_when_set(self) -> None:
        cases = (
            ("timed_out", {"status": "timeout", "exit_code": None, "timed_out": True}, "vm_writer_failed:exit=none,timed_out"),
            ("oom_killed", {"status": "killed", "exit_code": None, "oom_killed": True}, "vm_writer_failed:exit=none,oom_killed"),
            ("signal_int", {"status": "killed", "exit_code": None, "signal": 9}, "vm_writer_failed:exit=none,signal"),
            ("signal_str", {"status": "killed", "exit_code": None, "signal": "SIGKILL"}, "vm_writer_failed:exit=none,signal"),
            ("truncated", {"status": "exited", "exit_code": 0, "truncated": True}, "vm_writer_failed:exit=0,truncated"),
            ("egress_denied", {"status": "exited", "exit_code": 1, "egress_denied": True}, "vm_writer_failed:exit=1,egress_denied"),
            ("error", {"status": "error", "exit_code": None, "error": "provider_err"}, "vm_writer_failed:exit=none,error"),
            ("invalid_utf8", {"status": "exited", "exit_code": 0, "invalid_utf8": True}, "vm_writer_failed:exit=0,invalid_utf8"),
            ("ambiguous", {"status": "exited", "exit_code": 0, "ambiguous": True}, "vm_writer_failed:exit=0,ambiguous"),
            (
                "multi_flags",
                {
                    "status": "killed",
                    "exit_code": None,
                    "timed_out": True,
                    "truncated": True,
                    "oom_killed": True,
                    "signal": 9,
                    "stderr": "RuntimeError: killed\n",
                },
                "vm_writer_failed:exit=none,timed_out,truncated,oom_killed,signal stderr: RuntimeError: killed",
            ),
        )
        for label, result, expected in cases:
            with self.subTest(case=label):
                tree, reason = self._scan(result)
                self.assertIsNone(tree)
                self.assertEqual(reason, expected)
                self._assert_valid_ledger_reason(reason)

    def test_tail_capped_at_500_chars_plus_prefix_and_passes_ledger_validation(self) -> None:
        long_line = " ".join(f"frame{i:03d}" for i in range(200))
        self.assertGreater(len(long_line), 1000)
        tree, reason = self._scan({"status": "exited", "exit_code": 2, "stderr": long_line + "\n"})
        self.assertIsNone(tree)
        fixed_prefix = "vm_writer_failed:exit=2 stderr: "
        self.assertTrue(reason.startswith(fixed_prefix), reason)
        tail = reason[len(fixed_prefix):]
        self.assertGreater(len(tail), 0)
        self.assertLessEqual(len(tail), 500)
        self.assertLessEqual(len(reason), len(fixed_prefix) + 500)
        self._assert_valid_ledger_reason(reason)

        # Multi-line stderr: tail keeps the last lines within 500 characters.
        many_lines = "\n".join(f"step line {i:03d} detail text" for i in range(60))
        tree2, reason2 = self._scan({"status": "exited", "exit_code": 3, "stderr": many_lines + "\n"})
        self.assertIsNone(tree2)
        fixed_prefix2 = "vm_writer_failed:exit=3 stderr: "
        self.assertTrue(reason2.startswith(fixed_prefix2), reason2)
        tail2 = reason2[len(fixed_prefix2):]
        self.assertLessEqual(len(tail2), 500)
        self.assertIn("step line 059 detail text", tail2)
        self._assert_valid_ledger_reason(reason2)

    def test_unvalidatable_or_empty_redacted_tail_falls_back_to_detail_redacted(self) -> None:
        sk_tok = _synthetic_sk_token()
        for label, fake_tail in (
            ("empty", ""),
            ("redacted_only", "[redacted]; [redacted]"),
            ("newline_invalid_ledger", "line1\nline2"),
            ("secret_invalid_ledger", f"leak {sk_tok}"),
            ("bidi_format_char", "bad\u202etext"),
        ):
            with self.subTest(case=label):
                with patch.object(remote_dispatch, "_scrub_stderr_tail", return_value=fake_tail):
                    tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": "non-empty"})
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_failed:exit=1 stderr: detail_redacted")
                self._assert_valid_ledger_reason(reason)

    def test_other_scan_writer_return_branches_unchanged(self) -> None:
        # Short key -> vm_writer_scan_unconfirmed
        tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": "err"}, key=bytearray(b"short"))
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_scan_unconfirmed")

        # report key_hit True -> vm_writer_key_hit_rotate_key
        tree, reason = self._scan(
            {"status": "exited", "exit_code": 1, "stderr": "err"},
            report=_clean_report(key_hit=True),
        )
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_key_hit_rotate_key")

        # key in output_b64 -> vm_writer_key_hit_rotate_key
        encoded_key = base64.b64encode(bytes(self.key)).decode("ascii")
        tree, reason = self._scan(
            {"status": "exited", "exit_code": 1, "stderr": "err"},
            report=_clean_report(output_b64=[encoded_key, ""]),
        )
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_key_hit_rotate_key")

        # output_overflow -> vm_writer_scan_unconfirmed
        tree, reason = self._scan(
            {"status": "exited", "exit_code": 1, "stderr": "err"},
            report=_clean_report(output_overflow=True),
        )
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_scan_unconfirmed")


class VMWriterFailDetailOutcomeTests(VMWriterSharedTestBase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ke = _load_keyless_entry()

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.stage = self.root / "stage"
        self.stage.mkdir(mode=0o700)

    def test_record_vm_writer_outcome_receipt_carries_fail_detail_reason(self) -> None:
        key = bytearray(_synthetic_writer_value())
        tb = (
            "Traceback (most recent call last):\n"
            '  File "runner.py", line 4, in <module>\n'
            "    import workro\n"
            "ModuleNotFoundError: No module named 'workro'\n"
        )
        tree, scan_reason = self.ke._scan_writer_return(
            str(self.stage),
            {"status": "exited", "exit_code": 1, "truncated": True, "stderr": tb},
            _clean_report(),
            key,
            time.monotonic() + 30.0,
        )
        self.assertIsNone(tree)
        self.assertTrue(scan_reason.startswith("vm_writer_failed:exit=1,truncated stderr: "), scan_reason)

        ledger = self.new_ledger()
        disp = self.record(VM)
        vm_task_id = "task-1-a1-f1"
        branch_out = "workro/task-1"
        spec_file = str(self.root / "spec.md")
        lease = remote_dispatch._VMWriterRunLease(
            config_dir=self.config_dir,
            env=dict(os.environ, PROVIDER_REPO=str(self.repo_dir)),
            env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST,
        )
        lease.last_acquire = vm_adapter.LeaseResult("leased", handle=HANDLE)
        lease.last_release = vm_adapter.LeaseResult("released", handle=HANDLE)
        res = vm_adapter.VMWriterResult(
            status="failed",
            reason=scan_reason,
            vm_task_id=vm_task_id,
            released=True,
        )
        out = remote_dispatch._record_vm_writer_outcome(
            res,
            lease=lease,
            dispatch=disp,
            sub=disp,
            submitted=True,
            ledger_error=None,
            ledger=ledger,
            placement=VM,
            ts=NOW,
            vm_task_id=vm_task_id,
            branch_out=branch_out,
            spec_file=spec_file,
        )
        self.assertEqual((out.status, out.reason, out.slot_kept), ("failed", "vm_writer_failed", False))
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(_ledger.validate_event(ev), ev)
        receipt = next(ev for ev in events if ev["type"] == "receipt")
        self.assertIn("vm_writer_failed:exit=1,truncated", receipt["reason"])
        self.assertIn("ModuleNotFoundError: No module named 'workro'", receipt["reason"])

    def test_record_vm_writer_outcome_receipt_carries_redacted_detail_without_token(self) -> None:
        key = bytearray(_synthetic_writer_value())
        sk_tok = _synthetic_sk_token()
        tree, scan_reason = self.ke._scan_writer_return(
            str(self.stage),
            {"status": "killed", "exit_code": None, "oom_killed": True, "signal": 9, "stderr": sk_tok + "\n"},
            _clean_report(),
            key,
            time.monotonic() + 30.0,
        )
        self.assertIsNone(tree)
        self.assertEqual(scan_reason, "vm_writer_failed:exit=none,oom_killed,signal stderr: detail_redacted")

        ledger = self.new_ledger()
        disp = self.record(VM)
        vm_task_id = "task-1-a1-f1"
        lease = remote_dispatch._VMWriterRunLease(
            config_dir=self.config_dir,
            env=dict(os.environ, PROVIDER_REPO=str(self.repo_dir)),
            env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST,
        )
        lease.last_acquire = vm_adapter.LeaseResult("leased", handle=HANDLE)
        lease.last_release = vm_adapter.LeaseResult("released", handle=HANDLE)
        res = vm_adapter.VMWriterResult(
            status="failed",
            reason=scan_reason,
            vm_task_id=vm_task_id,
            released=True,
        )
        out = remote_dispatch._record_vm_writer_outcome(
            res,
            lease=lease,
            dispatch=disp,
            sub=disp,
            submitted=True,
            ledger_error=None,
            ledger=ledger,
            placement=VM,
            ts=NOW,
            vm_task_id=vm_task_id,
            branch_out="workro/task-1",
            spec_file=str(self.root / "spec.md"),
        )
        self.assertEqual(out.status, "failed")
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(_ledger.validate_event(ev), ev)
        receipt = next(ev for ev in events if ev["type"] == "receipt")
        self.assertIn("vm_writer_failed:exit=none,oom_killed,signal stderr: detail_redacted", receipt["reason"])
        self.assertNotIn(sk_tok, receipt["reason"])


if __name__ == "__main__":
    unittest.main()
