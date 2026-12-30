"""Item 577 Card c9a (D6-03) regression and scale tests for scheduler performance."""

import tempfile
import time
import unittest
from unittest.mock import patch

from workro import scheduler_runtime
from workro.ledger import Ledger
from workro.scheduler import GraphError, Scheduler, paths_overlap


VALID_SHA = "a" * 64


def _make_node(
    nid,
    owned_files=None,
    *,
    deps=None,
    typ="implement",
    risk="normal",
    graph=None,
    shared_resources=None,
    review_role=None,
):
    node = {
        "id": nid,
        "graph": graph or f"g-{nid}",
        "repo": "example/repo",
        "type": typ,
        "risk": risk,
        "owned_files": [] if typ != "implement" else (["src/default.py"] if owned_files is None else list(owned_files)),
        "hard_deps": list(deps or []),
        "soft_order": [],
        "stack_depth": 0,
        "mainline": "main",
        "stages": [{"name": typ, "placement_constraint": "any"}],
        "size": {"reuses": [], "budget_lines": 100, "estimate_lines": 50},
        "data": {"repo_class": "normal"},
        "source": (
            {"plan_sha256": VALID_SHA, "approval": "approval-1"}
            if typ == "implement"
            else {"plan_sha256": None, "approval": None}
        ),
    }
    if shared_resources is not None:
        node["shared_resources"] = shared_resources
    if review_role is not None:
        node["review_role"] = review_role
    return node


def _seed_done_events(ledger, nodes, *, start_fence=1, start_ts=100.0):
    events = []
    fence = start_fence
    ts = start_ts
    for idx, node in enumerate(nodes):
        nid = node["id"]
        graph = node["graph"]
        base = {
            "node": nid,
            "graph": graph,
            "node_type": node["type"],
            "attempt": 1,
            "fence": fence,
        }
        events.append({
            **base,
            "type": "claim",
            "timestamp": ts,
            "lease_until": ts + 600.0,
            "status": "claimed",
        })
        events.append({
            **base,
            "type": "submit",
            "timestamp": ts + 1.0,
            "status": "submitted",
            "sample_ref": f"sample-{idx}",
            "family": "openai",
            "model": "gpt-5.4",
        })
        events.append({
            **base,
            "type": "receipt",
            "timestamp": ts + 2.0,
            "status": "completed",
            "exit_code": 0,
            "sample_ref": f"sample-{idx}",
            "family": "openai",
            "model": "gpt-5.4",
        })
        fence += 1
        ts += 3.0
    if events:
        ledger.append_many(events)
    return fence, ts


