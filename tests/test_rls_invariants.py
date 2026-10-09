"""The four structural RLS tests (replacing the old 'assert the suite fails' idea).

1. catalog invariant: every tenant_id table has RLS enabled AND forced, with a
   tenant policy; the only non-tenant policies are the allow-listed worker ones
2. role attributes: the app (and worker, and owner) are not superuser/BYPASSRLS
3. negative control: with RLS disabled (in a rolled-back transaction) the same
   isolation query DOES see the other tenant, proving the assertion can fail
4. pool reuse: one pooled connection, tenant A, then B, then no tenant
"""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import sessionmaker

from app.db import (
    MissingTenantContextError,
    TenantSession,
    make_engine,
    tenant_session,
    tenant_sessionmaker,
)
from tests.conftest import APP_DSN, Tenants
from tests.support import add_products

TENANT_TABLES_SQL = """
SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
  AND EXISTS (
    SELECT 1 FROM pg_attribute a
    WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
ORDER BY c.relname
"""

ALLOWED_NON_TENANT_POLICIES = {
    ("ingest_job", "worker_queue"): ["feedforge_worker"],
    ("feed_source", "worker_schedule"): ["feedforge_worker"],
}


def test_rls_catalog_invariant(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        tables = conn.execute(text(TENANT_TABLES_SQL)).all()
        policies = conn.execute(
            text(
                "SELECT tablename, policyname, roles, cmd, qual, with_check "
                "FROM pg_policies WHERE schemaname = 'public'"
            )
        ).all()

    names = {t.relname for t in tables}
    # Sanity: the query really finds the tenant tables (an empty result would
    # make every assertion below vacuous).
    assert {"product", "feed_source", "ingest_run", "dead_letter", "membership",
            "api_key", "ingest_job", "upload"} <= names

    for table in tables:
        assert table.relrowsecurity, f"{table.relname}: RLS not enabled"
        assert table.relforcerowsecurity, f"{table.relname}: RLS not forced"
        tenant_policies = [
            p for p in policies
            if p.tablename == table.relname
            and p.cmd == "ALL"
            and list(p.roles) == ["public"]
            and "app.tenant_id" in (p.qual or "")
            and "app.tenant_id" in (p.with_check or "")
        ]
        assert tenant_policies, f"{table.relname}: no tenant_isolation policy"

    for p in policies:
        if "app.tenant_id" in (p.qual or ""):
            continue
        key = (p.tablename, p.policyname)
        assert key in ALLOWED_NON_TENANT_POLICIES, f"unexpected non-tenant policy {key}"
        assert list(p.roles) == ALLOWED_NON_TENANT_POLICIES[key]


@pytest.mark.parametrize(
    ("engine_fixture", "expected_user"),
    [
        ("app_engine", "feedforge_app"),
        ("worker_engine", "feedforge_worker"),
        ("owner_engine", "feedforge_owner"),
    ],
)
def test_app_role_attributes(
    request: pytest.FixtureRequest, engine_fixture: str, expected_user: str
) -> None:
    engine: Engine = request.getfixturevalue(engine_fixture)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT current_user AS who, rolsuper, rolbypassrls "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
    assert row.who == expected_user
    assert (row.rolsuper, row.rolbypassrls) == (False, False)


def test_isolation_assertion_detects_missing_rls(
    tenants: Tenants, owner_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    add_products(app_factory, tenants.a, 5, "a")
    add_products(app_factory, tenants.b, 3, "b")

    def visible_as_app_role(conn: object, disable_rls: bool) -> tuple[int, int]:
        from sqlalchemy import Connection

        assert isinstance(conn, Connection)
        if disable_rls:
            conn.execute(text("ALTER TABLE product NO FORCE ROW LEVEL SECURITY"))
            conn.execute(text("ALTER TABLE product DISABLE ROW LEVEL SECURITY"))
        conn.execute(text("SET LOCAL ROLE feedforge_app"))
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenants.a)}
        )
        total = conn.execute(text("SELECT count(*) FROM product")).scalar_one()
        other = conn.execute(
            text("SELECT count(*) FROM product WHERE tenant_id = :b"), {"b": tenants.b}
        ).scalar_one()
        return int(total), int(other)

    # Control: with RLS, the isolation query sees only tenant A.
    with owner_engine.connect() as conn:
        trans = conn.begin()
        try:
            assert visible_as_app_role(conn, disable_rls=False) == (5, 0)
        finally:
            trans.rollback()

    # Same query, RLS switched off inside a transaction that is rolled back:
    # the leak becomes visible, so the isolation assertion is not vacuous.
    with owner_engine.connect() as conn:
        trans = conn.begin()
        try:
            assert visible_as_app_role(conn, disable_rls=True) == (8, 3)
        finally:
            trans.rollback()

    # DDL is transactional: RLS is back.
    with owner_engine.connect() as conn:
        flags = conn.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE oid = 'public.product'::regclass"
            )
        ).one()
    assert tuple(flags) == (True, True)


def test_pool_reuse_no_leak(tenants: Tenants, app_factory: sessionmaker[TenantSession]) -> None:
    add_products(app_factory, tenants.a, 5, "a")
    add_products(app_factory, tenants.b, 3, "b")

    engine = make_engine(APP_DSN, pool_size=1, max_overflow=0)
    factory = tenant_sessionmaker(engine)
    try:
        pids = set()

        with tenant_session(factory, tenants.a) as s:
            pids.add(s.execute(text("SELECT pg_backend_pid()")).scalar_one())
            assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 5

        with tenant_session(factory, tenants.b) as s:
            pids.add(s.execute(text("SELECT pg_backend_pid()")).scalar_one())
            assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 3
            assert (
                s.execute(text("SELECT count(*) FROM product WHERE tenant_id = :a"),
                          {"a": tenants.a}).scalar_one()
                == 0
            )
            assert s.execute(text("SELECT current_setting('app.tenant_id')")).scalar_one() == str(
                tenants.b
            )

        # No tenant, app layer: refuses to run anything.
        unscoped = factory()
        try:
            with pytest.raises(MissingTenantContextError):
                unscoped.execute(text("SELECT count(*) FROM product"))
        finally:
            unscoped.close()

        # No tenant, DB layer (bypassing the Session guard on the same pooled
        # connection): the GUC is back to '' and the policy fails closed.
        with engine.connect() as conn:
            pids.add(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
            assert conn.execute(
                text("SELECT current_setting('app.tenant_id', true)")
            ).scalar_one() in ("", None)
            assert conn.execute(text("SELECT count(*) FROM product")).scalar_one() == 0

        assert len(pids) == 1, "the test must exercise a single reused connection"
    finally:
        engine.dispose()


def test_leaked_session_level_set_is_overridden(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    """Even if buggy code ran a session-level SET on a pooled connection, every
    TenantSession transaction re-scopes itself with set_config(..., true)."""
    add_products(app_factory, tenants.a, 5, "a")
    add_products(app_factory, tenants.b, 3, "b")
    engine = make_engine(APP_DSN, pool_size=1, max_overflow=0)
    factory = tenant_sessionmaker(engine)
    try:
        with engine.connect() as conn:
            conn.execute(text(f"SET app.tenant_id = '{tenants.a}'"))  # the bug
            conn.commit()
        with tenant_session(factory, tenants.b) as s:
            assert s.execute(text("SELECT count(*) FROM product")).scalar_one() == 3
    finally:
        engine.dispose()
