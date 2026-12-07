# Rollback procedure

Production: <https://token-analyzer-w4qu.onrender.com> (Render). See [PRODUCTION.md](PRODUCTION.md) for how it is configured.

## When to use this

A release on production is broken (errors, wrong output, a security regression) and an earlier release was good.

## The rule: mitigate, then fix

1. **Mitigate:** redeploy the last good release with the Rollback workflow (this document). This takes under a minute and deploys an image that was already tested and already served production.
2. **Fix:** immediately open a **revert PR** for the bad commit(s). Until it merges, `main` still contains the bad code, and **the next merge to `main`, for any reason, redeploys it.**

## Steps

1. **See what is live:** open `/version`, which returns `{"revision": "<commit sha>"}`.
2. **Pick the target release** (the last good one):
   - <https://github.com/csilega/token-analyzer/deployments>: each `production` entry links the commit it deployed, or
   - `git log --oneline` on `main`: every squash commit on `main` is a release.
   - Only releases from `880201547506e27f37c2fbe79f86620768a7ef19` onward are valid targets. Older images have no `/version`, so verification would time out even though the deploy happened.
3. **Actions → Rollback → Run workflow** → branch `main` → `commit_sha` = the target's **full 40-character SHA** → Run.
4. The job:
   1. validates the input is a full lowercase SHA;
   2. resolves the `ghcr.io/csilega/token-analyzer:sha-<commit>` tag to its exact digest;
   3. calls the Render deploy hook with that digest;
   4. polls `/version` every 10 s (up to 10 min) until it reports the target SHA;
   5. only then moves the `:production` tag to that digest.
5. **Confirm:** the job is green and `/version` shows the target SHA.
6. **Open the revert PR** and merge it through the normal checks. Its deploy rolls production forward to the fixed code.

**Rolling forward** uses the same workflow with the newer SHA.

## Measured (drill, 2026-12-07)

- One-release rollback (`33b7bca` → `8ef2cfe`): verified on attempt 3, **about 20–30 s** from hook call to the target serving traffic. `:production` moved in 1.7 s.
- Render-initiated redeploy after a rollback (an environment variable edit) landed on the rolled-back release, not on a stale image. Verified in both directions.
- Restoring is the short part of an incident. Total recovery time is **detect + decide + restore**.
- Rollbacks to images Render ran recently may be faster (cached layers). Older releases may take longer.

## If the Rollback job fails

| Symptom | Meaning | Action |
|---|---|---|
| Validation step fails | Input isn't a full lowercase SHA | Copy the full SHA from `/deployments` or `git log` |
| `docker pull` fails | No `sha-<commit>` image: not a release, or the package was made private or deleted | Pick a valid release. **Never delete `sha-*` images**: Render pulls from the registry on every deploy and rollback. |
| `Timed out: production serves …` | Render did not switch to the target | Production is still on the previous release, and `:production` was **not** moved, so it still names what is running. Check Render → Events/Logs (image pull failure, startup crash). |
| Job waits before starting | A deploy or another rollback is running | Expected: both share the `production` concurrency group and take turns |

## What a rollback does not restore

Only the **image** changes. Render environment variables, GHCR visibility, the deploy hook secret and the branch ruleset are untouched. If one of those caused the incident, restore it by hand to the value recorded in [PRODUCTION.md](PRODUCTION.md).

## Known history

Two Rollback runs on 2026-12-07 appear as **failed** on the Deployments page. Both rollbacks succeeded. A stray line in the final summary-only step failed the job afterward. That step was fixed and now has `continue-on-error: true`, so it can never mark a working rollback as failed.
