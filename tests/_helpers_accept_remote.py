"""Shared helpers and base fixture class for remote accept guard tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Dict, List
import unittest

from tests._helpers_review_cloud import _CloudReviewHarness, _run_git
from workro import accept, cli, exec_local
from workro.ledger import Ledger, validate_event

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



class RemoteAcceptGuardBase(unittest.TestCase):
    """Shared remote-accept guard fixture without test_* methods."""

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

