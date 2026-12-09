#!/usr/bin/env bash
# Worst-case memory check: does the heaviest traffic the server ADMITS fit in production's limit?
#
# Memory grows with tokens in flight, so the worst admitted load is as many concurrent requests
# as the in-flight token budget allows, each sized just under the per-request token budget, made
# of the densest text (most tokens per character) for this image's own tokenizers.
#
# The script runs the image under production's memory limit (512 MiB, no swap) and checks:
#   0. first fills the in-memory result cache to its limit (that memory stays resident and sits
#      outside the token budget, so the worst case starts from a full cache, not an empty one);
#   1. that worst admitted load: every request 200, no OOM kill;
#   2. a request at the character cap made of dense text: rejected (413), still no OOM kill,
#      because tokens are counted under a bounded reservation before any expensive work.
# It prints peak memory per phase so the README and docs can quote measured numbers, and fails if
# the peak leaves less than HEADROOM_PERCENT of the limit free: "not killed this time" is too weak.
#
# Two memory numbers are tracked from the container's cgroup:
#   total (memory.current): everything charged to the container, INCLUDING page cache (files read
#         from disk, such as the baked-in tokenizer data). The kernel can evict cache under pressure,
#         so total can sit at the limit without anything being killed.
#   anon  (memory.stat "anon"): process memory that can't be evicted without swap: Python objects,
#         tokenizer data structures. This is what drives an OOM kill, so the headroom check uses it.
#
# Budgets, the cap and the model list are read from inside the image, so the test follows them.
#
# Usage: bash scripts/memory_worst_case.sh <image-ref>
# Optional env: MEMORY_LIMIT (default 512m), CPUS (e.g. 0.1 to mimic Render; slower),
#               REQUEST_TIMEOUT seconds (default 900), HEADROOM_PERCENT (default 10),
#               TOKEN_BUDGET_PER_REQUEST / TOKEN_BUDGET_IN_FLIGHT to try other budgets without a rebuild
set -euo pipefail
# Git Bash on Windows rewrites arguments that start with "/" into Windows paths, which would break
# the in-container paths passed to `docker exec` below. This turns that off (no effect on Linux).
export MSYS_NO_PATHCONV=1
IMAGE="$1"
MEMORY_LIMIT="${MEMORY_LIMIT:-512m}"
REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-900}"
HEADROOM_PERCENT="${HEADROOM_PERCENT:-10}"
NAME="memtest"
PORT=8081
CORS="http://localhost:5173"
# Relative work dir: plain relative paths mean the same thing to Linux tools and Windows-native curl.
WORK="$(mktemp -d ./.memtest.XXXXXX)"
# Forward budget overrides (if set) to every container, so payload sizing and the server agree.
ENV_ARGS=(-e CORS_ALLOW_ORIGINS="$CORS")
for v in TOKEN_BUDGET_PER_REQUEST TOKEN_BUDGET_IN_FLIGHT; do
  if [ -n "${!v:-}" ]; then ENV_ARGS+=(-e "$v=${!v}"); fi
done

cleanup() {
  rc=$?
  [ -n "${SAMPLER_PID:-}" ] && kill "$SAMPLER_PID" 2>/dev/null || true
  if [ $rc -ne 0 ]; then docker logs --tail 50 "$NAME" 2>/dev/null || true; fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  exit $rc
}
trap cleanup EXIT

echo "== Building worst-case payloads with the image's own tokenizers (offline)"
# Candidates use a fixed seed so runs are reproducible. Each is scored by tokens per character
# across every supported model; the densest wins. Output: line 1 = how many concurrent requests
# the in-flight budget admits, line 2 = admitted payload, line 3 = over-budget payload.
docker run --rm -i --network none "${ENV_ARGS[@]}" "$IMAGE" python - \
  > "$WORK/payloads.txt" <<'PY'
import json, random, sys
from api.app.config import Settings
from api.app.main import cache_backend
from api.app.schemas import MAX_TEXT_LENGTH
from token_analyzer.registry import SUPPORTED_MODELS, get_adapter

settings = Settings()
per_request = settings.token_budget_per_request
in_flight = settings.token_budget_in_flight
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

models = sorted(SUPPORTED_MODELS)
adapters = {m: get_adapter(m) for m in models}

def total_tokens(text):
    return sum(len(adapters[m].encode(text)) for m in models)

SAMPLE = 5_000
scores = {name: total_tokens(make(SAMPLE)) / (SAMPLE * len(models)) for name, make in CANDIDATES.items()}
best = max(scores, key=scores.get)
for name, s in sorted(scores.items(), key=lambda kv: -kv[1]):
    print(f"   {name:14s} {s:.2f} tokens/char (avg across {len(models)} models)", file=sys.stderr)

