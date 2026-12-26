"""Guardrails, security checks, and SIP allow-list enforcement for muse-call."""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

import yaml

# Matches ASCII control characters except space (0x20)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
# Safe SIP user chars (RFC 3261 user subset, excluding shell/param delimiters)
_SIP_USER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SIP_URI_RE = re.compile(
    r"^(?:sip:)?([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+)(?:;transport=(?:tls|TLS))?$"
)

DecisionAction = Literal["allow_ring", "fallback_telegram", "block", "reject"]


@dataclass(frozen=True)
class GuardrailConfig:
    timezone: str = "Asia/Kolkata"
    quiet_hours_enabled: bool = True
    quiet_start: str = "23:00"
    quiet_end: str = "07:30"
    max_calls_per_hour: int = 2
    max_calls_per_day: int = 6
    min_cooldown_minutes: int = 10
    allowed_urgencies: tuple[str, ...] = ("urgent", "normal")
    ring_on_urgencies: tuple[str, ...] = ("urgent",)
    allowed_sip_domain: str = "sip.linphone.org"
    ring_timeout_seconds: int = 30
    max_transient_retries: int = 1
    max_message_length: int = 1000
    max_turn_seconds: int = 25
    silence_timeout_seconds: float = 2.5
    max_turns: int = 3
    sample_rate: int = 16000
    bark_on_sip_failure: bool = True
    telegram_on_unanswered: bool = True
    telegram_on_quiet_hours: bool = True
    telegram_on_rate_limit: bool = True
    telegram_on_normal: bool = True

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class GuardrailDecision:
    action: DecisionAction
    reason: str
    status: str
    sanitized_message: str
    detail: str = ""


