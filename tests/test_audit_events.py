"""Audit events written by the API: feed created/run, API key created/revoked."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from tests.apiclient import ADMIN, Api, create_key, staff

FEED = {
    "name": "main",
    "kind": "json",
    "url": "https://feeds.example.com/acme.json?token=partner-secret",
}


def audit_rows(factory: sessionmaker[TenantSession], tenant: uuid.UUID) -> list[Any]:
    """(action, actor_kind, actor_id, resource_type, resource_id, detail), oldest first."""
    with tenant_session(factory, tenant) as s:
        rows = s.execute(
            text(
                "SELECT action, actor_kind, actor_id, resource_type, resource_id, detail "
                "FROM audit_log ORDER BY created_at, id"
            )
        ).all()
    return [tuple(r) for r in rows]


def test_feed_create_and_run_are_audited(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    created = api.acme.post("/feeds", json=FEED, headers=h)
    assert created.status_code == 201, created.text
    feed_id = created.json()["id"]
    assert api.acme.post(f"/feeds/{feed_id}/run", headers=h).json()["queued"] is True
    second = api.acme.post(f"/feeds/{feed_id}/run", headers=h).json()
    assert second["queued"] is False and second["job_id"] is not None

    rows = audit_rows(app_factory, api.tenants.a)
    assert [r[0] for r in rows] == ["feed.created", "feed.run_requested", "feed.run_requested"]
    action, actor_kind, actor_id, resource_type, resource_id, detail = rows[0]
    assert (action, actor_kind, resource_type, resource_id) == (
        "feed.created",
        "user",
        "feed",
        feed_id,
    )
    uuid.UUID(str(actor_id))
    assert detail == {"name": "main", "kind": "json", "full_feed": True}
    assert "partner-secret" not in json.dumps([r[5] for r in rows])
    assert [r[5]["queued"] for r in rows[1:]] == [True, False]
    assert audit_rows(app_factory, api.tenants.b) == []


def test_rejected_request_writes_no_audit_row(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    bad = {**FEED, "url": "http://169.254.169.254/latest/meta-data"}
    assert api.acme.post("/feeds", json=bad, headers=h).status_code == 422
    assert audit_rows(app_factory, api.tenants.a) == []


def test_api_key_principal_is_the_actor(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    key_id, key = create_key(api, api.tenants.a, role="ingest")
    assert api.acme.post("/feeds", json=FEED, headers={"X-API-Key": key}).status_code == 201
    rows = audit_rows(app_factory, api.tenants.a)
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("api_key.created", "system", None),
        ("feed.created", "api_key", key_id),
    ]


def test_api_key_create_and_revoke_are_audited_without_the_secret(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    key_id, key = create_key(api, api.tenants.a, role="portal")
    headers = {"X-API-Key": key}
    assert api.acme.get("/products", headers=headers).status_code == 200

    url = f"/admin/tenants/{api.tenants.a}/api-keys/{key_id}/revoke"
    revoked = api.apex.post(url, headers=ADMIN)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None
    assert "key" not in revoked.json()
    assert api.acme.get("/products", headers=headers).status_code == 401
    assert api.apex.post(url, headers=ADMIN).status_code == 409

    rows = audit_rows(app_factory, api.tenants.a)
    assert [(r[0], r[1], r[4]) for r in rows] == [
        ("api_key.created", "system", key_id),
        ("api_key.revoked", "system", key_id),
    ]
    prefix = key.split("_")[1]
    assert rows[0][5] == {"prefix": prefix, "role": "portal", "name": "k"}
    assert key not in json.dumps([r[5] for r in rows])
    assert key.split("_", 2)[2] not in json.dumps([r[5] for r in rows])


def test_revoke_is_tenant_scoped(tenant_api: Api) -> None:
    api = tenant_api
    key_id, key = create_key(api, api.tenants.a)
    wrong_tenant = f"/admin/tenants/{api.tenants.b}/api-keys/{key_id}/revoke"
    assert api.apex.post(wrong_tenant, headers=ADMIN).status_code == 404
    unknown = f"/admin/tenants/{api.tenants.a}/api-keys/{uuid.uuid4()}/revoke"
    assert api.apex.post(unknown, headers=ADMIN).status_code == 404
    assert api.acme.get("/products", headers={"X-API-Key": key}).status_code == 200
