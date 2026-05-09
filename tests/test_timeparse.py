import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from app.timeparse import parse_iso, ranges_overlap


class TestTimeparse(unittest.TestCase):
    def test_overlap(self) -> None:
        z = ZoneInfo("America/Denver")
        a0 = datetime(2026, 1, 1, 10, 0, tzinfo=z)
        a1 = datetime(2026, 1, 1, 12, 0, tzinfo=z)
        b0 = datetime(2026, 1, 1, 11, 0, tzinfo=z)
        b1 = datetime(2026, 1, 1, 13, 0, tzinfo=z)
        self.assertTrue(ranges_overlap(a0, a1, b0, b1))

        c0 = datetime(2026, 1, 1, 13, 0, tzinfo=z)
        c1 = datetime(2026, 1, 1, 14, 0, tzinfo=z)
        self.assertFalse(ranges_overlap(a0, a1, c0, c1))

    def test_parse_naive_fills_tz(self) -> None:
        dt = parse_iso("2026-05-01T18:00:00", "America/Denver")
        self.assertEqual(str(dt.tzinfo), "America/Denver")


if __name__ == "__main__":
    unittest.main()
