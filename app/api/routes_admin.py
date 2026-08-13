"""Platform admin: create tenants, members, API keys.

Runs on a *separate* engine (the owner role), never the app connection, and
only on the apex/admin host (no tenant). Tenant-scoped inserts still go
through a TenantSession, because FORCE RLS applies to the owner as well.
Production would use a dedicated, narrower admin role and real operator
authentication (SSO), not a static token.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import audit
from app.auth import hash_password
from app.db import TenantSession, tenant_session
from app.deps import SettingsDep
from app.repo import api_keys
from app.schemas import (
    ApiKeyCreate,
    ApiKeyOut,
    ApiKeyRevokedOut,
    MemberCreate,
    MemberOut,
    TenantCreate,
    TenantOut,
)
from app.tenancy import RESERVED_SLUGS, SLUG_RE


def require_admin(
    request: Request,
    settings: SettingsDep,
    x_admin_token: Annotated[str | None, Header()] = None,
) -> None:
    if getattr(request.state, "tenant_id", None) is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    expected = settings.admin_token.get_secret_value().encode()
    if not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "admin token required")


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _engine(request: Request) -> Engine:
    engine: Engine = request.app.state.admin_engine
    return engine


def _factory(request: Request) -> sessionmaker[TenantSession]:
    factory: sessionmaker[TenantSession] = request.app.state.admin_factory
    return factory


def _tenant_exists(engine: Engine, tenant_id: uuid.UUID) -> bool:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT 1 FROM tenant WHERE id = :id"), {"id": tenant_id}
        ).first()
    return row is not None


@router.post("/tenants", status_code=status.HTTP_201_CREATED, response_model=TenantOut)
def create_tenant(body: TenantCreate, request: Request) -> TenantOut:
    slug = body.slug.strip().lower()
    if not SLUG_RE.fullmatch(slug) or slug in RESERVED_SLUGS:
        raise HTTPException(422, "invalid or reserved slug")
    try:
        with _engine(request).begin() as conn:
            tenant_id = conn.execute(
                text("INSERT INTO tenant (slug, name) VALUES (:slug, :name) RETURNING id"),
                {"slug": slug, "name": body.name},
            ).scalar_one()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "slug already taken") from exc
    return TenantOut(id=tenant_id, slug=slug, name=body.name)


@router.post(
    "/tenants/{tenant_id}/members", status_code=status.HTTP_201_CREATED, response_model=MemberOut
)
def add_member(tenant_id: uuid.UUID, body: MemberCreate, request: Request) -> MemberOut:
    engine = _engine(request)
    if not _tenant_exists(engine, tenant_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
    with engine.begin() as conn:
        # An existing user keeps their password; they are only added to the tenant.
        user_id = conn.execute(
            text(
                """
                INSERT INTO app_user (email, password_hash) VALUES (:email, :hash)
                ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email
                RETURNING id
                """
            ),
            {"email": body.email, "hash": hash_password(body.password)},
        ).scalar_one()
    with tenant_session(_factory(request), tenant_id) as session:
        session.execute(
            text(
                """
                INSERT INTO membership (tenant_id, user_id, role)
                VALUES (CAST(:tenant_id AS uuid), CAST(:user_id AS uuid), :role)
                ON CONFLICT (tenant_id, user_id) DO UPDATE SET role = EXCLUDED.role
                """
            ),
            {"tenant_id": str(tenant_id), "user_id": str(user_id), "role": body.role},
        )
        session.commit()
    return MemberOut(user_id=user_id, tenant_id=tenant_id, role=body.role)


@router.post(
    "/tenants/{tenant_id}/api-keys", status_code=status.HTTP_201_CREATED, response_model=ApiKeyOut
)
def create_api_key(tenant_id: uuid.UUID, body: ApiKeyCreate, request: Request) -> ApiKeyOut:
    if not _tenant_exists(_engine(request), tenant_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
    with tenant_session(_factory(request), tenant_id) as session:
        created = api_keys.create_api_key(
            session, name=body.name, role=body.role, actor=audit.SYSTEM
        )
        session.commit()
    return ApiKeyOut(id=created.id, prefix=created.prefix, key=created.plaintext)


@router.post(
    "/tenants/{tenant_id}/api-keys/{key_id}/revoke", response_model=ApiKeyRevokedOut
)
def revoke_api_key(
    tenant_id: uuid.UUID, key_id: uuid.UUID, request: Request
) -> ApiKeyRevokedOut:
    if not _tenant_exists(_engine(request), tenant_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant not found")
    with tenant_session(_factory(request), tenant_id) as session:
        result = api_keys.revoke_api_key(session, key_id, actor=audit.SYSTEM)
        session.commit()
    if result.status == "not_found":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "api key not found")
    if result.status == "already_revoked" or result.prefix is None or result.revoked_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "api key already revoked")
    return ApiKeyRevokedOut(id=key_id, prefix=result.prefix, revoked_at=result.revoked_at)
