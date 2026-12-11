"""Task-graph topology, static conflict, and refill counterexample tests for scheduler.py.

Covers rules and negative counterexamples against Workro's current scheduler API.
Gaps on main are marked with ``@unittest.expectedFailure`` and a one-line gap note
so the suite stays green while making every scheduler backlog item explicit.
"""

import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import unittest

from tests import config_test_dir
from tests.test_scheduler import record_bound_completion
from tests.test_scheduler import make_node

from workro.ledger import Ledger
from workro.scheduler import (
    GraphError,
    Scheduler,
    normalize_path,
    paths_overlap,
    validate_graph,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_OFFLINE_MODULES = frozenset(
    {
        "ftplib",
        "http",
        "requests",
        "smtplib",
        "socket",
        "ssl",
        "subprocess",
        "urllib",
    }
)


def _node(node_id, files=None, deps=None, repo="org-a/repo-1", **extra):
    """Thin adapter over tests.test_scheduler.make_node adding an explicit repo."""
    if repo is not None:
        extra["repo"] = repo
    return make_node(node_id, files=files, deps=deps, **extra)


def _mixed_graph():
    """4-node parallel+serial graph reusing a path and shared resource in repo-1 plus a repo-2 branch."""
    return [
        _node(
            "t1",
            ["src/mod/a.py"],
            repo="org-a/repo-1",
            shared_resources=["deploy_target:idx-1"],
        ),
        _node("t2", ["docs/guide.md"], repo="org-a/repo-1"),
        _node(
            "t3",
            ["src/mod/"],
            deps=["t1"],
            repo="org-a/repo-1",
            shared_resources=["deploy_target:idx-1"],
        ),
        _node("t4", ["src/other/b.py"], deps=["t2"], repo="org-a/repo-2"),
    ]


def _claim_event(node_id, *, attempt=1, fence=1, ts=100.0):
    return {
        "type": "claim",
        "node": node_id,
        "graph": "g-1",
        "node_type": "implement",
        "attempt": attempt,
        "fence": fence,
        "timestamp": ts,
        "lease_until": ts + 600.0,
        "status": "claimed",
    }


def _collect_imported_roots(py_path):
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".", 1)[0])
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            is_dyn = (
                (isinstance(func, ast.Name) and func.id in ("__import__", "import_module"))
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            arg0 = node.args[0]
            if is_dyn and isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                roots.add(arg0.value.split(".", 1)[0])
    return roots


class GraphTopologyCounterexampleTests(unittest.TestCase):
    """Node ID, container, dependency, and acyclicity counterexamples."""

    def test_valid_mixed_parallel_and_serial_graph_same_repo(self):
        self.assertTrue(validate_graph(_mixed_graph()))

    def test_self_cycle_rejected(self):
        with self.assertRaises(GraphError) as ctx:
            validate_graph([_node("a", ["src/a.py"], deps=["a"])])
        self.assertEqual(ctx.exception.code, "cyclic_dependencies")
        self.assertIn("a", str(ctx.exception))

    def test_multi_node_cycle_with_acyclic_sibling_and_overlap_terminates(self):
        nodes = [
            _node("x", ["src/x.py"]),
            _node("a", ["src/shared.py"], deps=["c"]),
            _node("b", ["src/shared.py"], deps=["a"]),
            _node("c", ["src/c.py"], deps=["b"]),
        ]
        with self.assertRaises(GraphError) as ctx:
            validate_graph(nodes)
        self.assertEqual(ctx.exception.code, "cyclic_dependencies")

    def test_dangling_and_malformed_hard_deps_rejected(self):
        nodes = [_node("a", ["src/a.py"]), _node("b", ["src/b.py"], deps=["ghost"])]
        with self.assertRaises(GraphError) as ctx:
            validate_graph(nodes)
        self.assertEqual(ctx.exception.code, "unknown_dependency")
        self.assertIn("b", str(ctx.exception))
        self.assertIn("ghost", str(ctx.exception))

        for bad_dep in ("", "   ", 123, None):
            with self.subTest(bad_dep=bad_dep):
                with self.assertRaises(GraphError) as bad_ctx:
                    validate_graph([_node("b", ["src/b.py"], deps=[bad_dep])])
                self.assertEqual(bad_ctx.exception.code, "unknown_dependency")

        with self.assertRaises(GraphError) as list_ctx:
            validate_graph([_node("b", ["src/b.py"], hard_deps="a")])
        self.assertEqual(list_ctx.exception.code, "invalid_dependencies")

    def test_duplicate_and_invalid_node_ids_and_containers_rejected(self):
        with self.assertRaises(GraphError) as dup_ctx:
            validate_graph([_node("dup", ["src/a.py"]), _node("dup", ["src/b.py"])])
        self.assertEqual(dup_ctx.exception.code, "duplicate_node_id")
        self.assertIn("dup", str(dup_ctx.exception))

        for bad_id in ("", "   ", None, 42):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(GraphError) as id_ctx:
                    validate_graph([_node(bad_id, ["src/a.py"])])
                self.assertEqual(id_ctx.exception.code, "invalid_node_id")

        for bad_graph in ({}, "not-a-list", None):
            with self.subTest(bad_graph=bad_graph):
                with self.assertRaises(GraphError) as graph_ctx:
                    validate_graph(bad_graph)
                self.assertEqual(graph_ctx.exception.code, "invalid_graph")

        with self.assertRaises(GraphError) as node_ctx:
            validate_graph(["not-a-dict"])
        self.assertEqual(node_ctx.exception.code, "invalid_node")

    def test_whitespace_padded_duplicate_node_id_rejected(self):
        nodes = [_node("dup", ["src/a.py"]), _node(" dup ", ["src/b.py"])]
        with self.assertRaises(GraphError):
            validate_graph(nodes)


class PathNormalizationAndConflictTests(unittest.TestCase):
    """Path normalization, glob/prefix overlap, repo scoping, and shared resource tests."""

    def test_same_case_normalized_path_and_repo_case_overlap_rejected(self):
        pairs = [
            (
                _node("a", ["src/mod/app.py"], repo="org-a/repo-1"),
                _node("b", ["./src//mod/tmp/../app.py"], repo="org-a/repo-1"),
            ),
            (
                _node("a", ["src/mod/app.py"], repo="Org-A/Repo-1"),
                _node("b", ["src/mod/app.py"], repo="org-a/repo-1"),
            ),
        ]
        for first, second in pairs:
            with self.subTest(r1=first["repo"], p2=second["owned_files"][0]):
                self.assertTrue(
                    paths_overlap(first["owned_files"][0], second["owned_files"][0])
                )
                with self.assertRaises(GraphError) as ctx:
                    validate_graph([first, second])
                self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_directory_prefix_overlaps_and_sibling_dir_disjoint(self):
        overlapping = [
            ("src/mod/", "src/mod/a.py"),
            ("src/mod", "src/mod/a.py"),
            ("src/mod/.", "src/mod/a.py"),
            ("src/mod/sub/..", "src/mod/a.py"),
        ]
        for left, right in overlapping:
            with self.subTest(left=left, right=right):
                self.assertTrue(paths_overlap(left, right))
                with self.assertRaises(GraphError) as ctx:
                    validate_graph([_node("a", [left]), _node("b", [right])])
                self.assertEqual(ctx.exception.code, "overlapping_owned_files")

        self.assertFalse(paths_overlap("src/mod", "src/mod-extra/a.py"))
        self.assertTrue(
            validate_graph([_node("a", ["src/mod"]), _node("b", ["src/mod-extra/a.py"])])
        )

    def test_glob_intersection_and_disjoint_matrix(self):
        overlapping = [
            ("*.py", "app.py"),
            ("a*.py", "*b.py"),
            ("src/**/*.py", "src/m/a.py"),
            ("src/**/*.py", "src/m/"),
            ("docs/[ab]?.md", "docs/b1.md"),
            ("docs/[!a-z].md", "docs/1.md"),
            ("docs/[^a-z].md", "docs/1.md"),
            ("docs/[a.md", "docs/[a.md"),
            ("src/**/**/a.py", "src/x/y/a.py"),
        ]
        for left, right in overlapping:
            with self.subTest(kind="overlap", left=left, right=right):
                self.assertTrue(paths_overlap(left, right))
                with self.assertRaises(GraphError) as ctx:
                    validate_graph([_node("a", [left]), _node("b", [right])])
                self.assertEqual(ctx.exception.code, "overlapping_owned_files")

        disjoint = [
            ("*.py", "*.sh"),
            ("src/**/*.py", "src/m/run.sh"),
            ("docs/[ab]?.md", "docs/c1.md"),
            ("docs/[!a-z].md", "docs/b.md"),
            ("docs/[^a-z].md", "docs/b.md"),
            ("docs/*.md", "docs/sub/a.md"),
        ]
        for left, right in disjoint:
            with self.subTest(kind="disjoint", left=left, right=right):
                self.assertFalse(paths_overlap(left, right))
                self.assertTrue(validate_graph([_node("a", [left]), _node("b", [right])]))

    def test_transitive_hard_deps_exempt_overlap_and_broken_chain_fails(self):
        a = _node("a", ["src/m/"], repo="org-a/repo-1")
        b = _node("b", ["src/m/"], deps=["a"], repo="org-a/repo-2")
        c = _node("c", ["src/m/x.py"], deps=["b"], repo="org-a/repo-1")
        self.assertTrue(validate_graph([a, b, c]))

        b_detached = _node("b", ["src/m/"], deps=[], repo="org-a/repo-2")
        with self.assertRaises(GraphError) as ctx:
            validate_graph([a, b_detached, c])
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_blank_owned_file_rejected_and_dot_slash_relative_accepted(self):
        for bad_path in ("", "   ", None, 123):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(GraphError) as norm_ctx:
                    normalize_path(bad_path)
                self.assertEqual(norm_ctx.exception.code, "invalid_owned_file")
                with self.assertRaises(GraphError) as graph_ctx:
                    validate_graph([_node("a", [bad_path])])
                self.assertEqual(graph_ctx.exception.code, "invalid_owned_file")

        self.assertEqual(normalize_path("./a/b.py"), "a/b.py")
        self.assertTrue(validate_graph([_node("a", ["./a/b.py"])]))

    def test_cross_repo_shared_resource_conflict_and_serial_reuse(self):
        a = _node(
            "a",
            ["src/a.py"],
            repo="org-a/repo-1",
            shared_resources=["deploy_target:gate-1"],
        )
        b_unordered = _node(
            "b",
            ["src/b.py"],
            repo="org-a/repo-2",
            shared_resources=["deploy_target:gate-1"],
        )
        with self.assertRaises(GraphError) as ctx:
            validate_graph([a, b_unordered])
        self.assertEqual(ctx.exception.code, "overlapping_shared_resources")
        self.assertIn("gate-1", str(ctx.exception))

        b_direct = _node(
            "b",
            ["src/b.py"],
            deps=["a"],
            repo="org-a/repo-2",
            shared_resources=["deploy_target:gate-1"],
        )
        self.assertTrue(validate_graph([a, b_direct]))

        mid = _node("mid", ["src/mid.py"], deps=["a"], repo="org-a/repo-1")
        b_transitive = _node(
            "b",
            ["src/b.py"],
            deps=["mid"],
            repo="org-a/repo-2",
            shared_resources=["deploy_target:gate-1"],
        )
        self.assertTrue(validate_graph([a, mid, b_transitive]))

        for bad_res in ("deploy_target:", "no_colon", "unknown_kind:gate-1"):
            with self.subTest(bad_res=bad_res):
                with self.assertRaises(GraphError) as res_ctx:
                    validate_graph([_node("a", ["src/a.py"], shared_resources=[bad_res])])
                self.assertEqual(res_ctx.exception.code, "invalid_shared_resource")

    def test_missing_repo_with_owned_files_rejected(self):
        for bad_repo in (None, "", "   "):
            node = make_node("a", ["src/mod/a.py"])
            if bad_repo is None:
                node.pop("repo", None)
            else:
                node["repo"] = bad_repo
            with self.assertRaises(GraphError) as ctx:
                validate_graph([node])
            self.assertEqual(ctx.exception.code, "missing_repo")

    def test_same_repo_case_insensitive_path_overlap_rejected(self):
        self.assertTrue(paths_overlap("Src/Mod/App.py", "./src//mod/tmp/../app.py"))
        a = _node("a", ["Src/Mod/App.py"], repo="Org-A/Repo-1")
        b = _node("b", ["./src//mod/tmp/../app.py"], repo="org-a/repo-1")
        with self.assertRaises(GraphError) as ctx:
            validate_graph([a, b])
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_repo_root_dot_overlaps_repo_file(self):
        for root_path in (".", "./"):
            self.assertTrue(paths_overlap(root_path, "docs/readme.md"))
            a = _node("a", [root_path], repo="org-a/repo-1")
            b = _node("b", ["docs/readme.md"], repo="org-a/repo-1")
            with self.assertRaises(GraphError) as ctx:
                validate_graph([a, b])
            self.assertEqual(ctx.exception.code, "overlapping_owned_files")
            self.assertTrue(
                validate_graph([a, _node("b", ["docs/readme.md"], deps=["a"], repo="org-a/repo-1")])
            )

    def test_glob_character_class_case_insensitive_overlap(self):
        self.assertTrue(paths_overlap("docs/[ab]?.md", "docs/B1.md"))
        with self.assertRaises(GraphError) as ctx:
            validate_graph([_node("a", ["docs/[ab]?.md"]), _node("b", ["docs/B1.md"])])
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_literal_dir_prefix_overlaps_globstar_descendant(self):
        self.assertTrue(paths_overlap("docs/sub", "docs/**/a.md"))
        with self.assertRaises(GraphError) as ctx:
            validate_graph([_node("a", ["docs/sub"]), _node("b", ["docs/**/a.md"])])
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_absolute_owned_file_path_rejected(self):
        for bad_path in ("/opt/work/app.py", "/etc/sample.conf"):
            with self.assertRaises(GraphError):
                normalize_path(bad_path)
            with self.assertRaises(GraphError):
                validate_graph([_node("a", [bad_path])])

    def test_escaping_parent_traversal_path_rejected(self):
        for bad_path in ("../outside.txt", "a/../../b"):
            with self.assertRaises(GraphError):
                normalize_path(bad_path)
            with self.assertRaises(GraphError):
                validate_graph([_node("a", [bad_path])])

    def test_parent_traversal_after_globstar_rejected(self):
        for bad_path in ("a/**/..", "a/**/../b"):
            with self.assertRaises(GraphError):
                normalize_path(bad_path)
            with self.assertRaises(GraphError):
                validate_graph([_node("a", [bad_path])])

    def test_case_insensitive_path_shared_resource_conflict(self):
        a = _node("a", ["src/a.py"], shared_resources=["lockfile:Package-Lock.json"])
        b = _node("b", ["src/b.py"], shared_resources=["lockfile:package-lock.json"])
        with self.assertRaises(GraphError) as ctx:
            validate_graph([a, b])
        self.assertEqual(ctx.exception.code, "overlapping_shared_resources")


class RefillReadySetAndOfflineContractTests(unittest.TestCase):
    """Ready-set progression, runtime state guards, and offline zero-side-effect guarantees."""

    def test_ready_set_refill_progression_and_unmet_dep_claim_refusal(self):
        nodes = _mixed_graph()
        with config_test_dir() as tmp:
            ledger = Ledger(tmp)
            sched = Scheduler(nodes, ledger)

            self.assertEqual([n["id"] for n in sched.ready(now=100.0)], ["t1", "t2"])

            c1 = sched.claim("t1", now=101.0)
            self.assertEqual([n["id"] for n in sched.ready(now=102.0)], ["t2"])

            events_before = len(ledger.read_events())
            with self.assertRaises(GraphError) as dep_ctx:
                sched.claim("t3", now=102.0)
            self.assertEqual(dep_ctx.exception.code, "node_not_ready")
            self.assertEqual(len(ledger.read_events()), events_before)

            record_bound_completion(ledger, sched, "t1", c1, now=103.0)
            c2 = sched.claim("t2", now=104.0)
            self.assertEqual([n["id"] for n in sched.ready(now=105.0)], ["t3"])

            record_bound_completion(ledger, sched, "t2", c2, now=106.0)
            self.assertEqual([n["id"] for n in sched.ready(now=107.0)], ["t3", "t4"])

            c3 = sched.claim("t3", now=108.0)
            self.assertEqual([n["id"] for n in sched.ready(now=109.0)], ["t4"])

            record_bound_completion(ledger, sched, "t3", c3, now=110.0)
            c4 = sched.claim("t4", now=111.0)
            record_bound_completion(ledger, sched, "t4", c4, now=112.0)
            self.assertEqual(sched.ready(now=113.0), [])

    def test_serial_shared_resource_chain_keeps_unrelated_node_ready(self):
        nodes = [
            _node("w1", ["src/w1.py"], shared_resources=["deploy_target:gate-1"]),
            _node(
                "w2",
                ["src/w2.py"],
                deps=["w1"],
                shared_resources=["deploy_target:gate-1"],
            ),
            _node("w3", ["src/w3.py"]),
        ]
        with config_test_dir() as tmp:
            ledger = Ledger(tmp)
            sched = Scheduler(nodes, ledger)
            c1 = sched.claim("w1", now=100.0)
            record_bound_completion(ledger, sched, "w1", c1, now=101.0)
            sched.claim("w2", now=102.0)
            self.assertEqual([n["id"] for n in sched.ready(now=103.0)], ["w3"])

    def test_unmet_dependency_claim_refused_without_ledger_write(self):
        nodes = [_node("b", ["src/b.py"]), _node("a", ["src/a.py"], deps=["b"])]
        with config_test_dir() as tmp:
            ledger = Ledger(tmp)
            sched = Scheduler(nodes, ledger)
            with self.assertRaises(GraphError) as ctx:
                sched.claim("a", now=100.0)
            self.assertEqual(ctx.exception.code, "node_not_ready")
            self.assertEqual(ledger.read_events(), [])

    def test_invalid_runtime_ids_done_reclaim_and_invalid_graph_rejected(self):
        nodes = [_node("t1", ["src/a.py"]), _node("t2", ["src/b.py"])]
        with config_test_dir() as tmp:
            ledger = Ledger(tmp)
            sched = Scheduler(nodes, ledger)

            with self.assertRaises(GraphError) as claim_ctx:
                sched.claim("nope", now=100.0)
            self.assertEqual(claim_ctx.exception.code, "unknown_node")

            with self.assertRaises(GraphError) as comp_ctx:
                sched.complete("nope", 1, now=100.0)
            self.assertEqual(comp_ctx.exception.code, "unknown_node")

            with self.assertRaises(GraphError) as exp_ctx:
                sched.expire("nope", "stopped", now=100.0)
            self.assertEqual(exp_ctx.exception.code, "unknown_node")

            c1 = sched.claim("t1", now=101.0)
            with self.assertRaises(GraphError) as active_ctx:
                sched.claim("t1", now=102.0)
            self.assertEqual(active_ctx.exception.code, "node_not_ready")

            record_bound_completion(ledger, sched, "t1", c1, now=103.0)
            with self.assertRaises(GraphError) as done_ctx:
                sched.claim("t1", now=104.0)
            self.assertEqual(done_ctx.exception.code, "node_not_ready")

            # A stray post-receipt claim event in the ledger must not flip a done node back to active.
            ledger.append(_claim_event("t1", attempt=2, fence=99, ts=105.0))
            replayed = Scheduler(nodes, Ledger(tmp))
            self.assertTrue(replayed.claims["t1"]["done"])
            self.assertFalse(replayed.claims["t1"]["active"])

            conflicting = [_node("x", ["src/same.py"]), _node("y", ["src/same.py"])]
            with self.assertRaises(GraphError) as bad_graph_ctx:
                Scheduler(conflicting, Ledger(tmp))
            self.assertEqual(bad_graph_ctx.exception.code, "overlapping_owned_files")

    def test_ledger_replay_rejects_running_node_with_unmet_dependency(self):
        nodes = [_node("b", ["src/b.py"]), _node("a", ["src/a.py"], deps=["b"])]
        with config_test_dir() as tmp:
            ledger = Ledger(tmp)
            ledger.append(_claim_event("a", attempt=1, fence=1, ts=100.0))
            with self.assertRaises(GraphError):
                sched = Scheduler(nodes, ledger)
                sched.ready(now=101.0)

    def test_scheduler_modules_forbid_network_and_subprocess_imports(self):
        for rel in (
            Path("src/workro/scheduler.py"),
            Path("src/workro/scheduler_graph.py"),
            Path("src/workro/scheduler_runtime.py"),
            Path("src/workro/ledger.py"),
            Path("src/workro/redclass.py"),
        ):
            with self.subTest(module=rel.as_posix()):
                imported = _collect_imported_roots(REPO_ROOT / rel)
                forbidden = sorted(imported & FORBIDDEN_OFFLINE_MODULES)
                self.assertEqual(forbidden, [])

    def test_validation_and_ready_run_offline_under_hostile_path(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            fake_bin = root / "fake-bin"
            clean_cwd = root / "clean-cwd"
            state_dir = root / "state"
            hit_log = root / "stub-hits.log"
            fake_bin.mkdir()
            clean_cwd.mkdir()

            for tool in ("git", "gh", "orca", "curl", "ssh"):
                stub = fake_bin / tool
                stub.write_text(
                    "#!/bin/sh\n"
                    f'printf "%s\\n" "$0" >> "{hit_log}"\n'
                    "exit 99\n",
                    encoding="utf-8",
                )
                os.chmod(stub, stat.S_IRWXU)

            nodes = [_node("n1", ["src/a.py"]), _node("n2", ["src/b.py"], deps=["n1"])]
            probe_code = (
                "import json, sys\n"
                "from workro.ledger import Ledger\n"
                "from workro.scheduler import Scheduler, validate_graph\n"
                "nodes = json.loads(sys.stdin.read())\n"
                "assert validate_graph(nodes) is True\n"
                "sched = Scheduler(nodes, Ledger(sys.argv[1]))\n"
                "print(json.dumps([n['id'] for n in sched.ready(now=100.0)]))\n"
            )

            env = {
                "PATH": str(fake_bin),
                "HOME": str(root / "nonexistent-home"),
                "PYTHONPATH": str(REPO_ROOT / "src"),
            }
            proc = subprocess.run(
                [sys.executable, "-c", probe_code, str(state_dir)],
                cwd=str(clean_cwd),
                env=env,
                input=json.dumps(nodes),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(json.loads(proc.stdout.strip()), ["n1"])
            self.assertFalse(hit_log.exists(), "external CLI stub must never be invoked")
            self.assertEqual(list(clean_cwd.iterdir()), [])


from tests.cli_harness import CliFlowMixin


class CharClassOverlapPlanCliTests(CliFlowMixin, unittest.TestCase):
    """CLI `plan` tests for character-class overlap normalisation."""

    def test_plan_rejects_mixed_case_char_class_overlap_with_underscore(self):
        handover = {
            "item_ref": "item-charclass-overlap",
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "draft_split": [
                {
                    "id": "impl-charclass-a",
                    "type": "implement",
                    "risk": "small",
                    "hard_deps": [],
                    "owned_files": ["docs/[A-z].md"],
                    "data": {},
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                },
                {
                    "id": "impl-charclass-b",
                    "type": "implement",
                    "risk": "small",
                    "hard_deps": [],
                    "owned_files": ["docs/_.md"],
                    "data": {},
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                },
            ],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        intake_code, _, intake_err = self.invoke("intake-handover", str(self.handover_file))
        self.assertEqual(intake_code, 0, msg=intake_err)

        plan_code, plan_rows, plan_err = self.invoke("plan", "item-charclass-overlap")
        self.assertEqual(plan_code, 2)
        self.assertTrue(plan_rows)
        self.assertIn("overlapping_owned_files", plan_rows[0].get("error", ""))
        self.assertIn("overlapping_owned_files", plan_err)
        events = Ledger(self.state).read_events()
        self.assertEqual(events[-1]["type"], "graph_rejected")
        self.assertEqual(events[-1]["reason"], "overlapping_owned_files")


class CharClassOverlapValidationTests(unittest.TestCase):
    """Direct validate_graph / paths_overlap tests for character-class bounds."""

    def test_validate_graph_rejects_mixed_case_char_class_overlap_with_underscore(self):
        self.assertTrue(paths_overlap("docs/[A-z].md", "docs/_.md"))
        nodes = [
            _node("a", ["docs/[A-z].md"], repo="org-a/repo-1"),
            _node("b", ["docs/_.md"], repo="org-a/repo-1"),
        ]
        with self.assertRaises(GraphError) as ctx:
            validate_graph(nodes)
        self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_validate_graph_rejects_mixed_case_char_class_overlap_with_letters(self):
        for target in ("docs/Q.md", "docs/q.md"):
            with self.subTest(target=target):
                self.assertTrue(paths_overlap("docs/[A-z].md", target))
                nodes = [
                    _node("a", ["docs/[A-z].md"], repo="org-a/repo-1"),
                    _node("b", [target], repo="org-a/repo-1"),
                ]
                with self.assertRaises(GraphError) as ctx:
                    validate_graph(nodes)
                self.assertEqual(ctx.exception.code, "overlapping_owned_files")

    def test_validate_graph_accepts_disjoint_digit_char_class_and_letter(self):
        self.assertFalse(paths_overlap("docs/[0-9].md", "docs/a.md"))
        nodes = [
            _node("a", ["docs/[0-9].md"], repo="org-a/repo-1"),
            _node("b", ["docs/a.md"], repo="org-a/repo-1"),
        ]
        self.assertTrue(validate_graph(nodes))


if __name__ == "__main__":
    unittest.main()
