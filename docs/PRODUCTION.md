# Production settings

These settings live **outside the repository**: in Render, GitHub Container Registry and GitHub. CI never sees them, and an image rollback does not restore them. This file is the record. When you change a setting, update this file in a PR.

## Service (Render)

| Setting | Value | Why |
|---|---|---|
| Service | Web service `token-analyzer`, free instance | 512 MB RAM, 0.1 CPU; spins down after 15 min idle (cold start about a minute). Measured use: ~51 MiB idle, ~181 MiB with every tokenizer loaded. |
| URL | <https://token-analyzer-w4qu.onrender.com> | |
| Image URL | `ghcr.io/csilega/token-analyzer:production` | See below. |
| Health check path | `/health/live` | Render only routes traffic to an instance that passes it; a failed deploy leaves the previous release serving. |
| Port | not set | Render injects `PORT`; the image's `CMD` listens on `${PORT:-8000}`. |

### Why the Image URL is a tag

Deploys and rollbacks pass an **exact digest** to Render's deploy hook (`imgURL`). Render does **not** save that override: its own redeploys (environment variable edits, manual deploys) use the Image URL in settings.

`:production` is moved by `scripts/deploy.sh` **only after** a deploy is verified through `/version`, so it always names the last verified release, including after a rollback.

**Never set this to a specific digest.** When it pointed at the first published digest, any environment edit would have silently redeployed that old image (public `/metrics`, no `/version`) with nothing to detect it.

## Environment variables (Render → Environment)

Saving any change here makes Render redeploy `:production`. After a change, check `/version` is unchanged and that the behavior the variable controls works.

| Variable | Value | Why |
|---|---|---|
| `CORS_ALLOW_ORIGINS` | `http://localhost:5173` | **Required:** the app refuses to start without it. The frontend isn't deployed yet; when it is, set its origin(s): comma-separated, scheme required, no trailing slash. `*` is rejected. |
| `FORWARDED_ALLOW_IPS` | see below | Which proxies Uvicorn trusts to report the client IP. Drives per-client rate limiting. |
| `METRICS_ENABLED` | **not set** | Defaults to false: `/metrics` is not exposed. Nothing scrapes it, and public metrics leak the Python version, live memory and restart times. Re-enable only behind access control once a scraper exists. |
| `APP_REVISION` | **never set** | Baked into the image by CI. Setting it here would make `/version` report the wrong release. |
| `PORT` | **not set** | Provided by Render. |
| `TOKEN_BUDGET_PER_REQUEST`, `TOKEN_BUDGET_IN_FLIGHT`, `ADMISSION_WAIT_SECONDS` | **not set** | Defaults (150,000 / 300,000 tokens, 2 s) are sized for this 512 MB instance: two concurrent worst-case requests peaked at 362–374 MiB of process memory over 4 runs; 200,000 / 400,000 reached 477 MiB. Changing the instance size means re-measuring with `scripts/memory_worst_case.sh` before changing these. |

### `FORWARDED_ALLOW_IPS`

Localhost, Render's private network, then Cloudflare's published IPv4 and IPv6 ranges, as one line:

```
127.0.0.1,10.0.0.0/8,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,104.16.0.0/13,104.24.0.0/14,108.162.192.0/18,131.0.72.0/22,141.101.64.0/18,162.158.0.0/15,172.64.0.0/13,173.245.48.0/20,188.114.96.0/20,190.93.240.0/20,197.234.240.0/22,198.41.128.0/17,2400:cb00::/32,2606:4700::/32,2803:f800::/32,2405:b500::/32,2405:8100::/32,2a06:98c0::/29,2c0f:f248::/32
```

**How it was chosen (2026-12-02), by sending `X-Forwarded-For: 1.2.3.4` at each step:**

- Observed path: client → Cloudflare edge → Render private network (`10.x`) → local proxy (`127.0.0.1`) → container. Render does not document the Cloudflare layer.
- Uvicorn walks `X-Forwarded-For` from right to left, skips trusted addresses, and uses the first untrusted one.

| Trusted | Uvicorn reported | Spoofable | Per-client limiting |
|---|---|---|---|
| unset (`127.0.0.1`) | a Render internal hop | no | no |
| `+ 10.0.0.0/8` | a Cloudflare edge | no | no |
| `+ Cloudflare ranges` | the real client | no | **yes** |

**It fails safe.** If Render stops using Cloudflare, or Cloudflare adds a range not listed here, the walk stops earlier at a real infrastructure address. Rate limiting gets coarser, but it never trusts a client-supplied value.

**Never use `*`.** Render appends to a client-sent `X-Forwarded-For` rather than replacing it, so `*` lets any client choose its own IP and bypass rate limiting.

**Source of the ranges:** <https://www.cloudflare.com/ips/>. Recheck occasionally.

**Re-verify after any change:**

```powershell
Invoke-WebRequest https://token-analyzer-w4qu.onrender.com/health/live -UseBasicParsing -Headers @{"X-Forwarded-For"="1.2.3.4"}
```

The matching access-log line in Render must show **your real public IP** with port `:0`, never `1.2.3.4`.

## Registry (GitHub Container Registry)

- Package `ghcr.io/csilega/token-analyzer` is **public**. The image contains nothing secret (the smoke test fails if any `.env` file is inside). Public avoids a Render pull credential that could expire and break a rollback mid-incident.
- Tags:
  - `sha-<commit>`: one per release, never re-pointed.
  - `production`: moved by `scripts/deploy.sh` after each verified deploy or rollback.
- **Never delete `sha-*` images.** Render pulls from the registry on every deploy and rollback.

## GitHub

- **Secret `RENDER_DEPLOY_HOOK_URL`** (Settings → Secrets and variables → Actions). Anyone with this URL can trigger deploys. If it leaks: Render → Settings → Deploy Hook → **Regenerate**, then update the secret.
- **Ruleset `protect-main`** (default branch): pull request required (0 approvals); required checks `lint`, `test-fast`, `test-slow`, `image`, `audit` from GitHub Actions; branches must be up to date; force pushes and deletion blocked; **empty bypass list**.
- **Environment `production`:** deployment history at <https://github.com/csilega/token-analyzer/deployments>.
- **Weekly dependency audit:** `.github/workflows/audit.yml` runs `pip-audit` on `requirements.lock` (Mondays 13:17 UTC). A failure emails the repository owner. It notifies; it does not block PRs.

## Changing a setting

1. Change it in the dashboard.
2. Verify the effect (for environment variables: `/version` unchanged, and the behavior the variable controls).
3. Update this file in a PR.
