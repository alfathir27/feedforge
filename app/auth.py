"""Two authentication flows, both bound to one tenant.

1. Staff: email + password on the tenant's subdomain -> signed token whose
   claims include tenant_id. The token is only valid on that tenant's host
   (checked in TenantMiddleware and again in the dependency) and only while
   the membership still exists (re-checked per request).
2. Client portal / partner ingest: API keys `ff_<prefix>_<secret>`, stored as
   SHA-256 (they are 256-bit random, so a slow KDF buys nothing), looked up by
   prefix *inside the tenant's RLS scope*, so tenant A's key presented on
   tenant B's host simply does not exist.

Passwords use scrypt from the standard library (no extra dependency).
Tokens are a minimal HMAC-SHA256 format, not JWT, to keep the surface small;
see ARCHITECTURE.md for the Supabase/JWT mapping.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.db import TenantSession
from app.models import ApiKey

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
API_KEY_PREFIX = "ff"


class InvalidTokenError(Exception):
    pass


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_b64d(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(_b64d(digest)),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, _b64d(digest))


# A real hash to verify against when the user does not exist, so that "no
# such user" and "wrong password" take the same time.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role: str
    expires_at: int


def issue_token(claims: TokenClaims, secret: bytes) -> str:
    body = json.dumps(
        {
            "sub": str(claims.user_id),
            "tid": str(claims.tenant_id),
            "role": claims.role,
            "exp": claims.expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    payload = _b64e(body)
    signature = _b64e(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{signature}"


def decode_token(token: str, secret: bytes, *, now: int) -> TokenClaims:
    try:
        payload, signature = token.split(".")
        expected = hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64d(signature)):
            raise InvalidTokenError("bad signature")
        data = json.loads(_b64d(payload))
        claims = TokenClaims(
            user_id=uuid.UUID(data["sub"]),
            tenant_id=uuid.UUID(data["tid"]),
            role=str(data["role"]),
            expires_at=int(data["exp"]),
        )
    except InvalidTokenError:
        raise
    except (ValueError, KeyError, TypeError, UnicodeError) as exc:
        raise InvalidTokenError("malformed token") from exc
    if claims.expires_at <= now:
        raise InvalidTokenError("token expired")
    return claims


@dataclass(frozen=True)
class NewApiKey:
    plaintext: str
    prefix: str
    key_hash: str


def hash_api_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def generate_api_key() -> NewApiKey:
    prefix = secrets.token_hex(6)
    plaintext = f"{API_KEY_PREFIX}_{prefix}_{secrets.token_urlsafe(32)}"
    return NewApiKey(plaintext=plaintext, prefix=prefix, key_hash=hash_api_key(plaintext))


def parse_api_key_prefix(plaintext: str) -> str | None:
    parts = plaintext.split("_", 2)
    if len(parts) != 3 or parts[0] != API_KEY_PREFIX or len(parts[1]) != 12:
        return None
    return parts[1]


def lookup_api_key(session: TenantSession, plaintext: str) -> ApiKey | None:
    prefix = parse_api_key_prefix(plaintext)
    if prefix is None:
        return None
    key = session.scalars(
        select(ApiKey).where(
            ApiKey.tenant_id == session.tenant_id,
            ApiKey.prefix == prefix,
            ApiKey.revoked_at.is_(None),
        )
    ).first()
    if key is None or not hmac.compare_digest(key.key_hash, hash_api_key(plaintext)):
        return None
    return key
