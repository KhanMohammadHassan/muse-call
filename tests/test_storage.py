"""Unit tests for JSON/JSONL call storage and rate-limit history queries."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from muse_call.storage import CallRecord, CallStorage, validate_call_id, validate_webhook_url

IST = ZoneInfo("Asia/Kolkata")


def test_save_load_and_jsonl(tmp_path: Path) -> None:
    store = CallStorage(tmp_path / "data")
    rec = CallRecord(
        call_id="call-20261226-120000-deadbeef",
        conversation_id="conv-123",
        timestamp_ist="2026-12-26T12:00:00+05:30",
        urgency="urgent",
        route_used="sip_linphone",
        status="answered",
        transcript="Sounds good, go ahead.",
        duration_sec=14.2,
        fallback_sent=False,
        reason="allowed",
        message_preview="Deploy finished",
    )
    saved_path = store.save(rec)
    assert saved_path.exists()
    assert store.jsonl_path.exists()

    loaded = store.load(rec.call_id)
    assert loaded is not None
    assert loaded.transcript == "Sounds good, go ahead."
    assert loaded.duration_sec == 14.2
    assert store.load("call-nonexistent") is None


def test_recent_ring_timestamps_excludes_blocked_and_telegram(tmp_path: Path) -> None:
    store = CallStorage(tmp_path / "data")
    base = datetime(2026, 12, 26, 14, 0, tzinfo=IST)

    records = [
        CallRecord("c1", "v1", base.isoformat(), "urgent", "sip_linphone", "answered"),
        CallRecord("c2", "v2", (base + timedelta(minutes=1)).isoformat(), "normal", "telegram", "blocked"),
        CallRecord(
            "c3",
            "v3",
            (base + timedelta(minutes=2)).isoformat(),
            "urgent",
            "sip_linphone",
            "blocked_kill_switch",
        ),
        CallRecord("c4", "v4", (base + timedelta(minutes=15)).isoformat(), "urgent", "bark_webrtc", "unanswered"),
    ]
    for r in records:
        store.save(r)

    # Duplicate save of c1 without changing count
    store.save(records[0], append_log=True)

    ts = store.list_recent_ring_timestamps()
    assert len(ts) == 2


def test_validate_call_id_blocks_path_traversal() -> None:
    assert validate_call_id("call-2026_abc") == "call-2026_abc"
    for bad in ("../secret", "a/b", "bad id", ""):
        with pytest.raises(ValueError):
            validate_call_id(bad)


def test_validate_webhook_url() -> None:
    assert validate_webhook_url("http://100.64.0.20:9000/hook") is True
    assert validate_webhook_url("https://agent.example.ts.net/hook") is True
    assert validate_webhook_url("file:///etc/passwd") is False
    assert validate_webhook_url("ftp://example.com") is False
    assert validate_webhook_url("") is False


def test_stats_24h_and_prune_old_records(tmp_path: Path) -> None:
    import os
    store = CallStorage(tmp_path / "data")
    now = datetime(2026, 12, 26, 15, 0, tzinfo=IST)
    store.save(CallRecord("c-a", "v1", (now - timedelta(hours=1)).isoformat(), "urgent", "sip_linphone", "answered"))
    store.save(CallRecord("c-u", "v2", (now - timedelta(hours=2)).isoformat(), "urgent", "sip_linphone", "unanswered"))
    store.save(CallRecord("c-old", "v3", (now - timedelta(days=40)).isoformat(), "urgent", "sip_linphone", "failed"))

    stats = store.stats_24h(now=now)
    assert stats["total"] == 2
    assert stats["answered"] == 1
    assert stats["unanswered"] == 1
    assert stats["failed"] == 0

    old_file = store.calls_dir / "c-old.json"
    old_ts = (now - timedelta(days=40)).timestamp()
    os.utime(old_file, (old_ts, old_ts))
    assert store.prune_old_records(retention_days=30) == 1
    assert not old_file.exists()
    assert (store.calls_dir / "c-a.json").exists()


def test_list_calls_filters_and_since(tmp_path: Path) -> None:
    store = CallStorage(tmp_path / "data")
    base = datetime(2026, 12, 26, 15, 0, tzinfo=IST)
    store.save(CallRecord("c1", "v1", base.isoformat(), "urgent", "sip_linphone", "answered", transcript="ok"))
    store.save(CallRecord("c2", "inbound", (base + timedelta(minutes=1)).isoformat(), "urgent", "sip_inbound", "answered", transcript=""))
    store.save(CallRecord("c3", "inbound", (base + timedelta(minutes=2)).isoformat(), "urgent", "sip_inbound", "answered", transcript="check server status", metadata={"direction": "inbound"}))
    store.save(CallRecord("c4", "v4", (base + timedelta(minutes=3)).isoformat(), "urgent", "sip_linphone", "answered", transcript="sounds good"))

    all_recent = store.list_calls(limit=10)
    assert [r["call_id"] for r in all_recent] == ["c4", "c3", "c2", "c1"]

    inbound_tx = store.list_calls(direction="inbound", with_transcript=True)
    assert [r["call_id"] for r in inbound_tx] == ["c3"]
    assert inbound_tx[0]["transcript"] == "check server status"

    since_c2 = store.list_calls(since_call_id="c2")
    assert [r["call_id"] for r in since_c2] == ["c4", "c3"]


def test_ack_pending_and_clean_instruction(tmp_path: Path) -> None:
    from muse_call.storage import clean_spoken_instruction

    assert (
        clean_spoken_instruction("Update me about tracking. Hang up, hang up.")
        == "Update me about tracking"
    )
    assert (
        clean_spoken_instruction("Check server status, okay bye bye.")
        == "Check server status, okay"
    )
    assert (
        clean_spoken_instruction("Send summary, cut the call.")
        == "Send summary"
    )
    assert (
        clean_spoken_instruction("सर्वर चेक करो हैंग अप")
        == "सर्वर चेक करो"
    )
    assert (
        clean_spoken_instruction("टिकट बुक करो बाय")
        == "टिकट बुक करो"
    )

    store = CallStorage(tmp_path / "data")
    now = datetime(2026, 12, 26, 15, 0, tzinfo=IST)
    store.save(
        CallRecord(
            "c-in-1",
            "inbound",
            (now - timedelta(minutes=2)).isoformat(),
            "urgent",
            "sip_inbound",
            "answered",
            transcript="Check build status hang up, hang up",
            metadata={"direction": "inbound"},
        )
    )
    pending = store.list_calls(direction="inbound", with_transcript=True, pending_only=True)
    assert len(pending) == 1
    assert pending[0]["instruction"] == "Check build status"
    assert pending[0]["acked"] is False

    acked = store.ack("c-in-1", acked_by="agent-1")
    assert acked is not None
    assert acked.metadata["acked_by"] == "agent-1"
    assert store.list_calls(direction="inbound", with_transcript=True, pending_only=True) == []
    # Idempotent ack and stats_24h deduplication (should still count 1 call, not 2!)
    store.ack("c-in-1", acked_by="other")
    stats = store.stats_24h(now=now)
    assert stats["total"] == 1
    assert stats["answered"] == 1
    assert store.ack("missing-call") is None
