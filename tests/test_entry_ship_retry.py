"""Ship phase repeats transient refusals until the shared wait budget is exhausted."""
import json
import os
import tempfile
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
LIMITED_REASONS = ("merge_failed", "merge_precheck_unverified", "status_write_failed", "gate_record_missing",
                   "comment_unconfirmed", "gate_timeout", "gate_failed")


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
        self.deps.landing.return_value = None
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.now, self.pauses = 0.0, []
        # No test asks GitHub. By default the quota cannot be read.
        quota = patch.object(ship.Hosted, "api_endpoint", side_effect=ship.ReadFailed("api_failed", "no_answer"))
        self.quota = quota.start()
        self.addCleanup(quota.stop)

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
        for line, count in ((FINAL, 1), (DISPATCH, 1), (DENY, 1)):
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

        def pulls(repo, pr, *_a, **_k):
            if pr == 7:
                return pull(MERGE) if self.deps.ship.call_count >= 3 else pull()
            return pull(head=LAST)

        self.deps.pull.side_effect = pulls
        for line in (WRITE_LINE, GATE):
            with self.subTest(line=line):
                self.journal = dict(self.journal, children=[self.child, other], merges={})
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, line)] * 2 + [(0, "")] + [(1, line)] * 4
                result = self.run_phase(wait_seconds=80)
                self.assertEqual(result["reason"], f"ship_refused: {line.strip()}")
                self.assertEqual(self.deps.ship.call_count, 7)
        # The same holds when both are merged already and ship only confirms them.
        self.record()
        self.record(LAST)
        self.journal["merges"] = {}
        self.deps.pull.side_effect = lambda _repo, pr, *_: pull(MERGE, head=HEAD if pr == 7 else LAST)
        self.deps.ship.reset_mock()
        self.deps.ship.side_effect = ([(1, "workro-ship: status_write_failed\n")] * 2 + [(0, "")]) * 2
        self.assertEqual((self.run_phase(wait_seconds=600)["status"], self.deps.ship.call_count), ("done", 6))

    def test_merged_while_ship_reported_merge_failed_is_confirmed_once(self):
        self.deps.pull.side_effect = [pull(), pull(MERGE)]
        self.deps.ship.side_effect = [(1, WRITE_LINE), (0, "")]
        result = self.run_phase()
        self.assertEqual((result["status"], result["updates"]["merges"]), ("done", {"7": MERGE}))
        self.assertEqual(self.deps.ship.call_count, 2)

    def test_merge_seen_after_an_unreadable_pr_still_requires_confirmation(self):
        self.record()
        self.deps.pull.side_effect = [pull(), entry.PhaseRefused("pr_unverified"), pull(MERGE)]
        mismatch = "workro-ship: merge_tree_mismatch\n"
        self.assertEqual(self.refuse(WRITE_LINE, mismatch), (f"ship_refused: {mismatch.strip()}", 2))
        self.assertEqual(self.pauses, [10.0])
        self.deps.request_signature.assert_called_once_with(REPO, 7, HEAD, "normal")
        self.deps.deploy.assert_not_called()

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
        self.assertEqual(len(self.pauses), 4)  # Three after ship and one for the signature.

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

    def quota_run(self, answer, line=MERGE_LIMIT, **kwargs):
        """Ship refuses once with ``line`` and then merges. The wall clock stands at 1000."""
        self.quota.reset_mock()
        self.quota.side_effect = [answer]
        self.deps.ship.reset_mock()
        self.deps.ship.side_effect = [(1, line), (0, "")]
        merged = lambda *_: pull(MERGE) if self.deps.ship.call_count > 1 else pull()  # noqa: E731
        self.deps.pull.side_effect = merged
        with patch.object(entry_ship.time, "time", return_value=1000.0):
            return self.run_phase(**kwargs)

    @staticmethod
    def quota_answer(core, graphql):
        return {"resources": {name: {"remaining": remaining, "reset": reset}
                              for name, (remaining, reset) in (("core", core), ("graphql", graphql))}}

    def test_used_up_quota_pauses_until_the_latest_reset(self):
        for line in (MERGE_LIMIT, WRITE_LINE):
            for core, graphql, seconds in (((0, 1040), (1, 2000), 45.0), ((9, 2000), (0, 1030), 35.0),
                                           ((0, 1012), (0, 1030), 35.0)):
                with self.subTest(line=line, core=core, graphql=graphql):
                    result = self.quota_run(self.quota_answer(core, graphql), line, wait_seconds=100)
                    self.assertEqual((result["status"], self.pauses), ("done", [seconds]))
                    self.quota.assert_called_once_with("rate_limit")

    def test_quota_pause_ends_at_the_limit_of_the_phase(self):
        result = self.quota_run(self.quota_answer((0, 9000), (1, 0)))
        self.assertEqual((result["reason"], result["next_command"], self.pauses, self.deps.ship.call_count),
                         (f"ship_refused: {MERGE_LIMIT.strip()}", "workro resume --run r1", [25.0], 1))

    def test_status_write_and_following_pr_read_hit_the_same_quota_limit(self):
        self.deps.ship.side_effect = [(1, "workro-ship: status_write_failed\n"), (0, "")]
        self.deps.pull.side_effect = [pull(), entry.PhaseRefused("pr_unverified"), pull(), pull(MERGE)]
        self.quota.side_effect = [self.quota_answer((0, 1010), (125, 1080))]
        with patch.object(entry_ship.time, "time", return_value=1000.0):
            result = self.run_phase()
        self.assertEqual((result["status"], result["updates"]["merges"]), ("done", {"7": MERGE}))
        self.quota.assert_called_once_with("rate_limit")
        self.assertEqual(self.pauses, [15.0])
        self.assertEqual((self.deps.request_signature.call_count, self.deps.ship.call_count), (2, 2))

    def test_quota_without_a_usable_reset_uses_the_ordinary_pause(self):
        for answer in (ship.ReadFailed("api_failed", "no_answer"), [], None, {}, {"resources": []},
                       self.quota_answer((5, 1040), (5, 1040)), self.quota_answer((0, 900), (5, 1040)),
                       self.quota_answer((0, "soon"), (5, 1040)), self.quota_answer((0, None), (0, 1010)),
                       self.quota_answer((0, 1040), (None, 1080)), self.quota_answer((False, 1080), (0, 1040)),
                       self.quota_answer((0, 1040), (5, None)), self.quota_answer((2, "soon"), (0, 1040)),
                       self.quota_answer((False, 1010), (5, 1040)), self.quota_answer((0, 10 ** 400), (5, 1040))):
            with self.subTest(answer=str(answer)[:80]):
                result = self.quota_run(answer)
                self.assertEqual((result["status"], self.pauses), ("done", [10.0]))
                self.quota.assert_called_once_with("rate_limit")

    def test_quota_is_not_read_for_other_waits(self):
        for line in (BUSY, READ_LINE, TIMEOUT_READ):
            with self.subTest(line=line):
                result = self.quota_run(self.quota_answer((0, 1040), (0, 1040)), line)
                self.assertEqual((result["status"], self.pauses), ("done", [10.0]))
                self.quota.assert_not_called()

    def refuse(self, *lines, **kwargs):
        """Return the reason and the number of calls when ship answers with these lines."""
        self.deps.ship.reset_mock()
        self.deps.ship.side_effect = [(1, line) for line in lines]
        result = self.run_phase(**kwargs)
        self.assertEqual((result["status"], result["next_command"]), ("refused", "workro resume --run r1"))
        return result["reason"], self.deps.ship.call_count

    def test_every_reason_and_kind_of_the_tables(self):
        for reason in ("api_failed", "pr_unverified", "queued_head_not_open", "merger_missing", "statuses_unverified",
                       "changed_files_incomplete", "git_fetch_failed", "run_binding_mismatch", "checks_unverified",
                       "comment_unconfirmed", "merge_failed"):
            for kind in ("rate_limit", "server_error", "timeout", "network", "no_answer", "unreadable"):
                with self.subTest(reason=reason, kind=kind):
                    line = f"workro-ship: {reason} {kind}"
                    self.assertEqual(self.refuse(*[line + "\n"] * 9, wait_seconds=60), (f"ship_refused: {line}", 6))
            for kind in ship.FINAL_KINDS:
                with self.subTest(reason=reason, kind=kind):
                    line = f"workro-ship: {reason} {kind}"
                    self.assertEqual(self.refuse(line + "\n"), (f"ship_refused: {line}", 1))
        for reason in LIMITED_REASONS:
            with self.subTest(reason=reason):
                line = f"workro-ship: {reason}"
                self.assertEqual(self.refuse(*[line + "\n"] * 9, wait_seconds=600), (f"ship_refused: {line}", 4))

    def test_lines_outside_the_tables_end_at_once(self):
        for text in ("gate_failed timeout", "required_check_failed", "required_check_failed network",
                     "dispatch_unconfirmed", "dispatch_unconfirmed timeout", "merge_tree_mismatch",
                     "denylist_hit timeout", "pr_head_mismatch", "pr_not_open", "evidence_mismatch",
                     "out_of_scope_file", "api_failed", "gate_timeout timeout", "merge_failed  timeout",
                     "pr_unverified timeout x", "ship_unverified", "merge_failed_x"):
            with self.subTest(text=text):
                line = f"workro-ship: {text}"
                self.assertEqual(self.refuse(line + "\n"), (f"ship_refused: {line}", 1))
                self.assertEqual(self.pauses, [])
        self.assertEqual(self.refuse("workro-ship: merge_failed \n"), ("ship_refused: workro-ship: merge_failed", 1))
        self.assertEqual(self.refuse(""), ("ship_refused", 1))

    def unreadable_after_ship(self, *_):
        """The pull request is readable again after each pause."""
        if self.deps.ship.call_count > len(self.pauses):
            raise entry.PhaseRefused("pr_unverified", "workro resume --run r1")
        return pull()

    def test_unreadable_pull_request_after_a_line_outside_the_tables_keeps_its_reason(self):
        self.deps.pull.side_effect = self.unreadable_after_ship
        for line in (DENY, DISPATCH, FINAL, "workro-ship: required_check_failed\n"):
            with self.subTest(line=line):
                self.assertEqual(self.refuse(line), ("pr_unverified", 1))
                self.assertEqual(self.pauses, [])

    def test_unreadable_pull_request_after_a_passing_fault_is_read_again(self):
        self.deps.pull.side_effect = self.unreadable_after_ship
        self.assertEqual(self.refuse(*[READ_LINE] * 9), (f"ship_refused: {READ_LINE.strip()}", 3))
        # Without the merge record, ship cannot confirm a merge discovered on a later read.
        self.assertEqual(self.refuse(WRITE_LINE), ("pr_unverified", 1))

    def test_unreadable_pr_after_a_limited_reason_still_counts_each_call(self):
        self.record()
        self.deps.pull.side_effect = self.unreadable_after_ship
        for reason in LIMITED_REASONS:
            with self.subTest(reason=reason):
                self.quota.reset_mock()
                line = f"workro-ship: {reason}"
                self.assertEqual(self.refuse(*[line + "\n"] * 4, wait_seconds=60), (f"ship_refused: {line}", 4))
                self.assertEqual(self.pauses, [10.0] * 3)
                self.assertEqual(self.quota.call_count, 3)

    def test_any_other_reason_starts_the_count_again(self):
        for other in (BUSY, "workro-ship: main_moved\n", READ_LINE, GATE_TIMEOUT):
            for before in (2, 3):
                with self.subTest(other=other, before=before):
                    lines = [WRITE_LINE] * before + [other] + [WRITE_LINE] * 9
                    self.assertEqual(self.refuse(*lines, wait_seconds=600),
                                     ("ship_refused: workro-ship: merge_failed", before + 5))

    def test_red_gates_are_counted_across_other_lines(self):
        lines = [GATE, BUSY, GATE, "workro-ship: main_moved\n", GATE, READ_LINE] + [GATE] * 9
        self.assertEqual(self.refuse(*lines, wait_seconds=600), (f"ship_refused: {GATE.strip()}", 7))

    def test_changed_pull_request_after_a_passing_fault_ends_at_once(self):
        for changed, reason in ((pull(head=LAST), "head_moved"), (pull(closed=True), "pr_not_open")):
            for line in (READ_LINE, WRITE_LINE, GATE):
                with self.subTest(line=line, reason=reason):
                    self.deps.pull.side_effect = lambda *_: changed if self.deps.ship.call_count else pull()
                    self.assertEqual(self.refuse(line), (reason, 1))
                    self.assertEqual(self.pauses, [])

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

    def record(self, head=HEAD):
        record_dir = self.root / "home" / ".local/state/workro-ship" / accept_core._canonical_sha256(REPO.lower())
        record_dir.mkdir(parents=True, exist_ok=True)
        (record_dir / f"ship-{head}.json").write_text("{}", encoding="utf-8")

    def confirm(self, *lines, **kwargs):
        """Resume a run whose pull request is already merged. Ship answers with these lines, then with success."""
        self.record()
        self.journal["merges"] = {}
        for receipt in self.root.glob("deploy-*"):
            receipt.unlink()
        self.deps.pull.side_effect = lambda *_: pull(MERGE)
        self.deps.ship.reset_mock()
        self.deps.deploy.reset_mock()
        self.quota.reset_mock()
        self.deps.ship.side_effect = [(1, line) for line in lines] + [(0, "gate_run=1\n")]
        result = self.run_phase(**kwargs)
        self.assertEqual(self.deps.deploy.call_count, int(result["status"] == "done"))
        return result["status"], result["reason"], self.deps.ship.call_count

    def test_confirm_repeats_a_passing_fault_and_then_deploys(self):
        for line, quota in ((BUSY, 0), (READ_LINE, 0), (TIMEOUT_READ, 0),
                            ("workro-ship: merge_unknown\n", 0), ("workro-ship: main_moved\n", 0),
                            ("workro-ship: head_landed\n", 0),
                            ("workro-ship: landing_unverified squash_mismatch\n", 0),
                            ("workro-ship: run_binding_mismatch network\n", 0),
                            ("workro-ship: git_fetch_failed no_answer\n", 0),
                            ("workro-ship: failure_status_unconfirmed\n" + READ_LINE, 0),
                            ("workro-ship: pr_unverified rate_limit\n", 2),
                            ("workro-ship: status_write_failed\n", 2)):
            with self.subTest(line=line):
                self.assertEqual(self.confirm(line, line), ("done", "ok", 3))
                self.assertEqual(self.pauses, [10.0, 10.0])
                self.assertEqual(self.quota.call_count, quota)

    def test_confirm_stops_at_the_limits(self):
        self.assertEqual(self.confirm(*[READ_LINE] * 9), ("refused", f"ship_refused: {READ_LINE.strip()}", 3))
        self.assertEqual(self.pauses, [10.0, 10.0, 5.0])
        used_up = "workro-ship: api_failed rate_limit\n"
        self.assertEqual(self.confirm(*[used_up] * 9), ("refused", f"ship_refused: {used_up.strip()}", 3))
        self.assertEqual(self.pauses, [10.0, 10.0, 5.0])
        self.assertEqual(self.confirm(BUSY, READ_LINE, *[TIMEOUT_READ] * 9),
                         ("refused", f"ship_refused: {TIMEOUT_READ.strip()}", 3))
        for reason in LIMITED_REASONS:
            with self.subTest(reason=reason):
                line = f"workro-ship: {reason}\n"
                self.assertEqual(self.confirm(*[line] * 9, wait_seconds=600),
                                 ("refused", f"ship_refused: {line.strip()}", 4))
                self.assertEqual((self.pauses, self.quota.call_count), ([10.0] * 3, 3))
        line = "workro-ship: status_write_failed\n"
        refused = ("refused", f"ship_refused: {line.strip()}")
        self.assertEqual(self.confirm(*[line] * 9), (*refused, 3))
        self.assertEqual(self.confirm(*[line] * 3, *[GATE] * 9, wait_seconds=600),
                         ("refused", f"ship_refused: {GATE.strip()}", 4))
        # The limit is one for all counted reasons. A used up quota is not counted.
        self.assertEqual(self.confirm(line, line, GATE, *[line] * 9, wait_seconds=600), (*refused, 4))
        self.assertEqual(self.confirm(*[used_up] * 5, wait_seconds=600), ("done", "ok", 6))
        # Other lines between them do not start the count again.
        self.assertEqual(self.confirm(line, line, BUSY, used_up, READ_LINE, *[line] * 9, wait_seconds=600),
                         (*refused, 7))

    def test_confirm_waits_until_the_quota_is_reset(self):
        for line in ("workro-ship: api_failed rate_limit\n", "workro-ship: status_write_failed\n"):
            with self.subTest(line=line), patch.object(entry_ship.time, "time", return_value=1000.0):
                self.quota.side_effect = [self.quota_answer((0, 1040), (1, 2000))]
                self.assertEqual(self.confirm(line, wait_seconds=100), ("done", "ok", 2))
                self.assertEqual(self.pauses, [45.0])
                # The pause belongs to the last refusal, not to an earlier one.
                self.quota.side_effect = [self.quota_answer((0, 1040), (1, 2000))]
                self.assertEqual(self.confirm(READ_LINE, line, READ_LINE, wait_seconds=100), ("done", "ok", 4))
                self.assertEqual(self.pauses, [10.0, 45.0, 10.0])
                self.quota.side_effect = [self.quota_answer((0, reset), (1, 2000)) for reset in (1040, 1010)]
                self.assertEqual(self.confirm(line, line, wait_seconds=100), ("done", "ok", 3))
                self.assertEqual(self.pauses, [45.0, 15.0])

    def test_confirm_shares_the_deadline_but_not_the_count_with_the_open_pull_request(self):
        def merged_after_ship(*_):
            return pull(MERGE) if self.deps.ship.call_count else pull()

        self.record()
        self.deps.pull.side_effect = merged_after_ship
        self.deps.ship.side_effect = [(1, WRITE_LINE)] + [(1, "workro-ship: status_write_failed\n")] * 3 + [(0, "")]
        self.assertEqual((self.run_phase(wait_seconds=600)["status"], self.deps.ship.call_count), ("done", 5))

        def merged_after_pause(*_):
            return pull(MERGE) if self.pauses else pull()

        def slow_read(*_):
            self.now += 16.0
            return pull(MERGE)

        for read, pauses in ((merged_after_pause, [10.0, 10.0, 5.0]), (slow_read, [9.0])):
            with self.subTest(read=read.__name__):
                self.journal["merges"] = {}
                self.deps.pull.side_effect = read
                self.deps.ship.side_effect = [(1, READ_LINE)] * 9
                self.assertEqual(self.run_phase()["reason"], f"ship_refused: {READ_LINE.strip()}")
                self.assertEqual(self.pauses, pauses)

    def test_confirm_records_a_landing_that_appears_after_a_passing_fault(self):
        for answer in ((1, "workro-ship: head_landed\n"), (0, "")):
            with self.subTest(answer=answer):
                self.deps.close_landed.reset_mock()
                self.record()
                self.journal["merges"] = {}
                self.deps.pull.side_effect = lambda *_: pull(MERGE)
                self.deps.ship.reset_mock()
                self.deps.ship.side_effect = [(1, READ_LINE), answer]
                self.deps.landing.side_effect = lambda *_: (
                    ship.Landing(9, LAST) if self.deps.ship.call_count > 1 else None)
                result = self.run_phase()
                self.assertEqual((result["status"], result["updates"]["merges"]), ("done", {"7": LAST}))
                self.deps.close_landed.assert_called_once_with(REPO, 7, HEAD, 9)

    def test_confirm_ends_at_once_for_a_real_refusal(self):
        for text in ("merge_tree_mismatch", "merge_parent_mismatch", "merge_unverified", "pr_not_open",
                     "evidence_mismatch", "run_binding_mismatch", "dispatch_unconfirmed", "ship_unverified",
                     "pr_unverified not_found", "api_failed refused_credentials"):
            with self.subTest(text=text):
                line = f"workro-ship: {text}"
                self.assertEqual(self.confirm(line + "\n"), ("refused", f"ship_refused: {line}", 1))
                self.assertEqual(self.pauses, [])
        self.assertEqual(self.confirm(""), ("refused", "ship_refused", 1))
        for line in (READ_LINE, "workro-ship: status_write_failed\n"):
            self.assertEqual(self.confirm(line, "workro-ship: merge_tree_mismatch\n"),
                             ("refused", "ship_refused: workro-ship: merge_tree_mismatch", 2))
        # Text after the reason is a detail, also when it is only a space.
        self.assertEqual(self.confirm("workro-ship: status_write_failed \n"),
                         ("refused", "ship_refused: workro-ship: status_write_failed", 1))


if __name__ == "__main__":
    unittest.main()
