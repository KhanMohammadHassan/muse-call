"""Tailscale-only FastAPI control plane and /talk backup voice reply page."""

from __future__ import annotations

import asyncio
import html
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from muse_call.bark_backup import EphemeralTokenStore, send_bark_critical_alert
from muse_call.config import Settings, load_settings, validate_bind_host
from muse_call.dashboard import render_dashboard_html
from muse_call.guardrails import (
    evaluate_call,
    is_kill_switch_active,
    load_guardrail_config,
    validate_sip_target,
    verify_bearer_token,
)
from muse_call.sip_client import BaresipController, audit_baresip_modules, detect_baresip_binary, ensure_silence_wav
from muse_call.storage import (
    AgentContextStore,
    CallRecord,
    CallStorage,
    new_call_id,
    now_ist_iso,
    post_reply_webhook,
    validate_call_id,
)
from muse_call.telegram_bridge import TelegramCallBridge
from muse_call.telegram_fallback import send_telegram_fallback
from muse_call.voice_loop import EdgeVoiceBrain, brief_text_from_context
from muse_call.voice_pipeline import (
    VoicePipeline,
    build_call_tx_wav,
    concat_pcm_wavs,
    contains_brief_request,
    detect_trailing_silence_after_speech,
    ensure_earcons,
    get_wav_duration_seconds,
    measure_voiced_duration_sec,
)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB safety cap for /talk/reply audio


def check_patch_integrity() -> dict[str, Any]:
    """Verify PATCHES.json SHA256 stamp for patched libre.so and srtp.so when present."""
    import hashlib
    import json as _json

    try:
        prefix = Path(detect_baresip_binary()).resolve().parents[1]
    except Exception:  # noqa: BLE001
        return {"ok": False, "checked": 0, "detail": "baresip binary not found"}
    stamp_path = prefix / "PATCHES.json"
    if not stamp_path.exists():
        return {"ok": False, "checked": 0, "detail": "PATCHES.json missing"}
    try:
        stamp = _json.loads(stamp_path.read_text(encoding="utf-8"))
        files = stamp.get("files") or {}
        mismatches: list[str] = []
        for rel, expected_sha in files.items():
            target = prefix / rel
            if not target.exists():
                mismatches.append(f"missing:{rel}")
                continue
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual != expected_sha:
                mismatches.append(f"sha_mismatch:{rel}")
        if mismatches:
            return {"ok": False, "checked": len(files), "detail": ", ".join(mismatches)}
        return {"ok": True, "checked": len(files), "patches": stamp.get("patches", [])}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "checked": 0, "detail": str(exc)[:100]}


class CallRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    urgency: str = Field(default="normal")
    conversation_id: str = Field(default="")
    reply_webhook: str = Field(default="")
    override_quiet_hours: bool = Field(default=False)
    listen_sec: float = Field(default=10.0, ge=2.0, le=25.0)
    idempotency_key: str = Field(default="", max_length=120)


class ContextUpdateRequest(BaseModel):
    summary: str = Field(..., min_length=1, max_length=3000)
    tasks: list[str] = Field(default_factory=list)
    persona: str = Field(default="", max_length=1500)
    ttl_sec: int | None = Field(default=None, ge=60, le=604800)


class KillSwitchRequest(BaseModel):
    enabled: bool


