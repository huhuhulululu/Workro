"""Shared synthetic CLI harness for dispatch/report/accept/open-pr tests.

No TestCase subclasses or test_* functions here so unittest discovery ignores
this support module cleanly.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from tests.replay_helpers import REPLAY_READINGS_MAP
from workro import accept as workro_accept
from workro import cli
from workro import exec_local
from workro import orca_probe
from workro.ledger import Ledger
from workro.readings import DEFAULT_PLACEMENT_EXEC_HOST, REMOTE_LOAD_HOST


def write_synthetic_repo_policy(
    config_dir: Path | str,
    repo: str,
    *,
    entry: dict | None = None,
    legacy_entry: dict | None = None,
    extra_repos: dict | None = None,
    legacy_name: str = "legacy-policy.json",
) -> dict:
    """Write a synthetic merged-valid repo-policy.json + legacy policy for tests."""
    from workro import policy as workro_policy

    cfg = Path(config_dir)
    cfg.mkdir(parents=True, exist_ok=True)
    main_entry = {"local_only": False, "repo_class": "normal"} if entry is None else dict(entry)
    leg_entry = dict(main_entry) if legacy_entry is None else dict(legacy_entry)
    repos = {repo: main_entry}
    leg_repos = {repo: leg_entry}
    if extra_repos:
        for name, val in extra_repos.items():
            repos[name] = dict(val)
            leg_repos[name] = dict(val)
    legacy_doc = {"repos": leg_repos}
    repo_doc = {"version": 1, "repos": repos, "legacy_policy_path": legacy_name}
    repo_doc["sha256"] = workro_policy.policy_digest(repo_doc)
    (cfg / legacy_name).write_text(json.dumps(legacy_doc), encoding="utf-8")
    (cfg / "repo-policy.json").write_text(json.dumps(repo_doc), encoding="utf-8")
    return workro_policy.merge_repo_policies(repo_doc, legacy_doc)


def _restore_env_key(key: str, old: str | None) -> None:
    if old is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = old


class CliFlowMixin:
    """Reusable synthetic repo + operator config + CLI runner fixture."""

    REPO = "example/synth-repo"
    REPO_PROJECT_ID = "proj_synth_0001"
    PLAN_SHA = "a" * 64
    DISPATCH_ID = "ctx_synth_0001"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.state = str(self.root / "state")
        self.config_dir = self.root / "config"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.base_sha = self.init_synthetic_repo(self.repo_dir)
        self.handover_file = self.root / "handover.json"
        self.spec_file = self.root / "spec.md"
        self.spec_file.write_text("# Synthetic Task\nUpdate src/app.py.\n", encoding="utf-8")
        self.report_file = self.root / "worker_report.json"
        self.write_operator_configs()
        self._old_cfg = os.environ.get("WORKRO_CONFIG_DIR")
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        if hasattr(self, "addCleanup"):
            self.addCleanup(_restore_env_key, "WORKRO_CONFIG_DIR", self._old_cfg)

    def tearDown(self) -> None:
        _restore_env_key("WORKRO_CONFIG_DIR", self._old_cfg)
        self._tmp.cleanup()

    def ledger_bytes(self) -> bytes:
        path = Path(self.state) / "ledger.jsonl"
        return path.read_bytes() if path.exists() else b""

    def git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout.decode("utf-8", "replace").strip()

    def init_synthetic_repo(self, repo: Path) -> str:
        self.git(repo, "init")
        src = repo / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "app.py").write_text("def answer():\n    return 41\n", encoding="utf-8")
        (src / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
        (src / "part2.py").write_text("def part2():\n    return 1\n", encoding="utf-8")
        (repo / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-m", "init synthetic repo")
        return self.git(repo, "rev-parse", "HEAD")

    def write_operator_configs(
        self,
        *,
        accept_policy=None,
        extra_verify_check: str = "assert '42' in pathlib.Path('src/app.py').read_text()",
        routing=None,
        lanes=None,
        limits=None,
        local_exec=None,
    ) -> None:
        if routing is None:
            routing = {
                "ratings": [
                    {
                        "id": "impl-codex", "source": "owner line", "task_type": "implement",
                        "agent": "codex", "family": "openai", "group": "openai",
                        "model": "gpt-5.4", "effort": "high", "priority": 0,
                    },
                    {
                        "id": "rev-claude", "source": "owner line", "task_type": "review",
                        "agent": "claude", "family": "anthropic", "group": "anthropic",
                        "model": "claude-sonnet-4-6", "effort": "high", "priority": 0,
                    },
                ],
                "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
                "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]},
                "model_tiers": {"gpt-5.4": "L"},
            }
        if lanes is None:
            lanes = {
                "stages": [
                    {"name": "build", "placement_constraint": "any"},
                    {"name": "review", "placement_constraint": "any"},
                ],
                "lanes": [
                    {
                        "id": "local_orca_worker", "agent": "codex", "account_lane": "codex",
                        "placement": "local", "priority": 1, "key": "direct", "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17, "REJECTED_PREFLIGHT"],
                        "probe": "fixture probe", "source": "plan §7",
                    },
                    {
                        "id": "local_audit", "agent": "claude", "account_lane": "claude",
                        "placement": "local", "priority": 1, "key": "direct", "status": "live",
                        "entry": "orca orchestration worker-start",
                        "submit_point": "orca_worker_start_invoked",
                        "reject_codes": [17, "REJECTED_PREFLIGHT"],
                        "probe": "fixture probe", "source": "plan §7",
                    },
                ],
            }
        if limits is None:
            limits = {
                "freshness_s": {"value": 600, "source": "default-unsourced"},
                "placement_exec_host": {"value": dict(DEFAULT_PLACEMENT_EXEC_HOST), "source": "fixture"},
                "local_workers": {"value": [2, 3], "source": "default-unsourced"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
                "external_procs": {"value": 12, "source": "default-unsourced"},
            }
        if local_exec is None:
            local_exec = {
                "repos": {self.REPO: str(self.repo_dir)},
                "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
                "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
                "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            }
        if accept_policy is None:
            accept_policy = {
                "repo": self.REPO,
                "verify_commands": [[sys.executable, "-c", f"import pathlib; {extra_verify_check}"]],
            }
        readings_map = {
            key: value for key, value in REPLAY_READINGS_MAP.items() if key != "valid"
        }
        if isinstance(routing, dict) and "native_cloud_local_ban" not in routing:
            routing = {**routing, "native_cloud_local_ban": {"cursor": ["replay"]}}
        for name, doc in (
            ("routing.json", routing),
            ("lanes.json", lanes),
            ("limits.json", limits),
            ("readings-map.json", readings_map),
            ("local-exec.json", local_exec),
            ("accept-policy.json", accept_policy),
        ):
            (self.config_dir / name).write_text(json.dumps(doc), encoding="utf-8")

    def fresh_snapshot(self):
        taken_at = datetime.now(timezone.utc).isoformat()
        return {
            "taken_at": taken_at,
            "remote_load": {"host": REMOTE_LOAD_HOST, "state": "ok", "load_1m": 0.5,
                            "taken_at": taken_at, "reason": None},
            "accounts": [
                {
                    "lane": "codex", "account": "acct-a1", "family": "openai", "group": "openai",
                    "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80},
                    "cooldown_until": None, "reset_at": None,
                },
                {
                    "lane": "claude", "account": "acct-d1", "family": "anthropic", "group": "anthropic",
                    "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 90},
                    "cooldown_until": None, "reset_at": None,
                },
            ],
            "key_allow": [],
            "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
        }

    def invoke(self, *args: str, runner=None, gateway_runner=None):
        out, err = io.StringIO(), io.StringIO()
        if args and args[0] == "report":
            report_runner = runner if runner is not None else self.make_runner()[0]
            with patch.object(exec_local, "default_runner", side_effect=report_runner), redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--state-dir", self.state, *args], runner=runner, gateway_runner=gateway_runner)
        else:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["--state-dir", self.state, *args], runner=runner, gateway_runner=gateway_runner)
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def intake_plan_claim(
        self,
        *,
        item_ref: str = "impl-1",
        owned_files=None,
        draft_split=None,
        required_checks=None,
        est_lines=None,
    ):
        handover = {
            "item_ref": item_ref,
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
        }
        if draft_split is not None:
            handover["draft_split"] = draft_split
        else:
            handover["owned_files"] = list(owned_files if owned_files is not None else ["src/app.py"])
        if required_checks is not None:
            handover["required_checks"] = list(required_checks)
        if est_lines is not None:
            handover["est_lines"] = est_lines
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", item_ref)[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual(code, 0)
        return rows[0]

    def route_node(self, node_id: str = "impl-1"):
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            return self.invoke("route", node_id)

    def make_runner(
        self,
        *,
        dispatch_id=None,
        pr_number: int = 77,
        worker_start_result=None,
        worker_start_exc=None,
        on_worker_start=None,
        workspace_root=None,
        use_git_worktree: bool = False,
        active_workers: int = 0,
        external_procs: int = 2,
    ):
        calls = []
        pushed = {}
        eff_did = self.DISPATCH_ID if dispatch_id is None else dispatch_id

        def _create_fake_orca_worktree(spec_path: str) -> str:
            spec_text = Path(spec_path).read_text(encoding="utf-8")
            meta = {}
            for line in spec_text.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            node_id = meta.get("node_id", "impl-1")
            task_id = meta.get("task_id", node_id)
            attempt_id = int(meta.get("attempt_id", "1"))
            is_readonly = meta.get("mode") == "read-only"
            if is_readonly:
                wt_dir = self.root / "orca-review-workspaces" / exec_local._safe_segment(node_id) / f"attempt-{attempt_id}"
            elif workspace_root is not None:
                wt_dir = Path(workspace_root) / exec_local._safe_segment(node_id) / f"attempt-{attempt_id}"
            else:
                wt_dir = self.root / "orca-workspaces" / exec_local._safe_segment(task_id) / exec_local._safe_segment(node_id) / f"attempt-{attempt_id}"
            if not wt_dir.exists():
                wt_dir.parent.mkdir(parents=True, exist_ok=True)
                if use_git_worktree:
                    wt_branch = f"orca-wt-{exec_local._safe_segment(node_id)}-{attempt_id}"
                    self.git(self.repo_dir, "worktree", "add", "-b", wt_branch, str(wt_dir), "HEAD")
                else:
                    subprocess.run(
                        ["git", "clone", "--no-local", "--no-hardlinks", str(self.repo_dir), str(wt_dir)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                    )
            return str(wt_dir)

        def runner(argv, cwd=None, env=None, timeout=None):
            argv = list(argv)
            # Contract probe commands mocked directly from shared orca_probe definitions.
            if argv[:4] == ["orca", "orchestration", "worker-start", "--help"]:
                return exec_local.CommandResult(0, orca_probe.build_fake_worker_start_help(), "")
            if argv[:3] == ["orca", "repo", "list"]:
                return exec_local.CommandResult(
                    0,
                    orca_probe.build_fake_repo_list_json([
                        {"id": self.REPO_PROJECT_ID, "path": str(self.repo_dir), "displayName": "synth-repo"}
                    ]),
                    "",
                )
            calls.append((argv, cwd))
            if argv[:3] == ["orca", "orchestration", "worker-release"]:
                return exec_local.CommandResult(0, "released\n", "")
            if argv[:3] == ["orca", "orchestration", "worker-start"]:
                if on_worker_start is not None:
                    on_worker_start(argv, cwd, env)
                if worker_start_exc is not None:
                    raise worker_start_exc
                if worker_start_result is not None:
                    return worker_start_result
                parsed_args, val_err = orca_probe.validate_worker_start_argv(argv, orca_cmd=argv[0])
                if val_err is not None or parsed_args is None:
                    return exec_local.CommandResult(1, "", f"error_code={val_err or 'invalid_arguments'}")
                workspace = _create_fake_orca_worktree(parsed_args["--spec-file"])
                repo_id = orca_probe.extract_repo_project_id(parsed_args["--repo"]) or self.REPO_PROJECT_ID
                receipt_line = orca_probe.format_receipt_line(
                    eff_did,
                    agent=parsed_args["--agent"],
                    model=parsed_args["--model"],
                    workspace=f"{repo_id}::{workspace}",
                )
                return exec_local.CommandResult(0, receipt_line + "\n", "")
            if argv[:3] == ["orca", "orchestration", "worker-list"]:
                workers = [
                    {"dispatchId": f"w-{i}", "host": "local", "terminalState": "active", "state": "running"}
                    for i in range(active_workers)
                ]
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"workers": workers}}), "")
            if argv and argv[0] == "ps":
                if "pid=,stat=,comm=" in argv:
                    return exec_local.CommandResult(0, "".join(f"{100 + i} S claude\n" for i in range(external_procs)), "")
                return exec_local.CommandResult(0, "".join(f"{100 + i} claude --agent\n" for i in range(external_procs)), "")
            if argv[:1] == ["git"]:
                if "push" in argv:
                    repo_path = argv[argv.index("-C") + 1]
                    refspec = argv[-1]
                    src_ref, dst_ref = (refspec.split(":", 1) if ":" in refspec else ("HEAD", refspec))
                    branch_ref = dst_ref.replace("refs/heads/", "", 1)
                    pushed[branch_ref] = self.git(Path(repo_path), "rev-parse", src_ref or "HEAD")
                    return exec_local.CommandResult(0, "", "")
                if "ls-remote" in argv:
                    ref = argv[-1]
                    branch_name = ref.split("refs/heads/", 1)[-1]
                    sha = pushed.get(branch_name, "")
                    return exec_local.CommandResult(0, f"{sha}\t{ref}\n" if sha else "", "")
                proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                return exec_local.CommandResult(proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"))
            if argv[:3] == ["gh", "pr", "create"]:
                return exec_local.CommandResult(0, f"https://github.com/{self.REPO}/pull/{pr_number}\n", "")
            if argv[:3] == ["gh", "pr", "view"]:
                owner, name = self.REPO.split("/", 1)
                branch_name = next(iter(pushed.keys()), "workro/impl-1")
                if "--head" in argv:
                    branch_name = argv[argv.index("--head") + 1]
                elif len(pushed) == 1:
                    branch_name = next(iter(pushed.keys()))
                else:
                    branch_name = list(pushed.keys())[-1]
                sha = pushed.get(branch_name, "")
                return exec_local.CommandResult(
                    0,
                    json.dumps({
                        "number": pr_number,
                        "url": f"https://github.com/{self.REPO}/pull/{pr_number}",
                        "headRefOid": sha,
                        "headRefName": branch_name,
                        "baseRefName": "main",
                        "headRepository": {"name": name},
                        "headRepositoryOwner": {"login": owner},
                        "isCrossRepository": False,
                        "state": "OPEN",
                    }),
                    "",
                )
            proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return exec_local.CommandResult(proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"))

        return runner, calls

    def seed_trusted_review(self, worktree_path: Path, tip_sha: str, review_node: str = "rev-1", *, base_sha=None) -> str:
        eff_base = base_sha or self.base_sha
        diff_sha, diff_text, diff_err = workro_accept.compute_diff_sha256(worktree_path, eff_base, tip_sha)
        self.assertIsNone(diff_err)
        ledger = Ledger(self.state)
        cap = workro_accept.capture_review_audit(
            ledger=ledger,
            node=review_node,
            session=f"sess-{review_node}",
            repo=self.REPO,
            base_sha=eff_base,
            tip_sha=tip_sha,
            diff_sha256=diff_sha,
            audit_argv=["/opt/workro-example/bin/audit-entry.sh", "--dump"],
            runner=lambda argv, cwd=None, env=None, timeout=None: workro_accept.CommandResult(
                0,
                json.dumps({
                    "session": f"sess-{review_node}", "node": review_node, "repo": self.REPO,
                    "base": eff_base, "tip": tip_sha, "diff_sha256": diff_sha,
                    "commands": [{"command": f"git diff {eff_base}..{tip_sha}", "exit_code": 0, "stdout": diff_text}],
                    "model_identity": {"requested": "claude-sonnet-4-6", "served": "claude-sonnet-4-6", "swapped": False},
                }),
                "",
            ),
        )
        self.assertTrue(cap.ok, cap)
        review_wt = self.root / f"review-wt-{review_node}-{tip_sha[:8]}"
        subprocess.run(
            ["git", "clone", "--no-local", "--no-hardlinks", str(worktree_path), str(review_wt)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        self.git(review_wt, "checkout", "--detach", tip_sha)
        (review_wt / "verdict.json").write_text(
            json.dumps({"repo": self.REPO, "base": eff_base, "tip": tip_sha, "diff_sha256": diff_sha, "verdict": "approve"}),
            encoding="utf-8",
        )
        acc = workro_accept.accept_worker_result(
            ledger=ledger, worker_path=review_wt, repo=self.REPO, base_sha=eff_base,
            owned_files=[], node=review_node, readonly=True, verdict_file="verdict.json",
            expected_tip=tip_sha, node_type="review",
            routing={"placement": "local_audit", "agent": "claude", "model": "claude-sonnet-4-6", "effort": "high", "account": "acct-d1", "family": "anthropic"},
        )
        self.assertTrue(acc.ok, acc)
        return diff_sha

    def run_to_accept(
        self,
        *,
        node_id: str = "impl-1",
        edit_rel: str = "src/app.py",
        edit_text: str = "def answer():\n    return 42\n",
        review_node: str = "rev-1",
        dispatch_id=None,
        pr_number: int = 77,
        runner=None,
        required_checks=None,
        intake: bool = True,
    ):
        eff_did = self.DISPATCH_ID if dispatch_id is None else dispatch_id
        calls = []
        if runner is None:
            runner, calls = self.make_runner(dispatch_id=eff_did, pr_number=pr_number)
        if intake:
            self.intake_plan_claim(item_ref=node_id, owned_files=[edit_rel], required_checks=required_checks)
        self.assertEqual(self.route_node(node_id)[0], 0)
        code, rows, _ = self.invoke("dispatch", node_id, "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / edit_rel).write_text(edit_text, encoding="utf-8")
        self.git(wt, "add", edit_rel)
        self.git(wt, "commit", "-m", f"implement {node_id}")
        tip_sha = self.git(wt, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": eff_did, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", node_id, "--file", str(self.report_file))[0], 0)
        self.seed_trusted_review(wt, tip_sha, review_node=review_node)
        acc_code, acc_rows, _ = self.invoke("accept", node_id, "--review-node", review_node, runner=runner)
        self.assertEqual(acc_code, 0, acc_rows)
        return wt, tip_sha, runner, calls
