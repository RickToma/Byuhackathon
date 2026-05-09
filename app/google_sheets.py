from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from app import db

BASE_DIR = Path(__file__).resolve().parent.parent
SHEET_ID_PATH = BASE_DIR / "data" / "google_sheet_id.txt"
SHEET_TAB_NAME = "Lane Availability"


@dataclass
class SheetCreateResult:
    spreadsheet_id: str
    spreadsheet_url: str


def _read_saved_sheet_id() -> Optional[str]:
    if not SHEET_ID_PATH.exists():
        return None
    val = SHEET_ID_PATH.read_text(encoding="utf-8").strip()
    return val or None


def get_spreadsheet_id() -> Optional[str]:
    return (os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID") or "").strip() or _read_saved_sheet_id()


def save_spreadsheet_id(sheet_id: str) -> None:
    SHEET_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
    SHEET_ID_PATH.write_text(sheet_id.strip(), encoding="utf-8")


def spreadsheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


def _load_service_account_info() -> dict[str, Any]:
    raw_json = (os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if raw_json:
        return json.loads(raw_json)
    key_path = (os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE") or "").strip()
    if key_path:
        return json.loads(Path(key_path).read_text(encoding="utf-8"))
    raise RuntimeError(
        "Google credentials missing. Set GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SERVICE_ACCOUNT_FILE."
    )


def _google_clients() -> tuple[Any, Any]:
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(_load_service_account_info(), scopes=scopes)
    sheets = build("sheets", "v4", credentials=creds)
    drive = build("drive", "v3", credentials=creds)
    return sheets, drive


def _rows_for_sheet() -> list[list[str]]:
    rows = db.list_lane_sheet_rows(2000)
    out: list[list[str]] = []
    for r in rows:
        start = datetime.fromisoformat(str(r["start_iso"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(r["end_iso"]).replace("Z", "+00:00"))
        label = str(r.get("label") or "Reservation")
        party_size = "" if r.get("party_size") is None else str(r.get("party_size"))
        for lane in range(1, int(r["lanes"]) + 1):
            out.append(
                [
                    start.date().isoformat(),
                    f"{start.strftime('%H:%M')} - {end.strftime('%H:%M')}",
                    str(lane),
                    "Booked",
                    label,
                    party_size,
                ]
            )
    return out


def create_new_sheet(title: Optional[str] = None) -> SheetCreateResult:
    sheets, _drive = _google_clients()
    stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    sheet_title = title or f"BYU Bowling Reservations ({stamp})"
    req = {
        "properties": {"title": sheet_title},
        "sheets": [{"properties": {"title": SHEET_TAB_NAME}}],
    }
    created = sheets.spreadsheets().create(body=req).execute()
    sid = str(created["spreadsheetId"])
    save_spreadsheet_id(sid)
    _initialize_headers(sid)
    return SheetCreateResult(spreadsheet_id=sid, spreadsheet_url=spreadsheet_url(sid))


def _initialize_headers(spreadsheet_id: str) -> None:
    sheets, _drive = _google_clients()
    headers = [["Date", "Time", "Lane", "Status", "Name", "Party Size"]]
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"{SHEET_TAB_NAME}!A1:F1",
        valueInputOption="RAW",
        body={"values": headers},
    ).execute()
    sheets.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            "requests": [
                {
                    "repeatCell": {
                        "range": {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat.textFormat.bold",
                    }
                },
                {
                    "updateSheetProperties": {
                        "properties": {"sheetId": 0, "gridProperties": {"frozenRowCount": 1}},
                        "fields": "gridProperties.frozenRowCount",
                    }
                },
            ]
        },
    ).execute()


def sync_to_google_sheet(spreadsheet_id: Optional[str] = None) -> dict[str, Any]:
    sid = spreadsheet_id or get_spreadsheet_id()
    if not sid:
        raise RuntimeError("No spreadsheet configured yet.")
    sheets, _drive = _google_clients()
    values = [["Date", "Time", "Lane", "Status", "Name", "Party Size"]]
    values.extend(_rows_for_sheet())
    sheets.spreadsheets().values().clear(
        spreadsheetId=sid,
        range=f"{SHEET_TAB_NAME}!A:F",
        body={},
    ).execute()
    sheets.spreadsheets().values().update(
        spreadsheetId=sid,
        range=f"{SHEET_TAB_NAME}!A1:F{len(values)}",
        valueInputOption="RAW",
        body={"values": values},
    ).execute()
    return {
        "spreadsheet_id": sid,
        "spreadsheet_url": spreadsheet_url(sid),
        "rows_written": max(0, len(values) - 1),
    }

