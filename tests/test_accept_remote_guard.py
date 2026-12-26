"""Accept guard for non-local (remote) writer lanes, run on the #111 scratch snapshot (offline)."""

from __future__ import annotations

from contextlib import nullcontext, redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List
from unittest import mock

from workro import accept, accept_policy, cli, exec_local, ship
from workro.accept import accept_worker_result
from workro.ledger import Ledger, validate_event
from tests.test_accept import (
    BASE_SHA,
    FIXTURES_DIR,
    REPO_NAME,
    FakeRunner,
    _capture_and_accept_review,
    _create_stub_worktree,
)
from tests.test_review_cloud_branch import _CloudReviewHarness, _run_git

LOCAL_GOLDEN = Path(__file__).resolve().parent / "fixtures" / "accept_local_decisions.json"
MARKER = "WORKRO_ACCEPT_GUARD_MARKER"
PY = sys.executable
# Fallback without rerun reuse: every rerun re-verifies, then refuses a second accept or PR.
REUSE_REASON = "already_accepted"
PR_RERUN_REASON = "pr_already_opened"


def _remote_repo(root: Path, *, extra_tip_files: Dict[str, str] = None, rebased: bool = False, rename_to: str = None) -> Dict[str, Any]:
    """Bare remote with main at base and a writer branch; rebased=True puts the branch on a side root."""
    home = root / "git-home"
    home.mkdir(parents=True, exist_ok=True)
    seed = root / "seed"
    seed.mkdir()
    _run_git(seed, home, "init", "-q")
    (seed / "app.txt").write_text("base\n", encoding="utf-8")
    _run_git(seed, home, "add", "app.txt")
    _run_git(seed, home, "commit", "-q", "-m", "base")
    base = _run_git(seed, home, "rev-parse", "HEAD")
    bare = root / "remote.git"
    bare.mkdir()
    _run_git(bare, home, "init", "--bare", "-q")
    _run_git(seed, home, "push", "-q", str(bare), "HEAD:refs/heads/main")
    branch = "workro/impl-cloud-1"
    if rebased:
        (seed / "app.txt").write_text("upstream moved\n", encoding="utf-8")
        _run_git(seed, home, "commit", "-q", "-am", "upstream")
        _run_git(seed, home, "checkout", "-q", "--orphan", branch)
        _run_git(seed, home, "rm", "-q", "-rf", "--cached", ".")
    else:
        _run_git(seed, home, "checkout", "-q", "-b", branch, base)
    if rename_to:  # pure rename, 100% similar: rename detection would hide the deleted path
        _run_git(seed, home, "mv", "app.txt", rename_to)
    else:
        (seed / "app.txt").write_text("cloud tip\n", encoding="utf-8")
    for rel, content in (extra_tip_files or {}).items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(content, encoding="utf-8")
    _run_git(seed, home, "add", "-A")
    _run_git(seed, home, "commit", "-q", "-m", "tip")
    tip = _run_git(seed, home, "rev-parse", "HEAD")
    _run_git(seed, home, "push", "-q", str(bare), f"HEAD:refs/heads/{branch}")
    reg = root / "registered-repo"
    reg.mkdir()
    _run_git(reg, home, "init", "-q")
    _run_git(reg, home, "fetch", "-q", "--no-tags", str(bare), "refs/heads/main:refs/heads/main")
    _run_git(reg, home, "checkout", "-q", "main")
    diff_sha = None if rebased else accept.compute_diff_sha256(seed, base, tip)[0]
    return {"bare_url": f"file://{bare}", "reg_repo": reg, "base": base, "tip": tip, "branch": branch, "diff_sha": diff_sha}


def _py(code: str) -> List[str]:
    return [PY, "-c", code]


def _high_risk_evidence(ledger, writer, info, models, *, verdict_override=None, unrelated=False, secondary_role="blind_secondary",
                        risk="high", review_diff=None, dispatch_overrides=None, repo="owner/demo-repo"):
    writer_model = "gpt-5.4"
    ledger.append_many([
        {"type": "handover", "node": writer, "node_type": "implement", "repo": repo, "risk": risk,
         "graph": json.dumps({"item_ref": writer, "kind": "implement", "source": {"plan_sha256": "a" * 64, "approval": "approval-1"}})},
        {"type": "graph_accepted", "node": writer},
    ])
    def complete(nid, model, family, **receipt_fields):
        common = dict(node=nid, sample_ref=f"ctx_{nid}", attempt=1, fence=1, repo=repo, model=model, family=family)
        rows = [{"type": "route", **common}, {"type": "submit", "status": "submitted", "sha": info["base"], **common},
                {"type": "receipt", "status": "completed", "exit_code": 0, **common, **receipt_fields}]
        overrides = (dispatch_overrides or {}).get(nid, {})
        for row in rows:
            row.update(overrides.get(row["type"], {}))
        ledger.append_many([{k: v for k, v in row.items() if v is not None} for row in rows])
    if any(ev.get("type") == "submit" and ev.get("node") == writer for ev in ledger.read_events()):
        ledger.append({"type": "claim", "node": writer, "attempt": 1, "fence": 1})
    complete(writer, writer_model, "openai", node_type="implement", commit=info["tip"])
    for i, (model, family) in enumerate(models):
        nid = f"review-{i}"
        role = "security" if i == 2 else secondary_role if i else "blind_primary"
        ledger.append_many([
            {"type": "handover", "node": nid, "node_type": "review", "repo": repo, "risk": risk,
             "graph": json.dumps({"item_ref": nid, "kind": "review", "review_role": role})},
            {"type": "graph_accepted", "node": nid, "writer_node_id": "unrelated-writer" if unrelated and i else writer},
        ])
        path = Path(exec_local.verdict_path_for(ledger.state_dir, nid, nid, 1))
        path.parent.mkdir(parents=True, exist_ok=True)
        verdict = {"repo": repo, "base": info["base"], "tip": info["tip"], "diff_sha256": review_diff or info["diff_sha"], "verdict": "approve"}
        if i == len(models) - 1 and verdict_override:
            verdict.update(verdict_override)
        path.write_text(json.dumps(verdict))
        complete(nid, model, family, node_type="review", report_path=os.path.relpath(path, ledger.state_dir))


_ANTHROPIC = ("claude-sonnet-4-6", "anthropic")
_GOOGLE = ("gemini-3", "google")
_OPENAI = ("gpt-5.4", "openai")
_XAI = ("grok-4", "xai")
_REVIEWERS = (_ANTHROPIC, _GOOGLE, _XAI)
_SHARED_REVIEWERS = (_ANTHROPIC, _GOOGLE, ("claude-opus-4-6", "anthropic"))
_REVIEW_NODES = ["review-0", "review-1", "review-2"]
_REJECT = {"verdict": "reject"}
_HIGH_RISK_CASES = (
    ("one", [_ANTHROPIC], {}, "insufficient_high_risk_reviews"),
    ("two", [_ANTHROPIC, _GOOGLE], {}, "insufficient_high_risk_reviews"),
    ("shared", _SHARED_REVIEWERS, {}, None),
    ("duplicate", [_ANTHROPIC, ("claude-opus-4-6", "anthropic"), _GOOGLE], {}, "duplicate_reviewer_family"),
    ("writer", [_ANTHROPIC, _GOOGLE, _OPENAI], {}, "duplicate_reviewer_family"),
    ("spoofed", [_ANTHROPIC, _XAI, ("claude-opus-4-6", "google")], {}, "insufficient_high_risk_reviews"),
    ("unknown", [_ANTHROPIC, _XAI, ("unmapped-model", "google")], {}, "insufficient_high_risk_reviews"),
    ("unrelated", _REVIEWERS, {"unrelated": True}, "insufficient_high_risk_reviews"),
    ("security", _REVIEWERS, {"secondary_role": "security"}, "insufficient_high_risk_reviews"),
    ("unknown-role", _SHARED_REVIEWERS, {"secondary_role": "unknown"}, "insufficient_high_risk_reviews"),
    ("repo", _REVIEWERS, {"verdict_override": {"repo": "other/repo"}}, "insufficient_high_risk_reviews"),
    ("base", _REVIEWERS, {"verdict_override": {"base": "f" * 40}}, "insufficient_high_risk_reviews"),
    ("tip", _REVIEWERS, {"verdict_override": {"tip": "f" * 40}}, "insufficient_high_risk_reviews"),
    ("diff", _REVIEWERS, {"verdict_override": {"diff_sha256": "f" * 64}}, "insufficient_high_risk_reviews"),
    ("reject", _REVIEWERS, {"verdict_override": {"verdict": "reject"}}, "insufficient_high_risk_reviews"),
    ("distinct", _REVIEWERS, {}, None),
)
# Below tier high: (case, tier, reviews, options, reason)
_ORDINARY_CASES = (
    ("normal-none", "normal", [], {}, "missing_passing_review"),
    ("normal-same-family", "normal", [_OPENAI], {}, "missing_passing_review"),
    ("normal-unknown-family", "normal", [("unmapped-model", "google")], {}, "missing_passing_review"),
    ("normal-old-tip", "normal", [_ANTHROPIC], {"verdict_override": {"tip": "f" * 40}}, "missing_passing_review"),
    ("normal-reject", "normal", [_ANTHROPIC], {"verdict_override": _REJECT}, "review_not_passing"),
    ("normal-pass-and-reject", "normal", [_ANTHROPIC, _GOOGLE], {"verdict_override": _REJECT}, "review_not_passing"),
    ("normal-pass-and-old-reject", "normal", [_ANTHROPIC, _GOOGLE],
     {"verdict_override": {**_REJECT, "tip": "f" * 40}}, None),
    ("normal-pass", "normal", [_ANTHROPIC], {}, None),
    ("small-none", "small", [], {}, None),
    ("small-reject", "small", [_ANTHROPIC], {"verdict_override": _REJECT}, "review_not_passing"),
    ("small-pass", "small", [_ANTHROPIC], {}, None),
    ("small-other-diff", "small", [_ANTHROPIC], {"review_diff": "f" * 64}, "diff_sha_mismatch"),
)


