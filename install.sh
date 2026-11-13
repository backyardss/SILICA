#!/usr/bin/env bash
# One-command installer for the AI Business Operator.
#
# Does everything that can be automated: installs dependencies, writes .env with a
# fresh random operator token (unless one exists), then starts the supervised
# server. Nothing here needs the cloud or an account.
#
# Usage:
#   ./install.sh                 # install and start (foreground)
#   ./install.sh --detach        # install and start in the background
#   PORT=12000 ./install.sh      # override any setting via the environment
set -uo pipefail
cd "$(dirname "$0")"

echo "==> AI Business Operator installer"

PY=python3
command -v "$PY" >/dev/null 2>&1 || { echo "python3 is required"; exit 1; }

echo "==> Installing Python dependencies"
$PY -m pip install -q -r requirements.txt || { echo "dependency install failed"; exit 1; }

if [ ! -f .env ]; then
  echo "==> Creating .env with a random operator token"
  token=$($PY -c "import secrets;print(secrets.token_urlsafe(32))")
  cat > .env <<EOF
OPERATOR_TOKEN=$token
PORT=${PORT:-8000}
HOST=0.0.0.0
DATA_DIR=./data
COOKIE_SECURE=0
DEFAULT_PROVIDER=pollinations
EOF
  echo "    Operator token written to .env (keep this file private):"
  echo "    $token"
else
  echo "==> Keeping existing .env"
fi

chmod +x serve.sh run.sh 2>/dev/null || true

if [ "${1:-}" = "--detach" ]; then
  echo "==> Starting in the background (log: /tmp/operator.log)"
  nohup ./serve.sh > /tmp/operator.log 2>&1 &
  sleep 6
  port=$(grep -E '^PORT=' .env | cut -d= -f2)
  port=${port:-8000}
  if curl -fsS "http://127.0.0.1:${port}/api/health" >/dev/null 2>&1; then
    echo "==> Running. Health: http://127.0.0.1:${port}/api/health"
  else
    echo "==> Started, but health check not passing yet. See /tmp/operator.log"
  fi
else
  echo "==> Starting (Ctrl+C to stop). Log streams below."
  exec ./serve.sh
fi
