"""A git call of the acceptance without an answer is repeated and never recorded as a reject."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_accept_remote_guard as remote_guard
from tests import test_workro_run as driver_fixtures
from tests.test_review_cloud_branch import _CloudReviewHarness, _run_git
from workro import accept, accept_core, exec_local
from workro.ledger import Ledger

REPO = "owner/demo-repo"
VERIFY_OK = [[sys.executable, "-c", "print('ok')"]]
WAYS = ("code", "start", "timeout", "signal")


class FlakyGit:
    """Real git, except that calls ``skip + 1 .. skip + times`` of one subcommand fail in the given way."""

    def __init__(self, verb="", times=0, *, way="code", skip=0, on_fail=None):
        self.verb, self.times, self.way, self.skip, self.on_fail = verb, times, way, skip, on_fail
        self.verbs = []

    def __call__(self, argv, *, cwd=None, env=None, timeout=None):
        verb = accept_core._split_git_argv(argv)[1] if argv[0] == "git" else "verify"
        self.verbs.append(verb)
        if verb == self.verb and self.skip < self.verbs.count(verb) <= self.skip + self.times:
            if self.on_fail:
                self.on_fail(argv, timeout)
            if self.way == "start":
                raise OSError("synthetic")
            if self.way == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            return (-9, "", "") if self.way == "signal" else (128, "", "fatal: No space left on device")
        done = accept_core.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
        return done.returncode, done.stdout, done.stderr

    def count(self, verb):
        return self.verbs.count(verb)


class _Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-git-fails-")))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.now, self.pauses = 0.0, []
        for name, fake in (("_git_clock", lambda: self.now), ("_git_sleep", self._pause)):
            patcher = mock.patch.object(accept_core, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds

    def _rows(self, kind=None):
        return [e for e in self.ledger.read_events() if e["type"] in ((kind,) if kind else ("accept", "reject"))]

    def _assert_no_answer(self, result, kind, rows_before):
        self.assertEqual((getattr(result, "ok", None) or getattr(result, "accepted", False), result.reason),
                         (False, f"git_no_answer_{kind}"))
        self.assertEqual(self.ledger.read_events(), rows_before)


class LocalAcceptTests(_Case):
    def setUp(self):
        super().setUp()
        self.home, self.main, self.wt = self.root / "home", self.root / "main", self.root / "wt"
        self.home.mkdir()
        self.main.mkdir()
        self._git(self.main, "init", "-q")
        (self.main / "app.txt").write_text("base\n")
        self._git(self.main, "add", ".")
        self._git(self.main, "commit", "-q", "-m", "base")
        self.base = self._git(self.main, "rev-parse", "HEAD")
        self._git(self.main, "worktree", "add", "-q", "-b", "writer", str(self.wt))
        (self.wt / "app.txt").write_text("changed\n")
        self._git(self.wt, "commit", "-q", "-am", "tip")
        self.tip = self._git(self.wt, "rev-parse", "HEAD")
        self.diff = accept.compute_diff_sha256(self.main, self.base, self.tip)[0]
        self.states = 0
        self._fresh()

    def _git(self, cwd, *args):
        return _run_git(cwd, self.home, *args)

    def _fresh(self):
        self.states += 1
        self.pauses.clear()
        self.ledger = Ledger(str(self.root / f"state-{self.states}"))

    def _accept(self, role, git=None, **changes):
        args = dict(ledger=self.ledger, worker_path=self.wt, main_repo_path=self.main, expected_worktree_path=self.wt,
                    repo=REPO, base_sha=self.base, expected_tip=self.tip, node=role, runner=git or FlakyGit(), now=10.0)
        if role == "review":
            verdict = Path(self.ledger.state_dir) / "reports" / "review" / "attempt-1.json"
            verdict.parent.mkdir(parents=True, exist_ok=True)
            verdict.write_text(json.dumps({"repo": REPO, "base": self.base, "tip": self.tip, "verdict": "approve",
                                           "diff_sha256": changes.pop("diff", self.diff)}))
            args.update(owned_files=[], readonly=True, verdict_file=str(verdict),
                        audit_capture={"session": "s-1", "requested_model": "gpt-5.4", "served_model": "gpt-5.4"})
        else:
            args.update(owned_files=["app.txt"], review_nodes=["review"], attempt=1, fence=1,
                        repo_policy={"repo": REPO, "verify_commands": changes.pop("verify", VERIFY_OK)},
                        writer_actual={"family": "anthropic", "served_model": "claude-opus-5-5"})
        return accept.accept_worker_result(**{**args, **changes})

    def _before(self, role):
        self._fresh()
        if role == "writer":
            self.assertTrue(self._accept("review").ok)

    def test_one_failed_fetch_is_repeated(self):
        for role in ("review", "writer"):
            for way in WAYS:
                with self.subTest(role=role, way=way):
                    self._before(role)
                    result = self._accept(role, FlakyGit("fetch", 1, way=way))
                    self.assertTrue(result.ok, result)
                    self.assertEqual(self.pauses, [2.0])
                    self.assertEqual([r["node"] for r in self._rows("accept")].count(role), 1)
                    self.assertEqual(self._rows("reject"), [])

    def test_failed_fetch_removes_its_stale_ref_lock_before_retry(self):
        def leave_ref_lock(argv, _timeout):
            clean_repo = Path(accept_core._split_git_argv(argv)[0][2])
            lock = clean_repo / "refs" / "heads" / "src" / "heads" / "writer.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.touch()

        for role in ("review", "writer"):
            with self.subTest(role=role):
                self._before(role)
                result = self._accept(role, FlakyGit("fetch", 1, on_fail=leave_ref_lock))
                self.assertTrue(result.ok, result)
                self.assertEqual((self.pauses, self._rows("reject")), ([2.0], []))

    def test_every_other_git_call_is_repeated_too(self):
        def half_done(argv, _timeout):
            prefix, verb, args = accept_core._split_git_argv(argv)
            if verb == "clone":
                Path(args[-1], "left").mkdir(parents=True)
            elif verb == "checkout":
                root = Path(prefix[2])
                (root / "app.txt").write_text("half")
                (root / ".git" / "index.lock").touch()

        for verb in ("init", "rev-parse", "for-each-ref", "merge-base", "diff", "ls-tree", "clone", "checkout"):
            with self.subTest(verb=verb):
                self._fresh()
                self.assertTrue(self._accept("review", FlakyGit(verb, 1, on_fail=half_done)).ok)
                self.assertEqual((self.pauses, self._rows("reject")), ([2.0], []))

    def test_three_failures_record_nothing_and_the_next_acceptance_is_good(self):
        for role in ("review", "writer"):
            for verb in ("fetch", "diff", "clone"):
                with self.subTest(role=role, verb=verb):
                    self._before(role)
                    before, git = self.ledger.read_events(), FlakyGit(verb, 3)
                    self._assert_no_answer(self._accept(role, git), verb, before)
                    self.assertEqual((git.count(verb), self.pauses), (3, [2.0, 2.0]))
                    self.assertTrue(self._accept(role).ok)
                    self.assertEqual(self._rows("reject"), [])
        self.assertEqual([p.name for p in Path(tempfile.gettempdir()).glob("workro-verify-*") if self._is_ours(p)], [])

    def _is_ours(self, path):
        config = path / "checkout" / ".git" / "config"
        return config.is_file() and str(self.root) in config.read_text()

    def test_half_initialized_clean_repo_does_not_stop_the_next_acceptance(self):
        def half_done(argv, _timeout):
            Path(argv[-1], "HEAD").write_text("ref: refs/heads/main\n")

        self._assert_no_answer(self._accept("review", FlakyGit("init", 3, on_fail=half_done)), "init", [])
        self.assertTrue(self._accept("review").ok)

    def test_tries_share_the_time_limit_of_the_call(self):
        def run_out(_argv, timeout):
            self.now += timeout

        git = FlakyGit("fetch", 3, way="timeout", on_fail=run_out)
        self._assert_no_answer(self._accept("review", git), "fetch", [])
        self.assertEqual((git.count("fetch"), self.pauses, self.now), (1, [], accept.DEFAULT_CMD_TIMEOUT_S))

    def test_pause_after_a_failed_fetch_leaves_the_clean_repo_unlocked(self):
        def pause(_seconds):
            import fcntl
            lock, = (Path(self.ledger.state_dir) / "clean-repos").glob("*.lock")
            with lock.open("a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with mock.patch.object(accept_core, "_git_sleep", pause):
            self.assertTrue(self._accept("review", FlakyGit("fetch", 1)).ok)

    def test_failed_last_check_has_one_try_and_no_row(self):
        for role in ("review", "writer"):
            for verb, skip in (("fetch", 1), ("rev-parse", 2), ("for-each-ref", 1)):
                with self.subTest(role=role, verb=verb):
                    self._before(role)
                    before, git = self.ledger.read_events(), FlakyGit(verb, 1, skip=skip)
                    self._assert_no_answer(self._accept(role, git), verb.replace("-", "_"), before)
                    self.assertEqual((git.count(verb), self.pauses), (skip + 1, []))
                    self.assertTrue(self._accept(role).ok)

    def test_clear_answers_are_rejects_after_one_try(self):
        self._git(self.main, "checkout", "-q", "--orphan", "other")
        self._git(self.main, "commit", "-q", "-m", "unrelated")
        unrelated = self._git(self.main, "rev-parse", "HEAD")
        link = self.root / "link"
        link.symlink_to(self.wt)
        for name, role, changes, reason, fetches in (
            ("missing tip", "review", {"expected_tip": "f" * 40}, "shared_git_dir", 1),
            ("missing tip", "writer", {"expected_tip": "f" * 40}, "shared_git_dir", 1),
            ("unrelated base", "writer", {"base_sha": unrelated}, "base_not_ancestor", 1),
            ("missing base", "writer", {"base_sha": "e" * 40}, "base_not_ancestor", 1),
            ("other file", "writer", {"owned_files": ["other.txt"]}, "out_of_scope_change", 1),
            ("other diff", "review", {"diff": "d" * 64}, "diff_hash_mismatch", 1),
            ("link", "writer", {"worker_path": link}, "shared_git_dir", 0),
            ("wrong layout", "writer", {"expected_worktree_path": self.main}, "shared_git_dir", 0),
        ):
            with self.subTest(case=name, role=role):
                self._before(role)
                git = FlakyGit()
                result = self._accept(role, git, **changes)
                self.assertEqual((result.ok, result.reason, result.event_type), (False, reason, "reject"))
                self.assertEqual([r["reason"] for r in self._rows("reject")], [reason])
                self.assertEqual((self.pauses, git.count("fetch")), ([], fetches))

    def test_failed_verify_command_is_named_in_the_reject_row(self):
        failing = f"{sys.executable} -c 'print(\"output-text\"[::-1]) or exit(3)'"
        self._before("writer")
        git = FlakyGit()
        self.assertFalse(self._accept("writer", git, verify=["true", failing]).ok)
        row, = self._rows("reject")
        self.assertEqual((row["command"], row["exit_code"]), (failing, 3))
        self.assertNotIn("timed_out", row)
        self.assertNotIn("txet-tuptuo", json.dumps(self.ledger.read_events()))
        self.assertEqual((self.pauses, git.count("verify")), ([], 2))

        self._before("writer")
        self.assertFalse(self._accept("writer", FlakyGit("verify", 1, way="timeout"), verify=["git-like-tool"]).ok)
        row, = self._rows("reject")
        self.assertEqual((row["command"], row["timed_out"], row["timeout_s"]), ("git-like-tool", True, 300.0))

    def test_failed_git_verify_command_stays_a_reject(self):
        self._before("writer")
        git = FlakyGit()
        self.assertFalse(self._accept("writer", git, verify=["git rev-parse --verify no-such-ref"]).ok)
        row, = self._rows("reject")
        self.assertEqual((row["command"], row["exit_code"], self.pauses), ("git rev-parse --verify no-such-ref", 128, []))

    def test_command_in_the_row_keeps_no_credential(self):
        self._before("writer")
        self.assertFalse(self._accept("writer", verify=[[sys.executable, "-c", "token='synthetic'; exit(1)"]]).ok)
        self.assertEqual(self._rows("reject")[0]["command"], f"{sys.executable} -c [REDACTED]")


class RemoteAcceptTests(_Case):
    def _fresh(self, *, reviewed=True, **repo):
        root = self.root / f"case-{len(list(self.root.iterdir()))}"
        root.mkdir()
        self.info = remote_guard._remote_repo(root, **repo)
        self.env = _CloudReviewHarness(root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"]).env
        self.decision = root / "decision.json"
        self.pauses.clear()
        self.ledger = Ledger(str(self.env.state_dir))
        self.ledger.append({"type": "submit", "node": "run-impl", "node_type": "implement", "attempt": 1, "fence": 1,
                            "status": "submitted", "state": "submitted", "sha": self.info["base"], "repo": REPO, "timestamp": 1.0})
        if reviewed:
            remote_guard._passing_review(self.ledger, "run-impl", self.info)

    def _accept(self, git=None, **changes):
        args = dict(state_dir=str(self.env.state_dir), config_dir=str(self.env.config_dir), repo_key=REPO,
                    branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"],
                    allowed_files=["app.txt"], verify_commands=VERIFY_OK, timeout_s=60.0, ledger=self.ledger,
                    node="run-impl", runner=git or FlakyGit(), now=2.0, decision_path=self.decision)
        result = exec_local.accept_remote_writer(**{**args, **changes})
        self.assertEqual(json.loads(self.decision.read_text())["reason"], result.reason)
        parent = exec_local._review_scratch_parent(str(self.env.state_dir))[1]
        self.assertEqual(os.listdir(parent) if os.path.isdir(parent) else [], [])
        return result

    def test_one_failure_is_repeated(self):
        cases = [("fetch", way, 0) for way in WAYS] + [("diff", way, 0) for way in WAYS] + [
            ("diff-tree", "code", 0), ("init", "code", 0), ("count-objects", "code", 0), ("rev-parse", "code", 0),
            ("rev-parse", "code", 1), ("ls-tree", "code", 0), ("checkout", "code", 0), ("merge-base", "code", 0)]
        for verb, way, skip in cases:
            with self.subTest(verb=verb, way=way, skip=skip):
                self._fresh()
                result = self._accept(FlakyGit(verb, 1, way=way, skip=skip))
                self.assertTrue(result.accepted, result.decision)
                self.assertEqual((self.pauses, [r["type"] for r in self._rows()]), ([2.0], ["accept"]))

    def test_failed_scratch_fetch_removes_its_stale_ref_lock_before_retry(self):
        self._fresh()

        def leave_ref_lock(argv, _timeout):
            scratch_repo = Path(accept_core._split_git_argv(argv)[0][2])
            lock = scratch_repo / ".git" / "refs" / "remotes" / "workro" / "target.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.touch()

        result = self._accept(FlakyGit("fetch", 1, on_fail=leave_ref_lock))
        self.assertTrue(result.accepted, result.decision)
        self.assertEqual((self.pauses, [r["type"] for r in self._rows()]), ([2.0], ["accept"]))

    def test_three_failures_record_nothing_and_the_next_acceptance_is_good(self):
        for verb in ("fetch", "diff", "merge-base"):
            with self.subTest(verb=verb):
                self._fresh()
                before, git = self.ledger.read_events(), FlakyGit(verb, 3)
                self._assert_no_answer(self._accept(git), verb.replace("-", "_"), before)
                self.assertEqual((git.count(verb), self.pauses), (3, [2.0, 2.0]))
                self.assertTrue(self._accept().accepted)
                self.assertEqual([r["type"] for r in self._rows()], ["accept"])

    def test_no_pause_past_the_time_limit(self):
        self._fresh()
        git = FlakyGit("fetch", 3, on_fail=lambda *_: setattr(self, "now", self.now + 58.5))
        self._assert_no_answer(self._accept(git), "fetch", self.ledger.read_events())
        self.assertEqual((git.count("fetch"), self.pauses), (1, []))

    def test_clear_answers_are_rejects_after_one_try(self):
        for name, repo, changes, reason in (
            ("other tip", {}, {"tip_sha": "f" * 40}, "tip_mismatch"),
            ("rebased", {"rebased": True}, {}, "base_not_ancestor"),
            ("other file", {}, {"allowed_files": ["other.txt"]}, "out_of_scope_file"),
        ):
            with self.subTest(case=name):
                self._fresh(**repo)
                git = FlakyGit()
                self.assertEqual(self._accept(git, **changes).reason, reason)
                self.assertEqual([r["reason"] for r in self._rows()], [f"remote_accept_{reason}"])
                self.assertEqual((git.count("fetch"), self.pauses), (1, []))

    def test_other_diff_hash_is_a_reject_after_one_try(self):
        self._fresh(reviewed=False)
        remote_guard._high_risk_evidence(self.ledger, "run-impl", self.info, [("claude-sonnet-4-6", "anthropic")],
                                         risk="normal", review_diff="f" * 64)
        self.assertEqual((self._accept().reason, self.pauses), ("diff_sha_mismatch", []))
        self.assertEqual([r["reason"] for r in self._rows()], ["remote_accept_diff_sha_mismatch"])

    def test_too_large_fetch_stays_a_reject(self):
        self._fresh()

        def too_large(argv, **kwargs):
            return (128, "", "error: File too large") if "fetch" in argv else FlakyGit()(argv, **kwargs)

        self.assertEqual((self._accept(too_large).reason, self.pauses), ("scratch_unavailable", []))
        self.assertEqual(len(self._rows("reject")), 1)

    def test_failed_verify_command_is_named_in_the_reject_row(self):
        failing = f"{sys.executable} -c 'print(\"output-text\"[::-1]) or exit(3)'"
        self._fresh()
        self.assertEqual(self._accept(verify_commands=["true", failing]).reason, "verify_failed")
        row, = self._rows()
        self.assertEqual((row["reason"], row["command"]), ("remote_accept_verify_failed", failing))
        self.assertFalse({"timed_out", "exit_code"} & set(row))
        self.assertNotIn("txet-tuptuo", json.dumps(self.ledger.read_events()))

        self._fresh()
        with mock.patch("workro.accept_remote.run_isolated_capped", return_value=(None, True, b"output")):
            self.assertEqual(self._accept(verify_commands=["slow-tool"]).reason, "verify_timeout")
        row, = self._rows()
        self.assertEqual((row["command"], row["timed_out"]), ("slow-tool", True))


# Stands in for bin/workro-run or bin/workro with no real pause; while the flag file is there, each fetch of the targeted stage fails.
_PATCHED = """#!{python}
import os, runpy, sys
sys.path.insert(0, {src!r})
from workro import accept_core, cli, early_ci, exec_local
accept_core._git_sleep = lambda _seconds: None
def failing(real):
    def run(argv, **kwargs):
        if "fetch" in argv and os.path.exists({flag!r}):
            with open({flag!r}, "a") as calls:
                calls.write("x")
            return (128, "", "fatal: synthetic")
        return real(argv, **kwargs)
    return run
