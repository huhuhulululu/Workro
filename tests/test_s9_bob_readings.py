"""Sprint-9 s9-bob: paid balance rows carry a routing-ready balance window (synthetic data only)."""

import math
import unittest
from datetime import datetime, timezone

from workro import readings

NOW = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
HEADER = (
    "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
    "通道       账户      关键窗口剩余                       状态     重置/恢复      来源\n"
)


def _parse(rows):
    accounts = readings.parse_capacity_summary(HEADER + "".join(rows), now=NOW, freshness_s=600)
    return {a["account"]: a for a in accounts}


class PaidBalanceWindowTests(unittest.TestCase):
    def test_positive_balance_is_float_window_without_none_5h_7d(self):
        by_acct = _parse([
            "openai   acct-p1   余额≈$12.50（网关估）                可用     -            实测/remote\n",
            "gemini   acct-p2   余额=1,234                           可用     -            实测/remote\n",
        ])
        for handle, expected in (("acct-p1", 12.5), ("acct-p2", 1234.0)):
            row = by_acct[handle]
            self.assertEqual(row["state"], "enough")
            self.assertTrue(row["paid"])
            bal = row["windows"]["balance"]
            self.assertIsInstance(bal, float)
            self.assertTrue(math.isfinite(bal) and bal >= 0)
            self.assertEqual(bal, expected)
            self.assertNotIn("5h", row["windows"])
            self.assertNotIn("7d", row["windows"])
            self.assertTrue(all(v is not None for v in row["windows"].values()))
            self.assertNotIn("capacity_unavailable", row)

    def test_zero_and_negative_balance_exhausted(self):
        by_acct = _parse([
            "openai   acct-z1   余额≈$0.00（网关估）                 可用     -            实测/remote\n",
            "openai   acct-z2   余额≈-$3.20（网关估）                可用     -            实测/remote\n",
            "anthropic acct-z3  余额: -5                             可用     -            实测/remote\n",
        ])
        for handle in ("acct-z1", "acct-z2", "acct-z3"):
            row = by_acct[handle]
            self.assertEqual(row["state"], "exhausted", handle)
            self.assertEqual(row["windows"].get("balance"), 0.0)
            self.assertNotIn("5h", row["windows"])
            self.assertNotIn("7d", row["windows"])
            self.assertIn("capacity_unavailable", row)

    def test_unparsable_balance_has_no_window_and_is_not_available(self):
        by_acct = _parse([
            "openai   acct-u1   余额≈未知（网关估）                  可用     -            实测/remote\n",
            "openai   acct-u2   -                                    可用     -            实测/remote\n",
        ])
        for handle in ("acct-u1", "acct-u2"):
            row = by_acct[handle]
            self.assertEqual(row["state"], "unknown", handle)
            self.assertNotIn("balance", row["windows"])
            self.assertTrue(all(v is not None for v in row["windows"].values()))
            self.assertEqual(row.get("capacity_unavailable"), "unknown")

    def test_overflowing_balance_stays_unknown(self):
        huge = "9" * 400
        by_acct = _parse(["openai   acct-u3   余额=" + huge + "   可用     -            实测/remote\n"])
        self.assertEqual(by_acct["acct-u3"]["state"], "unknown")
        self.assertNotIn("balance", by_acct["acct-u3"]["windows"])

    def test_subscription_rows_unchanged(self):
        by_acct = _parse([
            "codex    acct-s1   5 hours 80% · 7 days 50%             可用     12-09T22:47Z 实测/remote\n",
            "codex    acct-s2   5 hours 80%                          可用     12-09T22:47Z 实测/remote\n",
            "grok     acct-s3   余额≈$9.00（网关估）                 可用     -            实测/remote\n",
        ])
        self.assertEqual(by_acct["acct-s1"]["windows"], {"5h": 80, "7d": 50})
        self.assertEqual(by_acct["acct-s2"]["windows"], {"5h": 80, "7d": None})
        self.assertEqual(by_acct["acct-s3"]["windows"], {"5h": None, "7d": None})
        self.assertFalse(by_acct["acct-s3"]["paid"])
        self.assertNotIn("balance", by_acct["acct-s3"]["windows"])


if __name__ == "__main__":
    unittest.main()
