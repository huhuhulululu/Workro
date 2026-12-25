"""A cloud writer that ended without a delivery gets another attempt in the same drive."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
from threading import Lock, Thread, current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests import test_s9_stop_verb as stop_verb
from tests._helpers_cli_run import git_identity_env
from tests.test_workro_run import FAKE_AGY_DISPATCH, REPO_KEY, _WorkroRunRealEndToEndBase, _write_exec
from workro import accept, cli, cursor_cloud, ledger, orca_remote, remote_dispatch, slot_hold, slots
from workro import exec_local
from workro.accept_policy import ReviewNeedsHuman
from workro.host_reservations import unknown_submitted_nodes

ROOT = Path(__file__).resolve().parents[1]
NODE = "order-impl"
TIP = "c" * 40
NONE = "claude_cloud_no_delivery:session=ended:branch_sha=absent"
REWORK_RULE = ("Add new commits on top of {}. Never amend, rebase, squash, reset or force push: "
               "that commit must stay an ancestor of the branch head.")


class Killed(BaseException):
    pass


def cloud(reason=NONE, *, placement="claude_cloud", state="failed", status="failed", released=True, before="pre_head:absent", exit_code=1):
    return dict(placement=placement, submit=before, released=released,
                receipt=dict(state=state, status=status, reason=reason, exit_code=exit_code))


def stall(*, stopped=True, during=lambda test: None, **receipt):
    """A Gemini cloud writer without progress. The collector's own function writes its rows, unless a receipt is given."""
    return dict(placement="agy_cloud", stopped=stopped, during=during, stall=receipt)


