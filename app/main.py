"""FastAPI application factory.

    uvicorn app.main:create_app --factory
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import health
from app.api import (
    routes_admin,
    routes_audit,
    routes_auth,
    routes_feeds,
    routes_products,
    routes_uploads,
)
from app.config import Settings
from app.db import make_engine, tenant_sessionmaker
from app.observability import RequestIdMiddleware
from app.tenancy import TenantMiddleware

_RESOLVE = text("SELECT resolve_tenant(:slug)")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app_engine = make_engine(
        settings.app_dsn, pool_size=settings.pool_size, max_overflow=settings.max_overflow
    )
    admin_engine = make_engine(settings.owner_dsn, pool_size=2, max_overflow=0)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        app_engine.dispose()
        admin_engine.dispose()

    app = FastAPI(title="feedforge", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.app_engine = app_engine
    app.state.session_factory = tenant_sessionmaker(app_engine)
    app.state.admin_engine = admin_engine
    app.state.admin_factory = tenant_sessionmaker(admin_engine)

    def resolve_tenant(slug: str) -> uuid.UUID | None:
        # Runs before any tenant is known; the app role cannot read `tenant`,
        # only call this SECURITY DEFINER function. Production: small TTL cache.
        with app_engine.connect() as conn:
            value = conn.execute(_RESOLVE, {"slug": slug}).scalar()
        return value if isinstance(value, uuid.UUID) else None

    # Starlette runs the last-added middleware first: request id, then tenant.
    app.add_middleware(
        TenantMiddleware,
        resolver=resolve_tenant,
        base_domains=settings.base_domains,
        trusted_proxies=settings.trusted_proxies,
        token_secret=settings.secret_key.get_secret_value().encode(),
    )
    app.add_middleware(RequestIdMiddleware)

    app.state.migration_heads = None  # tests may pin a different expected head

    @app.get("/healthz", tags=["ops"])
    def healthz(request: Request) -> dict[str, str]:
        """Liveness: no I/O at all."""
        return {"status": "ok", "request_id": str(request.state.request_id)}

    @app.get("/readyz", tags=["ops"])
    def readyz(request: Request) -> JSONResponse:
        """Readiness: DB reachable through the app pool and schema at head."""
        heads = request.app.state.migration_heads or health.expected_heads()
        ready, report = health.readiness(app_engine, heads)
        report["status"] = "ready" if ready else "unavailable"
        return JSONResponse(report, status_code=200 if ready else 503)

    app.include_router(routes_auth.router)
    app.include_router(routes_products.router)
    app.include_router(routes_feeds.router)
    app.include_router(routes_uploads.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_audit.router)
    return app
