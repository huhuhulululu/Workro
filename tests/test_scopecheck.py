"""Tests for read-only task-intake scope check (workro.scopecheck)."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from unittest import mock

from workro.scopecheck import (
    EXIT_OK,
    EXIT_OUTSIDE,
    _extract_workro_imports,
    check_intake_scope,
    check_scope,
    extract_identifiers,
    main,
)

REPO_ROOT = os.path.realpath(str(Path(__file__).resolve().parent.parent))
SRC_DIR = os.path.join(REPO_ROOT, "src")


def _clean_git_env(home_dir: str) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_")
    }
    env["HOME"] = home_dir
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


# Background auto-gc writes objects/maintenance.lock and can repack between
# the before/after .git snapshots. Disable it on every git invocation in
# fixture setup and persist that config in each repo created here.
_NO_AUTO_MAINTENANCE = (
    ("maintenance.auto", "false"),
    ("gc.auto", "0"),
    ("gc.autoDetach", "false"),
)
_GIT_NO_AUTO_ARGS = tuple(
    arg for key, value in _NO_AUTO_MAINTENANCE for arg in ("-c", f"{key}={value}")
)


def _init_git_repo(repo_dir: str, home_dir: str, files: dict, *, untracked: dict = None) -> None:
    env = _clean_git_env(home_dir)

    def git(*args: str) -> None:
        subprocess.run(["git", *_GIT_NO_AUTO_ARGS, *args], env=env, check=True)

    git("init", "-q", repo_dir)
    for key, value in _NO_AUTO_MAINTENANCE:
        git("-C", repo_dir, "config", key, value)
    for rel, content in files.items():
        path = os.path.join(repo_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(content, bytes) else "w"
        if mode == "wb":
            with open(path, "wb") as fh:
                fh.write(content)
        else:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(content)
    if files:
        git("-C", repo_dir, "add", "--", *sorted(files.keys()))
        git(
            "-C",
            repo_dir,
            "-c",
            "user.name=workro-test",
            "-c",
            "user.email=workro-test.invalid",
            "commit",
            "-qm",
            "init",
        )
    for rel, content in (untracked or {}).items():
        path = os.path.join(repo_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)


def _snapshot_tree(root: str) -> dict:
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            st = os.lstat(full)
            with open(full, "rb") as fh:
                data = fh.read()
            snap[rel] = (st.st_size, data)
    return snap


class ScopeCheckUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extract_identifiers_skips_allowed_paths_fences_and_non_identifiers(self) -> None:
        task = (
            "Modify `src/workro/export.py` and `./Makefile` to update `worktree_path` "
            "（以及 `ExportConfig` 和重复的 `worktree_path`）.\n"
            "Ignore commands like `git ls-files`, flags `--task-file`, numbers `3`, "
            "and JSON `{\"ok\": true}` or other paths `docs/guide.md`.\n"
            "```python\n"
            "ignored = `inside_fence_sym`\n"
            "```\n"
            "Also check `Makefile` and `after_fence_sym`.\n"
        )
        # When Makefile is allowed, it is skipped along with src/workro/export.py.
        extracted = extract_identifiers(task, ["src/workro/export.py", "Makefile"])
        self.assertEqual(extracted, ["worktree_path", "ExportConfig", "after_fence_sym"])

        # Negative control: removing Makefile from allowed list causes Makefile to be extracted.
        extracted_without_makefile = extract_identifiers(task, ["src/workro/export.py"])
        self.assertIn("Makefile", extracted_without_makefile)

    def test_check_scope_whole_identifier_boundaries(self) -> None:
        repo = os.path.join(self.base, "boundary_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/allowed.py": "def is_ready_for_x():\n    return _ready\n",
                "src/outside.py": "def is_ready_for_x():\n    pass\n",
                "src/hit.py": (
                    '_ready = 1\nobj._ready = 2\nx = "_ready"\n'
                    '# _ready at line start\nend _ready\n'
                ),
            },
        )
        task = "Rename `_ready` in `src/allowed.py`."
        result = check_scope(task, ["src/allowed.py"], repo)
        self.assertEqual(result, {"ok": False, "outside": {"_ready": ["src/hit.py"]}})

        longer_only = check_scope("Touch `ready`.", ["src/allowed.py"], repo)
        self.assertEqual(longer_only, {"ok": True, "outside": {}})

    def test_check_scope_allowed_glob_covers_tracked_files(self) -> None:
        repo = os.path.join(self.base, "glob_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "pkg/a/scoped_sym.py": "scoped_sym = 1\n",
                "pkg/b/other.py": "scoped_sym = 2\n",
                "pkg/a/neighbor.py": "scoped_sym = 3\n",
            },
        )
        task = "Update `scoped_sym` under pkg/a/."
        result = check_scope(task, ["pkg/a/*.py"], repo)
        self.assertEqual(result, {"ok": False, "outside": {"scoped_sym": ["pkg/b/other.py"]}})

        covered = check_scope(task, ["pkg/a/*.py", "pkg/b/other.py"], repo)
        self.assertEqual(covered, {"ok": True, "outside": {}})

    def test_directory_glob_does_not_allow_a_literal_file_with_the_same_name(self) -> None:
        repo = os.path.join(self.base, "glob_literal_repo")
        _init_git_repo(repo, self.home, {
            "pkg/a/file.py": "scoped_sym = 1\n",
            "pkg/[ab]": "scoped_sym = 2\n",
        })
        for pattern in ("pkg/[ab]/", os.path.join(repo, "pkg/[ab]/")):
            with self.subTest(pattern=pattern):
                result = check_scope("Rename `scoped_sym`.", iter([pattern]), repo)
                self.assertEqual(result, {"ok": False, "outside": {"scoped_sym": ["pkg/[ab]"]}})

    def test_check_scope_finds_each_whole_word_form_on_its_own(self) -> None:
        repo = os.path.join(self.base, "forms_repo")
        hits = {
            "src/bracket.txt": "x[_ready]\n",
            "src/dot.txt": "obj._ready = 2\n",
            "src/end.txt": "x = _ready",
            "src/quotes.txt": 'x = "_ready"\n',
            "src/start.txt": "_ready = 1\n",
            "src/word.txt": "x = _ready + 1\n",
        }
        misses = {
            "src/digit_after.txt": "x = _ready2\n",
            "src/letter_before.txt": "x = is_ready\n",
            "src/underscore_after.txt": "x = _ready_\n",
            "src/underscore_before.txt": "x = __ready\n",
        }
        _init_git_repo(repo, self.home, {**hits, **misses})
        for base_sha in (None, "HEAD"):
            with self.subTest(base_sha=base_sha):
                result = check_scope("Rename `_ready`.", ["src/new.txt"], repo, base_sha=base_sha)
                self.assertEqual(result, {"ok": False, "outside": {"_ready": sorted(hits)}})

    def test_check_scope_literal_allowed_paths_match_exactly(self) -> None:
        repo = os.path.join(self.base, "literal_repo")
        files = ("app/[id].tsx", "app/tab\tname.txt", "app/foo.py", "lib/Foo.py", "lib/sub/x.py")
        _init_git_repo(repo, self.home, {rel: "foo_x = 1\n" for rel in files})
        for base_sha in (None, "HEAD"):
            with self.subTest(base_sha=base_sha):
                self.assertEqual(
                    check_scope("Change `foo_x`.", files, repo, base_sha=base_sha),
                    {"ok": True, "outside": {}},
                )
                # No case folding and no directory cover for paths without glob signs.
                self.assertEqual(
                    check_scope("Change `foo_x`.", [*files[:3], "lib/foo.py", "lib/sub"], repo, base_sha=base_sha),
                    {"ok": False, "outside": {"foo_x": ["lib/Foo.py", "lib/sub/x.py"]}},
                )

    def test_companion_test_advice_for_untracked_literal_module(self) -> None:
        repo = os.path.join(self.base, "new_module_repo")
        _init_git_repo(repo, self.home, {
            "src/workro/__init__.py": "",
            "tests/test_bad.py": "def (",
            "tests/test_new.py": "from workro import newmod\n",
        })
        for base_sha in (None, "HEAD"):
            with self.subTest(base_sha=base_sha):
                self.assertEqual(
                    check_scope("Create newmod", ["src/workro/newmod.py"], repo, base_sha=base_sha),
                    {
                        "ok": True,
                        "outside": {},
                        "companion_tests": {"workro.newmod": ["tests/test_new.py"]},
                        "not_parseable_tests": ["tests/test_bad.py"],
                    },
                )

    def test_check_scope_ok_when_references_confined_to_allowed_files(self) -> None:
        repo = os.path.join(self.base, "repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "Makefile": "all:\n\techo scoped_helper\n",
                "src/allowed.py": "def scoped_helper():\n    return 1\n",
                "tests/test_allowed.py": "from allowed import scoped_helper\n",
                "docs/notes.md": "See src/allowed.py and Makefile for details.\n",
            },
        )
        task = "Update `scoped_helper` in `src/allowed.py`, `tests/test_allowed.py`, and `Makefile`."
        allowed = (p for p in ("src/allowed.py", "tests/test_allowed.py", "Makefile"))
        result = check_scope(task, allowed, repo)
        self.assertEqual(result, {"ok": True, "outside": {}})

        # Negative control: dropping tests/test_allowed.py from allowed list catches it outside.
        narrowed = check_scope(task, ["src/allowed.py", "Makefile"], repo)
        self.assertFalse(narrowed["ok"])
        self.assertEqual(narrowed["outside"], {"scoped_helper": ["tests/test_allowed.py"]})

    def test_check_scope_ignores_untracked_binary_and_escaping_symlinks(self) -> None:
        repo = os.path.join(self.base, "repo")
        external_secret = os.path.join(self.base, "outside_repo.txt")
        with open(external_secret, "w", encoding="utf-8") as fh:
            fh.write("secret_sym\n")

        _init_git_repo(
            repo,
            self.home,
            {
                "src/a.py": "tracked_sym = 1\nsecret_sym = 2\nbin_sym = 3\n",
                "src/b.py": "use = tracked_sym\n",
                "assets/blob.bin": b"\x00\x01bin_sym\x00\x02",
            },
            untracked={"scratch.py": "untracked_sym = 1\ntracked_sym = 9\n"},
        )
        # Track a symlink pointing outside the repo; scopecheck must never follow it.
        link_path = os.path.join(repo, "src/escape_link.txt")
        os.symlink(external_secret, link_path)
        env = _clean_git_env(self.home)
        subprocess.run(["git", "-C", repo, "add", "src/escape_link.txt"], env=env, check=True)

        task = "Touch `tracked_sym`, `untracked_sym`, `bin_sym`, and `secret_sym`."
        result = check_scope(task, ["src/a.py"], repo)
        self.assertEqual(result, {"ok": False, "outside": {"tracked_sym": ["src/b.py"]}})

    def test_real_case_worktree_path_synthetic_fixture(self) -> None:
        repo = os.path.join(self.base, "synthetic_workro")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/export.py": '_DROP = {"worktree_path"}\n',
                "tests/test_export.py": 'ev = {"worktree_path": "/tmp/x"}\n',
                "src/workro/delivery.py": 'ws = ev.get("worktree_path")\n',
                "src/workro/accept.py": 'def check(expected_worktree_path): return expected_worktree_path\n',
                "src/workro/cli.py": 'def _worktree_path_for(s): return dispatch.worktree_path_for(s)\n',
                "src/workro/dispatch.py": 'def worktree_path_for(s): return s\n',
                "tests/test_delivery_entry.py": 'record = {"worktree_path": "wt"}\n',
                "tests/test_accept.py": 'call(expected_worktree_path="wt")\n',
            },
        )
        task = (
            "In `src/workro/export.py` and `tests/test_export.py`, rename `worktree_path`."
        )
        result = check_scope(task, ["src/workro/export.py", "tests/test_export.py"], repo)
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["outside"],
            {
                "worktree_path": [
                    "src/workro/delivery.py",
                    "tests/test_delivery_entry.py",
                ]
            },
        )

        # Knock-out control: allowing every referencing file turns the check green.
        all_files = [
            "src/workro/export.py",
            "tests/test_export.py",
            *result["outside"]["worktree_path"],
        ]
        self.assertEqual(check_scope(task, all_files, repo), {"ok": True, "outside": {}})

    def test_real_case_worktree_path_against_workro_repo_readonly(self) -> None:
        task = (
            "Update `src/workro/export.py` and its tests to change `worktree_path` handling."
        )
        allowed = [
            "src/workro/export.py",
            "tests/test_export.py",
            "tests/test_export_scenarios.py",
        ]
        result = check_scope(task, allowed, REPO_ROOT)
        self.assertFalse(result["ok"])
        self.assertIn("worktree_path", result["outside"])
        outside_paths = set(result["outside"]["worktree_path"])
        for required in (
            "src/workro/delivery.py",
            "src/workro/dispatch.py",
        ):
            self.assertIn(required, outside_paths)
        for dropped in ("src/workro/accept.py", "src/workro/cli.py"):
            self.assertNotIn(dropped, outside_paths)
        for allowed_path in allowed:
            self.assertNotIn(allowed_path, outside_paths)
        outside_tests = [p for p in outside_paths if p.startswith("tests/test_")]
        self.assertGreaterEqual(len(outside_tests), 5)

    def test_readonly_no_git_writes_and_ignores_foreign_git_env(self) -> None:
        target_repo = os.path.join(self.base, "target_repo")
        other_repo = os.path.join(self.base, "other_product_repo")
        _init_git_repo(
            target_repo,
            self.home,
            {"src/ok.py": "only_in_target = 1\n"},
        )
        _init_git_repo(
            other_repo,
            self.home,
            {"src/other.py": "only_in_target = 1\nforeign_sym = 2\n"},
        )
        before_target = _snapshot_tree(os.path.join(target_repo, ".git"))
        before_other = _snapshot_tree(os.path.join(other_repo, ".git"))

        # Even if GIT_DIR / GIT_WORK_TREE point to another repo, scopecheck stays strictly in target_repo.
        poison = {
            "GIT_DIR": os.path.join(other_repo, ".git"),
            "GIT_WORK_TREE": other_repo,
        }
        with mock.patch.dict(os.environ, poison, clear=False):
            result = check_scope("Check `only_in_target` and `foreign_sym`.", ["src/ok.py"], target_repo)

        self.assertEqual(result, {"ok": True, "outside": {}})
        self.assertEqual(_snapshot_tree(os.path.join(target_repo, ".git")), before_target)
        self.assertEqual(_snapshot_tree(os.path.join(other_repo, ".git")), before_other)
        self.assertFalse(os.path.exists(os.path.join(target_repo, ".git", "index.lock")))

    def test_symlinked_repo_root_and_absolute_allowed_paths(self) -> None:
        real_repo = os.path.join(self.base, "real_repo")
        sym_repo = os.path.join(self.base, "sym_repo")
        _init_git_repo(
            real_repo,
            self.home,
            {
                "src/a.py": "shared_id = 1\n",
                "src/b.py": "shared_id = 2\n",
            },
        )
        os.symlink(real_repo, sym_repo)

        task = "Update `shared_id`."
        # Allowed file passed via symlinked absolute path must normalize to src/a.py.
        result = check_scope(task, [os.path.join(sym_repo, "src/a.py")], sym_repo)
        self.assertEqual(result, {"ok": False, "outside": {"shared_id": ["src/b.py"]}})

        ok_result = check_scope(
            task,
            [os.path.join(sym_repo, "src/a.py"), os.path.join(real_repo, "src/b.py")],
            sym_repo,
        )
        self.assertEqual(ok_result, {"ok": True, "outside": {}})

    def test_rejects_non_git_directory_and_subdirectory(self) -> None:
        non_git = os.path.join(self.base, "not_a_repo")
        os.makedirs(non_git, exist_ok=True)
        with self.assertRaises(ValueError):
            check_scope("Touch `sym`.", [], non_git)

        repo = os.path.join(self.base, "nested_repo")
        _init_git_repo(repo, self.home, {"sub/a.py": "sym = 1\n"})
        with self.assertRaises(ValueError):
            check_scope("Touch `sym`.", [], os.path.join(repo, "sub"))

    def test_check_intake_scope_formats_outside_and_handles_ok_and_errors(self) -> None:
        repo = os.path.join(self.base, "intake_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/a.py": "alpha_sym = 1\nbeta_sym = 2\n",
                "src/b.py": "x = alpha_sym\n",
                "src/c.py": "y = beta_sym\n",
            },
        )
        self.assertIsNone(check_intake_scope("Update `alpha_sym`.", ["src/a.py", "src/b.py"], repo))

        refused = check_intake_scope("Update `alpha_sym` and `beta_sym`.", ["src/a.py"], repo)
        self.assertIsNotNone(refused)
        msg, rc = refused
        self.assertEqual(rc, EXIT_OUTSIDE)
        self.assertIn("alpha_sym", msg)
        self.assertIn("src/b.py", msg)
        self.assertIn("beta_sym", msg)
        self.assertIn("src/c.py", msg)
        self.assertNotIn("src/a.py", msg)

        # Invalid repo and missing git binary return clean error tuple (rc=1) instead of raising.
        err_repo = check_intake_scope("Touch `alpha_sym`.", ["src/a.py"], os.path.join(self.base, "missing"))
        self.assertIsNotNone(err_repo)
        self.assertEqual(err_repo[1], 1)
        self.assertIn("scope check failed", err_repo[0])

        err_git = check_intake_scope(
            "Touch `alpha_sym`.",
            ["src/a.py"],
            repo,
            git_cmd=os.path.join(self.base, "no-such-git-bin"),
        )
        self.assertIsNotNone(err_git)
        self.assertEqual(err_git[1], 1)
        self.assertIn("scope check failed", err_git[0])

    def test_extract_workro_imports_ignores_string_literals_and_in_string_comments(self) -> None:
        stub = (
            "STUB = '''#!{python}\n"
            "import json\n"
            "from workro import cli, exec_local, schema\n"
            "'''\n"
        )
        self.assertNotIn("workro.schema", _extract_workro_imports(stub))

        one_liner = 'token = "#"; from workro.route import route\n'
        imports = _extract_workro_imports(one_liner)
        self.assertEqual(imports, {"workro", "workro.route", "workro.route.route"})

    def test_companion_test_schema_stub_templates_not_listed_in_real_repo(self) -> None:
        result = check_scope("Update schema validation.", ["src/workro/schema.py"], REPO_ROOT)
        companion = set(result.get("companion_tests", {}).get("workro.schema", []))
        self.assertNotIn("tests/test_workro_run_intake.py", companion)
        self.assertNotIn("tests/test_workro_run_datalevel.py", companion)

    def test_companion_test_partial_allowlist_still_reports_unlisted_companions(self) -> None:
        repo = os.path.join(self.base, "partial_allow_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def route():\n    return 1\n",
                "tests/test_route_a.py": "from workro.route import route\n",
                "tests/test_route_b.py": "from workro import route\n",
            },
        )
        allowed = ["src/workro/route.py", "tests/test_route_a.py"]
        result = check_scope("Update routing.", allowed, repo)
        self.assertTrue(result["ok"])
        self.assertEqual(
            result.get("companion_tests"),
            {"workro.route": ["tests/test_route_b.py"]},
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(check_intake_scope("Update routing.", allowed, repo))
        self.assertIn("advisory", err.getvalue())
        self.assertIn("tests/test_route_b.py", err.getvalue())
        self.assertNotIn("tests/test_route_a.py", err.getvalue())

    def test_companion_test_lists_tracked_non_test_prefix_file_under_tests(self) -> None:
        repo = os.path.join(self.base, "harness_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/cli.py": "def cli():\n    return 1\n",
                "tests/cli_harness.py": "from workro import cli\n",
                "tests/test_cli.py": "from workro.cli import cli\n",
            },
        )
        result = check_scope("Update cli module.", ["src/workro/cli.py"], repo)
        self.assertTrue(result["ok"])
        companion = set(result.get("companion_tests", {}).get("workro.cli", []))
        self.assertIn("tests/cli_harness.py", companion)
        self.assertIn("tests/test_cli.py", companion)

    def test_companion_test_advises_unlisted_route_tests_and_is_silent_when_listed(self) -> None:
        repo = os.path.join(self.base, "companion_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def route():\n    return 1\n",
                "src/workro/policy.py": "def policy():\n    return 2\n",
                "tests/test_route_from.py": "from workro import route\n",
                "tests/test_route_import.py": "import workro.route as route_mod\n",
                "tests/test_route_from_sub.py": "from workro.route import route\n",
                "tests/test_route_multi.py": (
                    "from workro import (\n"
                    "    policy,\n"
                    "    route as r,\n"
                    ")\n"
                ),
                "tests/test_unrelated.py": (
                    "from workro import policy as route\n"
                    "from workro.route_helper import x\n"
                    "# from workro import route\n"
                ),
            },
        )
        task = "Update src/workro/route.py routing behavior."
        result = check_scope(task, ["src/workro/route.py"], repo)
        expected_tests = [
            "tests/test_route_from.py",
            "tests/test_route_from_sub.py",
            "tests/test_route_import.py",
            "tests/test_route_multi.py",
        ]
        self.assertTrue(result["ok"])
        self.assertEqual(result["outside"], {})
        self.assertEqual(result.get("companion_tests"), {"workro.route": expected_tests})

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(check_intake_scope(task, ["src/workro/route.py"], repo))
        msg = err.getvalue()
        for test_path in expected_tests:
            self.assertIn(test_path, msg)
        self.assertNotIn("tests/test_unrelated.py", msg)
        companion_lines = [ln.strip() for ln in msg.splitlines() if ln.strip().startswith("companion-test ")]
        self.assertEqual(len(companion_lines), 1)
        self.assertIn("workro.route", companion_lines[0])

        # Listing every companion test in allowed_files clears the advisory.
        allowed_all = ["src/workro/route.py", *expected_tests]
        self.assertEqual(check_scope(task, allowed_all, repo), {"ok": True, "outside": {}})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(check_intake_scope(task, allowed_all, repo))
        self.assertEqual(err.getvalue(), "")

    def test_companion_test_distinct_prefix_on_separate_lines_with_identifier_refs(self) -> None:
        repo = os.path.join(self.base, "both_kinds_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def select_lane():\n    return 1\n",
                "src/workro/cli.py": "lane = select_lane()\n",
                "tests/test_route.py": "from workro.route import select_lane\n",
            },
        )
        task = "Update `select_lane` in `src/workro/route.py`."
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            refused = check_intake_scope(task, ["src/workro/route.py"], repo)
        self.assertIsNotNone(refused)
        msg, rc = refused
        self.assertEqual(rc, EXIT_OUTSIDE)
        body_lines = [ln.strip() for ln in msg.splitlines()[1:]]
        ref_lines = [ln for ln in body_lines if ln.startswith("ref ")]
        comp_lines = [ln.strip() for ln in err.getvalue().splitlines() if ln.strip().startswith("companion-test ")]
        self.assertEqual(len(ref_lines), 1)
        self.assertFalse([ln for ln in body_lines if ln.startswith("companion-test ")])
        self.assertEqual(len(comp_lines), 1)
        self.assertIn("select_lane", ref_lines[0])
        self.assertIn("src/workro/cli.py", ref_lines[0])
        self.assertIn("workro.route", comp_lines[0])
        self.assertIn("tests/test_route.py", comp_lines[0])

    def test_intake_refuses_outside_references_in_source_and_data(self) -> None:
        repo = os.path.join(self.base, "fixtures_repo")
        outside_files = {
            "bin/fixtures/runner": "#!/bin/sh\necho example_setting\n",
            "fixtures/example.txt": "example_setting: 1\n",
            "scripts/fixtures/deploy.sh": "#!/bin/sh\necho example_setting\n",
            "src/workro/fixtures/schema.json": '{"example_setting": true}\n',
            "src/workro/other.py": "from workro.example import example_setting\n",
            "tests/fixtures/cli/handover.json": '{"example_setting": true}\n',
            "tests/fixtures/remote_dispatch/fake_agy_dispatch.sh": "#!/bin/sh\necho example_setting\n",
            "tests/fixtures/replay/" "R1_scenario.json": '{"example_setting": true}\n',
            "tests/support.txt": "example_setting: 1\n",
            "tests/test_upper.PY": "from workro.example import example_setting\n",
            "tests/test_window.pyw": "example_setting: int = 1\n",
            "tests/test_stub.pyi": "example_setting: int\n",
            "tests/test_runner": "#!/usr/bin/env python3\nfrom workro.example import example_setting\n",
        }
        allowed = ["src/workro/example.py", "tests/test_example.py"]
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/example.py": "example_setting = 1\n",
                "tests/test_example.py": "from workro.example import example_setting\n",
                **outside_files,
            },
        )

        for path in outside_files:
            with self.subTest(path=path):
                isolated = [*allowed, *(other for other in outside_files if other != path)]
                message, code = check_intake_scope("Update `example_setting`.", isolated, repo) or ("", EXIT_OK)
                self.assertEqual(code, EXIT_OUTSIDE)
                self.assertIn(f"  ref example_setting: {path}", message.splitlines())
                self.assertNotIn("not-parseable-test:", message)

    def test_companion_test_recognizes_uppercase_extension_and_python_shebang(self) -> None:
        python_files = {
            "tests/test_upper.PY": "",
            "tests/test_runner": "#!/usr/bin/python3.9\n",
            "tests/test_window.pyw": "#!/usr/bin/env python3\n",
            "tests/test_stub.pyi": "#!/usr/bin/env -S python3 -I\n",
        }
        repo = os.path.join(self.base, "python_tests_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/example.py": "example_setting = 1\n",
                **{path: shebang + "import workro.example\n" for path, shebang in python_files.items()},
                "tests/non_python.sh": "#!/bin/sh\nimport workro.example\n",
                "tests/non_python_env.sh": "#!/usr/bin/env sh python3\nimport workro.example\n",
            },
        )
        result = check_scope("Update the implementation.", ["src/workro/example.py"], repo)
        companions = result.get("companion_tests", {}).get("workro.example", [])
        for path in python_files:
            with self.subTest(path=path):
                self.assertIn(path, companions)
        self.assertEqual(companions, sorted(python_files))
        self.assertNotIn("not_parseable_tests", result)

    def test_companion_test_nested_package_and_init_dotted_paths(self) -> None:
        repo = os.path.join(self.base, "pkg_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/pkg/__init__.py": "PKG = 1\n",
                "src/workro/pkg/sub.py": "def helper():\n    return 1\n",
                "tests/test_sub_from_pkg.py": "from workro.pkg import sub\n",
                "tests/test_sub_import.py": "import workro.pkg.sub\n",
                "tests/test_sub_from_sub.py": "from workro.pkg.sub import helper\n",
                "tests/test_pkg_only.py": "from workro import pkg\n",
                "tests/test_wrong_top.py": "from workro import sub\nimport workro.sub\n",
            },
        )
        res_sub = check_scope("Update sub module.", ["src/workro/pkg/sub.py"], repo)
        self.assertTrue(res_sub["ok"])
        self.assertEqual(
            res_sub.get("companion_tests"),
            {
                "workro.pkg.sub": [
                    "tests/test_sub_from_pkg.py",
                    "tests/test_sub_from_sub.py",
                    "tests/test_sub_import.py",
                ]
            },
        )

        res_pkg = check_scope("Update pkg init.", ["src/workro/pkg/__init__.py"], repo)
        self.assertTrue(res_pkg["ok"])
        self.assertEqual(
            res_pkg.get("companion_tests"),
            {
                "workro.pkg": [
                    "tests/test_pkg_only.py",
                    "tests/test_sub_from_pkg.py",
                    "tests/test_sub_from_sub.py",
                    "tests/test_sub_import.py",
                ]
            },
        )

    def test_companion_test_no_refusal_for_tests_only_or_docs_only_task(self) -> None:
        repo = os.path.join(self.base, "tests_docs_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def route():\n    return 1\n",
                "tests/test_route.py": "from workro.route import route\n",
                "tests/test_route_extra.py": "from workro import route\n",
                "docs/guide.md": "Routing overview.\n",
            },
        )
        self.assertEqual(
            check_scope("Improve route test coverage.", ["tests/test_route.py"], repo),
            {"ok": True, "outside": {}},
        )
        self.assertIsNone(
            check_intake_scope("Improve route test coverage.", ["tests/test_route.py"], repo)
        )
        self.assertEqual(
            check_scope("Clarify routing docs.", ["docs/guide.md"], repo),
            {"ok": True, "outside": {}},
        )
        self.assertIsNone(
            check_intake_scope("Clarify routing docs.", ["docs/guide.md"], repo)
        )

    def test_companion_test_textual_tracked_regular_files_only_skips_symlinks_and_no_exec(self) -> None:
        repo = os.path.join(self.base, "textual_repo")
        marker = os.path.join(self.base, "executed_marker.txt")
        external_test = os.path.join(self.base, "external_test.py")
        with open(external_test, "w", encoding="utf-8") as fh:
            fh.write("from workro import route\n")

        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "raise RuntimeError('must not execute or import')\n",
                "tests/test_real.py": (
                    "import pathlib\n"
                    f"pathlib.Path({marker!r}).write_text('executed')\n"
                    "raise SystemExit(99)\n"
                    "from workro import route\n"
                ),
                "tests/blob.bin": b"\x00from workro import route\n",
                "scripts/helper.py": "from workro import route\n",
            },
            untracked={"tests/test_untracked.py": "from workro import route\n"},
        )
        env = _clean_git_env(self.home)
        sym_inside = os.path.join(repo, "tests/test_sym_inside.py")
        sym_outside = os.path.join(repo, "tests/test_sym_outside.py")
        os.symlink("test_real.py", sym_inside)
        os.symlink(external_test, sym_outside)
        subprocess.run(
            ["git", "-C", repo, "add", "tests/test_sym_inside.py", "tests/test_sym_outside.py"],
            env=env,
            check=True,
        )

        # Pass symlinked repo root to exercise realpath normalization as on macOS.
        sym_repo = os.path.join(self.base, "sym_textual_repo")
        os.symlink(repo, sym_repo)

        before_modules = set(sys.modules.keys())
        result = check_scope("Update routing.", [os.path.join(sym_repo, "src/workro/route.py")], sym_repo)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outside"], {})
        self.assertEqual(result.get("companion_tests"), {"workro.route": ["tests/test_real.py"]})
        self.assertFalse(os.path.exists(marker))
        self.assertNotIn("test_real", sys.modules)
        self.assertEqual(set(sys.modules.keys()) - before_modules, set())

    def test_companion_test_against_workro_repo_readonly(self) -> None:
        result = check_scope("Update routing logic.", ["src/workro/route.py"], REPO_ROOT)
        self.assertTrue(result["ok"])
        self.assertEqual(result["outside"], {})
        companion = set(result.get("companion_tests", {}).get("workro.route", []))
        for required in (
            "tests/test_route.py",
            "tests/test_route_bundle.py",
            "tests/test_route_dims.py",
        ):
            self.assertIn(required, companion)
        self.assertNotIn("tests/test_scopecheck.py", companion)

    def _route_fixture(self, test_rel: str, test_body: str, *, test_bytes: bytes = None) -> tuple:
        repo = os.path.join(self.base, "route_" + test_rel.replace("/", "_"))
        content = test_body if test_bytes is None else test_bytes
        files = {
            "src/workro/route.py": "def route():\n    return 1\n",
            test_rel: content,
        }
        _init_git_repo(repo, self.home, files)
        return repo, test_rel

    def test_companion_test_ast_bad_indentation_lists_not_parseable(self) -> None:
        body = "def f():\n    x = 1\n  y = 2\nfrom workro.route import route\n"
        repo, test_rel = self._route_fixture("tests/test_bad_indent.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        self.assertEqual(result.get("not_parseable_tests"), [test_rel])
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], repo))
        self.assertIn(f"not-parseable-test: {test_rel}", err_buf.getvalue())

    def test_companion_test_nul_byte_lists_not_parseable_and_prints_without_refusal(self) -> None:
        body = b"from workro.route import route\n\x00\n"
        repo, test_rel = self._route_fixture("tests/test_nul.py", "", test_bytes=body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        self.assertEqual(result.get("not_parseable_tests"), [test_rel])
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], repo))
        self.assertIn(f"not-parseable-test: {test_rel}", err_buf.getvalue())

    def test_companion_test_non_utf8_lists_not_parseable_and_prints_without_refusal(self) -> None:
        body = b"# \xff\nfrom workro.route import route\n"
        repo, test_rel = self._route_fixture("tests/test_badenc.py", "", test_bytes=body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        self.assertEqual(result.get("not_parseable_tests"), [test_rel])
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], repo))
        self.assertIn(f"not-parseable-test: {test_rel}", err_buf.getvalue())

    def test_companion_test_recursion_depth_lists_not_parseable_and_prints_without_refusal(self) -> None:
        body = "a" + ".b" * 20000 + "\n"
        repo, test_rel = self._route_fixture("tests/test_deep.py", body)

        parser_hits_recursion = False
        try:
            ast.parse(body)
        except RecursionError:
            parser_hits_recursion = True

        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        if parser_hits_recursion:
            self.assertEqual(result.get("not_parseable_tests"), [test_rel])
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], repo))
            self.assertIn(f"not-parseable-test: {test_rel}", err_buf.getvalue())

        # Also exercise the RecursionError handler directly so Python 3.9 (whose
        # ast.parse does not check recursion depth on attribute chains) still
        # verifies the handler and stderr note.
        with patch("workro.scopecheck.ast.parse", side_effect=RecursionError("depth exceeded")):
            mocked_result = check_scope("Update routing.", ["src/workro/route.py"], repo)
            self.assertTrue(mocked_result["ok"])
            self.assertNotIn("companion_tests", mocked_result)
            self.assertEqual(mocked_result.get("not_parseable_tests"), [test_rel])
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], repo))
            self.assertIn(f"not-parseable-test: {test_rel}", err_buf.getvalue())

    def test_companion_test_ast_form_feed_import_found(self) -> None:
        body = "from\fworkro.route import route\n"
        repo, test_rel = self._route_fixture("tests/test_ff.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertEqual(result.get("companion_tests"), {"workro.route": [test_rel]})

    def test_companion_test_ast_spaces_around_dot_import_found(self) -> None:
        body = "import workro . route\n"
        self.assertIn("workro.route", _extract_workro_imports(body))
        repo, test_rel = self._route_fixture("tests/test_spaces.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertEqual(result.get("companion_tests"), {"workro.route": [test_rel]})

    def test_companion_test_ast_backslash_continuation_import_found(self) -> None:
        body = "import workro.\\\n    route\n"
        self.assertIn("workro.route", _extract_workro_imports(body))
        repo, test_rel = self._route_fixture("tests/test_cont.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertEqual(result.get("companion_tests"), {"workro.route": [test_rel]})

    def test_companion_test_ast_import_after_colon_on_one_line_found(self) -> None:
        body = "if True: from workro.route import route\n"
        self.assertIn("workro.route", _extract_workro_imports(body))
        repo, test_rel = self._route_fixture("tests/test_colon.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertEqual(result.get("companion_tests"), {"workro.route": [test_rel]})

    def test_companion_test_ast_fstring_body_ignored(self) -> None:
        body = "x = f'''\nfrom workro.route import route\n'''\n"
        self.assertNotIn("workro.route", _extract_workro_imports(body))
        repo, test_rel = self._route_fixture("tests/test_fstr.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)

    def test_companion_test_ast_bom_import_found(self) -> None:
        body = b"\xef\xbb\xbffrom workro.route import route\n"
        repo, test_rel = self._route_fixture("tests/test_bom.py", "", test_bytes=body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertEqual(result.get("companion_tests"), {"workro.route": [test_rel]})

    def test_companion_test_ast_unclosed_paren_lists_not_parseable(self) -> None:
        body = "from workro.other import (\n    x\nfrom workro.route import route\n"
        repo, test_rel = self._route_fixture("tests/test_unclosed_paren.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        self.assertEqual(result.get("not_parseable_tests"), [test_rel])

    def test_companion_test_ast_unclosed_string_lists_not_parseable(self) -> None:
        body = 'x = """\nfrom workro.fake import nope\n'
        with self.assertRaises(SyntaxError):
            _extract_workro_imports(body)
        repo, test_rel = self._route_fixture("tests/test_unclosed_str.py", body)
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertEqual(result.get("not_parseable_tests"), [test_rel])
        self.assertNotIn("workro.fake", str(result))

    def test_companion_test_skips_files_over_one_mb(self) -> None:
        repo = os.path.join(self.base, "big_repo")
        big_body = b"# padding\n" + b"x = 1\n" * ((1024 * 1024 // 6) + 1)
        big_body += b"from workro.route import route\n"
        self.assertGreater(len(big_body), 1024 * 1024)
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def route():\n    return 1\n",
                "tests/test_big.py": big_body,
            },
        )
        result = check_scope("Update routing.", ["src/workro/route.py"], repo)
        self.assertTrue(result["ok"])
        self.assertNotIn("companion_tests", result)
        self.assertNotIn("not_parseable_tests", result)


class ScopeCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home, exist_ok=True)
        self.repo = os.path.join(self.base, "cli_repo")
        _init_git_repo(
            self.repo,
            self.home,
            {
                "src/export.py": "worktree_path = 'a'\n",
                "tests/test_export.py": "assert worktree_path == 'a'\n",
                "src/delivery.py": "use = worktree_path\n",
            },
        )
        self.task_file = os.path.join(self.base, "task.md")
        with open(self.task_file, "w", encoding="utf-8") as fh:
            fh.write("Refactor `worktree_path` in `src/export.py` and `tests/test_export.py`.\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = _clean_git_env(self.home)
        env["PYTHONPATH"] = SRC_DIR
        return subprocess.run(
            [sys.executable, "-B", "-m", "workro.scopecheck", *args],
            cwd=self.base,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_exit_3_when_outside_references_exist(self) -> None:
        # Test space-separated P... form.
        proc = self._run_cli(
            "--task-file", self.task_file,
            "--allowed-file", "src/export.py", "tests/test_export.py",
            "--repo", self.repo,
        )
        self.assertEqual(proc.returncode, EXIT_OUTSIDE, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout),
            {"ok": False, "outside": {"worktree_path": ["src/delivery.py"]}},
        )

        # Test repeated --allowed-file form.
        proc_rep = self._run_cli(
            "--task-file", self.task_file,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--repo", self.repo,
        )
        self.assertEqual(proc_rep.returncode, EXIT_OUTSIDE, proc_rep.stderr)
        self.assertEqual(
            json.loads(proc_rep.stdout),
            {"ok": False, "outside": {"worktree_path": ["src/delivery.py"]}},
        )

    def test_cli_exit_0_when_ok(self) -> None:
        proc = self._run_cli(
            "--task-file", self.task_file,
            "--allowed-file", "src/export.py", "tests/test_export.py", "src/delivery.py",
            "--repo", self.repo,
        )
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"ok": True, "outside": {}})

    def test_cli_directory_glob_covers_nested_files_only(self) -> None:
        repo = os.path.join(self.base, "directory_glob_repo")
        _init_git_repo(repo, self.home, {
            "pkg/a/file.py": "nested_use = 1\n",
            "pkg/top.py": "top_use = 1\n",
        })
        for ident, code, outside in (
            ("nested_use", EXIT_OK, {}),
            ("top_use", EXIT_OUTSIDE, {"top_use": ["pkg/top.py"]}),
        ):
            Path(self.task_file).write_text(f"Rename `{ident}`.\n", encoding="utf-8")
            for base_args in ((), ("--base-sha", "HEAD")):
                with self.subTest(ident=ident, base_args=base_args):
                    proc = self._run_cli(
                        "--task-file", self.task_file,
                        "--allowed-file", "pkg/*/",
                        "--repo", repo, *base_args,
                    )
                    self.assertEqual(proc.returncode, code, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), {"ok": code == EXIT_OK, "outside": outside})

    def test_cli_error_exit_distinct_from_0_and_3(self) -> None:
        missing_task = os.path.join(self.base, "missing.md")
        proc = self._run_cli("--task-file", missing_task, "--repo", self.repo)
        self.assertNotIn(proc.returncode, (EXIT_OK, EXIT_OUTSIDE))
        self.assertIn("scopecheck:", proc.stderr)

        # Direct main() call on invalid repo returns 1 (neither 0 nor 3).
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc = main(["--task-file", self.task_file, "--repo", os.path.join(self.base, "nope")])
        self.assertEqual(rc, 1)
        self.assertIn("scopecheck:", err_buf.getvalue())

    def test_cli_exit_0_for_unlisted_companion_test_advisory(self) -> None:
        repo = os.path.join(self.base, "cli_companion_repo")
        _init_git_repo(
            repo,
            self.home,
            {
                "src/workro/route.py": "def route():\n    return 1\n",
                "tests/test_route.py": "from workro.route import route\n",
            },
        )
        task_path = os.path.join(self.base, "companion_task.md")
        with open(task_path, "w", encoding="utf-8") as fh:
            fh.write("Adjust routing behavior in src/workro/route.py.\n")

        proc = self._run_cli(
            "--task-file", task_path,
            "--allowed-file", "src/workro/route.py",
            "--repo", repo,
        )
        self.assertEqual(proc.returncode, EXIT_OK, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout),
            {"ok": True, "outside": {}, "companion_tests": {"workro.route": ["tests/test_route.py"]}},
        )

        proc_ok = self._run_cli(
            "--task-file", task_path,
            "--allowed-file", "src/workro/route.py", "tests/test_route.py",
            "--repo", repo,
        )
        self.assertEqual(proc_ok.returncode, EXIT_OK, proc_ok.stderr)
        self.assertEqual(json.loads(proc_ok.stdout), {"ok": True, "outside": {}})


