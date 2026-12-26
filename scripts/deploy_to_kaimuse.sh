#!/usr/bin/env bash
set -euo pipefail

# Deploy muse-call to the kaimuse Linux VM over Tailscale SSH.
# Parameterized via .env: KAIMUSE_SSH_HOST, KAIMUSE_SSH_USER, KAIMUSE_REMOTE_DIR.
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

SSH_HOST="${KAIMUSE_SSH_HOST:-}"
SSH_USER="${KAIMUSE_SSH_USER:-}"
REMOTE_DIR="${KAIMUSE_REMOTE_DIR:-/opt/muse-call}"

if [[ -z "$SSH_HOST" || "$SSH_HOST" == \<* || -z "$SSH_USER" || "$SSH_USER" == \<* ]]; then
  echo "ERROR: Set KAIMUSE_SSH_HOST and KAIMUSE_SSH_USER in .env before deploying." >&2
  exit 1
fi

REMOTE="${SSH_USER}@${SSH_HOST}"
echo "==> Verifying SSH reachability to $REMOTE..."
ssh -o BatchMode=yes -o ConnectTimeout=5 "$REMOTE" "uname -a && python3 --version"

echo "==> Syncing repository (excluding .env, .venv, data/, models/, .git)..."
rsync -avz --delete \
  --exclude '.git' \
  --exclude '.env' \
  --exclude '.venv' \
  --exclude 'data/' \
  --exclude 'models/' \
  --exclude '__pycache__/' \
  "$REPO_DIR/" "${REMOTE}:${REMOTE_DIR}/"

echo "==> Installing systemd unit (requires sudo on remote)..."
ssh "$REMOTE" "sudo sed -e 's|__REMOTE_DIR__|${REMOTE_DIR}|g' -e 's|__RUN_USER__|${SSH_USER}|g' ${REMOTE_DIR}/deploy/muse-call.service | sudo tee /etc/systemd/system/muse-call.service >/dev/null && sudo systemctl daemon-reload"

echo "==> Sync complete. Next on ${REMOTE}:"
echo "    1. cd ${REMOTE_DIR} && bash scripts/install_linux.sh"
echo "    2. Copy/create ${REMOTE_DIR}/.env with chmod 600 (bind MUSE_CALL_HOST=<HOST_TAILSCALE_IP> or 127.0.0.1)"
echo "    3. sudo systemctl enable --now muse-call"
echo "    4. For /talk HTTPS (NO Funnel; use --https=8443 if port 443 is already used on the host):"
echo "       sudo tailscale serve --bg --https=8443 http://127.0.0.1:${MUSE_CALL_PORT:-8765}"
