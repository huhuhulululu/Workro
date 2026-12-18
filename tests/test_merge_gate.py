import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.test_boundary import (
    _parse_yaml_mapping_sequence,
    _prepare_yaml_lines,
    _split_yaml_key_value,
    _strip_yaml_scalar,
)


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/ci/merge_gate.sh"
WORKFLOW = ROOT / ".github/workflows/merge-gate.yml"
IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture")
STUB = """\
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
if args[:2] == ["-m", "pytest"]:
    phase = "serial" if "tests/test_workro_run.py" in args else "suite"
    if phase == "suite":
        assert "tests" in args and "--ignore=tests/test_workro_run.py" in args
    else:
        assert "tests" not in args and "-n" not in args
    (report,) = [arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")]
    skipped = os.environ.get("SKIP_PHASE") == phase
    skip = "<skipped/>" if skipped else ""
    Path(report).write_text(f'<testsuite><testcase name="synthetic">{skip}</testcase></testsuite>')
elif args[-1:] == ["scripts/leak_scan.py"]:
    phase = "leak"
else:
    os.execv(os.environ["REAL_PYTHON"], [os.environ["REAL_PYTHON"], *args])

assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"]).returncode == 1
for config in ("user.name", "user.email"):
    assert subprocess.run(["git", "config", "--get", config]).returncode == 1
assert subprocess.run(["git", "var", "GIT_AUTHOR_IDENT"], capture_output=True).returncode != 0
parents = subprocess.check_output(["git", "show", "-s", "--format=%P"], text=True).strip()
with Path(os.environ["PHASE_LOG"]).open("a") as log:
    print(phase, parents, file=log)
failed = os.environ.get("FAIL_PHASE") == phase
if phase != "leak" and os.environ.get("SILENT_PHASE") != phase:
    summary = {"suite": "2 passed", "serial": "1 passed"}[phase]
    if failed:
        summary = "1 failed"
    elif skipped:
        summary = "1 skipped"
    print(f"{summary} in 0.01s")
sys.exit(1 if failed else 0)
"""


class MergeGateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.repo = directory / "repo"
        self.repo.mkdir()
        self.record = directory / "record"
        self.phase_log = directory / "phases"
        tools = directory / "bin"
        tools.mkdir()
        stub = tools / "python"
        stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
        stub.chmod(0o755)
        (tools / "python3").symlink_to(stub.name)
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.defpath}",
            "HOME": str(directory),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
            "REAL_PYTHON": sys.executable,
            "PHASE_LOG": str(self.phase_log),
            "WORKRO_GATE_RECORD": str(self.record),
        }
        self.git("init", "-q", "--template=")
        self.base = self.commit("base.txt", "base")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, name, content, parent=None):
        if parent is not None:
            self.git("checkout", "-q", "--detach", parent)
        (self.repo / name).write_text(content + "\n", encoding="utf-8")
        self.git("add", "--", name)
        self.git(*IDENTITY, "commit", "-qm", content)
        return self.git("rev-parse", "HEAD")

    def gate(self, *args, **extra_env):
        return subprocess.run(
            ["bash", str(GATE), *args], cwd=self.repo, env={**self.env, **extra_env},
            capture_output=True, text=True, timeout=30,
        )

    def test_g1_records_the_complete_ordered_merge(self):
        first = self.commit("first.txt", "first", self.base)
        second = self.commit("second.txt", "second", self.base)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("checkout", first, "--", "first.txt")
        self.git("checkout", second, "--", "second.txt")
        expected_tree = self.git("write-tree")
        self.git("reset", "--hard", self.base)
        (self.repo / "first.txt").write_text("uncommitted\n", encoding="utf-8")

        result = self.gate(self.base, first, second, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture")

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[:4], [expected_tree, "2 passed in 0.01s", "1 passed in 0.01s", "leak=0"])
        self.assertRegex(lines[4], r"^suite_seconds=\d+$")
        self.assertEqual(len(lines), 5)
        self.assertEqual(
            self.phase_log.read_text(encoding="utf-8").splitlines(),
            [f"{phase} {first} {second}" for phase in ("suite", "serial", "leak")],
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "?? first.txt")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_g2_conflict_names_the_second_head_without_a_tree(self):
        first = self.commit("base.txt", "first", self.base)
        second = self.commit("base.txt", "second", self.base)
        self.record.write_text(first + "\n", encoding="utf-8")

        result = self.gate(self.base, first, second)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"merge failed for head {second}", result.stderr)
        self.assertFalse(self.record.exists() and self.record.read_bytes())
        self.assertFalse(self.phase_log.exists())
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_g3_each_failed_phase_stays_red_and_leaves_a_record(self):
        head = self.commit("head.txt", "head", self.base)
        tree = self.git("rev-parse", "HEAD^{tree}")
        for phase, index, failure in (
            ("suite", 1, "1 failed in 0.01s"),
            ("serial", 2, "1 failed in 0.01s"),
            ("leak", 3, "leak=1"),
        ):
            with self.subTest(phase=phase):
                result = self.gate(self.base, head, FAIL_PHASE=phase)

                self.assertNotEqual(result.returncode, 0)
                lines = self.record.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 5)
                self.assertEqual(lines[0], tree)
                self.assertEqual(lines[index], failure)
                self.assertRegex(lines[4], r"^suite_seconds=\d+$")
                self.assertEqual(
                    self.phase_log.read_text(encoding="utf-8").splitlines(),
                    [f"{item} {self.base}" for item in ("suite", "serial", "leak")],
                )
                self.phase_log.unlink()

    def test_g3_a_successful_pytest_exit_with_a_skip_stays_red(self):
        head = self.commit("head.txt", "head", self.base)

        result = self.gate(self.base, head, SKIP_PHASE="serial")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("skipped tests are forbidden", result.stderr)
        self.assertIn("failed", self.record.read_text(encoding="utf-8").splitlines()[2])

    def test_g3_a_missing_pytest_summary_cannot_be_green(self):
        head = self.commit("head.txt", "head", self.base)

        result = self.gate(self.base, head, SILENT_PHASE="suite")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("suite failed (missing pytest summary", self.record.read_text(encoding="utf-8"))

    def test_g4_refuses_every_invalid_input_before_merging(self):
        first = self.commit("base.txt", "first", self.base)
        self.commit("base.txt", "other", self.base)
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.git(*IDENTITY, "tag", "-am", "fixture", "fixture-tag")
        tag = self.git("rev-parse", "fixture-tag")
        invalid = (
            (), (self.base,), ("", first), (self.base, ""),
            ("--help", first), (self.base, first, first[:12]),
            (self.base, first, "a" * 40), (self.base, first, tree), (self.base, first, tag),
        )
        prior = self.git("rev-parse", "HEAD")
        for args in invalid:
            with self.subTest(args=args):
                self.record.write_text(prior + "\n", encoding="utf-8")

                result = self.gate(*args)

                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertFalse(self.record.exists() and self.record.read_bytes())
                self.assertFalse(self.phase_log.exists())
                self.assertEqual(self.git("rev-parse", "HEAD"), prior)
                self.assertNotIn("Fast-forward", result.stdout)


