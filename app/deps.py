"""FastAPI dependencies: tenant, tenant-scoped session, principal, roles."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import sessionmaker

from app import ratelimit
from app.audit import Actor
from app.auth import InvalidTokenError, decode_token, lookup_api_key
from app.config import Settings
from app.db import TenantSession, tenant_session
from app.models import Membership


@dataclass(frozen=True)
class Principal:
    kind: Literal["user", "api_key"]
    tenant_id: uuid.UUID
    subject_id: uuid.UUID
    role: str
    rate_limit_per_minute: int | None = None  # API keys only

    @property
    def actor(self) -> Actor:
        return Actor(self.kind, str(self.subject_id))


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_tenant_id(request: Request) -> uuid.UUID:
    tenant_id = getattr(request.state, "tenant_id", None)
    if not isinstance(tenant_id, uuid.UUID):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this endpoint needs a tenant host")
    return tenant_id


TenantIdDep = Annotated[uuid.UUID, Depends(get_tenant_id)]


def get_session(request: Request, tenant_id: TenantIdDep) -> Iterator[TenantSession]:
    factory: sessionmaker[TenantSession] = request.app.state.session_factory
    with tenant_session(factory, tenant_id) as session:
        yield session


SessionDep = Annotated[TenantSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

_UNAUTHORIZED = HTTPException(
    status.HTTP_401_UNAUTHORIZED, "not authenticated", headers={"WWW-Authenticate": "Bearer"}
)


def get_principal(
    request: Request, session: SessionDep, tenant_id: TenantIdDep, settings: SettingsDep
) -> Principal:
    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _UNAUTHORIZED
        try:
            claims = decode_token(
                token.strip(), settings.secret_key.get_secret_value().encode(), now=int(time.time())
            )
        except InvalidTokenError:
            raise _UNAUTHORIZED from None
        if claims.tenant_id != tenant_id:  # also enforced in TenantMiddleware
            raise HTTPException(status.HTTP_403_FORBIDDEN, "token is bound to a different tenant")
        membership = session.get(Membership, (tenant_id, claims.user_id))
        if membership is None:  # membership revoked since the token was issued
            raise _UNAUTHORIZED
        return Principal("user", tenant_id, claims.user_id, membership.role)

    api_key = request.headers.get("x-api-key")
    if api_key:
        key = lookup_api_key(session, api_key)
        if key is None:
            raise _UNAUTHORIZED
        return Principal("api_key", tenant_id, key.id, key.role, key.rate_limit_per_minute)

    raise _UNAUTHORIZED


def enforce_rate_limit(
    request: Request, session: SessionDep, principal: Annotated[Principal, Depends(get_principal)]
) -> Principal:
    """Token bucket per API key. Staff (bearer token) requests are not limited.

    The token is taken and committed *before* the endpoint runs, so an
    endpoint that fails and rolls back does not refund it. At this point the
    request session holds only the principal lookup's reads.
    """
    if principal.kind != "api_key" or principal.rate_limit_per_minute is None:
        return principal
    clock: Callable[[], datetime | None] = getattr(
        request.app.state, "rate_limit_now", lambda: None
    )
    decision = ratelimit.take(
        session,
        f"api_key:{principal.subject_id}",
        principal.rate_limit_per_minute,
        now=clock(),
    )
    session.commit()
    if not decision.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate limit exceeded",
            headers={"Retry-After": str(decision.retry_after)},
        )
    return principal


PrincipalDep = Annotated[Principal, Depends(enforce_rate_limit)]


def require_roles(*roles: str) -> Callable[[Principal], Principal]:
    allowed = frozenset(roles)

    def check(principal: PrincipalDep) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "insufficient role")
        return principal

    return check
