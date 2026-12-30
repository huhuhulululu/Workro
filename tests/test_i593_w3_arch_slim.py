"""Regression and unit tests for Card W3-1 architecture slimming.

Covers:
1. Zero-dependency ``workro.sys_io`` helpers (atomic write + fsync/dir_fsync, O_NOFOLLOW regular read, process-group reaping).
2. ``workro.readings`` fsync cache write + ``ops_config.sensitive_string_reason`` parity + zero circular imports.
3. ``workro.exec_local_report.record_worker_report`` native ``empty_diff`` guard + removal of ``_EmptyDiffLedger`` proxy + ``exec_local_support`` import cleanup.
4. ``workro.verify_suggest`` extraction, pure Python 3.9 TOML parser, dead helper removal, snapshot-bound ``PYTHONPATH=src`` enforcement, default-on local PATH check with explicit cloud-placement opt-out, deduplicated ``emit_task_specs`` DAG check, and ``intake_split`` polyglot ``Verify: auto``.
"""

from __future__ import annotations

import ast
import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from workro import exec_local, exec_local_report, exec_local_support, intake_split, plan_check, readings, sys_io, verify_suggest
from workro.ledger import Ledger
from workro.scheduler_graph import GraphError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Workro",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_NAME": "Workro",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }


def _make_git_repo(root: Path, name: str, files: dict[str, str]) -> tuple[Path, str, dict[str, str]]:
    home = root / f"home-{name}"
    home.mkdir(parents=True, exist_ok=True)
    env = _git_env(home)
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True, capture_output=True, text=True)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env, check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"], env=env, check=True, capture_output=True, text=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], env=env, check=True, capture_output=True, text=True).stdout.strip()
    return repo, sha, env


class SysIoTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-sysio-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_sys_io_has_zero_internal_workro_imports(self) -> None:
        tree = ast.parse((REPO_ROOT / "src" / "workro" / "sys_io.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name == "workro" or alias.name.startswith("workro."), alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "sys_io must not use relative imports")
                mod = node.module or ""
                self.assertFalse(mod == "workro" or mod.startswith("workro."), mod)

    def test_atomic_write_text_and_bytes_fsync_mode_and_dir_fsync(self) -> None:
        target = self.root / "nested" / "state.json"
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            real_fsync(fd)

        with mock.patch("workro.sys_io.os.fsync", side_effect=spy_fsync):
            sys_io.atomic_write_text(target, '{"ok":true}\n', mode=0o600, dir_fsync=True)

        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok":true}\n')
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertGreaterEqual(len(fsync_calls), 2)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_atomic_write_cleans_temp_file_on_replace_failure(self) -> None:
        target = self.root / "existing.txt"
        sys_io.atomic_write_text(target, "before\n")
        with mock.patch("workro.sys_io.os.replace", side_effect=OSError(errno.EIO, "simulated replace failure")):
            with self.assertRaises(OSError):
                sys_io.atomic_write_text(target, "after\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_read_regular_nofollow_rejects_symlink_dir_fifo_and_oversize(self) -> None:
        real = self.root / "data.bin"
        real.write_bytes(b"0123456789")
        self.assertEqual(sys_io.read_regular_nofollow(real, max_bytes=10), b"0123456789")

        with self.assertRaises(OSError) as big_ctx:
            sys_io.read_regular_nofollow(real, max_bytes=9)
        self.assertEqual(big_ctx.exception.errno, errno.EFBIG)

        link = self.root / "link.bin"
        link.symlink_to(real)
        with self.assertRaises(OSError):
            sys_io.read_regular_nofollow(link)

        sub = self.root / "subdir"
        sub.mkdir()
        with self.assertRaises(OSError):
            sys_io.read_regular_nofollow(sub)

        fifo = self.root / "pipe.fifo"
        os.mkfifo(fifo)
        with self.assertRaises(OSError) as fifo_ctx:
            sys_io.read_regular_nofollow(fifo)
        self.assertEqual(fifo_ctx.exception.errno, errno.EINVAL)

    def test_reap_process_group_terminates_and_escalates_sigkill(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        pgid = proc.pid
        self.assertTrue(sys_io.reap_process_group(proc, term_grace_s=1.0, kill_grace_s=0.5))
        with self.assertRaises(ProcessLookupError):
            os.killpg(pgid, 0)

        # Child ignoring SIGTERM must be reaped via SIGKILL escalation.
        stubborn = subprocess.Popen(
            [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert stubborn.stdout is not None
        self.assertEqual(stubborn.stdout.readline().strip(), b"ready")
        stubborn.stdout.close()
        stubborn_pgid = stubborn.pid
        self.assertTrue(sys_io.reap_process_group(stubborn, term_grace_s=0.05, kill_grace_s=1.0))
        with self.assertRaises(ProcessLookupError):
            os.killpg(stubborn_pgid, 0)


class ReadingsSlimTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-readings-slim-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_zero_circular_imports_across_import_orders(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
        for stmt in (
            "import workro.readings, workro.ops_config, workro.route",
            "import workro.route, workro.readings, workro.ops_config",
            "import workro.ops_config, workro.readings, workro.route",
            "import workro.keyallow, workro.readings, workro.ops_config",
        ):
            with self.subTest(stmt=stmt):
                res = subprocess.run([sys.executable, "-c", stmt], env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_redaction_delegates_to_ops_config_sensitive_string_reason(self) -> None:
        gho_tok = "gho" + "_" + "AbCdEf1234567890"
        bearer_tok = "Bearer " + "SyntheticTokenValue9988"
        api_kv = "api" + "_key=SyntheticVal9988"
        priv_host = "worker01." + "internal"
        high_ent = "".join(("aB3dE6gH", "9jK2mN5p", "Q8rS1tU4", "vW7xY0zC"))

        for secret in (gho_tok, bearer_tok, api_kv, priv_host, high_ent):
            with self.subTest(handle=secret):
                sanitized = readings._sanitize_handle(secret)
                self.assertTrue(sanitized.startswith("acct-"), sanitized)
                self.assertNotIn(secret, sanitized)

        self.assertEqual(readings._sanitize_handle("acct-alpha1"), "acct-alpha1")

        rows = readings._build_key_allow(
            [],
            is_fresh=True,
            key_allow_provider=lambda _a: [
                {"key": gho_tok, "account": priv_host, "model": api_kv, "allowed": True, "why": "ok"},
                {"key": "key-ok", "account": "acct-ok", "model": bearer_tok, "allowed": True, "why": "ok"},
                {"key": "key-ok", "account": "acct-ok", "model": high_ent, "allowed": True, "why": "ok"},
                {"key": "key-ok", "account": "acct-ok", "model": "gpt-5.4", "allowed": True, "why": "ok"},
            ],
        )
        self.assertEqual([r["model"] for r in rows], ["*", "*", "*", "gpt-5.4"])
        self.assertTrue(rows[0]["key"].startswith("acct-"))
        self.assertTrue(rows[0]["account"].startswith("acct-"))

    def test_redaction_preserves_legacy_sk_underscore_in_capacity_and_key_allow(self) -> None:
        sk_under = "sk_" + "0123456789abcdef" * 2
        short_sk_dash = "sk-" + "abcdef"
        short_ibk = "ibk_" + "123456"
        short_ghp = "ghp_" + "123456"
        short_akia = "AK" + "IA" + "12345678"
        short_jwt = "eyJ" + "abcdefgh"
        short_xoxb = "xoxb-" + "123456"

        for secret in (sk_under, short_sk_dash, short_ibk, short_ghp, short_akia, short_jwt, short_xoxb):
            with self.subTest(secret=secret):
                sanitized = readings._sanitize_handle(secret)
                self.assertTrue(sanitized.startswith("acct-"), sanitized)
                self.assertNotIn(secret, sanitized)

        # Capacity parser must redact sk_ account handle rather than emitting it unchanged.
        cap_text = "\n".join((
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）",
            "通道       账户      关键窗口剩余                                   状态     重置/恢复             来源",
            f"codex    {sk_under}    5 hours 100% · 7 days 23%                可用     12-09T22:47Z      实测/remote",
        ))
        now = datetime(2026, 12, 9, 17, 48, tzinfo=timezone.utc)
        cap_rows = readings.parse_capacity_summary(cap_text, now=now)
        self.assertEqual(len(cap_rows), 1)
        self.assertTrue(cap_rows[0]["account"].startswith("acct-"), cap_rows[0]["account"])
        self.assertNotIn(sk_under, cap_rows[0]["account"])

        # _build_key_allow must redact sk_ across key, account, and model fields.
        ka_rows = readings._build_key_allow(
            [],
            is_fresh=True,
            key_allow_provider=lambda _a: [
                {"key": sk_under, "account": sk_under, "model": sk_under, "allowed": True, "why": "ok"},
            ],
        )
        self.assertEqual(len(ka_rows), 1)
        self.assertTrue(ka_rows[0]["key"].startswith("acct-"), ka_rows[0]["key"])
        self.assertNotIn(sk_under, ka_rows[0]["key"])
        self.assertTrue(ka_rows[0]["account"].startswith("acct-"), ka_rows[0]["account"])
        self.assertNotIn(sk_under, ka_rows[0]["account"])
        self.assertEqual(ka_rows[0]["model"], "*")

    def test_remote_load_cache_uses_fsync_and_rejects_symlink_on_read(self) -> None:
        cache_file = self.root / "remote-load.json"
        now_dt = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        reading = {
            "host": readings.REMOTE_LOAD_HOST,
            "state": "ok",
            "load_1m": 1.25,
            "taken_at": "2026-12-30T11:59:50Z",
            "reason": None,
        }

        fsync_called = False
        real_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            nonlocal fsync_called
            fsync_called = True
            real_fsync(fd)

        with mock.patch("workro.sys_io.os.fsync", side_effect=spy_fsync):
            readings._write_remote_load_cache(cache_file, "host-a", reading)

        self.assertTrue(fsync_called)
        self.assertEqual(stat.S_IMODE(cache_file.stat().st_mode), 0o600)
        loaded = readings._read_remote_load_cache(cache_file, "host-a", now_dt, 60.0)
        self.assertEqual(loaded, reading)

        sym_cache = self.root / "remote-load-link.json"
        sym_cache.symlink_to(cache_file)
        self.assertIsNone(readings._read_remote_load_cache(sym_cache, "host-a", now_dt, 60.0))


class ExecLocalSlimTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-exec-slim-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_empty_diff_proxy_removed_and_unused_support_imports_pruned(self) -> None:
        self.assertFalse(hasattr(exec_local, "_EmptyDiffLedger"))
        self.assertFalse(hasattr(exec_local, "_orig_record_worker_report"))
        for removed in (
            "reservation_counts",
            "reservation_heartbeat",
            "reservation_lock_path",
            "reservation_registry_path",
            "release_reservation",
        ):
            self.assertFalse(hasattr(exec_local_support, removed), removed)

    def test_direct_exec_local_report_enforces_empty_diff_without_proxy(self) -> None:
        repo, base_sha, env = _make_git_repo(self.root, "wt", {"src/a.py": "V = 1\n"})
        state_dir = self.root / "state"
        state_dir.mkdir(mode=0o700)
        ledger = Ledger(str(state_dir))
        dispatch_id = "disp-direct-empty-1"
        ledger.append({
            "type": "submit",
            "node": "n1",
            "attempt": 1,
            "lane": "codex-local",
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "medium",
            "account": "acct-1",
            "family": "openai",
            "node_type": "implement",
            "placement": "local",
            "sample_ref": dispatch_id,
            "sha": base_sha,
            "state": "submitted",
            "status": "submitted",
            "timestamp": 1700000000.0,
        })
        execution = exec_local.ExecutionResult(
            status="submitted",
            lane="codex-local",
            node_id="n1",
            task_id="t1",
            attempt_id=1,
            node_type="implement",
            agent="codex",
            model="gpt-5.4",
            effort="medium",
            account_handle="acct-1",
            family="openai",
            submitted=True,
            retryable=False,
            slot_kept=True,
            dispatch_id=dispatch_id,
            worktree_path=str(repo),
            base_sha=base_sha,
        )

        def fake_runner(argv, *, cwd=None, env=None, timeout=None):
            if argv[0] == "orca":
                return exec_local.CommandResult(0, '{"ok": true}', "")
            proc = subprocess.run(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)

        # Call exec_local_report.record_worker_report DIRECTLY (bypassing exec_local).
        with mock.patch("workro.gateway_usage.record_seat_usage"):
            res = exec_local_report.record_worker_report(
                execution,
                {"dispatch_id": dispatch_id, "exit_code": 0},
                ledger=ledger,
                runner=fake_runner,
                exec_config=exec_local.LocalExecConfig(orca_cmd="orca", git_cmd="git", repos={}),
                now=1700000010.0,
            )

        self.assertEqual((res.status, res.reason, res.exit_code, res.slot_kept), ("failed", "empty_diff", 1, False))
        events = ledger.read_events()
        receipt = next(ev for ev in events if ev.get("type") == "receipt")
        self.assertEqual((receipt["status"], receipt["reason"], receipt["exit_code"]), ("failed", "empty_diff", 1))

    def test_read_orca_oauth_pending_rejects_symlink_via_sys_io(self) -> None:
        cfg = self.root / "cfg"
        cfg.mkdir(mode=0o700)
        real = self.root / "outside.json"
        real.write_text('{"dispatch_id": "d1"}\n', encoding="utf-8")
        (cfg / ".orca-oauth-pending.json").symlink_to(real)
        state, doc = exec_local._read_orca_oauth_pending(cfg)
        self.assertEqual((state, doc), ("invalid", None))


class PlanCheckAndVerifySuggestSlimTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-plan-slim-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def test_verify_suggest_extracted_and_dead_functions_deleted(self) -> None:
        self.assertIs(plan_check.suggest_targeted_verify, verify_suggest.suggest_targeted_verify)
        self.assertIs(plan_check.check_verify_commands, verify_suggest.check_verify_commands)
        self.assertIs(plan_check._parse_toml, verify_suggest._parse_toml)
        for dead in (
            "_verify_lacks_pythonpath_src",
            "_pytest_config_includes_pythonpath",
            "_git_base_pytest_has_pythonpath",
        ):
            self.assertFalse(hasattr(plan_check, dead), dead)
            self.assertFalse(hasattr(verify_suggest, dead), dead)

    def test_parse_toml_uses_pure_py39_stdlib_without_tomllib(self) -> None:
        tree = ast.parse((REPO_ROOT / "src" / "workro" / "verify_suggest.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".")[0], "tomllib")
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotEqual(node.module.split(".")[0], "tomllib")
        self.assertFalse(hasattr(verify_suggest, "_tomllib"))

        sample = '\ufeff[build-system]\nrequires = ["setuptools>=68"]\nbuild-backend = "setuptools.build_meta"\n\n[tool.pytest.ini_options]\npythonpath = ["src"]\n'
        parsed = verify_suggest._parse_toml(sample)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["build-system"]["requires"], ["setuptools>=68"])
        self.assertEqual(parsed["tool"]["pytest"]["ini_options"]["pythonpath"], ["src"])
        self.assertIsNone(verify_suggest._parse_toml("[unterminated\n"))

    def test_check_verify_commands_requires_pythonpath_src_on_packaged_snapshots(self) -> None:
        # 1. PEP 517/518 [build-system] + src/ without explicit pythonpath still requires/suggests PYTHONPATH=src.
        repo_pep517, sha_pep517, env1 = _make_git_repo(
            self.root,
            "packaged-pep517",
            {
                "pyproject.toml": (
                    '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
                    '[project]\nname = "demo"\n[project.optional-dependencies]\ndev = ["pytest"]\n'
                ),
                "src/demo/__init__.py": "",
                "src/demo/mod.py": "VALUE = 1\n",
                "tests/test_demo.py": "import demo.mod\n",
            },
        )
        for cmd in (
            "pytest tests/test_demo.py",
            "python3 -m pytest -q",
            "python3 -B -m unittest tests.test_demo",
        ):
            with self.subTest(pep517_refused=cmd):
                with self.assertRaises(ValueError) as ctx:
                    plan_check.check_verify_commands(
                        (self.root / "ap.json", "0" * 64, [cmd]),
                        "git", str(repo_pep517), sha_pep517, env1,
                    )
                self.assertEqual(getattr(ctx.exception, "code", None), plan_check.VERIFY_MISSING_PYTHONPATH_SRC)

        pinned_ok = (
            self.root / "ap.json",
            "0" * 64,
            ["PYTHONPATH=src python3 -m pytest tests/test_demo.py", "PYTHONPATH=src python3 -B -m unittest tests.test_demo"],
        )
        self.assertIs(plan_check.check_verify_commands(pinned_ok, "git", str(repo_pep517), sha_pep517, env1), pinned_ok)
        self.assertEqual(
            verify_suggest.suggest_targeted_verify(["src/demo/mod.py"], repo_pep517),
            ["PYTHONPATH=src python3 -m pytest tests/test_demo.py"],
        )

        # 2. Explicit [tool.pytest.ini_options] pythonpath = ["src"] binds the pinned snapshot for pytest only.
        repo_pp, sha_pp, env2 = _make_git_repo(
            self.root,
            "packaged-pep517-pythonpath",
            {
                "pyproject.toml": (
                    '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
                    '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
                ),
                "src/demo/__init__.py": "",
                "src/demo/mod.py": "VALUE = 1\n",
                "tests/test_demo.py": "import demo.mod\n",
            },
        )
        pinned_pp = (self.root / "ap.json", "0" * 64, ["pytest tests/test_demo.py", "python3 -m pytest -q"])
        self.assertIs(plan_check.check_verify_commands(pinned_pp, "git", str(repo_pp), sha_pp, env2), pinned_pp)
        self.assertEqual(
            verify_suggest.suggest_targeted_verify(["src/demo/mod.py"], repo_pp),
            ["python3 -m pytest tests/test_demo.py"],
        )
        with self.assertRaises(ValueError) as ctx_u:
            plan_check.check_verify_commands(
                (self.root / "ap.json", "0" * 64, ["python3 -B -m unittest tests.test_demo"]),
                "git", str(repo_pp), sha_pp, env2,
            )
        self.assertEqual(getattr(ctx_u.exception, "code", None), plan_check.VERIFY_MISSING_PYTHONPATH_SRC)

        # 3. setup.py + src/ without explicit pytest pythonpath still requires PYTHONPATH=src.
        repo_setup, sha_setup, env3 = _make_git_repo(
            self.root,
            "packaged-setup",
            {"setup.py": "from setuptools import setup\nsetup(name='demo')\n", "src/demo/__init__.py": ""},
        )
        with self.assertRaises(ValueError) as ctx_s:
            plan_check.check_verify_commands(
                (self.root / "ap.json", "0" * 64, ["pytest -q"]),
                "git", str(repo_setup), sha_setup, env3,
            )
        self.assertEqual(getattr(ctx_s.exception, "code", None), plan_check.VERIFY_MISSING_PYTHONPATH_SRC)
        pinned_s_ok = (self.root / "ap.json", "0" * 64, ["PYTHONPATH=src pytest -q"])
        self.assertIs(plan_check.check_verify_commands(pinned_s_ok, "git", str(repo_setup), sha_setup, env3), pinned_s_ok)

        # 4. Bare src/ repo refuses bare pytest and venv pytest alike unless PYTHONPATH=src is set.
        repo_bare, sha_bare, env4 = _make_git_repo(
            self.root, "bare-src", {"src/demo/__init__.py": "", "tests/test_demo.py": "import demo\n"},
        )
        for cmd in (
            "pytest tests/test_demo.py",
            ".venv/bin/pytest tests/test_demo.py",
            "./venv/bin/python3 -m pytest -q",
        ):
            with self.subTest(bare_refused=cmd):
                with self.assertRaises(ValueError) as ctx_b:
                    plan_check.check_verify_commands(
                        (self.root / "ap.json", "0" * 64, [cmd]),
                        "git", str(repo_bare), sha_bare, env4,
                    )
                self.assertEqual(getattr(ctx_b.exception, "code", None), plan_check.VERIFY_MISSING_PYTHONPATH_SRC)
        pinned_venv_ok = (
            self.root / "ap.json",
            "0" * 64,
            ["PYTHONPATH=src .venv/bin/pytest tests/test_demo.py", "PYTHONPATH=src ./venv/bin/python3 -m pytest -q"],
        )
        self.assertIs(plan_check.check_verify_commands(pinned_venv_ok, "git", str(repo_bare), sha_bare, env4), pinned_venv_ok)

    def test_emit_shutil_which_default_on_with_cloud_opt_out_and_single_toposort(self) -> None:
        missing_prog = "workro_nonexistent_cloud_tool_xyz"

        def _plan(extra: dict[str, object], verify: list[str]) -> dict[str, object]:
            return {
                "tasks": [
                    {
                        "id": "t1",
                        "title": "Sample task",
                        "task_prompt": "Update allowed file.",
                        "allowed_files": ["src/a.py"],
                        "verify": verify,
                        "risk": "small",
                        "depends_on": [],
                        **extra,
                    }
                ]
            }

        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            # Explicit known cloud-only/non-local placement (or explicit local_only=False) skips host PATH check.
            for label, extra, kw in (
                ("cloud-host", {"data_level": "normal", "placement_constraint": "host:cursor_cloud"}, {}),
                ("cloud-agent", {"placement_constraint": "claude@claude_cloud"}, {}),
                ("explicit-non-local", {}, {"local_only": False}),
            ):
                with self.subTest(skip_case=label):
                    paths = plan_check.emit_task_specs(
                        _plan(extra, [f"{missing_prog} test"]),
                        self.root / f"out-skip-{label}",
                        **kw,
                    )
                    self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["verify"], [f"{missing_prog} test"])

            # Shell metacharacters are STILL rejected even for explicit cloud placements.
            with self.assertRaises(ValueError):
                plan_check.emit_task_specs(
                    _plan({"data_level": "normal", "placement_constraint": "host:cursor_cloud"}, [f"{missing_prog} | cat"]),
                    self.root / "out-shell",
                )

            # Default (unset / normal without non-local placement), local_only, unknown placement, and local_only=True
            # ALL enforce local PATH check (fail-closed).
            for label, extra, kw in (
                ("default-unset", {}, {}),
                ("normal-no-placement", {"data_level": "normal"}, {}),
                ("data_level-local_only", {"data_level": "local_only"}, {}),
                ("data_level-local_only-overrides-cloud", {"data_level": "local_only", "placement_constraint": "host:cursor_cloud"}, {}),
                ("data_level-local_only-overrides-kwarg", {"data_level": "local_only"}, {"local_only": False}),
                ("placement-local", {"placement_constraint": "host:local"}, {}),
                ("placement-local-overrides-kwarg", {"placement_constraint": "host:local"}, {"local_only": False}),
                ("placement-unknown", {"placement_constraint": "host:unknown_box"}, {}),
                ("kwarg-local_only", {"placement_constraint": "host:cursor_cloud"}, {"local_only": True}),
            ):
                with self.subTest(enforce_case=label):
                    with self.assertRaises(ValueError) as ctx:
                        plan_check.emit_task_specs(_plan(extra, [f"{missing_prog} test"]), self.root / f"out-{label}", **kw)
                    self.assertEqual(getattr(ctx.exception, "code", None), f"verify_program_missing:{missing_prog}")

        # Verify _toposort_waves_and_cycles runs only ONCE during emit_task_specs.
        dag_plan = {
            "tasks": [
                {"id": "t1", "title": "A", "task_prompt": "Do A.", "allowed_files": ["src/a.py"], "verify": ["true"], "risk": "small", "depends_on": []},
                {
                    "id": "t2",
                    "title": "B",
                    "task_prompt": "Do B.",
                    "allowed_files": ["src/b.py"],
                    "reads": ["src/a.py"],
                    "verify": ["true"],
                    "risk": "small",
                    "depends_on": [{"id": "t1", "evidence": {"kind": "file", "ref": "src/a.py"}}],
                },
            ]
        }
        with mock.patch.object(plan_check, "_toposort_waves_and_cycles", wraps=plan_check._toposort_waves_and_cycles) as spy:
            plan_check.emit_task_specs(dag_plan, self.root / "out-dag")
        self.assertEqual(spy.call_count, 1)

        # Cycles and overlaps still fail cleanly without writing files.
        cyc_plan = {
            "tasks": [
                {"id": "c1", "title": "A", "task_prompt": "Do A.", "allowed_files": ["src/a.py"], "verify": ["true"], "risk": "small", "depends_on": ["c2"]},
                {"id": "c2", "title": "B", "task_prompt": "Do B.", "allowed_files": ["src/b.py"], "verify": ["true"], "risk": "small", "depends_on": ["c1"]},
            ]
        }
        with self.assertRaises(GraphError):
            plan_check.emit_task_specs(cyc_plan, self.root / "out-cyc")
        self.assertFalse((self.root / "out-cyc").exists())

    def test_intake_split_check_order_verify_accepts_polyglot_auto_and_rejects_leak_scan_only(self) -> None:
        # Pytest checkout
        co_py = self.root / "co-pytest"
        (co_py / "app").mkdir(parents=True)
        (co_py / "tests").mkdir(parents=True)
        (co_py / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (co_py / "app" / "mod.py").write_text("X = 1\n", encoding="utf-8")
        (co_py / "tests" / "test_mod.py").write_text("import app.mod\n", encoding="utf-8")
        plan_py = {
            "tasks": [{
                "id": "order",
                "title": "Pytest task",
                "task_prompt": "Update app/mod.py.",
                "allowed_files": ["app/mod.py"],
                "verify": "auto",
                "risk": "small",
                "depends_on": [],
            }]
        }
        intake_split._check_plan(plan_py, str(co_py), auto_order=True)
        self.assertEqual(plan_py["tasks"][0]["verify"], ["python3 -m pytest tests/test_mod.py"])

        # Node checkout on explicit cloud placement
        co_node = self.root / "co-node"
        (co_node / "src").mkdir(parents=True)
        (co_node / "package.json").write_text(json.dumps({"name": "demo", "scripts": {"test": "vitest run"}}), encoding="utf-8")
        (co_node / "src" / "math.ts").write_text("export const x = 1;\n", encoding="utf-8")
        (co_node / "src" / "math.test.ts").write_text("export {};\n", encoding="utf-8")
        plan_node = {
            "tasks": [{
                "id": "order",
                "title": "Node task",
                "task_prompt": "Update src/math.ts.",
                "allowed_files": ["src/math.ts"],
                "verify": "auto",
                "placement_constraint": "host:cursor_cloud",
                "risk": "small",
                "depends_on": [],
            }]
        }
        intake_split._check_plan(plan_node, str(co_node), auto_order=True)
        self.assertTrue(any("vitest" in cmd for cmd in plan_node["tasks"][0]["verify"]))

        # Swift checkout on explicit cloud placement (works even without swift installed on Linux host!)
        co_swift = self.root / "co-swift"
        (co_swift / "Sources" / "Kit").mkdir(parents=True)
        (co_swift / "Tests" / "KitTests").mkdir(parents=True)
        (co_swift / "Package.swift").write_text('// swift-tools-version: 5.9\nlet p = Package(targets: [.testTarget(name: "KitTests")])\n', encoding="utf-8")
        (co_swift / "Sources" / "Kit" / "Engine.swift").write_text("struct Engine {}\n", encoding="utf-8")
        (co_swift / "Tests" / "KitTests" / "EngineTests.swift").write_text("import XCTest\nfinal class EngineTests: XCTestCase {}\n", encoding="utf-8")
        plan_swift = {
            "tasks": [{
                "id": "order",
                "title": "Swift task",
                "task_prompt": "Update Engine.swift.",
                "allowed_files": ["Sources/Kit/Engine.swift"],
                "verify": "auto",
                "placement_constraint": "host:cursor_cloud",
                "risk": "small",
                "depends_on": [],
            }]
        }
        intake_split._check_plan(plan_swift, str(co_swift), auto_order=True)
        self.assertEqual(plan_swift["tasks"][0]["verify"], ["swift test --filter EngineTests"])

        # Repo with ONLY leak_scan.py and no derived test command must still raise auto_verify_unavailable.
        co_only_leak = self.root / "co-only-leak"
        (co_only_leak / "scripts").mkdir(parents=True)
        (co_only_leak / "scripts" / "leak_scan.py").write_text("", encoding="utf-8")
        (co_only_leak / "src").mkdir(parents=True)
        (co_only_leak / "src" / "alone.py").write_text("X = 1\n", encoding="utf-8")
        plan_leak_only = {
            "tasks": [{
                "id": "order",
                "title": "No test task",
                "task_prompt": "Update src/alone.py.",
                "allowed_files": ["src/alone.py"],
                "verify": "auto",
                "risk": "small",
                "depends_on": [],
            }]
        }
        with self.assertRaises(intake_split.SplitRefused) as ref_ctx:
            intake_split._check_plan(plan_leak_only, str(co_only_leak), auto_order=True)
        self.assertEqual(ref_ctx.exception.kind, "auto_verify_unavailable")


if __name__ == "__main__":
    unittest.main()
