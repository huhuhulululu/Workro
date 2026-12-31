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
from tests._helpers_intake_split import _DECISION, _FIXTURE_FILES, _git_env, _task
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



class VerifyPythonpathSrcTests(unittest.TestCase):
    """Start-time refusal of unittest/pytest verify commands without PYTHONPATH=src."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-verify-src-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.env = _git_env(str(self.root))
        self.env.update({"GIT_AUTHOR_EMAIL": "fixture.invalid", "GIT_COMMITTER_EMAIL": "fixture.invalid"})
        self.repo = self.root / "repo"
        (self.repo / "src" / "pkg").mkdir(parents=True)
        (self.repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        self._git("init", "-q")
        self.with_src = self._commit("with src")
        self._git("rm", "-q", "-r", "src")
        (self.repo / "note.txt").write_text("neutral\n", encoding="utf-8")
        self.without_src = self._commit("without src")

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def _commit(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def _check(self, commands: list[str], base: str | None = None, git_cmd: str = "git"):
        pinned = (self.root / "accept-policy.json", "0" * 64, commands)
        result = plan_check.check_verify_commands(pinned, git_cmd, str(self.repo), base or self.with_src, self.env)
        self.assertIs(result, pinned)

    def _assert_refused(self, commands: list[str], position: int, base: str | None = None) -> None:
        with self.assertRaises(ValueError) as ctx:
            self._check(commands, base)
        self.assertEqual(getattr(ctx.exception, "code", None), "verify_missing_pythonpath_src")
        self.assertIn("verify_missing_pythonpath_src", str(ctx.exception))
        self.assertIn(f"position {position}", str(ctx.exception))

    def test_refuses_commands_without_src_entry(self) -> None:
        for cmd in (
            "python3 -B -m unittest tests.test_alpha",
            "python -m unittest",
            "FOO=bar python3 -u -B -m unittest tests.test_alpha",
            "'PYTHONPATH=src ' python3 -B -m unittest tests.test_alpha",
            "PYTHONPATH=lib python3 -B -m unittest tests.test_alpha",
            "PYTHONPATH=lib:tests python3 -m unittest tests.test_alpha",
            "PYTHONPATH=src PYTHONPATH=lib python3 -m unittest tests.test_alpha",
            "python3 -m pytest tests/test_alpha.py",
            "'PYTHONPATH=src ' python3 -m pytest -q",
            "PYTHONPATH=lib python3 -m pytest -q",
            "/usr/bin/python3.12 -B -m unittest tests.test_alpha",
            "'PYTHONPATH=src ' /usr/bin/python3.12 -m pytest",
            "PYTHONPATH=lib ./venv/bin/python3.9 -m unittest tests.test_alpha",
        ):
            with self.subTest(cmd=cmd):
                self._assert_refused([cmd], 1)

    def test_names_one_based_position_of_first_refused_command(self) -> None:
        self._assert_refused(["PYTHONPATH=src python3 -m unittest tests.test_alpha", "python3 --version",
                              "python3 -m unittest tests.test_alpha", "python3 -m pytest"], 3)

    def test_accepts_commands_that_follow_the_rule(self) -> None:
        self._check([
            "PYTHONPATH=src python3 -B -m unittest tests.test_alpha",
            "PYTHONPATH=./src python3 -m unittest tests.test_alpha",
            "PYTHONPATH=src/ python3 -m pytest -q",
            "PYTHONPATH=lib:src python3 -u -m unittest tests.test_alpha",
            "FOO=bar PYTHONPATH=tests:./src:lib /usr/bin/python3.12 -B -u -m pytest tests",
        ])

    def test_passes_commands_outside_the_shape_unread(self) -> None:
        self._check([
            "bash -c 'python3 -m unittest tests.test_alpha'",
            "bash scripts/run_tests.sh",
            "nice -n 15 python3 -m unittest tests.test_alpha",
            "env python3 -m unittest tests.test_alpha",
            "pypy3 -m unittest tests.test_alpha",
            "python2 -m unittest tests.test_alpha",
            "python3.12t -m unittest tests.test_alpha",
            "python3 -W error -m unittest tests.test_alpha",
            "python3 -Bu -m unittest tests.test_alpha",
            "python3 -I -m pytest",
            "python3 -m unittest.mock",
            "python3 -m coverage run -m unittest",
            "python3 tests/test_alpha.py",
            "python3 -c 'import unittest'",
            "python3 -m",
            "python3",
            "python3 -m unittest 'tests.test_alpha",
            "",
        ])

    def test_base_commit_without_src_accepts_everything(self) -> None:
        self._check(["python3 -B -m unittest tests.test_alpha", "python3 -m pytest"], self.without_src)

    def test_src_only_in_working_tree_does_not_count(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "module_neutral.py").write_text("", encoding="utf-8")
        self._check(["python3 -B -m unittest tests.test_alpha"], self.without_src)

    def test_src_only_in_base_commit_counts(self) -> None:
        self.assertFalse((self.repo / "src").exists())
        self._assert_refused(["python3 -B -m unittest tests.test_alpha"], 1, self.with_src)

    def test_src_that_is_a_file_in_base_commit_does_not_count(self) -> None:
        (self.repo / "src").write_text("not a folder\n", encoding="utf-8")
        self._check(["python3 -B -m unittest tests.test_alpha"], self._commit("src file"))

    def test_passes_when_git_cannot_answer(self) -> None:
        cmd = ["python3 -B -m unittest tests.test_alpha"]
        self._check(cmd, "0" * 40)
        self._check(cmd, git_cmd=str(self.root / "no-such-git"))
        self._check(cmd, git_cmd="false")


if __name__ == "__main__":
    unittest.main()
