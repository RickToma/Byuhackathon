from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Generator, Optional


DB_PATH = Path(__file__).resolve().parent.parent / "data" / "reservations.db"


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    c = connect()
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db() -> None:
    with get_conn() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS reservation_requests (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL,
              status TEXT NOT NULL,
              source TEXT NOT NULL,
              customer_name TEXT NOT NULL,
              email TEXT NOT NULL,
              phone TEXT,
              party_size INTEGER NOT NULL,
              lanes_requested INTEGER,
              start_iso TEXT NOT NULL,
              end_iso TEXT NOT NULL,
              timezone TEXT NOT NULL DEFAULT 'America/Denver',
              force_monday_fhe INTEGER NOT NULL DEFAULT 0,
              outside_regular_hours INTEGER NOT NULL DEFAULT 0,
              notes TEXT,
              raw_email TEXT,
              quote_json TEXT NOT NULL,
              staff_reply_draft TEXT
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS lane_bookings (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              reservation_request_id INTEGER,
              start_iso TEXT NOT NULL,
              end_iso TEXT NOT NULL,
              lanes INTEGER NOT NULL,
              label TEXT,
              created_at TEXT NOT NULL,
              FOREIGN KEY (reservation_request_id) REFERENCES reservation_requests(id)
            )
            """
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_lane_bookings_overlap "
            "ON lane_bookings(start_iso, end_iso)"
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sms_sessions (
              phone TEXT PRIMARY KEY,
              timezone TEXT NOT NULL DEFAULT 'America/Denver',
              customer_name TEXT,
              customer_email TEXT,
              last_proposal_json TEXT,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS sms_messages (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              phone TEXT NOT NULL,
              direction TEXT NOT NULL,
              content TEXT NOT NULL,
              created_at TEXT NOT NULL
            )
            """
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_sms_messages_phone_created "
            "ON sms_messages(phone, created_at)"
        )
        _maybe_seed_demo_lane_bookings(c)


def _maybe_seed_demo_lane_bookings(c: sqlite3.Connection) -> None:
    """One busy block so demos show real availability math."""
    import os

    from zoneinfo import ZoneInfo

    if os.environ.get("DISABLE_DEMO_LANE_SEED"):
        return
    n = c.execute("SELECT COUNT(*) AS n FROM lane_bookings").fetchone()["n"]
    if n:
        return
    tz = os.environ.get("DEMO_TIMEZONE", "America/Denver")
    # Default Wednesday so “Friday night” demos still have room for full-alley rules.
    day = os.environ.get("DEMO_BUSY_DAY", "2026-05-13")
    label = os.environ.get("DEMO_BUSY_LABEL", "League / hold (demo)")
    try:
        z = ZoneInfo(tz)
        start_dt = datetime.fromisoformat(f"{day}T18:00:00").replace(tzinfo=z)
        end_dt = datetime.fromisoformat(f"{day}T22:00:00").replace(tzinfo=z)
        start = start_dt.isoformat()
        end = end_dt.isoformat()
        now = datetime.utcnow().isoformat() + "Z"
        c.execute(
            """
            INSERT INTO lane_bookings (
              reservation_request_id, start_iso, end_iso, lanes, label, created_at
            ) VALUES (?,?,?,?,?,?)
            """,
            (None, start, end, int(os.environ.get("DEMO_BUSY_LANES", "8")), label, now),
        )
    except Exception:
        # Best-effort demo seed; skip if env malformed
        pass


def sum_overlapping_lanes(
    start: datetime,
    end: datetime,
    *,
    exclude_reservation_id: Optional[int] = None,
    default_tz: str = "America/Denver",
) -> tuple[int, list[str]]:
    from app.timeparse import parse_iso, ranges_overlap

    with get_conn() as c:
        rows = c.execute(
            "SELECT lanes, COALESCE(label,'hold') AS label, start_iso, end_iso, "
            "reservation_request_id FROM lane_bookings"
        ).fetchall()
    total = 0
    labels: list[str] = []
    for r in rows:
        if exclude_reservation_id is not None and r["reservation_request_id"] == exclude_reservation_id:
            continue
        b0 = parse_iso(r["start_iso"], default_tz)
        b1 = parse_iso(r["end_iso"], default_tz)
        if ranges_overlap(start, end, b0, b1):
            total += int(r["lanes"])
            labels.append(f"{r['label']} ({r['lanes']} lanes)")
    return total, labels


