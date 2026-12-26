"""Unit tests for workro.orca_probe (shared Orca contract + mocked probe)."""

from __future__ import annotations

import json
import subprocess
import unittest
from typing import Any, List, Sequence

from workro import orca_probe


_SYNTH_BASE_SHA = "0123456789abcdef0123456789abcdef01234567"


class OrcaContractTests(unittest.TestCase):
    def test_build_worker_start_argv_matches_exact_contract(self) -> None:
        argv = orca_probe.build_worker_start_argv(
            "orca",
            repo_selector="id:proj_synth_1",
            agent="antigravity",
            model="synth-model-1",
            spec_file="/tmp/synth.spec.txt",
            base_sha=_SYNTH_BASE_SHA,
        )
        self.assertEqual(
            argv,
            [
                "orca",
                "orchestration",
                "worker-start",
                "--environment",
                "local",
                "--worktree",
                "new-top-level",
                "--base-branch",
                _SYNTH_BASE_SHA,
                "--repo",
                "id:proj_synth_1",
                "--agent",
                "antigravity",
                "--model",
                "synth-model-1",
                "--spec-file",
                "/tmp/synth.spec.txt",
            ],
        )
        parsed, err = orca_probe.validate_worker_start_argv(argv)
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(parsed["--base-branch"], _SYNTH_BASE_SHA)
        self.assertEqual(parsed["--repo"], "id:proj_synth_1")
        self.assertEqual(parsed["--agent"], "antigravity")

        argv_item = orca_probe.build_worker_start_argv(
            "orca",
            repo_selector="id:proj_synth_1",
            agent="codex",
            model="synth-model-2",
            spec_file="/tmp/synth.spec.txt",
            base_sha=_SYNTH_BASE_SHA,
            worktree_mode="new-child",
            item=42,
        )
        self.assertEqual(argv_item[-2:], ["--item", "42"])
        parsed2, err2 = orca_probe.validate_worker_start_argv(argv_item)
        self.assertIsNone(err2)
        assert parsed2 is not None
        self.assertEqual(parsed2["--base-branch"], _SYNTH_BASE_SHA)
        self.assertEqual(parsed2["--item"], "42")

    def test_build_worker_start_argv_rejects_uncontracted_inputs(self) -> None:
        # Bare path or path: selector rejected (must be id:<project_id>)
        for bad_repo in ("/tmp/repo", "path:/tmp/repo", "name:demo", "id:", "id:../bad"):
            with self.subTest(bad_repo=bad_repo):
                with self.assertRaises(ValueError):
                    orca_probe.build_worker_start_argv(
                        "orca",
                        repo_selector=bad_repo,
                        agent="codex",
                        model="synth-m1",
                        spec_file="/tmp/spec.txt",
                        base_sha=_SYNTH_BASE_SHA,
                    )
        # Internal workro agent name 'agy' is NOT a valid Orca --agent id
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                repo_selector="id:proj_1",
                agent="agy",
                model="synth-m1",
                spec_file="/tmp/spec.txt",
                base_sha=_SYNTH_BASE_SHA,
            )
        # Invented flag rejected by validate_worker_start_argv
        bad_argv = orca_probe.build_worker_start_argv(
            "orca",
            repo_selector="id:proj_1",
            agent="codex",
            model="synth-m1",
            spec_file="/tmp/spec.txt",
            base_sha=_SYNTH_BASE_SHA,
        ) + ["--effort", "high"]
        parsed, err = orca_probe.validate_worker_start_argv(bad_argv)
        self.assertIsNone(parsed)
        self.assertEqual(err, "unknown_flag")

    def test_receipt_line_roundtrip_and_strict_rejection(self) -> None:
        line = orca_probe.format_receipt_line(
            "ctx_synth_0042",
            task_id="task_synth_0042",
            run_id="run_synth_0001",
            state="ready",
            agent="antigravity",
            model="synth-model-1",
            terminal="term_synth_01",
            workspace="proj_synth_01::/tmp/orca-wt/synth-0042",
        )
        parsed = orca_probe.parse_receipt_line(f"starting...\n{line}\n")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["dispatchId"], "ctx_synth_0042")
        self.assertEqual(parsed["workspace"], "proj_synth_01::/tmp/orca-wt/synth-0042")
        self.assertEqual(orca_probe.parse_workspace_path(parsed["workspace"]), "/tmp/orca-wt/synth-0042")
        self.assertEqual(parsed["agent"], "antigravity")

        # Workspace parser accepts <repo-id>::<abs path> and rejects relative/traversal/empty values.
        self.assertEqual(orca_probe.parse_workspace_path("repo_1::/tmp/wt-a"), "/tmp/wt-a")
        self.assertEqual(orca_probe.parse_workspace_path("/tmp/wt-plain"), "/tmp/wt-plain")
        for bad_ws in (None, "", "wt-relative", "repo_1::rel/path", "::/tmp/wt", "repo_1::/tmp/../escape"):
            with self.subTest(bad_ws=bad_ws):
                self.assertIsNone(orca_probe.parse_workspace_path(bad_ws))

        # runtime_unavailable and runtime_access_denied are NOT pre-submit codes (treated as unknown).
        self.assertNotIn("runtime_unavailable", orca_probe.PRE_SUBMIT_ERROR_CODES)
        self.assertNotIn("runtime_access_denied", orca_probe.PRE_SUBMIT_ERROR_CODES)

        # JSON output without key=value dispatchId line is NOT accepted as submit proof.
        self.assertIsNone(orca_probe.parse_receipt_line('{"ok": true, "result": {"dispatchId": "ctx_json_only"}}'))
        self.assertIsNone(orca_probe.parse_receipt_line("state=failed reason=selector_not_found\n"))
        self.assertIsNone(orca_probe.parse_receipt_line("dispatchId= ctx_bad_space state=ready\n"))
        self.assertIsNone(orca_probe.parse_receipt_line(""))

    def test_receipt_line_prefers_first_complete_line(self) -> None:
        short = "dispatchId=ctx_synth_0042"
        other_short = "dispatchId=ctx_synth_0043 state=ready"
        full = orca_probe.format_receipt_line("ctx_synth_0042", terminal="term_synth_01")
        later_full = orca_probe.format_receipt_line("ctx_synth_0042", terminal="term_synth_02")
        complete = dict(part.split("=", 1) for part in full.split())
        self.assertEqual(set(complete), set(orca_probe.RECEIPT_KEYS))
        for name, lines, expected in (
            ("short before complete", (short, full), complete),
            ("complete before short", (full, short), complete),
            ("two complete", (short, full, later_full), complete),
            ("only short", (short,), {"dispatchId": "ctx_synth_0042"}),
            ("first of two short", (short, other_short), {"dispatchId": "ctx_synth_0042"}),
        ):
            with self.subTest(name):
                self.assertEqual(orca_probe.parse_receipt_line("\n".join(lines)), expected)
        for key in orca_probe.RECEIPT_KEYS[1:]:
            with self.subTest(missing=key):
                partial = " ".join(part for part in full.split() if not part.startswith(f"{key}="))
                self.assertEqual(orca_probe.parse_receipt_line(f"{partial}\n{later_full}")["terminal"], "term_synth_02")

    def test_worker_release_argv_contract(self) -> None:
        self.assertEqual(
            orca_probe.build_worker_release_argv("orca", "ctx_synth_0099"),
            ["orca", "orchestration", "worker-release", "--environment", "local", "--dispatch", "ctx_synth_0099"],
        )


