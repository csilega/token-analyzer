# ADR-001: Limit memory by tokens, not characters

- **Status:** Accepted (December 2026). Supersedes the 10,000-character stopgap (PR #9).
- **Evidence:** `scripts/memory_worst_case.sh`, run in CI on every PR image and every published image.

## Context

The service runs on a single 512 MiB instance with no swap. Each analyzed token exists in memory
several times at once (a `TokenString`, a Pydantic response object, then JSON), and every model in a
`/compare` holds its results until the response is rendered.

The original limit was 512,000 characters, derived from an assumed ~4 characters per token. It had
never been tested with worst-case input. Measuring it showed:

- Tokens per character ranges from **0.13** (repeated ASCII) to **~4** (rare 4-byte CJK characters,
  whose bytes byte-level BPE never merged). The assumption was off by ~16x for dense text.
- **One** `/compare` request at the old cap, listing all six models, got the server OOM-killed in
  **7 seconds**. Anyone with the URL could send it, and each crash also reset the in-memory rate
  limiter for every client.
- Memory scales with **tokens in flight**: tokens per request x concurrent requests. Nothing limited
  concurrency; the rate limit is per IP per minute.

A 10,000-character cap shipped the same day as a mitigation. It stopped the crash but limited the
wrong unit: safe for dense text, needlessly strict for English.

## Decision

We limit memory in the unit it grows with: tokens.

1. **Character cap, 100,000:** a cheap first gate that bounds the cost of *counting*.
2. **Per-request budget, 150,000 tokens** summed across every requested model. Counted with
   `encode()` only (~36 bytes/token), model by model with early exit, under a bounded reservation.
   Over budget: **413** `too_many_tokens`. Checked before any waiting, because a request that can
   never fit must not be told to retry.
3. **In-flight budget, 300,000 tokens** shared by concurrent requests. No room within 2 seconds:
   **503** `server_busy` with `Retry-After` (load shedding, not an unbounded queue).
4. **Cache limited to 100,000 tokens:** cached results belong to no request, so they sit outside the
   budget and must be bounded separately.
5. Reservations are released in `finally` on every path, and JSON is rendered inside the reservation.
6. Startup refuses a per-request budget larger than the in-flight budget.

150k matches the character cap: 100k characters of English is ~25k tokens per model, ~150k across
all six, so both limits describe the same request.

## Measurements

512 MiB, no swap; densest text found; full cache plus two concurrent maximum requests:

| Per request / in flight / cache (tokens) | Peak process memory | Verdict |
|---|---|---|
| 200k / 400k / 200k | 426-477 MiB | too close; flaky as a CI check |
| 150k / 300k / 200k | 337-423 MiB | passes, 86 MiB spread between runs |
| **150k / 300k / 100k** | **306-327 MiB** (3 runs) | **chosen**: 64% of the limit |

A dense request at the character cap is rejected with 413 at a ~290 MiB peak. CI fails if process
memory leaves less than 10% of the limit free.

## Consequences

**Benefits**

- One request can no longer crash the service, and neither can the worst concurrent load it admits.
- English users get 10x more text than under the stopgap.
- Adding a model no longer makes the worst request bigger. Before, `MAX_MODELS_PER_COMPARE` was
  tied to the number of models, so each new model silently raised the worst case.
- Rejections now say whose problem they are: 413 (change the request) vs 503 (retry later).

**Costs and risks**

- **Tied to the instance size.** The budgets are absolute numbers for 512 MiB. A smaller instance
  silently reintroduces OOM kills; a bigger one wastes capacity. Resizing requires re-measuring
  (`docs/PRODUCTION.md`).
- **Tokenization runs twice** per request: once to count, once to analyze. Extra latency on every
  request, most noticeable on a 0.1-CPU instance.
- **Unequal by language in characters.** Japanese (~1 token/char) fits ~100k characters on one model
  but only ~25k across all six; English fits ~100k across all six. Fair in memory, not in text.
- **Depends on the cost per token staying put.** Any change that adds per-token memory (a response
  field, an extra copy, an adapter, a Python upgrade) invalidates the numbers without failing a unit
  test. The CI memory check is the only guard, so it must stay a required check.
- **New 503s under load.** Clients must honor `Retry-After`. The budget isn't fair: a large request
  can wait behind a stream of small ones (bounded by the 2-second wait).
- **Smaller cache**, so a lower hit rate (this service mostly sees unique text).
- **Slower CI:** the memory check adds a cache-fill and concurrency phase to the image jobs.
- The frontend doesn't handle 413/503 yet.

## Alternatives considered

- **Keep a character cap only, set for the worst case (10k).** Simple, but punishes English 16x to
  protect against dense text. Rejected as a permanent answer; kept as the same-day mitigation.
- **Per-model budget.** Ignores that all of a `/compare`'s models are held at once. Rejected.
- **Limit concurrent requests (e.g. `--limit-concurrency`).** Counts requests, not their size: two
  small requests and two maximum requests look the same. Rejected as the primary control.
- **Queue without a time limit.** On 0.1 CPU the queue grows faster than it drains and clients time
  out while their work is still queued. Rejected in favor of a 2-second bounded wait.
- **Make each token cheaper** (fewer simultaneous copies). The biggest possible win, but it changes
  code paths and possibly the API. Deferred; it raises the budgets without changing this design.
