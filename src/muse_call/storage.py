"""Structured call record persistence (JSON + JSONL) and optional reply webhook."""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")
_SAFE_CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_TRAILING_HANGUP_RE = re.compile(
    r"(?:^|[\s,.;:!?।-]+)(?:"
    r"hang[\s-]?up|good[\s-]?bye|bye(?:[\s-]+bye)?|"
    r"cut(?:\s+(?:it|the\s+call|call|kar(?:o|do|de)?))?|"
    r"end\s+(?:the\s+)?call|disconnect|"
    r"हैंग[\s-]?अप|हैंग[\s-]?आप|हेंग[\s-]?अप|हेंग[\s-]?आप|"
    r"हंग[\s-]?अप|हंग[\s-]?आप|हँग[\s-]?अप|हँग[\s-]?आप|"
    r"बाय(?:[\s-]+बाय)?|गुड[\s-]?बाय|"
    r"(?:कॉल\s+|फोन\s+)?काट(?:\s+(?:दो|दे))?|"
    r"कट(?:\s+(?:कर(?:\s*(?:दो|दे)|ो)?|इट|कॉल))?"
    r")[\s,.;:!?।-]*$",
    re.IGNORECASE,
)


def clean_spoken_instruction(transcript: str) -> str:
    """Strip trailing voice end-call commands from transcript for agent execution."""
    text = (transcript or "").strip()
    if not text:
        return ""
    prev = None
    cleaned = text
    while cleaned != prev:
        prev = cleaned
        cleaned = _TRAILING_HANGUP_RE.sub("", cleaned).strip(" ,.;:!?।-")
    return cleaned

# Routes that represent an actual phone-ring attempt and count toward rate limits.
RING_ROUTES = frozenset({"sip_linphone", "bark_webrtc", "sip_dry_run"})


def new_call_id() -> str:
    return f"call-{datetime.now(IST).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"


def now_ist_iso() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def validate_call_id(call_id: str) -> str:
    if not _SAFE_CALL_ID_RE.fullmatch(call_id or ""):
        raise ValueError(f"Invalid call_id: {call_id!r}")
    return call_id


@dataclass
class CallRecord:
    call_id: str
    conversation_id: str
    timestamp_ist: str
    urgency: str
    route_used: str
    status: str  # answered | unanswered | blocked | blocked_kill_switch | failed
    transcript: str = ""
    duration_sec: float = 0.0
    fallback_sent: bool = False
    reason: str = ""
    error: str = ""
    message_preview: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CallRecord":
        return cls(
            call_id=str(data["call_id"]),
            conversation_id=str(data.get("conversation_id", "")),
            timestamp_ist=str(data.get("timestamp_ist", "")),
            urgency=str(data.get("urgency", "normal")),
            route_used=str(data.get("route_used", "none")),
            status=str(data.get("status", "failed")),
            transcript=str(data.get("transcript", "")),
            duration_sec=float(data.get("duration_sec", 0.0)),
            fallback_sent=bool(data.get("fallback_sent", False)),
            reason=str(data.get("reason", "")),
            error=str(data.get("error", "")),
            message_preview=str(data.get("message_preview", "")),
            metadata=dict(data.get("metadata") or {}),
        )


