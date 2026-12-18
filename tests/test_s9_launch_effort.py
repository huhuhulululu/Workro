"""S9 launch effort: Orca worker-start carries the routed effort (offline, synthetic only)."""

from __future__ import annotations

import copy
import dataclasses
import json
import subprocess
import unittest
from pathlib import Path
from typing import Any, Dict, List

from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import mail_address
from tests._helpers_accept_exec import (
    DIFF_SHA256,
    E_BASE_SHA as BASE_SHA,
    E_TIP_SHA as TIP_SHA,
    SYNTH_PROJECT_ID,
    TEST_ROUTING_DOC,
    _make_fake_runner,
    fake_env,
    orca_lane,
    run_exec,
    write_routing,
)
from tests._helpers_remote_dispatch import (
    codex_remote_lanes,
    git_stdio_result,
    set_routing_ratings,
    write_repo_policy,
)
from workro import exec_local, orca_probe, orca_remote, remote_dispatch, rule_bundle
from workro.exec_local import LANE_AUDIT, LANE_IMPLEMENT
from workro.ledger import Ledger


def _routing_with(*ratings: Dict[str, Any]) -> Dict[str, Any]:
    doc = copy.deepcopy(TEST_ROUTING_DOC)
    doc["ratings"].extend(ratings)
    return doc


def _rating(rid: str, task_type: str, agent: str, family: str, model: str, effort: str) -> Dict[str, Any]:
    return {
        "id": rid, "source": "owner line", "task_type": task_type, "agent": agent,
        "family": family, "group": family, "model": model, "effort": effort, "priority": 5,
    }


def _worker_start_argv(runner: Any) -> List[str]:
    calls = [
        c for c in runner.calls
        if len(c["argv"]) >= 3 and c["argv"][2] == "worker-start" and "--help" not in c["argv"]
    ]
    assert len(calls) == 1, calls
    return list(calls[0]["argv"])


def _base_layout_argv(*, agent: str, model: str, spec_file: str) -> List[str]:
    """The worker-start argv exactly as the base commit built it (no --effort)."""
    return [
        "orca", "orchestration", "worker-start",
        "--environment", "local",
        "--worktree", "new-top-level",
        "--base-branch", BASE_SHA,
        "--repo", f"id:{SYNTH_PROJECT_ID}",
        "--agent", agent,
        "--model", model,
        "--spec-file", spec_file,
    ]


class TestA1LocalOrcaReviewCarriesRoutedEffort(unittest.TestCase):
    def test_a1_local_claude_review_high_effort_follows_model(self) -> None:
        with fake_env() as h:
            write_routing(h.config_dir, _routing_with(
                _rating("r-claude-fable", "review", "claude", "anthropic", "claude-fable-5-2", "high"),
            ))
            h.write_exec_config(agents={"claude": "claude"})
            runner = _make_fake_runner(h)
            res = run_exec(
                h, runner, LANE_AUDIT, now=1700000000.0, tip_sha=TIP_SHA, diff_sha256=DIFF_SHA256,
                agent="claude", model="claude-fable-5-2", family="anthropic", effort="high",
            )
            self.assertEqual(res.status, "submitted", res.reason)
            argv = _worker_start_argv(runner)
            i = argv.index("--model")
            self.assertEqual(argv[i + 1], "claude-fable-5-2")
            self.assertEqual(argv[i + 2:i + 4], ["--effort", "high"])
            self.assertEqual(argv.count("--effort"), 1)
            parsed, err = orca_probe.validate_worker_start_argv(argv)
            self.assertIsNone(err)
            assert parsed is not None
            self.assertEqual(parsed["--effort"], "high")


class TestA2RemoteOrcaCarriesRoutedEffort(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        bare_remote = self.root / "remote-origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(bare_remote)], check=True)
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": {
                "enabled": True,
                "command": "orca",
                "environment": "remote-a-env",
                "repo_selectors": {self.REPO: "id:proj-remote-a"},
                "agents": ["codex", "grok"],
                "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
                "poll_interval_s": 5,
                "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
            },
        }
        self.write_operator_configs(lanes=codex_remote_lanes(), local_exec=local_exec)
        write_repo_policy(self.config_dir, self.REPO, local_only=False, repo_class="normal")
        cfg_doc = json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))
        cfg_doc["gateway_prefix"] = "elfjo-magpie"
        (self.config_dir / "config.json").write_text(json.dumps(cfg_doc), encoding="utf-8")
        (self.config_dir / "keyallow-map.json").write_text(
            json.dumps({"lanes": {"codex": "codex", "grok": "grok"}}), encoding="utf-8",
        )
        set_routing_ratings(self.config_dir, [
            _rating("impl-codex-astra", "implement", "codex", "openai", "gpt-6.3-astra", "xhigh"),
        ])

    def test_a2_remote_codex_launch_model_xhigh_effort_follows_model(self) -> None:
        launch_model = "elfjo-magpie/codex/gpt-6.3-astra"
        rec = exec_local.DispatchRecord(
            node_id="n-s9-astra", task_id="t-s9-astra", attempt_id=1, lane="codex-remote",
            agent="codex", model="gpt-6.3-astra", effort="xhigh", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded spec for remote-a Orca worker", node_type="implement",
            family="openai", fence=1, rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )
        rec = dataclasses.replace(rec, launch_model=launch_model)
        orca_calls: List[List[str]] = []

        def fake_orca_runner(argv, **kwargs):
            if argv and argv[0] == "git":
                return git_stdio_result(argv, **kwargs)
            orca_calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_s9astra"}}), "")

        res = remote_dispatch.execute_remote(
            rec, placement="remote-a", ledger=Ledger(str(self.root / "state-s9")),
            config_dir=self.config_dir, runner=fake_orca_runner, now=1700001420.0,
        )
        self.assertEqual((res.status, res.submitted), ("submitted", True), res.reason)
        self.assertEqual(len(orca_calls), 1)
        argv = orca_calls[0]
        i = argv.index("--model")
        self.assertEqual(argv[i + 1], launch_model)
        self.assertEqual(argv[i + 2:i + 4], ["--effort", "xhigh"])
        self.assertEqual(argv.count("--effort"), 1)


