#!/usr/bin/env bash
set -euo pipefail

# macOS dev installer for muse-call (zero-cost local dependencies only)
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

echo "==> Checking Homebrew dependencies (baresip, ffmpeg)..."
if ! command -v brew >/dev/null 2>&1; then
  echo "ERROR: Homebrew is required on macOS." >&2
  exit 1
fi
command -v baresip >/dev/null 2>&1 || brew install baresip
command -v ffmpeg >/dev/null 2>&1 || brew install ffmpeg

echo "==> Selecting Python 3.12..."
PYTHON_BIN=""
if [[ -x "$HOME/.pyenv/versions/3.12.16/bin/python3" ]]; then
  PYTHON_BIN="$HOME/.pyenv/versions/3.12.16/bin/python3"
elif command -v python3.12 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3.12)"
else
  echo "ERROR: Python 3.12 not found. Install via 'pyenv install 3.12.16' or 'brew install python@3.12'." >&2
  exit 1
fi

echo "==> Creating/updating .venv with $PYTHON_BIN..."
[[ -d .venv ]] || "$PYTHON_BIN" -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e ".[dev]"
if [[ "${INSTALL_VOICE:-0}" == "1" ]]; then
  pip install -r requirements.txt
  mkdir -p models/piper
  python3 -m piper_tts.download_voices --download-dir models/piper "${PIPER_VOICE_MODEL:-en_US-lessac-medium}"
fi

echo "==> Auditing baresip modules..."
BARESIP_MOD_DIR="$(brew --prefix baresip)/lib/baresip/modules"
ls -1 "$BARESIP_MOD_DIR"/*.so | xargs -n1 basename | sort

echo "==> Tailscale CLI check..."
TS_BIN="$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)"
echo "Tailscale CLI: $TS_BIN"

echo "==> Done. Copy .env.example to .env (chmod 600 .env) before live calling."
