"""Retry/backoff with an injected clock (no real sleeping) and the DLQ."""

from __future__ import annotations

import random
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from app.ingest.errors import PermanentFetchError, RetryableFetchError
from app.ingest.pipeline import IngestDeps, RunResult, run_feed
from app.ingest.retry import RetryPolicy
from app.models import DeadLetter, IngestRun, Product
from tests.conftest import Tenants
from tests.fakes import FakeClock, FakeFetcher, products_json
from tests.support import create_feed


def run_with(
    factory: sessionmaker[TenantSession], tenant: uuid.UUID, feed: uuid.UUID,
    fetcher: FakeFetcher, clock: FakeClock,
) -> RunResult:
    deps = IngestDeps(fetcher=fetcher, clock=clock, rng=random.Random(42))
    with tenant_session(factory, tenant) as s:
        return run_feed(s, feed, deps)


def dead_letters(factory: sessionmaker[TenantSession], tenant: uuid.UUID) -> list[DeadLetter]:
    with tenant_session(factory, tenant) as s:
        return list(s.scalars(select(DeadLetter).order_by(DeadLetter.created_at)))


def test_policy_delays_are_exponential_with_bounded_jitter() -> None:
    policy = RetryPolicy()
    rng = random.Random(7)
    for failures, base in [(1, 1.0), (2, 2.0), (3, 4.0), (4, 8.0)]:
        delay = policy.delay_for(failures, rng)
        assert base * 0.8 <= delay <= base * 1.2
    assert policy.delay_for(1, rng, retry_after=30) == 30
    assert policy.delay_for(1, rng, retry_after=10_000) == policy.max_delay


def test_always_failing_fetch_gives_five_attempts_and_one_dead_letter(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    fetcher = FakeFetcher(lambda n: RetryableFetchError(f"503 on call {n}"))
    clock = FakeClock()

    result = run_with(app_factory, tenants.a, feed, fetcher, clock)

    assert result.status == "failed"
    assert fetcher.calls == 5
    assert len(clock.sleeps) == 4  # no real sleeping: the fake clock recorded them
    for slept, base in zip(clock.sleeps, [1, 2, 4, 8], strict=True):
        assert base * 0.8 <= slept <= base * 1.2

    letters = dead_letters(app_factory, tenants.a)
    assert len(letters) == 1
    letter = letters[0]
    assert (letter.kind, letter.attempts) == ("fetch", 5)
    assert letter.payload["url"].startswith("https://")
    assert len(letter.payload["errors"]) == 5
    assert letter.next_attempt_at is not None and letter.next_attempt_at > clock.now()

    with tenant_session(app_factory, tenants.a) as s:
        run = s.get(IngestRun, result.run_id)
        assert run is not None and run.status == "failed"


def test_permanent_error_is_not_retried(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    fetcher = FakeFetcher(lambda _n: PermanentFetchError("404"))
    clock = FakeClock()
    result = run_with(app_factory, tenants.a, feed, fetcher, clock)
    assert (result.status, fetcher.calls, clock.sleeps) == ("failed", 1, [])
    [letter] = dead_letters(app_factory, tenants.a)
    assert (letter.kind, letter.attempts) == ("fetch", 1)


def test_recovers_after_transient_failures(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(3)
    fetcher = FakeFetcher(lambda n: RetryableFetchError("timeout") if n < 3 else body)
    clock = FakeClock()
    result = run_with(app_factory, tenants.a, feed, fetcher, clock)
    assert (result.status, result.inserted, result.fetch_attempts) == ("succeeded", 3, 3)
    assert len(clock.sleeps) == 2
    assert dead_letters(app_factory, tenants.a) == []


def test_retry_after_is_honoured(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(1)
    fetcher = FakeFetcher(
        lambda n: RetryableFetchError("429", retry_after=30.0) if n == 1 else body
    )
    clock = FakeClock()
    run_with(app_factory, tenants.a, feed, fetcher, clock)
    assert clock.sleeps == [30.0]


def test_bad_rows_go_to_dlq_and_good_rows_are_ingested(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(10, row4={"price": "free"}, row7={"title": ""})
    result = run_with(app_factory, tenants.a, feed, FakeFetcher.constant(body), FakeClock())
    assert (result.status, result.inserted, result.failed, result.fetched) == (
        "succeeded", 8, 2, 10
    )
    letters = dead_letters(app_factory, tenants.a)
    assert sorted(dl.kind for dl in letters) == ["row", "row"]
    assert {dl.payload["raw"]["id"] for dl in letters} == {"sku-4", "sku-7"}
    assert all(dl.next_attempt_at is None for dl in letters)


def test_unparseable_document_rolls_back_and_dead_letters(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a, kind="xml")
    body = b"<feed><product><id>1</id><title>a</title><price>1</price><in_stock>1</in_stock>" \
           b"</product><product>"
    result = run_with(app_factory, tenants.a, feed, FakeFetcher.constant(body), FakeClock())
    assert result.status == "failed"
    [letter] = dead_letters(app_factory, tenants.a)
    assert letter.kind == "parse"
    with tenant_session(app_factory, tenants.a) as s:
        # The record parsed before the error was rolled back with the run.
        assert s.scalars(select(Product)).all() == []


@pytest.mark.parametrize("kind", ["xml"])
def test_xxe_feed_is_dead_lettered_not_parsed(
    kind: str, tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a, kind=kind)
    body = b'<?xml version="1.0"?><!DOCTYPE f [<!ENTITY x SYSTEM "file:///etc/passwd">]>' \
           b"<f><product><id>&x;</id></product></f>"
    result = run_with(app_factory, tenants.a, feed, FakeFetcher.constant(body), FakeClock())
    assert result.status == "failed"
    [letter] = dead_letters(app_factory, tenants.a)
    assert letter.kind == "parse" and "unsafe XML" in letter.error


def test_etag_is_stored_and_sent_next_time(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    fetcher = FakeFetcher.constant(products_json(1))
    run_with(app_factory, tenants.a, feed, fetcher, FakeClock())
    run_with(app_factory, tenants.a, feed, fetcher, FakeClock())
    assert fetcher.seen_etags == [None, '"v1"']
