#!/usr/bin/env bash
set -euo pipefail

# Interactive onboarding helper to generate a secure .env (chmod 600) for a new deployment.
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${REPO_DIR}/.env"

if [[ -f "$ENV_FILE" ]]; then
  echo "INFO: .env already exists at $ENV_FILE — leaving untouched."
  exit 0
fi

python3 - "$REPO_DIR/.env.example" "$ENV_FILE" <<'PY'
import os, secrets, sys
from pathlib import Path

tpl_path, out_path = Path(sys.argv[1]), Path(sys.argv[2])
text = tpl_path.read_text(encoding="utf-8")
token = secrets.token_urlsafe(32)
text = text.replace("<GENERATE_LONG_RANDOM_TOKEN>", token)

fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(text)
os.chmod(out_path, 0o600)
print(f"Created {out_path} (chmod 600) with a generated API_BEARER_TOKEN (value hidden).")
print("Fill in the remaining <PLACEHOLDER> lines before starting muse-call.")
PY
