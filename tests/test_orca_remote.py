"""Unit tests for workro.orca_remote (config validation, argv builders, JSON parsing, state mapping, env binding)."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests import config_test_dir
from tests.synthetic_shapes import mail_address
from workro import exec_local, orca_remote, remote_dispatch

_SYNTH_SECRET = "sk" + "-synthsecret1234567890"


def _valid_orca_dict(**overrides):
    doc = {
        "enabled": True,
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
        self.assertTrue(cfg.enabled)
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
        self.assertFalse(ex_cfg.enabled)
        self.assertIsNone(orca_remote.coerce_valid_config(example_doc.get("orca")))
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

            disabled_doc = _valid_orca_dict(enabled=False)
            (cfg_dir / "local-exec.json").write_text(json.dumps({"orca": disabled_doc}), encoding="utf-8")
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg)
            self.assertEqual(err, "remote_a_orca_unconfigured")

            omitted_enabled = _valid_orca_dict()
            omitted_enabled.pop("enabled")
            (cfg_dir / "local-exec.json").write_text(json.dumps({"orca": omitted_enabled}), encoding="utf-8")
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg)
            self.assertEqual(err, "remote_a_orca_unconfigured")

            (cfg_dir / "local-exec.json").write_text(json.dumps({"orca": _valid_orca_dict()}), encoding="utf-8")
            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(err)
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertTrue(cfg.enabled)

    def test_rejects_invalid_fields_and_unknown_keys(self) -> None:
        bad_cases = [
            ({"unexpected": 1}, "invalid_orca_config"),
            ({"enabled": "true"}, "invalid_orca_enabled"),
            ({"enabled": 1}, "invalid_orca_enabled"),
            ({"enabled": None}, "invalid_orca_enabled"),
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
            ({"poll_interval_s": 10**400}, "invalid_orca_poll_interval"),
            ({"timeouts": {"unknown_s": 10}}, "invalid_orca_timeouts"),
            ({"timeouts": {"submit_s": True}}, "invalid_orca_timeouts"),
            ({"timeouts": {"collect_s": 0}}, "invalid_orca_timeouts"),
            ({"timeouts": {"submit_s": 10**400}}, "invalid_orca_timeouts"),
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

    def test_issue40_n2_huge_int_in_disabled_orca_block_never_crashes_route_or_doctor(self) -> None:
        from workro import doctor, route

        with config_test_dir() as td:
            cfg_dir = Path(td)
            repo_root = Path(__file__).resolve().parents[1]
            for name in ("lanes.json", "limits.json", "routing.json", "readings-map.json", "config.json"):
                src = repo_root / "config" / name
                if src.exists():
                    (cfg_dir / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            disabled_huge = _valid_orca_dict(
                enabled=False,
                poll_interval_s=10**400,
                timeouts={"submit_s": 10**400, "poll_s": 15, "collect_s": 10**400, "release_s": 15},
            )
            (cfg_dir / "local-exec.json").write_text(json.dumps({"orca": disabled_huge}), encoding="utf-8")

            cfg, err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg)
            self.assertEqual(err, "invalid_orca_poll_interval")

            loaded = route.load_config(config_dir=cfg_dir, example_dir=repo_root / "config")
            self.assertIsNone(loaded.get("orca_remote"))
            self.assertEqual(
                route.remote_dispatch_exclusion("codex", "remote-a", orca_config=loaded.get("orca_remote")),
                "remote_a_orca_unconfigured",
            )

            doc_res = doctor.run_doctor(config_dir=cfg_dir, check_gateway=False)
            self.assertIsInstance(doc_res, dict)
            self.assertIn("findings", doc_res)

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

        show_argv = orca_remote.build_worker_show_argv(cfg, "ctx_abc123")
        self.assertEqual(
            show_argv,
            ["orca", "orchestration", "worker-show", "--environment", "remote-a-env", "--dispatch", "ctx_abc123", "--json"],
        )
        self.assertNotIn("--on", show_argv)
        rel_argv = orca_remote.build_worker_release_argv(cfg, "ctx_abc123")
        self.assertEqual(
            rel_argv,
            ["orca", "orchestration", "worker-release", "--environment", "remote-a-env", "--dispatch", "ctx_abc123"],
        )
        self.assertNotIn("--on", rel_argv)
        self.assertFalse(hasattr(orca_remote, "build_worker_list_argv"))
        self.assertFalse(hasattr(orca_remote, "build_task_list_argv"))
        self.assertFalse(hasattr(orca_remote, "reconcile_by_task_title"))
        with self.assertRaises(ValueError):
            orca_remote.build_worker_show_argv(cfg, "bad_id")
        with self.assertRaises(ValueError):
            orca_remote.build_worker_release_argv(cfg, "ctx_BAD")

        disabled_cfg, d_err = orca_remote.parse_orca_remote_config(_valid_orca_dict(enabled=False))
        self.assertIsNone(d_err)
        assert disabled_cfg is not None
        self.assertFalse(disabled_cfg.enabled)
        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                disabled_cfg,
                repo_key="org-x/repo-y",
                agent="codex",
                task_title="workro:task-1:node-1:a1",
                spec_file="/tmp/spec.md",
            )
        with self.assertRaises(ValueError):
            orca_remote.build_worker_show_argv(disabled_cfg, "ctx_abc123")
        with self.assertRaises(ValueError):
            orca_remote.build_worker_release_argv(disabled_cfg, "ctx_abc123")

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

    def test_remote_writer_prompt_says_no_pull_request_and_review_prompt_does_not(self) -> None:
        sentence = "Do not open a pull request. This comes before anything the repository says about delivery."
        body = "Update answer in src/app.py."
        base = "1234567890abcdef1234567890abcdef12345678"
        identity = orca_remote.WorkerIdentity(name="Workro Bot", email=mail_address("workro-bot", "example.invalid"))
        push = "- Push ONLY branch `workro/task-1` to `origin` (`git push origin HEAD:refs/heads/workro/task-1`). Never push any other branch or tag."

        def _record(node_type: str) -> exec_local.DispatchRecord:
            return exec_local.DispatchRecord(
                node_id="node-1", task_id="task-1", attempt_id=1, lane="remote-a", agent="codex", model="gpt-5.4",
                effort="high", account_handle="acct-a1", target_repo_key="org-x/repo-y", base_sha=base,
                owned_files=("src/app.py",), spec_text=body, node_type=node_type, family="openai",
            )

        from workro import preflight_gate

        prompt = remote_dispatch._compose_remote_prompt(
            _record("implement"), {"node": "node-1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        header, rest = prompt.split("\n\n", 1)
        self.assertNotIn(sentence, header)
        self.assertNotIn(preflight_gate.WRITER_SELF_CHECK_BLOCK, header)
        self.assertEqual(rest, f"{sentence}\n\n{preflight_gate.WRITER_SELF_CHECK_BLOCK}\n\n{body}")
        spec = orca_remote.compose_worker_spec(prompt, branch="workro/task-1", base_ref=base, identity=identity)
        self.assertEqual(spec.count(sentence), 1)
        self.assertEqual(spec.count(preflight_gate.WRITER_SELF_CHECK_BLOCK), 1)
        self.assertLess(spec.index(sentence), spec.index(preflight_gate.WRITER_SELF_CHECK_BLOCK))
        self.assertLess(spec.index(preflight_gate.WRITER_SELF_CHECK_BLOCK), spec.index(body))
        self.assertLess(spec.index(body), spec.index(push))

        review_prompt = remote_dispatch._compose_remote_prompt(
            _record("review"), {"node": "node-1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertNotIn(sentence, review_prompt)
        self.assertNotIn(preflight_gate.WRITER_SELF_CHECK_BLOCK, review_prompt)
        self.assertTrue(review_prompt.endswith(f"\n\n{body}"))
        review_spec = orca_remote.compose_worker_spec(
            body, branch="workro/task-1", base_ref=base, identity=identity,
            review=("org-x/repo-y", "workro/writer-1", "a" * 40, "b" * 64),
        )
        self.assertNotIn(sentence, review_spec)
        self.assertNotIn(preflight_gate.WRITER_SELF_CHECK_BLOCK, review_spec)


class OrcaRemoteParsingAndBindingTests(unittest.TestCase):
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

    def test_invalid_argument_is_rejected_before_submit(self) -> None:
        stdout = json.dumps({
            "ok": False,
            "error": {
                "code": "invalid_argument",
                "message": "Invalid worker-start argument",
                "data": {"effectsApplied": False},
            },
        })

        result = orca_remote.classify_submit_outcome(1, stdout, "", None)

        self.assertEqual(result.outcome, "rejected")
        self.assertIsNone(result.dispatch_id)
        self.assertEqual(result.reason, "orca_submit_rejected:invalid_argument")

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
            ({"ok": True, "result": {"state": "succeeded", "waitingOnHuman": True}}, "unknown"),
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

    def test_worker_show_server_record_and_non_bool_waiting_on_human_are_non_terminal(self) -> None:
        server_rec = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "ready",
                    "stage": "server_record",
                    "server": "remote-a-env",
                    "asOf": "2026-12-11T00:00:00Z",
                    "waitingOnHuman": "unknown",
                },
            }),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((server_rec.status, server_rec.raw_state, server_rec.reason), ("unknown", "ready", "server_record"))
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(server_rec))

        # Cached server_record claiming succeeded must still be non-terminal unknown, never done.
        server_rec_done = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "succeeded",
                    "stage": "server_record",
                },
            }),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((server_rec_done.status, server_rec_done.raw_state, server_rec_done.reason), ("unknown", "succeeded", "server_record"))
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(server_rec_done))

        # Dispatch ID mismatch stays terminal fail-closed even on server_record.
        server_rec_wrong_id = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_other99",
                    "state": "ready",
                    "stage": "server_record",
                    "waitingOnHuman": "unknown",
                },
            }),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((server_rec_wrong_id.status, server_rec_wrong_id.reason), ("unknown", "dispatch_id_mismatch"))
        self.assertFalse(orca_remote.is_non_terminal_unknown_poll(server_rec_wrong_id))

        # String "unknown" or other non-bool waitingOnHuman is non-terminal unknown (poll again), never success.
        wait_unk = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_sr001", "state": "succeeded", "waitingOnHuman": "unknown"}}),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((wait_unk.status, wait_unk.raw_state, wait_unk.reason), ("unknown", "succeeded", "waiting_on_human_unknown"))
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(wait_unk))

        wait_other = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {"dispatchId": "ctx_sr001", "state": "succeeded", "waitingOnHuman": "yes"}}),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((wait_other.status, wait_other.raw_state, wait_other.reason), ("unknown", "succeeded", "invalid_waiting_on_human"))
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(wait_other))

        # Live remote record (stage/liveness/activity/terminalState, no waitingOnHuman string) parses normally.
        live_running = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "running",
                    "stage": "live",
                    "liveness": "alive",
                    "activity": "working",
                    "terminalState": "open",
                },
            }),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((live_running.status, live_running.raw_state, live_running.reason), ("running", "running", None))
        self.assertFalse(orca_remote.is_non_terminal_unknown_poll(live_running))

        live_done = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {
                    "dispatchId": "ctx_sr001",
                    "state": "succeeded",
                    "stage": "settled",
                    "liveness": "exited",
                    "activity": "idle",
                    "terminalState": "closed",
                },
            }),
            expected_dispatch_id="ctx_sr001",
        )
        self.assertEqual((live_done.status, live_done.raw_state, live_done.reason), ("done", "succeeded", None))
        self.assertFalse(orca_remote.is_non_terminal_unknown_poll(live_done))

        # Other malformed payloads remain terminal unknown (not retryable).
        for bad_stdout in ("{corrupt", json.dumps({"ok": False, "error": "not_found"}), json.dumps({"ok": True, "result": {"dispatchId": "ctx_sr001"}})):
            bad_res = orca_remote.parse_worker_show_response(bad_stdout, expected_dispatch_id="ctx_sr001")
            self.assertEqual(bad_res.status, "unknown")
            self.assertFalse(orca_remote.is_non_terminal_unknown_poll(bad_res))

    def test_issue40_m3_failed_state_with_waiting_on_human_maps_to_needs_human(self) -> None:
        for state in ("failed", "cancelled", "abandoned"):
            with self.subTest(state=state, waiting=True):
                res = orca_remote.parse_worker_show_response(
                    json.dumps({"ok": True, "result": {"dispatchId": "ctx_m301", "state": state, "waitingOnHuman": True}}),
                    expected_dispatch_id="ctx_m301",
                )
                self.assertEqual((res.status, res.raw_state, res.waiting_on_human, res.reason), ("needs_human", state, True, "waiting_on_human"))
            for waiting_val in (False, None):
                with self.subTest(state=state, waiting=waiting_val):
                    body = {"dispatchId": "ctx_m301", "state": state}
                    if waiting_val is not None:
                        body["waitingOnHuman"] = waiting_val
                    res = orca_remote.parse_worker_show_response(
                        json.dumps({"ok": True, "result": body}),
                        expected_dispatch_id="ctx_m301",
                    )
                    self.assertEqual((res.status, res.raw_state, res.waiting_on_human, res.reason), ("failed", state, False, f"orca_worker_{state}"))

    def test_issue47_succeeded_waiting_on_human_stays_non_terminal_until_cleared(self) -> None:
        """Issue #47: succeeded + waitingOnHuman is contradictory and must stay re-pollable.

        A single needs_human classification makes the collector exit after one worker-show
        and miss a later terminal observation inside the same deadline.
        """
        contradictory = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {"dispatchId": "ctx_s47a", "state": "succeeded", "waitingOnHuman": True},
            }),
            expected_dispatch_id="ctx_s47a",
        )
        self.assertEqual(
            (contradictory.status, contradictory.raw_state, contradictory.waiting_on_human, contradictory.reason),
            ("unknown", "succeeded", True, "succeeded_waiting_on_human"),
        )
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(contradictory))
        self.assertIn("succeeded_waiting_on_human", orca_remote.NON_TERMINAL_UNKNOWN_REASONS)

        cleared = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {"dispatchId": "ctx_s47a", "state": "succeeded", "waitingOnHuman": False},
            }),
            expected_dispatch_id="ctx_s47a",
        )
        self.assertEqual((cleared.status, cleared.raw_state, cleared.waiting_on_human, cleared.reason), ("done", "succeeded", False, None))
        self.assertFalse(orca_remote.is_non_terminal_unknown_poll(cleared))

        failed_after = orca_remote.parse_worker_show_response(
            json.dumps({
                "ok": True,
                "result": {"dispatchId": "ctx_s47a", "state": "failed", "waitingOnHuman": False},
            }),
            expected_dispatch_id="ctx_s47a",
        )
        self.assertEqual((failed_after.status, failed_after.reason), ("failed", "orca_worker_failed"))

    def test_settled_structured_worker_with_waiting_on_human_unknown_is_collected(self) -> None:
        """Settled terminal workers that report waitingOnHuman "unknown" are finished, not re-polled."""
        settled = {
            "dispatchId": "ctx_set01",
            "state": "succeeded",
            "stage": "settled",
            "liveness": "exited",
            "activity": "idle",
            "terminalState": "released",
            "waitingOnHuman": "unknown",
        }
        done = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": settled}), expected_dispatch_id="ctx_set01",
        )
        self.assertEqual((done.status, done.raw_state, done.waiting_on_human, done.reason), ("done", "succeeded", False, None))
        self.assertFalse(orca_remote.is_non_terminal_unknown_poll(done))

        for state in ("failed", "cancelled", "abandoned"):
            with self.subTest(state=state):
                res = orca_remote.parse_worker_show_response(
                    json.dumps({"ok": True, "result": dict(settled, state=state)}), expected_dispatch_id="ctx_set01",
                )
                self.assertEqual((res.status, res.raw_state, res.reason), ("failed", state, f"orca_worker_{state}"))

        # Any single settled marker suffices.
        for marker in ({"stage": "settled"}, {"liveness": "exited"}, {"terminalState": "released"}, {"terminalState": "closed"}):
            with self.subTest(marker=marker):
                body = {"dispatchId": "ctx_set01", "state": "succeeded", "waitingOnHuman": "unknown", **marker}
                res = orca_remote.parse_worker_show_response(json.dumps({"ok": True, "result": body}))
                self.assertEqual(res.status, "done")

        running = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {
                "dispatchId": "ctx_set01", "state": "running", "stage": "live", "liveness": "alive",
                "terminalState": "open", "waitingOnHuman": "unknown",
            }}),
            expected_dispatch_id="ctx_set01",
        )
        self.assertEqual((running.status, running.reason), ("unknown", "waiting_on_human_unknown"))
        self.assertTrue(orca_remote.is_non_terminal_unknown_poll(running))

        # Settled but non-terminal state still stays unknown.
        settled_running = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": dict(settled, state="running")}), expected_dispatch_id="ctx_set01",
        )
        self.assertEqual((settled_running.status, settled_running.reason), ("unknown", "waiting_on_human_unknown"))

        # Invalid non-bool values other than "unknown" are not rescued by settled markers.
        invalid = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": dict(settled, waitingOnHuman="yes")}), expected_dispatch_id="ctx_set01",
        )
        self.assertEqual((invalid.status, invalid.reason), ("unknown", "invalid_waiting_on_human"))

        # waitingOnHuman true + succeeded keeps its non-terminal classification even when settled.
        still_waiting = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": dict(settled, waitingOnHuman=True)}), expected_dispatch_id="ctx_set01",
        )
        self.assertEqual((still_waiting.status, still_waiting.reason), ("unknown", "succeeded_waiting_on_human"))

    def test_worker_show_string_true_false_match_boolean_waiting_on_human(self) -> None:
        """Exact lowercase texts true/false parse like booleans; other strings stay as today."""
        did = "ctx_bool01"

        def show(state: str, waiting) -> orca_remote.WorkerPollResult:
            body = {"dispatchId": did, "state": state, "waitingOnHuman": waiting}
            bool_body = {"dispatchId": did, "state": state}
            if isinstance(waiting, bool):
                bool_body["waitingOnHuman"] = waiting
            elif waiting is not None:
                bool_body["waitingOnHuman"] = waiting
            str_res = orca_remote.parse_worker_show_response(
                json.dumps({"ok": True, "result": {**body}}),
                expected_dispatch_id=did,
            )
            if waiting == "true":
                ref = orca_remote.parse_worker_show_response(
                    json.dumps({"ok": True, "result": {**bool_body, "waitingOnHuman": True}}),
                    expected_dispatch_id=did,
                )
            elif waiting == "false":
                ref = orca_remote.parse_worker_show_response(
                    json.dumps({"ok": True, "result": {**bool_body, "waitingOnHuman": False}}),
                    expected_dispatch_id=did,
                )
            else:
                ref = None
            return str_res, ref

        for state in ("running", "succeeded", "failed"):
            for text in ("true", "false"):
                with self.subTest(state=state, text=text):
                    str_res, ref = show(state, text)
                    self.assertIsNotNone(ref)
                    self.assertEqual(
                        (str_res.status, str_res.raw_state, str_res.waiting_on_human, str_res.reason),
                        (ref.status, ref.raw_state, ref.waiting_on_human, ref.reason),
                    )

        unchanged = [
            ("succeeded", "unknown", "waiting_on_human_unknown"),
            ("succeeded", "yes", "invalid_waiting_on_human"),
            ("running", "True", "invalid_waiting_on_human"),
            ("failed", "FALSE", "invalid_waiting_on_human"),
            ("running", " true ", "invalid_waiting_on_human"),
        ]
        for state, text, reason in unchanged:
            with self.subTest(state=state, text=text):
                res = orca_remote.parse_worker_show_response(
                    json.dumps({"ok": True, "result": {"dispatchId": did, "state": state, "waitingOnHuman": text}}),
                    expected_dispatch_id=did,
                )
                self.assertEqual((res.status, res.reason), ("unknown", reason))
                self.assertTrue(orca_remote.is_non_terminal_unknown_poll(res))

        settled = {
            "dispatchId": did,
            "state": "succeeded",
            "stage": "settled",
            "liveness": "exited",
            "terminalState": "released",
        }
        settled_false = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": {**settled, "waitingOnHuman": "false"}}),
            expected_dispatch_id=did,
        )
        self.assertEqual(
            (settled_false.status, settled_false.waiting_on_human, settled_false.reason),
            ("done", False, None),
        )
        settled_yes = orca_remote.parse_worker_show_response(
            json.dumps({"ok": True, "result": dict(settled, waitingOnHuman="yes")}),
            expected_dispatch_id=did,
        )
        self.assertEqual((settled_yes.status, settled_yes.reason), ("unknown", "invalid_waiting_on_human"))

    def test_worker_show_waiting_reason_with_source_matches_true(self) -> None:
        """The text "<reason> (via <source>)" names an open question and equals boolean true."""
        def show(state: str, waiting, **fields) -> orca_remote.WorkerPollResult:
            return orca_remote.parse_worker_show_response(
                json.dumps({"ok": True, "result": {"dispatchId": "ctx_why01", "state": state, "waitingOnHuman": waiting, **fields}}),
                expected_dispatch_id="ctx_why01",
            )

        settled = {"stage": "settled", "liveness": "exited", "terminalState": "released"}
        for state in ("running", "succeeded", "failed", "stopped"):
            for text in ("permission (via hook)", "interactive prompt (via hook)"):
                for fields in ({}, settled):
                    with self.subTest(state=state, text=text, fields=fields):
                        res = show(state, text, **fields)
                        self.assertTrue(res.waiting_on_human)
                        self.assertEqual(res, show(state, True, **fields))
            for text in ("(via hook)", " (via hook)", "  (via hook)", "interactive prompt", "interactive prompt (via )",
                         "interactive prompt (via  )", "interactive prompt (via)", "interactive prompt(via hook)",
                         "interactive prompt (via hook", "interactive prompt (via hook) later", "interactive prompt (via hook)\n"):
                with self.subTest(state=state, text=text):
                    res = show(state, text)
                    self.assertEqual((res.status, res.waiting_on_human, res.reason), ("unknown", False, "invalid_waiting_on_human"))

    def test_environment_binding_format_and_parse(self) -> None:
        self.assertEqual(
            orca_remote.format_environment_binding("remote-a-env", attempt_id=1),
            "orca_env:remote-a-env;attempt_task=0",
        )
        self.assertEqual(
            orca_remote.format_environment_binding("remote-a-env", attempt_id=2),
            "orca_env:remote-a-env;attempt_task=1",
        )
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:remote-a-env;attempt_task=0"),
            ("remote-a-env", False),
        )
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:remote-a-env;attempt_task=1"),
            ("remote-a-env", True),
        )
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:remote-a-env"),
            ("remote-a-env", False),
        )
        # Issue #47: the old `:attempt_task` suffix is not an alias for a shorter environment.
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:remote-a-env:attempt_task"),
            ("remote-a-env:attempt_task", False),
        )
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:remote-a-env:attempt_task", expected_env="remote-a-env"),
            ("remote-a-env:attempt_task", False),
        )
        self.assertEqual(
            orca_remote.parse_environment_binding("orca_env:prod:attempt_task", expected_env="prod"),
            ("prod:attempt_task", False),
        )
        self.assertNotEqual(
            orca_remote.parse_environment_binding("orca_env:prod:attempt_task", expected_env="prod"),
            ("prod", True),
        )
        # Issue #40 M2: valid env names ending in :attempt_task must round-trip without suffix collision.
        for env_name in ("prod:attempt_task", "a:b:attempt_task:attempt_task"):
            with self.subTest(env_name=env_name):
                tag1 = orca_remote.format_environment_binding(env_name, attempt_id=1)
                tag2 = orca_remote.format_environment_binding(env_name, attempt_id=2)
                self.assertEqual(orca_remote.parse_environment_binding(tag1), (env_name, False))
                self.assertEqual(orca_remote.parse_environment_binding(tag2), (env_name, True))
                self.assertEqual(
                    orca_remote.parse_environment_binding(f"orca_env:{env_name}", expected_env=env_name),
                    (env_name, False),
                )
        with self.assertRaises(ValueError):
            orca_remote.format_environment_binding("local")
        with self.assertRaises(ValueError):
            orca_remote.format_environment_binding("-bad")
        for bad in (
            None,
            "",
            "remote-a-env",
            "orca_env:",
            "orca_env:local",
            "orca_env:local;attempt_task=0",
            "orca_env:bad env",
            "orca_env:remote-a-env;attempt_task=2",
            "orca_env:remote-a-env;attempt_task=0;extra=1",
            "orca_env:remote-a-env;bogus",
            "orca_env_sha256:" + ("a" * 64),
            "remote_host_sha256:" + ("a" * 64),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(orca_remote.parse_environment_binding(bad), (None, False))

    def test_trusted_verdict_wrapper_pins_binding_validates_locally_and_pushes(self) -> None:
        import os
        import subprocess
        import tempfile
        from workro import accept

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            remote = root / "origin.git"
            work = root / "work"
            subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Workro Bot",
                "GIT_AUTHOR_EMAIL": mail_address("workro-bot", "example.invalid"),
                "GIT_COMMITTER_NAME": "Workro Bot",
                "GIT_COMMITTER_EMAIL": mail_address("workro-bot", "example.invalid"),
            }

            def git(*args: str) -> str:
                return subprocess.check_output(["git", "-C", str(work), *args], env=env, text=True).strip()

            git("remote", "add", "origin", str(remote))
            (work / "app.py").write_text("x = 1\n", encoding="utf-8")
            git("add", "app.py")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (work / "app.py").write_text("x = 2\n", encoding="utf-8")
            git("add", "app.py")
            git("commit", "-qm", "writer")
            tip = git("rev-parse", "HEAD")
            git("push", "-q", "origin", f"HEAD:refs/heads/workro/writer")
            digest, _, err = accept.compute_diff_sha256(str(work), base, tip)
            self.assertIsNone(err)
            assert digest is not None

            repo = "org-x/repo-y"
            vbranch = "workro/rev-node-1"
            instr = orca_remote.review_verdict_instructions(
                repo, "workro/writer", tip, base, diff_sha256=digest, verdict_branch=vbranch,
            )
            self.assertIn(repo, instr)
            self.assertIn(base, instr)
            self.assertIn(tip, instr)
            self.assertIn(digest, instr)
            self.assertIn("Trusted verdict wrapper", instr)
            self.assertIn(f"refs/heads/{vbranch}", instr)

            # Misspelled repo or wrong diff_sha256 is rejected locally before any commit or push.
            sha_bad_repo, err_bad_repo = orca_remote.write_and_push_review_verdict(
                work, repo="org-x/repo-yy", expected_repo=repo, base_ref=base, tip=tip,
                diff_sha256=digest, verdict_branch=vbranch, verdict="approve",
            )
            self.assertEqual((sha_bad_repo, err_bad_repo), (None, "invalid_binding"))
            ls_empty = subprocess.check_output(
                ["git", "ls-remote", "--", str(remote), f"refs/heads/{vbranch}"], text=True,
            ).strip()
            self.assertEqual(ls_empty, "")

            sha_bad_diff, err_bad_diff = orca_remote.write_and_push_review_verdict(
                work, repo=repo, expected_repo=repo, base_ref=base, tip=tip,
                diff_sha256="0" * 64, verdict_branch=vbranch, verdict="approve",
            )
            self.assertEqual((sha_bad_diff, err_bad_diff), (None, "review_diff_hash_mismatch"))

            # Approve pushes one verdict-only child commit of tip.
            def git_with_id(argv, **kw):
                merged = {**(kw.get("env") or os.environ), **env}
                p = subprocess.run(argv, cwd=kw.get("cwd"), env=merged, capture_output=True, text=True, timeout=kw.get("timeout"))
                return p.returncode, p.stdout, p.stderr

            child_sha, push_err = orca_remote.write_and_push_review_verdict(
                work, repo=repo, expected_repo=repo, base_ref=base, tip=tip,
                diff_sha256=digest, verdict_branch=vbranch, verdict="approve", runner=git_with_id,
            )
            self.assertIsNone(push_err)
            self.assertIsNotNone(child_sha)
            ls_line = subprocess.check_output(
                ["git", "ls-remote", "--", str(remote), f"refs/heads/{vbranch}"], text=True,
            ).strip()
            self.assertEqual(ls_line, f"{child_sha}\trefs/heads/{vbranch}")

            # Structured rejection findings serialize inside verdict and push a verdict-only child commit.
            rej_branch = "workro/rev-node-2"
            findings = {"findings": [{"location": "app.py:1", "invariant": "x must stay 1", "reproducer": "read app.py"}]}
            rej_sha, rej_err = orca_remote.write_and_push_review_verdict(
                work, repo=repo, expected_repo=repo, base_ref=base, tip=tip,
                diff_sha256=digest, verdict_branch=rej_branch, verdict=findings, runner=git_with_id,
            )
            self.assertIsNone(rej_err)
            self.assertIsNotNone(rej_sha)
            blob = git("show", f"{rej_sha}:{orca_remote.REVIEW_VERDICT_FILE}")
            parsed = json.loads(blob)
            self.assertEqual(set(parsed), {"repo", "base", "tip", "diff_sha256", "verdict"})
            self.assertEqual(parsed["repo"], repo)
            self.assertEqual(json.loads(parsed["verdict"]), findings)


if __name__ == "__main__":
    unittest.main()
