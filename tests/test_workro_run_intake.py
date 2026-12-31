"""Tests for bin/workro-run intake scope check and review verdict reportPath fallback."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(os.path.realpath(str(Path(__file__).resolve().parent.parent)))
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"

from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
from tests.replay_helpers import REPLAY_READINGS_MAP  # noqa: E402
from tests._helpers_workro_run import _isolated_checkout  # noqa: E402
from workro import accept, exec_local, ledger, orca_probe, policy, scopecheck  # noqa: E402

REPO_KEY = "org-x/repo-y"
PROJ_ID = "proj_intake_0001"
TIP_SHA = "e" * 40


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _clean_git_env(home_dir: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["HOME"] = str(home_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_AUTHOR_NAME"] = "workro-test"
    env["GIT_AUTHOR_EMAIL"] = "workro-test.invalid"
    env["GIT_COMMITTER_NAME"] = "workro-test"
    env["GIT_COMMITTER_EMAIL"] = "workro-test.invalid"
    return env


def _init_git_repo(repo_dir: Path, home_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    env = _clean_git_env(home_dir)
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
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_in_1", "state": "succeeded"}}}}))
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
    append_ledger({{"type": "handover", "node": nid, "data_level": doc["data_level"]}})
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    append_ledger({{"type": "graph_accepted", "node": nid}})
    print(json.dumps({{"accepted": True, "nodes": [nid]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE", "")
    if not nid:
        for p in sorted(ho_dir.glob("*.json")):
            cand = p.stem
            if not (ho_dir / f"{{cand}}.claimed").exists():
                nid = cand
                break
    (ho_dir / f"{{nid}}.claimed").write_text("1", encoding="utf-8")
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    att = int(cfg.get("review_attempt", 1)) if ho["kind"] == "review" else 1
    append_ledger({{"type": "claim", "node": nid, "attempt": att, "fence": 1}})
    print(json.dumps({{"claimable": True, "node": nid, "attempt": att, "fence": 1}}))
elif cmd == "route":
    nid = args[1]
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    fam = "fam-b" if ho["kind"] == "review" else "fam-a"
    append_ledger({{"type": "route", "node": nid, "placement": "local", "family": fam}})
    print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": fam, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))
elif cmd == "dispatch":
    nid = args[1]
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    is_rev = ho["kind"] == "review"
    att = int(cfg.get("review_attempt", 1)) if is_rev else 1
    did = f"ctx_{{nid.replace('-', '_')}}_a{{att}}"
    wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]
    fam = "fam-b" if is_rev else "fam-a"
    append_ledger({{"type": "submit", "node": nid, "attempt": att, "status": "submitted", "worktree_path": wt, "sha": ho["base_sha"], "family": fam, "risk": ho["risk_tier"], "sample_ref": did}})
    payload = {{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded"}}
    if is_rev:
        vp = exec_local.verdict_path_for(state_dir, nid, nid, att)
        vdoc = {{"repo": ho["repo"], "base": ho["base_sha"], "tip": cfg["tip_sha"], "diff_sha256": "c" * 64, "verdict": "approve"}}
        write_mode = cfg.get("review_verdict_mode", "write")
        if write_mode == "write":
            Path(vp).parent.mkdir(parents=True, exist_ok=True)
            Path(vp).write_text(json.dumps(vdoc), encoding="utf-8")
        elif write_mode == "stale_attempt_1":
            vp1 = exec_local.verdict_path_for(state_dir, nid, nid, 1)
            Path(vp1).parent.mkdir(parents=True, exist_ok=True)
            Path(vp1).write_text(json.dumps(vdoc), encoding="utf-8")
        rp_mode = cfg.get("review_report_path_mode", "include")
        if rp_mode == "include":
            payload["reportPath"] = vp
        elif rp_mode == "explicit":
            alt = Path(state_dir) / "alt-verdict.json"
            alt.write_text(json.dumps(vdoc), encoding="utf-8")
            payload["reportPath"] = str(alt)
        elif rp_mode == "empty":
            payload["reportPath"] = ""
        elif rp_mode == "null":
            payload["reportPath"] = None
        # rp_mode == "omit": leave reportPath out completely
    else:
        if cfg.get("plant_writer_verdict"):
            vp = exec_local.verdict_path_for(state_dir, nid, nid, 1)
            Path(vp).parent.mkdir(parents=True, exist_ok=True)
            Path(vp).write_text("{{\\"bogus\\": true}}", encoding="utf-8")
    (inbox_dir / f"{{did}}.json").write_text(json.dumps(payload), encoding="utf-8")
    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))
    fam = "fam-b" if ho["kind"] == "review" else "fam-a"
    ev = {{"type": "receipt", "node": nid, "status": "completed", "sha": ho["base_sha"], "family": fam, "exit_code": 0}}
    if ho["kind"] == "implement":
        if "reportPath" in rep:
            print(json.dumps({{"reported": False, "reason": "unexpected_writer_report_path"}}))
            raise SystemExit(1)
        ev["commit"] = cfg["tip_sha"]
    elif "dispatch_id" not in rep:
        rp = rep.get("reportPath")
        if not isinstance(rp, str) or not rp:
            print(json.dumps({{"reported": False, "reason": "invalid_report_file"}}))
            raise SystemExit(1)
        rel_rp = "reports/" + nid + "/attempt-1.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rp).read_bytes())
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
import json, os, re, subprocess, sys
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
        wt = Path(cfg["writer_wt"])
        subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
        fname = re.search(r"Allowed files: ([^,\\n]+)", spec_text).group(1).strip()
        target = wt / fname
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("scoped_sym = 2\\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", fname], check=True)
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "commit", "-qm", "local change"], check=True)
        did = "ctx_c2_impl_1"
        (inbox_dir / f"{{did}}.json").write_text(json.dumps({{"dispatchId": did, "taskId": "task_c2_impl_1", "outcome": "succeeded"}}), encoding="utf-8")
        print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
        raise SystemExit(0)
    vp = Path(m_vp.group(1))
    writer = Path(cfg["writer_wt"])
    tip = subprocess.check_output(["git", "-C", str(writer), "rev-parse", "HEAD"], text=True).strip()
    diff_sha, _, derr = accept.compute_diff_sha256(writer, cfg["base_sha"], tip)
    if derr:
        print(f"diff error: {{derr}}", file=sys.stderr)
        raise SystemExit(2)
    doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}}
    mode = cfg.get("verdict_mode", "write")
    if mode in ("write", "empty"):
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text(json.dumps(doc) if mode == "write" else "", encoding="utf-8")
    elif mode == "symlink":
        vp.parent.mkdir(parents=True, exist_ok=True)
        ext = Path(cfg["external_verdict"])
        ext.write_text(json.dumps(doc), encoding="utf-8")
        os.symlink(str(ext), str(vp))
    elif mode == "internal_symlink":
        vp.parent.mkdir(parents=True, exist_ok=True)
        internal = vp.parent / "real-verdict.json"
        internal.write_text(json.dumps(doc), encoding="utf-8")
        os.symlink(str(internal), str(vp))
    # mode == "missing": do not create vp
    wt = Path(cfg["review_wt"])
    if not wt.exists():
        subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
    did = "ctx_c2_rev_1"
    # Real case: worker_done has ONLY outcome, taskId, dispatchId (no reportPath) unless configured.
    wd = {{"taskId": "task_c2_rev_1", "dispatchId": did, "outcome": "succeeded"}}
    if cfg.get("include_report_path"):
        wd["reportPath"] = str(vp)
    (inbox_dir / f"{{did}}.json").write_text(json.dumps(wd), encoding="utf-8")
    print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_c2_1", "state": "succeeded"}}}}))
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
    tip = subprocess.check_output(["git", "-C", cfg["writer_wt"], "rev-parse", "HEAD"], text=True).strip()
    print(json.dumps({{
        "number": 42, "url": cfg["pr_url"], "state": "OPEN", "headRefName": args[2], "headRefOid": tip,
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
printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/local\\n'
printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 实测/claude\\n'
'''


class WorkroRunIntakeScopeAndFallbackStubTests(unittest.TestCase):
    """Fast stubbed tests for bin/workro-run intake scope check and review verdict fallback."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-intake-stub-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(
            self.repo_dir,
            self.home,
            {
                "src/export.py": "worktree_path = 'a'\nscoped_only = 1\n",
                "tests/test_export.py": "assert worktree_path == 'a'\nassert scoped_only == 1\n",
                "src/delivery.py": "use = worktree_path\n",
                "src/accept.py": "def check(worktree_path): return worktree_path\n",
            },
        )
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

        self._write_configs()
        self._write_stubs()

    def _write_configs(self, *, repo_path: Path | None = None) -> None:
        local_exec = {
            "repos": {REPO_KEY: str(repo_path or self.repo_dir)},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "repo_push_urls": {REPO_KEY: f"file://{self.tmp}/remote.git"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)

    def _write_stubs(self, *, repo_path: Path | None = None, workro_extra: dict | None = None) -> None:
        self.orca_state.write_text(json.dumps({
            "proj_id": PROJ_ID,
            "repo_path": str(repo_path or self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "inbox_dir": str(self.inbox_dir),
        }), encoding="utf-8")
        wcfg: dict = {
            "writer_wt": str(self.writer_wt),
            "review_wt": str(self.review_wt),
            "tip_sha": TIP_SHA,
            "inbox_dir": str(self.inbox_dir),
        }
        if workro_extra:
            wcfg.update(workro_extra)
        self.workro_state.write_text(json.dumps(wcfg), encoding="utf-8")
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

    def _run_driver(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        return subprocess.run(
            [sys.executable, "-I", "-B", str(self.driver), *args],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def _workro_calls(self) -> list[list[str]]:
        if not self.workro_log.exists():
            return []
        return [json.loads(ln) for ln in self.workro_log.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_intake_allows_unittest_discover_with_non_python_fixtures(self) -> None:
        _init_git_repo(
            self.repo_dir,
            self.home,
            {
                "src/workro/example.py": "example_setting = 1\n",
                "tests/test_example.py": "from workro.example import example_setting\n",
                "tests/test_example_extra.py": "import workro.example\n",
                "tests/fixtures/example/settings.txt": "sample value: 1\n",
                "tests/fixtures/example/driver.sh": "printf '%s\\n' sample\n",
            },
        )
        task_file = self.tmp / "task-discover.md"
        task_file.write_text("Update `example_setting` and its tests.\n", encoding="utf-8")

        proc = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/workro/example.py",
            "--allowed-file", "tests/test_example.py",
            "--allowed-file", "tests/test_example_extra.py",
            "--verify", "PYTHONPATH=src python3 -m unittest discover -s tests",
            "--data-level", "normal",
            "--title", "verify the test suite",
            "--state-dir", str(self.state_dir),
            "--run-id", "sc-discover",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])

        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertNotIn("not-parseable-test:", proc.stderr)
        self.assertIn("dispatch", [call[2] for call in self._workro_calls()])

    def test_intake_refuses_outside_reference_before_any_dispatch_and_prints_details(self) -> None:
        task_file = self.tmp / "task-outside.md"
        task_file.write_text(
            "In `src/export.py` and `tests/test_export.py`, rename `worktree_path`.\n",
            encoding="utf-8",
        )
        proc = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "refactor worktree_path",
            "--state-dir", str(self.state_dir),
            "--run-id", "sc1",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(proc.returncode, scopecheck.EXIT_OUTSIDE, msg=f"stderr={proc.stderr}")
        self.assertIn("worktree_path", proc.stderr)
        self.assertIn("src/delivery.py", proc.stderr)
        self.assertIn("src/accept.py", proc.stderr)
        self.assertIn("--scope-check-off", proc.stderr)
        self.assertEqual(self._workro_calls(), [], "workro must never be called when intake scope check refuses")
        self.assertFalse((self.cfg_dir / "accept-policy.json").exists(), "accept-policy.json must not be persisted on refusal")
        self.assertFalse((self.state_dir / "ledger.jsonl").exists(), "ledger must not be created on refusal")

        # Control: including every referencing file in --allowed-file lets the same task succeed.
        ok = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--allowed-file", "src/delivery.py",
            "--allowed-file", "src/accept.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "refactor worktree_path",
            "--state-dir", str(self.state_dir),
            "--run-id", "sc1-ok",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(ok.returncode, 0, msg=f"stderr={ok.stderr}\nstdout={ok.stdout}")
        cmds = [c[2] for c in self._workro_calls()]
        self.assertIn("dispatch", cmds)
        self.assertIn("open-pr", cmds)

    def test_scope_check_off_restores_previous_behavior(self) -> None:
        task_file = self.tmp / "task-outside.md"
        task_file.write_text("Refactor `worktree_path` in `src/export.py`.\n", encoding="utf-8")
        proc = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "bypass scope check",
            "--state-dir", str(self.state_dir),
            "--run-id", "sc-off",
            "--poll-interval", "0.01",
            "--timeout", "5",
            "--scope-check-off",
        ])
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        cmds = [c[2] for c in self._workro_calls()]
        self.assertIn("dispatch", cmds)
        self.assertIn("open-pr", cmds)

    def test_batch_mode_refuses_only_out_of_scope_task_and_honors_scope_check_off(self) -> None:
        bad_task = self.tmp / "bad.md"
        bad_task.write_text("Rename `worktree_path` in `src/export.py`.\n", encoding="utf-8")
        ok_task = self.tmp / "ok.md"
        ok_task.write_text("Update `scoped_only` in `src/export.py` and `tests/test_export.py`.\n", encoding="utf-8")
        spec_bad = self.tmp / "spec-bad.json"
        spec_bad.write_text(json.dumps({
            "task_file": "bad.md",
            "allowed_files": ["src/unrelated.py"],
            "verify": ["true"],
            "title": "bad scope task",
        }), encoding="utf-8")
        spec_ok = self.tmp / "spec-ok.json"
        spec_ok.write_text(json.dumps({
            "task_file": "ok.md",
            "allowed_files": ["src/export.py", "tests/test_export.py"],
            "verify": ["true"],
            "title": "ok scope task",
        }), encoding="utf-8")

        proc = self._run_driver([
            "--task-spec", str(spec_bad),
            "--task-spec", str(spec_ok),
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--state-dir", str(self.state_dir),
            "--run-id", "b1",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("worktree_path", proc.stderr)
        self.assertIn("src/delivery.py", proc.stderr)
        self.assertIn("src/accept.py", proc.stderr)

        calls = self._workro_calls()
        dispatched_nodes = [c[3] for c in calls if len(c) > 3 and c[2] == "dispatch"]
        self.assertNotIn("b1-1-impl", dispatched_nodes, "refused task must not dispatch")
        self.assertIn("b1-2-impl", dispatched_nodes, "in-scope sibling task must still run")
        self.assertIn("b1-2-rev", dispatched_nodes)
        all_args_text = json.dumps(calls)
        self.assertNotIn("b1-1-impl", all_args_text, "refused task must not even reach intake-handover")

        # Re-running the same batch with --scope-check-off runs both tasks to completion.
        self.workro_log.unlink()
        proc_off = self._run_driver([
            "--task-spec", str(spec_bad),
            "--task-spec", str(spec_ok),
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--state-dir", str(self.state_dir),
            "--run-id", "b2",
            "--poll-interval", "0.01",
            "--timeout", "5",
            "--scope-check-off",
        ])
        self.assertEqual(proc_off.returncode, 0, msg=f"stderr={proc_off.stderr}\nstdout={proc_off.stdout}")
        dispatched_off = [c[3] for c in self._workro_calls() if len(c) > 3 and c[2] == "dispatch"]
        self.assertIn("b2-1-impl", dispatched_off)
        self.assertIn("b2-2-impl", dispatched_off)

    def test_intake_scope_check_handles_symlinked_repo_path(self) -> None:
        sym_repo = self.tmp / "sym-repo"
        os.symlink(str(self.repo_dir), str(sym_repo))
        self._write_configs(repo_path=sym_repo)
        self._write_stubs(repo_path=sym_repo)
        task_file = self.tmp / "task-sym.md"
        task_file.write_text("Touch `worktree_path`.\n", encoding="utf-8")

        proc = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", str(sym_repo / "src/export.py"),
            "--verify", "true",
            "--data-level", "normal",
            "--title", "symlink scope check",
            "--state-dir", str(self.state_dir),
            "--run-id", "sym1",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(proc.returncode, scopecheck.EXIT_OUTSIDE, msg=f"stderr={proc.stderr}")
        outside_section = proc.stderr.split("Next command:", 1)[0]
        self.assertIn("worktree_path", outside_section)
        self.assertIn("src/delivery.py", outside_section)
        self.assertNotIn("src/export.py", outside_section)

    def test_review_missing_report_path_attempt_2_and_stale_attempt_1_rejection(self) -> None:
        task_file = self.tmp / "task-clean.md"
        task_file.write_text("Update `scoped_only` cleanly.\n", encoding="utf-8")

        # Attempt 2 with ONLY attempt-1.verdict.json on disk must NOT pick up attempt-1's stale verdict.
        self._write_stubs(workro_extra={
            "review_attempt": 2,
            "review_verdict_mode": "stale_attempt_1",
            "review_report_path_mode": "omit",
        })
        proc_stale = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "attempt 2 stale negative",
            "--state-dir", str(self.state_dir),
            "--run-id", "att2-bad",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertNotEqual(proc_stale.returncode, 0)
        self.assertIn("invalid_report_file", proc_stale.stderr)
        self.assertEqual(proc_stale.returncode, 20, proc_stale.stderr)
        self.assertIn("malformed verdict retry exhausted", proc_stale.stderr)

        # Attempt 2 with attempt-2.verdict.json on disk succeeds and fills reportPath to attempt-2.verdict.json.
        self._write_stubs(workro_extra={
            "review_attempt": 2,
            "review_verdict_mode": "write",
            "review_report_path_mode": "omit",
        })
        proc_ok = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "attempt 2 fallback ok",
            "--state-dir", str(self.state_dir),
            "--run-id", "att2-ok",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(proc_ok.returncode, 0, msg=f"stderr={proc_ok.stderr}\nstdout={proc_ok.stdout}")
        rep_path = self.state_dir / "runs" / "att2-ok" / "att2-ok-rev-report.json"
        rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
        self.assertEqual(
            rep_doc["reportPath"],
            exec_local.verdict_path_for(str(self.state_dir), "att2-ok-rev", "att2-ok-rev", 2),
        )

    def test_review_pending_sub_resume_missing_report_path_uses_submit_attempt_verdict(self) -> None:
        task_file = self.tmp / "task-clean.md"
        task_file.write_text("Update `scoped_only` cleanly.\n", encoding="utf-8")
        rid = "res1"
        impl_id, rev_id = f"{rid}-impl", f"{rid}-rev"
        did = "ctx_res1_rev_a2"

        # Pre-seed ledger: impl completed, rev has a pending attempt-2 submit (no receipt yet).
        self.state_dir.mkdir(parents=True, exist_ok=True)
        ho_dir = self.state_dir / "stub-ho"
        ho_dir.mkdir(parents=True, exist_ok=True)
        rev_ho = {"item_ref": rev_id, "repo": REPO_KEY, "kind": "review", "base_sha": self.base_sha, "risk_tier": "small"}
        (ho_dir / f"{rev_id}.json").write_text(json.dumps(rev_ho), encoding="utf-8")

        events = [
            {"type": "handover", "node": impl_id, "data_level": "normal"},
            {"type": "graph_accepted", "node": impl_id},
            {"type": "claim", "node": impl_id, "attempt": 1, "fence": 1},
            {"type": "route", "node": impl_id, "placement": "local", "family": "fam-a"},
            {"type": "submit", "node": impl_id, "attempt": 1, "status": "submitted", "worktree_path": str(self.writer_wt), "sha": self.base_sha, "family": "fam-a", "risk": "small", "sample_ref": "ctx_res1_impl"},
            {"type": "receipt", "node": impl_id, "status": "completed", "sha": self.base_sha, "family": "fam-a", "exit_code": 0, "commit": TIP_SHA},
            {"type": "handover", "node": rev_id, "data_level": "normal"},
            {"type": "graph_accepted", "node": rev_id},
            {"type": "claim", "node": rev_id, "attempt": 2, "fence": 2},
            {"type": "route", "node": rev_id, "placement": "local", "family": "fam-b"},
            {"type": "submit", "node": rev_id, "attempt": 2, "status": "submitted", "worktree_path": str(self.review_wt), "sha": self.base_sha, "family": "fam-b", "risk": "small", "sample_ref": did},
        ]
        (self.state_dir / "ledger.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )
        vp2 = exec_local.verdict_path_for(str(self.state_dir), rev_id, rev_id, 2)
        Path(vp2).parent.mkdir(parents=True, exist_ok=True)
        Path(vp2).write_text(json.dumps({
            "repo": REPO_KEY,
            "base": self.base_sha,
            "tip": TIP_SHA,
            "diff_sha256": "c" * 64,
            "verdict": "approve",
        }), encoding="utf-8")
        # Inbox worker_done has only the 3 required keys, no reportPath.
        (self.inbox_dir / f"{did}.json").write_text(json.dumps({
            "taskId": "task_" + did,
            "dispatchId": did,
            "outcome": "succeeded",
        }), encoding="utf-8")

        proc = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "resume pending review",
            "--state-dir", str(self.state_dir),
            "--run-id", rid,
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        rep_doc = json.loads((self.state_dir / "runs" / rid / f"{rev_id}-report.json").read_text(encoding="utf-8"))
        self.assertEqual(rep_doc["reportPath"], vp2)

    def test_explicit_report_path_preserved_null_empty_fallback_and_writer_untouched(self) -> None:
        task_file = self.tmp / "task-clean.md"
        task_file.write_text("Update `scoped_only` cleanly.\n", encoding="utf-8")

        # 1. Explicit reportPath is preserved (not overwritten with verdict_path_for),
        #    and writer never gets reportPath injected even if a file exists at its verdict path.
        self._write_stubs(workro_extra={
            "review_verdict_mode": "write",
            "review_report_path_mode": "explicit",
            "plant_writer_verdict": True,
        })
        proc_exp = self._run_driver([
            "--task-file", str(task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "src/export.py",
            "--allowed-file", "tests/test_export.py",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "explicit reportPath",
            "--state-dir", str(self.state_dir),
            "--run-id", "exp1",
            "--poll-interval", "0.01",
            "--timeout", "5",
        ])
        self.assertEqual(proc_exp.returncode, 0, msg=f"stderr={proc_exp.stderr}\nstdout={proc_exp.stdout}")
        rev_rep = json.loads((self.state_dir / "runs" / "exp1" / "exp1-rev-report.json").read_text(encoding="utf-8"))
        self.assertEqual(rev_rep["reportPath"], str(self.state_dir / "alt-verdict.json"))
        impl_rep = json.loads((self.state_dir / "runs" / "exp1" / "exp1-impl-report.json").read_text(encoding="utf-8"))
        self.assertNotIn("reportPath", impl_rep)

        # 2. Both null and empty-string reportPath fall back cleanly when verdict file exists.
        for mode, rid in (("null", "rp-null"), ("empty", "rp-empty")):
            with self.subTest(mode=mode):
                self._write_stubs(workro_extra={
                    "review_verdict_mode": "write",
                    "review_report_path_mode": mode,
                })
                proc = self._run_driver([
                    "--task-file", str(task_file),
                    "--repo", REPO_KEY,
                    "--allowed-file", "src/export.py",
                    "--allowed-file", "tests/test_export.py",
                    "--verify", "true",
                    "--data-level", "normal",
                    "--title", f"fallback {mode}",
                    "--state-dir", str(self.state_dir),
                    "--run-id", rid,
                    "--poll-interval", "0.01",
                    "--timeout", "5",
                ])
                self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
                doc = json.loads((self.state_dir / "runs" / rid / f"{rid}-rev-report.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    doc["reportPath"],
                    exec_local.verdict_path_for(str(self.state_dir), f"{rid}-rev", f"{rid}-rev", 1),
                )


class WorkroRunReviewFallbackRealStackTests(unittest.TestCase):
    """Real bin/workro-run -> real bin/workro (dispatch.report_node + exec_local + accept) e2e tests."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-intake-e2e-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(
            self.repo_dir,
            self.home,
            {
                "src/scoped.py": "scoped_sym = 1\n",
                "AGENTS.md": "# Synthetic Repo Rules\nFollow task scope.\n",
            },
        )
        self.bare_remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.bare_remote)], env=_clean_git_env(self.home), check=True)
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.stub_bin = self.tmp / "bin"
        self.stub_bin.mkdir()
        self.inbox_dir = self.tmp / "inbox"
        self.inbox_dir.mkdir()
        self.writer_wt = self.tmp / "writer-wt"
        self.review_wt = self.tmp / "review-wt"
        self.orca_log = self.tmp / "orca.log"
        self.gh_log = self.tmp / "gh.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.gh_state = self.tmp / "gh-state.json"
        self.cap_script = self.tmp / "fake_capacity.sh"
        _write_exec(self.cap_script, FAKE_CAPACITY_SCRIPT)
        self.task_file = self.tmp / "task.md"
        self.task_file.write_text("Update `scoped_sym` in `src/scoped.py`.\n", encoding="utf-8")

    def _setup_real_stack(self, *, verdict_mode: str = "write", include_report_path: bool = False) -> None:
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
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
                {"id": "local-codex", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"},
                {"id": "local-claude", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan"},
            ],
        }
        limits = {
            "freshness_s": {"value": 600, "source": "default-unsourced"},
            "local_workers": {"value": [4, 4], "source": "default-unsourced"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 4}},
            "external_procs": {"value": 9999, "source": "default-unsourced"},
        }
        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_push_urls": {REPO_KEY: self.bare_remote.as_uri()},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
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
            "writer_wt": str(self.writer_wt),
            "review_wt": str(self.review_wt),
            "inbox_dir": str(self.inbox_dir),
            "verdict_mode": verdict_mode,
            "external_verdict": str(self.tmp / "external-verdict.json"),
            "include_report_path": include_report_path,
        }), encoding="utf-8")
        self.gh_state.write_text(json.dumps({
            "pr_url": f"https://github.com/{REPO_KEY}/pull/42",
            "writer_wt": str(self.writer_wt),
        }), encoding="utf-8")
        _write_exec(
            self.stub_bin / "orca",
            REAL_E2E_ORCA_TEMPLATE.format(python=sys.executable, src_dir=str(SRC_DIR), state_file=str(self.orca_state), log_file=str(self.orca_log)),
        )
        _write_exec(
            self.stub_bin / "gh",
            FAKE_GH_TEMPLATE.format(python=sys.executable, state_file=str(self.gh_state), log_file=str(self.gh_log)),
        )

    def _run_real_driver(self, run_id: str = "c2-1") -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["WORKRO_CAPACITY_SCRIPT"] = str(self.cap_script)
        env["PYTHONPATH"] = str(SRC_DIR)
        return subprocess.run(
            [
                sys.executable, "-I", "-B", str(DRIVER),
                "--task-file", str(self.task_file),
                "--repo", REPO_KEY,
                "--allowed-file", "src/scoped.py",
                "--verify", "true",
                "--data-level", "normal",
                "--title", "real case c2-1-rev fallback",
                "--state-dir", str(self.state_dir),
                "--run-id", run_id,
                "--poll-interval", "0.01",
                "--timeout", "15",
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )

    def test_real_case_c2_1_rev_missing_report_path_uses_driver_verdict_path(self) -> None:
        self._setup_real_stack(verdict_mode="write", include_report_path=False)
        proc = self._run_real_driver(run_id="c2-1")
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        expected_vp = exec_local.verdict_path_for(str(self.state_dir), "c2-1-rev", "c2-1-rev", 1)
        self.assertTrue(expected_vp.endswith(os.path.join("verdicts", "c2-1-rev", "c2-1-rev", "attempt-1.verdict.json")))
        self.assertTrue(Path(expected_vp).is_file())

        rev_report = json.loads((self.state_dir / "runs" / "c2-1" / "c2-1-rev-report.json").read_text(encoding="utf-8"))
        self.assertEqual(rev_report["reportPath"], expected_vp)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_receipts = [e for e in events if e.get("node") == "c2-1-rev" and e.get("type") == "receipt"]
        self.assertEqual(len(rev_receipts), 1)
        self.assertEqual(rev_receipts[0]["status"], "completed")
        self.assertTrue(rev_receipts[0].get("report_path"))

        pr_out = json.loads(proc.stdout)
        self.assertTrue(pr_out.get("opened") or pr_out.get("ok") or pr_out.get("pr_url"))

    def test_real_stack_accepts_review_with_private_writer_worktree(self) -> None:
        # Exercise macOS-style worktree paths without creating anything outside the fixture.
        self.writer_wt = self.tmp / "private" / "writer-wt"
        self.writer_wt.parent.mkdir()
        self._setup_real_stack()

        proc = self._run_real_driver(run_id="c2-private")

        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertTrue(self.gh_log.exists())
        run_dir = self.state_dir / "runs" / "c2-private"
        handover = (run_dir / "c2-private-rev-handover.json").read_text(encoding="utf-8")
        spec = (run_dir / "c2-private-rev-spec.md").read_text(encoding="utf-8")
        self.assertNotIn(str(self.writer_wt), handover)
        self.assertIn(str(self.writer_wt), spec)

    def test_real_stack_missing_report_path_without_verdict_file_fails_invalid_report_file(self) -> None:
        self._setup_real_stack(verdict_mode="missing", include_report_path=False)
        proc = self._run_real_driver(run_id="c2-miss")
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("invalid_report_file", proc.stderr)
        self.assertIn("malformed verdict retry exhausted", proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertCountEqual([e["node"] for e in events if e["type"] == "receipt" and e.get("node_type") == "review"],
                              ["c2-miss-rev", "c2-miss-rev-verdict-retry"])
        self.assertFalse(self.gh_log.exists(), "must not open PR when verdict file is absent")

    def test_real_stack_empty_verdict_releases_review_workers_and_stops_after_retry(self) -> None:
        self._setup_real_stack(verdict_mode="empty", include_report_path=True)
        proc = self._run_real_driver(run_id="c2-empty")
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("malformed verdict retry exhausted", proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertCountEqual([e["node"] for e in events if e["type"] == "worker_release" and e.get("node_type") == "review"],
                              ["c2-empty-rev", "c2-empty-rev-verdict-retry"])
        self.assertFalse(self.gh_log.exists())

    def test_real_stack_missing_report_path_symlink_verdict_is_rejected(self) -> None:
        # Both an escaping symlink (outside state_dir) and an internal symlink (inside state_dir) must be rejected cleanly.
        for mode, rid in (("symlink", "c2-sym-ext"), ("internal_symlink", "c2-sym-int")):
            with self.subTest(mode=mode):
                if self.state_dir.exists():
                    shutil.rmtree(self.state_dir)
                if self.writer_wt.exists():
                    shutil.rmtree(self.writer_wt)
                if self.review_wt.exists():
                    shutil.rmtree(self.review_wt)
                for p in self.inbox_dir.glob("*.json"):
                    p.unlink()
                if self.gh_log.exists():
                    self.gh_log.unlink()
                self._setup_real_stack(verdict_mode=mode, include_report_path=False)
                proc = self._run_real_driver(run_id=rid)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("invalid_report_file", proc.stderr)
                self.assertFalse(self.gh_log.exists(), "must not follow symlinked verdict fallback")


if __name__ == "__main__":
    unittest.main()
