"""Tests for reworking a remote writer when local accept verification fails."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from tests.test_workro_run import (
    FAKE_AGY_DISPATCH,
    REPO_KEY,
    TIP_SHA,
    _WorkroRunDriverBase,
    _WorkroRunRealEndToEndBase,
    _write_exec,
    git_identity_env,
)
from workro import accept, dispatch, ledger


CHECK_NOTE_SCRIPT = """import os, pathlib, signal, sys, time
mode = sys.argv[1]
if mode == "sleep":
    time.sleep(float(sys.argv[2]))
    sys.exit(0)
if mode == "signal":
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "noise":
    print(("y" * 99 + "\\n") * 2700, end="")
    sys.exit(0)
if mode == "subtests":
    import unittest
    class NoteCase(unittest.TestCase):
        def test_first(self):
            self.fail()
        def test_parameters(self):
            for i in range(18):
                with self.subTest(value="x" * 80, i=i):
                    self.fail()
    unittest.main(argv=sys.argv[:1])
if mode in ("red-once", "red-if"):
    marker = pathlib.Path(os.path.realpath(os.environ["TMPDIR"])) / sys.argv[2]
    red = marker.exists() == (mode == "red-if")
    marker.touch()
    if red:
        print("FAIL: test_marker (tests.test_note.NoteCase)")
    sys.exit(1 if red else 0)
expected, test_name, code = sys.argv[2], sys.argv[3], int(sys.argv[4])
tail = sys.argv[5] if len(sys.argv) > 5 else "AssertionError: note mismatch"
text = pathlib.Path("note.txt").read_text(encoding="utf-8")
if expected in text:
    print("ok")
    sys.exit(0)
