"""Regression tests for Item 593 Wave 4 Card W4-5 (CI Hardening):
- Decoupled py3.12 and py3.9 summary jobs in .github/workflows/ci.yml preserving exact check names;
- Rerun --failed safety across ci.yml, merge-gate.yml, and scripts/ci/merge_gate.sh;
- Non-.py PR test selection guard coverage and bare-basename fanout capping;
- Inlined --docs-only scope check and retirement of vendor/legacy/scripts/ci/decide-scope.sh.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.ci import changed_paths, select_pr_tests
from tests.test_boundary import _prepare_yaml_lines, check_ci_workflow
from tests.test_merge_gate import (
    _HostedGateFixture,
    job_lines,
    yaml_children,
    yaml_mapping,
)


ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
MERGE_GATE_WORKFLOW = ROOT / ".github/workflows/merge-gate.yml"
ACTIVE_PY = f"{sys.version_info[0]}.{sys.version_info[1]}"


class CIHardeningWorkflowTests(unittest.TestCase):
    def test_ci_yml_decouples_py312_from_py39_and_preserves_required_check_names(self) -> None:
        self.assertEqual([], check_ci_workflow(ROOT))
        text = CI_WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        jobs = yaml_children(lines, "jobs")

        py39 = yaml_mapping(yaml_children(jobs, "test-py39"))
        py312 = yaml_mapping(yaml_children(jobs, "test-py312"))

        self.assertEqual(py39["name"], "test (ubuntu-latest, py3.9)")
        self.assertEqual(py312["name"], "test (ubuntu-latest, py3.12)")
        self.assertEqual(py39["needs"], "[plan, plan-py39, part-py39]")
        self.assertEqual(py312["needs"], "[plan, plan-py312, part-py312]")
        # py3.12 summary must NOT wait on py3.9 plan or shards (nor vice versa).
        self.assertNotIn("py39", py312["needs"])
        self.assertNotIn("py312", py39["needs"])

        # Both plan jobs emit plan_attempt and part/join jobs download from plan_attempt.
        for suffix in ("py39", "py312"):
            plan_outputs = yaml_mapping(yaml_children(yaml_children(jobs, f"plan-{suffix}"), "outputs"))
            self.assertEqual(plan_outputs.get("plan_attempt"), "${{ steps.started.outputs.plan_attempt }}")
            part_env = yaml_mapping(yaml_children(yaml_children(jobs, f"part-{suffix}"), "env"))
            self.assertEqual(part_env.get("CI_PLAN_ATTEMPT"), f"${{{{ needs.plan-{suffix}.outputs.plan_attempt }}}}")
            join_env = yaml_mapping(yaml_children(yaml_children(jobs, f"test-{suffix}"), "env"))
            self.assertEqual(join_env.get("CI_PLAN_ATTEMPT"), f"${{{{ needs.plan-{suffix}.outputs.plan_attempt }}}}")

        part_lines = job_lines(CI_WORKFLOW, "part-py39")
        self.assertIn("name: ci-plan-py${{ env.CI_PYTHON_VERSION }}-${{ env.CI_PLAN_ATTEMPT }}", part_lines)
        self.assertIn("WORKRO_GATE_PLAN_ATTEMPT: ${{ env.CI_PLAN_ATTEMPT }}", part_lines)
        self.assertIn("if-no-files-found: warn", part_lines)

        join_lines = job_lines(CI_WORKFLOW, "test-py39")
        self.assertIn("name: ci-plan-py${{ env.CI_PYTHON_VERSION }}-${{ env.CI_PLAN_ATTEMPT }}", join_lines)
        self.assertIn("pattern: ci-part-py${{ env.CI_PYTHON_VERSION }}-*", join_lines)
        self.assertNotIn("merge-multiple: true", join_lines)
        self.assertIn("WORKRO_GATE_PLAN_ATTEMPT: ${{ env.CI_PLAN_ATTEMPT }}", join_lines)

    def test_merge_gate_yml_is_rerun_safe_and_overwrites_merge_gate_record(self) -> None:
        text = MERGE_GATE_WORKFLOW.read_text(encoding="utf-8")
        lines = _prepare_yaml_lines(text)
        jobs = yaml_children(lines, "jobs")

        plan_outputs = yaml_mapping(yaml_children(yaml_children(jobs, "plan"), "outputs"))
        self.assertEqual(plan_outputs.get("plan_attempt"), "${{ steps.started.outputs.plan_attempt }}")

        part_lines = job_lines(MERGE_GATE_WORKFLOW, "part")
        self.assertIn("name: merge-gate-plan-${{ needs.plan.outputs.plan_attempt }}", part_lines)
        self.assertIn("WORKRO_GATE_PLAN_ATTEMPT: ${{ needs.plan.outputs.plan_attempt }}", part_lines)
        self.assertIn("if-no-files-found: warn", part_lines)

        join_lines = job_lines(MERGE_GATE_WORKFLOW, "join")
        self.assertIn("name: merge-gate-plan-${{ needs.plan.outputs.plan_attempt }}", join_lines)
        self.assertIn("pattern: merge-gate-part-*", join_lines)
        self.assertNotIn("merge-multiple: true", join_lines)
        self.assertIn("WORKRO_GATE_PLAN_ATTEMPT: ${{ needs.plan.outputs.plan_attempt }}", join_lines)
        self.assertIn("name: merge-gate-record", join_lines)
        self.assertIn("overwrite: true", join_lines)

    def test_decide_scope_script_is_retired_and_docs_only_logic_is_inlined_in_ci_yml(self) -> None:
        self.assertFalse((ROOT / "vendor/legacy/scripts/ci/decide-scope.sh").exists())
        self.assertFalse((ROOT / "vendor/legacy/manifest.d/scripts__ci__decide-scope.sh.md").exists())
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("decide-scope.sh", ci_text)
        self.assertIn(":(exclude,top,glob)docs/**", ci_text)
        self.assertIn(":(exclude,top,glob)*.md", ci_text)
        self.assertNotIn(":(exclude,top,glob)skills/**/*.md", ci_text)

    def test_skills_only_pr_merge_is_not_docs_only_in_ci_workflow_scope_snippet(self) -> None:
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        marker = "      - name: Check for documentation-only changes\n"
        self.assertIn(marker, ci_text)
        scope_script = textwrap.dedent(
            ci_text.split(marker, 1)[1].split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            repo = root / "repo"
            repo.mkdir()
            gh_output = root / "github-output"
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(root),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
                "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
                "EVENT": "pull_request",
                "GITHUB_OUTPUT": str(gh_output),
            }

            def run(*args: str) -> str:
                proc = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc.stdout.strip()

            def git(*args: str) -> str:
                return run("git", "-c", "user.name=fixture", "-c", "user.email=fixture.invalid", *args)

            def write(relpath: str, content: str) -> None:
                target = repo / relpath
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

            git("init", "-q")
            write("skills/workro-decompose/SKILL.md", "# base skill\n")
            write("README.md", "# base readme\n")
            git("add", "-A")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")

            for relpath, expected in (
                ("skills/workro-decompose/SKILL.md", "false"),
                ("skills/SKILL.md", "false"),
                ("docs/guide.md", "true"),
                ("README.md", "true"),
                ("CHANGELOG.md", "true"),
            ):
                with self.subTest(path=relpath):
                    git("reset", "--hard", "-q", base)
                    git("clean", "-fdq")
                    write(relpath, f"# changed {relpath}\n")
                    git("add", "-A")
                    git("commit", "-qm", f"touch {relpath}")
                    merge = git("commit-tree", "HEAD^{tree}", "-p", base, "-p", "HEAD", "-m", "PR merge")
                    git("reset", "--hard", "-q", merge)
                    gh_output.write_text("", encoding="utf-8")
                    run("bash", "-c", scope_script)
                    self.assertEqual(gh_output.read_text(encoding="utf-8"), f"docs_only={expected}\n")


class MergeGateRerunAttemptTests(_HostedGateFixture):
    def _ci_call(self, mode: str, *, part_count: str = "3", **extra_env: str) -> subprocess.CompletedProcess:
        env = {
            **self.env,
            "WORKRO_GATE_MODE": mode,
            "WORKRO_GATE_CHECKOUT": "1",
            "WORKRO_GATE_PART_COUNT": part_count,
            "WORKRO_GATE_PYTHON_VERSION": ACTIVE_PY,
            "WORKRO_GATE_PLAN": str(self.plan_path),
            "WORKRO_GATE_RUN_ID": "777",
            "WORKRO_GATE_RUN_ATTEMPT": "1",
            "WORKRO_GATE_STARTED_AT": str(self.started_at),
            "WORKRO_GATE_RESULTS": str(self.results),
        }
        if mode != "join":
            del env["WORKRO_GATE_RECORD"]
        env.update(extra_env)
        return subprocess.run(
            ["bash", str(ROOT / "scripts/ci/merge_gate.sh")],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_rerun_failed_shard_uses_plan_attempt_and_highest_valid_shard_attempt(self) -> None:
        self.suite("alpha", "beta", "gamma")
        res_plan = self._ci_call("plan", WORKRO_GATE_RUN_ATTEMPT="1")
        self.assertEqual(res_plan.returncode, 0, res_plan.stderr)

        # Simulate actions/download-artifact@v4 directory layout across attempt 1 and attempt 2:
        # Attempt 1: shards 0 & 1 pass; shard 2 fails.
        for idx in range(3):
            out_dir = self.results / f"ci-part-py{ACTIVE_PY}-1-{idx}"
            extra = {"FAIL_PHASE": "suite"} if idx == 2 else {}
            r = self._ci_call(
                "part",
                WORKRO_GATE_RUN_ATTEMPT="1",
                WORKRO_GATE_PLAN_ATTEMPT="1",
                WORKRO_GATE_PART=str(idx),
                WORKRO_GATE_RESULTS=str(out_dir),
                **extra,
            )
            if idx == 2:
                self.assertNotEqual(r.returncode, 0)
            else:
                self.assertEqual(r.returncode, 0, r.stderr)

        # Join on attempt 1 must stay red because shard 2 failed.
        join1 = self._ci_call("join", WORKRO_GATE_RUN_ATTEMPT="1", WORKRO_GATE_PLAN_ATTEMPT="1")
        self.assertNotEqual(join1.returncode, 0)
        self.assertIn("part 2 did not pass", join1.stderr)

        # Attempt 2 (`gh run rerun --failed`): only shard 2 reruns using attempt-1 plan!
        out_dir_2 = self.results / f"ci-part-py{ACTIVE_PY}-2-2"
        r2 = self._ci_call(
            "part",
            WORKRO_GATE_RUN_ATTEMPT="2",
            WORKRO_GATE_PLAN_ATTEMPT="1",
            WORKRO_GATE_PART="2",
            WORKRO_GATE_RESULTS=str(out_dir_2),
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Join on attempt 2 accepts attempt-1 passing shards 0,1 + attempt-2 passing shard 2.
        join2 = self._ci_call("join", WORKRO_GATE_RUN_ATTEMPT="2", WORKRO_GATE_PLAN_ATTEMPT="1")
        self.assertEqual(join2.returncode, 0, join2.stderr)

        # Fail-closed: if attempt 3 reruns shard 0 and FAILS, join on attempt 3 MUST stay red
        # (never fall back to attempt 1's passing result!).
        out_dir_3 = self.results / f"ci-part-py{ACTIVE_PY}-3-0"
        r3 = self._ci_call(
            "part",
            WORKRO_GATE_RUN_ATTEMPT="3",
            WORKRO_GATE_PLAN_ATTEMPT="1",
            WORKRO_GATE_PART="0",
            WORKRO_GATE_RESULTS=str(out_dir_3),
            FAIL_PHASE="serial",
        )
        self.assertNotEqual(r3.returncode, 0)
        join3 = self._ci_call("join", WORKRO_GATE_RUN_ATTEMPT="3", WORKRO_GATE_PLAN_ATTEMPT="1")
        self.assertNotEqual(join3.returncode, 0)
        self.assertIn("part 0 did not pass", join3.stderr)

        # Fail-closed: if a shard is missing on all valid attempts (e.g., removed), join stays red.
        shutil.rmtree(self.results / f"ci-part-py{ACTIVE_PY}-1-1")
        join_missing = self._ci_call("join", WORKRO_GATE_RUN_ATTEMPT="2", WORKRO_GATE_PLAN_ATTEMPT="1")
        self.assertNotEqual(join_missing.returncode, 0)
        self.assertIn("missing part result", join_missing.stderr)

    def test_merge_gate_plan_attempt_refuses_stale_attempts_and_invalid_bounds(self) -> None:
        head = self.suite("alpha")
        # Plan created on attempt 2.
        self.plan(head, WORKRO_GATE_RUN_ATTEMPT="2")
        # Stale attempt-1 artifact directory is ignored when plan_attempt == 2 -> missing parts -> red!
        stale_dir = self.results / "merge-gate-part-1-0"
        stale_dir.mkdir(parents=True)
        (stale_dir / "0.json").write_text("{}\n", encoding="utf-8")
        res = self.hosted("join", head, WORKRO_GATE_RUN_ATTEMPT="2", WORKRO_GATE_PLAN_ATTEMPT="2")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("missing part result", res.stderr)

        # WORKRO_GATE_PLAN_ATTEMPT > WORKRO_GATE_RUN_ATTEMPT is refused with exit 2.
        bad = self.hosted("join", head, WORKRO_GATE_RUN_ATTEMPT="1", WORKRO_GATE_PLAN_ATTEMPT="2")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("exceeds WORKRO_GATE_RUN_ATTEMPT", bad.stderr)


class NonPyPRSelectionTests(unittest.TestCase):
    def _select_both(self, paths: list[str]) -> tuple[set[str], set[str]]:
        orig = os.getcwd()
        os.chdir(ROOT)
        try:
            via_select = select_pr_tests.select_tests(paths)
            via_changed = set(changed_paths.select_tests_for_paths(paths, ROOT))
        finally:
            os.chdir(orig)
        return via_select, via_changed

    def test_config_json_changes_always_select_test_config_boundary(self) -> None:
        for cfg in ("config/lanes.json", "config/limits.json", "config/routing.json", "config/repo-policy.json"):
            with self.subTest(config=cfg):
                sel, chg = self._select_both([cfg])
                self.assertIn("tests/test_config_boundary.py", sel)
                self.assertIn("tests/test_config_boundary.py", chg)

    def test_pyproject_toml_change_selects_packaging_and_boundary_tests(self) -> None:
        sel, chg = self._select_both(["pyproject.toml"])
        expected = {"tests/test_i593_w3_cli_packaging.py", "tests/test_boundary.py"}
        self.assertTrue(expected <= sel, f"missing in select_pr_tests: {expected - sel}")
        self.assertTrue(expected <= chg, f"missing in changed_paths: {expected - chg}")

    def test_workflows_catalog_leakscan_and_skills_select_respective_guard_tests(self) -> None:
        cases = (
            (".github/workflows/ci.yml", {"tests/test_merge_gate.py", "tests/test_ci_pr_plan.py"}),
            (".github/workflows/merge-gate.yml", {"tests/test_merge_gate.py", "tests/test_ci_pr_plan.py"}),
            ("catalog/model-info.json", {"tests/test_model_lineage.py"}),
            (".leakscan-allow", {"tests/test_leak_scan.py"}),
            ("skills/workro-decompose/SKILL.md", {"tests/test_s9_intake_split.py"}),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                sel, chg = self._select_both([path])
                self.assertTrue(expected <= sel, f"{path}: missing in select_pr_tests: {expected - sel}")
                self.assertTrue(expected <= chg, f"{path}: missing in changed_paths: {expected - chg}")

    def test_bare_basename_cap_prevents_generic_name_fanout(self) -> None:
        sel_workro, chg_workro = self._select_both(["bin/workro"])
        self.assertIn("tests/test_cli.py", sel_workro)
        self.assertIn("tests/test_aro_cli_alias.py", sel_workro)
        self.assertLess(len(sel_workro), 50, f"bin/workro selected too many tests: {len(sel_workro)}")
        self.assertLess(len(chg_workro), 60, f"bin/workro changed_paths selected too many tests: {len(chg_workro)}")

        sel_readme, chg_readme = self._select_both(["README.md"])
        self.assertEqual(sel_readme, set())
        self.assertEqual(chg_readme, set())

        # Synthetic fanout test: a bare basename matching > BARE_BASENAME_MAX_TESTS tests is capped,
        # while exact full-path matches still survive.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            (root / "scripts").mkdir(parents=True)
            (root / "scripts/common-tool.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            (root / "tests").mkdir(parents=True)
            (root / "tests/test_exact.py").write_text('CMD = "scripts/common-tool.sh"\n', encoding="utf-8")
            for idx in range(select_pr_tests.BARE_BASENAME_MAX_TESTS + 5):
                (root / f"tests/test_noise_{idx:03d}.py").write_text('NAME = "common-tool.sh"\n', encoding="utf-8")
            orig = os.getcwd()
            os.chdir(root)
            try:
                sel = select_pr_tests.select_tests(["scripts/common-tool.sh"])
                chg = set(changed_paths.select_tests_for_paths(["scripts/common-tool.sh"], root))
            finally:
                os.chdir(orig)
            self.assertEqual(sel, {"tests/test_exact.py"})
            self.assertEqual(chg, {"tests/test_exact.py"})


if __name__ == "__main__":
    unittest.main()
