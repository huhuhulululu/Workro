"""bin/workro-run must run the workro CLI beside it, never one found earlier on PATH."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from tests import test_workro_run as driver_fixtures  # module import: keeps its TestCases out of this module

REPO_KEY = driver_fixtures.REPO_KEY

# Records that it ran, then exits non-zero so the driver stops right after its first workro call.
RECORDER = """#!{python}
import json, sys
with open({log!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"who": {who!r}, "argv": sys.argv[1:]}}) + "\\n")
print(json.dumps({{"error": "recorded"}}))
raise SystemExit(3)
"""


class SiblingWorkroPinTests(unittest.TestCase):
    def setUp(self) -> None:
        # Reuse the driver fixture: an isolated temporary checkout plus fake orca/git config.
        self.fx = driver_fixtures.WorkroRunDriverTests(methodName="runTest")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.sibling = self.fx.driver.parent / "workro"
        self.decoy_dir = self.fx.tmp / "decoy-bin"
        self.decoy_dir.mkdir()
        self.log = self.fx.tmp / "calls.jsonl"
        self._write(self.sibling, "sibling")
        self._write(self.decoy_dir / "workro", "decoy")

    def _write(self, path: Path, who: str) -> None:
        path.write_text(RECORDER.format(python=sys.executable, log=str(self.log), who=who), encoding="utf-8")
        path.chmod(0o755)

    def _run(self) -> subprocess.CompletedProcess[str]:
        fx = self.fx
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        # The decoy sits ahead of everything else on PATH, including the checkout's own bin directory.
        env["PATH"] = f"{self.decoy_dir}{os.pathsep}{fx.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(fx.home_dir)
        env["WORKRO_CONFIG_DIR"] = str(fx.cfg_dir)
        cmd = [sys.executable, "-B", str(fx.driver), "--task-file", str(fx.task_file), "--repo", REPO_KEY,
               "--allowed-file", "note.txt", "--verify", "true", "--data-level", "normal",
               "--title", "feat: sibling pin", "--state-dir", str(fx.state_dir), "--run-id", "pin",
               "--poll-interval", "0.01", "--timeout", "2"]
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=60)

    def _calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_runs_its_own_sibling_and_never_the_path_decoy(self) -> None:
        proc = self._run()
        calls = self._calls()
        self.assertTrue(calls, f"sibling workro was never run; stderr={proc.stderr}")
        self.assertEqual({c["who"] for c in calls}, {"sibling"}, proc.stderr)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(str(self.sibling), proc.stderr)

    def _assert_fails_closed(self) -> None:
        proc = self._run()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("sibling workro CLI missing or not executable", proc.stderr)
        self.assertIn(str(self.sibling), proc.stderr)
        self.assertEqual(self._calls(), [], "no workro may run when the sibling is unusable")
        self.assertFalse(self.fx.orca_log.exists(), "nothing may start when the sibling is unusable")
        self.assertFalse(self.fx.state_dir.exists(), "nothing may start when the sibling is unusable")

    def test_missing_sibling_fails_closed(self) -> None:
        self.sibling.unlink()
        self._assert_fails_closed()

    def test_non_executable_sibling_fails_closed(self) -> None:
        self.sibling.chmod(0o644)
        self._assert_fails_closed()


if __name__ == "__main__":
    unittest.main()
