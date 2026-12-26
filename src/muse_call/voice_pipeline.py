"""Local zero-cost two-way voice pipeline: Piper TTS + pluggable VAD + faster-whisper STT.

Implementation notes (Dec 2026):
- piper-tts 1.9.2 renamed the Python import from `piper` to `piper_tts`.
- faster-whisper 1.2.1 requires av>=14,<19 (av 19+ raises metadata_errors TypeError).
- silero-vad[onnx-cpu] avoids PyTorch bloat; EnergyVADBackend provides zero-dependency fallback.
- Temporary audio files default to /tmp/muse-call/audio so baresip never encounters spaces.
"""

from __future__ import annotations

import asyncio
import importlib.util
import math
import os
import re
import shutil
import struct
import subprocess
import uuid
import wave
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Iterable

from muse_call.config import Settings

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_WORD_RE = re.compile(r"[a-z]+")
_HANGUP_EN_RE = re.compile(
    r"\b(?:hang[\s-]?up|good[\s-]?bye|bye(?:[\s-]+bye)?|cut(?:\s+(?:it|the\s+call|call|kar(?:o|do|de)?))?|end\s+(?:the\s+)?call|disconnect)\b",
    re.IGNORECASE,
)
_HANGUP_HI_RE = re.compile(
    r"(?<![\u0900-\u097F])(?:"
    r"हैंग[\s-]?अप|हैंग[\s-]?आप|हेंग[\s-]?अप|हेंग[\s-]?आप|"
    r"हंग[\s-]?अप|हंग[\s-]?आप|हँग[\s-]?अप|हँग[\s-]?आप|"
    r"बाय(?:[\s-]+बाय)?|गुड[\s-]?बाय|"
    r"(?:कॉल\s+|फोन\s+)?काट(?:\s+(?:दो|दे))?|"
    r"कट(?:\s+(?:कर(?:\s*(?:दो|दे)|ो)?|इट|कॉल))?"
    r")(?![\u0900-\u097F])"
)


def contains_hangup_phrase(text: str) -> bool:
    """Return True if spoken transcript contains an explicit end-call command."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_HANGUP_EN_RE.search(cleaned) or _HANGUP_HI_RE.search(cleaned))


_BRIEF_EN_RE = re.compile(r"\b(?:brief\s+me|quick\s+brief|daily\s+brief|give\s+me\s+(?:a\s+)?status|status\s+update|what(?:'s|s|\s+is)\s+new)\b", re.IGNORECASE)
_BRIEF_HI_RE = re.compile(r"(?<![\u0900-\u097F])(?:ब्रीफ|स्टेटस\s*बताओ|अपडेट\s*बताओ|क्या\s*हाल\s*है|क्या\s*अपडेट)(?![\u0900-\u097F])")


def contains_brief_request(text: str) -> bool:
    """Return True if the caller asked for a quick cached context briefing."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_BRIEF_EN_RE.search(cleaned) or _BRIEF_HI_RE.search(cleaned))


