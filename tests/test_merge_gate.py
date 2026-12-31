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
if args == ["-c", "import xdist"]:
    sys.exit(0)
if args[:2] == ["-m", "pytest"]:
    assert "PYTHONDONTWRITEBYTECODE" not in os.environ and not sys.dont_write_bytecode


def node_ids(path):
    if path == "tests/test_workro_run.py" and "def test" not in Path(path).read_text(encoding="utf-8"):
        return [f"{path}::Serial::test_one", f"{path}::Serial::test_two"]

    def collect(body, parent):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                yield f"{parent}::{node.name}"
            elif isinstance(node, ast.ClassDef):
                bases = {base.id if isinstance(base, ast.Name) else getattr(base, "attr", None) for base in node.bases}
                if node.name.startswith("Test") or bases.intersection({"TestCase", "IsolatedAsyncioTestCase"}):
                    yield from collect(node.body, f"{parent}::{node.name}")

    nodes = collect(ast.parse(Path(path).read_text(encoding="utf-8")).body, path)
    nodes = [node + os.environ.get("PARAM_SUFFIX", "") for node in nodes]
    return nodes[::-1] if "REVERSE_COLLECTION" in os.environ else nodes


if hosted and args[:2] == ["-m", "pytest"] and "--collect-only" in args:
    phase = "collect"
    assert {"-q", "-rsE", "--color=no"} < set(args) and "no:cacheprovider" in args
    collecting = "serial" if "tests/test_workro_run.py" in args else "suite"
    if os.environ.get("EMPTY_COLLECTION") == collecting:
        print("no tests collected in 0.01s")
        sys.exit(5)
    if "tests" in args:
        assert "--ignore=tests/test_workro_run.py" in args
        paths = sorted(str(path) for path in Path("tests").rglob("test_*.py"))
        paths = [path for path in paths if path != "tests/test_workro_run.py"]
        if "REVERSE_COLLECTION" in os.environ:
            paths.reverse()
        for path in paths:
            print("\\n".join(node_ids(path)))
    else:
        targets = [arg for arg in args if arg.startswith("tests/")]
        for target in targets:
            if "::" in target:
                file_part = target.split("::", 1)[0]
                matched = [nid for nid in node_ids(file_part) if nid == target or nid.startswith(target + "::")]
                print("\\n".join(matched))
            else:
                print("\\n".join(node_ids(target)))
    if os.environ.get("SKIP_PHASE") == "collect":
        print("SKIPPED [1] tests/test_gone.py:1: synthetic")
    if os.environ.get("BROKEN_COLLECTION") == collecting:
        print("ERROR tests/test_broken.py")
        sys.exit(2)
    if os.environ.get("COLLECT_WARNING"):
        print('  warnings.warn("old suite::case selector")')
