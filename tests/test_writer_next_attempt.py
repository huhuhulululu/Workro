"""A cloud or paired-host writer that ended without a delivery gets another attempt in the same drive."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_s9_stop_verb as stop_verb
from tests._helpers_cli_run import git_identity_env
from tests.test_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import accept, cli, ledger, orca_remote, slot_hold, slots
from workro.accept_policy import ReviewNeedsHuman
from workro.host_reservations import unknown_submitted_nodes

ROOT = Path(__file__).resolve().parents[1]
NODE = "order-impl"
TIP = "c" * 40
NONE = "claude_cloud_no_delivery:session=ended:branch_sha=absent"


class Killed(BaseException):
    pass


def cloud(reason=NONE, *, state="failed", status="failed", released=True, before="pre_head:absent", exit_code=1):
    return dict(placement="claude_cloud", submit=before, released=released,
                receipt=dict(state=state, status=status, reason=reason, exit_code=exit_code))


DELIVERS = cloud("pushed", state="completed", status="completed", released=False, exit_code=0)
LOCAL, PAIRED = dict(placement="local"), dict(placement="remote-a")
PAIRED_FAILED = dict(PAIRED, worker_state="failed")
ALWAYS = (0, 1e9)


class WriterNextAttemptTests(stop_verb.StopVerbTests):
    """Drive one writer with the real next, plan and stop commands and scripted sessions."""

    def setUp(self):
        super().setUp()
        self._write_configs(orca_block=self._remote_orca_block())
        self.bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(self.bare))
        self.git("init", "-q", str(self.repo_dir))
        (self.repo_dir / "note.txt").write_text("base\n")
        self.git("-C", str(self.repo_dir), "add", ".")
        self.git("-C", str(self.repo_dir), "commit", "-qm", "base")
        self.base = self.git("-C", str(self.repo_dir), "rev-parse", "HEAD")
        path = self.config_dir / "local-exec.json"
        config = json.loads(path.read_text())
        config["repo_push_urls"][self.REPO] = self.bare.as_uri()
        path.write_text(json.dumps(config))
        self.history = ledger.Ledger(str(self.state_dir))
        self.lanes = [f"lane-{n}" for n in range(1, 9)]
        self.now, self.kill, self.calls, self.specs, self.shows = 0.0, None, [], [], 0
        self.stop_works, self.before_stop = True, lambda submit: None
        self.revision, self.review_state = (self.base, ""), {}
        self.task = SimpleNamespace(review_deadline=None)

    def git(self, *args):
        return subprocess.run(["git", *args], env=git_identity_env(self.home_dir, isolate_config=True),
                              check=True, capture_output=True, text=True).stdout.strip()

    def events(self, kind=None):
        return [ev for ev in self.history.read_events() if ev.get("node") == NODE and kind in (None, ev["type"])]

    def attempts(self):
        return [ev["attempt"] for ev in self.events("claim")]

    def rows(self, *rows):
        self.history.append_many([{**self.bound, "timestamp": 1700000000.0, **row} for row in rows])

    def _sleep(self, seconds):
        self.now += seconds

    def _show(self, cmd):
        did = cmd[cmd.index("--dispatch") + 1]
        script = self.script[self.bound["attempt"] - 1]
        result = {"dispatchId": did, "state": script.get("worker_state", "running"), "waitingOnHuman": self._waits(script)}
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "result": result}), "")

    def _waits(self, script):
        start, end = script.get("waits", (0, 0))
        return start <= self.now < end

    def _sh(self, cmd, env, timeout=None, **_kwargs):
        reply = lambda code, **doc: subprocess.CompletedProcess(cmd, code, json.dumps(doc), "")
        accept.review_time_remaining(self.task.review_deadline)
        if cmd[0] != "workro":
            self.shows += 1
            if self.now < self.script[self.bound["attempt"] - 1].get("unreadable_from", 1e9):
                return self._show(cmd)
            self.now += timeout
            with patch.object(subprocess, "Popen", side_effect=subprocess.TimeoutExpired(cmd, timeout)):
                return accept.run_review_bounded(cmd, env, None, timeout, lambda: None)
        verb = cmd[3]
        self.calls.append(cmd[3:])
        if self.kill and self.kill[0] == verb:
            self.kill = (verb, self.kill[1] - 1)
            if not self.kill[1]:
                self.kill = None
                raise Killed
        if verb == "route":
            claim = self.events("claim")[-1]
            burned = cli.failed_lanes_after_submit(self.events(), NODE, claim["attempt"], fence=claim["fence"])
            lane = next((lane for lane in self.lanes if lane not in burned), None)
            if lane is None:
                return reply(1, routed=False, reason="all_lanes_failed", excluded=[])
            script = self.script[claim["attempt"] - 1]
            self.bound = {key: claim[key] for key in ("node", "attempt", "fence")}
            self.bound.update(graph=NODE, node_type="implement", agent="codex", model="gpt-5.4", family="openai", effort="high")
            placement = script.get("lane_placements", {}).get(lane, script["placement"])
            chosen = dict(lane=lane, placement=placement, agent="codex", model="gpt-5.4", family="openai")
            self.rows(dict(chosen, type="route", reason="routed"))
            return reply(0, routed=True, decision=dict(chosen, lane_id=lane))
        if verb == "dispatch":
            return self._dispatch(cmd, reply)
        if verb == "collect" and self.submit["placement"] != PAIRED["placement"]:
            script, submit = self.script[self.bound["attempt"] - 1], self.events("submit")[-1]
            receipt = {**script["receipt"], "type": "receipt", "sample_ref": submit["sample_ref"], "lane": submit["lane"], "placement": "claude_cloud"}
            if receipt["status"] == "completed":
                receipt["commit"] = TIP
            released = [dict(type="worker_release", status="released", state="released", sample_ref=submit["sample_ref"], placement="claude_cloud"),
                        dict(type="release", status="attempt_failed", reason=receipt["reason"])] if script["released"] else []
            self.rows(receipt, *released)
            status = {"completed": "completed", "needs_human": "needs_human"}.get(receipt["status"], "failed")
            return reply(status != "completed", status=status, reason=receipt["reason"])
        if verb == "report":
            if self.script[self.bound["attempt"] - 1].get("delivers"):
                tip = self.git("-C", self.submit["worktree_path"], "rev-parse", "HEAD")
                self.rows(dict(type="receipt", status="completed", state="completed", exit_code=0,
                               sample_ref=self.submit["sample_ref"], commit=tip))
                return reply(0, status="completed")
            self.rows(dict(type="receipt", status="failed", state="failed", exit_code=1, sample_ref=self.submit["sample_ref"]),
                      dict(type="worker_release", status="released", state="released", sample_ref=self.submit["sample_ref"]))
            return reply(1, reason="failed")
        runner = None
        if verb == "collect":
            def runner(argv, **kwargs):
                if "worker-show" in argv:
                    return 0, self._show(argv).stdout, ""
                self.assertIn("worker-release", argv)
                return 0, "", ""
        if verb == "stop":
            self.before_stop(self.events("submit")[-1])
            runner, _ = self._make_stop_and_show_runner(self.events("submit")[-1]["sample_ref"],
                                                        post_stop_state="stopped" if self.stop_works else "running")
        out = io.StringIO()
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": env.get("WORKRO_NEXT_NODE", "")}), redirect_stdout(out):
            code = cli.main(cmd[1:], runner=runner)
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), "")

    def _dispatch(self, cmd, reply):
        attempt, script = self.bound["attempt"], self.script[self.bound["attempt"] - 1]
        if "refused" in script:
            return reply(1, dispatched=False, dispatch_outcome="refused", reason=script["refused"])
        route = self.events("route")[-1]
        placement, lane = route["placement"], route["lane"]
        self.specs.append(Path(cmd[cmd.index("--spec-file") + 1]).read_text())
        suffix = "" if attempt == 1 else f"-attempt-{attempt}"
        self.submit = dict(type="submit", status="submitted", state="submitted", placement=placement, lane=lane, repo=self.REPO,
                           sha=self.revision[0], sample_ref=f"ctx_writer{attempt}", branch=f"workro/{NODE}{suffix}")
        if placement == "local":
            # A local submit has the lane name as its placement and no lane field.
            del self.submit["lane"]
            worktree = self.root / f"worktree-{attempt}"
            self.git("clone", "-q", str(self.repo_dir), str(worktree))
            self.submit.update(placement=lane, worktree_path=str(worktree))
            self.submit["branch"] = cmd[cmd.index("--branch") + 1] if "--branch" in cmd else self.submit["branch"]
            script.get("work", lambda path: None)(worktree)
        elif placement == "remote-a":
            self.submit["reason"] = orca_remote.format_environment_binding("remote-a-env", attempt_id=attempt)
        else:
            self.submit["reason"] = script["submit"]
            if script.get("rate_limited"):
                self.rows(dict(type="receipt", state="before_submit_point", status="backpressure", exit_code=8,
                               placement=placement, branch=self.submit["branch"]))
            retries = sum(ev.get("exit_code") == 8 for ev in self.events("receipt"))
            if retries:
                self.submit["branch"] = f"workro/{NODE}-attempt-{attempt + retries}"
        self.rows(self.submit)
        return reply(0, dispatched=True, status="submitted", dispatch_id=self.submit["sample_ref"])

    def drive(self, *script, retry_failed=False):
        """Return the placement, or None after a stop. A second call is a resume in a new process."""
        self.script = script or self.script
        driver = runpy.run_path(str(ROOT / "bin" / "workro-run"))["main"].__globals__
        virtual = SimpleNamespace(sleep=self._sleep, time=lambda: 1700000000.0, monotonic=lambda: self.now)
        driver.update(sh=self._sh, time=virtual)
        run_dir = self.root / "run"
        run_dir.mkdir(exist_ok=True)
        base = ["workro", "--state-dir", str(self.state_dir)]
        options = SimpleNamespace(est_lines=None, retry_failed=retry_failed, timeout=100, poll_interval=10, implement_placement=None)
        time_left = lambda: accept.review_time_remaining(self.task.review_deadline)

        def run_ok(cmd, env, *_args, **_kwargs):
            time_left()
            script = self.script[self.bound["attempt"] - 1]
            if "inbox" in cmd:
                done = {"taskId": NODE, "dispatchId": self.submit["sample_ref"], "outcome": "succeeded" if script.get("delivers") else "failed"}
                return json.dumps({"ok": True, "result": {"messages": [{"type": "worker_done", "payload": done}]}})
            state = "succeeded" if script.get("delivers") else "failed" if script.get("ends") or self.now >= script.get("ends_at", 1e9) else "running"
            return json.dumps({"ok": True, "result": {"state": state, "waitingOnHuman": self._waits(script)}})

        def collect_local(*args, **kwargs):
            return accept.collect_local_review_aware(*args, run_ok=run_ok, fail=driver["fail"], review_time_left=time_left,
                                                     clock=lambda: self.now, sleep=self._sleep, **kwargs)

        owner = slot_hold._DriverSlots(self.history, str(self.config_dir))
        with patch.object(slot_hold, "_DriverSlots", return_value=owner):
            drive = slot_hold.node_driver(
                options, self.history, str(self.config_dir), {}, base, [*base, "status"], ["workro-run", "--resume"], run_dir, "orca",
                NODE, [None], self.review_state, self.root / "review.json", 600, self.task, None, False,
                batch_route_lock=Lock(), review_time_left=time_left, fmt_cmd=driver["fmt_cmd"], fail=driver["fail"],
                run_json=driver["run_json"], sh=self._sh, run_ok=run_ok, collect_local=collect_local, pinned_env=dict,
                publish_review=self.fail, writer_revision=lambda: self.revision, clock=lambda: self.now)
        handover = {"item_ref": NODE, "repo": self.REPO, "base_sha": self.base, "kind": "implement", "acceptance": ["true"],
                    "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z",
                    "owned_files": ["note.txt"], "source": {"plan_sha256": self.PLAN_SHA, "approval": "fixture"}}
        err, self.held = io.StringIO(), None
        with redirect_stderr(err), patch.object(slot_hold, "time", virtual):
            try:
                return drive(NODE, handover, lambda attempt, placement: f"Fixture task.{self.revision[1]}\n")
            except SystemExit:
                self.held = slots.snapshot(config_dir=self.config_dir).total
                return None
            finally:
                self.stderr = err.getvalue()
                # The end of a driver process, killed or not, frees the slots that it holds.
                while owner._held:
                    owner._held.popitem()[1][0].close()

    def assert_stopped(self, attempts, reason):
        self.assertEqual((len(self.attempts()), reason in self.stderr), (attempts, True), self.stderr)

    # A, E: a new lane and a new branch.
    def test_cloud_writer_without_a_branch_is_replaced_in_the_same_drive(self):
        self.assertEqual(self.drive(cloud(), DELIVERS), "claude_cloud")
        self.assertEqual([ev["lane"] for ev in self.events("route")], ["lane-1", "lane-2"])
        self.assertEqual([ev["branch"] for ev in self.events("submit")], [f"workro/{NODE}", f"workro/{NODE}-attempt-2"])
        self.assertIn(f"workro/{NODE}-attempt-2", self.calls[-2])

    def test_branch_still_at_its_old_commit_is_no_delivery(self):
        old = "d" * 40
        self.assertIsNotNone(self.drive(cloud(NONE.replace("absent", old), before=f"pre_head:{old}"), DELIVERS))

    def test_resume_of_a_ledger_with_the_rows_of_today(self):
        with patch.object(slot_hold, "MAX_UNDELIVERED_RETRIES", 0):
            self.assertIsNone(self.drive(cloud(), DELIVERS))
        self.assertEqual(self.events("supervisor_message"), [])
        self.assertIsNotNone(self.drive())
        self.assertEqual(self.attempts(), [1, 2])

    # B, G: the limit and the lanes.
    def test_two_without_a_delivery_then_a_delivery(self):
        self.assertIsNotNone(self.drive(cloud(), cloud(), DELIVERS))
        self.assertEqual(len({ev["lane"] for ev in self.events("route")}), 3)

    def test_three_without_a_delivery_stop_with_the_last_reason(self):
        last = NONE.replace("ended", "finished")
        self.assertIsNone(self.drive(cloud(), cloud(), cloud(last)))
        self.assert_stopped(3, last)
        self.assertIsNone(self.drive())
        self.assert_stopped(3, last)

    def test_no_other_lane_stops_with_the_last_reason(self):
        self.lanes = ["lane-1"]
        for _run in range(2):
            self.assertIsNone(self.drive(cloud(), DELIVERS))
            self.assert_stopped(2, NONE)
            self.assertEqual(len(self.events("submit")), 1)

    # C: a writer on the paired host.
    def test_paired_host_time_limit_with_a_confirmed_stop(self):
        self.assertEqual(self.drive(PAIRED, DELIVERS), "claude_cloud", self.stderr)
        self.assertEqual([call[0] for call in self.calls].count("stop"), 1)
        self.assertEqual(self.events("receipt")[0]["reason"], "operator_stopped")
        self.assertEqual(self.attempts(), [1, 2])

    def test_paired_host_status_call_that_times_out_at_the_limit(self):
        for start in (55, 60):  # the last poll is cut short by the limit, or only the call after it fails
            with self.subTest(start=start):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.drive(dict(PAIRED, unreadable_from=start), DELIVERS), "claude_cloud", self.stderr)
                self.assertEqual([call[0] for call in self.calls].count("stop"), 1)

    def test_unreadable_status_keeps_a_question_that_was_seen(self):
        self.assertIsNone(self.drive(dict(PAIRED, waits=ALWAYS, worker_state="succeeded", unreadable_from=55), DELIVERS))
        self.assert_stopped(1, "waiting_on_human")
        self.assertNotIn("stop", [call[0] for call in self.calls])
        # The same when an earlier driver process saw the question.
        self.tearDown()
        self.setUp()
        self.kill = ("collect", 1)
        with self.assertRaises(Killed):
            self.drive(dict(PAIRED, waits=ALWAYS), DELIVERS)
        self.now = 0.0
        self.assertIsNone(self.drive(dict(PAIRED, unreadable_from=55), DELIVERS))
        self.assert_stopped(1, "collect_timeout (waiting_on_human)")
        self.assertNotIn("stop", [call[0] for call in self.calls])

    def test_paired_host_time_limit_without_a_confirmed_stop(self):
        self.stop_works = False
        self.assertIsNone(self.drive(PAIRED, DELIVERS))
        self.assert_stopped(1, "collect_timeout (stop not confirmed)")
        self.assertFalse(self.events("release"))
        self.assertIn(NODE, unknown_submitted_nodes(self.history.read_events()))
        self.assertIsNone(self.drive())
        self.assertEqual(len(self.attempts()), 1)

    def test_paired_host_push_before_the_stop_is_a_delivery(self):
        self.before_stop = lambda submit: self.git("-C", str(self.repo_dir), "push", "-q", str(self.bare), f"HEAD:refs/heads/{submit['branch']}")
        self.assertIsNone(self.drive(PAIRED, DELIVERS))
        self.assert_stopped(1, "collect_timeout (writer stopped)")
        self.assertIsNone(self.drive())
        self.assert_stopped(1, slot_hold.WRITER_TIME_LIMIT)

    def test_paired_writer_that_waits_on_a_question_is_neither_stopped_nor_replaced(self):
        for state in ("running", "succeeded"):
            with self.subTest(state=state):
                self.tearDown()
                self.setUp()
                self.assertIsNone(self.drive(dict(PAIRED, waits=ALWAYS, worker_state=state), DELIVERS))
                self.assert_stopped(1, "waiting_on_human")
                self.assertIsNone(self.drive())
                self.assertNotIn("stop", [call[0] for call in self.calls])
                self.assertEqual(self.attempts(), [1])
                self.assertEqual([ev["status"] for ev in self.events("supervisor_message")], ["waiting_on_human"])

    def test_paired_writer_that_asked_earlier_is_not_replaced(self):
        for later, reason in ((PAIRED, "collect_timeout (writer stopped)"), (PAIRED_FAILED, "orca_worker_failed")):
            with self.subTest(reason=reason):
                self.tearDown()
                self.setUp()
                self.assertIsNone(self.drive(dict(PAIRED, waits=ALWAYS), DELIVERS))
                self.assertIsNone(self.drive(later, DELIVERS))
                self.assert_stopped(1, reason)
                self.assertIsNone(self.drive())
                self.assertEqual(self.attempts(), [1])

    # D: a local writer ends as before this change.
    def test_local_writer_is_neither_stopped_nor_replaced(self):
        cases = {"limit": (LOCAL, "timed out waiting for ctx_writer1", "timed out waiting for ctx_writer1"),
                 "ended": (dict(LOCAL, ends=True), f"report {NODE} failed", f"{NODE} stopped (exit_code=1): failed"),
                 "question": (dict(LOCAL, waits=ALWAYS), "timed out waiting for ctx_writer1", "timed out waiting for ctx_writer1")}
        for name, (first, reason, resumed) in cases.items():
            with self.subTest(case=name):
                self.tearDown()
                self.setUp()
                self.assertIsNone(self.drive(first, DELIVERS))
                self.assert_stopped(1, reason)
                self.assertEqual(self.held, 0 if name == "ended" else 1)
                self.assertIsNone(self.drive())
                self.assert_stopped(1, resumed)
                self.assertNotIn("stop", [call[0] for call in self.calls])
                self.assertEqual((self.shows, self.events("supervisor_message")), (0, []))

    def test_local_question_can_be_answered_after_the_run_stopped(self):
        self.assertIsNone(self.drive(dict(LOCAL, waits=ALWAYS), DELIVERS))
        self.assertEqual(self.drive(dict(LOCAL, delivers=True), DELIVERS), "local", self.stderr)
        self.assertEqual(self.attempts(), [1])

    def test_local_attempt_after_a_cloud_attempt_is_final(self):
        self.assertIsNone(self.drive(cloud(), dict(LOCAL, ends=True), DELIVERS))
        self.assert_stopped(2, f"report {NODE} failed")
        self.assertEqual([ev["branch"] for ev in self.events("submit")], [f"workro/{NODE}", f"workro/{NODE}-attempt-2"])
        self.assertIsNone(self.drive())
        self.assertEqual(self.attempts(), [1, 2])

    def test_released_paired_writer_is_replaced_only_if_its_branch_is_absent(self):
        for pushed in (False, True):
            with self.subTest(pushed=pushed):
                self.tearDown()
                self.setUp()
                if pushed:
                    self.git("-C", str(self.repo_dir), "push", "-q", str(self.bare), f"HEAD:refs/heads/workro/{NODE}")
                placement = self.drive(PAIRED_FAILED, DELIVERS)
                self.assertEqual(self.events("receipt")[0]["reason"], "orca_worker_failed")
                if pushed:
                    self.assertIsNone(placement)
                    self.assert_stopped(1, "orca_worker_failed")
                else:
                    self.assertEqual(placement, "claude_cloud", self.stderr)
                    self.assertEqual(self.attempts(), [1, 2])

    def test_resume_after_paired_worker_error_with_existing_release_rows(self):
        self.kill = ("collect", 1)
        with self.assertRaises(Killed):
            self.drive(PAIRED_FAILED, DELIVERS)
        submit = self.events("submit")[-1]
        binding = {key: submit[key] for key in ("sample_ref", "branch", "placement", "lane")}
        self.rows(dict(binding, type="receipt", status="failed", state="failed", reason="orca_worker_errored", exit_code=1),
                  dict(binding, type="worker_release", status="released", state="released"),
                  dict(binding, type="release", status="attempt_failed", reason="orca_worker_errored"))
        self.assertEqual(self.drive(), "claude_cloud", self.stderr)
        self.assertEqual([ev["lane"] for ev in self.events("submit")], ["lane-1", "lane-2"])

    def _commit(self, worktree):
        (worktree / "note.txt").write_text("changed\n")
        self.git("-C", str(worktree), "commit", "-qam", "work")

    def test_reroute_a_lane_that_would_reuse_a_branch(self):
        second = dict(DELIVERS, lane_placements={"lane-2": PAIRED["placement"]})
        self.assertIsNotNone(self.drive(dict(cloud(), rate_limited=True), second), self.stderr)
        self.assertEqual([ev["lane"] for ev in self.events("route")], ["lane-1", "lane-2", "lane-3"])
        self.assertEqual([ev["branch"] for ev in self.events("submit")],
                         [f"workro/{NODE}-attempt-2", f"workro/{NODE}-attempt-3"])

    def test_only_remaining_lane_would_reuse_the_failed_branch(self):
        self.lanes = ["lane-1", "lane-2"]
        self.assertIsNone(self.drive(dict(cloud(), rate_limited=True), PAIRED))
        self.assert_stopped(2, NONE)
        self.assertIsNone(self.drive())
        self.assert_stopped(2, NONE)
        self.assertEqual(len(self.events("submit")), 1)

    def test_local_delivery_after_a_rate_limited_writer_can_be_published(self):
        local = dict(LOCAL, work=self._commit, ends=True, delivers=True)
        self.assertEqual(self.drive(dict(cloud(), rate_limited=True), local), "local", self.stderr)
        prior, submit = self.events("submit")
        tip = self.events("receipt")[-1]["commit"]
        self.assertEqual((prior["branch"], submit["branch"]), (f"workro/{NODE}-attempt-2", f"workro/{NODE}"))
        accept.publish_writer_for_review(submit, tip, self.base, submit["worktree_path"], str(self.repo_dir),
                                         str(self.state_dir), "git", self.bare.as_uri(), None, lambda: None,
                                         repo=self.REPO, data_level="normal", base_branch="main")
        self.assertEqual(self.git("-C", str(self.bare), "rev-parse", f"refs/heads/{submit['branch']}"), tip)

    # F: every other end is final, with the reason of today.
    def test_other_ends_get_no_new_attempt(self):
        cases = {
            "pushed, bad base": cloud("cursor_head_not_descendant"),
            "pushed, branch moved": cloud(NONE.replace("absent", TIP)),
            "file outside the allowed files": cloud("cursor_out_of_scope", state="writer_unconfirmed", released=False),
            "ambiguous branch": cloud("claude_cloud_ambiguous_branch", state="writer_unconfirmed", released=False),
            "question": cloud("needs_human", state="writer_unconfirmed", status="needs_human", released=False, exit_code=20),
            "session still open": cloud("claude_cloud_collect_timeout", state="retryable_failed", status="backpressure", released=False, exit_code=124),
            "no release rows": cloud(released=False),
            "refused goal": dict(placement="claude_cloud", refused="claude_cloud_goal_refused"),
            "secret": dict(placement="claude_cloud", refused="remote_dispatch_secret_shape"),
            "policy": dict(placement="claude_cloud", refused="data_level_local_only"),
        }
        for name, script in cases.items():
            with self.subTest(case=name):
                self.tearDown()
                self.setUp()
                self.assertIsNone(self.drive(script, DELIVERS))
                self.assert_stopped(1, script.get("refused") or script["receipt"]["reason"])
                self.assertIsNone(self.drive())
                self.assertEqual(self.attempts(), [1])

    def test_operator_stop_is_final(self):
        for first in (LOCAL, PAIRED):
            with self.subTest(first=first["placement"]):
                self.tearDown()
                self.setUp()
                self.kill = ("stop", 1) if first is PAIRED else None
                if first is PAIRED:
                    with self.assertRaises(Killed):
                        self.drive(first, DELIVERS)
                else:
                    self.assertIsNone(self.drive(first, DELIVERS))
                self.assertEqual(self._sh(["workro", "--state-dir", str(self.state_dir), "stop", NODE, "--reason", "wrong goal"], {}).returncode, 0)
                self.assertIsNone(self.drive())
                self.assert_stopped(1, "operator_stopped")

    # H: rounds.
    def _reject(self, tip=TIP):
        self.rows(dict(type="reject", reason="review_rework", commit=tip, status="rejected"))
        self.revision = (tip, " Feedback: keep whitespace.")

    def test_attempts_without_a_delivery_are_not_rounds(self):
        script = (cloud(), cloud(), DELIVERS, DELIVERS, DELIVERS, DELIVERS)
        for _round in range(3):
            self.assertIsNotNone(self.drive(*script), self.stderr)
            self._reject()
        self.assertEqual(self.attempts(), [1, 2, 3, 4, 5])
        with self.assertRaisesRegex(ReviewNeedsHuman, "exhausted writer attempts"):
            self.drive()

    def test_rewrite_count_leaves_out_attempts_without_a_delivery(self):
        self.drive(cloud(), DELIVERS)
        accept.check_writer_budget(self.events(), NODE, True)

    def test_rework_round_keeps_its_base_feedback_and_clock(self):
        self.drive(DELIVERS, cloud(), DELIVERS)
        self._reject()
        self.review_state.update(started=accept.time.time() - 50, spent=30.0, escalation="same_writer")
        self.assertIsNotNone(self.drive(), self.stderr)
        for call in [call for call in self.calls if call[0] == "dispatch"][1:]:
            self.assertEqual(call[call.index("--base-sha") + 1], TIP)
        self.assertEqual(self.specs[1:], ["Fixture task. Feedback: keep whitespace.\n"] * 2)
        self.assertAlmostEqual(self.review_state["spent"], 80.0, delta=5.0)
        self.assertEqual(self.review_state["writer_expiry_attempt"], 3)

    def test_rework_writer_at_its_expiry(self):
        asks = dict(waits=ALWAYS)
        for writer, confirmed in ((LOCAL, False), (PAIRED, True), (PAIRED, False), (cloud(), False),
                                  (dict(LOCAL, **asks), False), (dict(PAIRED, **asks), False)):
            with self.subTest(writer=writer["placement"], confirmed=confirmed, asks="waits" in writer):
                self.tearDown()
                self.setUp()
                self.stop_works = confirmed
                self.drive(DELIVERS, writer, DELIVERS)
                self._reject(self.base)
                expired = lambda path, state, attempt, budget: (state.update(writer_expiry_attempt=attempt), (-1.0, accept.REWORK_WRITER_EXPIRED))[1]
                pause = accept.pause_review_clock
                by_attempt = lambda path, state, attempt, budget: (expired if attempt == 2 else pause)(path, state, attempt, budget)
                with patch.object(accept, "pause_review_clock", by_attempt):
                    if confirmed:
                        self.assertIsNotNone(self.drive())
                    else:
                        with self.assertRaisesRegex(ReviewNeedsHuman, "writer expiry"):
                            self.drive()
                self.assertEqual(len(self.attempts()), 3 if confirmed else 2)
                self.assertEqual(any(call[0] == "stop" for call in self.calls), writer is PAIRED)
                self.assertEqual("waiting_on_human" in self.stderr, writer["placement"] == "remote-a" and "waits" in writer)

    # I: a kill at each point of the step.
    def test_resume_of_last_round_after_release_before_no_delivery_marker(self):
        self.assertIsNotNone(self.drive(DELIVERS, DELIVERS, PAIRED_FAILED, DELIVERS))
        self._reject(self.base)
        self.assertIsNotNone(self.drive())
        self._reject(self.base)
        with patch.object(slot_hold, "record_undelivered", side_effect=Killed), self.assertRaises(Killed):
            self.drive()
        self.assertEqual(self.events("worker_release")[-1]["attempt"], 3)
        self.assertIsNotNone(self.drive(), self.stderr)
        self.assertEqual(self.attempts(), [1, 2, 3, 4])

    def test_kill_and_resume_make_the_same_attempts(self):
        for first in (cloud(), PAIRED_FAILED, PAIRED):
            for kill in (("next", 2), ("route", 2), ("dispatch", 2), ("next", 3), None):
                with self.subTest(first=first, kill=kill):
                    self.tearDown()
                    self.setUp()
                    self.kill = kill
                    record = slot_hold.record_undelivered if kill else unittest.mock.Mock(side_effect=Killed)
                    with self.assertRaises(Killed), patch.object(slot_hold, "record_undelivered", record):
                        self.drive(first, first, first, first)
                    self.assertIsNone(self.drive())
                    self.assertEqual(self.attempts(), [1, 2, 3], self.stderr)
                    self.assertEqual(len(self.events("submit")), 3)

    def test_first_answer_stands_when_a_branch_is_pushed_later(self):
        self.kill = ("next", 3)
        with self.assertRaises(Killed):
            self.drive(PAIRED_FAILED, PAIRED_FAILED, PAIRED_FAILED, DELIVERS)
        for submit in self.events("submit"):
            self.git("-C", str(self.repo_dir), "push", "-q", str(self.bare), f"HEAD:refs/heads/{submit['branch']}")
        self.assertIsNone(self.drive())
        self.assertEqual(self.attempts(), [1, 2, 3])


for _name in dir(stop_verb.StopVerbTests):
    if _name.startswith("test_"):
        setattr(WriterNextAttemptTests, _name, None)


class WriterNextAttemptEndToEndTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    """J: the real driver, CLI and collectors with fake sessions."""

    LATE = "late-commit"

    def _run(self, *, late):
        wrapper, session = self.tmp / "second-writer.sh", self.tmp / "first-writer.py"
        tips, _ = self._setup_multi_lane_stack(branches={"second": "fixture/second"}, dispatch_script=wrapper)
        bare = self.tmp / "remote.git"
        push = f'if [ "$1" != wait ]; then git -C {shlex.quote(str(bare))} update-ref refs/heads/workro/r-impl-attempt-2 {tips["second"]}; fi\n'
        if late:
            push += f'if [ "$1" != wait ]; then git -C {shlex.quote(str(bare))} update-ref refs/heads/workro/r-impl "$(cat {shlex.quote(str(self.tmp / self.LATE))})"; fi\n'
        _write_exec(wrapper, f"#!/bin/sh\nset -eu\n{push}exec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        # The first session ends at once. Its commit carries the trailer of its attempt and stays unpushed for now.
        _write_exec(session, f"""#!/usr/bin/python3
