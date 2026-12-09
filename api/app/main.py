"""
FastAPI application: routes + the global exception-handler translation
layer from library exceptions -> HTTP responses.

Deliberately thin. All real logic lives in token_analyzer (Milestone 3);
this file's only job is: validate input (Pydantic), call the library,
shape the output (Pydantic), translate known library exceptions into the
correct HTTP status codes.
"""

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import make_asgi_app
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from api.app.admission import Admission, ServerBusyError, TokenBudget, TooManyTokensError
from api.app.health import router as health_router
from token_analyzer.analyzer import AnalysisError as LibAnalysisError
from token_analyzer.analyzer import analyze, compare
from token_analyzer.caching import (  # swap for RedisCacheBackend when ready
    InMemoryCacheBackend,
    analyze_cached,
)
from token_analyzer.exceptions import TokenAnalyzerError, TokenizerLoadError, UnsupportedModelError

from .config import settings
from .context import request_id_var
from .logging_config import configure_logging
from .schemas import (
    AnalyzeErrorResponse,
    AnalyzeRequest,
    AnalyzeSuccessResponse,
    CompareRequest,
    CompareResponse,
    ServerBusyErrorResponse,
    TokenStringResponse,
    TooManyTokensErrorResponse,
    UnsupportedModelErrorResponse,
)

configure_logging()
logger = logging.getLogger("token_analyzer.api")


app = FastAPI(title="Token Analyzer API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,   
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Ready to switch when needed: 
# RedisCacheBackend(redis.Redis.from_url(settings.redis_url))
# Cached results stay in memory OUTSIDE the token budget (they belong to no
# request), so the cache's limit is part of the memory budget too. 100k tokens:
# with the default 200k, a full cache plus two worst-case requests peaked at
# 423 MiB of process memory -- too little margin under 512 MiB for a stable check.
cache_backend = InMemoryCacheBackend(max_total_tokens=100_000)

# Memory admission control, in tokens -- see api/app/admission.py.
admission = Admission(
    TokenBudget(settings.token_budget_in_flight),
    per_request=settings.token_budget_per_request,
    wait_seconds=settings.admission_wait_seconds,
)

app.include_router(health_router)
def mount_metrics(app: FastAPI, enabled: bool) -> None:
    """Expose Prometheus metrics only when explicitly enabled (off in production)."""
    if enabled:
        app.mount("/metrics", make_asgi_app())


mount_metrics(app, settings.metrics_enabled)


# --- Rate limiting ---------------------------------------------------------
# Keyed by IP address (get_remote_address) -- a known, accepted limitation:
# clients sharing a NAT gateway (e.g. one office network) share a quota.
# Fixing this properly means per-client API keys, which requires an auth
# layer this milestone doesn't build. Documented as a design tradeoff, not
# silently ignored -- revisit if/when auth is added.
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


# --- Request tracing middleware --------------------------------------------
# Runs once, at the very start of every request, before any route or
# dependency. Generates one ID per request, sets it into the ContextVar
# (so anything downstream -- routes, this file's logger, or a log call
# buried inside token_analyzer -- can retrieve it via .get()), and also
# echoes it back as a response header for the client's own debugging.
@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    req_id = str(uuid.uuid4())
    token = request_id_var.set(req_id)
    try:
        logger.info(f"request started: {request.method} {request.url.path}")
        response = await call_next(request)
        logger.info(f"request finished: status={response.status_code}")
        response.headers["X-Request-ID"] = req_id
        return response
    finally:
        # Reset, not just leave set -- middleware runs on a shared worker,
        # and a stale ContextVar value could otherwise leak into a
        # different, later request that happens to reuse the same context.
        request_id_var.reset(token)


# --- Global exception handler ------------------------------------------
# Registered once, at the app level. Any route that lets an
# UnsupportedModelError escape -- present or future -- is caught here,
# automatically, with zero per-route error-handling code required.
@app.exception_handler(UnsupportedModelError)
async def unsupported_model_handler(request: Request, exc: UnsupportedModelError):
    return JSONResponse(status_code=404, content={"error": "unsupported_model", "detail": str(exc)})

# Global fallback for any TokenAnalyzerError subclass without its own
# dedicated handler (currently just TokenizerLoadError) — automatically
# covers future subclasses too, with no code change needed here.
# Applies app-wide by exception type, not by route; in practice it's
# only ever reached via /analyze today, since compare()'s own per-model
# isolation already catches TokenAnalyzerError before it gets this far.
@app.exception_handler(TokenAnalyzerError)
async def token_analyzer_error_handler(request: Request, exc: TokenAnalyzerError):
    if isinstance(exc, TokenizerLoadError):
        logger.error("Tokenizer backend failed to load", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content={"error": "tokenizer_load_failed",
                     "detail": "Tokenizer backend is temporarily unavailable. Retry later."},
        )
    logger.error("Unhandled TokenAnalyzerError", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": "internal_error",
                                                  "detail": "Internal error."})

