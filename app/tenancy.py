"""Subdomain -> tenant resolution, as a pure ASGI middleware.

    acme.feedforge.test      -> tenant "acme"
    feedforge.test           -> no tenant (apex: admin API, health)
    www./api./admin.<base>   -> no tenant (reserved, never a tenant slug)
    a.b.feedforge.test       -> 400 (nested)
    evil.example             -> 400 (not an allow-listed base domain)
    unknown.feedforge.test   -> 404

Host comes from the Host header. X-Forwarded-Host is honoured only when the
direct peer is a configured trusted proxy; otherwise any client could pick
its tenant by sending the header.

If the request carries a bearer token whose tenant differs from the host's
tenant, the request is refused here with 403, before any route runs.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Iterable

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth import InvalidTokenError, decode_token

RESERVED_SLUGS = frozenset({"www", "api", "admin", "app", "static", "assets", "mail", "status"})
SLUG_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOST_RE = re.compile(r"[a-z0-9.-]+")

TenantResolver = Callable[[str], uuid.UUID | None]


class HostRejectedError(ValueError):
    pass


def normalize_host(raw: str) -> str:
    host = raw.strip().lower()
    if not host or not host.isascii():
        raise HostRejectedError("invalid host")
    if host.startswith("["):
        raise HostRejectedError("IP literal hosts are not served")
    if ":" in host:
        host, _, port = host.rpartition(":")
        if not port.isdigit():
            raise HostRejectedError("invalid port")
    if host.endswith("."):
        host = host[:-1]
    if not host or not _HOST_RE.fullmatch(host) or ".." in host:
        raise HostRejectedError("invalid host")
    return host


def parse_tenant_slug(raw_host: str, base_domains: Iterable[str]) -> str | None:
    """Return the tenant slug, or None for the apex / a reserved label."""
    host = normalize_host(raw_host)
    for base in base_domains:
        if host == base:
            return None
        suffix = "." + base
        if host.endswith(suffix):
            label = host[: -len(suffix)]
            if "." in label:
                raise HostRejectedError("nested subdomains are not served")
            if not SLUG_RE.fullmatch(label):
                raise HostRejectedError("invalid tenant label")
            return None if label in RESERVED_SLUGS else label
    raise HostRejectedError("unknown host")


class TenantMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        resolver: TenantResolver,
        base_domains: Iterable[str],
        trusted_proxies: Iterable[str] = (),
        token_secret: bytes,
    ) -> None:
        self.app = app
        self.resolver = resolver
        self.base_domains = tuple(normalize_host(d) for d in base_domains)
        self.trusted_proxies = frozenset(trusted_proxies)
        self.token_secret = token_secret

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        client = scope.get("client")
        peer = client[0] if client else None
        raw_host = headers.get("host", "")
        forwarded = headers.get("x-forwarded-host")
        if forwarded and peer is not None and peer in self.trusted_proxies:
            raw_host = forwarded.split(",")[0]

        try:
            slug = parse_tenant_slug(raw_host, self.base_domains)
        except HostRejectedError as exc:
            await JSONResponse({"detail": str(exc)}, status_code=400)(scope, receive, send)
            return

        tenant_id: uuid.UUID | None = None
        if slug is not None:
            tenant_id = await run_in_threadpool(self.resolver, slug)
            if tenant_id is None:
                await JSONResponse({"detail": "unknown tenant"}, status_code=404)(
                    scope, receive, send
                )
                return

        authorization = headers.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token:
            try:
                claims = decode_token(token.strip(), self.token_secret, now=int(time.time()))
            except InvalidTokenError:
                claims = None  # the route dependency answers 401
            if claims is not None and claims.tenant_id != tenant_id:
                await JSONResponse(
                    {"detail": "token is bound to a different tenant"}, status_code=403
                )(scope, receive, send)
                return

        state = scope.setdefault("state", {})
        state["tenant_id"] = tenant_id
        state["tenant_slug"] = slug
        await self.app(scope, receive, send)
