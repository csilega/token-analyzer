#!/usr/bin/env bash
# Smoke-test a built image: does the shipped artifact boot and serve?
# Usage: bash scripts/smoke_test.sh <image-ref>
set -euo pipefail
IMAGE="$1"

echo "== Runs as non-root"
test "$(docker run --rm "$IMAGE" whoami)" = "appuser"

echo "== No env/secret files baked in (the public-image decision depends on this)"
if docker run --rm "$IMAGE" sh -c \
    "find / -name '.env*' -not -name '.env.example' -not -path '/proc/*' 2>/dev/null | grep -q ."; then
  echo "Found .env files inside the image"; exit 1
fi

echo "== Tokenizers baked in (no network at all)"
docker run --rm --network none "$IMAGE" python -c \
  "from token_analyzer.registry import SUPPORTED_MODELS, get_adapter; [get_adapter(m).encode('hi') for m in SUPPORTED_MODELS]"

echo "== Refuses to start without required config"
if docker run --rm "$IMAGE" python -c "import api.app.main" 2>/dev/null; then
  echo "App imported without CORS_ALLOW_ORIGINS -- fail-fast is broken"; exit 1
fi

echo "== Honors \$PORT, boots and serves"
docker run -d --name smoke -p 8080:9000 -e PORT=9000 \
  -e CORS_ALLOW_ORIGINS=http://localhost:5173 "$IMAGE" >/dev/null
trap 'rc=$?; [ $rc -ne 0 ] && docker logs smoke; docker rm -f smoke >/dev/null 2>&1; exit $rc' EXIT
for i in $(seq 1 30); do curl -fs http://localhost:8080/health/live >/dev/null && break; sleep 1; done
curl -fs http://localhost:8080/health/live
curl -fs -X POST http://localhost:8080/analyze -H 'Content-Type: application/json' \
  -d '{"text": "hello world", "model": "gpt-4"}' >/dev/null

echo "== /metrics is not exposed by default"
code=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/metrics/)
test "$code" = "404"

echo "Smoke test passed"