# Admitted worst case: the densest text, as long as fits the per-request budget (and the cap).
length = min(MAX_TEXT_LENGTH, int(per_request / (scores[best] * len(models))))
text = CANDIDATES[best](length)
tokens = total_tokens(text)
while tokens > per_request:
    length = int(length * per_request / tokens * 0.99)
    text = CANDIDATES[best](length)
    tokens = total_tokens(text)

concurrency = max(1, in_flight // per_request)
print(f"   budgets: {per_request:,} tokens/request, {in_flight:,} in flight -> "
      f"{concurrency} concurrent worst-case requests", file=sys.stderr)
print(f"   admitted: {best}, {length:,} chars, {tokens:,} tokens across {len(models)} models",
      file=sys.stderr)

over = CANDIDATES[best](MAX_TEXT_LENGTH)
print(f"   over budget: {best}, {MAX_TEXT_LENGTH:,} chars (the cap)", file=sys.stderr)

# Cache fill: unique /analyze requests, each just under the cache's per-entry limit, enough to
# reach its total limit. (Reads private limits: this is a test of the deployed configuration.)
entry_max = cache_backend._max_entry_tokens
total_max = cache_backend._max_total_tokens
fill_model = "gpt-4" if "gpt-4" in models else models[0]
fill = []
flen = int(entry_max / scores[best])
while len(fill) < total_max // max(1, entry_max - 200) + 1:
    t = CANDIDATES[best](flen)
    n = len(adapters[fill_model].encode(t))
    if n > entry_max:
        flen = int(flen * entry_max / n * 0.98)
        continue
    fill.append(t)
print(f"   cache fill: {len(fill)} unique /analyze requests on {fill_model}, "
      f"~{n:,} tokens each, cache limit {total_max:,} tokens", file=sys.stderr)

print(concurrency)
print(json.dumps({"text": text, "models": models}))
print(json.dumps({"text": over, "models": models}))
for t in fill:
    print(json.dumps({"text": t, "model": fill_model}))
PY
CONCURRENCY=$(sed -n 1p "$WORK/payloads.txt" | tr -d '\r')
sed -n 2p "$WORK/payloads.txt" > "$WORK/admitted.json"
sed -n 3p "$WORK/payloads.txt" > "$WORK/over.json"
FILL_COUNT=0
while IFS= read -r line; do
  FILL_COUNT=$((FILL_COUNT + 1))
  printf '%s' "$line" > "$WORK/fill$FILL_COUNT.json"
done < <(tail -n +4 "$WORK/payloads.txt")
for f in admitted over; do
  if [ ! -s "$WORK/$f.json" ]; then
    echo "FAIL: $f payload is empty -- the generator never reached Python (is 'docker run -i' present?)"
    exit 1
  fi
done
echo "   payloads: admitted $(du -h "$WORK/admitted.json" | cut -f1), over budget $(du -h "$WORK/over.json" | cut -f1)"

echo "== Starting the image under --memory=$MEMORY_LIMIT with swap disabled"
# --memory-swap equal to --memory means no swap. Without it Docker allows extra swap and the test
# could pass on a machine where production would be killed.
CPU_ARGS=()
[ -n "${CPUS:-}" ] && CPU_ARGS=(--cpus "$CPUS")
docker run -d --name "$NAME" -p "$PORT:8000" \
  --memory "$MEMORY_LIMIT" --memory-swap "$MEMORY_LIMIT" "${CPU_ARGS[@]}" \
  "${ENV_ARGS[@]}" -e RATE_LIMIT=1000/minute "$IMAGE" >/dev/null
for i in $(seq 1 30); do curl -fs "http://localhost:$PORT/health/live" >/dev/null && break; sleep 1; done
curl -fs "http://localhost:$PORT/health/live" >/dev/null

to_bytes() {  # 512m / 1g / plain bytes -> bytes
  case "$1" in
    *[gG]) echo $(( ${1%[gG]} * 1073741824 )) ;;
    *[mM]) echo $(( ${1%[mM]} * 1048576 )) ;;
    *) echo "$1" ;;
  esac
}
LIMIT_BYTES=$(to_bytes "$MEMORY_LIMIT")

# One sample = "<total> <anon>" in bytes, read from the container's cgroup (v2).
sample() {
  docker exec "$NAME" sh -c \
    'echo "$(cat /sys/fs/cgroup/memory.current) $(awk "/^anon /{print \$2}" /sys/fs/cgroup/memory.stat)"' \
    2>/dev/null || true
}

read -r IDLE_TOTAL IDLE_ANON <<< "$(sample)"
if [ -z "${IDLE_ANON:-}" ]; then
  echo "FAIL: can't read the container's cgroup v2 memory files; this check needs cgroup v2"; exit 1
fi

# Background sampler: appends "<phase> <total> <anon>" every 0.5 s; the phase comes from a file.
echo "cache_fill" > "$WORK/phase"
( while true; do
    s=$(sample); [ -z "$s" ] && break
    echo "$(cat "$WORK/phase") $s" >> "$WORK/samples"
    sleep 0.5
  done ) &
