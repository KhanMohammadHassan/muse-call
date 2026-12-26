"""Free Telegram Bot async fallback (text + Opus .ogg voice note via Piper & ffmpeg)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from muse_call.config import Settings
from muse_call.voice_pipeline import VoicePipeline


async def send_telegram_fallback(
    settings: Settings,
    *,
    message: str,
    reason: str = "",
    voice_pipeline: VoicePipeline | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send sanitized text and (when TTS + ffmpeg are ready) an Opus voice note.

    Never logs or returns TELEGRAM_BOT_TOKEN.
    """
    if not settings.telegram_configured():
        return {"ok": False, "text_sent": False, "voice_sent": False, "error": "telegram_not_configured"}

    base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
    prefix = f"[muse-call · {reason}] " if reason else "[muse-call] "
    text_body = f"{prefix}{message}"

    text_sent = False
    voice_sent = False
    errors: list[str] = []

    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.post(
                f"{base_url}/sendMessage",
                json={"chat_id": settings.telegram_chat_id, "text": text_body},
            )
            if 200 <= resp.status_code < 300:
                text_sent = True
            else:
                errors.append(f"sendMessage_http_{resp.status_code}")
        except httpx.HTTPError as exc:
            errors.append(f"sendMessage_{type(exc).__name__}")

        if voice_pipeline is not None and voice_pipeline.is_tts_ready():
            ogg_path: Path | None = None
            try:
                ogg_path = await asyncio.to_thread(voice_pipeline.synthesize_to_ogg, message)
                with ogg_path.open("rb") as audio_file:
                    resp = await client.post(
                        f"{base_url}/sendVoice",
                        data={"chat_id": settings.telegram_chat_id},
                        files={"voice": (ogg_path.name, audio_file, "audio/ogg")},
                    )
                if 200 <= resp.status_code < 300:
                    voice_sent = True
                else:
                    errors.append(f"sendVoice_http_{resp.status_code}")
            except Exception as exc:  # noqa: BLE001 - graceful text-only degradation
                errors.append(f"voice_failed_{type(exc).__name__}")
            finally:
                if ogg_path is not None:
                    ogg_path.unlink(missing_ok=True)

    return {
        "ok": text_sent or voice_sent,
        "text_sent": text_sent,
        "voice_sent": voice_sent,
        "error": "; ".join(errors),
    }
