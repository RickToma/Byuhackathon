"""
Extract structured reservation fields from messy email text.

Uses OpenAI when OPENAI_API_KEY is set; otherwise returns empty extraction
so staff can paste into the form manually.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx


SYSTEM_PROMPT = """You extract bowling reservation details from customer email text for BYU Bowling staff.
Return ONLY valid JSON with keys:
  customer_name (string or null)
  email (string or null)
  phone (string or null)
  party_size (integer or null)
  lanes_requested (integer or null)
  start_iso (RFC3339 datetime with timezone offset or Z, or null) — best guess from phrases like "March 15 6pm"
  end_iso (RFC3339 datetime or null)
  notes (string or null) — short summary of special asks
  confidence (number 0-1)

If dates are ambiguous, set them null and describe in notes.
Assume default timezone America/Denver if missing.
Do not invent contact info."""


async def parse_email_body(body: str) -> dict[str, Any]:
    key = os.getenv("OPENAI_API_KEY")
    if not key or not body.strip():
        return {}

    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": body[:12000]},
        ],
    }
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        r.raise_for_status()
        data = r.json()
    content = data["choices"][0]["message"]["content"]
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return {}


def parse_email_body_sync(body: str) -> dict[str, Any]:
    import asyncio

    return asyncio.get_event_loop().run_until_complete(parse_email_body(body))
