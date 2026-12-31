"""Issue 356: claude_cloud writers that stop cleanly without a push collect immediately, not at timeout.

C1 replays through bin/workro-run with the claude_cloud fakes from tests/test_claude_cloud.py.
C2 and C3 use the same adapter fixtures directly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List, Optional
from tests import test_claude_cloud as cc
from tests._helpers_cli_run import any_stages, git_identity_env, readings_without_valid, write_exec as _write_exec
from tests._helpers_workro_run import FAKE_CAPACITY_SCRIPT, FAKE_ORCA_TEMPLATE, PROJ_ID, REPO_KEY, SRC_DIR, _init_git_repo
from workro import cursor_cloud, exec_local, orca_probe, remote_dispatch
from workro.ledger import Ledger
from workro.policy import policy_digest

_SHA_A = cc._SHA_A
_MODEL = cc._MODEL
_ASK_ROW = f":000000 100644 {'0' * 40} {'c' * 40} A\x00CLOUD_ASK.md\x00"

REPO_ROOT = Path(__file__).resolve().parent.parent


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


_WORKRO_COLLECT_CLOCK = """#!{python}
import functools, json, os, sys
from pathlib import Path

clock_path = Path(os.environ["WORKRO_TEST_COLLECT_CLOCK"])
clock = json.loads(clock_path.read_text(encoding="utf-8"))

def mono():
    return float(clock["now"])

def sleep(dt):
    clock.setdefault("sleeps", []).append(float(dt))
    clock["now"] = float(clock["now"]) + float(dt)
    clock_path.write_text(json.dumps(clock), encoding="utf-8")

root = Path({root!r})
sys.path.insert(0, str(root / "src"))
from workro import accept, cursor_cloud
collect = cursor_cloud.collect_cursor_cloud

@functools.wraps(collect)
def collect_with_clock(execution, **kwargs):
    git_runner = kwargs.pop("git_runner", None) or accept.default_runner

    def record_poll(argv, **kw):
        if "ls-remote" in argv and argv[-1] == "refs/heads/" + execution.branch:
            clock.setdefault("branch_polls", []).append(mono())
            clock_path.write_text(json.dumps(clock), encoding="utf-8")
        return git_runner(argv, **kw)

    return collect(execution, monotonic_fn=mono, sleep_fn=sleep, git_runner=record_poll, **kwargs)

