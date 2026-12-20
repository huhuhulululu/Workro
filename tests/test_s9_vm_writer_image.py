"""Operator-pinned images for the vm_free writer."""

import json
import os
from pathlib import Path
import unittest

from tests import test_s9_vm_writer_e2e
from tests.test_s9_vm_writer_shared import VM, VMWriterSharedTestBase


class VMWriterImageTests(VMWriterSharedTestBase):
    def setUp(self):
        super().setUp()
        self.config = Path(os.path.realpath(self.config_dir)) / "vm-writer.json"
        self.settings = json.loads(self.config.read_text(encoding="utf-8"))

    def _assert_image_refused(self):
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")
        ledger = self.new_ledger()
        result = self.run_lane(VM, self.record(VM), ledger)
        self.assert_clean_reject(ledger, result, "vm_writer_image_invalid")

    def test_missing_image_is_refused(self):
        self.settings.pop("image", None)
        self._assert_image_refused()

    def test_invalid_image_is_refused_before_key_checks(self):
        Path(self.settings["key_file"]).unlink()
        for image in ("default", "", "  ", "template:", "two words", "image/name", "--option", None, 42):
            with self.subTest(image=image):
                self.settings["image"] = image
                self._assert_image_refused()

    def test_writer_acquires_the_configured_image(self):
        image = "template:writer-fixture"
        self.settings["image"] = image
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")
        result = self.run_lane(VM, self.record(VM), self.new_ledger())
        self.assert_ok(VM, result)
        acquire = self.vm_calls()[0]["argv"]
        self.assertEqual(acquire[0], "acquire")
        self.assertIn("--vm-writer", acquire)
        self.assertEqual(acquire.count("--image"), 1)
        self.assertEqual(acquire[acquire.index("--image") + 1], image)


class VMWriterImagePinTests(unittest.TestCase):
    def test_valid_image_still_requires_the_pinned_cli(self):
        harness = test_s9_vm_writer_e2e.VMWriterEndToEndTests()
        harness.setUp()
        self.addCleanup(harness.tearDown)
        settings = dict(harness.settings, image="writer-snapshot_2", claude_version="mismatched version")
        harness.config.write_text(json.dumps(settings), encoding="utf-8")
        result = harness._run()
        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_cli_unverified"))
        self.assertNotIn("exec-stdin", harness.actions)
        self.assertNotIn("job-start", harness.actions)
        self.assertEqual(harness.actions[-1], "delete")
        harness._assert_no_push()
        harness._assert_clean()
