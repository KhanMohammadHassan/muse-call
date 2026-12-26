"""Unit tests for v1.3.0 features: earcons, silence EOT, ghost filter, idempotency,
unacked sweeper, context/brief, edge voice loop, dashboard, MCP server, pluggable STT.
"""

from __future__ import annotations

import json
import struct
import wave
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from muse_call.api import check_patch_integrity, create_app
from muse_call.config import Settings
from muse_call.dashboard import render_dashboard_html
from muse_call.mcp_server import handle_rpc_message
from muse_call.storage import AgentContextStore, CallRecord, CallStorage
from muse_call.voice_loop import EdgeVoiceBrain, brief_text_from_context
from muse_call.voice_pipeline import (
    VoicePipeline,
    concat_pcm_wavs,
    contains_brief_request,
    detect_trailing_silence_after_speech,
    ensure_earcons,
    measure_voiced_duration_sec,
)

IST = ZoneInfo("Asia/Kolkata")


def _write_wav(path: Path, segments: list[tuple[int, float]], sr: int = 16000) -> Path:
    """Write mono pcm_s16le WAV from (amplitude, duration_sec) tuples."""
    frames = bytearray()
    for amp, dur in segments:
        n = int(sr * dur)
        sample = max(-32767, min(32767, amp))
        frames.extend(struct.pack("<h", sample) * n)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return path


def test_earcons_and_concat(tmp_path: Path) -> None:
    ec = ensure_earcons(tmp_path / "audio")
    assert set(ec.keys()) == {"listen", "ack", "error"}
    for p in ec.values():
        assert p.exists() and p.stat().st_size > 100
        with wave.open(str(p), "rb") as wf:
            assert wf.getnchannels() == 1 and wf.getframerate() == 16000

    out = concat_pcm_wavs([ec["listen"], ec["ack"]], tmp_path / "joined.wav", sample_rate=16000)
    assert out.exists() and out.stat().st_size > ec["listen"].stat().st_size


def test_voiced_duration_and_silence_eot(tmp_path: Path) -> None:
    silent = _write_wav(tmp_path / "silent.wav", [(0, 3.0)])
    assert measure_voiced_duration_sec(silent) == 0.0
    assert detect_trailing_silence_after_speech(silent) is False

    short_click = _write_wav(tmp_path / "click.wav", [(3000, 0.1), (0, 3.0)])
    assert measure_voiced_duration_sec(short_click) < 0.3
    assert detect_trailing_silence_after_speech(short_click, speech_min_ms=350, silence_sec=2.3) is False

    mid_pause = _write_wav(tmp_path / "pause.wav", [(3000, 1.0), (0, 0.8)])
    assert measure_voiced_duration_sec(mid_pause) >= 0.9
    assert detect_trailing_silence_after_speech(mid_pause, speech_min_ms=350, silence_sec=2.3) is False

    done_speaking = _write_wav(tmp_path / "done.wav", [(3000, 0.6), (0, 2.5)])
    assert detect_trailing_silence_after_speech(done_speaking, speech_min_ms=350, silence_sec=2.3) is True


def test_contains_brief_request() -> None:
    assert contains_brief_request("brief me") is True
    assert contains_brief_request("Hey, give me a status update") is True
    assert contains_brief_request("आज का अपडेट बताओ") is True
    assert contains_brief_request("Remind me to call John") is False


def test_idempotency_unacked_alert_and_context(tmp_path: Path) -> None:
    store = CallStorage(tmp_path / "data")
    now = datetime(2026, 12, 26, 17, 0, tzinfo=IST)
    rec = CallRecord(
        "c-idem-1",
        "conv-1",
        (now - timedelta(minutes=2)).isoformat(),
        "urgent",
        "sip_linphone",
        "answered",
        metadata={"idempotency_key": "req-abc-1"},
    )
    store.save(rec)
    found = store.find_recent_by_idempotency_key("req-abc-1", window_sec=300, now=now)
    assert found is not None and found.call_id == "c-idem-1"
    assert store.find_recent_by_idempotency_key("req-abc-1", window_sec=60, now=now) is None

    old_in = CallRecord(
        "c-unack-1",
        "inbound",
        (now - timedelta(minutes=20)).isoformat(),
        "urgent",
        "sip_inbound",
        "answered",
        transcript="Check deploys",
        metadata={"direction": "inbound"},
    )
    store.save(old_in)
    due = store.list_unacked_for_alert(older_than_minutes=15, now=now)
    assert [d["call_id"] for d in due] == ["c-unack-1"]
    store.mark_unacked_alerted("c-unack-1")
    assert store.list_unacked_for_alert(older_than_minutes=15, now=now) == []

    ctx_store = AgentContextStore(tmp_path / "data")
    saved = ctx_store.save(summary="CI green, 1 PR waiting.", tasks=["Merge PR #42"], persona="Brief", ttl_sec=600)
    assert saved["expired"] is False
    loaded = ctx_store.load()
    assert loaded is not None and "Merge PR 42" in brief_text_from_context(loaded)
    assert "No fresh context" in brief_text_from_context({**loaded, "expired": True})


