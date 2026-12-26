"""Unit tests for API auth, guardrails routing, netstrings, VAD, Bark, and Telegram."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from muse_call.api import create_app
from muse_call.bark_backup import EphemeralTokenStore, send_bark_critical_alert
from muse_call.config import Settings
from muse_call.sip_client import (
    BaresipController,
    NetstringDecoder,
    SipCallResult,
    audit_baresip_modules,
    encode_netstring,
    ensure_silence_wav,
    render_baresip_config,
)
from muse_call.telegram_fallback import send_telegram_fallback
from muse_call.voice_pipeline import (
    EnergyVADBackend,
    SndfileDumpTailer,
    collect_speech_turn,
    get_wav_duration_seconds,
    write_pcm_wav,
)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    guardrails = Path(__file__).resolve().parents[1] / "config" / "guardrails.yaml"
    defaults = dict(
        enabled=True,
        kill_switch_file=tmp_path / ".muse-call-disabled",
        api_host="127.0.0.1",
        api_port=8765,
        tailscale_host="agent.example.ts.net",
        api_bearer_token="test-secret-token-12345",
        sip_domain="sip.linphone.org",
        agent_sip_user="muse_agent",
        agent_sip_password="agent-pass-not-real",
        khan_sip_user="khan_user",
        baresip_config_dir=tmp_path / "baresip",
        voice_temp_dir=tmp_path / "audio",
        piper_models_dir=tmp_path / "models",
        bark_key="bark-key-dummy",
        telegram_bot_token="tg-token-dummy",
        telegram_chat_id="123456",
        data_dir=tmp_path / "data",
        guardrails_file=guardrails,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_netstring_round_trip() -> None:
    msg1 = json.dumps({"command": "dial", "params": "sip:khan@sip.linphone.org"}).encode()
    msg2 = json.dumps({"event": "CALL_ESTABLISHED"}).encode()
    stream = encode_netstring(msg1) + encode_netstring(msg2)

    dec = NetstringDecoder()
    # Feed byte-by-byte / chunked
    out = []
    out.extend(dec.feed(stream[:10]))
    out.extend(dec.feed(stream[10:]))
    assert out == [msg1, msg2]


def test_render_baresip_config_permissions_and_loopback(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    cfg_path, acc_path = render_baresip_config(settings)
    cfg_text = cfg_path.read_text(encoding="utf-8")
    acc_text = acc_path.read_text(encoding="utf-8")

    active_lines = [ln for ln in cfg_text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    active_text = "\n".join(active_lines)
    assert "ctrl_tcp_listen         127.0.0.1:4444" in active_text
    assert "sip_verify_server       yes" in active_text
    assert "ausine.so" not in active_text
    assert "aubridge.so" not in active_text
    assert "silence.wav" in active_text
    assert "mediaenc=srtp-mand" in acc_text
    assert "medianat=ice" in acc_text
    assert "stun.l.google.com:19302" in acc_text
    assert "transport=tls" in acc_text
    assert "muse_agent" in acc_text
    # Ensure accounts file is chmod 600
    assert (acc_path.stat().st_mode & 0o777) == 0o600

    # Configurable SIP_MEDIAENC works (e.g., opportunistic srtp for 488 diagnostics)
    s2 = _make_settings(tmp_path, sip_mediaenc="srtp")
    _, acc_path2 = render_baresip_config(s2)
    assert "mediaenc=srtp;" in acc_path2.read_text(encoding="utf-8")


def test_silence_wav_and_sndfile_tailer(tmp_path: Path) -> None:
    sil = ensure_silence_wav(tmp_path / "silence.wav", duration_sec=1.0, sample_rate=8000)
    assert sil.exists()
    assert abs(get_wav_duration_seconds(sil) - 1.0) < 0.05

    sample_wav = tmp_path / "dump-1-dec.wav"
    pcm = struct.pack("<100h", *([123] * 100))
    write_pcm_wav(pcm, sample_wav, sample_rate=8000)

    tailer = SndfileDumpTailer(sample_wav, start_at_beginning=True)
    chunk1 = tailer.read_chunk(60)
    chunk2 = tailer.read_chunk(500)
    chunk3 = tailer.read_chunk(500)
    assert chunk1 + chunk2 == pcm
    assert chunk3 == b""


@pytest.mark.anyio
async def test_play_wav_and_rearm_silence(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    ctrl = BaresipController(settings)
    sent: list[tuple[str, str]] = []

    async def _fake_send(cmd: str, params: str = "", token: str | None = None) -> None:
        sent.append((cmd, params))

    ctrl.send_command = _fake_send  # type: ignore[method-assign]
    tts = tmp_path / "tts.wav"
    sil = tmp_path / "silence.wav"
    await ctrl.play_wav_and_rearm_silence(tts, silence_wav=sil, duration_sec=0.1, guard_margin_sec=0.05)
    assert sent == [("ausrc", f"aufile,{tts}"), ("ausrc", f"aufile,{sil}")]


def test_energy_vad_and_turn_collection() -> None:
    vad = EnergyVADBackend(rms_threshold=500.0)
    silent = struct.pack("<480h", *([0] * 480))
    loud = struct.pack("<480h", *([2000] * 480))

    assert not vad.is_speech(silent)
    assert vad.is_speech(loud)

    # 2 silent, 3 loud, 100 silent (should stop after silence timeout ~0.3s = 10 frames)
    frames = [silent] * 2 + [loud] * 3 + [silent] * 100
    pcm, heard = collect_speech_turn(
        frames, vad, sample_rate=16000, frame_duration_ms=30, silence_timeout_sec=0.3, max_turn_sec=5.0
    )
    assert heard is True
    assert len(pcm) == (3 + 10) * len(silent)


def test_ephemeral_token_store() -> None:
    store = EphemeralTokenStore(ttl_sec=60)
    tok = store.issue("call-1")
    assert store.verify("call-1", tok) is True
    assert store.verify("call-1", "wrong") is False
    assert store.verify("call-2", tok) is False


@pytest.mark.anyio
async def test_bark_and_telegram_mocked(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    class _FakeResp:
        def __init__(self, status_code: int = 200) -> None:
            self.status_code = status_code

    with patch("muse_call.bark_backup.httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeResp(200))) as post_mock:
        res = await send_bark_critical_alert(settings, call_id="call-1", message="Disk full", talk_token="tok-abc")
        assert res["ok"] is True
        sent_json = post_mock.call_args.kwargs["json"]
        assert sent_json["level"] == "critical"
        assert sent_json["call"] == "1"
        assert "call_id=call-1" in sent_json["url"]

    with patch("muse_call.telegram_fallback.httpx.AsyncClient.post", new=AsyncMock(return_value=_FakeResp(200))) as tg_mock:
        res_tg = await send_telegram_fallback(settings, message="Daily report", reason="normal_urgency")
        assert res_tg["ok"] is True
        assert res_tg["text_sent"] is True
        assert res_tg["voice_sent"] is False
        assert tg_mock.call_count == 1


def test_api_health_auth_killswitch_and_sip_routing(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_rx = tmp_path / "rx.wav"
    fake_rx.write_bytes(b"RIFF" + b"\x00" * 100)
    fake_sip = AsyncMock()
    fake_sip.get_registration_status.return_value = {"configured": True, "registered": False, "mode": "on_demand", "ready": True}
    fake_sip.place_call.return_value = SipCallResult(
        status="answered",
        duration_sec=9.5,
        events=["CALL_ESTABLISHED"],
        rx_audio_path=fake_rx,
    )
    fake_voice = AsyncMock()
    fake_voice.is_tts_ready = lambda: False
    fake_voice.transcribe_file = lambda path: "Deploy approved"

    app = create_app(settings, sip_controller=fake_sip, voice_pipeline=fake_voice)
    client = TestClient(app)
    auth = {"Authorization": f"Bearer {settings.api_bearer_token}"}

    # /health never leaks secrets
    h = client.get("/health")
    assert h.status_code == 200
    body_text = h.text
    assert settings.api_bearer_token not in body_text
    assert settings.agent_sip_password not in body_text
    assert settings.bark_key not in body_text
    assert settings.telegram_bot_token not in body_text

    # Mutating & read endpoints require Bearer auth
    assert client.post("/call", json={"message": "hi"}).status_code == 401
    assert client.get("/calls/call-missing").status_code == 401

    # Normal urgency now rings Khan's iPhone directly (per owner preference)
    r_norm = client.post("/call", json={"message": "Status normal", "urgency": "normal"}, headers=auth)
    assert r_norm.status_code == 200
    data = r_norm.json()
    assert data["route_used"] == "sip_linphone"
    assert data["status"] == "answered"
    assert fake_sip.place_call.call_count == 1
    fake_sip.place_call.reset_mock()

    # Urgent call places SIP call strictly to Khan
    r_urg = client.post(
        "/call",
        json={"message": "Build failed", "urgency": "urgent", "override_quiet_hours": True},
        headers=auth,
    )
    assert r_urg.status_code == 200
    urg_data = r_urg.json()
    assert urg_data["status"] == "answered"
    assert urg_data["route_used"] == "sip_linphone"
    assert urg_data["transcript"] == "Deploy approved"
    fake_sip.place_call.assert_called_once()
    called_uri = fake_sip.place_call.call_args.args[0]
    assert called_uri == "sip:khan_user@sip.linphone.org"
    assert not fake_rx.exists()

    # Saved call lookup works
    got = client.get(f"/calls/{urg_data['call_id']}", headers=auth)
    assert got.status_code == 200
    assert got.json()["call_id"] == urg_data["call_id"]

    # Kill switch blocks calls with 423
    settings.kill_switch_file.write_text("off", encoding="utf-8")
    r_ks = client.post(
        "/call",
        json={"message": "Should block", "urgency": "urgent", "override_quiet_hours": True},
        headers=auth,
    )
    assert r_ks.status_code == 423
    assert r_ks.json()["status"] == "blocked_kill_switch"


def test_audit_baresip_modules_returns_dict() -> None:
    res = audit_baresip_modules()
    assert isinstance(res, dict)
    assert "found" in res


def test_telegram_bridge_filtering_and_commands() -> None:
    from muse_call.telegram_bridge import parse_bridge_command

    # Wrong chat id rejected
    assert parse_bridge_command(
        {"message": {"chat": {"id": 999}, "from": {"is_bot": False}, "text": "hello world"}},
        allowed_chat_id="123456789",
    ) is None
    # Bot message rejected (prevents echo loops)
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": True}, "text": "bot msg"}},
        allowed_chat_id="123456789",
    ) is None
    # Fallback prefix rejected
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "[muse-call] echo"}},
        allowed_chat_id="123456789",
    ) is None
    # Control commands
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "/stop"}},
        allowed_chat_id="123456789",
    ) == ("stop", "")
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "/resume"}},
        allowed_chat_id="123456789",
    ) == ("resume", "")
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "/status"}},
        allowed_chat_id="123456789",
    ) == ("status", "")
    # /call and plain text trigger calls
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "/call Build ready"}},
        allowed_chat_id="123456789",
    ) == ("call", "Build ready")
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "Remind me at 5pm"}},
        allowed_chat_id="123456789",
    ) == ("call", "Remind me at 5pm")
    # Greeting doesn't spam a call
    assert parse_bridge_command(
        {"message": {"chat": {"id": 123456789}, "from": {"is_bot": False}, "text": "hi"}},
        allowed_chat_id="123456789",
    ) == ("status", "")


def test_build_call_tx_wav_pads_lead_and_tail_silence(tmp_path: Path) -> None:
    from muse_call.voice_pipeline import build_call_tx_wav

    src = tmp_path / "greet.wav"
    pcm = struct.pack("<8000h", *([1000] * 8000))  # 0.5s @ 16kHz
    write_pcm_wav(pcm, src, sample_rate=16000)

    out = tmp_path / "call_tx.wav"
    build_call_tx_wav(src, out, lead_silence_sec=0.5, tail_silence_sec=2.0, sample_rate=16000)
    assert out.exists()
    assert abs(get_wav_duration_seconds(out) - 3.0) < 0.05


@pytest.mark.anyio
async def test_read_next_message_preserves_coalesced_frames(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    ctrl = BaresipController(settings)

    m1 = encode_netstring(json.dumps({"event": True, "type": "CALL_MENC"}).encode())
    m2 = encode_netstring(json.dumps({"event": True, "type": "CALL_ESTABLISHED"}).encode())
    m3 = encode_netstring(json.dumps({"event": True, "type": "CALL_RTCP"}).encode())

    class _FakeReader:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._sent = False

        async def read(self, _n: int) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._data

    ctrl._reader = _FakeReader(m1 + m2 + m3)  # type: ignore[assignment]
    r1 = await ctrl.read_next_message(timeout=1.0)
    r2 = await ctrl.read_next_message(timeout=1.0)
    r3 = await ctrl.read_next_message(timeout=1.0)
    assert [r1["type"], r2["type"], r3["type"]] == ["CALL_MENC", "CALL_ESTABLISHED", "CALL_RTCP"]


def test_hindi_hinglish_voice_selection_and_hybrid_fallback(tmp_path: Path) -> None:
    from muse_call.voice_pipeline import VoicePipeline, contains_devanagari, is_hindi_or_hinglish

    assert contains_devanagari("अरे भाई पढ़ ले") is True
    assert contains_devanagari("Are bhai padh le") is False
    assert is_hindi_or_hinglish("अरे भाई पढ़ ले") is True
    assert is_hindi_or_hinglish("Are bhai, Monday ko tera Maths ka exam hai, aur tu abhi tak so raha hai?") is True
    assert is_hindi_or_hinglish("Arre topper sahab, phone side mein rakha ya Maths ki book abhi bhi band padi hai?") is True
    assert is_hindi_or_hinglish("Your build finished with two errors. Please check the logs.") is False

    settings = _make_settings(tmp_path, tts_backend="hybrid")
    (tmp_path / "models" / "hi_IN-priyamvada-medium.onnx").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "models" / "hi_IN-priyamvada-medium.onnx").write_bytes(b"fake")
    vp = VoicePipeline(settings)

    assert vp.select_edge_voice("अरे भाई") == "hi-IN-SwaraNeural"
    assert vp.select_edge_voice("Are bhai padh le yaar") == "hi-IN-SwaraNeural"
    assert vp.select_edge_voice("Check the server status now.") == "en-IN-NeerjaExpressiveNeural"
    assert vp.select_piper_model("अरे भाई पढ़ ले") == "hi_IN-priyamvada-medium"
    assert vp.select_piper_model("Check the server status now.") == "en_US-lessac-medium"

    # Hybrid fallback: if edge-tts fails, seamlessly falls back to local Piper
    fallback_wav = tmp_path / "fb.wav"
    fallback_wav.write_bytes(b"wav")
    with (
        patch.object(vp, "_edge_tts_available", return_value=True),
        patch.object(vp, "_synthesize_edge_to_wav", side_effect=RuntimeError("network down")),
        patch.object(vp, "_synthesize_piper_to_wav", return_value=fallback_wav) as piper_mock,
    ):
        result = vp.synthesize_to_wav("अरे भाई", sample_rate=16000)
        assert result == fallback_wav
        piper_mock.assert_called_once()


def test_hangup_phrase_detection_and_wav_window(tmp_path: Path) -> None:
    import wave as _wave
    from muse_call.voice_pipeline import contains_hangup_phrase, extract_recent_wav_window

    for hit in (
        "hangup",
        "Hang up now",
        "okay hang-up",
        "bye",
        "okay bye bye",
        "goodbye",
        "cut",
        "cut the call",
        "okay cut it",
        "cut karo",
        "end call",
        "disconnect",
        "हेंग आप",
        "हैंग अप",
        "हैंगअप",
        "ठीक है, बाय!",
        "बाय बाय",
        "कट करो",
        "कॉल काट दो",
    ):
        assert contains_hangup_phrase(hit) is True, f"expected hit: {hit!r}"
    for miss in (
        "",
        "hello",
        "I hung my coat",
        "Maths exam Monday",
        "shortcut",
        "haircut",
        "cutoff tomorrow",
        "cutting down costs",
        "buying groceries",
        "nearby shop",
        "maybe later",
        "pass by",
        "टिकट बुक करो",
        "बायोलॉजी नोट्स",
        "शॉर्टकट",
    ):
        assert contains_hangup_phrase(miss) is False, f"unexpected hit: {miss!r}"

    # Build a synthetic 48kHz stereo WAV (2s silence + 1s loud)
    rx = tmp_path / "dump-1-dec.wav"
    silent_stereo = struct.pack("<2h", 0, 0) * 48000 * 2
    loud_stereo = struct.pack("<2h", 3000, 3000) * 48000
    with _wave.open(str(rx), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(silent_stereo + loud_stereo)

    out = tmp_path / "win.wav"
    assert extract_recent_wav_window(rx, out, window_sec=2.0, min_rms=250.0) is True
    assert out.exists()
    assert abs(get_wav_duration_seconds(out) - 2.0) < 0.05

    # Pure silence should skip Whisper (return False)
    rx_sil = tmp_path / "dump-sil-dec.wav"
    with _wave.open(str(rx_sil), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(silent_stereo)
    assert extract_recent_wav_window(rx_sil, tmp_path / "win2.wav", window_sec=2.0, min_rms=250.0) is False


def test_inbound_caller_allow_list() -> None:
    from muse_call.sip_client import extract_inbound_caller_uri, is_allowed_inbound_caller

    # Valid owner formats (with display name, transport, GRUU, sips)
    assert extract_inbound_caller_uri({"peeruri": '"Owner" <sip:khan_user@sip.linphone.org;transport=tls>'}) == "sip:khan_user@sip.linphone.org"
    assert is_allowed_inbound_caller(
        {"peeruri": "sips:khan_user@sip.linphone.org;gr=urn:uuid:abc"},
        allowed_user="khan_user",
        allowed_domain="sip.linphone.org",
    ) is True
    assert is_allowed_inbound_caller(
        {"param": "sip:khan_user@sip.linphone.org;transport=tls"},
        allowed_user="khan_user",
        allowed_domain="sip.linphone.org",
    ) is True

    # Unauthorized callers MUST be rejected
    for bad in (
        {"peeruri": "sip:stranger@sip.linphone.org"},
        {"peeruri": "sip:khan_user@evil.example.com"},
        {"peeruri": "sip:+919876543210@sip.linphone.org"},
        {"peeruri": ""},
        {},
    ):
        assert is_allowed_inbound_caller(bad, allowed_user="khan_user", allowed_domain="sip.linphone.org") is False
