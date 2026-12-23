"""One failed remote branch read is a missing observation: it does not end a collection.

Every case runs through the collect function that owns the read, on a replaced clock and pause.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests import test_claude_cloud as cc
from tests import test_cloud_review_delivery as crd
from tests import test_remote_review as rr
from tests import test_s9_claude_cloud_ask as ask
from tests import test_s9_cursor_done as done
from tests._helpers_remote_dispatch import remote_submit_event, submit_ok
from workro import cursor_cloud, exec_local, orca_remote, remote_dispatch
from workro.ledger import Ledger

_SHA_A, _SHA_B = done._SHA_A, done._SHA_B
_START = 100.0
_FAILED = exec_local.CommandResult(128, "", "fatal: Authentication failed")
_ABSENT = exec_local.CommandResult(0, "", "")
_MALFORMED = exec_local.CommandResult(0, "not a ref line\n", "")
_KEEP = ("type", "state", "status", "reason", "exit_code", "branch", "commit", "review_verdict")
FAIL, OK, ABSENT, MALFORMED = "fail", "ok", "absent", "malformed"


class _Clock:
    def __init__(self) -> None:
        self.now, self.sleeps = _START, []  # type: float, List[float]

    def mono(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _Reads:
    """Git runner whose nth ls-remote follows plan (a step or a commit); the last step repeats when hold is set."""

    def __init__(self, inner, plan: Sequence[str] = (), *, hold: bool = False, clock: Optional[_Clock] = None, cost: float = 0.0) -> None:
        self.inner, self.plan, self.hold, self.clock, self.cost = inner, list(plan), hold, clock, cost
        self.refs: List[str] = []

    def __call__(self, argv, **kwargs):
        if "ls-remote" not in argv:
            return self.inner(argv, **kwargs)
        idx = len(self.refs)
        self.refs.append(argv[-1])
        if self.clock is not None:
            self.clock.now += self.cost
        step = self.plan[idx] if idx < len(self.plan) else (self.plan[-1] if self.hold else OK)
        fixed = {FAIL: _FAILED, ABSENT: _ABSENT, MALFORMED: _MALFORMED}
        if step in fixed:
            return fixed[step]
        if step == OK:
            return self.inner(argv, **kwargs)
        return exec_local.CommandResult(0, f"{step}\t{argv[-1]}\n", "")


def _rows(ledger: Ledger, node: Optional[str]) -> List[Dict[str, Any]]:
    """The rows written after the node's submit, without times."""
    events = [ev for ev in ledger.read_events() if ev.get("node") == node]
    last = max(i for i, ev in enumerate(events) if ev.get("type") == "submit")
    return [{k: ev[k] for k in _KEEP if k in ev} for ev in events[last + 1:]]


def _mismatched_credential(config_dir) -> None:
    path = config_dir / "local-exec.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["push_credential"] = {"host": "git.example.com", "helper": "/nonexistent/helper", "env_passthrough": ["GH_CONFIG_DIR"]}
    path.write_text(json.dumps(doc), encoding="utf-8")


_KINDS = (("writer", {}), ("reviewer", {"node_type": "review"}))


