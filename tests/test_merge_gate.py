import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tests.synthetic_shapes import mail_address
from tests.test_boundary import (
    _parse_yaml_flow_list,
    _parse_yaml_mapping_sequence,
    _prepare_yaml_lines,
    _split_yaml_key_value,
    _strip_yaml_scalar,
)


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts/ci/merge_gate.sh"
RECORD_WRITER = ROOT / "scripts/ci/merge_gate_record.sh"
LEAK_SCANNER = ROOT / "scripts/leak_scan.py"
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


def _yaml_children(block, key):
    (start,) = [
        index for index, (indent, value) in enumerate(block)
        if indent == block[0][0] and _split_yaml_key_value(value) == (key, "")
    ]
    end = next(
        (index for index in range(start + 1, len(block)) if block[index][0] <= block[start][0]),
        len(block),
    )
    return block[start + 1:end]


def _yaml_mapping(block):
    entries = [_split_yaml_key_value(value) for indent, value in block if indent == block[0][0]]
    result = {key: _strip_yaml_scalar(value) for key, value in entries}
    if len(result) != len(entries):
        raise AssertionError(f"duplicate YAML mapping keys: {entries!r}")
    return result


def _yaml_step_blocks(steps_block):
    dash_indent = steps_block[0][0]
    starts = [
        index for index, (indent, value) in enumerate(steps_block)
        if indent == dash_indent and (value == "-" or value.startswith("- "))
    ]
    blocks = []
    for idx, start in enumerate(starts):
        end = starts[idx + 1] if idx + 1 < len(starts) else len(steps_block)
        blocks.append(steps_block[start:end])
    return blocks


def _yaml_step_with(step_block):
    item_indent = step_block[0][0] + 2
    normalized = []
    for index, (indent, value) in enumerate(step_block):
        if index == 0 and value.startswith("- "):
            normalized.append((item_indent, value[2:].lstrip(" ")))
        else:
            normalized.append((indent, value))
    if not any(
        indent == item_indent and _split_yaml_key_value(value) == ("with", "")
        for indent, value in normalized
    ):
        return {}
    return _yaml_mapping(_yaml_children(normalized, "with"))


def _extract_job_raw(workflow_text, job_name):
    jobs_body = workflow_text.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):\n", jobs_body)
    jobs = dict(zip(parts[1::2], parts[2::2]))
    return jobs[job_name]


def _extract_step_run(job_raw, step_name):
    marker = f"      - name: {step_name}\n"
    if marker not in job_raw:
        raise AssertionError(f"step not found: {step_name}")
    after = job_raw.split(marker, 1)[1]
    run_part = after.split("        run: |\n", 1)[1]
    collected = []
    for line in run_part.splitlines():
        if line.strip() and not line.startswith("          "):
            break
        collected.append(line)
    return textwrap.dedent("\n".join(collected)) + "\n"


def _parse_needs(raw_value):
    if not raw_value:
        return []
    if raw_value.startswith("["):
        return _parse_yaml_flow_list(raw_value)
    return [_strip_yaml_scalar(raw_value)]


