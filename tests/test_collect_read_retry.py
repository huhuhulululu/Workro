"""A failed ls-remote during a collection is a missing observation, not an answer.

Scripts name one ls-remote result per letter: F failed, M malformed, E empty answer, A/B a commit,
G the real answer of the fixture remote. Past its end a script repeats `rest`.
"""
from __future__ import annotations

import dataclasses
import json
import os
import unittest
from unittest.mock import patch

from tests import test_cloud_review_delivery, test_cursor_cloud, test_remote_review, test_s9_cloud_clean_stop
from workro import cursor_cloud, exec_local, remote_dispatch
from workro.ledger import Ledger

FAILED = "ls_remote_failed"
SHA = {"A": "a" * 40, "B": "b" * 40}
Result = exec_local.CommandResult


class Script:
    """Fake clock plus scripted ls-remote answers; anything else goes to `git`."""

    def __init__(self, script, rest, git=None, *, only=None):
        self.script, self.rest, self.git, self.only = list(script), rest, git, only
        self.now, self.sleeps, self.reads = 0.0, [], 0

    def mono(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def runner(self, argv, **kwargs):
        if "ls-remote" not in argv or (self.only and not self.only(argv[-1])):
            return self.git(argv, **kwargs) if self.git else Result(0, "", "")
        self.reads += 1
        step = self.script.pop(0) if self.script else self.rest
        if step == "G":
            return self.git(argv, **kwargs)
        ref = argv[-1].replace("claude/*", "claude/x")
        return {"F": Result(128, "", "synthetic failure"), "M": Result(0, "garbage\n", ""),
                "E": Result(0, "", "")}.get(step) or Result(0, f"{SHA[step]}\t{ref}\n", "")


class FixtureCase(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        return case


class CloudPollTests(FixtureCase):
    """Every cloud poll read, through the real single-shot readers."""

    # `fresh` is the read after FINISHED (two loop reads come first); `listing` is the claude/* listing.
    KINDS = {"stable": "", "cursor": "", "fresh": "AA", "claude": "", "listing": ""}

    def poll(self, kind, script, *, rest="E", timeout=1000.0, **claude_kw):
        if kind == "cursor":
            # Confirm the same head once more after FINISHED in the successful scripts.
            script = {"AFA": "AFAA", "FFFFAFFFFA": "FFFFAFFFFAA", "AFBB": "AFBBB"}.get(script, script)
        s = Script(self.KINDS[kind] + script, rest)
        common = dict(push_credential=None)
        if kind == "stable":
            out = cursor_cloud._poll_until_stable("git", "url", "workro/x", s.runner, timeout, 10.0, (), s.mono, s.sleep, **common)
        elif kind in ("cursor", "fresh"):
            def inspect(*args, allow_trailing_coauthor=False, **kwargs):
                return ("pending", None, "done") if kind == "fresh" and not allow_trailing_coauthor else ("pushed", None, None)
            with patch.object(cursor_cloud, "_inspect_cursor_branch", inspect):
                verdict, *out = cursor_cloud._poll_cursor_branch(
                    "git", "url", "workro/x", "0" * 40, "x", (), (), "state", (), s.runner, timeout, 10.0, s.mono, s.sleep,
                    status_fn=lambda: "FINISHED", **common)
            self.assertEqual(verdict, "pushed" if out[0] else "refused" if out[1] else "timeout")
        else:
            s.only = lambda ref: ref.endswith("claude/*") == (kind == "listing")
            with patch.object(cursor_cloud, "_inspect_claude_branch_trailer", return_value=(True, None)):
                _, *out = cursor_cloud._poll_claude_branch(
                    "git", "url", "workro/x", "uuid", (), "state", s.runner, timeout, 10.0, (), s.mono, s.sleep, **claude_kw, **common)
        s.reads -= len(self.KINDS[kind])
        return tuple(out), s

    def test_a_failed_read_then_good_reads_collects(self):
        for kind in self.KINDS:
            with self.subTest(poll=kind):
                self.assertEqual(self.poll(kind, "FAA", rest="A")[0], (SHA["A"], None))
                # The observation before the failure still counts.
                out, s = self.poll(kind, "AFA" if kind != "fresh" else "FA")
                self.assertEqual((out, set(s.sleeps)), ((SHA["A"], None), {10.0}))

    def test_b_five_in_a_row_end_it_and_a_good_read_resets_the_count(self):
        for kind in self.KINDS:
            with self.subTest(poll=kind):
                out, s = self.poll(kind, "", rest="F")
                self.assertEqual((out, s.reads), ((None, FAILED), 5))
                # For `fresh` the moved head B is a good read that sends it back to the loop.
                script = "FFFFBFFFFBFFFFB" if kind == "fresh" else "FFFFAFFFFA"
                self.assertEqual(self.poll(kind, script)[0], (SHA[script[-1]], None))

    def test_c_failures_stop_at_the_same_deadline(self):
        for kind in self.KINDS:
            with self.subTest(poll=kind):
                timeout = 35.0 if kind == "fresh" else 25.0
                out, s = self.poll(kind, "", rest="F", timeout=timeout)
                today, t = self.poll(kind, "", rest="E", timeout=timeout)
                self.assertEqual((out, s.now), ((None, None), timeout))
                self.assertEqual((today, t.now), (out, s.now))

    def test_d_failed_read_is_neither_stability_nor_absence(self):
        for kind in self.KINDS:
            with self.subTest(poll=kind):
                if kind != "fresh":
                    self.assertEqual(self.poll(kind, "AFB", timeout=100.0)[0], (None, None))
                    self.assertEqual(self.poll(kind, "AFBB")[0], (SHA["B"], None))
                if kind == "claude":
                    gone = dict(timeout=25.0, session_phase=lambda: "ended", had_pre_head=True)
                    self.assertEqual(self.poll(kind, "", rest="E", **gone)[0], (None, "claude_cloud_no_delivery"))
                    self.assertEqual(self.poll(kind, "E", rest="F", **gone)[0], (None, None))

    def test_d_branch_change_seen_beside_a_failed_listing_is_kept(self):
        branch, listing = list("ABA"), list("EFE")
        s = Script("", "E")

        def runner(argv, **kwargs):
            source = listing if argv[-1].endswith("claude/*") else branch
            return Script(source.pop(0) if source else "E", "E").runner(argv)

        with patch.object(cursor_cloud, "_inspect_claude_branch_trailer", return_value=(True, None)):
            out = cursor_cloud._poll_claude_branch("git", "url", "workro/x", "uuid", (), "state", runner, 50.0, 10.0, (), s.mono, s.sleep)
        self.assertEqual(out, (None, None, None))

    def test_e_other_reasons_end_it_on_the_first_read(self):
        # The cloud readers turn a malformed line into an empty answer, so the reason is injected here.
        for reason in ("invalid_push_credential", "ls_remote_malformed"):
            for kind in self.KINDS:
                with self.subTest(poll=kind):
                    target, bad = ("_ls_remote_claude_branches", ([], reason)) if kind == "listing" else ("_poll_ls_remote", (None, reason))
                    answers = [(SHA["A"], None)] * len(self.KINDS[kind]) + [bad]
                    with patch.object(cursor_cloud, target, side_effect=answers) as read:
                        out, s = self.poll(kind, "")
                    self.assertEqual((out, read.call_count, len(s.sleeps)), ((None, reason), len(answers), len(answers) // 2))


class CloudCollectTests(FixtureCase):
    """Outcome and ledger rows of the cloud collect functions."""

    def check(self, collect, *, pushed, timeout):
        for script, rest, limit, expected in (("F", "G", 60.0, pushed), ("", "F", 60.0, ("refused", FAILED, [])), ("", "F", 3.0, timeout)):
            with self.subTest(expected=expected):
                result, rows = collect(script, rest, limit)
                self.assertEqual((result.outcome, result.reason, [(r["type"], r["reason"]) for r in rows]), expected)

    def test_cursor_writer(self):
        fx = self.fixture(test_cursor_cloud.CursorCloudAdapterTests)

        def collect(script, rest, limit):
            ledger = Ledger(str(fx.root / f"state-{script}-{limit}"))
            ex = cursor_cloud.execute_cursor_cloud(fx._make_record(), placement="cursor_cloud", ledger=ledger, config_dir=fx.config_dir,
                                                   handover={"node": "impl-1", "data_level": "normal"}, now=1700000000.0)
            good = lambda argv, **kw: Result(0, f"{SHA['A']}\t{argv[-1]}\n", "")
            s = Script(script, rest, fx._fake_verify_git_runner(good, commit_sha=SHA["A"]))
            before = len(ledger.read_events())
            result = cursor_cloud.collect_cursor_cloud(ex, ledger=ledger, config_dir=fx.config_dir, git_runner=s.runner, timeout_s=limit,
                                                       poll_s=1.0, now=1700000005.0, sleep_fn=s.sleep, monotonic_fn=s.mono)
            return result, ledger.read_events()[before:]

        late = "cursor_cloud_collect_timeout"
        self.check(collect, pushed=("pushed", "pushed", [("receipt", "pushed")]), timeout=("timeout", late, [("receipt", late)]))

    def test_claude_writer(self):
        fx = self.fixture(test_s9_cloud_clean_stop.S9CloudCleanStopAdapterTests)

        def collect(script, rest, limit):
            ledger, ex, spec = fx._dispatch(f"retry-{len(script)}-{int(limit)}")
            git = fx._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": SHA["A"]})
            result, _, rows = fx._collect(ledger, ex, Script(script, rest, git).runner, timeout_s=limit, poll_s=1.0)
            return result, rows

        late = "claude_cloud_collect_timeout"
        self.check(collect, pushed=("pushed", "pushed", [("receipt", "pushed")]), timeout=("timeout", late, [("receipt", late)]))

    def _verify_fetch_fault(self, inner, *, fail_fetch):
        """Inject verify-level fetch failures (--depth=1 trailer probes stay on `inner`)."""
        if fail_fetch is None:

            def runner(argv, **kwargs):
                if "fetch" in argv and "init" not in argv and "--depth=1" not in argv:
                    return Result(128, "", "synthetic fetch failure")
                return inner(argv, **kwargs)

            return runner
        state = {"fetch_fails": fail_fetch}

        def runner(argv, **kwargs):
            if (
                state["fetch_fails"]
                and "fetch" in argv
                and "init" not in argv
                and "--depth=1" not in argv
            ):
                state["fetch_fails"] -= 1
                return Result(128, "", "synthetic fetch failure")
            return inner(argv, **kwargs)

        return runner

    def test_f_one_or_two_fetch_failures_then_good_collects(self):
        for collect_name, collect_fn in (
            ("cursor", self.test_cursor_writer),
            ("claude", self.test_claude_writer),
        ):
            fx = self.fixture(test_cursor_cloud.CursorCloudAdapterTests if collect_name == "cursor"
                              else test_s9_cloud_clean_stop.S9CloudCleanStopAdapterTests)
            for fails in (1, 2):
                with self.subTest(cloud=collect_name, fails=fails):
                    ledger = Ledger(str(fx.root / f"state-fetch-{collect_name}-{fails}"))
                    if collect_name == "cursor":
                        ex = cursor_cloud.execute_cursor_cloud(fx._make_record(), placement="cursor_cloud", ledger=ledger,
                                                               config_dir=fx.config_dir, handover={"node": "impl-1", "data_level": "normal"},
                                                               now=1700000000.0)
                        good_ls = lambda argv, **kw: Result(0, f"{SHA['A']}\t{argv[-1]}\n", "")
                        inner = fx._fake_verify_git_runner(good_ls, commit_sha=SHA["A"])
                        git = self._verify_fetch_fault(inner, fail_fetch=fails)
                        before = len(ledger.read_events())
                        s = Script("A", "A", git)
                        result = cursor_cloud.collect_cursor_cloud(ex, ledger=ledger, config_dir=fx.config_dir, git_runner=s.runner,
                                                                   timeout_s=60.0, poll_s=1.0, now=1700000005.0, sleep_fn=s.sleep, monotonic_fn=s.mono)
                        rows = ledger.read_events()[before:]
                    else:
                        ledger, ex, spec = fx._dispatch(f"fetch-{fails}")
                        good = fx._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": SHA["A"]})
                        git = self._verify_fetch_fault(good, fail_fetch=fails)
                        result, _, rows = fx._collect(ledger, ex, git, timeout_s=60.0, poll_s=1.0)
                    self.assertEqual((result.outcome, [(r["type"], r.get("reason")) for r in rows]),
                                     ("pushed", [("receipt", "pushed")]))

    def test_g_three_fetch_failures_refuse_without_receipt(self):
        for collect_name in ("cursor", "claude"):
            with self.subTest(cloud=collect_name):
                fx = self.fixture(test_cursor_cloud.CursorCloudAdapterTests if collect_name == "cursor"
                                  else test_s9_cloud_clean_stop.S9CloudCleanStopAdapterTests)
                ledger = Ledger(str(fx.root / f"state-fetch-refuse-{collect_name}"))
                if collect_name == "cursor":
                    ex = cursor_cloud.execute_cursor_cloud(fx._make_record(), placement="cursor_cloud", ledger=ledger,
                                                           config_dir=fx.config_dir, handover={"node": "impl-1", "data_level": "normal"},
                                                           now=1700000000.0)
                    good_ls = lambda argv, **kw: Result(0, f"{SHA['A']}\t{argv[-1]}\n", "")
                    inner = fx._fake_verify_git_runner(good_ls, commit_sha=SHA["A"])
                    git = self._verify_fetch_fault(inner, fail_fetch=None)
                    before = len(ledger.read_events())
                    s = Script("AA", "A", git)
                    result = cursor_cloud.collect_cursor_cloud(ex, ledger=ledger, config_dir=fx.config_dir, git_runner=s.runner,
                                                               timeout_s=3.0, poll_s=1.0, now=1700000005.0, sleep_fn=s.sleep, monotonic_fn=s.mono)
                    rows = ledger.read_events()[before:]
                    self.assertEqual((result.outcome, result.reason), ("timeout", "cursor_cloud_collect_timeout"))
                    self.assertEqual(len(rows), 1)
                else:
                    ledger, ex, spec = fx._dispatch("fetch-refuse")
                    good = fx._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": SHA["A"]})
                    git = self._verify_fetch_fault(good, fail_fetch=3)
                    result, _, rows = fx._collect(ledger, ex, git, timeout_s=60.0, poll_s=1.0)
                    self.assertEqual((result.outcome, result.reason, rows), ("refused", "cursor_fetch_failed", []))

    def test_cloud_review(self):
        fx = self.fixture(test_cloud_review_delivery.CloudReviewIOTests)

        def collect(script, rest, limit):
            ledger, node = Ledger(str(fx.root / f"state-{script}-{limit}")), f"rev-{len(script)}-{int(limit)}"
            sent = fx._dispatch_review(ledger, node_id=node, wait_timeout_s=120.0)
            fx._push_commit(sent.review_branch, parent_ref=fx.receipt_sha, tag=node,
                            files={sent.verdict_file: fx._verdict_bytes("APPROVE", sent.nonce, fx.receipt_sha)})
            s, before = Script(script, rest, fx._real_time_git), len(ledger.read_events())
            result = cursor_cloud.collect_cursor_cloud_review(sent, ledger=ledger, config_dir=fx.config_dir, git_runner=s.runner, timeout_s=limit,
                                                              poll_s=1.0, now=1700000010.0, sleep_fn=s.sleep, monotonic_fn=s.mono)
            return result, ledger.read_events()[before:]

        late = "review_verdict_missing"
        self.check(collect, pushed=("approve", "review_approved", [("receipt", "review_approved")]), timeout=("missing", late, [("receipt", late)]))


class RemoteCollectTests(FixtureCase):
    """Every read of _collect_orca_remote and collect_remote."""

    # Collection reads in order. A dead review reads its branch twice; the last read of a review is the writer ref.
    KINDS = {"orca_writer": 1, "orca_review": 2, "orca_dead_review": 3, "agy_writer": 1, "agy_handoff": 1, "agy_review": 2, "agy_review_sha": 2}

    def setUp(self):
        super().setUp()
        self.fx = fx = self.fixture(test_remote_review.RemoteReviewTest)
        ledger, self.tip, self.digest, self.worker, self.now = fx._prepare_agy_review_repo()
        self.seed, self.count = ledger.read_events(), 0
        env = patch.dict(os.environ, {"FAKE_LOG": str(fx.root / "agy.log"), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"})
        env.start()
        self.addCleanup(env.stop)

    def collect(self, kind, script, *, timeout=300.0):
        fx, self.count = self.fx, self.count + 1
        node, did = f"retry-{self.count}", f"ctx_retry{self.count:04d}"
        ledger = Ledger(str(fx.root / f"state-{node}"))
        orca, review = kind.startswith("orca"), "review" in kind
        other_family = dict(agent="codex", model="gpt-5.4", family="openai") if orca else {}
        ledger.append_many([dict(row, **other_family) for row in self.seed])
        placement = "remote-a" if orca else "agy_cloud"
        body = json.dumps({"ok": True, "result": {"dispatchId": did, "state": "stopped" if "dead" in kind else "succeeded", "waitingOnHuman": False}})
        show = lambda argv, **kw: exec_local.default_runner(argv, **kw) if argv[0] == "git" else Result(0, body, "")
        if review and orca:
            ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
            ex = fx._submit_review(ledger, node, did, self.now, state="running")[0]
        elif review:
            ex = fx._submit_agy_review(ledger, node, self.now)
        else:
            fields = {} if orca else dict(agent="agy", model="gemini-2.5-pro", family="google")
            record = fx._make_record(node_id=node, task_id=node, **fields)
            record = record if orca else dataclasses.replace(record, lane="agy-cloud")
            ex = remote_dispatch.execute_remote(record, placement=placement, ledger=ledger,
                                                config_dir=fx.config_dir, runner=show if orca else None, now=self.now)
        self.assertEqual(ex.status, "submitted", ex)
        if review:
            fx._push_review_verdict(self.worker, self.tip, ex, digest=self.digest)
            self.pushed = fx.git(self.worker, "rev-parse", "HEAD").strip()
        else:
            self.pushed = fx._push_branch_commit(ex.branch)
        wait = Result(20 if kind == "agy_handoff" else 0, f"commit={self.pushed}\n" if kind in ("agy_handoff", "agy_review_sha") else "", "")
        s, before = Script(script, "G", exec_local.default_runner), len(ledger.read_events())
        result = remote_dispatch.collect_remote(
            ex, ledger=ledger, placement=placement, config_dir=fx.config_dir, git_runner=s.runner, now=self.now, timeout_s=timeout,
            runner=show if orca else (lambda argv, **kw: wait if "wait" in argv else Result(0, "", "")), sleep=s.sleep, monotonic=s.mono)
        rows = [(r["type"], r.get("status"), r.get("reason")) for r in ledger.read_events()[before:]]
        return result, rows, s

    def sites(self):
        return [(kind, "G" * site) for kind, reads in self.KINDS.items() for site in range(reads)]

    def assert_collected(self, kind, result):
        self.assertEqual((result.outcome, result.commit), ("needs_human" if kind == "agy_handoff" else "pushed", self.pushed), result)

    def assert_ended(self, kind, reason, result, rows):
        """The outcome and rows a single read with this reason has always produced."""
        name = f"collect_{reason}"
        if kind == "agy_handoff":
            expected = ("needs_human", "needs_human", 20), [("receipt", "needs_human", "needs_human")]
        elif kind.startswith("orca"):
            expected = ("failed", name, 23), [("receipt", "backpressure", name)]
        elif kind == "agy_writer":
            expected = ("failed", name, 0), [("unknown_submitted", "needs_you", name)]
        else:
            expected = ("failed", name, 1), [("receipt", "failed", name)]
        self.assertEqual(((result.outcome, result.reason, result.exit_code), rows), expected)
        self.assertIsNone(result.commit)

    def test_a_failed_read_then_good_reads_collects(self):
        for kind, good in self.sites():
            with self.subTest(kind=kind, read=len(good) + 1):
                result, _, s = self.collect(kind, good + "F")
                self.assert_collected(kind, result)
                self.assertEqual(len(s.sleeps), 1)

    def test_b_five_in_a_row_end_it(self):
        for kind, good in self.sites():
            with self.subTest(kind=kind, read=len(good) + 1):
                result, rows, s = self.collect(kind, good + "FFFFF")
                self.assert_ended(kind, FAILED, result, rows)
                self.assertEqual((s.reads, len(s.sleeps)), (len(good) + 5, 4))

    def test_b_a_good_read_resets_the_count(self):
        for kind, reads in self.KINDS.items():
            with self.subTest(kind=kind):
                result, _, s = self.collect(kind, "FFFFG" * reads)
                self.assert_collected(kind, result)
                self.assertEqual(s.reads, 5 * reads)

    def test_c_failures_stop_at_the_deadline(self):
        for kind, good in self.sites():
            with self.subTest(kind=kind, read=len(good) + 1):
                result, rows, s = self.collect(kind, good + "F" * 9, timeout=5.0)
                self.assertEqual(s.now, 5.0)
                if kind == "agy_handoff":
                    expected = ("needs_human", "needs_human"), [("receipt", "needs_human", "needs_human")]
                elif kind.startswith("agy_review") and good:
                    # The writer-ref read has always had its own budget and this reason.
                    expected = ("failed", "deadline_exceeded"), [("receipt", "failed", "deadline_exceeded")]
                else:
                    expected = ("needs_human", "collect_timeout"), [("unknown_submitted", "needs_you", "collect_timeout")]
                self.assertEqual(((result.outcome, result.reason), rows), expected)

    def test_d_the_read_after_a_failure_is_judged_on_its_own(self):
        for kind, script, reason in (
            ("agy_review_sha", "FB", "conflicting_remote_commit"), ("agy_review", "GFB", "review_tip_mismatch"),
            ("orca_review", "GFB", "review_tip_mismatch"), ("orca_writer", "FE", "collect_remote_commit_not_found"),
            ("agy_writer", "FE", "collect_remote_commit_not_found"),
        ):
            with self.subTest(kind=kind, script=script):
                result, _, s = self.collect(kind, script)
                self.assertEqual((result.outcome, result.reason, s.reads), ("failed", reason, len(script)))

    def test_e_malformed_answer_and_refused_credentials_end_it_on_the_first_read(self):
        real = remote_dispatch._ls_remote_commit
        for kind, good in self.sites():
            with self.subTest(kind=kind, read=len(good) + 1):
                result, rows, s = self.collect(kind, good + "M")
                self.assert_ended(kind, "ls_remote_malformed", result, rows)
                self.assertEqual((s.reads, s.sleeps), (len(good) + 1, []))
        for kind, prefix in (("orca_writer", 0), ("agy_writer", 0), ("agy_review", 0)):
            with self.subTest(kind=kind, reason="credential"):
                calls = []

                def refused(*args, **kwargs):
                    if kwargs.get("git_runner") is None:
                        return real(*args, **kwargs)  # Pre-dispatch reads.
                    calls.append(args)
                    return None, "invalid_push_credential"

                with patch.object(remote_dispatch, "_ls_remote_commit", refused):
                    result, _, s = self.collect(kind, "")
                self.assertIn("invalid_push_credential", result.reason)
                self.assertEqual((result.outcome, len(calls), s.sleeps), ("failed", 1, []))


if __name__ == "__main__":
    unittest.main()
