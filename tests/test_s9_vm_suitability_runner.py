"""Tests for single-module unittest relaxation in check_vm_suitability and vm_free dispatch.

Synthetic fixtures and stubs only: no network calls, no real VMs, no credentials,
and all temporary directories resolved with os.path.realpath.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, List, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests._helpers_route import make_lane
from tests.test_s9_vm_writer_shared import VMWriterSharedTestBase
from workro import cli, dispatch, load_telemetry, rework_writer, vm_adapter, vm_writer_cmd
from workro.ledger import Ledger
from workro.vm_adapter import (
    VM_SUITABILITY_REFUSAL_REASONS,
    VMSuitabilityResult,
    check_vm_suitability,
)

_LEAK_SCAN = "python3 scripts/leak_scan.py"
_SYNTH_LOCAL_LOAD = {"loadavg": [0.25, 0.5, 0.75], "writer_processes": 0}


class VMSuitabilitySingleUnittestAllowedTests(unittest.TestCase):
    """Allowed single-module unittest forms, alone and paired with leak_scan."""

    _ALLOWED_BASE = (
        "python3 -m unittest tests.test_a",
        "python3 -B -m unittest tests.test_a",
        "PYTHONPATH=src python3 -m unittest tests.test_a",
        "PYTHONPATH=src python3 -B -m unittest tests.test_s9_x2",
    )
    ALLOWED_COMMANDS = _ALLOWED_BASE + tuple(
        cmd.replace("python3", "nice -n 15 python3", 1) for cmd in _ALLOWED_BASE
    ) + (
        "nice -n 0 python3 -m unittest tests.test_a",
        "PYTHONPATH=src nice -n 19 python3 -B -m unittest tests.test_z9",
    )

    def _assert_suitable(self, cmds: Sequence[str]) -> None:
        res = check_vm_suitability({"type": "implement", "verify_commands": list(cmds)})
        self.assertIsInstance(res, VMSuitabilityResult)
        self.assertTrue(res.suitable, f"expected suitable for {cmds!r}, got {res!r}")
        self.assertIsNone(res.reason)
        self.assertFalse(res.fallthrough)
        self.assertEqual(res.matched_signals, ())

    def test_allowed_single_unittest_with_leak_scan_second(self) -> None:
        for cmd in self.ALLOWED_COMMANDS:
            with self.subTest(cmd=cmd):
                self._assert_suitable([cmd, _LEAK_SCAN])

    def test_allowed_single_unittest_alone_and_after_leak_scan(self) -> None:
        for cmd in self.ALLOWED_COMMANDS:
            with self.subTest(order="alone", cmd=cmd):
                self._assert_suitable([cmd])
            with self.subTest(order="leak_scan_first", cmd=cmd):
                self._assert_suitable([_LEAK_SCAN, cmd])


class VMSuitabilitySingleUnittestRefusedTests(unittest.TestCase):
    """Disallowed forms remain vm_unsuitable_verify_env with fallthrough=True."""

    def _assert_verify_refused(
        self,
        cmds: Sequence[str],
        *,
        expected_signals: Sequence[str] = (),
    ) -> VMSuitabilityResult:
        res = check_vm_suitability({"type": "implement", "verify_commands": list(cmds)})
        self.assertIsInstance(res, VMSuitabilityResult)
        self.assertFalse(res.suitable, f"expected refusal for {cmds!r}")
        self.assertEqual(res.reason, "vm_unsuitable_verify_env")
        self.assertIn(res.reason, VM_SUITABILITY_REFUSAL_REASONS)
        self.assertTrue(res.fallthrough)
        self.assertTrue(res.matched_signals)
        for sig in expected_signals:
            self.assertIn(sig, res.matched_signals)
        return res

    def test_refused_single_command_forms(self) -> None:
        cases = (
            ("pytest_module", ["python3 -m pytest tests/test_a.py"], ("test_runner",)),
            ("pytest_direct", ["pytest tests/test_a.py"], ("test_runner",)),
            ("pytest_with_pythonpath", ["PYTHONPATH=src python3 -m pytest tests/test_a.py"], ("test_runner",)),
            ("unittest_no_arg", ["python3 -m unittest"], ("test_runner",)),
            ("unittest_discover", ["python3 -m unittest discover"], ("test_runner",)),
            ("unittest_discover_dir", ["python3 -m unittest discover -s tests"], ("test_runner",)),
            ("unittest_non_tests_module", ["python3 -m unittest workro.vm_adapter"], ("test_runner",)),
            ("unittest_two_targets", ["python3 -m unittest tests.test_a tests.test_b"], ("test_runner",)),
            ("unittest_class_target", ["python3 -m unittest tests.test_a.Case"], ("test_runner",)),
            ("unittest_method_target", ["python3 -m unittest tests.test_a.Case.test_x"], ("test_runner",)),
            ("unittest_k_flag", ["python3 -m unittest -k x tests.test_a"], ("test_runner",)),
            ("unittest_empty_suffix", ["python3 -m unittest tests.test_"], ("test_runner",)),
            ("unittest_docker_heavy_runtime", ["python3 -m unittest tests.docker"], ("test_runner", "heavy_runtime")),
            ("chain_and_true", ["python3 -m unittest tests.test_a && true"], ("shell_chain", "test_runner")),
            ("chain_semicolon_true", ["python3 -m unittest tests.test_a; true"], ("shell_chain", "test_runner")),
            ("tab_separator", ["python3\t-m unittest tests.test_a"], ("test_runner",)),
            ("tab_after_pythonpath", ["PYTHONPATH=src\tpython3 -m unittest tests.test_a"], ("test_runner",)),
            ("trailing_newline", ["python3 -m unittest tests.test_a\n"], ("test_runner",)),
            ("trailing_cr", ["python3 -m unittest tests.test_a\r"], ("test_runner",)),
            ("leading_space", [" python3 -m unittest tests.test_a"], ("test_runner",)),
            ("trailing_space", ["python3 -m unittest tests.test_a "], ("test_runner",)),
            ("double_space", ["python3  -m unittest tests.test_a"], ("test_runner",)),
            ("double_space_after_pythonpath", ["PYTHONPATH=src  python3 -m unittest tests.test_a"], ("test_runner",)),
            ("other_env_var", ["FOO=1 python3 -m unittest tests.test_a"], ("test_runner",)),
            ("other_pythonpath", ["PYTHONPATH=other python3 -m unittest tests.test_a"], ("test_runner",)),
            ("uppercase_python3", ["Python3 -m unittest tests.test_a"], ("test_runner",)),
            ("uppercase_unittest", ["python3 -m UNITTEST tests.test_a"], ("test_runner",)),
            ("mixedcase_unittest", ["python3 -m Unittest tests.test_a"], ("test_runner",)),
            ("lowercase_b_flag", ["python3 -b -m unittest tests.test_a"], ("test_runner",)),
            ("uppercase_tests_prefix", ["python3 -m unittest tests.TEST_a"], ("test_runner",)),
            ("backtick_in_target", ["python3 -m unittest tests.test_`id`"], ("shell_chain", "test_runner")),
            ("dollar_paren_in_target", ["python3 -m unittest tests.test_$(id)"], ("shell_chain", "test_runner")),
            ("tox", ["tox"], ("test_runner",)),
            ("npm_test", ["npm test"], ("test_runner",)),
            ("nice_without_n", ["nice python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_n_20", ["nice -n 20 python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_n_negative", ["nice -n -1 python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_long_flag", ["nice --adjustment=15 python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_before_pythonpath", ["nice -n 15 PYTHONPATH=src python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_double_space_before_python3", ["nice -n 15  python3 -m unittest tests.test_a"], ("test_runner",)),
            ("nice_two_unittest_targets", ["nice -n 15 python3 -m unittest tests.test_a tests.test_b"], ("test_runner",)),
            ("nice_chain", ["nice -n 15 python3 -m unittest tests.test_a && true"], ("shell_chain", "test_runner")),
            ("nice_trailing_newline", ["nice -n 15 python3 -m unittest tests.test_a\n"], ("test_runner",)),
        )
        for label, cmds, expected_signals in cases:
            with self.subTest(case=label, cmds=cmds):
                self._assert_verify_refused(cmds, expected_signals=expected_signals)

    def test_refused_two_valid_unittest_commands_in_one_verify_list(self) -> None:
        cases = (
            ("two_distinct", ["python3 -m unittest tests.test_a", "python3 -m unittest tests.test_b"]),
            (
                "two_identical",
                [
                    "PYTHONPATH=src python3 -B -m unittest tests.test_a",
                    "PYTHONPATH=src python3 -B -m unittest tests.test_a",
                ],
            ),
            (
                "two_with_leak_scan",
                [
                    "PYTHONPATH=src python3 -B -m unittest tests.test_a",
                    _LEAK_SCAN,
                    "python3 -m unittest tests.test_b",
                ],
            ),
        )
        for label, cmds in cases:
            with self.subTest(case=label):
                self._assert_verify_refused(cmds, expected_signals=("test_runner",))

    def test_refused_allowed_unittest_paired_with_other_heavy_command(self) -> None:
        allowed = "PYTHONPATH=src python3 -B -m unittest tests.test_a"
        cases = (
            ("second_pytest", [allowed, "pytest tests/test_b.py"], ("test_runner",)),
            ("second_heavy_runtime", [allowed, "docker ps"], ("heavy_runtime",)),
            ("second_shell_runner", [allowed, "bash scripts/check.sh"], ("shell_runner", "shell_script")),
            ("second_shell_chain", [allowed, f"{_LEAK_SCAN} && true"], ("shell_chain",)),
        )
        for label, cmds, expected_signals in cases:
            with self.subTest(case=label):
                self._assert_verify_refused(cmds, expected_signals=expected_signals)

    def test_non_test_runner_signals_still_checked_on_matching_command(self) -> None:
        cmd = "PYTHONPATH=src python3 -B -m unittest tests.test_a"
        augmented = vm_adapter._VERIFY_HEAVY_PATTERNS + (
            ("heavy_runtime", re.compile(r"tests\.test_a")),
        )
        with patch.object(vm_adapter, "_VERIFY_HEAVY_PATTERNS", augmented):
            self._assert_verify_refused([cmd, _LEAK_SCAN], expected_signals=("heavy_runtime",))


class VMSuitabilityUnchangedRefusalsTests(unittest.TestCase):
    """Data, local_only, task kind, and task_text refusals are unchanged."""

    ALLOWED_VERIFY = ["PYTHONPATH=src python3 -B -m unittest tests.test_s9_x2", _LEAK_SCAN]

    def test_data_level_local_only_still_refused(self) -> None:
        res = check_vm_suitability({
            "type": "implement",
            "data_level": "local_only",
            "verify_commands": list(self.ALLOWED_VERIFY),
        })
        self.assertFalse(res.suitable)
        self.assertEqual(res.reason, "vm_unsuitable_data_level")
        self.assertTrue(res.fallthrough)
        self.assertEqual(res.matched_signals, ("data_level:local_only",))

    def test_task_local_only_still_refused(self) -> None:
        res = check_vm_suitability({
            "type": "implement",
            "data_level": "normal",
            "data": {"task_local_only": True},
            "verify_commands": list(self.ALLOWED_VERIFY),
        })
        self.assertFalse(res.suitable)
        self.assertEqual(res.reason, "vm_unsuitable_data_level")
        self.assertTrue(res.fallthrough)
        self.assertEqual(res.matched_signals, ("task_local_only",))

    def test_unsuitable_task_kinds_still_refused(self) -> None:
        for kind in ("ci_overflow", "full_suite", "build_matrix", "long_test", "shell_heavy", "test_heavy"):
            with self.subTest(kind=kind):
                res = check_vm_suitability({
                    "type": "implement",
                    "kind": kind,
                    "verify_commands": list(self.ALLOWED_VERIFY),
                })
                self.assertFalse(res.suitable)
                self.assertEqual(res.reason, "vm_unsuitable_task_kind")
                self.assertTrue(res.fallthrough)
                self.assertEqual(res.matched_signals, (kind,))

    def test_task_text_heavy_refusal_unchanged(self) -> None:
        res = check_vm_suitability({
            "type": "implement",
            "task_text": "Run the full test suite",
            "verify_commands": list(self.ALLOWED_VERIFY),
        })
        self.assertFalse(res.suitable)
        self.assertEqual(res.reason, "vm_unsuitable_task_env")
        self.assertTrue(res.fallthrough)


class VMFreeUnpinnedRouteDispatchTests(VMWriterSharedTestBase):
    """Unpinned route choosing vm_free reaches remote_dispatch suitability check."""

    def setUp(self) -> None:
        self._env_tmp = tempfile.TemporaryDirectory(prefix="workro-vmsuit-")
        self._env_root = Path(os.path.realpath(self._env_tmp.name))
        self.home_dir = self._env_root / "home"
        self.tmp_dir = self._env_root / "tmp"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        env_patch = patch.dict(
            os.environ,
            {"HOME": str(self.home_dir), "TMPDIR": str(self.tmp_dir)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.addCleanup(self._env_tmp.cleanup)

        load_patch = patch.object(
            load_telemetry,
            "sample_local_load",
            side_effect=lambda: copy.deepcopy(_SYNTH_LOCAL_LOAD),
        )
        load_patch.start()
        self.addCleanup(load_patch.stop)

        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.state = os.path.realpath(self.state)
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.bare = Path(os.path.realpath(str(self.bare)))
        self.entry_dir = Path(os.path.realpath(str(self.entry_dir)))
        self.entry = Path(os.path.realpath(str(self.entry)))
        self.handover_file = self.root / "handover.json"
        self.spec_file = self.root / "spec.md"
        self.write_local_exec()
        self._configure_unpinned_vm_free_lanes()

        workro_env = patch.dict(
            os.environ,
            {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": self.state},
        )
        workro_env.start()
        self.addCleanup(workro_env.stop)
        self._run_idx = 0

    def _configure_unpinned_vm_free_lanes(self) -> None:
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                make_lane("codex-vm-free", agent="codex", placement="vm_free", priority=0),
                make_lane("local_orca_worker", agent="codex", placement="local", priority=3),
                make_lane("local_audit", agent="claude", placement="local", priority=1),
            ],
        }
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

    def _claim(self, acceptance: Sequence[str]) -> Tuple[str, Ledger]:
        self._run_idx += 1
        item_ref = f"impl-{self._run_idx}"
        state_dir = os.path.realpath(str(self.root / f"state-unpinned-{self._run_idx}"))
        self.state = state_dir
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        handover = {
            "item_ref": item_ref,
            "repo": self.REPO,
            "acceptance": list(acceptance),
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-20T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": state_dir}):
            self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
            self.assertEqual(self.invoke("plan", item_ref)[0], 0)
            next_code, _, _ = self.invoke("next")
            self.assertEqual(next_code, 0)
        return item_ref, Ledger(state_dir)

    def _route_left_out(self, item_ref: str, ledger: Ledger, *extra: str) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
        """Route a node whose verify commands do not fit; the VM lane leaves only its excluded row."""
        with patch.object(cli.workro_dispatch, "dispatch_node") as dispatch_node, \
                patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            code, rows, _ = self.invoke("route", item_ref, *extra)
        dispatch_node.assert_not_called()
        self.assertEqual(self.vm_calls(), [])
        for ev in ledger.read_events():
            self.assertNotIn("codex-vm-free", (ev.get("lane"), ev.get("lane_id")), ev)
            self.assertNotEqual(ev.get("placement"), "vm_free", ev)
        answer = rows[0].get("decision", rows[0])
        reasons = {row["cand"].split("/")[0]: row["reason"] for row in answer["excluded"]}
        self.assertEqual(reasons["codex-vm-free"], "vm_unsuitable_verify_env", answer)
        return code, answer, reasons

    def _route_unpinned_and_dispatch(
        self,
        acceptance: Sequence[str],
    ) -> Tuple[int, List[Dict[str, Any]], Ledger]:
        item_ref, ledger = self._claim(acceptance)
        state_dir = self.state
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": state_dir}):
            # Route with NO placement constraint (--placement omitted): router picks vm_free.
            route_code, route_rows, route_err = self.route_node(item_ref)
            self.assertEqual(route_code, 0, f"route failed: {route_rows!r} {route_err!r}")
            decision = route_rows[0]["decision"]
            self.assertEqual(decision["placement"], "vm_free")
            self.assertEqual(decision["lane_id"], "codex-vm-free")

            route_events = [
                ev for ev in ledger.read_events()
                if ev.get("type") == "route" and ev.get("node") == item_ref
            ]
            self.assertEqual(len(route_events), 1)
            self.assertEqual(route_events[0]["placement"], "vm_free")
            self.assertNotIn("placement_constraint", route_events[0])

            # Dispatch with NO placement constraint: enters remote_dispatch._execute_vm_free_writer.
            code, rows, _ = self.invoke("dispatch", item_ref, "--spec-file", str(self.spec_file))
        return code, rows, ledger

    def test_unpinned_vm_free_dispatch_allows_single_unittest_plus_leak_scan(self) -> None:
        allowed_cases = (
            ("plain_unittest", ["python3 -m unittest tests.test_a", _LEAK_SCAN]),
            ("b_unittest", ["python3 -B -m unittest tests.test_a", _LEAK_SCAN]),
            ("pythonpath_unittest", ["PYTHONPATH=src python3 -m unittest tests.test_a", _LEAK_SCAN]),
            ("pythonpath_b_unittest", ["PYTHONPATH=src python3 -B -m unittest tests.test_s9_x2", _LEAK_SCAN]),
            (
                "nice_pythonpath_b_unittest",
                ["PYTHONPATH=src nice -n 15 python3 -B -m unittest tests.test_s9_x2", _LEAK_SCAN],
            ),
        )
        for label, acceptance in allowed_cases:
            with self.subTest(case=label):
                code, rows, _ = self._route_unpinned_and_dispatch(acceptance)
                self.assertEqual(code, 0, rows)
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertNotEqual(row.get("reason"), "vm_unsuitable_verify_env")
                self.assertEqual(row.get("status"), "completed", row)
                self.assertTrue(row.get("submitted"), row)
                self.assertEqual(self.verbs(), ["acquire", "run", "release"])
                run_argv = next(c["argv"] for c in self.vm_calls() if c["argv"][0] == "run")
                self.assertEqual(
                    run_argv[run_argv.index("--suite-cmd") + 1],
                    vm_writer_cmd.build_vm_writer_suite_cmd(acceptance),
                )

    REFUSED_CASES = (
        ("pytest", ["PYTHONPATH=src python3 -m pytest tests/test_a.py", _LEAK_SCAN]),
        ("two_valid_unittests", ["python3 -m unittest tests.test_a", "python3 -m unittest tests.test_b"]),
        ("chained_unittest", ["python3 -m unittest tests.test_a && true", _LEAK_SCAN]),
    )

    def test_unpinned_vm_free_dispatch_refuses_disallowed_verify_forms(self) -> None:
        for label, acceptance in self.REFUSED_CASES:
            with self.subTest(case=label):
                code, answer, _ = self._route_left_out(*self._claim(acceptance))
                self.assertEqual((code, answer["lane_id"]), (0, "local_orca_worker"))

    def test_direct_vm_writer_dispatch_still_refuses_disallowed_verify_forms(self) -> None:
        for label, acceptance in self.REFUSED_CASES:
            with self.subTest(case=label):
                ledger = self.new_ledger()
                res = self.run_lane("vm_free", self.record("vm_free"), ledger, handover=self.handover(acceptance=acceptance))
                self.assert_clean_reject(ledger, res, "vm_unsuitable_verify_env")

    def test_rework_round_leaves_the_vm_lane_out_again(self) -> None:
        item_ref, ledger = self._claim(self.REFUSED_CASES[0][1])
        self.seed_rework(ledger, item_ref, self.base_sha)
        self.assertEqual(self.invoke("next")[0], 0)
        self.assertIsNotNone(dispatch.last_rework(ledger.read_events(), item_ref))
        code, answer, _ = self._route_left_out(item_ref, ledger)
        self.assertEqual((code, answer["lane_id"]), (0, "local_orca_worker"))

    def test_full_local_lane_keeps_the_route_waiting(self) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["max_inflight_dispatches_by_lane"] = {"value": {"local_orca_worker": 1}}
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        item_ref, ledger = self._claim(self.REFUSED_CASES[0][1])
        ledger.append({"type": "submit", "status": "submitted", "node": "other-1", "node_type": "implement", "attempt": 1,
                       "fence": 1, "placement": "local", "lane": "local_orca_worker", "timestamp": 1.0})
        code, answer, reasons = self._route_left_out(item_ref, ledger)
        self.assertNotEqual(code, 0)
        self.assertEqual((answer["reason"], reasons["local_orca_worker"]), ("no_legal_candidate", "lane_inflight_cap"))
        self.assertTrue(rework_writer.capacity_exclusion_can_clear(answer["excluded"], self.config_dir))

    def test_pin_to_the_vm_lane_is_refused_at_the_route(self) -> None:
        code, answer, _ = self._route_left_out(*self._claim(self.REFUSED_CASES[0][1]), "--placement", "vm_free")
        self.assertNotEqual(code, 0)
        self.assertEqual(answer["reason"], "no_legal_candidate")
        self.assertFalse(rework_writer.capacity_exclusion_can_clear(answer["excluded"], self.config_dir))

    def test_vm_writer_failure_after_start_stays_a_failed_attempt(self) -> None:
        self.scenario(run={"rc": 0, "out": {"status": "exited", "exit_code": 3, "stdout": ""}})
        _, rows, ledger = self._route_unpinned_and_dispatch(["python3 -m unittest tests.test_a", _LEAK_SCAN])
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("failed", "vm_writer_failed"), rows)
        self.assertEqual(dispatch.failed_lanes(ledger.read_events(), "impl-1", 1), {"codex-vm-free"})


if __name__ == "__main__":
    unittest.main()
