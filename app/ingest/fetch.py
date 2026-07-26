"""HTTP fetch for tenant-supplied feed URLs, with SSRF guards.

Feed URLs come from tenants, so the fetcher is an SSRF primitive unless
constrained:
* scheme http/https only, no userinfo, ports 80/443/8080/8443 only
* every address the host resolves to must be globally routable (blocks
  loopback, RFC1918, link-local incl. 169.254.169.254 metadata, CGNAT,
  ULA, IPv4-mapped IPv6 of any of those)
* redirects are followed manually and each hop is re-validated
* response size is capped on the *decoded* bytes (gzip bombs), with a hard
  timeout
* conditional GET with ETag / If-Modified-Since

Residual risk: DNS rebinding between our resolve and httpx's own resolve. The
production fix is to connect to the vetted IP (custom transport / egress
proxy such as smokescreen); see ARCHITECTURE.md.
"""

from __future__ import annotations

import ipaddress
import socket
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import IO
from urllib.parse import urljoin, urlsplit

import httpx

from app.ingest.errors import PermanentFetchError, RetryableFetchError, SsrfBlockedError

Resolver = Callable[[str, int], list[str]]

ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
SPOOL_IN_MEMORY_BYTES = 8 * 1024 * 1024


@dataclass
class FetchResult:
    not_modified: bool
    body: IO[bytes] | None = None
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None


def system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url_shape(url: str) -> tuple[str, int]:
    """Static checks that need no DNS. Returns (host, port)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise SsrfBlockedError(f"scheme {parts.scheme!r} not allowed")
    if parts.username is not None or parts.password is not None:
        raise SsrfBlockedError("credentials in URL not allowed")
    host = parts.hostname
    if not host:
        raise SsrfBlockedError("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise SsrfBlockedError("invalid port") from exc
    if port not in ALLOWED_PORTS:
        raise SsrfBlockedError(f"port {port} not allowed")
    if host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES):
        raise SsrfBlockedError(f"host {host!r} not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        return host, port
    if not is_public_address(str(literal)):
        raise SsrfBlockedError(f"address {host} is not public")
    return host, port


def validate_url(url: str, resolver: Resolver) -> None:
    host, port = check_url_shape(url)
    try:
        addresses = resolver(host, port)
    except OSError as exc:
        raise RetryableFetchError(f"DNS resolution failed for {host}: {exc}") from exc
    if not addresses:
        raise RetryableFetchError(f"no addresses for {host}")
    blocked = [a for a in addresses if not is_public_address(a)]
    if blocked:
        raise SsrfBlockedError(f"{host} resolves to non-public address(es) {blocked}")


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


class HttpFetcher:
    def __init__(
        self,
        *,
        client: httpx.Client | None = None,
        resolver: Resolver = system_resolver,
        max_bytes: int = 50 * 1024 * 1024,
        timeout: float = 10.0,
        max_redirects: int = 3,
    ) -> None:
        self._client = client or httpx.Client()
        self._resolver = resolver
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._max_redirects = max_redirects

    def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult:
        headers = {"User-Agent": "feedforge/0.1", "Accept-Encoding": "gzip, deflate"}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        current = url
        for _hop in range(self._max_redirects + 1):
            validate_url(current, self._resolver)
            try:
                with self._client.stream(
                    "GET", current, headers=headers, follow_redirects=False, timeout=self._timeout
                ) as response:
                    # 304 is a 3xx but it is NOT a redirect: it means "your cached
                    # copy is still valid" and carries no Location header. httpx's
                    # `is_redirect` is true for the whole 3xx range, so 304 has to
                    # be handled before the redirect branch or it raises
                    # "redirect without Location".
                    if response.status_code == 304:
                        return self._handle(response)
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise PermanentFetchError("redirect without Location")
                        current = urljoin(current, location)
                        continue
                    return self._handle(response)
            except httpx.TimeoutException as exc:
                raise RetryableFetchError(f"timeout fetching feed: {exc}") from exc
            except httpx.TransportError as exc:
                raise RetryableFetchError(f"transport error fetching feed: {exc}") from exc
        raise PermanentFetchError(f"more than {self._max_redirects} redirects")

    def _handle(self, response: httpx.Response) -> FetchResult:
        status = response.status_code
        if status == 304:
            return FetchResult(not_modified=True)
        if status == 429:
            raise RetryableFetchError(
                "rate limited (429)",
                retry_after=parse_retry_after(response.headers.get("retry-after")),
            )
        if status >= 500:
            raise RetryableFetchError(f"server error {status}")
        if status >= 400:
            raise PermanentFetchError(f"client error {status}")
        if status != 200:
            raise PermanentFetchError(f"unexpected status {status}")

        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max_bytes:
            raise PermanentFetchError(f"feed larger than {self._max_bytes} bytes")

        # SpooledTemporaryFile is the context manager here: the `with` below
        # bounds the life of the spool and closes the underlying file on exit.
        body: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=SPOOL_IN_MEMORY_BYTES)  # noqa: SIM115
        total = 0
        try:
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > self._max_bytes:
                    raise PermanentFetchError(f"feed larger than {self._max_bytes} bytes")
                body.write(chunk)
        except BaseException:
            body.close()
            raise
        body.seek(0)
        return FetchResult(
            not_modified=False,
            body=body,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            content_type=response.headers.get("content-type"),
        )