def _render_talk_html(call_id: str, token: str, message_preview: str) -> str:
    safe_call_id = html.escape(call_id, quote=True)
    safe_token = html.escape(token, quote=True)
    safe_preview = html.escape(message_preview)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Muse Call Reply</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background:#0f172a; color:#f8fafc; margin:0; padding:24px; }}
    .card {{ max-width:420px; margin:24px auto; background:#1e293b; border-radius:16px; padding:24px; box-shadow:0 10px 30px rgba(0,0,0,.35); }}
    h1 {{ font-size:20px; margin:0 0 12px; }}
    p {{ color:#cbd5e1; line-height:1.5; }}
    button {{ width:100%; padding:16px; border:0; border-radius:12px; font-size:17px; font-weight:600; background:#22c55e; color:#052e16; cursor:pointer; }}
    button.recording {{ background:#ef4444; color:#fff; }}
    #status {{ margin-top:14px; font-size:14px; color:#94a3b8; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Muse Update</h1>
    <p>{safe_preview or "Tap below to record a voice reply for kaimuse."}</p>
    <button id="btn" type="button">Tap to Record Reply</button>
    <div id="status">Ready.</div>
  </div>
  <script>
    const btn = document.getElementById('btn');
    const statusEl = document.getElementById('status');
    let recorder = null;
    let chunks = [];
    btn.addEventListener('click', async () => {{
      if (recorder && recorder.state === 'recording') {{
        recorder.stop();
        btn.classList.remove('recording');
        btn.textContent = 'Uploading...';
        btn.disabled = true;
        return;
      }}
      try {{
        const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
        chunks = [];
        recorder = new MediaRecorder(stream);
        recorder.ondataavailable = e => {{ if (e.data.size > 0) chunks.push(e.data); }};
        recorder.onstop = async () => {{
          stream.getTracks().forEach(t => t.stop());
          const blob = new Blob(chunks, {{ type: recorder.mimeType || 'audio/mp4' }});
          const url = '/talk/reply?call_id={safe_call_id}&token={safe_token}';
          const resp = await fetch(url, {{ method: 'POST', headers: {{ 'Content-Type': blob.type }}, body: blob }});
          const data = await resp.json();
          if (resp.ok) {{
            statusEl.textContent = 'Relayed to Muse: ' + (data.transcript || '(audio saved)');
            btn.textContent = 'Reply Sent';
          }} else {{
            statusEl.textContent = 'Error: ' + (data.detail || resp.status);
            btn.disabled = false;
            btn.textContent = 'Try Again';
          }}
        }};
        recorder.start();
        btn.classList.add('recording');
        btn.textContent = 'Tap to Stop & Send';
        statusEl.textContent = 'Recording...';
      }} catch (err) {{
        statusEl.textContent = 'Mic error: ' + err.message;
      }}
    }});
  </script>
</body>
</html>"""


def create_app(
    settings: Settings | None = None,
    *,
    sip_controller: BaresipController | None = None,
    voice_pipeline: VoicePipeline | None = None,
) -> FastAPI:
    cfg = settings if settings is not None else load_settings()
    guardrails = load_guardrail_config(cfg.guardrails_file)
    storage = CallStorage(cfg.data_dir)
    context_store = AgentContextStore(cfg.data_dir)
    voice_brain = EdgeVoiceBrain(cfg)
    sip = sip_controller if sip_controller is not None else BaresipController(cfg)
    voice = voice_pipeline if voice_pipeline is not None else VoicePipeline(cfg)
    tokens = EphemeralTokenStore(ttl_sec=cfg.ephemeral_token_ttl_sec)
    bridge: TelegramCallBridge | None = None
    if cfg.telegram_bridge_enabled and cfg.telegram_configured():
        bridge = TelegramCallBridge(cfg)

    try:
        earcons = ensure_earcons(cfg.voice_temp_dir, sample_rate=16000)
    except Exception:  # noqa: BLE001
        earcons = {}

    inbound_greeting_tx = cfg.voice_temp_dir / "inbound-greeting-chime-tx.wav"

    async def _send_telegram_note(text: str) -> None:
        if not cfg.telegram_configured():
            return
        import httpx as _httpx

        try:
            async with _httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage",
                    json={"chat_id": cfg.telegram_chat_id, "text": text},
                )
        except _httpx.HTTPError:
            pass

    async def _prepare_inbound_greeting() -> Path:
        if inbound_greeting_tx.exists() and inbound_greeting_tx.stat().st_size > 1000:
            return inbound_greeting_tx
        legacy_tx = cfg.voice_temp_dir / "inbound-greeting-tx.wav"
        if voice.is_tts_ready():
            tmp_wav: Path | None = None
            lead_wav: Path | None = None
            speech_plus_chime: Path | None = None
            try:
                tmp_wav = await asyncio.to_thread(
                    voice.synthesize_to_wav, cfg.inbound_greeting, sample_rate=16000
                )
                listen_chime = earcons.get("listen")
                if listen_chime and listen_chime.exists():
                    speech_plus_chime = cfg.voice_temp_dir / f".greet-chime-{uuid.uuid4().hex[:8]}.wav"
                    await asyncio.to_thread(
                        concat_pcm_wavs, [tmp_wav, listen_chime], speech_plus_chime, sample_rate=16000
                    )
                    src_for_tx = speech_plus_chime
                else:
                    src_for_tx = tmp_wav
                await asyncio.to_thread(
                    build_call_tx_wav,
                    src_for_tx,
                    inbound_greeting_tx,
                    lead_silence_sec=0.5,
                    tail_silence_sec=max(45.0, float(cfg.inbound_max_duration_sec) + 15.0),
                    sample_rate=16000,
                )
                return inbound_greeting_tx
            except Exception:  # noqa: BLE001 - fall back to cached legacy greeting or silence
                if legacy_tx.exists() and legacy_tx.stat().st_size > 1000:
                    return legacy_tx
            finally:
                if tmp_wav is not None:
                    tmp_wav.unlink(missing_ok=True)
                if lead_wav is not None:
                    lead_wav.unlink(missing_ok=True)
                if speech_plus_chime is not None:
                    speech_plus_chime.unlink(missing_ok=True)
        if legacy_tx.exists() and legacy_tx.stat().st_size > 1000:
            return legacy_tx
        return ensure_silence_wav(
            cfg.voice_temp_dir / "silence-16k.wav", duration_sec=60.0, sample_rate=16000
        )

    async def _handle_inbound_call(result) -> None:
        call_id = new_call_id()
        transcript = ""
        final_status = result.status
        diag = dict(result.diagnostics or {})
        meta: dict[str, Any] = {
            "direction": "inbound",
            "sip_events": result.events,
            "diagnostics": diag,
        }
        brief_reply = ""
        if result.status == "answered" and result.rx_audio_path is not None:
            rx_path = result.rx_audio_path
            try:
                voiced_sec = await asyncio.to_thread(measure_voiced_duration_sec, rx_path)
                diag["voiced_sec"] = voiced_sec
                if cfg.inbound_min_voiced_sec > 0 and voiced_sec < cfg.inbound_min_voiced_sec:
                    final_status = "empty_audio"
                else:
                    voice.last_stt_info = {}
                    transcript = await asyncio.to_thread(voice.transcribe_file, rx_path)
                    if isinstance(voice.last_stt_info, dict) and voice.last_stt_info:
                        meta["stt"] = voice.last_stt_info
                    if len(transcript.strip()) < 2:
                        final_status = "empty_audio"
                    elif contains_brief_request(transcript):
                        meta["brief_shortcut"] = True
                        brief_reply = brief_text_from_context(context_store.load())
                        meta["brief_reply"] = brief_reply
                    elif cfg.voice_loop_enabled and voice_brain.is_configured:
                        turn = await asyncio.to_thread(
                            voice_brain.run_turn,
                            wav_path=rx_path,
                            transcript=transcript,
                            history=[],
                            context=context_store.load(),
                        )
                        meta["voice_loop"] = {
                            "engine": turn.engine,
                            "degraded": turn.degraded,
                            "action_items": turn.action_items,
                        }
                        if turn.roman_transcript:
                            transcript = turn.roman_transcript
                        if turn.spoken_reply:
                            brief_reply = turn.spoken_reply
            except Exception as exc:  # noqa: BLE001
                meta["stt_error"] = str(exc)
            finally:
                rx_path.unlink(missing_ok=True)

        record = CallRecord(
            call_id=call_id,
            conversation_id="inbound",
            timestamp_ist=now_ist_iso(),
            urgency="urgent",
            route_used="sip_inbound",
            status=final_status,
            transcript=transcript,
            duration_sec=result.duration_sec,
            reason=(
                "owner_inbound"
                if final_status == "answered"
                else ("empty_audio" if final_status == "empty_audio" else "unauthorized_caller")
            ),
            error=result.error,
            message_preview=cfg.inbound_greeting[:200],
            metadata=meta,
        )
        storage.save(record)

        webhook = cfg.inbound_webhook_url or cfg.default_reply_webhook
        if webhook and final_status == "answered":
            await post_reply_webhook(webhook, record)

        if cfg.inbound_notify_telegram and cfg.telegram_configured() and final_status == "answered":
            if brief_reply:
                await send_telegram_fallback(
                    cfg,
                    message=brief_reply,
                    reason="inbound_brief" if meta.get("brief_shortcut") else "inbound_reply",
                    voice_pipeline=voice,
                )
            note = (
                f"[muse-call · inbound ({record.duration_sec}s)] "
                f"{transcript or '(no speech detected)'}"
            )
            await _send_telegram_note(note)

    async def _unacked_sweeper_loop(stop_ev: asyncio.Event) -> None:
        while not stop_ev.is_set():
            try:
                if cfg.unacked_alert_minutes > 0 and cfg.telegram_configured():
                    due = storage.list_unacked_for_alert(older_than_minutes=cfg.unacked_alert_minutes)
                    for item in due:
                        text = (
                            f"[muse-call · reminder] Unacked inbound instruction ({item['call_id']}): "
                            f"{item['instruction'] or item['transcript']}"
                        )
                        await _send_telegram_note(text)
                        storage.mark_unacked_alerted(item["call_id"])
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(stop_ev.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                pass

    def _silence_eot_checker(rx_wav: Path) -> bool:
        return detect_trailing_silence_after_speech(
            rx_wav,
            speech_min_ms=350,
            silence_sec=cfg.inbound_silence_eot_sec,
            min_rms=250.0,
        )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        sweeper_stop = asyncio.Event()
        sweeper_task: asyncio.Task[None] | None = None
        if cfg.unacked_alert_minutes > 0:
            sweeper_task = asyncio.create_task(_unacked_sweeper_loop(sweeper_stop))
        if bridge is not None:
            bridge.start()
        if cfg.inbound_enabled and cfg.sip_configured() and hasattr(sip, "start_inbound_listener"):
            greeting_path = await _prepare_inbound_greeting()
            extra_kwargs: dict[str, Any] = {}
            if cfg.inbound_silence_eot_sec > 0:
                extra_kwargs["silence_eot_checker"] = _silence_eot_checker
            if cfg.telegram_configured():
                extra_kwargs["on_watchdog_alert"] = _send_telegram_note
            sip.start_inbound_listener(
                greeting_tx_wav=greeting_path,
                max_duration_sec=cfg.inbound_max_duration_sec,
                on_inbound_call=_handle_inbound_call,
                hangup_checker=voice.detect_hangup_in_wav,
                **extra_kwargs,
            )
        try:
            yield
        finally:
            sweeper_stop.set()
            if sweeper_task is not None:
                sweeper_task.cancel()
                try:
                    await sweeper_task
                except asyncio.CancelledError:
                    pass
            if cfg.inbound_enabled and hasattr(sip, "stop_inbound_listener"):
                await sip.stop_inbound_listener()
            if bridge is not None:
                await bridge.stop()

    app = FastAPI(title="muse-call", version="1.3.0", docs_url=None, redoc_url=None, lifespan=_lifespan)
    app.state.settings = cfg
    app.state.storage = storage
    app.state.context_store = context_store
    app.state.tokens = tokens

    def _require_auth(authorization: str | None) -> None:
        if not verify_bearer_token(authorization, cfg.api_bearer_token):
            raise HTTPException(status_code=401, detail="Invalid or missing bearer token.")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        reg = await sip.get_registration_status()
        ks_active = is_kill_switch_active(cfg.enabled, cfg.kill_switch_file)
        return {
            "ok": True,
            "kill_switch_active": ks_active,
            "config": cfg.redacted_summary(),
            "guardrails": {
                "timezone": guardrails.timezone,
                "quiet_hours_enabled": guardrails.quiet_hours_enabled,
                "quiet_start": guardrails.quiet_start,
                "quiet_end": guardrails.quiet_end,
                "max_calls_per_hour": guardrails.max_calls_per_hour,
                "max_calls_per_day": guardrails.max_calls_per_day,
                "min_cooldown_minutes": guardrails.min_cooldown_minutes,
            },
            "sip": reg,
            "stats_24h": storage.stats_24h(),
            "patches": check_patch_integrity(),
            "baresip_modules": {
                k: v for k, v in audit_baresip_modules().items() if k != "modules"
            },
        }

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard_page() -> HTMLResponse:
        """Self-contained dark-mode operator console (Bearer token stored in sessionStorage)."""
        return HTMLResponse(render_dashboard_html())

    @app.post("/kill-switch")
    async def set_kill_switch(
        req: KillSwitchRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        if req.enabled:
            cfg.kill_switch_file.parent.mkdir(parents=True, exist_ok=True)
            cfg.kill_switch_file.touch()
        else:
            cfg.kill_switch_file.unlink(missing_ok=True)
        return {
            "ok": True,
            "kill_switch_active": is_kill_switch_active(cfg.enabled, cfg.kill_switch_file),
        }

    @app.post("/context")
    async def update_context(
        req: ContextUpdateRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        saved = context_store.save(
            summary=req.summary,
            tasks=req.tasks,
            persona=req.persona,
            ttl_sec=req.ttl_sec or cfg.context_ttl_sec,
        )
        return {"ok": True, "context": saved}

    @app.get("/context")
    async def get_context(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        return {"ok": True, "context": context_store.load()}

    @app.get("/calls")
    async def list_calls(
        limit: int = Query(default=10, ge=1, le=100),
        direction: str = Query(default=""),
        with_transcript: bool = Query(default=False),
        pending: bool = Query(default=False),
        since: str = Query(default=""),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """List newest-first call records/transcripts for agent polling (no Telegram conflict)."""
        _require_auth(authorization)
        dir_clean = direction.strip().lower()
        if dir_clean and dir_clean not in {"inbound", "outbound"}:
            raise HTTPException(status_code=400, detail="direction must be 'inbound' or 'outbound'.")
        since_clean = ""
        if since.strip():
            try:
                since_clean = validate_call_id(since.strip())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        items = storage.list_calls(
            limit=limit,
            direction=dir_clean,
            with_transcript=with_transcript,
            since_call_id=since_clean,
            pending_only=pending,
        )
        return {"count": len(items), "calls": items}

    @app.post("/calls/{call_id}/ack")
    async def ack_call(
        call_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Mark a call instruction as executed so polling agents never double-run it."""
        _require_auth(authorization)
        try:
            safe_id = validate_call_id(call_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        acked_by = "agent"
        try:
            body = await request.json()
            if isinstance(body, dict) and body.get("acked_by"):
                acked_by = str(body["acked_by"]).strip()[:64]
        except Exception:  # noqa: BLE001 - empty body allowed
            pass
        record = storage.ack(safe_id, acked_by=acked_by)
        if record is None:
            raise HTTPException(status_code=404, detail="Call not found.")
        return {
            "ok": True,
            "call_id": record.call_id,
            "acked": True,
            "acked_at": str((record.metadata or {}).get("acked_at", "")),
            "acked_by": str((record.metadata or {}).get("acked_by", "")),
        }

    @app.get("/calls/{call_id}")
    async def get_call(
        call_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)
        try:
            safe_id = validate_call_id(call_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        record = storage.load(safe_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Call not found.")
        return record.to_dict()

    @app.post("/speak")
    async def speak_alias(
        req: CallRequest,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        """Alias for /call so notification webhooks can simply speak text aloud."""
        return await trigger_call(req, authorization=authorization)

    @app.post("/call")
    async def trigger_call(
        req: CallRequest,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        import time as _time

        _require_auth(authorization)
        t_total = _time.monotonic()
        idem_key = req.idempotency_key.strip()
        if idem_key:
            existing = storage.find_recent_by_idempotency_key(
                idem_key, window_sec=cfg.idempotency_window_sec
            )
            if existing is not None:
                return JSONResponse(
                    status_code=200,
                    content={**existing.to_dict(), "idempotent_replay": True},
                )
        call_id = new_call_id()
        webhook = req.reply_webhook.strip() or cfg.default_reply_webhook
        recent_rings = storage.list_recent_ring_timestamps()

        decision = evaluate_call(
            message=req.message,
            urgency=req.urgency,
            override_quiet_hours=req.override_quiet_hours,
            config=guardrails,
            enabled=cfg.enabled,
            kill_switch_file=cfg.kill_switch_file,
            recent_ring_timestamps=recent_rings,
        )

        if decision.action == "reject":
            raise HTTPException(status_code=400, detail=decision.detail)

        if decision.action == "block":
            record = CallRecord(
                call_id=call_id,
                conversation_id=req.conversation_id,
                timestamp_ist=now_ist_iso(),
                urgency=req.urgency.lower(),
                route_used="none",
                status=decision.status,
                reason=decision.reason,
                message_preview=decision.sanitized_message[:200],
            )
            storage.save(record)
            if webhook:
                await post_reply_webhook(webhook, record)
            return JSONResponse(status_code=423, content=record.to_dict())

        if decision.action == "fallback_telegram":
            fb = await send_telegram_fallback(
                cfg,
                message=decision.sanitized_message,
                reason=decision.reason,
                voice_pipeline=voice,
            )
            record = CallRecord(
                call_id=call_id,
                conversation_id=req.conversation_id,
                timestamp_ist=now_ist_iso(),
                urgency=req.urgency.lower(),
                route_used="telegram",
                status="blocked",
                fallback_sent=bool(fb.get("ok")),
                reason=decision.reason,
                error=str(fb.get("error", "")),
                message_preview=decision.sanitized_message[:200],
                metadata={"telegram": fb},
            )
            storage.save(record)
            if webhook:
                await post_reply_webhook(webhook, record)
            return JSONResponse(status_code=200, content=record.to_dict())

        # allow_ring: enforce strict SIP allow-list first
        if not cfg.sip_configured():
            bark_res: dict[str, Any] = {"ok": False, "error": "skipped_sip_not_configured"}
            if guardrails.bark_on_sip_failure and cfg.bark_configured():
                talk_token = tokens.issue(call_id)
                bark_res = await send_bark_critical_alert(
                    cfg,
                    call_id=call_id,
                    message=decision.sanitized_message,
                    talk_token=talk_token,
                )
            tg_res = await send_telegram_fallback(
                cfg,
                message=decision.sanitized_message,
                reason="sip_not_configured",
                voice_pipeline=voice,
            )
            record = CallRecord(
                call_id=call_id,
                conversation_id=req.conversation_id,
                timestamp_ist=now_ist_iso(),
                urgency=req.urgency.lower(),
                route_used="bark_webrtc" if bark_res.get("ok") else "telegram",
                status="failed",
                fallback_sent=bool(bark_res.get("ok") or tg_res.get("ok")),
                reason="sip_not_configured",
                error="SIP credentials are not configured in .env",
                message_preview=decision.sanitized_message[:200],
                metadata={"bark": bark_res, "telegram": tg_res},
            )
            storage.save(record)
            if webhook:
                await post_reply_webhook(webhook, record)
            return JSONResponse(status_code=200, content=record.to_dict())

        target_uri = validate_sip_target(
            cfg.khan_sip_uri,
            allowed_user=cfg.khan_sip_user,
            allowed_domain=guardrails.allowed_sip_domain,
        )

        # Reset per-call voice/STT telemetry so unanswered calls never inherit stale metadata.
        if hasattr(voice, "last_tts_engine"):
            voice.last_tts_engine = ""
        if hasattr(voice, "last_stt_info"):
            voice.last_stt_info = {}

        greeting_wav: Path | None = None
        tx_wav: Path | None = None
        greeting_dur = 0.0
        tts_error = ""
        tts_ms = 0
        silence_wav = ensure_silence_wav(
            cfg.voice_temp_dir / "silence-16k.wav", duration_sec=60.0, sample_rate=16000
        )
        if voice.is_tts_ready():
            t_tts = _time.monotonic()
            try:
                greeting_wav = await asyncio.to_thread(
                    voice.synthesize_to_wav, decision.sanitized_message, sample_rate=16000
                )
                greeting_dur = get_wav_duration_seconds(greeting_wav)
                tx_wav = cfg.voice_temp_dir / f"call-tx-{call_id}.wav"
                tail_sec = max(20.0, req.listen_sec + 15.0)
                await asyncio.to_thread(
                    build_call_tx_wav,
                    greeting_wav,
                    tx_wav,
                    lead_silence_sec=0.8,
                    tail_silence_sec=tail_sec,
                    sample_rate=16000,
                )
                tts_ms = int((_time.monotonic() - t_tts) * 1000)
            except Exception as exc:  # noqa: BLE001 - still ring even if TTS synth fails
                tts_error = f"{type(exc).__name__}: {exc}"
                greeting_wav = None
                tx_wav = None
            finally:
                if greeting_wav is not None:
                    greeting_wav.unlink(missing_ok=True)

        try:
            sip_result = await sip.place_call(
                target_uri,
                ring_timeout_sec=guardrails.ring_timeout_seconds,
                max_retries=guardrails.max_transient_retries,
                greeting_wav=tx_wav,
                greeting_duration_sec=greeting_dur,
                silence_wav=silence_wav,
                listen_sec=req.listen_sec,
                hangup_checker=voice.detect_hangup_in_wav,
            )
        finally:
            if tx_wav is not None:
                tx_wav.unlink(missing_ok=True)

        transcript = ""
        stt_ms = 0
        raw_engine = getattr(voice, "last_tts_engine", "")
        meta: dict[str, Any] = {
            "sip_events": sip_result.events,
            "retries_used": sip_result.retries_used,
            "diagnostics": sip_result.diagnostics,
            "tts_engine": raw_engine if isinstance(raw_engine, str) else "",
        }
        if idem_key:
            meta["idempotency_key"] = idem_key
        if tts_error:
            meta["tts_error"] = tts_error
        if sip_result.status == "answered" and sip_result.rx_audio_path is not None:
            rx_path = sip_result.rx_audio_path
            t_stt = _time.monotonic()
            try:
                transcript = await asyncio.to_thread(voice.transcribe_file, rx_path)
                stt_ms = int((_time.monotonic() - t_stt) * 1000)
                raw_stt = getattr(voice, "last_stt_info", {})
                if isinstance(raw_stt, dict) and raw_stt:
                    meta["stt"] = raw_stt
            except Exception as exc:  # noqa: BLE001 - never drop answered call record on STT issue
                meta["stt_error"] = str(exc)
            finally:
                rx_path.unlink(missing_ok=True)
        meta["timings_ms"] = {
            "tts_ms": tts_ms,
            "sip_register_ms": int((sip_result.diagnostics or {}).get("sip_register_ms", 0) or 0),
            "ring_to_answer_ms": int((sip_result.diagnostics or {}).get("ring_to_answer_ms", 0) or 0),
            "stt_ms": stt_ms,
            "total_ms": int((_time.monotonic() - t_total) * 1000),
        }

        route_used = "sip_linphone"
        fallback_sent = False

        if sip_result.status == "failed" and guardrails.bark_on_sip_failure:
            talk_token = tokens.issue(call_id)
            bark_res = await send_bark_critical_alert(
                cfg,
                call_id=call_id,
                message=decision.sanitized_message,
                talk_token=talk_token,
            )
            meta["bark"] = bark_res
            if bark_res.get("ok"):
                fallback_sent = True
                route_used = "bark_webrtc"

        if sip_result.status in {"unanswered", "failed"} and guardrails.telegram_on_unanswered:
            tg_res = await send_telegram_fallback(
                cfg,
                message=decision.sanitized_message,
                reason=f"sip_{sip_result.status}",
                voice_pipeline=voice,
            )
            meta["telegram"] = tg_res
            fallback_sent = fallback_sent or bool(tg_res.get("ok"))

        record = CallRecord(
            call_id=call_id,
            conversation_id=req.conversation_id,
            timestamp_ist=now_ist_iso(),
            urgency=req.urgency.lower(),
            route_used=route_used,
            status=sip_result.status,
            transcript=transcript,
            duration_sec=sip_result.duration_sec,
            fallback_sent=fallback_sent,
            reason=decision.reason,
            error=sip_result.error,
            message_preview=decision.sanitized_message[:200],
            metadata=meta,
        )
        storage.save(record)
        if webhook:
            await post_reply_webhook(webhook, record)
        return JSONResponse(status_code=200, content=record.to_dict())

    @app.get("/talk", response_class=HTMLResponse)
    async def talk_page(
        call_id: str = Query(...),
        token: str = Query(...),
    ) -> HTMLResponse:
        try:
            safe_id = validate_call_id(call_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call_id.") from exc
        if not tokens.verify(safe_id, token):
            raise HTTPException(status_code=403, detail="Invalid or expired talk token.")
        rec = storage.load(safe_id)
        preview = rec.message_preview if rec else ""
        return HTMLResponse(_render_talk_html(safe_id, token, preview))

    @app.post("/talk/reply")
    async def talk_reply(
        request: Request,
        call_id: str = Query(...),
        token: str = Query(...),
    ) -> JSONResponse:
        try:
            safe_id = validate_call_id(call_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid call_id.") from exc
        if not tokens.verify(safe_id, token):
            raise HTTPException(status_code=403, detail="Invalid or expired talk token.")
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="Empty audio payload.")
        if len(body) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Audio payload exceeds 10 MB limit.")

        ctype = (request.headers.get("content-type") or "").lower()
        ext = ".webm" if "webm" in ctype else (".wav" if "wav" in ctype else ".m4a")
        audio_path = cfg.voice_temp_dir / f"reply-{uuid.uuid4().hex[:10]}{ext}"
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(body)

        transcript = ""
        stt_error = ""
        try:
            transcript = voice.transcribe_file(audio_path)
        except Exception as exc:  # noqa: BLE001
            stt_error = str(exc)
        finally:
            audio_path.unlink(missing_ok=True)

        rec = storage.load(safe_id) or CallRecord(
            call_id=safe_id,
            conversation_id="",
            timestamp_ist=now_ist_iso(),
            urgency="urgent",
            route_used="bark_webrtc",
            status="answered",
        )
        rec.status = "answered"
        rec.route_used = "bark_webrtc"
        rec.transcript = transcript
        if stt_error:
            rec.metadata["stt_error"] = stt_error
        storage.save(rec)
        return JSONResponse(status_code=200, content={"ok": True, "call_id": safe_id, "transcript": transcript})

    return app


def main() -> None:
    cfg = load_settings()
    bind_host = validate_bind_host(cfg.api_host)
    uvicorn.run(create_app(cfg), host=bind_host, port=cfg.api_port, log_level="info")


if __name__ == "__main__":
    main()
