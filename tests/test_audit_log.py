"""Audit log: grant-enforced append-only, RLS, keyset paging, GET /audit."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from app import audit
from app.db import TenantSession, tenant_session, tenant_sessionmaker
from tests.apiclient import Api, create_key, staff
from tests.conftest import Tenants

SYSTEM = audit.SYSTEM


def write_events(
    factory: sessionmaker[TenantSession], tenant: uuid.UUID, n: int, action: str = "feed.created"
) -> None:
    """n events, each in its own transaction (distinct created_at)."""
    for i in range(n):
        with tenant_session(factory, tenant) as s:
            audit.record(s, SYSTEM, action, resource_type="feed", resource_id=f"r{i}")
            s.commit()


def assert_insufficient_privilege(exc: pytest.ExceptionInfo[ProgrammingError]) -> None:
    assert getattr(exc.value.orig, "sqlstate", None) == "42501", exc.value


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_log SET action = 'feed.tampered'",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
    ],
)
def test_app_role_cannot_modify_audit_rows(
    sql: str, tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    write_events(app_factory, tenants.a, 1)
    with tenant_session(app_factory, tenants.a) as s, pytest.raises(ProgrammingError) as exc:
        s.execute(text(sql))
    assert_insufficient_privilege(exc)
    with tenant_session(app_factory, tenants.a) as s:
        assert s.execute(text("SELECT action FROM audit_log")).scalars().all() == ["feed.created"]


def test_granted_privileges_are_exactly_the_planned_ones(owner_engine: Engine) -> None:
    privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    expected = {"feedforge_app": {"SELECT", "INSERT"}, "feedforge_worker": {"INSERT"}}
    with owner_engine.connect() as conn:
        for role, allowed in expected.items():
            granted = {
                p
                for p in privileges
                if conn.execute(
                    text("SELECT has_table_privilege(:r, 'public.audit_log', :p)"),
                    {"r": role, "p": p},
                ).scalar_one()
            }
            assert granted == allowed, role


def test_worker_can_insert_but_not_read(
    tenants: Tenants, worker_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    worker_factory = tenant_sessionmaker(worker_engine)
    with tenant_session(worker_factory, tenants.a) as s:
        audit.record(s, audit.Actor("worker", "w1"), "ingest_job.failed", resource_type="job")
        s.commit()
    with tenant_session(worker_factory, tenants.a) as s, pytest.raises(ProgrammingError) as exc:
        s.execute(text("SELECT count(*) FROM audit_log"))
    assert_insufficient_privilege(exc)
    with tenant_session(app_factory, tenants.a) as s:
        row = s.execute(text("SELECT actor_kind, actor_id, action FROM audit_log")).one()
    assert tuple(row) == ("worker", "w1", "ingest_job.failed")


def test_insert_without_tenant_context_is_rejected(
    worker_engine: Engine, tenants: Tenants
) -> None:
    # Bypasses the TenantSession guard: the RLS WITH CHECK still refuses.
    with worker_engine.connect() as conn, pytest.raises(ProgrammingError) as exc:
        conn.execute(
            text(
                "INSERT INTO audit_log (tenant_id, actor_kind, action, resource_type) "
                "VALUES (:t, 'worker', 'feed.created', 'feed')"
            ),
            {"t": tenants.a},
        )
    assert_insufficient_privilege(exc)


def test_other_tenant_cannot_see_or_forge_entries(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    write_events(app_factory, tenants.a, 3)
    with tenant_session(app_factory, tenants.b) as s:
        assert s.execute(text("SELECT count(*) FROM audit_log")).scalar_one() == 0
        page, cursor = audit.list_entries(s, limit=10)
        assert (page, cursor) == ([], None)
    with tenant_session(app_factory, tenants.b) as s, pytest.raises(ProgrammingError) as exc:
        s.execute(
            text(
                "INSERT INTO audit_log (tenant_id, actor_kind, action, resource_type) "
                "VALUES (:t, 'system', 'feed.created', 'feed')"
            ),
            {"t": tenants.a},
        )
    assert_insufficient_privilege(exc)


def test_detail_refuses_secret_looking_keys(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    with tenant_session(app_factory, tenants.a) as s:
        with pytest.raises(ValueError, match="must not contain"):
            audit.record(s, SYSTEM, "api_key.created", resource_type="api_key",
                         detail={"prefix": "abc", "key": "ff_abc_secret"})
        with pytest.raises(ValueError, match="must not contain"):
            audit.record(s, SYSTEM, "feed.created", resource_type="feed",
                         detail={"nested": {"password": "x"}})


def test_paging_does_not_skip_rows_when_new_rows_arrive(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    write_events(app_factory, tenants.a, 7)
    seen: list[str | None] = []
    with tenant_session(app_factory, tenants.a) as s:
        page, cursor = audit.list_entries(s, limit=3)
    seen += [e.resource_id for e in page]
    # Rows written mid-paging are newer than the cursor: they must neither
    # shift the remaining pages (offset would) nor show up in them.
    write_events(app_factory, tenants.a, 4, action="feed.run_requested")
    while cursor is not None:
        with tenant_session(app_factory, tenants.a) as s:
            page, cursor = audit.list_entries(s, limit=3, before=cursor)
        seen += [e.resource_id for e in page]
    assert seen == [f"r{i}" for i in reversed(range(7))]


def test_paging_handles_identical_timestamps(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    # One transaction -> one now() -> five equal created_at values. A bare
    # `created_at < :before` cursor would lose rows at a page boundary.
    with tenant_session(app_factory, tenants.a) as s:
        for i in range(5):
            audit.record(s, SYSTEM, "feed.created", resource_type="feed", resource_id=f"r{i}")
        s.commit()
    seen: list[str | None] = []
    cursor = None
    while True:
        with tenant_session(app_factory, tenants.a) as s:
            page, cursor = audit.list_entries(s, limit=2, before=cursor)
        seen += [e.resource_id for e in page]
        if cursor is None:
            break
    assert sorted(seen, key=str) == [f"r{i}" for i in range(5)]
    assert len(seen) == 5


def test_action_prefix_treats_underscore_literally(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    write_events(app_factory, tenants.a, 2, action="api_key.created")
    write_events(app_factory, tenants.a, 1, action="apixkey.created")
    write_events(app_factory, tenants.a, 1, action="feed.created")
    with tenant_session(app_factory, tenants.a) as s:
        page, _ = audit.list_entries(s, limit=10, action_prefix="api_key.")
    assert [e.action for e in page] == ["api_key.created", "api_key.created"]


def test_cursor_round_trip() -> None:
    from datetime import UTC, datetime

    c = audit.AuditCursor(datetime(2026, 12, 10, 5, 0, 0, 123456, tzinfo=UTC), 42)
    assert audit.AuditCursor.decode(c.encode()) == c
    bare = audit.AuditCursor.decode("2026-12-10T05:00:00+00:00")
    assert bare.id is None
    # '+' arrives as ' ' when a client forgets to URL-encode it.
    assert audit.AuditCursor.decode("2026-12-10T05:00:00 00:00").created_at == bare.created_at
    with pytest.raises(ValueError):
        audit.AuditCursor.decode("2026-12-10T05:00:00")  # no offset


def test_get_audit_endpoint(tenant_api: Api, app_factory: sessionmaker[TenantSession]) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test", role="owner")
    write_events(app_factory, api.tenants.a, 5)
    write_events(app_factory, api.tenants.b, 2)

    first = api.acme.get("/audit", params={"limit": 3, "action_prefix": "feed."}, headers=h)
    assert first.status_code == 200, first.text
    body = first.json()
    assert [e["resource_id"] for e in body["items"]] == ["r4", "r3", "r2"]
    assert body["next_cursor"]
    second = api.acme.get(
        "/audit",
        params={"limit": 3, "action_prefix": "feed.", "before": body["next_cursor"]},
        headers=h,
    ).json()
    assert [e["resource_id"] for e in second["items"]] == ["r1", "r0"]
    assert second["next_cursor"] is None

    assert api.acme.get("/audit", params={"before": "yesterday"}, headers=h).status_code == 400


def test_get_audit_requires_owner_or_admin(tenant_api: Api) -> None:
    api = tenant_api
    member = staff(api, api.tenants.a, api.acme, "viewer@acme.test", role="member")
    assert api.acme.get("/audit", headers=member).status_code == 403
    _, key = create_key(api, api.tenants.a, role="ingest")
    assert api.acme.get("/audit", headers={"X-API-Key": key}).status_code == 403
    assert api.acme.get("/audit").status_code == 401
