"""Regression tests for adopting an operator's open PR."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._helpers_accept_exec import (
    BASE_SHA,
    OTHER_SHA,
    PUSH_URL,
    REPO_NAME,
    SAMPLE_DIFF_SHA256,
    TIP_SHA,
    _seed_writer_accept,
)
from tests.test_accept_remote_guard import _passing_review
from workro import accept
from workro.ledger import Ledger


BRANCH = "feature/sample"
BASE_BRANCH = "main"
NODE = "sample-node"
PR_NUMBER = 12
PR_URL_PREFIX = PUSH_URL.removesuffix(".git") + "/pull"


class TestExistingOpenPR(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.body_file = self.root / "body.md"
        self.body_file.write_text("Sample body\n", encoding="utf-8")

    def _open(self, remote, pages, *, remote_tip=TIP_SHA, lookup_rc=0):
        ledger = Ledger(tempfile.mkdtemp(dir=self.root))
        if remote:
            # Without a receipt model the review counts, but no audit of it is captured with git.
            _passing_review(ledger, NODE, {"base": BASE_SHA, "tip": TIP_SHA, "diff_sha": SAMPLE_DIFF_SHA256}, repo=REPO_NAME,
                            dispatch_overrides={"review-0": {"receipt": {"model": None}}})
            decision = accept._remote_decision(
                "ok", base_sha=BASE_SHA, tip_sha=TIP_SHA, diff_sha256=SAMPLE_DIFF_SHA256, changed_files=1,
            )
            self.assertIsNotNone(accept.record_remote_accept_decision(
                ledger, node=NODE, repo=REPO_NAME, attempt=1, fence=1, result=decision, timestamp=1.0,
            ))
        else:
            _seed_writer_accept(ledger, node=NODE, ts=1.0)

        calls = []

        def runner(argv, *, cwd, **kwargs):
            if argv[:3] == ["gh", "pr", "create"]:
                calls.append(("create", cwd))
                return 1, "", "synthetic creation failure"
            if argv[:2] == ["gh", "api"]:
                self.assertEqual(argv[2:], [
                    f"repos/{REPO_NAME}/pulls", "--method", "GET", "--paginate", "--slurp",
                    "--raw-field", "state=open", "--raw-field", f"head={REPO_NAME.split('/')[0]}:{BRANCH}",
                ])
                calls.append(("lookup", cwd))
                lookup_stdout = pages if isinstance(pages, str) else json.dumps(pages)
                return lookup_rc, lookup_stdout, ""
            if argv[0] == "git" and "ls-remote" in argv:
                calls.append(("ls-remote", cwd))
                tip = TIP_SHA if remote and len(calls) == 1 else remote_tip
                return 0, f"{tip}\trefs/heads/{BRANCH}\n", ""
            if argv[0] == "git" and "push" in argv:
                calls.append(("push", cwd))
                return 0, "", ""
            self.fail(f"Unexpected command: {argv!r}")

        options = dict(repo=REPO_NAME, branch=BRANCH, base_branch=BASE_BRANCH, tip_sha=TIP_SHA,
                       node=NODE, title="Sample PR", push_url=(self.root / "remote.git").as_uri(),
                       ledger=ledger, runner=runner, now=2.0)
        if remote:
            result = accept.open_remote_pr(base_sha=BASE_SHA, body_file=self.body_file, **options)
        else:
            result = accept.open_pr(self.root, body="Sample body", **options)
        initial_call = "ls-remote" if remote else "push"
        tail = ["ls-remote"] if result.ok or result.reason == "remote_branch_sha_mismatch" else []
        self.assertEqual([name for name, _ in calls], [initial_call, "create", "lookup", *tail])
        self.assertEqual(calls[1][1], calls[2][1])
        return result, ledger.read_events()[-1]

    def _pr(self, *, number=PR_NUMBER, state="open", head_oid=TIP_SHA, head_ref=BRANCH,
            base_ref=BASE_BRANCH, head_repo=REPO_NAME, base_repo=REPO_NAME):
        return {
            "number": number,
            "html_url": f"{PR_URL_PREFIX}/{number}",
            "state": state,
            "head": {"ref": head_ref, "sha": head_oid, "repo": {"full_name": head_repo}},
            "base": {"ref": base_ref, "repo": {"full_name": base_repo}},
        }

    def test_existing_open_pr_at_accepted_tip_succeeds(self):
        pr = self._pr()
        for remote in (False, True):
            with self.subTest(remote=remote):
                irrelevant = [self._pr(number=5, base_ref="release"), self._pr(number=6, state="closed")]
                result, event = self._open(remote, [irrelevant, [pr]])
                self.assertTrue(result.ok, result.reason)
                self.assertEqual((result.pr_number, result.pr_url), (PR_NUMBER, pr["html_url"]))
                self.assertEqual((event["type"], event["pr_number"], event["sha"]), ("pr_opened", PR_NUMBER, TIP_SHA))
                self.assertEqual(result.ledger_event, event)

    def test_existing_open_pr_with_another_tip_fails(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[self._pr(head_oid=OTHER_SHA)]])
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, "pr_head_sha_mismatch")
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_no_existing_open_pr_preserves_create_failure(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[]])
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, "gh_pr_create_failed")
                self.assertEqual(result.detail, "synthetic creation failure")
                self.assertEqual((event["type"], event["reason"], event["exit_code"]),
                                 ("pr_open_failed", result.reason, 1))

    def test_existing_open_pr_targeting_a_different_base_fails(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[self._pr(base_ref="release")]])
                self.assertEqual((result.ok, result.reason), (False, "pr_branch_mismatch"))
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_multiple_open_prs_are_ambiguous_even_if_only_one_tip_matches(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[self._pr()], [self._pr(number=13, head_oid=OTHER_SHA)]])
                self.assertEqual((result.ok, result.reason), (False, "pr_list_ambiguous"))
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_closed_merged_and_other_repository_prs_do_not_count(self):
        rows = [self._pr(state="closed"), self._pr(state="merged"), self._pr(head_repo="sample/fork"),
                self._pr(base_repo="sample/fork"), self._pr(head_ref="feature/other")]
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [rows])
                self.assertEqual((result.ok, result.reason), (False, "gh_pr_create_failed"))
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_lookup_failure_preserves_create_failure(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[self._pr()]], lookup_rc=1)
                self.assertEqual((result.ok, result.reason), (False, "gh_pr_create_failed"))
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_malformed_lookup_cannot_adopt_pr(self):
        duplicated = json.dumps([[self._pr()]]).replace('"state": "open"', '"state": "closed", "state": "open"')
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, duplicated)
                self.assertEqual((result.ok, result.reason), (False, "pr_list_malformed"))
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_adoption_still_checks_remote_tip_after_create(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [[self._pr()]], remote_tip=OTHER_SHA)
                self.assertEqual((result.ok, result.reason), (False, "remote_branch_sha_mismatch"))
                self.assertEqual((event["type"], event["reason"]), ("reject", result.reason))
