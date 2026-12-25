"""Tests for the timestamp helper in src/workro/export.py."""

from __future__ import annotations

from datetime import datetime, timezone
import unittest

from workro.export import _parse_timestamp


class ParseTimestampTests(unittest.TestCase):
    def test_same_moment_in_every_form_gives_same_utc_time(self) -> None:
        want = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        for value in ("2026-12-09T10:00:00Z", "2026-12-09T12:30:00+02:30", "2026-12-09T05:00:00-0500", want.timestamp()):
            with self.subTest(value=value):
                got = _parse_timestamp(value)
                self.assertEqual((got, got.tzinfo), (want, timezone.utc))
        self.assertEqual(_parse_timestamp("2026-12-09T10:00:00.25Z"), want.replace(microsecond=250000))

    def test_invalid_values_give_none(self) -> None:
        for value in (None, True, -1, float("nan"), "", "2026-12-09T10:00:00", "2026-13-09T10:00:00Z",
                      "1969-12-31T23:59:59Z", "2026-12-09T10:00:00+24:00"):
            with self.subTest(value=value):
                self.assertIsNone(_parse_timestamp(value))


if __name__ == "__main__":
    unittest.main()