def insert_lane_booking(
    *,
    reservation_request_id: Optional[int],
    start_iso: str,
    end_iso: str,
    lanes: int,
    label: Optional[str],
) -> int:
    now = datetime.utcnow().isoformat() + "Z"
    with get_conn() as c:
        cur = c.execute(
            """
            INSERT INTO lane_bookings (
              reservation_request_id, start_iso, end_iso, lanes, label, created_at
            ) VALUES (?,?,?,?,?,?)
            """,
            (
                reservation_request_id,
                start_iso,
                end_iso,
                lanes,
                label,
                now,
            ),
        )
        return int(cur.lastrowid)


def delete_lane_bookings_for_reservation(rid: int) -> None:
    with get_conn() as c:
        c.execute("DELETE FROM lane_bookings WHERE reservation_request_id=?", (rid,))


def list_lane_bookings(limit: int = 100) -> list[dict[str, Any]]:
    with get_conn() as c:
        rows = c.execute(
            "SELECT * FROM lane_bookings ORDER BY start_iso DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def list_lane_sheet_rows(limit: int = 500) -> list[dict[str, Any]]:
    """
    Flattened rows for spreadsheet/dashboard export.
    """
    with get_conn() as c:
        rows = c.execute(
            """
            SELECT
              lb.start_iso,
              lb.end_iso,
              lb.lanes,
              COALESCE(lb.label, 'Reservation') AS label,
              rr.party_size
            FROM lane_bookings lb
            LEFT JOIN reservation_requests rr
              ON rr.id = lb.reservation_request_id
            ORDER BY lb.start_iso DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def atomic_confirm_reservation_booking(
    *,
    quote_json: dict[str, Any],
    status: str,
    source: str,
    customer_name: str,
    email: str,
    phone: Optional[str],
    party_size: int,
    lanes_requested: Optional[int],
    start_iso: str,
    end_iso: str,
    timezone: str,
    force_monday_fhe: bool,
    outside_regular_hours: bool,
    notes: Optional[str],
) -> int:
    """
    Insert reservation + lane hold in one connection; rolls back if pool exhausted.
    """
    from app.pricing import lanes_from_party
    from app.timeparse import parse_iso, ranges_overlap

    start_dt = parse_iso(start_iso, timezone)
    end_dt = parse_iso(end_iso, timezone)

    lanes_need = lanes_requested if lanes_requested is not None else lanes_from_party(party_size)
    qc = int(quote_json.get("lane_count", lanes_need))
    if qc != lanes_need:
        # Trust pricing engine canonical lane requirement (full alley rules bump count).
        lanes_need = max(lanes_need, qc)

    now = datetime.utcnow().isoformat() + "Z"
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT lanes, start_iso, end_iso FROM lane_bookings",
        ).fetchall()
        used = 0
        for r in rows:
            b0 = parse_iso(r["start_iso"], timezone)
            b1 = parse_iso(r["end_iso"], timezone)
            if ranges_overlap(start_dt, end_dt, b0, b1):
                used += int(r["lanes"])
        from app.availability import TOTAL_LANES

        if used + lanes_need > TOTAL_LANES:
            conn.rollback()
            raise RuntimeError("LANES_UNAVAILABLE")

        cur = conn.execute(
            """
            INSERT INTO reservation_requests (
              created_at, updated_at, status, source,
              customer_name, email, phone, party_size, lanes_requested,
              start_iso, end_iso, timezone, force_monday_fhe, outside_regular_hours,
              notes, raw_email, quote_json, staff_reply_draft
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                now,
                now,
                status,
                source,
                customer_name,
                email,
                phone,
                party_size,
                lanes_requested,
                start_iso,
                end_iso,
                timezone,
                int(force_monday_fhe),
                int(outside_regular_hours),
                notes,
                None,
                json.dumps(quote_json),
                None,
            ),
        )
        rid = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO lane_bookings (
              reservation_request_id, start_iso, end_iso, lanes, label, created_at
            ) VALUES (?,?,?,?,?,?)
            """,
            (
                rid,
                start_iso,
                end_iso,
                lanes_need,
                customer_name,
                now,
            ),
        )
        conn.commit()
        return rid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@dataclass
class ReservationRecord:
    id: int
    created_at: str
    updated_at: str
    status: str
    source: str
    customer_name: str
    email: str
    phone: Optional[str]
    party_size: int
    lanes_requested: Optional[int]
    start_iso: str
    end_iso: str
    timezone: str
    force_monday_fhe: bool
    outside_regular_hours: bool
    notes: Optional[str]
    raw_email: Optional[str]
    quote_json: dict[str, Any]
    staff_reply_draft: Optional[str]


def row_to_record(row: sqlite3.Row) -> ReservationRecord:
    return ReservationRecord(
        id=row["id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        status=row["status"],
        source=row["source"],
        customer_name=row["customer_name"],
        email=row["email"],
        phone=row["phone"],
        party_size=row["party_size"],
        lanes_requested=row["lanes_requested"],
        start_iso=row["start_iso"],
        end_iso=row["end_iso"],
        timezone=row["timezone"],
        force_monday_fhe=bool(row["force_monday_fhe"]),
        outside_regular_hours=bool(row["outside_regular_hours"]),
        notes=row["notes"],
        raw_email=row["raw_email"],
        quote_json=json.loads(row["quote_json"]),
        staff_reply_draft=row["staff_reply_draft"],
    )


def find_request_id_by_stripe_checkout_session(session_id: str) -> Optional[int]:
    """Idempotency: avoid duplicate inserts if the guest refreshes after Stripe redirects."""
    if not session_id.strip():
        return None
    token = session_id.strip()
    with get_conn() as c:
        rows = c.execute(
            "SELECT id, notes FROM reservation_requests WHERE notes IS NOT NULL AND notes LIKE ?",
            ("%stripe_checkout_session_id%",),
        ).fetchall()
    for row in rows:
        raw = row["notes"]
        if not raw:
            continue
        try:
            blob = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(blob, dict) and blob.get("stripe_checkout_session_id") == token:
            return int(row["id"])
    return None


def insert_request(
    *,
    status: str,
    source: str,
    customer_name: str,
    email: str,
    phone: Optional[str],
    party_size: int,
    lanes_requested: Optional[int],
    start_iso: str,
    end_iso: str,
    timezone: str,
    force_monday_fhe: bool,
    outside_regular_hours: bool,
    notes: Optional[str],
    raw_email: Optional[str],
    quote_json: dict[str, Any],
    staff_reply_draft: Optional[str],
) -> int:
    now = datetime.utcnow().isoformat() + "Z"
    with get_conn() as c:
        cur = c.execute(
            """
            INSERT INTO reservation_requests (
              created_at, updated_at, status, source,
              customer_name, email, phone, party_size, lanes_requested,
              start_iso, end_iso, timezone, force_monday_fhe, outside_regular_hours,
              notes, raw_email, quote_json, staff_reply_draft
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                now,
                now,
                status,
                source,
                customer_name,
                email,
                phone,
                party_size,
                lanes_requested,
                start_iso,
                end_iso,
                timezone,
                int(force_monday_fhe),
                int(outside_regular_hours),
                notes,
                raw_email,
                json.dumps(quote_json),
                staff_reply_draft,
            ),
        )
        return int(cur.lastrowid)


