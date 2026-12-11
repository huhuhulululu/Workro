"""Tests for vendored vendor/legacy/scripts/cloud/cloud_return.py."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
CLOUD_RETURN = REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "cloud_return.py"

SAFE_TOOLS = (
    "bash",
    "cat",
    "env",
    "git",
    "mkdir",
    "printf",
    "rm",
    "sh",
)


def _load_cloud_return_module():
    # Execute from source in memory so running unittest without -B never creates
    # __pycache__ inside vendor/legacy/ (which would break MANIFEST bijection).
    module = types.ModuleType("vendored_cloud_return")
    module.__file__ = str(CLOUD_RETURN)
    source = CLOUD_RETURN.read_text(encoding="utf-8")
    exec(compile(source, str(CLOUD_RETURN), "exec"), module.__dict__)
    return module


class VendorCloudReturnTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-cloud-return-")
        # Resolve symlinks (e.g. macOS /var -> /private/var) before git/worktree operations.
        self.tmp_root = Path(os.path.realpath(self._td.name))
        self.fake_home = self.tmp_root / "home"
        self.fake_tmpdir = self.tmp_root / "tmp"
        self.state_dir = self.tmp_root / "state"
        self.fake_bin = self.tmp_root / "bin"
        self.origin_dir = self.tmp_root / "origin.git"
        self.work_dir = self.tmp_root / "repo"
        self.gh_trap_log = self.tmp_root / "gh-trap.log"

        for directory in (self.fake_home, self.fake_tmpdir, self.state_dir, self.fake_bin):
            directory.mkdir()

        for tool in SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, self.fake_bin / tool)

        self._install_trap_gh()
        self._init_fake_repos()

    def tearDown(self):
        self._td.cleanup()

    def _base_env(self, extra=None):
        env = {
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.fake_tmpdir),
            "PATH": str(self.fake_bin),
            "LC_ALL": "C",
            "STATE_DIR": str(self.state_dir),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if extra:
            for key, value in extra.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        return env

    def _git(self, *args, cwd):
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self._base_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def _install_trap_gh(self):
        gh_path = self.fake_bin / "gh"
        gh_path.write_text(
            "#!/bin/sh\n"
            f"printf 'gh %s\\n' \"$*\" >> '{self.gh_trap_log}'\n"
            "exit 97\n",
            encoding="utf-8",
        )
        gh_path.chmod(0o755)

    def _install_fake_gh(self, branch_ref):
        gh_path = self.fake_bin / "gh"
        gh_path.write_text(
            "#!/bin/sh\n"
            "set -e\n"
            'case "$1 $2" in\n'
            '  "pr list")\n'
            "    printf '[]\\n'\n"
            "    ;;\n"
            '  "pr create")\n'
            "    printf 'https://github.com/example-org/example-repo/pull/7\\n'\n"
            "    ;;\n"
            '  "pr view")\n'
            f"    oid=$(git --git-dir='{self.origin_dir}' rev-parse '{branch_ref}')\n"
            '    printf \'{"headRefOid":"%s"}\\n\' "$oid"\n'
            "    ;;\n"
            "  *)\n"
            "    exit 99\n"
            "    ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        gh_path.chmod(0o755)

    def _init_fake_repos(self):
        self._git("init", "--bare", str(self.origin_dir), cwd=self.tmp_root)
        self._git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin_dir)

        self._git("clone", str(self.origin_dir), str(self.work_dir), cwd=self.tmp_root)
        self._git("checkout", "-B", "main", cwd=self.work_dir)
        self._git("config", "user.name", "workro-test", cwd=self.work_dir)
        self._git("config", "user.email", "workro-test.invalid", cwd=self.work_dir)

        smoke_script = self.work_dir / "tests" / "smoke.sh"
        smoke_script.parent.mkdir(parents=True, exist_ok=True)
        smoke_script.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        smoke_script.chmod(0o755)

        self._git("add", "tests/smoke.sh", cwd=self.work_dir)
        self._git("commit", "-m", "initial main with smoke", cwd=self.work_dir)
        self._git("push", "-u", "origin", "main", cwd=self.work_dir)

        # Create a cursor task branch with a Co-authored-by trailer to verify rewrite().
        self._git("checkout", "-b", "cursor/task-1", cwd=self.work_dir)
        deliverable = self.work_dir / "deliverable.txt"
        deliverable.write_text("ok\n", encoding="utf-8")
        self._git("add", "deliverable.txt", cwd=self.work_dir)
        self._git(
            "commit",
            "-m",
            "add deliverable\n\nCo-authored-by: Synthetic Helper <workro-test.invalid>",
            cwd=self.work_dir,
        )
        self.original_branch_head = self._git("rev-parse", "HEAD", cwd=self.work_dir)
        self.original_branch_tree = self._git("rev-parse", "HEAD^{tree}", cwd=self.work_dir)
        self._git("push", "origin", "cursor/task-1", cwd=self.work_dir)
        self._git("checkout", "main", cwd=self.work_dir)

    def _run_relay(self, args, extra_env=None):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(CLOUD_RETURN), *args],
            cwd=str(self.work_dir),
            env=self._base_env(extra_env),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_main_success_dry_run(self):
        proc = self._run_relay(
            [
                "--agent",
                "bc-test-dry",
                "--branch",
                "cursor/task-1",
                "--smoke",
                "tests/smoke.sh",
                "--dry-run",
            ]
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["task"], "cloud-return-relay")
        self.assertEqual(payload["agent"], "bc-test-dry")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["stop_reason"], "dry-run 冒烟完成")
        self.assertIsNone(payload["pr"])
        self.assertNotIn("cleanup_residue", payload)
        self.assertEqual(payload["tree"], self.original_branch_tree)
        self.assertNotEqual(payload["head"], self.original_branch_head)

        rewritten_msg = self._git("cat-file", "commit", payload["head"], cwd=self.work_dir)
        self.assertNotIn("Co-authored-by", rewritten_msg)

        self.assertEqual(len(payload["smokes"]), 1)
        self.assertEqual(payload["smokes"][0]["path"], "tests/smoke.sh")
        by_env = {entry["environment"]: entry for entry in payload["smokes"][0]["results"]}
        self.assertEqual(set(by_env.keys()), {"regular", "clean"})
        for mode in ("regular", "clean"):
            self.assertEqual(by_env[mode]["candidate_status"], "passed")
            self.assertEqual(by_env[mode]["main_status"], "passed")

        self.assertFalse(self.gh_trap_log.exists(), "dry-run must not invoke gh")
        self.assertTrue((self.state_dir / "bc-test-dry.json").is_file())

    def test_main_success_publish_with_fake_gh(self):
        self._install_fake_gh("refs/heads/cursor/task-1")
        proc = self._run_relay(
            [
                "--agent",
                "bc-test-pub",
                "--branch",
                "cursor/task-1",
                "--smoke",
                "tests/smoke.sh",
            ]
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["stop_reason"], "已开 ready PR")
        self.assertEqual(payload["pr"], 7)
        self.assertNotIn("cleanup_residue", payload)

        origin_head = self._git("rev-parse", "refs/heads/cursor/task-1", cwd=self.origin_dir)
        self.assertEqual(origin_head, payload["head"])
        origin_commit = self._git("cat-file", "commit", origin_head, cwd=self.origin_dir)
        self.assertNotIn("Co-authored-by", origin_commit)

    def test_fail_closed_missing_state_dir(self):
        for bad_val in (None, "", "   "):
            proc = self._run_relay(
                [
                    "--agent",
                    "bc-test-nostate",
                    "--branch",
                    "cursor/task-1",
                    "--smoke",
                    "tests/smoke.sh",
                    "--dry-run",
                ],
                extra_env={"STATE_DIR": bad_val},
            )
            self.assertEqual(proc.returncode, 64, f"STATE_DIR={bad_val!r} stdout={proc.stdout!r}")
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["exit_code"], 64)
            self.assertIn("STATE_DIR", payload["stop_reason"])
            self.assertFalse(any(self.fake_home.iterdir()), "must not create fallback state under HOME")

    def test_fail_closed_missing_cursor_api_key_file(self):
        # Place a decoy key at the legacy HOME path to verify it is never read as a fallback.
        decoy_key = self.fake_home / ".config" / "cursor" / "api-key"
        decoy_key.parent.mkdir(parents=True, exist_ok=True)
        decoy_key.write_text("decoy-synth-key\n", encoding="utf-8")

        # 1. CLI path: remote branch absent triggers authenticated Cursor API path and fails closed.
        proc = self._run_relay(
            [
                "--agent",
                "bc-test-nokey",
                "--branch",
                "cursor/not-pushed-yet",
                "--smoke",
                "tests/smoke.sh",
                "--dry-run",
            ],
            extra_env={"WORKRO_CURSOR_API_KEY_FILE": None},
        )
        self.assertEqual(proc.returncode, 21, f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["exit_code"], 21)
        self.assertIn("WORKRO_CURSOR_API_KEY_FILE", payload["stop_reason"])

        state_file = self.state_dir / "bc-test-nokey.json"
        if state_file.exists():
            self.assertEqual(state_file.read_text(encoding="utf-8"), "")

        # 2. Direct import check: request(..., auth=True) fails closed when env var is unset or key file is empty.
        mod = _load_cloud_return_module()
        old_home = os.environ.get("HOME")
        old_key_file = os.environ.get("WORKRO_CURSOR_API_KEY_FILE")
        try:
            os.environ["HOME"] = str(self.fake_home)
            os.environ.pop("WORKRO_CURSOR_API_KEY_FILE", None)
            with self.assertRaises(mod.Stop) as ctx_unset:
                mod.request("https://api.cursor.com/v0/agents/bc-test/followup", auth=True)
            self.assertEqual(ctx_unset.exception.code, 21)
            self.assertIn("WORKRO_CURSOR_API_KEY_FILE", ctx_unset.exception.reason)

            empty_key = self.tmp_root / "empty-key"
            empty_key.write_text("   \n", encoding="utf-8")
            os.environ["WORKRO_CURSOR_API_KEY_FILE"] = str(empty_key)
            with self.assertRaises(mod.Stop) as ctx_empty:
                mod.request("https://api.cursor.com/v0/agents/bc-test/followup", auth=True)
            self.assertEqual(ctx_empty.exception.code, 21)
            self.assertEqual(ctx_empty.exception.reason, "Cursor 密钥为空")
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_key_file is None:
                os.environ.pop("WORKRO_CURSOR_API_KEY_FILE", None)
            else:
                os.environ["WORKRO_CURSOR_API_KEY_FILE"] = old_key_file

    def test_vendored_script_has_no_legacy_home_paths(self):
        source = CLOUD_RETURN.read_text(encoding="utf-8")
        self.assertNotIn(".config/cursor", source)
        self.assertNotIn(".claude", source)


if __name__ == "__main__":
    unittest.main()
