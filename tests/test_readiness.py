"""/healthz is liveness without I/O; /readyz checks the DB, migrations, pool."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import ProgrammingError

from app.config import Settings
from app.health import expected_heads
from app.main import create_app
from tests.apiclient import Api

# Nothing listens on port 1; connecting fails immediately. The shared test
# cluster is never stopped.
DEAD_DSN = "postgresql+psycopg://feedforge_app:feedforge_app_dev@127.0.0.1:1/feedforge_test_v2"


def test_expected_head_is_the_latest_migration() -> None:
    assert expected_heads() == frozenset({"0005"})


def test_readyz_ok_reports_pool_and_head(tenant_api: Api) -> None:
    r = tenant_api.apex.get("/readyz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert body["database"] == "ok" and body["migrations"] == "ok"
    assert body["current_heads"] == body["expected_heads"] == ["0005"]
    pool = body["pool"]
    assert pool["size"] == 2  # test_settings.pool_size
    assert pool["checked_out"] == 0  # the readiness connection was returned
    assert isinstance(pool["status"], str)


def test_readyz_503_when_database_unreachable(test_settings: Settings) -> None:
    app = create_app(test_settings.model_copy(update={"app_dsn": DEAD_DSN}))
    with TestClient(app, base_url="http://feedforge.test") as client:
        assert client.get("/healthz").status_code == 200  # liveness does no I/O
        r = client.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert (body["status"], body["database"]) == ("unavailable", "unreachable")
    assert "127.0.0.1" not in r.text and "feedforge_app_dev" not in r.text


def test_readyz_503_when_migrations_are_behind(tenant_api: Api) -> None:
    tenant_api.app.state.migration_heads = frozenset({"0006"})  # code newer than the DB
    r = tenant_api.apex.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert body["database"] == "ok"
    assert body["migrations"] == "behind_or_diverged"
    assert body["current_heads"] == ["0005"]


def test_app_role_can_read_but_not_change_the_version(
    app_engine: Engine, tenant_api: Api
) -> None:
    with app_engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0005"
    with app_engine.connect() as conn, pytest.raises(ProgrammingError) as exc:
        conn.execute(text("UPDATE alembic_version SET version_num = '0001'"))
    assert getattr(exc.value.orig, "sqlstate", None) == "42501"
