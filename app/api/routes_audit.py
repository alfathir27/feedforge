"""Read the tenant's audit log (owner/admin), newest first, keyset-paginated."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app import audit
from app.deps import Principal, SessionDep, require_roles
from app.schemas import AuditEntryOut, AuditPage

router = APIRouter(tags=["audit"])

Operator = Annotated[Principal, Depends(require_roles("owner", "admin"))]


@router.get("/audit", response_model=AuditPage)
def list_audit(
    session: SessionDep,
    _principal: Operator,
    before: Annotated[
        str | None,
        Query(
            max_length=100,
            description="next_cursor from the previous page, or an ISO-8601 timestamp "
            "(entries strictly older than it)",
        ),
    ] = None,
    action_prefix: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> AuditPage:
    cursor: audit.AuditCursor | None = None
    if before is not None:
        try:
            cursor = audit.AuditCursor.decode(before)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid 'before' cursor") from exc
    entries, next_cursor = audit.list_entries(
        session, limit=limit, before=cursor, action_prefix=action_prefix
    )
    return AuditPage(
        items=[AuditEntryOut.model_validate(e) for e in entries],
        next_cursor=next_cursor.encode() if next_cursor is not None else None,
    )