import json, os, pathlib, subprocess, sys
spec = json.load(open(sys.argv[sys.argv.index('--spec-file') + 1]))
sessions = pathlib.Path({str(self.state_dir)!r}, 'claude_sessions')
sessions.mkdir(mode=0o700, exist_ok=True)
(sessions / 'sess_first.json').write_text(json.dumps({{'dispatch_id': 'sess_first', 'status': 'ended'}}))
git = ['git', '-C', {str(bare)!r}, '-c', 'user.name=Fixture', '-c', 'user.email=fixture' + chr(64) + 'example.invalid']
late = subprocess.check_output([*git, 'commit-tree', {tips['second'] + '^{tree}'!r}, '-p', {self.base_sha!r}, '-m',
                                'late work\\n\\nWorkro-Attempt-UUID: ' + spec['attempt_uuid']], text=True).strip()
pathlib.Path({str(self.tmp / self.LATE)!r}).write_text(late)
print(json.dumps({{'ok': True, 'lane': 'claude-cloud', 'dispatch_id': 'sess_first', 'branch': spec['branch_out'], 'url': None}}))
""")
        lanes_path, routing_path, exec_path = (self.cfg_dir / f"{name}.json" for name in ("lanes", "routing", "local-exec"))
        lanes, routing, local_exec = (json.loads(path.read_text()) for path in (lanes_path, routing_path, exec_path))
        for lane in lanes["lanes"]:
            if lane["placement"] == "claude_cloud":
                lane.update(id="claude-cloud", priority=0, status="live", entry="claude --cloud", probe="fixture probe",
                            submit_point="claude_cloud_dispatch_invoked", reject_codes=[8, 64, 65, 66])
        for stage in lanes["stages"]:
            if stage["name"] == "review":
                stage["placement_constraint"] = "local_only"
        for rating in routing["ratings"]:
            rating["priority"] += 1
        writer = next(rating for rating in routing["ratings"] if rating["id"] == "rev-claude")
        routing["ratings"].insert(0, dict(writer, id="impl-claude", task_type="implement", effort="xhigh", priority=0,
                                        source="catalog/model-info.json#claude-fable-5-2/xhigh"))
        local_exec["claude_cloud"] = {"dispatch_script": str(session), "base": "main", "wait_timeout_s": 0.001, "poll_s": 0.001, "deadline_s": 600}
        for path, doc in ((lanes_path, lanes), (routing_path, routing), (exec_path, local_exec)):
            path.write_text(json.dumps(doc))
        proc = self._run_real_driver("r", {"FAKE_BRANCH": "workro/r-impl-attempt-2", "FAKE_WAIT_COMMIT": tips["second"]})
        return proc, tips["second"]

    def _check(self, *, late):
        proc, tip = self._run(late=late)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        writer = [ev for ev in events if ev.get("node") == "r-impl"]
        self.assertEqual([(ev["placement"], ev["branch"]) for ev in writer if ev["type"] == "submit"],
                         [("claude_cloud", "workro/r-impl"), ("agy_cloud", "workro/r-impl-attempt-2")])
        self.assertEqual([ev.get("commit") for ev in writer if ev["type"] == "receipt"], [None, tip])
        self.assertTrue(next(ev for ev in writer if ev["type"] == "receipt")["reason"].startswith("claude_cloud_no_delivery"))
        created = [json.loads(line)["argv"] for line in self.gh_log.read_text().splitlines()]
        self.assertEqual(sum(argv[:2] == ["pr", "create"] for argv in created), 1)
        return proc, tip

    def test_same_process_replaces_the_writer_and_opens_the_pull_request(self):
        self._check(late=False)

    def test_late_push_of_the_first_session_is_never_used(self):
        proc, tip = self._check(late=True)
        late = (self.tmp / self.LATE).read_text()
        bare = ["git", "-C", str(self.tmp / "remote.git")]
        self.assertEqual(subprocess.check_output([*bare, "rev-parse", "refs/heads/workro/r-impl"], text=True).strip(), late)
        self.assertNotEqual(late, tip)
        named = [path for path in self.state_dir.rglob("*") if path.is_file() and late.encode() in path.read_bytes()]
        self.assertEqual(named, [])
        self.assertNotIn(late, proc.stdout + proc.stderr + self.gh_log.read_text() + self.orca_log.read_text())


if __name__ == "__main__":
    unittest.main()
