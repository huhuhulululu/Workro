"""Free text in run reports is redacted, and only the owner can enter the evidence store."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._helpers_accept_exec import _make_audit_record, _store_path_for
from workro import accept_store, notify
from workro.ledger import Ledger

TOKEN = "gh" + "p_" + "Synthetic0" * 4
FIELDS = {"phase": "ship", "state": "waiting", "reason": "checks_failed", "repo": "example/demo",
          "outcome": "is waiting", "next_step": "sign off PR #7"}
PLAIN = ("example/demo is waiting (checks_failed); next: sign off PR #7.\n\n- repo: example/demo\n- phase: ship\n"
         "- state: waiting\n- reason: checks_failed\n- next_step: sign off PR #7\n")


class _TempCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))


class ReportRedactionTests(_TempCase):
    def _send(self, name, fields, **extra):
        answer = subprocess.CompletedProcess([], 0, b'{"ok": true}', b"")
        with mock.patch.object(notify.subprocess, "run", return_value=answer) as run:
            outcome = notify.notify(self.root / name, fields, "origin-1", "handoff", env={}, stderr=io.StringIO(), **extra)
        self.assertEqual(outcome, "sent")
        report = (self.root / name / "report.md").read_text(encoding="utf-8")
        return report, [call.args[0] for call in run.call_args_list]

    def test_token_is_in_neither_the_report_nor_the_send(self):
        for key in ("reason", "next_step", "outcome"):
            with self.subTest(field=key):
                report, sends = self._send(key, dict(FIELDS, **{key: f"stopped {TOKEN} here"}))
                self.assertNotIn(TOKEN, report)
                self.assertIn("stopped [REDACTED] here", report.splitlines()[0])
                self.assertEqual(len(sends), 1)
                self.assertNotIn(TOKEN, " ".join(sends[0]))
                self.assertEqual("[REDACTED]" in " ".join(sends[0]), key == "outcome")
        _, sends = self._send("subject", FIELDS, subject=f"stopped {TOKEN}")
        self.assertEqual(sends[0][sends[0].index("--subject") + 1], "stopped [REDACTED]")

    def test_plain_text_and_its_digest_stay_the_same(self):
        report, sends = self._send("plain", FIELDS)
        self.assertEqual(report.rpartition("Written at ")[0], PLAIN)
        self.assertEqual(sends[0][sends[0].index("--subject") + 1], "example/demo is waiting")
        record = json.loads((self.root / "plain" / "notify.json").read_text(encoding="utf-8"))
        self.assertEqual(record["report_sha256"], hashlib.sha256(PLAIN.encode("utf-8")).hexdigest())
        self.assertEqual(self._send("plain", FIELDS)[1], [])


class EvidenceStoreTests(_TempCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))
        self.ledger = Ledger(str(self.root / "state"))
        self.path = _store_path_for(self.ledger, "audits", "n-1")
        self.folders = (self.path.parent.parent, self.path.parent)

    def _modes(self):
        return [stat.S_IMODE(folder.lstat().st_mode) for folder in self.folders]

    def test_new_folders_are_0700_whatever_the_umask(self):
        for umask in (0o022, 0o000, 0o277):
            with self.subTest(umask=oct(umask)):
                ledger = Ledger(str(self.root / f"state-{umask}"))
                self.path = _store_path_for(ledger, "audits", "n-1")
                self.folders = (self.path.parent.parent, self.path.parent)
                os.umask(umask)
                try:
                    self.assertIsNone(accept_store._write_store_json_atomic(self.path, b"{}"))
                finally:
                    os.umask(0o022)
                self.assertEqual(self._modes(), [0o700, 0o700])

    def test_existing_folders_are_narrowed_and_an_old_record_still_loads(self):
        # The record holds text that a redaction would change.
        record = _make_audit_record(node="n-1")
        record["commands"][0]["stdout"] = f"token={TOKEN}"
        payload = accept_store._canonical_json_bytes(record)
        self.path.parent.mkdir(parents=True)
        for folder in self.folders:
            folder.chmod(0o755)
        self.path.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(accept_store._load_trusted_audit_record(self.ledger, "n-1")[:2], (record, digest))
        other = _store_path_for(self.ledger, "audits", "n-2")
        self.assertIsNone(accept_store._write_store_json_atomic(other, b"{}"))
        self.assertEqual(self._modes(), [0o700, 0o700])
        self.assertEqual(self.path.read_bytes(), payload)
        self.assertEqual(accept_store._load_trusted_audit_record(self.ledger, "n-1")[:2], (record, digest))

    def test_symlink_or_file_in_place_of_a_folder_is_refused(self):
        target = self.root / "target"
        target.mkdir(mode=0o755)
        for index, folder in enumerate(self.folders):
            folder.parent.mkdir(parents=True, exist_ok=True)
            for make in (lambda: folder.symlink_to(target), lambda: folder.write_bytes(b"")):
                with self.subTest(folder=index):
                    make()
                    self.assertIn("invalid or symlink", accept_store._write_store_json_atomic(self.path, b"{}"))
                    folder.unlink()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