print(f"FAIL: {test_name} (tests.test_note.NoteCase)")
print("FAILED (failures=1)")
print(tail)
sys.exit(code)
"""


def _verify_note_cmd(expected_token: str, fail_test: str, *, exit_code: int = 1, extra_tail: str = "note_tail_marker") -> str:
    return f"python3 -I -B check_note.py check {expected_token} {fail_test} {exit_code} {extra_tail}"


class RedVerifyReworkUnitTests(unittest.TestCase):
    def test_feedback_bounded_to_4kb_names_command_tests_and_output_end(self) -> None:
        decision = {
            "accepted": False,
            "reason": "verify_failed",
            "tip_sha": "a" * 40,
            "verify_commands_run": 2,
            "verify_exit_code": 1,
            "verify_failure_summary": {
                "command_index": 2,
                "lines": [f"FAIL: test_case_{i:02d} (tests.test_mod.Case) " + ("x" * 240) for i in range(1, 18)],
            },
            "verify_output_tail": ("noise line\n" * 600) + "final_diagnostic_marker_end\n",
        }
        verify_cmds = ["python3 -I -B -c 'print(1)'", "python3 -I -B -m unittest tests.test_mod"]
        feedback, lines = accept.format_verify_failure_feedback(decision, verify_commands=verify_cmds)
        self.assertLessEqual(len(feedback.encode("utf-8")), 4096)
        self.assertIn("python3 -I -B -m unittest tests.test_mod", feedback)
        self.assertIn("test_case_17", feedback)
        self.assertIn("final_diagnostic_marker_end", feedback)
        self.assertGreater(len(lines), 0)
        for forbidden in ("Review findings:", "NO-GO", "reviewer"):
            self.assertNotIn(forbidden, feedback)

        prefix = "PYTHONPATH=" + "组件/" * 900 + " "
        feedback, _ = accept.format_verify_failure_feedback(decision, verify_commands=[prefix + cmd for cmd in verify_cmds])
        self.assertLessEqual(len(feedback.encode("utf-8")), 4096)
        self.assertIn("verify command #2", feedback)
        self.assertIn(verify_cmds[1], feedback)
        self.assertIn("test_case_01", feedback)
        self.assertIn("test_case_17", feedback)
        self.assertTrue(feedback.endswith("final_diagnostic_marker_end"))

    def test_feedback_keeps_the_test_name_before_a_long_subtest_parameter(self) -> None:
        name = "FAIL: test_order (tests.Case)"
        decision = {
            "verify_exit_code": 1,
            "verify_failure_summary": {"command_index": 1, "lines": [f"{name} (value='{'v' * 2300}')", "FAILED (failures=1)"]},
            "verify_output_tail": f"{name} (value='{'v' * 2300}')\n" + "trace line\n" * 650 + "FAILED (failures=1)\nfinal_diagnostic\n",
        }
        feedback, lines = accept.format_verify_failure_feedback(decision, verify_commands=["python3 verify.py"])
        self.assertLessEqual(len(feedback.encode("utf-8")), 4096)
        for part in ("python3 verify.py", name, "FAILED (failures=1)", "final_diagnostic"):
            self.assertIn(part, feedback)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(name))

    def test_feedback_names_tests_from_the_output_tail_when_the_summary_is_empty(self) -> None:
        many = [f"ERROR: test_{i:03d} (tests.Case)" for i in range(300)]
        decision = {
            "verify_exit_code": 1, "verify_failure_summary": {"command_index": 2, "lines": []},
            "verify_output_tail": "\n".join([*many, "FAILED (errors=300)", "end_marker"]),
        }
        feedback, lines = accept.format_verify_failure_feedback(decision, verify_commands=["true", "python3 verify.py"])
        self.assertLessEqual(len(feedback.encode("utf-8")), 4096)
        self.assertEqual(lines, many)
        failed_tests = feedback.split("Failed tests:\n")[1].split("\nOutput tail:")[0]
        self.assertIn(many[-1], failed_tests)
        self.assertIn(" more)", failed_tests)
        self.assertTrue(feedback.endswith("end_marker"))

    def test_read_verify_guard_decision_accepts_only_exit_1_to_125_and_matching_tip(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sd = Path(os.path.realpath(tmp.name))
        guard = sd / "runs" / "r1" / "r1-impl-accept-guard.json"
        guard.parent.mkdir(parents=True)
        tip = "b" * 40
        base_doc = {
            "accepted": False,
            "reason": "verify_failed",
            "tip_sha": tip,
            "verify_commands_run": 1,
            "verify_exit_code": 1,
            "verify_failure_summary": {"command_index": 1, "lines": ["FAIL: test_one"]},
            "verify_output_tail": "traceback end\n",
        }
        for ok_code in (1, 2, 125):
            guard.write_text(json.dumps({**base_doc, "verify_exit_code": ok_code}), encoding="utf-8")
            self.assertIsNotNone(accept.read_verify_guard_decision(str(sd), guard, tip))
        for bad_patch in (
            {"verify_exit_code": 0},
            {"verify_exit_code": -9},
            {"verify_exit_code": 126},
            {"verify_exit_code": 127},
            {"verify_exit_code": 137},
            {"verify_exit_code": None},
            {"verify_exit_code": True},
            {"reason": "verify_timeout"},
            {"accepted": True},
            {"tip_sha": "c" * 40},
        ):
            guard.write_text(json.dumps({**base_doc, **bad_patch}), encoding="utf-8")
            self.assertIsNone(accept.read_verify_guard_decision(str(sd), guard, tip), bad_patch)


class RedVerifyReworkEndToEndTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        env = git_identity_env(self.home_dir)
        (self.repo_dir / "check_note.py").write_text(CHECK_NOTE_SCRIPT, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "check_note.py"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", "add check_note"], env=env, check=True)
        self.base_sha = subprocess.check_output(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], env=env, text=True).strip()

    def _push_note_commit(self, parent: str, branch: str, content: str, message: str = "update") -> str:
        work = self.tmp / f"commit-{branch.replace('/', '_')}"
        bare = self.tmp / "remote.git"
        env = git_identity_env(self.home_dir)
        subprocess.run(["git", "clone", "-q", bare.as_uri(), str(work)], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch, parent], env=env, check=True)
        (work / "note.txt").write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "note.txt"], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", message], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "push", "-q", "-f", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()

    def _write_dispatch_wrapper(self, run_id: str, tips: dict[int, str]) -> None:
        cases = "".join(
            f"*attempt-{idx}*) export FAKE_WAIT_COMMIT={sha} FAKE_BRANCH=workro/{run_id}-impl-attempt-{idx} ;;\n"
            for idx, sha in tips.items() if idx >= 2
        )
        _write_exec(
            self.tmp / f"dispatch-{run_id}.sh",
            "#!/bin/sh\n"
            'case "$*" in\n'
            + cases
            + f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n",
        )

    def _stop_dispatch_of_attempt_2(self, patch: str) -> Path:
        """Replace bin/workro with one that ends its process once, at the point that patch installs."""
        flag = self.tmp / "stop-once.flag"
        _write_exec(self.stub_bin / "workro", (
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "from workro import cli, exec_local, ledger\n"
            f"flag = Path({str(flag)!r})\n"
            "args = sys.argv[1:]\n"
            "def stop():\n"
            "    flag.touch()\n"
            "    os._exit(99)\n"
            "if args[2:4] == ['dispatch', 'r-impl'] and '--branch' in args and not flag.exists():\n"
            + "".join(f"    {line}\n" for line in patch.splitlines())
            + "raise SystemExit(cli.main(args))\n"
        ))
        return flag

    def _pr_creates(self) -> list[dict]:
        calls = [json.loads(line) for line in self.gh_log.read_text(encoding="utf-8").splitlines()] if self.gh_log.exists() else []
        return [call for call in calls if call["argv"][:2] == ["pr", "create"]]

    def _advance_checkout(self) -> None:
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "--allow-empty", "-qm", "advance checkout"],
                       env=git_identity_env(self.home_dir), check=True)

    def _rework_rows(self) -> list[dict]:
        return [ev for ev in ledger.Ledger(str(self.state_dir)).read_events() if ev.get("reason") == "review_rework"]

    def _setup_attempts(self, notes: list[str], decisions: list[str], *, run_id: str = "r", high_risk: bool = False) -> dict[int, str]:
        wrapper = self.tmp / f"dispatch-{run_id}.sh"
        branch1 = f"workro/{run_id}-impl"
        if high_risk:
            self._setup_high_risk_stack(branch1, dispatch_script=wrapper)
        else:
            self._setup_real_stack(branch=branch1, dispatch_script=wrapper)
        tips: dict[int, str] = {}
        parent = self.base_sha
        for idx, text in enumerate(notes, 1):
            branch = branch1 if idx == 1 else f"workro/{run_id}-impl-attempt-{idx}"
            parent = self._push_note_commit(parent, branch, text)
            tips[idx] = parent
        self._write_dispatch_wrapper(run_id, tips)
        orca_cfg = json.loads(self.orca_state.read_text(encoding="utf-8"))
        orca_cfg["decisions"] = decisions
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")
        return tips

    def _run_with_verify(self, run_id: str, tip1: str, verify_cmd: str | list[str], extra_args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            *(arg for one in ([verify_cmd] if isinstance(verify_cmd, str) else verify_cmd) for arg in ("--verify", one)),
            "--data-level", "normal",
            "--title", f"feat: verify rework {run_id}",
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--poll-interval", "0.01",
            "--timeout", "60",
            *extra_args,
        ]
        return subprocess.run(
            cmd,
            env=self._e2e_env({"FAKE_WAIT_COMMIT": tip1, "FAKE_BRANCH": f"workro/{run_id}-impl"}),
            text=True, capture_output=True, check=False, timeout=180,
        )

    def _writer_dispatches(self) -> list[list[str]]:
        return [args for args in self._parse_dispatch_calls() if args[0] != "wait"]

    def test_red_then_green_opens_one_pr_of_second_commit_after_two_reviews(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"])
        prefix = "PYTHONPATH=" + os.pathsep.join(f"components/module_{i:02d}/src" for i in range(21)) + " "
        verify_cmd = prefix + _verify_note_cmd("green-2", "test_note_green", extra_tail="expected_green2_tail")
        proc = self._run_with_verify("r", tips[1], [prefix + _verify_note_cmd("-", "test_note_green"), verify_cmd])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("--base") + 1], tips[1])
        rework_prompt = Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertIn(f"Base: {tips[1]}", rework_prompt)
        self.assertIn(f"{accept.RED_WITHOUT_CHANGE_RULE}\n", rework_prompt)
        self.assertIn("test_note_green", rework_prompt)
        self.assertIn("expected_green2_tail", rework_prompt)
        feedback = rework_prompt.split("Local accept verification failed", 1)[1]
        self.assertIn(verify_cmd, feedback)
        self.assertNotIn("Review findings:", rework_prompt)
        self.assertNotIn("NO-GO", rework_prompt)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_nodes = [ev["node"] for ev in events if ev.get("type") == "submit" and ev.get("node_type") == "review"]
        self.assertEqual(rev_nodes, ["r-rev", "r-rev-attempt-2"])
        self.assertEqual(sum(ev.get("type") == "reject" and ev.get("reason") == "review_rework" for ev in events), 1)
        accepted = [ev for ev in events if ev.get("type") == "accept" and ev.get("node") == "r-impl"]
        self.assertEqual([ev["sha"] for ev in accepted], [tips[2]])

        gh_creates = [
            json.loads(line) for line in self.gh_log.read_text(encoding="utf-8").splitlines()
            if json.loads(line)["argv"][:2] == ["pr", "create"]
        ]
        self.assertEqual(len(gh_creates), 1)
        self.assertEqual(gh_creates[0]["argv"][gh_creates[0]["argv"].index("--head") + 1], "workro/r-impl-attempt-2")
        self.assertIn(tips[2], gh_creates[0]["body"])
        self.assertNotIn(tips[1], gh_creates[0]["body"])

    def test_red_without_this_change_ends_after_one_writer_and_stays_ended(self) -> None:
        self._setup_attempts([], ["approve"])
        verify_cmd = _verify_note_cmd("never-present", "test_old_red", extra_tail="check_note.py")
        tip = self._push_note_commit(self.base_sha, "workro/r-impl", "good\n", f"a\n\nRed without this change: check_note.py:\n`{verify_cmd}`\n\nA: x")
        for _ in range(2):
            proc = self._run_with_verify("r", tip, verify_cmd)
            self.assertEqual((proc.returncode, f"needs_human: main is red without this change: {verify_cmd}; repair main" in proc.stderr), (20, True), proc.stderr)
        self.assertEqual(["Red without this change: <path of that file>: <the whole command>. Never write it" in Path(c[c.index("--prompt-file") + 1]).read_text() for c in self._writer_dispatches()], [True])

    def test_high_risk_red_then_green_requires_all_three_seats_on_new_commit(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve"] * 6, run_id="hr", high_risk=True)
        verify_cmd = _verify_note_cmd("green-2", "test_high_risk_red")
        proc = self._run_with_verify("hr", tips[1], verify_cmd, extra_args=("--risk", "high"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        accepted = next(ev for ev in events if ev.get("reason") == "remote_accept_ok")
        self.assertEqual(accepted["sha"], tips[2])
        self.assertEqual(
            sorted(accepted["review_nodes"]),
            ["hr-rev-attempt-2-blind_primary", "hr-rev-attempt-2-blind_secondary", "hr-rev-attempt-2-security"],
        )

    def test_red_three_times_stops_like_three_refused_reviews_naming_failed_tests(self) -> None:
        tips = self._setup_attempts(["red-1\n", "red-2\n", "red-3\n"], ["approve", "approve", "approve"])
        # The first command fills the output buffer, so only the output tail names the failed test.
        verify_cmd = ["python3 -I -B check_note.py noise", _verify_note_cmd("never-present", "test_always_red")]
        proc = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human:", proc.stderr)
        self.assertIn("test_always_red", proc.stderr)
        self.assertNotIn("NO-GO", proc.stderr)
        self.assertFalse(self.gh_log.exists())
        self.assertEqual(len(self._writer_dispatches()), 3)
        state = json.loads((self.state_dir / "runs" / "r" / "review-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "needs_human")
        self.assertIn("test_always_red", state["reason"])

    def test_one_refused_review_and_two_red_tests_exhaust_shared_limit_of_three(self) -> None:
        tips = self._setup_attempts(
            ["rev-bad-1\n", "red-2\n", "red-3\n"],
            ["reject:", "approve", "approve"],
        )
        verify_cmd = _verify_note_cmd("never-present", "test_mixed_red")
        proc = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human:", proc.stderr)
        self.assertIn("test_mixed_red", proc.stderr)
        self.assertFalse(self.gh_log.exists())
        self.assertEqual(len(self._writer_dispatches()), 3)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        reworks = [ev for ev in events if ev.get("type") == "reject" and ev.get("reason") == "review_rework"]
        self.assertEqual(len(reworks), 2)

    def test_many_subtests_keep_both_method_names_in_each_round(self) -> None:
        tips = self._setup_attempts(["red-1\n", "red-2\n", "red-3\n"], ["approve"] * 3)
        proc = self._run_with_verify("r", tips[1], "python3 -I -B check_note.py subtests")
        self.assertEqual(proc.returncode, 20, proc.stderr)
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 3)
        for call in calls[1:]:
            prompt = Path(call[call.index("--prompt-file") + 1]).read_text(encoding="utf-8")
            tests = prompt.split("Failed tests:\n")[1].split("\nOutput tail:")[0]
            self.assertIn("test_first", tests)
            self.assertIn("test_parameters", tests)
        self.assertIn("test_first", proc.stderr)
        self.assertIn("test_parameters", proc.stderr)

    def test_timeout_non_1_to_125_exit_and_no_rework_end_as_today(self) -> None:
        # 1. Timeout ends immediately without rework.
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"], run_id="to")
        sleep_cmd = "python3 -I -B check_note.py sleep 5"
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"verify_commands": [sleep_cmd], "verify_timeout_s": 0.4}}}),
            encoding="utf-8",
        )
        proc_to = self._run_with_verify("to", tips[1], sleep_cmd)
        self.assertEqual(proc_to.returncode, 1, proc_to.stderr)
        self.assertIn("remote accept guard refused to-impl: verify_timeout", proc_to.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertFalse(self.gh_log.exists())

        # 2. Exit code 127 ends immediately without rework.
        self.tearDown()
        self.setUp()
        tips_127 = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"], run_id="e127")
        proc_127 = self._run_with_verify("e127", tips_127[1], _verify_note_cmd("green-2", "test_127", exit_code=127))
        self.assertEqual(proc_127.returncode, 1, proc_127.stderr)
        self.assertIn("remote accept guard refused e127-impl: verify_failed", proc_127.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)

        # 3. Signal kill (negative exit code) ends immediately without rework.
        self.tearDown()
        self.setUp()
        tips_sig = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"], run_id="sig")
        proc_sig = self._run_with_verify("sig", tips_sig[1], "python3 -I -B check_note.py signal")
        self.assertEqual(proc_sig.returncode, 1, proc_sig.stderr)
        self.assertIn("remote accept guard refused sig-impl: verify_failed", proc_sig.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)

    def test_resume_after_stop_between_guard_and_next_submit_keeps_findings_and_single_count(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"])
        verify_cmd = _verify_note_cmd("green-2", "test_resume_stop", extra_tail="unique_resume_tail_line")

        # Inject a stop right before `dispatch` for attempt 2 (after review_rework, next, and route).
        stop_flag = self.tmp / "stop-once.flag"
        real_workro = self.stub_bin / "workro"
        saved_workro = self.tmp / "real-workro"
        real_workro.rename(saved_workro)
        _write_exec(
            real_workro,
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            f"flag = Path({str(stop_flag)!r})\n"
            "args = sys.argv[1:]\n"
            "if 'dispatch' in args and 'r-impl' in args and not flag.exists():\n"
            "    ledger_path = Path(args[args.index('--state-dir') + 1]) / 'ledger.jsonl'\n"
            "    if ledger_path.exists() and 'review_rework' in ledger_path.read_text(encoding='utf-8'):\n"
            "        flag.write_text('stopped', encoding='utf-8')\n"
            "        raise SystemExit(99)\n"
            f"raise SystemExit(subprocess.call([{str(saved_workro)!r}, *args]))\n",
        )

        args = ("--risk", "normal")
        stopped = self._run_with_verify("r", tips[1], verify_cmd, args)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertTrue(stop_flag.exists())
        self.assertEqual(len(self._writer_dispatches()), 1)
        events_mid = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(sum(ev.get("type") == "reject" and ev.get("reason") == "review_rework" for ev in events_mid), 1)

        # Plain resume finishes attempt 2 with the same findings, no second round count, no second writer.
        self._advance_checkout()
        resumed = self._run_with_verify("r", tips[1], verify_cmd, args)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("--base") + 1], tips[1])
        rework_prompt = Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("test_resume_stop", rework_prompt)
        self.assertIn("unique_resume_tail_line", rework_prompt)
        events_end = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(sum(ev.get("type") == "reject" and ev.get("reason") == "review_rework" for ev in events_end), 1)
        self.assertEqual(sum(ev.get("type") == "submit" and ev.get("node") == "r-impl" for ev in events_end), 2)
        self.assertEqual(len([ln for ln in self.gh_log.read_text(encoding="utf-8").splitlines() if '"create"' in ln]), 1)

    def test_stop_after_the_prompt_file_and_before_the_launch_resumes_with_one_writer(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"])
        verify_cmd = _verify_note_cmd("green-2", "test_stop_spec", extra_tail="stop_spec_tail")
        flag = self._stop_dispatch_of_attempt_2(
            "write = exec_local._write_spec_file\n"
            "exec_local._write_spec_file = lambda *a, **k: (write(*a, **k), stop())"
        )
        stopped = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertTrue(flag.exists())
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertEqual(len(list((self.state_dir / "specs").rglob("attempt-2-*.spec.txt"))), 1)

        resumed = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        prompt = Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("test_stop_spec", prompt)
        self.assertIn("stop_spec_tail", prompt)
        self.assertEqual(len(self._rework_rows()), 1)
        self.assertEqual(len(self._pr_creates()), 1)

    def test_stop_after_the_launch_record_never_starts_a_second_writer(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"])
        verify_cmd = _verify_note_cmd("green-2", "test_stop_claim")
        flag = self._stop_dispatch_of_attempt_2(
            "append = ledger.Ledger.append\n"
            "def record(self, event):\n"
            "    append(self, event)\n"
            "    if event.get('status') == 'write_ahead': stop()\n"
            "ledger.Ledger.append = record"
        )
        self.assertNotEqual(self._run_with_verify("r", tips[1], verify_cmd).returncode, 0)
        self.assertTrue(flag.exists())
        self.assertEqual(len(self._writer_dispatches()), 1)
        resumed = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertNotEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("prior_attempt_pending_claim", resumed.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertEqual(len(self._rework_rows()), 1)
        self.assertEqual(self._pr_creates(), [])
        prompts = list((self.state_dir / "specs").rglob("attempt-2-*.spec.txt"))
        self.assertEqual(len(prompts), 1)
        prompt = prompts[0].read_text(encoding="utf-8")
        self.assertIn(f"Base: {tips[1]}", prompt)
        self.assertIn("test_stop_claim", prompt)

    def test_red_commit_delivered_again_is_never_opened_even_when_the_check_turns_green(self) -> None:
        tips = self._setup_attempts(["red-1\n"], ["approve", "approve"])
        bare = self.tmp / "remote.git"
        subprocess.run(["git", "-C", str(bare), "update-ref", "refs/heads/workro/r-impl-attempt-2", tips[1]],
                       env=git_identity_env(self.home_dir), check=True)
        self._write_dispatch_wrapper("r", {1: tips[1], 2: tips[1]})
        verify_cmd = "python3 -I -B check_note.py red-once checked.marker"
        for _ in range(2):  # A resume keeps the stop.
            proc = self._run_with_verify("r", tips[1], verify_cmd)
            self.assertEqual(proc.returncode, 20, proc.stderr)
            self.assertIn("already failed local accept verification", proc.stderr)
        self.assertEqual(len(self._writer_dispatches()), 2)
        self.assertEqual(self._pr_creates(), [])
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("type") in ("accept", "pr_opened") for ev in events))

    def test_red_check_after_the_pull_request_starts_no_new_round(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["approve", "approve"])
        # Green while the marker is absent, red on every later run.
        verify_cmd = "python3 -I -B check_note.py red-if delivered.marker"
        first = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(first.returncode, 0, first.stderr)
        for _ in range(2):
            resumed = self._run_with_verify("r", tips[1], verify_cmd)
            self.assertEqual(resumed.returncode, 1, resumed.stderr)
            self.assertIn("remote accept guard refused r-impl: verify_failed", resumed.stderr)
        self.assertEqual(self._rework_rows(), [])
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertEqual(len(self._pr_creates()), 1)

    def test_resume_old_ledger_row_with_and_without_usable_decision_file(self) -> None:
        # Produce an old-version ending: run round 1 with --no-rework so ledger ends with
        # remote_accept_verify_failed and no review_rework row, plus accept-guard.json on disk.
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve", "approve"])
        verify_cmd = _verify_note_cmd("green-2", "test_old_row", extra_tail="old_row_output_tail")
        old_end = self._run_with_verify("r", tips[1], verify_cmd, extra_args=("--no-rework",))
        self.assertEqual(old_end.returncode, 1, old_end.stderr)
        self.assertIn("remote accept guard refused r-impl: verify_failed", old_end.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertFalse(self.gh_log.exists())
        events_old = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertTrue(any(ev.get("reason") == "remote_accept_verify_failed" for ev in events_old))
        self.assertFalse(any(ev.get("reason") == "review_rework" for ev in events_old))
        guard_path = self.state_dir / "runs" / "r" / "r-impl-accept-guard.json"
        saved_guard = guard_path.read_bytes()

        # 1. Without a usable decision file (missing or wrong commit), plain resume ends as today with no 2nd writer.
        guard_path.unlink()
        no_file = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(no_file.returncode, 1, no_file.stderr)
        self.assertIn("remote accept guard refused r-impl: verify_failed", no_file.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)

        wrong_tip = json.loads(saved_guard.decode("utf-8"))
        wrong_tip["tip_sha"] = "d" * 40
        guard_path.write_text(json.dumps(wrong_tip), encoding="utf-8")
        bad_tip = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(bad_tip.returncode, 1, bad_tip.stderr)
        self.assertIn("remote accept guard refused r-impl: verify_failed", bad_tip.stderr)
        self.assertEqual(len(self._writer_dispatches()), 1)

        # 2. Restore the matching decision file: plain resume continues into attempt 2 and opens 1 PR.
        guard_path.write_bytes(saved_guard)
        self._advance_checkout()
        resumed = self._run_with_verify("r", tips[1], verify_cmd)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        rework_prompt = Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("test_old_row", rework_prompt)
        self.assertIn("old_row_output_tail", rework_prompt)
        events_end = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(sum(ev.get("type") == "reject" and ev.get("reason") == "review_rework" for ev in events_end), 1)
        self.assertEqual(sum(ev.get("type") == "submit" and ev.get("node") == "r-impl" for ev in events_end), 2)


class LocalRedVerifyReworkTests(_WorkroRunDriverBase, unittest.TestCase):
    COMMAND = "python3 -m unittest tests.test_note"

    def _round(self, attempt: int, tip: str) -> list[dict]:
        ids = {"node": "t1-impl", "attempt": attempt, "fence": attempt, "sample_ref": f"ctx_{attempt}"}
        return [{"type": "claim", **ids, "status": "claimed"},
                {"type": "submit", **ids, "status": "submitted", "placement": "local", "family": "openai", "sha": self.base_sha},
                {"type": "receipt", **ids, "status": "completed", "exit_code": 0, "commit": tip, "family": "openai"}]

    def _red(self, attempt: int, tip: str, code: int = 1, **changes) -> dict:
        return {"type": "reject", "node": "t1-impl", "attempt": attempt, "fence": attempt, "reason": "test_red", "status": "rework",
                "exit_code": code, "command": self.COMMAND, "commit": self.base_sha, "sha": tip, **changes}

    def test_resume_gives_a_local_red_to_the_writer_and_reviews_the_new_commit(self) -> None:
        stubs = {"track_attempts": True, "impl_family": "openai", "review_family": "anthropic",
                 "fail_at": {"cmd": "accept", "node": "t1-impl", "fail_times": 1, "body": {"accepted": False, "reason": "test_red"}}}
        self._write_stubs(workro_overrides=stubs)
        first = self._run_driver()
        self.assertEqual(first.returncode, 1, first.stderr)
        self.assertIn("accept t1-impl failed (rc=1): test_red", first.stderr)
        history = ledger.Ledger(str(self.state_dir))
        history.append(self._red(1, TIP_SHA, 3))
        self._write_stubs(workro_overrides={**stubs, "tip_sha": "c" * 40})
        second = self._run_driver()
        self.assertEqual(second.returncode, 0, second.stderr)

        calls = self._read_log(self.workro_log)
        writers = [call for call in calls if call[:2] == ["dispatch", "t1-impl"]]
        self.assertEqual(len(writers), 2)
        self.assertEqual(writers[1][writers[1].index("--base-sha") + 1], TIP_SHA)
        spec = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))["specs"]["t1-impl"]
        for part in ("exit code 3", f"Failed command: {self.COMMAND}", f"Add new commits on top of {TIP_SHA}"):
            self.assertIn(part, spec)
        self.assertEqual([call[1] for call in calls if call[0] == "dispatch" and "-rev" in call[1]], ["t1-rev", "t1-rev-attempt-2"])
        self.assertEqual(sum(call[:2] == ["accept", "t1-impl"] for call in calls), 2)
        self.assertEqual(sum(call[0] == "open-pr" for call in calls), 1)
        rework = [ev for ev in history.read_events() if ev.get("reason") == "review_rework"]
        self.assertEqual([(ev["commit"], ev["sample_ref"]) for ev in rework], [(TIP_SHA, accept.VERIFY_REWORK_REF)])

    def test_resume_after_infra_red_then_test_red_uses_the_last_failure_once(self) -> None:
        history = ledger.Ledger(str(self.state_dir))
        run_dir = self.state_dir / "runs" / "t1"
        run_dir.mkdir(parents=True)
        state = {"approved_tip": TIP_SHA}

        def resume():
            return accept.resume_rework_state(
                history, "t1-impl", run_dir / "t1-impl-accept-guard.json", False,
                state=state, state_path=run_dir / "review-state.json",
            )

        infra = self._red(1, TIP_SHA, 4, reason="infra_red", status="infra_retry")
        history.append_many([*self._round(1, TIP_SHA), infra])
        self.assertIsNone(resume())
        history.append(self._red(1, TIP_SHA, 7))
        base, text = resume()
        self.assertEqual(base, TIP_SHA)
        self.assertIn("exit code 7", text)
        self.assertIn(f"Failed command: {self.COMMAND}", text)
        self.assertEqual(resume(), (base, text))
        self.assertEqual(sum(ev.get("reason") == "review_rework" for ev in history.read_events()), 1)

    def test_local_red_without_this_change_starts_no_second_writer(self) -> None:
        history = ledger.Ledger(str(self.state_dir))
        history.append_many([*self._round(1, TIP_SHA), self._red(1, TIP_SHA, status="red_without_change")])
        with self.assertRaisesRegex(accept.ReviewNeedsHuman, f"main is red without this change: {self.COMMAND}"):
            accept.resume_rework_state(history, "t1-impl", self.state_dir / "guard.json", False, state={}, state_path=self.state_dir / "state.json")
        self.assertIsNone(dispatch.last_rework(history.read_events(), "t1-impl"))

    def test_local_rework_rechecks_the_last_rejection_under_lock(self) -> None:
        history = ledger.Ledger(str(self.state_dir))
        history.append_many([*self._round(1, TIP_SHA), self._red(1, TIP_SHA, 7)])
        submit, _, _ = dispatch.pending_verify_rework(history.read_events(), "t1-impl")
        history.append(self._red(1, TIP_SHA, 4, reason="infra_red", status="infra_retry"))
        with self.assertRaisesRegex(ValueError, "changed during accept"):
            dispatch.reject_for_rework(history, "t1-impl", submit, TIP_SHA, self.state_dir / "guard.json",
                                       accept.VERIFY_REWORK_REF)
        self.assertIsNone(dispatch.last_rework(history.read_events(), "t1-impl"))

    def test_third_local_red_stops_for_a_person_and_no_red_commit_is_reviewed_again(self) -> None:
        history, state = ledger.Ledger(str(self.state_dir)), {}
        run_dir = self.state_dir / "runs" / "t1"
        run_dir.mkdir(parents=True)
        state_path = run_dir / "review-state.json"
        resume = lambda: accept.resume_rework_state(
            history, "t1-impl", run_dir / "t1-impl-accept-guard.json", False, state=state, state_path=state_path)
        for attempt, tip in ((1, "a" * 40), (2, "b" * 40)):
            state["approved_tip"] = tip
            history.append_many([*self._round(attempt, tip), *[self._red(attempt, tip, 10 + attempt)] * attempt])
            for _ in range(2):  # A repeated resume gives the same answer and adds no row.
                base, text = resume()
                self.assertEqual(base, tip)
                self.assertIn(f"exit code {10 + attempt}", text)
                self.assertIn(self.COMMAND, text)
            self.assertNotIn("approved_tip", state)
            self.assertEqual(sum(ev.get("reason") == "review_rework" for ev in history.read_events()), attempt)
        history.append_many([*self._round(3, "c" * 40), self._red(3, "c" * 40, 13)])
        with self.assertRaisesRegex(accept.ReviewNeedsHuman, "exit_code=13"):
            resume()
        for tip in ("a" * 40, "b" * 40, "c" * 40):
            with self.assertRaisesRegex(accept.ReviewNeedsHuman, "already failed"):
                accept.start_review(state_path, {}, tip, submit={"node": "t1-impl", "attempt": 4}, events=history.read_events())

        # A red row after an accept of an older attempt is not handled, as before.
        accepted = {"type": "accept", "node": "t1-impl", "attempt": 1, "fence": 1, "status": "accepted"}
        delivered = ledger.Ledger(str(self.tmp / "delivered"))
        delivered.append_many([*self._round(1, "a" * 40), accepted, *self._round(2, "b" * 40), self._red(2, "b" * 40)])
        self.assertIsNone(accept.resume_rework_state(delivered, "t1-impl", run_dir / "unused.json", False, state={}, state_path=state_path))

    def test_only_an_exit_code_from_1_to_125_goes_back_to_the_writer(self) -> None:
        tip = "a" * 40
        pending = lambda *rows: dispatch.pending_verify_rework([*self._round(1, tip), *rows], "t1-impl")
        for code in (1, 125):
            red = self._red(1, tip, code)
            self.assertEqual(pending(red)[2], red)
        for changes in (*({"exit_code": code} for code in (-1, 0, 126, 127, None, True)),
                        {"reason": "infra_red"}, {"reason": "dirty_worktree"}, {"fence": 2}):
            self.assertIsNone(pending({**self._red(1, tip), **changes}), changes)
        for later in ({"type": "claim", "status": "claimed"}, {"type": "release", "status": "released"}, {"type": "accept"}):
            self.assertIsNone(pending(self._red(1, tip), {"node": "t1-impl", **later}), later)


if __name__ == "__main__":
    unittest.main()
