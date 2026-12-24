"""Order goask: a Claude cloud writer that ends with a question gives its seat and files back."""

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
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

from tests._helpers_cli_run import git_identity_env
from tests.test_s9_cloud_clean_stop import REPO_ROOT, _WorkroRunClaudeCloudBase
from tests.test_workro_run import REPO_KEY
from workro import (
    accept_policy,
    cli,
    cursor_cloud,
    dispatch,
    entry_wait,
    exec_local,
    host_reservations,
    remote_dispatch,
    slot_hold,
)
from workro.ledger import Ledger

_ASK_BODY_SENTINEL = "SYNTH_CLOUD_ASK_SECRET_BODY_MUST_NOT_ENTER_LEDGER"
_WRONG_UUID = "00000000-0000-4000-8000-000000000000"


class CloudAskEndsTests(_WorkroRunClaudeCloudBase):
    def setUp(self) -> None:
        super().setUp()
        self.dispatch_log = self.tmp / "dispatch_count.log"
        self.ask_sha_file = self.tmp / "ask_sha.txt"
        self.fake_cfg = self.tmp / "fake_dispatch_cfg.json"
        self.fake_script = self._write_ask_dispatch_script()
        self._write_operator_configs(wait_timeout_s=12.0, poll_s=3.0)

    def _write_ask_dispatch_script(self) -> Path:
        script = self.tmp / "fake_claude_ask_dispatch.py"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"cfg = json.loads(Path({str(self.fake_cfg)!r}).read_text(encoding='utf-8'))\n"
            "argv = sys.argv[1:]\n"
            "spec = json.load(open(argv[argv.index('--spec-file') + 1], encoding='utf-8'))\n"
            "Path(cfg['dispatch_log']).open('a', encoding='utf-8').write('1\\n')\n"
            "dispatch_id = cfg['dispatch_id']\n"
            "status = cfg['session_status']\n"
            "state = os.environ['WORKRO_STATE_DIR']\n"
            "if status:\n"
            "    folder = Path(state) / 'claude_sessions'\n"
            "    folder.mkdir(parents=True, exist_ok=True)\n"
            "    (folder / f'{dispatch_id}.json').write_text(\n"
            "        json.dumps({'dispatch_id': dispatch_id, 'status': status}), encoding='utf-8')\n"
            "if cfg['push_ask']:\n"
            "    work = Path(cfg['work_root']) / f'push_{dispatch_id}'\n"
            "    env = dict(os.environ, GIT_AUTHOR_NAME='Workro', GIT_AUTHOR_EMAIL='workro@localhost',\n"
            "               GIT_COMMITTER_NAME='Workro', GIT_COMMITTER_EMAIL='workro@localhost')\n"
            "    subprocess.run(['git', 'clone', '-q', '--no-checkout', cfg['remote'], str(work)], env=env, check=True)\n"
            "    subprocess.run(['git', '-C', str(work), 'checkout', '-q', '-B', spec['branch_out'], spec['base']], env=env, check=True)\n"
            "    (work / 'CLOUD_ASK.md').write_text(cfg['ask_body'] + '\\n', encoding='utf-8')\n"
            "    subprocess.run(['git', '-C', str(work), 'add', 'CLOUD_ASK.md'], env=env, check=True)\n"
            "    msg = f\"ask: blocked\\n\\nWorkro-Attempt-UUID: {spec['attempt_uuid']}\"\n"
            "    subprocess.run(['git', '-C', str(work), 'commit', '-q', '-m', msg], env=env, check=True)\n"
            "    sha = subprocess.check_output(['git', '-C', str(work), 'rev-parse', 'HEAD'], env=env, text=True).strip()\n"
            "    Path(cfg['ask_sha_file']).write_text(sha, encoding='utf-8')\n"
            "    subprocess.run(['git', '-C', str(work), 'push', '-q', 'origin', f\"HEAD:refs/heads/{spec['branch_out']}\"], env=env, check=True)\n"
            "print(json.dumps({'ok': True, 'lane': 'claude-cloud', 'dispatch_id': dispatch_id,\n"
            "                  'branch': spec['branch_out'], 'url': None}, separators=(',', ':')))\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def _run_ask_driver(
        self,
        *,
        run_id: str = "goask",
        session_status: str = "idle",
        dispatch_id: str = "sess_cloud_ask_01",
        push_ask: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        work_root = self.tmp / "push_work"
        work_root.mkdir(exist_ok=True)
        self.fake_cfg.write_text(
            json.dumps({
                "dispatch_log": str(self.dispatch_log),
                "dispatch_id": dispatch_id,
                "session_status": session_status,
                "push_ask": push_ask,
                "work_root": str(work_root),
                "remote": str(self.bare_remote),
                "ask_body": _ASK_BODY_SENTINEL,
                "ask_sha_file": str(self.ask_sha_file),
            }),
            encoding="utf-8",
        )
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
            ORCA_AGENT_SESSION_ID="synthetic-goask-session",
            ORCA_AGENT_SESSION_SPAWN_TOKEN="synthetic-goask-token",
            WORKRO_CAPACITY_SCRIPT=str(self.cap_script),
            PYTHONPATH=str(REPO_ROOT / "src"),
        )
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", f"{sys.executable} -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: goask test",
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--poll-interval", "0.01",
            "--timeout", "30",
            "--no-rework",
        ]
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=60)

    def _dispatch_count(self) -> int:
        if not self.dispatch_log.exists():
            return 0
        return len([ln for ln in self.dispatch_log.read_text(encoding="utf-8").splitlines() if ln.strip()])

    def _peer_blockers_for_shared_file(self, peer_state_dir: Path, shared_file: str = "note.txt") -> Dict[str, Any]:
        """Run entry_wait._find_blockers for a later run sharing shared_file with peer_state_dir."""
        entry_root = self.tmp / f"entry_check_{time.time_ns()}"
        peer_run = entry_root / "entry" / "peer1111"
        my_run = entry_root / "entry" / "mine2222"
        (peer_run / "plan").mkdir(parents=True)
        (my_run / "plan").mkdir(parents=True)
        peer_engine = peer_run / "engine"
        peer_engine.mkdir()
        shutil.copy2(peer_state_dir / "ledger.jsonl", peer_engine / "ledger.jsonl")
        spec_path = peer_run / "task.spec.json"
        spec_path.write_text(json.dumps({"id": "t1", "allowed_files": [shared_file]}), encoding="utf-8")
        peer_journal = {
            "run": "peer1111", "repo": REPO_KEY, "phase": "drive", "status": "refused",
            "reason": "ask", "started_at": 100.0, "plan_dir": str(peer_run / "plan"),
            "specs": [str(spec_path)], "wave_specs": [str(spec_path)],
            "state_dir": str(peer_engine), "children": [], "merges": {}, "deferred": [],
        }
        (peer_run / "journal.json").write_text(json.dumps(peer_journal), encoding="utf-8")
        my_journal = {"run": "mine2222", "repo": REPO_KEY}
        deps = SimpleNamespace(
            peer_state_dirs=lambda: [str(peer_engine)],
            pull=lambda _r, _p: {"state": "open"},
            manual_command=lambda _c, _j: "workro go --resume peer1111",
        )
        return entry_wait._find_blockers(my_run, my_journal, (200.0, "mine2222"), {shared_file}, deps, {}, lambda: 200.0)

    def _write_session_file(self, dispatch_id: str, payload: Any) -> Path:
        folder = self.state_dir / "claude_sessions"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{dispatch_id}.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _push_commit_on_branch(
        self, branch: str, *, files: Dict[str, str], trailer: str, tag: str, base_ref: Optional[str] = None,
    ) -> str:
        work = self.tmp / f"commit_{tag}"
        env = git_identity_env(self.home_dir)
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(self.bare_remote), str(work)], env=env, check=True)
        start = base_ref or self.base_sha
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-B", branch, start], env=env, check=True)
        for rel, content in files.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", rel], env=env, check=True)
        msg = f"synth commit {tag}\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {trailer}"
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", msg], env=env, check=True)
        sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return sha

    def _latest_attempt_token(self) -> Tuple[str, Path]:
        files = sorted((self.state_dir / "claude_contracts" / "attempts").glob("*.json"))
        self.assertEqual(len(files), 1, files)
        return files[0].stem, files[0]

    # Acceptance A + E
    def test_a_idle_and_closed_session_ends_attempt_frees_seat_and_files(self) -> None:
        for idx, status in enumerate(("idle", "closed")):
            with self.subTest(session_status=status):
                self.state_dir = self.tmp / f"state_a_{idx}_{status}"
                self.dispatch_log = self.tmp / f"dispatch_a_{idx}.log"
                self.ask_sha_file = self.tmp / f"sha_a_{idx}.txt"
                self.clock_path.write_text(json.dumps({"now": 100.0, "sleeps": []}), encoding="utf-8")
                run_id = f"goaska{idx}"
                node_id = f"{run_id}-impl"

                proc = self._run_ask_driver(run_id=run_id, session_status=status, dispatch_id=f"sess_a_{idx}")
                self.assertNotEqual(proc.returncode, 0, proc.stderr)
                ask_sha = self.ask_sha_file.read_text(encoding="utf-8").strip()
                branch = f"workro/{node_id}"
                pointer = f"question in CLOUD_ASK.md on branch {branch} at {ask_sha}"

                reason = cli._drive_failure_reason(proc.stderr, proc.returncode)
                self.assertIn(pointer, reason, proc.stderr)

                ledger = Ledger(str(self.state_dir))
                events = ledger.read_events()
                self.assertNotIn(_ASK_BODY_SENTINEL, (self.state_dir / "ledger.jsonl").read_text(encoding="utf-8"))

                node_evs = [ev for ev in events if ev.get("node") == node_id]
                self.assertEqual([ev["type"] for ev in node_evs[-3:]], ["receipt", "worker_release", "release"])
                rec, wrel, rel = node_evs[-3:]
                self.assertEqual((rec["state"], rec["status"], rec["exit_code"], rec["reason"], rec["ask_lines"]),
                                 ("failed", "failed", 20, pointer, [pointer]))
                self.assertEqual((wrel["status"], wrel["reason"]), ("released", pointer))
                self.assertEqual((rel["status"], rel["reason"]), ("attempt_failed", pointer))

                # Seat is free across every ledger/host/contract accounting path.
                self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
                self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
                self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(events), [])
                self.assertTrue(slot_hold.Attempt(node_id, node_id, 1, rec["fence"]).receipted(events))
                tok, _ = self._latest_attempt_token()
                self.assertEqual(cursor_cloud.reconcile_claude_cloud(str(self.state_dir), now=time.time() + 10.0).get(tok), "done")

                # Another run with a shared file is not blocked and goes on.
                self.assertEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})

                # Acceptance E: no new attempt and no new dispatch.
                self.assertEqual(self._dispatch_count(), 1)
                self.assertEqual(accept_policy.undelivered_attempts(events, node_id), {})
                self.assertEqual(sum(1 for ev in node_evs if ev.get("type") == "submit"), 1)
                self.assertEqual(sum(1 for ev in node_evs if ev.get("type") == "claim" and ev.get("state") != "write_ahead"), 1)

    # Acceptance B + E
    def test_b_negative_evidence_keeps_seat_held_as_today(self) -> None:
        # Start with an unconfirmed ask ledger (missing session receipt -> stays writer_unconfirmed).
        run_id = "goaskb"
        node_id = f"{run_id}-impl"
        did = "sess_b_01"
        proc = self._run_ask_driver(run_id=run_id, session_status="", dispatch_id=did)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._dispatch_count(), 1)

        ledger = Ledger(str(self.state_dir))
        tok, _ = self._latest_attempt_token()
        branch = f"workro/{node_id}"
        before_events = ledger.read_events()
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
        self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})

        def make_clock():
            now_box = [100.0]
            sleeps: List[float] = []
            def mono() -> float: return now_box[0]
            def slp(dt: float) -> None:
                sleeps.append(dt)
                now_box[0] += dt
            return mono, slp, sleeps

        # 1. Session running, CLI-watcher ended/finished/stopped, unknown, or unreadable (corrupt JSON / wrong dispatch_id / missing).
        for label, payload in (
            ("running", {"dispatch_id": did, "status": "running"}),
            ("ended", {"dispatch_id": did, "status": "ended"}),
            ("finished", {"dispatch_id": did, "status": "finished"}),
            ("stopped", {"dispatch_id": did, "status": "stopped"}),
            ("unknown", {"dispatch_id": did, "status": "unknown"}),
            ("wrong_id", {"dispatch_id": "other_sess", "status": "idle"}),
            ("corrupt", "{not-json"),
        ):
            with self.subTest(case=f"session_{label}"):
                self._write_session_file(did, payload)
                mono, slp, sleeps = make_clock()
                res = cursor_cloud.confirm_claude_ask_end(ledger, node_id, config_dir=self.cfg_dir, sleep_fn=slp, monotonic_fn=mono)
                self.assertIsNone(res)
                self.assertEqual(sleeps, [])
                self.assertEqual(ledger.read_events(), before_events)
                self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
                self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})

        # 1b. End-to-end driver reproducer: CLI watcher writes "ended" after local CLI exit while cloud session may still run.
        self.state_dir = self.tmp / "state_b_cli_ended"
        self.dispatch_log = self.tmp / "dispatch_b_cli_ended.log"
        self.ask_sha_file = self.tmp / "sha_b_cli_ended.txt"
        self.clock_path.write_text(json.dumps({"now": 100.0, "sleeps": []}), encoding="utf-8")
        proc_ended = self._run_ask_driver(run_id="goaskbe", session_status="ended", dispatch_id="sess_b_ended")
        self.assertNotEqual(proc_ended.returncode, 0, proc_ended.stderr)
        ended_ledger = Ledger(str(self.state_dir))
        ended_events = ended_ledger.read_events()
        ended_node_evs = [ev for ev in ended_events if ev.get("node") == "goaskbe-impl"]
        self.assertEqual(ended_node_evs[-1]["type"], "receipt")
        self.assertEqual((ended_node_evs[-1]["state"], ended_node_evs[-1]["status"]), ("writer_unconfirmed", "needs_human"))
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ended_ledger), 1)
        self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})
        self.assertEqual(self._dispatch_count(), 1)
        # Restore state_dir/ledger for remaining subtests.
        self.state_dir = Path(ledger.state_dir)
        self.dispatch_log = self.tmp / "dispatch_count.log"
        self.ask_sha_file = self.tmp / "ask_sha.txt"

        # 2. Branch unreadable: bounded missing-observation retries, then stays held.
        self._write_session_file(did, {"dispatch_id": did, "status": "idle"})
        mono, slp, sleeps = make_clock()
        ls_calls = [0]
        def fail_ls(_cmd, **_kw):
            ls_calls[0] += 1
            return exec_local.CommandResult(128, "", "fatal: transient")
        res = cursor_cloud.confirm_claude_ask_end(
            ledger, node_id, config_dir=self.cfg_dir, git_runner=fail_ls, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertIsNone(res)
        self.assertEqual(ls_calls[0], 3)
        self.assertEqual(sleeps, [2.0, 5.0])
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)

        # 3. Second file, changed file, wrong trailer: clear wrong answers stop at once (0 sleeps).
        for label, files, trailer in (
            ("second_file", {"CLOUD_ASK.md": "q\n", "note.txt": "extra\n"}, tok),
            ("changed_file", {"note.txt": "changed\n"}, tok),
            ("wrong_trailer", {"CLOUD_ASK.md": "q\n"}, _WRONG_UUID),
        ):
            with self.subTest(case=label):
                self._push_commit_on_branch(branch, files=files, trailer=trailer, tag=label)
                mono, slp, sleeps = make_clock()
                res = cursor_cloud.confirm_claude_ask_end(
                    ledger, node_id, config_dir=self.cfg_dir, sleep_fn=slp, monotonic_fn=mono,
                )
                self.assertIsNone(res)
                self.assertEqual(sleeps, [])
                self.assertEqual(ledger.read_events(), before_events)
                self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
                self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})

        # 4. Session switches to running during the look -> stays held.
        self._push_commit_on_branch(branch, files={"CLOUD_ASK.md": "q\n"}, trailer=tok, tag="race_running")
        mono, slp, sleeps = make_clock()
        def flip_to_running(cmd, cwd=None, env=None, timeout=None):
            if "diff" in cmd:
                self._write_session_file(did, {"dispatch_id": did, "status": "running"})
            proc_g = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            return exec_local.CommandResult(proc_g.returncode, proc_g.stdout.decode("utf-8", "replace"), proc_g.stderr.decode("utf-8", "replace"))
        res = cursor_cloud.confirm_claude_ask_end(
            ledger, node_id, config_dir=self.cfg_dir, git_runner=flip_to_running, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertIsNone(res)
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
        self.assertEqual(self._dispatch_count(), 1)

    # Acceptance C + E
    def test_c_later_push_on_same_branch_never_collected_with_and_without_resume(self) -> None:
        run_id = "goaskc"
        node_id = f"{run_id}-impl"
        did = "sess_c_01"
        proc = self._run_ask_driver(run_id=run_id, session_status="closed", dispatch_id=did)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        ask_sha = self.ask_sha_file.read_text(encoding="utf-8").strip()
        branch = f"workro/{node_id}"
        pointer = f"question in CLOUD_ASK.md on branch {branch} at {ask_sha}"
        tok, _ = self._latest_attempt_token()

        # Push a real code change on the exact same branch with the same attempt trailer after ask ended.
        late_sha = self._push_commit_on_branch(branch, files={"note.txt": "late delivery\n"}, trailer=tok, tag="late_push")
        self.assertNotEqual(late_sha, ask_sha)

        ledger = Ledger(str(self.state_dir))
        events_before = ledger.read_events()
        sub = next(ev for ev in events_before if ev.get("type") == "submit" and ev.get("node") == node_id)

        # Without resume: direct collect_cursor_cloud and load_submitted_remote_execution both refuse.
        ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane=sub["lane"], node_id=node_id, task_id=sub["graph"], attempt_id=sub["attempt"],
            dispatch_id=did, base_sha=sub["sha"], target_repo_key=sub["repo"], node_type="implement",
            agent=sub["agent"], model=sub["model"], effort=sub["effort"],
            account_handle=sub["account"], family=sub["family"], fence=sub["fence"], branch=branch,
        )
        git_calls: List[List[str]] = []
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, placement="claude_cloud", config_dir=self.cfg_dir,
            git_runner=lambda cmd, **_kw: (git_calls.append(list(cmd)), exec_local.CommandResult(0, "", ""))[1],
            now=time.time() + 5.0,
        )
        self.assertEqual(cres.outcome, "refused")
        self.assertIn(cres.reason, ("claude_cloud_stale_attempt", "already_collected"))
        self.assertIsNone(cres.commit)
        self.assertEqual(git_calls, [])
        self.assertEqual(remote_dispatch.load_submitted_remote_execution(events_before, node_id)[2], "already_collected")

        # With resume: driver ends immediately with the original question, never collects or reviews late_sha, never dispatches.
        proc2 = self._run_ask_driver(run_id=run_id, session_status="closed", dispatch_id=did, push_ask=False)
        self.assertNotEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn(pointer, cli._drive_failure_reason(proc2.stderr, proc2.returncode), proc2.stderr)
        events_after = ledger.read_events()
        self.assertEqual(events_after, events_before)
        self.assertNotIn(late_sha, json.dumps(events_after))
        self.assertEqual(self._dispatch_count(), 1)

    # Acceptance D + E
    def test_d_resume_old_ledger_with_writer_unconfirmed_ends_with_evidence_and_stays_held_without(self) -> None:
        run_id = "goaskd"
        node_id = f"{run_id}-impl"
        did = "sess_d_01"
        # First run stops with writer_unconfirmed (old ledger shape: no session receipt yet).
        proc1 = self._run_ask_driver(run_id=run_id, session_status="", dispatch_id=did)
        self.assertNotEqual(proc1.returncode, 0, proc1.stderr)
        ask_sha = self.ask_sha_file.read_text(encoding="utf-8").strip()
        branch = f"workro/{node_id}"
        pointer = f"question in CLOUD_ASK.md on branch {branch} at {ask_sha}"
        ledger = Ledger(str(self.state_dir))
        old_events = ledger.read_events()
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
        self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})

        # Resume WITHOUT positive evidence (session running): refuses as today, seat & files stay held, no dispatch.
        self._write_session_file(did, {"dispatch_id": did, "status": "running"})
        proc_no_ev = self._run_ask_driver(run_id=run_id, session_status="running", dispatch_id=did, push_ask=False)
        self.assertNotEqual(proc_no_ev.returncode, 0, proc_no_ev.stderr)
        self.assertIn("writer not confirmed stopped", proc_no_ev.stderr)
        self.assertEqual(ledger.read_events(), old_events)
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 1)
        self.assertNotEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})
        self.assertEqual(self._dispatch_count(), 1)

        # Even if the attempt deadline expired hours ago and reconcile fenced it, positive evidence still confirms end.
        tok, att_path = self._latest_attempt_token()
        att_doc = json.loads(att_path.read_text(encoding="utf-8"))
        att_doc["attempt"]["started_at"] = 1000.0
        att_doc["attempt"]["deadline"] = 2000.0
        att_doc["fenced"] = True
        att_path.write_text(json.dumps(att_doc), encoding="utf-8")

        # Resume WITH positive evidence (session closed + CLOUD_ASK.md alone): ends as in A, frees seat & files.
        self._write_session_file(did, {"dispatch_id": did, "status": "closed"})
        proc_ev = self._run_ask_driver(run_id=run_id, session_status="closed", dispatch_id=did, push_ask=False)
        self.assertNotEqual(proc_ev.returncode, 0, proc_ev.stderr)
        self.assertIn(pointer, cli._drive_failure_reason(proc_ev.stderr, proc_ev.returncode), proc_ev.stderr)
        confirmed_events = ledger.read_events()
        self.assertEqual([ev["type"] for ev in confirmed_events[-3:]], ["receipt", "worker_release", "release"])
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(dispatch.count_inflight_dispatches(confirmed_events), 0)
        self.assertEqual(host_reservations._extract_unsettled_ledger_attempts(confirmed_events), [])
        self.assertEqual(cursor_cloud.reconcile_claude_cloud(str(self.state_dir), now=time.time() + 10.0).get(tok), "done")
        self.assertEqual(self._peer_blockers_for_shared_file(self.state_dir, "note.txt"), {})
        self.assertEqual(self._dispatch_count(), 1)
        self.assertNotIn(_ASK_BODY_SENTINEL, (self.state_dir / "ledger.jsonl").read_text(encoding="utf-8"))

        # Second resume after confirmation: ends with the question, appends nothing, dispatches nothing.
        proc_again = self._run_ask_driver(run_id=run_id, session_status="closed", dispatch_id=did, push_ask=False)
        self.assertNotEqual(proc_again.returncode, 0, proc_again.stderr)
        self.assertIn(pointer, cli._drive_failure_reason(proc_again.stderr, proc_again.returncode), proc_again.stderr)
        self.assertEqual(ledger.read_events(), confirmed_events)
        self.assertEqual(self._dispatch_count(), 1)

    def test_transient_ls_remote_error_recovers_within_bounded_retries(self) -> None:
        run_id = "goaskr"
        node_id = f"{run_id}-impl"
        did = "sess_r_01"
        proc = self._run_ask_driver(run_id=run_id, session_status="", dispatch_id=did)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self._write_session_file(did, {"dispatch_id": did, "status": "idle"})
        ask_sha = self.ask_sha_file.read_text(encoding="utf-8").strip()
        pointer = f"question in CLOUD_ASK.md on branch workro/{node_id} at {ask_sha}"

        now_box, sleeps, attempts = [100.0], [], [0]
        def mono() -> float: return now_box[0]
        def slp(dt: float) -> None:
            sleeps.append(dt)
            now_box[0] += dt
        def flaky_git(cmd, cwd=None, env=None, timeout=None):
            if "ls-remote" in cmd:
                attempts[0] += 1
                if attempts[0] == 1:
                    return exec_local.CommandResult(128, "", "fatal: transient once")
            proc_g = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            return exec_local.CommandResult(proc_g.returncode, proc_g.stdout.decode("utf-8", "replace"), proc_g.stderr.decode("utf-8", "replace"))

        ledger = Ledger(str(self.state_dir))
        question = cursor_cloud.confirm_claude_ask_end(
            ledger, node_id, config_dir=self.cfg_dir, git_runner=flaky_git, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual(question, pointer)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)


if __name__ == "__main__":
    unittest.main()
