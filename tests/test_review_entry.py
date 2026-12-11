"""Tests for script-based review adapter (review_entry)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests import config_test_dir
from tests.test_accept import FakeRunner as AcceptFakeRunner
from tests.test_exec_local import (
    LANE_AUDIT,
    TEST_ALLOWED_MODELS,
    _FakeEnv,
    _make_fake_runner,
    _make_valid_dispatch,
    execute_local,
    validate_dispatch,
)
from workro import review_entry as re
from workro.accept import inspect_worktree
from workro.dispatch import adapt_command_runner
from workro.exec_local import default_runner


def _write_fake_audit(root: Path, *, rc: int, payload: dict) -> Path:
    script = root / f"fake-audit-{rc}.sh"
    script.write_text(
        "#!/bin/sh\n"
        "rc=\"$FAKE_RC\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    --findings-file) out=\"$2\"; shift 2;;\n"
        "    *) shift;;\n"
        "  esac\n"
        "done\n"
        "if [ -n \"$out\" ] && [ -n \"$FAKE_JSON\" ]; then printf '%s' \"$FAKE_JSON\" > \"$out\"; fi\n"
        "exit \"$rc\"\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    os.environ["FAKE_RC"] = str(rc)
    os.environ["FAKE_JSON"] = json.dumps(payload, separators=(",", ":"))
    return script


def _prepare_case(test: unittest.TestCase) -> tuple[Path, Path, Path, Path]:
    td = config_test_dir()
    test.addCleanup(td.cleanup)
    root = Path(td.name)
    cfg = root / "config"
    cfg.mkdir()
    (root / "repo").mkdir()
    (root / "repo" / "f.txt").write_text("x\n", encoding="utf-8")
    return root, cfg, root / "findings.json", root / "verdict.json"


class ReviewEntryMappingTests(unittest.TestCase):
    def test_missing_config_and_script_refused(self) -> None:
        root, cfg, findings, verdict = _prepare_case(self)
        (cfg / "local-exec.json").write_text(json.dumps({"entries": {}}), encoding="utf-8")
        res = re.run_review(
            base="b", cwd=str(root / "repo"), findings_file=str(findings), verdict_file=str(verdict),
            repo="o/r", tip="t", diff_sha256="d" * 64, config_dir=str(cfg),
        )
        self.assertEqual(res.status, "refused")
        missing = root / "missing-script.sh"
        (cfg / "local-exec.json").write_text(
            json.dumps({"entries": {"review_script": str(missing), "review_reviewer": "cfg-reviewer"}}), encoding="utf-8",
        )
        res2 = re.run_review(
            base="b", cwd=str(root / "repo"), findings_file=str(findings), verdict_file=str(verdict),
            repo="o/r", tip="t", diff_sha256="d" * 64, config_dir=str(cfg),
        )
        self.assertEqual((res2.status, res2.reason), ("refused", "missing_review_script"))

    def test_rc0_findings_error_uses_nonzero_exit(self) -> None:
        root, cfg, findings, verdict = _prepare_case(self)
        noop = root / "noop-audit.sh"
        noop.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        noop.chmod(0o755)
        (cfg / "local-exec.json").write_text(
            json.dumps({"entries": {"review_script": str(noop), "review_reviewer": "operator-reviewer"}}), encoding="utf-8",
        )
        rr = re.run_review(
            base="a" * 40, cwd=str(root / "repo"), findings_file=str(findings), verdict_file=str(verdict),
            repo="owner/repo", tip="b" * 40, diff_sha256="c" * 64, config_dir=str(cfg),
        )
        self.assertEqual((rr.status, rr.exit_code, rr.retryable), ("failed", 1, True))

    def test_fake_script_exit_codes_and_findings(self) -> None:
        root, cfg, _findings, _verdict = _prepare_case(self)
        base, tip, diff = "aaaa" * 10, "bbbb" * 10, "c" * 64
        script = _write_fake_audit(root, rc=0, payload={"verdict": "approve"})
        (cfg / "local-exec.json").write_text(
            json.dumps({"entries": {"review_script": str(script), "review_reviewer": "operator-reviewer"}}), encoding="utf-8",
        )
        ok = re.run_review(
            base=base, cwd=str(root / "repo"), findings_file=str(root / "findings.json"),
            verdict_file=str(root / "verdict.json"), repo="owner/repo", tip=tip, diff_sha256=diff,
            config_dir=str(cfg),
        )
        self.assertEqual(ok.status, "completed")
        self.assertTrue(ok.go)
        self.assertEqual(json.loads((root / "verdict.json").read_text(encoding="utf-8"))["verdict"], "approve")

        for code, retry, reason in (
            (3, False, "review_already_reviewed"), (7, False, "review_scope_drift"), (8, False, "review_round_cap"),
            (4, True, "review_no_valid_verdict"), (5, True, "review_model_unconfirmed"), (22, True, "review_environment"),
        ):
            with self.subTest(code=code):
                script_n = _write_fake_audit(root, rc=code, payload={})
                (cfg / "local-exec.json").write_text(
                    json.dumps({"entries": {"review_script": str(script_n), "review_reviewer": "operator-reviewer"}}),
                    encoding="utf-8",
                )
                rr = re.run_review(
                    base=base, cwd=str(root / "repo"), findings_file=str(root / f"f-{code}.json"),
                    verdict_file=str(root / f"v-{code}.json"), repo="owner/repo", tip=tip, diff_sha256=diff,
                    config_dir=str(cfg),
                )
                self.assertEqual((rr.status, rr.retryable, rr.reason), ("failed", retry, reason))
                if retry:
                    self.assertNotEqual(rr.exit_code, 0)

        for payload_v, expect_go, expect_verdict in (
            ({"verdict": "needs-attention", "findings": [{"severity": "low"}]}, True, "approve"),
            ({"verdict": "needs-attention", "findings": [{"severity": "high"}]}, False, "reject"),
        ):
            tag = "low" if expect_go else "high"
            script_t = _write_fake_audit(root, rc=0, payload=payload_v)
            (cfg / "local-exec.json").write_text(
                json.dumps({"entries": {"review_script": str(script_t), "review_reviewer": "operator-reviewer"}}),
                encoding="utf-8",
            )
            rr_t = re.run_review(
                base=base, cwd=str(root / "repo"), findings_file=str(root / f"f-{tag}.json"),
                verdict_file=str(root / f"v-{tag}.json"), repo="owner/repo", tip=tip, diff_sha256=diff,
                config_dir=str(cfg),
            )
            self.assertEqual(rr_t.go, expect_go)
            self.assertEqual(json.loads((root / f"v-{tag}.json").read_text())["verdict"], expect_verdict)


def _init_git_repo(path: Path) -> tuple[str, str]:
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, text=True, env=git_env,
        )
        return proc.stdout.strip()

    git("init", "-b", "main")
    (path / "f.txt").write_text("base\n", encoding="utf-8")
    (path / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
    git("add", "f.txt", "AGENTS.md")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    (path / "f.txt").write_text("tip\n", encoding="utf-8")
    git("add", "f.txt")
    git("commit", "-m", "tip")
    tip_sha = git("rev-parse", "HEAD")
    return base_sha, tip_sha


class ScriptReviewIntegrationTest(unittest.TestCase):
    def test_execute_local_script_review_through_accept(self) -> None:
        for use_adapted in (False, True):
            with self.subTest(use_adapted=use_adapted), config_test_dir() as td:
                h = _FakeEnv(Path(td))
                script = _write_fake_audit(h.root, rc=0, payload={"verdict": "approve"})
                entry = f"{script} review"
                lanes = json.loads((h.config_dir / "lanes.json").read_text(encoding="utf-8"))
                for lane in lanes["lanes"]:
                    if lane["id"] == LANE_AUDIT:
                        lane["entry"] = entry
                        lane["submit_point"] = "audit_entry_invoked"
                (h.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
                h.write_exec_config(
                    entries={"review_script": str(script), "review_reviewer": "lane-reviewer", "orca_cmd": "orca", "git_cmd": "git"},
                    repo_selectors={"owner/demo-repo": "id:repo_synth_rev"},
                )
                writer_wt = h.root / "writer-wt"
                writer_wt.mkdir()
                base_sha, tip_sha = _init_git_repo(writer_wt)
                diff_text = subprocess.run(
                    ["git", "-C", str(writer_wt), "diff", base_sha, tip_sha],
                    check=True, capture_output=True, text=True,
                ).stdout
                infra_runner = _make_fake_runner(h, registered_project_ids=("repo_synth_rev",))

                def runner(argv, *, cwd=None, env=None, timeout=None):
                    cmd = list(argv)
                    if cmd and (cmd[0] == str(script) or (cmd[0] == "git" and "-C" in cmd)):
                        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                    return infra_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                if use_adapted:
                    runner = adapt_command_runner(runner)

                common = {
                    "graph": "task-demo-1", "feature": "task-demo-1", "attempt": 1, "fence": 1,
                    "repo": "owner/demo-repo", "sha": base_sha,
                }
                h.ledger.append({"type": "graph_accepted", "node": "n-rev-1", "writer_node_id": "n-impl-1", "graph": "task-rev-only"})
                h.ledger.append({
                    "type": "submit", "node": "n-impl-1", "node_type": "implement",
                    "placement": "local_orca_worker", "agent": "codex", "model": "gpt-5.4",
                    "effort": "high", "account": "acct-a1", "family": "openai",
                    "state": "submitted", "status": "submitted", "worktree_path": str(writer_wt),
                    "sample_ref": "ctx_worker_0001", **common,
                })
                h.ledger.append({
                    "type": "receipt", "node": "n-impl-1", "node_type": "implement",
                    "placement": "local_orca_worker", "agent": "codex", "model": "gpt-5.4",
                    "effort": "high", "account": "acct-a1", "family": "openai",
                    "state": "completed", "status": "completed", "exit_code": 0, "commit": tip_sha,
                    "sample_ref": "ctx_worker_0001", "timestamp": 1700000005.0, **common,
                })
                rec = validate_dispatch(
                    _make_valid_dispatch(LANE_AUDIT, node_id="n-rev-1", task_id="task-rev-only", base_sha=base_sha),
                    allowed_models_by_agent=TEST_ALLOWED_MODELS,
                )
                res = execute_local(rec, ledger=h.ledger, runner=runner, config_dir=h.config_dir, now=1700000000.0)
                self.assertEqual(res.status, "completed", res.reason)
                rev_sub = next(
                    e for e in h.ledger.read_events()
                    if e.get("type") == "submit" and e.get("node") == "n-rev-1"
                )
                self.assertEqual(rev_sub.get("commit"), tip_sha)
                rev_receipt = [e for e in h.ledger.read_events() if e.get("type") == "receipt" and e.get("node") == "n-rev-1"]
                self.assertEqual(len(rev_receipt), 1)
                self.assertEqual(rev_receipt[0]["exit_code"], 0)
                intake_runner = AcceptFakeRunner(
                    worker_dir=writer_wt, tip_sha=tip_sha, diff_raw_rows=[], diff_text=diff_text,
                )
                intake = inspect_worktree(
                    writer_wt, base_sha, [], readonly=True, verdict_file=res.verdict_file,
                    expected_tip=rev_sub["commit"], runner=intake_runner, state_dir=str(h.state_dir),
                )
                self.assertTrue(intake.ok, intake.reason or intake.detail)

    def test_run_review_passes_explicit_env_with_and_without_runner(self) -> None:
        root, cfg, findings, verdict = _prepare_case(self)
        env_out = root / "seen-env.json"
        script = root / "env-audit.py"
        script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "ff = args[args.index('--findings-file') + 1]\n"
            f"open({str(env_out)!r}, 'w', encoding='utf-8').write(json.dumps({{'HOME': os.environ.get('HOME'), 'GIT_CONFIG_GLOBAL': os.environ.get('GIT_CONFIG_GLOBAL')}}))\n"
            "open(ff, 'w', encoding='utf-8').write(json.dumps({'verdict': 'approve'}))\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        (cfg / "local-exec.json").write_text(
            json.dumps({"entries": {"review_script": str(script), "review_reviewer": "operator-reviewer"}}),
            encoding="utf-8",
        )
        custom_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root / "clean-home"), "GIT_CONFIG_GLOBAL": os.devnull}
        for use_runner in (False, True):
            with self.subTest(use_runner=use_runner):
                if env_out.exists():
                    env_out.unlink()
                rr = re.run_review(
                    base="a" * 40, cwd=str(root / "repo"), findings_file=str(findings), verdict_file=str(verdict),
                    repo="owner/repo", tip="b" * 40, diff_sha256="c" * 64, config_dir=str(cfg),
                    env=custom_env, runner=(default_runner if use_runner else None),
                )
                self.assertEqual(rr.status, "completed", rr.reason)
                seen = json.loads(env_out.read_text(encoding="utf-8"))
                self.assertEqual(seen, {"HOME": str(root / "clean-home"), "GIT_CONFIG_GLOBAL": os.devnull})