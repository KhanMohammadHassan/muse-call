# 01 — 15-Minute Quickstart

Follow this linear checklist to stand up a fresh `muse-call` instance on an Ubuntu Linux VM (24/7).

## Prerequisites
- Ubuntu 22.04 / 24.04 / 26.04 VM (`2+ vCPU`, `4+ GB RAM`, `10+ GB free disk`).
- Tailscale installed on both the VM and the owner's iPhone.
- Outbound access allowed: `sip.linphone.org:5061/tcp`, `stun.l.google.com:19302/udp`, ephemeral UDP, `api.day.app:443`, `api.telegram.org:443`.

## Step 1 — Clone & Install Dependencies
```bash
sudo useradd --system --home-dir /opt/muse-call --shell /usr/sbin/nologin muse-call || true
git clone <YOUR_PRIVATE_REPO_URL> /opt/muse-call
cd /opt/muse-call
bash scripts/install_linux.sh
```
This automatically builds patched **`libre 4.14.0` + `baresip 4.14.0`** (with `opus.so`, `sndfile.so`, and the `sips:` Record-Route TLS fix) into `/opt/muse-call/baresip`, sets up `.venv`, and installs `edge-tts`, `piper-tts`, and `faster-whisper`.

## Step 2 — Generate `.env` (`chmod 600`)
```bash
bash scripts/setup_wizard.sh
```
Edit `.env` and fill in your **own** accounts (see [`02-iphone-onboarding.md`](02-iphone-onboarding.md)):
- `MUSE_CALL_HOST=<VM_TAILSCALE_IP>` *(never `0.0.0.0`)*
- `MUSE_CALL_TS_HOST=<VM_TS_NET_HOSTNAME>:8443`
- `AGENT_SIP_USER`, `AGENT_SIP_PASSWORD`, `KHAN_SIP_USER` *(owner's SIP username)*
- `BARK_KEY`, `TELEGRAM_BOT_TOKEN`
- Optional inbound calling: `INBOUND_ENABLED=true`, `INBOUND_GREETING=...`

## Step 3 — Fetch Telegram Chat ID & Run Preflight Doctor
Send `hi` once to your new Telegram bot, then run:
```bash
.venv/bin/python3 scripts/check_live.py --find-chat-id
# Paste TELEGRAM_CHAT_ID into .env, then run:
.venv/bin/python3 scripts/doctor.py --live
```

![muse-call doctor passing all checks](media/doctor-demo.svg)

## Step 4 — Enable `systemd` & Tailscale HTTPS (`:8443`)
See [`05-production-deployment.md`](05-production-deployment.md), then verify:
```bash
curl -fsS http://<VM_TAILSCALE_IP>:8765/health | python3 -m json.tool
```

## Step 5 — First Live Call Test
```bash
bin/muse-call --urgency urgent --message "Hello! Your private AI voice calling system is live."
```
