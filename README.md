# Token Analyzer

[![CI](https://github.com/csilega/token-analyzer/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/csilega/token-analyzer/actions/workflows/ci.yml)

**See how six LLM tokenizers split the same text: token by token, side by side, with counts and estimated costs.**

A FastAPI + React service built to production standards: every merge is tested, deployed and verified automatically, and its memory limits are measured under load, not guessed.

**Live API:** <https://token-analyzer-w4qu.onrender.com/docs> (interactive docs; free tier, so the first request after idle can take ~30 s to wake the server)

---

## What it shows

1. **It's live, and it deploys itself.** Merging a PR builds one image, smoke-tests it, checks its memory under worst-case load, deploys that exact image, and turns green only when production reports the merged commit at [`/version`](https://token-analyzer-w4qu.onrender.com/version). Check it against the latest commit on `main`. Rollback is a drilled, documented workflow ([ADR-005](docs/adr/0005-deploy-the-tested-digest.md), [rollback procedure](docs/ROLLBACK.md)).
2. **Correct down to the bytes.** A token that holds only part of a multi-byte character has no correct text on its own, so the API returns `null` for it instead of a made-up `�` ([ADR-002](docs/adr/0002-honest-null-for-split-character-tokens.md)). Property-based tests check that tokens reassemble to the exact input; the fast suite runs at 100% branch coverage with a 95% CI gate.
3. **Designed for failure, and measured.** One request at the original input limit crashed the server in 7 seconds. I found it myself with a worst-case test, replaced the character limit with token budgets sized from measurements, and made CI re-run that test on every image ([ADR-001](docs/adr/0001-limit-memory-by-tokens.md)).

## Architecture

**Containers** (what runs):

```mermaid
flowchart LR
    user(["User"])
    dev(["Developer or script"])
    subgraph browser["User's browser"]
        spa["Frontend<br/>React + TypeScript<br/>types generated from the API's OpenAPI spec"]
    end
    subgraph image["API container: Docker, Python 3.12"]
        api["FastAPI app<br/>validation, rate limiting,<br/>token budgets, JSON logs"]
        lib["token_analyzer library<br/>tokenizer adapters, analysis,<br/>in-memory LRU cache"]
        data[("Tokenizer data<br/>baked into the image")]
        api --> lib --> data
    end
    user -->|uses| spa
    spa -->|"POST /analyze, /compare<br/>JSON over HTTPS"| api
    dev -->|"JSON over HTTPS<br/>interactive docs at /docs"| api
```

Not drawn on purpose: Redis (supported by the cache interface, not deployed) and `/metrics` (off in production).

**Deployment** (how it ships and how requests reach it):

```mermaid
flowchart LR
    hub[("Hugging Face Hub<br/>OpenAI tokenizer files")]
    subgraph gh["GitHub"]
        ci["Actions: lint, tests,<br/>build once, smoke test,<br/>memory check"]
    end
    ghcr[("GHCR<br/>image by digest<br/>+ :production tag")]
    subgraph render["Render: 512 MB, 0.1 CPU"]
        proxy["Render proxy"] --> app["API container"]
    end
    client(["Client"]) --> cf["Cloudflare edge"] --> proxy
    hub -->|"build time only"| ci
    ci -->|push digest| ghcr
    ci -->|"deploy hook: that digest"| render
    ghcr -->|"pulls the image"| app
    ci -.->|"verify: /version =<br/>merged commit"| proxy
```

- **`token_analyzer/`**: a framework-agnostic Python library. An adapter per tokenizer backend (tiktoken, Hugging Face `tokenizers`) behind one interface, plus analysis, cross-model comparison and a token-weighted LRU cache. It knows nothing about HTTP.
- **`api/`**: FastAPI around the library: validation, per-IP rate limiting, token-budget admission control, structured JSON logs with request IDs, health checks, and error responses that never leak internals.
- **`frontend/`**: React + TypeScript, with API types generated from the backend's OpenAPI spec. Token boundaries are drawn with a colorblind-safe palette.
- **Deployment**: one Docker image with tokenizers baked in (runs fully offline), published to GHCR, deployed to Render by digest.

## Engineering decisions

Each decision has a short record with its context, its costs and the alternatives that lost ([index](docs/adr/README.md)):

| ADR | Decision |
|---|---|
| [001](docs/adr/0001-limit-memory-by-tokens.md) | Limit memory by tokens, not characters |
| [002](docs/adr/0002-honest-null-for-split-character-tokens.md) | Return `null` for tokens that have no standalone text |
| [003](docs/adr/0003-sync-routes-for-cpu-bound-work.md) | Use plain `def` routes for CPU-bound work |
| [004](docs/adr/0004-bake-tokenizers-into-the-image.md) | Bake tokenizer data into the image and run offline |
| [005](docs/adr/0005-deploy-the-tested-digest.md) | Deploy the tested image digest; `:production` points at the last verified release |
| [006](docs/adr/0006-trust-forwarded-ips-only-from-measured-proxies.md) | Trust forwarded client IPs only from measured proxy ranges |

## Try it

Against the live API (a 413 or 503 is the token budget working, see ADR-001):

```bash
curl -X POST https://token-analyzer-w4qu.onrender.com/compare \
  -H "Content-Type: application/json" \
  -d '{"text": "Tokenizers disagree about naïve café emoji 🎉", "models": ["gpt-4o", "gpt2", "bert-base-uncased"]}'
```

Supported models: `gpt-4o`, `gpt-4-turbo`, `gpt-4`, `gpt-3.5-turbo` (tiktoken), `gpt2`, `bert-base-uncased` (Hugging Face).

## Run it locally

**With Docker** (the same image production runs):

```bash
docker build -t token-analyzer .
docker run --rm -p 8000:8000 -e CORS_ALLOW_ORIGINS=http://localhost:5173 token-analyzer
# API docs: http://localhost:8000/docs
```

`CORS_ALLOW_ORIGINS` is required on purpose: the server refuses to start without it rather than falling back to "allow everyone."

**Frontend** (with the API running on port 8000):

```bash
cd frontend
npm ci
npm run dev     # http://localhost:5173
```

**Tests** (Python 3.12, matching CI):

```bash
pip install -r requirements.lock
pip install -e ".[dev]" -c requirements.lock
pytest -m "not real_tokenizer"     # fast suite: no network, ~2 s, coverage gate
pytest                             # everything, including tests against real tokenizers (needs network)
```

The worst-case memory check needs Docker and runs in CI; to run it yourself: `bash scripts/memory_worst_case.sh token-analyzer`.

## Tech stack

Python 3.12 · FastAPI · Pydantic · tiktoken · Hugging Face `tokenizers` · pytest + Hypothesis · Ruff · React + TypeScript (Vite) · Docker · GitHub Actions · GHCR · Render

## Project structure

```
src/token_analyzer/   library: adapters, registry, analyzer, caching, metrics
api/app/              FastAPI app: routes, schemas, config, admission control, health
frontend/             React UI with generated API types
tests/, api/tests/    unit, stub-backed integration, real-tokenizer and property tests
scripts/              tokenizer prefetch, smoke test, memory worst case, deploy
load_tests/           Locust scenarios (run on demand, outside CI)
docs/                 ADRs, production settings, rollback procedure
```

## Known limitations

Each is a deliberate trade-off for a single free-tier instance, with what I'd do next.

- **Costs are estimates.** The per-model prices are placeholders, not maintained against current provider pricing. *Next:* load prices from a dated config file and show the date in the UI.
- **The frontend isn't deployed,** and it doesn't yet handle the 413/503 token-budget responses. *Next:* regenerate the API types, add both cases, deploy as a static site, and update `CORS_ALLOW_ORIGINS`.
- **Token budgets are tuned for 512 MiB.** A different instance size needs re-measuring before changing them (ADR-001).
- **Non-English text gets fewer characters.** The limit is in tokens, so Japanese fits about a quarter as many characters as English in a six-model comparison.
- **Rate limiting is per IP, per instance, in memory.** Users behind one NAT share a limit, counters reset on restart, and the fixed window allows a burst at its boundary. *Next:* API keys and a shared store (Redis) if it ever runs more than one instance.
- **`/compare` doesn't use the result cache,** and concurrent identical misses each compute the result.
- **No staging environment and no alerting.** Detection is a human noticing; `/metrics` exists but is off in production until something scrapes it privately.
- **Cold starts:** the free tier sleeps when idle.
