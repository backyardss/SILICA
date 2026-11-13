#!/usr/bin/env bash
# Start the AI Business Operator (API + PWA + worker) in one process.
set -euo pipefail
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

if [ -z "${OPERATOR_TOKEN:-}" ]; then
  echo "ERROR: OPERATOR_TOKEN is not set."
  echo "Create a .env from .env.example and set a long random token:"
  echo "  python3 -c \"import secrets;print('OPERATOR_TOKEN='+secrets.token_urlsafe(32))\" >> .env"
  exit 1
fi

export DATA_DIR="${DATA_DIR:-./data}"
mkdir -p "$DATA_DIR"

exec python3 -m uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}" \
  --workers 1 --proxy-headers --forwarded-allow-ips='*'
