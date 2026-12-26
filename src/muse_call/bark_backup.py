"""Bark iOS Critical Alert backup layer and ephemeral /talk token manager."""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from muse_call.config import Settings


@dataclass
class _TokenEntry:
    call_id: str
    token: str
    expires_at: float


class EphemeralTokenStore:
    """In-memory single-use/short-lived token store for Tailscale /talk backup page."""

    def __init__(self, ttl_sec: int = 300) -> None:
        self.ttl_sec = max(30, ttl_sec)
        self._entries: dict[str, _TokenEntry] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [cid for cid, entry in self._entries.items() if entry.expires_at <= now]
        for cid in expired:
            self._entries.pop(cid, None)

    def issue(self, call_id: str) -> str:
        self._prune()
        token = secrets.token_urlsafe(32)
        self._entries[call_id] = _TokenEntry(
            call_id=call_id,
            token=token,
            expires_at=time.monotonic() + self.ttl_sec,
        )
        return token

    def verify(self, call_id: str, token: str | None) -> bool:
        self._prune()
        if not token:
            return False
        entry = self._entries.get(call_id)
        if entry is None:
            return False
        return hmac.compare_digest(entry.token.encode("utf-8"), token.strip().encode("utf-8"))


async def send_bark_critical_alert(
    settings: Settings,
    *,
    call_id: str,
    message: str,
    talk_token: str,
    title: str = "Muse Urgent Call",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send a Bark critical repeating ringtone alert linking to Tailscale HTTPS /talk.

    Never logs or returns BARK_KEY.
    """
    if not settings.bark_configured():
        return {"ok": False, "error": "bark_not_configured"}

    payload: dict[str, Any] = {
        "title": title,
        "body": message[:240],
        "level": "critical",
        "call": "1",
        "volume": 10,
        "sound": "alarm",
        "group": "muse-call",
    }
    if settings.tailscale_host and not settings._is_placeholder(settings.tailscale_host):
        safe_host = settings.tailscale_host.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
        payload["url"] = (
            f"https://{safe_host}/talk?call_id={quote(call_id, safe='')}&token={quote(talk_token, safe='')}"
        )

    endpoint = f"{settings.bark_server_url}/{quote(settings.bark_key, safe='')}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(endpoint, json=payload)
            if 200 <= resp.status_code < 300:
                return {"ok": True, "status_code": resp.status_code}
            return {"ok": False, "status_code": resp.status_code, "error": "bark_http_error"}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"bark_request_failed:{type(exc).__name__}"}
