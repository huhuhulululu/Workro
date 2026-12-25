"""claude_cloud ask route: a blocked implement writer pushes only CLOUD_ASK.md and collect reports needs_human.

Driven through execute_cursor_cloud / collect_cursor_cloud with the fake git runners and ledger fixtures of
tests/test_claude_cloud.py. Workro never reads the ask file: the receipt carries a fixed pointer line only.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import Mock, patch

from tests import test_claude_cloud as cc
from workro import accept, cursor_cloud, entry_wait, exec_local, host_reservations, remote_dispatch, scheduler
from workro import ledger as ledger_mod
from workro.ledger import Ledger

_SHA_A = cc._SHA_A
_ASK_ROW = f":000000 100644 {'0' * 40} {'c' * 40} A\x00CLOUD_ASK.md\x00"
_ASK_PLUS_SRC = _ASK_ROW + f":100644 100644 {'a' * 40} {'b' * 40} M\x00src/app.py\x00"
_SRC_ROW = f":100644 100644 {'a' * 40} {'b' * 40} M\x00src/app.py\x00"
_WRONG_UUID = "00000000-0000-4000-8000-000000000000"


class ClaudeCloudAskTests(cc.ClaudeCloudAdapterTests):
    """Reuses the adapter fixtures; the inherited test methods are disabled below so they run only once."""

    def _dispatch(self, name: str, *, state_tag: str = "", **record: Any) -> Tuple[Ledger, exec_local.ExecutionResult, Dict[str, Any]]:
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / f"state_{name}{state_tag}"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=name, task_id=name, **record), placement="claude_cloud", ledger=ledger,
            config_dir=self.config_dir, now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id=f"sess_{name.replace('-', '_')}"),
        )
        self.assertEqual(res.status, "submitted", res.reason)
        return ledger, res, captured[0]

    def _ask_git(self, spec: Dict[str, Any], *, diff: str, trailer: Optional[str] = None, calls: List[List[str]],
                 fail_verify_fetch_once: bool = False, claude_branch: Optional[str] = None):
        """Wrap the existing _session_git fake: same ls-remote/fetch/cat-file/merge-base replies, chosen diff rows.

        With claude_branch the push is served only under that claude/* name, as the writer's own branch.
        """
        inner = self._session_git(branch=spec["branch_out"], trailer=(trailer or spec["attempt_uuid"]), current={"sha": _SHA_A})
        state = {"failed": False}

        def runner(cmd, cwd=None, env=None, timeout=None):
            argv = [str(part) for part in cmd]
            calls.append(argv)
            if claude_branch is not None and "ls-remote" in argv:
                hit = argv[-1] in ("refs/heads/claude/*", f"refs/heads/{claude_branch}")
                return exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/{claude_branch}\n" if hit else "", "")
            # The verify fetch is the full-history blobless fetch; the trailer probe adds --depth=1.
            if fail_verify_fetch_once and not state["failed"] and "fetch" in argv and "--depth=1" not in argv:
                state["failed"] = True
                return exec_local.CommandResult(128, "", "fatal: transient")
            if "diff" in argv:
                return exec_local.CommandResult(0, diff, "")
            return inner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner

    def _collect(self, ledger: Ledger, res: exec_local.ExecutionResult, runner, *, timeout_s: float = 30.0):
        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=timeout_s, poll_s=1.0, git_runner=runner, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        node = res.node_id
        events = [ev for ev in ledger.read_events() if ev.get("node") == node]
        si = max(i for i, ev in enumerate(events) if ev.get("type") == "submit")
        return cres, events, events[si + 1:]

    def _collect_without_ask_route(self, name: str, diff: str, **git_kw: Any):
        """Same dispatch and runner sequence with ask detection off: the base result for this input."""
        ledger, res, spec = self._dispatch(name, state_tag="_base")
        calls: List[List[str]] = []
        with patch.object(cursor_cloud, "_ask_only_diff", return_value=False):
            cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=diff, calls=calls, **git_kw))
        return cres, after, calls

    @staticmethod
    def _shape(cres, after) -> Tuple[Any, ...]:
        keep = ("type", "state", "status", "reason", "exit_code", "branch", "commit", "ask_lines")
        return (cres.outcome, cres.reason, cres.exit_code, cres.commit), [{k: ev.get(k) for k in keep} for ev in after]

    # a
    def test_a_goal_has_ask_paragraph_for_implement_only(self) -> None:
        handover = {"data_level": "normal", "acceptance": ["python -m pytest -q tests/test_app.py"]}
        result, captured = self._capture_spec_dispatch("ask-a1", handover=handover)
        self.assertEqual(result.status, "submitted")
        goal = captured[0]["goal"]
        self.assertEqual(captured[0]["acceptance"], ["python -m pytest -q tests/test_app.py"])
        self.assertIn("\n- python -m pytest -q tests/test_app.py\n\n", goal)
        self.assertEqual(goal.count(cursor_cloud.CLAUDE_ASK_PARAGRAPH), 1)
        acc_i = goal.index("- python -m pytest -q tests/test_app.py")
        ask_i = goal.index(cursor_cloud.CLAUDE_ASK_PARAGRAPH)
        trailer_i = goal.index(f"Commit trailer (required): {cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}")
        self.assertLess(acc_i, ask_i)
        self.assertLess(ask_i, trailer_i)
        for phrase in ("CLOUD_ASK.md at the repository root", "commit only that file", "required attempt trailer",
                       "push the branch, and stop", "applies only to a completed task",
                       "CLOUD_ASK.md is the one file allowed outside the listed files, and only for a question"):
            self.assertIn(phrase, goal)
        # Without acceptance the paragraph follows the prompt directly.
        _, plain = self._capture_spec_dispatch("ask-a2")
        self.assertIn(f"Goal: implement feature\n\n{cursor_cloud.CLAUDE_ASK_PARAGRAPH}\n\nCommit trailer", plain[0]["goal"])

        # Review dispatches never carry it: the review call site and a review-typed record alike.
        rev = self._record(node_id="rev-a", task_id="rev-a", node_type="review", owned_files=())
        rev_doc = json.loads(cursor_cloud._claude_spec_document(rev, self.base_sha, "workro/rev-a", "review prompt", write_files=("REVIEW_VERDICT.txt",)))
        self.assertNotIn("CLOUD_ASK.md", rev_doc["goal"])
        rev_doc = json.loads(cursor_cloud._claude_spec_document(rev, self.base_sha, "workro/rev-a", "review prompt", attempt_uuid=_WRONG_UUID, ask_route=True))
        self.assertNotIn("CLOUD_ASK.md", rev_doc["goal"])
        rev_specs: List[Dict[str, Any]] = []
        rres = cursor_cloud.execute_cursor_cloud_review(
            rev, receipt_sha=self.base_sha, branch_to_review="workro/impl-a", placement="claude_cloud",
            ledger=Ledger(str(self.root / "state_rev_a")), handover={"node": "rev-a", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0, runner=self._spec_capturing_runner(rev_specs, dispatch_id="sess_rev_a"),
        )
        self.assertEqual(rres.status, "submitted", rres)
        self.assertNotIn("CLOUD_ASK.md", rev_specs[0]["goal"])

    # b
    def test_b_ask_only_branch_with_matching_trailer_is_needs_human(self) -> None:
        ledger, res, spec = self._dispatch("ask-b")
        calls: List[List[str]] = []
        cres, events, after = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_ROW, calls=calls))
        pointer = f"question in CLOUD_ASK.md on branch {spec['branch_out']} at {_SHA_A}"
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason, cres.branch, cres.commit), ("needs_human", 20, "needs_human", spec["branch_out"], None))
        self.assertEqual([ev["type"] for ev in after], ["receipt"])
        rec = after[0]
        self.assertEqual((rec["status"], rec["exit_code"], rec["ask_lines"]), ("needs_human", 20, [pointer]))
        # R3: the receipt's branch field, ask_lines and the collect result name the same adopted branch.
        self.assertEqual(rec["branch"], spec["branch_out"])
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-b"), [pointer])
        # The diff is the last git call: no delivery ls-remote or poll after adopting.
        diff_i = max(i for i, argv in enumerate(calls) if "diff" in argv)
        self.assertEqual(diff_i, len(calls) - 1)
        self.assertEqual(sum(1 for argv in calls if "diff" in argv), 1)
        # Never a show or blob read; cat-file only reads the commit object for its trailer.
        for argv in calls:
            self.assertNotIn("show", argv)
            self.assertFalse(any("CLOUD_ASK" in a for a in argv), argv)
            if "cat-file" in argv:
                self.assertEqual(argv[argv.index("cat-file") + 1:], ["-p", _SHA_A])
        # The slot is released: the claude contract attempt is settled, and a second collect is refused.
        statuses = cursor_cloud.reconcile_claude_cloud(ledger.state_dir, now=1700000020.0)
        self.assertEqual(statuses.get(spec["attempt_uuid"]), "done")
        again, _, _ = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_ROW, calls=[]))
        self.assertEqual((again.outcome, again.reason), ("refused", "already_collected"))

    def test_b_proven_end_of_an_asking_writer_releases_its_files_and_seat(self) -> None:
        for label, status, late_read, released in (
            ("ended", "ended", None, True),
            ("running", "running", None, False),
            ("no-session", None, None, False),
            ("moved", "ended", (0, "2" * 40), False),
            ("gone", "ended", (0, None), False),
            ("unread", "ended", (128, None), False),
        ):
            with self.subTest(case=label):
                name = f"ask-end-{label}"
                ledger, res, spec = self._dispatch(name)
                inner = self._ask_git(spec, diff=_ASK_ROW, calls=[])
                log: List[str] = []
                real_phase = cursor_cloud._claude_session_phase

                def phase(*args):
                    log.append("phase")
                    return real_phase(*args)

                def runner(cmd, **kwargs):
                    if "diff" in cmd:
                        log.append("diff")
                        # Polling never adopts the branch of a running session, so the receipt appears after it.
                        if status is not None:
                            self._write_session(ledger.state_dir, res.dispatch_id, status)
                    elif "ls-remote" in cmd:
                        log.append("read")
                        # The branch changes only once the session has answered after the question was seen.
                        if late_read is not None and "diff" in log and "phase" in log[log.index("diff"):]:
                            code, head = late_read
                            return exec_local.CommandResult(code, f"{head}\t{cmd[-1]}\n" if head else "", "")
                    return inner(cmd, **kwargs)

                with patch.object(cursor_cloud, "_claude_session_phase", phase):
                    cres, events, after = self._collect(ledger, res, runner)
                after_diff = log[log.index("diff") + 1:]
                self.assertEqual(after_diff[:2], ["phase", "read"] if status == "ended" else ["phase"])
                self.assertEqual(after_diff.count("phase"), 1)
                self.assertEqual((cres.outcome, cres.exit_code, cres.reason, cres.commit), ("needs_human", 20, "needs_human", None))
                self.assertEqual([ev["type"] for ev in after], ["receipt", "worker_release"] if released else ["receipt"])
                rec, submit = after[0], next(ev for ev in events if ev["type"] == "submit")
                self.assertEqual((rec["state"], rec["status"], rec["reason"], rec["exit_code"], rec["branch"]),
                                 ("writer_unconfirmed", "needs_human", "needs_human", 20, spec["branch_out"]))
                if released:
                    self.assertEqual((after[1]["status"], after[1]["reason"]), ("released", "needs_human"))
                    for key in ("node", "attempt", "fence", "sample_ref"):
                        self.assertEqual(after[1][key], submit[key])
                rows = ledger.read_events()
                self.assertEqual(bool(host_reservations._extract_unsettled_ledger_attempts(rows)), not released)
                self.assertEqual(entry_wait._writer_activity(pathlib.Path(ledger.state_dir))[2], not released)
                self.assertTrue(scheduler.is_unconfirmed_writer_receipt(rec, submit, following_events=after[1:]))
                self.assertEqual(remote_dispatch.latest_ask_lines(rows, name), [self._pointer(spec["branch_out"])])

    def test_ended_ask_keeps_receipt_when_final_read_cannot_create_scratch(self) -> None:
        ledger, res, spec = self._dispatch("ask-scratch")
        self._write_session(ledger.state_dir, res.dispatch_id, "ended")
        git = self._ask_git(spec, diff=_ASK_ROW, calls=[])
        denied = Mock(side_effect=PermissionError)

        def runner(cmd, **kwargs):
            result = git(cmd, **kwargs)
            if "diff" in cmd:
                scratch.TemporaryDirectory = denied
            return result

        with patch.object(cursor_cloud, "tempfile", wraps=cursor_cloud.tempfile) as scratch:
            cres, events, after = self._collect(ledger, res, runner)
        denied.assert_called()
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("needs_human", "needs_human", 20))
        self.assertEqual([ev["type"] for ev in after], ["receipt"])
        self.assertEqual(after[0]["state"], "writer_unconfirmed")
        self.assertEqual(remote_dispatch.latest_ask_lines(events, res.node_id), [self._pointer(spec["branch_out"])])
        self.assertTrue(host_reservations._extract_unsettled_ledger_attempts(events))

    def _collect_claude_branch(self, name: str, branch: str, *, adopted: bool = True):
        ledger, res, spec = self._dispatch(name)
        calls: List[List[str]] = []
        cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_ROW, calls=calls, claude_branch=branch))
        self.assertNotEqual(branch, spec["branch_out"])
        named = branch if adopted else spec["branch_out"]
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason, cres.branch), ("needs_human", 20, "needs_human", named))
        # The run stops at the ask: one receipt, the diff is the last git call.
        self.assertEqual([ev["type"] for ev in after], ["receipt"])
        self.assertEqual(max(i for i, argv in enumerate(calls) if "diff" in argv), len(calls) - 1)
        self.assertEqual((after[0]["status"], after[0]["exit_code"], after[0]["branch"]), ("needs_human", 20, named))
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), name), after[0]["ask_lines"])
        self.assertFalse(any("show" in argv or any("CLOUD_ASK" in a for a in argv) for argv in calls))
        return after[0]["ask_lines"], ledger

    @staticmethod
    def _pointer(branch: str) -> str:
        return f"question in CLOUD_ASK.md on branch {branch} at {_SHA_A}"

    @staticmethod
    def _fits(line: str) -> bool:
        try:
            ledger_mod._validate_dict_against_schema({"ask_lines": [line]}, ledger_mod._FIELD_SCHEMAS)
        except ledger_mod.LedgerError:
            return False
        return True

    def _assert_no_secret_shape(self, *texts: str) -> None:
        for text in texts:
            self.assertFalse(exec_local._contains_sensitive_ledger_value(text), text)
            self.assertFalse(any(pat.search(text) for kind, pat in ledger_mod._SENSITIVE_PATTERNS if kind.startswith("secret_")), text)

    # R2
    def test_r2_pointer_keeps_branch_with_redactable_word(self) -> None:
        branch = "claude/fix-token"
        lines, _ = self._collect_claude_branch("ask-r2a", branch)
        self.assertEqual(lines, [self._pointer(branch)])

    # R2
    def test_r2_round1_long_branch_on_its_side_of_the_limit(self) -> None:
        branch = "claude/" + "a" * 180 + "/" + "b" * 180
        fits = self._fits(self._pointer(branch))
        lines, ledger = self._collect_claude_branch("ask-r2b", branch, adopted=fits)
        if fits:
            self.assertEqual(lines, [self._pointer(branch)])
        else:
            self.assertEqual(lines, [cursor_cloud._claude_ask_pointer(branch, _SHA_A)[0][0]])
            self._assert_branch_absent(ledger, ("a" * 180, "b" * 180))
        self.assertTrue(all("[redacted]" not in ln and len(ln.encode("utf-8")) <= 400 for ln in lines))

    def _assert_branch_absent(self, ledger: Ledger, parts: Tuple[str, ...]) -> None:
        dump = json.dumps(ledger.read_events())
        for part in parts:
            self.assertNotIn(part, dump)
        for path in pathlib.Path(ledger.state_dir).rglob("*"):
            if path.is_file():
                text = path.read_bytes().decode("utf-8", "replace")
                for part in parts:
                    self.assertNotIn(part, text, str(path))

    # R2
    def test_r2_overlong_branches_give_sha_only_reason(self) -> None:
        sha_only = f"question in CLOUD_ASK.md at {_SHA_A}; branch name too long or fails ledger validation, not recorded"
        for size, seg in ((404, "qz"), (408, "kv")):
            body = (seg * 300)[: size - len("claude/") - 2]
            branch = f"claude/{body[:190]}/{body[190:]}x"
            self.assertEqual(len(branch.encode("utf-8")), size)
            self.assertTrue(accept._is_valid_branch_name(branch))
            self._assert_no_secret_shape(branch, sha_only)
            self.assertFalse(self._fits(self._pointer(branch)))
            self.assertEqual(cursor_cloud._claude_ask_pointer(branch, _SHA_A), ([sha_only], False))
            lines, ledger = self._collect_claude_branch(f"ask-r2-{size}", branch, adopted=False)
            self.assertEqual(lines, [sha_only])
            self._assert_branch_absent(ledger, (seg * 4, "claude/"))

    # c
    def test_c_ask_plus_source_change_is_out_of_scope_as_base(self) -> None:
        ledger, res, spec = self._dispatch("ask-c")
        calls: List[List[str]] = []
        cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_PLUS_SRC, calls=calls))
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("failed", "cursor_out_of_scope", 1))
        self.assertEqual([(ev["type"], ev["state"], ev["status"]) for ev in after], [("receipt", "writer_unconfirmed", "failed")])
        self.assertNotIn("ask_lines", after[0])
        self.assertIsNone(remote_dispatch.latest_ask_lines(ledger.read_events(), "ask-c"))
        base_cres, base_after, base_calls = self._collect_without_ask_route("ask-c", _ASK_PLUS_SRC)
        self.assertEqual(self._shape(cres, after), self._shape(base_cres, base_after))
        self.assertEqual(len(calls), len(base_calls))

    # d
    def test_d_ask_only_branch_with_wrong_trailer_is_as_base(self) -> None:
        ledger, res, spec = self._dispatch("ask-d")
        calls: List[List[str]] = []
        cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_ROW, trailer=_WRONG_UUID, calls=calls), timeout_s=3.0)
        # A wrong trailer is never adopted, so collect times out exactly as base does, without any diff.
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("timeout", "claude_cloud_collect_timeout", 124))
        self.assertFalse(any("diff" in argv for argv in calls))
        self.assertFalse(any(ev.get("status") == "needs_human" for ev in after))
        ledger_b, res_b, spec_b = self._dispatch("ask-d", state_tag="_base")
        base_calls: List[List[str]] = []
        with patch.object(cursor_cloud, "_ask_only_diff", return_value=False):
            base_cres, _, base_after = self._collect(ledger_b, res_b, self._ask_git(spec_b, diff=_ASK_ROW, trailer=_WRONG_UUID, calls=base_calls), timeout_s=3.0)
        self.assertEqual(self._shape(cres, after), self._shape(base_cres, base_after))
        self.assertEqual(len(calls), len(base_calls))

    # e
    def test_e_normal_push_is_as_base(self) -> None:
        ledger, res, spec = self._dispatch("ask-e")
        calls: List[List[str]] = []
        cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=_SRC_ROW, calls=calls))
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("pushed", "pushed", 0, _SHA_A))
        self.assertEqual([(ev["type"], ev["status"], ev.get("commit")) for ev in after], [("receipt", "completed", _SHA_A)])
        self.assertIn("ls-remote", calls[-1])
        base_cres, base_after, base_calls = self._collect_without_ask_route("ask-e", _SRC_ROW)
        self.assertEqual(self._shape(cres, after)[0], self._shape(base_cres, base_after)[0])
        self.assertEqual([{k: v for k, v in ev.items() if k in ("type", "state", "status", "reason", "exit_code", "commit")} for ev in after],
                         [{k: v for k, v in ev.items() if k in ("type", "state", "status", "reason", "exit_code", "commit")} for ev in base_after])
        self.assertEqual(len(calls), len(base_calls))

    # f
    def test_f_off_base_push_with_real_git_fails_and_releases_as_base(self) -> None:
        ledger, res, spec = self._dispatch("ask-f")
        self._write_session(ledger.state_dir, res.dispatch_id, "ended")
        # An unrelated root commit carrying only CLOUD_ASK.md and the matching trailer: not a descendant of base.
        clone = self.root / "clone_ask_f"
        self.git(self.root, "init", "-q", str(clone))
        self.git(clone, "checkout", "-q", "--orphan", spec["branch_out"])
        (clone / "CLOUD_ASK.md").write_text("synthetic question\n", encoding="utf-8")
        self.git(clone, "add", "CLOUD_ASK.md")
        # The shared cli_harness git helper supplies a scan-clean commit identity.
        self.git(clone, "commit", "-q", "-m",
                 f"ask\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {spec['attempt_uuid']}")
        off_sha = self.git(clone, "rev-parse", "HEAD").strip()
        self.git(clone, "push", "-q", str(self.bare_remote), f"HEAD:refs/heads/{spec['branch_out']}")
        calls: List[List[str]] = []

        def real_git(cmd, cwd=None, env=None, timeout=None):
            calls.append([str(c) for c in cmd])
            proc = subprocess.run(list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout, check=False)
            return exec_local.CommandResult(proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"))

        cres, _, after = self._collect(ledger, res, real_git)
        self.assertNotEqual(off_sha, self.base_sha)
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code, cres.commit), ("failed", "cursor_head_not_descendant", 1, None))
        self.assertEqual([ev["type"] for ev in after], ["receipt", "worker_release", "release"])
        rec, wrel, rel = after
        self.assertEqual((rec["state"], rec["status"]), ("failed", "failed"))
        self.assertEqual((wrel["status"], rel["status"]), ("released", "attempt_failed"))
        self.assertNotIn("ask_lines", rec)
        self.assertFalse(any("diff" in argv for argv in calls))
        self.assertFalse(any("show" in argv or any("CLOUD_ASK" in a for a in argv) for argv in calls))

    # g
    def test_g_transient_fetch_error_on_ask_only_branch_is_as_base(self) -> None:
        ledger, res, spec = self._dispatch("ask-g")
        calls: List[List[str]] = []
        cres, _, after = self._collect(ledger, res, self._ask_git(spec, diff=_ASK_ROW, calls=calls, fail_verify_fetch_once=True))
        base_cres, base_after, base_calls = self._collect_without_ask_route("ask-g", _ASK_ROW, fail_verify_fetch_once=True)
        self.assertEqual((cres.outcome, cres.reason, cres.exit_code), ("needs_human", "needs_human", 20))
        self.assertEqual((base_cres.outcome, base_cres.reason, base_cres.exit_code), ("failed", "cursor_out_of_scope", 1))
        self.assertEqual([[a for a in argv if not a.startswith(str(self.root))] for argv in calls],
                         [[a for a in argv if not a.startswith(str(self.root))] for argv in base_calls])
        self.assertTrue(any(ev.get("status") == "needs_human" for ev in after))


for _name in dir(cc.ClaudeCloudAdapterTests):
    if _name.startswith("test_"):
        setattr(ClaudeCloudAskTests, _name, None)


if __name__ == "__main__":
    unittest.main()
