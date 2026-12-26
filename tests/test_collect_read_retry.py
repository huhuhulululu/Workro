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

from tests import (
    test_cloud_read_before_submit, test_cloud_review_delivery, test_cursor_cloud, test_remote_review,
    test_s9_cloud_clean_stop,
)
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

    def test_review_final_poll_keeps_positive_timeout_and_the_two_poll_rule(self):
        # Ended agent: a retry started at the grace deadline still gets >=1s, but its first sight of a head is not delivered.
        s, timeouts = Script("BBBF", "A"), []

        def git(argv, **kwargs):
            timeouts.append(kwargs["timeout"])
            if s.now == 60.0:
                s.now += 2.0
            return s.runner(argv, **kwargs)

        out = cursor_cloud._poll_until_stable(
            "git", "url", "workro/x", git, 900.0, 15.0, (), s.mono, s.sleep,
            start_sha=SHA["B"], status_fn=lambda remaining: "FINISHED")
        self.assertEqual((out, s.now, s.reads), ((None, None), 62.0, 5))
        self.assertGreaterEqual(min(timeouts), 1.0)

        # A confirming final poll that finishes past the deadline still collects, ended or not.
        for answer, wait in (("FINISHED", 900.0), ("RUNNING", 60.0)):
            with self.subTest(confirming=answer):
                s2, timeouts2 = Script("BBBAA", "A"), []

                def git2(argv, **kwargs):
                    timeouts2.append(kwargs["timeout"])
                    if s2.now == 60.0:
                        s2.now += 2.0
                    return s2.runner(argv, **kwargs)

                out2 = cursor_cloud._poll_until_stable(
                    "git", "url", "workro/x", git2, wait, 15.0, (), s2.mono, s2.sleep,
                    start_sha=SHA["B"], status_fn=lambda remaining, a=answer: a)
                self.assertEqual((out2, s2.now, s2.reads), ((SHA["A"], None), 62.0, 5))
                self.assertGreaterEqual(min(timeouts2), 1.0)

        # A failed final read does not confirm the head of the poll before it, ended or not.
        for answer in ("FINISHED", "RUNNING"):
            with self.subTest(status=answer):
                s3 = Script("BBBAF", "F")
                out3 = cursor_cloud._poll_until_stable(
                    "git", "url", "workro/x", s3.runner, 60.0, 15.0, (), s3.mono, s3.sleep,
                    start_sha=SHA["B"], status_fn=lambda remaining, a=answer: a)
                self.assertEqual(out3, (None, None))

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


