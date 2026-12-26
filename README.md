<div align="center">

# muse-call

**Private, Two-Way AI Voice Calling Infrastructure — \$0/month Forever**

Native iPhone CallKit ringing • Inbound & Outbound • Hindi, Hinglish & English Neural Voice • Local Whisper STT • Instant Voice `"hangup"` • Tailscale-Only Security

<p>
  <img alt="Tests" src="https://img.shields.io/badge/tests-42%20passing-brightgreen">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%E2%80%933.14-blue">
  <img alt="Cost" src="https://img.shields.io/badge/cost-%240%2Fmonth-success">
  <img alt="Transport" src="https://img.shields.io/badge/SIP-TLS%20%2B%20SRTP%20%2B%20Opus%20%2B%20ICE-0ea5e9">
  <img alt="Network" src="https://img.shields.io/badge/network-Tailscale%20Only-6366f1">
</p>

</div>

---

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/arch-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/media/arch-light.svg">
  <img alt="muse-call Private Two-Way AI Voice Architecture" src="docs/media/arch-light.svg" width="100%">
</picture>

> **What it does:** Give any personal AI agent (**Muse**, custom Python/LangGraph/n8n agent, cron job, or webhook) the ability to **ring your iPhone like a real native phone call** (even when locked or force-killed), speak updates in expressive **Hindi / Hinglish / English**, transcribe your reply locally, end immediately when you say **`"hang up"`**, AND let you **call your agent back anytime** to pass spoken instructions — with **zero public ports** and **zero per-minute calling fees**.

---

## Feature Matrix

| Capability | Implementation | Status |
|---|---|---|
| **Native iOS Ringing (Outbound)** | `sip.linphone.org` Flexisip PushKit + free **Linphone** CallKit app | Verified live |
| **Inbound Calling (Owner → Agent)** | Persistent allow-listed `baresip` daemon, 0 ms cached greeting, instant `603 Decline` for strangers | Verified live |
| **Encryption & NAT Traversal** | SIP TLS `:5061` + mandatory SDES-SRTP (`AEAD_AES_128_GCM`) + Opus 48 kHz + ICE/STUN | Verified live |
| **`libre` + `baresip 4.14.0` Patches** | [`libre-sips-route.patch`](scripts/patches/libre-sips-route.patch) (`ENOSYS [78]`) + [`baresip-srtp-prefer-gcm.patch`](scripts/patches/baresip-srtp-prefer-gcm.patch) (inbound `EAUTH [217]`) + `PATCHES.json` SHA256 | Verified live |
| **Agent Inbox (`GET /calls`)** | Bearer-protected pending/delta inbox + `POST /calls/{id}/ack` + clean `instruction` + `idempotency_key` + unacked sweeper | Verified live |
| **Neural TTS (Hindi / Hinglish / EN)** | `edge-tts` (`hi-IN-SwaraNeural` / `en-IN-NeerjaExpressiveNeural`) + earcon chimes + optional offline `piper-tts` | Verified live |
| **Pluggable Multilingual STT** | `STT_BACKEND=local \| hinglish_swift \| groq \| gemini_audio` (`faster-whisper` default + auto local fallback) | Verified live |
| **Live `"hangup"` / `"bye"` / `"cut"`** | RMS-gated `0.43s` `Whisper base` check (EN + HI word-boundary safe) + 2.3s silence EOT + ghost-call filter | Verified live |
| **Context Cache & Voice Loop** | `POST /context` digest, `"brief me"` shortcut, optional `VOICE_LOOP_ENABLED` (Gemini Flash / Groq / webhook) | Ready |
| **Console & MCP Server** | Dark-mode zero-CDN `GET /dashboard` + stdlib stdio `src/muse_call/mcp_server.py` (5 tools) | Verified live |
| **Reliability & Watchdog** | 60s `reginfo` watchdog with backoff, `timings_ms` latency metrics, `PATCHES.json` check in `doctor.py` | Verified live |
| **Telegram-to-Call Bridge** | Long-polling bot locked to owner `chat_id` (`/status`, `/stop`, `/resume`, loop-safe) | Verified live |
| **Backup Alert & Async Fallback** | **Bark** iOS critical alert (`level=critical&call=1` → `:8443/talk`) + **Telegram** Opus `.ogg` voice note | Verified live |
| **Security & Preflight** | Non-wildcard Tailscale bind, constant-time Bearer auth, SIP allow-list, kill switch, `doctor.py`, CI | 42/42 tests |

