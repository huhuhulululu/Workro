"""Tests for workro.remote_adapter (synthetic fake entries, stdlib only)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import unittest

from tests import config_test_dir
from workro import remote_adapter as ra
from workro.policy import ConfigFileError


def _write_script(directory: Path, name: str, body: str, *, executable: bool = True) -> str:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return str(path)


class TestEntryAndHandleValidation(unittest.TestCase):
    def test_rejects_relative_traversal_launchers_and_symlink_to_launcher(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            link_sh = root / "masked-entry"
            link_sh.symlink_to("/bin/sh")
            bad_entries = (
                None, 123, ["/opt/bin/entry"], "", "   ",
                "entry", "./entry", "bin/entry", "./relative",
                "/opt/bin/../entry", "/opt/bin/entry/", " /opt/bin/entry", "/opt/bin/entry\n",
                "/bin/sh", "/bin/bash", "/bin/zsh", "/bin/dash", "/usr/bin/env",
                "/usr/bin/python", "/usr/bin/python3", "/usr/bin/python3.12",
                "/BIN/SH", "/usr/bin/Python3", str(link_sh),
            )
            for bad in bad_entries:
                with self.subTest(entry=bad):
                    with self.assertRaises(ValueError):
                        ra.validate_entry_path(bad)

    def test_returns_valid_entry_unchanged_even_when_missing_or_not_executable(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            entry = _write_script(root, "lane-a-dispatch", "true")
            non_exec = _write_script(root, "non-exec", "true", executable=False)
            for good in (entry, non_exec, str(root / "missing-entry"), "/opt/workro/bin/dispatch"):
                with self.subTest(entry=good):
                    self.assertEqual(ra.validate_entry_path(good), good)

    def test_validate_handle_rejects_bad_identifiers_and_returns_good_ones(self) -> None:
        for bad_id in ("", "../x", "-flag", "a b", "a/b", "a..b", None, 12, "rem..bad", "-evil"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    ra.validate_handle(bad_id)
        for good_id in ("rem-1", "lane-a", "task-f-64"):
            with self.subTest(good_id=good_id):
                self.assertEqual(ra.validate_handle(good_id), good_id)


class TestTimeoutValidationAndBound(unittest.TestCase):
    def test_validate_timeout_rejects_bad_values_with_value_error(self) -> None:
        self.assertEqual(ra.MAX_TIMEOUT_S, 86400.0)
        bad_values = (
            10**400, -10**400, 1e300, ra.MAX_TIMEOUT_S + 1, 0, 0.0, -1, -0.5,
            True, False, float("nan"), float("inf"), float("-inf"), "5", None, [5], b"5",
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    ra.validate_timeout(bad)
                self.assertEqual(str(ctx.exception), "timeout must be a positive finite number")

    def test_validate_timeout_returns_float_for_valid_and_boundary_values(self) -> None:
        for good, expected in ((1, 1.0), (0.25, 0.25), (60, 60.0), (30, 30.0), (5.5, 5.5), (ra.MAX_TIMEOUT_S, 86400.0), (86400, 86400.0)):
            with self.subTest(good=good):
                out = ra.validate_timeout(good)
                self.assertIs(type(out), float)
                self.assertEqual(out, expected)

    def test_validate_timeout_custom_max_timeout_s(self) -> None:
        self.assertEqual(ra.validate_timeout(5, max_timeout_s=5), 5.0)
        self.assertEqual(ra.validate_timeout(2.5, max_timeout_s=10.0), 2.5)
        self.assertEqual(ra.validate_timeout(1e300, max_timeout_s=1e308), 1e300)
        for bad in (5.0001, 6, 10**400, ra.MAX_TIMEOUT_S):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ra.validate_timeout(bad, max_timeout_s=5)
        for bad_max in (0, -1, True, False, float("nan"), float("inf"), 10**400, "5", None):
            with self.subTest(bad_max=bad_max):
                with self.assertRaises(ValueError):
                    ra.validate_timeout(1, max_timeout_s=bad_max)


class TestWriteJson(unittest.TestCase):
    def test_exclusive_write_is_idempotent_and_has_one_concurrent_winner(self) -> None:
        with config_test_dir() as tmp:
            hdir = Path(tmp)
            path = hdir / "rem-idem-1.json"
            record = {"handle": "rem-idem-1", "state": "accepted"}
            self.assertTrue(ra._write_json(path, record, exclusive=True))
            self.assertFalse(ra._write_json(path, {"state": "unknown"}, exclusive=True))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), record)

            race = hdir / "rem-race-1.json"
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda i: ra._write_json(race, {"writer": i}, exclusive=True), range(16)))
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 15)
            self.assertEqual(json.loads(race.read_text(encoding="utf-8")), {"writer": results.index(True)})
            self.assertEqual(sorted(os.listdir(hdir)), ["rem-idem-1.json", "rem-race-1.json"])

    def test_plain_write_replaces_record_with_private_file(self) -> None:
        with config_test_dir() as tmp:
            hdir = Path(tmp)
            path = hdir / "rem-1.json"
            self.assertTrue(ra._write_json(path, {"state": "accepted"}))
            self.assertTrue(ra._write_json(path, {"state": "accepted", "watch_state": "needs_human"}))
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"state": "accepted", "watch_state": "needs_human"},
            )
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(os.listdir(hdir), ["rem-1.json"])

    def test_rejects_symlink_and_corrupt_record_and_cleans_up_after_failed_write(self) -> None:
        with config_test_dir() as tmp:
            hdir = Path(tmp)
            target = hdir / "rem-idem-1.json"
            ra._write_json(target, {"handle": "rem-idem-1"})
            bad_link = hdir / "rem-link.json"
            bad_link.symlink_to(target)
            for exclusive in (True, False):
                with self.subTest(exclusive=exclusive):
                    with self.assertRaises(ValueError):
                        ra._write_json(bad_link, {"handle": "rem-link", "state": "accepted"}, exclusive=exclusive)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"handle": "rem-idem-1"})

            corrupt = hdir / "rem-corrupt.json"
            corrupt.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ConfigFileError):
                ra._write_json(corrupt, {"handle": "rem-corrupt"}, exclusive=True)
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{corrupt")

            blocked = hdir / "rem-dir.json"
            blocked.mkdir()
            with self.assertRaises(OSError):
                ra._write_json(blocked, {"handle": "rem-dir"})
            self.assertEqual([n for n in os.listdir(hdir) if n.startswith(".tmp.")], [])


if __name__ == "__main__":
    unittest.main()
