# Architecture Decision Records

An Architecture Decision Record (ADR) is a short document that explains one important design decision: what problem prompted it, what was decided, what it costs, and which alternatives were rejected and why.

This project keeps one for each decision that would be hard to reverse, would surprise someone new to the code, or was chosen over a reasonable alternative. Routine choices, like using pytest or Docker, don't get one.

| ADR | Decision |
|---|---|
| [001](0001-limit-memory-by-tokens.md) | Limit memory by tokens, not characters |
| [002](0002-honest-null-for-split-character-tokens.md) | Return `null` for tokens that have no standalone text |
| [003](0003-sync-routes-for-cpu-bound-work.md) | Use plain `def` routes for CPU-bound work |
| [004](0004-bake-tokenizers-into-the-image.md) | Bake tokenizer data into the image and run offline |
| [005](0005-deploy-the-tested-digest.md) | Deploy the tested image digest; `:production` points at the last verified release |
| [006](0006-trust-forwarded-ips-only-from-measured-proxies.md) | Trust forwarded client IPs only from measured proxy ranges |
