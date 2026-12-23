import json
import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest

from workro.ledger import Ledger
from workro.redclass import classify_failure
from workro.scheduler import (
    NODE_TYPES,
    GraphError,
    Scheduler,
    generate_review_nodes,
    is_needs_human_receipt,
    paths_overlap,
    resolve_review_exclusion,
    validate_graph,
)
from workro.scheduler_graph import (
    _validate_implement_provenance,
    _validate_implement_size_reuses,
    _validate_repo_for_owned_files,
)

VALID_SHA = "a" * 64
OTHER_SHA = "b" * 64
FIXTURE_R3 = os.path.join(
    os.path.dirname(__file__), "fixtures", "redclass", "r3.json"
)


def make_node(
    node_id,
    files=None,
    deps=None,
    typ="implement",
    stack=0,
    risk="normal",
    mainline="goal-1",
    graph="g-1",
    **extra,
):
    node = {
        "id": node_id,
        "graph": graph,
        "owned_files": list(files) if files is not None else [],
        "hard_deps": list(deps) if deps is not None else [],
        "soft_order": [],
        "type": typ,
        "risk": risk,
        "stack_depth": stack,
        "mainline": mainline,
        "stages": [{"name": "build", "placement_constraint": "any"}],
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
        "size": {"estimate_lines": 50, "budget_lines": 100, "reuses": ["synthetic-reuse-basis"]},
        "repo": "example/synth-repo",
    }
    if typ == "implement":
        node["source"] = {"plan_sha256": VALID_SHA, "approval": "appr-001"}
    else:
        node["source"] = {"plan_sha256": None, "approval": None}
    node.update(extra)
    return node


def record_bound_completion(ledger, sched, node_id, claim, *, actual=None, now=110.0):
    """Record a real bound submit + completed receipt pair as dispatch/report does."""
    node = sched.nodes[node_id]
    dispatch_id = f"ctx_test_{node_id}_{claim['attempt']}_{claim['fence']}"
    common = {
        "node": node_id,
        "node_type": node["type"],
        "attempt": claim["attempt"],
        "fence": claim["fence"],
        "timestamp": now,
        "sample_ref": dispatch_id,
    }
    if node.get("graph"):
        common["graph"] = node["graph"]
    sub_ev = {"type": "submit", **common, "state": "submitted", "status": "submitted"}
    rec_ev = {"type": "receipt", **common, "state": "completed", "status": "completed", "exit_code": 0}
    if isinstance(actual, dict):
        for k in ("family", "account", "placement", "agent", "model"):
            if actual.get(k):
                sub_ev[k] = actual[k]
                rec_ev[k] = actual[k]
    ledger.append_many([sub_ev, rec_ev])
    return sched.complete(node_id, claim["fence"], now=now)


def _concurrent_claim_worker(state_dir, nodes, result_queue):
    ledger = Ledger(state_dir)
    sched = Scheduler(nodes, ledger)
    try:
        claim = sched.claim("a", lease_seconds=600, now=100.0)
        result_queue.put(("ok", claim["fence"], claim["attempt"]))
    except GraphError as exc:
        result_queue.put(("err", exc.code))