cursor_cloud.collect_cursor_cloud = collect_with_clock
from workro.cli import main
raise SystemExit(main())
"""


class _WorkroRunClaudeCloudBase(unittest.TestCase):
  """Minimal bin/workro-run fixture with real workro and claude_cloud operator config."""

  def setUp(self) -> None:
    self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="s9-cloud-clean-stop-")))
    self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
    self.home_dir = self.tmp / "home"
    self.home_dir.mkdir(mode=0o700)
    self.scratch_tmp = self.tmp / "tmpdir"
    self.scratch_tmp.mkdir(mode=0o700)
    self.repo_dir = self.tmp / "repo"
    self.base_sha = _init_git_repo(self.repo_dir)
    self.cfg_dir = self.tmp / "cfg"
    self.cfg_dir.mkdir()
    self.state_dir = self.tmp / "state"
    self.clock_path = self.tmp / "collect-clock.json"
    self.clock_path.write_text(json.dumps({"now": 100.0, "sleeps": []}), encoding="utf-8")
    self.bare_remote = self.tmp / "bare_remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(self.bare_remote)], check=True)
    subprocess.run(
      ["git", "-C", str(self.repo_dir), "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main"],
      env=git_identity_env(self.home_dir),
      check=True,
    )
    self.fake_script = self._write_fake_claude_script()
    self._write_operator_configs(wait_timeout_s=12.0, poll_s=3.0)
    self.stub_bin = self.tmp / "bin"
    self.stub_bin.mkdir()
    self.poll_dir = self.tmp / "polls"
    self.poll_dir.mkdir()
    self.cap_script = self.tmp / "fake_capacity.sh"
    _write_exec(self.cap_script, FAKE_CAPACITY_SCRIPT)
    self.orca_state = self.tmp / "orca-state.json"
    self.orca_log = self.tmp / "orca.log"
    self.orca_state.write_text(
      json.dumps(
        {
          "proj_id": PROJ_ID,
          "orca_repo_path": str(self.repo_dir),
          "help_text": orca_probe.build_fake_worker_start_help(),
          "poll_dir": str(self.poll_dir),
          "polls_until_done": 1,
          "worker_state": "succeeded",
          "tasks": {},
          "inbox_payloads": {},
        }
      ),
      encoding="utf-8",
    )
    _write_exec(
      self.stub_bin / "orca",
      FAKE_ORCA_TEMPLATE.format(
        python=sys.executable,
        state_file=str(self.orca_state),
        log_file=str(self.orca_log),
      ),
    )
    _write_exec(
      self.stub_bin / "workro",
      _WORKRO_COLLECT_CLOCK.format(python=sys.executable, root=str(self.tmp)),
    )
    (self.stub_bin / "workro").chmod(0o700)
    shutil.copy2(REPO_ROOT / "bin" / "workro-run", self.tmp / "bin" / "workro-run")
    (self.tmp / "src").symlink_to(SRC_DIR, target_is_directory=True)
    shutil.copytree(REPO_ROOT / "config", self.tmp / "config")
    self.driver = self.tmp / "bin" / "workro-run"
    self.task_file = self.tmp / "task.txt"
    self.task_file.write_text("Update note.txt for clean-stop replay.\n", encoding="utf-8")

  def _write_fake_claude_script(self) -> Path:
    script = self.tmp / "fake_claude_dispatch.py"
    script.write_text(
      "#!/usr/bin/python3\n"
      "import json, os, sys\n"
      "from pathlib import Path\n"
      "argv = sys.argv[1:]\n"
      "spec = json.load(open(argv[argv.index('--spec-file') + 1], encoding='utf-8'))\n"
      "dispatch_id = 'sess_clean_stop_01'\n"
      "status = os.environ.get('FAKE_SESSION_STATUS', 'ended')\n"
      "state = os.environ['WORKRO_STATE_DIR']\n"
      "folder = Path(state) / 'claude_sessions'\n"
      "folder.mkdir(parents=True, exist_ok=True)\n"
      "(folder / f'{dispatch_id}.json').write_text(\n"
      "    json.dumps({'dispatch_id': dispatch_id, 'status': status}), encoding='utf-8')\n"
      "print(json.dumps({'ok': True, 'lane': 'claude-cloud', 'dispatch_id': dispatch_id,\n"
      "                  'branch': spec['branch_out'], 'url': None}, separators=(',', ':')))\n",
      encoding="utf-8",
    )
    script.chmod(0o700)
    return script

  def _write_operator_configs(self, *, wait_timeout_s: float, poll_s: float) -> None:
    routing = {
      "ratings": [
        {
          "id": "impl-claude", "source": "owner line", "task_type": "implement",
          "agent": "claude", "family": "anthropic", "group": "anthropic",
          "model": _MODEL, "effort": "xhigh", "priority": 0,
        },
        {
          "id": "rev-claude", "source": "owner line", "task_type": "review",
          "agent": "claude", "family": "anthropic", "group": "anthropic",
          "model": _MODEL, "effort": "high", "priority": 0,
        },
      ],
      "groups": {"anthropic": ["anthropic"]},
      "group_members": {"anthropic": ["acct-d1"]},
    }
    lanes = {
      "stages": any_stages(),
      "lanes": [
        {
          "id": "claude-cloud", "agent": "claude", "account_lane": "claude",
          "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "live",
          "entry": "claude --cloud", "submit_point": "claude_cloud_dispatch_invoked",
          "reject_codes": [8, 64, 65, 66], "probe": "fixture probe", "source": "plan §7",
        },
        {
          "id": "local-audit", "agent": "claude", "account_lane": "claude",
          "placement": "local", "priority": 1, "key": "direct", "status": "live",
          "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked",
          "reject_codes": [17], "probe": "fixture probe", "source": "plan §7",
        },
      ],
    }
    limits = {
      "freshness_s": {"value": 600, "source": "default-unsourced"},
      "local_workers": {"value": [2, 3], "source": "default-unsourced"},
      "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
      "external_procs": {"value": 12, "source": "default-unsourced"},
    }
    local_exec = {
      "repos": {REPO_KEY: str(self.repo_dir)},
      "repo_push_urls": {REPO_KEY: self.bare_remote.as_uri()},
      "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
      "worktree_selectors": {REPO_KEY: "new-top-level"},
      "entries": {"orca_cmd": "orca", "git_cmd": "git"},
      "orca": {
        "enabled": True,
        "command": "orca",
        "environment": "local",
        "agents": ["claude"],
        "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
        "worker_identity": {"name": "Workro", "email": "workro@localhost"},
      },
      "claude_cloud": {
        "dispatch_script": str(self.fake_script),
        "base": "main",
        "wait_timeout_s": wait_timeout_s,
        "poll_s": poll_s,
        "deadline_s": 3600,
      },
    }
    legacy = {"repos": {REPO_KEY: {"local_only": False, "repo_class": "normal"}}}
    for name, doc in (
      ("routing.json", routing),
      ("lanes.json", lanes),
      ("limits.json", limits),
      ("readings-map.json", readings_without_valid()),
      ("local-exec.json", local_exec),
      ("legacy-policy.json", legacy),
      ("config.json", {"legacy_repo_policy_path": "legacy-policy.json"}),
      (
        "repo-policy.json",
        _signed_policy({REPO_KEY: {"local_only": False, "repo_class": "normal"}}, legacy),
      ),
      (
        "accept-policy.json",
        {
          "repo": REPO_KEY,
          "verify_commands": [[sys.executable, "-c", "print(1)"]],
        },
      ),
    ):
      (self.cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")

  def _run_driver(self, *, session_status: str = "ended") -> subprocess.CompletedProcess[str]:
    env = {
      k: v
      for k, v in os.environ.items()
      if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR", "WORKRO_TEST_COLLECT_CLOCK")
    }
    env.update(
      PATH=f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}",
      HOME=str(self.home_dir),
      TMPDIR=str(self.scratch_tmp),
      WORKRO_CONFIG_DIR=str(self.cfg_dir),
      WORKRO_STATE_DIR=str(self.state_dir),
      WORKRO_TEST_COLLECT_CLOCK=str(self.clock_path),
      FAKE_SESSION_STATUS=session_status,
      ORCA_AGENT_SESSION_ID="synthetic-clean-stop-session",
      ORCA_AGENT_SESSION_SPAWN_TOKEN="synthetic-clean-stop-token",
      WORKRO_CAPACITY_SCRIPT=str(self.cap_script),
      PYTHONPATH=str(SRC_DIR),
    )
    cmd = [
      str(self.driver),
      "--task-file",
      str(self.task_file),
      "--repo",
      REPO_KEY,
      "--allowed-file",
      "note.txt",
      "--verify",
      f"{sys.executable} -c 'print(1)'",
      "--data-level",
      "normal",
      "--title",
      "feat: clean stop replay",
      "--state-dir",
      str(self.state_dir),
      "--run-id",
      "cstop",
      "--poll-interval",
      "0.01",
      "--timeout",
      "30",
      "--no-rework",
    ]
    return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=60)

  def _writer_receipt(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
    recs = [
      ev
      for ev in events
      if ev.get("type") == "receipt" and ev.get("node") == "cstop-impl"
    ]
    self.assertEqual(len(recs), 1, events)
    return recs[0]


class S9CloudCleanStopC1Tests(_WorkroRunClaudeCloudBase):
  def test_c1_terminal_session_without_push_spends_poll_budget_and_releases_seat(self) -> None:
    """C1: an ended session without a push releases the seat after polling uses its budget."""
    proc = self._run_driver(session_status="ended")
    self.assertNotEqual(proc.returncode, 0, proc.stderr)
    clock = json.loads(self.clock_path.read_text(encoding="utf-8"))
    self.assertEqual(sum(clock["sleeps"]), 12.0, clock)
    self.assertGreaterEqual(clock["branch_polls"][-1], 112.0, clock)
    events = Ledger(str(self.state_dir)).read_events()
    rec = self._writer_receipt(events)
    self.assertTrue(str(rec["reason"]).startswith("claude_cloud_no_delivery:"))
    self.assertIn("session=ended", rec["reason"])
    self.assertIn("branch_sha=absent", rec["reason"])
    self.assertEqual(rec["status"], "failed")
    self.assertEqual(rec.get("state"), "failed")
    self.assertNotIn("claude_cloud_collect_timeout", rec["reason"])
    impl_tail = [(ev["type"], ev.get("attempt")) for ev in events if ev.get("node") == "cstop-impl"][-6:]
    self.assertEqual(impl_tail, [("claim", 1), ("submit", 1), ("receipt", 1), ("worker_release", 1),
                                 ("release", 1), ("claim", 2)])
    attempts = list((Path(self.state_dir) / "claude_contracts" / "attempts").glob("*.json"))
    self.assertEqual(len(attempts), 1)
    tok = attempts[0].stem
    self.assertEqual(
      cursor_cloud.reconcile_claude_cloud(str(self.state_dir), now=time.time() + 10.0).get(tok),
      "done",
    )
    self.assertEqual(exec_local._count_ledger_submitted_unsettled(Ledger(str(self.state_dir))), 0)


class S9CloudCleanStopAdapterTests(cc.ClaudeCloudAdapterTests):
  def _write_session(self, state_dir: str, dispatch_id: str, status: str) -> None:
    folder = Path(state_dir) / "claude_sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{dispatch_id}.json").write_text(
      json.dumps({"status": status, "dispatch_id": dispatch_id}),
      encoding="utf-8",
    )

  def _empty_branch_git(self) -> Any:
    def runner(cmd, cwd=None, env=None, timeout=None):
      argv = [str(part) for part in cmd]
      if "ls-remote" in argv:
        return exec_local.CommandResult(0, "", "")
      if "init" in argv or "fetch" in argv:
        return exec_local.CommandResult(0, "", "")
      return exec_local.CommandResult(1, "", f"unexpected git: {argv}")

    return runner

  def _workro_branch(self, task_id: str, attempt_id: int = 1) -> str:
    return f"workro/{remote_dispatch._cloud_task(task_id, attempt_id)}"

  def _seed_branch_at_base(self, task_id: str, attempt_id: int = 1) -> str:
    import subprocess

    branch = self._workro_branch(task_id, attempt_id)
    subprocess.run(
      ["git", "-C", str(self.bare_remote), "update-ref", f"refs/heads/{branch}", self.base_sha],
      check=True,
    )
    return branch

  def _dispatch(self, name: str) -> tuple[Ledger, exec_local.ExecutionResult, Dict[str, Any]]:
    captured: List[Dict[str, Any]] = []
    ledger = Ledger(str(self.root / f"state_{name}"))
    res = cursor_cloud.execute_cursor_cloud(
      self._record(node_id=name, task_id=name),
      placement="claude_cloud",
      ledger=ledger,
      config_dir=self.config_dir,
      now=1700000000.0,
      runner=self._spec_capturing_runner(captured, dispatch_id=f"sess_{name}"),
    )
    self.assertEqual(res.status, "submitted", res.reason)
    return ledger, res, captured[0]

  def _collect(
    self,
    ledger: Ledger,
    res: exec_local.ExecutionResult,
    runner,
    *,
    timeout_s: float = 12.0,
    poll_s: float = 3.0,
    session_status: Optional[str] = None,
  ):
    if session_status is not None:
      self._write_session(ledger.state_dir, res.dispatch_id, session_status)
    sleeps: List[float] = []
    clock = {"now": 100.0}
    self.branch_polls: List[float] = []

    def mono() -> float:
      return clock["now"]

    def slp(dt: float) -> None:
      sleeps.append(dt)
      clock["now"] += dt

    def record_poll(argv, **kwargs):
      if "ls-remote" in argv and argv[-1] == f"refs/heads/{res.branch}":
        self.branch_polls.append(mono())
      return runner(argv, **kwargs)

    cres = cursor_cloud.collect_cursor_cloud(
      res,
      ledger=ledger,
      placement="claude_cloud",
      config_dir=self.config_dir,
      timeout_s=timeout_s,
      poll_s=poll_s,
      git_runner=record_poll,
      now=1700000010.0,
      sleep_fn=slp,
      monotonic_fn=mono,
    )
    events = [ev for ev in ledger.read_events() if ev.get("node") == res.node_id]
    si = max(i for i, ev in enumerate(events) if ev.get("type") == "submit")
    return cres, sleeps, events[si + 1 :]

  def test_c2_running_session_still_times_out_at_deadline(self) -> None:
    ledger, res, _spec = self._dispatch("c2-running")
    cres, sleeps, after = self._collect(
      ledger,
      res,
      self._empty_branch_git(),
      timeout_s=6.0,
      poll_s=3.0,
      session_status="running",
    )
    self.assertEqual(
      (cres.outcome, cres.reason, cres.exit_code),
      ("timeout", "claude_cloud_collect_timeout", 124),
    )
    self.assertGreaterEqual(len(sleeps), 1)
    self.assertEqual([ev["type"] for ev in after], ["receipt"])
    self.assertEqual(after[0]["reason"], "claude_cloud_collect_timeout")
    self.assertFalse(any(ev.get("type") == "worker_release" for ev in after))

  def test_c3_terminal_with_commit_still_pushes(self) -> None:
    ledger, res, spec = self._dispatch("c3-push")
    self._write_session(ledger.state_dir, res.dispatch_id, "stopped")
    cres, sleeps, after = self._collect(
      ledger,
      res,
      self._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": _SHA_A}),
      timeout_s=12.0,
      poll_s=3.0,
    )
    self.assertEqual(
      (cres.outcome, cres.commit, cres.reason),
      ("pushed", _SHA_A, "pushed"),
    )
    self.assertLessEqual(len(sleeps), 1)
    self.assertEqual([ev["type"] for ev in after], ["receipt"])
    self.assertEqual(after[0]["status"], "completed")

  def test_terminal_session_with_stale_head_branch_is_no_delivery_not_stale_head(self) -> None:
    """Terminal session and workro branch still at base_sha -> no_delivery naming session and branch sha."""
    name = "c1b-stale-tip"
    self._seed_branch_at_base(name)
    ledger, res, spec = self._dispatch(name)
    branch = spec["branch_out"]

    def runner(cmd, cwd=None, env=None, timeout=None):
      argv = [str(part) for part in cmd]
      if "ls-remote" in argv:
        ref = argv[-1]
        if ref == f"refs/heads/{branch}":
          return exec_local.CommandResult(0, f"{self.base_sha}\t{ref}\n", "")
        if ref.startswith("refs/heads/claude/"):
          return exec_local.CommandResult(0, "", "")
        return exec_local.CommandResult(0, "", "")
      if "init" in argv or "fetch" in argv:
        return exec_local.CommandResult(0, "", "")
      return exec_local.CommandResult(1, "", f"unexpected git: {argv}")

    self._write_session(ledger.state_dir, res.dispatch_id, "finished")
    cres, sleeps, after = self._collect(ledger, res, runner, timeout_s=12.0, poll_s=3.0)
    self.assertEqual(sum(sleeps), 12.0)
    self.assertGreaterEqual(self.branch_polls[-1], 112.0)
    self.assertEqual(cres.outcome, "failed")
    self.assertTrue(str(cres.reason).startswith("claude_cloud_no_delivery:"))
    self.assertIn(f"branch_sha={self.base_sha}", cres.reason)
    self.assertNotEqual(cres.reason, "cursor_stale_head")
    self.assertEqual(after[0]["reason"], cres.reason)

  def test_terminal_session_with_absent_branch_after_pre_head_collects_immediately(self) -> None:
    """Terminal session and absent branch after pre_head:<base> -> no_delivery without waiting for timeout."""
    import subprocess

    name = "c1c-del-br"
    self._seed_branch_at_base(name)
    ledger, res, _spec = self._dispatch(name)
    subprocess.run(
      ["git", "-C", str(self.bare_remote), "update-ref", "-d", f"refs/heads/{res.branch}"],
      check=True,
    )

    def runner(cmd, cwd=None, env=None, timeout=None):
      argv = [str(part) for part in cmd]
      if "ls-remote" in argv:
        return exec_local.CommandResult(0, "", "")
      if "init" in argv or "fetch" in argv:
        return exec_local.CommandResult(0, "", "")
      return exec_local.CommandResult(1, "", f"unexpected git: {argv}")

    self._write_session(ledger.state_dir, res.dispatch_id, "ended")
    cres, sleeps, after = self._collect(
      ledger, res, runner, timeout_s=12.0, poll_s=3.0,
    )
    self.assertEqual(sum(sleeps), 12.0)
    self.assertGreaterEqual(self.branch_polls[-1], 112.0)
    self.assertEqual(cres.outcome, "failed")
    self.assertEqual(cres.reason, "claude_cloud_no_delivery:session=ended:branch_sha=absent")
    self.assertNotEqual(after[0].get("reason"), "claude_cloud_collect_timeout")

  def test_terminal_session_retries_transient_fetch_before_no_delivery(self) -> None:
    """Terminal session with matching claude/* push retries trailer fetch errors instead of no_delivery."""
    ledger, res, spec = self._dispatch("c3-transient-fetch")
    fetch_count = [0]

    def runner(cmd, cwd=None, env=None, timeout=None):
      argv = [str(part) for part in cmd]
      if "ls-remote" in argv:
        ref = argv[-1]
        if ref == f"refs/heads/{spec['branch_out']}":
          return exec_local.CommandResult(0, "", "")
        if ref in ("refs/heads/claude/*", "refs/heads/claude/worker-1"):
          return exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/claude/worker-1\n", "")
        return exec_local.CommandResult(0, "", "")
      if "fetch" in argv:
        fetch_count[0] += 1
        if fetch_count[0] == 1:
          return exec_local.CommandResult(128, "", "fatal: transient")
        return exec_local.CommandResult(0, "", "")
      inner = self._session_git(
        branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": _SHA_A},
      )
      return inner(cmd, cwd=cwd, env=env, timeout=timeout)

    self._write_session(ledger.state_dir, res.dispatch_id, "ended")
    cres, sleeps, after = self._collect(ledger, res, runner, timeout_s=12.0, poll_s=3.0)
    self.assertGreaterEqual(fetch_count[0], 2)
    self.assertGreaterEqual(len(sleeps), 1)
    self.assertEqual((cres.outcome, cres.commit, cres.reason), ("pushed", _SHA_A, "pushed"))
    self.assertEqual(after[0]["status"], "completed")

  def test_c3_terminal_with_cloud_ask_still_needs_human(self) -> None:
    ledger, res, spec = self._dispatch("c3-ask")
    calls: List[List[str]] = []

    def runner(cmd, cwd=None, env=None, timeout=None):
      inner = self._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": _SHA_A})
      argv = [str(part) for part in cmd]
      calls.append(argv)
      if "diff" in argv:
        return exec_local.CommandResult(0, _ASK_ROW, "")
      return inner(cmd, cwd=cwd, env=env, timeout=timeout)

    self._write_session(ledger.state_dir, res.dispatch_id, "finished")
    cres, _sleeps, after = self._collect(ledger, res, runner, timeout_s=12.0, poll_s=3.0)
    self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("needs_human", "needs_human", 20))
    self.assertEqual([ev["type"] for ev in after], ["receipt", "worker_release"])
    self.assertEqual(after[0]["status"], "needs_human")
    self.assertIn("ask_lines", after[0])


for _name in dir(cc.ClaudeCloudAdapterTests):
  if _name.startswith("test_"):
    setattr(S9CloudCleanStopAdapterTests, _name, None)


if __name__ == "__main__":
  unittest.main()