def _write_tone_wav(path: Path, tones: list[tuple[float, float, float]], *, sample_rate: int = 16000) -> Path:
    """Generate a smooth mono pcm_s16le earcon WAV from (freq_hz, duration_sec, gain) tuples."""
    import math

    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for freq, dur, gain in tones:
        n = max(1, int(sample_rate * dur))
        fade = max(1, int(sample_rate * 0.015))
        for i in range(n):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > n - fade:
                env = (n - i) / fade
            val = math.sin(2.0 * math.pi * freq * i / sample_rate) * gain * env if freq > 0 else 0.0
            frames.extend(struct.pack("<h", max(-32767, min(32767, int(val * 32767)))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def ensure_earcons(out_dir: Path, *, sample_rate: int = 16000) -> dict[str, Path]:
    """Ensure lightweight pre-rendered listen/ack/error chime WAVs exist."""
    out_dir.mkdir(parents=True, exist_ok=True)
    specs = {
        "listen": (out_dir / "chime_listen.wav", [(520.0, 0.09, 0.22), (780.0, 0.11, 0.25)]),
        "ack": (out_dir / "chime_ack.wav", [(660.0, 0.07, 0.20), (0.0, 0.03, 0.0), (880.0, 0.09, 0.22)]),
        "error": (out_dir / "chime_error.wav", [(320.0, 0.12, 0.24), (240.0, 0.14, 0.22)]),
    }
    paths: dict[str, Path] = {}
    for key, (path, tones) in specs.items():
        if not path.exists() or path.stat().st_size <= 44:
            _write_tone_wav(path, tones, sample_rate=sample_rate)
        paths[key] = path
    return paths


def _wav_chunk_rms_list(wav_path: Path, *, chunk_ms: int = 100) -> list[float]:
    """Compute mono-mixed RMS per `chunk_ms` window from a growing RIFF WAV."""
    import math

    if not wav_path.exists():
        return []
    size = wav_path.stat().st_size
    if size <= 44:
        return []
    try:
        with wav_path.open("rb") as f:
            header = f.read(44)
            if len(header) < 44 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                return []
            channels = struct.unpack_from("<H", header, 22)[0] or 1
            sample_rate = struct.unpack_from("<I", header, 24)[0] or 16000
            bits = struct.unpack_from("<H", header, 34)[0] or 16
            if bits != 16:
                return []
            frame_bytes = channels * 2
            chunk_frames = max(1, int(sample_rate * chunk_ms / 1000))
            chunk_bytes = chunk_frames * frame_bytes
            data = f.read(max(0, size - 44))
    except OSError:
        return []

    rms_values: list[float] = []
    usable = (len(data) // chunk_bytes) * chunk_bytes
    for offset in range(0, usable, chunk_bytes):
        block = data[offset : offset + chunk_bytes]
        samples = struct.unpack(f"<{len(block) // 2}h", block)
        if not samples:
            continue
        rms = math.sqrt(sum(s * s for s in samples) / len(samples))
        rms_values.append(rms)
    return rms_values


def measure_voiced_duration_sec(
    wav_path: Path,
    *,
    chunk_ms: int = 100,
    min_rms: float = 250.0,
) -> float:
    """Estimate total voiced seconds in `wav_path` (pocket-dial / ghost-call filter)."""
    chunks = _wav_chunk_rms_list(wav_path, chunk_ms=chunk_ms)
    voiced = sum(1 for r in chunks if r >= min_rms)
    return round(voiced * (chunk_ms / 1000.0), 2)


def detect_trailing_silence_after_speech(
    wav_path: Path,
    *,
    chunk_ms: int = 100,
    speech_min_ms: int = 350,
    silence_sec: float = 2.3,
    min_rms: float = 250.0,
) -> bool:
    """Return True once caller spoke >= `speech_min_ms` and paused for `silence_sec`."""
    if silence_sec <= 0:
        return False
    chunks = _wav_chunk_rms_list(wav_path, chunk_ms=chunk_ms)
    if not chunks:
        return False
    need_speech = max(1, int(speech_min_ms / chunk_ms))
    need_silence = max(1, int((silence_sec * 1000) / chunk_ms))
    voiced_total = sum(1 for r in chunks if r >= min_rms)
    if voiced_total < need_speech:
        return False
    # Count trailing silent chunks after the last voiced chunk.
    trailing_silent = 0
    for r in reversed(chunks):
        if r >= min_rms:
            break
        trailing_silent += 1
    return trailing_silent >= need_silence


def concat_pcm_wavs(wav_paths: list[Path], output_wav: Path, *, sample_rate: int = 16000) -> Path:
    """Concatenate mono pcm_s16le WAV files cleanly via ffmpeg (fallback: direct wave append)."""
    existing = [p for p in wav_paths if p.exists() and p.stat().st_size > 44]
    if not existing:
        raise ValueError("No valid WAV inputs to concatenate.")
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    # Fast stdlib path when every input matches target format
    can_direct = True
    params_list = []
    for p in existing:
        try:
            with wave.open(str(p), "rb") as wf:
                if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != sample_rate:
                    can_direct = False
                    break
                params_list.append(wf.readframes(wf.getnframes()))
        except wave.Error:
            can_direct = False
            break
    if can_direct:
        with wave.open(str(output_wav), "wb") as out_wf:
            out_wf.setnchannels(1)
            out_wf.setsampwidth(2)
            out_wf.setframerate(sample_rate)
            for data in params_list:
                out_wf.writeframes(data)
        return output_wav
    # Fallback via ffmpeg
    ffmpeg = _require_ffmpeg()
    list_file = output_wav.parent / f".concat-{uuid.uuid4().hex[:8]}.txt"
    try:
        list_file.write_text("\n".join(f"file '{p.resolve()}'" for p in existing) + "\n", encoding="utf-8")
        subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-ac", "1", "-ar", str(sample_rate), "-acodec", "pcm_s16le", str(output_wav)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return output_wav
    finally:
        list_file.unlink(missing_ok=True)


def extract_recent_wav_window(
    wav_path: Path,
    output_wav: Path,
    *,
    window_sec: float = 3.0,
    min_rms: float = 250.0,
) -> bool:
    """Copy the last `window_sec` of a live growing RIFF WAV into `output_wav`.

    Reads channels/sample-width/rate directly from the header (handles 48kHz stereo Opus dumps
    and 8kHz/16kHz mono dumps alike). Returns False if too short or silent (saving CPU).
    """
    if not wav_path.exists():
        return False
    size = wav_path.stat().st_size
    if size <= 44:
        return False
    with wav_path.open("rb") as f:
        header = f.read(44)
        if len(header) < 44 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            return False
        channels = struct.unpack_from("<H", header, 22)[0] or 1
        sample_rate = struct.unpack_from("<I", header, 24)[0] or 16000
        bits_per_sample = struct.unpack_from("<H", header, 34)[0] or 16
        sampwidth = max(1, bits_per_sample // 8)
        frame_bytes = channels * sampwidth
        data_bytes = max(0, size - 44)
        data_bytes -= data_bytes % frame_bytes
        if data_bytes < int(0.4 * sample_rate) * frame_bytes:
            return False

        take_bytes = min(data_bytes, int(window_sec * sample_rate) * frame_bytes)
        take_bytes -= take_bytes % frame_bytes
        start_offset = 44 + (data_bytes - take_bytes)
        f.seek(start_offset)
        pcm = f.read(take_bytes)

    if sampwidth == 2 and len(pcm) >= 2:
        count = len(pcm) // 2
        # Quick decimated RMS check so pure silence costs zero Whisper CPU.
        step = max(1, count // 2000)
        samples = struct.unpack_from(f"<{count}h", pcm)
        sub = samples[::step]
        rms = math.sqrt(sum(s * s for s in sub) / max(1, len(sub)))
        if rms < min_rms:
            return False

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return True
# Unambiguous Romanized Hindi/Hinglish words (requires >=2 matches to switch away from English voice).
_HINGLISH_MARKERS = frozenset(
    {
        "bhai", "yaar", "tera", "teri", "tere", "mera", "meri", "mere", "tumhara", "tumhari",
        "kya", "hai", "hain", "nahi", "nahin", "karo", "kar", "raha", "rahi", "rahe",
        "padh", "padhai", "aaj", "abhi", "suno", "bolo", "arre", "arey", "theek", "thik",
        "chal", "bahut", "neend", "baat", "samajh", "dekho", "dekh", "utho", "soja", "beta",
        "matlab", "kyun", "kyu", "kyunki", "kaise", "kahan", "wala", "wali", "bhi", "toh",
        "accha", "achha", "bilkul", "pagal", "subah", "raat", "ghar", "tha", "thi", "gaya", "gayi",
        "sahab", "mein", "padi", "baje", "saade", "dus", "agar", "chalo", "rakha", "band", "kal", "parso",
    }
)


def contains_devanagari(text: str) -> bool:
    return bool(_DEVANAGARI_RE.search(text or ""))


def is_hindi_or_hinglish(text: str) -> bool:
    """Return True for Devanagari Hindi or Romanized Hinglish (>=2 Hindi marker words)."""
    if contains_devanagari(text):
        return True
    words = _WORD_RE.findall((text or "").lower())
    hits = sum(1 for w in words if w in _HINGLISH_MARKERS)
    return hits >= 2


class VADBackend(ABC):
    """Pluggable Voice Activity Detection interface."""

    name: str = "base"

    @abstractmethod
    def is_speech(self, pcm_s16le: bytes, sample_rate: int = 16000) -> bool:
        """Return True if the 16-bit signed mono PCM frame contains speech."""


class EnergyVADBackend(VADBackend):
    """Zero-dependency RMS energy-threshold VAD for offline tests and fallback."""

    name = "energy"

    def __init__(self, rms_threshold: float = 500.0) -> None:
        self.rms_threshold = rms_threshold

    def is_speech(self, pcm_s16le: bytes, sample_rate: int = 16000) -> bool:
        del sample_rate
        if len(pcm_s16le) < 2:
            return False
        sample_count = len(pcm_s16le) // 2
        samples = struct.unpack(f"<{sample_count}h", pcm_s16le[: sample_count * 2])
        mean_sq = sum(s * s for s in samples) / sample_count
        return math.sqrt(mean_sq) >= self.rms_threshold


class SileroVADBackend(VADBackend):
    """CPU ONNX Silero VAD backend (silero-vad[onnx-cpu], no PyTorch required)."""

    name = "silero"

    def __init__(self, threshold: float = 0.5) -> None:
        self.threshold = threshold
        try:
            from silero_vad import load_silero_vad  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "silero-vad[onnx-cpu] is not installed. "
                "Install it via `pip install 'silero-vad[onnx-cpu]==6.3'` or set VAD_BACKEND=energy."
            ) from exc
        self._model = load_silero_vad(onnx=True)

    def is_speech(self, pcm_s16le: bytes, sample_rate: int = 16000) -> bool:
        import numpy as np  # type: ignore[import-untyped]
        import torch  # type: ignore[import-untyped]

        if sample_rate not in (8000, 16000):
            raise ValueError(f"Silero VAD supports 8000 or 16000 Hz (got {sample_rate}).")
        if len(pcm_s16le) < 2:
            return False
        audio = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32) / 32768.0
        prob = float(self._model(torch.from_numpy(audio), sample_rate).item())
        return prob >= self.threshold


def create_vad_backend(backend_name: str = "auto") -> VADBackend:
    """Create a VAD backend; 'auto' prefers Silero ONNX and falls back to Energy VAD."""
    choice = (backend_name or "auto").strip().lower()
    if choice == "energy":
        return EnergyVADBackend()
    if choice == "silero":
        return SileroVADBackend()
    if choice == "auto":
        try:
            return SileroVADBackend()
        except RuntimeError:
            return EnergyVADBackend()
    raise ValueError(f"Unknown VAD backend: {backend_name!r}")


def collect_speech_turn(
    frames: Iterable[bytes],
    vad: VADBackend,
    *,
    sample_rate: int = 16000,
    frame_duration_ms: int = 30,
    silence_timeout_sec: float = 2.5,
    max_turn_sec: float = 25.0,
) -> tuple[bytes, bool]:
    """Collect a single spoken turn using VAD with silence timeout and max duration.

    Returns (pcm_bytes, heard_speech).
    """
    frame_sec = frame_duration_ms / 1000.0
    max_frames = max(1, int(max_turn_sec / frame_sec))
    max_silence_frames = max(1, int(silence_timeout_sec / frame_sec))

    collected = bytearray()
    heard_speech = False
    trailing_silence = 0

    for idx, frame in enumerate(frames):
        if idx >= max_frames:
            break
        speech = vad.is_speech(frame, sample_rate=sample_rate)
        if speech:
            heard_speech = True
            trailing_silence = 0
            collected.extend(frame)
        elif heard_speech:
            collected.extend(frame)
            trailing_silence += 1
            if trailing_silence >= max_silence_frames:
                break

    return bytes(collected), heard_speech


class AudioCaptureBackend(ABC):
    """Pluggable RX audio capture backend (sndfile dump tailer or synthetic WAV for tests)."""

    @abstractmethod
    def read_chunk(self, num_bytes: int) -> bytes:
        """Read next raw pcm_s16le mono bytes from incoming call leg."""


class SndfileDumpTailer(AudioCaptureBackend):
    """Tail baresip sndfile.so incoming dump-*-dec.wav skipping the 44-byte RIFF header."""

    RIFF_HEADER_BYTES = 44

    def __init__(self, wav_path: Path, *, start_at_beginning: bool = True) -> None:
        self.wav_path = Path(wav_path)
        self._offset = self.RIFF_HEADER_BYTES if start_at_beginning else 0
        if not start_at_beginning and self.wav_path.exists():
            self._offset = max(self.RIFF_HEADER_BYTES, self.wav_path.stat().st_size)

    def read_chunk(self, num_bytes: int) -> bytes:
        if not self.wav_path.exists():
            return b""
        size = self.wav_path.stat().st_size
        if size <= self._offset:
            return b""
        with self.wav_path.open("rb") as handle:
            handle.seek(self._offset)
            data = handle.read(num_bytes)
        # Keep offset 2-byte aligned for int16 PCM samples
        usable = len(data) - (len(data) % 2)
        self._offset += usable
        return data[:usable]


def get_wav_duration_seconds(wav_path: Path) -> float:
    with wave.open(str(wav_path), "rb") as wf:
        rate = wf.getframerate() or 1
        return wf.getnframes() / float(rate)


def build_call_tx_wav(
    greeting_wav: Path,
    output_wav: Path,
    *,
    lead_silence_sec: float = 0.8,
    tail_silence_sec: float = 35.0,
    sample_rate: int = 16000,
) -> Path:
    """Build a single mono pcm_s16le WAV: [lead silence] + [greeting] + [tail silence].

    Eliminates runtime ctrl_tcp /ausrc race conditions and aufile EOF hang-ups.
    """
    norm_wav = output_wav.with_suffix(".norm.wav")
    try:
        convert_wav_for_baresip(greeting_wav, norm_wav, sample_rate=sample_rate)
        with wave.open(str(norm_wav), "rb") as src:
            greeting_frames = src.readframes(src.getnframes())
    finally:
        norm_wav.unlink(missing_ok=True)

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    lead_frames = b"\x00\x00" * int(max(0.0, lead_silence_sec) * sample_rate)
    tail_frames = b"\x00\x00" * int(max(1.0, tail_silence_sec) * sample_rate)
    with wave.open(str(output_wav), "wb") as dst:
        dst.setnchannels(1)
        dst.setsampwidth(2)
        dst.setframerate(sample_rate)
        dst.writeframes(lead_frames)
        dst.writeframes(greeting_frames)
        dst.writeframes(tail_frames)
    return output_wav


def find_latest_sndfile_rx(rec_dir: Path) -> Path | None:
    """Return the newest baresip sndfile RX dump (dump-*-dec.wav) in rec_dir."""
    if not rec_dir.is_dir():
        return None
    matches = sorted(rec_dir.glob("dump-*-dec.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def write_pcm_wav(pcm_bytes: bytes, output_wav: Path, *, sample_rate: int = 16000) -> Path:
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return output_wav


def _require_ffmpeg() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH; required for audio conversion.")
    return ffmpeg


def convert_wav_for_baresip(input_wav: Path, output_wav: Path, *, sample_rate: int = 8000) -> Path:
    """Convert any audio file to strict mono pcm_s16le WAV matching call sample rate.

    Prevents baresip aufile.so's misleading 'file not found' error on format mismatch.
    """
    ffmpeg = _require_ffmpeg()
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(input_wav),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-acodec",
        "pcm_s16le",
        str(output_wav),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return output_wav


def convert_wav_for_stt(input_wav: Path, output_wav: Path, *, sample_rate: int = 16000) -> Path:
    """Normalize incoming VoIP RX audio for Whisper (cuts rumble/hiss, boosts quiet mics)."""
    ffmpeg = _require_ffmpeg()
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(input_wav),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-af",
        "highpass=f=80,lowpass=f=7600,loudnorm=I=-16:TP=-1.5:LRA=11",
        "-acodec",
        "pcm_s16le",
        str(output_wav),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return output_wav


def convert_wav_to_ogg_opus(input_wav: Path, output_ogg: Path) -> Path:
    """Convert WAV/audio into Telegram-friendly Opus .ogg voice note."""
    ffmpeg = _require_ffmpeg()
    output_ogg.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(input_wav),
        "-c:a",
        "libopus",
        "-b:a",
        "24k",
        "-vbr",
        "on",
        "-ac",
        "1",
        str(output_ogg),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    return output_ogg


class VoicePipeline:
    """Hybrid TTS (free edge-tts female Hindi/English primary + local Piper offline fallback), VAD, and Whisper STT."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.settings.voice_temp_dir.mkdir(parents=True, exist_ok=True)
        self._piper_voices: dict[str, object] = {}
        self._whisper_model: object | None = None
        self._hinglish_swift_model: object | None = None
        self._hangup_whisper_model: object | None = None
        self.last_tts_engine: str = ""
        self.last_stt_info: dict[str, object] = {}

    def piper_model_path(self, model_name: str | None = None) -> Path:
        chosen = model_name or self.settings.piper_voice_model
        return self.settings.piper_models_dir / f"{chosen}.onnx"

    def _edge_tts_available(self) -> bool:
        return importlib.util.find_spec("edge_tts") is not None

    def is_tts_ready(self) -> bool:
        backend = (self.settings.tts_backend or "hybrid").lower()
        piper_ok = self.piper_model_path().exists() or self.piper_model_path(self.settings.piper_hindi_voice_model).exists()
        edge_ok = self._edge_tts_available() and bool(shutil.which("ffmpeg"))
        if backend == "edge":
            return edge_ok
        if backend == "piper":
            return piper_ok
        return edge_ok or piper_ok

    def select_edge_voice(self, text: str) -> str:
        if is_hindi_or_hinglish(text):
            return self.settings.edge_tts_hindi_voice
        return self.settings.edge_tts_english_voice

    def select_piper_model(self, text: str) -> str:
        hindi_path = self.piper_model_path(self.settings.piper_hindi_voice_model)
        if contains_devanagari(text) and hindi_path.exists():
            return self.settings.piper_hindi_voice_model
        return self.settings.piper_voice_model

    def _synthesize_edge_to_wav(self, text: str, *, sample_rate: int | None = None, max_attempts: int = 2) -> Path:
        import edge_tts  # type: ignore[import-untyped]

        voice_name = self.select_edge_voice(text)
        out_rate = sample_rate if sample_rate is not None else 16000
        last_exc: Exception | None = None
        timeout_sec = max(5.0, self.settings.edge_tts_timeout_sec)

        for attempt in range(max_attempts):
            mp3_path = self.settings.voice_temp_dir / f"edge-{uuid.uuid4().hex[:10]}.mp3"
            out_wav = self.settings.voice_temp_dir / f"tts-{uuid.uuid4().hex[:10]}-{out_rate}.wav"

            async def _save() -> None:
                await asyncio.wait_for(
                    edge_tts.Communicate(text, voice_name).save(str(mp3_path)),
                    timeout=timeout_sec,
                )

            try:
                asyncio.run(_save())
                convert_wav_for_baresip(mp3_path, out_wav, sample_rate=out_rate)
                self.last_tts_engine = f"edge:{voice_name}"
                return out_wav
            except Exception as exc:  # noqa: BLE001 - retry transient edge-tts timeouts once
                last_exc = exc
                out_wav.unlink(missing_ok=True)
            finally:
                mp3_path.unlink(missing_ok=True)
            if attempt + 1 < max_attempts:
                import time as _time
                _time.sleep(0.5)

        assert last_exc is not None
        raise last_exc

    def _load_piper(self, model_name: str | None = None) -> object:
        chosen = model_name or self.settings.piper_voice_model
        if chosen not in self._piper_voices:
            try:
                from piper_tts import PiperVoice  # type: ignore[import-untyped]
            except ImportError as exc:
                raise RuntimeError(
                    "piper-tts 1.9+ is not installed. Run `pip install piper-tts==1.9.2`."
                ) from exc
            model_path = self.piper_model_path(chosen)
            if not model_path.exists():
                raise RuntimeError(
                    f"Piper model missing at {model_path}. "
                    f"Download with: python3 -m piper_tts.download_voices "
                    f"--download-dir {self.settings.piper_models_dir} {chosen}"
                )
            self._piper_voices[chosen] = PiperVoice.load(str(model_path))
        return self._piper_voices[chosen]

    def _synthesize_piper_to_wav(self, text: str, *, sample_rate: int | None = None) -> Path:
        model_name = self.select_piper_model(text)
        voice = self._load_piper(model_name)
        raw_wav = self.settings.voice_temp_dir / f"tts-{uuid.uuid4().hex[:10]}.wav"
        with wave.open(str(raw_wav), "wb") as wav_file:
            voice.synthesize_wav(text, wav_file)  # type: ignore[attr-defined]
        self.last_tts_engine = f"piper:{model_name}"
        if sample_rate is not None:
            out_wav = self.settings.voice_temp_dir / f"tts-{uuid.uuid4().hex[:10]}-{sample_rate}.wav"
            convert_wav_for_baresip(raw_wav, out_wav, sample_rate=sample_rate)
            raw_wav.unlink(missing_ok=True)
            return out_wav
        return raw_wav

    def synthesize_to_wav(self, text: str, *, sample_rate: int | None = None) -> Path:
        """Synthesize text using hybrid edge-tts female neural voice with instant Piper fallback."""
        backend = (self.settings.tts_backend or "hybrid").lower()
        if backend == "piper":
            return self._synthesize_piper_to_wav(text, sample_rate=sample_rate)
        if backend == "edge":
            return self._synthesize_edge_to_wav(text, sample_rate=sample_rate)
        # hybrid: try edge-tts first for studio Hindi/Hinglish/English female voice, fall back to offline Piper
        if self._edge_tts_available() and shutil.which("ffmpeg"):
            try:
                return self._synthesize_edge_to_wav(text, sample_rate=sample_rate)
            except Exception:  # noqa: BLE001 - guarantee call never goes silent
                pass
        return self._synthesize_piper_to_wav(text, sample_rate=sample_rate)

    def synthesize_to_ogg(self, text: str) -> Path:
        wav_path = self.synthesize_to_wav(text)
        ogg_path = self.settings.voice_temp_dir / f"voice-{uuid.uuid4().hex[:10]}.ogg"
        try:
            return convert_wav_to_ogg_opus(wav_path, ogg_path)
        finally:
            wav_path.unlink(missing_ok=True)

    def _load_whisper(self) -> object:
        if self._whisper_model is None:
            try:
                from faster_whisper import WhisperModel  # type: ignore[import-untyped]
            except ImportError as exc:
                raise RuntimeError(
                    "faster-whisper is not installed. Run `pip install faster-whisper==1.2.1 'av>=14,<19'`."
                ) from exc
            cpu_threads = min(os.cpu_count() or 4, 6)
            self._whisper_model = WhisperModel(
                self.settings.whisper_model,
                device="cpu",
                compute_type=self.settings.whisper_compute_type,
                cpu_threads=cpu_threads,
            )
        return self._whisper_model

    def _load_hangup_whisper(self) -> object:
        if self._hangup_whisper_model is None:
            try:
                from faster_whisper import WhisperModel  # type: ignore[import-untyped]
            except ImportError as exc:
                raise RuntimeError("faster-whisper is not installed.") from exc
            model_name = "base" if self.settings.whisper_model != "tiny" else "tiny"
            self._hangup_whisper_model = WhisperModel(
                model_name,
                device="cpu",
                compute_type=self.settings.whisper_compute_type,
                cpu_threads=min(os.cpu_count() or 4, 6),
            )
        return self._hangup_whisper_model

    def detect_hangup_in_wav(self, rx_wav: Path) -> str | None:
        """Fast check on the latest 3s of live RX audio for 'hangup' / 'hang up'.

        Returns the matched transcript string if triggered, else None.
        """
        win_wav = self.settings.voice_temp_dir / f"hangup-win-{uuid.uuid4().hex[:8]}.wav"
        norm_wav = self.settings.voice_temp_dir / f"hangup-16k-{uuid.uuid4().hex[:8]}.wav"
        try:
            if not extract_recent_wav_window(rx_wav, win_wav, window_sec=3.0, min_rms=250.0):
                return None
            convert_wav_for_baresip(win_wav, norm_wav, sample_rate=16000)
            model = self._load_hangup_whisper()
            segments, _info = model.transcribe(  # type: ignore[attr-defined]
                str(norm_wav),
                task="transcribe",
                language="en",
                vad_filter=True,
                beam_size=1,
                temperature=0.0,
                condition_on_previous_text=False,
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return text if contains_hangup_phrase(text) else None
        except Exception:  # noqa: BLE001 - never crash an active call on keyword polling
            return None
        finally:
            win_wav.unlink(missing_ok=True)
            norm_wav.unlink(missing_ok=True)

    def _load_hinglish_swift(self) -> object:
        if self._hinglish_swift_model is None:
            try:
                from faster_whisper import WhisperModel  # type: ignore[import-untyped]
            except ImportError as exc:
                raise RuntimeError("faster-whisper is not installed.") from exc
            cpu_threads = min(os.cpu_count() or 4, 6)
            self._hinglish_swift_model = WhisperModel(
                self.settings.hinglish_swift_model,
                device="cpu",
                compute_type=self.settings.whisper_compute_type,
                cpu_threads=cpu_threads,
            )
        return self._hinglish_swift_model

    def _transcribe_groq(self, wav_16k: Path) -> str:
        import httpx

        api_key = self.settings.groq_api_key
        if not api_key:
            raise RuntimeError("GROQ_API_KEY not set")
        with wav_16k.open("rb") as fh:
            resp = httpx.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": (wav_16k.name, fh, "audio/wav")},
                data={
                    "model": self.settings.groq_stt_model,
                    "response_format": "json",
                    "prompt": "Transcribe cleanly in Roman Hinglish if Hindi-English mixed, or English.",
                },
                timeout=12.0,
            )
        resp.raise_for_status()
        return str((resp.json() or {}).get("text") or "").strip()

    def _transcribe_gemini_audio(self, wav_16k: Path) -> str:
        import base64

        import httpx

        api_key = self.settings.gemini_api_key
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY not set")
        b64 = base64.b64encode(wav_16k.read_bytes()).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.settings.gemini_model}:generateContent"
        resp = httpx.post(
            url,
            params={"key": api_key},
            json={
                "contents": [
                    {
                        "parts": [
                            {"inlineData": {"mimeType": "audio/wav", "data": b64}},
                            {
                                "text": (
                                    "Transcribe this phone call audio verbatim in clean Roman Hinglish "
                                    "(Latin script, keeping English words/tech terms in English). "
                                    "Return ONLY the transcript text, nothing else."
                                )
                            },
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 300},
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        candidates = (resp.json() or {}).get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        return str(parts[0].get("text") or "").strip() if parts else ""

    def _transcribe_local_whisper(self, wav_16k: Path, t0: float) -> str:
        model = self._load_whisper()
        kwargs = dict(
            task="transcribe",
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400, "speech_pad_ms": 200},
            beam_size=5,
            temperature=(0.0, 0.2, 0.4),
            condition_on_previous_text=False,
            repetition_penalty=1.15,
            no_repeat_ngram_size=3,
            compression_ratio_threshold=2.2,
            no_speech_threshold=0.6,
        )
        segments, info = model.transcribe(str(wav_16k), **kwargs)  # type: ignore[attr-defined]
        text = " ".join(seg.text.strip() for seg in segments).strip()
        lang = getattr(info, "language", "")
        prob = round(float(getattr(info, "language_probability", 0.0)), 3)
        # Guard against rare hallucinations into unrelated scripts (e.g. Korean) on noisy audio.
        if lang and lang not in {"en", "hi"}:
            segments2, info2 = model.transcribe(str(wav_16k), language="hi", **kwargs)  # type: ignore[attr-defined]
            text = " ".join(seg.text.strip() for seg in segments2).strip()
            lang = "hi"
            prob = round(float(getattr(info2, "language_probability", prob)), 3)
        import time as _time

        self.last_stt_info = {
            "backend": "local",
            "model": self.settings.whisper_model,
            "language": lang,
            "probability": prob,
            "duration_ms": int((_time.monotonic() - t0) * 1000),
        }
        return text

    def transcribe_file(self, audio_path: Path) -> str:
        """Transcribe VoIP RX audio via pluggable STT_BACKEND with safe local fallback."""
        import time as _time

        t0 = _time.monotonic()
        backend = (self.settings.stt_backend or "local").strip().lower()
        wav_16k = self.settings.voice_temp_dir / f"stt-{uuid.uuid4().hex[:10]}.wav"
        try:
            convert_wav_for_stt(audio_path, wav_16k, sample_rate=16000)

            if backend == "groq" and self.settings.groq_api_key:
                try:
                    text = self._transcribe_groq(wav_16k)
                    self.last_stt_info = {
                        "backend": "groq",
                        "model": self.settings.groq_stt_model,
                        "language": "auto",
                        "duration_ms": int((_time.monotonic() - t0) * 1000),
                    }
                    return text
                except Exception as exc:  # noqa: BLE001 - graceful degrade to local Whisper
                    fallback_err = f"groq:{type(exc).__name__}"
                    text = self._transcribe_local_whisper(wav_16k, t0)
                    self.last_stt_info["fallback_from"] = fallback_err
                    return text

            if backend == "gemini_audio" and self.settings.gemini_api_key:
                try:
                    text = self._transcribe_gemini_audio(wav_16k)
                    self.last_stt_info = {
                        "backend": "gemini_audio",
                        "model": self.settings.gemini_model,
                        "language": "roman-hinglish",
                        "duration_ms": int((_time.monotonic() - t0) * 1000),
                    }
                    return text
                except Exception as exc:  # noqa: BLE001 - graceful degrade to local Whisper
                    fallback_err = f"gemini:{type(exc).__name__}"
                    text = self._transcribe_local_whisper(wav_16k, t0)
                    self.last_stt_info["fallback_from"] = fallback_err
                    return text

            if backend == "hinglish_swift":
                try:
                    model = self._load_hinglish_swift()
                    # CRITICAL: language="en" makes Whisper-Hindi2Hinglish-Swift output Roman Hinglish!
                    segments, info = model.transcribe(  # type: ignore[attr-defined]
                        str(wav_16k),
                        language="en",
                        task="transcribe",
                        vad_filter=True,
                        vad_parameters={"min_silence_duration_ms": 400, "speech_pad_ms": 200},
                        beam_size=5,
                        temperature=0.0,
                        condition_on_previous_text=False,
                        repetition_penalty=1.15,
                    )
                    text = " ".join(seg.text.strip() for seg in segments).strip()
                    self.last_stt_info = {
                        "backend": "hinglish_swift",
                        "model": self.settings.hinglish_swift_model,
                        "language": "en-hinglish",
                        "probability": round(float(getattr(info, "language_probability", 1.0)), 3),
                        "duration_ms": int((_time.monotonic() - t0) * 1000),
                    }
                    return text
                except Exception as exc:  # noqa: BLE001 - graceful degrade to local Whisper
                    fallback_err = f"hinglish_swift:{type(exc).__name__}"
                    text = self._transcribe_local_whisper(wav_16k, t0)
                    self.last_stt_info["fallback_from"] = fallback_err
                    return text

            return self._transcribe_local_whisper(wav_16k, t0)
        finally:
            wav_16k.unlink(missing_ok=True)
