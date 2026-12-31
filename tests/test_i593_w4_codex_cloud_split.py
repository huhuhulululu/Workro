"""Verification tests for Item 593 Wave 4 Card W4-2 (codex_cloud split from remote_dispatch)."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tests.test_boundary import PYTHON_39_STDLIB_MODULES  # noqa: E402
from workro import codex_cloud, remote_dispatch  # noqa: E402

PRE_SPLIT_REMOTE_DISPATCH_LOC = 5725
MIN_SHRINK_LOC = 1000


class TestCodexCloudSplit(unittest.TestCase):
    def test_codex_cloud_imports_cleanly_on_py39_stdlib(self) -> None:
        src_path = SRC_DIR / "workro" / "codex_cloud.py"
        self.assertTrue(src_path.is_file(), "src/workro/codex_cloud.py must exist")
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        third_party = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top != "workro" and top not in PYTHON_39_STDLIB_MODULES:
                        third_party.append(top)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                if node.module:
                    top = node.module.split(".", 1)[0]
                    if top != "workro" and top not in PYTHON_39_STDLIB_MODULES:
                        third_party.append(top)
        self.assertEqual(third_party, [], f"Non-Python-3.9-stdlib imports found: {third_party}")

        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, workro.codex_cloud as cc; "
                    "assert 'workro.remote_dispatch' not in sys.modules; "
                    "assert callable(cc._execute_codex_cloud); "
                    "assert callable(cc._collect_codex_cloud); "
                    "assert callable(cc._verify_codex_cloud_commit_identity)"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Isolated import failed: {proc.stderr}")

    def test_remote_dispatch_shrunk_by_at_least_1000_loc(self) -> None:
        rd_lines = (SRC_DIR / "workro" / "remote_dispatch.py").read_text(encoding="utf-8").splitlines()
        cc_lines = (SRC_DIR / "workro" / "codex_cloud.py").read_text(encoding="utf-8").splitlines()
        shrunk = PRE_SPLIT_REMOTE_DISPATCH_LOC - len(rd_lines)
        self.assertGreaterEqual(
            shrunk,
            MIN_SHRINK_LOC,
            f"Expected remote_dispatch.py to shrink by >= {MIN_SHRINK_LOC} LOC (got {len(rd_lines)} LOC, delta={-shrunk})",
        )
        self.assertGreaterEqual(len(cc_lines), MIN_SHRINK_LOC)

    def test_key_symbols_resolve_from_both_modules(self) -> None:
        callable_symbols = (
            "_execute_codex_cloud",
            "_collect_codex_cloud",
            "_verify_codex_cloud_commit_identity",
            "_resolve_codex_cloud_expected_identity",
            "_verify_codex_cloud_worktree_origin",
            "_codex_cloud_bare_model",
            "_codex_cloud_dispatch_id",
            "_codex_cloud_implement_instructions",
            "_codex_cloud_review_instructions",
            "_codex_cloud_settled_outcome",
            "_extract_codex_cloud_review_verdict",
            "_extract_codex_grpc_error",
            "_first_valid_grpc_code",
            "_neutral_git_identity_instructions",
            "_agy_native_cloud_implement_instructions",
            "_normalize_local_git_url",
            "_parse_github_repo_from_url",
            "_uses_codex_cloud",
            "resolve_codex_cloud_home",
            "build_codex_cloud_argv",
            "build_codex_cloud_env",
            "parse_codex_cloud_jsonl",
            "CodexCloudJsonlResult",
        )
        for name in callable_symbols:
            with self.subTest(symbol=name):
                cc_obj = getattr(codex_cloud, name)
                rd_obj = getattr(remote_dispatch, name)
                self.assertIs(rd_obj, cc_obj)
                self.assertEqual(cc_obj.__module__, "workro.codex_cloud")

        constant_symbols = (
            "CODEX_CLOUD_PLACEMENT",
            "CODEX_CLOUD_SUBMIT_POINT",
            "CODEX_CLOUD_DEFAULT_IDENTITY_NAME",
            "CODEX_CLOUD_DEFAULT_IDENTITY_EMAIL",
            "_CODEX_CLOUD_BINDING_PREFIX",
            "_CODEX_GRPC_MIN_ERROR_CODE",
            "_CODEX_GRPC_MAX_ERROR_CODE",
            "_CODEX_GRPC_CODE_RE",
            "_CODEX_GENERIC_CODE_RE",
            "_CODEX_BENIGN_CODE_PREFIX_RE",
            "_CODEX_GRPC_EXPLICIT_LINE_RE",
            "_CODEX_GRPC_CONTEXT_RE",
            "_CODEX_GRPC_PERM_RE",
            "_CODEX_GITHUB_HTTPS_RE",
            "_CODEX_GITHUB_SSH_RE",
            "_CODEX_FENCED_BLOCK_RE",
            "_CO_AUTHORED_BY_LINE_RE",
        )
        for name in constant_symbols:
            with self.subTest(constant=name):
                self.assertEqual(getattr(remote_dispatch, name), getattr(codex_cloud, name))

        self.assertFalse(hasattr(remote_dispatch, "CODEX_CLOUD_LANE"))
        self.assertFalse(hasattr(codex_cloud, "CODEX_CLOUD_LANE"))

    def test_monkeypatch_compatibility_across_both_modules(self) -> None:
        with patch.object(remote_dispatch, "_codex_cloud_bare_model", return_value=("patched-rd", None)):
            argv = remote_dispatch.build_codex_cloud_argv("codex", "hello", model="gpt-5")
            self.assertIn("patched-rd", argv)
        with patch.object(codex_cloud, "_codex_cloud_bare_model", return_value=("patched-cc", None)):
            argv = codex_cloud.build_codex_cloud_argv("codex", "hello", model="gpt-5")
            self.assertIn("patched-cc", argv)


if __name__ == "__main__":
    unittest.main()
