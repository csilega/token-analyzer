"""
Fast integration tests: real FastAPI app, real HTTP-shaped requests via
TestClient, but the tokenizer adapter is monkeypatched to a lightweight
fake - no real tiktoken loads, no network calls.

Purpose: catch bugs in the wiring itself (status codes, schema shapes,
the exception handler, rate limiting, request tracing) fast and reliably,
independent of tokenizer backend availability. This is the tier that
should run on every commit / every CI push.

These do NOT prove the real tokenizer integration works end-to-end
see test_api_integration_real.py for that.
"""

import re

import pytest
from fastapi.testclient import TestClient

import token_analyzer.analyzer as analyzer_module
from token_analyzer.adapters.base import TokenString


class _FakeAdapter:
    """A fast, deterministic stand-in for a real tokenizer adapter --
    no network, no real BPE/vocab logic, just enough to exercise the API
    layer's wiring."""

    def encode(self, text: str) -> list[int]:
        return list(range(len(text.split())))

    def get_token_strings(self, text: str) -> list[TokenString]:
        return [TokenString(token_id=i, text=w) for i, w in enumerate(text.split())]


@pytest.fixture
def client(monkeypatch):
    """Patches get_adapter at the point analyzer.py actually calls it
    (token_analyzer.analyzer.get_adapter, the name bound by that
    module's `from token_analyzer.registry import get_adapter`), so
    every call to analyze()/compare() in these tests uses the fake
    adapter for any 'gpt-4'-like known model, and still raises
    UnsupportedModelError for anything else matching real behavior."""

    from token_analyzer.exceptions import UnsupportedModelError

    def fake_get_adapter(model_name: str):
        if model_name not in {"gpt-4", "gpt-4-turbo"}:
            raise UnsupportedModelError(f"Unsupported model: {model_name}")
        return _FakeAdapter()

    import token_analyzer.analyzer as analyzer_module

    monkeypatch.setattr(analyzer_module, "get_adapter", fake_get_adapter)

    from api.app.main import app, limiter

    # slowapi's limiter storage is a module-level singleton -- without
    # resetting it, requests made by earlier tests in this file would
    # count toward this test's quota too, causing order-dependent
    # failures. Reset ensures every test starts with a clean quota.
    limiter.reset()

    return TestClient(app)


# --- /analyze ---------------------------------------------------------------

def test_analyze_success_returns_200_and_correct_shape(client):
    r = client.post("/analyze", json={"text": "hello world", "model": "gpt-4"})
    assert r.status_code == 200

    body = r.json()
    assert body["status"] == "success"
    assert body["model_name"] == "gpt-4"
    assert body["token_count"] == 2
    assert body["char_count"] == len("hello world")
    assert len(body["tokens"]) == 2
    assert body["tokens"][0].keys() == {"token_id", "text"}


def test_analyze_unsupported_model_returns_404(client):
    r = client.post("/analyze", json={"text": "hello", "model": "not-a-real-model"})
    assert r.status_code == 404
    assert r.json()["error"] == "unsupported_model"


def test_analyze_wrong_type_returns_422_automatically(client):
    # Unquoted int -- genuinely the wrong JSON type, not a numeric string.
    r = client.post("/analyze", json={"text": 12345, "model": "gpt-4"})
    assert r.status_code == 422


def test_analyze_numeric_string_is_accepted_not_a_bug(client):
    # "12345" IS a valid string -- str only constrains type, not content.
    # This must succeed; it is not the same case as the test above.
    r = client.post("/analyze", json={"text": "12345", "model": "gpt-4"})
    assert r.status_code == 200


def test_analyze_missing_field_returns_422(client):
    r = client.post("/analyze", json={"text": "hello"})  # missing `model`
    assert r.status_code == 422


# --- /compare -----------------------------------------------------------

def test_compare_mixed_success_and_failure_shapes(client):
    r = client.post(
        "/compare",
        json={"text": "hello world", "models": ["gpt-4", "not-a-real-model"]},
    )
    assert r.status_code == 200  # compare() isolates failures -- never a 404 here

    results = r.json()["results"]
    assert results["gpt-4"]["status"] == "success"
    assert results["not-a-real-model"]["status"] == "error"
    assert "error" in results["not-a-real-model"]