class CallStorage:
    """Persist call outcomes to data/calls/<call_id>.json and data/calls.jsonl."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.calls_dir = self.data_dir / "calls"
        self.jsonl_path = self.data_dir / "calls.jsonl"
        self.calls_dir.mkdir(parents=True, exist_ok=True)

    def _record_path(self, call_id: str) -> Path:
        safe_id = validate_call_id(call_id)
        return self.calls_dir / f"{safe_id}.json"

    def save(self, record: CallRecord, *, append_log: bool = True) -> Path:
        """Atomically write data/calls/<call_id>.json and optionally append to calls.jsonl."""
        target = self._record_path(record.call_id)
        payload = json.dumps(record.to_dict(), ensure_ascii=False, indent=2)

        fd, tmp_name = tempfile.mkstemp(prefix=".call-", suffix=".tmp", dir=str(self.calls_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        if append_log:
            line = json.dumps(record.to_dict(), ensure_ascii=False)
            with self.jsonl_path.open("a", encoding="utf-8") as log_handle:
                log_handle.write(line + "\n")

        return target

    def load(self, call_id: str) -> CallRecord | None:
        target = self._record_path(call_id)
        if not target.exists():
            return None
        return CallRecord.from_dict(json.loads(target.read_text(encoding="utf-8")))

    def list_recent_ring_timestamps(self, limit: int = 200) -> list[datetime]:
        """Return timestamps of recent ring attempts (for cooldown / rate limits)."""
        if not self.jsonl_path.exists():
            return []
        lines = self.jsonl_path.read_text(encoding="utf-8").splitlines()
        seen_ids: set[str] = set()
        timestamps: list[datetime] = []
        for raw_line in reversed(lines[-limit:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            call_id = str(entry.get("call_id", ""))
            if not call_id or call_id in seen_ids:
                continue
            seen_ids.add(call_id)
            if entry.get("route_used") not in RING_ROUTES:
                continue
            if entry.get("status") in {"blocked", "blocked_kill_switch"}:
                continue
            ts_str = entry.get("timestamp_ist")
            if not ts_str:
                continue
            try:
                timestamps.append(datetime.fromisoformat(str(ts_str)))
            except ValueError:
                continue
        return sorted(timestamps)

    def ack(self, call_id: str, *, acked_by: str = "agent") -> CallRecord | None:
        """Mark a call record as acknowledged/executed (idempotent)."""
        record = self.load(call_id)
        if record is None:
            return None
        meta = dict(record.metadata or {})
        if not meta.get("acked_at"):
            meta["acked_at"] = now_ist_iso()
            meta["acked_by"] = (acked_by or "agent").strip()[:64]
            record.metadata = meta
            self.save(record, append_log=True)
        return record

    def find_recent_by_idempotency_key(
        self,
        key: str,
        *,
        window_sec: int = 300,
        now: datetime | None = None,
    ) -> CallRecord | None:
        """Return an existing call record matching `idempotency_key` within `window_sec`."""
        cleaned = (key or "").strip()
        if not cleaned or window_sec <= 0 or not self.jsonl_path.exists():
            return None
        current_ts = (now if now is not None else datetime.now(IST)).timestamp()
        cutoff = current_ts - window_sec
        for raw_line in reversed(self.jsonl_path.read_text(encoding="utf-8").splitlines()[-300:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
                meta = entry.get("metadata") or {}
                if meta.get("idempotency_key") != cleaned:
                    continue
                ts = datetime.fromisoformat(str(entry.get("timestamp_ist", ""))).timestamp()
            except (json.JSONDecodeError, ValueError):
                continue
            if ts < cutoff:
                break
            call_id = str(entry.get("call_id", ""))
            return self.load(call_id) or CallRecord.from_dict(entry)
        return None

    def list_unacked_for_alert(
        self,
        *,
        older_than_minutes: int = 15,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return unacked inbound instructions older than threshold that haven't triggered an alert yet."""
        if older_than_minutes <= 0 or not self.jsonl_path.exists():
            return []
        cutoff = (now if now is not None else datetime.now(IST)).timestamp() - (older_than_minutes * 60)
        seen_ids: set[str] = set()
        due: list[dict[str, Any]] = []
        for raw_line in reversed(self.jsonl_path.read_text(encoding="utf-8").splitlines()[-500:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            call_id = str(entry.get("call_id", ""))
            if not call_id or call_id in seen_ids:
                continue
            seen_ids.add(call_id)
            meta = entry.get("metadata") or {}
            rec_dir = str(meta.get("direction") or "") or (
                "inbound" if entry.get("route_used") == "sip_inbound" else "outbound"
            )
            if rec_dir != "inbound" or entry.get("status") != "answered":
                continue
            transcript = str(entry.get("transcript") or "").strip()
            if not transcript or meta.get("acked_at") or meta.get("unacked_alerted_at"):
                continue
            try:
                ts = datetime.fromisoformat(str(entry.get("timestamp_ist", ""))).timestamp()
            except ValueError:
                continue
            if ts <= cutoff:
                due.append(
                    {
                        "call_id": call_id,
                        "timestamp_ist": str(entry.get("timestamp_ist", "")),
                        "transcript": transcript,
                        "instruction": clean_spoken_instruction(transcript),
                    }
                )
        return due

    def mark_unacked_alerted(self, call_id: str) -> None:
        record = self.load(call_id)
        if record is None:
            return
        meta = dict(record.metadata or {})
        if not meta.get("unacked_alerted_at"):
            meta["unacked_alerted_at"] = now_ist_iso()
            record.metadata = meta
            self.save(record, append_log=True)

    def list_calls(
        self,
        *,
        limit: int = 20,
        direction: str = "",
        with_transcript: bool = False,
        since_call_id: str = "",
        pending_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return newest-first call records with optional direction/transcript/since/pending filters."""
        if not self.jsonl_path.exists():
            return []
        capped = max(1, min(int(limit), 100))
        dir_filter = direction.strip().lower()
        since_id = since_call_id.strip()

        lines = self.jsonl_path.read_text(encoding="utf-8").splitlines()
        seen_ids: set[str] = set()
        results: list[dict[str, Any]] = []
        for raw_line in reversed(lines):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            call_id = str(entry.get("call_id", ""))
            if not call_id or call_id in seen_ids:
                continue
            seen_ids.add(call_id)
            if since_id and call_id == since_id:
                break
            meta = entry.get("metadata") or {}
            rec_dir = str(meta.get("direction") or "")
            if not rec_dir:
                rec_dir = "inbound" if entry.get("route_used") == "sip_inbound" else "outbound"
            if dir_filter and rec_dir != dir_filter:
                continue
            transcript = str(entry.get("transcript") or "").strip()
            if with_transcript and not transcript:
                continue
            acked_at = str(meta.get("acked_at") or "")
            if pending_only and acked_at:
                continue
            results.append(
                {
                    "call_id": call_id,
                    "conversation_id": str(entry.get("conversation_id", "")),
                    "timestamp_ist": str(entry.get("timestamp_ist", "")),
                    "direction": rec_dir,
                    "route_used": str(entry.get("route_used", "")),
                    "status": str(entry.get("status", "")),
                    "transcript": transcript,
                    "instruction": clean_spoken_instruction(transcript),
                    "acked": bool(acked_at),
                    "acked_at": acked_at,
                    "duration_sec": float(entry.get("duration_sec", 0.0)),
                    "message_preview": str(entry.get("message_preview", "")),
                    "error": str(entry.get("error", "")),
                    "timings_ms": dict(meta.get("timings_ms") or {}),
                    "stt": dict(meta.get("stt") or {}),
                    "brief_shortcut": bool(meta.get("brief_shortcut", False)),
                }
            )
            if len(results) >= capped:
                break
        return results

    def stats_24h(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Return safe non-secret 24h call volume and outcome counts for /health (deduped by call_id)."""
        current = now if now is not None else datetime.now(IST)
        cutoff = current.timestamp() - 86400
        counts: dict[str, int] = {"total": 0, "answered": 0, "unanswered": 0, "blocked": 0, "failed": 0}
        last_status = ""
        if not self.jsonl_path.exists():
            return {**counts, "last_status": last_status}
        seen_ids: set[str] = set()
        for raw_line in reversed(self.jsonl_path.read_text(encoding="utf-8").splitlines()[-500:]):
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
                call_id = str(entry.get("call_id", ""))
                ts = datetime.fromisoformat(str(entry.get("timestamp_ist", ""))).timestamp()
            except (json.JSONDecodeError, ValueError):
                continue
            if call_id and call_id in seen_ids:
                continue
            if call_id:
                seen_ids.add(call_id)
            if ts < cutoff:
                continue
            counts["total"] += 1
            status = str(entry.get("status", ""))
            if not last_status:
                last_status = status
            if status == "answered":
                counts["answered"] += 1
            elif status == "unanswered":
                counts["unanswered"] += 1
            elif status.startswith("blocked"):
                counts["blocked"] += 1
            elif status == "failed":
                counts["failed"] += 1
        return {**counts, "last_status": last_status}

    def prune_old_records(self, retention_days: int = 30) -> int:
        """Delete per-call JSON files older than `retention_days` (returns removed count)."""
        if retention_days <= 0:
            return 0
        cutoff = datetime.now(IST).timestamp() - (retention_days * 86400)
        removed = 0
        for path in self.calls_dir.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed


class AgentContextStore:
    """Persist a compact agent context digest (`POST /context`) for fast brief-me / voice loop."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "agent_context.json"

    def save(
        self,
        *,
        summary: str,
        tasks: list[str] | None = None,
        persona: str = "",
        ttl_sec: int = 3600,
    ) -> dict[str, Any]:
        now = datetime.now(IST)
        clean_tasks = [str(t).strip()[:200] for t in (tasks or []) if str(t).strip()][:15]
        payload: dict[str, Any] = {
            "summary": str(summary or "").strip()[:3000],
            "tasks": clean_tasks,
            "persona": str(persona or "").strip()[:1500],
            "updated_at": now.isoformat(timespec="seconds"),
            "updated_ts": int(now.timestamp()),
            "ttl_sec": max(60, min(int(ttl_sec), 86400 * 7)),
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".ctx-", suffix=".tmp", dir=str(self.data_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return {**payload, "expired": False}

    def load(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        current_ts = int((now if now is not None else datetime.now(IST)).timestamp())
        updated_ts = int(data.get("updated_ts", 0))
        ttl_sec = int(data.get("ttl_sec", 3600))
        expired = (current_ts - updated_ts) > ttl_sec if updated_ts else True
        return {**data, "expired": expired}


def validate_webhook_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


async def post_reply_webhook(
    webhook_url: str,
    record: CallRecord,
    *,
    timeout: float = 10.0,
) -> bool:
    """POST the structured CallRecord JSON to an optional reply_webhook."""
    if not validate_webhook_url(webhook_url):
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(webhook_url, json=record.to_dict())
            return 200 <= resp.status_code < 300
    except httpx.HTTPError:
        return False
