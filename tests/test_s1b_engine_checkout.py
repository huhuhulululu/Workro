"""Acceptance tests for src/workro/engine_checkout.py (synthetic git repos only, no skips)."""
from __future__ import annotations

import ast
from contextlib import redirect_stderr
import errno
import io
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import git_identity_env
from workro import engine_pin
from workro.engine_checkout import (
    EngineCheckout,
    EngineCheckoutRefused,
    build_launch_env,
    check_launch_config,
    load_vendor_env,
    main as checkout_main,
    prepare_engine_checkout,
)
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parent.parent
_GIT_ID = ["-c", "commit.gpgsign=false"]
_SYNTHETIC_CANARY = "synthetic-vendor-canary-value-0001"


def _git(root: Path, *args: str) -> str:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        **git_identity_env(root.parent, isolate_config=True),
    }
    return subprocess.run(
        ["git", *_GIT_ID, "-C", str(root), *args],
        env=env,
        text=True,
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout.strip()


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


class _EngineCheckoutFixtureBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="engine-checkout-test-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.deploy_root = self.tmp / "deploy"
        (self.deploy_root / "state" / "deploy-main").mkdir(parents=True)
        self.release_dir = self.deploy_root / "release"
        (self.release_dir / "src" / "workro").mkdir(parents=True)
        for name in ("__init__.py", "engine_pin.py", "engine_checkout.py"):
            shutil.copy2(REPO_ROOT / "src" / "workro" / name, self.release_dir / "src" / "workro" / name)

        # Synthetic source git repository with two commits; deploy pointer stays at the first.
        self.source_repo = self.tmp / "source-repo"
        (self.source_repo / "bin").mkdir(parents=True)
        (self.source_repo / "bin" / "marker.txt").write_text("release-v1\n", encoding="utf-8")
        _git(self.source_repo, "init", "-q")
        self.deployed_commit = _commit_all(self.source_repo, "deployed-v1")
        (self.source_repo / "bin" / "marker.txt").write_text("unreleased-v2\n", encoding="utf-8")
        self.newer_commit = _commit_all(self.source_repo, "unreleased-v2")
        _write_pointer(self.deploy_root, self.deployed_commit)

        self.vendor_env_file = self.cfg_dir / "dispatch.env"
        self.vendor_env_file.write_text(
            f'# synthetic vendor env fixture\n'
            f'WORKRO_VENDOR_ROOT="/path/to/vendor/legacy"\n'
            f'WORKRO_VENDOR_CANARY="{_SYNTHETIC_CANARY}"\n',
            encoding="utf-8",
        )
        self.vendor_env_file.chmod(0o600)

        self.capacity_script = self.cfg_dir / "capacity.sh"
        self.capacity_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        self.capacity_script.chmod(0o755)

        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "engine_repo": str(self.source_repo),
                "vendor_env_file": str(self.vendor_env_file),
                "capacity_script": str(self.capacity_script),
            }
        )
        self.environ = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", os.defpath),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
        }

    def _write_deploy_json(self, doc: dict[str, object]) -> None:
        (self.cfg_dir / "deploy.json").write_text(json.dumps(doc), encoding="utf-8")

    def _run_cli_from_release(self, *args: str, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.environ)
        env["PYTHONPATH"] = str(self.release_dir / "src")
        if env_override:
            env.update(env_override)
        return subprocess.run(
            [sys.executable, "-B", "-m", "workro.engine_checkout", *args],
            cwd=str(self.release_dir),
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )


