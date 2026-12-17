"""Sprint-9 merge-queue batch: stacked tree, single suite run, ordered merges.

Synthetic data only: a local bare repository stands in for the remote, a fake
runner answers every ``gh`` call, and the suite entry is a fake runner handed
to the real ``remote_suite.run_remote_suite``. No network access.
"""
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from workro import automerge, ledger as workro_ledger, merge_batch

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO = "owner/repo"


def _git(*args, cwd=None, git_dir=None):
    cmd = ["git"] + (["--git-dir", str(git_dir)] if git_dir else []) + list(args)
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(cmd, cwd=cwd, env=env, check=True, text=True, capture_output=True).stdout.strip()


class Fixture:
    """A synthetic remote with stacked-compatible pull requests and a fake gh."""

    def __init__(self, case, files=None, parents=None):
        self.case = case
        self.tmp = tempfile.TemporaryDirectory()
        case.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        _git("init", "-q", "--bare", str(self.remote))
        _git("init", "-q", "-b", "main", str(self.work))
        _git("config", "user.name", "Test", cwd=self.work)
        _git("config", "user.email", "test@localhost", cwd=self.work)
        (self.work / "base.txt").write_text("base\n", encoding="utf-8")
        _git("add", ".", cwd=self.work)
        _git("commit", "-q", "-m", "base", cwd=self.work)
        self.base = _git("rev-parse", "HEAD", cwd=self.work)
        _git("push", "-q", str(self.remote), "main:refs/heads/main", cwd=self.work)
        self.prs = {}
        self.heads = {}
        for number, (name, content) in (files or {
            11: ("one.txt", "one\n"), 12: ("two.txt", "two\n"), 13: ("three.txt", "three\n"),
        }).items():
            start = self.heads[parents[number]] if parents and number in parents else self.base
            _git("checkout", "-q", "-B", f"pr{number}", start, cwd=self.work)
            (self.work / name).write_text(content, encoding="utf-8")
            _git("add", name, cwd=self.work)
            _git("commit", "-q", "-m", f"pr {number}", cwd=self.work)
            head = _git("rev-parse", "HEAD", cwd=self.work)
            _git("push", "-q", "-f", str(self.remote), f"{head}:refs/pull/{number}/head", cwd=self.work)
            self.heads[number] = head
            self.prs[number] = {
                "number": number, "state": "OPEN", "baseRefName": "main", "headRefOid": head,
                "reviewDecision": "APPROVED", "mergeable": "MERGEABLE",
                "statusCheckRollup": [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        self.commands = []
        self.merge_rc = {}
        self.after_merge = {}
        self.merge_commits = {}
        self.before_merge = {}
        self.on_view = []
        self.wrong_tree = set()
        self.suite_calls = []
        self.suite_members = []
        self.suite_result = "pass"
        self.git_rc = {}  # step -> occurrence index (0-based) to report exit 1 with real stdout
        self.git_seen = {}
        self.raise_on = {}  # (gh subcommand, number) -> exception raised by the runner
        self.ledger = workro_ledger.Ledger(str(self.root / "state"))
        self.cfg_dir = self.root / "config"
        self.cfg_dir.mkdir()
        script = self.root / "suite-entry"
        script.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        script.chmod(0o755)
        (self.cfg_dir / "local-exec.json").write_text(json.dumps({"remote_suite": {"script": str(script)}}), encoding="utf-8")

    # -- fake runners ---------------------------------------------------
    def runner(self, args, *, cwd, env, timeout, step):
        self.commands.append(list(args))
        if args[0] != "gh":
            res = automerge._run_cmd(args, cwd=cwd, env=env, timeout=timeout, step=step)
            seen = self.git_seen[step] = self.git_seen.get(step, -1) + 1
            if self.git_rc.get(step) == seen:
                return subprocess.CompletedProcess(args, 1, res.stdout, "synthetic failure")
            return res
        sub, number = args[1:3], int(args[3])
        if (args[2], number) in self.raise_on:
            raise self.raise_on[(args[2], number)]
        if sub == ["pr", "view"]:
            fields = args[args.index("--json") + 1]
            if fields == "mergeCommit":
                payload = {"mergeCommit": {"oid": self.merge_commits[number]}}
            else:
                for hook in self.on_view:
                    hook(number)
                payload = dict(self.prs[number])
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        if sub == ["pr", "merge"]:
            rc = self.merge_rc.get(number, 0)
            if rc:
                return subprocess.CompletedProcess(args, rc, "", "synthetic merge refusal")
            if number in self.before_merge:
                self.before_merge[number]()
            main = _git("rev-parse", "refs/heads/main", git_dir=self.remote)
            # Model a squash merge: three-way merge of the head onto current main,
            # committed with main as its only parent.
            tree = (f"{self.heads[number]}^{{tree}}" if number in self.wrong_tree
                    else _git("merge-tree", "--write-tree", main, self.heads[number], git_dir=self.remote).splitlines()[0])
            commit = _git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit-tree",
                          tree, "-p", main, "-m", f"squash {number}", git_dir=self.remote)
            _git("update-ref", "refs/heads/main", commit, git_dir=self.remote)
            self.merge_commits[number] = commit
            self.prs[number]["state"] = "MERGED"
            if number in self.after_merge:
                self.after_merge[number]()
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected gh call {args}")

    def suite_runner(self, argv, *, cwd=None, env=None, timeout=None):
        self.suite_calls.append(list(argv))
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "--tarball" in argv:
            with tarfile.open(argv[argv.index("--tarball") + 1]) as tar:
                self.suite_members.append({m.name: (tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()})
        if self.suite_result == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0 if self.suite_result == "pass" else 1, "synthetic suite\n", "")

    # -- helpers --------------------------------------------------------
    def run(self, numbers=(11, 12, 13), heads=None):
        heads = heads or self.heads
        return merge_batch.merge_batch(
            [{"number": n, "head": heads[n]} for n in numbers], repo=REPO, remote=str(self.remote),
            config_dir=self.cfg_dir, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            ledger=self.ledger, node="s9mq", runner=self.runner, suite_runner=self.suite_runner,
        )

    def gh_calls(self, *prefix):
        return [c for c in self.commands if c[0] == "gh" and c[1:1 + len(prefix)] == list(prefix)]

    def merged_numbers(self):
        return list(self.merge_commits)

    def attempted_merges(self):
        return [int(c[3]) for c in self.gh_calls("pr", "merge")]

    def git_calls(self, verb):
        return [c for c in self.commands if c[0] == "git" and verb in c]

    def suite_entry_calls(self):
        return [c for c in self.suite_calls if c[0] != "git"]

    def events(self):
        return self.ledger.read_events()

    def expected_tree(self, numbers):
        _git("checkout", "-q", "--detach", self.base, cwd=self.work)
        for n in numbers:
            _git("merge", "-q", "--squash", self.heads[n], cwd=self.work)
            _git("commit", "-q", "--allow-empty", "-m", f"squash {n}", cwd=self.work)
        return _git("rev-parse", "HEAD^{tree}", cwd=self.work)

    def main_tip(self):
        return _git("rev-parse", "refs/heads/main", git_dir=self.remote)

    def landed_tree(self):
        return _git("rev-parse", "refs/heads/main^{tree}", git_dir=self.remote)

    def advance_main(self, name="unrelated.txt"):
        blob = subprocess.run(["git", "--git-dir", str(self.remote), "hash-object", "-w", "--stdin"], input="unrelated\n",
                              text=True, capture_output=True, check=True).stdout.strip()
        main = self.main_tip()
        listing = _git("ls-tree", main, git_dir=self.remote) + f"\n100644 blob {blob}\t{name}\n"
        tree = subprocess.run(["git", "--git-dir", str(self.remote), "mktree"], input=listing,
                              text=True, capture_output=True, check=True).stdout.strip()
        commit = _git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit-tree", tree, "-p", main,
                      "-m", "unrelated", git_dir=self.remote)
        _git("update-ref", "refs/heads/main", commit, git_dir=self.remote)


