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

        def spy_link(src: str, dst: str, *, src_dir_fd=None, dst_dir_fd=None) -> None:
            events.append("link")
            self.assertIsNotNone(src_dir_fd)
            self.assertEqual(src_dir_fd, dst_dir_fd)
            dir_st = os.fstat(src_dir_fd)
            root_st = os.stat(self.root)
            self.assertEqual((dir_st.st_dev, dir_st.st_ino), (root_st.st_dev, root_st.st_ino))
            self.assertEqual(dst, target.name)
            real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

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

        with mock.patch("workro.spec_io.os.open") as mock_open, \
             mock.patch("workro.spec_io.os.link") as mock_link:
            for bad_text in cases:
                with self.subTest(bad_text=repr(bad_text)):
                    with self.assertRaises(UnicodeEncodeError):
                        write_exclusive_spec(target, bad_text)
                    with self.assertRaises(UnicodeEncodeError):
                        write_exclusive_spec(missing_parent_target, bad_text)
            mock_open.assert_not_called()
            mock_link.assert_not_called()

        self.assertEqual(os.listdir(self.root), [])

    def test_non_str_fails_with_zero_filesystem_writes(self) -> None:
        target = self.root / "nonstr.spec.txt"
        bad_inputs = (b"bytes", bytearray(b"ba"), None, 42, ["a"], {"k": "v"})

        with mock.patch("workro.spec_io.os.open") as mock_open, \
             mock.patch("workro.spec_io.os.link") as mock_link:
            for bad_value in bad_inputs:
                with self.subTest(bad_type=type(bad_value).__name__):
                    with self.assertRaises(TypeError):
                        write_exclusive_spec(target, bad_value)  # type: ignore[arg-type]
            mock_open.assert_not_called()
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
                real_open = os.open

                def spy_open(*args, **kwargs):
                    fd = real_open(*args, **kwargs)
                    opened_fds.append(fd)
                    return fd

                with mock.patch("workro.spec_io.os.open", side_effect=spy_open), \
                     mock.patch("workro.spec_io.os.fdopen", side_effect=exc):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "never-written\n")

                self.assertGreaterEqual(len(opened_fds), 2)
                for leaked_fd in opened_fds:
                    with self.assertRaises(OSError) as fd_ctx:
                        os.fstat(leaked_fd)
                    self.assertEqual(fd_ctx.exception.errno, errno.EBADF)
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-fdopen-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-fdopen-{label}\n".encode("utf-8"))
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

    def test_parent_replaced_with_symlink_during_fsync_uses_pinned_dir(self) -> None:
        parent = self.root / "parent"
        parent.mkdir()
        alternate = self.root / "alternate"
        alternate.mkdir()
        moved = self.root / "moved"
        real_fsync = os.fsync
        recorded = []

        def swap_parent_on_fsync(fd: int) -> None:
            real_fsync(fd)
            entries = os.listdir(parent)
            self.assertEqual(len(entries), 1)
            tmp_name = entries[0]
            recorded.append(tmp_name)
            os.rename(parent, moved)
            os.symlink(alternate, parent)
            sub_file = alternate / tmp_name
            sub_file.write_bytes(b"substitute\n")
            os.chmod(sub_file, 0o644)

        with mock.patch("workro.spec_io.os.fsync", side_effect=swap_parent_on_fsync):
            write_exclusive_spec(parent / "spec", "synthetic")

        self.assertEqual(len(recorded), 1)
        tmp_name = recorded[0]
        self.assertFalse(os.path.lexists(alternate / "spec"))
        self.assertEqual((alternate / tmp_name).read_bytes(), b"substitute\n")
        self.assertEqual(stat.S_IMODE(os.lstat(alternate / tmp_name).st_mode), 0o644)
        self.assertEqual((moved / "spec").read_bytes(), b"synthetic")
        self.assertEqual(stat.S_IMODE(os.lstat(moved / "spec").st_mode), 0o600)
        self.assertEqual(os.listdir(moved), ["spec"])

    def test_target_replaced_with_symlink_during_fsync_raises_eloop_and_cleans_temp(self) -> None:
        target = self.root / "raced-link.spec.txt"
        decoy = self.root / "decoy.txt"
        decoy.write_bytes(b"keep-me\n")
        real_fsync = os.fsync

        def plant_symlink_on_fsync(fd: int) -> None:
            real_fsync(fd)
            os.symlink(decoy, target)

        with mock.patch("workro.spec_io.os.fsync", side_effect=plant_symlink_on_fsync):
            with self.assertRaises(OSError) as ctx:
                write_exclusive_spec(target, "must-not-follow\n")
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertNotIsInstance(ctx.exception, FileExistsError)
        self.assertTrue(os.path.islink(target))
        self.assertEqual(decoy.read_bytes(), b"keep-me\n")
        self.assertEqual(sorted(os.listdir(self.root)), ["decoy.txt", "raced-link.spec.txt"])

    def test_symlink_parent_through_dotdot_and_dot_refused(self) -> None:
        real_dir = self.root / "real"
        sub_dir = real_dir / "sub"
        deep_dir = sub_dir / "deep"
        deep_dir.mkdir(parents=True)
        link = self.root / "link"
        os.symlink(real_dir, link)

        # Direct reproducer: link/sub/../spec.txt resolves parent through symlink + ..
        for rel in (
            "link/sub/../spec.txt",
            "link/./spec.txt",
            "link/sub/deep/../../spec.txt",
        ):
            with self.subTest(rel=rel):
                with self.assertRaises(OSError) as ctx:
                    write_exclusive_spec(os.path.join(str(self.root), rel), "through-dotdot\n")
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
                self.assertEqual(os.listdir(real_dir), ["sub"])

        # Multi-hop symlink + .. where normpath differs from physical traversal
        outer = self.root / "outer"
        outer.mkdir()
        os.symlink(sub_dir, outer / "link_to_sub")
        os.symlink(real_dir, real_dir / "link_self")
        with self.assertRaises(OSError) as ctx_multi:
            write_exclusive_spec(
                os.path.join(str(outer), "link_to_sub", "..", "link_self", "sub", "..", "spec.txt"),
                "multi-hop\n",
            )
        self.assertEqual(ctx_multi.exception.errno, errno.ELOOP)
        self.assertEqual(sorted(os.listdir(real_dir)), ["link_self", "sub"])

        # Missing intermediate directory before .. must still raise FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            write_exclusive_spec(os.path.join(str(real_dir), "missing", "..", "spec.txt"), "missing\n")
        self.assertFalse(os.path.lexists(real_dir / "spec.txt"))

        # Real directory with .. (no symlink parent) succeeds
        write_exclusive_spec(os.path.join(str(real_dir), "sub", "..", "valid.txt"), "ok-dotdot\n")
        self.assertEqual((real_dir / "valid.txt").read_bytes(), b"ok-dotdot\n")
        self.assertEqual(stat.S_IMODE(os.lstat(real_dir / "valid.txt").st_mode), 0o600)

        # Directory-only leaf names (. and ..) are rejected
        for bad_leaf in (os.path.join(str(real_dir), "."), os.path.join(str(real_dir), "..")):
            with self.assertRaises(IsADirectoryError):
                write_exclusive_spec(bad_leaf, "not-a-file\n")

    def test_injected_failures_during_unlink_after_link_rollback_and_retry_succeeds(self) -> None:
        errors = (
            ("interrupt", KeyboardInterrupt("injected unlink interrupt")),
            ("oserror", OSError(errno.EIO, "injected unlink io error")),
            ("runtime", RuntimeError("injected unlink failure")),
        )
        real_unlink = os.unlink

        for label, exc in errors:
            with self.subTest(phase="before-real-unlink", error=label):
                subdir = self.root / f"unlink-before-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"
                failed_once = False

                def fail_first_unlink(*args, **kwargs):
                    nonlocal failed_once
                    if not failed_once:
                        failed_once = True
                        raise exc
                    return real_unlink(*args, **kwargs)

                with mock.patch("workro.spec_io.os.unlink", side_effect=fail_first_unlink):
                    with self.assertRaises(type(exc)):
                        write_exclusive_spec(target, "first-attempt\n")

                self.assertTrue(failed_once)
                self.assertFalse(os.path.lexists(target))
                self.assertEqual(os.listdir(subdir), [])

                write_exclusive_spec(target, f"retry-unlink-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-unlink-{label}\n".encode("utf-8"))
                self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

        # Interrupt arriving right after the first unlink removes the temp file
        subdir = self.root / "unlink-after-interrupt"
        subdir.mkdir()
        target = subdir / "spec.txt"
        interrupted_after = False

        def interrupt_after_first_unlink(*args, **kwargs):
            nonlocal interrupted_after
            result = real_unlink(*args, **kwargs)
            if not interrupted_after:
                interrupted_after = True
                raise KeyboardInterrupt("interrupt after unlink")
            return result

        with mock.patch("workro.spec_io.os.unlink", side_effect=interrupt_after_first_unlink):
            with self.assertRaises(KeyboardInterrupt):
                write_exclusive_spec(target, "first-attempt\n")

        self.assertFalse(os.path.lexists(target))
        self.assertEqual(os.listdir(subdir), [])
        write_exclusive_spec(target, "retry-after-post-unlink-interrupt\n")
        self.assertEqual(target.read_bytes(), b"retry-after-post-unlink-interrupt\n")
        self.assertEqual(os.listdir(subdir), ["spec.txt"])


if __name__ == "__main__":
    unittest.main()