class CursorBranchPollTests(done.CursorDoneMarkerTests):
    """collect_cursor_cloud for cursor writers and reviewers."""

    def _run(self, name: str, plan: Sequence[str], *, record: Optional[Dict[str, Any]] = None, wait: float = 100.0,
             hold: bool = False, message: Optional[str] = None, status: Optional[str] = None, cost: float = 0.0, credential: bool = False):
        self._configure_cursor_env(include_repos=False, wait_timeout_s=wait, poll_s=5.0)
        ledger = Ledger(str(self.root / f"state_{name}"))
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="node-1", task_id="node-1", branch="workro/node-1", **(record or {})),
            placement="cursor_cloud", ledger=ledger, handover={"node": "node-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted", ex.reason)
        if credential:
            _mismatched_credential(self.config_dir)
        clock = _Clock()
        text = message or "work\n\nCursor-Task: node-1 done\n"
        commits = {sha: (text, (done._SRC_MOD,), True) for sha in (_SHA_A, _SHA_B)}
        reads = _Reads(lambda argv, **kw: exec_local.CommandResult(0, f"{_SHA_A}\t{argv[-1]}\n", ""), plan, hold=hold, clock=clock, cost=cost)
        git = self._make_fake_git(reads, commits=commits)
        with patch.object(cursor_cloud, "_extract_cursor_api_base", return_value="stub" if status else None), \
             patch.object(cursor_cloud, "_fetch_cursor_agent_status", return_value=status):
            res = cursor_cloud.collect_cursor_cloud(
                ex, ledger=ledger, config_dir=self.config_dir, git_runner=git,
                now=1700000010.0, sleep_fn=clock.sleep, monotonic_fn=clock.mono,
            )
        return res, _rows(ledger, "node-1"), reads, clock

    def test_a_one_failed_read_is_collected_as_if_it_had_not_happened(self) -> None:
        for kind, record in _KINDS:
            base, base_rows, _, _ = self._run(f"{kind}-base", (), record=record)
            for label, plan in (("first", (FAIL,)), ("between", (OK, FAIL))):
                with self.subTest(kind=kind, failed=label):
                    res, rows, reads, clock = self._run(f"{kind}-{label}", plan, record=record)
                    self.assertEqual((res.outcome, res.commit), ("pushed", _SHA_A))
                    self.assertEqual((res, rows), (base, base_rows))
                    self.assertEqual(len(reads.refs), len(plan) + 2)
                    self.assertEqual(clock.sleeps, [5.0] * (len(plan) + 1))

    def test_a_failed_fresh_read_after_finished(self) -> None:
        message = "work\n\nCursor-Task: node-1 done\nCo-authored-by: Synthetic Helper\n"
        res, rows, reads, _ = self._run("fresh", (OK, OK, FAIL), message=message, status="FINISHED")
        self.assertEqual((res.outcome, res.commit), ("pushed", _SHA_A))
        self.assertEqual([row["status"] for row in rows], ["completed"])
        # Stability starts anew after the hole: two reads, then the fresh one.
        self.assertEqual(len(reads.refs), 6)

    def test_b_five_failed_reads_in_a_row(self) -> None:
        message = "work\n\nCursor-Task: node-1 done\nCo-authored-by: Synthetic Helper\n"
        cases = [(kind, (FAIL,), dict(record=record), 5) for kind, record in _KINDS]
        cases.append(("fresh", (OK, OK, FAIL), dict(message=message, status="FINISHED"), 7))
        for name, plan, kwargs, count in cases:
            with self.subTest(case=name):
                res, rows, reads, clock = self._run(f"five-{name}", plan, hold=True, **kwargs)
                self.assertEqual((res.outcome, res.reason, rows), ("refused", "ls_remote_failed", []))
                self.assertEqual((len(reads.refs), clock.sleeps), (count, [5.0] * (count - 1 - (name == "fresh"))))

    def test_b_good_read_resets_the_count(self) -> None:
        for kind, record in _KINDS:
            for good in (OK, ABSENT):
                with self.subTest(kind=kind, good=good):
                    res, _, reads, _ = self._run(f"reset-{kind}-{good}", (FAIL,) * 4 + (good,) + (FAIL,) * 4, record=record)
                    self.assertEqual((res.outcome, res.commit, len(reads.refs)), ("pushed", _SHA_A, 11))

    def test_c_deadline(self) -> None:
        for kind, record in _KINDS:
            with self.subTest(kind=kind):
                _, base_rows, _, base_clock = self._run(f"dl-base-{kind}", (ABSENT,), hold=True, record=record, wait=12.0)
                res, rows, reads, clock = self._run(f"dl-{kind}", (FAIL,), hold=True, record=record, wait=12.0)
                self.assertEqual((res.outcome, res.reason, res.exit_code), ("timeout", "cursor_cloud_collect_timeout", 124))
                self.assertEqual(rows, base_rows)
                self.assertEqual(clock.sleeps, [5.0, 5.0, 2.0])
                self.assertEqual(clock.now, base_clock.now)
                self.assertEqual(len(reads.refs), 4)

    def test_c_finished_grace_keeps_its_own_deadline_reason(self) -> None:
        plan = (OK, OK) + ((FAIL,) * 4 + (OK,)) * 10
        res, rows, _, clock = self._run("grace", plan, message="work without a marker\n", status="FINISHED")
        self.assertEqual((res.outcome, res.reason), ("timeout", cursor_cloud._CURSOR_FINISHED_WITHOUT_MARKER_REASON))
        self.assertEqual([row["status"] for row in rows], ["backpressure"])
        self.assertEqual(clock.now, _START + 5.0 + cursor_cloud._CURSOR_FINISHED_GRACE_S)

    def test_d_nothing_pairs_across_a_failed_read(self) -> None:
        for name, plan, commit, count in (
            ("same", (_SHA_A, FAIL, _SHA_A, _SHA_A), _SHA_A, 4),
            ("changed", (_SHA_A, FAIL, _SHA_B, _SHA_B), _SHA_B, 4),
            ("back", (_SHA_A, FAIL, _SHA_A, _SHA_B, _SHA_B), _SHA_B, 5),
        ):
            with self.subTest(case=name):
                res, _, reads, _ = self._run(f"pair-{name}", plan, hold=True)
                self.assertEqual((res.outcome, res.commit, len(reads.refs)), ("pushed", commit, count))

    def test_e_credential_refusal_ends_at_the_first_read(self) -> None:
        for kind, record in _KINDS:
            with self.subTest(kind=kind):
                res, rows, reads, clock = self._run(f"cred-{kind}", (), record=record, credential=True)
                self.assertEqual((res.outcome, rows, reads.refs, clock.sleeps), ("refused", [], [], []))
                self.assertIn(res.reason, cursor_cloud._CRED_REFUSE_ERRORS)


