"""Unit tests for workro.orca_remote (config validation, argv builders, JSON parsing, state mapping, reconcile)."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests import config_test_dir
from tests.synthetic_shapes import mail_address
from workro import orca_remote

_SYNTH_SECRET = "sk" + "-synthsecret1234567890"


def _valid_orca_dict(**overrides):
    doc = {
        "command": "orca",
        "environment": "remote-a-env",
        "repo_selectors": {"org-x/repo-y": "id:proj-remote-1"},
        "agents": ["codex", "grok"],
        "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
        "poll_interval_s": 5,
        "timeouts": {
            "submit_s": 60,
            "poll_s": 15,
            "collect_s": 1800,
            "release_s": 15,
        },
    }
    doc.update(overrides)
    return doc


class OrcaRemoteConfigTests(unittest.TestCase):
    def test_parse_valid_config_and_example_fixture(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err)
        assert cfg is not None
        self.assertEqual(cfg.command, "orca")
        self.assertEqual(cfg.environment, "remote-a-env")
        self.assertEqual(cfg.agents, frozenset({"codex", "grok"}))
        self.assertEqual(cfg.resolve_repo_selector("org-x/repo-y"), "id:proj-remote-1")
        self.assertIsNone(cfg.resolve_repo_selector("org-x/other"))
        self.assertEqual(cfg.poll_interval_s, 5.0)
        self.assertEqual(cfg.timeouts.collect_s, 1800.0)

        example_path = Path(__file__).resolve().parent / "fixtures" / "exec_local" / "local-exec.example.json"
        example_doc = json.loads(example_path.read_text(encoding="utf-8"))
        ex_cfg, ex_err = orca_remote.parse_orca_remote_config(example_doc.get("orca"))
        self.assertIsNone(ex_err)
        assert ex_cfg is not None
        self.assertEqual(ex_cfg.agents, frozenset({"codex", "grok"}))
        self.assertEqual(ex_cfg.resolve_repo_selector("owner/demo-repo"), "id:proj-remote-demo")

    def test_load_from_config_dir(self) -> None:
        with config_test_dir() as td:
            cfg_dir = Path(td)
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg)
            self.assertEqual(err, "missing_exec_config")

            (cfg_dir / "local-exec.json").write_text(json.dumps({"repos": {}}), encoding="utf-8")
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg)
            self.assertEqual(err, "missing_orca_config")

            (cfg_dir / "local-exec.json").write_text(json.dumps({"orca": _valid_orca_dict()}), encoding="utf-8")
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(err)
            self.assertIsNotNone(cfg)

    def test_rejects_invalid_fields_and_unknown_keys(self) -> None:
        bad_cases = [
            ({"unexpected": 1}, "invalid_orca_config"),
            ({"command": ""}, "missing_orca_command"),
            ({"command": "bash"}, "invalid_orca_command"),
            ({"command": "python3"}, "invalid_orca_command"),
            ({"command": "./orca"}, "invalid_orca_command"),
            ({"command": "orca --evil"}, "invalid_orca_command"),
            ({"command": _SYNTH_SECRET}, "invalid_orca_command"),
            ({"environment": ""}, "missing_orca_environment"),
            ({"environment": "local"}, "invalid_orca_environment"),
            ({"environment": "-bad"}, "invalid_orca_environment"),
            ({"environment": "bad env"}, "invalid_orca_environment"),
            ({"repo_selectors": None, "repo_selector": None}, "missing_orca_repo_selector"),
            ({"repo_selectors": {}, "repo_selector": "bad-prefix"}, "invalid_orca_repo_selector"),
            ({"repo_selectors": {"../escape": "id:proj-1"}}, "invalid_orca_repo_selector"),
            ({"agents": []}, "invalid_orca_agents"),
            ({"agents": ["claude"]}, "invalid_orca_agents"),
            ({"agents": ["cursor"]}, "invalid_orca_agents"),
            ({"agents": ["agy"]}, "invalid_orca_agents"),
            ({"agents": ["codex", "codex"]}, "invalid_orca_agents"),
            ({"worker_identity": None}, "missing_orca_worker_identity"),
            ({"worker_identity": {"name": "Workro"}}, "invalid_orca_worker_identity"),
            ({"worker_identity": {"name": "Workro", "email": "not-an-email"}}, "invalid_orca_worker_identity"),
            ({"worker_identity": {"name": "Workro <x>", "email": "workro@localhost"}}, "invalid_orca_worker_identity"),
            ({"worker_identity": {"name": "Workro", "email": "workro@localhost", "extra": 1}}, "invalid_orca_worker_identity"),
            ({"poll_interval_s": 0}, "invalid_orca_poll_interval"),
            ({"poll_interval_s": True}, "invalid_orca_poll_interval"),
            ({"poll_interval_s": -1}, "invalid_orca_poll_interval"),
            ({"timeouts": {"unknown_s": 10}}, "invalid_orca_timeouts"),
            ({"timeouts": {"submit_s": True}}, "invalid_orca_timeouts"),
            ({"timeouts": {"collect_s": 0}}, "invalid_orca_timeouts"),
            ({"base": "--evil"}, "invalid_orca_base"),
        ]
        for overrides, expected_err in bad_cases:
            with self.subTest(overrides=overrides):
                raw = _valid_orca_dict(**overrides)
                for k, v in list(raw.items()):
                    if v is None and k in ("repo_selectors", "repo_selector", "worker_identity"):
                        raw.pop(k)
                cfg, err = orca_remote.parse_orca_remote_config(raw)
                self.assertIsNone(cfg)
                self.assertEqual(err, expected_err)

    def test_check_exec_rejects_missing_binary(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config(
            _valid_orca_dict(command="/nonexistent/orca-bin-missing"),
            check_exec=True,
        )
        self.assertIsNone(cfg)
        self.assertEqual(err, "orca_command_not_executable")


class OrcaRemoteIdAndArgvTests(unittest.TestCase):
    def test_dispatch_id_validation_strict(self) -> None:
        for good in ("ctx_16dbfae01e68", "ctx_abc123", "ctx_0"):
            self.assertTrue(orca_remote.is_valid_dispatch_id(good), good)
        for bad in ("", "ctx_", "ctx_ABC", "ctx_a-b", "ctx_a_b", "run_abc123", "../ctx_1", "ctx_1 ", None, 123):
            self.assertFalse(orca_remote.is_valid_dispatch_id(bad), repr(bad))

    def test_argv_builders_exact_contract(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err)
        assert cfg is not None

        argv = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="codex",
            task_title="workro:task-1:node-1:a1",
            spec_file="/tmp/spec.md",
            model="gpt-5.4",
        )
        self.assertEqual(
            argv,
            [
                "orca", "orchestration", "worker-start",
                "--on", "remote-a-env",
                "--worktree", "new-child",
                "--repo", "id:proj-remote-1",
                "--agent", "codex",
                "--model", "gpt-5.4",
                "--task-title", "workro:task-1:node-1:a1",
                "--spec-file", "/tmp/spec.md",
                "--json",
            ],
        )

        argv_no_model = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="grok",
            task_title="workro:task-1:node-1:a1",
            spec_file="/tmp/spec.md",
        )
        self.assertNotIn("--model", argv_no_model)
        self.assertEqual(argv_no_model[argv_no_model.index("--agent") + 1], "grok")

        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                cfg,
                repo_key="org-x/repo-y",
                agent="claude",
                task_title="workro:task-1:node-1:a1",
                spec_file="/tmp/spec.md",
            )
        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                cfg,
                repo_key="org-x/repo-y",
                agent="codex",
                task_title=_SYNTH_SECRET,
                spec_file="/tmp/spec.md",
            )
        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                cfg,
                repo_key="org-x/repo-y",
                agent="codex",
                task_title="workro:task-1:node-1:a1",
                spec_file="relative/spec.md",
            )

        self.assertEqual(
            orca_remote.build_worker_show_argv(cfg, "ctx_abc123"),
            ["orca", "orchestration", "worker-show", "--dispatch", "ctx_abc123", "--json"],
        )
        self.assertEqual(
            orca_remote.build_worker_list_argv(cfg),
            ["orca", "orchestration", "worker-list", "--on", "remote-a-env", "--limit", "100", "--json"],
        )
        self.assertEqual(
            orca_remote.build_worker_release_argv(cfg, "ctx_abc123"),
            ["orca", "orchestration", "worker-release", "--dispatch", "ctx_abc123"],
        )
        with self.assertRaises(ValueError):
            orca_remote.build_worker_show_argv(cfg, "bad_id")
        with self.assertRaises(ValueError):
            orca_remote.build_worker_release_argv(cfg, "ctx_BAD")

    def test_compose_worker_spec_includes_identity_branch_and_sha_instruction(self) -> None:
        identity = orca_remote.WorkerIdentity(name="Workro Bot", email=mail_address("workro-bot", "example.invalid"))
        spec = orca_remote.compose_worker_spec(
            "Base prompt body",
            branch="workro/task-1",
            base_ref="1234567890abcdef1234567890abcdef12345678",
            identity=identity,
        )
        self.assertIn("Workro Bot", spec)
        self.assertIn(identity.email, spec)
        self.assertIn("workro/task-1", spec)
        self.assertIn("origin", spec)
        self.assertIn("pushed_sha", spec)


class OrcaRemoteParsingAndReconcileTests(unittest.TestCase):
    def test_submit_response_and_classification(self) -> None:
        did, err = orca_remote.parse_submit_response(json.dumps({"ok": True, "result": {"dispatchId": "ctx_abc123"}}))
        self.assertEqual((did, err), ("ctx_abc123", None))

        did2, err2 = orca_remote.parse_submit_response(json.dumps({"ok": False, "error": "repo_not_found", "result": {"dispatchId": "ctx_abc123"}}))
        self.assertIsNone(did2)
        self.assertEqual(err2, "orca_submit_error:repo_not_found")

        did3, err3 = orca_remote.parse_submit_response(json.dumps({"ok": True, "result": {"dispatchId": "bad-id"}}))
        self.assertEqual((did3, err3), (None, "invalid_dispatch_id"))

        self.assertEqual(
            orca_remote.classify_submit_outcome(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_abc123"}}), "", None).outcome,
            "submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, json.dumps({"ok": False, "error": "repo_not_found"}), "", None).outcome,
            "rejected",
        )
        # Finding 1 regressions: signal kill, empty/non-JSON nonzero, unlisted error, effectsApplied=True -> unknown_submitted
        self.assertEqual(
            orca_remote.classify_submit_outcome(-9, "", "", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(-15, "", "terminated", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, "", "", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, "not json", "crash", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, json.dumps({"ok": False, "error": "server_crashed"}), "", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(
                1,
                json.dumps({"ok": False, "error": {"code": "repo_not_found", "data": {"effectsApplied": True}}}),
                "",
                None,
            ).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(None, "", "", "timeout").outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(0, "not-json", "", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, json.dumps({"ok": False, "error": "request_timeout"}), "", None).outcome,
            "unknown_submitted",
        )
        self.assertEqual(
            orca_remote.classify_submit_outcome(1, "", "created dispatchId=ctx_abc123 before crash", None).outcome,
            "unknown_submitted",
        )

    def test_worker_show_state_mapping_exhaustive(self) -> None:
        cases = [
            ({"ok": True, "result": {"state": "succeeded", "waitingOnHuman": False, "lastReport": "done"}}, "done"),
            ({"ok": True, "result": {"state": "failed", "waitingOnHuman": False}}, "failed"),
            ({"ok": True, "result": {"state": "cancelled"}}, "failed"),
            ({"ok": True, "result": {"state": "abandoned"}}, "failed"),
            ({"ok": True, "result": {"state": "running", "waitingOnHuman": False}}, "running"),
            ({"ok": True, "result": {"state": "queued"}}, "running"),
            ({"ok": True, "result": {"state": "working"}}, "running"),
            ({"ok": True, "result": {"state": "running", "waitingOnHuman": True}}, "needs_human"),
            ({"ok": True, "result": {"state": "succeeded", "waitingOnHuman": True}}, "needs_human"),
            ({"ok": False, "error": "not_found"}, "unknown"),
            ({"ok": True, "result": {}}, "unknown"),
            ({"ok": True, "result": {"state": ""}}, "unknown"),
            ({"ok": True, "result": {"state": 123}}, "unknown"),
            ({"ok": True, "result": {"state": "succeeded", "waitingOnHuman": "yes"}}, "unknown"),
            ({"ok": True, "result": {"state": "succeeded", "dispatchId": "INVALID"}}, "unknown"),
        ]
        for payload, expected_status in cases:
            with self.subTest(payload=payload):
                res = orca_remote.parse_worker_show_response(json.dumps(payload))
                self.assertEqual(res.status, expected_status)
        self.assertEqual(orca_remote.parse_worker_show_response("{not valid json").status, "unknown")
        self.assertEqual(orca_remote.parse_worker_show_response("").status, "unknown")
        # Finding 6 regression: expected_dispatch_id requires matching dispatchId in response
        mismatch = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_other999", "state": "succeeded"}}),
            expected_dispatch_id="ctx_mine001",
        )
        self.assertEqual((mismatch.status, mismatch.reason), ("unknown", "dispatch_id_mismatch"))
        missing_did = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {"state": "succeeded"}}),
            expected_dispatch_id="ctx_mine001",
        )
        self.assertEqual((missing_did.status, missing_did.reason), ("unknown", "dispatch_id_mismatch"))
        exact = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_mine001", "state": "succeeded"}}),
            expected_dispatch_id="ctx_mine001",
        )
        self.assertEqual((exact.status, exact.dispatch_id), ("done", "ctx_mine001"))

    def test_reconcile_paginated_full_schema_via_task_list(self) -> None:
        """Finding 4 regression: worker-list omits taskTitle in real Orca; follow pagination & resolve via task-list."""
        cfg, err = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err)
        assert cfg is not None

        seen = []

        def fake_run(argv, timeout):
            seen.append(list(argv))
            if "worker-list" in argv:
                self.assertIn("--full", argv)
                if "--cursor" not in argv:
                    return (
                        0,
                        json.dumps({
                            "ok": True,
                            "result": {
                                "workers": [
                                    {"dispatchId": "ctx_page1row", "taskId": "task_111", "runId": "run_aaa111"},
                                ],
                                "page": {"limit": 100, "total": 2, "hasMore": True, "nextCursor": "cur_page_2"},
                            },
                        }),
                        "",
                        None,
                    )
                self.assertEqual(argv[argv.index("--cursor") + 1], "cur_page_2")
                return (
                    0,
                    json.dumps({
                        "ok": True,
                        "result": {
                            "workers": [
                                {"dispatchId": "ctx_page2hit", "taskId": "task_222", "runId": "run_bbb222"},
                            ],
                            "page": {"limit": 100, "total": 2, "hasMore": False, "nextCursor": None},
                        },
                    }),
                    "",
                    None,
                )
            if "task-list" in argv:
                rid = argv[argv.index("--run") + 1]
                if rid == "run_aaa111":
                    return 0, json.dumps({"ok": True, "result": {"runId": rid, "tasks": [{"id": "task_111", "status": "done", "title": "other"}]}}), "", None
                if rid == "run_bbb222":
                    return 0, json.dumps({"ok": True, "result": {"runId": rid, "tasks": [{"id": "task_222", "status": "in_progress", "title": "workro:t2:n2:a1"}]}}), "", None
            if "worker-show" in argv:
                return (
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_page2hit", "state": "running", "waitingOnHuman": False}}),
                    "",
                    None,
                )
            raise AssertionError(f"unexpected command: {argv}")

        rec = orca_remote.reconcile_by_task_title(cfg, task_title="workro:t2:n2:a1", run_cmd=fake_run)
        self.assertTrue(rec.found)
        self.assertEqual(rec.dispatch_id, "ctx_page2hit")
        assert rec.poll is not None
        self.assertEqual(rec.poll.status, "running")
        self.assertEqual([a[2] for a in seen], ["worker-list", "worker-list", "task-list", "task-list", "worker-show"])

        # Cursor cycle protection fails closed
        cycle_out = json.dumps({
            "ok": True,
            "result": {"workers": [], "nextCursor": "cur_loop"},
        })
        rec_cyc = orca_remote.reconcile_by_task_title(
            cfg,
            task_title="workro:t2:n2:a1",
            run_cmd=lambda argv, t: (0, cycle_out, "", None),
        )
        self.assertFalse(rec_cyc.found)
        self.assertEqual(rec_cyc.reason, "reconcile_cursor_cycle")

    def test_reconcile_by_task_title_uses_list_and_show_only(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err)
        assert cfg is not None

        seen = []

        def fake_run(argv, timeout):
            seen.append(list(argv))
            if "worker-list" in argv:
                return (
                    0,
                    json.dumps({
                        "ok": True,
                        "result": {
                            "workers": [
                                {"dispatchId": "ctx_other999", "taskTitle": "workro:other:n:a1"},
                                {"dispatchId": "ctx_found123", "taskTitle": "workro:t1:n1:a1"},
                            ]
                        },
                    }),
                    "",
                    None,
                )
            if "worker-show" in argv:
                return (
                    0,
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_found123", "state": "succeeded", "waitingOnHuman": False}}),
                    "",
                    None,
                )
            raise AssertionError(f"unexpected command: {argv}")

        rec = orca_remote.reconcile_by_task_title(cfg, task_title="workro:t1:n1:a1", run_cmd=fake_run)
        self.assertTrue(rec.found)
        self.assertEqual(rec.dispatch_id, "ctx_found123")
        assert rec.poll is not None
        self.assertEqual(rec.poll.status, "done")
        self.assertEqual([a[2] for a in seen], ["worker-list", "worker-show"])
        self.assertFalse(any("worker-start" in a for a in seen))

    def test_reconcile_ambiguous_or_invalid_id_fails_closed(self) -> None:
        cfg, _ = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        assert cfg is not None

        ambiguous_out = json.dumps({
            "ok": True,
            "result": {
                "workers": [
                    {"dispatchId": "ctx_dup1", "taskTitle": "workro:t1:n1:a1"},
                    {"dispatchId": "ctx_dup2", "taskTitle": "workro:t1:n1:a1"},
                ]
            },
        })
        rec = orca_remote.reconcile_by_task_title(
            cfg,
            task_title="workro:t1:n1:a1",
            run_cmd=lambda argv, timeout: (0, ambiguous_out, "", None),
        )
        self.assertFalse(rec.found)
        self.assertEqual(rec.reason, "reconcile_ambiguous")

        bad_id_out = json.dumps({
            "ok": True,
            "result": {"workers": [{"dispatchId": "BAD_ID", "taskTitle": "workro:t1:n1:a1"}]},
        })
        rec_bad = orca_remote.reconcile_by_task_title(
            cfg,
            task_title="workro:t1:n1:a1",
            run_cmd=lambda argv, timeout: (0, bad_id_out, "", None),
        )
        self.assertFalse(rec_bad.found)
        self.assertEqual(rec_bad.reason, "reconcile_invalid_dispatch_id")


if __name__ == "__main__":
    unittest.main()
