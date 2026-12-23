"""Acceptance tests for src/workro/engine_checkout.py (synthetic git repos only, no skips)."""
from __future__ import annotations

import ast
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
