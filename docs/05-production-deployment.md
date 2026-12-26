# 05 — Production Deployment (Ubuntu Linux VM)

## Least-Privilege `systemd` Unit
Install `deploy/muse-call.service` (already sets `ProtectSystem=strict`, `ProtectHome=true`, `NoNewPrivileges=true`, `MemoryMax=1536M`, `StartLimitIntervalSec=60`, `StartLimitBurst=5`, and reboot-safe `ExecStartPre` for `/tmp/muse-call/*`):

```bash
sudo useradd --system --home-dir /opt/muse-call --shell /usr/sbin/nologin muse-call || true
sudo chown -R muse-call:muse-call /opt/muse-call
sudo chmod 600 /opt/muse-call/.env
sudo install -m 644 /opt/muse-call/deploy/muse-call.tmpfiles.conf /etc/tmpfiles.d/muse-call.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/muse-call.conf
sed -e 's|__REMOTE_DIR__|/opt/muse-call|g' -e 's|__RUN_USER__|muse-call|g' \
  /opt/muse-call/deploy/muse-call.service | sudo tee /etc/systemd/system/muse-call.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now muse-call
sudo systemctl status muse-call --no-pager
```

## Tailscale-Only HTTPS Proxy (Zero Public Ports)
For Bark's `/talk` mobile microphone page (iOS Safari requires HTTPS for mic access):
```bash
# Use --https=8443 if port 443 is already used by another service/Funnel on this host.
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8765
sudo tailscale serve status   # Confirm NO Funnel is enabled for muse-call!
```

## Tailscale ACL Example
Restrict access strictly to the owner's agent node and iPhone:
```json
{
  "grants": [
    {
      "src": ["<AGENT_NODE>", "<OWNER_IPHONE>"],
      "dst": ["<MUSE_CALL_VM>"],
      "ip": ["tcp:8765", "tcp:8443"]
    }
  ]
}
```

## Inbound Calling Mode
Set in `.env` and restart `muse-call`:
```env
INBOUND_ENABLED=true
INBOUND_GREETING=Hey, go ahead. What should I pass to your agent?
INBOUND_MAX_DURATION_SEC=45
INBOUND_WEBHOOK_URL=http://<AGENT_NODE>:9000/inbound
INBOUND_NOTIFY_TELEGRAM=true
```
- Keeps `baresip` registered 24/7 (~15 MB idle RAM).
- Strictly allow-lists `<OWNER_SIP_USER>@sip.linphone.org` (instant `603 Decline` to anyone else).
- Outbound `POST /call` cleanly pauses the idle listener, places the outbound call, and automatically restarts the listener when finished.

## Operations & Maintenance
- **Operator console:** `https://<VM_TS_NET_HOSTNAME>:8443/dashboard` (or `http://<VM_TAILSCALE_IP>:8765/dashboard`).
- **Kill switch:** `sudo -u muse-call touch /opt/muse-call/.muse-call-disabled` (or `/stop` in Telegram, or toggle in `/dashboard`).
- **Preflight check (incl. `PATCHES.json` SHA256):** `sudo -u muse-call bash -c 'cd /opt/muse-call && .venv/bin/python3 scripts/doctor.py --live'`
- **Logs:** `sudo journalctl -u muse-call -n 50 --no-pager`
- **Pruning old call JSON files:** `CallStorage.prune_old_records(retention_days=30)` (raw `.wav` files are automatically deleted immediately after transcription).
