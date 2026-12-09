"""
Application configuration, loaded from environment variables (and .env
locally). Kept separate from schemas.py deliberately -- these are
runtime settings, not request/response contracts.
"""

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _split_origins(raw: str) -> list[str]:
    return [o.strip() for o in raw.split(",") if o.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    redis_url: str = "redis://localhost:6379"
    rate_limit: str = "10/minute"
    # Off unless explicitly enabled: nothing scrapes /metrics in production,
    # and public metrics leak the Python version, live memory and restart
    # times. Enable locally (e.g. for load testing) with METRICS_ENABLED=true.
    metrics_enabled: bool = False
    # Which commit built the running image. Set in the image at build time by
    # CI; "dev" means a local build. Never set this in a platform's settings:
    # an override would make /version lie about what's actually running.
    app_revision: str = "dev"

    # Memory limits, in tokens (see api/app/admission.py), measured with
    # scripts/memory_worst_case.sh under production's 512 MiB limit (no swap), using
    # two concurrent requests of the densest text found:
    #   150k / 300k: peak process memory 362-374 MiB over 4 runs (~73% of the limit)
    #   200k / 400k: 426 and 477 MiB on two runs -- too close, and flaky as a CI check
    # 150k per request also matches the character cap: 100k chars of English is
    # ~25k tokens per model, ~150k across all six. Re-measure before raising either,
    # and lower both for a smaller instance.
    token_budget_per_request: int = 150_000
    token_budget_in_flight: int = 300_000
    # How long a request may wait for in-flight room before a 503.
    admission_wait_seconds: float = 2.0

    # REQUIRED -- no safe default exists (fail fast, not fail open).
    # Comma-separated browser origins, e.g.
    #   CORS_ALLOW_ORIGINS=https://app.example.com,http://localhost:5173
    cors_allow_origins: str

    @field_validator("cors_allow_origins")
    @classmethod
    def _validate_origins(cls, v: str) -> str:
        origins = _split_origins(v)
        if not origins:
            raise ValueError("CORS_ALLOW_ORIGINS must list at least one origin")
        for o in origins:
            if o == "*":
                raise ValueError("'*' is not allowed: credentials are enabled")
            if not o.startswith(("http://", "https://")):
                raise ValueError(f"origin {o!r} must start with http:// or https://")
            if o.endswith("/"):
                raise ValueError(f"origin {o!r} must not end with '/'")
        return v

    @model_validator(mode="after")
    def _validate_budgets(self) -> "Settings":
        # A per-request budget larger than the in-flight budget would let a request
        # be admitted that can never get room: fail at startup, not at 3 a.m.
        if self.token_budget_per_request <= 0:
            raise ValueError("TOKEN_BUDGET_PER_REQUEST must be positive")
        if self.token_budget_per_request > self.token_budget_in_flight:
            raise ValueError("TOKEN_BUDGET_PER_REQUEST must not exceed TOKEN_BUDGET_IN_FLIGHT")
        if self.admission_wait_seconds < 0:
            raise ValueError("ADMISSION_WAIT_SECONDS must not be negative")
        return self

    @property
    def cors_origins(self) -> list[str]:
        return _split_origins(self.cors_allow_origins)


settings = Settings()