"""Tests for owned-file scope matching (workro.accept_paths)."""
from __future__ import annotations

import unittest

from workro.accept_paths import path_within_owned_files, paths_overlap


class PathWithinOwnedFilesTest(unittest.TestCase):
    def check(self, cases) -> None:
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertIs(path_within_owned_files(path, [pattern]), expected)

    def test_double_star_covers_only_paths_that_match_the_rest(self) -> None:
        self.check((
            ("src/workro/accept_policy.py", "src/**/tests/only_this.py", False),
            ("src/workro/sub/tests/only_this.py", "src/**/tests/only_this.py", True),
            ("src/tests/only_this.py", "src/**/tests/only_this.py", True),
            ("src/tests/only_this.py/more.py", "src/**/tests/only_this.py", False),
            ("docs/a.md", "docs/**", True),
            ("docs/x/a.md", "docs/**", True),
            ("docs", "docs/**", False),
        ))

    def test_literal_folder_and_exact_file(self) -> None:
        self.check((
            ("src/workro/a.py", "src/workro", True),
            ("src/workro/sub/a.py", "src/workro/", True),
            ("src/workro_other/a.py", "src/workro", False),
            ("src", "src/workro", False),
            ("src/a.py", "src/a.py", True),
            ("src/b.py", "src/a.py", False),
            ("src/a.pyc", "src/a.py", False),
        ))

    def test_letter_case_is_ignored_without_glob_signs_in_the_path(self) -> None:
        self.check((
            ("SRC/A.py", "src/a.py", True),
            ("src/a.py", "SRC/**/[A-C].PY", True),
            ("src/a.py", "src/[!A].py", False),
            (".github/workflows/release/_build/ci.yml", ".GITHUB/*/release/[^a-z0-9]*/**", True),
        ))

    def test_case_insensitive_ranges_keep_their_original_bounds(self) -> None:
        self.check((
            ("docs/_.md", "docs/[A-z].md", True),
            ("docs/_.md", "docs/[!A-z].md", False),
            ("docs/_.md", "docs/**/[^A-z].md", False),
            ("docs/Z.md", "docs/[A-c].md", True),
            ("docs/a.md", "docs/[a-Z].md", False),
        ))

    def test_case_is_ignored_per_character_across_glob_boundaries(self) -> None:
        self.check((
            ("docs/ΟΣ/file.md", "docs/*Σ/file.md", True),
            ("docs/Οσ/file.md", "docs/*Σ/file.md", True),
            ("docs/Οσ/file.md", "docs/ΟΣ/file.md", True),
        ))

    def test_class_punctuation_stays_literal_when_case_is_ignored(self) -> None:
        self.check((
            ("docs/]-!.md", "docs/[]A][B-][C!].MD", True),
            ("docs/^.md", "docs/[!D^].MD", False),
            ("docs/xA.md", "docs/*[!A-Z].md", False),
            ("docs/xA.md", "docs/?[a-z].md", True),
        ))

    def test_path_that_holds_a_star_is_matched_by_its_exact_letters(self) -> None:
        self.check((
            ("src/*", "src/a.py", False),
            ("src/**/b.py", "src/x/b.py", False),
            ("src/*.py", "src/*.py", True),
            ("src/a*.py", "src", True),
            ("src/A*.py", "src/a*.py", False),
            ("docs/A*.md", "docs/[a-z]*.md", False),
        ))

    def test_any_one_pattern_is_enough_and_an_invalid_one_covers_nothing(self) -> None:
        self.assertTrue(path_within_owned_files("src/a.py", ["../src", "docs/**", "src/a.py"]))
        self.assertFalse(path_within_owned_files("src/a.py", ["../src", "docs/**"]))

    def test_conflict_check_between_two_patterns_is_unchanged(self) -> None:
        self.assertTrue(paths_overlap("src/workro/accept_policy.py", "src/**/tests/only_this.py"))
        self.assertTrue(paths_overlap("src/**/tests/only_this.py", "src/workro/accept_policy.py"))


if __name__ == "__main__":
    unittest.main()