@app.exception_handler(TooManyTokensError)
async def too_many_tokens_handler(request: Request, exc: TooManyTokensError):
    # 4xx: the request itself is too big; retrying it unchanged can never succeed.
    return JSONResponse(
        status_code=413,
        content=TooManyTokensErrorResponse(
            detail="Text produces too many tokens across the requested models. "
            "Send less text or fewer models.",
            token_count_at_least=exc.token_count_at_least,
            limit=exc.limit,
        ).model_dump(),
    )


@app.exception_handler(ServerBusyError)
async def server_busy_handler(request: Request, exc: ServerBusyError):
    # 503, not 429: the server is out of room right now, whoever is asking;
    # this client did nothing wrong and the same request can succeed later.
    logger.warning("request shed: in-flight token budget full")
    return JSONResponse(
        status_code=503,
        content=ServerBusyErrorResponse(detail="Server is busy. Retry later.").model_dump(),
        headers={"Retry-After": str(exc.retry_after_seconds)},
    )


# Declared per route so the generated OpenAPI spec (and the frontend's types) know
# these responses exist: exception handlers are invisible to the spec generator.
_ADMISSION_RESPONSES = {
    413: {"model": TooManyTokensErrorResponse, "description": "Too many tokens"},
    503: {"model": ServerBusyErrorResponse, "description": "Busy; see Retry-After"},
}


# --- Helpers -------------------------------------------------------------
def _to_success_response(result) -> AnalyzeSuccessResponse:
    """Convert a library AnalysisResult -> the public AnalyzeSuccessResponse."""
    return AnalyzeSuccessResponse(
        model_name=result.model_name,
        text=result.text,
        token_count=result.token_count,
        char_count=result.char_count,
        tokens=[
            TokenStringResponse(token_id=t.token_id, text=t.text) for t in result.tokens
        ],
        estimated_cost_usd=result.estimated_cost_usd,
    )


# --- Routes ----------------------------------------------------------------
@app.post(
    "/analyze",
    response_model=AnalyzeSuccessResponse,
    responses={
        404: {"model": UnsupportedModelErrorResponse, "description": "Unsupported model"},
        **_ADMISSION_RESPONSES,
    },
)
@limiter.limit(settings.rate_limit)
def analyze_endpoint(request: Request, body: AnalyzeRequest) -> Response:
    # Plain `def`, not `async def`: analyze() is 100% CPU-bound (the
    # tokenizer's one-time network fetch is already cached by
    # get_adapter()'s lru_cache from Milestone 3 -- nothing left here to
    # await). FastAPI runs plain-`def` routes in a worker thread pool,
    # off the event loop, so a long tokenization job doesn't block every
    # other concurrent request the way it would under `async def` with
    # no real await inside it.
    #
    # `request: Request` is required here -- not for us, but because
    # slowapi's @limiter.limit inspects the route's parameters for the
    # raw Starlette Request to identify the caller (get_remote_address).
    # The Pydantic body is named `body` instead of `request` to avoid
    # colliding with it.
    #
    # Note: analyze()'s TypeError path is unreachable here -- AnalyzeRequest
    # already guarantees body.text is a str before this line runs.
    # UnsupportedModelError is intentionally left to escape uncaught: the
    # global exception_handler above catches it and returns 404.
    #
    # admit() reserves this request's tokens from the in-flight budget for the
    # duration of the work and releases them on every path (413/503 raise first).
    # The JSON is rendered INSIDE the reservation: returning the Pydantic object
    # would let FastAPI re-validate and serialize it after the budget is released.
    with admission.admit(body.text, [body.model]):
        result = analyze_cached(body.text, body.model, cache_backend, analyze_fn=analyze)
        payload = _to_success_response(result).model_dump_json()
        token_count = result.token_count
        del result  # free the per-token objects before the reservation is released
    logger.info(f"analyze succeeded: model={body.model} token_count={token_count}")
    return Response(content=payload, media_type="application/json")


@app.post("/compare", response_model=CompareResponse, responses=_ADMISSION_RESPONSES)
@limiter.limit(settings.rate_limit)
def compare_endpoint(request: Request, body: CompareRequest) -> Response:
    # compare() never raises UnsupportedModelError itself -- it catches
    # per-model TokenAnalyzerError internally and stores an AnalysisError
    # in that model's slot instead (Milestone 3's partial-failure
    # isolation). So every entry here is guaranteed success-or-error,
    # never an uncaught exception -- there is no 404 case for this route.
    #
    # The token budget covers every model in the request: their results are all
    # held at once. Models that can't be loaded are skipped when counting and
    # reported per model by compare(), as before.
    with admission.admit(body.text, body.models, skip_failures=True):
        raw_results = compare(body.text, body.models)

        shaped: dict[str, AnalyzeSuccessResponse | AnalyzeErrorResponse] = {}
        for model_name, result in raw_results.items():
            if isinstance(result, LibAnalysisError):
                shaped[model_name] = AnalyzeErrorResponse(
                    model_name=result.model_name, error=result.error
                )
            else:
                shaped[model_name] = _to_success_response(result)
        payload = CompareResponse(results=shaped).model_dump_json()
        total = len(shaped)
        succeeded = sum(1 for r in shaped.values() if r.status == "success")
        del raw_results, shaped  # free the per-token objects before the reservation is released

    logger.info(f"compare finished: total={total} succeeded={succeeded}")
    return Response(content=payload, media_type="application/json")