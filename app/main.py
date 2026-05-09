from __future__ import annotations

import calendar
import csv
import html
import io
import json
import logging
import os
import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any, Optional
from urllib.parse import quote_plus, quote

from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

try:
    import stripe
except ImportError:  # pragma: no cover
    stripe = None  # type: ignore[misc, assignment]
from starlette.middleware.sessions import SessionMiddleware

from app import db
from app.ai_parse import parse_email_body
from app.availability import check_availability
from app.chat_agent import anchor_datetime, run_turn
from app import google_sheets
from app.email_service import send_resend_email
from app.pricing import (
    QuoteResult,
    format_money,
    is_monday_fhe_full_alley_slot,
    is_monday_fhe_slot,
    quote_reservation,
    quote_result_as_dict,
    reservation_spans_outside_published_facility_hours,
)

load_dotenv()

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

app = FastAPI(title="BYU Bowling Reservation Desk")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET", "dev-change-session-secret"),
    session_cookie="bowl_desk_session",
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


class EmbedCSPMiddleware(BaseHTTPMiddleware):
    """Allow bowling.byu.edu (and staging) to iframe /embed/*."""

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/embed"):
            directive = os.getenv(
                "EMBED_FRAME_CSP",
                "frame-ancestors https://bowling.byu.edu https://www.byu.edu 'self';",
            ).strip()
            if directive:
                response.headers.setdefault("Content-Security-Policy", directive)
        return response


app.add_middleware(EmbedCSPMiddleware)


def public_widget_base(request: Request) -> str:
    override = os.getenv("WIDGET_PUBLIC_BASE_URL", "").strip().rstrip("/")
    return override or str(request.base_url).rstrip("/")


def staff_ok(request: Request) -> bool:
    return bool(request.session.get("staff"))


def require_staff(request: Request) -> None:
    if not staff_ok(request):
        raise HTTPException(status_code=401, detail="Staff login required")


def quote_to_dict(q: QuoteResult) -> dict[str, Any]:
    return quote_result_as_dict(q)


