"""Tests for Item 593 Wave 4 Card W4-8: review_leg/verify_swift extraction and stderr redaction."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import (
    accept,
    accept_core,
    accept_decide,
    accept_fs,
    accept_policy,
    accept_scope,
    accept_store,
    plan_check,
    review_leg,
    verify_suggest,
    verify_swift,
    vm_adapter,
)
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parent.parent


def _synthetic_secrets() -> tuple[str, ...]:
    """Assemble synthetic secret-shaped strings dynamically so leak_scan stays clean."""
    return (
        "".join(("sk-", "syntheticToken", "0123456789abcd")),
        "".join(("ghp_", "SyntheticGitHubToken", "0123456789AB")),
        "".join(("AKIA", "SYNTHETIC", "EXAMPLE1234")),
        "".join(("BEGIN ", "PRIVATE KEY")),
    )


def _stdlib_module_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if not names:
        names = {
            "__future__", "collections", "contextlib", "dataclasses", "os", "pathlib",
            "posixpath", "re", "shlex", "signal", "subprocess", "sys", "threading",
            "time", "typing",
        }
    return names


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Workro",
        "GIT_AUTHOR_EMAIL": "workro-fixture",
        "GIT_COMMITTER_NAME": "Workro",
        "GIT_COMMITTER_EMAIL": "workro-fixture",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )
    return proc.stdout.strip()


class TestModuleExtractionsAndSizes(unittest.TestCase):
    def test_new_modules_import_standalone_and_stdlib_only(self) -> None:
        stdlib_names = _stdlib_module_names()
        for mod_name, rel_path in (
            ("workro.review_leg", "src/workro/review_leg.py"),
            ("workro.verify_swift", "src/workro/verify_swift.py"),
        ):
            with self.subTest(module=mod_name):
                src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
                tree = ast.parse(src)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".", 1)[0]
                            self.assertTrue(top in stdlib_names or top == "workro", f"non-stdlib import: {alias.name}")
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        top = node.module.split(".", 1)[0]
                        self.assertTrue(top in stdlib_names or top == "workro", f"non-stdlib import: {node.module}")

                env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
                proc = subprocess.run(
                    [sys.executable, "-c", f"import {mod_name}; print({mod_name}.__name__)"],
                    cwd=str(REPO_ROOT),
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), mod_name)

    def test_accept_policy_and_verify_suggest_shrank_by_at_least_450_loc(self) -> None:
        accept_policy_lines = (REPO_ROOT / "src/workro/accept_policy.py").read_text(encoding="utf-8").splitlines()
        verify_suggest_lines = (REPO_ROOT / "src/workro/verify_suggest.py").read_text(encoding="utf-8").splitlines()
        # Baseline before W4-8: accept_policy.py = 2075 LOC, verify_suggest.py = 2613 LOC.
        self.assertLessEqual(len(accept_policy_lines), 2075 - 450)
        self.assertLessEqual(len(verify_suggest_lines), 2613 - 450)

        ap_tree = ast.parse("\n".join(accept_policy_lines))
        ap_defs = {node.name for node in ap_tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        for moved in ("run_review_bounded", "wait_remote_orca_review_leg", "collect_local_review_aware", "ReviewLegCollection"):
            self.assertNotIn(moved, ap_defs)

        vs_tree = ast.parse("\n".join(verify_suggest_lines))
        vs_defs = {node.name for node in vs_tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        for moved in ("_suggest_swift_verify", "_extract_swift_test_types", "_parse_swift_package_test_targets"):
            self.assertNotIn(moved, vs_defs)
        self.assertIn("_pytest_has_pythonpath_for_targets", vs_defs)

    def test_reexports_and_accept_policy_time_patch_compatibility(self) -> None:
        for name in review_leg.__all__:
            self.assertIs(getattr(accept_policy, name), getattr(review_leg, name), name)
            self.assertIs(getattr(accept, name), getattr(review_leg, name), name)

        for name in verify_swift.__all__:
            self.assertIs(getattr(verify_suggest, name), getattr(verify_swift, name), name)
            self.assertIs(getattr(plan_check, name), getattr(verify_swift, name), name)

        fake_clock = SimpleNamespace(monotonic=lambda: 42.0, sleep=lambda _s: None, time=lambda: 100.0)
        with mock.patch.object(accept_policy, "time", fake_clock):
            self.assertIs(review_leg._policy_time(), fake_clock)
            self.assertEqual(review_leg._policy_time().monotonic(), 42.0)

    def test_verify_swift_and_unified_pytest_pythonpath_walk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "Package.swift").write_text(
                'let package = Package(name: "Demo", targets: [.testTarget(name: "DemoTests")])\n',
                encoding="utf-8",
            )
            test_file = root / "Tests" / "DemoTests" / "MathTests.swift"
            test_file.parent.mkdir(parents=True)
            test_file.write_text(
                "import XCTest\nfinal class MathTests: XCTestCase { func testAdd() {} }\n",
                encoding="utf-8",
            )
            self.assertEqual(
                verify_suggest._suggest_swift_verify(["Tests/DemoTests/MathTests.swift"], root),
                ["swift test --filter MathTests"],
            )

            # Verify unified _pytest_has_pythonpath_for_targets resolves ancestor pytest.ini.
            py_root = root / "pyproj"
            (py_root / "tests" / "unit").mkdir(parents=True)
            (py_root / "pytest.ini").write_text("[pytest]\npythonpath = src\n", encoding="utf-8")
            (py_root / "tests" / "unit" / "test_a.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            self.assertTrue(
                verify_suggest._checkout_pytest_has_pythonpath_for_targets(
                    py_root, ["tests/unit/test_a.py"], "src"
                )
            )
            self.assertFalse(
                verify_suggest._checkout_pytest_has_pythonpath_for_targets(
                    py_root, ["tests/unit/test_a.py"], "lib"
                )
            )

    def test_verify_suggest_monkeypatch_affects_plan_check_suggest_targeted_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            schemes = root / "App.xcodeproj" / "xcshareddata" / "xcschemes"
            schemes.mkdir(parents=True)
            (schemes / "DefaultScheme.xcscheme").write_text("<Scheme/>\n", encoding="utf-8")
            (root / "App").mkdir()
            (root / "App" / "Main.swift").write_text("struct App {}\n", encoding="utf-8")

            self.assertEqual(
                plan_check.suggest_targeted_verify(["App/Main.swift"], checkout=root),
                ["xcodebuild test -project App.xcodeproj -scheme DefaultScheme"],
            )
            with mock.patch.object(verify_suggest, "_find_xcode_scheme", return_value="Custom") as patched:
                got = plan_check.suggest_targeted_verify(["App/Main.swift"], checkout=root)
            self.assertEqual(got, ["xcodebuild test -project App.xcodeproj -scheme Custom"])
            self.assertEqual(patched.call_count, 1)

            with mock.patch.object(verify_swift, "_find_xcode_scheme", return_value="Direct") as direct_patched:
                got_direct = plan_check.suggest_targeted_verify(["App/Main.swift"], checkout=root)
            self.assertEqual(got_direct, ["xcodebuild test -project App.xcodeproj -scheme Direct"])
            self.assertEqual(direct_patched.call_count, 1)

            spm_root = root / "spm"
            (spm_root / "Tests" / "DemoTests").mkdir(parents=True)
            (spm_root / "Package.swift").write_text(
                'let package = Package(name: "Demo", targets: [.testTarget(name: "DemoTests")])\n',
                encoding="utf-8",
            )
            (spm_root / "Tests" / "DemoTests" / "MathTests.swift").write_text(
                "import XCTest\nfinal class MathTests: XCTestCase { func testAdd() {} }\n",
                encoding="utf-8",
            )
            with mock.patch.object(verify_suggest, "_extract_swift_test_types", return_value={"PatchedSuite"}):
                self.assertEqual(
                    plan_check.suggest_targeted_verify(["Tests/DemoTests/MathTests.swift"], checkout=spm_root),
                    ["swift test --filter PatchedSuite"],
                )

    def test_accept_policy_monkeypatch_review_term_grace_s_used_by_review_leg(self) -> None:
        fake_proc = SimpleNamespace(pid=424242, communicate=mock.Mock(return_value=("", "")))
        with mock.patch.object(os, "killpg") as killpg, mock.patch.object(accept_policy, "REVIEW_TERM_GRACE_S", 0.1):
            review_leg._terminate_review_group(fake_proc)
        fake_proc.communicate.assert_called_once_with(timeout=0.1)
        self.assertEqual(killpg.call_count, 2)

        timeouts_seen: list[object] = []

        class _FakeProc:
            pid = 424243
            returncode = -9

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def communicate(self, timeout=None):
                timeouts_seen.append(timeout)
                if len(timeouts_seen) == 1:
                    raise subprocess.TimeoutExpired(["fake-cmd"], timeout)
                return "", ""

        with mock.patch.object(os, "killpg"), \
                mock.patch.object(accept_policy, "REVIEW_TERM_GRACE_S", 0.1), \
                mock.patch.object(subprocess, "Popen", return_value=_FakeProc()):
            res = accept_policy.run_review_bounded(["fake-cmd"], {}, None, 0.05, lambda: None)
        self.assertEqual(res.returncode, 127)
        self.assertEqual(timeouts_seen, [0.05, 0.1])

        direct_proc = SimpleNamespace(pid=424244, communicate=mock.Mock(return_value=("", "")))
        with mock.patch.object(os, "killpg"), mock.patch.object(review_leg, "REVIEW_TERM_GRACE_S", 0.2):
            review_leg._terminate_review_group(direct_proc)
        direct_proc.communicate.assert_called_once_with(timeout=0.2)


class TestSubprocessStderrRedaction(unittest.TestCase):
    def _assert_scrubbed(self, text: str, secrets: tuple[str, ...]) -> None:
        self.assertIn("[REDACTED]", text)
        for token in secrets:
            self.assertNotIn(token, text)

    def test_accept_scope_run_detail_redacts_stderr(self) -> None:
        secrets = _synthetic_secrets()
        raw_stderr = "fatal: auth failed " + " ".join(secrets)
        runner = lambda argv, **_kw: accept_core.CommandResult(returncode=1, stdout="", stderr=raw_stderr)
        ok, _res, detail = accept_scope._run_detail(runner, ["git", "status"])
        self.assertIsNone(ok)
        self.assertIsInstance(detail, str)
        self._assert_scrubbed(detail, secrets)

    def test_accept_fs_read_head_and_clean_repo_redact_stderr(self) -> None:
        secrets = _synthetic_secrets()
        raw_stderr = "git stderr leak: " + " ".join(secrets)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / "a.txt").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-q", "-m", "init")

            # 1) _ensure_and_fetch_clean_repo: git init --bare failure
            roots: list[str] = []
            try:
                _, _, err_code, detail = accept_fs._ensure_and_fetch_clean_repo(
                    repo,
                    state_dir=None,
                    runner=lambda argv, **_kw: accept_core.CommandResult(1, "", raw_stderr),
                    snapshot_roots=roots,
                )
                self.assertEqual(err_code, "git_error")
                self._assert_scrubbed(detail or "", secrets)
            finally:
                accept_scope._purge_roots(roots)

            # 2) _ensure_and_fetch_clean_repo: git fetch failure (init succeeds, fetch fails)
            def _fail_on_fetch(argv, **kw):
                if "fetch" in argv:
                    return accept_core.CommandResult(128, "", raw_stderr)
                return accept_core.default_runner(argv, **kw)

            roots = []
            try:
                _, _, err_code, detail = accept_fs._ensure_and_fetch_clean_repo(
                    repo,
                    state_dir=None,
                    runner=_fail_on_fetch,
                    snapshot_roots=roots,
                )
                self.assertEqual(err_code, "fetch_failed")
                self._assert_scrubbed(detail or "", secrets)
            finally:
                accept_scope._purge_roots(roots)

            # 3) _ensure_and_fetch_clean_repo: git update-ref -d failure
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            roots = []
            try:
                cdir, _, f_err, _ = accept_fs._ensure_and_fetch_clean_repo(
                    repo,
                    state_dir=state_dir,
                    runner=None,
                    snapshot_roots=roots,
                    include_source_head=True,
                )
                self.assertIsNone(f_err)
                self.assertIsNotNone(cdir)

                def _fail_on_update_ref(argv, **kw):
                    if "update-ref" in argv:
                        return accept_core.CommandResult(1, "", raw_stderr)
                    return accept_core.default_runner(argv, **kw)

                _, _, err_code, detail = accept_fs._ensure_and_fetch_clean_repo(
                    repo,
                    state_dir=state_dir,
                    runner=_fail_on_update_ref,
                    snapshot_roots=roots,
                    include_source_head=False,
                )
                self.assertEqual(err_code, "git_error")
                self._assert_scrubbed(detail or "", secrets)
            finally:
                accept_scope._purge_roots(roots)

            # 4) _read_head_commit: rev-parse failure
            def _fail_on_rev_parse(argv, **kw):
                if "rev-parse" in argv:
                    return accept_core.CommandResult(128, "", raw_stderr)
                return accept_core.default_runner(argv, **kw)

            sha, detail = accept_fs._read_head_commit(repo, _fail_on_rev_parse)
            self.assertIsNone(sha)
            self._assert_scrubbed(detail or "", secrets)

    def test_accept_store_capture_review_audit_redacts_stderr(self) -> None:
        secrets = _synthetic_secrets()
        raw_stderr = "audit failed: " + " ".join(secrets)
        with tempfile.TemporaryDirectory() as td:
            ledger = Ledger(td)
            res = accept_store.capture_review_audit(
                ledger=ledger,
                node="rev-1",
                session="sess-1",
                repo="org/demo",
                base_sha="a" * 40,
                tip_sha="b" * 40,
                diff_sha256="c" * 64,
                audit_argv=["fake-audit"],
                runner=lambda argv, **_kw: accept_core.CommandResult(1, "", raw_stderr),
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "audit_entry_failed")
            self._assert_scrubbed(res.detail or "", secrets)

    def test_accept_decide_redacts_head_detail_and_ledger_detail(self) -> None:
        secrets = _synthetic_secrets()
        leak_msg = "detail leak: " + " ".join(secrets)
        base_sha = "a" * 40
        tip_sha = "b" * 40
        diff_sha = "c" * 64

        with tempfile.TemporaryDirectory() as td:
            # 1) open_pr with pre_push_check returning head_detail
            ledger = Ledger(td)
            ledger.append({
                "type": "accept",
                "node": "impl-1",
                "node_type": "implement",
                "repo": "org/demo",
                "commit": base_sha,
                "sha": tip_sha,
                "diff_sha256": diff_sha,
                "timestamp": 1_800_000_000.0,
            })
            with mock.patch.object(
                accept_decide,
                "verify_head_matches",
                return_value=(False, None, "head_changed_after_accept", leak_msg),
            ):
                res = accept_decide.open_pr(
                    ledger=ledger,
                    repo_path=td,
                    repo="org/demo",
                    node="impl-1",
                    tip_sha=tip_sha,
                    diff_sha256=diff_sha,
                    branch="workro/demo",
                    base_branch="main",
                    title="Demo",
                    body="Body",
                    push_url="https://example.invalid/org/demo.git",
                    verify_head=True,
                    pre_push_check=lambda: None,
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "head_changed_after_accept")
            self._assert_scrubbed(res.detail or "", secrets)

            # 2) _open_remote_pr_locked corrupt ledger detail
            with mock.patch.object(
                accept_decide,
                "_safe_read_ledger_events",
                return_value=(None, "corrupt_ledger", leak_msg),
            ):
                res2 = accept_decide.open_remote_pr(
                    ledger=ledger,
                    node="impl-1",
                    repo="org/demo",
                    branch="workro/demo",
                    base_branch="main",
                    base_sha=base_sha,
                    tip_sha=tip_sha,
                    title="Demo",
                    body_file=Path(td) / "body.md",
                    push_url="https://example.invalid/org/demo.git",
                )
            self.assertFalse(res2.ok)
            self.assertEqual(res2.reason, "corrupt_ledger")
            self._assert_scrubbed(res2.detail or "", secrets)

            # 3) _read_created_pr stderr
            _, _, reason, detail, _ = accept_decide._read_created_pr(
                lambda argv, **_kw: accept_core.CommandResult(1, "", leak_msg),
                cwd=td,
                repo="org/demo",
                branch="workro/demo",
                base_branch="main",
                tip_sha=tip_sha,
            )
            self.assertEqual(reason, "pr_view_failed")
            self._assert_scrubbed(detail or "", secrets)

    def test_vm_adapter_apply_patch_and_static_check_redact_secrets(self) -> None:
        secrets = _synthetic_secrets()
        leak_line = " ".join(secrets)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            (repo / "keep.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", "keep.txt")
            _git(repo, "commit", "-q", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # 1) _apply_patch_to_stage scrubs git apply stderr
            fake_stderr = f"error: patch failed: {leak_line}\n".encode("utf-8")
            with mock.patch.object(vm_adapter, "_run_git", return_value=(1, b"", fake_stderr, None)):
                head, reason, detail = vm_adapter._apply_patch_to_stage(
                    str(repo), td, "diff --git a/x b/x\n", "msg", td, {}, lambda: 5.0, "git"
                )
            self.assertIsNone(head)
            self.assertEqual(reason, "patch_apply_failed")
            self._assert_scrubbed(detail, secrets)

            # 2) precheck_vm_patch scrubs static_check_failed for both .py and .sh files
            py_name = f"bad_{secrets[0]}.py"
            (repo / py_name).write_text("def broken(:\n", encoding="utf-8")
            (repo / "bad.sh").write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
            _git(repo, "add", py_name, "bad.sh")
            _git(repo, "commit", "-q", "-m", "bad")
            head_sha = _git(repo, "rev-parse", "HEAD")

            real_run_proc = vm_adapter._run_proc_capped

            def _inject_bash_stderr(cmd, *args, **kwargs):
                if cmd and cmd[0] == "/bin/bash":
                    return 2, b"", f"syntax error near {secrets[1]} {secrets[2]} {secrets[3]}\n".encode("utf-8"), None
                return real_run_proc(cmd, *args, **kwargs)

            with mock.patch.object(vm_adapter, "_run_proc_capped", side_effect=_inject_bash_stderr):
                res = vm_adapter.precheck_vm_patch(
                    repo,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    owned_files=[py_name, "bad.sh"],
                )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "static_check_failed")
            self.assertEqual(len(res.details), 2)
            joined = "\n".join(res.details)
            self._assert_scrubbed(joined, secrets)


if __name__ == "__main__":
    unittest.main()
