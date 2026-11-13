#!/usr/bin/env bash
# Create the GitHub repo and push this project, in one command.
#
# The token in this environment is read-only for the GitHub API (no "repo"
# scope), so repo creation cannot be automated from here. Run this yourself
# with a token that has the "repo" scope (classic) or Contents+Administration
# write (fine-grained). It creates a private repo and pushes the current branch.
#
# Usage:
#   export GITHUB_TOKEN=ghp_xxx      # token with repo-creation rights
#   ./scripts/push_to_github.sh [repo-name]
#
# The default repo name is "ai-business-operator".
set -euo pipefail

REPO_NAME="${1:-ai-business-operator}"
: "${GITHUB_TOKEN:?Set GITHUB_TOKEN to a token that can create repositories}"

OWNER=$(curl -fsS -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  https://api.github.com/user | python3 -c "import sys,json;print(json.load(sys.stdin)['login'])")
echo "GitHub user: $OWNER"

echo "Creating private repo $OWNER/$REPO_NAME (ok if it already exists)"
curl -sS -X POST -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/user/repos \
  -d "{\"name\":\"${REPO_NAME}\",\"private\":true,\"description\":\"Autonomous AI business operator: phone-first PWA + FastAPI worker\"}" \
  | python3 -c "
import sys,json
d=json.load(sys.stdin)
if d.get('full_name'):
    print('  created', d['full_name'])
else:
    print('  note:', d.get('message','already exists or no change'))
"

BRANCH=$(git rev-parse --abbrev-ref HEAD)
git remote remove origin 2>/dev/null || true
git remote add origin "https://${GITHUB_TOKEN}@github.com/${OWNER}/${REPO_NAME}.git"

echo "Pushing $BRANCH"
git push -u origin "$BRANCH"

echo
echo "Pushed to https://github.com/${OWNER}/${REPO_NAME}"
echo "Next: open https://github.com/${OWNER}/${REPO_NAME}/settings/secrets/actions and add"
echo "  OPERATOR_TOKEN      a long random string for login"
echo "  RENDER_API_KEY      optional, for the automated deploy workflow"
