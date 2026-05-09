"""Ground-truth snippets for AI replies (matches public bowling.byu.edu wording)."""

POLICY_AND_FAQ = """
Facts you must follow when answering (BYU Bowling & Games Center reservations):

GENERAL RESERVATIONS
- Email on website is byubowling@byu.edu for official confirmations; this assistant gives quotes and tentative holds only until staff verifies.
- Minimum 3 lanes for standard reservations. Monday-night FHE is different (1–2 lanes in published hourly slots; full alley slot 9–10 PM Mondays).
- We do NOT take same-day reservations for regular bookings (exception: Monday FHE may allow same-day before 5 PM per posted policy).
- Must book ≥24 hours in advance is commonly stated — treat “tomorrow tonight” requests as needing staff confirmation for exact window.
- Shoe rental IS INCLUDED in posted reservation lane rates.
- Up to ~6 bowlers per lane capacity planning (facility uses party size → lane count similarly).
- No reducing lane count day-of once booked (posted policy snippet).
- $75 surcharge may apply outside regular facility hours — only add if caller asks for odd hours/staff-flag case.

FRIDAY–SATURDAY PRICING
- Published tiers split **before vs after 5:00 PM** (per-lane buckets and a separate flat rate for reserving all **15 lanes**).

MONDAY FHE
- Monday FHE hourly blocks 6–7, 7–8, and 8–9 PM priced at about $25 per lane per hour, up to 6 bowlers per lane, shoe rental included in that rate description.
- 9–10 PM Monday can be FULL ALLEY only per posted copy.

COSMETIC PARTY QUESTIONS
- Outside food policy (cakes, etc.) is venue-specific — say “check with desk staff for outside food approval” rather than guaranteeing.

PRICING (high level — exact dollars come from the pricing engine, do not invent):
- Per-lane hourly tiers depend on weekday band and count of lanes; full alley has flat hourly totals for each band.

When uncertain, briefly say staff will confirm and keep numbers aligned with structured quote output.
"""


PRICING_CHART_HINT = """
Published lane-reservation tiers (summary):
- Monday–Thursday: before 5 PM vs after 5 PM different per-lane pricing in 3–7, 8–12, and 13+ lane buckets plus full alley flat totals.
- Friday–Saturday: before 5 PM vs after 5 PM with stronger evening rates plus full alley flat totals even higher evenings.
"""


def faq_quick_answer(question_lower: str) -> str | None:
    """Cheap deterministic FAQs so offline demo stays sharp."""
    if "shoe" in question_lower and (
        "include" in question_lower or "rent" in question_lower or "cost" in question_lower
    ):
        return (
            "For reservations, shoe rental is included in the posted reservation pricing "
            "(so your quote already covers shoes for the group)."
        )
    if "per lane" in question_lower or "how many people" in question_lower:
        return (
            "We usually plan **up to ~6 bowlers per lane**. The assistant rounds up lanes from your "
            "headcount so nobody is squeezed."
        )
    if "cake" in question_lower or "food" in question_lower or "pizza" in question_lower:
        return (
            "Outside food treats like cake aren’t promised here—"
            "**ask staff** when they confirm so you follow current building rules."
        )
    if "same day" in question_lower.replace("-", " "):
        return (
            "**Standard bookings aren’t accepted same-day** (per posted policy). "
            "**Monday Family Home Evening** has a narrower exception window—tell me if this is Monday FHE."
        )
    if "minimum" in question_lower and "lane" in question_lower:
        return (
            "Standard reservations need **at least three lanes**. "
            "Monday-night FHE is the big exception where 1–2 lanes are allowed during their posted hourly blocks."
        )
    return None
