#!/usr/bin/env bash
# Worst-case memory check: does one maximum-size request fit in production's memory limit?
#
# Runs the image under the same memory limit as production (512 MiB, no swap), sends a single
# /compare request at the input cap listing every supported model, using the text that yields
# the most tokens per character for this image's own tokenizers, then checks that the container
# was not OOM-killed and is still healthy. Prints the peak memory so the README can quote it.
#
# The cap and the model list are read from inside the image, so the test scales with them.
#
# Usage: bash scripts/memory_worst_case.sh <image-ref>
# Optional env: MEMORY_LIMIT (default 512m), CPUS (e.g. 0.1 to mimic Render; slower),
#               REQUEST_TIMEOUT seconds (default 900),
#               CHARS (default: the cap) to measure a smaller request when sizing a fix
set -euo pipefail
# Git Bash on Windows rewrites arguments that start with "/" into Windows paths, which would break
# the in-container paths passed to `docker exec` below. This turns that off (no effect on Linux).
export MSYS_NO_PATHCONV=1
IMAGE="$1"
MEMORY_LIMIT="${MEMORY_LIMIT:-512m}"
REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-900}"
NAME="memtest"
PORT=8081
# Relative work dir: plain relative paths mean the same thing to Linux tools and Windows-native curl.
WORK="$(mktemp -d ./.memtest.XXXXXX)"