class ClaudeBranchPollTests(ask.ClaudeCloudAskTests):
    """collect_cursor_cloud for claude writers and reviewers: each round reads the expected branch and the listing."""

    CLAUDE_BRANCH = "claude/worker-1"

    def _spec_capturing_runner(self, captured_specs, *, dispatch_id: str = "sess_synth_01"):
        def runner(argv, cwd=None, env=None, timeout=None):
            # A review record gets read-only text after the JSON document.
            with open(argv[argv.index("--spec-file") + 1], encoding="utf-8") as fh:
                spec, _ = json.JSONDecoder().raw_decode(fh.read())
            captured_specs.append(spec)
            return exec_local.CommandResult(0, json.dumps({"dispatch_id": dispatch_id, "branch": spec["branch_out"], "url": None}) + "\n")

        return runner

    def _run(self, name: str, plan: Sequence[str], *, record: Optional[Dict[str, Any]] = None, timeout_s: float = 100.0,
             hold: bool = False, listed: bool = False, session: Optional[str] = None, credential: bool = False):
        ledger, ex, spec = self._dispatch("node-1", state_tag=f"_{name}", **(record or {}))
        if session:
            self._write_session(ledger.state_dir, ex.dispatch_id, session)
        if credential:
            _mismatched_credential(self.config_dir)
        clock = _Clock()
        calls: List[List[str]] = []
        inner = self._ask_git(spec, diff=ask._SRC_ROW, calls=calls, claude_branch=self.CLAUDE_BRANCH if listed else None)
        reads = _Reads(inner, plan, hold=hold)
        res = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir, timeout_s=timeout_s, poll_s=5.0,
            git_runner=reads, now=1700000010.0, sleep_fn=clock.sleep, monotonic_fn=clock.mono,
        )
        return res, _rows(ledger, "node-1"), reads, clock

    def test_a_one_failed_read_is_collected_as_if_it_had_not_happened(self) -> None:
        for kind, record in _KINDS:
            for listed in (False, True):
                base, base_rows, base_reads, _ = self._run(f"base-{kind}-{listed}", (), record=record, listed=listed)
                self.assertEqual((base.outcome, base.commit), ("pushed", cc._SHA_A))
                for label, plan in (("branch", (FAIL,)), ("listing", (OK, FAIL)), ("second-branch", (OK, OK, FAIL)), ("second-listing", (OK, OK, OK, FAIL))):
                    with self.subTest(kind=kind, listed=listed, failed=label):
                        res, rows, reads, _ = self._run(f"{label}-{kind}-{listed}", plan, record=record, listed=listed)
                        self.assertEqual((res, rows), (base, base_rows))
                        self.assertEqual(len(reads.refs), len(plan) + len(base_reads.refs))

    def test_b_five_failed_reads_in_a_row_of_either_read(self) -> None:
        for kind, record in _KINDS:
            for label, plan in (("branch", (FAIL,)), ("listing", (OK, FAIL))):
                with self.subTest(kind=kind, failed=label):
                    res, rows, reads, clock = self._run(f"five-{label}-{kind}", plan, hold=True, record=record)
                    self.assertEqual((res.outcome, res.reason, rows), ("refused", "ls_remote_failed", []))
                    ref = "refs/heads/claude/*" if label == "listing" else "refs/heads/workro/node-1"
                    self.assertEqual(reads.refs[-5:], [ref] * 5)
                    self.assertEqual((len(reads.refs), clock.sleeps), (len(plan) + 4, [5.0] * 4))

    def test_b_good_read_resets_the_count(self) -> None:
        for kind, record in _KINDS:
            with self.subTest(kind=kind):
                res, _, _, _ = self._run(f"reset-{kind}", (FAIL,) * 4 + (OK,) + (FAIL,) * 4, record=record)
                self.assertEqual((res.outcome, res.commit), ("pushed", cc._SHA_A))

    def test_c_deadline(self) -> None:
        for kind, record in _KINDS:
            with self.subTest(kind=kind):
                _, base_rows, _, base_clock = self._run(f"dl-base-{kind}", (ABSENT,), hold=True, record=record, timeout_s=12.0)
                res, rows, _, clock = self._run(f"dl-{kind}", (FAIL,), hold=True, record=record, timeout_s=12.0)
                self.assertEqual((res.outcome, res.reason, res.exit_code), ("timeout", "claude_cloud_collect_timeout", 124))
                self.assertEqual((rows, clock.now, clock.sleeps), (base_rows, base_clock.now, [5.0, 5.0, 2.0]))

    def test_d_failed_read_is_not_an_absent_branch(self) -> None:
        absent, _, _, _ = self._run("absent", (ABSENT,), hold=True, session="ended", timeout_s=12.0)
        self.assertEqual(absent.reason, "claude_cloud_no_delivery:session=ended:branch_sha=absent")
        for label, plan in (("branch", (ABSENT,) * 6 + (FAIL,)), ("listing", (ABSENT,) * 7 + (FAIL,))):
            with self.subTest(last=label):
                res, rows, _, _ = self._run(f"hole-{label}", plan, hold=True, session="ended", timeout_s=12.0)
                self.assertEqual((res.outcome, res.reason), ("timeout", "claude_cloud_collect_timeout"))
                self.assertEqual([row["status"] for row in rows], ["backpressure"])

    def test_d_changed_commit_across_a_failed_read_is_not_stable(self) -> None:
        # Rounds: A, hole, B, A, A. Only the last two are equal observations that follow each other.
        plan = (_SHA_A, ABSENT, FAIL, _SHA_B, ABSENT, _SHA_A, ABSENT, _SHA_A, ABSENT)
        with patch.object(cursor_cloud, "_inspect_claude_branch_trailer", return_value=(True, None)):
            res, _, reads, _ = self._run("changed", plan)
        self.assertEqual((res.outcome, res.commit), ("pushed", _SHA_A))
        self.assertEqual(len(reads.refs), len(plan) + 1)  # the strict read before the receipt

    def test_e_credential_refusal_and_strict_failure_end_at_the_first_read(self) -> None:
        for kind, record in _KINDS:
            with self.subTest(kind=kind):
                res, rows, reads, clock = self._run(f"strict-{kind}", (OK,) * 4 + (FAIL,), hold=True, record=record)
                self.assertEqual((res.outcome, res.reason), ("failed", "claude_cloud_delivery_unverified"))
                self.assertEqual((len(rows), len(reads.refs), clock.sleeps), (1, 5, [5.0]))
        for kind, record in _KINDS:
            with self.subTest(kind=kind, case="credential"):
                # Dispatch reads the remote too, so the refused credential appears only after it.
                saved = (self.config_dir / "local-exec.json").read_text(encoding="utf-8")
                res, rows, reads, clock = self._run(f"cred-{kind}", (), record=record, credential=True)
                (self.config_dir / "local-exec.json").write_text(saved, encoding="utf-8")
                self.assertEqual((res.outcome, rows, reads.refs, clock.sleeps), ("refused", [], [], []))
                self.assertIn(res.reason, cursor_cloud._CRED_REFUSE_ERRORS)


