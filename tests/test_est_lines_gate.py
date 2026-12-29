"""A task below tier high carries est_lines, and substantive failures raise the writer floor."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from tests import test_s9_intake_split as split_harness
from workro import cli, intake_split, route

_ABSENT = object()
_INVALID = (None, True, False, -1, 1.0, "40", [40])


def _task(task_id="alpha", est_lines=_ABSENT, **fields):
    task = {**split_harness._task(task_id, [f"src/pkg/{task_id}.py"]), **fields}
    del task["est_lines"]
    return task if est_lines is _ABSENT else {**task, "est_lines": est_lines}


class ParseOrderEstimateTests(unittest.TestCase):
    def _parse(self, risk, *extra, files="src/a.py", **kwargs):
        lines = (f"Tier: {risk}. Repo: example/repo.", f"Allowed files: {files}", "Verify: make a", *extra)
        return intake_split.parse_order("\n".join(lines).encode(), repo_id="example/repo", risk=risk, **kwargs)

    def test_only_tier_high_passes_through_without_a_size(self):
        for risk in ("small", "normal"):
            with self.subTest(risk=risk):
                self.assertIsNone(self._parse(risk))
                self.assertEqual(self._parse(risk, "Size: about 0 lines")["tasks"][0]["est_lines"], 0)
                self.assertNotIn("est_lines", self._parse(risk, any_size=True)["tasks"][0])
        self.assertNotIn("est_lines", self._parse("high")["tasks"][0])
        self.assertIsNone(self._parse("high", files="src/a.py, src/b.py"))


class SplitEstimateTests(unittest.TestCase):
    def setUp(self):
        self.fx = split_harness.IntakeSplitTests("test_s1_two_disjoint_tasks_emit_two_checked_specs")
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()

    def _check(self, *tasks):
        return intake_split._check_candidate({"tasks": list(tasks)}, "example/repo", "normal", str(self.fx.repo), self.fx.base)

    def _refusal(self, *tasks):
        with self.assertRaises(intake_split.SplitRefused) as caught:
            self._check(*tasks)
        return caught.exception

    def test_estimate_is_required_below_tier_high(self):
        for risk in ("small", "normal"):
            for value in (_ABSENT, *_INVALID):
                with self.subTest(risk=risk, value=value):
                    refusal = self._refusal(_task(est_lines=value, risk=risk, observed_est_lines=40))
                    self.assertEqual(refusal.kind, "missing_est_lines")
                    self.assertIn("alpha: est_lines", refusal.message)
            for value in (0, 40):
                self.assertEqual(self._check(_task(est_lines=value, risk=risk))[0]["tasks"][0]["est_lines"], value)

    def test_tier_high_may_leave_it_out_but_not_get_it_wrong(self):
        checked = self._check(_task(risk="high", observed_est_lines=40))[0]["tasks"][0]
        self.assertNotIn("est_lines", checked)
        self.assertEqual(checked["observed_est_lines"], 40)
        for value in _INVALID:
            with self.subTest(value=value):
                self.assertEqual(self._refusal(_task(est_lines=value, risk="high")).kind, "missing_est_lines")

    def test_the_declared_risk_counts_before_policy_raises_it(self):
        self.fx._write_high_risk_paths(["src/pkg/alpha.py"])
        self.assertEqual(self._refusal(_task(risk="normal")).kind, "missing_est_lines")
        self.assertEqual(self._check(_task(risk="normal", est_lines=4))[0]["tasks"][0]["risk"], "high")

    def test_a_task_that_is_no_object_is_refused(self):
        for task in (None, "alpha", ["alpha"], 1):
            with self.subTest(task=task):
                refusal = self._refusal(task, _task("beta", 4))
                self.assertEqual(refusal.kind, "missing_est_lines")
                self.assertIn("tasks[0]", refusal.message)

    def test_non_object_is_refused_before_policy(self):
        with mock.patch.object(intake_split, "_apply_repo_policy", wraps=intake_split._apply_repo_policy) as policy:
            refusal = self._refusal(None, _task("beta", 4, data_level="local_only"))
        self.assertEqual(refusal.kind, "missing_est_lines")
        self.assertIn("tasks[0]", refusal.message)
        policy.assert_not_called()

    def test_policy_mismatch_does_not_mask_a_missing_estimate(self):
        for fields in ({"data_level": "local_only"}, {"placement_constraint": "host:local"}):
            with self.subTest(fields=fields):
                refusal = self._refusal(_task(**fields))
                self.assertEqual(refusal.kind, "missing_est_lines")
                self.assertIn("alpha: est_lines is missing", refusal.message)
                self.assertIn("Repository policy", refusal.message)

    def test_one_refusal_carries_all_findings(self):
        refusal = self._refusal(
            _task(task_prompt="Inline `beta_only` and `shared_helper`."),
            _task("beta", 4, verify=["echo a | wc -l"]),
        )
        self.assertEqual(refusal.kind, "missing_est_lines")
        self.assertIn("alpha: est_lines is missing", refusal.message)
        self.assertIn("plan_check: ", refusal.message)
        self.assertIn("plain command", refusal.message)
        self.assertIn("src/pkg/shared.py", refusal.message)

    def _split(self, plan, revision):
        code, out, err = self.fx._split(plan, revision=revision, extra=["--repo-id", "example/repo"])
        return code, json.loads(out.splitlines()[-1]), err

    def test_one_revision_can_add_the_estimate(self):
        code, _, err = self._split({"tasks": [_task(observed_est_lines=9)]}, {"tasks": [_task(est_lines=12)]})
        self.assertEqual((code, len(self.fx.calls)), (0, 2), err)
        first, second = (call[0] for call in self.fx.calls)
        self.assertIn("must carry est_lines", first.split("\nRepository: ")[0])
        self.assertIn("Finding (missing_est_lines): alpha: est_lines is missing", second)
        self.assertEqual(json.loads((self.fx.out / "alpha.json").read_text(encoding="utf-8"))["est_lines"], 12)

    def test_invalid_estimate_does_not_mask_overlap_or_scope_in_the_revision(self):
        shared = ["src/pkg/shared.py"]
        first = _task(est_lines=-1, allowed_files=shared, task_prompt="Update `beta` only.")
        bad = {"tasks": [first, _task("beta", 4, allowed_files=shared)]}
        fixed = {"tasks": [_task(est_lines=8), _task("beta", 4)]}
        code, _, err = self._split(bad, fixed)
        self.assertEqual((code, len(self.fx.calls)), (0, 2), err)
        brief = self.fx.calls[1][0]
        self.assertIn("Finding (missing_est_lines): alpha: est_lines", brief)
        self.assertNotIn("invalid est_lines", brief)
        self.assertIn("file_overlap", brief)
        self.assertIn("ref beta", brief)
        self.assertIn('"est_lines": -1', brief)

    def test_the_second_miss_is_final(self):
        code, doc, err = self._split({"tasks": [_task()]}, {"tasks": [_task(observed_est_lines=9)]})
        self.assertEqual((code, doc["kind"], len(self.fx.calls)), (1, "missing_est_lines", 2))
        self.assertIn("A new go run is needed.", err)
        self.assertFalse(self.fx.out.exists())
        self.assertIn("missing_est_lines", cli._PARSED_SPLIT_REFUSALS)
        self.assertNotIn("missing_est_lines", intake_split._RAISED_AT_ONCE)


class EscalateMinTierTests(unittest.TestCase):
    def test_each_failure_raises_one_tier_up_to_l(self):
        for base, count, expected in (("S", 1, "M"), ("S", 2, "L"), ("S", 9, "L"), ("M", 1, "L"), ("M", 3, "L"), ("L", 1, "L")):
            with self.subTest(base=base, count=count):
                raised = route.escalate_min_tier_for_substantive_failures(base, count)
                self.assertEqual(raised, {"excluded_writer_families": [], "min_tier": expected})

    def test_prior_state_is_kept_and_never_lowered(self):
        prior = {"excluded_writer_families": ["xai"], "min_tier": "L"}
        for count in (0, 1):
            self.assertEqual(route.escalate_min_tier_for_substantive_failures("S", count, prior), prior)
        for base in ("S", "M", "L"):
            self.assertEqual(route.escalate_min_tier_for_substantive_failures(base, 0), {"excluded_writer_families": []})

    def test_invalid_input_is_refused(self):
        for base, count in (("X", 1), (None, 1), ("S", -1), ("S", True), ("S", "1")):
            with self.subTest(base=base, count=count), self.assertRaises(ValueError):
                route.escalate_min_tier_for_substantive_failures(base, count)

    def test_the_route_floor_only_rises(self):
        for current, tier, expected in ((_ABSENT, "M", "M"), ("S", "M", "M"), ("L", "M", "L"), ("bad", "M", "bad"), (None, "M", None)):
            with self.subTest(current=current):
                node = {} if current is _ABSENT else {"min_tier": current}
                cli._raise_min_tier(node, tier)
                self.assertEqual(node, {"min_tier": expected})


class SubstantiveFailureCountTests(unittest.TestCase):
    def _failed(self, attempt=1, fence=1, *, submitted=True, **fields):
        base = {"node": "n", "attempt": attempt, "fence": fence}
        receipt = {**base, "type": "receipt", "status": "failed", "state": "failed", **fields}
        return [*([{**base, "type": "submit", "status": "submitted"}] if submitted else []), receipt]

    def _reject(self, attempt=1, fence=1, reason="review_rework"):
        return {"node": "n", "attempt": attempt, "fence": fence, "type": "reject", "reason": reason}

    def _count(self, *events):
        return cli._substantive_failure_count(list(events), "n")

    def test_counted_reasons(self):
        self.assertEqual(self._count(*self._failed(exit_code=1)), 1)  # An ordinary non-zero exit has no reason.
        for reason in (None, "cursor_head_not_descendant", "exit_1", "no_commit: timeouts"):
            with self.subTest(reason=reason):
                self.assertEqual(self._count(*self._failed(reason=reason)), 1)

    def test_excluded_reasons(self):
        for reason in (
            "timeout", " timeout ", "timeout: 124", "worker_timeout", "collect: ssh_timeout : 3", "rate_limit", "vendor_rate_limit",
            "before_submit_point", "before_submit_point:pool_cap_reached", "pool_cap_reached", "workro_inflight_cap",
            "vm_plane_breaker_open", "vm_acquire_failed", "vm_writer_identity_mismatch", "remote_stall", "remote_stall_900s",
            "operator_stopped", "operator_settled: vendor refused HTTP 400",
            "claude_cloud_no_delivery:session=ended:branch_sha=absent", "claude_cloud_no_delivery_late",
            "claude_cloud_stale_attempt", "claude_cloud_stale_attempt:fenced", 7, True, ["timeout"],
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self._count(*self._failed(reason=reason)), 0)

    def test_only_submitted_failures_and_review_rework_count(self):
        self.assertEqual(self._count(*self._failed(submitted=False)), 0)
        self.assertEqual(self._count(*self._failed(state="before_submit_point")), 0)
        self.assertEqual(self._count(*self._failed(status="completed")), 0)
        self.assertEqual(self._count(self._reject(reason="test_red")), 0)
        self.assertEqual(self._count(self._reject()), 1)
        self.assertEqual(cli._substantive_failure_count([self._reject()], "other"), 0)

    def test_one_attempt_counts_once(self):
        self.assertEqual(self._count(*self._failed(), self._reject(), self._reject()), 1)
        self.assertEqual(self._count(*self._failed(), self._reject(2, 2), self._reject(2, 3)), 3)

    def test_attempt_and_fence_must_be_integers(self):
        for attempt, fence in ((True, 1), (1, True), (None, 1), (1, None), ("1", 1)):
            with self.subTest(attempt=attempt, fence=fence):
                self.assertEqual(self._count(self._reject(attempt, fence), *self._failed(attempt, fence)), 0)

    def test_malformed_keys_cannot_establish_submission_for_an_integer_receipt(self):
        receipt, = self._failed(submitted=False)
        for attempt, fence in ((True, 1), (1, True), (1.0, 1), (1, 1.0), ([], 1), (1, {})):
            with self.subTest(attempt=attempt, fence=fence):
                submit, _ = self._failed(attempt, fence)
                self.assertEqual(self._count(submit, receipt), 0)
                self.assertEqual(self._count(dict(submit, type="receipt", sample_ref="dispatch"), receipt), 0)


if __name__ == "__main__":
    unittest.main()
