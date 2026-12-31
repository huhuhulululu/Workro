"""Regression tests for Item 593 Wave 9 Card W9-3 (ship_hosted split & sys_io atomic writes)."""
from __future__ import annotations

import ast
import errno
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workro import ship, ship_hosted, sys_io  # noqa: E402

MAX_POST_SPLIT_SHIP_LOC = 1000
SAMPLE_SHA = "a" * 40
OTHER_SHA = "b" * 40
THIRD_SHA = "c" * 40


def _stdlib_module_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if not names:
        names = {
            "__future__", "contextlib", "dataclasses", "datetime", "json",
            "math", "os", "pathlib", "re", "subprocess", "sys", "tempfile",
            "time", "typing",
        }
    return names


class TestShipSplitStructure(unittest.TestCase):
    def test_import_order_independence_and_standalone_import(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        orders = (
            ("workro.ship_hosted", "workro.ship"),
            ("workro.ship", "workro.ship_hosted"),
        )
        for order in orders:
            with self.subTest(order=order):
                code = "; ".join(f"import {mod}" for mod in order)
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"Order {order} failed: {proc.stderr}")

        standalone_code = (
            "import sys, workro.ship_hosted; "
            "assert 'workro.ship' not in sys.modules, "
            "'standalone import of ship_hosted must not eagerly load workro.ship'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", standalone_code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Standalone ship_hosted failed: {proc.stderr}")

    def test_ship_hosted_is_py39_stdlib_only_and_acyclic(self) -> None:
        stdlib_names = _stdlib_module_names()
        path = SRC_DIR / "workro" / "ship_hosted.py"
        self.assertTrue(path.is_file(), f"missing {path}")
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))

        has_future = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )
        self.assertTrue(has_future, "ship_hosted.py missing from __future__ import annotations")

        third_party = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top != "workro" and top not in stdlib_names:
                        third_party.append(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top != "workro" and top not in stdlib_names:
                    third_party.append(node.module)
        self.assertEqual(third_party, [], f"Non-stdlib imports in ship_hosted.py: {third_party}")

        # Top-level imports must not touch ship, batch_proof, or ship_batch.
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                imported = {node.module} | {alias.name for alias in node.names}
                for forbidden in ("ship", "batch_proof", "ship_batch"):
                    self.assertNotIn(forbidden, imported, f"cyclic top-level import of {forbidden}")

    def test_reexported_symbols_point_to_canonical_ship_hosted(self) -> None:
        callables_and_types = (
            "Refused",
            "GateFailed",
            "CommandFailed",
            "ReadFailed",
            "require",
            "sha",
            "read_text",
            "public_field",
            "command",
            "failure_kind",
            "graphql_kind",
            "graphql_errors",
            "read_command",
            "wait_for",
            "Snapshot",
            "Hosted",
            "check_gate",
            "Landing",
            "is_batch",
            "find_landing",
            "refuse_landed",
        )
        for name in callables_and_types:
            with self.subTest(symbol=name):
                canonical = getattr(ship_hosted, name)
                facade = getattr(ship, name)
                self.assertIs(facade, canonical)
                self.assertEqual(canonical.__module__, "workro.ship_hosted")

        for name in ship_hosted.__all__:
            with self.subTest(exported=name):
                self.assertTrue(hasattr(ship, name), f"workro.ship missing re-export {name}")
                self.assertIs(getattr(ship, name), getattr(ship_hosted, name))

    def test_ship_line_count_regression_guard(self) -> None:
        ship_path = SRC_DIR / "workro" / "ship.py"
        ship_lines = ship_path.read_text(encoding="utf-8").splitlines()
        self.assertLess(
            len(ship_lines),
            MAX_POST_SPLIT_SHIP_LOC,
            f"Expected ship.py < {MAX_POST_SPLIT_SHIP_LOC} LOC, got {len(ship_lines)}",
        )
        tree = ast.parse("\n".join(ship_lines), filename=str(ship_path))
        top_defs = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        for moved in (
            "Snapshot",
            "Hosted",
            "Landing",
            "find_landing",
            "refuse_landed",
            "is_batch",
            "command",
            "read_command",
            "failure_kind",
            "graphql_kind",
            "graphql_errors",
            "wait_for",
            "check_gate",
        ):
            self.assertNotIn(moved, top_defs, f"{moved} should be defined in ship_hosted.py, not ship.py")


class TestShipHostedMonkeypatchParity(unittest.TestCase):
    def test_subprocess_and_read_command_patches_on_ship_take_effect_in_ship_hosted(self) -> None:
        seen = []

        class FakeSubprocess:
            DEVNULL = subprocess.DEVNULL
            TimeoutExpired = subprocess.TimeoutExpired

            @staticmethod
            def run(argv, **kwargs):
                seen.append((argv, kwargs.get("timeout")))
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'{"ok":true}', stderr=b"")

        with patch.object(ship, "subprocess", FakeSubprocess):
            out = ship_hosted.command(["echo", "hi"], "cmd_failed", env={}, timeout=17)
            out2 = ship_hosted.read_command(["echo", "read"], "read_failed", env={}, timeout=23)
        self.assertEqual((out, out2), ('{"ok":true}', '{"ok":true}'))
        self.assertEqual(seen, [(["echo", "hi"], 17), (["echo", "read"], 23)])

        hosted = ship_hosted.Hosted("acme/demo")
        hosted.interval = 0.0
        with patch.object(ship, "read_command", return_value='{"ref":"refs/heads/main","object":{"type":"commit","sha":"' + SAMPLE_SHA + '"}}') as patched_read:
            got = hosted.main_sha()
        self.assertEqual(got, SAMPLE_SHA)
        patched_read.assert_called_once()

    def test_time_timeout_and_constant_patches_on_ship_take_effect_in_ship_hosted(self) -> None:
        class FakeClock:
            def __init__(self) -> None:
                self.now = 100.0
                self.sleeps: list[float] = []

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.sleeps.append(seconds)
                self.now += seconds

        clock = FakeClock()
        attempts = [0]

        def probe():
            attempts[0] += 1
            return "ready" if attempts[0] >= 2 else None

        with patch.object(ship, "time", clock):
            result = ship_hosted.wait_for(probe, deadline=110.0, interval=2.5, reason="timed_out")
        self.assertEqual(result, "ready")
        self.assertEqual(clock.sleeps, [2.5])

        hosted = ship_hosted.Hosted("acme/demo")
        seen_timeouts: list[float] = []
        with patch.object(ship, "READ_TIMEOUT", 19):
            hosted.repeat(lambda timeout: seen_timeouts.append(timeout) or "ok")
        self.assertEqual(seen_timeouts, [19])

        sent_bodies: list[dict] = []

        def fake_api(endpoint, body=None, **kwargs):
            sent_bodies.append(body)
            return {"context": body["context"], "state": body["state"]}

        with patch.object(ship, "CONTEXT", "custom/context"), patch.object(hosted, "api", side_effect=fake_api):
            hosted.status(SAMPLE_SHA, "success", "ok")
        self.assertEqual(sent_bodies, [{"context": "custom/context", "state": "success", "description": "ok"}])

    def test_find_landing_and_refuse_landed_honor_ship_patches(self) -> None:
        hosted = ship_hosted.Hosted("acme/demo")
        task = SimpleNamespace(head=SAMPLE_SHA)

        with patch.object(ship, "find_landing", return_value=None) as patched_find:
            ship_hosted.refuse_landed(hosted, "/unused", [task])
        patched_find.assert_called_once_with(hosted, "/unused", SAMPLE_SHA)

        with patch.object(ship, "find_landing", return_value=ship_hosted.Landing(batch=42, commit=OTHER_SHA)):
            with self.assertRaises(ship.Refused) as ctx:
                ship_hosted.refuse_landed(hosted, "/unused", [task])
        self.assertEqual(str(ctx.exception), ship.HEAD_LANDED)

        # Patching batch_proof on workro.ship is honored inside ship_hosted.find_landing.
        fake_chain = SimpleNamespace(start=OTHER_SHA, members=(SAMPLE_SHA,), tree=THIRD_SHA)
        fake_batch_proof = SimpleNamespace(read_chain=lambda *a, **kw: (fake_chain, None))
        batch_branch = ship.BATCH_PREFIX + THIRD_SHA
        batch_pr = {
            "number": 99,
            "merged": True,
            "merged_at": "2026-12-31T00:00:00Z",
            "head": {"sha": THIRD_SHA, "ref": batch_branch, "repo": {"full_name": "acme/demo"}},
            "base": {"ref": "main", "repo": {"full_name": "acme/demo"}},
            "merge_commit_sha": OTHER_SHA,
        }
        with patch.object(ship, "batch_proof", fake_batch_proof), \
                patch.object(hosted, "pages", return_value=[batch_pr]), \
                patch.object(hosted, "pull_info", return_value=batch_pr), \
                patch.object(hosted, "main_sha", return_value=OTHER_SHA), \
                patch.object(hosted, "verify_squash", return_value=OTHER_SHA):
            landing = ship_hosted.find_landing(hosted, "/unused", SAMPLE_SHA)
        self.assertEqual(landing, ship_hosted.Landing(batch=99, commit=OTHER_SHA))

    def test_direct_patch_on_ship_hosted_still_applies_when_ship_unpatched(self) -> None:
        hosted = ship_hosted.Hosted("acme/demo")
        seen_timeouts: list[float] = []
        with patch.object(ship_hosted, "READ_TIMEOUT", 11):
            hosted.repeat(lambda timeout: seen_timeouts.append(timeout) or "ok")
        self.assertEqual(seen_timeouts, [11])

        buf = io.StringIO()
        with patch.object(ship, "sys", SimpleNamespace(stderr=buf)):
            hosted._emit_stderr_once("workro-ship: synthetic_notice")
            hosted._emit_stderr_once("workro-ship: synthetic_notice")
        self.assertEqual(buf.getvalue(), "workro-ship: synthetic_notice\n")