SAMPLER_PID=$!

post() {  # $1 = endpoint, $2 = payload file, $3 = output prefix; writes the HTTP status to $3.code
  local code
  # A dropped connection makes curl exit non-zero; keep whatever status it saw.
  code=$(curl -s -o "$3.body" -w '%{http_code}' --max-time "$REQUEST_TIMEOUT" \
    -X POST "http://localhost:$PORT/$1" -H 'Content-Type: application/json' \
    --data-binary "@$2") || true
  echo "${code:-000}" > "$3.code"
}

echo "== Filling the result cache: $FILL_COUNT unique /analyze requests"
for i in $(seq 1 "$FILL_COUNT"); do
  post analyze "$WORK/fill$i.json" "$WORK/fill$i"
  code=$(cat "$WORK/fill$i.code")
  if [ "$code" != "200" ]; then echo "FAIL: cache fill request $i returned $code"; exit 1; fi
done
read -r FILLED_TOTAL FILLED_ANON <<< "$(sample)"
echo "admitted" > "$WORK/phase"

echo "== Sending $CONCURRENCY concurrent worst-case admitted /compare requests"
START=$(date +%s)
PIDS=()
for i in $(seq 1 "$CONCURRENCY"); do
  post compare "$WORK/admitted.json" "$WORK/req$i" &
  PIDS+=($!)
done
wait "${PIDS[@]}"
ELAPSED=$(( $(date +%s) - START ))
CODES=$(for i in $(seq 1 "$CONCURRENCY"); do cat "$WORK/req$i.code"; done | tr '\n' ' ')

sleep 1  # let the sampler record the end of this phase
echo "over_budget" > "$WORK/phase"
echo "== Sending one dense request at the character cap (must be rejected cheaply)"
post compare "$WORK/over.json" "$WORK/over"
OVER_CODE=$(cat "$WORK/over.code")

sleep 1
kill "$SAMPLER_PID" 2>/dev/null || true; SAMPLER_PID=""

STATE=$(docker inspect -f '{{.State.OOMKilled}} {{.State.Running}} {{.State.ExitCode}}' "$NAME")
read -r OOM RUNNING EXIT_CODE <<< "$STATE"

mib() { [ -n "$1" ] && echo "$(( $1 / 1048576 )) MiB" || echo "unavailable"; }
peak() {  # $1 = phase, $2 = column (2 total, 3 anon) -> max bytes seen in that phase
  awk -v p="$1" -v c="$2" '$1 == p && $c > m { m = $c } END { print m + 0 }' "$WORK/samples" 2>/dev/null
}
ADM_TOTAL=$(peak admitted 2); ADM_ANON=$(peak admitted 3)
OVER_TOTAL=$(peak over_budget 2); OVER_ANON=$(peak over_budget 3)
PEAK_ANON=$(( ADM_ANON > OVER_ANON ? ADM_ANON : OVER_ANON ))
MAX_ANON=$(( LIMIT_BYTES * (100 - HEADROOM_PERCENT) / 100 ))

echo "   admitted statuses: $CODES(in ${ELAPSED}s)"
echo "   over-budget status: $OVER_CODE"
echo "   limit:             $(mib "$LIMIT_BYTES") (anon must stay under $(mib "$MAX_ANON"))"
echo "                      total (incl. cache)   anon (drives OOM)"
echo "   idle:              $(mib "$IDLE_TOTAL")               $(mib "$IDLE_ANON")"
echo "   cache full:        $(mib "$FILLED_TOTAL")               $(mib "$FILLED_ANON")"
echo "   admitted peak:     $(mib "$ADM_TOTAL")               $(mib "$ADM_ANON")"
echo "   over-budget peak:  $(mib "$OVER_TOTAL")               $(mib "$OVER_ANON")"
echo "   container:         OOMKilled=$OOM running=$RUNNING exit=$EXIT_CODE"

if [ "$OOM" = "true" ]; then
  echo "FAIL: the kernel OOM-killed the server under the worst load it admits"; exit 1
fi
if [ "$RUNNING" != "true" ]; then
  echo "FAIL: the server exited (code $EXIT_CODE) without an OOM kill"; exit 1
fi
for code in $CODES; do
  if [ "$code" != "200" ]; then
    echo "FAIL: every admitted request should succeed, got: $CODES"; exit 1
  fi
done
if [ "$OVER_CODE" != "413" ]; then
  echo "FAIL: a dense request at the cap should be rejected with 413, got $OVER_CODE"; exit 1
fi
if [ "$PEAK_ANON" -gt "$MAX_ANON" ]; then
  echo "FAIL: peak anon memory $(mib "$PEAK_ANON") leaves less than ${HEADROOM_PERCENT}% of the limit free"
  exit 1
fi
curl -fs "http://localhost:$PORT/health/live" >/dev/null
echo "Worst-case memory check passed"
