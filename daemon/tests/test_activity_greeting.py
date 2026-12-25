"""Spoken-message windows of the macOS activity bridge.

Run: python -m unittest daemon.tests.test_activity_greeting
"""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import clawd_activity_daemon as mod  # noqa: E402


def at(*ymdhm):
    return datetime(*ymdhm, tzinfo=mod.GREET_TZ).timestamp()


def greet(now, anim):
    return mod.speech_fields(now, anim).get("g", 0)


def evening(now, anim="tool bash"):
    return mod.speech_fields(now, anim).get("e", 0)


class Evening(unittest.TestCase):
    def test_weekday_window(self):
        # 2026-12-28 is a Monday
        for hm, want in (((16, 59), 0), ((17, 0), 20261228), ((17, 4), 20261228), ((17, 5), 0)):
            self.assertEqual(evening(at(2026, 12, 28, *hm)), want, hm)

    def test_friday_yes_weekend_no(self):
        self.assertEqual(evening(at(2027, 1, 1, 17, 0)), 20270101)
        self.assertEqual(evening(at(2026, 12, 26, 17, 0)), 0)
        self.assertEqual(evening(at(2026, 12, 27, 17, 0)), 0)

    def test_needs_active_work(self):
        for anim in ("", "allow", "error", "limit"):
            self.assertEqual(evening(at(2026, 12, 28, 17, 0), anim), 0, anim)


class Morning(unittest.TestCase):
    def test_window_edges(self):
        for hm, want in (((4, 59), 0), ((5, 0), 20261226), ((9, 59), 20261226),
                         ((10, 0), 0), ((0, 5), 0), ((13, 0), 0)):
            self.assertEqual(greet(at(2026, 12, 26, *hm), "work think"), want, hm)

    def test_needs_activity(self):
        self.assertEqual(greet(at(2026, 12, 26, 8, 0), ""), 0)

    def test_summer_time(self):
        # 17:30 UTC is 10:30 PDT in July but 09:30 PST in December
        from datetime import timezone
        july = datetime(2027, 7, 1, 17, 30, tzinfo=timezone.utc).timestamp()
        dec = datetime(2026, 12, 26, 17, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(greet(july, "done"), 0)
        self.assertEqual(greet(dec, "done"), 20261226)


if __name__ == "__main__":
    unittest.main()
