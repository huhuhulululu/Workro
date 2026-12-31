"""Exercise the ship command with synthetic engine evidence and stubbed processes."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_accept_exec import _seed_review_split
from workro import accept_core, accept_remote, accept_store, ship
from workro.ledger import Ledger


from tests._helpers_ship import (
    BASE,
    BATCH,
    CHANGE,
    COMMAND,
    Clock,
    DIFF,
    DIGEST,
    HEAD,
    INTERMEDIATE,
    Interrupted,
    MAIN,
    OTHER,
    OUTSIDE,
    QUEUED,
    REPO,
    REVIEWERS,
    ROOT,
    RUN,
    SQUASH,
    STACK_BASE,
    ShipTestBase,
    TREE,
)


class ShipTest(ShipTestBase):
    def test_s1_stale_tip(self):
        self.change_verdict(self.task, tip=OTHER)
        self.refuse("verdict_tip_mismatch", preflight=True)

    def test_s1_stale_base(self):
        self.change_verdict(self.task, base=OTHER)
        self.refuse("verdict_base_mismatch", preflight=True)

    def test_s1_target_base_not_in_main(self):
        self.task = self.evidence(7, HEAD, "high", base=STACK_BASE)
        self.ancestry.add((STACK_BASE, HEAD))
        self.refuse("task_base_not_in_main", preflight=True)

    def test_s1_queued_base_not_in_main(self):
        self.queued = self.evidence(6, QUEUED, "normal", base=STACK_BASE)
        self.ancestry.add((STACK_BASE, QUEUED))
        self.gate_tree = BATCH
        self.refuse("task_base_not_in_main", preflight=True, queue=True)

    def test_s1_base_not_in_recorded_main_does_not_write(self):
        self.task = self.evidence(7, HEAD, "high", base=STACK_BASE)
        self.ancestry.update({(STACK_BASE, HEAD), (STACK_BASE, MAIN)})
        self.merge_bases[MAIN, HEAD] = STACK_BASE
        self.interrupt_at("gate")
        # Simulate a pre-existing journal that accepted a stacked base.
        self.ancestry.remove((STACK_BASE, MAIN))
        before = self.calls[:]
        state = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                result = self.invoke(check_only=check_only)
                self.assertEqual(result.returncode, 1)
                self.assertIn("task_base_not_in_main", result.stderr)
                self.assertEqual(self.calls, before)
        self.assertEqual({path: path.read_bytes() for path in state}, state)

    def test_s1_target_merge_base_mismatch_after_revert(self):
        base, main, head = self.revert_main_outside_scope()
        self.set_real_binding(base, main, head)
        self.refuse("task_merge_base_mismatch", preflight=True)

    def test_s1_queued_merge_base_mismatch_after_revert(self):
        base, main, queued = self.revert_main_outside_scope()
        self.git_command("checkout", "--detach", base)
        head = self.git_change("src/target.py", "independent change\n", "target change")
        self.set_real_binding(base, main, head, queued=queued)
        self.task["allowed_files"] = ["src/target.py"]
        self.refuse("task_merge_base_mismatch", preflight=True, queue=True)

    def test_s1_criss_cross_has_multiple_merge_bases(self):
        base = self.init_real_git()
        tree = self.git_command("rev-parse", f"{base}^{{tree}}").decode().strip()
        left, right = (self.git_command("commit-tree", tree, "-p", base, "-m", label).decode().strip()
                       for label in ("left", "right"))
        main = self.git_merge_commit(tree, left, right)
        self.git_command("checkout", "--detach", self.git_merge_commit(tree, right, left))
        head = self.git_change(CHANGE, "reviewed change\n", "task change")
        self.assertCountEqual(self.git_command("merge-base", "--all", main, head).decode().splitlines(), [left, right])
        self.set_real_binding(base, main, head)
        self.refuse("task_merge_base_mismatch", preflight=True)

    def test_s1_task_base_not_ancestor(self):
        self.ancestry.remove((BASE, HEAD))
        self.refuse("task_base_not_ancestor", preflight=True)

    def test_s1_head_already_in_main(self):
        self.ancestry.add((HEAD, MAIN))
        self.refuse("head_already_in_main", preflight=True)

    def test_s1_high_risk_on_writer_accept(self):
        self.task["risk"] = "normal"
        self.refuse("risk_mismatch", preflight=True)

    def test_s1_high_risk_on_writer_submit_with_remote_accept(self):
        self.task = self.evidence(7, HEAD, "normal")
        ledger = Ledger(self.task["engine_state_dir"])
        writer = dict(node="writer", node_type="implement", repo=REPO, attempt=1, fence=1)
        ledger.append_many([
            dict(writer, type="submit", status="submitted", risk="high", sha=BASE),
            dict(writer, type="receipt", status="completed", commit=HEAD, family="openai", model="gpt-synthetic"),
        ])
        accepted = accept_remote.record_remote_accept_decision(
            ledger, node="writer", repo=REPO, attempt=1, fence=1, timestamp=1,
            result=accept_remote.RemoteAcceptResult(True, "ok", dict(
                base_sha=BASE, tip_sha=HEAD, diff_sha256=DIGEST, changed_files=1)))
        self.assertIsNotNone(accepted)
        self.assertNotIn("risk", accepted)
        self.refuse("risk_mismatch", preflight=True)

    def test_s1_diff(self):
        self.change_verdict(self.task, diff_sha256="a" * 64)
        self.refuse("diff_hash_mismatch", preflight=True)

    def test_s1_reject(self):
        self.change_verdict(self.task, verdict="reject")
        self.refuse("verdict_not_approve", preflight=True)

    def test_s1_high_requires_three_families(self):
        self.task["verdicts"].pop()
        self.refuse("insufficient_families", preflight=True)

    def test_s1_repeated_review_does_not_supply_a_family(self):
        self.task["verdicts"][1] = self.task["verdicts"][0]
        self.refuse("insufficient_families", preflight=True)

    def test_s1_writer_family_is_excluded(self):
        ledger = Ledger(self.task["engine_state_dir"])
        ledger.append({**ledger.read_events()[0], "family": "google", "model": "gemini-synthetic"})
        self.refuse("insufficient_families", preflight=True)

    def test_s1_revoked_ledger_accept(self):
        ledger = Ledger(self.task["engine_state_dir"])
        ledger.append({**ledger.read_events()[-1], "type": "reject", "status": "rejected"})
        self.refuse("review_proof_mismatch", preflight=True)

    def test_s1_files(self):
        self.paths.append("src/other.py")
        self.refuse("out_of_scope_file", preflight=True)

    def test_s1_blind(self):
        self.blind = "failure"
        self.refuse("blind_not_success", preflight=True)

    def test_s1_head_moved(self):
        self.prs[7] = OTHER
        self.refuse("pr_head_mismatch", preflight=True)

    def test_s1_queued_closed_or_stale(self):
        for head in (None, OTHER):
            with self.subTest(head=head):
                self.prs[6] = head
                self.refuse("queued_head_not_open", preflight=True, queue=True)

    def test_s1_queued_own_verdict(self):
        self.change_verdict(self.queued, tip=HEAD)
        self.refuse("verdict_tip_mismatch", preflight=True, queue=True)

    def test_s1_landed_head_does_not_undo_a_later_change(self):
        self.landed(reset="original\n")()
        self.merge_result = "open"
        self.assert_landed(check_only=True)
        self.assert_landed()
        self.assertEqual(self.calls, [])
        # Without the read, the same call merges a tree that takes the later change of main back.
        base, head = self.task["base_sha"], self.task["head"]
        self.set_real_binding(base, self.main, head)
        with patch.object(ship, "find_landing", return_value=None):
            self.invoke()
        self.assertEqual(self.merges, [["7", head, "--run", str(RUN)]])
        self.assertEqual(self.git_command("show", f"{self.main}:{CHANGE}"), b"original\n")
        self.assertEqual(self.git_command("show", f"{self.gate_tree}:{CHANGE}"), b"reviewed change\n")

    def test_s7_head_lands_while_the_gate_runs(self):
        self.on_comment = self.landed()
        self.assert_landed()
        self.assertEqual(self.calls, ["pending", "dispatch", "comment"])

    def test_s7_head_that_landed_during_the_gate_gets_no_comment(self):
        land, gh = self.landed(), self.gh

        def lands_with_the_gate(args, payload):
            if args[:2] == ["run", "download"]:
                land()
            return gh(args, payload)

        self.gh = lands_with_the_gate
        self.assert_landed()
        self.assertEqual((self.calls, self.comments), (["pending", "dispatch"], []))

    def test_stop_during_the_gate_ends_before_the_merge(self):
        stop, gh = Path(self.task["engine_state_dir"]).parent / "stop", self.gh

        def stopped_with_the_gate(args, payload):
            if args[:2] == ["run", "download"] and not stop.exists():
                stop.touch()
            return gh(args, payload)

        self.gh = stopped_with_the_gate
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr.splitlines()[-1]), (1, "workro-ship: stop_requested"))
        self.assertEqual((self.merges, self.statuses[-1]["description"]), ([], "stop_requested"))
        self.success()
        self.assertEqual((len(self.merges), len(self.dispatches)), (1, 1))

    def test_s1_queued_head_has_landed(self):
        land = self.landed()
        head, self.prs[6] = self.task["head"], self.task["head"]
        self.queued = dict(self.task, pr=6)
        self.task, self.prs[7] = self.evidence(7, OTHER, "high"), OTHER
        land(head)
        self.assert_landed(queue=True)
        self.assertEqual(self.calls, [])

    def test_s1_landing_without_an_answer_merges_nothing(self):
        self.landed(tree="4b825dc642cb6eb9a060e54bf8d69288fbee4904")()
        result = self.invoke()
        self.assertEqual((result.returncode, result.stderr), (1, "workro-ship: landing_unverified squash_mismatch\n"))
        self.assertEqual(self.calls, [])

    def test_s2_resume_after_dispatch(self):
        self.interrupt_at("gate")
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(RUN)]])

    def test_s2_ambiguous_dispatch_does_not_redispatch(self):
        self.interrupt_at("dispatch")
        self.refuse("dispatch_unconfirmed")
        self.assertEqual(len(self.dispatches), 1)

    def test_s2_resume_from_durable_dispatch_receipt(self):
        from workro.ship import Journal

        save = Journal.save

        def interrupted_after_receipt(journal, **values):
            if values.get("phase") == "gating":
                raise Interrupted()
            save(journal, **values)

        with patch.object(Journal, "save", interrupted_after_receipt), self.assertRaises(Interrupted):
            self.invoke()
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(len(self.merges), 1)

    def test_s2_recorded_main(self):
        self.interrupt_at("gate")
        self.main = self.parent = OTHER
        self.merge_bases[OTHER, HEAD] = BASE
        gh, second = self.gh, RUN + 1

        def rebound_gate(args, payload):
            if args[:3] == ["run", "download", str(second)]:
                return gh([*args[:2], str(RUN), *args[3:]], payload)
            if args[0] == "api" and args[1] == f"repos/{REPO}/actions/workflows/merge-gate.yml/dispatches":
                gh(args, payload)
                return {"workflow_run_id": second}
            if args[0] == "api" and args[1] == f"repos/{REPO}/actions/runs/{second}":
                return dict(self.run, id=second, head_sha=OTHER)
            return gh(args, payload)

        self.gh = rebound_gate
        self.success()
        self.assertEqual(self.dispatches, [{"base_sha": base, "head_shas": HEAD} for base in (MAIN, OTHER)])
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(second)]])

    def test_s2_recorded_heads(self):
        self.interrupt_at("gate")
        self.refuse("heads_mismatch", queue=True)
        self.assertEqual(len(self.dispatches), 1)

    def test_s2_recorded_tree(self):
        self.corrupt_record("tree", OTHER)
        self.refuse("tree_mismatch")
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.merges, [])

    def test_s2_recorded_pr(self):
        self.corrupt_record("pr", 9)
        self.refuse("pr_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_recorded_run_id(self):
        self.corrupt_record("run_id", 722)
        self.refuse("run_binding_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_other_pr_dispatch_id_replayed(self):
        self.interrupt_at("gate")
        self.task = self.evidence(8, OTHER, "normal")
        self.prs[8] = OTHER
        self.refuse("run_id_reused")
        self.assertEqual(self.merges, [])

    def test_s2_hosted_run_wrong_main(self):
        self.run["head_sha"] = OTHER
        self.refuse("run_binding_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_hosted_tree_mismatch(self):
        self.gate_tree = OTHER
        self.refuse("gate_tree_mismatch")
        self.assertEqual(self.merges, [])

    def test_s3_red_gate(self):
        self.run["conclusion"] = "failure"
        self.refuse("gate_failed")
        self.assertEqual(self.merges, [])

    def test_s3_red_required_check(self):
        self.checks[1]["conclusion"] = "FAILURE"
        self.refuse("required_check_failed")
        self.assertEqual(self.merges, [])

    def test_s3_automatic_merge_is_refused(self):
        self.automatic_merge = True
        check = self.invoke(check_only=True)
        self.assertEqual(check.returncode, 1)
        self.assertIn("automatic_merge_enabled", check.stderr)
        self.assertEqual(self.calls, [])
        self.refuse("automatic_merge_enabled")
        self.assertEqual(self.merges, [])

    def test_s3_ship_status_cannot_be_a_prerequisite(self):
        self.checks.append({"__typename": "StatusContext", "context": "workro/ship",
                            "isRequired": True, "state": "PENDING"})
        self.refuse("ship_status_required_before_merge")
        self.assertEqual(self.merges, [])

    def test_s4_order_and_exactly_once(self):
        self.gate_tree = BATCH
        self.success(queue=True)
        self.assertEqual(self.dispatches, [{"base_sha": MAIN, "head_shas": f"{QUEUED} {HEAD}"}])
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(RUN), QUEUED]])
        self.assertEqual(len(self.comments), 1)
        self.assertIn("model=gemini-synthetic", self.comments[0]["body"])
        self.assertEqual(self.calls, ["pending", "dispatch", "comment", "merge", "MERGED", "tree", "success"])

    def test_s5_mail(self):
        mail = self.success(task_file=True)
        for text in (f"gate_run={RUN}", f"merge_commit={SQUASH}", f"tree={TREE}",
                     "test (ubuntu-latest, py3.9) 17s", "test (ubuntu-latest, py3.12) 23s"):
            self.assertIn(text, mail)
        for family, model in REVIEWERS:
            line = f"family={family} range={BASE}..{HEAD} diff={DIGEST} verdict=review-{family}.json model={model}"
            self.assertIn(line, mail)
            self.assertIn(line, self.comments[0]["body"])
        path, = self.state.rglob("*.mail")
        self.assertEqual(path.read_text(encoding="utf-8"), mail)
        self.assertNotIn(str(self.root), mail)

    def test_s6_failed_merge(self):
        self.merge_result = "failed"
        self.refuse("merge_failed")

    def test_s6_late_merge_holds_lock_until_verified(self):
        clock = self.lost_answer()
        self.merge_output = b"merge-pr: squash merge outcome unknown for PR 7; inspect main and PR merge status\n"
        gh = self.gh

        def late_merge(args, payload):
            if self.merges and args[1] == f"repos/{REPO}/pulls/7" and clock.now == 14 and not self.merged:
                self.assertIn("ship_busy", self.invoke().stderr)
                self.merged, self.main = True, SQUASH
            return gh(args, payload)

        self.gh = late_merge
        self.assertIn(f"merge_commit={SQUASH}", self.success(poll_interval=7))
        self.assertEqual((clock.pauses, len(self.merges), self.calls.count("tree")), ([7, 7], 1, 1))

    def test_s6_only_known_refusal_skips_wait(self):
        clock = self.lost_answer()
        for code, output, wait in (
            (9, b"merge-pr: cannot read review threads\n", 0),
            (1, b"gh failed", 120), (9, b"", 120), (None, b"", 120),
            (9, b"merge-pr: PR #7 tier=high reason=caller\n", 120),
            (9, b"merge-pr: unknown reason\n", 120),
            (9, b"merge-pr: cannot verify resulting squash for PR 7; inspect main and PR merge status\n", 120),
            (9, f"merge-pr: PR 7 was merged, but squash {SQUASH} does not match the gated parent/tree; inspect main\n".encode(), 120),
        ):
            with self.subTest(code=code, output=output):
                self.merge_exit, self.merge_output = code, output
                start = clock.now
                self.refuse("merge_failed", poll_interval=7)
                record, = self.state.rglob(f"ship-{HEAD}.json")
                self.assertEqual((clock.now - start, json.loads(record.read_bytes())["phase"]), (wait, "commented"))
        self.assertEqual((len(self.merges), len(self.dispatches)), (8, 1))

    def test_s6_merge_pre_request_stderr_and_page_limit_skips_wait(self):
        clock = self.lost_answer()
        page_limit = (
            b"merge-pr: statuses_page_limit_exceeded: PR #7 head "
            + HEAD.encode()
            + b" exceeds page limit\n"
        )
        tier_line = b"merge-pr: PR #7 tier=high reason=caller\n"
        for code, output, err, wait in (
            (9, page_limit, b"", 0),
            (9, b"", b"merge-pr: missing scripts/lib/deploy_gate.py\n", 0),
            (9, b"", b"merge-pr: cannot load scripts/lib/deploy_gate.py\n", 0),
            (9, tier_line, b"merge-pr: missing scripts/lib/deploy_gate.py\n", 120),
            (9, b"", b"merge-pr: unknown reason\n", 120),
        ):
            with self.subTest(output=output, err=err):
                self.merge_exit, self.merge_output, self.merge_stderr = code, output, err
                start = clock.now
                self.refuse("merge_failed", poll_interval=7)
                record, = self.state.rglob(f"ship-{HEAD}.json")
                self.assertEqual((clock.now - start, json.loads(record.read_bytes())["phase"]), (wait, "commented"))

    def test_s6_failed_last_read_blocks_until_other_pr_finds_squash(self):
        clock = self.lost_answer()
        original = self.task
        gh = self.gh

        def failed_read(args, payload):
            if clock.now >= 120 and args[1] == f"repos/{REPO}/pulls/7":
                return b""
            return gh(args, payload)

        with patch.object(self, "gh", failed_read):
            self.refuse("merge_unknown", poll_interval=7)
            marker, = self.state.rglob(ship.MERGE_UNKNOWN_FILE)
            pending = json.loads(marker.read_bytes())
            self.assertEqual((pending["pr"], pending["head"], pending["main"]), (7, HEAD, MAIN))
            self.assertGreater(pending["time"], 0)
            self.other_pr()
            self.assertEqual(
                self.invoke(poll_interval=7).stderr.splitlines()[-2:],
                ["workro-ship: merge_unknown_waits_for #7", "workro-ship: merge_unknown"],
            )
            self.assertEqual((clock.now, len(self.dispatches), len(self.merges)), (240, 1, 1))

        self.merged, self.main = True, SQUASH
        self.ancestry.add((BASE, SQUASH))
        self.merge_bases[SQUASH, OTHER] = BASE
        before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
        with patch.object(self, "task", original):
            self.assertEqual(self.success(check_only=True), "already_merged\n")
        self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})
        start = len(self.calls)
        self.interrupt_at("dispatch")
        self.assertFalse(marker.exists())
        self.assertLess(self.calls.index("tree", start), self.calls.index("dispatch", start))
        self.assertEqual((self.dispatches[-1]["base_sha"], len(self.merges)), (SQUASH, 1))

    def test_s6_interrupted_merge_blocks_other_pr_on_moved_main(self):
        self.interrupt_at("merge")
        self.other_pr()
        self.main = SQUASH
        self.assertIn("merge_unknown", self.invoke().stderr)
        marker, = self.state.rglob(ship.MERGE_UNKNOWN_FILE)
        self.merged, self.parent = True, OTHER
        self.assertIn("merge_parent_mismatch", self.invoke().stderr)
        self.assertFalse(marker.exists())
        self.assertEqual((len(self.dispatches), len(self.merges)), (1, 1))

    def test_s6_unreadable_pending_merge_stops_before_hosted_reads(self):
        self.interrupt_at("merge")
        self.other_pr()
        record, = self.state.rglob(f"ship-{HEAD}.json")
        marker = record.parent / ship.MERGE_UNKNOWN_FILE
        for content in (b"{", b"{}", b'{"head":"invalid","pr":7,"time":1}'):
            marker.write_bytes(content)
            reads = len(self.gh_requests)
            self.assertIn(f"merge_unknown {marker.name}", self.invoke().stderr)
            self.assertEqual((marker.read_bytes(), len(self.gh_requests)), (content, reads))
        self.assertEqual((len(self.dispatches), len(self.merges)), (1, 1))

    def test_s6_open_after_merge(self):
        self.merge_result = "open"
        self.refuse("merge_unverified")

    def test_s6_wrong_merge_tree(self):
        self.merged_tree = OTHER
        self.refuse("merge_tree_mismatch")

    def test_s6_wrong_merge_parent(self):
        self.parent = OTHER
        self.refuse("merge_parent_mismatch")

    def test_s6_interrupted_after_pending_with_closed_pr(self):
        self.interrupt_at("gate")
        self.prs[7] = None
        self.refuse("pr_not_open")
        self.assertEqual(self.merges, [])

    def test_s6_interrupted_after_comment(self):
        self.interrupt_at("comment")
        self.success()
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(len(self.dispatches), 1)

    def test_s6_interrupted_merge_still_open(self):
        self.interrupt_at("merge")
        self.success()
        self.assertEqual((len(self.merges), len(self.dispatches), len(self.comments)), (2, 1, 1))

    def test_s6_interrupted_after_merge(self):
        self.interrupt_at("after_merge")
        mail = self.success()
        self.assertEqual(mail, self.success())
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.calls.count("success"), 1)

    def test_s6_repeats_on_a_merged_pull_request_start_nothing(self):
        for point in ("dispatch", "gate", "comment"):
            for main in (MAIN, SQUASH):
                with self.subTest(point=point, main=main):
                    self.setUp()  # Each case has its own record.
                    self.interrupt_at(point)
                    self.merged, self.main = True, main
                    self.ancestry.add((BASE, SQUASH))
                    self.merge_bases[SQUASH, HEAD] = BASE
                    for _ in range(3):
                        result = self.invoke()
                        self.assertEqual(result.returncode, 1, result.stdout)
                        self.assertRegex(result.stderr.splitlines()[-1],
                                         "^workro-ship: (pr_not_open|dispatch_unconfirmed)( |$)")
                    self.assertEqual((len(self.dispatches), self.merges), (1, []))

    def test_s7_main_moves(self):
        self.on_comment = lambda: setattr(self, "main", OTHER)
        self.refuse("main_moved")
        self.assertEqual(self.merges, [])

    def test_s7_head_moves(self):
        self.on_comment = lambda: self.prs.update({7: OTHER})
        self.refuse("pr_head_mismatch")
        self.assertEqual(self.merges, [])

    def test_s7_concurrent_invocation(self):
        def contender():
            before = len(self.gh_requests)
            result = self.invoke()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ship_busy", result.stderr)
            self.assertEqual(self.gh_requests[before:], [])

        self.on_comment = contender
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.calls.count("failure"), 0)

    def test_s7_taken_lock_costs_no_hosted_call_and_no_descriptor(self):
        directory = self.state / accept_core._canonical_sha256(REPO.lower())
        directory.mkdir(parents=True)
        # The name of the main lock needs the read of main. A call that may merge looks for an open batch before it.
        for name, reads in (("repo.lock", 0), (f"main-{MAIN}.lock", 1)):
            with self.subTest(name=name), (directory / name).open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX)
                files = set(directory.iterdir())
                descriptors = len(os.listdir("/dev/fd"))
                for check_only in (True, False):
                    self.gh_requests.clear()
                    with patch.object(self, "git", side_effect=AssertionError("git was called")):
                        result = self.invoke(check_only=check_only)
                    self.assertEqual((result.returncode, result.stderr), (1, "workro-ship: ship_busy\n"))
                    self.assertEqual(len(self.gh_requests), reads and reads + (not check_only))
                    self.assertEqual(len(os.listdir("/dev/fd")), descriptors)
                    if check_only:
                        self.assertEqual(set(directory.iterdir()), files)
        self.assertEqual(self.calls, [])
        self.success()

    def test_s7_locks_are_free_before_the_report_is_printed(self):
        directory = self.state / accept_core._canonical_sha256(REPO.lower())

        def blocked(*args, **kwargs):
            if "file" in kwargs:
                return print(*args, **kwargs)
            with ship.ship_lock(directory, MAIN, readonly=False):
                raise BlockingIOError

        with patch.object(ship, "print", side_effect=blocked, create=True):
            result = self.invoke()
        self.assertEqual((result.returncode, result.stderr.splitlines()[-1]), (1, "workro-ship: ship_unverified"))
        self.assertEqual((len(self.merges), self.calls.count("failure")), (1, 0))

    def test_s7_invalid_state_is_refused_before_a_taken_lock(self):
        target = self.root / "elsewhere"
        target.mkdir()
        self.state.mkdir()
        (self.state / accept_core._canonical_sha256(REPO.lower())).symlink_to(target)
        with (target / "repo.lock").open("w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            self.assertIn("invalid_ship_state", self.invoke().stderr)
        self.assertEqual(self.gh_requests, [])

    def test_s8_check_only_would_merge(self):
        self.assertEqual(self.success(check_only=True), "would_merge\n")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.state.exists())

    def test_s8_check_only_checks_recorded_gate(self):
        self.interrupt_at("gate")
        calls = self.calls[:]
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(self.success(check_only=True), "would_merge\n")
        self.gate_tree = OTHER
        result = self.invoke(check_only=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("gate_tree_mismatch", result.stderr)
        self.assertEqual(self.calls, calls)
        self.assertEqual({path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}, before)
