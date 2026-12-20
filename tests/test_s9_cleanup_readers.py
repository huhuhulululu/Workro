"""A verified cleanup settles only its own unknown marker in the ledger."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from workro import accept, cli, dispatch, exec_local_config, exec_local_support
from workro import orca_remote, remote_dispatch, scheduler_graph, slot_hold
from workro.ledger import Ledger


class CleanupReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.node = "writer"
        self.claim = dict(type="claim", node=self.node, graph=self.node, attempt=1, fence=1)
        local = dict(
            node=self.node, node_type="implement", graph=self.node, feature=self.node,
            attempt=1, fence=1, sample_ref="ctx_local", placement="local_orca_worker",
            agent="codex", model="gpt-5.4", family="openai", effort="high", account="fixture",
            repo="example/project", sha="a" * 40,
        )
        self.submit = dict(local, type="submit", state="submitted", status="submitted", timestamp=1)
        self.receipt = dict(local, type="receipt", state="completed", status="completed",
                            exit_code=0, commit="b" * 40, timestamp=2)
        failed = dict(local, type="worker_release", status="release_failed", timestamp=3)
        self.unknown = dict(local, type="unknown_submitted", status="unknown_submitted", timestamp=4)
        self.proof = dict(local, type="worker_release", status="stopped_and_released",
                          command="proof:orca_worker_show", timestamp=5)
        self.prefix = [dict(type="graph_accepted", node="review", writer_node_id=self.node),
                       self.claim, self.submit]
        self.cleanup = self.prefix + [self.receipt, failed, self.unknown, self.proof]
        self.reject = dict(self.claim, type="reject", reason="review_rework", commit=self.receipt["commit"])
        remote = dict(local, placement=orca_remote.PLACEMENT, lane="remote", branch="workro/rework",
                      attempt=2, fence=2, sample_ref="ctx_remote")
        self.remote = [dict(self.claim, attempt=2, fence=2),
                       dict(remote, type="submit", state="submitted", status="submitted", timestamp=6)]
        self.remote_failure = dict(remote, type="receipt", status="failed", state="failed",
                                   reason="operator_stopped", exit_code=1, timestamp=7)
        self.remote_release = dict(remote, type="worker_release", status="stopped_and_released", timestamp=8)

    def unverified(self):
        before_proof = self.cleanup[:-1]
        return {
            "missing": before_proof,
            "other dispatch": before_proof + [dict(self.proof, sample_ref="ctx_other")],
            "other command": before_proof + [dict(self.proof, command="other")],
            "early": before_proof[:-1] + [self.proof, self.unknown],
        }

    def ledger(self, events):
        history = Ledger(os.path.realpath(tempfile.mkdtemp(dir=self.root)))
        history.append_many(events)
        return history

    def invoke(self, events, *args):
        history = self.ledger(events)
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()), patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.root)):
            code = cli.main(["--state-dir", history.state_dir, *args])
        return code, json.loads(output.getvalue())

    def drive(self, events):
        def fail(message, *args):
            raise RuntimeError(message)

        driver = slot_hold.node_driver(
            SimpleNamespace(est_lines=None, retry_failed=False), self.ledger(events), self.root,
            {}, [], [], [], self.root, "orca", self.node, [None], {}, self.root / "review.json",
            60, SimpleNamespace(), None, False, batch_route_lock=None, review_time_left=lambda: None,
            fmt_cmd=lambda cmd, cfg: "", fail=fail, run_json=self.fail, sh=self.fail, run_ok=self.fail,
            collect_local=self.fail, pinned_env=self.fail, publish_review=self.fail,
            writer_revision=lambda: (self.submit["sha"], None), clock=lambda: 0,
        )
        return driver(self.node, {"kind": "implement"}, self.fail)

    def dispatch_error(self, events):
        request = SimpleNamespace(task_id=self.node, node_id="review")
        return exec_local_config._check_ledger_dispatch_allowed(self.ledger(events), request)

    def lineage_and_routing(self, events):
        writer = dict(id=self.node, type="implement", risk="high")
        review = dict(id="review", type="review", risk="high", review_of=self.node, review_role="blind_primary")
        lineage = scheduler_graph.replay_lineage(events)
        route = scheduler_graph.resolve_review_exclusion(
            review, {self.node: writer, "review": review}, lineage=lineage,
        )
        return lineage[self.node], route

    def writer_pair(self, events):
        return exec_local_support._bound_writer_completed_pair(events, str(self.root), "review")

    def collect(self, events, during_collect=()):
        def retry(execution, *, ledger, **kwargs):
            ledger.append_many(during_collect)
            return remote_dispatch.CollectResult("failed", execution.dispatch_id, execution.task_id,
                                                 execution.branch, 24, "retry")

        with patch.object(remote_dispatch, "collect_remote", side_effect=retry) as collect:
            code, row = self.invoke(events, "collect", self.node)
        self.assertEqual(code, 1, row)
        collect.assert_called_once()
        self.assertEqual(row["exit_code"], 24)
        return row

    def stopped_review(self, events):
        review = [dict(ev, node_type="review") for ev in self.remote + [self.remote_failure]]
        return cli._is_operator_stopped_review_receipt(events + review, self.node)

    def retryable_after_late_unknown(self, events):
        # Deliver the unknown after the initial submit lookup so the post-poll guard runs.
        index = events.index(self.unknown)
        row = self.collect(events[:index] + [self.reject] + self.remote, events[index:])
        return row["retryable"]

    def test_t1_delivery_accept_uses_completed_receipt(self):
        record = dict(item_ref=self.node, kind="implement", data_level="normal",
                      source=dict(plan_sha256="a" * 64, approval="fixture"))
        events = [dict(type="handover", node=self.node, repo=self.submit["repo"], graph=json.dumps(record)),
                  dict(type="graph_accepted", node=self.node)] + self.cleanup
        (self.root / "accept-policy.json").write_text(json.dumps({"verify_commands": [["true"]]}))
        with patch.object(accept, "accept_worker_result", return_value=accept.AcceptResult(ok=True)) as verify:
            code, row = self.invoke(events, "accept", self.node, "--worktree", str(self.root))
        self.assertEqual((code, row["accepted"]), (0, True), row)
        self.assertEqual(verify.call_args.kwargs["base_sha"], self.receipt["sha"])
        self.assertEqual(verify.call_args.kwargs["attempt"], self.receipt["attempt"])

    def test_t2_latest_node_preserves_receipt(self):
        self.assertEqual(dispatch.latest_node(self.cleanup, self.node), (self.submit, self.receipt, False))
        self.assertTrue(dispatch.latest_node(self.cleanup + [self.reject], self.node)[2])

    def test_t3_driver_resumes_completed_writer(self):
        self.assertEqual(self.drive(self.cleanup), "local")

    def test_t4_same_task_can_dispatch(self):
        self.assertIsNone(self.dispatch_error(self.cleanup))

    def test_t5_high_risk_review_excludes_completed_family(self):
        writer, route = self.lineage_and_routing(self.cleanup)
        self.assertEqual(writer["receipt"], self.receipt)
        self.assertFalse(writer.get("unknown"))
        self.assertFalse(route["blocked"], route)
        self.assertEqual(route["excluded"], {self.receipt["family"]})
        self.assertEqual(route["required_reviewer_families"], 2)

    def test_t6_review_finds_writer_tip(self):
        self.assertEqual(self.writer_pair(self.cleanup), (self.submit, self.receipt))
        self.assertEqual(self.writer_pair(self.cleanup + [self.reject]), (None, None))

    def test_t6a_remote_rework_matches_fresh_remote_attempt(self):
        prior = self.cleanup + [self.reject]
        events = prior + self.remote
        load = remote_dispatch.load_submitted_remote_execution
        with self.subTest(reader="load before submit"):
            self.assertEqual(load(events[:-1], self.node), (None, None, "not_submitted"))
        with self.subTest(reader="load submitted"):
            execution, placement, error = load(self.remote, self.node)
            self.assertIsNone(error)
            self.assertEqual((execution.dispatch_id, placement), ("ctx_remote", orca_remote.PLACEMENT))
            self.assertEqual(load(events, self.node), (execution, placement, None))
            self.assertEqual(dispatch.latest_node(events, self.node), (self.remote[-1], {}, False))
        with self.subTest(reader="pending release"):
            pending = self.remote + [self.remote_failure]
            self.assertTrue(remote_dispatch.has_pending_orca_release(pending, self.node))
            self.assertTrue(remote_dispatch.has_pending_orca_release(prior + pending, self.node))
        with self.subTest(reader="unsettled release"):
            released = self.remote + [self.remote_failure, self.remote_release]
            reconcile = remote_dispatch._collect_unsettled_released_orca_events
            expected = reconcile(released)
            self.assertEqual([row["status"] for row in expected], ["attempt_failed"])
            self.assertEqual(reconcile(prior + released), expected)
        with self.subTest(reader="stopped review"):
            self.assertTrue(self.stopped_review([]))
            self.assertTrue(self.stopped_review(prior))
        with self.subTest(reader="collect retryability"):
            expected = self.collect(self.remote)
            self.assertTrue(expected["retryable"])
            self.assertEqual(self.collect(events), expected)
            self.assertTrue(self.retryable_after_late_unknown(self.cleanup))

    def test_t7_unverified_blocks_bound_receipt(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                result = dispatch.find_bound_submit_and_receipt(events, self.node, self.node, 1, 1, 1)
                self.assertEqual(result, (self.submit, None, "unknown_submitted"))

    def test_t8_unverified_marks_latest_node_bad(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                self.assertEqual(dispatch.latest_node(events, self.node), (self.submit, self.receipt, True))

    def test_t9_unverified_stops_driver(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case), self.assertRaisesRegex(RuntimeError, "writer is unknown_submitted in ledger"):
                self.drive(events)

    def test_t10_unverified_blocks_dispatch(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                self.assertEqual(self.dispatch_error(events), "prior_attempt_unknown_submitted")

    def test_t11_unverified_blocks_high_risk_review(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                writer, route = self.lineage_and_routing(events)
                self.assertTrue(writer["unknown"])
                self.assertIsNone(writer["receipt"])
                self.assertEqual(route["reason"], "unknown_writer_family_and_gateway_group")

    def test_t12_unverified_clears_writer_pair(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                self.assertEqual(self.writer_pair(events), (None, None))

    def test_t7_unverified_refuses_remote_lookup_before_and_after_submit(self):
        for case, events in self.unverified().items():
            for tail in (self.remote[:1], self.remote):
                with self.subTest(proof=case, submitted=len(tail) == 2):
                    result = remote_dispatch.load_submitted_remote_execution(events + [self.reject] + tail, self.node)
                    self.assertEqual(result, (None, None, "unknown_submitted"))

    def test_t8_unverified_suppresses_pending_release(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                pending = events + [self.reject] + self.remote + [self.remote_failure]
                self.assertFalse(remote_dispatch.has_pending_orca_release(pending, self.node))

    def test_t9_unverified_prevents_release_reconciliation(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                released = events + [self.reject] + self.remote + [self.remote_failure, self.remote_release]
                self.assertEqual(remote_dispatch._collect_unsettled_released_orca_events(released), [])

    def test_t10_unverified_suppresses_stopped_review(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                self.assertFalse(self.stopped_review(events + [self.reject]))

    def test_t11_unverified_prevents_collect_retry(self):
        for case, events in self.unverified().items():
            with self.subTest(proof=case):
                self.assertFalse(self.retryable_after_late_unknown(events))

    def test_t12a_later_unknown_at_colliding_slice_offset_still_blocks(self):
        events = self.cleanup + [self.reject] + self.remote
        start = len(events)
        receipt = dict(self.remote[-1], type="receipt", status="completed", state="completed",
                       commit="c" * 40, exit_code=0)
        events.append(receipt)
        self.assertEqual(self.writer_pair(events), (self.remote[-1], receipt))
        cleanup_index = events.index(self.unknown)
        while len(events) - start < cleanup_index:
            events.append(dict(type="claim", node="other", status="heartbeat"))
        events.append(dict(self.unknown, attempt=2, fence=2, sample_ref="ctx_other"))
        self.assertEqual(len(events) - 1 - start, cleanup_index)
        result = dispatch.find_bound_submit_and_receipt(events, self.node, self.node, 2, 2, start - 2)
        self.assertEqual(result, (self.remote[-1], None, "unknown_submitted"))
        self.assertEqual(self.writer_pair(events), (None, None))
        self.assertTrue(dispatch.latest_node(events, self.node)[2])

    def test_t13_ordinary_unknown_still_blocks_every_reader(self):
        events = self.prefix + [self.unknown]
        self.assertEqual(dispatch.find_bound_submit_and_receipt(events, self.node, self.node, 1, 1, 1),
                         (self.submit, None, "unknown_submitted"))
        self.assertEqual(dispatch.latest_node(events, self.node), (self.submit, {}, True))
        with self.assertRaisesRegex(RuntimeError, "writer is unknown_submitted in ledger"):
            self.drive(events)
        self.assertEqual(self.dispatch_error(events), "prior_attempt_unknown_submitted")
        writer, route = self.lineage_and_routing(events)
        self.assertTrue(writer["unknown"])
        self.assertIsNone(writer["receipt"])
        self.assertTrue(route["blocked"])
        self.assertEqual(self.writer_pair(events), (None, None))
        prior = events + [self.reject]
        load = remote_dispatch.load_submitted_remote_execution
        for tail in (self.remote[:1], self.remote):
            self.assertEqual(load(prior + tail, self.node), (None, None, "unknown_submitted"))
        pending = prior + self.remote + [self.remote_failure]
        self.assertFalse(remote_dispatch.has_pending_orca_release(pending, self.node))
        self.assertEqual(remote_dispatch._collect_unsettled_released_orca_events(pending + [self.remote_release]), [])
        self.assertFalse(self.stopped_review(prior))
        self.assertFalse(self.retryable_after_late_unknown(events))
