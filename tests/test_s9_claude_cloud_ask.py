"""Issue 316: a blocked claude_cloud writer can ask; collect reports needs_human with the ask text."""

from __future__ import annotations

import os
import subprocess
import sys
import tracemalloc
from typing import Any, Dict, List, Mapping, Optional
import unittest
from unittest import mock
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

    def _collect(self, res, ledger, *, timeout_s: float = 30.0, fail=None):
        cmds: List[List[str]] = []
        sleeps: List[float] = []

        def git(cmd, cwd=None, env=None, timeout=None):
            cmds.append([str(c) for c in cmd])
            if fail is not None and (injected := fail([str(c) for c in cmd])) is not None:
                return injected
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

    def _ask_read_fails_once_then_succeeds(self, name: str, match, *, timeout: bool = False) -> None:
        """Fail the first matching git call made while reading the ask; the question must survive to the next collect."""
        res, ledger, spec = self._dispatch(name)
        body = b"Which config key holds the port?\nShould I keep the old flag?\n"
        self._push_files(f"claude/{name}", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": body})
        state = {"reading": False, "failed": 0}
        real_read = cursor_cloud._read_claude_ask

        def reading_ask(*a, **kw):
            state["reading"] = True
            try:
                return real_read(*a, **kw)
            finally:
                state["reading"] = False

        def fail(cmd: List[str]):
            if state["reading"] and not state["failed"] and match(cmd):
                state["failed"] += 1
                if timeout:
                    raise subprocess.TimeoutExpired(cmd, 1.0)
                return 128, "", "fatal: synthetic failure\n"
            return None

        with mock.patch.object(cursor_cloud, "_read_claude_ask", reading_ask):
            first, _, _ = self._collect(res, ledger, fail=fail)
        self.assertEqual(state["failed"], 1, "the targeted git call was never made while reading the ask")
        self.assertEqual(first.outcome, "refused", first.reason)
        self.assertEqual(self._receipts(ledger, name), [])
        self.assertIsNone(remote_dispatch.latest_ask_lines(ledger.read_events(), name))
        self.assertNotEqual(self._attempt_status(ledger, spec), "done")
        second, _, _ = self._collect(res, ledger)
        self.assertEqual((second.outcome, second.exit_code, second.reason, second.branch), ("needs_human", 20, "needs_human", f"claude/{name}"))
        recs = self._receipts(ledger, name)
        self.assertEqual([(r["status"], r["exit_code"]) for r in recs], [("needs_human", 20)])
        want = ["Which config key holds the port?", "Should I keep the old flag?"]
        self.assertEqual(recs[0]["ask_lines"], want)
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), name), want)
        self.assertEqual(self._attempt_status(ledger, spec), "done")

    def test_g1_ask_read_init_failure_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-init", lambda c: "init" in c)

    def test_g2_ask_read_fetch_failure_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-fetch", lambda c: "fetch" in c)

    def test_g3_ask_read_rev_parse_failure_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-revparse", lambda c: "rev-parse" in c)

    def test_g4_ask_read_cat_file_type_failure_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-type", lambda c: "cat-file" in c and "-t" in c)

    def test_g5_ask_read_cat_file_blob_failure_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-blob", lambda c: "cat-file" in c and "blob" in c)

    def test_g6_ask_read_fetch_timeout_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-fetch-to", lambda c: "fetch" in c, timeout=True)

    def test_g7_ask_read_cat_file_blob_timeout_is_retryable(self) -> None:
        self._ask_read_fails_once_then_succeeds("ask-r-blob-to", lambda c: "cat-file" in c and "blob" in c, timeout=True)

    def test_h_ask_read_memory_is_bounded_by_the_stream(self) -> None:
        unit = b"Which config key holds the port? Should I keep the old flag?\n"
        small = (unit * (65536 // len(unit) + 1))[:65536]
        big = small + b"y" * (16777216 - len(small))
        self.assertEqual((len(small), len(big)), (65536, 16777216))
        shas = {
            "claude/ask-mem-small": self._push_files("claude/ask-mem-small", "ask: small", {"CLOUD_ASK.md": small}),
            "claude/ask-mem-big": self._push_files("claude/ask-mem-big", "ask: big", {"CLOUD_ASK.md": big}),
        }
        state_dir = str(self.root / "state_ask_mem")
        peaks: Dict[str, int] = {}
        texts: Dict[str, Any] = {}
        for br, sha in shas.items():
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                lines, err = cursor_cloud._read_claude_ask(
                    "git", self.bare_remote.as_uri(), br, sha, state_dir, (str(self.repo_dir),), None, 60.0,
                )
                peaks[br] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertIsNone(err, br)
            texts[br] = lines
        self.assertEqual(texts["claude/ask-mem-big"], texts["claude/ask-mem-small"])
        self.assertEqual(texts["claude/ask-mem-small"], remote_dispatch.scrub_ask_text(small))
        self.assertTrue(texts["claude/ask-mem-small"])
        self.assertLessEqual(abs(peaks["claude/ask-mem-big"] - peaks["claude/ask-mem-small"]), 2 * 1024 * 1024, peaks)


    # ---- Round 3: the question is never lost from the moment polling sees the ask-only branch. ----

    _ASK_BODY = b"Which config key holds the port?\nShould I keep the old flag?\n"
    _ASK_WANT = ["Which config key holds the port?", "Should I keep the old flag?"]

    @staticmethod
    def _is_verification_fetch(cmd: List[str]) -> bool:
        return "fetch" in cmd and "--filter=blob:none" in cmd and not any(a.startswith("--depth") for a in cmd)

    def _assert_unsettled_then_asks(self, name: str, ledger, res, spec, first) -> None:
        """A collect that did not return needs_human must leave the attempt unsettled; a later collect reads the question."""
        # Extra poll rounds move the receipt time past the helper's fixed clock; reconcile at a time inside the attempt window.
        status = lambda: cursor_cloud.reconcile_claude_cloud(ledger.state_dir, now=1700000030.0).get(spec["attempt_uuid"])
        self.assertNotEqual(first.outcome, "failed", first.reason)
        if first.outcome != "needs_human":
            self.assertEqual(first.outcome, "refused", first.reason)
            self.assertEqual(self._receipts(ledger, name), [])
            self.assertIsNone(remote_dispatch.latest_ask_lines(ledger.read_events(), name))
            self.assertNotEqual(status(), "done")
            first, _, _ = self._collect(res, ledger)
        self.assertEqual((first.outcome, first.exit_code, first.reason, first.branch), ("needs_human", 20, "needs_human", f"claude/{name}"))
        recs = self._receipts(ledger, name)
        self.assertEqual([(r["status"], r["exit_code"]) for r in recs], [("needs_human", 20)])
        self.assertEqual(recs[0]["ask_lines"], self._ASK_WANT)
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), name), self._ASK_WANT)
        self.assertEqual(status(), "done")

    def test_i_every_git_call_of_an_ask_collect_failing_once_never_loses_the_question(self) -> None:
        res, ledger, spec = self._dispatch("ask-tbl")
        self._push_files("claude/ask-tbl", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": self._ASK_BODY})
        ok, calls, _ = self._collect(res, ledger)
        self.assertEqual(ok.outcome, "needs_human", ok.reason)
        verify_fetch = [i for i, c in enumerate(calls) if self._is_verification_fetch(c)]
        self.assertEqual(len(verify_fetch), 1, calls)
        first_diff = next(i for i, c in enumerate(calls) if "diff" in c)
        blob = next(i for i, c in enumerate(calls) if "cat-file" in c and "blob" in c)
        self.assertLess(verify_fetch[0], first_diff)
        self.assertLess(first_diff, blob)
        self.assertEqual(blob, len(calls) - 1)
        # Each case gets the same remote shape: only its own claude/* branch exists, so the call list replays exactly.
        drop = lambda br: self.git(self.root, "--git-dir", str(self.bare_remote), "update-ref", "-d", f"refs/heads/{br}")
        drop("claude/ask-tbl")
        verbs = ("fetch", "ls-remote", "diff", "merge-base", "cat-file", "init", "rev-parse")
        for pos, call in enumerate(calls):
            with self.subTest(pos=pos, call=" ".join(a for a in call if not a.startswith(("file:", "/")))):
                name = f"ask-tbl{pos}"
                res_i, ledger_i, spec_i = self._dispatch(name)
                self._push_files(f"claude/{name}", f"ask: blocked\n\n{_TRAILER}: {spec_i['attempt_uuid']}", {"CLOUD_ASK.md": self._ASK_BODY})
                seen = {"n": 0, "failed": None}

                def fail(cmd: List[str], pos=pos, seen=seen):
                    n = seen["n"]
                    seen["n"] += 1
                    if n == pos:
                        seen["failed"] = cmd
                        return 128, "", "fatal: synthetic failure\n"
                    return None

                try:
                    first, _, _ = self._collect(res_i, ledger_i, fail=fail)
                    self.assertIsNotNone(seen["failed"])
                    self.assertEqual([a for a in seen["failed"] if a in verbs], [a for a in call if a in verbs])
                    if pos >= verify_fetch[0]:
                        # Every call from the verification fetch to the ask read is covered: the collect refuses, unsettled.
                        self.assertEqual(first.outcome, "refused", first.reason)
                    self._assert_unsettled_then_asks(name, ledger_i, res_i, spec_i, first)
                finally:
                    drop(f"claude/{name}")

    def test_j_verification_fetch_failure_after_stable_observations_is_retryable(self) -> None:
        name = "ask-vfetch"
        res, ledger, spec = self._dispatch(name)
        self._push_files(f"claude/{name}", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": self._ASK_BODY})
        state = {"failed": 0}

        def fail(cmd: List[str]):
            if not state["failed"] and self._is_verification_fetch(cmd):
                state["failed"] += 1
                return 128, "", "fatal: synthetic failure\n"
            return None

        first, cmds, sleeps = self._collect(res, ledger, fail=fail)
        self.assertEqual(state["failed"], 1)
        vf = next(i for i, c in enumerate(cmds) if self._is_verification_fetch(c))
        before = cmds[:vf]
        # The trailer fetch succeeded and the branch was observed twice (one poll interval) before verifying.
        self.assertTrue(any("fetch" in c and "--depth=1" in c and "--filter=blob:none" in c for c in before))
        self.assertEqual(sum(1 for c in before if "ls-remote" in c and "refs/heads/claude/*" in c), 2)
        self.assertEqual(sleeps, [1.0])
        self.assertEqual((first.outcome, first.reason), ("refused", cursor_cloud._CLAUDE_VERIFY_GIT_FAILED))
        self._assert_unsettled_then_asks(name, ledger, res, spec, first)

    def test_k_verify_git_failure_never_becomes_a_verdict(self) -> None:
        res, ledger, spec = self._dispatch("ask-vgit")
        sha = self._push_files("claude/ask-vgit", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": self._ASK_BODY})
        url, roots = self.bare_remote.as_uri(), (str(self.repo_dir),)
        for match in (self._is_verification_fetch, lambda c: "init" in c, lambda c: "rev-parse" in c, lambda c: "cat-file" in c,
                      lambda c: "merge-base" in c, lambda c: "diff" in c):
            for timeout in (False, True):
                def runner(cmd, cwd=None, env=None, timeout_s=None, match=match, timeout=timeout, **kw):
                    if match([str(c) for c in cmd]):
                        if timeout:
                            raise subprocess.TimeoutExpired(cmd, 1.0)
                        return 128, "", "fatal: synthetic failure\n"
                    proc = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
                    return proc.returncode, proc.stdout.decode(), proc.stderr.decode()

                reason = cursor_cloud._verify_branch(
                    "git", url, "claude/ask-vgit", sha, self.base_sha, ("src/app.py",), ledger.state_dir, roots, runner, 30.0,
                    expected_attempt_uuid=spec["attempt_uuid"], allow_ask=True,
                )
                self.assertEqual(reason, cursor_cloud._CLAUDE_VERIFY_GIT_FAILED)
        reason = cursor_cloud._verify_branch(
            "git", url, "claude/ask-vgit", sha, self.base_sha, ("src/app.py",), ledger.state_dir, roots, None, 30.0,
            expected_attempt_uuid=spec["attempt_uuid"], allow_ask=True,
        )
        self.assertEqual(reason, cursor_cloud._CLAUDE_ASK_ONLY)

    # ---- Round 3: a failed read is never a successful read. ----

    _FORK_WRITER = (
        "import os, sys, time\n"
        "n = int(sys.argv[1])\n"
        "if os.fork() == 0:\n"
        "    time.sleep(0.1)\n"
        "    data = b'q' * n\n"
        "    while data:\n"
        "        data = data[os.write(1, data):]\n"
        "    os._exit(0)\n"
        "os._exit(128)\n"
    )
    _SHORT_FAIL = "import os, sys\nos.write(1, b'Q?\\n' * 10)\nos._exit(128)\n"

    def _read(self, argv: List[str], limit: int = cursor_cloud.CLAUDE_ASK_MAX_BYTES + 1):
        return cursor_cloud._read_git_stream_bounded(argv, cwd=str(self.root), env=dict(os.environ), timeout=20.0, limit=limit)

    def test_l_bounded_reader_fails_when_the_process_fails(self) -> None:
        limit = cursor_cloud.CLAUDE_ASK_MAX_BYTES + 1
        # Parent exits 128 while a forked child fills the inherited stdout past the limit.
        self.assertIsNone(self._read([sys.executable, "-c", self._FORK_WRITER, str(limit)]))
        # Exit 128 after fewer bytes than the limit.
        self.assertIsNone(self._read([sys.executable, "-c", self._SHORT_FAIL]))
        # Killed by a signal other than the reader's own stop.
        self.assertIsNone(self._read([sys.executable, "-c", "import os, signal\nos.write(1, b'x' * 10)\nos.kill(os.getpid(), signal.SIGTERM)\n"]))
        # Controls: a clean short read and an oversized stream the reader stops itself (handled as oversized, round 2).
        self.assertEqual(self._read([sys.executable, "-c", "import os\nos.write(1, b'Q?\\n')\n"]), b"Q?\n")
        big = self._read([sys.executable, "-c", "import os, time\nos.write(1, b'y' * 65536)\nos.write(1, b'y' * 65536)\ntime.sleep(30)\n"])
        self.assertEqual(big, b"y" * limit)
        self.assertEqual(self._read([sys.executable, "-c", f"import os\nos.write(1, b'z' * {limit})\n"]), b"z" * limit)

    def _git_wrapper(self, mode: str) -> str:
        path = self.root / f"git_wrap_{mode}.py"
        fork = self._FORK_WRITER.replace("n = int(sys.argv[1])\n", f"n = {cursor_cloud.CLAUDE_ASK_MAX_BYTES + 1}\n")
        blob = fork if mode == "fork" else self._SHORT_FAIL
        path.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "if 'cat-file' in sys.argv and 'blob' in sys.argv:\n"
            + "".join(f"    {ln}\n" for ln in blob.splitlines())
            + "os.execvp('git', ['git', *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        path.chmod(0o700)
        return str(path)

    def test_m_failed_stream_read_leaves_the_ask_retryable(self) -> None:
        for mode in ("fork", "short"):
            with self.subTest(mode=mode):
                name = f"ask-stream-{mode}"
                res, ledger, spec = self._dispatch(name)
                sha = self._push_files(f"claude/{name}", f"ask: blocked\n\n{_TRAILER}: {spec['attempt_uuid']}", {"CLOUD_ASK.md": self._ASK_BODY})
                wrapper = self._git_wrapper(mode)
                lines, err = cursor_cloud._read_claude_ask(wrapper, self.bare_remote.as_uri(), f"claude/{name}", sha, ledger.state_dir, (str(self.repo_dir),), None, 30.0)
                self.assertEqual((lines, err), (None, "claude_cloud_ask_unreadable"))
                real_read = cursor_cloud._read_claude_ask

                def streamed(_git_cmd, *a, **kw):
                    return real_read(wrapper, *a[:5], None, *a[6:], **kw)

                with mock.patch.object(cursor_cloud, "_read_claude_ask", streamed):
                    first, _, _ = self._collect(res, ledger)
                self.assertEqual((first.outcome, first.reason), ("refused", "claude_cloud_ask_unreadable"))
                self._assert_unsettled_then_asks(name, ledger, res, spec, first)


def load_tests(loader: unittest.TestLoader, tests, pattern):
    names = sorted(n for n in vars(ClaudeCloudAskTests) if n.startswith("test_"))
    return unittest.TestSuite(ClaudeCloudAskTests(n) for n in names)


if __name__ == "__main__":
    unittest.main()