class EngineCheckoutAcceptanceTests(_EngineCheckoutFixtureBase):
    def test_imports_only_read_helpers_from_engine_pin(self) -> None:
        source = (REPO_ROOT / "src" / "workro" / "engine_checkout.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        workro_imports: list[tuple[str | None, list[str]]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level > 0 or (node.module and node.module.startswith("workro")):
                    workro_imports.append((node.module, [alias.name for alias in node.names]))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "workro" or alias.name.startswith("workro."):
                        workro_imports.append((alias.name, []))
        self.assertEqual(len(workro_imports), 1, workro_imports)
        mod, names = workro_imports[0]
        self.assertEqual(mod, "engine_pin")
        allowed_read_helpers = {
            "EngineStartRefused",
            "deploy_root",
            "resolve_deploy_root",
            "is_release_tree",
            "read_pointer",
            "tree_commit",
            "tree_dirty",
        }
        self.assertTrue(set(names) <= allowed_read_helpers, names)
        self.assertNotIn("check_start", names)
        self.assertNotIn("_write_record", names)

    def test_invoked_from_release_tree_returns_clean_detached_checkout_at_pointer(self) -> None:
        proc = self._run_cli_from_release()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        payload = json.loads(proc.stdout)

        checkout = Path(payload["checkout"])
        self.assertEqual(payload["commit"], self.deployed_commit)
        self.assertEqual(payload["reused"], False)
        self.assertEqual(checkout.name, self.deployed_commit)
        self.assertFalse(engine_pin.is_release_tree(checkout, self.deploy_root))
        self.assertNotEqual(checkout, self.release_dir)
        self.assertNotEqual(checkout, self.source_repo)
        self.assertEqual(engine_pin.tree_commit(checkout), self.deployed_commit)
        self.assertIsNone(engine_pin.tree_dirty(checkout))
        self.assertEqual((checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "release-v1\n")

        # HEAD must be detached (symbolic-ref exits non-zero).
        sym = subprocess.run(
            ["git", "-C", str(checkout), "symbolic-ref", "-q", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(sym.returncode, 0)

        # Config-loaded paths match the configured vendor env file and capacity script.
        self.assertEqual(Path(payload["vendor_env_file"]), self.vendor_env_file)
        self.assertEqual(Path(payload["capacity_script"]), self.capacity_script)

        # Returned checkout passes engine_pin.check_start directly.
        run_dir = self.tmp / "state" / "runs" / "r1"
        record = engine_pin.check_start(checkout, run_dir, self.cfg_dir, environ=self.environ)
        self.assertEqual(record["commit"], self.deployed_commit)
        self.assertEqual(record["source"], "last_deployed")

    def test_second_call_reuses_same_checkout(self) -> None:
        first = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertIsInstance(first, EngineCheckout)
        self.assertFalse(first.reused)
        first_stat = first.checkout.stat()

        second = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertTrue(second.reused)
        self.assertEqual(second.checkout, first.checkout)
        self.assertEqual(second.commit, self.deployed_commit)
        self.assertEqual(second.checkout.stat().st_ino, first_stat.st_ino)
        self.assertEqual(second.checkout.stat().st_mtime_ns, first_stat.st_mtime_ns)

    def test_dirty_checkout_refused_with_named_reason_and_not_repaired(self) -> None:
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        marker = info.checkout / "bin" / "marker.txt"
        marker.write_text("local-dirty-edit\n", encoding="utf-8")

        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx.exception.reason, "engine_checkout_dirty")
        # Must not be repaired.
        self.assertEqual(marker.read_text(encoding="utf-8"), "local-dirty-edit\n")

        # Restore tracked file and test untracked file refusal.
        _git(info.checkout, "checkout", "--", "bin/marker.txt")
        stray = info.checkout / "untracked-note.txt"
        stray.write_text("stray\n", encoding="utf-8")
        with self.assertRaises(EngineCheckoutRefused) as ctx2:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx2.exception.reason, "engine_checkout_dirty")
        self.assertTrue(stray.is_file())
        self.assertEqual(stray.read_text(encoding="utf-8"), "stray\n")

    def test_head_moved_checkout_refused_with_named_reason_and_not_repaired(self) -> None:
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        (info.checkout / "bin" / "marker.txt").write_text("moved-head\n", encoding="utf-8")
        moved_sha = _commit_all(info.checkout, "local-drift")
        self.assertNotEqual(moved_sha, self.deployed_commit)

        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx.exception.reason, "engine_checkout_head_moved")
        # Must not be repaired back to deployed_commit.
        self.assertEqual(engine_pin.tree_commit(info.checkout), moved_sha)

    def test_attached_branch_at_same_commit_refused_and_not_repaired(self) -> None:
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        _git(info.checkout, "checkout", "-q", "-b", "unexpected-branch")

        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx.exception.reason, "engine_checkout_not_detached")
        self.assertEqual(_git(info.checkout, "symbolic-ref", "--short", "HEAD"), "unexpected-branch")

    def test_missing_vendor_environment_key_is_named_refusal(self) -> None:
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "engine_repo": str(self.source_repo),
                "capacity_script": str(self.capacity_script),
            }
        )
        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx.exception.reason, "engine_vendor_env_missing")

        proc = self._run_cli_from_release()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("engine_vendor_env_missing", proc.stderr)

    def test_missing_capacity_script_key_is_named_refusal_and_local_exec_fallback_works(self) -> None:
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "engine_repo": str(self.source_repo),
                "vendor_env_file": str(self.vendor_env_file),
            }
        )
        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx.exception.reason, "engine_capacity_script_missing")

        # Fallback to local-exec.json entries.capacity_script succeeds.
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({"entries": {"capacity_script": str(self.capacity_script)}}),
            encoding="utf-8",
        )
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(info.capacity_script, self.capacity_script)

        # Non-executable capacity script is refused with a named reason.
        self.capacity_script.chmod(0o644)
        with self.assertRaises(EngineCheckoutRefused) as ctx2:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(ctx2.exception.reason, "engine_capacity_script_not_executable")

    def test_caller_repo_path_and_release_tree_refusals(self) -> None:
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "vendor_env_file": str(self.vendor_env_file),
                "capacity_script": str(self.capacity_script),
            }
        )
        with self.assertRaises(EngineCheckoutRefused) as missing_repo:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(missing_repo.exception.reason, "engine_repo_missing")

        # Refuses checkout_root inside the release tree without creating directories there.
        bad_root = self.release_dir / "nested-checkouts"
        with self.assertRaises(EngineCheckoutRefused) as bad_rel:
            prepare_engine_checkout(
                config_dir=self.cfg_dir,
                repo_path=self.source_repo,
                checkout_root=bad_root,
                environ=self.environ,
            )
        self.assertEqual(bad_rel.exception.reason, "engine_release_directory")
        self.assertFalse(bad_root.exists())

        # Caller-supplied repo_path succeeds.
        info = prepare_engine_checkout(
            config_dir=self.cfg_dir,
            repo_path=self.source_repo,
            environ=self.environ,
        )
        self.assertEqual(info.commit, self.deployed_commit)
        self.assertEqual(info.checkout.name, self.deployed_commit)

    def test_environment_file_values_never_appear_in_output_or_ledger(self) -> None:
        # 1. Python API result, repr, and JSON never include the synthetic canary.
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        for text in (repr(info), str(info), json.dumps(info.to_dict(), sort_keys=True)):
            self.assertNotIn(_SYNTHETIC_CANARY, text)

        # 2. CLI default output never includes the synthetic canary.
        proc = self._run_cli_from_release()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(_SYNTHETIC_CANARY, proc.stdout)
        self.assertNotIn(_SYNTHETIC_CANARY, proc.stderr)

        # 3. --exec loads the env in memory for the child process without leaking it to output or ledger.
        state_dir = self.tmp / "state"
        run_dir = state_dir / "runs" / "r-canary"
        ledger = Ledger(str(state_dir))
        ledger.append(
            {
                "type": "handover",
                "repo": "example-org/demo",
                "timestamp": "2026-12-20T00:00:00Z",
            }
        )
        engine_pin.check_start(info.checkout, run_dir, self.cfg_dir, environ=self.environ)

        probe_script = self.tmp / "probe_env.py"
        probe_out = self.tmp / "probe-check.json"
        probe_script.write_text(
            "import json, os, sys\n"
            f"ok = (os.environ.get('WORKRO_VENDOR_CANARY') == {_SYNTHETIC_CANARY!r} "
            f"and os.environ.get('WORKRO_CAPACITY_SCRIPT') == {str(self.capacity_script)!r})\n"
            f"open({str(probe_out)!r}, 'w', encoding='utf-8').write(json.dumps({{'loaded': ok, 'cwd': os.getcwd()}}))\n"
            "print('session-started')\n",
            encoding="utf-8",
        )
        exec_proc = self._run_cli_from_release("--exec", "--", sys.executable, "-B", str(probe_script))
        self.assertEqual(exec_proc.returncode, 0, exec_proc.stderr)
        self.assertEqual(exec_proc.stdout.strip(), "session-started")
        self.assertEqual(exec_proc.stderr, "")
        self.assertNotIn(_SYNTHETIC_CANARY, exec_proc.stdout)
        self.assertNotIn(_SYNTHETIC_CANARY, exec_proc.stderr)

        probe_result = json.loads(probe_out.read_text(encoding="utf-8"))
        self.assertTrue(probe_result["loaded"])
        self.assertEqual(Path(os.path.realpath(probe_result["cwd"])), info.checkout)

        # Verify build_launch_env loads the value in memory while keeping state/ledger free of it.
        launch_env = build_launch_env(info, self.environ)
        self.assertEqual(launch_env["WORKRO_VENDOR_CANARY"], _SYNTHETIC_CANARY)
        self.assertEqual(launch_env["WORKRO_CAPACITY_SCRIPT"], str(self.capacity_script))

        for state_file in state_dir.rglob("*"):
            if state_file.is_file():
                content = state_file.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn(_SYNTHETIC_CANARY, content, f"canary leaked into {state_file}")

        # 4. Even when vendor_env_file has a malformed line containing the canary, refusals never print it.
        self.vendor_env_file.write_text(
            f'WORKRO_VENDOR_CANARY="{_SYNTHETIC_CANARY}"\n'
            f'BROKEN_LINE_WITH_{_SYNTHETIC_CANARY}\n',
            encoding="utf-8",
        )
        with self.assertRaises(EngineCheckoutRefused) as bad_env:
            load_vendor_env(self.vendor_env_file)
        self.assertEqual(bad_env.exception.reason, "engine_vendor_env_invalid")
        self.assertNotIn(_SYNTHETIC_CANARY, str(bad_env.exception))

        bad_exec = self._run_cli_from_release("--exec", "--", sys.executable, "-B", "-c", "print('nope')")
        self.assertEqual(bad_exec.returncode, 1)
        self.assertNotIn(_SYNTHETIC_CANARY, bad_exec.stdout)
        self.assertNotIn(_SYNTHETIC_CANARY, bad_exec.stderr)

    def test_vendor_env_parser_formats_and_safety_refusals(self) -> None:
        self.vendor_env_file.write_text(
            "# comment\n"
            "export WORKRO_A='single quoted'\n"
            'WORKRO_B="double quoted value"\n'
            "WORKRO_C=plain-token # trailing comment\n"
            'WORKRO_EMPTY=""\n',
            encoding="utf-8",
        )
        parsed = load_vendor_env(self.vendor_env_file)
        self.assertEqual(
            parsed,
            {
                "WORKRO_A": "single quoted",
                "WORKRO_B": "double quoted value",
                "WORKRO_C": "plain-token",
                "WORKRO_EMPTY": "",
            },
        )

        # Command substitution is refused without leaking values.
        self.vendor_env_file.write_text(f'WORKRO_BAD="$(echo {_SYNTHETIC_CANARY})"\n', encoding="utf-8")
        with self.assertRaises(EngineCheckoutRefused) as bad_cmd:
            load_vendor_env(self.vendor_env_file)
        self.assertEqual(bad_cmd.exception.reason, "engine_vendor_env_invalid")
        self.assertNotIn(_SYNTHETIC_CANARY, str(bad_cmd.exception))

        # Symlink vendor_env_file is refused.
        real_env = self.cfg_dir / "real.env"
        real_env.write_text('WORKRO_OK="yes"\n', encoding="utf-8")
        link_env = self.cfg_dir / "link.env"
        link_env.symlink_to(real_env)
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "engine_repo": str(self.source_repo),
                "vendor_env_file": str(link_env),
                "capacity_script": str(self.capacity_script),
            }
        )
        with self.assertRaises(EngineCheckoutRefused) as sym_ref:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(sym_ref.exception.reason, "engine_vendor_env_invalid")

    def test_repo_fallback_from_local_exec_and_pointer_refusals(self) -> None:
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "repo": "example-org/demo",
                "vendor_env_file": str(self.vendor_env_file),
                "capacity_script": str(self.capacity_script),
            }
        )
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({"repos": {"example-org/demo": str(self.source_repo)}}),
            encoding="utf-8",
        )
        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(info.commit, self.deployed_commit)

        # Missing last-deployed pointer is refused with named reason.
        (self.deploy_root / "state" / "deploy-main" / "last-deployed").unlink()
        with self.assertRaises(EngineCheckoutRefused) as no_ptr:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(no_ptr.exception.reason, "engine_pointer_missing")

        # Unset deploy_root is refused with named reason.
        self._write_deploy_json(
            {
                "engine_repo": str(self.source_repo),
                "vendor_env_file": str(self.vendor_env_file),
                "capacity_script": str(self.capacity_script),
            }
        )
        with self.assertRaises(EngineCheckoutRefused) as no_root:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(no_root.exception.reason, "engine_deploy_root_unset")

    def test_in_process_cli_refuses_unexpected_positional_args(self) -> None:
        err1 = io.StringIO()
        with redirect_stderr(err1):
            rc1 = checkout_main(["extra-arg"], environ=self.environ)
        self.assertEqual(rc1, 2)
        self.assertIn("engine_cli_usage", err1.getvalue())

        err2 = io.StringIO()
        with redirect_stderr(err2):
            rc2 = checkout_main(["--exec"], environ=self.environ)
        self.assertEqual(rc2, 2)
        self.assertIn("engine_exec_command_missing", err2.getvalue())

    def _assert_vendor_env_refused(self, content: str, *, line: int, cause: str, canary: str) -> None:
        self.vendor_env_file.write_text(content, encoding="utf-8")
        with self.assertRaises(EngineCheckoutRefused) as ctx:
            load_vendor_env(self.vendor_env_file)
        self.assertEqual(ctx.exception.reason, "engine_vendor_env_invalid")
        self.assertIn(f"line {line}", ctx.exception.detail)
        self.assertIn(cause, ctx.exception.detail)
        self.assertNotIn(canary, ctx.exception.detail)
        self.assertNotIn(canary, str(ctx.exception))

    def test_vendor_env_refuses_unquoted_dollar(self) -> None:
        canary = "synthetic-dollar-unquoted-0001"
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL=$WORKRO_BASE/{canary}\n",
            line=2,
            cause="dollar_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_double_quoted_dollar(self) -> None:
        canary = "synthetic-dollar-double-0002"
        self._assert_vendor_env_refused(
            f'# synthetic header\nWORKRO_VAL="$WORKRO_BASE/{canary}"\n',
            line=2,
            cause="dollar_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_single_quoted_dollar(self) -> None:
        canary = "synthetic-dollar-single-0003"
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL='$WORKRO_BASE/{canary}'\n",
            line=2,
            cause="dollar_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_double_quoted_backslash(self) -> None:
        canary = "synthetic-backslash-double-0004"
        self._assert_vendor_env_refused(
            f'# synthetic header\nWORKRO_VAL="prefix\\n{canary}"\n',
            line=2,
            cause="backslash_forbidden",
            canary=canary,
        )
        self._assert_vendor_env_refused(
            f'# synthetic header\nWORKRO_VAL="prefix \\"{canary}\\""\n',
            line=2,
            cause="backslash_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_unquoted_backslash(self) -> None:
        canary = "synthetic-backslash-unquoted-0005"
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL=/opt/vendor\\{canary}\n",
            line=2,
            cause="backslash_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_single_quoted_backslash(self) -> None:
        canary = "synthetic-backslash-single-0006"
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL='/opt/vendor\\{canary}'\n",
            line=2,
            cause="backslash_forbidden",
            canary=canary,
        )

    def test_vendor_env_refuses_unquoted_tilde(self) -> None:
        canary = "synthetic-tilde-unquoted-0007"
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL=~/{canary}\n",
            line=2,
            cause="tilde_forbidden",
            canary=canary,
        )
        self._assert_vendor_env_refused(
            f"# synthetic header\nWORKRO_VAL=/opt/bin:~/{canary}\n",
            line=2,
            cause="tilde_forbidden",
            canary=canary,
        )

    def test_vendor_env_loads_plain_literal_absolute_path(self) -> None:
        self.vendor_env_file.write_text(
            "WORKRO_UNQUOTED=/opt/vendor/bin/tool\n"
            'WORKRO_DOUBLE="/opt/vendor/lib/data"\n'
            "WORKRO_SINGLE='/opt/vendor/etc/config'\n",
            encoding="utf-8",
        )
        parsed = load_vendor_env(self.vendor_env_file)
        self.assertEqual(
            parsed,
            {
                "WORKRO_UNQUOTED": "/opt/vendor/bin/tool",
                "WORKRO_DOUBLE": "/opt/vendor/lib/data",
                "WORKRO_SINGLE": "/opt/vendor/etc/config",
            },
        )

    def test_check_launch_config_is_read_only_and_refuses_missing_deploy_json(self) -> None:
        check_launch_config(config_dir=self.cfg_dir, environ=self.environ)
        self.assertFalse((self.deploy_root / "checkouts").exists())
        (self.cfg_dir / "deploy.json").unlink()
        for fn in (check_launch_config, prepare_engine_checkout):
            with self.assertRaises(EngineCheckoutRefused) as ctx:
                fn(config_dir=self.cfg_dir, environ=self.environ)
            self.assertEqual(ctx.exception.reason, "engine_vendor_env_missing")
        self._write_deploy_json({
            "deploy_root": str(self.deploy_root), "engine_repo": str(self.source_repo),
            "vendor_env_file": str(self.vendor_env_file), "capacity_script": str(self.capacity_script),
        })
        self.vendor_env_file.write_text(f'BAD="${_SYNTHETIC_CANARY}"\n', encoding="utf-8")
        with self.assertRaises(EngineCheckoutRefused) as bad:
            check_launch_config(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(bad.exception.reason, "engine_vendor_env_invalid")
        self.assertNotIn(_SYNTHETIC_CANARY, str(bad.exception))
        self.assertFalse((self.deploy_root / "checkouts").exists())

    def test_explicit_commit_allow_create_refusals_and_docstring(self) -> None:
        doc = prepare_engine_checkout.__doc__ or ""
        self.assertIn("unfinished go journal", doc)
        self.assertIn("runs/<id>/engine.json", doc)

        # Omitted commit keeps refusal text naming last-deployed.
        default_info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        _git(default_info.checkout, "checkout", "-q", "--detach", self.newer_commit)
        with self.assertRaises(EngineCheckoutRefused) as def_moved:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(def_moved.exception.reason, "engine_checkout_head_moved")
        self.assertIn("last-deployed", def_moved.exception.detail)
        default_info.checkout.rename(self.tmp / "moved-checkout")

        # Pointer moves to newer_commit; explicit commit prepares deployed_commit without touching pointer.
        _write_pointer(self.deploy_root, self.newer_commit)
        pinned = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit)
        self.assertEqual((pinned.commit, pinned.reused), (self.deployed_commit, False))
        self.assertEqual(engine_pin.tree_commit(pinned.checkout), self.deployed_commit)

        # allow_create=False reuses existing checkout and refuses missing without recreating.
        reused = prepare_engine_checkout(
            config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
        )
        self.assertEqual((reused.checkout, reused.reused), (pinned.checkout, True))
        saved = pinned.checkout.rename(self.tmp / "saved-checkout")
        with self.assertRaises(EngineCheckoutRefused) as missing:
            prepare_engine_checkout(
                config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
            )
        self.assertEqual(missing.exception.reason, "engine_pinned_checkout_missing")
        self.assertIn(self.deployed_commit, missing.exception.detail)
        self.assertFalse(pinned.checkout.exists())

        # Restored checkout checks dirty, attached HEAD, and moved HEAD without repairing or deleting.
        saved.rename(pinned.checkout)
        restored = prepare_engine_checkout(
            config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
        )
        self.assertTrue(restored.reused)
        stray = restored.checkout / "dirty.txt"
        stray.write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(EngineCheckoutRefused) as dirty:
            prepare_engine_checkout(
                config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
            )
        self.assertEqual(dirty.exception.reason, "engine_checkout_dirty")
        self.assertTrue(stray.is_file())
        stray.unlink()

        _git(restored.checkout, "checkout", "-q", "-b", "attached-branch")
        with self.assertRaises(EngineCheckoutRefused) as attached:
            prepare_engine_checkout(
                config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
            )
        self.assertEqual(attached.exception.reason, "engine_checkout_not_detached")
        self.assertEqual(_git(restored.checkout, "symbolic-ref", "--short", "HEAD"), "attached-branch")

        _git(restored.checkout, "checkout", "-q", "--detach", self.newer_commit)
        with self.assertRaises(EngineCheckoutRefused) as moved:
            prepare_engine_checkout(
                config_dir=self.cfg_dir, environ=self.environ, commit=self.deployed_commit, allow_create=False
            )
        self.assertEqual(moved.exception.reason, "engine_checkout_head_moved")
        self.assertEqual(engine_pin.tree_commit(restored.checkout), self.newer_commit)

        with self.assertRaises(EngineCheckoutRefused) as bad_sha:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ, commit="not-a-sha")
        self.assertEqual(bad_sha.exception.reason, "engine_pin_invalid")


