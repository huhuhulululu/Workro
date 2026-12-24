"""Ship phase repeats transient refusals until the shared wait budget is exhausted."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from workro import accept_core, entry, entry_ship, ship
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40
BUSY = "workro-ship: ship_busy\n"
READ_LINE = "workro-ship: api_failed server_error\n"
WRITE_LINE = "workro-ship: merge_failed\n"
MERGE_LIMIT = "workro-ship: merge_failed rate_limit\n"
COMMENT_FINAL = "workro-ship: comment_unconfirmed not_found\n"
COMMENT_LIMIT = "workro-ship: comment_unconfirmed rate_limit\n"
TIMEOUT_READ = "workro-ship: pr_unverified timeout\n"
TIMEOUT_TEXT = "workro-ship: pr_unverified timeout free text\n"
GATE = "workro-ship: gate_failed\n"
GATE_TIMEOUT = "workro-ship: gate_timeout\n"
DISPATCH = "workro-ship: dispatch_unconfirmed no_answer\n"
DENY = "workro-ship: denylist_hit docs/timeout\n"
FINAL = "workro-ship: pr_unverified not_found\n"


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        env = patch.dict(os.environ, {"HOME": str(self.root / "home"), "WORKRO_CONFIG_DIR": str(self.root / "config")})
        env.start()
        self.addCleanup(env.stop)
        self.engine = self.root / "engine"
        self.ledger = Ledger(str(self.engine))
        self.spec = self.root / "spec.json"
        self.spec.write_text(json.dumps({"allowed_files": ["src/a"]}), encoding="utf-8")
        self.child = dict(task="a", child_run="c1", spec=str(self.spec), pr=7, base_sha=BASE, head=HEAD, risk="normal")
        self.journal = dict(repo=REPO, state_dir=str(self.engine), children=[self.child], deferred=[],
                            merges={}, hosts=[], origin=None)
        path = "c1-rev.json"
        (self.engine / path).write_text("{}", encoding="utf-8")
        row = dict(node="c1-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path),
                                 dict(row, type="accept", status="accepted", commit=BASE, sha=HEAD)])
        self.deps = Mock()
        self.deps.pull.side_effect = lambda *_: pull()
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.now, self.pauses = 0.0, []
        self.quota_patch = patch.object(entry_ship, "_github_quota_pause", return_value=None)
        self.quota_patch.start()
        self.addCleanup(self.quota_patch.stop)

    def run_phase(self, **kwargs):
        self.pauses.clear()
        self.now = 0.0

        def pause(seconds):
            self.pauses.append(seconds)
            self.now += seconds

        defaults = dict(wait_seconds=25, poll_seconds=10, monotonic=lambda: self.now, sleep=pause)
        defaults.update(kwargs)
        return entry_ship.run(self.root, self.journal, deps=self.deps, **defaults)

    def test_read_kind_rows_retry_until_limit(self):
        for line in (READ_LINE, "workro-ship: run_binding_mismatch timeout\n"):
            with self.subTest(line=line):
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, line)] * 3
                result = self.run_phase()
                self.assertEqual((result["status"], result["reason"]),
                                 ("refused", f"ship_refused: {line.strip()}"))
                self.assertEqual(self.deps.ship.call_count, 3)
                self.assertEqual(self.pauses, [10.0, 10.0, 5.0])
                self.assertGreaterEqual(self.deps.request_signature.call_count, 3)

    def test_final_kind_and_non_table_reason_end_at_once(self):
        for line, count in ((FINAL, 1), (GATE, 1), (DISPATCH, 1), (DENY, 1)):
            with self.subTest(line=line):
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, line)] * 3
                result = self.run_phase()
                self.assertEqual(result["status"], "refused")
                self.assertEqual(self.deps.ship.call_count, count)
                self.assertEqual(self.pauses, [])

    def test_write_reason_without_kind_limited_to_four_calls(self):
        self.deps.ship.side_effect = [(1, WRITE_LINE)] * 4
        result = self.run_phase(wait_seconds=60)
        self.assertEqual(result["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 4)

    def test_limited_reason_resets_for_the_next_pull_request(self):
        other = dict(self.child, child_run="c2", pr=8, head=LAST)
        path = "c2-rev.json"
        (self.engine / path).write_text("{}", encoding="utf-8")
        row = dict(node="c2-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path),
                                 dict(row, type="accept", status="accepted", commit=BASE, sha=LAST)])
        journal = dict(self.journal, children=[self.child, other])
        self.deps.ship.side_effect = (
            [(1, WRITE_LINE), (1, WRITE_LINE), (0, "")]
            + [(1, WRITE_LINE)] * 4
        )

        def pulls(repo, pr, *_a, **_k):
            if pr == 7:
                return pull(MERGE) if self.deps.ship.call_count >= 3 else pull()
            return pull(head=LAST)

        self.deps.pull.side_effect = pulls
        self.pauses.clear()
        self.now = 0.0

        def pause(seconds):
            self.pauses.append(seconds)
            self.now += seconds

        result = entry_ship.run(self.root, journal, deps=self.deps, wait_seconds=80, poll_seconds=10,
                                monotonic=lambda: self.now, sleep=pause)
        self.assertEqual(result["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 7)

    def test_merged_while_ship_reported_merge_failed_is_confirmed_once(self):
        self.deps.pull.side_effect = [pull(), pull(MERGE)]
        self.deps.ship.side_effect = [(1, WRITE_LINE), (0, "")]
        result = self.run_phase()
        self.assertEqual((result["status"], result["updates"]["merges"]), ("done", {"7": MERGE}))
        self.assertEqual(self.deps.ship.call_count, 2)

    def test_detail_that_looks_like_a_kind_is_ignored(self):
        self.deps.ship.side_effect = [(1, DENY)]
        result = self.run_phase()
        self.assertEqual(result["reason"], f"ship_refused: {DENY.strip()}")
        self.assertEqual(self.deps.ship.call_count, 1)

    def test_read_kind_on_limited_reason_uses_kind_table(self):
        for line, count in ((MERGE_LIMIT, 3), (COMMENT_LIMIT, 3), (COMMENT_FINAL, 1)):
            with self.subTest(line=line):
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, line)] * 5
                result = self.run_phase()
                self.assertEqual(result["status"], "refused")
                self.assertEqual(self.deps.ship.call_count, count)

    def test_limited_streak_resets_when_reason_changes(self):
        lines = [WRITE_LINE, WRITE_LINE, GATE_TIMEOUT, GATE_TIMEOUT, GATE_TIMEOUT, GATE_TIMEOUT]
        self.deps.ship.side_effect = [(1, line) for line in lines]
        result = self.run_phase(wait_seconds=60, poll_seconds=10)
        self.assertEqual(result["reason"], "ship_refused: workro-ship: gate_timeout")
        self.assertEqual(self.deps.ship.call_count, 6)

    def test_limited_streak_survives_pending_signature_refresh(self):
        self.deps.ship.side_effect = [(1, WRITE_LINE)] * 5
        answers = iter([{"state": "signed"}, {"state": "awaiting_signature"}, {"state": "signed"}])

        def signature(*_a, **_k):
            return next(answers, {"state": "signed"})

        self.deps.request_signature.side_effect = signature
        result = self.run_phase(wait_seconds=80, poll_seconds=10)
        self.assertEqual(result["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 4)

    def test_exact_timeout_kind_retries_but_free_text_does_not(self):
        self.deps.ship.side_effect = [(1, TIMEOUT_READ)] * 3
        retried = self.run_phase()
        self.assertEqual(retried["reason"], f"ship_refused: {TIMEOUT_READ.strip()}")
        self.assertEqual(self.deps.ship.call_count, 3)
        self.deps.ship.reset_mock()
        self.deps.ship.side_effect = [(1, TIMEOUT_TEXT)]
        once = self.run_phase()
        self.assertEqual(once["reason"], f"ship_refused: {TIMEOUT_TEXT.strip()}")
        self.assertEqual(self.deps.ship.call_count, 1)

    def test_rate_limit_pause_uses_quota_reset(self):
        self.quota_patch.stop()
        pauses = []
        wall = 1_700_000_000.0
        doc = {"resources": {"core": {"remaining": 0, "reset": int(wall + 40)},
                             "graphql": {"remaining": 1, "reset": 0}}}

        def pause(seconds):
            pauses.append(seconds)

        with patch("workro.entry_ship.ship.Hosted") as hosted:
            hosted.return_value.api_endpoint.return_value = doc
            with patch.object(time, "time", lambda: wall):
                kept = entry_ship._github_quota_pause(REPO, deadline=100.0, now=lambda: 0.0, pause=pause)
        self.assertIs(kept, True)
        self.assertEqual(pauses, [45.0])
        self.quota_patch.start()

    def test_two_exhausted_quotas_wait_for_latest_reset(self):
        self.quota_patch.stop()
        pauses = []
        wall = 100.0
        doc = {"resources": {"core": {"remaining": 0, "reset": int(wall + 12)},
                             "graphql": {"remaining": 0, "reset": int(wall + 30)}}}

        def pause(seconds):
            pauses.append(seconds)

        with patch("workro.entry_ship.ship.Hosted") as hosted:
            hosted.return_value.api_endpoint.return_value = doc
            with patch.object(time, "time", lambda: wall):
                kept = entry_ship._github_quota_pause(REPO, deadline=200.0, now=lambda: 0.0, pause=pause)
        self.assertIs(kept, True)
        self.assertEqual(pauses, [35.0])
        self.quota_patch.start()

    def test_quota_pause_is_bounded_by_phase_deadline(self):
        self.quota_patch.stop()
        pauses = []
        wall = 0.0
        doc = {"resources": {"core": {"remaining": 0, "reset": 10_000}}}

        def pause(seconds):
            pauses.append(seconds)

        with patch("workro.entry_ship.ship.Hosted") as hosted:
            hosted.return_value.api_endpoint.return_value = doc
            with patch.object(time, "time", lambda: wall):
                kept = entry_ship._github_quota_pause(REPO, deadline=15.0, now=lambda: 0.0, pause=pause)
        self.assertIs(kept, True)
        self.assertEqual(pauses, [15.0])
        self.quota_patch.start()

    def test_quota_pause_counts_toward_phase_wait_limit(self):
        self.quota_patch.stop()
        wall = 0.0
        doc = {"resources": {"core": {"remaining": 0, "reset": 25}}}

        def slow_pull(*_a, **_k):
            self.now += 50.0
            return pull()

        with patch("workro.entry_ship.ship.Hosted") as hosted:
            hosted.return_value.api_endpoint.return_value = doc
            with patch.object(time, "time", lambda: wall):
                self.deps.ship.side_effect = [(1, WRITE_LINE), (1, WRITE_LINE)]
                self.deps.pull.side_effect = slow_pull
                result = self.run_phase()
        self.quota_patch.start()
        self.assertEqual(result["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 1)

    def test_unreadable_quota_answer_uses_ordinary_pause(self):
        self.quota_patch.stop()
        with patch.object(ship.Hosted, "api_endpoint", side_effect=ship.ReadFailed("api_failed", "no_answer")):
            self.deps.ship.side_effect = [(1, WRITE_LINE), (0, "")]
            prs = iter([pull(), pull(), pull(MERGE)])
            self.deps.pull.side_effect = lambda *_: next(prs)
            result = self.run_phase()
        self.quota_patch.start()
        self.assertEqual(result["status"], "done")
        self.assertEqual(self.pauses, [10.0])

    def test_limited_reason_with_unknown_detail_ends_at_once(self):
        for line in (
            "workro-ship: gate_timeout surprise\n",
            "workro-ship: merge_failed some text\n",
            "workro-ship: merge_precheck_unverified not_found\n",
        ):
            with self.subTest(line=line):
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, line)] * 4
                result = self.run_phase()
                self.assertEqual(result["status"], "refused")
                self.assertEqual(self.deps.ship.call_count, 1)

    def test_confirm_still_retries_only_ship_busy(self):
        record_dir = self.root / "home" / ".local/state/workro-ship" / accept_core._canonical_sha256(REPO.lower())
        record_dir.mkdir(parents=True, exist_ok=True)
        (record_dir / f"ship-{HEAD}.json").write_text("{}", encoding="utf-8")
        self.journal["merges"] = {}
        self.deps.pull.side_effect = lambda *_: pull(MERGE)
        mismatch = "workro-ship: merge_tree_mismatch\n"
        self.deps.ship.side_effect = [(1, READ_LINE)]
        refused = self.run_phase()
        self.assertEqual(refused["reason"], f"ship_refused: {READ_LINE.strip()}")
        self.deps.ship.side_effect = [(1, BUSY), (0, "")]
        result = self.run_phase()
        self.assertEqual(result["status"], "done")
        self.deps.ship.side_effect = [(1, mismatch)]
        refused = self.run_phase()
        self.assertEqual(refused["reason"], "ship_refused: workro-ship: merge_tree_mismatch")


if __name__ == "__main__":
    unittest.main()