class TestA3EncodedEffortArgvUnchanged(unittest.TestCase):
    def _run_lane(self, *, lane_id: str, agent: str, orca_agent: str, family: str,
                  model: str, launch_model: str, effort: str) -> None:
        with fake_env() as h:
            write_routing(h.config_dir, _routing_with(
                _rating(f"r-{lane_id}", "implement", agent, family, model, effort),
            ))
            h.write_lanes([orca_lane(lane_id, agent=agent, orca_agent=orca_agent)])
            runner = _make_fake_runner(h)
            res = run_exec(
                h, runner, now=1700000000.0, lane=lane_id, node_type="implement",
                agent=agent, model=model, family=family, effort=effort, launch_model=launch_model,
            )
            self.assertEqual(res.status, "submitted", res.reason)
            assert res.spec_file is not None
            argv = _worker_start_argv(runner)
            self.assertNotIn("--effort", argv)
            self.assertEqual(argv, _base_layout_argv(agent=orca_agent, model=launch_model, spec_file=res.spec_file))

    def test_a3_cursor_grok_xhigh_launch_model_unchanged(self) -> None:
        self._run_lane(lane_id="synth-cursor-local", agent="cursor", orca_agent="cursor", family="xai",
                       model="grok-4.7", launch_model="grok-4.7-xhigh", effort="xhigh")

    def test_a3_agy_gemini_high_launch_model_unchanged(self) -> None:
        self._run_lane(lane_id="synth-agy-local", agent="agy", orca_agent="antigravity", family="google",
                       model="gemini-4-neon", launch_model="gemini-4-neon-high", effort="high")


class TestA4NonCanonicalEffortRefused(unittest.TestCase):
    BAD_EFFORTS = ("max", "High", " high", "high ", "", "x-high", "minimal")

    def test_a4_builders_refuse_like_invalid_model(self) -> None:
        local_kw = dict(repo_selector=f"id:{SYNTH_PROJECT_ID}", agent="claude",
                        spec_file="/tmp/synthetic-spec.txt", base_sha=BASE_SHA)
        with self.assertRaises(ValueError) as model_ctx:
            orca_probe.build_worker_start_argv("orca", model="bad model", **local_kw)
        self.assertIn("invalid model", str(model_ctx.exception))
        remote_cfg, err = orca_remote.parse_orca_remote_config({
            "enabled": True, "command": "orca", "environment": "remote-a-env",
            "repo_selectors": {"example/synth-repo": "id:proj-remote-a"}, "agents": ["codex"],
            "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
            "poll_interval_s": 5,
            "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
        })
        self.assertIsNone(err)
        assert remote_cfg is not None
        for bad in self.BAD_EFFORTS:
            with self.subTest(effort=bad):
                with self.assertRaises(ValueError) as ctx:
                    orca_probe.build_worker_start_argv("orca", model="claude-fable-5-2", effort=bad, **local_kw)
                self.assertIn("invalid effort", str(ctx.exception))
                with self.assertRaises(ValueError) as rctx:
                    orca_remote.build_worker_start_argv(
                        remote_cfg, repo_key="example/synth-repo", agent="codex",
                        task_title="workro:t-s9:n-s9:a1", spec_file="/tmp/synthetic-spec.txt",
                        model="gpt-6.3-astra", effort=bad,
                    )
                self.assertIn("invalid effort", str(rctx.exception))
                good = orca_probe.build_worker_start_argv("orca", model="claude-fable-5-2", effort="high", **local_kw)
                forged = list(good)
                forged[forged.index("--effort") + 1] = bad
                self.assertEqual(orca_probe.validate_worker_start_argv(forged), (None, "invalid_arguments"))

    def test_a4_dispatch_with_bad_effort_refused_before_any_launch(self) -> None:
        for field, value in (("model", "bad model"), ("effort", "max"), ("effort", "High")):
            with self.subTest(field=field, value=value), fake_env() as h:
                runner = _make_fake_runner(h)
                res = run_exec(h, runner, now=1700000000.0, **{field: value})
                self.assertEqual(res.status, "rejected")
                self.assertIs(res.submitted, False)
                self.assertEqual(runner.calls, [])
                self.assertEqual(h.ledger.read_events(), [])


if __name__ == "__main__":
    unittest.main()
