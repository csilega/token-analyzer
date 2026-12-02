"""
Cache storage backends for the Token Analyzer.

CacheBackend abstracts *where a cached value physically lives* — separate
from TokenizerAdapter (Milestone 3), which abstracts *where the tokenization
computation comes from*. Same architectural move (one fixed contract, swappable
implementations), different question being answered.

Values crossing this boundary are always plain, JSON-serializable dicts —
never raw dataclass instances — so the contract stays honest about what a
network-based backend (Redis) can actually carry. Each concrete backend owns
its own (de)serialization internally; callers never branch on which backend
is active.
"""

from __future__ import annotations

import copy
import json
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Optional, Protocol


class CacheBackend(ABC):
    """Contract every cache storage backend must satisfy."""

    @abstractmethod
    def get(self, key: str) -> Optional[dict]:
        """Return the cached value for `key`, or None on a miss (including an
        expired entry — an expired entry must behave identically to a
        never-cached one from the caller's perspective)."""
        raise NotImplementedError

    @abstractmethod
    def set(self, key: str, value: dict, ttl_seconds: Optional[int] = None) -> None:
        """Store `value` under `key`. If `ttl_seconds` is given, the entry
        must no longer be returned by `get()` after that many seconds."""
        raise NotImplementedError


class InMemoryCacheBackend(CacheBackend):
    """Process-local cache backed by an OrderedDict, bounded by token weight.

    Used for local development and as the default in tests (no external
    dependency, no network) -- mirrors Milestone 3's FakeAdapter reasoning.
    NOT shared across multiple server processes -- a hit-rate problem, not a
    correctness one, given /analyze's determinism.

    Bounded (Milestone 8): an unbounded dict with lazy TTL eviction grows
    forever on a stream of unique texts, until a memory-limited platform
    OOM-kills the process. Three rules keep memory bounded:
      - Admission: results heavier than max_entry_tokens are never cached
        (a near-cap text is almost never requested twice).
      - Budget: total weight across entries never exceeds max_total_tokens.
      - Eviction: least recently used entries go first. This also clears
        expired entries nobody reads again, which lazy TTL alone never did.
    Weight = token count, because per-token data dominates entry memory.

    Deep-copies on both set() and get(), so a caller mutating a returned
    result can never corrupt the cached copy -- the same guarantee
    RedisCacheBackend gets for free via serialization.
    """

    def __init__(self, max_total_tokens: int = 200_000, max_entry_tokens: int = 10_000) -> None:
        if max_entry_tokens > max_total_tokens:
            raise ValueError("max_entry_tokens cannot exceed max_total_tokens")
        self._store: OrderedDict[str, tuple[dict, Optional[float], int]] = OrderedDict()
        self._max_total_tokens = max_total_tokens
        self._max_entry_tokens = max_entry_tokens
        self._total_tokens = 0

    @staticmethod
    def _weight(value: dict) -> int:
        # At least 1, so every entry -- even an empty result -- has a cost.
        return max(1, len(value.get("tokens", ())))

    def _evict(self, key: str) -> None:
        _, _, weight = self._store.pop(key)
        self._total_tokens -= weight

    def get(self, key: str) -> Optional[dict]:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at, _ = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            self._evict(key)
            return None
        self._store.move_to_end(key)  # mark as most recently used
        return copy.deepcopy(value)

    def set(self, key: str, value: dict, ttl_seconds: Optional[int] = None) -> None:
        weight = self._weight(value)
        if weight > self._max_entry_tokens:
            return  # admission policy: too large to be worth keeping
        if key in self._store:
            self._evict(key)  # replacing: don't count the old copy twice
        expires_at = time.monotonic() + ttl_seconds if ttl_seconds is not None else None
        self._store[key] = (copy.deepcopy(value), expires_at, weight)
        self._total_tokens += weight
        while self._total_tokens > self._max_total_tokens:
            self._evict(next(iter(self._store)))  # first item = least recently used


class RedisLikeClient(Protocol):
    """The minimal slice of the real redis-py client's interface this
    backend depends on. Typing against this (not the concrete redis.Redis
    class) is what lets tests substitute a hand-built fake with zero network
    involvement, and is itself the same test-double principle used for
    TiktokenAdapter's toy Encoding in Milestone 3."""

    def get(self, key: str) -> Optional[bytes]: ...

    def set(self, key: str, value: str, ex: Optional[int] = None) -> object: ...


class RedisCacheBackend(CacheBackend):
    """Shared cache backed by Redis. Values are JSON-encoded before crossing
    the network (Redis has no concept of a Python dict) and decoded back on
    read. TTL is delegated to Redis's own native expiry (`EX` seconds) rather
    than reimplemented client-side, since Redis already does this correctly
    and atomically.

    The Redis client is injected, not constructed here — this keeps the
    backend itself dependency-free of *how* a client is configured (host,
    port, auth, connection pool sizing are the caller's concern) and,
    critically, testable against a fake with no real network call.

    Deliberately catches every exception from the underlying client — a
    broader catch than `compare()`'s "only TokenAnalyzerError, let real bugs
    propagate loudly" rule from Milestone 3, and deliberately so: caching was
    decided (Milestone 6, Observability discussion) to be a soft, optional
    dependency, so ANY failure reaching Redis (connection refused, timeout,
    auth failure — we can't enumerate every driver-specific exception type
    the injected client might raise) must degrade to "treat this as a cache
    miss," never propagate and break the request. `compare()`'s narrow catch
    exists to avoid *hiding real bugs in our own code*; this broad catch
    exists because failures in an already-optional external dependency
    should never be fatal to begin with — a different failure category,
    a deliberately different catching strategy.
    """

    def __init__(self, client: RedisLikeClient) -> None:
        self._client = client

    def get(self, key: str) -> Optional[dict]:
        try:
            raw = self._client.get(key)
        except Exception:
            _mark_cache_backend_unreachable()
            return None  # degrade to "cache miss" — analyze() still runs
        _mark_cache_backend_reachable()
        if raw is None:
            return None
        return json.loads(raw)

    def set(self, key: str, value: dict, ttl_seconds: Optional[int] = None) -> None:
        raw = json.dumps(value)
        try:
            self._client.set(key, raw, ex=ttl_seconds)
        except Exception:
            _mark_cache_backend_unreachable()
            # Silently no-op: failing to WRITE to the cache is just a missed
            # optimization for future requests, never a reason to fail this one.
        else:
            _mark_cache_backend_reachable()


def _mark_cache_backend_reachable() -> None:
    from ..observability.metrics import CACHE_BACKEND_REACHABLE

    CACHE_BACKEND_REACHABLE.set(1)


def _mark_cache_backend_unreachable() -> None:
    from ..observability.metrics import CACHE_BACKEND_REACHABLE

    CACHE_BACKEND_REACHABLE.set(0)