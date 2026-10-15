"""Job queue: cross-tenant scheduling with SKIP LOCKED, tenant-scoped execution."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from app.ingest.pipeline import IngestDeps
from app.ingest.worker import claim_job, enqueue_due, process_one
from tests.conftest import Tenants
from tests.fakes import FakeClock, FakeFetcher, products_json
from tests.support import count, create_feed


def test_worker_role_cannot_read_tenant_data(tenants: Tenants, worker_engine: Engine) -> None:
    for sql in ("SELECT count(*) FROM product", "SELECT url FROM feed_source",
                "SELECT count(*) FROM tenant"):
        with worker_engine.connect() as conn, pytest.raises(ProgrammingError) as err:
            conn.execute(text(sql))
        assert getattr(err.value.orig, "sqlstate", None) == "42501"


def test_enqueue_due_is_cross_tenant_and_idempotent(
    tenants: Tenants, app_factory: sessionmaker[TenantSession], worker_engine: Engine
) -> None:
    create_feed(app_factory, tenants.a)
    create_feed(app_factory, tenants.b)
    with worker_engine.begin() as conn:
        assert enqueue_due(conn) == 2
    with worker_engine.begin() as conn:
        assert enqueue_due(conn) == 0  # one queued/running job per feed


def test_skip_locked_hands_each_job_to_one_worker(
    tenants: Tenants, app_factory: sessionmaker[TenantSession], worker_engine: Engine
) -> None:
    create_feed(app_factory, tenants.a)
    create_feed(app_factory, tenants.b)
    with worker_engine.begin() as conn:
        enqueue_due(conn)

    first = worker_engine.connect()
    second = worker_engine.connect()
    third = worker_engine.connect()
    try:
        first.begin()
        second.begin()
        third.begin()
        job1 = claim_job(first, "w1")  # row lock held: transaction still open
        job2 = claim_job(second, "w2")  # does not block, skips job1's row
        job3 = claim_job(third, "w3")
        assert job1 is not None and job2 is not None
        assert job1.id != job2.id
        assert {job1.tenant_id, job2.tenant_id} == {tenants.a, tenants.b}
        assert job3 is None
    finally:
        for conn in (first, second, third):
            conn.rollback()
            conn.close()


def test_process_one_runs_the_job_under_its_tenant(
    tenants: Tenants,
    app_factory: sessionmaker[TenantSession],
    worker_engine: Engine,
) -> None:
    create_feed(app_factory, tenants.a)
    with worker_engine.begin() as conn:
        enqueue_due(conn)
    deps = IngestDeps(fetcher=FakeFetcher.constant(products_json(4)), clock=FakeClock())

    assert process_one(worker_engine, app_factory, deps, "w1") is True
    assert process_one(worker_engine, app_factory, deps, "w1") is False

    assert count(app_factory, tenants.a, "SELECT count(*) FROM product") == 4
    assert count(app_factory, tenants.b, "SELECT count(*) FROM product") == 0
    with worker_engine.connect() as conn:
        status, attempts = conn.execute(text("SELECT status, attempts FROM ingest_job")).one()
    assert (status, attempts) == ("done", 1)


def test_failed_run_marks_job_failed(
    tenants: Tenants,
    app_factory: sessionmaker[TenantSession],
    worker_engine: Engine,
) -> None:
    from app.ingest.errors import PermanentFetchError

    create_feed(app_factory, tenants.a)
    with worker_engine.begin() as conn:
        enqueue_due(conn)
    fetcher = FakeFetcher(lambda _n: PermanentFetchError("gone"))
    deps = IngestDeps(fetcher=fetcher, clock=FakeClock())
    assert process_one(worker_engine, app_factory, deps, "w1") is True
    with worker_engine.connect() as conn:
        status, error = conn.execute(text("SELECT status, last_error FROM ingest_job")).one()
    assert status == "failed" and "gone" in error


def test_recently_run_feed_is_not_due(
    tenants: Tenants, app_factory: sessionmaker[TenantSession], worker_engine: Engine
) -> None:
    create_feed(app_factory, tenants.a)
    with worker_engine.begin() as conn:
        enqueue_due(conn)
    deps = IngestDeps(fetcher=FakeFetcher.constant(products_json(1)), clock=FakeClock())
    process_one(worker_engine, app_factory, deps, "w1")

    def set_last_run(seconds_ago: int) -> None:
        with tenant_session(app_factory, tenants.a) as s:
            s.execute(
                text("UPDATE feed_source SET last_run_at = now() - make_interval(secs => :s)"),
                {"s": seconds_ago},
            )
            s.commit()

    set_last_run(60)  # interval is 3600 s
    with worker_engine.begin() as conn:
        assert enqueue_due(conn) == 0
    set_last_run(7200)
    with worker_engine.begin() as conn:
        assert enqueue_due(conn) == 1
