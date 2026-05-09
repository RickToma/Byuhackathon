"""
Lane pool availability: overlapping lane_bookings consume capacity up to TOTAL_LANES.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

# Facility pool cap (simultaneous lane reservations). Distinct from FULL_ALLEY_LANES
# in pricing.py (15), which governs full-alley rate tiers.
POOL_LANE_CAPACITY = 18
TOTAL_LANES = POOL_LANE_CAPACITY


@dataclass
class AvailabilitySnapshot:
    lanes_free: int
    lanes_needed: int
    available: bool
    conflicting_blocks: list[str]


def _parse_iso(iso: str, default_tz: str) -> datetime:
    from app.timeparse import parse_iso

    return parse_iso(iso, default_tz)


def overlapping_lanes_in_use(
    start: datetime,
    end: datetime,
    *,
    exclude_reservation_id: Optional[int] = None,
    default_tz: str = "America/Denver",
) -> tuple[int, list[str]]:
    from app import db

    return db.sum_overlapping_lanes(
        start,
        end,
        exclude_reservation_id=exclude_reservation_id,
        default_tz=default_tz,
    )


def check_availability(
    start_iso: str,
    end_iso: str,
    lanes_needed: int,
    timezone: str,
    *,
    exclude_reservation_id: Optional[int] = None,
) -> AvailabilitySnapshot:
    start = _parse_iso(start_iso, timezone)
    end = _parse_iso(end_iso, timezone)
    used, labels = overlapping_lanes_in_use(
        start,
        end,
        exclude_reservation_id=exclude_reservation_id,
        default_tz=timezone,
    )
    free = max(0, TOTAL_LANES - used)
    ok = lanes_needed <= free
    return AvailabilitySnapshot(
        lanes_free=free,
        lanes_needed=lanes_needed,
        available=ok,
        conflicting_blocks=labels,
    )


def suggest_alternate_starts(
    start_iso: str,
    end_iso: str,
    lanes_needed: int,
    timezone: str,
    *,
    step_minutes: int = 30,
    max_options: int = 4,
) -> list[tuple[str, str]]:
    """
    If primary window is full, scan same calendar day in `step_minutes` increments.
    Returns list of (start_iso, end_iso) in the venue timezone.
    """
    start = _parse_iso(start_iso, timezone)
    end = _parse_iso(end_iso, timezone)
    duration: timedelta = end - start
    z = ZoneInfo(timezone)
    day0 = start.astimezone(z).date()
    options: list[tuple[str, str]] = []
    cursor = datetime.combine(day0, datetime.min.time(), tzinfo=z).replace(
        hour=9, minute=0
    )
    day_end = datetime.combine(day0, datetime.min.time(), tzinfo=z).replace(
        hour=23, minute=0
    )
    while cursor <= day_end and len(options) < max_options:
        cand_end = cursor + duration
        snap = check_availability(
            cursor.isoformat(), cand_end.isoformat(), lanes_needed, timezone
        )
        if snap.available and cursor != start:
            options.append((cursor.isoformat(), cand_end.isoformat()))
        cursor += timedelta(minutes=step_minutes)
    return options
