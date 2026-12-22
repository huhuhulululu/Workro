"""End-to-end and seam tests for ``workro go`` on fake orca, gh, and git remote."""
from __future__ import annotations

import contextlib, fcntl, io, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

from tests._helpers_cli_run import any_stages, ensure_bare, git_identity_env, plane_limits, policy_docs, readings_without_valid, write_exec, write_json_docs
from tests.test_s9_intake_split import _task
from tests.test_workro_run import FAKE_CAPACITY_SCRIPT
from workro import cli, entry

REPO = entry.GO_REPOS[0]
ROOT_TREE = Path(__file__).resolve().parent.parent
PROJ_ID = "proj_go_1"

_FAKE_ORCA = '''#!{py}
import fcntl, json, os, re, subprocess, sys
from pathlib import Path
sys.path.insert(0, {src!r})
from workro import accept, orca_probe
R, args = Path({root!r}), sys.argv[1:]
sp, lp, log = R / "orca-state.json", R / "orca.lock", R / "orca-log.jsonl"
def upd(fn):
    with lp.open("a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = json.loads(sp.read_text()) if sp.exists() else {{"n": 0, "d": {{}}, "inbox": {{}}, "wts": {{}}}}
        res = fn(st); tmp = sp.with_suffix(".tmp"); tmp.write_text(json.dumps(st)); tmp.replace(sp); return res
upd(lambda st: log.open("a").write(json.dumps(args) + "\\n"))
ctrl = json.loads((R / "orca-ctrl.json").read_text())
flag = lambda k: args[args.index(k) + 1] if k in args else None
if args[:3] == ["orchestration", "worker-start", "--help"]: print(orca_probe.build_fake_worker_start_help()); sys.exit(0)
if args[:2] == ["repo", "list"]: print(orca_probe.build_fake_repo_list_json([{{"id": {proj!r}, "path": ctrl["repo"], "displayName": "w"}}])); sys.exit(0)
if args[:2] == ["agent", "launch"]: print(json.dumps({{"ok": True, "result": {{"operationId": "op-go-1", "outcome": {{"sessionId": "sess-go-1"}}}}}})); sys.exit(0)
if args[:2] == ["orchestration", "send"]: print(json.dumps({{"ok": True}})); sys.exit(0)
if args[:2] == ["orchestration", "worker-list"]: print(json.dumps({{"ok": True, "result": {{"workers": []}}}})); sys.exit(0)
if args[:2] == ["orchestration", "worker-start"]:
    spec = Path(flag("--spec-file")).read_text(encoding="utf-8")
    n = upd(lambda st: st.__setitem__("n", st["n"] + 1) or st["n"])
    did, tid, term = f"ctx_go_{{n}}", f"task_go_{{n}}", f"term_go_{{n}}"
    m_split = re.search(r"^Write the plan JSON reply to: (.+)$", spec, re.M)
    m_rev = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec)
    if m_split:
        Path(m_split.group(1).strip()).write_text(json.dumps(ctrl["plan"]), encoding="utf-8")
        upd(lambda st: (st["d"].__setitem__(did, {{"state": "succeeded", "liveness": "exited", "term": term}}), st["inbox"].__setitem__(did, {{"dispatchId": did, "taskId": tid, "outcome": "succeeded"}})))
        print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{ctrl['repo']}}"))
    elif m_rev:
        vp = Path(m_rev.group(1)); vp.parent.mkdir(parents=True, exist_ok=True)
        base, tip = re.search(r"\\(([0-9a-f]{{40}})\\.\\.([0-9a-f]{{40}})\\)", spec).groups()
        wt = upd(lambda st: st["wts"][tip])
        diff = accept.compute_diff_sha256(wt, base, tip)[0]
        vp.write_text(json.dumps({{"repo": {repo!r}, "base": base, "tip": tip, "diff_sha256": diff, "verdict": "approve"}}), encoding="utf-8")
        upd(lambda st: (st["d"].__setitem__(did, {{"state": "succeeded", "liveness": "exited", "term": term}}), st["inbox"].__setitem__(did, {{"dispatchId": did, "taskId": tid, "outcome": "succeeded", "reportPath": str(vp)}})))
        print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{wt}}"))
    else:
        if ctrl.get("fail_writer"):
            upd(lambda st: (st["d"].__setitem__(did, {{"state": "failed", "liveness": "exited", "term": term}}), st["inbox"].__setitem__(did, {{"dispatchId": did, "taskId": tid, "outcome": "failed"}})))
            print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{ctrl['repo']}}")); sys.exit(0)
        wt = R / f"wt-{{n}}"
        env = {{**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "workro-test.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}}
        subprocess.run(["git", "-C", ctrl["repo"], "worktree", "add", "-q", "-b", f"wt-{{n}}", str(wt), flag("--base-branch")], check=True, env=env)
        target = re.search(r"Allowed files: ([^,\\n]+)", spec).group(1).strip()
        (wt / target).write_text(f"updated {{n}}\\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", target], check=True, env=env)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"change {{n}}"], check=True, env=env)
        tip = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True, env=env).strip()
        upd(lambda st: (st["wts"].__setitem__(tip, str(wt)), st["d"].__setitem__(did, {{"state": "succeeded", "liveness": "exited", "term": term}}), st["inbox"].__setitem__(did, {{"dispatchId": did, "taskId": tid, "outcome": "succeeded"}})))
        print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{wt}}"))
    sys.exit(0)
if args[:2] == ["orchestration", "worker-show"]:
    d = upd(lambda st: st["d"][flag("--dispatch")])
    print(json.dumps({{"ok": True, "result": {{"dispatchId": flag("--dispatch"), "runId": "r1", "taskId": "t1", "state": d["state"], "liveness": d["liveness"], "terminal": d["term"], "stage": "settled"}}}})); sys.exit(0)
if args[:2] == ["orchestration", "inbox"]:
    msgs = [{{"type": "worker_done", "payload": v}} for v in upd(lambda st: list(st["inbox"].values()))]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}})); sys.exit(0)
if args[:2] in (["orchestration", "worker-release"], ["orchestration", "worker-stop"]): print(json.dumps({{"ok": True}})); sys.exit(0)
if args[:2] == ["terminal", "close"]: print(json.dumps({{"ok": True, "result": {{"close": {{"handle": flag("--terminal"), "ptyKilled": True}}}}}})); sys.exit(0)
sys.exit(2)
'''

