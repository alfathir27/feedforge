"""Feed sources, manual runs, run history, dead letters and their replay."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from app import audit
from app.deps import Principal, SessionDep, require_roles
from app.ingest.base import FeedOptions
from app.ingest.errors import SsrfBlockedError
from app.ingest.fetch import check_url_shape
from app.ingest.normalize import FieldMap
from app.models import DeadLetter, FeedSource, IngestRun
from app.repo import deadletter, jobs
from app.schemas import (
    DeadLetterOut,
    FeedCreate,
    FeedOut,
    IngestRunOut,
    JobOut,
    ReplayOut,
)

router = APIRouter(tags=["feeds"])

Manager = Annotated[Principal, Depends(require_roles("owner", "admin", "ingest"))]
Operator = Annotated[Principal, Depends(require_roles("owner", "admin"))]


def _feed_or_404(session: SessionDep, feed_id: uuid.UUID) -> FeedSource:
    feed = session.get(FeedSource, feed_id)
    if feed is None or feed.tenant_id != session.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
    return feed


@router.post("/feeds", status_code=status.HTTP_201_CREATED, response_model=FeedOut)
def create_feed(body: FeedCreate, session: SessionDep, principal: Manager) -> FeedSource:
    try:
        check_url_shape(body.url)
    except SsrfBlockedError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        FieldMap.from_mapping(body.field_map)
        FeedOptions.from_mapping(body.options)
    except (ValueError, LookupError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    feed = FeedSource(
        id=uuid.uuid4(),
        tenant_id=session.tenant_id,
        name=body.name,
        kind=body.kind,
        url=body.url,
        field_map=body.field_map,
        options=body.options,
        full_feed=body.full_feed,
        interval_seconds=body.interval_seconds,
        active=True,
    )
    session.add(feed)
    session.flush()
    # The URL is deliberately not recorded: partner URLs often carry tokens.
    audit.record(
        session,
        principal.actor,
        "feed.created",
        resource_type="feed",
        resource_id=feed.id,
        detail={"name": body.name, "kind": body.kind, "full_feed": body.full_feed},
    )
    session.commit()
    return feed


@router.get("/feeds", response_model=list[FeedOut])
def list_feeds(session: SessionDep, _principal: Manager) -> list[FeedSource]:
    stmt = (
        select(FeedSource)
        .where(FeedSource.tenant_id == session.tenant_id)
        .order_by(FeedSource.created_at)
    )
    return list(session.scalars(stmt))


@router.post("/feeds/{feed_id}/run", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def run_feed_now(feed_id: uuid.UUID, session: SessionDep, principal: Manager) -> JobOut:
    feed = _feed_or_404(session, feed_id)
    queued, job_id = jobs.enqueue(session, feed.id)
    audit.record(
        session,
        principal.actor,
        "feed.run_requested",
        resource_type="feed",
        resource_id=feed.id,
        detail={"queued": queued, "job_id": job_id},
    )
    session.commit()
    return JobOut(queued=queued, job_id=job_id)


@router.get("/feeds/{feed_id}/runs", response_model=list[IngestRunOut])
def list_runs(feed_id: uuid.UUID, session: SessionDep, _principal: Manager) -> list[IngestRun]:
    feed = _feed_or_404(session, feed_id)
    stmt = (
        select(IngestRun)
        .where(IngestRun.tenant_id == session.tenant_id, IngestRun.feed_source_id == feed.id)
        .order_by(IngestRun.started_at.desc())
        .limit(50)
    )
    return list(session.scalars(stmt))


@router.get("/dead-letters", response_model=list[DeadLetterOut])
def list_dead_letters(session: SessionDep, _principal: Operator) -> list[DeadLetter]:
    return deadletter.list_open(session, limit=100)


@router.post("/dead-letters/{dead_letter_id}/replay", response_model=ReplayOut)
def replay_dead_letter(
    dead_letter_id: uuid.UUID, session: SessionDep, principal: Operator
) -> ReplayOut:
    """fetch/parse: enqueue the feed again. row: re-ingest that one record
    with the feed's current field_map. Resolves the entry exactly once."""
    try:
        result = deadletter.replay(session, dead_letter_id, actor=principal.actor)
    except deadletter.ReplayError as exc:
        session.rollback()  # undo resolved_at if the UPDATE already ran
        raise HTTPException(exc.status, exc.detail) from exc
    session.commit()
    return ReplayOut(
        dead_letter_id=result.dead_letter_id,
        kind=result.kind,
        feed_source_id=result.feed_source_id,
        queued=result.queued,
        job_id=result.job_id,
        external_id=result.external_id,
    )
