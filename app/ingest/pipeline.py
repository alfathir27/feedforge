"""One ingest run of one feed source, for one tenant.

Transaction layout (no transaction is held open across network I/O):
1. read the feed_source row, end the transaction
2. fetch with retry (no DB work)
3. one transaction for the whole run:
     pg_advisory_xact_lock(feed)      serialise concurrent runs of this feed
     insert ingest_run
     parse -> normalise -> batched upsert
     tombstone products missing from a full feed
     row-level DLQ entries, run stats, feed cursor (ETag/Last-Modified)
   A ParseError anywhere rolls the whole run back (no half-ingested feed),
   then a separate transaction records the failure + a DLQ entry.
"""

from __future__ import annotations

import logging
import random
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import IO, Protocol

from sqlalchemy import text, update

from app.db import TenantSession
from app.ingest.base import BadRecord, FeedOptions
from app.ingest.connectors import connector_for
from app.ingest.errors import ParseError, RowValidationError
from app.ingest.fetch import FetchResult
from app.ingest.normalize import CanonicalProduct, FieldMap, normalize_record
from app.ingest.retry import Clock, RetryExhaustedError, RetryPolicy, call_with_retry
from app.models import FeedSource, IngestRun
from app.repo.deadletter import DeadLetterEntry, add_dead_letters, jsonable
from app.repo.products import tombstone_missing, upsert_products

log = logging.getLogger(__name__)

ADVISORY_LOCK_NAMESPACE = 7301
_LOCK_FEED = text("SELECT pg_advisory_xact_lock(:ns, hashtext(:key))")


class Fetcher(Protocol):
    def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult: ...


@dataclass
class IngestDeps:
    fetcher: Fetcher
    clock: Clock
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    rng: random.Random = field(default_factory=random.Random)
    batch_size: int = 1000
    replay_delay: timedelta = timedelta(hours=1)


@dataclass
class RunResult:
    run_id: uuid.UUID
    status: str
    fetch_attempts: int = 0
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    tombstoned: int = 0
    error: str | None = None


@dataclass(frozen=True)
class _Feed:
    id: uuid.UUID
    kind: str
    url: str
    field_map: FieldMap
    options: FeedOptions
    full_feed: bool
    etag: str | None
    last_modified: str | None


def _load_feed(session: TenantSession, feed_source_id: uuid.UUID) -> _Feed:
    feed = session.get(FeedSource, feed_source_id)
    if feed is None or feed.tenant_id != session.tenant_id:
        raise LookupError(f"feed source {feed_source_id} not found for this tenant")
    return _Feed(
        id=feed.id,
        kind=feed.kind,
        url=feed.url,
        field_map=FieldMap.from_mapping(feed.field_map),
        options=FeedOptions.from_mapping(feed.options),
        full_feed=feed.full_feed,
        etag=feed.etag,
        last_modified=feed.last_modified,
    )


def run_feed(session: TenantSession, feed_source_id: uuid.UUID, deps: IngestDeps) -> RunResult:
    feed = _load_feed(session, feed_source_id)
    session.commit()  # do not hold a transaction (or its snapshot) across the fetch

    attempts = 0

    def fetch_once() -> FetchResult:
        nonlocal attempts
        attempts += 1
        return deps.fetcher.fetch(feed.url, etag=feed.etag, last_modified=feed.last_modified)

    try:
        fetched = call_with_retry(fetch_once, deps.policy, deps.clock, deps.rng)
    except RetryExhaustedError as exc:
        return _record_failure(
            session,
            feed,
            deps,
            kind="fetch",
            error=str(exc),
            attempts=exc.attempts,
            payload={"url": feed.url, "errors": exc.errors},
        )

    if fetched.not_modified:
        return _record_not_modified(session, feed, deps, attempts)

    body = fetched.body
    if body is None:
        raise RuntimeError("fetcher returned neither a body nor not_modified")
    try:
        return _ingest(session, feed, deps, fetched, body, attempts)
    except ParseError as exc:
        session.rollback()
        return _record_failure(
            session,
            feed,
            deps,
            kind="parse",
            error=str(exc),
            attempts=attempts,
            payload={"url": feed.url, "content_type": fetched.content_type},
        )
    except BaseException:
        session.rollback()
        raise
    finally:
        body.close()


