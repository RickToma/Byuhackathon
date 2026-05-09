from __future__ import annotations

from datetime import datetime

from zoneinfo import ZoneInfo


def parse_iso(s: str, default_tz: str = "America/Denver") -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(default_tz))
    return dt


def ranges_overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> bool:
    return a0 < b1 and b0 < a1