cleanup() {
  rc=$?
  [ -n "${SAMPLER_PID:-}" ] && kill "$SAMPLER_PID" 2>/dev/null || true
  if [ $rc -ne 0 ]; then docker logs --tail 50 "$NAME" 2>/dev/null || true; fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== Building the worst-case payload with the image's own tokenizers (offline)"
# Candidates are generated with a fixed seed so runs are reproducible. Each candidate is scored by
# its total token count across every supported model on a sample; the densest one is expanded to
# the full cap. The cap counts characters (code points), so rare 4-byte characters can cost up to
# ~4 tokens each under byte-level BPE.
docker run --rm -i --network none -e CHARS="${CHARS:-}" "$IMAGE" python - > "$WORK/payload.json" <<'PY'
import json, os, random, sys
from api.app.schemas import MAX_TEXT_LENGTH
from token_analyzer.registry import SUPPORTED_MODELS, get_adapter

rng = random.Random(1234)

def pick(ranges, n):
    out = []
    for _ in range(n):
        lo, hi = rng.choice(ranges)
        out.append(chr(rng.randint(lo, hi)))
    return "".join(out)

CANDIDATES = {
    "ascii_a": lambda n: "a" * n,                                    # the old load-test baseline
    "ascii_random": lambda n: pick([(0x21, 0x7E)], n),               # punctuation-heavy ASCII
    "cjk_bmp": lambda n: pick([(0x4E00, 0x9FFF)], n),                # common 3-byte CJK
    "cjk_ext_b": lambda n: pick([(0x20000, 0x2A6DF)], n),            # rare 4-byte CJK
    "emoji": lambda n: pick([(0x1F300, 0x1FAFF)], n),                # 4-byte emoji blocks
    "mixed_scripts": lambda n: pick([(0x0400, 0x04FF), (0x0600, 0x06FF), (0x0E00, 0x0E7F),
                                     (0x1F300, 0x1FAFF), (0x20000, 0x2A6DF)], n),
}

SAMPLE = 5_000
models = sorted(SUPPORTED_MODELS)
adapters = {m: get_adapter(m) for m in models}
scores = {}
for name, make in CANDIDATES.items():
    text = make(SAMPLE)
    scores[name] = sum(len(adapters[m].encode(text)) for m in models) / (SAMPLE * len(models))

best = max(scores, key=scores.get)
length = int(os.environ["CHARS"]) if os.environ.get("CHARS") else MAX_TEXT_LENGTH
for name, s in sorted(scores.items(), key=lambda kv: -kv[1]):
    print(f"   {name:14s} {s:.2f} tokens/char (avg across {len(models)} models)", file=sys.stderr)
text = CANDIDATES[best](length)
tokens = {m: len(adapters[m].encode(text)) for m in models}
print(f"   chosen: {best}, {length:,} chars (cap {MAX_TEXT_LENGTH:,}), models = {models}", file=sys.stderr)
print(f"   tokens: {sum(tokens.values()):,} total across models; per model {tokens}", file=sys.stderr)

json.dump({"text": text, "models": models}, sys.stdout)
PY
if [ ! -s "$WORK/payload.json" ]; then
  echo "FAIL: payload is empty -- the generator script never reached Python (is 'docker run -i' present?)"; exit 1
fi
echo "   payload: $(du -h "$WORK/payload.json" | cut -f1)"

echo "== Starting the image under --memory=$MEMORY_LIMIT with swap disabled"
# --memory-swap equal to --memory means no swap. Without it Docker allows extra swap and the test
# could pass on a machine where production would be killed.
CPU_ARGS=()
[ -n "${CPUS:-}" ] && CPU_ARGS=(--cpus "$CPUS")
docker run -d --name "$NAME" -p "$PORT:8000" \
  --memory "$MEMORY_LIMIT" --memory-swap "$MEMORY_LIMIT" "${CPU_ARGS[@]}" \
  -e CORS_ALLOW_ORIGINS=http://localhost:5173 "$IMAGE" >/dev/null
for i in $(seq 1 30); do curl -fs "http://localhost:$PORT/health/live" >/dev/null && break; sleep 1; done
curl -fs "http://localhost:$PORT/health/live" >/dev/null

read_mem() { docker exec "$NAME" cat "/sys/fs/cgroup/$1" 2>/dev/null || echo ""; }
IDLE=$(read_mem memory.current)

# Sample memory in the background as a fallback for kernels without memory.peak.
( max=0
  while true; do
    cur=$(read_mem memory.current); [ -z "$cur" ] && break
    [ "$cur" -gt "$max" ] && max=$cur && echo "$max" > "$WORK/sampled_peak"
    sleep 0.5
  done ) &
SAMPLER_PID=$!

echo "== Sending one /compare request at the cap (timeout ${REQUEST_TIMEOUT}s)"
START=$(date +%s)
# A dropped connection makes curl exit non-zero; keep whatever status it saw (e.g. 100 Continue).
CODE=$(curl -s -o "$WORK/response.json" -w '%{http_code}' --max-time "$REQUEST_TIMEOUT" \
  -X POST "http://localhost:$PORT/compare" -H 'Content-Type: application/json' \
  --data-binary "@$WORK/payload.json") || true
[ -z "$CODE" ] && CODE="000"
ELAPSED=$(( $(date +%s) - START ))

PEAK=$(read_mem memory.peak)
[ -z "$PEAK" ] && PEAK=$(cat "$WORK/sampled_peak" 2>/dev/null || echo "")
kill "$SAMPLER_PID" 2>/dev/null || true; SAMPLER_PID=""

STATE=$(docker inspect -f '{{.State.OOMKilled}} {{.State.Running}} {{.State.ExitCode}}' "$NAME")
read -r OOM RUNNING EXIT_CODE <<< "$STATE"

mib() { [ -n "$1" ] && echo "$(( $1 / 1048576 )) MiB" || echo "unavailable"; }
echo "   HTTP status:   $CODE (in ${ELAPSED}s)"
echo "   idle memory:   $(mib "$IDLE")"
echo "   peak memory:   $(mib "$PEAK") of $MEMORY_LIMIT"
echo "   response size: $(du -h "$WORK/response.json" 2>/dev/null | cut -f1 || true)"
[ -s "$WORK/response.json" ] || echo "   (no response body: the connection was dropped)"
echo "   container:     OOMKilled=$OOM running=$RUNNING exit=$EXIT_CODE"

if [ "$OOM" = "true" ]; then
  echo "FAIL: the kernel OOM-killed the server on a single maximum-size request"; exit 1
fi
if [ "$RUNNING" != "true" ]; then
  echo "FAIL: the server exited (code $EXIT_CODE) without an OOM kill"; exit 1
fi
if [ "$CODE" != "200" ]; then
  echo "FAIL: expected HTTP 200, got $CODE"; exit 1
fi
curl -fs "http://localhost:$PORT/health/live" >/dev/null
echo "Worst-case memory check passed"