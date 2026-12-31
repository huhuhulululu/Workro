"""End-to-end and seam tests for ``workro go`` on fake orca, gh, and git remote."""
from __future__ import annotations

import contextlib, fcntl, io, json, os, shlex, shutil, signal, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

from tests._helpers_cli_run import any_stages, ensure_bare, git_identity_env, plane_limits, policy_docs, readings_without_valid, write_exec, write_json_docs
from tests.cli_harness import write_synthetic_repo_policy
from tests._helpers_s1b_entry import pause_after_drive
from tests._helpers_intake_split import _task
from tests._helpers_workro_run import FAKE_CAPACITY_SCRIPT
from workro import cli, deploy_hosts, engine_checkout, entry, entry_ship, intake_split, ship, split_worker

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
out = lambda obj: (print(json.dumps(obj)), sys.exit(0))
if args[:3] == ["orchestration", "worker-start", "--help"]: print(orca_probe.build_fake_worker_start_help()); sys.exit(0)
if args[:2] == ["repo", "list"]: print(orca_probe.build_fake_repo_list_json([{{"id": {proj!r}, "path": ctrl["repo"], "displayName": "w"}}])); sys.exit(0)
if args[:2] == ["agent", "launch"]: out({{"ok": True, "result": {{"operationId": "op-go-1", "outcome": {{"sessionId": "sess-go-1"}}}}}})
if args[:2] in (["orchestration", "send"], ["orchestration", "worker-release"], ["orchestration", "worker-stop"]): out({{"ok": True}})
if args[:2] == ["orchestration", "worker-list"]: out({{"ok": True, "result": {{"workers": []}}}})
if args[:2] == ["terminal", "close"]: out({{"ok": True, "result": {{"close": {{"handle": flag("--terminal"), "ptyKilled": True}}}}}})
if args[:2] == ["orchestration", "worker-show"]:
    d = upd(lambda st: st["d"][flag("--dispatch")])
    if (R / "hold-writer").exists() and flag("--dispatch") == "ctx_go_1":
        (R / "polling-writer").touch()
        d.update(state="running", liveness="running")
    out({{"ok": True, "result": {{"dispatchId": flag("--dispatch"), "runId": "r1", "taskId": "t1", "state": d["state"], "liveness": d["liveness"], "terminal": d["term"], "stage": "settled"}}}})
if args[:2] == ["orchestration", "inbox"]:
    msgs = [{{"type": "worker_done", "payload": v}} for v in upd(lambda st: list(st["inbox"].values()))]
    out({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}})
if args[:2] == ["orchestration", "worker-start"]:
    spec = Path(flag("--spec-file")).read_text(encoding="utf-8")
    n = upd(lambda st: st.__setitem__("n", st["n"] + 1) or st["n"])
    did, tid, term = f"ctx_go_{{n}}", f"task_go_{{n}}", f"term_go_{{n}}"
    rec = lambda s, ws, rp=None, tip=None: (upd(lambda st: ((tip and st["wts"].__setitem__(tip, ws)), st["d"].__setitem__(did, {{"state": s, "liveness": "exited", "term": term}}), st["inbox"].__setitem__(did, {{"dispatchId": did, "taskId": tid, "outcome": s, **({{"reportPath": rp}} if rp else {{}})}}))), print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{ws}}")), sys.exit(0))
    if m := re.search(r"^Write the plan JSON reply to: (.+)$", spec, re.M):
        Path(m.group(1).strip()).write_text(json.dumps(ctrl["plan"]), encoding="utf-8"); rec("succeeded", ctrl["repo"])
    if m := re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec):
        vp = Path(m.group(1)); vp.parent.mkdir(parents=True, exist_ok=True)
        base, tip = re.search(r"\\(([0-9a-f]{{40}})\\.\\.([0-9a-f]{{40}})\\)", spec).groups(); wt = upd(lambda st: st["wts"][tip])
        verdict = "reject: needs fix" if ctrl.get("reject_review") and n <= 3 else "approve"
        vp.write_text(json.dumps({{"repo": {repo!r}, "base": base, "tip": tip, "diff_sha256": accept.compute_diff_sha256(wt, base, tip)[0], "verdict": verdict}}), encoding="utf-8")
        rec("succeeded", wt, str(vp))
    if ctrl.get("fail_writer"): rec("failed", ctrl["repo"])
    if ctrl.get("hang_writer") or (ctrl.get("hang_rework_writer") and n >= 4):
        upd(lambda st: st["d"].__setitem__(did, {{"state": "running", "liveness": "running", "term": term}}))
        print(orca_probe.format_receipt_line(did, task_id=tid, agent=flag("--agent"), model=flag("--model"), terminal=term, workspace=f"{proj}::{{ctrl['repo']}}"))
        sys.exit(0)
    wt = R / f"wt-{{n}}"; env = {{**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "workro-test.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}}
    upd(lambda st: subprocess.run(["git", "-C", ctrl["repo"], "worktree", "add", "-q", "-b", f"wt-{{n}}", str(wt), flag("--base-branch")], check=True, env=env))
    target = re.search(r"Allowed files: ([^,\\n]+)", spec).group(1).strip(); (wt / target).write_text(f"updated = {{n}}\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt), "add", target], check=True, env=env); subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", f"change {{n}}"], check=True, env=env)
    rec("succeeded", str(wt), tip=subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True, env=env).strip())