class MergeGateWorkflowTests(unittest.TestCase):
    def test_g5_workflow_boundary(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)

        def children(block, key):
            (start,) = [index for index, (indent, value) in enumerate(block) if
                        indent == block[0][0] and _split_yaml_key_value(value) == (key, "")]
            end = next((index for index in range(start + 1, len(block))
                        if block[index][0] <= block[start][0]), len(block))
            return block[start + 1:end]

        def mapping(block):
            entries = [_split_yaml_key_value(value) for indent, value in block if indent == block[0][0]]
            result = {key: _strip_yaml_scalar(value) for key, value in entries}
            self.assertEqual(len(result), len(entries))
            return result

        triggers = children(lines, "on")
        self.assertEqual(mapping(triggers), {"workflow_dispatch": ""})
        inputs = children(children(triggers, "workflow_dispatch"), "inputs")
        self.assertEqual(mapping(inputs), {"base_sha": "", "head_shas": ""})
        for name in mapping(inputs):
            settings = mapping(children(inputs, name))
            self.assertEqual(settings["required"], "true")
            self.assertEqual(settings["type"], "string")
        self.assertEqual(mapping(children(lines, "permissions")), {"contents": "read"})
        env = mapping(children(lines, "env"))
        self.assertEqual(env, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
        jobs = children(lines, "jobs")
        self.assertEqual(mapping(jobs), {"merge-gate": ""})
        job = children(jobs, "merge-gate")
        self.assertEqual(mapping(job)["runs-on"], "ubuntu-latest")
        for forbidden in ("permissions", "environment", "continue-on-error"):
            self.assertNotIn(forbidden, mapping(job))
        steps = _parse_yaml_mapping_sequence(children(job, "steps"))
        self.assertTrue(all("continue-on-error" not in step for step in steps))
        (upload,) = [step for step in steps if any(
            use.startswith("actions/upload-artifact@") for use in step.get("uses", [])
        )]
        self.assertEqual(upload["if"], ["${{ always() }}"])
        self.assertIn("name: merge-gate-record", [value for _, value in lines])
        self.assertNotIn("secrets.", text)
        self.assertNotIn("actions/cache", text)
