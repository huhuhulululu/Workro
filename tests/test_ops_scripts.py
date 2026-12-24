"""Smoke tests for scripts/ops/* using local fakes and temporary git repos only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
OPS_DIR = REPO_ROOT / "scripts" / "ops"
MERGE_PR = OPS_DIR / "merge-pr.sh"
LOAD_GATE = OPS_DIR / "load-gate.sh"
PREMISE_SCAN = OPS_DIR / "premise-scan.py"
SUITE2 = OPS_DIR / "suite2.sh"
LAUNCH_GUARD = OPS_DIR / "launch-guard.sh"
LAUNCH_WAIT = OPS_DIR / "launch-wait.sh"

SYNTH_REPO = "example-org/demo"
SYNTH_HOST = "ops-suite.invalid"
SYNTH_DENY_MARKER = "synth-deny-marker-alpha"
REAL_GIT = shutil.which("git") or "git"


def _git_env(home: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }


def _git(cwd: Path, *args: str, home: Path) -> str:
    cp = subprocess.run(
        [REAL_GIT, "-C", str(cwd), *args],
        env=_git_env(home),
        capture_output=True,
        text=True,
        check=True,
    )
    return cp.stdout.strip()


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o700)


class OpsScriptsSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-ops-test-")
        self.root = Path(os.path.realpath(self._td.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_bin = self.root / "fake-bin"
        self.fake_bin.mkdir()

    def tearDown(self) -> None:
        self._td.cleanup()

    def _base_env(self, **extra: str) -> dict:
        env = {
            "PATH": str(self.fake_bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        env.update(extra)
        return env

    def _make_origin_and_clone(self) -> tuple:
        origin = self.root / "origin.git"
        origin.mkdir()
        _git(origin, "init", "-q", "--bare", "-b", "main", home=self.home)
        _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=self.home)

        seed = self.root / "seed"
        seed.mkdir()
        _git(seed, "init", "-q", "-b", "main", home=self.home)
        (seed / "README.md").write_text("demo\n", encoding="utf-8")
        (seed / "scripts").mkdir()
        (seed / "scripts" / "leak_scan.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "base", home=self.home)
        base_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "remote", "add", "origin", str(origin), home=self.home)
        _git(seed, "push", "-q", "origin", "main", home=self.home)

        _git(seed, "checkout", "-q", "-b", "workro/feature", home=self.home)
        (seed / "feature.txt").write_text("feature change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "feature", home=self.home)
        head_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/feature", home=self.home)

        clone = self.root / "engine"
        _git(self.root, "clone", "-q", str(origin), str(clone), home=self.home)
        return origin, clone, base_sha, head_sha

    def _merge_fixture(self) -> tuple:
        origin, engine, _, head_sha = self._make_origin_and_clone()
        _git(engine, "fetch", "-q", "origin", "main", head_sha, home=self.home)
        merge_tree = _git(engine, "merge-tree", "--write-tree", "origin/main", head_sha, home=self.home).splitlines()[0]

        calls_log = self.root / "gh-calls.jsonl"
        calls_log.write_text("", encoding="utf-8")

        fake_gh = self.fake_bin / "gh"
        _write_executable(
            fake_gh,
            f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_GH_ENV_LOG"):
    with open(os.environ["FAKE_GH_ENV_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"argv": args, "gh_host": os.environ.get("GH_HOST")}}) + "\\n")

if args[:2] == ["pr", "merge"]:
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    resolved = os.environ.get("FAKE_THREADS_RESOLVED", "yes") == "yes"
    print(json.dumps({{
        "data": {{
            "repository": {{
                "pullRequest": {{
                    "reviewThreads": {{
                        "totalCount": 1,
                        "nodes": [{{"isResolved": resolved}}],
                    }}
                }}
            }}
        }}
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "user":
    print(os.environ.get("FAKE_USER_JSON", json.dumps({{"login": "operator", "type": "User"}})))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/pulls/42/commits":
    print(os.environ.get("FAKE_PR_COMMITS_JSON", json.dumps([{{"commit": {{"message": "feature"}}}}])))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/pulls/42":
    print(json.dumps({{
        "number": 42,
        "state": "open",
        "merged": False,
        "title": os.environ.get("FAKE_PR_TITLE", "synthetic pr title"),
        "body": os.environ.get("FAKE_PR_BODY", "synthetic pr body"),
        "base": {{"ref": "main", "repo": {{"full_name": os.environ["WORKRO_OPS_REPO"]}}}},
        "head": {{"sha": os.environ["FAKE_PR_HEAD"]}},
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/commits/" + os.environ["FAKE_PR_HEAD"].lower() + "/statuses?per_page=100":
    print(os.environ.get("FAKE_STATUSES_JSON", json.dumps([{{"context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}])))
    sys.exit(0)
sys.stderr.write("unexpected gh invocation: " + repr(args) + "\\n")
sys.exit(1)
""",
        )

        cfg = self._workro_config_dir(denylist_body="# empty denylist for tests\n")
        deploy_root = self._make_deploy_root()
        env = self._base_env(
            WORKRO_OPS_REPO=SYNTH_REPO,
            WORKRO_OPS_ENGINE=str(engine),
            WORKRO_CONFIG_DIR=str(cfg),
            WORKRO_DEPLOY_ROOT=str(deploy_root),
            FAKE_GH_CALLS=str(calls_log),
            FAKE_ORIGIN=str(origin),
            FAKE_PR_HEAD=head_sha,
            FAKE_REAL_GIT=REAL_GIT,
            FAKE_THREADS_RESOLVED="yes",
        )
        return env, calls_log, head_sha, merge_tree

    def _make_deploy_root(self, name: str = "deploy-root") -> Path:
        droot = self.root / name
        state_dir = droot / "state" / "deploy-main"
        state_dir.mkdir(parents=True, exist_ok=True)
        actors = state_dir / "trusted-actors"
        actors.write_text("operator\nreviewer\n", encoding="utf-8")
        actors.chmod(0o600)
        return droot

    def _workro_config_dir(self, *, denylist_body: str | None = "__missing__", name: str = "workro-config") -> Path:
        cfg = self.root / name
        cfg.mkdir(parents=True, exist_ok=True)
        deny_path = cfg / "denylist.txt"
        if denylist_body == "__missing__":
            if deny_path.exists():
                deny_path.unlink()
        else:
            deny_path.write_text(denylist_body or "", encoding="utf-8")
        return cfg

    def _install_suite_fakes(self) -> None:
        remote_bin = self.root / "remote-bin"
        remote_bin.mkdir()
        _write_executable(
            remote_bin / "timeout",
            "#!/usr/bin/env bash\nshift\nexec \"$@\"\n",
        )
        _write_executable(
            remote_bin / "uv",
            f"""#!{sys.executable}
import sys
args = sys.argv[1:]
if "tests/test_workro_run.py" in args:
    print("3 passed in 0.12s")
else:
    print("18 passed in 0.45s")
""",
        )

        fake_ssh = self.fake_bin / "ssh"
        _write_executable(
            fake_ssh,
            f"""#!{sys.executable}
import os
import subprocess
import sys

args = sys.argv[1:]
if os.environ["WORKRO_OPS_HOST"] not in args:
    sys.stderr.write("missing host\\n")
    sys.exit(2)
remote_cmd = args[-1]
if "/proc/loadavg" in remote_cmd:
    with open(os.environ["FAKE_SSH_LOG"], "a", encoding="utf-8") as fh:
        fh.write("LOAD_CMD: " + remote_cmd + "\\n")
    print(os.environ.get("FAKE_LOAD", "0.40"))
    print("0")
    print("0")
    sys.exit(0)
if remote_cmd == "bash -s":
    script = sys.stdin.read()
    with open(os.environ["FAKE_SSH_LOG"], "a", encoding="utf-8") as fh:
        fh.write("SUITE_SCRIPT:\\n" + script + "\\n")
    env = os.environ.copy()
    env["PATH"] = os.environ["FAKE_REMOTE_BIN"] + os.pathsep + env["PATH"]
    cp = subprocess.run(["bash", "-s"], input=script, env=env, text=True, cwd=os.environ.get("FAKE_REMOTE_CWD") or None)
    sys.exit(cp.returncode)
sys.stderr.write("unexpected ssh command: " + remote_cmd + "\\n")
sys.exit(1)
""",
        )

    def test_o1_merge_pr_gate_record_and_match_head(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()

        bad_tree = self.root / "bad-tree.gate"
        bad_tree.write_text(
            "\n".join([
                "0" * 40,
                "suite_jobs=2",
                "10 passed in 1.00s",
                "2 passed in 0.20s",
                "leak=0",
                "suite_seconds=5",
            ]) + "\n",
            encoding="utf-8",
        )
        res_bad_tree = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(bad_tree)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_bad_tree.returncode, 9, res_bad_tree.stdout + res_bad_tree.stderr)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        no_leak = self.root / "no-leak.gate"
        no_leak.write_text(
            "\n".join([
                merge_tree,
                "suite_jobs=2",
                "10 passed in 1.00s",
                "2 passed in 0.20s",
                "suite_seconds=5",
            ]) + "\n",
            encoding="utf-8",
        )
        res_no_leak = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(no_leak)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_no_leak.returncode, 9, res_no_leak.stdout + res_no_leak.stderr)
        self.assertIn("leak=0 missing", res_no_leak.stdout)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        valid_gate = self.root / "valid.gate"
        valid_body = "\n".join([
            merge_tree,
            "suite_jobs=2",
            "10 passed in 1.00s",
            "2 passed in 0.20s",
            "leak=0",
            "suite_seconds=5",
        ]) + "\n"
        valid_gate.write_text(valid_body, encoding="utf-8")

        # Leading blank line makes line 1 differ from the merge tree -> exit 9.
        blank_first = self.root / "blank-first.gate"
        blank_first.write_text("\n" + valid_body, encoding="utf-8")
        res_blank = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(blank_first)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_blank.returncode, 9, res_blank.stdout + res_blank.stderr)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        # Lowercase conflict line refuses with exit 9.
        lower_conflict = self.root / "lower-conflict.gate"
        lower_conflict.write_text(valid_body + "conflict\n", encoding="utf-8")
        res_conflict = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(lower_conflict)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_conflict.returncode, 9, res_conflict.stdout + res_conflict.stderr)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        # Unresolved review thread refuses with exit 9 and does not merge.
        env_unresolved = dict(env, FAKE_THREADS_RESOLVED="no")
        res_unresolved = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(valid_gate)],
            env=env_unresolved,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_unresolved.returncode, 9, res_unresolved.stdout + res_unresolved.stderr)
        prior_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in prior_calls))

        # Head mismatch refuses with exit 9 and does not merge.
        calls_log.write_text("", encoding="utf-8")
        mismatch_head = ("0" if head_sha[0] != "0" else "1") + head_sha[1:]
        env_head_mismatch = dict(env, FAKE_PR_HEAD=mismatch_head)
        res_head = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(valid_gate)],
            env=env_head_mismatch,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_head.returncode, 9, res_head.stdout + res_head.stderr)
        head_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in head_calls))

        # Valid gate record + matching head + resolved threads merges with --match-head-commit.
        calls_log.write_text("", encoding="utf-8")
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(valid_gate)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        merge_calls = [call for call in calls if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merge_calls), 1, calls)
        self.assertIn("--match-head-commit", merge_calls[0])
        idx = merge_calls[0].index("--match-head-commit")
        self.assertEqual(merge_calls[0][idx + 1], head_sha)

    def test_o7_merge_pr_pins_verified_host_for_every_gh_call(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        env_log = self.root / "gh-env.jsonl"
        env = dict(env, GH_HOST="alt-gh.invalid", FAKE_GH_ENV_LOG=str(env_log))
        gate = self.root / "o7.gate"
        gate.write_text(
            "\n".join([merge_tree, "suite_jobs=2", "10 passed in 1.00s", "2 passed in 0.20s", "leak=0", "suite_seconds=5"])
            + "\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(gate)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        records = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(records), 3, records)
        for rec in records:
            with self.subTest(argv=rec["argv"]):
                self.assertEqual(rec["gh_host"], "github.com")
                self.assertNotIn("alt-gh.invalid", " ".join(rec["argv"]))
        api_calls = [rec["argv"] for rec in records if rec["argv"][:1] == ["api"]]
        self.assertTrue(api_calls)
        for argv in api_calls:
            idx = argv.index("--hostname")
            self.assertEqual(argv[idx + 1], "github.com")
        merges = [rec["argv"] for rec in records if rec["argv"][:2] == ["pr", "merge"]]
        self.assertEqual(len(merges), 1, records)
        merge_argv = merges[0]
        self.assertEqual(merge_argv[merge_argv.index("-R") + 1], "github.com/" + SYNTH_REPO)
        self.assertEqual(merge_argv[merge_argv.index("--match-head-commit") + 1], head_sha)

    def test_o2_load_gate_refuse_and_ok(self) -> None:
        wt_dir = self.root / "remote-worktrees"
        ssh_log = self.root / "load-gate-ssh.log"
        fake_ssh = self.fake_bin / "ssh"
        _write_executable(
            fake_ssh,
            f"""#!{sys.executable}
import os
import sys

if os.environ["WORKRO_OPS_HOST"] not in sys.argv:
    sys.stderr.write("missing expected host\\n")
    sys.exit(2)
with open(os.environ["FAKE_SSH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(sys.argv[-1] + "\\n")
print(os.environ["FAKE_LOAD"])
print(os.environ.get("FAKE_GATES", "0"))
print(os.environ.get("FAKE_WRITERS", "0"))
""",
        )

        high = subprocess.run(
            ["bash", str(LOAD_GATE), "3", "writer"],
            env=self._base_env(
                WORKRO_OPS_HOST=SYNTH_HOST,
                WORKRO_OPS_WORKTREE_DIR=str(wt_dir),
                FAKE_SSH_LOG=str(ssh_log),
                FAKE_LOAD="4.50",
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(high.returncode, 7, high.stdout + high.stderr)
        self.assertIn("refusing", high.stdout)

        low = subprocess.run(
            ["bash", str(LOAD_GATE), "3", "writer"],
            env=self._base_env(
                WORKRO_OPS_HOST=SYNTH_HOST,
                WORKRO_OPS_WORKTREE_DIR=str(wt_dir),
                FAKE_SSH_LOG=str(ssh_log),
                FAKE_LOAD="1.20",
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(low.returncode, 0, low.stdout + low.stderr)
        self.assertIn("ok", low.stdout)
        logged_cmds = ssh_log.read_text(encoding="utf-8")
        self.assertIn(str(wt_dir), logged_cmds)
        self.assertNotIn("/tmp/wr-p1", logged_cmds)

    def test_o3_premise_scan_lists_assertions_and_writes_output(self) -> None:
        repo = self.root / "scan-repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main", home=self.home)
        tests_dir = repo / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_sample.py").write_text(
            "\n".join([
                "import unittest",
                "",
                "class SampleTests(unittest.TestCase):",
                "    def test_targets_feature(self):",
                "        val = compute_gate_token()",
                "        self.assertEqual(val, 'expected')",
                "        assert 'compute_gate_token' != ''",
                "",
                "    def test_unrelated(self):",
                "        self.assertEqual(1 + 1, 2)",
            ]) + "\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A", home=self.home)
        _git(repo, "commit", "-q", "-m", "add sample test", home=self.home)
        base_sha = _git(repo, "rev-parse", "HEAD", home=self.home)

        out_file = self.root / "premise.txt"
        res = subprocess.run(
            [sys.executable, "-B", str(PREMISE_SCAN), base_sha, str(out_file), "compute_gate_token"],
            env=self._base_env(WORKRO_OPS_ENGINE=str(repo)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(out_file.is_file())
        content = out_file.read_text(encoding="utf-8")
        lines = [line for line in content.splitlines() if line.strip()]
        self.assertEqual(lines[0], f"base={base_sha} terms=compute_gate_token")
        self.assertTrue(any("test_targets_feature" in line and "assertEqual" in line for line in lines[1:]))
        self.assertTrue(any("compute_gate_token" in line for line in lines[1:]))
        self.assertFalse(any("test_unrelated" in line for line in lines[1:]))

    def test_o8_premise_scan_lists_non_ascii_file_names(self) -> None:
        repo = self.root / "scan-repo-utf8"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main", home=self.home)
        tests_dir = repo / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_caf\u00e9.py").write_text(
            "\n".join([
                "import unittest",
                "",
                "class CafeTests(unittest.TestCase):",
                "    def test_cafe_term(self):",
                "        self.assertTrue(brew_token_flag)",
            ]) + "\n",
            encoding="utf-8",
        )
        _git(repo, "add", "-A", home=self.home)
        _git(repo, "commit", "-q", "-m", "add cafe test", home=self.home)
        base_sha = _git(repo, "rev-parse", "HEAD", home=self.home)

        out_file = self.root / "premise-utf8.txt"
        res = subprocess.run(
            [sys.executable, "-B", str(PREMISE_SCAN), base_sha, str(out_file), "brew_token_flag"],
            env=self._base_env(WORKRO_OPS_ENGINE=str(repo)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        lines = [line for line in out_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn(
            "tests/test_caf\u00e9.py:5:test_cafe_term: self.assertTrue(brew_token_flag)",
            lines[1:],
            lines,
        )

    def test_o4_suite2_writes_record_lines_in_fixed_order(self) -> None:
        _, remote_repo, base_sha, head_sha = self._make_origin_and_clone()
        self._install_suite_fakes()
        expected_tree = _git(remote_repo, "merge-tree", "--write-tree", base_sha, head_sha, home=self.home).splitlines()[0]

        wt_dir = self.root / "suite-worktrees"
        ssh_log = self.root / "suite-ssh.log"
        remote_bin = self.root / "remote-bin"
        out_file = self.root / "suite-record.txt"
        env = self._base_env(
            WORKRO_OPS_HOST=SYNTH_HOST,
            WORKRO_OPS_DIR=str(OPS_DIR),
            WORKRO_OPS_REMOTE_REPO=str(remote_repo),
            WORKRO_OPS_WORKTREE_DIR=str(wt_dir),
            WORKRO_SUITE_JOBS="2",
            FAKE_REMOTE_BIN=str(remote_bin),
            FAKE_SSH_LOG=str(ssh_log),
            FAKE_LOAD="0.40",
        )
        res = subprocess.run(
            ["bash", str(SUITE2), str(out_file), base_sha, head_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr + "\n" + out_file.read_text(encoding="utf-8"))
        self.assertIn("SUITE_DONE", res.stdout)
        logged = ssh_log.read_text(encoding="utf-8")
        self.assertIn(str(wt_dir), logged)
        self.assertNotIn("/tmp/wr-p1", logged)

        lines = [line.strip() for line in out_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 6, lines)
        self.assertEqual(lines[0], expected_tree)
        self.assertEqual(lines[1], "suite_jobs=2")
        self.assertRegex(lines[2], r"^\d+ passed\b")
        self.assertRegex(lines[3], r"^\d+ passed\b")
        self.assertEqual(lines[4], "leak=0")
        self.assertRegex(lines[5], r"^suite_seconds=\d+$")

    def test_o9_suite2_cleanup_removes_worktree_registration_with_relative_repo(self) -> None:
        _, remote_repo, base_sha, head_sha = self._make_origin_and_clone()
        self._install_suite_fakes()
        wt_dir = self.root / "suite-worktrees-rel"
        out_file = self.root / "suite-record-rel.txt"
        env = self._base_env(
            WORKRO_OPS_HOST=SYNTH_HOST,
            WORKRO_OPS_DIR=str(OPS_DIR),
            WORKRO_OPS_REMOTE_REPO=remote_repo.name,
            WORKRO_OPS_WORKTREE_DIR=str(wt_dir),
            WORKRO_SUITE_JOBS="2",
            FAKE_REMOTE_BIN=str(self.root / "remote-bin"),
            FAKE_SSH_LOG=str(self.root / "suite-ssh-rel.log"),
            FAKE_REMOTE_CWD=str(remote_repo.parent),
            FAKE_LOAD="0.40",
        )
        res = subprocess.run(
            ["bash", str(SUITE2), str(out_file), base_sha, head_sha],
            env=env,
            capture_output=True,
            text=True,
            cwd=str(self.home),
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr + "\n" + out_file.read_text(encoding="utf-8"))
        lines = [line.strip() for line in out_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(lines[4], "leak=0", lines)

        porcelain = _git(remote_repo, "worktree", "list", "--porcelain", home=self.home)
        entries = [line for line in porcelain.splitlines() if line.startswith("worktree ")]
        self.assertEqual(entries, ["worktree " + str(remote_repo)], porcelain)
        self.assertEqual(list(wt_dir.iterdir()) if wt_dir.exists() else [], [])

    def test_o5_launch_guard_missing_empty_older_and_newer(self) -> None:
        spec = self.root / "spec.md"
        spec.write_text("spec body\n", encoding="utf-8")
        os.utime(spec, (1_700_000_100, 1_700_000_100))

        def run_sourced(premise_path: Path) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["bash", "-c", 'set -e; source "$1"; echo PASSED', "_", str(LAUNCH_GUARD)],
                env=self._base_env(
                    WORKRO_OPS_PREMISE=str(premise_path),
                    WORKRO_OPS_SPEC=str(spec),
                ),
                capture_output=True,
                text=True,
            )

        # Missing premise file
        missing = self.root / "missing.premise"
        res_missing = run_sourced(missing)
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertEqual(len(res_missing.stderr.strip().splitlines()), 1, res_missing.stderr)
        self.assertNotIn("PASSED", res_missing.stdout)

        # Empty premise file (even with newer mtime)
        empty = self.root / "empty.premise"
        empty.write_text("", encoding="utf-8")
        os.utime(empty, (1_700_000_200, 1_700_000_200))
        res_empty = run_sourced(empty)
        self.assertNotEqual(res_empty.returncode, 0)
        self.assertEqual(len(res_empty.stderr.strip().splitlines()), 1, res_empty.stderr)
        self.assertNotIn("PASSED", res_empty.stdout)

        # Older premise file
        older = self.root / "older.premise"
        older.write_text("base=abc terms=foo\n", encoding="utf-8")
        os.utime(older, (1_700_000_050, 1_700_000_050))
        res_older = run_sourced(older)
        self.assertNotEqual(res_older.returncode, 0)
        self.assertEqual(len(res_older.stderr.strip().splitlines()), 1, res_older.stderr)
        self.assertNotIn("PASSED", res_older.stdout)

        # Newer non-empty premise file
        newer = self.root / "newer.premise"
        newer.write_text("base=abc terms=foo\n", encoding="utf-8")
        os.utime(newer, (1_700_000_200, 1_700_000_200))
        res_newer = run_sourced(newer)
        self.assertEqual(res_newer.returncode, 0, res_newer.stdout + res_newer.stderr)
        self.assertEqual(res_newer.stdout.strip(), "PASSED")

    def test_o6_missing_required_env_var_refuses_naming_var(self) -> None:
        spec = self.root / "spec.md"
        premise = self.root / "premise.txt"
        spec.write_text("spec\n", encoding="utf-8")
        premise.write_text("premise\n", encoding="utf-8")

        cases = [
            (
                "merge-pr.sh",
                ["bash", str(MERGE_PR), "1", "a" * 40, str(premise)],
                {"WORKRO_OPS_REPO": SYNTH_REPO, "WORKRO_OPS_ENGINE": str(self.root)},
            ),
            (
                "load-gate.sh",
                ["bash", str(LOAD_GATE), "3", "writer"],
                {
                    "WORKRO_OPS_HOST": SYNTH_HOST,
                    "WORKRO_OPS_WORKTREE_DIR": str(self.root / "wt"),
                },
            ),
            (
                "premise-scan.py",
                [sys.executable, "-B", str(PREMISE_SCAN), "HEAD", str(premise), "term"],
                {"WORKRO_OPS_ENGINE": str(self.root)},
            ),
            (
                "suite2.sh",
                ["bash", str(SUITE2), str(self.root / "out.txt"), "HEAD"],
                {
                    "WORKRO_OPS_HOST": SYNTH_HOST,
                    "WORKRO_OPS_DIR": str(OPS_DIR),
                    "WORKRO_OPS_REMOTE_REPO": str(self.root),
                    "WORKRO_OPS_WORKTREE_DIR": str(self.root / "wt"),
                },
            ),
            (
                "launch-guard.sh",
                ["bash", "-c", 'source "$1"', "_", str(LAUNCH_GUARD)],
                {"WORKRO_OPS_PREMISE": str(premise), "WORKRO_OPS_SPEC": str(spec)},
            ),
        ]

        for label, cmd, required_env in cases:
            for missing_var in required_env:
                with self.subTest(script=label, missing_var=missing_var):
                    env = self._base_env(**{k: v for k, v in required_env.items() if k != missing_var})
                    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
                    self.assertNotEqual(res.returncode, 0, f"{label} should fail without {missing_var}")
                    combined = (res.stdout + res.stderr).strip()
                    self.assertEqual(len(combined.splitlines()), 1, f"{label}: expected 1 line, got: {combined!r}")
                    self.assertIn(missing_var, combined)

    def _make_batch_merge_fixture(self, *, conflicting: bool = False) -> tuple:
        origin = self.root / ("origin-conflict.git" if conflicting else "origin-batch.git")
        origin.mkdir()
        _git(origin, "init", "-q", "--bare", "-b", "main", home=self.home)
        _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=self.home)

        seed = self.root / ("seed-conflict" if conflicting else "seed-batch")
        seed.mkdir()
        _git(seed, "init", "-q", "-b", "main", home=self.home)
        (seed / "README.md").write_text("demo\n", encoding="utf-8")
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "base", home=self.home)
        base_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "remote", "add", "origin", str(origin), home=self.home)
        _git(seed, "push", "-q", "origin", "main", home=self.home)

        # Clone before pushing feature heads so merge-pr.sh must fetch both heads.
        engine = self.root / ("engine-conflict" if conflicting else "engine-batch")
        _git(self.root, "clone", "-q", str(origin), str(engine), home=self.home)

        _git(seed, "checkout", "-q", "-b", "workro/head1", "main", home=self.home)
        if conflicting:
            (seed / "shared.txt").write_text("head1 change\n", encoding="utf-8")
        else:
            (seed / "head1.txt").write_text("head1 change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "head1", home=self.home)
        head1_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/head1", home=self.home)

        _git(seed, "checkout", "-q", "-b", "workro/head2", "main", home=self.home)
        if conflicting:
            (seed / "shared.txt").write_text("head2 change\n", encoding="utf-8")
        else:
            (seed / "head2.txt").write_text("head2 change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "head2", home=self.home)
        head2_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/head2", home=self.home)

        _git(seed, "checkout", "-q", "--detach", base_sha, home=self.home)
        _git(seed, "merge", "-q", "--no-edit", head1_sha, home=self.home)
        single_tree = _git(seed, "rev-parse", "HEAD^{tree}", home=self.home)
        batch_tree = ""
        if not conflicting:
            _git(seed, "merge", "-q", "--no-edit", head2_sha, home=self.home)
            batch_tree = _git(seed, "rev-parse", "HEAD^{tree}", home=self.home)

        calls_log = self.root / ("gh-calls-conflict.jsonl" if conflicting else "gh-calls-batch.jsonl")
        calls_log.write_text("", encoding="utf-8")

        fake_gh = self.fake_bin / "gh"
        _write_executable(
            fake_gh,
            f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:2] == ["pr", "merge"]:
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    print(json.dumps({{
        "data": {{
            "repository": {{
                "pullRequest": {{
                    "reviewThreads": {{
                        "totalCount": 1,
                        "nodes": [{{"isResolved": True}}],
                    }}
                }}
            }}
        }}
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "user":
    print(os.environ.get("FAKE_USER_JSON", json.dumps({{"login": "operator", "type": "User"}})))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/pulls/42/commits":
    print(os.environ.get("FAKE_PR_COMMITS_JSON", json.dumps([{{"commit": {{"message": "head1"}}}}, {{"commit": {{"message": "head2"}}}}])))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/pulls/42":
    print(json.dumps({{
        "number": 42,
        "state": "open",
        "merged": False,
        "title": os.environ.get("FAKE_PR_TITLE", "synthetic pr title"),
        "body": os.environ.get("FAKE_PR_BODY", "synthetic pr body"),
        "base": {{"ref": "main", "repo": {{"full_name": os.environ["WORKRO_OPS_REPO"]}}}},
        "head": {{"sha": os.environ["FAKE_PR_HEAD"]}},
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/commits/" + os.environ["FAKE_PR_HEAD"].lower() + "/statuses?per_page=100":
    print(os.environ.get("FAKE_STATUSES_JSON", json.dumps([{{"context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}])))
    sys.exit(0)
sys.stderr.write("unexpected gh invocation: " + repr(args) + "\\n")
sys.exit(1)
""",
        )

        cfg = self._workro_config_dir(denylist_body="# empty denylist for tests\n")
        deploy_root = self._make_deploy_root(name="deploy-root-batch")
        env = self._base_env(
            WORKRO_OPS_REPO=SYNTH_REPO,
            WORKRO_OPS_ENGINE=str(engine),
            WORKRO_CONFIG_DIR=str(cfg),
            WORKRO_DEPLOY_ROOT=str(deploy_root),
            FAKE_GH_CALLS=str(calls_log),
            FAKE_ORIGIN=str(origin),
            FAKE_PR_HEAD=head1_sha,
            FAKE_REAL_GIT=REAL_GIT,
        )
        return env, calls_log, head1_sha, head2_sha, single_tree, batch_tree

    def _write_gate_record(self, path: Path, tree_sha: str) -> Path:
        path.write_text(
            "\n".join([
                tree_sha,
                "suite_jobs=2",
                "10 passed in 1.00s",
                "2 passed in 0.20s",
                "leak=0",
                "suite_seconds=5",
            ]) + "\n",
            encoding="utf-8",
        )
        return path

    def test_o10_merge_pr_batch_refused_and_full_batch_tree_passes(self) -> None:
        env, calls_log, head1_sha, head2_sha, single_tree, batch_tree = self._make_batch_merge_fixture()
        self.assertNotEqual(single_tree, batch_tree)

        # Record with main + head1 only is refused when head2 is listed in the batch.
        single_gate = self._write_gate_record(self.root / "o10-single.gate", single_tree)
        res_refused = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(single_gate), head2_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_refused.returncode, 9, res_refused.stdout + res_refused.stderr)
        out_lines = [line for line in res_refused.stdout.splitlines() if line.strip()]
        self.assertEqual(len(out_lines), 1, res_refused.stdout)
        self.assertIn("batch", out_lines[0].lower())
        self.assertIn(head2_sha, out_lines[0])
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        # Invalid batch head argument is refused with exit 9 without calling gh.
        res_invalid = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(single_gate), "not-a-sha"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_invalid.returncode, 9, res_invalid.stdout + res_invalid.stderr)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        # Record with full batch tree (main + head1 + head2) passes the tree check and merges head1.
        batch_gate = self._write_gate_record(self.root / "o10-batch.gate", batch_tree)
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(batch_gate), head2_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertIn(f"merge-pr: gate record ok for batch tree {batch_tree}", res_ok.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        merge_calls = [call for call in calls if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merge_calls), 1, calls)
        self.assertEqual(merge_calls[0][merge_calls[0].index("--match-head-commit") + 1], head1_sha)

    def test_o11_merge_pr_batch_conflict_refuses(self) -> None:
        env, calls_log, head1_sha, head2_sha, single_tree, _ = self._make_batch_merge_fixture(conflicting=True)
        gate = self._write_gate_record(self.root / "o11-conflict.gate", single_tree)
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(gate), head2_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        out_lines = [line for line in res.stdout.splitlines() if line.strip()]
        self.assertEqual(len(out_lines), 1, res.stdout)
        self.assertIn("batch", out_lines[0].lower())
        self.assertIn("conflict", out_lines[0].lower())
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

    def test_o12_merge_pr_no_batch_args_preserves_o1_behaviour(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()

        bad_gate = self._write_gate_record(self.root / "o12-bad.gate", "0" * 40)
        res_bad = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(bad_gate)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_bad.returncode, 9, res_bad.stdout + res_bad.stderr)
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

        good_gate = self._write_gate_record(self.root / "o12-good.gate", merge_tree)
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(good_gate)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertIn(f"merge-pr: gate record ok for tree {merge_tree}", res_ok.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        merge_calls = [call for call in calls if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merge_calls), 1, calls)
        self.assertEqual(merge_calls[0][merge_calls[0].index("--match-head-commit") + 1], head_sha)

    def test_o13_launch_wait_routed_exited_and_timeout(self) -> None:
        # launch-guard.sh documents calling launch-wait.sh after runner startup.
        self.assertIn("launch-wait.sh", LAUNCH_GUARD.read_text(encoding="utf-8"))

        # 1) ROUTED: ledger has a route row (tested for both compact and spaced JSON).
        route_event = {
            "type": "route",
            "node": "demo-1-impl",
            "placement": "local",
            "lane": "lane-a",
            "agent": "codex",
            "model": "demo-model",
            "effort": "high",
        }
        for label, sep in (("compact", (",", ":")), ("spaced", (", ", ": "))):
            with self.subTest(json_format=label):
                st_dir = self.root / f"state-routed-{label}"
                st_dir.mkdir()
                (st_dir / "ledger.jsonl").write_text(
                    json.dumps({"type": "note", "msg": "boot"}, separators=sep)
                    + "\n"
                    + json.dumps(route_event, separators=sep)
                    + "\n",
                    encoding="utf-8",
                )
                log_file = self.root / f"routed-{label}.log"
                log_file.write_text("runner started\n", encoding="utf-8")
                cmd = ["bash", str(LAUNCH_WAIT), str(st_dir), str(os.getpid()), str(log_file)]
                if label == "spaced":
                    cmd.append("2")
                res = subprocess.run(
                    cmd,
                    env=self._base_env(),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                lines = [line for line in res.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 1, res.stdout)
                self.assertEqual(
                    lines[0],
                    "ROUTED node=demo-1-impl placement=local lane=lane-a agent=codex model=demo-model effort=high",
                )

        # 2) RUNNER EXITED: dead pid and log holding a preflight refusal.
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = short_proc.pid
        short_proc.wait()
        exited_state = self.root / "state-exited"
        exited_state.mkdir()
        exited_log = self.root / "exited.log"
        exited_log.write_text(
            "\n".join([
                "companion-test advisory: non-blocking notice",
                "workro-run: preflight: rated_lane_not_live (lane-a)",
                "workro-run: error: secondary trailing failure",
            ]) + "\n",
            encoding="utf-8",
        )
        res_exited = subprocess.run(
            ["bash", str(LAUNCH_WAIT), str(exited_state), str(dead_pid), str(exited_log)],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_exited.returncode, 3, res_exited.stdout + res_exited.stderr)
        exited_lines = [line for line in res_exited.stdout.splitlines() if line.strip()]
        self.assertEqual(len(exited_lines), 1, res_exited.stdout)
        self.assertTrue(exited_lines[0].startswith("RUNNER EXITED"), exited_lines[0])
        self.assertIn("workro-run: preflight: rated_lane_not_live (lane-a)", exited_lines[0])
        self.assertNotIn("advisory", exited_lines[0])
        self.assertNotIn("secondary trailing failure", exited_lines[0])

        # 3) NO ROUTE: live pid, empty ledger, short bound.
        timeout_state = self.root / "state-timeout"
        timeout_state.mkdir()
        (timeout_state / "ledger.jsonl").write_text("", encoding="utf-8")
        timeout_log = self.root / "timeout.log"
        timeout_log.write_text("runner booted\nwaiting for slot\n", encoding="utf-8")
        live_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            res_timeout = subprocess.run(
                ["bash", str(LAUNCH_WAIT), str(timeout_state), str(live_proc.pid), str(timeout_log), "0.4"],
                env=self._base_env(),
                capture_output=True,
                text=True,
            )
        finally:
            live_proc.terminate()
            live_proc.wait(timeout=5)
        self.assertEqual(res_timeout.returncode, 4, res_timeout.stdout + res_timeout.stderr)
        timeout_lines = [line for line in res_timeout.stdout.splitlines() if line.strip()]
        self.assertEqual(len(timeout_lines), 1, res_timeout.stdout)
        self.assertTrue(timeout_lines[0].startswith("NO ROUTE"), timeout_lines[0])
        self.assertIn("0.4", timeout_lines[0])

    def test_o11_merge_pr_batch_first_merge_conflict_names_batch(self) -> None:
        origin = self.root / "origin-first-conflict.git"
        origin.mkdir()
        _git(origin, "init", "-q", "--bare", "-b", "main", home=self.home)
        _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=self.home)

        seed = self.root / "seed-first-conflict"
        seed.mkdir()
        _git(seed, "init", "-q", "-b", "main", home=self.home)
        (seed / "shared.txt").write_text("base\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "base", home=self.home)
        base_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "remote", "add", "origin", str(origin), home=self.home)
        _git(seed, "push", "-q", "origin", "main", home=self.home)

        engine = self.root / "engine-first-conflict"
        _git(self.root, "clone", "-q", str(origin), str(engine), home=self.home)

        (seed / "shared.txt").write_text("main change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "main edit", home=self.home)
        _git(seed, "push", "-q", "origin", "main", home=self.home)

        _git(seed, "checkout", "-q", "-b", "workro/head1", base_sha, home=self.home)
        (seed / "shared.txt").write_text("head1 change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "head1 edit", home=self.home)
        head1_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/head1", home=self.home)

        _git(seed, "checkout", "-q", "-b", "workro/head2", base_sha, home=self.home)
        (seed / "head2.txt").write_text("head2 change\n", encoding="utf-8")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "-m", "head2 edit", home=self.home)
        head2_sha = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/head2", home=self.home)

        calls_log = self.root / "gh-calls-first-conflict.jsonl"
        calls_log.write_text("", encoding="utf-8")
        gate = self._write_gate_record(self.root / "o11-first-conflict.gate", "0" * 40)
        cfg = self._workro_config_dir(denylist_body="# empty denylist for tests\n")
        env = self._base_env(
            WORKRO_OPS_REPO=SYNTH_REPO,
            WORKRO_OPS_ENGINE=str(engine),
            WORKRO_CONFIG_DIR=str(cfg),
            FAKE_GH_CALLS=str(calls_log),
            FAKE_PR_HEAD=head1_sha,
        )
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(gate), head2_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        out_lines = [line for line in res.stdout.splitlines() if line.strip()]
        self.assertEqual(len(out_lines), 1, res.stdout)
        self.assertIn("batch", out_lines[0].lower())
        self.assertIn("conflict", out_lines[0].lower())
        self.assertIn(head2_sha, out_lines[0])
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

    def test_o13_launch_wait_refusal_containing_advisory_and_unreaped_zombie(self) -> None:
        refusal_line = "workro-run: preflight: invalid config in advisory-config: invalid JSON"

        # 1) Refusal line naming "advisory-config" must not be filtered out as an advisory notice.
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = short_proc.pid
        short_proc.wait()

        for label, log_lines in (
            ("sole-refusal", [refusal_line]),
            (
                "after-plan-check-advisory",
                [
                    "plan check advisory; unlisted companion tests (not refused):",
                    "  companion-test workro.route: tests/test_route_error.py",
                    refusal_line,
                ],
            ),
        ):
            with self.subTest(case=label):
                st_dir = self.root / f"state-adv-{label}"
                st_dir.mkdir()
                log_file = self.root / f"adv-{label}.log"
                log_file.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                res = subprocess.run(
                    ["bash", str(LAUNCH_WAIT), str(st_dir), str(dead_pid), str(log_file)],
                    env=self._base_env(),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
                lines = [line for line in res.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 1, res.stdout)
                self.assertTrue(lines[0].startswith("RUNNER EXITED"), lines[0])
                self.assertIn(refusal_line, lines[0])
                self.assertNotIn("(no refusal line in log)", lines[0])

        # 2) Unreaped (zombie) child that exited before routing must still report RUNNER EXITED (exit 3).
        zombie_state = self.root / "state-zombie"
        zombie_state.mkdir()
        zombie_log = self.root / "zombie.log"
        zombie_log.write_text(refusal_line + "\n", encoding="utf-8")
        zombie_proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
        try:
            if hasattr(os, "waitid") and hasattr(os, "WEXITED") and hasattr(os, "WNOWAIT"):
                os.waitid(os.P_PID, zombie_proc.pid, os.WEXITED | os.WNOWAIT)
            else:
                import time

                time.sleep(0.2)
            res_zombie = subprocess.run(
                ["bash", str(LAUNCH_WAIT), str(zombie_state), str(zombie_proc.pid), str(zombie_log), "0.2"],
                env=self._base_env(),
                capture_output=True,
                text=True,
            )
        finally:
            zombie_proc.wait(timeout=5)
        self.assertEqual(res_zombie.returncode, 3, res_zombie.stdout + res_zombie.stderr)
        z_lines = [line for line in res_zombie.stdout.splitlines() if line.strip()]
        self.assertEqual(len(z_lines), 1, res_zombie.stdout)
        self.assertTrue(z_lines[0].startswith("RUNNER EXITED"), z_lines[0])
        self.assertIn(refusal_line, z_lines[0])

    def test_o13_launch_wait_no_route_bounded_with_huge_log(self) -> None:
        # F1: with a live runner, no route row and a 2,097,152-line log, NO ROUTE
        # must be printed within the wait bound plus a small fixed margin.
        import time

        bound = 0.05
        margin = 0.35
        st_dir = self.root / "state-huge-log"
        st_dir.mkdir()
        log_file = self.root / "huge.log"
        line = "runner progress: waiting for slot, synthetic padding text here\n"
        with open(log_file, "w", encoding="utf-8") as fh:
            for _ in range(64):
                fh.write(line * 32768)
            fh.write("runner final synthetic line\n")
        live_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            started = time.monotonic()
            res = subprocess.run(
                ["bash", str(LAUNCH_WAIT), str(st_dir), str(live_proc.pid), str(log_file), str(bound)],
                env=self._base_env(),
                capture_output=True,
                text=True,
            )
            elapsed = time.monotonic() - started
        finally:
            live_proc.terminate()
            live_proc.wait(timeout=5)
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, res.stdout)
        self.assertTrue(lines[0].startswith("NO ROUTE"), lines[0])
        self.assertIn("runner final synthetic line", lines[0])
        self.assertLess(elapsed, bound + margin, f"took {elapsed:.3f}s")

    def test_o13_launch_wait_long_refusal_keeps_trailing_error(self) -> None:
        # F2: a long refusal line keeps its start and its trailing error text.
        prefix = "workro-run: preflight: invalid config in /"
        suffix = ": invalid JSON"
        middle_parts = []
        while len(prefix) + len("/".join(middle_parts)) + len(suffix) < 340:
            middle_parts.append("synthetic-long-path-component-%02d" % len(middle_parts))
        body = prefix + "/".join(middle_parts)
        refusal = body[: 340 - len(suffix)] + suffix
        self.assertEqual(len(refusal), 340)

        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = short_proc.pid
        short_proc.wait()
        st_dir = self.root / "state-long-refusal"
        st_dir.mkdir()
        log_file = self.root / "long-refusal.log"
        log_file.write_text("runner booted\n" + refusal + "\n", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(LAUNCH_WAIT), str(st_dir), str(dead_pid), str(log_file)],
            env=self._base_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, res.stdout)
        self.assertTrue(lines[0].startswith("RUNNER EXITED: " + prefix), lines[0])
        self.assertTrue(lines[0].endswith("invalid JSON"), lines[0])
        self.assertIn("...", lines[0])
        self.assertLessEqual(len(lines[0]) - len("RUNNER EXITED: "), 240)

    def _install_hosted_fake_gh(self) -> None:
        fake_gh = self.fake_bin / "gh"
        _write_executable(
            fake_gh,
            f"""#!{sys.executable}
import json
import os
from pathlib import Path
import subprocess
import sys
import time

args = sys.argv[1:]
calls_log = Path(os.environ["FAKE_GH_CALLS"])
with calls_log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_GH_ENV_LOG"):
    with open(os.environ["FAKE_GH_ENV_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"argv": args, "gh_host": os.environ.get("GH_HOST")}}) + "\\n")

repo = os.environ["WORKRO_OPS_REPO"]
origin = Path(os.environ["FAKE_ORIGIN"])
squash_file = calls_log.with_suffix(".squash.json")


def git(path, *argv):
    git_env = {{
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ["HOME"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        "GIT_AUTHOR_DATE": "2026-01-02T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-02T00:00:00Z",
    }}
    return subprocess.check_output(
        [os.environ["FAKE_REAL_GIT"], "-C", str(path), *argv], env=git_env, text=True,
    ).strip()


def advance_main():
    seed = Path(os.environ["FAKE_ADVANCE_MAIN_SEED"])
    git(seed, "checkout", "-q", "main")
    (seed / "advance.txt").write_text("main moved\\n", encoding="utf-8")
    git(seed, "add", "advance.txt")
    git(seed, "commit", "-q", "-m", "advance main")
    git(seed, "push", "-q", "origin", "main")


def include_head_in_main():
    seed = Path(os.environ["FAKE_ADVANCE_MAIN_SEED"])
    head = os.environ["FAKE_PR_HEAD"]
    git(seed, "fetch", "-q", "origin", "main", head)
    git(seed, "checkout", "-q", "main")
    git(seed, "merge", "-q", "--ff-only", head)
    git(seed, "push", "-q", "origin", "main")


if args[:2] == ["pr", "merge"]:
    advance_on_merge = os.environ.get("FAKE_ADVANCE_MAIN_ON") == "merge"
    wrong_tree = os.environ.get("FAKE_WRONG_SQUASH_TREE") == "yes"
    if advance_on_merge:
        advance_main()
    base = git(origin, "rev-parse", "refs/heads/main")
    if wrong_tree:
        tree = git(origin, "rev-parse", base + "^{{tree}}")
    else:
        tree = git(origin, "merge-tree", "--write-tree", base, os.environ["FAKE_PR_HEAD"]).splitlines()[0]
    sha = git(origin, "commit-tree", tree, "-p", base, "-m", "fake squash")
    squash_file.write_text(json.dumps({{"sha": sha, "tree": {{"sha": tree}}, "parents": [{{"sha": base}}]}}), encoding="utf-8")
    if advance_on_merge or wrong_tree:
        git(origin, "update-ref", "refs/heads/main", sha, base)
    sys.exit(0)
if args[:2] == ["api", "graphql"]:
    if os.environ.get("FAKE_ADVANCE_MAIN_ON") == "reviews":
        advance_main()
    print(json.dumps({{
        "data": {{
            "repository": {{
                "pullRequest": {{
                    "reviewThreads": {{
                        "totalCount": 1,
                        "nodes": [{{"isResolved": True}}],
                    }}
                }}
            }}
        }}
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == "user":
    print(os.environ.get("FAKE_USER_JSON", json.dumps({{"login": "operator", "type": "User"}})))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/pulls/42/commits":
    print(os.environ.get("FAKE_PR_COMMITS_JSON", json.dumps([{{"commit": {{"message": "feature"}}}}])))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/pulls/42":
    merged = any(json.loads(line)[:2] == ["pr", "merge"] for line in calls_log.read_text(encoding="utf-8").splitlines())
    print(json.dumps({{
        "number": 42,
        "state": "closed" if merged else "open",
        "merged": merged,
        "merge_commit_sha": json.loads(squash_file.read_text(encoding="utf-8"))["sha"] if merged else None,
        "title": os.environ.get("FAKE_PR_TITLE", "synthetic pr title"),
        "body": os.environ.get("FAKE_PR_BODY", "synthetic pr body"),
        "base": {{"ref": "main", "repo": {{"full_name": repo}}}},
        "head": {{"sha": os.environ["FAKE_PR_HEAD"]}},
    }}))
    sys.exit(0)
if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/commits/" + os.environ["FAKE_PR_HEAD"].lower() + "/statuses?per_page=100":
    print(os.environ.get("FAKE_STATUSES_JSON", json.dumps([{{"context": "88/review", "state": "success", "creator": {{"login": "reviewer", "type": "User"}}}}])))
    sys.exit(0)
if args[:1] == ["api"] and args[1].startswith(f"repos/{{repo}}/git/commits/"):
    squash = json.loads(squash_file.read_text(encoding="utf-8"))
    if args[1].endswith("/" + squash["sha"]):
        print(json.dumps(squash))
        sys.exit(0)
if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/git/ref/heads/main":
    sha = os.environ.get("FAKE_GITHUB_MAIN_SHA") or git(origin, "rev-parse", "refs/heads/main")
    print(json.dumps({{"ref": "refs/heads/main", "object": {{"type": "commit", "sha": sha}}}}))
    sys.exit(0)
if args[:1] == ["api"] and args[1].startswith(f"repos/{{repo}}/actions/runs/"):
    print(os.environ["FAKE_RUN_JSON"])
    sys.exit(0)
if args[:2] == ["run", "download"]:
    name = None
    dest = None
    idx = 3
    while idx < len(args):
        tok = args[idx]
        if tok in ("-n", "--name") and idx + 1 < len(args):
            name = args[idx + 1]
            idx += 2
        elif tok in ("-D", "--dir") and idx + 1 < len(args):
            dest = Path(args[idx + 1])
            idx += 2
        elif tok in ("-R", "--repo") and idx + 1 < len(args):
            idx += 2
        else:
            idx += 1
    if name != "merge-gate-record" or dest is None:
        sys.stderr.write("unexpected download args: " + repr(args) + "\\n")
        sys.exit(1)
    if os.environ.get("FAKE_ADVANCE_MAIN_SEED") and os.environ.get("FAKE_ADVANCE_MAIN_ON", "download") == "download":
        advance_main()
    if os.environ.get("FAKE_ADVANCE_MAIN_SEED") and os.environ.get("FAKE_INCLUDE_HEAD_IN_MAIN_ON") == "download":
        include_head_in_main()
    mode = os.environ.get("FAKE_ARTIFACT_MODE", "single")
    body_file = os.environ.get("FAKE_ARTIFACT_BODY_FILE")
    if body_file:
        body = Path(body_file).read_text(encoding="utf-8")
    else:
        body = os.environ.get("FAKE_ARTIFACT_BODY", "")
    if mode == "missing":
        sys.stderr.write("no artifact matches any of the names or patterns provided\\n")
        sys.exit(1)
    if mode == "empty_dir":
        sys.exit(0)
    if mode == "multiple":
        (dest / "record-1.txt").write_text(body, encoding="utf-8")
        (dest / "record-2.txt").write_text(body, encoding="utf-8")
        sys.exit(0)
    if mode == "empty_file":
        (dest / "record.txt").write_text("", encoding="utf-8")
        sys.exit(0)
    if mode == "symlink":
        os.symlink(os.environ["FAKE_SYMLINK_TARGET"], dest / "record.txt")
        sys.exit(0)
    if mode == "readonly":
        sub = dest / "merge-gate-record"
        sub.mkdir(parents=True, exist_ok=True)
        rec = sub / "record.txt"
        rec.write_text(body, encoding="utf-8")
        rec.chmod(0o444)
        sub.chmod(0o555)
        sys.exit(0)
    (dest / "record.txt").write_text(body, encoding="utf-8")
    if os.environ.get("FAKE_WAIT_MARKER"):
        Path(os.environ["FAKE_WAIT_MARKER"]).write_text(str(dest), encoding="utf-8")
        time.sleep(30)
    sys.exit(0)
sys.stderr.write("unexpected gh invocation: " + repr(args) + "\\n")
sys.exit(1)
""",
        )

    def _hosted_run_payload(self, **overrides: object) -> str:
        payload: dict[str, object] = {
            "id": 7001,
            "path": ".github/workflows/merge-gate.yml",
            "event": "workflow_dispatch",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": SYNTH_REPO},
            "head_repository": {"full_name": SYNTH_REPO},
        }
        payload.update(overrides)
        return json.dumps(payload)

    def _valid_gate_body(self, tree_sha: str) -> str:
        return "\n".join([
            tree_sha,
            "10 passed in 1.00s",
            "2 passed in 0.20s",
            "leak=0",
            "suite_seconds=5",
        ]) + "\n"

    def test_h1_merge_pr_hosted_run_reaches_squash_merge(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h1-tmpdir"
        tmp_dir.mkdir()
        env_log = self.root / "h1-gh-env.jsonl"
        for label, wf_path, body in (
            ("plain-path", ".github/workflows/merge-gate.yml", self._valid_gate_body(merge_tree)),
            ("ref-qualified-main", ".github/workflows/merge-gate.yml@main", self._valid_gate_body(merge_tree)),
            (
                "full-ref-main-long-summary",
                ".github/workflows/merge-gate.yml@refs/heads/main",
                "\n".join([
                    merge_tree,
                    "245 passed, 1 skipped, 2 warnings in 83.21s (0:01:23)",
                    "3 passed in 0.12s",
                    "leak=0",
                    "suite_seconds=85",
                ]) + "\n",
            ),
        ):
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                env_log.write_text("", encoding="utf-8")
                run_env = dict(
                    env,
                    TMPDIR=str(tmp_dir),
                    GH_HOST="alt-gh.invalid",
                    FAKE_GH_ENV_LOG=str(env_log),
                    FAKE_RUN_JSON=self._hosted_run_payload(path=wf_path),
                    FAKE_ARTIFACT_BODY=body,
                )
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(list(tmp_dir.iterdir()), [])

                records = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertGreaterEqual(len(records), 5, records)
                for rec in records:
                    self.assertEqual(rec["gh_host"], "github.com")
                    self.assertNotIn("alt-gh.invalid", " ".join(rec["argv"]))
                api_calls = [rec["argv"] for rec in records if rec["argv"][:1] == ["api"]]
                self.assertTrue(any(argv[1] == f"repos/{SYNTH_REPO}/actions/runs/7001" for argv in api_calls), api_calls)
                for argv in api_calls:
                    self.assertEqual(argv[argv.index("--hostname") + 1], "github.com")
                dl_calls = [rec["argv"] for rec in records if rec["argv"][:2] == ["run", "download"]]
                self.assertEqual(len(dl_calls), 1, records)
                self.assertEqual(dl_calls[0][2], "7001")
                self.assertEqual(dl_calls[0][dl_calls[0].index("-R") + 1], "github.com/" + SYNTH_REPO)
                self.assertEqual(dl_calls[0][dl_calls[0].index("-n") + 1], "merge-gate-record")
                merges = [rec["argv"] for rec in records if rec["argv"][:2] == ["pr", "merge"]]
                self.assertEqual(len(merges), 1, records)
                self.assertEqual(merges[0][merges[0].index("-R") + 1], "github.com/" + SYNTH_REPO)
                self.assertEqual(merges[0][merges[0].index("--match-head-commit") + 1], head_sha)

    def test_h2_merge_pr_hosted_run_refuses_invalid_run_metadata(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h2-tmpdir"
        tmp_dir.mkdir()
        bad_cases = [
            ("conclusion-failure", {"conclusion": "failure"}, "conclusion"),
            ("conclusion-cancelled", {"conclusion": "cancelled"}, "conclusion"),
            ("status-in-progress", {"status": "in_progress", "conclusion": None}, "status"),
            ("event-push", {"event": "push"}, "event"),
            ("branch-other", {"head_branch": "workro/feature"}, "head_branch"),
            ("workflow-other", {"path": ".github/workflows/ci.yml"}, "workflow"),
            ("workflow-ref-other", {"path": ".github/workflows/merge-gate.yml@workro/feature"}, "workflow"),
            ("repo-other", {"repository": {"full_name": "other-org/other-repo"}}, "repository"),
            ("head-repo-other", {"head_repository": {"full_name": "other-org/fork-repo"}}, "repository"),
        ]
        for label, overrides, expected_token in bad_cases:
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                run_env = dict(
                    env,
                    TMPDIR=str(tmp_dir),
                    FAKE_RUN_JSON=self._hosted_run_payload(**overrides),
                    FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                )
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                self.assertIn(expected_token, res.stdout.lower())
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
                self.assertFalse(any(call[:2] == ["run", "download"] for call in calls), calls)
                self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_h3_merge_pr_hosted_run_bad_record_matches_file_form_message(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h3-tmpdir"
        tmp_dir.mkdir()
        cases = [
            ("wrong-tree", self._valid_gate_body("0" * 40)),
            ("failure-line", self._valid_gate_body(merge_tree) + "1 failed in 0.10s\n"),
        ]
        for label, body in cases:
            with self.subTest(case=label):
                gate_file = self.root / f"h3-{label}.gate"
                gate_file.write_text(body, encoding="utf-8")
                calls_log.write_text("", encoding="utf-8")
                file_res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, str(gate_file)],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(file_res.returncode, 9, file_res.stdout + file_res.stderr)

                calls_log.write_text("", encoding="utf-8")
                run_env = dict(
                    env,
                    TMPDIR=str(tmp_dir),
                    FAKE_RUN_JSON=self._hosted_run_payload(),
                    FAKE_ARTIFACT_BODY=body,
                )
                run_res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run_res.returncode, 9, run_res.stdout + run_res.stderr)
                self.assertEqual(run_res.stdout, file_res.stdout)
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
                self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_h4_merge_pr_hosted_run_artifact_errors_and_non_numeric_run_id(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h4-tmpdir"
        tmp_dir.mkdir()
        valid_body = self._valid_gate_body(merge_tree)
        symlink_target = self.root / "h4-outside.gate"
        symlink_target.write_text(valid_body, encoding="utf-8")

        for mode in ("missing", "empty_dir", "multiple", "empty_file", "symlink"):
            with self.subTest(artifact_mode=mode):
                calls_log.write_text("", encoding="utf-8")
                run_env = dict(
                    env,
                    TMPDIR=str(tmp_dir),
                    FAKE_RUN_JSON=self._hosted_run_payload(),
                    FAKE_ARTIFACT_MODE=mode,
                    FAKE_ARTIFACT_BODY=valid_body,
                    FAKE_SYMLINK_TARGET=str(symlink_target),
                )
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
                self.assertEqual(list(tmp_dir.iterdir()), [])

        # Read-only artifact subdir/file is still cleaned up after merging.
        calls_log.write_text("", encoding="utf-8")
        ro_env = dict(
            env,
            TMPDIR=str(tmp_dir),
            FAKE_RUN_JSON=self._hosted_run_payload(),
            FAKE_ARTIFACT_MODE="readonly",
            FAKE_ARTIFACT_BODY=valid_body,
        )
        ro_res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=ro_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(ro_res.returncode, 0, ro_res.stdout + ro_res.stderr)
        self.assertEqual(list(tmp_dir.iterdir()), [])

        # Non-numeric / non-positive / missing run ids refuse with exit 9 before any gh call.
        bad_run_cmds = [
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "not-a-number"],
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "0"],
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "-7"],
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "0123"],
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001abc"],
            ["bash", str(MERGE_PR), "42", head_sha, "--run"],
        ]
        for cmd in bad_run_cmds:
            with self.subTest(cmd=cmd[3:]):
                calls_log.write_text("", encoding="utf-8")
                res = subprocess.run(
                    cmd,
                    env=dict(env, TMPDIR=str(tmp_dir)),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                self.assertEqual(calls_log.read_text(encoding="utf-8"), "")
                self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_h5_merge_pr_hosted_run_batch_tree_matches_file_form(self) -> None:
        env, calls_log, head1_sha, head2_sha, single_tree, batch_tree = self._make_batch_merge_fixture()
        self.assertNotEqual(single_tree, batch_tree)
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h5-tmpdir"
        tmp_dir.mkdir()

        # Single-PR tree in hosted artifact is refused when head2 is in the batch, matching file form.
        single_gate = self._write_gate_record(self.root / "h5-single.gate", single_tree)
        file_refused = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, str(single_gate), head2_sha],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(file_refused.returncode, 9, file_refused.stdout + file_refused.stderr)

        calls_log.write_text("", encoding="utf-8")
        run_refused = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", head2_sha],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(single_tree),
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(run_refused.returncode, 9, run_refused.stdout + run_refused.stderr)
        self.assertEqual(run_refused.stdout, file_refused.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
        self.assertEqual(list(tmp_dir.iterdir()), [])

        # Full batch tree in hosted artifact passes and reaches squash merge for head1.
        calls_log.write_text("", encoding="utf-8")
        run_ok = subprocess.run(
            ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", head2_sha],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(batch_tree),
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(run_ok.returncode, 0, run_ok.stdout + run_ok.stderr)
        self.assertIn(f"merge-pr: gate record ok for batch tree {batch_tree}", run_ok.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        merge_calls = [call for call in calls if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merge_calls), 1, calls)
        self.assertEqual(merge_calls[0][merge_calls[0].index("--match-head-commit") + 1], head1_sha)
        self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_h6_merge_pr_hosted_run_refuses_when_main_advances_during_download(self) -> None:
        env, calls_log, head_sha, initial_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h6-tmpdir"
        tmp_dir.mkdir()
        seed = self.root / "seed"
        old_body = self._valid_gate_body(initial_tree)

        run_res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=old_body,
                FAKE_ADVANCE_MAIN_SEED=str(seed),
                FAKE_REAL_GIT=REAL_GIT,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(run_res.returncode, 9, run_res.stdout + run_res.stderr)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
        self.assertEqual(list(tmp_dir.iterdir()), [])

        # Confirm the file form against the advanced main refuses with the exact same message.
        old_gate = self.root / "h6-old.gate"
        old_gate.write_text(old_body, encoding="utf-8")
        file_res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(old_gate)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(file_res.returncode, 9, file_res.stdout + file_res.stderr)
        self.assertEqual(run_res.stdout, file_res.stdout)

    def test_h7_merge_pr_hosted_run_sighup_cleans_tmpdir(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h7-tmpdir"
        tmp_dir.mkdir()
        marker = self.root / "h7-ready.marker"

        def _reset_sighup() -> None:
            signal.signal(signal.SIGHUP, signal.SIG_DFL)

        with subprocess.Popen(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_WAIT_MARKER=str(marker),
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=_reset_sighup,
        ) as proc:
            try:
                deadline = time.monotonic() + 10.0
                while not marker.exists():
                    self.assertIsNone(proc.poll(), "merge-pr exited before fake download wrote record")
                    self.assertLess(time.monotonic(), deadline, "timed out waiting for fake download")
                    time.sleep(0.02)
                created = list(tmp_dir.iterdir())
                self.assertEqual(len(created), 1, created)
                self.assertTrue(created[0].name.startswith("workro-merge-pr-"), created)
                proc.send_signal(signal.SIGHUP)
                proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)

        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(tmp_dir.iterdir()), [])
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_h8_merge_pr_hosted_run_strict_record_lines_and_size_cap(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h8-tmpdir"
        tmp_dir.mkdir()
        valid_body = self._valid_gate_body(merge_tree)
        padded_over_mib = valid_body + ("\n" * (1024 * 1024 + 64))

        bad_records = [
            (
                "extra-suite-jobs-line",
                "\n".join([
                    merge_tree,
                    "suite_jobs=2",
                    "10 passed in 1.00s",
                    "2 passed in 0.20s",
                    "leak=0",
                    "suite_seconds=5",
                ]) + "\n",
            ),
            ("extra-trailing-line", valid_body + "note=extra\n"),
            ("extra-blank-line", valid_body + "\n"),
            ("padded-over-1mib", padded_over_mib),
            (
                "malformed-summary-missing-duration",
                "\n".join([
                    merge_tree,
                    "10 passed",
                    "2 passed in 0.20s",
                    "leak=0",
                    "suite_seconds=5",
                ]) + "\n",
            ),
            (
                "malformed-summary-leading-junk",
                "\n".join([
                    merge_tree,
                    "prefix 10 passed in 1.00s",
                    "2 passed in 0.20s",
                    "leak=0",
                    "suite_seconds=5",
                ]) + "\n",
            ),
            (
                "malformed-summary-trailing-junk",
                "\n".join([
                    merge_tree,
                    "10 passed in 1.00s extra",
                    "2 passed in 0.20s",
                    "leak=0",
                    "suite_seconds=5",
                ]) + "\n",
            ),
            (
                "reordered-leak-and-seconds",
                "\n".join([
                    merge_tree,
                    "10 passed in 1.00s",
                    "2 passed in 0.20s",
                    "suite_seconds=5",
                    "leak=0",
                ]) + "\n",
            ),
        ]
        for label, body in bad_records:
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                body_file = self.root / f"h8-{label}.txt"
                body_file.write_text(body, encoding="utf-8")
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=dict(
                        env,
                        TMPDIR=str(tmp_dir),
                        FAKE_RUN_JSON=self._hosted_run_payload(),
                        FAKE_ARTIFACT_BODY_FILE=str(body_file),
                    ),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
                self.assertEqual(list(tmp_dir.iterdir()), [])

        # File form stays unchanged and still accepts a >1 MiB blank-padded valid record.
        calls_log.write_text("", encoding="utf-8")
        padded_file = self.root / "h8-file-padded.gate"
        padded_file.write_text(padded_over_mib, encoding="utf-8")
        file_res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(padded_file)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(file_res.returncode, 0, file_res.stdout + file_res.stderr)
        file_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(call[:2] == ["pr", "merge"] for call in file_calls), file_calls)

    def test_h9_merge_pr_without_run_preserves_usage_diagnostic(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        gate_file = self._write_gate_record(self.root / "h9.gate", merge_tree)
        res = subprocess.run(
            ["bash", str(MERGE_PR), "", head_sha, str(gate_file)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertEqual(
            res.stderr,
            "merge-pr: usage: WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<engine-checkout> "
            "merge-pr.sh <pr-number> <head-sha> <gate-record> [<other-batch-head>...]\n",
        )
        self.assertEqual(calls_log.read_text(encoding="utf-8"), "")

    def test_h10_merge_pr_hosted_run_refuses_duplicate_or_merged_heads_before_gh(self) -> None:
        env, calls_log, head1_sha, head2_sha, _, batch_tree = self._make_batch_merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "h10-tmpdir"
        tmp_dir.mkdir()
        seed = self.root / "seed-batch"
        main_sha = _git(seed, "rev-parse", "main", home=self.home)

        refused_cmds = [
            ("duplicate-pr-and-batch-head", ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", head1_sha]),
            ("duplicate-case-insensitive", ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", head1_sha.upper()]),
            ("duplicate-trailing-batch-heads", ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", head2_sha, head2_sha]),
            ("pr-head-already-in-main", ["bash", str(MERGE_PR), "42", main_sha, "--run", "7001"]),
            ("batch-head-already-in-main", ["bash", str(MERGE_PR), "42", head1_sha, "--run", "7001", main_sha]),
        ]
        for label, cmd in refused_cmds:
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                res = subprocess.run(
                    cmd,
                    env=dict(
                        env,
                        TMPDIR=str(tmp_dir),
                        FAKE_RUN_JSON=self._hosted_run_payload(),
                        FAKE_ARTIFACT_BODY=self._valid_gate_body(batch_tree),
                    ),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                self.assertEqual(calls_log.read_text(encoding="utf-8"), "")
                self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_s1_merge_pr_hosted_run_fetches_main_despite_narrow_refspec(self) -> None:
        env, calls_log, head_sha, initial_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        engine = Path(env["WORKRO_OPS_ENGINE"])
        seed = self.root / "seed"
        origin = Path(env["FAKE_ORIGIN"])
        tracking_ref = "refs/remotes/origin/main"
        initial_main = _git(engine, "rev-parse", tracking_ref, home=self.home)
        _git(
            engine, "config", "remote.origin.fetch", "+refs/heads/workro/*:refs/remotes/origin/workro/*",
            home=self.home,
        )
        _git(seed, "checkout", "-q", "main", home=self.home)
        (seed / "advance.txt").write_text("main moved\n", encoding="utf-8")
        _git(seed, "add", "advance.txt", home=self.home)
        _git(seed, "commit", "-q", "-m", "advance main", home=self.home)
        _git(seed, "push", "-q", "origin", "main", home=self.home)
        advanced_main = _git(origin, "rev-parse", "refs/heads/main", home=self.home)
        self.assertNotEqual(initial_main, advanced_main)
        self.assertEqual(_git(engine, "rev-parse", tracking_ref, home=self.home), initial_main)

        result = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(env, FAKE_RUN_JSON=self._hosted_run_payload(), FAKE_ARTIFACT_BODY=self._valid_gate_body(initial_tree)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn("!= merge result", result.stdout)
        self.assertEqual(_git(engine, "rev-parse", tracking_ref, home=self.home), advanced_main)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertIn(["api", f"repos/{SYNTH_REPO}/git/ref/heads/main", "--hostname", "github.com"], calls)
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_s1_merge_pr_hosted_run_refuses_git_github_main_mismatch(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()

        result = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_GITHUB_MAIN_SHA=head_sha,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn("fetched origin/main", result.stdout)
        self.assertIn("GitHub main", result.stdout)
        self.assertNotIn("gate record ok", result.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_s2_merge_pr_hosted_run_refuses_main_advance_after_gate_check(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        origin = Path(env["FAKE_ORIGIN"])
        initial_main = _git(origin, "rev-parse", "refs/heads/main", home=self.home)

        result = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_ADVANCE_MAIN_SEED=str(self.root / "seed"),
                FAKE_ADVANCE_MAIN_ON="reviews",
            ),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(_git(origin, "rev-parse", "refs/heads/main", home=self.home), initial_main)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn(f"gate record ok for tree {merge_tree}", result.stdout)
        self.assertIn("main moved before merge", result.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_s2_merge_pr_hosted_run_reports_main_advance_during_squash(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        origin = Path(env["FAKE_ORIGIN"])

        result = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_ADVANCE_MAIN_SEED=str(self.root / "seed"),
                FAKE_ADVANCE_MAIN_ON="merge",
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn("was merged, but squash", result.stdout)
        self.assertIn("inspect main", result.stdout)
        main_tree = _git(origin, "rev-parse", "refs/heads/main^{tree}", home=self.home)
        self.assertNotEqual(main_tree, merge_tree)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(call[:2] == ["pr", "merge"] for call in calls), 1, calls)

    def test_s2_merge_pr_hosted_run_checks_squash_tree_even_with_correct_parent(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        origin = Path(env["FAKE_ORIGIN"])
        initial_main = _git(origin, "rev-parse", "refs/heads/main", home=self.home)

        result = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_WRONG_SQUASH_TREE="yes",
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertIn("was merged, but squash", result.stdout)
        self.assertEqual(_git(origin, "rev-parse", "refs/heads/main^", home=self.home), initial_main)
        self.assertNotEqual(_git(origin, "rev-parse", "refs/heads/main^{tree}", home=self.home), merge_tree)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(call[:2] == ["pr", "merge"] for call in calls), 1, calls)

    def test_s3_merge_pr_hosted_run_requires_present_run_id_and_head_repository(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "s3-tmpdir"
        tmp_dir.mkdir()
        for label, overrides, token in (
            ("missing-run-id", {"id": None}, "run id"),
            ("missing-head-repository", {"head_repository": None}, "head_repository"),
        ):
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                payload = self._hosted_run_payload(**overrides)
                if overrides.get("id") is None:
                    parsed = json.loads(payload)
                    del parsed["id"]
                    payload = json.dumps(parsed)
                if overrides.get("head_repository") is None:
                    parsed = json.loads(payload)
                    del parsed["head_repository"]
                    payload = json.dumps(parsed)
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
                    env=dict(
                        env,
                        TMPDIR=str(tmp_dir),
                        FAKE_RUN_JSON=payload,
                        FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                    ),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                self.assertIn(token, res.stdout.lower())
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)
                self.assertEqual(list(tmp_dir.iterdir()), [])

    def test_s3_merge_pr_hosted_run_run_id_mismatch_refuses(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "s3-runid-tmpdir"
        tmp_dir.mkdir()
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(id=7002),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        self.assertIn("run id", res.stdout.lower())
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_s3_merge_pr_hosted_run_record_size_cap_refuses(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "s3-size-tmpdir"
        tmp_dir.mkdir()
        padded = self._valid_gate_body(merge_tree) + ("\n" * (1024 * 1024 + 64))
        body_file = self.root / "s3-oversize.txt"
        body_file.write_text(padded, encoding="utf-8")
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY_FILE=str(body_file),
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        self.assertIn("size limit", res.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_s3_merge_pr_hosted_run_second_ancestry_check_refuses(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        self._install_hosted_fake_gh()
        tmp_dir = self.root / "s3-ancestry-tmpdir"
        tmp_dir.mkdir()
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, "--run", "7001"],
            env=dict(
                env,
                TMPDIR=str(tmp_dir),
                FAKE_RUN_JSON=self._hosted_run_payload(),
                FAKE_ARTIFACT_BODY=self._valid_gate_body(merge_tree),
                FAKE_ADVANCE_MAIN_SEED=str(self.root / "seed"),
                FAKE_ADVANCE_MAIN_ON="off",
                FAKE_INCLUDE_HEAD_IN_MAIN_ON="download",
                FAKE_REAL_GIT=REAL_GIT,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        self.assertIn("already in origin/main", res.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_d1_merge_pr_denylist_refuses_with_counts_only(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        cfg = self._workro_config_dir(denylist_body=SYNTH_DENY_MARKER + "\n", name="workro-config-deny")
        gate = self._write_gate_record(self.root / "d1-clean.gate", merge_tree)
        clean_env = dict(env, WORKRO_CONFIG_DIR=str(cfg))
        res_ok = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(gate)],
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

        origin = Path(env["FAKE_ORIGIN"])
        seed = self.root / "seed"
        _git(seed, "checkout", "-q", "workro/feature", home=self.home)
        _git(seed, "commit", "-q", "--amend", "-m", SYNTH_DENY_MARKER, home=self.home)
        commit_head = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/feature", home=self.home)
        engine = Path(env["WORKRO_OPS_ENGINE"])
        _git(engine, "fetch", "-q", "origin", commit_head, home=self.home)
        commit_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", commit_head, home=self.home,
        ).splitlines()[0]
        commit_gate = self._write_gate_record(self.root / "d1-commit.gate", commit_tree)

        cases = [
            (
                "pr-title", {"FAKE_PR_TITLE": "prefix " + SYNTH_DENY_MARKER},
                "pr_title=1 pr_body=0 commits=0 tree_files=0", head_sha, gate,
            ),
            (
                "pr-body", {"FAKE_PR_BODY": "notes\n" + SYNTH_DENY_MARKER + "\n"},
                "pr_title=0 pr_body=1 commits=0 tree_files=0", head_sha, gate,
            ),
            ("commit-message", {}, "pr_title=0 pr_body=0 commits=1 tree_files=0", commit_head, commit_gate),
        ]
        for label, extra, expected_counts, case_head, case_gate in cases:
            with self.subTest(case=label):
                calls_log.write_text("", encoding="utf-8")
                res = subprocess.run(
                    ["bash", str(MERGE_PR), "42", case_head, str(case_gate)],
                    env={**clean_env, **extra, "FAKE_PR_HEAD": case_head},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
                deny_lines = [line for line in res.stdout.splitlines() if "denylist refused" in line.lower()]
                self.assertEqual(len(deny_lines), 1, res.stdout)
                self.assertEqual(deny_lines[0], f"merge-pr: denylist refused: {expected_counts}")
                self.assertNotIn(SYNTH_DENY_MARKER, res.stdout)
                calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

        _git(seed, "checkout", "-q", "workro/feature", home=self.home)
        (seed / "feature.txt").write_text(SYNTH_DENY_MARKER + "\n", encoding="utf-8")
        _git(seed, "add", "feature.txt", home=self.home)
        _git(seed, "commit", "-q", "--amend", "-m", "Update feature file", home=self.home)
        marked_head = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/feature", home=self.home)
        engine = Path(env["WORKRO_OPS_ENGINE"])
        _git(engine, "fetch", "-q", "origin", marked_head, home=self.home)
        marked_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", marked_head, home=self.home,
        ).splitlines()[0]
        marked_gate = self._write_gate_record(self.root / "d1-tree.gate", marked_tree)
        calls_log.write_text("", encoding="utf-8")
        tree_res = subprocess.run(
            ["bash", str(MERGE_PR), "42", marked_head, str(marked_gate)],
            env=dict(clean_env, FAKE_PR_HEAD=marked_head),
            capture_output=True,
            text=True,
        )
        self.assertEqual(tree_res.returncode, 9, tree_res.stdout + tree_res.stderr)
        deny_lines = [line for line in tree_res.stdout.splitlines() if "denylist refused" in line.lower()]
        self.assertEqual(len(deny_lines), 1, tree_res.stdout)
        self.assertEqual(deny_lines[0], "merge-pr: denylist refused: pr_title=0 pr_body=0 commits=0 tree_files=1")
        self.assertNotIn(SYNTH_DENY_MARKER, tree_res.stdout)
        blob = _git(engine, "show", f"{marked_head}:feature.txt", home=self.home)
        self.assertIn(SYNTH_DENY_MARKER, blob)

    def test_d1_merge_pr_denylist_tree_filename_with_tab(self) -> None:
        env, calls_log, _, _ = self._merge_fixture()
        cfg = self._workro_config_dir(denylist_body=SYNTH_DENY_MARKER + "\n", name="workro-config-tab")
        seed = self.root / "seed"
        engine = Path(env["WORKRO_OPS_ENGINE"])
        filename = "feature\tfile.txt"
        (seed / filename).write_text(SYNTH_DENY_MARKER + "\n", encoding="utf-8")
        _git(seed, "add", filename, home=self.home)
        _git(seed, "commit", "-q", "-m", "Add feature file", home=self.home)
        marked_head = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "origin", "workro/feature", home=self.home)
        _git(engine, "fetch", "-q", "origin", marked_head, home=self.home)
        marked_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", marked_head, home=self.home,
        ).splitlines()[0]
        gate = self._write_gate_record(self.root / "d1-tab.gate", marked_tree)

        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", marked_head, str(gate)],
            env=dict(env, WORKRO_CONFIG_DIR=str(cfg), FAKE_PR_HEAD=marked_head),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        self.assertIn(
            "merge-pr: denylist refused: pr_title=0 pr_body=0 commits=0 tree_files=1",
            res.stdout.splitlines(),
        )
        self.assertNotIn(SYNTH_DENY_MARKER, res.stdout + res.stderr)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_d2_merge_pr_denylist_tree_non_ascii_filename_and_binary_blob(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        cfg = self._workro_config_dir(denylist_body=SYNTH_DENY_MARKER + "\n", name="workro-config-d2")
        gate = self._write_gate_record(self.root / "d2.gate", merge_tree)
        clean_env = dict(env, WORKRO_CONFIG_DIR=str(cfg))
        origin = Path(env["FAKE_ORIGIN"])
        seed = self.root / "seed"
        engine = Path(env["WORKRO_OPS_ENGINE"])

        _git(seed, "checkout", "-q", "workro/feature", home=self.home)
        cafe_name = "caf\u00e9.txt"
        (seed / cafe_name).write_text(SYNTH_DENY_MARKER + "\n", encoding="utf-8")
        (seed / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe")
        _git(seed, "add", "-A", home=self.home)
        _git(seed, "commit", "-q", "--amend", "--no-edit", home=self.home)
        marked_head = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/feature", home=self.home)
        _git(engine, "fetch", "-q", "origin", marked_head, home=self.home)
        marked_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", marked_head, home=self.home,
        ).splitlines()[0]
        marked_gate = self._write_gate_record(self.root / "d2-tree.gate", marked_tree)
        calls_log.write_text("", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", marked_head, str(marked_gate)],
            env=dict(clean_env, FAKE_PR_HEAD=marked_head),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        deny_lines = [line for line in res.stdout.splitlines() if "denylist refused" in line.lower()]
        self.assertEqual(len(deny_lines), 1, res.stdout)
        self.assertIn("tree_files=", deny_lines[0])
        self.assertNotIn(SYNTH_DENY_MARKER, res.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_d3_merge_pr_denylist_commit_line_match_and_deep_history(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        cfg = self._workro_config_dir(
            denylist_body="re:^" + SYNTH_DENY_MARKER + "$\n",
            name="workro-config-d3",
        )
        origin = Path(env["FAKE_ORIGIN"])
        seed = self.root / "seed"
        engine = Path(env["WORKRO_OPS_ENGINE"])

        _git(seed, "checkout", "-q", "workro/feature", home=self.home)
        for idx in range(30):
            (seed / f"layer{idx}.txt").write_text(f"layer {idx}\n", encoding="utf-8")
            _git(seed, "add", f"layer{idx}.txt", home=self.home)
            _git(seed, "commit", "-q", "-m", f"layer {idx}", home=self.home)
        _git(seed, "commit", "-q", "--allow-empty", "-m", f"subject\n\n{SYNTH_DENY_MARKER}\n", home=self.home)
        deep_head = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/feature", home=self.home)
        _git(engine, "fetch", "-q", "origin", "main", deep_head, home=self.home)
        deep_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", deep_head, home=self.home,
        ).splitlines()[0]
        deep_gate = self._write_gate_record(self.root / "d3-deep.gate", deep_tree)
        clean_env = dict(env, WORKRO_CONFIG_DIR=str(cfg))
        calls_log.write_text("", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", deep_head, str(deep_gate)],
            env=dict(clean_env, FAKE_PR_HEAD=deep_head),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        deny_lines = [line for line in res.stdout.splitlines() if "denylist refused" in line.lower()]
        self.assertEqual(len(deny_lines), 1, res.stdout)
        self.assertIn("commits=", deny_lines[0])
        self.assertNotIn(SYNTH_DENY_MARKER, res.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_d4_merge_pr_denylist_batch_scans_first_tree_not_combined(self) -> None:
        env, calls_log, head1_sha, head2_sha, single_tree, batch_tree = self._make_batch_merge_fixture()
        cfg = self._workro_config_dir(denylist_body=SYNTH_DENY_MARKER + "\n", name="workro-config-d4")
        origin = Path(env["FAKE_ORIGIN"])
        seed = self.root / "seed-batch"
        engine = Path(env["WORKRO_OPS_ENGINE"])

        _git(seed, "checkout", "-q", "workro/head1", home=self.home)
        (seed / "head1.txt").write_text(SYNTH_DENY_MARKER + "\n", encoding="utf-8")
        _git(seed, "add", "head1.txt", home=self.home)
        _git(seed, "commit", "-q", "--amend", "--no-edit", home=self.home)
        marked_head1 = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/head1", home=self.home)

        _git(seed, "checkout", "-q", "workro/head2", home=self.home)
        _git(seed, "merge", "-q", "--no-edit", marked_head1, home=self.home)
        (seed / "head1.txt").write_text("cleaned up\n", encoding="utf-8")
        _git(seed, "add", "head1.txt", home=self.home)
        _git(seed, "commit", "-q", "--amend", "--no-edit", home=self.home)
        marked_head2 = _git(seed, "rev-parse", "HEAD", home=self.home)
        _git(seed, "push", "-q", "--force", "origin", "workro/head2", home=self.home)

        _git(engine, "fetch", "-q", "origin", marked_head1, marked_head2, home=self.home)
        marked_single_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", marked_head1, home=self.home,
        ).splitlines()[0]
        marked_batch_tree = _git(
            engine, "merge-tree", "--write-tree", "origin/main", marked_head2, home=self.home,
        ).splitlines()[0]
        self.assertNotEqual(marked_single_tree, marked_batch_tree)

        batch_gate = self._write_gate_record(self.root / "d4-batch.gate", marked_batch_tree)
        clean_env = dict(env, WORKRO_CONFIG_DIR=str(cfg), FAKE_PR_HEAD=marked_head1)
        calls_log.write_text("", encoding="utf-8")
        res = subprocess.run(
            ["bash", str(MERGE_PR), "42", marked_head1, str(batch_gate), marked_head2],
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 9, res.stdout + res.stderr)
        deny_lines = [line for line in res.stdout.splitlines() if "denylist refused" in line.lower()]
        self.assertEqual(len(deny_lines), 1, res.stdout)
        self.assertIn("tree_files=", deny_lines[0])
        self.assertNotIn(SYNTH_DENY_MARKER, res.stdout)
        calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls), calls)

    def test_d5_merge_pr_denylist_missing_tree_object_refuses(self) -> None:
        env, _, head_sha, _ = self._merge_fixture()
        cfg = self._workro_config_dir(denylist_body=SYNTH_DENY_MARKER + "\n", name="workro-config-d5")
        engine = Path(env["WORKRO_OPS_ENGINE"])
        base_sha = _git(engine, "rev-parse", "origin/main", home=self.home)
        blob_sha = _git(engine, "rev-parse", f"{head_sha}:feature.txt", home=self.home)

        def pre_check():
            return subprocess.run(
                ["bash", str(MERGE_PR), "42", head_sha, "--pre-check-only", base_sha],
                env=dict(env, WORKRO_CONFIG_DIR=str(cfg)),
                capture_output=True,
                text=True,
            )

        res_ok = pre_check()
        self.assertEqual((res_ok.returncode, res_ok.stdout), (0, ""), res_ok.stderr)
        (engine / ".git" / "objects" / blob_sha[:2] / blob_sha[2:]).unlink()
        res = pre_check()
        self.assertEqual(
            (res.returncode, res.stdout),
            (9, "merge-pr: cannot scan merge tree for denylist\n"),
            res.stderr,
        )

    def test_d1_merge_pr_denylist_missing_or_unreadable_refuses(self) -> None:
        env, calls_log, head_sha, merge_tree = self._merge_fixture()
        gate = self._write_gate_record(self.root / "d1-missing.gate", merge_tree)

        missing_cfg = self._workro_config_dir(denylist_body="__missing__", name="workro-config-missing")
        res_missing = subprocess.run(
            ["bash", str(MERGE_PR), "42", head_sha, str(gate)],
            env=dict(env, WORKRO_CONFIG_DIR=str(missing_cfg)),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_missing.returncode, 9, res_missing.stdout + res_missing.stderr)
        self.assertIn("denylist", res_missing.stdout.lower())
        missing_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in missing_calls), missing_calls)

        unreadable_cfg = self.root / "workro-config-unreadable"
        unreadable_cfg.mkdir()
        deny_path = unreadable_cfg / "denylist.txt"
        deny_path.write_text(SYNTH_DENY_MARKER + "\n", encoding="utf-8")
        deny_path.chmod(0o000)
        try:
            res_unreadable = subprocess.run(
                ["bash", str(MERGE_PR), "42", head_sha, str(gate)],
                env=dict(env, WORKRO_CONFIG_DIR=str(unreadable_cfg)),
                capture_output=True,
                text=True,
            )
        finally:
            deny_path.chmod(0o600)
        self.assertEqual(res_unreadable.returncode, 9, res_unreadable.stdout + res_unreadable.stderr)
        self.assertIn("denylist", res_unreadable.stdout.lower())


if __name__ == "__main__":
    unittest.main()
