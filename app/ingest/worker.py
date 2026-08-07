"""Job queue worker: a Postgres table + FOR UPDATE SKIP LOCKED.

Scheduling is the one cross-tenant path in ingestion. It runs on the
feedforge_worker connection, which can see the queue and the scheduling
columns of feed_source for every tenant, and nothing else (it cannot read a
single product). The actual run happens on the *app* connection inside a
TenantSession for the job's tenant, under normal RLS.

    python -m app.ingest.worker
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, text
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import TenantSession, make_engine, tenant_session, tenant_sessionmaker
from app.ingest.fetch import HttpFetcher
from app.ingest.pipeline import IngestDeps, run_feed
from app.ingest.retry import SystemClock

log = logging.getLogger(__name__)

_ENQUEUE_DUE = text(
    """
    INSERT INTO ingest_job (tenant_id, feed_source_id)
    SELECT fs.tenant_id, fs.id
    FROM feed_source fs
    WHERE fs.active
      AND (fs.last_run_at IS NULL
           OR fs.last_run_at + make_interval(secs => fs.interval_seconds) <= now())
    ON CONFLICT (feed_source_id) WHERE status IN ('queued', 'running') DO NOTHING
    RETURNING id
    """
)

_CLAIM = text(
    """
    WITH next_job AS (
        SELECT id FROM ingest_job
        WHERE status = 'queued' AND run_after <= now()
        ORDER BY run_after, created_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE ingest_job j
    SET status = 'running', attempts = j.attempts + 1,
        locked_by = :worker_id, locked_at = now()
    FROM next_job
    WHERE j.id = next_job.id
    RETURNING j.id, j.tenant_id, j.feed_source_id, j.attempts
    """
)

_FINISH = text(
    """
    UPDATE ingest_job
    SET status = :status, finished_at = now(), last_error = :error
    WHERE id = :job_id
    """
)


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    tenant_id: uuid.UUID
    feed_source_id: uuid.UUID
    attempts: int


def enqueue_due(conn: Connection) -> int:
    """Queue every active feed whose interval has elapsed. Idempotent: the
    partial unique index allows one queued/running job per feed."""
    return len(conn.execute(_ENQUEUE_DUE).all())


def claim_job(conn: Connection, worker_id: str) -> ClaimedJob | None:
    """Claim one job. Concurrent workers skip rows another worker has locked
    instead of blocking on them."""
    row = conn.execute(_CLAIM, {"worker_id": worker_id}).first()
    if row is None:
        return None
    return ClaimedJob(id=row[0], tenant_id=row[1], feed_source_id=row[2], attempts=row[3])


def finish_job(conn: Connection, job_id: uuid.UUID, *, status: str, error: str | None) -> None:
    conn.execute(_FINISH, {"job_id": job_id, "status": status, "error": error})


def process_one(
    worker_engine: Engine,
    app_factory: sessionmaker[TenantSession],
    deps: IngestDeps,
    worker_id: str,
) -> bool:
    """Claim and run one job. Returns False when the queue is empty."""
    with worker_engine.begin() as conn:
        job = claim_job(conn, worker_id)
    if job is None:
        return False

    status, error = "done", None
    try:
        with tenant_session(app_factory, job.tenant_id) as session:
            result = run_feed(session, job.feed_source_id, deps)
        if result.status == "failed":
            status, error = "failed", result.error
    except Exception as exc:  # a crashed run must not leave the job 'running'
        log.exception("ingest job crashed", extra={"job_id": str(job.id)})
        status, error = "failed", f"{type(exc).__name__}: {exc}"

    with worker_engine.begin() as conn:
        finish_job(conn, job.id, status=status, error=error)
    return True


def main() -> None:  # pragma: no cover - process entry point
    from app.observability import configure_logging

    configure_logging()
    settings = Settings()
    worker_engine = make_engine(settings.worker_dsn, pool_size=1, max_overflow=0)
    app_engine = make_engine(settings.app_dsn, pool_size=2, max_overflow=0)
    deps = IngestDeps(
        fetcher=HttpFetcher(
            max_bytes=settings.max_feed_bytes, timeout=settings.fetch_timeout_seconds
        ),
        clock=SystemClock(),
    )
    worker_id = f"{socket.gethostname()}:{os.getpid()}"
    factory = tenant_sessionmaker(app_engine)
    last_schedule = 0.0
    while True:
        if time.monotonic() - last_schedule > 30:
            with worker_engine.begin() as conn:
                queued = enqueue_due(conn)
            if queued:
                log.info("queued due feeds", extra={"count": queued})
            last_schedule = time.monotonic()
        if not process_one(worker_engine, factory, deps, worker_id):
            time.sleep(1.0)


if __name__ == "__main__":  # pragma: no cover
    main()