class OrcaProbeTests(unittest.TestCase):
    def _mock_runner(
        self,
        *,
        help_out: str,
        repo_list_out: str,
        help_rc: int = 0,
        repo_rc: int = 0,
        help_exc: Any = None,
        repo_exc: Any = None,
    ):
        calls: List[List[str]] = []

        def runner(argv: Sequence[str], *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            calls.append(cmd)
            if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                if help_exc is not None:
                    raise help_exc
                return (help_rc, help_out, "")
            if cmd[:3] == ["orca", "repo", "list"]:
                if repo_exc is not None:
                    raise repo_exc
                return (repo_rc, repo_list_out, "")
            raise AssertionError(f"unexpected probe command: {cmd}")

        return runner, calls

    def test_probe_succeeds_against_shared_contract_fixtures(self) -> None:
        runner, calls = self._mock_runner(
            help_out=orca_probe.build_fake_worker_start_help(),
            repo_list_out=orca_probe.build_fake_repo_list_json([
                {"id": "proj_synth_1", "path": "/tmp/synth-repo", "displayName": "synth-repo"},
            ]),
        )
        res = orca_probe.probe_orca_contract(
            runner=runner,
            required_agents=("codex", "antigravity"),
            required_repo_selectors=("id:proj_synth_1",),
        )
        self.assertTrue(res.ok, res)
        self.assertIsNone(res.missing_item)
        self.assertEqual(res.registered_repo_ids, ("proj_synth_1",))
        self.assertEqual(calls[0], ["orca", "orchestration", "worker-start", "--help"])
        self.assertEqual(calls[1], ["orca", "repo", "list", "--environment", "local", "--json"])

    def test_probe_fails_closed_naming_missing_flag(self) -> None:
        missing_flags = [f for f in orca_probe.REQUIRED_WORKER_START_FLAGS if f != "--spec-file"]
        runner, calls = self._mock_runner(
            help_out=orca_probe.build_fake_worker_start_help(flags=missing_flags),
            repo_list_out=orca_probe.build_fake_repo_list_json([{"id": "proj_synth_1"}]),
        )
        res = orca_probe.probe_orca_contract(
            runner=runner,
            required_agents=("codex",),
            required_repo_selectors=("id:proj_synth_1",),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.missing_item, "flag:--spec-file")
        self.assertEqual(len(calls), 1)

    def test_probe_fails_closed_naming_missing_agent(self) -> None:
        subset_agents = [a for a in sorted(orca_probe.VALID_ORCA_AGENTS) if a != "antigravity"]
        runner, _ = self._mock_runner(
            help_out=orca_probe.build_fake_worker_start_help(agents=subset_agents),
            repo_list_out=orca_probe.build_fake_repo_list_json([{"id": "proj_synth_1"}]),
        )
        res = orca_probe.probe_orca_contract(
            runner=runner,
            required_agents=("antigravity",),
            required_repo_selectors=("id:proj_synth_1",),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.missing_item, "agent:antigravity")

    def test_probe_fails_closed_naming_missing_project_registration(self) -> None:
        runner, _ = self._mock_runner(
            help_out=orca_probe.build_fake_worker_start_help(),
            repo_list_out=orca_probe.build_fake_repo_list_json([{"id": "proj_other"}]),
        )
        res = orca_probe.probe_orca_contract(
            runner=runner,
            required_agents=("codex",),
            required_repo_selectors=("id:proj_synth_missing",),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.missing_item, "repo:id:proj_synth_missing")
        self.assertEqual(res.registered_repo_ids, ("proj_other",))

    def test_probe_fails_closed_on_command_failure_timeout_and_bad_json(self) -> None:
        r1, _ = self._mock_runner(
            help_out="",
            repo_list_out="",
            help_exc=subprocess.TimeoutExpired(cmd=["orca"], timeout=5),
        )
        res1 = orca_probe.probe_orca_contract(runner=r1)
        self.assertFalse(res1.ok)
        self.assertEqual(res1.missing_item, "command:worker-start --help")

        r2, _ = self._mock_runner(
            help_out=orca_probe.build_fake_worker_start_help(),
            repo_list_out=json.dumps({"ok": False, "error": "down"}),
        )
        res2 = orca_probe.probe_orca_contract(runner=r2, required_repo_selectors=("id:proj_1",))
        self.assertFalse(res2.ok)
        self.assertEqual(res2.missing_item, "command:repo list")


if __name__ == "__main__":
    unittest.main()