def _ingest(
    session: TenantSession,
    feed: _Feed,
    deps: IngestDeps,
    fetched: FetchResult,
    body: IO[bytes],
    attempts: int,
) -> RunResult:
    started = deps.clock.now()
    session.execute(_LOCK_FEED, {"ns": ADVISORY_LOCK_NAMESPACE, "key": str(feed.id)})
    run = IngestRun(
        id=uuid.uuid4(),
        tenant_id=session.tenant_id,
        feed_source_id=feed.id,
        status="running",
        started_at=started,
    )
    session.add(run)
    session.flush()

    result = RunResult(run_id=run.id, status="succeeded", fetch_attempts=attempts)
    seen: set[str] = set()
    batch: list[CanonicalProduct] = []
    dead: list[DeadLetterEntry] = []

    def flush_batch() -> None:
        flags = upsert_products(session, feed.id, batch)
        inserted = sum(flags)
        result.inserted += inserted
        result.updated += len(flags) - inserted
        result.skipped += len(batch) - len(flags)
        batch.clear()

    connector = connector_for(feed.kind, feed.options)
    for item in connector.records(body):
        result.fetched += 1
        if isinstance(item, BadRecord):
            dead.append(DeadLetterEntry("row", {"raw": item.raw}, item.error))
            continue
        try:
            product = normalize_record(item, feed.field_map, feed.options.default_currency)
        except RowValidationError as exc:
            dead.append(DeadLetterEntry("row", {"raw": jsonable(dict(item))}, str(exc)))
            continue
        if product.external_id in seen:
            dead.append(
                DeadLetterEntry(
                    "row", {"raw": jsonable(dict(item))}, "duplicate external_id in feed"
                )
            )
            continue
        seen.add(product.external_id)
        batch.append(product)
        if len(batch) >= deps.batch_size:
            flush_batch()
    flush_batch()

    # An empty or fully-invalid "full" feed is far more likely a partner
    # outage than a real "delete the whole catalogue"; do not tombstone.
    if feed.full_feed and seen:
        result.tombstoned = tombstone_missing(session, feed.id, seen)

    result.failed = len(dead)
    add_dead_letters(session, run.id, dead)

    run.status = result.status
    run.finished_at = deps.clock.now()
    run.fetched = result.fetched
    run.inserted = result.inserted
    run.updated = result.updated
    run.skipped = result.skipped
    run.failed = result.failed
    run.tombstoned = result.tombstoned
    session.execute(
        update(FeedSource)
        .where(FeedSource.id == feed.id, FeedSource.tenant_id == session.tenant_id)
        .values(etag=fetched.etag, last_modified=fetched.last_modified, last_run_at=started)
    )
    session.commit()
    log.info(
        "ingest run finished",
        extra={
            "tenant_id": str(session.tenant_id),
            "feed_source_id": str(feed.id),
            "ingest_run_id": str(run.id),
            "inserted": result.inserted,
            "updated": result.updated,
            "skipped": result.skipped,
            "failed": result.failed,
            "tombstoned": result.tombstoned,
        },
    )
    return result


def _record_not_modified(
    session: TenantSession, feed: _Feed, deps: IngestDeps, attempts: int
) -> RunResult:
    now = deps.clock.now()
    run = IngestRun(
        id=uuid.uuid4(),
        tenant_id=session.tenant_id,
        feed_source_id=feed.id,
        status="not_modified",
        started_at=now,
        finished_at=now,
    )
    session.add(run)
    session.execute(
        update(FeedSource)
        .where(FeedSource.id == feed.id, FeedSource.tenant_id == session.tenant_id)
        .values(last_run_at=now)
    )
    session.commit()
    return RunResult(run_id=run.id, status="not_modified", fetch_attempts=attempts)


def _record_failure(
    session: TenantSession,
    feed: _Feed,
    deps: IngestDeps,
    *,
    kind: str,
    error: str,
    attempts: int,
    payload: dict[str, object],
) -> RunResult:
    now = deps.clock.now()
    run = IngestRun(
        id=uuid.uuid4(),
        tenant_id=session.tenant_id,
        feed_source_id=feed.id,
        status="failed",
        started_at=now,
        finished_at=now,
        error=error[:2000],
    )
    session.add(run)
    session.flush()
    add_dead_letters(
        session,
        run.id,
        [
            DeadLetterEntry(
                kind=kind,
                payload=payload,
                error=error,
                attempts=max(1, attempts),
                next_attempt_at=now + deps.replay_delay,
            )
        ],
    )
    session.execute(
        update(FeedSource)
        .where(FeedSource.id == feed.id, FeedSource.tenant_id == session.tenant_id)
        .values(last_run_at=now)
    )
    session.commit()
    log.warning(
        "ingest run failed",
        extra={
            "tenant_id": str(session.tenant_id),
            "feed_source_id": str(feed.id),
            "ingest_run_id": str(run.id),
            "kind": kind,
            "attempts": attempts,
        },
    )
    return RunResult(run_id=run.id, status="failed", fetch_attempts=attempts, error=error)
