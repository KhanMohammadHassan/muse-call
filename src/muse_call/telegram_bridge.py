"""Telegram-to-Call long-polling bridge for muse-call.

Security & loop-safety guarantees:
- Strictly accepts messages ONLY from settings.telegram_chat_id (Khan's chat).
- Ignores bot messages (from.is_bot=True) and any echo starting with '[muse-call'.
- On startup, advances past any existing queued updates so restarts never replay old texts.
- Dispatches calls through the local /call HTTP API so allow-list, auth, kill switch,
  and JSON/JSONL logging behave identically.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from muse_call.config import Settings

logger = logging.getLogger(__name__)


def parse_bridge_command(
    update: dict[str, Any],
    *,
    allowed_chat_id: str,
) -> tuple[str, str] | None:
    """Validate a Telegram update and return (action, payload) or None to ignore.

    Actions: 'call', 'status', 'stop', 'resume'.
    """
    msg = update.get("message") or {}
    if not msg:
        return None
    sender = msg.get("from") or {}
    if sender.get("is_bot"):
        return None
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    if not allowed_chat_id or chat_id != str(allowed_chat_id).strip():
        return None

    text = (msg.get("text") or "").strip()
    if not text or text.startswith("[muse-call"):
        return None

    low = text.lower()
    if low in {"/start", "/help"}:
        return ("status", "")
    if low == "/status":
        return ("status", "")
    if low == "/stop":
        return ("stop", "")
    if low in {"/resume", "/enable"}:
        return ("resume", "")
    if low.startswith("/call "):
        body = text[6:].strip()
        return ("call", body) if body else None
    if low == "/call":
        return None
    if low in {"hi", "hello", "hey"}:
        return ("status", "")
    return ("call", text)


class TelegramCallBridge:
    """Background asyncio task polling Telegram getUpdates and triggering local /call."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._offset: int | None = None
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def _tg_base(self) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}"

    @property
    def _local_api_base(self) -> str:
        return f"http://{self.settings.api_host}:{self.settings.api_port}"

    async def _send_reply(self, client: httpx.AsyncClient, text: str) -> None:
        try:
            await client.post(
                f"{self._tg_base}/sendMessage",
                json={"chat_id": self.settings.telegram_chat_id, "text": text},
                timeout=10.0,
            )
        except httpx.HTTPError:
            pass

    async def _prime_offset(self, client: httpx.AsyncClient) -> None:
        """Skip pre-existing queued updates on startup so restarts never replay old texts."""
        try:
            resp = await client.get(f"{self._tg_base}/getUpdates", params={"offset": -1, "timeout": 0}, timeout=10.0)
            if resp.status_code == 200:
                results = resp.json().get("result") or []
                if results:
                    self._offset = int(results[-1]["update_id"]) + 1
        except (httpx.HTTPError, ValueError, KeyError):
            pass

    async def _handle_action(self, client: httpx.AsyncClient, action: str, payload: str) -> None:
        ks_file = self.settings.kill_switch_file
        if action == "stop":
            ks_file.parent.mkdir(parents=True, exist_ok=True)
            ks_file.write_text("paused via telegram\n", encoding="utf-8")
            await self._send_reply(client, "Calling paused (/resume to turn back on).")
            return
        if action == "resume":
            ks_file.unlink(missing_ok=True)
            await self._send_reply(client, "Calling resumed. Send any message to ring your iPhone.")
            return
        if action == "status":
            paused = ks_file.exists() or not self.settings.enabled
            state = "PAUSED" if paused else "READY"
            await self._send_reply(
                client,
                f"muse-call bridge is {state}. Send any message (or /call <text>) to ring your iPhone. "
                "Commands: /status, /stop, /resume.",
            )
            return
        if action == "call":
            await self._send_reply(client, f"Calling your iPhone now: {payload[:120]}")
            try:
                resp = await client.post(
                    f"{self._local_api_base}/call",
                    headers={"Authorization": f"Bearer {self.settings.api_bearer_token}"},
                    json={"message": payload, "urgency": "normal", "conversation_id": "telegram-bridge"},
                    timeout=90.0,
                )
                data = resp.json()
                status = data.get("status", f"http_{resp.status_code}")
                transcript = (data.get("transcript") or "").strip()
                if status == "answered":
                    reply = f"Call answered ({data.get('duration_sec', 0)}s)."
                    if transcript:
                        reply += f"\nReply: {transcript}"
                    await self._send_reply(client, reply)
                else:
                    await self._send_reply(client, f"Call outcome: {status} ({data.get('reason', '')})")
            except httpx.HTTPError as exc:
                await self._send_reply(client, f"Call request failed: {type(exc).__name__}")

    async def _run_loop(self) -> None:
        async with httpx.AsyncClient() as client:
            await self._prime_offset(client)
            while not self._stop_event.is_set():
                params: dict[str, Any] = {"timeout": 25}
                if self._offset is not None:
                    params["offset"] = self._offset
                try:
                    resp = await client.get(f"{self._tg_base}/getUpdates", params=params, timeout=35.0)
                    if resp.status_code != 200:
                        await asyncio.sleep(5.0)
                        continue
                    updates = resp.json().get("result") or []
                    for upd in updates:
                        self._offset = int(upd["update_id"]) + 1
                        parsed = parse_bridge_command(upd, allowed_chat_id=self.settings.telegram_chat_id)
                        if parsed is not None:
                            action, payload = parsed
                            asyncio.create_task(self._handle_action(client, action, payload))
                except asyncio.CancelledError:
                    break
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    logger.warning("telegram bridge poll error: %s", type(exc).__name__)
                    await asyncio.sleep(3.0)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