class TestShipSaveFileSysIO(unittest.TestCase):
    def test_save_file_uses_sys_io_atomic_write_bytes_with_0600_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w9-3-") as tmp:
            root = Path(os.path.realpath(tmp))
            target = root / "ship-record.json"
            payload = json.dumps({"phase": "new"}).encode("utf-8")

            calls: list[tuple[Path, bytes, dict[str, object]]] = []
            real_write = sys_io.atomic_write_bytes

            def spy_write(dest, data, **kwargs):
                calls.append((Path(dest), bytes(data), dict(kwargs)))
                return real_write(dest, data, **kwargs)

            with patch.object(ship.sys_io, "atomic_write_bytes", side_effect=spy_write):
                ship.save_file(target, payload)

            self.assertEqual(len(calls), 1)
            dest, written, kwargs = calls[0]
            self.assertEqual(dest, target)
            self.assertEqual(written, payload)
            self.assertEqual(kwargs.get("mode"), 0o600)
            self.assertIs(kwargs.get("mkdir"), False)
            self.assertIs(kwargs.get("dir_fsync"), False)
            self.assertIs(kwargs.get("reject_symlink_dest"), True)
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

            outside = root / "outside.json"
            outside.write_bytes(b"original")
            link = root / "symlink-dest.json"
            link.symlink_to(outside)
            with self.assertRaises(OSError) as exc_ctx:
                ship.save_file(link, b"overwritten")
            self.assertEqual(exc_ctx.exception.errno, errno.ELOOP)
            self.assertEqual(outside.read_bytes(), b"original")

    def test_save_file_dir_fsync_failure_warns_best_effort_for_eio_and_einval(self) -> None:
        real_fsync = os.fsync
        with tempfile.TemporaryDirectory(prefix="workro-w9-3-") as tmp:
            root = Path(os.path.realpath(tmp))
            for code in (errno.EIO, errno.EINVAL):
                with self.subTest(code=code):
                    target = root / f"state-{code}.json"

                    def fail_dir_fsync(fd: int) -> None:
                        if stat.S_ISDIR(os.fstat(fd).st_mode):
                            raise OSError(code, "synthetic dir sync failure")
                        real_fsync(fd)

                    err = io.StringIO()
                    with patch.object(os, "fsync", side_effect=fail_dir_fsync), patch.object(sys, "stderr", err):
                        ship.save_file(target, b'{"ok":true}')

                    self.assertEqual(target.read_bytes(), b'{"ok":true}')
                    self.assertEqual(err.getvalue().splitlines(), ["workro-ship: state_folder_sync_failed"])


if __name__ == "__main__":
    unittest.main()
