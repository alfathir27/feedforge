"""HTTP helpers for the API tests (the `tenant_api` fixture in conftest).

tests/test_api.py keeps its own copies; this module only adds to them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import Tenants

ADMIN = {"X-Admin-Token": "test-admin-token"}
PASSWORD = "a-long-enough-password"


@dataclass
class Api:
    app: FastAPI
    apex: TestClient
    acme: TestClient
    globex: TestClient
    tenants: Tenants


@contextmanager
def open_api(app: FastAPI, tenants: Tenants) -> Iterator[Api]:
    with (
        TestClient(app, base_url="http://feedforge.test") as apex,
        TestClient(app, base_url="http://acme.feedforge.test") as acme,
        TestClient(app, base_url="http://globex.feedforge.test") as globex,
    ):
        yield Api(app, apex, acme, globex, tenants)


def add_member(api: Api, tenant: uuid.UUID, email: str, role: str = "admin") -> None:
    r = api.apex.post(
        f"/admin/tenants/{tenant}/members",
        json={"email": email, "password": PASSWORD, "role": role},
        headers=ADMIN,
    )
    assert r.status_code == 201, r.text


def login(client: TestClient, email: str) -> dict[str, str]:
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def staff(
    api: Api, tenant: uuid.UUID, client: TestClient, email: str, role: str = "admin"
) -> dict[str, str]:
    add_member(api, tenant, email, role)
    return login(client, email)


def create_key(api: Api, tenant: uuid.UUID, role: str = "ingest") -> tuple[str, str]:
    """Returns (key id, plaintext key)."""
    r = api.apex.post(
        f"/admin/tenants/{tenant}/api-keys", json={"name": "k", "role": role}, headers=ADMIN
    )
    assert r.status_code == 201, r.text
    body = r.json()
    return body["id"], body["key"]
