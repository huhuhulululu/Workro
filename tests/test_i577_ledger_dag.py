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

from tests.test_scheduler import make_node, record_bound_completion
from workro import cli
from workro.ledger import Ledger, LedgerError
from workro.scheduler import GraphError, Scheduler

VALID_SHA = "a" * 64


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


if __name__ == "__main__":
    unittest.main()
