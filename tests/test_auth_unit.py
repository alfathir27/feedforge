from __future__ import annotations

import uuid

import pytest

from app.auth import (
    InvalidTokenError,
    TokenClaims,
    decode_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    issue_token,
    parse_api_key_prefix,
    verify_password,
)

SECRET = b"s3cret"


def test_password_roundtrip() -> None:
    stored = hash_password("correct horse battery staple")
    assert stored.startswith("scrypt$")
    assert verify_password("correct horse battery staple", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("x", "garbage")


def test_token_roundtrip_and_tamper() -> None:
    claims = TokenClaims(uuid.uuid4(), uuid.uuid4(), "admin", 2_000_000_000)
    token = issue_token(claims, SECRET)
    assert decode_token(token, SECRET, now=1_900_000_000) == claims

    with pytest.raises(InvalidTokenError):
        decode_token(token, b"other-secret", now=1_900_000_000)
    _, sig = token.split(".")
    forged = issue_token(
        TokenClaims(claims.user_id, uuid.uuid4(), "owner", 2_000_000_000), b"attacker"
    ).split(".")[0]
    with pytest.raises(InvalidTokenError):
        decode_token(f"{forged}.{sig}", SECRET, now=1_900_000_000)
    with pytest.raises(InvalidTokenError, match="expired"):
        decode_token(token, SECRET, now=2_000_000_000)
    with pytest.raises(InvalidTokenError):
        decode_token("not-a-token", SECRET, now=0)


def test_api_key_format() -> None:
    key = generate_api_key()
    assert key.plaintext.startswith(f"ff_{key.prefix}_")
    assert parse_api_key_prefix(key.plaintext) == key.prefix
    assert key.key_hash == hash_api_key(key.plaintext)
    assert key.plaintext not in key.key_hash
    assert parse_api_key_prefix("ff_short_x") is None
