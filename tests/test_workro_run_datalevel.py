"""Tests for per-task-spec data_level support in bin/workro-run."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"
FAKE_AGY_DISPATCH = REPO_ROOT / "tests" / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"

from tests._helpers_cli_run import SSH_STUB  # noqa: E402
from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
from tests.replay_helpers import REPLAY_READINGS_MAP  # noqa: E402
from tests._helpers_workro_run import _isolated_checkout  # noqa: E402
from workro import accept, ledger, orca_probe, policy  # noqa: E402
from workro.readings import DEFAULT_PLACEMENT_EXEC_HOST  # noqa: E402

REPO_KEY = "org-x/repo-y"
PROJ_ID = "proj_dl_0001"
TIP_SHA = "d" * 40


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
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_dl_1", "state": "succeeded"}}}}))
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
from workro import cli, exec_local, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
state_dir = None
if len(args) >= 2 and args[0] == "--state-dir":
    state_dir = args[1]
    args = args[2:]

cmd = args[0] if args else ""
fail_at = cfg.get("fail_at")
if fail_at and cmd == fail_at.get("cmd") and (not fail_at.get("node") or (len(args) > 1 and args[1] == fail_at["node"])):
    print(json.dumps({{"ok": False, "reason": "injected_failure"}}))
    raise SystemExit(1)

ho_dir = Path(state_dir) / "stub-ho"
ho_dir.mkdir(parents=True, exist_ok=True)
inbox_dir = Path(cfg["inbox_dir"])
inbox_dir.mkdir(parents=True, exist_ok=True)

def append_ledger(ev):
    lp = Path(state_dir) / "ledger.jsonl"
    lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\\n")

if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if not schema.validate(doc, cli.HANDOVER):
        print(json.dumps({{"error": "invalid handover"}}))
        raise SystemExit(2)
    nid = doc["item_ref"]
    (ho_dir / f"{{nid}}.json").write_text(json.dumps(doc), encoding="utf-8")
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
    family = "fam-b" if ho["kind"] == "review" else "fam-a"
    print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": family, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))
elif cmd == "dispatch":
    nid = args[1]
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    is_rev = ho["kind"] == "review"
    did = f"ctx_{{nid.replace('-', '_')}}"
    wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]
    fam = "fam-b" if is_rev else "fam-a"
    append_ledger({{"type": "submit", "node": nid, "status": "submitted", "worktree_path": wt, "sha": ho["base_sha"], "family": fam, "risk": ho["risk_tier"], "sample_ref": did}})
    payload = {{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded"}}
    if is_rev:
        vp = exec_local.verdict_path_for(state_dir, nid, nid, 1)
        Path(vp).parent.mkdir(parents=True, exist_ok=True)
        Path(vp).write_text(json.dumps({{"repo": ho["repo"], "base": ho["base_sha"], "tip": cfg["tip_sha"], "diff_sha256": "c" * 64, "verdict": "approve"}}), encoding="utf-8")
        payload["reportPath"] = vp
    (inbox_dir / f"{{did}}.json").write_text(json.dumps(payload), encoding="utf-8")
    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    fam = "fam-b" if ho["kind"] == "review" else "fam-a"
    ev = {{"type": "receipt", "node": nid, "status": "completed", "sha": ho["base_sha"], "family": fam, "exit_code": 0}}
    if ho["kind"] == "implement":
        ev["commit"] = cfg["tip_sha"]
    else:
        rel_rp = "reports/" + nid + "/attempt-1.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    append_ledger(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "accept":
    print(json.dumps({{"accepted": True, "ok": True, "node": args[1]}}))
elif cmd == "open-pr":
    print(json.dumps({{"opened": True, "ok": True, "node": args[1]}}))
else:
    print(json.dumps({{"error": "unknown cmd " + cmd}}))
    raise SystemExit(2)
'''

REAL_E2E_ORCA_TEMPLATE = '''#!{python}
import json, re, subprocess, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import accept, orca_probe

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
inbox_dir = Path(cfg["inbox_dir"])
inbox_dir.mkdir(parents=True, exist_ok=True)
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(orca_probe.build_fake_worker_start_help())
    raise SystemExit(0)
if args[:2] == ["repo", "list"]:
    print(orca_probe.build_fake_repo_list_json([{{"id": cfg["proj_id"], "path": cfg["repo_path"], "displayName": "repo-y"}}]))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-list"]:
    print(json.dumps({{"ok": True, "result": {{"workers": []}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-start"]:
    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")
    if err or parsed is None:
        print(f"error_code={{err or 'invalid_arguments'}}", file=sys.stderr)
        raise SystemExit(1)
    spec_text = Path(parsed["--spec-file"]).read_text(encoding="utf-8")
    m_vp = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec_text)
    if not m_vp:
        wt = Path(cfg["local_writer_wt"])
        subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
        fname = re.search(r"Allowed files: ([^,\\n]+)", spec_text).group(1).strip()
        (wt / fname).write_text("local only change\\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", fname], check=True)
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "commit", "-qm", "local change"], check=True)
        did = "ctx_local_impl"
        (inbox_dir / f"{{did}}.json").write_text(json.dumps({{"dispatchId": did, "taskId": "task_local_impl", "outcome": "succeeded"}}), encoding="utf-8")
        print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
        raise SystemExit(0)
    vp = Path(m_vp.group(1))
    vp.parent.mkdir(parents=True, exist_ok=True)
    if str(cfg["local_writer_wt"]) in spec_text:
        writer = Path(cfg["local_writer_wt"])
        tip = subprocess.check_output(["git", "-C", str(writer), "rev-parse", "HEAD"], text=True).strip()
        diff_sha, _, err = accept.compute_diff_sha256(writer, cfg["base_sha"], tip)
        if err:
            print(f"diff error: {{err}}", file=sys.stderr)
            raise SystemExit(2)
        doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}}
    else:
        doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": cfg["cloud_tip_sha"], "diff_sha256": cfg["cloud_diff_sha256"], "verdict": "approve"}}
    vp.write_text(json.dumps(doc), encoding="utf-8")
    wt = Path(cfg["review_wt"])
    if not wt.exists():
        subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
    did = "ctx_" + vp.parent.name.replace("-", "_") + "_" + vp.stem.replace("-", "_").replace(".", "_")
    (inbox_dir / f"{{did}}.json").write_text(json.dumps({{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp)}}), encoding="utf-8")
    print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_mix_1", "state": "succeeded"}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "inbox"]:
    msgs = [{{"type": "worker_done", "payload": p.read_text(encoding="utf-8")}} for p in sorted(inbox_dir.glob("*.json"))]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-release"]:
    print("released")
    raise SystemExit(0)
print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''

FAKE_GH_TEMPLATE = '''#!{python}
import json, subprocess, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
with Path({log_file!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args}}) + "\\n")
if args[:2] == ["pr", "view"]:
    repo = args[args.index("--repo") + 1]
    owner, name = repo.split("/")
    # Like real gh: headRefOid is the head of the named branch (the cloud branch has its own tip).
    tip = cfg["cloud_tip_sha"] if args[2] == cfg.get("cloud_branch") else subprocess.check_output(["git", "-C", cfg["local_writer_wt"], "rev-parse", "HEAD"], text=True).strip()
    print(json.dumps({{
        "number": 99, "url": cfg["pr_url"], "state": "OPEN", "headRefName": args[2], "headRefOid": tip,
        "baseRefName": "main", "isCrossRepository": False,
        "headRepository": {{"name": name}}, "headRepositoryOwner": {{"login": owner}},
    }}))
    raise SystemExit(0)
print(cfg["pr_url"])
raise SystemExit(0)
'''

FAKE_CAPACITY_SCRIPT = '''#!/bin/sh
now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
printf '实时余量（阈值 10%%，生成于 %s）\\n' "$now"
printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'
printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'
printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 实测/claude\\n'
'''


class WorkroRunTaskSpecDataLevelStubTests(unittest.TestCase):
    """Fast stubbed tests for per-task-spec data_level handover propagation, fallback, and validation."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-dl-stub-")))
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
        (self.tmp / "task.txt").write_text("Synthetic task body.\n", encoding="utf-8")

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
            STUB_ORCA_TEMPLATE.format(python=sys.executable, state_file=str(self.orca_state), log_file=str(self.orca_log)),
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
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["WORKRO_EARLY_PR"] = "off"  # The fake gh of these fixtures has no gh api.
        return env

    def _write_spec(self, name: str, payload: dict) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _run_specs(self, spec_paths: list[Path], *, data_level: str = "normal", run_id: str = "dl") -> subprocess.CompletedProcess[str]:
        cmd = [str(self.driver), "--repo", REPO_KEY, "--data-level", data_level, "--state-dir", str(self.state_dir),
               "--run-id", run_id, "--poll-interval", "0.01", "--timeout", "10"]
        for sp in spec_paths:
            cmd.extend(["--task-spec", str(sp)])
        return subprocess.run(cmd, env=self._env(), text=True, capture_output=True, check=False, timeout=30)

    def _read_handover(self, nid: str) -> dict:
        return json.loads((self.state_dir / "stub-ho" / f"{nid}.json").read_text(encoding="utf-8"))

    def test_est_lines_validated_before_batch_and_preserved(self):
        spec = {"task_file": "task.txt", "allowed_files": ["a.txt"], "title": "estimate", "verify": ["true"]}
        for invalid in (-1, True, 1.5, "2", None):
            result = self._run_specs([self._write_spec("spec.json", dict(spec, est_lines=invalid))])
            self.assertIn("est_lines", result.stderr)
            self.assertFalse(self.workro_log.exists())
        result = self._run_specs([self._write_spec("spec.json", dict(spec, est_lines=0))])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._read_handover("dl-1-impl")["est_lines"], 0)
        self.assertNotIn("est_lines", self._read_handover("dl-1-rev"))

    def test_spec_data_level_overrides_implement_and_review_and_falls_back(self) -> None:
        s1 = self._write_spec("s1.json", {
            "task_file": "task.txt", "allowed_files": ["a.txt"], "verify": ["true"],
            "title": "task local_only", "data_level": "local_only",
        })
        s2 = self._write_spec("s2.json", {
            "task_file": "task.txt", "allowed_files": ["b.txt"], "verify": ["true"],
            "title": "task phi", "data_level": "phi",
        })
        s3 = self._write_spec("s3.json", {
            "task_file": "task.txt", "allowed_files": ["c.txt"], "verify": ["true"],
            "title": "task fallback",
        })
        proc = self._run_specs([s1, s3], data_level="normal", run_id="dl")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        for idx, expected in ((1, "local_only"), (2, "normal")):
            impl_ho = self._read_handover(f"dl-{idx}-impl")
            rev_ho = self._read_handover(f"dl-{idx}-rev")
            self.assertEqual(impl_ho["kind"], "implement")
            self.assertEqual(rev_ho["kind"], "review")
            self.assertEqual(impl_ho["data_level"], expected, f"dl-{idx}-impl")
            self.assertEqual(rev_ho["data_level"], expected, f"dl-{idx}-rev")

        # phi spec stops with the no-model reason and zero route/dispatch/orca calls.
        self.workro_log.unlink(missing_ok=True)
        self.orca_log.unlink(missing_ok=True)
        proc_phi = self._run_specs([s2], data_level="normal", run_id="dlphi")
        self.assertNotEqual(proc_phi.returncode, 0)
        self.assertIn("data_level_phi_no_model", proc_phi.stderr)
        self.assertFalse(self.workro_log.exists())
        self.assertFalse(self.orca_log.exists())

    def test_spec_normal_overrides_local_only_cli_default(self) -> None:
        s1 = self._write_spec("s1.json", {
            "task_file": "task.txt", "allowed_files": ["a.txt"], "verify": ["true"],
            "title": "task normal", "data_level": "normal",
        })
        s2 = self._write_spec("s2.json", {
            "task_file": "task.txt", "allowed_files": ["b.txt"], "verify": ["true"],
            "title": "task fallback local_only",
        })
        proc = self._run_specs([s1, s2], data_level="local_only", run_id="revdl")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        # F2: a task spec saying "normal" never loosens the command-line --data-level local_only.
        self.assertEqual(self._read_handover("revdl-1-impl")["data_level"], "local_only")
        self.assertEqual(self._read_handover("revdl-1-rev")["data_level"], "local_only")
        self.assertEqual(self._read_handover("revdl-2-impl")["data_level"], "local_only")
        self.assertEqual(self._read_handover("revdl-2-rev")["data_level"], "local_only")

    def test_spec_data_level_preserved_in_failure_resume_command(self) -> None:
        st = json.loads(self.workro_state.read_text(encoding="utf-8"))
        st["fail_at"] = {"cmd": "dispatch", "node": "faildl-1-impl"}
        self.workro_state.write_text(json.dumps(st), encoding="utf-8")

        s1 = self._write_spec("s1.json", {
            "task_file": "task.txt", "allowed_files": ["a.txt"], "verify": ["true"],
            "title": "task local_only fail", "data_level": "local_only",
        })
        proc = self._run_specs([s1], data_level="normal", run_id="faildl")
        self.assertNotEqual(proc.returncode, 0)
        next_lines = [ln for ln in proc.stderr.splitlines() if ln.startswith("[faildl-1] Next command:")]
        self.assertEqual(len(next_lines), 1, proc.stderr)
        toks = shlex.split(next_lines[0].split("Next command:", 1)[1].strip())
        self.assertEqual(toks[toks.index("--data-level") + 1], "local_only")

    def test_invalid_spec_data_level_refuses_whole_run_before_any_dispatch(self) -> None:
        invalid_values = [
            ("unknown_str", "cloud"),
            ("empty_str", ""),
            ("null_val", None),
            ("int_val", 123),
            ("bool_true", True),
            ("bool_false", False),
            ("list_val", ["local_only"]),
            ("dict_val", {"level": "phi"}),
            ("wrong_case", "NORMAL"),
            ("whitespace", " local_only "),
        ]
        for label, bad_val in invalid_values:
            for bad_first in (False, True):
                with self.subTest(case=label, bad_first=bad_first):
                    self.orca_log.unlink(missing_ok=True)
                    self.workro_log.unlink(missing_ok=True)
                    shutil.rmtree(self.state_dir, ignore_errors=True)
                    valid_spec = self._write_spec("valid.json", {
                        "task_file": "task.txt", "allowed_files": ["a.txt"], "verify": ["true"],
                        "title": "valid sibling", "data_level": "normal",
                    })
                    bad_spec = self._write_spec("bad.json", {
                        "task_file": "task.txt", "allowed_files": ["b.txt"], "verify": ["true"],
                        "title": "bad task", "data_level": bad_val,
                    })
                    pair = [bad_spec, valid_spec] if bad_first else [valid_spec, bad_spec]
                    proc = self._run_specs(pair, data_level="normal", run_id="bad")
                    self.assertNotEqual(proc.returncode, 0, msg=f"accepted invalid data_level {bad_val!r}")
                    self.assertIn("data_level", proc.stderr)
                    self.assertFalse(self.workro_log.exists(), "workro must not be invoked when any spec has invalid data_level")
                    self.assertFalse(self.orca_log.exists(), "orca must not be invoked when any spec has invalid data_level")
                    self.assertFalse((self.state_dir / "ledger.jsonl").exists(), "ledger must not be written")


