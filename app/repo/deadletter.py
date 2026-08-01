"""Dead-letter queue.

What "the original payload" means depends on the failure:
* kind='fetch'  the whole fetch failed after retries: {url, errors[]}; the
                feed body never arrived, so there is nothing else to keep.
* kind='parse'  the body arrived but is unusable: {url, content_type}. The
                body is not stored in Postgres (it can be hundreds of MB);
                production would keep it in object storage and store the key.
* kind='row'    one record failed validation: {raw: <the record as parsed>}.
next_attempt_at is set for fetch/parse failures (manual or scheduled replay);
row failures need a mapping/partner fix first, so it stays NULL.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text

from app import audit
from app.db import TenantSession
from app.ingest.base import FeedOptions
from app.ingest.errors import RowValidationError
from app.ingest.normalize import FieldMap, normalize_record
from app.models import DeadLetter, FeedSource, IngestRun, Product
from app.repo.jobs import enqueue
from app.repo.products import upsert_products

MAX_ERROR_LEN = 2000


@dataclass(frozen=True)
class DeadLetterEntry:
    kind: str
    payload: dict[str, Any]
    error: str
    attempts: int = 1
    next_attempt_at: datetime | None = None


def jsonable(value: object) -> Any:
    """Make parser output JSON-serialisable (Decimal -> str, recursively)."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


def add_dead_letters(
    session: TenantSession, ingest_run_id: uuid.UUID, entries: Iterable[DeadLetterEntry]
) -> None:
    session.add_all(
        [
            DeadLetter(
                id=uuid.uuid4(),
                tenant_id=session.tenant_id,
                ingest_run_id=ingest_run_id,
                kind=entry.kind,
                payload=jsonable(entry.payload),
                error=entry.error[:MAX_ERROR_LEN],
                attempts=entry.attempts,
                next_attempt_at=entry.next_attempt_at,
            )
            for entry in entries
        ]
    )


_RESOLVE_ONCE = text(
    """
    UPDATE dead_letter SET resolved_at = now()
    WHERE id = CAST(:id AS uuid) AND resolved_at IS NULL
    RETURNING kind, payload, ingest_run_id, created_at
    """
)


class ReplayError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class ReplayResult:
    dead_letter_id: uuid.UUID
    kind: str
    feed_source_id: uuid.UUID
    queued: bool | None = None  # fetch/parse: a new job was inserted
    job_id: uuid.UUID | None = None  # fetch/parse: the new or already active job
    external_id: str | None = None  # row: the product written


def replay(
    session: TenantSession, dead_letter_id: uuid.UUID, *, actor: audit.Actor
) -> ReplayResult:
    """Resolve a dead letter once and act on it, in the caller's transaction.

    The conditional UPDATE is the idempotency guard: of two concurrent
    replays, one gets the row and the other blocks on the row lock, then sees
    resolved_at set and gets nothing back (409). Any ReplayError raised after
    the UPDATE must be followed by a rollback, which the caller does.
    """
    row = session.execute(_RESOLVE_ONCE, {"id": str(dead_letter_id)}).first()
    if row is None:
        existing = session.get(DeadLetter, dead_letter_id)
        if existing is None or existing.tenant_id != session.tenant_id:
            raise ReplayError(404, "dead letter not found")
        raise ReplayError(409, "dead letter already replayed")

    kind, payload, run_id, dead_at = row
    feed = session.scalars(
        select(FeedSource)
        .join(IngestRun, (IngestRun.feed_source_id == FeedSource.id)
              & (IngestRun.tenant_id == FeedSource.tenant_id))
        .where(IngestRun.id == run_id, IngestRun.tenant_id == session.tenant_id)
    ).first()
    if feed is None:
        # Unreachable while ingest_run -> feed_source is ON DELETE CASCADE
        # (deleting the feed deletes this dead letter); kept as a guard.
        raise ReplayError(409, "the source feed no longer exists")

    result = ReplayResult(dead_letter_id=dead_letter_id, kind=kind, feed_source_id=feed.id)
    if kind == "row":
        result = _replay_row(session, feed, payload, dead_at, result)
        detail: dict[str, Any] = {"kind": kind, "external_id": result.external_id}
    else:
        queued, job_id = enqueue(session, feed.id)  # app.repo.jobs.enqueue
        result = replace(result, queued=queued, job_id=job_id)
        detail = {"kind": kind, "queued": queued, "job_id": job_id}
    detail["feed_source_id"] = feed.id
    audit.record(
        session,
        actor,
        "dead_letter.replayed",
        resource_type="dead_letter",
        resource_id=dead_letter_id,
        detail=detail,
    )
    return result


def _replay_row(
    session: TenantSession,
    feed: FeedSource,
    payload: dict[str, Any],
    dead_at: datetime,
    result: ReplayResult,
) -> ReplayResult:
    raw = payload.get("raw")
    if not isinstance(raw, dict):
        raise ReplayError(422, "dead letter has no record to replay")
    try:
        options = FeedOptions.from_mapping(feed.options)
        product = normalize_record(raw, FieldMap.from_mapping(feed.field_map),
                                   options.default_currency)
    except (RowValidationError, ValueError, LookupError, TypeError) as exc:
        raise ReplayError(422, f"record still fails validation: {exc}") from exc

    current = session.scalars(
        select(Product.updated_at).where(
            Product.tenant_id == session.tenant_id, Product.external_id == product.external_id
        )
    ).first()
    if current is not None and current > dead_at:
        # A later run already wrote this product; replaying would roll it back.
        raise ReplayError(409, "superseded: the product was updated after this dead letter")
    upsert_products(session, feed.id, [product])
    return replace(result, external_id=product.external_id)


def list_open(session: TenantSession, *, limit: int) -> list[DeadLetter]:
    stmt = (
        select(DeadLetter)
        .where(DeadLetter.tenant_id == session.tenant_id, DeadLetter.resolved_at.is_(None))
        .order_by(DeadLetter.created_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))
