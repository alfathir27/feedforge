"""Tenant isolation through the app role. Tenant A has 5 products, B has 3."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from app.models import FeedSource, IngestRun
from tests.conftest import Tenants
from tests.support import add_products, count, create_feed


@pytest.fixture
def seeded(tenants: Tenants, app_factory: sessionmaker[TenantSession]) -> Tenants:
    add_products(app_factory, tenants.a, 5, "a")
    add_products(app_factory, tenants.b, 3, "b")
    return tenants


def test_each_tenant_sees_only_its_rows(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    assert count(app_factory, seeded.a, "SELECT count(*) FROM product") == 5
    assert count(app_factory, seeded.b, "SELECT count(*) FROM product") == 3


def test_explicit_filter_on_other_tenant_returns_nothing(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    sql = "SELECT count(*) FROM product WHERE tenant_id = :other"
    assert count(app_factory, seeded.a, sql, other=seeded.b) == 0


def test_cannot_update_or_delete_other_tenant_rows(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, seeded.a) as s:
        updated = s.execute(
            text("UPDATE product SET title = 'pwned' WHERE tenant_id = :b"), {"b": seeded.b}
        )
        deleted = s.execute(text("DELETE FROM product WHERE tenant_id = :b"), {"b": seeded.b})
        assert updated.rowcount == 0  # type: ignore[attr-defined]
        assert deleted.rowcount == 0  # type: ignore[attr-defined]
        s.commit()
    assert count(app_factory, seeded.b, "SELECT count(*) FROM product WHERE title <> 'pwned'") == 3


def test_cannot_insert_row_for_other_tenant(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, seeded.a) as s, pytest.raises(ProgrammingError) as err:
        s.execute(
            text(
                "INSERT INTO product (tenant_id, external_id, title, price_cents, currency, "
                "in_stock, content_hash) VALUES (:b, 'x', 'x', 1, 'USD', true, 'h')"
            ),
            {"b": seeded.b},
        )
    assert err.value.orig is not None
    assert getattr(err.value.orig, "sqlstate", None) == "42501"  # RLS WITH CHECK violation
    assert "row-level security" in str(err.value.orig)


def test_cannot_move_own_row_to_other_tenant(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, seeded.a) as s, pytest.raises(ProgrammingError):
        s.execute(text("UPDATE product SET tenant_id = :b"), {"b": seeded.b})


def test_tenant_scope_survives_commit_mid_request(
    seeded: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, seeded.a) as s:
        assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 5
        s.commit()  # ends the transaction; the next statement autobegins a new one
        assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 5
        assert s.execute(text("SELECT current_setting('app.tenant_id')")).scalar_one() == str(
            seeded.a
        )
        s.rollback()
        assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 5


def test_other_tenants_feed_is_invisible_by_primary_key(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed_b = create_feed(app_factory, tenants.b)
    with tenant_session(app_factory, tenants.a) as s:
        assert s.get(FeedSource, feed_b) is None


def test_composite_fk_blocks_cross_tenant_reference(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    """FK checks are not subject to RLS. With a plain FK on feed_source_id,
    tenant A could attach an ingest_run to tenant B's feed. The composite
    (tenant_id, feed_source_id) FK makes that a 23503."""
    feed_b = create_feed(app_factory, tenants.b)
    with tenant_session(app_factory, tenants.a) as s, pytest.raises(IntegrityError) as err:
        s.add(
            IngestRun(
                id=uuid.uuid4(),
                tenant_id=tenants.a,
                feed_source_id=feed_b,
                status="running",
                started_at=s.execute(text("SELECT now()")).scalar_one(),
            )
        )
        s.flush()
    assert getattr(err.value.orig, "sqlstate", None) == "23503"


def test_app_role_cannot_read_tenant_or_user_tables(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    for table in ("tenant", "app_user"):
        with tenant_session(app_factory, tenants.a) as s, pytest.raises(ProgrammingError) as err:
            s.execute(text(f"SELECT count(*) FROM {table}"))
        assert getattr(err.value.orig, "sqlstate", None) == "42501"


def test_resolve_tenant_is_the_only_way_in(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, tenants.a) as s:
        assert s.execute(text("SELECT resolve_tenant('GLOBEX')")).scalar_one() == tenants.b
        assert s.execute(text("SELECT resolve_tenant('nope')")).scalar_one() is None