class PinnedBaseShaTests(unittest.TestCase):
    """check_scope(base_sha=...) reads only regular blobs of the pinned commit."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = os.path.realpath(self._tmp.name)
        self.home = os.path.join(self.base, "home")
        os.makedirs(self.home)
        self.repo = os.path.join(self.base, "repo")
        self.env = _clean_git_env(self.home)
        _init_git_repo(self.repo, self.home, {
            "src/workro/route.py": "def route():\n    return 1\n",
            "src/clean.py": "nothing here\n",
            "src/legacy.py": "pinned_ident = 1\n",
            "tests/test_route.py": "from workro.route import route\n",
        })
        self.base_sha = self._git("rev-parse", "HEAD")

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", *_GIT_NO_AUTO_ARGS, "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t.invalid", *args],
                              env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def test_pinned_base_ignores_dirty_untracked_and_newer_head(self) -> None:
        os.remove(os.path.join(self.repo, "src/legacy.py"))
        with open(os.path.join(self.repo, "src/clean.py"), "w", encoding="utf-8") as fh:
            fh.write("newer_ident dirty\n")
        with open(os.path.join(self.repo, "src/untracked.py"), "w", encoding="utf-8") as fh:
            fh.write("newer_ident\n")
        self._git("rm", "-q", "--cached", "src/legacy.py")
        with open(os.path.join(self.repo, "src/head.py"), "w", encoding="utf-8") as fh:
            fh.write("newer_ident\n")
        self._git("add", "src/head.py")
        self._git("commit", "-qm", "newer")
        allowed = ["src/workro/route.py", "tests/test_route.py"]
        self.assertEqual(check_scope("Use `newer_ident`.", allowed, self.repo, base_sha=self.base_sha), {"ok": True, "outside": {}})
        self.assertFalse(check_scope("Use `newer_ident`.", allowed, self.repo)["ok"])  # legacy working-tree mode
        # A reference that exists only at the pinned base still refuses with EXIT_OUTSIDE.
        msg, rc = check_intake_scope("Use `pinned_ident`.", allowed, self.repo, base_sha=self.base_sha)
        self.assertEqual(rc, EXIT_OUTSIDE)
        self.assertIn("  ref pinned_ident: src/legacy.py", msg.splitlines())
        self.assertIsNone(check_intake_scope("Use `pinned_ident`.", allowed, self.repo))

    def test_pinned_base_skips_symlinks_and_gitlinks(self) -> None:
        os.symlink("pinned_link_ident", os.path.join(self.repo, "src/link.py"))
        self._git("add", "src/link.py")
        self._git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/pinned_link_ident")
        self._git("commit", "-qm", "links")
        head = self._git("rev-parse", "HEAD")
        modes = self._git("ls-tree", "-r", head)
        self.assertIn("120000", modes)
        self.assertIn("160000", modes)
        result = check_scope("Use `pinned_link_ident`.", ["src/clean.py"], self.repo, base_sha=head)
        self.assertEqual(result, {"ok": True, "outside": {}})

    def test_invalid_or_flag_like_base_sha_fails_closed(self) -> None:
        tree = self._git("rev-parse", "HEAD^{tree}")
        for bad in ("", "   ", "-h", "--output=x", "HEAD\n", "f" * 40, tree, "HEAD:src/clean.py"):
            with self.subTest(base_sha=bad):
                with self.assertRaises(ValueError):
                    check_scope("Use `pinned_ident`.", ["src/clean.py"], self.repo, base_sha=bad)
                msg, rc = check_intake_scope("Use `pinned_ident`.", ["src/clean.py"], self.repo, base_sha=bad)
                self.assertEqual(rc, 1)
                self.assertIn("scope check failed", msg)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(main(["--task-file", os.devnull, "--repo", self.repo, "--base-sha=--version"]), 1)
        self.assertIn("invalid base_sha", err.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.repo, "x")))

    def test_unlisted_companion_test_is_advisory_with_pinned_base(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(check_intake_scope("Update routing.", ["src/workro/route.py"], self.repo, base_sha=self.base_sha))
        self.assertIn("advisory", err.getvalue())
        self.assertIn("companion-test workro.route: tests/test_route.py", err.getvalue())
        result = check_scope("Update routing.", ["src/workro/route.py"], self.repo, base_sha=self.base_sha)
        self.assertEqual(result, {"ok": True, "outside": {}, "companion_tests": {"workro.route": ["tests/test_route.py"]}})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            msg, rc = check_intake_scope("Update `pinned_ident`.", ["src/workro/route.py"], self.repo, base_sha=self.base_sha)
        self.assertEqual(rc, EXIT_OUTSIDE)
        self.assertIn("src/legacy.py", msg)
        self.assertNotIn("companion-test", msg)
        self.assertIn("tests/test_route.py", err.getvalue())


if __name__ == "__main__":
    unittest.main()
