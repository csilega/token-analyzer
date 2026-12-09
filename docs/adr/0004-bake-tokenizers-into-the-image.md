# ADR-004: Bake tokenizer data into the image and run offline

- **Status:** Accepted
- **Evidence:** the image starts and serves under `docker run --network none`; the smoke test runs the
  tokenizers offline on every PR and every published image.

## Context

Neither backend ships its vocabulary inside its Python package. tiktoken downloads BPE rank files
and Hugging Face downloads `tokenizer.json` from the Hub, both on first use. In a container that
means:

- a Hub or blob-storage outage turns into a failed **user request** (`TokenizerLoadError`), not a
  failed build;
- first-request latency per model, per container, after every deploy or restart;
- **drift:** two containers of the same image, started at different times, can fetch different
  Hugging Face content (the Hugging Face adapter's version is a hash of the loaded tokenizer for
  exactly this reason, so the cache can't mix results from different content).

## Decision

At build time, `scripts/prefetch_tokenizers.py` loads every model in `SUPPORTED_MODELS` through the
production loader (`get_adapter()`), with `TIKTOKEN_CACHE_DIR` and `HF_HOME` pointing inside the
image. After the prefetch, `HF_HUB_OFFLINE=1` forbids runtime fetching.

Reusing the production loader means the build downloads exactly what the server will load, the same
way; the two can't drift.

## Consequences

**Benefits**

- An upstream outage fails a CI build, loudly, before anything ships.
- Every container of one image has identical tokenizer data; the image digest pins it.
- No first-request download latency.

**Costs and risks**

- **Builds depend on Hugging Face and OpenAI's hosts being reachable.** A CI run can fail for reasons
  outside the code. Accepted: that is the point of moving the failure earlier.
- **A bigger image** (~33 MB of tokenizer data read from disk at load).
- **Upstream tokenizer updates require a rebuild.** Intended: tokenizer data changes go through CI
  like code changes.
- **Adding a model** needs only a `SUPPORTED_MODELS` entry: the prefetch and the offline smoke test
  both iterate that list, so a model the image can't load offline fails CI rather than a request.

## Alternatives considered

- **Fetch on first use (the libraries' default).** Outages and drift reach users.
- **Fetch at container start.** Moves the failure to deploy time, but every restart still depends on
  the Hub, and replicas can still drift.
- **A mounted volume with tokenizer files.** Works, but the data is no longer versioned with the
  image, and the platform's free tier doesn't need the extra moving part.
