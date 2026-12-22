"""Acceptance tests for the shared commit signature verifier (item 358 step C1)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests import test_deploy_gate, test_ops_scripts, test_ship


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_GATE_PY = ROOT / "scripts/lib/deploy_gate.py"
DEPLOY_GATE_SH = ROOT / "scripts/lib/deploy-gate.sh"
MERGE_PR_SH = ROOT / "scripts/ops/merge-pr.sh"
REPO = "example-org/demo"
HEAD_A = "a" * 40
HEAD_B = "b" * 40


def _write_mode_600(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _status(context: str, state: str, login: str, actor_type: str = "User") -> dict:
    return {
        "context": context,
        "state": state,
        "creator": {"login": login, "type": actor_type},
    }


class _MergePrHarness:
    """Isolated local git + stubbed gh harness for scripts/ops/merge-pr.sh."""

    def __init__(self, tc: unittest.TestCase):
        self.tc = tc
        td = tempfile.TemporaryDirectory(prefix="workro-s2-merge-")
        tc.addCleanup(td.cleanup)
        self.root = Path(os.path.realpath(td.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.cfg = self.root / "config"
        self.cfg.mkdir()
        (self.cfg / "denylist.txt").write_text("# empty\n", encoding="utf-8")
        self.fake_bin = self.root / "bin"
        self.fake_bin.mkdir()
        self.deploy_root = self.root / "deploy-root"
        self.gate_state = self.deploy_root / "state" / "deploy-main"
        self.gate_state.mkdir(parents=True)
        _write_mode_600(self.gate_state / "trusted-actors", "operator\nreviewer\n")

        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        self._git(self.origin, "init", "-q", "--bare", "-b", "main")
        self._git(self.origin, "config", "uploadpack.allowAnySHA1InWant", "true")

        seed = self.root / "seed"
        seed.mkdir()
        self._git(seed, "init", "-q", "-b", "main")
        (seed / "README.md").write_text("base\n", encoding="utf-8")
        self._git(seed, "add", "-A")
        self._git(seed, "commit", "-q", "-m", "base")
        self._git(seed, "remote", "add", "origin", str(self.origin))
        self._git(seed, "push", "-q", "origin", "main")

        self._git(seed, "checkout", "-q", "-b", "feature")
        (seed / "feature.txt").write_text("change\n", encoding="utf-8")
        self._git(seed, "add", "-A")
        self._git(seed, "commit", "-q", "-m", "feature")
        self.head = self._git(seed, "rev-parse", "HEAD")
        self._git(seed, "push", "-q", "origin", "feature")

        self.engine = self.root / "engine"
        self._git(self.root, "clone", "-q", str(self.origin), str(self.engine))
        self._git(self.engine, "fetch", "-q", "origin", "main", self.head)
        self.tree = self._git(self.engine, "merge-tree", "--write-tree", "origin/main", self.head).splitlines()[0]
        self.gate_file = self.root / "gate.txt"
        self.gate_file.write_text(
            "\n".join([self.tree, "10 passed in 1.00s", "2 passed in 0.20s", "leak=0", "suite_seconds=2"]) + "\n",
            encoding="utf-8",
        )

        self.calls_log = self.root / "gh-calls.jsonl"
        self.calls_log.write_text("", encoding="utf-8")
        self.state_json = self.root / "gh-state.json"
        self.state = {
            "user": {"login": "operator", "type": "User"},
            "user_rc": 0,
            "pr_changed_files": 1,
            "files_pages": [[{"filename": "feature.txt", "status": "added"}]],
            "statuses_by_head": {self.head: [_status("88/review", "success", "operator")]},
            "head": self.head,
        }
        self._write_state()
        self._install_fake_gh()

    def _git(self, cwd: Path, *args: str) -> str:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        }
        cp = subprocess.run([test_ops_scripts.REAL_GIT, "-C", str(cwd), *args],
                            env=env, capture_output=True, text=True, check=True)
        return cp.stdout.strip()

    def _write_state(self) -> None:
        self.state_json.write_text(json.dumps(self.state), encoding="utf-8")

    def _install_fake_gh(self) -> None:
        gh = self.fake_bin / "gh"
        gh.write_text(
            f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
state = json.loads(open(os.environ["FAKE_GH_STATE"], encoding="utf-8").read())
repo = os.environ["WORKRO_OPS_REPO"]

if args[:2] == ["pr", "merge"]:
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{
        "reviewThreads": {{"totalCount": 1, "nodes": [{{"isResolved": True}}]}}
    }}}}}}}}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "user":
    rc = state.get("user_rc", 0)
    if rc != 0:
        sys.stderr.write("user api error\\n")
        sys.exit(rc)
    print(json.dumps(state["user"]))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/pulls/42":
    pr = {{
        "number": 42,
        "state": "open",
        "merged": False,
        "title": "synthetic",
        "body": "synthetic",
        "base": {{"ref": "main", "repo": {{"full_name": repo}}}},
        "head": {{"sha": state["head"]}},
    }}
    if "pr_changed_files" in state and state["pr_changed_files"] != "__omit__":
        pr["changed_files"] = state["pr_changed_files"]
    print(json.dumps(pr))
    sys.exit(0)
if args[:1] == ["api"] and args[1].startswith(f"repos/{{repo}}/pulls/42/files?"):
    q = args[1].split("?", 1)[1]
    page = 1
    for part in q.split("&"):
        if part.startswith("page="):
            page = int(part.split("=", 1)[1])
    pages = state.get("files_pages", [])
    print(json.dumps(pages[page - 1] if 1 <= page <= len(pages) else []))
    sys.exit(0)
if args[:1] == ["api"] and args[1].startswith(f"repos/{{repo}}/commits/") and "/statuses?" in args[1]:
    sha = args[1].split("/commits/", 1)[1].split("/statuses?", 1)[0]
    entries = state.get("statuses_by_head", {{}}).get(sha, [])
    print(json.dumps(entries))
    sys.exit(0)
sys.stderr.write("unexpected gh call: " + repr(args) + "\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )
        gh.chmod(0o700)

    def run(self, *extra_leading, env_overrides=None):
        self._write_state()
        self.calls_log.write_text("", encoding="utf-8")
        env = {
            "PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "WORKRO_OPS_REPO": REPO,
            "WORKRO_OPS_ENGINE": str(self.engine),
            "WORKRO_CONFIG_DIR": str(self.cfg),
            "WORKRO_DEPLOY_ROOT": str(self.deploy_root),
            "FAKE_GH_CALLS": str(self.calls_log),
            "FAKE_GH_STATE": str(self.state_json),
        }
        if env_overrides:
            for k, v in env_overrides.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        cp = subprocess.run(
            ["bash", str(MERGE_PR_SH), *extra_leading, "42", self.head, str(self.gate_file)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = [json.loads(line) for line in self.calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return cp, calls


class _DeployGateHarness:
    """Isolated local git + stubbed gh harness for scripts/lib/deploy_gate.py verify and merge."""

    def __init__(self, tc: unittest.TestCase):
        self.tc = tc
        td = tempfile.TemporaryDirectory(prefix="workro-s2-gate-")
        tc.addCleanup(td.cleanup)
        self.root = Path(os.path.realpath(td.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.src = self.root / "src"
        self.src.mkdir()
        self.dest = self.root / "dest"
        self.dest.mkdir(mode=0o700)
        self.gate_state = self.dest / "state" / "deploy-main"
        self.gate_state.mkdir(parents=True)
        _write_mode_600(self.gate_state / "trusted-actors", "operator\nreviewer\n")

        self.calls_log = self.root / "gh-calls.jsonl"
        self.calls_log.write_text("", encoding="utf-8")
        self.state_json = self.root / "gh-state.json"
        self.fake_gh = self.root / "gh"
        self._install_fake_gh()
        self._install_gate_scripts()

        self._git("init", "-q", "-b", "main")
        (self.src / "README.md").write_text("base\n", encoding="utf-8")
        self.base_commit = self.commit_all("base")
        _write_mode_600(self.gate_state / "last-deployed", self.base_commit + "\n")

        (self.src / "normal.txt").write_text("v1\n", encoding="utf-8")
        self.target_commit = self.commit_all("normal change")

        self.state = {
            "user": {"login": "operator", "type": "User"},
            "user_rc": 0,
            "merged_by": {"login": "operator", "type": "User"},
            "pr_head": HEAD_A,
            "pr_merged": True,
            "pr_changed_files": 1,
            "files_pages": [[{"filename": "normal.txt", "status": "added"}]],
            "statuses_by_head": {HEAD_A: [_status("88/review", "success", "operator")]},
            "target": self.target_commit,
        }
        self._write_state()

    def _git(self, *args: str) -> str:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture.invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        }
        cp = subprocess.run([test_ops_scripts.REAL_GIT, "-C", str(self.src), *args],
                            env=env, capture_output=True, text=True, check=True)
        return cp.stdout.strip()

    def commit_all(self, msg: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", msg)
        return self._git("rev-parse", "HEAD")

    def _install_gate_scripts(self) -> None:
        scripts = self.dest / "scripts"
        lib = scripts / "lib"
        lib.mkdir(parents=True, mode=0o700)
        shutil.copy(DEPLOY_GATE_SH, lib / "deploy-gate.sh")
        (lib / "deploy-gate.sh").chmod(0o700)
        text = DEPLOY_GATE_PY.read_text(encoding="utf-8")
        start = text.index("PRODUCTION_GH_PATHS =")
        end = text.index("SHA_RE =", start)
        patched = text[:start] + f"PRODUCTION_GH_PATHS = ({str(self.fake_gh)!r},)\n" + text[end:]
        gate_py = lib / "deploy_gate.py"
        gate_py.write_text(patched, encoding="utf-8")
        gate_py.chmod(0o700)
        _write_mode_600(scripts / "repository", REPO + "\n")

    def _install_fake_gh(self) -> None:
        self.fake_gh.write_text(
            f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
state = json.loads(open(os.environ["FAKE_GH_STATE"], encoding="utf-8").read())
repo = os.environ["FAKE_REPO"]

if args[:2] == ["pr", "merge"]:
    sys.exit(0)
assert args[0] == "api" and len(args) == 4 and args[2] == "--hostname" and bool(args[3]), args
ep = args[1]
if ep == "user":
    if state.get("user_rc", 0) != 0:
        sys.stderr.write("user error\\n")
        sys.exit(state["user_rc"])
    print(json.dumps(state["user"]))
    sys.exit(0)
pr = {{
    "number": 7,
    "head": {{"sha": state["pr_head"]}},
    "base": {{"ref": "main", "repo": {{"full_name": repo}}}},
    "merged": state["pr_merged"],
    "state": "closed" if state["pr_merged"] else "open",
    "merged_at": "2026-01-01T00:00:00Z" if state["pr_merged"] else None,
    "merge_commit_sha": state["target"] if state["pr_merged"] else None,
    "merged_by": state["merged_by"],
}}
if state.get("pr_changed_files") != "__omit__":
    pr["changed_files"] = state["pr_changed_files"]
if ep == f"repos/{{repo}}/commits/{{state['target']}}/pulls":
    print(json.dumps([pr]))
    sys.exit(0)
if ep == f"repos/{{repo}}/pulls/7":
    print(json.dumps(pr))
    sys.exit(0)
if ep.startswith(f"repos/{{repo}}/pulls/7/files?"):
    q = ep.split("?", 1)[1]
    page = 1
    for part in q.split("&"):
        if part.startswith("page="):
            page = int(part.split("=", 1)[1])
    pages = state.get("files_pages", [])
    print(json.dumps(pages[page - 1] if 1 <= page <= len(pages) else []))
    sys.exit(0)
if ep.startswith(f"repos/{{repo}}/commits/") and "/statuses?" in ep:
    sha = ep.split("/commits/", 1)[1].split("/statuses?", 1)[0]
    print(json.dumps(state.get("statuses_by_head", {{}}).get(sha, [])))
    sys.exit(0)
sys.stderr.write("unexpected gh call: " + repr(args) + "\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )
        self.fake_gh.chmod(0o700)

    def _write_state(self) -> None:
        self.state_json.write_text(json.dumps(self.state), encoding="utf-8")

    def verify(self, *extra_args):
        self.state["pr_merged"] = True
        self.state["target"] = self.target_commit
        self._write_state()
        self.calls_log.write_text("", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_GH_CALLS": str(self.calls_log),
            "FAKE_GH_STATE": str(self.state_json),
            "FAKE_REPO": REPO,
        }
        cp = subprocess.run(
            [
                "python3", "-I", "-B", str(self.dest / "scripts/lib/deploy_gate.py"),
                "verify", "--repo", REPO, "--repo-dir", str(self.src),
                "--target", self.target_commit, "--dest-root", str(self.dest),
                *extra_args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return cp

    def merge(self, *extra_args):
        self.state["pr_merged"] = False
        self._write_state()
        self.calls_log.write_text("", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_GH_CALLS": str(self.calls_log),
            "FAKE_GH_STATE": str(self.state_json),
            "FAKE_REPO": REPO,
        }
        cp = subprocess.run(
            [
                "python3", "-I", "-B", str(self.dest / "scripts/lib/deploy_gate.py"),
                "merge", "--repo", REPO, "--dest-root", str(self.dest),
                "--pr", "7", "--match-head-commit", self.state["pr_head"],
                *extra_args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        calls = [json.loads(line) for line in self.calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return cp, calls


class SharedSignatureVerifierTests(unittest.TestCase):
    def _ship(self) -> test_ship.ShipTest:
        cli = test_ship.ShipTest()
        self.addCleanup(cli.doCleanups)
        cli.setUp()
        return cli

    # ---- A1: Core verification, AND semantics, high-tier paths, pagination, rename, completeness, printing ----

    def test_a1_ship_refuses_untrusted_or_bot_blind_creator_before_dispatch(self):
        for label, creator in (
            ("untrusted_user", {"login": "stranger", "type": "User"}),
            ("bot_type", {"login": "reviewer", "type": "Bot"}),
            ("bot_login", {"login": "reviewer[bot]", "type": "User"}),
            ("org_type", {"login": "reviewer", "type": "Organization"}),
        ):
            with self.subTest(case=label):
                cli = self._ship()
                cli.head_statuses = {
                    test_ship.HEAD: [
                        _status("88/review", "success", "reviewer"),
                        {"context": "88/blind", "state": "success", "creator": creator},
                    ]
                }
                res = cli.invoke()
                self.assertEqual(res.returncode, 1)
                self.assertIn("signature_untrusted", res.stderr)
                self.assertEqual(cli.dispatches, [])
                self.assertEqual(cli.merges, [])

    def test_a1_success_followed_by_later_failure_refused_everywhere(self):
        # GitHub returns statuses newest first: [failure, success]
        statuses = [
            _status("88/review", "failure", "reviewer"),
            _status("88/review", "success", "reviewer"),
            _status("88/blind", "success", "reviewer"),
        ]
        cli = self._ship()
        cli.head_statuses = {test_ship.HEAD: statuses}
        res_ship = cli.invoke()
        self.assertEqual(res_ship.returncode, 1)
        self.assertEqual(cli.dispatches, [])

        mh = _MergePrHarness(self)
        mh.state["statuses_by_head"] = {mh.head: statuses}
        cp_m, calls_m = mh.run()
        self.assertEqual(cp_m.returncode, 9)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        dg = _DeployGateHarness(self)
        dg.state["statuses_by_head"] = {HEAD_A: statuses}
        self.assertEqual(dg.verify().returncode, 3)
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 3)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_a1_success_on_older_head_only_refused_for_new_head(self):
        cli = self._ship()
        cli.head_statuses = {
            test_ship.OTHER: [
                _status("88/review", "success", "reviewer"),
                _status("88/blind", "success", "reviewer"),
            ],
            test_ship.HEAD: [],
        }
        res = cli.invoke()
        self.assertEqual(res.returncode, 1)
        self.assertEqual(cli.dispatches, [])

        mh = _MergePrHarness(self)
        mh.state["statuses_by_head"] = {HEAD_B: [_status("88/review", "success", "operator")], mh.head: []}
        cp_m, calls_m = mh.run()
        self.assertEqual(cp_m.returncode, 9)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        dg = _DeployGateHarness(self)
        dg.state["pr_head"] = HEAD_B
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")], HEAD_B: []}
        self.assertEqual(dg.verify().returncode, 3)

    def test_a1_high_tier_with_only_review_refused_before_dispatch_and_at_merge_pr(self):
        cli = self._ship()
        cli.head_statuses = {test_ship.HEAD: [_status("88/review", "success", "reviewer")]}
        res = cli.invoke()
        self.assertEqual(res.returncode, 1)
        self.assertIn("blind_not_success", res.stderr)
        self.assertEqual(cli.dispatches, [])
        self.assertEqual(cli.merges, [])

        mh = _MergePrHarness(self)
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp, calls = mh.run("--tier", "high")
        self.assertEqual(cp.returncode, 9)
        self.assertIn("tier=high reason=caller", cp.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

        # Adding valid 88/blind makes --tier high pass and prints tier=high reason=caller.
        mh.state["statuses_by_head"] = {
            mh.head: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_ok, calls_ok = mh.run("--tier", "high")
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stdout + cp_ok.stderr)
        self.assertIn("tier=high reason=caller", cp_ok.stdout)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_ok))

    def test_a1_deploy_gate_two_configured_contexts_one_missing_exits_3(self):
        dg = _DeployGateHarness(self)
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp_v = dg.verify("--review-context=88/review", "--review-context=workro/review")
        self.assertEqual(cp_v.returncode, 3)
        cp_m, calls_m = dg.merge("--review-context=88/review", "--review-context=workro/review")
        self.assertEqual(cp_m.returncode, 3)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # Both present -> passes.
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "operator"),
                _status("workro/review", "success", "operator"),
            ]
        }
        self.assertEqual(dg.verify("--review-context=88/review", "--review-context=workro/review").returncode, 0)

    def test_a1_normal_caller_matching_high_tier_paths_without_blind_refused_and_prints_reason(self):
        # merge-pr.sh
        mh = _MergePrHarness(self)
        _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/lib/**\n")
        mh.state["pr_changed_files"] = 1
        mh.state["files_pages"] = [[{"filename": "scripts/lib/deploy_gate.py", "status": "modified"}]]
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp, calls = mh.run("--tier", "normal")
        self.assertEqual(cp.returncode, 9)
        self.assertIn("tier=high reason=path:scripts/lib/deploy_gate.py", cp.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

        # Adding 88/blind passes and still prints the path reason.
        mh.state["statuses_by_head"] = {
            mh.head: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_ok, calls_ok = mh.run("--tier", "normal")
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stdout + cp_ok.stderr)
        self.assertIn("tier=high reason=path:scripts/lib/deploy_gate.py", cp_ok.stdout)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_ok))

        # deploy gate verify (local git diff)
        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "last-deployed", dg.target_commit + "\n")
        _write_mode_600(dg.gate_state / "high-tier-paths", "scripts/lib/**\n")
        (dg.src / "scripts" / "lib").mkdir(parents=True)
        (dg.src / "scripts/lib/deploy_gate.py").write_text("# changed\n", encoding="utf-8")
        dg.target_commit = dg.commit_all("touch high-tier path")
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp_v = dg.verify()
        self.assertEqual(cp_v.returncode, 3)
        self.assertIn("tier=high reason=path:scripts/lib/deploy_gate.py", cp_v.stdout)

        # With both 88/review and 88/blind, deploy gate verify passes (also with extra configured context).
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_v_ok = dg.verify()
        self.assertEqual(cp_v_ok.returncode, 0, cp_v_ok.stdout + cp_v_ok.stderr)
        self.assertIn("tier=high reason=path:scripts/lib/deploy_gate.py", cp_v_ok.stdout)

        # High tier at deploy gate with custom review_contexts=["workro/review"] requires workro/review + 88/review + 88/blind.
        dg.state["statuses_by_head"] = {HEAD_A: [_status("workro/review", "success", "operator")]}
        self.assertEqual(dg.verify("--review-context=workro/review").returncode, 3)
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("workro/review", "success", "operator"),
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        self.assertEqual(dg.verify("--review-context=workro/review").returncode, 0)

        # ship with normal risk + matching high-tier path refused before dispatch.
        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, "normal")
        _write_mode_600(cli.deploy_root / "state/deploy-main/high-tier-paths", "src/item.py\n")
        cli.blind = None
        res_ship = cli.invoke()
        self.assertEqual(res_ship.returncode, 1)
        self.assertIn("blind_not_success", res_ship.stderr)
        self.assertEqual(cli.dispatches, [])

    def test_a1_normal_tier_with_invalid_blind_refused_everywhere(self):
        bad_blind_cases = (
            ("failure", [_status("88/review", "success", "reviewer"), _status("88/blind", "failure", "reviewer")]),
            ("untrusted", [_status("88/review", "success", "reviewer"), _status("88/blind", "success", "stranger")]),
            ("bot", [_status("88/review", "success", "reviewer"), _status("88/blind", "success", "reviewer", "Bot")]),
        )
        for label, entries in bad_blind_cases:
            with self.subTest(case=label):
                cli = self._ship()
                cli.task = cli.evidence(7, test_ship.HEAD, "normal")
                cli.head_statuses = {test_ship.HEAD: entries}
                res_s = cli.invoke()
                self.assertEqual(res_s.returncode, 1)
                self.assertEqual(cli.dispatches, [])

                mh = _MergePrHarness(self)
                mh.state["statuses_by_head"] = {mh.head: entries}
                cp_m, calls_m = mh.run("--tier", "normal")
                self.assertEqual(cp_m.returncode, 9)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

                dg = _DeployGateHarness(self)
                dg.state["statuses_by_head"] = {HEAD_A: entries}
                self.assertEqual(dg.verify().returncode, 3)
                cp_dm, calls_dm = dg.merge()
                self.assertEqual(cp_dm.returncode, 3)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_a1_high_tier_path_on_page_2_of_files_api(self):
        page1 = [{"filename": f"docs/file-{i}.md", "status": "modified"} for i in range(100)]
        page2 = [{"filename": "scripts/ops/merge-pr.sh", "status": "modified"}]

        mh = _MergePrHarness(self)
        _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/ops/**\n")
        mh.state["pr_changed_files"] = 101
        mh.state["files_pages"] = [page1, page2]
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp, calls = mh.run("--tier", "normal")
        self.assertEqual(cp.returncode, 9)
        self.assertIn("tier=high reason=path:scripts/ops/merge-pr.sh", cp.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "high-tier-paths", "scripts/ops/**\n")
        dg.state["pr_changed_files"] = 101
        dg.state["files_pages"] = [page1, page2]
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 3)
        self.assertIn("tier=high reason=path:scripts/ops/merge-pr.sh", cp_dm.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, "normal")
        _write_mode_600(cli.deploy_root / "state/deploy-main/high-tier-paths", "scripts/ops/**\n")
        cli.pr_files = {7: (101, [page1, page2])}
        cli.blind = None
        res_s = cli.invoke()
        self.assertEqual(res_s.returncode, 1)
        self.assertIn("blind_not_success", res_s.stderr)
        self.assertEqual(cli.dispatches, [])

    def test_a1_rename_out_of_high_tier_path_is_high_tier(self):
        # 1. Files API rename (merge-pr.sh and deploy_gate merge and ship)
        renamed_entry = {
            "filename": "docs/relocated.txt",
            "previous_filename": "scripts/lib/deploy_gate.py",
            "status": "renamed",
        }
        mh = _MergePrHarness(self)
        _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/lib/**\n")
        mh.state["pr_changed_files"] = 1
        mh.state["files_pages"] = [[renamed_entry]]
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp, calls = mh.run("--tier", "normal")
        self.assertEqual(cp.returncode, 9)
        self.assertIn("tier=high reason=path:scripts/lib/deploy_gate.py", cp.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, "normal")
        _write_mode_600(cli.deploy_root / "state/deploy-main/high-tier-paths", "scripts/lib/**\n")
        cli.pr_files = {7: (1, [[renamed_entry]])}
        cli.blind = None
        self.assertEqual(cli.invoke().returncode, 1)
        self.assertEqual(cli.dispatches, [])

        # 2. Local git rename commit at deploy gate verify
        dg = _DeployGateHarness(self)
        (dg.src / "scripts" / "lib").mkdir(parents=True)
        (dg.src / "scripts/lib/sensitive.py").write_text("identical content for git rename detection\n" * 5, encoding="utf-8")
        dg.base_commit = dg.commit_all("add sensitive")
        _write_mode_600(dg.gate_state / "last-deployed", dg.base_commit + "\n")
        (dg.src / "docs").mkdir(exist_ok=True)
        dg._git("mv", "scripts/lib/sensitive.py", "docs/relocated.py")
        dg.target_commit = dg.commit_all("rename out of high-tier")
        _write_mode_600(dg.gate_state / "high-tier-paths", "scripts/lib/**\n")
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp_v = dg.verify()
        self.assertEqual(cp_v.returncode, 3)
        self.assertIn("tier=high reason=path:scripts/lib/sensitive.py", cp_v.stdout)

    def test_a1_incomplete_file_list_refused(self):
        cases = (
            ("count_mismatch", 3, [[{"filename": "a.txt"}, {"filename": "b.txt"}]]),
            ("missing_changed_files", "__omit__", [[{"filename": "a.txt"}]]),
            ("truncated_after_page1", 105, [[{"filename": f"f{i}.txt"} for i in range(100)], []]),
            ("rename_missing_previous", 1, [[{"filename": "b.txt", "status": "renamed"}]]),
        )
        for label, count, pages in cases:
            with self.subTest(case=label):
                mh = _MergePrHarness(self)
                _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/lib/**\n")
                mh.state["pr_changed_files"] = count
                mh.state["files_pages"] = pages
                mh.state["statuses_by_head"] = {
                    mh.head: [
                        _status("88/review", "success", "operator"),
                        _status("88/blind", "success", "operator"),
                    ]
                }
                cp, calls = mh.run("--tier", "normal")
                self.assertEqual(cp.returncode, 9, cp.stdout + cp.stderr)
                self.assertIn("changed_files_incomplete", cp.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

                dg = _DeployGateHarness(self)
                _write_mode_600(dg.gate_state / "high-tier-paths", "scripts/lib/**\n")
                dg.state["pr_changed_files"] = count
                dg.state["files_pages"] = pages
                cp_dm, calls_dm = dg.merge()
                self.assertEqual(cp_dm.returncode, 3)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    # ---- A2: trusted-signers & signer-differs rules ----

    def test_a2_signer_equal_to_merger_refused_everywhere_including_case_insensitive(self):
        for signer_login, merger_login in (("operator", "operator"), ("OPERATOR", "operator"), ("Operator", "oPeRaToR")):
            with self.subTest(signer=signer_login, merger=merger_login):
                # ship
                cli = self._ship()
                _write_mode_600(cli.deploy_root / "state/deploy-main/trusted-signers", "operator\nsigner\n")
                cli.gh_user = {"login": merger_login, "type": "User"}
                cli.head_statuses = {
                    test_ship.HEAD: [
                        _status("88/review", "success", signer_login),
                        _status("88/blind", "success", "signer"),
                    ]
                }
                res_s = cli.invoke()
                self.assertEqual(res_s.returncode, 1)
                self.assertIn("signer_matches_merger", res_s.stderr)
                self.assertEqual(cli.dispatches, [])

                # merge-pr.sh
                mh = _MergePrHarness(self)
                _write_mode_600(mh.gate_state / "trusted-signers", "operator\nsigner\n")
                mh.state["user"] = {"login": merger_login, "type": "User"}
                mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", signer_login)]}
                cp_m, calls_m = mh.run()
                self.assertEqual(cp_m.returncode, 9)
                self.assertIn("signer_matches_merger", cp_m.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

                # deploy gate verify & merge
                dg = _DeployGateHarness(self)
                _write_mode_600(dg.gate_state / "trusted-signers", "operator\nsigner\n")
                dg.state["merged_by"] = {"login": merger_login, "type": "User"}
                dg.state["user"] = {"login": merger_login, "type": "User"}
                dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", signer_login)]}
                self.assertEqual(dg.verify().returncode, 3)
                cp_dm, calls_dm = dg.merge()
                self.assertEqual(cp_dm.returncode, 3)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_a2_signature_by_actor_only_refused_and_listed_signer_different_merger_passes(self):
        # trusted-actors: operator, reviewer; trusted-signers: signer (only)
        # 1. reviewer (only in trusted-actors) is refused at all three places.
        cli = self._ship()
        _write_mode_600(cli.deploy_root / "state/deploy-main/trusted-signers", "signer\n")
        cli.gh_user = {"login": "operator", "type": "User"}
        cli.head_statuses = {
            test_ship.HEAD: [
                _status("88/review", "success", "reviewer"),
                _status("88/blind", "success", "signer"),
            ]
        }
        self.assertEqual(cli.invoke().returncode, 1)
        self.assertEqual(cli.dispatches, [])

        mh = _MergePrHarness(self)
        _write_mode_600(mh.gate_state / "trusted-signers", "signer\n")
        mh.state["user"] = {"login": "operator", "type": "User"}
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "reviewer")]}
        cp_m, calls_m = mh.run()
        self.assertEqual(cp_m.returncode, 9)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "trusted-signers", "signer\n")
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "reviewer")]}
        self.assertEqual(dg.verify().returncode, 3)

        # 2. Listed signer (different case "Signer") with different merger "operator" passes everywhere.
        cli.head_statuses = {
            test_ship.HEAD: [
                _status("88/review", "success", "Signer"),
                _status("88/blind", "success", "SIGNER"),
            ]
        }
        self.assertEqual(cli.success(check_only=True), "would_merge\n")

        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "Signer")]}
        cp_m_ok, calls_m_ok = mh.run()
        self.assertEqual(cp_m_ok.returncode, 0, cp_m_ok.stdout + cp_m_ok.stderr)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_m_ok))

        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "Signer")]}
        self.assertEqual(dg.verify().returncode, 0)
        cp_dm_ok, calls_dm_ok = dg.merge()
        self.assertEqual(cp_dm_ok.returncode, 0, cp_dm_ok.stdout + cp_dm_ok.stderr)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_dm_ok))

    def test_a2_missing_merged_by_or_signed_in_login_refused(self):
        # ship with missing signed-in login
        cli = self._ship()
        _write_mode_600(cli.deploy_root / "state/deploy-main/trusted-signers", "signer\n")
        cli.gh_user = {}
        cli.head_statuses = {
            test_ship.HEAD: [
                _status("88/review", "success", "signer"),
                _status("88/blind", "success", "signer"),
            ]
        }
        res_s = cli.invoke()
        self.assertEqual(res_s.returncode, 1)
        self.assertIn("merger_missing", res_s.stderr)

        # merge-pr.sh with missing login or user API failure
        for label, user_doc, rc in (("empty_dict", {}, 0), ("blank_login", {"login": "   "}, 0), ("api_error", {}, 1)):
            with self.subTest(case=label):
                mh = _MergePrHarness(self)
                _write_mode_600(mh.gate_state / "trusted-signers", "signer\n")
                mh.state["user"] = user_doc
                mh.state["user_rc"] = rc
                mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "signer")]}
                cp, calls = mh.run()
                self.assertEqual(cp.returncode, 9)
                self.assertIn("merger_missing", cp.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

        # deploy gate verify with missing merged_by, merge with missing user
        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "trusted-signers", "signer\n")
        dg.state["merged_by"] = None
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "signer")]}
        self.assertEqual(dg.verify().returncode, 3)
        dg.state["user"] = {}
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 3)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_a2_non_88_configured_context_posted_by_merger_passes_under_trusted_actors(self):
        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "trusted-signers", "signer\n")
        dg.state["merged_by"] = {"login": "operator", "type": "User"}
        dg.state["user"] = {"login": "operator", "type": "User"}
        # workro/review posted by operator (merger, in trusted-actors, NOT in trusted-signers),
        # 88/review posted by signer (in trusted-signers, != operator).
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "signer"),
                _status("workro/review", "success", "operator"),
            ]
        }
        cp_v = dg.verify("--review-context=88/review", "--review-context=workro/review")
        self.assertEqual(cp_v.returncode, 0, cp_v.stdout + cp_v.stderr)
        cp_m, calls_m = dg.merge("--review-context=88/review", "--review-context=workro/review")
        self.assertEqual(cp_m.returncode, 0, cp_m.stdout + cp_m.stderr)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # Still refuses if workro/review is posted by someone not in trusted-actors.
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "signer"),
                _status("workro/review", "success", "signer"),
            ]
        }
        self.assertEqual(dg.verify("--review-context=88/review", "--review-context=workro/review").returncode, 3)

    # ---- A3: No lock-out when optional files absent; present-but-broken optional files refuse ----

    def test_a3_no_lockout_single_account_passes_all_three_and_prints_off_notices(self):
        # Normal tier & high tier with one account (operator) both signing and merging,
        # neither optional file present.
        for tier in ("normal", "high"):
            with self.subTest(tier=tier):
                statuses = [_status("88/review", "success", "operator")]
                if tier == "high":
                    statuses.append(_status("88/blind", "success", "operator"))

                # ship
                cli = self._ship()
                cli.task = cli.evidence(7, test_ship.HEAD, tier)
                cli.gh_user = {"login": "operator", "type": "User"}
                cli.head_statuses = {test_ship.HEAD: statuses}
                res_s = cli.invoke(check_only=True)
                self.assertEqual(res_s.returncode, 0, res_s.stderr)
                self.assertEqual(res_s.stdout, "would_merge\n")
                self.assertIn("trusted-signers absent", res_s.stderr)
                self.assertIn("high-tier-paths absent", res_s.stderr)

                # merge-pr.sh
                mh = _MergePrHarness(self)
                mh.state["user"] = {"login": "operator", "type": "User"}
                mh.state["statuses_by_head"] = {mh.head: statuses}
                cp_m, calls_m = mh.run("--tier", tier)
                self.assertEqual(cp_m.returncode, 0, cp_m.stdout + cp_m.stderr)
                self.assertIn("trusted-signers absent", cp_m.stdout)
                self.assertIn("high-tier-paths absent", cp_m.stdout)
                self.assertIn(f"tier={tier} reason=caller", cp_m.stdout)
                self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_m))

                # deploy gate verify & merge
                dg = _DeployGateHarness(self)
                dg.state["merged_by"] = {"login": "operator", "type": "User"}
                dg.state["user"] = {"login": "operator", "type": "User"}
                dg.state["statuses_by_head"] = {HEAD_A: statuses}
                cp_v = dg.verify()
                self.assertEqual(cp_v.returncode, 0, cp_v.stdout + cp_v.stderr)
                self.assertIn("trusted-signers absent", cp_v.stdout)
                self.assertIn("high-tier-paths absent", cp_v.stdout)
                self.assertIn("tier=normal reason=default", cp_v.stdout)
                cp_dm, calls_dm = dg.merge()
                self.assertEqual(cp_dm.returncode, 0, cp_dm.stdout + cp_dm.stderr)
                self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_a3_present_but_broken_optional_files_refuse_at_all_three(self):
        def make_broken(gate_state: Path, filename: str, kind: str) -> None:
            target = gate_state / filename
            if target.exists() or target.is_symlink():
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            if kind == "empty":
                _write_mode_600(target, "# only comments\n\n")
            elif kind == "bad_mode":
                target.write_text("signer\n" if filename == "trusted-signers" else "scripts/**\n", encoding="utf-8")
                target.chmod(0o644)
            elif kind == "symlink":
                real = gate_state / f".real-{filename}"
                _write_mode_600(real, "signer\n" if filename == "trusted-signers" else "scripts/**\n")
                target.symlink_to(real)
            elif kind == "dangling_symlink":
                target.symlink_to(gate_state / "does-not-exist")
            elif kind == "directory":
                target.mkdir(mode=0o700)
            elif kind == "malformed":
                bad = "bad[bot]\n" if filename == "trusted-signers" else "/abs/path\n"
                _write_mode_600(target, bad)
            elif kind == "bad_utf8":
                target.write_bytes(b"\xff\xfe\xfd")
                target.chmod(0o600)

        for filename in ("trusted-signers", "high-tier-paths"):
            for kind in ("empty", "bad_mode", "symlink", "dangling_symlink", "directory", "malformed", "bad_utf8"):
                with self.subTest(file=filename, kind=kind):
                    # ship
                    cli = self._ship()
                    make_broken(cli.deploy_root / "state/deploy-main", filename, kind)
                    res_s = cli.invoke()
                    self.assertEqual(res_s.returncode, 1)
                    self.assertEqual(cli.dispatches, [])

                    # merge-pr.sh
                    mh = _MergePrHarness(self)
                    make_broken(mh.gate_state, filename, kind)
                    cp_m, calls_m = mh.run()
                    self.assertEqual(cp_m.returncode, 9)
                    self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

                    # deploy gate verify & merge
                    dg = _DeployGateHarness(self)
                    make_broken(dg.gate_state, filename, kind)
                    self.assertEqual(dg.verify().returncode, 3)
                    cp_dm, calls_dm = dg.merge()
                    self.assertEqual(cp_dm.returncode, 3)
                    self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    # ---- Requirement 4 & 5: deploy root resolution & engine never writes 88/* ----

    def test_deploy_root_resolution_sources_and_unset_refusal(self):
        # 1. Unset everywhere -> refuses with named reason saying what to set.
        cli = self._ship()
        cli.deploy_root = None
        res_s = cli.invoke()
        self.assertEqual(res_s.returncode, 1)
        self.assertIn("deploy_root_unset", res_s.stderr)
        self.assertIn("WORKRO_DEPLOY_ROOT", res_s.stderr)
        self.assertEqual(cli.dispatches, [])

        mh = _MergePrHarness(self)
        cp_m, calls_m = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None})
        self.assertEqual(cp_m.returncode, 9)
        self.assertIn("deploy_root_unset", cp_m.stdout)
        self.assertIn("WORKRO_DEPLOY_ROOT", cp_m.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # 2. Resolved via WORKRO_CONFIG_DIR/deploy.json deploy_root.
        (cli.config_dir / "deploy.json").write_text(
            json.dumps({"deploy_root": str(mh.deploy_root)}), encoding="utf-8"
        )
        self.assertEqual(cli.success(check_only=True), "would_merge\n")

        (mh.cfg / "deploy.json").write_text(
            json.dumps({"deploy_root": str(mh.deploy_root)}), encoding="utf-8"
        )
        cp_cfg, calls_cfg = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None})
        self.assertEqual(cp_cfg.returncode, 0, cp_cfg.stdout + cp_cfg.stderr)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_cfg))

        # 3. Resolved via $HOME/.local/state/workro/deploy-root marker (with valid last-deployed).
        (cli.config_dir / "deploy.json").unlink()
        (mh.cfg / "deploy.json").unlink()
        _write_mode_600(mh.gate_state / "last-deployed", HEAD_A + "\n")
        for home_dir in (cli.home_dir, mh.home):
            marker = home_dir / ".local/state/workro/deploy-root"
            _write_mode_600(marker, str(mh.deploy_root) + "\n")
        self.assertEqual(cli.success(check_only=True), "would_merge\n")
        cp_mk, calls_mk = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None})
        self.assertEqual(cp_mk.returncode, 0, cp_mk.stdout + cp_mk.stderr)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in calls_mk))

    def test_ship_passes_tier_argument_and_never_writes_88_status(self):
        for risk, expected_tier in (("normal", "normal"), ("high", "high")):
            with self.subTest(risk=risk):
                cli = self._ship()
                cli.task = cli.evidence(7, test_ship.HEAD, risk)
                if risk == "normal":
                    cli.blind = None
                cli.success()
                self.assertEqual(cli.merge_tiers, [expected_tier])
                self.assertTrue(cli.statuses)
                for st in cli.statuses:
                    self.assertFalse(st["context"].startswith("88/"), st)

    def test_a1_ship_requires_88_review_for_every_tier_and_paths_only_raise_tier(self):
        # Normal tier with no 88/review -> refused before dispatch.
        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, "normal")
        cli.head_statuses = {test_ship.HEAD: []}
        res_n = cli.invoke()
        self.assertEqual(res_n.returncode, 1)
        self.assertIn("review_not_success", res_n.stderr)
        self.assertEqual(cli.dispatches, [])

        # High tier with 88/blind success but missing 88/review -> refused before dispatch.
        cli_h = self._ship()
        cli_h.head_statuses = {test_ship.HEAD: [_status("88/blind", "success", "reviewer")]}
        res_h = cli_h.invoke()
        self.assertEqual(res_h.returncode, 1)
        self.assertIn("review_not_success", res_h.stderr)
        self.assertEqual(cli_h.dispatches, [])

        # Path list can only raise tier: high-tier caller with non-matching changed files stays high.
        mh = _MergePrHarness(self)
        _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/lib/**\n")
        mh.state["pr_changed_files"] = 1
        mh.state["files_pages"] = [[{"filename": "docs/notes.md", "status": "modified"}]]
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp, calls = mh.run("--tier", "high")
        self.assertEqual(cp.returncode, 9)
        self.assertIn("tier=high reason=caller", cp.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

    def test_high_tier_path_pattern_matching_edges(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("_test_deploy_gate_mod", str(DEPLOY_GATE_PY))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        patterns = mod._parse_high_tier_paths(
            "# comment\nscripts/lib/\nsrc/workro/ship.py\n.github/workflows/*.yml\n**/*.sh\n",
            "high-tier-paths",
        )
        self.assertEqual(mod.match_high_tier_path(["scripts/lib/deploy_gate.py"], patterns), "scripts/lib/deploy_gate.py")
        self.assertEqual(mod.match_high_tier_path(["scripts/lib/sub/x.py"], patterns), "scripts/lib/sub/x.py")
        self.assertIsNone(mod.match_high_tier_path(["scripts/library.py"], patterns))
        self.assertIsNone(mod.match_high_tier_path(["scripts/lib"], patterns))
        self.assertEqual(mod.match_high_tier_path(["src/workro/ship.py"], patterns), "src/workro/ship.py")
        self.assertIsNone(mod.match_high_tier_path(["src/workro/ship.py.bak"], patterns))
        self.assertEqual(
            mod.match_high_tier_path([".github/workflows/merge-gate.yml"], patterns),
            ".github/workflows/merge-gate.yml",
        )
        self.assertEqual(mod.match_high_tier_path(["deploy.sh"], patterns), "deploy.sh")
        self.assertEqual(mod.match_high_tier_path(["a/b/c.sh"], patterns), "a/b/c.sh")

        # Bare suffix pattern matches root-level files only; ** spans directories; trailing / is dir-only.
        bare = mod._parse_high_tier_paths("*.sh\n", "high-tier-paths")
        self.assertEqual(mod.match_high_tier_path(["deploy.sh"], bare), "deploy.sh")
        self.assertIsNone(mod.match_high_tier_path(["scripts/deploy-main.sh"], bare))

        plain_dir = mod._parse_high_tier_paths("scripts/lib\n", "high-tier-paths")
        self.assertEqual(mod.match_high_tier_path(["scripts/lib"], plain_dir), "scripts/lib")
        self.assertEqual(mod.match_high_tier_path(["scripts/lib/deploy_gate.py"], plain_dir), "scripts/lib/deploy_gate.py")
        self.assertIsNone(mod.match_high_tier_path(["scripts/library.py"], plain_dir))

        any_subdir = mod._parse_high_tier_paths("**/\n", "high-tier-paths")
        self.assertIsNone(mod.match_high_tier_path(["root.txt"], any_subdir))
        self.assertEqual(mod.match_high_tier_path(["dir/file.txt"], any_subdir), "dir/file.txt")

    # ---- Round 2 findings (F1-F10, F12, F15) ----

    def _load_gate_module(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("_test_deploy_gate_r2", str(DEPLOY_GATE_PY))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_f1_shallow_clone_unavailable_parent_refuses_and_true_root_allowed(self):
        # 1. Shallow clone whose merged commit deletes a protected file and whose parent is absent.
        dg = _DeployGateHarness(self)
        (dg.src / "scripts" / "lib").mkdir(parents=True)
        (dg.src / "scripts/lib/protected.py").write_text("keep\n", encoding="utf-8")
        dg.commit_all("add protected")
        (dg.src / "scripts/lib/protected.py").unlink()
        (dg.src / "README.md").write_text("updated\n", encoding="utf-8")
        tip = dg.commit_all("delete protected")

        shallow_dir = dg.root / "shallow"
        git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(dg.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        }
        subprocess.run(
            [test_ops_scripts.REAL_GIT, "clone", "-q", "--depth", "1", f"file://{dg.src}", str(shallow_dir)],
            env=git_env,
            check=True,
        )
        # First deployment: remove last-deployed so cmd_verify checks `tip` directly.
        (dg.gate_state / "last-deployed").unlink()
        _write_mode_600(dg.gate_state / "high-tier-paths", "scripts/lib/**\n")
        dg.src = shallow_dir
        dg.target_commit = tip
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp = dg.verify()
        self.assertEqual(cp.returncode, 3, cp.stdout + cp.stderr)
        self.assertIn("commit_parent_unavailable", cp.stderr)

        # 2. A true root commit (no recorded parent) still uses the root diff cleanly.
        dg_root = _DeployGateHarness(self)
        true_root = dg_root.root / "true-root"
        true_root.mkdir()
        dg_root.src = true_root
        dg_root._git("init", "-q", "-b", "main")
        (true_root / "scripts" / "lib").mkdir(parents=True)
        (true_root / "scripts/lib/protected.py").write_text("root\n", encoding="utf-8")
        root_sha = dg_root.commit_all("true root")
        (dg_root.gate_state / "last-deployed").unlink()
        _write_mode_600(dg_root.gate_state / "high-tier-paths", "scripts/lib/**\n")
        dg_root.target_commit = root_sha
        dg_root.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp_root_refuse = dg_root.verify()
        self.assertEqual(cp_root_refuse.returncode, 3, cp_root_refuse.stdout + cp_root_refuse.stderr)
        self.assertIn("tier=high reason=path:scripts/lib/protected.py", cp_root_refuse.stdout)
        dg_root.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_root_ok = dg_root.verify()
        self.assertEqual(cp_root_ok.returncode, 0, cp_root_ok.stdout + cp_root_ok.stderr)

    def test_f2_resolve_deploy_root_matches_engine_pin_with_symlink_parent(self):
        from workro import engine_pin, policy

        mod = self._load_gate_module()
        td = tempfile.TemporaryDirectory(prefix="workro-f2-")
        self.addCleanup(td.cleanup)
        base = Path(os.path.realpath(td.name))

        root_a = base / "root-a"
        root_b = base / "root-b"
        root_a.mkdir(mode=0o700)
        root_b.mkdir(mode=0o700)
        _write_mode_600(root_a / "state/deploy-main/trusted-actors", "operator\nreviewer\n")
        _write_mode_600(root_b / "state/deploy-main/trusted-actors", "operator\nreviewer\n")
        _write_mode_600(root_b / "state/deploy-main/trusted-signers", "signer\n")

        dir_a = base / "dir-a"
        dir_b = base / "dir-b"
        sub_b = dir_b / "sub"
        dir_a.mkdir()
        sub_b.mkdir(parents=True)
        (dir_a / "deploy.json").write_text(json.dumps({"deploy_root": str(root_a)}), encoding="utf-8")
        (dir_b / "deploy.json").write_text(json.dumps({"deploy_root": str(root_b)}), encoding="utf-8")
        (dir_a / "link").symlink_to(sub_b, target_is_directory=True)

        cfg_with_parent = f"{dir_a}/link/.."
        env = {"HOME": str(base / "home"), "WORKRO_CONFIG_DIR": cfg_with_parent}
        ep_root, ep_src = engine_pin.resolve_deploy_root(policy.resolve_config_dir(env=env), env)
        self.assertEqual(ep_src, "deploy.json")
        self.assertEqual(ep_root, root_b)

        resolved = mod.resolve_deploy_root(env)
        self.assertEqual(resolved, str(ep_root))

        # End-to-end at merge-pr.sh: must pick root_b (with trusted-signers=signer), refusing operator self-sign.
        mh = _MergePrHarness(self)
        (dir_a / "denylist.txt").write_text("# empty\n", encoding="utf-8")
        (dir_b / "denylist.txt").write_text("# empty\n", encoding="utf-8")
        mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "operator")]}
        cp_m, calls_m = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None, "WORKRO_CONFIG_DIR": cfg_with_parent})
        self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
        self.assertIn("signature_untrusted", cp_m.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # End-to-end at ship: must pick root_b (with trusted-signers=signer), refusing reviewer (actors-only).
        cli = self._ship()
        cli.deploy_root = None
        cli.env_overrides = {"WORKRO_CONFIG_DIR": cfg_with_parent}
        res_s = cli.invoke()
        self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
        self.assertIn("signature_untrusted", res_s.stderr)
        self.assertEqual(cli.dispatches, [])

    def test_f3_changed_files_completeness_checked_every_tier_with_or_without_high_tier_paths(self):
        for with_paths in (False, True):
            for tier in ("normal", "high"):
                with self.subTest(with_paths=with_paths, tier=tier):
                    statuses = [_status("88/review", "success", "reviewer")]
                    if tier == "high":
                        statuses.append(_status("88/blind", "success", "reviewer"))

                    # ship
                    cli = self._ship()
                    cli.task = cli.evidence(7, test_ship.HEAD, tier)
                    if with_paths:
                        _write_mode_600(cli.deploy_root / "state/deploy-main/high-tier-paths", "scripts/lib/**\n")
                    cli.head_statuses = {test_ship.HEAD: statuses}
                    cli.pr_files = {7: (2, [[{"filename": "src/item.py", "status": "modified"}]])}
                    res_s = cli.invoke()
                    self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
                    self.assertIn("changed_files_incomplete", res_s.stderr)
                    self.assertEqual(cli.dispatches, [])

                    # merge-pr.sh
                    mh = _MergePrHarness(self)
                    if with_paths:
                        _write_mode_600(mh.gate_state / "high-tier-paths", "scripts/lib/**\n")
                    mh.state["pr_changed_files"] = 2
                    mh.state["files_pages"] = [[{"filename": "feature.txt", "status": "added"}]]
                    mh.state["statuses_by_head"] = {mh.head: statuses}
                    cp_m, calls_m = mh.run("--tier", tier)
                    self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
                    self.assertIn("changed_files_incomplete", cp_m.stdout)
                    self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # deploy_gate merge with high-tier-paths absent also checks completeness.
        dg = _DeployGateHarness(self)
        dg.state["pr_changed_files"] = 2
        dg.state["files_pages"] = [[{"filename": "normal.txt", "status": "added"}]]
        cp_dm, calls_dm = dg.merge()
        self.assertEqual(cp_dm.returncode, 3, cp_dm.stdout + cp_dm.stderr)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_dm))

    def test_f4_overlapping_files_api_pages_duplicate_row_refused(self):
        page1 = [{"filename": f"docs/f{i:03d}.md", "status": "modified"} for i in range(100)]
        # Page 2 repeats docs/f099.md instead of providing a 101st distinct file.
        page2_dup = [{"filename": "docs/f099.md", "status": "modified"}]

        mh = _MergePrHarness(self)
        mh.state["pr_changed_files"] = 101
        mh.state["files_pages"] = [page1, page2_dup]
        mh.state["statuses_by_head"] = {
            mh.head: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_m, calls_m = mh.run("--tier", "normal")
        self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
        self.assertIn("changed_files_incomplete", cp_m.stdout)
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

        # Single-page duplicate with matching raw count also refused at ship.
        cli = self._ship()
        cli.task = cli.evidence(7, test_ship.HEAD, "normal")
        cli.head_statuses = {test_ship.HEAD: [_status("88/review", "success", "reviewer")]}
        cli.pr_files = {
            7: (
                2,
                [
                    [
                        {"filename": "src/item.py", "status": "modified"},
                        {"filename": "src/item.py", "status": "modified"},
                    ]
                ],
            )
        }
        res_s = cli.invoke()
        self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
        self.assertIn("changed_files_incomplete", res_s.stderr)
        self.assertEqual(cli.dispatches, [])

    def test_f5_git_commit_changed_files_ignores_local_diff_config(self):
        dg = _DeployGateHarness(self)
        sub_sha_1 = "1" * 40
        sub_sha_2 = "2" * 40
        dg._git("update-index", "--add", "--cacheinfo", f"160000,{sub_sha_1},vendor/sub")
        dg._git("commit", "-q", "-m", "add submodule gitlink")
        dg.base_commit = dg._git("rev-parse", "HEAD")
        _write_mode_600(dg.gate_state / "last-deployed", dg.base_commit + "\n")

        dg._git("update-index", "--add", "--cacheinfo", f"160000,{sub_sha_2},vendor/sub")
        dg._git("commit", "-q", "-m", "update submodule pointer")
        dg.target_commit = dg._git("rev-parse", "HEAD")

        # Configure hostile/misleading diff settings in repo config.
        ext_diff = dg.root / "bad-ext-diff.sh"
        ext_diff.write_text("#!/bin/sh\necho bad-ext-diff >&2\nexit 1\n", encoding="utf-8")
        ext_diff.chmod(0o700)
        dg._git("config", "diff.ignoreSubmodules", "all")
        dg._git("config", "submodule.sub.ignore", "all")
        dg._git("config", "diff.renames", "copies")
        dg._git("config", "diff.external", str(ext_diff))
        dg._git("config", "diff.relative", "true")

        _write_mode_600(dg.gate_state / "high-tier-paths", "vendor/**\n")
        dg.state["statuses_by_head"] = {HEAD_A: [_status("88/review", "success", "operator")]}
        cp = dg.verify()
        self.assertEqual(cp.returncode, 3, cp.stdout + cp.stderr)
        self.assertIn("tier=high reason=path:vendor/sub", cp.stdout)

        # With valid 88/blind, verify succeeds despite diff.external=/bad-ext-diff.
        dg.state["statuses_by_head"] = {
            HEAD_A: [
                _status("88/review", "success", "operator"),
                _status("88/blind", "success", "operator"),
            ]
        }
        cp_ok = dg.verify()
        self.assertEqual(cp_ok.returncode, 0, cp_ok.stdout + cp_ok.stderr)
        self.assertIn("tier=high reason=path:vendor/sub", cp_ok.stdout)

    def test_f6_merger_checked_against_trusted_actors_without_trusted_signers(self):
        bad_mergers = (
            ("unlisted_user", {"login": "stranger", "type": "User"}, "merger_untrusted"),
            ("bot_type", {"login": "operator", "type": "Bot"}, "merger_untrusted"),
            ("bot_login", {"login": "operator[bot]", "type": "User"}, "merger_untrusted"),
            ("missing_login", {}, "merger_missing"),
        )
        for label, user_doc, expected_code in bad_mergers:
            with self.subTest(case=label):
                # ship without trusted-signers
                cli = self._ship()
                cli.gh_user = user_doc
                cli.head_statuses = {
                    test_ship.HEAD: [
                        _status("88/review", "success", "reviewer"),
                        _status("88/blind", "success", "reviewer"),
                    ]
                }
                res_s = cli.invoke()
                self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
                self.assertIn(expected_code, res_s.stderr)
                self.assertEqual(cli.dispatches, [])

                # merge-pr.sh without trusted-signers
                mh = _MergePrHarness(self)
                mh.state["user"] = user_doc
                mh.state["statuses_by_head"] = {mh.head: [_status("88/review", "success", "reviewer")]}
                cp_m, calls_m = mh.run("--tier", "normal")
                self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
                self.assertIn(expected_code, cp_m.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

    def test_f7_trusted_signers_checks_every_88_status_even_unconfigured(self):
        # 1. Deploy gate configured with non-88 context workro/review only; head also has 88/review
        # posted by merger (operator) or by actors-only (reviewer) -> must refuse.
        for label, bad_creator, expected_code in (
            ("merger_posted_unconfigured_88_review", "operator", "signer_matches_merger"),
            ("actors_only_posted_unconfigured_88_review", "reviewer", "signature_untrusted"),
        ):
            with self.subTest(case=label):
                dg = _DeployGateHarness(self)
                _write_mode_600(dg.gate_state / "trusted-signers", "signer\noperator\n" if bad_creator == "operator" else "signer\n")
                dg.state["merged_by"] = {"login": "operator", "type": "User"}
                dg.state["user"] = {"login": "operator", "type": "User"}
                dg.state["statuses_by_head"] = {
                    HEAD_A: [
                        _status("workro/review", "success", "operator"),
                        _status("88/review", "success", bad_creator),
                    ]
                }
                cp_v = dg.verify("--review-context=workro/review")
                self.assertEqual(cp_v.returncode, 3, cp_v.stdout + cp_v.stderr)
                cp_m, calls_m = dg.merge("--review-context=workro/review")
                self.assertEqual(cp_m.returncode, 3, cp_m.stdout + cp_m.stderr)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

                # Extra unconfigured 88/custom at ship and merge-pr.sh also refused.
                cli = self._ship()
                _write_mode_600(
                    cli.deploy_root / "state/deploy-main/trusted-signers",
                    "signer\noperator\n" if bad_creator == "operator" else "signer\n",
                )
                cli.gh_user = {"login": "operator", "type": "User"}
                cli.head_statuses = {
                    test_ship.HEAD: [
                        _status("88/review", "success", "signer"),
                        _status("88/blind", "success", "signer"),
                        _status("88/custom", "success", bad_creator),
                    ]
                }
                res_s = cli.invoke()
                self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
                self.assertIn(expected_code, res_s.stderr)
                self.assertEqual(cli.dispatches, [])

                mh = _MergePrHarness(self)
                _write_mode_600(
                    mh.gate_state / "trusted-signers",
                    "signer\noperator\n" if bad_creator == "operator" else "signer\n",
                )
                mh.state["user"] = {"login": "operator", "type": "User"}
                mh.state["statuses_by_head"] = {
                    mh.head: [
                        _status("88/review", "success", "signer"),
                        _status("88/custom", "success", bad_creator),
                    ]
                }
                cp_mp, calls_mp = mh.run("--tier", "normal")
                self.assertEqual(cp_mp.returncode, 9, cp_mp.stdout + cp_mp.stderr)
                self.assertIn(expected_code, cp_mp.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_mp))

        # Positive control: unconfigured 88/custom posted by listed signer != merger passes.
        dg_ok = _DeployGateHarness(self)
        _write_mode_600(dg_ok.gate_state / "trusted-signers", "signer\n")
        dg_ok.state["merged_by"] = {"login": "operator", "type": "User"}
        dg_ok.state["statuses_by_head"] = {
            HEAD_A: [
                _status("workro/review", "success", "operator"),
                _status("88/custom", "success", "signer"),
            ]
        }
        self.assertEqual(dg_ok.verify("--review-context=workro/review").returncode, 0)

    def test_f8_cmd_verify_checks_policy_files_when_no_new_commits(self):
        dg = _DeployGateHarness(self)
        # Set cursor equal to target -> zero new commits.
        _write_mode_600(dg.gate_state / "last-deployed", dg.target_commit + "\n")
        bad_signers = dg.gate_state / "trusted-signers"
        bad_signers.write_text("signer\n", encoding="utf-8")
        bad_signers.chmod(0o644)
        cp = dg.verify()
        self.assertEqual(cp.returncode, 3, cp.stdout + cp.stderr)

        # Also broken high-tier-paths with zero new commits refuses.
        bad_signers.unlink()
        _write_mode_600(dg.gate_state / "high-tier-paths", "/abs/not-allowed\n")
        cp2 = dg.verify()
        self.assertEqual(cp2.returncode, 3, cp2.stdout + cp2.stderr)

        # Removing broken optional files -> zero new commits succeeds and prints rule-off notices.
        (dg.gate_state / "high-tier-paths").unlink()
        cp3 = dg.verify()
        self.assertEqual(cp3.returncode, 0, cp3.stdout + cp3.stderr)
        self.assertIn("trusted-signers absent", cp3.stdout)
        self.assertIn("high-tier-paths absent", cp3.stdout)

    def test_f9_deploy_main_prints_tier_reason_and_rule_off_lines_on_success_and_refusal(self):
        gate = test_deploy_gate.DeployGateTest()
        self.addCleanup(gate.doCleanups)
        gate.setUp()
        gate.install()

        ok = gate.deploy()
        self.assertIn("trusted-signers absent", ok.stdout)
        self.assertIn("high-tier-paths absent", ok.stdout)
        self.assertIn("PR #7 tier=normal reason=default", ok.stdout)
        self.assertIn("deploy-main: apply rc=0", ok.stdout)
        self.assertIn("deploy-main: drift rc=0", ok.stdout)
        self.assertEqual(ok.stderr, "")

        # On refusal, stderr shows the rule-off line, tier, and reason.
        _write_mode_600(gate.dest / "state/deploy-main/high-tier-paths", "src/**\n")
        (gate.src / "src/sample").write_text("changed\n", encoding="utf-8")
        gate.commit()
        refused = gate.deploy(expected=3)
        self.assertIn("trusted-signers absent", refused.stderr)
        self.assertIn("PR #7 tier=high reason=path:src/sample", refused.stderr)

    def test_f10_unreadable_or_directory_deploy_json_gives_named_refusal_with_guidance(self):
        for kind in ("directory", "symlink", "bad_json"):
            with self.subTest(kind=kind):
                # ship
                cli = self._ship()
                cli.deploy_root = None
                cfg_json = cli.config_dir / "deploy.json"
                if kind == "directory":
                    cfg_json.mkdir()
                elif kind == "symlink":
                    target = cli.config_dir / "real.json"
                    target.write_text("{}", encoding="utf-8")
                    cfg_json.symlink_to(target)
                else:
                    cfg_json.write_text("{not json", encoding="utf-8")
                res_s = cli.invoke()
                self.assertEqual(res_s.returncode, 1, res_s.stdout + res_s.stderr)
                self.assertIn("deploy_config_invalid", res_s.stderr)
                self.assertIn("WORKRO_DEPLOY_ROOT", res_s.stderr)
                self.assertIn("deploy_root", res_s.stderr)
                self.assertEqual(cli.dispatches, [])

                # merge-pr.sh
                mh = _MergePrHarness(self)
                m_json = mh.cfg / "deploy.json"
                if kind == "directory":
                    m_json.mkdir()
                elif kind == "symlink":
                    target = mh.cfg / "real.json"
                    target.write_text("{}", encoding="utf-8")
                    m_json.symlink_to(target)
                else:
                    m_json.write_text("{not json", encoding="utf-8")
                cp_m, calls_m = mh.run(env_overrides={"WORKRO_DEPLOY_ROOT": None})
                self.assertEqual(cp_m.returncode, 9, cp_m.stdout + cp_m.stderr)
                self.assertIn("deploy_config_invalid", cp_m.stdout)
                self.assertIn("WORKRO_DEPLOY_ROOT", cp_m.stdout)
                self.assertIn("deploy_root", cp_m.stdout)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls_m))

    def test_f12_high_tier_paths_malformed_character_ranges_refused(self):
        mod = self._load_gate_module()
        malformed = (
            "src/[z-a].py",
            "src/[9-0].py",
            "src/[!z-a].py",
            "src/[a-z-0].py",
            "src/[a--].py",
            "src/[--a].py",
            "src/[[:alpha:]].py",
        )
        for pat in malformed:
            with self.subTest(pattern=pat):
                with self.assertRaises(mod.SignatureCheckError) as cm:
                    mod._parse_high_tier_paths(pat + "\n", "high-tier-paths")
                self.assertEqual(cm.exception.code, "high_tier_paths_invalid")

        # End-to-end refusal with descending range at deploy gate verify.
        dg = _DeployGateHarness(self)
        _write_mode_600(dg.gate_state / "high-tier-paths", "src/[z-a].py\n")
        self.assertEqual(dg.verify().returncode, 3)

        # Positive control: valid character ranges parse and match.
        valid = mod._parse_high_tier_paths("src/[a-z0-9].py\nsrc/[!0-9].py\nsrc/[-a].py\nsrc/[a-].py\n", "high-tier-paths")
        self.assertEqual(mod.match_high_tier_path(["src/k.py"], valid), "src/k.py")
        self.assertEqual(mod.match_high_tier_path(["src/7.py"], valid), "src/7.py")
        self.assertEqual(mod.match_high_tier_path(["src/-.py"], valid), "src/-.py")

    def test_f15_merge_pr_empty_or_repeated_tier_refused(self):
        bad_flag_lists = (
            ("--tier", ""),
            ("--tier=",),
            ("--tier", "", "--tier", "high"),
            ("--tier", "high", "--tier", ""),
            ("--tier=", "--tier=high"),
            ("--tier=high", "--tier="),
            ("--tier", "normal", "--tier", "high"),
        )
        for flags in bad_flag_lists:
            with self.subTest(flags=flags):
                mh = _MergePrHarness(self)
                cp, calls = mh.run(*flags)
                self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))


if __name__ == "__main__":
    unittest.main()