class EngineCheckoutFetchTests(_EngineCheckoutFixtureBase):
    _EXPECTED_FETCH_ARGS = [
        "fetch",
        "-q",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        "--no-auto-gc",
        "--no-prune",
        "--no-recurse-submodules",
        "--no-write-commit-graph",
        "--refmap=",
        "--",
        "origin",
        "refs/heads/main:",
    ]

    def _clone_repo(self, origin: Path, dest: Path) -> None:
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            **git_identity_env(dest.parent, isolate_config=True),
        }
        subprocess.run(
            ["git", *_GIT_ID, "clone", "-q", "--", str(origin), str(dest)],
            env=env,
            text=True,
            capture_output=True,
            check=True,
            timeout=60,
        )

    def _make_origin_and_source(self, origin_name: str, source_name: str) -> tuple[Path, Path, str]:
        origin = self.tmp / origin_name
        (origin / "bin").mkdir(parents=True)
        (origin / "bin" / "marker.txt").write_text("origin-v1\n", encoding="utf-8")
        _git(origin, "init", "-q", "-b", "main")
        base_commit = _commit_all(origin, "origin-v1")

        source = self.tmp / source_name
        self._clone_repo(origin, source)
        self._write_deploy_json(
            {
                "deploy_root": str(self.deploy_root),
                "engine_repo": str(source),
                "vendor_env_file": str(self.vendor_env_file),
                "capacity_script": str(self.capacity_script),
            }
        )
        return origin, source, base_commit

    def _repo_snapshot(self, repo: Path) -> dict[str, object]:
        return {
            "refs": _git(repo, "for-each-ref"),
            "head_rev": _git(repo, "rev-parse", "HEAD"),
            "head_file": (repo / ".git" / "HEAD").read_text(encoding="utf-8"),
            "status": _git(repo, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"),
            "index": _git(repo, "ls-files", "--stage"),
            "fetch_head_exists": (repo / ".git" / "FETCH_HEAD").exists(),
            "commit_graph_exists": (repo / ".git" / "objects" / "info" / "commit-graph").exists(),
            "commit_graphs_dir_exists": (repo / ".git" / "objects" / "info" / "commit-graphs").exists(),
        }

    def _install_git_wrapper(
        self,
        *,
        block_fetch_seconds: float | None = None,
        block_canary: str = "",
    ) -> Path:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        assert real_git is not None

        wrapper_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="git-wrapper-", dir=self.tmp)))
        log_file = wrapper_dir / "git-calls.jsonl"
        wrapper_py = wrapper_dir / "git_wrapper.py"
        wrapper_py.write_text(
            "import json, os, sys, time\n"
            f"REAL_GIT = {real_git!r}\n"
            f"LOG_FILE = {str(log_file)!r}\n"
            f"BLOCK_SECONDS = {block_fetch_seconds!r}\n"
            f"BLOCK_CANARY = {block_canary!r}\n"
            "args = sys.argv[1:]\n"
            "takes_value = {'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env'}\n"
            "i = 0\n"
            "subcmd = None\n"
            "subcmd_idx = None\n"
            "while i < len(args):\n"
            "    tok = args[i]\n"
            "    if tok in takes_value:\n"
            "        i += 2\n"
            "        continue\n"
            "    if tok.startswith('-'):\n"
            "        i += 1\n"
            "        continue\n"
            "    subcmd = tok\n"
            "    subcmd_idx = i\n"
            "    break\n"
            "record = {\n"
            "    'subcmd': subcmd,\n"
            "    'argv': args,\n"
            "    'sub_argv': args[subcmd_idx:] if subcmd_idx is not None else [],\n"
            "    'terminal_prompt': os.environ.get('GIT_TERMINAL_PROMPT'),\n"
            "}\n"
            "with open(LOG_FILE, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(record) + '\\n')\n"
            "    fh.flush()\n"
            "if subcmd == 'fetch' and BLOCK_SECONDS is not None:\n"
            "    if BLOCK_CANARY:\n"
            "        sys.stdout.write(BLOCK_CANARY + '\\n')\n"
            "        sys.stdout.flush()\n"
            "        sys.stderr.write(BLOCK_CANARY + '\\n')\n"
            "        sys.stderr.flush()\n"
            "    time.sleep(BLOCK_SECONDS)\n"
            "    sys.exit(1)\n"
            "os.execv(REAL_GIT, [REAL_GIT, *args])\n",
            encoding="utf-8",
        )
        wrapper_sh = wrapper_dir / "git"
        wrapper_sh.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -I -B {shlex.quote(str(wrapper_py))} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper_sh.chmod(0o755)

        old_path = os.environ.get("PATH")

        def _restore_path() -> None:
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path

        self.addCleanup(_restore_path)
        os.environ["PATH"] = f"{wrapper_dir}{os.pathsep}{old_path}" if old_path else str(wrapper_dir)
        return log_file

    def _read_git_calls(self, log_file: Path) -> list[dict[str, object]]:
        if not log_file.exists():
            return []
        return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_a_fetches_missing_pointer_commit_from_origin_main_without_touching_source_state(self) -> None:
        origin, source, _ = self._make_origin_and_source("origin-a", "source-a")
        (origin / "bin" / "marker.txt").write_text("release-from-origin\n", encoding="utf-8")
        target_commit = _commit_all(origin, "origin-v2")
        _git(origin, "tag", "v-origin-tag-no-fetch", target_commit)

        _write_pointer(self.deploy_root, target_commit)
        before = self._repo_snapshot(source)
        self.assertFalse(before["fetch_head_exists"])

        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(info.commit, target_commit)
        self.assertFalse(info.reused)
        self.assertEqual(engine_pin.tree_commit(info.checkout), target_commit)
        self.assertIsNone(engine_pin.tree_dirty(info.checkout))
        self.assertEqual((info.checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "release-from-origin\n")

        after = self._repo_snapshot(source)
        self.assertEqual(after, before)
        self.assertFalse((source / ".git" / "FETCH_HEAD").exists())

    def test_b_checks_out_pointer_not_later_main_tip_when_both_missing(self) -> None:
        origin, source, base_commit = self._make_origin_and_source("origin-b", "source-b")
        (origin / "bin" / "marker.txt").write_text("pointer-v2\n", encoding="utf-8")
        pointer_commit = _commit_all(origin, "pointer-v2")
        (origin / "bin" / "marker.txt").write_text("later-main-tip-v3\n", encoding="utf-8")
        later_tip = _commit_all(origin, "later-main-tip-v3")
        self.assertNotEqual(pointer_commit, later_tip)

        _write_pointer(self.deploy_root, pointer_commit)
        before = self._repo_snapshot(source)
        self.assertFalse(before["fetch_head_exists"])

        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(info.commit, pointer_commit)
        self.assertNotEqual(info.commit, later_tip)
        self.assertEqual(engine_pin.tree_commit(info.checkout), pointer_commit)
        self.assertEqual((info.checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "pointer-v2\n")
        self.assertEqual(self._repo_snapshot(source), before)

        # Explicit commit from a run record also checks out that exact commit, not the newer tip of main.
        (origin / "bin" / "marker.txt").write_text("pinned-v4\n", encoding="utf-8")
        pinned_commit = _commit_all(origin, "pinned-v4")
        (origin / "bin" / "marker.txt").write_text("newest-tip-v5\n", encoding="utf-8")
        newest_tip = _commit_all(origin, "newest-tip-v5")
        _write_pointer(self.deploy_root, base_commit)

        pinned_info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ, commit=pinned_commit)
        self.assertEqual(pinned_info.commit, pinned_commit)
        self.assertNotEqual(pinned_info.commit, newest_tip)
        self.assertEqual(engine_pin.tree_commit(pinned_info.checkout), pinned_commit)
        self.assertEqual((pinned_info.checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "pinned-v4\n")
        self.assertEqual(self._repo_snapshot(source), before)

    def test_c_refuses_missing_on_main_missing_origin_and_unreadable_origin_without_address(self) -> None:
        # 1. Commit exists only on a non-main branch at origin.
        origin_side, source_side, _ = self._make_origin_and_source("planted-origin-side-c1", "source-c1")
        _git(origin_side, "checkout", "-q", "-b", "side-branch")
        (origin_side / "bin" / "marker.txt").write_text("side-only\n", encoding="utf-8")
        side_commit = _commit_all(origin_side, "side-only")
        _git(origin_side, "checkout", "-q", "main")

        _write_pointer(self.deploy_root, side_commit)
        before_side = self._repo_snapshot(source_side)
        with self.assertRaises(EngineCheckoutRefused) as side_ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(side_ctx.exception.reason, "engine_commit_not_found")
        self.assertEqual(
            side_ctx.exception.detail,
            f"last-deployed commit {side_commit} not found in source repository",
        )
        self.assertNotIn(str(origin_side), side_ctx.exception.detail)
        self.assertNotIn("planted-origin-side-c1", side_ctx.exception.detail)
        self.assertEqual(self._repo_snapshot(source_side), before_side)

        # 2. The origin remote is missing from the source repository.
        _, source_no_remote, _ = self._make_origin_and_source("planted-origin-removed-c2", "source-c2")
        _git(source_no_remote, "remote", "remove", "origin")
        missing_sha = "a" * 40
        _write_pointer(self.deploy_root, missing_sha)
        before_no_remote = self._repo_snapshot(source_no_remote)
        with self.assertRaises(EngineCheckoutRefused) as no_remote_ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(no_remote_ctx.exception.reason, "engine_commit_not_found")
        self.assertNotIn("fatal:", no_remote_ctx.exception.detail)
        self.assertNotIn("planted-origin-removed-c2", no_remote_ctx.exception.detail)
        self.assertEqual(self._repo_snapshot(source_no_remote), before_no_remote)

        # 3. The origin directory cannot be read (permissions denied and deleted path).
        origin_unreadable, source_unreadable, _ = self._make_origin_and_source(
            "planted-origin-unreadable-c3", "source-c3"
        )
        self.addCleanup(lambda: origin_unreadable.exists() and origin_unreadable.chmod(0o700))
        origin_unreadable.chmod(0o000)
        _write_pointer(self.deploy_root, missing_sha)
        before_unreadable = self._repo_snapshot(source_unreadable)
        with self.assertRaises(EngineCheckoutRefused) as unreadable_ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(unreadable_ctx.exception.reason, "engine_commit_not_found")
        self.assertNotIn(str(origin_unreadable), unreadable_ctx.exception.detail)
        self.assertNotIn("planted-origin-unreadable-c3", unreadable_ctx.exception.detail)
        self.assertNotIn("fatal:", unreadable_ctx.exception.detail)
        self.assertNotIn("Permission denied", unreadable_ctx.exception.detail)
        self.assertEqual(self._repo_snapshot(source_unreadable), before_unreadable)

        origin_unreadable.chmod(0o700)
        shutil.rmtree(origin_unreadable)
        with self.assertRaises(EngineCheckoutRefused) as gone_ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(gone_ctx.exception.reason, "engine_commit_not_found")
        self.assertNotIn(str(origin_unreadable), gone_ctx.exception.detail)
        self.assertNotIn("planted-origin-unreadable-c3", gone_ctx.exception.detail)
        self.assertNotIn("fatal:", gone_ctx.exception.detail)
        self.assertEqual(self._repo_snapshot(source_unreadable), before_unreadable)

        # 4. If the initial cat-file object check raises, refuse as today and do not fetch.
        seen_subcmds: list[str] = []
        seen_all_args: list[str] = []
        from workro import engine_checkout as ec_mod

        real_git_helper = ec_mod._git

        def _fail_cat_file(root, *args, timeout=120):
            if args:
                seen_subcmds.append(args[0])
                seen_all_args.extend(args)
            if args and args[0] == "cat-file":
                raise OSError("synthetic-cat-file-error")
            return real_git_helper(root, *args, timeout=timeout)

        with patch.object(ec_mod, "_git", side_effect=_fail_cat_file):
            with self.assertRaises(EngineCheckoutRefused) as err_ctx:
                prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(err_ctx.exception.reason, "engine_commit_not_found")
        self.assertIn("OSError", err_ctx.exception.detail)
        self.assertNotIn(str(origin_unreadable), err_ctx.exception.detail)
        self.assertNotIn("synthetic-cat-file-error", err_ctx.exception.detail)
        self.assertNotIn("fetch", seen_subcmds)
        self.assertNotIn("fetch", seen_all_args)

    def test_missing_remote_cannot_fetch_from_a_directory_named_origin(self) -> None:
        origin, source, _ = self._make_origin_and_source("planted-origin-local", "source-local")
        (origin / "bin" / "marker.txt").write_text("local-only\n", encoding="utf-8")
        target = _commit_all(origin, "local-only")
        _write_pointer(self.deploy_root, target)
        _git(source, "remote", "remove", "origin")
        local_repo = origin.rename(source / "origin")

        for fetch_rule_only in (False, True):
            with self.subTest(fetch_rule_only=fetch_rule_only):
                if fetch_rule_only:
                    _git(source, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
                before = self._repo_snapshot(source)
                proc = self._run_cli_from_release()
                self.assertEqual(proc.returncode, 1)
                self.assertIn("engine_commit_not_found", proc.stderr)
                self.assertNotIn(str(origin), proc.stderr)
                self.assertNotIn(str(local_repo), proc.stderr)
                self.assertEqual(self._repo_snapshot(source), before)
                with self.assertRaises(subprocess.CalledProcessError):
                    _git(source, "cat-file", "-e", f"{target}^{{commit}}")

    def test_unreadable_non_ascii_origin_refuses_cleanly_in_c_locale(self) -> None:
        _, source, _ = self._make_origin_and_source("origin-locale", "source-locale")
        missing = self.tmp / os.fsdecode("planted-déploiement".encode("utf-8"))
        _git(source, "remote", "set-url", "origin", str(missing))
        _write_pointer(self.deploy_root, "a" * 40)
        before = self._repo_snapshot(source)

        proc = self._run_cli_from_release(env_override={"LC_ALL": "C", "PYTHONUTF8": "0"})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("engine_commit_not_found", proc.stderr)
        self.assertNotIn(str(missing), proc.stderr)
        self.assertNotIn("planted-", proc.stderr)
        self.assertNotIn("fatal:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self._repo_snapshot(source), before)

    def test_d_no_fetch_when_commit_present_even_with_unreadable_origin(self) -> None:
        origin, source, base_commit = self._make_origin_and_source("planted-origin-unreadable-d", "source-d")
        self.addCleanup(lambda: origin.exists() and origin.chmod(0o700))
        origin.chmod(0o000)

        _write_pointer(self.deploy_root, base_commit)
        log_file = self._install_git_wrapper()

        info = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertEqual(info.commit, base_commit)
        self.assertFalse(info.reused)
        self.assertEqual(engine_pin.tree_commit(info.checkout), base_commit)
        self.assertEqual((info.checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "origin-v1\n")

        calls_create = self._read_git_calls(log_file)
        subcmds_create = [call["subcmd"] for call in calls_create]
        self.assertIn("cat-file", subcmds_create)
        self.assertIn("clone", subcmds_create)
        self.assertIn("checkout", subcmds_create)
        self.assertNotIn("fetch", subcmds_create)

        # Reusing an existing checkout must also make no fetch.
        log_file.write_text("", encoding="utf-8")
        reused = prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        self.assertTrue(reused.reused)
        self.assertEqual(reused.checkout, info.checkout)
        self.assertNotIn("fetch", [call["subcmd"] for call in self._read_git_calls(log_file)])

        # Checking launch config must make no fetch even when the pointer names an absent commit.
        log_file.write_text("", encoding="utf-8")
        _write_pointer(self.deploy_root, "b" * 40)
        check_launch_config(config_dir=self.cfg_dir, environ=self.environ)
        self.assertNotIn("fetch", [call["subcmd"] for call in self._read_git_calls(log_file)])

    def test_e_fetch_timeout_refuses_without_address_or_git_output(self) -> None:
        origin, source, _ = self._make_origin_and_source("planted-origin-timeout-e", "source-e")
        (origin / "bin" / "marker.txt").write_text("timeout-v2\n", encoding="utf-8")
        target_commit = _commit_all(origin, "timeout-v2")
        _write_pointer(self.deploy_root, target_commit)

        before = self._repo_snapshot(source)
        self.assertFalse(before["fetch_head_exists"])

        old_prompt = os.environ.get("GIT_TERMINAL_PROMPT")

        def _restore_prompt() -> None:
            if old_prompt is None:
                os.environ.pop("GIT_TERMINAL_PROMPT", None)
            else:
                os.environ["GIT_TERMINAL_PROMPT"] = old_prompt

        self.addCleanup(_restore_prompt)
        os.environ["GIT_TERMINAL_PROMPT"] = "1"

        output_canary = f"synthetic-git-fetch-stderr-canary {origin}"
        log_file = self._install_git_wrapper(block_fetch_seconds=180.0, block_canary=output_canary)

        started = time.monotonic()
        with self.assertRaises(EngineCheckoutRefused) as ctx:
            prepare_engine_checkout(config_dir=self.cfg_dir, environ=self.environ)
        elapsed = time.monotonic() - started

        self.assertEqual(ctx.exception.reason, "engine_commit_not_found")
        self.assertNotIn(str(origin), ctx.exception.detail)
        self.assertNotIn("planted-origin-timeout-e", ctx.exception.detail)
        self.assertNotIn("synthetic-git-fetch-stderr-canary", ctx.exception.detail)
        self.assertIn("TimeoutExpired", ctx.exception.detail)
        self.assertGreaterEqual(elapsed, 55.0)
        self.assertLess(elapsed, 120.0)

        fetch_calls = [call for call in self._read_git_calls(log_file) if call["subcmd"] == "fetch"]
        self.assertEqual(len(fetch_calls), 1, fetch_calls)
        self.assertEqual(fetch_calls[0]["sub_argv"], self._EXPECTED_FETCH_ARGS)
        self.assertEqual(fetch_calls[0]["terminal_prompt"], "0")
        self.assertEqual(self._repo_snapshot(source), before)

    def _run_under_controlling_pty(
        self,
        script_path: Path,
        *,
        env_override: dict[str, str] | None = None,
        timeout_seconds: float = 15.0,
    ) -> tuple[int, str, float]:
        env = dict(self.environ)
        env["PYTHONPATH"] = str(self.release_dir / "src")
        if env_override:
            env.update(env_override)
        started = time.monotonic()
        pid, master_fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(str(self.release_dir))
                os.execve(sys.executable, [sys.executable, "-B", str(script_path)], env)
            except BaseException:
                os._exit(127)
        output = bytearray()
        timed_out = False
        waited_status: int | None = None
        try:
            while True:
                remaining = timeout_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    timed_out = True
                    break
                rlist, _, _ = select.select([master_fd], [], [], min(remaining, 0.25))
                if rlist:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                    continue
                done_pid, status = os.waitpid(pid, os.WNOHANG)
                if done_pid == pid:
                    waited_status = status
                    while select.select([master_fd], [], [], 0.0)[0]:
                        try:
                            chunk = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        output.extend(chunk)
                    break
        finally:
            if timed_out:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            os.close(master_fd)
        if waited_status is None:
            _, waited_status = os.waitpid(pid, 0)
        elapsed = time.monotonic() - started
        if timed_out:
            self.fail(
                f"child under controlling PTY timed out after {elapsed:.2f}s; "
                f"terminal output={output.decode('utf-8', 'replace')!r}"
            )
        return os.waitstatus_to_exitcode(waited_status), output.decode("utf-8", "replace"), elapsed

    def test_ssh_fetch_cannot_prompt_on_controlling_terminal_or_askpass(self) -> None:
        _, source, _ = self._make_origin_and_source("origin-ssh-neg", "source-ssh-neg")
        planted_ssh_path = "planted-ssh-origin-path-f1"
        _git(source, "remote", "set-url", "origin", f"ssh://127.0.0.1/{planted_ssh_path}")

        probe_log = self.tmp / "ssh-probe.json"
        ssh_probe = self.tmp / "ssh_probe.py"
        ssh_probe.write_text(
            "import json, os, sys\n"
            f"LOG = {str(probe_log)!r}\n"
            f"PLANTED = {planted_ssh_path!r}\n"
            "info = {\n"
            "    'called': True,\n"
            "    'stdin_isatty': os.isatty(0),\n"
            "    'git_terminal_prompt': os.environ.get('GIT_TERMINAL_PROMPT'),\n"
            "    'ssh_askpass_require': os.environ.get('SSH_ASKPASS_REQUIRE'),\n"
            "    'ssh_askpass': os.environ.get('SSH_ASKPASS'),\n"
            "    'display': os.environ.get('DISPLAY'),\n"
            "}\n"
            "try:\n"
            "    fd = os.open('/dev/tty', os.O_RDWR)\n"
            "except OSError as exc:\n"
            "    info['tty_opened'] = False\n"
            "    info['tty_errno'] = exc.errno\n"
            "    with open(LOG, 'w', encoding='utf-8') as fh:\n"
            "        json.dump(info, fh)\n"
            "    sys.stderr.write(f'Host key verification failed for ssh://127.0.0.1/{PLANTED}\\n')\n"
            "    sys.exit(255)\n"
            "info['tty_opened'] = True\n"
            "with open(LOG, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(info, fh)\n"
            "os.write(fd, b'Are you sure you want to continue connecting (yes/no/[fingerprint])? ')\n"
            "os.read(fd, 1)\n"
            "os.close(fd)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        _git(
            source,
            "config",
            "core.sshCommand",
            f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(ssh_probe))}",
        )

        askpass_marker = self.tmp / "askpass-called"
        askpass_script = self.tmp / "askpass.sh"
        askpass_script.write_text(
            "#!/bin/sh\n"
            f"touch {shlex.quote(str(askpass_marker))}\n"
            "echo ASKPASS_PROMPTED >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        askpass_script.chmod(0o755)

        _write_pointer(self.deploy_root, "c" * 40)
        before = self._repo_snapshot(source)

        result_file = self.tmp / "pty-result-neg.json"
        runner = self.tmp / "run_pty_neg.py"
        runner.write_text(
            "import json, time\n"
            "from workro.engine_checkout import EngineCheckoutRefused, prepare_engine_checkout\n"
            "started = time.monotonic()\n"
            "try:\n"
            f"    prepare_engine_checkout(config_dir={str(self.cfg_dir)!r})\n"
            "    out = {'ok': True, 'elapsed': time.monotonic() - started}\n"
            "except EngineCheckoutRefused as exc:\n"
            "    out = {'ok': False, 'reason': exc.reason, 'detail': exc.detail, 'elapsed': time.monotonic() - started}\n"
            f"with open({str(result_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(out, fh)\n",
            encoding="utf-8",
        )

        rc, pty_output, elapsed = self._run_under_controlling_pty(
            runner,
            env_override={
                "DISPLAY": ":0",
                "SSH_ASKPASS": str(askpass_script),
                "SSH_ASKPASS_REQUIRE": "force",
                "GIT_TERMINAL_PROMPT": "1",
            },
            timeout_seconds=15.0,
        )
        self.assertEqual(rc, 0, pty_output)
        self.assertEqual(pty_output, "")
        self.assertLess(elapsed, 15.0)
        self.assertFalse(askpass_marker.exists())

        result = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "engine_commit_not_found")
        self.assertEqual(result["detail"], "git fetch from origin failed")
        self.assertNotIn("TimeoutExpired", result["detail"])
        self.assertNotIn("127.0.0.1", result["detail"])
        self.assertNotIn(planted_ssh_path, result["detail"])
        self.assertNotIn("Host key verification failed", result["detail"])

        probe = json.loads(probe_log.read_text(encoding="utf-8"))
        self.assertTrue(probe["called"])
        self.assertFalse(probe["tty_opened"])
        self.assertEqual(probe["tty_errno"], errno.ENXIO)
        self.assertFalse(probe["stdin_isatty"])
        self.assertEqual(probe["git_terminal_prompt"], "0")
        self.assertEqual(probe["ssh_askpass_require"], "never")
        self.assertIsNone(probe["ssh_askpass"])
        self.assertIsNone(probe["display"])
        self.assertEqual(self._repo_snapshot(source), before)

    def test_ssh_configured_command_fetches_non_interactively_without_creating_origin_head(self) -> None:
        origin, source, _ = self._make_origin_and_source("origin-ssh-ok", "source-ssh-ok")
        _git(source, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        (origin / "bin" / "marker.txt").write_text("ssh-fetched-v2\n", encoding="utf-8")
        target_commit = _commit_all(origin, "ssh-fetched-v2")

        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        assert real_git is not None

        probe_log = self.tmp / "ssh-ok-probe.json"
        ssh_ok = self.tmp / "ssh_upload_pack.py"
        ssh_ok.write_text(
            "import json, os\n"
            f"LOG = {str(probe_log)!r}\n"
            f"REAL_GIT = {real_git!r}\n"
            f"ORIGIN = {str(origin)!r}\n"
            "tty_opened = True\n"
            "try:\n"
            "    fd = os.open('/dev/tty', os.O_RDWR)\n"
            "    os.close(fd)\n"
            "except OSError:\n"
            "    tty_opened = False\n"
            "with open(LOG, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'called': True, 'tty_opened': tty_opened}, fh)\n"
            "os.execv(REAL_GIT, [REAL_GIT, 'upload-pack', ORIGIN])\n",
            encoding="utf-8",
        )
        _git(source, "remote", "set-url", "origin", "ssh://127.0.0.1/planted-ssh-ok")
        _git(
            source,
            "config",
            "core.sshCommand",
            f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(ssh_ok))}",
        )

        _write_pointer(self.deploy_root, target_commit)
        before = self._repo_snapshot(source)
        self.assertNotIn("refs/remotes/origin/HEAD", str(before["refs"]))

        result_file = self.tmp / "pty-result-ok.json"
        runner = self.tmp / "run_pty_ok.py"
        runner.write_text(
            "import json\n"
            "from workro.engine_checkout import prepare_engine_checkout\n"
            f"info = prepare_engine_checkout(config_dir={str(self.cfg_dir)!r})\n"
            f"with open({str(result_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    json.dump(info.to_dict(), fh)\n",
            encoding="utf-8",
        )

        rc, pty_output, _ = self._run_under_controlling_pty(runner, timeout_seconds=30.0)
        self.assertEqual(rc, 0, pty_output)
        self.assertEqual(pty_output, "")

        payload = json.loads(result_file.read_text(encoding="utf-8"))
        checkout = Path(payload["checkout"])
        self.assertEqual(payload["commit"], target_commit)
        self.assertFalse(payload["reused"])
        self.assertEqual(engine_pin.tree_commit(checkout), target_commit)
        self.assertEqual((checkout / "bin" / "marker.txt").read_text(encoding="utf-8"), "ssh-fetched-v2\n")

        probe = json.loads(probe_log.read_text(encoding="utf-8"))
        self.assertTrue(probe["called"])
        self.assertFalse(probe["tty_opened"])
        self.assertEqual(self._repo_snapshot(source), before)


if __name__ == "__main__":
    unittest.main()
