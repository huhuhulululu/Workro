"""Regression tests for Wave 10 Card W10-2: micro-helper deduplication & v1.0.0 changelog polish.

Zero cross-test imports; Python 3.9+ stdlib only.
"""
from __future__ import annotations

import ast
import enum
import os
from pathlib import Path
import tempfile
import unittest

from workro import accept_core, ledger, orca_probe, slots, sys_io

REPO_ROOT = Path(__file__).resolve().parents[1]
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
SYS_IO_PATH = REPO_ROOT / "src" / "workro" / "sys_io.py"
ORCA_PROBE_PATH = REPO_ROOT / "src" / "workro" / "orca_probe.py"


class _SubInt(int):
    """Custom int subclass to verify exact-int semantics."""


class _SampleIntEnum(enum.IntEnum):
    ONE = 1


class SysIoMicroHelpersTests(unittest.TestCase):
    """Verify canonical sys_io.is_strict_int and sys_io.has_control_chars semantics."""

    def test_is_strict_int_accepts_exact_ints_and_rejects_bool_subclass_and_others(self) -> None:
        for exact in (0, 1, -1, 42, -999999, 10**20):
            with self.subTest(exact=exact):
                self.assertTrue(sys_io.is_strict_int(exact))

        rejected = (
            True,
            False,
            _SubInt(0),
            _SubInt(1),
            _SampleIntEnum.ONE,
            0.0,
            1.0,
            float("nan"),
            float("inf"),
            "0",
            "1",
            b"1",
            None,
            [1],
            (1,),
            object(),
        )
        for bad in rejected:
            with self.subTest(bad=bad, bad_type=type(bad).__name__):
                self.assertFalse(sys_io.is_strict_int(bad))

    def test_has_control_chars_matches_ascii_c0_and_del_exactly(self) -> None:
        for clean in ("", " ", "~", "abc-123_456:789", "\x80", "\u00e9", "\u2028"):
            with self.subTest(clean=repr(clean)):
                self.assertFalse(sys_io.has_control_chars(clean))

        for codepoint in (*range(0x00, 0x20), 0x7F):
            ch = chr(codepoint)
            with self.subTest(codepoint=hex(codepoint)):
                self.assertTrue(sys_io.has_control_chars(ch))
                self.assertTrue(sys_io.has_control_chars(f"prefix{ch}suffix"))

    def test_sys_io_exports_and_zero_internal_imports(self) -> None:
        for name in ("is_strict_int", "has_control_chars"):
            self.assertIn(name, sys_io.__all__)
            self.assertTrue(hasattr(sys_io, name))

        tree = ast.parse(SYS_IO_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name == "workro" or alias.name.startswith("workro."),
                        f"sys_io must stay zero-dep, found import {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "sys_io must not use relative imports")
                mod = node.module or ""
                self.assertFalse(
                    mod == "workro" or mod.startswith("workro."),
                    f"sys_io must stay zero-dep, found from {mod}",
                )

    def test_sys_io_internal_int_guards_reject_bool_and_int_subclass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w10-sysio-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            target = root / "sample.txt"
            sys_io.atomic_write_text(target, "hello\n")

            for bad_int in (True, False, _SubInt(1)):
                with self.subTest(bad_int=repr(bad_int)):
                    with self.assertRaises(ValueError):
                        sys_io.atomic_write_bytes("x.txt", b"a", dir_fd=bad_int)
                    with self.assertRaises(ValueError):
                        sys_io.read_regular_nofollow(target, max_bytes=bad_int)
                    with self.assertRaises(TypeError):
                        sys_io.reap_process_group(bad_int)


class CallerReExportAndParityTests(unittest.TestCase):
    """Verify private re-export identity and zero behavior change across callers."""

    def test_is_strict_int_reexport_identity_and_preserved_subclass_semantics(self) -> None:
        # accept_core originally enforced exact ``type(val) is int`` and unifies on sys_io.is_strict_int.
        self.assertTrue(hasattr(accept_core, "_is_strict_int"))
        self.assertIs(accept_core._is_strict_int, sys_io.is_strict_int)

        # ledger, slots, and orca_probe originally used ``isinstance(val, int) and not isinstance(val, bool)``
        # so they preserve IntEnum / int-subclass acceptance while rejecting bools.
        for mod in (ledger, slots, orca_probe):
            with self.subTest(module=mod.__name__):
                self.assertTrue(hasattr(mod, "_is_strict_int"))
                self.assertIsNot(mod._is_strict_int, sys_io.is_strict_int)
                self.assertTrue(mod._is_strict_int(0))
                self.assertTrue(mod._is_strict_int(42))
                self.assertTrue(mod._is_strict_int(_SubInt(1)))
                self.assertTrue(mod._is_strict_int(_SampleIntEnum.ONE))
                for bad in (True, False, 1.0, "1", None):
                    self.assertFalse(mod._is_strict_int(bad))

    def test_orca_probe_stays_standalone_without_sys_io_import(self) -> None:
        tree = ast.parse(ORCA_PROBE_PATH.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name == "workro" or alias.name.startswith("workro."),
                        f"orca_probe must stay standalone, found import {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(
                    node.level,
                    0,
                    "orca_probe must not use relative workro imports (deploy-host minimal package)",
                )
                mod = node.module or ""
                self.assertFalse(
                    mod == "workro" or mod.startswith("workro."),
                    f"orca_probe must stay standalone, found from {mod}",
                )

    def test_has_control_chars_reexport_identity_and_distinct_modules(self) -> None:
        for mod in (accept_core, slots):
            with self.subTest(module=mod.__name__):
                self.assertTrue(hasattr(mod, "_has_control_chars"))
                self.assertIs(mod._has_control_chars, sys_io.has_control_chars)

        self.assertIs(slots._CONTROL_CHAR_RE, sys_io._CONTROL_CHAR_RE)
        self.assertFalse(hasattr(orca_probe, "_has_control_chars"))
        self.assertEqual(orca_probe._CONTROL_CHAR_RE.pattern, sys_io._CONTROL_CHAR_RE.pattern)
        # ledger._CONTROL_CHAR_RE intentionally scans only NUL/CR/LF, not tabs.
        self.assertIsNot(ledger._CONTROL_CHAR_RE, sys_io._CONTROL_CHAR_RE)
        self.assertIsNone(ledger._CONTROL_CHAR_RE.search("a\tb"))
        self.assertIsNotNone(ledger._CONTROL_CHAR_RE.search("a\nb"))

    def test_reject_json_constant_preserves_exact_distinct_messages(self) -> None:
        with self.assertRaises(ValueError) as accept_ctx:
            accept_core._reject_json_constant("NaN")
        self.assertEqual(str(accept_ctx.exception), "non-standard JSON constant forbidden: 'NaN'")

        with self.assertRaises(ValueError) as slots_ctx:
            slots._reject_json_constant("NaN")
        self.assertEqual(str(slots_ctx.exception), "non-standard JSON constant: 'NaN'")

    def test_callers_enforce_strict_int_and_control_char_checks(self) -> None:
        # ledger: rejects bool, preserves IntEnum / int-subclass acceptance.
        for bad in (True, False):
            with self.assertRaises(ledger.LedgerError):
                ledger.validate_event({"type": "claim", "node": "n1", "attempt": bad})
        for ok in (_SubInt(1), _SampleIntEnum.ONE):
            validated = ledger.validate_event({"type": "claim", "node": "n1", "attempt": ok})
            self.assertEqual(validated["attempt"], 1)

        # orca_probe: standalone; rejects bool item and control chars in model, preserves IntEnum.
        sha = "a" * 40
        for bad in (True, False):
            with self.assertRaises(ValueError):
                orca_probe.build_worker_start_argv(
                    "orca",
                    repo_selector="id:proj_1",
                    agent="codex",
                    model="gpt-5.4",
                    spec_file="/tmp/spec.md",
                    base_sha=sha,
                    item=bad,
                )
        argv = orca_probe.build_worker_start_argv(
            "orca",
            repo_selector="id:proj_1",
            agent="codex",
            model="gpt-5.4",
            spec_file="/tmp/spec.md",
            base_sha=sha,
            item=_SampleIntEnum.ONE,
        )
        self.assertIn("--item", argv)
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                repo_selector="id:proj_1",
                agent="codex",
                model="gpt-5.4\x07",
                spec_file="/tmp/spec.md",
                base_sha=sha,
            )

        # slots: rejects bool total cap, preserves IntEnum/subclass, unifies control char check.
        for bad in (True, False):
            with self.assertRaises(slots.SlotError):
                slots._normalize_caps(slots.SlotCaps(total=bad))
        self.assertEqual(slots._normalize_caps(slots.SlotCaps(total=_SampleIntEnum.ONE)).total, 1)
        self.assertFalse(slots._is_canonical_token("lane\x1b[31m"))

        # accept_core: rejects control chars in push URL and drops bool/int-subclass ints.
        self.assertFalse(accept_core._is_valid_push_url("https://example.com/org/repo.git\x7f"))
        ev = accept_core._build_whitelisted_event(
            "reject",
            timestamp=100.0,
            reason="check",
            attempt=True,  # type: ignore[arg-type]
            exit_code=_SubInt(1),
        )
        self.assertNotIn("attempt", ev)
        self.assertNotIn("exit_code", ev)


class ChangelogReleasePolishTests(unittest.TestCase):
    """Verify CHANGELOG.md documents v1.0.0 release milestones cleanly."""

    def test_changelog_has_v1_0_0_section_and_key_release_highlights(self) -> None:
        self.assertTrue(CHANGELOG_PATH.is_file())
        text = CHANGELOG_PATH.read_text(encoding="utf-8")
        self.assertIn("Keep a Changelog", text)
        self.assertIn("## [1.0.0]", text)
        for token in (
            "workro.sys_io",
            "workro.secret_patterns",
            "codex_cloud",
            "agy_native_cloud",
            "remote-a",
            "merge-gate",
            "TMPDIR",
            "scripts/deploy-main.sh",
            "scripts/leak_scan.py",
        ):
            with self.subTest(token=token):
                self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
