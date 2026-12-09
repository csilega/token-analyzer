"""
Unit tests for admission control (api/app/admission.py).

count_tokens is patched where admission.py uses it, so no tokenizer loads.
The most important property here is that a reservation is released on EVERY
path: a leaked reservation silently shrinks capacity until every request
gets a 503, while liveness checks keep passing.
"""

import threading
import time

import pytest

import api.app.admission as admission_module
from api.app.admission import (
    Admission,
    ServerBusyError,
    TokenBudget,
    TooManyTokensError,
    token_upper_bound,
)

# --- TokenBudget -------------------------------------------------------------


def test_acquire_and_release_track_usage():
    budget = TokenBudget(100)
    assert budget.acquire(60, timeout=0)
    assert budget.in_use == 60
    budget.release(60)
    assert budget.in_use == 0


def test_acquire_times_out_when_full():
    budget = TokenBudget(100)
    assert budget.acquire(80, timeout=0)
    assert budget.acquire(30, timeout=0.05) is False
    assert budget.in_use == 80


def test_waiting_acquire_succeeds_once_room_is_released():
    budget = TokenBudget(100)
    budget.acquire(100, timeout=0)
    threading.Timer(0.05, budget.release, args=(100,)).start()
    start = time.monotonic()
    assert budget.acquire(50, timeout=2)
    assert time.monotonic() - start < 1.5


def test_reservation_larger_than_capacity_is_refused_not_waited_on():
    # Waiting for more than the whole budget would always time out.
    with pytest.raises(ValueError):
        TokenBudget(100).acquire(101, timeout=0)


def test_negative_reservation_is_refused():
    with pytest.raises(ValueError):
        TokenBudget(100).acquire(-1, timeout=0)


def test_releasing_more_than_reserved_is_a_bug_not_a_silent_fix():
    budget = TokenBudget(100)
    budget.acquire(10, timeout=0)
    with pytest.raises(RuntimeError):
        budget.release(11)


def test_capacity_must_be_positive():
    with pytest.raises(ValueError):
        TokenBudget(0)


# --- token_upper_bound ---------------------------------------------------------


def test_upper_bound_counts_utf8_bytes_per_model():
    # "é" is 2 bytes, the CJK Extension B character is 4: (1 + 2 + 4 + 2) * 3 models
    assert token_upper_bound("aé\U00020000", 3) == 27


# --- Admission -------------------------------------------------------------------


@pytest.fixture
def fake_count(monkeypatch):
    """Patch count_tokens where admission.py uses it; returns a setter for the count."""
    state = {"count": 0}

    def fake(text, model_names, *, stop_after=None, skip_failures=False):
        return state["count"]

    monkeypatch.setattr(admission_module, "count_tokens", fake)
    return state


def test_per_request_budget_must_fit_in_flight_budget():
    with pytest.raises(ValueError):
        Admission(TokenBudget(100), per_request=101, wait_seconds=0)


def test_admitted_request_holds_its_exact_count_then_releases(fake_count):
    budget = TokenBudget(1000)
    adm = Admission(budget, per_request=500, wait_seconds=0)
    fake_count["count"] = 30
    with adm.admit("x" * 200, ["m1", "m2"]) as count:
        assert count == 30
        assert budget.in_use == 30  # upper bound (404) was shrunk to the exact count
    assert budget.in_use == 0


def test_reservation_is_released_when_the_work_raises(fake_count):
    budget = TokenBudget(1000)
    adm = Admission(budget, per_request=500, wait_seconds=0)
    fake_count["count"] = 30
    with pytest.raises(KeyError):
        with adm.admit("hello", ["m1"]):
            raise KeyError("bug inside the route")
    assert budget.in_use == 0


def test_over_per_request_budget_is_rejected_and_holds_nothing(fake_count):
    budget = TokenBudget(1000)
    adm = Admission(budget, per_request=500, wait_seconds=0)
    fake_count["count"] = 501
    with pytest.raises(TooManyTokensError) as exc:
        with adm.admit("x" * 1000, ["m1"]):
            pytest.fail("an oversized request must not be admitted")
    assert exc.value.token_count_at_least == 501
    assert exc.value.limit == 500
    assert budget.in_use == 0


def test_counting_errors_release_the_reservation(monkeypatch):
    budget = TokenBudget(1000)
    adm = Admission(budget, per_request=500, wait_seconds=0)

    def failing_count(*args, **kwargs):
        raise RuntimeError("unsupported model, tokenizer down, ...")

    monkeypatch.setattr(admission_module, "count_tokens", failing_count)
    with pytest.raises(RuntimeError):
        with adm.admit("hello", ["m1"]):
            pass
    assert budget.in_use == 0


def test_no_room_means_server_busy_and_nothing_extra_held(fake_count):
    budget = TokenBudget(100)
    adm = Admission(budget, per_request=100, wait_seconds=0.05)
    budget.acquire(95, timeout=0)  # someone else's in-flight request
    fake_count["count"] = 10
    with pytest.raises(ServerBusyError):
        with adm.admit("hello world", ["m1"]):  # upper bound 13 > 5 free
            pytest.fail("must not be admitted")
    assert budget.in_use == 95


def test_reservation_grows_if_the_upper_bound_is_beaten(fake_count):
    budget = TokenBudget(1000)
    adm = Admission(budget, per_request=500, wait_seconds=0)
    fake_count["count"] = 50  # bound for "ab" x 1 model is 4
    with adm.admit("ab", ["m1"]) as count:
        assert count == 50
        assert budget.in_use == 50
    assert budget.in_use == 0


def test_failing_to_grow_releases_what_was_held(fake_count):
    budget = TokenBudget(100)
    adm = Admission(budget, per_request=100, wait_seconds=0.05)
    budget.acquire(90, timeout=0)
    fake_count["count"] = 50  # bound 4 fits in the free 10; growing to 50 does not
    with pytest.raises(ServerBusyError):
        with adm.admit("ab", ["m1"]):
            pytest.fail("must not be admitted")
    assert budget.in_use == 90


def test_zero_token_request_reserves_nothing(fake_count):
    budget = TokenBudget(10)
    adm = Admission(budget, per_request=10, wait_seconds=0)
    budget.acquire(10, timeout=0)  # completely full
    fake_count["count"] = 0
    with adm.admit("", []) as count:  # no models: bound 0, nothing to reserve
        assert count == 0
    assert budget.in_use == 10
