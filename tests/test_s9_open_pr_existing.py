"""Regression tests for adopting an operator's open PR."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._helpers_accept_exec import (
    BASE_SHA,
    OTHER_SHA,
    REPO_NAME,
    SAMPLE_DIFF_SHA256,
    TIP_SHA,
    _make_gh_pr_view_payload,
    _seed_writer_accept,
)
from workro import accept
from workro.ledger import Ledger


BRANCH = "feature/sample"
BASE_BRANCH = "main"
NODE = "sample-node"
PR_NUMBER = 12


class TestExistingOpenPR(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.body_file = self.root / "body.md"
        self.body_file.write_text("Sample body\n", encoding="utf-8")

    def _open(self, remote, prs):
        ledger = Ledger(str(self.root / ("remote-state" if remote else "local-state")))
        if remote:
            decision = accept._remote_decision(
                "ok", base_sha=BASE_SHA, tip_sha=TIP_SHA, diff_sha256=SAMPLE_DIFF_SHA256, changed_files=1,
            )
            self.assertIsNotNone(accept.record_remote_accept_decision(
                ledger, node=NODE, repo=REPO_NAME, attempt=1, fence=1, result=decision, timestamp=1.0,
            ))
        else:
            _seed_writer_accept(ledger, node=NODE, ts=1.0)

        def runner(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "create"]:
                return 1, "", "synthetic creation failure"
            if argv[:3] == ["gh", "pr", "list"]:
                return 0, json.dumps(prs), ""
            if argv[0] == "git" and "ls-remote" in argv:
                return 0, f"{TIP_SHA}\trefs/heads/{BRANCH}\n", ""
            if argv[0] == "git" and "push" in argv:
                return 0, "", ""
            self.fail(f"Unexpected command: {argv!r}")

        options = dict(repo=REPO_NAME, branch=BRANCH, base_branch=BASE_BRANCH, tip_sha=TIP_SHA,
                       node=NODE, title="Sample PR", push_url=(self.root / "remote.git").as_uri(),
                       ledger=ledger, runner=runner, now=2.0)
        if remote:
            result = accept.open_remote_pr(base_sha=BASE_SHA, body_file=self.body_file, **options)
        else:
            result = accept.open_pr(self.root, body="Sample body", **options)
        return result, ledger.read_events()[-1]

    def _pr(self, **overrides):
        return _make_gh_pr_view_payload(number=PR_NUMBER, head_ref=BRANCH, **overrides)

    def test_existing_open_pr_at_accepted_tip_succeeds(self):
        pr = self._pr()
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [pr])
                self.assertTrue(result.ok, result.reason)
                self.assertEqual((result.pr_number, result.pr_url), (PR_NUMBER, pr["url"]))
                self.assertEqual((event["type"], event["pr_number"], event["sha"]), ("pr_opened", PR_NUMBER, TIP_SHA))
                self.assertEqual(result.ledger_event, event)

    def test_existing_open_pr_with_another_tip_fails(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [self._pr(head_oid=OTHER_SHA)])
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, "pr_head_sha_mismatch")
                self.assertEqual((event["type"], event["reason"]), ("pr_open_failed", result.reason))

    def test_no_existing_open_pr_preserves_create_failure(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                result, event = self._open(remote, [])
                self.assertFalse(result.ok)
                self.assertEqual(result.reason, "gh_pr_create_failed")
                self.assertEqual(result.detail, "synthetic creation failure")
                self.assertEqual((event["type"], event["reason"], event["exit_code"]),
                                 ("pr_open_failed", result.reason, 1))