def load_guardrail_config(path: Path) -> GuardrailConfig:
    """Load and validate config/guardrails.yaml."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    qh = raw.get("quiet_hours", {}) or {}
    rl = raw.get("rate_limits", {}) or {}
    urg = raw.get("urgency", {}) or {}
    sip = raw.get("sip", {}) or {}
    msg = raw.get("message", {}) or {}
    voice = raw.get("voice", {}) or {}
    fb = raw.get("fallback", {}) or {}

    return GuardrailConfig(
        timezone=str(raw.get("timezone", "Asia/Kolkata")),
        quiet_hours_enabled=bool(qh.get("enabled", True)),
        quiet_start=str(qh.get("start", "23:00")),
        quiet_end=str(qh.get("end", "07:30")),
        max_calls_per_hour=int(rl.get("max_calls_per_hour", 2)),
        max_calls_per_day=int(rl.get("max_calls_per_day", 6)),
        min_cooldown_minutes=int(rl.get("min_cooldown_minutes", 10)),
        allowed_urgencies=tuple(str(u).lower() for u in urg.get("allowed_values", ["urgent", "normal"])),
        ring_on_urgencies=tuple(str(u).lower() for u in urg.get("ring_on", ["urgent"])),
        allowed_sip_domain=str(sip.get("allowed_domain", "sip.linphone.org")).lower(),
        ring_timeout_seconds=int(sip.get("ring_timeout_seconds", 30)),
        max_transient_retries=min(int(sip.get("max_transient_retries", 1)), 1),
        max_message_length=int(msg.get("max_length", 1000)),
        max_turn_seconds=int(voice.get("max_turn_seconds", 25)),
        silence_timeout_seconds=float(voice.get("silence_timeout_seconds", 2.5)),
        max_turns=int(voice.get("max_turns", 3)),
        sample_rate=int(voice.get("sample_rate", 16000)),
        bark_on_sip_failure=bool(fb.get("bark_on_sip_failure", True)),
        telegram_on_unanswered=bool(fb.get("telegram_on_unanswered", True)),
        telegram_on_quiet_hours=bool(fb.get("telegram_on_quiet_hours", True)),
        telegram_on_rate_limit=bool(fb.get("telegram_on_rate_limit", True)),
        telegram_on_normal=bool(fb.get("telegram_on_normal", True)),
    )


def verify_bearer_token(authorization_header: str | None, expected_token: str) -> bool:
    """Constant-time validation for Authorization: Bearer <token>."""
    if not expected_token or (expected_token.startswith("<") and expected_token.endswith(">")):
        return False
    if not authorization_header:
        return False
    parts = authorization_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8"))


def sanitize_message(text: str, max_length: int = 1000) -> str:
    """Strip control characters, collapse whitespace, and cap length."""
    if not isinstance(text, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", text)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


def validate_sip_target(target_uri: str, allowed_user: str, allowed_domain: str = "sip.linphone.org") -> str:
    """Strictly allow dialing ONLY <allowed_user>@<allowed_domain>.

    Raises ValueError for any other URI, PSTN number, or injection attempt.
    Returns normalized URI without transport parameter: sip:<user>@<domain>.
    """
    user_clean = (allowed_user or "").strip()
    domain_clean = (allowed_domain or "").strip().lower()
    if not _SIP_USER_RE.fullmatch(user_clean):
        raise ValueError("Configured KHAN_SIP_USER is invalid or missing.")
    if not domain_clean or "@" in domain_clean or "/" in domain_clean or ";" in domain_clean:
        raise ValueError("Configured SIP domain is invalid.")

    raw = (target_uri or "").strip()
    match = _SIP_URI_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Blocked invalid or unsafe SIP target: {raw!r}")

    target_user, target_domain = match.group(1), match.group(2).lower()
    if target_user != user_clean or target_domain != domain_clean:
        raise ValueError(
            f"SIP target {target_user}@{target_domain} is not on the strict allow-list "
            f"({user_clean}@{domain_clean})."
        )
    return f"sip:{user_clean}@{domain_clean}"


def is_kill_switch_active(enabled: bool, kill_switch_file: Path) -> bool:
    """Return True if calling is disabled by env flag or kill-switch file."""
    return (not enabled) or kill_switch_file.expanduser().exists()


def _parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time value: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range HH:MM time value: {value!r}")
    return time(hour=hour, minute=minute)


def is_in_quiet_hours(now: datetime, start_hhmm: str, end_hhmm: str, tz: ZoneInfo) -> bool:
    """Return True if `now` falls inside [start_hhmm, end_hhmm) in `tz`."""
    local_now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=tz)
    current = local_now.time()
    start = _parse_hhmm(start_hhmm)
    end = _parse_hhmm(end_hhmm)
    if start == end:
        return False
    if start < end:
        return start <= current < end
    # Wraps across midnight (e.g., 23:00 -> 07:30)
    return current >= start or current < end


def evaluate_call(
    *,
    message: str,
    urgency: str,
    override_quiet_hours: bool,
    config: GuardrailConfig,
    enabled: bool,
    kill_switch_file: Path,
    now: datetime | None = None,
    recent_ring_timestamps: Iterable[datetime] = (),
) -> GuardrailDecision:
    """Evaluate all safety guardrails before placing a call."""
    current = now if now is not None else datetime.now(config.tz)
    local_now = current.astimezone(config.tz) if current.tzinfo else current.replace(tzinfo=config.tz)

    # 1. Kill switch always wins — blocks ringing and reports blocked_kill_switch.
    if is_kill_switch_active(enabled=enabled, kill_switch_file=kill_switch_file):
        return GuardrailDecision(
            action="block",
            reason="kill_switch",
            status="blocked_kill_switch",
            sanitized_message=sanitize_message(message, config.max_message_length),
            detail="Calling is disabled via kill switch or MUSE_CALL_ENABLED=false.",
        )

    # 2. Message sanitization
    sanitized = sanitize_message(message, config.max_message_length)
    if not sanitized:
        return GuardrailDecision(
            action="reject",
            reason="empty_message",
            status="failed",
            sanitized_message="",
            detail="Message is empty after stripping control characters.",
        )

    # 3. Urgency validation
    norm_urgency = (urgency or "normal").strip().lower()
    if norm_urgency not in config.allowed_urgencies:
        return GuardrailDecision(
            action="reject",
            reason="invalid_urgency",
            status="failed",
            sanitized_message=sanitized,
            detail=f"Urgency must be one of {config.allowed_urgencies}.",
        )

    # 4. Urgency gating: normal skips ringing and sends async Telegram directly
    if norm_urgency not in config.ring_on_urgencies:
        return GuardrailDecision(
            action="fallback_telegram",
            reason="normal_urgency",
            status="blocked",
            sanitized_message=sanitized,
            detail="Normal urgency skips ringing and uses async Telegram fallback.",
        )

    # 5. Quiet hours check
    if config.quiet_hours_enabled and not override_quiet_hours:
        if is_in_quiet_hours(local_now, config.quiet_start, config.quiet_end, config.tz):
            return GuardrailDecision(
                action="fallback_telegram",
                reason="quiet_hours",
                status="blocked",
                sanitized_message=sanitized,
                detail=f"Quiet hours active ({config.quiet_start}-{config.quiet_end} {config.timezone}).",
            )

    # 6. Rate limits (cooldown, hourly cap, daily cap in configured timezone)
    localized_history = sorted(
        (ts.astimezone(config.tz) if ts.tzinfo else ts.replace(tzinfo=config.tz))
        for ts in recent_ring_timestamps
        if ts <= local_now + timedelta(seconds=5)
    )

    if localized_history and config.min_cooldown_minutes > 0:
        most_recent = localized_history[-1]
        cooldown_cutoff = local_now - timedelta(minutes=config.min_cooldown_minutes)
        if most_recent > cooldown_cutoff:
            remaining_sec = int((most_recent - cooldown_cutoff).total_seconds())
            return GuardrailDecision(
                action="fallback_telegram",
                reason="cooldown",
                status="blocked",
                sanitized_message=sanitized,
                detail=f"Cooldown active; retry allowed in ~{max(remaining_sec, 1)}s.",
            )

    if config.max_calls_per_hour > 0:
        hour_cutoff = local_now - timedelta(hours=1)
        calls_last_hour = sum(1 for ts in localized_history if ts >= hour_cutoff)
        if calls_last_hour >= config.max_calls_per_hour:
            return GuardrailDecision(
                action="fallback_telegram",
                reason="rate_limit_hour",
                status="blocked",
                sanitized_message=sanitized,
                detail=f"Hourly limit reached ({calls_last_hour}/{config.max_calls_per_hour}).",
            )

    if config.max_calls_per_day > 0:
        today_ist = local_now.date()
        calls_today = sum(1 for ts in localized_history if ts.date() == today_ist)
        if calls_today >= config.max_calls_per_day:
            return GuardrailDecision(
                action="fallback_telegram",
                reason="rate_limit_day",
                status="blocked",
                sanitized_message=sanitized,
                detail=f"Daily limit reached ({calls_today}/{config.max_calls_per_day}).",
            )

    return GuardrailDecision(
        action="allow_ring",
        reason="allowed",
        status="pending",
        sanitized_message=sanitized,
        detail="All guardrails passed.",
    )