def test_edge_voice_brain_parse_cap_and_degrade(tmp_path: Path) -> None:
    cfg = Settings(data_dir=tmp_path / "data", groq_api_key="test-key", voice_loop_enabled=True)
    brain = EdgeVoiceBrain(cfg)
    long_reply = " ".join(f"word{i}" for i in range(40))
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "roman_transcript": "Kal deploy karna hai",
                            "spoken_reply": long_reply,
                            "action_items": ["deploy tomorrow"],
                            "end_call": False,
                        }
                    )
                }
            }
        ]
    }
    with patch("muse_call.voice_loop.httpx.post", return_value=mock_resp):
        turn = brain.run_turn(transcript="kal deploy", context={"summary": "ok"})
    assert turn.degraded is False
    assert turn.roman_transcript == "Kal deploy karna hai"
    assert len(turn.spoken_reply.split()) <= 25
    assert turn.action_items == ["deploy tomorrow"]

    with patch("muse_call.voice_loop.httpx.post", side_effect=RuntimeError("429")):
        fallback = brain.run_turn(transcript="hello")
    assert fallback.degraded is True
    assert fallback.end_call is True


def test_pluggable_stt_groq_and_fallback(tmp_path: Path) -> None:
    wav = _write_wav(tmp_path / "in.wav", [(2000, 0.8)])
    cfg = Settings(
        data_dir=tmp_path / "data",
        voice_temp_dir=tmp_path / "audio",
        stt_backend="groq",
        groq_api_key="gsk-test",
    )
    vp = VoicePipeline(cfg)
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"text": "Mujhe text karo hi"}
    with (
        patch("muse_call.voice_pipeline.convert_wav_for_stt", side_effect=lambda src, dst, sample_rate=16000: dst.write_bytes(src.read_bytes())),
        patch("httpx.post", return_value=mock_resp),
    ):
        assert vp.transcribe_file(wav) == "Mujhe text karo hi"
        assert vp.last_stt_info["backend"] == "groq"

    with (
        patch("muse_call.voice_pipeline.convert_wav_for_stt", side_effect=lambda src, dst, sample_rate=16000: dst.write_bytes(src.read_bytes())),
        patch("httpx.post", side_effect=RuntimeError("timeout")),
        patch.object(vp, "_transcribe_local_whisper", return_value="fallback text"),
    ):
        assert vp.transcribe_file(wav) == "fallback text"


def test_dashboard_no_cdn_and_mcp_protocol() -> None:
    html = render_dashboard_html()
    assert "muse-call Console" in html
    assert "http://" not in html and "https://" not in html
    assert "sessionStorage" in html

    init = handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init is not None and init["result"]["serverInfo"]["name"] == "muse-call"

    tools = handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {"call_owner", "get_pending_instructions", "ack_instruction", "update_voice_context", "get_health"} == names

    with patch("muse_call.mcp_server._api_request", return_value={"ok": True}):
        res = handle_rpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_health", "arguments": {}}}
        )
    assert res["result"]["isError"] is False


def test_api_v13_endpoints_and_idempotency(tmp_path: Path) -> None:
    cfg = Settings(
        data_dir=tmp_path / "data",
        voice_temp_dir=tmp_path / "audio",
        kill_switch_file=tmp_path / "disabled",
        api_bearer_token="tok-123",
        agent_sip_user="agent",
        agent_sip_password="pw",
        khan_sip_user="owner",
        inbound_enabled=False,
    )
    app = create_app(cfg)
    client = TestClient(app)
    hdr = {"Authorization": "Bearer tok-123"}

    assert client.get("/dashboard").status_code == 200
    assert client.get("/context").status_code == 401
    assert client.post("/context", json={"summary": "All green"}, headers=hdr).status_code == 200
    assert client.get("/context", headers=hdr).json()["context"]["summary"] == "All green"

    assert client.post("/kill-switch", json={"enabled": True}).status_code == 401
    assert client.post("/kill-switch", json={"enabled": True}, headers=hdr).json()["kill_switch_active"] is True
    assert cfg.kill_switch_file.exists()
    assert client.post("/kill-switch", json={"enabled": False}, headers=hdr).json()["kill_switch_active"] is False
    assert not cfg.kill_switch_file.exists()

    # Pre-save an idempotent call and verify replay skips dialing
    existing = CallRecord(
        "c-existing",
        "conv-x",
        datetime.now(IST).isoformat(timespec="seconds"),
        "urgent",
        "sip_linphone",
        "answered",
        transcript="Already done",
        metadata={"idempotency_key": "idem-999"},
    )
    app.state.storage.save(existing)
    replay = client.post(
        "/call",
        json={"message": "Repeat?", "urgency": "urgent", "idempotency_key": "idem-999"},
        headers=hdr,
    )
    assert replay.status_code == 200
    assert replay.json()["call_id"] == "c-existing"
    assert replay.json()["idempotent_replay"] is True


def test_patch_integrity_helper(tmp_path: Path) -> None:
    import hashlib

    bin_dir = tmp_path / "baresip" / "bin"
    lib_dir = tmp_path / "baresip" / "lib"
    bin_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    fake_bin = bin_dir / "baresip"
    fake_bin.write_text("#!/bin/sh\n")
    fake_lib = lib_dir / "libre.so"
    fake_lib.write_bytes(b"patched-libre")
    sha = hashlib.sha256(b"patched-libre").hexdigest()
    (tmp_path / "baresip" / "PATCHES.json").write_text(
        json.dumps({"patches": ["libre-sips-route.patch"], "files": {"lib/libre.so": sha}})
    )
    with patch("muse_call.api.detect_baresip_binary", return_value=str(fake_bin)):
        assert check_patch_integrity()["ok"] is True
        fake_lib.write_bytes(b"tampered")
        assert check_patch_integrity()["ok"] is False
