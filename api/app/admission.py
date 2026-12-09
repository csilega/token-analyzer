"""
Admission control: bound this server's memory by TOKENS, the unit it grows with.

Measured with scripts/memory_worst_case.sh under production's 512 MiB limit:
peak memory ~= 224 MiB (tokenizers loaded) + ~550 bytes per token held by
in-flight requests. Characters are the wrong unit: tokens per character ranges
from ~0.13 (repeated ASCII) to ~4 (rare 4-byte CJK), so no character cap is both
safe for dense text and generous for English.

Two limits, checked in this order:

1. Per request: a request whose tokens (summed over every model it asks for)
   exceed `per_request` is rejected outright (413). It can never fit, so making
   it wait would only end in a misleading "retry later".
2. In flight: the tokens of all requests being processed at once share one
   budget. A request that doesn't fit right now waits up to `wait_seconds`,
   then is shed (503 + Retry-After). Bounded waiting absorbs short bursts;
   on a 0.1-CPU server an unbounded queue grows faster than it drains, and
   clients time out while the server still works on their requests.

Counting itself costs memory too (~36 bytes per token for the ID lists), so a
request reserves a cheap upper bound BEFORE counting, then shrinks the
reservation to the exact count. Everything memory-bearing happens under a
reservation, and every reservation is released in a `finally`.

Lives in the API layer, not token_analyzer: it is policy about this server's
memory, not tokenizer logic. The counting itself is library code (count_tokens).
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from token_analyzer.analyzer import count_tokens

RETRY_AFTER_SECONDS = 5


class TooManyTokensError(Exception):
    """The request alone exceeds the per-request token budget (client must shrink it)."""

    def __init__(self, token_count_at_least: int, limit: int):
        super().__init__(f"request has at least {token_count_at_least} tokens; limit is {limit}")
        self.token_count_at_least = token_count_at_least
        self.limit = limit


class ServerBusyError(Exception):
    """The in-flight budget had no room within the wait time (retry later)."""

    def __init__(self, retry_after_seconds: int = RETRY_AFTER_SECONDS):
        super().__init__("server is at its in-flight token limit")
        self.retry_after_seconds = retry_after_seconds


class TokenBudget:
    """A thread-safe weighted semaphore: `capacity` tokens shared by concurrent requests.

    Routes are plain `def` and run in a thread pool, so this uses threading,
    not asyncio. Not fair: a large request can wait behind a stream of small
    ones (accepted; the wait is bounded and ends in a 503, not a hang).
    """

    def __init__(self, capacity: int):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self._in_use = 0
        self._cond = threading.Condition()

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._in_use

    def acquire(self, n: int, timeout: float) -> bool:
        """Reserve n tokens, waiting up to `timeout` seconds. Returns False on timeout."""
        if n < 0 or n > self.capacity:
            # A reservation bigger than the whole budget could never be granted:
            # waiting for it would always time out. Callers must reject first.
            raise ValueError(f"cannot reserve {n} tokens from a budget of {self.capacity}")
        with self._cond:
            if not self._cond.wait_for(lambda: self._in_use + n <= self.capacity, timeout):
                return False
            self._in_use += n
            return True

    def release(self, n: int) -> None:
        with self._cond:
            if n > self._in_use:
                raise RuntimeError(f"releasing {n} tokens but only {self._in_use} are reserved")
            self._in_use -= n
            self._cond.notify_all()


def token_upper_bound(text: str, model_count: int) -> int:
    """A cheap over-estimate of the tokens `text` produces across `model_count` models.

    Byte-level BPE never produces more tokens than UTF-8 bytes (every token
    covers at least one byte); +2 covers special tokens such as BERT's
    [CLS]/[SEP]. If a tokenizer ever beats this bound, admit() grows the
    reservation after counting, so the bound only affects efficiency.
    """
    return (len(text.encode("utf-8")) + 2) * model_count


class Admission:
    def __init__(self, budget: TokenBudget, per_request: int, wait_seconds: float):
        if not 0 < per_request <= budget.capacity:
            raise ValueError("per_request must be positive and fit inside the in-flight budget")
        self.budget = budget
        self.per_request = per_request
        self.wait_seconds = wait_seconds

    def _reserve(self, n: int) -> None:
        if n and not self.budget.acquire(n, self.wait_seconds):
            raise ServerBusyError()

    @contextmanager
    def admit(
        self, text: str, model_names: list[str], *, skip_failures: bool = False
    ) -> Iterator[int]:
        """Hold a reservation for this request's tokens for the duration of the `with` block.

        Yields the exact token count. Raises TooManyTokensError (over the per-request
        budget), ServerBusyError (no room in time), or whatever count_tokens raises
        (e.g. UnsupportedModelError). The reservation is released on every path.
        """
        # Never reserve more than one request may use: that keeps every wait
        # finite and lets oversized requests be counted under a bounded cost.
        reserved = min(self.per_request, token_upper_bound(text, len(model_names)))
        self._reserve(reserved)
        try:
            count = count_tokens(
                text, model_names, stop_after=self.per_request, skip_failures=skip_failures
            )
            if count > self.per_request:
                raise TooManyTokensError(count, self.per_request)
            if count > reserved:
                # The bound was beaten. If this raises, `reserved` is unchanged
                # and the finally below releases exactly what is held.
                self._reserve(count - reserved)
                reserved = count
            elif count < reserved:
                self.budget.release(reserved - count)
                reserved = count
            yield count
        finally:
            self.budget.release(reserved)
