#!/usr/bin/env bash
# Push this project to an EXISTING GitHub repo (no repo creation, no PR).
#
# The token available inside the OpenHands container is a read-only GitHub App
# installation token: every write returns
#   "403 Resource not accessible by integration"
# so the push cannot be done from there. Run this on any machine where you have a
# token that can write to the target repo.
#
# Usage:
#   export GITHUB_TOKEN=ghp_xxx          # token with "repo" scope (classic)
#   ./scripts/push_to_repo.sh [owner/repo] [branch]
#
# Defaults: owner/repo = backyardss/SILICA, branch = ai-business-operator
#
# This pushes a branch only. It does not open a pull request.
set -euo pipefail

REPO="${1:-backyardss/SILICA}"
BRANCH="${2:-ai-business-operator}"
: "${GITHUB_TOKEN:?Set GITHUB_TOKEN to a token that can write to ${REPO}}"

cd "$(dirname "$0")/.."

echo "==> Verifying write access to ${REPO}"
if ! curl -fsS -o /dev/null -H "Authorization: Bearer ${GITHUB_TOKEN}" \
     "https://api.github.com/repos/${REPO}"; then
  echo "ERROR: cannot read ${REPO} with this token."; exit 1
fi

echo "==> Fetching current refs"
git remote remove target 2>/dev/null || true
git remote add target "https://${GITHUB_TOKEN}@github.com/${REPO}.git"
git fetch target --quiet || true

echo "==> Pushing ${BRANCH} to ${REPO}"
# The target repo has its own unrelated history (a lone "Initial commit"), so a
# plain push of a new branch name is correct here: it adds a branch without
# touching main and without needing a common ancestor.
git push target "HEAD:refs/heads/${BRANCH}"

# Keep the credential out of .git/config after the push.
git remote set-url target "https://github.com/${REPO}.git"

echo
echo "Pushed ${BRANCH} to https://github.com/${REPO}/tree/${BRANCH}"
echo "No pull request was created (as requested)."
