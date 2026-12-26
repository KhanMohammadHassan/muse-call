# Roadmap

## v1.0 (Current)
- Zero-cost native iOS ringing via `sip.linphone.org` (PushKit + CallKit + TLS + SRTP + Opus + ICE).
- Patched `libre 4.14.0` (`sips:` Record-Route TLS fix) + coalesced-frame-safe `baresip` controller.
- Hybrid free neural TTS (`edge-tts` Hindi/Hinglish/English) + offline `piper-tts` option.
- Local multilingual `faster-whisper` (`small`, VoIP normalization, anti-loop decoding).
- Real-time mid-call `"hangup"` detection (~0.4s CPU check).
- Bark critical alert + Tailscale HTTPS `/talk` backup, Telegram voice-note fallback, and Telegram-to-Call bridge.

## v1.1 (Reliability & Onboarding)
- **Inbound calling (Owner → Agent):** Persistent allow-listed `baresip` listener accepting calls strictly from `<OWNER_SIP_USER>@sip.linphone.org`, playing a pre-cached greeting, transcribing spoken instructions with `Whisper small`, and forwarding straight to the AI agent webhook / Telegram.
- **Prebuilt patched artifacts / Docker image:** Pre-compiled patched `libre 4.14.0` + `baresip 4.14.0` tarballs (amd64/arm64) or a slim non-root Docker image to cut install time from ~5 min to ~30s.
- **True multi-turn conversation loop:** Optional `LLM_CALLBACK_URL` receiving the STT transcript mid-call and speaking the agent's follow-up reply on the same call (`MAX_TURNS=5`).
- **Parameterized `config/voice.yaml`:** Move regional voices, Whisper language guard, and `"hangup"` phrases out of Python code into YAML presets (English-only, India/Hinglish, etc.).
- **Pin `libre` & `baresip` git commits/SHA256** in `install_linux.sh` before applying `libre-sips-route.patch`.
- Rename `KHAN_SIP_USER` env var alias to `OWNER_SIP_USER` (keeping backward compatibility).

## v1.2 (Multi-Platform & Commercial Flexibility)
- **Pluggable `CallTransport` interface:** Allow commercial clients needing SLAs or native PSTN cellular calls to drop in `linphone.pro`, Twilio, or Plivo via `.env`.
- **Offline expressive TTS option:** Add Kokoro ONNX as a 100% local middle ground between cloud `edge-tts` and basic Piper voices.
- **Multi-recipient allow-list (`config/recipients.yaml`):** Map `recipient_id` → SIP URI, Bark/`ntfy` key, Telegram `chat_id`, timezone, quiet hours, and voice profile.
- **First-class Android support:** Pair Linphone Android with `ntfy` high-priority alerts alongside Bark (iOS).

## v2.0 (Scale & Polish)
- Optional remote GPU STT worker (`STT_REMOTE_URL`) with automatic fallback to local CPU `Whisper small` (e.g., `large-v3-turbo` on a home GPU when online).
- Tailnet-only mini dashboard (`:8443/dashboard`) showing recent calls, transcripts, latency stats, test call button, and kill-switch toggle.
- Upstream `libre-sips-route.patch` to `baresip/re` so custom patch maintenance can eventually be retired.
- Optional barge-in support (interrupt outgoing TTS when the callee speaks).
