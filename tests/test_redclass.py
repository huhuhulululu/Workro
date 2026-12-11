import json
import os
import unittest

from workro.redclass import INFRA_RULES, VALID_RED_CLASSES, classify_failure

FIXTURE_R3 = os.path.join(
    os.path.dirname(__file__), "fixtures", "redclass", "r3.json"
)


class RedClassificationTests(unittest.TestCase):
    def test_r3_fixture_loaded_and_knockout_control_turns_red(self):
        with open(FIXTURE_R3, "r", encoding="utf-8") as fh:
            r3 = json.load(fh)
        self.assertEqual(r3["step"], "playwright install")
        self.assertEqual(classify_failure(r3), "infra_red")
        # Knock-out control: disabling the apt/package-index/404 rule flips R3 to test_red
        self.assertEqual(
            classify_failure(r3, disabled_rules=("apt_package_404",)),
            "test_red",
        )

    def test_infra_variants(self):
        cases = [
            {"step": "ci", "exit_reason": "dependency install failed"},
            {"step": "ci", "exit_reason": "package 404"},
            {"step": "ci", "exit_reason": "quota exhausted"},
            {"step": "ci", "exit_reason": "runner offline"},
            {"step": "setup", "exit_reason": "apt-get update failed with 404"},
            {"step": "setup", "exit_reason": "stale package-index 404"},
            {"step": "playwright install", "exit_reason": "apt install failed"},
        ]
        for summary in cases:
            self.assertEqual(
                classify_failure(summary),
                "infra_red",
                msg=f"expected infra_red for {summary!r}",
            )

    def test_word_boundary_negative_cases_stay_test_red(self):
        # Substrings like "snapshot", "adapter", "capture", "4040", or API 404 assertions
        # must NOT false-positive as infra_red.
        cases = [
            {"step": "unit tests", "exit_reason": "assertion failed"},
            {"step": "unit tests", "exit_reason": "snapshot mismatch"},
            {"step": "adapter tests", "exit_reason": "capture verification failed"},
            {"step": "api tests", "exit_reason": "expected HTTP 200 got 404"},
            {"step": "unit tests", "exit_reason": "failed at line 4040"},
            {"step": "test_apt_parser", "exit_reason": "wrong token parsed"},
            {"step": "index tests", "exit_reason": "index out of range"},
            {"step": "unit tests", "exit_reason": "my-apt-mock returned error"},
        ]
        for summary in cases:
            self.assertEqual(
                classify_failure(summary),
                "test_red",
                msg=f"expected test_red for {summary!r}",
            )

    def test_valid_red_classes_and_rules_exported(self):
        self.assertEqual(VALID_RED_CLASSES, frozenset({"infra_red", "test_red"}))
        rule_names = {name for name, _ in INFRA_RULES}
        self.assertIn("apt_package_404", rule_names)
        self.assertIn("dependency_install", rule_names)
        self.assertIn("quota_exhausted", rule_names)
        self.assertIn("runner_offline", rule_names)

    def test_handles_none_fields_and_rejects_non_mapping(self):
        self.assertEqual(
            classify_failure({"step": None, "exit_reason": None}), "test_red"
        )
        with self.assertRaises(TypeError):
            classify_failure("not a dict")


if __name__ == "__main__":
    unittest.main()
