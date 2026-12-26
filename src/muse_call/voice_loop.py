"""Optional free Edge Voice Brain & Context Briefing for muse-call.

Allows natural multi-turn phone conversations using a cached context snapshot
(`POST /context`) and free-tier Gemini Flash / Groq / custom `LLM_CALLBACK_URL`,
with instant graceful degradation to single-turn mode on timeout, 429, or errors.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from muse_call.config import Settings

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _cap_spoken_words(text: str, max_words: int = 25) -> str:
    cleaned = re.sub(r"[*_`#]+", "", (text or "")).strip()
    words = cleaned.split()
    if len(words) <= max_words:
        return cleaned
    return " ".join(words[:max_words]).rstrip(",;:") + "."


def brief_text_from_context(context: dict[str, Any] | None, *, max_words: int = 45) -> str:
    """Format a cached `POST /context` digest into a crisp spoken status brief."""
    if not context or context.get("expired"):
        return "No fresh context snapshot is cached right now. Your agent will update me on its next poll."
    parts: list[str] = []
    summary = str(context.get("summary") or "").strip()
    if summary:
        parts.append(summary)
    tasks = [str(t).strip() for t in (context.get("tasks") or []) if str(t).strip()]
    if tasks:
        parts.append("Top tasks: " + "; ".join(tasks[:3]) + ".")
    if not parts:
        return "Context is cached, with no pending summary or tasks."
    return _cap_spoken_words(" ".join(parts), max_words=max_words)


@dataclass
class VoiceTurnResult:
    roman_transcript: str = ""
    spoken_reply: str = ""
    action_items: list[str] = field(default_factory=list)
    end_call: bool = False
    engine: str = ""
    degraded: bool = False
    error: str = ""


class EdgeVoiceBrain:
    """Generate concise spoken replies from call audio + cached agent context."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def is_configured(self) -> bool:
        return bool(
            self.settings.llm_callback_url
            or (self.settings.gemini_api_key and not self.settings._is_placeholder(self.settings.gemini_api_key))
            or (self.settings.groq_api_key and not self.settings._is_placeholder(self.settings.groq_api_key))
        )

    def _system_prompt(self, context: dict[str, Any] | None) -> str:
        ctx_summary = ""
        tasks: list[str] = []
        persona = ""
        if context and not context.get("expired"):
            ctx_summary = str(context.get("summary") or "")
            tasks = [str(t) for t in (context.get("tasks") or [])[:5]]
            persona = str(context.get("persona") or "")
        return (
            "You are answering a private live phone call for the owner. "
            "Respond ONLY with strict JSON containing keys: "
            '{"roman_transcript": string, "spoken_reply": string, "action_items": string[], "end_call": boolean}. '
            "Rules: write `roman_transcript` in clean Roman Hinglish (Latin script, keep English tech words intact). "
            "Keep `spoken_reply` natural, plain speech (no emojis/markdown), strictly UNDER 25 words. "
            "Set `end_call` to true if the caller says bye/cut/hang up or is clearly done. "
            + (f"Persona: {persona[:500]}. " if persona else "")
            + (f"Current context: {ctx_summary[:800]}. " if ctx_summary else "")
            + (f"Open tasks: {'; '.join(tasks)}. " if tasks else "")
        )

    @staticmethod
    def _parse_json_turn(raw: str, *, fallback_transcript: str = "", engine: str = "") -> VoiceTurnResult:
        match = _JSON_BLOCK_RE.search(raw or "")
        if not match:
            raise ValueError("LLM response did not contain JSON object")
        data = json.loads(match.group(0))
        roman = str(data.get("roman_transcript") or fallback_transcript).strip()
        reply = _cap_spoken_words(str(data.get("spoken_reply") or "Got it, saved for your agent."), 25)
        items = [str(x).strip()[:200] for x in (data.get("action_items") or []) if str(x).strip()][:5]
        return VoiceTurnResult(
            roman_transcript=roman,
            spoken_reply=reply,
            action_items=items,
            end_call=bool(data.get("end_call", False)),
            engine=engine,
            degraded=False,
        )

    def _run_gemini_audio_turn(
        self,
        wav_path: Path,
        history: list[dict[str, str]],
        context: dict[str, Any] | None,
        timeout_sec: float,
    ) -> VoiceTurnResult:
        b64 = base64.b64encode(wav_path.read_bytes()).decode("ascii")
        hist_text = "\n".join(f"{t['role']}: {t['text']}" for t in history[-6:])
        prompt = self._system_prompt(context)
        if hist_text:
            prompt += f"\nRecent call turns:\n{hist_text}\n"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.settings.gemini_model}:generateContent"
        resp = httpx.post(
            url,
            params={"key": self.settings.gemini_api_key},
            json={
                "contents": [
                    {
                        "parts": [
                            {"inlineData": {"mimeType": "audio/wav", "data": b64}},
                            {"text": prompt},
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.3,
                    "maxOutputTokens": 250,
                    "responseMimeType": "application/json",
                },
            },
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        candidates = (resp.json() or {}).get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        raw_text = str(parts[0].get("text") or "") if parts else ""
        return self._parse_json_turn(raw_text, engine=f"gemini:{self.settings.gemini_model}")

    def _run_groq_turn(
        self,
        transcript: str,
        history: list[dict[str, str]],
        context: dict[str, Any] | None,
        timeout_sec: float,
    ) -> VoiceTurnResult:
        messages = [{"role": "system", "content": self._system_prompt(context)}]
        for turn in history[-6:]:
            role = "assistant" if turn.get("role") == "agent" else "user"
            messages.append({"role": role, "content": turn.get("text", "")})
        messages.append({"role": "user", "content": transcript})
        resp = httpx.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.settings.groq_api_key}"},
            json={
                "model": self.settings.groq_llm_model,
                "messages": messages,
                "temperature": 0.3,
                "max_tokens": 220,
                "response_format": {"type": "json_object"},
            },
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        choices = (resp.json() or {}).get("choices") or []
        raw_text = str(((choices[0].get("message") or {}).get("content")) or "") if choices else ""
        return self._parse_json_turn(
            raw_text,
            fallback_transcript=transcript,
            engine=f"groq:{self.settings.groq_llm_model}",
        )

    def _run_webhook_turn(
        self,
        transcript: str,
        history: list[dict[str, str]],
        context: dict[str, Any] | None,
        timeout_sec: float,
    ) -> VoiceTurnResult:
        resp = httpx.post(
            self.settings.llm_callback_url,
            json={"transcript": transcript, "history": history[-6:], "context": context or {}},
            timeout=timeout_sec,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        reply = _cap_spoken_words(str(data.get("spoken_reply") or data.get("reply") or ""), 25)
        if not reply:
            raise ValueError("Webhook returned empty reply")
        return VoiceTurnResult(
            roman_transcript=str(data.get("roman_transcript") or transcript).strip(),
            spoken_reply=reply,
            action_items=[str(x).strip()[:200] for x in (data.get("action_items") or []) if str(x).strip()][:5],
            end_call=bool(data.get("end_call", False)),
            engine="webhook",
            degraded=False,
        )

    def run_turn(
        self,
        *,
        wav_path: Path | None = None,
        transcript: str = "",
        history: list[dict[str, str]] | None = None,
        context: dict[str, Any] | None = None,
        timeout_sec: float | None = None,
    ) -> VoiceTurnResult:
        """Execute one reply turn with instant graceful fallback on any failure."""
        hist = history or []
        timeout = timeout_sec if timeout_sec is not None else max(1.5, self.settings.voice_loop_timeout_sec)
        try:
            if self.settings.llm_callback_url and transcript:
                return self._run_webhook_turn(transcript, hist, context, timeout)
            if self.settings.gemini_api_key and wav_path is not None and wav_path.exists():
                return self._run_gemini_audio_turn(wav_path, hist, context, timeout)
            if self.settings.groq_api_key and transcript:
                return self._run_groq_turn(transcript, hist, context, timeout)
            return VoiceTurnResult(
                roman_transcript=transcript,
                spoken_reply="Got it, saved for your agent.",
                end_call=True,
                engine="none",
                degraded=True,
                error="no_voice_loop_backend",
            )
        except Exception as exc:  # noqa: BLE001 - never drop a call on LLM timeout/429
            return VoiceTurnResult(
                roman_transcript=transcript,
                spoken_reply="Got it, saved for your agent.",
                end_call=True,
                engine="degraded",
                degraded=True,
                error=f"{type(exc).__name__}: {str(exc)[:120]}",
            )
