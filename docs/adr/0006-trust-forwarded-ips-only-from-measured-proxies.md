# ADR-006: Trust forwarded client IPs only from measured proxy ranges

- **Status:** Accepted (December 2, 2026)
- **Evidence:** the spoofing experiment recorded in `docs/PRODUCTION.md` (`FORWARDED_ALLOW_IPS`).

## Context

Rate limiting is keyed by client IP. Behind proxies, the server's direct peer is the last proxy,
so every user looks like the same client and shares one rate-limit bucket. The real client IP
arrives in `X-Forwarded-For`, but **any client can send that header**; Render appends to a
client-supplied value rather than replacing it.

Uvicorn walks `X-Forwarded-For` from right to left, skips addresses it trusts, and uses the first
one it doesn't. So the question is exactly: which hops are our infrastructure?

Render documents its proxy but not the Cloudflare layer in front of it. The real chain was found by
experiment, sending a spoofed `X-Forwarded-For: 1.2.3.4` and reading the access log at each setting:
client → Cloudflare edge → Render private network (`10.x`) → local proxy (`127.0.0.1`) → container.

## Decision

`FORWARDED_ALLOW_IPS` = `127.0.0.1`, `10.0.0.0/8`, and Cloudflare's published IPv4 and IPv6 ranges.
The default when unset is `127.0.0.1` only.

## Consequences

**Benefits**

- Rate limiting is per real client, and a spoofed header is ignored (verified: the log shows the
  caller's real IP, never `1.2.3.4`).
- **It fails safe.** If Render drops Cloudflare or Cloudflare adds a range, the walk stops earlier at
  a real infrastructure address: limiting gets coarser, but a client-supplied value is never
  trusted.

**Costs and risks**

- **The Cloudflare list must be maintained** (rarely changes; source and re-verification steps are
  in `docs/PRODUCTION.md`). A stale list degrades rate limiting silently, toward shared buckets.
- **It depends on undocumented platform architecture.** If Render changes its chain, this needs
  re-measuring; the re-verification command is documented.
- **IP-keyed limiting still punishes shared networks** (an office NAT is one client). The real fix,
  per-client API keys, needs an auth layer the project doesn't have.

## Alternatives considered

- **`'*'` (trust every peer).** Lets any client choose its own identity and bypass rate limiting.
- **Trust `CF-Connecting-IP`.** Simpler, but fails *open*: if Cloudflare is ever not in front, any
  client can send that header too.
- **Default (localhost only).** Safe, but every user shares one bucket, so a single heavy client
  rate-limits everyone.
