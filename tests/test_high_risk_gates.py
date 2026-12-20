"""Regression floor for high-risk delivery with two blind reviews and one security review.

Every case runs at risk ``high`` against real on-disk ledgers and real git repositories created in a
``tempfile.TemporaryDirectory``. Only external agent subprocesses (Orca worker-start, the reviewer audit
entry), GitHub CLI calls and the remote merge suite are faked; the decision functions of accept,
exec_local, accept_decide and automerge always run for real.

Entry points exercised:
- local accept / open-pr: ``workro accept`` and ``workro open-pr`` (cli -> delivery -> accept.accept_worker_result
  and accept_decide.open_pr, with exec_local helpers);
- remote accept / open-pr: ``exec_local.accept_remote_writer`` and ``accept_decide.open_remote_pr``;
- auto-merge eligibility: ``automerge.merge_if_enabled`` and the driver wrapper ``plan_check.merge_and_record_ci``.

Each refused case pins the exact refusal reason the code returns today.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from typing import Any, Dict, List, Optional, Sequence

from tests.cli_harness import CliFlowMixin
from tests.test_accept_remote_guard import _ANTHROPIC, _GOOGLE, _OPENAI, _XAI, _high_risk_evidence, _py, _remote_repo
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_s9_stop_successor import CleanOrcaStop
from workro import accept as workro_accept
from workro import automerge, cli, exec_local, plan_check
from workro.accept_decide import open_remote_pr
from workro.ledger import Ledger

RISK = "high"
_ANTHROPIC_2 = ("claude-opus-4-6", "anthropic")


def _gate_events(ledger: Ledger, node: str) -> Dict[str, List[Dict[str, Any]]]:
    """Writer-side accept / pr_opened / merge rows for ``node`` (review accepts excluded)."""
    out: Dict[str, List[Dict[str, Any]]] = {"accept": [], "pr_opened": [], "merge": []}
    for ev in ledger.read_events():
        if ev.get("node") == node and ev.get("type") in out and ev.get("node_type") != "review":
            out[ev["type"]].append(ev)
    return out


class _HighRiskCliCase(CliFlowMixin, unittest.TestCase):
    """CliFlowMixin (TemporaryDirectory, real repo, real ledger, faked Orca/gh) with a risk-high handover."""

    REPO = "example/repo"

    def intake_high_risk(self, item_ref: str = "impl-1") -> None:
        handover = {
            "item_ref": item_ref, "repo": self.REPO, "acceptance": ["checks pass"], "data_level": "normal",
            "risk_tier": RISK, "handed_at": "2026-12-09T10:00:00Z", "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", item_ref)[0], 0)
        code, rows, _ = self.invoke("next")
        self.assertEqual((code, rows[0]["node"]), (0, item_ref))
        code, rows, err = self.route_node(item_ref)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["decision"]["family"], "openai")

    def dispatch_writer(self, runner) -> Path:
        code, rows, err = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, (rows, err))
        return Path(rows[0]["worktree_path"])

    def commit_writer(self, wt: Path, text: str) -> str:
        (wt / "src" / "app.py").write_text(text, encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "writer change")
        return self.git(wt, "rev-parse", "HEAD")

    def report_writer(self) -> None:
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        code, rows, err = self.invoke("report", "impl-1", "--file", str(self.report_file))
        self.assertEqual(code, 0, (rows, err))

    def seed_review(self, wt: Path, tip: str, node: str, reviewer, *, base: Optional[str] = None,
                    verdict_diff: Optional[str] = None, role="blind_primary", labelled=True):
        """CliFlowMixin.seed_trusted_review with a chosen (model, family) reviewer; fakes only the external audit entry.

        Returns the bound diff_sha256 on review accept, or the review intake refusal when ``verdict_diff`` forges the
        verdict's diff_sha256.
        """
        model, family = reviewer
        eff_base = base or self.base_sha
        diff_sha, diff_text, diff_err = workro_accept.compute_diff_sha256(wt, eff_base, tip)
        self.assertIsNone(diff_err)
        audit_doc = {
            "session": f"sess-{node}", "node": node, "repo": self.REPO, "base": eff_base, "tip": tip, "diff_sha256": diff_sha,
            "commands": [{"command": f"git diff {eff_base}..{tip}", "exit_code": 0, "stdout": diff_text}],
            "model_identity": {"requested": model, "served": model, "swapped": False},
        }
        ledger = Ledger(self.state)
        if labelled:
            graph = json.dumps(dict(item_ref=node, kind="review", review_role=role))
            ledger.append_many([
                dict(type="handover", node=node, node_type="review", repo=self.REPO, risk=RISK, graph=graph),
                dict(type="graph_accepted", node=node, writer_node_id="impl-1"),
            ])
        fields = dict(node=node, node_type="review", repo=self.REPO, attempt=1, fence=1, model=model, family=family)
        ledger.append_many([
            dict(fields, type="submit", status="submitted", sample_ref=f"sess-{node}", commit=tip),
            dict(fields, type="receipt", status="completed", exit_code=0, sample_ref=f"sess-{node}"),
        ])
        cap = workro_accept.capture_review_audit(
            ledger=ledger, node=node, session=f"sess-{node}", repo=self.REPO, base_sha=eff_base, tip_sha=tip,
            diff_sha256=diff_sha, audit_argv=["audit-entry", "--dump"],
            runner=lambda argv, cwd=None, env=None, timeout=None: workro_accept.CommandResult(0, json.dumps(audit_doc), ""),
        )
        self.assertTrue(cap.ok, cap)
        review_wt = self.root / f"review-wt-{node}"
        subprocess.run(
            ["git", "clone", "-q", "--no-local", "--no-hardlinks", str(wt), str(review_wt)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        self.git(review_wt, "checkout", "-q", "--detach", tip)
        (review_wt / "verdict.json").write_text(
            json.dumps({"repo": self.REPO, "base": eff_base, "tip": tip, "diff_sha256": verdict_diff or diff_sha, "verdict": "approve"}),
            encoding="utf-8",
        )
        acc = workro_accept.accept_worker_result(
            ledger=ledger, worker_path=review_wt, repo=self.REPO, base_sha=eff_base, owned_files=[], node=node,
            readonly=True, verdict_file="verdict.json", expected_tip=tip, node_type="review", attempt=1, fence=1,
        )
        if verdict_diff is not None:
            self.assertFalse(acc.ok, acc)
            return acc.reason
        self.assertTrue(acc.ok, acc)
        self.assertEqual(acc.ledger_event["family"], family)
        return diff_sha

    def accept_cli(self, runner, review_nodes: Sequence[str]):
        args: List[str] = []
        for rn in review_nodes:
            args += ["--review-node", rn]
        code, rows, _ = self.invoke("accept", "impl-1", *args, runner=runner)
        return code, rows[0]

    def open_pr_cli(self, runner):
        code, rows, _ = self.invoke("open-pr", "impl-1", "--branch", "feat/high-risk", "--title", "t", "--body", "b", runner=runner)
        return code, rows[0]

    def assert_gate_closed(self, runner, calls, *, accept_reason: str, pr_reason: str, review_nodes: Sequence[str] = ()) -> None:
        code, row = self.accept_cli(runner, review_nodes)
        self.assertEqual((code, row["accepted"], row["reason"]), (1, False, accept_reason), row)
        code, row = self.open_pr_cli(runner)
        self.assertEqual((code, row["opened"], row["reason"]), (1, False, pr_reason), row)
        gates = _gate_events(Ledger(self.state), "impl-1")
        self.assertEqual((gates["accept"], gates["pr_opened"], gates["merge"]), ([], [], []))
        self.assertFalse(any(c[:3] == ["gh", "pr", "create"] or (c[:1] == ["git"] and "push" in c) for c, _ in calls))


class LocalCliHighRiskGateTests(_HighRiskCliCase):
    """Cases 1-4 through ``workro accept`` / ``workro open-pr`` (local accept path, real git, real ledger)."""

    def _ready_writer(self):
        self.intake_high_risk()
        runner, calls = self.make_runner(pr_number=91)
        wt = self.dispatch_writer(runner)
        tip = self.commit_writer(wt, "def answer():\n    return 42\n")
        self.report_writer()
        return wt, tip, runner, calls

    def test_case1_single_non_writer_family_refused(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        self.assert_gate_closed(runner, calls, accept_reason="insufficient_high_risk_reviews",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic"])
        rejects = [e for e in Ledger(self.state).read_events() if e["type"] == "reject" and e.get("node") == "impl-1"]
        self.assertEqual([(e["reason"], e["risk"]) for e in rejects], [("insufficient_high_risk_reviews", RISK)])

    def test_case2_two_approvals_same_non_writer_family_refused(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-anthropic-2", _ANTHROPIC_2, role="blind_secondary")
        self.seed_review(wt, tip, "rev-google", _GOOGLE, role="security")
        self.assert_gate_closed(runner, calls, accept_reason="duplicate_reviewer_family",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-anthropic-2", "rev-google"])

    def test_case2b_second_approval_from_writer_family_refused(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-openai", _OPENAI, role="blind_secondary")
        self.seed_review(wt, tip, "rev-google", _GOOGLE, role="security")
        self.assert_gate_closed(runner, calls, accept_reason="same_family_reviewer",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-openai", "rev-google"])

    def test_case3_distinct_families_bound_to_different_tips_refused(self):
        self.intake_high_risk()
        runner, calls = self.make_runner(pr_number=91)
        wt = self.dispatch_writer(runner)
        tip1 = self.commit_writer(wt, "def answer():\n    return 42\n")
        self.seed_review(wt, tip1, "rev-anthropic", _ANTHROPIC)
        tip2 = self.commit_writer(wt, "def answer():\n    return 43\n")
        self.assertNotEqual(tip1, tip2)
        self.report_writer()
        self.seed_review(wt, tip2, "rev-xai", _XAI, role="blind_secondary")
        self.seed_review(wt, tip2, "rev-google", _GOOGLE, role="security")
        self.assert_gate_closed(runner, calls, accept_reason="stale_tip",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-xai", "rev-google"])

    def test_case3_distinct_families_bound_to_different_diff_sha256_refused(self):
        self.intake_high_risk()
        runner, calls = self.make_runner(pr_number=91)
        wt = self.dispatch_writer(runner)
        tip1 = self.commit_writer(wt, "def answer():\n    return 42\n")
        tip2 = self.commit_writer(wt, "def answer():\n    return 43\n")
        self.report_writer()
        # Same tip, but the anthropic review is bound to the tip1..tip2 diff instead of base..tip2.
        diff_other = self.seed_review(wt, tip2, "rev-anthropic", _ANTHROPIC, base=tip1)
        diff_writer = self.seed_review(wt, tip2, "rev-xai", _XAI, role="blind_secondary")
        self.seed_review(wt, tip2, "rev-google", _GOOGLE, role="security")
        self.assertNotEqual(diff_other, diff_writer)
        self.assert_gate_closed(runner, calls, accept_reason="base_mismatch",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-xai", "rev-google"])

    def test_case3_verdict_claiming_other_diff_sha256_on_same_tip_refused(self):
        wt, tip, runner, calls = self._ready_writer()
        intake_reason = self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC, verdict_diff="f" * 64)
        self.assertEqual(intake_reason, "diff_hash_mismatch")
        self.seed_review(wt, tip, "rev-xai", _XAI, role="blind_secondary")
        self.seed_review(wt, tip, "rev-google", _GOOGLE, role="security")
        self.assert_gate_closed(runner, calls, accept_reason="missing_reviewer_intake_proof",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-xai", "rev-google"])

    def test_case4_two_distinct_families_bound_to_same_revision_allowed(self):
        wt, tip, runner, calls = self._ready_writer()
        diff_a = self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        diff_x = self.seed_review(wt, tip, "rev-xai", _XAI, role="blind_secondary")
        self.assertEqual(diff_a, diff_x)
        self.assert_gate_closed(runner, calls, accept_reason="missing_security_review",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic", "rev-xai"])
        diff_g = self.seed_review(wt, tip, "rev-google", _GOOGLE, role="security")
        self.assertEqual(diff_a, diff_g)
        code, row = self.accept_cli(runner, ["rev-anthropic", "rev-xai", "rev-google"])
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)
        self.assertEqual(sorted(r["served_family"] for r in row["reviews"]), ["anthropic", "google", "xai"])
        acc = row["ledger_event"]
        self.assertEqual((acc["risk"], acc["family"], acc["commit"], acc["sha"], acc["diff_sha256"]),
                         (RISK, "openai", self.base_sha, tip, diff_a))
        code, row = self.open_pr_cli(runner)
        self.assertEqual((code, row["opened"], row["tip_sha"]), (0, True, tip), row)
        gates = _gate_events(Ledger(self.state), "impl-1")
        self.assertEqual((len(gates["accept"]), len(gates["pr_opened"]), gates["merge"]), (1, 1, []))
        self.assertEqual(sum(c[:3] == ["gh", "pr", "create"] for c, _ in calls), 1)

        # The accepted, PR-opened high-risk change is still never auto-merge eligible.
        policy = self.root / "automerge-policy.json"
        policy.write_text(json.dumps({"repos": {self.REPO: {"auto_merge": True}}}), encoding="utf-8")
        ledger = Ledger(self.state)
        reason = automerge.merge_if_enabled(
            str(policy), self.REPO, "main", "feat/high-risk", self.base_sha, tip, row["pr_number"], acc["risk"],
            "git", str(self.root / "no-such-remote.git"), dict(os.environ), lambda _tmp: ([], dict(os.environ), None), None,
            ledger=ledger, node="impl-1",
        )
        self.assertEqual(reason, "auto_merge_not_eligible:declared_risk")
        merges = _gate_events(ledger, "impl-1")["merge"]
        self.assertEqual([(m["status"], m["reason"], m["risk"]) for m in merges],
                         [("not_eligible", "auto_merge_not_eligible:declared_risk", RISK)])

    def test_unlabelled_explicit_review_id_cannot_supply_security(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-secondary", _GOOGLE, role="blind_secondary")
        self.seed_review(wt, tip, "rev-security", _XAI, labelled=False)
        self.assert_gate_closed(runner, calls, accept_reason="unlabelled_high_risk_review", pr_reason="missing_accept",
                                review_nodes=["rev-primary", "rev-secondary", "rev-security"])

    def test_discovered_reviews_need_security_for_this_revision(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-secondary", _GOOGLE, role="blind_secondary")
        self.assert_gate_closed(runner, calls, accept_reason="missing_security_review", pr_reason="missing_accept")
        self.seed_review(wt, tip, "rev-security", _XAI, role="security")
        code, row = self.accept_cli(runner, [])
        self.assertEqual((code, row["accepted"]), (0, True), row)
        self.assertCountEqual([r["served_family"] for r in row["reviews"]], ["anthropic", "google", "xai"])

    def test_pending_security_node_keeps_blind_approvals_and_writer(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-secondary", _GOOGLE, role="blind_secondary")
        ledger = Ledger(self.state)
        graph = json.dumps(dict(item_ref="rev-security", kind="review", review_role="security"))
        ledger.append_many([
            dict(type="handover", node="rev-security", node_type="review", repo=self.REPO, risk=RISK, graph=graph),
            dict(type="graph_accepted", node="rev-security", writer_node_id="impl-1"),
        ])
        before = ledger.read_events()
        self.assert_gate_closed(runner, calls, accept_reason="missing_security_review", pr_reason="missing_accept",
                                review_nodes=["rev-primary", "rev-secondary", "rev-security"])
        self.assertEqual(ledger.read_events(), before)

    def test_three_distinct_families_cannot_repeat_a_blind_role(self):
        wt, tip, runner, calls = self._ready_writer()
        self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-duplicate", _GOOGLE)
        self.seed_review(wt, tip, "rev-security", _XAI, role="security")
        self.assert_gate_closed(runner, calls, accept_reason="duplicate_high_risk_review_role", pr_reason="missing_accept",
                                review_nodes=["rev-primary", "rev-duplicate", "rev-security"])

    def test_security_revocation_recheck_rejects_writer_and_blocks_open_pr(self):
        wt, tip, runner, calls = self._ready_writer()
        diff_sha = self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-secondary", _XAI, role="blind_secondary")
        ledger = Ledger(self.state)
        ledger.append(dict(type="claim", node="rev-security", node_type="review", attempt=1, fence=1,
                           status="claimed", timestamp=10.0))
        self.seed_review(wt, tip, "rev-security", _GOOGLE, role="security")
        events = ledger.read_events()
        for ev in events:
            if ev.get("node") == "rev-security" and ev.get("type") == "submit":
                ev.update(state="submitted", placement="local", graph="rev-security", feature="rev-security",
                          sha=self.base_sha, agent="agy", effort="high", account="acct-g1", timestamp=10.1)
            elif ev.get("node") == "rev-security" and ev.get("type") == "receipt":
                ev.update(state="completed", placement="local", graph="rev-security", feature="rev-security",
                          sha=self.base_sha, agent="agy", effort="high", account="acct-g1", timestamp=10.2)
        Path(ledger.path).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

        code, row = self.accept_cli(runner, ["rev-primary", "rev-secondary", "rev-security"])
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)

        reject_verdict = Path(self.state) / "security-reject.json"
        reject_verdict.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip,
            "diff_sha256": diff_sha, "verdict": "reject: security finding",
        }), encoding="utf-8")
        code, rows, err = self.invoke("accept", "rev-security", "--verdict-file", str(reject_verdict), runner=runner)
        self.assertEqual((code, rows[0]["accepted"], rows[0]["reason"]), (1, False, "review_verdict_rejected"), (rows, err))
        self.assertTrue(any(
            e.get("type") == "reject" and e.get("node") == "rev-security" and e.get("reason") == "review_verdict_rejected"
            for e in ledger.read_events()
        ))

        code, row = self.accept_cli(runner, ["rev-primary", "rev-secondary", "rev-security"])
        self.assertEqual((code, row["accepted"]), (1, False), row)
        self.assertEqual(row["event_type"], "reject", row)
        writer_decisions = [
            e for e in ledger.read_events()
            if e.get("node") == "impl-1" and e.get("type") in ("accept", "reject") and e.get("node_type") != "review"
        ]
        self.assertEqual(writer_decisions[-1]["type"], "reject", writer_decisions)

        code, row = self.open_pr_cli(runner)
        self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"), row)
        self.assertEqual(_gate_events(ledger, "impl-1")["pr_opened"], [])
        self.assertFalse(any(c[:3] == ["gh", "pr", "create"] or (c[:1] == ["git"] and "push" in c) for c, _ in calls))

    def test_missing_security_recheck_after_writer_accept_records_reject_and_blocks_open_pr(self):
        wt, tip, runner, calls = self._ready_writer()
        diff_sha = self.seed_review(wt, tip, "rev-primary", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-secondary", _XAI, role="blind_secondary")
        ledger = Ledger(self.state)
        ledger.append(dict(type="claim", node="rev-security", node_type="review", attempt=1, fence=1,
                           status="claimed", timestamp=10.0))
        self.seed_review(wt, tip, "rev-security", _GOOGLE, role="security")
        events = ledger.read_events()
        for ev in events:
            if ev.get("node") == "rev-security" and ev.get("type") == "submit":
                ev.update(state="submitted", placement="local", graph="rev-security", feature="rev-security",
                          sha=self.base_sha, agent="agy", effort="high", account="acct-g1", timestamp=10.1)
            elif ev.get("node") == "rev-security" and ev.get("type") == "receipt":
                ev.update(state="completed", placement="local", graph="rev-security", feature="rev-security",
                          sha=self.base_sha, agent="agy", effort="high", account="acct-g1", timestamp=10.2)
        Path(ledger.path).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

        code, row = self.accept_cli(runner, ["rev-primary", "rev-secondary", "rev-security"])
        self.assertEqual((code, row["accepted"], row["reason"]), (0, True, None), row)

        reject_verdict = Path(self.state) / "security-reject-two.json"
        reject_verdict.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip,
            "diff_sha256": diff_sha, "verdict": "reject: security finding",
        }), encoding="utf-8")
        code, rows, err = self.invoke("accept", "rev-security", "--verdict-file", str(reject_verdict), runner=runner)
        self.assertEqual((code, rows[0]["accepted"], rows[0]["reason"]), (1, False, "review_verdict_rejected"), (rows, err))

        code, row = self.accept_cli(runner, ["rev-primary", "rev-secondary"])
        self.assertEqual((code, row["accepted"], row["reason"], row["event_type"]),
                         (1, False, "missing_security_review", "reject"), row)
        writer_decisions = [
            e for e in ledger.read_events()
            if e.get("node") == "impl-1" and e.get("type") in ("accept", "reject") and e.get("node_type") != "review"
        ]
        self.assertEqual((writer_decisions[-1]["type"], writer_decisions[-1]["reason"]),
                         ("reject", "missing_security_review"), writer_decisions)

        code, row = self.open_pr_cli(runner)
        self.assertEqual((code, row["opened"], row["reason"]), (1, False, "missing_accept"), row)
        self.assertEqual(_gate_events(ledger, "impl-1")["pr_opened"], [])
        self.assertFalse(any(c[:3] == ["gh", "pr", "create"] or (c[:1] == ["git"] and "push" in c) for c, _ in calls))


class BoundaryFloorHighRiskTests(_HighRiskCliCase):
    """Case 5: today's boundary states leave the high-risk gate closed (no accept, no PR, no merge)."""

    def test_unknown_submitted_keeps_gate_closed(self):
        self.intake_high_risk()
        runner, calls = self.make_runner(
            worker_start_exc=subprocess.TimeoutExpired(cmd=["orca", "orchestration", "worker-start"], timeout=5))
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 1, rows)
        self.assertTrue(any(e["type"] == "unknown_submitted" and e.get("node") == "impl-1" for e in Ledger(self.state).read_events()))
        before = self.ledger_bytes()
        self.assert_gate_closed(runner, calls, accept_reason="unknown_submitted", pr_reason="unknown_submitted")
        self.assertEqual(self.ledger_bytes(), before)

    def test_workro_inflight_cap_refusal_keeps_gate_closed(self):
        from datetime import datetime, timezone

        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text(encoding="utf-8"))
        limits["max_inflight_dispatches"] = 1
        limits_path.write_text(json.dumps(limits), encoding="utf-8")
        self.intake_high_risk()
        # One unrelated dispatch already in flight fills the single Workro-wide slot.
        Ledger(self.state).append({
            "type": "submit", "node": "other", "status": "submitted", "state": "submitted", "lane": "local_orca_worker",
            "placement": "local", "attempt": 1, "timestamp": datetime.now(timezone.utc).timestamp(),
        })
        runner, calls = self.make_runner()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "workro_inflight_cap"))
        self.assertEqual(calls, [])
        self.assert_gate_closed(runner, calls, accept_reason="missing_submit", pr_reason="missing_accept")

    def test_operator_stopped_release_verify_stopped_keeps_gate_closed(self):
        self.intake_high_risk()
        runner, calls = self.make_runner()
        wt = self.dispatch_writer(runner)
        tip = self.commit_writer(wt, "def answer():\n    return 42\n")
        # All three reviews exist for the tip, yet the stopped dispatch must not reach accept.
        self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        self.seed_review(wt, tip, "rev-xai", _XAI, role="blind_secondary")
        self.seed_review(wt, tip, "rev-google", _GOOGLE, role="security")
        show_doc = {"ok": True, "result": {"dispatchId": self.DISPATCH_ID, "state": "stopped", "stage": "process_stopped",
                                           "liveness": "exited", "terminalState": "released", "waitingOnHuman": "unknown"}}
        clean = CleanOrcaStop()
        code, rows, err = self.invoke(
            "release", "impl-1", "--reason", "operator stopped worker", "--verify-stopped",
            runner=lambda argv, **kw: clean.reply(argv) or exec_local.CommandResult(0, json.dumps(show_doc), ""),
        )
        self.assertEqual((code, rows[0]["released"], rows[0]["reason"]), (0, True, "operator_stopped"), err)
        self.assert_gate_closed(runner, calls, accept_reason="receipt_failed", pr_reason="missing_accept",
                                review_nodes=["rev-anthropic", "rev-xai", "rev-google"])


