"""Issue 316: a blocked claude_cloud writer can ask; collect reports needs_human with the ask text."""

from __future__ import annotations

import subprocess
from typing import Any, Dict, List, Mapping, Optional
import unittest
import uuid

from tests.test_claude_cloud import ClaudeCloudAdapterTests
from workro import cursor_cloud, remote_dispatch
from workro.ledger import Ledger

_TRAILER = cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY
_WRONG_UUID = "00000000-0000-4000-8000-000000000000"


class ClaudeCloudAskTests(ClaudeCloudAdapterTests):
    """Reuses the claude_cloud fixtures (bare remote, configs, spec capture); runs only the tests below."""

    def _push_files(self, branch: str, message: str, files: Mapping[str, bytes]) -> str:
        clone = self.root / f"clone_{uuid.uuid4().hex[:8]}"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(clone))
        self.git(clone, "checkout", "-q", "-b", branch, self.base_sha)
        for rel, data in files.items():
            (clone / rel).parent.mkdir(parents=True, exist_ok=True)
            (clone / rel).write_bytes(data)
            self.git(clone, "add", rel)
        self.git(clone, "commit", "-q", "-m", message)
        sha = self.git(clone, "rev-parse", "HEAD").strip()
        self.git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def _dispatch(self, name: str, *, handover=None):
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / f"state_{name}"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=name, task_id=name), placement="claude_cloud", ledger=ledger, handover=handover,
            config_dir=self.config_dir, now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id=f"sess_{name.replace('-', '_')}"),
        )
        self.assertEqual(res.status, "submitted", res.reason)
        return res, ledger, captured[0]

    def _collect(self, res, ledger, *, timeout_s: float = 30.0):
        cmds: List[List[str]] = []
        sleeps: List[float] = []

        def git(cmd, cwd=None, env=None, timeout=None):
            cmds.append([str(c) for c in cmd])
            proc = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

        mono, slp = self._clock(100.0)

        def sleep(dt: float) -> None:
            sleeps.append(dt)
            slp(dt)

        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir, timeout_s=timeout_s, poll_s=1.0,
            git_runner=git, now=1700000010.0, sleep_fn=sleep, monotonic_fn=mono,
        )
        return cres, cmds, sleeps

    def _receipts(self, ledger, node: str) -> List[Dict[str, Any]]:
        return [ev for ev in ledger.read_events() if ev.get("type") == "receipt" and ev.get("node") == node]

    def _attempt_status(self, ledger, spec) -> Optional[str]:
        return cursor_cloud.reconcile_claude_cloud(ledger.state_dir, now=1700000011.0).get(spec["attempt_uuid"])

    def test_a_goal_carries_ask_instruction_and_keeps_acceptance(self) -> None:
        _, _, spec = self._dispatch("ask-goal")
        goal = spec["goal"]
        self.assertIn(cursor_cloud._CLAUDE_ASK_INSTRUCTION, goal)
        self.assertIn("write your question to CLOUD_ASK.md at the repository root", goal)
        self.assertIn(f"\n\n{cursor_cloud._CLAUDE_ASK_INSTRUCTION}\n\nCommit trailer (required): {_TRAILER}: {spec['attempt_uuid']}", goal)
        self.assertTrue(goal.endswith(f"{_TRAILER}: {spec['attempt_uuid']}"))
        handover = {"data_level": "normal", "acceptance": ["python -m compileall -q src", "checks pass"]}
        _, _, spec2 = self._dispatch("ask-goal-acc", handover=handover)
        goal2 = spec2["goal"]
        self.assertEqual(spec2["acceptance"], ["python -m compileall -q src", "checks pass"])
        self.assertIn("Acceptance commands (run each from the repository root before pushing; all must pass):\n- python -m compileall -q src\n- checks pass\n\n", goal2)
        self.assertLess(goal2.index("- checks pass"), goal2.index(cursor_cloud._CLAUDE_ASK_INSTRUCTION))
        self.assertLess(goal2.index(cursor_cloud._CLAUDE_ASK_INSTRUCTION), goal2.index(f"{_TRAILER}:"))
        review = self._record(node_id="ask-rev", task_id="ask-rev", node_type="review")
        doc = cursor_cloud._claude_spec_document(review, self.base_sha, "workro/ask-rev", "Review it", write_files=("REVIEW_VERDICT.txt",), ask_route=True)
        self.assertNotIn(cursor_cloud.CLAUDE_ASK_FILE, doc)

    def test_b_ask_only_branch_reports_needs_human_without_waiting(self) -> None:
        res, ledger, spec = self._dispatch("ask-only")
        sha = self._push_files("claude/ask-only", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": b"Which config key holds the port?\nShould I keep the old flag?\n"})
        cres, cmds, sleeps = self._collect(res, ledger)
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason, cres.branch, cres.commit), ("needs_human", 20, "needs_human", "claude/ask-only", None))
        recs = self._receipts(ledger, "ask-only")
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["status"], recs[0]["exit_code"], recs[0]["reason"]), ("needs_human", 20, "needs_human"))
        self.assertEqual(recs[0]["ask_lines"], ["Which config key holds the port?", "Should I keep the old flag?"])
        self.assertNotIn("commit", recs[0])
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-only"), ["Which config key holds the port?", "Should I keep the old flag?"])
        # Adoption takes two observations (one poll interval); after the branch is verified no poll runs again.
        self.assertEqual(sleeps, [1.0])
        first_diff = next(i for i, c in enumerate(cmds) if "diff" in c)
        self.assertFalse(any("ls-remote" in c for c in cmds[first_diff:]))
        self.assertEqual(self._attempt_status(ledger, spec), "done")
        self.assertNotEqual(sha, self.base_sha)

    def test_c_ask_with_source_change_stays_out_of_scope(self) -> None:
        res, ledger, spec = self._dispatch("ask-mixed")
        self._push_files("claude/ask-mixed", f"ask: mixed\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": b"Question?\n", "src/app.py": b"print('half')\n"})
        cres, _, _ = self._collect(res, ledger)
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason), ("failed", 1, "cursor_out_of_scope"))
        recs = self._receipts(ledger, "ask-mixed")
        self.assertEqual([(r["status"], r["reason"]) for r in recs], [("failed", "cursor_out_of_scope")])
        self.assertNotIn("ask_lines", recs[0])
        self.assertIsNone(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-mixed"))

    def test_d_ask_only_branch_with_wrong_trailer_is_never_collected(self) -> None:
        res, ledger, _ = self._dispatch("ask-wrong")
        self._push_files("claude/ask-wrong", f"ask: wrong\n\n{_TRAILER}: {_WRONG_UUID}", {"CLOUD_ASK.md": b"Question?\n"})
        self._push_files("workro/ask-wrong", f"ask: wrong\n\n{_TRAILER}: {_WRONG_UUID}", {"CLOUD_ASK.md": b"Question?\n"})
        cres, _, _ = self._collect(res, ledger, timeout_s=3.0)
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason), ("timeout", 124, "claude_cloud_collect_timeout"))
        self.assertFalse(any(r.get("status") == "needs_human" or "ask_lines" in r for r in self._receipts(ledger, "ask-wrong")))
        # Direct verification of the same commit keeps the base trailer refusal.
        sha = self.git(self.repo_dir, "ls-remote", str(self.bare_remote), "refs/heads/claude/ask-wrong").split()[0]
        reason = cursor_cloud._verify_branch(
            "git", self.bare_remote.as_uri(), "claude/ask-wrong", sha, self.base_sha, ("src/app.py",), ledger.state_dir, (str(self.repo_dir),), None, 30.0,
            expected_attempt_uuid=str(uuid.uuid4()), allow_ask=True,
        )
        self.assertEqual(reason, "claude_cloud_trailer_mismatch")

    def test_e_normal_push_collects_as_before(self) -> None:
        res, ledger, spec = self._dispatch("ask-normal")
        sha = self._push_files("claude/ask-normal", f"feat: done\n\n{_TRAILER}: {spec['attempt_uuid']}", {"src/app.py": b"print('done')\n"})
        cres, cmds, _ = self._collect(res, ledger)
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason, cres.commit), ("pushed", 0, "pushed", sha))
        self.assertIn("ls-remote", cmds[-1])
        recs = self._receipts(ledger, "ask-normal")
        self.assertEqual([(r["status"], r.get("commit")) for r in recs], [("completed", sha)])
        self.assertIsNone(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-normal"))

    def test_f_ask_text_is_bounded_and_cleaned(self) -> None:
        res, ledger, spec = self._dispatch("ask-big")
        body = b"Q1 \x1b[31mred\x1b[0m\x07 bell\x00nul\r\n" + b"x" * 70000 + b"\nTAILMARK beyond the bound\n"
        self._push_files("claude/ask-big", f"ask: big\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": body})
        cres, _, _ = self._collect(res, ledger)
        self.assertEqual((cres.outcome, cres.exit_code), ("needs_human", 20))
        lines = self._receipts(ledger, "ask-big")[0]["ask_lines"]
        self.assertEqual(lines, remote_dispatch.scrub_ask_text(body[: cursor_cloud.CLAUDE_ASK_MAX_BYTES]))
        self.assertEqual(lines[0], "Q1 red bellnul")
        self.assertEqual(len(lines), 2)
        self.assertFalse(any("TAILMARK" in ln for ln in lines))
        for ln in lines:
            self.assertFalse(any(ord(ch) < 32 or ord(ch) == 127 for ch in ln), ln[:40])
            self.assertLessEqual(len(ln.encode("utf-8")), 400)
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-big"), lines)


def load_tests(loader: unittest.TestLoader, tests, pattern):
    names = sorted(n for n in vars(ClaudeCloudAskTests) if n.startswith("test_"))
    return unittest.TestSuite(ClaudeCloudAskTests(n) for n in names)


if __name__ == "__main__":
    unittest.main()
