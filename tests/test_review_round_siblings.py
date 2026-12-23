"""Finished blind reviews of an earlier writer round leave the seats of the present round open.

The rounds are replayed as ledger rows on the CLI harness of the two-seat tests. All fixtures are synthetic.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from tests import test_s9_last_resort_two_seat as two_seat
from workro import accept_remote, cli
from workro.ledger import Ledger

WRITER = "task-1-impl"
SEATS = {  # family: (lane, agent, model, account)
    "google": ("agy-local", "agy", "gemini-2.5-pro", "acct-agy-1"),
    "xai": ("cursor-local", "cursor", "grok-4.7", "acct-cursor-1"),
    "cursor": ("cursor-local", "cursor", "composer-1", "acct-cursor-2"),
    "anthropic": ("claude-local", "claude", "claude-sonnet-4-6", "acct-claude-1"),
    "openai": ("codex-local", "codex", "gpt-5.4", "acct-codex-1"),
}
REASONS = ("verify_failed", "review_rework", "new_delivery")


class ReviewRoundSiblingTests(unittest.TestCase):
    def setUp(self):
        self.h = two_seat.LastResortTwoSeatTests("test_a1_high_risk_blind_secondary_routes_to_last_resort_via_cli")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)

    def start(self, family="anthropic", *, allow_last_resort=False, **bundle):
        routing, lanes, self.snapshot = self.h._background_bundle(**bundle)
        self.state, self.config, self.handovers = self.h._new_case_dirs()
        if not allow_last_resort:
            routing = two_seat._strip_last_resort_routing(routing)
        self.h._write_configs(self.config, routing=routing, lanes=lanes)
        self.ledger = Ledger(self.state)
        self.round, self.family = 1, family
        lane, _, model, account = SEATS[family]
        self.h._seed_writer_done(self.state, self.config, self.handovers, writer_family=family,
                                 writer_model=model, writer_lane=lane, writer_account=account)
        self.deliver(self.writer_bound())

    def writer_bound(self):
        last = [ev for ev in self.ledger.read_events() if ev.get("node") == WRITER and ev["type"] == "receipt"][-1]
        return {key: last[key] for key in ("node", "attempt", "fence")}

    def deliver(self, bound):
        row = {**bound, "family": self.family, "model": SEATS[self.family][2], "repo": two_seat.REPO,
               "placement": "local", "sample_ref": f"ctx_writer_{self.round}"}
        self.ledger.append_many([
            {**row, "type": "submit", "status": "submitted", "state": "submitted"},
            {**row, "type": "receipt", "status": "completed", "state": "completed", "exit_code": 0,
             "commit": f"{self.round}" * 40}])

    def next_round(self, reason, family="openai"):
        """End the round for reason and record the next delivery of the writer."""
        bound = self.writer_bound()
        if reason != "new_delivery":
            self.ledger.append({**bound, "type": "reject", "reason": reason})
            code, rows, err = self.h._invoke(self.state, self.config, "next", extra_env={"WORKRO_NEXT_NODE": WRITER})
            self.assertEqual((code, rows[0].get("node")), (0, WRITER), (rows, err))
            bound = {key: rows[0][key] for key in bound}
        self.round, self.family = self.round + 1, family
        self.deliver(bound)

    def claim(self, role, suffix=""):
        return self.h._intake_plan_claim_review(
            self.state, self.config, self.handovers, role=role, writer_family=self.family,
            review_id=f"task-1-rev-attempt-{self.round}-{role}{suffix}")

    def seat(self, role, family, **kwargs):
        claim = self.claim(role)
        lane, agent, model, account = SEATS[family]
        self.h._seed_blind_seat(self.state, claim, lane=lane, agent=agent, family=family, model=model,
                                account=account, **kwargs)
        return claim

    def end(self, claim, **fields):
        submit = [ev for ev in self.ledger.read_events() if ev["type"] == "submit" and ev["node"] == claim["node"]][-1]
        self.ledger.append({**{key: submit[key] for key in ("node", "attempt", "fence", "family", "model", "sample_ref")},
                            "type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, **fields})

    def submit(self, claim, family, **fields):
        bound = {key: claim[key] for key in ("node", "attempt", "fence")}
        self.ledger.append({**bound, "type": "submit", "status": "submitted", "state": "submitted",
                            "repo": two_seat.REPO, "sample_ref": f"ctx_{claim['node']}", "family": family,
                            "model": SEATS[family][2], **fields})

    def route(self, claim, *, exhausted=()):
        snapshot = copy.deepcopy(self.snapshot)
        for account in snapshot["accounts"]:
            if account["family"] in exhausted:
                account.update(state="exhausted", windows={"5h": 0, "7d": 0})
        code, rows, err = self.h._route_cli(self.state, self.config, claim["node"], snapshot)
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["decision"]["family"]

    def detail(self, claim):
        return cli._scheduler_for(self.ledger.read_events(), self.ledger).review_exclusion(claim["node"], now=0)

    def third_round(self, reason, **bundle):
        """Writers anthropic and openai; round two was approved by google and xai."""
        self.start(**bundle)
        self.next_round("review_rework")
        self.seat("blind_primary", "google", last_resort=True)
        self.seat("blind_secondary", "xai")
        self.next_round(reason)

    def test_a_b_second_seat_of_round_three_is_routed_for_every_reason(self):
        for reason in REASONS:
            for exhausted, expected in (((), {"google", "xai"}), (("google",), {"xai"}), (("xai",), {"google"})):
                with self.subTest(reason=reason, exhausted=exhausted):
                    self.third_round(reason)
                    self.seat("blind_primary", "cursor", with_receipt=False)
                    second = self.claim("blind_secondary")
                    self.assertIn(self.route(second, exhausted=exhausted), expected)

    def test_finished_seat_leaves_no_family_account_or_last_resort(self):
        for reason in REASONS:
            with self.subTest(reason=reason):
                self.third_round(reason)
                detail = self.detail(self.claim("blind_primary"))
                self.assertEqual(
                    (detail["excluded"], detail["live_sibling"], detail["sibling_last_resort"], detail["sibling_accounts"]),
                    ({"anthropic", "openai"}, False, False, frozenset()))

    def test_c_seats_of_one_round_never_share_a_family(self):
        roles = ("blind_primary", "blind_secondary")
        for first, second in (roles, roles[::-1]):
            with self.subTest(first=first):
                self.third_round("verify_failed")
                claims = {role: self.claim(role) for role in roles}
                families = {role: self.route(claims[role]) for role in (first, second)}
                self.assertEqual(set(families.values()), {"google", "xai"})
                self.ledger.append({"type": "reject", "reason": "invalid_verdict",
                                    **{key: claims[first][key] for key in ("node", "attempt", "fence")}})
                retry = self.claim(first, "-verdict-retry")
                self.assertIn(families[second], self.detail(retry)["excluded"])
                self.assertEqual(self.route(retry), families[first])

    def test_d_unfinished_earlier_seat_keeps_its_family_until_its_receipt(self):
        for reason in REASONS:
            for unknown in (False, True):
                with self.subTest(reason=reason, unknown=unknown):
                    self.start()
                    self.next_round("review_rework")
                    self.seat("blind_primary", "google")
                    old = self.seat("blind_secondary", "xai", last_resort=True, with_receipt=False, with_submit=True)
                    if unknown:
                        self.ledger.append({"type": "unknown_submitted", "state": "unknown_submitted",
                                            "status": "needs_you", "reason": "lost_reply",
                                            **{key: old[key] for key in ("node", "attempt", "fence")}})
                        self.end(old, status="unknown", state="unknown", exit_code=1)
                    self.next_round(reason)
                    claim = self.claim("blind_primary")
                    detail = self.detail(claim)
                    self.assertEqual(detail["excluded"], {"anthropic", "openai", "xai"})
                    self.assertEqual(detail["sibling_accounts"], {"acct-cursor-1"})
                    self.assertEqual((detail["live_sibling"], detail["sibling_last_resort"],
                                      detail["required_reviewer_families"]), (False, False, 2))
                    self.end(old)
                    self.assertEqual(self.detail(claim)["excluded"], {"anthropic", "openai"})

    def test_old_submit_does_not_unlock_a_single_last_resort(self):
        self.start("openai", allow_last_resort=True)
        self.seat("blind_primary", "google")
        self.seat("blind_secondary", "xai", with_receipt=False, with_submit=True)
        self.next_round("review_rework")
        target = self.claim("blind_primary")
        for account in self.snapshot["accounts"]:
            if account["lane"] != "claude":
                account.update(state="exhausted", windows={"5h": 0, "7d": 0})
        code, rows, err = self.h._route_cli(self.state, self.config, target["node"], self.snapshot)
        self.assertEqual((code, rows[0].get("reason")), (1, "no_legal_candidate"), (rows, err))

    def test_rework_preserves_unverifiable_pending_seats(self):
        for unknown in (True, False):
            with self.subTest(unknown=unknown):
                self.start("openai")
                old, target = self.claim("blind_secondary"), self.claim("blind_primary")
                bound = {key: old[key] for key in ("node", "attempt", "fence")}
                if unknown:
                    self.ledger.append({**bound, "type": "unknown_submitted", "state": "unknown_submitted",
                                        "sample_ref": "ctx_pending"})
                else:
                    self.submit(old, "xai", model=SEATS["openai"][2])
                self.next_round("review_rework")
                terminal = {**bound, "type": "receipt", "status": "completed", "exit_code": 0}
                self.ledger.append({**terminal, "sample_ref": "ctx_other"})
                code, rows, err = self.h._route_cli(self.state, self.config, target["node"], self.snapshot)
                self.assertEqual((code, rows[0].get("reason")), (1, "unverifiable_sibling_family"), (rows, err))
                if unknown:
                    self.ledger.append({**terminal, "sample_ref": "ctx_pending"})
                else:
                    self.end(old)
                self.assertEqual(self.route(target), "google")

    def test_failed_cleanup_keeps_the_submitted_family_until_a_bound_terminal(self):
        self.start("openai")
        old = self.seat("blind_primary", "google", with_receipt=False, with_submit=True)
        self.end(old, status="failed", state="failed", exit_code=1)
        failed = self.ledger.read_events()[-1]
        bound = {key: failed[key] for key in ("node", "attempt", "fence", "sample_ref")}
        self.ledger.append_many([{**bound, "type": "worker_release", "status": "release_failed"},
                                 {**bound, "type": "unknown_submitted", "state": "unknown_submitted"}])
        self.next_round("review_rework")
        target = self.claim("blind_secondary")
        self.end(old, sample_ref="ctx_other")
        detail = self.detail(target)
        self.assertEqual(detail["excluded"], {"openai", "google"})
        self.assertEqual(detail["sibling_accounts"], {SEATS["google"][3]})
        self.end(old)
        self.assertEqual(self.route(target), "google")

    def test_routing_only_unknown_marker_leaves_next_round_open(self):
        for form in ("next_attempt_cli", "same_attempt", "pre_submit_route"):
            for reason in REASONS:
                with self.subTest(form=form, reason=reason):
                    self.start("openai")
                    old = self.claim("blind_primary")
                    self.assertEqual(self.route(old), "google")
                    lane = SEATS["google"][0]
                    self.submit(old, "google", node_type="review", lane=lane, placement="local")
                    self.end(old, node_type="review", lane=lane, placement="local",
                             status="failed", state="failed", exit_code=1)
                    if form == "next_attempt_cli":
                        code, rows, err = self.h._invoke(
                            self.state, self.config, "next", extra_env={"WORKRO_NEXT_NODE": old["node"]})
                        self.assertEqual((code, rows[0].get("node"), rows[0].get("attempt")),
                                         (0, old["node"], old["attempt"] + 1), (rows, err))
                        r_code, r_rows, _ = self.h._route_cli(self.state, self.config, old["node"], self.snapshot)
                        self.assertEqual((r_code, r_rows[0].get("status"), r_rows[0].get("reason")),
                                         (1, "needs_human", "needs_human: no_eligible_review_lane"), r_rows)
                    else:
                        marker_claim = old
                        if form == "pre_submit_route":
                            code, rows, err = self.h._invoke(
                                self.state, self.config, "next", extra_env={"WORKRO_NEXT_NODE": old["node"]})
                            self.assertEqual((code, rows[0].get("node")), (0, old["node"]), (rows, err))
                            marker_claim = rows[0]
                            self.h._seed_primary_route_event(self.state, marker_claim)
                        self.ledger.append({
                            "type": "unknown_submitted", "node": marker_claim["node"], "node_type": "review",
                            "state": "unknown_submitted", "status": "needs_you",
                            "reason": "needs_human: no_eligible_review_lane",
                            "attempt": marker_claim["attempt"], "fence": marker_claim["fence"],
                        })
                    self.next_round(reason, "openai")
                    target = self.claim("blind_secondary")
                    detail = self.detail(target)
                    self.assertEqual(
                        (detail["excluded"], detail["live_sibling"], detail["sibling_last_resort"],
                         detail["sibling_accounts"]),
                        ({"openai"}, False, False, frozenset()))
                    self.assertEqual(self.route(target), "google")

    def test_claim_before_delivery_routes_against_the_new_revision(self):
        for pinned in (False, True):
            with self.subTest(pinned=pinned):
                self.start("openai")
                first = self.claim("blind_primary")
                self.next_round("new_delivery")
                family = self.route(first)
                second = self.claim("blind_secondary")
                self.assertTrue(self.detail(second)["live_sibling"])
                self.submit(first, family, **({"commit": "2" * 40} if pinned else {}))
                self.end(first)
                self.assertNotEqual(self.route(second), family)

    def test_delayed_submit_for_old_tip_does_not_fill_the_new_seat(self):
        self.start("openai")
        first = self.claim("blind_primary")
        family = self.route(first)
        self.next_round("new_delivery")
        self.submit(first, family, commit="1" * 40)
        target = self.claim("blind_secondary")
        detail = self.detail(target)
        self.assertFalse(detail["live_sibling"])
        self.assertIn(family, detail["excluded"])
        self.end(first)
        self.assertEqual(self.route(target), family)

    def test_seat_that_ended_after_unknown_still_excludes_in_its_own_round(self):
        self.start("openai")
        first = self.seat("blind_primary", "xai", with_receipt=False, with_submit=True)
        self.ledger.append({"type": "unknown_submitted", "state": "unknown_submitted", "status": "needs_you",
                            "reason": "lost_reply", **{key: first[key] for key in ("node", "attempt", "fence")}})
        self.end(first)
        self.assertEqual(self.detail(self.claim("blind_secondary"))["excluded"], {"openai", "xai"})

    def test_e_writers_of_three_rounds_review_only_when_no_free_family_is_left(self):
        self.start(include_normal_openai=True)
        self.next_round("verify_failed", "openai")
        self.next_round("review_rework", "xai")
        first, second = self.claim("blind_primary"), self.claim("blind_secondary")
        detail = self.detail(first)
        self.assertEqual((detail["excluded"], detail["eligible"]), ({"anthropic", "openai", "xai"}, {"google", "cursor"}))
        self.assertEqual(self.route(first), "google")
        # No lane serves the last free family, so the present order opens an earlier writer, never the latest one.
        self.assertEqual(self.route(second), "openai")

    def test_f_approvals_of_two_rounds_do_not_add_up(self):
        self.start()
        self.next_round("review_rework")

        def approve(role, family):
            claim = self.seat(role, family, with_receipt=False, with_submit=True)
            node, tip = claim["node"], f"{self.round}" * 40
            path = Path(self.state, "verdicts", node, node, "attempt-1.verdict.json")
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"repo": two_seat.REPO, "base": two_seat.BASE_SHA, "tip": tip,
                                        "diff_sha256": f"{self.round}" * 64, "verdict": "approve"}), encoding="utf-8")
            submit = [ev for ev in self.ledger.read_events() if ev["type"] == "submit" and ev["node"] == node][-1]
            self.ledger.append({**submit, "repo": two_seat.REPO})
            self.end(claim, report_path=str(path.relative_to(self.state)))

        def proof():
            reviews, error = accept_remote._proving_remote_reviews(
                self.ledger, self.ledger.read_events(), node=WRITER, repo=two_seat.REPO,
                base=two_seat.BASE_SHA, tip="3" * 40, diff="3" * 64)
            return len(reviews), error

        approve("blind_secondary", "xai")
        self.next_round("verify_failed")
        approve("blind_primary", "google")
        approve("security", "cursor")
        self.assertEqual(proof(), (0, "insufficient_high_risk_reviews"))
        approve("blind_secondary", "xai")
        self.assertEqual(proof(), (3, None))


if __name__ == "__main__":
    unittest.main()
