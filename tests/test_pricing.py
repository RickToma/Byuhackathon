import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from app.pricing import quote_reservation


class TestBYUPricing(unittest.TestCase):
    def setUp(self) -> None:
        self.z = ZoneInfo("America/Denver")

    def test_midweek_after_five_three_lanes(self) -> None:
        start = datetime(2026, 6, 10, 18, 0, tzinfo=self.z)
        end = datetime(2026, 6, 10, 20, 0, tzinfo=self.z)
        now = datetime(2026, 6, 8, 12, 0, tzinfo=self.z)
        q = quote_reservation(start, end, 18, None, now=now)
        self.assertEqual(q.lane_count, 3)
        self.assertEqual(q.subtotal_cents, 300_00)

    def test_full_alley_flat_friday_evening(self) -> None:
        start = datetime(2026, 6, 12, 18, 0, tzinfo=self.z)
        end = datetime(2026, 6, 12, 20, 0, tzinfo=self.z)
        now = datetime(2026, 6, 8, 12, 0, tzinfo=self.z)
        q = quote_reservation(start, end, 120, 15, now=now)
        self.assertEqual(q.pricing_mode, "full_alley_flat")
        self.assertEqual(q.subtotal_cents, 700_00 * 2)

    def test_monday_fhe_slot(self) -> None:
        start = datetime(2026, 6, 8, 18, 0, tzinfo=self.z)  # Monday
        end = datetime(2026, 6, 8, 19, 0, tzinfo=self.z)
        now = datetime(2026, 6, 7, 10, 0, tzinfo=self.z)
        q = quote_reservation(start, end, 10, 2, now=now)
        self.assertEqual(q.pricing_mode, "mon_fhe")
        self.assertEqual(q.subtotal_cents, 50_00)


if __name__ == "__main__":
    unittest.main()
