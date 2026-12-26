"""Unit tests for guardrails, auth, sanitization, and SIP allow-list."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from muse_call.config import validate_bind_host
from muse_call.guardrails import (
    GuardrailConfig,
    evaluate_call,
    is_in_quiet_hours,
    load_guardrail_config,
    sanitize_message,
    validate_sip_target,
    verify_bearer_token,
)

IST = ZoneInfo("Asia/Kolkata")
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "guardrails.yaml"


def test_load_default_guardrails_yaml() -> None:
    cfg = load_guardrail_config(CONFIG_PATH)
    assert cfg.timezone == "Asia/Kolkata"
    assert cfg.quiet_hours_enabled is False
    assert cfg.max_calls_per_hour == 0
    assert cfg.max_calls_per_day == 0
    assert cfg.min_cooldown_minutes == 0
    assert "normal" in cfg.ring_on_urgencies
    assert "urgent" in cfg.ring_on_urgencies
    assert cfg.allowed_sip_domain == "sip.linphone.org"
    assert cfg.max_transient_retries == 1


def test_zero_limits_mean_unlimited(tmp_path: Path) -> None:
    cfg = GuardrailConfig(
        quiet_hours_enabled=False,
        max_calls_per_hour=0,
        max_calls_per_day=0,
        min_cooldown_minutes=0,
    )
    now = datetime(2026, 12, 26, 2, 0, tzinfo=IST)
    recent = [now - timedelta(seconds=30), now - timedelta(minutes=1), now - timedelta(minutes=2)]
    d = evaluate_call(
        message="Retry call",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=tmp_path / "missing",
        now=now,
        recent_ring_timestamps=recent,
    )
    assert d.action == "allow_ring"


def test_verify_bearer_token_constant_time() -> None:
    assert verify_bearer_token("Bearer supersecret", "supersecret") is True
    assert verify_bearer_token("bearer supersecret", "supersecret") is True
    assert verify_bearer_token("Bearer wrong", "supersecret") is False
    assert verify_bearer_token("Basic supersecret", "supersecret") is False
    assert verify_bearer_token(None, "supersecret") is False
    assert verify_bearer_token("Bearer <PLACEHOLDER>", "<PLACEHOLDER>") is False
    assert verify_bearer_token("Bearer anything", "") is False


def test_validate_bind_host_blocks_wildcards() -> None:
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    assert validate_bind_host("100.64.0.10") == "100.64.0.10"
    for bad in ("0.0.0.0", "::", "[::]", ""):
        with pytest.raises(ValueError):
            validate_bind_host(bad)


def test_sanitize_message_strips_control_and_caps_length() -> None:
    raw = "Build\x00\x07 finished\n\twith  2   errors\r\n"
    assert sanitize_message(raw, max_length=100) == "Build finished with 2 errors"
    assert sanitize_message("a" * 2000, max_length=1000) == "a" * 1000
    assert sanitize_message("\x00\n\t ") == ""


def test_sip_allow_list_strictly_locks_to_khan() -> None:
    assert (
        validate_sip_target("sip:khan@sip.linphone.org", "khan", "sip.linphone.org")
        == "sip:khan@sip.linphone.org"
    )
    assert (
        validate_sip_target("sip:khan@sip.linphone.org;transport=tls", "khan", "sip.linphone.org")
        == "sip:khan@sip.linphone.org"
    )
    assert (
        validate_sip_target("khan@SIP.LINPHONE.ORG", "khan", "sip.linphone.org")
        == "sip:khan@sip.linphone.org"
    )
    bad_targets = [
        "sip:other@sip.linphone.org",
        "sip:+919876543210@sip.linphone.org",
        "sip:khan@evil.example.com",
        "sip:khan@sip.linphone.org;evil=1",
        "sip:khan@sip.linphone.org\r\ndial evil",
        "+919876543210",
        "",
    ]
    for target in bad_targets:
        with pytest.raises(ValueError):
            validate_sip_target(target, "khan", "sip.linphone.org")


def test_quiet_hours_overnight_wrap() -> None:
    assert is_in_quiet_hours(datetime(2026, 12, 26, 23, 0, tzinfo=IST), "23:00", "07:30", IST)
    assert is_in_quiet_hours(datetime(2026, 12, 26, 2, 15, tzinfo=IST), "23:00", "07:30", IST)
    assert is_in_quiet_hours(datetime(2026, 12, 26, 7, 29, tzinfo=IST), "23:00", "07:30", IST)
    assert not is_in_quiet_hours(datetime(2026, 12, 26, 7, 30, tzinfo=IST), "23:00", "07:30", IST)
    assert not is_in_quiet_hours(datetime(2026, 12, 26, 14, 0, tzinfo=IST), "23:00", "07:30", IST)
    assert not is_in_quiet_hours(datetime(2026, 12, 26, 22, 59, tzinfo=IST), "23:00", "07:30", IST)


def test_evaluate_call_kill_switch_file_and_flag(tmp_path: Path) -> None:
    cfg = GuardrailConfig()
    ks = tmp_path / ".muse-call-disabled"
    now = datetime(2026, 12, 26, 12, 0, tzinfo=IST)

    # Disabled env flag
    d1 = evaluate_call(
        message="hi",
        urgency="urgent",
        override_quiet_hours=True,
        config=cfg,
        enabled=False,
        kill_switch_file=ks,
        now=now,
    )
    assert d1.action == "block"
    assert d1.status == "blocked_kill_switch"

    # Kill-switch file present
    ks.write_text("stop", encoding="utf-8")
    d2 = evaluate_call(
        message="hi",
        urgency="urgent",
        override_quiet_hours=True,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=now,
    )
    assert d2.action == "block"
    assert d2.status == "blocked_kill_switch"


def test_evaluate_call_normal_urgency_skips_ring(tmp_path: Path) -> None:
    cfg = GuardrailConfig()
    d = evaluate_call(
        message="Daily summary ready",
        urgency="normal",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=tmp_path / "missing",
        now=datetime(2026, 12, 26, 12, 0, tzinfo=IST),
    )
    assert d.action == "fallback_telegram"
    assert d.reason == "normal_urgency"


def test_evaluate_call_quiet_hours_and_override(tmp_path: Path) -> None:
    cfg = GuardrailConfig()
    late = datetime(2026, 12, 26, 23, 45, tzinfo=IST)
    ks = tmp_path / "missing"

    d_blocked = evaluate_call(
        message="Server warning",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=late,
    )
    assert d_blocked.action == "fallback_telegram"
    assert d_blocked.reason == "quiet_hours"

    d_override = evaluate_call(
        message="Server warning",
        urgency="urgent",
        override_quiet_hours=True,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=late,
    )
    assert d_override.action == "allow_ring"


def test_evaluate_call_rate_limits_and_cooldown(tmp_path: Path) -> None:
    cfg = GuardrailConfig()
    ks = tmp_path / "missing"
    now = datetime(2026, 12, 26, 15, 0, tzinfo=IST)

    # Cooldown: last call 5 min ago
    d_cd = evaluate_call(
        message="Alert",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=now,
        recent_ring_timestamps=[now - timedelta(minutes=5)],
    )
    assert d_cd.action == "fallback_telegram"
    assert d_cd.reason == "cooldown"

    # Hourly limit: 2 calls in last hour (both past cooldown)
    d_hr = evaluate_call(
        message="Alert",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=now,
        recent_ring_timestamps=[now - timedelta(minutes=45), now - timedelta(minutes=20)],
    )
    assert d_hr.action == "fallback_telegram"
    assert d_hr.reason == "rate_limit_hour"

    # Daily limit: 6 calls today, all older than 1 hour
    earlier = [now - timedelta(hours=h) for h in (2, 3, 4, 5, 6, 7)]
    d_day = evaluate_call(
        message="Alert",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=now,
        recent_ring_timestamps=earlier,
    )
    assert d_day.action == "fallback_telegram"
    assert d_day.reason == "rate_limit_day"

    # Calls from yesterday do not block today
    yesterday = [now - timedelta(days=1, hours=h) for h in range(6)]
    d_ok = evaluate_call(
        message="Alert",
        urgency="urgent",
        override_quiet_hours=False,
        config=cfg,
        enabled=True,
        kill_switch_file=ks,
        now=now,
        recent_ring_timestamps=yesterday,
    )
    assert d_ok.action == "allow_ring"
