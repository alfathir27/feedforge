"""Retry with exponential backoff + jitter, with an injectable clock.

Policy: 5 attempts total, 4 sleeps between them: ~1s, 2s, 4s, 8s, each
jittered by +-20% so many tenants' feeds failing together do not retry in
lockstep. A 429's Retry-After raises the delay (never lowers it), capped at
max_delay. Only RetryableFetchError is retried; anything permanent fails on
the first attempt.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, TypeVar

from app.ingest.errors import FetchError

T = TypeVar("T")


class Clock(Protocol):
    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    jitter: float = 0.2

    def delay_for(
        self, failures: int, rng: random.Random, retry_after: float | None = None
    ) -> float:
        """Delay before the next attempt, after `failures` failed attempts (>= 1)."""
        delay: float = min(self.max_delay, self.base_delay * 2 ** (failures - 1))
        delay *= 1 + self.jitter * (2 * rng.random() - 1)
        if retry_after is not None:
            delay = max(delay, min(float(retry_after), self.max_delay))
        return delay


class RetryExhaustedError(Exception):
    def __init__(self, attempts: int, errors: list[str], last: FetchError) -> None:
        super().__init__(f"gave up after {attempts} attempt(s): {last}")
        self.attempts = attempts
        self.errors = errors
        self.last = last


def call_with_retry(
    fn: Callable[[], T], policy: RetryPolicy, clock: Clock, rng: random.Random
) -> T:
    errors: list[str] = []
    for attempt in range(1, policy.max_attempts + 1):
        try:
            return fn()
        except FetchError as exc:
            errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
            if not exc.retryable or attempt == policy.max_attempts:
                raise RetryExhaustedError(attempt, errors, exc) from exc
            clock.sleep(policy.delay_for(attempt, rng, exc.retry_after))
    raise AssertionError("unreachable: max_attempts must be >= 1")