class DeliveredBranchReadTests(FixtureCase):
    """The reads of a delivered branch: every fetch of both clouds, and the last ls-remote of a Claude delivery."""

    SITES = {"cursor": "cursor_cloud", "probe": "claude_cloud", "verify": "claude_cloud", "final": "claude_cloud"}
    NO_FETCH, NO_READ = ("refused", "cursor_fetch_failed", []), ("refused", FAILED, [])

    def setUp(self):
        super().setUp()
        self.count = 0
        self.fixtures = {"cursor_cloud": self.fixture(test_cursor_cloud.CursorCloudAdapterTests),
                         "claude_cloud": self.fixture(test_s9_cloud_clean_stop.S9CloudCleanStopAdapterTests)}

    def start(self, site):
        """Dispatch one writer. Its branch has the finished head A from the first read on."""
        self.count += 1
        self.site, self.placement, self.now = site, self.SITES[site], 0.0
        self.fx = fx = self.fixtures[self.placement]
        if self.placement == "claude_cloud":
            self.ledger, self.ex, spec = fx._dispatch(f"delivered-{self.count}")
            self.git = fx._session_git(branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": SHA["A"]})
            return spec
        else:
            self.ledger = Ledger(str(fx.root / f"state-delivered-{self.count}"))
            self.ex = cursor_cloud.execute_cursor_cloud(fx._make_record(), placement="cursor_cloud", ledger=self.ledger, config_dir=fx.config_dir,
                                                        handover={"node": "impl-1", "data_level": "normal"}, now=1700000000.0)
            head = lambda argv, **kw: Result(0, f"{SHA['A']}\t{argv[-1]}\n", "")
            self.git = fx._fake_verify_git_runner(head, commit_sha=SHA["A"])

    def collect(self, answers=(), *, limit=60.0, takes=0.0, delays=None):
        """Answer the reads of the site from `answers` (None passes one on), then normally. Return the result and the new rows."""
        answers, delays, seen = list(answers), dict(delays or {}), set()
        self.reads, self.sleeps, before = [], [], self.ledger.read_events()

        def site_of(argv):
            if "fetch" in argv:
                return "cursor" if self.placement == "cursor_cloud" else "probe" if "--depth=1" in argv else "verify"
            if "ls-remote" in argv:
                return "listing" if argv[-1].endswith("claude/*") else "final" if "diff" in seen else "branch"
            return "init" if "init" in argv else "diff" if "diff" in argv else None

        def runner(argv, **kwargs):
            site = site_of(argv)
            seen.add(site)
            self.now += delays.pop(site, 0.0)
            if site == self.site:
                self.reads.append((self.now, kwargs["timeout"]))
                if answers:
                    self.now += takes
                    if (answer := answers.pop(0)) is not None:
                        return answer
            return self.git(argv, **kwargs)

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.now += seconds

        result = cursor_cloud.collect_cursor_cloud(
            self.ex, ledger=self.ledger, placement=self.placement, config_dir=self.fx.config_dir, git_runner=runner, timeout_s=limit,
            poll_s=1.0, now=1700000010.0, sleep_fn=sleep, monotonic_fn=lambda: self.now)
        rows = self.ledger.read_events()
        self.assertEqual(rows[:len(before)], before)
        json.dumps(tuple(result))  # No internal marker leaves as a reason.
        return result.outcome, result.reason, [(row["type"], row["reason"]) for row in rows[len(before):]]

    DELIVERED = ("pushed", "pushed", [("receipt", "pushed")])
    LOST = Result(128, "", "synthetic failure")

    def test_one_or_two_missing_answers_then_a_good_one_deliver(self):
        for site in self.SITES:
            for fails, pauses in ((1, [2.0]), (2, [2.0, 5.0])):
                with self.subTest(site=site, fails=fails):
                    self.start(site)
                    self.assertEqual(self.collect([self.LOST] * fails), self.DELIVERED)
                    self.assertEqual((len(self.reads), [s for s in self.sleeps if s != 1.0]), (fails + 1, pauses))

    def test_three_missing_answers_leave_the_ledger_and_a_later_collect_delivers(self):
        for site in self.SITES:
            for limit in (12.0, 60.0):
                with self.subTest(site=site, limit=limit):
                    self.start(site)
                    # A fourth read would have a good answer, but it must not be made.
                    self.assertEqual(self.collect([self.LOST] * 3, limit=limit), self.NO_READ if site == "final" else self.NO_FETCH)
                    self.assertEqual(len(self.reads), 3)
                    self.assertEqual(self.collect(), self.DELIVERED)

    def test_first_try_keeps_its_limit_and_repeats_get_the_time_left(self):
        for site in ("cursor", "verify", "final"):
            with self.subTest(site=site):
                self.start(site)
                self.assertEqual(self.collect([self.LOST] * 2, limit=12.0), self.DELIVERED)
                self.assertEqual(self.reads, [(1.0, 120.0), (3.0, 9.0), (8.0, 4.0)])
        self.start("probe")
        self.collect([self.LOST] * 2, limit=12.0)
        self.assertEqual(self.reads, [(0.0, 12.0), (2.0, 10.0), (7.0, 5.0)])

    def test_no_repeat_starts_after_the_deadline(self):
        for site in self.SITES:
            with self.subTest(site=site):
                self.start(site)
                self.assertEqual(self.collect([self.LOST] * 3, limit=5.0, takes=4.0)[0], "refused")
                self.assertEqual(len(self.reads), 1)
        # The time of the reads before the fetch counts too.
        self.start("probe")
        self.assertEqual(self.collect([self.LOST], limit=5.0, delays={"listing": 4.0}), self.NO_FETCH)
        self.assertEqual(self.reads, [(4.0, 5.0)])

    def test_repeat_fetch_budget_includes_its_own_init(self):
        for site, first in (("cursor", 1.0), ("verify", 1.0), ("probe", 0.0)):
            for init_time in (0.75, 1.0):
                with self.subTest(site=site, init_time=init_time):
                    self.start(site)
                    git = self.git

                    def slow_init(argv, **kwargs):
                        if "init" in argv and self.reads:
                            self.now += init_time
                        return git(argv, **kwargs)

                    self.git = slow_init
                    limit = first + 3.0
                    self.assertEqual(self.collect([self.LOST] * 2, limit=limit), self.NO_FETCH)
                    self.assertEqual(self.reads[1:], [(limit - 0.25, 0.25)] if init_time < 1.0 else [])

    def test_last_ls_remote_stops_when_retry_setup_uses_the_remaining_time(self):
        self.start("final")
        options = cursor_cloud._remote_git_opts

        def slow_setup(*args):
            if self.reads:
                self.now += 1.0
            return options(*args)

        with patch.object(cursor_cloud, "_remote_git_opts", slow_setup):
            self.assertEqual(self.collect([self.LOST], limit=4.0), self.NO_READ)
        self.assertEqual(self.reads, [(1.0, 120.0)])

    def test_a_slow_first_try_does_not_shorten_the_deadline(self):
        for site, limit, takes in (("cursor", 300.0, 119.0), ("probe", 60.0, 30.0), ("verify", 60.0, 30.0), ("final", 60.0, 30.0)):
            with self.subTest(site=site):
                self.start(site)
                self.assertEqual(self.collect([self.LOST], limit=limit, takes=takes), self.DELIVERED)
                self.assertEqual(len(self.reads), 2)

    def test_an_answer_of_the_last_read_is_decided_at_once(self):
        unverified = "claude_cloud_delivery_unverified"
        for name, answer in (("empty", ""), ("moved", f"{SHA['B']}\trefs/heads/x\n")):
            with self.subTest(answer=name):
                self.start("final")
                answer = answer.replace("refs/heads/x", f"refs/heads/{self.ex.branch}")
                self.assertEqual(self.collect([Result(0, answer, "")]), ("failed", unverified, [("receipt", unverified)]))
                self.assertEqual(len(self.reads), 1)

    def test_a_failed_local_init_is_not_a_missing_answer(self):
        self.start("verify")
        inits, git = [], self.git

        def broken(argv, **kwargs):
            if "init" in argv:
                inits.append(argv)
                if len(inits) == 2:
                    return self.LOST
            return git(argv, **kwargs)

        self.git = broken
        self.assertEqual(self.collect(), ("failed", "cursor_fetch_failed", [("receipt", "cursor_fetch_failed")]))
        self.assertEqual((len(inits), self.reads), (2, []))

    def test_an_unanswered_foreign_branch_prevents_verifying_uniqueness(self):
        self.start("probe")
        git = self.git

        def with_foreign(argv, **kwargs):
            if "ls-remote" in argv and argv[-1].endswith("claude/*"):
                return Result(0, f"{SHA['B']}\trefs/heads/claude/other\n", "")
            if "fetch" in argv and "claude/other" in argv[-1]:
                return self.LOST
            return git(argv, **kwargs)

        self.git = with_foreign
        self.assertEqual(self.collect(), self.NO_FETCH)
        self.assertEqual(len(self.reads), 4)  # One match followed by three unanswered probes.
        self.git = git
        self.assertEqual(self.collect(), self.DELIVERED)

    def test_an_unanswered_expected_branch_cannot_be_bypassed_by_a_second_match(self):
        spec = self.start("probe")
        trailer = f"{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {spec['attempt_uuid']}"
        self.fx._push_claude_branch(spec["branch_out"], f"Expected delivery\n\n{trailer}")
        self.fx._push_claude_branch("claude/other", f"Another delivery\n\n{trailer}", content="print('other')\n")
        self.git = exec_local.default_runner
        self.assertEqual(self.collect([self.LOST] * 3), self.NO_FETCH)
        self.assertEqual(len(self.reads), 3)
        reason = "claude_cloud_ambiguous_branch"
        self.assertEqual(self.collect(), ("failed", reason, [("receipt", reason)]))

    def test_review_reads_keep_their_reason(self):
        case = self.fixture(RemoteCollectTests)
        read = remote_dispatch._read_orca_review_verdict
        lost = lambda argv, **kw: self.LOST if "fetch" in argv else Result(0, "", "")
        with patch.object(remote_dispatch, "_read_orca_review_verdict", lambda *args: read(*args[:5], lost, *args[6:])):
            result, rows, _ = case.collect("orca_review", "GG")
        reason = "collect_review_fetch_failed"
        self.assertEqual((result.reason, result.exit_code, rows), (reason, 24, [("receipt", "backpressure", reason)]))
        out = cursor_cloud._verify_and_read_review_verdict(
            "git", "url", "workro/x", SHA["A"], SHA["B"], "REVIEW_VERDICT.txt", str(case.fx.root / "scratch"), (), lost, 5.0)
        self.assertEqual(out, (None, "fetch_failed", None))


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


class ReworkBaseReadTests(FixtureCase):
    def test_rework_rev_parse_timeout_rejects_before_submit_without_retry(self):
        case = self.fixture(test_cloud_read_before_submit.ReadBeforeSubmitTests)
        git = test_cloud_read_before_submit.Git("commit", (1,), how="timeout")
        case.assert_refused(case.dispatch("rework", git), "rework_base_moved")
        self.assertEqual(sum(site == "commit" for site, _ in git.calls), 1)
        self.assertEqual(git.sleeps, [])


class PostFetchGitReadTests(FixtureCase):
    """Local git reads after a good fetch retry like a missing fetch; readable answers keep their meaning."""

    SHA_A, BASE = "a" * 40, "b" * 40
    NO_RECEIPT = ("refused", "cursor_fetch_failed", [])
    DELIVERED = ("pushed", "pushed", [("receipt", "pushed")])
    RAW_ROW = f":100644 100644 {'a' * 40} {'b' * 40} M\x00src/app.py"
    RAISED, KILLED, FATAL = OSError("synthetic git failure"), Result(-9, "", ""), Result(128, "", "synthetic failure")
    # Every way a read can stay without a usable answer. Exit code 128 of merge-base is an answer.
    FAULTS = {
        "rev-parse": (RAISED, KILLED, FATAL, Result(0, "garbage\n", "")),
        "cat-file": (RAISED, KILLED, FATAL, Result(0, f"tree {'0' * 40}\n", "")),
        "merge-base": (RAISED, KILLED, Result(2, "", "")),
        "diff": (RAISED, KILLED, FATAL, Result(0, RAW_ROW, ""), Result(0, "garbage\x00", "")),
    }

    def setUp(self):
        super().setUp()
        self.cursor = self.fixture(test_cursor_cloud.CursorCloudAdapterTests)
        self.claude = self.fixture(test_s9_cloud_clean_stop.S9CloudCleanStopAdapterTests)
        self.count = 0

    def faults(self):
        for cmd, faults in self.FAULTS.items():
            for fault in faults:
                yield cmd, fault

    def faulty(self, base, cmd: str, fault, times: int):
        """Give `fault` for the first `times` reads by `cmd` that follow the fetch of the acceptance."""
        self.hits, accepting = 0, False

        def runner(argv, **kwargs):
            nonlocal accepting
            if "fetch" in argv:
                accepting = "--depth=1" not in argv  # The trailer probe of a Claude session fetches with a depth.
            if accepting and cmd in argv:
                self.hits += 1
                if self.hits <= times:
                    if isinstance(fault, Exception):
                        raise fault
                    return fault
            return base(argv, **kwargs)

        return runner

    def cursor_git(self):
        return self.cursor._fake_verify_git_runner(
            lambda *a, **kw: Result(0, f"{self.SHA_A}\trefs/heads/workro/impl-1\n", ""), commit_sha=self.SHA_A)

    def claude_git(self, spec, **kw):
        return self.claude._session_git(
            branch=spec["branch_out"], trailer=spec["attempt_uuid"], current={"sha": self.SHA_A}, **kw)

    def start(self, path: str, **git_kw):
        """Submit one attempt; return its good git and a collect that gives (outcome, reason, new rows)."""
        self.count += 1
        if path == "claude":
            ledger, ex, spec = self.claude._dispatch(f"post-fetch-{self.count}")
            git = self.claude_git(spec, **git_kw)
            read = lambda runner: self.claude._collect(ledger, ex, runner, timeout_s=60.0)[0]
        else:
            fx, git = self.cursor, self.cursor_git()
            ledger = Ledger(str(fx.root / f"post-fetch-{self.count}"))
            ex = cursor_cloud.execute_cursor_cloud(
                fx._make_record(), placement="cursor_cloud", ledger=ledger, config_dir=fx.config_dir,
                handover={"node": "impl-1", "data_level": "normal"}, now=1700000000.0)

            def read(runner):
                clock = Script("", "G")
                return cursor_cloud.collect_cursor_cloud(
                    ex, ledger=ledger, config_dir=fx.config_dir, git_runner=runner, timeout_s=60.0,
                    poll_s=1.0, now=1700000005.0, sleep_fn=clock.sleep, monotonic_fn=clock.mono)

        def collect(runner):
            before = len(ledger.read_events())
            result = read(runner)
            return result.outcome, result.reason, [(r["type"], r["reason"]) for r in ledger.read_events()[before:]]

        return git, collect

    def test_read_once_returns_fetch_failed_without_raising(self):
        _, _, spec = self.claude._dispatch("read-once")
        for cmd, fault in self.faults():
            with self.subTest(cmd=cmd, fault=fault):
                verdict = cursor_cloud._inspect_cursor_branch(
                    "git", self.cursor.REPO, "workro/impl-1", self.SHA_A, self.BASE, "impl-1", ("src/**",),
                    str(self.cursor.root / "scratch"), (), self.faulty(self.cursor_git(), cmd, fault, 1), 30.0)
                self.assertEqual((verdict, self.hits), (("failed", "cursor_fetch_failed", None), 1))
                reason = cursor_cloud._verify_branch(
                    "git", self.claude.REPO, spec["branch_out"], self.SHA_A, self.BASE, ("src/**",),
                    str(self.claude.root / "scratch"), (), self.faulty(self.claude_git(spec), cmd, fault, 1), 30.0,
                    expected_attempt_uuid=spec["attempt_uuid"])
                self.assertEqual((reason, self.hits), ("cursor_fetch_failed", 1))

    def assert_one_failure_delivers(self, path):
        for cmd, fault in self.faults():
            with self.subTest(cmd=cmd, fault=fault):
                git, collect = self.start(path)
                self.assertEqual(collect(self.faulty(git, cmd, fault, 1)), self.DELIVERED)
                self.assertEqual(self.hits, 2)

    def assert_staying_failure_refuses(self, path):
        for cmd, fault in self.faults():
            with self.subTest(cmd=cmd, fault=fault):
                git, collect = self.start(path)
                self.assertEqual(collect(self.faulty(git, cmd, fault, 3)), self.NO_RECEIPT)
                self.assertEqual(self.hits, 3)
                # The attempt is still open: a later collect takes the same work.
                self.assertEqual(collect(git), self.DELIVERED)

    def test_inspect_one_failure_then_answer_delivers(self):
        self.assert_one_failure_delivers("cursor")

    def test_verify_one_failure_then_answer_delivers(self):
        self.assert_one_failure_delivers("claude")

    def test_inspect_staying_failure_refuses_without_receipt(self):
        self.assert_staying_failure_refuses("cursor")

    def test_verify_staying_failure_refuses_without_receipt(self):
        self.assert_staying_failure_refuses("claude")

    def test_merge_base_exit_1_and_128_are_answers(self):
        reason = "cursor_head_not_descendant"
        for path in ("cursor", "claude"):
            for code in (1, 128):
                with self.subTest(path=path, code=code):
                    git, collect = self.start(path)
                    out = collect(self.faulty(git, "merge-base", Result(code, "", ""), 9))
                    self.assertEqual((out, self.hits), (("failed", reason, [("receipt", reason)]), 1))

    def test_reread_diff_still_yields_ask_only_question(self):
        for fault in self.FAULTS["diff"]:
            with self.subTest(fault=fault):
                git, collect = self.start("claude", diff_rows=(("000000", "100644", "A", "CLOUD_ASK.md"),))
                outcome, reason, rows = collect(self.faulty(git, "diff", fault, 1))
                self.assertEqual((outcome, reason, rows[-1][1]), ("needs_human", "needs_human", "needs_human"))
                self.assertEqual(self.hits, 2)


if __name__ == "__main__":
    unittest.main()
