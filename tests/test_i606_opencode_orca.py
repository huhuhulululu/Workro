"""Unit tests for native Orca ``opencode`` agent support (Item 606).

Covers:
- Valid Orca agents (``orca_probe.VALID_ORCA_AGENTS``, ``orca_remote.SUPPORTED_AGENTS``, ``schema.LANE``).
- 2-step worktree create/rm argv builders, selectors, and ``parse_worktree_create_result``.
- Fail-closed ``build_worker_start_argv`` (local & remote) & ``validate_worker_start_argv`` for ``opencode``.
- Local writer & review (``exec_local_worker`` / ``exec_local_report``) with ``orca_agent="opencode"``.
- Local decompose (``split_worker``) with ``orca_agent="opencode"``.
- Remote-A (``orca_remote_exec``) with ``agent="codex"`` + ``orca_agent="opencode"`` + ``account_lane="bob"``.
- Pre-submit gate fail-closed drift checks & remote worktree cleanup on pre-submit failure, release, and stop.

Zero cross-test imports; every TemporaryDirectory resolves symlinks via ``os.path.realpath``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.synthetic_shapes import mail_address
from workro import (
    cli,
    exec_local,
    keyallow,
    orca_probe,
    orca_remote,
    orca_remote_exec,
    orca_remote_oauth,
    remote_dispatch,
    route_paid,
    rule_bundle,
    schema,
    split_worker,
)
from workro.ledger import Ledger


_BASE_SHA = "0123456789abcdef0123456789abcdef01234567"
_WT_ID_LOCAL = "fb9b387c-1111-2222-3333-444455556666::/tmp/orca-ws/workro/wt-oc-1"
_WT_PATH_LOCAL = "/tmp/orca-ws/workro/wt-oc-1"
_WT_ID_REMOTE = "fb9b387c-aaaa-bbbb-cccc-dddddddddddd::/tmp/orca-remote/workro/wt-oc-r1"
_WT_PATH_REMOTE = "/tmp/orca-remote/workro/wt-oc-r1"
_TEST_EMAIL = mail_address("workro-bot", "example.invalid")


def _init_git_repo_with_rules(repo_dir: Path) -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Workro",
        "GIT_AUTHOR_EMAIL": _TEST_EMAIL,
        "GIT_COMMITTER_NAME": "Workro",
        "GIT_COMMITTER_EMAIL": _TEST_EMAIL,
    }
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True, env=env)
    (repo_dir / "AGENTS.md").write_text("# Test Rules\n- Keep clean.\n", encoding="utf-8")
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "AGENTS.md", "README.md"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True, env=env)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True, env=env
    ).strip()
    digest, err = rule_bundle.verify_git_commit_rules(repo_dir, sha, None)
    assert err is None and digest is not None, (digest, err)
    return sha, digest


def _write_json(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _remote_orca_cfg_dict(**overrides):
    doc = {
        "enabled": True,
        "command": "orca",
        "environment": "remote-host",
        "repo_selectors": {"org-x/repo-y": "id:proj-remote-1"},
        "agents": ["opencode"],
        "worker_identity": {"name": "Workro", "email": _TEST_EMAIL},
        "poll_interval_s": 1,
        "timeouts": {"submit_s": 60, "poll_s": 10, "collect_s": 300, "release_s": 15},
    }
    doc.update(overrides)
    return doc


class OpencodeContractTests(unittest.TestCase):
    def test_valid_agents_and_schema_include_opencode_and_reject_unknown(self) -> None:
        self.assertIn("opencode", orca_probe.VALID_ORCA_AGENTS)
        self.assertTrue(orca_probe.is_valid_orca_agent("opencode"))
        self.assertFalse(orca_probe.is_valid_orca_agent("unknown_agent"))
        self.assertFalse(orca_probe.is_valid_orca_agent("opencode2"))

        self.assertIn("opencode", orca_remote.SUPPORTED_AGENTS)
        cfg, err = orca_remote.parse_orca_remote_config(_remote_orca_cfg_dict(agents=["opencode"]))
        self.assertIsNone(err)
        assert cfg is not None
        self.assertEqual(cfg.agents, frozenset({"opencode"}))

        bad_cfg, bad_err = orca_remote.parse_orca_remote_config(_remote_orca_cfg_dict(agents=["unknown_agent"]))
        self.assertIsNone(bad_cfg)
        self.assertEqual(bad_err, "invalid_orca_agents")

        lane_doc = {
            "id": "codex-opencode-bob",
            "agent": "codex",
            "orca_agent": "opencode",
            "account_lane": "bob",
            "placement": "local",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "orca_worker_start_invoked",
            "reject_codes": ["selector_not_found"],
            "probe": "orca orchestration worker-start --help",
        }
        self.assertTrue(schema.validate(lane_doc, schema.LANE))
        bad_lane = dict(lane_doc, orca_agent="not-an-agent")
        self.assertFalse(schema.validate(bad_lane, schema.LANE))

    def test_worktree_selector_create_rm_and_parse_fail_closed(self) -> None:
        self.assertTrue(orca_probe.is_valid_existing_worktree_selector(f"id:{_WT_ID_LOCAL}"))
        self.assertTrue(orca_probe.is_valid_existing_worktree_selector("id:wt_plain_123"))
        for bad_sel in (
            None,
            "",
            "id:",
            "id: leading-space",
            "id:-flag",
            "id:proj::rel/path",
            "id:proj::/tmp/../escape",
            "id:proj::/tmp/wt\nnewline",
            "id:proj::/tmp/wt\x00nul",
            "new-child",
            "current",
        ):
            with self.subTest(bad_sel=bad_sel):
                self.assertFalse(orca_probe.is_valid_existing_worktree_selector(bad_sel))

        create_argv = orca_probe.build_worktree_create_argv(
            "orca",
            environment="local",
            name="workro-oc-abc1234567-a1",
            repo_selector="id:proj_1",
            base_sha=_BASE_SHA,
        )
        self.assertEqual(
            create_argv,
            [
                "orca", "worktree", "create",
                "--environment", "local",
                "--name", "workro-oc-abc1234567-a1",
                "--repo", "id:proj_1",
                "--base-branch", _BASE_SHA,
                "--setup", "skip",
                "--json",
            ],
        )

        rm_argv = orca_probe.build_worktree_rm_argv(
            "orca",
            environment="remote-host",
            worktree_selector=f"id:{_WT_ID_REMOTE}",
        )
        self.assertEqual(
            rm_argv,
            [
                "orca", "worktree", "rm",
                "--environment", "remote-host",
                "--worktree", f"id:{_WT_ID_REMOTE}",
                "--force",
                "--delete-branch",
            ],
        )

        ok_json = json.dumps({
            "ok": True,
            "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}},
        })
        parsed = orca_probe.parse_worktree_create_result(ok_json)
        self.assertEqual(parsed, {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL})

        bad_payloads = (
            "",
            "not-json",
            json.dumps({"ok": False, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}}}),
            json.dumps({"ok": True, "result": {}}),
            json.dumps({"ok": True, "result": {"worktree": {"path": _WT_PATH_LOCAL}}}),
            json.dumps({"ok": True, "result": {"worktree": {"id": "", "path": _WT_PATH_LOCAL}}}),
            json.dumps({"ok": True, "result": {"worktree": {"id": "proj::/tmp/a\x07b", "path": _WT_PATH_LOCAL}}}),
            json.dumps({"ok": True, "result": {"worktree": {"id": "proj::/tmp/../bad", "path": "/tmp/../bad"}}}),
            json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": "relative/path"}}}),
        )
        for bad in bad_payloads:
            with self.subTest(bad=bad[:60]):
                self.assertIsNone(orca_probe.parse_worktree_create_result(bad))

    def test_local_and_remote_build_worker_start_argv_opencode_contract(self) -> None:
        # Local: opencode + model without existing_worktree MUST fail closed.
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                repo_selector="id:proj_1",
                agent="opencode",
                model="gpt-5.4",
                spec_file="/tmp/spec.txt",
                base_sha=_BASE_SHA,
            )

        # Local: existing_worktree is mutually exclusive with repo_selector / base_sha / worktree_mode.
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                repo_selector="id:proj_1",
                agent="opencode",
                model="gpt-5.4",
                spec_file="/tmp/spec.txt",
                existing_worktree=f"id:{_WT_ID_LOCAL}",
            )
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                agent="opencode",
                model="gpt-5.4",
                spec_file="/tmp/spec.txt",
                base_sha=_BASE_SHA,
                existing_worktree=f"id:{_WT_ID_LOCAL}",
            )
        with self.assertRaises(ValueError):
            orca_probe.build_worker_start_argv(
                "orca",
                agent="opencode",
                model="gpt-5.4",
                spec_file="/tmp/spec.txt",
                worktree_mode="new-child",
                existing_worktree=f"id:{_WT_ID_LOCAL}",
            )

        # Local: valid existing_worktree emits exact argv omitting --repo and --base-branch.
        local_argv = orca_probe.build_worker_start_argv(
            "orca",
            agent="opencode",
            model="gpt-5.4",
            effort="high",
            spec_file="/tmp/spec.txt",
            existing_worktree=f"id:{_WT_ID_LOCAL}",
            item=606,
        )
        self.assertEqual(
            local_argv,
            [
                "orca", "orchestration", "worker-start",
                "--environment", "local",
                "--worktree", f"id:{_WT_ID_LOCAL}",
                "--agent", "opencode",
                "--model", "gpt-5.4",
                "--effort", "high",
                "--spec-file", "/tmp/spec.txt",
                "--item", "606",
            ],
        )
        self.assertNotIn("--repo", local_argv)
        self.assertNotIn("--base-branch", local_argv)

        parsed, err = orca_probe.validate_worker_start_argv(local_argv)
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(parsed["--worktree"], f"id:{_WT_ID_LOCAL}")
        self.assertEqual(parsed["--agent"], "opencode")

        # validate_worker_start_argv rejects opencode + new-child and rejects --repo with existing_worktree.
        bad_new = [
            "orca", "orchestration", "worker-start",
            "--environment", "local",
            "--worktree", "new-child",
            "--base-branch", _BASE_SHA,
            "--repo", "id:proj_1",
            "--agent", "opencode",
            "--model", "gpt-5.4",
            "--spec-file", "/tmp/spec.txt",
        ]
        self.assertEqual(orca_probe.validate_worker_start_argv(bad_new), (None, "invalid_worktree"))
        self.assertEqual(
            orca_probe.validate_worker_start_argv(local_argv + ["--repo", "id:proj_1"]),
            (None, "invalid_arguments"),
        )

        # Remote: opencode + model without existing_worktree MUST fail closed.
        cfg, cfg_err = orca_remote.parse_orca_remote_config(_remote_orca_cfg_dict())
        self.assertIsNone(cfg_err)
        assert cfg is not None
        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                cfg,
                repo_key="org-x/repo-y",
                agent="opencode",
                task_title="workro:t1:n1:a1",
                spec_file="/tmp/spec.md",
                model="gpt-5.4",
                base_sha=_BASE_SHA,
            )
        # Remote: mutually exclusive with repo_key / base_sha.
        with self.assertRaises(ValueError):
            orca_remote.build_worker_start_argv(
                cfg,
                repo_key="org-x/repo-y",
                agent="opencode",
                task_title="workro:t1:n1:a1",
                spec_file="/tmp/spec.md",
                model="gpt-5.4",
                existing_worktree=f"id:{_WT_ID_REMOTE}",
            )

        # Remote: valid existing_worktree emits exact argv omitting --repo and --base-branch.
        remote_argv = orca_remote.build_worker_start_argv(
            cfg,
            agent="opencode",
            task_title="workro:t1:n1:a1",
            spec_file="/tmp/spec.md",
            model="gpt-5.4",
            effort="high",
            existing_worktree=f"id:{_WT_ID_REMOTE}",
        )
        self.assertEqual(
            remote_argv,
            [
                "orca", "orchestration", "worker-start",
                "--on", "remote-host",
                "--worktree", f"id:{_WT_ID_REMOTE}",
                "--agent", "opencode",
                "--model", "gpt-5.4",
                "--effort", "high",
                "--task-title", "workro:t1:n1:a1",
                "--spec-file", "/tmp/spec.md",
                "--json",
            ],
        )
        self.assertNotIn("--repo", remote_argv)
        self.assertNotIn("--base-branch", remote_argv)

    def test_format_opencode_model_and_magpie_prefix_in_local_and_remote_argv(self) -> None:
        magpie_3seg = "gw-test/bob/gpt-6.3-astra"
        magpie_4seg = f"magpie/{magpie_3seg}"

        self.assertEqual(orca_probe.format_opencode_model(magpie_3seg), magpie_4seg)
        self.assertEqual(orca_probe.format_opencode_model(magpie_4seg), magpie_4seg)
        self.assertEqual(orca_probe.format_opencode_model("openai/gpt-6.3-astra"), "openai/gpt-6.3-astra")
        self.assertEqual(orca_probe.format_opencode_model("magpie/bob/gpt-6.3-astra"), "magpie/bob/gpt-6.3-astra")
        self.assertEqual(orca_probe.format_opencode_model("gpt-5.4"), "gpt-5.4")
        self.assertEqual(orca_probe.format_opencode_model("/bob/gpt-6.3-astra"), "/bob/gpt-6.3-astra")
        self.assertEqual(orca_probe.format_opencode_model("gw-test//gpt-6.3-astra"), "gw-test//gpt-6.3-astra")

        # Local worker-start: opencode prefixes 3-segment Magpie launch_model; effort handling stays identical.
        local_oc = orca_probe.build_worker_start_argv(
            "orca",
            agent="opencode",
            model=magpie_3seg,
            effort="high",
            spec_file="/tmp/spec.txt",
            existing_worktree=f"id:{_WT_ID_LOCAL}",
        )
        self.assertEqual(local_oc[local_oc.index("--model") + 1], magpie_4seg)
        self.assertEqual(local_oc[local_oc.index("--effort") + 1], "high")
        parsed, err = orca_probe.validate_worker_start_argv(local_oc)
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(parsed["--model"], magpie_4seg)

        # Effort suffix encoded in model still suppresses --effort flag identically.
        local_oc_suffixed = orca_probe.build_worker_start_argv(
            "orca",
            agent="opencode",
            model=f"{magpie_3seg}-high",
            effort="high",
            spec_file="/tmp/spec.txt",
            existing_worktree=f"id:{_WT_ID_LOCAL}",
        )
        self.assertEqual(local_oc_suffixed[local_oc_suffixed.index("--model") + 1], f"{magpie_4seg}-high")
        self.assertNotIn("--effort", local_oc_suffixed)

        # Local worker-start: codex keeps 3-segment Magpie launch_model untouched.
        local_codex = orca_probe.build_worker_start_argv(
            "orca",
            repo_selector="id:proj_1",
            agent="codex",
            model=magpie_3seg,
            effort="high",
            spec_file="/tmp/spec.txt",
            base_sha=_BASE_SHA,
        )
        self.assertEqual(local_codex[local_codex.index("--model") + 1], magpie_3seg)
        self.assertEqual(local_codex[local_codex.index("--effort") + 1], "high")

        # Remote worker-start: opencode prefixes 3-segment Magpie launch_model; codex keeps it untouched.
        cfg, cfg_err = orca_remote.parse_orca_remote_config(_remote_orca_cfg_dict(agents=["opencode", "codex"]))
        self.assertIsNone(cfg_err)
        assert cfg is not None

        remote_oc = orca_remote.build_worker_start_argv(
            cfg,
            agent="opencode",
            task_title="workro:t1:n1:a1",
            spec_file="/tmp/spec.md",
            model=magpie_3seg,
            effort="high",
            existing_worktree=f"id:{_WT_ID_REMOTE}",
        )
        self.assertEqual(remote_oc[remote_oc.index("--model") + 1], magpie_4seg)
        self.assertEqual(remote_oc[remote_oc.index("--effort") + 1], "high")

        remote_codex = orca_remote.build_worker_start_argv(
            cfg,
            repo_key="org-x/repo-y",
            agent="codex",
            task_title="workro:t1:n1:a1",
            spec_file="/tmp/spec.md",
            model=magpie_3seg,
            effort="high",
            base_sha=_BASE_SHA,
        )
        self.assertEqual(remote_codex[remote_codex.index("--model") + 1], magpie_3seg)
        self.assertEqual(remote_codex[remote_codex.index("--effort") + 1], "high")


class LocalOpencodeWorkerTests(unittest.TestCase):
    def _setup_local_env(self, root: Path):
        cfg_dir = root / "cfg"
        state_dir = root / "state"
        repo_dir = root / "repo"
        cfg_dir.mkdir(mode=0o700)
        state_dir.mkdir(mode=0o700)
        base_sha, rules_digest = _init_git_repo_with_rules(repo_dir)
        _write_json(cfg_dir / "limits.json", {
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "external_procs": {"value": 12},
        })
        _write_json(cfg_dir / "readings-map.json", {"lanes": {"bob": "grp-bob"}})
        _write_json(cfg_dir / "routing.json", {
            "ratings": [
                {
                    "id": "r-codex-bob",
                    "source": "benchmark",
                    "task_type": "implement",
                    "agent": "codex",
                    "family": "openai",
                    "group": "grp-bob",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "priority": 1,
                }
            ],
            "groups": {"grp-bob": ["openai"]},
            "group_members": {},
        })
        _write_json(cfg_dir / "lanes.json", {
            "stages": [{"name": "implement", "placement_constraint": "local"}],
            "lanes": [
                {
                    "id": "local_opencode_bob",
                    "agent": "codex",
                    "orca_agent": "opencode",
                    "account_lane": "bob",
                    "key": "gateway",
                    "placement": "local",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": ["selector_not_found", "invalid_worktree"],
                    "probe": "orca orchestration worker-start --help",
                }
            ],
        })
        _write_json(cfg_dir / "local-exec.json", {
            "repos": {"owner/demo": str(repo_dir)},
            "repo_selectors": {"owner/demo": "id:proj_demo_1"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        })
        return cfg_dir, state_dir, repo_dir, base_sha, rules_digest

    def test_local_writer_and_review_opencode_flow_skips_oauth_and_preserves_completed_writer_wt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-local-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir, state_dir, _repo_dir, base_sha, rules_digest = self._setup_local_env(root)
            ledger = Ledger(str(state_dir))
            wt_dir = root / "orca-wt-1"
            wt_dir.mkdir()
            wt_id = f"proj_demo_1::{wt_dir}"
            calls: list[list[str]] = []

            def fake_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[0] == "git":
                    return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                    return (0, orca_probe.build_fake_worker_start_help(), "")
                if cmd[:3] == ["orca", "repo", "list"]:
                    return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1"}]), "")
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, json.dumps({"ok": True, "result": {"worktree": {"id": wt_id, "path": str(wt_dir)}}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    return (0, orca_probe.format_receipt_line(
                        "ctx_local_oc1", agent="opencode", model="gpt-5.4", workspace=wt_id, terminal="term_oc_1",
                    ) + "\n", "")
                if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:2] == ["orca", "account"]:
                    raise AssertionError(f"Codex OAuth account command must not run for opencode: {cmd}")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            sat_ok = {"ok": True, "saturated": False, "reason": None, "active_workers": 0, "external_procs": 0,
                      "state": "enough", "max_active_workers": 2, "max_external_procs": 12}
            dispatch_in = {
                "node_id": "n-oc-w1",
                "task_id": "t-oc-1",
                "attempt_id": 1,
                "lane": "local_opencode_bob",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account_handle": "bob",
                "target_repo_key": "owner/demo",
                "base_sha": base_sha,
                "owned_files": ["README.md"],
                "spec_text": "Implement change",
                "node_type": "implement",
                "family": "openai",
                "fence": 1,
                "rules_digest": rules_digest,
            }
            with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                res = exec_local.execute_local(
                    dispatch_in, ledger=ledger, runner=fake_runner, config_dir=cfg_dir, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, "ctx_local_oc1"), res)
            self.assertFalse((cfg_dir / ".orca-oauth-select.lock").exists())

            wt_creates = [c for c in calls if c[:3] == ["orca", "worktree", "create"]]
            worker_starts = [c for c in calls if c[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in c]
            self.assertEqual(len(wt_creates), 1)
            self.assertIn("--base-branch", wt_creates[0])
            self.assertEqual(wt_creates[0][wt_creates[0].index("--base-branch") + 1], base_sha)
            self.assertEqual(len(worker_starts), 1)
            ws_cmd = worker_starts[0]
            self.assertEqual(ws_cmd[ws_cmd.index("--worktree") + 1], f"id:{wt_id}")
            self.assertEqual(ws_cmd[ws_cmd.index("--agent") + 1], "opencode")
            self.assertEqual(ws_cmd[ws_cmd.index("--model") + 1], "gpt-5.4")
            self.assertEqual(ws_cmd[ws_cmd.index("--effort") + 1], "high")
            self.assertNotIn("--repo", ws_cmd)
            self.assertNotIn("--base-branch", ws_cmd)
            self.assertEqual(orca_probe.load_precreated_worktree(str(state_dir), "local", "ctx_local_oc1"), wt_id)

            # Completed writer report MUST NOT remove the pre-created worktree before accept inspects it.
            calls.clear()
            rep = exec_local.record_worker_report(
                res,
                {"dispatch_id": "ctx_local_oc1", "exit_code": 0},
                ledger=ledger,
                runner=fake_runner,
                config_dir=cfg_dir,
                now=1700000100.0,
            )
            self.assertEqual((rep.status, rep.release_status), ("completed", "released"))
            self.assertEqual([c for c in calls if c[:3] == ["orca", "worktree", "rm"]], [])

            # Review worker with opencode: report release DOES clean up its pre-created worktree.
            rev_ledger = Ledger(str(root / "state-rev"))
            rev_dispatch = dict(dispatch_in, node_id="n-oc-r1", task_id="t-oc-r1", node_type="review", owned_files=[])
            calls.clear()
            with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                rev_res = exec_local.execute_local(
                    rev_dispatch, ledger=rev_ledger, runner=fake_runner, config_dir=cfg_dir, now=1700000200.0,
                )
            self.assertEqual(rev_res.status, "submitted", rev_res)
            calls.clear()
            rev_rep = exec_local.record_worker_report(
                rev_res,
                {"dispatch_id": "ctx_local_oc1", "exit_code": 0},
                ledger=rev_ledger,
                runner=fake_runner,
                config_dir=cfg_dir,
                now=1700000300.0,
            )
            self.assertEqual((rev_rep.status, rev_rep.release_status), ("completed", "released"))
            rm_calls = [c for c in calls if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(len(rm_calls), 1)
            self.assertEqual(rm_calls[0][rm_calls[0].index("--worktree") + 1], f"id:{wt_id}")

    def test_local_opencode_cleans_up_worktree_on_prestart_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-local-fail-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir, state_dir, _repo_dir, base_sha, rules_digest = self._setup_local_env(root)
            ledger = Ledger(str(state_dir))
            wt_dir = root / "orca-wt-fail"
            wt_dir.mkdir()
            wt_id = f"proj_demo_1::{wt_dir}"
            calls: list[list[str]] = []

            def failing_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[0] == "git":
                    return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                    return (0, orca_probe.build_fake_worker_start_help(), "")
                if cmd[:3] == ["orca", "repo", "list"]:
                    return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1"}]), "")
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, json.dumps({"ok": True, "result": {"worktree": {"id": wt_id, "path": str(wt_dir)}}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    return (1, json.dumps({"ok": False, "error": {"code": "invalid_worktree"}}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            sat_ok = {"ok": True, "saturated": False, "reason": None, "active_workers": 0, "external_procs": 0,
                      "state": "enough", "max_active_workers": 2, "max_external_procs": 12}
            dispatch_in = {
                "node_id": "n-oc-fail",
                "task_id": "t-oc-fail",
                "attempt_id": 1,
                "lane": "local_opencode_bob",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account_handle": "bob",
                "target_repo_key": "owner/demo",
                "base_sha": base_sha,
                "owned_files": ["README.md"],
                "spec_text": "Implement change",
                "node_type": "implement",
                "family": "openai",
                "fence": 1,
                "rules_digest": rules_digest,
            }
            with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                res = exec_local.execute_local(
                    dispatch_in, ledger=ledger, runner=failing_runner, config_dir=cfg_dir, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "worker_start_preflight_rejected"))
            rm_calls = [c for c in calls if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(len(rm_calls), 1)
            self.assertEqual(
                rm_calls[0],
                ["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{wt_id}", "--force", "--delete-branch"],
            )


class SplitWorkerOpencodeTests(unittest.TestCase):
    def _setup_split_env(self, root: Path):
        cfg_dir = root / "cfg"
        cfg_dir.mkdir(mode=0o700)
        _write_json(cfg_dir / "limits.json", {
            "freshness_s": {"value": 600},
            "local_workers": {"value": [2, 3]},
            "external_procs": {"value": 12},
        })
        _write_json(cfg_dir / "repo-policy.json", {"version": 1, "sha256": "0" * 64, "repos": {}})
        _write_json(cfg_dir / "routing.json", {
            "ratings": [],
            "groups": {"grp-bob": ["openai"]},
            "group_members": {},
        })
        _write_json(cfg_dir / "lanes.json", {
            "stages": [{"name": "diagnose", "placement_constraint": "local"}],
            "lanes": [
                {
                    "id": "local_opencode_split",
                    "agent": "codex",
                    "orca_agent": "opencode",
                    "account_lane": "bob",
                    "key": "gateway",
                    "placement": "local",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": ["selector_not_found", "invalid_worktree"],
                    "probe": "orca orchestration worker-start --help",
                }
            ],
        })
        _write_json(cfg_dir / "local-exec.json", {
            "repos": {"owner/demo": str(root / "repo")},
            "repo_selectors": {"owner/demo": "id:proj_demo_1"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        })
        return cfg_dir

    def test_validate_split_oauth_lane_allows_bob_opencode_and_rejects_oauth_opencode(self) -> None:
        bob_lane = exec_local.LaneConfig(
            lane_id="bob-oc", placement="local", status="live", entry="orca",
            submit_point="sp", agent="codex", orca_agent="opencode", account_lane="bob", key="gateway",
        )
        split_worker._validate_split_oauth_lane(bob_lane, "opencode")

        oauth_lane = exec_local.LaneConfig(
            lane_id="oauth-oc", placement="local", status="live", entry="orca",
            submit_point="sp", agent="codex", orca_agent="opencode", key="oauth",
        )
        with self.assertRaises(split_worker.SplitRefused):
            split_worker._validate_split_oauth_lane(oauth_lane, "opencode")

    def test_split_worker_opencode_precreates_and_cleans_up_on_settle_and_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-split-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = self._setup_split_env(root)
            state_root = root / "state"
            state_root.mkdir(mode=0o700)
            brief = f"Repo: owner/demo\nBase commit: {_BASE_SHA}\n# Goal\nSplit task\n"
            node = {"repo": "owner/demo", "data_level": "normal"}
            decision = {
                "placement": "local",
                "lane_id": "local_opencode_split",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
            }
            valid_plan = json.dumps({
                "tasks": [
                    {
                        "id": "n1",
                        "repo": "owner/demo",
                        "owned_files": ["a.py"],
                        "depends_on": [],
                        "acceptance": ["pytest"],
                        "spec": "do a",
                    }
                ]
            })

            # 1) Happy path: pre-create -> worker-start (id:<wt>) -> settle -> worktree rm.
            calls_ok: list[list[str]] = []

            def ok_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls_ok.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    spec_path = Path(cmd[cmd.index("--spec-file") + 1])
                    spec_txt = spec_path.read_text(encoding="utf-8")
                    reply_line = [ln for ln in spec_txt.splitlines() if ln.startswith("Write the plan JSON reply to:")][0]
                    reply_path = Path(reply_line.split(":", 1)[1].strip())
                    reply_path.write_text(valid_plan, encoding="utf-8")
                    return (0, orca_probe.format_receipt_line(
                        "ctx_split_oc1", agent="opencode", model="gpt-5.4", workspace=_WT_ID_LOCAL, terminal="term_sp_1",
                    ) + "\n", "")
                if cmd[:3] == ["orca", "orchestration", "worker-show"]:
                    return (0, json.dumps({"ok": True, "result": {
                        "dispatchId": "ctx_split_oc1", "state": "succeeded", "stage": "settled", "liveness": "exited", "runId": "run_1",
                    }}), "")
                if cmd[:3] == ["orca", "orchestration", "inbox"]:
                    return (0, json.dumps({"ok": True, "result": {"messages": [{
                        "type": "worker_done",
                        "payload": {"dispatchId": "ctx_split_oc1", "taskId": "t_1", "outcome": "succeeded"},
                    }]}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:2] == ["orca", "account"]:
                    raise AssertionError(f"must not touch Codex OAuth account for opencode: {cmd}")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            src = split_worker.worker_reply_source(
                state_root, config_dir=cfg_dir, runner=ok_runner, timeout_s=30.0, poll_s=0.0,
                clock=lambda: 100.0, sleep=lambda _s: None,
            )
            with patch.object(split_worker, "_derive_split_data_level", return_value=("normal", {"repos": {}})):
                reply = src(brief, node, decision)
            self.assertEqual(json.loads(reply)["tasks"][0]["id"], "n1")
            self.assertFalse((cfg_dir / ".orca-oauth-select.lock").exists())

            starts = [c for c in calls_ok if c[:3] == ["orca", "orchestration", "worker-start"]]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0][starts[0].index("--worktree") + 1], f"id:{_WT_ID_LOCAL}")
            self.assertEqual(starts[0][starts[0].index("--agent") + 1], "opencode")
            self.assertNotIn("--repo", starts[0])
            self.assertNotIn("--base-branch", starts[0])
            self.assertNotIn("--setup", starts[0])
            rms = [c for c in calls_ok if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(len(rms), 1)
            self.assertEqual(rms[0][rms[0].index("--worktree") + 1], f"id:{_WT_ID_LOCAL}")

            # 2) Pre-start failure: worker-start refused -> worktree rm called on every refused attempt.
            calls_fail: list[list[str]] = []

            def fail_start_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls_fail.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    return (1, json.dumps({"ok": False, "error": {"code": "invalid_worktree"}}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            state_root_fail = root / "state-fail"
            state_root_fail.mkdir(mode=0o700)
            src_fail = split_worker.worker_reply_source(
                state_root_fail, config_dir=cfg_dir, runner=fail_start_runner, timeout_s=30.0, poll_s=0.0,
                clock=lambda: 100.0, sleep=lambda _s: None,
            )
            with patch.object(split_worker, "_derive_split_data_level", return_value=("normal", {"repos": {}})):
                with self.assertRaises(split_worker.SplitRefused) as ctx:
                    src_fail(brief, node, decision)
            self.assertEqual(ctx.exception.kind, "split_start_failed")
            create_count = len([c for c in calls_fail if c[:3] == ["orca", "worktree", "create"]])
            rm_count = len([c for c in calls_fail if c[:3] == ["orca", "worktree", "rm"]])
            self.assertGreaterEqual(create_count, 1)
            self.assertEqual(rm_count, create_count)


class RemoteAOpencodeTests(unittest.TestCase):
    def _setup_remote_env(self, root: Path, *, orca_agents=None):
        cfg_dir = root / "cfg"
        cfg_dir.mkdir(mode=0o700)
        _write_json(cfg_dir / "repo-policy.json", {
            "version": 1,
            "sha256": "0" * 64,
            "repos": {"org-x/repo-y": {"local_only": False, "repo_class": "public"}},
        })
        _write_json(cfg_dir / "lanes.json", {
            "stages": [{"name": "implement", "placement_constraint": "remote-a"}],
            "lanes": [
                {
                    "id": "codex-remote-opencode",
                    "agent": "codex",
                    "orca_agent": "opencode",
                    "account_lane": "bob",
                    "key": "gateway",
                    "placement": "remote-a",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_remote_worker_start_invoked",
                    "reject_codes": ["selector_not_found", "invalid_worktree"],
                    "probe": "orca orchestration worker-start --help",
                }
            ],
        })
        _write_json(cfg_dir / "local-exec.json", {
            "repos": {"org-x/repo-y": str(root / "repo")},
            "orca": _remote_orca_cfg_dict(agents=(orca_agents if orca_agents is not None else ["opencode"])),
        })
        return cfg_dir

    def _make_remote_dispatch(self, **overrides):
        base = dict(
            node_id="n-rem-oc-1",
            task_id="t-rem-oc-1",
            attempt_id=1,
            lane="codex-remote-opencode",
            agent="codex",
            model="gpt-5.4",
            effort="high",
            account_handle="acct-a1b2c3",
            target_repo_key="org-x/repo-y",
            base_sha=_BASE_SHA,
            owned_files=("src/a.py",),
            spec_text="Implement remote change",
            node_type="implement",
            family="openai",
            fence=1,
            rules_digest="a" * 64,
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def test_route_helpers_honor_lane_orca_agent_for_remote_a(self) -> None:
        cfg, err = orca_remote.parse_orca_remote_config(_remote_orca_cfg_dict(agents=["opencode"]))
        self.assertIsNone(err)
        assert cfg is not None
        self.assertIsNone(route_paid.remote_dispatch_exclusion("opencode", "remote-a", orca_config=cfg))
        self.assertEqual(route_paid.remote_dispatch_exclusion("codex", "remote-a", orca_config=cfg), "remote_a_orca_unconfigured")
        lane = {"id": "codex-remote-opencode", "agent": "codex", "orca_agent": "opencode", "placement": "remote-a"}
        self.assertTrue(route_paid._review_placement_deliverable(lane, cfg))

    def test_remote_a_opencode_submit_skips_oauth_and_cleans_up_on_release(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-rem-ok-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = self._setup_remote_env(root, orca_agents=["opencode"])
            state_dir = root / "state"
            ledger = Ledger(str(state_dir))
            dispatch = self._make_remote_dispatch()
            calls: list[list[str]] = []

            def fake_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[0] == "ssh":
                    raise AssertionError(f"Codex OAuth ssh select must not run for opencode bob lane: {cmd}")
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_REMOTE, "path": _WT_PATH_REMOTE}}}), "",
                    )
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_remoc001", "state": "ready"}}), "",
                    )
                if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                raise AssertionError(f"unexpected argv: {cmd}")

            # Verify _resolve_remote_codex_oauth_account skips OAuth even with acct-a1b2c3 & launch_model=None.
            orca_cfg, cfg_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg_err)
            assert orca_cfg is not None
            self.assertEqual(
                orca_remote_oauth._resolve_remote_codex_oauth_account(dispatch, orca_cfg, cfg_dir),
                (None, None),
            )

            with (
                patch.object(remote_dispatch, "_remote_placement_policy_error", return_value=(None, (("org-x/repo-y", False),))),
                patch.object(remote_dispatch, "_resolve_remote_base_and_rules", return_value=(dispatch, _BASE_SHA, "a" * 64, None)),
                patch.object(remote_dispatch, "_recheck_remote_egress_policy", side_effect=lambda *a, backend_check=None, **kw: backend_check() if backend_check else None),
            ):
                res = remote_dispatch.execute_remote(
                    dispatch,
                    placement="remote-a",
                    ledger=ledger,
                    config_dir=cfg_dir,
                    runner=fake_runner,
                    now=1700000000.0,
                )

            self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, "ctx_remoc001"), res)
            self.assertEqual(len(calls), 2)
            # Step 1: worktree create on remote-host
            self.assertEqual(
                calls[0][:5],
                ["orca", "worktree", "create", "--environment", "remote-host"],
            )
            self.assertEqual(calls[0][calls[0].index("--base-branch") + 1], _BASE_SHA)
            self.assertEqual(calls[0][calls[0].index("--repo") + 1], "id:proj-remote-1")
            # Step 2: worker-start --on remote-host --worktree id:... --agent opencode --model ... --effort ...
            ws_cmd = calls[1]
            self.assertEqual(ws_cmd[:7], [
                "orca", "orchestration", "worker-start", "--on", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}",
            ])
            self.assertEqual(ws_cmd[ws_cmd.index("--agent") + 1], "opencode")
            self.assertEqual(ws_cmd[ws_cmd.index("--model") + 1], "gpt-5.4")
            self.assertEqual(ws_cmd[ws_cmd.index("--effort") + 1], "high")
            self.assertNotIn("--repo", ws_cmd)
            self.assertNotIn("--base-branch", ws_cmd)

            # Ledger submit event preserves dispatch.agent="codex" and family="openai".
            events = ledger.read_events()
            sub_ev = [e for e in events if e["type"] == "submit"][0]
            self.assertEqual(sub_ev["agent"], "codex")
            self.assertEqual(sub_ev["family"], "openai")
            self.assertEqual(
                orca_probe.load_precreated_worktree(str(state_dir), "remote-host", "ctx_remoc001"),
                _WT_ID_REMOTE,
            )

            # Release cleans up the remote worktree and clears registration.
            calls.clear()
            rel = orca_remote_exec._release_orca_worker(
                orca_cfg,
                res,
                "ctx_remoc001",
                eff_placement="remote-a",
                ledger=ledger,
                runner=fake_runner,
                rec_ts=1700000100.0,
                config_dir=cfg_dir,
            )
            self.assertEqual(rel["status"], "released")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][:3], ["orca", "orchestration", "worker-release"])
            self.assertEqual(
                calls[1],
                ["orca", "worktree", "rm", "--environment", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}", "--force", "--delete-branch"],
            )
            self.assertIsNone(orca_probe.load_precreated_worktree(str(state_dir), "remote-host", "ctx_remoc001"))

    def test_remote_a_opencode_cleans_up_on_presubmit_failure_and_operator_stop(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-rem-fail-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = self._setup_remote_env(root, orca_agents=["opencode"])
            ledger = Ledger(str(root / "state-fail"))
            dispatch = self._make_remote_dispatch()
            calls: list[list[str]] = []

            def reject_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_REMOTE, "path": _WT_PATH_REMOTE}}}), "",
                    )
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    return exec_local.CommandResult(
                        1, json.dumps({"ok": False, "error": {"code": "invalid_worktree"}}), "",
                    )
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                raise AssertionError(f"unexpected argv: {cmd}")

            with (
                patch.object(remote_dispatch, "_remote_placement_policy_error", return_value=(None, (("org-x/repo-y", False),))),
                patch.object(remote_dispatch, "_resolve_remote_base_and_rules", return_value=(dispatch, _BASE_SHA, "a" * 64, None)),
                patch.object(remote_dispatch, "_recheck_remote_egress_policy", side_effect=lambda *a, backend_check=None, **kw: backend_check() if backend_check else None),
            ):
                res = remote_dispatch.execute_remote(
                    dispatch, placement="remote-a", ledger=ledger, config_dir=cfg_dir, runner=reject_runner, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted), ("rejected", False))
            self.assertEqual(res.reason, "orca_submit_rejected:invalid_worktree")
            rm_calls = [c for c in calls if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(len(rm_calls), 1)
            self.assertEqual(
                rm_calls[0],
                ["orca", "worktree", "rm", "--environment", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}", "--force", "--delete-branch"],
            )

            # Operator stop cleanup path (cli._stop_node) also cleans up registered remote worktree.
            stop_state = root / "state-stop"
            stop_ledger = Ledger(str(stop_state))
            orca_probe.register_precreated_worktree(str(stop_state), "remote-host", "ctx_stopoc01", _WT_ID_REMOTE)
            sub_ev = {
                "type": "submit",
                "node": "n-stop-1",
                "graph": "t-stop-1",
                "feature": "t-stop-1",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote-opencode",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "sample_ref": "ctx_stopoc01",
                "branch": "workro/t-stop-1",
                "reason": orca_remote.format_environment_binding("remote-host", attempt_id=1),
                "state": "submitted",
                "status": "submitted",
                "timestamp": 1700000000.0,
            }
            stop_ledger.append(sub_ev)
            stop_calls: list[list[str]] = []

            def stop_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                stop_calls.append(cmd)
                return exec_local.CommandResult(0, json.dumps({"ok": True}), "")

            fake_ctx = {
                "events": stop_ledger.read_events(),
                "state": {"active": True, "attempt": 1, "fence": 1},
                "node": {"id": "n-stop-1"},
                "task_id": "t-stop-1",
            }
            fake_inflight = [{
                "node": "n-stop-1", "attempt": 1, "fence": 1, "sample_ref": "ctx_stopoc01", "resolved_placement": "remote-a",
            }]
            with (
                patch("workro.dispatch.load_node_state", return_value=(fake_ctx, None)),
                patch("workro.dispatch._resolve_inflight_entries", return_value=(fake_inflight, set())),
                patch("workro.dispatch.unresolved_write_ahead", return_value=False),
                patch("workro.cursor_cloud.has_inflight_claim", return_value=False),
                patch.object(remote_dispatch, "reconcile_released_orca_failures", return_value=0),
                patch.object(cli, "_release_verified_stopped", return_value=(0, {"dispatch_id": "ctx_stopoc01", "reason": "operator_stopped"})),
            ):
                code, payload = cli._stop_node(
                    stop_ledger, "n-stop-1", "operator_stop", runner=stop_runner, config_dir=cfg_dir,
                )
            self.assertEqual(code, 0, payload)
            self.assertTrue(payload["stopped"])
            self.assertEqual(len(stop_calls), 2)
            self.assertEqual(stop_calls[0][:3], ["orca", "orchestration", "worker-stop"])
            self.assertEqual(
                stop_calls[1],
                ["orca", "worktree", "rm", "--environment", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}", "--force", "--delete-branch"],
            )
            self.assertIsNone(orca_probe.load_precreated_worktree(str(stop_state), "remote-host", "ctx_stopoc01"))

    def test_remote_a_presubmit_gate_fails_closed_when_opencode_dropped_before_submit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-rem-gate-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = self._setup_remote_env(root, orca_agents=["codex", "opencode"])
            ledger = Ledger(str(root / "state-gate"))
            dispatch = self._make_remote_dispatch()
            calls: list[list[str]] = []

            def drift_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    # Simulate config drift right after worktree create and before worker-start:
                    # drop "opencode" from local-exec.json orca.agents!
                    _write_json(cfg_dir / "local-exec.json", {
                        "repos": {"org-x/repo-y": str(root / "repo")},
                        "orca": _remote_orca_cfg_dict(agents=["codex"]),
                    })
                    return exec_local.CommandResult(
                        0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_REMOTE, "path": _WT_PATH_REMOTE}}}), "",
                    )
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                raise AssertionError(f"worker-start must NOT spawn after opencode dropped from orca.agents: {cmd}")

            with (
                patch.object(remote_dispatch, "_remote_placement_policy_error", return_value=(None, (("org-x/repo-y", False),))),
                patch.object(remote_dispatch, "_resolve_remote_base_and_rules", return_value=(dispatch, _BASE_SHA, "a" * 64, None)),
                patch.object(remote_dispatch, "_recheck_remote_egress_policy", side_effect=lambda *a, backend_check=None, **kw: backend_check() if backend_check else None),
            ):
                res = remote_dispatch.execute_remote(
                    dispatch, placement="remote-a", ledger=ledger, config_dir=cfg_dir, runner=drift_runner, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "remote_a_orca_unconfigured"))
            self.assertEqual([c[:3] for c in calls], [["orca", "worktree", "create"], ["orca", "worktree", "rm"]])


class OrcaProbeCompatAndLazyImportTests(unittest.TestCase):
    def test_orca_probe_imports_cleanly_without_sys_io(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        src_pkg = repo_root / "src" / "workro"
        with tempfile.TemporaryDirectory(prefix="i606-min-pkg-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            pkg = root / "workro"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            for name in ("policy.py", "schema.py", "orca_probe.py"):
                shutil.copyfile(src_pkg / name, pkg / name)
            self.assertFalse((pkg / "sys_io.py").exists())
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env["PYTHONPATH"] = str(root)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    (
                        f"import sys; sys.path.insert(0, {str(root)!r}); "
                        "import workro.schema as s, workro.orca_probe as p; "
                        "assert 'opencode' in p.VALID_ORCA_AGENTS; "
                        "assert 'opencode' not in p.DEFAULT_REQUIRED_ORCA_AGENTS; "
                        "assert s.validate({'id': 'oc', 'agent': 'codex', 'orca_agent': 'opencode', "
                        "'placement': 'local', 'status': 'live', 'entry': 'orca', 'submit_point': 'sp', "
                        "'reject_codes': ['invalid_worktree'], 'probe': 'orca --help'}, s.LANE)"
                    ),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}")

    def test_probe_orca_defaults_keep_5_agent_compat_and_require_opencode_when_configured(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        probe_script = repo_root / "scripts" / "probe_orca.py"

        def _make_fake_orca(path: Path, agents: tuple[str, ...]) -> None:
            help_text = orca_probe.build_fake_worker_start_help(agents=agents)
            repo_json = orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1", "path": "/tmp/demo"}])
            path.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "args = sys.argv[1:]\n"
                "if args[:3] == ['orchestration', 'worker-start', '--help']:\n"
                f"    print({help_text!r})\n"
                "    raise SystemExit(0)\n"
                "if args[:2] == ['repo', 'list']:\n"
                f"    print({repo_json!r})\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(2)\n",
                encoding="utf-8",
            )
            path.chmod(0o755)

        def _run_probe(cfg_dir: Path, orca_bin: Path):
            env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
            proc = subprocess.run(
                [sys.executable, str(probe_script), "--config-dir", str(cfg_dir), "--orca-cmd", str(orca_bin)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.returncode, json.loads(proc.stdout)

        with tempfile.TemporaryDirectory(prefix="i606-probe-compat-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            orca_5 = root / "orca-5"
            orca_6 = root / "orca-6"
            _make_fake_orca(orca_5, orca_probe.DEFAULT_REQUIRED_ORCA_AGENTS)
            _make_fake_orca(orca_6, tuple(sorted(orca_probe.VALID_ORCA_AGENTS)))

            # 1) Unconfigured host (plus non-live draft opencode lane & disabled orca block): 5-agent help passes.
            cfg_plain = root / "cfg-plain"
            cfg_plain.mkdir(mode=0o700)
            _write_json(cfg_plain / "local-exec.json", {
                "repos": {"owner/demo": "/tmp/demo"},
                "repo_selectors": {"owner/demo": "id:proj_demo_1"},
                "orca": _remote_orca_cfg_dict(enabled=False, agents=["opencode"]),
            })
            _write_json(cfg_plain / "lanes.json", {
                "lanes": [
                    {
                        "id": "draft-opencode",
                        "agent": "codex",
                        "orca_agent": "opencode",
                        "placement": "local",
                        "status": "draft",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                    }
                ],
            })
            rc, data = _run_probe(cfg_plain, orca_5)
            self.assertEqual((rc, data["ok"]), (0, True), data)
            self.assertEqual(data["checked_agents"], list(orca_probe.DEFAULT_REQUIRED_ORCA_AGENTS))

            # 2) local-exec.json agents mapping configures opencode -> 5-agent help fails closed, 6-agent passes.
            cfg_agents = root / "cfg-agents"
            cfg_agents.mkdir(mode=0o700)
            _write_json(cfg_agents / "local-exec.json", {
                "repos": {"owner/demo": "/tmp/demo"},
                "repo_selectors": {"owner/demo": "id:proj_demo_1"},
                "agents": {"codex": "opencode"},
            })
            rc_fail, data_fail = _run_probe(cfg_agents, orca_5)
            self.assertEqual((rc_fail, data_fail["ok"], data_fail["missing_item"]), (1, False, "agent:opencode"))
            rc_ok, data_ok = _run_probe(cfg_agents, orca_6)
            self.assertEqual((rc_ok, data_ok["ok"]), (0, True), data_ok)
            self.assertIn("opencode", data_ok["checked_agents"])

            # 3) local-exec.json enabled orca.agents configures opencode -> 5-agent help fails closed, 6-agent passes.
            cfg_orca = root / "cfg-orca"
            cfg_orca.mkdir(mode=0o700)
            _write_json(cfg_orca / "local-exec.json", {
                "repos": {"owner/demo": "/tmp/demo"},
                "repo_selectors": {"owner/demo": "id:proj_demo_1"},
                "orca": _remote_orca_cfg_dict(enabled=True, agents=["opencode"]),
            })
            rc_fail, data_fail = _run_probe(cfg_orca, orca_5)
            self.assertEqual((rc_fail, data_fail["ok"], data_fail["missing_item"]), (1, False, "agent:opencode"))
            rc_ok, data_ok = _run_probe(cfg_orca, orca_6)
            self.assertEqual((rc_ok, data_ok["ok"]), (0, True), data_ok)

            # 4) live lane in lanes.json configures orca_agent=opencode -> 5-agent help fails closed, 6-agent passes.
            cfg_lanes = root / "cfg-lanes"
            cfg_lanes.mkdir(mode=0o700)
            _write_json(cfg_lanes / "local-exec.json", {
                "repos": {"owner/demo": "/tmp/demo"},
                "repo_selectors": {"owner/demo": "id:proj_demo_1"},
            })
            _write_json(cfg_lanes / "lanes.json", {
                "lanes": [
                    {
                        "id": "live-opencode",
                        "agent": "codex",
                        "orca_agent": "opencode",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                    }
                ],
            })
            rc_fail, data_fail = _run_probe(cfg_lanes, orca_5)
            self.assertEqual((rc_fail, data_fail["ok"], data_fail["missing_item"]), (1, False, "agent:opencode"))
            rc_ok, data_ok = _run_probe(cfg_lanes, orca_6)
            self.assertEqual((rc_ok, data_ok["ok"]), (0, True), data_ok)
            self.assertIn("opencode", data_ok["checked_agents"])


class Round4SecurityAndRegressionTests(unittest.TestCase):
    def test_local_oauth_and_non_codex_orca_agent_conflict_fails_closed(self) -> None:
        # 1) _is_trusted_local_oauth_lane / _is_invalid_oauth_lane / keyallow reject non-codex orca_agent.
        for placement in ("local", "remote-a", "codex_cloud"):
            ok_default = {"agent": "codex", "key": "oauth", "placement": placement}
            ok_codex = {"agent": "codex", "key": "oauth", "placement": placement, "orca_agent": "codex"}
            bad_opencode = {"agent": "codex", "key": "oauth", "placement": placement, "orca_agent": "opencode"}
            bad_empty = {"agent": "codex", "key": "oauth", "placement": placement, "orca_agent": ""}
            self.assertTrue(route_paid._is_trusted_local_oauth_lane(ok_default))
            self.assertTrue(route_paid._is_trusted_local_oauth_lane(ok_codex))
            self.assertFalse(route_paid._is_trusted_local_oauth_lane(bad_opencode))
            self.assertFalse(route_paid._is_trusted_local_oauth_lane(bad_empty))
            self.assertTrue(route_paid._is_invalid_oauth_lane(bad_opencode))
            self.assertTrue(route_paid._is_invalid_oauth_lane(bad_empty))
            self.assertTrue(keyallow._is_trusted_local_oauth_lane(ok_default))
            self.assertTrue(keyallow._is_trusted_local_oauth_lane(ok_codex))
            self.assertFalse(keyallow._is_trusted_local_oauth_lane(bad_opencode))

        # 2) execute_local fails closed with invalid_lanes_config (both explicit lane orca_agent and local-exec agents map).
        with tempfile.TemporaryDirectory(prefix="i606-r4-oauth-conflict-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = root / "cfg"
            repo_dir = root / "repo"
            cfg_dir.mkdir(mode=0o700)
            base_sha, rules_digest = _init_git_repo_with_rules(repo_dir)
            _write_json(cfg_dir / "limits.json", {
                "freshness_s": {"value": 600},
                "local_workers": {"value": [2, 3]},
                "external_procs": {"value": 12},
            })
            _write_json(cfg_dir / "readings-map.json", {"lanes": {"codex": "grp-codex"}})
            _write_json(cfg_dir / "routing.json", {
                "ratings": [
                    {
                        "id": "r-codex-oauth",
                        "source": "benchmark",
                        "task_type": "implement",
                        "agent": "codex",
                        "family": "openai",
                        "group": "grp-codex",
                        "model": "gpt-5.4",
                        "effort": "high",
                        "priority": 1,
                    }
                ],
                "groups": {"grp-codex": ["openai"]},
                "group_members": {},
            })
            _write_json(cfg_dir / "lanes.json", {
                "stages": [{"name": "implement", "placement_constraint": "local"}],
                "lanes": [
                    {
                        "id": "local_oauth_conflict_direct",
                        "agent": "codex",
                        "orca_agent": "opencode",
                        "key": "oauth",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": ["selector_not_found"],
                        "probe": "orca orchestration worker-start --help",
                    },
                    {
                        "id": "local_oauth_conflict_via_agents",
                        "agent": "codex",
                        "key": "oauth",
                        "placement": "local",
                        "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": ["selector_not_found"],
                        "probe": "orca orchestration worker-start --help",
                    },
                ],
            })
            _write_json(cfg_dir / "local-exec.json", {
                "repos": {"owner/demo": str(repo_dir)},
                "repo_selectors": {"owner/demo": "id:proj_demo_1"},
                "agents": {"codex": "opencode"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            })

            def forbid_runner(argv, **_kw):
                raise AssertionError(f"subprocess must not run on invalid_lanes_config: {argv}")

            for idx, lane_id in enumerate(("local_oauth_conflict_direct", "local_oauth_conflict_via_agents"), start=1):
                with self.subTest(lane_id=lane_id):
                    ledger = Ledger(str(root / f"state-{idx}"))
                    dispatch_in = {
                        "node_id": f"n-oauth-bad-{idx}",
                        "task_id": f"t-oauth-bad-{idx}",
                        "attempt_id": 1,
                        "lane": lane_id,
                        "agent": "codex",
                        "model": "gpt-5.4",
                        "effort": "high",
                        "account_handle": "acct-a1b2c3",
                        "target_repo_key": "owner/demo",
                        "base_sha": base_sha,
                        "owned_files": ["README.md"],
                        "spec_text": "Implement change",
                        "node_type": "implement",
                        "family": "openai",
                        "fence": 1,
                        "rules_digest": rules_digest,
                    }
                    res = exec_local.execute_local(
                        dispatch_in, ledger=ledger, runner=forbid_runner, config_dir=cfg_dir, now=1700000000.0,
                    )
                    self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "invalid_lanes_config"))

    def test_worktree_create_invalid_output_cleans_up_valid_id_local_split_remote(self) -> None:
        # Unit check on extract_worktree_id_best_effort.
        missing_path_local = json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL}}})
        bad_path_local = json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": "relative/path"}}})
        self.assertIsNone(orca_probe.parse_worktree_create_result(missing_path_local))
        self.assertEqual(orca_probe.extract_worktree_id_best_effort(missing_path_local), _WT_ID_LOCAL)
        self.assertEqual(orca_probe.extract_worktree_id_best_effort(bad_path_local), _WT_ID_LOCAL)
        self.assertIsNone(orca_probe.extract_worktree_id_best_effort(json.dumps({"ok": False, "result": {"worktree": {"id": _WT_ID_LOCAL}}})))
        self.assertIsNone(orca_probe.extract_worktree_id_best_effort(json.dumps({"ok": True, "result": {"worktree": {"id": "proj::/tmp/../escape"}}})))

        # 1) Local execute_local path
        with tempfile.TemporaryDirectory(prefix="i606-r4-wt-local-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir, state_dir, _repo_dir, base_sha, rules_digest = LocalOpencodeWorkerTests()._setup_local_env(root)
            ledger = Ledger(str(state_dir))
            calls: list[list[str]] = []

            def local_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[0] == "git":
                    return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                    return (0, orca_probe.build_fake_worker_start_help(), "")
                if cmd[:3] == ["orca", "repo", "list"]:
                    return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1"}]), "")
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, missing_path_local, "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    raise AssertionError("worker-start must not run on invalid worktree create output")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            sat_ok = {"ok": True, "saturated": False, "reason": None, "active_workers": 0, "external_procs": 0,
                      "state": "enough", "max_active_workers": 2, "max_external_procs": 12}
            dispatch_in = {
                "node_id": "n-wt-inv-1",
                "task_id": "t-wt-inv-1",
                "attempt_id": 1,
                "lane": "local_opencode_bob",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account_handle": "bob",
                "target_repo_key": "owner/demo",
                "base_sha": base_sha,
                "owned_files": ["README.md"],
                "spec_text": "Implement change",
                "node_type": "implement",
                "family": "openai",
                "fence": 1,
                "rules_digest": rules_digest,
            }
            with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                res = exec_local.execute_local(
                    dispatch_in, ledger=ledger, runner=local_runner, config_dir=cfg_dir, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "worktree_create_invalid_output"))
            rm_calls = [c for c in calls if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(
                rm_calls,
                [["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{_WT_ID_LOCAL}", "--force", "--delete-branch"]],
            )

        # 2) Split worker path
        with tempfile.TemporaryDirectory(prefix="i606-r4-wt-split-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = SplitWorkerOpencodeTests()._setup_split_env(root)
            state_root = root / "state"
            state_root.mkdir(mode=0o700)
            brief = f"Repo: owner/demo\nBase commit: {_BASE_SHA}\n# Goal\nSplit task\n"
            node = {"repo": "owner/demo", "data_level": "normal"}
            decision = {
                "placement": "local",
                "lane_id": "local_opencode_split",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
            }
            split_calls: list[list[str]] = []

            def split_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                split_calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, missing_path_local, "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    raise AssertionError("split worker-start must not run on invalid worktree create output")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            src = split_worker.worker_reply_source(
                state_root, config_dir=cfg_dir, runner=split_runner, timeout_s=30.0, poll_s=0.0,
                clock=lambda: 100.0, sleep=lambda _s: None,
            )
            with patch.object(split_worker, "_derive_split_data_level", return_value=("normal", {"repos": {}})):
                with self.assertRaises(split_worker.SplitRefused) as ctx:
                    src(brief, node, decision)
            self.assertEqual(ctx.exception.kind, "worktree_create_invalid_output")
            rm_calls = [c for c in split_calls if c[:3] == ["orca", "worktree", "rm"]]
            self.assertEqual(
                rm_calls,
                [["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{_WT_ID_LOCAL}", "--force", "--delete-branch"]],
            )

        # 3) Remote-A path
        with tempfile.TemporaryDirectory(prefix="i606-r4-wt-remote-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            rem_helper = RemoteAOpencodeTests()
            cfg_dir = rem_helper._setup_remote_env(root, orca_agents=["opencode"])
            ledger = Ledger(str(root / "state"))
            dispatch = rem_helper._make_remote_dispatch()
            missing_path_remote = json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_REMOTE}}})
            rem_calls: list[list[str]] = []

            def rem_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                rem_calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return exec_local.CommandResult(0, missing_path_remote, "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                raise AssertionError(f"unexpected remote argv: {cmd}")

            with (
                patch.object(remote_dispatch, "_remote_placement_policy_error", return_value=(None, (("org-x/repo-y", False),))),
                patch.object(remote_dispatch, "_resolve_remote_base_and_rules", return_value=(dispatch, _BASE_SHA, "a" * 64, None)),
                patch.object(remote_dispatch, "_recheck_remote_egress_policy", side_effect=lambda *a, backend_check=None, **kw: backend_check() if backend_check else None),
            ):
                res = remote_dispatch.execute_remote(
                    dispatch, placement="remote-a", ledger=ledger, config_dir=cfg_dir, runner=rem_runner, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "worktree_create_invalid_output"))
            self.assertEqual(
                [c[:3] for c in rem_calls],
                [["orca", "worktree", "create"], ["orca", "worktree", "rm"]],
            )
            self.assertEqual(
                rem_calls[1],
                ["orca", "worktree", "rm", "--environment", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}", "--force", "--delete-branch"],
            )

    def test_precreated_worktree_registry_preserved_on_rm_failure_and_cleared_on_retry(self) -> None:
        # Unit checks on is_worktree_rm_confirmed.
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(0, '{"ok": true}', ""))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(0, '{"ok": false, "error": {"code": "busy"}}', ""))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, "", "transient daemon error"))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, "", "bash: orca: command not found"))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(None, "", "", "timeout"))
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, "", "Error: worktree not found"))
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, '{"ok": false, "error": {"code": "worktree_not_found"}}', ""))

        # 1) Local review report: rm fails (rc=1) -> preserved; timeout -> preserved; retry (rc=0) -> cleared.
        with tempfile.TemporaryDirectory(prefix="i606-r4-rm-local-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir, _state_dir, _repo_dir, base_sha, rules_digest = LocalOpencodeWorkerTests()._setup_local_env(root)
            sat_ok = {"ok": True, "saturated": False, "reason": None, "active_workers": 0, "external_procs": 0,
                      "state": "enough", "max_active_workers": 2, "max_external_procs": 12}

            for mode in ("nonzero", "timeout"):
                with self.subTest(local_rm_failure=mode):
                    st_dir = root / f"state-local-{mode}"
                    ledger = Ledger(str(st_dir))
                    wt_dir = root / f"wt-{mode}"
                    wt_dir.mkdir()
                    wt_id = f"proj_demo_1::{wt_dir}"
                    did = f"ctx_rmloc_{mode}"

                    def make_runner(rm_behavior: str):
                        def _run(argv, *, cwd=None, env=None, timeout=None):
                            cmd = list(argv)
                            if cmd[0] == "git":
                                return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                            if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                                return (0, orca_probe.build_fake_worker_start_help(), "")
                            if cmd[:3] == ["orca", "repo", "list"]:
                                return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1"}]), "")
                            if cmd[:3] == ["orca", "worktree", "create"]:
                                return (0, json.dumps({"ok": True, "result": {"worktree": {"id": wt_id, "path": str(wt_dir)}}}), "")
                            if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                                return (0, orca_probe.format_receipt_line(
                                    did, agent="opencode", model="gpt-5.4", workspace=wt_id, terminal="term_1",
                                ) + "\n", "")
                            if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                                return (0, json.dumps({"ok": True}), "")
                            if cmd[:3] == ["orca", "worktree", "rm"]:
                                if rm_behavior == "nonzero":
                                    return (1, "", "daemon busy")
                                if rm_behavior == "timeout":
                                    raise subprocess.TimeoutExpired(cmd, 15.0)
                                return (0, json.dumps({"ok": True}), "")
                            return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")
                        return _run

                    dispatch_in = {
                        "node_id": f"n-rm-{mode}",
                        "task_id": f"t-rm-{mode}",
                        "attempt_id": 1,
                        "lane": "local_opencode_bob",
                        "agent": "codex",
                        "model": "gpt-5.4",
                        "effort": "high",
                        "account_handle": "bob",
                        "target_repo_key": "owner/demo",
                        "base_sha": base_sha,
                        "owned_files": [],
                        "spec_text": "Review change",
                        "node_type": "review",
                        "family": "openai",
                        "fence": 1,
                        "rules_digest": rules_digest,
                    }
                    with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                        sub_res = exec_local.execute_local(
                            dispatch_in, ledger=ledger, runner=make_runner("ok"), config_dir=cfg_dir, now=1700000000.0,
                        )
                    self.assertEqual(sub_res.status, "submitted")
                    self.assertEqual(orca_probe.load_precreated_worktree(str(st_dir), "local", did), wt_id)

                    rep = exec_local.record_worker_report(
                        sub_res,
                        {"dispatch_id": did, "exit_code": 0},
                        ledger=ledger,
                        runner=make_runner(mode),
                        config_dir=cfg_dir,
                        now=1700000100.0,
                    )
                    self.assertEqual((rep.status, rep.release_status), ("completed", "released"))
                    # Registry record MUST remain intact after failed/timed-out worktree rm.
                    self.assertEqual(orca_probe.load_precreated_worktree(str(st_dir), "local", did), wt_id)

        # 2) Remote-A release + cli._stop_node: rm fails (rc=1 / timeout) -> preserved; retry (rc=0) -> cleared.
        with tempfile.TemporaryDirectory(prefix="i606-r4-rm-remote-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            rem_helper = RemoteAOpencodeTests()
            cfg_dir = rem_helper._setup_remote_env(root, orca_agents=["opencode"])
            orca_cfg, cfg_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg_err)
            assert orca_cfg is not None

            st_dir = root / "state-rem"
            ledger = Ledger(str(st_dir))
            did = "ctx_remrm001"
            orca_probe.register_precreated_worktree(str(st_dir), "remote-host", did, _WT_ID_REMOTE)
            sub_ev = {
                "type": "submit",
                "node": "n-remrm-1",
                "graph": "t-remrm-1",
                "feature": "t-remrm-1",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote-opencode",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "sample_ref": did,
                "branch": "workro/t-remrm-1",
                "reason": orca_remote.format_environment_binding("remote-host", attempt_id=1),
                "state": "submitted",
                "status": "submitted",
                "timestamp": 1700000000.0,
            }
            ledger.append(sub_ev)
            exec_res = exec_local.ExecutionResult(
                status="submitted",
                submitted=True,
                retryable=False,
                slot_kept=True,
                lane="codex-remote-opencode",
                node_id="n-remrm-1",
                task_id="t-remrm-1",
                attempt_id=1,
                node_type="implement",
                agent="codex",
                model="gpt-5.4",
                effort="high",
                account_handle="bob",
                family="openai",
                fence=1,
                dispatch_id=did,
                branch="workro/t-remrm-1",
            )

            # Release where worktree rm fails with rc=1 -> record PRESERVED.
            def rm_fail_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                    return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return exec_local.CommandResult(1, "", "remote host unreachable")
                raise AssertionError(f"unexpected argv: {cmd}")

            rel = orca_remote_exec._release_orca_worker(
                orca_cfg, exec_res, did, eff_placement="remote-a", ledger=ledger,
                runner=rm_fail_runner, rec_ts=1700000100.0, config_dir=cfg_dir,
            )
            self.assertEqual(rel["status"], "released")
            self.assertEqual(orca_probe.load_precreated_worktree(str(st_dir), "remote-host", did), _WT_ID_REMOTE)

            # Retry via cli._stop_node with timeout -> STILL PRESERVED; then retry with rc=0 -> CLEARED.
            fake_ctx = {
                "events": ledger.read_events(),
                "state": {"active": True, "attempt": 1, "fence": 1},
                "node": {"id": "n-remrm-1"},
                "task_id": "t-remrm-1",
            }
            fake_inflight = [{
                "node": "n-remrm-1", "attempt": 1, "fence": 1, "sample_ref": did, "resolved_placement": "remote-a",
            }]

            def stop_timeout_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    raise subprocess.TimeoutExpired(cmd, 15.0)
                return exec_local.CommandResult(0, json.dumps({"ok": True}), "")

            def stop_ok_runner(argv, *, cwd=None, env=None, timeout=None):
                return exec_local.CommandResult(0, json.dumps({"ok": True}), "")

            with (
                patch("workro.dispatch.load_node_state", return_value=(fake_ctx, None)),
                patch("workro.dispatch._resolve_inflight_entries", return_value=(fake_inflight, set())),
                patch("workro.dispatch.unresolved_write_ahead", return_value=False),
                patch("workro.cursor_cloud.has_inflight_claim", return_value=False),
                patch.object(remote_dispatch, "reconcile_released_orca_failures", return_value=0),
                patch.object(cli, "_release_verified_stopped", return_value=(0, {"dispatch_id": did, "reason": "operator_stopped"})),
            ):
                code1, payload1 = cli._stop_node(
                    ledger, "n-remrm-1", "operator_stop", runner=stop_timeout_runner, config_dir=cfg_dir,
                )
                self.assertEqual(code1, 0, payload1)
                self.assertEqual(orca_probe.load_precreated_worktree(str(st_dir), "remote-host", did), _WT_ID_REMOTE)

                code2, payload2 = cli._stop_node(
                    ledger, "n-remrm-1", "operator_stop", runner=stop_ok_runner, config_dir=cfg_dir,
                )
                self.assertEqual(code2, 0, payload2)
                self.assertIsNone(orca_probe.load_precreated_worktree(str(st_dir), "remote-host", did))

    def test_precreated_worktree_registry_symlink_and_poisoned_json_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-r4-reg-sec-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            outside = root / "outside"
            outside.mkdir()
            sentinel = outside / "sentinel.txt"
            sentinel.write_text("DO_NOT_OVERWRITE\n", encoding="utf-8")

            # 1) Symlinked orca-worktrees directory is rejected by both register and load.
            state_sym_dir = root / "state-sym-dir"
            state_sym_dir.mkdir(mode=0o700)
            os.symlink(str(outside), str(state_sym_dir / "orca-worktrees"))
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_sym_dir), "local", "ctx_symdir1", _WT_ID_LOCAL))
            self.assertIsNone(orca_probe.load_precreated_worktree(str(state_sym_dir), "local", "ctx_symdir1"))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE\n")

            # 2) Symlinked destination record file is rejected and sentinel target is untouched.
            state_sym_file = root / "state-sym-file"
            state_sym_file.mkdir(mode=0o700)
            dest_path = orca_probe._precreated_worktree_record_path(str(state_sym_file), "local", "ctx_symfile1")
            assert dest_path is not None
            Path(dest_path).parent.mkdir(mode=0o700, exist_ok=True)
            os.symlink(str(sentinel), dest_path)
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_sym_file), "local", "ctx_symfile1", _WT_ID_LOCAL))
            self.assertIsNone(orca_probe.load_precreated_worktree(str(state_sym_file), "local", "ctx_symfile1"))
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE\n")

            # 3) Poisoned JSON records fail closed on load_precreated_worktree.
            state_poison = root / "state-poison"
            state_poison.mkdir(mode=0o700)
            did = "ctx_poison1"
            poison_path = orca_probe._precreated_worktree_record_path(str(state_poison), "local", did)
            assert poison_path is not None
            Path(poison_path).parent.mkdir(mode=0o700, exist_ok=True)

            poisoned_payloads = (
                "{not valid json",
                json.dumps(["not", "a", "dict"]),
                json.dumps({"environment": "remote-host", "dispatch_id": did, "worktree_id": _WT_ID_LOCAL}),
                json.dumps({"environment": "local", "dispatch_id": "ctx_other", "worktree_id": _WT_ID_LOCAL}),
                json.dumps({"environment": "local", "dispatch_id": did, "worktree_id": "proj::/tmp/../escape"}),
                json.dumps({"environment": "local", "dispatch_id": did, "worktree_id": "-leading-dash"}),
                json.dumps({"environment": "local", "dispatch_id": did, "worktree_id": "proj::/tmp/wt\x00nul"}),
                json.dumps({"environment": "local", "dispatch_id": did, "worktree_id": _WT_ID_LOCAL, "pad": "x" * 9000}),
            )
            for idx, payload in enumerate(poisoned_payloads):
                with self.subTest(poison_idx=idx):
                    Path(poison_path).write_text(payload, encoding="utf-8")
                    self.assertIsNone(orca_probe.load_precreated_worktree(str(state_poison), "local", did))

            # 4) Invalid inputs to register_precreated_worktree fail closed.
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_poison), "local", did, "proj::/tmp/../escape"))
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_poison), "local", did, "-flag"))
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_poison), "bad..env", did, _WT_ID_LOCAL))
            self.assertFalse(orca_probe.register_precreated_worktree(str(state_poison), "local", "bad id", _WT_ID_LOCAL))

    def test_is_worktree_rm_confirmed_rejects_generic_enoent_and_accepts_worktree_not_found(self) -> None:
        # Generic ENOENT / generic not_found MUST return False (preserve registry!).
        enoent_payload = json.dumps({"ok": False, "error": {"code": "ENOENT", "message": "spawn git ENOENT"}})
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, enoent_payload, ""))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, "", enoent_payload))
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, "", "spawn git ENOENT"))
        self.assertFalse(
            orca_probe.is_worktree_rm_confirmed(
                1, json.dumps({"ok": False, "error": {"code": "not_found", "message": "Not found"}}), ""
            )
        )
        self.assertFalse(orca_probe.is_worktree_rm_confirmed(1, "", "Error: resource not found"))

        # Worktree-specific absence codes and phrases MUST return True (clear registry!).
        wt_not_found_payload = json.dumps({
            "ok": False,
            "error": {"code": "worktree_not_found", "message": "Worktree not found"},
        })
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, wt_not_found_payload, ""))
        self.assertTrue(
            orca_probe.is_worktree_rm_confirmed(
                1, json.dumps({"ok": False, "error": {"code": "selector_not_found", "message": "Unknown worktree"}}), ""
            )
        )
        self.assertTrue(
            orca_probe.is_worktree_rm_confirmed(
                1, json.dumps({"ok": False, "error": {"code": "not_found", "message": "Worktree does not exist"}}), ""
            )
        )
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, "", "worktree is already removed"))
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, "", "no such worktree"))
        self.assertTrue(orca_probe.is_worktree_rm_confirmed(1, "", "unknown worktree"))

        # End-to-end registry check: ENOENT preserves registry, worktree_not_found clears it.
        with tempfile.TemporaryDirectory(prefix="i606-r5-enoent-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            rem_helper = RemoteAOpencodeTests()
            cfg_dir = rem_helper._setup_remote_env(root, orca_agents=["opencode"])
            orca_cfg, cfg_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg_err)
            assert orca_cfg is not None

            st_dir = root / "state-enoent"
            ledger = Ledger(str(st_dir))
            did = "ctx_r5enoent1"
            orca_probe.register_precreated_worktree(str(st_dir), "remote-host", did, _WT_ID_REMOTE)
            ledger.append({
                "type": "submit",
                "node": "n-r5-enoent",
                "graph": "t-r5-enoent",
                "feature": "t-r5-enoent",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote-opencode",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "sample_ref": did,
                "branch": "workro/t-r5-enoent",
                "reason": orca_remote.format_environment_binding("remote-host", attempt_id=1),
                "state": "submitted",
                "status": "submitted",
                "timestamp": 1700000000.0,
            })
            exec_res = exec_local.ExecutionResult(
                status="submitted",
                submitted=True,
                retryable=False,
                slot_kept=True,
                lane="codex-remote-opencode",
                node_id="n-r5-enoent",
                task_id="t-r5-enoent",
                attempt_id=1,
                node_type="implement",
                agent="codex",
                model="gpt-5.4",
                effort="high",
                account_handle="bob",
                family="openai",
                fence=1,
                dispatch_id=did,
                branch="workro/t-r5-enoent",
            )

            def make_rm_runner(rm_stdout: str):
                def _run(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                        return exec_local.CommandResult(0, json.dumps({"ok": True}), "")
                    if cmd[:3] == ["orca", "worktree", "rm"]:
                        return exec_local.CommandResult(1, rm_stdout, "")
                    raise AssertionError(f"unexpected argv: {cmd}")
                return _run

            rel1 = orca_remote_exec._release_orca_worker(
                orca_cfg, exec_res, did, eff_placement="remote-a", ledger=ledger,
                runner=make_rm_runner(enoent_payload), rec_ts=1700000100.0, config_dir=cfg_dir,
            )
            self.assertEqual(rel1["status"], "released")
            self.assertEqual(orca_probe.load_precreated_worktree(str(st_dir), "remote-host", did), _WT_ID_REMOTE)

            rel2 = orca_remote_exec._release_orca_worker(
                orca_cfg, exec_res, did, eff_placement="remote-a", ledger=ledger,
                runner=make_rm_runner(wt_not_found_payload), rec_ts=1700000200.0, config_dir=cfg_dir,
            )
            self.assertEqual(rel2["status"], "released")
            self.assertIsNone(orca_probe.load_precreated_worktree(str(st_dir), "remote-host", did))

    def test_worktree_create_nonzero_rc_with_valid_id_triggers_best_effort_rm(self) -> None:
        valid_local_stdout = json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}}})
        valid_remote_stdout = json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_REMOTE, "path": _WT_PATH_REMOTE}}})

        # 1) Local execute_local path
        with tempfile.TemporaryDirectory(prefix="i606-r5-nz-local-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir, state_dir, _repo_dir, base_sha, rules_digest = LocalOpencodeWorkerTests()._setup_local_env(root)
            ledger = Ledger(str(state_dir))
            calls: list[list[str]] = []

            def local_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                calls.append(cmd)
                if cmd[0] == "git":
                    return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if cmd[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                    return (0, orca_probe.build_fake_worker_start_help(), "")
                if cmd[:3] == ["orca", "repo", "list"]:
                    return (0, orca_probe.build_fake_repo_list_json([{"id": "proj_demo_1"}]), "")
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (1, valid_local_stdout, "post-create hook failed")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    raise AssertionError("worker-start must not run on worktree create rc=1")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            sat_ok = {"ok": True, "saturated": False, "reason": None, "active_workers": 0, "external_procs": 0,
                      "state": "enough", "max_active_workers": 2, "max_external_procs": 12}
            dispatch_in = {
                "node_id": "n-wt-nz-1",
                "task_id": "t-wt-nz-1",
                "attempt_id": 1,
                "lane": "local_opencode_bob",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account_handle": "bob",
                "target_repo_key": "owner/demo",
                "base_sha": base_sha,
                "owned_files": ["README.md"],
                "spec_text": "Implement change",
                "node_type": "implement",
                "family": "openai",
                "fence": 1,
                "rules_digest": rules_digest,
            }
            with patch.object(exec_local, "check_local_saturation", return_value=sat_ok):
                res = exec_local.execute_local(
                    dispatch_in, ledger=ledger, runner=local_runner, config_dir=cfg_dir, now=1700000000.0,
                )
            self.assertEqual((res.status, res.submitted, res.reason), ("before_submit_point", False, "worktree_create_failed"))
            self.assertEqual(
                [c for c in calls if c[:3] == ["orca", "worktree", "rm"]],
                [["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{_WT_ID_LOCAL}", "--force", "--delete-branch"]],
            )

        # 2) Split worker path
        with tempfile.TemporaryDirectory(prefix="i606-r5-nz-split-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = SplitWorkerOpencodeTests()._setup_split_env(root)
            state_root = root / "state"
            state_root.mkdir(mode=0o700)
            brief = f"Repo: owner/demo\nBase commit: {_BASE_SHA}\n# Goal\nSplit task\n"
            node = {"repo": "owner/demo", "data_level": "normal"}
            decision = {
                "placement": "local",
                "lane_id": "local_opencode_split",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
            }
            split_calls: list[list[str]] = []

            def split_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                split_calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (1, valid_local_stdout, "post-create hook failed")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    raise AssertionError("split worker-start must not run on worktree create rc=1")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            src = split_worker.worker_reply_source(
                state_root, config_dir=cfg_dir, runner=split_runner, timeout_s=30.0, poll_s=0.0,
                clock=lambda: 100.0, sleep=lambda _s: None,
            )
            with patch.object(split_worker, "_derive_split_data_level", return_value=("normal", {"repos": {}})):
                with self.assertRaises(split_worker.SplitRefused) as ctx:
                    src(brief, node, decision)
            self.assertEqual(ctx.exception.kind, "split_worktree_create_failed")
            self.assertEqual(
                [c for c in split_calls if c[:3] == ["orca", "worktree", "rm"]],
                [["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{_WT_ID_LOCAL}", "--force", "--delete-branch"]],
            )

        # 3) Remote-A precreate_remote_worktree path
        with tempfile.TemporaryDirectory(prefix="i606-r5-nz-remote-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            rem_helper = RemoteAOpencodeTests()
            cfg_dir = rem_helper._setup_remote_env(root, orca_agents=["opencode"])
            orca_cfg, cfg_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir)
            self.assertIsNone(cfg_err)
            assert orca_cfg is not None
            rem_calls: list[list[str]] = []

            def fake_spawn(argv, **_kw):
                cmd = list(argv)
                rem_calls.append(cmd)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (1, valid_remote_stdout, "post-create hook failed", None)
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    return (0, json.dumps({"ok": True}), "", None)
                raise AssertionError(f"unexpected argv: {cmd}")

            wt_id, wt_err = orca_remote.precreate_remote_worktree(
                orca_cfg,
                repo_key="org-x/repo-y",
                task_id="t-nz-rem",
                node_id="n-nz-rem",
                attempt_id=1,
                base_sha=_BASE_SHA,
                spawn_fn=fake_spawn,
                runner=None,
                timeout_s=30.0,
                deadline=None,
                monotonic=lambda: 0.0,
                pre_spawn_gate=None,
            )
            self.assertEqual((wt_id, wt_err), (None, "orca_worktree_create_failed"))
            self.assertEqual(
                rem_calls[1:],
                [["orca", "worktree", "rm", "--environment", "remote-host", "--worktree", f"id:{_WT_ID_REMOTE}", "--force", "--delete-branch"]],
            )

    def test_split_worker_recover_existing_retries_unremoved_worktree_when_finished(self) -> None:
        with tempfile.TemporaryDirectory(prefix="i606-r5-split-rec-") as raw_tmp:
            root = Path(os.path.realpath(raw_tmp))
            cfg_dir = SplitWorkerOpencodeTests()._setup_split_env(root)
            state_root = root / "state"
            state_root.mkdir(mode=0o700)
            brief = f"Repo: owner/demo\nBase commit: {_BASE_SHA}\n# Goal\nSplit recovery task\n"
            node = {"repo": "owner/demo", "data_level": "normal"}
            decision = {
                "placement": "local",
                "lane_id": "local_opencode_split",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "bob",
            }
            valid_plan = json.dumps({
                "tasks": [
                    {
                        "id": "n1",
                        "repo": "owner/demo",
                        "owned_files": ["a.py"],
                        "depends_on": [],
                        "acceptance": ["pytest"],
                        "spec": "do a",
                    }
                ]
            })

            rm_mode = {"mode": "fail"}
            rm_calls: list[list[str]] = []

            def split_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                if cmd[:3] == ["orca", "worktree", "create"]:
                    return (0, json.dumps({"ok": True, "result": {"worktree": {"id": _WT_ID_LOCAL, "path": _WT_PATH_LOCAL}}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-start"]:
                    spec_path = Path(cmd[cmd.index("--spec-file") + 1])
                    spec_txt = spec_path.read_text(encoding="utf-8")
                    reply_line = [ln for ln in spec_txt.splitlines() if ln.startswith("Write the plan JSON reply to:")][0]
                    reply_path = Path(reply_line.split(":", 1)[1].strip())
                    reply_path.write_text(valid_plan, encoding="utf-8")
                    return (0, orca_probe.format_receipt_line(
                        "ctx_split_rec1", agent="opencode", model="gpt-5.4", workspace=_WT_ID_LOCAL, terminal="term_sp_rec",
                    ) + "\n", "")
                if cmd[:3] == ["orca", "orchestration", "worker-show"]:
                    return (0, json.dumps({"ok": True, "result": {
                        "dispatchId": "ctx_split_rec1", "state": "succeeded", "stage": "settled", "liveness": "exited", "runId": "run_rec1",
                    }}), "")
                if cmd[:3] == ["orca", "orchestration", "inbox"]:
                    return (0, json.dumps({"ok": True, "result": {"messages": [{
                        "type": "worker_done",
                        "payload": {"dispatchId": "ctx_split_rec1", "taskId": "t_rec1", "outcome": "succeeded"},
                    }]}}), "")
                if cmd[:3] == ["orca", "orchestration", "worker-release"]:
                    return (0, json.dumps({"ok": True}), "")
                if cmd[:3] == ["orca", "worktree", "rm"]:
                    rm_calls.append(cmd)
                    if rm_mode["mode"] == "fail":
                        return (1, json.dumps({"ok": False, "error": {"code": "ENOENT", "message": "spawn git ENOENT"}}), "")
                    return (0, json.dumps({"ok": True}), "")
                return (0, json.dumps({"ok": True, "result": {"workers": []}}), "")

            src = split_worker.worker_reply_source(
                state_root, config_dir=cfg_dir, runner=split_runner, timeout_s=30.0, poll_s=0.0,
                clock=lambda: 100.0, sleep=lambda _s: None,
            )
            with patch.object(split_worker, "_derive_split_data_level", return_value=("normal", {"repos": {}})):
                reply = src(brief, node, decision)
            self.assertEqual(json.loads(reply)["tasks"][0]["id"], "n1")
            self.assertEqual(len(rm_calls), 1)

            state_files = list((state_root / "split-workers").glob("*/state.json"))
            self.assertEqual(len(state_files), 1)
            st_before = json.loads(state_files[0].read_text(encoding="utf-8"))
            self.assertEqual(st_before.get("status"), "finished")
            self.assertEqual(st_before.get("worktree_id"), _WT_ID_LOCAL)
            self.assertNotEqual(st_before.get("worktree_removed"), True)

            # recover_existing retries rm on finished state; succeeds -> marks worktree_removed = True.
            rm_mode["mode"] = "ok"
            rm_calls.clear()
            found, rec_reply = src.recover_existing(brief, node)
            self.assertTrue(found)
            self.assertEqual(rec_reply, reply)
            self.assertEqual(
                rm_calls,
                [["orca", "worktree", "rm", "--environment", "local", "--worktree", f"id:{_WT_ID_LOCAL}", "--force", "--delete-branch"]],
            )
            st_after = json.loads(state_files[0].read_text(encoding="utf-8"))
            self.assertIs(st_after.get("worktree_removed"), True)

            # Subsequent recover_existing sees worktree_removed is True and does NOT invoke worktree rm again.
            rm_calls.clear()
            found2, rec_reply2 = src.recover_existing(brief, node)
            self.assertTrue(found2)
            self.assertEqual(rec_reply2, reply)
            self.assertEqual(rm_calls, [])


if __name__ == "__main__":
    unittest.main()
