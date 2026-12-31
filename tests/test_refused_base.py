"""A base that acceptance would refuse in every commit stops the run before any seat starts."""
from __future__ import annotations

import json
from pathlib import Path
import runpy
import subprocess
import time as stdlib_time
import unittest
from unittest.mock import patch

from tests._helpers_workro_run import _WorkroRunDriverBase
from workro.accept import ReviewNeedsHuman, inspect_worktree, stop_on_refused_base

KINDS = (("160000", "commit", "non_regular_file_rejected"), ("120000", "blob", "symlink_rejected"))


class RefusedBaseTests(_WorkroRunDriverBase, unittest.TestCase):
    def _git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", "-C", str(cwd or self.repo_dir), *args], env=self._git_env(), check=True,
                              capture_output=True, text=True, input="note.txt").stdout.strip()

    def _base_with(self, mode: str, *paths: str) -> str:
        """Commit the paths as entries of this mode on top of the clean base."""
        self._git("reset", "-q", "--hard", self.base_sha)
        sha = self.base_sha if mode == "160000" else self._git("hash-object", "-w", "--stdin")
        for path in paths:
            self._git("update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
        self._git("commit", "-q", "-m", "base with entry")
        self._git("reset", "-q", "--hard")
        return self._git("rev-parse", "HEAD")

    def _text(self, base: str, mode: str, kind: str, reason: str, path: str = "vendor/lib") -> str:
        return (f"remove '{path}' from the base branch, then send the order again: base {base[:12]} holds it as "
                f"{mode}/{kind}, and no commit with such an entry is accepted ({reason})")

    def _stop(self, base: str, *owned: str) -> str | None:
        try:
            stop_on_refused_base("git", self.repo_dir, base, list(owned))
        except ReviewNeedsHuman as exc:
            return str(exc)
        return None

    def _accept(self, base: str, name: str, *owned: str, remove: bool = False):
        """Inspect a commit on base that edits note.txt and keeps or removes vendor/lib."""
        work = self.tmp / name
        self._git("clone", "-q", "--no-hardlinks", str(self.repo_dir), str(work))
        self._git("checkout", "-q", "--detach", base, cwd=work)
        (work / "note.txt").write_text("changed\n", encoding="utf-8")
        self._git("add", "note.txt", cwd=work)
        if remove:
            self._git("rm", "-q", "--cached", "vendor/lib", cwd=work)
            self._git("clean", "-q", "-ffdx", cwd=work)
        self._git("commit", "-q", "-m", "work", cwd=work)
        return inspect_worktree(work, base, list(owned))

    def test_refused_base_stops_for_a_person_before_any_writer(self) -> None:
        for mode, kind, reason in KINDS:
            with self.subTest(mode=mode):
                base = self._base_with(mode, "vendor/lib")
                for start in ("first", "second"):
                    proc = self._run_driver(["--run-id", f"t-{mode}", "--base-sha", base], process_timeout=60)
                    self.assertEqual(proc.returncode, 20, (start, proc.stderr))
                    text = self._text(base, mode, kind, reason)
                    self.assertIn(f"workro-run: needs_human: {text}\n", proc.stderr)
                    state = json.loads((self.state_dir / "runs" / f"t-{mode}" / "review-state.json").read_text())
                    self.assertEqual((state["status"], state["escalation"], state["reason"]),
                                     ("needs_human", "needs_human", text))
                    self.assertFalse(self.workro_log.exists())
                    self.assertFalse(any("worker-start" in call and "--help" not in call
                                         for call in self._read_log(self.orca_log)))

    def test_local_replace_cannot_change_the_pinned_base(self) -> None:
        base = self._base_with("160000", "vendor/lib")
        self._git("replace", base, self.base_sha)
        kept = self._accept(base, "kept", "note.txt")
        self.assertEqual((kept.ok, kept.reason), (False, "non_regular_file_rejected"))
        proc = self._run_driver(["--base-sha", base], process_timeout=60, extra_env={"GIT_NO_REPLACE_OBJECTS": None})
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn(self._text(base, "160000", "commit", kept.reason), proc.stderr)
        self.assertFalse(self.workro_log.exists())

        self._git("replace", "-d", base)
        self._git("replace", self.base_sha, base)
        self.assertIsNone(self._stop(self.base_sha, "note.txt"))

    def test_start_and_acceptance_agree(self) -> None:
        for mode, kind, reason in KINDS:
            with self.subTest(mode=mode):
                base = self._base_with(mode, "vendor/lib")
                kept = self._accept(base, f"kept-{mode}", "note.txt")
                self.assertEqual((kept.ok, kept.reason), (False, reason))
                self.assertEqual(self._stop(base, "note.txt"), self._text(base, mode, kind, reason))
                removed = self._accept(base, f"removed-{mode}", "note.txt", "vendor/lib", remove=True)
                self.assertTrue(removed.ok, removed.detail)
                self.assertIsNone(self._stop(base, "note.txt", "vendor/lib"))
                below = self._accept(base, f"below-{mode}", "note.txt", "vendor/lib/**", remove=True)
                self.assertEqual((below.ok, below.reason), (False, "out_of_scope_change"))
                self.assertEqual(self._stop(base, "note.txt", "vendor/lib/**"), self._text(base, mode, kind, reason))
                two = self._base_with(mode, "vendor/lib", "vendor/other")
                second = self._text(two, mode, kind, reason, "vendor/other")
                self.assertEqual(self._stop(two, "vendor/lib"), second)
                self.assertEqual(self._stop(two, "note.txt"), self._text(two, mode, kind, reason) + " and 1 more")

    def test_regular_base_or_no_answer_from_git_stops_nothing(self) -> None:
        self.assertIsNone(self._stop(self.base_sha, "note.txt"))
        self.assertIsNone(self._stop("f" * 40, "note.txt"))
        refused = self._base_with("160000", "vendor/lib")
        self.assertIsNone(stop_on_refused_base(str(self.tmp / "no-git"), self.repo_dir, refused, ["note.txt"]))

    def test_driver_clock_delegates_to_stdlib_and_isolates_per_driver_patches(self) -> None:
        driver = runpy.run_path(str(self.driver))["main"].__globals__
        with patch("time.monotonic", return_value=42.0), patch("time.sleep") as global_sleep:
            self.assertEqual(driver["time"].monotonic(), 42.0)
            driver["time"].sleep(5.0)
            global_sleep.assert_called_once_with(5.0)
        real_sleep, real_monotonic = stdlib_time.sleep, stdlib_time.monotonic
        with patch.object(driver["time"], "monotonic", return_value=7.0), \
                patch.object(driver["time"], "sleep") as local_sleep:
            self.assertEqual(driver["time"].monotonic(), 7.0)
            driver["time"].sleep(3.0)
            local_sleep.assert_called_once_with(3.0)
            self.assertIs(stdlib_time.sleep, real_sleep)
            self.assertIs(stdlib_time.monotonic, real_monotonic)
        self.assertIs(driver["time"].sleep, real_sleep)
        self.assertIs(driver["time"].monotonic, real_monotonic)


if __name__ == "__main__":
    unittest.main()
