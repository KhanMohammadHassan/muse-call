#!/usr/bin/env python3
"""Preflight diagnostics (`muse-call doctor`) for new and existing deployments.

Never prints secret values. Run: .venv/bin/python3 scripts/doctor.py [--live]
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from muse_call.config import detect_tailscale_cli, load_settings, validate_bind_host
from muse_call.sip_client import audit_baresip_modules, detect_baresip_binary


def _check(label: str, ok: bool, detail: str = "") -> bool:
    icon = "PASS" if ok else "FAIL"
    suffix = f" — {detail}" if detail else ""
    print(f"[{icon}] {label}{suffix}")
    return ok


async def _sip_dry_run(timeout_sec: float = 6.0) -> bool:
    settings = load_settings()
    if not settings.sip_configured():
        return _check("SIP TLS registration", False, "SIP credentials missing in .env")
    from muse_call.sip_client import render_baresip_config

    render_baresip_config(settings)
    proc = await asyncio.create_subprocess_exec(
        detect_baresip_binary(),
        "-f",
        str(settings.baresip_config_dir),
        "-c",
        "-t",
        str(int(timeout_sec)),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out_b, _ = await proc.communicate()
    out = out_b.decode("utf-8", errors="replace")
    ok = "200 Registration successful" in out or "200 OK" in out
    return _check("SIP TLS registration", ok, "200 OK" if ok else "registration did not succeed")


async def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight check for muse-call.")
    parser.add_argument("--live", action="store_true", help="Run a short live SIP TLS registration check")
    args = parser.parse_args()

    all_ok = True
    env_file = REPO_ROOT / ".env"
    all_ok &= _check(".env exists", env_file.exists(), str(env_file))
    if env_file.exists():
        mode = env_file.stat().st_mode & 0o777
        all_ok &= _check(".env permissions == 0600", mode == 0o600, f"got {oct(mode)}")

    try:
        settings = load_settings()
        validate_bind_host(settings.api_host)
        all_ok &= _check("Non-wildcard bind host", True, f"{settings.api_host}:{settings.api_port}")
    except Exception as exc:  # noqa: BLE001
        all_ok &= _check("Config / bind host", False, str(exc))
        return 1

    try:
        b_bin = detect_baresip_binary()
        all_ok &= _check("baresip binary", True, b_bin)
    except RuntimeError as exc:
        all_ok &= _check("baresip binary", False, str(exc))

    audit = audit_baresip_modules()
    mods = set(audit.get("modules", []))
    required = ("ctrl_tcp.so", "menu.so", "aufile.so", "g711.so", "srtp.so", "opus.so", "sndfile.so")
    missing = [m for m in required if m not in mods]
    all_ok &= _check(
        "baresip required modules",
        not missing,
        "all present" if not missing else f"missing: {', '.join(missing)}",
    )

    all_ok &= _check("ffmpeg installed", bool(shutil.which("ffmpeg")), shutil.which("ffmpeg") or "not on PATH")
    all_ok &= _check("Tailscale CLI", bool(detect_tailscale_cli()), detect_tailscale_cli() or "not found")
    all_ok &= _check(
        "API_BEARER_TOKEN set",
        bool(settings.api_bearer_token and not settings._is_placeholder(settings.api_bearer_token)),
    )
    all_ok &= _check("SIP credentials set", settings.sip_configured(), settings.sip_domain)
    all_ok &= _check("Bark key set", settings.bark_configured())
    all_ok &= _check("Telegram configured", settings.telegram_configured())
    all_ok &= _check("edge-tts installed", importlib.util.find_spec("edge_tts") is not None)
    all_ok &= _check("faster-whisper installed", importlib.util.find_spec("faster_whisper") is not None)

    try:
        from muse_call.api import check_patch_integrity

        p_info = check_patch_integrity()
        if p_info.get("checked", 0) > 0:
            all_ok &= _check(
                "Patched binaries (PATCHES.json)",
                bool(p_info.get("ok")),
                f"{p_info.get('checked')} verified" if p_info.get("ok") else str(p_info.get("detail")),
            )
        else:
            print(f"[WARN] Patched binaries (PATCHES.json) — {p_info.get('detail')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] Patched binaries check skipped — {exc}")

    if args.live:
        all_ok &= await _sip_dry_run()

    print("RESULT:", "ALL CHECKS PASSED" if all_ok else "SOME CHECKS FAILED")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
