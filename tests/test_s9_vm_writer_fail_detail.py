"""Tests for VM writer failure detail in keyless_entry._scan_writer_return (item 349)."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from tests import test_s9_vm_writer_e2e
from tests.test_keyless_entry import SHIM_PATH, _db_query, _read_provider_calls
from tests.test_s9_vm_writer_shared import HANDLE, NOW, VM, VMWriterSharedTestBase
from tests.test_vm_adapter import _synthetic_writer_value
from workro import ledger as _ledger, remote_dispatch, vm_adapter, vm_keyscan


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


def _build_split_key_and_long_stderr(key_bytes: bytes):
    key_text = key_bytes.decode("ascii")
    chunks = [key_text[i:i + 16] for i in range(0, len(key_text), 16)]
    split_key = "\x1b[0m".join(chunks)
    long_line = "a." * 65536
    assert len(long_line) == 131072
    stderr = f"{long_line}\n{split_key}\n"
    return chunks, split_key, long_line, stderr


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
        self.assertEqual(scrubbed, reason)
        _ledger._validate_scalar("reason", scrubbed, "str", None)

    def test_exit_1_with_python_traceback_yields_exact_prefix_without_stderr(self) -> None:
        tb = (
            "Traceback (most recent call last):\n"
            '  File "/tmp/work/runner.py", line 12, in <module>\n'
            "    import workro\n"
            "ModuleNotFoundError: No module named 'workro'\n"
        )
        tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": tb})
        self.assertIsNone(tree)
        self.assertEqual(reason, "vm_writer_failed:exit=1")
        self.assertNotIn("Traceback", reason)
        self.assertNotIn("ModuleNotFoundError", reason)
        self.assertNotIn("stderr", reason)
        self._assert_valid_ledger_reason(reason)

    def test_exit_code_formatting_handles_int_none_and_non_int(self) -> None:
        for label, stderr_val in (("empty", ""), ("none", None), ("spaces", "  \n\t  ")):
            with self.subTest(case=label):
                tree, reason = self._scan({"status": "exited", "exit_code": 7, "stderr": stderr_val})
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_failed:exit=7")
                self._assert_valid_ledger_reason(reason)
        # Non-int bool exit_code or missing exit_code is formatted as none.
        for label, ec_kwargs in (
            ("bool_true", {"status": "exited", "exit_code": True}),
            ("bool_false", {"status": "killed", "exit_code": False}),
            ("none", {"status": "exited", "exit_code": None}),
            ("omitted", {"status": "exited"}),
        ):
            with self.subTest(exit_code=label):
                result = {"stderr": "failure line\n", **ec_kwargs}
                tree, reason = self._scan(result)
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_failed:exit=none")
                self._assert_valid_ledger_reason(reason)

    def test_run_flags_show_in_reason_when_set_in_order(self) -> None:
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
                "multi_flags_with_stderr",
                {
                    "status": "killed",
                    "exit_code": None,
                    "timed_out": True,
                    "truncated": True,
                    "oom_killed": True,
                    "signal": 9,
                    "stderr": "RuntimeError: killed\n",
                },
                "vm_writer_failed:exit=none,timed_out,truncated,oom_killed,signal",
            ),
            (
                "all_flags_exact_order",
                {
                    "status": "killed",
                    "timed_out": True,
                    "truncated": True,
                    "oom_killed": True,
                    "signal": 9,
                    "egress_denied": True,
                    "error": "secret-like provider detail",
                    "invalid_utf8": True,
                    "ambiguous": True,
                    "stderr": "ignored stderr text\n",
                },
                "vm_writer_failed:exit=none,timed_out,truncated,oom_killed,signal,egress_denied,error,invalid_utf8,ambiguous",
            ),
        )
        for label, result, expected in cases:
            with self.subTest(case=label):
                tree, reason = self._scan(result)
                self.assertIsNone(tree)
                self.assertEqual(reason, expected)
                if result.get("exit_code") is None:
                    self.assertTrue(reason.startswith("vm_writer_failed:exit=none"))
                self._assert_valid_ledger_reason(reason)

    def test_split_synthetic_key_and_long_stderr_line_yields_exact_prefix_without_key_chunks(self) -> None:
        key_bytes = bytes(self.key)
        chunks, split_key, long_line, bad_stderr = _build_split_key_and_long_stderr(key_bytes)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(len(chunk) == 16 for chunk in chunks))
        self.assertEqual(len(long_line), 131072)

        # Confirm the split synthetic key passes the raw matcher (reproducing finding (a)),
        # so the failure branch itself must never copy or scrub stderr into the reason.
        matcher = vm_keyscan._KeyMatcher(bytearray(key_bytes))
        try:
            self.assertFalse(matcher.matches(split_key.encode("utf-8")))
            self.assertFalse(matcher.matches(bad_stderr.encode("utf-8")))
        finally:
            matcher.close()

        for label, result, expected in (
            ("exit_only", {"status": "exited", "exit_code": 1, "stderr": bad_stderr}, "vm_writer_failed:exit=1"),
            (
                "exit_with_flags",
                {"status": "exited", "exit_code": 1, "truncated": True, "stderr": bad_stderr},
                "vm_writer_failed:exit=1,truncated",
            ),
        ):
            with self.subTest(case=label):
                started = time.monotonic()
                tree, reason = self._scan(result)
                elapsed = time.monotonic() - started
                self.assertIsNone(tree)
                self.assertEqual(reason, expected)
                self.assertLess(elapsed, 2.0, f"scan unexpectedly slow: {elapsed:.2f}s")
                self.assertNotIn(key_bytes.decode("ascii"), reason)
                for chunk in chunks:
                    self.assertNotIn(chunk, reason)
                self._assert_valid_ledger_reason(reason)

    def test_stderr_key_hit_and_other_scan_writer_return_branches_unchanged(self) -> None:
        writer_key_text = bytes(self.key).decode("ascii")
        writer_key_b64 = base64.b64encode(bytes(self.key)).decode("ascii")

        # Raw or base64 writer key in stderr still triggers vm_writer_key_hit_rotate_key.
        for label, secret_text in (("raw_writer_key", writer_key_text), ("b64_writer_key", writer_key_b64)):
            with self.subTest(hit=label):
                tree, reason = self._scan({"status": "exited", "exit_code": 1, "stderr": f"boom {secret_text}\n"})
                self.assertIsNone(tree)
                self.assertEqual(reason, "vm_writer_key_hit_rotate_key")
                self.assertNotIn(secret_text, reason)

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
        tree, reason = self._scan(
            {"status": "exited", "exit_code": 1, "stderr": "err"},
            report=_clean_report(output_b64=[writer_key_b64, ""]),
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

    def test_record_vm_writer_outcome_receipt_carries_only_prefix(self) -> None:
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
        self.assertEqual(scan_reason, "vm_writer_failed:exit=1,truncated")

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
        self.assertEqual(receipt["reason"], "vm_writer_failed: vm_writer_failed:exit=1,truncated")
        self.assertNotIn("ModuleNotFoundError", receipt["reason"])
        self.assertNotIn("Traceback", receipt["reason"])


class VMWriterFailDetailEndToEndTests(unittest.TestCase):
    def test_e2e_split_key_and_long_stderr_deletes_vm_clears_claim_and_emits_prefix_only(self) -> None:
        harness = test_s9_vm_writer_e2e.VMWriterEndToEndTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.addCleanup(harness.tearDown)

        key_bytes = _synthetic_writer_value()
        chunks, _, _, bad_stderr = _build_split_key_and_long_stderr(key_bytes)
        harness.scenario_doc["exec_json"]["after_action_override"] = {
            "after_action": "job-wait",
            "rc": 0,
            "doc": {
                "status": "exited",
                "exit_code": 1,
                "stdout": json.dumps(_clean_report()),
                "stderr": bad_stderr,
                "duration_ms": 10,
            },
        }
        (harness.bin / "case").write_text("clean", encoding="utf-8")
        harness.provider_cfg.write_text(json.dumps(harness.scenario_doc), encoding="utf-8")

        out, err = io.StringIO(), io.StringIO()
        ledger = harness.new_ledger()
        harness.ledger = ledger
        rec = dataclasses.replace(harness.record(VM), owned_files=("src/app.py", "link", "src/link"))
        with patch.dict(os.environ, harness.env), patch.object(tempfile, "tempdir", str(harness.scratch)), \
                redirect_stdout(out), redirect_stderr(err):
            result = harness.run_lane(
                VM,
                rec,
                ledger,
                handover=harness.handover(acceptance=["test -f src/app.py", 'test -z "$ANTHROPIC_API_KEY"']),
                timeout_s=6,
            )

        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_failed"), result)
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(_ledger.validate_event(ev), ev)
        receipt = next(ev for ev in events if ev["type"] == "receipt")
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["reason"], "vm_writer_failed: vm_writer_failed:exit=1")

        # Item 5: failed receipt contains no key chunk anywhere.
        receipt_serialized = json.dumps(receipt, sort_keys=True)
        self.assertNotIn(key_bytes.decode("ascii"), receipt_serialized)
        for chunk in chunks:
            self.assertNotIn(chunk, receipt_serialized)

        rows = _read_provider_calls(harness.provider_state)
        actions = [row["argv"][1] for row in rows if len(row["argv"]) > 1]
        self.assertIn("job-wait", actions)
        self.assertEqual(actions[-1], "delete", actions)
        self.assertEqual(_db_query(harness.root / "vm", "SELECT * FROM run_claim"), [])
        self.assertEqual(_db_query(harness.root / "vm", "SELECT * FROM slot"), [])
        harness._assert_no_push()


if __name__ == "__main__":
    unittest.main()
