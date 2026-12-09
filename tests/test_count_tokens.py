"""Unit tests for count_tokens(): the cheap pre-check behind the token budget."""

import pytest

import token_analyzer.analyzer as analyzer_module
from token_analyzer.analyzer import count_tokens
from token_analyzer.exceptions import TokenizerLoadError, UnsupportedModelError


class _CountingAdapter:
    def __init__(self, tokens_per_char: int, calls: list[str], name: str):
        self.tokens_per_char = tokens_per_char
        self.calls = calls
        self.name = name

    def encode(self, text: str) -> list[int]:
        self.calls.append(self.name)
        return [0] * (len(text) * self.tokens_per_char)


@pytest.fixture
def calls(monkeypatch):
    calls: list[str] = []
    rates = {"one": 1, "four": 4}

    def fake_get_adapter(model_name):
        if model_name == "down":
            raise TokenizerLoadError("hub unreachable")
        if model_name not in rates:
            raise UnsupportedModelError(model_name)
        return _CountingAdapter(rates[model_name], calls, model_name)

    monkeypatch.setattr(analyzer_module, "get_adapter", fake_get_adapter)
    return calls


def test_sums_tokens_across_models(calls):
    assert count_tokens("abc", ["one", "four"]) == 3 + 12


def test_stops_as_soon_as_the_total_exceeds_the_limit(calls):
    total = count_tokens("abc", ["four", "one", "four"], stop_after=10)
    assert total == 12  # a lower bound: the rest was never encoded
    assert calls == ["four"]


def test_unsupported_model_raises_by_default(calls):
    with pytest.raises(UnsupportedModelError):
        count_tokens("abc", ["one", "nope"])


def test_failing_models_can_be_skipped_for_compare(calls):
    assert count_tokens("abc", ["nope", "down", "one"], skip_failures=True) == 3
