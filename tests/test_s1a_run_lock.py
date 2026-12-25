"""Process-level run exclusion with isolated driver and CLI fixtures."""
from pathlib import Path
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from tests.test_workro_run import REPO_KEY, SRC_DIR, _WorkroRunDriverBase
from workro import cli, engine_pin, ledger


PAUSE_RESUME = """
import runpy, sys
from pathlib import Path
from workro import rework_writer

review_deadline = rework_writer.review_deadline
def pause(*args):
    Path('ready').touch()
    sys.stdin.readline()
    return review_deadline(*args)

rework_writer.review_deadline = pause
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


PAUSE_IN_FIRST_TASK = """
import runpy, sys, threading
from pathlib import Path
from workro import rework_writer

ready_file = Path(sys.argv.pop(1))
guard = threading.Lock()
released = threading.Event()
paused = False
review_deadline = rework_writer.review_deadline

def pause(*args):
    global paused
    leader = False
    with guard:
        if not paused:
            paused = True
            leader = True
    if leader:
        ready_file.touch()
        sys.stdin.readline()
        released.set()
    else:
        released.wait(timeout=60)
    return review_deadline(*args)

rework_writer.review_deadline = pause
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


PAUSE_AFTER_TASK_START = """
import runpy, sys, threading
from pathlib import Path
from workro import rework_writer

ready_file = Path(sys.argv.pop(1))
guard = threading.Lock()
released = threading.Event()
paused = False
resume_rewrite = rework_writer.resume_rewrite

def pause(*args):
    global paused
    leader = False
    with guard:
        if not paused:
            paused = True
            leader = True
    if leader:
        ready_file.touch()
        sys.stdin.readline()
        released.set()
    else:
        released.wait(timeout=60)
    return resume_rewrite(*args)

rework_writer.resume_rewrite = pause
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


TRACE_NEW_TASK_START = """
import json, runpy, sys, threading
from pathlib import Path
from workro import engine_pin, rework_writer

ready_file = Path(sys.argv.pop(1))
trace_file = Path(sys.argv.pop(1))
guard = threading.Lock()
released = threading.Event()
paused = False

orig_check_start = engine_pin.check_start
orig_read_record = engine_pin.read_record
orig_write_record = engine_pin._write_record
resume_rewrite = rework_writer.resume_rewrite

def traced_check_start(root, run_dir, *args, **kwargs):
    target = Path(run_dir)
    existed_before = target.exists()
    state = {"read_called": False, "write_called": False}

    def wrap_read(p):
        if Path(p) == target:
            state["read_called"] = True
        return orig_read_record(p)

    def wrap_write(p, doc):
        if Path(p) == target:
            state["write_called"] = True
        return orig_write_record(p, doc)

    engine_pin.read_record = wrap_read
    engine_pin._write_record = wrap_write
    try:
        result = orig_check_start(root, run_dir, *args, **kwargs)
    finally:
        engine_pin.read_record = orig_read_record
        engine_pin._write_record = orig_write_record
    entry = {
        "run_id": target.name,
        "existed_before": existed_before,
        "read_called": state["read_called"],
        "write_called": state["write_called"],
        "engine_json_after": (target / "engine.json").exists(),
    }
    with trace_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")
    return result

def pause(*args):
    global paused
    leader = False
    with guard:
        if not paused:
            paused = True
            leader = True
    if leader:
        ready_file.touch()
        sys.stdin.readline()
        released.set()
    else:
        released.wait(timeout=60)
    return resume_rewrite(*args)

engine_pin.check_start = traced_check_start
rework_writer.resume_rewrite = pause
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""


PAUSE_AFTER_BATCH = """
import runpy, sys
from pathlib import Path

try:
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
except SystemExit as exc:
    if exc.code:
        raise
Path('ready').touch()
sys.stdin.readline()
"""


CHILD_HOLDER = r"""
import os, subprocess, sys
from pathlib import Path
from workro import engine_pin

run = Path(sys.argv[1])
engine_pin.check_start('.', run, environ={})
engine_pin.hold_run_lock(run)
subprocess.run([sys.executable, '-c', 'pass'], close_fds=False, check=True)
if sys.argv[2] == 'exec':
    child = "from pathlib import Path\nPath('ready').touch()\ninput()\nprint('child finished')"
    subprocess.run([sys.executable, '-c', child], close_fds=False, check=True)
elif os.fork() == 0:
    try:
        engine_pin.hold_run_lock(run)
    except engine_pin.EngineStartRefused as exc:
        if exc.reason != 'run_busy':
            raise
    else:
        raise AssertionError('child treated parent lock as its own')
    Path('ready').touch()
    sys.stdin.readline()
    print('child finished')
else:
    os.wait()
"""