class CliMergePathTests(_HighRiskCliCase):
    """No CLI command merges, and the CLI delivery path requires acceptance of all three roles."""

    def test_cli_exposes_no_merge_command(self):
        sub = next(a for a in cli._build_parser()._actions if getattr(a, "choices", None) and "accept" in a.choices)
        self.assertEqual([name for name in sub.choices if "merge" in name], [])
        for argv in (["merge", "impl-1"], ["auto-merge", "impl-1"], ["open-pr", "impl-1", "--merge"]):
            with self.subTest(argv=argv):
                before = self.ledger_bytes()
                code, _rows, _err = self.invoke(*argv)
                self.assertNotEqual(code, 0)
                self.assertEqual(self.ledger_bytes(), before)

    def test_open_pr_without_two_family_accept_never_pushes_or_merges(self):
        self.intake_high_risk()
        runner, calls = self.make_runner()
        wt = self.dispatch_writer(runner)
        tip = self.commit_writer(wt, "def answer():\n    return 42\n")
        self.report_writer()
        self.seed_review(wt, tip, "rev-anthropic", _ANTHROPIC)
        # No accept attempted at all, then a refused one-family accept: open-pr refuses both times.
        code, row = self.open_pr_cli(runner)
        self.assertEqual((code, row["reason"]), (1, "missing_accept"))
        self.assert_gate_closed(runner, calls, accept_reason="insufficient_high_risk_reviews",
                                pr_reason="missing_accept", review_nodes=["rev-anthropic"])


