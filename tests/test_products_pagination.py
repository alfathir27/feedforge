"""Keyset pagination of GET /products while the catalogue changes underneath."""

from __future__ import annotations

from urllib.parse import quote

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from tests.apiclient import Api, create_key
from tests.support import add_products


def walk(
    client: TestClient, headers: dict[str, str], first_page: list[str], next_url: str | None
) -> tuple[list[str], int]:
    """Follow rel=next links from an already fetched first page."""
    seen = list(first_page)
    pages = 1
    while next_url is not None:
        r = client.get(next_url, headers=headers)
        assert r.status_code == 200, r.text
        seen += [p["external_id"] for p in r.json()]
        pages += 1
        next_url = r.links.get("next", {}).get("url")
    return seen, pages


def first_page(client: TestClient, headers: dict[str, str]) -> tuple[list[str], str | None]:
    r = client.get("/products", params={"limit": 10}, headers=headers)
    assert r.status_code == 200, r.text
    ids = [p["external_id"] for p in r.json()]
    assert len(ids) == 10
    assert r.headers["x-next-cursor"] == quote(ids[-1], safe="")
    return ids, r.links["next"]["url"]


def test_three_pages_cover_25_products_exactly_once(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    add_products(app_factory, api.tenants.a, 25, "p")
    add_products(app_factory, api.tenants.b, 7, "p")  # other tenant: never paged in
    _, key = create_key(api, api.tenants.a)
    h = {"X-API-Key": key}

    page1, next_url = first_page(api.acme, h)
    seen, pages = walk(api.acme, h, page1, next_url)

    assert pages == 3
    assert len(seen) == len(set(seen)) == 25
    assert set(seen) == {f"p-{i}" for i in range(25)}


def test_rows_added_before_the_cursor_do_not_shift_later_pages(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    add_products(app_factory, api.tenants.a, 25, "p")
    _, key = create_key(api, api.tenants.a)
    h = {"X-API-Key": key}

    page1, next_url = first_page(api.acme, h)
    # 5 new rows that sort before the cursor ("a-*" < "p-*"). With OFFSET they
    # would push 5 already-seen rows onto page 2 (duplicates).
    add_products(app_factory, api.tenants.a, 5, "a")
    seen, pages = walk(api.acme, h, page1, next_url)

    assert pages == 3
    assert len(seen) == len(set(seen)) == 25
    assert set(seen) == {f"p-{i}" for i in range(25)}


def test_rows_added_after_the_cursor_appear_once(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    add_products(app_factory, api.tenants.a, 25, "p")
    _, key = create_key(api, api.tenants.a)
    h = {"X-API-Key": key}

    page1, next_url = first_page(api.acme, h)
    add_products(app_factory, api.tenants.a, 5, "z")  # sort after every "p-*"
    seen, _ = walk(api.acme, h, page1, next_url)

    assert len(seen) == len(set(seen)) == 30
    assert {s for s in seen if s.startswith("p-")} == {f"p-{i}" for i in range(25)}
    assert seen[-5:] == sorted(seen[-5:]) and set(seen[-5:]) == {f"z-{i}" for i in range(5)}


def test_tombstones_between_requests_do_not_skip_rows(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    add_products(app_factory, api.tenants.a, 25, "p")
    _, key = create_key(api, api.tenants.a)
    h = {"X-API-Key": key}

    page1, next_url = first_page(api.acme, h)
    # The worker tombstones 3 rows from page 1. OFFSET 10 would now skip 3.
    with tenant_session(app_factory, api.tenants.a) as s:
        s.execute(
            text("UPDATE product SET deleted_at = now() WHERE external_id = ANY(:ids)"),
            {"ids": page1[:3]},
        )
        s.commit()
    seen, _ = walk(api.acme, h, page1, next_url)
    assert len(seen) == len(set(seen)) == 25


def test_last_page_has_no_cursor_and_offset_is_rejected(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    add_products(app_factory, api.tenants.a, 3, "p")
    _, key = create_key(api, api.tenants.a)
    h = {"X-API-Key": key}

    r = api.acme.get("/products", params={"limit": 3}, headers=h)
    assert len(r.json()) == 3
    assert "x-next-cursor" not in r.headers and "link" not in r.headers

    r = api.acme.get("/products", params={"offset": 10}, headers=h)
    assert r.status_code == 400
    assert "after" in r.json()["detail"]