class RunLockTests(_WorkroRunDriverBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.run_dir = self.state_dir / "runs" / "t1"
        self.env = self._fixture_env(PYTHONPATH=str(SRC_DIR), PYTHONDONTWRITEBYTECODE="1")
        self.cmd = [self.driver, "--task-file", self.task_file, "--repo", REPO_KEY,
                    "--allowed-file", "note.txt", "--verify", "true", "--data-level", "normal",
                    "--title", "update note", "--state-dir", self.state_dir, "--run-id", "t1",
                    "--poll-interval", "0.01", "--timeout", "30"]

    def paused_process(self, script, *args):
        proc = subprocess.Popen([sys.executable, "-B", "-c", script, *args], cwd=self.tmp,
                                env=self.env, text=True, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 75
        while not (self.tmp / "ready").exists():
            if proc.poll() is not None:
                self.fail(proc.communicate(timeout=10)[1])
            self.assertLess(time.monotonic(), deadline, "driver never reached the pause")
            time.sleep(0.01)
        return proc

    def assertBusy(self, directory):
        failures = []
        with self.assertRaises(engine_pin.EngineStartRefused) as caught:
            engine_pin.check_start(self.tmp, directory, environ={}, fail=failures.append)
        self.assertEqual(caught.exception.reason, "run_busy")
        self.assertEqual(failures, [f"engine start check refused: {caught.exception}"])

    def test_concurrent_resumes_exclude_before_review_clock_write(self):
        self.run_dir.mkdir(parents=True)
        record = self.run_dir / "engine.json"
        record.write_text(json.dumps({"commit": None, "source": "unenforced"}))
        state = self.run_dir / "review-state.json"
        # A later claim confirms the paused attempt ended, so resume must rewrite the clock.
        state.write_text(json.dumps({"writer_expires": 1, "writer_expiry_attempt": 1}))
        ledger.Ledger(str(self.state_dir)).append(
            {"type": "claim", "status": "claimed", "node": "t1-impl", "attempt": 2, "fence": 2})
        self._write_stubs(workro_overrides={"attempt": 2})
        winner = self.paused_process(PAUSE_RESUME, *self.cmd)
        paths = [self.state_dir / "ledger.jsonl", state, record]

        def snapshot():
            return [(path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in paths]

        before = snapshot()
        loser = subprocess.run(self.cmd, env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(loser.returncode, 1, loser.stderr)
        self.assertIn("engine start check refused: run_busy:", loser.stderr)
        self.assertEqual(snapshot(), before)
        self.assertFalse(self.workro_log.exists())
        _, stderr = winner.communicate(input="\n", timeout=45)
        self.assertEqual(winner.returncode, 0, stderr)
        self.assertIn("approved_tip", json.loads(state.read_text()))

    def test_sigkill_frees_lock_while_forked_child_is_alive(self):
        holder = self.paused_process(CHILD_HOLDER, self.run_dir, "fork")
        lock = self.run_dir / "run.lock"
        inode = lock.stat().st_ino
        self.assertBusy(self.run_dir)
        holder.kill()
        self.assertEqual(holder.wait(timeout=10), -signal.SIGKILL)
        resumed = subprocess.run(self.cmd, env=self.env, capture_output=True, text=True, timeout=45)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(lock.stat().st_ino, inode)
        stdout, stderr = holder.communicate(input="\n", timeout=10)
        self.assertIn("child finished", stdout, stderr)

    def test_exec_child_does_not_inherit_lock_with_close_fds_disabled(self):
        holder = self.paused_process(CHILD_HOLDER, self.run_dir, "exec")
        self.assertBusy(self.run_dir)
        holder.kill()
        self.assertEqual(holder.wait(timeout=10), -signal.SIGKILL)
        engine_pin.hold_run_lock(self.run_dir)
        stdout, stderr = holder.communicate(input="\n", timeout=10)
        self.assertIn("child finished", stdout, stderr)

    def test_batch_keeps_both_locks_until_process_exit(self):
        batch = self.paused_process(PAUSE_AFTER_BATCH, *self._batch_cmd({}, {}))
        for name in ("planner-1", "planner-2"):
            self.assertBusy(self.run_dir.parent / name)
        _, stderr = batch.communicate(input="\n", timeout=10)
        self.assertEqual(batch.returncode, 0, stderr)

    def test_check_start_locks_before_reading_the_record(self):
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "engine.json").write_text("invalid")
        holder = self.paused_process("""
import fcntl, sys
from pathlib import Path
with (Path(sys.argv[1]) / 'run.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path('ready').touch()
    sys.stdin.readline()
""", self.run_dir)
        self.assertBusy(self.run_dir)
        holder.communicate(input="\n", timeout=10)

    def test_early_refusal_leaves_no_new_run_directory(self):
        result = subprocess.run([*self.cmd, "--plan-file", self.tmp / "missing"], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertIn("plan file missing", result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.run_dir.exists())

    def _paused_with_ready(self, ready_name, script, *args):
        ready_path = self.tmp / ready_name
        ready_path.unlink(missing_ok=True)
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(ready_path), *args],
            cwd=self.tmp, env=self.env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 75
        while not ready_path.exists():
            if proc.poll() is not None:
                self.fail(proc.communicate(timeout=10)[1])
            self.assertLess(time.monotonic(), deadline, "driver never reached the pause")
            time.sleep(0.01)
        return proc

    @staticmethod
    def _dep_specs(prefix="task"):
        lock = f"lockfile:{prefix}.lock"
        parent = {"id": f"{prefix}-in", "shared_resources": [lock]}
        child = {
            "id": f"{prefix}-out",
            "shared_resources": [lock],
            "depends_on": [{"id": f"{prefix}-in", "evidence": {"kind": "resource", "ref": lock}}],
        }
        return parent, child

    @staticmethod
    def _batch_file_snapshot(state_dir: Path):
        return [
            (path.exists(), path.read_bytes() if path.exists() else None)
            for path in (state_dir / "ledger.jsonl", state_dir / "run-metadata.json")
        ]

    def test_second_batch_start_refused_without_ledger_or_metadata_writes(self):
        expected_reason = "engine start check refused: run_busy: another driver holds run.lock"
        for mode, changes in (("flat", ({}, {})), ("depends_on", self._dep_specs("depa"))):
            with self.subTest(mode=mode):
                self.workro_log.unlink(missing_ok=True)
                self.orca_log.unlink(missing_ok=True)
                state = self.tmp / f"state-a-{mode}"
                cmd = self._batch_cmd(*changes, run_id=f"batch-{mode}", state=state)
                winner = self._paused_with_ready(f"ready-a-{mode}", PAUSE_IN_FIRST_TASK, *cmd)
                before = self._batch_file_snapshot(state)
                if mode == "depends_on":
                    self.assertTrue(all(exists for exists, _ in before))
                else:
                    self.assertTrue(all(not exists for exists, _ in before))
                self.assertFalse(self.workro_log.exists())

                loser = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(loser.returncode, 1, loser.stderr)
                self.assertEqual(cli._drive_failure_reason(loser.stderr, loser.returncode), expected_reason)
                self.assertEqual(self._batch_file_snapshot(state), before)
                self.assertFalse(self.workro_log.exists())
                self.assertFalse(self.orca_log.exists())

                _, stderr = winner.communicate(input="\n", timeout=60)
                self.assertEqual(winner.returncode, 0, stderr)

    def test_batch_refused_when_single_task_driver_alive(self):
        expected_reason = "engine start check refused: run_busy: another driver holds run.lock"
        self.workro_log.unlink(missing_ok=True)
        state = self.tmp / "state-b"
        run_id = "singleb"
        single_cmd = [
            str(self.driver), "--task-file", str(self.task_file), "--repo", REPO_KEY,
            "--allowed-file", "note.txt", "--verify", "true", "--data-level", "normal",
            "--title", "single task 1", "--state-dir", str(state), "--run-id", f"{run_id}-1",
            "--poll-interval", "0.01", "--timeout", "60", "--scope-check-off",
        ]
        single = self._paused_with_ready("ready-b", PAUSE_AFTER_TASK_START, *single_cmd)
        self.assertTrue((state / "runs" / f"{run_id}-1").exists())
        self.assertFalse((state / "runs" / f"{run_id}-2").exists())
        self.assertFalse((state / "batch-locks").exists())
        before = self._batch_file_snapshot(state)
        self.assertFalse(self.workro_log.exists())

        for mode, changes in (("depends_on", self._dep_specs("depb")), ("flat", ({}, {}))):
            with self.subTest(mode=mode):
                batch_cmd = self._batch_cmd(*changes, run_id=run_id, state=state)
                refused = subprocess.run(batch_cmd, env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertEqual(cli._drive_failure_reason(refused.stderr, refused.returncode), expected_reason)
                self.assertEqual(self._batch_file_snapshot(state), before)
                self.assertFalse((state / "runs" / f"{run_id}-2").exists())
                self.assertFalse(self.workro_log.exists())

        _, stderr = single.communicate(input="\n", timeout=60)
        self.assertEqual(single.returncode, 0, stderr)

    def test_sigkill_batch_driver_allows_resume_and_manifest_check(self):
        cmd = self._batch_cmd(*self._dep_specs("depc"), run_id="killbatch")
        first = self._paused_with_ready("ready-c", PAUSE_AFTER_TASK_START, *cmd)
        self.assertTrue((self.state_dir / "run-metadata.json").is_file())
        self.assertTrue((self.state_dir / "runs" / "killbatch-1" / "engine.json").is_file())
        self.assertFalse((self.state_dir / "runs" / "killbatch-2").exists())
        self.assertBusy(self.state_dir / "batch-locks" / "killbatch")
        self.assertBusy(self.state_dir / "runs" / "killbatch-1")

        first.kill()
        self.assertEqual(first.wait(timeout=10), -signal.SIGKILL)

        resumed = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue((self.state_dir / "runs" / "killbatch-1" / "engine.json").is_file())
        self.assertTrue((self.state_dir / "runs" / "killbatch-2" / "engine.json").is_file())
        metadata = json.loads((self.state_dir / "run-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(
            metadata["manifest_node_map"],
            {"depc-in": "killbatch-1-impl", "depc-out": "killbatch-2-impl"},
        )
        opened = [
            row[1] for row in self._read_log(self.workro_log)
            if len(row) >= 2 and row[0] == "open-pr"
        ]
        self.assertEqual(sorted(opened), ["killbatch-1-impl", "killbatch-2-impl"])

    def test_different_batch_id_in_same_state_dir_runs_while_first_held(self):
        cmd_a = self._batch_cmd({"id": "ba-task", "depends_on": []}, run_id="batch-a")
        cmd_b = self._batch_cmd({"id": "bb-task", "depends_on": []}, run_id="batch-b")
        first = self._paused_with_ready("ready-e", PAUSE_IN_FIRST_TASK, *cmd_a)
        self.assertBusy(self.state_dir / "batch-locks" / "batch-a")

        second = subprocess.run(cmd_b, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn("run_busy", second.stderr)

        _, stderr = first.communicate(input="\n", timeout=60)
        self.assertEqual(first.returncode, 0, stderr)

    def test_bench_report_lists_only_task_run_directories_after_batch(self):
        from workro import bench_report
        cmd = self._batch_cmd(*self._dep_specs("rep"), run_id="repbatch")
        proc = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.state_dir / "batch-locks" / "repbatch" / "run.lock").is_file())
        self.assertEqual(
            sorted(p.name for p in (self.state_dir / "runs").iterdir()),
            ["repbatch-1", "repbatch-2"],
        )

        report = bench_report.build_bench_report(self.state_dir)
        run_ids = [row["run_id"] for row in report["runs"]]
        self.assertEqual(run_ids, ["repbatch-1", "repbatch-2"])
        self.assertNotIn("repbatch", run_ids)
        self.assertNotIn("batch-locks", run_ids)

        rendered = json.loads(bench_report.render_bench_report(self.state_dir, as_json=True))
        self.assertEqual([row["run_id"] for row in rendered["runs"]], ["repbatch-1", "repbatch-2"])

    def test_unstarted_batch_task_stays_new_and_runs_new_start_check(self):
        trace_file = self.tmp / "start-trace.jsonl"
        trace_file.unlink(missing_ok=True)
        cmd = self._batch_cmd(*self._dep_specs("newcheck"), run_id="newbatch")
        proc = self._paused_with_ready("ready-g", TRACE_NEW_TASK_START, str(trace_file), *cmd)

        self.assertBusy(self.state_dir / "batch-locks" / "newbatch")
        self.assertTrue((self.state_dir / "runs" / "newbatch-1" / "engine.json").is_file())
        self.assertFalse((self.state_dir / "runs" / "newbatch-2").exists())

        _, stderr = proc.communicate(input="\n", timeout=60)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertTrue((self.state_dir / "runs" / "newbatch-2" / "engine.json").is_file())

        rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        by_run = {row["run_id"]: row for row in rows}
        self.assertIn("newbatch-2", by_run)
        self.assertFalse(by_run["newbatch-2"]["existed_before"])
        self.assertFalse(by_run["newbatch-2"]["read_called"])
        self.assertTrue(by_run["newbatch-2"]["write_called"])
        self.assertTrue(by_run["newbatch-2"]["engine_json_after"])
