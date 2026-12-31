"""Recover ship writes using the hosted fixtures and clock from the read-retry tests."""

import errno
import json
import os
import stat
import unittest
from unittest.mock import patch

from tests import test_ship_read_retry as retry
from tests._helpers_ship import HEAD, OTHER, REPO, Interrupted


class ShipLostAnswer(unittest.TestCase):
    def setUp(self):
        self.fixture = retry.ShipReadRetry()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.cli = self.fixture.cli
        self.ship = self.fixture.ship

    def interrupt(self, point, phase):
        self.cli.stop_at = point
        with self.assertRaises(Interrupted):
            self.ship()
        path, = self.cli.state.rglob(f"ship-{HEAD}.json")
        self.assertEqual(json.loads(path.read_bytes())["phase"], phase)

    def assert_readonly_refusal(self, reason):
        def files():
            return {p: p.read_bytes() for p in self.cli.state.rglob("*") if p.is_file()}

        before = files(), self.cli.calls[:]
        self.assertIn(reason, self.ship(check_only=True).stderr)
        self.assertEqual((files(), self.cli.calls), before)

    def test_before_merge_checks_again_and_merges_once(self):
        self.interrupt("before_merge", "merging")
        self.assertEqual(self.cli.merges, [])
        self.assert_readonly_refusal("merge_unverified")
        self.fixture.assert_merged(self.ship(), pauses=0)
        self.assertTrue({"pull", "user", "statuses", "fetch", "run", "check_page", "main"} <= set(self.fixture.reads))

    def test_withdrawn_signature_stops_before_merge(self):
        self.interrupt("before_merge", "merging")
        self.cli.blind = "failure"
        result = self.ship()
        self.assertEqual(result.returncode, 1)
        self.assertIn("blind_not_success", result.stderr)
        self.assertEqual(self.fixture.clock.pauses, [])
        self.assertEqual(self.fixture.sent(), (1, 0, 1))

    def test_changed_head_and_closed_pr_stay_unverified(self):
        self.interrupt("before_merge", "merging")
        for head in (OTHER, None):
            with self.subTest(head=head):
                self.cli.prs[7] = head
                self.fixture.assert_stopped(self.ship(), "merge_unverified")
                self.assertEqual(self.fixture.reads.count("pull"), 1)
                self.assertEqual(self.fixture.sent(), (1, 0, 1))

    def test_five_missing_pr_reads_stop_before_the_sixth(self):
        self.interrupt("after_merge", "merging")
        self.fixture.assert_stopped(self.ship("merged_pull", [retry.ERROR] * 5), "pr_unverified server_error", pauses=4)
        self.assertEqual(self.fixture.reads.count("merged_pull"), 5)
        self.fixture.assert_merged(self.ship(), pauses=0)

    def test_missing_comment_is_posted_after_all_pages_are_read(self):
        self.cli.comments = [{"body": "older"}] * 100
        self.interrupt("before_comment", "commenting")
        self.assert_readonly_refusal("comment_unconfirmed")
        gh = self.cli.gh

        def missing_page(args, payload):
            if args[1] == f"repos/{REPO}/issues/7/comments?per_page=100&page=2":
                return b""
            return gh(args, payload)

        with patch.object(self.cli, "gh", missing_page):
            self.fixture.assert_stopped(self.ship(), "comment_unconfirmed unreadable", pauses=4)
        self.assertEqual(self.fixture.sent(), (1, 0, 100))
        result = self.ship()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fixture.sent(), (1, 1, 101))
        self.assertIn("<!-- workro/ship ", self.cli.comments[-1]["body"])

    def test_deleted_older_comment_moves_marker_to_previous_page(self):
        self.cli.comments = [{"body": "older"}] * 100
        self.interrupt("comment", "commenting")
        gh = self.cli.gh

        def delete_before_second_page(args, payload):
            if args[1] == f"repos/{REPO}/issues/7/comments?per_page=100&page=2":
                self.cli.comments.pop(0)
            return gh(args, payload)

        with patch.object(self.cli, "gh", delete_before_second_page):
            result = self.ship()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((len(self.cli.comments), self.cli.calls.count("comment")), (100, 1))

    def test_failed_folder_sync_warns_and_merge_completes(self):
        fsync = os.fsync
        for code in (errno.EIO, errno.EINVAL, errno.ENOTSUP):
            with self.subTest(code=code):
                self.fixture.start()

                def fail_directory(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        raise OSError(code, "directory sync")
                    fsync(fd)

                with patch.object(os, "fsync", fail_directory):
                    result = self.ship()
                self.fixture.assert_merged(result, pauses=0)
                self.assertIn("workro-ship: state_folder_sync_failed", result.stderr.splitlines())