sys.exit(2)
'''

_FAKE_GH = '''#!{py}
import fcntl, json, os, re, subprocess, sys
from pathlib import Path
R, REM, args = Path({root!r}), Path({remote!r}), sys.argv[1:]
sp, lp = R / "gh-state.json", R / "gh.lock"
def git(*a):
    env = {{**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "workro-test.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}}
    return subprocess.check_output(["git", "--git-dir", str(REM), *a], text=True, env=env).strip()
def upd(fn):
    with lp.open("a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = json.loads(sp.read_text()) if sp.exists() else {{"next_pr": 7, "prs": {{}}, "comments": {{}}, "signed": False, "merges": 0, "run": None, "next_run": 701}}
        res = fn(st); tmp = sp.with_suffix(".tmp"); tmp.write_text(json.dumps(st)); tmp.replace(sp); return res
flag = lambda k: args[args.index(k) + 1] if k in args else None
out = lambda obj: (print(json.dumps(obj)), sys.exit(0))
if args[:2] == ["pr", "create"]:
    br = flag("--head"); tip = git("rev-parse", f"refs/heads/{{br}}")
    num = upd(lambda st: (n := st["next_pr"], st.__setitem__("next_pr", n + 1), st["prs"].__setitem__(str(n), {{"number": n, "state": "open", "merged": False, "title": "Update", "body": "change", "head": {{"sha": tip}}, "base": {{"ref": "main", "repo": {{"full_name": {repo!r}}}}}, "merge_commit_sha": None, "branch": br}}))[0])
    print(f"https://github.com/{repo}/pull/{{num}}"); sys.exit(0)
if args[:2] == ["pr", "view"]:
    ref, (owner, name) = args[2], {repo!r}.split("/")
    pr = upd(lambda st: next((p for p in st["prs"].values() if p["branch"] == ref or str(p["number"]) == ref), None))
    out({{"number": pr["number"], "url": f"https://github.com/{repo}/pull/{{pr['number']}}", "state": "OPEN" if pr["state"] == "open" else "CLOSED", "headRefName": pr["branch"], "headRefOid": pr["head"]["sha"], "baseRefName": "main", "isCrossRepository": False, "headRepository": {{"name": name}}, "headRepositoryOwner": {{"login": owner}}}})
if args[:2] == ["pr", "merge"]:
    num, head = args[2], flag("--match-head-commit"); main_sha = git("rev-parse", "refs/heads/main"); tree = git("merge-tree", "--write-tree", main_sha, head)
    squash = subprocess.check_output(["git", "--git-dir", str(REM), "-c", "user.name=t", "-c", "user.email=workro-test.invalid", "commit-tree", tree, "-p", main_sha, "-m", f"merge #{{num}}"], text=True).strip()
    git("update-ref", "refs/heads/main", squash)
    upd(lambda st: (st["prs"][str(num)].update(state="closed", merged=True, merge_commit_sha=squash), st.__setitem__("merges", st["merges"] + 1))); sys.exit(0)
if args[:2] == ["run", "list"]:
    head = flag("--commit")
    pr = upd(lambda st: (st.setdefault("run_list_calls", []).append(head), next(p for p in st["prs"].values() if p["head"]["sha"] == head))[1])
    mode = (R / "gh-ci-mode.txt").read_text(encoding="utf-8").strip() if (R / "gh-ci-mode.txt").exists() else ""
    if mode == "fail": print("gh run list failed", file=sys.stderr); sys.exit(1)
    if mode == "in_progress": out([dict(databaseId=1000 + pr["number"], headSha=head, status="in_progress", conclusion=None, startedAt=1, updatedAt=2)])
    out([dict(databaseId=1000 + pr["number"], headSha=head, status="completed", conclusion="success", startedAt=1, updatedAt=2)])
if args[:2] == ["run", "download"]:
    d = Path(flag("-D")); d.mkdir(parents=True, exist_ok=True); run = upd(lambda st: st["run"])
    tree = git("merge-tree", "--write-tree", run["head_sha"], run["heads"][0])
    (d / "merge-gate-record").write_text(f"{{tree}}\\n2 passed in 0.10s\\n1 passed in 0.10s\\nleak=0\\nsuite_seconds=5\\n"); sys.exit(0)
if args[0] == "api":
    ep = args[3] if args[1] == "--hostname" else args[1]; post = "--method" in args and flag("--method") == "POST"
    body = json.loads(sys.stdin.read()) if post and "--input" in args else {{}}
    if ep == "user": out({{"login": "operator", "type": "User"}})
    if ep.endswith("/git/ref/heads/main"):
        sha = git("rev-parse", "refs/heads/main")
        (print(sha), sys.exit(0)) if "--jq" in args else out({{"ref": "refs/heads/main", "object": {{"type": "commit", "sha": sha}}}})
    if m := re.search(r"/git/commits/([0-9a-f]{{40}})$", ep):
        c = m.group(1); out({{"sha": c, "tree": {{"sha": git("rev-parse", f"{{c}}^{{{{tree}}}}")}}, "parents": [{{"sha": p}} for p in git("show", "-s", "--format=%P", c).split() if p]}})
    if ep == "graphql":
        q = body.get("query", "") or next((a[6:] for a in args if a.startswith("query=")), ""); v = body.get("variables", {{}})
        pk = str(v.get("pr") or (v.get("prId", "")[3:] if str(v.get("prId", "")).startswith("PR_") else ""))
        pr = upd(lambda st: st["prs"].get(pk) or list(st["prs"].values())[-1]); head = pr["head"]["sha"]
        if "reviewThreads" in q: out({{"data": {{"repository": {{"pullRequest": {{"reviewThreads": {{"totalCount": 0, "nodes": []}}}}}}}}}})
        if "isInMergeQueue" in q: out({{"data": {{"repository": {{"pullRequest": {{"id": f"PR_{{pr['number']}}", "headRefOid": head, "isInMergeQueue": False, "isMergeQueueEnabled": False, "autoMergeRequest": None}}}}}}}})
        nodes = [{{"__typename": "CheckRun", "name": f"test (ubuntu-latest, {{py}})", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True, "startedAt": "2026-01-01T00:00:00Z", "completedAt": "2026-01-01T00:00:10Z"}} for py in ("py3.9", "py3.12")]
        out({{"data": {{"node": {{"headRefOid": head, "commits": {{"nodes": [{{"commit": {{"oid": head, "statusCheckRollup": {{"contexts": {{"pageInfo": {{"hasNextPage": False, "endCursor": None}}, "nodes": nodes}}}}}}}}]}}}}}}}})
    if m := re.search(r"/pulls/(\\d+)/files", ep):
        pr = upd(lambda st: st["prs"][m.group(1)])
        out([{{"filename": f}} for f in git("diff", "--name-only", f"{{git('merge-base', 'refs/heads/main', pr['head']['sha'])}}..{{pr['head']['sha']}}").splitlines() if f])
    if m := re.search(r"/pulls/(\\d+)$", ep): out(upd(lambda st: st["prs"][m.group(1)]))
    if re.search(r"/commits/[0-9a-f]{{40}}/pulls[?]", ep): out([])
    if ep.startswith("repos/{repo}/pulls?state=open&"): out([])
    if m := re.search(r"/commits/([0-9a-f]{{40}})/statuses", ep):
        signed = upd(lambda st: st["signed"] is True or m.group(1) in (st["signed"] if isinstance(st["signed"], list) else ()))
        out([{{"id": 1, "context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}] if signed or (R / "signed").exists() else [])
    if m := re.search(r"/issues/(\\d+)/comments", ep):
        n = m.group(1)
        out(upd(lambda st: (lst := st["comments"].setdefault(n, []), item := {{"id": len(lst) + 1, "body": body["body"], "user": {{"login": "operator"}}}}, lst.append(item))[1]) if post else upd(lambda st: st["comments"].get(n, [])))
    if "/statuses/" in ep and post: out({{"id": 1, "context": body.get("context"), "state": body.get("state")}})
    if "/dispatches" in ep and post:
        inp = body.get("inputs") or {{}}; main_sha = inp.get("base_sha") or git("rev-parse", "refs/heads/main")
        heads = (inp.get("head_shas") or "").split() or [upd(lambda st: list(st["prs"].values())[-1]["head"]["sha"])]
        def rec_run(st):
            rid = st.get("next_run", 701); st["next_run"] = rid + 1
            st["run"] = {{"id": rid, "head_sha": main_sha, "heads": heads, "head_branch": "main", "run_attempt": 1, "repository": {{"full_name": {repo!r}}}, "head_repository": {{"full_name": {repo!r}}}, "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch", "status": "completed", "conclusion": "success"}}
            return rid
        out({{"workflow_run_id": upd(rec_run)}})
    if "/actions/workflows/" in ep and "/runs" in ep: r = upd(lambda st: st["run"]); out({{"workflow_runs": [r] if r else []}})
    if "/actions/runs/" in ep: out(upd(lambda st: st["run"]))
sys.exit(2)
'''


class GoEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="workro-go-eng-")
        cls.addClassCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        home, eng = root / "home", root / "engine"
        home.mkdir(); eng.mkdir()
        env = git_identity_env(home, isolate_config=True)
        for sub in ("bin", "catalog", "config", "scripts", "skills", "src"):
            shutil.copytree(ROOT_TREE / sub, eng / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for args in (("init", "-q", "-b", "main"), ("add", "."), ("commit", "-q", "-m", "engine")):
            subprocess.check_output(["git", *args], cwd=eng, env=env, text=True, timeout=15)
        cls._engine_src = eng
        cls._engine_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=eng, env=env, text=True, timeout=15).strip()
        rev_file = eng / "scripts" / "engine_rev.txt"
        rev_file.write_text("v2\n", encoding="utf-8")
        subprocess.check_output(["git", "add", "scripts/engine_rev.txt"], cwd=eng, env=env, text=True, timeout=15)
        subprocess.check_output(["git", "commit", "-q", "-m", "engine-v2"], cwd=eng, env=env, text=True, timeout=15)
        cls._engine_sha_2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=eng, env=env, text=True, timeout=15).strip()
        rev_file.write_text("v3\n", encoding="utf-8")
        subprocess.check_output(["git", "add", "scripts/engine_rev.txt"], cwd=eng, env=env, text=True, timeout=15)
        subprocess.check_output(["git", "commit", "-q", "-m", "engine-v3"], cwd=eng, env=env, text=True, timeout=15)
        cls._engine_sha_3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=eng, env=env, text=True, timeout=15).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="workro-go-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home, self.cfg, self.state, self.bin = (self.root / n for n in ("home", "cfg", "state", "bin"))
        for d in (self.home, self.cfg, self.state, self.bin): d.mkdir()
        self.remote, self.target, self.droot = (self.root / n for n in ("remote.git", "target", "deploy-root"))
        self.engine_src, self.engine_sha = self._engine_src, self._engine_sha
        self.engine_sha_2, self.engine_sha_3 = self._engine_sha_2, self._engine_sha_3
        self._drive_cmds = []
        self._drive_kw = []
        self.git_env = git_identity_env(self.home, isolate_config=True)
        git = self._git
        ensure_bare(self.remote)
        git(self.root, "--git-dir", str(self.remote), "config", "uploadpack.allowAnySHA1InWant", "true")
        self.target.mkdir(); git(self.target, "init", "-q", "-b", "main")
        for rel, body in (("AGENTS.md", "# Rules\n"), ("src/pkg/__init__.py", ""), ("src/pkg/alpha.py", "a = 1\n"),
                          ("src/pkg/beta.py", "def beta_only():\n    return 1\n"),
                          ("src/pkg/gamma.py", "g = 1\n"), ("src/pkg/delta.py", "d = 1\n"), ("tests/__init__.py", ""),
                          ("tests/test_boundary.py", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"),
                          ("scripts/leak_scan.py", "import sys\nsys.exit(0)\n")):
            p = self.target / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body, encoding="utf-8")
        git(self.target, "add", "."); git(self.target, "commit", "-q", "-m", "base")
        git(self.target, "remote", "add", "origin", str(self.remote)); git(self.target, "push", "-q", "origin", "main")
        self.base = git(self.target, "rev-parse", "HEAD")
        gs = self.droot / "state" / "deploy-main"; gs.mkdir(parents=True)
        for name, text in (("last-deployed", self.engine_sha + "\n"), ("trusted-actors", "operator\nreviewer\n")):
            p = gs / name; p.write_text(text, encoding="utf-8"); p.chmod(0o600)
        vendor = self.cfg / "vendor.env"; vendor.write_text("", encoding="utf-8"); vendor.chmod(0o600)
        (self.cfg / "denylist.txt").write_text("", encoding="utf-8")
        cap = self.cfg / "cap.sh"
        write_exec(cap, FAKE_CAPACITY_SCRIPT
                   + "printf 'grok     acct-b1   7 days 85%%                 可用     -                 实测/grok\\n'\n"
                   + "printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n")
        write_exec(self.bin / "orca", _FAKE_ORCA.format(py=sys.executable, src=str(ROOT_TREE / "src"), root=str(self.root), proj=PROJ_ID, repo=REPO))
        write_exec(self.bin / "gh", _FAKE_GH.format(py=sys.executable, root=str(self.root), remote=str(self.remote), repo=REPO))
        legacy, repo_pol = policy_docs(REPO, local_only=True)
        lane = lambda lid, ag, **kw: {"id": lid, "agent": ag, "account_lane": ag, "placement": "local", "priority": 0, "key": "direct",
                                      "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked",
                                      "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture", "source": "fixture", **kw}
        rt = lambda rid, tt, ag, fam, mod, eff, grp=None, pri=0: {"id": rid, "source": f"catalog/model-info.json#{mod}/{eff}", "task_type": tt, "agent": ag, "family": fam, "group": grp or fam, "model": mod, "effort": eff, "priority": pri}
        routing = {"ratings": [rt("diag-o", "diagnose", "codex", "openai", "gpt-6.2-sol", "high"), rt("impl-o", "implement", "codex", "openai", "gpt-6.2-astra", "xhigh"),
                               rt("impl-g", "implement", "agy", "google", "gemini-4-neon", "high", grp="Gemini Models", pri=1),
                               rt("rev-c", "review", "claude", "anthropic", "claude-fable-5-2", "high"),
                               rt("rev-g", "review", "grok", "xai", "grok-4.7", "high", pri=1),
                               rt("rev-a", "review", "agy", "google", "gemini-4-neon", "high", grp="Gemini Models", pri=2)],
                   "groups": {"openai": ["openai"], "anthropic": ["anthropic"], "xai": ["xai"], "Gemini Models": ["google"]},
                   "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"], "xai": ["acct-b1"], "Gemini Models": ["acct-g1"]}}
        write_json_docs(self.cfg, {
            "routing.json": routing, "lanes.json": {"stages": any_stages(), "lanes": [lane("local_codex", "codex"), lane("local_claude", "claude"), lane("local_grok", "grok", priority=1), lane("local_agy", "agy", orca_agent="antigravity", priority=2)]},
            "limits.json": plane_limits(), "readings-map.json": readings_without_valid(),
            "legacy-policy.json": legacy, "config.json": {"legacy_repo_policy_path": "legacy-policy.json"}, "repo-policy.json": repo_pol,
            "deploy.json": {"deploy_root": str(self.droot), "engine_repo": str(self.engine_src), "vendor_env_file": str(vendor), "capacity_script": str(cap)},
            "accept-policy.json": {"repos": {REPO: {"repo": REPO, "auto_merge": True, "verify_commands": ["python3 scripts/leak_scan.py"]}}},
            "local-exec.json": {"repos": {REPO: str(self.target)}, "repo_push_urls": {REPO: self.remote.as_uri()}, "repo_selectors": {REPO: f"id:{PROJ_ID}"},
                                "worktree_selectors": {REPO: "new-top-level"}, "agents": {"claude": "claude", "codex": "codex", "grok": "grok", "agy": "antigravity"}, "entries": {"orca_cmd": "orca", "git_cmd": "git"}},
        })
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_STATE_DIR": str(self.state), "WORKRO_CAPACITY_SCRIPT": str(cap), "WORKRO_DEPLOY_ROOT": str(self.droot),
            "ORCA_CLI_COMMAND": "orca", "ORCA_AGENT_SESSION_ID": "origin-1", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "tok-1",
        })
        self.env_patch.start(); self.addCleanup(self.env_patch.stop); os.environ.pop("WORKRO_OPS_ENGINE", None)
        orig_ship, orig_src, orig_sub = ship.parse_args, split_worker.worker_reply_source, cli.subprocess.run
        def b_ship(argv):
            a = orig_ship(argv); a.timeout, a.poll_interval = min(a.timeout, 5.0), min(a.poll_interval, 0.05); return a
        def b_sub(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                self._drive_cmds.append((list(cmd), kw.get("cwd")))
                self._drive_kw.append(dict(kw))
                timeouts = [float(cmd[i + 1]) for i, arg in enumerate(cmd) if arg == "--timeout"]
                cmd = [*cmd, "--poll-interval", "0.05", "--timeout", str(min([60, *timeouts]))]
                kw["timeout"] = min(90, kw.get("timeout", 90))
            return orig_sub(cmd, *a, **kw)
        for p in (mock.patch.object(ship, "parse_args", side_effect=b_ship),
                  mock.patch.object(split_worker, "worker_reply_source", side_effect=lambda *a, **kw: orig_src(*a, timeout_s=15.0, poll_s=0.05, **kw)),
                  mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 0.0),
                  mock.patch.object(entry_ship, "SIGNATURE_POLL_SECONDS", 0.01),
                  mock.patch.object(cli, "_scan_soon"),
                  mock.patch.object(cli._GoDeps, "parts_as_runs", False),  # These tests keep the waves of old runs.
                  mock.patch.object(cli.subprocess, "run", side_effect=b_sub)):
            p.start(); self.addCleanup(p.stop)

    def _git(self, cwd, *a):
        return subprocess.check_output(["git", *a], cwd=cwd, env=self.git_env, text=True, timeout=15).strip()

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

    def _run_next(self, doc):
        out, err = io.StringIO(), io.StringIO()
        argv = shlex.split(doc["next_command"])[1:]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, json.loads(out.getvalue().splitlines()[-1]), out.getvalue(), err.getvalue()

    def _gh_state(self):
        return json.loads((self.root / "gh-state.json").read_text(encoding="utf-8"))

    def _signature_counts(self, state):
        return {pr: sum("workro-signature-request" in comment["body"] for comment in state["comments"].get(pr, []))
                for pr in state["prs"]}

    def _sign(self, head=None):
        st = self._gh_state()
        if head is None:
            st["signed"] = True
        else:
            cur = list(st["signed"]) if isinstance(st["signed"], list) else []
            for sha in (head if isinstance(head, list) else [head]):
                if sha not in cur:
                    cur.append(sha)
            st["signed"] = cur
        (self.root / "gh-state.json").write_text(json.dumps(st), encoding="utf-8")

    def _is_ancestor(self, ancestor, descendant):
        proc = subprocess.run(["git", "--git-dir", str(self.remote), "merge-base", "--is-ancestor", ancestor, descendant],
                              env=self.git_env, capture_output=True, text=True, check=False, timeout=15)
        return proc.returncode == 0

    def _install_fake_deploy(self):
        installed = self.droot / "scripts/deploy-host.sh"
        installed.parent.mkdir(exist_ok=True)
        write_exec(installed, '#!/bin/sh\n[ "$1" = deploy ] && echo "$2" >> "$HOME/deployed"\n')
        return installed

    def _write_pointer(self, sha):
        p = self.droot / "state" / "deploy-main" / "last-deployed"
        p.write_text(sha + "\n", encoding="utf-8")
        p.chmod(0o600)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_e2e_sentence_to_deploy_by_hand_no_automerge(self):
        # Advance remote main ahead of local target checkout without moving local main/HEAD
        adv = self.root / "adv"; self._git(self.root, "clone", "-q", "-b", "main", str(self.remote), str(adv))
        (adv / "AGENTS.md").write_text("# Rules v2\n", encoding="utf-8")
        self._git(adv, "add", "AGENTS.md"); self._git(adv, "commit", "-q", "-m", "remote-ahead"); self._git(adv, "push", "-q", "origin", "main")
        remote_head = self._git(adv, "rev-parse", "HEAD"); self.assertNotEqual(remote_head, self.base)
        # Include a task with only hard_deps (deferred out of first wave)
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
                                  dict(_task("beta", ["src/pkg/beta.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]), verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"])]})
        orig_sg = intake_split.split_goal
        def sg_hard_deps(*a, **kw):
            paths = orig_sg(*a, **kw)
            for p in paths:
                d = json.loads(p.read_text(encoding="utf-8"))
                if d.get("depends_on"): d["hard_deps"] = d.pop("depends_on"); p.write_text(json.dumps(d), encoding="utf-8")
            return paths
        with mock.patch.object(intake_split, "split_goal", side_effect=sg_hard_deps):
            rc, doc, _, err = self._go("Update alpha module.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
        self.assertEqual(set(doc), {"run", "phase", "status", "reason", "next_command", "deferred", "prs"})
        self.assertEqual(doc["deferred"], ["beta"])
        run_id = doc["run"]; jpath = self.state / "entry" / run_id / "journal.json"; journal = json.loads(jpath.read_text())
        self.assertEqual((journal["checkout"], journal["origin"], journal["base_sha"], journal["deferred"]), (str(self.target), "origin-1", remote_head, ["beta"]))
        self.assertEqual((self._git(self.target, "rev-parse", "HEAD"), self._git(self.target, "rev-parse", "refs/heads/main")), (self.base, self.base))
        self.assertEqual(journal["children"][0]["child_run"], f"{run_id}-1")
        metadata = json.loads((Path(journal["state_dir"]) / "run-metadata.json").read_text())
        self.assertEqual(metadata["ci_run_map"], {"alpha": 1000 + journal["children"][0]["pr"]})
        self.assertEqual(json.loads((self.root / "gh-state.json").read_text())["merges"], 0)
        # Run lock busy refuses concurrent resume
        with (self.state / "entry" / run_id / "run.lock").open("r+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc_b, doc_b, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc_b, doc_b["status"], doc_b["reason"]), (1, "refused", "run_busy"))
        # Resume without signature -> asks for signature; then sign -> merges alpha and drives beta (hard_deps) in wave 2
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]), (20, "ship", "waiting", "awaiting_signature", ["beta"]), err)
        self.assertIn(f"--resume {run_id}", doc["next_command"])
        gh_st = json.loads((self.root / "gh-state.json").read_text()); gh_st["signed"] = True
        (self.root / "gh-state.json").write_text(json.dumps(gh_st))
        directory = self.home / ".local/state/workro-ship" / ship.accept_core._canonical_sha256(REPO.lower())
        lock, merges_at_pause = ship.ship_lock(directory, remote_head, readonly=False), []
        lock.__enter__()
        def free_lock(_seconds):
            merges_at_pause.append(self._gh_state()["merges"]); lock.__exit__(None, None, None)
        with mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 10.0), \
                mock.patch.object(entry_ship, "_monotonic", side_effect=lambda: 0.0), \
                mock.patch.object(entry_ship, "_sleep", side_effect=free_lock):
            rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual(merges_at_pause, [0])
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]), (20, "drive", "waiting", "awaiting_ship", []), err)
        self.assertEqual(self._gh_state()["merges"], 1)
        j2 = json.loads(jpath.read_text())
        self.assertEqual((j2["wave"], [c["child_run"] for c in j2["children"]]), (2, [f"{run_id}-1", f"{run_id}-w2-1"]))
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]), (20, "ship", "waiting", "deploy_by_hand", []), err)
        commit = self._git(self.remote, "rev-parse", "refs/heads/main")
        self._install_fake_deploy()
        subprocess.run(shlex.split(doc["next_command"]), check=True, timeout=5)
        self.assertEqual((self.home / "deployed").read_text().strip(), commit)
        self.assertEqual(json.loads((self.root / "gh-state.json").read_text())["merges"], 2)

    def test_two_runs_wait_for_the_lock_and_merge_in_turn(self):
        def go(name):
            self._set_orca({"tasks": [dict(_task(name, [f"src/pkg/{name}.py"]), verify=["python3 scripts/leak_scan.py"])]})
            rc, doc, _, err = self._go(f"Update {name}.", "--repo", REPO)
            self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]),
                             (20, "ship", "waiting", "deploy_by_hand"), (name, err))

        now = 0.0
        signed, lock_waits = [], []

        def pause(seconds):
            nonlocal now
            now += seconds
            state = self._gh_state()
            self.assertEqual(state["merges"], 0)
            for pr, info in state["prs"].items():
                if pr not in signed:
                    self.assertEqual(self._signature_counts(state)[pr], 1)
                    self._sign(info["head"]["sha"])
                    signed.append(pr)
                    return
            # With its signature present, each order now waits for the third holder.
            lock_waits.append(signed[-1])
            if len(lock_waits) == 1:
                go("beta")
            else:
                self.assertEqual(lock_waits, signed)
                holder.close()

        directory = self.home / ".local/state/workro-ship" / ship.accept_core._canonical_sha256(REPO.lower())
        with (contextlib.ExitStack() as holder,
              mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 10.0),
              mock.patch.object(entry_ship, "_monotonic", side_effect=lambda: now),
              mock.patch.object(entry_ship, "_sleep", side_effect=pause)):
            holder.enter_context(ship.ship_lock(directory, self.base, readonly=False))
            go("alpha")
        alpha, beta = signed
        state = self._gh_state()
        self.assertEqual((lock_waits, state["merges"]), ([alpha, beta], 2))
        first, second = (state["prs"][pr]["merge_commit_sha"] for pr in (beta, alpha))
        self.assertEqual([self._git(self.remote, "rev-parse", f"{sha}^") for sha in (first, second)], [self.base, first])
        # Alpha was refused on the old main, and its only gate ran on the main that beta left.
        gates = [json.loads(path.read_text())["binding"] for path in directory.glob("run-*.json")]
        self.assertEqual(sorted((gate["pr"], gate["main"]) for gate in gates),
                         sorted([(int(beta), self.base), (int(alpha), first)]))

    def test_handoff_relative_state_directory(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT_TREE / "src"), PATH=f"{ROOT_TREE / 'bin'}:{os.environ['PATH']}", PYTHONDONTWRITEBYTECODE="1")
        env.pop("ORCA_AGENT_SESSION_ID")
        cmd = ["workro", "--state-dir", "state dir", "go", "Update alpha.", "--repo", REPO]
        start = subprocess.run(cmd, cwd=self.root, env=env, text=True, capture_output=True, timeout=10)
        first = json.loads(start.stdout.splitlines()[-1])
        resume = subprocess.run(shlex.split(first["next_command"]), cwd=self.target, env=env, text=True, capture_output=True, timeout=10)
        self.assertEqual((start.returncode, resume.returncode, json.loads(resume.stdout.splitlines()[-1])), (20, 20, first))

    def test_goal_write_failure_returns_go_result(self):
        script = ("import resource, signal, sys; signal.signal(signal.SIGXFSZ, signal.SIG_IGN); "
                  "resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096)); from workro import cli; "
                  "cli._scan_soon = lambda env: None; sys.exit(cli.main())")
        proc = subprocess.run([sys.executable, "-B", "-c", script, "go", "a" * 6144, "--repo", REPO],
                              capture_output=True, text=True, timeout=10)
        doc = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(set(doc), {"run", "phase", "status", "reason", "next_command", "deferred", "prs"})
        self.assertEqual((proc.returncode, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (1, "handoff", "refused", "entry_state_unavailable", []))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_kills_refusals_hard_deps_and_disabled_repo(self):
        # Disabled repo starts nothing
        rc, doc, _, _ = self._go("Nope.", "--repo", "other/Repo")
        self.assertEqual((rc, doc["status"], doc["reason"], list(self.state.iterdir())), (1, "refused", "repo_policy_missing_entry", []))
        # Kill between split and journal write -> resumes with same specs & no second split worker; half-written plan_dir refused
        orig_write = entry._write_json
        class _Kill(BaseException): pass
        script = """import os, sys
from workro import cli, intake_split
cli._scan_soon = lambda env: None
split = intake_split.split_goal
def stop_after_split(*args, **kwargs):
    split(*args, **kwargs)
    os._exit(77)
intake_split.split_goal = stop_after_split
sys.exit(cli.main())
"""
        stopped = subprocess.run([sys.executable, "-B", "-c", script, "go", "Update alpha.", "--repo", REPO],
                                 timeout=25, capture_output=True, text=True)
        self.assertEqual(stopped.returncode, 77, stopped.stderr)
        run_dir, = (self.state / "entry").iterdir()
        run_id = run_dir.name
        starts_after_split = len(self._orca_starts())
        prompt = run_dir / "plan/alpha.md"
        prompt.rename(run_dir / "saved.md")
        rc, refused, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc, refused["reason"]), (1, "plan_dir_incomplete"))
        (run_dir / "saved.md").rename(prompt)
        # Kill between drive and journal write -> resumes without second dispatch
        def kill_drive(path, data):
            if path.name == "journal.json" and data.get("phase") == "ship": raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_drive), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        starts_after_drive = len(self._orca_starts())
        self.assertEqual(starts_after_drive, starts_after_split + 2)  # 1 writer + 1 review, 0 second split
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["reason"], doc["deferred"], len(self._orca_starts())),
                         (20, "awaiting_ship", [], starts_after_drive), err)
        # Acceptance J: run without dependencies behaves as before, with deferred=[].
        rc, d_sig, _, err = self._run_next(doc)
        self.assertEqual((rc, d_sig["phase"], d_sig["status"], d_sig["reason"], d_sig["deferred"]),
                         (20, "ship", "waiting", "awaiting_signature", []), err)
        solo_j = json.loads((self.state / "entry" / run_id / "journal.json").read_text())
        self._sign(solo_j["children"][0]["head"])
        rc, d_dep, _, err = self._run_next(d_sig)
        self.assertEqual((rc, d_dep["phase"], d_dep["status"], d_dep["reason"], d_dep["deferred"]),
                         (20, "ship", "waiting", "deploy_by_hand", []), err)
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
        routing = self.cfg / "routing.json"
        routing.rename(self.cfg / "saved.json")
        rc2, d2, _, _ = self._go("--resume", d1["run"])
        (self.cfg / "saved.json").rename(routing)
        self.assertEqual((rc1, rc2, d1, len(self._orca_starts())), (1, 1, d2, s_count))
        self.assertEqual(d1["reason"], "scope")
        self.assertNotIn("--resume", d1["next_command"]); self.assertIn("go ", d1["next_command"])
        # Batch of two wave-1 specs (+ deferred gamma) gives every wave-1 task its child_run and tests Acceptance G refusals.
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"]),
            dict(_task("gamma", ["src/pkg/gamma.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"]),
        ]})
        rc_m, d_m, _, err_m = self._go("Update alpha and beta.", "--repo", REPO)
        self.assertEqual((rc_m, d_m["reason"], d_m["deferred"]), (20, "awaiting_ship", ["gamma"]), err_m)
        grun = d_m["run"]; gj = json.loads((self.state / "entry" / grun / "journal.json").read_text())
        children = gj["children"]
        self.assertEqual([c["child_run"] for c in children], [f"{grun}-1", f"{grun}-2"])
        for c in children: self.assertTrue({"pr", "head", "base_sha", "risk", "spec", "child_run"} <= set(c))
        self._sign([c["head"] for c in children])
        starts_before_g = len(self._orca_starts())
        pr_beta = str(children[1]["pr"])
        gh_st = self._gh_state(); gh_st["prs"][pr_beta]["state"] = "closed"
        (self.root / "gh-state.json").write_text(json.dumps(gh_st), encoding="utf-8")
        rc, ref_closed, _, _ = self._run_next(d_m)
        self.assertEqual((rc, ref_closed["status"], ref_closed["reason"], ref_closed["deferred"]),
                         (1, "refused", "pr_not_open", ["gamma"]))
        self.assertIn(f"--resume {grun}", ref_closed["next_command"])
        self.assertEqual(len(self._orca_starts()), starts_before_g)
        gh_st = self._gh_state(); gh_st["prs"][pr_beta]["state"] = "open"
        (self.root / "gh-state.json").write_text(json.dumps(gh_st), encoding="utf-8")
        ledger_path = Path(gj["state_dir"]) / "ledger.jsonl"
        orig_ledger = ledger_path.read_text(encoding="utf-8")
        kept = [ln for ln in orig_ledger.splitlines() if not (json.loads(ln).get("type") == "accept" and f"{grun}-2-rev" in str(json.loads(ln).get("node", "")))]
        ledger_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        rc, ref_verdict, _, _ = self._run_next(ref_closed)
        self.assertEqual((rc, ref_verdict["status"], ref_verdict["reason"], ref_verdict["deferred"]),
                         (1, "refused", "missing_verdict_file", ["gamma"]))
        self.assertIn(f"--resume {grun}", ref_verdict["next_command"])
        self.assertEqual(len(self._orca_starts()), starts_before_g)
        ledger_path.write_text(orig_ledger, encoding="utf-8")
        gplan = self.state / "entry" / grun / "plan" / "gamma.json"
        gp = json.loads(gplan.read_text(encoding="utf-8")); gp["depends_on"] = [{"id": "nonexistent", "evidence": {"kind": "file", "ref": "x"}}]
        gplan.write_text(json.dumps(gp), encoding="utf-8")
        rc, ref_stuck, _, _ = self._run_next(ref_verdict)
        self.assertEqual((rc, ref_stuck["status"], ref_stuck["reason"], ref_stuck["deferred"]),
                         (1, "refused", "deferred_unstartable", ["gamma"]))
        self.assertEqual(len(self._orca_starts()), starts_before_g)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_split_risk_floor_and_model_upgrade(self):
        for op_risk, model_risk, task_id, path in (
            ("high", "small", "alpha", "src/pkg/alpha.py"),
            ("normal", "high", "beta", "src/pkg/beta.py"),
        ):
            with self.subTest(op_risk=op_risk, model_risk=model_risk):
                before = len(self._orca_starts())
                self._set_orca({"tasks": [dict(_task(task_id, [path]), risk=model_risk, verify=["python3 scripts/leak_scan.py"])]})
                rc, doc, _, err = self._go(f"Update {task_id}.", "--repo", REPO, "--risk", op_risk)
                self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
                journal = json.loads((self.state / "entry" / doc["run"] / "journal.json").read_text())
                self.assertEqual(journal["children"][0]["risk"], "high")
                self.assertEqual(json.loads(Path(journal["specs"][0]).read_text())["risk"], "high")
                self.assertEqual(len(self._orca_starts()) - before, 5)  # 1 split + 1 writer + 3 high-risk reviews

    def _bare_setup(self, sentinel="vendor-sentinel-9901"):
        outside = self.root / "outside"; outside.mkdir(exist_ok=True)
        hcfg = self.home / ".config" / "workro"
        if hcfg.exists(): shutil.rmtree(hcfg)
        shutil.copytree(self.cfg, hcfg)
        (hcfg / "vendor.env").write_text(f'WORKRO_REPO_POLICY="/tmp/{sentinel}"\n', encoding="utf-8")
        cap_log = self.root / "cap-ran.txt"
        write_exec(hcfg / "deploy-cap.sh", f'printf "%s\\n" "${{WORKRO_REPO_POLICY:-}}" >> {shlex.quote(str(cap_log))}\n'
                   + (self.cfg / "cap.sh").read_text(encoding="utf-8").split("\n", 1)[1])
        write_json_docs(hcfg, {
            "deploy.json": {**json.loads((hcfg / "deploy.json").read_text(encoding="utf-8")), "vendor_env_file": str(hcfg / "vendor.env"), "capacity_script": str(hcfg / "deploy-cap.sh")},
            "local-exec.json": {**json.loads((hcfg / "local-exec.json").read_text(encoding="utf-8")), "entries": {"orca_cmd": "orca", "git_cmd": "git", "capacity_script": str(self.cfg / "cap.sh")}},
        })
        sys_path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p and not (Path(p) / "workro").exists())
        return outside, hcfg, cap_log, {"HOME": str(self.home), "PATH": f"{self.bin}:{sys_path}"}

    def _run_bin(self, exe, args, cwd, env, timeout=90):
        proc = subprocess.run([str(exe), *args], cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
        return proc, json.loads(proc.stdout.splitlines()[-1])

    def _assert_no_sentinel(self, sentinel, state_dir, *texts):
        for text in texts: self.assertNotIn(sentinel, text)
        for f in state_dir.rglob("*"):
            if f.is_file(): self.assertNotIn(sentinel, f.read_text(encoding="utf-8", errors="replace"))

    def test_bare_env_resume_symlink_and_pythonpath_precedence(self):
        outside, hcfg, _, min_env = self._bare_setup()
        link = outside / "workro-link"; link.symlink_to(ROOT_TREE / "bin" / "workro")
        for exe in (ROOT_TREE / "bin" / "workro", link):
            proc, doc = self._run_bin(exe, ["go", "--resume", "unknown-run-id"], outside, min_env, timeout=15)
            self.assertEqual((proc.returncode, len(proc.stdout.splitlines()), doc["phase"], doc["status"], doc["reason"]), (1, 1, "handoff", "refused", "unknown_run"), proc.stderr)
        decoy = self.root / "decoy-pkg"; (decoy / "workro").mkdir(parents=True)
        (decoy / "workro" / "__init__.py").write_text('raise RuntimeError("wrong workro")\n', encoding="utf-8")
        probe, seen = self.root / "orca-pp.py", self.root / "seen-pp.json"
        write_exec(probe, f"#!{sys.executable}\nimport json, os\nopen({str(seen)!r}, 'w').write(json.dumps({{'pp': os.environ.get('PYTHONPATH', ''), 'cwd': os.path.realpath(os.getcwd())}}))\n"
                          'print(json.dumps({"ok": True, "result": {"operationId": "op-1", "outcome": {"sessionId": "s-1"}}}))\n')
        le = json.loads((hcfg / "local-exec.json").read_text(encoding="utf-8")); le["entries"]["orca_cmd"] = str(probe)
        (hcfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        proc, doc = self._run_bin(ROOT_TREE / "bin" / "workro", ["go", "Check path.", "--repo", REPO], outside, {**min_env, "PYTHONPATH": str(decoy)}, timeout=15)
        rec = json.loads(seen.read_text(encoding="utf-8"))
        self.assertEqual((proc.returncode, doc["status"], rec["pp"].split(os.pathsep), rec["cwd"]), (20, "waiting", [str(ROOT_TREE / "src"), str(decoy)], str(outside)), proc.stderr)

    def test_bare_env_handoff_refusals_and_sentinel(self):
        sentinel = "vendor-sentinel-9901"
        outside, hcfg, _, min_env = self._bare_setup(sentinel)
        proc, doc = self._run_bin(ROOT_TREE / "bin" / "workro", ["go", "Update alpha.", "--repo", REPO], outside, min_env, timeout=15)
        self.assertEqual((proc.returncode, doc["phase"], doc["status"], (self.droot / "checkouts").exists()), (20, "handoff", "waiting", False), proc.stderr)
        nxt = shlex.split(doc["next_command"])
        self.assertTrue(os.path.isabs(nxt[0]) and Path(nxt[0]).name == "workro" and os.access(nxt[0], os.X_OK), nxt)
        launches = lambda: [a for line in (self.root / "orca-log.jsonl").read_text().splitlines() if (a := json.loads(line))[:2] == ["agent", "launch"]]
        prompt = launches()[-1][launches()[-1].index("--prompt") + 1]
        self.assertTrue(prompt.splitlines()[-1].startswith(nxt[0]) and sentinel not in prompt)
        other = self.root / "other"; other.mkdir()
        proc2, doc2 = self._run_bin(nxt[0], nxt[1:], other, min_env, timeout=15)
        self.assertEqual((proc2.returncode, doc2), (20, doc), proc2.stderr)
        self._assert_no_sentinel(sentinel, hcfg / "state", proc.stdout, proc.stderr, proc2.stdout, proc2.stderr)
        sess_env = {**min_env, "ORCA_AGENT_SESSION_ID": "origin-1", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "tok-1"}
        deploy = json.loads((hcfg / "deploy.json").read_text(encoding="utf-8")); deploy.pop("vendor_env_file")
        (hcfg / "deploy.json").write_text(json.dumps(deploy), encoding="utf-8")
        before = len(launches())
        for env in (min_env, sess_env):
            p_r, d_r = self._run_bin(ROOT_TREE / "bin" / "workro", ["go", "No vendor.", "--repo", REPO], outside, env, timeout=15)
            self.assertEqual((p_r.returncode, d_r["phase"], d_r["status"], d_r["reason"]), (1, "handoff", "refused", "engine_vendor_env_missing"), p_r.stderr)
        (hcfg / "deploy.json").unlink()
        p_m, d_m = self._run_bin(ROOT_TREE / "bin" / "workro", ["go", "No deploy.", "--repo", REPO], outside, sess_env, timeout=15)
        self.assertEqual((p_m.returncode, d_m["phase"], d_m["status"], d_m["reason"], len(launches()), self._orca_starts()), (1, "handoff", "refused", "engine_vendor_env_missing", before, []), p_m.stderr)

    def test_bare_env_split_copy_no_pycache_and_ship_resume(self):
        sentinel = "vendor-sentinel-9902"
        outside, hcfg, cap_log, min_env = self._bare_setup(sentinel)
        sess_env = {**min_env, "ORCA_AGENT_SESSION_ID": "origin-1", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "tok-1"}
        copy_tree = self.root / "copy-tree"
        for sub in ("bin", "catalog", "config", "scripts", "skills", "src"):
            shutil.copytree(ROOT_TREE / sub, copy_tree / sub, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        with (copy_tree / "src" / "workro" / "cli.py").open("a", encoding="utf-8") as stream:
            stream.write("\n_scan_soon = lambda env: None\n")
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"], prompt="Inline `beta_only` into alpha."), verify=["python3 scripts/leak_scan.py"])]})
        p_sp, d_sp = self._run_bin(copy_tree / "bin" / "workro", ["go", "Split check.", "--repo", REPO], outside, sess_env, timeout=30)
        self.assertEqual((p_sp.returncode, d_sp["phase"], d_sp["reason"], len(self._orca_starts())), (1, "split", "scope", 2), p_sp.stderr)
        self.assertIn(f"/tmp/{sentinel}", cap_log.read_text(encoding="utf-8"))
        ship_copy = copy_tree / "src" / "workro" / "entry_ship.py"
        ship_copy.write_text(ship_copy.read_text(encoding="utf-8").replace("SIGNATURE_WAIT_SECONDS = 12 * 60 * 60", "SIGNATURE_WAIT_SECONDS = 0", 1), encoding="utf-8")
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        p_go, d_go = self._run_bin(copy_tree / "bin" / "workro", ["go", "Update alpha.", "--repo", REPO], outside, sess_env, timeout=90)
        self.assertEqual((p_go.returncode, d_go["phase"], d_go["status"], d_go["reason"]), (20, "ship", "waiting", "awaiting_signature"), p_go.stderr)
        self.assertEqual((list(copy_tree.rglob("__pycache__")), list((self.droot / "checkouts").rglob("__pycache__"))), ([], []))
        self._assert_no_sentinel(sentinel, hcfg / "state", p_sp.stdout, p_sp.stderr, p_go.stdout, p_go.stderr)
        deploy = json.loads((hcfg / "deploy.json").read_text(encoding="utf-8")); deploy.pop("vendor_env_file")
        (hcfg / "deploy.json").write_text(json.dumps(deploy), encoding="utf-8")
        p_sh, d_sh = self._run_bin(copy_tree / "bin" / "workro", ["go", "--resume", d_go["run"]], outside, min_env, timeout=30)
        self.assertEqual((p_sh.returncode, d_sh["phase"], d_sh["status"], d_sh["reason"]), (20, "ship", "waiting", "awaiting_signature"), p_sh.stderr)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_gowave_three_waves_risk_checkout_and_no_deps(self):
        # Acceptance I (plus existing risk, pinned verify, cleared dep, checkout): beta and gamma both edit src/pkg/alpha.py;
        # kill between waves and resume in a new invocation -> 3 waves, 3 merges, 1 deployment.
        before_wt = (self._git(self.target, "rev-parse", "HEAD"),
                     self._git(self.target, "symbolic-ref", "HEAD"),
                     self._git(self.target, "status", "--porcelain"))
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), risk="small", verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/alpha.py", "src/pkg/beta.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 risk="small", verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"], owned_interfaces=["pkg.beta"]),
            dict(_task("gamma", ["src/pkg/alpha.py", "src/pkg/gamma.py"], depends_on=[{"id": "beta", "evidence": {"kind": "interface", "ref": "pkg.beta"}}]),
                 risk="small", verify=["python3 scripts/leak_scan.py"], imports=["pkg.beta"]),
        ]})
        rc, doc, _, err = self._go("Ship alpha, beta, gamma.", "--repo", REPO, "--risk", "normal")
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "drive", "waiting", "awaiting_ship", ["beta", "gamma"]), err)
        run_id = doc["run"]
        run_dir = self.state / "entry" / run_id
        jpath = run_dir / "journal.json"
        deploy_cmds = []
        kill_between_waves = """import os, sys
from workro import cli, entry, ship
cli._scan_soon = lambda env: None
orig_parse = ship.parse_args
def b_ship(argv):
    a = orig_parse(argv); a.timeout, a.poll_interval = min(a.timeout, 5.0), min(a.poll_interval, 0.05); return a
ship.parse_args = b_ship
orig_write = entry._write_json
def stop_on_wave2(path, data):
    orig_write(path, data)
    if path.name == "journal.json" and data.get("wave") == 2 and data.get("phase") == "drive":
        os._exit(77)
entry._write_json = stop_on_wave2
sys.exit(cli.main())
"""
        for wave_idx, expected_deferred in ((1, ["gamma"]), (2, []), (3, [])):
            rc, doc, _, err = self._run_next(doc)
            self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "awaiting_signature"), err)
            journal = json.loads(jpath.read_text())
            self._sign(journal["children"][-1]["head"])
            if wave_idx == 1:
                stopped = subprocess.run([sys.executable, "-B", "-c", kill_between_waves, *shlex.split(doc["next_command"])[1:]],
                                         timeout=60, capture_output=True, text=True)
                self.assertEqual(stopped.returncode, 77, stopped.stderr)
                j_between = json.loads(jpath.read_text())
                self.assertEqual((j_between["wave"], j_between["phase"], j_between["state_dir"]),
                                 (2, "drive", str(run_dir / "engine-w2")))
                self.assertEqual(Path(j_between["state_dir"]).stat().st_mode & 0o777, 0o700)
                rc, doc, _, err = self._go("--resume", run_id)
            else:
                rc, doc, _, err = self._run_next(doc)
            if wave_idx < 3:
                self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                                 (20, "drive", "waiting", "awaiting_ship", expected_deferred), err)
                self.assertEqual(self._gh_state()["merges"], wave_idx)
            else:
                self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                                 (20, "ship", "waiting", "deploy_by_hand", []), err)
                deploy_cmds.append(doc["next_command"])
        gh_st = self._gh_state()
        journal = json.loads(jpath.read_text())
        self.assertEqual((len(gh_st["prs"]), gh_st["merges"], len(deploy_cmds)), (3, 3, 1))
        by_task = {c["task"]: c for c in journal["children"]}
        self.assertEqual([by_task[n]["engine_state_dir"] for n in ("alpha", "beta", "gamma")],
                         [str(run_dir / "engine"), str(run_dir / "engine-w2"), str(run_dir / "engine-w3")])
        for name in ("engine", "engine-w2", "engine-w3"):
            self.assertEqual((run_dir / name).stat().st_mode & 0o777, 0o700)
        m_alpha = journal["merges"][str(by_task["alpha"]["pr"])]
        m_beta = journal["merges"][str(by_task["beta"]["pr"])]
        m_gamma = journal["merges"][str(by_task["gamma"]["pr"])]
        self.assertTrue(self._is_ancestor(m_alpha, by_task["beta"]["base_sha"]))
        self.assertTrue(self._is_ancestor(m_beta, by_task["gamma"]["base_sha"]))
        self._install_fake_deploy()
        subprocess.run(shlex.split(deploy_cmds[0]), check=True, timeout=5)
        self.assertEqual((self.home / "deployed").read_text().splitlines(), [m_gamma])
        for name in ("beta", "gamma"):
            spec_doc = json.loads(Path(by_task[name]["spec"]).read_text())
            self.assertEqual(spec_doc["risk"], "normal")
            self.assertEqual(spec_doc["verify"][:len(entry.PINNED_VERIFY)], list(entry.PINNED_VERIFY))
            self.assertEqual(spec_doc.get("depends_on"), [])
        self.assertEqual((self._git(self.target, "rev-parse", "HEAD"),
                          self._git(self.target, "symbolic-ref", "HEAD"),
                          self._git(self.target, "status", "--porcelain")), before_wt)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_gowave_fanout_fanin(self):
        # Acceptance B: beta and gamma both wait for alpha -> one wave; delta waits for both -> starts only after both merge.
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/beta.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"], owned_interfaces=["pkg.beta"]),
            dict(_task("gamma", ["src/pkg/gamma.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"], owned_interfaces=["pkg.gamma"]),
            dict(_task("delta", ["src/pkg/delta.py"], depends_on=[
                {"id": "beta", "evidence": {"kind": "interface", "ref": "pkg.beta"}},
                {"id": "gamma", "evidence": {"kind": "interface", "ref": "pkg.gamma"}},
            ]), verify=["python3 scripts/leak_scan.py"], imports=["pkg.beta", "pkg.gamma"]),
        ]})
        rc, doc, _, err = self._go("Fan out and fan in.", "--repo", REPO)
        self.assertEqual((rc, doc["reason"], doc["deferred"]), (20, "awaiting_ship", ["beta", "gamma", "delta"]), err)
        run_id = doc["run"]; jpath = self.state / "entry" / run_id / "journal.json"
        self._sign(json.loads(jpath.read_text())["children"][0]["head"])
        rc, doc, _, err = self._run_next(doc)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "drive", "waiting", "awaiting_ship", ["delta"]), err)
        j2 = json.loads(jpath.read_text())
        self.assertEqual([c["child_run"] for c in j2["children"]], [f"{run_id}-1", f"{run_id}-w2-1", f"{run_id}-w2-2"])
        # Sign only beta -> beta merges, gamma waits for signature, delta still deferred and not started.
        self._sign(j2["children"][1]["head"])
        rc, doc, _, err = self._run_next(doc)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "ship", "waiting", "awaiting_signature", ["delta"]), err)
        self.assertEqual(self._gh_state()["merges"], 2)
        # Sign gamma -> both beta & gamma merged -> wave 3 drives delta.
        self._sign(j2["children"][2]["head"])
        rc, doc, _, err = self._run_next(doc)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "drive", "waiting", "awaiting_ship", []), err)
        j3 = json.loads(jpath.read_text())
        self.assertEqual(j3["children"][-1]["child_run"], f"{run_id}-w3-1")
        self._sign(j3["children"][-1]["head"])
        rc, doc, _, err = self._run_next(doc)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "ship", "waiting", "deploy_by_hand", []), err)
        self.assertEqual(self._gh_state()["merges"], 4)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_gowave_crash_recovery_base_and_old_journals(self):
        # Acceptances D, E, F, I.
        class _Kill(BaseException):
            pass

        orig_write = entry._write_json
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/beta.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"]),
        ]})
        rc, doc, _, err = self._go("Crash recovery run.", "--repo", REPO)
        self.assertEqual((rc, doc["reason"], doc["deferred"]), (20, "awaiting_ship", ["beta"]), err)
        run_id = doc["run"]; run_dir = self.state / "entry" / run_id; jpath = run_dir / "journal.json"
        # I (awaiting_ship): strip wave/wave_specs from journal before resuming into ship.
        old_j = json.loads(jpath.read_text()); old_j.pop("wave", None); old_j.pop("wave_specs", None)
        jpath.write_text(json.dumps(old_j), encoding="utf-8")
        rc, sig1, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, sig1["phase"], sig1["status"], sig1["reason"], sig1["deferred"]),
                         (20, "ship", "waiting", "awaiting_signature", ["beta"]), err)
        self._sign(old_j["children"][0]["head"])

        # D1: kill after last merge of wave 1 and before journal write.
        def kill_wave2_write(path, data):
            if path.name == "journal.json" and data.get("wave") == 2 and data.get("phase") == "drive":
                raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_wave2_write), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        self.assertEqual((self._gh_state()["merges"], json.loads(jpath.read_text())["wave"]), (1, 1))
        m_alpha = self._git(self.remote, "rev-parse", "refs/heads/main")

        # F: fetched main does not contain merge commit of wave 1 -> refused, no worker started, next resume with current main goes on.
        starts_before_f = len(self._orca_starts())
        self._git(self.root, "--git-dir", str(self.remote), "update-ref", "refs/heads/main", self.base)
        rc, ref_base, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc, ref_base["phase"], ref_base["status"], ref_base["reason"], ref_base["deferred"]),
                         (1, "ship", "refused", "base_missing_merge", ["beta"]))
        self.assertIn(f"--resume {run_id}", ref_base["next_command"])
        self.assertEqual(len(self._orca_starts()), starts_before_f)
        self._git(self.root, "--git-dir", str(self.remote), "update-ref", "refs/heads/main", m_alpha)

        # I (deploy_by_hand) + D2: rewrite journal as old deploy_by_hand with beta deferred, resume into wave 2, kill before drive.
        old_dep = json.loads(jpath.read_text()); old_dep.pop("wave", None); old_dep.pop("wave_specs", None)
        old_dep.update(phase="ship", status="waiting", reason="deploy_by_hand", next_command=f"deploy {m_alpha}",
                       merges={str(old_dep["children"][0]["pr"]): m_alpha})
        jpath.write_text(json.dumps(old_dep), encoding="utf-8")
        with mock.patch.object(cli._GoDeps, "drive", side_effect=_Kill), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        j_pinned = json.loads(jpath.read_text())
        self.assertEqual((j_pinned["phase"], j_pinned["wave"], j_pinned["base_sha"], j_pinned["deferred"]),
                         ("drive", 2, m_alpha, []))

        # E: main advances after kill -> resumed wave 2 must use recorded base m_alpha, not moved_head.
        adv = self.root / "adv_e"; self._git(self.root, "clone", "-q", "-b", "main", str(self.remote), str(adv))
        (adv / "AGENTS.md").write_text("# Moved main\n", encoding="utf-8")
        self._git(adv, "add", "AGENTS.md"); self._git(adv, "commit", "-q", "-m", "move-main"); self._git(adv, "push", "-q", "origin", "main")
        moved_head = self._git(adv, "rev-parse", "HEAD"); self.assertNotEqual(moved_head, m_alpha)

        # D3: kill during wave-2 drive (kill workro-run subprocess mid-flight before PR opens).
        orig_sub = cli.subprocess.run
        killed_mid = [False]
        def kill_mid_drive(cmd, *a, **kw):
            if not killed_mid[0] and isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                killed_mid[0] = True
                with subprocess.Popen(cmd, cwd=kw.get("cwd"), env=kw.get("env"),
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                    ledger_p = Path(j_pinned["state_dir"]) / "ledger.jsonl"
                    for _ in range(200):
                        if ledger_p.exists() and f"{run_id}-w2-1-impl" in ledger_p.read_text(encoding="utf-8"):
                            break
                        if proc.poll() is not None:
                            break
                        time.sleep(0.05)
                    proc.kill(); proc.wait(timeout=10)
                raise _Kill()
            return orig_sub(cmd, *a, **kw)
        with mock.patch.object(cli.subprocess, "run", side_effect=kill_mid_drive), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        self.assertTrue(killed_mid[0])
        self.assertEqual(json.loads(jpath.read_text())["phase"], "drive")

        # D4: kill after drive completes and before its journal write.
        def kill_after_drive(path, data):
            if path.name == "journal.json" and data.get("wave") == 2 and data.get("phase") == "ship":
                raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_after_drive), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        starts_after_w2_drive = len(self._orca_starts())
        rc, d_w2, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, d_w2["phase"], d_w2["status"], d_w2["reason"], len(self._orca_starts())),
                         (20, "drive", "waiting", "awaiting_ship", starts_after_w2_drive), err)
        j_w2 = json.loads(jpath.read_text())
        self.assertEqual(j_w2["children"][1]["base_sha"], m_alpha)  # Acceptance E verified!

        # D5: kill before signature journal write, resume, sign, kill after merge before deploy journal write, resume.
        def kill_sig(path, data):
            if path.name == "journal.json" and data.get("reason") == "awaiting_signature":
                raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_sig), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        rc, d_sig, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, d_sig["reason"]), (20, "awaiting_signature"), err)
        self._sign(j_w2["children"][1]["head"])
        def kill_deploy(path, data):
            if path.name == "journal.json" and data.get("reason") == "deploy_by_hand":
                raise _Kill()
            orig_write(path, data)
        with mock.patch.object(entry, "_write_json", side_effect=kill_deploy), self.assertRaises(_Kill):
            self._go("--resume", run_id)
        rc, d_end, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, d_end["phase"], d_end["status"], d_end["reason"], d_end["deferred"]),
                         (20, "ship", "waiting", "deploy_by_hand", []), err)
        gh_st = self._gh_state()
        self.assertEqual((len(gh_st["prs"]), gh_st["merges"]), (2, 2))
        self.assertEqual([c["child_run"] for c in json.loads(jpath.read_text())["children"]], [f"{run_id}-1", f"{run_id}-w2-1"])

    def _pin_from_cmd(self, cmd):
        return cmd[cmd.index("--engine-pin") + 1] if "--engine-pin" in cmd else None

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_engine_pin_pointer_move_waves_ship_and_same_wave_overlap(self):
        # Acceptances A, D, H, J.
        # J: two tasks of the same wave owning one file are refused; no worker for that pair starts.
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"]),
            dict(_task("beta", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"]),
        ]})
        rc_j, d_j, _, _ = self._go("Overlap in wave 1.", "--repo", REPO)
        self.assertEqual((rc_j, d_j["phase"], d_j["status"]), (1, "split", "refused"))
        self.assertEqual(len(self._drive_cmds), 0)
        self.assertEqual(len(self._orca_starts()), 2)  # the split worker, asked once more after the refusal; zero drive workers

        # A + D + H: move pointer after split and before drive (A); ship does not prepare checkout (H);
        # wave 2 records and uses new commit while wave 1 keeps old commit (D).
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/beta.py"], depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"]),
        ]})
        orig_write = entry._write_json
        moved_after_split = [False]

        def move_after_split(path, data):
            orig_write(path, data)
            if not moved_after_split[0] and path.name == "journal.json" and data.get("phase") == "drive" and data.get("wave") == 1:
                moved_after_split[0] = True
                self._write_pointer(self.engine_sha_2)

        with mock.patch.object(entry, "_write_json", side_effect=move_after_split):
            rc, doc, _, err = self._go("Pin across waves.", "--repo", REPO)
        self.assertTrue(moved_after_split[0])
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (20, "drive", "waiting", "awaiting_ship", ["beta"]), err)
        run_id = doc["run"]
        run_dir = self.state / "entry" / run_id
        jpath = run_dir / "journal.json"
        j1 = json.loads(jpath.read_text())
        self.assertEqual((j1["engine_commit"], j1["engine_prepared"]), (self.engine_sha, True))
        cmd1, cwd1 = self._drive_cmds[-1]
        self.assertEqual((self._pin_from_cmd(cmd1), cwd1), (self.engine_sha, str(self.droot / "checkouts" / self.engine_sha)))
        w1_eng = json.loads((run_dir / "engine" / "runs" / f"{run_id}-1" / "engine.json").read_text())
        self.assertEqual(w1_eng["commit"], self.engine_sha)

        # H: ship phase must not prepare an engine checkout.
        with mock.patch.object(engine_checkout, "prepare_engine_checkout", wraps=engine_checkout.prepare_engine_checkout) as spy:
            rc_sig, d_sig, _, err_sig = self._go("--resume", run_id)
            self.assertEqual((rc_sig, d_sig["phase"], d_sig["reason"]), (20, "ship", "awaiting_signature"), err_sig)
            self.assertEqual(spy.call_count, 0)

        # D: sign wave 1 -> merges alpha -> wave 2 records and uses engine_sha_2; wave 1 keeps engine_sha.
        self._sign(j1["children"][0]["head"])
        rc2, d2, _, err2 = self._go("--resume", run_id)
        self.assertEqual((rc2, d2["phase"], d2["status"], d2["reason"], d2["deferred"]),
                         (20, "drive", "waiting", "awaiting_ship", []), err2)
        j2 = json.loads(jpath.read_text())
        self.assertEqual((j2["wave"], j2["engine_commit"], j2["engine_prepared"]), (2, self.engine_sha_2, True))
        cmd2, cwd2 = self._drive_cmds[-1]
        self.assertEqual((self._pin_from_cmd(cmd2), cwd2), (self.engine_sha_2, str(self.droot / "checkouts" / self.engine_sha_2)))
        w2_eng = json.loads((run_dir / "engine-w2" / "runs" / f"{run_id}-w2-1" / "engine.json").read_text())
        self.assertEqual((w1_eng["commit"], w2_eng["commit"]), (self.engine_sha, self.engine_sha_2))

        # H: ship wave 2 with no deployment does not prepare checkout and finishes at deploy_by_hand.
        self._sign(j2["children"][1]["head"])
        with mock.patch.object(engine_checkout, "prepare_engine_checkout", wraps=engine_checkout.prepare_engine_checkout) as spy:
            rc_end, d_end, _, err_end = self._go("--resume", run_id)
            self.assertEqual((rc_end, d_end["phase"], d_end["status"], d_end["reason"]),
                             (20, "ship", "waiting", "deploy_by_hand"), err_end)
            self.assertEqual(spy.call_count, 0)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_engine_pin_kill_resume_refusals_and_old_journals(self):
        # Acceptances B, C, E, F.
        class _Kill(BaseException):
            pass

        orig_sub = cli.subprocess.run

        def kill_mid_drive_once(target_run, *, before_kill=None):
            killed = [False]

            def wrapped(cmd, *a, **kw):
                if not killed[0] and isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                    self._drive_cmds.append((list(cmd), kw.get("cwd")))
                    killed[0] = True
                    if before_kill is not None:
                        before_kill()
                    with subprocess.Popen([*cmd, "--poll-interval", "0.05", "--timeout", "60"],
                                          cwd=kw.get("cwd"), env=kw.get("env"),
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                        sd = Path(cmd[cmd.index("--state-dir") + 1])
                        ledger_p = sd / "ledger.jsonl"
                        for _ in range(200):
                            if ledger_p.exists() and f"{target_run()}-1-impl" in ledger_p.read_text(encoding="utf-8"):
                                break
                            if proc.poll() is not None:
                                break
                            time.sleep(0.05)
                        proc.kill()
                        proc.wait(timeout=10)
                    raise _Kill()
                return orig_sub(cmd, *a, **kw)

            return killed, wrapped

        # B: kill during drive, pointer moves after kill, resume uses sha1, continues same child, 1 PR.
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        known_runs = set()
        next_run = lambda: next(p.name for p in (self.state / "entry").iterdir() if p.name not in known_runs)
        killed_b, kill_b = kill_mid_drive_once(next_run)
        with mock.patch.object(cli.subprocess, "run", side_effect=kill_b), self.assertRaises(_Kill):
            self._go("Kill during drive (B).", "--repo", REPO)
        self.assertTrue(killed_b[0])
        run_b = next_run()
        known_runs.add(run_b)
        self._write_pointer(self.engine_sha_2)
        rc_b, d_b, _, err_b = self._go("--resume", run_b)
        self.assertEqual((rc_b, d_b["phase"], d_b["status"], d_b["reason"]), (20, "drive", "waiting", "awaiting_ship"), err_b)
        self.assertEqual((len(self._gh_state()["prs"]), self._pin_from_cmd(self._drive_cmds[-1][0])), (1, self.engine_sha))

        # C: pointer moves twice — once before kill (sha2) and once after kill (sha3); resume uses sha1, same child, 1 new PR.
        self._write_pointer(self.engine_sha)
        self._set_orca({"tasks": [dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"])]})
        killed, kill_fn = kill_mid_drive_once(next_run, before_kill=lambda: self._write_pointer(self.engine_sha_2))
        with mock.patch.object(cli.subprocess, "run", side_effect=kill_fn), self.assertRaises(_Kill):
            self._go("Kill during drive (C).", "--repo", REPO)
        self.assertTrue(killed[0])
        run_id = next_run()
        known_runs.add(run_id)
        jpath = self.state / "entry" / run_id / "journal.json"
        self.assertEqual((json.loads(jpath.read_text())["engine_commit"], json.loads(jpath.read_text())["engine_prepared"]),
                         (self.engine_sha, True))
        self._write_pointer(self.engine_sha_3)

        # E: before resuming, verify missing, dirty, attached, and wrong-commit checkouts all refuse without starting workers.
        co = self.droot / "checkouts" / self.engine_sha
        backup = self.root / "co-backup"
        shutil.move(str(co), str(backup))
        starts_before_e = len(self._orca_starts())
        rc_m, d_m, _, err_m = self._go("--resume", run_id)
        self.assertEqual((rc_m, d_m["phase"], d_m["status"], d_m["reason"]),
                         (1, "drive", "refused", "engine_pinned_checkout_missing"))
        self.assertIn(self.engine_sha, err_m)
        self.assertFalse(co.exists())
        self.assertEqual(len(self._orca_starts()), starts_before_e)

        shutil.move(str(backup), str(co))
        stray = co / "dirty.tmp"
        stray.write_text("dirty\n", encoding="utf-8")
        rc_d, d_d, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc_d, d_d["phase"], d_d["reason"]), (1, "drive", "engine_checkout_dirty"))
        self.assertTrue(stray.is_file())
        self.assertEqual(len(self._orca_starts()), starts_before_e)
        stray.unlink()

        self._git(co, "checkout", "-q", "-b", "branch-drift")
        rc_a, d_a, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc_a, d_a["phase"], d_a["reason"]), (1, "drive", "engine_checkout_not_detached"))
        self.assertEqual(self._git(co, "symbolic-ref", "--short", "HEAD"), "branch-drift")
        self.assertEqual(len(self._orca_starts()), starts_before_e)

        self._git(co, "checkout", "-q", "--detach", self.engine_sha_2)
        rc_h, d_h, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc_h, d_h["phase"], d_h["reason"]), (1, "drive", "engine_checkout_head_moved"))
        self.assertEqual(self._git(co, "rev-parse", "HEAD"), self.engine_sha_2)
        self.assertEqual(len(self._orca_starts()), starts_before_e)

        # Restore checkout at sha1 and resume -> continues the same child on sha1, 1 PR for this run (completes C, E).
        self._git(co, "checkout", "-q", "--detach", self.engine_sha)
        self._git(co, "branch", "-D", "branch-drift")
        rc_res, d_res, _, err_res = self._go("--resume", run_id)
        self.assertEqual((rc_res, d_res["phase"], d_res["status"], d_res["reason"]),
                         (20, "drive", "waiting", "awaiting_ship"), err_res)
        self.assertEqual((len(self._gh_state()["prs"]), len(json.loads(jpath.read_text())["children"])), (2, 1))
        self.assertEqual(self._pin_from_cmd(self._drive_cmds[-1][0]), self.engine_sha)

        # F1: old-form journal sitting in drive with runs/<batch-id>/engine.json and moved pointer.
        self._write_pointer(self.engine_sha)
        self._set_orca({"tasks": [dict(_task("gamma", ["src/pkg/gamma.py"]), verify=["python3 scripts/leak_scan.py"])]})
        with mock.patch.object(cli._GoDeps, "drive", side_effect=_Kill), self.assertRaises(_Kill):
            self._go("Old journal with engine.json.", "--repo", REPO)
        run_f1 = next_run()
        known_runs.add(run_f1)
        j_f1_path = self.state / "entry" / run_f1 / "journal.json"
        j_f1 = json.loads(j_f1_path.read_text())
        j_f1.pop("engine_commit", None)
        j_f1.pop("engine_prepared", None)
        j_f1_path.write_text(json.dumps(j_f1), encoding="utf-8")
        batch_eng = Path(j_f1["state_dir"]) / "runs" / run_f1 / "engine.json"
        batch_eng.parent.mkdir(parents=True, exist_ok=True)
        batch_eng.write_text(json.dumps({"commit": self.engine_sha, "root": str(co), "source": "last_deployed"}), encoding="utf-8")
        self._write_pointer(self.engine_sha_2)
        shutil.move(str(co), str(backup))
        rc_fm, d_fm, _, err_fm = self._go("--resume", run_f1)
        self.assertEqual((rc_fm, d_fm["phase"], d_fm["reason"]), (1, "drive", "engine_pinned_checkout_missing"))
        self.assertIn(self.engine_sha, err_fm)
        self.assertFalse(co.exists())
        shutil.move(str(backup), str(co))
        rc_f1, d_f1, _, err_f1 = self._go("--resume", run_f1)
        self.assertEqual((rc_f1, d_f1["phase"], d_f1["status"], d_f1["reason"]),
                         (20, "drive", "waiting", "awaiting_ship"), err_f1)
        self.assertEqual(self._pin_from_cmd(self._drive_cmds[-1][0]), self.engine_sha)
        j_f1_after = json.loads(j_f1_path.read_text())
        self.assertEqual((j_f1_after["engine_commit"], j_f1_after["engine_prepared"]), (self.engine_sha, True))

        # F2: old-form journal sitting in drive WITHOUT engine.json takes pointer (sha2), creates checkout, and records it.
        self._write_pointer(self.engine_sha)
        self._set_orca({"tasks": [dict(_task("delta", ["src/pkg/delta.py"]), verify=["python3 scripts/leak_scan.py"])]})
        with mock.patch.object(cli._GoDeps, "drive", side_effect=_Kill), self.assertRaises(_Kill):
            self._go("Old journal without engine.json.", "--repo", REPO)
        run_f2 = next_run()
        known_runs.add(run_f2)
        j_f2_path = self.state / "entry" / run_f2 / "journal.json"
        j_f2 = json.loads(j_f2_path.read_text())
        j_f2.pop("engine_commit", None)
        j_f2.pop("engine_prepared", None)
        j_f2_path.write_text(json.dumps(j_f2), encoding="utf-8")
        self._write_pointer(self.engine_sha_2)
        co2 = self.droot / "checkouts" / self.engine_sha_2
        self.assertFalse(co2.exists())
        rc_f2, d_f2, _, err_f2 = self._go("--resume", run_f2)
        self.assertEqual((rc_f2, d_f2["phase"], d_f2["status"], d_f2["reason"]),
                         (20, "drive", "waiting", "awaiting_ship"), err_f2)
        self.assertTrue(co2.is_dir())
        self.assertEqual((self._pin_from_cmd(self._drive_cmds[-1][0]), self._drive_cmds[-1][1]),
                         (self.engine_sha_2, str(co2)))
        j_f2_after = json.loads(j_f2_path.read_text())
        self.assertEqual((j_f2_after["engine_commit"], j_f2_after["engine_prepared"]), (self.engine_sha_2, True))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_old_drive_before_wave_two_uses_a_fresh_ledger(self):
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(_task("beta", ["src/pkg/alpha.py", "src/pkg/beta.py"], depends_on=[
                {"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}]),
                 verify=["python3 scripts/leak_scan.py"], imports=["pkg.alpha"]),
        ]})
        rc, doc, _, err = self._go("Change alpha twice.", "--repo", REPO)
        self.assertEqual((rc, doc["reason"], doc["deferred"]), (20, "awaiting_ship", ["beta"]), err)
        run_dir = self.state / "entry" / doc["run"]
        path = run_dir / "journal.json"
        self._sign()
        with mock.patch.object(cli._GoDeps, "drive", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self._go("--resume", doc["run"])
        old = json.loads(path.read_text())
        self.assertEqual((old["phase"], old["wave"], len(old["merges"])), ("drive", 2, 1))
        # The old entry point advanced the wave but kept the shared engine directory.
        second = run_dir / "engine-w2"
        second.rmdir()
        old["state_dir"] = str(run_dir / "engine")
        old["children"][0].pop("engine_state_dir")
        old.pop("engine_commit")
        old.pop("engine_prepared")
        path.write_text(json.dumps(old))
        # The wave pin still lives under the old state_dir when the journal is read.
        batch = Path(old["state_dir"]) / "runs" / (doc["run"] + "-w2")
        batch.mkdir()
        (batch / "engine.json").write_text(json.dumps({"commit": self.engine_sha}))
        self._write_pointer(self.engine_sha_2)
        rc, doc, _, err = self._go("--resume", doc["run"])
        self.assertEqual((rc, doc["reason"]), (20, "awaiting_ship"), err)
        resumed = json.loads(path.read_text())
        self.assertEqual((resumed["state_dir"], second.stat().st_mode & 0o777), (str(second), 0o700))
        self.assertEqual([c["engine_state_dir"] for c in resumed["children"]], [old["state_dir"], str(second)])
        self.assertEqual((resumed["engine_commit"], resumed["engine_prepared"]), (self.engine_sha, True))
        self.assertEqual(self._pin_from_cmd(self._drive_cmds[-1][0]), self.engine_sha)
        self.assertEqual(len(self._gh_state()["prs"]), 2)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_old_drive_with_only_child_record_takes_pointer_after_pr(self):
        write = entry._write_json

        def stop_before_ship(path, data):
            if path.name == "journal.json" and data["phase"] == "ship":
                raise KeyboardInterrupt
            write(path, data)

        with mock.patch.object(entry, "_write_json", side_effect=stop_before_ship), self.assertRaises(KeyboardInterrupt):
            self._go("Open one PR.", "--repo", REPO)
        path, = (self.state / "entry").glob("*/journal.json")
        old = json.loads(path.read_text())
        old.pop("engine_commit")
        old.pop("engine_prepared")
        path.write_text(json.dumps(old))
        runs = Path(old["state_dir"]) / "runs"
        child_record = runs / (old["run"] + "-1") / "engine.json"
        self.assertEqual(json.loads(child_record.read_text())["commit"], self.engine_sha)
        self.assertFalse((runs / old["run"] / "engine.json").exists())
        checkouts = self.droot / "checkouts"
        (checkouts / self.engine_sha).rename(self.root / "saved-checkout")
        self._write_pointer(self.engine_sha_2)
        starts = self._orca_starts()
        rc, doc, _, err = self._go("--resume", old["run"])
        self.assertEqual((rc, doc["reason"]), (20, "awaiting_ship"), err)
        resumed = json.loads(path.read_text())
        self.assertEqual((resumed["engine_commit"], resumed["engine_prepared"]), (self.engine_sha_2, True))
        self.assertEqual(self._git(checkouts / self.engine_sha_2, "rev-parse", "HEAD"), self.engine_sha_2)
        self.assertFalse((checkouts / self.engine_sha).exists())
        self.assertEqual(self._orca_starts(), starts)
        self.assertEqual((len(self._drive_cmds), len(self._gh_state()["prs"])), (1, 1))

    def test_engine_pin_two_concurrent_go_runs(self):
        # Acceptance G: two go runs on two engine commits work at the same time from their own checkouts and --engine-pin.
        class _Stop(BaseException):
            pass

        self._write_pointer(self.engine_sha)
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        with mock.patch.object(cli._GoDeps, "drive", side_effect=_Stop), self.assertRaises(_Stop):
            self._go("Run 1 on sha1.", "--repo", REPO)
        run1, = (p.name for p in (self.state / "entry").iterdir())

        self._write_pointer(self.engine_sha_2)
        self._set_orca({"tasks": [dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"])]})
        with mock.patch.object(cli._GoDeps, "drive", side_effect=_Stop), self.assertRaises(_Stop):
            self._go("Run 2 on sha2.", "--repo", REPO)
        run2, = (p.name for p in (self.state / "entry").iterdir() if p.name != run1)

        log_path = self.root / "concurrent-drives.jsonl"
        runner_script = f"""import fcntl, json, sys
from pathlib import Path
from workro import cli, entry_ship
cli._scan_soon = lambda env: None
entry_ship.SIGNATURE_WAIT_SECONDS = 0
orig = cli.subprocess.run
log = Path({str(log_path)!r})
def rec(cmd, *a, **kw):
    if isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
        with log.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps({{"cmd": cmd, "cwd": kw.get("cwd")}}) + "\\n")
        cmd = [*cmd, "--poll-interval", "0.05", "--timeout", "60"]
        kw["timeout"] = 90
    return orig(cmd, *a, **kw)
cli.subprocess.run = rec
sys.exit(cli.main())
"""
        p1 = subprocess.Popen([sys.executable, "-B", "-c", runner_script, "go", "--resume", run1],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen([sys.executable, "-B", "-c", runner_script, "go", "--resume", run2],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=120)
        out2, err2 = p2.communicate(timeout=120)
        d1 = json.loads(out1.splitlines()[-1])
        d2 = json.loads(out2.splitlines()[-1])
        self.assertEqual((p1.returncode, d1["phase"], d1["status"], d1["reason"]), (20, "ship", "waiting", "awaiting_signature"), err1)
        self.assertEqual((p2.returncode, d2["phase"], d2["status"], d2["reason"]), (20, "ship", "waiting", "awaiting_signature"), err2)
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        by_run = {r["cmd"][r["cmd"].index("--run-id") + 1]: r for r in rows}
        self.assertEqual((self._pin_from_cmd(by_run[run1]["cmd"]), by_run[run1]["cwd"]),
                         (self.engine_sha, str(self.droot / "checkouts" / self.engine_sha)))
        self.assertEqual((self._pin_from_cmd(by_run[run2]["cmd"]), by_run[run2]["cwd"]),
                         (self.engine_sha_2, str(self.droot / "checkouts" / self.engine_sha_2)))
        e1 = json.loads((self.state / "entry" / run1 / "engine" / "runs" / f"{run1}-1" / "engine.json").read_text())
        e2 = json.loads((self.state / "entry" / run2 / "engine" / "runs" / f"{run2}-1" / "engine.json").read_text())
        self.assertEqual((e1["commit"], e2["commit"]), (self.engine_sha, self.engine_sha_2))

    def _go_with_polled_signatures(self, *, second_wave):
        beta = _task("beta", ["src/pkg/beta.py"])
        if second_wave:
            beta.update(depends_on=[{"id": "alpha", "evidence": {"kind": "interface", "ref": "pkg.alpha"}}],
                        imports=["pkg.alpha"])
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"], owned_interfaces=["pkg.alpha"]),
            dict(beta, verify=["python3 scripts/leak_scan.py"]),
        ]})
        deploy_config = self.cfg / "deploy.json"
        config = json.loads(deploy_config.read_text())
        config["hosts"] = [dict(name="fixture", transport="local", deploy_root=str(self.droot))]
        deploy_config.write_text(json.dumps(config))
        deploy_script = self.droot / "scripts" / "deploy-host.sh"
        deploy_script.parent.mkdir()
        write_exec(deploy_script, f"#!{sys.executable}\nimport json, sys\n"
                   "commit = sys.argv[2]\n"
                   "print(json.dumps(dict(ok=True, reason='ok', commit=commit, pointer=commit, "
                   "drift=False, start_check_enforced=True, release_sha256='a' * 64)))\n")
        polled = []
        now = [0.0]

        def sign_on_poll(seconds):
            now[0] += seconds
            state = self._gh_state()
            requested = self._signature_counts(state)
            path, = (self.state / "entry").glob("*/journal.json")
            pending = [str(child["pr"]) for child in json.loads(path.read_text())["children"]
                       if str(child["pr"]) not in polled]
            self.assertTrue(all(count == 1 for count in requested.values()))
            pr = pending[0]
            polled.append(pr)
            self.assertEqual(len(state["prs"]), len(polled) if second_wave else 2)
            self.assertEqual(state["merges"], len(polled) - 1)
            self._sign(state["prs"][pr]["head"]["sha"])

        with (mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 10.0),
              mock.patch.object(entry_ship, "_monotonic", side_effect=lambda: now[0]),
              mock.patch.object(entry_ship, "_sleep", side_effect=sign_on_poll)):
            rc, doc, _, err = self._go("Update alpha and beta.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"], doc["deferred"]),
                         (0, "ship", "done", "ok", []), err)
        state = self._gh_state()
        self.assertEqual((state["merges"], len(polled), self._signature_counts(state)),
                         (2, 2, {pr: 1 for pr in polled}))
        self.assertTrue(all(pr["merged"] for pr in state["prs"].values()))
        journal = json.loads((self.state / "entry" / doc["run"] / "journal.json").read_text())
        waves = 2 if second_wave else 1
        self.assertEqual((journal["wave"], len(self._drive_cmds)), (waves, waves))
        self.assertEqual(set(journal["merges"]), set(polled))

    def test_go_ships_two_prs_in_one_call(self):
        self._go_with_polled_signatures(second_wave=False)

    def test_go_ships_deferred_wave_in_one_call(self):
        self._go_with_polled_signatures(second_wave=True)

    def test_go_resumes_ship_after_kill_at_drive_write(self):
        script = """import os, signal, sys
from pathlib import Path
from workro import cli
cli._scan_soon = lambda env: None
drive = cli._GoDeps.drive
def record_drive(self, *args):
    with Path('drive-calls').open('a') as stream:
        print('drive', file=stream)
    return drive(self, *args)
def kill_after_drive(self, stage, *, phase, **kwargs):
    if stage == 'after_write' and phase == 'drive':
        os.kill(os.getpid(), signal.SIGKILL)
cli._GoDeps.drive = record_drive
cli._GoDeps.checkpoint = kill_after_drive
sys.exit(cli.main())
"""
        env = dict(os.environ, PYTHONPATH=str(ROOT_TREE / "src"))
        proc = subprocess.run([sys.executable, "-B", "-c", script, "go", "Update alpha.", "--repo", REPO],
                              cwd=self.root, env=env, capture_output=True, text=True, timeout=90)
        self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
        path, = (self.state / "entry").glob("*/journal.json")
        journal = json.loads(path.read_text())
        self.assertEqual((journal["phase"], journal["status"], journal["reason"]), ("ship", "running", ""))
        pr, = self._gh_state()["prs"]
        self.assertEqual(self._signature_counts(self._gh_state()), {pr: 0})
        rc, doc, _, err = self._go("--resume", path.parent.name)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "awaiting_signature"), err)
        self.assertEqual(((self.root / "drive-calls").read_text().splitlines(), self._drive_cmds), (["drive"], []))
        self.assertEqual(self._signature_counts(self._gh_state()), {pr: 1})

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_ship_signature_poll_and_kill_resume_end_to_end(self):
        class _Kill(BaseException):
            pass

        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"]),
            dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"]),
        ]})
        rc, doc, _, err = self._go("Update alpha and beta.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
        run_id = doc["run"]
        cmd = self._drive_cmds[-1][0]
        self.assertIn("--timeout", cmd)
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "5400")
        self.assertNotIn("timeout", self._drive_kw[-1])
        journal = json.loads((self.state / "entry" / run_id / "journal.json").read_text())
        pr1, head1 = str(journal["children"][0]["pr"]), journal["children"][0]["head"]
        pr2, head2 = str(journal["children"][1]["pr"]), journal["children"][1]["head"]

        # Post both requests before polling, merge PR 1, then stop during PR 2's wait.
        now, sleeps = [0.0], []
        def poll_step(dt):
            sleeps.append(dt); now[0] += dt
            if len(sleeps) == 1:
                self.assertEqual(self._signature_counts(self._gh_state()), {pr1: 1, pr2: 1})
            if len(sleeps) == 2:
                self._sign(head1)
            elif len(sleeps) == 3:
                raise _Kill()
        with mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 12 * 60 * 60), \
                mock.patch.object(entry_ship, "SIGNATURE_POLL_SECONDS", 60.0), \
                mock.patch.object(entry_ship, "_monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(entry_ship, "_sleep", side_effect=poll_step), \
                self.assertRaises(_Kill):
            self._run_next(doc)
        gh_mid = self._gh_state()
        sig_comments = lambda pr: [c for c in gh_mid["comments"].get(pr, []) if "workro-signature-request" in c["body"]]
        self.assertEqual((sleeps, gh_mid["merges"], len(sig_comments(pr1)), len(sig_comments(pr2))),
                         ([60.0, 60.0, 60.0], 1, 1, 1))

        # Resume while PR 2 is still unsigned and sign it during the new wait.
        with mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 12 * 60 * 60), \
                mock.patch.object(entry_ship, "SIGNATURE_POLL_SECONDS", 60.0), \
                mock.patch.object(entry_ship, "_sleep", side_effect=lambda _: self._sign(head2)) as pause:
            rc_end, d_end, _, err_end = self._go("--resume", run_id)
        pause.assert_called_once_with(60.0)
        self.assertEqual((rc_end, d_end["phase"], d_end["status"], d_end["reason"]), (20, "ship", "waiting", "deploy_by_hand"), err_end)
        gh_after = self._gh_state()
        self.assertEqual((gh_after["merges"], self._signature_counts(gh_after)), (2, {pr1: 1, pr2: 1}))

    def test_drive_timeout_and_writer_budget_cutoff_reasons(self):
        class _Kill(BaseException):
            pass

        orig_sub = subprocess.run
        recorded = []
        def short_timeout_sub(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                recorded.append((list(cmd), dict(kw)))
                cmd = [*cmd, "--poll-interval", "0.05", "--timeout", "0.2"]
                kw["timeout"] = 60
            return orig_sub(cmd, *a, **kw)
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]}, hang_writer=True)
        with mock.patch.object(cli.subprocess, "run", side_effect=short_timeout_sub):
            rc, doc, _, err = self._go("Cut off by timeout.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"]), (1, "drive", "refused"), err)
        cmd, kw = recorded[-1]
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "5400")
        self.assertNotIn("timeout", kw)
        self.assertIn("5400", doc["reason"])
        self.assertIn("timed out", doc["reason"])
        self.assertNotIn("slot ended with the driver", doc["reason"])
        self.assertIn("slot ended with the driver", err)

        # Writer budget cut-off: round 1 rejected, round 2 rework writer hangs until persisted writer budget expires.
        self._set_orca({"tasks": [dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"])]},
                       reject_review=True, hang_rework_writer=True)
        (self.root / "orca-state.json").unlink(missing_ok=True)
        budget_wrapper = (
            "import pathlib, runpy, sys; "
            "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).resolve().parent.parent / 'src')); "
            "from workro import accept, accept_policy; "
            "orig = accept_policy.pause_review_clock; "
            "f = lambda p, s, att, _b: orig(p, s, att, 0.1); "
            "accept.pause_review_clock = accept_policy.pause_review_clock = f; "
            "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        def short_budget_sub(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                cmd = [cmd[0], "-B", "-c", budget_wrapper, *cmd[2:], "--poll-interval", "0.05", "--timeout", "60"]
                kw["timeout"] = 90
            return orig_sub(cmd, *a, **kw)
        with mock.patch.object(cli.subprocess, "run", side_effect=short_budget_sub):
            rc_wb, doc_wb, _, err_wb = self._go("Cut off by writer budget.", "--repo", REPO)
        self.assertEqual((rc_wb, doc_wb["phase"], doc_wb["status"]), (1, "drive", "refused"), err_wb)
        self.assertIn("writer budget", doc_wb["reason"].lower())
        self.assertNotIn("slot ended with the driver", doc_wb["reason"])
        self.assertIn("slot ended with the driver", err_wb)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    @mock.patch.dict(os.environ, WORKRO_CI_OBSERVE="ONCE")
    def test_go_in_progress_ci_does_not_sleep(self):
        self._set_orca({"tasks": [
            dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"]),
            dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"]),
        ]})
        (self.root / "gh-ci-mode.txt").write_text("in_progress\n", encoding="utf-8")
        ci_log = self.root / "ci-observe.jsonl"
        spy_wrapper = "\n".join([
            "import fcntl, json, pathlib, runpy, sys, time",
            "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).resolve().parent.parent / 'src'))",
            "from workro import plan_check",
            f"log = pathlib.Path({str(ci_log)!r})",
            "orig = plan_check.observe_pr_ci_run",
            "def spy(*a, **kw):",
            "    sleeps = []",
            "    def rec_sleep(dt):",
            "        sleeps.append(dt)",
            "        time.sleep(dt)",
            "    res = orig(*a, sleep_fn=rec_sleep, **kw)",
            "    with log.open('a', encoding='utf-8') as fh:",
            "        fcntl.flock(fh, fcntl.LOCK_EX)",
            "        fh.write(json.dumps({'timeout_s': kw.get('timeout_s'), 'sleeps': sleeps}) + '\\n')",
            "    return res",
            "plan_check.observe_pr_ci_run = spy",
            "sys.argv = sys.argv[1:]",
            "runpy.run_path(sys.argv[0], run_name='__main__')",
        ])
        orig_sub, recorded, cached_envs = subprocess.run, [], []
        orig_prep = cli._GoDeps._prepare_launch
        def spy_prep(deps_self, *a, **kw):
            res = orig_prep(deps_self, *a, **kw)
            cached_envs.append(res[1])
            return res
        def spy_sub(cmd, *a, **kw):
            if isinstance(cmd, list) and len(cmd) > 2 and str(cmd[2]).endswith("bin/workro-run"):
                recorded.append((list(cmd), dict(kw)))
                cmd = [cmd[0], "-B", "-c", spy_wrapper, *cmd[2:], "--poll-interval", "0.05", "--timeout", "60"]
                kw["timeout"] = 90
            return orig_sub(cmd, *a, **kw)
        with mock.patch.object(cli.subprocess, "run", side_effect=spy_sub), \
                mock.patch.object(cli._GoDeps, "_prepare_launch", spy_prep):
            rc, doc, _, err = self._go("Update alpha and beta.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
        run_id = doc["run"]
        journal = json.loads((self.state / "entry" / run_id / "journal.json").read_text(encoding="utf-8"))
        metadata = json.loads((Path(journal["state_dir"]) / "run-metadata.json").read_text(encoding="utf-8"))
        self.assertNotIn("ci_run_map", metadata)
        self.assertNotIn("runs", metadata)
        heads = [c["head"] for c in journal["children"]]
        self.assertEqual(sorted(self._gh_state().get("run_list_calls", [])), sorted(heads))
        obs_rows = [json.loads(ln) for ln in ci_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(obs_rows), len(heads))
        self.assertEqual([r["sleeps"] for r in obs_rows], [[] for _ in heads])
        self.assertEqual([r["timeout_s"] for r in obs_rows], [0 for _ in heads])
        cmd, kw = recorded[-1]
        expected_cmd = [
            sys.executable, "-B", str(self.droot / "checkouts" / self.engine_sha / "bin" / "workro-run"),
            "--repo", REPO, "--run-id", run_id, "--state-dir", journal["state_dir"],
            "--base-sha", journal["base_sha"], "--risk", journal["risk"],
            "--data-level", "local_only", "--config-dir", str(self.cfg),
            "--engine-pin", self.engine_sha, "--timeout", str(cli.DRIVE_TIMEOUT_SECONDS),
            "--no-auto-merge",
            *[x for spec_path in journal["specs"] for x in ("--task-spec", spec_path)],
        ]
        self.assertEqual(cmd, expected_cmd)
        self.assertEqual(kw["env"].get("WORKRO_CI_OBSERVE"), "once")
        self.assertEqual({env.get("WORKRO_CI_OBSERVE") for env in cached_envs}, {"ONCE"})
        self.assertIn("workro: ci_run_map not recorded for ", err)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_go_gh_read_failure_still_reaches_ship(self):
        (self.root / "gh-ci-mode.txt").write_text("fail\n", encoding="utf-8")
        rc, doc, _, err = self._go("Update alpha module.", "--repo", REPO)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "drive", "waiting", "awaiting_ship"), err)
        journal = json.loads((self.state / "entry" / doc["run"] / "journal.json").read_text(encoding="utf-8"))
        metadata = json.loads((Path(journal["state_dir"]) / "run-metadata.json").read_text(encoding="utf-8"))
        self.assertNotIn("ci_run_map", metadata)
        self.assertNotIn("runs", metadata)
        self.assertEqual(len(self._gh_state().get("run_list_calls", [])), 1)
        self.assertIn("ci_run_map not recorded", err)


class GoDeployCheckoutTests(GoEndToEndTests):
    def _snap(self):
        git = lambda *a: subprocess.check_output(["git", "-C", str(self.target), *a], env=self.git_env, text=True, timeout=15)
        return git("rev-parse", "HEAD"), git("symbolic-ref", "HEAD"), git("for-each-ref"), git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    def _arm(self, *, ok=True, pointer=False):
        path, doc = self.cfg / "deploy.json", json.loads((self.cfg / "deploy.json").read_text())
        doc["hosts"] = [dict(name="fixture", transport="local", deploy_root=str(self.droot))]; path.write_text(json.dumps(doc))
        script = self.droot / "scripts" / "deploy-host.sh"; script.parent.mkdir(exist_ok=True)
        dest = str(self.droot / "state" / "deploy-main" / "last-deployed")
        mark = f"import pathlib\np=pathlib.Path({dest!r}); p.write_text(commit+'\\n'); p.chmod(0o600)\n" if pointer else ""
        reason, code = ("ok", 0) if ok else ("deploy_refused", 1)
        write_exec(script, f"#!{sys.executable}\nimport json,sys\ncommit=sys.argv[2]\n{mark}"
                   f"print(json.dumps(dict(ok={ok}, reason={reason!r}, commit=commit, pointer=(commit if {ok} else None), drift=False, start_check_enforced=True, release_sha256={'a'*64!r})))\nraise SystemExit({code})\n")
    def _ship(self):
        self._host_deploy_calls = []
        now = [0.0]
        real_dh = deploy_hosts.deploy_hosts

        def fast_dh(repo, commit, hosts, runner, record, *, clock=time.monotonic, pause=time.sleep):
            def counting_runner(cmd, timeout, limit):
                if len(cmd) >= 2 and cmd[-2] == "deploy":
                    self._host_deploy_calls.append(commit)
                return runner(cmd, timeout, limit)

            def fast_pause(seconds):
                now[0] += seconds

            return real_dh(repo, commit, hosts, counting_runner, record, clock=lambda: now[0], pause=fast_pause)

        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        def sign(_seconds): self._sign(next(pr["head"]["sha"] for pr in self._gh_state()["prs"].values() if not pr["merged"]))
        with mock.patch.object(deploy_hosts, "deploy_hosts", fast_dh), \
                mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 10.0), \
                mock.patch.object(entry_ship, "_sleep", side_effect=sign):
            return self._go("Update alpha.", "--repo", REPO)
    def test_ok_deploy_imports_merged_commit_for_the_next_start(self):
        self._arm(pointer=True); before, real = {}, cli._GoDeps.deploy
        def wrapping(deps, repo, commit, record):
            before["snap"] = self._snap(); return real(deps, repo, commit, record)
        with mock.patch.object(cli._GoDeps, "deploy", wrapping): rc, doc, _, err = self._ship()
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (0, "ship", "done", "ok"), err)
        merged = self._git(self.remote, "rev-parse", "refs/heads/main")
        self.assertEqual(subprocess.run(["git", "-C", str(self.target), "cat-file", "-e", f"{merged}^{{commit}}"], env=self.git_env, timeout=15).returncode, 0)
        cfg = self.cfg / "deploy.json"; body = json.loads(cfg.read_text()); body["engine_repo"] = str(self.target); cfg.write_text(json.dumps(body))
        with mock.patch.object(intake_split, "split_goal", side_effect=RuntimeError("stop")): rc2, doc2, _, err2 = self._go("Next.", "--repo", REPO)
        journal = json.loads((self.state / "entry" / doc2["run"] / "journal.json").read_text())
        self.assertEqual((rc2, doc2["phase"], doc2["reason"], journal["engine_commit"], self._git(self.droot / "checkouts" / merged, "rev-parse", "HEAD"), self._snap()), (1, "split", "RuntimeError", merged, merged, before["snap"]), err2)
    def test_base_sha_refusal_still_ends_ok(self):
        self._arm(); seen, real = [], cli._GoDeps.base_sha
        def wrapped(deps, repo):
            seen.append(repo)
            if len(seen) > 1: raise entry.PhaseRefused("checkout_refresh_refused")
            return real(deps, repo)
        with mock.patch.object(cli._GoDeps, "base_sha", wrapped): rc, doc, _, err = self._ship()
        self.assertEqual((rc, doc["status"], doc["reason"], len(seen), [line for line in err.splitlines() if line == "checkout_refresh_refused"]), (0, "done", "ok", 2, ["checkout_refresh_refused"]), err)
    def test_base_sha_not_called_when_deploy_is_not_ok(self):
        seen, real = [], cli._GoDeps.base_sha
        def wrapped(deps, repo):
            seen.append(repo); return real(deps, repo)
        with mock.patch.object(cli._GoDeps, "base_sha", wrapped):
            rc, doc, _, err = self._ship()
            self.assertEqual((rc, doc["status"], doc["reason"], len(seen), self._host_deploy_calls),
                             (20, "waiting", "deploy_by_hand", 1, []), err)
            self._arm(ok=False); rc, doc, _, err = self._ship()
            self.assertEqual((rc, doc["status"], doc["reason"], len(seen), len(self._host_deploy_calls)),
                             (1, "refused", "deploy_refused", 2, 4), err)


class GoOrderPassTests(GoEndToEndTests):
    """The engine decides whether a complete order can pass through as one task."""

    ONE = "This is one task. Do not split it."
    TIER = f"Tier: normal. Repo: {REPO}."
    FILES = "Allowed files: src/pkg/alpha.py"
    VERIFY = "Verify: python3 scripts/leak_scan.py"
    SIZE = "Size: about 40 lines"
    ORDER = (ONE, TIER, FILES, VERIFY, SIZE)

    class _Kill(BaseException):
        pass

    def setUp(self):
        super().setUp()
        self.asked = []
        self.model_plan = {"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]}

    def _split(self, *argv, stop=True):
        """Run go with a counted route and reply source; stop before the drive unless told otherwise."""
        def route(node):
            self.asked.append("route")
            return {"placement": "local", "lane_id": "fixture"}

        def reply(*_args):
            self.asked.append("reply")
            return json.dumps(self.model_plan)

        out, err = io.StringIO(), io.StringIO()
        halt = mock.patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), halt if stop else contextlib.nullcontext():
            cli.main(["go", *argv], split_reply_source=reply, split_route_fn=route)
        return json.loads(out.getvalue().splitlines()[-1]), err.getvalue()

    def _start(self, *lines, risk="normal"):
        before = set((self.state / "entry").glob("*"))
        self.asked.clear()
        doc, err = self._split("\n".join(lines), "--repo", REPO, "--risk", risk)
        run_dir, = set((self.state / "entry").glob("*")) - before
        self.assertEqual((doc["phase"], doc["reason"]), ("drive", "stop_before_drive"), err)
        return run_dir

    def _journal(self, run_dir):
        return json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))

    def _plan(self, run_dir):
        return {p.name: p.read_bytes() for p in (run_dir / "plan").iterdir()}

    def _assert_passed(self, run_dir):
        self.assertEqual((self.asked, self._journal(run_dir)["split_via"], self._orca_starts()), ([], "passed_through", []))
        self.assertFalse((run_dir / "split-workers").exists())
        self.assertEqual(set(self._plan(run_dir)), {"order.json", "order.md", ".plan-complete.json"})

    def _assert_model(self, run_dir):
        self.assertEqual((self.asked, self._journal(run_dir)["split_via"]), (["route", "reply"], "model"))
        self.assertEqual(set(self._plan(run_dir)), {"alpha.json", "alpha.md"})

    def test_a_complete_order_is_the_plan(self):
        goal = (*self.ORDER, "Verify: echo two", "Title:  Change alpha ", "", "Neutral words.")
        run_dir = self._start(*goal)
        self._assert_passed(run_dir)
        plan = self._plan(run_dir)
        spec = json.loads(plan["order.json"])
        self.assertEqual(spec, {
            "id": "order", "title": "Change alpha", "task_file": "order.md", "allowed_files": ["src/pkg/alpha.py"],
            "verify": ["python3 scripts/leak_scan.py", "echo two"], "risk": "normal", "depends_on": [], "est_lines": 40,
            "data_level": "local_only", "placement_constraint": "host:local",
        })
        self.assertEqual(json.loads(plan[".plan-complete.json"]), {"base_sha": self.base, "specs": ["order.json"]})
        self.assertNotIn("Neutral words", (run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(self._plan(self._start(*goal)), plan)
        # The two-line form, high risk, and no Size or Title line.
        run_dir = self._start(self.ONE, "Tier: high.", f"Repo: {REPO}.", self.FILES, self.VERIFY, risk="high")
        self._assert_passed(run_dir)
        spec = json.loads(self._plan(run_dir)["order.json"])
        self.assertNotIn("est_lines", spec)
        self.assertEqual((spec["risk"], spec["title"]), ("high", self.ONE))

    def test_engine_decides_whether_to_ask_the_model(self):
        for wording in ((), (self.ONE, self.ONE), ("This is one task. Please do not split it.",)):
            with self.subTest(wording=wording):
                self._assert_passed(self._start(*wording, *self.ORDER[1:]))
                self._assert_model(self._start(*wording, *self.ORDER[1:-1]))  # No Size line, so no estimate.
        two = (self.ONE, self.TIER, self.FILES + ", src/pkg/beta.py", self.VERIFY)
        self._assert_passed(self._start(*two, "Size: about 100 lines"))
        self._assert_model(self._start(*two, "Size: about 101 lines"))

    def test_b_missing_doubled_and_other_forms_ask_the_model(self):
        cases = {}
        for line in self.ORDER[1:]:
            cases[f"missing {line}"] = [x for x in self.ORDER if x != line]
            cases[f"doubled {line}"] = [*self.ORDER, line]
        cases.update({
            "doubled title": [*self.ORDER, "Title: a", "Title: b"],
            "doubled size": [*self.ORDER, "Size: about 4 lines", "Size: about 5 lines"],
            "empty files": [self.ONE, self.TIER, "Allowed files: ", self.VERIFY],
            "sentence": ["Update alpha."],
        })
        for name, lines in cases.items():
            with self.subTest(name):
                self._assert_model(self._start(*lines))

    def test_c_other_tier_or_repository_asks_the_model(self):
        small_order = (self.ONE, f"Tier: small. Repo: {REPO}.", self.FILES, self.VERIFY)
        self._assert_model(self._start(*small_order, risk="small"))  # No Size line, so no estimate.
        self._assert_passed(self._start(*small_order, self.SIZE, risk="small"))
        for lines, risk in ((self.ORDER, "high"), (self.ORDER, "small"), (small_order, "normal"),
                            ((self.ONE, "Tier: normal. Repo: other/repo.", self.FILES, self.VERIFY), "normal")):
            with self.subTest(lines=lines[1], risk=risk):
                self._assert_model(self._start(*lines, risk=risk))

    def test_verify_auto_passes_when_the_checkout_gives_a_unittest_command(self):
        order = (self.ONE, self.TIER, self.FILES, "Verify: auto", self.SIZE)
        self._assert_model(self._start(*order))  # Only the leak scan is derived.
        test = self.target / "tests/test_alpha.py"
        test.write_text("import unittest\nfrom pkg import alpha\n", encoding="utf-8")
        self._git(self.target, "add", "."); self._git(self.target, "commit", "-q", "-m", "test")
        self._git(self.target, "push", "-q", "origin", "main")
        run_dir = self._start(*order)
        self._assert_passed(run_dir)
        self.assertEqual(json.loads(self._plan(run_dir)["order.json"])["verify"],
                         ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha", "python3 scripts/leak_scan.py"])
        self._assert_model(self._start(*order, "Verify: echo two"))

    @mock.patch.object(entry, "GO_REPOS", ())
    def test_verify_auto_publishes_the_checked_commands_to_drive(self):
        write_synthetic_repo_policy(self.cfg, REPO, entry={"repo_class": "normal", "local_only": True, "no_self_merge": True})
        (self.target / "scripts/leak_scan.py").unlink()
        test = self.target / "tests/test_alpha.py"
        test.write_text("from pkg import alpha\n", encoding="utf-8")
        self._git(self.target, "add", ".")
        self._git(self.target, "commit", "-q", "-m", "test imports alpha")
        self._git(self.target, "push", "-q", "origin", "main")
        check = intake_split._check_scope

        def edit_after_check(plan, repo, base):
            check(plan, repo, base)
            (Path(repo) / "tests/test_alpha.py").write_text("import unittest\n", encoding="utf-8")

        with mock.patch.object(intake_split, "_check_scope", side_effect=edit_after_check):
            run_dir = self._start(self.ONE, self.TIER, self.FILES, "Verify: auto", self.SIZE)
        self._assert_passed(run_dir)
        expected = ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha"]
        self.assertEqual(json.loads(self._plan(run_dir)["order.json"])["verify"], expected)
        self.assertEqual(json.loads((run_dir / "order.spec.json").read_bytes())["verify"], expected)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_d_goal_bytes_reach_the_task_file_the_writer_and_the_reviewer(self):
        # First, because the open PR of a driven run makes a later run wait for the same file.
        blank = "\n".join((*self.ORDER, "\u6761\u76ee", "", ""))
        run_dir = self._start(blank)
        self.assertTrue(blank.endswith("\u6761\u76ee\n\n"))
        self.assertEqual((run_dir / "plan/order.md").read_bytes(), blank.encode("utf-8"))

        goal = "\n".join((*self.ORDER, "\u6761\u76ee", "", "\u5c3e"))
        doc, err = self._split(goal, "--repo", REPO, stop=False)
        self.assertEqual((doc["reason"], self.asked), ("awaiting_ship", []), err)
        run_dir = self.state / "entry" / doc["run"]
        self.assertEqual((run_dir / "plan/order.md").read_bytes(), goal.encode("utf-8"))
        writer, reviewer = (Path(a[a.index("--spec-file") + 1]).read_bytes() for a in self._orca_starts())
        # The frames strip the task file. Nothing else may differ, and this goal has nothing to strip.
        self.assertEqual(goal, goal.strip())
        self.assertIn(b"Goal: " + goal.encode("utf-8") + b"\nBase: ", writer)
        self.assertIn(b"Task acceptance instructions:\n" + goal.encode("utf-8") + b"\n", reviewer)

    def test_e_failed_check_uses_the_model_plan(self):
        for name, lines in {
            "file list": (self.ONE, self.TIER, "Allowed files: ../outside.py", self.VERIFY, self.SIZE),
            "command": (*self.ORDER, "Verify: echo `beta_only`"),
        }.items():
            with self.subTest(name):
                run_dir = self._start(*lines)
                self._assert_model(run_dir)
                plan = self._plan(run_dir)
                # Lose the journal write after the split: resume keeps the published model plan.
                journal = self._journal(run_dir)
                journal.update(phase="split", status="running", specs=[], wave_specs=[], split_via="")
                (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
                self._split("--resume", run_dir.name)
                self._assert_model(run_dir)
                self.assertEqual(self._plan(run_dir), plan)
                # A model plan that lost a task file still refuses.
                (run_dir / "plan/alpha.md").unlink()
                (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
                self.assertEqual(self._split("--resume", run_dir.name)[0]["reason"], "plan_dir_incomplete")

    def test_e_failed_check_starts_the_real_split_worker_once(self):
        halt = mock.patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive"))
        with halt:
            _, doc, _, err = self._go("\n".join((*self.ORDER, "Change `beta_only`.")), "--repo", REPO)
            self.assertEqual((doc["reason"], len(self._orca_starts())), ("stop_before_drive", 1), err)
            run_dir = self.state / "entry" / doc["run"]
            self.assertTrue((run_dir / "split-workers").is_dir())
            (run_dir / "entry-plan.json").unlink()  # The worker directory alone marks the model path.
            journal = dict(self._journal(run_dir), phase="split", split_via="")
            (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
            _, doc, _, err = self._go("--resume", doc["run"])
        self.assertEqual((doc["reason"], len(self._orca_starts())), ("stop_before_drive", 1), err)
        self.assertEqual((self._journal(run_dir)["split_via"], set(self._plan(run_dir))), ("model", {"alpha.json", "alpha.md"}))

    def test_resume_collects_a_worker_started_before_the_estimate_requirement(self):
        build = intake_split.build_brief

        def old_brief(*args, **kwargs):
            brief = build(*args, **kwargs)
            start = brief.index("Every task of risk small or normal")
            return brief[:start] + brief[brief.index("Repository: ", start):]

        with mock.patch.object(intake_split, "build_brief", old_brief), \
                mock.patch.object(split_worker, "_settle", side_effect=self._Kill), self.assertRaises(self._Kill):
            self._go("Update alpha.", "--repo", REPO)
        run_dir, = (self.state / "entry").iterdir()
        worker, = (run_dir / "split-workers").iterdir()
        self.assertEqual(split_worker._load_state(worker)["status"], "running")
        with mock.patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive")):
            _, doc, _, err = self._go("--resume", run_dir.name)
        self.assertEqual((doc["reason"], len(self._orca_starts())), ("stop_before_drive", 1), err)
        self.assertEqual(split_worker._load_state(worker)["status"], "finished")
        self.assertEqual(json.loads(self._plan(run_dir)["alpha.json"])["est_lines"], 40)

    def test_resume_collects_the_revision_when_estimate_findings_change(self):
        self._set_orca({"tasks": [dict(self.model_plan["tasks"][0], est_lines=-1)]})
        revise = intake_split._revision_brief
        settle = split_worker._settle

        def old_revision(brief, refusal, original):
            # Earlier plan checks repeated the estimate error, changing the revision key.
            self._set_orca(self.model_plan)
            message = refusal.message + "\nplan_check: alpha: invalid est_lines -1"
            return revise(brief, intake_split.SplitRefused(refusal.kind, message), original)

        def interrupt_revision(*args, **kwargs):
            if len(self._orca_starts()) == 2:
                raise self._Kill()
            return settle(*args, **kwargs)

        with mock.patch.object(intake_split, "_revision_brief", old_revision), \
                mock.patch.object(split_worker, "_settle", interrupt_revision), self.assertRaises(self._Kill):
            self._go("Update alpha.", "--repo", REPO)
        run_dir, = (self.state / "entry").iterdir()
        with mock.patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive")):
            _, doc, _, err = self._go("--resume", run_dir.name)
        self.assertEqual((doc["reason"], len(self._orca_starts())), ("stop_before_drive", 2), err)
        self.assertEqual(json.loads(self._plan(run_dir)["alpha.json"])["est_lines"], 40)

    def test_resume_replaces_an_incomplete_sizeless_order_with_a_model_plan(self):
        goal = "\n".join(self.ORDER[:-1])
        old_order = intake_split.parse_order(goal.encode(), repo_id=REPO, risk="normal", any_size=True)
        write = intake_split.exec_local._atomic_write_bytes

        def stop_before_marker(path, data):
            if Path(path).name == intake_split.PLAN_MARKER:
                raise self._Kill()
            write(path, data)

        with mock.patch.object(intake_split, "parse_order", return_value=old_order), \
                mock.patch.object(intake_split, "_collect_est_lines", return_value=None), \
                mock.patch.object(intake_split.exec_local, "_atomic_write_bytes", stop_before_marker), \
                self.assertRaises(self._Kill):
            self._go(goal, "--repo", REPO)
        run_dir, = (self.state / "entry").iterdir()
        self.assertEqual(set(self._plan(run_dir)), {"order.json", "order.md"})
        with mock.patch.object(cli._GoDeps, "drive", side_effect=entry.PhaseRefused("stop_before_drive")):
            for _ in range(2):
                _, doc, _, err = self._go("--resume", run_dir.name)
                self.assertEqual((doc["reason"], len(self._orca_starts())), ("stop_before_drive", 1), err)
        self.assertEqual(self._journal(run_dir)["split_via"], "model")
        self.assertEqual(set(self._plan(run_dir)), {"alpha.json", "alpha.md"})
        self.assertEqual(json.loads(self._plan(run_dir)["alpha.json"])["est_lines"], 40)

    def test_policy_refusal_is_not_passed_through(self):
        with mock.patch.object(intake_split, "_derive_split_data_level", side_effect=intake_split.SplitRefused("policy_test", "no")):
            doc, _ = self._split("\n".join(self.ORDER), "--repo", REPO)
        self.assertEqual((doc["phase"], doc["status"], doc["reason"], self.asked), ("split", "refused", "policy_test", []))
        self.assertIn("--resume", doc["next_command"])
        self.assertEqual(self._plan(self.state / "entry" / doc["run"]), {})

    def test_f_g_kills_resume_to_the_same_plan_without_a_model(self):
        goal = (*self.ORDER, "\u6761\u76ee", "", "\u5c3e")
        expected = self._plan(self._start(*goal))
        real_emit, real_write, real_journal = intake_split.plan_check.emit_task_specs, intake_split.exec_local._atomic_write_bytes, entry._write_json

        def emit(plan, out, **kw):
            if Path(out).name == "plan":
                raise self._Kill()
            return real_emit(plan, out, **kw)

        def write_until(name):
            def write(path, data):
                if Path(path).parent.name == "plan" and Path(path).name == name:
                    Path(path + ".tmp.1.1").write_bytes(data[:3])
                    raise self._Kill()
                real_write(path, data)
            return write

        def journal_write(path, data):
            if path.name == "journal.json" and data["phase"] == "drive":
                raise self._Kill()
            real_journal(path, data)

        def tear_marker(run_dir):
            (run_dir / "plan/.plan-complete.json").write_bytes(b'{"base_sha"')

        writer = lambda name: mock.patch.object(intake_split.exec_local, "_atomic_write_bytes", write_until(name))
        after_marker = lambda: mock.patch.object(entry, "_write_json", journal_write)
        cases = {
            "before any file": (mock.patch.object(intake_split.plan_check, "emit_task_specs", emit), None, 1),
            "before the spec": (writer("order.json"), None, 1),
            "before the marker": (writer(".plan-complete.json"), None, 1),
            "after the marker": (after_marker(), None, 0),
            "torn marker": (after_marker(), tear_marker, 1),
        }
        for name, (kill, damage, publishes) in cases.items():
            with self.subTest(name):
                self.asked.clear()
                before = set((self.state / "entry").iterdir())
                with kill, self.assertRaises(self._Kill):
                    self._split("\n".join(goal), "--repo", REPO)
                run_dir, = set((self.state / "entry").iterdir()) - before
                self.assertEqual(self._journal(run_dir)["split_via"], "")
                if damage:
                    damage(run_dir)
                with mock.patch.object(intake_split, "publish_order", wraps=intake_split.publish_order) as publish:
                    doc, err = self._split("--resume", run_dir.name)
                self.assertEqual((doc["reason"], publish.call_count), ("stop_before_drive", publishes), err)
                self._assert_passed(run_dir)
                self.assertEqual(self._plan(run_dir), expected)


for _name in dir(GoEndToEndTests):
    if _name.startswith("test_"):
        setattr(GoDeployCheckoutTests, _name, None)
        setattr(GoOrderPassTests, _name, None)


if __name__ == "__main__":
    unittest.main()