# --- Rate limiting --------------------------------------------------------

def test_rate_limit_returns_429_after_ten_requests(client):
    for i in range(10):
        r = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
        assert r.status_code == 200, f"request {i + 1} unexpectedly failed"

    r = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
    assert r.status_code == 429


# --- Request tracing --------------------------------------------------------

def test_request_id_header_present_and_looks_like_a_uuid(client):
    r = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
    req_id = r.headers.get("x-request-id")
    assert req_id is not None
    uuid4_pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
    assert re.match(uuid4_pattern, req_id, re.IGNORECASE)


def test_request_id_differs_across_requests(client):
    r1 = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
    r2 = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
    assert r1.headers["x-request-id"] != r2.headers["x-request-id"]


def test_analyze_model_with_no_pricing_returns_null_cost(client, monkeypatch):
    # Fake the condition: a supported model whose price is missing.
    # monkeypatch restores the entry after this test, so other tests are unaffected.
    monkeypatch.delitem(analyzer_module._COST_PER_1K_TOKENS_USD, "gpt-4")

    response = client.post(
        "/analyze",
        # Unique text: avoids a cache hit from an earlier gpt-4 test (see below).
        json={"text": "null-pricing contract check", "model": "gpt-4"},
    )
    assert response.status_code == 200
    body = response.json()
    # Must be present AND null -- not missing, and not a fabricated 0.0.
    assert "estimated_cost_usd" in body
    assert body["estimated_cost_usd"] is None

# --- Admission control (token budgets) ---------------------------------------


@pytest.fixture
def small_budget(monkeypatch, client):
    """A tiny budget so the fake adapter's word counts can exceed it."""
    import api.app.main as main_module
    from api.app.admission import Admission, TokenBudget

    budget = TokenBudget(10)
    monkeypatch.setattr(
        main_module, "admission", Admission(budget, per_request=5, wait_seconds=0.05)
    )
    return budget


def test_analyze_over_token_budget_returns_413(client, small_budget):
    r = client.post("/analyze", json={"text": "one two three four five six", "model": "gpt-4"})
    assert r.status_code == 413
    body = r.json()
    assert body["error"] == "too_many_tokens"
    assert body["token_count_at_least"] == 6
    assert body["limit"] == 5
    assert small_budget.in_use == 0


def test_compare_counts_tokens_across_all_models(client, small_budget):
    # 3 words x 2 models = 6 tokens > 5, though each model alone would fit.
    r = client.post("/compare", json={"text": "one two three", "models": ["gpt-4", "gpt-4-turbo"]})
    assert r.status_code == 413
    assert small_budget.in_use == 0


def test_compare_skips_unsupported_models_when_counting(client, small_budget):
    r = client.post("/compare", json={"text": "one two three", "models": ["gpt-4", "nope"]})
    assert r.status_code == 200
    assert r.json()["results"]["nope"]["status"] == "error"


def test_full_in_flight_budget_returns_503_with_retry_after(client, small_budget):
    small_budget.acquire(10, timeout=0)  # every token already in flight
    try:
        r = client.post("/analyze", json={"text": "hi", "model": "gpt-4"})
    finally:
        small_budget.release(10)
    assert r.status_code == 503
    assert r.json()["error"] == "server_busy"
    assert int(r.headers["Retry-After"]) > 0


def test_admitted_request_releases_its_budget(client, small_budget):
    r = client.post("/analyze", json={"text": "one two", "model": "gpt-4"})
    assert r.status_code == 200
    assert small_budget.in_use == 0


def test_text_over_the_character_cap_is_rejected_before_counting(client):
    from api.app.schemas import MAX_TEXT_LENGTH

    r = client.post("/analyze", json={"text": "a" * (MAX_TEXT_LENGTH + 1), "model": "gpt-4"})
    assert r.status_code == 422