class SchedulerSingleValidateAndSemanticsTests(unittest.TestCase):
    """Verify validate_graph runs once per Scheduler init without weakening checks."""

    def test_validate_graph_runs_once_and_preserves_fresh_ledger_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            nodes = [
                _make_node("n1", ["src/a.py"]),
                _make_node("n2", ["src/b.py"]),
            ]
            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                ledger,
                "read_events",
                wraps=ledger.read_events,
            ) as mock_read:
                sched = Scheduler(nodes, ledger)
                self.assertEqual(mock_validate.call_count, 1)
                self.assertEqual(mock_read.call_count, 2)
                self.assertEqual({n["id"] for n in sched.ready(now=500.0)}, {"n1", "n2"})

            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                ledger,
                "read_events",
                wraps=ledger.read_events,
            ) as mock_read:
                Scheduler(nodes, ledger, check_overlaps=False)
                self.assertEqual(mock_validate.call_count, 1)
                self.assertEqual(mock_read.call_count, 1)

            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                ledger,
                "read_events",
                wraps=ledger.read_events,
            ) as mock_read:
                Scheduler(nodes, ledger, auto_generate_reviews=True)
                self.assertEqual(mock_validate.call_count, 1)
                self.assertEqual(mock_read.call_count, 2)

    def test_single_validate_graph_preserves_cycles_overlaps_and_high_risk_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)

            # Self-cycle and 3-node cycle still raise cyclic_dependencies with 1 validate_graph call.
            for cycle_nodes in (
                [_make_node("self", ["src/s.py"], deps=["self"])],
                [
                    _make_node("a", ["src/a.py"], deps=["c"]),
                    _make_node("b", ["src/b.py"], deps=["a"]),
                    _make_node("c", ["src/c.py"], deps=["b"]),
                ],
            ):
                with patch.object(
                    scheduler_runtime,
                    "validate_graph",
                    wraps=scheduler_runtime.validate_graph,
                ) as mock_validate:
                    with self.assertRaises(GraphError) as ctx:
                        Scheduler(cycle_nodes, ledger)
                    self.assertEqual(ctx.exception.code, "cyclic_dependencies")
                    self.assertEqual(mock_validate.call_count, 1)

            # Active/idle overlapping owned_files still raise overlapping_owned_files with 1 validate_graph call.
            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate:
                with self.assertRaises(GraphError) as ctx:
                    Scheduler(
                        [_make_node("x", ["src/shared.py"]), _make_node("y", ["src/shared.py"])],
                        ledger,
                    )
                self.assertEqual(ctx.exception.code, "overlapping_owned_files")
                self.assertEqual(mock_validate.call_count, 1)

            # Shared resources conflicts (exact and path-normalized glob) still rejected, ordered allowed.
            for shared_a, shared_b in (
                (["deploy_target:gate-1"], ["deploy_target:gate-1"]),
                (["lockfile:packages/**"], ["lockfile:packages/app/package-lock.json"]),
                (["lockfile:Package-Lock.json"], ["lockfile:package-lock.json"]),
            ):
                with self.subTest(shared_a=shared_a, shared_b=shared_b):
                    with self.assertRaises(GraphError) as ctx:
                        Scheduler(
                            [
                                _make_node("sa", ["src/sa.py"], shared_resources=shared_a),
                                _make_node("sb", ["src/sb.py"], shared_resources=shared_b),
                            ],
                            ledger,
                        )
                    self.assertEqual(ctx.exception.code, "overlapping_shared_resources")
                    Scheduler(
                        [
                            _make_node("sa", ["src/sa.py"], shared_resources=shared_a),
                            _make_node("sb", ["src/sb.py"], deps=["sa"], shared_resources=shared_b),
                        ],
                        ledger,
                    )

            # High-risk topology enforcement remains intact.
            with self.assertRaises(GraphError) as ctx:
                Scheduler(
                    [
                        _make_node("w-high", ["src/h.py"], risk="high"),
                        _make_node("r-only", typ="review", risk="high", deps=["w-high"], review_role="blind_primary"),
                    ],
                    ledger,
                    enforce_high_risk_topology=True,
                )
            self.assertEqual(ctx.exception.code, "incomplete_review_topology")

    def test_overlap_index_matches_paths_overlap_matrix_both_directions(self):
        pairs = [
            ("src/a.py", "src/a.py"),
            ("Src/Mod/App.py", "./src//mod/tmp/../app.py"),
            ("src/mod/", "src/mod/a.py"),
            ("src/mod", "src/mod/a.py"),
            ("src/mod", "src/mod-extra/a.py"),
            (".", "docs/readme.md"),
            ("**", "a.py"),
            ("*.py", "app.py"),
            ("*.py", "*.sh"),
            ("src/**/*.py", "src/m/a.py"),
            ("src/**/*.py", "src/m/run.sh"),
            ("docs/[A-z].md", "docs/_.md"),
            ("docs/[0-9].md", "docs/a.md"),
            ("docs/sub", "docs/**/a.md"),
            ("docs/*.md", "docs/sub/a.md"),
            ("src/*/**", "src/x/y.py"),
            ("src/*/**", "tests/x/y.py"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            for first_path, second_path in pairs:
                expected = paths_overlap(first_path, second_path)
                for left, right in ((first_path, second_path), (second_path, first_path)):
                    with self.subTest(left=left, right=right):
                        nodes = [_make_node("a", [left]), _make_node("b", [right])]
                        if expected:
                            with self.assertRaises(GraphError) as ctx:
                                Scheduler(nodes, ledger)
                            self.assertEqual(ctx.exception.code, "overlapping_owned_files")
                        else:
                            Scheduler(nodes, ledger)


class SchedulerScalePerfTests(unittest.TestCase):
    """Verify linear O(N) scaling with 200+ settled historical handovers."""

    def test_250_settled_handovers_construct_and_replay_fast_in_linear_time(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            # Warm up lazy imports (e.g. plan_check) before timing.
            Scheduler([_make_node("warmup", ["src/warmup.py"])], ledger)

        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            settled_count = 250
            settled_nodes = [
                _make_node(
                    f"hist-{i}-impl",
                    [f"src/pkg_{i % 25}/mod_{i}.py", f"tests/test_mod_{i}.py"],
                )
                for i in range(settled_count)
            ]
            _seed_done_events(ledger, settled_nodes)
            active_nodes = [
                _make_node("active-1-impl", ["src/new/one.py", "tests/test_one.py"]),
                _make_node("active-2-impl", ["src/new/two.py", "tests/test_two.py"]),
            ]
            all_nodes = settled_nodes + active_nodes

            find_conflict_calls = 0
            orig_find_conflict = scheduler_runtime._PathOverlapIndex.find_conflict

            def spy_find_conflict(index_self, nid, entries, ancestors):
                nonlocal find_conflict_calls
                find_conflict_calls += 1
                return orig_find_conflict(index_self, nid, entries, ancestors)

            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                scheduler_runtime,
                "paths_overlap",
                wraps=scheduler_runtime.paths_overlap,
            ) as mock_paths_overlap, patch.object(
                scheduler_runtime._PathOverlapIndex,
                "find_conflict",
                spy_find_conflict,
            ), patch.object(
                ledger,
                "read_events",
                wraps=ledger.read_events,
            ) as mock_read:
                t0 = time.perf_counter()
                sched = Scheduler(all_nodes, ledger)
                init_elapsed = time.perf_counter() - t0

                self.assertEqual(mock_validate.call_count, 1)
                self.assertEqual(mock_paths_overlap.call_count, 0)
                # Only the 2 active nodes query the overlap index; the 250 settled nodes are indexed without rescanning.
                self.assertEqual(find_conflict_calls, len(active_nodes))
                self.assertEqual(mock_read.call_count, 2)
                self.assertLess(init_elapsed, 10.0, f"Scheduler init took {init_elapsed:.3f}s for 252 nodes")

                reads_before_ops = mock_read.call_count
                t1 = time.perf_counter()
                ready = sched.ready(now=5000.0)
                claimed = sched.claim_batch(now=5001.0)
                ops_elapsed = time.perf_counter() - t1

                self.assertEqual(mock_paths_overlap.call_count, 0)
                self.assertLessEqual(mock_read.call_count - reads_before_ops, 2 + len(active_nodes))
                self.assertLess(ops_elapsed, 10.0, f"ready+claim_batch took {ops_elapsed:.3f}s for 252 nodes")
                self.assertEqual([n["id"] for n in ready], ["active-1-impl", "active-2-impl"])
                self.assertEqual([c["node"] for c in claimed], ["active-1-impl", "active-2-impl"])

    def test_active_overlaps_still_rejected_amid_220_settled_handovers(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            settled_nodes = [
                _make_node(f"done-{i}-impl", [f"src/area_{i % 20}/file_{i}.py"])
                for i in range(220)
            ]
            _seed_done_events(ledger, settled_nodes)

            # 1. Two active/idle nodes overlapping each other MUST be rejected without scanning done-vs-done pairs.
            overlap_active = settled_nodes + [
                _make_node("new-a", ["src/conflict/"]),
                _make_node("new-b", ["src/conflict/item.py"]),
            ]
            find_conflict_calls = 0
            orig_find_conflict = scheduler_runtime._PathOverlapIndex.find_conflict

            def spy_find_conflict(index_self, nid, entries, ancestors):
                nonlocal find_conflict_calls
                find_conflict_calls += 1
                return orig_find_conflict(index_self, nid, entries, ancestors)

            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                scheduler_runtime,
                "paths_overlap",
                wraps=scheduler_runtime.paths_overlap,
            ) as mock_paths_overlap, patch.object(
                scheduler_runtime._PathOverlapIndex,
                "find_conflict",
                spy_find_conflict,
            ):
                t0 = time.perf_counter()
                with self.assertRaises(GraphError) as ctx:
                    Scheduler(overlap_active, ledger)
                elapsed = time.perf_counter() - t0
            self.assertEqual(ctx.exception.code, "overlapping_owned_files")
            self.assertEqual(mock_validate.call_count, 1)
            self.assertEqual(mock_paths_overlap.call_count, 0)
            self.assertLessEqual(find_conflict_calls, 2)
            self.assertLess(elapsed, 10.0, f"overlap reject took {elapsed:.3f}s")

            # 2. Active/idle node overlapping a settled done node WITHOUT hard_deps MUST be rejected.
            overlap_done = settled_nodes + [
                _make_node("new-undeclared", ["src/area_7/file_7.py"]),
            ]
            with self.assertRaises(GraphError) as ctx:
                Scheduler(overlap_done, ledger)
            self.assertEqual(ctx.exception.code, "overlapping_owned_files")

            # 3. Active/idle node overlapping a settled done node WITH hard_deps IS allowed and ready.
            ordered_after_done = settled_nodes + [
                _make_node("new-ordered", ["src/area_7/file_7.py"], deps=["done-7-impl"]),
            ]
            sched = Scheduler(ordered_after_done, ledger)
            self.assertEqual([n["id"] for n in sched.ready(now=5000.0)], ["new-ordered"])

    def test_settled_done_nodes_with_root_globs_skip_done_vs_done_rescan(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            # 200 settled nodes with root-level globs would trigger 19,900 pairwise paths_overlap calls
            # if done-vs-done pairs were rescanned.
            settled_nodes = [
                _make_node(f"glob-{i}-impl", [f"mod_{i}_*.py"])
                for i in range(200)
            ]
            _seed_done_events(ledger, settled_nodes)

            fresh = _make_node("fresh-active", ["src/clean.py"])
            find_conflict_calls = 0
            orig_find_conflict = scheduler_runtime._PathOverlapIndex.find_conflict

            def spy_find_conflict(index_self, nid, entries, ancestors):
                nonlocal find_conflict_calls
                find_conflict_calls += 1
                return orig_find_conflict(index_self, nid, entries, ancestors)

            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate, patch.object(
                scheduler_runtime,
                "paths_overlap",
                wraps=scheduler_runtime.paths_overlap,
            ) as mock_paths_overlap, patch.object(
                scheduler_runtime._PathOverlapIndex,
                "find_conflict",
                spy_find_conflict,
            ):
                t0 = time.perf_counter()
                sched = Scheduler(settled_nodes + [fresh], ledger)
                elapsed = time.perf_counter() - t0

                # Only the 1 active node queries the index against at most 200 root globs, never O(N^2) ~19,900.
                self.assertEqual(mock_validate.call_count, 1)
                self.assertEqual(find_conflict_calls, 1)
                self.assertLessEqual(mock_paths_overlap.call_count, 200)
                self.assertLess(elapsed, 10.0, f"glob scale init took {elapsed:.3f}s")
                self.assertEqual([n["id"] for n in sched.ready(now=5000.0)], ["fresh-active"])

            # Active node matching one of the settled root globs without hard_deps is STILL rejected.
            colliding = _make_node("fresh-colliding", ["mod_42_extra.py"])
            with self.assertRaises(GraphError) as ctx:
                Scheduler(settled_nodes + [colliding], ledger)
            self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_d3_09_upstream_reject_supersession_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            writer = _make_node("w1", ["src/feature.py"])
            rev1 = _make_node("r1", typ="review", deps=["w1"], review_role="blind_primary")
            nodes = [writer, rev1]

            sched = Scheduler(nodes, ledger)
            w_claim = sched.claim("w1", now=10.0)
            ledger.append_many([
                {
                    "type": "submit", "node": "w1", "graph": writer["graph"], "node_type": "implement",
                    "attempt": w_claim["attempt"], "fence": w_claim["fence"], "timestamp": 11.0,
                    "status": "submitted", "sample_ref": "sub-w1", "family": "openai", "model": "gpt-5.4",
                },
                {
                    "type": "receipt", "node": "w1", "graph": writer["graph"], "node_type": "implement",
                    "attempt": w_claim["attempt"], "fence": w_claim["fence"], "timestamp": 12.0,
                    "status": "completed", "exit_code": 0, "sample_ref": "sub-w1",
                    "family": "openai", "model": "gpt-5.4",
                },
            ])
            r_claim = sched.claim("r1", now=13.0)
            self.assertEqual(r_claim["node"], "r1")

            # Upstream writer rejection supersedes downstream active review without bricking Scheduler init.
            ledger.append({
                "type": "reject", "node": "w1", "graph": writer["graph"], "node_type": "implement",
                "attempt": w_claim["attempt"], "fence": w_claim["fence"], "timestamp": 14.0,
                "reason": "review_rework",
            })
            with patch.object(
                scheduler_runtime,
                "validate_graph",
                wraps=scheduler_runtime.validate_graph,
            ) as mock_validate:
                reloaded = Scheduler(nodes, ledger)
                self.assertEqual(mock_validate.call_count, 1)
            snap = reloaded._replay_locked()
            self.assertEqual(snap["states"]["w1"]["status"], "rejected")
            self.assertEqual(snap["states"]["r1"]["status"], "superseded")
            self.assertFalse(snap["states"]["r1"]["active"])
            self.assertEqual([n["id"] for n in reloaded.ready(now=15.0)], ["w1"])


if __name__ == "__main__":
    unittest.main()
