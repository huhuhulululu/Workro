"""Acceptance tests for item 358 step A2 (reduced order): M1-M17."""
from __future__ import annotations

import copy
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
WORKRO_BIN = REPO_ROOT / "bin" / "workro"
SRC_DIR = REPO_ROOT / "src"
FAKE_AGY_DISPATCH = REPO_ROOT / "tests" / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"

from tests._helpers_cli_run import SSH_STUB  # noqa: E402
from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
from tests.replay_helpers import REPLAY_READINGS_MAP, load_replay_fixture  # noqa: E402
from workro import accept, cli, dispatch, exec_local, host_reservations, ledger, orca_probe, policy, remote_dispatch, route, slots, vm_adapter  # noqa: E402
from workro.readings import DEFAULT_PLACEMENT_EXEC_HOST  # noqa: E402

REPO_KEY = "org-s358/synth-repo"
PROJ_ID = "proj_s358_0001"
TIP_SHA = "b" * 40
DIFF_SHA = "c" * 64


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "note.txt").write_text("base\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Synthetic Rules\nFollow task scope.\n", encoding="utf-8")
    env = _git_env(repo_dir.parent)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()


FAKE_CAPACITY_SCRIPT = '''#!/bin/sh
now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
printf '实时余量（阈值 10%%，生成于 %s）\\n' "$now"
printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'
printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'
printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 实测/claude\\n'
'''