DELIVERS = cloud("pushed", state="completed", status="completed", released=False, exit_code=0)
LOCAL, PAIRED = dict(placement="local"), dict(placement="remote-a")
PAIRED_FAILED = dict(PAIRED, worker_state="failed")
ALWAYS = (0, 1e9)
STALL = remote_dispatch.REMOTE_STALL_REASON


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
        path.write_text(json.dumps(config))
        self.set_url(self.bare.as_uri())
        self.history = ledger.Ledger(str(self.state_dir))
        self.lanes = [f"lane-{n}" for n in range(1, 9)]
        self.capped = 0
        self.capacity_refused = set()
        self.now, self.kill, self.calls, self.specs, self.shows = 0.0, None, [], [], 0
        self.revision, self.review_state = (self.base, ""), {}
        self.task = SimpleNamespace(review_deadline=None)

    def set_url(self, url):
        path = self.config_dir / "local-exec.json"
        config = json.loads(path.read_text())
        config["repo_push_urls"][self.REPO] = url
        path.write_text(json.dumps(config))

    def push(self, attempt=1, *, commit=False):
        """Put the repository head, or a new commit on it, on the branch of an attempt."""
        if commit:
            self.git("-C", str(self.repo_dir), "commit", "-q", "--allow-empty", "-m", "late")
        suffix = "" if attempt == 1 else f"-attempt-{attempt}"
        self.git("-C", str(self.repo_dir), "push", "-q", str(self.bare), f"HEAD:refs/heads/workro/{NODE}{suffix}")

    def git(self, *args):
        return subprocess.run(["git", *args], env=git_identity_env(self.home_dir, isolate_config=True),
                              check=True, capture_output=True, text=True).stdout.strip()

    def events(self, kind=None):
        seat = getattr(self, "seat", NODE)
        return [ev for ev in self.history.read_events() if ev.get("node") == seat and kind in (None, ev["type"])]

    def attempts(self):
        return [ev["attempt"] for ev in self.events("claim")]

    def rows(self, *rows):
        self.history.append_many([{**self.bound, "timestamp": 1700000000.0, **row} for row in rows])

    def _sleep(self, seconds):
        self.now += seconds

    def _show(self, cmd):
        did = cmd[cmd.index("--dispatch") + 1]
        script = self.script[self.bound["attempt"] - 1]
        result = {"dispatchId": did, "state": script.get("worker_state", "running"), "waitingOnHuman": False}
        if "worker_liveness" in script:
            result["liveness"] = script["worker_liveness"]
        if "worker_stage" in script:
            result["stage"] = script["worker_stage"]
        if script.get("worker_waiting_unknown"):
            result["waitingOnHuman"] = "unknown"
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "result": result}), "")

    def _waits(self, script):
        start, end = script.get("waits", (0, 0))
        return start <= self.now < end

    def _sh(self, cmd, env, timeout=None, **_kwargs):
        reply = lambda code, **doc: subprocess.CompletedProcess(cmd, code, json.dumps(doc), "")
        accept.review_time_remaining(self.task.review_deadline)
        if cmd[0] != "workro":
            self.shows += 1
            return self._show(cmd)
        verb = cmd[3]
        self.calls.append(cmd[3:])
        if self.kill and self.kill[0] == verb:
            self.kill = (verb, self.kill[1] - 1)
            if not self.kill[1]:
                self.kill = None
                raise Killed
        if verb == "route":
            claim = self.events("claim")[-1]
            seat = getattr(self, "seat", NODE)
            burned = cli.failed_lanes_after_submit(self.events(), seat, claim["attempt"], fence=claim["fence"])
            lane = next((lane for lane in self.lanes if lane not in burned), None)
            if lane is None:
                return reply(1, routed=False, reason="all_lanes_failed", excluded=[])
            script = self.script[claim["attempt"] - 1]
            self.bound = {key: claim[key] for key in ("node", "attempt", "fence")}
            self.bound.update(graph=seat, node_type="implement",
                              agent="codex", model="gpt-5.4", family="openai", effort="high")
            placement = script.get("lane_placements", {}).get(lane, script["placement"])
            chosen = dict(lane=lane, placement=placement, agent="codex", model="gpt-5.4", family="openai")
            self.rows(dict(chosen, type="route", reason="routed"))
            return reply(0, routed=True, decision=dict(chosen, lane_id=lane))
        if verb == "dispatch":
            return self._dispatch(cmd, reply)
        if verb == "collect" and self.submit["placement"] == "agy_cloud":
            return self._collect_stalled(self.script[self.bound["attempt"] - 1], reply)
        if verb == "collect" and self.submit["placement"] != PAIRED["placement"]:
            script, submit = self.script[self.bound["attempt"] - 1], self.events("submit")[-1]
            receipt = {**script["receipt"], "type": "receipt", "sample_ref": submit["sample_ref"], "lane": submit["lane"], "placement": script["placement"]}
            if receipt["status"] == "completed":
                receipt["commit"] = TIP
            released = [dict(type="worker_release", status="released", state="released", sample_ref=submit["sample_ref"], placement=script["placement"]),
                        dict(type="release", status="attempt_failed", reason=receipt["reason"], sample_ref=submit["sample_ref"])] if script["released"] else []
            if released:
                released[0]["reason"] = receipt["reason"]
                released[0]["sample_ref"] = submit["sample_ref"]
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
            runner, _ = self._make_stop_and_show_runner(self.events("submit")[-1]["sample_ref"])
        out = io.StringIO()
        clock = SimpleNamespace(sleep=self._sleep, time=lambda: 1700000000.0, monotonic=lambda: self.now)
        with patch.object(remote_dispatch, "time", clock), patch.dict(os.environ, {"WORKRO_NEXT_NODE": env.get("WORKRO_NEXT_NODE", "")}), redirect_stdout(out):
            code = cli.main(cmd[1:], runner=runner)
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), "")

    def _collect_stalled(self, script, reply):
        submit = self.events("submit")[-1]
        script["during"](self)
        if script["stall"]:
            self.rows(dict(script["stall"], type="receipt", exit_code=1, sample_ref=submit["sample_ref"], placement="agy_cloud", lane=submit["lane"]))
            return reply(1, status="failed", reason=script["stall"]["reason"])
        execution, placement, error = remote_dispatch.load_submitted_remote_execution(self.history.read_events(), NODE)
        self.assertIsNone(error)
        with patch.object(remote_dispatch, "_stop_agy_review", return_value=script["stopped"]), self.history.exclusive_lock():
            result = remote_dispatch._record_remote_stall(
                execution, self.history, None, submit["sample_ref"], NODE, submit["branch"], eff_placement=placement,
                rec_ts=1700000000.0, timeout=1.0, runner=None, rules_digest=None, load_delta=None)
        return reply(1, status="failed", reason=result.reason)

    def _dispatch(self, cmd, reply):
        attempt, script = self.bound["attempt"], self.script[self.bound["attempt"] - 1]
        if self._waits(dict(waits=script.get("capped", (0, 0)))):
            self.capped += 1
            return reply(1, **script["cap"])
        route = self.events("route")[-1]
        if "refused" in script:
            return reply(1, dispatched=False, dispatch_outcome="refused", reason=script["refused"])
        if script.get("refuse_once") and attempt not in self.capacity_refused:
            self.capacity_refused.add(attempt)
            self.rows(dict(type="receipt", state="before_submit_point", status="backpressure",
                           reason="before_submit_point:external_procs_saturated", placement="local", lane=route["lane"]))
            return reply(1, dispatched=False, submitted=False, status="backpressure", reason="external_procs_saturated")
        placement, lane = route["placement"], route["lane"]
        if lane == script.get("unlaunchable"):
            reason = script.get("refusal", "remote_dispatch_exec_failed")
            pending = [dict(type="claim", status="write_ahead", state="write_ahead", placement=placement, lane=lane),
                       dict(type="receipt", state="before_submit_point", status="submit_not_started",
                            reason=f"before_submit_point:{reason}", placement=placement, lane=lane)]
            if script.get("killed_after_receipt"):
                self.rows(*pending)
                raise Killed
            self.rows(*pending, dict(type="dispatch_failed", status="pre_submit_failure", reason=reason, lane=lane))
            return reply(1, dispatched=False, submitted=False, status="before_submit_point", reason=reason,
                         failure_class="pre_submit_failure")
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
        elif placement == "agy_cloud":
            self.submit["reason"] = remote_dispatch.HOST_BINDING_NONE
        else:
            self.submit["reason"] = script.get("submit", "pre_head:absent")
            if script.get("rate_limited"):
                self.rows(dict(type="receipt", state="before_submit_point", status="backpressure", exit_code=8,
                               placement=placement, branch=self.submit["branch"]))
            retries = sum(ev.get("exit_code") == 8 for ev in self.events("receipt"))
            if retries:
                self.submit["branch"] = f"workro/{NODE}-attempt-{attempt + retries}"
        self.rows(self.submit)
        return reply(0, dispatched=True, status="submitted", dispatch_id=self.submit["sample_ref"])

    def drive(self, *script, retry_failed=False, seat=None, handover=None, publish_review=None):
        """Return the placement, or None after a stop. A second call is a resume in a new process."""
        seat = seat or NODE
        self.seat = seat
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
                publish_review=publish_review or self.fail, writer_revision=lambda: self.revision, clock=lambda: self.now)
        handover = handover or {"item_ref": NODE, "repo": self.REPO, "base_sha": self.base, "kind": "implement", "acceptance": ["true"],
                                "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z",
                                "owned_files": ["note.txt"], "source": {"plan_sha256": self.PLAN_SHA, "approval": "fixture"}}
        err, self.held = io.StringIO(), None
        slot_threads = []

        def slot_thread(**kwargs):
            thread = Thread(**kwargs)
            slot_threads.append(thread)
            return thread

        with redirect_stderr(err), patch.object(slot_hold, "time", virtual), patch.object(slot_hold, "Thread", slot_thread):
            try:
                return drive(seat, handover, lambda attempt, placement: f"Fixture task.{self.revision[1]}\n")
            except SystemExit:
                self.held = slots.snapshot(config_dir=self.config_dir).total
                return None
            finally:
                # A resumed local collection takes its slot in a thread, which writes a slot file.
                for thread in slot_threads:
                    thread.join()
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

    def test_finished_cloud_refusals_start_one_attempt_on_a_fresh_branch(self):
        for placement in ("cursor_cloud", "claude_cloud"):
            for reason in ("cursor_head_not_descendant", "cursor_empty_change", "cursor_out_of_scope"):
                with self.subTest(placement=placement, reason=reason):
                    self.tearDown()
                    self.setUp()
                    refused = cloud(reason, placement=placement)
                    self.assertEqual(self.drive(refused, DELIVERS), "claude_cloud", self.stderr)
                    submits = self.events("submit")
                    self.assertEqual([event["branch"] for event in submits],
                                     [f"workro/{NODE}", f"workro/{NODE}-attempt-2"])
                    self.assertEqual([event["sha"] for event in submits], [self.base, self.base])
                    self.assertIn({
                        "cursor_head_not_descendant": "the head was not a descendant of the base commit",
                        "cursor_empty_change": "it changed nothing",
                        "cursor_out_of_scope": "it changed files outside the allowed files",
                    }[reason], self.specs[-1])
                    self.assertEqual([ev["type"] for ev in self.events("receipt")[:1]], ["receipt"])
                    self.assertEqual([ev["type"] for ev in self.events() if ev["type"] in ("worker_release", "release")][:2],
                                     ["worker_release", "release"])

    def test_three_refused_results_end_after_third_attempt(self):
        reason = "cursor_empty_change"
        scripts = [cloud(reason) for _ in range(3)]
        with self.assertRaisesRegex(ReviewNeedsHuman, "exhausted writer attempts.*cursor_empty_change"):
            self.drive(*scripts)
        self.assertEqual(len(self.attempts()), 3)
        self.assertIn(reason, str(self.stderr) + str(self.events()))
        with self.assertRaisesRegex(ReviewNeedsHuman, "exhausted writer attempts.*cursor_empty_change"):
            self.drive()
        self.assertEqual(self.attempts(), [1, 2, 3])
        self.assertEqual(len(self.events("submit")), 3)

    def test_review_rejection_and_refused_results_share_the_three_attempt_budget(self):
        self.assertEqual(self.drive(DELIVERS), "claude_cloud")
        self._reject(TIP)
        with self.assertRaisesRegex(ReviewNeedsHuman, "exhausted writer attempts.*cursor_empty_change"):
            self.drive(DELIVERS, cloud("cursor_empty_change"), cloud("cursor_empty_change"))
        self.assertEqual(self.attempts(), [1, 2, 3])
        self.assertEqual(len(self.events("submit")), 3)

    def test_resume_after_refusal_release_before_next_claim_makes_one_attempt(self):
        self.kill = ("next", 2)
        with self.assertRaises(Killed):
            self.drive(cloud("cursor_out_of_scope"), DELIVERS)
        self.assertEqual([ev["type"] for ev in self.events() if ev["type"] in ("worker_release", "release")],
                         ["worker_release", "release"])
        self.assertEqual(self.drive(), "claude_cloud", self.stderr)
        self.assertEqual(self.attempts(), [1, 2])

    def test_refused_receipt_requires_both_release_rows(self):
        binding = dict(node=NODE, attempt=1, fence=1, sample_ref="agent-1")
        receipt = dict(type="receipt", placement="cursor_cloud", state="failed", status="failed", reason="cursor_empty_change")
        releases = (dict(type="worker_release", status="released", reason="cursor_empty_change"),
                    dict(type="release", status="attempt_failed", reason="cursor_empty_change"))
        for missing in releases:
            events = [dict(binding, type="submit", status="submitted"), dict(binding, **receipt)]
            events.extend(dict(binding, **release) for release in releases if release["type"] != missing["type"])
            self.assertIsNone(slot_hold._released_refused_writer_reason(events, NODE))
    def test_refused_result_in_rework_keeps_feedback_and_base(self):
        self.assertEqual(self.drive(DELIVERS, DELIVERS), "claude_cloud")
        self._reject(TIP)
        self.assertEqual(self.drive(DELIVERS, cloud("cursor_empty_change"), DELIVERS), "claude_cloud", self.stderr)
        self.assertEqual(self.events("submit")[-1]["sha"], TIP)
        self.assertIn("Feedback: keep whitespace.", self.specs[-1])
        self.assertIn("it changed nothing", self.specs[-1])

    def test_branch_still_at_its_old_commit_is_no_delivery(self):
        old = "d" * 40
        self.assertIsNotNone(self.drive(cloud(NONE.replace("absent", old), before=f"pre_head:{old}"), DELIVERS))

    def test_resume_of_a_ledger_with_the_rows_of_today(self):
        with patch.object(slot_hold, "MAX_UNDELIVERED_RETRIES", 0):
            self.assertIsNone(self.drive(cloud(), DELIVERS))
        self.assertEqual(self.events("supervisor_message"), [])
        self.assertIsNotNone(self.drive())
        self.assertEqual(self.attempts(), [1, 2])

    # B: a closed Gemini stall.
    def test_closed_stall_is_replaced_in_the_same_drive_and_after_a_resume(self):
        for killed in (False, True):
            with self.subTest(killed=killed):
                self.tearDown()
                self.setUp()
                if killed:
                    with patch.object(slot_hold, "record_undelivered", side_effect=Killed), self.assertRaises(Killed):
                        self.drive(stall(), DELIVERS)
                    self.assertEqual(self.events("release")[-1]["reason"], STALL)
                self.assertEqual(self.drive(stall(), DELIVERS), "claude_cloud", self.stderr)
                self.assertEqual([ev["lane"] for ev in self.events("route")], ["lane-1", "lane-2"])
                self.assertEqual([ev["branch"] for ev in self.events("submit")], [f"workro/{NODE}", f"workro/{NODE}-attempt-2"])

    def test_closed_stall_with_the_branch_still_at_its_old_commit(self):
        self.push()
        self.assertEqual(self.drive(stall(), DELIVERS), "claude_cloud", self.stderr)
        self.assertEqual(self.attempts(), [1, 2])

    def test_closed_stall_with_a_push_stays_terminal_after_branch_deletion(self):
        self.assertIsNone(self.drive(stall(during=lambda test: test.push(commit=True)), DELIVERS))
        self.assert_stopped(1, STALL)
        self.git("-C", str(self.bare), "update-ref", "-d", f"refs/heads/workro/{NODE}")
        self.assertIsNone(self.drive())
        self.assert_stopped(1, STALL)

    def test_dispatch_after_interruption_replaces_the_branch_baseline(self):
        self.push()
        self.kill = ("dispatch", 1)
        with self.assertRaises(Killed):
            self.drive(stall(during=lambda test: test.push()), DELIVERS)
        self.git("-C", str(self.bare), "update-ref", "-d", f"refs/heads/workro/{NODE}")
        self.assertIsNone(self.drive())
        self.assert_stopped(1, STALL)

    def test_unreadable_baseline_supersedes_an_earlier_commit(self):
        self.push()
        self.kill = ("dispatch", 1)
        with self.assertRaises(Killed):
            self.drive(stall(during=lambda test: test.set_url(test.bare.as_uri())), DELIVERS)
        self.set_url((self.root / "missing.git").as_uri())
        self.assertIsNone(self.drive())
        self.assert_stopped(1, STALL)

    def test_baseline_without_fence_is_recorded_once(self):
        branch = f"workro/{NODE}"
        for claim in ({"attempt": 1}, {"attempt": 1, "fence": None}, {"attempt": 1, "fence": 2}):
            slot_hold.note_branch_before(self.history, self.config_dir, NODE, claim, self.REPO, branch)
        rows = self.events("supervisor_message")
        self.assertEqual([row["reason"] for row in rows], ["pre_head:absent"] * 2)
        self.assertNotIn("fence", rows[0])
        self.assertEqual(rows[1]["fence"], 2)

    def test_failed_lookup_records_unreadable_before_dispatch(self):
        self.push()
        self.kill = ("dispatch", 1)
        with self.assertRaises(Killed):
            self.drive(stall(), DELIVERS)
        with patch.object(remote_dispatch, "_ls_remote_commit", side_effect=[OSError(), (self.base, None)]):
            self.assertIsNone(self.drive())
        self.assert_stopped(1, STALL)
        self.assertEqual(len(self.events("submit")), 1)
        baselines = [ev["reason"] for ev in self.events("supervisor_message") if ev["status"] == slot_hold.WRITER_BRANCH_BEFORE]
        self.assertEqual(baselines, [f"pre_head:{self.base}", "pre_head:unreadable"])
        self.assertEqual(self.stderr.count("writer branch baseline unreadable"), 1)

    def test_baseline_ledger_errors_are_diagnostic_only(self):
        for method, error in (("read_events", ledger.LedgerError("invalid ledger")), ("append", OSError())):
            with self.subTest(method=method):
                stderr = io.StringIO()
                with patch.object(self.history, method, side_effect=error), redirect_stderr(stderr):
                    slot_hold.note_branch_before(self.history, self.config_dir, NODE, {"attempt": 1}, self.REPO, f"workro/{NODE}")
                self.assertEqual(stderr.getvalue().splitlines(), ["workro-run: writer branch baseline unreadable (ledger access)"])
                self.assertEqual(self.events("supervisor_message"), [])

    def test_capped_dispatch_looks_at_the_branch_once(self):
        caps = {
            "polled in run_json": dict(dispatched=False, dispatch_outcome="refused", reason="workro_inflight_cap"),
            "polled through a new route": dict(status="backpressure", submitted=False, reason="pool_cap_reached",
                                               receipt=dict(kind="before_submit_point", reason="pool_cap_reached")),
        }
        read = remote_dispatch._ls_remote_commit
        baselines = lambda: [ev["reason"] for ev in self.events("supervisor_message") if ev["status"] == slot_hold.WRITER_BRANCH_BEFORE]
        for name, cap in caps.items():
            with self.subTest(case=name):
                self.tearDown()
                self.setUp()
                self.push()
                with patch.object(remote_dispatch, "_ls_remote_commit", side_effect=read) as lookup:
                    self.assertIsNone(self.drive(dict(stall(), capped=ALWAYS, cap=cap), DELIVERS))
                    self.assertGreater(self.capped, 10)
                    self.assertEqual((baselines(), lookup.call_count), ([f"pre_head:{self.base}"], 1))
                    # A resume looks again. The same answer adds no row, and the baseline still proves the stall.
                    self.assertEqual(self.drive(dict(stall(), capped=(0, self.now + 20), cap=cap), DELIVERS), "claude_cloud", self.stderr)
                    self.assertEqual((baselines(), lookup.call_count), ([f"pre_head:{self.base}"], 3))
                self.assertEqual(self.attempts(), [1, 2])

    def test_other_stalls_get_no_new_attempt(self):
        broken = lambda test: test.set_url((test.root / "missing.git").as_uri())
        text = dict(status="failed", state="writer_unconfirmed")
        cases = {
            "stop unconfirmed": (stall(stopped=False), f"{STALL}:stop_unconfirmed"),
            "writer unconfirmed": (stall(reason=STALL, **text), STALL),
            "asked": (stall(reason="needs_human", status="needs_human", state="writer_unconfirmed"), "needs_human"),
            "other failure": (stall(reason="remote_wait_failed", **text), "remote_wait_failed"),
            "unreadable branch": (stall(during=broken), STALL),
            "commit on the branch": (stall(during=lambda test: test.push(commit=True)), STALL),
            "branch at the base": (stall(during=lambda test: test.push()), STALL),
            "old branch moved": (stall(during=lambda test: test.push(commit=True)), STALL),
        }
        for name, (script, reason) in cases.items():
            with self.subTest(case=name):
                self.tearDown()
                self.setUp()
                if name == "old branch moved":
                    self.push()
                for _run in range(2):
                    self.assertIsNone(self.drive(script, DELIVERS))
                    self.assert_stopped(1, reason)

    # C, G: the limit and the lanes.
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

    # D: a writer on the paired host or a local writer ends as before this change.
    def test_paired_writer_is_neither_stopped_nor_replaced(self):
        cases = ((PAIRED, "collect_timeout", "unknown_submitted"), (PAIRED_FAILED, "orca_worker_failed", "orca_worker_failed"))
        for first, reason, resumed in cases:
            with self.subTest(reason=reason):
                self.tearDown()
                self.setUp()
                self.assertIsNone(self.drive(first, DELIVERS))
                self.assert_stopped(1, reason)
                self.assertIsNone(self.drive())
                self.assert_stopped(1, resumed)
                self.assertNotIn("stop", [call[0] for call in self.calls])
                self.assertEqual((self.shows, self.events("supervisor_message")), (0, []))

    def test_paired_attempt_after_a_cloud_attempt_is_final(self):
        self.assertIsNone(self.drive(cloud(), PAIRED_FAILED, DELIVERS))
        self.assert_stopped(2, "orca_worker_failed")
        self.assertEqual([ev["branch"] for ev in self.events("submit")], [f"workro/{NODE}", f"workro/{NODE}-attempt-2"])
        self.assertIsNone(self.drive())
        self.assertEqual(self.attempts(), [1, 2])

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

    def test_drive_only_joins_its_own_slot_threads(self):
        with patch.object(current_thread(), "join", side_effect=AssertionError("joined the test runner")):
            with ThreadPoolExecutor(max_workers=1) as runner:
                self.assertEqual(runner.submit(self.drive, cloud(), DELIVERS).result(), "claude_cloud")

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
            "refused without release rows": cloud("cursor_out_of_scope", released=False),
            "ambiguous branch": cloud("claude_cloud_ambiguous_branch", state="writer_unconfirmed", released=False),
            "question": cloud("needs_human", state="writer_unconfirmed", status="needs_human", released=False, exit_code=20),
            "session still open": cloud("claude_cloud_collect_timeout", state="retryable_failed", status="backpressure", released=False, exit_code=124),
            "cursor status never finished": cloud("cursor_cloud_collect_timeout", placement="cursor_cloud", state="retryable_failed", status="backpressure", released=False, exit_code=124),
            "no release rows": cloud(released=False),
            "refused goal": dict(placement="claude_cloud", refused="claude_cloud_goal_refused"),
            "secret": dict(placement="claude_cloud", refused="remote_dispatch_secret_shape"),
            "policy": dict(placement="claude_cloud", refused="data_level_local_only"),
        }
        for name, script in cases.items():
            with self.subTest(case=name):
                self.tearDown()
                self.setUp()
                if name == "pushed, bad base":
                    self.assertEqual(self.drive(script, DELIVERS), "claude_cloud", self.stderr)
                    self.assertEqual(self.attempts(), [1, 2])
                    continue
                self.assertIsNone(self.drive(script, DELIVERS))
                self.assert_stopped(1, script.get("refused") or script["receipt"]["reason"])
                self.assertIsNone(self.drive())
                self.assertEqual(self.attempts(), [1])

    def test_operator_stop_is_final(self):
        for first in (LOCAL, PAIRED):
            with self.subTest(first=first["placement"]):
                self.tearDown()
                self.setUp()
                self.kill = ("collect", 1) if first is PAIRED else None
                if first is PAIRED:
                    with self.assertRaises(Killed):
                        self.drive(first, DELIVERS)
                else:
                    self.assertIsNone(self.drive(first, DELIVERS))
                self.assertEqual(self._sh(["workro", "--state-dir", str(self.state_dir), "stop", NODE, "--reason", "wrong goal"], {}).returncode, 0)
                self.assertIsNone(self.drive())
                self.assert_stopped(1, "operator_stopped")

    def test_operator_stop_is_final_whatever_its_reason_says(self):
        for first, text in ((stall(), STALL), (cloud(), NONE)):
            with self.subTest(text=text):
                self.tearDown()
                self.setUp()
                self.kill = ("collect", 1)
                with self.assertRaises(Killed):
                    self.drive(first, DELIVERS)
                bound = {key: self.submit[key] for key in ("sample_ref", "placement", "lane")}
                self.rows(dict(bound, type="receipt", status="failed", state="failed", reason="operator_stopped", exit_code=1),
                          dict(bound, type="worker_release", status="stopped_and_released", state="stopped_and_released", reason=text),
                          dict(bound, type="release", status="attempt_failed", reason=text))
                self.assertIsNone(self.drive())
                self.assert_stopped(1, "operator_stopped")

    # H: rounds.
    def _reject(self, tip=TIP):
        self.rows(dict(type="reject", reason="review_rework", commit=tip, status="rejected"))
        self.revision = (tip, " Feedback: keep whitespace.")

    def test_rework_spec_names_its_base_for_every_writer_placement(self):
        for placement in ("local", "remote-a", "agy_cloud", "cursor_cloud", "claude_cloud"):
            with self.subTest(placement=placement):
                self.tearDown()
                self.setUp()
                self.assertIsNotNone(self.drive(DELIVERS), self.stderr)
                self.assertEqual(self.specs, ["Fixture task.\n"])
                self._reject()
                self.kill = ("dispatch", 1)
                second_round = dict(DELIVERS, lane_placements={lane: placement for lane in self.lanes})
                with self.assertRaises(Killed):
                    self.drive(DELIVERS, second_round)
                cmd = self.calls[-1]
                self.assertEqual(cmd[cmd.index("--base-sha") + 1], TIP)
                spec = Path(cmd[cmd.index("--spec-file") + 1]).read_text()
                self.assertEqual(spec.splitlines().count(REWORK_RULE.format(TIP)), 1)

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
        for ended in (cloud(), stall()):
            with self.subTest(placement=ended["placement"]):
                self.tearDown()
                self.setUp()
                self.drive(DELIVERS, ended, DELIVERS)
                self._reject()
                self.review_state.update(started=accept.time.time() - 50, spent=30.0, escalation="same_writer")
                self.assertIsNotNone(self.drive(), self.stderr)
                for call in [call for call in self.calls if call[0] == "dispatch"][1:]:
                    self.assertEqual(call[call.index("--base-sha") + 1], TIP)
                self.assertEqual(self.specs[0], "Fixture task.\n")
                self.assertEqual(self.specs[1:], [
                    f"Fixture task. Feedback: keep whitespace.\n{REWORK_RULE.format(TIP)}\n"
                ] * 2)
                self.assertAlmostEqual(self.review_state["spent"], 80.0, delta=5.0)
                self.assertEqual(self.review_state["writer_expiry_attempt"], 3)

    def test_rework_resume_retries_capacity_refused_writer_once(self):
        self.assertIsNotNone(self.drive(DELIVERS), self.stderr)
        self._reject()
        self.assertIsNone(self.drive(DELIVERS, dict(DELIVERS, refuse_once=True)))
        self.assertIn("external_procs_saturated", self.stderr)
        self.assertEqual(self.attempts(), [1, 2])
        before = len(self.events("submit"))
        dispatch_calls_before = sum(call[0] == "dispatch" for call in self.calls)
        self.assertEqual(self.drive(), "claude_cloud", self.stderr)
        submits = self.events("submit")[before:]
        routes = self.events("route")
        self.assertEqual([(event["attempt"], event["lane"]) for event in submits], [(2, routes[0]["lane"])])
        self.assertEqual(sum(call[0] == "dispatch" for call in self.calls) - dispatch_calls_before, 1)
        self.assertEqual([event["attempt"] for event in self.events("claim") if event.get("status") != "write_ahead"], [1, 2])

    def test_rework_writer_at_its_expiry(self):
        for writer in (LOCAL, PAIRED, cloud(), dict(LOCAL, waits=ALWAYS)):
            with self.subTest(writer=writer):
                self.tearDown()
                self.setUp()
                self.drive(DELIVERS, writer, DELIVERS)
                self._reject(self.base)
                expired = lambda path, state, attempt, budget: (state.update(writer_expiry_attempt=attempt), (-1.0, accept.REWORK_WRITER_EXPIRED))[1]
                with patch.object(accept, "pause_review_clock", expired), self.assertRaisesRegex(ReviewNeedsHuman, "writer expiry"):
                    self.drive()
                self.assertEqual(self.attempts(), [1, 2])
                self.assertNotIn("stop", [call[0] for call in self.calls])

    # I: a kill at each point of the step.
    def test_resume_reroutes_a_replacement_after_failure_before_launch(self):
        second = dict(DELIVERS, unlaunchable="lane-2", lane_placements={"lane-2": "agy_cloud"})
        for kill in (None, ("route", 3), ("dispatch", 3)):
            with self.subTest(kill=kill):
                self.tearDown()
                self.setUp()
                if kill:
                    self.kill = kill
                    with self.assertRaises(Killed):
                        self.drive(cloud(), second)
                    self.assertEqual(len(self.events("submit")), 1)
                self.assertEqual(self.drive(cloud(), second), "claude_cloud", self.stderr)
                self.assertEqual([(row["attempt"], row["lane"]) for row in self.events("submit")],
                                 [(1, "lane-1"), (2, "lane-3")])
                self.assertEqual([ev["attempt"] for ev in self.events("claim") if ev.get("status") != "write_ahead"], [1, 2])

    def test_first_attempt_plain_resume_reroutes_after_pre_submit_failure(self):
        self.kill = ("route", 2)
        with self.assertRaises(Killed):
            self.drive(dict(DELIVERS, unlaunchable="lane-1"))
        self.assertEqual(self.drive(DELIVERS), "claude_cloud", self.stderr)
        submits = self.events("submit")
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0]["attempt"], 1)
        self.assertEqual(submits[0]["lane"], "lane-2")

    def _refuse_first_lane(self, *script, **options):
        """Refuse lane-1 before the launch of the last scripted attempt and kill the process at its next route."""
        script = script or (dict(DELIVERS, unlaunchable="lane-1"),)
        self.kill = ("route", 2)
        with self.assertRaises(Killed):
            self.drive(*script, **options)
        self.assertEqual(self.events("dispatch_failed")[-1]["lane"], "lane-1")

    def _hold_cloud_claim(self):
        claim_file = (self.state_dir / "cursor_claims" / exec_local._safe_segment(NODE)
                      / exec_local._safe_segment(NODE) / "in-flight.json")
        claim_file.parent.mkdir(parents=True)
        claim_file.write_text("{}")
        self.assertTrue(cursor_cloud.has_inflight_claim(str(self.state_dir), NODE, NODE))

    def _submitted_lanes(self):
        return [(ev["attempt"], ev["lane"]) for ev in self.events("submit")]

    def _assert_resume_launches_nothing(self, reason):
        before = [call[0] for call in self.calls].count("dispatch"), self._submitted_lanes()
        self.assertIsNone(self.drive())
        self.assertIn(reason, self.stderr)
        self.assertEqual(([call[0] for call in self.calls].count("dispatch"), self._submitted_lanes()), before)

    def test_kill_between_receipt_and_dispatch_failed_still_ends(self):
        with self.assertRaises(Killed):
            self.drive(dict(DELIVERS, unlaunchable="lane-1", killed_after_receipt=True))
        self.assertEqual(self.events("dispatch_failed"), [])
        self._assert_resume_launches_nothing("failed before submit")
        self.assertIn("--retry-failed", self.stderr)

    def test_first_writer_goes_on_at_the_second_resume_when_a_lane_is_free(self):
        self.lanes = ["lane-1"]
        self.assertIsNone(self.drive(dict(DELIVERS, unlaunchable="lane-1")))
        self._assert_resume_launches_nothing("all_lanes_failed")
        self.lanes = ["lane-1", "lane-2"]
        self.assertEqual(self.drive(), "claude_cloud", self.stderr)
        self.assertEqual(self._submitted_lanes(), [(1, "lane-2")])
        self.assertEqual([ev["attempt"] for ev in self.events("claim") if ev["status"] != "write_ahead"], [1])

    def test_review_seat_goes_on_only_before_its_first_submit(self):
        for submitted in (False, True):
            with self.subTest(submitted=submitted):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.drive(DELIVERS), "claude_cloud", self.stderr)
                review = {"item_ref": "order-review", "repo": self.REPO, "base_sha": self.base, "kind": "review",
                          "acceptance": ["true"], "data_level": "normal", "risk_tier": "small", "handed_at": "2026-01-01T00:00:00Z",
                          "writer_node": {"id": NODE, "type": "implement", "risk": "small", "actual_family": "openai", "mainline": NODE}}
                options = dict(seat="order-review", handover=review, publish_review=lambda: None)
                refused = dict(DELIVERS, unlaunchable="lane-1")
                if submitted:
                    self.assertEqual(self.drive(DELIVERS, refused, **options), "claude_cloud", self.stderr)
                    self.rows(dict(type="reject", reason="review_rework", commit=TIP, status="rejected"))
                    self.kill = ("route", 2)
                    with self.assertRaises(Killed):
                        self.drive(**options)
                    self.assertIsNone(self.drive(**options))
                    self.assertIn("failed before submit", self.stderr)
                    self.assertEqual(self._submitted_lanes(), [(1, "lane-1")])
                else:
                    self._refuse_first_lane(refused, **options)
                    self.assertEqual(self.drive(**options), "claude_cloud", self.stderr)
                    self.assertEqual(self._submitted_lanes(), [(1, "lane-2")])

    def test_resume_before_the_first_submit_stops_on_an_in_flight_cloud_claim(self):
        self._refuse_first_lane()
        self._hold_cloud_claim()
        self._assert_resume_launches_nothing("in-flight cloud claim")

    def test_resume_before_the_first_submit_stops_on_a_needs_human_receipt(self):
        self._refuse_first_lane()
        self.rows(dict(type="receipt", state="retryable_failed", status="backpressure", reason="needs_human:question", exit_code=20))
        self._assert_resume_launches_nothing("failed before submit")

    def test_in_flight_cloud_claim_does_not_stop_the_other_resumes(self):
        refused = dict(DELIVERS, unlaunchable="lane-1")
        for case in ("pending submit", "replacement", "retry failed"):
            with self.subTest(case=case):
                self.tearDown()
                self.setUp()
                expected = [(1, "lane-2")]
                if case == "pending submit":
                    self.kill = ("collect", 1)
                    with self.assertRaises(Killed):
                        self.drive(refused)
                elif case == "replacement":
                    self.kill, expected = ("route", 3), [(1, "lane-1"), (2, "lane-3")]
                    with self.assertRaises(Killed):
                        self.drive(cloud(), dict(DELIVERS, unlaunchable="lane-2"))
                else:
                    self._refuse_first_lane()
                self._hold_cloud_claim()
                self.assertEqual(self.drive(retry_failed=case == "retry failed"), "claude_cloud", self.stderr)
                self.assertEqual(self._submitted_lanes(), expected)

    def test_retry_failed_offers_a_lane_again_after_its_settings_refusal(self):
        self.lanes = ["lane-1"]
        self.assertIsNone(self.drive(dict(DELIVERS, unlaunchable="lane-1", refusal="cursor_cloud_egress_gate")))
        self._assert_resume_launches_nothing("all_lanes_failed")
        self.assertEqual(self.drive(DELIVERS, retry_failed=True), "claude_cloud", self.stderr)
        self.assertEqual(self._submitted_lanes(), [(1, "lane-1")])
        claims = [(ev["attempt"], ev["fence"]) for ev in self.events("claim") if ev["status"] != "write_ahead"]
        self.assertEqual([(ev["attempt"], ev["fence"]) for ev in self.events("supervisor_message")
                          if ev["status"] == "lanes_reopened"], claims)
        self.assertEqual(len(claims), 1)

    def test_retry_failed_offers_the_refused_lane_again_after_the_next_lane_failed(self):
        self.kill = ("next", 2)
        with self.assertRaises(Killed):
            self.drive(dict(cloud(), unlaunchable="lane-1", refusal="cursor_cloud_usage"), DELIVERS)
        self.assertEqual(self._submitted_lanes(), [(1, "lane-2")])
        self.assertEqual(self.drive(retry_failed=True), "claude_cloud", self.stderr)
        self.assertEqual(self._submitted_lanes(), [(1, "lane-2"), (2, "lane-1")])

    def test_rework_writer_after_a_delivery_still_requires_retry_failed(self):
        self.assertEqual(self.drive(DELIVERS), "claude_cloud", self.stderr)
        self._reject()
        self._refuse_first_lane(DELIVERS, dict(DELIVERS, unlaunchable="lane-1"))
        self._assert_resume_launches_nothing("failed before submit")
        self.assertIn("--retry-failed", self.stderr)
        self.assertEqual(self._submitted_lanes(), [(1, "lane-1")])

    def test_resume_ends_when_every_lane_failed_under_the_claim(self):
        self.lanes = ["lane-1", "lane-2"]
        self._refuse_first_lane()
        self.kill = ("route", 2)
        with self.assertRaises(Killed):
            self.drive(dict(DELIVERS, unlaunchable="lane-2"))
        self.assertEqual([ev["lane"] for ev in self.events("dispatch_failed")], ["lane-1", "lane-2"])
        self._assert_resume_launches_nothing("all_lanes_failed")
        self.assertEqual(self.events("submit"), [])

    def test_resume_of_last_round_after_release_before_no_delivery_marker(self):
        self.assertIsNotNone(self.drive(DELIVERS, DELIVERS, stall(), DELIVERS))
        self._reject(self.base)
        self.assertIsNotNone(self.drive())
        self._reject(self.base)
        with patch.object(slot_hold, "record_undelivered", side_effect=Killed), self.assertRaises(Killed):
            self.drive()
        self.assertEqual(self.events("worker_release")[-1]["attempt"], 3)
        self.assertIsNotNone(self.drive(), self.stderr)
        self.assertEqual(self.attempts(), [1, 2, 3, 4])
        self.assertEqual(self.specs[-1].splitlines().count(REWORK_RULE.format(self.base)), 1)

    def test_kill_and_resume_make_the_same_attempts(self):
        for first in (cloud(), stall()):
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
            self.drive(stall(), stall(), stall(), DELIVERS)
        for submit in self.events("submit"):
            self.push(submit["attempt"], commit=True)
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