---

## Preflight Verification (`muse-call doctor`)

<p align="center">
  <img alt="muse-call doctor passing output" src="docs/media/doctor-demo.svg" width="88%">
</p>

*(Regenerate as an animated GIF anytime using Charm VHS: `vhs docs/tapes/doctor.tape`.)*

---

## 3-Step Quickstart

```bash
# 1. Install patched libre/baresip 4.14.0, venv, voice stack, and Whisper models
bash scripts/install_linux.sh

# 2. Create chmod 600 .env with a generated API_BEARER_TOKEN, fill in your own accounts
bash scripts/setup_wizard.sh

# 3. Verify everything end-to-end (including live SIP TLS registration)
.venv/bin/python3 scripts/doctor.py --live
```

Full step-by-step instructions: **[`docs/01-quickstart-15min.md`](docs/01-quickstart-15min.md)**.

---

## Documentation Hub

| Guide | Who It's For |
|---|---|
| [`docs/01-quickstart-15min.md`](docs/01-quickstart-15min.md) | Fast linear install checklist (VM → doctor → first call) |
| [`docs/02-iphone-onboarding.md`](docs/02-iphone-onboarding.md) | **Client handover sheet** — Linphone, SRTP, PushKit, Bark, Focus, Telegram |
| [`docs/03-architecture.md`](docs/03-architecture.md) | Interactive **Mermaid** sequence diagrams & fallback decision tree |
| [`docs/04-agent-integration.md`](docs/04-agent-integration.md) | `POST /call`, `POST /speak`, `curl`, Python, Telegram bridge, sample JSON |
| [`docs/05-production-deployment.md`](docs/05-production-deployment.md) | Hardened `systemd` unit, Tailscale Serve `:8443`, ACLs, inbound mode |
| [`docs/06-commercial-tier-upgrade.md`](docs/06-commercial-tier-upgrade.md) | **Monetization playbook** — pricing tiers, BYOA/TRAI/DPDP rules, Azure/SLA upgrades |
| [`docs/07-troubleshooting.md`](docs/07-troubleshooting.md) | Symptom → root cause → exact fix table (all live-caught bugs) |
| [`ROADMAP.md`](ROADMAP.md) | v1.1 / v1.2 / v2.0 roadmap |

---

## Commercial / BYOA Notice

When deploying `muse-call` for paying clients, **every client must create and own their own** `sip.linphone.org`, Telegram, and Bark accounts (Bring Your Own Account). Belledonne's free `sip.linphone.org` service prohibits reselling accounts and carries no uptime SLA. For commercial SLA clients, swap `edge-tts` → **Azure AI Speech** and `sip.linphone.org` → **`linphone.pro` / Plivo / Twilio** (see [`docs/06-commercial-tier-upgrade.md`](docs/06-commercial-tier-upgrade.md)). Outbound dialing is strictly locked to the consenting owner's SIP URI.

---

## Optional Media Slot for Releases / Sales Demos
To showcase **real audio quality**, record a 45s split-screen clip (terminal `muse-call` → locked iPhone ringing → answer → neural voice → spoken reply → transcript). GitHub doesn't auto-play committed `.mp4` files inline, so upload the video to a **private GitHub Issue** or unlisted link and embed a clickable `docs/media/demo-thumb.png` thumbnail right here.
