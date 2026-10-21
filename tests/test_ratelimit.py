"""Per-API-key token bucket in Postgres, with an injected clock (no sleeping)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app import ratelimit
from app.db import TenantSession, tenant_session
from tests.apiclient import Api, create_key, staff
from tests.conftest import Tenants


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(tenant_api: Api) -> Clock:
    c = Clock()
    tenant_api.app.state.rate_limit_now = c
    return c


def hit(api: Api, key: str, n: int) -> list[int]:
    return [api.acme.get("/products", headers={"X-API-Key": key}).status_code for _ in range(n)]


def test_61st_request_in_a_minute_is_429_with_retry_after(tenant_api: Api, clock: Clock) -> None:
    api = tenant_api
    _, key = create_key(api, api.tenants.a, role="portal")
    assert hit(api, key, 60) == [200] * 60
    r = api.acme.get("/products", headers={"X-API-Key": key})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "1"  # 60/min refills one token per second


def test_tokens_refill_as_time_moves_on(tenant_api: Api, clock: Clock) -> None:
    api = tenant_api
    _, key = create_key(api, api.tenants.a, role="portal")
    assert hit(api, key, 61)[-1] == 429
    # Denied requests must not drain the bucket further.
    assert hit(api, key, 5) == [429] * 5
    clock.advance(1)
    assert hit(api, key, 2) == [200, 429]
    clock.advance(60)
    codes = hit(api, key, 61)
    assert codes[:60] == [200] * 60 and codes[60] == 429  # capped at capacity, not 61+


def test_each_key_has_its_own_bucket(tenant_api: Api, clock: Clock) -> None:
    api = tenant_api
    _, first = create_key(api, api.tenants.a, role="portal")
    _, second = create_key(api, api.tenants.a, role="portal")
    assert hit(api, first, 61)[-1] == 429
    assert hit(api, second, 3) == [200, 200, 200]


def test_per_key_limit_column_is_used(
    tenant_api: Api, clock: Clock, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    key_id, key = create_key(api, api.tenants.a, role="portal")
    with tenant_session(app_factory, api.tenants.a) as s:
        s.execute(
            text("UPDATE api_key SET rate_limit_per_minute = 5 WHERE id = CAST(:id AS uuid)"),
            {"id": key_id},
        )
        s.commit()
    assert hit(api, key, 6) == [200, 200, 200, 200, 200, 429]
    r = api.acme.get("/products", headers={"X-API-Key": key})
    assert r.headers["retry-after"] == "12"  # 5/min -> one token every 12 s


def test_logged_in_staff_are_not_rate_limited(tenant_api: Api, clock: Clock) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    codes = [api.acme.get("/products", headers=h).status_code for _ in range(70)]
    assert codes == [200] * 70


def test_buckets_are_tenant_isolated(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    with tenant_session(app_factory, tenants.a) as s:
        for _ in range(3):
            assert ratelimit.take(s, "api_key:shared-name", 3, now=now).allowed
        s.commit()
    with tenant_session(app_factory, tenants.b) as s:
        # Same bucket_key in another tenant: a different (full) bucket.
        decision = ratelimit.take(s, "api_key:shared-name", 3, now=now)
        assert decision.allowed and decision.remaining == 2
        s.commit()
        assert s.execute(text("SELECT count(*) FROM rate_limit")).scalar_one() == 1
    with tenant_session(app_factory, tenants.a) as s:
        assert not ratelimit.take(s, "api_key:shared-name", 3, now=now).allowed


def test_app_role_cannot_delete_buckets(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    from sqlalchemy.exc import ProgrammingError

    with tenant_session(app_factory, tenants.a) as s, pytest.raises(ProgrammingError) as exc:
        s.execute(text("DELETE FROM rate_limit"))
    assert getattr(exc.value.orig, "sqlstate", None) == "42501"
