"""W13-2: verify_suggest_toml extraction and git-probe process-group hardening."""
from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workro import plan_check, verify_suggest, verify_suggest_toml

REPO_ROOT = Path(os.path.realpath(__file__)).resolve().parent.parent
_VERIFY_SUGGEST_BASELINE_LOC = 2012
_MIN_LOC_REDUCTION = 200

_MOVED_TOML_SYMBOLS = (
    "_TOML_BARE_KEY_RE",
    "_TOML_ESCAPES",
    "_ensure_toml_table",
    "_set_toml_path",
    "_parse_toml_subset",
)


def _stdlib_module_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if not names:
        names = {
            "__future__",
            "collections",
            "os",
            "pathlib",
            "re",
            "typing",
        }
    return names


class VerifySuggestTomlModuleTests(unittest.TestCase):
    def test_verify_suggest_toml_is_stdlib_only_and_importable(self) -> None:
        stdlib_names = _stdlib_module_names()
        src = (REPO_ROOT / "src" / "workro" / "verify_suggest_toml.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    self.assertIn(top, stdlib_names, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                self.assertIn(top, stdlib_names, node.module)

        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
        proc = subprocess.run(
            [sys.executable, "-c", "import workro.verify_suggest_toml as m; print(m.__name__)"],
            cwd=str(REPO_ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "workro.verify_suggest_toml")

    def test_reexport_identity_for_moved_toml_symbols(self) -> None:
        for name in _MOVED_TOML_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(verify_suggest, name), name)
                self.assertTrue(hasattr(verify_suggest_toml, name), name)
                self.assertIs(getattr(verify_suggest, name), getattr(verify_suggest_toml, name), name)
                self.assertIs(getattr(plan_check, name), getattr(verify_suggest, name), name)

    def test_verify_suggest_line_count_reduced_after_toml_split(self) -> None:
        loc = len((REPO_ROOT / "src" / "workro" / "verify_suggest.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(loc, _VERIFY_SUGGEST_BASELINE_LOC - _MIN_LOC_REDUCTION)
        vs_tree = ast.parse((REPO_ROOT / "src" / "workro" / "verify_suggest.py").read_text(encoding="utf-8"))
        vs_defs = {node.name for node in vs_tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        self.assertNotIn("_parse_toml_subset", vs_defs)


class TomlParserParityTests(unittest.TestCase):
    def test_parse_toml_tables_arrays_inline_comments_and_escapes(self) -> None:
        sample = (
            "# leading comment\n"
            '[outer]\n'
            'key = "line\\n"\n'
            "nums = [1, 2,]\n"
            "[tool.pytest.ini_options]\n"
            'pythonpath = ["src"]\n'
            "[[rows]]\n"
            'name = "a"\n'
            "[[rows]]\n"
            'name = "b"\n'
            "[meta]\n"
            'inline = { nested.key = "v", flag = true }\n'
        )
        parsed_vs = verify_suggest._parse_toml(sample)
        parsed_toml = verify_suggest_toml._parse_toml_subset(sample)
        self.assertEqual(parsed_vs, parsed_toml)
        assert parsed_vs is not None
        self.assertEqual(parsed_vs["outer"]["key"], "line\n")
        self.assertEqual(parsed_vs["outer"]["nums"], ["1", "2"])
        self.assertEqual(parsed_vs["tool"]["pytest"]["ini_options"]["pythonpath"], ["src"])
        self.assertEqual(len(parsed_vs["rows"]), 2)
        self.assertEqual(parsed_vs["rows"][0]["name"], "a")
        self.assertEqual(parsed_vs["meta"]["inline"]["nested"]["key"], "v")

    def test_parse_toml_invalid_syntax_fail_closed(self) -> None:
        for bad in ("[unterminated\n", 'key = "\n', "[[bad]]\nkey = ]\n"):
            with self.subTest(doc=bad.splitlines()[0]):
                self.assertIsNone(verify_suggest._parse_toml(bad))
                self.assertIsNone(verify_suggest_toml._parse_toml_subset(bad))

    def test_parse_toml_unicode_escape(self) -> None:
        doc = 'msg = "\\u0041"\n'
        self.assertEqual(verify_suggest._parse_toml(doc), verify_suggest_toml._parse_toml_subset(doc))
        parsed = verify_suggest._parse_toml(doc)
        assert parsed is not None
        self.assertEqual(parsed["msg"], "A")


class GitProbeSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-w13-gitprobe-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name)).resolve()

    def test_git_probe_honors_monkeypatched_subprocess_run(self) -> None:
        calls: list[tuple] = []

        def fake_run(*args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args[0], 0, "tree\n", "")

        with mock.patch.object(verify_suggest.subprocess, "Popen") as popen_cls:
            with mock.patch.object(verify_suggest.subprocess, "run", side_effect=fake_run):
                result = verify_suggest._git_base_has_python_src(
                    "git", self.root, "deadbeef", "src", os.environ.copy(),
                )
        self.assertFalse(result)
        self.assertGreaterEqual(len(calls), 1)
        popen_cls.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_git_probe_timeout_reaps_process_group(self) -> None:
        proc = mock.MagicMock()
        proc.communicate.side_effect = subprocess.TimeoutExpired(["git"], 15.0)

        with mock.patch.object(verify_suggest.subprocess, "Popen", return_value=proc) as popen_cls:
            with mock.patch.object(verify_suggest.sys_io, "reap_process_group") as reap:
                out = verify_suggest._git_base_has_python_src(
                    "git", self.root, "deadbeef", "src", os.environ.copy(),
                )
        self.assertIsNone(out)
        popen_cls.assert_called_once()
        _, popen_kwargs = popen_cls.call_args
        self.assertTrue(popen_kwargs.get("start_new_session"))
        reap.assert_called_once_with(proc)

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_git_probe_str_input_with_text_encodes_for_communicate(self) -> None:
        stdout = io.BytesIO(b"ok\n")
        stderr = io.BytesIO()
        stdin = io.BytesIO()
        proc = mock.MagicMock()
        proc.stdin = stdin
        proc.stdout = stdout
        proc.stderr = stderr
        proc.returncode = 0
        proc.communicate.return_value = (b"ok\n", b"")

        with mock.patch.object(verify_suggest.subprocess, "Popen", return_value=proc) as popen_cls:
            cp = verify_suggest._run_git_probe(
                ["echo"],
                input="hello",
                text=True,
                capture_output=True,
            )
        self.assertEqual(cp.returncode, 0)
        self.assertEqual(cp.stdout, "ok\n")
        popen_cls.assert_called_once()
        proc.communicate.assert_called_once()
        comm_args, comm_kwargs = proc.communicate.call_args
        self.assertIsInstance(comm_kwargs.get("input"), bytes)
        self.assertEqual(comm_kwargs["input"], b"hello")
        self.assertTrue(stdout.closed)
        self.assertTrue(stderr.closed)
        self.assertTrue(stdin.closed)

    def _git_probe_proc_with_pipes(self, communicate_side_effect: object) -> mock.MagicMock:
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        stdin = io.BytesIO()
        proc = mock.MagicMock()
        proc.stdin = stdin
        proc.stdout = stdout
        proc.stderr = stderr
        proc.communicate.side_effect = communicate_side_effect
        return proc

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_git_probe_oserror_reaps_and_closes_pipe_fds(self) -> None:
        proc = self._git_probe_proc_with_pipes(OSError(5, "I/O error"))

        with mock.patch.object(verify_suggest.subprocess, "Popen", return_value=proc):
            with mock.patch.object(verify_suggest.sys_io, "reap_process_group") as reap:
                with self.assertRaises(OSError):
                    verify_suggest._run_git_probe(["git", "status"], capture_output=True, timeout=1.0)
        reap.assert_called_once_with(proc)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertTrue(proc.stdin.closed)

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_git_probe_keyboard_interrupt_reaps_and_closes_pipe_fds(self) -> None:
        proc = self._git_probe_proc_with_pipes(KeyboardInterrupt())

        with mock.patch.object(verify_suggest.subprocess, "Popen", return_value=proc):
            with mock.patch.object(verify_suggest.sys_io, "reap_process_group") as reap:
                with self.assertRaises(KeyboardInterrupt):
                    verify_suggest._run_git_probe(["git", "status"], capture_output=True, timeout=1.0)
        reap.assert_called_once_with(proc)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertTrue(proc.stdin.closed)

    @unittest.skipUnless(os.name == "posix", "process groups are POSIX-only")
    def test_git_probe_double_timeout_reaps_and_closes_pipe_fds(self) -> None:
        proc = self._git_probe_proc_with_pipes(
            [
                subprocess.TimeoutExpired(["git"], 15.0),
                subprocess.TimeoutExpired(["git"], 0.5),
            ]
        )

        with mock.patch.object(verify_suggest.subprocess, "Popen", return_value=proc):
            with mock.patch.object(verify_suggest.sys_io, "reap_process_group") as reap:
                with self.assertRaises(subprocess.TimeoutExpired):
                    verify_suggest._run_git_probe(["git", "status"], capture_output=True, timeout=15.0)
        reap.assert_called_once_with(proc)
        self.assertEqual(proc.communicate.call_count, 2)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)
        self.assertTrue(proc.stdin.closed)