def update_request(
    rid: int,
    *,
    status: Optional[str] = None,
    customer_name: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    party_size: Optional[int] = None,
    lanes_requested: Optional[int] = None,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
    timezone: Optional[str] = None,
    force_monday_fhe: Optional[bool] = None,
    outside_regular_hours: Optional[bool] = None,
    notes: Optional[str] = None,
    raw_email: Optional[str] = None,
    quote_json: Optional[dict[str, Any]] = None,
    staff_reply_draft: Optional[str] = None,
) -> None:
    fields: list[str] = []
    vals: list[Any] = []
    if status is not None:
        fields.append("status=?")
        vals.append(status)
    if customer_name is not None:
        fields.append("customer_name=?")
        vals.append(customer_name)
    if email is not None:
        fields.append("email=?")
        vals.append(email)
    if phone is not None:
        fields.append("phone=?")
        vals.append(phone)
    if party_size is not None:
        fields.append("party_size=?")
        vals.append(party_size)
    if lanes_requested is not None:
        fields.append("lanes_requested=?")
        vals.append(lanes_requested)
    if start_iso is not None:
        fields.append("start_iso=?")
        vals.append(start_iso)
    if end_iso is not None:
        fields.append("end_iso=?")
        vals.append(end_iso)
    if timezone is not None:
        fields.append("timezone=?")
        vals.append(timezone)
    if force_monday_fhe is not None:
        fields.append("force_monday_fhe=?")
        vals.append(int(force_monday_fhe))
    if outside_regular_hours is not None:
        fields.append("outside_regular_hours=?")
        vals.append(int(outside_regular_hours))
    if notes is not None:
        fields.append("notes=?")
        vals.append(notes)
    if raw_email is not None:
        fields.append("raw_email=?")
        vals.append(raw_email)
    if quote_json is not None:
        fields.append("quote_json=?")
        vals.append(json.dumps(quote_json))
    if staff_reply_draft is not None:
        fields.append("staff_reply_draft=?")
        vals.append(staff_reply_draft)
    if not fields:
        return
    now = datetime.utcnow().isoformat() + "Z"
    fields.append("updated_at=?")
    vals.append(now)
    vals.append(rid)
    with get_conn() as c:
        c.execute(
            f"UPDATE reservation_requests SET {', '.join(fields)} WHERE id=?",
            vals,
        )


