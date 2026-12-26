"""Environment configuration and platform helpers for muse-call.

Never prints or exposes secret values in logs or reprs.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS_TAILSCALE_BIN = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


def detect_tailscale_cli() -> str | None:
    """Return the Tailscale CLI path if available, including macOS app bundle."""
    found = shutil.which("tailscale")
    if found:
        return found
    if Path(MACOS_TAILSCALE_BIN).exists():
        return MACOS_TAILSCALE_BIN
    return None


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _expand_path(raw: str, base_dir: Path | None = None) -> Path:
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute() and base_dir is not None:
        return (base_dir / path).resolve()
    return path


def validate_bind_host(host: str) -> str:
    """Reject wildcard binds; API must bind strictly to loopback or Tailscale IP."""
    cleaned = host.strip()
    if cleaned in {"", "0.0.0.0", "::", "[::]"}:
        raise ValueError(
            f"Refusing insecure wildcard bind host {host!r}; "
            "bind strictly to 127.0.0.1 or the host's Tailscale IP."
        )
    return cleaned


@dataclass(frozen=True)
class Settings:
    """Runtime settings loaded from environment variables / .env."""

    enabled: bool = True
    kill_switch_file: Path = field(default_factory=lambda: Path("~/.muse-call-disabled").expanduser())

    api_host: str = "127.0.0.1"
    tailscale_ip: str = ""
    api_port: int = 8765
    tailscale_host: str = ""
    api_bearer_token: str = ""

    sip_domain: str = "sip.linphone.org"
    sip_mediaenc: str = "srtp-mand"
    agent_sip_user: str = ""
    agent_sip_password: str = ""
    khan_sip_user: str = ""
    baresip_config_dir: Path = field(default_factory=lambda: Path("/tmp/muse-call/baresip"))
    baresip_ctrl_host: str = "127.0.0.1"
    baresip_ctrl_port: int = 4444

    tts_backend: str = "edge"  # edge (strict Swara/Neerja) | hybrid | piper
    edge_tts_hindi_voice: str = "hi-IN-SwaraNeural"
    edge_tts_english_voice: str = "en-IN-NeerjaExpressiveNeural"
    edge_tts_timeout_sec: float = 15.0
    piper_voice_model: str = "en_US-lessac-medium"
    piper_hindi_voice_model: str = "hi_IN-priyamvada-medium"
    piper_models_dir: Path = field(default_factory=lambda: REPO_ROOT / "models" / "piper")
    whisper_model: str = "small"
    whisper_compute_type: str = "int8"
    stt_backend: str = "local"  # local | hinglish_swift | groq | gemini_audio
    hinglish_swift_model: str = "MSpider3/whisper-hindi2hinglish-swift-ct2"
    groq_api_key: str = ""
    groq_stt_model: str = "whisper-large-v3-turbo"
    groq_llm_model: str = "llama-3.3-70b-versatile"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    vad_backend: str = "silero"
    voice_temp_dir: Path = field(default_factory=lambda: Path("/tmp/muse-call/audio"))

    voice_loop_enabled: bool = False
    voice_loop_max_turns: int = 4
    voice_loop_timeout_sec: float = 4.0
    llm_callback_url: str = ""

    bark_server_url: str = "https://api.day.app"
    bark_key: str = ""
    ephemeral_token_ttl_sec: int = 300

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_bridge_enabled: bool = False

    inbound_enabled: bool = False
    inbound_greeting: str = "हाँ बोलो, क्या काम है?"
    inbound_max_duration_sec: int = 45
    inbound_webhook_url: str = ""
    inbound_notify_telegram: bool = True
    inbound_silence_eot_sec: float = 2.3
    inbound_min_voiced_sec: float = 0.6
    inbound_watchdog_sec: int = 60

    unacked_alert_minutes: int = 15
    idempotency_window_sec: int = 300
    context_ttl_sec: int = 3600

    default_reply_webhook: str = ""

    data_dir: Path = field(default_factory=lambda: REPO_ROOT / "data")
    guardrails_file: Path = field(default_factory=lambda: REPO_ROOT / "config" / "guardrails.yaml")

    @property
    def khan_sip_uri(self) -> str:
        if not self.khan_sip_user:
            return ""
        return f"sip:{self.khan_sip_user}@{self.sip_domain}"

    @property
    def agent_sip_uri(self) -> str:
        if not self.agent_sip_user:
            return ""
        return f"sip:{self.agent_sip_user}@{self.sip_domain}"

    def sip_configured(self) -> bool:
        return bool(
            self.agent_sip_user
            and self.agent_sip_password
            and self.khan_sip_user
            and not self._is_placeholder(self.agent_sip_user)
            and not self._is_placeholder(self.agent_sip_password)
            and not self._is_placeholder(self.khan_sip_user)
        )

    def bark_configured(self) -> bool:
        return bool(self.bark_key and not self._is_placeholder(self.bark_key))

    def telegram_configured(self) -> bool:
        return bool(
            self.telegram_bot_token
            and self.telegram_chat_id
            and not self._is_placeholder(self.telegram_bot_token)
            and not self._is_placeholder(self.telegram_chat_id)
        )

    @staticmethod
    def _is_placeholder(value: str) -> bool:
        stripped = value.strip()
        return stripped.startswith("<") and stripped.endswith(">")

    def redacted_summary(self) -> dict[str, object]:
        """Return safe non-secret configuration status for /health and diagnostics."""
        return {
            "enabled": self.enabled,
            "api_host": self.api_host,
            "tailscale_ip_set": bool(self.tailscale_ip and not self._is_placeholder(self.tailscale_ip)),
            "api_port": self.api_port,
            "bearer_token_set": bool(self.api_bearer_token and not self._is_placeholder(self.api_bearer_token)),
            "sip_domain": self.sip_domain,
            "sip_mediaenc": self.sip_mediaenc,
            "sip_configured": self.sip_configured(),
            "bark_configured": self.bark_configured(),
            "telegram_configured": self.telegram_configured(),
            "telegram_bridge_enabled": self.telegram_bridge_enabled,
            "inbound_enabled": self.inbound_enabled,
            "vad_backend": self.vad_backend,
            "tts_backend": self.tts_backend,
            "edge_tts_hindi_voice": self.edge_tts_hindi_voice,
            "edge_tts_english_voice": self.edge_tts_english_voice,
            "piper_voice_model": self.piper_voice_model,
            "piper_hindi_voice_model": self.piper_hindi_voice_model,
            "whisper_model": self.whisper_model,
            "stt_backend": self.stt_backend,
            "groq_configured": bool(self.groq_api_key and not self._is_placeholder(self.groq_api_key)),
            "gemini_configured": bool(self.gemini_api_key and not self._is_placeholder(self.gemini_api_key)),
            "voice_loop_enabled": self.voice_loop_enabled,
            "unacked_alert_minutes": self.unacked_alert_minutes,
            "inbound_silence_eot_sec": self.inbound_silence_eot_sec,
            "inbound_min_voiced_sec": self.inbound_min_voiced_sec,
            "tailscale_cli": detect_tailscale_cli(),
        }


def load_settings(env_file: Path | None = None) -> Settings:
    """Load Settings from .env (if present) and process environment."""
    dotenv_path = env_file if env_file is not None else (REPO_ROOT / ".env")
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    api_host = validate_bind_host(os.getenv("MUSE_CALL_HOST", "127.0.0.1"))
    ctrl_host = validate_bind_host(os.getenv("BARESIP_CTRL_HOST", "127.0.0.1"))
    if ctrl_host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError(
            f"BARESIP_CTRL_HOST must be loopback-only (got {ctrl_host!r})."
        )

    return Settings(
        enabled=_parse_bool(os.getenv("MUSE_CALL_ENABLED"), default=True),
        kill_switch_file=_expand_path(os.getenv("MUSE_CALL_KILL_SWITCH_FILE", "~/.muse-call-disabled")),
        api_host=api_host,
        tailscale_ip=os.getenv("MUSE_CALL_TAILSCALE_IP", "").strip(),
        api_port=int(os.getenv("MUSE_CALL_PORT", "8765")),
        tailscale_host=os.getenv("MUSE_CALL_TS_HOST", "").strip(),
        api_bearer_token=os.getenv("API_BEARER_TOKEN", "").strip(),
        sip_domain=os.getenv("SIP_DOMAIN", "sip.linphone.org").strip().lower(),
        sip_mediaenc=os.getenv("SIP_MEDIAENC", "srtp-mand").strip().lower(),
        agent_sip_user=os.getenv("AGENT_SIP_USER", "").strip(),
        agent_sip_password=os.getenv("AGENT_SIP_PASSWORD", "").strip(),
        khan_sip_user=os.getenv("KHAN_SIP_USER", "").strip(),
        baresip_config_dir=_expand_path(os.getenv("BARESIP_CONFIG_DIR", "/tmp/muse-call/baresip")),
        baresip_ctrl_host=ctrl_host,
        baresip_ctrl_port=int(os.getenv("BARESIP_CTRL_PORT", "4444")),
        tts_backend=os.getenv("TTS_BACKEND", "edge").strip().lower(),
        edge_tts_hindi_voice=os.getenv("EDGE_TTS_HINDI_VOICE", "hi-IN-SwaraNeural").strip(),
        edge_tts_english_voice=os.getenv("EDGE_TTS_ENGLISH_VOICE", "en-IN-NeerjaExpressiveNeural").strip(),
        edge_tts_timeout_sec=float(os.getenv("EDGE_TTS_TIMEOUT_SEC", "15.0")),
        piper_voice_model=os.getenv("PIPER_VOICE_MODEL", "en_US-lessac-medium").strip(),
        piper_hindi_voice_model=os.getenv("PIPER_HINDI_VOICE_MODEL", "hi_IN-priyamvada-medium").strip(),
        piper_models_dir=_expand_path(os.getenv("PIPER_MODELS_DIR", "./models/piper"), base_dir=REPO_ROOT),
        whisper_model=os.getenv("WHISPER_MODEL", "small").strip(),
        whisper_compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "int8").strip(),
        stt_backend=os.getenv("STT_BACKEND", "local").strip().lower(),
        hinglish_swift_model=os.getenv("HINGLISH_SWIFT_MODEL", "MSpider3/whisper-hindi2hinglish-swift-ct2").strip(),
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_stt_model=os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo").strip(),
        groq_llm_model=os.getenv("GROQ_LLM_MODEL", "llama-3.3-70b-versatile").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
        vad_backend=os.getenv("VAD_BACKEND", "silero").strip().lower(),
        voice_temp_dir=_expand_path(os.getenv("VOICE_TEMP_DIR", "/tmp/muse-call/audio")),
        voice_loop_enabled=_parse_bool(os.getenv("VOICE_LOOP_ENABLED"), default=False),
        voice_loop_max_turns=max(1, min(int(os.getenv("VOICE_LOOP_MAX_TURNS", "4")), 10)),
        voice_loop_timeout_sec=max(1.5, float(os.getenv("VOICE_LOOP_TIMEOUT_SEC", "4.0"))),
        llm_callback_url=os.getenv("LLM_CALLBACK_URL", "").strip(),
        bark_server_url=os.getenv("BARK_SERVER_URL", "https://api.day.app").strip().rstrip("/"),
        bark_key=os.getenv("BARK_KEY", "").strip(),
        ephemeral_token_ttl_sec=int(os.getenv("EPHEMERAL_TOKEN_TTL_SEC", "300")),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        telegram_bridge_enabled=_parse_bool(os.getenv("TELEGRAM_BRIDGE_ENABLED"), default=False),
        inbound_enabled=_parse_bool(os.getenv("INBOUND_ENABLED"), default=False),
        inbound_greeting=os.getenv("INBOUND_GREETING", "हाँ बोलो, क्या काम है?").strip(),
        inbound_max_duration_sec=int(os.getenv("INBOUND_MAX_DURATION_SEC", "45")),
        inbound_webhook_url=os.getenv("INBOUND_WEBHOOK_URL", "").strip(),
        inbound_notify_telegram=_parse_bool(os.getenv("INBOUND_NOTIFY_TELEGRAM"), default=True),
        inbound_silence_eot_sec=float(os.getenv("INBOUND_SILENCE_EOT_SEC", "2.3")),
        inbound_min_voiced_sec=float(os.getenv("INBOUND_MIN_VOICED_SEC", "0.6")),
        inbound_watchdog_sec=max(15, int(os.getenv("INBOUND_WATCHDOG_SEC", "60"))),
        unacked_alert_minutes=max(0, int(os.getenv("UNACKED_ALERT_MINUTES", "15"))),
        idempotency_window_sec=max(0, int(os.getenv("IDEMPOTENCY_WINDOW_SEC", "300"))),
        context_ttl_sec=max(60, int(os.getenv("CONTEXT_TTL_SEC", "3600"))),
        default_reply_webhook=os.getenv("DEFAULT_REPLY_WEBHOOK", "").strip(),
        data_dir=_expand_path(os.getenv("MUSE_CALL_DATA_DIR", "./data"), base_dir=REPO_ROOT),
        guardrails_file=_expand_path(
            os.getenv("MUSE_CALL_GUARDRAILS_FILE", "./config/guardrails.yaml"),
            base_dir=REPO_ROOT,
        ),
    )
