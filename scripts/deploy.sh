#!/usr/bin/env bash
# Deploy an exact image digest to Render, verify the live revision,
# then move :production to it. Used by both deploy (CI) and rollback.
# Usage: bash scripts/deploy.sh <ghcr.io/...@sha256:...> <expected-commit-sha>
# Env:   RENDER_DEPLOY_HOOK_URL (secret), SERVICE_URL
# Requires a prior `docker login ghcr.io` with packages:write.
set -euo pipefail
IMAGE_REF="$1"
EXPECTED="$2"
REPO="${IMAGE_REF%@*}"   # strip "@sha256:..." -> ghcr.io/csilega/token-analyzer

echo "== Deploying $IMAGE_REF (expecting revision $EXPECTED)"
curl -fsS --get --data-urlencode "imgURL=$IMAGE_REF" "$RENDER_DEPLOY_HOOK_URL" > /dev/null

live=""
for i in $(seq 1 60); do
  live=$(curl -fs "$SERVICE_URL/version" 2>/dev/null \
    | python3 -c "import sys, json; print(json.load(sys.stdin)['revision'])" 2>/dev/null || true)
  echo "attempt $i: live='$live'"
  [ "$live" = "$EXPECTED" ] && break
  sleep 10
done

if [ "$live" != "$EXPECTED" ]; then
  echo "Timed out: production serves '$live', expected '$EXPECTED'."
  echo ":production NOT moved -- it still names what is actually running."
  exit 1
fi

# Only after verification: Render's own redeploys (env edits, manual
# deploys) pull :production, so it must name what production really runs.
echo "== Verified. Moving :production -> $IMAGE_REF"
docker buildx imagetools create --tag "$REPO:production" "$IMAGE_REF"