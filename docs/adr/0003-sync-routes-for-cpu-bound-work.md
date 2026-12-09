# ADR-003: Use plain `def` routes for CPU-bound work

- **Status:** Accepted

## Context

FastAPI's tutorials default to `async def` routes. An `async def` route runs on the single
event-loop thread; while it runs without an `await`, nothing else on that loop runs. A plain `def`
route is run in a worker thread pool instead, off the event loop.

`/analyze` and `/compare` are pure CPU work: after a tokenizer is loaded once per process, encoding
and building per-token strings involve no network or disk I/O, so there is nothing to `await`. The
routes were first written as `async def` from the template.

## Decision

`/analyze` and `/compare` are plain `def`. `async def` is reserved for routes that actually `await`
I/O.

## Consequences

**Benefits**

- A long tokenization no longer freezes the event loop, so other requests, including health checks,
  are still accepted and answered while it runs. The damage from the `async def` version grew with
  input size: the bigger the text, the longer every other client waited.

**Costs and risks**

- **Concurrency is bounded by the thread pool** (AnyIO's default, 40 threads), not by the event loop.
- **Threads don't make CPU work parallel** under the GIL, so throughput on one CPU is the same; the
  gain is responsiveness, not speed.
- **Shared state must be thread-safe.** The token budget (ADR-001) uses `threading.Condition`, not
  asyncio primitives, for this reason.
- If real I/O is ever added to these routes (for example an async Redis client), the decision must be
  revisited rather than mixed: blocking calls inside `async def` recreate the original problem.

## Alternatives considered

- **`async def` with no `await` (the template default).** Blocks every concurrent request for the
  full duration of each tokenization.
- **`async def` plus `run_in_threadpool()` around the CPU work.** Equivalent behavior with more code;
  plain `def` gets the same result from FastAPI automatically.