class RemoteHighRiskGateTests(unittest.TestCase):
    """Cases 1-4 through exec_local.accept_remote_writer and accept_decide.open_remote_pr (real bare remote)."""

    NODE = "run-impl"
    REPO = "owner/demo-repo"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-hrg-remote-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.info = _remote_repo(self.root)
        self.harness = _CloudReviewHarness(self.root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"])
        self.ledger = Ledger(str(self.harness.env.state_dir))
        self.ledger.append({"type": "submit", "node": self.NODE, "node_type": "implement", "attempt": 1, "fence": 1,
                            "status": "submitted", "state": "submitted", "sha": self.info["base"], "branch": self.info["branch"],
                            "repo": self.REPO, "placement": "agy_cloud", "timestamp": 1.0})
        self.body = self.root / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        self.gh: List[List[str]] = []

    def _gh_runner(self, argv, *, cwd=None, env=None, timeout=None):
        if argv[0] != "gh":
            return workro_accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
        self.gh.append(list(argv))
        url = f"https://github.com/{self.REPO}/pull/7"
        if argv[:3] == ["gh", "pr", "create"]:
            return workro_accept.CommandResult(0, url + "\n", "")
        return workro_accept.CommandResult(0, json.dumps(dict(
            number=7, url=url, state="OPEN", headRefName=self.info["branch"], headRefOid=self.info["tip"], baseRefName="main",
            isCrossRepository=False, headRepository=dict(name="demo-repo"), headRepositoryOwner=dict(login="owner"))), "")

    def _accept(self):
        return exec_local.accept_remote_writer(
            state_dir=str(self.harness.env.state_dir), config_dir=str(self.harness.env.config_dir), repo_key=self.REPO,
            branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"], allowed_files=["app.txt"],
            verify_commands=[_py("print('ok')")], timeout_s=30.0, ledger=self.ledger, node=self.NODE,
            decision_path=self.root / "decision.json",
        )

    def _open_pr(self):
        return open_remote_pr(
            ledger=self.ledger, node=self.NODE, repo=self.REPO, branch=self.info["branch"], base_branch="main",
            base_sha=self.info["base"], tip_sha=self.info["tip"], title="t", body_file=self.body,
            push_url=self.info["bare_url"], runner=self._gh_runner,
        )

    def _assert_refused(self, models, reason: str, **options) -> None:
        _high_risk_evidence(self.ledger, self.NODE, self.info, models, **options)
        res = self._accept()
        self.assertEqual((res.accepted, res.reason), (False, reason), res.decision)
        pr = self._open_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_accept_record"))
        gates = _gate_events(self.ledger, self.NODE)
        self.assertEqual((gates["accept"], gates["pr_opened"], gates["merge"]), ([], [], []))
        self.assertEqual(self.gh, [])
        self.assertEqual(self.ledger.read_events()[-1]["reason"], f"remote_accept_{reason}")

    def test_case1_single_non_writer_family_refused(self):
        self._assert_refused([_ANTHROPIC], "insufficient_high_risk_reviews")

    def test_case2_two_approvals_same_non_writer_family_refused(self):
        self._assert_refused([_ANTHROPIC, _ANTHROPIC_2, _XAI], "duplicate_reviewer_family")

    def test_case3_distinct_families_bound_to_different_tip_refused(self):
        self._assert_refused([_ANTHROPIC, _GOOGLE, _XAI], "insufficient_high_risk_reviews", override_index=1,
                             verdict_override={"tip": "f" * 40})

    def test_case3_distinct_families_bound_to_different_diff_sha256_refused(self):
        self._assert_refused([_ANTHROPIC, _GOOGLE, _XAI], "insufficient_high_risk_reviews", override_index=1,
                             verdict_override={"diff_sha256": "f" * 64})

    def test_security_from_an_earlier_writer_is_refused(self):
        self._assert_refused([_ANTHROPIC, _XAI, _GOOGLE], "duplicate_reviewer_family", prior_writer=_GOOGLE)

    def test_normal_review_from_an_earlier_writer_is_refused(self):
        self._assert_refused([_GOOGLE], "duplicate_reviewer_family", risk="normal", prior_writer=_GOOGLE)

    def test_case4_two_distinct_families_bound_to_same_revision_allowed(self):
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC, _GOOGLE])
        result = self._accept()
        self.assertEqual((result.accepted, result.reason), (False, "missing_security_review"))
        self.assertEqual(self._open_pr().reason, "missing_accept_record")
        self.assertEqual(self.gh, [])
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_XAI], start_index=2)
        res = self._accept()
        self.assertTrue(res.accepted, res.decision)
        acc = _gate_events(self.ledger, self.NODE)["accept"]
        self.assertEqual(len(acc), 1)
        self.assertEqual((acc[0]["commit"], acc[0]["sha"], acc[0]["diff_sha256"]), (self.info["base"], self.info["tip"], self.info["diff_sha"]))
        self.assertEqual((acc[0]["review_nodes"], acc[0]["review_families"]),
                         (["review-0", "review-1", "review-2"], ["anthropic", "google", "xai"]))
        pr = self._open_pr()
        self.assertTrue(pr.ok, pr)
        self.assertEqual(sum(c[:3] == ["gh", "pr", "create"] for c in self.gh), 1)
        self.assertEqual(len(_gate_events(self.ledger, self.NODE)["pr_opened"]), 1)

    def test_open_remote_pr_rechecks_two_families_even_with_recorded_accept(self):
        # Even two bound approvals and an existing remote accept cannot reach PR creation without security.
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_ANTHROPIC])
        ok = workro_accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"],
                                            diff_sha256=self.info["diff_sha"], changed_files=1)
        self.assertIsNotNone(workro_accept.record_remote_accept_decision(
            self.ledger, node=self.NODE, repo=self.REPO, attempt=1, fence=1, result=ok, timestamp=2.0))
        pr = self._open_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "insufficient_high_risk_reviews"))
        _high_risk_evidence(self.ledger, self.NODE, self.info, [_GOOGLE], start_index=1)
        pr = self._open_pr()
        self.assertEqual((pr.ok, pr.reason), (False, "missing_security_review"))
        self.assertEqual(self.gh, [])
        self.assertEqual(_gate_events(self.ledger, self.NODE)["pr_opened"], [])


