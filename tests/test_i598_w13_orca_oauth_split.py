"""Regression tests for Wave 13 Card W13-3 (orca_remote_oauth split from orca_remote_exec)."""
from __future__ import annotations

import inspect
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from tests.synthetic_shapes import mail_address
except ModuleNotFoundError:
    from synthetic_shapes import mail_address  # type: ignore[no-redef]

from workro import orca_remote, orca_remote_exec, orca_remote_oauth, remote_dispatch  # noqa: E402

MAX_ORCA_REMOTE_EXEC_LOC = 1600
PRE_SPLIT_ORCA_REMOTE_EXEC_LOC = 2039

OAUTH_CALLABLE_SYMBOLS = (
    "_remote_orca_oauth_lock_path",
    "_remote_orca_oauth_select_lock",
    "_remote_orca_oauth_pending_path",
    "_read_remote_orca_oauth_pending",
    "_write_remote_orca_oauth_pending",
    "_clear_remote_orca_oauth_pending",
    "_remote_worker_start_is_bound",
    "_classify_remote_orca_worker_show",
    "_query_remote_orca_worker_show",
    "_wait_for_remote_orca_worker_bound",
    "_check_remote_orca_oauth_pending_before_select",
    "_finalize_remote_orca_oauth_codex_launch",
    "_resolve_remote_codex_oauth_account",
)

OAUTH_CONSTANT_SYMBOLS = (
    "_REMOTE_ORCA_WORKER_BOUND_STATES",
)

OAUTH_EXCEPTION_SYMBOLS = (
    "_RemoteOAuthLockTimeout",
)


def _py_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return env


