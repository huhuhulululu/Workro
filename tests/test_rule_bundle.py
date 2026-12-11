"""Tests for deterministic rule bytes and safe topic selection."""

import hashlib
from pathlib import Path
import tempfile
import unittest

from workro.rule_bundle import BUNDLE_FORMAT, compile_bundle, verify_bundle


class RuleBundleTests(unittest.TestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        self.rules = self.root / "rules"
        self.rules.mkdir()
        self.prefix = b"# Writer rules\r\nKeep the caf\xc3\xa9 open.  \r\n\r\n"
        (self.rules / "_prefix.md").write_bytes(self.prefix)
        (self.rules / "coding.md").write_bytes(b"# Coding\n\n")
        (self.rules / "testing.md").write_bytes(b"# Testing\r\n")

    def test_bundle_is_deterministic_and_sorted(self):
        result = compile_bundle(self.root, ["testing", "coding", "coding"])
        expected = self.prefix + b"# Coding\n\n# Testing\r\n"
        self.assertEqual(result, compile_bundle(self.root, ["coding", "testing"]))
        self.assertEqual(result, {
            "text": expected.decode("utf-8"),
            "version": BUNDLE_FORMAT,
            "digest": hashlib.sha256(expected).hexdigest(),
        })

    def test_prefix_is_byte_identical_across_topic_selections(self):
        self.assertEqual(compile_bundle(self.root, [])["text"].encode("utf-8"), self.prefix)
        for topic in ("coding", "testing"):
            result = compile_bundle(self.root, [topic])
            self.assertEqual(result["text"].encode("utf-8")[:len(self.prefix)], self.prefix)

    def test_verify_rejects_mismatched_digest(self):
        bundle = compile_bundle(self.root, ["coding"])
        self.assertTrue(verify_bundle(bundle["text"], bundle["digest"]))
        self.assertFalse(verify_bundle(bundle["text"] + "\n", bundle["digest"]))
        self.assertFalse(verify_bundle(bundle["text"], "bad digest"))

    def test_unknown_topic(self):
        with self.assertRaises(ValueError):
            compile_bundle(self.root, ["missing"])

    def test_path_escape_and_absolute_paths(self):
        outside = self.root / "outside.md"
        outside.write_bytes(b"outside")
        for topic in ("../outside", "../outside.md", str(outside), "C:\\outside.md"):
            with self.subTest(topic=topic), self.assertRaises(ValueError):
                compile_bundle(self.root, [topic])

    def test_rules_directory_symlink(self):
        target = self.root / "alternate"
        self.rules.rename(target)
        self.rules.symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            compile_bundle(self.root, ["coding"])

    def test_rule_file_symlinks(self):
        for filename in ("coding.md", "_prefix.md"):
            with self.subTest(filename=filename):
                rule = self.rules / filename
                rule.unlink()
                rule.symlink_to("testing.md")
                with self.assertRaises(ValueError):
                    compile_bundle(self.root, ["coding"])
                rule.unlink()
                rule.write_bytes(b"original")

    def test_non_regular_rule_file(self):
        (self.rules / "directory.md").mkdir()
        with self.assertRaises(ValueError):
            compile_bundle(self.root, ["directory"])
