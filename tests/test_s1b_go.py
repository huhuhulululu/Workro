"""End-to-end and seam tests for ``workro go`` on fake orca, gh, and git remote."""
from __future__ import annotations

import contextlib, fcntl, io, json, os, shlex, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

from tests._helpers_cli_run import any_stages, ensure_bare, git_identity_env, plane_limits, policy_docs, readings_without_valid, write_exec, write_json_docs
from tests.test_s9_intake_split import _task
from tests.test_workro_run import FAKE_CAPACITY_SCRIPT
from workro import cli, entry, intake_split, ship, split_worker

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
        vp.write_text(json.dumps({{"repo": {repo!r}, "base": base, "tip": tip, "diff_sha256": accept.compute_diff_sha256(wt, base, tip)[0], "verdict": "approve"}}), encoding="utf-8")
        rec("succeeded", wt, str(vp))
    if ctrl.get("fail_writer"): rec("failed", ctrl["repo"])
    wt = R / f"wt-{{n}}"; env = {{**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "workro-test.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "workro-test.invalid"}}
    upd(lambda st: subprocess.run(["git", "-C", ctrl["repo"], "worktree", "add", "-q", "-b", f"wt-{{n}}", str(wt), flag("--base-branch")], check=True, env=env))
    target = re.search(r"Allowed files: ([^,\\n]+)", spec).group(1).strip(); (wt / target).write_text(f"updated {{n}}\\n", encoding="utf-8")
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
        st = json.loads(sp.read_text()) if sp.exists() else {{"next_pr": 7, "prs": {{}}, "comments": {{}}, "signed": False, "merges": 0, "run": None}}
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
    head = flag("--commit"); pr = upd(lambda st: next(p for p in st["prs"].values() if p["head"]["sha"] == head))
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
        c = m.group(1); out({{"sha": c, "tree": {{"sha": git("rev-parse", f"{{c}}^{{tree}}")}}, "parents": [{{"sha": p}} for p in git("show", "-s", "--format=%P", c).split() if p]}})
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
    if m := re.search(r"/commits/([0-9a-f]{{40}})/statuses", ep): out([{{"id": 1, "context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}] if upd(lambda st: st["signed"]) else [])
    if m := re.search(r"/issues/(\\d+)/comments", ep):
        n = m.group(1)
        out(upd(lambda st: (lst := st["comments"].setdefault(n, []), item := {{"id": len(lst) + 1, "body": body["body"], "user": {{"login": "operator"}}}}, lst.append(item))[1]) if post else upd(lambda st: st["comments"].get(n, [])))
    if "/statuses/" in ep and post: out({{"id": 1, "context": body.get("context"), "state": body.get("state")}})
    if "/dispatches" in ep and post:
        inp = body.get("inputs") or {{}}; main_sha = inp.get("base_sha") or git("rev-parse", "refs/heads/main")
        heads = (inp.get("head_shas") or "").split() or [upd(lambda st: list(st["prs"].values())[-1]["head"]["sha"])]
        upd(lambda st: st.__setitem__("run", {{"id": 701, "head_sha": main_sha, "heads": heads, "head_branch": "main", "run_attempt": 1, "repository": {{"full_name": {repo!r}}}, "head_repository": {{"full_name": {repo!r}}}, "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch", "status": "completed", "conclusion": "success"}}))
        out({{"workflow_run_id": 701}})
    if "/actions/workflows/" in ep and "/runs" in ep: r = upd(lambda st: st["run"]); out({{"workflow_runs": [r] if r else []}})
    if "/actions/runs/" in ep: out(upd(lambda st: st["run"]))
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
        self.git_env = git_identity_env(self.home, isolate_config=True)
        git = self._git
        ensure_bare(self.remote)
        git(self.root, "--git-dir", str(self.remote), "config", "uploadpack.allowAnySHA1InWant", "true")
        self.target.mkdir(); git(self.target, "init", "-q", "-b", "main")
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
                cmd = [*cmd, "--poll-interval", "0.05", "--timeout", "60"]
                kw["timeout"] = 90
            return orig_sub(cmd, *a, **kw)
        for p in (mock.patch.object(ship, "parse_args", side_effect=b_ship),
                  mock.patch.object(split_worker, "worker_reply_source", side_effect=lambda *a, **kw: orig_src(*a, timeout_s=15.0, poll_s=0.05, **kw)),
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
        self.assertEqual(set(doc), {"run", "phase", "status", "reason", "next_command"})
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
        # Resume without signature -> asks for signature; then sign -> merges once -> deploy_by_hand
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "awaiting_signature"), err)
        self.assertIn(f"--resume {run_id}", doc["next_command"])
        gh_st = json.loads((self.root / "gh-state.json").read_text()); gh_st["signed"] = True
        (self.root / "gh-state.json").write_text(json.dumps(gh_st))
        directory = self.home / ".local/state/workro-ship" / ship.accept_core._canonical_sha256(REPO.lower())
        with ship.ship_lock(directory, remote_head, readonly=False):
            rc, busy, _, _ = self._go("--resume", run_id)
        self.assertEqual((rc, busy["status"]), (1, "refused"))
        self.assertIn("ship_busy", busy["reason"])
        self.assertEqual(json.loads((self.root / "gh-state.json").read_text())["merges"], 0)
        rc, doc, _, err = self._go("--resume", run_id)
        self.assertEqual((rc, doc["phase"], doc["status"], doc["reason"]), (20, "ship", "waiting", "deploy_by_hand"), err)
        commit = self._git(self.remote, "rev-parse", "refs/heads/main")
        installed = self.droot / "scripts/deploy-host.sh"
        installed.parent.mkdir()
        write_exec(installed, '#!/bin/sh\n[ "$1" = deploy ] && echo "$2" > "$HOME/deployed"\n')
        subprocess.run(shlex.split(doc["next_command"]), check=True, timeout=5)
        self.assertEqual((self.home / "deployed").read_text().strip(), commit)
        self.assertEqual(json.loads((self.root / "gh-state.json").read_text())["merges"], 1)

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
                  "resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096)); from workro.cli import main; sys.exit(main())")
        proc = subprocess.run([sys.executable, "-B", "-c", script, "go", "a" * 6144, "--repo", REPO],
                              capture_output=True, text=True, timeout=10)
        doc = json.loads(proc.stdout.splitlines()[-1])
        self.assertEqual(set(doc), {"run", "phase", "status", "reason", "next_command"})
        self.assertEqual((proc.returncode, doc["phase"], doc["status"], doc["reason"]), (1, "handoff", "refused", "entry_state_unavailable"))

    def test_kills_refusals_hard_deps_and_disabled_repo(self):
        # Disabled repo starts nothing
        rc, doc, _, _ = self._go("Nope.", "--repo", "other/Repo")
        self.assertEqual((rc, doc["status"], doc["reason"], list(self.state.iterdir())), (1, "refused", "repo_not_enabled", []))
        # Kill between split and journal write -> resumes with same specs & no second split worker; half-written plan_dir refused
        orig_write = entry._write_json
        class _Kill(BaseException): pass
        script = """import os, sys
from workro import cli, intake_split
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
        routing = self.cfg / "routing.json"
        routing.rename(self.cfg / "saved.json")
        rc2, d2, _, _ = self._go("--resume", d1["run"])
        (self.cfg / "saved.json").rename(routing)
        self.assertEqual((rc1, rc2, d1, len(self._orca_starts())), (1, 1, d2, s_count))
        self.assertEqual(d1["reason"], "scope")
        self.assertNotIn("--resume", d1["next_command"]); self.assertIn("go ", d1["next_command"])
        # Batch of two specs gives every task its own child_run and all six child fields
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"]),
                                  dict(_task("beta", ["src/pkg/beta.py"]), verify=["python3 scripts/leak_scan.py"])]})
        rc_m, d_m, _, err_m = self._go("Update alpha and beta.", "--repo", REPO)
        self.assertEqual((rc_m, d_m["reason"]), (20, "awaiting_ship"), err_m)
        children = json.loads((self.state / "entry" / d_m["run"] / "journal.json").read_text())["children"]
        self.assertEqual([c["child_run"] for c in children], [f"{d_m['run']}-1", f"{d_m['run']}-2"])
        for c in children: self.assertTrue({"pr", "head", "base_sha", "risk", "spec", "child_run"} <= set(c))

    def test_split_risk_floor_and_model_upgrade(self):
        for op_risk, model_risk in (("high", "small"), ("normal", "high")):
            with self.subTest(op_risk=op_risk, model_risk=model_risk):
                before = len(self._orca_starts())
                self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), risk=model_risk, verify=["python3 scripts/leak_scan.py"])]})
                rc, doc, _, err = self._go("Update alpha.", "--repo", REPO, "--risk", op_risk)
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
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"], prompt="Inline `beta_only` into alpha."), verify=["python3 scripts/leak_scan.py"])]})
        p_sp, d_sp = self._run_bin(copy_tree / "bin" / "workro", ["go", "Split check.", "--repo", REPO], outside, sess_env, timeout=30)
        self.assertEqual((p_sp.returncode, d_sp["phase"], d_sp["reason"], len(self._orca_starts())), (1, "split", "scope", 1), p_sp.stderr)
        self.assertIn(f"/tmp/{sentinel}", cap_log.read_text(encoding="utf-8"))
        self._set_orca({"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=["python3 scripts/leak_scan.py"])]})
        p_go, d_go = self._run_bin(copy_tree / "bin" / "workro", ["go", "Update alpha.", "--repo", REPO], outside, sess_env, timeout=90)
        self.assertEqual((p_go.returncode, d_go["phase"], d_go["status"], d_go["reason"]), (20, "drive", "waiting", "awaiting_ship"), p_go.stderr)
        self.assertEqual((list(copy_tree.rglob("__pycache__")), list((self.droot / "checkouts").rglob("__pycache__"))), ([], []))
        self._assert_no_sentinel(sentinel, hcfg / "state", p_sp.stdout, p_sp.stderr, p_go.stdout, p_go.stderr)
        deploy = json.loads((hcfg / "deploy.json").read_text(encoding="utf-8")); deploy.pop("vendor_env_file")
        (hcfg / "deploy.json").write_text(json.dumps(deploy), encoding="utf-8")
        p_sh, d_sh = self._run_bin(copy_tree / "bin" / "workro", ["go", "--resume", d_go["run"]], outside, min_env, timeout=30)
        self.assertEqual((p_sh.returncode, d_sh["phase"], d_sh["status"], d_sh["reason"]), (20, "ship", "waiting", "awaiting_signature"), p_sh.stderr)


if __name__ == "__main__":
    unittest.main()