class CloudReviewPollTests(crd.CloudReviewIOTests):
    """collect_cursor_cloud_review: the stable-head poll."""

    def _run(self, name: str, plan: Sequence[str], *, hold: bool = False, push: bool = True, timeout_s: float = 25.0, credential: bool = False):
        ledger = Ledger(str(self.root / f"state_{name}"))
        dres = self._dispatch_review(ledger, node_id=f"rev-{name}", wait_timeout_s=100.0)
        sha = None
        if push:
            sha = self._push_commit(dres.review_branch, parent_ref=self.receipt_sha, tag=name, files={
                dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)})
        if credential:
            _mismatched_credential(self.config_dir)
        clock = _Clock()
        reads = _Reads(self._real_time_git, plan, hold=hold)
        res = cursor_cloud.collect_cursor_cloud_review(
            dres, ledger=ledger, config_dir=self.config_dir, git_runner=reads, timeout_s=timeout_s, poll_s=2.0,
            now=1700000010.0, sleep_fn=clock.sleep, monotonic_fn=clock.mono,
        )
        return res, _rows(ledger, f"rev-{name}"), reads, clock, sha

    def test_a_one_failed_read(self) -> None:
        for name, plan in (("first", (FAIL,)), ("between", (OK, FAIL))):
            with self.subTest(failed=name):
                res, rows, reads, clock, sha = self._run(name, plan)
                self.assertEqual((res.outcome, res.approved, res.commit), ("approve", True, sha))
                self.assertEqual([row["status"] for row in rows], ["completed"])
                self.assertEqual((len(reads.refs), clock.sleeps), (len(plan) + 2, [2.0] * (len(plan) + 1)))

    def test_b_count(self) -> None:
        res, rows, reads, clock, _ = self._run("five", (FAIL,), hold=True)
        self.assertEqual((res.outcome, res.reason, res.ledger_recorded, rows), ("refused", "ls_remote_failed", False, []))
        self.assertEqual((len(reads.refs), clock.sleeps), (5, [2.0] * 4))
        res, _, reads, _, sha = self._run("reset", (FAIL,) * 4 + (OK,) + (FAIL,) * 4)
        self.assertEqual((res.outcome, res.commit, len(reads.refs)), ("approve", sha, 11))

    def test_c_deadline_is_a_missing_verdict(self) -> None:
        for name, step in (("dl-absent", ABSENT), ("dl-fail", FAIL)):
            with self.subTest(case=name):
                res, rows, reads, clock, _ = self._run(name, (step,), hold=True, timeout_s=5.0)
                self.assertEqual((res.outcome, res.reason, res.exit_code), ("missing", "review_verdict_missing", 124))
                self.assertEqual([row["reason"] for row in rows], ["review_verdict_missing"])
                self.assertEqual((len(reads.refs), clock.sleeps), (4, [2.0, 2.0, 1.0]))

    def test_d_nothing_pairs_across_a_failed_read(self) -> None:
        # B, hole, then the pushed head twice: B is dropped, and the head needs both of its own reads.
        res, _, reads, _, sha = self._run("changed", (_SHA_B, FAIL, OK, _SHA_B))
        self.assertEqual((res.outcome, res.commit, len(reads.refs)), ("approve", sha, 6))
        # One good read on each side of the hole, then the deadline: never two in a row.
        res, _, _, _, _ = self._run("unpaired", (OK, FAIL, OK, FAIL), timeout_s=6.0)
        self.assertEqual((res.outcome, res.reason), ("missing", "review_verdict_missing"))

    def test_e_credential_refusal_ends_at_the_first_read(self) -> None:
        res, rows, reads, clock, _ = self._run("cred", (), push=False, credential=True)
        self.assertEqual((res.outcome, rows, reads.refs, clock.sleeps), ("refused", [], [], []))
        self.assertIn(res.reason, cursor_cloud._CRED_REFUSE_ERRORS)


