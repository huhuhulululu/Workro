"""W11-4: fail-closed remote worktree record save and leak_scan git/index scanning."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

from tests._helpers_remote_dispatch import FAKE_SCRIPT, RemoteDispatchAdapterBase, parse_fake_log
from tests.synthetic_shapes import mail_address
from workro import exec_local, remote_dispatch
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNER_PATH = REPO_ROOT / "scripts" / "leak_scan.py"


def _load_leak_scan_module():
    spec = importlib.util.spec_from_file_location("_leak_scan_i598", SCANNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RemoteWorktreeRecordSaveFailClosedTests(RemoteDispatchAdapterBase):
  """When worktree record persistence fails, reap immediately and refuse dispatch."""

  def test_save_record_none_reaps_child_and_refuses_before_submit(self) -> None:
    doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
    doc["remote_dispatch_by_lane"] = {
      "agy-cloud": {
        "script": str(FAKE_SCRIPT),
        "host": None,
        "worktree": str(self.repo_dir),
        "where": "cloud",
        "wait_timeout_s": 60,
      },
    }
    (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")

    ledger = Ledger(str(self.root / "state-record-fail"))
    rec = exec_local.DispatchRecord(
      node_id="n-rec-fail",
      task_id="t-rec-fail",
      attempt_id=1,
      lane="agy-cloud",
      agent="agy",
      model="gemini-2.5-pro",
      effort="high",
      account_handle="acct-a1",
      target_repo_key=self.REPO,
      base_sha=self.base_sha,
      owned_files=("src/app.py",),
      spec_text="Goal: record save fail-closed",
      node_type="implement",
      family="google",
      fence=1,
    )
    log = self.root / "record-fail.log"
    reap_calls: list[tuple] = []

    def fake_reap(host, child, parent, **kw):
      reap_calls.append((host, child, parent, kw))
      return "reaped", None

    with (
      patch.dict(os.environ, {"FAKE_LOG": str(log), "FAKE_BRANCH": "workro/t-rec-fail"}, clear=False),
      patch.object(remote_dispatch, "_save_remote_worktree_record", return_value=None),
      patch.object(remote_dispatch, "reap_remote_worktree", side_effect=fake_reap) as reap_mock,
    ):
      ex = remote_dispatch.execute_remote(
        rec,
        placement="agy_cloud",
        ledger=ledger,
        handover={"node": "n-rec-fail", "data_level": "normal"},
        config_dir=self.config_dir,
        now=1_700_000_100.0,
      )

    self.assertEqual((ex.status, ex.submitted, ex.reason), ("before_submit_point", False, "worktree_record_write_failed"))
    self.assertEqual(parse_fake_log(log), [])
    self.assertEqual(reap_mock.call_count, 1)
    self.assertEqual(len(reap_calls), 1)
    _, doc = remote_dispatch._load_remote_worktree_record(
      ledger.state_dir, rec.task_id, rec.node_id, rec.attempt_id,
    )
    self.assertIsNone(doc)


class LeakScanGitTimeoutAndFailClosedTests(unittest.TestCase):
  """leak_scan passes explicit git timeouts and fails closed on missing tracked paths."""

  def setUp(self) -> None:
    self._tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self._tmp.cleanup)
    self.repo = Path(os.path.realpath(self._tmp.name)) / "repo"
    self.repo.mkdir()
    subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
    subprocess.run(
      ["git", "config", "user.email", mail_address("workro-bot", "example.invalid")],
      cwd=self.repo,
      check=True,
    )
    subprocess.run(["git", "config", "user.name", "Workro"], cwd=self.repo, check=True)
    self.scanner = _load_leak_scan_module()

  def _write_tracked(self, rel: str, text: str = "clean\n") -> None:
    path = self.repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "--", rel], cwd=self.repo, check=True)

  def test_git_helpers_receive_explicit_timeout(self) -> None:
    with patch.object(self.scanner.subprocess, "check_output", return_value=b"/tmp\n") as co_mock:
      with self.assertRaises(Exception):
        self.scanner._index_blobs(self.repo)
      co_mock.assert_called()
      for _args, kwargs in co_mock.call_args_list:
        self.assertEqual(kwargs.get("timeout"), self.scanner._GIT_CMD_TIMEOUT_S)

    with patch.object(self.scanner.subprocess, "check_output", return_value=b"") as co_mock:
      with patch.object(self.scanner, "_index_blobs", return_value={}):
        with patch.object(self.scanner.subprocess, "Popen") as popen_mock:
          proc = popen_mock.return_value.__enter__.return_value
          proc.wait.return_value = 0
          self.scanner.main([])
      for _args, kwargs in co_mock.call_args_list:
        self.assertEqual(kwargs.get("timeout"), self.scanner._GIT_CMD_TIMEOUT_S)

  def test_missing_tracked_file_fails_closed_with_exit_2(self) -> None:
    self._write_tracked("keep.txt", "no secrets here\n")
    subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
    (self.repo / "keep.txt").unlink()
    rc = subprocess.run(
      [sys.executable, str(SCANNER_PATH)],
      cwd=self.repo,
      capture_output=True,
      text=True,
    )
    self.assertEqual(rc.returncode, 2, rc.stdout + rc.stderr)
    self.assertIn("cannot load repository files", rc.stderr)

  def test_cat_file_wait_timeout_kills_and_fails_closed(self) -> None:
    self._write_tracked("probe.txt", "clean\n")
    with patch.object(self.scanner.subprocess, "check_output", return_value=str(self.repo).encode()):
      with patch.object(self.scanner, "_index_blobs", return_value={"probe.txt": b"deadbeef"}):
        with patch.object(self.scanner, "scan", return_value=0):
          with patch.object(self.scanner.subprocess, "Popen") as popen_mock:
            proc = popen_mock.return_value.__enter__.return_value
            proc.pid = 4242
            proc.wait.side_effect = [
              self.scanner.subprocess.TimeoutExpired(cmd=["git"], timeout=0.01),
              0,
            ]
            with (
              patch.object(self.scanner.os, "getpgid", return_value=4242),
              patch.object(self.scanner.os, "killpg", side_effect=OSError()) as killpg_mock,
            ):
              rc = self.scanner.main([])
    self.assertEqual(rc, 2)
    killpg_mock.assert_called()
    proc.kill.assert_called()

  def test_main_rev_parse_timeout_returns_exit_2_not_traceback(self) -> None:
    self._write_tracked("probe.txt", "clean\n")
    subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
    real_git = shutil.which("git")
    assert real_git is not None
    shim_dir = Path(self._tmp.name) / "git-shim-bin"
    shim_dir.mkdir()
    git_shim = shim_dir / "git"
    git_shim.write_text(
      textwrap.dedent(
        f"""\
        #!/bin/sh
        if [ "$1" = "rev-parse" ] && [ "$2" = "--show-toplevel" ]; then
          sleep 60
        fi
        exec {real_git} "$@"
        """
      ),
      encoding="utf-8",
    )
    git_shim.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = str(shim_dir) + os.pathsep + env["PATH"]
    with patch.object(self.scanner, "_GIT_CMD_TIMEOUT_S", 0.2):
      start = time.monotonic()
      prev = os.getcwd()
      try:
        os.chdir(self.repo)
        with patch.dict(os.environ, env, clear=False):
          rc = self.scanner.main([])
      finally:
        os.chdir(prev)
      elapsed = time.monotonic() - start
    self.assertEqual(rc, 2)
    self.assertLess(elapsed, 2.0)

  def test_cat_file_batch_hang_unblocks_and_returns_exit_2(self) -> None:
    self._write_tracked("probe.txt", "clean\n")
    subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
    real_git = shutil.which("git")
    assert real_git is not None
    shim_dir = Path(self._tmp.name) / "git-batch-shim-bin"
    shim_dir.mkdir()
    git_shim = shim_dir / "git"
    git_shim.write_text(
      textwrap.dedent(
        f"""\
        #!/bin/sh
        if [ "$1" = "--no-replace-objects" ] && [ "$2" = "cat-file" ] && [ "$3" = "--batch" ]; then
          read -r _oid || exit 0
          sleep 60
        fi
        exec {real_git} "$@"
        """
      ),
      encoding="utf-8",
    )
    git_shim.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = str(shim_dir) + os.pathsep + env["PATH"]
    with patch.object(self.scanner, "_GIT_CMD_TIMEOUT_S", 0.3):
      start = time.monotonic()
      prev = os.getcwd()
      try:
        os.chdir(self.repo)
        with patch.dict(os.environ, env, clear=False):
          rc = self.scanner.main([])
      finally:
        os.chdir(prev)
      elapsed = time.monotonic() - start
    self.assertEqual(rc, 2)
    self.assertLess(elapsed, 2.0)

  def test_symlink_index_mode_still_rejected(self) -> None:
    self._write_tracked("probe.txt", "clean\n")
    subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
    blob = subprocess.check_output(
      ["git", "rev-parse", "HEAD:probe.txt"], cwd=self.repo,
    ).strip()
    subprocess.run(
      ["git", "update-index", "--add", "--cacheinfo", "120000", blob.decode(), "symlink-probe"],
      cwd=self.repo,
      check=True,
    )
    rc = subprocess.run(
      [sys.executable, str(SCANNER_PATH)],
      cwd=self.repo,
      capture_output=True,
      text=True,
    )
    self.assertEqual(rc.returncode, 2, rc.stdout + rc.stderr)

  def test_working_tree_path_symlink_rejected(self) -> None:
    outside = Path(os.path.realpath(self._tmp.name)) / "outside.txt"
    outside.write_text("clean\n", encoding="utf-8")
    self._write_tracked("link.txt", "clean\n")
    subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
    (self.repo / "link.txt").unlink()
    (self.repo / "link.txt").symlink_to(outside)
    rc = subprocess.run(
      [sys.executable, str(SCANNER_PATH)],
      cwd=self.repo,
      capture_output=True,
      text=True,
    )
    self.assertEqual(rc.returncode, 2, rc.stdout + rc.stderr)


if __name__ == "__main__":
  unittest.main()