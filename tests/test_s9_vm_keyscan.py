"""Tests for src/workro/vm_keyscan.py (VM writer minimal key leak scanner).

All fixtures use synthetic data inside a test-owned temporary directory
resolved with ``os.path.realpath``. Keys are planted fakes written to temp
0600 files. No test reads any path under the user's home directory, touches
the network, or starts a subprocess.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import pickle
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from workro import vm_keyscan
from workro.vm_keyscan import (
    CHUNK_SIZE,
    RESULT_FIELDS,
    STATUS_CLEAN,
    STATUS_ERROR,
    STATUS_HIT,
    ErrorClass,
    KeyScanError,
    KeyScanResult,
    audit_record,
    scan_for_key,
)

EXPECTED_FIELDS = ("status", "hit_count", "file_count", "error_class")
# Values from the module under test; read as attributes so that the N1-N4
# regressions still import (and fail for their own reason) on round 2.
MIN_KEY = 48
WINDOW = 24
WITHHELD = "KeyScanResult(withheld)"


def _synthetic_fake_key() -> str:
    """Build a synthetic, low-entropy fake key strictly for test fixtures."""
    return "-".join(("synth", "vm", "writer", "fixture", "0001", "deterministic", "scan", "bytes"))


def _letters_key() -> bytes:
    return ("synthLetters" + "OnlyKeyAbcXyzQrs" * 3).encode("ascii")


def _hex_key() -> bytes:
    return ("0123456789abcdef" + "fedcba9876543210" * 2).encode("ascii")


def _escape_key() -> bytes:
    # Bytes that repr()/ascii()/JSON render as escapes: control characters,
    # backslash, both quotes, DEL, a tab, and non-UTF-8 high bytes. Not valid
    # UTF-8, so it cannot be a file name on macOS (APFS refuses it).
    return b"\x01synth\x1b\\esc'\"\x7f\t\xff\x80tail-padding" + b"-more-padding-for-scan"


def _escape_name_key() -> bytes:
    # Escaped by repr() as well, but valid UTF-8 (U+0080 and U+00FF as two-byte
    # sequences), so it can be planted in file and directory names everywhere.
    return b"\x01synth\x1b\\esc'\"\x7f\t\xc3\xbf\xc2\x80tail-padding" + b"-more-padding-for-scan"


def _fs_accepts_name(directory: str, name: bytes) -> bool:
    probe = os.path.join(os.fsencode(directory), b"probe-" + name)
    try:
        with open(probe, "wb"):
            pass
    except OSError:
        return False
    os.unlink(probe)
    return True


def _key_forms(key_bytes: bytes):
    """Every byte form in which the key could surface in rendered text."""
    forms = {key_bytes, repr(key_bytes)[2:-1].encode("ascii")}
    for text in (
        key_bytes.decode("latin-1"),
        key_bytes.decode("utf-8", "surrogateescape"),
    ):
        forms.add(ascii(text)[1:-1].encode("ascii"))
        forms.add(repr(text)[1:-1].encode("utf-8", "surrogateescape"))
        forms.add(json.dumps(text)[1:-1].encode("ascii"))
    return forms


class _KeyscanTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9-keyscan-")
        # Register tempdir cleanup first so LIFO addCleanup restores chmods
        # before TemporaryDirectory.cleanup() runs (critical on Python 3.9).
        self.addCleanup(self._td.cleanup)
        self.root = os.path.realpath(self._td.name)
        self.home_dir = os.path.join(self.root, "home")
        self.tmp_dir = os.path.join(self.root, "tmp")
        self.key_dir = os.path.join(self.root, "keys")
        self.scan_root = os.path.join(self.root, "artifacts")
        self.outside_dir = os.path.join(self.root, "outside")
        for directory in (
            self.home_dir,
            self.tmp_dir,
            self.key_dir,
            self.scan_root,
            self.outside_dir,
        ):
            os.makedirs(directory, mode=0o700)

        env_patch = mock.patch.dict(
            os.environ,
            {"HOME": self.home_dir, "TMPDIR": self.tmp_dir},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.fake_key = _synthetic_fake_key()
        self.fake_key_bytes = self.fake_key.encode("utf-8")
        self.key_file = self._write_key_file(
            "gateway.key", self.fake_key_bytes + b"\n", 0o600
        )

    def _restore_mode(self, path, mode: int) -> None:
        try:
            if os.path.lexists(path):
                os.chmod(path, mode)
        except OSError:
            pass

    def _write_key_file(self, name, data: bytes, mode: int = 0o600) -> str:
        path = os.path.join(os.fsencode(self.key_dir), os.fsencode(name))
        with open(path, "wb") as fh:
            fh.write(data)
        os.chmod(path, mode)
        self.addCleanup(self._restore_mode, path, 0o600)
        return os.fsdecode(path)

    def _write_file(self, base_dir, rel_path, data: bytes) -> str:
        full_path = os.path.join(os.fsencode(base_dir), os.fsencode(rel_path))
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as fh:
            fh.write(data)
        return os.fsdecode(full_path)

    def _lock_file(self, path: str) -> None:
        os.chmod(path, 0o000)
        self.addCleanup(self._restore_mode, path, 0o600)

    def _assert_fixed_result(self, res: KeyScanResult) -> None:
        self.assertIsInstance(res, KeyScanResult)
        renderings = {repr(res), str(res), audit_record(res)}
        if renderings != {WITHHELD}:
            self.assertEqual(str(res), repr(res))
            self.assertTrue(repr(res).startswith("KeyScanResult(status="))
            self.assertEqual(set(json.loads(audit_record(res))), set(EXPECTED_FIELDS))
        self.assertIn(res.status, (STATUS_CLEAN, STATUS_HIT, STATUS_ERROR))
        self.assertIs(type(res.hit_count), int)
        self.assertIs(type(res.file_count), int)
        if res.status == STATUS_ERROR:
            self.assertIsInstance(res.error_class, ErrorClass)
        else:
            self.assertIsNone(res.error_class)

    def _assert_no_key_anywhere(self, res: KeyScanResult, key_bytes: bytes) -> None:
        self._assert_fixed_result(res)
        renderings = (repr(res), str(res), ascii(res), audit_record(res))
        for text in renderings:
            encoded = text.encode("utf-8", "surrogateescape")
            for form in _key_forms(key_bytes):
                self.assertNotIn(form, encoded)
        for name in EXPECTED_FIELDS:
            value = getattr(res, name)
            for text in (str(value), repr(value)):
                for form in _key_forms(key_bytes):
                    self.assertNotIn(form, text.encode("utf-8", "surrogateescape"))


class TestVmKeyscanAcceptance(_KeyscanTestBase):
    # M1: for every status and every error_class, repr, str and the audit
    # helper output never contain the planted key, for letter, hex and
    # escaped-byte keys, with the key also planted in file names, directory
    # names and as the key file path's basename.
    def test_m1_no_rendering_carries_key(self) -> None:
        keys = [
            ("letters", _letters_key()),
            ("hex", _hex_key()),
            ("escape", _escape_name_key()),
        ]
        # Raw non-UTF-8 bytes go into names only where the filesystem allows
        # it (Linux); they are always planted in contents below.
        if _fs_accepts_name(self.tmp_dir, _escape_key()):
            keys.append(("escape-raw", _escape_key()))
        for label, key_bytes in keys:
            with self.subTest(key=label):
                self._check_key_never_rendered(label, key_bytes)
        with self.subTest(key="escape-raw-contents"):
            self._check_contents_only_key_never_rendered(_escape_key())

    def _check_contents_only_key_never_rendered(self, key_bytes: bytes) -> None:
        case = os.path.join(self.root, "m1-raw-contents")
        key_path = self._write_key_file("raw-contents.key", key_bytes + b"\n")
        tree = os.path.join(case, "tree")
        self._write_file(tree, "clean.txt", b"clean\n")
        self._write_file(tree, "body.log", b"x=" + key_bytes + b"\n")
        hit_res = scan_for_key(key_path, [tree])
        self.assertEqual(hit_res.status, STATUS_HIT)
        self.assertEqual((hit_res.hit_count, hit_res.file_count), (1, 2))
        clean_dir = os.path.join(case, "clean")
        self._write_file(clean_dir, "ok.txt", b"ok\n")
        clean_res = scan_for_key(key_path, [clean_dir])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self._lock_file(self._write_file(tree, "zz-locked", b"clean\n"))
        err_res = scan_for_key(key_path, [tree])
        self.assertEqual(err_res.error_class, ErrorClass.UNREADABLE_FILE)
        self.assertEqual(err_res.hit_count, 1)
        loose = self._write_key_file("raw-loose.key", key_bytes, 0o644)
        link = os.path.join(self.key_dir, "raw-link.key")
        os.symlink(key_path, link)
        key_errs = (
            (scan_for_key(loose, [clean_dir]), ErrorClass.KEY_FILE_PERMISSIONS),
            (scan_for_key(link, [clean_dir]), ErrorClass.KEY_FILE_SYMLINK),
        )
        for res, expected in key_errs:
            self.assertEqual(res.error_class, expected)
        for res in (hit_res, clean_res, err_res) + tuple(r for r, _ in key_errs):
            self._assert_no_key_anywhere(res, key_bytes)
        for member in ErrorClass:
            self._assert_no_key_anywhere(
                KeyScanResult(STATUS_ERROR, 1, 7, member), key_bytes
            )

    def _check_key_never_rendered(self, label: str, key_bytes: bytes) -> None:
        case = os.path.join(self.root, f"m1-{label}")
        os.makedirs(case)
        # Key file whose basename holds the key.
        key_name = key_bytes + b".key"
        key_path = self._write_key_file(key_name, key_bytes + b"\n", 0o600)

        tree = os.path.join(case, "tree")
        self._write_file(tree, "clean.txt", b"clean\n")
        self._write_file(tree, b"body.log", b"x=" + key_bytes + b"\n")
        self._write_file(tree, b"f-" + key_bytes + b".log", b"clean name body\n")
        self._write_file(
            tree, os.path.join(b"d-" + key_bytes, b"inner.txt"), b"clean\n"
        )
        seen_status = set()

        hit_res = scan_for_key(key_path, [tree])
        self.assertEqual(hit_res.status, STATUS_HIT)
        self.assertEqual(hit_res.hit_count, 3)
        self.assertEqual(hit_res.file_count, 4)
        direct = self._write_file(case, b"direct-" + key_bytes, b"clean\n")
        direct_res = scan_for_key(key_path, [direct])
        self.assertEqual(direct_res.status, STATUS_HIT)
        self.assertEqual(direct_res.hit_count, 1)

        clean_dir = os.path.join(case, "clean")
        self._write_file(clean_dir, "ok.txt", b"ok\n")
        clean_res = scan_for_key(key_path, [clean_dir])
        self.assertEqual(clean_res.status, STATUS_CLEAN)

        locked = self._write_file(tree, b"zz-" + key_bytes + b"-locked", b"clean\n")
        self._lock_file(locked)
        err_res = scan_for_key(key_path, [tree])
        self.assertEqual(err_res.status, STATUS_ERROR)
        self.assertEqual(err_res.error_class, ErrorClass.UNREADABLE_FILE)
        self.assertEqual(err_res.hit_count, 4)

        loose = self._write_key_file(
            b"loose-" + key_bytes, key_bytes + b"\n", 0o644
        )
        empty = self._write_key_file(b"empty-" + key_bytes, b"", 0o600)
        link = os.path.join(self.key_dir, os.fsdecode(b"link-" + key_bytes))
        os.symlink(key_path, link)
        key_err_results = (
            (scan_for_key(loose, [clean_dir]), ErrorClass.KEY_FILE_PERMISSIONS),
            (scan_for_key(empty, [clean_dir]), ErrorClass.KEY_FILE_EMPTY),
            (scan_for_key(link, [clean_dir]), ErrorClass.KEY_FILE_SYMLINK),
            (
                scan_for_key(os.path.join(case, os.fsdecode(key_bytes)), [clean_dir]),
                ErrorClass.KEY_FILE_UNREADABLE,
            ),
        )
        missing_target = os.path.join(case, os.fsdecode(b"missing-" + key_bytes))
        walk_res = scan_for_key(key_path, [missing_target])
        self.assertEqual(walk_res.error_class, ErrorClass.WALK_ERROR)

        scanned = [hit_res, direct_res, clean_res, err_res, walk_res]
        for res, expected in key_err_results:
            self.assertEqual(res.status, STATUS_ERROR)
            self.assertEqual(res.error_class, expected)
            scanned.append(res)
        for res in scanned:
            seen_status.add(res.status)
            self._assert_no_key_anywhere(res, key_bytes)
        self.assertEqual(seen_status, {STATUS_CLEAN, STATUS_HIT, STATUS_ERROR})

        # Every error_class (and every status) rendered via a direct result.
        constructed = [
            KeyScanResult(STATUS_CLEAN, 0, 7),
            KeyScanResult(STATUS_HIT, 2, 7),
        ]
        constructed.extend(
            KeyScanResult(STATUS_ERROR, 1, 7, member) for member in ErrorClass
        )
        self.assertEqual(
            {res.error_class for res in constructed if res.error_class},
            set(ErrorClass),
        )
        for res in constructed:
            self._assert_no_key_anywhere(res, key_bytes)

        # Exceptions raised out of the module carry only an error_class.
        with self.assertRaises(KeyScanError) as ctx:
            audit_record(key_bytes)  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.error_class, ErrorClass.INVALID_RESULT)
        self.assertEqual(ctx.exception.args, ("invalid_result",))
        self.assertIsNone(ctx.exception.__context__)

    # Too-short keys: a key shorter than MIN_KEY_BYTES is refused before any
    # target is read, whatever its content; the scan never raises.
    def test_m1_too_short_key_is_refused_before_scanning(self) -> None:
        self.assertEqual(vm_keyscan.MIN_KEY_BYTES, MIN_KEY)
        self.assertEqual(vm_keyscan.WITHHELD_RENDERING, WITHHELD)
        self.assertLess(len(WITHHELD), MIN_KEY)
        self.assertFalse(hasattr(ErrorClass, "KEY_IN_OUTPUT_VOCABULARY"))
        tree = os.path.join(self.root, "m1-short")
        self._lock_file(self._write_file(tree, "zz-locked", b"clean\n"))
        for short in (b"Q", b"o", b"1234", b"symlink", b"x" * (WINDOW - 1), b"x" * (MIN_KEY - 1)):
            with self.subTest(key=short):
                self._write_file(tree, "a-hit.log", b"k=" + short + b"\n")
                key_path = self._write_key_file(b"short-key", short + b"\n")
                res = scan_for_key(key_path, [tree])
                self.assertIsInstance(res, KeyScanResult)
                self.assertEqual(res.status, STATUS_ERROR)
                self.assertEqual(res.error_class, ErrorClass.KEY_TOO_SHORT)
                self.assertEqual((res.hit_count, res.file_count), (0, 0))
        # Exactly MIN_KEY_BYTES is accepted.
        exact = b"y" * MIN_KEY
        key_path = self._write_key_file(b"exact-key", exact + b"\n")
        hit_dir = os.path.join(self.root, "m1-exact")
        self._write_file(hit_dir, "a.log", b"k=" + exact + b"\n")
        res = scan_for_key(key_path, [hit_dir])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

    # E1: keep the leading space in the first 24-byte window of an accepted key.
    def test_e1_leading_space_24_byte_key_hits(self) -> None:
        raw_key = b" " + (b"Z" * 23) + (b"Y" * 24)
        self.assertEqual(len(raw_key), MIN_KEY)
        with vm_keyscan._KeyMatcher(raw_key) as matcher:
            self.assertTrue(matcher.matches(raw_key[:WINDOW]))
            self.assertFalse(matcher.matches(raw_key[1:WINDOW]))
        key_path = self._write_key_file("e1-leading-space.key", raw_key, 0o600)
        tree = os.path.join(self.root, "e1-tree")
        self._write_file(tree, "artifact.bin", raw_key)
        res = scan_for_key(key_path, [tree])
        self.assertEqual(
            (res.status, res.hit_count, res.file_count, res.error_class),
            (STATUS_HIT, 1, 1, None),
        )
        self.assertFalse(hasattr(vm_keyscan, "_KEY_WHITESPACE"))
        # Leading space is part of the key: 23 Z bytes alone must not hit.
        no_space_tree = os.path.join(self.root, "e1-no-space")
        self._write_file(no_space_tree, "artifact.bin", b"Z" * 23)
        clean_res = scan_for_key(key_path, [no_space_tree])
        self.assertEqual(
            (clean_res.status, clean_res.hit_count, clean_res.file_count, clean_res.error_class),
            (STATUS_CLEAN, 0, 1, None),
        )
        # Only a single trailing LF or CRLF is removed; trailing spaces and
        # extra newlines stay part of the key.
        crlf_key_path = self._write_key_file("e1-crlf.key", raw_key + b"\r\n", 0o600)
        crlf_res = scan_for_key(crlf_key_path, [tree])
        self.assertEqual(
            (crlf_res.status, crlf_res.hit_count, crlf_res.file_count, crlf_res.error_class),
            (STATUS_HIT, 1, 1, None),
        )
        trailing_space_key = (b"Z" * (MIN_KEY - 1)) + b" "
        ts_key_path = self._write_key_file("e1-trailing-space.key", trailing_space_key, 0o600)
        ts_tree = os.path.join(self.root, "e1-trailing-space")
        self._write_file(ts_tree, "artifact.bin", trailing_space_key)
        ts_res = scan_for_key(ts_key_path, [ts_tree])
        self.assertEqual(
            (ts_res.status, ts_res.hit_count, ts_res.file_count, ts_res.error_class),
            (STATUS_HIT, 1, 1, None),
        )
        bare_cr_key = (b"Z" * (MIN_KEY - 1)) + b"\r"
        cr_key_path = self._write_key_file("e1-bare-cr.key", bare_cr_key, 0o600)
        cr_tree = os.path.join(self.root, "e1-bare-cr")
        self._write_file(cr_tree, "artifact.bin", bare_cr_key)
        cr_res = scan_for_key(cr_key_path, [cr_tree])
        self.assertEqual(
            (cr_res.status, cr_res.hit_count, cr_res.file_count, cr_res.error_class),
            (STATUS_HIT, 1, 1, None),
        )
        double_nl_path = self._write_key_file("e1-double-nl.key", b"\n\n", 0o600)
        double_nl_res = scan_for_key(double_nl_path, [tree])
        self.assertEqual(double_nl_res.error_class, ErrorClass.KEY_TOO_SHORT)
        crlf_empty_path = self._write_key_file("e1-crlf-empty.key", b"\r\n", 0o600)
        crlf_empty_res = scan_for_key(crlf_empty_path, [tree])
        self.assertEqual(crlf_empty_res.error_class, ErrorClass.KEY_FILE_EMPTY)

    # E2: two different refused short keys give byte-identical repr, str and
    # audit_record, and the KEY_TOO_SHORT path reads no key bytes into any
    # rendering.
    def test_e2_refused_short_keys_identical_output_without_reading_key(self) -> None:
        self._write_file(self.scan_root, "ok.txt", b"ok\n")
        short_keys = (
            b"Q",
            b"zzzzzz",
            b"status",
            b"error",
            b"key_too_short",
            b"KeyScanResult",
            b"x" * (WINDOW - 1),
            b"x" * (MIN_KEY - 1),
        )
        rendered = []
        with mock.patch.object(
            vm_keyscan,
            "_withhold_if_rendered",
            wraps=vm_keyscan._withhold_if_rendered,
        ) as withhold_spy:
            for idx, short in enumerate(short_keys):
                key_path = self._write_key_file(f"e2-short-{idx}.key", short, 0o600)
                res = scan_for_key(key_path, [self.scan_root])
                self.assertEqual(res.status, STATUS_ERROR)
                self.assertEqual(res.error_class, ErrorClass.KEY_TOO_SHORT)
                self.assertEqual((res.hit_count, res.file_count), (0, 0))
                rendered.append(
                    (
                        repr(res).encode("utf-8"),
                        str(res).encode("utf-8"),
                        audit_record(res).encode("utf-8"),
                    )
                )
            withhold_spy.assert_not_called()
        expected = KeyScanResult(STATUS_ERROR, 0, 0, ErrorClass.KEY_TOO_SHORT)
        expected_bytes = (
            repr(expected).encode("utf-8"),
            str(expected).encode("utf-8"),
            audit_record(expected).encode("utf-8"),
        )
        for short, output in zip(short_keys, rendered):
            self.assertEqual(output, rendered[0], msg=short)
            self.assertEqual(output, expected_bytes, msg=short)

    # N1 (round 2 review): a key equal to an error class value, or to the
    # fixed text around one, is scanned and never rendered.
    def test_n1_key_equal_to_error_class_text_is_never_rendered(self) -> None:
        tree = os.path.join(self.root, "n1")
        fifo_dir = os.path.join(tree, "fifo")
        os.makedirs(fifo_dir)
        os.mkfifo(os.path.join(fifo_dir, "pipe.fifo"), 0o600)
        keys = [b"hit_count=1, file_count=1, error_class='key_in_output_vocabulary')"]
        for member in ErrorClass:
            count = 1 if member == ErrorClass.NON_REGULAR_ENTRY else 0
            rendered = KeyScanResult(STATUS_ERROR, count, count, member)
            keys.append(repr(rendered).encode("ascii")[-MIN_KEY:])
            keys.append(audit_record(rendered).encode("ascii")[1:1 + MIN_KEY])
        for key in keys:
            with self.subTest(key=key):
                self.assertGreaterEqual(len(key), MIN_KEY)
                key_path = self._write_key_file(b"n1-key", key + b"\n")
                hit_dir = os.path.join(tree, "hit")
                self._write_file(hit_dir, "a.log", b"k=" + key + b"\n")
                self._write_file(fifo_dir, "a.log", b"k=" + key + b"\n")
                hit = scan_for_key(key_path, [hit_dir])
                self._assert_no_key_anywhere(hit, key)
                self.assertEqual((hit.status, hit.hit_count), (STATUS_HIT, 1))
                results = [
                    hit,
                    scan_for_key(key_path, [os.path.join(tree, "absent")]),
                    scan_for_key(key_path, [fifo_dir]),
                    scan_for_key(key_path, []),
                ]
                self.assertEqual(
                    [r.error_class for r in results],
                    [
                        None,
                        ErrorClass.WALK_ERROR,
                        ErrorClass.NON_REGULAR_ENTRY,
                        ErrorClass.INVALID_PATHS,
                    ],
                )
                for res in results:
                    self._assert_no_key_anywhere(res, key)

    # N2 (round 2 review): a group readable key file whose key equals the
    # KEY_FILE_PERMISSIONS value gives that class without rendering the key.
    def test_n2_permissions_value_key_in_0640_file_is_not_rendered(self) -> None:
        self._write_file(self.scan_root, "ok.txt", b"ok\n")
        for key in (
            ErrorClass.KEY_FILE_PERMISSIONS.value.encode("ascii"),
            b"error_class='key_file_permissions')",
        ):
            for mode in (0o640, 0o604, 0o644):
                with self.subTest(key=key, mode=oct(mode)):
                    key_path = self._write_key_file(b"n2-key", key + b"\n", mode)
                    res = scan_for_key(key_path, [self.scan_root])
                    self.assertEqual(res.status, STATUS_ERROR)
                    self.assertEqual(res.error_class, ErrorClass.KEY_FILE_PERMISSIONS)
                    self.assertEqual((res.hit_count, res.file_count), (0, 0))
                    for text in (repr(res), str(res), ascii(res), audit_record(res)):
                        self.assertNotIn(key, text.encode("ascii"))
                    if len(key) >= WINDOW:
                        # A shorter key equals the error_class value itself,
                        # which the field must still hold.
                        self._assert_no_key_anywhere(res, key)

    # N3 (round 2 review): a digit-only key of adequate length scans as is.
    def test_n3_digit_only_key_scans_normally(self) -> None:
        key = "".join(str(index % 10) for index in range(MIN_KEY)).encode("ascii")
        key_path = self._write_key_file(b"n3-key", key + b"\n")
        hit_dir = os.path.join(self.root, "n3-hit")
        self._write_file(hit_dir, "a.log", b"k=" + key + b"\n")
        self._write_file(hit_dir, "b.log", b"k=0\n")
        res = scan_for_key(key_path, [hit_dir])
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual((res.hit_count, res.file_count), (1, 2))
        self.assertIsNone(res.error_class)
        clean_dir = os.path.join(self.root, "n3-clean")
        self._write_file(clean_dir, "a.log", b"k=" + key[:WINDOW - 1] + b"\n")
        res = scan_for_key(key_path, [clean_dir])
        self.assertEqual((res.status, res.file_count), (STATUS_CLEAN, 1))
        self._assert_no_key_anywhere(res, key)
        # F1: a 24-byte-or-longer contiguous prefix hits.
        window_dir = os.path.join(self.root, "n3-window-hit")
        self._write_file(window_dir, "a.log", b"k=" + key[:31] + b"\n")
        win_res = scan_for_key(key_path, [window_dir])
        self.assertEqual((win_res.status, win_res.hit_count), (STATUS_HIT, 1))
        self._assert_no_key_anywhere(win_res, key)

    # N4 (round 2 review): out-of-range counts are refused in the constructor
    # with the module's own error; rendering a valid result never raises.
    def test_n4_out_of_range_counts_refused_by_constructor(self) -> None:
        for label, bad in (("huge", 10**5000), ("max+1", 10**12 + 1), ("neg", -1)):
            for field in ("hit_count", "file_count"):
                with self.subTest(field=field, value=label):
                    kwargs = {"status": STATUS_HIT, "hit_count": 1, field: bad}
                    with self.assertRaises(KeyScanError) as ctx:
                        KeyScanResult(**kwargs)
                    self.assertEqual(ctx.exception.error_class, ErrorClass.INVALID_RESULT)
                    self.assertEqual(ctx.exception.args, ("invalid_result",))
                    self.assertIsNone(ctx.exception.__context__)
        top = vm_keyscan.MAX_COUNT
        self.assertEqual(top, 10**12)
        res = KeyScanResult(STATUS_ERROR, top, top, ErrorClass.WALK_ERROR)
        self.assertIn(str(top), repr(res))
        self.assertEqual(json.loads(audit_record(res))["file_count"], top)

    # Property: every fixed word of the module (identifiers, literals and the
    # rendered text around them) used as an accepted key - padded to
    # MIN_KEY_BYTES or as a MIN_KEY_BYTES window of the rendering holding it -
    # never appears in repr, str or audit output; shorter words are refused as
    # KEY_TOO_SHORT with byte-identical repr, str and audit_record.
    def test_m1_property_module_words_as_key_never_rendered(self) -> None:
        source = Path(vm_keyscan.__file__).read_text(encoding="utf-8")
        words = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", source))
        words.update(member.value for member in ErrorClass)
        words.update(member.name for member in ErrorClass)
        words.update((STATUS_CLEAN, STATUS_HIT, STATUS_ERROR, WITHHELD))

        cases = self._property_cases()
        renderings = set()
        for _, expected, _ in cases:
            if expected is not None:
                renderings.update((repr(expected), audit_record(expected)))
        renderings.add(WITHHELD)
        for text in list(renderings):
            words.update(re.findall(r"\w+|[^\w\s]+", text))

        keys = set()
        padded = set()
        short_words = set()
        for word in sorted(words):
            raw = word.encode("ascii")
            if len(raw) < MIN_KEY:
                short_words.add(raw)
                padded.add(raw + b"#" * (MIN_KEY - len(raw)))
            else:
                keys.add(raw)
            for text in renderings:
                keys.update(self._windows(text.encode("ascii"), raw))
        windows_in_output = [k for k in keys if any(k in t.encode() for t in renderings)]
        self.assertGreater(len(windows_in_output), 100)

        # Keys that occur in some rendering, and long words, go through every
        # case; '#'-padded short words (no rendering holds '#') go through a
        # hit, an error and a refused key file.
        padded -= keys
        padded_cases = [c for c in cases if c[0] in ("hit", "walk", "loose")]
        for key in sorted(keys):
            self.assertGreaterEqual(len(key), MIN_KEY)
            self._check_property_key(key, cases)
        for key in sorted(padded):
            self.assertEqual(len(key), MIN_KEY)
            self._check_property_key(key, padded_cases)
        normal = KeyScanResult(STATUS_ERROR, 0, 0, ErrorClass.KEY_TOO_SHORT)
        expected_short_bytes = (
            repr(normal).encode("utf-8"),
            str(normal).encode("utf-8"),
            audit_record(normal).encode("utf-8"),
        )
        first_short_bytes = None
        for key in sorted(short_words):
            key_path = self._write_key_file(b"prop-key", key + b"\n")
            res = scan_for_key(key_path, [self._prop_hit])
            self.assertEqual(res.error_class, ErrorClass.KEY_TOO_SHORT, msg=key)
            self.assertEqual((res.hit_count, res.file_count), (0, 0))
            actual_bytes = (
                repr(res).encode("utf-8"),
                str(res).encode("utf-8"),
                audit_record(res).encode("utf-8"),
            )
            if first_short_bytes is None:
                first_short_bytes = actual_bytes
            self.assertEqual(actual_bytes, first_short_bytes, msg=key)
            self.assertEqual(actual_bytes, expected_short_bytes, msg=key)

    @staticmethod
    def _windows(text: bytes, word: bytes):
        size = max(MIN_KEY, len(word))
        found = set()
        start = text.find(word)
        while start != -1:
            low = max(0, start + len(word) - size)
            high = min(start, len(text) - size)
            for begin in {low, high, (low + high) // 2}:
                if 0 <= begin <= len(text) - size:
                    window = text[begin:begin + size]
                    if window == window.strip():
                        found.add(window)
            start = text.find(word, start + 1)
        return found

    def _property_cases(self):
        base = os.path.join(self.root, "prop")
        self._prop_hit = os.path.join(base, "hit")
        self._prop_clean = os.path.join(base, "clean")
        self._prop_locked = os.path.join(base, "locked")
        self._prop_fifo = os.path.join(base, "fifo")
        self._write_file(self._prop_clean, "ok.txt", b"ok\n")
        self._lock_file(self._write_file(self._prop_locked, "zz-locked", b"x\n"))
        os.makedirs(self._prop_fifo)
        os.mkfifo(os.path.join(self._prop_fifo, "pipe.fifo"), 0o600)
        err = STATUS_ERROR
        return [
            ("hit", KeyScanResult(STATUS_HIT, 1, 1), [self._prop_hit]),
            ("clean", KeyScanResult(STATUS_CLEAN, 0, 1), [self._prop_clean]),
            (
                "walk",
                KeyScanResult(err, 0, 0, ErrorClass.WALK_ERROR),
                [os.path.join(base, "absent")],
            ),
            (
                "unreadable",
                KeyScanResult(err, 1, 2, ErrorClass.UNREADABLE_FILE),
                [self._prop_locked],
            ),
            (
                "fifo",
                KeyScanResult(err, 1, 1, ErrorClass.NON_REGULAR_ENTRY),
                [self._prop_fifo],
            ),
            ("paths", KeyScanResult(err, 0, 0, ErrorClass.INVALID_PATHS), []),
            ("loose", None, [self._prop_clean]),
            ("internal", None, [self._prop_clean]),
            ("too-short", KeyScanResult(err, 0, 0, ErrorClass.KEY_TOO_SHORT), None),
        ]

    def _check_property_key(self, key: bytes, cases) -> None:
        body = b"k=" + key + b"\n"
        for directory in (self._prop_hit, self._prop_locked, self._prop_fifo):
            self._write_file(directory, "a-hit.log", body)
        key_path = self._write_key_file(b"prop-key", key + b"\n")
        for label, expected, targets in cases:
            if targets is None:
                continue
            if label == "loose":
                loose = self._write_key_file(b"prop-loose", key + b"\n", 0o640)
                res = scan_for_key(loose, targets)
                expected_class = ErrorClass.KEY_FILE_PERMISSIONS
            elif label == "internal":
                with mock.patch.object(
                    vm_keyscan, "_scan_target", side_effect=OSError(5, key)
                ):
                    res = scan_for_key(key_path, targets)
                expected_class = ErrorClass.INTERNAL_ERROR
            else:
                res = scan_for_key(key_path, targets)
                expected_class = None
            if expected is None:
                self.assertEqual(res.error_class, expected_class, msg=(label, key))
                self.assertEqual((res.hit_count, res.file_count), (0, 0))
                self.assertEqual(repr(res), WITHHELD)
            else:
                self.assertEqual(res, expected, msg=(label, key))
                normal = (repr(expected), audit_record(expected))
                if any(key in text.encode("ascii") for text in normal):
                    self.assertEqual(
                        {repr(res), str(res), audit_record(res)}, {WITHHELD}
                    )
                else:
                    self.assertEqual(
                        (repr(res), audit_record(res)), normal, msg=(label, key)
                    )
            for text in (repr(res), str(res), audit_record(res)):
                self.assertNotIn(key, text.encode("ascii"), msg=(label, key))
            self._assert_no_key_anywhere(res, key)

    # M1 (internal failure): an unexpected exception inside the scan whose
    # text carries the key never escapes; the result is a fixed error.
    def test_m1_internal_exception_is_fixed_error(self) -> None:
        self._write_file(self.scan_root, "ok.txt", b"ok\n")

        def _boom(*args, **kwargs):
            raise OSError(5, self.fake_key, self.fake_key)

        with mock.patch.object(vm_keyscan, "_scan_target", side_effect=_boom):
            res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(res.status, STATUS_ERROR)
        self.assertEqual(res.error_class, ErrorClass.INTERNAL_ERROR)
        self._assert_no_key_anywhere(res, self.fake_key_bytes)

    # M2: the result exposes exactly the fixed fields.
    def test_m2_result_exposes_only_fixed_fields(self) -> None:
        self.assertEqual(RESULT_FIELDS, EXPECTED_FIELDS)
        self.assertEqual(KeyScanResult.__slots__, EXPECTED_FIELDS)
        hit_dir = os.path.join(self.root, "m2-hit")
        self._write_file(hit_dir, "a.log", b"k=" + self.fake_key_bytes + b"\n")
        self._write_file(self.scan_root, "ok.txt", b"ok\n")
        results = (
            scan_for_key(self.key_file, [self.scan_root]),
            scan_for_key(self.key_file, [hit_dir]),
            scan_for_key(self.key_file, [os.path.join(self.root, "absent")]),
            scan_for_key(os.path.join(self.key_dir, "absent.key"), [hit_dir]),
        )
        self.assertEqual(
            [res.status for res in results],
            [STATUS_CLEAN, STATUS_HIT, STATUS_ERROR, STATUS_ERROR],
        )
        for res in results:
            self.assertFalse(hasattr(res, "__dict__"))
            public = {name for name in dir(res) if not name.startswith("_")}
            self.assertEqual(public, set(EXPECTED_FIELDS))
            for name in ("hits", "error", "names", "paths", "run_id"):
                self.assertFalse(hasattr(res, name), msg=name)
            with self.assertRaises(KeyScanError):
                res.extra = "x"  # type: ignore[attr-defined]
            with self.assertRaises(KeyScanError):
                res.status = STATUS_CLEAN  # type: ignore[misc]
            with self.assertRaises(KeyScanError):
                del res.hit_count
            self.assertEqual(copy.copy(res), res)
            self.assertEqual(pickle.loads(pickle.dumps(res)), res)
            self.assertEqual(repr(copy.copy(res)), repr(res))
            self.assertEqual(repr(pickle.loads(pickle.dumps(res))), repr(res))
            if res is results[3]:
                # Key file refused before its key was read: always withheld.
                self.assertEqual(
                    {repr(res), str(res), audit_record(res)}, {WITHHELD}
                )
                continue
            self.assertIs(type(res), KeyScanResult)
            self.assertEqual(
                repr(res),
                "KeyScanResult(status={!r}, hit_count={}, file_count={}, "
                "error_class={!r})".format(
                    res.status,
                    res.hit_count,
                    res.file_count,
                    res.error_class.value if res.error_class else None,
                ),
            )
            self.assertEqual(str(res), repr(res))
            parsed = json.loads(audit_record(res))
            self.assertEqual(set(parsed), set(EXPECTED_FIELDS))
            self.assertEqual(parsed["status"], res.status)
            self.assertEqual(parsed["hit_count"], res.hit_count)
            self.assertEqual(parsed["file_count"], res.file_count)
        self.assertEqual(results[0].file_count, 1)
        self.assertEqual(results[1].hit_count, 1)
        self.assertEqual(results[2].error_class, ErrorClass.WALK_ERROR)
        self.assertEqual(results[3].error_class, ErrorClass.KEY_FILE_UNREADABLE)
        self.assertEqual(
            json.loads(audit_record(results[2]))["error_class"], "walk_error"
        )

        # The constructor accepts only fixed-vocabulary, consistent values.
        for bad in (
            dict(status="bogus"),
            dict(status=STATUS_CLEAN, hit_count=1),
            dict(status=STATUS_HIT, hit_count=0),
            dict(status=STATUS_HIT, hit_count=True),
            dict(status=STATUS_CLEAN, file_count=-1),
            dict(status=STATUS_CLEAN, file_count=10**12 + 1),
            dict(status=STATUS_HIT, hit_count=10**5000),
            dict(status=STATUS_ERROR),
            dict(status=STATUS_CLEAN, error_class=ErrorClass.WALK_ERROR),
            dict(status=STATUS_ERROR, error_class="free text"),
        ):
            with self.assertRaises(KeyScanError) as ctx:
                KeyScanResult(**bad)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.error_class, ErrorClass.INVALID_RESULT)
        self.assertEqual(
            KeyScanResult(STATUS_ERROR, error_class="walk_error").error_class,
            ErrorClass.WALK_ERROR,
        )
        for module_name in (
            "format_zero_hit_record",
            "REDACTED_PATH_PLACEHOLDER",
            "MAX_REPORTED_HITS",
        ):
            self.assertFalse(hasattr(vm_keyscan, module_name), msg=module_name)

    # M3: a read error on one file plus a hit on another gives error; an
    # inaccessible step gives error, never clean.
    def test_m3_read_error_beats_hit_and_inaccessible_step_is_error(self) -> None:
        for order, (hit_name, locked_name) in enumerate(
            (("z-leaked.log", "a-locked.txt"), ("00-leaked.log", "zz-locked.txt"))
        ):
            tree = os.path.join(self.root, f"m3-mixed-{order}")
            self._write_file(tree, hit_name, b"token=" + self.fake_key_bytes + b"\n")
            self._lock_file(self._write_file(tree, locked_name, b"clean\n"))
            res = scan_for_key(self.key_file, [tree])
            self.assertEqual(res.status, STATUS_ERROR)
            self.assertEqual(res.error_class, ErrorClass.UNREADABLE_FILE)
            self.assertEqual(res.hit_count, 1)
            self.assertEqual(res.file_count, 2)
            # Same with the two files given as separate direct targets.
            res = scan_for_key(
                self.key_file,
                [os.path.join(tree, hit_name), os.path.join(tree, locked_name)],
            )
            self.assertEqual(res.status, STATUS_ERROR)
            self.assertEqual(res.error_class, ErrorClass.UNREADABLE_FILE)

        # Read error part way through a file (after its first chunk).
        tree = os.path.join(self.root, "m3-io")
        self._write_file(tree, "a-hit.log", b"k=" + self.fake_key_bytes + b"\n")
        failing = self._write_file(
            tree, "b-big.bin", self.fake_key_bytes + (b"C" * (CHUNK_SIZE + 64))
        )
        failing_st = os.stat(failing)
        real_fdopen = os.fdopen

        class _FailOnSecondRead:
            def __init__(self, fh) -> None:
                self._fh = fh
                self._reads = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                self._fh.close()

            def fileno(self) -> int:
                return self._fh.fileno()

            def read(self, *args):
                self._reads += 1
                if self._reads >= 2:
                    raise OSError(5, "Input/output error")
                return self._fh.read(*args)

        def _fdopen(fd, *args, **kwargs):
            fh = real_fdopen(fd, *args, **kwargs)
            if os.path.samestat(os.fstat(fd), failing_st):
                return _FailOnSecondRead(fh)
            return fh

        with mock.patch("workro.vm_keyscan.os.fdopen", side_effect=_fdopen):
            res = scan_for_key(self.key_file, [tree])
        self.assertEqual(res.status, STATUS_ERROR, msg="read error masked by hit")
        self.assertEqual(res.error_class, ErrorClass.UNREADABLE_FILE)
        self.assertEqual(res.file_count, 2)

        # FIFO entry next to a hit.
        fifo_tree = os.path.join(self.root, "m3-fifo")
        os.makedirs(fifo_tree)
        os.mkfifo(os.path.join(fifo_tree, "pipe.fifo"), 0o600)
        self._write_file(fifo_tree, "leaked.log", b"t=" + self.fake_key_bytes + b"\n")
        res = scan_for_key(self.key_file, [fifo_tree])
        self.assertEqual(res.status, STATUS_ERROR)
        self.assertEqual(res.error_class, ErrorClass.NON_REGULAR_ENTRY)
        self.assertEqual(res.hit_count, 1)

        # Inaccessible dot-dot step (no search permission) is an error.
        self._assert_inaccessible_dotdot_is_error("m3-step")

        # Unlistable subdirectory next to a hit is an error.
        walk_tree = os.path.join(self.root, "m3-walk")
        locked_sub = os.path.join(walk_tree, "locked-sub")
        os.makedirs(locked_sub)
        self._write_file(walk_tree, "leaked.log", b"t=" + self.fake_key_bytes + b"\n")
        os.chmod(locked_sub, 0o000)
        self.addCleanup(self._restore_mode, locked_sub, 0o700)
        res = scan_for_key(self.key_file, [walk_tree])
        self.assertEqual(res.status, STATUS_ERROR)
        self.assertEqual(res.error_class, ErrorClass.WALK_ERROR)
        self.assertEqual(res.hit_count, 1)

    def _assert_inaccessible_dotdot_is_error(self, label: str) -> None:
        tree = os.path.join(self.root, label)
        locked = os.path.join(tree, "locked")
        os.makedirs(locked)
        self._write_file(tree, "clean", b"clean\n")
        os.chmod(locked, 0o600)  # readable, but no search permission
        self.addCleanup(self._restore_mode, locked, 0o700)
        target = os.path.join(locked, "..", "clean")

        with contextlib.ExitStack() as stack:
            if os.geteuid() == 0:
                # Root bypasses permission bits: emulate the kernel's refusal
                # of any lookup that has to search inside ``locked``.
                locked_st = os.lstat(locked)
                real_open, real_stat, real_lstat = os.open, os.stat, os.lstat

                def _denied(path, dir_fd) -> bool:
                    if dir_fd is not None:
                        return os.path.samestat(os.fstat(dir_fd), locked_st)
                    return isinstance(path, str) and path.startswith(locked + os.sep)

                def _wrap(real):
                    def _inner(path, *args, **kwargs):
                        if _denied(path, kwargs.get("dir_fd")):
                            raise PermissionError(13, "Permission denied")
                        return real(path, *args, **kwargs)

                    return _inner

                for name, real in (
                    ("open", real_open),
                    ("stat", real_stat),
                    ("lstat", real_lstat),
                ):
                    stack.enter_context(
                        mock.patch(f"workro.vm_keyscan.os.{name}", side_effect=_wrap(real))
                    )
            res = scan_for_key(self.key_file, [target])

        self.assertEqual(res.status, STATUS_ERROR, msg="unchecked step dropped")
        self.assertEqual(res.error_class, ErrorClass.WALK_ERROR)
        self.assertEqual(res.hit_count, 0)

    # M4: traversal - intermediate symlink, multi-level dot-dot through a
    # symlink, and a search-only parent with a directly addressed file.
    def test_m4_intermediate_symlink_component_not_followed(self) -> None:
        self._write_file(
            self.outside_dir, "record", b"leaked=" + self.fake_key_bytes + b"\n"
        )
        self._write_file(
            self.outside_dir,
            os.path.join("sub", "deep.log"),
            b"leaked=" + self.fake_key_bytes + b"\n",
        )
        tree = os.path.join(self.root, "f1-tree")
        os.makedirs(tree)
        os.symlink(self.outside_dir, os.path.join(tree, "link"))

        # Sanity: the outside file really holds the key.
        direct = scan_for_key(self.key_file, [os.path.join(self.outside_dir, "record")])
        self.assertEqual(direct.status, STATUS_HIT)

        for target in (
            os.path.join(tree, "link", "record"),
            os.path.join(tree, "link", "sub"),
            os.path.join(tree, "link", "sub", "deep.log"),
        ):
            res = scan_for_key(self.key_file, [target])
            self.assertEqual(res.status, STATUS_CLEAN, msg="symlink component followed")
            self.assertEqual(res.hit_count, 0)
            self.assertEqual(res.file_count, 0)
            self.assertIsNone(res.error_class)

        # Key file reached through a symlinked directory: never read.
        key_dir_link = os.path.join(self.root, "keys-link")
        os.symlink(self.key_dir, key_dir_link)
        self._write_file(self.scan_root, "ok.txt", b"clean\n")
        kres = scan_for_key(
            os.path.join(key_dir_link, os.path.basename(self.key_file)),
            [self.scan_root],
        )
        self.assertEqual(kres.status, STATUS_ERROR)
        self.assertEqual(kres.error_class, ErrorClass.KEY_FILE_SYMLINK)

    def test_m4_multilevel_dotdot_through_symlink_not_followed(self) -> None:
        self._write_file(
            self.outside_dir,
            os.path.join("sub", "record.log"),
            b"leaked=" + self.fake_key_bytes + b"\n",
        )
        os.makedirs(os.path.join(self.outside_dir, "sub", "x", "y"))
        tree = os.path.join(self.root, "f2-tree")
        os.makedirs(tree)
        link = os.path.join(tree, "link")
        os.symlink(self.outside_dir, link)

        for target in (
            os.path.join(link, "sub", "x", ".."),
            os.path.join(link, "sub", "x", "y", "..", ".."),
            os.path.join(link, "sub", "x", "..", "record.log"),
        ):
            res = scan_for_key(self.key_file, [target])
            self.assertEqual(res.status, STATUS_CLEAN, msg="dot-dot followed symlink")
            self.assertEqual(res.hit_count, 0)
            self.assertEqual(res.file_count, 0)

        # Positive control: multi-level dot-dot over real directories works.
        real = os.path.join(tree, "real")
        os.makedirs(os.path.join(real, "a", "b"))
        self._write_file(real, "hit.log", b"k=" + self.fake_key_bytes + b"\n")
        res = scan_for_key(self.key_file, [os.path.join(real, "a", "b", "..", "..")])
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual(res.hit_count, 1)
        self.assertEqual(res.file_count, 1)

    def test_m4_search_only_parent_directly_addressed_file_is_scanned(self) -> None:
        search_only = os.path.join(self.root, "r2-search-only")
        artifact = self._write_file(
            search_only, "artifact.log", b"k=" + self.fake_key_bytes + b"\n"
        )
        os.chmod(search_only, 0o100)
        self.addCleanup(self._restore_mode, search_only, 0o700)

        with contextlib.ExitStack() as stack:
            if os.geteuid() == 0:
                # Root ignores mode bits: refuse what a 0100 directory refuses
                # a non-root owner, i.e. opening it for reading (listing).
                dir_st = os.lstat(search_only)
                real_open = os.open
                o_path = getattr(os, "O_PATH", 0)

                def _open(path, flags, *args, **kwargs):
                    fd = real_open(path, flags, *args, **kwargs)
                    if not (flags & o_path) and os.path.samestat(
                        os.fstat(fd), dir_st
                    ):
                        os.close(fd)
                        raise PermissionError(13, "Permission denied")
                    return fd

                stack.enter_context(
                    mock.patch("workro.vm_keyscan.os.open", side_effect=_open)
                )
            res = scan_for_key(self.key_file, [artifact])

        if not hasattr(os, "O_PATH"):
            # Without a search-only open the step cannot be checked: fail closed.
            self.assertEqual(res.status, STATUS_ERROR)
            return
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual(res.hit_count, 1)
        self.assertEqual(res.file_count, 1)
        self.assertIsNone(res.error_class)

    def test_m4_walk_ancestor_swapped_for_symlink_stays_inside(self) -> None:
        tree = os.path.join(self.root, "f3-tree")
        self._write_file(tree, os.path.join("a", "b", "clean.txt"), b"clean\n")
        decoy = os.path.join(self.root, "f3-outside")
        self._write_file(
            decoy,
            os.path.join("b", "secret.log"),
            b"leaked=" + self.fake_key_bytes + b"\n",
        )
        ancestor = os.path.join(tree, "a")
        moved = os.path.join(self.root, "f3-moved")
        real_stat = os.stat
        fired = []

        def _swapping_stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if not fired and path == "b" and kwargs.get("dir_fd") is not None:
                fired.append(True)
                os.rename(ancestor, moved)
                os.symlink(decoy, ancestor)
            return result

        with mock.patch("workro.vm_keyscan.os.stat", side_effect=_swapping_stat):
            res = scan_for_key(self.key_file, [tree])
        self.assertEqual(fired, [True])
        self.assertEqual(res.status, STATUS_CLEAN, msg="walk left the tree")
        self.assertEqual(res.hit_count, 0)
        self.assertEqual(res.file_count, 1)

    # M5: key file empty, unreadable, a symlink, or group/world readable gives
    # error with the matching error_class and no key bytes in the result.
    def test_m5_key_file_failures_have_matching_error_class(self) -> None:
        self._write_file(self.scan_root, "leaked.log", b"k=" + self.fake_key_bytes + b"\n")
        key = self.fake_key_bytes
        cases = [
            ("empty", self._write_key_file(b"empty-" + key, b""), ErrorClass.KEY_FILE_EMPTY),
            (
                "newline-only",
                self._write_key_file(b"nl-" + key, b"\n"),
                ErrorClass.KEY_FILE_EMPTY,
            ),
            (
                "whitespace",
                self._write_key_file(b"ws-" + key, b"   \r\n\t\n"),
                ErrorClass.KEY_TOO_SHORT,
            ),
            (
                "unreadable-000",
                self._write_key_file(b"locked-" + key, key, 0o000),
                ErrorClass.KEY_FILE_UNREADABLE,
            ),
            (
                "unreadable-200",
                self._write_key_file(b"wo-" + key, key, 0o200),
                ErrorClass.KEY_FILE_UNREADABLE,
            ),
            (
                "missing",
                os.path.join(self.key_dir, "absent-" + self.fake_key),
                ErrorClass.KEY_FILE_UNREADABLE,
            ),
        ]
        leaf_link = os.path.join(self.key_dir, "link-" + self.fake_key)
        os.symlink(self.key_file, leaf_link)
        cases.append(("symlink-leaf", leaf_link, ErrorClass.KEY_FILE_SYMLINK))
        cases.append(("symlink-leaf-dot", leaf_link + "/.", ErrorClass.KEY_FILE_SYMLINK))
        dir_link = os.path.join(self.root, "keys-link-" + self.fake_key)
        os.symlink(self.key_dir, dir_link)
        cases.append(
            (
                "symlink-dir",
                os.path.join(dir_link, os.path.basename(self.key_file)),
                ErrorClass.KEY_FILE_SYMLINK,
            )
        )
        for bad_mode in (0o640, 0o604, 0o644, 0o660, 0o666, 0o700, 0o601, 0o610):
            cases.append(
                (
                    f"mode-{bad_mode:04o}",
                    self._write_key_file(f"bad-{bad_mode:04o}-{self.fake_key}", key, bad_mode),
                    ErrorClass.KEY_FILE_PERMISSIONS,
                )
            )

        for label, key_path, expected in cases:
            with self.subTest(case=label):
                res = scan_for_key(key_path, [self.scan_root])
                self.assertEqual(res.status, STATUS_ERROR)
                self.assertEqual(res.error_class, expected)
                self.assertEqual(res.hit_count, 0)
                self.assertEqual(res.file_count, 0)
                self._assert_no_key_anywhere(res, key)
                if expected in (ErrorClass.KEY_FILE_EMPTY, ErrorClass.KEY_TOO_SHORT):
                    # Empty or too-short key file: rendered directly without withholding.
                    self.assertEqual(
                        json.loads(audit_record(res))["error_class"], expected.value
                    )
                else:
                    # Refused before the key was read: always withheld.
                    self.assertEqual(
                        {repr(res), str(res), audit_record(res)}, {WITHHELD}
                    )

        # Open refused after the mode checks pass is also unreadable.
        real_open = os.open
        key_st = os.lstat(self.key_file)

        def _open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if os.path.samestat(os.fstat(fd), key_st):
                os.close(fd)
                raise PermissionError(13, "Permission denied")
            return fd

        with mock.patch("workro.vm_keyscan.os.open", side_effect=_open):
            res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(res.error_class, ErrorClass.KEY_FILE_UNREADABLE)

        # Control: 0400 key file works.
        strict = self._write_key_file("strict-0400.key", key, 0o400)
        res = scan_for_key(strict, [self.scan_root])
        self.assertEqual(res.status, STATUS_HIT)


class TestVmKeyscanBehaviour(_KeyscanTestBase):
    # K1: planted fake key in one file of a temp tree -> hit, counted.
    def test_k1_planted_key_hit_counted(self) -> None:
        self._write_file(self.scan_root, "spec.json", b'{"task":"k1"}\n')
        self._write_file(
            self.scan_root,
            os.path.join("logs", "writer.log"),
            b"start\ntoken=" + self.fake_key_bytes + b"\nend\n",
        )
        self._write_file(self.scan_root, "patch.diff", b"diff --git a/x b/x\n")

        res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual(res.hit_count, 1)
        self.assertEqual(res.file_count, 3)
        self.assertIsNone(res.error_class)
        self._assert_no_key_anywhere(res, self.fake_key_bytes)

        many_root = os.path.join(self.root, "many-hits")
        for idx in range(7):
            self._write_file(
                many_root,
                os.path.join("sub", f"hit-{idx:02d}.log"),
                b"leaked:" + self.fake_key_bytes + b"\n",
            )
        many_res = scan_for_key(self.key_file, [many_root])
        self.assertEqual(many_res.status, STATUS_HIT)
        self.assertEqual(many_res.hit_count, 7)
        self.assertEqual(many_res.file_count, 7)

    # K2: key split across a 1 MiB chunk boundary is found.
    def test_k2_key_split_across_1mib_chunk_boundary(self) -> None:
        offsets = (
            CHUNK_SIZE - 5,
            CHUNK_SIZE - 1,
            CHUNK_SIZE - (len(self.fake_key_bytes) - 1),
        )
        for idx, offset in enumerate(offsets):
            case_dir = os.path.join(self.root, f"boundary-{idx}")
            payload = (b"A" * offset) + self.fake_key_bytes + (b"B" * 256)
            self._write_file(case_dir, "big.bin", payload)

            res = scan_for_key(self.key_file, [case_dir])
            self.assertEqual(res.status, STATUS_HIT, msg=f"missed split at offset={offset}")
            self.assertEqual(res.hit_count, 1)
            self.assertEqual(res.file_count, 1)

        # Negative control: partial key prefix shorter than 24 bytes straddling 1 MiB stays clean.
        clean_big_dir = os.path.join(self.root, "boundary-clean")
        partial = self.fake_key_bytes[:WINDOW - 1]
        self._write_file(
            clean_big_dir,
            "clean.bin",
            (b"A" * (CHUNK_SIZE - 4)) + partial + (b"Z" * 128),
        )
        clean_res = scan_for_key(self.key_file, [clean_big_dir])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertEqual(clean_res.hit_count, 0)
        self.assertEqual(clean_res.file_count, 1)

        # F1: a 24-byte prefix straddling 1 MiB hits.
        window_big_dir = os.path.join(self.root, "boundary-window-hit")
        self._write_file(
            window_big_dir,
            "hit.bin",
            (b"A" * (CHUNK_SIZE - 4)) + self.fake_key_bytes[:WINDOW] + (b"Z" * 128),
        )
        window_res = scan_for_key(self.key_file, [window_big_dir])
        self.assertEqual((window_res.status, window_res.hit_count), (STATUS_HIT, 1))

        # Edge case: shortest accepted key split at every offset around 1 MiB.
        min_key = b"Q" * (MIN_KEY - 1) + b"R"
        min_key_file = self._write_key_file("min.key", min_key + b"\n", 0o600)
        for split in range(1, MIN_KEY):
            min_dir = os.path.join(self.root, f"min-key-{split}")
            self._write_file(
                min_dir, "split.bin", (b"x" * (CHUNK_SIZE - split)) + min_key + b"x"
            )
            min_res = scan_for_key(min_key_file, [min_dir])
            self.assertEqual((min_res.status, min_res.hit_count), (STATUS_HIT, 1))

    # K3: a file or directory name holding the key is a hit, counted once per
    # entry, and the name itself is never reported.
    def test_k3_name_containing_key_is_counted_hit(self) -> None:
        file_dir = os.path.join(self.root, "k3-file")
        self._write_file(file_dir, f"trace-{self.fake_key}.log", b"clean body\n")
        res = scan_for_key(self.key_file, [file_dir])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

        dir_case = os.path.join(self.root, "k3-dir")
        self._write_file(
            dir_case, os.path.join(f"dir-{self.fake_key}", "clean.txt"), b"clean\n"
        )
        res = scan_for_key(self.key_file, [dir_case])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

        both_case = os.path.join(self.root, "k3-both")
        self._write_file(
            both_case,
            os.path.join(f"dir-{self.fake_key}", "leaked.txt"),
            b"body=" + self.fake_key_bytes + b"\n",
        )
        res = scan_for_key(self.key_file, [both_case])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 2))

        named_both = os.path.join(self.root, "k3-named-both")
        self._write_file(
            named_both, f"n-{self.fake_key}", b"body=" + self.fake_key_bytes
        )
        res = scan_for_key(self.key_file, [named_both])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

        direct_path = self._write_file(self.root, f"direct-{self.fake_key}.json", b"{}\n")
        res = scan_for_key(self.key_file, [direct_path])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

        # Key containing '/' spanned across a dir/file relative path.
        slash_key = b"synth-dir-name/synth-middle-dir-name/synth-leaf-name"
        slash_key_file = self._write_key_file("slash.key", slash_key + b"\n")
        slash_root = os.path.join(self.root, "k3-slash")
        self._write_file(
            slash_root, os.fsdecode(slash_key), b"clean\n"
        )
        res = scan_for_key(slash_key_file, [slash_root])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))
        self._assert_no_key_anywhere(res, slash_key)

    # K4: symlinks are not followed.
    def test_k4_symlinks_not_followed(self) -> None:
        outside_secret = self._write_file(
            self.outside_dir, "secret.txt", b"external=" + self.fake_key_bytes + b"\n"
        )
        outside_res = scan_for_key(self.key_file, [self.outside_dir])
        self.assertEqual(outside_res.status, STATUS_HIT)

        self._write_file(self.scan_root, "clean.txt", b"safe content\n")
        file_link = os.path.join(self.scan_root, "link-to-secret.txt")
        dir_link = os.path.join(self.scan_root, "link-to-outside-dir")
        dangling_link = os.path.join(self.scan_root, "dangling.txt")
        os.symlink(outside_secret, file_link)
        os.symlink(self.outside_dir, dir_link)
        os.symlink(os.path.join(self.outside_dir, "missing.txt"), dangling_link)

        res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(res.status, STATUS_CLEAN)
        self.assertEqual(res.hit_count, 0)
        self.assertEqual(res.file_count, 1)
        self.assertIsNone(res.error_class)

        top_res = scan_for_key(self.key_file, [file_link, dir_link, dir_link + os.sep])
        self.assertEqual(top_res.status, STATUS_CLEAN)
        self.assertEqual(top_res.file_count, 0)

    def test_link_target_bytes_nested_and_direct(self) -> None:
        nested = Path(self.scan_root, "inside")
        nested.mkdir()
        link = nested / "link"
        link.symlink_to("missing/" + self.fake_key + "/other")
        for target in (self.scan_root, link):
            result = scan_for_key(self.key_file, [target])
            self.assertEqual((result.status, result.hit_count, result.file_count), (STATUS_HIT, 1, 0))
            self._assert_no_key_anywhere(result, self.fake_key_bytes)
        with mock.patch.object(os, "readlink", side_effect=OSError()):
            for target in (self.scan_root, link):
                self.assertEqual(scan_for_key(self.key_file, [target]).status, STATUS_ERROR)

    # K4: dot and dot-dot spellings through a symlink are not followed.
    def test_k4_symlink_dot_and_dotdot_targets_not_followed(self) -> None:
        self._write_file(
            self.outside_dir, "outside.log", b"leaked=" + self.fake_key_bytes + b"\n"
        )
        os.makedirs(os.path.join(self.outside_dir, "sub"))

        tree = os.path.join(self.root, "k4-tree")
        os.makedirs(tree)
        link_path = os.path.join(tree, "link")
        os.symlink(self.outside_dir, link_path)

        tree_res = scan_for_key(self.key_file, [tree])
        self.assertEqual(tree_res.status, STATUS_CLEAN)
        self.assertEqual(tree_res.file_count, 0)

        for sym_target in (
            link_path + "/.",
            link_path + "/./",
            link_path + "/./.",
            link_path + "///.///",
            link_path + "/..",
            link_path + "/sub/..",
            os.path.join(tree, ".", "link", "."),
        ):
            res = scan_for_key(self.key_file, [sym_target])
            self.assertEqual(
                res.status, STATUS_CLEAN, msg=f"symlink target {sym_target!r} followed"
            )
            self.assertEqual(res.hit_count, 0)
            self.assertEqual(res.file_count, 0)
            self.assertIsNone(res.error_class)

        regular_file = self._write_file(tree, "regular.txt", b"clean\n")
        for bad_reg in (regular_file + "/", regular_file + "/."):
            bad_res = scan_for_key(self.key_file, [bad_reg])
            self.assertEqual(bad_res.status, STATUS_ERROR)
            self.assertEqual(bad_res.error_class, ErrorClass.WALK_ERROR)

        key_link = os.path.join(self.key_dir, "key-link")
        os.symlink(self.key_file, key_link)
        for bad_key, expected in (
            (self.key_file + "/.", ErrorClass.KEY_FILE_NOT_REGULAR),
            (self.key_file + "/", ErrorClass.KEY_FILE_NOT_REGULAR),
            (key_link + "/.", ErrorClass.KEY_FILE_SYMLINK),
        ):
            kres = scan_for_key(bad_key, [tree])
            self.assertEqual(kres.status, STATUS_ERROR)
            self.assertEqual(kres.error_class, expected)

    # K5: other fail-closed conditions.
    def test_k5_fail_closed_error_conditions(self) -> None:
        self._write_file(self.scan_root, "ok.txt", b"clean\n")

        res_missing = scan_for_key(self.key_file, [os.path.join(self.root, "nope")])
        self.assertEqual(res_missing.error_class, ErrorClass.WALK_ERROR)
        for bad_paths in ([], self.scan_root, [b"bytes-path"], [""], ["a\x00b"]):
            res = scan_for_key(self.key_file, bad_paths)  # type: ignore[arg-type]
            self.assertEqual(res.status, STATUS_ERROR)
            self.assertEqual(res.error_class, ErrorClass.INVALID_PATHS)
        for bad_key in (b"bytes-key", "", 123):
            res = scan_for_key(bad_key, [self.scan_root])  # type: ignore[arg-type]
            self.assertEqual(res.error_class, ErrorClass.KEY_FILE_INVALID)

        dir_as_key = os.path.join(self.key_dir, "dir-key")
        os.makedirs(dir_as_key, mode=0o700)
        res = scan_for_key(dir_as_key, [self.scan_root])
        self.assertEqual(res.error_class, ErrorClass.KEY_FILE_NOT_REGULAR)

        fifo_key = os.path.join(self.key_dir, "fifo.key")
        os.mkfifo(fifo_key, 0o600)
        res = scan_for_key(fifo_key, [self.scan_root])
        self.assertEqual(res.error_class, ErrorClass.KEY_FILE_NOT_REGULAR)

        too_big = self._write_key_file("big.key", b"k" * (CHUNK_SIZE + 1))
        res = scan_for_key(too_big, [self.scan_root])
        self.assertEqual(res.error_class, ErrorClass.KEY_FILE_TOO_LARGE)

        # Key file not owned by current user (mocked uid mismatch).
        real_st = os.lstat(self.key_file)
        fake_st = os.stat_result(
            (
                real_st.st_mode,
                real_st.st_ino,
                real_st.st_dev,
                real_st.st_nlink,
                os.geteuid() + 1,
                real_st.st_gid,
                real_st.st_size,
                real_st.st_atime,
                real_st.st_mtime,
                real_st.st_ctime,
            )
        )
        with mock.patch("workro.vm_keyscan.os.lstat", return_value=fake_st):
            owner_res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(owner_res.error_class, ErrorClass.KEY_FILE_OWNER)

        fifo_tree = os.path.join(self.root, "k5-fifo-tree")
        os.makedirs(fifo_tree)
        os.mkfifo(os.path.join(fifo_tree, "pipe.fifo"), 0o600)
        fifo_res = scan_for_key(self.key_file, [fifo_tree])
        self.assertEqual(fifo_res.error_class, ErrorClass.NON_REGULAR_ENTRY)

    # K6: clean artifact tree -> clean; the audit helper holds only the fixed
    # fields and no artifact contents.
    def test_k6_clean_tree_and_audit_record(self) -> None:
        sentinel_body = "SENTINEL_ARTIFACT_CONTENT_NEVER_ECHO"
        artifact_files = {
            "patch.diff": f"diff --git a/a b/a\n+{sentinel_body}\n",
            "run.json": f'{{"status":"ok","note":"{sentinel_body}"}}\n',
            "ledger.jsonl": f'{{"type":"receipt","note":"{sentinel_body}"}}\n',
            "spec.json": f'{{"goal":"{sentinel_body}"}}\n',
            "tarball_base.tar.gz": f"tarball-base-{sentinel_body}",
            "tarball_staged.tar.gz": f"tarball-staged-{sentinel_body}",
            os.path.join("logs", "writer.log"): f"writer-log-{sentinel_body}\n",
        }
        for rel_path, body in artifact_files.items():
            self._write_file(self.scan_root, rel_path, body.encode("utf-8"))

        res = scan_for_key(Path(self.key_file), [Path(self.scan_root)])
        self.assertEqual(res.status, STATUS_CLEAN)
        self.assertEqual(res.hit_count, 0)
        self.assertEqual(res.file_count, len(artifact_files))
        self.assertIsNone(res.error_class)

        line = audit_record(res)
        self.assertNotIn("\n", line)
        self.assertNotIn(sentinel_body, line)
        self.assertNotIn("artifacts", line)
        self.assertEqual(
            json.loads(line),
            {"error_class": None, "file_count": 7, "hit_count": 0, "status": "clean"},
        )
        self._assert_no_key_anywhere(res, self.fake_key_bytes)

    # K7: the key never enters argv: the module runs in process and starts no
    # subprocess.
    def test_k7_in_process_no_subprocess_and_key_never_in_argv_or_env(self) -> None:
        self._write_file(self.scan_root, "clean.txt", b"safe\n")
        hit_dir = os.path.join(self.root, "k7-hit")
        self._write_file(hit_dir, "leaked.txt", b"val=" + self.fake_key_bytes + b"\n")

        recorded_calls = []

        def _record(name: str):
            def _wrapper(*args, **kwargs):
                recorded_calls.append(name)
                raise AssertionError(f"unexpected subprocess call: {name}")

            return _wrapper

        argv_before = list(sys.argv)
        env_before = dict(os.environ)

        with contextlib.ExitStack() as stack:
            for name in ("Popen", "run", "call", "check_call", "check_output"):
                stack.enter_context(
                    mock.patch.object(subprocess, name, side_effect=_record(name))
                )
            stack.enter_context(
                mock.patch.object(os, "system", side_effect=_record("os.system"))
            )
            clean_res = scan_for_key(self.key_file, [self.scan_root])
            hit_res = scan_for_key(self.key_file, [hit_dir])
            err_res = scan_for_key(
                os.path.join(self.key_dir, "missing.key"), [self.scan_root]
            )
            for res in (clean_res, hit_res, err_res):
                audit_record(res)

        self.assertEqual(recorded_calls, [])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertEqual(hit_res.status, STATUS_HIT)
        self.assertEqual(err_res.status, STATUS_ERROR)
        self.assertEqual(sys.argv, argv_before)
        self.assertEqual(dict(os.environ), env_before)
        self.assertFalse(any(self.fake_key in arg for arg in sys.argv))
        self.assertFalse(
            any(self.fake_key in k or self.fake_key in v for k, v in os.environ.items())
        )
        self.assertFalse(hasattr(vm_keyscan, "subprocess"))


class TestVmKeyscanVariants(_KeyscanTestBase):
    """F1/A2: deterministic variant matching over files, names, symlink targets and worktrees."""

    @staticmethod
    def _variant_key() -> bytes:
        # 50-byte synthetic fixture whose base64 contains both '+' and '/' at all 3 alignments,
        # whose hex contains a-f, and which splits cleanly into two >= 24-byte disjoint pieces.
        return b"synth-f1-fixture-01-~?~?~?-middle-piece-~?~?~?-end"

    def _assert_no_variant_or_hash_rendered(self, res: KeyScanResult, key: bytes, variant: bytes) -> None:
        self._assert_no_key_anywhere(res, key)
        forbidden = [
            variant,
            hashlib.sha256(key).hexdigest().encode("ascii"),
            hashlib.sha256(variant).hexdigest().encode("ascii"),
        ]
        for text in (repr(res), str(res), ascii(res), audit_record(res)):
            raw = text.encode("utf-8", "surrogateescape")
            for item in forbidden:
                self.assertNotIn(item, raw)

    def test_f1_all_variants_and_alignments_in_files_and_worktree(self) -> None:
        key = self._variant_key()
        self.assertEqual(len(key), 50)
        key_path = self._write_key_file("variant.key", key + b"\n", 0o600)

        cases = []
        for align in (0, 1, 2):
            prefix = b"PQ"[:align]
            suffix = b"Z" if (len(key) + align) % 3 == 0 else b""
            std_padded = base64.b64encode(prefix + key + suffix)
            url_padded = base64.urlsafe_b64encode(prefix + key + suffix)
            self.assertTrue(std_padded.endswith(b"="))
            self.assertNotEqual(std_padded, url_padded)
            cases.append((f"b64-std-align{align}-padded", std_padded))
            cases.append((f"b64-std-align{align}-unpadded", std_padded.rstrip(b"=")))
            cases.append((f"b64-url-align{align}-padded", url_padded))
            cases.append((f"b64-url-align{align}-unpadded", url_padded.rstrip(b"=")))
        hex_lo = binascii.hexlify(key)
        hex_hi = hex_lo.upper()
        self.assertNotEqual(hex_lo, hex_hi)
        cases.extend([
            ("hex-lower", hex_lo),
            ("hex-upper", hex_hi),
            ("reversed", key[::-1]),
            ("utf16-le", key.decode("utf-8").encode("utf-16-le")),
            ("utf16-be", key.decode("utf-8").encode("utf-16-be")),
            ("substring-24", key[7:31]),
        ])

        for label, payload in cases:
            with self.subTest(variant=label):
                case_dir = os.path.join(self.root, f"var-{label}")
                self._write_file(case_dir, "artifact.bin", b"hdr:" + payload + b":ftr")
                res = scan_for_key(key_path, [case_dir])
                self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_HIT, 1, 1))
                self._assert_no_variant_or_hash_rendered(res, key, payload)
                wt_res = vm_keyscan.scan_worktree(case_dir, bytearray(key))
                self.assertEqual((wt_res.status, wt_res.hit_count, wt_res.file_count), (STATUS_HIT, 1, 1))
                self._assert_no_variant_or_hash_rendered(wt_res, key, payload)

    def test_f1_split_copy_across_two_files_hits_each_piece(self) -> None:
        key = self._variant_key()
        key_path = self._write_key_file("split.key", key + b"\n", 0o600)
        tree = os.path.join(self.root, "split-two-files")
        part_a, part_b = key[:25], key[25:]
        self.assertGreaterEqual(len(part_a), WINDOW)
        self.assertGreaterEqual(len(part_b), WINDOW)
        self._write_file(tree, "part_a.txt", b"a=" + part_a + b"\n")
        self._write_file(tree, "part_b.txt", b"b=" + part_b + b"\n")
        res = scan_for_key(key_path, [tree])
        self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_HIT, 2, 2))
        wt = vm_keyscan.scan_worktree(tree, bytearray(key))
        self.assertEqual((wt.status, wt.hit_count, wt.file_count), (STATUS_HIT, 2, 2))

    def test_f1_negative_unrelated_base64_and_short_substring_stay_clean(self) -> None:
        key = self._variant_key()
        key_path = self._write_key_file("neg.key", key + b"\n", 0o600)
        tree = os.path.join(self.root, "neg-clean")
        unrelated_b64 = base64.b64encode(b"completely-unrelated-payload-bytes-for-negative-control-1234567890")
        short_sub = key[4 : 4 + WINDOW - 1]
        self.assertEqual(len(short_sub), WINDOW - 1)
        self._write_file(tree, "unrelated.txt", unrelated_b64 + b"\n" + unrelated_b64.rstrip(b"=") + b"\n")
        self._write_file(tree, "short.txt", b"prefix:" + short_sub + b":suffix\n")
        res = scan_for_key(key_path, [tree])
        self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_CLEAN, 0, 2))
        wt = vm_keyscan.scan_worktree(tree, bytearray(key))
        self.assertEqual((wt.status, wt.hit_count, wt.file_count), (STATUS_CLEAN, 0, 2))

    def test_f1_variants_in_filename_and_symlink_target_hit(self) -> None:
        key = self._variant_key()
        key_path = self._write_key_file("name-link.key", key + b"\n", 0o600)
        hex_name = binascii.hexlify(key).decode("ascii")
        b64_url = base64.urlsafe_b64encode(key).rstrip(b"=").decode("ascii")

        name_tree = os.path.join(self.root, "var-name")
        self._write_file(name_tree, f"f-{hex_name}.txt", b"clean body\n")
        name_res = scan_for_key(key_path, [name_tree])
        self.assertEqual((name_res.status, name_res.hit_count), (STATUS_HIT, 1))

        link_tree = os.path.join(self.root, "var-link")
        os.makedirs(link_tree)
        os.symlink("missing/" + b64_url + "/end", os.path.join(link_tree, "ref"))
        link_res = scan_for_key(key_path, [link_tree])
        self.assertEqual((link_res.status, link_res.hit_count), (STATUS_HIT, 1))

    def test_f1_variant_straddling_1mib_boundary_and_large_key_sliding_window(self) -> None:
        key = self._variant_key()
        key_path = self._write_key_file("boundary-var.key", key + b"\n", 0o600)
        hex_payload = binascii.hexlify(key)
        tree = os.path.join(self.root, "var-1mib")
        # Place hex (100 bytes > len(key)) across the 1 MiB chunk boundary.
        self._write_file(tree, "big.bin", (b"A" * (CHUNK_SIZE - 50)) + hex_payload + b"B")
        res = scan_for_key(key_path, [tree])
        self.assertEqual((res.status, res.hit_count), (STATUS_HIT, 1))

        # Large key (> 512 bytes) exercises the anchor-indexed sliding window path.
        big_key = bytes(65 + ((i * 17 + i // 26) % 26) for i in range(700))
        big_key_path = self._write_key_file("large-700.key", big_key + b"\n", 0o600)
        hit_dir = os.path.join(self.root, "large-hit")
        self._write_file(hit_dir, "piece.bin", b"0123456" + big_key[333:357] + b"789")
        big_hit = scan_for_key(big_key_path, [hit_dir])
        self.assertEqual((big_hit.status, big_hit.hit_count), (STATUS_HIT, 1))
        clean_dir = os.path.join(self.root, "large-clean")
        self._write_file(clean_dir, "piece.bin", b"0123456" + big_key[333:356] + b"789")
        big_clean = scan_for_key(big_key_path, [clean_dir])
        self.assertEqual((big_clean.status, big_clean.hit_count), (STATUS_CLEAN, 0))


def _synthetic_long_key(length: int = 108) -> bytes:
    """Build a deterministic >=107-byte synthetic key with '+' and '/' in base64 at all 3 alignments."""
    buf = bytearray(b"synth-h1-")
    idx = 0
    while len(buf) < length:
        buf.extend(f"{idx:02x}~?~?~?".encode("ascii"))
        idx += 1
    return bytes(buf[:length])


def _wrap_bytes(data: bytes, width: int, sep: bytes = b"\n") -> bytes:
    return sep.join(data[i : i + width] for i in range(0, len(data), width)) + sep


class TestVmKeyscanH1WrappedAndFragments(_KeyscanTestBase):
    """H1/A2/A4: wrapped encodings, encoded >=24-byte fragments, chunk overlap and negative controls."""

    def test_keyscan_encoded_windows_across_file_chunk_boundary(self) -> None:
        key = _synthetic_long_key(108)
        key_path = self._write_key_file("windows.key", key + b"\n")
        wide = key[33:45].decode("ascii").encode("utf-16-le")
        wrapped = _wrap_bytes(base64.b64encode(key[6:30]), 16, b" " * 4096).rstrip()
        payloads = (
            wide,
            base64.b64encode(wide),
            key[9:33][::-1].hex(":").encode("ascii"),
            base64.b64encode(key[6:30]).decode("ascii").encode("utf-16-be"),
            wrapped.decode("ascii").encode("utf-16-le"),
        )
        for index, payload in enumerate(payloads):
            with self.subTest(index=index):
                prefix = b"!" * (CHUNK_SIZE - len(payload) // 2)
                path = self._write_file(self.scan_root, "artifact.bin", prefix + payload)
                result = scan_for_key(key_path, [path])
                self.assertEqual((result.status, result.hit_count, result.file_count), (STATUS_HIT, 1, 1))

    def test_h1_wrapped_and_fragment_variants_on_107_and_108_byte_keys(self) -> None:
        for key_len in (107, 108):
            key = _synthetic_long_key(key_len)
            self.assertEqual(len(key), key_len)
            key_path = self._write_key_file(f"h1-{key_len}.key", key + b"\n", 0o600)
            hex_full = binascii.hexlify(key)
            hex_30 = binascii.hexlify(key[10:40])
            b64_40 = base64.b64encode(key[10:50])
            b64_40_url = base64.urlsafe_b64encode(b"P" + key[10:50]).rstrip(b"=")
            b64_24_al2 = base64.b64encode(b"PQ" + key[20:44]).rstrip(b"=")
            b64_60 = base64.b64encode(key[10:70])
            hex_60 = binascii.hexlify(key[10:70])

            cases = [
                ("b64-wrap-76", base64.encodebytes(key)),
                ("b64-wrap-64", _wrap_bytes(base64.b64encode(key), 64)),
                ("b64-url-wrap-64", _wrap_bytes(base64.urlsafe_b64encode(key), 64, b"\r\n")),
                ("hex-xxd-60", _wrap_bytes(hex_full, 60)),
                ("hex-upper-xxd-60", _wrap_bytes(hex_full.upper(), 60)),
                ("hex-space-separated", b" ".join(hex_full[i : i + 2] for i in range(0, len(hex_full), 2))),
                ("hex-slice-10-40", hex_30),
                ("hex-30b-newline-split", hex_30[:29] + b"\n" + hex_30[29:]),
                ("b64-40b-fragment", b64_40),
                ("b64-url-40b-align1-unpadded", b64_40_url),
                ("b64-24b-align2-unpadded", b64_24_al2),
                ("rev-30b-fragment", key[10:40][::-1]),
                ("b64-60b-slice", b64_60),
                ("hex-60b-slice", hex_60),
            ]
            with vm_keyscan._KeyMatcher(key) as matcher:
                for label, payload in cases:
                    with self.subTest(key_len=key_len, case=label):
                        self.assertTrue(matcher.matches(payload))
                        case_dir = os.path.join(self.root, f"h1-{key_len}-{label}")
                        self._write_file(case_dir, "artifact.txt", b"hdr\n" + payload + b"\nftr\n")
                        res = scan_for_key(key_path, [case_dir])
                        self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_HIT, 1, 1))
                        wt = vm_keyscan.scan_worktree(case_dir, bytearray(key))
                        self.assertEqual((wt.status, wt.hit_count, wt.file_count), (STATUS_HIT, 1, 1))

    def test_h1_whitespace_stripped_chunk_overlap_across_1mib_boundary(self) -> None:
        key = _synthetic_long_key(108)
        key_path = self._write_key_file("h1-chunk.key", key + b"\n", 0o600)
        hex_24 = binascii.hexlify(key[10:34])
        # Split a 48-char hex window right across the 1 MiB chunk boundary with 4096 spaces in between.
        hex_spaced = (
            (b"Z" * (CHUNK_SIZE - 24 - 2048))
            + hex_24[:24]
            + (b" \t\r\n" * 1024)
            + hex_24[24:]
            + b"Z"
        )
        b64_24 = base64.b64encode(b"PQ" + key[20:44]).rstrip(b"=")
        b64_wrapped = (
            (b"!" * (CHUNK_SIZE - 18 - 1024))
            + b64_24[:18]
            + (b"\n" * 2048)
            + b64_24[18:]
            + b"!"
        )
        for label, body in (("hex-spaced-1mib", hex_spaced), ("b64-wrapped-1mib", b64_wrapped)):
            with self.subTest(case=label):
                case_dir = os.path.join(self.root, f"h1-boundary-{label}")
                self._write_file(case_dir, "stream.bin", body)
                res = scan_for_key(key_path, [case_dir])
                self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_HIT, 1, 1))

    def test_h1_a4_negative_controls_stay_clean(self) -> None:
        key = _synthetic_long_key(108)
        key_path = self._write_key_file("h1-neg.key", key + b"\n", 0o600)
        unrelated = b"unrelated-synthetic-corpus-payload-for-wrapped-base64-negative-control-" * 3
        short_23 = key[10:33]
        self.assertEqual(len(short_23), WINDOW - 1)
        rand_23 = bytes((i * 29 + 17) % 256 for i in range(23))
        hex_23 = binascii.hexlify(short_23)
        controls = [
            ("unrelated-b64", base64.b64encode(unrelated)),
            ("unrelated-b64-wrap-76", base64.encodebytes(unrelated)),
            ("unrelated-b64-wrap-64", _wrap_bytes(base64.b64encode(unrelated), 64)),
            ("short-23-raw", short_23),
            ("short-23-rev", short_23[::-1]),
            ("short-23-hex", hex_23),
            ("short-23-hex-spaced", b" ".join(hex_23[i : i + 2] for i in range(0, len(hex_23), 2))),
            ("short-23-b64-al0", base64.b64encode(short_23)),
            ("short-23-b64-al1", base64.b64encode(b"!" + short_23).rstrip(b"=")),
            ("short-23-b64-al2", base64.b64encode(b"!!" + short_23).rstrip(b"=")),
            ("short-23-b64-url-al2", base64.urlsafe_b64encode(b"!!" + short_23).rstrip(b"=")),
            ("random-23-raw-and-b64", rand_23 + b"\n" + base64.encodebytes(rand_23)),
        ]
        with vm_keyscan._KeyMatcher(key) as matcher:
            for label, payload in controls:
                with self.subTest(control=label):
                    self.assertFalse(matcher.matches(payload))
                    case_dir = os.path.join(self.root, f"h1-neg-{label}")
                    self._write_file(case_dir, "clean.txt", b"hdr:\n" + payload + b"\n:ftr\n")
                    res = scan_for_key(key_path, [case_dir])
                    self.assertEqual((res.status, res.hit_count, res.file_count), (STATUS_CLEAN, 0, 1))


if __name__ == "__main__":
    unittest.main()
