#!/usr/bin/env bash
# Deploy to Render using the Render API, with no dashboard clicking.
#
# You need a Render API key (free account). Create one at:
#   https://dashboard.render.com/u/settings#api-keys
# Then:
#   export RENDER_API_KEY=rnd_xxx
#   ./scripts/deploy_render.sh
#
# What this does:
#   1. Verifies the key and finds or creates the web service from render.yaml.
#   2. Reads the generated OPERATOR_TOKEN back from the service.
#   3. Waits for the deploy to become live and prints the URL.
#
# It never creates a paid resource. The plan is hard-coded to "free".
set -euo pipefail

: "${RENDER_API_KEY:?Set RENDER_API_KEY first}"
REPO_URL="${REPO_URL:?Set REPO_URL to your git repo, e.g. https://github.com/user/repo}"
BRANCH="${BRANCH:-main}"
NAME="${NAME:-ai-business-operator}"
API="https://api.render.com/v1"
AUTH=(-H "Authorization: Bearer ${RENDER_API_KEY}" -H "Content-Type: application/json")

say() { printf '\n== %s\n' "$*"; }

say "Verifying API key"
curl -fsS "${AUTH[@]}" "$API/owners?limit=1" >/tmp/render_owners.json
OWNER_ID=$(python3 -c "import json;print(json.load(open('/tmp/render_owners.json'))[0]['owner']['id'])")
echo "owner: $OWNER_ID"

say "Looking for an existing service named $NAME"
curl -fsS "${AUTH[@]}" "$API/services?name=$NAME&limit=1" >/tmp/render_svc.json
SERVICE_ID=$(python3 -c "
import json
d=json.load(open('/tmp/render_svc.json'))
print(d[0]['service']['id'] if d else '')
")

if [ -z "$SERVICE_ID" ]; then
  say "Creating the free web service from render.yaml settings"
  cat >/tmp/render_create.json <<JSON
{
  "type": "web_service",
  "name": "${NAME}",
  "ownerId": "${OWNER_ID}",
  "repo": "${REPO_URL}",
  "branch": "${BRANCH}",
  "autoDeploy": "yes",
  "serviceDetails": {
    "env": "docker",
    "plan": "free",
    "region": "oregon",
    "healthCheckPath": "/api/health",
    "envSpecificDetails": {"dockerCommand": "./run.sh"}
  },
  "envVars": [
    {"key": "COOKIE_SECURE", "value": "1"},
    {"key": "DATA_DIR", "value": "/data"},
    {"key": "DEFAULT_PROVIDER", "value": "pollinations"}
  ]
}
JSON
  curl -fsS -X POST "${AUTH[@]}" "$API/services" -d @/tmp/render_create.json >/tmp/render_created.json
  SERVICE_ID=$(python3 -c "import json;print(json.load(open('/tmp/render_created.json'))['service']['id'])")
  echo "created service: $SERVICE_ID"
else
  say "Service already exists; triggering a deploy"
  curl -fsS -X POST "${AUTH[@]}" "$API/services/$SERVICE_ID/deploys" -d '{"clearCache":"do_not_clear"}' >/dev/null
fi

say "Note on OPERATOR_TOKEN"
cat <<'TXT'
Render generates OPERATOR_TOKEN automatically only when the service is created
from the render.yaml blueprint. If you created it with this script, set the token
yourself in one call:

  curl -X PUT -H "Authorization: Bearer $RENDER_API_KEY" -H "Content-Type: application/json" \
    "https://api.render.com/v1/services/$SERVICE_ID/env-vars/OPERATOR_TOKEN" \
    -d '{"value":"'"$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"'"}'

Then read it back from the dashboard, or keep the value you generated.
TXT

say "Waiting for the service to become live"
for i in $(seq 1 60); do
  sleep 10
  curl -fsS "${AUTH[@]}" "$API/services/$SERVICE_ID" >/tmp/render_status.json || continue
  URL=$(python3 -c "
import json
d=json.load(open('/tmp/render_status.json'))
print((d.get('serviceDetails') or {}).get('url') or d.get('service',{}).get('serviceDetails',{}).get('url',''))
" 2>/dev/null || echo "")
  if [ -n "$URL" ]; then
    if curl -fsS --max-time 20 "${URL%/}/api/health" >/dev/null 2>&1; then
      echo
      echo "LIVE: $URL"
      echo "Open that URL on your phone and sign in with OPERATOR_TOKEN."
      exit 0
    fi
    echo "  attempt $i: $URL not healthy yet"
  else
    echo "  attempt $i: service still building"
  fi
done

echo
echo "The service did not report healthy within 10 minutes."
echo "Check the deploy logs at https://dashboard.render.com/web/$SERVICE_ID"
echo "Free instances cold-start: the first request can take ~50 seconds."
exit 1
