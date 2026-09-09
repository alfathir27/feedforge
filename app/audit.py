"""Append-only audit log: writing events and reading them back with keyset paging.

Writes are a Core INSERT with no RETURNING, so a role that holds INSERT but
not SELECT (feedforge_worker) can write them too. Writes run in the caller's
transaction, so the event commits or rolls back with the action it describes.

Never put request bodies or secrets in `detail`. `record()` refuses
secret-looking keys as a guard against accidents. It is not a substitute for
care.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import TIMESTAMP, BigInteger, bindparam, cast, select, text, tuple_

from app.db import TenantSession
from app.models import AuditLog

ActorKind = Literal["user", "api_key", "worker", "system"]

FORBIDDEN_DETAIL_KEYS = frozenset(
    {"key", "api_key", "plaintext", "password", "secret", "token", "authorization", "body"}
)

_INSERT = text(
    """
    INSERT INTO audit_log
        (tenant_id, actor_kind, actor_id, action, resource_type, resource_id, detail)
    VALUES
        (CAST(:tenant_id AS uuid), :actor_kind, :actor_id, :action, :resource_type,
         :resource_id, CAST(:detail AS jsonb))
    """
)


@dataclass(frozen=True)
class Actor:
    kind: ActorKind
    id: str | None = None


SYSTEM = Actor("system", None)


def _check_detail(detail: dict[str, Any]) -> None:
    for key, value in detail.items():
        if key.lower() in FORBIDDEN_DETAIL_KEYS:
            raise ValueError(f"audit detail must not contain {key!r}")
        if isinstance(value, dict):
            _check_detail(value)


def record(
    session: TenantSession,
    actor: Actor,
    action: str,
    *,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    detail = detail or {}
    _check_detail(detail)
    session.execute(
        _INSERT,
        {
            "tenant_id": str(session.tenant_id),
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "action": action,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "detail": json.dumps(detail, default=str, sort_keys=True),
        },
    )


# --- reading ---------------------------------------------------------------

_CURSOR_SEP = "|"


@dataclass(frozen=True)
class AuditCursor:
    created_at: datetime
    id: int | None  # None: a bare timestamp, i.e. "strictly older than"

    def encode(self) -> str:
        if self.id is None:
            return self.created_at.isoformat()
        return f"{self.created_at.isoformat()}{_CURSOR_SEP}{self.id}"

    @classmethod
    def decode(cls, raw: str) -> AuditCursor:
        stamp, sep, ident = raw.partition(_CURSOR_SEP)
        created_at = datetime.fromisoformat(stamp.strip().replace(" ", "+"))
        if created_at.tzinfo is None:
            raise ValueError("cursor timestamp must include a UTC offset")
        if not sep:
            return cls(created_at, None)
        return cls(created_at, int(ident))


def escape_like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_entries(
    session: TenantSession,
    *,
    limit: int,
    before: AuditCursor | None = None,
    action_prefix: str | None = None,
) -> tuple[list[AuditLog], AuditCursor | None]:
    """Newest first. Returns (page, cursor for the next page or None).

    Fetches limit + 1 rows to learn whether another page exists, no count(*).
    """
    stmt = select(AuditLog).where(AuditLog.tenant_id == session.tenant_id)
    if before is not None:
        if before.id is None:
            stmt = stmt.where(AuditLog.created_at < before.created_at)
        else:
            stmt = stmt.where(
                tuple_(AuditLog.created_at, AuditLog.id)
                < tuple_(
                    cast(
                        bindparam("cursor_created_at", before.created_at), TIMESTAMP(timezone=True)
                    ),
                    cast(bindparam("cursor_id", before.id), BigInteger),
                )
            )
    if action_prefix:
        stmt = stmt.where(AuditLog.action.like(escape_like(action_prefix) + "%", escape="\\"))
    stmt = stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit + 1)
    rows = list(session.scalars(stmt))
    page = rows[:limit]
    next_cursor: AuditCursor | None = None
    if len(rows) > limit:
        last = page[-1]
        next_cursor = AuditCursor(last.created_at, last.id)
    return page, next_cursor
