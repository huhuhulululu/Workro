import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests._helpers_route import review_delivery_env
from tests.cli_harness import write_synthetic_repo_policy
from workro import accept, ledger, route


DRIVER = Path(__file__).resolve().parents[1] / "bin" / "workro-run"


class BatchGuardrailTests(unittest.TestCase):
    def setUp(self):
        self.driver = runpy.run_path(str(DRIVER))["main"].__globals__
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.home = self.root / "home"
        self.home.mkdir()
        write_synthetic_repo_policy(self.root, "fixture")
        self.args = ["--repo", "fixture", "--data-level", "normal", "--config-dir", str(self.root)]

    def run_driver(self, args):
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            return self.driver["main"](args)

    def run_batch(self, changes, expected):
        args = list(self.args)
        for index, change in enumerate(changes):
            spec = self.root / f"spec-{index}.json"
            spec.write_text(json.dumps({"task_file": "task.txt", "title": "fixture", "allowed_files": [f"src/file-{index}"], **change}))
            args.extend(("--task-spec", str(spec)))
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            self.run_driver(args)
        self.assertEqual(caught.exception.code, expected, errors.getvalue())
        return errors.getvalue()

    def record_review(self, state_dir, base, tip):
        report = state_dir / "reports" / "r1-rev.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"repo": "example/synth-repo", "base": base, "tip": tip,
                                      "diff_sha256": "c" * 64, "verdict": "approve"}), encoding="utf-8")
        ledger.Ledger(str(state_dir)).append({"type": "receipt", "node": "r1-rev", "status": "completed",
                                              "exit_code": 0, "report_path": str(report.relative_to(state_dir))})

    def test_conflicts_reject_before_any_dispatch(self):
        for left, right, label in (
            ({"allowed_files": ["src/*"]}, {}, "src/file-1"),
            ({"allowed_files": ["src/"]}, {}, "src/file-1"),
            ({"shared_resources": {"lockfile": "shared.lock"}}, {"shared_resources": {"lockfile": "shared.lock"}}, "shared_resources"),
            ({"shared_resources": ["lockfile:pkg.lock"]}, {"shared_resources": ["lockfile:pkg.lock"]}, "pkg.lock"),
        ):
            with self.subTest(label=label), patch.dict(self.driver, {"run_task": Mock()}) as namespace:
                error = self.run_batch([left, right, {"allowed_files": ["docs/unrelated.md"]}], 1)
                for name in ("spec-0.json", "spec-1.json", label):
                    self.assertIn(name, error)
                self.assertNotIn("spec-2.json", error)
                namespace["run_task"].assert_not_called()

    def test_batch_conflict_case_insensitive_apfs_fail_closed_and_segment_prefixes(self):
        (self.root / "limits.json").write_text(json.dumps({"local_workers": {"value": [1, 3]}}))
        overlap_cases = (
            ("src/[a]", "src/**/b", "src/a"),
            ("SRC/[a]", "src/**/b", "src/a"),
            ("src/[!A][[].py", "src/a[.py", "src/a[.py"),
            ("src/[!A]/**", "src/a", "src/a/x[.py"),
            ("src/a/b", "src/**/c.py", "src/a/b/c.py"),
            ("src/[!a-z][[].py", "src/A[.py", "src/A[.py"),
            ("src/**", "src/foo.py", "src/foo.py"),
        )
        for left_pat, right_pat, witness_path in overlap_cases:
            with self.subTest(kind="conflict", left=left_pat, right=right_pat):
                self.assertTrue(accept.path_within_owned_files(witness_path, [left_pat]))
                # src/**/b does not cover src/a, but the two orders still conflict.
                self.assertEqual(accept.path_within_owned_files(witness_path, [right_pat]), right_pat != "src/**/b")
                with patch.dict(self.driver, {"run_task": Mock()}) as namespace:
                    error = self.run_batch(
                        [
                            {"allowed_files": [left_pat]},
                            {"allowed_files": [right_pat]},
                            {"allowed_files": ["docs/unrelated.md"]},
                        ],
                        1,
                    )
                    for expected in ("spec-0.json", "spec-1.json", left_pat, right_pat):
                        self.assertIn(expected, error)
                    self.assertNotIn("spec-2.json", error)
                    namespace["run_task"].assert_not_called()

        # First-segment glob has an empty leading prefix and conservatively conflicts with any other spec.
        with self.subTest(kind="empty_leading_prefix", left="*.py", right="docs/anything.txt"):
            with patch.dict(self.driver, {"run_task": Mock()}) as namespace:
                error = self.run_batch(
                    [{"allowed_files": ["*.py"]}, {"allowed_files": ["docs/anything.txt"]}],
                    1,
                )
                for expected in ("spec-0.json", "spec-1.json", "*.py", "docs/anything.txt"):
                    self.assertIn(expected, error)
                namespace["run_task"].assert_not_called()

        # Non-overlapping literal siblings and patterns in different directories are allowed.
        for left_pat, right_pat in (
            ("src/a", "src/ab"),
            ("src/a/*", "src/ab/x"),
            ("src/[a]", "docs/**/b"),
            ("pkg_a/[!A][[].py", "pkg_b/a[.py"),
            ("src/mod_a/*.py", "src/mod_b/file.py"),
        ):
            with self.subTest(kind="disjoint", left=left_pat, right=right_pat):
                with patch.dict(self.driver, {"run_task": Mock()}) as namespace:
                    self.run_batch([{"allowed_files": [left_pat]}, {"allowed_files": [right_pat]}], 0)
                    self.assertEqual(namespace["run_task"].call_count, 2)

    def test_same_basename_specs_in_distinct_dirs_do_not_false_conflict(self):
        (self.root / "limits.json").write_text(json.dumps({"local_workers": {"value": [1, 2]}}))
        args = list(self.args)
        for idx in range(2):
            sub = self.root / f"dir-{idx}"
            sub.mkdir()
            spec = sub / "task.json"
            spec.write_text(json.dumps({"task_file": "task.txt", "title": "fixture", "allowed_files": [f"src/f{idx}.py"]}))
            args.extend(("--task-spec", str(spec)))
        errors = io.StringIO()
        with patch.dict(self.driver, {"run_task": Mock()}) as namespace:
            with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
                self.run_driver(args)
            self.assertEqual(caught.exception.code, 0, errors.getvalue())
            self.assertEqual(namespace["run_task"].call_count, 2)

    def test_batch_pool_respects_configured_cap(self):
        for config, spec_count, expected in (
            ({"local_workers": {"value": [1, 2]}}, 4, 2),
            ({"local_workers": {"value": [1, 3]}}, 2, 2),
            ({"local_workers": {"value": [1, 1]}, "plane_caps": {"value": {"local": 1, "remote": 1, "cloud": 1, "vm": 1}}}, 6, 4),
            ({"local_workers": {"value": [1, 2]}, "plane_caps": {"value": {"local": 2, "remote": 1, "cloud": 1, "vm": 1}}}, 3, 3),
        ):
            with self.subTest(config=config, spec_count=spec_count):
                (self.root / "limits.json").write_text(json.dumps(config))
                pool = Mock()
                pool.return_value.__enter__ = Mock(return_value=Mock(map=lambda worker, specs: map(worker, specs)))
                pool.return_value.__exit__ = Mock(return_value=False)
                with patch.dict(self.driver, {"ThreadPoolExecutor": pool, "run_task": Mock()}):
                    self.run_batch([{} for _ in range(spec_count)], 0)
                pool.assert_called_once_with(max_workers=expected)

    def test_batch_rejects_empty_or_invalid_plane_caps_before_dispatch(self):
        for bad_caps in ({}, {"value": {}}, {"value": {"local": 2, "remote": 0, "cloud": 1, "vm": 1}}, "bad"):
            with self.subTest(bad_caps=bad_caps):
                (self.root / "limits.json").write_text(json.dumps({"local_workers": {"value": [1, 2]}, "plane_caps": bad_caps}))
                with patch.dict(self.driver, {"run_task": Mock()}) as namespace:
                    self.run_batch([{}, {}], 1)
                    namespace["run_task"].assert_not_called()

    def test_dispatch_waits_on_inflight_cap_and_stops_immediately_on_terminal_reasons(self):
        shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, '{"reason":"workro_inflight_cap"}', ""),
                                  subprocess.CompletedProcess([], 0, '{"dispatched":true}', "")])
        with patch.dict(self.driver, {"sh": shell}), patch.object(self.driver["time"], "sleep"):
            self.assertTrue(self.driver["run_json"](["dispatch"], {}, "cfg", "dispatch", ["status"], capacity_wait=3)["dispatched"])
        self.assertEqual(shell.call_count, 2)

        for payload, expected_text in (
            ('{"routed":false,"reason":"all_lanes_failed","excluded":[{"cand":"l1","reason":"local_capacity"}]}', "all_lanes_failed"),
            ('{"dispatched":false,"status":"unknown_submitted","reason":"remote_dispatch_timeout","terminal_reason":"submission_unknown"}', "submission_unknown"),
        ):
            with self.subTest(expected=expected_text):
                shell2 = Mock(return_value=subprocess.CompletedProcess([], 1, payload, ""))
                err = io.StringIO()
                with patch.dict(self.driver, {"sh": shell2}), patch.object(self.driver["time"], "sleep"), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    self.driver["run_json"](["dispatch"], {}, "cfg", "dispatch", ["status"], capacity_wait=3, allow_reroute=True)
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(shell2.call_count, 1)
                self.assertIn(expected_text, err.getvalue())

    def test_batch_writer_submits_while_peer_waits_on_dispatch_capacity(self):
        (self.root / "task.txt").write_text("Implement fixture change.\n")
        (self.root / "limits.json").write_text(json.dumps({
            "local_workers": {"value": [1, 1]},
            "plane_caps": {"value": {"remote": 1, "local": 1, "cloud": 1, "vm": 1}},
        }))
        self.args.extend(("--run-id", "batch", "--base-sha", "a" * 40,
                          "--scope-check-off", "--timeout", "15"))
        first, second = "batch-1-impl", "batch-2-impl"
        first_at_cap, second_submitted = threading.Event(), threading.Event()
        placements, submits = {first: "remote-a", second: "local"}, []

        now, pauses = [0.0], []

        def fake_sleep(seconds):
            # The first writer's pause lasts until the second writer has really submitted.
            pauses.append(seconds)
            self.assertTrue(second_submitted.wait(30), "second writer never submitted during the pause")
            now[0] += seconds

        def fake_sh(cmd, env, cwd=None, timeout=None):
            step = cmd[3]
            rc, payload = 0, {"ok": True}
            if step == "next":
                target = env["WORKRO_NEXT_NODE"]
                if target == second:
                    self.assertTrue(first_at_cap.wait(5), "first writer never hit the dispatch cap")
                payload = {"claimable": True, "node": target, "attempt": 1}
            elif step == "route":
                payload = {"decision": {"placement": placements[cmd[4]]}}
            elif step == "dispatch":
                nid = cmd[4]
                # Keep the remote slot occupied until the local writer submits.
                if nid == first and not second_submitted.is_set():
                    first_at_cap.set()
                    rc, payload = 1, {"dispatched": False, "dispatch_outcome": "refused", "reason": "workro_inflight_cap"}
                else:
                    submits.append((nid, placements[nid]))
                    if nid == second:
                        second_submitted.set()
                    payload = {"status": "submitted", "dispatch_id": nid}
            elif step == "collect":
                rc, payload = 1, {"reason": "fixture stops after submit"}
            return subprocess.CompletedProcess(cmd, rc, json.dumps(payload), "")

        preflight = Mock(return_value=("orca", "git", str(self.root), "https://example.invalid/r.git", ["true"], None, None))
        with patch.dict(self.driver, {"sh": fake_sh, "preflight": preflight,
                                      "time": SimpleNamespace(monotonic=lambda: now[0], sleep=fake_sleep),
                                      "collect_local": Mock(side_effect=SystemExit("fixture stops after submit"))}):
            err = self.run_batch([{"verify": ["true"]}, {"verify": ["true"]}], 1)
        self.assertTrue(first_at_cap.is_set(), err)
        self.assertEqual(pauses, [5.0], err)
        self.assertEqual(submits, [(second, "local"), (first, "remote-a")], err)

    def test_no_legal_candidate_waits_when_any_exclusion_is_inflight_cap(self):
        plane = {
            "routed": False,
            "reason": "no_legal_candidate",
            "excluded": [
                {"cand": "grok-remote/grok-4.7", "reason": "plane_inflight_cap"},
                {"cand": "codex-remote/gpt-6.2-sol", "reason": "plane_inflight_cap"},
                {"cand": "codex-remote-b/gpt-6.2-sol", "reason": "plane_inflight_cap"},
            ],
        }
        detail = (
            "no_legal_candidate (grok-remote/grok-4.7: plane_inflight_cap, "
            "codex-remote/gpt-6.2-sol: plane_inflight_cap, "
            "codex-remote-b/gpt-6.2-sol: plane_inflight_cap)"
        )
        ok = subprocess.CompletedProcess([], 0, '{"routed":true}', "")

        def invoke(shell, capacity_wait, *, monotonic=None, allow_reroute=False, sleep=None):
            err = io.StringIO()
            contexts = [
                patch.dict(self.driver, {"sh": shell}),
                patch.object(self.driver["time"], "sleep", sleep or Mock()),
            ]
            if monotonic is not None:
                contexts.append(patch.object(self.driver["time"], "monotonic", monotonic))
            with contextlib.ExitStack() as stack:
                for item in contexts:
                    stack.enter_context(item)
                with contextlib.redirect_stderr(err):
                    try:
                        doc = self.driver["run_json"](
                            ["route"], {}, "cfg", "route run-tc4g-2-impl", ["status"],
                            capacity_wait, allow_reroute=allow_reroute,
                        )
                    except SystemExit as exc:
                        return exc, err.getvalue(), None
            return None, err.getvalue(), doc

        shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, json.dumps(plane), ""), ok])
        caught, err, doc = invoke(shell, 3)
        self.assertIsNone(caught, err)
        self.assertTrue(doc["routed"])
        self.assertEqual(shell.call_count, 2)

        for reason in ("lane_inflight_cap", "local_capacity", "workro_inflight_cap"):
            body = {"routed": False, "reason": "no_legal_candidate", "excluded": [
                {"cand": "lane-a/model", "reason": reason},
                {"cand": "lane-b/model", "reason": "plane_inflight_cap"},
            ]}
            shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, json.dumps(body), ""), ok])
            caught, err, doc = invoke(shell, 3)
            self.assertIsNone(caught, err)
            self.assertEqual(shell.call_count, 2, reason)

        ticks = {"n": 0}

        def mono():
            ticks["n"] += 1
            return 0.0 if ticks["n"] < 6 else 100.0

        def bounded_sleep(_seconds):
            bounded_sleep.n += 1
            if bounded_sleep.n > 20:
                raise AssertionError("capacity wait did not honor the deadline")

        bounded_sleep.n = 0
        shell = Mock(return_value=subprocess.CompletedProcess([], 1, json.dumps(plane), ""))
        caught, err, doc = invoke(shell, 1, monotonic=mono, sleep=bounded_sleep)
        self.assertEqual(caught.code, 1)
        self.assertGreaterEqual(shell.call_count, 2)
        self.assertLess(shell.call_count, 8)
        self.assertGreaterEqual(bounded_sleep.n, 1)
        self.assertIn(detail, err)

        def immediate(payload, capacity_wait=3, **kwargs):
            shell = Mock(return_value=subprocess.CompletedProcess([], 1, json.dumps(payload), ""))
            caught, err, _doc = invoke(shell, capacity_wait, **kwargs)
            self.assertEqual(getattr(caught, "code", None), 1, err)
            self.assertEqual(shell.call_count, 1, err)
            return err

        for extra in ("capability_unrated", "previous_attempt_failed"):
            body = {"routed": False, "reason": "no_legal_candidate", "excluded": [
                {"cand": "grok-remote/grok-4.7", "reason": "plane_inflight_cap"},
                {"cand": "codex-remote/gpt-6.2-sol", "reason": extra},
            ]}
            shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, json.dumps(body), ""), ok])
            caught, err, doc = invoke(shell, 3)
            self.assertIsNone(caught, err)
            self.assertTrue(doc["routed"])
            self.assertEqual(shell.call_count, 2, extra)

        immediate({
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": "grok-local/grok-4", "reason": "capacity_exhausted"}],
        })
        immediate({
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [{"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"}],
        })
        immediate({
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [
                {"cand": "agy-cloud/gemini-2.5-pro", "reason": "review_placement_not_deliverable"},
                {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
            ],
        })
        immediate({"routed": False, "reason": "no_legal_candidate", "excluded": []})
        immediate({"routed": False, "reason": "no_legal_candidate"})
        self.assertIn(detail, immediate(plane, capacity_wait=0))
        self.assertIn("all_lanes_failed", immediate({
            "routed": False, "reason": "all_lanes_failed", "excluded": plane["excluded"],
        }))

        pre = {"failure_class": "pre_submit_failure", "reason": "pre_submit_failure", "excluded": plane["excluded"]}
        shell = Mock(return_value=subprocess.CompletedProcess([], 1, json.dumps(pre), ""))
        caught, err, doc = invoke(shell, 3, allow_reroute=True)
        self.assertIsNone(caught, err)
        self.assertEqual(shell.call_count, 1)
        self.assertEqual(doc["reason"], "pre_submit_failure")

    def local_writer_route(self, reading, *, taken_at=None, limits=None):
        """Real route result for an implement node whose only lane is local (caps: 3 workers, 12 processes)."""
        now = "2026-12-09T17:49:36+00:00"
        node, config, snapshot = review_delivery_env(now=now, node_type="implement")
        config["routing"]["ratings"] = [dict(config["routing"]["ratings"][2], task_type="implement")]
        config["lanes"]["lanes"] = [lane for lane in config["lanes"]["lanes"] if lane["id"] == "grok-local"]
        config["limits"].update(limits or {})
        snapshot["local"] = reading
        snapshot["taken_at"] = taken_at or now
        return route.route(node, config, snapshot, now)

    def run_route_results(self, results, capacity_wait, **clock):
        replies = [subprocess.CompletedProcess([], 0 if doc.get("placement") else 1, json.dumps(doc), "")
                   for doc in results]
        shell = Mock(side_effect=lambda *_args, **_kwargs: replies.pop(0) if len(replies) > 1 else replies[0])
        err, doc, code = io.StringIO(), None, None
        with patch.dict(self.driver, {"sh": shell}), contextlib.redirect_stderr(err), \
                patch.multiple(self.driver["time"], **{"sleep": Mock(), **clock}):
            try:
                doc = self.driver["run_json"](["route"], {}, "cfg", "route r1-impl", ["status"], capacity_wait)
            except SystemExit as exc:
                code = exc.code
        return shell.call_count, doc, code, err.getvalue()

    def assert_local_row(self, result, reason):
        self.assertEqual(result["reason"], "no_legal_candidate", result)
        self.assertEqual(result["excluded"], [{"cand": "grok-local/grok-4/acct-b1", "reason": reason}])

    def test_implement_waits_while_the_local_machine_is_busy(self):
        busy = self.local_writer_route({"active_workers": 3, "external_procs": 2, "state": "exhausted"})
        free = self.local_writer_route({"active_workers": 1, "external_procs": 2, "state": "enough"})
        self.assertEqual(free["lane_id"], "grok-local", free)
        calls, doc, code, err = self.run_route_results([busy, free], 6)
        self.assertEqual((calls, doc, code), (2, free, None), err)
        self.assert_local_row(busy, "local_busy")

        # The patched sleep advances the clock, so the wait ends exactly at the deadline.
        now = [0.0]
        calls, _doc, code, err = self.run_route_results(
            [busy], 16, monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        self.assertEqual((calls, code, now[0]), (4, 1, 16.0), err)
        self.assertIn("no_legal_candidate (grok-local/grok-4/acct-b1: local_busy)", err)

    def test_implement_stops_at_once_when_local_capacity_is_not_a_busy_reading(self):
        over = {"active_workers": 4, "external_procs": 13, "state": "exhausted"}
        cases = {
            "missing": (None, {}),
            "unknown": (dict(over, state="unknown"), {}),
            "zero process cap": (dict(over, active_workers=1), {"limits": {"external_procs": {"value": 0}}}),
        }
        for pair in ([0, 0], [1, 0], [4, 3], [True, 3], [3]):
            cases[f"worker cap {pair}"] = (over, {"limits": {"local_workers": {"value": pair}}})
        for name, (reading, kwargs) in cases.items():
            with self.subTest(name), contextlib.ExitStack() as stack:
                if name.startswith("worker cap"):
                    # plane_caps validation refuses this limit before any lane is examined; pass it to reach the row.
                    refused = self.local_writer_route(reading, **kwargs)
                    self.assertIn("plane_caps", refused["reason"])
                    stack.enter_context(patch.object(route, "_parse_plane_caps", return_value=({"local": 3}, None)))
                result = self.local_writer_route(reading, **kwargs)
                self.assert_local_row(result, "local_capacity")
                calls, _doc, code, err = self.run_route_results([result], 3)
                self.assertEqual((calls, code), (1, 1), err)

        # A stale clock also voids the account reading, whose earlier check names the row first.
        stale = self.local_writer_route(over, taken_at="2026-12-09T17:00:00+00:00")
        self.assert_local_row(stale, "capacity_unknown")
        calls, _doc, code, err = self.run_route_results([stale], 3)
        self.assertEqual((calls, code), (1, 1), err)
        config = review_delivery_env(now="2026-12-09T17:49:36+00:00")[1]
        for fresh, reason in ((True, "local_busy"), (False, "local_capacity")):
            self.assertEqual(route._local_exclusion({"local": over}, config, fresh, "implement"), reason)

    def test_placement_constraint_rows_wait_and_malformed_or_late_retry_do_not(self):
        # route.py labels an off-constraint lane as lane_id/model with reason placement_constraint (route.py:1559).
        pinned = {
            "routed": False,
            "reason": "no_legal_candidate",
            "excluded": [
                {"cand": "codex-local/gpt-5.4", "reason": "placement_constraint"},
                {"cand": "grok-local/grok-4", "reason": "placement_constraint"},
                {"cand": "claude-cloud/claude-sonnet-4-6", "reason": "placement_constraint"},
                {"cand": "grok-remote/grok-4.7", "reason": "plane_inflight_cap"},
                {"cand": "codex-remote/gpt-6.2-sol", "reason": "plane_inflight_cap"},
                {"cand": "codex-remote-b/gpt-6.2-sol", "reason": "plane_inflight_cap"},
            ],
        }
        ok = subprocess.CompletedProcess([], 0, '{"routed":true}', "")
        blocked = subprocess.CompletedProcess([], 1, json.dumps(pinned), "")

        def invoke(shell, capacity_wait, *, monotonic=None, sleep=None):
            err = io.StringIO()
            contexts = [patch.dict(self.driver, {"sh": shell}), patch.object(self.driver["time"], "sleep", sleep or Mock())]
            if monotonic is not None:
                contexts.append(patch.object(self.driver["time"], "monotonic", monotonic))
            with contextlib.ExitStack() as stack:
                for item in contexts:
                    stack.enter_context(item)
                with contextlib.redirect_stderr(err):
                    try:
                        doc = self.driver["run_json"](["route"], {}, "cfg", "route run-tc4g-2-impl", ["status"], capacity_wait)
                    except SystemExit as exc:
                        return exc, err.getvalue(), None
            return None, err.getvalue(), doc

        shell = Mock(side_effect=[blocked, ok])
        caught, err, doc = invoke(shell, 3)
        self.assertIsNone(caught, err)
        self.assertTrue(doc["routed"])
        self.assertEqual(shell.call_count, 2)

        clock = iter((0.0, 0.4, 10.0))

        def mono():
            try:
                mono.last = next(clock)
            except StopIteration:
                mono.last = 10.0
            return mono.last

        def bounded_sleep(_seconds):
            bounded_sleep.n += 1
            if bounded_sleep.n > 5:
                raise AssertionError("capacity wait did not honor the deadline")

        bounded_sleep.n = 0
        shell = Mock(return_value=blocked)
        caught, err, _doc = invoke(shell, 1, monotonic=mono, sleep=bounded_sleep)
        self.assertEqual(getattr(caught, "code", None), 1, err)
        self.assertEqual(shell.call_count, 1, err)
        self.assertGreaterEqual(bounded_sleep.n, 1)
        self.assertGreaterEqual(mono.last, 1.0)
        self.assertIn("plane_inflight_cap", err)
        self.assertNotIn("TypeError", err)

        def immediate(payload):
            shell = Mock(return_value=subprocess.CompletedProcess([], 1, json.dumps(payload), ""))
            caught, err, _doc = invoke(shell, 3)
            self.assertEqual(getattr(caught, "code", None), 1, err)
            self.assertEqual(shell.call_count, 1, err)
            self.assertNotIn("TypeError", err)
            self.assertNotIn("AttributeError", err)

        mixed_malformed = {
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [
                {"cand": "grok-remote/grok-4.7", "reason": "plane_inflight_cap"},
                {"cand": "codex-local/gpt-5.4", "reason": "placement_constraint"},
                {"cand": "codex-remote/gpt-6.2-sol", "reason": ["plane_inflight_cap"]},
                {"cand": "agy-remote/model", "reason": {"kind": "plane_inflight_cap"}},
                "not-a-row",
            ],
        }
        shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, json.dumps(mixed_malformed), ""), ok])
        caught, err, doc = invoke(shell, 3)
        self.assertIsNone(caught, err)
        self.assertTrue(doc["routed"])
        self.assertEqual(shell.call_count, 2)
        immediate({
            "routed": False, "reason": "no_legal_candidate",
            "excluded": [
                {"cand": "codex-local/gpt-5.4", "reason": "placement_constraint"},
                {"cand": "codex-remote/gpt-6.2-sol", "reason": ["plane_inflight_cap"]},
                {"cand": "agy-remote/model", "reason": {"kind": "plane_inflight_cap"}},
                "not-a-row",
            ],
        })
        immediate({
            "reason": "backpressure",
            "excluded": ["not-a-row", {"cand": "grok-local/grok-4", "reason": ["local_capacity"]}],
        })
        for extra in ("capacity_exhausted", "subscription_not_exhausted"):
            body = {
                "routed": False, "reason": "no_legal_candidate",
                "excluded": [
                    {"cand": "codex-local/gpt-5.4", "reason": "placement_constraint"},
                    {"cand": "grok-remote/grok-4.7", "reason": "plane_inflight_cap"},
                    {"cand": "codex-remote/gpt-6.2-sol", "reason": extra},
                ],
            }
            shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, json.dumps(body), ""), ok])
            caught, err, doc = invoke(shell, 3)
            self.assertIsNone(caught, err)
            self.assertTrue(doc["routed"])
            self.assertEqual(shell.call_count, 2, extra)

    def test_track_c_review_no_legal_candidate_waits_on_plane_cap_rows(self):
        evidence = (
            '{"routed":false,"reason":"no_legal_candidate","excluded":['
            '{"cand":"cursor-local/composer-2.5/000000","reason":"capacity_exhausted"},'
            '{"cand":"cursor-cloud/composer-2.5","reason":"lane_not_live"},'
            '{"cand":"grok-local/grok-4.7","reason":"writer_family"},'
            '{"cand":"grok-remote/grok-4.7","reason":"writer_family"},'
            '{"cand":"agy-local/gemini-4-neon/111111","reason":"capacity_exhausted"},'
            '{"cand":"agy-native/gemini-4-neon","reason":"lane_not_live"},'
            '{"cand":"agy-cloud/gemini-4-neon/111111","reason":"capacity_exhausted"},'
            '{"cand":"cursor-local/grok-4.7","reason":"writer_family"},'
            '{"cand":"cursor-cloud/grok-4.7","reason":"writer_family"},'
            '{"cand":"codex-local/gpt-6.2-sol","reason":"lane_not_live"},'
            '{"cand":"codex-remote/gpt-6.2-sol","reason":"plane_inflight_cap"},'
            '{"cand":"codex-remote-b/gpt-6.2-sol","reason":"plane_inflight_cap"}]}'
        )
        ok = subprocess.CompletedProcess([], 0, '{"routed":true}', "")
        shell = Mock(side_effect=[subprocess.CompletedProcess([], 1, evidence, ""), ok])
        with patch.dict(self.driver, {"sh": shell}), patch.object(self.driver["time"], "sleep"):
            doc = self.driver["run_json"](["route"], {}, "cfg", "route run-tc4h-3-rev", ["status"], 3)
        self.assertTrue(doc["routed"])
        self.assertEqual(shell.call_count, 2)

    def test_driver_auto_reroutes_on_pre_submit_failure_without_human_message_and_handles_terminals(self):
        task_file = self.root / "task.md"
        task_file.write_text("Implement fixture change.\n", encoding="utf-8")
        repo_dir = self.root / "repo"
        repo_dir.mkdir()
        base_sha = "a" * 40
        tip_sha = "b" * 40
        base_args = [
            "--task-file", str(task_file), "--repo", "example/synth-repo",
            "--allowed-file", "src/a.py", "--verify", "true", "--data-level", "normal",
            "--title", "fixture", "--config-dir", str(self.root / "cfg"),
            "--state-dir", str(self.root / "state"), "--run-id", "r1",
            "--base-sha", base_sha, "--poll-interval", "0.01", "--timeout", "5", "--scope-check-off",
        ]
        (self.root / "cfg").mkdir()
        (self.root / "cfg" / "local-exec.json").write_text("{}")
        write_synthetic_repo_policy(self.root / "cfg", "example/synth-repo")

        def run_scenario(route_replies, dispatch_replies, *, complete_local=False):
            state_dir = self.root / f"state-{len(route_replies)}-{len(dispatch_replies)}-{id(route_replies)}"
            args = [str(state_dir) if a == str(self.root / "state") else a for a in base_args]
            if complete_local:
                args.append("--no-rework")
            seen_cmds = []
            r_iter, d_iter = iter(route_replies), iter(dispatch_replies)

            def fake_sh(cmd, env, cwd=None, timeout=None):
                seen_cmds.append(cmd)
                sub = cmd[3] if len(cmd) > 3 and cmd[1] == "--state-dir" else ""
                nid = cmd[4] if len(cmd) > 4 and cmd[1] == "--state-dir" else ""
                if sub in ("intake-handover", "plan", "accept"):
                    return subprocess.CompletedProcess(cmd, 0, '{"ok":true}', "")
                if sub == "open-pr":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"pr_url": "https://example.invalid/pr/1", "branch": "workro/r1-impl"}), "")
                if sub == "next":
                    target = env.get("WORKRO_NEXT_NODE") or ("r1-rev" if any(c[3:5] == ["dispatch", "r1-impl"] for c in seen_cmds if len(c) > 4) else "r1-impl")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"claimable": True, "node": target, "attempt": 1}), "")
                if sub == "route":
                    rc, payload = next(r_iter)
                    return subprocess.CompletedProcess(cmd, rc, json.dumps(payload), "")
                if sub == "dispatch":
                    rc, payload = next(d_iter)
                    if complete_local and rc == 0 and nid == "r1-impl":
                        ledger.Ledger(str(state_dir)).append_many([
                            {"type": "submit", "node": "r1-impl", "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted", "placement": "local", "family": "openai", "sha": base_sha, "worktree_path": str(repo_dir), "sample_ref": "ctx_ok"},
                            {"type": "receipt", "node": "r1-impl", "attempt": 1, "fence": 1, "status": "completed", "state": "completed", "exit_code": 0, "commit": tip_sha, "family": "openai", "sha": base_sha, "sample_ref": "ctx_ok"},
                        ])
                    if complete_local and rc == 0 and nid == "r1-rev":
                        self.record_review(state_dir, base_sha, tip_sha)
                    return subprocess.CompletedProcess(cmd, rc, json.dumps(payload), "")
                return subprocess.CompletedProcess(cmd, 0, "{}", "")

            preflight = Mock(return_value=("orca", "git", str(repo_dir), "https://example.invalid/r.git", ["true"], None, None))
            err, out = io.StringIO(), io.StringIO()
            with patch.dict(self.driver, {"sh": fake_sh, "preflight": preflight, "collect_local": Mock()}):
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                    try:
                        self.run_driver(args)
                        code = 0
                    except SystemExit as exc:
                        code = exc.code
            return code, out.getvalue(), err.getvalue(), seen_cmds

        # 1. pre_submit_failure on lane-1 silently reroutes to lane-2 with zero stderr human message.
        code, _, err, cmds = run_scenario(
            route_replies=[
                (0, {"routed": True, "decision": {"placement": "agy_cloud", "lane_id": "lane-1"}}),
                (0, {"routed": True, "decision": {"placement": "local", "lane_id": "lane-2"}}),
                (0, {"routed": True, "decision": {"placement": "local", "lane_id": "lane-rev"}}),
            ],
            dispatch_replies=[
                (1, {"dispatched": False, "status": "before_submit_point", "reason": "remote_dispatch_orca_terminal", "failure_class": "pre_submit_failure"}),
                (0, {"dispatched": True, "status": "completed", "dispatch_id": "ctx_ok"}),
                (0, {"dispatched": True, "status": "completed", "dispatch_id": "ctx_rev"}),
            ],
            complete_local=True,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual([c[3] for c in cmds if len(c) > 4 and c[1] == "--state-dir" and c[4] == "r1-impl" and c[3] in ("route", "dispatch")],
                         ["route", "dispatch", "route", "dispatch"])

        # 2. When no eligible lane remains after pre_submit_failure, end with all_lanes_failed.
        code, _, err, cmds = run_scenario(
            route_replies=[
                (0, {"routed": True, "decision": {"placement": "agy_cloud", "lane_id": "lane-1"}}),
                (1, {"routed": False, "reason": "all_lanes_failed", "excluded": [{"cand": "lane-1", "reason": "lane_excluded:lane-1:dispatch_failed"}]}),
            ],
            dispatch_replies=[
                (1, {"dispatched": False, "status": "before_submit_point", "reason": "remote_dispatch_orca_terminal", "failure_class": "pre_submit_failure"}),
            ],
        )
        self.assertEqual(code, 1)
        self.assertIn("all_lanes_failed", err)
        self.assertEqual([c[3] for c in cmds if len(c) > 3 and c[1] == "--state-dir" and c[3] in ("route", "dispatch")],
                         ["route", "dispatch", "route"])

        # 3. submission_unknown never reroutes and ends with terminal reason submission_unknown.
        code, _, err, cmds = run_scenario(
            route_replies=[
                (0, {"routed": True, "decision": {"placement": "agy_cloud", "lane_id": "lane-1"}}),
                (0, {"routed": True, "decision": {"placement": "local", "lane_id": "lane-2"}}),
            ],
            dispatch_replies=[
                (1, {"dispatched": False, "status": "unknown_submitted", "reason": "remote_dispatch_timeout", "failure_class": "submission_unknown", "terminal_reason": "submission_unknown"}),
            ],
        )
        self.assertEqual(code, 1)
        self.assertIn("submission_unknown", err)
        self.assertEqual([c[3] for c in cmds if len(c) > 3 and c[1] == "--state-dir" and c[3] in ("route", "dispatch")],
                         ["route", "dispatch"])

    def test_dead_reviewer_reroutes_to_a_second_verdict_and_other_orca_failures_stop(self):
        task_file = self.root / "task.md"
        task_file.write_text("Implement fixture change.\n", encoding="utf-8")
        repo_dir = self.root / "repo"
        repo_dir.mkdir()
        base_sha, tip_sha = "a" * 40, "b" * 40
        (self.root / "cfg").mkdir(exist_ok=True)
        (self.root / "cfg" / "local-exec.json").write_text("{}")
        write_synthetic_repo_policy(self.root / "cfg", "example/synth-repo")
        dead = ("orca_worker_errored", "orca_worker_dead", "orca_worker_stopped")
        stuck = ("orca_worker_failed", "orca_worker_cancelled", "orca_worker_abandoned", "orca_worker_release_failed")

        def run(reason):
            state_dir = self.root / f"state-{reason}"
            args = [
                "--task-file", str(task_file), "--repo", "example/synth-repo",
                "--allowed-file", "src/a.py", "--verify", "true", "--data-level", "normal",
                "--title", "fixture", "--config-dir", str(self.root / "cfg"),
                "--state-dir", str(state_dir), "--run-id", "r1",
                "--base-sha", base_sha, "--poll-interval", "0.01", "--timeout", "5",
                "--scope-check-off", "--no-rework",
            ]
            review_dispatches, review_collects = [], []

            def fake_sh(cmd, env, cwd=None, timeout=None):
                sub = cmd[3] if len(cmd) > 3 and cmd[1] == "--state-dir" else ""
                nid = cmd[4] if len(cmd) > 4 and cmd[1] == "--state-dir" else ""
                if sub in ("intake-handover", "plan", "accept"):
                    return subprocess.CompletedProcess(cmd, 0, '{"ok":true}', "")
                if sub == "open-pr":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"pr_url": "https://example.invalid/pr/1", "branch": "workro/r1-impl"}), "")
                if sub == "next":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"claimable": True, "node": env.get("WORKRO_NEXT_NODE"), "attempt": 1}), "")
                if sub == "route":
                    placement = "local" if nid == "r1-impl" else "agy_cloud"
                    lane = "writer" if nid == "r1-impl" else f"review-{len(review_dispatches) + 1}"
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"routed": True, "decision": {"placement": placement, "lane_id": lane}}), "")
                if sub == "dispatch" and nid == "r1-impl":
                    ledger.Ledger(str(state_dir)).append_many([
                        {"type": "submit", "node": "r1-impl", "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted", "placement": "local", "family": "openai", "sha": base_sha, "worktree_path": str(repo_dir), "sample_ref": "ctx_ok"},
                        {"type": "receipt", "node": "r1-impl", "attempt": 1, "fence": 1, "status": "completed", "state": "completed", "exit_code": 0, "commit": tip_sha, "family": "openai", "sha": base_sha, "sample_ref": "ctx_ok"},
                    ])
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "status": "completed", "dispatch_id": "ctx_writer"}), "")
                if sub == "dispatch" and nid == "r1-rev":
                    review_dispatches.append(nid)
                    did = f"ctx_rev_{len(review_dispatches)}"
                    ledger.Ledger(str(state_dir)).append({
                        "type": "submit", "node": nid, "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted",
                        "placement": "agy_cloud", "lane": f"review-{len(review_dispatches)}", "sample_ref": did, "node_type": "review", "family": "google",
                    })
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"dispatched": True, "status": "submitted", "dispatch_id": did}), "")
                if sub == "collect" and nid == "r1-rev":
                    review_collects.append(reason)
                    if len(review_collects) == 1:
                        ledger.Ledger(str(state_dir)).append({
                            "type": "receipt", "node": nid, "attempt": 1, "fence": 1, "status": "failed", "state": "failed",
                            "exit_code": 1, "reason": reason, "lane": "review-1", "sample_ref": "ctx_rev_1", "node_type": "review", "placement": "agy_cloud",
                        })
                        return subprocess.CompletedProcess(cmd, 1, json.dumps({"status": "failed", "reason": reason, "outcome": "failed"}), "")
                    self.record_review(state_dir, base_sha, tip_sha)
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "completed", "reason": "pushed", "verdict": "GO"}), "")
                return subprocess.CompletedProcess(cmd, 0, "{}", "")

            preflight = Mock(return_value=("orca", "git", str(repo_dir), "https://example.invalid/r.git", ["true"], None, None))
            err = io.StringIO()
            with patch.dict(self.driver, {"sh": fake_sh, "preflight": preflight, "collect_local": Mock()}), patch.object(self.driver["accept"], "publish_writer_for_review") as publish:
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    try:
                        self.run_driver(args)
                        code = 0
                    except SystemExit as exc:
                        code = exc.code
            self.assertEqual(publish.call_count, len(review_dispatches))
            return code, err.getvalue(), review_dispatches, review_collects

        for reason in dead:
            with self.subTest(reason=reason):
                code, err, dispatches, collects = run(reason)
                self.assertEqual(code, 0, err)
                self.assertEqual(len(dispatches), 2, err)
                self.assertEqual(collects, [reason, reason])
        for reason in stuck:
            with self.subTest(reason=reason):
                code, err, dispatches, collects = run(reason)
                self.assertEqual(code, 1, err)
                self.assertEqual(dispatches, ["r1-rev"], err)
                self.assertEqual(collects, [reason])
                self.assertIn(reason, err)

    def test_dispatch_events_require_binding_and_class(self):
        for kind, status in (("dispatch_failed", "pre_submit_failure"), ("dispatch_unknown", "submission_unknown")):
            event = dict(type=kind, status=status, node="node", lane="lane", attempt=1, fence=1, reason="fixture")
            self.assertEqual(ledger.validate_event(event), event)
            for field in ("node", "lane", "attempt", "fence", "reason", "status"):
                with self.assertRaises(ledger.LedgerError):
                    ledger.validate_event({key: value for key, value in event.items() if key != field})
            with self.assertRaises(ledger.LedgerError):
                ledger.validate_event(dict(event, status="wrong"))
