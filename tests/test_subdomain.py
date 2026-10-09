"""Host parsing and the tenant middleware (no database: fake resolver)."""

from __future__ import annotations

import time
import uuid

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.auth import TokenClaims, issue_token
from app.tenancy import HostRejectedError, TenantMiddleware, normalize_host, parse_tenant_slug

BASE = ("feedforge.test",)
ACME = uuid.uuid4()
GLOBEX = uuid.uuid4()
SECRET = b"test-secret"


@pytest.mark.parametrize(
    ("host", "slug"),
    [
        ("acme.feedforge.test", "acme"),
        ("ACME.FeedForge.Test", "acme"),
        ("acme.feedforge.test:8443", "acme"),
        ("acme.feedforge.test.", "acme"),
        ("feedforge.test", None),
        ("www.feedforge.test", None),
        ("admin.feedforge.test", None),
        ("api.feedforge.test", None),
    ],
)
def test_parse_tenant_slug(host: str, slug: str | None) -> None:
    assert parse_tenant_slug(host, BASE) == slug


@pytest.mark.parametrize(
    "host",
    [
        "",
        "evil.example",
        "feedforge.test.evil.example",
        "acmefeedforge.test",
        "a.b.feedforge.test",
        "-acme.feedforge.test",
        "acme_.feedforge.test",
        "[::1]:80",
        "acme.feedforge.test:http",
        "xn--caf-dma.feedforge.test.é",
        "acme..feedforge.test",
    ],
)
def test_parse_tenant_slug_rejects(host: str) -> None:
    with pytest.raises(HostRejectedError):
        parse_tenant_slug(host, BASE)


def test_normalize_host() -> None:
    assert normalize_host(" Acme.FeedForge.Test:443 ") == "acme.feedforge.test"


async def echo(request: Request) -> JSONResponse:
    tenant = request.state.tenant_id
    return JSONResponse({"tenant_id": str(tenant) if tenant else None})


def make_client(host: str, *, trusted: tuple[str, ...] = ()) -> TestClient:
    inner = Starlette(routes=[Route("/", echo)])
    app = TenantMiddleware(
        inner,
        resolver={"acme": ACME, "globex": GLOBEX}.get,
        base_domains=BASE,
        trusted_proxies=trusted,
        token_secret=SECRET,
    )
    return TestClient(app, base_url=f"http://{host}")


def test_tenant_host_resolves() -> None:
    assert make_client("acme.feedforge.test").get("/").json() == {"tenant_id": str(ACME)}


def test_apex_has_no_tenant() -> None:
    assert make_client("feedforge.test").get("/").json() == {"tenant_id": None}


def test_unknown_tenant_is_404_and_unknown_domain_400() -> None:
    assert make_client("initech.feedforge.test").get("/").status_code == 404
    assert make_client("evil.example").get("/").status_code == 400


def test_forwarded_host_ignored_from_untrusted_peer() -> None:
    client = make_client("acme.feedforge.test")
    response = client.get("/", headers={"X-Forwarded-Host": "globex.feedforge.test"})
    assert response.json() == {"tenant_id": str(ACME)}


def test_forwarded_host_honoured_from_trusted_proxy() -> None:
    # Starlette's TestClient reports its peer address as "testclient".
    client = make_client("internal-lb", trusted=("testclient",))
    response = client.get("/", headers={"X-Forwarded-Host": "globex.feedforge.test, x"})
    assert response.json() == {"tenant_id": str(GLOBEX)}


def _token(tenant: uuid.UUID) -> str:
    claims = TokenClaims(uuid.uuid4(), tenant, "member", int(time.time()) + 60)
    return issue_token(claims, SECRET)


def test_token_for_other_tenant_is_rejected_by_middleware() -> None:
    client = make_client("globex.feedforge.test")
    response = client.get("/", headers={"Authorization": f"Bearer {_token(ACME)}"})
    assert response.status_code == 403
    assert "different tenant" in response.json()["detail"]


def test_token_for_same_tenant_passes_middleware() -> None:
    client = make_client("acme.feedforge.test")
    response = client.get("/", headers={"Authorization": f"Bearer {_token(ACME)}"})
    assert response.status_code == 200


def test_tenant_token_on_apex_is_rejected() -> None:
    client = make_client("feedforge.test")
    response = client.get("/", headers={"Authorization": f"Bearer {_token(ACME)}"})
    assert response.status_code == 403
