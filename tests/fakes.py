"""Test doubles for ingestion: a clock that does not sleep, a scripted fetcher."""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ingest.fetch import FetchResult


class FakeClock:
    """Records sleeps instead of sleeping; advances `now` by the slept amount."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)


Responder = Callable[[int], bytes | Exception]


class FakeFetcher:
    """Calls responder(call_number) and returns its bytes or raises its error."""

    def __init__(self, responder: Responder, etag: str | None = '"v1"') -> None:
        self.responder = responder
        self.etag = etag
        self.calls = 0
        self.seen_etags: list[str | None] = []
        self._lock = threading.Lock()

    @classmethod
    def constant(cls, body: bytes) -> FakeFetcher:
        return cls(lambda _n: body)

    def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult:
        with self._lock:
            self.calls += 1
            call = self.calls
            self.seen_etags.append(etag)
        outcome = self.responder(call)
        if isinstance(outcome, Exception):
            raise outcome
        return FetchResult(
            not_modified=False, body=io.BytesIO(outcome), etag=self.etag, content_type="x"
        )


def products_json(n: int, *, prefix: str = "sku", price: str = "9.99", **overrides: Any) -> bytes:
    """A JSON array of n valid products; rowN={...} overrides fields of row N."""
    rows = []
    for i in range(n):
        row: dict[str, Any] = {
            "id": f"{prefix}-{i}",
            "title": f"Product {i}",
            "price": price,
            "currency": "EUR",
            "in_stock": True,
        }
        row.update(overrides.get(f"row{i}", {}))
        rows.append(row)
    return json.dumps(rows).encode()
