"""Enqueue ingest jobs from the app role (tenant-scoped)."""

from __future__ import annotations

import uuid

from sqlalchemy import select, text

from app.db import TenantSession
from app.models import IngestJob

_ENQUEUE = text(
    """
    INSERT INTO ingest_job (tenant_id, feed_source_id)
    VALUES (CAST(:tenant_id AS uuid), CAST(:feed_source_id AS uuid))
    ON CONFLICT (feed_source_id) WHERE status IN ('queued', 'running') DO NOTHING
    RETURNING id
    """
)


def enqueue(session: TenantSession, feed_id: uuid.UUID) -> tuple[bool, uuid.UUID | None]:
    """Queue a run of one feed. Returns (inserted, job id).

    At most one queued/running job exists per feed (partial unique index). If
    one is already active, nothing is inserted and that job's id is returned.
    """
    row = session.execute(
        _ENQUEUE, {"tenant_id": str(session.tenant_id), "feed_source_id": str(feed_id)}
    ).first()
    if row is not None:
        job_id: uuid.UUID = row[0]
        return True, job_id
    active = session.scalars(
        select(IngestJob.id).where(
            IngestJob.tenant_id == session.tenant_id,
            IngestJob.feed_source_id == feed_id,
            IngestJob.status.in_(("queued", "running")),
        )
    ).first()
    return False, active
