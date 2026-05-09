from __future__ import annotations

import os
from typing import Optional

import httpx


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def resend_config() -> dict[str, str | bool]:
    """
    Centralized email config. Defaults are safe for Resend onboarding sandbox.
    """
    sandbox_mode = _env_bool("RESEND_SANDBOX_MODE", True)
    return {
        "api_key": (os.getenv("RESEND_API_KEY") or "").strip(),
        "sandbox_mode": sandbox_mode,
        "from_email": (os.getenv("RESEND_FROM_EMAIL") or "onboarding@resend.dev").strip(),
        "sandbox_to_email": (
            os.getenv("RESEND_SANDBOX_TO_EMAIL") or "rickdoescollege@gmail.com"
        ).strip(),
        "reply_to": (os.getenv("RESEND_REPLY_TO") or "byubowling@byu.edu").strip(),
    }


async def send_resend_email(
    *,
    subject: str,
    text: str,
    to_email: str,
    from_email: Optional[str] = None,
    reply_to: Optional[str] = None,
) -> tuple[bool, str]:
    """
    Sends an email through Resend with sandbox-aware routing.
    Returns (ok, detail).
    """
    cfg = resend_config()
    api_key = str(cfg["api_key"])
    if not api_key:
        return (False, "RESEND_API_KEY is not configured")

    final_from = (from_email or str(cfg["from_email"])).strip()
    final_reply_to = (reply_to or str(cfg["reply_to"])).strip()
    requested_to = (to_email or "").strip()
    if not requested_to:
        return (False, "to_email is required")

    # In onboarding sandbox, send only to verified Resend account email.
    final_to = str(cfg["sandbox_to_email"]) if bool(cfg["sandbox_mode"]) else requested_to
    final_text = text
    if bool(cfg["sandbox_mode"]) and requested_to.lower() != final_to.lower():
        final_text = (
            f"{text}\n\n[Sandbox note] Intended recipient: {requested_to}\n"
            f"Actual recipient (sandbox): {final_to}\n"
        )

    payload = {
        "from": final_from,
        "to": [final_to],
        "reply_to": [final_reply_to],
        "subject": subject,
        "text": final_text,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post("https://api.resend.com/emails", headers=headers, json=payload)
        if 200 <= resp.status_code < 300:
            return (True, "sent")
        return (False, f"resend error {resp.status_code}: {resp.text[:240]}")
    except httpx.TimeoutException:
        return (False, "resend timeout")
    except httpx.RequestError as e:
        return (False, f"resend request error: {e}")
    except Exception as e:  # pragma: no cover - final safety net
        return (False, f"email send failed: {e}")

