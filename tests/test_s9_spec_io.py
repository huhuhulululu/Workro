"""Sprint-9 s9-spec-io: atomic exclusive UTF-8 spec writer tests (synthetic data only)."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from workro.spec_io import write_exclusive_spec


class _FailingWriteFile:
    """Wrapper around a real binary file that injects an error during write()."""

    def __init__(self, inner, exc: BaseException, *, write_partial: bool = False) -> None:
        self._inner = inner
        self._exc = exc
        self._write_partial = write_partial

    @property
    def closed(self) -> bool:
        return self._inner.closed

    def write(self, data: bytes) -> int:
        if self._write_partial and data:
            self._inner.write(data[:1])
            self._inner.flush()
        raise self._exc

    def flush(self) -> None:
        self._inner.flush()

    def fileno(self) -> int:
        return self._inner.fileno()

    def close(self) -> None:
        self._inner.close()

    def __enter__(self) -> _FailingWriteFile:
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._inner.__exit__(exc_type, exc, tb)


class WriteExclusiveSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9-spec-io-")
        self.root = Path(os.path.realpath(self._td.name))

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_success_writes_exact_utf8_bytes_with_mode_0600(self) -> None:
        text = "synthetic-spec: v1\n中文内容：严格 UTF-8\nmark: \U0001f9ea\n"
        target_path = self.root / "attempt-1.spec.txt"
        write_exclusive_spec(target_path, text)

        self.assertEqual(target_path.read_bytes(), text.encode("utf-8"))
        st = os.lstat(target_path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(st.st_nlink, 1)
        self.assertEqual(os.listdir(self.root), ["attempt-1.spec.txt"])

        str_target = str(self.root / "empty.spec.txt")
        write_exclusive_spec(str_target, "")
        self.assertEqual(Path(str_target).read_bytes(), b"")
        self.assertEqual(stat.S_IMODE(os.lstat(str_target).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(self.root)), ["attempt-1.spec.txt", "empty.spec.txt"])

    def test_writes_private_temp_fsyncs_before_atomic_link(self) -> None:
        target = self.root / "ordered.spec.txt"
        events = []
        real_fsync = os.fsync
        real_link = os.link

        def spy_fsync(fd: int) -> None:
            events.append("fsync")
            self.assertFalse(os.path.lexists(target))
            entries = os.listdir(self.root)
            self.assertEqual(len(entries), 1)
            tmp_file = self.root / entries[0]
            tmp_st = os.lstat(tmp_file)
            self.assertEqual(stat.S_IMODE(tmp_st.st_mode), 0o600)
            self.assertEqual(tmp_file.read_bytes(), b"ordered-body\n")
            real_fsync(fd)

        def spy_link(src: str, dst: str) -> None:
            events.append("link")
            self.assertEqual(os.path.realpath(os.path.dirname(src)), str(self.root))
            self.assertEqual(dst, str(target))
            real_link(src, dst)

        with mock.patch("workro.spec_io.os.fsync", side_effect=spy_fsync), \
             mock.patch("workro.spec_io.os.link", side_effect=spy_link):
            write_exclusive_spec(target, "ordered-body\n")

        self.assertEqual(events, ["fsync", "link"])
        self.assertEqual(target.read_bytes(), b"ordered-body\n")
        self.assertEqual(os.listdir(self.root), ["ordered.spec.txt"])

    def test_existing_target_raises_file_exists_and_is_unchanged(self) -> None:
        target = self.root / "existing.spec.txt"
        original = b"original-spec-bytes\n"
        target.write_bytes(original)
        os.chmod(target, 0o644)
        before = os.lstat(target)

        with self.assertRaises(FileExistsError):
            write_exclusive_spec(target, "new-content-must-not-clobber")

        after = os.lstat(target)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o644)
        self.assertEqual(os.listdir(self.root), ["existing.spec.txt"])

    def test_concurrent_existing_target_at_publish_raises_file_exists_and_cleans_temp(self) -> None:
        target = self.root / "raced.spec.txt"
        winner_bytes = b"concurrent-winner\n"
        real_fsync = os.fsync

        def race_on_fsync(fd: int) -> None:
            real_fsync(fd)
            target.write_bytes(winner_bytes)

        with mock.patch("workro.spec_io.os.fsync", side_effect=race_on_fsync):
            with self.assertRaises(FileExistsError):
                write_exclusive_spec(target, "concurrent-loser\n")

        self.assertEqual(target.read_bytes(), winner_bytes)
        self.assertEqual(os.listdir(self.root), ["raced.spec.txt"])

    def test_lone_surrogate_fails_with_zero_filesystem_writes(self) -> None:
        target = self.root / "surrogate.spec.txt"
        missing_parent_target = self.root / "does-not-exist" / "surrogate.spec.txt"
        cases = ("\ud800", "prefix-\udfff-suffix", "\ud800\udc00")

        with mock.patch("workro.spec_io.tempfile.mkstemp") as mock_mkstemp, \
             mock.patch("workro.spec_io.os.link") as mock_link:
            for bad_text in cases:
                with self.subTest(bad_text=repr(bad_text)):
                    with self.assertRaises(UnicodeEncodeError):
                        write_exclusive_spec(target, bad_text)
                    with self.assertRaises(UnicodeEncodeError):
                        write_exclusive_spec(missing_parent_target, bad_text)
            mock_mkstemp.assert_not_called()
            mock_link.assert_not_called()

        self.assertEqual(os.listdir(self.root), [])

    def test_non_str_fails_with_zero_filesystem_writes(self) -> None:
        target = self.root / "nonstr.spec.txt"
        bad_inputs = (b"bytes", bytearray(b"ba"), None, 42, ["a"], {"k": "v"})

        with mock.patch("workro.spec_io.tempfile.mkstemp") as mock_mkstemp, \
             mock.patch("workro.spec_io.os.link") as mock_link:
            for bad_value in bad_inputs:
                with self.subTest(bad_type=type(bad_value).__name__):
                    with self.assertRaises(TypeError):
                        write_exclusive_spec(target, bad_value)  # type: ignore[arg-type]
            mock_mkstemp.assert_not_called()
            mock_link.assert_not_called()

        self.assertEqual(os.listdir(self.root), [])

    def test_symlink_parent_refused(self) -> None:
        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        link_parent = self.root / "link_parent"
        os.symlink(real_dir, link_parent)

        with self.assertRaises(OSError) as ctx:
            write_exclusive_spec(link_parent / "spec.txt", "blocked\n")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertNotIsInstance(ctx.exception, FileExistsError)
        self.assertEqual(os.listdir(real_dir), [])

        dangling_parent = self.root / "dangling_parent"
        os.symlink(self.root / "missing_dir", dangling_parent)
        with self.assertRaises(OSError) as ctx2:
            write_exclusive_spec(dangling_parent / "spec.txt", "blocked\n")
        self.assertEqual(ctx2.exception.errno, errno.ELOOP)
        self.assertFalse((self.root / "missing_dir").exists())

    def test_symlink_target_refused(self) -> None:
        real_file = self.root / "real_target.txt"
        real_file.write_bytes(b"untouched\n")
        link_target = self.root / "link_target.spec.txt"
        os.symlink(real_file, link_target)

        with self.assertRaises(OSError) as ctx:
            write_exclusive_spec(link_target, "blocked\n")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertNotIsInstance(ctx.exception, FileExistsError)
        self.assertEqual(real_file.read_bytes(), b"untouched\n")
        self.assertTrue(os.path.islink(link_target))

        dangling_target = self.root / "dangling_target.spec.txt"
        missing_leaf = self.root / "never_created.txt"
        os.symlink(missing_leaf, dangling_target)

        with self.assertRaises(OSError) as ctx2:
            write_exclusive_spec(dangling_target, "blocked\n")
        self.assertEqual(ctx2.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.lexists(missing_leaf))
        self.assertTrue(os.path.islink(dangling_target))
        self.assertEqual(
            sorted(os.listdir(self.root)),
            ["dangling_target.spec.txt", "link_target.spec.txt", "real_target.txt"],
        )

    def test_injected_failures_during_write_clean_temp_and_retry_succeeds(self) -> None:
        errors = (
            ("oserror", OSError(errno.ENOSPC, "injected disk full")),
            ("runtime", RuntimeError("injected write failure")),
            ("interrupt", KeyboardInterrupt("injected write interrupt")),
        )
        real_fdopen = os.fdopen

        for label, exc in errors:
            with self.subTest(stage="write", error=label):
                subdir = self.root / f"write-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"

                def failing_fdopen(fd: int, mode: str = "wb", *args, **kwargs):
                    return _FailingWriteFile(
                        real_fdopen(fd, mode, *args, **kwargs),
                        exc,
                        write_partial=True,
                    )

                with mock.patch("workro.spec_io.os.fdopen", side_effect=failing_fdopen):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "first-attempt\n")

                self.assertFalse(os.path.lexists(target))
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-{label}\n".encode("utf-8"))
                self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

            with self.subTest(stage="fsync", error=label):
                subdir = self.root / f"fsync-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"

                with mock.patch("workro.spec_io.os.fsync", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "first-attempt\n")

                self.assertFalse(os.path.lexists(target))
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-fsync-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-fsync-{label}\n".encode("utf-8"))
                self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

    def test_injected_failures_during_publish_clean_temp_and_retry_succeeds(self) -> None:
        errors = (
            ("oserror", OSError(errno.EIO, "injected publish io error")),
            ("runtime", RuntimeError("injected publish failure")),
            ("interrupt", KeyboardInterrupt("injected publish interrupt")),
        )

        for label, exc in errors:
            with self.subTest(stage="publish", error=label):
                subdir = self.root / f"publish-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"

                with mock.patch("workro.spec_io.os.link", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "first-attempt\n")

                self.assertFalse(os.path.lexists(target))
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-publish-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-publish-{label}\n".encode("utf-8"))
                self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

    def test_injected_failure_during_fdopen_closes_fd_and_cleans_temp(self) -> None:
        for label, exc in (
            ("runtime", RuntimeError("fdopen failed")),
            ("interrupt", KeyboardInterrupt("fdopen interrupted")),
        ):
            with self.subTest(error=label):
                subdir = self.root / f"fdopen-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"
                opened_fds = []
                real_mkstemp = tempfile.mkstemp

                def spy_mkstemp(*args, **kwargs):
                    fd, name = real_mkstemp(*args, **kwargs)
                    opened_fds.append(fd)
                    return fd, name

                with mock.patch("workro.spec_io.tempfile.mkstemp", side_effect=spy_mkstemp), \
                     mock.patch("workro.spec_io.os.fdopen", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "never-written\n")

                self.assertEqual(len(opened_fds), 1)
                with self.assertRaises(OSError) as fd_ctx:
                    os.fstat(opened_fds[0])
                self.assertEqual(fd_ctx.exception.errno, errno.EBADF)
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-fdopen-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-fdopen-{label}\n".encode("utf-8"))
                self.assertEqual(os.listdir(subdir), ["spec.txt"])


if __name__ == "__main__":
    unittest.main()
