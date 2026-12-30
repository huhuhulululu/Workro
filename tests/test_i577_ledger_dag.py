"""Regression tests for torn ledger tail self-heal (D5-01) and parallel review reject anti-brick (D3-09)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_s9_stop_successor import CleanOrcaStop
from tests.test_scheduler import make_node, record_bound_completion
from workro import cli, dispatch, exec_local, exec_local_report
from workro.ledger import Ledger, LedgerError
from workro.scheduler import GraphError, Scheduler

VALID_SHA = "a" * 64
SYNTH_BASE_SHA = "1" * 40


def _event_bytes(event):
    return json.dumps(event, separators=(",", ":")).encode("utf-8")


class TornLedgerTailSelfHealTests(unittest.TestCase):
    def _new_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = os.path.realpath(os.path.join(tmp.name, "state"))
        ledger = Ledger(state_dir)
        return ledger, Path(ledger.path)

    def test_read_events_skips_incomplete_trailing_fragment_without_newline(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        e3 = {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0}
        committed = _event_bytes(e1) + b"\n" + _event_bytes(e2) + b"\n"

        fragments = (
            b'{"type":"receipt","node":"n-1"',
            b"{",
            b"\xff",
            b"\x00\x00",
            b"12",
            b"[1, 2]",
        )
        for frag in fragments:
            with self.subTest(prefix="with_committed", frag=frag):
                ledger, path = self._new_ledger()
                path.write_bytes(committed + frag)
                events = ledger.read_events()
                self.assertEqual(events, [e1, e2])
                # Reading must not corrupt bytes; next append trims the fragment cleanly.
                ledger.append(e3)
                self.assertEqual(ledger.read_events(), [e1, e2, e3])

    def test_read_events_raises_on_unreadable_ledger_without_prior_valid_events(self):
        cases = (
            b"{",
            b'{"type":"receipt","node":"n-1"',
            b"\xff",
            b"\x00\x00",
            b"12",
            b"[1, 2]",
            b"\n{",
            b"   \n{",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                ledger, path = self._new_ledger()
                path.write_bytes(raw)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_read_events_keeps_complete_json_object_without_trailing_newline(self):
        ledger, path = self._new_ledger()
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        path.write_bytes(_event_bytes(e1) + b"\n" + _event_bytes(e2))
        self.assertEqual(ledger.read_events(), [e1, e2])

    def test_read_events_fail_closed_on_newline_terminated_corrupt_line(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        head = _event_bytes(e1) + b"\n"
        bad_lines = (
            b"{corrupt\n",
            b'{"type":"claim","node":"n-2"\n',
            b"[1, 2]\n",
            b"12\n",
            b"\xff\n",
            b"{corrupt\r\n",
        )
        for bad in bad_lines:
            with self.subTest(bad=bad):
                ledger, path = self._new_ledger()
                path.write_bytes(head + bad)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_read_events_fail_closed_on_corrupt_non_final_line_even_with_torn_tail(self):
        e1 = {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1}
        e2 = {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "status": "submitted"}
        cases = (
            b"{corrupt\n" + _event_bytes(e1) + b"\n",
            _event_bytes(e1) + b"\n{corrupt\n" + _event_bytes(e2) + b"\n",
            _event_bytes(e1) + b"\n{corrupt\n" + b'{"type":"sub',
            _event_bytes(e1) + b"\n[1]\n" + b'{"type":"sub',
            _event_bytes(e1) + b"\n\xff\n" + b'{"type":"sub',
        )
        for raw in cases:
            with self.subTest(raw=raw):
                ledger, path = self._new_ledger()
                path.write_bytes(raw)
                with self.assertRaises(LedgerError):
                    ledger.read_events()

    def test_cli_next_and_release_unblocked_with_torn_tail(self):
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(os.path.realpath(raw_root))
            state = root / "state"
            cfg = root / "cfg"
            state.mkdir()
            cfg.mkdir()
            handover = root / "handover.json"
            handover.write_text(
                json.dumps(
                    {
                        "item_ref": "item-torn",
                        "repo": "example/synth-repo",
                        "acceptance": ["checks pass"],
                        "data_level": "normal",
                        "risk_tier": "normal",
                        "handed_at": "2026-12-23T00:00:00Z",
                        "kind": "implement",
                        "draft_split": [
                            {
                                "id": "w",
                                "type": "implement",
                                "risk": "normal",
                                "owned_files": ["src/synth.py"],
                                "source": {"plan_sha256": VALID_SHA, "approval": "appr-synth"},
                            },
                            {
                                "id": "r",
                                "type": "review",
                                "risk": "normal",
                                "hard_deps": ["w"],
                                "review_of": "w",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env = {"HOME": str(root), "WORKRO_CONFIG_DIR": str(cfg)}

            def invoke(*args):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()), patch.dict(os.environ, env):
                    code = cli.main(["--state-dir", str(state), *args])
                return code, json.loads(out.getvalue().splitlines()[-1])

            self.assertEqual(invoke("intake-handover", str(handover))[0], 0)
            self.assertEqual(invoke("plan", "item-torn")[0], 0)
            # Append a torn trailing fragment without newline, simulating crash mid-append.
            ledger_path = state / "ledger.jsonl"
            with ledger_path.open("ab") as fh:
                fh.write(b'{"type":"claim","node":"w"')

            code, row = invoke("next")
            self.assertEqual(code, 0)
            self.assertEqual(row.get("node"), "w")
            self.assertEqual(row.get("attempt"), 1)

            # Append another torn trailing fragment and verify release also succeeds.
            with ledger_path.open("ab") as fh:
                fh.write(b'{"type":"submit","node":"w"')

            code_rel, row_rel = invoke("release", "w", "--reason", "operator_cleanup")
            self.assertEqual(code_rel, 0)
            self.assertTrue(row_rel.get("released"))
            self.assertEqual(row_rel.get("node"), "w")


class ParallelReviewRejectAntiBrickTests(unittest.TestCase):
    def _new_ledger(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Ledger(os.path.realpath(os.path.join(tmp.name, "state")))

    def test_parallel_review_reject_supersedes_active_sibling_and_allows_rework(self):
        ledger = self._new_ledger()
        nodes = [
            make_node("impl", ["src/a.py"], risk="high"),
            make_node("rev-1", typ="review", deps=["impl"], risk="high", review_role="blind_primary"),
            make_node("rev-2", typ="review", deps=["impl"], risk="high", review_role="blind_secondary"),
            make_node("sec", typ="review", deps=["impl"], risk="high", review_role="security"),
        ]
        sched = Scheduler(nodes, ledger)

        c_impl1 = sched.claim("impl", now=100.0)
        record_bound_completion(
            ledger, sched, "impl", c_impl1, actual={"family": "openai", "model": "gpt-5.4"}, now=110.0,
        )
        c_rev1 = sched.claim("rev-1", now=120.0)
        c_rev2 = sched.claim("rev-2", now=121.0)
        record_bound_completion(
            ledger, sched, "rev-1", c_rev1, actual={"family": "anthropic", "model": "claude-sonnet-4-6"}, now=130.0,
        )

        # rev-1 triggers reject on impl while parallel sibling rev-2 is still actively claimed.
        ledger.append(
            {
                "type": "reject",
                "node": "impl",
                "graph": "g-1",
                "attempt": c_impl1["attempt"],
                "fence": c_impl1["fence"],
                "reason": "review_rework",
                "timestamp": 135.0,
            }
        )

        # Fresh Scheduler and all operations must not brick with unmet_dependency_claim.
        fresh = Scheduler(nodes, ledger)
        ready_ids = [n["id"] for n in fresh.ready(now=140.0)]
        self.assertEqual(ready_ids, ["impl"])
        self.assertNotIn("rev-2", fresh.claims)
        self.assertFalse(fresh.accept_receipt("rev-2", c_rev2["fence"]))
        self.assertFalse(fresh.heartbeat("rev-2", fence=c_rev2["fence"], now=141.0))
        with self.assertRaises(GraphError) as comp_err:
            fresh.complete("rev-2", c_rev2["fence"], now=142.0)
        self.assertEqual(comp_err.exception.code, "node_not_claimed")

        # Rework impl attempt 2; once done, rev-2 becomes eligible again.
        c_impl2 = fresh.claim("impl", now=150.0)
        self.assertEqual(c_impl2["attempt"], 2)
        record_bound_completion(
            ledger, fresh, "impl", c_impl2, actual={"family": "google", "model": "gemini-3"}, now=160.0,
        )
        ready_after = [n["id"] for n in fresh.ready(now=165.0)]
        self.assertIn("rev-2", ready_after)
        c_rev2_b = fresh.claim("rev-2", now=170.0)
        self.assertEqual(c_rev2_b["attempt"], 2)
        self.assertGreater(c_rev2_b["fence"], c_rev2["fence"])
        record_bound_completion(
            ledger, fresh, "rev-2", c_rev2_b, actual={"family": "xai", "model": "grok-4"}, now=180.0,
        )
        self.assertTrue(fresh.claims["rev-2"]["done"])

    def test_transitive_downstream_active_claim_superseded_on_upstream_reject(self):
        ledger = self._new_ledger()
        nodes = [
            make_node("a", ["src/a.py"]),
            make_node("b", ["src/b.py"], deps=["a"]),
            make_node("c", ["src/c.py"], deps=["b"]),
        ]
        sched = Scheduler(nodes, ledger)

        ca1 = sched.claim("a", now=10.0)
        record_bound_completion(ledger, sched, "a", ca1, now=20.0)
        cb1 = sched.claim("b", now=30.0)
        record_bound_completion(ledger, sched, "b", cb1, now=40.0)
        cc1 = sched.claim("c", now=50.0)

        ledger.append(
            {
                "type": "reject",
                "node": "a",
                "graph": "g-1",
                "attempt": ca1["attempt"],
                "fence": ca1["fence"],
                "reason": "review_rework",
                "timestamp": 60.0,
            }
        )

        fresh = Scheduler(nodes, ledger)
        self.assertNotIn("c", fresh.claims)
        self.assertFalse(fresh.accept_receipt("c", cc1["fence"]))
        # While transitive ancestor 'a' is rejected, 'c' must NOT be ready.
        self.assertEqual([n["id"] for n in fresh.ready(now=65.0)], ["a"])

        ca2 = fresh.claim("a", now=70.0)
        record_bound_completion(ledger, fresh, "a", ca2, now=80.0)
        self.assertEqual([n["id"] for n in fresh.ready(now=85.0)], ["c"])
        cc2 = fresh.claim("c", now=90.0)
        self.assertEqual(cc2["attempt"], 2)

    def test_invalid_claim_without_prior_completed_dep_still_raises_unmet_dependency_claim(self):
        nodes = [
            make_node("impl", ["src/a.py"]),
            make_node("rev", typ="review", deps=["impl"]),
        ]

        # Case 1: rev claimed while impl was never claimed or completed.
        with self.subTest("never_completed"):
            ledger = self._new_ledger()
            ledger.append(
                {
                    "type": "claim",
                    "node": "rev",
                    "graph": "g-1",
                    "attempt": 1,
                    "fence": 1,
                    "status": "claimed",
                    "timestamp": 100.0,
                }
            )
            with self.assertRaises(GraphError) as ctx:
                Scheduler(nodes, ledger)
            self.assertEqual(ctx.exception.code, "unmet_dependency_claim")

        # Case 2: impl claimed (never completed), invalid claim on rev, then reject on impl.
        with self.subTest("claimed_never_completed_then_rejected"):
            ledger = self._new_ledger()
            ledger.append_many(
                [
                    {
                        "type": "claim",
                        "node": "impl",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 1,
                        "status": "claimed",
                        "timestamp": 100.0,
                    },
                    {
                        "type": "claim",
                        "node": "rev",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 2,
                        "status": "claimed",
                        "timestamp": 101.0,
                    },
                    {
                        "type": "reject",
                        "node": "impl",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 1,
                        "reason": "verify_failed",
                        "timestamp": 102.0,
                    },
                ]
            )
            with self.assertRaises(GraphError) as ctx:
                Scheduler(nodes, ledger)
            self.assertEqual(ctx.exception.code, "unmet_dependency_claim")

        # Case 3: valid claim superseded by reject, then an invalid claim recorded while impl is still rejected.
        with self.subTest("invalid_reclaim_while_upstream_rejected"):
            ledger = self._new_ledger()
            sched = Scheduler(nodes, ledger)
            c1 = sched.claim("impl", now=100.0)
            record_bound_completion(
                ledger, sched, "impl", c1, actual={"family": "openai", "model": "gpt-5.4"}, now=110.0,
            )
            sched.claim("rev", now=120.0)
            ledger.append_many(
                [
                    {
                        "type": "reject",
                        "node": "impl",
                        "graph": "g-1",
                        "attempt": c1["attempt"],
                        "fence": c1["fence"],
                        "reason": "review_rework",
                        "timestamp": 130.0,
                    },
                    {
                        "type": "claim",
                        "node": "rev",
                        "graph": "g-1",
                        "attempt": 2,
                        "fence": 9,
                        "status": "claimed",
                        "timestamp": 131.0,
                    },
                ]
            )
            with self.assertRaises(GraphError) as ctx:
                Scheduler(nodes, ledger)
            self.assertEqual(ctx.exception.code, "unmet_dependency_claim")

    def test_downstream_unknown_submitted_stays_locked_without_bricking_rework(self):
        ledger = self._new_ledger()
        nodes = [
            make_node("impl", ["src/a.py"], risk="high"),
            make_node("rev-1", typ="review", deps=["impl"], risk="high", review_role="blind_primary"),
            make_node("rev-2", typ="review", deps=["impl"], risk="high", review_role="blind_secondary"),
            make_node("sec", typ="review", deps=["impl"], risk="high", review_role="security"),
        ]
        sched = Scheduler(nodes, ledger)
        c_impl1 = sched.claim("impl", now=100.0)
        record_bound_completion(
            ledger, sched, "impl", c_impl1, actual={"family": "openai", "model": "gpt-5.4"}, now=110.0,
        )
        c_rev2 = sched.claim("rev-2", lease_seconds=10, now=120.0)
        self.assertEqual(sched.expire("rev-2", "unknown", now=135.0), "unknown_submitted")
        ledger.append(
            {
                "type": "reject",
                "node": "impl",
                "graph": "g-1",
                "attempt": c_impl1["attempt"],
                "fence": c_impl1["fence"],
                "reason": "review_rework",
                "timestamp": 140.0,
            }
        )

        fresh = Scheduler(nodes, ledger)
        self.assertEqual([n["id"] for n in fresh.ready(now=145.0)], ["impl"])
        self.assertTrue(fresh.claims["rev-2"]["unknown_submitted"])
        self.assertEqual(len(fresh.needs_you_reports), 1)
        with self.assertRaises(GraphError) as comp_err:
            fresh.complete("rev-2", c_rev2["fence"], now=146.0)
        self.assertEqual(comp_err.exception.code, "unknown_submitted_locked")


class SupersededSubmittedWorkerCleanupTests(unittest.TestCase):
    DISPATCH_ID = "ctx_synth_rev2_a1"

    def _setup_superseded_submitted_review(self, *, reject_reason="review_rework", extra_gate=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        state = root / "state"
        cfg = root / "cfg"
        state.mkdir()
        cfg.mkdir()

        draft_split = [
            {
                "id": "impl",
                "graph": "item-sup",
                "type": "implement",
                "risk": "high",
                "owned_files": ["src/synth.py"],
                "base_sha": SYNTH_BASE_SHA,
                "source": {"plan_sha256": VALID_SHA, "approval": "appr-synth"},
            },
            {
                "id": "rev-1",
                "graph": "item-sup",
                "type": "review",
                "risk": "high",
                "hard_deps": ["impl"],
                "review_of": "impl",
                "review_role": "blind_primary",
            },
            {
                "id": "rev-2",
                "graph": "item-sup",
                "type": "review",
                "risk": "high",
                "hard_deps": ["impl"],
                "review_of": "impl",
                "review_role": "blind_secondary",
            },
            {
                "id": "sec",
                "graph": "item-sup",
                "type": "review",
                "risk": "high",
                "hard_deps": ["impl"],
                "review_of": "impl",
                "review_role": "security",
            },
        ]
        if extra_gate:
            draft_split.append(
                {
                    "id": "gate",
                    "graph": "item-sup",
                    "type": "merge",
                    "risk": "high",
                    "hard_deps": ["rev-2"],
                }
            )
        handover = root / "handover.json"
        handover.write_text(
            json.dumps(
                {
                    "item_ref": "item-sup",
                    "repo": "example/synth-repo",
                    "acceptance": ["checks pass"],
                    "data_level": "normal",
                    "risk_tier": "high",
                    "handed_at": "2026-12-23T00:00:00Z",
                    "kind": "implement",
                    "draft_split": draft_split,
                }
            ),
            encoding="utf-8",
        )
        env = {"HOME": str(root), "WORKRO_CONFIG_DIR": str(cfg)}

        def invoke(*args):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()), patch.dict(os.environ, env):
                code = cli.main(["--state-dir", str(state), *args])
            return code, json.loads(out.getvalue().splitlines()[-1])

        self.assertEqual(invoke("intake-handover", str(handover))[0], 0)
        self.assertEqual(invoke("plan", "item-sup")[0], 0)

        ledger = Ledger(str(state))
        sched = cli._scheduler_for(ledger.read_events(), ledger)
        c_impl1 = sched.claim("impl", now=100.0)
        ledger.append_many(
            [
                {
                    "type": "submit",
                    "node": "impl",
                    "graph": "item-sup",
                    "feature": "item-sup",
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-synth-w1",
                    "family": "openai",
                    "attempt": c_impl1["attempt"],
                    "fence": c_impl1["fence"],
                    "repo": "example/synth-repo",
                    "sha": SYNTH_BASE_SHA,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": "ctx_synth_impl_a1",
                    "timestamp": 105.0,
                },
                {
                    "type": "receipt",
                    "node": "impl",
                    "graph": "item-sup",
                    "feature": "item-sup",
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "account": "acct-synth-w1",
                    "family": "openai",
                    "attempt": c_impl1["attempt"],
                    "fence": c_impl1["fence"],
                    "repo": "example/synth-repo",
                    "sha": SYNTH_BASE_SHA,
                    "commit": "2" * 40,
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": "ctx_synth_impl_a1",
                    "timestamp": 110.0,
                },
            ]
        )

        # Claim rev-2 and bind route + write-ahead claim + local submit (worker running).
        sched = cli._scheduler_for(ledger.read_events(), ledger)
        c_rev2 = sched.claim("rev-2", now=120.0)
        base_rev2 = {
            "node": "rev-2",
            "graph": "item-sup",
            "feature": "item-sup",
            "node_type": "review",
            "placement": "local_orca_worker",
            "lane": "local_orca_worker",
            "agent": "claude",
            "model": "claude-sonnet-4-6",
            "effort": "high",
            "account": "acct-synth-r2",
            "family": "anthropic",
            "attempt": c_rev2["attempt"],
            "fence": c_rev2["fence"],
            "repo": "example/synth-repo",
            "sha": SYNTH_BASE_SHA,
            "branch": "workro/rev-2",
        }
        ledger.append_many(
            [
                {
                    "type": "route",
                    "node": "rev-2",
                    "attempt": c_rev2["attempt"],
                    "fence": c_rev2["fence"],
                    "placement": "local",
                    "lane": "local_orca_worker",
                    "agent": "claude",
                    "model": "claude-sonnet-4-6",
                    "effort": "high",
                    "account": "acct-synth-r2",
                    "family": "anthropic",
                    "single_legal_candidate": True,
                    "reason": "routed",
                    "timestamp": 121.0,
                },
                {
                    **base_rev2,
                    "type": "claim",
                    "state": "write_ahead",
                    "status": "write_ahead",
                    "reason": "write_ahead_entry:0123456789abcdef",
                    "timestamp": 122.0,
                },
                {
                    **base_rev2,
                    "type": "submit",
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": self.DISPATCH_ID,
                    "exit_code": 0,
                    "timestamp": 123.0,
                },
            ]
        )

        # Reject upstream impl while rev-2's local worker is still running.
        ledger.append(
            {
                "type": "reject",
                "node": "impl",
                "graph": "item-sup",
                "attempt": c_impl1["attempt"],
                "fence": c_impl1["fence"],
                "reason": reject_reason,
                "timestamp": 130.0,
            }
        )
        return root, cfg, env, ledger, c_impl1, c_rev2

    @staticmethod
    def _complete_impl_attempt_2(ledger):
        sched = cli._scheduler_for(ledger.read_events(), ledger)
        c_impl2 = sched.claim("impl", now=200.0)
        ledger.append_many(
            [
                {
                    "type": "submit",
                    "node": "impl",
                    "graph": "item-sup",
                    "feature": "item-sup",
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "gemini",
                    "model": "gemini-3",
                    "effort": "high",
                    "account": "acct-synth-w2",
                    "family": "google",
                    "attempt": c_impl2["attempt"],
                    "fence": c_impl2["fence"],
                    "repo": "example/synth-repo",
                    "sha": SYNTH_BASE_SHA,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": "ctx_synth_impl_a2",
                    "timestamp": 205.0,
                },
                {
                    "type": "receipt",
                    "node": "impl",
                    "graph": "item-sup",
                    "feature": "item-sup",
                    "node_type": "implement",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "gemini",
                    "model": "gemini-3",
                    "effort": "high",
                    "account": "acct-synth-w2",
                    "family": "google",
                    "attempt": c_impl2["attempt"],
                    "fence": c_impl2["fence"],
                    "repo": "example/synth-repo",
                    "sha": SYNTH_BASE_SHA,
                    "commit": "3" * 40,
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": "ctx_synth_impl_a2",
                    "timestamp": 210.0,
                },
            ]
        )
        return c_impl2

    def test_superseded_submitted_review_cleanup_via_stop_node(self):
        root, cfg, env, ledger, _c_impl1, c_rev2 = self._setup_superseded_submitted_review()

        # (a) Inflight occupancy is still tracked while worker runs, and scheduler does not brick.
        inflight, unknown = dispatch._resolve_inflight_entries(ledger.read_events())
        self.assertEqual(len(inflight), 1)
        self.assertEqual(inflight[0]["node"], "rev-2")
        self.assertEqual(inflight[0]["sample_ref"], self.DISPATCH_ID)
        self.assertEqual(unknown, {})

        sched = cli._scheduler_for(ledger.read_events(), ledger)
        self.assertEqual([n["id"] for n in sched.ready(now=135.0)], ["impl"])
        self.assertFalse(sched.accept_receipt("rev-2", c_rev2["fence"]))
        self.assertFalse(sched.heartbeat("rev-2", fence=c_rev2["fence"], now=136.0))
        self.assertEqual(sched.expire("rev-2", "stopped", now=9999.0), "not_claimed")
        with self.assertRaises(GraphError) as comp_err:
            sched.complete("rev-2", c_rev2["fence"], now=137.0)
        self.assertEqual(comp_err.exception.code, "node_not_claimed")

        # Dispatching again on a superseded claim must still be refused as node_not_claimed.
        spec_file = root / "spec.txt"
        spec_file.write_text("review spec\n", encoding="utf-8")
        dcode, dpayload = dispatch.dispatch_node(
            ledger=ledger,
            node_id="rev-2",
            spec_file=str(spec_file),
            find_node_context=cli._find_node_context,
            handover_record_loader=cli._handover_record,
        )
        self.assertEqual((dcode, dpayload["dispatched"], dpayload["reason"]), (1, False, "node_not_claimed"))

        # (b) cli._stop_node succeeds on the superseded submitted worker and clears occupancy.
        clean = CleanOrcaStop()
        stop_calls = []

        def stop_runner(argv, **kwargs):
            stop_calls.append(list(argv))
            replied = clean.reply(argv)
            if replied is not None:
                return replied
            if len(argv) > 2 and argv[1] == "orchestration" and argv[2] == "worker-stop":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "stopped": True}}), "",
                )
            if len(argv) > 2 and argv[1] == "orchestration" and argv[2] == "worker-show":
                return exec_local.CommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "dispatchId": self.DISPATCH_ID,
                                "state": "stopped",
                                "stage": "process_stopped",
                                "liveness": "exited",
                                "terminalState": "released",
                                "waitingOnHuman": "unknown",
                            },
                        }
                    ),
                    "",
                )
            raise AssertionError(f"unexpected command: {argv}")

        with patch.dict(os.environ, env):
            scode, spayload = cli._stop_node(
                ledger, "rev-2", "superseded", runner=stop_runner, config_dir=str(cfg),
            )
        self.assertEqual(scode, 0, spayload)
        self.assertTrue(spayload["stopped"])
        self.assertTrue(spayload["released"])
        self.assertEqual(spayload["dispatch_id"], self.DISPATCH_ID)
        self.assertTrue(any("worker-stop" in argv for argv in stop_calls))

        # Occupancy is cleared and second stop is idempotent.
        inflight_after, unknown_after = dispatch._resolve_inflight_entries(ledger.read_events())
        self.assertEqual((inflight_after, unknown_after), ([], {}))
        with patch.dict(os.environ, env):
            scode2, spayload2 = cli._stop_node(
                ledger, "rev-2", "superseded", runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")),
                config_dir=str(cfg),
            )
        self.assertEqual((scode2, spayload2["stopped"], spayload2["already_stopped"]), (0, True, True))

        # After impl attempt 2 completes, rev-2 is ready for attempt 2 without burning its lane.
        self._complete_impl_attempt_2(ledger)
        fresh = cli._scheduler_for(ledger.read_events(), ledger)
        self.assertNotIn("rev-2", fresh.claims)
        self.assertIn("rev-2", [n["id"] for n in fresh.ready(now=220.0)])
        self.assertNotIn("local_orca_worker", dispatch.failed_lanes(ledger.read_events(), "rev-2", 2))
        c_rev2_b = fresh.claim("rev-2", now=225.0)
        self.assertEqual(c_rev2_b["attempt"], 2)
        self.assertGreater(c_rev2_b["fence"], c_rev2["fence"])

    def test_superseded_submitted_review_cleanup_via_report_node_cannot_pass_dag(self):
        for label, reject_reason, use_worker_done in (
            ("legacy_review_rework", "review_rework", False),
            ("worker_done_node_failed", "node_failed", True),
        ):
            with self.subTest(label=label):
                root, _cfg, env, ledger, _c_impl1, c_rev2 = self._setup_superseded_submitted_review(
                    reject_reason=reject_reason, extra_gate=True,
                )
                inflight, _ = dispatch._resolve_inflight_entries(ledger.read_events())
                self.assertEqual(len(inflight), 1)

                report_file = root / "report.json"
                if use_worker_done:
                    verdict_path = Path(ledger.state_dir) / "verdicts" / "item-sup" / "rev-2" / "attempt-1.verdict.json"
                    verdict_path.parent.mkdir(parents=True, exist_ok=True)
                    verdict_path.write_text(json.dumps({"verdict": "approve"}), encoding="utf-8")
                    report_file.write_text(
                        json.dumps(
                            {
                                "taskId": "task-synth-r2",
                                "dispatchId": self.DISPATCH_ID,
                                "outcome": "succeeded",
                                "reportPath": str(verdict_path),
                            }
                        ),
                        encoding="utf-8",
                    )
                else:
                    report_file.write_text(
                        json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}),
                        encoding="utf-8",
                    )

                cleanup_calls = []

                def release_runner(argv, **kwargs):
                    cleanup_calls.append(list(argv))
                    if len(argv) > 2 and argv[1] == "orchestration" and argv[2] == "worker-release":
                        return (0, json.dumps({"ok": True}), "")
                    raise AssertionError(f"unexpected command: {argv}")

                with patch.dict(os.environ, env), patch.object(exec_local_report, "default_runner", release_runner):
                    rcode, rpayload = dispatch.report_node(
                        ledger=ledger,
                        node_id="rev-2",
                        report_file=str(report_file),
                        find_node_context=cli._find_node_context,
                        now=140.0,
                    )
                self.assertEqual(rcode, 0, rpayload)
                self.assertTrue(rpayload["reported"])
                self.assertTrue(rpayload["superseded"])
                self.assertFalse(rpayload["slot_kept"])
                self.assertEqual(rpayload["release_status"], "released")
                self.assertTrue(any("worker-release" in argv for argv in cleanup_calls))

                # Occupancy is cleared, and superseded report cannot pass the node or unlock downstream gate.
                events = ledger.read_events()
                self.assertEqual(dispatch._resolve_inflight_entries(events), ([], {}))
                replayed = dispatch.replay_ledger_nodes(events)
                self.assertNotEqual(replayed["rev-2"]["state"], "done")
                self.assertIsNone(replayed["rev-2"]["completed_fence"])

                fresh = cli._scheduler_for(events, ledger)
                snap = fresh._replay_locked()
                self.assertFalse(snap["states"]["rev-2"]["done"])
                self.assertFalse(snap["states"]["rev-2"]["active"])
                self.assertIsNone(snap["completed_receipts"]["rev-2"])
                self.assertNotIn("rev-2", fresh.claims)
                self.assertEqual([n["id"] for n in fresh.ready(now=145.0)], ["impl"])

                # Duplicate report after settlement is refused.
                with patch.dict(os.environ, env):
                    rcode2, rpayload2 = dispatch.report_node(
                        ledger=ledger,
                        node_id="rev-2",
                        report_file=str(report_file),
                        find_node_context=cli._find_node_context,
                        now=146.0,
                    )
                self.assertEqual((rcode2, rpayload2["reported"], rpayload2["reason"]), (1, False, "node_not_claimed"))

                # After impl attempt 2 completes, gate MUST still be blocked (rev-2 not done),
                # while rev-2 itself becomes ready for attempt 2 without burning its lane.
                self._complete_impl_attempt_2(ledger)
                fresh2 = cli._scheduler_for(ledger.read_events(), ledger)
                ready_ids = [n["id"] for n in fresh2.ready(now=220.0)]
                self.assertIn("rev-2", ready_ids)
                self.assertNotIn("gate", ready_ids)
                self.assertNotIn("local_orca_worker", dispatch.failed_lanes(ledger.read_events(), "rev-2", 2))
                c_rev2_b = fresh2.claim("rev-2", now=225.0)
                self.assertEqual(c_rev2_b["attempt"], 2)
                self.assertGreater(c_rev2_b["fence"], c_rev2["fence"])

    def test_superseded_report_node_fail_closed_cases(self):
        # 1. Invalid/mismatched report on superseded submitted node writes nothing and keeps occupancy.
        with self.subTest("mismatched_dispatch_id_writes_nothing"):
            root, _cfg, env, ledger, _c_impl1, _c_rev2 = self._setup_superseded_submitted_review()
            bad_report = root / "bad.json"
            bad_report.write_text(json.dumps({"dispatch_id": "ctx_wrong_id", "exit_code": 0}), encoding="utf-8")
            before = Path(ledger.path).read_bytes()
            with patch.dict(os.environ, env):
                rc, payload = dispatch.report_node(
                    ledger=ledger,
                    node_id="rev-2",
                    report_file=str(bad_report),
                    find_node_context=cli._find_node_context,
                    now=140.0,
                )
            self.assertEqual((rc, payload["reported"], payload["reason"]), (1, False, "worker_report_dispatch_id_mismatch"))
            self.assertEqual(Path(ledger.path).read_bytes(), before)
            self.assertEqual(len(dispatch._resolve_inflight_entries(ledger.read_events())[0]), 1)

        # 2. Failed Orca cleanup on superseded report transitions fail-closed to unknown_submitted
        #    (keeps occupancy held) without bricking upstream rework.
        with self.subTest("release_failure_locks_unknown_submitted_without_bricking"):
            root, _cfg, env, ledger, _c_impl1, _c_rev2 = self._setup_superseded_submitted_review()
            ok_report = root / "ok.json"
            ok_report.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")

            def failing_cleanup_runner(argv, **kwargs):
                return (1, "", "cleanup failed")

            with patch.dict(os.environ, env), patch.object(exec_local_report, "default_runner", failing_cleanup_runner):
                rc, payload = dispatch.report_node(
                    ledger=ledger,
                    node_id="rev-2",
                    report_file=str(ok_report),
                    find_node_context=cli._find_node_context,
                    now=140.0,
                )
            self.assertEqual(rc, 1)
            self.assertFalse(payload["reported"])
            self.assertTrue(payload["superseded"])
            self.assertTrue(payload["slot_kept"])
            self.assertEqual(payload["release_status"], "release_failed")
            inflight, unknown = dispatch._resolve_inflight_entries(ledger.read_events())
            self.assertEqual(inflight, [])
            self.assertIn("rev-2", unknown)
            fresh = cli._scheduler_for(ledger.read_events(), ledger)
            self.assertTrue(fresh.claims["rev-2"]["unknown_submitted"])
            self.assertEqual([n["id"] for n in fresh.ready(now=145.0)], ["impl"])

        # 3. Direct completed receipt appended for a superseded submitted node cannot mark it done.
        with self.subTest("raw_completed_receipt_cannot_pass_superseded_node"):
            _root, _cfg, _env, ledger, _c_impl1, c_rev2 = self._setup_superseded_submitted_review()
            ledger.append(
                {
                    "type": "receipt",
                    "node": "rev-2",
                    "graph": "item-sup",
                    "feature": "item-sup",
                    "node_type": "review",
                    "placement": "local_orca_worker",
                    "lane": "local_orca_worker",
                    "agent": "claude",
                    "model": "claude-sonnet-4-6",
                    "effort": "high",
                    "account": "acct-synth-r2",
                    "family": "anthropic",
                    "attempt": c_rev2["attempt"],
                    "fence": c_rev2["fence"],
                    "state": "completed",
                    "status": "completed",
                    "exit_code": 0,
                    "sample_ref": self.DISPATCH_ID,
                    "timestamp": 141.0,
                }
            )
            fresh = cli._scheduler_for(ledger.read_events(), ledger)
            snap = fresh._replay_locked()
            self.assertFalse(snap["states"]["rev-2"]["done"])
            self.assertFalse(snap["states"]["rev-2"]["active"])
            self.assertIsNone(snap["completed_receipts"]["rev-2"])
            with self.assertRaises(GraphError) as comp_err:
                fresh.complete("rev-2", c_rev2["fence"], now=142.0)
            self.assertEqual(comp_err.exception.code, "node_not_claimed")

        # 4. Truly invalid downstream claim+submit without prior completed upstream still fails closed.
        with self.subTest("invalid_claim_with_submit_still_raises_unmet_dependency_claim"):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            ledger = Ledger(os.path.realpath(os.path.join(tmp.name, "state")))
            nodes = [
                make_node("impl", ["src/a.py"]),
                make_node("rev", typ="review", deps=["impl"]),
            ]
            ledger.append_many(
                [
                    {
                        "type": "claim",
                        "node": "impl",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 1,
                        "status": "claimed",
                        "timestamp": 100.0,
                    },
                    {
                        "type": "claim",
                        "node": "rev",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 2,
                        "status": "claimed",
                        "timestamp": 101.0,
                    },
                    {
                        "type": "submit",
                        "node": "rev",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 2,
                        "status": "submitted",
                        "state": "submitted",
                        "sample_ref": "ctx_invalid_rev",
                        "timestamp": 102.0,
                    },
                    {
                        "type": "reject",
                        "node": "impl",
                        "graph": "g-1",
                        "attempt": 1,
                        "fence": 1,
                        "reason": "verify_failed",
                        "timestamp": 103.0,
                    },
                ]
            )
            with self.assertRaises(GraphError) as ctx:
                Scheduler(nodes, ledger)
            self.assertEqual(ctx.exception.code, "unmet_dependency_claim")


if __name__ == "__main__":
    unittest.main()
