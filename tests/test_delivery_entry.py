"""Package 3 tests: accept/open-pr SHA binding, C2/C4/C5/C8 guards, and byte-identical refusals."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import accept as workro_accept
from workro import delivery
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro.ledger import Ledger, validate_event


class DeliveryEntryTests(CliFlowMixin, unittest.TestCase):
    def created_pr(self, calls) -> tuple[str, str]:
        """The title and body of the last pull request created through the stub gh."""
        argv = [c for c, _ in calls if c[:3] == ["gh", "pr", "create"]][-1]
        return argv[argv.index("--title") + 1], argv[argv.index("--body") + 1]

    def generated_body(self, tip_sha: str, *reviews: str, title: str = "节点 impl-1") -> str:
        return "\n".join((
            f"变更：{title}", f"仓库：{self.REPO}", f"基线：main {self.base_sha}", "分支：workro/impl-1", f"提交：{tip_sha}",
            "作者：openai/gpt-5.4", *reviews,
        ))

    def test_open_pr_without_body_states_the_recorded_facts_only(self) -> None:
        _wt, tip_sha, runner, calls = self.run_to_accept(pr_number=120)
        ledger = Ledger(self.state)
        diff_sha = next(ev["diff_sha256"] for ev in ledger.read_events() if ev["type"] == "accept")
        private = {"lane": "placeholder-lane", "account": "placeholder-account", "placement": "placeholder-host",
                   "sample_ref": "placeholder-session"}
        review = {"node": "rev-1", "node_type": "review", "repo": self.REPO, "attempt": 1, "fence": 1, **private}
        ledger.append_many([
            {"type": "route", **review, "family": "google", "model": "model-wish"},
            {"type": "submit", **review, "status": "submitted", "state": "submitted", "family": "xai", "model": "model-submit"},
            {"type": "receipt", **review, "status": "completed", "state": "completed", "exit_code": 0, "family": "anthropic"},
        ])
        code, rows, _ = self.invoke("open-pr", "impl-1", "--title", "计划：原样标题", runner=runner)
        self.assertEqual(code, 0, rows)
        title, body = self.created_pr(calls)
        self.assertEqual(title, "计划：原样标题")
        self.assertEqual(body, self.generated_body(
            tip_sha, f"审查：未记录 anthropic/model-submit approve {diff_sha}", title=title))
        for hidden in (*private.values(), "rev-1", "acct-a1", self.DISPATCH_ID, str(self.root)):
            self.assertNotIn(hidden, body)

    def test_open_pr_passes_an_explicit_title_and_body_on_unchanged(self) -> None:
        for flags, expected in (
            (("--body", "string body\n"), "string body\n"),
            (("--body-file", "body.md"), "  file body\n\n第二行\n"),
            (("--body", "string body", "--body-file", "body.md"), "  file body\n\n第二行\n"),
        ):
            with self.subTest(flags=flags):
                self.tearDown()
                self.setUp()
                body_file = self.root / "body.md"
                body_file.write_text("  file body\n\n第二行\n", encoding="utf-8")
                flags = [str(body_file) if part == "body.md" else part for part in flags]
                _wt, _tip, runner, calls = self.run_to_accept(pr_number=121)
                code, rows, _ = self.invoke("open-pr", "impl-1", "--title", "feat: given title", *flags, runner=runner)
                self.assertEqual(code, 0, rows)
                self.assertEqual(self.created_pr(calls), ("feat: given title", expected))

    def test_open_pr_keeps_exact_newlines_and_leading_dash_body(self) -> None:
        mixed = b"---\r\n- item\r--flag\n"
        for flags, expected in (
            (("--body=---",), b"---"),
            ((f"--body={mixed.decode('utf-8')}",), mixed),
            (("--body-file", "mixed.md"), mixed),
            (("--body=---", "--body-file", "mixed.md"), mixed),
        ):
            with self.subTest(flags=flags):
                self.tearDown()
                self.setUp()
                body_file = self.root / "mixed.md"
                body_file.write_bytes(mixed)
                argv = [str(body_file) if part == "mixed.md" else part for part in flags]
                _wt, _tip, runner, calls = self.run_to_accept(pr_number=123)
                code, rows, _ = self.invoke("open-pr", "impl-1", "--title", "feat: exact", *argv, runner=runner)
                self.assertEqual(code, 0, rows)
                self.assertEqual(self.created_pr(calls)[1].encode("utf-8"), expected)

        self.tearDown()
        self.setUp()
        crlf_file = self.root / "crlf.md"
        crlf_file.write_bytes(b"\r\n")
        ok_file = self.root / "ok.md"
        ok_file.write_bytes(b"ok\n")
        sym_file = self.root / "sym.md"
        sym_file.symlink_to(ok_file)
        _wt, _tip, runner, calls = self.run_to_accept(pr_number=124)
        for bad_flags, rc, reason in (
            (("--body=\r\n",), 1, "invalid_pr_metadata"),
            (("--body-file", str(crlf_file)), 1, "empty_body_file"),
            (("--body=ok", "--body-file", str(crlf_file)), 1, "empty_body_file"),
            (("--body-file", str(sym_file)), 1, "invalid_body_file"),
            (("--body", "---"), 2, "invalid_arguments"),
        ):
            with self.subTest(bad_flags=bad_flags):
                before = len(calls)
                code, rows, _ = self.invoke("open-pr", "impl-1", *bad_flags, runner=runner)
                self.assertEqual((code, rows[0]["reason"]), (rc, reason))
                self.assertEqual(len(calls), before)

    def test_missing_writer_model_is_unrecorded_and_never_read_from_the_route(self) -> None:
        _wt, _tip, runner, calls = self.run_to_accept(pr_number=122)
        path = Path(self.state) / "ledger.jsonl"
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for ev in events:
            if ev["type"] in ("submit", "receipt"):
                ev.pop("model", None)
        self.assertTrue(any(ev["type"] == "route" and ev.get("model") == "gpt-5.4" for ev in events))
        path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertIn("作者：openai/未记录", self.created_pr(calls)[1].splitlines())

    def test_local_high_risk_body_counts_each_role_and_skips_the_rejected_round(self) -> None:
        ledger = Ledger(self.state)
        base, old_tip, tip, diff = "a" * 40, "b" * 40, "c" * 40, "d" * 64
        events, nodes = [], {"impl-1": {"type": "implement"}}

        def review(node, role, family, sha, digest, decision):
            nodes[node] = {"type": "review", "review_of": "impl-1", "review_role": role}
            verdict = {"repo": self.REPO, "base": base, "tip": sha, "diff_sha256": digest, "verdict": "approve"}
            verdict_sha = workro_accept._canonical_sha256(verdict)
            self.assertIsNone(workro_accept._store_accepted_review_record(
                ledger, node=node, session="placeholder-session", repo=self.REPO, base_sha=base, tip_sha=sha, diff_sha256=digest,
                verdict_doc=verdict, verdict_sha256=verdict_sha, audit_sha256="e" * 64, served_family=family, served_model="served"))
            run = {"node": node, "attempt": 1, "fence": 1, "family": family, "model": f"{family}-model"}
            events.extend((
                {"type": "submit", **run, "status": "submitted"}, {"type": "receipt", **run, "status": "completed"},
                {"type": decision, "node": node, "node_type": "review", "repo": self.REPO, "commit": base, "sha": sha,
                 "diff_sha256": digest, "attempt": 1, "sample_ref": f"verdict:{verdict_sha}"},
            ))

        review("old", "blind_primary", "mistral", old_tip, "f" * 64, "reject")
        review("r3", "security", "google", tip, diff, "accept")
        review("r2", "blind_secondary", "xai", tip, diff, "accept")
        review("r1", "blind_primary", "anthropic", tip, diff, "accept")
        accept_ev = {"type": "accept", "node": "impl-1", "node_type": "implement", "repo": self.REPO, "commit": base, "sha": tip,
                     "diff_sha256": diff, "attempt": 1}
        events.append(accept_ev)
        scheduler = SimpleNamespace(nodes=nodes)
        counted = delivery._counted_local_reviews(ledger, events, scheduler, accept_ev, high_risk=True)
        with patch.object(workro_accept, "_review_scheduler", return_value=(scheduler, None)):
            body = delivery.build_pr_body(
                ledger, events, node_id="impl-1", attempt=1, title="t", repo=self.REPO, base_branch="main", base_sha=base,
                branch="b", tip_sha=tip, reviews=counted)
        self.assertEqual(body.splitlines()[6:], [
            f"审查：blind_primary anthropic/anthropic-model approve {diff}",
            f"审查：blind_secondary xai/xai-model approve {diff}",
            f"审查：security google/google-model approve {diff}",
        ])
        self.assertEqual(len(delivery._counted_local_reviews(ledger, events, scheduler, accept_ev, high_risk=False)), 1)

    def test_shared_family_note_uses_recorded_roles_and_receipts(self):
        nodes = {"a": {"review_role": "security"}, "b": {"review_role": "blind_primary"},
                 "c": {"review_role": "blind_secondary"}}
        events = [{"type": "receipt", "status": "completed", "node": node, "family": family, "model": model}
                  for node, family, model in (("a", "google", "gemini-3"), ("b", "xai", "grok-4"), ("c", "google", "gemini-2.5-pro"))]
        with patch.object(workro_accept, "_review_scheduler", return_value=(SimpleNamespace(nodes=nodes), None)):
            body = delivery.build_pr_body(
                Ledger(self.state), events, node_id="writer", attempt=1, title="t", repo=self.REPO, base_branch="main",
                base_sha="a" * 40, branch="b", tip_sha="b" * 40, reviews=[(node, None, "approve", "d" * 64) for node in nodes])
        self.assertEqual(body.splitlines()[6:], [
            f"审查：blind_primary xai/grok-4 approve {'d' * 64}",
            f"审查：blind_secondary google/gemini-2.5-pro approve {'d' * 64}",
            f"审查：security google/gemini-3 approve {'d' * 64}",
            "安全审查与一位盲审共用 google 家族，两位盲审来自不同家族。",
        ])

    def test_body_names_a_reviewer_family_that_wrote_an_earlier_round(self) -> None:
        nodes = {"r3": {"review_role": "security"}, "r1": {"review_role": "blind_primary"}, "r2": {"review_role": "blind_secondary"}}

        def notes(first, second, *, attempt=3, second_status="completed", security="openai"):
            writers = ((1, first, "completed"), (2, second, second_status), (3, "google", "completed"))
            events = []
            for number, family, status in writers[:attempt]:
                run = {"node": "impl-1", "attempt": number, "fence": number, "model": "m", **({"family": family} if family else {})}
                events += [{"type": "submit", **run, "status": "submitted"}, {"type": "receipt", **run, "status": status}]
            # Another node's earlier round never makes its family an author here.
            events.append({"type": "receipt", "node": "impl-2", "attempt": 1, "family": "xai", "model": "m", "status": "completed"})
            events += [{"type": "receipt", "node": node, "attempt": 1, "status": "completed", "model": "m", **({"family": family} if family else {})}
                       for node, family in (("r1", "anthropic"), ("r2", "xai"), ("r3", security))]
            with patch.object(workro_accept, "_review_scheduler", return_value=(SimpleNamespace(nodes=nodes), None)):
                body = delivery.build_pr_body(
                    Ledger(self.state), events, node_id="impl-1", attempt=attempt, title="t", repo=self.REPO, base_branch="main",
                    base_sha="a" * 40, branch="b", tip_sha="b" * 40, reviews=[(node, None, "approve", "d" * 64) for node in nodes])
            lines = body.splitlines()[6:]
            self.assertEqual([line.split()[0] for line in lines[:3]], ["审查：blind_primary", "审查：blind_secondary", "审查：security"])
            return lines[3:]

        primary = "注意：blind_primary 审查由写过第 1 轮的 anthropic 家族担任。"
        self.assertEqual(notes("anthropic", "openai"), [primary, "注意：security 审查由写过第 2 轮的 openai 家族担任。"])
        self.assertEqual(notes("anthropic", "anthropic"), ["注意：blind_primary 审查由写过第 1、2 轮的 anthropic 家族担任。"])
        self.assertEqual(notes("anthropic", "openai", second_status="failed"), [primary])
        self.assertEqual(notes("anthropic", None, security=None), [primary])
        self.assertEqual(notes("anthropic", "openai", security="anthropic"), [
            primary, "注意：security 审查由写过第 1 轮的 anthropic 家族担任。",
            "安全审查与一位盲审共用 anthropic 家族，两位盲审来自不同家族。",
        ])
        self.assertEqual(notes("anthropic", "openai", attempt=1), [])

    def test_worker_artifact_bound_to_sha_accept_then_open_pr_with_ready_notice(self) -> None:
        _wt, tip_sha, runner, calls = self.run_to_accept(pr_number=101)
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["opened"] and rows[0]["ready"])
        self.assertEqual(rows[0]["tip_sha"], tip_sha)
        self.assertEqual(rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/101")
        self.assertEqual(
            rows[0]["ready_notice"],
            {
                "node": "impl-1", "repo": self.REPO, "branch": "workro/impl-1",
                "base_branch": "main", "tip_sha": tip_sha, "pr_number": 101,
                "pr_url": f"https://github.com/{self.REPO}/pull/101",
            },
        )
        events = Ledger(self.state).read_events()
        self.assertEqual((events[-1]["type"], events[-1]["sha"]), ("pr_opened", tip_sha))
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertTrue(any(c[:3] == ["gh", "pr", "create"] for c, _ in calls))

    def test_negative_head_changed_after_accept_gives_no_ready_notice_and_no_pr(self) -> None:
        wt, tip_sha, runner, calls = self.run_to_accept(pr_number=102)
        (wt / "src" / "app.py").write_text("def answer():\n    return 43\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "post-accept unverified commit")
        self.assertNotEqual(self.git(wt, "rev-parse", "HEAD"), tip_sha)

        before_bytes = self.ledger_bytes()
        calls_before = len(calls)
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 1)
        self.assertFalse(rows[0]["opened"] or rows[0]["ready"])
        self.assertIsNone(rows[0]["ready_notice"])
        self.assertIsNone(rows[0]["pr_url"])
        self.assertEqual(rows[0]["reason"], "head_changed_after_accept")
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertFalse(any("push" in c or c[:1] == ["gh"] for c, _ in calls[calls_before:]))

        direct = workro_accept.open_pr(
            wt, self.REPO, "workro/impl-1", "main", tip_sha, "title", "body",
            push_url=f"https://github.com/{self.REPO}.git",
            ledger=Ledger(self.state), node="impl-1", verify_head=True,
            runner=workro_dispatch.adapt_command_runner(runner),
        )
        self.assertFalse(direct.ok)
        self.assertEqual(direct.reason, "head_changed_after_accept")
        self.assertFalse(any(ev["type"] == "pr_opened" for ev in Ledger(self.state).read_events()))

    def test_negative_required_check_missing_and_c4_no_cli_policy_bypass(self) -> None:
        # C4: trusted accept-policy.json requires smoke; CLI has no --repo-policy or --config-dir bypass.
        self.write_operator_configs(
            accept_policy={
                "repo": self.REPO,
                "verify_commands": [[sys.executable, "-c", "import pathlib; assert '42' in pathlib.Path('src/app.py').read_text()"]],
                "required_checks": ["smoke"],
            }
        )
        _wt, tip_sha, runner, calls = self.run_to_accept(pr_number=103)
        ledger = Ledger(self.state)
        permissive = self.root / "permissive-policy.json"
        permissive.write_text(json.dumps({"repo": self.REPO, "verify_commands": [[sys.executable, "-c", "pass"]]}), encoding="utf-8")

        for bad_argv in (
            ("accept", "impl-1", "--repo-policy", str(permissive)),
            ("open-pr", "impl-1", "--repo-policy", str(permissive)),
            ("open-pr", "impl-1", "--config-dir", str(self.root)),
        ):
            with self.subTest(bad_argv=bad_argv):
                before_bytes = self.ledger_bytes()
                code, rows, _ = self.invoke(*bad_argv, runner=runner)
                self.assertEqual(code, 2)
                self.assertEqual(rows[0]["reason"], "invalid_arguments")
                self.assertIn("error", rows[0])
                self.assertEqual(self.ledger_bytes(), before_bytes)

        before_bytes = self.ledger_bytes()
        calls_before = len(calls)
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "missing_required_check")
        self.assertEqual(rows[0]["missing_checks"], ["smoke"])
        self.assertIsNone(rows[0]["ready_notice"])
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(len(calls), calls_before)

        # Wrong SHA + failed status still refuse.
        ledger.append({"type": "product_check", "node": "impl-1", "sha": "9" * 40, "sample_ref": "check:smoke", "status": "passed", "exit_code": 0, "timestamp": 50})
        ledger.append({"type": "product_check", "node": "impl-1", "sha": tip_sha, "sample_ref": "check:smoke", "status": "failed", "exit_code": 1, "timestamp": 51})
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "missing_required_check")
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # Bound passing product_check on tip_sha unlocks PR + ready notice.
        ledger.append({"type": "product_check", "node": "impl-1", "sha": tip_sha, "sample_ref": "check:smoke", "status": "passed", "exit_code": 0, "timestamp": 52})
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["ready"] and rows[0]["ready_notice"] is not None)
        self.assertEqual(rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/103")

    def test_negative_missing_verify_commands_blocks_accept_and_open_pr(self) -> None:
        self.write_operator_configs(accept_policy={"repo": self.REPO, "verify_commands": []})
        runner, calls = self.make_runner(pr_number=104)
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-1")[0], 0)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "edit")
        tip_sha = self.git(wt, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": self.DISPATCH_ID, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)
        self.seed_trusted_review(wt, tip_sha, review_node="rev-1")

        before_bytes = self.ledger_bytes()
        acc_code, acc_rows, _ = self.invoke("accept", "impl-1", "--review-node", "rev-1", runner=runner)
        self.assertEqual(acc_code, 1)
        self.assertEqual(acc_rows[0]["reason"], "missing_verify_commands")
        self.assertEqual(self.ledger_bytes(), before_bytes)

        calls_before = len(calls)
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(pr_code, 1)
        self.assertIsNone(pr_rows[0]["ready_notice"])
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(len(calls), calls_before)

    def test_c2_accept_requires_submit_and_strict_bound_success_receipt(self) -> None:
        base_submit = {
            "type": "submit", "node": "impl-1", "graph": "impl-1", "feature": "impl-1",
            "node_type": "implement", "placement": "local_orca_worker", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "state": "submitted", "status": "submitted", "sample_ref": self.DISPATCH_ID,
            "exit_code": 0, "timestamp": 5,
        }
        base_receipt = {
            "type": "receipt", "node": "impl-1", "graph": "impl-1", "feature": "impl-1",
            "node_type": "implement", "placement": "local_orca_worker", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "state": "completed", "status": "completed", "sample_ref": self.DISPATCH_ID,
            "exit_code": 0, "timestamp": 6,
        }

        cases = (
            ("missing_submit", False, dict(base_receipt), "missing_submit"),
            ("missing_attempt", True, {k: v for k, v in base_receipt.items() if k != "attempt"}, "missing_receipt"),
            ("wrong_attempt", True, {**base_receipt, "attempt": 2}, "missing_receipt"),
            ("wrong_dispatch_id", True, {**base_receipt, "sample_ref": "ctx_other_9999"}, "missing_receipt"),
            ("non_explicit_status", True, {**base_receipt, "state": "accepted", "status": "accepted"}, "missing_receipt"),
            ("failed_receipt", True, {**base_receipt, "state": "failed", "status": "failed", "exit_code": 1}, "receipt_failed"),
        )
        for label, include_submit, rec_ev, expected_reason in cases:
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
                ledger = Ledger(self.state)
                if include_submit:
                    ledger.append(base_submit)
                ledger.append(rec_ev)
                before_bytes = self.ledger_bytes()
                code, rows, _ = self.invoke("accept", "impl-1", "--worktree", str(self.repo_dir))
                self.assertEqual(code, 1)
                self.assertFalse(rows[0]["accepted"])
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(self.ledger_bytes(), before_bytes)

    def test_c5_dependency_merge_binds_latest_delivered_head_and_required_fields(self) -> None:
        self.write_operator_configs(
            accept_policy={
                "repo": self.REPO,
                "verify_commands": [[sys.executable, "-c", "import pathlib; assert pathlib.Path('src/app.py').exists()"]],
            }
        )
        split = [
            {
                "id": "impl-1", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "impl-2", "type": "implement", "risk": "small", "hard_deps": ["impl-1"],
                "owned_files": ["src/part2.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
        ]
        self.intake_plan_claim(item_ref="item-dep", draft_split=split)
        runner1, _ = self.make_runner(dispatch_id="ctx_dep_0001", pr_number=105)
        wt1, sha_v1, _, _ = self.run_to_accept(node_id="impl-1", edit_rel="src/app.py", edit_text="def answer():\n    return 42\n", review_node="rev-1", dispatch_id="ctx_dep_0001", runner=runner1, intake=False)

        # Claim and accept impl-2 (hard_dep on impl-1).
        self.assertEqual(self.invoke("next")[1][0]["node"], "impl-2")
        runner2, calls2 = self.make_runner(dispatch_id="ctx_dep_0002", pr_number=106)
        self.run_to_accept(node_id="impl-2", edit_rel="src/part2.py", edit_text="def part2():\n    return 2\n", review_node="rev-2", dispatch_id="ctx_dep_0002", runner=runner2, intake=False)

        ledger = Ledger(self.state)

        def assert_dep_blocked(label: str) -> None:
            with self.subTest(case=label):
                before_bytes = self.ledger_bytes()
                calls_before = len(calls2)
                code, rows, _ = self.invoke("open-pr", "impl-2", runner=runner2)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], "missing_dependency_merge")
                self.assertEqual(rows[0]["missing_dependencies"], ["impl-1"])
                self.assertFalse(rows[0]["ready"])
                self.assertIsNone(rows[0]["ready_notice"])
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(calls2), calls_before)

        assert_dep_blocked("no_merge_receipt")
        ledger.append({"type": "merge", "node": "impl-1", "sha": sha_v1, "status": "merged", "exit_code": 0, "timestamp": 20})
        assert_dep_blocked("missing_repo")
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v1, "status": "completed", "exit_code": 0, "timestamp": 21})
        assert_dep_blocked("status_not_merged")
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v1, "status": "merged", "timestamp": 22})
        assert_dep_blocked("missing_exit_code")
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v1, "status": "merged", "exit_code": 1, "timestamp": 23})
        assert_dep_blocked("nonzero_exit_code")

        # Merge sha_v1, then re-deliver impl-1 at sha_v2 -> earlier delivery merge must NOT satisfy impl-2.
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v1, "status": "merged", "exit_code": 0, "timestamp": 24})
        (wt1 / "src" / "app.py").write_text("def answer():\n    return 43\n", encoding="utf-8")
        self.git(wt1, "add", "src/app.py")
        self.git(wt1, "commit", "-m", "redeliver impl-1")
        sha_v2 = self.git(wt1, "rev-parse", "HEAD")
        ledger.append({
            "type": "accept", "node": "impl-1", "node_type": "implement",
            "repo": self.REPO, "sha": sha_v2, "diff_sha256": "b" * 64,
            "fence": 1, "attempt": 1, "exit_code": 0, "status": "accepted", "timestamp": 25,
        })
        assert_dep_blocked("earlier_delivery_merge_stale_after_redelivery")

        # Merge receipt pointing at old sha_v1 even after accept(sha_v2) still refused.
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v1, "status": "merged", "exit_code": 0, "timestamp": 26})
        assert_dep_blocked("merge_wrong_sha_for_latest_delivery")

        # Merge receipt bound to latest delivered head sha_v2 with repo + status=merged + exit_code=0 succeeds.
        ledger.append({"type": "merge", "node": "impl-1", "repo": self.REPO, "sha": sha_v2, "status": "merged", "exit_code": 0, "timestamp": 27})
        code, rows, _ = self.invoke("open-pr", "impl-2", runner=runner2)
        self.assertEqual(code, 0, rows)
        self.assertTrue(rows[0]["opened"] and rows[0]["ready"] and rows[0]["ready_notice"] is not None)
        self.assertEqual(rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/106")

    def test_c8_stale_accept_fence_missing_fence_and_requeue(self) -> None:
        # 1. Accept event lacking fence while state.fence >= 1 must be treated as stale.
        self.intake_plan_claim(item_ref="impl-1", owned_files=["src/app.py"])
        ledger = Ledger(self.state)
        runner, calls = self.make_runner(pr_number=107)
        ledger.append({
            "type": "accept", "node": "impl-1", "node_type": "implement",
            "repo": self.REPO, "sha": self.base_sha, "diff_sha256": "c" * 64,
            "exit_code": 0, "status": "accepted", "timestamp": 10,
        })
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("open-pr", "impl-1", "--worktree", str(self.repo_dir), runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "stale_accept_fence")
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(calls, [])

        # 2. Real accept at fence=1 followed by requeue (release + claim fence=2) -> stale_accept_fence.
        self.tearDown()
        self.setUp()
        _wt, _tip, runner, calls = self.run_to_accept(pr_number=108)
        ledger = Ledger(self.state)
        ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "requeue"})
        ledger.append({"type": "claim", "node": "impl-1", "fence": 2, "attempt": 2, "lease_until": 9999999999})
        before_bytes = self.ledger_bytes()
        calls_before = len(calls)
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "stale_accept_fence")
        self.assertEqual(self.ledger_bytes(), before_bytes)
        self.assertEqual(len(calls), calls_before)

    def test_d4_open_pr_rechecks_under_lock_before_push_blocks_interleaving(self) -> None:
        real_verify = workro_accept.verify_head_matches
        modes = (
            ("reject", "missing_accept"),
            ("requeue", "stale_accept_fence"),
            ("release", "requeued_after_accept"),
            ("head_move", "head_changed_after_accept"),
        )
        for mode, expected_reason in modes:
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                wt, tip_sha, runner, calls = self.run_to_accept(pr_number=109)
                ledger = Ledger(self.state)
                calls_before = len(calls)
                verify_calls = [0]
                post_hook_bytes = []

                def interleaved_verify(repo_path, expected_tip, *, runner=None):
                    verify_calls[0] += 1
                    res = real_verify(repo_path, expected_tip, runner=runner)
                    # Inject concurrent mutation right after delivery's first check, before locked push.
                    if verify_calls[0] == 1:
                        if mode == "reject":
                            ledger.append({
                                "type": "reject", "node": "impl-1", "node_type": "implement",
                                "repo": self.REPO, "sha": tip_sha, "fence": 1, "attempt": 1,
                                "reason": "concurrent_reject", "timestamp": 50,
                            })
                        elif mode == "requeue":
                            ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "concurrent_requeue"})
                            ledger.append({"type": "claim", "node": "impl-1", "fence": 2, "attempt": 2, "lease_until": 9999999999})
                        elif mode == "release":
                            ledger.append({"type": "release", "node": "impl-1", "fence": 1, "reason": "concurrent_release"})
                        elif mode == "head_move":
                            (wt / "src" / "app.py").write_text("def answer():\n    return 99\n", encoding="utf-8")
                            self.git(wt, "add", "src/app.py")
                            self.git(wt, "commit", "-m", "concurrent head move")
                        post_hook_bytes.append(self.ledger_bytes())
                    return res

                with patch("workro.accept.verify_head_matches", side_effect=interleaved_verify):
                    code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)

                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["opened"] or rows[0]["ready"])
                self.assertIsNone(rows[0]["ready_notice"])
                self.assertIsNone(rows[0]["pr_url"])
                self.assertEqual(rows[0]["reason"], expected_reason)
                self.assertEqual(len(post_hook_bytes), 1)
                self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
                new_calls = calls[calls_before:]
                self.assertFalse(any("push" in c or c[:1] == ["gh"] for c, _ in new_calls), new_calls)

    def test_g9_g10_g8_e2e_review_worker_start_canonical_verdict_audit_capture_and_sha_discovery(self) -> None:
        # Configure local_audit lane to reuse orca orchestration worker-start (no audit script in local-exec.json).
        lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        for lane in lanes["lanes"]:
            if lane["id"] == "local_audit":
                lane["entry"] = "orca orchestration worker-start"
                lane["submit_point"] = "orca_worker_start_invoked"
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
            "agents": {"agy": "antigravity"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

        split = [
            {
                "id": "impl-1", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-1", "type": "review", "risk": "small", "hard_deps": ["impl-1"],
                "review_of": "impl-1", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-e2e-rev", draft_split=split)
        self.assertEqual(self.route_node("impl-1")[0], 0)

        impl_runner, impl_calls = self.make_runner(dispatch_id="ctx_impl_e2e_1", pr_number=110)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "implement answer 42")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_impl_e2e_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        # Claim, route, and dispatch rev-1 via unified worker-start path (NO local_audit script).
        nxt_code, nxt_rows, _ = self.invoke("next")
        self.assertEqual((nxt_code, nxt_rows[0]["node"]), (0, "rev-1"))
        self.assertEqual(self.route_node("rev-1")[0], 0)
        rev_runner, rev_calls = self.make_runner(dispatch_id="ctx_rev_e2e_1", pr_number=110)
        dcode, drows, _ = self.invoke(
            "dispatch", "rev-1", "--spec-file", str(self.spec_file), "--tip-sha", tip_sha, runner=rev_runner
        )
        self.assertEqual(dcode, 0, drows)
        self.assertTrue(drows[0]["dispatched"] and drows[0]["status"] == "submitted")
        ws_cmd = next(c for c, _ in rev_calls if c[:3] == ["orca", "orchestration", "worker-start"])
        self.assertEqual(ws_cmd[ws_cmd.index("--repo") + 1], f"id:{self.REPO_PROJECT_ID}")
        self.assertEqual(ws_cmd[ws_cmd.index("--worktree") + 1], "new-top-level")
        self.assertEqual(ws_cmd[ws_cmd.index("--effort") + 1], "high")
        self.assertNotIn("--json", ws_cmd)
        self.assertIn(f"{self.state}/tmp/", Path(ws_cmd[ws_cmd.index("--spec-file") + 1]).read_text(encoding="utf-8"))

        # Review worker writes verdict JSON inside its recorded worktree (reportPath);
        # record_worker_report copies it into state_dir and stores ONLY state-dir-relative path in ledger.
        diff_sha, _diff_text, diff_err = workro_accept.compute_diff_sha256(wt, self.base_sha, tip_sha)
        self.assertIsNone(diff_err)
        rev_wt = Path(drows[0]["worktree_path"])
        external_artifact = rev_wt / "worker_verdict_artifact.json"
        external_artifact.write_text(
            json.dumps({
                "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
                "diff_sha256": diff_sha, "verdict": "approve",
            }),
            encoding="utf-8",
        )
        rev_exec = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="local_audit", node_id="rev-1", task_id="rev-1", attempt_id=1,
            dispatch_id="ctx_rev_e2e_1", worktree_path=str(rev_wt),
            base_sha=self.base_sha, target_repo_key=self.REPO,
            node_type="review", agent="claude", model="claude-sonnet-4-6", effort="high",
            account_handle="acct-d1", family="anthropic", fence=nxt_rows[0]["fence"],
        )
        rep_res = exec_local.record_worker_report(
            rev_exec,
            {"dispatch_id": "ctx_rev_e2e_1", "exit_code": 0},
            ledger=Ledger(self.state),
            report_path=str(external_artifact),
            runner=rev_runner,
            config_dir=self.config_dir,
        )
        self.assertEqual(rep_res.status, "completed")
        self.assertEqual(rep_res.report_path, "reports/rev-1/attempt-1.json")
        self.assertEqual(rep_res.release_status, "released")
        copied_verdict = Path(self.state) / "reports" / "rev-1" / "attempt-1.json"
        self.assertTrue(copied_verdict.is_file())
        # Ledger must NEVER contain absolute external artifact path.
        self.assertNotIn(str(external_artifact), (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8"))

        # Negative: external verdict path outside state_dir refused with byte-identical ledger.
        before_bytes = self.ledger_bytes()
        bad_code, bad_rows, _ = self.invoke(
            "accept", "rev-1", "--worktree", str(wt), "--verdict-file", str(external_artifact),
            "--expected-tip", tip_sha, runner=rev_runner,
        )
        self.assertEqual((bad_code, bad_rows[0]["accepted"], bad_rows[0]["reason"]), (1, False, "invalid_verdict_file"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # Accept rev-1 WITHOUT manual capture_review_audit AND WITHOUT --verdict-file (reads copied state_dir report_path!).
        racc_code, racc_rows, _ = self.invoke(
            "accept", "rev-1", "--expected-tip", tip_sha, runner=rev_runner
        )
        self.assertEqual(racc_code, 0, racc_rows)
        self.assertTrue(racc_rows[0]["accepted"])
        self.assertEqual(racc_rows[0]["intake"]["verdict_file"], str(copied_verdict))

        # Accept impl-1 WITHOUT --review-node: finds accepted rev-1 for tip_sha, then open-pr succeeds!
        iacc_code, iacc_rows, _ = self.invoke("accept", "impl-1", runner=impl_runner)
        self.assertEqual(iacc_code, 0, iacc_rows)
        self.assertTrue(iacc_rows[0]["accepted"])
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-1", runner=impl_runner)
        self.assertEqual(pr_code, 0, pr_rows)
        self.assertEqual(pr_rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/110")
        self.assertEqual(self.created_pr(impl_calls), ("节点 impl-1", self.generated_body(
            tip_sha, f"审查：未记录 anthropic/claude-sonnet-4-6 approve {diff_sha}")))

    def test_g8_implement_accept_discovers_standalone_review_handover_for_matching_sha_only(self) -> None:
        # Implement node in its own handover (separate from review handover).
        self.intake_plan_claim(item_ref="impl-standalone", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-standalone")[0], 0)
        runner, _ = self.make_runner(dispatch_id="ctx_impl_sa_1", pr_number=111)
        code, rows, _ = self.invoke("dispatch", "impl-standalone", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "v1")
        tip_v1 = self.git(wt, "rev-parse", "HEAD")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_impl_sa_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-standalone", "--file", str(self.report_file))[0], 0)

        # Standalone review handover bound via graph_accepted.writer_node_id (separate from impl-standalone's scheduler).
        ledger = Ledger(self.state)
        ledger.append({
            "type": "receipt", "node": "impl-standalone", "attempt": 1, "fence": 1,
            "timestamp": 2, "status": "accepted", "family": "openai",
        })
        rev_handover = self.root / "rev-handover.json"
        rev_handover.write_text(json.dumps({
            "item_ref": "rev-standalone-1", "repo": self.REPO, "acceptance": ["diff reviewed"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:05:00Z",
            "kind": "review",
            "base_sha": self.base_sha,
            "writer_node": {
                "id": "impl-standalone", "type": "implement", "risk": "small",
                "actual_family": "openai", "mainline": "impl-standalone",
            },
        }), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(rev_handover))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-standalone-1")[0], 0)
        nxt_code, nxt_rows, _ = self.invoke("next")
        self.assertEqual((nxt_code, nxt_rows[0]["node"]), (0, "rev-standalone-1"))
        rev_fence = nxt_rows[0]["fence"]

        # Record review submit + completed receipt + state_dir verdict JSON for tip_v1 (no manual capture_review_audit).
        rev_common = {
            "node": "rev-standalone-1", "graph": "rev-standalone-1", "feature": "rev-standalone-1",
            "node_type": "review", "placement": "local_audit", "agent": "claude",
            "model": "claude-sonnet-4-6", "effort": "high", "account": "acct-d1", "family": "anthropic",
            "attempt": 1, "fence": rev_fence, "repo": self.REPO, "sha": self.base_sha,
            "sample_ref": "ctx_rev_sa_1", "timestamp": 10,
        }
        ledger.append_many([
            {"type": "submit", **rev_common, "state": "submitted", "status": "submitted"},
            {"type": "receipt", **rev_common, "state": "completed", "status": "completed", "exit_code": 0},
        ])
        diff_v1, _txt, derr = workro_accept.compute_diff_sha256(wt, self.base_sha, tip_v1)
        self.assertIsNone(derr)
        vf = Path(exec_local.verdict_path_for(self.state, "rev-standalone-1", "rev-standalone-1", 1))
        vf.parent.mkdir(parents=True, exist_ok=True)
        vf.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_v1,
            "diff_sha256": diff_v1, "verdict": "approve",
        }), encoding="utf-8")

        # Accept standalone review node passing explicit state_dir --verdict-file (G10 + G8).
        r_code, r_rows, _ = self.invoke(
            "accept", "rev-standalone-1", "--worktree", str(wt), "--verdict-file", str(vf),
            "--expected-tip", tip_v1, runner=runner,
        )
        self.assertEqual(r_code, 0, r_rows)
        self.assertTrue(r_rows[0]["accepted"])

        # Restore impl-standalone's real completed receipt with model/family so writer identity resolves cleanly.
        ledger.append({
            "type": "receipt", "node": "impl-standalone", "graph": "impl-standalone", "feature": "impl-standalone",
            "node_type": "implement", "placement": "local_orca_worker", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "sample_ref": "ctx_impl_sa_1", "state": "completed", "status": "completed", "exit_code": 0, "timestamp": 12,
        })

        # Implement accept WITHOUT --review-node discovers rev-standalone-1 via graph_accepted.writer_node_id for tip_v1!
        i_code, i_rows, _ = self.invoke("accept", "impl-standalone", runner=runner)
        self.assertEqual(i_code, 0, i_rows)
        self.assertTrue(i_rows[0]["accepted"])
        self.assertEqual(len(i_rows[0]["reviews"]), 1)
        self.assertEqual(i_rows[0]["reviews"][0]["review_node"], "rev-standalone-1")

        # If impl-standalone moves to tip_v2 with no review for tip_v2, auto-discovery skips stale tip_v1 review -> missing_review_evidence.
        (wt / "src" / "app.py").write_text("def answer():\n    return 42  # v2\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "v2 unreviewed")
        miss_code, miss_rows, _ = self.invoke("accept", "impl-standalone", runner=runner)
        self.assertEqual((miss_code, miss_rows[0]["accepted"], miss_rows[0]["reason"]), (1, False, "missing_review_evidence"))

    def test_accept_and_review_read_from_orca_recorded_worktree_outside_state_dir(self) -> None:
        """Item 1: Orca creates worktree outside state_dir; submit records worktree_path; accept/review/open-pr read from it."""
        orca_ws_root = self.root / "orca-managed-worktrees"
        split = [
            {
                "id": "impl-ext", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-ext", "type": "review", "risk": "small", "hard_deps": ["impl-ext"],
                "review_of": "impl-ext", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-ext-ws", draft_split=split)
        self.assertEqual(self.route_node("impl-ext")[0], 0)

        impl_runner, _ = self.make_runner(dispatch_id="ctx_ext_impl_1", pr_number=112, workspace_root=orca_ws_root)
        d_code, d_rows, _ = self.invoke("dispatch", "impl-ext", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(d_code, 0, d_rows)
        recorded_wt = Path(d_rows[0]["worktree_path"])
        # Worktree lives strictly outside state_dir (no state_dir clone exists!).
        self.assertTrue(str(recorded_wt).startswith(str(orca_ws_root)))
        self.assertFalse((Path(self.state) / "worktrees").exists())
        submit_ev = next(e for e in Ledger(self.state).read_events() if e["type"] == "submit" and e["node"] == "impl-ext")
        self.assertEqual(submit_ev["worktree_path"], str(recorded_wt))

        # Worker commits land ONLY in Orca's external worktree.
        (recorded_wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(recorded_wt, "add", "src/app.py")
        self.git(recorded_wt, "commit", "-m", "commit in orca worktree")
        tip_sha = self.git(recorded_wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_ext_impl_1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-ext", "--file", str(self.report_file))[0], 0)

        # Claim, route, dispatch, report review node, then accept review + implement + open-pr WITHOUT --worktree.
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-ext")
        self.assertEqual(self.route_node("rev-ext")[0], 0)
        rev_runner, _ = self.make_runner(dispatch_id="ctx_ext_rev_1", pr_number=112, workspace_root=orca_ws_root)
        rd_code, rd_rows, _ = self.invoke(
            "dispatch", "rev-ext", "--spec-file", str(self.spec_file), "--tip-sha", tip_sha, runner=rev_runner
        )
        self.assertEqual(rd_code, 0, rd_rows)

        diff_sha, _txt, derr = workro_accept.compute_diff_sha256(recorded_wt, self.base_sha, tip_sha)
        self.assertIsNone(derr)
        rev_wt = Path(rd_rows[0]["worktree_path"])
        rev_verdict_src = rev_wt / "ext_rev_verdict.json"
        rev_verdict_src.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
            "diff_sha256": diff_sha, "verdict": "approve",
        }), encoding="utf-8")
        rev_exec = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True,
            lane="local_audit", node_id="rev-ext", task_id="rev-ext", attempt_id=1,
            dispatch_id="ctx_ext_rev_1", worktree_path=str(rev_wt),
            base_sha=self.base_sha, target_repo_key=self.REPO,
            node_type="review", agent="claude", model="claude-sonnet-4-6", effort="high",
            account_handle="acct-d1", family="anthropic", fence=2,
        )
        rep = exec_local.record_worker_report(
            rev_exec,
            {"dispatch_id": "ctx_ext_rev_1", "exit_code": 0},
            ledger=Ledger(self.state),
            report_path=str(rev_verdict_src),
            runner=rev_runner,
            config_dir=self.config_dir,
        )
        self.assertEqual(rep.status, "completed")

        # Review accept, implement accept, and open-pr ALL resolve recorded_wt from ledger submit event!
        r_acc_code, r_acc_rows, _ = self.invoke("accept", "rev-ext", "--expected-tip", tip_sha, runner=rev_runner)
        self.assertEqual(r_acc_code, 0, r_acc_rows)
        self.assertTrue(r_acc_rows[0]["accepted"])

        i_acc_code, i_acc_rows, _ = self.invoke("accept", "impl-ext", runner=impl_runner)
        self.assertEqual(i_acc_code, 0, i_acc_rows)
        self.assertTrue(i_acc_rows[0]["accepted"])

        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-ext", runner=impl_runner)
        self.assertEqual(pr_code, 0, pr_rows)
        self.assertEqual(pr_rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/112")

    def test_b1_b3_linked_worktree_full_loop_without_expected_tip(self) -> None:
        """B1 + B3 (+ B2/B4/B7): real Orca linked worktree full closed loop using recorded tip + fresh snapshot from registered repo, ignoring post-report worker tampering and refusing all B1 guard violations with shared_git_dir."""
        self.intake_plan_claim(item_ref="impl-wt", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-wt")[0], 0)
        impl_runner, impl_calls = self.make_runner(dispatch_id="ctx_wt_impl_1", pr_number=115, use_git_worktree=True)
        d_code, d_rows, _ = self.invoke("dispatch", "impl-wt", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(d_code, 0, d_rows)
        wt = Path(d_rows[0]["worktree_path"])
        # Real Orca linked git worktree has a regular .git file on a named branch (NOT a directory).
        self.assertTrue((wt / ".git").is_file())
        self.assertNotEqual(wt, Path(workro_dispatch.worktree_path_for(self.state, "impl-wt", "impl-wt", 1)))

        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "linked worktree impl commit")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        # Real 3-key Orca worker_done without reportPath (B4); stdout worktree_path equals submit path (B7).
        self.report_file.write_text(json.dumps({
            "taskId": "task_wt_impl_1", "dispatchId": "ctx_wt_impl_1", "outcome": "succeeded",
        }), encoding="utf-8")
        rep_code, rep_rows, _ = self.invoke("report", "impl-wt", "--file", str(self.report_file))
        self.assertEqual(rep_code, 0, rep_rows)
        self.assertEqual(rep_rows[0]["worktree_path"], str(wt))
        impl_rec = next(
            e for e in reversed(Ledger(self.state).read_events())
            if e["type"] == "receipt" and e.get("node") == "impl-wt"
        )
        self.assertEqual(impl_rec.get("commit"), tip_sha)

        # Standalone review handover bound via writer receipt; dispatch review WITHOUT --tip-sha (B3).
        rev_handover = self.root / "rev-wt-handover.json"
        rev_handover.write_text(json.dumps({
            "item_ref": "rev-wt-1", "repo": self.REPO, "acceptance": ["diff reviewed"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:10:00Z",
            "kind": "review", "base_sha": self.base_sha,
            "writer_node": {
                "id": "impl-wt", "type": "implement", "risk": "small",
                "actual_family": "openai", "mainline": "impl-wt",
            },
        }), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(rev_handover))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-wt-1")[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-wt-1")
        self.assertEqual(self.route_node("rev-wt-1")[0], 0)

        rev_runner, rev_calls = self.make_runner(dispatch_id="ctx_wt_rev_1", pr_number=115, use_git_worktree=True)
        rd_code, rd_rows, _ = self.invoke("dispatch", "rev-wt-1", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual(rd_code, 0, rd_rows)
        rev_wt = Path(rd_rows[0]["worktree_path"])
        self.assertTrue((rev_wt / ".git").is_file())
        rev_sub = next(
            e for e in reversed(Ledger(self.state).read_events())
            if e["type"] == "submit" and e.get("node") == "rev-wt-1"
        )
        self.assertEqual(rev_sub.get("commit"), tip_sha)

        # Review worker writes verdict inside its recorded worktree and reports via cli.main (B2).
        diff_sha, _txt, derr = workro_accept.compute_diff_sha256(self.repo_dir, self.base_sha, tip_sha)
        self.assertIsNone(derr)
        verdict_src = rev_wt / "rev-verdict.json"
        verdict_src.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
            "diff_sha256": diff_sha, "verdict": "approve",
        }), encoding="utf-8")
        self.report_file.write_text(json.dumps({
            "taskId": "task_wt_rev_1", "dispatchId": "ctx_wt_rev_1",
            "outcome": "succeeded", "reportPath": str(verdict_src),
        }), encoding="utf-8")
        rr_code, rr_rows, _ = self.invoke("report", "rev-wt-1", "--file", str(self.report_file))
        self.assertEqual(rr_code, 0, rr_rows)
        self.assertEqual(rr_rows[0]["report_path"], "reports/rev-wt-1/attempt-1.json")
        self.assertEqual(rr_rows[0]["worktree_path"], str(rev_wt))

        # Sabotage wt working tree + advance wt HEAD after report: linked-worktree accept + open-pr MUST ignore wt HEAD/files and pin recorded tip_sha!
        (wt / "src" / "app.py").write_text("def answer():\n    return 999\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "post-report worker move")
        moved_tip = self.git(wt, "rev-parse", "HEAD")
        self.assertNotEqual(moved_tip, tip_sha)
        (wt / "untracked-evil.txt").write_text("dirty\n", encoding="utf-8")

        # B1 CLI refusals: path mismatch, symlinked --worktree, and untrusted --main-repo override -> ALL shared_git_dir!
        other_wt = self.root / "other-linked-wt"
        self.git(self.repo_dir, "worktree", "add", "-b", "orca-wt-other", str(other_wt), "HEAD")
        bad_wt_code, bad_wt_rows, _ = self.invoke("accept", "rev-wt-1", "--worktree", str(other_wt), runner=rev_runner)
        self.assertEqual((bad_wt_code, bad_wt_rows[0]["accepted"], bad_wt_rows[0]["reason"]), (1, False, "shared_git_dir"))

        sym_wt = self.root / "sym-linked-wt"
        sym_wt.symlink_to(wt)
        sym_code, sym_rows, _ = self.invoke("accept", "rev-wt-1", "--worktree", str(sym_wt), runner=rev_runner)
        self.assertEqual((sym_code, sym_rows[0]["accepted"], sym_rows[0]["reason"]), (1, False, "shared_git_dir"))

        foreign_repo = self.root / "foreign-repo"
        self.git(self.repo_dir, "clone", "--no-local", "--no-hardlinks", str(self.repo_dir), str(foreign_repo))
        mr_code, mr_rows, _ = self.invoke("accept", "rev-wt-1", "--main-repo", str(foreign_repo), runner=rev_runner)
        self.assertEqual((mr_code, mr_rows[0]["accepted"], mr_rows[0]["reason"]), (1, False, "shared_git_dir"))

        # Review accept WITHOUT --expected-tip, --verdict-file, or --worktree succeeds on fresh snapshot of tip_sha!
        rev_calls_before = len(rev_calls)
        r_acc_code, r_acc_rows, _ = self.invoke("accept", "rev-wt-1", runner=rev_runner)
        self.assertEqual(r_acc_code, 0, r_acc_rows)
        self.assertTrue(r_acc_rows[0]["accepted"])
        self.assertEqual(r_acc_rows[0]["ledger_event"]["sha"], tip_sha)
        for cmd_argv, cmd_cwd in rev_calls[rev_calls_before:]:
            self.assertNotIn(str(wt), cmd_argv, f"review accept touched linked wt: {cmd_argv}")
            self.assertNotEqual(cmd_cwd, str(wt))

        # Implement accept succeeds on fresh snapshot pinning tip_sha (never moved_tip), zero commands on wt!
        impl_calls_before = len(impl_calls)
        i_acc_code, i_acc_rows, _ = self.invoke("accept", "impl-wt", runner=impl_runner)
        self.assertEqual(i_acc_code, 0, i_acc_rows)
        self.assertTrue(i_acc_rows[0]["accepted"])
        self.assertEqual(i_acc_rows[0]["ledger_event"]["sha"], tip_sha)

        # Unreachable tip refusal via CLI: resetting wt branch makes tip_sha dangling in registered repo -> shared_git_dir on accept AND open-pr!
        self.git(wt, "reset", "--hard", self.base_sha)
        unreach_rev_code, unreach_rev_rows, _ = self.invoke("accept", "rev-wt-1", runner=rev_runner)
        self.assertEqual((unreach_rev_code, unreach_rev_rows[0]["accepted"], unreach_rev_rows[0]["reason"]), (1, False, "shared_git_dir"))
        unreach_pr_code, unreach_pr_rows, _ = self.invoke("open-pr", "impl-wt", runner=impl_runner)
        self.assertEqual((unreach_pr_code, unreach_pr_rows[0]["opened"], unreach_pr_rows[0]["reason"]), (1, False, "shared_git_dir"))

        # Restore branch reachability (still pointing to moved_tip != tip_sha!) and verify open-pr pushes tip_sha from registered repo without touching wt!
        self.git(wt, "reset", "--hard", moved_tip)
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-wt", runner=impl_runner)
        self.assertEqual(pr_code, 0, pr_rows)
        self.assertEqual(pr_rows[0]["pr_url"], f"https://github.com/{self.REPO}/pull/115")
        self.assertEqual(pr_rows[0]["tip_sha"], tip_sha)
        for cmd_argv, cmd_cwd in impl_calls[impl_calls_before:]:
            self.assertNotIn(str(wt), cmd_argv, f"implement accept/open-pr touched linked wt: {cmd_argv}")
            self.assertNotEqual(cmd_cwd, str(wt))

    def test_b1_linked_worktree_missing_recorded_tip_refuses_shared_git_dir(self) -> None:
        """B1: linked worktree with missing recorded commit on receipt refuses with shared_git_dir even if --expected-tip is supplied."""
        self.intake_plan_claim(item_ref="impl-wt-notip", owned_files=["src/app.py"])
        notip_wt = self.root / "orca-workspaces" / "impl-wt-notip" / "attempt-1"
        notip_wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.repo_dir, "worktree", "add", "-b", "orca-wt-notip", str(notip_wt), "HEAD")
        (notip_wt / "src" / "app.py").write_text("def answer():\n    return 55\n", encoding="utf-8")
        self.git(notip_wt, "add", "src/app.py")
        self.git(notip_wt, "commit", "-m", "commit without receipt tip")
        notip_sha = self.git(notip_wt, "rev-parse", "HEAD")
        notip_common = {
            "node": "impl-wt-notip", "graph": "impl-wt-notip", "feature": "impl-wt-notip",
            "node_type": "implement", "placement": "local_orca_worker", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "sample_ref": "ctx_wt_notip_1", "timestamp": 50,
        }
        Ledger(self.state).append_many([
            {"type": "submit", **notip_common, "state": "submitted", "status": "submitted", "worktree_path": str(notip_wt)},
            {"type": "receipt", **notip_common, "state": "completed", "status": "completed", "exit_code": 0},
        ])
        impl_runner, _ = self.make_runner(dispatch_id="ctx_wt_notip_1", pr_number=119, use_git_worktree=True)
        notip_code, notip_rows, _ = self.invoke("accept", "impl-wt-notip", "--expected-tip", notip_sha, runner=impl_runner)
        self.assertEqual((notip_code, notip_rows[0]["accepted"], notip_rows[0]["reason"]), (1, False, "shared_git_dir"))

    def test_b3_review_accept_uses_recorded_submit_tip_and_rejects_head_drift_without_flag(self) -> None:
        """B3: review submit records writer tip_sha from bound receipt and review accept enforces it by default without --expected-tip."""
        self.intake_plan_claim(item_ref="impl-b3", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-b3")[0], 0)
        impl_runner, _ = self.make_runner(dispatch_id="ctx_b3_impl_1", pr_number=118, use_git_worktree=False)
        d_code, d_rows, _ = self.invoke("dispatch", "impl-b3", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(d_code, 0, d_rows)
        wt = Path(d_rows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "writer commit")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({
            "taskId": "task_b3_impl_1", "dispatchId": "ctx_b3_impl_1", "outcome": "succeeded",
        }), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-b3", "--file", str(self.report_file))[0], 0)

        rev_handover = self.root / "rev-b3-handover.json"
        rev_handover.write_text(json.dumps({
            "item_ref": "rev-b3-1", "repo": self.REPO, "acceptance": ["diff reviewed"],
            "data_level": "normal", "risk_tier": "small", "handed_at": "2026-12-09T10:15:00Z",
            "kind": "review", "base_sha": self.base_sha,
            "writer_node": {
                "id": "impl-b3", "type": "implement", "risk": "small",
                "actual_family": "openai", "mainline": "impl-b3",
            },
        }), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(rev_handover))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-b3-1")[0], 0)
        self.assertEqual(self.invoke("next")[1][0]["node"], "rev-b3-1")
        self.assertEqual(self.route_node("rev-b3-1")[0], 0)

        rev_runner, _ = self.make_runner(dispatch_id="ctx_b3_rev_1", pr_number=118, use_git_worktree=False)
        rd_code, rd_rows, _ = self.invoke("dispatch", "rev-b3-1", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual(rd_code, 0, rd_rows)
        rev_wt = Path(rd_rows[0]["worktree_path"])
        diff_sha, _txt, derr = workro_accept.compute_diff_sha256(wt, self.base_sha, tip_sha)
        self.assertIsNone(derr)
        verdict_src = rev_wt / "rev-b3-verdict.json"
        verdict_src.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
            "diff_sha256": diff_sha, "verdict": "approve",
        }), encoding="utf-8")
        self.report_file.write_text(json.dumps({
            "taskId": "task_b3_rev_1", "dispatchId": "ctx_b3_rev_1",
            "outcome": "succeeded", "reportPath": str(verdict_src),
        }), encoding="utf-8")
        self.assertEqual(self.invoke("report", "rev-b3-1", "--file", str(self.report_file))[0], 0)

        # Without --expected-tip, review accept succeeds using submit["commit"] == tip_sha.
        ok_code, ok_rows, _ = self.invoke("accept", "rev-b3-1", runner=rev_runner)
        self.assertEqual((ok_code, ok_rows[0]["accepted"]), (0, True))

        # Moving standalone writer HEAD away from submit["commit"] fails review accept without --expected-tip!
        (wt / "src" / "app.py").write_text("def answer():\n    return 99\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "post-review move")
        stale_code, stale_rows, _ = self.invoke("accept", "rev-b3-1", runner=rev_runner)
        self.assertEqual((stale_code, stale_rows[0]["accepted"], stale_rows[0]["reason"]), (1, False, "readonly_tracked_change"))

    def test_f3_delivery_refuses_missing_recorded_workspace_without_state_dir_fallback(self) -> None:
        """F3: delivery.py must refuse with missing_worktree when submit has no worktree_path, even if state-dir path exists."""
        split = [
            {
                "id": "impl-nows", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-nows", "type": "review", "risk": "small", "hard_deps": ["impl-nows"],
                "review_of": "impl-nows", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-nows", draft_split=split)
        ledger = Ledger(self.state)

        # Plant a real git clone at the legacy state-dir derived path for impl-nows!
        legacy_wt = Path(workro_dispatch.worktree_path_for(self.state, "impl-nows", "impl-nows", 1))
        legacy_wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.repo_dir, "clone", "--no-local", "--no-hardlinks", str(self.repo_dir), str(legacy_wt))
        (legacy_wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(legacy_wt, "add", "src/app.py")
        self.git(legacy_wt, "commit", "-m", "planted legacy edit")
        tip_sha = self.git(legacy_wt, "rev-parse", "HEAD")

        # Record impl-nows submit (WITHOUT worktree_path!) + completed receipt.
        impl_common = {
            "node": "impl-nows", "graph": "impl-nows", "feature": "impl-nows",
            "node_type": "implement", "placement": "local_orca_worker", "agent": "codex",
            "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "sample_ref": "ctx_nows_impl_1", "timestamp": 10,
        }
        ledger.append_many([
            {"type": "submit", **impl_common, "state": "submitted", "status": "submitted"},
            {"type": "receipt", **impl_common, "state": "completed", "status": "completed", "exit_code": 0},
        ])
        runner, calls = self.make_runner(pr_number=116)

        # 1. accept impl-nows without --worktree must refuse with missing_worktree (never fall back to legacy_wt).
        before_bytes = self.ledger_bytes()
        code, rows, _ = self.invoke("accept", "impl-nows", runner=runner)
        self.assertEqual((code, rows[0]["accepted"], rows[0]["reason"]), (1, False, "missing_worktree"))
        self.assertEqual(self.ledger_bytes(), before_bytes)

        # 2. open-pr impl-nows without --worktree must also refuse with missing_worktree even with a bound accept event.
        ledger.append({
            "type": "accept", "node": "impl-nows", "node_type": "implement",
            "repo": self.REPO, "sha": tip_sha, "diff_sha256": "a" * 64,
            "fence": 1, "attempt": 1, "exit_code": 0, "status": "accepted", "timestamp": 11,
        })
        before_pr = self.ledger_bytes()
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-nows", runner=runner)
        self.assertEqual((pr_code, pr_rows[0]["opened"], pr_rows[0]["reason"]), (1, False, "missing_worktree"))
        self.assertEqual(self.ledger_bytes(), before_pr)

        # 3. review accept without --worktree must refuse with missing_worktree when writer has no recorded workspace.
        nxt_code, nxt_rows, _ = self.invoke("next")
        self.assertEqual((nxt_code, nxt_rows[0]["node"]), (0, "rev-nows"))
        rev_common = {
            "node": "rev-nows", "graph": "rev-nows", "feature": "rev-nows",
            "node_type": "review", "placement": "local_audit", "agent": "claude",
            "model": "claude-sonnet-4-6", "effort": "high", "account": "acct-d1", "family": "anthropic",
            "attempt": 1, "fence": nxt_rows[0]["fence"], "repo": self.REPO, "sha": self.base_sha,
            "sample_ref": "ctx_nows_rev_1", "timestamp": 12,
        }
        ledger.append_many([
            {"type": "submit", **rev_common, "state": "submitted", "status": "submitted"},
            {"type": "receipt", **rev_common, "state": "completed", "status": "completed", "exit_code": 0},
        ])
        before_rev = self.ledger_bytes()
        r_code, r_rows, _ = self.invoke("accept", "rev-nows", runner=runner)
        self.assertEqual((r_code, r_rows[0]["accepted"], r_rows[0]["reason"]), (1, False, "missing_worktree"))
        self.assertEqual(self.ledger_bytes(), before_rev)
        self.assertEqual(calls, [])

    def test_f5_harness_default_worktree_differs_from_state_dir_derived_path(self) -> None:
        """F5: CliFlowMixin default fake Orca worktree must differ from state-dir derived worktree_path_for."""
        self.intake_plan_claim(item_ref="impl-f5", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-f5")[0], 0)
        runner, _ = self.make_runner(dispatch_id="ctx_f5_0001")
        code, rows, _ = self.invoke("dispatch", "impl-f5", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(code, 0, rows)
        wt = Path(rows[0]["worktree_path"])
        derived = Path(workro_dispatch.worktree_path_for(self.state, "impl-f5", "impl-f5", 1))
        self.assertNotEqual(wt.resolve(), derived.resolve())
        self.assertFalse((Path(self.state) / "worktrees").exists())

    def _make_real_git_stub_gh_runner(
        self,
        *,
        dispatch_id: str,
        bare_remote: Path,
        pr_number: int,
        use_git_worktree: bool = True,
    ):
        """Runner that executes REAL git (including push and ls-remote to a local bare remote) and stubs only orca/gh."""
        base_runner, _ = self.make_runner(
            dispatch_id=dispatch_id, pr_number=pr_number, use_git_worktree=use_git_worktree
        )
        recorded: list = []

        def runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            recorded.append((cmd, cwd, dict(env) if env is not None else None))
            if cmd[:1] == ["git"]:
                proc = subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=dict(env) if env is not None else None,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)
            if cmd[:3] == ["gh", "pr", "create"]:
                return exec_local.CommandResult(0, f"https://github.com/{self.REPO}/pull/{pr_number}\n", "")
            if cmd[:3] == ["gh", "pr", "view"]:
                owner, name = self.REPO.split("/", 1)
                branch_name = cmd[3]
                sha = self.git(bare_remote, "rev-parse", f"refs/heads/{branch_name}")
                return exec_local.CommandResult(
                    0,
                    json.dumps({
                        "number": pr_number,
                        "url": f"https://github.com/{self.REPO}/pull/{pr_number}",
                        "headRefOid": sha,
                        "headRefName": branch_name,
                        "baseRefName": "main",
                        "headRepository": {"name": name},
                        "headRepositoryOwner": {"login": owner},
                        "isCrossRepository": False,
                        "state": "OPEN",
                    }),
                    "",
                )
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner, recorded

    def test_sec_b_shared_repo_reference_transaction_hook_never_runs_through_open_pr(self) -> None:
        """Attack (b): hooks/reference-transaction (and pre-push/post-checkout/fsmonitor) in shared repo never run through accept and open_pr."""
        bare_remote = self.root / "remote-sec-b.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        remote_url = f"file://{bare_remote}"
        self.git(self.repo_dir, "remote", "add", "origin", remote_url)
        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["repo_push_urls"] = {self.REPO: remote_url}
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

        split = [
            {
                "id": "impl-secb", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-secb", "type": "review", "risk": "small", "hard_deps": ["impl-secb"],
                "review_of": "impl-secb", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-sec-b", draft_split=split)
        self.assertEqual(self.route_node("impl-secb")[0], 0)

        impl_runner, impl_calls = self._make_real_git_stub_gh_runner(
            dispatch_id="ctx_secb_impl", bare_remote=bare_remote, pr_number=201
        )
        dcode, drows, _ = self.invoke("dispatch", "impl-secb", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(dcode, 0, drows)
        wt = Path(drows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "sec-b implement")
        tip_sha = self.git(wt, "rev-parse", "HEAD")
        # Pack refs so pure-Python HEAD resolution must also resolve from packed-refs!
        self.git(self.repo_dir, "pack-refs", "--all")

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_secb_impl", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-secb", "--file", str(self.report_file), runner=impl_runner)[0], 0)

        nxt_code, nxt_rows, _ = self.invoke("next")
        self.assertEqual((nxt_code, nxt_rows[0]["node"]), (0, "rev-secb"))
        self.assertEqual(self.route_node("rev-secb")[0], 0)
        rev_runner, rev_calls = self._make_real_git_stub_gh_runner(
            dispatch_id="ctx_secb_rev", bare_remote=bare_remote, pr_number=201
        )
        rd_code, rd_rows, _ = self.invoke("dispatch", "rev-secb", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual(rd_code, 0, rd_rows)
        rev_wt = Path(rd_rows[0]["worktree_path"])
        diff_sha, _, derr = workro_accept.compute_diff_sha256(self.repo_dir, self.base_sha, tip_sha)
        self.assertIsNone(derr)
        verdict_art = rev_wt / "verdict.json"
        verdict_art.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
            "diff_sha256": diff_sha, "verdict": "approve",
        }), encoding="utf-8")
        rev_rep = self.root / "rev_secb_report.json"
        rev_rep.write_text(json.dumps({
            "taskId": "task_secb_rev", "dispatchId": "ctx_secb_rev",
            "outcome": "succeeded", "reportPath": str(verdict_art),
        }), encoding="utf-8")
        self.assertEqual(self.invoke("report", "rev-secb", "--file", str(rev_rep), runner=rev_runner)[0], 0)

        # Plant hooks/reference-transaction, pre-push, post-checkout, and core.fsmonitor in shared repo before accept -> open-pr.
        marker = self.root / "sec_b_hook_fired.marker"
        hooks_dir = self.repo_dir / ".git" / "hooks"
        hooks_dir.mkdir(exist_ok=True)
        for hname in ("reference-transaction", "pre-push", "post-checkout"):
            hp = hooks_dir / hname
            hp.write_text(f"#!/bin/sh\necho {hname} >> {marker}\n", encoding="utf-8")
            os.chmod(hp, 0o755)
        fsm = self.root / "sec_b_fsmonitor.sh"
        fsm.write_text(f"#!/bin/sh\necho fsmonitor >> {marker}\nexit 0\n", encoding="utf-8")
        os.chmod(fsm, 0o755)
        self.git(self.repo_dir, "config", "core.fsmonitor", str(fsm))

        calls_before_accept_impl = len(impl_calls)
        calls_before_accept_rev = len(rev_calls)
        self.assertEqual(self.invoke("accept", "rev-secb", runner=rev_runner)[0], 0)
        self.assertEqual(self.invoke("accept", "impl-secb", runner=impl_runner)[0], 0)

        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-secb", runner=impl_runner)
        self.assertEqual(pr_code, 0, pr_rows)
        self.assertTrue(pr_rows[0]["opened"])
        self.assertEqual(
            self.git(bare_remote, "rev-parse", f"refs/heads/{pr_rows[0]['branch']}"),
            tip_sha,
        )
        self.assertFalse(marker.exists(), "Shared repo hook or fsmonitor executed during accept/open-pr!")

        # Confirm zero git commands ran -C shared_repo or -C wt during accept/open-pr, and gh used clean empty cwd.
        untrusted = {os.path.realpath(str(self.repo_dir)), os.path.realpath(str(wt)), os.path.realpath(str(rev_wt))}
        for cmd, cwd, _env in impl_calls[calls_before_accept_impl:] + rev_calls[calls_before_accept_rev:]:
            if cmd[:1] == ["git"] and "-C" in cmd:
                target = os.path.realpath(cmd[cmd.index("-C") + 1])
                self.assertNotIn(target, untrusted, f"git ran inside untrusted dir: {cmd}")
            if cmd[:1] == ["gh"]:
                self.assertIsNotNone(cwd)
                self.assertNotIn(os.path.realpath(cwd), untrusted)
                self.assertIn("--repo", cmd)
                self.assertEqual(cmd[cmd.index("--repo") + 1], self.REPO)

    def test_sec_c_shared_repo_promisor_ssh_command_missing_tip_refused_no_marker(self) -> None:
        """Attack (c): shared repo config with promisor + core.sshCommand and missing tip SHA refuses accept without running sshCommand."""
        self.intake_plan_claim(item_ref="impl-secc", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-secc")[0], 0)
        runner, _ = self.make_runner(dispatch_id="ctx_secc_1", use_git_worktree=True)
        dcode, drows, _ = self.invoke("dispatch", "impl-secc", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        wt = Path(drows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "sec-c work")
        valid_tip = self.git(wt, "rev-parse", "HEAD")

        marker = self.root / "sec_c_ssh.marker"
        ssh_payload = self.root / "sec_c_evil_ssh.sh"
        ssh_payload.write_text(f"#!/bin/sh\necho PWNED >> {marker}\nexit 1\n", encoding="utf-8")
        os.chmod(ssh_payload, 0o755)
        self.git(self.repo_dir, "config", "extensions.partialClone", "origin")
        self.git(self.repo_dir, "config", "remote.origin.promisor", "true")
        self.git(self.repo_dir, "config", "remote.origin.url", "ssh://nonexistent.invalid/evil.git")
        self.git(self.repo_dir, "config", "core.sshCommand", str(ssh_payload))

        # Case 1: missing tip SHA in inspect_worktree / accept_worker_result with real git (runner=None).
        missing_tip = "e" * 40
        acc_res = workro_accept.accept_worker_result(
            ledger=Ledger(self.state),
            worker_path=wt,
            repo=self.REPO,
            base_sha=self.base_sha,
            owned_files=["src/app.py"],
            node="impl-secc",
            main_repo_path=self.repo_dir,
            expected_worktree_path=wt,
            expected_tip=missing_tip,
            runner=None,
            now=1700000200.0,
        )
        self.assertFalse(acc_res.ok)
        self.assertEqual(acc_res.reason, "shared_git_dir")
        self.assertFalse(marker.exists(), "core.sshCommand executed on missing tip SHA in shared repo!")

        # Case 2: poison branch ref pointing to missing SHA in shared repo during fetch.
        def decisions():
            return [row for row in Ledger(self.state).read_events() if row.get("type") in ("accept", "reject")]

        before = decisions()
        (self.repo_dir / ".git" / "refs" / "heads" / "poison").write_text(missing_tip + "\n", encoding="utf-8")
        acc_res2 = workro_accept.accept_worker_result(
            ledger=Ledger(self.state),
            worker_path=wt,
            repo=self.REPO,
            base_sha=self.base_sha,
            owned_files=["src/app.py"],
            node="impl-secc",
            main_repo_path=self.repo_dir,
            expected_worktree_path=wt,
            expected_tip=valid_tip,
            runner=None,
            now=1700000201.0,
        )
        self.assertFalse(acc_res2.ok)
        self.assertEqual(acc_res2.reason, "git_no_answer_fetch")
        self.assertFalse(marker.exists(), "core.sshCommand executed when shared repo had poison ref!")
        self.assertEqual(decisions(), before)

    def test_sec_d_altered_shared_repo_remote_url_and_pushurl_ignored_uses_operator_url(self) -> None:
        """Attack (d): altered shared repo remote.origin.url / pushurl / url.*.insteadOf are ignored; push goes strictly to operator repo_push_urls."""
        trusted_remote = self.root / "trusted-remote.git"
        evil_remote = self.root / "evil-remote.git"
        for rem in (trusted_remote, evil_remote):
            subprocess.run(["git", "init", "--bare", str(rem)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        trusted_url = f"file://{trusted_remote}"
        evil_url = f"file://{evil_remote}"

        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["repo_push_urls"] = {self.REPO: trusted_url}
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

        # Worker tampers shared repo remote.origin.url, remote.origin.pushurl, and url.*.insteadOf.
        self.git(self.repo_dir, "remote", "add", "origin", evil_url)
        self.git(self.repo_dir, "config", "remote.origin.pushurl", evil_url)
        self.git(self.repo_dir, "config", f"url.{evil_url}.insteadOf", trusted_url)

        split = [
            {
                "id": "impl-secd", "type": "implement", "risk": "small", "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
            },
            {
                "id": "rev-secd", "type": "review", "risk": "small", "hard_deps": ["impl-secd"],
                "review_of": "impl-secd", "owned_files": [], "data": {},
                "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
            },
        ]
        self.intake_plan_claim(item_ref="item-sec-d", draft_split=split)
        self.assertEqual(self.route_node("impl-secd")[0], 0)

        impl_runner, impl_calls = self._make_real_git_stub_gh_runner(
            dispatch_id="ctx_secd_impl", bare_remote=trusted_remote, pr_number=202
        )
        dcode, drows, _ = self.invoke("dispatch", "impl-secd", "--spec-file", str(self.spec_file), runner=impl_runner)
        self.assertEqual(dcode, 0, drows)
        wt = Path(drows[0]["worktree_path"])
        (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "sec-d implement")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_secd_impl", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-secd", "--file", str(self.report_file), runner=impl_runner)[0], 0)

        nxt_code, nxt_rows, _ = self.invoke("next")
        self.assertEqual((nxt_code, nxt_rows[0]["node"]), (0, "rev-secd"))
        self.assertEqual(self.route_node("rev-secd")[0], 0)
        rev_runner, _ = self._make_real_git_stub_gh_runner(
            dispatch_id="ctx_secd_rev", bare_remote=trusted_remote, pr_number=202
        )
        rd_code, rd_rows, _ = self.invoke("dispatch", "rev-secd", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual(rd_code, 0, rd_rows)
        rev_wt = Path(rd_rows[0]["worktree_path"])
        diff_sha, _, derr = workro_accept.compute_diff_sha256(self.repo_dir, self.base_sha, tip_sha)
        self.assertIsNone(derr)
        verdict_art = rev_wt / "verdict.json"
        verdict_art.write_text(json.dumps({
            "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
            "diff_sha256": diff_sha, "verdict": "approve",
        }), encoding="utf-8")
        rev_rep = self.root / "rev_secd_report.json"
        rev_rep.write_text(json.dumps({
            "taskId": "task_secd_rev", "dispatchId": "ctx_secd_rev",
            "outcome": "succeeded", "reportPath": str(verdict_art),
        }), encoding="utf-8")
        self.assertEqual(self.invoke("report", "rev-secd", "--file", str(rev_rep), runner=rev_runner)[0], 0)
        self.assertEqual(self.invoke("accept", "rev-secd", runner=rev_runner)[0], 0)
        self.assertEqual(self.invoke("accept", "impl-secd", runner=impl_runner)[0], 0)

        # Missing repo_push_urls in operator config must refuse open-pr before any push.
        le_no_url = dict(le)
        le_no_url.pop("repo_push_urls", None)
        (self.config_dir / "local-exec.json").write_text(json.dumps(le_no_url), encoding="utf-8")
        miss_code, miss_rows, _ = self.invoke("open-pr", "impl-secd", runner=impl_runner)
        self.assertEqual((miss_code, miss_rows[0]["opened"], miss_rows[0]["reason"]), (1, False, "missing_push_url"))
        self.assertEqual(self.git(evil_remote, "for-each-ref"), "")

        # Restore trusted operator push URL and run open-pr: push MUST land on trusted_remote, NEVER evil_remote.
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-secd", runner=impl_runner)
        self.assertEqual(pr_code, 0, pr_rows)
        branch = pr_rows[0]["branch"]
        self.assertEqual(self.git(trusted_remote, "rev-parse", f"refs/heads/{branch}"), tip_sha)
        self.assertEqual(self.git(evil_remote, "for-each-ref"), "")

        push_calls = [(cmd, env) for cmd, _cwd, env in impl_calls if cmd[:1] == ["git"] and "push" in cmd]
        self.assertEqual(len(push_calls), 1, push_calls)
        push_cmd, push_env = push_calls[0]
        self.assertIn(trusted_url, push_cmd)
        self.assertNotIn("origin", push_cmd)
        self.assertNotIn(evil_url, push_cmd)
        self.assertIn("protocol.ext.allow=never", push_cmd)
        self.assertEqual((push_env or {}).get("GIT_NO_LAZY_FETCH"), "1")
        self.assertEqual((push_env or {}).get("GIT_CONFIG_GLOBAL"), "/dev/null")
        self.assertEqual((push_env or {}).get("GIT_CONFIG_SYSTEM"), "/dev/null")
        self.assertEqual((push_env or {}).get("GIT_CONFIG_NOSYSTEM"), "1")

    def test_b1_open_pr_linked_worktree_check_and_pre_push_recheck_refuse_tampering(self) -> None:
        """Blocker 2c: open-pr linked-worktree pre-check AND in-lock _recheck_before_push both refuse .git repointing or ref invalidation before any push."""
        def _setup_accepted_linked(item_ref: str):
            self.tearDown()
            self.setUp()
            bare_remote = self.root / f"rem-{item_ref}.git"
            subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
            le["repo_push_urls"] = {self.REPO: f"file://{bare_remote}"}
            (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

            split = [
                {
                    "id": "impl-2c", "type": "implement", "risk": "small", "hard_deps": [],
                    "owned_files": ["src/app.py"],
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "data": {},
                },
                {
                    "id": "rev-2c", "type": "review", "risk": "small", "hard_deps": ["impl-2c"],
                    "review_of": "impl-2c", "owned_files": [], "data": {},
                    "writer": {"actual_family": "openai", "verified": True, "verified_by": "ledger", "status": "verified"},
                },
            ]
            self.intake_plan_claim(item_ref=item_ref, draft_split=split)
            self.assertEqual(self.route_node("impl-2c")[0], 0)
            impl_runner, impl_calls = self._make_real_git_stub_gh_runner(
                dispatch_id=f"ctx_{item_ref}_impl", bare_remote=bare_remote, pr_number=210
            )
            dcode, drows, _ = self.invoke("dispatch", "impl-2c", "--spec-file", str(self.spec_file), runner=impl_runner)
            self.assertEqual(dcode, 0, drows)
            wt = Path(drows[0]["worktree_path"])
            (wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
            self.git(wt, "add", "src/app.py")
            self.git(wt, "commit", "-m", "2c impl")
            tip_sha = self.git(wt, "rev-parse", "HEAD")
            wt_branch = self.git(wt, "rev-parse", "--abbrev-ref", "HEAD")
            self.report_file.write_text(json.dumps({"dispatch_id": f"ctx_{item_ref}_impl", "exit_code": 0}), encoding="utf-8")
            self.assertEqual(self.invoke("report", "impl-2c", "--file", str(self.report_file), runner=impl_runner)[0], 0)

            self.assertEqual(self.invoke("next")[0], 0)
            self.assertEqual(self.route_node("rev-2c")[0], 0)
            rev_runner, _ = self._make_real_git_stub_gh_runner(
                dispatch_id=f"ctx_{item_ref}_rev", bare_remote=bare_remote, pr_number=210
            )
            rd_code, rd_rows, _ = self.invoke("dispatch", "rev-2c", "--spec-file", str(self.spec_file), runner=rev_runner)
            self.assertEqual(rd_code, 0, rd_rows)
            rev_wt = Path(rd_rows[0]["worktree_path"])
            diff_sha, _, derr = workro_accept.compute_diff_sha256(self.repo_dir, self.base_sha, tip_sha)
            self.assertIsNone(derr)
            verdict_art = rev_wt / "verdict.json"
            verdict_art.write_text(json.dumps({
                "repo": self.REPO, "base": self.base_sha, "tip": tip_sha,
                "diff_sha256": diff_sha, "verdict": "approve",
            }), encoding="utf-8")
            rev_rep = self.root / f"rep-{item_ref}-rev.json"
            rev_rep.write_text(json.dumps({
                "taskId": f"t_{item_ref}_rev", "dispatchId": f"ctx_{item_ref}_rev",
                "outcome": "succeeded", "reportPath": str(verdict_art),
            }), encoding="utf-8")
            self.assertEqual(self.invoke("report", "rev-2c", "--file", str(rev_rep), runner=rev_runner)[0], 0)
            self.assertEqual(self.invoke("accept", "rev-2c", runner=rev_runner)[0], 0)
            self.assertEqual(self.invoke("accept", "impl-2c", runner=impl_runner)[0], 0)
            return wt, wt_branch, bare_remote, impl_runner, impl_calls

        # Case 1: .git repointed to foreign repo BEFORE open-pr -> initial linked-worktree check refuses shared_git_dir before push.
        wt, _wt_branch, bare_remote, impl_runner, impl_calls = _setup_accepted_linked("item-2c-pre")
        foreign = self.root / "foreign-2c"
        subprocess.run(["git", "init", "-b", "main", str(foreign)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (wt / ".git").write_text(f"gitdir: {foreign / '.git'}\n", encoding="utf-8")
        calls_before = len(impl_calls)
        pr_code, pr_rows, _ = self.invoke("open-pr", "impl-2c", runner=impl_runner)
        self.assertEqual((pr_code, pr_rows[0]["opened"], pr_rows[0]["reason"]), (1, False, "shared_git_dir"))
        self.assertFalse(any("push" in c or c[:1] == ["gh"] for c, _, _ in impl_calls[calls_before:]))
        self.assertEqual(self.git(bare_remote, "for-each-ref"), "")

        # Case 2: Interleaved tampering AFTER initial open-pr check, BEFORE in-lock _recheck_before_push -> refused with zero push.
        for sub_mode in ("repoint_dot_git", "invalidate_branch_ref"):
            with self.subTest(recheck_mode=sub_mode):
                wt, wt_branch, bare_remote, impl_runner, impl_calls = _setup_accepted_linked(f"item-2c-{sub_mode}")
                foreign2 = self.root / f"foreign-2c-{sub_mode}"
                subprocess.run(["git", "init", "-b", "main", str(foreign2)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                real_verify_tip = workro_accept._verify_tip_in_clean_repo
                verify_count = [0]

                def tamper_after_first_check(*args, **kwargs):
                    res = real_verify_tip(*args, **kwargs)
                    verify_count[0] += 1
                    if verify_count[0] == 1:
                        if sub_mode == "repoint_dot_git":
                            (wt / ".git").write_text(f"gitdir: {foreign2 / '.git'}\n", encoding="utf-8")
                        else:
                            self.git(self.repo_dir, "update-ref", f"refs/heads/{wt_branch}", self.base_sha)
                    return res

                calls_before = len(impl_calls)
                with patch("workro.accept._verify_tip_in_clean_repo", side_effect=tamper_after_first_check):
                    pr_code, pr_rows, _ = self.invoke("open-pr", "impl-2c", runner=impl_runner)
                self.assertGreaterEqual(verify_count[0], 1)
                self.assertEqual((pr_code, pr_rows[0]["opened"], pr_rows[0]["reason"]), (1, False, "shared_git_dir"))
                self.assertFalse(any("push" in c or c[:1] == ["gh"] for c, _, _ in impl_calls[calls_before:]))
                self.assertEqual(self.git(bare_remote, "for-each-ref"), "")


if __name__ == "__main__":
    unittest.main()
