import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._helpers_s1b_entry import SHIP, EntryDeps, start
from workro import accept_fs, entry


def git(*args):
    return subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True).stdout.strip()


def files(run):
    return {path for path in run.rglob("*") if path.is_file() and "clean-repos" not in path.parts}


def refuse_copies():
    """Let only the deletion of the copies fail: git setup of a new copy deletes its hooks with the same function."""
    real, tried = shutil.rmtree, []

    def rmtree(path, *args, **kwargs):
        if Path(path).name == "clean-repos":
            tried.append(path)
            raise PermissionError("synthetic")
        return real(path, *args, **kwargs)
    return mock.patch.object(shutil, "rmtree", rmtree), tried


class EntryCopiesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.root, self.source, self.outside = base / "state", base / "source", base / "outside"
        git("init", "-q", self.source)
        git("-C", self.source, "-c", "user.name=t", "-c", "user.email=t", "-c", "commit.gpgsign=false",
            "commit", "-q", "--allow-empty", "-m", "one")
        self.commit = git("-C", self.source, "rev-parse", "HEAD")
        self.deps = EntryDeps(self.root)
        self.ship_end, self.seen = {}, []
        self.deps.phases["ship"] = self.ship
        self.deps.notify = lambda run_dir, *_: self.seen.append(("report", self.engines_with_copies(run_dir)))

    def copy(self, engine):
        clean, _, error, detail = accept_fs._ensure_and_fetch_clean_repo(
            self.source, state_dir=engine, runner=None, snapshot_roots=[])
        self.assertIsNone(error, detail)
        return clean

    def engines_with_copies(self, run):
        return sorted(path.parent.parent.name for path in run.glob("engine*/clean-repos/*.git"))

    def ship(self, run_dir, journal, *, deps):
        self.copy(journal["state_dir"])
        self.seen.append(("ship", self.engines_with_copies(run_dir)))
        self.before = files(run_dir)
        return dict(self.deps.ship(run_dir, journal, deps=deps), **self.ship_end)

    def finish(self):
        self.assertEqual(start(self.root, self.deps), SHIP)
        run, = (self.root / "entry").iterdir()
        return run

    def resume(self, run):
        """Resume a done run, check that its result and files stay, and return what it wrote on standard error."""
        kept = {path: path.read_bytes() for path in files(run)}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(entry.resume(run.name, state_root=self.root, deps=self.deps), SHIP)
        self.assertEqual({path: path.read_bytes() for path in files(run)}, kept)
        return err.getvalue()

    def line(self, run, error):
        return f"workro go: could not delete the repository copies of {run.name} ({error})\n"

    def test_done_run_deletes_the_copies_of_every_wave_last(self):
        run = self.finish()
        both = ["engine", "engine-w2"]
        self.assertEqual([copies for kind, copies in self.seen if kind == "ship"], [["engine"], both])
        self.assertEqual(self.seen[-1], ("report", both))
        self.assertEqual(list(run.glob("engine*/clean-repos")), [])
        self.assertLessEqual(self.before, files(run))
        clean = self.copy(run / "engine")
        self.assertEqual(git("-C", clean, "rev-parse", "refs/heads/src/HEAD"), self.commit)
        self.assertEqual(self.resume(run), "")
        self.assertEqual(list(run.glob("engine*/clean-repos")), [])

    def test_other_ends_keep_the_copies(self):
        write = entry._write_json

        def fail_done(path, document):
            if path.name == "journal.json" and document["status"] == "done":
                raise OSError("synthetic")
            write(path, document)

        ends = (("waiting", dict(status="waiting", reason="awaiting_signature"), write),
                ("refused", dict(status="refused", reason="synthetic"), write),
                ("refused", {}, fail_done))
        for index, (status, self.ship_end, writer) in enumerate(ends):
            with self.subTest(index=index), mock.patch.object(entry, "_write_json", writer):
                self.root = self.root.parent / f"state-{index}"
                self.assertEqual(start(self.root, self.deps)["status"], status)
                run, = (self.root / "entry").iterdir()
                self.assertIn("engine", self.engines_with_copies(run))

    def test_symbolic_links_below_the_run_folder_are_not_followed(self):
        run = self.finish()
        clean = self.copy(self.outside)
        (run / "engine-w3").symlink_to(self.outside, target_is_directory=True)
        self.assertEqual(self.resume(run), "")
        self.assertTrue((clean / "HEAD").is_file())
        link = run / "engine" / "clean-repos"
        link.symlink_to(self.outside / "clean-repos", target_is_directory=True)
        self.assertEqual(self.resume(run), self.line(run, "OSError"))
        self.assertTrue(link.is_symlink())
        self.assertTrue((clean / "HEAD").is_file())

    def test_resume_rejects_a_link_before_rmtree_can_open_the_target(self):
        run = self.finish()
        os.mkfifo(self.outside)
        link = run / "engine" / "clean-repos"
        link.symlink_to(self.outside)
        with mock.patch.object(shutil, "rmtree") as remove:
            self.assertEqual(self.resume(run), self.line(run, "OSError"))
        remove.assert_not_called()
        self.assertTrue(link.is_symlink())
        self.assertTrue(self.outside.is_fifo())

    def test_resume_keeps_the_receipt_when_rmtree_hits_the_recursion_limit(self):
        run = self.finish()
        clean = self.copy(run / "engine")
        with mock.patch.object(shutil, "rmtree", side_effect=RecursionError):
            self.assertEqual(self.resume(run), self.line(run, "RecursionError"))
        self.assertEqual(self.resume(run), "")
        self.assertFalse(clean.exists())

    def test_failed_deletion_writes_one_line_and_the_next_resume_deletes(self):
        refused, tried = refuse_copies()
        with refused, contextlib.redirect_stderr(io.StringIO()) as err:
            run = self.finish()
        self.assertEqual((err.getvalue(), len(tried)), (self.line(run, "PermissionError"), 1))
        self.outside.mkdir()
        (self.outside / "kept").write_text("kept")
        (self.copy(run / "engine") / "link").symlink_to(self.outside, target_is_directory=True)
        with refused:
            self.assertEqual(self.resume(run), self.line(run, "PermissionError"))
            for error in (OSError, ValueError):
                with mock.patch("sys.stderr", mock.Mock(write=mock.Mock(side_effect=error))):
                    self.assertEqual(entry.resume(run.name, state_root=self.root, deps=self.deps), SHIP)
        self.assertEqual(self.engines_with_copies(run), ["engine", "engine-w2"])
        self.assertEqual(self.resume(run), "")
        self.assertEqual(list(run.glob("engine*/clean-repos")), [])
        self.assertEqual((self.outside / "kept").read_text(), "kept")


if __name__ == "__main__":
    unittest.main()
