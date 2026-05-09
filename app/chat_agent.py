"""
Conversational reservation assistant: NLU (OpenAI or fallback) + deterministic pricing/availability.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional

import httpx
from zoneinfo import ZoneInfo

from app import knowledge
from app.availability import TOTAL_LANES, check_availability, suggest_alternate_starts
from app.pricing import quote_reservation, quote_result_as_dict


@dataclass
class ChatTurnOutput:
    assistant_markdown: str
    structured: dict[str, Any]
    quote: Optional[dict[str, Any]]
    availability: Optional[dict[str, Any]]
    can_confirm: bool
    confirmation_stub: Optional[str]


def anchor_datetime(timezone: str) -> datetime:
    """Clock used for policy checks and relative phrases (demo-friendly)."""
    raw = os.getenv("DEMO_ANCHOR_ISO")
    z = ZoneInfo(timezone)
    if raw:
        return parse_iso_local(raw, timezone)
    d = os.getenv("DEMO_ANCHOR_DATE", "2026-05-11")
    return datetime.fromisoformat(f"{d}T12:00:00").replace(tzinfo=z)


def parse_iso_local(raw: str, timezone: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(timezone))
    return dt


def next_weekday(anchor: date, weekday: int) -> date:
    delta = (weekday - anchor.weekday()) % 7
    if delta == 0:
        delta = 7  # strictly "upcoming"
    return anchor + timedelta(days=delta)


_TIME_RE = re.compile(
    r"\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?\b", re.I
)


def _parse_time_hint(fragment: str) -> tuple[int, int]:
    fragment = fragment.lower().strip()
    m = _TIME_RE.search(fragment)
    if not m:
        return 18, 0
    hour = int(m.group("h"))
    minute = int(m.group("m") or 0)
    ap = (m.group("ap") or "").lower()
    if ap == "pm" and hour < 12:
        hour += 12
    if ap == "am" and hour == 12:
        hour = 0
    if not ap:
        if "morning" in fragment and hour < 12:
            pass
        elif ("night" in fragment or "evening" in fragment) and 1 <= hour <= 11:
            hour += 12
        elif (
            hour <= 11
            and any(d in fragment for d in ("friday", "saturday", "weekend"))
            and "morning" not in fragment
        ):
            hour += 12
    return hour, minute


def fallback_extract(
    user_text: str,
    timezone: str,
) -> dict[str, Any]:
    t = user_text.lower()
    party = None
    if m := re.search(
        r"(\d+)\s*(people|person|bowlers|guests|kids|students)\b", t, re.I
    ):
        party = int(m.group(1))
    if party is None and re.search(r"\ba couple\b|two people|2 people", t):
        party = 2
    if party is None and (m := re.search(r"\bfor\s+(\d+)\b", t)):
        party = int(m.group(1))

    weekday = None
    if "monday" in t and "fhe" in t:
        weekday = 0
    elif "monday" in t:
        weekday = 0
    elif "tuesday" in t:
        weekday = 1
    elif "wednesday" in t:
        weekday = 2
    elif "thursday" in t:
        weekday = 3
    elif "friday" in t:
        weekday = 4
    elif "saturday" in t:
        weekday = 5
    elif "sunday" in t:
        weekday = 6

    duration = 2.0
    if m := re.search(
        r"(\d+(\.\d+)?)\s*(hour|hr|hours|h)\b", t, re.I
    ):
        duration = float(m.group(1))
    elif "half" in t and "hour" in t:
        duration = 0.5

    mon_fhe = "fhe" in t or "family home evening" in t

    now = anchor_datetime(timezone)
    z = ZoneInfo(timezone)
    start_local: Optional[datetime] = None
    if weekday is not None:
        d = next_weekday(now.astimezone(z).date(), weekday)
        hour, minute = _parse_time_hint(t)
        start_local = datetime.combine(d, time(hour, minute), tzinfo=z)

    if start_local is None:
        return {
            "topic": "faq" if party is None else "both",
            "party_size": party,
            "duration_hours": None,
            "start_iso": None,
            "end_iso": None,
            "monday_fhe": mon_fhe,
            "outside_hours": False,
        }

    if (
        weekday in (4, 5)
        and start_local.time() >= time(19, 0)
        and duration < 2.0
    ):
        duration = 2.0

    end_local = start_local + timedelta(hours=duration)

    return {
        "topic": "quote",
        "party_size": party or 8,
        "duration_hours": duration,
        "start_iso": start_local.isoformat(),
        "end_iso": end_local.isoformat(),
        "monday_fhe": mon_fhe,
        "outside_hours": False,
    }


async def openai_extract(
    user_text: str,
    timezone: str,
    history: list[dict[str, str]],
) -> dict[str, Any]:
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return fallback_extract(user_text, timezone)

    anchor = anchor_datetime(timezone)
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    system = f"""You convert customer messages into structured reservation data for BYU Bowling.
Current assumed "today" for relative dates: {anchor.isoformat()} in {timezone}.
{knowledge.POLICY_AND_FAQ}
{knowledge.PRICING_CHART_HINT}

