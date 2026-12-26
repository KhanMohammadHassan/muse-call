# 03 — Architecture & Call Flows

## High-Level System Overview

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="media/arch-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="media/arch-light.svg">
  <img alt="muse-call architecture diagram" src="media/arch-light.svg">
</picture>

## Outbound Call Sequence (Agent → Owner iPhone)

```mermaid
sequenceDiagram
    autonumber
    participant A as AI Agent (Tailnet)
    participant API as FastAPI (:8765)
    participant TTS as edge-tts / Piper
    participant B as baresip 4.14 (TLS+SRTP)
    participant F as sip.linphone.org
    participant P as Owner iPhone (CallKit)
    participant W as Whisper small (CPU)

    A->>API: POST /call (Bearer token)
    API->>API: Auth, sanitize, guardrails, allow-list
    API->>TTS: Synthesize padded call_tx.wav (0.8s lead + speech + tail)
    TTS-->>API: Mono 16kHz pcm_s16le WAV
    API->>B: Pause idle inbound & start outbound session
    B->>F: REGISTER (TLS :5061) -> 200 OK
    B->>F: INVITE sip:owner@sip.linphone.org (SRTP + ICE)
    F->>P: 110 Push sent (Apple PushKit)
    P-->>F: 180 Ringing -> 200 OK (SRTP)
    F-->>B: 200 OK (Record-Route: sips: patched!)
    B-->>F: ACK (TLS)
    B->>P: Play call_tx.wav over encrypted Opus/SRTP
    P-->>B: Spoken reply -> sndfile dump-*-dec.wav
    Note over B,W: Live 0.4s Whisper base checks for "hang up"
    B->>W: Transcribe full RX WAV (loudnorm + anti-loop)
    W-->>API: Transcript + language metadata
    API-->>A: JSON {status, transcript, duration_sec, diagnostics}
```

## Inbound Call Sequence (Owner iPhone → Agent)

```mermaid
sequenceDiagram
    autonumber
    participant P as Owner iPhone (Linphone)
    participant F as sip.linphone.org
    participant B as Persistent baresip Daemon
    participant API as FastAPI Lifespan Handler
    participant W as Whisper small (CPU)
    participant TG as Telegram / Webhook

    P->>F: Call sip:agent@sip.linphone.org (TLS+SRTP)
    F->>B: INVITE (CALL_INCOMING)
    alt Caller matches allow-list exact URI
        B-->>API: CALL_INCOMING (verified owner)
        API->>B: accept (pre-cached greeting plays in 0ms!)
        P-->>B: Spoken instruction -> dump-*-dec.wav
        Note over B: Ends on "hang up", End Call, or max duration
        B->>W: Transcribe with loudnorm + anti-loop
        W-->>API: Instruction transcript
        API->>TG: POST INBOUND_WEBHOOK_URL + [muse-call · inbound] Telegram note
    else Any unauthorized caller
        API->>B: hangup (instant 603 Decline)
    end
```

## Guardrail & Fallback Decision Tree

```mermaid
flowchart TD
    A["POST /call or /speak"] --> B{"Kill switch active?"}
    B -- Yes --> K["HTTP 423 blocked_kill_switch"]
    B -- No --> C{"Valid message & urgency?"}
    C -- No --> R["HTTP 400 reject"]
    C -- Yes --> D{"ring_on matches urgency?"}
    D -- No --> T1["Telegram voice + text directly"]
    D -- Yes --> E{"Quiet hours or rate limit?"}
    E -- Yes --> T2["Telegram voice + text fallback"]
    E -- No --> S["Ring via patched baresip (TLS+SRTP+ICE)"]
    S --> F{"Answered?"}
    F -- Yes --> G["Play call_tx.wav + live hangup + Whisper small"]
    G --> H["Return JSON transcript + webhook"]
    F -- Unanswered --> T3["Telegram Opus voice note + text"]
    F -- SIP Failed --> BK["Bark Critical Alert (→ HTTPS :8443/talk) + Telegram"]
```
