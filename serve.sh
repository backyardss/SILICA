#!/usr/bin/env bash
# Supervised launcher: keeps the AI Business Operator running.
#
# Why this exists: the plain "start uvicorn in the background" approach dies for
# good when the container or session restarts, and the public URL then returns
# 502 with nothing to bring it back. This script installs missing dependencies,
# then restarts the server whenever it exits, so the app self-heals.
#
# Usage:
#   ./serve.sh              # run in the foreground, supervised
#   nohup ./serve.sh > /tmp/operator.log 2>&1 &   # run detached
#   ./serve.sh --once       # run once without the restart loop (for CI/systemd)
set -uo pipefail
cd "$(dirname "$0")"

# Load .env without clobbering anything the platform already set.
if [ -f .env ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|\#*) continue ;; esac
    key=${line%%=*}; val=${line#*=}
    key=$(printf '%s' "$key" | tr -d '[:space:]')
    [ -n "$key" ] || continue
    if [ -z "$(printenv "$key" || true)" ]; then export "$key=$val"; fi
  done < .env
fi

if [ -z "${OPERATOR_TOKEN:-}" ]; then
  echo "ERROR: OPERATOR_TOKEN is not set. Run ./install.sh first, or create .env from .env.example."
  exit 1
fi

# Install dependencies if any import is missing (a container reset can wipe them).
if ! python3 -c "import uvicorn, fastapi, httpx" >/dev/null 2>&1; then
  echo "[serve] installing dependencies from requirements.txt ..."
  python3 -m pip install -q -r requirements.txt || {
    echo "[serve] dependency install failed"; exit 1; }
fi

export DATA_DIR="${DATA_DIR:-./data}"
mkdir -p "$DATA_DIR"

PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"

# Single-instance guard. Two supervisors on the same port fight over it and leave
# a trail of orphaned uvicorn processes, so refuse to start a second one.
LOCK="${TMPDIR:-/tmp}/ai-operator-${PORT}.lock"
if [ -f "$LOCK" ]; then
  other=$(cat "$LOCK" 2>/dev/null || true)
  if [ -n "$other" ] && kill -0 "$other" 2>/dev/null; then
    echo "[serve] another supervisor (pid $other) already owns port ${PORT}; exiting."
    exit 0
  fi
  echo "[serve] clearing stale lock for port ${PORT}"
fi
echo $$ > "$LOCK"
trap 'rm -f "$LOCK"' EXIT INT TERM

ONCE=0
[ "${1:-}" = "--once" ] && ONCE=1

backoff=3
while true; do
  start=$(date +%s)
  echo "[serve] $(date -u +%FT%TZ) starting server on ${HOST}:${PORT}"
  python3 -m uvicorn app.main:app --host "${HOST}" --port "${PORT}" \
    --workers 1 --proxy-headers --forwarded-allow-ips='*'
  code=$?
  ran=$(( $(date +%s) - start ))
  if [ "$ONCE" = "1" ]; then exit "$code"; fi
  echo "[serve] server exited (code $code) after ${ran}s"
  # A long healthy run means the crash was likely one-off; reset the backoff.
  if [ "$ran" -gt 60 ]; then backoff=3; fi
  echo "[serve] restarting in ${backoff}s"
  sleep "$backoff"
  backoff=$(( backoff * 2 )); [ "$backoff" -gt 60 ] && backoff=60
done
