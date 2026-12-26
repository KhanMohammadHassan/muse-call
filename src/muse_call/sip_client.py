"""baresip 4.14+ controller using loopback ctrl_tcp netstring-framed JSON.

Security guarantees:
- Outbound dialing is strictly validated via `validate_sip_target` before sending.
- Rendered config/accounts live in BARESIP_CONFIG_DIR (default /tmp/muse-call/baresip)
  so baresip never sees spaces in paths; accounts file is written chmod 600.
- ctrl_tcp binds strictly to loopback (127.0.0.1).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from muse_call.config import REPO_ROOT, Settings
from muse_call.guardrails import validate_sip_target


def extract_inbound_caller_uri(event_msg: dict[str, Any]) -> str:
    """Extract normalized 'sip:user@domain' from a baresip CALL_INCOMING ctrl_tcp event."""
    raw = str(event_msg.get("peeruri") or event_msg.get("param") or "").strip()
    if "<" in raw and ">" in raw:
        raw = raw.split("<", 1)[1].split(">", 1)[0].strip()
    # Drop SIP URI parameters (e.g., ;transport=tls;gr=urn:uuid:...)
    raw = raw.split(";", 1)[0].strip()
    if raw.lower().startswith("sips:"):
        raw = "sip:" + raw[5:]
    elif not raw.lower().startswith("sip:") and "@" in raw:
        raw = "sip:" + raw
    return raw


def is_allowed_inbound_caller(
    event_msg: dict[str, Any],
    *,
    allowed_user: str,
    allowed_domain: str = "sip.linphone.org",
) -> bool:
    """Strictly verify inbound CALL_INCOMING comes ONLY from <allowed_user>@<allowed_domain>."""
    uri = extract_inbound_caller_uri(event_msg)
    try:
        validate_sip_target(uri, allowed_user=allowed_user, allowed_domain=allowed_domain)
        return True
    except ValueError:
        return False

TEMPLATE_DIR = REPO_ROOT / "config" / "baresip"

OPTIONAL_MODULES = ("opus.so", "sndfile.so", "zrtp.so", "alsa.so", "pulse.so", "coreaudio.so")
CA_BUNDLE_CANDIDATES = (
    Path("/etc/ssl/cert.pem"),  # macOS
    Path("/etc/ssl/certs/ca-certificates.crt"),  # Debian/Ubuntu
    Path("/etc/pki/tls/certs/ca-bundle.crt"),  # RHEL/Fedora
)


def encode_netstring(payload: bytes) -> bytes:
    """Encode raw bytes as a djb netstring: <len>:<payload>,"""
    return f"{len(payload)}:".encode("ascii") + payload + b","


class NetstringDecoder:
    """Incremental parser for djb netstring frames from baresip ctrl_tcp."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        messages: list[bytes] = []
        while True:
            colon = self._buf.find(b":")
            if colon == -1:
                break
            length_bytes = bytes(self._buf[:colon])
            if not length_bytes.isdigit():
                raise ValueError(f"Malformed netstring length prefix: {length_bytes!r}")
            length = int(length_bytes)
            end = colon + 1 + length
            if len(self._buf) < end + 1:
                break
            if self._buf[end : end + 1] != b",":
                raise ValueError("Malformed netstring missing trailing comma.")
            messages.append(bytes(self._buf[colon + 1 : end]))
            del self._buf[: end + 1]
        return messages


def detect_baresip_module_dir() -> Path | None:
    """Locate baresip module directory, preferring /opt/muse-call/baresip or ~/.local/baresip."""
    for custom in (
        Path("/opt/muse-call/baresip/lib/baresip/modules"),
        Path.home() / ".local" / "baresip" / "lib" / "baresip" / "modules",
    ):
        if custom.is_dir():
            return custom
    candidates: list[Path] = []
    brew = shutil.which("brew")
    if brew:
        try:
            prefix = subprocess.check_output(
                [brew, "--prefix", "baresip"], text=True, stderr=subprocess.DEVNULL, timeout=5
            ).strip()
            if prefix:
                candidates.append(Path(prefix) / "lib" / "baresip" / "modules")
        except (subprocess.SubprocessError, OSError):
            pass
    candidates.extend(
        [
            Path("/opt/homebrew/opt/baresip/lib/baresip/modules"),
            Path("/usr/local/opt/baresip/lib/baresip/modules"),
            Path("/usr/lib/baresip/modules"),
            Path("/usr/lib/x86_64-linux-gnu/baresip/modules"),
            Path("/usr/lib/aarch64-linux-gnu/baresip/modules"),
        ]
    )
    for path in candidates:
        if path.is_dir():
            return path
    return None


def audit_baresip_modules(module_dir: Path | None = None) -> dict[str, Any]:
    """Audit installed baresip modules and report missing optional ones."""
    target = module_dir if module_dir is not None else detect_baresip_module_dir()
    if target is None or not target.is_dir():
        return {"found": False, "module_dir": None, "modules": [], "optional_present": [], "optional_missing": list(OPTIONAL_MODULES)}
    names = sorted(p.name for p in target.glob("*.so"))
    present_set = set(names)
    return {
        "found": True,
        "module_dir": str(target),
        "count": len(names),
        "modules": names,
        "optional_present": [m for m in OPTIONAL_MODULES if m in present_set],
        "optional_missing": [m for m in OPTIONAL_MODULES if m not in present_set],
        "core_ok": all(m in present_set for m in ("ctrl_tcp.so", "aufile.so", "g711.so", "srtp.so")),
    }