class MergeBatchTests(unittest.TestCase):
    def assert_not_merged_after(self, fx, numbers):
        merged = fx.merged_numbers()
        for n in numbers:
            self.assertNotIn(n, merged)

    def test_1_happy_path_one_tree_one_suite_three_ordered_merges(self):
        fx = Fixture(self)
        report = fx.run()
        self.assertEqual(report["status"], "merged", report)
        self.assertEqual(report["merged"], [11, 12, 13])
        self.assertEqual(report["base_sha"], fx.base)
        # One ordered squash pass and one stacked merge pass, each from a checkout of base.
        self.assertEqual([c[-1] for c in fx.git_calls("checkout")], [fx.base, fx.base])
        merges = [c for c in fx.git_calls("merge") if "--squash" in c]
        self.assertEqual([c[-1] for c in merges], [fx.heads[11], fx.heads[12], fx.heads[13]])
        stacked = [c for c in fx.git_calls("merge") if "--no-ff" in c]
        self.assertEqual([c[-1] for c in stacked], [fx.heads[11], fx.heads[12], fx.heads[13]])
        merges += stacked
        self.assertEqual(report["tree_sha"], fx.expected_tree([11, 12, 13]))
        # The content landed by the ordered squash merges is exactly the tested tree.
        self.assertEqual(fx.landed_tree(), report["tree_sha"])
        # One remote suite run on that exact tree: the tarball holds every file of it,
        # and no step uses git archive.
        self.assertFalse([c for c in fx.commands + fx.suite_calls if "archive" in c])
        self.assertEqual(len(fx.suite_entry_calls()), 1)
        self.assertEqual(fx.suite_members, [{"base.txt": b"base\n", "one.txt": b"one\n", "two.txt": b"two\n", "three.txt": b"three\n"}])
        self.assertEqual(fx.suite_entry_calls()[0][-2:], ["--suite-cmd", "PYTHONPATH=src python3 -m unittest discover -s tests"])
        # Three merges in order, each squash with match-head-commit set to the approved head.
        merge_calls = fx.gh_calls("pr", "merge")
        self.assertEqual(merge_calls, [
            ["gh", "pr", "merge", str(n), "--repo", REPO, "--squash", "--match-head-commit", fx.heads[n]]
            for n in (11, 12, 13)
        ])
        # The stacked tree was built before the first merge.
        first_merge = fx.commands.index(merge_calls[0])
        self.assertTrue(all(fx.commands.index(c) < first_merge for c in merges))
        # Ledger records each decision.
        events = fx.events()
        self.assertEqual([(e["pr_number"], e["status"]) for e in events], [(11, "merged"), (12, "merged"), (13, "merged")])
        for e in events:
            self.assertEqual(e["type"], "merge")
            self.assertEqual(e["sha"], fx.heads[e["pr_number"]])
            self.assertEqual(e["commit"], fx.merge_commits[e["pr_number"]])
            self.assertEqual(e["node"], "s9mq")
            self.assertNotIn("reason", e)

    def test_1_dependent_stack_tested_tree_matches_landed_squashes(self):
        # PR 12 descends from PR 11 and only adds bar.txt: the stacked tree and the
        # ordered squash result agree, so the batch merges and lands the tested tree.
        fx = Fixture(self, files={11: ("base.txt", "one\n"), 12: ("bar.txt", "bar\n")}, parents={12: 11})
        report = fx.run(numbers=(11, 12))
        self.assertEqual(report["status"], "merged", report)
        self.assertEqual(len(fx.suite_entry_calls()), 1)
        self.assertEqual(fx.landed_tree(), report["tree_sha"])
        self.assertEqual(_git("show", f"{report['tree_sha']}:base.txt", git_dir=fx.remote), "one")
        self.assertEqual(_git("show", f"{report['tree_sha']}:bar.txt", git_dir=fx.remote), "bar")

    def _assert_no_merge_all_stopped(self, fx, report, step, pr_number, main="base"):
        self.assertEqual(report["status"], "stopped", report)
        self.assertEqual((report["step"], report["pr_number"]), (step, pr_number), report)
        self.assertEqual(fx.attempted_merges(), [])
        self.assertEqual(fx.merged_numbers(), [])
        self.assertEqual(report["merged"], [])
        if main == "base":
            self.assertEqual(fx.main_tip(), fx.base)
        statuses = {e["pr_number"]: e["status"] for e in fx.events()}
        self.assertEqual(set(statuses.values()), {"stopped"}, statuses)

    def test_finding_1_squash_result_must_equal_tested_stacked_tree(self):
        # PR 12 descends from PR 11 and reverts its base.txt change while adding bar.txt.
        # The stacked tree keeps base.txt as "base"; the ordered squashes would land "one".
        fx = Fixture(self, files={11: ("base.txt", "one\n"), 12: ("bar.txt", "bar\n")}, parents={12: 11})
        _git("checkout", "-q", "pr12", cwd=fx.work)
        (fx.work / "base.txt").write_text("base\n", encoding="utf-8")
        _git("commit", "-q", "-am", "revert", cwd=fx.work)
        fx.heads[12] = _git("rev-parse", "HEAD", cwd=fx.work)
        fx.prs[12]["headRefOid"] = fx.heads[12]
        _git("push", "-q", "-f", str(fx.remote), f"{fx.heads[12]}:refs/pull/12/head", cwd=fx.work)
        report = fx.run(numbers=(11, 12))
        self._assert_no_merge_all_stopped(fx, report, "squash_check", None)
        self.assertIn("ordered squash result differs", report["reason"])
        self.assertEqual(_git("show", f"{report['tree_sha']}:base.txt", git_dir=fx.remote), "base")
        self.assertNotEqual(report["tree_sha"], fx.expected_tree([11, 12]))
        self.assertEqual(fx.suite_calls, [])
        self.assertEqual(set(e["pr_number"] for e in fx.events()), {11, 12})

    def test_finding_2_base_must_be_unchanged_before_each_merge(self):
        with self.subTest("before the first merge: main must equal the tested base"):
            fx = Fixture(self)
            views = []
            fx.on_view.append(lambda n: (views.append(n), len(views) == 4 and fx.advance_main()))
            report = fx.run()
            self._assert_no_merge_all_stopped(fx, report, "base_check", 11, main=None)
            self.assertNotEqual(fx.main_tip(), fx.base)

        with self.subTest("before a later merge: main must equal the previous landed squash"):
            fx = Fixture(self)
            views = []
            # Views: 3 eligibility, pre-merge #11, pre-merge #12 -> advance main there.
            fx.on_view.append(lambda n: (views.append(n), len(views) == 5 and fx.advance_main()))
            report = fx.run()
            self.assertEqual(report["status"], "stopped", report)
            self.assertEqual((report["step"], report["pr_number"]), ("base_check", 12))
            self.assertEqual(fx.attempted_merges(), [11])
            self.assertEqual(report["merged"], [11])
            statuses = {e["pr_number"]: e["status"] for e in fx.events()}
            self.assertEqual(statuses, {11: "merged", 12: "stopped", 13: "stopped"})

    def test_finding_3_landed_parent_and_tree_checked_after_each_merge(self):
        with self.subTest("landed tree differs from the precomputed prefix tree"):
            fx = Fixture(self)
            # #12 lands its own head tree (without #11's one.txt) on the right parent.
            fx.wrong_tree.add(12)
            report = fx.run()
            self.assertEqual(report["status"], "stopped", report)
            self.assertEqual((report["step"], report["pr_number"]), ("landed_check", 12))
            self.assertIn("landed tree differs", report["reason"])
            self.assertEqual(_git("rev-parse", f"{fx.merge_commits[12]}^", git_dir=fx.remote), fx.merge_commits[11])
            self.assertEqual(fx.attempted_merges(), [11, 12])
            statuses = {e["pr_number"]: e["status"] for e in fx.events()}
            self.assertEqual(statuses, {11: "merged", 12: "merged", 13: "stopped"})

        with self.subTest("landed commit does not have the expected parent"):
            fx = Fixture(self)
            # A push lands between the base check and the merge call (the stated limit):
            # detected right after the merge and the batch stops.
            fx.before_merge[12] = fx.advance_main
            report = fx.run()
            self.assertEqual((report["step"], report["pr_number"]), ("landed_check", 12), report)
            self.assertIn("tested base", report["reason"])
            self.assertEqual(fx.attempted_merges(), [11, 12])
            landed = [e for e in fx.events() if e["pr_number"] == 12][0]
            self.assertTrue(landed["reason"].startswith("landed_unverified:"))
            self.assertEqual([e["status"] for e in fx.events() if e["pr_number"] == 13], ["stopped"])

    def test_finding_4_head_and_base_ref_checked_before_any_filtering(self):
        cases = [
            # Head moved on a PR that a later filter would otherwise have dropped.
            ("head differs on unapproved PR", lambda fx: fx.prs[12].update(headRefOid="d" * 40, reviewDecision="REVIEW_REQUIRED"), "head_check"),
            ("head differs on closed PR", lambda fx: fx.prs[12].update(headRefOid="d" * 40, state="CLOSED"), "head_check"),
            ("head differs on conflicting PR", lambda fx: fx.prs[12].update(headRefOid="d" * 40, mergeable="CONFLICTING"), "head_check"),
            # Base ref retargeted: never silently skipped while #11 and #13 merge.
            ("base ref differs", lambda fx: fx.prs[12].update(baseRefName="develop"), "base_ref_check"),
            ("base ref differs on closed PR", lambda fx: fx.prs[12].update(baseRefName="develop", state="CLOSED"), "base_ref_check"),
        ]
        for label, arrange, step in cases:
            with self.subTest(label):
                fx = Fixture(self)
                arrange(fx)
                report = fx.run()
                self._assert_no_merge_all_stopped(fx, report, step, 12)
                self.assertEqual(fx.git_calls("fetch"), [])
                self.assertEqual(fx.suite_calls, [])
                self.assertIsNone(report["tree_sha"])
                self.assertEqual(set(e["pr_number"] for e in fx.events()), {11, 12, 13})

    def test_finding_5_approval_rechecked_immediately_before_each_merge(self):
        for decision in ("CHANGES_REQUESTED", "REVIEW_REQUIRED", None):
            with self.subTest(f"first PR becomes {decision}"):
                fx = Fixture(self)
                views = []
                fx.on_view.append(lambda n: (views.append(n), len(views) == 4 and fx.prs[11].update(reviewDecision=decision)))
                report = fx.run()
                self._assert_no_merge_all_stopped(fx, report, "approval_check", 11)
                self.assertEqual(len(fx.suite_entry_calls()), 1)

            with self.subTest(f"later PR becomes {decision}"):
                fx = Fixture(self)
                fx.after_merge[11] = lambda: fx.prs[12].update(reviewDecision=decision)
                report = fx.run()
                self.assertEqual(report["status"], "stopped", report)
                self.assertEqual((report["step"], report["pr_number"]), ("approval_check", 12))
                self.assertIn("no longer approved", report["reason"])
                self.assertEqual(fx.attempted_merges(), [11])
                self.assertEqual(report["merged"], [11])
                statuses = {e["pr_number"]: e["status"] for e in fx.events()}
                self.assertEqual(statuses, {11: "merged", 12: "stopped", 13: "stopped"})

    def test_2_never_merges_pr_whose_head_differs_from_approved(self):
        with self.subTest("before building the tree"):
            fx = Fixture(self)
            fx.prs[12]["headRefOid"] = "f" * 40
            report = fx.run()
            self.assertEqual(report["status"], "stopped")
            self.assertEqual((report["step"], report["pr_number"]), ("head_check", 12))
            self.assertEqual(fx.merged_numbers(), [])
            self.assertEqual(fx.git_calls("fetch"), [])
            self.assertEqual(fx.suite_calls, [])
            self.assertIsNone(report["tree_sha"])
            statuses = {e["pr_number"]: e["status"] for e in fx.events()}
            self.assertEqual(statuses, {11: "stopped", 12: "stopped", 13: "stopped"})

        with self.subTest("approved head differs from the fetched head"):
            fx = Fixture(self)
            stale = {**fx.heads, 12: fx.heads[11]}
            fx.prs[12]["headRefOid"] = stale[12]
            report = fx.run(heads=stale)
            self.assertEqual((report["step"], report["pr_number"]), ("head_check", 12))
            self.assertEqual(fx.merged_numbers(), [])
            self.assertEqual(fx.suite_calls, [])

        with self.subTest("immediately before each merge"):
            fx = Fixture(self)
            fx.after_merge[11] = lambda: fx.prs[12].update(headRefOid="e" * 40)
            report = fx.run()
            self.assertEqual(report["status"], "stopped")
            self.assertEqual((report["step"], report["pr_number"]), ("head_check", 12))
            self.assertEqual(fx.merged_numbers(), [11])
            self.assert_not_merged_after(fx, (12, 13))
            self.assertEqual(len(fx.suite_entry_calls()), 1)
            statuses = {e["pr_number"]: e["status"] for e in fx.events()}
            self.assertEqual(statuses, {11: "merged", 12: "stopped", 13: "stopped"})
            pre_merge_views = [c for c in fx.gh_calls("pr", "view") if c[-1] != "mergeCommit"]
            # 3 eligibility views + one pre-merge view each for #11 and #12.
            self.assertEqual([int(c[3]) for c in pre_merge_views], [11, 12, 13, 11, 12])

    def test_3_never_uses_auto_merge(self):
        runs = []
        fx = Fixture(self); fx.run(); runs.append(fx)
        fx = Fixture(self); fx.merge_rc[12] = 1; fx.run(); runs.append(fx)
        fx = Fixture(self); fx.suite_result = "fail"; fx.run(); runs.append(fx)
        for fx in runs:
            for cmd in fx.commands + fx.suite_calls:
                joined = " ".join(cmd).lower()
                self.assertNotIn("--auto", cmd)
                self.assertFalse(any(a.startswith("--auto") for a in cmd), cmd)
                self.assertNotIn("enable-auto-merge", joined)
                self.assertNotIn("enablepullrequestautomerge", joined)
                self.assertNotIn("auto_merge", joined)
        self.assertTrue(runs[0].gh_calls("pr", "merge"))
        source = (REPO_ROOT / "src" / "workro" / "merge_batch.py").read_text(encoding="utf-8").lower()
        for needle in ('"--auto"', "enable-auto-merge", "enablepullrequestautomerge"):
            self.assertNotIn(needle, source)

    def test_4_stops_whole_batch_on_first_failure(self):
        conflict = {11: ("one.txt", "one\n"), 12: ("shared.txt", "left\n"), 13: ("shared.txt", "right\n")}
        cases = [
            ("stacking conflict", dict(files=conflict), lambda fx: None, "stack", 13, []),
            ("failed suite", {}, lambda fx: setattr(fx, "suite_result", "fail"), "suite", None, []),
            ("timed-out suite", {}, lambda fx: setattr(fx, "suite_result", "timeout"), "suite", None, []),
            ("failed check", {}, lambda fx: fx.prs[12].update(statusCheckRollup=[
                {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}]), "checks", 12, []),
            ("failed check before merge", {}, lambda fx: fx.after_merge.__setitem__(11, lambda: fx.prs[12].update(
                statusCheckRollup=[{"__typename": "StatusContext", "state": "FAILURE"}])), "checks", 12, [11]),
            ("failed merge", {}, lambda fx: fx.merge_rc.__setitem__(12, 1), "merge", 12, [11]),
            # Base advances during the first pre-merge view: caught before any merge.
            ("base moved before merge", {}, lambda fx: fx.on_view.append(
                lambda n, seen=[]: (seen.append(n), len(seen) == 4 and fx.advance_main())), "base_check", 11, []),
            # Base advances between the base check and the merge: the landed squash sits on an
            # untested base, so the batch stops after it instead of merging the rest.
            ("merge landed on untested base", {}, lambda fx: fx.before_merge.__setitem__(11, fx.advance_main),
             "landed_check", 11, [11]),
            ("landed tree differs from tested tree", {}, lambda fx: fx.wrong_tree.add(12), "landed_check", 12, [11, 12]),
        ]
        for label, kwargs, arrange, step, pr_number, merged in cases:
            with self.subTest(label):
                fx = Fixture(self, **kwargs)
                arrange(fx)
                report = fx.run()
                self.assertEqual(report["status"], "stopped", report)
                self.assertEqual(report["step"], step, report)
                self.assertEqual(report["pr_number"], pr_number)
                self.assertTrue(report["reason"])
                self.assertEqual(fx.merged_numbers(), merged)
                self.assertEqual(report["merged"], merged)
                self.assertEqual(fx.attempted_merges(), merged + ([pr_number] if step == "merge" else []))
                if step in ("stack", "checks") and not merged:
                    self.assertEqual(fx.suite_calls, [])
                statuses = {e["pr_number"]: e["status"] for e in fx.events()}
                self.assertEqual(statuses, {n: ("merged" if n in merged else "stopped") for n in (11, 12, 13)})
        fx = Fixture(self); fx.suite_result = "timeout"
        self.assertIn("timed out", fx.run()["reason"])
        fx = Fixture(self); fx.merge_rc[12] = 1
        self.assertIn("gh pr merge failed for #12", fx.run()["reason"])
        fx = Fixture(self, files=conflict)
        self.assertIn("stacking conflict at #13", fx.run()["reason"])
        fx = Fixture(self); fx.before_merge[11] = fx.advance_main
        report = fx.run()
        self.assertIn("ALERT", report["reason"])
        self.assertIn("tested base", report["reason"])
        self.assertNotEqual(fx.landed_tree(), report["tree_sha"])
        self.assertEqual(fx.attempted_merges(), [11])
        landed = [e for e in fx.events() if e["pr_number"] == 11][0]
        self.assertTrue(landed["reason"].startswith("landed_unverified:"))
        fx = Fixture(self); fx.wrong_tree.add(12)
        self.assertIn("landed tree differs", fx.run()["reason"])

    def test_5_fewer_than_two_eligible_does_nothing(self):
        with self.subTest("single pull request"):
            fx = Fixture(self)
            report = fx.run(numbers=(11,))
            self.assertEqual(report["status"], "noop")
            self.assertIn("fewer than two eligible", report["reason"])
            self.assertEqual(fx.commands, [])
            self.assertEqual(fx.suite_calls, [])
            self.assertEqual([(e["pr_number"], e["status"]) for e in fx.events()], [(11, "skipped")])

        with self.subTest("only one of three is eligible"):
            fx = Fixture(self)
            fx.prs[11]["reviewDecision"] = "REVIEW_REQUIRED"
            fx.prs[13]["state"] = "CLOSED"
            report = fx.run()
            self.assertEqual(report["status"], "noop")
            self.assertIn("fewer than two eligible", report["reason"])
            self.assertEqual(report["eligible"], [12])
            self.assertEqual([c for c in fx.commands if c[0] != "gh"], [])
            self.assertEqual(fx.merged_numbers(), [])
            self.assertIsNone(report["tree_sha"])
            self.assertEqual(fx.suite_calls, [])
            statuses = {e["pr_number"]: (e["status"], e["reason"]) for e in fx.events()}
            self.assertEqual(statuses, {
                11: ("not_eligible", "batch_not_eligible:not_approved"),
                12: ("skipped", "batch_noop:fewer_than_two_eligible"),
                13: ("not_eligible", "batch_not_eligible:not_open_against_base"),
            })

        with self.subTest("empty list"):
            fx = Fixture(self)
            report = fx.run(numbers=())
            self.assertEqual(report["status"], "noop")
            self.assertEqual(fx.commands, [])
            self.assertEqual(fx.suite_calls, [])

    def test_round4_1_verified_against_fetched_main_tip(self):
        fx = Fixture(self)
        # main advances (an unrelated file) after the last squash and before verification.
        fx.after_merge[13] = fx.advance_main
        report = fx.run()
        self.assertEqual(report["status"], "stopped", report)
        self.assertNotEqual(report["step"], "done")
        self.assertEqual((report["step"], report["pr_number"]), ("landed_check", 13), report)
        self.assertIn("ALERT", report["reason"])
        self.assertIn("fetched base tip is not the merge commit", report["reason"])
        self.assertEqual(fx.attempted_merges(), [11, 12, 13])
        landed = [e for e in fx.events() if e["pr_number"] == 13][0]
        self.assertTrue(landed["reason"].startswith("landed_unverified:"))
        self.assertEqual(landed["commit"], fx.merge_commits[13])
        # The fetched tip itself was read, not only the reported merge commit.
        self.assertTrue([c for c in fx.git_calls("rev-parse") if "refs/remotes/workro/landed^{commit}" in c])

    def test_round4_2_failed_check_or_unknown_mergeable_stops_before_any_merge(self):
        cases = [
            ("UNKNOWN with FAILURE StatusContext", dict(mergeable="UNKNOWN", statusCheckRollup=[{"__typename": "StatusContext", "state": "FAILURE"}]), "checks"),
            ("UNKNOWN with passing checks", dict(mergeable="UNKNOWN"), "mergeable_check"),
            ("CONFLICTING", dict(mergeable="CONFLICTING"), "mergeable_check"),
            ("ERROR StatusContext", dict(statusCheckRollup=[{"__typename": "StatusContext", "state": "ERROR"}]), "checks"),
            ("failing check on unapproved PR", dict(reviewDecision="REVIEW_REQUIRED", statusCheckRollup=[
                {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}]), "checks"),
        ]
        for label, update, step in cases:
            with self.subTest(label):
                fx = Fixture(self)
                fx.prs[12].update(update)
                report = fx.run()
                self._assert_no_merge_all_stopped(fx, report, step, 12)
                self.assertEqual(fx.git_calls("fetch"), [])
                self.assertEqual(fx.suite_calls, [])
                self.assertNotIn(11, fx.merged_numbers())
                self.assertNotIn(13, fx.merged_numbers())

    def test_round4_3_suite_input_holds_export_ignored_files(self):
        fx = Fixture(self, files={11: (".gitattributes", "two.txt export-ignore\n"), 12: ("two.txt", "two\n"),
                                  13: ("three.txt", "three\n")})
        report = fx.run()
        self.assertEqual(report["status"], "merged", report)
        # git archive of the same tree would drop two.txt: the case is meaningful.
        archived = subprocess.run(["git", "--git-dir", str(fx.remote), "archive", "--format=tar", report["tree_sha"]],
                                  capture_output=True, check=True).stdout
        with tarfile.open(fileobj=__import__("io").BytesIO(archived)) as tar:
            self.assertNotIn("two.txt", tar.getnames())
        self.assertEqual(len(fx.suite_members), 1)
        members = fx.suite_members[0]
        self.assertEqual(members.get("two.txt"), b"two\n")
        self.assertEqual(members.get(".gitattributes"), b"two.txt export-ignore\n")
        listed = _git("ls-tree", "-r", "--name-only", report["tree_sha"], git_dir=fx.remote).splitlines()
        self.assertEqual(sorted(members), sorted(listed))
        self.assertFalse([c for c in fx.commands + fx.suite_calls if "archive" in c])

    def test_round4_4_every_git_step_checks_exit_status(self):
        with self.subTest("landed tree read for #11 exits 1 with unchanged stdout"):
            fx = Fixture(self)
            fx.git_rc["git_landed_tree"] = 0
            report = fx.run()
            self.assertEqual(report["status"], "stopped", report)
            self.assertEqual((report["step"], report["pr_number"]), ("git_landed_tree", 11), report)
            self.assertIn("git_landed_tree", report["reason"])
            self.assertIn("ALERT", report["reason"])
            self.assertEqual(fx.attempted_merges(), [11])
            statuses = {e["pr_number"]: e["status"] for e in fx.events()}
            self.assertEqual(statuses, {11: "merged", 12: "stopped", 13: "stopped"})
        before_merge = [("git_fetch", None), ("git_rev_parse_base", None), ("git_rev_parse_head", 11),
                        ("git_checkout", None), ("git_commit", 11), ("git_rev_parse_step_tree", 11),
                        ("git_rev_parse_tree", None), ("suite_tree_list", None), ("suite_tree_blob", None),
                        ("base_check", 11)]
        for step, number in before_merge:
            with self.subTest(f"{step} exits 1 before any merge"):
                fx = Fixture(self)
                fx.git_rc[step] = 0
                report = fx.run()
                self.assertEqual(report["status"], "stopped", report)
                self.assertEqual((report["step"], report["pr_number"]), (step, number), report)
                self.assertIn(step, report["reason"])
                self.assertEqual(fx.attempted_merges(), [])
                if step.startswith("suite_tree"):
                    self.assertEqual(fx.suite_entry_calls(), [])
        for step in ("git_fetch_landed", "git_landed_tip", "git_landed_parents"):
            with self.subTest(f"{step} exits 1 after the first merge"):
                fx = Fixture(self)
                fx.git_rc[step] = 0
                report = fx.run()
                self.assertEqual((report["step"], report["pr_number"]), (step, 11), report)
                self.assertIn(step, report["reason"])
                self.assertEqual(fx.attempted_merges(), [11])

    def test_round4_5_exception_report_names_step_and_pr(self):
        fx = Fixture(self)
        fx.raise_on[("merge", 12)] = OSError("synthetic")
        report = fx.run()
        self.assertEqual(report["status"], "stopped", report)
        self.assertEqual((report["step"], report["pr_number"]), ("gh_pr_merge", 12), report)
        self.assertIn("gh_pr_merge", report["reason"])
        self.assertIn("#12", report["reason"])
        self.assertIn("OSError", report["reason"])
        self.assertEqual(report["merged"], [11])
        statuses = {e["pr_number"]: e["status"] for e in fx.events()}
        self.assertEqual(statuses, {11: "merged", 12: "stopped", 13: "stopped"})
        stopped = [e for e in fx.events() if e["pr_number"] == 12][0]
        self.assertIn("gh_pr_merge", stopped["reason"])

    def test_6_not_wired_into_any_default_path(self):
        targets = [p for p in (REPO_ROOT / "src" / "workro").rglob("*.py") if p.name != "merge_batch.py"]
        targets += [p for p in (REPO_ROOT / "bin").iterdir() if p.is_file()]
        self.assertTrue(any(p.name == "cli.py" for p in targets))
        for path in targets:
            text = path.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("merge_batch", text, str(path.relative_to(REPO_ROOT)))


if __name__ == "__main__":
    unittest.main()
