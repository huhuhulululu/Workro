"""Exercise the signature request CLI against synthetic commit statuses and PR comments."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tests.test_s2_signatures import HEAD_A, OLD_HEAD, REPO, _st, _write_600
from workro import ship, signature_request


ACTOR, SIGNER, OTHER = "operator", "signer", "outsider"
PROTECTED = "private-area/"
RISK_REASON = "The task was declared high risk."
PATH_REASON = "The change touches a protected path."


class SignatureRequestTests(unittest.TestCase):
    def setUp(self):
        signature_request._SEEN.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        self.policy = root / "state" / "deploy-main"
        _write_600(self.policy / "trusted-actors", ACTOR + "\n")
        _write_600(self.policy / "trusted-signers", f"{SIGNER}\n{ACTOR}\n")
        env = patch.dict(os.environ, {"WORKRO_DEPLOY_ROOT": str(root), "HOME": str(root),
                                      "WORKRO_SESSION_ID": "private-session-value"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.pr = {"number": 7, "state": "open", "merged": False, "head": {"sha": HEAD_A}, "changed_files": 0,
                   "base": {"ref": "main", "repo": {"full_name": REPO}}}
        self.pull_updates, self.files, self.statuses = [], [], []
        self.comments, self.requests, self.posts = [], [], []
        self.write_outcome = "confirmed"

    def fake_gh(self, argv, *, input, **kwargs):
        self.assertEqual(argv[:2], ["gh", "api"])
        self.assertEqual(argv[3:5], ["--hostname", kwargs["env"]["GH_HOST"]])
        url = urlsplit(argv[2])
        self.requests.append(url.path)
        prefix = f"repos/{REPO}/"
        endpoint = url.path.removeprefix(prefix)
        page = int(parse_qs(url.query).get("page", [1])[0])
        start = (page - 1) * 100
        rc = 0
        if input is not None or "--method" in argv:
            self.assertEqual(argv[5:], ["--method", "POST", "--input", "-"])
            self.assertEqual(url.path, prefix + "issues/7/comments", "unexpected write")
            self.assertEqual(self.requests[-2], prefix + "pulls/7", "recheck immediately before the write")
            payload = json.loads(input)
            self.assertEqual(set(payload), {"body"})
            self.posts.append(payload["body"])
            response = {**payload, "id": len(self.comments) + 1, "user": {"login": ACTOR}}
            if self.write_outcome != "failed":
                self.comments.append(response)
            rc = int(self.write_outcome != "confirmed")
        else:
            self.assertEqual(argv[5:], [])
            if url.path == "user":
                response = {"login": ACTOR, "type": "User"}
            else:
                self.assertTrue(url.path.startswith(prefix))
                if endpoint == "pulls/7":
                    if self.pull_updates:
                        self.pr.update(self.pull_updates.pop(0))
                    response = self.pr
                elif endpoint == "pulls/7/files":
                    response = self.files[start:start + 100]
                elif endpoint == f"commits/{self.pr['head']['sha']}/statuses":
                    response = self.statuses[start:start + 100] if isinstance(self.statuses, list) else self.statuses
                elif endpoint == "issues/7/comments":
                    self.assertEqual(parse_qs(url.query).get("per_page"), ["100"])
                    response = self.comments[start:start + 100]
                else:
                    self.fail(f"unexpected read {endpoint}")
        return subprocess.CompletedProcess(argv, rc, json.dumps(response).encode() if not rc else b"", b"")

    def invoke(self, state, *, risk="normal", head=HEAD_A, writes=0, unconfirmed=False):
        before = len(self.posts)
        stdout = StringIO()
        with patch.object(subprocess, "run", self.fake_gh), redirect_stdout(stdout), redirect_stderr(StringIO()):
            code = signature_request.main(["--repo", REPO, "--pr", "7", "--head", head, "--risk", risk])
        self.assertEqual(code, {"signed": 0, "awaiting_signature": 20}.get(state, 3))
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        expected = {"state": state}
        if unconfirmed:
            expected["request_unconfirmed"] = True
        self.assertEqual(json.loads(stdout.getvalue()), expected)
        self.assertEqual(len(self.posts) - before, writes)
        for body in self.posts[before:]:
            # Check every byte of each public notice, including writes whose reply was lost.
            intro = (f"<!-- workro-signature-request {head} -->\nPlease sign head {head}. "
                     "A signature is a commit status on that head. Required statuses are 88/review")
            self.assertIn(body, [intro + ".", intro + " and 88/blind. " + RISK_REASON,
                                 intro + " and 88/blind. " + PATH_REASON])

    def test_r1_normal_repeat(self):
        self.invoke("awaiting_signature", writes=1)
        self.assertNotIn("88/blind", self.posts[0])
        self.invoke("awaiting_signature")
        self.assertEqual(len(self.comments), 1)

    def test_r2_high_by_risk_or_path(self):
        _write_600(self.policy / "high-tier-paths", PROTECTED + "\n")
        for risk, files, reason in [("high", [], RISK_REASON), ("normal", [PROTECTED + "sample"], PATH_REASON)]:
            with self.subTest(risk=risk):
                self.files = [{"filename": name, "status": "modified"} for name in files]
                self.pr["changed_files"] = len(files)
                self.comments.clear()
                self.statuses = [_st("88/review", "success", SIGNER)]
                self.invoke("awaiting_signature", risk=risk, writes=1)
                self.assertIn("88/blind", self.posts[-1])
                self.assertIn(reason, self.posts[-1])
                self.statuses.append(_st("88/blind", "success", SIGNER))
                self.invoke("signed", risk=risk)

    def test_r3_latest_status_and_signer(self):
        for status, login, result in [("failure", SIGNER, "rejected"), ("error", SIGNER, "rejected"),
                                      ("success", OTHER, "invalid_signature"), ("success", ACTOR, "invalid_signature")]:
            with self.subTest(status=status, login=login):
                self.statuses = [_st("88/review", status, login), _st("88/review", "success", SIGNER)]
                self.invoke(result)
        self.statuses = [_st("88/review", "pending", SIGNER), _st("88/review", "failure", SIGNER)]
        self.invoke("awaiting_signature", writes=1)
        self.statuses[0] = _st("88/review", "success", SIGNER)
        self.invoke("signed")

    def test_r4_failure_in_either_context(self):
        for name in ("88/review", "88/blind"):
            with self.subTest(name=name):
                self.statuses = [_st(name, "failure", SIGNER)]
                self.invoke("rejected", risk="high")

    def test_r5_pr_changed_on_first_or_last_read(self):
        for changes, state in [({"head": {"sha": OLD_HEAD}}, "head_moved"), ({"state": "closed"}, "pr_not_open"),
                               ({"state": "closed", "merged": True}, "pr_not_open")]:
            for last in (False, True):
                with self.subTest(changes=changes, last=last):
                    self.pr.update(state="open", merged=False, head={"sha": HEAD_A})
                    self.pull_updates = [{}, changes] if last else [changes]
                    self.invoke(state)
                    self.assertEqual(self.pull_updates, [])

    def test_r6_paginated_marker_author_and_head(self):
        self.invoke("awaiting_signature", writes=1)
        own = self.comments.pop()
        own["body"] = own["body"].splitlines()[0]  # An edited notice retains its hidden marker.
        others = [{"body": "unmarked", "user": {"login": OTHER}} for _ in range(100)]
        others[0] = {"body": HEAD_A, "user": {"login": ACTOR}}
        self.comments = [*others, own]
        self.invoke("awaiting_signature")
        self.comments[-1] = dict(own, user={"login": OTHER})
        self.invoke("awaiting_signature", writes=1)
        old_comments = self.comments.copy()
        self.pr["head"] = {"sha": OLD_HEAD}
        self.invoke("awaiting_signature", head=OLD_HEAD, writes=1)
        self.assertEqual(self.comments[:-1], old_comments)
        self.invoke("awaiting_signature", head=OLD_HEAD)

    def test_r7_retry_after_unconfirmed_write(self):
        for outcome in ("failed", "lost"):
            with self.subTest(outcome=outcome):
                self.comments.clear()
                self.write_outcome = outcome
                self.invoke("awaiting_signature", writes=1, unconfirmed=True)
                self.write_outcome = "confirmed"
                self.invoke("awaiting_signature", writes=int(outcome == "failed"))
                self.assertEqual(len(self.comments), 1)

    def test_r9_verifier_errors_pass_through(self):
        _write_600(self.policy / "high-tier-paths", PROTECTED + "\n")
        _write_600(self.policy / "trusted-signers", "bad entry\n")
        self.invoke("trusted_signers_invalid")
        _write_600(self.policy / "trusted-signers", SIGNER + "\n")
        self.statuses = {}
        self.invoke("statuses_unverified")
        self.statuses = []
        self.pr["changed_files"] = 1
        self.invoke("changed_files_incomplete")

    def test_r10_public_notice_only(self):
        _write_600(self.policy / "high-tier-paths", PROTECTED + "\n")
        self.files = [{"filename": PROTECTED + "sample", "status": "added"}]
        self.pr["changed_files"] = 1
        self.invoke("awaiting_signature", writes=1)
        self.assertEqual(self.comments[0]["body"], self.posts[0])

    def ask(self, state, *, reads=None, risk="normal", head=HEAD_A, gh=None, **options):
        """Call the function directly. With reads, expect only that many status reads and nothing else."""
        self.requests.clear()
        with patch.object(subprocess, "run", gh or self.fake_gh):
            result = signature_request.request_signature(REPO, 7, head, risk, ship.Hosted(REPO), **options)
        self.assertEqual(result, state if isinstance(state, dict) else {"state": state})
        if reads is None:
            self.assertIn(f"repos/{REPO}/pulls/7", self.requests)
        else:
            self.assertEqual(self.requests, [f"repos/{REPO}/commits/{head}/statuses"] * reads)

    def test_unchanged_statuses_cost_one_read_until_a_change(self):
        self.statuses = [_st("88/review", "pending", SIGNER)]
        self.ask("awaiting_signature")
        self.ask("awaiting_signature", reads=1)
        self.ask("awaiting_signature", reads=1)
        self.assertEqual(len(self.posts), 1)
        self.ask("awaiting_signature", risk="high")  # Another risk is another question.
        self.statuses.insert(0, _st("88/review", "success", SIGNER))
        self.ask("signed")
        self.ask("signed")  # Only the full check answers signed.

    def test_rejection_is_reported_at_the_next_call(self):
        self.ask("awaiting_signature")
        self.statuses = [_st("88/review", "failure", SIGNER)]
        self.ask("rejected")
        self.assertEqual(signature_request._SEEN, {})

    def test_signature_during_a_call_is_seen_at_the_next(self):
        # Read 1 is the short read. Reads 2 and 3 belong to the full check.
        for after, risk, context, following in ((1, "high", "88/blind", "awaiting_signature"),
                                                (2, "normal", "88/review", "signed")):
            with self.subTest(after=after):
                signature_request._SEEN.clear()
                self.statuses = []

                def signing(argv, **kwargs):
                    reply = self.fake_gh(argv, **kwargs)
                    if sum(path.endswith("/statuses") for path in self.requests) == after and not self.statuses:
                        self.statuses = [_st(context, "success", SIGNER)]
                    return reply

                self.ask("awaiting_signature", risk=risk, gh=signing)
                self.assertTrue(self.statuses)
                self.ask(following, risk=risk)

    def test_full_check_runs_again_at_600_seconds(self):
        with patch.object(signature_request, "time") as clock:
            clock.monotonic.return_value = 1000
            self.ask("awaiting_signature")
            clock.monotonic.return_value = 1599
            self.ask("awaiting_signature", reads=1)
            clock.monotonic.return_value = 1600  # The short answer did not renew the entry.
            self.ask("awaiting_signature")
            self.ask("awaiting_signature", reads=1)

    def test_failed_short_read_leads_to_the_full_check(self):
        def failing(argv, **kwargs):
            reply = self.fake_gh(argv, **kwargs)
            if len(self.requests) > 1:
                return reply
            return subprocess.CompletedProcess(argv, *failure)

        for failure in ((1, b"", b""), (0, b"{}", b"")):  # A refused command, then a gate error.
            with self.subTest(failure=failure):
                self.ask("awaiting_signature")
                self.ask("awaiting_signature", gh=failing)
                self.assertEqual(signature_request._SEEN, {})

    def test_another_head_is_never_answered_from_memory(self):
        self.ask("awaiting_signature", head=HEAD_A.upper())
        self.ask("awaiting_signature", reads=1)
        self.pr["head"] = {"sha": OLD_HEAD}
        self.ask("awaiting_signature", head=OLD_HEAD)
        self.assertEqual(len(self.posts), 2)

    def test_unconfirmed_comment_is_tried_again(self):
        self.write_outcome = "failed"
        self.ask({"state": "awaiting_signature", "request_unconfirmed": True})
        self.write_outcome = "confirmed"
        self.ask("awaiting_signature")
        self.assertEqual((len(self.posts), len(self.comments)), (2, 1))

    def test_no_memory_without_remember_or_with_bad_arguments(self):
        self.ask("awaiting_signature", remember=False)
        self.assertEqual(signature_request._SEEN, {})
        self.ask("awaiting_signature")
        before = dict(signature_request._SEEN)
        self.ask("awaiting_signature", remember=False)
        self.ask("invalid_risk", reads=0, risk="other")
        self.assertEqual(signature_request._SEEN, before)
