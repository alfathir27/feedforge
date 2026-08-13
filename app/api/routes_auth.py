"""Staff login on a tenant subdomain."""

from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import text

from app.auth import DUMMY_PASSWORD_HASH, TokenClaims, issue_token, verify_password
from app.deps import SessionDep, SettingsDep, TenantIdDep
from app.schemas import LoginIn, TokenOut

router = APIRouter(prefix="/auth", tags=["auth"])

# auth_lookup is SECURITY DEFINER (the app role cannot read app_user) and
# only returns a row if the user is a member of the *current* tenant.
_LOOKUP = text("SELECT user_id, password_hash, member_role FROM auth_lookup(:email)")


@router.post("/login", response_model=TokenOut)
def login(
    body: LoginIn, session: SessionDep, tenant_id: TenantIdDep, settings: SettingsDep
) -> TokenOut:
    row = session.execute(_LOOKUP, {"email": body.email.strip().lower()}).first()
    session.rollback()
    stored = row[1] if row is not None else DUMMY_PASSWORD_HASH
    password_ok = verify_password(body.password, stored)
    if row is None or not password_ok:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")
    claims = TokenClaims(
        user_id=row[0],
        tenant_id=tenant_id,
        role=row[2],
        expires_at=int(time.time()) + settings.token_ttl_seconds,
    )
    token = issue_token(claims, settings.secret_key.get_secret_value().encode())
    return TokenOut(access_token=token, expires_in=settings.token_ttl_seconds)
