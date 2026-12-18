"""Tests for src/workro/vm_keyscan.py (VM writer key leak scan module, K1-K7).

All fixtures use synthetic data inside a test-owned temporary directory
resolved with ``os.path.realpath``. No test reads any path under the user's
home directory, touches the network, or starts a subprocess.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from workro import vm_keyscan
from workro.vm_keyscan import (
    CHUNK_SIZE,
    DEFAULT_ARTIFACT_CLASSES,
    MAX_REPORTED_HITS,
    REDACTED_PATH_PLACEHOLDER,
    STATUS_CLEAN,
    STATUS_ERROR,
    STATUS_HIT,
    KeyScanResult,
    format_zero_hit_record,
    scan_for_key,
)


def _synthetic_fake_key() -> str:
    """Build a synthetic, low-entropy fake key strictly for test fixtures."""
    return "-".join(("synth", "vm", "gateway", "fixture", "0001"))


class TestVmKeyscan(unittest.TestCase):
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

    def _restore_mode(self, path: str, mode: int) -> None:
        try:
            if os.path.lexists(path):
                os.chmod(path, mode)
        except OSError:
            pass

    def _write_key_file(self, name: str, data: bytes, mode: int = 0o600) -> str:
        path = os.path.join(self.key_dir, name)
        with open(path, "wb") as fh:
            fh.write(data)
        os.chmod(path, mode)
        self.addCleanup(self._restore_mode, path, 0o600)
        return path

    def _write_file(self, base_dir: str, rel_path: str, data: bytes) -> str:
        full_path = os.path.join(base_dir, rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as fh:
            fh.write(data)
        return full_path

    def _assert_no_key_in_outputs(
        self,
        res: KeyScanResult,
        formatted_line: str,
        key: str,
        key_bytes: bytes,
    ) -> None:
        self.assertNotIn(key, res.status)
        self.assertNotIn(key, res.error or "")
        for hit_name in res.hits:
            self.assertNotIn(key, hit_name)
            self.assertNotIn(key_bytes, os.fsencode(hit_name))
        self.assertNotIn(key, repr(res))
        self.assertNotIn(key, str(res))
        self.assertNotIn(key, formatted_line)
        self.assertNotIn(key_bytes, formatted_line.encode("utf-8"))

    # K1 (first): planted fake key in one file of a temp tree -> hit, relative
    # name reported, and fake key bytes appear nowhere in returned value, repr,
    # formatted line, or any exception text.
    def test_k1_planted_key_hit_reported_relative_and_never_leaks(self) -> None:
        self._write_file(self.scan_root, "spec.json", b'{"task":"k1"}\n')
        self._write_file(
            self.scan_root,
            os.path.join("logs", "writer.log"),
            b"start\ntoken=" + self.fake_key_bytes + b"\nend\n",
        )
        self._write_file(self.scan_root, "patch.diff", b"diff --git a/x b/x\n")

        res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual(res.hits, ("logs/writer.log",))
        self.assertEqual(res.file_count, 3)
        self.assertIsNone(res.error)

        line = format_zero_hit_record("run-k1-001", res)
        self._assert_no_key_in_outputs(res, line, self.fake_key, self.fake_key_bytes)
        parsed = json.loads(line)
        self.assertEqual(parsed["run_id"], "run-k1-001")
        self.assertEqual(parsed["result"], STATUS_HIT)
        self.assertEqual(parsed["file_count"], 3)

        # Even if caller passes a bad run_id containing the fake key to the
        # formatter, the raised ValueError must not echo the key text.
        with self.assertRaises(ValueError) as ctx:
            format_zero_hit_record(f"bad\n{self.fake_key}", res)
        self.assertNotIn(self.fake_key, str(ctx.exception))
        self.assertNotIn(self.fake_key, repr(ctx.exception))

        # Cap check: at most five hit names are reported, relative to the root.
        many_root = os.path.join(self.root, "many-hits")
        os.makedirs(many_root)
        for idx in range(7):
            self._write_file(
                many_root,
                os.path.join("sub", f"hit-{idx:02d}.log"),
                b"leaked:" + self.fake_key_bytes + b"\n",
            )
        many_res = scan_for_key(self.key_file, [many_root])
        self.assertEqual(many_res.status, STATUS_HIT)
        self.assertEqual(len(many_res.hits), MAX_REPORTED_HITS)
        self.assertEqual(
            many_res.hits,
            tuple(f"sub/hit-{idx:02d}.log" for idx in range(MAX_REPORTED_HITS)),
        )
        self._assert_no_key_in_outputs(
            many_res,
            format_zero_hit_record("run-k1-cap", many_res),
            self.fake_key,
            self.fake_key_bytes,
        )

    # K2: key split across a 1 MiB chunk boundary is found.
    def test_k2_key_split_across_1mib_chunk_boundary(self) -> None:
        offsets = (
            CHUNK_SIZE - 5,
            CHUNK_SIZE - 1,
            CHUNK_SIZE - (len(self.fake_key_bytes) - 1),
        )
        for idx, offset in enumerate(offsets):
            case_dir = os.path.join(self.root, f"boundary-{idx}")
            os.makedirs(case_dir)
            payload = (b"A" * offset) + self.fake_key_bytes + (b"B" * 256)
            self._write_file(case_dir, "big.bin", payload)

            res = scan_for_key(self.key_file, [case_dir])
            self.assertEqual(res.status, STATUS_HIT, msg=f"missed split at offset={offset}")
            self.assertEqual(res.hits, ("big.bin",))
            self.assertEqual(res.file_count, 1)
            self._assert_no_key_in_outputs(
                res,
                format_zero_hit_record(f"run-k2-{idx}", res),
                self.fake_key,
                self.fake_key_bytes,
            )

        # Negative control: partial key prefix straddling 1 MiB must stay clean.
        clean_big_dir = os.path.join(self.root, "boundary-clean")
        os.makedirs(clean_big_dir)
        partial = self.fake_key_bytes[:-1]
        self._write_file(
            clean_big_dir,
            "clean.bin",
            (b"A" * (CHUNK_SIZE - 4)) + partial + (b"Z" * 128),
        )
        clean_res = scan_for_key(self.key_file, [clean_big_dir])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertEqual(clean_res.hits, ())
        self.assertEqual(clean_res.file_count, 1)

        # Edge case: 1-byte key (overlap == 0) across > 1 MiB file.
        one_byte_key = self._write_key_file("one.key", b"Q\n", 0o600)
        one_dir = os.path.join(self.root, "one-byte-case")
        os.makedirs(one_dir)
        self._write_file(one_dir, "after_chunk.bin", (b"x" * CHUNK_SIZE) + b"Q")
        one_res = scan_for_key(one_byte_key, [one_dir])
        self.assertEqual(one_res.status, STATUS_HIT)
        self.assertEqual(one_res.hits, ("after_chunk.bin",))

    # K3: file or directory name containing the key is a hit reported as the
    # fixed placeholder, never the name.
    def test_k3_filename_and_dirname_containing_key_redacted_to_placeholder(self) -> None:
        # Case A: file name contains key, body is clean.
        file_dir = os.path.join(self.root, "k3-file")
        os.makedirs(file_dir)
        self._write_file(file_dir, f"trace-{self.fake_key}.log", b"clean body\n")
        res_file = scan_for_key(self.key_file, [file_dir])
        self.assertEqual(res_file.status, STATUS_HIT)
        self.assertEqual(res_file.hits, (REDACTED_PATH_PLACEHOLDER,))
        self._assert_no_key_in_outputs(
            res_file,
            format_zero_hit_record("run-k3-file", res_file),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Case B: directory name contains key, body inside is clean.
        dir_case = os.path.join(self.root, "k3-dir")
        os.makedirs(dir_case)
        self._write_file(
            dir_case,
            os.path.join(f"dir-{self.fake_key}", "clean.txt"),
            b"nothing secret inside\n",
        )
        res_dir = scan_for_key(self.key_file, [dir_case])
        self.assertEqual(res_dir.status, STATUS_HIT)
        self.assertEqual(res_dir.hits, (REDACTED_PATH_PLACEHOLDER,))
        self._assert_no_key_in_outputs(
            res_dir,
            format_zero_hit_record("run-k3-dir", res_dir),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Case C: directory name contains key AND file body inside also contains key.
        both_case = os.path.join(self.root, "k3-both")
        os.makedirs(both_case)
        self._write_file(
            both_case,
            os.path.join(f"dir-{self.fake_key}", "leaked.txt"),
            b"body=" + self.fake_key_bytes + b"\n",
        )
        res_both = scan_for_key(self.key_file, [both_case])
        self.assertEqual(res_both.status, STATUS_HIT)
        self.assertTrue(all(h == REDACTED_PATH_PLACEHOLDER for h in res_both.hits))
        self._assert_no_key_in_outputs(
            res_both,
            format_zero_hit_record("run-k3-both", res_both),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Case D: direct file path whose basename contains the key.
        direct_path = self._write_file(
            self.root,
            f"direct-{self.fake_key}.json",
            b"{}\n",
        )
        res_direct = scan_for_key(self.key_file, [direct_path])
        self.assertEqual(res_direct.status, STATUS_HIT)
        self.assertEqual(res_direct.hits, (REDACTED_PATH_PLACEHOLDER,))
        self._assert_no_key_in_outputs(
            res_direct,
            format_zero_hit_record("run-k3-direct", res_direct),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Case E: key containing '/' spanned across dir/file relative path.
        slash_key = "synth-dir/synth-leaf"
        slash_key_file = self._write_key_file(
            "slash.key", slash_key.encode("utf-8") + b"\n", 0o600
        )
        slash_root = os.path.join(self.root, "k3-slash")
        os.makedirs(slash_root)
        self._write_file(
            slash_root,
            os.path.join("synth-dir", "synth-leaf"),
            b"clean body\n",
        )
        res_slash = scan_for_key(slash_key_file, [slash_root])
        self.assertEqual(res_slash.status, STATUS_HIT)
        self.assertEqual(res_slash.hits, (REDACTED_PATH_PLACEHOLDER,))
        self._assert_no_key_in_outputs(
            res_slash,
            format_zero_hit_record("run-k3-slash", res_slash),
            slash_key,
            slash_key.encode("utf-8"),
        )

    # K4: symlinks are not followed (a symlink to a file holding the key
    # outside the root is not a hit).
    def test_k4_symlinks_not_followed(self) -> None:
        outside_secret = self._write_file(
            self.outside_dir,
            "secret.txt",
            b"external=" + self.fake_key_bytes + b"\n",
        )
        # Negative check: scanning outside_dir directly really is a hit.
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
        self.assertEqual(res.hits, ())
        self.assertEqual(res.file_count, 1)
        self.assertIsNone(res.error)

        # Top-level symlink targets (including trailing slash on dir symlink)
        # are also never followed.
        top_res = scan_for_key(
            self.key_file,
            [file_link, dir_link, dir_link + os.sep],
        )
        self.assertEqual(top_res.status, STATUS_CLEAN)
        self.assertEqual(top_res.hits, ())
        self.assertEqual(top_res.file_count, 0)

    # K5: unreadable file, unreadable key file, empty key file, key file with
    # group or world bits, key file not a regular file: each is error, never clean.
    def test_k5_fail_closed_error_conditions(self) -> None:
        self._write_file(self.scan_root, "ok.txt", b"clean\n")

        # 1. Unreadable file in scanned tree.
        unreadable_dir = os.path.join(self.root, "k5-unreadable-file")
        os.makedirs(unreadable_dir)
        unreadable_file = self._write_file(unreadable_dir, "locked.txt", b"clean\n")
        os.chmod(unreadable_file, 0o000)
        self.addCleanup(self._restore_mode, unreadable_file, 0o600)
        res = scan_for_key(self.key_file, [unreadable_dir])
        self.assertEqual(res.status, STATUS_ERROR)
        self.assertEqual(res.hits, ())
        self.assertIsNotNone(res.error)

        # 2. Unreadable subdirectory in scanned tree (walk error).
        walk_err_dir = os.path.join(self.root, "k5-walk-err")
        locked_sub = os.path.join(walk_err_dir, "locked-sub")
        os.makedirs(locked_sub)
        self._write_file(locked_sub, "inner.txt", b"clean\n")
        os.chmod(locked_sub, 0o000)
        self.addCleanup(self._restore_mode, locked_sub, 0o700)
        if os.geteuid() != 0:
            res = scan_for_key(self.key_file, [walk_err_dir])
            self.assertEqual(res.status, STATUS_ERROR)
            self.assertEqual(res.hits, ())
            self.assertIsNotNone(res.error)

        # 3. Missing target path and empty target list.
        res_missing = scan_for_key(
            self.key_file,
            [os.path.join(self.root, "does-not-exist")],
        )
        self.assertEqual(res_missing.status, STATUS_ERROR)
        res_empty_paths = scan_for_key(self.key_file, [])
        self.assertEqual(res_empty_paths.status, STATUS_ERROR)
        res_str_paths = scan_for_key(self.key_file, self.scan_root)  # type: ignore[arg-type]
        self.assertEqual(res_str_paths.status, STATUS_ERROR)

        # 4. Unreadable key file and missing key file.
        locked_key = self._write_key_file("locked.key", self.fake_key_bytes, 0o000)
        res_locked_key = scan_for_key(locked_key, [self.scan_root])
        self.assertEqual(res_locked_key.status, STATUS_ERROR)
        res_no_key = scan_for_key(
            os.path.join(self.key_dir, "absent.key"),
            [self.scan_root],
        )
        self.assertEqual(res_no_key.status, STATUS_ERROR)

        # 5. Empty key file and whitespace-only key file.
        empty_key = self._write_key_file("empty.key", b"", 0o600)
        self.assertEqual(scan_for_key(empty_key, [self.scan_root]).status, STATUS_ERROR)
        ws_key = self._write_key_file("ws.key", b"   \r\n\t\n", 0o600)
        self.assertEqual(scan_for_key(ws_key, [self.scan_root]).status, STATUS_ERROR)

        # 6. Key file with group, world, or execute bits is error; 0400 is clean.
        for bad_mode in (0o640, 0o604, 0o644, 0o660, 0o666, 0o700, 0o601, 0o610):
            bad_key = self._write_key_file(
                f"bad-{bad_mode:04o}.key",
                self.fake_key_bytes,
                bad_mode,
            )
            bad_res = scan_for_key(bad_key, [self.scan_root])
            self.assertEqual(
                bad_res.status,
                STATUS_ERROR,
                msg=f"mode {bad_mode:04o} must be error",
            )
            self.assertEqual(bad_res.error, "key_file_permissions")

        strict_key = self._write_key_file("strict-0400.key", self.fake_key_bytes, 0o400)
        self.assertEqual(scan_for_key(strict_key, [self.scan_root]).status, STATUS_CLEAN)

        # 7. Key file not a regular file: directory, symlink, and FIFO.
        dir_as_key = os.path.join(self.key_dir, "dir-key")
        os.makedirs(dir_as_key, mode=0o600)
        self.addCleanup(self._restore_mode, dir_as_key, 0o700)
        self.assertEqual(scan_for_key(dir_as_key, [self.scan_root]).status, STATUS_ERROR)

        symlink_key = os.path.join(self.key_dir, "link.key")
        os.symlink(self.key_file, symlink_key)
        self.assertEqual(scan_for_key(symlink_key, [self.scan_root]).status, STATUS_ERROR)

        fifo_key = os.path.join(self.key_dir, "fifo.key")
        os.mkfifo(fifo_key, 0o600)
        self.assertEqual(scan_for_key(fifo_key, [self.scan_root]).status, STATUS_ERROR)

        # 8. Key file not owned by current user (mocked uid mismatch without
        # reading any path outside the temp dir).
        real_st = os.lstat(self.key_file)
        other_uid = os.geteuid() + 1
        fake_st = os.stat_result(
            (
                real_st.st_mode,
                real_st.st_ino,
                real_st.st_dev,
                real_st.st_nlink,
                other_uid,
                real_st.st_gid,
                real_st.st_size,
                real_st.st_atime,
                real_st.st_mtime,
                real_st.st_ctime,
            )
        )
        with mock.patch("workro.vm_keyscan.os.lstat", return_value=fake_st):
            owner_res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(owner_res.status, STATUS_ERROR)
        self.assertEqual(owner_res.error, "key_file_owner")

        # 9. Non-regular entry (FIFO) inside scanned tree -> error, no hang.
        fifo_tree = os.path.join(self.root, "k5-fifo-tree")
        os.makedirs(fifo_tree)
        os.mkfifo(os.path.join(fifo_tree, "pipe.fifo"), 0o600)
        fifo_res = scan_for_key(self.key_file, [fifo_tree])
        self.assertEqual(fifo_res.status, STATUS_ERROR)
        self.assertEqual(fifo_res.error, "non_regular_entry")

    # K6: clean tree -> clean, and the formatted zero-hit line names run id,
    # artifact classes (patch, run JSON, ledger, spec, both tarball copies, logs),
    # file count, and result, with no key bytes and no artifact contents.
    def test_k6_clean_tree_and_zero_hit_record_line(self) -> None:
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
        self.assertEqual(res.hits, ())
        self.assertEqual(res.file_count, len(artifact_files))
        self.assertIsNone(res.error)

        line = format_zero_hit_record("run-s9-clean-001", res)
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self._assert_no_key_in_outputs(res, line, self.fake_key, self.fake_key_bytes)
        self.assertNotIn(sentinel_body, line)

        parsed = json.loads(line)
        self.assertEqual(parsed["run_id"], "run-s9-clean-001")
        self.assertEqual(parsed["file_count"], 7)
        self.assertEqual(parsed["result"], STATUS_CLEAN)
        self.assertEqual(tuple(parsed["artifact_classes"]), DEFAULT_ARTIFACT_CLASSES)
        self.assertEqual(
            parsed["artifact_classes"],
            [
                "patch",
                "run_json",
                "ledger",
                "spec",
                "tarball_base",
                "tarball_staged",
                "logs",
            ],
        )

        # Formatter rejects invalid inputs cleanly.
        for bad_run_id in ("", "   ", "run with space", "run\nid", 123):
            with self.assertRaises(ValueError):
                format_zero_hit_record(bad_run_id, res)  # type: ignore[arg-type]
        for bad_classes in ((), "patch", ["patch", "patch"], ["BAD CLASS"]):
            with self.assertRaises(ValueError):
                format_zero_hit_record(
                    "run-s9-clean-001",
                    res,
                    artifact_classes=bad_classes,  # type: ignore[arg-type]
                )
        with self.assertRaises(ValueError):
            format_zero_hit_record("run-s9-clean-001", KeyScanResult(status="bogus"))

    # K7: the key never enters argv: the module runs in process and starts no
    # subprocess (assert with patched subprocess recording calls).
    def test_k7_in_process_no_subprocess_and_key_never_in_argv_or_env(self) -> None:
        self._write_file(self.scan_root, "clean.txt", b"safe\n")
        hit_dir = os.path.join(self.root, "k7-hit")
        os.makedirs(hit_dir)
        self._write_file(hit_dir, "leaked.txt", b"val=" + self.fake_key_bytes + b"\n")

        recorded_calls = []

        def _record(name: str):
            def _wrapper(*args, **kwargs):
                recorded_calls.append((name, args, kwargs))
                raise AssertionError(f"unexpected subprocess call: {name}")

            return _wrapper

        argv_before = list(sys.argv)
        env_before = dict(os.environ)

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(subprocess, "Popen", side_effect=_record("Popen"))
            )
            stack.enter_context(
                mock.patch.object(subprocess, "run", side_effect=_record("run"))
            )
            stack.enter_context(
                mock.patch.object(subprocess, "call", side_effect=_record("call"))
            )
            stack.enter_context(
                mock.patch.object(
                    subprocess, "check_call", side_effect=_record("check_call")
                )
            )
            stack.enter_context(
                mock.patch.object(
                    subprocess, "check_output", side_effect=_record("check_output")
                )
            )
            stack.enter_context(
                mock.patch.object(os, "system", side_effect=_record("os.system"))
            )
            clean_res = scan_for_key(self.key_file, [self.scan_root])
            hit_res = scan_for_key(self.key_file, [hit_dir])
            err_res = scan_for_key(
                os.path.join(self.key_dir, "missing.key"),
                [self.scan_root],
            )
            _ = format_zero_hit_record("run-k7-clean", clean_res)
            _ = format_zero_hit_record("run-k7-hit", hit_res)
            _ = format_zero_hit_record("run-k7-err", err_res)

        self.assertEqual(recorded_calls, [])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertEqual(hit_res.status, STATUS_HIT)
        self.assertEqual(err_res.status, STATUS_ERROR)
        self.assertEqual(sys.argv, argv_before)
        self.assertEqual(dict(os.environ), env_before)
        self.assertFalse(any(self.fake_key in arg for arg in sys.argv))
        self.assertFalse(
            any(
                self.fake_key in k or self.fake_key in v
                for k, v in os.environ.items()
            )
        )
        # Module itself must not even bind subprocess.
        self.assertFalse(hasattr(vm_keyscan, "subprocess"))

    # Regression for review finding 1: formatted audit line must never contain
    # key bytes even when run_id or artifact_classes pass regex validation.
    def test_format_zero_hit_record_rejects_key_bytes_in_valid_fields(self) -> None:
        self._write_file(self.scan_root, "clean.txt", b"safe content\n")
        clean_res = scan_for_key(self.key_file, [self.scan_root])
        self.assertEqual(clean_res.status, STATUS_CLEAN)
        self.assertNotIn(self.fake_key, repr(clean_res))
        self.assertNotIn(self.fake_key, repr(vars(clean_res)))

        # Exact reproducer: valid run_id "run-" + synthetic key must be rejected
        # without echoing key bytes in exception text.
        with self.assertRaises(ValueError) as ctx:
            format_zero_hit_record(f"run-{self.fake_key}", clean_res)
        self.assertNotIn(self.fake_key, str(ctx.exception))
        self.assertNotIn(self.fake_key, repr(ctx.exception))

        # Valid artifact_classes entry containing the key must also be rejected.
        with self.assertRaises(ValueError) as cls_ctx:
            format_zero_hit_record(
                "run-safe-001",
                clean_res,
                artifact_classes=[self.fake_key],
            )
        self.assertNotIn(self.fake_key, str(cls_ctx.exception))
        self.assertNotIn(self.fake_key, repr(cls_ctx.exception))

        # Key spanning JSON structure of the serialized record must be rejected.
        json_span_key = 'patch","run_json'
        json_key_file = self._write_key_file(
            "json-span.key", json_span_key.encode("utf-8") + b"\n", 0o600
        )
        span_res = scan_for_key(json_key_file, [self.scan_root])
        self.assertEqual(span_res.status, STATUS_CLEAN)
        with self.assertRaises(ValueError) as span_ctx:
            format_zero_hit_record("run-safe-002", span_res)
        self.assertNotIn(json_span_key, str(span_ctx.exception))
        self.assertNotIn(json_span_key, repr(span_ctx.exception))

        # Hit and post-key-load error results must also guard run_id.
        hit_dir = os.path.join(self.root, "f1-hit")
        os.makedirs(hit_dir)
        self._write_file(hit_dir, "leaked.log", b"k=" + self.fake_key_bytes + b"\n")
        hit_res = scan_for_key(self.key_file, [hit_dir])
        self.assertEqual(hit_res.status, STATUS_HIT)
        with self.assertRaises(ValueError) as hit_ctx:
            format_zero_hit_record(f"run-{self.fake_key}", hit_res)
        self.assertNotIn(self.fake_key, str(hit_ctx.exception))

        err_res = scan_for_key(
            self.key_file, [os.path.join(self.root, "missing-dir")]
        )
        self.assertEqual(err_res.status, STATUS_ERROR)
        with self.assertRaises(ValueError) as err_ctx:
            format_zero_hit_record(f"run-{self.fake_key}", err_res)
        self.assertNotIn(self.fake_key, str(err_ctx.exception))

    # Regression for review finding 2: K4 requires scanning without following
    # symlinks, including string paths like tree/link/. and .. traversals.
    def test_k4_symlink_dot_and_dotdot_targets_not_followed(self) -> None:
        self._write_file(
            self.outside_dir,
            "outside.log",
            b"leaked=" + self.fake_key_bytes + b"\n",
        )
        os.makedirs(os.path.join(self.outside_dir, "sub"))

        tree = os.path.join(self.root, "k4-tree")
        os.makedirs(tree)
        link_path = os.path.join(tree, "link")
        os.symlink(self.outside_dir, link_path)

        # Scanning tree skips the symlink.
        tree_res = scan_for_key(self.key_file, [tree])
        self.assertEqual(tree_res.status, STATUS_CLEAN)
        self.assertEqual(tree_res.hits, ())
        self.assertEqual(tree_res.file_count, 0)

        # Exact reproducer and trailing-dot / dotdot variants must NOT follow link.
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
                res.status,
                STATUS_CLEAN,
                msg=f"symlink target {sym_target!r} must not be followed",
            )
            self.assertEqual(res.hits, ())
            self.assertEqual(res.file_count, 0)
            self.assertIsNone(res.error)

        # Directory-forcing suffix on a regular file is an error, not a regular scan.
        regular_file = self._write_file(tree, "regular.txt", b"clean\n")
        for bad_reg in (regular_file + "/", regular_file + "/."):
            bad_res = scan_for_key(self.key_file, [bad_reg])
            self.assertEqual(bad_res.status, STATUS_ERROR)
            self.assertEqual(bad_res.error, "walk_error")

        # Key file with trailing /. or symlink/. must also fail closed.
        key_link = os.path.join(self.key_dir, "key-link")
        os.symlink(self.key_file, key_link)
        for bad_key in (self.key_file + "/.", self.key_file + "/", key_link + "/."):
            kres = scan_for_key(bad_key, [tree])
            self.assertEqual(kres.status, STATUS_ERROR)
            self.assertEqual(kres.error, "key_file_not_regular")

    # Regression for review finding 3: K5 requires error for an unreadable
    # artifact even when a readable file in the same tree contains the key.
    def test_k5_unreadable_artifact_error_not_masked_by_hit(self) -> None:
        # Exact reproducer: tree with mode 000 file -> error(unreadable_file),
        # then add a readable log with the planted fake key and rescan.
        mixed_dir = os.path.join(self.root, "k5-mixed")
        os.makedirs(mixed_dir)
        locked = self._write_file(mixed_dir, "locked.txt", b"clean\n")
        os.chmod(locked, 0o000)
        self.addCleanup(self._restore_mode, locked, 0o600)

        before = scan_for_key(self.key_file, [mixed_dir])
        self.assertEqual(before.status, STATUS_ERROR)
        self.assertEqual(before.error, "unreadable_file")
        self.assertEqual(before.hits, ())

        # Add a readable log with the key sorting after locked.txt.
        self._write_file(
            mixed_dir,
            "z-leaked.log",
            b"token=" + self.fake_key_bytes + b"\n",
        )
        after = scan_for_key(self.key_file, [mixed_dir])
        self.assertEqual(after.status, STATUS_ERROR)
        self.assertEqual(after.error, "unreadable_file")
        self.assertEqual(after.file_count, 2)
        self.assertEqual(after.hits, ("z-leaked.log",))
        self._assert_no_key_in_outputs(
            after,
            format_zero_hit_record("run-k5-mixed-after", after),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Also check reverse alphabetical order (hit before unreadable file).
        rev_dir = os.path.join(self.root, "k5-mixed-rev")
        os.makedirs(rev_dir)
        self._write_file(
            rev_dir,
            "00-leaked.log",
            b"token=" + self.fake_key_bytes + b"\n",
        )
        rev_locked = self._write_file(rev_dir, "zz-locked.txt", b"clean\n")
        os.chmod(rev_locked, 0o000)
        self.addCleanup(self._restore_mode, rev_locked, 0o600)

        rev_res = scan_for_key(self.key_file, [rev_dir])
        self.assertEqual(rev_res.status, STATUS_ERROR)
        self.assertEqual(rev_res.error, "unreadable_file")
        self.assertEqual(rev_res.file_count, 2)
        self.assertEqual(rev_res.hits, ("00-leaked.log",))

        # Unreadable file whose OWN filename contains the key must still report
        # unreadable_file error and redact the hit name.
        named_locked_dir = os.path.join(self.root, "k5-named-locked")
        os.makedirs(named_locked_dir)
        named_locked = self._write_file(
            named_locked_dir,
            f"locked-{self.fake_key}.log",
            b"clean\n",
        )
        os.chmod(named_locked, 0o000)
        self.addCleanup(self._restore_mode, named_locked, 0o600)

        named_res = scan_for_key(self.key_file, [named_locked_dir])
        self.assertEqual(named_res.status, STATUS_ERROR)
        self.assertEqual(named_res.error, "unreadable_file")
        self.assertEqual(named_res.hits, (REDACTED_PATH_PLACEHOLDER,))
        self._assert_no_key_in_outputs(
            named_res,
            format_zero_hit_record("run-k5-named-locked", named_res),
            self.fake_key,
            self.fake_key_bytes,
        )

        # Non-regular FIFO + readable leaked file must also return error.
        fifo_hit_dir = os.path.join(self.root, "k5-fifo-hit")
        os.makedirs(fifo_hit_dir)
        os.mkfifo(os.path.join(fifo_hit_dir, "pipe.fifo"), 0o600)
        self._write_file(
            fifo_hit_dir,
            "leaked.log",
            b"token=" + self.fake_key_bytes + b"\n",
        )
        fifo_hit_res = scan_for_key(self.key_file, [fifo_hit_dir])
        self.assertEqual(fifo_hit_res.status, STATUS_ERROR)
        self.assertEqual(fifo_hit_res.error, "non_regular_entry")
        self.assertEqual(fifo_hit_res.hits, ("leaked.log",))

    # ------------------------------------------------------------------
    # Round 2 review findings F1-F7 (each red on the round 1 module).
    # ------------------------------------------------------------------

    def _assert_never_renders(self, res: KeyScanResult, key: str) -> None:
        key_bytes = key.encode("utf-8")
        for text in (repr(res), str(res), ascii(res), json.dumps(list(res.hits))):
            self.assertNotIn(key, text)
            self.assertNotIn(key_bytes, text.encode("utf-8", "surrogateescape"))
        for hit_name in res.hits:
            self.assertNotIn(key_bytes, os.fsencode(hit_name))

    # F1: an intermediate symlink component is never followed, for targets
    # and for the key file path.
    def test_f1_intermediate_symlink_component_not_followed(self) -> None:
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
            self.assertEqual(res.hits, ())
            self.assertEqual(res.file_count, 0)
            self.assertIsNone(res.error)

        # Key file reached through a symlinked directory: never read.
        key_dir_link = os.path.join(self.root, "keys-link")
        os.symlink(self.key_dir, key_dir_link)
        self._write_file(self.scan_root, "ok.txt", b"clean\n")
        kres = scan_for_key(
            os.path.join(key_dir_link, os.path.basename(self.key_file)),
            [self.scan_root],
        )
        self.assertEqual(kres.status, STATUS_ERROR)
        self.assertEqual(kres.error, "key_file_not_regular")

    # F2: multi-level dot-dot behind a symlink behaves like the one-level case.
    def test_f2_multilevel_dotdot_through_symlink_not_followed(self) -> None:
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
            self.assertEqual(res.hits, ())
            self.assertEqual(res.file_count, 0)

        # Positive control: multi-level dot-dot over real directories works.
        real = os.path.join(tree, "real")
        os.makedirs(os.path.join(real, "a", "b"))
        self._write_file(real, "hit.log", b"k=" + self.fake_key_bytes + b"\n")
        res = scan_for_key(self.key_file, [os.path.join(real, "a", "b", "..", "..")])
        self.assertEqual(res.status, STATUS_HIT)
        self.assertEqual(res.hits, ("hit.log",))
        self.assertEqual(res.file_count, 1)

    # F3: the walk opens each child relative to its parent descriptor, so an
    # ancestor swapped for a symlink between listing and open stays inside.
    def test_f3_ancestor_swapped_for_symlink_during_walk(self) -> None:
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
        self.assertNotEqual(res.status, STATUS_HIT, msg="walk left the tree")
        self.assertEqual(res.status, STATUS_CLEAN)
        self.assertEqual(res.hits, ())
        self.assertEqual(res.file_count, 1)

    # F4: a dot-dot step that cannot be checked (no search permission) is an
    # error, never dropped into a clean result.
    def test_f4_inaccessible_dotdot_step_is_error(self) -> None:
        tree = os.path.join(self.root, "f4-tree")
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
        self.assertEqual(res.error, "walk_error")
        self.assertEqual(res.hits, ())

    # F5: a hit name whose escaped rendering completes the key is redacted, so
    # the key never appears in repr/str/ascii of any result.
    def test_f5_escaped_hit_name_cannot_render_key(self) -> None:
        escape_key = "x01synth-escape-tail-0042"
        escape_key_file = self._write_key_file(
            "escape.key", escape_key.encode("utf-8") + b"\n", 0o600
        )
        tree = os.path.join(self.root, "f5-tree")
        os.makedirs(tree)
        crafted = "\x01synth-escape-tail-0042"
        self.assertNotIn(escape_key, crafted)
        self.assertIn(escape_key, repr(crafted))
        crafted_path = self._write_file(
            tree, crafted, b"v=" + escape_key.encode("utf-8") + b"\n"
        )

        for targets in ([tree], [crafted_path]):
            res = scan_for_key(escape_key_file, targets)
            self.assertEqual(res.status, STATUS_HIT)
            self.assertEqual(res.hits, (REDACTED_PATH_PLACEHOLDER,))
            self._assert_never_renders(res, escape_key)
            line = format_zero_hit_record("run-f5-001", res)
            self.assertNotIn(escape_key, line)

    # F6: the audit line never holds key bytes, even for an error result that
    # carries no fingerprint and a run id that embeds the key.
    def test_f6_unfingerprinted_error_result_never_echoes_run_id_key(self) -> None:
        loose_key = self._write_key_file("loose.key", self.fake_key_bytes + b"\n", 0o644)
        self._write_file(self.scan_root, "ok.txt", b"clean\n")
        perm_res = scan_for_key(loose_key, [self.scan_root])
        self.assertEqual(perm_res.status, STATUS_ERROR)
        self.assertEqual(perm_res.error, "key_file_permissions")
        missing_res = scan_for_key(
            os.path.join(self.key_dir, "absent.key"), [self.scan_root]
        )
        manual_res = KeyScanResult(status=STATUS_ERROR)

        leaky_run_id = f"run-{self.fake_key}"
        for res in (perm_res, missing_res, manual_res):
            line = format_zero_hit_record(leaky_run_id, res)
            self.assertNotIn(self.fake_key, line)
            self.assertNotIn(self.fake_key_bytes, line.encode("utf-8"))
            parsed = json.loads(line)
            self.assertEqual(parsed["run_id"], vm_keyscan.REDACTED_RUN_ID)
            self.assertNotIn("run_id_sha256", parsed)
            self.assertEqual(parsed["result"], STATUS_ERROR)
            self.assertEqual(tuple(parsed["artifact_classes"]), DEFAULT_ARTIFACT_CLASSES)
            # Custom class names cannot be proven key-free without a key.
            with self.assertRaises(ValueError) as ctx:
                format_zero_hit_record(
                    "run-f6-001", res, artifact_classes=[self.fake_key]
                )
            self.assertNotIn(self.fake_key, str(ctx.exception))

    # F7: any read error makes the result an error even when a file hits, and
    # a run id cannot carry the key into the line via a stripped result.
    def test_f7_read_error_beats_hit_and_run_id_validated(self) -> None:
        tree = os.path.join(self.root, "f7-tree")
        os.makedirs(tree)
        self._write_file(tree, "a-hit.log", b"k=" + self.fake_key_bytes + b"\n")
        failing = self._write_file(
            tree,
            "b-big.bin",
            self.fake_key_bytes + (b"C" * (CHUNK_SIZE + 64)),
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
        self.assertEqual(res.error, "unreadable_file")
        self.assertEqual(res.hits, ("a-hit.log",))
        self.assertEqual(res.file_count, 2)

        # A result copied without the scan fingerprint must not let a
        # valid-looking run id carry the key into the line.
        hit_res = scan_for_key(self.key_file, [os.path.join(tree, "a-hit.log")])
        self.assertEqual(hit_res.status, STATUS_HIT)
        stripped = dataclasses.replace(hit_res)
        line = format_zero_hit_record(f"run-{self.fake_key}", stripped)
        self.assertNotIn(self.fake_key, line)
        self.assertEqual(json.loads(line)["result"], STATUS_HIT)
        with self.assertRaises(ValueError) as ctx:
            format_zero_hit_record(f"run-{self.fake_key}", hit_res)
        self.assertNotIn(self.fake_key, str(ctx.exception))

    # Round 2 review, R1 (F6): with no fingerprint the line carries no value
    # derived from the run id (a digest of it could equal the key).
    def test_r1_unfingerprinted_line_has_no_run_id_derived_value(self) -> None:
        run_id = "run-r1-0001"
        derived_key = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:16]
        derived_file = self._write_key_file(
            "derived.key", derived_key.encode("utf-8") + b"\n", 0o600
        )
        os.chmod(derived_file, 0o200)  # owner may not read it
        self._write_file(self.scan_root, "ok.txt", b"clean\n")

        with contextlib.ExitStack() as stack:
            if os.geteuid() == 0:
                # Root ignores mode bits: refuse the key file open as the
                # kernel would for a non-root owner.
                derived_st = os.lstat(derived_file)
                real_open = os.open

                def _open(path, flags, *args, **kwargs):
                    fd = real_open(path, flags, *args, **kwargs)
                    if os.path.samestat(os.fstat(fd), derived_st):
                        os.close(fd)
                        raise PermissionError(13, "Permission denied")
                    return fd

                stack.enter_context(
                    mock.patch("workro.vm_keyscan.os.open", side_effect=_open)
                )
            res = scan_for_key(derived_file, [self.scan_root])

        self.assertEqual(res.status, STATUS_ERROR)
        self.assertEqual(res.error, "key_file_unreadable")
        line = format_zero_hit_record(run_id, res)
        self.assertNotIn(derived_key, line)
        parsed = json.loads(line)
        self.assertEqual(
            set(parsed), {"artifact_classes", "file_count", "result", "run_id"}
        )
        self.assertEqual(parsed["run_id"], vm_keyscan.REDACTED_RUN_ID)

    # Round 2 review, R2 (F1/F4): a directly addressed file under a directory
    # that permits search but not listing is still scanned.
    def test_r2_search_only_intermediate_directory_is_scanned(self) -> None:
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
        self.assertEqual(res.hits, ("artifact.log",))
        self.assertEqual(res.file_count, 1)
        self.assertIsNone(res.error)

    # Round 2 review, R3 (K1): a printable name that renders verbatim and
    # holds no key is reported, spaces included.
    def test_r3_printable_name_with_space_reported(self) -> None:
        tree = os.path.join(self.root, "r3-tree")
        path = self._write_file(
            tree, "build output.log", b"k=" + self.fake_key_bytes + b"\n"
        )
        for targets, expected in (
            ([path], "build output.log"),
            ([tree], "build output.log"),
        ):
            res = scan_for_key(self.key_file, targets)
            self.assertEqual(res.status, STATUS_HIT)
            self.assertEqual(res.hits, (expected,))
            self.assertNotIn(self.fake_key, repr(res))


if __name__ == "__main__":
    unittest.main()