class RemoteCollectTests(rr.RemoteReviewTest):
    """collect_remote: the orca collect (poll interval 5 s) and the non-orca collect (no interval, 1 s)."""

    TIMEOUT_S = 60.0

    def _collect(self, ex, ledger: Ledger, runner, plan: Sequence[str], *, hold: bool = False, timeout_s: float = TIMEOUT_S,
                 cost: float = 0.0, wait_s: float = 0.0):
        clock = _Clock()
        verbs: List[str] = []

        def run(argv, **kwargs):
            if argv[1] in ("orchestration", "wait"):  # not the worktree cleanup after a terminal row
                verbs.append(argv[2] if argv[0] == "orca" else "wait")
            clock.now += wait_s
            return runner(argv)

        reads = _Reads(exec_local.default_runner, plan, hold=hold, clock=clock, cost=cost)
        res = remote_dispatch.collect_remote(
            ex, ledger=ledger, placement=ex_placement(ledger, ex), config_dir=self.config_dir, runner=run, git_runner=reads,
            now=1700000010.0, timeout_s=timeout_s, sleep=clock.sleep, monotonic=clock.mono,
        )
        return res, _rows(ledger, ex.node_id), reads, clock, verbs

    def _orca_writer(self, name: str):
        self._review_repo(f"unused-{name}")
        ledger = Ledger(str(self.root / f"state-ow-{name}"))
        sha = self._push_branch_commit(f"workro/t-{name}")
        ex = submit_ok(self._make_record(node_id=f"n-{name}", task_id=f"t-{name}"), ledger, self.config_dir, "ctx_writer01")
        return ex, ledger, lambda argv: self._show("ctx_writer01", "succeeded"), sha

    @staticmethod
    def _show(did: str, state: str):
        return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "state": state, "waitingOnHuman": False}}), "")

    def _review_repo(self, name: str = "unused"):
        """The writer's submit and receipt in a ledger of its own, so reviews do not share a cap."""
        if not hasattr(self, "_review"):
            self._review = self._prepare_agy_review_repo()
        shared, tip, digest, worker, now = self._review
        ledger = Ledger(str(self.root / f"state-{name}"))
        ledger.append_many(shared.read_events())
        return ledger, tip, digest, worker, now

    def _orca_review(self, name: str, *, state: str = "succeeded", push: bool = True):
        ledger, tip, digest, worker, now = self._review_repo(name)
        node, did = f"rev-{name}", "ctx_review01"
        ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
        record = rr.dataclasses.replace(self._make_record(node_id=node, task_id="review-task"), node_type="review", owned_files=())

        def start(argv, **kwargs):
            return exec_local.default_runner(argv, **kwargs) if argv[0] == "git" else self._show(did, state)

        ex = remote_dispatch.execute_remote(record, placement="remote-a", ledger=ledger, config_dir=self.config_dir,
                                            runner=start, git_runner=start, now=now)
        self.assertEqual(ex.status, "submitted", ex)
        sha = None
        if push:
            self._push_review_verdict(worker, tip, ex, digest=digest)
            sha = self.git(worker, "rev-parse", "HEAD")
        return ex, ledger, lambda argv: self._show(did, state), sha

    def _agy_writer(self, name: str, *, rc: int = 0):
        self._review_repo(f"unused-{name}")
        path = self.config_dir / "local-exec.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["remote_dispatch"] = {"script": str(rr.FAKE_SCRIPT), "host": "synth-remote-host", "worktree": str(self.repo_dir),
                                  "where": "local", "wait_timeout_s": 60}
        path.write_text(json.dumps(doc), encoding="utf-8")
        branch = f"workro/t-{name}"
        sha = self._push_branch_commit(branch)
        ledger = Ledger(str(self.root / f"state-aw-{name}"))
        fields = dict(lane="agy-remote", agent="agy", model="gemini-2.5-pro", family="google")
        ledger.append(remote_submit_event(
            node=f"n-{name}", graph=f"t-{name}", feature=f"t-{name}", placement="remote-a", repo=self.REPO, sha=self.base_sha,
            branch=branch, sample_ref="term_writer01", timestamp=1700000000.0, **fields,
        ))
        ex = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True, node_id=f"n-{name}", task_id=f"t-{name}",
            attempt_id=1, dispatch_id="term_writer01", branch=branch, node_type="implement", effort="high",
            account_handle="acct-a1", fence=1, target_repo_key=self.REPO, base_sha=self.base_sha, **fields,
        )
        out = f"commit={sha[:7]}\n" if rc == 0 else f"ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nask| Which one?\nask-end\nls-remote: {sha}\trefs/heads/{branch}\n"
        return ex, ledger, lambda argv: exec_local.CommandResult(rc, out, ""), sha

    def _agy_review(self, name: str, *, printed: bool = False):
        ledger, tip, digest, worker, now = self._review_repo(name)
        with patch.dict(rr.os.environ, {"FAKE_LOG": str(self.root / "agy.log")}):
            ex = self._submit_agy_review(ledger, f"rev-{name}", now)
        self._push_review_verdict(worker, tip, ex, digest=digest)
        sha = self.git(worker, "rev-parse", "HEAD")
        out = f"ls-remote: {sha}\trefs/heads/{ex.branch}\n" if printed else "status=done\n"
        return ex, ledger, lambda argv: exec_local.CommandResult(0, out, ""), sha

    # Each read of the two collect functions: how to submit it and how many good reads come first.
    def _sites(self) -> Tuple[Tuple[str, Any, int, float], ...]:
        return (
            ("orca-writer", self._orca_writer, 0, 5.0),
            ("orca-review-dead", lambda n: self._orca_review(n, state="stopped"), 0, 5.0),
            ("orca-review-done", self._orca_review, 0, 5.0),
            ("orca-review-writer-ref", self._orca_review, 1, 5.0),
            ("agy-review", self._agy_review, 0, 1.0),
            ("agy-review-printed", lambda n: self._agy_review(n, printed=True), 0, 1.0),
            ("agy-review-writer-ref", self._agy_review, 1, 1.0),
            ("agy-writer", self._agy_writer, 0, 1.0),
        )

    def test_a_one_failed_read_at_each_site(self) -> None:
        for site, submit, before, pause in self._sites():
            with self.subTest(site=site):
                ex, ledger, runner, sha = submit(f"a-{site}")
                res, rows, _, clock, verbs = self._collect(ex, ledger, runner, (OK,) * before + (FAIL,))
                self.assertEqual((res.outcome, res.reason, res.commit), ("pushed", "pushed", sha), res)
                self.assertEqual((rows[0]["type"], rows[0]["status"], rows[0]["commit"]), ("receipt", "completed", sha))
                self.assertEqual((clock.sleeps, clock.now), ([pause], _START + pause))
                self.assertEqual(verbs, ["worker-show", "worker-release"] if site.startswith("orca") else ["wait"])

    def test_b_five_failed_reads_at_each_site(self) -> None:
        for site, submit, before, pause in self._sites():
            with self.subTest(site=site):
                ex, ledger, runner, _ = submit(f"b-{site}")
                res, rows, reads, clock, verbs = self._collect(ex, ledger, runner, (OK,) * before + (FAIL,), hold=True)
                self.assertEqual((res.outcome, res.reason, res.commit), ("failed", "collect_ls_remote_failed", None))
                self.assertEqual((len(reads.refs), clock.sleeps), (before + 5, [pause] * 4))
                self.assertEqual(len(set(reads.refs[-5:])), 1)
                orca = site.startswith("orca")
                expected = (("receipt", "backpressure", 23) if orca else
                            ("unknown_submitted", "needs_you", 0) if site == "agy-writer" else ("receipt", "failed", 1))
                self.assertEqual([(r["type"], r["status"], r["exit_code"]) for r in rows], [expected])
                self.assertEqual(rows[0]["reason"], "collect_ls_remote_failed")
                self.assertEqual(verbs, ["worker-show"] if orca else ["wait"])

    def test_b_good_read_resets_the_count(self) -> None:
        for site, submit in (("orca", self._orca_review), ("agy", self._agy_review)):
            with self.subTest(site=site):
                ex, ledger, runner, sha = submit(f"reset-{site}")
                # Four failures of the review branch, its commit, four failures of the writer branch.
                res, _, reads, _, _ = self._collect(ex, ledger, runner, (FAIL,) * 4 + (OK,) + (FAIL,) * 4)
                self.assertEqual((res.outcome, res.commit, len(reads.refs)), ("pushed", sha, 10))

    def test_c_deadline_at_each_site(self) -> None:
        for site, submit, before, pause in self._sites():
            with self.subTest(site=site):
                ex, ledger, runner, _ = submit(f"c-{site}")
                budget = pause * 2.5
                res, rows, reads, clock, verbs = self._collect(ex, ledger, runner, (OK,) * before + (FAIL,), hold=True, timeout_s=budget)
                self.assertEqual((clock.sleeps, clock.now), ([pause, pause, pause / 2], _START + budget))
                self.assertEqual(len(reads.refs), before + 3)
                if site == "agy-review-writer-ref":
                    # This check already has a deadline of its own, with this outcome.
                    self.assertEqual((res.outcome, res.reason), ("failed", "deadline_exceeded"))
                    self.assertEqual([(r["type"], r["status"]) for r in rows], [("receipt", "failed")])
                else:
                    self.assertEqual((res.outcome, res.reason, res.commit), ("needs_human", "collect_timeout", None))
                    self.assertEqual([(r["type"], r["status"], r["reason"]) for r in rows], [("unknown_submitted", "needs_you", "collect_timeout")])
                self.assertNotIn("worker-release", verbs)

    def test_c_budget_spent_by_the_wait_leaves_no_second_read(self) -> None:
        ex, ledger, runner, _ = self._agy_writer("spent")
        res, _, reads, clock, _ = self._collect(ex, ledger, runner, (FAIL,), wait_s=self.TIMEOUT_S)
        self.assertEqual((res.outcome, res.reason, len(reads.refs), clock.sleeps), ("needs_human", "collect_timeout", 1, []))

    def test_c_time_lost_to_failures_does_not_move_a_later_deadline(self) -> None:
        ex, ledger, runner, _ = self._agy_review("lost")
        # Four failures of 9 s each and their pauses use 40 s of 60; the writer check keeps what is left of them.
        with patch.object(remote_dispatch, "_verify_writer_ref_at_collect", return_value="review_tip_mismatch") as check:
            _, _, _, clock, _ = self._collect(ex, ledger, runner, (FAIL,) * 4, cost=9.0)
        self.assertEqual(clock.now, _START + 5 * 9.0 + 4 * 1.0)
        # As if the first read had been the good one: it ended at 9 s, and the window starts there.
        self.assertEqual(check.call_args.kwargs["deadline"], _START + 9.0 + self.TIMEOUT_S)

    def test_handoff_comparison(self) -> None:
        for name, plan, hold, timeout_s, count, confirmed in (
            ("one", (FAIL,), False, 60.0, 2, True),
            ("five", (FAIL,), True, 60.0, 5, False),
            ("deadline", (FAIL,), True, 2.5, 3, False),
            ("malformed", (MALFORMED,), True, 60.0, 1, False),
        ):
            with self.subTest(case=name):
                ex, ledger, runner, sha = self._agy_writer(f"ho-{name}", rc=20)
                res, rows, reads, clock, _ = self._collect(ex, ledger, runner, plan, hold=hold, timeout_s=timeout_s)
                self.assertEqual((res.outcome, res.exit_code, res.commit), ("needs_human", 20, sha if confirmed else None))
                self.assertEqual([(r["type"], r["status"], r.get("commit")) for r in rows], [("receipt", "needs_human", res.commit)])
                self.assertEqual(len(reads.refs), count)
                self.assertLessEqual(clock.now, _START + timeout_s)

    def test_d_failed_read_is_not_absent_and_the_later_commit_counts(self) -> None:
        for site, submit in (("orca", lambda n: self._orca_review(n, state="stopped", push=False)), ("agy", self._agy_review)):
            with self.subTest(site=site):
                ex, ledger, runner, _ = submit(f"d-{site}")
                # Absent is reported only from a good read, never from the failed one before it.
                res, _, reads, _, _ = self._collect(ex, ledger, runner, (FAIL, ABSENT))
                self.assertEqual((res.outcome, res.reason, len(reads.refs)), ("failed", "orca_worker_stopped", 2))
        ex, ledger, runner, _ = self._orca_review("d-moved")
        # The writer branch moved behind the hole: the pinned tip no longer holds.
        res, _, _, _, _ = self._collect(ex, ledger, runner, (OK, FAIL, _SHA_B))
        self.assertEqual((res.outcome, res.reason), ("failed", "review_tip_mismatch"))

    def test_e_malformed_answer_ends_at_the_first_read(self) -> None:
        for site, submit, before, _ in self._sites():
            with self.subTest(site=site):
                ex, ledger, runner, _ = submit(f"e-{site}")
                res, rows, reads, clock, _ = self._collect(ex, ledger, runner, (OK,) * before + (MALFORMED,), hold=True)
                self.assertEqual((res.outcome, res.reason), ("failed", "collect_ls_remote_malformed"))
                self.assertEqual((len(rows), len(reads.refs), clock.sleeps), (1, before + 1, []))

    def test_e_credential_refusal_ends_before_any_repeat(self) -> None:
        refusal = "passthrough environment variable contains control characters"
        for site, submit in (("orca", self._orca_writer), ("agy", self._agy_writer)):
            with self.subTest(site=site):
                ex, ledger, runner, _ = submit(f"cred-{site}")
                _mismatched_credential(self.config_dir)
                path = self.config_dir / "local-exec.json"
                doc = json.loads(path.read_text(encoding="utf-8"))
                doc["repo_push_urls"][self.REPO] = "https://git.example.com/org-x/repo-y.git"
                path.write_text(json.dumps(doc), encoding="utf-8")
                with patch.dict(rr.os.environ, {"GH_CONFIG_DIR": "bad\nvalue"}):
                    res, rows, reads, clock, _ = self._collect(ex, ledger, runner, (FAIL,), hold=True)
                self.assertEqual((res.outcome, res.reason), ("failed", f"collect_{refusal}"))
                self.assertEqual((len(rows), reads.refs, clock.sleeps), (1, [], []))


def ex_placement(ledger: Ledger, ex) -> str:
    return next(ev["placement"] for ev in ledger.read_events() if ev.get("type") == "submit" and ev.get("node") == ex.node_id)


# The parents only lend their fixtures: their own tests run in their own modules.
for _case, _parent in ((CursorBranchPollTests, done.CursorDoneMarkerTests), (ClaudeBranchPollTests, ask.ClaudeCloudAskTests),
                       (CloudReviewPollTests, crd.CloudReviewIOTests), (RemoteCollectTests, rr.RemoteReviewTest)):
    for _name in dir(_parent):
        if _name.startswith("test_") and _name not in vars(_case):
            setattr(_case, _name, None)


if __name__ == "__main__":
    unittest.main()
