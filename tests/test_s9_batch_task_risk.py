"""Sprint-9 tests for per-task risk propagation, fallback, and preflight validation in batch runs."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import shlex
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"

from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
from tests.test_workro_run import _isolated_checkout  # noqa: E402
from workro import orca_probe, plan_check  # noqa: E402

REPO_KEY = "org-x/repo-y"
PROJ_ID = "proj_risk_0001"
TIP_SHA = "e" * 40


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "note.txt").write_text("hello\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(repo_dir.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()


STUB_ORCA_TEMPLATE = '''#!{python}
import json, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(cfg["help_text"])
    raise SystemExit(0)
if args[:2] == ["repo", "list"]:
    print(json.dumps({{"id": "req_1", "ok": True, "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["repo_path"]}}], "repoIconIds": {{}}}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_risk_1", "state": "succeeded"}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "inbox"]:
    inbox_dir = Path(cfg["inbox_dir"])
    msgs = [{{"type": "worker_done", "payload": p.read_text(encoding="utf-8")}} for p in sorted(inbox_dir.glob("*.json"))]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)
print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''

STUB_WORKRO_TEMPLATE = '''#!{python}
import json, os, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import cli, exec_local, ledger, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
state_dir = None
if len(args) >= 2 and args[0] == "--state-dir":
    state_dir = args[1]
    args = args[2:]

cmd = args[0] if args else ""
ho_dir = Path(state_dir) / "stub-ho"
ho_dir.mkdir(parents=True, exist_ok=True)
inbox_dir = Path(cfg["inbox_dir"])
inbox_dir.mkdir(parents=True, exist_ok=True)
history = ledger.Ledger(state_dir)


def review_family(ho):
    role = ho.get("review_role")
    if role == "blind_secondary":
        return "fam-c"
    return "fam-b"


if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if not schema.validate(doc, cli.HANDOVER):
        print(json.dumps({{"error": "invalid handover"}}))
        raise SystemExit(2)
    nid = doc["item_ref"]
    exec_local._atomic_write_bytes(str(ho_dir / f"{{nid}}.json"), (json.dumps(doc) + "\\n").encode("utf-8"))
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    print(json.dumps({{"accepted": True, "nodes": [nid]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE", "")
    print(json.dumps({{"claimable": True, "node": nid, "attempt": 1, "fence": 1}}))
elif cmd == "route":
    nid = args[1]
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    family = review_family(ho) if ho["kind"] == "review" else "fam-a"
    print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": family, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))
elif cmd == "dispatch":
    nid = args[1]
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    is_rev = ho["kind"] == "review"
    did = f"ctx_{{nid.replace('-', '_')}}"
    wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]
    fam = review_family(ho) if is_rev else "fam-a"
    history.append({{
        "type": "submit",
        "node": nid,
        "status": "submitted",
        "worktree_path": wt,
        "sha": ho["base_sha"],
        "family": fam,
        "risk": ho["risk_tier"],
        "sample_ref": did,
    }})
    payload = {{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded"}}
    if is_rev:
        vp = exec_local.verdict_path_for(state_dir, nid, nid, 1)
        Path(vp).parent.mkdir(parents=True, exist_ok=True)
        exec_local._atomic_write_bytes(
            vp,
            json.dumps({{
                "repo": ho["repo"],
                "base": ho["base_sha"],
                "tip": cfg["tip_sha"],
                "diff_sha256": "c" * 64,
                "verdict": "approve",
            }}).encode("utf-8"),
        )
        payload["reportPath"] = vp
    exec_local._atomic_write_bytes(str(inbox_dir / f"{{did}}.json"), json.dumps(payload).encode("utf-8"))
    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    fam = review_family(ho) if ho["kind"] == "review" else "fam-a"
    ev = {{"type": "receipt", "node": nid, "status": "completed", "sha": ho["base_sha"], "family": fam, "exit_code": 0}}
    if ho["kind"] == "implement":
        ev["commit"] = cfg["tip_sha"]
    else:
        rel_rp = "reports/" + nid + "/attempt-1.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        exec_local._atomic_write_bytes(str(dest_rp), Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    history.append(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "accept":
    print(json.dumps({{"accepted": True, "ok": True, "node": args[1]}}))
elif cmd == "open-pr":
    print(json.dumps({{"opened": True, "ok": True, "node": args[1]}}))
else:
    print(json.dumps({{"error": "unknown cmd " + cmd}}))
    raise SystemExit(2)
'''


class BatchTaskRiskTests(unittest.TestCase):
    """Verify per-task risk propagation, global fallback, and preflight rejection."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-risk-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.writer_wt = self.tmp / "wt-writer"
        self.writer_wt.mkdir()
        self.review_wt = self.tmp / "wt-review"
        self.review_wt.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.driver = _isolated_checkout(self.tmp)
        self.stub_bin = self.tmp / "bin"
        self.inbox_dir = self.tmp / "inbox"
        self.inbox_dir.mkdir()
        self.orca_log = self.tmp / "orca.log"
        self.workro_log = self.tmp / "workro.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.workro_state = self.tmp / "workro-state.json"
        (self.tmp / "task.txt").write_text("Synthetic batch risk task body.\n", encoding="utf-8")

        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "repo_push_urls": {REPO_KEY: f"file://{self.tmp}/remote.git"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["true"]}}}),
            encoding="utf-8",
        )
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        self.orca_state.write_text(
            json.dumps({
                "proj_id": PROJ_ID,
                "repo_path": str(self.repo_dir),
                "help_text": orca_probe.build_fake_worker_start_help(),
                "inbox_dir": str(self.inbox_dir),
            }),
            encoding="utf-8",
        )
        self.workro_state.write_text(
            json.dumps({
                "writer_wt": str(self.writer_wt),
                "review_wt": str(self.review_wt),
                "tip_sha": TIP_SHA,
                "inbox_dir": str(self.inbox_dir),
            }),
            encoding="utf-8",
        )
        _write_exec(
            self.stub_bin / "orca",
            STUB_ORCA_TEMPLATE.format(
                python=sys.executable,
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
            ),
        )
        _write_exec(
            self.stub_bin / "workro",
            STUB_WORKRO_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.workro_state),
                log_file=str(self.workro_log),
            ),
        )

    def _env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")
        }
        env["HOME"] = str(self.tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _reset_run_artifacts(self) -> None:
        self.orca_log.unlink(missing_ok=True)
        self.workro_log.unlink(missing_ok=True)
        shutil.rmtree(self.state_dir, ignore_errors=True)
        for item in self.inbox_dir.glob("*.json"):
            item.unlink()

    def _write_spec(self, name: str, payload: dict) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _run_specs(
        self,
        spec_paths: list[Path],
        *,
        risk: str | None = None,
        run_id: str = "brk",
    ) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            "-I",
            "-B",
            str(self.driver),
            "--repo",
            REPO_KEY,
            "--data-level",
            "normal",
            "--state-dir",
            str(self.state_dir),
            "--run-id",
            run_id,
            "--poll-interval",
            "0.01",
            "--timeout",
            "10",
            "--scope-check-off",
        ]
        if risk is not None:
            cmd.extend(["--risk", risk])
        for sp in spec_paths:
            cmd.extend(["--task-spec", str(sp)])
        return subprocess.run(cmd, env=self._env(), text=True, capture_output=True, check=False, timeout=120)

    def _handover_dir(self) -> Path:
        return self.state_dir / "stub-ho"

    def _read_handover(self, nid: str) -> dict:
        return json.loads((self._handover_dir() / f"{nid}.json").read_text(encoding="utf-8"))

    def _assert_single_review_tier(self, rid: str, expected_risk: str) -> None:
        impl_ho = self._read_handover(f"{rid}-impl")
        rev_ho = self._read_handover(f"{rid}-rev")
        self.assertEqual(impl_ho["kind"], "implement")
        self.assertEqual(impl_ho["risk_tier"], expected_risk)
        self.assertEqual(rev_ho["kind"], "review")
        self.assertEqual(rev_ho["risk_tier"], expected_risk)
        self.assertEqual(rev_ho["writer_node"]["risk"], expected_risk)
        self.assertNotIn("review_role", rev_ho)
        self.assertFalse((self._handover_dir() / f"{rid}-rev-blind_primary.json").exists())
        self.assertFalse((self._handover_dir() / f"{rid}-rev-blind_secondary.json").exists())

    def _assert_high_risk_review_tier(self, rid: str) -> None:
        impl_ho = self._read_handover(f"{rid}-impl")
        self.assertEqual(impl_ho["kind"], "implement")
        self.assertEqual(impl_ho["risk_tier"], "high")
        self.assertFalse((self._handover_dir() / f"{rid}-rev.json").exists())
        for role in ("blind_primary", "blind_secondary"):
            rev_ho = self._read_handover(f"{rid}-rev-{role}")
            self.assertEqual(rev_ho["kind"], "review")
            self.assertEqual(rev_ho["risk_tier"], "high")
            self.assertEqual(rev_ho["review_role"], role)
            self.assertEqual(rev_ho["writer_node"]["risk"], "high")

    def test_case1_mixed_small_and_high_tasks_use_own_risk_and_review_tier(self) -> None:
        small_spec = self._write_spec("task-small.json", {
            "id": "task-small",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Small risk task",
            "risk": "small",
        })
        high_spec = self._write_spec("task-high.json", {
            "id": "task-high",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "High risk task",
            "risk": "high",
        })

        for global_risk, run_id in ((None, "mixdef"), ("normal", "mixnorm")):
            with self.subTest(global_risk=global_risk):
                self._reset_run_artifacts()
                proc = self._run_specs([small_spec, high_spec], risk=global_risk, run_id=run_id)
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                self._assert_single_review_tier(f"{run_id}-1", "small")
                self._assert_high_risk_review_tier(f"{run_id}-2")

    def test_case2_task_without_risk_uses_global_risk_value(self) -> None:
        plain_spec = self._write_spec("task-default.json", {
            "id": "task-default",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Task without explicit risk",
        })

        for global_risk, expected_risk, run_id in (
            (None, "small", "fbdef"),
            ("normal", "normal", "fbnorm"),
            ("high", "high", "fbhigh"),
        ):
            with self.subTest(global_risk=global_risk):
                self._reset_run_artifacts()
                proc = self._run_specs([plain_spec], risk=global_risk, run_id=run_id)
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                if expected_risk == "high":
                    self._assert_high_risk_review_tier(f"{run_id}-1")
                else:
                    self._assert_single_review_tier(f"{run_id}-1", expected_risk)

        # Mixed batch under global --risk high: explicit small overrides, omitted inherits high.
        small_spec = self._write_spec("task-small-override.json", {
            "id": "task-small-override",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "Explicit small task",
            "risk": "small",
        })
        self._reset_run_artifacts()
        proc = self._run_specs([small_spec, plain_spec], risk="high", run_id="fbmix")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self._assert_single_review_tier("fbmix-1", "small")
        self._assert_high_risk_review_tier("fbmix-2")

    def test_case3_invalid_spec_risk_rejects_batch_in_preflight_before_any_task_starts(self) -> None:
        valid_spec = self._write_spec("task-valid.json", {
            "id": "task-valid",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Valid sibling task",
            "risk": "small",
        })

        invalid_values = [
            ("urgent", "urgent"),
            ("empty", ""),
            ("null", None),
            ("int", 1),
            ("bool", True),
            ("list", ["high"]),
            ("upper", "HIGH"),
            ("whitespace", " small "),
        ]
        for label, bad_risk in invalid_values:
            for bad_first in (False, True):
                with self.subTest(case=label, bad_first=bad_first):
                    self._reset_run_artifacts()
                    bad_spec = self._write_spec("task-urgent.json", {
                        "id": "task-urgent",
                        "task_file": "task.txt",
                        "allowed_files": ["b.txt"],
                        "verify": ["true"],
                        "title": "Urgent invalid task",
                        "risk": bad_risk,
                    })
                    pair = [bad_spec, valid_spec] if bad_first else [valid_spec, bad_spec]
                    proc = self._run_specs(pair, risk="small", run_id="bad")
                    self.assertNotEqual(proc.returncode, 0, msg=f"accepted invalid risk {bad_risk!r}")
                    self.assertIn("risk", proc.stderr)
                    self.assertIn("task-urgent", proc.stderr)
                    self.assertFalse(self.workro_log.exists(), "workro must not run on invalid risk")
                    self.assertFalse(self.orca_log.exists(), "orca must not run on invalid risk")
                    self.assertFalse((self.state_dir / "ledger.jsonl").exists(), "ledger must not be written")

        # Spec without explicit id still names the task (filename and title) on rejection.
        self._reset_run_artifacts()
        unnamed_bad = self._write_spec("unnamed-urgent.json", {
            "task_file": "task.txt",
            "allowed_files": ["c.txt"],
            "verify": ["true"],
            "title": "deploy-prod-urgent",
            "risk": "urgent",
        })
        proc = self._run_specs([valid_spec, unnamed_bad], risk="small", run_id="badunnamed")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unnamed-urgent.json", proc.stderr)
        self.assertIn("deploy-prod-urgent", proc.stderr)
        self.assertIn("urgent", proc.stderr)
        self.assertFalse(self.workro_log.exists())
        self.assertFalse(self.orca_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        # Dependency batch with invalid risk also rejects before any ledger/metadata write or task start.
        self._reset_run_artifacts()
        parent_spec = self._write_spec("dep-parent.json", {
            "id": "dep-parent",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Parent task",
            "risk": "small",
            "owned_interfaces": ["api.parent"],
            "depends_on": [],
        })
        child_bad_spec = self._write_spec("dep-child-bad.json", {
            "id": "dep-child-bad",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "Child bad risk task",
            "risk": "urgent",
            "imports": ["api.parent"],
            "depends_on": [{"id": "dep-parent", "evidence": {"kind": "interface", "ref": "api.parent"}}],
        })
        proc = self._run_specs([parent_spec, child_bad_spec], risk="small", run_id="baddep")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dep-child-bad", proc.stderr)
        self.assertIn("urgent", proc.stderr)
        self.assertFalse(self.workro_log.exists())
        self.assertFalse(self.orca_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())
        self.assertFalse((self.state_dir / "run-metadata.json").exists())

    def test_run_task_specs_passes_args_risk_and_cmd_flag_directly(self) -> None:
        s_small = self._write_spec("direct-small.json", {
            "id": "direct-small",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Direct small",
            "risk": "small",
        })
        s_high = self._write_spec("direct-high.json", {
            "id": "direct-high",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "Direct high",
            "risk": "high",
        })
        s_default = self._write_spec("direct-default.json", {
            "id": "direct-default",
            "task_file": "task.txt",
            "allowed_files": ["c.txt"],
            "verify": ["true"],
            "title": "Direct default",
        })

        seen: dict[str, tuple[str, str]] = {}

        def fake_run_task(args, raw_argv, batch=False):
            self.assertTrue(batch)
            cmd_risk = raw_argv[raw_argv.index("--risk") + 1]
            seen[args.title] = (args.risk, cmd_risk)
            return TIP_SHA

        ns = argparse.Namespace(
            task_spec=[str(s_small), str(s_high), str(s_default)],
            repo=REPO_KEY,
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            risk="normal",
            run_id="direct",
            base_branch="main",
            base_sha=None,
            plan_file=None,
            poll_interval=0.01,
            timeout=10.0,
            implement_placement=None,
            no_rework=False,
            scope_check_off=True,
            no_auto_merge=False,
            retry_failed=False,
        )
        with redirect_stdout(io.StringIO()):
            ok = plan_check.run_task_specs(
                ns,
                ["--repo", REPO_KEY, "--data-level", "normal", "--risk", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                fake_run_task,
                ThreadPoolExecutor,
                Mock(),
            )
        self.assertTrue(ok)
        self.assertEqual(seen, {
            "Direct small": ("small", "small"),
            "Direct high": ("high", "high"),
            "Direct default": ("normal", "normal"),
        })

        # Dependency batch also carries each task's own risk (and falls back when omitted).
        dep_parent = self._write_spec("dag-parent.json", {
            "id": "dag-parent",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "DAG parent",
            "risk": "small",
            "owned_interfaces": ["api.dag_parent"],
            "depends_on": [],
        })
        dep_child = self._write_spec("dag-child.json", {
            "id": "dag-child",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "DAG child",
            "risk": "high",
            "imports": ["api.dag_parent"],
            "depends_on": [{"id": "dag-parent", "evidence": {"kind": "interface", "ref": "api.dag_parent"}}],
        })
        seen.clear()
        self._reset_run_artifacts()
        ns_dag = argparse.Namespace(**vars(ns))
        ns_dag.task_spec = [str(dep_parent), str(dep_child)]
        ns_dag.run_id = "dagdirect"
        with redirect_stdout(io.StringIO()):
            ok_dag = plan_check.run_task_specs(
                ns_dag,
                ["--repo", REPO_KEY, "--data-level", "normal", "--risk", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                fake_run_task,
                ThreadPoolExecutor,
                Mock(),
            )
        self.assertTrue(ok_dag)
        self.assertEqual(seen, {
            "DAG parent": ("small", "small"),
            "DAG child": ("high", "high"),
        })

        # Invalid risk rejects before fake_run_task is called at all.
        s_bad = self._write_spec("direct-bad.json", {
            "id": "direct-bad",
            "task_file": "task.txt",
            "allowed_files": ["d.txt"],
            "verify": ["true"],
            "title": "Direct bad",
            "risk": "urgent",
        })
        spy = Mock(return_value=TIP_SHA)
        ns_bad = argparse.Namespace(**vars(ns))
        ns_bad.task_spec = [str(s_small), str(s_bad)]
        with self.assertRaisesRegex(ValueError, r"direct-bad.*invalid risk.*'urgent'"):
            plan_check.run_task_specs(
                ns_bad,
                ["--repo", REPO_KEY, "--data-level", "normal", "--risk", "normal"],
                ("normal", "local_only", "phi"),
                self.driver,
                spy,
                ThreadPoolExecutor,
                Mock(),
            )
        spy.assert_not_called()

    def test_independent_batch_failure_resume_command_preserves_no_auto_merge(self) -> None:
        s_ok = self._write_spec("noam-ok.json", {
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "Ok task",
        })
        s_fail = self._write_spec("noam-fail.json", {
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "Fail task",
        })

        def fake_run_task(args, raw_argv, batch=False):
            if args.title == "Fail task":
                raise RuntimeError("simulated failure")
            return TIP_SHA

        base_ns = dict(
            task_spec=[str(s_ok), str(s_fail)],
            repo=REPO_KEY,
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            risk="normal",
            base_branch="main",
            base_sha=None,
            plan_file=None,
            poll_interval=0.01,
            timeout=10.0,
            implement_placement=None,
            no_rework=False,
            scope_check_off=False,
            retry_failed=False,
        )
        for no_auto_merge, run_id in ((True, "noam-on"), (False, "noam-off")):
            with self.subTest(no_auto_merge=no_auto_merge):
                stderr = io.StringIO()
                ns = argparse.Namespace(**base_ns, run_id=run_id, no_auto_merge=no_auto_merge)
                raw_argv = ["--repo", REPO_KEY, "--data-level", "normal", "--risk", "normal"]
                if no_auto_merge:
                    raw_argv.append("--no-auto-merge")
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    ok = plan_check.run_task_specs(
                        ns,
                        raw_argv,
                        ("normal", "local_only", "phi"),
                        self.driver,
                        fake_run_task,
                        ThreadPoolExecutor,
                        Mock(),
                    )
                self.assertFalse(ok)
                err = stderr.getvalue()
                prefix = f"[{run_id}-2] Next command:"
                next_lines = [ln for ln in err.splitlines() if ln.startswith(prefix)]
                self.assertEqual(len(next_lines), 1, err)
                toks = shlex.split(next_lines[0].split("Next command:", 1)[1].strip())
                count = toks.count("--no-auto-merge")
                if no_auto_merge:
                    self.assertEqual(count, 1, toks)
                else:
                    self.assertEqual(count, 0, toks)

    def test_dependency_batch_failure_resume_command_unchanged_with_no_auto_merge(self) -> None:
        dep_parent = self._write_spec("noam-dag-parent.json", {
            "id": "noam-dag-parent",
            "task_file": "task.txt",
            "allowed_files": ["a.txt"],
            "verify": ["true"],
            "title": "DAG parent fail",
            "owned_interfaces": ["api.noam_dag"],
            "depends_on": [],
        })
        dep_child = self._write_spec("noam-dag-child.json", {
            "id": "noam-dag-child",
            "task_file": "task.txt",
            "allowed_files": ["b.txt"],
            "verify": ["true"],
            "title": "DAG child",
            "imports": ["api.noam_dag"],
            "depends_on": [{"id": "noam-dag-parent", "evidence": {"kind": "interface", "ref": "api.noam_dag"}}],
        })

        def fake_run_task(args, raw_argv, batch=False):
            if args.title == "DAG parent fail":
                raise RuntimeError("simulated failure")
            return TIP_SHA

        stderr = io.StringIO()
        ns = argparse.Namespace(
            task_spec=[str(dep_parent), str(dep_child)],
            repo=REPO_KEY,
            data_level="normal",
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            risk="normal",
            run_id="noam-dag",
            base_branch="main",
            base_sha=None,
            plan_file=None,
            poll_interval=0.01,
            timeout=10.0,
            implement_placement=None,
            no_rework=False,
            scope_check_off=False,
            no_auto_merge=True,
            retry_failed=False,
        )
        raw_argv = ["--repo", REPO_KEY, "--data-level", "normal", "--risk", "normal", "--no-auto-merge"]
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            ok = plan_check.run_task_specs(
                ns,
                raw_argv,
                ("normal", "local_only", "phi"),
                self.driver,
                fake_run_task,
                ThreadPoolExecutor,
                Mock(),
            )
        self.assertFalse(ok)
        err = stderr.getvalue()
        prefix = "[noam-dag-1] Next command:"
        next_lines = [ln for ln in err.splitlines() if ln.startswith(prefix)]
        self.assertEqual(len(next_lines), 1, err)
        toks = shlex.split(next_lines[0].split("Next command:", 1)[1].strip())
        self.assertEqual(toks.count("--no-auto-merge"), 1, toks)
        self.assertIn("--run-id", toks)
        self.assertEqual(toks[toks.index("--run-id") + 1], "noam-dag")


if __name__ == "__main__":
    unittest.main()