def list_requests(limit: int = 200) -> list[ReservationRecord]:
    with get_conn() as c:
        rows = c.execute(
            "SELECT * FROM reservation_requests ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [row_to_record(r) for r in rows]


def get_request(rid: int) -> Optional[ReservationRecord]:
    with get_conn() as c:
        row = c.execute(
            "SELECT * FROM reservation_requests WHERE id=?",
            (rid,),
        ).fetchone()
    return row_to_record(row) if row else None


def reservation_local_start_date(rec: ReservationRecord) -> date:
    """Calendar day key for grouping (guest’s timezone)."""
    from zoneinfo import ZoneInfo

    tz_key = (rec.timezone or "America/Denver").strip() or "America/Denver"
    try:
        z = ZoneInfo(tz_key)
    except Exception:
        z = ZoneInfo("America/Denver")
    s = rec.start_iso.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=z)
    else:
        dt = dt.astimezone(z)
    return dt.date()


def reservation_local_start_time_label(rec: ReservationRecord) -> str:
    """12h clock in reservation timezone."""
    from zoneinfo import ZoneInfo

    tz_key = (rec.timezone or "America/Denver").strip() or "America/Denver"
    try:
        z = ZoneInfo(tz_key)
    except Exception:
        z = ZoneInfo("America/Denver")
    s = rec.start_iso.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=z)
    else:
        dt = dt.astimezone(z)
    h12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    return f"{h12}:{dt.minute:02d} {ampm}"


def delete_reservation_request(rid: int) -> bool:
    """Remove a reservation and its lane hold rows."""
    with get_conn() as c:
        c.execute("DELETE FROM lane_bookings WHERE reservation_request_id=?", (rid,))
        cur = c.execute("DELETE FROM reservation_requests WHERE id=?", (rid,))
        return cur.rowcount > 0


def save_sms_message(*, phone: str, direction: str, content: str) -> int:
    now = datetime.utcnow().isoformat() + "Z"
    with get_conn() as c:
        cur = c.execute(
            """
            INSERT INTO sms_messages (phone, direction, content, created_at)
            VALUES (?,?,?,?)
            """,
            (phone, direction, content, now),
        )
        return int(cur.lastrowid)


def get_sms_history(phone: str, limit: int = 12) -> list[dict[str, str]]:
    with get_conn() as c:
        rows = c.execute(
            """
            SELECT direction, content FROM sms_messages
            WHERE phone=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (phone, limit),
        ).fetchall()
    ordered = list(reversed(rows))
    history: list[dict[str, str]] = []
    for r in ordered:
        direction = str(r["direction"]).lower()
        role = "assistant" if direction == "outbound" else "user"
        history.append({"role": role, "content": str(r["content"])})
    return history


def get_sms_session(phone: str) -> Optional[dict[str, Any]]:
    with get_conn() as c:
        row = c.execute(
            "SELECT * FROM sms_sessions WHERE phone=?",
            (phone,),
        ).fetchone()
    if not row:
        return None
    return {k: row[k] for k in row.keys()}


def upsert_sms_session(
    *,
    phone: str,
    timezone: Optional[str] = None,
    customer_name: Optional[str] = None,
    customer_email: Optional[str] = None,
    last_proposal_json: Optional[dict[str, Any]] = None,
) -> None:
    now = datetime.utcnow().isoformat() + "Z"
    existing = get_sms_session(phone)
    tz = timezone or (existing["timezone"] if existing else "America/Denver")
    name = customer_name if customer_name is not None else (
        existing.get("customer_name") if existing else None
    )
    email = customer_email if customer_email is not None else (
        existing.get("customer_email") if existing else None
    )
    proposal_txt = (
        json.dumps(last_proposal_json)
        if last_proposal_json is not None
        else (existing.get("last_proposal_json") if existing else None)
    )
    with get_conn() as c:
        c.execute(
            """
            INSERT INTO sms_sessions (
              phone, timezone, customer_name, customer_email, last_proposal_json,
              created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(phone) DO UPDATE SET
              timezone=excluded.timezone,
              customer_name=excluded.customer_name,
              customer_email=excluded.customer_email,
              last_proposal_json=excluded.last_proposal_json,
              updated_at=excluded.updated_at
            """,
            (phone, tz, name, email, proposal_txt, now, now),
        )
