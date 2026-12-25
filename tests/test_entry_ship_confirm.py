"""A merge is deployed only when ship has confirmed its parent and its tree."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from workro import accept_core, entry, entry_ship, ship
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40
HEAD2 = "f" * 40
FAILED, MISMATCH = (1, "workro-ship: merge_failed\n"), (1, "notice\nworkro-ship: merge_tree_mismatch\n")
BUSY, OK = (1, "workro-ship: ship_busy\n"), (0, "")
NETWORK, STATUS = (1, "workro-ship: api_failed network\n"), (1, "workro-ship: status_write_failed\n")
GATE, QUOTA = (1, "workro-ship: gate_failed\n"), (1, "workro-ship: api_failed rate_limit\n")
MISMATCH_REASON = "ship_refused: workro-ship: merge_tree_mismatch"
UNREAD = entry.PhaseRefused("pr_unverified", "resume")


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipConfirmTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.home, self.engine = self.root / "home", self.root / "engine"
        env = patch.dict(os.environ, {"HOME": str(self.home), "WORKRO_CONFIG_DIR": str(self.root / "config")})
        env.start()
        self.addCleanup(env.stop)
        self.ledger = Ledger(str(self.engine))
        self.spec = self.root / "spec.json"
        self.spec.write_text(json.dumps({"allowed_files": ["src/a"]}), encoding="utf-8")
        self.journal = dict(repo=REPO, state_dir=str(self.engine), children=[], deferred=[], merges={}, hosts=[],
                            origin=None)
        self.add_child("c1", 7, HEAD)
        self.deps = Mock()
        self.deps.landing.return_value = None
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.now, self.pauses = 0.0, []

    def add_child(self, run, pr, head):
        self.journal["children"].append(dict(task=run, child_run=run, spec=str(self.spec), pr=pr, base_sha=BASE,
                                             head=head, risk="normal"))
        path, row = f"{run}-rev.json", dict(node=f"{run}-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        (self.engine / path).write_text("{}", encoding="utf-8")
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path),
                                 dict(row, type="accept", status="accepted", commit=BASE, sha=head)])

    def record(self, head=HEAD):
        directory = self.home / ".local/state/workro-ship" / accept_core._canonical_sha256(REPO.lower())
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"ship-{head}.json"
        path.write_text("not read here", encoding="utf-8")
        return path

    def phase(self, status, reason, *, pulls, ships=(), deployed=(), merges=None, pull_count=None):
        """Run the phase once with exactly these answers of the pull request and of ship."""
        self.deps.pull.reset_mock()
        self.deps.ship.reset_mock()
        self.deps.deploy.reset_mock()
        self.deps.pull.side_effect = pulls if callable(pulls) else list(pulls)
        self.deps.ship.side_effect = list(ships)
        self.pauses.clear()

        def pause(seconds):
            self.pauses.append(seconds)
            self.now += seconds

        result = entry_ship.run(self.root, self.journal, deps=self.deps, wait_seconds=25, poll_seconds=10,
                                monotonic=lambda: self.now, sleep=pause)
        self.assertEqual((result["status"], result["reason"]), (status, reason))
        expected_pulls = len(pulls) if pull_count is None else pull_count
        self.assertEqual((self.deps.pull.call_count, self.deps.ship.call_count), (expected_pulls, len(ships)))
        self.assertEqual([args[:2] for args, _ in self.deps.deploy.call_args_list], [(REPO, c) for c in deployed])
        if merges is not None:
            self.assertEqual(result["updates"]["merges"], merges)
        return result

    def reported(self, name):
        return self.deps.notify.call_args.args[1][name]

    def test_a_merge_after_a_failed_ship_is_confirmed_once(self):
        self.phase("done", "ok", pulls=[pull(), pull(MERGE)], ships=[FAILED, OK], deployed=[MERGE], merges={"7": MERGE})
        first, second = self.deps.ship.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(self.pauses, [])

    def test_b_unconfirmed_merge_is_refused_again_on_resume(self):
        self.record()
        for pulls, ships in (([pull(), pull(MERGE)], [FAILED, MISMATCH]), ([pull(MERGE)], [MISMATCH])):
            result = self.phase("refused", MISMATCH_REASON, pulls=pulls, ships=ships, merges={})
            self.assertEqual(result["next_command"], "workro resume --run r1")
            self.assertEqual(self.reported("merge_commit"), MERGE)
            self.journal.update(result["updates"])
        self.phase("refused", "ship_refused", pulls=[pull(MERGE)], ships=[(1, "")], merges={})

    def test_c_resume_with_a_record_asks_ship(self):
        self.record()
        self.phase("refused", MISMATCH_REASON, pulls=[pull(MERGE)], ships=[MISMATCH], merges={})
        self.phase("done", "ok", pulls=[pull(MERGE)], ships=[OK], deployed=[MERGE], merges={"7": MERGE})
        self.assertEqual(self.deps.ship.call_args.args[0],
                         ["--repo", REPO, "--pr", "7", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                          "--engine-state-dir", str(self.engine), "--allowed-file", "src/a", "--verdict", "c1-rev.json"])

    def test_c_missing_evidence_keeps_its_reason(self):
        self.record()
        self.spec.unlink()
        self.phase("refused", "invalid_spec", pulls=[pull(MERGE)], merges={})

    def test_c_unreadable_state_folder_is_not_an_absent_record(self):
        directory = self.record().parent
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()
        directory.write_text("", encoding="utf-8")
        self.phase("refused", MISMATCH_REASON, pulls=[pull(MERGE)], ships=[MISMATCH], merges={})

    def test_c_merge_seen_after_a_busy_ship_needs_the_record_check(self):
        self.record()
        self.phase("refused", MISMATCH_REASON, pulls=[pull(), pull(MERGE)], ships=[BUSY, MISMATCH, MISMATCH], merges={})
        self.assertEqual(self.pauses, [10.0])

    def test_d_no_record_or_known_merge_asks_nothing(self):
        self.record(LAST)  # A record of another head does not count.
        self.phase("done", "ok", pulls=[pull(MERGE)], deployed=[MERGE], merges={"7": MERGE})
        (self.root / f"deploy-{MERGE}.json").unlink()
        self.record()
        self.journal["merges"] = {"7": MERGE}
        self.phase("done", "ok", pulls=[pull(MERGE)], deployed=[MERGE], merges={"7": MERGE})

    def test_e_busy_confirmation_waits(self):
        self.record()
        for pulls, ships in (([pull(MERGE)], []), ([pull(), pull(MERGE)], [FAILED])):
            with self.subTest(ships=ships):
                (self.root / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                self.phase("done", "ok", pulls=pulls, ships=[*ships, BUSY, BUSY, OK], deployed=[MERGE])
                self.assertEqual(self.pauses, [10.0, 10.0])
        self.phase("refused", "ship_refused: workro-ship: ship_busy", pulls=[pull(MERGE)], ships=[BUSY] * 3, merges={})
        self.assertEqual(self.pauses, [10.0, 10.0, 5.0])

    def test_e_busy_retry_deadline_includes_the_merged_pr_read(self):
        self.record()

        def slow_merged_read(repo, pr):
            if self.deps.pull.call_count == 2:
                self.now += 16.0
                return pull(MERGE)
            return pull()

        self.phase("refused", "ship_refused: workro-ship: ship_busy",
                   pulls=slow_merged_read, ships=[BUSY, FAILED], merges={}, pull_count=2)
        self.assertEqual(self.pauses, [10.0])
        self.assertEqual(self.reported("merge_commit"), MERGE)

    def test_e_passing_faults_of_a_confirmation_are_repeated(self):
        self.record()
        for pulls, ships in (([pull(MERGE)], []), ([pull(), pull(MERGE)], [NETWORK])):
            with self.subTest(ships=ships):
                (self.root / f"deploy-{MERGE}.json").unlink(missing_ok=True)
                self.phase("done", "ok", pulls=pulls, ships=[*ships, NETWORK, OK], deployed=[MERGE], merges={"7": MERGE})
                self.assertEqual(self.pauses, [10.0])
        self.phase("refused", MISMATCH_REASON, pulls=[pull(MERGE)], ships=[NETWORK, MISMATCH], merges={})
        self.assertEqual(self.pauses, [10.0])
        self.phase("refused", "ship_refused: workro-ship: api_failed network",
                   pulls=[pull(MERGE)], ships=[NETWORK] * 3, merges={})
        self.assertEqual(self.pauses, [10.0, 10.0, 5.0])
        for text in ("pr_not_open", "dispatch_unconfirmed no_answer", "api_failed not_found",
                     "api_failed network again", "api_failed network\n"):
            with self.subTest(text=text):
                line = f"workro-ship: {text}"
                self.phase("refused", f"ship_refused: {line.rstrip()}",
                           pulls=[pull(MERGE)], ships=[(1, line + "\n")], merges={})
                self.assertEqual(self.pauses, [])
        with patch.object(entry_ship, "_quota_pause", return_value=1.0):
            self.phase("refused", "ship_refused: workro-ship: status_write_failed",
                       pulls=[pull(MERGE)], ships=[STATUS] * 4, merges={})
        self.assertEqual(self.pauses, [1.0] * 3)

    def test_e_only_lines_without_a_kind_are_counted_in_total(self):
        self.record()
        with patch.object(entry_ship, "_quota_pause", return_value=1.0):
            self.phase("done", "ok", pulls=[pull(), pull(MERGE)],
                       ships=[GATE, NETWORK, *[QUOTA] * 4, *[STATUS] * 3, OK], deployed=[MERGE], merges={"7": MERGE})
            self.assertEqual(self.pauses, [10.0] + [1.0] * 7)
            self.phase("refused", "ship_refused: workro-ship: status_write_failed",
                       pulls=[pull(MERGE)], ships=[STATUS, QUOTA, *[STATUS] * 3], merges={})
            self.assertEqual(self.pauses, [1.0] * 4)

    def test_f_failed_reads_after_a_good_ship_are_repeated(self):
        self.phase("done", "ok", pulls=[pull(), *[UNREAD] * 4, pull(MERGE)], ships=[OK], deployed=[MERGE])
        self.assertEqual(self.pauses, [10.0] * 4)
        self.phase("refused", "pr_unverified", pulls=[pull(), *[UNREAD] * 5], ships=[OK], merges={})
        self.assertEqual(self.pauses, [10.0] * 4)
        for answer, reason in ((pull(MERGE, head=LAST), "missing_merge"), (pull(), "missing_merge")):
            self.phase("refused", reason, pulls=[pull(), UNREAD, answer], ships=[OK], merges={})
            self.assertEqual(self.pauses, [10.0])
        # After a refusal of ship a failed read still ends the run at once.
        self.phase("refused", "pr_unverified", pulls=[pull(), UNREAD], ships=[FAILED], merges={})
        self.assertEqual(self.pauses, [])

    def test_g_unconfirmed_second_merge_stops_the_wave(self):
        self.add_child("c2", 8, HEAD2)
        open2, merged2 = pull(head=HEAD2), pull(LAST, head=HEAD2)
        self.phase("refused", MISMATCH_REASON, pulls=[pull(), open2, pull(), pull(MERGE), open2, merged2],
                   ships=[OK, FAILED, MISMATCH], merges={"7": MERGE})
        self.assertEqual(self.reported("merge_commit"), LAST)

    def test_record_is_the_file_that_ship_uses(self):
        used, real = [], ship.Journal

        def journal(directory, task, hosted):
            used.append(real(directory, task, hosted).path)
            raise ship.Refused("stop")

        self.phase("refused", "ship_refused: x", pulls=[pull(), pull()], ships=[(1, "x")])
        argv = self.deps.ship.call_args.args[0]
        with patch.object(ship, "Hosted") as hosted, patch.object(ship, "Journal", side_effect=journal), patch("sys.stderr"):
            hosted.return_value.pages.return_value = []  # No batch is open.
            self.assertEqual(ship.main(argv), 1)
        self.assertFalse(entry_ship._ship_record_exists(REPO, self.journal["children"][0]))
        self.assertEqual(used, [self.record()])
        self.assertTrue(entry_ship._ship_record_exists(REPO, self.journal["children"][0]))


if __name__ == "__main__":
    unittest.main()
