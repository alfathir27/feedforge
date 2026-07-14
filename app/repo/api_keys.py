"""API key creation and revocation, shared by the admin API and the CLI.

Both run inside the key's tenant scope (api_key is FORCE RLS, which binds the
owner role as well) and write the audit event in the same transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from app import audit
from app.auth import generate_api_key
from app.db import TenantSession
from app.models import ApiKey

_REVOKE = text(
    """
    UPDATE api_key SET revoked_at = now()
    WHERE id = CAST(:id AS uuid) AND revoked_at IS NULL
    RETURNING prefix, revoked_at
    """
)


@dataclass(frozen=True)
class CreatedKey:
    id: uuid.UUID
    prefix: str
    plaintext: str  # shown once, never stored


def create_api_key(
    session: TenantSession, *, name: str, role: str, actor: audit.Actor
) -> CreatedKey:
    new_key = generate_api_key()
    key_id = uuid.uuid4()
    session.add(
        ApiKey(
            id=key_id,
            tenant_id=session.tenant_id,
            name=name,
            prefix=new_key.prefix,
            key_hash=new_key.key_hash,
            role=role,
        )
    )
    session.flush()
    audit.record(
        session,
        actor,
        "api_key.created",
        resource_type="api_key",
        resource_id=key_id,
        detail={"prefix": new_key.prefix, "role": role, "name": name},
    )
    return CreatedKey(id=key_id, prefix=new_key.prefix, plaintext=new_key.plaintext)


@dataclass(frozen=True)
class RevokeResult:
    status: str  # "revoked" | "already_revoked" | "not_found"
    prefix: str | None = None
    revoked_at: datetime | None = None


def revoke_api_key(
    session: TenantSession, key_id: uuid.UUID, *, actor: audit.Actor
) -> RevokeResult:
    row = session.execute(_REVOKE, {"id": str(key_id)}).first()
    if row is None:
        existing = session.get(ApiKey, key_id)
        if existing is None or existing.tenant_id != session.tenant_id:
            return RevokeResult("not_found")
        return RevokeResult("already_revoked", existing.prefix, existing.revoked_at)
    audit.record(
        session,
        actor,
        "api_key.revoked",
        resource_type="api_key",
        resource_id=key_id,
        detail={"prefix": row.prefix},
    )
    return RevokeResult("revoked", row.prefix, row.revoked_at)
