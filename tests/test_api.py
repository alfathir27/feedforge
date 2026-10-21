"""End-to-end through FastAPI: admin bootstrap, both auth flows, tenant binding,
feeds, uploads. Real database, real middleware, real SECURITY DEFINER lookups."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import TenantSession
from app.main import create_app
from tests.conftest import Tenants
from tests.support import add_products

ADMIN = {"X-Admin-Token": "test-admin-token"}
PASSWORD = "a-long-enough-password"


@dataclass
class Api:
    apex: TestClient
    acme: TestClient
    globex: TestClient
    tenants: Tenants


@pytest.fixture
def api(
    tenants: Tenants, test_settings: Settings, app_factory: sessionmaker[TenantSession]
) -> Iterator[Api]:
    app = create_app(test_settings)
    add_products(app_factory, tenants.a, 5, "a")
    add_products(app_factory, tenants.b, 3, "b")
    with (
        TestClient(app, base_url="http://feedforge.test") as apex,
        TestClient(app, base_url="http://acme.feedforge.test") as acme,
        TestClient(app, base_url="http://globex.feedforge.test") as globex,
    ):
        yield Api(apex, acme, globex, tenants)


def add_member(api: Api, tenant: object, email: str, role: str = "admin") -> None:
    r = api.apex.post(
        f"/admin/tenants/{tenant}/members",
        json={"email": email, "password": PASSWORD, "role": role},
        headers=ADMIN,
    )
    assert r.status_code == 201, r.text


def login(client: TestClient, email: str, password: str = PASSWORD) -> str:
    r = client.post("/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    token: str = r.json()["access_token"]
    return token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_admin_requires_token_and_apex_host(api: Api) -> None:
    body = {"slug": "initech", "name": "Initech"}
    assert api.apex.post("/admin/tenants", json=body).status_code == 401
    assert api.acme.post("/admin/tenants", json=body, headers=ADMIN).status_code == 404
    created = api.apex.post("/admin/tenants", json=body, headers=ADMIN)
    assert created.status_code == 201
    assert api.apex.post("/admin/tenants", json=body, headers=ADMIN).status_code == 409
    reserved = {"slug": "www", "name": "nope"}
    assert api.apex.post("/admin/tenants", json=reserved, headers=ADMIN).status_code == 422


def test_login_and_list_own_products(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    token = login(api.acme, "OPS@acme.test")
    r = api.acme.get("/products", headers=bearer(token))
    assert r.status_code == 200
    assert sorted(p["external_id"] for p in r.json()) == [f"a-{i}" for i in range(5)]
    assert api.acme.get("/products/b-0", headers=bearer(token)).status_code == 404


def test_token_from_tenant_a_is_rejected_on_tenant_b(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    token = login(api.acme, "ops@acme.test")
    r = api.globex.get("/products", headers=bearer(token))
    assert r.status_code == 403
    assert "different tenant" in r.json()["detail"]


def test_member_of_a_cannot_log_in_on_b(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    r = api.globex.post("/auth/login", json={"email": "ops@acme.test", "password": PASSWORD})
    assert r.status_code == 401


def test_wrong_password_and_unknown_user_look_the_same(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    wrong = api.acme.post("/auth/login", json={"email": "ops@acme.test", "password": "nope"})
    unknown = api.acme.post("/auth/login", json={"email": "who@acme.test", "password": "nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_removed_membership_invalidates_token(api: Api, test_settings: Settings) -> None:
    from sqlalchemy import text

    from app.db import make_engine, tenant_session, tenant_sessionmaker

    add_member(api, api.tenants.a, "ops@acme.test")
    token = login(api.acme, "ops@acme.test")
    engine = make_engine(test_settings.app_dsn)
    try:
        with tenant_session(tenant_sessionmaker(engine), api.tenants.a) as s:
            s.execute(text("DELETE FROM membership"))
            s.commit()
    finally:
        engine.dispose()
    assert api.acme.get("/products", headers=bearer(token)).status_code == 401


def test_api_key_is_bound_to_its_tenant(api: Api) -> None:
    r = api.apex.post(
        f"/admin/tenants/{api.tenants.a}/api-keys",
        json={"name": "partner", "role": "ingest"},
        headers=ADMIN,
    )
    assert r.status_code == 201
    key = r.json()["key"]
    assert api.acme.get("/products", headers={"X-API-Key": key}).status_code == 200
    assert api.globex.get("/products", headers={"X-API-Key": key}).status_code == 401
    assert api.acme.get("/products", headers={"X-API-Key": key + "x"}).status_code == 401


def test_unauthenticated_and_unknown_hosts(api: Api) -> None:
    assert api.acme.get("/products").status_code == 401
    assert api.apex.get("/products").status_code == 404  # no tenant on the apex
    with TestClient(api.apex.app, base_url="http://initech.feedforge.test") as c:
        assert c.get("/products").status_code == 404
    with TestClient(api.apex.app, base_url="http://evil.example") as c:
        assert c.get("/healthz").status_code == 400


def test_feed_create_blocks_ssrf_and_enqueues_once(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    h = bearer(login(api.acme, "ops@acme.test"))
    bad = {"name": "meta", "kind": "json", "url": "http://169.254.169.254/latest/meta-data"}
    assert api.acme.post("/feeds", json=bad, headers=h).status_code == 422

    good = {
        "name": "main",
        "kind": "csv",
        "url": "https://feeds.example.com/acme.csv",
        "field_map": {"external_id": "sku"},
        "options": {"delimiter": ";", "encoding": "cp1252"},
    }
    created = api.acme.post("/feeds", json=good, headers=h)
    assert created.status_code == 201, created.text
    feed_id = created.json()["id"]

    first = api.acme.post(f"/feeds/{feed_id}/run", headers=h)
    second = api.acme.post(f"/feeds/{feed_id}/run", headers=h)
    assert first.status_code == second.status_code == 202
    assert first.json()["queued"] is True
    assert second.json()["queued"] is False

    # Tenant B cannot see or trigger A's feed.
    add_member(api, api.tenants.b, "ops@globex.test")
    hb = bearer(login(api.globex, "ops@globex.test"))
    assert api.globex.get("/feeds", headers=hb).json() == []
    assert api.globex.post(f"/feeds/{feed_id}/run", headers=hb).status_code == 404


def test_member_role_cannot_manage_feeds(api: Api) -> None:
    add_member(api, api.tenants.a, "viewer@acme.test", role="member")
    h = bearer(login(api.acme, "viewer@acme.test"))
    assert api.acme.get("/feeds", headers=h).status_code == 403


def test_presigned_upload_ticket(api: Api) -> None:
    add_member(api, api.tenants.a, "ops@acme.test")
    h = bearer(login(api.acme, "ops@acme.test"))
    body = {"filename": "launch video.mp4", "content_type": "video/mp4",
            "size_bytes": 200 * 1024 * 1024}
    r = api.acme.post("/uploads", json=body, headers=h)
    assert r.status_code == 201, r.text
    ticket = r.json()
    assert ticket["object_key"].startswith(f"tenants/{api.tenants.a}/uploads/")
    assert len(ticket["parts"]) == 4
    assert all("signature=" in p["url"] for p in ticket["parts"])

    done = api.acme.post(f"/uploads/{ticket['upload_id']}/complete", headers=h)
    assert done.status_code == 200 and done.json()["status"] == "completed"
    again = api.acme.post(f"/uploads/{ticket['upload_id']}/complete", headers=h)
    assert again.status_code == 409

    wrong_type = {**body, "content_type": "application/x-msdownload"}
    assert api.acme.post("/uploads", json=wrong_type, headers=h).status_code == 415
    too_big = {**body, "size_bytes": 6 * 1024**3}
    assert api.acme.post("/uploads", json=too_big, headers=h).status_code == 413


def test_request_id_is_echoed(api: Api) -> None:
    r = api.apex.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert r.status_code == 200
    assert r.headers["x-request-id"] == "abc-123"