FAKE_ORCA_TEMPLATE = '''#!{python}
import json, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import orca_probe

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(orca_probe.build_fake_worker_start_help())
    raise SystemExit(0)
if args[:2] == ["repo", "list"]:
    print(orca_probe.build_fake_repo_list_json([{{"id": cfg["proj_id"], "path": cfg["repo_path"], "displayName": "synth-repo"}}]))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-list"]:
    print(json.dumps({{"ok": True, "result": {{"workers": []}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-release"]:
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-start"]:
    with Path({launch_log!r}).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")
    if "review_workspace" in cfg and "mode: read-only" in Path(args[args.index("--spec-file") + 1]).read_text():
        print(orca_probe.format_receipt_line("ctx_review", workspace=cfg["review_workspace"],
              agent=args[args.index("--agent") + 1], model=args[args.index("--model") + 1]))
        raise SystemExit(0)
    print(json.dumps({{"ok": False, "error": "REJECTED_PREFLIGHT"}}))
    raise SystemExit(17)
print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''

STOP_ON_LAUNCH_DISPATCH = """#!/bin/sh
echo "CALL" >> "${FAKE_LOG}"
for arg in "$@"; do
  echo "ARG=${arg}" >> "${FAKE_LOG}"
done
echo "stub_stop_after_remote_launch" >&2
exit 2
"""


class _S358Harness(unittest.TestCase):
    """Real bin/workro-run + bin/workro stack with fake launchers and real policy/route/dispatch."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s358-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare)], env=_git_env(self.tmp), check=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "push", "-q", self.bare.as_uri(), "HEAD:refs/heads/main"],
            env=_git_env(self.tmp),
            check=True,
        )
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.stub_bin = self.tmp / "bin"
        self.stub_bin.mkdir()
        self.scratch_tmp = self.tmp / "scratch-tmp"
        self.scratch_tmp.mkdir(mode=0o700)
        self.orca_log = self.tmp / "orca.log"
        self.orca_launch_log = self.tmp / "orca-launch.log"
        self.remote_launch_log = self.tmp / "remote-launch.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.cap_script = self.tmp / "fake_capacity.sh"
        self.fake_remote = self.tmp / "fake_remote_dispatch.sh"
        _write_exec(self.cap_script, FAKE_CAPACITY_SCRIPT)
        _write_exec(self.fake_remote, STOP_ON_LAUNCH_DISPATCH)
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Synthetic s358 task.\n", encoding="utf-8")
        self._write_base_configs()

    def _write_base_configs(self) -> None:
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
                {"id": "diag-codex", "source": "catalog/model-info.json#gpt-6.2-astra/high", "task_type": "diagnose", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]},
        }
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "plan"},
                {"id": "local-codex", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 2, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "plan"},
                {"id": "local-claude", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "plan"},
            ],
        }
        limits = {
            "freshness_s": {"value": 600, "source": "default-unsourced"},
            "placement_exec_host": {"value": dict(DEFAULT_PLACEMENT_EXEC_HOST), "source": "fixture"},
            "local_workers": {"value": [4, 4], "source": "default-unsourced"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 4}},
            "external_procs": {"value": 9999, "source": "default-unsourced"},
        }
        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_push_urls": {REPO_KEY: self.bare.as_uri()},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git", "local_non_repo": str(self.stub_bin / "orca")},
            "remote_dispatch": {
                "script": str(self.fake_remote),
                "host": "synth-host",
                "worktree": f"id:wt-1::{self.repo_dir}",
                "where": "cloud",
                "wait_timeout_s": 60,
            },
        }
        readings_map = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
        if isinstance(routing, dict) and "native_cloud_local_ban" not in routing:
            routing = {**routing, "native_cloud_local_ban": {"cursor": ["replay"]}}
        for name, doc in (
            ("routing.json", routing),
            ("lanes.json", lanes),
            ("limits.json", limits),
            ("readings-map.json", readings_map),
            ("local-exec.json", local_exec),
        ):
            (self.cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        self.orca_state.write_text(json.dumps({
            "proj_id": PROJ_ID,
            "repo_path": str(self.repo_dir),
        }), encoding="utf-8")
        _write_exec(
            self.stub_bin / "orca",
            FAKE_ORCA_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
                launch_log=str(self.orca_launch_log),
            ),
        )
        _write_exec(self.stub_bin / "ssh", SSH_STUB)

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.tmp)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["WORKRO_CAPACITY_SCRIPT"] = str(self.cap_script)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["FAKE_LOG"] = str(self.remote_launch_log)
        if extra:
            env.update(extra)
        return env

    def _clear_logs(self) -> None:
        for log_path in (self.orca_log, self.orca_launch_log, self.remote_launch_log):
            log_path.unlink(missing_ok=True)

    def _run_driver(self, extra_args: list[str], *, state_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
        sd = self.state_dir if state_dir is None else state_dir
        cmd = [
            sys.executable, "-B", str(DRIVER),
            "--repo", REPO_KEY,
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(sd),
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", "10",
            "--scope-check-off",
            *extra_args,
        ]
        return subprocess.run(cmd, env=self._env(), capture_output=True, text=True, check=False)

    def _run_workro(self, args: list[str], *, state_dir: Path | None = None) -> tuple[int, dict, str]:
        sd = self.state_dir if state_dir is None else state_dir
        cmd = [str(WORKRO_BIN), "--state-dir", str(sd), *args]
        proc = subprocess.run(cmd, env=self._env(), capture_output=True, text=True, check=False)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        payload = json.loads(lines[-1]) if lines else {}
        return proc.returncode, payload, proc.stderr

    def _events(self, state_dir: Path | None = None) -> list[dict]:
        sd = self.state_dir if state_dir is None else state_dir
        if not (sd / "ledger.jsonl").exists():
            return []
        return ledger.Ledger(str(sd)).read_events()

    def _launches(self) -> int:
        total = 0
        for log_path in (self.orca_launch_log, self.remote_launch_log):
            if log_path.exists():
                total += len([ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()])
        return total

    def _seed_claimed_node(
        self,
        node_id: str,
        *,
        kind: str = "implement",
        data_level: str = "normal",
        approval: str | None = "workro-run:r1",
        recorded_route: dict | None = None,
        writer_node: dict | None = None,
        review_role: str | None = None,
        repo: str = REPO_KEY,
        risk_tier: str = "small",
        state_dir: Path | None = None,
    ) -> Path:
        sd = self.state_dir if state_dir is None else state_dir
        ho: dict = {
            "item_ref": node_id,
            "repo": repo,
            "acceptance": ["true"],
            "handed_at": "2026-12-22T00:00:00Z",
            "kind": kind,
            "data_level": data_level,
            "base_sha": self.base_sha,
        }
        if kind != "review" or risk_tier != "small":
            ho["risk_tier"] = risk_tier
        if kind == "implement":
            ho["owned_files"] = ["note.txt"]
            ho["source"] = {"plan_sha256": "a" * 64, "approval": approval or "operator:manual"}
        if writer_node is not None:
            ho["writer_node"] = writer_node
        if review_role is not None:
            ho["review_role"] = review_role
        if kind == "diagnose":
            ho["stages"] = [{"name": "build"}]
        ho_file = self.tmp / f"{node_id}-ho.json"
        ho_file.write_text(json.dumps(ho), encoding="utf-8")
        rc, out, err = self._run_workro(["intake-handover", str(ho_file)], state_dir=sd)
        self.assertEqual(rc, 0, f"intake failed: {out} {err}")
        rc, out, err = self._run_workro(["plan", node_id], state_dir=sd)
        self.assertEqual(rc, 0, f"plan failed: {out} {err}")
        rc, out, err = self._run_workro(["next"], state_dir=sd)
        self.assertEqual(rc, 0, f"next failed: {out} {err}")
        self.assertEqual(out.get("node"), node_id, out)
        if recorded_route is not None:
            ledger.Ledger(str(sd)).append({
                "type": "route",
                "node": node_id,
                "timestamp": 1_700_000_000.0,
                "attempt": out["attempt"],
                "fence": out["fence"],
                "reason": "routed",
                "single_legal_candidate": False,
                **recorded_route,
            })
        spec_file = self.tmp / f"{node_id}-spec.txt"
        spec_file.write_text(f"Synthetic spec for {node_id}\n", encoding="utf-8")
        return spec_file

    def _setup_local_audit_lane(self) -> None:
        workspace = self.tmp / "review-workspace"
        workspace.mkdir()
        cfg = json.loads(self.orca_state.read_text(encoding="utf-8"))
        cfg["review_workspace"] = str(workspace)
        self.orca_state.write_text(json.dumps(cfg), encoding="utf-8")
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        if not any(ln.get("id") == "local_audit" for ln in lanes_doc["lanes"]):
            lanes_doc["lanes"].append({
                "id": "local_audit", "agent": "claude", "account_lane": "claude", "placement": "local",
                "priority": 4, "key": "direct", "status": "live",
                "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "plan",
            })
            lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")

    def _complete_local_review(self, sd: Path, node: str, tip: str, result: dict) -> None:
        self.assertEqual(len(self.orca_launch_log.read_text(encoding="utf-8").splitlines()), 1)
        verdict = Path(result["worktree_path"]) / "verdict.json"
        digest, _, error = accept.compute_diff_sha256(self.repo_dir, self.base_sha, tip)
        self.assertIsNone(error)
        verdict.write_text(json.dumps({"repo": REPO_KEY, "base": self.base_sha, "tip": tip,
                                       "diff_sha256": digest, "verdict": "approve"}), encoding="utf-8")
        report = self.tmp / "worker-done.json"
        report.write_text(json.dumps({"taskId": node, "dispatchId": result["dispatch_id"],
                                      "outcome": "succeeded", "reportPath": str(verdict)}), encoding="utf-8")
        rc, out, err = self._run_workro(["report", node, "--file", str(report)], state_dir=sd)
        self.assertEqual((rc, out.get("reported"), out.get("status")), (0, True, "completed"), f"{out} {err}")

    def _seed_completed_remote_writer(
        self,
        writer_id: str,
        *,
        sd: Path,
        run_id: str,
        risk_tier: str = "small",
        commit_tag: str = "remote writer commit",
    ) -> tuple[str, str]:
        """Create a real pushed writer commit and record its completed remote submit/receipt with feature == graph."""
        (self.repo_dir / "note.txt").write_text(f"{commit_tag}\n", encoding="utf-8")
        git_env = _git_env(self.tmp)
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "note.txt"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", commit_tag], env=git_env, check=True)
        writer_tip = subprocess.check_output(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], env=git_env, text=True,
        ).strip()
        branch = f"workro/{writer_id}"
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "push", "-q", self.bare.as_uri(), f"HEAD:refs/heads/{branch}"],
            env=git_env,
            check=True,
        )
        remote_route = {
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        }
        self._seed_claimed_node(
            writer_id, data_level="normal", approval=f"workro-run:{run_id}",
            recorded_route=remote_route, risk_tier=risk_tier, state_dir=sd,
        )
        ledger.Ledger(str(sd)).append_many([
            {
                "type": "submit", "node": writer_id, "graph": writer_id, "feature": writer_id,
                "node_type": "implement", "repo": REPO_KEY, "placement": "agy_cloud", "lane": "agy-cloud-codex",
                "agent": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted",
                "sample_ref": f"d-{writer_id}", "sha": self.base_sha, "branch": branch,
                "risk": risk_tier, "timestamp": 1_700_000_001.0,
            },
            {
                "type": "receipt", "node": writer_id, "graph": writer_id, "feature": writer_id,
                "node_type": "implement", "repo": REPO_KEY, "placement": "agy_cloud", "lane": "agy-cloud-codex",
                "agent": "codex", "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1",
                "family": "openai", "attempt": 1, "fence": 1, "status": "completed", "state": "completed",
                "reason": "ok", "exit_code": 0, "sample_ref": f"d-{writer_id}", "sha": self.base_sha,
                "commit": writer_tip, "branch": branch, "timestamp": 1_700_000_002.0,
            },
        ])
        return writer_tip, branch


class S358DataLevelTests(_S358Harness):
    """List M: M1 through M12."""

    def test_m1_phi_case_insensitive_in_either_table_stops(self) -> None:
        allow = {"local_only": False, "repo_class": "normal"}
        cases = (
            ("workro_repo_class_lower", {"local_only": False, "repo_class": "phi"}, allow),
            ("workro_repo_class_upper", {"local_only": False, "repo_class": "PHI"}, allow),
            ("workro_source_lower", {"local_only": False, "repo_class": "normal", "source": "phi"}, allow),
            ("workro_source_upper", {"local_only": False, "repo_class": "normal", "source": "PHI"}, allow),
            ("legacy_repo_class_lower", allow, {"local_only": False, "repo_class": "phi"}),
            ("legacy_repo_class_upper", allow, {"local_only": False, "repo_class": "PHI"}),
            ("legacy_source_lower", allow, {"local_only": False, "repo_class": "normal", "source": "phi"}),
            ("legacy_source_upper", allow, {"local_only": False, "repo_class": "normal", "source": "PHI"}),
        )
        for label, main_entry, leg_entry in cases:
            with self.subTest(case=label):
                self._clear_logs()
                sd = self.tmp / f"state-m1-{label}"
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry=main_entry, legacy_entry=leg_entry)
                if "source" in label:
                    phi_entry = main_entry if label.startswith("workro_") else leg_entry
                    self.assertFalse(policy._entry_explicitly_allows_egress(phi_entry))
                proc = self._run_driver(
                    ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
                     "--data-level", "normal", "--title", f"m1 {label}", "--run-id", f"m1-{label}"],
                    state_dir=sd,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("data_level_phi_no_model", proc.stderr)
                self.assertEqual(self._events(sd), [])
                self.assertEqual(self._launches(), 0)
                self.assertFalse(self.orca_log.exists())

    def test_m2_four_policy_problems_have_own_reasons(self) -> None:
        def make_missing() -> None:
            (self.cfg_dir / "repo-policy.json").unlink(missing_ok=True)

        def make_unreadable() -> None:
            (self.cfg_dir / "repo-policy.json").write_text("{corrupt", encoding="utf-8")

        def make_digest_invalid() -> None:
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
            doc = json.loads((self.cfg_dir / "repo-policy.json").read_text(encoding="utf-8"))
            doc["sha256"] = "0" * 64
            (self.cfg_dir / "repo-policy.json").write_text(json.dumps(doc), encoding="utf-8")

        def make_missing_entry() -> None:
            write_synthetic_repo_policy(self.cfg_dir, "org-s358/other-repo")

        cases = (
            ("missing", make_missing, "repo_policy_missing"),
            ("unreadable", make_unreadable, "repo_policy_unreadable"),
            ("digest_invalid", make_digest_invalid, "repo_policy_digest_invalid"),
            ("missing_entry", make_missing_entry, "repo_policy_missing_entry"),
        )
        for label, mutate, expected_reason in cases:
            with self.subTest(problem=label):
                self._clear_logs()
                mutate()
                sd = self.tmp / f"state-m2-{label}"
                proc = self._run_driver(
                    ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
                     "--data-level", "normal", "--title", f"m2 {label}", "--run-id", f"m2-{label}"],
                    state_dir=sd,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(expected_reason, proc.stderr)
                if label == "missing_entry":
                    self.assertIn(REPO_KEY, proc.stderr)
                    self.assertIn("entry", proc.stderr.lower())
                self.assertEqual(self._events(sd), [])
                self.assertEqual(self._launches(), 0)
                self.assertFalse(self.orca_log.exists())

        # Repo named only in the legacy table counts as registered (not missing_entry).
        legacy_doc = {"repos": {REPO_KEY: {"local_only": False, "repo_class": "normal"}}}
        repo_doc = {"version": 1, "repos": {}, "legacy_policy_path": "legacy-policy.json"}
        repo_doc["sha256"] = policy.policy_digest(repo_doc)
        (self.cfg_dir / "legacy-policy.json").write_text(json.dumps(legacy_doc), encoding="utf-8")
        (self.cfg_dir / "repo-policy.json").write_text(json.dumps(repo_doc), encoding="utf-8")
        merged, err_reason, _ = policy.load_repo_policy_checked(config_dir=self.cfg_dir)
        self.assertIsNone(err_reason)
        dec = policy.classify_repo_policy(REPO_KEY, merged)
        self.assertTrue(dec.ok)
        self.assertEqual(dec.policy_level, "local_only")

        # Standalone vs workro-run node in workro route (R7).
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        sd_driver = self.tmp / "state-m2-driver-node"
        sd_standalone = self.tmp / "state-m2-standalone-node"
        self._seed_claimed_node("drv-1", approval="workro-run:m2drv", state_dir=sd_driver)
        self._seed_claimed_node("st-1", approval="operator:manual", state_dir=sd_standalone)
        make_missing_entry()
        rc_d, out_d, _ = self._run_workro(["route", "drv-1"], state_dir=sd_driver)
        self.assertEqual((rc_d, out_d["reason"]), (1, "repo_policy_missing_entry"))
        rc_s, out_s, _ = self._run_workro(["route", "st-1"], state_dir=sd_standalone)
        self.assertEqual((rc_s, out_s["routed"], out_s["decision"]["placement"]), (0, True, "local"))
        make_digest_invalid()
        sd_st2 = self.tmp / "state-m2-standalone-digest"
        self._seed_claimed_node("st-2", approval="operator:manual", state_dir=sd_st2)
        rc_s2, out_s2, _ = self._run_workro(["route", "st-2"], state_dir=sd_st2)
        self.assertEqual((rc_s2, out_s2["reason"]), (1, "repo_policy_digest_invalid"))

        # workro-run node with a recorded remote route refuses dispatch when policy or entry is missing.
        remote_route = {
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        }
        for label, mutate, expected_reason in (
            ("missing", make_missing, "repo_policy_missing"),
            ("missing_entry", make_missing_entry, "repo_policy_missing_entry"),
        ):
            with self.subTest(driver_remote_dispatch=label):
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
                sd_dr = self.tmp / f"state-m2-dr-{label}"
                spec_dr = self._seed_claimed_node(f"dr-{label}", approval="workro-run:m2dr", recorded_route=remote_route, state_dir=sd_dr)
                mutate()
                self._clear_logs()
                rc_dr, out_dr, _ = self._run_workro(["dispatch", f"dr-{label}", "--spec-file", str(spec_dr)], state_dir=sd_dr)
                self.assertEqual((rc_dr, out_dr["dispatched"], out_dr["reason"]), (1, False, expected_reason))
                self.assertEqual(self._launches(), 0)

    def test_m3_recorded_local_route_then_policy_phi_stops_resume_and_direct_dispatch(self) -> None:
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "local-diag", "agent": "codex", "account_lane": "codex", "placement": "local",
            "priority": 3, "key": "direct", "status": "live", "entry": str(self.stub_bin / "orca"),
            "submit_point": "local_non_repo_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture", "source": "plan",
        })
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        local_route = {
            "placement": "local", "lane": "local-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        }
        sd_drv = self.tmp / "state-m3-driver"
        spec_drv = self._seed_claimed_node("m3run-impl", approval="workro-run:m3run", recorded_route=local_route, state_dir=sd_drv)
        sd_st = self.tmp / "state-m3-standalone"
        spec_st = self._seed_claimed_node("solo-1", approval="operator:manual", recorded_route=local_route, state_dir=sd_st)
        sd_diag = self.tmp / "state-m3-diagnose"
        diag_route = {
            "placement": "local", "lane": "local-diag", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "high", "account": "acct-a1", "family": "openai",
        }
        spec_diag = self._seed_claimed_node("diag-1", kind="diagnose", approval=None, recorded_route=diag_route, state_dir=sd_diag)

        # Flip policy to phi after local routes were already recorded.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "phi"})
        self._clear_logs()

        # 1. workro-run resume stops at its start.
        proc = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m3 resume", "--run-id", "m3run"],
            state_dir=sd_drv,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("data_level_phi_no_model", proc.stderr)
        self.assertEqual(self._launches(), 0)
        self.assertFalse(self.orca_log.exists())

        # 2. Direct workro dispatch on the workro-run node refuses with zero launches.
        rc_d, out_d, _ = self._run_workro(["dispatch", "m3run-impl", "--spec-file", str(spec_drv)], state_dir=sd_drv)
        self.assertEqual((rc_d, out_d["dispatched"], out_d["reason"]), (1, False, "data_level_phi_no_model"))
        self.assertEqual(self._launches(), 0)

        # 3. Direct workro dispatch on the standalone node refuses with zero launches.
        rc_s, out_s, _ = self._run_workro(["dispatch", "solo-1", "--spec-file", str(spec_st)], state_dir=sd_st)
        self.assertEqual((rc_s, out_s["dispatched"], out_s["reason"]), (1, False, "data_level_phi_no_model"))
        self.assertEqual(self._launches(), 0)

        # 4. Non-repo diagnose node keeps its repo for the dispatch check (R2).
        rc_g, out_g, _ = self._run_workro(["dispatch", "diag-1", "--spec-file", str(spec_diag)], state_dir=sd_diag)
        self.assertEqual((rc_g, out_g["dispatched"], out_g["reason"]), (1, False, "data_level_phi_no_model"))
        self.assertEqual(self._launches(), 0)

    def test_m4_recorded_remote_route_then_policy_local_only_refuses_on_resume(self) -> None:
        remote_route = {
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        }
        sd = self.tmp / "state-m4"
        spec = self._seed_claimed_node("m4run-impl", approval="workro-run:m4run", recorded_route=remote_route, state_dir=sd)

        # Tighten policy to local_only after the remote route was recorded.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        self._clear_logs()

        # Resume through workro-run reuses the recorded remote route and calls dispatch, which refuses.
        proc = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m4 resume", "--run-id", "m4run"],
            state_dir=sd,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("data_level_local_only", proc.stderr)
        self.assertEqual(self._launches(), 0)

        # Direct dispatch also refuses with zero launches.
        rc, out, _ = self._run_workro(["dispatch", "m4run-impl", "--spec-file", str(spec)], state_dir=sd)
        self.assertEqual((rc, out["dispatched"], out["reason"]), (1, False, "data_level_local_only"))
        self.assertEqual(self._launches(), 0)

    def test_retry_does_not_promote_defensive_handover_after_legacy_repair(self) -> None:
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        routing.pop("native_cloud_local_ban")
        claude = next(r for r in routing["ratings"] if r["agent"] == "claude")
        routing["ratings"] = [dict(claude, task_type="implement", effort="xhigh",
                                   source="catalog/model-info.json#claude-fable-5-2/xhigh")]
        routing_path.write_text(json.dumps(routing))
        (self.cfg_dir / "legacy-policy.json").write_text(json.dumps({"repos": {}}))
        args = ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
                "--title", "repair", "--est-lines", "20", "--data-level", "normal", "--run-id", "repair"]
        for extra in ([], ["--retry-failed"]):
            with self.subTest(retry=bool(extra)):
                proc = self._run_driver(args + extra)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(self._launches(), 0, proc.stderr)
                self.assertIn("native_cloud_local_ban", proc.stderr)
                handovers = [ev for ev in self._events() if ev["type"] == "handover"]
                self.assertEqual([ev["data_level"] for ev in handovers], ["local_only"])
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)

        # A fresh explicit local-only request under the repaired policy can launch.
        explicit = [("local_only" if arg == "normal" else arg) for arg in args]
        launched = self._run_driver(explicit, state_dir=self.tmp / "explicit")
        self.assertEqual(self._launches(), 1, launched.stderr)

    def test_m5_local_only_at_start_loosened_later_handover_holds(self) -> None:
        sd = self.tmp / "state-m5"
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        self._clear_logs()

        # Run starts under local_only policy; handover is written with local_only and routes to local.
        proc1 = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m5 start", "--run-id", "m5run"],
            state_dir=sd,
        )
        self.assertNotEqual(proc1.returncode, 0)  # stub orca stops after logging launch
        ho_evs = [ev for ev in self._events(sd) if ev.get("type") == "handover" and ev.get("node") == "m5run-impl"]
        self.assertEqual(len(ho_evs), 1)
        self.assertEqual(ho_evs[0]["data_level"], "local_only")
        rt_evs = [ev for ev in self._events(sd) if ev.get("type") == "route" and ev.get("node") == "m5run-impl"]
        self.assertEqual(rt_evs[-1]["placement"], "local")
        self.assertFalse(self.remote_launch_log.exists())

        # Now loosen policy back to normal and bring a fresh local lane online (while priority-0 agy_cloud is also live),
        # then resume WITHOUT release, with the claim still active and --retry-failed.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "local-codex-2", "agent": "codex", "account_lane": "codex", "placement": "local",
            "priority": 3, "key": "direct", "status": "live", "entry": "orca orchestration worker-start",
            "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture", "source": "plan",
        })
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        self._clear_logs()
        proc2 = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m5 resume", "--run-id", "m5run", "--retry-failed"],
            state_dir=sd,
        )
        self.assertNotEqual(proc2.returncode, 0)
        rt_after = [ev for ev in self._events(sd) if ev.get("type") == "route" and ev.get("node") == "m5run-impl"]
        self.assertGreater(len(rt_after), len(rt_evs), f"expected a new route event after loosening policy, stderr={proc2.stderr}")
        self.assertEqual(rt_after[-1]["placement"], "local", rt_after)
        self.assertTrue(all(ev["placement"] == "local" for ev in rt_after), rt_after)
        self.assertFalse(self.remote_launch_log.exists())

    def test_m6_resume_stricter_cli_stops_looser_cli_does_not_loosen(self) -> None:
        # 1. Existing run at normal, resumed with stricter CLI (local_only or phi) -> R5 named stop.
        sd_norm = self.tmp / "state-m6-norm"
        self._seed_claimed_node("m6norm-impl", data_level="normal", approval="workro-run:m6norm", state_dir=sd_norm)
        for stricter in ("local_only", "phi"):
            with self.subTest(resume_stricter=stricter):
                self._clear_logs()
                proc = self._run_driver(
                    ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
                     "--data-level", stricter, "--title", "m6 stricter", "--run-id", "m6norm"],
                    state_dir=sd_norm,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("resume_data_level_stricter_than_existing", proc.stderr)
                self.assertIn("start a new run", proc.stderr.lower())
                self.assertEqual(self._launches(), 0)
                self.assertFalse(self.orca_log.exists())

        # 2. Existing run at local_only (policy normal), resumed with looser --data-level normal -> not loosened.
        sd_lo = self.tmp / "state-m6-lo"
        self._seed_claimed_node("m6lo-impl", data_level="local_only", approval="workro-run:m6lo", state_dir=sd_lo)
        self._clear_logs()
        proc = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m6 looser", "--run-id", "m6lo"],
            state_dir=sd_lo,
        )
        self.assertNotIn("resume_data_level_stricter_than_existing", proc.stderr)
        rt_evs = [ev for ev in self._events(sd_lo) if ev.get("type") == "route" and ev.get("node") == "m6lo-impl"]
        self.assertTrue(rt_evs)
        self.assertEqual(rt_evs[-1]["placement"], "local")
        self.assertFalse(self.remote_launch_log.exists())

    def test_m7_batch_spec_looser_than_cli_not_loosened_including_vm_accept(self) -> None:
        # 1. Flat batch: CLI local_only, spec says normal -> not loosened to normal (stays local).
        spec_flat = self.tmp / "spec-m7-flat.json"
        spec_flat.write_text(json.dumps({
            "id": "t1", "task_file": self.task_file.name, "allowed_files": ["note.txt"],
            "verify": ["true"], "title": "m7 flat", "data_level": "normal",
        }), encoding="utf-8")
        sd_flat = self.tmp / "state-m7-flat"
        self._clear_logs()
        self._run_driver(
            ["--task-spec", str(spec_flat), "--data-level", "local_only", "--run-id", "m7flat"],
            state_dir=sd_flat,
        )
        ho = [ev for ev in self._events(sd_flat) if ev.get("type") == "handover" and ev.get("node") == "m7flat-1-impl"]
        self.assertEqual(len(ho), 1)
        self.assertEqual(ho[0]["data_level"], "local_only")
        rt = [ev for ev in self._events(sd_flat) if ev.get("type") == "route" and ev.get("node") == "m7flat-1-impl"]
        self.assertTrue(rt)
        self.assertEqual(rt[-1]["placement"], "local")
        self.assertFalse(self.remote_launch_log.exists())

        # 2. Dependency batch with vm_accept declaring data_level=normal under CLI local_only -> refused, zero state.
        spec_vm = self.tmp / "spec-m7-vm.json"
        spec_vm.write_text(json.dumps({
            "id": "v1", "type": "vm_accept", "sha": self.base_sha,
            "verify": ["true"], "data_level": "normal",
        }), encoding="utf-8")
        sd_vm = self.tmp / "state-m7-vm"
        self._clear_logs()
        proc_vm = self._run_driver(
            ["--task-spec", str(spec_vm), "--data-level", "local_only", "--run-id", "m7vm"],
            state_dir=sd_vm,
        )
        self.assertNotEqual(proc_vm.returncode, 0)
        self.assertIn("vm_accept requires normal data_level", proc_vm.stderr)
        self.assertFalse(sd_vm.exists())
        self.assertEqual(self._launches(), 0)

    def test_m8_handover_record_and_event_disagree_with_phi_either_side(self) -> None:
        table = (
            ("record_phi_event_normal", "phi", "normal", "phi"),
            ("record_normal_event_phi", "normal", "phi", "phi"),
            ("record_phi_event_local", "phi", "local_only", "phi"),
            ("record_local_event_phi", "local_only", "phi", "phi"),
            ("record_phi_event_none", "phi", None, "phi"),
            ("record_none_event_phi", None, "phi", "phi"),
            ("record_normal_event_local", "normal", "local_only", "local_only"),
        )
        for label, rec_lv, ev_lv, expected in table:
            with self.subTest(fn_case=label):
                got = cli._effective_handover_data_level({"data_level": rec_lv}, {"data_level": ev_lv})
                self.assertEqual(got, expected)

        # Also exercise through real workro route when ledger event vs record disagree with phi on either side.
        for label, rec_lv, ev_lv in (("rec_phi_ev_norm", "phi", "normal"), ("rec_norm_ev_phi", "normal", "phi")):
            with self.subTest(cli_case=label):
                sd = self.tmp / f"state-m8-{label}"
                self._seed_claimed_node(f"m8-{label}", data_level=rec_lv, approval="operator:manual", state_dir=sd)
                lp = sd / "ledger.jsonl"
                rows = [json.loads(ln) for ln in lp.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for ev in rows:
                    if ev.get("type") == "handover" and ev.get("node") == f"m8-{label}":
                        ev["data_level"] = ev_lv
                lp.write_text("\n".join(json.dumps(ev) for ev in rows) + "\n", encoding="utf-8")
                rc, out, _ = self._run_workro(["route", f"m8-{label}"], state_dir=sd)
                self.assertEqual((rc, out["routed"], out["reason"]), (1, False, "data_level_phi_no_model"))

    def test_m9_writer_reviews_rework_and_split_under_phi(self) -> None:
        local_impl_route = {
            "placement": "local", "lane": "local-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        }
        local_rev_route = {
            "placement": "local", "lane": "local-claude", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }

        def seed_completed_writer(sd: Path, writer_id: str) -> None:
            self._seed_claimed_node(writer_id, approval="workro-run:m9", recorded_route=local_impl_route, state_dir=sd)
            ledger.Ledger(str(sd)).append_many([
                {"type": "submit", "node": writer_id, "graph": writer_id, "node_type": "implement",
                 "placement": "local", "lane": "local-codex", "agent": "codex", "model": "gpt-6.2-astra",
                 "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                 "status": "submitted", "state": "submitted", "sample_ref": "d-m9-w", "sha": self.base_sha,
                 "timestamp": 1_700_000_001.0},
                {"type": "receipt", "node": writer_id, "graph": writer_id, "node_type": "implement",
                 "placement": "local", "lane": "local-codex", "agent": "codex", "model": "gpt-6.2-astra",
                 "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                 "status": "completed", "state": "completed", "reason": "ok", "exit_code": 0,
                 "sample_ref": "d-m9-w", "sha": self.base_sha, "commit": TIP_SHA, "timestamp": 1_700_000_002.0},
            ])

        writer_meta = {"id": "w-impl", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "w-impl"}
        # Prepare 4 states under normal policy first, then flip policy to phi and test route + dispatch.
        states: list[tuple[str, Path, str, dict, Path]] = []

        sd_w = self.tmp / "state-m9-writer"
        spec_w = self._seed_claimed_node("w-impl", approval="workro-run:m9", state_dir=sd_w)
        states.append(("writer", sd_w, "w-impl", local_impl_route, spec_w))

        for role_label, role in (("blind_review", "blind_primary"), ("security_review", "security")):
            sd_r = self.tmp / f"state-m9-{role_label}"
            seed_completed_writer(sd_r, "w-impl")
            spec_r = self._seed_claimed_node(
                f"r-{role_label}", kind="review", approval=None, writer_node=writer_meta,
                review_role=role, state_dir=sd_r,
            )
            states.append((role_label, sd_r, f"r-{role_label}", local_rev_route, spec_r))

        sd_rw = self.tmp / "state-m9-rework"
        seed_completed_writer(sd_rw, "w-impl")
        ledger.Ledger(str(sd_rw)).append({
            "type": "reject", "node": "w-impl", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": TIP_SHA, "timestamp": 1_700_000_003.0,
        })
        rc_n, out_n, _ = self._run_workro(["next"], state_dir=sd_rw)
        self.assertEqual((rc_n, out_n["node"]), (0, "w-impl"))
        spec_rw = self.tmp / "w-rework-spec.txt"
        spec_rw.write_text("Synthetic rework spec\n", encoding="utf-8")
        states.append(("rework", sd_rw, "w-impl", local_impl_route, spec_rw))

        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "phi"})
        for label, sd, nid, rec_route, spec_file in states:
            with self.subTest(node_kind=label):
                self._clear_logs()
                rc_r, out_r, _ = self._run_workro(["route", nid], state_dir=sd)
                self.assertEqual((rc_r, out_r["routed"], out_r["reason"]), (1, False, "data_level_phi_no_model"))
                # Even with a pre-recorded local route, dispatch refuses with zero launches.
                last_claim = [ev for ev in self._events(sd) if ev.get("type") == "claim" and ev.get("node") == nid][-1]
                ledger.Ledger(str(sd)).append({
                    "type": "route", "node": nid, "timestamp": 1_700_000_010.0,
                    "attempt": last_claim["attempt"], "fence": last_claim["fence"],
                    "reason": "routed", "single_legal_candidate": False, **rec_route,
                })
                rc_d, out_d, _ = self._run_workro(["dispatch", nid, "--spec-file", str(spec_file)], state_dir=sd)
                self.assertEqual((rc_d, out_d["dispatched"], out_d["reason"]), (1, False, "data_level_phi_no_model"))
                self.assertEqual(self._launches(), 0)

        # Split under phi stops before route_fn or reply_source is called.
        goal_file = self.tmp / "goal.md"
        goal_file.write_text("# Goal\nUpdate note.txt.\n", encoding="utf-8")
        routed_nodes: list[dict] = []
        reply_called: list[bool] = []

        def fake_route(node: dict) -> dict:
            routed_nodes.append(dict(node))
            return {"placement": "local", "lane_id": "local-codex"}

        def fake_reply(_brief: str, _node: dict, _decision: dict) -> str:
            reply_called.append(True)
            return json.dumps({"tasks": []})

        with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)}, clear=False):
            code = cli.main(
                ["split", str(goal_file), "--repo", str(self.repo_dir), "--repo-id", REPO_KEY,
                 "--base-sha", self.base_sha, "--out", str(self.tmp / "split-phi-out")],
                split_route_fn=fake_route,
                split_reply_source=fake_reply,
            )
            self.assertEqual(code, 1)
            self.assertEqual(routed_nodes, [])
            self.assertEqual(reply_called, [])

            # R8: split given a path without --repo-id refuses and says to use --repo-id.
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
            proc_path = subprocess.run(
                [str(WORKRO_BIN), "split", str(goal_file),
                 "--repo", str(self.repo_dir), "--base-sha", self.base_sha, "--out", str(self.tmp / "split-path-out")],
                env=self._env(), capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_path.returncode, 1)
            self.assertIn("repo_policy_missing_entry", proc_path.stderr)
            self.assertIn("--repo-id", proc_path.stderr)

            # R8: decompose node carries derived local_only level instead of hardcoded normal.
            cli.main(
                ["split", str(goal_file), "--repo", str(self.repo_dir), "--repo-id", REPO_KEY,
                 "--base-sha", self.base_sha, "--out", str(self.tmp / "split-lo-out")],
                split_route_fn=fake_route,
                split_reply_source=fake_reply,
            )
            self.assertEqual(len(routed_nodes), 1)
            self.assertEqual(routed_nodes[0]["data_level"], "local_only")

    def test_m10_explicit_none_refused_missing_key_base_and_vm_free_writer_task_level(self) -> None:
        # 1. check_vm_suitability: explicit None refused; missing key as at base.
        res_none = vm_adapter.check_vm_suitability({"type": "implement", "verify_commands": ["true"], "data_level": None})
        self.assertFalse(res_none.suitable)
        self.assertEqual(res_none.reason, "vm_unsuitable_data_level")
        res_missing = vm_adapter.check_vm_suitability({"type": "implement", "verify_commands": ["true"]})
        self.assertTrue(res_missing.suitable, res_missing)

        # 2. route.py: explicit None refused; missing key behaves as at base.
        fx = load_replay_fixture("R1")
        node_missing = copy.deepcopy(fx["node"])
        node_missing.pop("data_level", None)
        res_route_base = route.route(node_missing, fx["config"], fx["snapshot"], fx["now"])
        self.assertIsNotNone(res_route_base.get("placement"), res_route_base)
        node_none = dict(node_missing, data_level=None)
        res_route_none = route.route(node_none, fx["config"], fx["snapshot"], fx["now"])
        self.assertIsNone(res_route_none.get("placement"))
        self.assertEqual(res_route_none.get("reason"), "invalid_data_level")

        # 3. vm_free writer_task built by remote_dispatch._execute_vm_free_writer carries derived data_level.
        sd = self.tmp / "state-m10-vm"
        hist = ledger.Ledger(str(sd))
        rec = exec_local.DispatchRecord(
            node_id="vm-w1", task_id="vm-w1", attempt_id=1, fence=1, lane="vm-free-codex",
            agent="vm", model="gpt-6.2-astra", effort="xhigh", account_handle="acct-a1",
            family="openai", target_repo_key=REPO_KEY, base_sha=self.base_sha,
            owned_files=("note.txt",), spec_text="Synthetic vm writer task", node_type="implement",
        )
        ho = {"type": "handover", "node": "vm-w1", "repo": REPO_KEY, "data_level": "normal", "acceptance": ["true"]}
        nd = {"id": "vm-w1", "type": "implement", "repo": REPO_KEY, "data_level": "normal"}
        captured: list[dict] = []

        def spy_suitability(task, **kw):
            captured.append(dict(task))
            return vm_adapter.VMSuitabilityResult(False, "spy_stop", True, ())

        with patch.object(vm_adapter, "check_vm_suitability", side_effect=spy_suitability):
            res = remote_dispatch._execute_vm_free_writer(
                rec, placement=remote_dispatch.VM_FREE_PLACEMENT, ledger=hist,
                handover=ho, node=nd, config_dir=self.cfg_dir,
            )
        self.assertEqual(res.reason, "spy_stop")
        self.assertEqual(len(captured), 1)
        self.assertIn("data_level", captured[0])
        self.assertEqual(captured[0]["data_level"], "normal")

        # Derived level follows tightened policy inside _execute_vm_free_writer as well.
        from workro import vm_writer_cmd
        orig_suite = vm_writer_cmd.build_vm_writer_suite_cmd

        def flip_to_local_only(cmds):
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
            return orig_suite(cmds)

        captured_tight: list[dict] = []
        orig_suitability = vm_adapter.check_vm_suitability

        def spy_real_suitability(task, **kw):
            captured_tight.append(dict(task))
            return orig_suitability(task, **kw)

        with patch.object(vm_writer_cmd, "build_vm_writer_suite_cmd", side_effect=flip_to_local_only), \
             patch.object(vm_adapter, "check_vm_suitability", side_effect=spy_real_suitability):
            res_tight = remote_dispatch._execute_vm_free_writer(
                rec, placement=remote_dispatch.VM_FREE_PLACEMENT, ledger=hist,
                handover=ho, node=nd, config_dir=self.cfg_dir,
            )
        self.assertEqual(res_tight.reason, "vm_unsuitable_data_level")
        self.assertEqual(len(captured_tight), 1)
        self.assertEqual(captured_tight[0]["data_level"], "local_only")
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "phi"})
        self.assertEqual(
            remote_dispatch._derived_vm_writer_data_level(rec, ho, nd, [], config_dir=self.cfg_dir, state_dir=str(sd)),
            "phi",
        )

    def test_m11_normal_repo_normal_level_takes_base_route_single_and_batch(self) -> None:
        # 1. Single task: normal repo + --data-level normal routes and dispatches to priority-0 agy_cloud.
        sd_single = self.tmp / "state-m11-single"
        self._clear_logs()
        self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "normal", "--title", "m11 single", "--run-id", "m11s"],
            state_dir=sd_single,
        )
        evs_single = self._events(sd_single)
        rt_s = [ev for ev in evs_single if ev.get("type") == "route" and ev.get("node") == "m11s-impl"]
        self.assertEqual(len(rt_s), 1, evs_single)
        self.assertEqual((rt_s[0]["placement"], rt_s[0]["lane"]), ("agy_cloud", "agy-cloud-codex"))
        sub_s = [ev for ev in evs_single if ev.get("type") == "submit" and ev.get("node") == "m11s-impl"]
        self.assertEqual(len(sub_s), 1, evs_single)
        self.assertEqual((sub_s[0]["placement"], sub_s[0]["lane"]), ("agy_cloud", "agy-cloud-codex"))
        self.assertTrue(self.remote_launch_log.exists(), "single normal task must invoke remote launcher")
        self.assertIn("ARG=m11s-impl", self.remote_launch_log.read_text(encoding="utf-8").splitlines())

        # 2. Batch: two normal specs both route and dispatch to priority-0 agy_cloud.
        s1 = self.tmp / "m11-b1.json"
        s2 = self.tmp / "m11-b2.json"
        s1.write_text(json.dumps({
            "id": "b1", "task_file": self.task_file.name, "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "m11 b1",
        }), encoding="utf-8")
        s2.write_text(json.dumps({
            "id": "b2", "task_file": self.task_file.name, "allowed_files": ["b.txt"],
            "verify": ["true"], "title": "m11 b2",
        }), encoding="utf-8")
        sd_batch = self.tmp / "state-m11-batch"
        self._clear_logs()
        self._run_driver(
            ["--task-spec", str(s1), "--task-spec", str(s2), "--data-level", "normal", "--run-id", "m11b"],
            state_dir=sd_batch,
        )
        evs_batch = self._events(sd_batch)
        self.assertTrue(self.remote_launch_log.exists(), "batch normal entries must invoke remote launcher")
        batch_launch_lines = self.remote_launch_log.read_text(encoding="utf-8").splitlines()
        for nid in ("m11b-1-impl", "m11b-2-impl"):
            rt_b = [ev for ev in evs_batch if ev.get("type") == "route" and ev.get("node") == nid]
            self.assertEqual(len(rt_b), 1, f"missing route for {nid}")
            self.assertEqual((rt_b[0]["placement"], rt_b[0]["lane"]), ("agy_cloud", "agy-cloud-codex"))
            sub_b = [ev for ev in evs_batch if ev.get("type") == "submit" and ev.get("node") == nid]
            self.assertEqual(len(sub_b), 1, f"missing submit for {nid}: {evs_batch}")
            self.assertEqual((sub_b[0]["placement"], sub_b[0]["lane"]), ("agy_cloud", "agy-cloud-codex"))
            self.assertIn(f"ARG={nid}", batch_launch_lines, f"missing launcher call for {nid}")

    def test_m12_refused_new_run_leaves_no_state_dir_single_and_batch(self) -> None:
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "phi"})
        s1 = self.tmp / "m12-s1.json"
        s2 = self.tmp / "m12-s2.json"
        s1.write_text(json.dumps({
            "id": "d1", "task_file": self.task_file.name, "allowed_files": ["a.txt"],
            "verify": ["true"], "title": "m12 d1",
        }), encoding="utf-8")
        s2.write_text(json.dumps({
            "id": "d2", "task_file": self.task_file.name, "allowed_files": ["b.txt"],
            "reads": ["a.txt"], "verify": ["true"], "title": "m12 d2",
            "depends_on": [{"id": "d1", "evidence": {"kind": "file", "ref": "a.txt"}}],
        }), encoding="utf-8")

        cases = (
            ("single", ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
                        "--data-level", "normal", "--title", "m12 single", "--run-id", "m12s"]),
            ("flat_batch", ["--task-spec", str(s1), "--data-level", "normal", "--run-id", "m12f"]),
            ("dag_batch", ["--task-spec", str(s1), "--task-spec", str(s2), "--data-level", "normal", "--run-id", "m12d"]),
        )
        for label, args in cases:
            with self.subTest(mode=label):
                sd = self.tmp / f"absent-state-{label}"
                self.assertFalse(sd.exists())
                proc = self._run_driver(args, state_dir=sd)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("data_level_phi_no_model", proc.stderr)
                self.assertFalse(sd.exists(), f"refused {label} created state_dir {sd}")


    def test_m13_review_handover_stricter_than_writer_holds_on_rework(self) -> None:
        sd = self.tmp / "state-m13"
        # Create a real writer commit on top of base_sha so rework has a valid commit.
        (self.repo_dir / "note.txt").write_text("writer round 1\n", encoding="utf-8")
        git_env = _git_env(self.tmp)
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "note.txt"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", "writer round 1"], env=git_env, check=True)
        writer_tip = subprocess.check_output(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], env=git_env, text=True,
        ).strip()
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "push", "-q", self.bare.as_uri(), f"HEAD:refs/heads/workro/m13-impl"],
            env=git_env, check=True,
        )

        # 1. Policy is normal: writer handover is normal, routes remote, and completes.
        self._seed_claimed_node("m13-impl", data_level="normal", approval="workro-run:m13", state_dir=sd)
        rc_rt1, out_rt1, _ = self._run_workro(["route", "m13-impl"], state_dir=sd)
        self.assertEqual((rc_rt1, out_rt1["routed"], out_rt1["decision"]["placement"]), (0, True, "agy_cloud"))
        hist = ledger.Ledger(str(sd))
        submit_ev = {
            "type": "submit", "node": "m13-impl", "graph": "m13-impl", "node_type": "implement",
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex", "model": "gpt-6.2-astra",
            "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
            "status": "submitted", "state": "submitted", "sample_ref": "d-m13-w1", "sha": self.base_sha,
            "branch": "workro/m13-impl", "timestamp": 1_700_000_001.0,
        }
        hist.append_many([
            submit_ev,
            {
                "type": "receipt", "node": "m13-impl", "graph": "m13-impl", "node_type": "implement",
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex", "model": "gpt-6.2-astra",
                "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                "status": "completed", "state": "completed", "reason": "ok", "exit_code": 0,
                "sample_ref": "d-m13-w1", "sha": self.base_sha, "commit": writer_tip,
                "branch": "workro/m13-impl", "timestamp": 1_700_000_002.0,
            },
        ])

        # 2. Policy tightens to local_only; review handover records local_only and rejects.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        writer_meta = {"id": "m13-impl", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "m13-impl"}
        self._seed_claimed_node(
            "m13-rev-1", kind="review", data_level="local_only", approval=None,
            writer_node=writer_meta, review_role="blind_primary", state_dir=sd,
        )
        verdict_rel = "verdicts/m13-rev-1/verdict.json"
        verdict_path = sd / verdict_rel
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps({
            "repo": REPO_KEY, "base": self.base_sha, "tip": writer_tip,
            "diff_sha256": DIFF_SHA, "verdict": "reject: local finding",
        }), encoding="utf-8")
        dispatch.reject_for_rework(hist, "m13-impl", submit_ev, writer_tip, str(verdict_path), "m13-rev-1", now=1_700_000_005.0)

        # 3. Policy is loosened back to normal; resume with --data-level local_only.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._clear_logs()
        proc = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--data-level", "local_only", "--title", "m13 rework", "--run-id", "m13"],
            state_dir=sd,
        )
        self.assertNotEqual(proc.returncode, 0)  # stub orca stops after logging local launch
        rt_evs = [ev for ev in self._events(sd) if ev.get("type") == "route" and ev.get("node") == "m13-impl"]
        rework_routes = [ev for ev in rt_evs if ev.get("attempt", 1) >= 2]
        self.assertTrue(rework_routes, f"expected rework route event, stderr={proc.stderr}")
        self.assertEqual(rework_routes[-1]["placement"], "local", rework_routes)
        self.assertFalse(self.remote_launch_log.exists(), "rework must not launch remotely")

        # 4. Direct workro dispatch also refuses if a remote route is recorded for the rework claim.
        last_claim = [ev for ev in self._events(sd) if ev.get("type") == "claim" and ev.get("node") == "m13-impl"][-1]
        hist.append({
            "type": "route", "node": "m13-impl", "timestamp": 1_700_000_020.0,
            "attempt": last_claim["attempt"], "fence": last_claim["fence"],
            "reason": "routed", "single_legal_candidate": False,
            "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
            "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
        })
        spec_rw = self.tmp / "m13-rework-spec.txt"
        spec_rw.write_text("Synthetic rework spec with local findings\n", encoding="utf-8")
        self._clear_logs()
        rc_d, out_d, _ = self._run_workro(["dispatch", "m13-impl", "--spec-file", str(spec_rw)], state_dir=sd)
        self.assertEqual((rc_d, out_d["dispatched"], out_d["reason"]), (1, False, "data_level_local_only"))
        self.assertEqual(self._launches(), 0)

    def test_m14_policy_tightened_during_seat_wait_refuses_and_frees_seat(self) -> None:
        # Configure a host cap for agy_cloud so remote placement also takes a real seat in slots.take,
        # plus the shared live local_audit review lane.
        limits_path = self.cfg_dir / "limits.json"
        limits_doc = json.loads(limits_path.read_text(encoding="utf-8"))
        limits_doc["hosts"] = {
            "synth-remote": {"placements": ["agy_cloud"], "max_total": 2, "max_heavy": 2},
        }
        limits_path.write_text(json.dumps(limits_doc), encoding="utf-8")
        self._setup_local_audit_lane()

        def run_with_seat_wait(
            sd: Path, node_id: str, spec_file: Path, new_entry: dict,
        ) -> tuple[int, dict]:
            # Hold the real host-reservations.lock flock so slots.take genuinely waits for a seat.
            lock_path = self.cfg_dir / host_reservations.LOCK_FILENAME
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            entered_take = threading.Event()
            real_take = slots.take
            result_box: dict = {}

            def observing_take(*args, **kwargs):
                entered_take.set()
                return real_take(*args, **kwargs)

            def worker() -> None:
                buf = io.StringIO()
                err_buf = io.StringIO()
                with patch.dict(os.environ, self._env(), clear=True), \
                     patch.object(slots, "take", side_effect=observing_take), \
                     patch.object(sys, "stdout", buf), \
                     patch.object(sys, "stderr", err_buf):
                    rc = cli.main(["--state-dir", str(sd), "dispatch", node_id, "--spec-file", str(spec_file)])
                lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
                result_box["rc"] = rc
                result_box["out"] = json.loads(lines[-1]) if lines else {}

            t = threading.Thread(target=worker)
            t.start()
            try:
                self.assertTrue(entered_take.wait(timeout=10.0), "dispatch did not reach slots.take")
                write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry=new_entry)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            t.join(timeout=15.0)
            self.assertFalse(t.is_alive(), "dispatch thread hung after lock release")
            return result_box["rc"], result_box["out"]

        # 1. Local Orca worker: policy flips to phi during seat wait.
        with self.subTest(case="local_orca_phi"):
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
            sd_local = self.tmp / "state-m14-local"
            local_route = {
                "placement": "local", "lane": "local-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
            }
            spec_local = self._seed_claimed_node("m14-loc", approval="workro-run:m14", recorded_route=local_route, state_dir=sd_local)
            self._clear_logs()
            rc_l, out_l = run_with_seat_wait(sd_local, "m14-loc", spec_local, {"local_only": True, "repo_class": "phi"})
            self.assertEqual((rc_l, out_l["dispatched"], out_l["reason"]), (1, False, "data_level_phi_no_model"))
            self.assertEqual(self._launches(), 0)
            self.assertFalse(any(e["type"] == "submit" for e in self._events(sd_local)))
            self.assertNotIn("status", out_l, f"must refuse directly after seat wait, got {out_l}")
            self.assertNotIn("slot_holder", out_l, f"must refuse directly after seat wait, got {out_l}")
            orca_calls = [json.loads(ln) for ln in self.orca_log.read_text(encoding="utf-8").splitlines() if ln.strip()] if self.orca_log.exists() else []
            self.assertFalse(any(call[:2] == ["repo", "list"] for call in orca_calls), f"post-seat orca probe ran: {orca_calls}")
            self.assertEqual(slots.snapshot(config_dir=self.cfg_dir).total, 0)

        audit_route = {
            "placement": "local", "lane": "local_audit", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }

        # 2a. Control row (G4): at normal level the review worker starts and reports success.
        with self.subTest(case="local_audit_normal_control"):
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
            sd_ctrl = self.tmp / "state-m14-audit-ctrl"
            tip, _ = self._seed_completed_remote_writer("m14-w-ctrl", sd=sd_ctrl, run_id="m14c", commit_tag="m14 audit control")
            writer_meta_ctrl = {"id": "m14-w-ctrl", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "m14-w-ctrl"}
            spec_ctrl = self._seed_claimed_node(
                "m14-rev-ctrl", kind="review", approval=None, writer_node=writer_meta_ctrl,
                review_role="blind_primary", recorded_route=audit_route, state_dir=sd_ctrl,
            )
            self._clear_logs()
            rc_c, out_c = run_with_seat_wait(sd_ctrl, "m14-rev-ctrl", spec_ctrl, {"local_only": False, "repo_class": "normal"})
            self.assertEqual((rc_c, out_c["dispatched"], out_c.get("status")), (0, True, "submitted"), out_c)
            self._complete_local_review(sd_ctrl, "m14-rev-ctrl", tip, out_c)
            self.assertEqual(slots.snapshot(config_dir=self.cfg_dir).total, 0)

        # 2b. Local audit review lane: policy flips to phi during seat wait -> zero launches, seat free.
        with self.subTest(case="local_audit_phi"):
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
            sd_audit = self.tmp / "state-m14-audit"
            self._seed_completed_remote_writer("m14-w", sd=sd_audit, run_id="m14a", commit_tag="m14 audit")
            writer_meta = {"id": "m14-w", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "m14-w"}
            spec_audit = self._seed_claimed_node(
                "m14-rev", kind="review", approval=None, writer_node=writer_meta,
                review_role="blind_primary", recorded_route=audit_route, state_dir=sd_audit,
            )
            self._clear_logs()
            rc_a, out_a = run_with_seat_wait(sd_audit, "m14-rev", spec_audit, {"local_only": True, "repo_class": "phi"})
            self.assertEqual((rc_a, out_a["dispatched"], out_a["reason"]), (1, False, "data_level_phi_no_model"))
            self.assertNotIn("status", out_a, f"must refuse directly after seat wait, got {out_a}")
            self.assertNotIn("slot_holder", out_a, f"must refuse directly after seat wait, got {out_a}")
            self.assertFalse(any(e["type"] == "submit" and e.get("node") == "m14-rev" for e in self._events(sd_audit)))
            self.assertFalse(self.orca_launch_log.exists())
            self.assertEqual(self._launches(), 0)
            self.assertEqual(slots.snapshot(config_dir=self.cfg_dir).total, 0)

        # 3. Remote placement: policy flips to local_only during seat wait -> refused, zero launches, seat free.
        with self.subTest(case="remote_local_only"):
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
            sd_rem = self.tmp / "state-m14-remote"
            remote_route = {
                "placement": "agy_cloud", "lane": "agy-cloud-codex", "agent": "codex",
                "model": "gpt-6.2-astra", "effort": "xhigh", "account": "acct-a1", "family": "openai",
            }
            spec_rem = self._seed_claimed_node("m14-rem", approval="workro-run:m14r", recorded_route=remote_route, state_dir=sd_rem)
            self._clear_logs()
            rc_r, out_r = run_with_seat_wait(sd_rem, "m14-rem", spec_rem, {"local_only": True, "repo_class": "normal"})
            self.assertEqual((rc_r, out_r["dispatched"], out_r["reason"]), (1, False, "data_level_local_only"))
            self.assertEqual(self._launches(), 0)
            self.assertNotIn("status", out_r, f"must refuse directly after seat wait, got {out_r}")
            self.assertNotIn("slot_holder", out_r, f"must refuse directly after seat wait, got {out_r}")
            self.assertEqual(slots.snapshot(config_dir=self.cfg_dir).total, 0)

    def test_m15_review_counts_writer_repo_policy_both_ways(self) -> None:
        repo_a = REPO_KEY
        repo_b = "org-s358/synth-repo-b"
        repo_b_dir = self.tmp / "repo-b"
        base_b = _init_git_repo(repo_b_dir)

        local_exec_path = self.cfg_dir / "local-exec.json"
        le_doc = json.loads(local_exec_path.read_text(encoding="utf-8"))
        le_doc["repos"][repo_b] = str(repo_b_dir)
        le_doc["repo_selectors"][repo_b] = f"id:{PROJ_ID}"
        le_doc["worktree_selectors"][repo_b] = "new-top-level"
        local_exec_path.write_text(json.dumps(le_doc), encoding="utf-8")

        def write_pair_policy(entry_a: dict, entry_b: dict) -> None:
            legacy_doc = {"repos": {repo_a: dict(entry_a), repo_b: dict(entry_b)}}
            repo_doc = {
                "version": 1,
                "repos": {repo_a: dict(entry_a), repo_b: dict(entry_b)},
                "legacy_policy_path": "legacy-policy.json",
            }
            repo_doc["sha256"] = policy.policy_digest(repo_doc)
            (self.cfg_dir / "legacy-policy.json").write_text(json.dumps(legacy_doc), encoding="utf-8")
            (self.cfg_dir / "repo-policy.json").write_text(json.dumps(repo_doc), encoding="utf-8")

        normal_entry = {"local_only": False, "repo_class": "normal"}
        phi_entry = {"local_only": True, "repo_class": "phi"}
        local_rev_route = {
            "placement": "local", "lane": "local-claude", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }

        def seed_writer_and_review(sd: Path, tag: str) -> Path:
            write_pair_policy(normal_entry, normal_entry)
            self._seed_claimed_node(f"w-{tag}", repo=repo_a, approval=f"workro-run:m15-{tag}", state_dir=sd)
            ledger.Ledger(str(sd)).append_many([
                {
                    "type": "submit", "node": f"w-{tag}", "graph": f"w-{tag}", "node_type": "implement",
                    "placement": "local", "lane": "local-codex", "agent": "codex", "model": "gpt-6.2-astra",
                    "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                    "status": "submitted", "state": "submitted", "sample_ref": f"d-m15-{tag}", "sha": self.base_sha,
                    "timestamp": 1_700_000_001.0,
                },
                {
                    "type": "receipt", "node": f"w-{tag}", "graph": f"w-{tag}", "node_type": "implement",
                    "placement": "local", "lane": "local-codex", "agent": "codex", "model": "gpt-6.2-astra",
                    "effort": "xhigh", "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                    "status": "completed", "state": "completed", "reason": "ok", "exit_code": 0,
                    "sample_ref": f"d-m15-{tag}", "sha": self.base_sha, "commit": TIP_SHA,
                    "timestamp": 1_700_000_002.0,
                },
            ])
            writer_meta = {"id": f"w-{tag}", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": f"w-{tag}"}
            ho = {
                "item_ref": f"r-{tag}", "repo": repo_b, "acceptance": ["true"],
                "handed_at": "2026-12-22T00:00:00Z", "kind": "review", "data_level": "normal",
                "base_sha": base_b, "writer_node": writer_meta, "review_role": "blind_primary",
            }
            ho_file = self.tmp / f"r-{tag}-ho.json"
            ho_file.write_text(json.dumps(ho), encoding="utf-8")
            rc, out, err = self._run_workro(["intake-handover", str(ho_file)], state_dir=sd)
            self.assertEqual(rc, 0, f"intake failed: {out} {err}")
            rc, out, err = self._run_workro(["plan", f"r-{tag}"], state_dir=sd)
            self.assertEqual(rc, 0, f"plan failed: {out} {err}")
            rc, out, err = self._run_workro(["next"], state_dir=sd)
            self.assertEqual((rc, out.get("node")), (0, f"r-{tag}"))
            spec_file = self.tmp / f"r-{tag}-spec.txt"
            spec_file.write_text(f"Synthetic cross-repo review spec {tag}\n", encoding="utf-8")
            return spec_file

        # Both ways round: (writer A=phi, review B=normal) and (writer A=normal, review B=phi).
        for label, entry_a, entry_b in (
            ("writer_a_phi_review_b_normal", phi_entry, normal_entry),
            ("writer_a_normal_review_b_phi", normal_entry, phi_entry),
        ):
            with self.subTest(case=label):
                sd = self.tmp / f"state-m15-{label}"
                spec_r = seed_writer_and_review(sd, label)
                write_pair_policy(entry_a, entry_b)
                self._clear_logs()

                rc_rt, out_rt, _ = self._run_workro(["route", f"r-{label}"], state_dir=sd)
                self.assertEqual((rc_rt, out_rt.get("routed"), out_rt.get("reason")), (1, False, "data_level_phi_no_model"))

                last_claim = [ev for ev in self._events(sd) if ev.get("type") == "claim" and ev.get("node") == f"r-{label}"][-1]
                ledger.Ledger(str(sd)).append({
                    "type": "route", "node": f"r-{label}", "timestamp": 1_700_000_010.0,
                    "attempt": last_claim["attempt"], "fence": last_claim["fence"],
                    "reason": "routed", "single_legal_candidate": False, **local_rev_route,
                })
                rc_d, out_d, _ = self._run_workro(["dispatch", f"r-{label}", "--spec-file", str(spec_r)], state_dir=sd)
                self.assertEqual((rc_d, out_d["dispatched"], out_d["reason"]), (1, False, "data_level_phi_no_model"))
                self.assertEqual(self._launches(), 0)

        # When both repos are normal and names differ, level stays at least local_only (as today).
        with self.subTest(case="both_normal_different_repos_local_only"):
            sd_n = self.tmp / "state-m15-diff-normal"
            seed_writer_and_review(sd_n, "diff")
            write_pair_policy(normal_entry, normal_entry)
            rc_n, out_n, _ = self._run_workro(["route", "r-diff"], state_dir=sd_n)
            self.assertEqual((rc_n, out_n["routed"], out_n["decision"]["placement"]), (0, True, "local"))

    def test_m16_review_takes_sibling_review_handover_levels(self) -> None:
        """G1: high-risk blind_primary with recorded remote route inherits local_only from blind_secondary."""
        self._setup_local_audit_lane()
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "agy-cloud-claude", "agent": "claude", "account_lane": "claude", "placement": "agy_cloud",
            "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh",
            "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "fixture", "source": "plan",
        })
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")

        sd = self.tmp / "state-m16"
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        # 1. High-risk run starts at normal with a completed remote writer.
        tip, _ = self._seed_completed_remote_writer("m16-impl", sd=sd, run_id="m16", risk_tier="high", commit_tag="m16 remote writer")
        writer_meta = {"id": "m16-impl", "type": "implement", "risk": "high", "actual_family": "openai", "mainline": "m16-impl"}
        # First blind review has a normal handover and a recorded remote route, not dispatched yet.
        remote_rev_route = {
            "placement": "agy_cloud", "lane": "agy-cloud-claude", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }
        spec_primary = self._seed_claimed_node(
            "m16-rev-blind_primary", kind="review", data_level="normal", approval=None,
            recorded_route=remote_rev_route, writer_node=writer_meta,
            review_role="blind_primary", risk_tier="high", state_dir=sd,
        )

        # 2. Policy becomes local_only; second blind review records local_only and completes locally via live local_audit.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "normal"})
        audit_route = {
            "placement": "local", "lane": "local_audit", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }
        spec_sec = self._seed_claimed_node(
            "m16-rev-blind_secondary", kind="review", data_level="local_only", approval=None,
            recorded_route=audit_route, writer_node=writer_meta,
            review_role="blind_secondary", risk_tier="high", state_dir=sd,
        )
        self._clear_logs()
        rc_sec, out_sec, err_sec = self._run_workro(
            ["dispatch", "m16-rev-blind_secondary", "--spec-file", str(spec_sec)], state_dir=sd,
        )
        self.assertEqual((rc_sec, out_sec.get("dispatched"), out_sec.get("status")), (0, True, "submitted"), f"{out_sec} {err_sec}")
        self._complete_local_review(sd, "m16-rev-blind_secondary", tip, out_sec)

        # 3. At normal policy, direct dispatch still inherits the sibling's local_only handover.
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": False, "repo_class": "normal"})
        self._clear_logs()
        rc, out, err = self._run_workro(["dispatch", "m16-rev-blind_primary", "--spec-file", str(spec_primary)], state_dir=sd)
        self.assertEqual((rc, out.get("dispatched"), out.get("reason")), (1, False, "data_level_local_only"), f"{out} {err}")
        proc = self._run_driver(
            ["--task-file", str(self.task_file), "--allowed-file", "note.txt", "--verify", "true",
             "--risk", "high", "--data-level", "local_only", "--title", "m16 high risk", "--run-id", "m16"],
            state_dir=sd,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("data_level_local_only", proc.stderr, proc.stderr)
        self.assertFalse(self.remote_launch_log.exists(), "blind_primary must not launch remotely")
        remote_rev_submits = [
            ev for ev in self._events(sd)
            if ev.get("type") == "submit"
            and ev.get("node") == "m16-rev-blind_primary"
            and ev.get("placement") != "local"
        ]
        self.assertEqual(remote_rev_submits, [], f"unexpected remote submit: {remote_rev_submits}")

    def test_m17_local_audit_rechecks_after_host_reservation_lock_wait(self) -> None:
        """G2: policy flips to phi while host_reservations.reserve waits for its lock."""
        self._setup_local_audit_lane()
        sd = self.tmp / "state-m17"
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        self._seed_completed_remote_writer("m17-w", sd=sd, run_id="m17", commit_tag="m17 remote writer")
        audit_route = {
            "placement": "local", "lane": "local_audit", "agent": "claude",
            "model": "claude-fable-5-2", "effort": "high", "account": "acct-d1", "family": "anthropic",
        }
        writer_meta = {"id": "m17-w", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "m17-w"}
        spec_rev = self._seed_claimed_node(
            "m17-rev", kind="review", data_level="normal", approval=None,
            recorded_route=audit_route, writer_node=writer_meta,
            review_role="blind_primary", state_dir=sd,
        )
        self._clear_logs()

        entered_reserve = threading.Event()
        lock_held = threading.Event()
        waiting_in_reserve = threading.Event()
        observed_lock_wait = threading.Event()
        result_box: dict = {}

        real_reserve = host_reservations.reserve
        real_flock = host_reservations.fcntl.flock

        def observing_reserve(*args, **kwargs):
            entered_reserve.set()
            if not lock_held.wait(timeout=10.0):
                raise AssertionError("timed out waiting for test thread to lock host_reservations")
            waiting_in_reserve.set()
            try:
                return real_reserve(*args, **kwargs)
            finally:
                waiting_in_reserve.clear()

        def observing_flock(fd, op):
            try:
                return real_flock(fd, op)
            except BlockingIOError:
                if waiting_in_reserve.is_set():
                    observed_lock_wait.set()
                raise

        def worker() -> None:
            buf = io.StringIO()
            err_buf = io.StringIO()
            with patch.dict(os.environ, self._env(), clear=True), \
                 patch.object(host_reservations, "reserve", side_effect=observing_reserve), \
                 patch.object(host_reservations.fcntl, "flock", side_effect=observing_flock), \
                 patch.object(sys, "stdout", buf), \
                 patch.object(sys, "stderr", err_buf):
                rc = cli.main(["--state-dir", str(sd), "dispatch", "m17-rev", "--spec-file", str(spec_rev)])
            lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
            result_box["rc"] = rc
            result_box["out"] = json.loads(lines[-1]) if lines else {}
            result_box["stderr"] = err_buf.getvalue()

        lock_path = self.cfg_dir / host_reservations.LOCK_FILENAME
        lock_fd = None
        t = threading.Thread(target=worker)
        t.start()
        try:
            self.assertTrue(entered_reserve.wait(timeout=10.0), "dispatch did not reach host_reservations.reserve")
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_held.set()
            self.assertTrue(observed_lock_wait.wait(timeout=10.0), "host_reservations.reserve did not wait on host lock")
            write_synthetic_repo_policy(self.cfg_dir, REPO_KEY, entry={"local_only": True, "repo_class": "phi"})
        finally:
            lock_held.set()
            if lock_fd is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
        t.join(timeout=15.0)
        self.assertFalse(t.is_alive(), "dispatch thread hung after lock release")

        rc, out = result_box["rc"], result_box["out"]
        self.assertEqual((rc, out.get("dispatched"), out.get("reason")), (1, False, "data_level_phi_no_model"), out)
        self.assertFalse(self.orca_launch_log.exists())
        self.assertEqual(self._launches(), 0)
        self.assertEqual(
            [ev for ev in self._events(sd) if ev.get("type") == "submit" and ev.get("node") == "m17-rev"],
            [],
            f"unexpected submit event: {self._events(sd)}",
        )
        self.assertEqual(slots.snapshot(config_dir=self.cfg_dir).total, 0)


if __name__ == "__main__":
    unittest.main()
