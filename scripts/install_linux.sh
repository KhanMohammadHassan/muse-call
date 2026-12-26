#!/usr/bin/env bash
set -euo pipefail

# Linux VM installer for muse-call (tested on Ubuntu 26.04 x86_64).
# Builds patched libre 4.14.0 + baresip 4.14.0 into $BARESIP_PREFIX (default: /opt/muse-call/baresip)
# so Flexisip's `Record-Route: <sips:...>` does not abort ACK with ENOSYS [78].
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

BARESIP_PREFIX="${BARESIP_PREFIX:-/opt/muse-call/baresip}"
PATCH_FILE="${REPO_DIR}/scripts/patches/libre-sips-route.patch"
BARESIP_SRTP_PATCH="${REPO_DIR}/scripts/patches/baresip-srtp-prefer-gcm.patch"

echo "==> Installing system build & runtime packages..."
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  cmake \
  pkg-config \
  build-essential \
  git \
  libsndfile1-dev \
  libopus-dev \
  libssl-dev \
  ffmpeg \
  python3 \
  python3-venv \
  python3-pip \
  ca-certificates

if [[ ! -x "${BARESIP_PREFIX}/bin/baresip" ]]; then
  echo "==> Building patched libre v4.14.0 + baresip v4.14.0 into ${BARESIP_PREFIX}..."
  BUILD_TMP="$(mktemp -d /tmp/muse-call-build.XXXXXX)"
  trap 'rm -rf "$BUILD_TMP"' EXIT

  git clone --depth 1 --branch v4.14.0 https://github.com/baresip/re.git "${BUILD_TMP}/re"
  cd "${BUILD_TMP}/re"
  git apply "$PATCH_FILE"
  cmake -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$BARESIP_PREFIX"
  cmake --build build -j"$(nproc)"
  cmake --install build

  git clone --depth 1 --branch v4.14.0 https://github.com/baresip/baresip.git "${BUILD_TMP}/baresip"
  cd "${BUILD_TMP}/baresip"
  git apply "$BARESIP_SRTP_PATCH"
  PKG_CONFIG_PATH="${BARESIP_PREFIX}/lib/pkgconfig" \
  cmake -B build -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="$BARESIP_PREFIX" \
    -DCMAKE_PREFIX_PATH="$BARESIP_PREFIX" \
    -DCMAKE_INSTALL_RPATH="${BARESIP_PREFIX}/lib"
  cmake --build build -j"$(nproc)"
  cmake --install build

  BARESIP_PREFIX="$BARESIP_PREFIX" python3 - <<'PY'
import hashlib, json, os
from pathlib import Path
prefix = Path(os.environ["BARESIP_PREFIX"])
files = {}
for rel in ("lib/libre.so", "lib/baresip/modules/srtp.so"):
    p = prefix / rel
    if p.exists():
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
stamp = {
    "re_tag": "v4.14.0",
    "baresip_tag": "v4.14.0",
    "patches": ["libre-sips-route.patch", "baresip-srtp-prefer-gcm.patch"],
    "files": files,
}
(prefix / "PATCHES.json").write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
PY

  cd "$REPO_DIR"
else
  echo "==> Patched baresip already installed at ${BARESIP_PREFIX}/bin/baresip"
fi

echo "==> Creating/updating .venv..."
[[ -d .venv ]] || python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e ".[dev]"

if [[ "${INSTALL_VOICE:-1}" == "1" ]]; then
  echo "==> Installing edge-tts + piper-tts + faster-whisper (av<19)..."
  pip install "edge-tts==7.4.2" "piper-tts==1.9.2" "faster-whisper==1.2.1" "av>=14,<19"
  # Avoid pulling multi-GB CUDA PyTorch wheels on CPU-only VMs; set INSTALL_SILERO=1 for CPU-only torch + silero-vad.
  if [[ "${INSTALL_SILERO:-0}" == "1" ]]; then
    pip install --index-url https://download.pytorch.org/whl/cpu torch
    pip install "silero-vad[onnx-cpu]==6.3"
  else
    echo "Skipping silero-vad/torch (keeping VM lean; using VAD_BACKEND=energy)."
  fi
  mkdir -p models/piper
  python3 -m piper_tts.download_voices --download-dir models/piper \
    "${PIPER_VOICE_MODEL:-en_US-lessac-medium}" \
    "${PIPER_HINDI_VOICE_MODEL:-hi_IN-priyamvada-medium}"
fi

echo "==> Ensuring runtime temp dirs (no spaces)..."
mkdir -p /tmp/muse-call/baresip /tmp/muse-call/audio /tmp/muse-call/rec data/calls
chmod +x bin/muse-call

echo "==> Auditing baresip modules..."
python3 - <<'PY'
import json
from muse_call.sip_client import audit_baresip_modules, detect_baresip_binary
print("BINARY:", detect_baresip_binary())
audit = audit_baresip_modules()
print(json.dumps({k: v for k, v in audit.items() if k != "modules"}, indent=2))
PY

echo "==> Done! If port 443 is already in use on your host (e.g., an existing Tailscale Funnel),"
echo "    use a separate tailnet-only port: tailscale serve --bg --https=8443 http://127.0.0.1:${MUSE_CALL_PORT:-8765}  (NO Funnel!)"