def detect_ca_bundle() -> str:
    for candidate in CA_BUNDLE_CANDIDATES:
        if candidate.exists():
            return str(candidate)
    return "/etc/ssl/cert.pem"


def detect_baresip_binary() -> str:
    """Prefer patched source build (/opt/muse-call/baresip or ~/.local/baresip) if present."""
    for local_bin in (
        Path("/opt/muse-call/baresip/bin/baresip"),
        Path.home() / ".local" / "baresip" / "bin" / "baresip",
    ):
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            return str(local_bin)
    found = shutil.which("baresip")
    if found:
        return found
    raise RuntimeError(
        "baresip binary not found on PATH, /opt/muse-call/baresip/bin/baresip, or ~/.local/baresip/bin/baresip."
    )


def ensure_silence_wav(path: Path, *, duration_sec: float = 60.0, sample_rate: int = 8000) -> Path:
    """Create a mono pcm_s16le silence WAV for aufile.so so calls never drop on EOF."""
    import wave

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 44:
        return path
    frame_count = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frame_count)
    return path


def render_baresip_config(
    settings: Settings,
    *,
    audio_source: str | None = None,
    audio_player: str | None = None,
    audio_alert: str = "none",
    sample_rate: int | None = None,
    module_dir: Path | None = None,
    template_dir: Path = TEMPLATE_DIR,
    rec_dir: Path = Path("/tmp/muse-call/rec"),
) -> tuple[Path, Path]:
    """Render config and accounts (chmod 600) into settings.baresip_config_dir."""
    if settings.sip_mediaenc not in {"srtp-mand", "srtp", "srtp-mandf", "dtls_srtp", "none"}:
        raise ValueError(f"Unsupported SIP_MEDIAENC value: {settings.sip_mediaenc!r}")

    audit = audit_baresip_modules(module_dir)
    present = set(audit.get("modules", []))
    resolved_mod_dir = audit.get("module_dir") or "/usr/lib/baresip/modules"

    optional_lines: list[str] = []
    for mod in ("opus.so", "sndfile.so"):
        if mod in present:
            optional_lines.append(f"module                  {mod}")

    has_opus = "opus.so" in present
    has_sndfile = "sndfile.so" in present
    codecs = "opus/48000/2,PCMU/8000,PCMA/8000" if has_opus else "PCMU/8000,PCMA/8000"
    srate = sample_rate if sample_rate is not None else (16000 if has_opus else 8000)

    out_dir = settings.baresip_config_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    rec_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = settings.voice_temp_dir
    audio_dir.mkdir(parents=True, exist_ok=True)

    silence_wav = ensure_silence_wav(audio_dir / "silence.wav", duration_sec=60.0, sample_rate=srate)
    resolved_source = audio_source or f"aufile,{silence_wav}"
    resolved_player = audio_player or f"aufile,{rec_dir}/speaker.wav"
    snd_path_line = f"snd_path                {rec_dir}" if has_sndfile else ""
    ca_file = detect_ca_bundle()

    config_tpl = (template_dir / "config.template").read_text(encoding="utf-8")
    config_text = (
        config_tpl.replace("__SIP_CAFILE__", ca_file)
        .replace("__AUDIO_PLAYER__", resolved_player)
        .replace("__AUDIO_SOURCE__", resolved_source)
        .replace("__AUDIO_ALERT__", audio_alert)
        .replace("__AUDIO_SRATE__", str(srate))
        .replace("__MODULE_PATH__", str(resolved_mod_dir))
        .replace("__OPTIONAL_MODULES__", "\n".join(optional_lines))
        .replace("__SNDFILE_PATH_LINE__", snd_path_line)
        .replace("__CTRL_HOST__", settings.baresip_ctrl_host)
        .replace("__CTRL_PORT__", str(settings.baresip_ctrl_port))
    )
    config_path = out_dir / "config"
    config_path.write_text(config_text, encoding="utf-8")

    accounts_tpl = (template_dir / "accounts.template").read_text(encoding="utf-8")
    accounts_text = (
        accounts_tpl.replace("__AGENT_SIP_USER__", settings.agent_sip_user)
        .replace("__AGENT_SIP_PASSWORD__", settings.agent_sip_password)
        .replace("__SIP_DOMAIN__", settings.sip_domain)
        .replace("__SIP_MEDIAENC__", settings.sip_mediaenc)
        .replace("__AUDIO_CODECS__", codecs)
    )
    accounts_path = out_dir / "accounts"
    fd = os.open(accounts_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(accounts_text)
    os.chmod(accounts_path, 0o600)

    return config_path, accounts_path


@dataclass
class SipCallResult:
    status: str  # answered | unanswered | failed
    duration_sec: float = 0.0
    error: str = ""
    retries_used: int = 0
    events: list[str] = field(default_factory=list)
    rx_audio_path: Path | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


class BaresipController:
    """Async controller talking to a local baresip instance over ctrl_tcp."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._decoder = NetstringDecoder()
        self._pending_frames: deque[bytes] = deque()
        self._process: asyncio.subprocess.Process | None = None
        self._call_lock = asyncio.Lock()
        self._inbound_stop = asyncio.Event()
        self._inbound_pause = asyncio.Event()
        self._inbound_task: asyncio.Task[None] | None = None
        self._inbound_registered = False

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def start_daemon(
        self,
        *,
        audio_source: str | None = None,
        audio_player: str | None = None,
        sample_rate: int | None = None,
    ) -> None:
        """Render config and start baresip pointing at BARESIP_CONFIG_DIR."""
        baresip_bin = detect_baresip_binary()
        render_baresip_config(
            self.settings,
            audio_source=audio_source,
            audio_player=audio_player,
            sample_rate=sample_rate,
        )
        self._process = await asyncio.create_subprocess_exec(
            baresip_bin,
            "-f",
            str(self.settings.baresip_config_dir),
            "-c",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

    async def play_wav_and_rearm_silence(
        self,
        wav_path: Path,
        *,
        silence_wav: Path,
        duration_sec: float,
        guard_margin_sec: float = 0.15,
    ) -> None:
        """Switch aufile source to TTS WAV, then back to silence.wav ~150 ms before EOF.

        Prevents baresip aufile.so from hanging up the active call on EOF.
        """
        await self.send_command("ausrc", f"aufile,{wav_path}", token="muse-tts")
        sleep_for = max(0.05, duration_sec - guard_margin_sec)
        await asyncio.sleep(sleep_for)
        await self.send_command("ausrc", f"aufile,{silence_wav}", token="muse-silence")

    async def stop_daemon(self) -> None:
        await self.close()
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._process.kill()
        self._process = None

    async def connect(self, timeout: float = 5.0) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.settings.baresip_ctrl_host, self.settings.baresip_ctrl_port),
            timeout=timeout,
        )
        self._decoder = NetstringDecoder()
        self._pending_frames.clear()

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except OSError:
                pass
        self._writer = None
        self._reader = None

    async def send_command(self, command: str, params: str = "", token: str | None = None) -> None:
        if not self.is_connected or self._writer is None:
            raise ConnectionError("Not connected to baresip ctrl_tcp.")
        payload: dict[str, Any] = {"command": command, "params": params}
        if token:
            payload["token"] = token
        frame = encode_netstring(json.dumps(payload).encode("utf-8"))
        self._writer.write(frame)
        await self._writer.drain()

    async def read_next_message(self, timeout: float = 1.0) -> dict[str, Any] | None:
        if self._pending_frames:
            raw = self._pending_frames.popleft()
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return None
        if self._reader is None:
            raise ConnectionError("Not connected to baresip ctrl_tcp.")
        try:
            chunk = await asyncio.wait_for(self._reader.read(4096), timeout=timeout)
        except asyncio.TimeoutError:
            return None
        if not chunk:
            raise ConnectionError("baresip ctrl_tcp connection closed.")
        frames = self._decoder.feed(chunk)
        if not frames:
            return None
        self._pending_frames.extend(frames)
        raw = self._pending_frames.popleft()
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            return None

    async def get_registration_status(self) -> dict[str, Any]:
        """Return safe registration summary without exposing credentials."""
        if not self.settings.sip_configured():
            return {"configured": False, "registered": False, "mode": "on_demand", "detail": "SIP credentials not set in .env"}
        try:
            baresip_bin = detect_baresip_binary()
        except RuntimeError as exc:
            return {"configured": True, "registered": False, "mode": "on_demand", "ready": False, "detail": str(exc)}
        if not self.is_connected or (self._inbound_task is not None and not self._inbound_task.done()):
            return {
                "configured": True,
                "registered": self._inbound_registered,
                "mode": "persistent_inbound" if self.settings.inbound_enabled else "on_demand",
                "ready": True,
                "binary": baresip_bin,
                "detail": (
                    "persistent TLS/SRTP inbound listener active"
                    if self._inbound_registered
                    else "spawns clean TLS/SRTP baresip session per call"
                ),
            }
        try:
            await self.send_command("reginfo", token="reg-check")
            msg = await self.read_next_message(timeout=2.0)
            text = str((msg or {}).get("data", ""))
            registered = "200 Registration successful" in text or "200 OK" in text or "OK" in text
            return {"configured": True, "registered": registered, "mode": "persistent", "detail": "ok" if msg else "no_response"}
        except (OSError, ConnectionError) as exc:
            return {"configured": True, "registered": False, "mode": "persistent", "detail": str(exc)}

    async def _attempt_dial(self, validated_uri: str, ring_timeout_sec: int) -> SipCallResult:
        started = time.monotonic()
        events: list[str] = []
        answered = False

        if not self.is_connected:
            await self.connect(timeout=5.0)

        await self.send_command("dial", validated_uri, token="muse-dial")
        deadline = started + max(ring_timeout_sec, 1)

        while time.monotonic() < deadline:
            remaining = max(0.1, min(1.0, deadline - time.monotonic()))
            msg = await self.read_next_message(timeout=remaining)
            if not msg:
                continue
            event_type = str(msg.get("type", "") or msg.get("event", "")).upper()
            if event_type:
                events.append(event_type)
            if event_type in {"CALL_ESTABLISHED", "ESTABLISHED"}:
                answered = True
                break
            if event_type in {"CALL_CLOSED", "CLOSED", "REGISTER_FAIL"}:
                return SipCallResult(
                    status="unanswered" if not answered else "answered",
                    duration_sec=round(time.monotonic() - started, 2),
                    error=str(msg.get("param", "")),
                    events=events,
                )

        if not answered:
            try:
                await self.send_command("hangup", token="muse-hangup")
            except (OSError, ConnectionError):
                pass
            return SipCallResult(
                status="unanswered",
                duration_sec=round(time.monotonic() - started, 2),
                events=events,
            )

        return SipCallResult(
            status="answered",
            duration_sec=round(time.monotonic() - started, 2),
            events=events,
        )

    async def _attempt_managed_call(
        self,
        validated_uri: str,
        *,
        ring_timeout_sec: int,
        greeting_wav: Path | None = None,
        greeting_duration_sec: float = 0.0,
        silence_wav: Path | None = None,
        listen_sec: float = 10.0,
        rec_dir: Path = Path("/tmp/muse-call/rec"),
        hangup_checker: Callable[[Path], str | None] | None = None,
        hangup_poll_sec: float = 0.9,
    ) -> SipCallResult:
        """Spawn a clean headless baresip session, ring, wait for SRTP, speak, and capture RX."""
        started = time.monotonic()
        events: list[str] = []
        rec_dir.mkdir(parents=True, exist_ok=True)
        for old in rec_dir.glob("*.wav"):
            old.unlink(missing_ok=True)

        resolved_silence = silence_wav or ensure_silence_wav(
            self.settings.voice_temp_dir / "silence-16k.wav", duration_sec=60.0, sample_rate=16000
        )
        # Prefer playing a single pre-built [lead silence + greeting + tail silence] WAV
        # directly as baresip's audio_source (eliminates runtime /ausrc race conditions).
        use_direct_tx = greeting_wav is not None and greeting_wav.exists()
        initial_source = f"aufile,{greeting_wav}" if use_direct_tx else f"aufile,{resolved_silence}"
        baresip_bin = detect_baresip_binary()
        render_baresip_config(
            self.settings,
            audio_source=initial_source,
            audio_player=f"aufile,{rec_dir}/speaker.wav",
            sample_rate=16000,
            rec_dir=rec_dir,
        )

        proc = await asyncio.create_subprocess_exec(
            baresip_bin,
            "-f",
            str(self.settings.baresip_config_dir),
            "-c",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._process = proc

        registered = asyncio.Event()
        srtp_ready = asyncio.Event()
        reg_error: list[str] = []
        diag: dict[str, Any] = {
            "direct_tx": use_direct_tx,
            "srtp_enabled": False,
            "ice_complete": False,
            "aufile_loaded": [],
            "audio_errors": [],
        }

        async def _pump_logs() -> None:
            assert proc.stdout is not None
            buf = b""
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                # Split on both \r and \n so baresip's status bar never triggers readline overrun.
                parts = buf.replace(b"\r", b"\n").split(b"\n")
                buf = parts.pop()
                for raw in parts:
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    low = line.lower()
                    if "200 registration successful" in low:
                        registered.set()
                    elif "srtp is enabled" in low:
                        diag["srtp_enabled"] = True
                        srtp_ready.set()
                    elif "connectivity check is complete" in low:
                        diag["ice_complete"] = True
                        srtp_ready.set()
                    elif "aufile: loading input file" in low:
                        diag["aufile_loaded"].append(line[-80:])
                    elif "aufile: failed" in low or "aufile: unsupported" in low or "error processing command" in low:
                        diag["audio_errors"].append(line[-120:])
                    elif "403 forbidden" in low or "401 unauthorized" in low:
                        reg_error.append("sip_auth_failed")
                    elif "audio=" in low and "bit/s" in low and "0/0" not in low:
                        diag["last_bitrate"] = line[-40:]

        pump_task = asyncio.create_task(_pump_logs())
        answered = False
        error_msg = ""
        try:
            t_reg = time.monotonic()
            try:
                await asyncio.wait_for(registered.wait(), timeout=12.0)
                diag["sip_register_ms"] = int((time.monotonic() - t_reg) * 1000)
            except asyncio.TimeoutError:
                return SipCallResult(
                    status="failed",
                    duration_sec=round(time.monotonic() - started, 2),
                    error=reg_error[0] if reg_error else "sip_registration_timeout",
                    events=events,
                )

            await self.connect(timeout=5.0)
            t_dial = time.monotonic()
            await self.send_command("dial", validated_uri, token="muse-dial")

            deadline = time.monotonic() + max(ring_timeout_sec, 1)
            answered_at: float | None = None
            while time.monotonic() < deadline:
                remaining = max(0.1, min(1.0, deadline - time.monotonic()))
                msg = await self.read_next_message(timeout=remaining)
                if not msg:
                    # Fallback: if CALL_ANSWERED/CALL_RTPESTAB arrived and media is ready
                    # for >2s without CALL_ESTABLISHED, proceed as answered.
                    if answered_at is not None and (time.monotonic() - answered_at) >= 2.0:
                        answered = True
                        break
                    continue
                ev = str(msg.get("type", "") or msg.get("event", "")).upper()
                if ev:
                    events.append(ev)
                if ev == "CALL_ESTABLISHED":
                    answered = True
                    break
                if ev in {"CALL_ANSWERED", "CALL_RTPESTAB"} and answered_at is None:
                    answered_at = time.monotonic()
                if ev in {"CALL_CLOSED", "REGISTER_FAIL"}:
                    error_msg = str(msg.get("param", ""))
                    return SipCallResult(
                        status="unanswered",
                        duration_sec=round(time.monotonic() - started, 2),
                        error=error_msg,
                        events=events,
                    )

            if not answered:
                try:
                    await self.send_command("hangup", token="muse-hangup")
                except (OSError, ConnectionError):
                    pass
                return SipCallResult(
                    status="unanswered",
                    duration_sec=round(time.monotonic() - started, 2),
                    events=events,
                )

            call_started = time.monotonic()
            diag["ring_to_answer_ms"] = int((call_started - t_dial) * 1000)
            # Wait for SRTP + ICE media path to come up.
            try:
                await asyncio.wait_for(srtp_ready.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass

            if use_direct_tx:
                # Direct audio_source already contains [lead silence + greeting + tail silence].
                # Keep the call open for greeting + listen window (or until Khan hangs up).
                total_open = max(1.0, min(greeting_duration_sec + 1.0 + listen_sec, 120.0))
            else:
                total_open = max(1.0, min(listen_sec, 25.0))

            listen_deadline = time.monotonic() + total_open
            last_hangup_check = time.monotonic()
            hangup_task: asyncio.Task[str | None] | None = None
            while time.monotonic() < listen_deadline:
                # Non-blocking live voice hangup check (runs in worker thread so events keep flowing).
                if hangup_task is not None and hangup_task.done():
                    matched = None
                    try:
                        matched = hangup_task.result()
                    except Exception:  # noqa: BLE001
                        matched = None
                    hangup_task = None
                    if matched:
                        diag["hangup_by_voice"] = True
                        diag["hangup_phrase"] = matched[:80]
                        events.append("HANGUP_KEYWORD")
                        try:
                            await self.send_command("hangup", token="muse-hangup-kw")
                            await asyncio.sleep(0.35)
                        except (OSError, ConnectionError):
                            pass
                        break

                if (
                    hangup_checker is not None
                    and hangup_task is None
                    and (time.monotonic() - last_hangup_check) >= hangup_poll_sec
                ):
                    rx_live = sorted(rec_dir.glob("dump-*-dec.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
                    if rx_live:
                        last_hangup_check = time.monotonic()
                        hangup_task = asyncio.create_task(asyncio.to_thread(hangup_checker, rx_live[0]))

                remaining = max(0.1, min(0.35, listen_deadline - time.monotonic()))
                msg = await self.read_next_message(timeout=remaining)
                if not msg:
                    continue
                ev = str(msg.get("type", "") or msg.get("event", "")).upper()
                if ev == "CALL_CLOSED":
                    events.append(ev)
                    break
            else:
                try:
                    await self.send_command("hangup", token="muse-hangup")
                    await asyncio.sleep(0.5)
                except (OSError, ConnectionError):
                    pass

            if hangup_task is not None and not hangup_task.done():
                hangup_task.cancel()

            # Allow sndfile to flush trailing frames before terminating baresip.
            await asyncio.sleep(0.4)
            call_duration = round(time.monotonic() - call_started, 2)
        finally:
            await self.close()
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
            self._process = None
            pump_task.cancel()

        rx_candidates = sorted(rec_dir.glob("dump-*-dec.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
        chosen: Path | None = None
        if rx_candidates and rx_candidates[0].stat().st_size > 44:
            chosen = rx_candidates[0]
        else:
            spk = rec_dir / "speaker.wav"
            if spk.exists() and spk.stat().st_size > 44:
                chosen = spk

        return SipCallResult(
            status="answered",
            duration_sec=call_duration,
            events=events,
            rx_audio_path=chosen,
            diagnostics=diag,
        )

    async def place_call(
        self,
        target_uri: str,
        *,
        ring_timeout_sec: int = 30,
        max_retries: int = 1,
        greeting_wav: Path | None = None,
        greeting_duration_sec: float = 0.0,
        silence_wav: Path | None = None,
        listen_sec: float = 10.0,
        hangup_checker: Callable[[Path], str | None] | None = None,
    ) -> SipCallResult:
        """Strictly validate target URI against Khan's allow-list and place a voice call."""
        validated = validate_sip_target(
            target_uri=target_uri,
            allowed_user=self.settings.khan_sip_user,
            allowed_domain=self.settings.sip_domain,
        )
        retries = min(max(max_retries, 0), 1)
        last_error = ""
        self._inbound_pause.set()
        try:
            async with self._call_lock:
                await self.stop_daemon()
                for attempt in range(retries + 1):
                    try:
                        result = await self._attempt_managed_call(
                            validated,
                            ring_timeout_sec=ring_timeout_sec,
                            greeting_wav=greeting_wav,
                            greeting_duration_sec=greeting_duration_sec,
                            silence_wav=silence_wav,
                            listen_sec=listen_sec,
                            hangup_checker=hangup_checker,
                        )
                        result.retries_used = attempt
                        if result.status in {"answered", "unanswered"}:
                            return result
                        last_error = result.error
                    except (OSError, ConnectionError, asyncio.TimeoutError, RuntimeError) as exc:
                        last_error = str(exc)
                        await self.stop_daemon()
                    if attempt < retries:
                        await asyncio.sleep(1.0)
        finally:
            self._inbound_pause.clear()
        return SipCallResult(status="failed", error=last_error, retries_used=retries)

    async def _run_inbound_session(
        self,
        *,
        greeting_tx_wav: Path,
        max_duration_sec: int,
        on_inbound_call: Callable[[SipCallResult], Awaitable[None]],
        hangup_checker: Callable[[Path], str | None] | None = None,
        silence_eot_checker: Callable[[Path], bool] | None = None,
        rec_dir: Path = Path("/tmp/muse-call/rec"),
    ) -> bool:
        """Run one persistent idle baresip session waiting for an allow-listed CALL_INCOMING.

        Returns True if the session ran cleanly (registered and exited normally / handled a call),
        False if the registration watchdog triggered a respawn.
        """
        rec_dir.mkdir(parents=True, exist_ok=True)
        for old in rec_dir.glob("*.wav"):
            old.unlink(missing_ok=True)

        baresip_bin = detect_baresip_binary()
        render_baresip_config(
            self.settings,
            audio_source=f"aufile,{greeting_tx_wav}",
            audio_player=f"aufile,{rec_dir}/speaker.wav",
            sample_rate=16000,
            rec_dir=rec_dir,
        )
        proc = await asyncio.create_subprocess_exec(
            baresip_bin,
            "-f",
            str(self.settings.baresip_config_dir),
            "-c",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._process = proc
        registered = asyncio.Event()
        srtp_ready = asyncio.Event()
        diag: dict[str, Any] = {
            "direction": "inbound",
            "direct_tx": True,
            "srtp_enabled": False,
            "ice_complete": False,
            "aufile_loaded": [],
            "audio_errors": [],
            "decrypt_fail_count": 0,
        }

        async def _pump() -> None:
            assert proc.stdout is not None
            buf = b""
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                parts = buf.replace(b"\r", b"\n").split(b"\n")
                buf = parts.pop()
                for raw in parts:
                    if not raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    low = line.lower()
                    if "200 registration successful" in low:
                        self._inbound_registered = True
                        registered.set()
                    elif "srtp is enabled" in low:
                        diag["srtp_enabled"] = True
                        srtp_ready.set()
                    elif "connectivity check is complete" in low:
                        diag["ice_complete"] = True
                        srtp_ready.set()
                    elif "aufile: loading input file" in low:
                        diag["aufile_loaded"].append(line[-100:])
                    elif "failed to decrypt" in low:
                        diag["decrypt_fail_count"] += 1
                        if diag["decrypt_fail_count"] <= 2:
                            diag["audio_errors"].append(line[-140:])
                    elif (
                        "aufile: failed" in low
                        or "aufile: unsupported" in low
                        or "error processing command" in low
                        or "no such file" in low
                    ):
                        if len(diag["audio_errors"]) < 20:
                            diag["audio_errors"].append(line[-140:])
                    elif "audio=" in low and "bit/s" in low and "0/0" not in low:
                        diag["last_bitrate"] = line[-48:]

        pump_task = asyncio.create_task(_pump())
        try:
            await asyncio.wait_for(registered.wait(), timeout=15.0)
            await self.connect(timeout=5.0)

            # Wait cleanly while idle until CALL_INCOMING, outbound pause, stop, or process exit.
            events: list[str] = []
            incoming_msg: dict[str, Any] | None = None
            watchdog_interval = max(15.0, float(getattr(self.settings, "inbound_watchdog_sec", 60)))
            last_watchdog = time.monotonic()
            watchdog_fails = 0
            while not self._inbound_stop.is_set() and not self._inbound_pause.is_set():
                if proc.returncode is not None:
                    return False
                if (time.monotonic() - last_watchdog) >= watchdog_interval:
                    last_watchdog = time.monotonic()
                    reg_ok = False
                    try:
                        await self.send_command("reginfo", token="muse-wd")
                        wd_deadline = time.monotonic() + 3.0
                        while time.monotonic() < wd_deadline:
                            wd_msg = await self.read_next_message(timeout=0.5)
                            if not wd_msg:
                                continue
                            wd_ev = str(wd_msg.get("type", "") or wd_msg.get("event", "")).upper()
                            if wd_ev == "CALL_INCOMING":
                                incoming_msg = wd_msg
                                events.append(wd_ev)
                                reg_ok = True
                                break
                            if wd_msg.get("token") == "muse-wd" or wd_msg.get("response"):
                                data_txt = str(wd_msg.get("data", "")).lower()
                                bad_terms = ("fail", "401", "403", "408", "503", "unreg", "err")
                                reg_ok = (
                                    bool(wd_msg.get("ok"))
                                    and not any(b in data_txt for b in bad_terms)
                                    and any(g in data_txt for g in ("(ok)", "ok", "200", "registered"))
                                )
                                break
                    except (OSError, ConnectionError, asyncio.TimeoutError):
                        reg_ok = False
                    if incoming_msg is not None:
                        break
                    if reg_ok:
                        watchdog_fails = 0
                        self._inbound_registered = True
                    else:
                        watchdog_fails += 1
                        self._inbound_registered = False
                        if watchdog_fails >= 2:
                            print("[inbound-watchdog] reginfo failed twice; respawning baresip", flush=True)
                            return False
                msg = await self.read_next_message(timeout=0.5)
                if not msg:
                    continue
                ev = str(msg.get("type", "") or msg.get("event", "")).upper()
                if ev == "CALL_INCOMING":
                    incoming_msg = msg
                    events.append(ev)
                    break

            if incoming_msg is None:
                return True

            # Strict caller-ID allow-list: auto-reject everyone except the configured owner.
            if not is_allowed_inbound_caller(
                incoming_msg,
                allowed_user=self.settings.khan_sip_user,
                allowed_domain=self.settings.sip_domain,
            ):
                try:
                    await self.send_command("hangup", token="muse-reject")
                except (OSError, ConnectionError):
                    pass
                caller = extract_inbound_caller_uri(incoming_msg)
                res = SipCallResult(
                    status="blocked",
                    error=f"unauthorized_caller:{caller}",
                    events=events + ["REJECTED"],
                    diagnostics=diag,
                )
                asyncio.create_task(on_inbound_call(res))
                return True

            # Owner verified — accept immediately!
            call_started = time.monotonic()
            await self.send_command("accept", token="muse-accept")
            events.append("ACCEPTED")

            deadline = call_started + max(5, min(max_duration_sec, 120))
            last_check = time.monotonic()
            hangup_task: asyncio.Task[str | None] | None = None
            diag["end_reason"] = "timeout"
            while time.monotonic() < deadline and not self._inbound_stop.is_set():
                if hangup_task is not None and hangup_task.done():
                    matched = None
                    try:
                        matched = hangup_task.result()
                    except Exception:  # noqa: BLE001
                        matched = None
                    hangup_task = None
                    if matched:
                        diag["hangup_by_voice"] = True
                        diag["hangup_phrase"] = matched[:80]
                        diag["end_reason"] = "hangup_keyword"
                        events.append("HANGUP_KEYWORD")
                        try:
                            await self.send_command("hangup", token="muse-in-hangup-kw")
                            await asyncio.sleep(0.35)
                        except (OSError, ConnectionError):
                            pass
                        break

                if (
                    (hangup_checker is not None or silence_eot_checker is not None)
                    and hangup_task is None
                    and (time.monotonic() - last_check) >= 0.9
                ):
                    rx_live = sorted(rec_dir.glob("dump-*-dec.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
                    if rx_live:
                        last_check = time.monotonic()
                        if silence_eot_checker is not None and (time.monotonic() - call_started) >= 6.0:
                            try:
                                if await asyncio.to_thread(silence_eot_checker, rx_live[0]):
                                    diag["end_reason"] = "silence_eot"
                                    events.append("SILENCE_EOT")
                                    try:
                                        await self.send_command("hangup", token="muse-in-eot")
                                        await asyncio.sleep(0.35)
                                    except (OSError, ConnectionError):
                                        pass
                                    break
                            except Exception:  # noqa: BLE001
                                pass
                        if hangup_checker is not None:
                            hangup_task = asyncio.create_task(asyncio.to_thread(hangup_checker, rx_live[0]))

                msg = await self.read_next_message(timeout=0.35)
                if not msg:
                    continue
                ev = str(msg.get("type", "") or msg.get("event", "")).upper()
                if ev:
                    events.append(ev)
                if ev == "CALL_CLOSED":
                    diag["end_reason"] = "remote_hangup"
                    break
            else:
                try:
                    await self.send_command("hangup", token="muse-in-timeout")
                    await asyncio.sleep(0.4)
                except (OSError, ConnectionError):
                    pass

            if hangup_task is not None and not hangup_task.done():
                hangup_task.cancel()

            await asyncio.sleep(0.4)
            all_wavs = sorted(rec_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
            diag["rx_files"] = {p.name: p.stat().st_size for p in all_wavs}
            rx_candidates = [p for p in all_wavs if p.name.startswith("dump-") and p.name.endswith("-dec.wav")]
            chosen: Path | None = None
            if rx_candidates and rx_candidates[0].stat().st_size > 44:
                chosen = rx_candidates[0]
            else:
                spk = rec_dir / "speaker.wav"
                if spk.exists() and spk.stat().st_size > 44:
                    chosen = spk

            if chosen is not None:
                diag["rx_chosen"] = chosen.name
                diag["rx_bytes"] = chosen.stat().st_size
                try:
                    import math
                    import struct
                    import wave as _wave

                    with _wave.open(str(chosen), "rb") as wf:
                        diag["rx_format"] = f"{wf.getframerate()}Hz/{wf.getnchannels()}ch/{wf.getsampwidth()*8}b"
                        raw_pcm = wf.readframes(min(wf.getnframes(), wf.getframerate() * 30))
                        if wf.getsampwidth() == 2 and len(raw_pcm) >= 2:
                            samples = struct.unpack(f"<{len(raw_pcm)//2}h", raw_pcm)
                            rms = math.sqrt(sum(s * s for s in samples) / len(samples))
                            diag["rx_rms"] = round(rms, 1)
                            diag["rx_peak"] = max(abs(s) for s in samples)
                except Exception as exc:  # noqa: BLE001
                    diag["rx_inspect_error"] = str(exc)[:100]
            print(
                f"[inbound-diag] dur={round(time.monotonic() - call_started, 2)}s "
                f"srtp={diag.get('srtp_enabled')} ice={diag.get('ice_complete')} "
                f"decrypt_fail={diag.get('decrypt_fail_count')} "
                f"bitrate={diag.get('last_bitrate')} rx={diag.get('rx_chosen')} "
                f"bytes={diag.get('rx_bytes')} rms={diag.get('rx_rms')} "
                f"errs={diag.get('audio_errors')}",
                flush=True,
            )

            res = SipCallResult(
                status="answered",
                duration_sec=round(time.monotonic() - call_started, 2),
                events=events,
                rx_audio_path=chosen,
                diagnostics=diag,
            )
            await on_inbound_call(res)
            return True
        finally:
            self._inbound_registered = False
            await self.close()
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
            if self._process is proc:
                self._process = None
            pump_task.cancel()

    async def _inbound_loop(
        self,
        *,
        greeting_tx_wav: Path,
        max_duration_sec: int,
        on_inbound_call: Callable[[SipCallResult], Awaitable[None]],
        hangup_checker: Callable[[Path], str | None] | None = None,
        silence_eot_checker: Callable[[Path], bool] | None = None,
        on_watchdog_alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        consecutive_failures = 0
        alerted = False
        while not self._inbound_stop.is_set():
            if self._inbound_pause.is_set():
                await asyncio.sleep(0.25)
                continue
            ok = False
            try:
                async with self._call_lock:
                    if self._inbound_pause.is_set() or self._inbound_stop.is_set():
                        continue
                    ok = await self._run_inbound_session(
                        greeting_tx_wav=greeting_tx_wav,
                        max_duration_sec=max_duration_sec,
                        on_inbound_call=on_inbound_call,
                        hangup_checker=hangup_checker,
                        silence_eot_checker=silence_eot_checker,
                    )
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001 - auto-restart persistent inbound listener
                ok = False

            if self._inbound_stop.is_set() or self._inbound_pause.is_set():
                continue
            if ok:
                consecutive_failures = 0
                alerted = False
                await asyncio.sleep(0.5)
            else:
                consecutive_failures += 1
                backoff = min(60.0, 2.0 ** min(consecutive_failures, 6))
                if consecutive_failures >= 3 and not alerted and on_watchdog_alert is not None:
                    alerted = True
                    try:
                        await on_watchdog_alert(
                            f"[muse-call · watchdog] Inbound SIP listener failed {consecutive_failures} times in a row; retrying every {int(backoff)}s."
                        )
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(backoff)

    def start_inbound_listener(
        self,
        *,
        greeting_tx_wav: Path,
        max_duration_sec: int,
        on_inbound_call: Callable[[SipCallResult], Awaitable[None]],
        hangup_checker: Callable[[Path], str | None] | None = None,
        silence_eot_checker: Callable[[Path], bool] | None = None,
        on_watchdog_alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if self._inbound_task is None or self._inbound_task.done():
            self._inbound_stop.clear()
            self._inbound_pause.clear()
            self._inbound_task = asyncio.create_task(
                self._inbound_loop(
                    greeting_tx_wav=greeting_tx_wav,
                    max_duration_sec=max_duration_sec,
                    on_inbound_call=on_inbound_call,
                    hangup_checker=hangup_checker,
                    silence_eot_checker=silence_eot_checker,
                    on_watchdog_alert=on_watchdog_alert,
                )
            )

    async def stop_inbound_listener(self) -> None:
        self._inbound_stop.set()
        self._inbound_pause.set()
        if self._inbound_task is not None and not self._inbound_task.done():
            self._inbound_task.cancel()
            try:
                await self._inbound_task
            except asyncio.CancelledError:
                pass
        await self.stop_daemon()
        self._inbound_task = None
