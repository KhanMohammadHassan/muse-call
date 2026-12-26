# 06 — Commercial Tiers, Compliance & SLA Upgrades

Position `muse-call` as **Private AI Telephony Infrastructure** deployed on the **client's own VM** — never as a shared SaaS calling provider.

## Recommended Done-For-You Pricing Tiers

| Tier | Target Buyer | Telephony / TTS Stack | Suggested Pricing (Estimate) | Scope |
|---|---|---|---|---|
| **Tier 1: Personal BYOA Setup** | Solo builders, indie hackers | Client's own `sip.linphone.org` + Azure Speech F0 (or Piper) + Telegram + Bark | ₹15,000–₹25,000 (~$199–$299) one-time | Remote install on client VM + Tailscale, outbound + inbound, iPhone onboarding, 14-day bugfix window, explicit *no-SLA* note |
| **Tier 2: Executive / Pro SLA** | Founders, executives, teams | `linphone.pro` or Plivo/Twilio PSTN + Azure Speech S0 (or ElevenLabs/Cartesia) | ₹45,000–₹85,000 (~$500–$1,000) setup *(client pays carrier directly)* | Dedicated SLA calling, custom persona/voice, webhook integration into n8n/LangGraph/custom agent, monitoring |
| **Add-On: Care Retainer** | Tier 1 & 2 | Patching + health checks | ₹4,000–₹10,000/mo (~$49–$129/mo) | Upstream `baresip`/`libre` patch updates, OS/systemd security updates, uptime alerts |
| **Add-On: Language / Persona Pack** | Multilingual owners | Custom Whisper tuning + bilingual rules | ₹8,000–₹15,000 (~$99–$199) one-time | Custom Hinglish/regional prompts, greetings, voice tuning, `"hangup"` phrases |

> Sell **implementation + repository license** while keeping every recurring vendor account owned and billed directly by the client.

## Mandatory Legal & Reliability Boundaries

1. **`sip.linphone.org` (BYOA Only, Never Resell):**
   - Belledonne allows personal and professional use on strictly **individual, non-transferable accounts** with **no uptime SLA** and prohibits reselling the free service.
   - Always have clients create and own their own SIP, Telegram, and Bark credentials.
2. **Replace `edge-tts` for Paying SLA Clients:**
   - `edge-tts` wraps an unofficial Microsoft Read Aloud endpoint with no commercial SLA.
   - For commercial deployments, swap to **Azure AI Speech** (exact same `hi-IN-SwaraNeural` / `en-IN-NeerjaNeural` voices with full commercial rights — 0.5M free chars/mo on F0, $15/1M chars on S0) or 100% offline local **Piper / Kokoro ONNX**.
3. **India TRAI / Global Consent Rules:**
   - Never use this codebase for cold/bulk/third-party outbound calls. Automated commercial calls to third parties fall under TRAI TCCCPR (DLT registration, `140`/`1600` numbering, AI disclosure, DND scrubbing).
   - Keep the **single-owner SIP allow-list** locked in code and state in every Statement of Work that the deployment is strictly for **private owner ↔ agent communication**.
4. **Data Privacy (India DPDP Act / GDPR):**
   - Deploy strictly on the client's own VM — **never** route client audio or transcripts through your infrastructure.
   - Raw `.wav` recordings are auto-deleted immediately after transcription, and `data/calls/` supports configurable `RETENTION_DAYS` pruning.
