"""Smoke tests for scripts/ops/* using local fakes and temporary git repos only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
OPS_DIR = REPO_ROOT / "scripts" / "ops"
MERGE_PR = OPS_DIR / "merge-pr.sh"
LOAD_GATE = OPS_DIR / "load-gate.sh"
PREMISE_SCAN = OPS_DIR / "premise-scan.py"
SUITE2 = OPS_DIR / "suite2.sh"
LAUNCH_GUARD = OPS_DIR / "launch-guard.sh"

SYNTH_REPO = "example-org/demo"
SYNTH_HOST = "ops-suite.invalid"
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
        _, engine, _, head_sha = self._make_origin_and_clone()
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
if args[:1] == ["api"] and args[1] == "repos/" + os.environ["WORKRO_OPS_REPO"] + "/pulls/42":
    print(json.dumps({{
        "number": 42,
        "state": "open",
        "merged": False,
        "base": {{"ref": "main", "repo": {{"full_name": os.environ["WORKRO_OPS_REPO"]}}}},
        "head": {{"sha": os.environ["FAKE_PR_HEAD"]}},
    }}))
    sys.exit(0)
sys.stderr.write("unexpected gh invocation: " + repr(args) + "\\n")
sys.exit(1)
""",
        )

        env = self._base_env(
            WORKRO_OPS_REPO=SYNTH_REPO,
            WORKRO_OPS_ENGINE=str(engine),
            FAKE_GH_CALLS=str(calls_log),
            FAKE_PR_HEAD=head_sha,
            FAKE_THREADS_RESOLVED="yes",
        )
        return env, calls_log, head_sha, merge_tree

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


if __name__ == "__main__":
    unittest.main()