_FAKE_GH = '''#!{py}
import fcntl, json, os, re, subprocess, sys
from pathlib import Path
R, REM, args = Path({root!r}), Path({remote!r}), sys.argv[1:]
sp, lp, log = R / "gh-state.json", R / "gh.lock", R / "gh-log.jsonl"
def git(*a):
    env = {{**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "workro-test.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}}
    return subprocess.check_output(["git", "--git-dir", str(REM), *a], text=True, env=env).strip()
def upd(fn):
    with lp.open("a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = json.loads(sp.read_text()) if sp.exists() else {{"next_pr": 7, "prs": {{}}, "comments": {{}}, "signed": False, "merges": 0, "run": None}}
        res = fn(st); tmp = sp.with_suffix(".tmp"); tmp.write_text(json.dumps(st)); tmp.replace(sp); return res
upd(lambda st: log.open("a").write(json.dumps(args) + "\\n"))
flag = lambda k: args[args.index(k) + 1] if k in args else None
if args[:2] == ["pr", "create"]:
    br = flag("--head"); tip = git("rev-parse", f"refs/heads/{{br}}")
    num = upd(lambda st: (n := st["next_pr"], st.__setitem__("next_pr", n + 1), st["prs"].__setitem__(str(n), {{"number": n, "state": "open", "merged": False, "title": "Update", "body": "change", "head": {{"sha": tip}}, "base": {{"ref": "main", "repo": {{"full_name": {repo!r}}}}}, "merge_commit_sha": None, "branch": br}}))[0])
    print(f"https://github.com/{repo}/pull/{{num}}"); sys.exit(0)
if args[:2] == ["pr", "view"]:
    ref = args[2]; pr = upd(lambda st: next((p for p in st["prs"].values() if p["branch"] == ref or str(p["number"]) == ref), None))
    owner, name = {repo!r}.split("/")
    print(json.dumps({{"number": pr["number"], "url": f"https://github.com/{repo}/pull/{{pr['number']}}", "state": "OPEN" if pr["state"] == "open" else "CLOSED", "headRefName": pr["branch"], "headRefOid": pr["head"]["sha"], "baseRefName": "main", "isCrossRepository": False, "headRepository": {{"name": name}}, "headRepositoryOwner": {{"login": owner}}}})); sys.exit(0)
if args[:2] == ["pr", "merge"]:
    num, head = args[2], flag("--match-head-commit")
    main_sha = git("rev-parse", "refs/heads/main"); tree = git("merge-tree", "--write-tree", main_sha, head)
    squash = subprocess.check_output(["git", "--git-dir", str(REM), "-c", "user.name=t", "-c", "user.email=workro-test.invalid", "commit-tree", tree, "-p", main_sha, "-m", f"merge #{{num}}"], text=True).strip()
    git("update-ref", "refs/heads/main", squash)
    upd(lambda st: (st["prs"][str(num)].update(state="closed", merged=True, merge_commit_sha=squash), st.__setitem__("merges", st["merges"] + 1)))
    sys.exit(0)
if args[:2] == ["run", "download"]:
    out = Path(flag("-D")); out.mkdir(parents=True, exist_ok=True)
    main_sha = git("rev-parse", "refs/heads/main")
    pr = upd(lambda st: list(st["prs"].values())[-1])
    tree = git("merge-tree", "--write-tree", main_sha, pr["head"]["sha"])
    (out / "merge-gate-record").write_text(f"{{tree}}\\n2 passed in 0.10s\\n1 passed in 0.10s\\nleak=0\\nsuite_seconds=5\\n"); sys.exit(0)
if args[0] == "api":
    ep = args[1]; post = "--method" in args and flag("--method") == "POST"
    body = json.loads(sys.stdin.read()) if post and "--input" in args else {{}}
    if ep == "user": print(json.dumps({{"login": "operator", "type": "User"}})); sys.exit(0)
    if ep.endswith("/git/ref/heads/main"):
        sha = git("rev-parse", "refs/heads/main")
        print(sha if "--jq" in args else json.dumps({{"ref": "refs/heads/main", "object": {{"type": "commit", "sha": sha}}}})); sys.exit(0)
    if ep == "graphql":
        q = body.get("query", "") or next((a[6:] for a in args if a.startswith("query=")), "")
        v = body.get("variables", {{}})
        pr = upd(lambda st: st["prs"].get(str(v.get("pr"))) or list(st["prs"].values())[-1])
        head = pr["head"]["sha"]
        if "reviewThreads" in q: print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": {{"totalCount": 0, "nodes": []}}}}}}}}}}))
        elif "isInMergeQueue" in q: print(json.dumps({{"data": {{"repository": {{"pullRequest": {{"id": "PR_1", "headRefOid": head, "isInMergeQueue": False, "isMergeQueueEnabled": False, "autoMergeRequest": None}}}}}}}}))
        else: print(json.dumps({{"data": {{"node": {{"headRefOid": head, "commits": {{"nodes": [{{"commit": {{"oid": head, "statusCheckRollup": {{"contexts": {{"pageInfo": {{"hasNextPage": False, "endCursor": None}}, "nodes": [{{"__typename": "CheckRun", "name": "test (py3.9)", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True, "startedAt": "2026-01-01T00:00:00Z", "completedAt": "2026-01-01T00:00:10Z"}}]}}}}}}}}]}}}}}}}}))
        sys.exit(0)
    if m := re.search(r"/pulls/(\\d+)/files", ep):
        pr = upd(lambda st: st["prs"][m.group(1)])
        files = [f for f in git("diff", "--name-only", f"{{git('merge-base', 'refs/heads/main', pr['head']['sha'])}}..{{pr['head']['sha']}}").splitlines() if f]
        print(json.dumps([{{"filename": f}} for f in files])); sys.exit(0)
    if m := re.search(r"/pulls/(\\d+)$", ep):
        print(json.dumps(upd(lambda st: st["prs"][m.group(1)]))); sys.exit(0)
    if m := re.search(r"/commits/([0-9a-f]{{40}})/statuses", ep):
        signed = upd(lambda st: st["signed"])
        print(json.dumps([{{"id": 1, "context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}] if signed else [])); sys.exit(0)
    if m := re.search(r"/issues/(\\d+)/comments", ep):
        n = m.group(1)
        if post:
            c = upd(lambda st: (lst := st["comments"].setdefault(n, []), item := {{"id": len(lst) + 1, "body": body["body"], "user": {{"login": "operator"}}}}, lst.append(item))[1])
            print(json.dumps(c))
        else: print(json.dumps(upd(lambda st: st["comments"].get(n, []))))
        sys.exit(0)
    if "/statuses/" in ep and post: print(json.dumps({{"id": 1, "context": body.get("context"), "state": body.get("state")}})); sys.exit(0)
    if "/dispatches" in ep and post:
        main_sha = git("rev-parse", "refs/heads/main")
        upd(lambda st: st.__setitem__("run", {{"id": 701, "head_sha": main_sha, "head_branch": "main", "run_attempt": 1, "repository": {{"full_name": {repo!r}}}, "head_repository": {{"full_name": {repo!r}}}, "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch", "status": "completed", "conclusion": "success"}}))
        print(json.dumps({{"workflow_run_id": 701}})); sys.exit(0)
    if "/actions/workflows/" in ep and "/runs" in ep:
        r = upd(lambda st: st["run"]); print(json.dumps({{"workflow_runs": [r] if r else []}})); sys.exit(0)
    if "/actions/runs/" in ep:
        print(json.dumps(upd(lambda st: st["run"]))); sys.exit(0)
sys.exit(2)
'''


class GoEndToEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="workro-go-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home, self.cfg, self.state, self.bin = (self.root / n for n in ("home", "cfg", "state", "bin"))
        for d in (self.home, self.cfg, self.state, self.bin): d.mkdir()
        self.remote, self.target, self.engine_src, self.droot = (self.root / n for n in ("remote.git", "target", "engine", "deploy-root"))
        env = git_identity_env(self.home, isolate_config=True)
        git = lambda cwd, *a: subprocess.check_output(["git", *a], cwd=cwd, env=env, text=True).strip()
        ensure_bare(self.remote)
        git(self.root, "--git-dir", str(self.remote), "config", "uploadpack.allowAnySHA1InWant", "true")
        self.target.mkdir()
        git(self.target, "init", "-q", "-b", "main")
        for rel, body in (("AGENTS.md", "# Rules\n"), ("src/pkg/__init__.py", ""), ("src/pkg/alpha.py", "a = 1\n"),
                          ("src/pkg/beta.py", "def beta_only():\n    return 1\n"), ("tests/__init__.py", ""),
                          ("tests/test_boundary.py", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"),
                          ("scripts/leak_scan.py", "import sys\nsys.exit(0)\n")):
            p = self.target / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body, encoding="utf-8")
        git(self.target, "add", "."); git(self.target, "commit", "-q", "-m", "base")
        git(self.target, "remote", "add", "origin", str(self.remote)); git(self.target, "push", "-q", "origin", "main")
        self.base = git(self.target, "rev-parse", "HEAD")
        self.engine_src.mkdir()
        for sub in ("bin", "catalog", "config", "scripts", "skills", "src"):
            shutil.copytree(ROOT_TREE / sub, self.engine_src / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        git(self.engine_src, "init", "-q", "-b", "main"); git(self.engine_src, "add", "."); git(self.engine_src, "commit", "-q", "-m", "engine")
        self.engine_sha = git(self.engine_src, "rev-parse", "HEAD")
        gs = self.droot / "state" / "deploy-main"; gs.mkdir(parents=True)
        for name, text in (("last-deployed", self.engine_sha + "\n"), ("trusted-actors", "operator\nreviewer\n")):
            p = gs / name; p.write_text(text, encoding="utf-8"); p.chmod(0o600)
        vendor = self.cfg / "vendor.env"; vendor.write_text("", encoding="utf-8"); vendor.chmod(0o600)
        (self.cfg / "denylist.txt").write_text("", encoding="utf-8")
        cap = self.cfg / "cap.sh"; write_exec(cap, FAKE_CAPACITY_SCRIPT)
        write_exec(self.bin / "orca", _FAKE_ORCA.format(py=sys.executable, src=str(ROOT_TREE / "src"), root=str(self.root), proj=PROJ_ID, repo=REPO))
        write_exec(self.bin / "gh", _FAKE_GH.format(py=sys.executable, root=str(self.root), remote=str(self.remote), repo=REPO))
        legacy, repo_pol = policy_docs(REPO, local_only=True)
        lane = lambda lid, ag: {"id": lid, "agent": ag, "account_lane": ag, "placement": "local", "priority": 0, "key": "direct",
                                "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked",
                                "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "fixture"}
        routing = {"ratings": [
            {"id": "diag-o", "source": "catalog/model-info.json#gpt-6.2-sol/high", "task_type": "diagnose", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-sol", "effort": "high", "priority": 0},
            {"id": "impl-o", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
            {"id": "rev-c", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
        ], "groups": {"openai": ["openai"], "anthropic": ["anthropic"]}, "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]}}
        write_json_docs(self.cfg, {
            "routing.json": routing, "lanes.json": {"stages": any_stages(), "lanes": [lane("local_codex", "codex"), lane("local_claude", "claude")]},
            "limits.json": plane_limits(), "readings-map.json": readings_without_valid(),
            "legacy-policy.json": legacy, "config.json": {"legacy_repo_policy_path": "legacy-policy.json"}, "repo-policy.json": repo_pol,
            "deploy.json": {"deploy_root": str(self.droot), "engine_repo": str(self.engine_src), "vendor_env_file": str(vendor), "capacity_script": str(cap)},
            "accept-policy.json": {"repos": {REPO: {"repo": REPO, "auto_merge": True, "verify_commands": ["python3 scripts/leak_scan.py"]}}},
            "local-exec.json": {"repos": {REPO: str(self.target)}, "repo_push_urls": {REPO: self.remote.as_uri()}, "repo_selectors": {REPO: f"id:{PROJ_ID}"},
                                "worktree_selectors": {REPO: "new-top-level"}, "agents": {"claude": "claude", "codex": "codex"},
                                "entries": {"orca_cmd": "orca", "git_cmd": "git"}},
        })
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_STATE_DIR": str(self.state), "WORKRO_CAPACITY_SCRIPT": str(cap), "ORCA_CLI_COMMAND": "orca",
            "ORCA_AGENT_SESSION_ID": "origin-1", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "tok-1",
        })
        self.env_patch.start(); self.addCleanup(self.env_patch.stop)

    def _set_orca(self, plan, **extra):
        (self.root / "orca-ctrl.json").write_text(json.dumps({"repo": str(self.target), "plan": plan, **extra}), encoding="utf-8")

    def _orca_starts(self):
        p = self.root / "orca-log.jsonl"
        return [a for line in p.read_text().splitlines() if (a := json.loads(line))[:2] == ["orchestration", "worker-start"] and "--help" not in a] if p.exists() else []

    def _go(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["go", *argv])
        return rc, json.loads(out.getvalue().splitlines()[-1]), out.getvalue(), err.getvalue()

    def test_e2e_sentence_to_deploy_by_hand_no_automerge(self):
        # 1. Start: sentence -> split worker -> writer -> review -> open PR -> awaiting_ship (no auto-merge despite policy auto_merge=True)
        rc, doc, _, err = self._go("Update alpha module.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
        self.assertEqual(set(doc), {"run", "phase", "status", "reason", "next_command"})
        run_id = doc["run"]
        jpath = self.state / "entry" / run_id / "journal.json"
        journal = json.loads(jpath.read_text())
        self.assertEqual((journal["checkout"], journal["origin"]), (str(self.target), "origin-1"))
        self.assertEqual(journal["children"][0]["child_run"], f"{run_id}-1")
        gh_st = json.loads((self.root / "gh-state.json").read_text())
        self.assertEqual(gh_st["merges"], 0)
        # 2. Resume without signature -> asks for signature
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "awaiting_signature"), err)
        self.assertIn(f"--resume {run_id}", doc["next_command"])
        # 3. Sign PR head, resume -> merges once -> deploy_by_hand with deploy command
        gh_st = json.loads((self.root / "gh-state.json").read_text()); gh_st["signed"] = True
        (self.root / "gh-state.json").write_text(json.dumps(gh_st))
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "deploy_by_hand"), err)
        self.assertIn("workro.deploy_hosts", doc["next_command"])
        self.assertEqual(json.loads((self.root / "gh-state.json").read_text())["merges"], 1)

    def test_kills_refusals_hard_deps_and_disabled_repo(self):
        # Disabled repo starts nothing
        rc, doc, _, _ = self._go("Nope.", "--repo", "other/Repo")
        self.assertEqual((rc, doc["status"], doc["reason"], list(self.state.iterdir())), (1, "refused", "repo_not_enabled", []))
        # Kill between split and journal write -> resumes with same specs & no second split worker; half-written plan_dir refused
        orig_write = entry._write_json
        class _Kill(BaseException): pass
        def kill_split(path, data):
            if path.name == "journal.json" and data.get("phase") == "drive": raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_split), self.assertRaises(_Kill):
            self._go("Update alpha.", "--repo", REPO)
        run_id = next((self.state / "entry").iterdir()).name
        starts_after_split = len(self._orca_starts())
        # Kill between drive and journal write -> resumes without second dispatch
        def kill_drive(path, data):
            if path.name == "journal.json" and data.get("phase") == "ship": raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_drive), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        starts_after_drive = len(self._orca_starts())
        self.assertEqual(starts_after_drive, starts_after_split + 2)  # 1 writer + 1 review, 0 second split
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["reason"], len(self._orca_starts())), (20, "awaiting_ship", starts_after_drive), err)
        # Task without open PR -> refused with engine reason & resume command
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]}, fail_writer=True)
        rc, doc, _, _ = self._go("Fail writer.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"]), (1, "drive", "refused"))
        self.assertTrue(doc["reason"] and doc["reason"] != "PhaseRefused")
        self.assertIn(f"--resume {doc['run']}", doc["next_command"])
        # Parsed split refusal (scope) replays on resume with a new go command, not resume
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"], prompt="Inline `beta_only` into alpha."), verify=["python3 scripts/leak_scan.py"])]})
        rc1, d1, _, _ = self._go("Bad scope.", "--repo", REPO)
        s_count = len(self._orca_starts())
        rc2, d2, _, _ = self._go("--resume", d1["run"])
        self.assertEqual((rc1, rc2, d1["reason"], d2["reason"], len(self._orca_starts())), (1, 1, "scope", "scope", s_count))
        self.assertNotIn("--resume", d1["next_command"]); self.assertIn("go ", d1["next_command"])
        # Half-written plan_dir (no completion marker) is not treated as a finished plan
        plan_dir = self.state / "entry" / d1["run"] / "plan"
        (plan_dir / "alpha.json").write_text('{"id":"alpha","task_file":"alpha.md"}', encoding="utf-8")
        rc3, d3, _, _ = self._go("--resume", d1["run"])
        self.assertEqual((rc3, d3["status"]), (1, "refused"))


if __name__ == "__main__":
    unittest.main()
