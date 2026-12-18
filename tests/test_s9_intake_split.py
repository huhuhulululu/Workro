"""Acceptance tests for ``workro split`` (intake splitting through a canned decompose reply)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from workro import cli, host_reservations, plan_check

_GIT_READ_ONLY = frozenset({"rev-parse", "ls-tree", "ls-files", "cat-file"})


def _git_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "HOME": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    })
    return env


_FIXTURE_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "def alpha():\n    return 1\n",
    "src/pkg/beta.py": "def beta():\n    return 2\n",
    "src/pkg/shared.py": "def shared_helper():\n    return 3\n",
    "tests/test_alpha.py": "import unittest\n",
    "tests/test_beta.py": "import unittest\n",
}


def _task(task_id: str, allowed: list, prompt: str = None, depends_on: list = None) -> dict:
    return {
        "id": task_id,
        "title": f"Update {task_id}",
        "task_prompt": prompt or f"Change the {task_id} module and its unit test only.",
        "allowed_files": allowed,
        "verify": [f"PYTHONPATH=src python3 -B -m unittest tests.test_{task_id}"],
        "risk": "small",
        "depends_on": depends_on or [],
    }


class IntakeSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        env = _git_env(str(home))

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *args], env=env, check=True, capture_output=True, text=True).stdout

        git("init", "-q", str(self.repo))
        for rel, content in _FIXTURE_FILES.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base = git("-C", str(self.repo), "rev-parse", "HEAD").strip()
        self.goal = self.root / "goal.md"
        self.goal.write_text("# Goal\n\nUpdate alpha and beta independently.\n", encoding="utf-8")
        self.out = self.root / "out"
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        patcher = mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []

    def _source(self, plan) -> callable:
        def source(brief, node):
            self.calls.append((brief, dict(node)))
            return plan if isinstance(plan, str) else "```json\n" + json.dumps(plan) + "\n```\n"
        return source

    def _split(self, plan):
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(self.goal), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(self.out)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, split_reply_source=self._source(plan))
        return code, out.getvalue(), err.getvalue()

    def _out_entries(self) -> list:
        return sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []

    def test_s1_two_disjoint_tasks_emit_two_checked_specs(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        code, out, err = self._split(plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        self.assertEqual(sorted(Path(p).name for p in payload["task_specs"]), ["alpha.json", "beta.json"])
        specs = [str(self.out / "alpha.json"), str(self.out / "beta.json")]
        with contextlib.redirect_stdout(io.StringIO()) as checked:
            self.assertEqual(plan_check.main(["--plan", *specs]), 0)
        self.assertTrue(json.loads(checked.getvalue())["ok"])
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["task_file"], "alpha.md")
        self.assertEqual(spec["allowed_files"], ["src/pkg/alpha.py", "tests/test_alpha.py"])
        self.assertIn("Change the alpha module", (self.out / "alpha.md").read_text(encoding="utf-8"))
        # The worker brief is the decompose skill plus the goal, for a diagnose node.
        self.assertEqual(len(self.calls), 1)
        brief, node = self.calls[0]
        self.assertIn("# Decompose a task", brief)
        self.assertIn("Update alpha and beta independently.", brief)
        self.assertEqual(node["type"], "diagnose")
        self.assertEqual(node["base_sha"], self.base)
        self.assertFalse({"lane", "agent", "model", "account"} & set(node))

    def test_s2_unordered_shared_file_refuses_with_file_overlap(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"]),
            _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"]),
        ]}
        self.out.mkdir()
        code, out, err = self._split(plan)
        self.assertNotEqual(code, 0)
        self.assertIn("file_overlap", err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "file_overlap")
        self.assertEqual(self._out_entries(), [])

    def test_s3_scope_finding_refuses_and_writes_nothing(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"], prompt="Inline `shared_helper` into alpha."),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        code, out, err = self._split(plan)
        self.assertNotEqual(code, 0)
        self.assertIn("scope check refused task", err)
        self.assertIn("shared_helper", err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "scope")
        self.assertFalse(self.out.exists())

    def _assert_isolated_run(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        real_popen = subprocess.Popen
        spawned = []

        def recording_popen(args, *a, **kw):
            spawned.append(list(args) if isinstance(args, (list, tuple)) else [args])
            return real_popen(args, *a, **kw)

        def forbidden(*a, **kw):
            raise AssertionError(f"unexpected process start: {a!r}")

        with mock.patch("subprocess.Popen", side_effect=recording_popen), \
                mock.patch("os.system", side_effect=forbidden), \
                mock.patch("os.posix_spawn", side_effect=forbidden), \
                mock.patch("os.fork", side_effect=forbidden):
            code, _, err = self._split(plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 1)
        # Only the read-only git object reads of the scope check run; no worker, run or writer.
        for argv in spawned:
            self.assertEqual(os.path.basename(str(argv[0])), "git", argv)
            sub = next(arg for arg in argv[1:] if not arg.startswith("-") and arg != str(self.repo) and os.path.realpath(arg) != str(self.repo))
            self.assertIn(sub, _GIT_READ_ONLY, argv)
        self.assertFalse(host_reservations.lock_path(self.config_dir).exists())
        self.assertFalse((self.root / "state").exists())

    def test_s4_registry_absent_stays_absent(self) -> None:
        registry = host_reservations.registry_path(self.config_dir)
        self._assert_isolated_run()
        self.assertFalse(registry.exists())

    def test_s4_registry_present_is_byte_identical(self) -> None:
        registry = host_reservations.registry_path(self.config_dir)
        registry.write_bytes(b'{"entries": [], "synthetic": true}\n')
        before = registry.read_bytes()
        before_stat = registry.stat()
        self._assert_isolated_run()
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(registry.stat().st_mtime_ns, before_stat.st_mtime_ns)


if __name__ == "__main__":
    unittest.main()