def _zoneinfo_checked(name: str) -> Any:
    """
    Raises HTTPException when the TZ name is invalid or tzdata/OS zone info is missing.
    The ``tzdata`` PyPI package is listed in requirements for minimal containers.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    key = (name or "").strip() or "America/Denver"
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError as e:
        raise HTTPException(status_code=400, detail=f"Unknown timezone: {key!r}") from e
    except Exception as e:
        logger.exception("Timezone database unavailable (%r)", key)
        raise HTTPException(
            status_code=503,
            detail=(
                "This server's timezone database is unavailable. Ensure the OS has "
                "tzdata or install the Python `tzdata` package, then restart."
            ),
        ) from e


def _zoneinfo_fallback_display(name: str) -> Any:
    """Zone for formatting guest-facing confirmations; prefers not to abort."""
    from datetime import timezone as datetime_timezone
    from zoneinfo import ZoneInfo

    key = (name or "").strip() or "America/Denver"
    try:
        return ZoneInfo(key)
    except Exception:
        try:
            return ZoneInfo("America/Denver")
        except Exception:
            return datetime_timezone.utc


def _absolute_public_base(request: Request) -> str:
    explicit = os.getenv("PUBLIC_APP_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    return str(request.base_url).rstrip("/")


def validate_and_quote_web_form_booking(
    *,
    party_size: int,
    lanes_requested: str,
    start_local: str,
    end_local: str,
    timezone: str,
    phone: str,
    email: str = "",
) -> tuple[datetime, datetime, str, Optional[int], bool, dict[str, Any]]:
    phone_clean = phone.strip()
    email_clean = email.strip()
    if not email_clean:
        raise HTTPException(status_code=400, detail="Email address is required.")
    if not phone_clean:
        raise HTTPException(status_code=400, detail="Phone number is required.")
    lanes_val: Optional[int] = None
    if lanes_requested.strip().isdigit():
        lanes_val = int(lanes_requested.strip())
    tz_key = (timezone or "").strip() or "America/Denver"
    z = _zoneinfo_checked(tz_key)
    try:
        start = datetime.fromisoformat(start_local).replace(tzinfo=z)
        end = datetime.fromisoformat(end_local).replace(tzinfo=z)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date/time")

    force_monday_fhe = is_monday_fhe_slot(start, end) or is_monday_fhe_full_alley_slot(start, end)
    start_local = start.astimezone(z)
    end_local = end.astimezone(z)
    outside = reservation_spans_outside_published_facility_hours(start_local, end_local)
    q = quote_reservation(
        start,
        end,
        party_size,
        lanes_val,
        force_monday_fhe=force_monday_fhe,
        outside_regular_hours=outside,
        tz_name=tz_key,
    )
    qdict = quote_to_dict(q)
    return start, end, phone_clean, lanes_val, force_monday_fhe, qdict


def _stripe_secret() -> str:
    return (os.getenv("STRIPE_SECRET_KEY") or "").strip()


def _stripe_available() -> bool:
    return stripe is not None and bool(_stripe_secret())


def _guest_facing_reservation_date_time(start: datetime, end: datetime) -> tuple[str, str]:
    """
    Guest-facing labels: full calendar date, then same-day time range in 12-hour clock.
    """
    date_line = start.strftime("%A, %B ") + f"{start.day}, {start.year}"

    def _fmt12(dt: datetime) -> str:
        h12 = dt.hour % 12 or 12
        ampm = "AM" if dt.hour < 12 else "PM"
        return f"{h12}:{dt.minute:02d} {ampm}"

    time_line = f"{_fmt12(start)} – {_fmt12(end)}"
    return date_line, time_line


def _stripe_confirmation_payload(
    rec: db.ReservationRecord, email_detail: str
) -> dict[str, Any]:
    """Shape matches customer.html showConfirmationState() expectations."""

    z = _zoneinfo_fallback_display(rec.timezone)
    start = datetime.fromisoformat(rec.start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(rec.end_iso.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=z)
    if end.tzinfo is None:
        end = end.replace(tzinfo=z)
    q = rec.quote_json
    lanes_label = str(
        rec.lanes_requested if rec.lanes_requested is not None else q.get("lane_count", "")
    )
    date_human, time_human = _guest_facing_reservation_date_time(start, end)
    return {
        "customer_name": rec.customer_name,
        "email": rec.email,
        "phone": rec.phone or "",
        "date": date_human,
        "time": time_human,
        "when": "",
        "lanes": lanes_label,
        "party_size": str(rec.party_size),
        "estimated_total": str(q.get("total_display", "")),
        "rate_description": str(q.get("rate_description", "")),
        "email_status": email_detail,
        "timezone": rec.timezone,
    }


async def _finalize_stripe_checkout(
    raw_session_id: str,
) -> tuple[bool, Optional[db.ReservationRecord], str]:
    raw = (raw_session_id or "").strip()
    if not raw:
        return False, None, (
            "Missing checkout session. Please start again from the reservation assistant."
        )

    existing_id = db.find_request_id_by_stripe_checkout_session(raw)
    if existing_id:
        rec_existing = db.get_request(existing_id)
        if rec_existing:
            msg = (
                "Reservation already saved. If you need help, email byubowling@byu.edu."
            )
            return True, rec_existing, msg

    sk = _stripe_secret()
    if stripe is None:
        return False, None, "Stripe library is not installed on this server."
    if not sk:
        return False, None, "This server cannot verify payment (Stripe is not configured)."
    stripe.api_key = sk
    try:
        sess = stripe.checkout.Session.retrieve(raw)
    except stripe.error.StripeError as exc:  # type: ignore[attr-defined]
        if isinstance(exc, stripe.error.AuthenticationError):  # type: ignore[attr-defined]
            pay_msg = (
                "Payment could not be verified because the Stripe API key on this server "
                "is invalid. Fix STRIPE_SECRET_KEY or contact the site operator."
            )
        else:
            pay_msg = exc.user_message or str(exc)
        return False, None, pay_msg

    if sess.payment_status != "paid":
        return False, None, (
            "Stripe reports this checkout is not paid yet. You can close this tab or "
            "return to try again."
        )

    md_raw = sess.metadata or {}
    md = {str(k): str(v) for k, v in dict(md_raw).items()}
    try:
        party_size = int(md["party_size"])
    except (KeyError, ValueError):
        party_size = 0
    if party_size <= 0:
        return False, None, (
            "Checkout metadata was incomplete; please contact BYU Bowling with your "
            "Stripe receipt."
        )

    for required in ("start_iso", "end_iso"):
        if required not in md or not md[required]:
            return False, None, (
                "Checkout was missing reservation details — contact BYU Bowling with "
                "your Stripe receipt."
            )
    try:
        start, end, phone_clean, lanes, force_monday_fhe, qdict = (
            validate_and_quote_web_form_booking(
                party_size=party_size,
                lanes_requested=str(md.get("lanes_requested") or ""),
                start_local=str(md["start_iso"]),
                end_local=str(md["end_iso"]),
                timezone=str(md.get("timezone") or "America/Denver"),
                phone=str(md.get("phone") or ""),
                email=str(md.get("email") or ""),
            )
        )
    except HTTPException:
        return False, None, (
            "We could not rebuild this reservation from payment data; contact BYU "
            "Bowling with your receipt."
        )

    paid_total = int(sess.amount_total or 0)
    if paid_total != int(qdict.get("total_cents") or 0):
        return False, None, (
            "Paid amount did not match the current quote — staff will reconcile "
            "manually. Email byubowling@byu.edu."
        )

    cust_name = (md.get("customer_name") or "").strip() or "Guest"
    cust_email = (md.get("email") or "").strip()
    if not cust_email:
        details = getattr(sess, "customer_details", None)
        if details is not None:
            cust_email = (getattr(details, "email", None) or "").strip()
    if not cust_email:
        cust_email = (getattr(sess, "customer_email", None) or "").strip()
    tz_use = str(md.get("timezone") or "America/Denver")

    notes_obj: dict[str, Any] = {
        "stripe_checkout_session_id": raw,
        "paid_online": True,
    }
    if md.get("guest_notes"):
        notes_obj["guest_notes"] = md["guest_notes"]
    pi = sess.payment_intent
    if isinstance(pi, str) and pi.startswith("pi_"):
        notes_obj["stripe_payment_intent_id"] = pi

    notes_str = json.dumps(notes_obj)
    outside_flag = bool(int(qdict.get("outside_hours_fee_cents") or 0))
    try:
        rid = db.atomic_confirm_reservation_booking(
            quote_json=qdict,
            status="confirmed_web",
            source="web_stripe_checkout",
            customer_name=cust_name or "Guest",
            email=cust_email or "",
            phone=phone_clean or None,
            party_size=party_size,
            lanes_requested=lanes,
            start_iso=start.isoformat(),
            end_iso=end.isoformat(),
            timezone=tz_use,
            force_monday_fhe=force_monday_fhe,
            outside_regular_hours=outside_flag,
            notes=notes_str,
        )
    except RuntimeError as e:
        if str(e) == "LANES_UNAVAILABLE":
            return False, None, (
                "All lanes are booked for this time. Your payment succeeded—please "
                "contact BYU Bowling (byubowling@byu.edu) with your Stripe receipt so "
                "staff can help rebook."
            )
        raise
    email_ok, email_status = await send_customer_confirmation_email(
        customer_name=cust_name or "Guest",
        customer_email=cust_email or "",
        request_id=rid,
        quote=qdict,
        start=start,
        end=end,
        timezone=tz_use,
        party_size=party_size,
    )
    extras: list[str] = []
    if email_ok:
        extras.append("A confirmation email has been sent.")
    else:
        extras.append(email_status or "Confirmation email could not be sent.")
    summary = " ".join(extras)
    rec_after = db.get_request(rid)
    if not rec_after:
        return False, None, "Failed to load reservation after insert."
    return True, rec_after, summary


def _confirmed_page_from_record(request: Request, rec: db.ReservationRecord, email_status: str) -> Any:

    z = _zoneinfo_fallback_display(rec.timezone)
    start = datetime.fromisoformat(rec.start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(rec.end_iso.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=z)
    if end.tzinfo is None:
        end = end.replace(tzinfo=z)
    q = rec.quote_json
    lanes_label = str(
        rec.lanes_requested if rec.lanes_requested is not None else q.get("lane_count", "")
    )
    when_line = (
        f"{start.strftime('%Y-%m-%d %I:%M %p')} → {end.strftime('%Y-%m-%d %I:%M %p')} ({rec.timezone})"
    )
    return templates.TemplateResponse(
        "reservation_confirmed.html",
        {
            "request": request,
            "title": "Reservation confirmed",
            "request_id": str(rec.id),
            "customer_name": rec.customer_name,
            "email": rec.email,
            "phone": rec.phone or "",
            "when": when_line,
            "lanes": lanes_label,
            "party_size": str(rec.party_size),
            "estimated_total": str(q.get("total_display", "")),
            "rate_description": str(q.get("rate_description", "")),
            "email_status": email_status,
        },
    )


def _twiml_message_response(text: str) -> Response:
    safe = html.escape(text, quote=False)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{safe}</Message></Response>'
    return Response(content=xml, media_type="application/xml")


def _sms_extract_contact(raw: str) -> dict[str, str]:
    import re

    out: dict[str, str] = {}
    name_match = re.search(r"name\s+is\s+([^\n,;]+)", raw, flags=re.I)
    if name_match:
        name = name_match.group(1).strip(" .,:;")
        if name:
            out["name"] = name[:80]
    email_match = re.search(r"email(?:\s+is)?\s*[: ]\s*([^\s,;]+)", raw, flags=re.I)
    if email_match:
        mail = email_match.group(1).strip(".,;:")
        if "@" in mail:
            out["email"] = mail[:120]
    return out


def _sms_needs_contact(session: Optional[dict[str, Any]]) -> bool:
    if not session:
        return True
    return not bool((session.get("customer_name") or "").strip()) or not bool(
        (session.get("customer_email") or "").strip()
    )


class ChatMessageIn(BaseModel):
    role: str
    content: str


class ChatRequestBody(BaseModel):
    messages: list[ChatMessageIn] = Field(default_factory=list)
    timezone: str = "America/Denver"


class ConfirmRequestBody(BaseModel):
    proposal: dict[str, Any]
    customer_name: str
    email: str
    phone: str = ""


class WebReservationCheckoutBody(BaseModel):
    customer_name: str
    email: str
    phone: str = ""
    party_size: int = Field(ge=1, le=800)
    lanes_requested: str = ""
    start_local: str
    end_local: str
    timezone: str = "America/Denver"
    notes: str = ""


def byu_official_open_close(d: date) -> tuple[time, time]:
    """
    Public-facing reservation calendar hours (Mountain local), aligned with typical
    BYU Bowling & Games Center building hours: longer Fri/Sat, standard other days.
    """
    if d.weekday() in (4, 5):  # Fri/Sat
        return time(10, 0), time(23, 0)
    return time(10, 0), time(22, 0)


def _slot_meta_for_day(
    *,
    d: date,
    timezone: str,
    party_size: int,
    duration_hours: int,
    lanes_requested: Optional[int] = None,
) -> list[dict[str, Any]]:
    """
    Hourly slot grid for the public picker. ``available`` reflects overlapping
    lane_bookings vs TOTAL_LANES (18).
    """
    from app.availability import check_availability
    from app.pricing import effective_lanes

    dur_h = max(1, min(4, int(duration_hours)))
    tz_use = (timezone or "").strip() or "America/Denver"
    z = _zoneinfo_checked(tz_use)
    open_t, close_t = byu_official_open_close(d)
    start_dt = datetime.combine(d, open_t, tzinfo=z)
    close_dt = datetime.combine(d, close_t, tzinfo=z)
    step = timedelta(hours=1)
    dur = timedelta(hours=dur_h)
    lanes_needed = int(
        effective_lanes(party_size, lanes_requested if lanes_requested is not None else None)
    )
    rows: list[dict[str, Any]] = []
    while start_dt + dur <= close_dt:
        end_dt = start_dt + dur
        snap = check_availability(
            start_dt.isoformat(),
            end_dt.isoformat(),
            lanes_needed,
            tz_use,
        )
        rows.append(
            {
                "start_local": start_dt.strftime("%Y-%m-%dT%H:%M"),
                "end_local": end_dt.strftime("%Y-%m-%dT%H:%M"),
                "start_iso": start_dt.isoformat(),
                "end_iso": end_dt.isoformat(),
                "start_label": start_dt.strftime("%I:%M %p").lstrip("0"),
                "end_label": end_dt.strftime("%I:%M %p").lstrip("0"),
                "status": "available" if snap.available else "full",
                "available": snap.available,
                "lanes_needed": lanes_needed,
                "lanes_free": snap.lanes_free,
                "policy_blockers": list(snap.conflicting_blocks)[:6],
            }
        )
        start_dt += step
    return rows


def compute_quote_for_record(
    *,
    party_size: int,
    lanes_requested: Optional[int],
    start_iso: str,
    end_iso: str,
    timezone: str,
    force_monday_fhe: bool,
    outside_regular_hours: bool,
) -> QuoteResult:
    tz_key = (timezone or "").strip() or "America/Denver"
    z = _zoneinfo_checked(tz_key)
    start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=z)
    if end.tzinfo is None:
        end = end.replace(tzinfo=z)
    return quote_reservation(
        start,
        end,
        party_size,
        lanes_requested,
        force_monday_fhe=force_monday_fhe,
        outside_regular_hours=outside_regular_hours,
        tz_name=tz_key,
    )


def build_reply_draft(rec: db.ReservationRecord) -> str:
    q = rec.quote_json
    total = q.get("total_display") or format_money(int(q.get("total_cents", 0)))
    lines = [
        f"Hi {rec.customer_name.split()[0] if rec.customer_name else 'there'},",
        "",
        "Thanks for your interest in reserving lanes at the BYU Bowling & Games Center.",
        "Here is a quote based on the details you provided (shoe rental is included for reservations):",
        "",
        f"- Date/time: {rec.start_iso} → {rec.end_iso} ({rec.timezone})",
        f"- Party size: {rec.party_size}",
        f"- Lanes planned: {q.get('lane_count', '—')}",
        f"- Pricing: {q.get('rate_description', '')}",
        f"- Estimated total: {total}",
        "",
        "If this looks right, reply to confirm and we’ll send official confirmation from byubowling@byu.edu.",
        "",
        "Notes from our desk:",
        "- Minimum three lanes for standard reservations (Monday FHE has different rules).",
        "- We do not accept same-day reservations except where Monday FHE policy applies.",
        "",
        "Thanks,",
        "BYU Bowling Desk",
    ]
    return "\n".join(lines)


async def send_customer_confirmation_email(
    *,
    customer_name: str,
    customer_email: str,
    request_id: int,
    quote: dict[str, Any],
    start: datetime,
    end: datetime,
    timezone: str,
    party_size: Optional[int] = None,
) -> tuple[bool, str]:
    """
    Send a guest-facing "request received" confirmation via Resend.
    Returns (ok, detail_message) and never raises.
    """
    resend_enabled = (os.getenv("RESEND_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    if not resend_enabled:
        return (False, "")

    app_base = (os.getenv("PUBLIC_APP_URL") or "").strip().rstrip("/")

    subject = f"BYU Bowling reservation confirmed (#{request_id})"
    total_display = str(quote.get("total_display") or "")
    rate_description = str(quote.get("rate_description") or "")
    date_line, time_line = _guest_facing_reservation_date_time(start, end)
    try:
        ln = int(quote.get("lane_count") or 0)
        lanes_txt = "1 lane" if ln == 1 else f"{ln} lanes" if ln > 0 else "—"
    except (TypeError, ValueError):
        lanes_txt = str(quote.get("lane_count") or "—")

    body_lines = [
        f"Hi {customer_name.split()[0] if customer_name else 'there'},",
        "",
        f"Your BYU Bowling reservation is confirmed as #{request_id}.",
        "",
        "Reservation details:",
        f"- Date: {date_line}",
        f"- Time: {time_line} ({timezone})",
        f"- Lanes reserved: {lanes_txt}",
    ]
    if party_size is not None:
        body_lines.append(f"- Party size: {party_size}")
    body_lines.extend(
        [
            f"- Estimated total: {total_display}",
            f"- Pricing details: {rate_description}",
            "",
            "Please arrive a few minutes early for check-in at the desk.",
            "If you need to make a change, reply to this message or contact byubowling@byu.edu.",
        ]
    )
    if app_base:
        body_lines.extend(["", f"Reference: {app_base}/staff/request/{request_id}"])
    body_lines.extend(["", "Thanks,", "BYU Bowling Desk"])
    text_body = "\n".join(body_lines)

    return await send_resend_email(
        subject=subject,
        text=text_body,
        to_email=customer_email,
    )


@app.on_event("startup")
def _startup() -> None:
    db.init_db()


@app.get("/", response_class=HTMLResponse)
async def customer_form(request: Request) -> Any:
    return templates.TemplateResponse(
        "customer.html",
        {
            "request": request,
            "title": "Request a reservation",
            "emailjs_service_id": (os.getenv("EMAILJS_SERVICE_ID") or "").strip(),
            "emailjs_template_id": (os.getenv("EMAILJS_TEMPLATE_ID") or "").strip(),
            "emailjs_public_key": (os.getenv("EMAILJS_PUBLIC_KEY") or "").strip(),
            "stripe_checkout_enabled": _stripe_available(),
        },
    )


@app.get("/chat", response_class=HTMLResponse)
async def chat_page(request: Request) -> Any:
    return templates.TemplateResponse(
        "chat.html",
        {
            "request": request,
            "title": "AI reservation assistant",
            "has_openai": bool(os.getenv("OPENAI_API_KEY")),
        },
    )


@app.get("/contact-emailjs", response_class=HTMLResponse)
async def contact_emailjs_page(request: Request) -> Any:
    return templates.TemplateResponse(
        "contact_emailjs.html",
        {
            "request": request,
            "title": "Contact form (EmailJS)",
        },
    )


@app.get("/reservation-confirmed", response_class=HTMLResponse)
async def reservation_confirmed_page(request: Request) -> Any:
    qp = request.query_params
    return templates.TemplateResponse(
        "reservation_confirmed.html",
        {
            "request": request,
            "title": "Reservation confirmed",
            "request_id": qp.get("request_id", ""),
            "customer_name": qp.get("customer_name", ""),
            "email": qp.get("email", ""),
            "phone": qp.get("phone", ""),
            "when": qp.get("when", ""),
            "lanes": qp.get("lanes", ""),
            "party_size": qp.get("party_size", ""),
            "estimated_total": qp.get("estimated_total", ""),
            "rate_description": qp.get("rate_description", ""),
        },
    )


@app.get("/api/availability/calendar")
async def api_availability_calendar(
    month: str = Query(..., description="YYYY-MM"),
    party_size: int = Query(6, ge=1, le=800),
    duration_hours: int = Query(2, ge=1, le=4),
    timezone: str = Query("America/Denver"),
    lanes_requested: Optional[int] = Query(None, ge=1, le=30),
) -> dict[str, Any]:
    try:
        month_start = datetime.strptime(month, "%Y-%m").date().replace(day=1)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid month: {e}") from e
    next_month = (
        date(month_start.year + 1, 1, 1)
        if month_start.month == 12
        else date(month_start.year, month_start.month + 1, 1)
    )
    day = month_start
    days: list[dict[str, Any]] = []
    while day < next_month:
        slots = _slot_meta_for_day(
            d=day,
            timezone=timezone,
            party_size=party_size,
            duration_hours=duration_hours,
            lanes_requested=lanes_requested,
        )
        avail_count = sum(1 for s in slots if s["available"])
        days.append(
            {
                "date": day.isoformat(),
                "weekday": day.weekday(),
                "available_slots": avail_count,
            }
        )
        day += timedelta(days=1)
    return {"month": month, "party_size": party_size, "duration_hours": duration_hours, "days": days}


@app.get("/api/availability/day")
async def api_availability_day(
    day: str = Query(..., description="YYYY-MM-DD"),
    party_size: int = Query(6, ge=1, le=800),
    duration_hours: int = Query(2, ge=1, le=4),
    timezone: str = Query("America/Denver"),
    lanes_requested: Optional[int] = Query(None, ge=1, le=30),
) -> dict[str, Any]:
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid day: {e}") from e
    slots = _slot_meta_for_day(
        d=d,
        timezone=timezone,
        party_size=party_size,
        duration_hours=duration_hours,
        lanes_requested=lanes_requested,
    )
    return {
        "day": d.isoformat(),
        "party_size": party_size,
        "duration_hours": duration_hours,
        "timezone": timezone,
        "slots": slots,
    }


@app.get("/embed", response_class=RedirectResponse)
async def embed_root() -> RedirectResponse:
    return RedirectResponse("/embed/book", status_code=302)


@app.get("/embed/book", response_class=HTMLResponse)
async def embed_book(request: Request) -> Any:
    return templates.TemplateResponse(
        "embed_book.html",
        {
            "request": request,
            "title": "Reserve lanes",
            "has_openai": bool(os.getenv("OPENAI_API_KEY")),
        },
    )


@app.get("/embed/snippet", response_class=HTMLResponse)
async def embed_snippet_page(request: Request) -> Any:
    return templates.TemplateResponse(
        "embed_snippet.html",
        {
            "request": request,
            "widget_base": public_widget_base(request),
        },
    )


@app.post("/api/chat")
async def api_chat(body: ChatRequestBody) -> dict[str, Any]:
    if not body.messages:
        raise HTTPException(status_code=400, detail="messages required")
    last = body.messages[-1]
    if last.role != "user":
        raise HTTPException(status_code=400, detail="last message must be from user")
    history = [{"role": m.role, "content": m.content} for m in body.messages[:-1]]
    out = await run_turn(last.content, timezone=body.timezone, history=history)
    return {
        "reply_markdown": out.assistant_markdown,
        "structured": out.structured,
        "quote": out.quote,
        "availability": out.availability,
        "can_confirm": out.can_confirm,
        "confirmation_stub": out.confirmation_stub,
    }


@app.post("/api/confirm")
async def api_confirm(body: ConfirmRequestBody) -> dict[str, Any]:
    p = body.proposal
    try:
        party = int(p["party_size"])
        start_iso = str(p["start_iso"])
        end_iso = str(p["end_iso"])
        timezone = str(p.get("timezone") or "America/Denver")
        mon_fhe = bool(p.get("force_monday_fhe"))
        outside = bool(p.get("outside_regular_hours"))
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"invalid proposal: {e}") from e

    tz_key = timezone.strip() or "America/Denver"
    z = _zoneinfo_checked(tz_key)
    start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=z)
    if end.tzinfo is None:
        end = end.replace(tzinfo=z)
    clock = anchor_datetime(tz_key)

    q = quote_reservation(
        start,
        end,
        party,
        None,
        force_monday_fhe=mon_fhe,
        outside_regular_hours=outside,
        tz_name=tz_key,
        now=clock,
    )
    if not q.ok:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Policy or inputs block automatic confirmation",
                "blockers": q.blockers,
            },
        )

    qdict = quote_to_dict(q)
    snap = check_availability(
        start.isoformat(),
        end.isoformat(),
        int(qdict["lane_count"]),
        tz_key,
    )
    if not snap.available:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Those lanes were just booked—refresh and pick another time.",
                "lanes_free": snap.lanes_free,
                "lanes_needed": snap.lanes_needed,
            },
        )

    notes = json.dumps({"confirmation_channel": "ai_chat_demo"}, ensure_ascii=False)
    try:
        rid = db.atomic_confirm_reservation_booking(
            quote_json=qdict,
            status="confirmed_ai",
            source="ai_chat",
            customer_name=body.customer_name.strip(),
            email=body.email.strip(),
            phone=body.phone.strip() or None,
            party_size=party,
            lanes_requested=None,
            start_iso=start.isoformat(),
            end_iso=end.isoformat(),
            timezone=tz_key,
            force_monday_fhe=mon_fhe,
            outside_regular_hours=outside,
            notes=notes,
        )
    except RuntimeError as e:
        if str(e) == "LANES_UNAVAILABLE":
            raise HTTPException(
                status_code=409,
                detail="Lanes no longer available; try another slot.",
            ) from e
        raise

    sheet_sync: Optional[dict[str, Any]] = None
    try:
        if google_sheets.get_spreadsheet_id():
            sheet_sync = google_sheets.sync_to_google_sheet()
    except Exception:
        # Keep booking successful even if Sheets sync has transient issues.
        sheet_sync = None

    return {
        "ok": True,
        "reservation_id": rid,
        "confirmation_text": (
            f"Tentative hold **#{rid}** is in the desk (full alley lane pool updated). "
            f"Estimated total **{qdict['total_display']}**. "
            "Staff still sends the official confirmation from byubowling@byu.edu and collects payment."
        ),
        "quote": qdict,
        "google_sheet_sync": sheet_sync,
    }


@app.post("/submit", response_class=HTMLResponse)
async def customer_submit(
    request: Request,
    format: str = Query(""),
    customer_name: str = Form(...),
    email: str = Form(""),
    phone: str = Form(""),
    party_size: int = Form(...),
    lanes_requested: str = Form(""),
    start_local: str = Form(...),
    end_local: str = Form(...),
    timezone: str = Form("America/Denver"),
    notes: str = Form(""),
) -> Any:
    name_clean = customer_name.strip()
    if not name_clean:
        raise HTTPException(status_code=400, detail="Full name is required.")
    start, end, phone_clean, lanes, force_monday_fhe, qdict = validate_and_quote_web_form_booking(
        party_size=party_size,
        lanes_requested=lanes_requested,
        start_local=start_local,
        end_local=end_local,
        timezone=timezone,
        phone=phone,
        email=email,
    )
    outside_flag = bool(int(qdict.get("outside_hours_fee_cents") or 0))
    try:
        rid = db.atomic_confirm_reservation_booking(
            quote_json=qdict,
            status="confirmed_web",
            source="web_form_confirm",
            customer_name=name_clean,
            email=email.strip(),
            phone=phone_clean or None,
            party_size=party_size,
            lanes_requested=lanes,
            start_iso=start.isoformat(),
            end_iso=end.isoformat(),
            timezone=timezone,
            force_monday_fhe=force_monday_fhe,
            outside_regular_hours=outside_flag,
            notes=notes.strip() or None,
        )
    except RuntimeError as e:
        if str(e) == "LANES_UNAVAILABLE":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Not enough lanes are free for the time you selected. "
                    "Please pick another time or fewer lanes."
                ),
            ) from e
        raise
    email_ok, email_status = await send_customer_confirmation_email(
        customer_name=name_clean,
        customer_email=email.strip(),
        request_id=rid,
        quote=qdict,
        start=start,
        end=end,
        timezone=timezone,
        party_size=party_size,
    )
    is_async_submit = (
        request.headers.get("x-requested-with", "").lower() == "fetch"
        or format.lower() == "json"
    )
    date_guest, time_guest = _guest_facing_reservation_date_time(start, end)
    lanes_for_ui = qdict.get("lane_count")
    confirmation_details = {
        "customer_name": name_clean,
        "email": email.strip(),
        "phone": phone_clean or "",
        "start_local": start.strftime("%Y-%m-%d %I:%M %p"),
        "end_local": end.strftime("%Y-%m-%d %I:%M %p"),
        "timezone": timezone,
        "date": date_guest,
        "time": time_guest,
        "lanes": lanes_for_ui,
        "party_size": party_size,
        "estimated_total": qdict.get("total_display"),
        "rate_description": qdict.get("rate_description"),
    }
    if is_async_submit:
        return JSONResponse(
            {
                "ok": True,
                "request_id": rid,
                "quote": qdict,
                "email_sent": email_ok,
                "email_status": email_status,
                "confirmation": confirmation_details,
                "message": (
                    f"Reservation #{rid} confirmed. A confirmation email was sent."
                    if email_ok
                    else f"Reservation #{rid} confirmed. We could not send the confirmation email right now."
                ),
            }
        )

    return templates.TemplateResponse(
        "customer_done.html",
        {
            "request": request,
            "title": "Request received",
            "quote": qdict,
            "request_id": rid,
            "email_sent": email_ok,
            "email_status": email_status,
        },
    )


@app.post("/api/checkout-reservation")
async def api_checkout_reservation(request: Request, body: WebReservationCheckoutBody) -> Any:
    if stripe is None:
        raise HTTPException(
            status_code=503,
            detail="Stripe library is not installed on this server (pip install stripe).",
        )
    key = _stripe_secret()
    if not key:
        raise HTTPException(
            status_code=503,
            detail="Online card payment is not configured (missing STRIPE_SECRET_KEY).",
        )
    stripe.api_key = key
    if not body.customer_name.strip():
        raise HTTPException(status_code=400, detail="Full name is required.")
    start, end, phone_clean, lanes, force_monday_fhe, qdict = validate_and_quote_web_form_booking(
        party_size=body.party_size,
        lanes_requested=body.lanes_requested,
        start_local=body.start_local,
        end_local=body.end_local,
        timezone=body.timezone,
        phone=body.phone,
        email=body.email,
    )
    total_cents = int(qdict.get("total_cents") or 0)
    if total_cents < 50:
        raise HTTPException(
            status_code=400,
            detail="Estimated total is too small for card checkout.",
        )

    lanes_need = int(qdict.get("lane_count") or 1)
    snap_pre = check_availability(
        start.isoformat(),
        end.isoformat(),
        lanes_need,
        body.timezone.strip(),
    )
    if not snap_pre.available:
        raise HTTPException(
            status_code=409,
            detail=(
                "Not enough lanes are free for this time with the lanes you requested. "
                "Pick another time or fewer lanes."
            ),
        )

    base = _absolute_public_base(request)
    meta = {
        "customer_name": body.customer_name.strip()[:500],
        "email": body.email.strip()[:500],
        "phone": (phone_clean or "")[:500],
        "party_size": str(body.party_size),
        "lanes_requested": str(lanes if lanes is not None else ""),
        "start_iso": start.isoformat()[:500],
        "end_iso": end.isoformat()[:500],
        "timezone": body.timezone.strip()[:80],
        "force_monday_fhe": "1" if force_monday_fhe else "0",
        "guest_notes": body.notes.strip()[:450],
    }
    checkout_payload: dict[str, Any] = {
        "mode": "payment",
        "line_items": [
            {
                "price_data": {
                    "currency": "usd",
                    "unit_amount": total_cents,
                    "product_data": {
                        "name": "BYU Bowling lane reservation (estimated total)",
                        "description": (
                            f"{qdict.get('lane_count', '')} lanes · {body.timezone.strip()}"
                        )[:450],
                    },
                },
                "quantity": 1,
            }
        ],
        "success_url": base + "/?stripe_session={CHECKOUT_SESSION_ID}",
        "cancel_url": base + "/?checkout=cancelled",
        "metadata": meta,
    }
    pref_email = body.email.strip()
    if pref_email:
        checkout_payload["customer_email"] = pref_email
    try:
        checkout_session = stripe.checkout.Session.create(**checkout_payload)
    except stripe.error.StripeError as exc:  # type: ignore[attr-defined]
        raise HTTPException(status_code=502, detail=str(exc.user_message or exc)) from exc

    url = checkout_session.url
    if not url:
        raise HTTPException(status_code=502, detail="Stripe did not return a checkout URL.")
    return JSONResponse({"ok": True, "checkout_url": url})


@app.get("/api/complete-stripe-session")
async def api_complete_stripe_session(session_id: str = "") -> Any:
    """Called from the SPA after Stripe redirects to ``/?stripe_session=…``."""
    try:
        ok, rec, detail = await _finalize_stripe_checkout(session_id)
        if not ok or rec is None:
            return JSONResponse({"ok": False, "detail": detail}, status_code=400)
        return JSONResponse(
            {
                "ok": True,
                "request_id": str(rec.id),
                "confirmation": _stripe_confirmation_payload(rec, detail),
            }
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("complete-stripe-session failed")
        return JSONResponse(
            {
                "ok": False,
                "detail": (
                    "Unexpected server error confirming payment. "
                    "Contact byubowling@byu.edu with your Stripe receipt."
                ),
            },
            status_code=500,
        )


@app.get("/reserve/paid", response_class=HTMLResponse)
async def reserve_paid_return(request: Request, session_id: str = "") -> Any:
    """Legacy success URL; redirects to the home assistant with ``stripe_session``."""
    raw = (session_id or "").strip()
    dest = "/" if not raw else "/?stripe_session=" + quote(raw, safe="")
    return RedirectResponse(dest, status_code=302)


@app.get("/staff/login", response_class=HTMLResponse)
async def staff_login_page(request: Request) -> Any:
    if staff_ok(request):
        return RedirectResponse("/staff", status_code=302)
    return templates.TemplateResponse(
        "staff_login.html",
        {"request": request, "title": "Staff login"},
    )


@app.post("/staff/login")
async def staff_login(
    request: Request,
    password: str = Form(...),
) -> RedirectResponse:
    expected = os.environ.get("STAFF_PASSWORD", "bowling-demo")
    if password != expected:
        return RedirectResponse("/staff/login?err=1", status_code=303)
    request.session["staff"] = True
    return RedirectResponse("/staff", status_code=303)


@app.get("/staff/logout")
async def staff_logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/staff/login", status_code=303)


def _staff_parse_month(month: Optional[str]) -> tuple[int, int]:
    raw = (month or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", raw):
        d = date.today().replace(day=1)
        return d.year, d.month
    y_s, mo_s = raw.split("-", 1)
    try:
        yi, moi = int(y_s), int(mo_s)
        date(yi, moi, 1)
        return yi, moi
    except Exception:
        d = date.today().replace(day=1)
        return d.year, d.month


def _staff_safe_month_query(m: str) -> Optional[str]:
    raw = (m or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}", raw):
        return None
    y_s, mo_s = raw.split("-", 1)
    try:
        yi, moi = int(y_s), int(mo_s)
        date(yi, moi, 1)
        return f"{yi}-{moi:02d}"
    except Exception:
        return None


def _staff_safe_date_query(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None
    return s


def _staff_parse_anchor_date(raw: Optional[str]) -> date:
    safe = _staff_safe_date_query((raw or "").strip())
    if safe:
        y, m, d = [int(x) for x in safe.split("-")]
        return date(y, m, d)
    return date.today()


def _staff_default_anchor_for_month(cal_year: int, cal_month: int) -> date:
    today = date.today()
    if today.year == cal_year and today.month == cal_month:
        return today
    return date(cal_year, cal_month, 1)


def _staff_fmt_month_day(d: date) -> str:
    return f"{d.strftime('%B')} {d.day}"


def _staff_facility_by_weekday() -> dict[int, dict[str, Any]]:
    """Python weekday Monday=0 … Sunday=6. Re-keyed to JS getDay() (Sun=0…Sat=6) in staff_home."""
    return {
        0: {"open": True, "hours_label": "12–8 PM", "start_min": 12 * 60, "end_min": 20 * 60},
        1: {"open": True, "hours_label": "12–8 PM", "start_min": 12 * 60, "end_min": 20 * 60},
        2: {"open": True, "hours_label": "12–8 PM", "start_min": 12 * 60, "end_min": 20 * 60},
        3: {"open": True, "hours_label": "12–8 PM", "start_min": 12 * 60, "end_min": 20 * 60},
        4: {"open": True, "hours_label": "12–8 PM", "start_min": 12 * 60, "end_min": 20 * 60},
        5: {"open": True, "hours_label": "11 AM–8 PM", "start_min": 11 * 60, "end_min": 20 * 60},
        6: {"open": False, "hours_label": "Closed", "start_min": 0, "end_min": 0},
    }


def _staff_calendar_event_dict(rec: db.ReservationRecord) -> dict[str, Any]:
    z = _zoneinfo_fallback_display(rec.timezone)
    start = datetime.fromisoformat(rec.start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(rec.end_iso.replace("Z", "+00:00"))
    if start.tzinfo is None:
        start = start.replace(tzinfo=z)
    else:
        start = start.astimezone(z)
    if end.tzinfo is None:
        end = end.replace(tzinfo=z)
    else:
        end = end.astimezone(z)
    d_iso = db.reservation_local_start_date(rec).isoformat()
    _date_line, time_range = _guest_facing_reservation_date_time(start, end)
    start_m = start.hour * 60 + start.minute
    if end.date() == start.date():
        end_m = end.hour * 60 + end.minute
    else:
        end_m = 20 * 60
    if end_m <= start_m:
        end_m = start_m + 60
    return {
        "id": rec.id,
        "guest": rec.customer_name,
        "email": rec.email,
        "date": d_iso,
        "time_label": db.reservation_local_start_time_label(rec),
        "time_range": time_range,
        "start_min": start_m,
        "end_min": end_m,
        "status": rec.status,
        "source": rec.source,
        "lanes": rec.lanes_requested or rec.quote_json.get("lane_count", "—"),
        "total_display": rec.quote_json.get("total_display", "—"),
    }


def _staff_calendar_weeks(
    cal_year: int,
    cal_month: int,
    entries_by_iso: dict[str, list[dict[str, Any]]],
) -> list[list[dict[str, Any]]]:
    today_iso = date.today().isoformat()
    cal = calendar.Calendar(firstweekday=calendar.SUNDAY)
    weeks: list[list[dict[str, Any]]] = []
    for week in cal.monthdatescalendar(cal_year, cal_month):
        row: list[dict[str, Any]] = []
        for d in week:
            iso = d.isoformat()
            in_month = d.month == cal_month and d.year == cal_year
            row.append(
                {
                    "iso": iso,
                    "day_num": d.day if in_month else None,
                    "in_month": in_month,
                    "is_today": iso == today_iso,
                    "entries": (list(entries_by_iso.get(iso, [])) if in_month else []),
                }
            )
        weeks.append(row)
    return weeks


@app.get("/staff", response_class=HTMLResponse)
async def staff_home(request: Request) -> Any:
    require_staff(request)
    ym = request.query_params.get("month")
    view_raw = (request.query_params.get("view") or "").strip().lower()
    view = view_raw if view_raw in ("month", "week", "day") else "month"
    if view == "month":
        cy, cm = _staff_parse_month(ym)
        anchor = _staff_default_anchor_for_month(cy, cm)
    else:
        anchor = _staff_parse_anchor_date(request.query_params.get("date"))
        cy, cm = anchor.year, anchor.month
    rows = db.list_requests(500)
    by_iso: dict[str, list[db.ReservationRecord]] = defaultdict(list)
    for rec in rows:
        d_iso = db.reservation_local_start_date(rec).isoformat()
        by_iso[d_iso].append(rec)
    for iso_key in list(by_iso.keys()):
        by_iso[iso_key].sort(key=lambda r: r.start_iso)

    entries_by_iso: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for iso_key, group in by_iso.items():
        for rec in group:
            entries_by_iso[iso_key].append(
                {
                    "id": rec.id,
                    "guest": rec.customer_name,
                    "email": rec.email,
                    "time_label": db.reservation_local_start_time_label(rec),
                    "status": rec.status,
                    "source": rec.source,
                    "lanes": rec.lanes_requested or rec.quote_json.get("lane_count", "—"),
                    "total_display": rec.quote_json.get("total_display", "—"),
                }
            )

    if cm == 1:
        prev_y, prev_m = cy - 1, 12
    else:
        prev_y, prev_m = cy, cm - 1
    if cm == 12:
        next_y, next_m = cy + 1, 1
    else:
        next_y, next_m = cy, cm + 1
    month_head = date(cy, cm, 1).strftime("%B %Y")
    cal_month_str = _staff_safe_month_query(f"{cy}-{cm:02d}") or f"{cy}-{cm:02d}"
    prev_month_q = (
        _staff_safe_month_query(f"{prev_y}-{prev_m:02d}") or f"{prev_y}-{prev_m:02d}"
    )
    next_month_q = (
        _staff_safe_month_query(f"{next_y}-{next_m:02d}") or f"{next_y}-{next_m:02d}"
    )
    anchor_str = anchor.isoformat()
    today_iso = date.today().isoformat()

    if view == "month":
        nav_prev = f"/staff?view=month&month={prev_month_q}"
        nav_next = f"/staff?view=month&month={next_month_q}"
        nav_title = month_head
        nav_today = "/staff?view=month"
        nav_prev_label = f"← {prev_month_q}"
        nav_next_label = f"{next_month_q} →"
    elif view == "week":
        nav_prev = f"/staff?view=week&date={(anchor - timedelta(days=7)).isoformat()}"
        nav_next = f"/staff?view=week&date={(anchor + timedelta(days=7)).isoformat()}"
        sun = anchor - timedelta(days=(anchor.weekday() + 1) % 7)
        sat = sun + timedelta(days=6)
        nav_title = f"{_staff_fmt_month_day(sun)} – {_staff_fmt_month_day(sat)}, {sun.year}"
        nav_today = f"/staff?view=week&date={today_iso}"
        nav_prev_label = "← Previous week"
        nav_next_label = "Next week →"
    else:
        nav_prev = f"/staff?view=day&date={(anchor - timedelta(days=1)).isoformat()}"
        nav_next = f"/staff?view=day&date={(anchor + timedelta(days=1)).isoformat()}"
        nav_title = f"{anchor.strftime('%A')}, {_staff_fmt_month_day(anchor)}, {anchor.year}"
        nav_today = f"/staff?view=day&date={today_iso}"
        nav_prev_label = "← Previous day"
        nav_next_label = "Next day →"

    # JS Date.getDay(): Sunday=0 … Saturday=6. Internal table uses Python weekday.
    _py_facility = _staff_facility_by_weekday()
    facility_json = {
        str(js): _py_facility[(js + 6) % 7] for js in range(7)
    }
    events_payload = [_staff_calendar_event_dict(rec) for rec in rows]
    calendar_bootstrap = {
        "view": view,
        "anchorDate": anchor_str,
        "calMonthStr": cal_month_str,
        "events": events_payload,
        "facilityByWeekday": facility_json,
    }

    return templates.TemplateResponse(
        "staff_calendar.html",
        {
            "request": request,
            "title": "Reservation calendar",
            "view": view,
            "anchor_date_str": anchor_str,
            "calendar_weeks": (
                _staff_calendar_weeks(cy, cm, entries_by_iso)
                if view == "month"
                else []
            ),
            "cal_month_str": cal_month_str,
            "cal_year": cy,
            "cal_month": cm,
            "month_heading": month_head,
            "prev_month": prev_month_q,
            "next_month": next_month_q,
            "staff_nav": {
                "prev_href": nav_prev,
                "next_href": nav_next,
                "title": nav_title,
                "today_href": nav_today,
                "prev_label": nav_prev_label,
                "next_label": nav_next_label,
            },
            "calendar_bootstrap": calendar_bootstrap,
            "create_err": (request.query_params.get("create_err") or "").strip(),
            "flash_err": (request.query_params.get("err") or "").strip(),
            "timezone_choices": [
                "America/Denver",
                "America/Los_Angeles",
                "America/Chicago",
                "America/New_York",
            ],
        },
    )


@app.get("/staff/table", response_class=HTMLResponse)
async def staff_queue_table(request: Request) -> Any:
    require_staff(request)
    rows = db.list_requests()
    return templates.TemplateResponse(
        "staff_list.html",
        {"request": request, "title": "Reservation desk", "rows": rows},
    )


@app.post("/staff/request/new")
async def staff_create_request(
    request: Request,
    customer_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
    party_size: int = Form(...),
    lanes_requested: str = Form(""),
    start_iso: str = Form(...),
    end_iso: str = Form(...),
    timezone: str = Form("America/Denver"),
    force_monday_fhe: str = Form(""),
    outside_regular_hours: str = Form(""),
    notes: str = Form(""),
    staff_reply_draft: str = Form(""),
    status: str = Form("pending"),
    return_month_hint: str = Form(""),
    return_view: str = Form(""),
    return_date: str = Form(""),
) -> RedirectResponse:
    require_staff(request)
    lanes: Optional[int] = None
    if lanes_requested.strip().isdigit():
        lanes = int(lanes_requested.strip())
    tz_strip = timezone.strip()
    rq_month = _staff_safe_month_query(return_month_hint.strip())
    rv = (return_view or "").strip().lower()
    rd = _staff_safe_date_query((return_date or "").strip())
    if rv in ("week", "day") and rd:
        bounce = f"/staff?view={rv}&date={rd}"
    elif rq_month:
        bounce = f"/staff?view=month&month={rq_month}"
    else:
        bounce = "/staff?view=month"
    _qe = "?" if "?" not in bounce else "&"

    try:
        q = compute_quote_for_record(
            party_size=party_size,
            lanes_requested=lanes,
            start_iso=start_iso.strip(),
            end_iso=end_iso.strip(),
            timezone=tz_strip,
            force_monday_fhe=bool(force_monday_fhe),
            outside_regular_hours=bool(outside_regular_hours),
        )
    except HTTPException as exc:
        msg = (
            str(exc.detail)
            if isinstance(exc.detail, str)
            else "Pricing could not be computed (check timezone, date range, ISO times)."
        )
        return RedirectResponse(
            f"{bounce}{_qe}create_err={quote_plus(msg)}", status_code=303
        )
    except Exception:
        return RedirectResponse(
            f"{bounce}{_qe}create_err={quote_plus('Invalid date/time or timezone for pricing.')}",
            status_code=303,
        )

    qdict = quote_to_dict(q)
    reply_text = staff_reply_draft.strip() if staff_reply_draft.strip() else None
    try:
        rid = db.insert_request(
            status=status.strip(),
            source="staff_calendar",
            customer_name=customer_name.strip(),
            email=email.strip(),
            phone=phone.strip() or None,
            party_size=party_size,
            lanes_requested=lanes,
            start_iso=start_iso.strip(),
            end_iso=end_iso.strip(),
            timezone=tz_strip,
            force_monday_fhe=bool(force_monday_fhe),
            outside_regular_hours=bool(outside_regular_hours),
            notes=notes.strip() or None,
            raw_email=None,
            quote_json=qdict,
            staff_reply_draft=reply_text,
        )
    except Exception as e:
        return RedirectResponse(
            f"{bounce}{_qe}create_err={quote_plus(str(e))}", status_code=303
        )

    lanes_need = int(qdict.get("lane_count") or 1)
    try:
        db.insert_lane_booking(
            reservation_request_id=rid,
            start_iso=start_iso.strip(),
            end_iso=end_iso.strip(),
            lanes=lanes_need,
            label=customer_name.strip()[:120],
        )
    except Exception:
        logger.exception("lane_booking insert failed for new staff request #%s", rid)

    inserted = db.get_request(rid)
    if inserted:
        m_iso = db.reservation_local_start_date(inserted).isoformat()
        y_s, ms, _ds = m_iso.split("-", 2)
        redirect_month = _staff_safe_month_query(f"{y_s}-{ms}")
        if rv in ("week", "day") and rd:
            dest = f"/staff?view={rv}&date={rd}"
        elif redirect_month:
            dest = f"/staff?view=month&month={redirect_month}"
        else:
            dest = "/staff?view=month"
        return RedirectResponse(dest, status_code=303)

    return RedirectResponse(bounce, status_code=303)


@app.post("/staff/request/{rid}/delete")
async def staff_delete_request(
    request: Request,
    rid: int,
    return_month: str = Form(""),
    return_view: str = Form(""),
    return_date: str = Form(""),
) -> RedirectResponse:
    require_staff(request)
    if not db.delete_reservation_request(rid):
        raise HTTPException(status_code=404, detail="Reservation not found")
    dest = "/staff?view=month"
    rv = (return_view or "").strip().lower()
    rd = _staff_safe_date_query((return_date or "").strip())
    if rv in ("week", "day") and rd:
        dest = f"/staff?view={rv}&date={rd}"
    else:
        safe = _staff_safe_month_query(return_month)
        if safe:
            dest = f"/staff?view=month&month={safe}"
    return RedirectResponse(dest, status_code=303)


@app.get("/staff/lanes", response_class=HTMLResponse)
async def staff_lanes_board(request: Request) -> Any:
    require_staff(request)
    bookings = db.list_lane_bookings(250)
    return templates.TemplateResponse(
        "staff_lanes.html",
        {"request": request, "title": "Lane calendar (pool)", "bookings": bookings},
    )


@app.get("/staff/google-sheets", response_class=HTMLResponse)
async def staff_google_sheets_page(request: Request) -> Any:
    require_staff(request)
    sid = google_sheets.get_spreadsheet_id()
    configured = bool(sid)
    return templates.TemplateResponse(
        "staff_google_sheets.html",
        {
            "request": request,
            "title": "Google Sheets sync",
            "configured": configured,
            "sheet_id": sid or "",
            "sheet_url": google_sheets.spreadsheet_url(sid) if sid else "",
            "error": request.query_params.get("error") or "",
            "message": request.query_params.get("msg") or "",
        },
    )


@app.post("/staff/google-sheets/create")
async def staff_google_sheets_create(request: Request) -> RedirectResponse:
    require_staff(request)
    try:
        created = google_sheets.create_new_sheet()
        google_sheets.sync_to_google_sheet(created.spreadsheet_id)
        msg = f"Created new Google Sheet and synced reservations: {created.spreadsheet_id}"
        return RedirectResponse(
            f"/staff/google-sheets?msg={quote_plus(msg)}", status_code=303
        )
    except Exception as e:
        return RedirectResponse(
            f"/staff/google-sheets?error={quote_plus(str(e))}", status_code=303
        )


@app.post("/staff/google-sheets/sync")
async def staff_google_sheets_sync(request: Request) -> RedirectResponse:
    require_staff(request)
    try:
        out = google_sheets.sync_to_google_sheet()
        msg = f"Synced {out['rows_written']} rows to Google Sheets."
        return RedirectResponse(
            f"/staff/google-sheets?msg={quote_plus(msg)}", status_code=303
        )
    except Exception as e:
        return RedirectResponse(
            f"/staff/google-sheets?error={quote_plus(str(e))}", status_code=303
        )


@app.get("/staff/request/{rid}", response_class=HTMLResponse)
async def staff_detail(request: Request, rid: int) -> Any:
    require_staff(request)
    rec = db.get_request(rid)
    if not rec:
        raise HTTPException(status_code=404)
    reply = rec.staff_reply_draft or build_reply_draft(rec)
    return templates.TemplateResponse(
        "staff_detail.html",
        {
            "request": request,
            "title": f"Request #{rid}",
            "rec": rec,
            "reply_draft": reply,
            "has_openai": bool(os.getenv("OPENAI_API_KEY")),
        },
    )


@app.post("/staff/request/{rid}/recompute")
async def staff_recompute(request: Request, rid: int) -> RedirectResponse:
    require_staff(request)
    rec = db.get_request(rid)
    if not rec:
        raise HTTPException(status_code=404)
    q = compute_quote_for_record(
        party_size=rec.party_size,
        lanes_requested=rec.lanes_requested,
        start_iso=rec.start_iso,
        end_iso=rec.end_iso,
        timezone=rec.timezone,
        force_monday_fhe=rec.force_monday_fhe,
        outside_regular_hours=rec.outside_regular_hours,
    )
    db.update_request(rid, quote_json=quote_to_dict(q))
    return RedirectResponse(f"/staff/request/{rid}", status_code=303)


@app.post("/staff/request/{rid}/save")
async def staff_save(
    request: Request,
    rid: int,
    customer_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
    party_size: int = Form(...),
    lanes_requested: str = Form(""),
    start_iso: str = Form(...),
    end_iso: str = Form(...),
    timezone: str = Form("America/Denver"),
    force_monday_fhe: str = Form(""),
    outside_regular_hours: str = Form(""),
    notes: str = Form(""),
    staff_reply_draft: str = Form(...),
    status: str = Form("pending"),
) -> RedirectResponse:
    require_staff(request)
    rec = db.get_request(rid)
    if not rec:
        raise HTTPException(status_code=404)
    lanes: Optional[int] = None
    if lanes_requested.strip().isdigit():
        lanes = int(lanes_requested.strip())
    db.update_request(
        rid,
        customer_name=customer_name.strip(),
        email=email.strip(),
        phone=phone.strip() or None,
        party_size=party_size,
        lanes_requested=lanes,
        start_iso=start_iso.strip(),
        end_iso=end_iso.strip(),
        timezone=timezone.strip(),
        force_monday_fhe=bool(force_monday_fhe),
        outside_regular_hours=bool(outside_regular_hours),
        notes=notes.strip() or None,
        staff_reply_draft=staff_reply_draft,
        status=status,
    )
    q = compute_quote_for_record(
        party_size=party_size,
        lanes_requested=lanes,
        start_iso=start_iso.strip(),
        end_iso=end_iso.strip(),
        timezone=timezone.strip(),
        force_monday_fhe=bool(force_monday_fhe),
        outside_regular_hours=bool(outside_regular_hours),
    )
    qdict = quote_to_dict(q)
    db.update_request(rid, quote_json=qdict)
    lanes_need = int(qdict.get("lane_count") or 1)
    try:
        db.delete_lane_bookings_for_reservation(rid)
        db.insert_lane_booking(
            reservation_request_id=rid,
            start_iso=start_iso.strip(),
            end_iso=end_iso.strip(),
            lanes=lanes_need,
            label=(customer_name.strip() or "Reservation")[:120],
        )
    except Exception:
        logger.exception("lane_booking sync failed after staff save for #%s", rid)
    return RedirectResponse(f"/staff/request/{rid}", status_code=303)


@app.post("/staff/request/{rid}/parse-email")
async def staff_parse_email(
    request: Request,
    rid: int,
    raw_email: str = Form(...),
) -> RedirectResponse:
    require_staff(request)
    rec = db.get_request(rid)
    if not rec:
        raise HTTPException(status_code=404)
    extracted = await parse_email_body(raw_email)
    updates: dict[str, Any] = {"raw_email": raw_email}
    if extracted.get("customer_name"):
        updates["customer_name"] = str(extracted["customer_name"])
    if extracted.get("email"):
        updates["email"] = str(extracted["email"])
    if extracted.get("phone"):
        updates["phone"] = str(extracted["phone"])
    if extracted.get("party_size") is not None:
        try:
            updates["party_size"] = int(extracted["party_size"])
        except (TypeError, ValueError):
            pass
    if extracted.get("lanes_requested") is not None:
        try:
            updates["lanes_requested"] = int(extracted["lanes_requested"])
        except (TypeError, ValueError):
            pass
    if extracted.get("start_iso"):
        updates["start_iso"] = str(extracted["start_iso"])
    if extracted.get("end_iso"):
        updates["end_iso"] = str(extracted["end_iso"])
    note_add = extracted.get("notes")
    if note_add:
        prev = rec.notes or ""
        combo = (prev + "\n" + str(note_add)).strip()
        updates["notes"] = combo
    db.update_request(rid, **updates)
    merged = db.get_request(rid)
    assert merged
    q = compute_quote_for_record(
        party_size=merged.party_size,
        lanes_requested=merged.lanes_requested,
        start_iso=merged.start_iso,
        end_iso=merged.end_iso,
        timezone=merged.timezone,
        force_monday_fhe=merged.force_monday_fhe,
        outside_regular_hours=merged.outside_regular_hours,
    )
    db.update_request(rid, quote_json=quote_to_dict(q))
    return RedirectResponse(f"/staff/request/{rid}", status_code=303)


@app.get("/staff/export.csv")
async def staff_export_csv(request: Request) -> Response:
    require_staff(request)
    rows = db.list_requests(500)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "id",
            "status",
            "created_at",
            "customer_name",
            "email",
            "phone",
            "party_size",
            "lanes_requested",
            "start_iso",
            "end_iso",
            "timezone",
            "mon_fhe",
            "outside_hours",
            "total_cents",
            "lane_count",
            "pricing_mode",
            "notes",
        ]
    )
    for r in rows:
        q = r.quote_json
        w.writerow(
            [
                r.id,
                r.status,
                r.created_at,
                r.customer_name,
                r.email,
                r.phone or "",
                r.party_size,
                r.lanes_requested or "",
                r.start_iso,
                r.end_iso,
                r.timezone,
                int(r.force_monday_fhe),
                int(r.outside_regular_hours),
                q.get("total_cents", ""),
                q.get("lane_count", ""),
                q.get("pricing_mode", ""),
                (r.notes or "").replace("\n", " | "),
            ]
        )
    data = buf.getvalue()
    return PlainTextResponse(
        data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="reservations_export.csv"'},
    )


def _build_lane_sheet_csv() -> str:
    rows = db.list_lane_sheet_rows(500)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Time", "Lane", "Status", "Name", "Party Size"])
    for r in rows:
        start = datetime.fromisoformat(str(r["start_iso"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(r["end_iso"]).replace("Z", "+00:00"))
        label = str(r.get("label") or "Reservation")
        party_size = r.get("party_size")
        for lane in range(1, int(r["lanes"]) + 1):
            w.writerow(
                [
                    start.date().isoformat(),
                    f"{start.strftime('%H:%M')} - {end.strftime('%H:%M')}",
                    lane,
                    "Booked",
                    label,
                    party_size if party_size is not None else "",
                ]
            )
    return buf.getvalue()


@app.get("/staff/lanes_sheet.csv")
async def staff_lanes_sheet_csv(request: Request) -> Response:
    require_staff(request)
    return PlainTextResponse(
        _build_lane_sheet_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="lane_availability_sheet.csv"'},
    )


@app.get("/lane-sheet.csv")
async def public_lanes_sheet_csv() -> Response:
    """
    Public spreadsheet feed for dashboarding (no staff login required).
    """
    return PlainTextResponse(
        _build_lane_sheet_csv(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="lane_availability_sheet.csv"'},
    )


@app.post("/api/sms/twilio")
async def twilio_sms_webhook(
    Body: str = Form(""),
    From: str = Form(""),
) -> Response:
    text = (Body or "").strip()
    phone = (From or "").strip()
    if not phone:
        raise HTTPException(status_code=400, detail="missing sender phone")
    if not text:
        return _twiml_message_response("Please send a message with your booking details.")

    db.save_sms_message(phone=phone, direction="inbound", content=text)
    session = db.get_sms_session(phone)
    timezone = (session or {}).get("timezone") or "America/Denver"

    lowered = text.lower()
    if lowered.startswith("confirm"):
        if not session or not session.get("last_proposal_json"):
            reply = "I do not have a pending quote yet. Tell me day, time, and party size first."
            db.save_sms_message(phone=phone, direction="outbound", content=reply)
            return _twiml_message_response(reply)
        proposal = json.loads(str(session["last_proposal_json"]))
        if _sms_needs_contact(session):
            reply = (
                "Almost done. Reply with: "
                "`Name is Your Name` and `Email is your@email.com` "
                "then send CONFIRM again."
            )
            db.save_sms_message(phone=phone, direction="outbound", content=reply)
            return _twiml_message_response(reply)
        customer_name = str(session.get("customer_name") or "").strip()
        email = str(session.get("customer_email") or "").strip()
        try:
            confirm = await api_confirm(
                ConfirmRequestBody(
                    proposal=proposal,
                    customer_name=customer_name,
                    email=email,
                    phone=phone,
                )
            )
        except HTTPException as e:
            detail = e.detail if isinstance(e.detail, str) else json.dumps(e.detail)
            reply = f"Could not confirm that slot: {detail}. Want me to suggest nearby times?"
            db.save_sms_message(phone=phone, direction="outbound", content=reply)
            return _twiml_message_response(reply)

        rid = confirm["reservation_id"]
        total = confirm["quote"]["total_display"]
        reply = (
            f"Confirmed! Reservation #{rid} is now held. Estimated total {total}. "
            "You will receive official follow-up from BYU Bowling staff."
        )
        db.save_sms_message(phone=phone, direction="outbound", content=reply)
        return _twiml_message_response(reply)

    if "name is " in lowered or "email" in lowered:
        extracted = _sms_extract_contact(text)
        db.upsert_sms_session(
            phone=phone,
            timezone=timezone,
            customer_name=extracted.get("name"),
            customer_email=extracted.get("email"),
        )

    history = db.get_sms_history(phone, limit=12)
    out = await run_turn(text, timezone=timezone, history=history)
    reply = out.assistant_markdown

    if out.can_confirm and out.confirmation_stub:
        proposal = json.loads(out.confirmation_stub)
        db.upsert_sms_session(phone=phone, timezone=timezone, last_proposal_json=proposal)
        reply += "\n\nReply with CONFIRM to book this exact slot."
        if _sms_needs_contact(db.get_sms_session(phone)):
            reply += "\nAlso include: `Name is ...` and `Email is ...`."

    db.save_sms_message(phone=phone, direction="outbound", content=reply)
    return _twiml_message_response(reply)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
