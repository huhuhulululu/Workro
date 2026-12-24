"""A git read that got no answer before a cloud submit is read again; a wrong answer still stops at once.

Dispatches run through the public entry points against the local bare remote of tests/test_claude_cloud.py. The git
runner fails or changes chosen answers; the clock and the pause are replaced, so nothing here waits.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import test_claude_cloud as cc
from workro import accept, cursor_cloud, exec_local, rule_bundle
from workro.ledger import Ledger

OTHER = "2" * 40
MOVED, MISMATCH, UNREADABLE = "rework_base_moved", rule_bundle.RULES_MISMATCH_REASON, rule_bundle.RULES_UNREADABLE_REASON
NO_LS = "cursor_precheck_ls_remote_failed"
Result = exec_local.CommandResult


def site_of(argv):
    """The read a git command belongs to: base (main or the rework branch), rules (the fetch), own branch."""
    if "init" in argv:
        return "init"
    if "ls-remote" in argv:
        return "base" if argv[-1] in ("refs/heads/main", "refs/heads/workro/prior") else "own"
    return "rules" if "fetch" in argv else "commit" if "rev-parse" in argv else None


class Git:
    """Real local git with a fake clock. `fail` numbers the reads of `site` that get no answer, each costing `cost`."""

    def __init__(self, site=None, fail=(), *, how="exit", cost=0.0, answer=None, durations=None):
        self.site, self.fail, self.how, self.cost, self.answer = site, fail, how, cost, answer
        self.durations, self.calls = durations or {}, []
        self.now, self.sleeps, self.reads, self.timeouts = 50.0, [], [], []

    def mono(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self, argv, cwd=None, env=None, timeout=None):
        site = site_of(argv)
        if site in ("base", "rules", "own"):
            self.reads.append(site)
        self.calls.append((site, timeout))
        occurrence = sum(1 for command, _ in self.calls if command == site)
        self.now += self.durations.get((site, occurrence), 0.0)
        if (site == self.site and occurrence in self.fail) or (site, occurrence) in self.fail:
            self.now += self.cost
            self.timeouts.append(timeout)
            if self.how == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if self.how == "runner":
                raise OSError("synthetic")
            return Result(128, "", "synthetic failure")
        if site == self.site and self.answer is not None and (out := self.answer(argv, occurrence)) is not None:
            return Result(0, out, "")
        return accept.default_runner(argv, cwd=cwd, env=env, timeout=30.0)


class ReadBeforeSubmitTests(unittest.TestCase):
    def setUp(self):
        self.fx = cc.ClaudeCloudAdapterTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.addCleanup(self.fx.tearDown)
        self.fx.git(self.fx.repo_dir, "push", "-q", str(self.fx.bare_remote), "HEAD:refs/heads/workro/prior")
        self.count = 0

    def dispatch(self, kind, git, **record):
        """Dispatch one writer, rework or review; return (result, number of sends)."""
        self.count += 1
        name, sent, timeout_s = f"{kind}-{self.count}", [], record.pop("timeout_s", None)
        ledger = Ledger(str(self.fx.root / f"state-{name}"))
        if kind == "rework":
            record.update(attempt_id=2, fence=2)
            ledger.append_many([
                {"type": "receipt", "node": name, "attempt": 1, "fence": 1, "status": "completed", "commit": self.fx.base_sha, "branch": "workro/prior"},
                {"type": "reject", "node": name, "attempt": 1, "fence": 1, "reason": "review_rework", "commit": self.fx.base_sha}])
        before = ledger.read_events()
        common = dict(placement="claude_cloud", ledger=ledger, node={"base": "main"}, config_dir=self.fx.config_dir, now=1700000000.0,
                      runner=self.fx._spec_capturing_runner(sent), git_runner=git, timeout_s=timeout_s, sleep_fn=git.sleep, monotonic_fn=git.mono)
        if kind == "review":
            rec = self.fx._record(node_id=name, task_id=name, node_type="review", owned_files=(), **record)
            result = cursor_cloud.execute_cursor_cloud_review(rec, receipt_sha=self.fx.base_sha, branch_to_review="workro/impl-a", **common)
        else:
            result = cursor_cloud.execute_cursor_cloud(self.fx._record(node_id=name, task_id=name, **record), **common)
        if result.status != "submitted":
            self.assertEqual(ledger.read_events(), before)
        return result, len(sent)

    def assert_refused(self, outcome, reason):
        result, sent = outcome
        self.assertEqual((result.status, result.submitted, result.reason, sent), ("rejected", False, reason, 0))

    def test_a_d_one_or_two_failed_reads_then_a_good_one_send_once(self):
        for kind in ("writer", "review", "rework"):
            clean = Git()
            self.assertEqual(self.dispatch(kind, clean)[1], 1)
            self.assertEqual((clean.reads, clean.sleeps), (["base", "rules", "own", "base"], []))
            for site, first in (("base", 1), ("rules", 1), ("own", 1), ("base", 2)):
                for fails, how in ((1, "exit"), (1, "timeout"), (2, "runner")):
                    with self.subTest(kind=kind, site=site, first=first, fails=fails):
                        git = Git(site, range(first, first + fails), how=how)
                        result, sent = self.dispatch(kind, git)
                        self.assertEqual((result.status, sent), ("submitted", 1), result)
                        self.assertEqual((git.sleeps, len(git.reads)), ([2.0, 5.0][:fails], 4 + fails))

    def test_b_three_failed_reads_refuse_with_the_reason_of_today(self):
        for kind in ("writer", "review", "rework"):
            unread = MOVED if kind == "rework" else UNREADABLE
            for site, first, reason in (("base", 1, unread), ("rules", 1, unread), ("own", 1, NO_LS), ("base", 2, MISMATCH)):
                with self.subTest(kind=kind, site=site, first=first):
                    git = Git(site, range(first, 99))
                    self.assert_refused(self.dispatch(kind, git), reason)
                    self.assertEqual((git.sleeps, len(git.timeouts)), ([2.0, 5.0], 3))

    def test_c_wrong_answers_stop_at_once(self):
        ref = lambda sha: lambda argv, n: f"{sha}\t{argv[-1]}\n"
        two = lambda argv, n: ref(OTHER)(argv, n) * 2
        moved_later = lambda argv, n: ref(OTHER)(argv, n) if n == 2 else None
        other_commit = lambda argv, n: f"{OTHER}\n"
        for kind, site, answer, reason, reads in (
            ("writer", "base", moved_later, MISMATCH, 4), ("review", "base", moved_later, MISMATCH, 4), ("rework", "base", moved_later, MISMATCH, 4),
            ("writer", "commit", other_commit, MISMATCH, 2), ("rework", "commit", other_commit, MOVED, 2),
            ("writer", "base", two, UNREADABLE, 1), ("rework", "base", two, MOVED, 1), ("writer", "own", two, "cursor_precheck_invalid_ref", 3),
            ("writer", "base", lambda argv, n: "", UNREADABLE, 1), ("rework", "base", lambda argv, n: "", MOVED, 1),
            ("review", "own", ref(OTHER), "cursor_review_branch_exists", 3),
        ):
            with self.subTest(kind=kind, site=site, reason=reason):
                git = Git(site, answer=answer)
                self.assert_refused(self.dispatch(kind, git), reason)
                self.assertEqual((git.sleeps, len(git.reads)), ([], reads))
        for kind in ("writer", "review", "rework"):
            with self.subTest(kind=kind, wrong="rules"):
                git = Git()
                self.assert_refused(self.dispatch(kind, git, rules_digest="0" * 64), MISMATCH)
                self.assertEqual((git.sleeps, len(git.reads)), ([], 2))
            for name, value, reason in (("_remote_git_opts", ((), {}, "invalid_push_credential"), "invalid_push_credential"),
                                        ("_unsafe_tmpdir", True, "tmpdir_inside_repo")):
                with self.subTest(kind=kind, wrong=reason), patch.object(cursor_cloud, name, return_value=value):
                    git = Git()
                    self.assert_refused(self.dispatch(kind, git), reason)
                    self.assertEqual((git.sleeps, git.reads), ([], []))

    def test_c_a_base_that_moves_between_two_tries_of_the_fetch_is_refused(self):
        git = Git("rules", (1,))
        tree = self.fx.git(self.fx.bare_remote, "rev-parse", "main^{tree}").strip()
        new = self.fx.git(self.fx.repo_dir, "commit-tree", tree, "-p", self.fx.base_sha, "-m", "moved").strip()
        self.fx.git(self.fx.repo_dir, "push", "-q", str(self.fx.bare_remote), f"{new}:refs/heads/spare")
        pause = git.sleep
        git.sleep = lambda s: (pause(s), self.fx.git(self.fx.bare_remote, "update-ref", "refs/heads/main", new))
        self.assert_refused(self.dispatch("writer", git), MISMATCH)
        self.assertEqual((git.sleeps, git.reads), ([2.0], ["base", "rules", "rules"]))

    def test_e_no_pause_and_no_try_beyond_the_time_limit(self):
        for site, reason in (("base", UNREADABLE), ("rules", UNREADABLE), ("own", NO_LS)):
            for cost, sleeps, timeouts in ((8.0, [], [10.0]), (4.0, [2.0], [10.0, 4.0]), (1.0, [2.0, 5.0], [10.0, 7.0, 1.0])):
                with self.subTest(site=site, cost=cost):
                    git = Git(site, range(1, 99), cost=cost)
                    self.assert_refused(self.dispatch("writer", git, timeout_s=10.0), reason)
                    self.assertEqual((git.sleeps, git.timeouts), (sleeps, timeouts))
                    self.assertLessEqual(git.now, 60.0)

    def test_failed_init_refuses_without_a_fetch_or_pause(self):
        for kind, reason in (("writer", UNREADABLE), ("review", UNREADABLE), ("rework", MOVED)):
            with self.subTest(kind=kind):
                git = Git("init", (1,))
                self.assert_refused(self.dispatch(kind, git), reason)
                self.assertEqual([command for command, _ in git.calls], ["base", "init"])
                self.assertEqual(git.sleeps, [])

    def test_slow_succeeding_reads_keep_per_command_limit_and_submit(self):
        durations = {("base", 1): 3.0, ("rules", 1): 3.0, ("own", 1): 3.0, ("base", 2): 3.0}
        for kind in ("writer", "review", "rework"):
            with self.subTest(kind=kind):
                git = Git(durations=durations)
                result, sent = self.dispatch(kind, git, timeout_s=10.0)
                self.assertEqual((result.status, sent, git.sleeps), ("submitted", 1, []), result)
                self.assertEqual([t for _, t in git.calls], [10.0] * len(git.calls))
        git = Git(durations={("init", 1): 1.0})
        result, sent = self.dispatch("writer", git, timeout_s=1.0)
        self.assertEqual((result.status, sent, git.sleeps), ("submitted", 1, []), result)

    def test_later_read_retry_respects_shared_dispatch_deadline(self):
        durations = {("base", 1): 2.0, ("base", 2): 1.0}
        for kind, reason in (("writer", UNREADABLE), ("review", UNREADABLE), ("rework", MOVED)):
            with self.subTest(kind=kind):
                git = Git(fail={("base", 1), ("rules", 1)}, durations=durations)
                self.assert_refused(self.dispatch(kind, git, timeout_s=6.0), reason)
                self.assertEqual(git.calls, [("base", 6.0), ("base", 2.0), ("init", 6.0), ("rules", 6.0)])
                self.assertEqual(git.sleeps, [2.0])

    def test_fetch_retry_uses_time_left_after_init_and_pause(self):
        for kind, reason in (("writer", UNREADABLE), ("review", UNREADABLE), ("rework", MOVED)):
            with self.subTest(kind=kind):
                git = Git("rules", (1, 2), durations={("init", 1): 1.5})
                self.assert_refused(self.dispatch(kind, git, timeout_s=4.0), reason)
                self.assertEqual(git.calls, [("base", 4.0), ("init", 4.0), ("rules", 4.0), ("init", 0.5), ("rules", 0.5)])
                self.assertEqual(git.sleeps, [2.0])

    def test_failed_fetch_leaving_shallow_lock_retries_in_fresh_scratch_repo(self):
        for kind in ("writer", "review", "rework"):
            with self.subTest(kind=kind):
                git, seen_bares, cleaned_before_retry = Git(), [], []

                def runner(argv, cwd=None, env=None, timeout=None):
                    if site_of(argv) == "rules":
                        bare = Path(argv[argv.index("-C") + 1])
                        seen_bares.append(bare)
                        if len(seen_bares) == 1:
                            (bare / "shallow.lock").write_text("", encoding="utf-8")
                            raise subprocess.TimeoutExpired(argv, timeout)
                        cleaned_before_retry.append(not seen_bares[0].exists())
                    return git(argv, cwd=cwd, env=env, timeout=timeout)

                runner.mono, runner.sleep = git.mono, git.sleep
                result, sent = self.dispatch(kind, runner)
                self.assertEqual((result.status, sent, git.sleeps), ("submitted", 1, [2.0]), result)
                self.assertEqual(len(seen_bares), 2)
                self.assertNotEqual(seen_bares[0], seen_bares[1])
                self.assertEqual(cleaned_before_retry, [True])
                self.assertFalse(seen_bares[0].exists())
                self.assertFalse(seen_bares[1].exists())

    def test_f_reads_of_the_collection_and_of_other_callers_are_as_today(self):
        for site, reason, reads, pauses in (("own", "ls_remote_failed", 5, 4), ("rules", "cursor_fetch_failed", 3, [1.0, 2.0, 5.0])):
            with self.subTest(site=site):
                name, sent = f"collect-{site}", []
                ledger = Ledger(str(self.fx.root / f"state-{name}"))
                ex = cursor_cloud.execute_cursor_cloud(self.fx._record(node_id=name, task_id=name), placement="claude_cloud", ledger=ledger,
                                                       config_dir=self.fx.config_dir, now=1700000000.0, runner=self.fx._spec_capturing_runner(sent))
                fake = self.fx._session_git(branch=sent[0]["branch_out"], trailer=sent[0]["attempt_uuid"], current={"sha": "1" * 40})
                git, failed = Git(), []

                def runner(argv, **kwargs):
                    # The first fetch only looks for the trailer; the one that checks the delivery has no --depth.
                    if site_of(argv) == site and "--depth=1" not in argv and not argv[-1].endswith("claude/*"):
                        failed.append(argv)
                        return Result(128, "", "synthetic failure")
                    return fake(argv, **kwargs)

                result = cursor_cloud.collect_cursor_cloud(ex, ledger=ledger, placement="claude_cloud", config_dir=self.fx.config_dir, timeout_s=60.0,
                                                           poll_s=1.0, git_runner=runner, now=1700000010.0, sleep_fn=git.sleep, monotonic_fn=git.mono)
                expected_sleeps = [1.0] * pauses if isinstance(pauses, int) else pauses
                self.assertEqual((result.reason, len(failed), git.sleeps), (reason, reads, expected_sleeps))
        git = Git("rules", range(1, 99))
        with patch.object(cursor_cloud, "time", wraps=cursor_cloud.time) as clock:
            clock.sleep.side_effect = AssertionError("paused")
            out = cursor_cloud._verify_remote_rules_digest("git", str(self.fx.bare_remote), "main", None, str(self.fx.root / "scratch"), (), git, 5.0)
        clock.sleep.assert_not_called()
        self.assertEqual((out, git.reads), ((None, None, UNREADABLE), ["base", "rules"]))


if __name__ == "__main__":
    unittest.main()