if {stage!r} == "remote_verify_first":
    real_verify = early_ci.EarlyPullRequest.verify_before_review
    def verify_with_failing_fetch(self, *args, **kwargs):
        kwargs.setdefault("runner", failing(exec_local.default_runner))
        return real_verify(self, *args, **kwargs)
    early_ci.EarlyPullRequest.verify_before_review = verify_with_failing_fetch
    sys.argv[0] = {script!r}
    runpy.run_path({script!r}, run_name="__main__")
elif {stage!r} == "remote_accept":
    real_accept = exec_local.accept_remote_writer
    def accept_with_failing_fetch(*args, **kwargs):
        kwargs.setdefault("runner", failing(exec_local.default_runner))
        return real_accept(*args, **kwargs)
    exec_local.accept_remote_writer = accept_with_failing_fetch
    sys.argv[0] = {script!r}
    runpy.run_path({script!r}, run_name="__main__")
else:
    if "accept" in sys.argv:
        accept_core.default_runner = failing(accept_core.default_runner)
    raise SystemExit(cli.main(sys.argv[1:]))
"""


class ResumeTests(unittest.TestCase):
    """bin/workro-run after an acceptance without an answer: only the acceptance is done again."""

    def setUp(self):
        self.fixture = type("Fixture", (driver_fixtures._WorkroRunRealEndToEndBase, unittest.TestCase), {"runTest": lambda _: None})()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def _patch(self, script, *, stage):
        real, flag = script.with_name(script.name + "-real"), self.fixture.tmp / "no-fetch"
        script.rename(real)
        flag.touch()
        driver_fixtures._write_exec(script, _PATCHED.format(
            python=sys.executable, src=str(driver_fixtures.SRC_DIR), flag=str(flag), script=str(real), stage=stage))
        return flag

    def _check(self, flag, env, args, accepted):
        history = Ledger(str(self.fixture.state_dir))
        started = lambda: [e["node"] for e in history.read_events() if e["type"] in ("claim", "submit")]
        decided = lambda: [(e["type"], e["node"]) for e in history.read_events() if e["type"] in ("accept", "reject")]
        first = self.fixture._run_real_driver("t1", env, args)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("git_no_answer_fetch", first.stderr)
        self.assertEqual((flag.read_text(), decided()), ("xxx", []))
        before = started()
        self.assertEqual(set(before), {"t1-impl", "t1-rev"})
        flag.unlink()
        second = self.fixture._run_real_driver("t1", env, args)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((started(), decided()), (before, [("accept", node) for node in accepted]))

    def test_remote_writer(self):
        branch = "workro/t1-impl"
        tip, _ = self.fixture._setup_real_stack(branch=branch)
        flag = self._patch(self.fixture.driver, stage="remote_accept")
        env = driver_fixtures.fake_dispatch_env("term_00000000-0000-4000-8000-0000000000a1", FAKE_BRANCH=branch,
                                                FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip)
        self._check(flag, env, [], ["t1-impl", "t1-rev"])

    def test_remote_writer_verify_before_review(self):
        branch = "workro/t1-impl"
        tip, _ = self.fixture._setup_real_stack(branch=branch)
        flag = self._patch(self.fixture.driver, stage="remote_verify_first")
        env = driver_fixtures.fake_dispatch_env("term_00000000-0000-4000-8000-0000000000a1", FAKE_BRANCH=branch,
                                                FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip)
        history = Ledger(str(self.fixture.state_dir))
        started = lambda: [e["node"] for e in history.read_events() if e["type"] in ("claim", "submit")]
        decided = lambda: [(e["type"], e["node"]) for e in history.read_events() if e["type"] in ("accept", "reject")]

        first = self.fixture._run_real_driver("t1", env, [])
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("git_no_answer_fetch", first.stderr)
        self.assertEqual((flag.read_text(), decided()), ("xxx", []))
        before = started()
        self.assertEqual(set(before), {"t1-impl"})
        self.assertFalse(any(e.get("node_type") == "review" for e in history.read_events()))

        flag.unlink()
        second = self.fixture._run_real_driver("t1", env, [])
        self.assertEqual(second.returncode, 0, second.stderr)
        after = started()
        self.assertEqual(after.count("t1-impl"), before.count("t1-impl"))
        self.assertEqual(set(after), {"t1-impl", "t1-rev"})
        self.assertEqual(decided(), [("accept", "t1-impl"), ("accept", "t1-rev")])

    def test_local_writer(self):
        self.fixture._setup_real_stack(branch="workro/unused")
        lanes_path = self.fixture.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"].append(dict(lanes["lanes"][1], id="local_orca_worker", agent="codex", account_lane="codex", priority=0))
        lanes_path.write_text(json.dumps(lanes))
        orca = self.fixture.stub_bin / "orca"  # The driver fixture always allows note.txt first.
        orca.write_text(orca.read_text().replace("Allowed files: (file-", "Allowed files: note.txt, (file-"))
        flag = self._patch(self.fixture.tmp / "bin" / "workro", stage="local_accept")
        self._check(flag, {"FAKE_BATCH_MIXED": "1"}, ["--allowed-file", "file-0.txt", "--implement-placement", "local_orca_worker"],
                    ["t1-rev", "t1-impl"])


if __name__ == "__main__":
    unittest.main()
