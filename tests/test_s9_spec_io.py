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
        real_write = os.write

        for label, exc in errors:
            with self.subTest(stage="write", error=label):
                subdir = self.root / f"write-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"

                def failing_write(fd: int, data) -> int:
                    real_write(fd, bytes(data[:1]))
                    raise exc

                with mock.patch("workro.spec_io.os.write", side_effect=failing_write):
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

    # --- Round 3 finding 1: path shape --------------------------------------

    def test_finding1_dotdot_component_refused_before_any_filesystem_access(self) -> None:
        sub = self.root / "sub"
        sub.mkdir()
        cases = (
            os.path.join(str(self.root), "sub", "..", "spec.txt"),
            os.path.join(str(self.root), "missing", "..", "spec.txt"),
            "../spec.txt",
            "a/b/../../spec.txt",
            os.path.join(str(sub), ".."),
        )
        with mock.patch("workro.spec_io.os.open") as mock_open:
            for raw in cases:
                with self.subTest(path=raw):
                    with self.assertRaises(ValueError):
                        write_exclusive_spec(raw, "dotdot\n")
            mock_open.assert_not_called()
        self.assertEqual(os.listdir(self.root), ["sub"])
        self.assertEqual(os.listdir(sub), [])

        with self.assertRaises(IsADirectoryError):
            write_exclusive_spec(os.path.join(str(sub), "."), "dot\n")

    def test_finding1_symlink_in_any_parent_component_refused(self) -> None:
        real = self.root / "real"
        (real / "sub" / "deep").mkdir(parents=True)
        os.symlink(real, self.root / "link")
        os.symlink(self.root / "nowhere", self.root / "dangling")
        cases = (
            "link/spec.txt",
            "link/./spec.txt",
            "link/sub/spec.txt",
            "link/sub/deep/spec.txt",
            "dangling/spec.txt",
            "real/sub/../../link/spec.txt",
        )
        for rel in cases:
            with self.subTest(rel=rel):
                with self.assertRaises((OSError, ValueError)) as ctx:
                    write_exclusive_spec(os.path.join(str(self.root), rel), "blocked\n")
                if ".." not in rel:
                    self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(os.listdir(real), ["sub"])
        self.assertEqual(os.listdir(real / "sub"), ["deep"])
        self.assertEqual(os.listdir(real / "sub" / "deep"), [])

        # Relative paths walk from the current directory with the same checks.
        old_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with self.assertRaises(OSError) as ctx_rel:
                write_exclusive_spec("link/sub/rel.txt", "blocked\n")
            self.assertEqual(ctx_rel.exception.errno, errno.ELOOP)
            write_exclusive_spec("real/sub/./rel.txt", "relative-ok\n")
        finally:
            os.chdir(old_cwd)
        self.assertEqual((real / "sub" / "rel.txt").read_bytes(), b"relative-ok\n")

    def test_finding1_later_operations_use_the_single_parent_descriptor(self) -> None:
        target = self.root / "fd.spec.txt"
        dir_fds = set()
        real_open, real_link, real_unlink = os.open, os.link, os.unlink
        real_stat = os.stat

        def spy_open(p, flags, mode=0o777, *, dir_fd=None):
            if p.startswith(".spec-io."):
                dir_fds.add(dir_fd)
            return real_open(p, flags, mode, dir_fd=dir_fd)

        def spy_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            dir_fds.update({src_dir_fd, dst_dir_fd})
            return real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        def spy_unlink(p, *, dir_fd=None):
            dir_fds.add(dir_fd)
            return real_unlink(p, dir_fd=dir_fd)

        def spy_stat(p, *, dir_fd=None, follow_symlinks=True):
            dir_fds.add(dir_fd)
            self.assertFalse(follow_symlinks)
            return real_stat(p, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        with mock.patch("workro.spec_io.os.open", side_effect=spy_open), \
             mock.patch("workro.spec_io.os.link", side_effect=spy_link), \
             mock.patch("workro.spec_io.os.unlink", side_effect=spy_unlink), \
             mock.patch("workro.spec_io.os.stat", side_effect=spy_stat):
            write_exclusive_spec(target, "pinned\n")

        self.assertEqual(len(dir_fds), 1)
        self.assertIsNotNone(next(iter(dir_fds)))
        self.assertEqual(target.read_bytes(), b"pinned\n")

    # --- Round 3 finding 2: published identity ------------------------------

    def test_finding2_swapped_temp_name_is_not_published(self) -> None:
        target = self.root / "identity.spec.txt"
        real_link = os.link

        def swap_then_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            os.unlink(src, dir_fd=src_dir_fd)
            fd = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=src_dir_fd)
            os.write(fd, b"foreign-bytes\n")
            os.close(fd)
            return real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with mock.patch("workro.spec_io.os.link", side_effect=swap_then_link):
            with self.assertRaises(OSError) as ctx:
                write_exclusive_spec(target, "genuine\n")
        self.assertEqual(ctx.exception.errno, errno.ESTALE)
        self.assertNotIsInstance(ctx.exception, FileExistsError)
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(os.listdir(self.root), [])

        write_exclusive_spec(target, "genuine\n")
        self.assertEqual(target.read_bytes(), b"genuine\n")

    def test_finding2_published_mode_must_be_0600(self) -> None:
        target = self.root / "mode.spec.txt"
        real_link = os.link

        def link_then_chmod(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            os.chmod(dst, 0o644, dir_fd=dst_dir_fd)

        with mock.patch("workro.spec_io.os.link", side_effect=link_then_chmod):
            with self.assertRaises(OSError) as ctx:
                write_exclusive_spec(target, "private\n")
        self.assertEqual(ctx.exception.errno, errno.EPERM)
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(os.listdir(self.root), [])

        write_exclusive_spec(target, "private\n")
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)

    # --- Round 3 finding 3: interrupt at temp creation ----------------------

    def _assert_fds_closed(self, fds) -> None:
        for fd in fds:
            with self.assertRaises(OSError) as ctx:
                os.fstat(fd)
            self.assertEqual(ctx.exception.errno, errno.EBADF)

    def test_finding3_interrupt_after_temp_open_unlinks_and_closes(self) -> None:
        from workro import spec_io

        real_open_temp = spec_io._open_temp
        real_open = os.open

        def interrupt_on_return(dir_fd, tmp):
            real_open_temp(dir_fd, tmp)
            self.assertEqual(len(os.listdir(subdir)), 1)
            raise KeyboardInterrupt("interrupt at helper return")

        stages = (
            ("helper-return", mock.patch.object(spec_io, "_open_temp", side_effect=interrupt_on_return)),
            ("fchmod", mock.patch("workro.spec_io.os.fchmod", side_effect=KeyboardInterrupt("fchmod"))),
            ("fstat", mock.patch("workro.spec_io.os.fstat", side_effect=KeyboardInterrupt("fstat"))),
        )
        for label, patcher in stages:
            with self.subTest(stage=label):
                subdir = self.root / f"interrupt-{label}"
                subdir.mkdir()
                target = subdir / "spec.txt"
                opened = []

                def spy_open(*args, **kwargs):
                    fd = real_open(*args, **kwargs)
                    opened.append(fd)
                    return fd

                with mock.patch("workro.spec_io.os.open", side_effect=spy_open), patcher:
                    with self.assertRaises(KeyboardInterrupt):
                        write_exclusive_spec(target, "interrupted\n")

                self.assertGreaterEqual(len(opened), 2)
                self._assert_fds_closed(opened)
                self.assertEqual(os.listdir(subdir), [])
                write_exclusive_spec(target, f"retry-{label}\n")
                self.assertEqual(target.read_bytes(), f"retry-{label}\n".encode("utf-8"))
                self.assertEqual(os.listdir(subdir), ["spec.txt"])

    # --- Round 3 finding 4: close failures ----------------------------------

    def test_finding4_close_errors_after_publish_are_suppressed(self) -> None:
        target = self.root / "close.spec.txt"
        real_close = os.close
        closed = []

        def close_then_fail(fd: int) -> None:
            real_close(fd)
            closed.append(fd)
            raise OSError(errno.EIO, "injected close failure")

        with mock.patch("workro.spec_io.os.close", side_effect=close_then_fail):
            write_exclusive_spec(target, "published\n")

        self.assertGreaterEqual(len(closed), 2)
        self._assert_fds_closed(closed)
        self.assertEqual(target.read_bytes(), b"published\n")
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
        self.assertEqual(os.listdir(self.root), ["close.spec.txt"])

    def test_finding4_close_errors_before_publish_keep_original_error(self) -> None:
        target = self.root / "close-fail.spec.txt"
        real_close = os.close
        closed = []

        def close_then_fail(fd: int) -> None:
            real_close(fd)
            closed.append(fd)
            raise OSError(errno.EIO, "injected close failure")

        with mock.patch("workro.spec_io.os.close", side_effect=close_then_fail), \
             mock.patch("workro.spec_io.os.link", side_effect=RuntimeError("original publish error")):
            with self.assertRaisesRegex(RuntimeError, "original publish error"):
                write_exclusive_spec(target, "first\n")

        self._assert_fds_closed(closed)
        self.assertEqual(os.listdir(self.root), [])
        write_exclusive_spec(target, "retry\n")
        self.assertEqual(target.read_bytes(), b"retry\n")
        self.assertEqual(os.listdir(self.root), ["close-fail.spec.txt"])


if __name__ == "__main__":
    unittest.main()
