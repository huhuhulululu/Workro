"""Permanence of high-risk review-shortfall writer rejects (slice S3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from tests import test_accept_remote_guard as remote
from tests.test_accept_remote_guard import (
    _ANTHROPIC,
    _GOOGLE,
    _XAI,
    _high_risk_evidence,
    _py,
    _remote_repo,
)
from tests.test_high_risk_gates import _ANTHROPIC_2, _gate_events
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_s1a_accept_integrity import _FailOneRead
from tests.test_s1a_review_roles import ROLES, _ReviewedWriterCase
from workro import accept, cli, dispatch, exec_local
from workro.accept_decide import open_remote_pr
from workro.ledger import Ledger

_REVIEWERS = (_ANTHROPIC, _GOOGLE, _XAI)


class _S3LocalBase(_ReviewedWriterCase):
    def _assert_no_publish(self, calls) -> None:
        self.assertFalse(
            any(cmd[0] == "gh" or (cmd[0] == "git" and "push" in cmd) for cmd, _ in calls)
        )

    def _public_accept(self, ledger: Ledger, review_nodes, *, runner=None, attempt=None, fence=None):
        return accept.accept_worker_result(
            ledger=ledger,
            worker_path=self.writer,
            repo=self.REPO,
            base_sha=self.base_sha,
            node="impl-1",
            risk=self.TIER,
            owned_files=["src/app.py"],
            review_nodes=list(review_nodes),
            repo_policy=dict(repo=self.REPO, verify_commands=[_py("pass")]),
            attempt=attempt,
            fence=fence,
            runner=dispatch.adapt_command_runner(runner or self.runner),
        )

    def _public_open_pr(self, ledger: Ledger, *, runner=None):
        return accept.open_pr(
            self.writer,
            self.REPO,
            "feat/high-risk",
            "main",
            self.tip,
            "change",
            "body",
            ledger=ledger,
            node="impl-1",
            diff_sha256=self.diff,
            runner=dispatch.adapt_command_runner(runner or self.runner),
            push_url="https://example.invalid/owner/demo-repo.git",
        )

    def _start_attempt_two(self):
        claimed = None
        for _ in range(4):
            code, rows, err = self.invoke("next")
            self.assertEqual(code, 0, err)
            if rows[0].get("node") == "impl-1":
                claimed = rows[0]
                break
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["attempt"], 2)
        self.assertGreaterEqual(claimed["fence"], 2)
        code, rows, err = self.route_node("impl-1")
        self.assertEqual(code, 0, (rows, err))
        runner2, calls2 = self.make_runner(dispatch_id="ctx_synth_0002", pr_number=78)
        writer2 = self.dispatch_writer(runner2)
        tip2 = self.commit_writer(writer2, "def answer():\n    return 42\n# attempt 2\n")
        self.report_file.write_text(
            json.dumps({"dispatch_id": "ctx_synth_0002", "exit_code": 0}),
            encoding="utf-8",
        )
        code, rows, err = self.invoke("report", "impl-1", "--file", str(self.report_file), runner=runner2)
        self.assertEqual(code, 0, (rows, err))
        diff2, _, diff_err = accept.compute_diff_sha256(writer2, self.base_sha, tip2)
        self.assertIsNone(diff_err)
        self.writer, self.tip, self.diff = writer2, tip2, diff2
        attempt2_reviews = []
        for role, reviewer in zip(ROLES, _REVIEWERS):
            before_count = len(self.reviews)
            self.add_review(role, reviewer=reviewer)
            attempt2_reviews.append(self.reviews[before_count])
        return runner2, calls2, attempt2_reviews, claimed["fence"]


class LocalRejectPermanenceTests(_S3LocalBase):
    def test_p1_local_review_shortfall_reject_is_permanent(self) -> None:
        self.add_review("blind_primary", reviewer=_ANTHROPIC)
        self.add_review("blind_secondary", reviewer=_GOOGLE)

        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "insufficient_high_risk_reviews"), row)
        reject_ev = row["ledger_event"]
        self.assertEqual((reject_ev["type"], reject_ev["reason"], reject_ev["attempt"], reject_ev["fence"]),
                         ("reject", "insufficient_high_risk_reviews", 1, 1))

        # Add a passing security review for the same head without a new writer attempt.
        self.add_review("security", reviewer=_XAI)
        before = self.ledger_bytes()

        code2, row2 = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code2, row2["accepted"], row2["reason"]), (1, False, "insufficient_high_risk_reviews"), row2)
        self.assertIsNone(row2["event_type"])
        self.assertIsNone(row2["ledger_event"])
        self.assertEqual(self.ledger_bytes(), before)

        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"), pr_row)
        self.assertEqual(_gate_events(Ledger(self.state), "impl-1"), {"accept": [], "pr_opened": [], "merge": []})
        self._assert_no_publish(self.calls)

    def test_p1_duplicate_reviewer_family_reject_is_permanent(self) -> None:
        self.add_review("blind_primary", reviewer=_ANTHROPIC)
        self.add_review("blind_secondary", reviewer=_ANTHROPIC_2)

        code, row = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, "duplicate_reviewer_family"), row)

        # Add two distinct non-writer families for the same head and supply all three roles.
        self.add_review("blind_secondary", reviewer=_GOOGLE)
        self.add_review("security", reviewer=_XAI)
        distinct_three = [self.reviews[0], self.reviews[2], self.reviews[3]]
        before = self.ledger_bytes()

        code2, row2 = self.accept_cli(self.runner, distinct_three)
        self.assertEqual((code2, row2["accepted"], row2["reason"]), (1, False, "duplicate_reviewer_family"), row2)
        self.assertIsNone(row2["event_type"])
        self.assertIsNone(row2["ledger_event"])
        self.assertEqual(self.ledger_bytes(), before)

        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"), pr_row)
        self._assert_no_publish(self.calls)

    def test_p2_public_accept_worker_result_omitted_ids_is_permanent(self) -> None:
        self.add_review("blind_primary", reviewer=_ANTHROPIC)
        self.add_review("blind_secondary", reviewer=_GOOGLE)
        ledger = Ledger(self.state)

        res1 = self._public_accept(ledger, self.reviews)
        self.assertEqual((res1.ok, res1.reason, res1.event_type), (False, "insufficient_high_risk_reviews", "reject"))
        self.assertIsNotNone(res1.ledger_event)
        self.assertEqual((res1.ledger_event.get("attempt"), res1.ledger_event.get("fence")), (1, 1))

        # Add a passing security review for the same head and retry with attempt/fence omitted.
        self.add_review("security", reviewer=_XAI)
        before = self.ledger_bytes()

        res2 = self._public_accept(ledger, self.reviews)
        self.assertEqual((res2.ok, res2.reason, res2.event_type), (False, "insufficient_high_risk_reviews", None))
        self.assertIsNone(res2.ledger_event)
        self.assertEqual(self.ledger_bytes(), before)

        pr_res = self._public_open_pr(ledger)
        self.assertEqual((pr_res.ok, pr_res.reason), (False, "missing_accept"))
        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"), pr_row)
        self.assertEqual(_gate_events(ledger, "impl-1"), {"accept": [], "pr_opened": [], "merge": []})
        self._assert_no_publish(self.calls)

    def test_p4_corrupt_ledger_does_not_burn_attempt(self) -> None:
        for role, reviewer in zip(ROLES, _REVIEWERS):
            self.add_review(role, reviewer=reviewer)

        failing = _FailOneRead(self.state, 1)
        before = self.ledger_bytes()
        res1 = self._public_accept(failing, self.reviews)
        self.assertEqual((res1.ok, res1.reason, res1.event_type), (False, "corrupt_ledger", None))
        self.assertIsNone(res1.ledger_event)
        self.assertEqual(self.ledger_bytes(), before)

        # Once reads succeed on the same attempt 1, acceptance succeeds.
        res2 = self._public_accept(Ledger(self.state), self.reviews, attempt=1, fence=1)
        self.assertEqual((res2.ok, res2.reason, res2.event_type), (True, None, "accept"))
        self.assertIsNotNone(res2.ledger_event)
        self.assertEqual((res2.ledger_event["attempt"], res2.ledger_event["fence"]), (1, 1))

    def test_c1_new_writer_attempt_accepted_after_missing_role_reject(self) -> None:
        self.add_review("blind_primary", reviewer=_ANTHROPIC)
        self.add_review("blind_secondary", reviewer=_GOOGLE)

        code1, row1 = self.accept_cli(self.runner, self.reviews)
        self.assertEqual((code1, row1["accepted"], row1["reason"]), (1, False, "insufficient_high_risk_reviews"), row1)

        runner2, calls2, attempt2_reviews, fence2 = self._start_attempt_two()
        code2, row2 = self.accept_cli(runner2, attempt2_reviews)
        self.assertEqual((code2, row2["accepted"], row2["reason"]), (0, True, None), row2)
        self.assertEqual((row2["ledger_event"]["attempt"], row2["ledger_event"]["fence"]), (2, fence2))

        pr_code, pr_row = self.open_pr_cli(runner2)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["tip_sha"]), (0, True, self.tip), pr_row)
        self.assertEqual(sum(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in calls2), 1)

    def test_c2_plan_build_failure_reject_is_permanent_and_new_attempt_accepted(self) -> None:
        for role, reviewer in zip(ROLES, _REVIEWERS):
            self.add_review(role, reviewer=reviewer)

        # Create an unrelated split plan and remove its split file to trigger a real plan-build failure.
        handover = json.loads(self.handover_file.read_text(encoding="utf-8"))
        handover.pop("owned_files")
        handover.update(
            item_ref="other",
            draft_split=[
                dict(id="part-a", type="diagnose", hard_deps=[], owned_files=[], data={}),
                dict(id="part-b", type="diagnose", hard_deps=["part-a"], owned_files=[], data={}),
            ],
        )
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "other")[0], 0)
        split = Path(cli._split_path("other", self.state))
        saved_split = split.read_bytes()
        split.unlink()

        ledger = Ledger(self.state)
        res1 = self._public_accept(ledger, self.reviews, attempt=1, fence=1)
        self.assertEqual((res1.ok, res1.reason, res1.event_type), (False, "insufficient_high_risk_reviews", "reject"))
        self.assertIsNotNone(res1.ledger_event)
        self.assertEqual((res1.ledger_event.get("attempt"), res1.ledger_event.get("fence")), (1, 1))

        # Restore the plan so plan-build succeeds, then retry the same burned attempt 1.
        split.write_bytes(saved_split)
        before = self.ledger_bytes()

        res2 = self._public_accept(ledger, self.reviews, attempt=1, fence=1)
        self.assertEqual((res2.ok, res2.reason, res2.event_type), (False, "insufficient_high_risk_reviews", None))
        self.assertIsNone(res2.ledger_event)
        self.assertEqual(self.ledger_bytes(), before)

        pr_code, pr_row = self.open_pr_cli(self.runner)
        self.assertEqual((pr_code, pr_row["opened"], pr_row["reason"]), (1, False, "missing_accept"), pr_row)
        self._assert_no_publish(self.calls)

        # A new writer attempt 2 with all three roles is accepted.
        runner2, calls2, attempt2_reviews, fence2 = self._start_attempt_two()
        code3, row3 = self.accept_cli(runner2, attempt2_reviews)
        self.assertEqual((code3, row3["accepted"], row3["reason"]), (0, True, None), row3)
        self.assertEqual((row3["ledger_event"]["attempt"], row3["ledger_event"]["fence"]), (2, fence2))
        pr_code2, pr_row2 = self.open_pr_cli(runner2)
        self.assertEqual((pr_code2, pr_row2["opened"], pr_row2["tip_sha"]), (0, True, self.tip), pr_row2)
        self.assertEqual(sum(cmd[:3] == ["gh", "pr", "create"] for cmd, _ in calls2), 1)


class RemoteRejectPermanenceTests(unittest.TestCase):
    NODE = "run-impl"
    REPO = "owner/demo-repo"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-s3-remote-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.info = _remote_repo(self.root)
        self.harness = _CloudReviewHarness(
            self.root / "env",
            push_url=self.info["bare_url"],
            reg_repo=self.info["reg_repo"],
        )
        self.ledger = Ledger(str(self.harness.env.state_dir))
        self.ledger.append({
            "type": "submit",
            "node": self.NODE,
            "node_type": "implement",
            "attempt": 1,
            "fence": 1,
            "status": "submitted",
            "state": "submitted",
            "sha": self.info["base"],
            "branch": self.info["branch"],
            "repo": self.REPO,
            "placement": "agy_cloud",
            "timestamp": 1.0,
        })
        self.body = self.root / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        self.gh: list[list[str]] = []

    def _ledger_bytes(self) -> bytes:
        path = Path(self.ledger.state_dir) / "ledger.jsonl"
        return path.read_bytes() if path.exists() else b""

    def _gh_runner(self, argv, *, cwd=None, env=None, timeout=None):
        if argv[0] != "gh":
            return accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
        self.gh.append(list(argv))
        url = f"https://github.com/{self.REPO}/pull/7"
        if argv[:3] == ["gh", "pr", "create"]:
            return accept.CommandResult(0, url + "\n", "")
        return accept.CommandResult(
            0,
            json.dumps(
                dict(
                    number=7,
                    url=url,
                    state="OPEN",
                    headRefName=self.info["branch"],
                    headRefOid=self.info["tip"],
                    baseRefName="main",
                    isCrossRepository=False,
                    headRepository=dict(name="demo-repo"),
                    headRepositoryOwner=dict(login="owner"),
                )
            ),
            "",
        )

    def _accept_remote(self):
        return exec_local.accept_remote_writer(
            state_dir=str(self.harness.env.state_dir),
            config_dir=str(self.harness.env.config_dir),
            repo_key=self.REPO,
            branch=self.info["branch"],
            expected_base=self.info["base"],
            tip_sha=self.info["tip"],
            allowed_files=["app.txt"],
            verify_commands=[_py("print('ok')")],
            timeout_s=30.0,
            ledger=self.ledger,
            node=self.NODE,
            decision_path=self.root / "decision.json",
        )

    def _open_remote_pr(self):
        return open_remote_pr(
            ledger=self.ledger,
            node=self.NODE,
            repo=self.REPO,
            branch=self.info["branch"],
            base_branch="main",
            base_sha=self.info["base"],
            tip_sha=self.info["tip"],
            title="t",
            body_file=self.body,
            push_url=self.info["bare_url"],
            runner=self._gh_runner,
        )

    def _append_remote_review(self, nid: str, role: str, reviewer, *, attempt: int = 1, fence: int = 1) -> None:
        model, family = reviewer
        self.ledger.append_many([
            {
                "type": "handover",
                "node": nid,
                "node_type": "review",
                "repo": self.REPO,
                "risk": "high",
                "graph": json.dumps({"item_ref": nid, "kind": "review", "review_role": role}),
            },
            {"type": "graph_accepted", "node": nid, "writer_node_id": self.NODE},
        ])
        path = Path(exec_local.verdict_path_for(self.ledger.state_dir, nid, nid, attempt))
        path.parent.mkdir(parents=True, exist_ok=True)
        verdict = {
            "repo": self.REPO,
            "base": self.info["base"],
            "tip": self.info["tip"],
            "diff_sha256": self.info["diff_sha"],
            "verdict": "approve",
        }
        path.write_text(json.dumps(verdict), encoding="utf-8")
        common = dict(
            node=nid,
            sample_ref=f"ctx_{nid}_{attempt}",
            attempt=attempt,
            fence=fence,
            repo=self.REPO,
            model=model,
            family=family,
        )
        self.ledger.append_many([
            {"type": "route", **common},
            {"type": "submit", "status": "submitted", "sha": self.info["base"], **common},
            {
                "type": "receipt",
                "status": "completed",
                "exit_code": 0,
                "node_type": "review",
                "report_path": os.path.relpath(path, self.ledger.state_dir),
                **common,
            },
        ])

    def test_p3_remote_resume_review_shortfall_reject_is_permanent(self) -> None:
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC, _GOOGLE])
        res1 = self._accept_remote()
        self.assertEqual((res1.accepted, res1.reason), (False, "insufficient_high_risk_reviews"), res1.decision)

        # Third family becomes available on the same head and attempt 1.
        self._append_remote_review("review-2", "security", _XAI)
        before = self._ledger_bytes()

        res2 = self._accept_remote()
        self.assertEqual((res2.accepted, res2.reason), (False, "insufficient_high_risk_reviews"), res2.decision)
        self.assertEqual(self._ledger_bytes(), before)

        pr = self._open_remote_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept_record"))
        self.assertEqual(_gate_events(self.ledger, self.NODE), {"accept": [], "pr_opened": [], "merge": []})
        self.assertEqual(self.gh, [])

    def test_p3_remote_resume_duplicate_reviewer_family_preserves_reason(self) -> None:
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC, _ANTHROPIC_2])
        res1 = self._accept_remote()
        self.assertEqual((res1.accepted, res1.reason), (False, "duplicate_reviewer_family"), res1.decision)

        # Add distinct third-family security review for the same attempt 1.
        self._append_remote_review("review-2", "security", _XAI)
        before = self._ledger_bytes()

        res2 = self._accept_remote()
        self.assertEqual((res2.accepted, res2.reason), (False, "duplicate_reviewer_family"), res2.decision)
        self.assertEqual(self._ledger_bytes(), before)

        pr = self._open_remote_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept_record"))
        self.assertEqual(self.gh, [])

    def test_c1_remote_new_writer_attempt_accepted_after_missing_role_reject(self) -> None:
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC, _GOOGLE])
        res1 = self._accept_remote()
        self.assertEqual((res1.accepted, res1.reason), (False, "insufficient_high_risk_reviews"), res1.decision)

        # New writer attempt 2 with all three roles passes remote accept and opens a PR.
        common = dict(
            node=self.NODE,
            sample_ref=f"ctx_{self.NODE}_2",
            attempt=2,
            fence=2,
            repo=self.REPO,
            model="gpt-5.4",
            family="openai",
        )
        self.ledger.append_many([
            {"type": "claim", "node": self.NODE, "attempt": 2, "fence": 2},
            {"type": "route", **common},
            {
                "type": "submit",
                "status": "submitted",
                "state": "submitted",
                "sha": self.info["base"],
                "branch": self.info["branch"],
                "node_type": "implement",
                **common,
            },
            {
                "type": "receipt",
                "status": "completed",
                "exit_code": 0,
                "node_type": "implement",
                "commit": self.info["tip"],
                **common,
            },
        ])
        self._append_remote_review("review-2", "security", _XAI, attempt=2, fence=2)

        res2 = self._accept_remote()
        self.assertEqual((res2.accepted, res2.reason), (True, "ok"), res2.decision)
        accepts = _gate_events(self.ledger, self.NODE)["accept"]
        self.assertEqual(len(accepts), 1)
        self.assertEqual((accepts[0]["attempt"], accepts[0]["fence"]), (2, 2))

        pr = self._open_remote_pr()
        self.assertTrue(pr.ok, pr)
        self.assertEqual(sum(cmd[:3] == ["gh", "pr", "create"] for cmd in self.gh), 1)


if __name__ == "__main__":
    unittest.main()