Rules:
- Resolve "Friday", "this weekend", etc. using the anchor date; pick the NEXT occurrence if ambiguous.
- If time missing but they said "evening", assume 6:30 PM local.
- If duration missing: default 2 hours for standard party blocks, 1 hour when context is Monday FHE hourly slots.
- Monday FHE flag true only when they mention FHE / Monday special / $25 lane night.
Return JSON ONLY with keys:
topic ("quote"|"faq"|"both")
party_size (number|null)
duration_hours (number|null)
start_iso (string|null, RFC3339 with offset)
end_iso (string|null)
monday_fhe (boolean)
outside_hours (boolean)
faq_focus (string|null) short phrase of FAQ focus if not booking
"""

    msgs: list[dict[str, str]] = [{"role": "system", "content": system}]
    for turn in history[-8:]:
        if turn.get("role") in ("user", "assistant"):
            msgs.append({"role": turn["role"], "content": turn["content"][:4000]})
    msgs.append({"role": "user", "content": user_text[:8000]})

    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": msgs,
    }
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
        )
        r.raise_for_status()
        data = r.json()
    content = data["choices"][0]["message"]["content"]
    try:
        parsed = json.loads(content)
        return parsed
    except json.JSONDecodeError:
        return fallback_extract(user_text, timezone)


def build_markdown_reply(
    *,
    user_text: str,
    extracted: dict[str, Any],
    quote: Optional[dict[str, Any]],
    avail: Optional[dict[str, Any]],
    alts: list[tuple[str, str]],
    faq_note: Optional[str],
    timezone: str,
) -> str:
    lines: list[str] = []
    if faq_note:
        lines.append(faq_note)
        lines.append("")

    qlow = user_text.lower()
    quick = knowledge.faq_quick_answer(qlow)
    if quick and (extracted.get("topic") == "faq" or quote is None):
        lines.append(quick)
        lines.append("")

    if quote and extracted.get("start_iso"):
        lines.append("Here’s what the desk systems compute right now:")
        lines.append(
            f"- **Suggested lanes:** {quote['lane_count']} (from your headcount — we plan ~6 people per lane)"
        )
        lines.append(f"- **Window (local):** `{extracted['start_iso']}` → `{extracted['end_iso']}`")
        lines.append(f"- **Length:** {quote['hours']} hours")
        lines.append(f"- **Rate structure:** {quote['rate_description']}")
        lines.append(
            f"- **Estimated total:** **{quote['total_display']}** "
            f"(shoes included for reservations per posted pricing)"
        )
        if quote.get("outside_hours_fee_cents"):
            lines.append(
                f"- **Outside-hours add-on:** {quote['outside_fee_display']} (only if truly outside regular hours)"
            )
        for w in quote.get("warnings", []):
            lines.append(f"- ⚠ Policy note: {w}")
        for b in quote.get("blockers", []):
            lines.append(f"- ⛔ Blocker: {b}")

        if avail:
            lines.append(
                f"- **Lane availability (pool model):** "
                f"{avail['lanes_free']} / {TOTAL_LANES} lanes free; need {avail['lanes_needed']}. "
                f"**{'OPEN' if avail['available'] else 'FULL'}**"
            )
            if not avail["available"] and avail.get("conflicts"):
                lines.append(
                    "  - Conflicts with: " + "; ".join(avail["conflicts"][:3])
                )

        if alts and not avail.get("available"):
            lines.append("- **Nearby times that look open:**")
            for s_iso, e_iso in alts[:3]:
                lines.append(f"  - `{s_iso}` → `{e_iso}`")

        if quote["ok"] and avail and avail["available"]:
            lines.append(
                ""
                "If you’re ready, tap **Confirm hold** below — we’ll write it into the staff "
                "dashboard and block the lanes in the demo calendar. Official email still comes from staff."
            )
        else:
            lines.append(
                ""
                "A human still double-checks the building calendar, but this removes the mental math."
            )
    elif extracted.get("topic") == "faq":
        lines.append(
            "Ask how many people fit per lane, whether shoes are included, or give me a day/time and headcount for a live quote."
        )

    if not lines:
        lines.append(
            "Tell me **how many people**, **which day**, and **what time** (and how long if you know it). "
            "I’ll suggest lane count, price against the published chart, and check our lane pool."
        )

    return "\n".join(lines).strip()


async def run_turn(
    user_text: str,
    *,
    timezone: str,
    history: list[dict[str, str]],
) -> ChatTurnOutput:
    extracted = await openai_extract(user_text, timezone, history)

    topic = extracted.get("topic") or "quote"
    party = extracted.get("party_size")
    start_iso = extracted.get("start_iso")
    end_iso = extracted.get("end_iso")
    mon_fhe = bool(extracted.get("monday_fhe"))
    outside = bool(extracted.get("outside_hours"))

    faq_note: Optional[str] = None
    if topic == "faq" and extracted.get("faq_focus"):
        faq_note = f"_(FAQ focus: {extracted['faq_focus']})_"

    quote_dict: Optional[dict[str, Any]] = None
    avail_dict: Optional[dict[str, Any]] = None
    alts: list[tuple[str, str]] = []

    if start_iso and end_iso and party:
        z = ZoneInfo(timezone)
        start = parse_iso_local(str(start_iso), timezone)
        end = parse_iso_local(str(end_iso), timezone)
        now = anchor_datetime(timezone)

        q = quote_reservation(
            start,
            end,
            int(party),
            None,
            force_monday_fhe=mon_fhe,
            outside_regular_hours=outside,
            tz_name=timezone,
            now=now,
        )
        quote_dict = quote_result_as_dict(q)

        snap = check_availability(
            start.isoformat(),
            end.isoformat(),
            int(quote_dict["lane_count"]),
            timezone,
        )
        avail_dict = {
            "lanes_free": snap.lanes_free,
            "lanes_needed": snap.lanes_needed,
            "available": snap.available,
            "conflicts": snap.conflicting_blocks,
        }
        if not snap.available:
            alts = suggest_alternate_starts(
                start.isoformat(),
                end.isoformat(),
                int(quote_dict["lane_count"]),
                timezone,
            )

    md = build_markdown_reply(
        user_text=user_text,
        extracted=extracted
        | {
            "start_iso": start_iso,
            "end_iso": end_iso,
        },
        quote=quote_dict,
        avail=avail_dict,
        alts=alts,
        faq_note=faq_note,
        timezone=timezone,
    )

    can_confirm = bool(
        quote_dict
        and quote_dict.get("ok")
        and avail_dict
        and avail_dict.get("available")
        and start_iso
        and end_iso
        and party
    )

    stub: Optional[str] = None
    if can_confirm:
        stub = json.dumps(
            {
                "party_size": int(party),
                "start_iso": start_iso,
                "end_iso": end_iso,
                "timezone": timezone,
                "force_monday_fhe": mon_fhe,
                "outside_regular_hours": outside,
            },
            indent=2,
        )

    structured = {
        "topic": topic,
        "party_size": party,
        "start_iso": start_iso,
        "end_iso": end_iso,
        "timezone": timezone,
        "monday_fhe": mon_fhe,
        "outside_hours": outside,
    }

    return ChatTurnOutput(
        assistant_markdown=md,
        structured=structured,
        quote=quote_dict,
        availability=avail_dict,
        can_confirm=can_confirm,
        confirmation_stub=stub,
    )