class GraphValidationRulesTests(unittest.TestCase):
    # --- P0-6: normalized path & glob/prefix overlap, shared resources, cycles, transitive deps ---
    def test_rule1_normalized_paths_and_glob_prefix_overlap_rejected(self):
        overlap_pairs = [
            (["src/a.py"], ["./src/a.py"]),
            (["src/x/../a.py"], ["src/a.py"]),
            (["src/a"], ["src/a/b.py"]),
            (["src/a/"], ["src/a/b.py"]),
            (["src/a/"], ["src/**/*.py"]),
            (["src/a/b"], ["src/*/b/c.py"]),
            (["src/a/**"], ["src/a/b/c.py"]),
            (["src/**/*.py"], ["src/sub/foo.py"]),
            (["src/*.py"], ["src/foo.py"]),
            (["src/test_*.py"], ["src/*_auth.py"]),
        ]
        for f1, f2 in overlap_pairs:
            self.assertTrue(paths_overlap(f1[0], f2[0]), msg=f"{f1} vs {f2}")
            with self.assertRaises(GraphError, msg=f"should reject {f1} vs {f2}"):
                validate_graph([make_node("a", f1), make_node("b", f2)])

    def test_rule1_disjoint_paths_and_globs_allowed(self):
        disjoint_pairs = [
            (["src/a"], ["src/ab"]),
            (["src/a.py"], ["src/b.py"]),
            (["src/a/**"], ["src/b/**"]),
            (["src/*"], ["src/sub/a.py"]),
            (["src/*.py"], ["src/sub/a.py"]),
            (["src/*.py"], ["src/*.js"]),
            (["src/**/*.py"], ["src/sub/a.md"]),
            (["src/a*.py"], ["src/b*.py"]),
        ]
        for f1, f2 in disjoint_pairs:
            self.assertFalse(paths_overlap(f1[0], f2[0]), msg=f"{f1} vs {f2}")
            self.assertTrue(validate_graph([make_node("a", f1), make_node("b", f2)]))

    def test_rule1_implicit_shared_resources_conflict_without_hard_edge(self):
        resource_cases = [
            ({"kind": "lockfile", "name": "package-lock.json"}, "lockfile:./package-lock.json"),
            ({"kind": "migration_seq", "name": "db-main"}, {"kind": "migration_seq", "name": "db-main"}),
            ("generated_artifact:dist/schema.json", {"kind": "generated_artifact", "name": "./dist/schema.json"}),
            ({"kind": "deploy_target", "name": "staging"}, "deploy_target:staging"),
        ]
        for r1, r2 in resource_cases:
            a = make_node("a", ["src/a.py"], shared_resources=[r1])
            b = make_node("b", ["src/b.py"], shared_resources=[r2])
            with self.assertRaises(GraphError, msg=f"should reject shared resource {r1} / {r2}"):
                validate_graph([a, b])
            # With hard dep edge it becomes legal
            b_ordered = make_node("b", ["src/b.py"], deps=["a"], shared_resources=[r2])
            self.assertTrue(validate_graph([a, b_ordered]))

    def test_rule1_transitive_hard_dep_allows_overlapping_files(self):
        a = make_node("a", ["src/shared.py"])
        b = make_node("b", ["src/other.py"], deps=["a"])
        c = make_node("c", ["src/shared.py"], deps=["b"])
        self.assertTrue(validate_graph([a, b, c]))

    def test_cycle_detection_rejects_self_and_multi_node_cycles(self):
        with self.assertRaises(GraphError) as ctx_self:
            validate_graph([make_node("a", ["src/a.py"], deps=["a"])])
        self.assertEqual(ctx_self.exception.code, "cyclic_dependencies")

        a = make_node("a", ["src/a.py"], deps=["c"])
        b = make_node("b", ["src/b.py"], deps=["a"])
        c = make_node("c", ["src/c.py"], deps=["b"])
        with self.assertRaises(GraphError) as ctx_cycle:
            validate_graph([a, b, c])
        self.assertEqual(ctx_cycle.exception.code, "cyclic_dependencies")

    # --- Rule 2: implement vs macOS host acceptance split ---
    def test_rule2_implement_mixed_with_host_accept_rejected_and_split_accepted(self):
        bad_stage = make_node(
            "a",
            ["src/a.py"],
            stages=[
                {"name": "build", "placement_constraint": "any"},
                {"name": "host_accept", "placement_constraint": "local_only"},
            ],
        )
        with self.assertRaises(GraphError) as ctx1:
            validate_graph([bad_stage])
        self.assertEqual(ctx1.exception.code, "host_accept_must_be_separate_node")

        bad_macos_lock = make_node(
            "a",
            ["src/a.py"],
            stages=[{"name": "build", "placement_constraint": "host:macos"}],
        )
        with self.assertRaises(GraphError) as ctx2:
            validate_graph([bad_macos_lock])
        self.assertEqual(ctx2.exception.code, "host_accept_must_be_separate_node")

        bad_flag = make_node("a", ["src/a.py"], host_accept=True)
        with self.assertRaises(GraphError):
            validate_graph([bad_flag])

        # Split into implement + host_accept passes
        impl = make_node("a", ["src/a.py"])
        accept = make_node(
            "ha",
            [],
            deps=["a"],
            typ="host_accept",
            stages=[{"name": "host_accept", "placement_constraint": "host:macos"}],
        )
        self.assertTrue(validate_graph([impl, accept]))

    # --- Rule 3 / P0-5: draft exclude_family forbidden, risk tier review generation & topology ---
    def test_rule3_draft_exclude_family_rejected(self):
        w = make_node("w1", ["src/a.py"])
        r = make_node("r1", [], deps=["w1"], typ="review", exclude_family="google")
        with self.assertRaises(GraphError) as ctx:
            validate_graph([w, r])
        self.assertEqual(ctx.exception.code, "draft_exclude_family_forbidden")

    def test_rule3_generate_review_nodes_per_risk_tier_8_1(self):
        w_small = make_node("w-s", ["src/s.py"], risk="small")
        expanded_s = generate_review_nodes([w_small])
        reviews_s = [n for n in expanded_s if n["type"] == "review"]
        self.assertEqual(len(reviews_s), 1)
        self.assertEqual(reviews_s[0]["review_role"], "blind_accept")
        self.assertTrue(reviews_s[0]["zero_token_smoke"])
        self.assertNotIn("exclude_family", reviews_s[0])

        w_norm = make_node("w-n", ["src/n.py"], risk="normal")
        expanded_n = generate_review_nodes([w_norm])
        reviews_n = [n for n in expanded_n if n["type"] == "review"]
        self.assertEqual(len(reviews_n), 1)
        self.assertEqual(reviews_n[0]["review_role"], "blind_cross_family")

        w_high = make_node("w-h", ["src/h.py"], risk="high")
        expanded_h = generate_review_nodes([w_high])
        reviews_h = [n for n in expanded_h if n["type"] == "review"]
        self.assertEqual(len(reviews_h), 3)
        roles = {n["review_role"] for n in reviews_h}
        self.assertEqual(roles, {"blind_primary", "blind_secondary", "security"})
        self.assertTrue(all(n.get("requires_owner_confirm") for n in reviews_h))
        self.assertTrue(validate_graph(expanded_h, require_reviews=True))

    def test_rule3_incomplete_high_risk_review_topology_rejected(self):
        w_high = make_node("w-h", ["src/h.py"], risk="high")
        only_one = make_node(
            "r-1", [], deps=["w-h"], typ="review", risk="high", review_role="blind_primary"
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([w_high, only_one], enforce_high_risk_topology=True)
        self.assertEqual(ctx.exception.code, "incomplete_review_topology")

        # Missing security review also rejected
        two_blind = [
            make_node("r-1", [], deps=["w-h"], typ="review", risk="high", review_role="blind_primary"),
            make_node("r-2", [], deps=["w-h"], typ="review", risk="high", review_role="blind_secondary"),
        ]
        with self.assertRaises(GraphError):
            validate_graph([w_high] + two_blind, enforce_high_risk_topology=True)

    # --- Rule 4 & Type Enum ---
    def test_rule4_readonly_nodes_must_have_empty_owned_files(self):
        for ro_type in ("review", "diagnose", "host_accept", "merge", "replay", "vm_accept"):
            with self.assertRaises(GraphError):
                validate_graph([make_node("n1", ["src/x.py"], typ=ro_type)])

    def test_node_type_enum_enforced(self):
        self.assertEqual(
            NODE_TYPES,
            frozenset({"implement", "review", "diagnose", "host_accept", "merge", "replay", "vm_accept"}),
        )
        for bad_type in ("conflict", "prep", "unknown", "", None, 42):
            with self.assertRaises(GraphError) as ctx:
                validate_graph([make_node("n1", [], typ=bad_type)])
            self.assertEqual(ctx.exception.code, "invalid_node_type")

    # --- Rule 5 + P2 None-safe & budget_lines=0 ---
    def test_rule5_oversized_and_budget_lines_zero_and_none_safe(self):
        # > 2x rejected; == 2x allowed
        ok_at_2x = make_node("a", ["src/a.py"], size={"estimate_lines": 200, "budget_lines": 100, "reuses": ["synthetic-reuse-basis"]})
        self.assertTrue(validate_graph([ok_at_2x]))
        bad_over = make_node("a", ["src/a.py"], size={"estimate_lines": 201, "budget_lines": 100, "reuses": ["synthetic-reuse-basis"]})
        with self.assertRaises(GraphError):
            validate_graph([bad_over])

        # P2: budget_lines == 0 must NOT be skipped as falsy
        bad_zero_budget = make_node("a", ["src/a.py"], size={"estimate_lines": 1, "budget_lines": 0, "reuses": ["synthetic-reuse-basis"]})
        with self.assertRaises(GraphError):
            validate_graph([bad_zero_budget])
        ok_zero_budget = make_node("a", ["src/a.py"], size={"estimate_lines": 0, "budget_lines": 0, "reuses": ["synthetic-reuse-basis"]})
        self.assertTrue(validate_graph([ok_zero_budget]))

        # P2: None-safe data and size
        none_fields = make_node("a", ["src/a.py"], data=None, size=None)
        self.assertTrue(validate_graph([none_fields]))

    # --- Rule 6: plan provenance & approval validation ---
    def test_rule6_implement_plan_provenance_strict(self):
        bad_sources = [
            None,
            {},
            {"plan_sha256": None, "approval": "appr-1"},
            {"plan_sha256": "", "approval": "appr-1"},
            {"plan_sha256": "short-not-sha", "approval": "appr-1"},
            {"plan_sha256": VALID_SHA, "approval": None},
            {"plan_sha256": VALID_SHA, "approval": "   "},
            {
                "plan_sha256": VALID_SHA,
                "approval": {
                    "approval_id": "appr-1",
                    "plan_sha256": OTHER_SHA,
                    "expires_at": 9999999999,
                },
            },
        ]
        for src in bad_sources:
            with self.assertRaises(GraphError, msg=f"expected rejection for source={src!r}"):
                validate_graph([make_node("a", ["src/a.py"], source=src)])

        # Expired approval rejected when now >= expires_at
        expiring = make_node(
            "a",
            ["src/a.py"],
            source={
                "plan_sha256": VALID_SHA,
                "approval": {
                    "approval_id": "appr-1",
                    "plan_sha256": VALID_SHA,
                    "target_version": "v1",
                    "expires_at": 500,
                },
            },
        )
        self.assertTrue(validate_graph([expiring], now=499))
        with self.assertRaises(GraphError) as ctx:
            validate_graph([expiring], now=500)
        self.assertEqual(ctx.exception.code, "approval_expired")

    # --- Rule 8 + P2 error code ---
    def test_rule8_no_model_read_error_code_file_isolation_unavailable(self):
        n = make_node(
            "a",
            ["src/a.py"],
            data={"repo_class": "normal", "no_model_read": ["secrets/private.env"]},
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([n])
        self.assertEqual(ctx.exception.code, "file_isolation_unavailable")
        self.assertIn("file_isolation_unavailable", str(ctx.exception))

    def test_non_string_reason_keeps_pre_diet_short_circuit_results(self):
        for reason in (123, ["a"]):
            with self.subTest(reason=reason):
                self.assertIs(
                    False,
                    is_needs_human_receipt({"type": "receipt", "status": "completed", "reason": reason}),
                )
                self.assertIs(
                    True,
                    is_needs_human_receipt({"type": "receipt", "status": "needs_human", "reason": reason}),
                )
                self.assertIs(
                    False,
                    is_needs_human_receipt({
                        "type": "receipt",
                        "status": "backpressure",
                        "state": "retryable_failed",
                        "exit_code": 1,
                        "reason": reason,
                    }),
                )
                with self.assertRaises(AttributeError):
                    is_needs_human_receipt({
                        "type": "receipt",
                        "status": "backpressure",
                        "state": "retryable_failed",
                        "exit_code": 20,
                        "reason": reason,
                    })

    def test_node_id_is_read_only_when_require_fails(self):
        node = {
            "type": "implement",
            "repo": "example/repo",
            "source": {"plan_sha256": VALID_SHA, "approval": "appr-1"},
        }
        _validate_implement_size_reuses(node, {"reuses": ["basis"]})
        _validate_repo_for_owned_files(node, ["src/a.py"])
        _validate_implement_provenance(node)
        with self.assertRaises(GraphError) as missing_source:
            _validate_implement_provenance({"id": "impl-9"})
        self.assertEqual(missing_source.exception.code, "missing_plan_provenance")
        self.assertIn("impl-9", str(missing_source.exception))
        with self.assertRaises(GraphError) as bad_reuses:
            _validate_implement_size_reuses(
                {"id": "impl-9", "type": "implement"}, {"reuses": "nope"},
            )
        self.assertEqual(bad_reuses.exception.code, "missing_reuses_declaration")
        self.assertIn("impl-9", str(bad_reuses.exception))
        with self.assertRaises(GraphError) as missing_repo:
            _validate_repo_for_owned_files({"id": "impl-9", "repo": "  "}, ["src/a.py"])
        self.assertEqual(missing_repo.exception.code, "missing_repo")
        self.assertIn("impl-9", str(missing_repo.exception))


class SchedulerDurabilityLeaseAndFencingTests(unittest.TestCase):
    def test_batch_does_not_reclaim_two_failed_overlapping_writers(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            nodes = [make_node("alpha", ["shared.py"]), make_node("beta", ["shared.py"])]
            for node in nodes:
                claim = Scheduler([node], ledger).claim(node["id"], now=100)
                binding = {"node": node["id"], "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": node["id"]}
                ledger.append_many([dict(binding, type="submit", status="submitted"), dict(binding, type="receipt", status="failed", exit_code=1)])
            self.assertEqual(len(Scheduler(nodes, ledger).claim_batch(now=101)), 1)

    def test_ownership_release_marker_never_clears_live_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            scheduler = Scheduler([make_node("writer", ["shared.py"])], ledger)
            claim = scheduler.claim("writer", now=100)
            binding = {"node": "writer", "attempt": claim["attempt"], "fence": claim["fence"]}
            ledger.append_many([dict(binding, type="submit", status="submitted", sample_ref="ctx_writer"), dict(binding, type="release", status="ownership_released", reason="audit marker")])
            self.assertTrue(scheduler.claims["writer"]["active"])
            self.assertEqual(scheduler._replay_locked()["active_submits"]["writer"]["sample_ref"], "ctx_writer")

    def test_failed_and_needs_human_ownership_is_reacquired_only_when_available(self):
        for state, status, exit_code in (("failed", "failed", 1), ("retryable_failed", "backpressure", 20)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                ledger = Ledger(directory)
                first = make_node("first", ["src/shared.py"])
                second = make_node("second", ["src/shared.py"], graph="g-2")
                claim = Scheduler([first], ledger).claim("first", now=100)
                binding = {"node": "first", "graph": "g-1", "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": "synthetic-worker"}
                ledger.append(dict(binding, type="submit", status="submitted"))
                ledger.append(dict(binding, type="receipt", state=state, status=status, exit_code=exit_code, reason="needs_human" if exit_code == 20 else "failed"))
                scheduler = Scheduler([first, second], ledger)
                self.assertEqual([node["id"] for node in scheduler.ready()], ["second"])
                self.assertEqual(scheduler.claim("second", now=102)["attempt"], 1)
                with self.assertRaises(GraphError):
                    scheduler.claim("first", now=103)

    def test_cloud_writer_failed_receipt_with_confirmed_releases_allows_retry(self):
        from workro.scheduler import is_unconfirmed_writer_receipt

        for settled in (True, False):
            with self.subTest(settled=settled), tempfile.TemporaryDirectory() as directory:
                ledger = Ledger(directory)
                node = make_node("writer", ["src/app.py"])
                claim = Scheduler([node], ledger).claim("writer", now=100)
                binding = {"node": "writer", "graph": "g-1", "node_type": "implement", "placement": "claude_cloud",
                           "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": "sess_off_base"}
                sub = dict(binding, type="submit", state="submitted", status="submitted")
                rec = dict(binding, type="receipt", state="failed" if settled else "writer_unconfirmed", status="failed",
                           exit_code=1, reason="cursor_head_not_descendant")
                after = [rec]
                if settled:
                    after += [dict(binding, type="worker_release", status="released", reason="cursor_head_not_descendant"),
                              dict(binding, type="release", status="attempt_failed", reason="cursor_head_not_descendant")]
                ledger.append_many([sub, *after])
                self.assertEqual(is_unconfirmed_writer_receipt(rec, sub, following_events=after), not settled)
                scheduler = Scheduler([node], ledger)
                if settled:
                    self.assertEqual(scheduler.claim("writer", now=101)["attempt"], 2)
                else:
                    self.assertEqual(scheduler.ready(), [])
                    with self.assertRaises(GraphError):
                        scheduler.claim("writer", now=101)

    def test_check_overlaps_default_enforces_and_opt_out_allows_state_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(directory)
            first = make_node("first", ["src/shared.py"], graph="g-1")
            second = make_node("second", ["src/shared.py"], graph="g-2")
            claim = Scheduler([first], ledger).claim("first", now=100)
            with self.assertRaises(GraphError) as ctx:
                Scheduler([first, second], ledger)
            self.assertEqual(ctx.exception.code, "overlapping_owned_files")

            relaxed = Scheduler([first, second], ledger, check_overlaps=False)
            states = relaxed._replay_locked()["states"]
            self.assertEqual(states["first"]["status"], "claimed")
            self.assertEqual(states["first"]["fence"], claim["fence"])
            self.assertEqual(states["second"]["status"], "idle")

            ledger.append_many([
                {"type": "release", "status": "released", "node": "first", "graph": "g-1", "fence": claim["fence"], "attempt": claim["attempt"], "reason": "stale"},
                {"type": "release", "status": "released", "node": "second", "graph": "g-2", "reason": "stale"},
            ])
            cleared = Scheduler([first, second], ledger)
            self.assertEqual(cleared.ready(now=101), [])

    def test_p0_1_durable_replay_across_restart_and_second_instance(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"]), make_node("b", ["src/b.py"])]
            s1 = Scheduler(nodes, ledger)
            s2 = Scheduler(nodes, ledger)

            c1 = s1.claim("a", lease_seconds=600, now=100.0)
            self.assertEqual(c1["attempt"], 1)
            self.assertEqual(c1["fence"], 1)

            # Second pre-existing instance cannot re-claim 'a'
            self.assertEqual({n["id"] for n in s2.ready(now=100.0)}, {"b"})
            with self.assertRaises(GraphError):
                s2.claim("a", lease_seconds=600, now=100.0)

            # Restarted instance also sees 'a' claimed and fence preserved
            s3 = Scheduler(nodes, Ledger(d))
            self.assertEqual({n["id"] for n in s3.ready(now=100.0)}, {"b"})
            c2 = s3.claim("b", lease_seconds=600, now=101.0)
            self.assertEqual(c2["fence"], 2)

            # Every claim wrote a ledger event
            events = ledger.read_events()
            self.assertEqual([e["type"] for e in events], ["claim", "claim"])

    def test_p0_1_atomic_batch_claim_and_cross_process_exclusivity(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"]), make_node("b", ["src/b.py"])]
            sched = Scheduler(nodes, ledger)
            batch = sched.claim_batch(lease_seconds=600, now=100.0)
            self.assertEqual({c["node"] for c in batch}, {"a", "b"})
            self.assertEqual(len(ledger.read_events()), 2)
            # Second instance sees nothing ready
            self.assertEqual(Scheduler(nodes, Ledger(d)).ready(now=100.0), [])

        # Two OS processes racing to claim the same node: strictly 1 winner
        with tempfile.TemporaryDirectory() as d:
            nodes = [make_node("a", ["src/a.py"])]
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            procs = [
                ctx.Process(target=_concurrent_claim_worker, args=(d, nodes, q))
                for _ in range(2)
            ]
            for p in procs:
                p.start()
            for p in procs:
                p.join()
                self.assertEqual(p.exitcode, 0)
            results = [q.get(), q.get()]
            oks = [r for r in results if r[0] == "ok"]
            errs = [r for r in results if r[0] == "err"]
            self.assertEqual(len(oks), 1)
            self.assertEqual(len(errs), 1)

    def test_p0_2_now_not_frozen_at_init_and_heartbeat_extends_lease(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"])]
            # Passing now to __init__ must not be accepted (never frozen at init)
            with self.assertRaises(TypeError):
                Scheduler(nodes, ledger, now=100.0)

            sched = Scheduler(nodes, ledger)
            c = sched.claim("a", lease_seconds=50, now=100.0)
            self.assertEqual(c["lease_until"], 150.0)

            # Expire before lease_until does nothing
            self.assertEqual(sched.expire("a", "stopped", now=149.0), "not_expired")
            self.assertEqual(sched.ready(now=149.0), [])

            # Heartbeat extends lease_until and persists to ledger
            self.assertTrue(sched.heartbeat("a", lease_seconds=50, now=140.0))
            restarted = Scheduler(nodes, Ledger(d))
            self.assertEqual(restarted.claims["a"]["lease_until"], 190.0)
            # Heartbeat with stale fence is rejected and does not extend lease
            self.assertFalse(
                restarted.heartbeat("a", lease_seconds=500, now=145.0, fence=c["fence"] - 1)
            )
            self.assertEqual(restarted.claims["a"]["lease_until"], 190.0)
            # At 160 (past original 150, before extended 190), still not expired!
            self.assertEqual(restarted.expire("a", "stopped", now=160.0), "not_expired")

            # At 190, remote running keeps the slot
            self.assertEqual(restarted.expire("a", "running", now=190.0), "running")
            self.assertEqual(restarted.ready(now=190.0), [])

            # At 195, remote stopped writes release event and frees slot
            self.assertEqual(restarted.expire("a", "stopped", now=195.0), "released")
            events = ledger.read_events()
            self.assertEqual(events[-1]["type"], "release")
            self.assertEqual(events[-1]["node"], "a")

            # Next claim increments attempt (2) and fence monotonically and persists
            c2 = restarted.claim("a", lease_seconds=50, now=200.0)
            self.assertEqual(c2["attempt"], 2)
            self.assertGreater(c2["fence"], c["fence"])
            restarted2 = Scheduler(nodes, Ledger(d))
            self.assertEqual(restarted2.claims["a"]["attempt"], 2)

    def test_p0_2_unknown_submitted_marks_one_needs_you_and_keeps_slot_forever(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"]), make_node("b", ["src/b.py"])]
            sched = Scheduler(nodes, ledger)
            c = sched.claim("a", lease_seconds=10, now=100.0)

            res = sched.expire("a", "unknown", now=110.0)
            self.assertEqual(res, "unknown_submitted")
            self.assertEqual(len(sched.needs_you_reports), 1)
            self.assertEqual(sched.needs_you_reports[0]["node"], "a")

            # Repeated expire() does not free slot or duplicate Needs-you report
            self.assertEqual(sched.expire("a", "unknown", now=200.0), "unknown_submitted")
            self.assertEqual(sched.expire("a", "stopped", now=250.0), "unknown_submitted")
            self.assertEqual(len(sched.needs_you_reports), 1)
            unknown_events = [
                e for e in ledger.read_events() if e["type"] == "unknown_submitted"
            ]
            self.assertEqual(len(unknown_events), 1)

            # Slot kept forever even after restart: never in ready(), never re-claimable
            restarted = Scheduler(nodes, Ledger(d))
            self.assertEqual({n["id"] for n in restarted.ready(now=500.0)}, {"b"})
            with self.assertRaises(GraphError):
                restarted.claim("a", lease_seconds=10, now=500.0)
            # Heartbeat on unknown_submitted also rejected
            self.assertFalse(restarted.heartbeat("a", lease_seconds=10, now=500.0))

    def test_p0_3_complete_rejects_stale_fence_and_unknown_submitted_writes_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"]), make_node("b", ["src/b.py"], deps=["a"])]
            sched = Scheduler(nodes, ledger)
            c1 = sched.claim("a", lease_seconds=10, now=100.0)
            sched.expire("a", "stopped", now=110.0)
            c2 = sched.claim("a", lease_seconds=10, now=120.0)
            self.assertGreater(c2["fence"], c1["fence"])

            # Stale fence discarded and complete() rejects without changing state
            self.assertFalse(sched.accept_receipt("a", c1["fence"]))
            before_count = len(ledger.read_events())
            with self.assertRaises(GraphError) as ctx_stale:
                sched.complete("a", c1["fence"], now=125.0)
            self.assertEqual(ctx_stale.exception.code, "stale_fence")
            self.assertEqual(len(ledger.read_events()), before_count)
            self.assertFalse(sched.claims["a"]["done"])

            # Valid fence WITHOUT dispatch/submit must refuse (E1: never synthesize submit or receipt)
            self.assertTrue(sched.accept_receipt("a", c2["fence"]))
            ledger_path = Path(d) / "ledger.jsonl"
            before_bytes = ledger_path.read_bytes()
            with self.assertRaises(GraphError) as ctx_no_sub:
                sched.complete("a", c2["fence"], actual={"family": "openai"}, now=126.0)
            self.assertEqual(ctx_no_sub.exception.code, "missing_submit")
            self.assertFalse(sched.claims["a"]["done"])
            self.assertEqual(ledger_path.read_bytes(), before_bytes)

            # Submit alone without a bound success receipt also refuses without writing ledger
            dispatch_id = f"ctx_test_a_{c2['attempt']}_{c2['fence']}"
            ledger.append({
                "type": "submit", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c2["attempt"], "fence": c2["fence"], "timestamp": 125.5,
                "state": "submitted", "status": "submitted", "sample_ref": dispatch_id,
            })
            before_bytes = ledger_path.read_bytes()
            with self.assertRaises(GraphError) as ctx_no_rec:
                sched.complete("a", c2["fence"], actual={"family": "openai"}, now=126.0)
            self.assertEqual(ctx_no_rec.exception.code, "missing_receipt")
            self.assertFalse(sched.claims["a"]["done"])
            self.assertEqual(ledger_path.read_bytes(), before_bytes)

            # Real bound receipt completes the node, unlocking dependent 'b'; complete() confirms it
            ledger.append({
                "type": "receipt", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c2["attempt"], "fence": c2["fence"], "timestamp": 126.0,
                "state": "completed", "status": "completed", "exit_code": 0,
                "sample_ref": dispatch_id, "family": "openai", "account": "acct-a1",
            })
            receipt = sched.complete("a", c2["fence"], now=126.0)
            self.assertEqual(receipt["type"], "receipt")
            self.assertEqual(ledger.read_events()[-1]["type"], "receipt")
            # Expire on a done node must do nothing
            self.assertEqual(sched.expire("a", "stopped", now=999.0), "done")
            self.assertEqual({n["id"] for n in sched.ready(now=127.0)}, {"b"})

            # unknown_submitted node rejects complete() even with matching fence
            cb = sched.claim("b", lease_seconds=10, now=130.0)
            sched.expire("b", "unknown", now=140.0)
            before_count = len(ledger.read_events())
            self.assertFalse(sched.accept_receipt("b", cb["fence"]))
            with self.assertRaises(GraphError) as ctx_unk:
                sched.complete("b", cb["fence"], now=145.0)
            self.assertEqual(ctx_unk.exception.code, "unknown_submitted_locked")
            self.assertEqual(len(ledger.read_events()), before_count)
            self.assertFalse(sched.claims["b"]["done"])

    def test_b6_failed_receipt_followed_by_unknown_submitted_excluded_from_ready_and_claim(self):
        """B6 scheduler guard: failed receipt is retryable alone, but followed by unknown_submitted stays excluded from ready() and claim()."""
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [make_node("a", ["src/a.py"]), make_node("b", ["src/b.py"])]
            sched = Scheduler(nodes, ledger)
            c1 = sched.claim("a", lease_seconds=10, now=100.0)
            ledger.append({
                "type": "submit", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c1["attempt"], "fence": c1["fence"], "timestamp": 101.0,
                "state": "submitted", "status": "submitted", "sample_ref": "ctx_b6_sched",
            })
            ledger.append({
                "type": "receipt", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c1["attempt"], "fence": c1["fence"], "timestamp": 102.0,
                "state": "failed", "status": "failed", "exit_code": 1,
                "sample_ref": "ctx_b6_sched", "family": "openai", "account": "acct-a1",
            })
            # Control: failed receipt alone leaves node retryable in ready().
            self.assertEqual({n["id"] for n in sched.ready(now=103.0)}, {"a", "b"})

            # After worker_release(release_failed) + unknown_submitted, node 'a' stays locked and excluded from ready() even across restart.
            ledger.append({
                "type": "worker_release", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c1["attempt"], "fence": c1["fence"], "timestamp": 103.0,
                "state": "release_failed", "status": "release_failed", "reason": "worker_stop_nonzero",
                "sample_ref": "ctx_b6_sched",
            })
            ledger.append({
                "type": "unknown_submitted", "node": "a", "graph": "g-1", "node_type": "implement",
                "attempt": c1["attempt"], "fence": c1["fence"], "timestamp": 103.5,
                "state": "unknown_submitted", "status": "unknown_submitted", "reason": "worker_stop_nonzero",
                "sample_ref": "ctx_b6_sched",
            })
            restarted = Scheduler(nodes, Ledger(d))
            self.assertEqual({n["id"] for n in restarted.ready(now=200.0)}, {"b"})
            with self.assertRaises(GraphError):
                restarted.claim("a", lease_seconds=10, now=200.0)


class SchedulerReviewExclusionBackpressureFillAndRedTests(unittest.TestCase):
    def test_sibling_excluded_on_route_before_receipt(self):
        for ending in ("release", "reject", "receipt", "needs_human", "unconfirmed", "unknown_submitted",
                       "mismatch", "missing_model", "bad_submit", "bad_receipt"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as state:
                ledger = Ledger(state)
                writer = make_node("w", risk="high")
                primary = make_node("p", typ="review", deps=["w"], review_role="blind_primary")
                secondary = make_node("s", typ="review", deps=["w"], review_role="blind_secondary")
                security = make_node("sec", typ="review", deps=["w"], review_role="security")
                scheduler = Scheduler([writer, primary, secondary, security], ledger)
                record_bound_completion(ledger, scheduler, "w", scheduler.claim("w", now=1),
                                        actual={"family": "openai", "model": "gpt-5.4"})
                claim = scheduler.claim("p", now=120)
                common = {"node": "p", "fence": claim["fence"], "attempt": claim["attempt"], "sample_ref": "ctx_review"}
                route = {"type": "route", "family": "anthropic", **common}
                if ending != "missing_model":
                    route["model"] = "gpt-5.4" if ending == "mismatch" else "claude-sonnet-4-6"
                ledger.append(route)
                if ending not in {"mismatch", "missing_model"}:
                    self.assertEqual(scheduler.review_exclusion("s")["excluded"], {"openai", "anthropic"})
                    self.assertEqual(scheduler.review_exclusion("s")["required_reviewer_families"], 1)
                self.assertEqual(scheduler.review_exclusion("sec")["excluded"], {"openai"})
                if ending in {"receipt", "needs_human", "unconfirmed", "bad_receipt", "bad_submit"}:
                    ledger.append({"type": "submit", "status": "submitted", "family": "google" if ending == "bad_submit" else "anthropic", **common})
                if ending in {"release", "reject", "unknown_submitted"}:
                    ledger.append({"type": ending, **common})
                elif ending == "needs_human":
                    ledger.append({"type": "receipt", "status": "needs_human", "exit_code": 20, **common})
                elif ending == "unconfirmed":
                    ledger.append_many([
                        {"type": "receipt", "state": "writer_unconfirmed", "status": "needs_human", "exit_code": 20, **common},
                        {"type": "release", "status": "ownership_released", **common},
                    ])
                elif ending in {"receipt", "bad_receipt"}:
                    ledger.append({"type": "receipt", "status": "failed" if ending == "receipt" else "completed",
                                   "exit_code": 1 if ending == "receipt" else 0, "family": "google", **common})
                if ending in {"release", "reject", "receipt", "needs_human"}:
                    self.assertEqual(scheduler.review_exclusion("s")["excluded"], {"openai"})
                    self.assertEqual(scheduler.review_exclusion("s")["required_reviewer_families"], 2)
                elif ending in {"unknown_submitted", "unconfirmed"}:
                    self.assertEqual(scheduler.review_exclusion("s")["excluded"], {"openai", "anthropic"})
                else:
                    self.assertEqual(scheduler.review_exclusion("s")["reason"], "unverifiable_sibling_family")
                    ledger.append({"type": "reject", **common})
                    self.assertFalse(scheduler.review_exclusion("s")["blocked"])

    def test_siblings_sharing_high_risk_implement_exclude_across_extra_deps(self):
        self._assert_multi_writer_exclusion()

    def test_upstream_unions_review_of_and_implement_hard_deps(self):
        self._assert_multi_writer_exclusion()

    def _assert_multi_writer_exclusion(self):
        high = make_node("high", risk="high", actual={"family": "openai", "model": "gpt-5.4"})
        low = make_node("low", actual={"family": "google", "model": "gemini-3"})
        primary = make_node("primary", typ="review", risk="small", deps=["high", "low"], review_of="high",
                            actual={"family": "anthropic", "model": "claude-sonnet-4-6"})
        secondary = make_node("secondary", typ="review", deps=["high"])
        transitive = make_node("via", typ="review", deps=["middle"], review_role="security")
        middle = make_node("middle", typ="diagnose", deps=["high"])
        by_id = {node["id"]: node for node in (high, low, primary, secondary, transitive, middle)}
        self.assertEqual(resolve_review_exclusion(primary, by_id)["excluded"], {"openai", "google"})
        self.assertEqual(resolve_review_exclusion(secondary, by_id)["excluded"], {"openai", "anthropic"})
        self.assertEqual(resolve_review_exclusion(transitive, by_id)["excluded"], {"openai"})
        del low["actual"]
        self.assertTrue(resolve_review_exclusion(primary, by_id)["blocked"])

    def test_review_writer_family_missing_unknown_and_invalid_fail_closed(self):
        for family in (None, "unknown", "bogus"):
            node = make_node("review", typ="review", risk="normal", writer={"actual_family": family, "verified": True, "verified_by": "ledger", "status": "verified"}, stages=[{"name": "review"}], hard_deps=[])
            result = resolve_review_exclusion(node, {"review": node})
            self.assertTrue(result["blocked"], family)
            self.assertEqual(result["reason"], "unknown_writer_family")

    def test_high_risk_external_writer_keeps_two_family_requirement(self):
        node = make_node("review", typ="review", risk="high", writer={"actual_family": "google", "verified": True, "verified_by": "ledger", "status": "verified"}, stages=[{"name": "review"}], hard_deps=[])
        result = resolve_review_exclusion(node, {"review": node}, candidate_families={"google", "anthropic"})
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "insufficient_distinct_reviewer_families")

    def test_p0_5_review_exclusion_derives_from_actual_and_blocks_unknowns(self):
        # 1. Verified actual.family excludes only writer's actual family
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal")
            sched = Scheduler(
                [w, r],
                ledger,
                candidate_families={"openai", "anthropic", "google", "xai"},
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, actual={"family": "openai"}, now=110.0)
            ready = sched.ready(now=111.0)
            self.assertEqual([n["id"] for n in ready], ["r1"])
            self.assertEqual(ready[0]["exclude_families"], ["openai"])

            # Survives restart (actual.family replayed from receipt event)
            restarted = Scheduler(
                [w, r],
                Ledger(d),
                candidate_families={"openai", "anthropic", "google", "xai"},
            )
            ready2 = restarted.ready(now=112.0)
            self.assertEqual([n["id"] for n in ready2], ["r1"])
            self.assertEqual(ready2[0]["exclude_families"], ["openai"])

        # 2. Unknown actual family + unknown or empty gateway group => BLOCK review
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node(
                "w1",
                ["src/a.py"],
                route={"family": "openai", "group": "auto/mystery"},
            )
            r = make_node("r1", [], deps=["w1"], typ="review")
            sched = Scheduler(
                [w, r],
                ledger,
                gateway_groups={"auto/empty": []},
                candidate_families={"openai", "anthropic", "google"},
            )
            cw = sched.claim("w1", now=100.0)
            # Completed without verified actual.family
            record_bound_completion(ledger, sched, "w1", cw, now=110.0)
            self.assertEqual(sched.ready(now=111.0), [])
            self.assertIn("r1", sched.blocked_reviews(now=111.0))
            with self.assertRaises(GraphError):
                sched.claim("r1", now=111.0)

        # Empty gateway group also blocks
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node(
                "w1",
                ["src/a.py"],
                route={"family": "openai", "group": "auto/empty"},
            )
            r = make_node("r1", [], deps=["w1"], typ="review")
            sched = Scheduler(
                [w, r],
                ledger,
                gateway_groups={"auto/empty": []},
                candidate_families={"openai", "anthropic", "google"},
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, now=110.0)
            self.assertEqual(sched.ready(now=111.0), [])

        # 3. Unknown actual family + known non-empty gateway group excludes requested + group
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node(
                "w1",
                ["src/a.py"],
                route={"family": "openai", "model": "gpt-5.4", "group": "auto/codex"},
            )
            r = make_node("r1", [], deps=["w1"], typ="review")
            sched = Scheduler(
                [w, r],
                ledger,
                gateway_groups={"auto/codex": ["openai", "xai"]},
                candidate_families={"openai", "xai", "google"},
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, now=110.0)
            ready = sched.ready(now=111.0)
            self.assertEqual([n["id"] for n in ready], ["r1"])
            self.assertEqual(ready[0]["exclude_families"], ["openai", "xai"])
            self.assertEqual(ready[0]["eligible_families"], ["google"])

        # 4. Nothing left after exclusion => BLOCK review
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node(
                "w1",
                ["src/a.py"],
                route={"family": "openai", "model": "gpt-5.4", "group": "auto/codex"},
            )
            r = make_node("r1", [], deps=["w1"], typ="review")
            sched = Scheduler(
                [w, r],
                ledger,
                gateway_groups={"auto/codex": ["openai", "xai"]},
                candidate_families={"openai", "xai"},
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, now=110.0)
            self.assertEqual(sched.ready(now=111.0), [])
            self.assertEqual(
                sched.blocked_reviews(now=111.0)["r1"], "no_eligible_reviewer_family"
            )

        # 5. Direct helper never trusts a spoofed exclude_family on review node
        spoofed = make_node("r1", [], deps=["w1"], typ="review", exclude_family="google")
        writer = make_node("w1", ["src/a.py"], actual={"family": "openai", "model": "gpt-5.4"})
        excl = resolve_review_exclusion(
            spoofed,
            {"w1": writer, "r1": spoofed},
            candidate_families={"openai", "google", "xai"},
        )
        self.assertEqual(excl["excluded"], frozenset({"openai"}))
        self.assertNotIn("google", excl["excluded"])

        # 6. High risk needs 2 distinct non-writer families; <2 blocks; blind_secondary excludes blind_primary
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = generate_review_nodes([make_node("w1", ["src/a.py"], risk="high")])
            sched = Scheduler(
                nodes,
                ledger,
                candidate_families={"openai", "google"},  # only 1 left after excluding openai
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, actual={"family": "openai", "model": "gpt-5.4"}, now=110.0)
            self.assertEqual([node["review_role"] for node in sched.ready(now=111.0)], ["security"])

        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = generate_review_nodes([make_node("w1", ["src/a.py"], risk="high")])
            sched = Scheduler(
                nodes,
                ledger,
                candidate_families={"openai", "google", "xai"},
            )
            cw = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", cw, actual={"family": "openai", "model": "gpt-5.4"}, now=110.0)
            c_b1 = sched.claim("rev-w1-blind-1", now=111.0)
            record_bound_completion(
                ledger, sched, "rev-w1-blind-1", c_b1, actual={"family": "google", "model": "gemini-3"}, now=120.0
            )
            by_id = {n["id"]: n for n in sched.ready(now=121.0)}
            self.assertEqual(by_id["rev-w1-blind-2"]["exclude_families"], ["google", "openai"])
            self.assertEqual(by_id["rev-w1-blind-2"]["eligible_families"], ["xai"])

    def test_p1_backpressure_claim_batch_enforces_stacked_prep_limit_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            n_stack1 = make_node("s1", ["src/s1.py"], stack=1)
            n_impl0 = make_node("i0", ["src/i0.py"], stack=0)
            n_diag = make_node("d1", [], typ="diagnose")
            sched = Scheduler([n_impl0, n_stack1, n_diag], ledger)
            batch = sched.claim_batch(now=100.0)
            claimed_ids = {c["node"] for c in batch}
            # Claims diagnose + first legal stack_depth=1 node, stops before second implement i0
            self.assertEqual(claimed_ids, {"d1", "s1"})
            self.assertEqual(sched.ready(now=101.0), [])

    def test_p1_backpressure_never_starves_first_stack_depth_1_node(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            n_stack1 = make_node("s1", ["src/s1.py"], stack=1)
            n_impl0 = make_node("i0", ["src/i0.py"], stack=0)
            n_diag = make_node("d1", [], typ="diagnose")
            sched = Scheduler([n_stack1, n_impl0, n_diag], ledger)

            # First legal stack_depth=1 node MUST NOT be starved
            ready_ids = [n["id"] for n in sched.ready(now=100.0)]
            self.assertIn("s1", ready_ids)

            # Claiming s1 makes active stacked prep layers == 1 => blocks new implement nodes
            cs1 = sched.claim("s1", now=100.0)
            ready_after = [n["id"] for n in sched.ready(now=101.0)]
            self.assertEqual(ready_after, ["d1"])
            with self.assertRaises(GraphError):
                sched.claim("i0", now=101.0)

            # Completing s1 lifts stacked prep backpressure => i0 becomes ready
            record_bound_completion(ledger, sched, "s1", cs1, now=110.0)
            self.assertIn("i0", [n["id"] for n in sched.ready(now=111.0)])

            # review_drafts == 3 allowed, review_drafts == 4 blocks implement but keeps diagnose
            sched.review_drafts = 3
            self.assertIn("i0", [n["id"] for n in sched.ready(now=112.0)])
            sched.review_drafts = 4
            self.assertEqual([n["id"] for n in sched.ready(now=112.0)], ["d1"])
            with self.assertRaises(GraphError):
                sched.claim("i0", now=112.0)

    def test_p1_fill_order_overflow_ci_priority_0_and_invalid_mainline_shelved(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            w = make_node("w0", ["src/w0.py"])
            r = make_node("r0", [], deps=["w0"], typ="review")
            ov = make_node("ov0", [], typ="replay", overflow_ci=True)
            diag = make_node("d0", [], typ="diagnose")
            impl = make_node("i0", ["src/i0.py"])
            no_mainline_impl = make_node("shelved-i", ["src/sh.py"], mainline="")
            no_mainline_diag = make_node("shelved-d", [], typ="diagnose", mainline=None)

            sched = Scheduler(
                [impl, diag, ov, w, r, no_mainline_impl, no_mainline_diag],
                ledger,
                candidate_families={"openai", "google"},
            )
            # Complete w0 so review r0 is ready
            cw = sched.claim("w0", now=100.0)
            record_bound_completion(ledger, sched, "w0", cw, actual={"family": "openai"}, now=105.0)

            ready = sched.ready(now=106.0)
            ready_ids = [n["id"] for n in ready]
            # Shelved nodes without valid mainline must not appear or be claimable
            self.assertNotIn("shelved-i", ready_ids)
            self.assertNotIn("shelved-d", ready_ids)
            self.assertEqual(sched.shelved_mainline_nodes, frozenset({"shelved-i", "shelved-d"}))
            with self.assertRaises(GraphError) as ctx:
                sched.claim("shelved-i", now=106.0)
            self.assertEqual(ctx.exception.code, "node_shelved_no_mainline")

            # Priority 0: overflow_ci & review before Priority 1: diagnose before Priority 2: implement
            self.assertEqual(set(ready_ids[:2]), {"r0", "ov0"})
            self.assertEqual(ready_ids[2], "d0")
            self.assertEqual(ready_ids[3], "i0")

    def test_p1_rule7_record_red_validates_shelves_at_3_keeps_sample_and_r3_does_not_count(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            n = make_node("i1", ["src/a.py"], feature="feat-login")
            sched = Scheduler([n], ledger)

            # Invalid classification rejected
            with self.assertRaises(GraphError) as ctx:
                sched.record_red("feat-login", "flaky", now=100.0)
            self.assertEqual(ctx.exception.code, "invalid_red_class")

            # R3 fixture via record_failure classifies as infra_red and never counts
            with open(FIXTURE_R3, "r", encoding="utf-8") as fh:
                r3 = json.load(fh)
            for t in range(5):
                self.assertEqual(classify_failure(r3), "infra_red")
                self.assertFalse(
                    sched.record_failure(
                        "feat-login", r3, sample_ref="ci-job-r3", now=100.0 + t
                    )
                )
            self.assertEqual([x["id"] for x in sched.ready(now=110.0)], ["i1"])

            # 3 test_red rounds shelve feature key and retain minimal failure sample ref
            self.assertFalse(
                sched.record_red("feat-login", "test_red", sample_ref="fail-sample-1", now=120.0)
            )
            self.assertFalse(
                sched.record_red("feat-login", "test_red", sample_ref="fail-sample-2", now=121.0)
            )
            self.assertTrue(
                sched.record_red("feat-login", "test_red", sample_ref="fail-sample-3", now=122.0)
            )

            # Shelved feature refused by ready() and claim()
            self.assertEqual(sched.ready(now=123.0), [])
            with self.assertRaises(GraphError) as ctx_sh:
                sched.claim("i1", now=123.0)
            self.assertEqual(ctx_sh.exception.code, "feature_shelved")
            self.assertEqual(
                sched.shelved_features["feat-login"]["sample_ref"], "fail-sample-3"
            )

            # Shelving + minimal failure sample reference persist across restart
            restarted = Scheduler([n], Ledger(d))
            self.assertEqual(restarted.ready(now=124.0), [])
            self.assertEqual(
                restarted.shelved_features["feat-login"]["sample_ref"], "fail-sample-3"
            )
            with self.assertRaises(GraphError):
                restarted.claim("i1", now=124.0)

    def test_soft_order_does_not_block_ready(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            a = make_node("a", ["src/a.py"])
            b = make_node("b", ["src/b.py"], soft_order=["a"])
            sched = Scheduler([a, b], ledger)
            self.assertEqual({n["id"] for n in sched.ready(now=100.0)}, {"a", "b"})

    def test_review_exclusion_uses_submit_family_never_receipt_self_report(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            nodes = [
                make_node("w1", ["src/a.py"]),
                make_node("rev-w1", [], deps=["w1"], typ="review", review_of="w1"),
            ]
            sched = Scheduler(nodes, ledger)
            cw = sched.claim("w1", now=100.0)
            did = "ctx_sub_fam_1"
            ledger.append_many([
                {
                    "type": "submit", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": cw["attempt"], "fence": cw["fence"], "timestamp": 101.0,
                    "state": "submitted", "status": "submitted", "sample_ref": did,
                    "family": "openai",
                },
                {
                    "type": "receipt", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": cw["attempt"], "fence": cw["fence"], "timestamp": 102.0,
                    "state": "completed", "status": "completed", "exit_code": 0,
                    "sample_ref": did, "family": "google",
                },
            ])
            excl = sched.review_exclusion("rev-w1", now=103.0)
            self.assertFalse(excl["blocked"])
            self.assertEqual(excl["excluded"], frozenset({"openai"}))
            self.assertIn("google", excl["eligible"])

        # Submit without family must NOT fall back to receipt's self-reported family.
        with tempfile.TemporaryDirectory() as d2:
            ledger2 = Ledger(d2)
            nodes2 = [
                make_node("w1", ["src/a.py"]),
                make_node("rev-w1", [], deps=["w1"], typ="review", review_of="w1"),
            ]
            sched2 = Scheduler(nodes2, ledger2)
            cw2 = sched2.claim("w1", now=100.0)
            did2 = "ctx_sub_nofam_1"
            ledger2.append_many([
                {
                    "type": "submit", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": cw2["attempt"], "fence": cw2["fence"], "timestamp": 101.0,
                    "state": "submitted", "status": "submitted", "sample_ref": did2,
                },
                {
                    "type": "receipt", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": cw2["attempt"], "fence": cw2["fence"], "timestamp": 102.0,
                    "state": "completed", "status": "completed", "exit_code": 0,
                    "sample_ref": did2, "family": "google",
                },
            ])
            excl2 = sched2.review_exclusion("rev-w1", now=103.0)
            self.assertTrue(excl2["blocked"])
            self.assertEqual(excl2["reason"], "unknown_writer_family_and_gateway_group")



class DeclaredBatchOrderTests(unittest.TestCase):
    """w4live: batch-validated depends_on edges must also order nodes at node level."""

    SHARED = "tests/test_claude_cloud_dispatch_script.py"

    def setUp(self):
        from tests import config_test_dir
        from unittest.mock import patch
        self.tmp = config_test_dir()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("WORKRO_NEXT_NODE", None)
        self.state = os.path.join(self.tmp.name, "state")
        self.handover = os.path.join(self.tmp.name, "handover.json")

    def invoke(self, *args, next_node=None):
        import io
        from unittest.mock import patch
        from workro import cli
        out, err = io.StringIO(), io.StringIO()
        extra = {"WORKRO_NEXT_NODE": next_node} if next_node else {}
        with patch("sys.stdout", out), patch("sys.stderr", err), patch.dict(os.environ, extra):
            code = cli.main(["--state-dir", self.state, *args])
        return code, [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue()

    def intake(self, item_ref, **changes):
        record = {
            "item_ref": item_ref, "repo": "example/repo", "acceptance": ["checks pass"],
            "data_level": "normal", "risk_tier": "normal", "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement", "source": {"plan_sha256": VALID_SHA, "approval": "approval-1"},
        }
        record.update(changes)
        record = {key: value for key, value in record.items() if value is not None}
        Path(self.handover).write_text(json.dumps(record), encoding="utf-8")
        code, _rows, err = self.invoke("intake-handover", self.handover)
        self.assertEqual(code, 0, err)

    def plan(self, item_ref):
        return self.invoke("plan", item_ref)

    def run_writer(self, node, family="openai"):
        code, rows, err = self.invoke("next", next_node=node)
        self.assertEqual((code, rows[0].get("node")), (0, node), err)
        common = {"node": node, "model": "gpt-5.4", "family": family, "sample_ref": f"ctx_{node}",
                  "attempt": rows[0]["attempt"], "fence": rows[0]["fence"]}
        Ledger(self.state).append_many([
            {"type": "route", **common}, {"type": "submit", "status": "submitted", **common},
            {"type": "receipt", "status": "completed", "exit_code": 0, **common},
        ])

    def manifest(self, *, ordered=True):
        from workro import plan_check
        t02 = {"id": "w4-t02", "task_file": "t02.md", "title": "t02",
               "allowed_files": [self.SHARED, "scripts/claude_cloud_dispatch.sh"],
               "owned_interfaces": ["claude_cloud_dispatch.dispatch"]}
        t04 = {"id": "w4-t04", "task_file": "t04.md", "title": "t04", "allowed_files": ["src/w4_four.py"]}
        t08 = {"id": "w4-t08", "task_file": "t08.md", "title": "t08",
               "allowed_files": [self.SHARED, "src/w4_eight.py"], "imports": ["claude_cloud_dispatch.dispatch"]}
        if ordered:
            t08["depends_on"] = [{"id": "w4-t02", "evidence": {"kind": "interface", "ref": "claude_cloud_dispatch.dispatch"}}]
        specs = [t02, t04, t08]
        if ordered:
            self.assertEqual(plan_check.check_parallel(specs, plan=True), [])
        entries = {spec["id"]: (int(spec["id"][-2:]), f"{spec['id']}.json", spec) for spec in specs}
        node_map = plan_check.record_manifest_nodes(Ledger(self.state), "w4live", entries,
                                                     plan_check.dependency_graph(specs))
        self.assertEqual(node_map["w4-t08"], "w4live-8-impl")

    def seed_parent_and_unrelated_writer(self):
        self.intake("w4live-2-impl", owned_files=[self.SHARED, "scripts/claude_cloud_dispatch.sh"])
        self.assertEqual(self.plan("w4live-2-impl")[0], 0)
        self.run_writer("w4live-2-impl")
        self.intake("w4live-4-impl", owned_files=["src/w4_four.py"])
        self.assertEqual(self.plan("w4live-4-impl")[0], 0)
        self.run_writer("w4live-4-impl")

    def plan_unrelated_review(self):
        self.intake("w4live-4-rev", kind="review", writer_node={"id": "w4live-4-impl", "type": "implement", "risk": "normal",
                                                              "actual_family": "openai", "mainline": "w4live-4-impl"},
                    source=None)
        return self.plan("w4live-4-rev")

    def test_declared_t02_t08_edge_orders_overlap_and_review_plan_still_succeeds(self):
        self.manifest(ordered=True)
        self.seed_parent_and_unrelated_writer()
        self.intake("w4live-8-impl", owned_files=[self.SHARED, "src/w4_eight.py"])
        self.assertEqual(self.plan("w4live-8-impl")[0], 0)
        code, rows, err = self.invoke("next", next_node="w4live-8-impl")
        self.assertEqual(code, 0, err)
        self.assertEqual(rows[0].get("node"), "w4live-8-impl")
        code, rows, err = self.plan_unrelated_review()
        self.assertEqual((code, rows), (0, [{"accepted": True, "nodes": ["w4live-4-rev"]}]), err)
        # Ordering lives in the scheduler; the handover node itself keeps no injected hard_deps.
        from workro import cli
        events = Ledger(self.state).read_events()
        self.assertEqual(cli._scheduler_for(events, Ledger(self.state)).nodes["w4live-8-impl"]["hard_deps"], [])

    def test_declared_edge_waits_for_parent_acceptance(self):
        self.manifest(ordered=True)
        self.intake("w4live-2-impl", owned_files=[self.SHARED])
        self.intake("w4live-8-impl", owned_files=[self.SHARED, "src/w4_eight.py"])
        for node in ("w4live-2-impl", "w4live-8-impl"):
            self.assertEqual(self.plan(node)[0], 0)
        code, rows, _ = self.invoke("next", next_node="w4live-8-impl")
        self.assertEqual((code, rows[0].get("claimable")), (0, False))
        self.run_writer("w4live-2-impl")
        self.assertEqual(self.invoke("next", next_node="w4live-8-impl")[1][0].get("node"), "w4live-8-impl")

    def test_undeclared_overlap_still_rejected_and_terminal_failure_stops_poisoning(self):
        self.manifest(ordered=False)
        self.seed_parent_and_unrelated_writer()
        self.intake("w4live-8-impl", owned_files=[self.SHARED, "src/w4_eight.py"])
        self.assertEqual(self.plan("w4live-8-impl")[0], 0)
        code, _rows, err = self.invoke("next", next_node="w4live-8-impl")
        self.assertNotEqual(code, 0)
        self.assertIn("overlapping_owned_files", err)
        # The batch driver records the rejected task as terminally failed.
        Ledger(self.state).append({"type": "supervisor_message", "graph": "w4live", "feature": "w4-t08",
                                   "sample_ref": "w4live-8", "status": "failed"})
        code, rows, err = self.plan_unrelated_review()
        self.assertEqual((code, rows), (0, [{"accepted": True, "nodes": ["w4live-4-rev"]}]), err)
        # A terminal node is still never claimable over the live owner.
        code, rows, _ = self.invoke("next", next_node="w4live-8-impl")
        self.assertEqual((code, rows[0].get("claimable")), (0, False))

    def test_resumed_batch_task_overlap_is_checked_again(self):
        self.manifest(ordered=False)
        self.seed_parent_and_unrelated_writer()
        self.intake("w4live-8-impl", owned_files=[self.SHARED])
        self.assertEqual(self.plan("w4live-8-impl")[0], 0)
        history = Ledger(self.state)
        base = {"type": "supervisor_message", "graph": "w4live", "feature": "w4-t08", "sample_ref": "w4live-8"}
        history.append_many([{**base, "status": "skipped"}, {**base, "status": "planned"}])
        with self.assertRaises(GraphError) as ctx:
            Scheduler([{"id": nid, "type": "implement", "repo": "example/repo", "owned_files": [self.SHARED],
                        "source": {"plan_sha256": VALID_SHA, "approval": "approval-1"}}
                       for nid in ("w4live-2-impl", "w4live-8-impl")], history)
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")


class SecuritySeatExclusionTests(unittest.TestCase):
    """The security seat of a high-risk writer, routed after both blind reviews returned."""

    BLIND = (("p", "anthropic", "claude-sonnet-4-6"), ("s", "google", "gemini-3"))

    def reviewed_writer(self, state, *, blind=BLIND, **scheduler_args):
        ledger = Ledger(state)
        nodes = [make_node("w", risk="high")] + [
            make_node(node, typ="review", deps=["w"], review_role=role)
            for node, role in (("p", "blind_primary"), ("s", "blind_secondary"), ("sec", "security"))
        ]
        scheduler = Scheduler(nodes, ledger, **scheduler_args)
        record_bound_completion(ledger, scheduler, "w", scheduler.claim("w", now=1),
                                actual={"family": "openai", "model": "gpt-5.4"})
        for offset, (node, family, model) in enumerate(blind):
            record_bound_completion(ledger, scheduler, node, scheduler.claim(node, now=120 + offset),
                                    actual={"family": family, "model": model}, now=130 + offset)
        return ledger, scheduler

    def test_f6_security_seat_excludes_writer_and_both_blind_families(self):
        with tempfile.TemporaryDirectory() as state:
            _, scheduler = self.reviewed_writer(os.path.realpath(state))
            detail = scheduler.review_exclusion("sec")
            self.assertEqual(detail["excluded"], {"openai", "anthropic", "google"})
            self.assertEqual(detail["eligible"], {"xai", "cursor"})
            self.assertEqual((detail["blocked"], detail["reason"], detail["required_reviewer_families"]), (False, None, 1))
            self.assertEqual((detail["live_sibling"], detail["sibling_last_resort"], detail["sibling_accounts"]),
                             (True, False, frozenset()))
            ready = {node["id"]: node for node in scheduler.ready(now=200)}
            self.assertEqual(ready["sec"]["exclude_families"], ["anthropic", "google", "openai"])

    def test_security_seat_counts_only_blind_reviews_that_returned(self):
        with tempfile.TemporaryDirectory() as state:
            ledger, scheduler = self.reviewed_writer(os.path.realpath(state), blind=self.BLIND[:1])
            detail = scheduler.review_exclusion("sec")
            self.assertEqual(detail["excluded"], {"openai", "anthropic"})
            self.assertEqual((detail["live_sibling"], detail["sibling_last_resort"], detail["sibling_accounts"]),
                             (False, False, frozenset()))
            claim = scheduler.claim("s", now=140)
            ledger.append({"type": "route", "node": "s", "family": "google", "model": "gemini-3",
                           "fence": claim["fence"], "attempt": claim["attempt"]})
            detail = scheduler.review_exclusion("sec")
            self.assertEqual(detail["excluded"], {"openai", "anthropic"})
            self.assertEqual((detail["live_sibling"], detail["sibling_last_resort"], detail["sibling_accounts"]),
                             (False, False, frozenset()))

    def test_security_seat_last_resort_metadata_and_pending_blind_gate(self):
        with tempfile.TemporaryDirectory() as state:
            ledger = Ledger(os.path.realpath(state))
            nodes = [make_node("w", risk="high")] + [
                make_node(nid, typ="review", deps=["w"], review_role=role)
                for nid, role in (
                    ("p", "blind_primary"), ("s", "blind_secondary"),
                    ("p2", "blind_primary"), ("sec", "security"),
                )
            ]
            scheduler = Scheduler(nodes, ledger)
            record_bound_completion(ledger, scheduler, "w", scheduler.claim("w", now=1),
                                    actual={"family": "openai", "model": "gpt-5.4"})
            cp = scheduler.claim("p", now=120)
            record_bound_completion(
                ledger, scheduler, "p", cp,
                actual={"family": "anthropic", "model": "claude-sonnet-4-6", "account": "acct-p"}, now=130,
            )
            cs = scheduler.claim("s", now=121)
            ledger.append({
                "type": "route", "node": "s", "family": "google", "model": "gemini-3",
                "account": "acct-s", "fence": cs["fence"], "attempt": cs["attempt"],
                "review_plan": json.dumps({"last_resort": True}),
            })
            record_bound_completion(
                ledger, scheduler, "s", cs,
                actual={"family": "google", "model": "gemini-3", "account": "acct-s"}, now=131,
            )
            detail = scheduler.review_exclusion("sec")
            self.assertEqual(
                (detail["live_sibling"], detail["sibling_last_resort"], detail["sibling_accounts"]),
                (True, True, frozenset({"acct-p", "acct-s"})),
            )
            cp2 = scheduler.claim("p2", now=140)
            ledger.append({"type": "route", "node": "p2", "family": "xai", "model": "grok-4",
                           "fence": cp2["fence"], "attempt": cp2["attempt"]})
            pending = scheduler.review_exclusion("sec")
            self.assertFalse(pending["live_sibling"])
            self.assertEqual(pending["excluded"], {"openai", "anthropic", "google"})

    def test_security_seat_forgets_blind_reviews_of_a_reworked_writer(self):
        with tempfile.TemporaryDirectory() as state:
            ledger, scheduler = self.reviewed_writer(state)
            first = next(event for event in ledger.read_events() if event["type"] == "claim" and event["node"] == "w")
            ledger.append({"type": "reject", "node": "w", "reason": "review_rework",
                           "attempt": first["attempt"], "fence": first["fence"]})
            record_bound_completion(ledger, scheduler, "w", scheduler.claim("w", now=300),
                                    actual={"family": "xai", "model": "grok-4"}, now=310)
            detail = scheduler.review_exclusion("sec")
            self.assertEqual((detail["blocked"], detail["excluded"]), (False, {"xai"}))

    def test_security_seat_has_no_family_left_in_a_three_family_pool(self):
        with tempfile.TemporaryDirectory() as state:
            _, scheduler = self.reviewed_writer(state, candidate_families={"openai", "anthropic", "google"})
            detail = scheduler.review_exclusion("sec")
            self.assertEqual((detail["blocked"], detail["reason"]), (True, "no_eligible_reviewer_family"))
            self.assertEqual(detail["excluded"], {"openai", "anthropic", "google"})
            self.assertNotIn("sec", {node["id"] for node in scheduler.ready(now=200)})

    def test_security_seat_blocks_on_a_blind_review_of_unverifiable_family(self):
        with tempfile.TemporaryDirectory() as state:
            mismatched = (("p", "anthropic", "claude-sonnet-4-6"), ("s", "google", "gpt-5.4"))
            _, scheduler = self.reviewed_writer(state, blind=mismatched)
            detail = scheduler.review_exclusion("sec")
            self.assertEqual((detail["blocked"], detail["reason"]), (True, "unverifiable_sibling_family"))

    def test_security_seat_ignores_earlier_writer_attempt_blind_receipts(self):
        for reject_reason in ("verify_failed", "review_rework"):
            with self.subTest(reject_reason=reject_reason), tempfile.TemporaryDirectory() as state:
                ledger = Ledger(os.path.realpath(state))
                nodes = [make_node("w", risk="high")] + [
                    make_node(nid, typ="review", deps=["w"], review_role=role)
                    for nid, role in (
                        ("p1", "blind_primary"), ("s1", "blind_secondary"),
                        ("p2", "blind_primary"), ("s2", "blind_secondary"), ("sec", "security"),
                    )
                ]
                scheduler = Scheduler(nodes, ledger)
                w1 = scheduler.claim("w", now=1)
                record_bound_completion(
                    ledger, scheduler, "w", w1,
                    actual={"family": "openai", "model": "gpt-5.4", "account": "acct-w1"}, now=10,
                )
                cp1 = scheduler.claim("p1", now=20)
                record_bound_completion(
                    ledger, scheduler, "p1", cp1,
                    actual={"family": "anthropic", "model": "claude-sonnet-4-6", "account": "acct-old-1"}, now=30,
                )
                cs1 = scheduler.claim("s1", now=21)
                if reject_reason == "review_rework":
                    ledger.append({"type": "reject", "node": "w", "reason": reject_reason,
                                   "attempt": w1["attempt"], "fence": w1["fence"]})
                    # Late receipt from revision 1 arriving after review_rework.
                    record_bound_completion(
                        ledger, scheduler, "s1", cs1,
                        actual={"family": "google", "model": "gemini-3", "account": "acct-old-2"}, now=31,
                    )
                else:
                    record_bound_completion(
                        ledger, scheduler, "s1", cs1,
                        actual={"family": "google", "model": "gemini-3", "account": "acct-old-2"}, now=31,
                    )
                    ledger.append({"type": "reject", "node": "w", "reason": reject_reason,
                                   "attempt": w1["attempt"], "fence": w1["fence"]})
                record_bound_completion(
                    ledger, scheduler, "w", scheduler.claim("w", now=40),
                    actual={"family": "xai", "model": "grok-4", "account": "acct-w2"}, now=50,
                )
                detail = scheduler.review_exclusion("sec")
                self.assertEqual(
                    (detail["blocked"], detail["excluded"], detail["live_sibling"],
                     detail["sibling_last_resort"], detail["sibling_accounts"]),
                    (False, frozenset({"xai"}), False, False, frozenset()),
                )

    def test_blind_seat_sees_current_security_last_resort_only_and_keeps_other_inputs(self):
        with tempfile.TemporaryDirectory() as state:
            ledger = Ledger(os.path.realpath(state))
            nodes = [make_node("w", risk="high")] + [
                make_node(nid, typ="review", deps=["w"], review_role=role)
                for nid, role in (
                    ("p", "blind_primary"), ("s", "blind_secondary"), ("sec", "security"),
                    ("p2", "blind_primary"),
                )
            ]
            scheduler = Scheduler(nodes, ledger)
            w1 = scheduler.claim("w", now=1)
            record_bound_completion(ledger, scheduler, "w", w1, actual={"family": "openai", "model": "gpt-5.4"}, now=10)
            csec = scheduler.claim("sec", now=20)
            ledger.append({
                "type": "route", "node": "sec", "family": "xai", "model": "grok-4",
                "account": "acct-sec", "fence": csec["fence"], "attempt": csec["attempt"],
                "review_plan": json.dumps({"last_resort": True}),
            })
            # With no blind sibling live, security last_resort sets sibling_last_resort without becoming live_sibling.
            detail = scheduler.review_exclusion("p")
            self.assertEqual(
                (detail["excluded"], detail["required_reviewer_families"], detail["live_sibling"],
                 detail["sibling_last_resort"], detail["sibling_accounts"]),
                (frozenset({"openai"}), 2, False, True, frozenset()),
            )
            # With one blind sibling live, security last_resort blocks another last_resort without changing family/account exclusions.
            cs = scheduler.claim("s", now=25)
            record_bound_completion(
                ledger, scheduler, "s", cs,
                actual={"family": "google", "model": "gemini-3", "account": "acct-s"}, now=30,
            )
            detail_with_sib = scheduler.review_exclusion("p")
            self.assertEqual(
                (detail_with_sib["excluded"], detail_with_sib["required_reviewer_families"],
                 detail_with_sib["live_sibling"], detail_with_sib["sibling_last_resort"],
                 detail_with_sib["sibling_accounts"]),
                (frozenset({"openai", "google"}), 1, True, True, frozenset({"acct-s"})),
            )
            # After completing sec and reworking to writer attempt 2, attempt-1 security last_resort no longer counts.
            record_bound_completion(
                ledger, scheduler, "sec", csec,
                actual={"family": "xai", "model": "grok-4", "account": "acct-sec"}, now=35,
            )
            self.assertTrue(scheduler.review_exclusion("p")["sibling_last_resort"])
            ledger.append({"type": "reject", "node": "w", "reason": "review_rework",
                           "attempt": w1["attempt"], "fence": w1["fence"]})
            record_bound_completion(ledger, scheduler, "w", scheduler.claim("w", now=40),
                                    actual={"family": "openai", "model": "gpt-5.4"}, now=50)
            after_rework = scheduler.review_exclusion("p2")
            self.assertEqual(
                (after_rework["excluded"], after_rework["live_sibling"], after_rework["sibling_last_resort"]),
                (frozenset({"openai"}), False, False),
            )


class EarlierWriterAttemptExclusionTests(unittest.TestCase):
    """Delivered earlier writer attempts widen review exclusion with safe fallback."""

    STUB_CONFIG = {
        "lanes": {"lanes": []},
        "routing": {"ratings": []},
        "repo_policy": {"repos": {"example/synth-repo": False}},
    }
    STUB_SNAPSHOT = {"taken_at": "2026-12-23T00:00:00Z"}

    def _record_delivered_attempt(
        self, ledger, sched, node_id, claim, *, family=None, model=None, commit=None,
        receipt_family=None, receipt_model=None, status="completed", state=None,
        exit_code=0, now=110.0, include_model=True, include_receipt_model=True,
    ):
        node = sched.nodes[node_id]
        dispatch_id = f"ctx_synth_{node_id}_{claim['attempt']}_{claim['fence']}"
        common = {
            "node": node_id,
            "node_type": node["type"],
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "timestamp": now,
            "sample_ref": dispatch_id,
        }
        if node.get("graph"):
            common["graph"] = node["graph"]
        sub_ev = {"type": "submit", **common, "state": "submitted", "status": "submitted"}
        rec_ev = {
            "type": "receipt", **common, "status": status, "exit_code": exit_code,
            "state": status if state is None else state,
        }
        if family is not None:
            sub_ev["family"] = family
        if include_model and model is not None:
            sub_ev["model"] = model
        eff_rec_family = family if receipt_family is None else receipt_family
        eff_rec_model = model if receipt_model is None else receipt_model
        if eff_rec_family is not None:
            rec_ev["family"] = eff_rec_family
        if include_receipt_model and eff_rec_model is not None:
            rec_ev["model"] = eff_rec_model
        if commit is not None:
            rec_ev["commit"] = commit
        ledger.append_many([sub_ev, rec_ev])
        return sub_ev, rec_ev

    def _setup_cli_env(self, root):
        cfg_dir = os.path.join(root, "cfg")
        home_dir = os.path.join(root, "home")
        state_dir = os.path.join(root, "state")
        os.makedirs(cfg_dir, exist_ok=True)
        os.makedirs(home_dir, exist_ok=True)
        os.makedirs(state_dir, exist_ok=True)
        return cfg_dir, home_dir, state_dir

    def _invoke_cli(self, state_dir, cfg_dir, home_dir, *args, next_node=None):
        import io
        from unittest.mock import patch
        from workro import cli

        out, err = io.StringIO(), io.StringIO()
        env = {
            "HOME": home_dir,
            "WORKRO_CONFIG_DIR": cfg_dir,
            "WORKRO_STATE_DIR": state_dir,
        }
        if next_node is not None:
            env["WORKRO_NEXT_NODE"] = next_node
        with patch("sys.stdout", out), patch("sys.stderr", err), patch.dict(os.environ, env, clear=False):
            if next_node is None:
                os.environ.pop("WORKRO_NEXT_NODE", None)
            code = cli.main(["--state-dir", state_dir, *args])
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def _intake_and_plan_draft_split(self, root, state_dir, cfg_dir, home_dir, *, risk="normal"):
        handover_path = os.path.join(root, "handover.json")
        review_node = {
            "id": "rev-1",
            "type": "review",
            "risk": risk,
            "hard_deps": ["w1"],
            "review_of": "w1",
        }
        if risk == "high":
            review_node["review_role"] = "blind_primary"
        draft_split = [
            {
                "id": "w1",
                "type": "implement",
                "risk": risk,
                "owned_files": ["src/synth.py"],
                "source": {"plan_sha256": VALID_SHA, "approval": "appr-synth"},
            },
            review_node,
        ]
        if risk == "high":
            draft_split.extend([
                {
                    "id": "rev-2",
                    "type": "review",
                    "risk": "high",
                    "hard_deps": ["w1"],
                    "review_of": "w1",
                    "review_role": "blind_secondary",
                },
                {
                    "id": "rev-sec",
                    "type": "review",
                    "risk": "high",
                    "hard_deps": ["w1"],
                    "review_of": "w1",
                    "review_role": "security",
                },
            ])
        record = {
            "item_ref": "item-synth",
            "repo": "example/synth-repo",
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": risk,
            "handed_at": "2026-12-23T00:00:00Z",
            "kind": "implement",
            "draft_split": draft_split,
        }
        Path(handover_path).write_text(json.dumps(record), encoding="utf-8")
        code, _rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "intake-handover", handover_path)
        self.assertEqual(code, 0, err)
        code, _rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "plan", "item-synth")
        self.assertEqual(code, 0, err)

    def _complete_cli_writer_attempt(
        self, state_dir, cfg_dir, home_dir, *, family, model, commit, reject_after=False,
    ):
        code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "next", next_node="w1")
        self.assertEqual((code, rows[0].get("node")), (0, "w1"), err)
        attempt, fence = rows[0]["attempt"], rows[0]["fence"]
        common = {
            "node": "w1", "node_type": "implement", "attempt": attempt, "fence": fence,
            "family": family, "model": model, "sample_ref": f"ctx_synth_w1_{attempt}_{fence}",
        }
        events = [
            {"type": "route", "placement": "local", "lane": "stub-lane", "agent": "agy",
             "effort": "high", "account": "acct-alpha", "single_legal_candidate": True,
             "reason": "routed", **common},
            {"type": "submit", "status": "submitted", "state": "submitted", **common},
            {"type": "receipt", "status": "completed", "state": "completed",
             "exit_code": 0, "commit": commit, **common},
        ]
        if reject_after:
            events.append({
                "type": "reject", "node": "w1", "attempt": attempt, "fence": fence,
                "reason": "review_rework", "commit": commit,
            })
        Ledger(state_dir).append_many(events)

    def _stub_decision(self, *, family, model, lane_id="stub-lane", account="acct-alpha"):
        return {
            "placement": "local",
            "lane_id": lane_id,
            "agent": "agy",
            "family": family,
            "model": model,
            "effort": "high",
            "account": account,
            "single_legal_candidate": True,
            "excluded": [],
        }

    def test_a_normal_risk_rework_excludes_both_delivered_writer_families(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([w, r], ledger)

            c1 = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c1, family="google", model="gemini-3", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w1", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )

            ready = sched.ready(now=30.0)
            self.assertEqual([n["id"] for n in ready], ["r1"])
            self.assertEqual(ready[0]["exclude_families"], ["google", "openai"])
            self.assertEqual(ready[0]["eligible_families"], ["anthropic", "cursor", "xai"])
            detail = sched.review_exclusion("r1", now=30.0)
            self.assertFalse(detail["blocked"])
            self.assertEqual(detail["excluded"], frozenset({"google", "openai"}))

    def test_rework_excludes_earlier_delivery_and_commitless_current_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            writer = make_node("w1", ["src/a.py"], risk="normal")
            review = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([writer, review], ledger)

            first = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", first, family="google", model="gemini-3", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1", "reason": "review_rework",
                "attempt": first["attempt"], "fence": first["fence"],
            })
            current = sched.claim("w1", now=20.0)
            _, receipt = self._record_delivered_attempt(
                ledger, sched, "w1", current, family="openai", model="gpt-5.4", now=25.0,
            )
            self.assertNotIn("commit", receipt)

            # Google delivered the earlier commit. OpenAI is the current writer, so its
            # completed receipt excludes its family even when the receipt omits the commit.
            ready = sched.ready(now=30.0)
            self.assertEqual([(node["id"], node["exclude_families"]) for node in ready], [
                ("r1", ["google", "openai"]),
            ])
            self.assertEqual(sched.review_exclusion("r1", now=30.0)["excluded"], {"google", "openai"})

    def test_b_high_risk_rework_excludes_both_delivered_families_and_keeps_sibling_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            nodes = [make_node("w", ["src/a.py"], risk="high")] + [
                make_node(nid, [], deps=["w"], typ="review", risk="high", review_of="w", review_role=role)
                for nid, role in (("p", "blind_primary"), ("s", "blind_secondary"), ("sec", "security"))
            ]
            sched = Scheduler(nodes, ledger)

            c1 = sched.claim("w", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w", c1, family="google", model="gemini-3", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )

            for seat in ("p", "s", "sec"):
                excl = sched.review_exclusion(seat, now=30.0)
                self.assertFalse(excl["blocked"], seat)
                self.assertEqual(excl["excluded"], frozenset({"google", "openai"}), seat)

            cp = sched.claim("p", now=31.0)
            record_bound_completion(
                ledger, sched, "p", cp, actual={"family": "anthropic", "model": "claude-sonnet-4-6"}, now=35.0,
            )
            cs = sched.claim("s", now=32.0)
            record_bound_completion(
                ledger, sched, "s", cs, actual={"family": "xai", "model": "grok-4"}, now=36.0,
            )

            excl_p = sched.review_exclusion("p", now=40.0)
            excl_s = sched.review_exclusion("s", now=40.0)
            excl_sec = sched.review_exclusion("sec", now=40.0)
            self.assertEqual(excl_p["excluded"], frozenset({"google", "openai", "xai"}))
            self.assertEqual(excl_s["excluded"], frozenset({"google", "openai", "anthropic"}))
            self.assertEqual(excl_sec["excluded"], frozenset({"google", "openai", "anthropic", "xai"}))
            self.assertEqual(excl_sec["eligible"], frozenset({"cursor"}))
            self.assertEqual(len({excl_p["excluded"], excl_s["excluded"], excl_sec["excluded"]}), 3)

    def test_c_commitless_and_failed_earlier_attempts_add_no_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([w, r], ledger)

            # 1. Completed earlier attempt with NO commit -> adds no family.
            c1 = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c1, family="google", model="gemini-3", commit=None, now=12.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })

            # 2. Failed earlier attempt (even with bad model or commit) -> adds no family and cannot block.
            c2 = sched.claim("w1", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c2, family="anthropic", model="gpt-5.4",
                commit="2" * 40, status="failed", exit_code=1, now=22.0,
            )

            # 3. Unconfirmed earlier receipt (even with commit) -> adds no family and cannot block.
            c3 = sched.claim("w1", now=30.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c3, family="xai", model="grok-4",
                commit="3" * 40, status="completed", state="writer_unconfirmed", exit_code=0, now=32.0,
            )
            ledger.append({
                "type": "release", "node": "w1", "graph": "g-1",
                "attempt": c3["attempt"], "fence": c3["fence"], "reason": "lease_expired_stopped",
            })

            # 4. Current attempt completes as openai -> only openai is excluded.
            c4 = sched.claim("w1", now=40.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c4, family="openai", model="gpt-5.4", commit="4" * 40, now=42.0,
            )

            ready = sched.ready(now=50.0)
            self.assertEqual([n["id"] for n in ready], ["r1"])
            self.assertEqual(ready[0]["exclude_families"], ["openai"])
            excl = sched.review_exclusion("r1", now=50.0)
            self.assertFalse(excl["blocked"])
            self.assertEqual(excl["excluded"], frozenset({"openai"}))

    def test_d_route_fallback_on_family_count_records_review_families(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            cfg_dir, home_dir, state_dir = self._setup_cli_env(root)
            self._intake_and_plan_draft_split(root, state_dir, cfg_dir, home_dir, risk="normal")
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="google", model="gemini-3", commit="1" * 40, reject_after=True,
            )
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="openai", model="gpt-5.4", commit="2" * 40, reject_after=False,
            )

            seen_excluded = []

            def stub_router(node, config, snapshot, now, **kwargs):
                excluded = frozenset(kwargs.get("review_excluded_families") or ())
                seen_excluded.append(excluded)
                self.assertIn("openai", excluded)
                self.assertNotIn("google", excluded)
                return self._stub_decision(family="google", model="gemini-3")

            with patch("workro.scheduler_graph.DEFAULT_CANDIDATE_FAMILIES", frozenset({"google", "openai"})), \
                    patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=stub_router):
                code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "next", next_node="rev-1")
                self.assertEqual((code, rows[0].get("node")), (0, "rev-1"), err)
                code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed")), (0, True), err)

            self.assertEqual(seen_excluded, [frozenset({"openai"})])
            route_events = [
                ev for ev in Ledger(state_dir).read_events()
                if ev.get("type") == "route" and ev.get("node") == "rev-1"
            ]
            self.assertEqual(len(route_events), 1)
            self.assertEqual(route_events[0]["family"], "google")
            self.assertEqual(route_events[0]["review_families"], ["google"])
            self.assertNotIn("openai", route_events[0]["review_families"])

        # Multi-earlier-family fallback (default 5-family pool): review_families is sorted, unique, and omits latest.
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            cfg_dir, home_dir, state_dir = self._setup_cli_env(root)
            self._intake_and_plan_draft_split(root, state_dir, cfg_dir, home_dir, risk="normal")
            for idx, (fam, mod) in enumerate((
                ("xai", "grok-4"),
                ("google", "gemini-3"),
                ("cursor", "composer-1"),
                ("google", "gemini-3"),
                ("anthropic", "claude-sonnet-4-6"),
            ), start=1):
                self._complete_cli_writer_attempt(
                    state_dir, cfg_dir, home_dir, family=fam, model=mod, commit=f"{idx}" * 40, reject_after=True,
                )
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="openai", model="gpt-5.4", commit="9" * 40, reject_after=False,
            )
            code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "next", next_node="rev-1")
            self.assertEqual((code, rows[0].get("node")), (0, "rev-1"), err)

            # Router attempting to pick the latest writer family must be refused.
            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", return_value=self._stub_decision(family="openai", model="gpt-5.4")):
                code, rows, _ = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (1, False, "no_eligible_reviewer_family"))

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", return_value=self._stub_decision(family="google", model="gemini-3")):
                code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed")), (0, True), err)

            route_events = [
                ev for ev in Ledger(state_dir).read_events()
                if ev.get("type") == "route" and ev.get("node") == "rev-1"
            ]
            self.assertEqual(len(route_events), 1)
            self.assertEqual(route_events[0]["review_families"], ["anthropic", "cursor", "google", "xai"])

    def test_d_route_fallback_on_no_legal_lane_calls_route_twice_and_records_review_families(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            cfg_dir, home_dir, state_dir = self._setup_cli_env(root)
            self._intake_and_plan_draft_split(root, state_dir, cfg_dir, home_dir, risk="normal")
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="google", model="gemini-3", commit="1" * 40, reject_after=True,
            )
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="openai", model="gpt-5.4", commit="2" * 40, reject_after=False,
            )
            code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "next", next_node="rev-1")
            self.assertEqual((code, rows[0].get("node")), (0, "rev-1"), err)

            # 1. Non-no-legal-lane stop reason (e.g. backpressure) must NOT trigger a second route call.
            bp_calls = []

            def backpressure_router(node, config, snapshot, now, **kwargs):
                bp_calls.append(frozenset(kwargs.get("review_excluded_families") or ()))
                return {"reason": "backpressure", "excluded": [{"cand": "stub-lane", "reason": "local_capacity"}]}

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=backpressure_router):
                code, rows, _ = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (1, False, "backpressure"))
            self.assertEqual(bp_calls, [frozenset({"google", "openai"})])
            self.assertFalse(any(ev.get("type") == "route" and ev.get("node") == "rev-1" for ev in Ledger(state_dir).read_events()))

            # 2. Both route calls return no_legal_candidate -> stop at 2 calls, never a 3rd, no route event.
            both_fail_calls = []

            def always_no_lane(node, config, snapshot, now, **kwargs):
                both_fail_calls.append(frozenset(kwargs.get("review_excluded_families") or ()))
                return {"reason": "no_legal_candidate", "excluded": [{"cand": "stub-lane", "reason": "writer_family"}]}

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=always_no_lane):
                code, rows, _ = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (1, False, "no_legal_candidate"))
            self.assertEqual(both_fail_calls, [frozenset({"google", "openai"}), frozenset({"openai"})])
            self.assertFalse(any(ev.get("type") == "route" and ev.get("node") == "rev-1" for ev in Ledger(state_dir).read_events()))

            # 3. First route returns no_legal_candidate, second succeeds with earlier writer family google.
            lane_calls = []

            def fallback_router(node, config, snapshot, now, **kwargs):
                excluded = frozenset(kwargs.get("review_excluded_families") or ())
                lane_calls.append(excluded)
                self.assertIn("openai", excluded)
                if "google" in excluded:
                    return {"reason": "no_legal_candidate", "excluded": [{"cand": "stub-lane", "reason": "writer_family"}]}
                return self._stub_decision(family="google", model="gemini-3")

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=fallback_router):
                code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed")), (0, True), err)

            self.assertEqual(lane_calls, [frozenset({"google", "openai"}), frozenset({"openai"})])
            route_events = [
                ev for ev in Ledger(state_dir).read_events()
                if ev.get("type") == "route" and ev.get("node") == "rev-1"
            ]
            self.assertEqual(len(route_events), 1)
            self.assertEqual(route_events[0]["family"], "google")
            self.assertEqual(route_events[0]["review_families"], ["google"])
            self.assertNotIn("openai", route_events[0]["review_families"])

    def test_e_single_writer_attempt_route_event_has_no_review_families(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            cfg_dir, home_dir, state_dir = self._setup_cli_env(root)
            self._intake_and_plan_draft_split(root, state_dir, cfg_dir, home_dir, risk="normal")
            self._complete_cli_writer_attempt(
                state_dir, cfg_dir, home_dir, family="openai", model="gpt-5.4", commit="1" * 40, reject_after=False,
            )
            code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "next", next_node="rev-1")
            self.assertEqual((code, rows[0].get("node")), (0, "rev-1"), err)

            calls = []

            def single_no_lane(node, config, snapshot, now, **kwargs):
                calls.append(frozenset(kwargs.get("review_excluded_families") or ()))
                return {"reason": "no_legal_candidate", "excluded": []}

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=single_no_lane):
                code, rows, _ = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed"), rows[0].get("reason")), (1, False, "no_legal_candidate"))
            self.assertEqual(calls, [frozenset({"openai"})])

            calls.clear()

            def single_router(node, config, snapshot, now, **kwargs):
                calls.append(frozenset(kwargs.get("review_excluded_families") or ()))
                return self._stub_decision(family="anthropic", model="claude-sonnet-4-6")

            with patch("workro.cli.load_config", return_value=self.STUB_CONFIG), \
                    patch("workro.cli.readings.snapshot", return_value=self.STUB_SNAPSHOT), \
                    patch("workro.cli.route_node", side_effect=single_router):
                code, rows, err = self._invoke_cli(state_dir, cfg_dir, home_dir, "route", "rev-1")
                self.assertEqual((code, rows[0].get("routed")), (0, True), err)

            self.assertEqual(calls, [frozenset({"openai"})])
            route_events = [
                ev for ev in Ledger(state_dir).read_events()
                if ev.get("type") == "route" and ev.get("node") == "rev-1"
            ]
            self.assertEqual(len(route_events), 1)
            self.assertNotIn("review_families", route_events[0])
            self.assertEqual(
                set(route_events[0].keys()),
                {
                    "type", "node", "timestamp", "placement", "agent", "single_legal_candidate",
                    "model", "effort", "account", "family", "reason", "lane", "fence", "attempt", "excluded",
                },
            )

    def test_f_replay_legacy_ledger_without_review_families_does_not_raise_or_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="high")
            p = make_node("p1", [], deps=["w1"], typ="review", risk="high", review_of="w1", review_role="blind_primary")
            s = make_node("s1", [], deps=["w1"], typ="review", risk="high", review_of="w1", review_role="blind_secondary")
            sec = make_node("sec1", [], deps=["w1"], typ="review", risk="high", review_of="w1", review_role="security")
            ledger.append_many([
                {
                    "type": "claim", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 10.0, "lease_until": 610.0, "status": "claimed",
                },
                {
                    "type": "route", "node": "w1", "graph": "g-1", "attempt": 1, "fence": 1,
                    "timestamp": 11.0, "placement": "local", "lane": "stub-lane", "agent": "codex",
                    "model": "gpt-5.4", "effort": "high", "account": "acct-alpha", "family": "openai",
                    "single_legal_candidate": True, "reason": "routed", "excluded": [],
                },
                {
                    "type": "submit", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 12.0, "state": "submitted", "status": "submitted",
                    "sample_ref": "ctx_legacy_1", "family": "openai", "model": "gpt-5.4",
                },
                {
                    "type": "receipt", "node": "w1", "graph": "g-1", "node_type": "implement",
                    "attempt": 1, "fence": 1, "timestamp": 13.0, "state": "completed", "status": "completed",
                    "exit_code": 0, "sample_ref": "ctx_legacy_1", "family": "openai", "model": "gpt-5.4",
                },
                {
                    "type": "claim", "node": "p1", "graph": "g-1", "node_type": "review",
                    "attempt": 1, "fence": 2, "timestamp": 14.0, "lease_until": 614.0, "status": "claimed",
                },
                {
                    "type": "route", "node": "p1", "graph": "g-1", "attempt": 1, "fence": 2,
                    "timestamp": 15.0, "placement": "local", "lane": "stub-lane", "agent": "claude",
                    "model": "claude-sonnet-4-6", "effort": "high", "account": "acct-beta", "family": "anthropic",
                    "single_legal_candidate": True, "reason": "routed", "excluded": [],
                },
            ])
            before_bytes = Path(ledger.path).read_bytes()
            sched = Scheduler([w, p, s, sec], Ledger(os.path.realpath(tmp)))
            ready = sched.ready(now=20.0)
            excl_s = sched.review_exclusion("s1", now=20.0)
            excl_sec = sched.review_exclusion("sec1", now=20.0)
            blocked = sched.blocked_reviews(now=20.0)
            self.assertEqual({n["id"] for n in ready}, {"s1", "sec1"})
            self.assertFalse(excl_s["blocked"])
            self.assertEqual(excl_s["excluded"], frozenset({"openai", "anthropic"}))
            self.assertFalse(excl_sec["blocked"])
            self.assertEqual(excl_sec["excluded"], frozenset({"openai"}))
            self.assertEqual(blocked, {})
            self.assertEqual(Path(ledger.path).read_bytes(), before_bytes)

    def test_earlier_delivered_attempt_contradiction_and_non_fallback_blocks(self):
        # 1. Model and claimed family disagree on an earlier delivered attempt -> contradictory_writer_family, no fallback.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([w, r], ledger, candidate_families={"google", "openai"})
            c1 = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c1, family="google", model="gpt-5.4", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w1", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )
            excl = sched.review_exclusion("r1", now=30.0)
            self.assertTrue(excl["blocked"])
            self.assertEqual(excl["reason"], "contradictory_writer_family")
            self.assertEqual(sched.ready(now=30.0), [])
            self.assertEqual(sched.blocked_reviews(now=30.0), {"r1": "contradictory_writer_family"})

        # 2. Submit and receipt disagree on family for an earlier delivered attempt -> contradictory_writer_family.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([w, r], ledger)
            c1 = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c1, family="google", model="gemini-3",
                receipt_family="anthropic", receipt_model="claude-sonnet-4-6", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w1", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )
            excl = sched.review_exclusion("r1", now=30.0)
            self.assertTrue(excl["blocked"])
            self.assertEqual(excl["reason"], "contradictory_writer_family")

        # 3. Missing model on an earlier delivered attempt -> unknown_writer_family, no fallback.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            w = make_node("w1", ["src/a.py"], risk="normal")
            r = make_node("r1", [], deps=["w1"], typ="review", risk="normal", review_of="w1")
            sched = Scheduler([w, r], ledger)
            c1 = sched.claim("w1", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c1, family="google", model=None, commit="1" * 40,
                include_model=False, include_receipt_model=False, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w1", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w1", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w1", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )
            excl = sched.review_exclusion("r1", now=30.0)
            self.assertTrue(excl["blocked"])
            self.assertEqual(excl["reason"], "unknown_writer_family")

        # 4. Two-family shortfall does NOT fall back; if today's exclusion is also blocked, stop with today's reason.
        for pool, expected_excluded in (
            ({"google", "openai", "anthropic"}, frozenset({"google", "openai"})),
            ({"google", "openai"}, frozenset({"openai"})),
        ):
            with self.subTest(pool=sorted(pool)), tempfile.TemporaryDirectory() as tmp:
                ledger = Ledger(os.path.realpath(tmp))
                nodes = [make_node("w", ["src/a.py"], risk="high")] + [
                    make_node(nid, [], deps=["w"], typ="review", risk="high", review_of="w", review_role=role)
                    for nid, role in (("p", "blind_primary"), ("s", "blind_secondary"), ("sec", "security"))
                ]
                sched = Scheduler(nodes, ledger, candidate_families=pool)
                c1 = sched.claim("w", now=10.0)
                self._record_delivered_attempt(
                    ledger, sched, "w", c1, family="google", model="gemini-3", commit="1" * 40, now=15.0,
                )
                ledger.append({
                    "type": "reject", "node": "w", "graph": "g-1",
                    "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
                })
                c2 = sched.claim("w", now=20.0)
                self._record_delivered_attempt(
                    ledger, sched, "w", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
                )
                excl_p = sched.review_exclusion("p", now=30.0)
                self.assertTrue(excl_p["blocked"])
                self.assertEqual(excl_p["reason"], "two_reviewer_families_unavailable")
                self.assertEqual(excl_p["excluded"], expected_excluded)

        # 5. Unverifiable sibling blocks with unverifiable_sibling_family and does NOT fall back.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(os.path.realpath(tmp))
            nodes = [make_node("w", ["src/a.py"], risk="high")] + [
                make_node(nid, [], deps=["w"], typ="review", risk="high", review_of="w", review_role=role)
                for nid, role in (("p", "blind_primary"), ("s", "blind_secondary"), ("sec", "security"))
            ]
            sched = Scheduler(nodes, ledger, candidate_families={"google", "openai", "anthropic"})
            c1 = sched.claim("w", now=10.0)
            self._record_delivered_attempt(
                ledger, sched, "w", c1, family="google", model="gemini-3", commit="1" * 40, now=15.0,
            )
            ledger.append({
                "type": "reject", "node": "w", "graph": "g-1",
                "attempt": c1["attempt"], "fence": c1["fence"], "reason": "review_rework",
            })
            c2 = sched.claim("w", now=20.0)
            self._record_delivered_attempt(
                ledger, sched, "w", c2, family="openai", model="gpt-5.4", commit="2" * 40, now=25.0,
            )
            ledger.append({
                "type": "claim", "node": "p", "graph": "g-1", "node_type": "review",
                "attempt": 1, "fence": 3, "timestamp": 26.0, "lease_until": 626.0, "status": "claimed",
            })
            ledger.append({
                "type": "route", "node": "p", "graph": "g-1", "attempt": 1, "fence": 3,
                "family": "anthropic", "model": "gpt-5.4", "reason": "routed",
            })
            excl_s = sched.review_exclusion("s", now=30.0)
            self.assertTrue(excl_s["blocked"])
            self.assertEqual(excl_s["reason"], "unverifiable_sibling_family")


if __name__ == "__main__":
    unittest.main()
