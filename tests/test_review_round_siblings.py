"""Blind sibling review exclusions across commits (Order gosibling2).

Synthetic fixtures and stubs only; temp dirs resolved with os.path.realpath.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import git_identity_env, impl_node, review_node
from tests.cli_harness import write_synthetic_repo_policy
from workro import accept, cli
from workro.ledger import Ledger

REPO, BASE_SHA, PLAN_SHA = "example/synth-repo", "b" * 40, "a" * 64
COMMIT_1, COMMIT_2, COMMIT_3 = "1" * 40, "2" * 40, "3" * 40
HANDED_AT = "2026-12-23T00:00:00Z"
MODELS = {
    "cursor": ("cursor-local", "cursor", "composer-1", "acct-cur-1", "cursor"),
    "google": ("agy-local", "agy", "gemini-2.5-pro", "acct-goog-1", "Gemini Models"),
    "xai": ("grok-local", "grok", "grok-4.7", "acct-xai-1", "xai"),
    "openai": ("codex-local", "codex", "gpt-5.4", "acct-oai-1", "openai"),
    "anthropic": ("claude-local", "claude", "claude-opus-4-6", "acct-anth-1", "anthropic"),
}


def _config_bundle(exhausted=frozenset()):
    lanes, ratings, groups, members, tiers, accounts, rmap = [], [], {}, {}, {}, [], {}
    for idx, fam in enumerate(("cursor", "google", "xai", "openai", "anthropic")):
        lane_id, agent, model, acct, grp = MODELS[fam]
        lanes.append({"id": lane_id, "agent": agent, "account_lane": agent, "placement": "local", "priority": idx,
                      "key": "direct", "status": "live", "entry": "orca orchestration worker-start",
                      "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"],
                      "probe": "fixture probe", "source": "plan"})
        groups[grp], members[grp], tiers[model] = [fam], [acct], "L"
        rmap[agent] = {"group": grp, "required_windows": ["5h", "7d"]}
        if fam in ("cursor", "google", "xai"):
            ratings.append({"id": f"rev-{fam}", "source": "owner line", "task_type": "review", "agent": agent,
                            "family": fam, "group": grp, "model": model, "effort": "high", "priority": idx})
        st = "exhausted" if fam in exhausted else "enough"
        accounts.append({"lane": agent, "account": acct, "family": fam, "group": grp, "paid": False, "state": st,
                         "windows": {"5h": 0, "7d": 0} if st == "exhausted" else {"5h": 80, "7d": 80},
                         "cooldown_until": None, "reset_at": None})
    docs = {
        "routing.json": {"ratings": ratings, "groups": groups, "group_members": members, "model_tiers": tiers},
        "lanes.json": {"stages": [{"name": s, "placement_constraint": "any"} for s in ("build", "review")], "lanes": lanes},
        "limits.json": {"freshness_s": {"value": 600, "source": "fixture"}, "local_workers": {"value": [2, 3], "source": "fixture"},
                        "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}}, "external_procs": {"value": 12, "source": "fixture"}},
        "readings-map.json": {"lanes": rmap, "providers": {}},
    }
    snap = {"taken_at": datetime.now(timezone.utc).isoformat(), "accounts": accounts, "key_allow": [],
            "local": {"active_workers": 0, "external_procs": 1, "state": "enough"}}
    return docs, snap


class ReviewRoundSiblingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-gosib2-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self._case = 0

    def _invoke(self, state_dir: str, *args: str, target: str = ""):
        out, err = io.StringIO(), io.StringIO()
        env = {**self._env, **({"WORKRO_NEXT_NODE": target} if target else {})}
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--state-dir", state_dir, *args])
        return code, [json.loads(line) for line in out.getvalue().splitlines() if line.strip()], err.getvalue()

    def _intake_plan(self, state_dir: str, ho_dir: Path, ref: str, doc: dict) -> None:
        path = ho_dir / f"{ref}.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        for cmd in (("intake-handover", str(path)), ("plan", ref)):
            code, rows, err = self._invoke(state_dir, *cmd)
            self.assertEqual(code, 0, (cmd, rows, err))

    def _claim(self, state_dir: str, node: str) -> dict:
        code, rows, err = self._invoke(state_dir, "next", target=node)
        self.assertEqual((code, rows[0].get("node")), (0, node), (rows, err))
        return rows[0]

    def _plan_review(self, state_dir: str, ho_dir: Path, rev_id: str, role: str) -> None:
        self._intake_plan(state_dir, ho_dir, rev_id, {
            "item_ref": rev_id, "repo": REPO, "acceptance": ["review"], "risk_tier": "high", "handed_at": HANDED_AT,
            "kind": "review", "data_level": "local_only", "base_sha": BASE_SHA, "review_role": role,
            "writer_node": {"id": "w", "type": "implement", "risk": "high", "actual_family": "openai", "mainline": "w"},
        })

    def _add_review(self, state_dir: str, ho_dir: Path, rev_id: str, role: str) -> dict:
        self._plan_review(state_dir, ho_dir, rev_id, role)
        return self._claim(state_dir, rev_id)

    def _route(self, state_dir: str, node: str, *, exhausted=frozenset()):
        _, snap = _config_bundle(exhausted=exhausted)
        with patch("workro.cli.readings.snapshot", return_value=snap):
            return self._invoke(state_dir, "route", node)

    def _record_seat(self, ledger: Ledger, claim: dict, family: str, *, is_writer=False, submit_commit=None,
                     receipt_commit=None, with_route=True, with_receipt=True, unknown=False, last_resort=False) -> None:
        lane_id, agent, model, acct, _ = MODELS[family]
        common = {"node": claim["node"], "attempt": claim["attempt"], "fence": claim["fence"], "placement": "local",
                  "lane": lane_id, "family": family, "model": model, "account": acct,
                  "node_type": "implement" if is_writer else "review"}
        events = []
        if with_route:
            rev = {"type": "route", "agent": agent, "effort": "high", "single_legal_candidate": True, "reason": "routed", **common}
            if last_resort:
                rev["review_plan"] = json.dumps({"last_resort": True}, sort_keys=True, separators=(",", ":"))
            events.append(rev)
        sub = {"type": "submit", "status": "submitted", "state": "submitted", "sample_ref": f"ctx_{claim['node']}_{claim['fence']}", **common}
        if submit_commit is not None:
            sub["commit"] = submit_commit
        events.append(sub)
        if unknown:
            events.append({"type": "unknown_submitted", "node": claim["node"], "attempt": claim["attempt"], "fence": claim["fence"]})
        elif with_receipt:
            rec = {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": sub["sample_ref"], **common}
            if receipt_commit is not None:
                rec["commit"] = receipt_commit
            events.append(rec)
        ledger.append_many(events)

    def _seed_real_run(self, *, r2_p_kwargs=None, r3_writer_commit=COMMIT_3, extra_writer=False):
        self._case += 1
        base = self.root / f"c{self._case}"
        state_dir, cfg_dir, ho_dir, home_dir, tmp_dir = (Path(os.path.realpath(str(base / n))) for n in ("state", "cfg", "ho", "home", "tmp"))
        for p in (state_dir, cfg_dir, ho_dir, home_dir, tmp_dir):
            p.mkdir(parents=True, exist_ok=True)
        docs, _ = _config_bundle()
        for name, doc in docs.items():
            (cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")
        write_synthetic_repo_policy(cfg_dir, REPO)
        self._env = {"HOME": str(home_dir), "TMPDIR": str(tmp_dir), "WORKRO_CONFIG_DIR": str(cfg_dir), "WORKRO_STATE_DIR": str(state_dir)}
        sd = str(state_dir)
        if extra_writer:
            nodes = [impl_node("w", ["src/app.py"], risk="high", plan_sha=PLAN_SHA),
                     impl_node("w2", ["src/other.py"], risk="normal", plan_sha=PLAN_SHA),
                     dict(review_node("rev2-p", ["w", "w2"], risk="high", review_of="w"), review_role="blind_primary"),
                     dict(review_node("rev2-s", ["w"], risk="high", review_of="w"), review_role="blind_secondary"),
                     dict(review_node("rev2-sec", ["w"], risk="high", review_of="w"), review_role="security")]
            self._intake_plan(sd, ho_dir, "split-1", {
                "item_ref": "split-1", "repo": REPO, "acceptance": ["checks pass"], "risk_tier": "high",
                "handed_at": HANDED_AT, "kind": "implement", "data_level": "local_only", "base_sha": BASE_SHA, "draft_split": nodes})
        else:
            self._intake_plan(sd, ho_dir, "w", {
                "item_ref": "w", "repo": REPO, "acceptance": ["checks pass"], "risk_tier": "high",
                "handed_at": HANDED_AT, "kind": "implement", "data_level": "local_only", "base_sha": BASE_SHA,
                "source": {"plan_sha256": PLAN_SHA, "approval": "workro-run:w"}, "owned_files": ["src/app.py"]})
        ledger = Ledger(sd)
        if extra_writer:
            self._record_seat(ledger, self._claim(sd, "w2"), "anthropic", is_writer=True, receipt_commit=COMMIT_1)
        w1 = self._claim(sd, "w")
        self._record_seat(ledger, w1, "anthropic", is_writer=True, receipt_commit=COMMIT_1)
        ledger.append({"type": "reject", "node": "w", "attempt": w1["attempt"], "fence": w1["fence"], "reason": "review_rework"})
        w2 = self._claim(sd, "w")
        self._record_seat(ledger, w2, "openai", is_writer=True, receipt_commit=COMMIT_2)
        r2p = self._claim(sd, "rev2-p") if extra_writer else self._add_review(sd, ho_dir, "rev2-p", "blind_primary")
        self._record_seat(ledger, r2p, "google", **({"submit_commit": COMMIT_2, "last_resort": True} if r2_p_kwargs is None else r2_p_kwargs))
        r2s = self._claim(sd, "rev2-s") if extra_writer else self._add_review(sd, ho_dir, "rev2-s", "blind_secondary")
        self._record_seat(ledger, r2s, "xai", submit_commit=COMMIT_2)
        ledger.append({"type": "reject", "node": "w", "attempt": w2["attempt"], "fence": w2["fence"], "reason": "verify_failed"})
        self._record_seat(ledger, self._claim(sd, "w"), "openai", is_writer=True, receipt_commit=r3_writer_commit)
        return sd, ho_dir, ledger

    def test_a_round_three_second_seat_routes_to_google_or_xai(self) -> None:
        """A: after verify_failed, round-3 second seat gets google or xai, switching when one is exhausted."""
        for exhausted, expected in ((frozenset(), "google"), (frozenset({"google"}), "xai"), (frozenset({"xai"}), "google")):
            with self.subTest(exhausted=sorted(exhausted)):
                sd, ho_dir, ledger = self._seed_real_run()
                self._add_review(sd, ho_dir, "rev3-p", "blind_primary")
                before = cli._scheduler_for(ledger.read_events(), ledger).review_exclusion("rev3-p", now=0)
                self.assertEqual((before["live_sibling"], before["sibling_last_resort"], before["sibling_accounts"]), (False, False, frozenset()))
                c1, r1, e1 = self._route(sd, "rev3-p")
                self.assertEqual((c1, r1[0]["decision"]["family"]), (0, "cursor"), (r1, e1))
                self._add_review(sd, ho_dir, "rev3-s", "blind_secondary")
                c2, r2, e2 = self._route(sd, "rev3-s", exhausted=exhausted)
                self.assertEqual((c2, r2[0].get("routed")), (0, True), (r2, e2))
                self.assertEqual((r2[0]["decision"]["family"], r2[0]["decision"]["account"]), (expected, MODELS[expected][3]))

    def test_b_same_commit_seats_never_share_family_in_either_order(self) -> None:
        """B: two blind seats on the same commit never get the same family, in either routing order."""
        roles = {"rev3-p": "blind_primary", "rev3-s": "blind_secondary"}
        for order in (("rev3-p", "rev3-s"), ("rev3-s", "rev3-p")):
            for commit_on_first in (None, COMMIT_3, COMMIT_3.upper()):
                with self.subTest(order=order, completed=commit_on_first is not None, upper=commit_on_first == COMMIT_3.upper()):
                    sd, ho_dir, ledger = self._seed_real_run()
                    first_claim = self._add_review(sd, ho_dir, order[0], roles[order[0]])
                    c1, r1, e1 = self._route(sd, order[0])
                    self.assertEqual(c1, 0, (r1, e1))
                    fam1 = r1[0]["decision"]["family"]
                    if commit_on_first is not None:
                        self._record_seat(ledger, first_claim, fam1, submit_commit=commit_on_first, with_route=False)
                    self._add_review(sd, ho_dir, order[1], roles[order[1]])
                    c_blk, r_blk, _ = self._route(sd, order[1], exhausted={"cursor", "google", "xai"} - {fam1})
                    self.assertEqual((c_blk, r_blk[0].get("reason")), (1, "no_legal_candidate"))
                    c2, r2, e2 = self._route(sd, order[1])
                    self.assertEqual(c2, 0, (r2, e2))
                    self.assertNotEqual(r2[0]["decision"]["family"], fam1)

    def test_c_incomplete_unknown_missing_commit_and_multi_writer_stay_excluded(self) -> None:
        """C: running, unknown_submitted, missing/non-full commit, or multi-writer siblings keep exclusions."""
        cases = (
            ("still_running", {"submit_commit": COMMIT_2, "with_receipt": False}, COMMIT_3, False),
            ("unknown_submitted", {"submit_commit": COMMIT_2, "unknown": True}, COMMIT_3, False),
            ("no_submit_commit", {"receipt_commit": COMMIT_2}, COMMIT_3, False),
            ("short_submit_commit", {"submit_commit": "2" * 7}, COMMIT_3, False),
            ("zero_submit_commit", {"submit_commit": "0" * 40}, COMMIT_3, False),
            ("missing_writer_commit", {"submit_commit": COMMIT_2}, None, False),
            ("several_writers", {"submit_commit": COMMIT_2}, COMMIT_3, True),
        )
        for label, r2_kw, w3_commit, extra_w in cases:
            with self.subTest(label=label):
                sd, ho_dir, ledger = self._seed_real_run(r2_p_kwargs=r2_kw, r3_writer_commit=w3_commit, extra_writer=extra_w)
                self._add_review(sd, ho_dir, "rev3-p", "blind_primary")
                detail = cli._scheduler_for(ledger.read_events(), ledger).review_exclusion("rev3-p", now=0)
                self.assertIn("google", detail["excluded"])
                self.assertTrue(detail["live_sibling"])
                code, rows, _ = self._route(sd, "rev3-p", exhausted={"cursor", "xai"})
                self.assertEqual((code, rows[0].get("reason")), (1, "no_legal_candidate"))
                self.assertIn({"cand": "agy-local/gemini-2.5-pro", "reason": "writer_family"}, rows[0]["excluded"])

    def test_d_round_two_and_round_three_approvals_do_not_make_two_for_round_three(self) -> None:
        """D: one approval on round-2 commit plus one on round-3 commit does not pass round-3 acceptance."""
        base = self.root / "case_d"
        repo_dir, state_dir = base / "repo", os.path.realpath(str(base / "state"))
        for p in (repo_dir, Path(state_dir), base / "home"):
            p.mkdir(parents=True)
        git_env = git_identity_env(base / "home", isolate_config=True)
        git = lambda cwd, *a: subprocess.run(["git", *a], cwd=cwd, env=git_env, check=True, text=True, capture_output=True).stdout.strip()
        git(repo_dir, "init", "-q", "-b", "main")
        (repo_dir / "src").mkdir()
        tips = []
        for idx, text in enumerate(("x = 0\n", "x = 2\n", "x = 3\n")):
            (repo_dir / "src" / "app.py").write_text(text, encoding="utf-8")
            git(repo_dir, "add", ".")
            git(repo_dir, "commit", "-q", "-m", f"rev-{idx}")
            tips.append(git(repo_dir, "rev-parse", "HEAD"))
        base_sha, tip2, tip3 = tips
        ledger = Ledger(state_dir)
        ledger.append_many([
            {"type": "submit", "node": "w", "node_type": "implement", "attempt": 1, "fence": 1, "status": "submitted",
             "state": "submitted", "family": "openai", "model": "gpt-5.4", "sample_ref": "ctx_w", "repo": REPO,
             "sha": base_sha, "worktree_path": str(repo_dir), "risk": "high"},
            {"type": "receipt", "node": "w", "node_type": "implement", "attempt": 1, "fence": 1, "status": "completed",
             "state": "completed", "exit_code": 0, "family": "openai", "model": "gpt-5.4", "sample_ref": "ctx_w", "commit": tip3},
        ])
        for nid, fam, tip in (("rev2-p", "google", tip2), ("rev3-p", "xai", tip3), ("rev3-sec", "cursor", tip3)):
            model = MODELS[fam][2]
            diff_sha, diff_text, err = accept.compute_diff_sha256(repo_dir, base_sha, tip)
            self.assertIsNone(err)
            audit = {"session": f"s-{nid}", "node": nid, "repo": REPO, "base": base_sha, "tip": tip, "diff_sha256": diff_sha,
                     "commands": [{"command": f"git diff {base_sha}..{tip}", "exit_code": 0, "stdout": diff_text}],
                     "model_identity": {"requested": model, "served": model, "swapped": False}}
            self.assertTrue(accept.capture_review_audit(
                ledger=ledger, node=nid, session=f"s-{nid}", repo=REPO, base_sha=base_sha, tip_sha=tip, diff_sha256=diff_sha,
                audit_argv=["audit", "--dump"], runner=lambda *a, _d=json.dumps(audit), **kw: accept.CommandResult(0, _d, ""),
            ).ok)
            rwt = base / f"wt-{nid}"
            subprocess.run(["git", "clone", "-q", "--no-local", "--no-hardlinks", str(repo_dir), str(rwt)], env=git_env, check=True)
            git(rwt, "checkout", "-q", "--detach", tip)
            (rwt / "verdict.json").write_text(json.dumps({"repo": REPO, "base": base_sha, "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}), encoding="utf-8")
            self.assertTrue(accept.accept_worker_result(ledger=ledger, worker_path=rwt, repo=REPO, base_sha=base_sha, owned_files=[],
                                                        node=nid, readonly=True, verdict_file="verdict.json", expected_tip=tip, node_type="review").ok)
        policy = {"repo": REPO, "verify_commands": [[sys.executable, "-c", "pass"]]}
        for nodes, reason in ((["rev2-p", "rev3-p", "rev3-sec"], "stale_tip"), (["rev3-p", "rev3-sec"], "insufficient_high_risk_reviews")):
            res = accept.accept_worker_result(ledger=ledger, worker_path=repo_dir, repo=REPO, base_sha=base_sha,
                                              owned_files=["src/app.py"], node="w", risk="high", review_nodes=nodes, repo_policy=policy)
            self.assertEqual((res.ok, res.reason), (False, reason))

    def test_e_security_seat_unchanged_on_rows_of_a(self) -> None:
        """E: the security seat gets the exact same exclusion and routing result on the rows of A."""
        sd, ho_dir, ledger = self._seed_real_run()
        p3 = self._add_review(sd, ho_dir, "rev3-p", "blind_primary")
        self.assertEqual(self._route(sd, "rev3-p")[0], 0)
        s3 = self._add_review(sd, ho_dir, "rev3-s", "blind_secondary")
        self.assertEqual(self._route(sd, "rev3-s")[0], 0)
        self._plan_review(sd, ho_dir, "rev3-sec", "security")
        pending = cli._scheduler_for(ledger.read_events(), ledger).review_exclusion("rev3-sec", now=0)
        self.assertEqual(pending["reason"], "blind_reviews_pending")
        self.assertEqual((pending["blocked"], pending["excluded"], pending["latest_excluded"],
                          pending["live_sibling"], pending["sibling_last_resort"], pending["sibling_accounts"]),
                         (True, frozenset({"openai", "anthropic"}), frozenset({"openai"}), False, False, frozenset()))
        self._record_seat(ledger, p3, "cursor", submit_commit=COMMIT_3, with_route=False)
        self._record_seat(ledger, s3, "google", submit_commit=COMMIT_3, with_route=False)
        self._claim(sd, "rev3-sec")
        ready = cli._scheduler_for(ledger.read_events(), ledger).review_exclusion("rev3-sec", now=0)
        self.assertEqual((ready["blocked"], ready["excluded"], ready["latest_excluded"],
                          ready["live_sibling"], ready["sibling_last_resort"], ready["sibling_accounts"]),
                         (False, frozenset({"openai", "anthropic", "cursor", "google"}),
                          frozenset({"openai", "cursor", "google"}), True, False, frozenset({"acct-cur-1", "acct-goog-1"})))
        code, rows, err = self._route(sd, "rev3-sec")
        self.assertEqual((code, rows[0]["decision"]["family"]), (0, "xai"), (rows, err))


if __name__ == "__main__":
    unittest.main()
