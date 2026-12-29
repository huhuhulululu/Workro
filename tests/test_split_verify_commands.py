"""Split-time refusal of verify commands the drive would reject at preflight."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.cli_harness import write_synthetic_repo_policy
from tests.test_s9_intake_split import _DECISION, _FIXTURE_FILES, _git_env, _task
from workro import accept_scope, cli, intake_split, plan_check

_ACCEPTED_PLAIN = (
    'PYTHONPATH=src python3 -B -m unittest tests.test_alpha',
    'python3 -c "print(1)"',
    "FOO=bar python3 -m unittest tests.test_alpha",
    "python3 --version",
)

_MISSING_VERIFY_PROG = "workro_no_such_binary_xyz"


class SplitVerifyCommandsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-split-verify-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.out = self.root / "out"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()

    def _minimal_plan(self, verify: list[str], task_id: str = "task-neutral") -> dict:
        return {
            "tasks": [
                {
                    "id": task_id,
                    "title": "中性任务标题",
                    "task_prompt": "只改允许列表中的文件。",
                    "allowed_files": ["src/module_neutral.py"],
                    "verify": list(verify),
                    "risk": "small",
                    "depends_on": [],
                }
            ]
        }

    def test_refuses_shell_verify_with_task_and_position(self) -> None:
        cases = (
            ("pipe", ["echo neutral | wc -l"]),
            ("redirect", ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha > /tmp/out"]),
            ("variable", ["echo $((1 + 1))"]),
            ("chain", ["python3 -m unittest tests.test_alpha && echo done"]),
        )
        for label, verify in cases:
            with self.subTest(kind=label):
                with self.assertRaises(ValueError) as ctx:
                    plan_check.emit_task_specs(self._minimal_plan(["python3 --version", *verify]), self.out)
                msg = str(ctx.exception)
                self.assertIn("task-neutral", msg)
                self.assertIn("position 2", msg)
                self.assertIn("plain command", msg)
                self.assertFalse(self.out.exists())

    def test_accepts_plain_verify_like_drive(self) -> None:
        for cmd in _ACCEPTED_PLAIN:
            with self.subTest(cmd=cmd):
                out = self.root / f"out-{hash(cmd)}"
                paths = plan_check.emit_task_specs(self._minimal_plan([cmd]), out)
                self.assertEqual(len(paths), 1)
                spec = json.loads(paths[0].read_text(encoding="utf-8"))
                self.assertEqual(spec["verify"], [cmd])

    def test_auto_verify_emits_empty_list_when_no_commands_apply(self) -> None:
        paths = plan_check.emit_task_specs(
            self._minimal_plan([]), self.out, auto_verify=True, checkout=self.checkout,
        )
        self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["verify"], [])

    def test_vm_accept_type_adds_no_check_to_the_split(self) -> None:
        for label, verify in (("many", ["true"] * 17), ("shell form", ["echo a | wc -l"])):
            with self.subTest(kind=label):
                plan = self._minimal_plan(verify)
                plan["tasks"][0]["type"] = "vm_accept"
                paths = plan_check.emit_task_specs(plan, self.root / f"vm-{len(verify)}")
                self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["verify"], verify)

    def test_emit_matches_drive_parser_table(self) -> None:
        rows = (
            ("PYTHONPATH=src python3 -B -m unittest tests.test_alpha", True),
            ('python3 -c "print(1)"', True),
            ("true", True),
            ("echo a | echo b", False),
            ("python3 -m unittest; echo chained", False),
            ("python3 -m unittest > /tmp/x", False),
            ("python3 -m unittest $TARGET", True),
            ("python3 -m unittest $(cat targets)", False),
            ('python3 -c "print(1)', False),
            ("FOO=bar", False),
        )
        for cmd, accepted in rows:
            with self.subTest(cmd=cmd, accepted=accepted):
                _, reason, _ = accept_scope._extract_trusted_verify_commands(
                    {"verify_commands": [cmd]}, expected_repo=None,
                )
                if accepted:
                    self.assertIsNone(reason)
                    plan_check.emit_task_specs(self._minimal_plan([cmd]), self.root / "tbl")
                else:
                    self.assertEqual(reason, "invalid_verify_command")
                    with self.assertRaises(ValueError):
                        plan_check.emit_task_specs(self._minimal_plan([cmd]), self.root / "tbl-bad")

    def test_split_refuses_bad_verify_via_reply_file_without_writing_tasks(self) -> None:
        home = self.root / "home"
        home.mkdir()
        env = _git_env(str(home))
        repo = self.root / "repo"
        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=",
                 *args],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

        git("init", "-q", str(repo))
        for rel, content in _FIXTURE_FILES.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", str(repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(repo), "commit", "-q", "-m", "fixture")
        base = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        goal = self.root / "goal.md"
        goal.write_text("# Goal\n\nOne change.\n", encoding="utf-8")
        out = self.root / "split-out"
        config_dir = self.root / "config"
        config_dir.mkdir()
        write_synthetic_repo_policy(
            config_dir,
            "example/repo",
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={str(repo): {"local_only": True, "repo_class": "normal"}},
        )
        plan = {
            "tasks": [
                {
                    **_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
                    "verify": ["echo a | wc -l"],
                }
            ]
        }
        reply = self.root / "reply.json"
        reply.write_text(json.dumps(plan), encoding="utf-8")
        with mock.patch.dict(os.environ, {
            "WORKRO_CONFIG_DIR": str(config_dir),
            "WORKRO_STATE_DIR": str(self.root / "state"),
        }):
            stdout, stderr = io.StringIO(), io.StringIO()
            argv = [
                "split",
                str(goal),
                "--repo",
                str(repo),
                "--base-sha",
                base,
                "--out",
                str(out),
                "--repo-id",
                "example/repo",
                "--reply-file",
                str(reply),
            ]

            def route_fn(node):
                return dict(_DECISION)

            with mock.patch.object(cli, "load_config"), \
                    mock.patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                    mock.patch.object(cli.readings, "snapshot", return_value={}), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(argv, split_route_fn=route_fn)
        self.assertNotEqual(code, 0)
        self.assertIn("position 1", stderr.getvalue())
        self.assertIn("plain command", stderr.getvalue())
        self.assertFalse(out.exists())

    def _minimal_task(self, task_id: str, verify: list[str]) -> dict:
        return {
            "id": task_id,
            "title": "中性任务标题",
            "task_prompt": "只改允许列表中的文件。",
            "allowed_files": ["src/module_neutral.py"],
            "verify": list(verify),
            "risk": "small",
            "depends_on": [],
            "est_lines": 40,
        }

    def _three_task_plan(self, last_verify: list[str]) -> dict:
        return {
            "tasks": [
                self._minimal_task("task-first", ["python3 --version"]),
                self._minimal_task("task-second", ["python3 --version"]),
                self._minimal_task("task-last", last_verify),
            ]
        }

    def test_refuses_missing_verify_program_on_path_at_emit(self) -> None:
        plan = self._three_task_plan(["python3 --version", _MISSING_VERIFY_PROG])
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                plan_check.emit_task_specs(plan, self.out)
        msg = str(ctx.exception)
        self.assertIn("task-last", msg)
        self.assertIn("position 2", msg)
        self.assertIn(_MISSING_VERIFY_PROG, msg)
        self.assertIn("not on PATH", msg)
        self.assertEqual(getattr(ctx.exception, "code", None), f"verify_program_missing:{_MISSING_VERIFY_PROG}")
        self.assertFalse(self.out.exists())

    def test_missing_program_skipped_for_path_assignment_and_vm_accept(self) -> None:
        cases = (
            ("slash path", f"bin/{_MISSING_VERIFY_PROG}"),
            ("path assignment", f"PATH=/usr/bin {_MISSING_VERIFY_PROG}"),
        )
        for label, cmd in cases:
            with self.subTest(kind=label):
                with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
                    paths = plan_check.emit_task_specs(self._minimal_plan([cmd]), self.root / label)
                self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["verify"], [cmd])
        plan = self._minimal_plan([_MISSING_VERIFY_PROG])
        plan["tasks"][0]["type"] = "vm_accept"
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            paths = plan_check.emit_task_specs(plan, self.root / "vm")
        self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["verify"], [_MISSING_VERIFY_PROG])

    def test_other_env_assignment_does_not_hide_missing_program(self) -> None:
        cmd = f"FOO=bar {_MISSING_VERIFY_PROG}"
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                plan_check.emit_task_specs(self._minimal_plan([cmd]), self.out)
        self.assertIn(_MISSING_VERIFY_PROG, str(ctx.exception))
        self.assertEqual(getattr(ctx.exception, "code", None), f"verify_program_missing:{_MISSING_VERIFY_PROG}")

    def test_split_refuses_missing_verify_program_via_reply_file(self) -> None:
        home = self.root / "home-missing-prog"
        home.mkdir()
        env = _git_env(str(home))
        repo = self.root / "repo-missing-prog"

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=",
                 *args],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )

        git("init", "-q", str(repo))
        for rel, content in _FIXTURE_FILES.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", str(repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(repo), "commit", "-q", "-m", "fixture")
        base = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        goal = self.root / "goal-missing-prog.md"
        goal.write_text("# Goal\n\nOne change.\n", encoding="utf-8")
        out = self.root / "split-out-missing-prog"
        config_dir = self.root / "config-missing-prog"
        config_dir.mkdir()
        write_synthetic_repo_policy(
            config_dir,
            "example/repo",
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={str(repo): {"local_only": True, "repo_class": "normal"}},
        )
        plan = {"tasks": [self._minimal_task("task-neutral", [_MISSING_VERIFY_PROG])]}
        reply = self.root / "reply-missing-prog.json"
        reply.write_text(json.dumps(plan), encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "WORKRO_CONFIG_DIR": str(config_dir),
                                          "WORKRO_STATE_DIR": str(self.root / "state-missing-prog")}):
            stdout, stderr = io.StringIO(), io.StringIO()
            argv = [
                "split",
                str(goal),
                "--repo",
                str(repo),
                "--base-sha",
                base,
                "--out",
                str(out),
                "--repo-id",
                "example/repo",
                "--reply-file",
                str(reply),
            ]

            def route_fn(node):
                return dict(_DECISION)

            with mock.patch.object(cli, "load_config"), \
                    mock.patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                    mock.patch.object(cli.readings, "snapshot", return_value={}), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(argv, split_route_fn=route_fn)
        self.assertNotEqual(code, 0)
        payload = json.loads(stdout.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["kind"], f"verify_program_missing:{_MISSING_VERIFY_PROG}")
        self.assertIn(_MISSING_VERIFY_PROG, stderr.getvalue())
        self.assertFalse(out.exists())

    def test_realistic_tmp_redirect_plan_refused_at_split_check(self) -> None:
        verify = [
            "RUN_LOG=$(mktemp) && PYTHONPATH=src python3 -B -m unittest tests.test_suite "
            "> \"$RUN_LOG\" 2>&1 && grep -q OK \"$RUN_LOG\"",
        ]
        plan = self._minimal_plan(verify, task_id="impl-neutral")
        with self.assertRaises(ValueError) as ctx:
            plan_check.emit_task_specs(plan, self.out)
        msg = str(ctx.exception)
        self.assertIn("impl-neutral", msg)
        self.assertIn("position 1", msg)
        self.assertIn("plain command", msg)
        self.assertIn("shell metacharacters", msg)
        self.assertFalse(self.out.exists())

    def test_gate_a_pythonpath_src_required_for_src_layout_unittest_and_pytest(self) -> None:
        (self.checkout / "src").mkdir()
        (self.checkout / "tests").mkdir()
        (self.checkout / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.checkout / "tests" / "test_alpha.py").write_text("import unittest\n", encoding="utf-8")

        for label, cmd in (
            ("unittest_missing_pp", "python3 -B -m unittest tests.test_alpha"),
            ("unittest_flags_missing_pp", "python3 -I -u -W ignore -m unittest tests.test_alpha"),
            ("pytest_missing_pp", "python3 -m pytest tests/test_alpha.py"),
            ("wrong_pp", "PYTHONPATH=lib python3 -B -m unittest tests.test_alpha"),
        ):
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as ctx:
                    plan_check.validate_verify_commands_for_checkout(
                        "task-pp", [cmd], checkout=self.checkout,
                    )
                self.assertEqual(getattr(ctx.exception, "code", None), "verify_missing_pythonpath_src")
                self.assertIn("task-pp", str(ctx.exception))
                self.assertIn("position 1", str(ctx.exception))

        for label, cmd in (
            ("src_plain", "PYTHONPATH=src python3 -B -m unittest tests.test_alpha"),
            ("dot_src", "PYTHONPATH=./src python3 -I -W ignore -m unittest tests.test_alpha"),
            ("multi_src", "PYTHONPATH=tools:./src python3 -m pytest tests/test_alpha.py"),
            ("inline_c", "python3 -c 'print(1)'"),
        ):
            with self.subTest(accepted=label):
                plan_check.validate_verify_commands_for_checkout(
                    "task-pp", [cmd], checkout=self.checkout,
                )

        # Without src/ directory, PYTHONPATH=src is not required.
        non_src = self.root / "non-src"
        (non_src / "tests").mkdir(parents=True)
        (non_src / "tests" / "test_alpha.py").write_text("import unittest\n", encoding="utf-8")
        plan_check.validate_verify_commands_for_checkout(
            "task-non-src", ["python3 -B -m unittest tests.test_alpha"], checkout=non_src,
        )

    def test_gate_a_missing_verify_targets_and_allowed_or_predecessor_coverage(self) -> None:
        (self.checkout / "src" / "pkg").mkdir(parents=True)
        (self.checkout / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (self.checkout / "tests").mkdir()
        (self.checkout / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.checkout / "tests" / "test_existing.py").write_text("import unittest\n", encoding="utf-8")
        (self.checkout / "scripts").mkdir()
        (self.checkout / "scripts" / "check.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        outside = self.root / "outside.py"
        outside.write_text("x = 1\n", encoding="utf-8")
        (self.checkout / "tests" / "test_symlink.py").symlink_to(outside)

        refused_cases = (
            ("unittest_missing_mod", "PYTHONPATH=src python3 -B -m unittest tests.test_missing", "tests.test_missing"),
            ("unittest_missing_class", "PYTHONPATH=src python3 -B -m unittest -v -k pat tests.test_missing.Case", "tests.test_missing.Case"),
            ("unittest_symlink_escape", "PYTHONPATH=src python3 -B -m unittest tests.test_symlink", "tests.test_symlink"),
            ("pytest_missing", "PYTHONPATH=src python3 -m pytest -q -k foo tests/test_missing.py::test_a", "tests/test_missing.py::test_a"),
            ("python_script_missing", "python3 -B scripts/missing.py", "scripts/missing.py"),
            ("bash_script_missing", "bash -euo pipefail scripts/missing.sh", "scripts/missing.sh"),
        )
        for label, cmd, missing in refused_cases:
            with self.subTest(refused=label):
                with self.assertRaises(ValueError) as ctx:
                    plan_check.validate_verify_commands_for_checkout(
                        "task-tgt", ["python3 --version", cmd], checkout=self.checkout,
                    )
                self.assertEqual(getattr(ctx.exception, "code", None), "verify_target_missing")
                self.assertIn("task-tgt", str(ctx.exception))
                self.assertIn("position 2", str(ctx.exception))
                self.assertIn(missing, str(ctx.exception))

        # Accepted targets: existing file, class/method on existing file, discover, allowed_files, predecessor_allowed_files, bash -c.
        accepted_cmds = [
            "PYTHONPATH=src python3 -B -m unittest -v -f -k foo tests.test_existing.Case.test_bar",
            "PYTHONPATH=src python3 -B -m unittest discover -s tests -p 'test_*.py'",
            "PYTHONPATH=src python3 -B -m unittest tests.test_new_owned.Case",
            "PYTHONPATH=src python3 -B -m unittest tests.test_pred_owned",
            "PYTHONPATH=src python3 -m pytest -n auto --dist loadfile --junitxml=/tmp/j.xml tests/test_existing.py::Case::test_a tests/test_new_owned.py",
            "python3 scripts/new_tool.py",
            "bash -eu scripts/check.sh",
            "sh -c 'true'",
        ]
        plan_check.validate_verify_commands_for_checkout(
            "task-tgt",
            accepted_cmds,
            checkout=self.checkout,
            allowed_files=["tests/test_new_owned.py", "scripts/new_tool.py"],
            predecessor_allowed_files=["tests/test_pred_owned.py"],
        )

        # check_missing_targets=False skips target existence while still enforcing PYTHONPATH=src.
        plan_check.validate_verify_commands_for_checkout(
            "task-up",
            ["PYTHONPATH=src python3 -B -m unittest tests.test_from_upstream"],
            checkout=self.checkout,
            check_missing_targets=False,
        )
        with self.assertRaises(ValueError) as ctx:
            plan_check.validate_verify_commands_for_checkout(
                "task-up",
                ["python3 -B -m unittest tests.test_from_upstream"],
                checkout=self.checkout,
                check_missing_targets=False,
            )
        self.assertEqual(getattr(ctx.exception, "code", None), "verify_missing_pythonpath_src")

    def test_gate_a_unittest_class_or_method_inside_package_init(self) -> None:
        (self.checkout / "src").mkdir()
        (self.checkout / "tests" / "pkg").mkdir(parents=True)
        (self.checkout / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (self.checkout / "tests" / "pkg" / "__init__.py").write_text(
            "import unittest\n\n\nclass Case(unittest.TestCase):\n    def test_a(self):\n        pass\n",
            encoding="utf-8",
        )
        (self.checkout / "src" / "lib").mkdir()
        (self.checkout / "src" / "lib" / "__init__.py").write_text("class SrcCase:\n    pass\n", encoding="utf-8")

        def check(cmd: str, **kw) -> None:
            plan_check.validate_verify_commands_for_checkout("task-init", [cmd], checkout=self.checkout, **kw)

        for target in ("tests.pkg", "tests.pkg.Case", "tests.pkg.Case.test_a", "lib.SrcCase"):
            with self.subTest(accepted=target):
                check(f"PYTHONPATH=src python3 -B -m unittest {target}")
        # A package __init__.py owned by the task (or a predecessor) but not yet written.
        check("PYTHONPATH=src python3 -m unittest tests.newpkg.Case.test_a", allowed_files=["tests/newpkg/__init__.py"])
        check("PYTHONPATH=src python3 -m unittest tests.newpkg.Case", predecessor_allowed_files=["tests/newpkg/__init__.py"])
        # An existing __init__.py the task owns may gain the name.
        check("PYTHONPATH=src python3 -m unittest tests.pkg.Later", allowed_files=["tests/pkg/__init__.py"])
        # An existing package does not hide a missing module or an unbound name.
        for target in ("tests.test_missing", "tests.pkg.Absent", "tests.pkg.Absent.test_a", "tests.nopkg.Case"):
            with self.subTest(refused=target):
                with self.assertRaises(ValueError) as ctx:
                    check(f"PYTHONPATH=src python3 -B -m unittest {target}")
                self.assertEqual(getattr(ctx.exception, "code", None), "verify_target_missing")
                self.assertIn(repr(target), str(ctx.exception))

    def test_emit_strict_verify_and_preflight_checkout_opt_in_without_size_cap(self) -> None:
        (self.checkout / "src" / "pkg").mkdir(parents=True)
        (self.checkout / "tests").mkdir()
        (self.checkout / "tests" / "__init__.py").write_text("", encoding="utf-8")

        # Default strict_verify=False keeps legacy emit behavior unchanged.
        legacy_plan = self._minimal_plan(["python3 -B -m unittest tests.test_missing"])
        paths = plan_check.emit_task_specs(legacy_plan, self.root / "out-legacy", checkout=self.checkout)
        self.assertEqual(len(paths), 1)

        # strict_verify=True enforces Gate A and computes transitive predecessor_allowed_files.
        with self.assertRaises(ValueError) as ctx:
            plan_check.emit_task_specs(
                legacy_plan, self.root / "out-strict-bad", checkout=self.checkout, strict_verify=True,
            )
        self.assertEqual(getattr(ctx.exception, "code", None), "verify_missing_pythonpath_src")
        self.assertFalse((self.root / "out-strict-bad").exists())

        chained_plan = {
            "tasks": [
                {
                    "id": "t1",
                    "title": "First task",
                    "task_prompt": "Create helper and test.",
                    "allowed_files": ["src/pkg/a.py", "src/pkg/b.py", "src/pkg/c.py", "src/pkg/d.py", "src/pkg/e.py", "tests/test_t1.py"],
                    "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_t1"],
                    "risk": "high",
                    "est_lines": 650,
                    "depends_on": [],
                },
                {
                    "id": "t2",
                    "title": "Second task",
                    "task_prompt": "Build on t1.",
                    "allowed_files": ["src/pkg/f.py"],
                    "reads": ["src/pkg/a.py"],
                    "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_t1"],
                    "risk": "normal",
                    "depends_on": [{"id": "t1", "evidence": {"kind": "file", "ref": "src/pkg/a.py"}}],
                },
                {
                    "id": "t3",
                    "title": "Third task",
                    "task_prompt": "Transitively use t1 test.",
                    "allowed_files": ["src/pkg/g.py"],
                    "reads": ["src/pkg/f.py"],
                    "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_t1"],
                    "risk": "normal",
                    "depends_on": [{"id": "t2", "evidence": {"kind": "file", "ref": "src/pkg/f.py"}}],
                },
            ]
        }
        strict_paths = plan_check.emit_task_specs(
            chained_plan, self.root / "out-strict-ok", checkout=self.checkout, strict_verify=True,
        )
        self.assertEqual(len(strict_paths), 3)

        # preflight_checkout enforces Gate A when verify is passed and stays backwards-compatible when verify=None.
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {"org/repo": str(self.checkout)},
                "repo_selectors": {"org/repo": "id:proj_1"},
                "repo_push_urls": {"org/repo": "file:///tmp/synthetic.git"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            }),
            encoding="utf-8",
        )
        repo_list_json = json.dumps({"ok": True, "result": {"repos": [{"id": "proj_1", "path": str(self.checkout)}]}})
        failures: list[str] = []

        def fake_run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            return repo_list_json if "repo" in cmd else ""

        def fake_fail(msg, *_args, **_kwargs):
            failures.append(msg)
            raise SystemExit(1)

        with mock.patch.object(plan_check, "preflight_checkout", wraps=plan_check.preflight_checkout), \
                mock.patch("workro.route.preflight_lanes_config", return_value=None):
            # Default verify=None succeeds.
            plan_check.preflight_checkout(str(cfg_dir), "org/repo", {}, run_ok=fake_run_ok, fail=fake_fail)
            # Passing bad verify triggers fail("preflight: ...").
            with self.assertRaises(SystemExit):
                plan_check.preflight_checkout(
                    str(cfg_dir), "org/repo", {},
                    owned_files=["src/pkg/a.py"],
                    verify=["python3 -B -m unittest tests.test_missing"],
                    run_ok=fake_run_ok, fail=fake_fail,
                )
        self.assertEqual(len(failures), 1)
        self.assertIn("preflight:", failures[0])
        self.assertIn("PYTHONPATH=src", failures[0])


if __name__ == "__main__":
    unittest.main()
