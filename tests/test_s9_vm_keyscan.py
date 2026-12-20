"""Tests for src/workro/vm_keyscan.py (VM writer minimal key leak scanner).

All fixtures use synthetic data inside a test-owned temporary directory
resolved with ``os.path.realpath``. Keys are planted fakes written to temp
0600 files. No test reads any path under the user's home directory, touches
the network, or starts a subprocess.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
from pathlib import Path
import pickle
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


def _synthetic_fake_key() -> str:
    """Build a synthetic, low-entropy fake key strictly for test fixtures."""
    return "-".join(("synth", "vm", "gateway", "fixture", "0001"))


def _letters_key() -> bytes:
    return ("synthLetters" + "OnlyKeyAbc").encode("ascii")


def _hex_key() -> bytes:
    return ("0123456789abcdef" + "fedcba9876543210").encode("ascii")


def _escape_key() -> bytes:
    # Bytes that repr()/ascii()/JSON render as escapes: control characters,
    # backslash, both quotes, DEL, a tab, and non-UTF-8 high bytes. Not valid
    # UTF-8, so it cannot be a file name on macOS (APFS refuses it).
    return b"\x01synth\x1b\\esc'\"\x7f\t\xff\x80tail"


def _escape_name_key() -> bytes:
    # Escaped by repr() as well, but valid UTF-8 (U+0080 and U+00FF as two-byte
    # sequences), so it can be planted in file and directory names everywhere.
    return b"\x01synth\x1b\\esc'\"\x7f\t\xc3\xbf\xc2\x80tail"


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
        self.assertIs(type(res), KeyScanResult)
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

    # M1/M3 (key inside the output vocabulary): a key that could occur in
    # any fixed output text is refused before scanning with a returned error
    # result; the scan never raises, even with a hit next to an unreadable
    # file.
    def test_m1_key_in_output_vocabulary_is_refused_without_raising(self) -> None:
        tree = os.path.join(self.root, "m1-vocab")
        locked = self._write_file(tree, "zz-locked", b"clean\n")
        self._lock_file(locked)
        for degenerate in (
            b"o",
            b"file",
            b"symlink",
            b"error",
            b"1234",
            b"KeyScanResult(status=",
            b"hit_count=12, fi",
            b'"file_count":90,"hit',
            b"key_in_output_vocabulary",
        ):
            with self.subTest(key=degenerate):
                self._write_file(tree, "a-hit.log", b"k=" + degenerate + b"\n")
                key_path = self._write_key_file(b"vocab-key", degenerate + b"\n")
                res = scan_for_key(key_path, [tree])
                self.assertIs(type(res), KeyScanResult)
                self.assertEqual(res.status, STATUS_ERROR)
                self.assertEqual(
                    res.error_class, ErrorClass.KEY_IN_OUTPUT_VOCABULARY
                )
                self.assertEqual((res.hit_count, res.file_count), (0, 0))

        # Keys that only resemble the vocabulary are usable.
        for usable in (b"Q", b"symlinkZ", b"hit_count=x"):
            with self.subTest(key=usable):
                key_path = self._write_key_file(b"usable-key", usable + b"\n")
                hit_dir = os.path.join(self.root, "m1-usable")
                self._write_file(hit_dir, "a.log", b"k=" + usable + b"\n")
                res = scan_for_key(key_path, [hit_dir])
                self.assertEqual(res.status, STATUS_HIT)
                self._assert_no_key_anywhere(res, usable)
                for member in ErrorClass:
                    self._assert_no_key_anywhere(
                        KeyScanResult(STATUS_ERROR, 12, 90, member), usable
                    )

        # A symlinked key path is refused unread. Its error text may share
        # bytes only with keys that would be refused if read directly.
        target = self._write_key_file("symlink.key", b"symlink\n")
        link = os.path.join(self.key_dir, "symlink-link")
        os.symlink(target, link)
        self.assertEqual(
            scan_for_key(link, [self.scan_root]).error_class,
            ErrorClass.KEY_FILE_SYMLINK,
        )
        self.assertEqual(
            scan_for_key(target, [self.scan_root]).error_class,
            ErrorClass.KEY_IN_OUTPUT_VOCABULARY,
        )
        self.assertFalse(hasattr(ErrorClass, "OUTPUT_COLLISION"))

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
                "whitespace",
                self._write_key_file(b"ws-" + key, b"   \r\n\t\n"),
                ErrorClass.KEY_FILE_EMPTY,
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
                self.assertEqual(
                    json.loads(audit_record(res))["error_class"], expected.value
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

        # Negative control: partial key prefix straddling 1 MiB must stay clean.
        clean_big_dir = os.path.join(self.root, "boundary-clean")
        partial = self.fake_key_bytes[:-1]
        self._write_file(
            clean_big_dir,
            "clean.bin",
            (b"A" * (CHUNK_SIZE - 4)) + partial + (b"Z" * 128),
        )
        clean_res = scan_for_key(self.key_file, [clean_big_dir])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertEqual(clean_res.hit_count, 0)
        self.assertEqual(clean_res.file_count, 1)

        # Edge case: 1-byte key (overlap == 0) across > 1 MiB file.
        one_byte_key = self._write_key_file("one.key", b"Q\n", 0o600)
        one_dir = os.path.join(self.root, "one-byte-case")
        self._write_file(one_dir, "after_chunk.bin", (b"x" * CHUNK_SIZE) + b"Q")
        one_res = scan_for_key(one_byte_key, [one_dir])
        self.assertEqual(one_res.status, STATUS_HIT)
        self.assertEqual(one_res.hit_count, 1)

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
        slash_key = b"synth-dir/synth-leaf"
        slash_key_file = self._write_key_file("slash.key", slash_key + b"\n")
        slash_root = os.path.join(self.root, "k3-slash")
        self._write_file(slash_root, os.path.join("synth-dir", "synth-leaf"), b"clean\n")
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


if __name__ == "__main__":
    unittest.main()