class AutoMergeHighRiskTests(unittest.TestCase):
    """A risk-high change is never auto-merge eligible, even for an otherwise eligible docs-only diff."""

    REPO = "owner/repo"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-hrg-merge-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.remote = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.ledger = Ledger(str(self.root / "state"))
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("init", "-q", "-b", "main", str(self.repo))
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "note.md").write_text("base\n", encoding="utf-8")
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-q", "-m", "base", cwd=self.repo)
        self.base = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-q", str(self.remote), "main", cwd=self.repo)
        self.git("checkout", "-q", "-b", "feature", cwd=self.repo)
        (self.repo / "docs" / "note.md").write_text("changed\n", encoding="utf-8")
        self.git("commit", "-q", "-am", "docs only", cwd=self.repo)
        self.tip = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-q", str(self.remote), "feature", cwd=self.repo)
        self.config = self.root / "accept-policy.json"
        self.config.write_text(json.dumps({"repos": {self.REPO: {"auto_merge": True}}}), encoding="utf-8")
        # Fake only the remote (networked) merge suite; it refuses, so nothing ever reaches gh.
        self.suite_calls: List[str] = []
        orig = automerge.remote_suite
        automerge.remote_suite = SimpleNamespace(run_remote_suite=self._refusing_suite)
        self.addCleanup(setattr, automerge, "remote_suite", orig)
        self.env = dict(os.environ, PATH=str(self.root / "no-tools"))

    def _refusing_suite(self, tree_sha, **_kw):
        self.suite_calls.append(tree_sha)
        return ("refused", None, "", "suite_refused")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args], cwd=cwd,
                              check=True, text=True, capture_output=True).stdout.strip()

    def _merge(self, risk):
        return automerge.merge_if_enabled(
            str(self.config), self.REPO, "main", "feature", self.base, self.tip, 42, risk, "git", str(self.remote),
            self.env, lambda _tmp: ([], dict(os.environ), None), None, ledger=self.ledger, node="n-hi",
        )

    def test_risk_high_not_auto_merge_eligible(self):
        self.assertEqual(self._merge(RISK), "auto_merge_not_eligible:declared_risk")
        self.assertEqual(self.suite_calls, [])
        merges = [e for e in self.ledger.read_events() if e["type"] == "merge"]
        self.assertEqual([(m["status"], m["reason"], m["risk"]) for m in merges],
                         [("not_eligible", "auto_merge_not_eligible:declared_risk", RISK)])
        # Contrast: the same docs-only revision at risk "small" passes the risk gate and reaches the suite.
        self.assertEqual(self._merge("small"), "auto_merge_suite_unavailable")
        self.assertEqual(len(self.suite_calls), 1)
        self.assertFalse(any(m["status"] == "merged" for m in self.ledger.read_events() if m["type"] == "merge"))

    def test_driver_merge_wrapper_refuses_risk_high(self):
        reason = plan_check.merge_and_record_ci(
            automerge, str(self.config), self.REPO, "main", "feature", self.base, self.tip,
            f"https://github.com/{self.REPO}/pull/42", 42, RISK, "git", str(self.remote), self.env,
            lambda _tmp: ([], dict(os.environ), None), None, ledger=self.ledger, node="n-hi", on_ci_complete=lambda _r: None,
        )
        self.assertEqual(reason, "auto_merge_not_eligible:declared_risk")
        self.assertEqual(self.suite_calls, [])
        self.assertFalse(any(e["type"] == "merge" and e["status"] == "merged" for e in self.ledger.read_events()))


if __name__ == "__main__":
    unittest.main()