class WorkroRunMixedDataLevelEndToEndTests(unittest.TestCase):
    """Real bin/workro-run -> real bin/workro -> real route.py + fake_agy_dispatch + fake orca/gh."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-dl-e2e-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.stub_bin = self.tmp / "bin"
        self.stub_bin.mkdir()
        self.inbox_dir = self.tmp / "inbox"
        self.inbox_dir.mkdir()
        self.local_writer_wt = self.tmp / "local-writer"
        self.review_wt = self.tmp / "review-wt"
        self.orca_log = self.tmp / "orca.log"
        self.gh_log = self.tmp / "gh.log"
        self.dispatch_log = self.tmp / "fake_dispatch.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.gh_state = self.tmp / "gh-state.json"
        self.cap_script = self.tmp / "fake_capacity.sh"
        _write_exec(self.cap_script, FAKE_CAPACITY_SCRIPT)
        (self.tmp / "task.txt").write_text("Synthetic mixed data_level task.\n", encoding="utf-8")

    def _init_remote_branch(self, branch: str) -> tuple[str, str, Path]:
        bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        work = self.tmp / "remote-work"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=env, check=True)
        (work / "cloud-ok.txt").write_text("cloud task change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "cloud-ok.txt"], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "cloud change"], env=env, check=True)
        tip = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()
        diff_sha, _, err = accept.compute_diff_sha256(work, self.base_sha, tip)
        self.assertIsNone(err)
        subprocess.run(["git", "-C", str(work), "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return tip, diff_sha, bare

    def _setup_stack(self, branch: str) -> tuple[str, str]:
        tip_sha, diff_sha, bare = self._init_remote_branch(branch)
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]},
        }
        # Cloud lane has higher priority (0) than local codex lane (2), so normal tasks route to agy_cloud
        # while local_only/phi tasks must be forced onto local_codex by the egress gate.
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"},
                {"id": "local-codex", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 2, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"},
                {"id": "local-claude", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"},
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
            "repo_push_urls": {REPO_KEY: bare.as_uri()},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "remote_dispatch": {
                "script": str(FAKE_AGY_DISPATCH),
                "host": "synth-remote-host",
                "worktree": f"id:wt-1::{self.repo_dir}",
                "where": "cloud",
                "wait_timeout_s": 60,
            },
        }
        readings_map = {k: v for k, v in REPLAY_READINGS_MAP.items() if k != "valid"}
        legacy = {"repos": {REPO_KEY: {"local_only": False, "repo_class": "normal"}}}
        repo_pol = {"version": 1, "repos": {REPO_KEY: {"local_only": False, "repo_class": "normal"}}, "legacy_policy": legacy}
        repo_pol["sha256"] = policy.policy_digest(repo_pol)
        if isinstance(routing, dict) and "native_cloud_local_ban" not in routing:
            routing = {**routing, "native_cloud_local_ban": {"cursor": ["replay"]}}
        for name, doc in (
            ("routing.json", routing),
            ("lanes.json", lanes),
            ("limits.json", limits),
            ("readings-map.json", readings_map),
            ("local-exec.json", local_exec),
            ("legacy-policy.json", legacy),
            ("config.json", {"legacy_repo_policy_path": "legacy-policy.json"}),
            ("repo-policy.json", repo_pol),
        ):
            (self.cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")

        self.orca_state.write_text(json.dumps({
            "proj_id": PROJ_ID,
            "repo": REPO_KEY,
            "repo_path": str(self.repo_dir),
            "base_sha": self.base_sha,
            "cloud_tip_sha": tip_sha,
            "cloud_diff_sha256": diff_sha,
            "local_writer_wt": str(self.local_writer_wt),
            "review_wt": str(self.review_wt),
            "inbox_dir": str(self.inbox_dir),
        }), encoding="utf-8")
        self.gh_state.write_text(json.dumps({
            "pr_url": f"https://github.com/{REPO_KEY}/pull/99",
            "local_writer_wt": str(self.local_writer_wt),
            "cloud_branch": branch,
            "cloud_tip_sha": tip_sha,
        }), encoding="utf-8")
        _write_exec(
            self.stub_bin / "orca",
            REAL_E2E_ORCA_TEMPLATE.format(python=sys.executable, src_dir=str(SRC_DIR), state_file=str(self.orca_state), log_file=str(self.orca_log)),
        )
        _write_exec(
            self.stub_bin / "gh",
            FAKE_GH_TEMPLATE.format(python=sys.executable, state_file=str(self.gh_state), log_file=str(self.gh_log)),
        )
        _write_exec(self.stub_bin / "ssh", SSH_STUB)
        return tip_sha, diff_sha

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.tmp)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["WORKRO_CAPACITY_SCRIPT"] = str(self.cap_script)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["FAKE_LOG"] = str(self.dispatch_log)
        env["WORKRO_EARLY_PR"] = "off"  # The fake gh of these fixtures has no gh api.
        if extra:
            env.update(extra)
        return env

    def _parse_dispatch_calls(self) -> list[list[str]]:
        if not self.dispatch_log.exists():
            return []
        calls: list[list[str]] = []
        for line in self.dispatch_log.read_text(encoding="utf-8").splitlines():
            if line == "CALL":
                calls.append([])
            elif calls and line.startswith("ARG="):
                calls[-1].append(line[4:])
        return calls

    def test_batch_mixes_local_only_and_cloud_tasks_end_to_end(self) -> None:
        branch = "workro/mix-2-impl"
        tip_sha, _ = self._setup_stack(branch)

        spec_local = self.tmp / "spec-local.json"
        spec_local.write_text(json.dumps({
            "task_file": "task.txt",
            "allowed_files": ["local-only.txt"],
            "verify": ["true"],
            "title": "local only task",
            "data_level": "local_only",
        }), encoding="utf-8")
        spec_cloud = self.tmp / "spec-cloud.json"
        spec_cloud.write_text(json.dumps({
            "task_file": "task.txt",
            "allowed_files": ["cloud-ok.txt"],
            "verify": ["true"],
            "title": "cloud normal task",
        }), encoding="utf-8")

        env = self._env({
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_BRANCH": branch,
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": tip_sha,
            "FAKE_TERMINAL": "term_00000000-0000-4000-8000-00000000c201",
        })
        proc = subprocess.run(
            [str(DRIVER), "--task-spec", str(spec_local), "--task-spec", str(spec_cloud),
             "--repo", REPO_KEY, "--data-level", "normal", "--state-dir", str(self.state_dir),
             "--run-id", "mix", "--poll-interval", "0.01", "--timeout", "15"],
            env=env, text=True, capture_output=True, check=False, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        events = ledger.Ledger(str(self.state_dir)).read_events()
        by_node_type = {(e.get("node"), e.get("type")): e for e in events}
        self.assertEqual(by_node_type[("mix-1-impl", "handover")]["data_level"], "local_only")
        self.assertEqual(by_node_type[("mix-1-impl", "route")]["placement"], "local")
        self.assertEqual(by_node_type[("mix-1-rev", "handover")]["data_level"], "local_only")
        self.assertEqual(by_node_type[("mix-1-rev", "route")]["placement"], "local")

        self.assertEqual(by_node_type[("mix-2-impl", "handover")]["data_level"], "normal")
        self.assertEqual(by_node_type[("mix-2-impl", "route")]["placement"], "agy_cloud")
        self.assertEqual(by_node_type[("mix-2-rev", "handover")]["data_level"], "normal")

        # Handover JSON files written by bin/workro-run carry each task's effective data_level.
        for rid, expected in (("mix-1", "local_only"), ("mix-2", "normal")):
            for suffix in ("impl", "rev"):
                ho_path = self.state_dir / "runs" / rid / f"{rid}-{suffix}-handover.json"
                self.assertEqual(json.loads(ho_path.read_text(encoding="utf-8"))["data_level"], expected, str(ho_path))

        # Cloud dispatch script must only ever receive the normal task, never the local_only task.
        dcalls = self._parse_dispatch_calls()
        dispatched_tasks = [c[c.index("--task") + 1] for c in dcalls if "--task" in c]
        self.assertTrue(dispatched_tasks)
        self.assertEqual(set(dispatched_tasks), {"mix-2-impl"})

        # Both tasks opened their own PR.
        gh_creates = [json.loads(ln)["argv"] for ln in self.gh_log.read_text(encoding="utf-8").splitlines()
                      if json.loads(ln)["argv"][:2] == ["pr", "create"]]
        self.assertCountEqual([a[a.index("--title") + 1] for a in gh_creates], ["local only task", "cloud normal task"])

    def test_real_stack_invalid_data_level_refuses_before_preflight_or_dispatch(self) -> None:
        branch = "agy/mix-bad-impl"
        tip_sha, _ = self._setup_stack(branch)

        spec_ok = self.tmp / "spec-ok.json"
        spec_ok.write_text(json.dumps({
            "task_file": "task.txt", "allowed_files": ["cloud-ok.txt"], "verify": ["true"], "title": "ok task",
        }), encoding="utf-8")
        spec_bad = self.tmp / "spec-bad.json"
        spec_bad.write_text(json.dumps({
            "task_file": "task.txt", "allowed_files": ["local-only.txt"], "verify": ["true"],
            "title": "bad task", "data_level": "secret",
        }), encoding="utf-8")

        env = self._env({
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_BRANCH": branch,
            "FAKE_WAIT_RC": "0",
            "FAKE_WAIT_COMMIT": tip_sha,
            "FAKE_TERMINAL": "term_00000000-0000-4000-8000-00000000c202",
        })
        proc = subprocess.run(
            [str(DRIVER), "--task-spec", str(spec_ok), "--task-spec", str(spec_bad),
             "--repo", REPO_KEY, "--data-level", "normal", "--state-dir", str(self.state_dir),
             "--run-id", "mixbad", "--poll-interval", "0.01", "--timeout", "15"],
            env=env, text=True, capture_output=True, check=False, timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("data_level", proc.stderr)
        self.assertFalse(self.orca_log.exists())
        self.assertFalse(self.dispatch_log.exists())
        self.assertFalse(self.gh_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
