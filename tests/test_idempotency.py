"""Replaying a feed must never duplicate products, and counts must be exact."""

from __future__ import annotations

import threading
import uuid

from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from app.ingest.pipeline import IngestDeps, RunResult, run_feed
from app.models import IngestRun
from tests.conftest import Tenants
from tests.fakes import FakeClock, FakeFetcher, products_json
from tests.support import count, create_feed


def run(
    factory: sessionmaker[TenantSession], tenant: uuid.UUID, feed: uuid.UUID, body: bytes
) -> RunResult:
    deps = IngestDeps(fetcher=FakeFetcher.constant(body), clock=FakeClock())
    with tenant_session(factory, tenant) as s:
        return run_feed(s, feed, deps)


def counts(r: RunResult) -> tuple[int, int, int]:
    return r.inserted, r.updated, r.skipped


def test_same_feed_three_times_inserts_once(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(10)
    assert counts(run(app_factory, tenants.a, feed, body)) == (10, 0, 0)
    assert counts(run(app_factory, tenants.a, feed, body)) == (0, 0, 10)
    assert counts(run(app_factory, tenants.a, feed, body)) == (0, 0, 10)
    assert count(app_factory, tenants.a, "SELECT count(*) FROM product") == 10


def test_one_changed_row_is_one_update(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    run(app_factory, tenants.a, feed, products_json(10))
    changed = products_json(10, row3={"price": "12.50"})
    result = run(app_factory, tenants.a, feed, changed)
    assert counts(result) == (0, 1, 9)
    assert count(
        app_factory, tenants.a, "SELECT price_cents FROM product WHERE external_id = 'sku-3'"
    ) == 1250


def test_volatile_field_change_is_not_an_update(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    run(app_factory, tenants.a, feed, products_json(3, row0={"fetched_at": "t1"}))
    result = run(app_factory, tenants.a, feed, products_json(3, row0={"fetched_at": "t2"}))
    assert counts(result) == (0, 0, 3)


def test_run_stats_are_persisted(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    result = run(app_factory, tenants.a, feed, products_json(4))
    with tenant_session(app_factory, tenants.a) as s:
        stored = s.get(IngestRun, result.run_id)
        assert stored is not None
        assert (stored.status, stored.fetched, stored.inserted) == ("succeeded", 4, 4)
        assert stored.finished_at is not None


def test_full_feed_tombstones_missing_and_revives_returning(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a, full_feed=True)
    run(app_factory, tenants.a, feed, products_json(10))
    smaller = run(app_factory, tenants.a, feed, products_json(8))
    assert smaller.tombstoned == 2
    assert counts(smaller) == (0, 0, 8)
    live = "SELECT count(*) FROM product WHERE deleted_at IS NULL"
    assert count(app_factory, tenants.a, live) == 8

    back = run(app_factory, tenants.a, feed, products_json(10))
    assert counts(back) == (0, 2, 8)  # the two tombstoned rows come back as updates
    assert count(app_factory, tenants.a, live) == 10


def test_delta_feed_does_not_tombstone(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a, full_feed=False)
    run(app_factory, tenants.a, feed, products_json(10))
    assert run(app_factory, tenants.a, feed, products_json(2)).tombstoned == 0


def test_empty_full_feed_does_not_wipe_catalogue(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a, full_feed=True)
    run(app_factory, tenants.a, feed, products_json(5))
    assert run(app_factory, tenants.a, feed, b"[]").tombstoned == 0
    live = "SELECT count(*) FROM product WHERE deleted_at IS NULL"
    assert count(app_factory, tenants.a, live) == 5


def test_same_external_ids_in_two_tenants_do_not_collide(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed_a = create_feed(app_factory, tenants.a)
    feed_b = create_feed(app_factory, tenants.b)
    assert counts(run(app_factory, tenants.a, feed_a, products_json(5))) == (5, 0, 0)
    # Upsert hot path under RLS for B: same external ids, separate rows.
    assert counts(run(app_factory, tenants.b, feed_b, products_json(5))) == (5, 0, 0)
    assert count(app_factory, tenants.a, "SELECT count(*) FROM product") == 5
    assert count(app_factory, tenants.b, "SELECT count(*) FROM product") == 5


def test_duplicate_external_id_within_feed_goes_to_dlq(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(3, row2={"id": "sku-0"})
    result = run(app_factory, tenants.a, feed, body)
    assert (result.inserted, result.failed) == (2, 1)


def test_batches_smaller_than_feed(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    deps = IngestDeps(fetcher=FakeFetcher.constant(products_json(25)), clock=FakeClock(),
                      batch_size=10)
    with tenant_session(app_factory, tenants.a) as s:
        assert counts(run_feed(s, feed, deps)) == (25, 0, 0)


def test_concurrent_runs_of_same_feed_produce_no_duplicates(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    body = products_json(10)
    barrier = threading.Barrier(2)

    def responder(_n: int) -> bytes:
        barrier.wait(timeout=10)  # both runs have fetched before either writes
        return body

    results: list[RunResult] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            deps = IngestDeps(fetcher=FakeFetcher(responder), clock=FakeClock())
            with tenant_session(app_factory, tenants.a) as s:
                results.append(run_feed(s, feed, deps))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    assert len(results) == 2
    assert sorted(counts(r) for r in results) == [(0, 0, 10), (10, 0, 0)]
    assert count(app_factory, tenants.a, "SELECT count(*) FROM product") == 10
