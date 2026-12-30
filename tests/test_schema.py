"""Unit tests for workro.schema validation rules."""

import unittest

from workro.schema import ACCOUNT, INTEGER, LANE, NODE, RATING, REPO_POLICY, validate


def _sample_account(windows):
    return {
        "lane": "lane-paid",
        "account": "acct-paid1",
        "family": "openai",
        "group": "grp-a",
        "paid": True,
        "state": "enough",
        "windows": windows,
        "cooldown_until": None,
        "reset_at": None,
    }


class SchemaAccountWindowTests(unittest.TestCase):
    def test_account_accepts_finite_nonneg_int_and_float_balances(self):
        for valid_val in (0, 25, 0.0, 0.01, 25.5, 10**400):
            with self.subTest(balance=valid_val):
                self.assertTrue(validate(_sample_account({"balance": valid_val}), ACCOUNT))

    def test_account_rejects_bool_nan_inf_negative_string_and_none_balances(self):
        for bad_val in (
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            -1,
            -0.01,
            "25",
            "25.5",
            "bad",
            None,
        ):
            with self.subTest(balance=bad_val):
                self.assertFalse(validate(_sample_account({"balance": bad_val}), ACCOUNT))

    def test_integer_schemas_still_reject_floats(self):
        for float_val in (0.0, 1.0, 1.5):
            with self.subTest(value=float_val):
                self.assertFalse(validate(float_val, INTEGER))

        lane = {
            "id": "lane-1",
            "agent": "codex",
            "placement": "local",
            "status": "live",
            "entry": "entry",
            "submit_point": "submit",
            "reject_codes": [17],
            "probe": "probe",
            "priority": 1.0,
        }
        self.assertFalse(validate(lane, LANE))

        rating = {
            "id": "rate-1",
            "source": "owner line",
            "task_type": "implement",
            "agent": "codex",
            "family": "openai",
            "group": "openai",
            "model": "gpt-5.4",
            "effort": "high",
            "priority": 0.5,
        }
        self.assertFalse(validate(rating, RATING))

        node = {
            "repo": "example/repo",
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
            "round": 1.0,
        }
        self.assertFalse(validate(node, NODE))

        policy = {
            "version": 1.0,
            "sha256": "a" * 64,
            "repos": {"example/repo": {"local_only": False}},
        }
        self.assertFalse(validate(policy, REPO_POLICY))

    def test_live_lane_requires_non_empty_probe(self):
        base = {
            "id": "lane-live",
            "agent": "codex",
            "placement": "local",
            "status": "live",
            "entry": "entry",
            "submit_point": "submit",
            "reject_codes": [17],
        }
        self.assertFalse(validate(base, LANE))
        for bad_probe in (None, "", "   ", " padded", 123):
            with self.subTest(probe=bad_probe):
                self.assertFalse(validate({**base, "probe": bad_probe}, LANE))
        self.assertTrue(validate({**base, "probe": "entry connectivity"}, LANE))

        unprobed = {**base, "status": "entry_present_unprobed"}
        self.assertTrue(validate(unprobed, LANE))
        self.assertTrue(validate({**unprobed, "probe": "entry connectivity"}, LANE))
        self.assertFalse(validate({**unprobed, "probe": None}, LANE))

        for inactive in ("stopped", "forbidden"):
            with self.subTest(status=inactive):
                doc = {
                    "id": f"lane-{inactive}",
                    "agent": "codex",
                    "placement": "local",
                    "status": inactive,
                    "entry": None,
                    "submit_point": None,
                    "reject_codes": None,
                }
                self.assertTrue(validate(doc, LANE))
                self.assertTrue(validate({**doc, "probe": None}, LANE))
                self.assertTrue(validate({**doc, "probe": "entry connectivity"}, LANE))

    def test_number_schema_gt_and_min_bounds(self):
        nonneg = {"type": "number", "min": 0}
        pos = {"type": "number", "gt": 0}
        self.assertTrue(validate(0, nonneg))
        self.assertTrue(validate(0.0, nonneg))
        self.assertFalse(validate(0, pos))
        self.assertFalse(validate(0.0, pos))
        self.assertTrue(validate(0.25, pos))
        self.assertTrue(validate(10**400, pos))
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), -0.1, "1"):
            with self.subTest(bad=bad):
                self.assertFalse(validate(bad, nonneg))
                self.assertFalse(validate(bad, pos))


if __name__ == "__main__":
    unittest.main()
