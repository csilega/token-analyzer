# ADR-005: Deploy the tested image digest; `:production` points at the last verified release

- **Status:** Accepted
- **Evidence:** every merge since PR #5 turns green only when production's `/version` reports the
  merged commit; rollback and environment-edit drills in `docs/ROLLBACK.md`.

## Context

Rebuilding at deploy time, even from the same commit, can produce a different image: base images
are movable tags (`python:3.12-slim`), and tokenizer data and build tooling can change between
builds. Testing one image and shipping another means what shipped was never tested.

Render runs a prebuilt image from a registry. It also **redeploys on its own** (for example after an
environment-variable edit, or a manual deploy), using whatever image its settings name, not the last
image the pipeline sent. When this was set up, those settings still named the **first** digest
ever deployed, so a routine config change would have silently rolled the code back to it.

A deploy hook's `200` only means "accepted"; a failed deploy leaves the old, healthy version serving,
so health checks pass either way.

## Decision

1. On `main`, the `publish` job builds once, smoke-tests and memory-checks that image, pushes it to
   GHCR as `sha-<commit>`, and records its **digest**.
2. `deploy.sh` tells Render to deploy that exact digest, then polls `/version` until production
   reports the merged commit (10-minute limit). Only then is the deploy green.
3. After verification, the mutable tag **`:production`** is moved to that digest. Render's saved
   Image URL is `ghcr.io/csilega/token-analyzer:production`.
4. Rollback (`rollback.yml`) takes a commit SHA, resolves `sha-<commit>` to its digest, and reuses
   the same deploy-and-verify path, including moving `:production`.

## Consequences

**Benefits**

- What runs in production is byte-for-byte what passed CI.
- A green deploy means the new version is serving, not that a request was accepted.
- Platform-initiated redeploys use the last *verified* release, so config edits can't roll code back.
- Rollback deploys an image that already served traffic: faster and safer than a revert that builds
  something new.

**Costs and risks**

- **The registry is in the critical path** for deploys and rollbacks. The image is public so an
  expired token can't block a rollback mid-incident (it contains nothing secret; the smoke test
  checks there is no `.env` inside).
- **`:production` must only move after verification.** Moving it first would point the platform at
  an unverified release.
- **A dashboard rollback doesn't move `:production`.** The fallback in `docs/ROLLBACK.md` is to rerun
  the rollback workflow with the same SHA afterward; until then, the next platform redeploy would
  restore the newer release.
- After a rollback, `main` still contains the bad commit until a revert PR merges; the next merge
  would redeploy it.

## Alternatives considered

- **Rebuild from the commit at deploy time.** Ships an untested image.
- **Platform auto-deploy from GitHub.** Builds outside CI's checks and gives no verified-revision
  signal.
- **Pin Render's settings to a digest.** Exactly the setup that turned config edits into silent
  rollbacks.
- **A tag that follows `main` (`:latest`).** After a rollback, `main` holds the bad commit; the
  pointer must follow what was deployed and verified, not what was merged.
