from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from tests.test_boundary import (
    _parse_yaml_mapping_sequence,
    _prepare_yaml_lines,
    _split_yaml_key_value,
    _strip_yaml_scalar,
)
from workro.ship import GATE_SUMMARY


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/ci/merge_gate.sh"
WORKFLOW = ROOT / ".github/workflows/merge-gate.yml"
SERIAL_FILE = "tests/test_workro_run.py"
PART_COUNT = 8
SERIAL_INDEXES = (0, 1)
FILE_INDEXES = range(2, PART_COUNT)
# The five hosted record checks of scripts/ops/merge-pr.sh, in line order.
HOSTED_SUMMARY = (
    r"[1-9][0-9]* passed"
    r"(?:, [1-9][0-9]* (?:skipped|deselected|xfailed|xpassed|warnings?))*"
    r" in [0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?"
)
HOSTED_LINES = (r"[0-9a-f]{40}", HOSTED_SUMMARY, HOSTED_SUMMARY, r"leak=0", r"suite_seconds=(?:0|[1-9][0-9]*)")
IDENTITY = ("-c", "user.name=Fixture", "-c", "user.email=fixture")
STUB = """\
import ast
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
hosted = "WORKRO_GATE_MODE" in os.environ
count = 0


def node_ids(path):
    if path == "tests/test_workro_run.py":
        return [f"{path}::Serial::test_one", f"{path}::Serial::test_two"] if Path(path).exists() else []

    def collect(body, parent):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                yield f"{parent}::{node.name}"
            elif isinstance(node, ast.ClassDef):
                bases = {base.id if isinstance(base, ast.Name) else getattr(base, "attr", None) for base in node.bases}
                if node.name.startswith("Test") or bases.intersection({"TestCase", "IsolatedAsyncioTestCase"}):
                    yield from collect(node.body, f"{parent}::{node.name}")

    return list(collect(ast.parse(Path(path).read_text(encoding="utf-8")).body, path))


if hosted and args[:2] == ["-m", "pytest"] and "--collect-only" in args:
    phase = "collect"
    assert {"-q", "--color=no"} < set(args) and "no:cacheprovider" in args
    if "tests" in args:
        assert "--ignore=tests/test_workro_run.py" in args
        paths = sorted(str(path) for path in Path("tests").rglob("test_*.py"))
        paths = [path for path in paths if path != "tests/test_workro_run.py"]
    else:
        paths = ["tests/test_workro_run.py"]
    for path in paths:
        print("\\n".join(node_ids(path)))
    if os.environ.get("SKIP_PHASE") == "collect":
        print("SKIPPED [1] tests/test_gone.py:1: synthetic")
elif hosted and args[:2] == ["-m", "pytest"]:
    share = [arg for arg in args if arg.startswith("tests/")]
    phase = "serial" if share[0].startswith("tests/test_workro_run.py::") else "suite"
    if phase == "suite":
        assert "-n auto --dist loadfile" in " ".join(args) and not any("::" in arg for arg in share)
    else:
        assert "-n" not in args and all(arg.startswith("tests/test_workro_run.py::") for arg in share)
    (report,) = [arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")]
    skipped = os.environ.get("SKIP_PHASE") == phase
    cases = ""
    for arg in share:
        path, *middle, name = (arg if "::" in arg else node_ids(arg)[0]).split("::")
        classname = ".".join([path[:-3].replace("/", "."), *middle])
        skip = '<skipped type="pytest.skip"/>' if skipped else ""
        cases += f'<testcase classname="{classname}" name="{name}">{skip}</testcase>'
    Path(report).write_text(f"<testsuite>{cases}</testsuite>")
    count = len(share)
elif args[:2] == ["-m", "pytest"]:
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
if phase not in ("leak", "collect") and os.environ.get("SILENT_PHASE") != phase:
    summary = f"{count} passed" if hosted else {"suite": "2 passed", "serial": "1 passed"}[phase]
    if failed:
        summary = "1 failed"
    elif skipped:
        summary = "1 skipped"
    print(f"{summary} in 0.01s")
sys.exit(1 if failed else 0)
"""


class MergeGateFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(os.path.realpath(temporary.name))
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
            ["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True, timeout=30
        ).stdout.strip()

    def commit(self, name, content, parent=None):
        if parent is not None:
            self.git("checkout", "-q", "--detach", parent)
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(content + "\n", encoding="utf-8")
        self.git("add", "--", name)
        self.git(*IDENTITY, "commit", "-qm", content)
        return self.git("rev-parse", "HEAD")

    def gate(self, *args, **extra_env):
        return subprocess.run(
            ["bash", str(GATE), *args], cwd=self.repo, env={**self.env, **extra_env},
            capture_output=True, text=True, timeout=30,
        )


class MergeGateTests(MergeGateFixture):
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


class HostedMergeGateTests(MergeGateFixture):
    """Drive plan, part, and join the way the hosted jobs do."""

    def setUp(self):
        super().setUp()
        self.directory = self.repo.parent
        self.plan_path = self.directory / "plan.json"
        self.stamp_path = self.directory / "plan.json.started"
        self.results = self.directory / "results"
        self.started_at = int(time.time()) - 7

    def suite(self, *names):
        """Commit one-test files plus the serial file on the base and return the head."""
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        for name in names:
            (self.repo / f"tests/test_{name}.py").write_text(f"def test_{name}():\n    pass\n", encoding="utf-8")
        (self.repo / SERIAL_FILE).write_text("# two synthetic cases\n", encoding="utf-8")
        self.git("add", "--", "tests")
        self.git(*IDENTITY, "commit", "-qm", "suite")
        return self.git("rev-parse", "HEAD")

    def hosted(self, mode, *heads, script=GATE, **extra_env):
        env = {**self.env, "WORKRO_GATE_MODE": mode, "WORKRO_GATE_PLAN": str(self.plan_path),
               "WORKRO_GATE_RUN_ID": "41", "WORKRO_GATE_RUN_ATTEMPT": "2",
               "WORKRO_GATE_STARTED_AT": str(self.started_at), "WORKRO_GATE_RESULTS": str(self.results),
               **extra_env}
        if mode != "join":
            del env["WORKRO_GATE_RECORD"]
        return subprocess.run(["bash", str(script), self.base, *heads], cwd=self.repo, env=env,
                              capture_output=True, text=True, timeout=30)

    def plan(self, *heads, **options):
        result = self.hosted("plan", *heads, **options)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(self.plan_path.read_text(encoding="utf-8"))

    def parts(self, *heads, **options):
        return [self.hosted("part", *heads, WORKRO_GATE_PART=str(index), **options).returncode
                for index in range(PART_COUNT)]

    def passing_parts(self, *heads):
        self.plan(*heads)
        self.assertEqual(self.parts(*heads), [0] * PART_COUNT)

    def read(self, index):
        return json.loads((self.results / f"{index}.json").read_text(encoding="utf-8"))

    def write(self, path, value):
        path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

    def assert_red_join(self, *heads, reason):
        self.record.write_text("stale\n", encoding="utf-8")
        result = self.hosted("join", *heads)
        self.assertNotEqual(result.returncode, 0)
        lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], "^merge-gate: ")
        self.assertIn(reason, lines[0])
        self.assertIn(lines[0], result.stderr)

    def assert_red_after(self, head, reason, tamper):
        """Join a copy of the passing results that tamper changed, then restore them."""
        saved = self.directory / "saved"
        shutil.copytree(self.results, saved)
        tamper()
        self.assert_red_join(head, reason=reason)
        shutil.rmtree(self.results)
        saved.rename(self.results)

    def changed(self, part, /, **fields):
        return lambda: self.write(self.results / f"{part}.json", {**self.read(part), **fields})

    def pytest_phases(self):
        if not self.phase_log.exists():
            return []
        return [line.split()[0] for line in self.phase_log.read_text(encoding="utf-8").splitlines()]

    def test_a_all_parts_pass_and_join_writes_the_summed_record(self):
        head = self.suite("alpha")
        self.passing_parts(head)

        result = self.hosted("join", head)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        text = self.record.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual(text, "\n".join(lines) + "\n")
        finished = max(self.read(index)["finished_at"] for index in range(PART_COUNT))
        self.assertEqual(lines, [
            self.git("rev-parse", f"{head}^{{tree}}"), "1 passed in 0.01s", "2 passed in 0.02s", "leak=0",
            f"suite_seconds={finished - self.started_at}",
        ])
        for line, expression in zip(lines, HOSTED_LINES):
            self.assertRegex(line, re.compile(rf"\A(?:{expression})\Z"))
        for line in lines[1:3]:
            self.assertIsNotNone(GATE_SUMMARY.fullmatch(line))
        self.assertEqual(self.pytest_phases(), ["collect", "collect", "serial", "serial", "suite", "leak"])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

        # Clauses, long clocks, and the seconds are summed, and only passing lines are.
        self.changed(0, serial_summary="1 passed, 2 deselected, 1 warning in 61.50s (0:01:01)")()
        self.assertEqual(self.hosted("join", head).returncode, 0)
        self.assertEqual(self.record.read_text(encoding="utf-8").splitlines()[2],
                         "2 passed, 2 deselected, 1 warning in 61.51s")
        self.changed(1, serial_summary="1 passed, 3 warnings in 0.01s")()
        self.assertEqual(self.hosted("join", head).returncode, 0)
        self.assertEqual(self.record.read_text(encoding="utf-8").splitlines()[2],
                         "2 passed, 2 deselected, 4 warnings in 61.51s")

    def test_b_lost_failed_or_repeated_parts_are_red(self):
        head = self.suite("alpha")
        self.passing_parts(head)
        part = self.results / "3.json"
        for name, reason, tamper in (
            ("missing", "missing part result", part.unlink),
            ("failed", "part 3 did not pass", self.changed(3, status="failed")),
            ("cancelled", "part 3 did not pass", self.changed(3, status="cancelled")),
            ("unreadable", "part 3 is missing or unreadable", lambda: part.write_text("{", encoding="utf-8")),
            ("attempt", "another run or attempt", self.changed(3, run_attempt="1")),
            ("run", "another run or attempt", self.changed(3, run_id="40")),
            ("index", "another index", self.changed(3, index=4)),
            ("repeated", "repeated or unknown", lambda: shutil.copy(part, self.results / "3 (1).json")),
        ):
            with self.subTest(name=name):
                self.assert_red_after(head, reason, tamper)
        stamp = json.loads(self.stamp_path.read_text(encoding="utf-8"))
        for name, reason, fields in (
            ("negative", "before the start stamp", {"started_at": int(time.time()) + 1000}),
            ("text", "not an integer", {"started_at": "1"}),
            ("attempt", "start stamp is from another", {"run_attempt": "1"}),
        ):
            with self.subTest(stamp=name):
                self.write(self.stamp_path, {**stamp, **fields})
                self.assert_red_join(head, reason=reason)
        self.stamp_path.unlink()
        self.assert_red_join(head, reason="start stamp is missing")

    def test_a_second_execution_of_a_part_keeps_the_join_red(self):
        head = self.suite("alpha")
        self.plan(head)
        for phase in ("suite", ""):
            with self.subTest(first_execution=phase or "passing"):
                self.results = self.directory / (phase or "passing")
                expected = [0] * PART_COUNT
                expected[2] = int(phase == "suite")
                self.assertEqual(self.parts(head, FAIL_PHASE=phase), expected)
                original = self.read(2)
                self.phase_log.unlink()

                retry = self.hosted("part", head, WORKRO_GATE_PART="2")

                self.assertNotEqual(retry.returncode, 0)
                self.assertEqual(self.pytest_phases(), [])
                self.assertEqual(self.read(2), original)
                self.assert_red_join(head, reason="repeated")

    def test_c_another_tree_is_red_and_runs_no_pytest(self):
        head = self.suite("alpha")
        self.passing_parts(head)
        self.assert_red_after(head, "part 2 ran another tree", self.changed(2, tree="a" * 40))

        other = self.commit("other.txt", "other", head)
        self.phase_log.unlink()
        self.results = self.directory / "wrong-tree-results"
        result = self.hosted("part", other, WORKRO_GATE_PART="2")

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pytest_phases(), [])
        written = self.read(2)
        self.assertEqual((written["status"], written["tree"]),
                         ("failed", self.git("rev-parse", f"{other}^{{tree}}")))
        self.assert_red_join(other, reason="merged tree differs from the plan tree")

    def test_d_uncovered_and_repeated_tests_are_red(self):
        head = self.suite("alpha")
        self.passing_parts(head)
        case = self.read(2)["junit"]
        self.assertEqual(len(case), 1)
        for name, index, junit in (("absent", 2, []), ("two parts", 3, case), ("twice", 2, case * 2)):
            with self.subTest(name=name):
                self.assert_red_after(head, "not exactly its assigned tests", self.changed(index, junit=junit))
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        plan["parts"][2]["files"] = []
        self.write(self.plan_path, plan)
        self.assert_red_join(head, reason="plan files are not a partition")

    def test_e_skips_and_missing_summaries_are_red(self):
        head = self.suite("alpha")
        self.plan(head)
        for name, extra, reason in (
            ("skip", {"SKIP_PHASE": "suite"}, "part 2 did not pass"),
            ("silent", {"SILENT_PHASE": "suite"}, "part 2 did not pass"),
            ("serial", {"SKIP_PHASE": "serial"}, "part 0 did not pass"),
        ):
            with self.subTest(name=name):
                self.results = self.directory / name
                self.assertEqual(self.parts(head, **extra).count(0), 6 if name == "serial" else 7)
                self.assert_red_join(head, reason=reason)
        self.results = self.directory / "passing-results"
        self.assertEqual(self.parts(head), [0] * PART_COUNT)
        (case,) = self.read(2)["junit"]
        # The join does not rely on the part's own verdict.
        self.assert_red_after(head, "part 2 skipped a test",
                              self.changed(2, junit=[{**case, "skipped": "pytest.skip"}]))
        self.assert_red_after(head, "no passing summary", self.changed(2, suite_summary=None))
        self.changed(2, junit=[{**case, "skipped": "pytest.xfail"}])()
        self.assertEqual(self.hosted("join", head).returncode, 0)
        # A module that skips itself has no node id, so planning must refuse it.
        self.assertNotEqual(self.hosted("plan", head, SKIP_PHASE="collect").returncode, 0)
        self.assertFalse(self.plan_path.exists())

    def test_f_a_leak_is_red_even_when_the_tests_fail_too(self):
        head = self.suite("alpha")
        self.plan(head)
        self.assertEqual(self.parts(head, FAIL_PHASE="leak"), [0, 0, 1, 0, 0, 0, 0, 0])
        self.assertEqual([self.read(index)["leak"] for index in range(PART_COUNT)], [None, None, 1] + [None] * 5)
        self.assert_red_join(head, reason="part 2 did not pass")
        self.changed(2, status="passed")()
        self.assert_red_join(head, reason="part 2 leak scan is not clean")

        self.phase_log.unlink()
        self.results = self.directory / "suite-failure-results"
        self.assertNotEqual(self.hosted("part", head, WORKRO_GATE_PART="2", FAIL_PHASE="suite").returncode, 0)
        self.assertEqual(self.pytest_phases(), ["suite", "leak"])

    def test_g_a_plan_conflict_names_the_head_and_stops(self):
        first = self.commit("base.txt", "first", self.base)
        second = self.commit("base.txt", "second", self.base)
        self.plan_path.write_text("stale\n", encoding="utf-8")

        result = self.hosted("plan", first, second)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"merge-gate: merge failed for head {second}", result.stderr)
        self.assertFalse(self.plan_path.exists() or self.stamp_path.exists())
        self.assertEqual(self.pytest_phases(), [])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        part = workflow_job("part")
        self.assertEqual(part["needs"], "plan")
        self.assertNotIn("if", part)

    def test_join_conflict_replaces_a_green_record_with_the_reason(self):
        head = self.suite("alpha")
        self.passing_parts(head)
        self.assertEqual(self.hosted("join", head).returncode, 0)
        first = self.commit("base.txt", "first", head)
        second = self.commit("base.txt", "second", head)
        self.phase_log.unlink()

        result = self.hosted("join", first, second)

        reason = f"merge-gate: merge failed for head {second}"
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.record.read_text(encoding="utf-8"), reason + "\n")
        self.assertIn(reason, result.stderr)
        self.assertEqual(self.pytest_phases(), [])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_hosted_collection_includes_class_methods_in_the_junit_comparison(self):
        head = self.suite("alpha")
        path = "tests/test_balance.py"
        head = self.commit(path, "import unittest\n\nclass TestBalance(unittest.TestCase):\n"
                           "    def test_debit(self):\n        pass", head)
        plan = self.plan(head)
        self.assertIn(f"{path}::TestBalance::test_debit", plan["collected"])
        self.assertEqual(plan["files"][path], 1)
        (index,) = [part["index"] for part in plan["parts"] if path in part["files"]]
        self.assertEqual(self.parts(head), [0] * PART_COUNT)
        self.assertEqual(self.read(index)["junit"], [
            {"classname": "tests.test_balance.TestBalance", "name": "test_debit", "skipped": False},
        ])
        self.assertEqual(self.hosted("join", head).returncode, 0)
        self.changed(index, junit=[])()
        self.assert_red_join(head, reason="not exactly its assigned tests")

    def test_h_an_unlisted_file_lands_once_and_the_plan_is_stable(self):
        names = ["alpha", "beta", "gamma"]
        self.suite(*names)
        (self.repo / "tests/test_beta.py").write_text(
            "def test_beta():\n    pass\ndef test_more():\n    pass\n", encoding="utf-8")
        self.git("add", "--", "tests")
        self.git(*IDENTITY, "commit", "-qm", "larger")
        head = self.git("rev-parse", "HEAD")
        plan = self.plan(head)
        first = self.plan_path.read_bytes()
        self.plan(head)
        self.assertEqual(self.plan_path.read_bytes(), first)
        self.assertEqual([part["files"] for part in plan["parts"]],
                         [[], [], ["tests/test_beta.py"], ["tests/test_alpha.py"], ["tests/test_gamma.py"], [], [], []])
        self.assertEqual([part["cases"] for part in plan["parts"]][:2],
                         [[f"{SERIAL_FILE}::Serial::test_one"], [f"{SERIAL_FILE}::Serial::test_two"]])
        self.assertEqual([part["leak"] for part in plan["parts"]], [index == 2 for index in range(PART_COUNT)])
        self.assertEqual(json.loads(self.stamp_path.read_text(encoding="utf-8")),
                         {"run_id": "41", "run_attempt": "2", "started_at": self.started_at})

        # Eight files on six indexes: a weighted file keeps its place to itself.
        head = self.suite(*names, "delta", "epsilon", "zeta", "eta", "theta")
        weighted = self.directory / "weighted.sh"
        marker = "# gate-weights: start\n"
        text = GATE.read_text(encoding="utf-8")
        weighted.write_text(text.replace(marker, marker + "# weight tests/test_zeta.py 50\n", 1), encoding="utf-8")
        plan = self.plan(head, script=weighted)
        self.assertEqual(plan["parts"][2]["files"], ["tests/test_zeta.py"])
        weighted.write_text(text.replace(marker, marker + "# weight tests/test_zeta.py 050\n", 1), encoding="utf-8")
        self.assertNotEqual(self.hosted("plan", head, script=weighted).returncode, 0)
        self.assertFalse(self.plan_path.exists())

    def test_j_a_head_cannot_replace_the_judge(self):
        marker = self.directory / "marker"
        gate = "scripts/ci/merge_gate.sh"
        self.base = self.commit(gate, GATE.read_text(encoding="utf-8"), self.base)
        self.suite("alpha")
        head = self.commit(gate, f"touch '{marker}'\nexit 0")
        self.git("checkout", "-q", "--detach", self.base)

        self.plan(head, script=gate)
        self.assertEqual(self.parts(head, script=gate, FAIL_PHASE="suite"), [0, 0, 1, 0, 0, 0, 0, 0])
        self.assertNotEqual(self.hosted("join", head, script=gate).returncode, 0)
        self.assertRegex(self.record.read_text(encoding="utf-8"), r"\Amerge-gate: .*\n\Z")
        single = subprocess.run(["bash", gate, self.base, head], cwd=self.repo,
                                env={**self.env, "FAIL_PHASE": "suite"}, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(single.returncode, 0)
        self.assertEqual(self.record.read_text(encoding="utf-8").splitlines()[1], "1 failed in 0.01s")
        self.assertFalse(marker.exists())

        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?m)^\s*(?:ref|working-directory):")
        commands = [line.strip() for line in text.splitlines() if "merge_gate" in line]
        self.assertEqual(Counter(commands), {
            "bash scripts/ci/merge_gate.sh": 1,
            'bash scripts/ci/merge_gate.sh "$BASE_SHA" "${heads[@]}"': 3,
        })

    def test_k_the_fan_out_does_not_grow_with_the_files(self):
        names = [f"file{number:02}" for number in range(30)]
        plan = self.plan(self.suite(*names))
        self.assertEqual(plan["part_count"], PART_COUNT)
        self.assertEqual([part["index"] for part in plan["parts"]], list(range(PART_COUNT)))
        self.assertEqual(sorted(name for index in FILE_INDEXES for name in plan["parts"][index]["files"]),
                         [f"tests/test_{name}.py" for name in names])
        self.assertEqual([len(plan["parts"][index]["files"]) for index in FILE_INDEXES], [5] * 6)
        for index in range(PART_COUNT):
            kind = "files" if index in SERIAL_INDEXES else "cases"
            self.assertEqual(plan["parts"][index][kind], [])

        output = self.directory / "output"
        env = {"PATH": self.env["PATH"], "WORKRO_GATE_MODE": "indexes", "GITHUB_OUTPUT": str(output)}
        listed = subprocess.run(["bash", str(GATE)], cwd=self.repo, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout), list(range(PART_COUNT)))
        self.assertEqual(output.read_text(encoding="utf-8"), f"parts={listed.stdout}")
        for mode, args in (("indexes", ["extra"]), ("other", []), ("", [])):
            refused = subprocess.run(["bash", str(GATE), *args], cwd=self.repo, env={**env, "WORKRO_GATE_MODE": mode},
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(refused.returncode, 2)

        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("part: ${{ fromJson(needs.plan.outputs.parts) }}", text)
        self.assertIn("parts: ${{ steps.indexes.outputs.parts }}", text)
        self.assertNotIn(listed.stdout.strip(), re.sub(r"\s", "", text))

    def test_l_the_one_machine_form_needs_no_hosted_variables(self):
        head = self.suite("alpha")
        self.assertFalse([name for name in self.env if name.startswith("WORKRO_GATE_") and name != "WORKRO_GATE_RECORD"])

        result = self.gate(self.base, head)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        text = self.record.read_text(encoding="utf-8")
        tree = self.git("rev-parse", f"{head}^{{tree}}")
        self.assertRegex(text, rf"\A{tree}\n2 passed in 0\.01s\n1 passed in 0\.01s\nleak=0\nsuite_seconds=\d+\n\Z")
        self.assertEqual(self.pytest_phases(), ["suite", "serial", "leak"])


def yaml_children(block, key):
    (start,) = [index for index, (indent, value) in enumerate(block) if
                indent == block[0][0] and _split_yaml_key_value(value) == (key, "")]
    end = next((index for index in range(start + 1, len(block))
                if block[index][0] <= block[start][0]), len(block))
    return block[start + 1:end]


def yaml_mapping(block):
    entries = [_split_yaml_key_value(value) for indent, value in block if indent == block[0][0]]
    result = {key: _strip_yaml_scalar(value) for key, value in entries}
    if len(result) != len(entries):
        raise AssertionError("repeated YAML key")
    return result


def workflow_job(name):
    lines = _prepare_yaml_lines(WORKFLOW.read_text(encoding="utf-8"))
    return yaml_mapping(yaml_children(yaml_children(lines, "jobs"), name))


class MergeGateWorkflowTests(unittest.TestCase):
    def test_i_workflow_boundary(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)

        triggers = yaml_children(lines, "on")
        self.assertEqual(yaml_mapping(triggers), {"workflow_dispatch": ""})
        inputs = yaml_children(yaml_children(triggers, "workflow_dispatch"), "inputs")
        self.assertEqual(yaml_mapping(inputs), {"base_sha": "", "head_shas": ""})
        for name in yaml_mapping(inputs):
            settings = yaml_mapping(yaml_children(inputs, name))
            self.assertEqual(settings["required"], "true")
            self.assertEqual(settings["type"], "string")
        self.assertEqual(yaml_mapping(yaml_children(lines, "permissions")), {"contents": "read"})
        env = yaml_mapping(yaml_children(lines, "env"))
        self.assertEqual(env, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
        jobs = yaml_children(lines, "jobs")
        self.assertEqual(yaml_mapping(jobs), {"plan": "", "part": "", "join": ""})
        uploads = []
        for name in yaml_mapping(jobs):
            job = yaml_children(jobs, name)
            settings = yaml_mapping(job)
            self.assertEqual(settings["runs-on"], "ubuntu-latest")
            self.assertEqual(settings["timeout-minutes"], "45")
            for forbidden in ("permissions", "environment", "continue-on-error"):
                self.assertNotIn(forbidden, settings)
            steps = _parse_yaml_mapping_sequence(yaml_children(job, "steps"))
            uses = [use for step in steps for use in step.get("uses", [])]
            self.assertLessEqual({"actions/checkout@v4", "actions/setup-python@v5"}, set(uses))
            self.assertLessEqual(set(uses), {
                "actions/checkout@v4", "actions/setup-python@v5",
                "actions/upload-artifact@v4", "actions/download-artifact@v4",
            })
            uploads += [(name, step) for step in steps if step.get("uses") == ["actions/upload-artifact@v4"]]
            if name == "plan":
                self.assertEqual(steps[0]["id"], ["started"])
        self.assertEqual([name for name, _ in uploads], ["plan", "part", "join"])
        self.assertEqual(uploads[-1][1]["if"], ["${{ always() }}"])
        join = yaml_mapping(yaml_children(jobs, "join"))
        self.assertEqual(join["needs"], "[plan, part]")
        self.assertEqual(join["if"], "${{ always() }}")
        self.assertEqual(yaml_mapping(yaml_children(yaml_children(jobs, "part"), "strategy"))["fail-fast"], "false")
        names = [value for _, value in lines]
        self.assertEqual(names.count("name: merge-gate-record"), 1)
        self.assertIn("name: merge-gate-record", [value for _, value in yaml_children(jobs, "join")])
        self.assertEqual(names.count("name: merge-gate-plan-${{ github.run_attempt }}"), 3)
        self.assertIn("name: merge-gate-part-${{ github.run_attempt }}-${{ matrix.part }}", names)
        self.assertIn("pattern: merge-gate-part-${{ github.run_attempt }}-*", names)
        self.assertNotIn("continue-on-error", text)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("actions/cache", text)
