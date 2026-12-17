"""Tests for bin/workro-run --verify auto resolution and discover-form preflight refusal."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"

from tests._helpers_cli_run import git_identity_env, write_exec as _write_exec  # noqa: E402
from tests.test_workro_run import (  # noqa: E402
    FAKE_GH_TEMPLATE,
    FAKE_ORCA_TEMPLATE,
    FAKE_WORKRO_TEMPLATE,
    PROJ_ID,
    REPO_KEY,
    TIP_SHA,
    _isolated_checkout,
)
from workro import accept, orca_probe, plan_check  # noqa: E402


class WorkroRunAutoVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        raw_tmp = tempfile.mkdtemp(prefix="workro-s9-av-")
        self.tmp = Path(os.path.realpath(raw_tmp))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.home_dir = self.tmp / "home"
        self.home_dir.mkdir()
        self.repo_dir = self.tmp / "repo"
        self.repo_dir.mkdir()
        self.base_sha = self._init_synthetic_repo(self.repo_dir)
        self.writer_wt = self.tmp / "wt-writer"
        self.writer_wt.mkdir()
        self.review_wt = self.tmp / "wt-review"
        self.review_wt.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.driver = _isolated_checkout(self.tmp)
        self.stub_bin = self.tmp / "bin"
        self.poll_dir = self.tmp / "polls"
        self.poll_dir.mkdir()
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Update src/example/core.py cleanly.\n", encoding="utf-8")
        self.orca_log = self.tmp / "orca.log"
        self.workro_log = self.tmp / "workro.log"
        self.gh_log = self.tmp / "gh.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.workro_state = self.tmp / "workro-state.json"
        self.gh_state = self.tmp / "gh-state.json"

        self._push_remote_main()
        self._write_local_exec()
        self._write_stubs()

    def _git_env(self) -> dict[str, str]:
        return {**git_identity_env(self.home_dir, isolate_config=True), "HOME": str(self.home_dir)}

    def _init_synthetic_repo(self, repo_dir: Path) -> str:
        (repo_dir / "AGENTS.md").write_text("# Synthetic Rules\nFollow task scope.\n", encoding="utf-8")
        (repo_dir / "docs").mkdir(parents=True, exist_ok=True)
        (repo_dir / "docs" / "readme.md").write_text("# Docs\n", encoding="utf-8")
        (repo_dir / "src" / "example").mkdir(parents=True, exist_ok=True)
        (repo_dir / "src" / "example" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "src" / "example" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo_dir / "src" / "example" / "untested.py").write_text("OTHER = 2\n", encoding="utf-8")
        (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
        (repo_dir / "tests" / "test_core.py").write_text(
            "import example.core\n",
            encoding="utf-8",
        )
        (repo_dir / "tests" / "test_alpha.py").write_text(
            "from example import core\n",
            encoding="utf-8",
        )
        (repo_dir / "tests" / "test_discover.py").write_text(
            "VALUE = 1\n",
            encoding="utf-8",
        )
        env = self._git_env()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
        subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init synthetic repo"], cwd=repo_dir, env=env, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()

    def _push_remote_main(self) -> None:
        bare = self.tmp / "remote.git"
        env = self._git_env()
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "push", "-q", bare.as_uri(), "HEAD:refs/heads/main"], env=env, check=True)
        subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env, check=True)

    def _write_local_exec(self, *, repo_path: Path | None = None) -> None:
        doc = {
            "repos": {REPO_KEY: str(repo_path or self.repo_dir)},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "agents": {"agy": "antigravity", "cursor": "cursor"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "repo_push_urls": {REPO_KEY: (self.tmp / "remote.git").as_uri()},
        }
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

    def _write_stubs(self, *, orca_repo_path: Path | None = None) -> None:
        orca_cfg = {
            "proj_id": PROJ_ID,
            "orca_repo_path": str(orca_repo_path or self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "poll_dir": str(self.poll_dir),
            "polls_until_done": 1,
            "tasks": {"ctx_synth_impl_1": "task_synth_impl_1", "ctx_synth_rev_1": "task_synth_rev_1"},
            "inbox_payloads": {
                "ctx_synth_impl_1": {
                    "taskId": "task_synth_impl_1",
                    "dispatchId": "ctx_synth_impl_1",
                    "outcome": "succeeded",
                    "filesModified": ["src/example/core.py"],
                },
            },
        }
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")
        self.workro_state.write_text(
            json.dumps({"writer_wt": str(self.writer_wt), "review_wt": str(self.review_wt), "tip_sha": TIP_SHA}),
            encoding="utf-8",
        )
        self.gh_state.write_text(json.dumps({"pr_url": f"https://github.com/{REPO_KEY}/pull/77"}), encoding="utf-8")
        _write_exec(
            self.stub_bin / "gh",
            FAKE_GH_TEMPLATE.format(python=sys.executable, state_file=str(self.gh_state), log_file=str(self.gh_log)),
        )
        _write_exec(
            self.stub_bin / "orca",
            FAKE_ORCA_TEMPLATE.format(python=sys.executable, state_file=str(self.orca_state), log_file=str(self.orca_log)),
        )
        _write_exec(
            self.stub_bin / "workro",
            FAKE_WORKRO_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.workro_state),
                orca_state_file=str(self.orca_state),
                log_file=str(self.workro_log),
            ),
        )

    def _driver_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home_dir)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        return env

    def _reset_logs(self) -> None:
        for path in (self.workro_log, self.orca_log, self.gh_log):
            path.unlink(missing_ok=True)
        if self.state_dir.exists():
            shutil.rmtree(self.state_dir)

    def _run_single(
        self,
        *,
        allowed_files: list[str],
        verify: list[str] | None,
        run_id: str = "av1",
        scope_check_off: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--title", "feat: synthetic auto verify check",
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", "15",
        ]
        if scope_check_off:
            cmd.append("--scope-check-off")
        for af in allowed_files:
            cmd.extend(["--allowed-file", af])
        for v in (verify or []):
            cmd.extend(["--verify", v])
        return subprocess.run(cmd, env=self._driver_env(), text=True, capture_output=True, check=False, timeout=20)

    def _run_specs(self, specs: list[dict], *, run_id: str = "avb") -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.driver),
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", "15",
            "--scope-check-off",
        ]
        for idx, spec in enumerate(specs):
            spec_path = self.tmp / f"{run_id}-spec-{idx}.json"
            payload = {
                "id": f"task-{idx}",
                "task_file": self.task_file.name,
                "title": f"Task {idx}",
                **spec,
            }
            spec_path.write_text(json.dumps(payload), encoding="utf-8")
            cmd.extend(["--task-spec", str(spec_path)])
        return subprocess.run(cmd, env=self._driver_env(), text=True, capture_output=True, check=False, timeout=25)

    def test_verify_auto_resolves_targeted_commands_for_synthetic_allowed_files(self) -> None:
        # Use a symlinked checkout path in local-exec.json to exercise macOS symlink resolution.
        linked_repo = self.tmp / "linked-repo"
        linked_repo.symlink_to(self.repo_dir, target_is_directory=True)
        self._write_local_exec(repo_path=linked_repo)
        self._write_stubs(orca_repo_path=linked_repo)

        expected = plan_check.suggest_targeted_verify(["src/example/core.py"], self.repo_dir)
        self.assertEqual(
            expected,
            ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha tests.test_core"],
        )

        proc = self._run_single(allowed_files=["src/example/core.py"], verify=["auto"], run_id="av-auto")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        ap = json.loads((self.state_dir / "runs" / "av-auto" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
        self.assertEqual(ap["repos"][REPO_KEY]["verify_commands"], expected)
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["av-auto-impl"]["acceptance"], expected)
        self.assertIn(f"Verify commands: {expected[0]}", db["specs"]["av-auto-impl"])

        # Adding scripts/leak_scan.py causes --verify auto to include it too.
        self._reset_logs()
        (self.repo_dir / "scripts").mkdir(exist_ok=True)
        (self.repo_dir / "scripts" / "leak_scan.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        expected_with_leak = plan_check.suggest_targeted_verify(["src/example/core.py"], self.repo_dir)
        self.assertEqual(
            expected_with_leak,
            [
                "PYTHONPATH=src python3 -B -m unittest tests.test_alpha tests.test_core",
                "python3 scripts/leak_scan.py",
            ],
        )
        proc2 = self._run_single(allowed_files=["src/example/core.py"], verify=["auto"], run_id="av-auto-leak")
        self.assertEqual(proc2.returncode, 0, msg=f"stderr={proc2.stderr}\nstdout={proc2.stdout}")
        ap2 = json.loads((self.state_dir / "runs" / "av-auto-leak" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
        self.assertEqual(ap2["repos"][REPO_KEY]["verify_commands"], expected_with_leak)

    def test_verify_auto_with_empty_target_set_fails_closed_at_preflight(self) -> None:
        for label, allowed in (
            ("docs_only", ["docs/readme.md"]),
            ("untested_py", ["src/example/untested.py"]),
        ):
            with self.subTest(case=label):
                self._reset_logs()
                self.assertEqual(plan_check.suggest_targeted_verify(allowed, self.repo_dir), [])
                proc = self._run_single(allowed_files=allowed, verify=["auto"], run_id=f"av-empty-{label}")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight:", proc.stderr)
                self.assertIn("auto", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())
                self.assertFalse((self.state_dir / "runs").exists())

    def test_verify_auto_rejects_invalid_or_discover_suggestions_fail_closed(self) -> None:
        driver_ns = runpy.run_path(str(DRIVER))
        bad_returns = (
            ("empty_list", []),
            ("blank_entry", ["   "]),
            ("non_list", "python3 -B -m unittest tests.test_core"),
            ("shell_meta", ["python3 -B -m unittest tests.test_core; true"]),
            ("discover_cmd", ["python3 -m unittest discover"]),
            ("bare_unittest", ["PYTHONPATH=src python3 -B -m unittest"]),
            ("bare_pytest", ["pytest"]),
        )
        for label, bad_val in bad_returns:
            with self.subTest(case=label):
                err = io.StringIO()
                with patch.object(driver_ns["plan_check"], "suggest_targeted_verify", return_value=bad_val):
                    with redirect_stderr(err), redirect_stdout(io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            driver_ns["resolve_auto_verify"](["src/example/core.py"], str(self.repo_dir))
                self.assertNotEqual(ctx.exception.code, 0)
                self.assertIn("preflight:", err.getvalue())

        # Exception from suggest_targeted_verify also fails closed at preflight.
        err_exc = io.StringIO()
        with patch.object(driver_ns["plan_check"], "suggest_targeted_verify", side_effect=ValueError("bad checkout")):
            with redirect_stderr(err_exc), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    driver_ns["resolve_auto_verify"](["src/example/core.py"], str(self.repo_dir))
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertIn("preflight:", err_exc.getvalue())
        self.assertIn("bad checkout", err_exc.getvalue())

    def test_verify_auto_in_task_spec_works_for_flat_and_dag_batches(self) -> None:
        expected_core = ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha tests.test_core"]
        expected_direct = ["PYTHONPATH=src python3 -B -m unittest tests.test_discover"]

        for label, verify_val, extra in (
            ("flat_string_auto", "auto", {}),
            ("flat_list_auto", ["auto"], {}),
            ("dag_string_auto", "auto", {"depends_on": []}),
            ("dag_list_auto", ["auto"], {"depends_on": []}),
        ):
            with self.subTest(case=label):
                self._reset_logs()
                proc = self._run_specs(
                    [
                        {"allowed_files": ["src/example/core.py"], "verify": verify_val, **extra},
                        {"allowed_files": ["tests/test_discover.py"], "verify": verify_val, **extra},
                    ],
                    run_id=f"ts-{label}",
                )
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                ap1 = json.loads((self.state_dir / "runs" / f"ts-{label}-1" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
                ap2 = json.loads((self.state_dir / "runs" / f"ts-{label}-2" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
                self.assertEqual(ap1["repos"][REPO_KEY]["verify_commands"], expected_core)
                self.assertEqual(ap2["repos"][REPO_KEY]["verify_commands"], expected_direct)
                db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
                self.assertEqual(db["handovers"][f"ts-{label}-1-impl"]["acceptance"], expected_core)
                self.assertEqual(db["handovers"][f"ts-{label}-2-impl"]["acceptance"], expected_direct)

    def test_verify_auto_in_task_spec_empty_target_fails_closed_before_batch_writes(self) -> None:
        for label, verify_val, extra in (
            ("flat_str", "auto", {}),
            ("flat_list", ["auto"], {}),
            ("dag_str", "auto", {"depends_on": []}),
        ):
            with self.subTest(case=label):
                self._reset_logs()
                proc = self._run_specs(
                    [
                        {"allowed_files": ["src/example/core.py"], "verify": ["python3 -B -m unittest tests.test_core"], **extra},
                        {"allowed_files": ["docs/readme.md"], "verify": verify_val, **extra},
                    ],
                    run_id=f"ts-empty-{label}",
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight:", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "run-metadata.json").exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

    def test_verify_auto_mixed_with_explicit_is_refused_in_cli_and_task_spec(self) -> None:
        mixed_cases = (
            ("auto_then_explicit", ["auto", "python3 -B -m unittest tests.test_core"]),
            ("explicit_then_auto", ["python3 -B -m unittest tests.test_core", "auto"]),
            ("duplicate_auto", ["auto", "auto"]),
            ("padded_auto_and_explicit", [" auto ", "true"]),
        )
        for label, verify_list in mixed_cases:
            with self.subTest(mode="cli", case=label):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=verify_list, run_id=f"mix-cli-{label}")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight:", proc.stderr)
                self.assertIn("auto", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())

            with self.subTest(mode="task_spec", case=label):
                self._reset_logs()
                proc = self._run_specs(
                    [{"allowed_files": ["src/example/core.py"], "verify": verify_list, "depends_on": []}],
                    run_id=f"mix-spec-{label}",
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight:", proc.stderr)
                self.assertIn("auto", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "run-metadata.json").exists())

    def test_unittest_discover_and_targetless_runners_refused_at_preflight_cli(self) -> None:
        refused_commands = (
            ("python_unittest_discover", "python -m unittest discover", "discover"),
            ("python3_unittest_discover", "python3 -m unittest discover", "discover"),
            ("python3_B_unittest_discover_opts", "python3 -B -m unittest discover -s tests -p test_*.py", "discover"),
            ("env_var_unittest_discover", "PYTHONPATH=src python3 -I -B -m unittest discover", "discover"),
            ("bundled_Bm_discover", "python3 -Bm unittest discover", "discover"),
            ("attached_munittest_discover", "python3 -munittest discover", "discover"),
            ("flag_before_discover", "python3 -m unittest -v discover", "discover"),
            ("ddash_discover", "python3 -m unittest -- discover", "discover"),
            ("bare_python_unittest", "python -m unittest", "unittest"),
            ("bare_python3_B_unittest", "PYTHONPATH=src python3 -B -m unittest", "unittest"),
            ("unittest_flags_only", "python3 -m unittest -v --failfast", "unittest"),
            ("unittest_keyword_only", "python3 -m unittest -k test_core", "unittest"),
            ("unittest_start_dir_only", "python3 -m unittest -s tests", "unittest"),
            ("unittest_dunder_main", "python3 -m unittest.__main__", "unittest"),
            ("bare_pytest", "pytest", "pytest"),
            ("pytest_quiet", "pytest -q", "pytest"),
            ("pytest_keyword_only", "pytest -k test_core", "pytest"),
            ("pytest_marker_only", "pytest -m slow", "pytest"),
            ("pytest_long_value_opts", "pytest --maxfail 1 --tb short", "pytest"),
            ("pytest_env_assign", "PYTHONPATH=src pytest -vv", "pytest"),
            ("python_m_pytest", "python -m pytest", "pytest"),
            ("python3_B_m_pytest_flags", "python3 -B -m pytest -q", "pytest"),
            ("env_wrapper_discover", "env PYTHONPATH=src python3 -m unittest discover", "discover"),
            ("env_wrapper_pytest", "env PYTHONPATH=src pytest", "pytest"),
            ("sh_c_discover", "sh -c 'python3 -m unittest discover'", "discover"),
        )
        for label, cmd, expected_word in refused_commands:
            with self.subTest(case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"disc-{label[:20]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(expected_word, proc.stderr.lower())
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        # Mixing a valid explicit command with a discover command still refuses at preflight.
        self._reset_logs()
        proc = self._run_single(
            allowed_files=["src/example/core.py"],
            verify=["python3 -B -m unittest tests.test_core", "pytest -q"],
            run_id="disc-mixed",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("preflight:", proc.stderr)
        self.assertIn("pytest", proc.stderr.lower())
        self.assertFalse(self.workro_log.exists())

    def test_unittest_discover_and_targetless_runners_refused_in_task_spec_and_policy_fallback(self) -> None:
        spec_cases = (
            ("flat_discover", ["python -m unittest discover"], {}),
            ("dag_bare_unittest", ["PYTHONPATH=src python3 -B -m unittest"], {"depends_on": []}),
            ("flat_pytest", ["pytest"], {}),
            ("dag_python_m_pytest", ["python3 -B -m pytest -q"], {"depends_on": []}),
        )
        for label, verify_cmds, extra in spec_cases:
            with self.subTest(case=label):
                self._reset_logs()
                # Pair with a valid sibling spec to prove the whole batch refuses before launching anything.
                proc = self._run_specs(
                    [
                        {"allowed_files": ["src/example/core.py"], "verify": ["python3 -B -m unittest tests.test_core"], **extra},
                        {"allowed_files": ["tests/test_discover.py"], "verify": verify_cmds, **extra},
                    ],
                    run_id=f"tsd-{label}",
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight:", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "run-metadata.json").exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        # Fallback accept-policy.json containing a discover form is also refused before any workro call.
        self._reset_logs()
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["python3 -m unittest discover"]}}}),
            encoding="utf-8",
        )
        proc = self._run_single(allowed_files=["src/example/core.py"], verify=[], run_id="pol-disc")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("preflight:", proc.stderr)
        self.assertIn("discover", proc.stderr.lower())
        self.assertFalse(self.workro_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())

    def test_explicit_targeted_commands_pass_in_cli_and_task_spec(self) -> None:
        allowed_commands = (
            ("unittest_single", ["python3 -B -m unittest tests.test_core"]),
            ("unittest_multi", ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha tests.test_core"]),
            ("unittest_flags_and_target", ["python3 -I -B -m unittest -v tests.test_core"]),
            ("unittest_module_named_discover", ["python3 -B -m unittest tests.test_discover"]),
            ("pytest_file", ["pytest tests/test_core.py"]),
            ("pytest_nodeid_with_flags", ["python3 -B -m pytest -q tests/test_core.py::test_one"]),
        )
        for label, cmds in allowed_commands:
            with self.subTest(mode="cli", case=label):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=cmds, run_id=f"ok-{label[:16]}")
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                ap = json.loads((self.state_dir / "runs" / f"ok-{label[:16]}" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
                self.assertEqual(ap["repos"][REPO_KEY]["verify_commands"], cmds)

        self._reset_logs()
        proc = self._run_specs(
            [
                {
                    "allowed_files": ["src/example/core.py"],
                    "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_core"],
                    "depends_on": [],
                },
                {
                    "allowed_files": ["tests/test_discover.py"],
                    "verify": ["python3 -B -m unittest tests.test_discover"],
                    "depends_on": [],
                },
            ],
            run_id="ok-spec",
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

    def test_pytest_long_value_opts_and_boolean_flags_preflight_behavior(self) -> None:
        # Targetless pytest commands using value-taking long options must fail closed at preflight.
        refused_cli = (
            ("log_file_mode", "pytest --log-file-mode w"),
            ("pythonwarnings", "pytest --pythonwarnings ignore"),
            ("config_file", "pytest --config-file pytest.ini"),
            ("pdbcls", "pytest --pdbcls pdb:Pdb"),
            ("log_auto_indent", "pytest --log-auto-indent 4"),
            ("log_disable", "pytest --log-disable urllib3"),
            ("python_m_pythonwarnings", "python3 -B -m pytest --pythonwarnings ignore"),
            ("pythonwarnings_collect_only", "pytest --pythonwarnings ignore --collect-only -q"),
            ("config_file_collect_only", "pytest --config-file pytest.ini --collect-only -q"),
            ("debug_file_only", "pytest --debug debug.log"),
            ("debug_and_keyword", "pytest --debug -k test_core"),
            ("cov_pkg_only", "pytest --cov src"),
            ("stepwise_skip_no_target", "pytest --stepwise-skip"),
        )
        for label, cmd in refused_cli:
            with self.subTest(mode="cli_refuse", case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"pyo-{label[:16]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn("pytest", proc.stderr.lower())
                self.assertFalse(self.workro_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        # Task-spec and accept-policy.json fallback also reject targetless pytest long options.
        for label, cmd in (
            ("spec_log_file_mode", "pytest --log-file-mode w"),
            ("spec_pythonwarnings", "pytest --pythonwarnings ignore"),
        ):
            with self.subTest(mode="task_spec_refuse", case=label):
                self._reset_logs()
                proc = self._run_specs(
                    [{"allowed_files": ["src/example/core.py"], "verify": [cmd], "depends_on": []}],
                    run_id=f"pys-{label[:14]}",
                )
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse((self.state_dir / "run-metadata.json").exists())

        self._reset_logs()
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["pytest --pythonwarnings ignore"]}}}),
            encoding="utf-8",
        )
        proc_pol = self._run_single(allowed_files=["src/example/core.py"], verify=[], run_id="py-pol-refuse")
        self.assertNotEqual(proc_pol.returncode, 0)
        self.assertIn("preflight:", proc_pol.stderr)
        self.assertIn("pytest", proc_pol.stderr.lower())
        self.assertFalse(self.workro_log.exists())
        (self.cfg_dir / "accept-policy.json").unlink(missing_ok=True)

        # Allowlist: options outside -q -x -v -s --no-header are refused even with an explicit file target.
        refused_with_target = (
            ("stepwise_skip_file", "pytest --stepwise-skip tests/test_core.py"),
            ("log_file_mode_with_file", "pytest --log-file-mode w tests/test_core.py"),
            ("pythonwarnings_with_file", "pytest --pythonwarnings ignore tests/test_core.py"),
            ("debug_flag_with_file", "pytest --debug -q tests/test_core.py"),
            ("target_outside_tests", "pytest test_one.py"),
        )
        for label, cmd in refused_with_target:
            with self.subTest(mode="cli_refuse_with_target", case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"pyno-{label[:14]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(cmd, proc.stderr)
                self.assertFalse(self.workro_log.exists())

        # Allowed pytest flags paired with an explicit file target pass.
        for label, cmds in (
            ("flags_with_file", ["pytest -q -x --no-header tests/test_core.py"]),
            ("python_m_with_nodeid", ["python3 -B -m pytest -v -s tests/test_core.py::test_one"]),
        ):
            with self.subTest(mode="cli_allow", case=label, cmds=cmds):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=cmds, run_id=f"pyok-{label[:14]}")
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

    def test_wrapped_and_shell_flag_discover_invocations_refused_before_dispatch(self) -> None:
        refused_wrapped = (
            ("timeout_discover", "timeout 30 python3 -m unittest discover", "discover"),
            ("timeout_opts_discover", "timeout -k 5 -s KILL 30 python3 -m unittest discover", "discover"),
            ("timeout_eq_pytest", "timeout --signal=TERM 30 pytest --log-file-mode w", "pytest"),
            ("env_timeout_discover", "env PYTHONPATH=src timeout 30 python3 -m unittest discover", "discover"),
            ("timeout_env_discover", "timeout 30 env PYTHONPATH=src python3 -m unittest discover", "discover"),
            ("nice_discover", "nice -n 5 python3 -m unittest discover", "discover"),
            ("nohup_discover", "nohup python3 -m unittest discover", "discover"),
            ("uv_run_discover", "uv run python3 -m unittest discover", "discover"),
            ("uv_run_m_discover", "uv run -m unittest discover", "discover"),
            ("sh_e_c_discover", "sh -e -c 'python3 -m unittest discover'", "discover"),
            ("bash_e_c_discover", "bash -e -c 'python3 -m unittest discover'", "discover"),
            ("sh_o_errexit_c_discover", "sh -o errexit -c 'python3 -m unittest discover'", "discover"),
            ("bash_o_pipefail_c", "bash -o pipefail -e -c 'python3 -m unittest discover'", "discover"),
            ("sh_co_errexit", "sh -co errexit 'python3 -m unittest discover'", "discover"),
            ("sh_c_after_flag", "sh -c -e 'python3 -m unittest discover'", "discover"),
            ("sh_c_ddash", "sh -c -- 'python3 -m unittest discover'", "discover"),
            ("sh_plus_e_c", "sh +e -c 'python3 -m unittest discover'", "discover"),
            ("bash_long_opts_c", "bash --noprofile --norc -e -c 'pytest --pythonwarnings ignore'", "pytest"),
            ("sh_e_c_timeout_discover", "sh -e -c 'timeout 30 python3 -m unittest discover'", "discover"),
            ("timeout_bash_e_c", "timeout 30 bash -e -c 'python3 -m unittest discover'", "discover"),
            ("sh_c_exec_discover", "sh -c 'exec python3 -m unittest discover'", "discover"),
        )
        for label, cmd, expected_word in refused_wrapped:
            with self.subTest(mode="cli_refuse", case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"wrp-{label[:16]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(expected_word, proc.stderr.lower())
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        # Allowlist: wrapped explicit targets are refused too (no wrapper parsing to bypass).
        for label, cmd in (
            ("timeout_explicit_unittest", "timeout 30 python3 -B -m unittest tests.test_core"),
            ("sh_e_c_explicit_unittest", "sh -e -c 'python3 -B -m unittest tests.test_core'"),
        ):
            with self.subTest(mode="cli_refuse_wrapped_target", case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"wrno-{label[:14]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(cmd, proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())

    def test_round3_allowlist_regressions_refused_at_preflight(self) -> None:
        refused = (
            ("env_dash", "env - python3 -B -m unittest discover"),
            ("sh_c_comment", "sh -c 'python3 -B -m unittest tests.test_core # discover'"),
            ("env_P", "env -P /usr/bin python3 -m unittest discover"),
            ("env_S_backslash_underscore", "env -S 'python3\\_-m\\_unittest\\_discover'"),
            ("uv_run_index", "uv run -i https://packages.invalid/simple python3 -m unittest discover"),
            ("arch", "arch -arm64 python3 -m unittest discover"),
            ("pytest_hypothesis_seed", "pytest --hypothesis-seed 1"),
            ("python_m_pytest_hypothesis_seed", "python3 -m pytest --hypothesis-seed 1"),
            ("unmatched_quote", "python3 -m unittest 'tests.test_core"),
        )
        driver_ns = runpy.run_path(str(DRIVER))
        for label, cmd in refused:
            with self.subTest(mode="reason", case=label, cmd=cmd):
                reason = driver_ns["disallowed_verify_reason"](cmd)
                self.assertIsNotNone(reason)
                self.assertIn(repr(cmd), reason)
            with self.subTest(mode="cli", case=label, cmd=cmd):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"r3-{label[:16]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd!r}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(repr(cmd), proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        unparseable = driver_ns["disallowed_verify_reason"]("python3 -m unittest 'tests.test_core")
        self.assertIn("cannot be parsed", unparseable)

        for cmd in (
            "PYTHONPATH=src python3 -B -m unittest tests.test_foo tests.test_bar",
            "python3 -m pytest -q tests/test_foo.py::test_one",
            "python3 scripts/leak_scan.py",
            ["python3", "-B", "-m", "unittest", "tests.test_core"],
        ):
            with self.subTest(mode="allowed", cmd=cmd):
                self.assertIsNone(driver_ns["disallowed_verify_reason"](cmd))
        for label, cmd in (
            ("unittest_targets", "PYTHONPATH=src python3 -B -m unittest tests.test_foo tests.test_bar"),
            ("pytest_nodeid", "python3 -m pytest -q tests/test_foo.py::test_one"),
            ("leak_scan", "python3 scripts/leak_scan.py"),
        ):
            with self.subTest(mode="cli_allow", case=label):
                self._reset_logs()
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[cmd], run_id=f"r3ok-{label[:14]}")
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

    def test_verify_auto_strips_policy_verify_groups_and_policy_fallback_rejects_discover_groups(self) -> None:
        expected = ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha tests.test_core"]

        # Both repo-level and top-level verify_groups must be stripped when --verify auto pins targeted commands.
        for label, policy_doc in (
            ("repo_verify_groups", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_groups": [["python3 -m unittest discover"]]}}}),
            ("top_verify_groups", {"verify_groups": [["python3 -m unittest discover"]]}),
        ):
            with self.subTest(mode="auto_overrides_groups", case=label):
                self._reset_logs()
                (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy_doc), encoding="utf-8")
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=["auto"], run_id=f"vg-{label[:14]}")
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                pin_path = self.state_dir / "runs" / f"vg-{label[:14]}" / "accept" / "accept-policy.json"
                pin = json.loads(pin_path.read_text(encoding="utf-8"))
                self.assertNotIn("verify_groups", pin)
                self.assertNotIn("verify_groups", pin["repos"][REPO_KEY])
                self.assertEqual(pin["repos"][REPO_KEY]["verify_commands"], expected)
                parsed, err, detail = accept._extract_trusted_verify_commands(pin, expected_repo=REPO_KEY)
                self.assertIsNone(err, msg=f"detail={detail}")
                self.assertIsNotNone(parsed)
                self.assertEqual([display for _, _, display in parsed], expected)

        # Falling back to accept-policy.json with discover/targetless commands in verify_groups or argv lists fails closed.
        bad_policies = (
            ("repo_group_discover", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_groups": [["python3 -m unittest discover"]]}}}, "discover"),
            ("repo_group_overrides_safe_cmds", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["python3 -B -m unittest tests.test_core"], "verify_groups": [["python3 -m unittest discover"]]}}}, "discover"),
            ("top_group_pytest", {"verify_groups": [["pytest --pythonwarnings ignore"]]}, "pytest"),
            ("argv_discover", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": [["python3", "-m", "unittest", "discover"]]}}}, "discover"),
            ("argv_compound_sh_discover", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": [["sh", "-e", "-c", "set -e; python3 -m unittest discover"]]}}}, "discover"),
        )
        for label, policy_doc, expected_word in bad_policies:
            with self.subTest(mode="policy_fallback_refuse", case=label):
                self._reset_logs()
                (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy_doc), encoding="utf-8")
                proc = self._run_single(allowed_files=["src/example/core.py"], verify=[], run_id=f"vgf-{label[:14]}")
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for policy {label}")
                self.assertIn("preflight:", proc.stderr)
                self.assertIn(expected_word, proc.stderr.lower())
                self.assertFalse(self.workro_log.exists())
                self.assertFalse((self.state_dir / "ledger.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