class MergeGateV2Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.repo = self.directory / "repo"
        self.repo.mkdir()
        self.record = self.directory / "record"
        self.bundle = self.directory / "merged-tree.bundle"
        self.test_result = self.directory / "test-result"
        self.phase_log = self.directory / "phases"
        tools = self.directory / "bin"
        tools.mkdir()
        stub = tools / "python"
        stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
        stub.chmod(0o755)
        (tools / "python3").symlink_to(stub.name)
        self.base_env = {
            "PATH": f"{os.defpath}",
            "HOME": str(self.directory),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
            "WORKRO_GATE_RECORD": str(self.record),
        }
        self.stub_env = {
            **self.base_env,
            "PATH": f"{tools}{os.pathsep}{os.defpath}",
            "REAL_PYTHON": sys.executable,
            "PHASE_LOG": str(self.phase_log),
        }
        self.git("init", "-q", "--template=")
        self.base = self.commit("base.txt", "clean base")

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            env=self.base_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, name, content, parent=None):
        if parent is not None:
            self.git("checkout", "-q", "--detach", parent)
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + "\n", encoding="utf-8")
        self.git("add", "--", name)
        self.git(*IDENTITY, "commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def run_record_writer(self, *args, extra_env=None):
        env = {
            **self.base_env,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.defpath}",
            **(extra_env or {}),
        }
        return subprocess.run(
            ["bash", str(RECORD_WRITER), *args],
            cwd=self.directory,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_v2_g3_record_writer_produces_five_lines_and_fails_on_failed_test_or_leak(self):
        first = self.commit("first.txt", "clean first", self.base)
        second = self.commit("second.txt", "clean second", self.base)
        self.git("checkout", "-q", "--detach", self.base)
        self.git("checkout", first, "--", "first.txt")
        self.git("checkout", second, "--", "second.txt")
        expected_tree = self.git("write-tree")
        self.git("reset", "--hard", self.base)

        # 1. Build mode creates bundle and outputs exact tree SHA without running any tests or head code.
        gh_output = self.directory / "github-output"
        build_res = subprocess.run(
            [
                "bash", str(GATE), "--build",
                "--bundle", str(self.bundle),
                "--output", str(gh_output),
                self.base, first, second,
            ],
            cwd=self.repo,
            env=self.stub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr + build_res.stdout)
        self.assertEqual(build_res.stdout.strip(), expected_tree)
        self.assertEqual(gh_output.read_text(encoding="utf-8").strip(), f"tree_sha={expected_tree}")
        self.assertTrue(self.bundle.is_file())
        self.assertFalse(self.phase_log.exists(), "build mode must not run tests or leak scan")
        self.assertFalse(self.record.exists(), "build mode must not write a gate record")

        # 2. Test mode verifies tree SHA, runs only suite + serial (no leak scan, no gate record).
        test_res = subprocess.run(
            [
                "bash", str(GATE), "--test",
                "--bundle", str(self.bundle),
                "--tree-sha", expected_tree,
                "--result-file", str(self.test_result),
            ],
            cwd=self.directory,
            env=self.stub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(test_res.returncode, 0, test_res.stderr + test_res.stdout)
        self.assertFalse(self.record.exists(), "test mode must not write a gate record")
        phases = [line.split()[0] for line in self.phase_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(phases, ["suite", "serial"])

        # 3. Record writer on clean synthetic tree + passing test-job result produces exact 5 lines.
        step_summary = self.directory / "step-summary.md"
        rec_ok = self.run_record_writer(
            "--tree-sha", expected_tree,
            "--bundle", str(self.bundle),
            "--test-result", str(self.test_result),
            "--test-job-result", "success",
            "--scanner", str(LEAK_SCANNER),
            "--base-sha", self.base,
            "--head-shas", f"{first} {second}",
            extra_env={"GITHUB_STEP_SUMMARY": str(step_summary)},
        )
        self.assertEqual(rec_ok.returncode, 0, rec_ok.stderr + rec_ok.stdout)
        lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[:4], [expected_tree, "2 passed in 0.01s", "1 passed in 0.01s", "leak=0"])
        self.assertRegex(lines[4], r"^suite_seconds=\d+$")
        summary_text = step_summary.read_text(encoding="utf-8")
        self.assertIn(self.base, summary_text)
        self.assertIn(first, summary_text)
        self.assertIn(second, summary_text)

        # 3b. Record writer also works with --tree-dir against a local synthetic merged repo.
        tree_repo = self.directory / "tree-repo"
        tree_repo.mkdir()
        self.git("init", "-q", "--template=", cwd=tree_repo)
        self.git("fetch", "-q", "--no-tags", str(self.bundle), "refs/merge-gate/tree", cwd=tree_repo)
        self.git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=tree_repo)
        rec_dir = self.run_record_writer(
            "--tree-sha", expected_tree,
            "--tree-dir", str(tree_repo),
            "--test-result", str(self.test_result),
            "--scanner", str(LEAK_SCANNER),
        )
        self.assertEqual(rec_dir.returncode, 0, rec_dir.stderr + rec_dir.stdout)
        dir_lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(dir_lines[:4], [expected_tree, "2 passed in 0.01s", "1 passed in 0.01s", "leak=0"])
        self.assertRegex(dir_lines[4], r"^suite_seconds=\d+$")
        self.assertEqual(len(dir_lines), 5)

        # 4. Failing test-job results (suite failure, serial failure, failed test_job_result, summary failure) yield failing record.
        for label, extra_args, expected_idx, expected_substr in (
            (
                "suite_rc_nonzero",
                [
                    "--suite-summary", "1 failed in 0.01s",
                    "--serial-summary", "1 passed in 0.01s",
                    "--suite-seconds", "7",
                    "--suite-rc", "1",
                    "--serial-rc", "0",
                ],
                1,
                "1 failed in 0.01s",
            ),
            (
                "serial_rc_nonzero",
                [
                    "--suite-summary", "2 passed in 0.01s",
                    "--serial-summary", "1 failed in 0.01s",
                    "--suite-seconds", "7",
                    "--suite-rc", "0",
                    "--serial-rc", "1",
                ],
                2,
                "1 failed in 0.01s",
            ),
            (
                "failed_summary_text_with_zero_rc",
                [
                    "--suite-summary", "1 failed in 0.01s",
                    "--serial-summary", "1 passed in 0.01s",
                    "--suite-seconds", "7",
                ],
                1,
                "1 failed in 0.01s",
            ),
            (
                "failed_test_job_result_overrides_green_lines",
                [
                    "--suite-summary", "2 passed in 0.01s",
                    "--serial-summary", "1 passed in 0.01s",
                    "--suite-seconds", "7",
                    "--test-job-result", "failure",
                ],
                1,
                "failed: test job failure",
            ),
        ):
            with self.subTest(case=label):
                res = self.run_record_writer(
                    "--tree-sha", expected_tree,
                    "--bundle", str(self.bundle),
                    "--scanner", str(LEAK_SCANNER),
                    *extra_args,
                )
                self.assertNotEqual(res.returncode, 0, res.stderr + res.stdout)
                rec_lines = self.record.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(rec_lines), 5)
                self.assertEqual(rec_lines[0], expected_tree)
                self.assertIn(expected_substr, rec_lines[expected_idx])
                self.assertEqual(rec_lines[3], "leak=0")
                self.assertEqual(rec_lines[4], "suite_seconds=7")

        # 5. Tampered head leak_scan.py is never executed; base leak scanner catches leak on read-only copy.
        marker = self.directory / "head-scanner-ran"
        leaked_head = self.commit("leaked.txt", f"contact={mail_address()}", self.base)
        tampered_head = self.commit(
            "scripts/leak_scan.py",
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\nraise SystemExit(0)\n",
            leaked_head,
        )
        tampered_tree = self.git("rev-parse", f"{tampered_head}^{{tree}}")
        tampered_bundle = self.directory / "tampered.bundle"
        build_tampered = subprocess.run(
            ["bash", str(GATE), "--build", "--bundle", str(tampered_bundle), self.base, tampered_head],
            cwd=self.repo,
            env=self.base_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(build_tampered.returncode, 0, build_tampered.stderr)
        self.assertEqual(build_tampered.stdout.strip(), tampered_tree)

        rec_leak = self.run_record_writer(
            "--tree-sha", tampered_tree,
            "--bundle", str(tampered_bundle),
            "--scanner", str(LEAK_SCANNER),
            "--suite-summary", "2 passed in 0.01s",
            "--serial-summary", "1 passed in 0.01s",
            "--suite-seconds", "3",
        )
        self.assertNotEqual(rec_leak.returncode, 0)
        self.assertFalse(marker.exists(), "head's tampered leak_scan.py must never execute")
        leak_lines = self.record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            leak_lines,
            [tampered_tree, "2 passed in 0.01s", "1 passed in 0.01s", "leak=1", "suite_seconds=3"],
        )

        # 6. Scanner receives a read-only copy of the merged tree (writes fail with PermissionError).
        ro_probe = self.directory / "ro_probe.py"
        ro_probe.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "try:\n"
            "    Path('base.txt').write_text('mutated', encoding='utf-8')\n"
            "except PermissionError:\n"
            "    sys.exit(0)\n"
            "sys.exit(99)\n",
            encoding="utf-8",
        )
        rec_ro = self.run_record_writer(
            "--tree-sha", expected_tree,
            "--bundle", str(self.bundle),
            "--scanner", str(ro_probe),
            "--suite-summary", "2 passed in 0.01s",
            "--serial-summary", "1 passed in 0.01s",
            "--suite-seconds", "4",
        )
        self.assertEqual(rec_ro.returncode, 0, rec_ro.stderr + rec_ro.stdout)

        # 7. Tree SHA mismatch is refused fail-closed in both --test and merge_gate_record.sh.
        wrong_sha = "0" * 40
        bad_test = subprocess.run(
            [
                "bash", str(GATE), "--test",
                "--bundle", str(self.bundle),
                "--tree-sha", wrong_sha,
                "--result-file", str(self.test_result),
            ],
            cwd=self.directory,
            env=self.stub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(bad_test.returncode, 0)
        self.assertFalse(self.test_result.exists())

        bad_rec = self.run_record_writer(
            "--tree-sha", wrong_sha,
            "--bundle", str(self.bundle),
            "--scanner", str(LEAK_SCANNER),
            "--suite-summary", "2 passed in 0.01s",
            "--serial-summary", "1 passed in 0.01s",
            "--suite-seconds", "4",
        )
        self.assertNotEqual(bad_rec.returncode, 0)
        self.assertFalse(self.record.exists())

    def test_v2_build_preserves_gitattributes_union_merge(self):
        (self.repo / ".gitattributes").write_text("sample.txt merge=union\n", encoding="utf-8")
        (self.repo / "sample.txt").write_text("initial\n", encoding="utf-8")
        self.git("add", "--", ".gitattributes", "sample.txt")
        self.git(*IDENTITY, "commit", "-qm", "union-root")
        root = self.git("rev-parse", "HEAD")

        union_base = self.commit("sample.txt", "base-value", root)
        union_head = self.commit("sample.txt", "head-value", root)

        self.git("checkout", "-q", "--detach", union_base)
        expected_tree = self.git("merge-tree", "--write-tree", union_base, union_head).splitlines()[0]

        legacy_res = subprocess.run(
            ["bash", str(GATE), union_base, union_head],
            cwd=self.repo,
            env=self.stub_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(legacy_res.returncode, 0, legacy_res.stderr + legacy_res.stdout)
        self.assertEqual(self.record.read_text(encoding="utf-8").splitlines()[0], expected_tree)
        self.record.unlink()

        # Even if the caller repo is checked out elsewhere with dirty .gitattributes,
        # --build checks out base cleanly and preserves base's merge=union outcome.
        self.git("checkout", "-q", "--detach", union_head)
        (self.repo / ".gitattributes").write_text("# uncommitted override\n", encoding="utf-8")

        gh_output = self.directory / "union-gh-out"
        build_res = subprocess.run(
            [
                "bash", str(GATE), "--build",
                "--bundle", str(self.bundle),
                "--output", str(gh_output),
                union_base, union_head,
            ],
            cwd=self.repo,
            env=self.base_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr + build_res.stdout)
        self.assertEqual(build_res.stdout.strip(), expected_tree)
        self.assertEqual(gh_output.read_text(encoding="utf-8").strip(), f"tree_sha={expected_tree}")
        self.assertTrue(self.bundle.is_file())

    def test_v2_build_rejects_conflict_using_attributes_added_by_an_earlier_head(self):
        build_run = _extract_step_run(
            _extract_job_raw(WORKFLOW.read_text(encoding="utf-8"), "build"),
            "Fetch and build the merged tree",
        )
        initial = self.commit("sample.txt", "start\nunchanged\nend", self.base)
        origin = self.directory / "origin.git"
        self.git("init", "-q", "--bare", "--template=", str(origin), cwd=self.directory)
        self.git("remote", "add", "origin", str(origin))
        output = self.directory / "gh-output"

        for mode in ("legacy", "stale-v2"):
            with self.subTest(base=mode):
                base = initial
                if mode == "stale-v2":
                    # A base can advertise --build while predating the fix in this workflow.
                    base = self.commit(
                        "scripts/ci/merge_gate.sh", 'case "$1" in\n  --build) exit 0 ;;\nesac', base,
                    )
                self.git("checkout", "-q", "--detach", base)
                (self.repo / ".gitattributes").write_text("sample.txt merge=binary\n", encoding="utf-8")
                self.git("add", "--", ".gitattributes")
                first = self.commit("sample.txt", "first\nunchanged\nend")
                second = self.commit("sample.txt", "start\nunchanged\nsecond", base)
                self.git(
                    "push", "-q", "origin", f"{first}:refs/heads/{mode}-first",
                    f"{second}:refs/heads/{mode}-second",
                )
                self.git("checkout", "-q", "--detach", base)

                workflow = ["bash", "-c", build_run]
                cli = [
                    "bash", str(GATE), "--build", "--bundle", str(self.bundle),
                    "--output", str(output), base, first, second,
                ]
                for entry, command in (("workflow", workflow), ("cli", cli)):
                    with self.subTest(entry=entry):
                        output.unlink(missing_ok=True)
                        result = subprocess.run(
                            command, cwd=self.repo, env={
                                **self.base_env,
                                "BASE_SHA": base,
                                "HEAD_SHAS": f"{first} {second}",
                                "WORKRO_GATE_BUNDLE": str(self.bundle),
                                "GITHUB_OUTPUT": str(output),
                            },
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
                        self.assertIn(f"merge failed for head {second}", result.stderr)
                        self.assertFalse(self.bundle.exists())
                        self.assertFalse(output.exists())

    def test_v2_workflow_end_to_end_on_legacy_and_v2_base(self):
        workflow_text = WORKFLOW.read_text(encoding="utf-8")
        build_run = _extract_step_run(_extract_job_raw(workflow_text, "build"), "Fetch and build the merged tree")
        test_run = _extract_step_run(_extract_job_raw(workflow_text, "test"), "Run suites on the verified merged tree")
        record_run = _extract_step_run(_extract_job_raw(workflow_text, "record"), "Scan merged tree and write merge gate record")

        legacy_gate_body = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            ': "${WORKRO_GATE_RECORD:?set WORKRO_GATE_RECORD to the output file in an existing directory}"\n'
            "exit 1\n"
        )
        scanner_source = LEAK_SCANNER.read_text(encoding="utf-8")
        v2_gate_source = GATE.read_text(encoding="utf-8")
        v2_record_source = RECORD_WRITER.read_text(encoding="utf-8")

        for mode in ("legacy_base", "v2_base"):
            with self.subTest(mode=mode):
                case_dir = self.directory / f"wf-{mode}"
                origin_repo = case_dir / "origin.git"
                work_repo = case_dir / "work"
                record_checkout = case_dir / "record-base"
                case_dir.mkdir()
                self.git("init", "-q", "--bare", "--template=", str(origin_repo), cwd=case_dir)
                work_repo.mkdir()
                self.git("init", "-q", "--template=", cwd=work_repo)
                self.git("remote", "add", "origin", str(origin_repo), cwd=work_repo)

                def _commit_files(files, msg, parent=None):
                    if parent is not None:
                        self.git("checkout", "-q", "--detach", parent, cwd=work_repo)
                    for rel, content in files.items():
                        path = work_repo / rel
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(content, encoding="utf-8")
                        self.git("add", "--", rel, cwd=work_repo)
                    self.git(*IDENTITY, "commit", "-qm", msg, cwd=work_repo)
                    return self.git("rev-parse", "HEAD", cwd=work_repo)

                base_files = {
                    ".gitattributes": "sample.txt merge=union\n",
                    "sample.txt": "init\n",
                    "scripts/leak_scan.py": scanner_source,
                    "scripts/ci/merge_gate.sh": legacy_gate_body if mode == "legacy_base" else v2_gate_source,
                }
                if mode == "v2_base":
                    base_files["scripts/ci/merge_gate_record.sh"] = v2_record_source
                root_sha = _commit_files(base_files, "root")
                base_sha = _commit_files({"sample.txt": "base-line\n"}, "base", root_sha)
                clean_head = _commit_files({"sample.txt": "head-line\n", "clean.txt": "ok\n"}, "clean-head", root_sha)

                marker = case_dir / "head-scanner-ran"
                tampered_head = _commit_files(
                    {
                        "leaked.txt": f"contact={mail_address()}\n",
                        "scripts/leak_scan.py": f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\nraise SystemExit(0)\n",
                    },
                    "tampered-head",
                    base_sha,
                )

                self.git("push", "-q", "origin", f"{base_sha}:refs/heads/base", f"{clean_head}:refs/heads/clean", f"{tampered_head}:refs/heads/tampered", cwd=work_repo)
                self.git("checkout", "-q", "--detach", base_sha, cwd=work_repo)
                expected_clean_tree = self.git("merge-tree", "--write-tree", base_sha, clean_head, cwd=work_repo).splitlines()[0]

                # 1. Build job step on base_sha checkout.
                bundle_path = case_dir / "merged-tree.bundle"
                gh_out = case_dir / "gh-output"
                build_res = subprocess.run(
                    ["bash", "-c", build_run],
                    cwd=work_repo,
                    env={
                        **self.base_env,
                        "BASE_SHA": base_sha,
                        "HEAD_SHAS": clean_head,
                        "WORKRO_GATE_BUNDLE": str(bundle_path),
                        "GITHUB_OUTPUT": str(gh_out),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(build_res.returncode, 0, build_res.stderr + build_res.stdout)
                self.assertEqual(gh_out.read_text(encoding="utf-8").strip(), f"tree_sha={expected_clean_tree}")
                self.assertTrue(bundle_path.is_file())

                # 2. Test job step in isolated directory without base checkout.
                test_dir = case_dir / "test-runner"
                test_dir.mkdir()
                test_result_path = case_dir / "merge-gate-test-result"
                phase_log = case_dir / "phases.log"
                test_res = subprocess.run(
                    ["bash", "-c", test_run],
                    cwd=test_dir,
                    env={
                        **self.stub_env,
                        "PHASE_LOG": str(phase_log),
                        "EXPECTED_TREE_SHA": expected_clean_tree,
                        "WORKRO_GATE_BUNDLE": str(bundle_path),
                        "WORKRO_GATE_TEST_RESULT": str(test_result_path),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(test_res.returncode, 0, test_res.stderr + test_res.stdout)
                self.assertEqual(
                    [line.split()[0] for line in phase_log.read_text(encoding="utf-8").splitlines()],
                    ["suite", "serial"],
                )

                # 3. Record job step on isolated base_sha checkout.
                self.git("clone", "-q", "--no-checkout", str(origin_repo), str(record_checkout), cwd=case_dir)
                self.git("checkout", "-q", "--detach", base_sha, cwd=record_checkout)
                gate_record_path = case_dir / "merge-gate-record"
                step_summary_path = case_dir / "step-summary.md"
                rec_env = {
                    **self.base_env,
                    "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.defpath}",
                    "BASE_SHA": base_sha,
                    "HEAD_SHAS": clean_head,
                    "EXPECTED_TREE_SHA": expected_clean_tree,
                    "TEST_JOB_RESULT": "success",
                    "WORKRO_GATE_BUNDLE": str(bundle_path),
                    "WORKRO_GATE_TEST_RESULT": str(test_result_path),
                    "WORKRO_GATE_RECORD": str(gate_record_path),
                    "GITHUB_STEP_SUMMARY": str(step_summary_path),
                }
                rec_res = subprocess.run(
                    ["bash", "-c", record_run],
                    cwd=record_checkout,
                    env=rec_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(rec_res.returncode, 0, rec_res.stderr + rec_res.stdout)
                rec_lines = gate_record_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(rec_lines), 5)
                self.assertEqual(rec_lines[:4], [expected_clean_tree, "2 passed in 0.01s", "1 passed in 0.01s", "leak=0"])
                self.assertRegex(rec_lines[4], r"^suite_seconds=\d+$")
                summary_text = step_summary_path.read_text(encoding="utf-8")
                self.assertIn(base_sha, summary_text)
                self.assertIn(clean_head, summary_text)

                # 4. Failed test job result yields failing record.
                fail_rec = subprocess.run(
                    ["bash", "-c", record_run],
                    cwd=record_checkout,
                    env={**rec_env, "TEST_JOB_RESULT": "failure"},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(fail_rec.returncode, 0)
                self.assertIn("failed: test job failure", gate_record_path.read_text(encoding="utf-8").splitlines()[1])

                # 5. Tampered head leak_scan.py never executes; base scanner catches leak.
                tampered_bundle = case_dir / "tampered.bundle"
                tampered_out = case_dir / "tampered-gh-out"
                tampered_tree = self.git("rev-parse", f"{tampered_head}^{{tree}}", cwd=work_repo)
                b_tamp = subprocess.run(
                    ["bash", "-c", build_run],
                    cwd=work_repo,
                    env={
                        **self.base_env,
                        "BASE_SHA": base_sha,
                        "HEAD_SHAS": tampered_head,
                        "WORKRO_GATE_BUNDLE": str(tampered_bundle),
                        "GITHUB_OUTPUT": str(tampered_out),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(b_tamp.returncode, 0, b_tamp.stderr + b_tamp.stdout)
                self.assertEqual(tampered_out.read_text(encoding="utf-8").strip(), f"tree_sha={tampered_tree}")

                r_tamp = subprocess.run(
                    ["bash", "-c", record_run],
                    cwd=record_checkout,
                    env={
                        **rec_env,
                        "HEAD_SHAS": tampered_head,
                        "EXPECTED_TREE_SHA": tampered_tree,
                        "WORKRO_GATE_BUNDLE": str(tampered_bundle),
                    },
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(r_tamp.returncode, 0)
                self.assertFalse(marker.exists(), "tampered head leak_scan.py must never execute")
                self.assertEqual(gate_record_path.read_text(encoding="utf-8").splitlines()[3], "leak=1")


class MergeGateWorkflowTests(unittest.TestCase):
    def test_v2_g1_three_jobs_chained_and_record_isolated_to_base(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        jobs_block = _yaml_children(lines, "jobs")
        self.assertEqual(list(_yaml_mapping(jobs_block).keys()), ["build", "test", "record"])

        build_job = _yaml_children(jobs_block, "build")
        test_job = _yaml_children(jobs_block, "test")
        record_job = _yaml_children(jobs_block, "record")

        self.assertNotIn("needs", _yaml_mapping(build_job))
        build_outputs = _yaml_mapping(_yaml_children(build_job, "outputs"))
        self.assertIn("tree_sha", build_outputs)

        self.assertEqual(_parse_needs(_yaml_mapping(test_job).get("needs", "")), ["build"])
        record_needs = _parse_needs(_yaml_mapping(record_job).get("needs", ""))
        self.assertIn("test", record_needs)
        self.assertTrue(set(record_needs) <= {"build", "test"})

        # Build job runs no tests or leak scanner and checks out base_sha.
        build_raw = _extract_job_raw(text, "build")
        self.assertNotIn("pytest", build_raw)
        self.assertNotIn("leak_scan.py", build_raw)
        build_steps_block = _yaml_children(build_job, "steps")
        build_checkouts = [
            _yaml_step_with(block)
            for block, step in zip(_yaml_step_blocks(build_steps_block), _parse_yaml_mapping_sequence(build_steps_block))
            if any(use.startswith("actions/checkout@") for use in step.get("uses", []))
        ]
        self.assertEqual(len(build_checkouts), 1)
        self.assertEqual(build_checkouts[0].get("ref"), "${{ inputs.base_sha }}")

        # Test job writes no gate record and runs no leak scanner.
        test_raw = _extract_job_raw(text, "test")
        self.assertNotIn("merge-gate-record", test_raw)
        self.assertNotIn("leak_scan.py", test_raw)
        self.assertIn("needs.build.outputs.tree_sha", test_raw)

        # Record job checks out ONLY base_sha, runs no head script, and uploads merge-gate-record.
        record_steps_block = _yaml_children(record_job, "steps")
        record_steps = _parse_yaml_mapping_sequence(record_steps_block)
        record_checkouts = [
            _yaml_step_with(block)
            for block, step in zip(_yaml_step_blocks(record_steps_block), record_steps)
            if any(use.startswith("actions/checkout@") for use in step.get("uses", []))
        ]
        self.assertEqual(len(record_checkouts), 1)
        self.assertEqual(record_checkouts[0].get("ref"), "${{ inputs.base_sha }}")

        record_raw = _extract_job_raw(text, "record")
        for forbidden in ("git fetch", "git merge", "pytest", "merge_gate.sh"):
            self.assertNotIn(forbidden, record_raw)
        self.assertIn("bash scripts/ci/merge_gate_record.sh", record_raw)
        (upload,) = [
            (block, step)
            for block, step in zip(_yaml_step_blocks(record_steps_block), record_steps)
            if any(use.startswith("actions/upload-artifact@") for use in step.get("uses", []))
        ]
        self.assertEqual(upload[1]["if"], ["${{ always() }}"])
        self.assertEqual(_yaml_step_with(upload[0]).get("name"), "merge-gate-record")

    def test_v2_g2_every_action_uses_pinned_to_40_hex_sha(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        jobs_block = _yaml_children(lines, "jobs")
        pinned_re = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
        raw_uses_re = re.compile(r"^\s*(?:-\s*)?uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40})\s+#\s*v\d+(?:\.\d+)*\s*$")

        seen_uses = []
        for job_name in _yaml_mapping(jobs_block):
            job_block = _yaml_children(jobs_block, job_name)
            steps = _parse_yaml_mapping_sequence(_yaml_children(job_block, "steps"))
            job_uses = [use for step in steps for use in step.get("uses", [])]
            self.assertTrue(job_uses, f"job {job_name} has no action uses")
            for use in job_uses:
                self.assertRegex(use, pinned_re, f"unpinned action in job {job_name}: {use}")
                seen_uses.append(use)

        actions_seen = {use.split("@", 1)[0] for use in seen_uses}
        self.assertEqual(
            actions_seen,
            {"actions/checkout", "actions/setup-python", "actions/upload-artifact", "actions/download-artifact"},
        )

        raw_uses_lines = [line for line in text.splitlines() if re.match(r"^\s*(?:-\s*)?uses:", line)]
        self.assertEqual(len(raw_uses_lines), len(seen_uses))
        for raw_line in raw_uses_lines:
            self.assertRegex(raw_line, raw_uses_re, f"uses line missing 40-hex SHA or trailing version comment: {raw_line!r}")

    def test_v2_g4_build_step_refuses_invalid_sha_and_multiline_heads_before_fetch(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        build_raw = _extract_job_raw(text, "build")
        validate_run = _extract_step_run(build_raw, "Validate inputs")
        fetch_build_run = _extract_step_run(build_raw, "Fetch and build the merged tree")

        valid_base = "a" * 40
        valid_h1 = "b" * 40
        valid_h2 = "c" * 40
        invalid_cases = (
            ("short_base", "a" * 12, valid_h1),
            ("non_hex_base", "g" * 40, valid_h1),
            ("short_head", valid_base, f"{valid_h1} {valid_h2[:12]}"),
            ("non_hex_head", valid_base, "z" * 40),
            ("multiline_lf_heads", valid_base, f"{valid_h1}\n{valid_h2}"),
            ("multiline_crlf_heads", valid_base, f"{valid_h1}\r\n{valid_h2}"),
            ("empty_heads", valid_base, ""),
            ("whitespace_heads", valid_base, "   "),
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            call_log = tmp_path / "calls.log"
            stub = textwrap.dedent("""\
                git() {
                    printf 'git %s\\n' "$*" >> "$CALL_LOG"
                    return 1
                }
            """)
            base_env = {"PATH": os.defpath, "CALL_LOG": str(call_log)}
            for step_name, run_script in (("Validate inputs", validate_run), ("Fetch and build the merged tree", fetch_build_run)):
                for label, base_sha, head_shas in (*invalid_cases, ("valid", valid_base, f"{valid_h1} {valid_h2}")):
                    with self.subTest(step=step_name, case=label):
                        call_log.unlink(missing_ok=True)
                        res = subprocess.run(
                            ["bash", "-c", stub + "\n" + run_script],
                            cwd=tmp_path,
                            env={**base_env, "BASE_SHA": base_sha, "HEAD_SHAS": head_shas},
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if label == "valid" and step_name == "Fetch and build the merged tree":
                            self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
                            self.assertEqual(
                                call_log.read_text(encoding="utf-8").splitlines(),
                                [f"git fetch --no-tags origin {base_sha} {head_shas}"],
                            )
                        else:
                            self.assertEqual(res.returncode, 0 if label == "valid" else 2, res.stderr + res.stdout)
                            self.assertFalse(call_log.exists(), "validation unexpectedly ran git")

    def test_g5_workflow_boundary(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)

        triggers = _yaml_children(lines, "on")
        self.assertEqual(_yaml_mapping(triggers), {"workflow_dispatch": ""})
        inputs = _yaml_children(_yaml_children(triggers, "workflow_dispatch"), "inputs")
        self.assertEqual(_yaml_mapping(inputs), {"base_sha": "", "head_shas": ""})
        for name in _yaml_mapping(inputs):
            settings = _yaml_mapping(_yaml_children(inputs, name))
            self.assertEqual(settings["required"], "true")
            self.assertEqual(settings["type"], "string")
        self.assertEqual(_yaml_mapping(_yaml_children(lines, "permissions")), {"contents": "read"})
        env = _yaml_mapping(_yaml_children(lines, "env"))
        self.assertEqual(env, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
        jobs = _yaml_children(lines, "jobs")
        self.assertEqual(_yaml_mapping(jobs), {"build": "", "test": "", "record": ""})
        for job_name in ("build", "test", "record"):
            job = _yaml_children(jobs, job_name)
            self.assertEqual(_yaml_mapping(job)["runs-on"], "ubuntu-latest")
            for forbidden in ("permissions", "environment", "continue-on-error"):
                self.assertNotIn(forbidden, _yaml_mapping(job))
            steps = _parse_yaml_mapping_sequence(_yaml_children(job, "steps"))
            self.assertTrue(all("continue-on-error" not in step for step in steps))
        record_steps = _parse_yaml_mapping_sequence(_yaml_children(_yaml_children(jobs, "record"), "steps"))
        (upload,) = [step for step in record_steps if any(
            use.startswith("actions/upload-artifact@") for use in step.get("uses", [])
        )]
        self.assertEqual(upload["if"], ["${{ always() }}"])
        self.assertIn("name: merge-gate-record", [value for _, value in lines])
        self.assertNotIn("secrets.", text)
        self.assertNotIn("actions/cache", text)
