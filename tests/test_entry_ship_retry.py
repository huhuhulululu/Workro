"""Ship phase repeats transient refusals until the shared wait budget is exhausted."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from workro import entry, entry_ship, ship
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40
BUSY = "workro-ship: ship_busy\n"
READ_LINE = "workro-ship: api_failed server_error\n"
WRITE_LINE = "workro-ship: merge_failed\n"
GATE = "workro-ship: gate_failed\n"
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

    def test_write_reason_without_kind_limited_to_three_calls(self):
        self.deps.ship.side_effect = [(1, WRITE_LINE)] * 3
        result = self.run_phase()
        self.assertEqual(result["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 3)

    def test_limited_reason_resets_for_the_next_pull_request(self):
        self.deps.ship.side_effect = [(1, WRITE_LINE)] * 3
        first = self.run_phase()
        self.assertEqual(first["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 3)

        self.deps.ship.reset_mock()
        self.deps.ship.side_effect = [(1, WRITE_LINE)] * 3
        self.deps.pull.side_effect = lambda *_: pull()
        second = self.run_phase()
        self.assertEqual(second["reason"], "ship_refused: workro-ship: merge_failed")
        self.assertEqual(self.deps.ship.call_count, 3)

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
        self.assertGreater(pauses[0], 10.0)
        self.quota_patch.start()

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

    def test_confirm_retries_transient_but_not_merge_tree_mismatch(self):
        record_dir = self.root / "home" / ".local/state/workro-ship"
        record_dir.mkdir(parents=True, exist_ok=True)
        (record_dir / "x").mkdir()
        self.journal["merges"] = {"7": MERGE}
        self.deps.pull.return_value = pull(MERGE)
        mismatch = "workro-ship: merge_tree_mismatch\n"
        self.deps.ship.side_effect = [(1, READ_LINE), (1, mismatch)]
        refused = self.run_phase()
        self.assertEqual(refused["reason"], "ship_refused: workro-ship: merge_tree_mismatch")
        self.deps.ship.side_effect = [(1, READ_LINE), (1, BUSY), (0, "")]
        self.deps.pull.side_effect = [pull(MERGE), pull(MERGE)]
        result = self.run_phase()
        self.assertEqual(result["status"], "done")


if __name__ == "__main__":
    unittest.main()