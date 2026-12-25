"""Run the plan step of ci.yml on a real git diff with the real selection scripts."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from tests.test_boundary import UBUNTU_PR_ALWAYS_ON_TARGETS


ROOT = Path(__file__).resolve().parents[1]
S1B_GO = "tests/test_s1b_go.py"
USES_CORE = "from workro import core\n"
# A change of core.py selects S1B_GO and test_unchanged.py, which import it.
BASE_FILES = {
    "src/workro/core.py": "VALUE = 1\n",
    "tests/helper.py": "VALUE = 1\n",
    S1B_GO: USES_CORE,
    "tests/test_unchanged.py": USES_CORE,
    "tests/test_uses_helper.py": "from tests import helper\n",
    "tests/test_touched.py": "VALUE = 1\n",
    "tests/test_old_name.py": "".join(f"LINE_{n} = {n}\n" for n in range(20)),
    "tests/test_removed.py": "REMOVED = True\n",
    "tests/test_vendor_legacy_smoke.py": "VALUE = 1\n",
    # Stand-in for the gate: keep the selection and the part count it was given.
    "scripts/ci/merge_gate.sh": (
        'if [[ "$WORKRO_GATE_MODE" == plan ]]; then\n'
        '  cp -- "$WORKRO_GATE_SELECTION" "$RUNNER_TEMP/seen-selection"\n'
        "fi\n"
    ),
}


class PullRequestPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.repo = self.base / "repo"
        tools = self.base / "bin"
        tools.mkdir()
        python = tools / "python"
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "$@"\n', encoding="utf-8")
        python.chmod(0o755)
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.base),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        for name, text in BASE_FILES.items():
            self.write(name, text)
        for name in ("select_pr_tests.py", "changed_paths.py"):
            shutil.copy(ROOT / "scripts/ci" / name, self.repo / "scripts/ci" / name)
        self.git("init", "-q")
        self.commit()
        self.base_sha = self.git("rev-parse", "HEAD").strip()

        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        _, found, step = workflow.partition("      - name: Plan Ubuntu test shares\n")
        self.assertTrue(found, "ci.yml has no plan step")
        self.step = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t", "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, env=self.env, check=True, capture_output=True, text=True,
        ).stdout

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "fixture")

    def run_plan(self, version):
        out = Path(tempfile.mkdtemp(dir=self.base))
        env = {
            **self.env,
            "RUNNER_TEMP": str(out),
            "GITHUB_OUTPUT": str(out / "output"),
            "GITHUB_EVENT_NAME": "pull_request",
            "DOCS_ONLY": "false",
            "PR_BASE_SHA": self.base_sha,
            "CI_PYTHON_VERSION": version,
            "WORKRO_GATE_MODE": "plan",
            "WORKRO_GATE_PLAN": str(out / "ci-plan/plan.json"),
        }
        done = subprocess.run(["bash", "-c", self.step], cwd=self.repo, env=env, capture_output=True, text=True)
        return done, out

    def plan(self, version):
        """Return the set of selected targets and the part count for one Python version."""
        done, out = self.run_plan(version)
        self.assertEqual(done.returncode, 0, done.stderr)
        targets = (out / "seen-selection").read_text(encoding="utf-8").split("\0")[:-1]
        return set(targets), (out / "output").read_text(encoding="utf-8")

    def test_312_adds_only_the_changed_tests_to_the_fixed_targets(self):
        self.write("src/workro/core.py", "VALUE = 2\n")
        self.write("tests/helper.py", "VALUE = 2\n")
        self.write("tests/test_touched.py", "VALUE = 2\n")
        self.write("tests/test_added.py", "VALUE = 2\n")
        self.write("tests/test_vendor_legacy_smoke.py", "VALUE = 2\n")
        self.git("mv", "tests/test_old_name.py", "tests/test_new_name.py")
        self.git("rm", "-q", "tests/test_removed.py")
        self.commit()
        # The changed module replaces the single case that the fixed targets name.
        expected = {t for t in UBUNTU_PR_ALWAYS_ON_TARGETS if "::" not in t} | {
            "tests/test_touched.py", "tests/test_added.py", "tests/test_new_name.py",
            "tests/test_vendor_legacy_smoke.py",
        }
        self.assertEqual(self.plan("3.12"), (expected, "part_count=1\n"))
        unchanged = {S1B_GO, "tests/test_unchanged.py", "tests/test_uses_helper.py"}
        self.assertEqual(self.plan("3.9"), (expected | unchanged, "part_count=8\n"))

    def test_312_keeps_the_fixed_targets_when_no_test_changed(self):
        self.write("src/workro/core.py", "VALUE = 2\n")
        self.commit()
        self.assertEqual(self.plan("3.12"), (set(UBUNTU_PR_ALWAYS_ON_TARGETS), "part_count=1\n"))

    def test_312_stops_before_the_gate_when_the_change_list_cannot_be_read(self):
        self.write("src/workro/core.py", "VALUE = 2\n")
        self.write("tests/test_touched.py", "VALUE = 2\n")
        # Pass the real diff through, but make reading the saved copy fail even as root.
        tee = self.base / "bin/tee"
        tee.write_text('#!/bin/sh\nmkdir "$1" && cat\n', encoding="utf-8")
        tee.chmod(0o755)
        for changed_s1b in (False, True):
            with self.subTest(changed_s1b=changed_s1b):
                if changed_s1b:
                    self.write(S1B_GO, USES_CORE + "VALUE = 2\n")
                self.commit()
                done, out = self.run_plan("3.12")
                self.assertNotEqual(done.returncode, 0, done.stderr)
                self.assertIn("pr-changes", done.stderr)
                self.assertFalse((out / "seen-selection").exists())
                self.assertFalse((out / "output").exists())

    def test_312_stops_before_the_gate_when_the_change_list_is_malformed(self):
        self.write("src/workro/core.py", "VALUE = 2\n")
        self.write("tests/test_touched.py", "VALUE = 2\n")
        self.commit()
        tee = self.base / "bin/tee"
        tee.write_text('#!/bin/sh\ncp -- "$BAD_CHANGES" "$1" && cat\n', encoding="utf-8")
        tee.chmod(0o755)
        bad_file = self.base / "bad-changes"
        for label, payload in (
            ("unterminated", b"M\0tests/test_touched.py"),
            ("truncated_rename", b"R100\0tests/test_old_name.py\0"),
            ("unknown_status", b"X\0tests/test_touched.py\0"),
            ("score_over_100", b"R101\0tests/test_old_name.py\0tests/test_new_name.py\0"),
        ):
            with self.subTest(case=label):
                bad_file.write_bytes(payload)
                self.env["BAD_CHANGES"] = str(bad_file)
                done, out = self.run_plan("3.12")
                self.assertNotEqual(done.returncode, 0, done.stderr)
                self.assertIn("pr-changes", done.stderr)
                self.assertFalse((out / "seen-selection").exists())
                self.assertFalse((out / "output").exists())

    def test_312_plans_like_39_when_s1b_go_itself_changed(self):
        self.write("src/workro/core.py", "VALUE = 2\n")
        self.write(S1B_GO, USES_CORE + "VALUE = 2\n")
        self.commit()
        expected = {*UBUNTU_PR_ALWAYS_ON_TARGETS, S1B_GO, "tests/test_unchanged.py"}
        for version in ("3.9", "3.12"):
            with self.subTest(version=version):
                self.assertEqual(self.plan(version), (expected, "part_count=8\n"))

    def test_selection_without_s1b_go_stays_whole_in_one_part(self):
        self.write("tests/helper.py", "VALUE = 2\n")
        self.commit()
        expected = {*UBUNTU_PR_ALWAYS_ON_TARGETS, "tests/test_uses_helper.py"}
        for version in ("3.9", "3.12"):
            with self.subTest(version=version):
                self.assertEqual(self.plan(version), (expected, "part_count=1\n"))


if __name__ == "__main__":
    unittest.main()