def _passing_review(ledger, writer, info, **options):
    """Give a writer of tier normal one bound passing review of another family."""
    _high_risk_evidence(ledger, writer, info, [_ANTHROPIC], risk="normal", **options)


def _route_writer_retry(ledger, writer, model, family):
    scheduler = cli._scheduler_for(ledger.read_events(), ledger)
    claim = scheduler.claim(writer, now=10)
    route = dict(type="route", node=writer, attempt=claim["attempt"], fence=claim["fence"],
                 repo="owner/demo-repo", model=model, family=family)
    ledger.append(route)
    return route


class RemoteAcceptGuardTests(unittest.TestCase):
    def _setup(self, *, extra_tip_files=None, rebased=False, rename_to=None, submit_ids=True):
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-rguard-")))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        info = _remote_repo(root, extra_tip_files=extra_tip_files, rebased=rebased, rename_to=rename_to)
        h = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
        ledger = Ledger(str(h.env.state_dir))
        ledger.append({"type": "submit", "node": "run-impl", "node_type": "implement", **({"attempt": 1, "fence": 1} if submit_ids else {}),
                       "status": "submitted", "state": "submitted", "sha": info["base"], "branch": info["branch"],
                       "repo": "owner/demo-repo", "placement": "agy_cloud", "timestamp": 1.0})
        return root, info, h, ledger

    def _reviewed_setup(self, *, submit_ids=True, **repo):
        root, info, h, ledger = self._setup(submit_ids=submit_ids, **repo)
        _passing_review(ledger, "run-impl", info, dispatch_overrides=None if submit_ids else {
            "run-impl": {"submit": {"attempt": None, "fence": None}}})
        return root, info, h, ledger

    def _call(self, root, info, h, ledger, *, allowed=("app.txt",), verify=None, timeout_s=30.0, override_expected_base=None,
              override_tip=None, decision_path="default", runner=None):
        return exec_local.accept_remote_writer(
            state_dir=str(h.env.state_dir), config_dir=str(h.env.config_dir), repo_key="owner/demo-repo",
            branch=info["branch"], expected_base=override_expected_base or info["base"], tip_sha=override_tip or info["tip"],
            allowed_files=list(allowed) if isinstance(allowed, tuple) else allowed,
            verify_commands=verify if verify is not None else [_py("print('ok')")], timeout_s=timeout_s,
            ledger=ledger, node="run-impl", runner=runner,
            decision_path=root / "decision.json" if decision_path == "default" else decision_path)

    def _run_guard(self, *, extra_tip_files=None, rebased=False, rename_to=None, **kw):
        root, info, h, ledger = self._reviewed_setup(extra_tip_files=extra_tip_files, rebased=rebased, rename_to=rename_to)
        res = self._call(root, info, h, ledger, **kw)
        self.assertEqual(json.loads((root / "decision.json").read_text(encoding="utf-8")), res.decision)
        scratch_loc = exec_local._review_scratch_parent(str(h.env.state_dir))
        leftovers = [] if scratch_loc is None or not os.path.isdir(scratch_loc[1]) else os.listdir(scratch_loc[1])
        return res, info, ledger, leftovers

    def _assert_refused(self, res, ledger, code: str) -> None:
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, code)
        self.assertIn(code, accept.REMOTE_ACCEPT_REASONS)
        self.assertEqual(res.decision["reason"], code)
        rejects = [e for e in ledger.read_events() if e["type"] == "reject"]
        self.assertEqual(len(rejects), 1)
        self.assertEqual(rejects[0]["reason"], f"remote_accept_{code}")
        self.assertEqual(rejects[0]["status"], "rejected")
        self.assertEqual((rejects[0]["node"], rejects[0]["attempt"], rejects[0]["fence"]), ("run-impl", 1, 1))
        if res.decision["base_sha"] is not None:
            self.assertEqual(rejects[0]["commit"], res.decision["base_sha"])
        validate_event(rejects[0])
        self.assertFalse(any(e["type"] == "accept" for e in ledger.read_events()))

    def test_high_risk_remote_accept_requires_bound_distinct_passing_reviews(self):
        for case, models, options, reason in _HIGH_RISK_CASES:
            with self.subTest(case=case):
                root, info, harness, ledger = self._setup()
                _high_risk_evidence(ledger, "run-impl", info, models, **options)
                result = self._call(root, info, harness, ledger)
                if reason:
                    self._assert_refused(result, ledger, reason)
                else:
                    self.assertTrue(result.accepted, result)
                    event = ledger.read_events()[-1]
                    if case == "shared":
                        self.assertEqual(event["review_nodes"], ["review-0", "review-2", "review-1"])
                        self.assertEqual(event["review_families"], ["anthropic", "anthropic", "google"])
                    else:
                        self.assertEqual(event["review_nodes"], _REVIEW_NODES)
                        self.assertEqual(event["review_families"], ["anthropic", "google", "xai"])

    def test_normal_risk_review_diff_sha_is_checked_against_snapshot(self):
        # A valid-hex but wrong review diff_sha256 must not reach an accept, whatever the risk tier.
        for case, review_diff, reason in (("wrong", "f" * 64, "diff_sha_mismatch"), ("match", None, None)):
            with self.subTest(case=case):
                root, info, harness, ledger = self._setup()
                _high_risk_evidence(ledger, "run-impl", info, [_ANTHROPIC], risk="normal", review_diff=review_diff)
                result = self._call(root, info, harness, ledger)
                self.assertTrue(result.decision["diff_sha256_compared"], result.decision)
                if reason:
                    self._assert_refused(result, ledger, reason)
                else:
                    self.assertTrue(result.accepted, result)
                    self.assertEqual(ledger.read_events()[-1]["diff_sha256"], info["diff_sha"])

    def test_small_and_normal_accept_follow_the_bound_reviews(self):
        for case, risk, models, options, reason in _ORDINARY_CASES:
            with self.subTest(case=case):
                root, info, harness, ledger = self._setup()
                _high_risk_evidence(ledger, "run-impl", info, models, risk=risk, **options)
                result = self._call(root, info, harness, ledger)
                if reason:
                    self._assert_refused(result, ledger, reason)
                else:
                    self.assertTrue(result.accepted, result.decision)
                    self.assertEqual(set(ledger.read_events()[-1]), accept.REMOTE_ACCEPT_EVENT_KEYS)
                    if not models:
                        self.assertFalse(result.decision["diff_sha256_compared"])

    def test_disagreeing_diff_hashes_refuse_before_a_reject_is_read(self):
        root, info, harness, ledger = self._setup()
        _high_risk_evidence(ledger, "run-impl", info, [_ANTHROPIC, _GOOGLE], risk="normal",
                            verdict_override={**_REJECT, "diff_sha256": "f" * 64})
        self._assert_refused(self._call(root, info, harness, ledger), ledger, "diff_sha_mismatch")

    def test_cross_family_approval_survives_routing_but_cannot_prove_a_new_submission(self):
        root, info, harness, ledger = self._reviewed_setup()
        failed = self._call(root, info, harness, ledger, verify=[_py("raise SystemExit(1)")])
        self.assertEqual(failed.reason, "verify_failed")
        route = _route_writer_retry(ledger, "run-impl", *_ANTHROPIC)
        self.assertEqual(route["attempt"], 2)
        result = self._call(root, info, harness, ledger)
        self.assertTrue(result.accepted, result.decision)
        accepted = ledger.read_events()[-1]
        self.assertEqual((accepted["attempt"], accepted["fence"]), (1, 1))

        ledger.append({**route, "type": "submit", "status": "submitted", "sha": info["tip"], "sample_ref": "ctx_retry"})
        result = self._call(root, info, harness, ledger)
        self.assertEqual((result.accepted, result.reason), (False, "missing_passing_review"))

    def test_writer_receipt_for_another_tip_cannot_supply_the_writer_family(self):
        root, info, harness, ledger = self._setup()
        _passing_review(ledger, "run-impl", info, dispatch_overrides={"run-impl": {"receipt": {"commit": "f" * 40}}})
        self._assert_refused(self._call(root, info, harness, ledger), ledger, "missing_passing_review")

    def test_tier_without_a_plan_comes_from_the_latest_row_with_a_risk(self):
        handover, submit = {"type": "handover", "node": "writer"}, {"type": "submit", "node": "writer", "status": "submitted"}
        for case, rows, reason in (
            ("none", [handover, submit], "missing_passing_review"),
            ("handover", [{**handover, "risk": "small"}, submit], None),
            ("submit", [handover, {**submit, "risk": "small"}], None),
            ("latest-normal", [{**handover, "risk": "small"}, {**submit, "risk": "normal"}], "missing_passing_review"),
            ("latest-small", [{**handover, "risk": "normal"}, {**submit, "risk": "small"}], None),
            ("other-node", [submit, {**submit, "node": "other", "risk": "small"}], "missing_passing_review"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as state_dir:
                ledger = Ledger(os.path.realpath(state_dir))
                ledger.append_many(rows)
                self.assertEqual(accept.remote_high_risk_review_proof(
                    ledger, ledger.read_events(), node="writer", repo="owner/demo-repo",
                    base="a" * 40, tip="b" * 40, diff="c" * 64,
                ), ({}, reason))

    def test_tier_of_the_plan_wins_over_a_later_row(self):
        root, info, harness, ledger = self._setup()
        _high_risk_evidence(ledger, "run-impl", info, [], risk="normal",
                            dispatch_overrides={"run-impl": {"submit": {"risk": "small"}}})
        self._assert_refused(self._call(root, info, harness, ledger), ledger, "missing_passing_review")

    def test_high_risk_handover_takes_precedence_over_submit_risk(self):
        with tempfile.TemporaryDirectory() as state_dir:
            ledger = Ledger(os.path.realpath(state_dir))
            ledger.append_many([
                {"type": "handover", "node": "writer", "risk": "high"},
                {"type": "submit", "node": "writer", "risk": "normal"},
            ])
            self.assertEqual(accept.remote_high_risk_review_proof(
                ledger, ledger.read_events(), node="writer", repo="owner/demo-repo",
                base="a" * 40, tip="b" * 40, diff="c" * 64,
            ), ({}, "insufficient_high_risk_reviews"))

    def test_high_risk_rework_clears_old_reviews_even_on_same_tip(self):
        _, info, _, ledger = self._setup()
        _high_risk_evidence(ledger, "run-impl", info, _REVIEWERS)
        old = ledger.read_events()
        writer_records = [ev for ev in old if ev["node"] == "run-impl" and ev["type"] in ("route", "submit", "receipt")][-3:]
        ledger.append_many([
            {"type": "reject", "node": "run-impl", "reason": "review_rework", "attempt": 1, "fence": 1},
            {"type": "claim", "node": "run-impl", "attempt": 2, "fence": 2},
            *({**ev, "attempt": 2, "fence": 2} for ev in writer_records),
        ])
        self.assertEqual(accept.remote_high_risk_review_proof(
            ledger, ledger.read_events(), node="run-impl", repo="owner/demo-repo",
            base=info["base"], tip=info["tip"], diff=info["diff_sha"],
        ), ({}, "insufficient_high_risk_reviews"))

    def test_happy_path_accepts_and_records_local_diff_sha(self) -> None:
        res, info, ledger, left = self._run_guard()
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual(res.decision["diff_sha256"], info["diff_sha"])
        self.assertTrue(res.decision["diff_sha256_compared"])
        self.assertEqual(res.decision["changed_files"], 1)
        self.assertEqual(res.decision["base_sha"], info["base"])
        self.assertEqual(left, [])
        events = ledger.read_events()
        self.assertFalse(any(e["type"] == "reject" for e in events))
        accepts = [e for e in events if e["type"] == "accept"]
        self.assertEqual(len(accepts), 1)
        ev = accepts[0]
        validate_event(ev)
        self.assertEqual(set(ev), {"type", "timestamp", "node", "node_type", "repo", "reason", "status", "state",
                                   "attempt", "fence", "commit", "sha", "diff_sha256"})
        self.assertEqual((ev["node"], ev["node_type"], ev["repo"], ev["status"], ev["reason"], ev["state"]),
                         ("run-impl", "implement", "owner/demo-repo", "accepted", "remote_accept_ok", "scope_files=1"))
        self.assertEqual((ev["commit"], ev["sha"], ev["diff_sha256"]), (info["base"], info["tip"], info["diff_sha"]))
        self.assertEqual((ev["attempt"], ev["fence"]), (1, 1))

    def test_out_of_scope_file_refused(self) -> None:
        res, _, ledger, left = self._run_guard(extra_tip_files={"secret/evil name.txt": "x\n"})
        self._assert_refused(res, ledger, "out_of_scope_file")
        self.assertEqual(res.decision["out_of_scope_files"], 1)
        # No branch-controlled text (file names) reaches the decision or ledger.
        blob = json.dumps(res.decision) + json.dumps(ledger.read_events())
        self.assertNotIn("evil", blob)
        self.assertEqual(left, [])

    def test_base_not_ancestor_rebased_refused(self) -> None:
        res, _, ledger, left = self._run_guard(rebased=True)
        self._assert_refused(res, ledger, "base_not_ancestor")
        self.assertEqual(left, [])

    def test_expected_base_must_match_submit_record(self) -> None:
        res, _, ledger, _ = self._run_guard(override_expected_base="0" * 40)
        self._assert_refused(res, ledger, "base_mismatch")

    def test_verify_fails_refused_without_fallback_to_exit0(self) -> None:
        res, _, ledger, left = self._run_guard(verify=[_py("import sys; print('{\"verdict\":\"GO\"}'); sys.exit(3)")])
        self._assert_refused(res, ledger, "verify_failed")
        self.assertEqual(res.decision["verify_exit_code"], 3)
        self.assertNotIn("verdict", json.dumps(res.decision))
        self.assertEqual(left, [])

    def test_verify_timeout_kills_process_group(self) -> None:
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-rguard-pg-")))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        pidfile = root / "child.pid"
        code = ("import subprocess, sys, time; "
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                f"open({str(pidfile)!r}, 'w').write(str(p.pid)); time.sleep(60)")
        t0 = time.monotonic()
        res, _, ledger, left = self._run_guard(verify=[_py(code)], timeout_s=6.0)
        self.assertLess(time.monotonic() - t0, 40.0)
        self._assert_refused(res, ledger, "verify_timeout")
        self.assertEqual(left, [])
        child = int(pidfile.read_text())
        deadline = time.monotonic() + 5.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                alive = False
                break
            except PermissionError:
                break
            time.sleep(0.05)
        self.assertFalse(alive, "grandchild survived process-group kill")

    def test_marker_env_absent_in_verify_process(self) -> None:
        probe = _py(f"import os, sys; sys.exit(7 if {MARKER!r} in os.environ or 'GH_TOKEN' in os.environ else 0)")
        with mock.patch.dict(os.environ, {MARKER: "driver-only", "GH_TOKEN": "ghp_" + "a" * 36}):
            res, _, _, _ = self._run_guard(verify=[probe])
        self.assertTrue(res.accepted, res.decision)
        # Negative control: the same probe does see a variable that is genuinely in its env.
        rc = subprocess.run(probe, env={**os.environ, MARKER: "1"}).returncode
        self.assertEqual(rc, 7)

    def test_verify_runs_in_scratch_cwd_with_scratch_home(self) -> None:
        code = ("import os, sys; cwd = os.path.realpath(os.getcwd()); home = os.path.realpath(os.environ['HOME']); "
                "sys.exit(0 if os.path.isfile('app.txt') and os.path.dirname(cwd) == os.path.dirname(home) else 5)")
        res, _, _, _ = self._run_guard(verify=[_py(code)])
        self.assertTrue(res.accepted, res.decision)

    def test_verify_output_is_byte_capped(self) -> None:
        res, _, _, _ = self._run_guard(verify=[_py("import sys; sys.stdout.write('x' * 3000000)")])
        self.assertTrue(res.accepted, res.decision)
        self.assertLessEqual(len(res.verify_output), accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES)
        self.assertEqual(res.decision["verify_output_bytes"], len(res.verify_output))

    def test_verify_command_env_override_cannot_set_credential_or_git_keys(self) -> None:
        res, _, ledger, _ = self._run_guard(verify=[f"GIT_DIR=/tmp {PY} -c print(1)"])
        self._assert_refused(res, ledger, "verify_command_invalid")

    def test_missing_verify_commands_refused(self) -> None:
        res, _, ledger, _ = self._run_guard(verify=[])
        self._assert_refused(res, ledger, "missing_verify_commands")

    def test_scratch_tip_mismatch_refused(self) -> None:
        res, _, ledger, left = self._run_guard(override_tip="f" * 40)
        self._assert_refused(res, ledger, "tip_mismatch")
        self.assertEqual(left, [])


    def test_rename_counts_old_path_out_of_scope(self) -> None:
        # Fails without --no-renames: rename detection would list only moved.txt and accept.
        res, _, ledger, _ = self._run_guard(rename_to="moved.txt", allowed=("moved.txt",))
        self._assert_refused(res, ledger, "out_of_scope_file")
        self.assertEqual((res.decision["changed_files"], res.decision["out_of_scope_files"]), (2, 1))

    def _listed_setup(self, doc, *, risk="normal", **repo):
        root, info, h, ledger = self._setup(**repo)
        _high_risk_evidence(ledger, "run-impl", info, _REVIEWERS if risk == "high" else [_ANTHROPIC], risk=risk)
        (h.env.config_dir / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")
        ran = root / "verify-ran"
        return root, info, h, ledger, ran, [_py(f"open({str(ran)!r}, 'w').close()")]

    @staticmethod
    def _listing(*paths):
        return {"repos": {"owner/demo-repo": {"high_risk_paths": list(paths)}}}

    def test_changed_high_risk_path_below_tier_high_is_refused_before_verify(self) -> None:
        for case, listed, repo, allowed in (
            ("file", "app.txt", {}, ("app.txt",)),
            ("folder", "core/", {"extra_tip_files": {"core/new.txt": "x\n"}}, ("app.txt", "core/new.txt")),
            ("renamed away", "app.txt", {"rename_to": "moved.txt"}, ("app.txt", "moved.txt")),
            ("renamed into", "MOVED.txt", {"rename_to": "moved.txt"}, ("app.txt", "moved.txt")),
        ):
            with self.subTest(case=case):
                root, info, h, ledger, ran, verify = self._listed_setup(self._listing("other.txt", listed), **repo)
                res = self._call(root, info, h, ledger, allowed=allowed, verify=verify)
                self._assert_refused(res, ledger, "high_risk_path_below_high")
                self.assertEqual(json.loads((root / "decision.json").read_text(encoding="utf-8"))["high_risk_path"], listed)
                reject = json.dumps(next(e for e in ledger.read_events() if e["type"] == "reject"))
                for path in (*allowed, listed):
                    self.assertNotIn(path, reject)
                self.assertEqual(res.decision["verify_commands_run"], 0)
                self.assertFalse(ran.exists())

    def test_scope_refusal_precedes_high_risk_path_check(self) -> None:
        root, info, h, ledger, ran, verify = self._listed_setup(self._listing("app.txt"))
        res = self._call(root, info, h, ledger, allowed=("other.txt",), verify=verify)
        self._assert_refused(res, ledger, "out_of_scope_file")
        self.assertNotIn("high_risk_path", res.decision)
        self.assertFalse(ran.exists())

    def test_high_risk_list_accepts_tier_high_and_untouched_paths(self) -> None:
        for case, doc, risk in (("tier high", self._listing("app.txt"), "high"), ("untouched", self._listing("core/"), "normal"),
                                ("no entry", {"repos": {}}, "normal"), ("no list", {"repos": {"owner/demo-repo": {}}}, "normal")):
            with self.subTest(case=case):
                root, info, h, ledger, ran, verify = self._listed_setup(doc, risk=risk)
                res = self._call(root, info, h, ledger, verify=verify)
                self.assertTrue(res.accepted, res.decision)
                self.assertNotIn("high_risk_path", res.decision)
                self.assertTrue(ran.exists())

    def test_malformed_high_risk_list_is_refused(self) -> None:
        for doc in ({"repos": []}, {"repos": {"owner/demo-repo": 1}}, *(
                {"repos": {"owner/demo-repo": {"high_risk_paths": bad}}} for bad in (None, "app.txt", ["core/", 1], [" "]))):
            with self.subTest(doc=doc):
                root, info, h, ledger, ran, verify = self._listed_setup(doc)
                res = self._call(root, info, h, ledger, verify=verify)
                self._assert_refused(res, ledger, "high_risk_paths_invalid")
                self.assertNotIn("high_risk_path", res.decision)
                self.assertFalse(ran.exists())

    def test_driver_message_names_the_listed_path(self) -> None:
        root, info, h, ledger, _, verify = self._listed_setup(self._listing("app.txt"))
        with self.assertRaisesRegex(
            accept.ReviewRejected, r"^remote accept guard refused run-impl: high_risk_path_below_high \(listed path 'app\.txt'\)$",
        ):
            accept_policy.accept_revision(
                ledger, "run-impl", {}, info["tip"], info["branch"], root / "decision.json", False, remote=True, state={},
                state_path=root / "state.json", verify_commands=verify, load_commands=lambda _: verify, check_pin=lambda: None,
                scoped_config=lambda: nullcontext(str(h.env.config_dir)), repo_key="owner/demo-repo",
                expected_base=info["base"], allowed_files=["app.txt"], timeout_s=30.0)
        self.assertFalse(any(e.get("reason") == "review_rework" for e in ledger.read_events()))

    def test_pythonpath_and_lang_prefix_overrides_allowed_like_local_path(self) -> None:
        code = "__import__('sys').exit(0 if __import__('os').environ.get('PYTHONPATH') == 'src' and __import__('os').environ.get('LANG') == 'C' else 4)"
        with mock.patch.dict(os.environ, {"LANG": "en_US.UTF-8"}):
            res, _, _, _ = self._run_guard(verify=[f'PYTHONPATH=src LANG=C {PY} -c "{code}"'])
        self.assertTrue(res.accepted, res.decision)
        for bad in ("HOME=/tmp", "LD_PRELOAD=x", "DYLD_INSERT_LIBRARIES=x", "GH_TOKEN=x", "PYTHONSTARTUP=x"):
            r, _, ledger, _ = self._run_guard(verify=[[bad, PY, "-c", "print(1)"]])
            self._assert_refused(r, ledger, "verify_command_invalid")

    def test_ledger_append_failure_is_not_accepted(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        real_append = Ledger.append

        def flaky(self_, ev):
            if ev.get("type") == "accept":
                raise OSError("simulated disk full at /secret/host/path")
            return real_append(self_, ev)

        with mock.patch.object(Ledger, "append", flaky):
            res = self._call(root, info, h, ledger)
        self.assertEqual((res.accepted, res.reason), (False, "ledger_write_failed"))
        self.assertFalse(any(e["type"] == "accept" for e in ledger.read_events()))
        self.assertEqual([e["reason"] for e in ledger.read_events() if e["type"] == "reject"], ["remote_accept_ledger_write_failed"])
        blob = json.dumps(res.decision) + json.dumps(ledger.read_events()) + (root / "decision.json").read_text(encoding="utf-8")
        for leaked in ("simulated", "disk full", "/secret/host/path", "OSError"):
            self.assertNotIn(leaked, blob)

    def test_accept_event_requires_fixed_key_set(self) -> None:
        root, info, h, ledger = self._reviewed_setup(submit_ids=False)
        res = self._call(root, info, h, ledger)
        self.assertEqual((res.accepted, res.reason), (False, "ledger_write_failed"))
        self.assertFalse(any(e["type"] == "accept" for e in ledger.read_events()))
        bogus = accept.RemoteAcceptResult(accepted=True, reason="verify_failed", decision={"changed_files": 1})
        self.assertIsNone(accept.record_remote_accept_decision(ledger, node="run-impl", repo="owner/demo-repo", attempt=1, fence=1, result=bogus, timestamp=2.0))

    def test_unwritable_decision_path_gives_fixed_reason_and_voids_accept(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        ro = root / "ro"
        ro.mkdir()
        ro.chmod(0o500)
        self.addCleanup(lambda: ro.chmod(0o700))
        res = self._call(root, info, h, ledger, decision_path=ro / "guard.json")
        self.assertEqual((res.accepted, res.reason), (False, "decision_write_failed"))
        self.assertNotIn(str(root), json.dumps(res.decision) + json.dumps(ledger.read_events()))
        decisions = [e for e in ledger.read_events() if e["type"] in ("accept", "reject")]
        self.assertEqual(decisions[-1]["type"], "reject")
        self.assertIsNone(accept.find_remote_accept(ledger.read_events(), node="run-impl", repo="owner/demo-repo", base_sha=info["base"], tip_sha=info["tip"]))

    def test_rerun_with_bound_accept_reverifies_and_never_appends_second(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        first = self._call(root, info, h, ledger)
        self.assertTrue(first.accepted)
        real = exec_local._materialize_review_scratch
        with mock.patch.object(exec_local, "_materialize_review_scratch", side_effect=real) as mat:
            again = self._call(root, info, h, ledger)
        self.assertEqual(mat.call_count, 1)  # every rerun re-verifies from scratch
        self.assertEqual(again.reason, REUSE_REASON)
        self.assertEqual(sum(e["type"] == "accept" for e in ledger.read_events()), 1)

    def test_tightened_allowed_files_on_resume_refuses(self) -> None:
        root, info, h, ledger = self._reviewed_setup(extra_tip_files={"extra.txt": "x\n"})
        self.assertTrue(self._call(root, info, h, ledger, allowed=("app.txt", "extra.txt")).accepted)
        again = self._call(root, info, h, ledger, allowed=("app.txt",))
        self.assertEqual((again.accepted, again.reason), (False, "out_of_scope_file"))
        self.assertEqual(ledger.read_events()[-1]["reason"], "remote_accept_out_of_scope_file")
        self.assertIsNone(accept.find_remote_accept(ledger.read_events(), node="run-impl", repo="owner/demo-repo", base_sha=info["base"], tip_sha=info["tip"]))
        for bad in ({"allowed": "app.txt"}, {"verify": "true"}):
            r = self._call(root, info, h, ledger, **bad)
            self.assertFalse(r.accepted)

    def test_invalid_inputs_refused_before_any_prior_accept(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        self.assertTrue(self._call(root, info, h, ledger).accepted)
        with mock.patch.object(exec_local, "_materialize_review_scratch", side_effect=AssertionError("must not fetch")):
            for kw, code in (({"timeout_s": -5.0}, "invalid_timeout"), ({"allowed": "app.txt"}, "missing_allowed_files"),
                             ({"verify": "true"}, "verify_command_invalid")):
                r = self._call(root, info, h, ledger, **kw)
                self.assertEqual((r.accepted, r.reason), (False, code))
            r = exec_local.accept_remote_writer(state_dir=str(h.env.state_dir), config_dir=str(h.env.config_dir), repo_key="not a repo",
                                                branch=info["branch"], expected_base=info["base"], tip_sha=info["tip"], allowed_files=["app.txt"],
                                                verify_commands=[_py("print(1)")], timeout_s=30.0, ledger=ledger, node="run-impl")
            self.assertEqual((r.accepted, r.reason), (False, "invalid_repo"))

    def test_wrong_repo_or_key_set_is_not_a_bound_accept(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        self.assertTrue(self._call(root, info, h, ledger).accepted)
        evs = ledger.read_events()
        kw = dict(node="run-impl", base_sha=info["base"], tip_sha=info["tip"])
        self.assertIsNotNone(accept.find_remote_accept(evs, repo="owner/demo-repo", **kw))
        self.assertIsNone(accept.find_remote_accept(evs, repo="owner/other-repo", **kw))
        acc = dict(evs[-1])
        self.assertEqual(acc["type"], "accept")
        for mutated in ({**acc, "family": "anthropic"}, {k: v for k, v in acc.items() if k != "fence"}):
            self.assertIsNone(accept.find_remote_accept([*evs[:-1], mutated], repo="owner/demo-repo", **kw))

    def test_injected_runner_reaches_guard_git_and_one_deadline(self) -> None:
        root, info, h, ledger = self._reviewed_setup()
        seen: List[str] = []

        def runner(argv, *, cwd=None, env=None, timeout=None):
            seen.append(" ".join(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        budgets: List[float] = []
        real_guard = accept.guard_remote_snapshot

        def spy(*a, **kw):
            budgets.append(kw["timeout_s"])
            return real_guard(*a, **kw)

        with mock.patch.object(accept, "guard_remote_snapshot", spy):
            res = self._call(root, info, h, ledger, runner=runner, timeout_s=20.0)
        self.assertTrue(res.accepted, res.decision)
        self.assertTrue(any("merge-base --is-ancestor" in c for c in seen))
        self.assertTrue(any("--name-only" in c for c in seen))
        self.assertLess(budgets[0], 20.0)
        r2 = self._call(*self._reviewed_setup(), timeout_s=float("nan"))
        self.assertEqual(r2.reason, "invalid_timeout")

    def test_verify_home_separate_from_fetch_home_and_no_fetch_head(self) -> None:
        code = ("import os, sys; home = os.environ['HOME']; "
                "fetch_home = os.path.join(os.path.dirname(home), 'home'); "
                "ok = os.path.basename(home) == 'verify-home' and os.path.isdir(fetch_home) and not os.path.exists('.git/FETCH_HEAD'); "
                "sys.exit(0 if ok else 6)")
        res, _, _, _ = self._run_guard(verify=[_py(code)])
        self.assertTrue(res.accepted, res.decision)

    def test_setsid_descendant_holding_stdout_cannot_outlive_timeout(self) -> None:
        code = "import os, sys, time\nif os.fork() == 0:\n    os.setsid(); time.sleep(30); os._exit(0)\nsys.exit(0)"
        t0 = time.monotonic()
        rc, timed_out, _ = accept.run_isolated_capped(_py(code), cwd=".", env={"PATH": os.environ.get("PATH", "")}, timeout_s=2.0)
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertEqual((rc, timed_out), (None, True))


class OpenRemotePRTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-rpr-")))
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.info = _remote_repo(self.root)
        self.ledger = Ledger(str(self.root / "state"))
        self.ledger.append({"type": "submit", "node": "n-impl", "node_type": "implement", "attempt": 1, "fence": 1, "status": "submitted",
                            "state": "submitted", "sha": self.info["base"], "timestamp": 1.0})
        _passing_review(self.ledger, "n-impl", self.info)
        res = accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"], diff_sha256=self.info["diff_sha"], changed_files=1)
        self.assertIsNotNone(accept.record_remote_accept_decision(self.ledger, node="n-impl", repo="owner/demo-repo", attempt=1, fence=1, result=res, timestamp=2.0))
        self.body = self.root / "body.md"
        self.body.write_text("body\n", encoding="utf-8")
        self.gh: List[List[str]] = []

    def _runner(self, head_oid: str):
        def run(argv, *, cwd=None, env=None, timeout=None):
            if argv[0] == "gh":
                self.gh.append(list(argv))
                if argv[:3] == ["gh", "pr", "create"]:
                    return accept.CommandResult(0, "https://github.com/owner/demo-repo/pull/7\n", "")
                return accept.CommandResult(0, json.dumps(dict(number=7, url="https://github.com/owner/demo-repo/pull/7", state="OPEN",
                    headRefName=self.info["branch"], headRefOid=head_oid, baseRefName="main", isCrossRepository=False,
                    headRepository=dict(name="demo-repo"), headRepositoryOwner=dict(login="owner"))), "")
            return accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
        return run

    def _open(self, head_oid=None):
        return accept.open_remote_pr(ledger=self.ledger, node="n-impl", repo="owner/demo-repo", branch=self.info["branch"], base_branch="main",
                                     base_sha=self.info["base"], tip_sha=self.info["tip"], title="t", body_file=self.body,
                                     push_url=self.info["bare_url"], runner=self._runner(head_oid or self.info["tip"]))

    def _accept_reviewed_writer(self, *, reviewers=_REVIEWERS, extra_reject=False, dispatch_overrides=None):
        harness = _CloudReviewHarness(self.root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"])
        self.ledger = Ledger(str(harness.env.state_dir))
        models = list(reviewers)
        if extra_reject:
            models.append(("cursor-synthetic", "cursor"))
        _high_risk_evidence(self.ledger, "n-impl", self.info, models,
                            verdict_override={"verdict": "reject"} if extra_reject else None,
                            dispatch_overrides=dispatch_overrides)
        result = exec_local.accept_remote_writer(
            state_dir=self.ledger.state_dir, config_dir=harness.env.config_dir, repo_key="owner/demo-repo",
            branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"],
            allowed_files=["app.txt"], verify_commands=[_py("pass")], timeout_s=30.0, ledger=self.ledger, node="n-impl")
        self.assertTrue(result.accepted, result.decision)
        events = self.ledger.read_events()
        self.assertEqual(events[-1]["reason"], "remote_accept_ok")
        reports = {e["node"]: e["report_path"] for e in events if e["type"] == "receipt" and e["node_type"] == "review"}
        return ship.Task(7, self.info["tip"], self.info["base"], "high", ["app.txt"], self.ledger.state_dir,
                         [reports[node] for node in _REVIEW_NODES])

    def test_remote_review_accepts_are_bound_and_precede_pr_opened(self):
        task = self._accept_reviewed_writer()
        self.assertTrue(self._open().ok)
        events = self.ledger.read_events()
        self.assertEqual(events[-1]["type"], "pr_opened")
        reviews = [e for e in events[:-1] if e["type"] == "accept" and e["node_type"] == "review"]
        self.assertCountEqual([e["node"] for e in reviews], _REVIEW_NODES)
        store = Path(task.engine_state_dir) / "evidence" / "accepted_reviews"
        self.assertEqual(len(list(store.glob("*.json"))), 3)
        for i, (model, family) in enumerate(_REVIEWERS):
            node = f"review-{i}"
            verdict = json.loads((Path(task.engine_state_dir) / task.verdicts[i]).read_text())
            digest = accept._canonical_sha256(verdict)
            audit, audit_sha, error, _ = accept._load_trusted_audit_record(self.ledger, node)
            self.assertIsNone(error)
            self.assertEqual(audit["commands"][1]["stdout"], accept.compute_diff_sha256(
                self.root / "seed", task.base_sha, task.head)[1])
            record, error, _ = accept._load_accepted_review_record(self.ledger, node)
            self.assertIsNone(error)
            self.assertEqual(record, dict(node=node, session=f"ctx_{node}", repo=verdict["repo"], base=task.base_sha,
                                          tip=task.head, diff_sha256=self.info["diff_sha"], verdict=verdict,
                                          verdict_sha256=digest, audit_sha256=audit_sha, served_family=family, served_model=model))
            self.assertTrue(accept._has_bound_reviewer_intake_proof(
                events[:-1], review_node=node, repo=verdict["repo"], base_sha=task.base_sha, tip_sha=task.head,
                diff_sha256=self.info["diff_sha"], verdict_sha256=digest, served_family=family, served_model=model))

    def test_ship_coverage_uses_remote_review_verdict_paths(self):
        task = self._accept_reviewed_writer()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertTrue(self._open().ok)
        self.assertEqual(stderr.getvalue(), "")
        diff = self.info["diff_sha"]
        self.assertEqual(ship.coverage("owner/demo-repo", task, diff), [
            f"family={family} range={task.base_sha}..{task.head} diff={diff} verdict={path} model={model}"
            for (model, family), path in zip(_REVIEWERS, task.verdicts)])

    def test_shared_family_keeps_each_review_through_open_and_ship(self):
        task = self._accept_reviewed_writer(reviewers=_SHARED_REVIEWERS)
        self.assertTrue(self._open().ok)
        events = self.ledger.read_events()
        self.assertEqual(events[-1]["type"], "pr_opened")
        reviews = [e for e in events[:-1] if e["type"] == "accept" and e["node_type"] == "review"]
        self.assertCountEqual([(e["node"], e["model"], e["family"]) for e in reviews],
                              [(node, *identity) for node, identity in zip(_REVIEW_NODES, _SHARED_REVIEWERS)])
        diff = self.info["diff_sha"]
        self.assertEqual(ship.coverage("owner/demo-repo", task, diff), sorted(
            f"family={family} range={task.base_sha}..{task.head} diff={diff} verdict={path} model={model}"
            for (model, family), path in zip(_SHARED_REVIEWERS, task.verdicts)))

    def _assert_remote_review_evidence_skipped(self, task, reason):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = self._open()
        self.assertTrue(result.ok, result)
        events = self.ledger.read_events()
        self.assertEqual(events[-1]["type"], "pr_opened")
        self.assertFalse(accept._store_file_path(self.ledger, "accepted_reviews", "review-0").exists())
        self.assertFalse(accept._store_file_path(self.ledger, "audits", "review-0").exists())
        reviews = [e["node"] for e in events if e["type"] == "accept" and e["node_type"] == "review"]
        self.assertEqual(reviews, ["review-1", "review-2"])
        self.assertEqual(stderr.getvalue().splitlines(), [f"workro: remote review 'review-0' evidence skipped ({reason})"])
        with self.assertRaisesRegex(ship.Refused, "^review_proof_mismatch$"):
            ship.coverage("owner/demo-repo", task, self.info["diff_sha"])

    def test_remote_review_without_dispatch_session_skips_evidence(self):
        task = self._accept_reviewed_writer(dispatch_overrides={"review-0": {
            "submit": {"placement": "local_audit", "sample_ref": None},
            "receipt": {"sample_ref": None},
        }})
        self._assert_remote_review_evidence_skipped(task, "no_session")

    def test_remote_review_without_receipt_model_skips_evidence(self):
        task = self._accept_reviewed_writer(dispatch_overrides={"review-0": {"receipt": {"model": None}}})
        self._assert_remote_review_evidence_skipped(task, "no_receipt_model")

    def test_remote_review_served_model_is_receipt_reported(self):
        requested, submitted, reported = "claude-requested", "claude-submitted", "claude-reported"
        self._accept_reviewed_writer(dispatch_overrides={"review-0": {
            "route": {"model": requested}, "submit": {"model": submitted}, "receipt": {"model": reported},
        }})
        self.assertTrue(self._open().ok)
        record, error, _ = accept._load_accepted_review_record(self.ledger, "review-0")
        self.assertIsNone(error)
        self.assertEqual(record["served_model"], reported)
        audit, _, error, _ = accept._load_trusted_audit_record(self.ledger, "review-0")
        self.assertIsNone(error)
        self.assertEqual(audit["model_identity"], {"requested": requested, "served": reported, "swapped": True})
        review_accept = next(e for e in self.ledger.read_events() if e["type"] == "accept" and e["node"] == "review-0")
        self.assertEqual(review_accept["model"], reported)
        self.assertEqual(review_accept.get("reason"), "receipt_reported_model")

    def test_remote_review_without_receipt_model_does_not_use_requested_model(self):
        task = self._accept_reviewed_writer(dispatch_overrides={"review-0": {
            "submit": {"model": None}, "receipt": {"model": None},
        }})
        self._assert_remote_review_evidence_skipped(task, "no_receipt_model")

    def test_remote_pr_without_any_recordable_reviews_does_not_fetch_for_audit(self):
        self._accept_reviewed_writer(dispatch_overrides={
            "review-0": {"receipt": {"model": None}},
            "review-1": {"receipt": {"model": None}},
            "review-2": {"receipt": {"model": None}},
        })
        stderr = io.StringIO()
        with mock.patch("workro.cursor_cloud._fetched_bare", side_effect=AssertionError("unexpected audit fetch")), redirect_stderr(stderr):
            self.assertTrue(self._open().ok)
        self.assertEqual(stderr.getvalue().splitlines(), [
            "workro: remote review 'review-0' evidence skipped (no_receipt_model)",
            "workro: remote review 'review-1' evidence skipped (no_receipt_model)",
            "workro: remote review 'review-2' evidence skipped (no_receipt_model)",
        ])
        self.assertFalse((Path(self.ledger.state_dir) / "evidence" / "accepted_reviews").exists())

    def test_remote_review_rejection_gets_no_record_or_accept(self):
        self._accept_reviewed_writer(extra_reject=True)
        self.assertTrue(self._open().ok)
        reviews = [e["node"] for e in self.ledger.read_events() if e["type"] == "accept" and e["node_type"] == "review"]
        self.assertCountEqual(reviews, _REVIEW_NODES)
        self.assertFalse(accept._store_file_path(self.ledger, "accepted_reviews", "review-3").exists())

    def test_remote_review_resume_preserves_records_and_events(self):
        self._accept_reviewed_writer()
        self.assertTrue(self._open().ok)
        events = self.ledger.read_events()
        paths = [accept._store_file_path(self.ledger, "accepted_reviews", node) for node in _REVIEW_NODES]
        for path in paths:
            os.utime(path, (1, 1))
        self.assertEqual(self._open().reason, PR_RERUN_REASON)
        self.assertEqual(self.ledger.read_events(), events)
        self.assertEqual([path.stat().st_mtime for path in paths], [1, 1, 1])

    def test_remote_review_retry_after_ledger_failure_reuses_stored_evidence(self):
        task = self._accept_reviewed_writer()
        before = self.ledger.read_events()
        with mock.patch.object(self.ledger, "append_many", side_effect=OSError):
            self.assertEqual(self._open().reason, "ledger_write_failed")
        self.assertEqual(self.ledger.read_events(), before)
        paths = list((Path(task.engine_state_dir) / "evidence").glob("*/*.json"))
        self.assertEqual(len(paths), 6)
        for path in paths:
            os.utime(path, (1, 1))
        self.assertTrue(self._open().ok)
        self.assertTrue(all(path.stat().st_mtime == 1 for path in paths))
        new_events = self.ledger.read_events()[len(before):]
        self.assertEqual([(e["type"], e["node"]) for e in new_events], [
            ("accept", "review-0"), ("accept", "review-1"), ("accept", "review-2"), ("pr_opened", "n-impl")])
        self.assertEqual(len(ship.coverage("owner/demo-repo", task, self.info["diff_sha"])), 3)

    def test_remote_review_retry_recaptures_audits_for_another_session_or_diff(self):
        self._accept_reviewed_writer()
        with mock.patch.object(self.ledger, "append_many", side_effect=OSError):
            self.assertEqual(self._open().reason, "ledger_write_failed")

        expected = {}
        for node, key, other_value in (("review-0", "session", "another-session"), ("review-1", "diff_sha256", "f" * 64)):
            audit, digest, error, _ = accept._load_trusted_audit_record(self.ledger, node)
            self.assertIsNone(error)
            self.assertNotEqual(audit[key], other_value)
            expected[node] = (audit, digest)
            path = accept._store_file_path(self.ledger, "audits", node)
            path.write_bytes(accept._canonical_json_bytes({**audit, key: other_value}))

        self.assertTrue(self._open().ok)
        for node, (original_audit, original_digest) in expected.items():
            with self.subTest(node=node):
                audit, digest, error, _ = accept._load_trusted_audit_record(self.ledger, node)
                self.assertIsNone(error)
                self.assertEqual((audit, digest), (original_audit, original_digest))
                record, error, _ = accept._load_accepted_review_record(self.ledger, node)
                self.assertIsNone(error)
                self.assertEqual(record["audit_sha256"], original_digest)

    def test_remote_review_skips_evidence_if_stale_audit_cannot_be_recaptured(self):
        task = self._accept_reviewed_writer()
        capture = accept.capture_review_audit(
            ledger=self.ledger, node="review-0", session="another-session", repo="owner/demo-repo",
            base_sha=task.base_sha, tip_sha=task.head, diff_sha256=self.info["diff_sha"], repo_path=self.root / "seed",
            requested_model=_ANTHROPIC[0], served_model=_ANTHROPIC[0],
        )
        self.assertTrue(capture.ok, capture)
        capture_audit = accept.capture_review_audit

        def fail_recapture(**kwargs):
            if kwargs["node"] == "review-0":
                return accept.AuditCaptureResult(ok=False, reason="diff_compute_failed")
            return capture_audit(**kwargs)

        stderr = io.StringIO()
        with mock.patch("workro.accept_decide.capture_review_audit", side_effect=fail_recapture), redirect_stderr(stderr):
            self.assertTrue(self._open().ok)
        self.assertFalse(accept._store_file_path(self.ledger, "accepted_reviews", "review-0").exists())
        self.assertEqual(stderr.getvalue().splitlines(), [
            "workro: remote review 'review-0' evidence skipped (diff_compute_failed)",
        ])
        with self.assertRaisesRegex(ship.Refused, "^review_proof_mismatch$"):
            ship.coverage("owner/demo-repo", task, self.info["diff_sha"])

    def test_ship_refuses_remote_record_with_another_verdict_digest(self):
        task = self._accept_reviewed_writer()
        self.assertTrue(self._open().ok)
        path = accept._store_file_path(self.ledger, "accepted_reviews", "review-0")
        record = json.loads(path.read_text())
        record["verdict"]["verdict"] = "pass"
        record["verdict_sha256"] = accept._canonical_sha256(record["verdict"])
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ship.Refused, "^review_proof_mismatch$"):
            ship.coverage("owner/demo-repo", task, self.info["diff_sha"])

    def test_high_risk_open_pr_rechecks_even_with_existing_accept(self):
        for case, models, options, reason in _HIGH_RISK_CASES:
            with self.subTest(case=case):
                self.ledger = Ledger(str(self.root / case))
                self.gh.clear()
                _high_risk_evidence(self.ledger, "n-impl", self.info, models, **options)
                accepted = accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"],
                                                   diff_sha256=self.info["diff_sha"], changed_files=1,
                                                   review_nodes=["review-0", "review-1"], review_families=["anthropic", "google"])
                self.assertIsNotNone(accept.record_remote_accept_decision(
                    self.ledger, node="n-impl", repo="owner/demo-repo", attempt=1, fence=1, result=accepted, timestamp=2))
                result = self._open()
                self.assertEqual((result.ok, result.reason), (reason is None, reason))
                self.assertEqual(sum(call[:3] == ["gh", "pr", "create"] for call in self.gh), int(reason is None))

    def test_normal_risk_open_pr_rebinds_review_diff_sha_to_accept(self):
        for case, review_diff, reason in (("wrong", "f" * 64, "diff_sha_mismatch"), ("match", None, None)):
            with self.subTest(case=case):
                self.ledger = Ledger(str(self.root / f"normal-{case}"))
                self.gh.clear()
                _high_risk_evidence(self.ledger, "n-impl", self.info, [_ANTHROPIC], risk="normal", review_diff=review_diff)
                accepted = accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"],
                                                   diff_sha256=self.info["diff_sha"], changed_files=1)
                self.assertIsNotNone(accept.record_remote_accept_decision(
                    self.ledger, node="n-impl", repo="owner/demo-repo", attempt=1, fence=1, result=accepted, timestamp=2))
                result = self._open()
                self.assertEqual((result.ok, result.reason), (reason is None, reason))
                self.assertEqual(sum(call[:3] == ["gh", "pr", "create"] for call in self.gh), int(reason is None))

    def _record_accept(self):
        accepted = accept._remote_decision("ok", base_sha=self.info["base"], tip_sha=self.info["tip"],
                                           diff_sha256=self.info["diff_sha"], changed_files=1)
        self.assertIsNotNone(accept.record_remote_accept_decision(
            self.ledger, node="n-impl", repo="owner/demo-repo", attempt=1, fence=1, result=accepted, timestamp=2))

    def test_small_and_normal_open_pr_recheck_the_bound_reviews(self):
        for case, risk, models, options, reason in _ORDINARY_CASES:
            with self.subTest(case=case):
                self.ledger = Ledger(str(self.root / case))
                self.gh.clear()
                _high_risk_evidence(self.ledger, "n-impl", self.info, models, risk=risk, **options)
                self._record_accept()
                result = self._open()
                self.assertEqual((result.ok, result.reason), (reason is None, reason))
                self.assertEqual(sum(call[:3] == ["gh", "pr", "create"] for call in self.gh), int(reason is None))
                if reason:
                    self.assertEqual(self.gh, [])

    def test_reject_that_arrives_after_the_accept_stops_the_pull_request(self):
        harness = _CloudReviewHarness(self.root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"])
        full = Ledger(str(harness.env.state_dir))
        _high_risk_evidence(full, "n-impl", self.info, [_ANTHROPIC, _GOOGLE], risk="normal", verdict_override=_REJECT)
        rows = full.read_events()
        late = [row for row in rows if row["node"] == "review-1"]
        # The same state directory first holds the ledger without the rows of the later review.
        Path(full.path).unlink()
        self.ledger = Ledger(str(harness.env.state_dir))
        self.ledger.append_many([row for row in rows if row not in late])
        result = exec_local.accept_remote_writer(
            state_dir=self.ledger.state_dir, config_dir=harness.env.config_dir, repo_key="owner/demo-repo",
            branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"],
            allowed_files=["app.txt"], verify_commands=[_py("pass")], timeout_s=30.0, ledger=self.ledger, node="n-impl")
        self.assertTrue(result.accepted, result.decision)
        self.ledger.append_many(late)
        opened = self._open()
        self.assertEqual((opened.ok, opened.reason), (False, "review_not_passing"))
        self.assertEqual(self.gh, [])

    def test_routing_a_retry_cannot_turn_a_same_family_review_into_an_approval(self):
        harness = _CloudReviewHarness(self.root / "env", push_url=self.info["bare_url"], reg_repo=self.info["reg_repo"])
        self.ledger = Ledger(str(harness.env.state_dir))
        self.ledger.append({"type": "claim", "node": "n-impl", "attempt": 1, "fence": 1})
        _high_risk_evidence(self.ledger, "n-impl", self.info, [_OPENAI], risk="normal")

        def check_writer():
            return exec_local.accept_remote_writer(
                state_dir=self.ledger.state_dir, config_dir=harness.env.config_dir, repo_key="owner/demo-repo",
                branch=self.info["branch"], expected_base=self.info["base"], tip_sha=self.info["tip"],
                allowed_files=["app.txt"], verify_commands=[_py("pass")], timeout_s=30.0, ledger=self.ledger, node="n-impl")

        self.assertEqual(check_writer().reason, "missing_passing_review")
        route = _route_writer_retry(self.ledger, "n-impl", *_GOOGLE)
        self.assertEqual(route["attempt"], 2)
        with self.subTest(step="accept"):
            result = check_writer()
            self.assertEqual((result.accepted, result.reason), (False, "missing_passing_review"))
            self.assertFalse(any(e["type"] == "accept" for e in self.ledger.read_events()))

        # Recheck an accept recorded by an earlier version of the guard for attempt 1.
        with self.subTest(step="open"):
            self._record_accept()
            opened = self._open()
            self.assertEqual((opened.ok, opened.reason), (False, "missing_passing_review"))
            self.assertEqual(self.gh, [])

    def test_opens_once_and_rerun_does_not_create_again(self) -> None:
        r1 = self._open()
        self.assertTrue(r1.ok, r1)
        self.assertEqual(r1.pr_url, "https://github.com/owner/demo-repo/pull/7")
        r2 = self._open()
        self.assertEqual(r2.reason if not r2.ok else "ok", PR_RERUN_REASON)
        self.assertEqual(sum(c[:3] == ["gh", "pr", "create"] for c in self.gh), 1)
        self.assertEqual([e["type"] for e in self.ledger.read_events()].count("pr_opened"), 1)

    def test_branch_moved_after_accept_is_refused_before_create(self) -> None:
        seed, home = self.root / "seed", self.root / "git-home"
        (seed / "app.txt").write_text("pushed later\n", encoding="utf-8")
        _run_git(seed, home, "commit", "-q", "-am", "late push")
        _run_git(seed, home, "push", "-q", str(self.root / "remote.git"), f"HEAD:refs/heads/{self.info['branch']}")
        r = self._open()
        self.assertEqual((r.ok, r.reason), (False, "remote_branch_sha_mismatch"))
        self.assertEqual(self.gh, [])
        self.assertEqual(self.ledger.read_events()[-1]["type"], "reject")

    def test_pr_head_oid_must_equal_accepted_tip(self) -> None:
        r = self._open(head_oid="f" * 40)
        self.assertEqual((r.ok, r.reason), (False, "pr_head_sha_mismatch"))
        evs = self.ledger.read_events()
        self.assertFalse(any(e["type"] == "pr_opened" for e in evs))
        # The head mismatch voids the accept: the latest decision is a reject and no bound accept remains.
        self.assertEqual((evs[-1]["type"], evs[-1]["reason"]), ("reject", "pr_head_sha_mismatch"))
        self.assertIsNone(accept.find_remote_accept(evs, node="n-impl", repo="owner/demo-repo", base_sha=self.info["base"], tip_sha=self.info["tip"]))

    def test_pr_opened_for_other_repo_is_not_reused(self) -> None:
        self.assertTrue(self._open().ok)
        evs = self.ledger.read_events()
        idx = max(i for i, e in enumerate(evs) if e["type"] == "accept")
        kw = dict(after=idx, node="n-impl", tip_sha=self.info["tip"])
        self.assertIsNotNone(accept.find_remote_pr_opened(evs, repo="owner/demo-repo", **kw))
        self.assertIsNone(accept.find_remote_pr_opened(evs, repo="owner/other-repo", **kw))
        bad = [*evs[:-1], {**evs[-1], "pr_number": 0}]
        self.assertIsNone(accept.find_remote_pr_opened(bad, repo="owner/demo-repo", **kw))

    def test_requires_bound_remote_accept(self) -> None:
        self.ledger.append({"type": "reject", "node": "n-impl", "node_type": "implement", "reason": "review_rework", "timestamp": 3.0})
        r = self._open()
        self.assertEqual((r.ok, r.reason), (False, "missing_accept_record"))
        self.assertEqual(self.gh, [])


class GuardSnapshotUnitTests(unittest.TestCase):
    """Direct accept.guard_remote_snapshot checks on a plain local repo standing in for the scratch."""

    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-rguard-u-")))
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.info = _remote_repo(self.root)
        self.repo = self.root / "seed"
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root / "git-home"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def _guard(self, **kw):
        args = dict(base_sha=self.info["base"], tip_sha=self.info["tip"], allowed_files=["app.txt"],
                    verify_commands=[_py("print(1)")], env=self.env, timeout_s=30.0)
        args.update(kw)
        return accept.guard_remote_snapshot(str(self.repo), **args)

    def test_driver_recorded_diff_sha_compared(self) -> None:
        ok = self._guard(recorded_diff_sha256=self.info["diff_sha"], recorded_by_driver=True)
        self.assertTrue(ok.accepted)
        self.assertTrue(ok.decision["diff_sha256_compared"])
        bad = self._guard(recorded_diff_sha256="0" * 64, recorded_by_driver=True)
        self.assertEqual((bad.accepted, bad.reason), (False, "diff_sha_mismatch"))

    def test_non_driver_diff_sha_only_recorded(self) -> None:
        res = self._guard(recorded_diff_sha256="0" * 64, recorded_by_driver=False)
        self.assertTrue(res.accepted)
        self.assertFalse(res.decision["diff_sha256_compared"])
        self.assertEqual(res.decision["diff_sha256"], self.info["diff_sha"])

    def test_invalid_sha_refused(self) -> None:
        self.assertEqual(self._guard(base_sha="main").reason, "invalid_sha")

    def test_every_reason_in_closed_set(self) -> None:
        for res in (self._guard(), self._guard(allowed_files=[]), self._guard(verify_commands=["a;b"])):
            self.assertIn(res.reason, accept.REMOTE_ACCEPT_REASONS)
            self.assertEqual(set(res.decision), set(accept.REMOTE_ACCEPT_DECISION_KEYS))

    def test_verify_own_limit_timeout_retry(self) -> None:
        from workro import accept_remote

        marker = self.repo / ".verify_attempt"
        bump = "import os,sys;p='.verify_attempt';n=int(open(p).read()) if os.path.isfile(p) else 0;open(p,'w').write(str(n+1));"
        own, total = 5.0, 60.0
        limits = dict(verify_timeout_s=own, timeout_s=total)
        real_cases = (
            ("retry_ok", bump + "import time;time.sleep(10) if n<1 else None;sys.exit(0)", "ok", 2),
            ("retry_timeout", bump + "import time;time.sleep(10)", "verify_timeout", 2),
            ("fail_no_retry", bump + "sys.exit(1)", "verify_failed", 1),
        )
        for name, code, reason, starts in real_cases:
            with self.subTest(case=name):
                marker.unlink(missing_ok=True)
                err = io.StringIO()
                with redirect_stderr(err):
                    res = self._guard(verify_commands=[_py(code)], **limits)
                self.assertEqual(res.reason, reason, res.decision)
                if reason == "ok":
                    self.assertTrue(res.accepted)
                self.assertEqual(marker.read_text(), str(starts))
                if starts == 2:
                    self.assertEqual(err.getvalue().splitlines(), ["verify command repeated"])
                else:
                    self.assertEqual(err.getvalue(), "")
                if reason == "verify_timeout":
                    self.assertEqual(res.decision["timeout_s"], own)
                else:
                    self.assertNotIn("timeout_s", res.decision)

        for name in ("total_no_retry", "short_total"):
            with self.subTest(case=name):
                marker.unlink(missing_ok=True)
                clock = mock.Mock(spec=time)
                clock.monotonic.return_value = 0.0
                start_limits: List[float] = []

                def fake_run(argv, *, cwd, env, timeout_s, cap_bytes):  # type: ignore[no-untyped-def]
                    start_limits.append(timeout_s)
                    m = Path(cwd) / ".verify_attempt"
                    n = int(m.read_text()) if m.is_file() else 0
                    m.write_text(str(n + 1))
                    if name == "short_total":
                        clock.monotonic.return_value = total - 1.0
                    return None, True, b""

                def git_wrap(argv, *, cwd=None, env=None, timeout=None):  # type: ignore[no-untyped-def]
                    result = accept.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
                    # The digest listing is the last Git command before verify.
                    if name == "total_no_retry" and "diff-tree" in argv:
                        clock.monotonic.return_value = total - 1.0
                    return result

                err = io.StringIO()
                with mock.patch.object(accept_remote, "time", clock), mock.patch.object(
                    accept_remote, "run_isolated_capped", fake_run
                ), redirect_stderr(err):
                    res = self._guard(git_runner=git_wrap, **limits)
                self.assertEqual(res.reason, "verify_timeout", res.decision)
                self.assertEqual(marker.read_text(), "1")
                self.assertEqual(start_limits, [1.0] if name == "total_no_retry" else [own])
                self.assertEqual(err.getvalue(), "")
                if name == "total_no_retry":
                    self.assertLess(res.decision["timeout_s"], own)
                else:
                    self.assertEqual(res.decision["timeout_s"], own)


def _local_decisions(tmp: Path) -> List[Dict[str, Any]]:
    """Run today's local accept path on fixed fixtures and return comparable decision JSON."""
    state = tmp / "state"
    ledger = Ledger(str(state))
    worker, main = _create_stub_worktree(tmp, "worker"), _create_stub_worktree(tmp, "main")
    (worker / "src" / "workro").mkdir(parents=True, exist_ok=True)
    (worker / "src" / "workro" / "accept.py").write_text("def compute_answer():\n    return 42\n", encoding="utf-8")
    pol = json.loads((FIXTURES_DIR / "policy_sample.json").read_text(encoding="utf-8"))
    wa = {"family": "anthropic", "served_model": "claude-opus-5-5"}
    vsha = _capture_and_accept_review(ledger, tmp, review_node="n-rev-1")
    out = []
    for name, rows, node in (("pass", None, "n-g1-1"), ("scope", [("100644", "100644", "M", "README.md")], "n-g1-2")):
        kw = {} if rows is None else {"diff_raw_rows": rows}
        res = accept_worker_result(ledger=ledger, worker_path=worker, main_repo_path=main, repo=REPO_NAME, base_sha=BASE_SHA,
                                   owned_files=["src/workro/accept.py"], node=node, graph="g-1", feature="feat-accept",
                                   repo_policy=pol, review_nodes=["n-rev-1"], expected_verdict_digests={"n-rev-1": vsha},
                                   writer_actual=wa, runner=FakeRunner(worker_dir=worker, main_dir=main, **kw), now=1000.0)
        ev = dict(res.ledger_event or {})
        out.append({"case": name, "ok": res.ok, "event_type": res.event_type, "reason": res.reason, "ledger_event": ev})
    return out


class LocalAcceptPathUnchangedTests(unittest.TestCase):
    def test_local_accept_decisions_byte_identical_to_golden(self) -> None:
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-local-golden-")))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        got = json.dumps(_local_decisions(tmp), sort_keys=True, indent=1) + "\n"
        if os.environ.get("WORKRO_REGEN_LOCAL_GOLDEN") == "1":
            LOCAL_GOLDEN.write_text(got, encoding="utf-8")
        self.assertEqual(got, LOCAL_GOLDEN.read_text(encoding="utf-8"))
        self.assertNotIn(str(tmp), got)


if __name__ == "__main__":
    unittest.main()