class TestOrcaOAuthSplitW13(unittest.TestCase):
    def test_import_order_independence(self) -> None:
        env = _py_env()
        modules = (
            "workro.orca_remote_oauth",
            "workro.orca_remote_exec",
            "workro.remote_dispatch",
        )
        for order in itertools.permutations(modules):
            with self.subTest(order=order):
                script = "; ".join(f"import {name}" for name in order)
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Import order {order} failed: {proc.stderr}")

        with self.subTest(isolated="orca_remote_oauth"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys, workro.orca_remote_oauth as oro; "
                        "assert 'workro.remote_dispatch' not in sys.modules; "
                        "assert callable(oro._read_remote_orca_oauth_pending)"
                    ),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Isolated import failed: {proc.stderr}")

    def test_orca_remote_exec_shrunk_below_cap(self) -> None:
        ore_lines = (SRC_DIR / "workro" / "orca_remote_exec.py").read_text(encoding="utf-8").splitlines()
        oro_lines = (SRC_DIR / "workro" / "orca_remote_oauth.py").read_text(encoding="utf-8").splitlines()
        ore_loc = len(ore_lines)
        self.assertLess(
            ore_loc,
            MAX_ORCA_REMOTE_EXEC_LOC,
            f"Expected orca_remote_exec.py < {MAX_ORCA_REMOTE_EXEC_LOC} LOC (got {ore_loc})",
        )
        self.assertGreaterEqual(
            PRE_SPLIT_ORCA_REMOTE_EXEC_LOC - ore_loc,
            400,
            f"Expected orca_remote_exec.py to shrink materially (was ~{PRE_SPLIT_ORCA_REMOTE_EXEC_LOC}, now {ore_loc})",
        )
        self.assertGreaterEqual(len(oro_lines), 400, f"Expected nontrivial orca_remote_oauth.py (got {len(oro_lines)} LOC)")

    def test_moved_symbols_live_in_orca_remote_oauth_and_reexport_identity(self) -> None:
        oro_path = str(SRC_DIR / "workro" / "orca_remote_oauth.py")

        for name in OAUTH_EXCEPTION_SYMBOLS:
            with self.subTest(symbol=name):
                impl = getattr(orca_remote_oauth, name)
                re_ore = getattr(orca_remote_exec, name)
                re_rd = getattr(remote_dispatch, name)
                self.assertIs(re_ore, impl)
                self.assertIs(re_rd, impl)
                self.assertIs(re_rd, re_ore)

        for name in OAUTH_CALLABLE_SYMBOLS:
            with self.subTest(symbol=name):
                impl = getattr(orca_remote_oauth, name)
                re_ore = getattr(orca_remote_exec, name)
                re_rd = getattr(remote_dispatch, name)
                self.assertIs(re_ore, impl)
                self.assertIs(re_rd, impl)
                file_path = inspect.getfile(inspect.unwrap(impl))
                self.assertIn(oro_path, file_path)

        for name in OAUTH_CONSTANT_SYMBOLS:
            with self.subTest(constant=name):
                self.assertIs(getattr(orca_remote_exec, name), getattr(orca_remote_oauth, name))
                self.assertIs(getattr(remote_dispatch, name), getattr(orca_remote_oauth, name))

    def test_ore_attr_monkeypatch_facade_parity(self) -> None:
        cfg = orca_remote.OrcaRemoteConfig(
            enabled=True,
            environment="remote-a",
            command="/usr/bin/orca",
            agents=frozenset({"codex"}),
            repo_selector="repo",
            repo_selectors={"repo": "repo"},
            base=None,
            poll_interval_s=1.0,
            timeouts=orca_remote.OrcaTimeouts(),
            worker_identity=orca_remote.WorkerIdentity(
                name="Workro",
                email=mail_address("workro-bot", "example.invalid"),
            ),
        )

        sleeps: list[float] = []
        calls = {"n": 0}
        now_box = [100.0]

        def fake_mono() -> float:
            return now_box[0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(sec)
            now_box[0] += sec

        def fake_show(*_args, **_kwargs) -> str:
            calls["n"] += 1
            return "pending" if calls["n"] == 1 else "bound"

        with (
            patch.object(remote_dispatch, "_query_remote_orca_worker_show", side_effect=fake_show),
            patch.object(orca_remote_exec, "_query_remote_orca_worker_show", side_effect=fake_show),
            patch.object(remote_dispatch.time, "sleep", side_effect=fake_sleep),
            patch.object(remote_dispatch.time, "monotonic", side_effect=fake_mono),
        ):
            bound_oauth = orca_remote_oauth._wait_for_remote_orca_worker_bound(
                runner=None,
                orca_cfg=cfg,
                dispatch_id="ctx_abc123",
                timeout_s=5.0,
            )
            bound_ore = orca_remote_exec._wait_for_remote_orca_worker_bound(
                runner=None,
                orca_cfg=cfg,
                dispatch_id="ctx_abc123",
                timeout_s=5.0,
            )
        self.assertTrue(bound_oauth)
        self.assertTrue(bound_ore)
        self.assertGreaterEqual(calls["n"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            os.chmod(real_tmp, 0o700)
            target = real_tmp / "custom-pending.json"
            with (
                patch.object(remote_dispatch, "_remote_orca_oauth_pending_path", return_value=target) as rd_path_mock,
                patch.object(orca_remote_exec, "_remote_orca_oauth_pending_path", return_value=target) as ore_path_mock,
            ):
                state_rd, doc_rd = orca_remote_oauth._read_remote_orca_oauth_pending(real_tmp, "remote-a")
            self.assertEqual((state_rd, doc_rd), ("absent", None))
            rd_path_mock.assert_called_once_with(real_tmp, "remote-a")
            ore_path_mock.assert_not_called()

        sentinel = object()
        with patch.object(orca_remote_oauth, "_query_remote_orca_worker_show", new=sentinel):
            self.assertIs(orca_remote_oauth._ore_attr("_query_remote_orca_worker_show"), sentinel)

    def test_remote_oauth_pending_unconfirmed_guard_parity(self) -> None:
        cfg = orca_remote.OrcaRemoteConfig(
            enabled=True,
            environment="remote-a",
            command="/usr/bin/orca",
            agents=frozenset({"codex"}),
            repo_selector="repo",
            repo_selectors={"repo": "repo"},
            base=None,
            poll_interval_s=1.0,
            timeouts=orca_remote.OrcaTimeouts(),
            worker_identity=orca_remote.WorkerIdentity(
                name="Workro",
                email=mail_address("workro-bot", "example.invalid"),
            ),
            oauth_remote_accounts={},
        )
        handle = "acct-a1b2c3"
        with tempfile.TemporaryDirectory() as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            os.chmod(real_tmp, 0o700)
            orca_remote_oauth._write_remote_orca_oauth_pending(
                real_tmp,
                cfg.environment,
                dispatch_id="ctx_pending123",
                account_handle=handle,
                reason="remote_oauth_binding_unconfirmed",
                recorded_at=1.0,
            )
            mono = [10.0]

            def fake_monotonic() -> float:
                return mono[0]

            with patch.object(
                remote_dispatch,
                "_query_remote_orca_worker_show",
                return_value="pending",
            ) as show_mock:
                err = orca_remote_oauth._check_remote_orca_oauth_pending_before_select(
                    real_tmp,
                    cfg,
                    runner=None,
                    submit_deadline=20.0,
                    monotonic=fake_monotonic,
                )
            self.assertEqual(err, "remote_oauth_pending_unconfirmed")
            show_mock.assert_called_once()

            path = orca_remote_oauth._remote_orca_oauth_pending_path(real_tmp, cfg.environment)
            self.assertTrue(path.is_file())
            doc = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(doc["dispatch_id"], "ctx_pending123")

            with patch.object(
                remote_dispatch,
                "_query_remote_orca_worker_show",
                return_value="bound",
            ):
                cleared = orca_remote_oauth._check_remote_orca_oauth_pending_before_select(
                    real_tmp,
                    cfg,
                    runner=None,
                    submit_deadline=20.0,
                    monotonic=fake_monotonic,
                )
            self.assertIsNone(cleared)
            self.assertFalse(path.exists())

            orca_remote_oauth._write_remote_orca_oauth_pending(
                real_tmp,
                cfg.environment,
                dispatch_id=None,
                account_handle=handle,
                reason="remote_oauth_binding_unconfirmed",
                recorded_at=2.0,
            )
            err2 = orca_remote_oauth._check_remote_orca_oauth_pending_before_select(
                real_tmp,
                cfg,
                runner=None,
                submit_deadline=20.0,
                monotonic=fake_monotonic,
            )
            self.assertEqual(err2, "remote_oauth_pending_unconfirmed")


if __name__ == "__main__":
    unittest.main()