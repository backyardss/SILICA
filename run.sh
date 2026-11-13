#!/usr/bin/env bash
# Start the AI Business Operator (API + PWA + worker) in one process.
#
# Precedence: variables already in the environment win over .env. This matters on
# hosts (Render, Docker, systemd) where the platform injects configuration: a
# stale .env must never silently override what the platform set.
set -euo pipefail
cd "$(dirname "$0")"

if [ -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|\#*) continue ;; esac
    key=${line%%=*}
    val=${line#*=}
    key=$(printf '%s' "$key" | tr -d '[:space:]')
    [ -n "$key" ] || continue
    # Only fill in variables that are not already set.
    if [ -z "$(printenv "$key" || true)" ]; then
      export "$key=$val"
    fi
  done < .env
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
