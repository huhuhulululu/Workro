"""Synthetic ledger coverage for per-plane in-flight counts and caps."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from workro.ledger import Ledger, LedgerError
from workro.plane_status import main, plane_status, render_plane_status


def _event(kind, node, timestamp, **extra):
    row = {
        "type": kind,
        "node": node,
        "timestamp": timestamp,
        "attempt": extra.pop("attempt", 1),
        "fence": extra.pop("fence", 1),
    }
    row.update(extra)
    return row


def _snapshot(root):
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                found[os.path.relpath(full, root)] = ("link", os.readlink(full))
            else:
                with open(full, "rb") as handle:
                    found[os.path.relpath(full, root)] = ("file", handle.read())
    return found


class PlaneStatusTests(unittest.TestCase):
    def setUp(self):
        parent = str(Path(tempfile.gettempdir()).resolve())
        self._tmp = tempfile.TemporaryDirectory(dir=parent)
        self.root = os.path.realpath(self._tmp.name)
        self.state = os.path.join(self.root, "state")
        self.config = os.path.join(self.root, "config")
        os.makedirs(self.state)
        os.makedirs(self.config)
        home = os.path.join(self.root, "home")
        os.makedirs(home)
        self._env = patch.dict(
            os.environ, {"HOME": home, "WORKRO_CONFIG_DIR": self.config},
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _limits(self, caps=None, workers=(1, 2)):
        body = {
            "local_workers": {"value": [workers[0], workers[1]], "source": "fixture"},
            "plane_caps": {
                "value": dict(caps or {"local": workers[1], "remote": 5, "vm": 1, "cloud": 4}),
                "source": "fixture",
            },
        }
        with open(os.path.join(self.config, "limits.json"), "w", encoding="utf-8") as handle:
            json.dump(body, handle)

    def _open_mix(self):
        Ledger(self.state).append_many([
            _event("submit", "loc-1", 1, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("route", "loc-2", 2, node_type="implement", placement="local", lane="agy-local", reason="routed"),
            _event("submit", "loc-2", 3, node_type="implement", placement="agy-local", status="submitted"),
            _event("submit", "re-1", 4, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "re-1", 5, node_type="implement", status="completed", exit_code=0),
            _event("submit", "re-1", 6, attempt=2, fence=2, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("submit", "cloud-1", 7, node_type="implement", placement="cursor_cloud", lane="paid", status="submitted"),
            _event("receipt", "cloud-1", 8, node_type="implement", status="completed", exit_code=0),
            _event("submit", "rem-1", 9, node_type="implement", placement="remote-a", lane="remote-lane", status="submitted"),
            _event("receipt", "rem-1", 10, node_type="implement", status="backpressure", exit_code=20),
            _event("submit", "rem-open", 11, node_type="implement", placement="remote-a", lane="remote-lane", status="submitted"),
            _event("submit", "vm-1", 12, node_type="implement", placement="vm-host", lane="vm-lane", status="submitted"),
        ])

    def test_counts_open_submits_and_reads_caps(self):
        self._limits()
        self._open_mix()
        before = _snapshot(self.state)
        report = plane_status(self.state, self.config)
        text = render_plane_status(self.state, self.config)
        payload = json.loads(render_plane_status(self.state, self.config, as_json=True))
        self.assertEqual(_snapshot(self.state), before)
        self.assertEqual(report, payload)
        self.assertEqual(report["planes"]["local"], {"inflight": 3, "cap": 2})
        self.assertEqual(report["planes"]["remote"], {"inflight": 1, "cap": 5})
        self.assertEqual(report["planes"]["vm"], {"inflight": 1, "cap": 1})
        self.assertEqual(report["planes"]["cloud"], {"inflight": 0, "cap": 4})
        self.assertEqual(report["lanes"], {"agy-local": 1, "lane-w": 2, "remote-lane": 1, "vm-lane": 1})
        self.assertIn("local: inflight=3 cap=2\n", text)
        self.assertIn("cloud: inflight=0 cap=4\n", text)
        self.assertIn("lane: agy-local inflight=1\n", text)
        self.assertNotIn("cap=0", text)

    def test_missing_or_invalid_caps_are_unknown_not_zero(self):
        self._open_mix()
        missing = plane_status(self.state, os.path.join(self.root, "no-config"))
        self.assertTrue(all(row["cap"] == "unknown" for row in missing["planes"].values()))
        self.assertEqual(missing["planes"]["local"]["inflight"], 3)
        self.assertNotIn(0, (row["cap"] for row in missing["planes"].values()))
        bare = render_plane_status(self.state, os.path.join(self.root, "no-config"))
        self.assertIn("cap=unknown", bare)
        self.assertNotIn("cap=0", bare)
        self._limits(caps={"local": 9, "remote": 5, "vm": 1, "cloud": 4}, workers=(1, 2))
        invalid = plane_status(self.state, self.config)
        self.assertTrue(all(row["cap"] == "unknown" for row in invalid["planes"].values()))
        self.assertEqual(invalid["planes"]["vm"]["inflight"], 1)

    def test_symlink_config_dir_does_not_invent_a_zero_cap(self):
        self._limits()
        self._open_mix()
        link = os.path.join(self.root, "config-link")
        os.symlink(self.config, link)
        report = plane_status(self.state, link)
        self.assertTrue(all(row["cap"] == "unknown" for row in report["planes"].values()))
        self.assertEqual(report["planes"]["remote"]["inflight"], 1)

    def test_missing_state_dir_is_empty_and_creates_nothing(self):
        self._limits()
        missing = os.path.join(self.root, "absent")
        report = plane_status(missing, self.config)
        self.assertFalse(os.path.exists(missing))
        self.assertTrue(all(row["inflight"] == 0 for row in report["planes"].values()))
        self.assertEqual(report["lanes"], {})
        self.assertEqual(report["planes"]["local"]["cap"], 2)

    def test_cli_refuses_git_work_tree_and_json_matches(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io

        self._limits()
        self._open_mix()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--state-dir", self.state, "--config-dir", self.config, "--json"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue()), plane_status(self.state, self.config))
        plain, plain_err = io.StringIO(), io.StringIO()
        with redirect_stdout(plain), redirect_stderr(plain_err):
            plain_code = main(["--state-dir", self.state, "--config-dir", self.config])
        self.assertEqual(plain_code, 0, plain_err.getvalue())
        self.assertEqual(plain.getvalue(), render_plane_status(self.state, self.config))
        repo = str(Path(__file__).resolve().parents[1])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            refused = main(["--state-dir", repo, "--config-dir", self.config])
        self.assertEqual(refused, 2)
        with self.assertRaises(LedgerError):
            plane_status(repo, self.config)

    def test_module_entrypoint(self):
        self._limits()
        self._open_mix()
        exe = sys.executable or "/usr/bin/python3"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        env["HOME"] = os.environ["HOME"]
        proc = subprocess.run(
            [exe, "-m", "workro.plane_status", "--state-dir", self.state, "--config-dir", self.config, "--json"],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), plane_status(self.state, self.config))


if __name__ == "__main__":
    unittest.main()