elif hosted and args[:2] == ["-m", "pytest"]:
    share = [arg for arg in args if arg.startswith("tests/")]
    phase = "serial" if share[0].startswith("tests/test_workro_run.py::") else "suite"
    if phase == "suite":
        assert "-n auto --dist loadfile" in " ".join(args)
        assert not any(arg == "tests/test_workro_run.py" or arg.startswith("tests/test_workro_run.py::") for arg in share)
    else:
        assert "-n" not in args and all(arg.startswith("tests/test_workro_run.py::") for arg in share)
    (report,) = [arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")]
    skipped = os.environ.get("SKIP_PHASE") == phase
    cases = ""
    count = 0
    for arg in share:
        items = [arg] if "::" in arg else node_ids(arg)
        for item in items:
            address = item.removesuffix(os.environ.get("PARAM_SUFFIX", ""))
            path, *middle, name = address.split("::")
            name += item[len(address):]
            classname = ".".join([path[:-3].replace("/", "."), *middle])
            skip = '<skipped type="pytest.skip"/>' if skipped else ""
            if os.environ.get("XFAIL_PHASE") == phase and count == 0:
                skip = '<skipped type="pytest.xfail"/>'
            cases += f'<testcase classname="{classname}" name="{name}">{skip}</testcase>'
            count += 1
    Path(report).write_text(f"<testsuite>{cases}</testsuite>")
elif args[:2] == ["-m", "pytest"]:
    phase = "serial" if "tests/test_workro_run.py" in args else "suite"
    if phase == "suite":
        assert "tests" in args and "--ignore=tests/test_workro_run.py" in args
    else:
        assert "tests" not in args and "-n" not in args
    (report,) = [arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")]
    skipped = os.environ.get("SKIP_PHASE") == phase
    skip = "<skipped/>" if skipped else ""
    if os.environ.get("XFAIL_PHASE") == phase:
        skip = '<skipped type="pytest.xfail"/>'
    Path(report).write_text(f'<testsuite><testcase name="synthetic">{skip}</testcase></testsuite>')
elif args[-1:] == ["scripts/leak_scan.py"]:
    phase = "leak"
else:
    os.execv(os.environ["REAL_PYTHON"], [os.environ["REAL_PYTHON"], *args])

if os.environ.get("WORKRO_GATE_CHECKOUT") != "1":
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
    elif os.environ.get("XFAIL_PHASE") == phase:
        summary = (f"{count - 1} passed, " if count > 1 else "") + "1 xfailed"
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

    def test_single_machine_expected_failure_keeps_the_record_readable(self):
        head = self.commit("head.txt", "head", self.base)
        result = self.gate(self.base, head, XFAIL_PHASE="serial")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 5)
        self.assertRegex(lines[2], GATE_SUMMARY)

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


class _HostedGateFixture(MergeGateFixture):
    """Shared hosted plan/part/join helpers without test methods."""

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


class HostedMergeGateTests(_HostedGateFixture):
    """Drive plan, part, and join the way the hosted jobs do."""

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

        # Eight files on eight indexes: the weighted file goes first, to an index without a serial case.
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

    def test_regate_uses_the_original_file_order_without_split_cases(self):
        plan = self.plan(self.suite("s9_vm_writer_e2e", "w4_regate"))
        self.assertEqual([part["files"] for part in plan["parts"]],
                         [[], [], ["tests/test_s9_vm_writer_e2e.py"], [REGATE_FILE], [], [], [], []])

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
        self.assertEqual(sorted(name for part in plan["parts"] for name in part["files"]),
                         [f"tests/test_{name}.py" for name in names])
        self.assertEqual([len(part["files"]) for part in plan["parts"]], [0, 0, 5, 5, 5, 5, 5, 5])
        self.assertEqual([part["cases"] for part in plan["parts"]],
                         [[f"{SERIAL_FILE}::Serial::test_one"], [f"{SERIAL_FILE}::Serial::test_two"], *[[]] * 6])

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


def job_lines(workflow, name):
    jobs = yaml_children(_prepare_yaml_lines(workflow.read_text(encoding="utf-8")), "jobs")
    return [value for _, value in yaml_children(jobs, name)]


def job_depths(workflow, name):
    return [value for value in job_lines(workflow, name) if value.startswith("fetch-depth:")]


PIP_INSTALL = "run: python -m pip install pytest==8.4.2 pytest-xdist==3.8.0"
CACHE_SETTING = r"(?m)^\s*(?:- )?cache\S*:"


class MergeGateWorkflowTests(unittest.TestCase):
    def test_every_job_merges_on_full_history_and_only_the_test_jobs_install_pytest(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotRegex(text, CACHE_SETTING)
        for name in ("plan", "part", "join"):
            with self.subTest(job=name):
                lines = job_lines(WORKFLOW, name)
                # The merge of the heads needs their merge bases; blobless filter avoids historical blobs.
                self.assertEqual(job_depths(WORKFLOW, name), ["fetch-depth: 0"])
                self.assertIn("filter: blob:none", lines)
                self.assertEqual(lines.count('python-version: "3.12"'), 1)
                # The join reads the part results with the standard library only.
                self.assertEqual([line for line in lines if "pip" in line and line.startswith("run:")], [] if name == "join" else [PIP_INSTALL])
                if name == "join":
                    self.assertNotIn("uses: actions/cache@v4", lines)
                else:
                    self.assertIn("uses: actions/cache@v4", lines)

    def test_the_weight_table_names_each_existing_file_once(self):
        table = GATE.read_text(encoding="utf-8").split("# gate-weights: start\n", 1)[1].split("# gate-weights: end\n", 1)[0]
        entries = [re.fullmatch(r"# weight (tests/\S+\.py)((?:::\S+)?) ([1-9][0-9]*)", line) for line in table.splitlines()]
        self.assertTrue(entries and all(entries))
        self.assertEqual(len({entry[1] + entry[2] for entry in entries}), len(entries))
        for entry in entries:
            self.assertTrue((ROOT / entry[1]).is_file(), entry[1])
            self.assertEqual(bool(entry[2]), entry[1] in ("tests/test_s1b_go.py", SERIAL_FILE), entry[0])
        whole = {entry[1]: int(entry[3]) for entry in entries if not entry[2]}
        self.assertEqual(whole["tests/test_vm_writer_identity.py"], 57)
        # A heavy whole file is listed from 5 measured seconds on.
        self.assertGreaterEqual(min(whole.values()), 5)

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
            allowed_uses = {
                "actions/checkout@v4", "actions/setup-python@v5",
                "actions/upload-artifact@v4", "actions/download-artifact@v4",
            }
            if name != "join":
                allowed_uses.add("actions/cache@v4")
            self.assertLessEqual(set(uses), allowed_uses)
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
        self.assertEqual(names.count("name: merge-gate-plan-${{ github.run_attempt }}"), 1)
        self.assertEqual(names.count("name: merge-gate-plan-${{ needs.plan.outputs.plan_attempt }}"), 2)
        self.assertIn("name: merge-gate-part-${{ github.run_attempt }}-${{ matrix.part }}", names)
        self.assertIn("pattern: merge-gate-part-*", names)
        self.assertIn("overwrite: true", [value for _, value in yaml_children(jobs, "join")])
        self.assertNotIn("continue-on-error", text)
        self.assertNotIn("secrets.", text)


CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
CI_CLOSED_WORKFLOW = ROOT / ".github/workflows/ci-closed.yml"
SPLIT_FILE = "tests/test_s1b_go.py"
REGATE_FILE = "tests/test_w4_regate.py"
ACTIVE_PY = f"{sys.version_info[0]}.{sys.version_info[1]}"


class CIFanOutTests(_HostedGateFixture):
    """Exercise generalized part count, heavy-file splitting, checkout mode, and CI join rules."""

    def ci_call(self, mode, *, part_count="5", py_version=ACTIVE_PY, **extra_env):
        env = {
            **self.env,
            "WORKRO_GATE_MODE": mode,
            "WORKRO_GATE_CHECKOUT": "1",
            "WORKRO_GATE_PLAN": str(self.plan_path),
            "WORKRO_GATE_RUN_ID": "99",
            "WORKRO_GATE_RUN_ATTEMPT": "2",
            "WORKRO_GATE_STARTED_AT": str(self.started_at),
            "WORKRO_GATE_RESULTS": str(self.results),
        }
        if part_count is not None:
            env["WORKRO_GATE_PART_COUNT"] = str(part_count)
        if py_version is not None:
            env["WORKRO_GATE_PYTHON_VERSION"] = py_version
        if mode != "join":
            del env["WORKRO_GATE_RECORD"]
        env.update(extra_env)
        return subprocess.run(
            ["bash", str(GATE)], cwd=self.repo, env=env,
            capture_output=True, text=True, timeout=30,
        )

    def heavy_suite(self):
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        for name in ("alpha", "beta", "gamma", "delta"):
            (self.repo / f"tests/test_{name}.py").write_text(f"def test_{name}():\n    pass\n", encoding="utf-8")
        s1b_lines = [f"def test_go_{idx:02d}():\n    pass\n" for idx in range(8)]
        (self.repo / SPLIT_FILE).write_text("".join(s1b_lines), encoding="utf-8")
        reg_lines = [f"def test_regate_{idx:02d}():\n    pass\n" for idx in range(4)]
        (self.repo / REGATE_FILE).write_text("".join(reg_lines), encoding="utf-8")
        (self.repo / SERIAL_FILE).write_text("# two synthetic cases\n", encoding="utf-8")
        self.git("add", "--", "tests")
        self.git(*IDENTITY, "commit", "-qm", "heavy suite")
        return self.git("rev-parse", "HEAD")

    def test_d_split_file_spreads_across_parts_and_w4_regate_stays_whole_in_gate_and_ci(self):
        head = self.heavy_suite()
        expected_s1b = [f"{SPLIT_FILE}::test_go_{idx:02d}" for idx in range(8)]

        # 1) 8-part merge gate
        gate_plan = self.plan(head)
        self.assertEqual(gate_plan["part_count"], 8)
        for part in gate_plan["parts"]:
            self.assertNotIn(SPLIT_FILE, part["files"])
        gate_s1b_counts = [
            sum(1 for nid in part["cases"] if nid.startswith(SPLIT_FILE + "::"))
            for part in gate_plan["parts"]
        ]
        self.assertEqual(sum(gate_s1b_counts), 8)
        self.assertGreater(sum(1 for c in gate_s1b_counts if c > 0), 1, gate_s1b_counts)
        self.assertEqual(
            sorted(nid for part in gate_plan["parts"] for nid in part["cases"] if nid.startswith(SPLIT_FILE + "::")),
            expected_s1b,
        )
        gate_regate_parts = [part["index"] for part in gate_plan["parts"] if REGATE_FILE in part["files"]]
        self.assertEqual(len(gate_regate_parts), 1)
        self.assertFalse(any(nid.startswith(REGATE_FILE + "::") for part in gate_plan["parts"] for nid in part["cases"]))
        self.assertEqual(gate_s1b_counts[gate_regate_parts[0]], 0)
        self.assertEqual(self.parts(head), [0] * 8)
        self.assertEqual(self.hosted("join", head).returncode, 0)

        # Negative controls on plan tampering:
        # (a) putting test_s1b_go.py into files -> refused
        bad_files = json.loads(self.plan_path.read_text(encoding="utf-8"))
        bad_files["parts"][3]["files"] = sorted(bad_files["parts"][3]["files"] + [SPLIT_FILE])
        self.write(self.plan_path, bad_files)
        self.assert_red_join(head, reason="forbidden file")

        # (b) mixing an ordinary file's case into a file part's cases -> refused
        self.plan(head)
        bad_mix = json.loads(self.plan_path.read_text(encoding="utf-8"))
        for part in bad_mix["parts"]:
            if "tests/test_alpha.py" in part["files"]:
                part["files"].remove("tests/test_alpha.py")
                part["cases"] = sorted(part["cases"] + ["tests/test_alpha.py::test_alpha"])
                break
        self.write(self.plan_path, bad_mix)
        self.assert_red_join(head, reason="wrong kind")

        # (c) putting all test_s1b_go.py cases on a single file part -> refused
        self.plan(head)
        bad_single = json.loads(self.plan_path.read_text(encoding="utf-8"))
        for part in bad_single["parts"]:
            part["cases"] = [nid for nid in part["cases"] if nid.startswith(SERIAL_FILE + "::")]
        bad_single["parts"][3]["cases"] = sorted(bad_single["parts"][3]["cases"] + expected_s1b)
        self.write(self.plan_path, bad_single)
        self.assert_red_join(head, reason="not spread across more than one part")

        # 2) 5-part CI checkout mode
        self.results = self.directory / "ci-5-results"
        res_plan = self.ci_call("plan", part_count="5")
        self.assertEqual(res_plan.returncode, 0, res_plan.stderr + res_plan.stdout)
        ci_plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(ci_plan["part_count"], 5)
        for part in ci_plan["parts"]:
            self.assertNotIn(SPLIT_FILE, part["files"])
        ci_s1b_counts = [
            sum(1 for nid in part["cases"] if nid.startswith(SPLIT_FILE + "::"))
            for part in ci_plan["parts"]
        ]
        self.assertEqual(sum(ci_s1b_counts), 8)
        self.assertGreater(sum(1 for c in ci_s1b_counts if c > 0), 1, ci_s1b_counts)
        ci_regate_parts = [part["index"] for part in ci_plan["parts"] if REGATE_FILE in part["files"]]
        self.assertEqual(len(ci_regate_parts), 1)
        regate_share = ci_s1b_counts[ci_regate_parts[0]]
        other_shares = [ci_s1b_counts[i] for i in range(5) if i != ci_regate_parts[0]]
        self.assertLess(regate_share, min(other_shares), f"regate part got too many s1b cases: {ci_s1b_counts}")
        for idx in range(5):
            r = self.ci_call("part", part_count="5", WORKRO_GATE_PART=str(idx))
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        r_join = self.ci_call("join", part_count="5")
        self.assertEqual(r_join.returncode, 0, r_join.stderr + r_join.stdout)

    def assert_each_case_in_one_part(self, plan, expected):
        """Resolve every part to its cases and require each expected case exactly once."""
        planned = Counter()
        for part in plan["parts"]:
            planned.update(part["cases"])
            for path in part["files"]:
                planned.update(node for node in plan["collected"] if node.split("::")[0] == path)
        self.assertEqual(planned, Counter(expected))

    def test_g_unlisted_cases_run_once_and_stale_weights_change_nothing(self):
        self.heavy_suite()
        new_file = "tests/test_unlisted_synthetic.py"
        serial_names = ("one", "two", "unlisted_synthetic")
        with (self.repo / SPLIT_FILE).open("a", encoding="utf-8") as stream:
            stream.write("def test_unlisted_synthetic():\n    pass\n")
        (self.repo / SERIAL_FILE).write_text(
            "".join(f"def test_{name}():\n    pass\n" for name in serial_names), encoding="utf-8")
        self.git("add", "--", "tests")
        head = self.commit(new_file, "def test_unlisted_synthetic(): pass")
        expected = [
            *(f"tests/test_{name}.py::test_{name}" for name in ("alpha", "beta", "gamma", "delta")),
            *(f"{SPLIT_FILE}::test_go_{index:02d}" for index in range(8)),
            *(f"{REGATE_FILE}::test_regate_{index:02d}" for index in range(4)),
            *(f"{SERIAL_FILE}::test_{name}" for name in serial_names),
            f"{SPLIT_FILE}::test_unlisted_synthetic", f"{new_file}::test_unlisted_synthetic",
        ]
        ran = lambda count: Counter(
            f"{case['classname'].replace('.', '/')}.py::{case['name']}"
            for index in range(count) for case in self.read(index)["junit"])

        plan = self.plan(head)
        self.assert_each_case_in_one_part(plan, expected)
        self.assertEqual(self.parts(head), [0] * PART_COUNT)
        self.assertEqual(ran(PART_COUNT), Counter(expected))
        self.assertEqual(self.hosted("join", head).returncode, 0)

        # A listed file or case that no longer exists leaves the same plan.
        stale = self.directory / "stale.sh"
        marker = "# gate-weights: start\n"
        text = GATE.read_text(encoding="utf-8")
        self.assertIn(marker, text)
        stale_names = ("tests/test_gone.py", f"{SPLIT_FILE}::test_retired", f"{SERIAL_FILE}::Gone::test_gone")
        gone = "".join(f"# weight {name} 900\n" for name in stale_names if f"# weight {name} " not in text)
        stale.write_text(text.replace(marker, marker + gone, 1), encoding="utf-8")
        self.assertEqual(self.plan(head, script=stale), plan)

        for count in (5, 1):
            with self.subTest(part_count=count):
                self.results = self.directory / f"ci-{count}-results"
                planned = self.ci_call("plan", part_count=count)
                self.assertEqual(planned.returncode, 0, planned.stderr)
                self.assert_each_case_in_one_part(json.loads(self.plan_path.read_text(encoding="utf-8")), expected)
                for index in range(count):
                    result = self.ci_call("part", part_count=count, WORKRO_GATE_PART=str(index))
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(ran(count), Counter(expected))
                self.assertEqual(self.ci_call("join", part_count=count).returncode, 0)

        # The built-in weight of the class fixture file does not require that file.
        self.git("rm", "-q", REGATE_FILE)
        self.git(*IDENTITY, "commit", "-qm", "drop a listed file")
        self.assert_each_case_in_one_part(
            self.plan(self.git("rev-parse", "HEAD")), [node for node in expected if not node.startswith(REGATE_FILE)])

    def test_h_test_runs_never_see_the_callers_bytecode_setting(self):
        # The interpreter stub refuses a pytest call that would not write bytecode.
        head = self.suite("alpha")
        for value in ("1", ""):
            with self.subTest(value=value):
                self.phase_log.unlink(missing_ok=True)
                self.env["PYTHONDONTWRITEBYTECODE"] = value
                self.results = self.directory / f"gate-results-{value or 'empty'}"
                self.passing_parts(head)
                self.assertEqual(self.pytest_phases(), ["collect", "collect", "serial", "serial", "suite", "leak"])
                self.results = self.directory / f"ci-results-{value or 'empty'}"
                self.assertEqual(self.ci_call("plan", part_count=1).returncode, 0)
                self.assertEqual(self.ci_call("part", part_count=1, WORKRO_GATE_PART="0").returncode, 0)
                result = self.gate(self.base, head)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_b_ci_join_refuses_every_failure_shape_and_accepts_all_green(self):
        self.heavy_suite()
        self.assertEqual(self.ci_call("plan", part_count="5").returncode, 0)
        for idx in range(5):
            self.assertEqual(self.ci_call("part", part_count="5", WORKRO_GATE_PART=str(idx)).returncode, 0)
        self.assertEqual(self.ci_call("join", part_count="5").returncode, 0)

        def assert_ci_red(reason, tamper):
            saved = self.directory / "ci-saved"
            shutil.copytree(self.results, saved)
            try:
                tamper()
                res = self.ci_call("join", part_count="5")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(reason, res.stderr)
            finally:
                shutil.rmtree(self.results)
                saved.rename(self.results)

        part3 = self.results / "3.json"
        case3 = self.read(3)["junit"]
        for name, reason, tamper in (
            ("missing", "missing part result", part3.unlink),
            ("cancelled", "part 3 did not pass", self.changed(3, status="cancelled")),
            ("failed", "part 3 did not pass", self.changed(3, status="failed")),
            ("empty", "not exactly its assigned tests", self.changed(3, junit=[])),
            ("repeated", "repeated or unknown", lambda: shutil.copy(part3, self.results / "3 (1).json")),
            ("other_attempt", "another run or attempt", self.changed(3, run_attempt="1")),
            ("other_tree", "ran another tree", self.changed(3, tree="a" * 40)),
            ("skipped", "skipped a test", self.changed(3, junit=[{**case3[0], "skipped": "pytest.skip"}, *case3[1:]])),
            ("other_py", "another Python version", self.changed(3, python_version="3.8")),
        ):
            with self.subTest(case=name):
                assert_ci_red(reason, tamper)

        # Pytest includes expected failures in both JUnit and the terminal summary.
        self.changed(3, junit=[{**case3[0], "skipped": "pytest.xfail"}, *case3[1:]],
                     suite_summary=f"{len(case3) - 1} passed, 1 xfailed, 1 warning in 0.01s")()
        self.assertEqual(self.ci_call("join", part_count="5").returncode, 0)

        # Mismatched caller Python version is refused
        wrong_py = "3.9" if ACTIVE_PY != "3.9" else "3.12"
        bad_py = self.ci_call("join", part_count="5", py_version=wrong_py)
        self.assertEqual(bad_py.returncode, 2)
        self.assertIn(f"expected Python {wrong_py}", bad_py.stderr)

    def test_requested_phase_must_collect_tests_even_when_another_phase_passes(self):
        self.suite("alpha")
        selection = self.directory / "selection"
        selection.write_bytes(b"tests/test_alpha.py\0tests/test_workro_run.py\0")
        for phase in ("suite", "serial"):
            for selected in (False, True):
                with self.subTest(phase=phase, selected=selected):
                    options = {"WORKRO_GATE_SELECTION": str(selection)} if selected else {}
                    result = self.ci_call("plan", EMPTY_COLLECTION=phase, **options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("exit=5", result.stderr)
                    self.assertFalse(self.plan_path.exists())

    def test_plan_stays_red_and_names_a_file_that_cannot_be_loaded(self):
        self.suite("alpha")
        for options in ({"BROKEN_COLLECTION": "suite"},
                        {"BROKEN_COLLECTION": "suite", "SKIP_PHASE": "collect"},
                        {"BROKEN_COLLECTION": "serial"}):
            with self.subTest(**options):
                result = self.ci_call("plan", **options)
                self.assertEqual(result.returncode, 1)
                self.assertIn("ERROR tests/test_broken.py", result.stderr.splitlines())
                self.assertIn("exit=2", result.stderr)
                self.assertFalse(self.plan_path.exists())

    def test_fixed_node_overlapping_a_module_must_exist_and_run_once(self):
        self.suite("alpha")
        module = "tests/test_vendor_legacy_smoke.py"
        method = "test_d_manifest_matches_vendored_files_bijection"
        node = f"{module}::VendorLegacySmokeTests::{method}"
        selection = self.directory / "selection"
        selection.write_bytes(f"{node}\0{module}\0".encode())
        body = "import unittest\nclass VendorLegacySmokeTests(unittest.TestCase):\n    def test_other(self): pass"
        self.commit(module, body)
        stale = self.ci_call("plan", part_count=1, WORKRO_GATE_SELECTION=str(selection))
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn(node, stale.stderr)
        self.assertFalse(self.plan_path.exists())

        self.commit(module, body + f"\n    def {method}(self): pass")
        result = self.ci_call("plan", part_count=1, WORKRO_GATE_SELECTION=str(selection))
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["collected"], [node, f"{module}::VendorLegacySmokeTests::test_other"])
        self.assertEqual(plan["parts"][0]["files"], [module])
        self.assertEqual(plan["parts"][0]["cases"], [])
        self.assertEqual(self.ci_call("part", part_count=1, WORKRO_GATE_PART="0").returncode, 0)
        self.assertEqual(self.ci_call("join", part_count=1).returncode, 0)

    def test_warning_and_parameter_separators_and_expected_failures(self):
        self.suite("cli", "other")
        selection = self.directory / "selection"
        self.env.update(COLLECT_WARNING="1", PARAM_SUFFIX="[suite::case]")
        selection.write_bytes(b"tests/test_cli.py\0tests/test_cli.py::test_cli[suite\0")
        truncated = self.ci_call("plan", part_count=1, WORKRO_GATE_SELECTION=str(selection))
        self.assertNotEqual(truncated.returncode, 0)
        self.assertIn("invalid Linux target record", truncated.stderr)

        selection.write_bytes(b"tests/test_cli.py\0tests/test_cli.py::test_cli[suite::case]\0"
                              b"tests/test_other.py\0tests/test_other.py::test_other\0tests/test_workro_run.py\0")
        result = self.ci_call("plan", part_count=1, WORKRO_GATE_SELECTION=str(selection))
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["collected"], [
            "tests/test_cli.py::test_cli[suite::case]", "tests/test_other.py::test_other[suite::case]",
            f"{SERIAL_FILE}::Serial::test_one", f"{SERIAL_FILE}::Serial::test_two",
        ])
        part = self.ci_call("part", part_count=1, WORKRO_GATE_PART="0", XFAIL_PHASE="suite")
        self.assertEqual(part.returncode, 0, part.stderr)
        report = self.read(0)
        self.assertEqual(report["suite_summary"], "1 passed, 1 xfailed in 0.01s")
        self.assertEqual(report["junit"][0], {
            "classname": "tests.test_cli", "name": "test_cli[suite::case]", "skipped": "pytest.xfail",
        })
        joined = self.ci_call("join", part_count=1)
        self.assertEqual(joined.returncode, 0, joined.stderr)
        self.assertEqual(self.record.read_text(encoding="utf-8").splitlines()[1], "2 passed in 0.01s")

    def commit_cases(self, *node_ids, copy_files=(), **functions):
        """Build the collection stub's test tree from module copies, class methods and numbered functions."""
        self.git("checkout", "-q", "--detach", self.base)
        (self.repo / "tests").mkdir(exist_ok=True)
        for path in copy_files:
            # The collection stub reads test names from the syntax tree.
            shutil.copyfile(ROOT / path, self.repo / path)
        classes = {}
        for node_id in node_ids:
            path, owner, name = node_id.split("::")
            classes.setdefault(path, {}).setdefault(owner, []).append(name)
        for path, owners in classes.items():
            (self.repo / path).write_text("import unittest\n" + "".join(
                f"class {owner}(unittest.TestCase):\n" + "".join(f"    def {name}(self): pass\n" for name in names)
                for owner, names in owners.items()), encoding="utf-8")
        for name, count in functions.items():
            (self.repo / f"tests/test_{name}.py").write_text(
                "".join(f"def test_{name}_{number}(): pass\n" for number in range(count)), encoding="utf-8")
        self.git("add", "--", "tests")
        self.git(*IDENTITY, "commit", "-qm", "cases")
        return self.git("rev-parse", "HEAD")

    def planned(self, count, head, **options):
        """Plan 5 parts in the CI form or 8 parts in the gate form."""
        if count == PART_COUNT:
            return self.plan(head, **options)
        result = self.ci_call("plan", part_count=count, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(self.plan_path.read_text(encoding="utf-8"))

    def test_measured_seconds_balance_the_long_and_the_serial_cases(self):
        # Collect names independently of the timings. Stale entries must affect
        # neither the synthetic workload nor the bound used to check its balance.
        table = {name: int(seconds) for name, seconds in re.findall(
            r"(?m)^# weight (\S+::\S+) ([0-9]+)$", GATE.read_text(encoding="utf-8"))}
        defaults = {SPLIT_FILE: 30, SERIAL_FILE: 5}
        plans = {}
        for ordinary in ({"alpha": 1, "beta": 2}, {"alpha": 400, "beta": 90, "gamma": 90, "delta": 3}):
            head = self.commit_cases(copy_files=defaults, w4_regate=7, **ordinary)
            for count in (5, PART_COUNT):
                with self.subTest(part_count=count, ordinary=ordinary):
                    plan = self.planned(count, head)
                    first = self.plan_path.read_bytes()
                    self.planned(count, head, REVERSE_COLLECTION="1")
                    self.assertEqual(self.plan_path.read_bytes(), first)
                    self.assert_each_case_in_one_part(plan, plan["collected"])
                    costs = {name: table.get(name, defaults[path]) for name in plan["collected"]
                             if (path := name.split("::", 1)[0]) in defaults}
                    longest = max(cost for name, cost in costs.items() if name.startswith(SERIAL_FILE + "::"))
                    # The class fixture of the regate file takes 150 seconds.
                    seconds = [sum(costs[name] for name in part["cases"]) + 150 * (REGATE_FILE in part["files"])
                               for part in plan["parts"]]
                    self.assertLessEqual(max(seconds) - min(seconds), longest, seconds)
                    for part in plan["parts"]:
                        self.assertTrue(any(name.startswith(SERIAL_FILE + "::") for name in part["cases"]), part["index"])
                    # The ordinary files never move a long case.
                    cases = [part["cases"] for part in plan["parts"]]
                    self.assertEqual(plans.setdefault(count, cases), cases)

    def test_slow_files_with_few_cases_go_to_different_parts(self):
        slow = ("s9_vm_writer_e2e", "red_verify_rework", "s9_rework_family", "early_ci", "keyless_entry",
                "s9_review_leg_deadline", "s9_g1_push", "s9_slot_hold")
        ordinary = {f"ordinary_{number}": 40 for number in range(10)}
        plan = self.plan(self.commit_cases(workro_run=1, **dict.fromkeys(slow, 1), **ordinary))
        slow_files = {f"tests/test_{name}.py" for name in slow}
        self.assertEqual([len(slow_files.intersection(part["files"])) for part in plan["parts"]], [1] * PART_COUNT)
        sizes = [len(part["files"]) for part in plan["parts"]]
        self.assertEqual((min(sizes), max(sizes)), (1, 5), sizes)

    def test_the_class_fixture_file_fills_its_part(self):
        ordinary = {f"ordinary_{number}": 40 for number in range(16)}
        plan = self.plan(self.commit_cases(workro_run=1, s1b_go=2, w4_regate=1, **ordinary))
        self.assertEqual([part["files"] for part in plan["parts"] if REGATE_FILE in part["files"]], [[REGATE_FILE]])

    def test_a_part_starts_its_slowest_file_first(self):
        self.commit_cases(alpha=3, beta=1, gamma=9, s1b_go=2, w4_regate=1, workro_run=1)
        files = self.planned(1, None)["parts"][0]["files"]
        self.assertEqual(files, [f"tests/test_{name}.py" for name in ("alpha", "beta", "gamma", "w4_regate")])
        result = self.ci_call("part", part_count=1, WORKRO_GATE_PART="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        started = list(dict.fromkeys(case["classname"] for case in self.read(0)["junit"]))
        self.assertEqual(started, [f"tests.test_{name}" for name in
                                   ("s1b_go", "w4_regate", "gamma", "alpha", "beta", "workro_run")])

    def test_selecting_fixture_methods_reserves_the_fixture_once(self):
        methods = [f"{REGATE_FILE}::W4RealEntrypointTests::test_{name}" for name in ("first", "second", "third")]
        self.commit_cases(*methods, s1b_go=12, workro_run=2, alpha=2, beta=2)
        whole = self.planned(5, None)
        fixture, = [part["index"] for part in whole["parts"] if REGATE_FILE in part["files"]]
        selection = self.directory / "selection"
        for selected in (methods[:1], methods[:2]):
            with self.subTest(selected=selected):
                targets = [*selected, *sorted(set(whole["files"]) - {REGATE_FILE})]
                selection.write_bytes(b"".join(name.encode() + b"\0" for name in targets))
                partial = self.planned(5, None, WORKRO_GATE_SELECTION=str(selection))
                self.assert_each_case_in_one_part(partial, set(whole["collected"]) - set(methods) | set(selected))
                for before, after in zip(whole["parts"], partial["parts"]):
                    expected = before["cases"] + (selected if before["index"] == fixture else [])
                    self.assertEqual(after["cases"], sorted(expected))

    def test_an_unknown_case_counts_with_the_middle_weight(self):
        text = GATE.read_text(encoding="utf-8")
        start, end = "# gate-weights: start\n", "# gate-weights: end\n"
        script = self.directory / "table.sh"
        known = [f"{path}::Known::test_known" for path in (SERIAL_FILE, SPLIT_FILE)]
        unknown = [[f"{path}::New::test_{name}" for name in "abc"] for path in (SERIAL_FILE, SPLIT_FILE)]
        head = self.commit_cases(*known, *unknown[0], *unknown[1], w4_regate=1)
        # The class fixture fills the third part. The known cases are one second off a tie with
        # the middle weights of the unknown ones, which decides where the last case of each kind goes.
        (known_serial, known_split), (serial, split) = known, unknown
        for offset, expected in (
            (1, [[known_split, known_serial, *serial[:2]], [*split, serial[2]], []]),
            (-1, [[known_split, split[2]], [*split[:2], known_serial, *serial], []]),
        ):
            with self.subTest(offset=offset):
                lines = f"# weight {known_serial} {19 + offset}\n# weight {known_split} {60 + offset}\n"
                script.write_text(text.split(start)[0] + start + lines + end + text.split(end, 1)[1], encoding="utf-8")
                plan = self.plan(head, script=script, WORKRO_GATE_PART_COUNT="3")
                self.assert_each_case_in_one_part(plan, plan["collected"])
                self.assertEqual([part["files"] for part in plan["parts"]], [[], [], [REGATE_FILE]])
                self.assertEqual([part["cases"] for part in plan["parts"]], [sorted(cases) for cases in expected])

    def test_selections_keep_their_plan(self):
        new = [f"{SPLIT_FILE}::New::test_{name}" for name in "ab"]
        serial = [f"{SERIAL_FILE}::New::test_{name}" for name in "abc"]
        self.commit_cases(*new, *serial, alpha=1, beta=2, w4_regate=4)
        files = [f"tests/test_{name}.py" for name in ("alpha", "beta")]
        single = f"{files[1]}::test_beta_1"
        selection = self.directory / "selection"
        for label, count, targets, expected in (
            ("no split file", 5, [*files, REGATE_FILE, SERIAL_FILE],
             [serial[:1], serial[1:2], serial[2:], [REGATE_FILE], files]),
            ("single cases", 3, [*new, single], [new[:1], new[1:], [single]]),
            ("single cases and a serial case", 5, [*new, *files, single, serial[1]],
             [new[:1], new[1:], serial[1:2], files[1:], files[:1]]),
            ("one part", 1, [files[0], single, new[1], REGATE_FILE, serial[0]],
             [[files[0], REGATE_FILE, single, new[1], serial[0]]]),
        ):
            with self.subTest(selection=label):
                selection.write_bytes(b"".join(target.encode() + b"\0" for target in targets))
                plan = self.planned(count, None, WORKRO_GATE_SELECTION=str(selection))
                self.assertEqual([part["files"] + part["cases"] for part in plan["parts"]], expected)

    def test_c_one_part_selection_docs_only_and_refusals(self):
        self.suite("alpha", "beta")
        (self.repo / "tests/test_vendor_legacy_smoke.py").write_text(
            "import unittest\nclass VendorLegacySmokeTests(unittest.TestCase):\n"
            "    def test_d_manifest_matches_vendored_files_bijection(self):\n        pass\n"
            "    def test_other(self):\n        pass\n",
            encoding="utf-8",
        )
        self.git("add", "--", "tests")
        self.git(*IDENTITY, "commit", "-qm", "add smoke")
        bijection = (
            "tests/test_vendor_legacy_smoke.py::VendorLegacySmokeTests"
            "::test_d_manifest_matches_vendored_files_bijection"
        )

        # 1) 1-part selection without test_workro_run.py, including a single node id
        sel = self.directory / "sel-small"
        sel.write_bytes(b"\0".join([b"tests/test_alpha.py", bijection.encode("utf-8")]) + b"\0")
        self.results = self.directory / "res-1-no-serial"
        self.phase_log.unlink(missing_ok=True)
        res = self.ci_call("plan", part_count="1", WORKRO_GATE_SELECTION=str(sel))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["collected"], ["tests/test_alpha.py::test_alpha", bijection])
        self.assertEqual(plan["parts"][0]["files"], ["tests/test_alpha.py"])
        self.assertEqual(plan["parts"][0]["cases"], [bijection])
        self.assertEqual(self.ci_call("part", part_count="1", WORKRO_GATE_PART="0").returncode, 0)
        self.assertEqual(self.ci_call("join", part_count="1").returncode, 0)
        self.assertEqual(self.pytest_phases(), ["collect", "suite", "leak"])

        # 2) 1-part selection WITH test_workro_run.py: runs serial in its own non-xdist process
        sel_serial = self.directory / "sel-with-serial"
        sel_serial.write_bytes(b"tests/test_alpha.py\0tests/test_workro_run.py\0")
        self.results = self.directory / "res-1-with-serial"
        self.phase_log.unlink(missing_ok=True)
        self.assertEqual(self.ci_call("plan", part_count="1", WORKRO_GATE_SELECTION=str(sel_serial)).returncode, 0)
        self.assertEqual(self.ci_call("part", part_count="1", WORKRO_GATE_PART="0").returncode, 0)
        self.assertEqual(self.ci_call("join", part_count="1").returncode, 0)
        self.assertEqual(self.pytest_phases(), ["collect", "collect", "suite", "serial", "leak"])

        # 3) Two test targets cannot fill five nonempty parts.
        too_many = self.ci_call("plan", part_count=5, WORKRO_GATE_SELECTION=str(sel))
        self.assertNotEqual(too_many.returncode, 0)
        self.assertIn("no assigned tests", too_many.stderr)
        self.assertFalse(self.plan_path.exists())

        # 4) Docs-only: runs no pytest, runs leak scan, join green; empty without docs_only is red
        self.results = self.directory / "res-docs"
        self.phase_log.unlink(missing_ok=True)
        self.assertEqual(self.ci_call("plan", part_count="1", WORKRO_GATE_DOCS_ONLY="1").returncode, 0)
        self.assertEqual(self.ci_call("part", part_count="1", WORKRO_GATE_PART="0", WORKRO_GATE_DOCS_ONLY="1").returncode, 0)
        self.assertEqual(self.ci_call("join", part_count="1", WORKRO_GATE_DOCS_ONLY="1").returncode, 0)
        self.assertEqual(self.pytest_phases(), ["leak"])
        self.changed(0, serial_summary="1 passed in 0.01s")()
        bad_summary = self.ci_call("join", part_count=1, WORKRO_GATE_DOCS_ONLY="1")
        self.assertNotEqual(bad_summary.returncode, 0)
        self.assertIn("empty share", bad_summary.stderr)
        # Joining a docs-only plan without WORKRO_GATE_DOCS_ONLY=1 fails closed
        bad_docs = self.ci_call("join", part_count="1")
        self.assertNotEqual(bad_docs.returncode, 0)
        self.assertIn("docs-only", bad_docs.stderr)

        # 5) Selection refusals: missing, empty, empty record, unterminated, invalid
        bad_sel = self.directory / "bad-sel"
        for label, content in (
            ("missing", None),
            ("empty", b""),
            ("empty_record", b"tests/test_alpha.py\0\0"),
            ("unterminated", b"tests/test_alpha.py"),
            ("leading_dash", b"-k\0"),
            ("traversal", b"../outside.py\0"),
        ):
            with self.subTest(selection=label):
                if content is None:
                    bad_sel.unlink(missing_ok=True)
                else:
                    bad_sel.write_bytes(content)
                refused = self.ci_call("plan", part_count="1", WORKRO_GATE_SELECTION=str(bad_sel))
                self.assertNotEqual(refused.returncode, 0)

        # 6) indexes mode respects WORKRO_GATE_PART_COUNT and refuses invalid counts
        for count, expected in (("5", [0, 1, 2, 3, 4]), ("1", [0])):
            out = subprocess.run(
                ["bash", str(GATE)], cwd=self.repo,
                env={"PATH": self.env["PATH"], "WORKRO_GATE_MODE": "indexes", "WORKRO_GATE_PART_COUNT": count},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout), expected)
        for bad_count in ("0", "2", "", "05", "abc"):
            out = subprocess.run(
                ["bash", str(GATE)], cwd=self.repo,
                env={"PATH": self.env["PATH"], "WORKRO_GATE_MODE": "indexes", "WORKRO_GATE_PART_COUNT": bad_count},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(out.returncode, 2, bad_count)

    def test_ci_rejects_empty_assignment_even_if_junit_matches(self):
        names = [f"sample_{i}" for i in range(5)]
        self.suite(*names)
        selection = self.directory / "selection"
        selection.write_bytes(b"".join(f"tests/test_{name}.py\0".encode() for name in names))
        result = self.ci_call("plan", WORKRO_GATE_SELECTION=str(selection))
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        for part in plan["parts"]:
            index = str(part["index"])
            self.assertEqual(len(part["files"]), 1)
            result = self.ci_call("part", WORKRO_GATE_PART=index)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ci_call("join").returncode, 0)

        # Move all tests AND their results off the leak index. Even a successful
        # scan and exact overall coverage cannot substitute for that part's tests.
        source, dest = 2, 3
        self.assertTrue(plan["parts"][source]["leak"])
        plan["parts"][dest]["files"] = sorted(plan["parts"][dest]["files"] + plan["parts"][source]["files"])
        plan["parts"][source]["files"] = []
        self.write(self.plan_path, plan)
        self.changed(dest, junit=self.read(dest)["junit"] + self.read(source)["junit"], suite_summary="2 passed in 0.02s")()
        self.changed(source, junit=[], suite_summary=None)()
        joined = self.ci_call("join")
        self.assertNotEqual(joined.returncode, 0)
        self.assertIn(f"part {source} has no assigned tests", joined.stderr)

    def test_heavy_split_files_assign_every_case_once_and_cut_eight_shard_skew(self):
        heavy_counts = {
            "s9_vm_writer_e2e": 24,
            "red_verify_rework": 21,
            "s9_rework_family": 14,
            "early_ci": 41,
            "keyless_entry": 82,
            "s9_review_leg_deadline": 18,
            "s9_g1_push": 5,
            "s9_slot_hold": 40,
        }
        heavy_paths = {f"tests/test_{name}.py" for name in heavy_counts}
        # Build a realistic 8-shard suite containing the 8 stateless heavy files,
        # w4_regate (setUpClass fixture, stays whole), s1b_go, workro_run, and small files.
        head = self.commit_cases(
            copy_files=(SPLIT_FILE, SERIAL_FILE),
            w4_regate=3,
            cli=8,
            policy=6,
            route=6,
            accept=6,
            **heavy_counts,
        )
        plan = self.plan(head)
        self.assertEqual(plan["part_count"], PART_COUNT)

        # (a) Exact partition: every case across every split file (including all 8 heavy
        # split files) is assigned to EXACTLY ONE shard (0 lost, 0 duplicated).
        self.assert_each_case_in_one_part(plan, plan["collected"])
        for part in plan["parts"]:
            self.assertTrue(
                heavy_paths.isdisjoint(part["files"]),
                f"part {part['index']} kept a heavy split file whole: {heavy_paths.intersection(part['files'])}",
            )
        for path in sorted(heavy_paths):
            expected_ids = [nid for nid in plan["collected"] if nid.split("::", 1)[0] == path]
            assigned_ids = [
                nid for part in plan["parts"] for nid in part["cases"] if nid.split("::", 1)[0] == path
            ]
            self.assertEqual(Counter(assigned_ids), Counter(expected_ids), path)
            spread = sum(1 for part in plan["parts"] if any(nid.split("::", 1)[0] == path for nid in part["cases"]))
            self.assertGreaterEqual(spread, 2, f"{path} did not spread across shards")
        # w4_regate has setUpClass shared state and must remain whole on one shard.
        self.assertEqual([p["index"] for p in plan["parts"] if REGATE_FILE in p["files"]], [2])
        self.assertEqual(self.parts(head), [0] * PART_COUNT)
        self.assertEqual(self.hosted("join", head).returncode, 0)

        # (b) Compare 8-shard skew against the old 2-file split list (empty HEAVY_SPLIT_FILES).
        gate_text = GATE.read_text(encoding="utf-8")
        old_gate = self.directory / "old-two-file-gate.sh"
        old_text = re.sub(
            r"HEAVY_SPLIT_FILES = frozenset\(\{[^}]*\}\)",
            "HEAVY_SPLIT_FILES = frozenset()",
            gate_text,
            count=1,
        )
        self.assertNotEqual(old_text, gate_text)
        old_gate.write_text(old_text, encoding="utf-8")
        old_plan = self.plan(head, script=old_gate)

        table_text = gate_text.split("# gate-weights: start\n", 1)[1].split("# gate-weights: end\n", 1)[0]
        weights = {}
        for line in table_text.splitlines():
            m = re.fullmatch(r"# weight (tests/\S+\.py(?:::\S+)?) ([1-9][0-9]*)", line)
            self.assertIsNotNone(m, line)
            weights[m[1]] = int(m[2])
        defaults = {SPLIT_FILE: 30, SERIAL_FILE: 5}

        def shard_metrics(target_plan):
            file_counts = target_plan["files"]
            totals = []
            max_bricks = []
            for part in target_plan["parts"]:
                by_file = {}
                for path in part["files"]:
                    w = weights.get(path, max(1, (file_counts[path] + 3) // 4))
                    by_file[path] = by_file.get(path, 0.0) + w
                for nid in part["cases"]:
                    path = nid.split("::", 1)[0]
                    if path in defaults:
                        cw = weights.get(nid, defaults[path])
                    else:
                        cw = weights.get(path, max(1, (file_counts[path] + 3) // 4)) / file_counts[path]
                    by_file[path] = by_file.get(path, 0.0) + cw
                totals.append(sum(by_file.values()))
                max_bricks.append(max(by_file.values()) if by_file else 0.0)
            return max(totals) - min(totals), max(max_bricks) - min(max_bricks), max(max_bricks)

        old_total_skew, old_brick_skew, old_max_brick = shard_metrics(old_plan)
        new_total_skew, new_brick_skew, new_max_brick = shard_metrics(plan)
        self.assertLess(
            new_total_skew,
            old_total_skew * 0.5,
            f"expected >=50% total skew drop: old={old_total_skew:.2f}s new={new_total_skew:.2f}s",
        )
        self.assertLess(
            new_brick_skew,
            old_brick_skew,
            f"expected brick skew drop: old={old_brick_skew:.2f}s new={new_brick_skew:.2f}s",
        )
        self.assertLess(
            new_max_brick,
            old_max_brick,
            f"expected max single-file brick drop: old={old_max_brick:.1f}s new={new_max_brick:.1f}s",
        )


class CIWorkflowAndClosedTests(unittest.TestCase):
    """Verify requirements A, B (plan failure/cancellation), and F on ci.yml and ci-closed.yml."""

    def test_a_and_b_ci_workflow_permissions_names_needs_and_plan_failure(self):
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        self.assertEqual(yaml_mapping(yaml_children(lines, "permissions")), {"contents": "read"})
        jobs = yaml_children(lines, "jobs")
        job_names = set(yaml_mapping(jobs))
        self.assertEqual(
            job_names,
            {"plan", "plan-py39", "plan-py312", "part-py39", "part-py312", "test-py39", "test-py312", "test-macos"},
        )
        for job_id in job_names:
            settings = yaml_mapping(yaml_children(jobs, job_id))
            self.assertNotIn("permissions", settings, f"{job_id} must not declare job permissions")
            # Without a limit a hung job runs for up to 360 minutes.
            limit = (
                "75" if job_id == "test-macos"
                else "5" if job_id in ("plan", "plan-py39", "plan-py312")
                else "40"
            )
            self.assertEqual(settings.get("timeout-minutes"), limit, job_id)
            if job_id in ("plan", "plan-py39", "plan-py312", "part-py39", "part-py312"):
                self.assertNotIn("ubuntu", settings["name"].lower(), f"{job_id} name must not contain ubuntu")
                self.assertEqual(settings["if"], "github.event_name != 'pull_request' || github.event.pull_request.draft == false")
        for version, runner in (("3.9", "ubuntu-24.04"), ("3.12", "ubuntu-latest")):
            suffix = "py" + version.replace(".", "")
            for stage in ("plan", "part"):
                job = yaml_children(jobs, f"{stage}-{suffix}")
                settings = yaml_mapping(job)
                self.assertEqual(settings["runs-on"], runner)
                self.assertEqual(yaml_mapping(yaml_children(job, "env"))["CI_PYTHON_VERSION"], version)
                self.assertEqual(settings["needs"], "plan" if stage == "plan" else f"[plan, plan-{suffix}]")
                if stage == "part":
                    self.assertEqual(yaml_mapping(yaml_children(job, "strategy"))["fail-fast"], "false")
            join_job = yaml_children(jobs, f"test-{suffix}")
            join_settings = yaml_mapping(join_job)
            self.assertEqual(join_settings["runs-on"], runner)
            self.assertEqual(join_settings["needs"], f"[plan, plan-{suffix}, part-{suffix}]")
            self.assertEqual(
                join_settings["if"],
                "always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)",
            )
            self.assertEqual(join_settings["name"], f"test (ubuntu-latest, py{version})")
        self.assertEqual(text.count('python-version: ${{ env.CI_PYTHON_VERSION }}'), 3)
        join_block = text.split('\n  test-py39:\n', 1)[1].split('\n  test-macos:\n', 1)[0]
        self.assertIn("VERSION_PLAN_RESULT: ${{ env.CI_PLAN_RESULT }}", join_block)
        self.assertIn("PART_RESULT: ${{ env.CI_PART_RESULT }}", join_block)
        self.assertIn("name: ci-plan-py${{ env.CI_PYTHON_VERSION }}-${{ env.CI_PLAN_ATTEMPT }}", join_block)
        self.assertIn("pattern: ci-part-py${{ env.CI_PYTHON_VERSION }}-*", join_block)
        self.assertNotIn("merge-gate-record", text)

        # Execute the real upstream check step from ci.yml
        marker = "      - name: Check upstream job results\n"
        self.assertEqual(text.count(marker), 1)
        run_block = text.split(marker, 1)[1].split("        run: |\n", 1)[1].split("\n      - uses:", 1)[0]
        import textwrap
        script = textwrap.dedent(run_block)
        for label, env, expected_rc in (
            ("all_green", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "success", "PART_RESULT": "success"}, 0),
            ("scope_plan_failed", {"PLAN_RESULT": "failure", "VERSION_PLAN_RESULT": "skipped", "PART_RESULT": "skipped"}, 1),
            ("scope_plan_cancelled", {"PLAN_RESULT": "cancelled", "VERSION_PLAN_RESULT": "skipped", "PART_RESULT": "skipped"}, 1),
            ("version_plan_failed", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "failure", "PART_RESULT": "success"}, 1),
            ("version_plan_cancelled", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "cancelled", "PART_RESULT": "success"}, 1),
            ("own_part_failed", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "success", "PART_RESULT": "failure"}, 1),
            ("own_part_cancelled", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "success", "PART_RESULT": "cancelled"}, 1),
            ("own_part_skipped", {"PLAN_RESULT": "success", "VERSION_PLAN_RESULT": "success", "PART_RESULT": "skipped"}, 1),
        ):
            with self.subTest(case=label):
                res = subprocess.run(["bash", "-c", script], env={"PATH": os.defpath, **env}, capture_output=True, text=True)
                self.assertEqual(res.returncode, expected_rc, res.stderr)

    def test_only_the_planning_jobs_fetch_history_and_no_job_caches_pip(self):
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertNotRegex(text, CACHE_SETTING)
        on_pull_request = "fetch-depth: ${{ github.event_name == 'pull_request' && '0' || '1' }}"
        for name, depth, installs in (
            ("plan", "fetch-depth: 2", 0),
            ("plan-py39", on_pull_request, 1),
            ("part-py39", "fetch-depth: 1", 1),
            ("test-py39", "fetch-depth: 1", 0),
            ("test-macos", "fetch-depth: 1", 1),
        ):
            with self.subTest(job=name):
                lines = job_lines(CI_WORKFLOW, name)
                self.assertEqual(job_depths(CI_WORKFLOW, name), [depth])
                self.assertEqual(
                    [line for line in lines if "pip" in line and line.startswith("run:")],
                    [PIP_INSTALL] * installs,
                )
                if installs:
                    self.assertIn("uses: actions/cache@v4", lines)
                else:
                    self.assertNotIn("uses: actions/cache@v4", lines)
        # Python 3.12 runs the steps of Python 3.9.
        for stage, job_prefix in (("plan", "plan"), ("part", "part"), ("join", "test")):
            self.assertIn(f"steps: &ubuntu-{stage}-steps", job_lines(CI_WORKFLOW, f"{job_prefix}-py39"))
            self.assertEqual(job_lines(CI_WORKFLOW, f"{job_prefix}-py312")[-1], f"steps: *ubuntu-{stage}-steps")
            self.assertEqual(job_depths(CI_WORKFLOW, f"{job_prefix}-py312"), [])

    def test_f_closed_pr_workflow_and_concurrency_groups(self):
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        closed_text = CI_CLOSED_WORKFLOW.read_text(encoding="utf-8")
        ci_lines = _prepare_yaml_lines(ci_text)
        closed_lines = _prepare_yaml_lines(closed_text)

        self.assertEqual(yaml_mapping(yaml_children(closed_lines, "permissions")), {"contents": "read"})
        closed_triggers = yaml_children(closed_lines, "on")
        self.assertEqual(yaml_mapping(closed_triggers), {"pull_request": ""})
        self.assertEqual(yaml_mapping(yaml_children(closed_triggers, "pull_request")), {"types": "[closed]"})
        ci_pr = yaml_mapping(yaml_children(yaml_children(ci_lines, "on"), "pull_request"))
        self.assertNotIn("closed", ci_pr["types"])

        closed_jobs = yaml_children(closed_lines, "jobs")
        for job_id in yaml_mapping(closed_jobs):
            settings = yaml_mapping(yaml_children(closed_jobs, job_id))
            self.assertNotIn("permissions", settings)
            self.assertNotIn("ubuntu", settings["name"].lower())
            self.assertNotIn("test (ubuntu-latest, py3.9)", settings["name"])
            self.assertNotIn("test (ubuntu-latest, py3.12)", settings["name"])
        self.assertNotIn("pytest", closed_text)
        self.assertNotIn("merge_gate", closed_text)

        ci_conc = yaml_mapping(yaml_children(ci_lines, "concurrency"))
        closed_conc = yaml_mapping(yaml_children(closed_lines, "concurrency"))
        self.assertEqual(closed_conc["cancel-in-progress"], "true")
        self.assertEqual(ci_conc["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")
        self.assertNotIn("github.ref", closed_conc["group"])
        self.assertNotIn("github.workflow", closed_conc["group"])
        self.assertNotIn("github.workflow", ci_conc["group"])
        self.assertEqual(closed_conc["group"], "${{ format('ci-pr-{0}', github.event.pull_request.number) }}")
        self.assertEqual(
            ci_conc["group"],
            "${{ github.event_name == 'pull_request' && format('ci-pr-{0}', github.event.pull_request.number) || format('ci-ref-{0}', github.ref) }}",
        )

        # Evaluate both concurrency expressions for open PR, merged close, unmerged close, and push to main
        def eval_group(expr, *, event_name, pr_number=None, ref="refs/heads/main"):
            if expr == "${{ format('ci-pr-{0}', github.event.pull_request.number) }}":
                return f"ci-pr-{pr_number}"
            if expr == "${{ github.event_name == 'pull_request' && format('ci-pr-{0}', github.event.pull_request.number) || format('ci-ref-{0}', github.ref) }}":
                return f"ci-pr-{pr_number}" if event_name == "pull_request" else f"ci-ref-{ref}"
            raise AssertionError(f"unexpected concurrency expression: {expr}")

        pr_open = eval_group(ci_conc["group"], event_name="pull_request", pr_number=42, ref="refs/pull/42/merge")
        pr_merged = eval_group(closed_conc["group"], event_name="pull_request", pr_number=42, ref="refs/heads/main")
        pr_closed = eval_group(closed_conc["group"], event_name="pull_request", pr_number=42, ref="refs/pull/42/merge")
        other_pr = eval_group(ci_conc["group"], event_name="pull_request", pr_number=43, ref="refs/pull/43/merge")
        main_push = eval_group(ci_conc["group"], event_name="push", ref="refs/heads/main")

        self.assertEqual(pr_open, pr_merged)
        self.assertEqual(pr_open, pr_closed)
        self.assertNotEqual(pr_merged, main_push)
        self.assertNotEqual(pr_closed, main_push)
        self.assertNotEqual(pr_open, other_pr)
