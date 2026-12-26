#!/usr/bin/env python3
"""Interactive, secret-safe live readiness checker for muse-call.

Never prints API tokens, SIP passwords, Bark keys, or Telegram bot tokens.
Run: .venv/bin/python3 scripts/check_live.py [--test-telegram] [--test-bark] [--ring]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from muse_call.bark_backup import EphemeralTokenStore, send_bark_critical_alert
from muse_call.config import load_settings
from muse_call.sip_client import audit_baresip_modules, detect_baresip_binary, render_baresip_config
from muse_call.telegram_fallback import send_telegram_fallback
from muse_call.voice_pipeline import VoicePipeline


async def _fetch_telegram_chat_id(bot_token: str) -> str | None:
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            print(f"Telegram getUpdates HTTP {resp.status_code}")
            return None
        data = resp.json()
    for upd in reversed(data.get("result") or []):
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            return str(chat["id"])
    return None


async def _check_sip_registration(timeout_sec: float = 5.0) -> bool:
    settings = load_settings()
    if not settings.sip_configured():
        print("SIP: NOT CONFIGURED (set AGENT_SIP_USER, AGENT_SIP_PASSWORD, KHAN_SIP_USER in .env)")
        return False
    baresip_bin = detect_baresip_binary()
    render_baresip_config(settings)
    proc = await asyncio.create_subprocess_exec(
        baresip_bin,
        "-f",
        str(settings.baresip_config_dir),
        "-c",
        "-t",
        str(int(timeout_sec)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out_bytes, _ = await proc.communicate()
    out = out_bytes.decode("utf-8", errors="replace")
    ok = (
        "200 Registration successful" in out
        or "200 OK" in out
        or "established" in out.lower()
    )
    if ok:
        print("SIP: REGISTERED OK (200 OK on sip.linphone.org:5061 TLS)")
    else:
        safe_lines = [ln for ln in out.splitlines() if any(k in ln.lower() for k in ("reg:", "error", "403", "401", "488"))]
        print("SIP: REGISTRATION FAILED")
        for ln in safe_lines[-6:]:
            # Never print password if echoed anywhere
            if settings.agent_sip_password and settings.agent_sip_password in ln:
                continue
            print("  ", ln)
    return ok


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--find-chat-id", action="store_true", help="Look up TELEGRAM_CHAT_ID via getUpdates")
    parser.add_argument("--check-sip", action="store_true", help="Verify SIP TLS registration on sip.linphone.org")
    parser.add_argument("--test-telegram", action="store_true", help="Send a test Telegram message + voice note")
    parser.add_argument("--test-bark", action="store_true", help="Send a test Bark critical alert")
    args = parser.parse_args()

    settings = load_settings()
    audit = audit_baresip_modules()
    print("=== muse-call local status ===")
    print(f"baresip binary : {detect_baresip_binary()}")
    print(f"core modules   : {audit.get('core_ok')} (opus={'opus.so' in audit.get('optional_present', [])}, sndfile={'sndfile.so' in audit.get('optional_present', [])})")
    print(f"SIP configured : {settings.sip_configured()} (mediaenc={settings.sip_mediaenc})")
    print(f"Bark configured: {settings.bark_configured()}")
    print(f"TG configured  : {settings.telegram_configured()}")
    vp = VoicePipeline(settings)
    print(f"Piper TTS ready: {vp.is_tts_ready()} ({settings.piper_voice_model})")

    if args.find_chat_id:
        if not settings.telegram_bot_token or settings._is_placeholder(settings.telegram_bot_token):
            print("ERROR: Set TELEGRAM_BOT_TOKEN in .env first.")
            return 1
        chat_id = await _fetch_telegram_chat_id(settings.telegram_bot_token)
        if chat_id:
            print(f"Found TELEGRAM_CHAT_ID: {chat_id}  (paste into .env)")
        else:
            print("No updates found yet. Send 'hi' to your new Telegram bot and re-run --find-chat-id.")

    if args.check_sip:
        await _check_sip_registration()

    if args.test_telegram:
        res = await send_telegram_fallback(
            settings,
            message="Test voice note from muse-call on your MacBook Air M4.",
            reason="live_test",
            voice_pipeline=vp,
        )
        print("Telegram test:", res)

    if args.test_bark:
        tok = EphemeralTokenStore().issue("bark-test")
        res = await send_bark_critical_alert(
            settings,
            call_id="bark-test",
            message="Test Bark critical alert from muse-call.",
            talk_token=tok,
            title="muse-call Test",
        )
        print("Bark test:", res)

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
