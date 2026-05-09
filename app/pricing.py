"""
BYU Bowling & Games Center reservation pricing (public chart from bowling.byu.edu).
Logic matches published tiers; edge cases are surfaced for staff review.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import Enum
from typing import Optional


class PricingBand(str, Enum):
    M_TH_BEFORE_5 = "mon_thu_before_5"
    M_TH_AFTER_5 = "mon_thu_after_5"
    FS_BEFORE_5 = "fri_sat_before_5"
    FS_AFTER_5 = "fri_sat_after_5"
    MON_FHE = "mon_fhe"


FULL_ALLEY_LANES = 15
BOWLERS_PER_LANE = 6
MIN_STANDARD_LANES = 3
FRIDAY = 4
SATURDAY = 5
SUNDAY = 6
MONDAY = 0


# Full-alley flat hourly rates by band (not per-lane).
FULL_ALLEY_RATES: dict[PricingBand, int] = {
    PricingBand.M_TH_BEFORE_5: 500,
    PricingBand.M_TH_AFTER_5: 575,
    PricingBand.FS_BEFORE_5: 650,
    PricingBand.FS_AFTER_5: 700,
}


def lanes_from_party(party_size: int) -> int:
    return max(1, math.ceil(party_size / BOWLERS_PER_LANE))


def effective_lanes(party_size: int, lanes_requested: Optional[int]) -> int:
    needed = lanes_from_party(party_size)
    if lanes_requested is None:
        return needed
    return max(needed, lanes_requested)


def _time_bucket(local_dt: datetime) -> PricingBand:
    wd = local_dt.weekday()
    t = local_dt.time()
    after_5 = t >= time(17, 0)
    if wd in (FRIDAY, SATURDAY):
        return PricingBand.FS_AFTER_5 if after_5 else PricingBand.FS_BEFORE_5
    return PricingBand.M_TH_AFTER_5 if after_5 else PricingBand.M_TH_BEFORE_5


def _per_lane_rate(lanes: int, band: PricingBand) -> int:
    if lanes < 3:
        # Caller handles FHE / staff flags
        return 0
    if 3 <= lanes <= 7:
        tier = 0
    elif 8 <= lanes <= 12:
        tier = 1
    else:
        tier = 2
    tables: dict[PricingBand, tuple[int, int, int]] = {
        PricingBand.M_TH_BEFORE_5: (45, 40, 35),
        PricingBand.M_TH_AFTER_5: (50, 45, 40),
        PricingBand.FS_BEFORE_5: (55, 50, 45),
        PricingBand.FS_AFTER_5: (60, 55, 50),
    }
    return tables[band][tier]


def is_monday_fhe_slot(local_start: datetime, local_end: datetime) -> bool:
    if local_start.weekday() != MONDAY:
        return False
    slots = (
        (time(18, 0), time(19, 0)),
        (time(19, 0), time(20, 0)),
        (time(20, 0), time(21, 0)),
    )
    for a, b in slots:
        if local_start.time() == a and local_end.time() == b:
            return True
    return False


def is_monday_fhe_full_alley_slot(local_start: datetime, local_end: datetime) -> bool:
    return (
        local_start.weekday() == MONDAY
        and local_start.time() == time(21, 0)
        and local_end.time() == time(22, 0)
    )


@dataclass
class QuoteResult:
    ok: bool
    subtotal_cents: int
    outside_hours_fee_cents: int
    total_cents: int
    lane_count: int
    hours: float
    band: PricingBand
    pricing_mode: str  # standard_per_lane | full_alley_flat | mon_fhe
    rate_description: str
    warnings: list[str]
    blockers: list[str]


def _duration_hours(start: datetime, end: datetime) -> float:
    delta: timedelta = end - start
    return max(0.0, delta.total_seconds() / 3600.0)


def reservation_spans_outside_published_facility_hours(
    local_start: datetime,
    local_end: datetime,
) -> bool:
    """
    True when any part of [local_start, local_end] falls outside posted desk hours
    (local clock): Monday–Friday noon–8 PM, Saturday 11 AM–8 PM, Sunday closed.

    Used for the $75 outside-regular-hours line item on quotes.
    """
    if local_end <= local_start:
        return True
    if local_end.date() != local_start.date():
        return True
    wd = local_start.weekday()
    if wd == SUNDAY:
        return True
    if wd == SATURDAY:
        open_t, close_t = time(11, 0), time(20, 0)
    else:
        open_t, close_t = time(12, 0), time(20, 0)
    st = local_start.time()
    et = local_end.time()
    return st < open_t or et > close_t


def quote_reservation(
    start: datetime,
    end: datetime,
    party_size: int,
    lanes_requested: Optional[int],
    *,
    force_monday_fhe: bool = False,
    outside_regular_hours: bool = False,
    tz_name: str = "America/Denver",
    now: Optional[datetime] = None,
) -> QuoteResult:
    """
    All datetimes should be timezone-aware; converted to local for hour-of-day rules.
    """
    warnings: list[str] = []
    blockers: list[str] = []

    try:
        from zoneinfo import ZoneInfo

        local_start = start.astimezone(ZoneInfo(tz_name))
        local_end = end.astimezone(ZoneInfo(tz_name))
    except Exception:
        local_start = start
        local_end = end

    hours = _duration_hours(local_start, local_end)
    if hours <= 0:
        return QuoteResult(
            ok=False,
            subtotal_cents=0,
            outside_hours_fee_cents=0,
            total_cents=0,
            lane_count=0,
            hours=hours,
            band=_time_bucket(local_start),
            pricing_mode="invalid",
            rate_description="End time must be after start time.",
            warnings=[],
            blockers=["Invalid time range."],
        )

    lanes = effective_lanes(party_size, lanes_requested)
    band = _time_bucket(local_start)

    try:
        from zoneinfo import ZoneInfo

        z = ZoneInfo(tz_name)
        now_local = (now or datetime.now(z)).astimezone(z)
    except Exception:
        now_local = now or datetime.now()

    mon_fhe_slot = is_monday_fhe_slot(local_start, local_end)
    mon_fhe_requested = local_start.weekday() == MONDAY and (
        force_monday_fhe or mon_fhe_slot
    )
    if force_monday_fhe and local_start.weekday() != MONDAY:
        warnings.append(
            "Monday FHE pricing applies on Mondays only; standard tiers used here."
        )
    mon_fhe_full = is_monday_fhe_full_alley_slot(local_start, local_end)

    # Monday 9–10 PM: published full-alley-only window for FHE night.
    if mon_fhe_full:
        lanes = FULL_ALLEY_LANES
        rate = FULL_ALLEY_RATES[band]
        subtotal = int(rate * hours * 100)
        desc = f"Monday 9–10 PM full alley: ${rate}/hour × {hours:g} hr"
        outside_fee = 7500 if outside_regular_hours else 0
        # Same-day FHE allowed until 5pm
        if (
            local_start.date() == now_local.date()
            and now_local.time() >= time(17, 0)
        ):
            blockers.append(
                "Monday FHE same-day requests must be submitted before 5:00 PM (policy)."
            )
        return QuoteResult(
            ok=len(blockers) == 0,
            subtotal_cents=subtotal,
            outside_hours_fee_cents=outside_fee,
            total_cents=subtotal + outside_fee,
            lane_count=FULL_ALLEY_LANES,
            hours=hours,
            band=band,
            pricing_mode="full_alley_flat",
            rate_description=desc,
            warnings=warnings,
            blockers=blockers,
        )

    if local_start.weekday() == MONDAY:
        ts = local_start.time()
        if time(18, 0) <= ts < time(21, 0) and lanes > 2:
            blockers.append(
                "Monday 6–9 PM is Family Home Evening: only 1–2 lane hourly reservations (posted)."
            )
            return QuoteResult(
                ok=False,
                subtotal_cents=0,
                outside_hours_fee_cents=0,
                total_cents=0,
                lane_count=lanes,
                hours=hours,
                band=band,
                pricing_mode="invalid",
                rate_description="Not a published Monday party block.",
                warnings=warnings,
                blockers=blockers,
            )
        if ts >= time(21, 0):
            blockers.append(
                "Monday after 9:00 PM is only published as the one-hour full-alley 9–10 PM reservation."
            )
            return QuoteResult(
                ok=False,
                subtotal_cents=0,
                outside_hours_fee_cents=0,
                total_cents=0,
                lane_count=lanes,
                hours=hours,
                band=band,
                pricing_mode="invalid",
                rate_description="Use the Monday 9–10 PM full-alley slot.",
                warnings=warnings,
                blockers=blockers,
            )

    if mon_fhe_requested:
        if force_monday_fhe and not mon_fhe_slot:
            warnings.append(
                "Monday FHE flag is set outside the published 6–9 PM hourly slots — verify before quoting."
            )
        if lanes > 2:
            warnings.append(
                "Monday FHE slots (6–9 PM) typically allow 1–2 lanes; confirm with guest."
            )
        if party_size > lanes * 6:
            blockers.append(
                "Monday FHE allows up to 6 bowlers per lane; increase lanes or reduce party size."
            )
        rate_per_lane_hr = 25
        subtotal = int(round(rate_per_lane_hr * lanes * hours * 100))
        desc = f"Monday FHE: ${rate_per_lane_hr}/lane/hour × {lanes} lane(s) × {hours:g} hr"
        outside_fee = 7500 if outside_regular_hours else 0
        total = subtotal + outside_fee
        if (
            local_start.date() == now_local.date()
            and now_local.time() >= time(17, 0)
        ):
            blockers.append(
                "Monday FHE same-day requests must be submitted before 5:00 PM (policy)."
            )
        return QuoteResult(
            ok=len(blockers) == 0,
            subtotal_cents=subtotal,
            outside_hours_fee_cents=outside_fee,
            total_cents=total,
            lane_count=lanes,
            hours=hours,
            band=PricingBand.MON_FHE,
            pricing_mode="mon_fhe",
            rate_description=desc,
            warnings=warnings,
            blockers=blockers,
        )

    if lanes >= FULL_ALLEY_LANES:
        rate = FULL_ALLEY_RATES[band]
        subtotal = int(rate * hours * 100)
        desc = f"Full alley ({FULL_ALLEY_LANES} lanes): ${rate}/hour × {hours:g} hr"
        pricing_mode = "full_alley_flat"
    else:
        rate = _per_lane_rate(lanes, band)
        if lanes < MIN_STANDARD_LANES:
            blockers.append(
                f"A minimum of {MIN_STANDARD_LANES} lanes is required (except Monday FHE)."
            )
        subtotal = int(round(rate * lanes * hours * 100))
        desc = f"${rate}/lane/hour × {lanes} lanes × {hours:g} hr ({band.value})"
        pricing_mode = "standard_per_lane"

    outside_fee = 7500 if outside_regular_hours else 0
    total = subtotal + outside_fee

    res_day = local_start.date()
    if res_day <= now_local.date():
        blockers.append(
            "Same-day reservations are not accepted for standard bookings "
            "(Monday FHE uses the dedicated flow)."
        )

    return QuoteResult(
        ok=len(blockers) == 0,
        subtotal_cents=subtotal,
        outside_hours_fee_cents=outside_fee,
        total_cents=total,
        lane_count=lanes,
        hours=hours,
        band=band,
        pricing_mode=pricing_mode,
        rate_description=desc,
        warnings=warnings,
        blockers=blockers,
    )


def format_money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def quote_result_as_dict(q: QuoteResult) -> dict:
    """JSON-friendly totals for dashboards / APIs."""
    return {
        "ok": q.ok,
        "subtotal_cents": q.subtotal_cents,
        "outside_hours_fee_cents": q.outside_hours_fee_cents,
        "total_cents": q.total_cents,
        "lane_count": q.lane_count,
        "hours": q.hours,
        "band": q.band.value,
        "pricing_mode": q.pricing_mode,
        "rate_description": q.rate_description,
        "warnings": q.warnings,
        "blockers": q.blockers,
        "total_display": format_money(q.total_cents),
        "subtotal_display": format_money(q.subtotal_cents),
        "outside_fee_display": format_money(q.outside_hours_fee_cents),
    }
