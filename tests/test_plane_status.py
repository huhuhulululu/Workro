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
            _event("submit", "loc-1", 1, node_type="implement", placement="local", lane="lane-w", status="submitted", state="submitted", sample_ref="loc-1"),
            _event("route", "loc-2", 2, node_type="implement", placement="local", lane="agy-local", reason="routed"),
            _event("submit", "loc-2", 3, node_type="implement", placement="agy-local", status="submitted", state="submitted", sample_ref="loc-2"),
            _event("submit", "re-1", 4, node_type="implement", placement="local", lane="lane-w", status="submitted", state="submitted", sample_ref="re-1"),
            _event("receipt", "re-1", 5, node_type="implement", status="completed", state="completed", exit_code=0, sample_ref="re-1"),
            _event("submit", "re-1", 6, attempt=2, fence=2, node_type="implement", placement="local", lane="lane-w", status="submitted", state="submitted", sample_ref="re-1b"),
            _event("submit", "cloud-1", 7, node_type="implement", placement="cursor_cloud", lane="paid", status="submitted", state="submitted", sample_ref="cloud-1"),
            _event("receipt", "cloud-1", 8, node_type="implement", status="completed", state="completed", exit_code=0, sample_ref="cloud-1"),
            _event("submit", "rem-1", 9, node_type="implement", placement="remote-a", lane="remote-lane", status="submitted", state="submitted", sample_ref="rem-1"),
            _event("receipt", "rem-1", 10, node_type="implement", status="backpressure", state="retryable_failed", exit_code=20, sample_ref="rem-1"),
            _event("submit", "rem-open", 11, node_type="implement", placement="remote-a", lane="remote-lane", status="submitted", state="submitted", sample_ref="rem-open"),
            _event("submit", "vm-1", 12, node_type="implement", placement="vm-host", lane="vm-lane", status="submitted", state="submitted", sample_ref="vm-1"),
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
        self.assertEqual(report["planes"]["remote"], {"inflight": 2, "cap": 5})
        self.assertEqual(report["planes"]["vm"], {"inflight": 1, "cap": 1})
        self.assertEqual(report["planes"]["cloud"], {"inflight": 0, "cap": 4})
        self.assertEqual(report["lanes"], {"agy-local": 1, "lane-w": 2, "remote-lane": 2, "vm-lane": 1})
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
        self.assertEqual(report["planes"]["remote"]["inflight"], 2)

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

    def test_matches_dispatch_when_release_fails_or_receipt_is_stale(self):
        from workro.bench_report import _load
        from workro.dispatch import count_inflight_dispatches_by_lane, count_inflight_dispatches_by_plane

        self._limits()
        Ledger(self.state).append_many([
            _event("route", "keep-local", 1, placement="local", lane="lane-keep", reason="routed"),
            _event("submit", "keep-local", 2, placement="local", lane="lane-keep", status="submitted", state="submitted", sample_ref="keep-1"),
            _event("receipt", "keep-local", 3, status="failed", state="failed", exit_code=1, sample_ref="keep-1"),
            _event("worker_release", "keep-local", 4, status="release_failed", state="release_pending", reason="worker_release_after_stop", sample_ref="keep-1"),
            _event("unknown_submitted", "keep-local", 5, status="unknown_submitted", state="unknown_submitted", reason="worker_release_after_stop", sample_ref="keep-1"),
            _event("route", "stay-cloud", 6, placement="agy_cloud", lane="agy-cloud", reason="routed"),
            _event("submit", "stay-cloud", 7, placement="agy_cloud", lane="agy-cloud", status="submitted", state="submitted", sample_ref="cloud-1"),
            _event("route", "stay-cloud", 8, placement="local", lane="local_orca_worker", reason="routed"),
            _event("route", "rogue-cloud", 9, placement="agy_cloud", lane="agy-cloud", reason="routed"),
            _event("submit", "rogue-cloud", 10, placement="agy_cloud", lane="agy-cloud", status="submitted", state="submitted", sample_ref="cloud-2"),
            _event("route", "rogue-cloud", 11, placement="local", lane="local_orca_worker", reason="routed"),
            _event("unknown_submitted", "rogue-cloud", 12, status="needs_you", state="unknown_submitted", reason="collect_timeout"),
            _event("route", "stale-fence", 13, placement="local", lane="lane-stale", reason="routed"),
            _event("submit", "stale-fence", 14, placement="local", lane="lane-stale", status="submitted", state="submitted", sample_ref="stale-1"),
            _event("receipt", "stale-fence", 15, fence=9, status="completed", state="completed", exit_code=0, sample_ref="stale-1"),
            _event("submit", "closed", 16, placement="local", lane="lane-closed", status="submitted", state="submitted", sample_ref="closed-1"),
            _event("receipt", "closed", 17, status="completed", state="completed", exit_code=0, sample_ref="closed-1"),
        ])
        events, _skipped = _load(os.path.join(self.state, "ledger.jsonl"))
        by_plane = count_inflight_dispatches_by_plane(events)
        by_lane = count_inflight_dispatches_by_lane(events)
        report = plane_status(self.state, self.config)
        self.assertEqual(
            {plane: report["planes"][plane]["inflight"] for plane in report["planes"]},
            {plane: by_plane.get(plane, 0) for plane in report["planes"]},
        )
        self.assertEqual(report["lanes"], {lane: by_lane[lane] for lane in sorted(by_lane)})
        self.assertEqual(report["planes"]["local"]["inflight"], 2)
        self.assertEqual(report["planes"]["cloud"]["inflight"], 2)
        self.assertEqual(report["lanes"]["lane-keep"], 1)
        self.assertEqual(report["lanes"]["agy-cloud"], 2)
        self.assertEqual(report["lanes"]["lane-stale"], 1)
        self.assertNotIn("local_orca_worker", report["lanes"])
        self.assertNotIn("lane-closed", report["lanes"])

    def test_list_attempt_does_not_abort(self):
        self._limits()
        path = os.path.join(self.state, "ledger.jsonl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "submit",
                "node": "bad-attempt",
                "timestamp": 1,
                "attempt": [],
                "fence": 1,
                "state": "submitted",
                "status": "submitted",
                "placement": "local",
                "lane": "lane-bad",
            }) + "\n")
        report = plane_status(self.state, self.config)
        self.assertEqual(report["planes"]["local"]["inflight"], 1)
        self.assertEqual(report["lanes"], {"lane-bad": 1})
        text = render_plane_status(self.state, self.config)
        self.assertIn("local: inflight=1 cap=2\n", text)

    def test_list_fence_on_route_does_not_hide_other_counts(self):
        from contextlib import redirect_stderr, redirect_stdout
        import io

        self._limits()
        path = os.path.join(self.state, "ledger.jsonl")
        rows = [
            _event("route", "keep-local", 1, placement="local", lane="lane-keep", reason="routed"),
            _event("submit", "keep-local", 2, placement="local", lane="lane-keep", status="submitted", state="submitted", sample_ref="keep-1"),
            {
                "type": "route",
                "node": "bad-fence",
                "timestamp": 3,
                "placement": "local",
                "lane": "lane-bad",
                "fence": [],
            },
            {
                "type": "route",
                "node": "bad-object",
                "timestamp": 4,
                "placement": "vm-host",
                "lane": "lane-object",
                "fence": {},
            },
            _event("submit", "stay-cloud", 5, placement="agy_cloud", lane="agy-cloud", status="submitted", state="submitted", sample_ref="cloud-1"),
        ]
        with open(path, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=True) + "\n")
        report = plane_status(self.state, self.config)
        self.assertEqual(report["planes"]["local"]["inflight"], 1)
        self.assertEqual(report["planes"]["cloud"]["inflight"], 1)
        self.assertEqual(report["lanes"]["lane-keep"], 1)
        self.assertEqual(report["lanes"]["agy-cloud"], 1)
        self.assertNotIn("lane-bad", report["lanes"])
        self.assertNotIn("lane-object", report["lanes"])
        self.assertEqual(report["planes"]["vm"]["inflight"], 0)
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--state-dir", self.state, "--config-dir", self.config, "--json"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue()), report)


if __name__ == "__main__":
    unittest.main()
