"""Driver start check: engine tree refusals, engine.json record and resume binding (synthetic trees only)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import git_identity_env
from tests.test_workro_run import _WorkroRunDriverBase

from workro.engine_pin import EngineStartRefused, check_start

_GIT_ID = ["-c", "commit.gpgsign=false"]


def _git(root: Path, *args: str) -> str:
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           **git_identity_env(root.parent, isolate_config=True)}
    return subprocess.run(["git", *_GIT_ID, "-C", str(root), *args], env=env, text=True,
                          capture_output=True, check=True).stdout.strip()


def _commit_all(root: Path, message: str = "synthetic") -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _write_pointer(deploy_root: Path, sha: str) -> None:
    gate = deploy_root / "state" / "deploy-main"
    gate.mkdir(parents=True, exist_ok=True)
    pointer = gate / "last-deployed"
    pointer.write_text(sha + "\n", encoding="ascii")
    pointer.chmod(0o600)


class _TreeBase:
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="engine-pin-test-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.deploy_root = self.tmp / "deploy"
        (self.deploy_root / "state" / "deploy-main").mkdir(parents=True)
        self.engine = self.tmp / "engine"
        (self.engine / "bin").mkdir(parents=True)
        (self.engine / "bin" / "driver.txt").write_text("synthetic engine\n", encoding="utf-8")
        _git(self.engine, "init", "-q")
        self.commit = _commit_all(self.engine)
        self.run_dir = self.tmp / "state" / "runs" / "r1"
        self.environ = {"WORKRO_DEPLOY_ROOT": str(self.deploy_root)}

    def start(self, root=None, pin=None, environ=None):
        return check_start(root or self.engine, self.run_dir, self.tmp / "cfg", pin,
                           self.environ if environ is None else environ)

    def assertRefused(self, reason: str, **kwargs) -> None:
        with self.assertRaises(EngineStartRefused) as ctx:
            self.start(**kwargs)
        self.assertEqual(ctx.exception.reason, reason)
        self.assertFalse((self.run_dir / "engine.json").exists())


class EngineStartRefusalTests(_TreeBase, unittest.TestCase):
    def test_refuses_release_directory(self):
        release = self.deploy_root / "release"
        shutil.copytree(self.engine, release)  # even a clean checkout copy is refused there
        _write_pointer(self.deploy_root, self.commit)
        self.assertRefused("engine_release_directory", root=release)
        # Self-identifying shape refuses without any deploy-root configuration.
        self.assertRefused("engine_release_directory", root=release, environ={})

    def test_refuses_tree_that_is_not_a_git_checkout(self):
        plain = self.tmp / "plain"
        shutil.copytree(self.engine / "bin", plain / "bin")
        _write_pointer(self.deploy_root, self.commit)
        self.assertRefused("engine_not_git_checkout", root=plain)
        # A subdirectory of a checkout is not the checkout's top level.
        self.assertRefused("engine_not_git_checkout", root=self.engine / "bin")

    def test_refuses_dirty_checkout(self):
        _write_pointer(self.deploy_root, self.commit)
        (self.engine / "bin" / "driver.txt").write_text("locally modified\n", encoding="utf-8")
        self.assertRefused("engine_checkout_dirty")
        _git(self.engine, "checkout", "--", "bin/driver.txt")
        (self.engine / "bin" / "stray.py").write_text("x = 1\n", encoding="utf-8")
        self.assertRefused("engine_checkout_dirty", pin=self.commit)

    def test_refuses_commit_other_than_last_deployed_without_pin(self):
        _write_pointer(self.deploy_root, "c" * 40)
        self.assertRefused("engine_commit_not_deployed")

    def test_refuses_pin_for_another_commit(self):
        _write_pointer(self.deploy_root, "c" * 40)
        self.assertRefused("engine_pin_mismatch", pin="c" * 40)
        _write_pointer(self.deploy_root, self.commit)  # even when the pointer matches the tree
        self.assertRefused("engine_pin_mismatch", pin="d" * 40)

    def test_refuses_abbreviated_pin(self):
        _write_pointer(self.deploy_root, "c" * 40)
        self.assertRefused("engine_pin_invalid", pin=self.commit[:12])

    def test_refuses_missing_pointer_without_pin(self):
        self.assertRefused("engine_pointer_missing")

    def test_configured_root_also_requires_a_pointer(self):
        cfg = self.tmp / "cfg"
        cfg.mkdir()
        (cfg / "deploy.json").write_text(json.dumps({"deploy_root": str(self.deploy_root)}), encoding="utf-8")
        self.assertRefused("engine_pointer_missing", environ={})

    def test_refuses_missing_deploy_root_even_with_exact_pin(self):
        env = {"WORKRO_DEPLOY_ROOT": str(self.tmp / "missing")}
        for pin in (None, self.commit):
            with self.subTest(pin=pin):
                self.assertRefused("engine_deploy_root_unavailable", environ=env, pin=pin)

    def test_refuses_unreadable_deploy_root_even_with_matching_pointer(self):
        _write_pointer(self.deploy_root, self.commit)
        self.addCleanup(self.deploy_root.chmod, 0o700)
        self.deploy_root.chmod(0o111)  # The pointer can still be reached by name.
        self.assertRefused("engine_deploy_root_unavailable")

    def test_refuses_deploy_root_configured_as_a_file(self):
        cfg = self.tmp / "cfg"
        cfg.mkdir()
        path = cfg / "deploy.json"
        path.write_text(json.dumps({"deploy_root": str(path)}), encoding="utf-8")
        self.assertRefused("engine_deploy_root_unavailable", environ={})

    def test_empty_environment_setting_is_invalid(self):
        self.assertRefused("engine_deploy_config_invalid", environ={"WORKRO_DEPLOY_ROOT": " "})

    def test_empty_or_null_config_setting_is_invalid(self):
        cfg = self.tmp / "cfg"
        cfg.mkdir()
        for value in ("", None):
            with self.subTest(value=value):
                (cfg / "deploy.json").write_text(json.dumps({"deploy_root": value}), encoding="utf-8")
                self.assertRefused("engine_deploy_config_invalid", environ={})

    def test_missing_pointer_with_exact_pin_starts(self):
        doc = self.start(pin=self.commit.upper())
        self.assertEqual((doc["commit"], doc["source"]), (self.commit, "explicit_pin"))


class EngineRecordTests(_TreeBase, unittest.TestCase):
    def test_unenforced_copy_without_git_metadata_never_invokes_git(self):
        (self.engine / ".git").rename(self.tmp / "git-metadata")
        with patch("workro.engine_pin._git") as git:
            first = self.start(environ={})
            self.assertEqual((first["commit"], first["source"]), (None, "unenforced"))
            self.assertEqual(self.start(environ={}), first)
            git.assert_not_called()

    def test_unenforced_linked_worktree_still_binds_resume_to_commit(self):
        linked = self.tmp / "linked"
        _git(self.engine, "worktree", "add", "-q", "--detach", str(linked), self.commit)
        first = self.start(root=linked, environ={})
        self.assertEqual((first["commit"], first["source"]), (self.commit, "unenforced"))
        (linked / ".git").unlink()
        with self.assertRaises(EngineStartRefused) as ctx:
            self.start(root=linked, environ={})
        self.assertEqual(ctx.exception.reason, "engine_resume_commit_changed")

    def test_resume_refuses_pin_for_another_commit_on_unchanged_tree(self):
        _write_pointer(self.deploy_root, self.commit)
        first = self.start()
        _write_pointer(self.deploy_root, "c" * 40)
        with self.assertRaises(EngineStartRefused) as ctx:
            self.start(pin="c" * 40)
        self.assertEqual(ctx.exception.reason, "engine_pin_mismatch")
        self.assertEqual(self.start(pin=self.commit), first)

    def test_exact_pin_allows_start_that_differs_from_pointer(self):
        _write_pointer(self.deploy_root, "c" * 40)
        doc = self.start(pin=self.commit)
        self.assertEqual(doc["source"], "explicit_pin")
        recorded = json.loads((self.run_dir / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(recorded["commit"], self.commit)

    def test_resume_refuses_when_tree_commit_changed(self):
        _write_pointer(self.deploy_root, self.commit)
        first = self.start()
        self.assertEqual((first["commit"], first["source"]), (self.commit, "last_deployed"))
        self.assertEqual(self.start()["commit"], self.commit)  # unchanged tree resumes
        (self.engine / "bin" / "driver.txt").write_text("next engine\n", encoding="utf-8")
        newer = _commit_all(self.engine, "newer")
        _write_pointer(self.deploy_root, newer)  # a later deploy moved the pointer, too
        for pin in (None, newer, self.commit):
            with self.subTest(pin=pin):
                with self.assertRaises(EngineStartRefused) as ctx:
                    self.start(pin=pin)
                self.assertEqual(ctx.exception.reason, "engine_resume_commit_changed")
        recorded = json.loads((self.run_dir / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(recorded["commit"], self.commit)

    def test_fail_callback_receives_named_reason(self):
        seen = []

        def fail(message):
            seen.append(message)
            raise SystemExit(1)

        with self.assertRaises(SystemExit):
            check_start(self.engine, self.run_dir, None, None, self.environ, fail)
        self.assertEqual(seen, ["engine start check refused: engine_pointer_missing: no last-deployed pointer; "
                                "pass --engine-pin <full sha> to start anyway"])


class _EngineDriverBase(_WorkroRunDriverBase):
    """Run the real driver from a clean git checkout of the isolated engine tree."""

    def setUp(self) -> None:
        super().setUp()
        # The state dir must stay outside any git work tree, so the engine checkout is its own subtree.
        self.engine = self.tmp / "engine"
        (self.engine / "bin").mkdir(parents=True)
        shutil.copy2(self.driver, self.engine / "bin" / "workro-run")
        (self.engine / "src").symlink_to(os.path.realpath(self.tmp / "src"), target_is_directory=True)
        shutil.copytree(self.tmp / "config", self.engine / "config")
        (self.engine / ".gitignore").write_text("/bin/workro\n", encoding="utf-8")
        _git(self.engine, "init", "-q")
        self.engine_commit = _commit_all(self.engine, "engine")
        self.driver = self.engine / "bin" / "workro-run"
        self.deploy_root = self.tmp / "deploy"
        (self.deploy_root / "state" / "deploy-main").mkdir(parents=True)
        self.dispatch_seen = self.tmp / "engine-seen.jsonl"
        record = self.state_dir / "runs" / "t1" / "engine.json"
        stub = self.engine / "bin" / "workro"
        stub.write_text(
            "#!/bin/sh\n"
            f"if [ -f '{record}' ]; then seen=1; else seen=0; fi\n"
            f"printf '{{\"engine_json\": %s, \"cmd\": \"%s\"}}\\n' \"$seen\" \"$3\" >> '{self.dispatch_seen}'\n"
            f"exec '{self.stub_bin}/workro' \"$@\"\n", encoding="utf-8")
        stub.chmod(0o755)

    def run_engine(self, extra=None):
        return self._run_driver(extra, extra_env={"WORKRO_DEPLOY_ROOT": str(self.deploy_root)})

    def calls(self):
        if not self.dispatch_seen.exists():
            return []
        return [json.loads(line) for line in self.dispatch_seen.read_text(encoding="utf-8").splitlines()]


class EngineDriverTests(_EngineDriverBase, unittest.TestCase):
    def test_configured_driver_refuses_missing_pointer_with_repo_only_config(self):
        (self.cfg_dir / "deploy.json").write_text('{"repo":"example/project"}', encoding="utf-8")
        proc = self.run_engine()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("engine_pointer_missing", proc.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.state_dir / "runs" / "t1" / "engine.json").exists())

    def test_configured_driver_refuses_non_git_tree_before_recording(self):
        (self.engine / ".git").rename(self.tmp / "git-metadata")
        proc = self.run_engine()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("engine_not_git_checkout", proc.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.state_dir / "runs" / "t1" / "engine.json").exists())

    def test_unconfigured_driver_records_and_reports_unenforced_start(self):
        (self.engine / ".git").rename(self.tmp / "git-metadata")
        (self.cfg_dir / "deploy.json").write_text('{"repo":"example/project"}', encoding="utf-8")
        proc = self._run_driver(extra_env={"WORKRO_DEPLOY_ROOT": None})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads((self.state_dir / "runs" / "t1" / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["commit"], doc["source"]), (None, "unenforced"))
        self.assertIn("source=unenforced", proc.stderr)

    def test_engine_json_written_before_first_dispatch(self):
        _write_pointer(self.deploy_root, self.engine_commit)
        proc = self.run_engine()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self.calls()
        self.assertIn("dispatch", [c["cmd"] for c in calls])
        self.assertTrue(all(c["engine_json"] == 1 for c in calls), calls)
        doc = json.loads((self.state_dir / "runs" / "t1" / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["commit"], self.engine_commit)
        self.assertEqual(doc["root"], str(self.engine))
        self.assertRegex(doc["recorded_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_driver_refuses_before_any_dispatch_and_pin_allows(self):
        _write_pointer(self.deploy_root, "c" * 40)
        refused = self.run_engine()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("engine_commit_not_deployed", refused.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.workro_log.exists())
        allowed = self.run_engine(["--engine-pin", self.engine_commit])
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        doc = json.loads((self.state_dir / "runs" / "t1" / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["commit"], doc["source"]), (self.engine_commit, "explicit_pin"))


if __name__ == "__main__":
    unittest.main()
