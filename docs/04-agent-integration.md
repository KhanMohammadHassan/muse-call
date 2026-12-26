# 04 — Agent Integration Guide

## Endpoints (Tailscale-Only)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | None | Non-secret status, SIP readiness, `stats_24h`, TTS/STT config |
| `POST` | `/call` | `Bearer <TOKEN>` | Ring owner, speak message, capture reply, return transcript (supports `idempotency_key`) |
| `POST` | `/speak` | `Bearer <TOKEN>` | Alias for `/call` (great for notification webhooks) |
| `GET` | `/calls` | `Bearer <TOKEN>` | List newest-first calls/transcripts (`?direction=inbound&with_transcript=true&pending=true&since=<id>&limit=10`) |
| `POST` | `/calls/{call_id}/ack` | `Bearer <TOKEN>` | Mark a spoken instruction executed so polling agents never double-run it |
| `GET` | `/calls/{call_id}` | `Bearer <TOKEN>` | Fetch stored call record + transcript + diagnostics |
| `POST` / `GET` | `/context` | `Bearer <TOKEN>` | Cache/read compact agent context digest for `"brief me"` shortcut & edge voice loop |
| `POST` | `/kill-switch` | `Bearer <TOKEN>` | Enable/disable kill switch (`{"enabled": true\|false}`) |
| `GET` | `/dashboard` | Token in browser | Self-contained dark-mode operator console (zero CDN, `sessionStorage` auth) |
| `GET` | `/talk?call_id=...&token=...` | Ephemeral token | Mobile Safari tap-to-talk reply page (linked from Bark) |

## `curl` Example
```bash
curl -s -X POST http://<VM_TAILSCALE_IP>:8765/call \
  -H "Authorization: Bearer $MUSE_CALL_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Build finished with 2 errors. Should I roll back?",
    "urgency": "urgent",
    "conversation_id": "build-42",
    "listen_sec": 10
  }'
```

<details>
<summary><b>Sample JSON Response (Answered Call)</b></summary>

```json
{
  "call_id": "call-20260101-120000-abcd1234",
  "conversation_id": "build-42",
  "timestamp_ist": "2026-01-01T12:00:18+05:30",
  "urgency": "urgent",
  "route_used": "sip_linphone",
  "status": "answered",
  "transcript": "Yes, roll it back. Hang up.",
  "duration_sec": 18.4,
  "fallback_sent": false,
  "reason": "allowed",
  "error": "",
  "metadata": {
    "tts_engine": "edge:en-IN-NeerjaExpressiveNeural",
    "stt": {"model": "small", "language": "en", "probability": 0.985, "duration_ms": 2650},
    "diagnostics": {"direct_tx": true, "srtp_enabled": true, "ice_complete": true, "hangup_by_voice": true}
  }
}
```
</details>

## Python Helper
```python
import os, httpx

def call_owner(message: str, urgency: str = "urgent", listen_sec: float = 10.0) -> dict:
    resp = httpx.post(
        f"{os.environ['MUSE_CALL_URL'].rstrip('/')}/call",
        headers={"Authorization": f"Bearer {os.environ['MUSE_CALL_TOKEN']}"},
        json={"message": message, "urgency": urgency, "listen_sec": listen_sec},
        timeout=120.0,
    )
    return resp.json()
```

## Telegram-to-Call Bridge (Zero LLM Friction)
When `TELEGRAM_BRIDGE_ENABLED=true`:
- Sending **any message** (or `/call <text>`) from the owner's `TELEGRAM_CHAT_ID` to the private bot triggers a real call and texts the spoken `transcript` back.
- Built-in commands: `/status`, `/stop` (pause calling), `/resume` (re-enable).
- Messages from bots (`is_bot: true`) and `[muse-call` echoes are ignored automatically (zero infinite loops).

## Polling Latest Inbound Instructions (`GET /calls`)
If your agent does not expose an inbound HTTP webhook (or runs intermittently), poll `GET /calls` over Tailscale instead of sharing the Telegram bot token (Telegram blocks bot-to-bot reading and duplicate `getUpdates` pollers cause `409 Conflict`):

```bash
# Fetch unexecuted inbound instructions (returns both raw `transcript` and hangup-stripped `instruction`):
curl -fsS -H "Authorization: Bearer $MUSE_CALL_TOKEN" \
  "http://<VM_TAILSCALE_IP>:8765/calls?direction=inbound&with_transcript=true&pending=true&limit=10"

# Mark an instruction executed (idempotent):
curl -fsS -X POST -H "Authorization: Bearer $MUSE_CALL_TOKEN" \
  -H "Content-Type: application/json" -d '{"acked_by":"agent"}' \
  "http://<VM_TAILSCALE_IP>:8765/calls/<CALL_ID>/ack"

# Or delta polling by cursor: append &since=<last_seen_call_id>
```

## Drop-In MCP Server (`src/muse_call/mcp_server.py`)
Zero extra dependencies (stdlib JSON-RPC 2.0 over stdio). Point Claude Code, Cursor, OpenCode, or any MCP client to it:

```json
{
  "mcpServers": {
    "muse-call": {
      "command": "/opt/muse-call/.venv/bin/python3",
      "args": ["/opt/muse-call/src/muse_call/mcp_server.py"],
      "env": {
        "MUSE_CALL_URL": "http://<VM_TAILSCALE_IP>:8765",
        "MUSE_CALL_TOKEN": "<YOUR_API_BEARER_TOKEN>"
      }
    }
  }
}
```
Exposes: `call_owner`, `get_pending_instructions`, `ack_instruction`, `update_voice_context`, `get_health`.

## Voice / Persona Formatting Tips
- Plain spoken sentences only — **no emojis, markdown, asterisks, or URLs**.
- For Hindi/Hinglish with `hi-IN-SwaraNeural`, **Devanagari script** mixed with everyday English words produces the cleanest pronunciation and comedic pacing.
- Keep messages 2–5 short sentences for natural phone cadence.
