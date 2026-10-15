from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.ingest.errors import PermanentFetchError, RetryableFetchError, SsrfBlockedError
from app.ingest.fetch import HttpFetcher, parse_retry_after, validate_url

PUBLIC = "93.184.215.14"


def resolver_for(mapping: dict[str, list[str]]) -> Callable[[str, int], list[str]]:
    def resolve(host: str, _port: int) -> list[str]:
        if host not in mapping:
            raise OSError("NXDOMAIN")
        return mapping[host]

    return resolve


PUBLIC_RESOLVER = resolver_for({"feeds.example.com": [PUBLIC], "cdn.example.com": [PUBLIC]})


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://feeds.example.com/",
        "ftp://feeds.example.com/x",
        "http://127.0.0.1/feed",
        "http://10.1.2.3/feed",
        "http://192.168.0.10/feed",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://[::1]/feed",
        "http://[fd00::1]/feed",
        "http://[::ffff:127.0.0.1]/feed",
        "http://localhost/feed",
        "http://metadata.google.internal/",
        "http://user:pw@feeds.example.com/feed",
        "http://feeds.example.com:22/feed",
    ],
)
def test_validate_url_blocks(url: str) -> None:
    with pytest.raises(SsrfBlockedError):
        validate_url(url, PUBLIC_RESOLVER)


def test_hostname_resolving_to_private_address_is_blocked() -> None:
    resolver = resolver_for({"evil.example.com": ["10.0.0.7"]})
    with pytest.raises(SsrfBlockedError, match="non-public"):
        validate_url("https://evil.example.com/feed", resolver)


def test_any_private_address_in_the_answer_blocks() -> None:
    resolver = resolver_for({"mixed.example.com": [PUBLIC, "127.0.0.1"]})
    with pytest.raises(SsrfBlockedError):
        validate_url("https://mixed.example.com/feed", resolver)


def test_public_url_is_allowed() -> None:
    validate_url("https://feeds.example.com/products.json", PUBLIC_RESOLVER)


def test_dns_failure_is_retryable() -> None:
    with pytest.raises(RetryableFetchError):
        validate_url("https://nope.example.com/", PUBLIC_RESOLVER)


def make_fetcher(handler: Callable[[httpx.Request], httpx.Response], **kw: int) -> HttpFetcher:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HttpFetcher(client=client, resolver=PUBLIC_RESOLVER, **kw)  # type: ignore[arg-type]


def test_successful_fetch_streams_body_and_sends_conditional_headers() -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["inm"] = request.headers.get("if-none-match")
        seen["ims"] = request.headers.get("if-modified-since")
        return httpx.Response(200, content=b"[]", headers={"ETag": '"v2"', "Last-Modified": "x"})

    result = make_fetcher(handler).fetch(
        "https://feeds.example.com/p.json", etag='"v1"', last_modified="Mon"
    )
    assert seen == {"inm": '"v1"', "ims": "Mon"}
    assert result.body is not None and result.body.read() == b"[]"
    assert (result.etag, result.last_modified) == ('"v2"', "x")


def test_304_is_not_modified() -> None:
    result = make_fetcher(lambda _r: httpx.Response(304)).fetch("https://feeds.example.com/p")
    assert result.not_modified and result.body is None


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx_is_retryable(status: int) -> None:
    with pytest.raises(RetryableFetchError):
        make_fetcher(lambda _r: httpx.Response(status)).fetch("https://feeds.example.com/p")


def test_429_carries_retry_after() -> None:
    fetcher = make_fetcher(lambda _r: httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(RetryableFetchError) as err:
        fetcher.fetch("https://feeds.example.com/p")
    assert err.value.retry_after == 7.0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
def test_4xx_is_permanent(status: int) -> None:
    with pytest.raises(PermanentFetchError):
        make_fetcher(lambda _r: httpx.Response(status)).fetch("https://feeds.example.com/p")


def test_timeout_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(RetryableFetchError, match="timeout"):
        make_fetcher(handler).fetch("https://feeds.example.com/p")


def test_redirect_to_metadata_endpoint_is_blocked() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/"})

    with pytest.raises(SsrfBlockedError):
        make_fetcher(handler).fetch("https://feeds.example.com/p")


def test_safe_redirect_is_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "feeds.example.com":
            return httpx.Response(301, headers={"Location": "https://cdn.example.com/p"})
        return httpx.Response(200, content=b"ok")

    result = make_fetcher(handler).fetch("https://feeds.example.com/p")
    assert result.body is not None and result.body.read() == b"ok"


def test_redirect_loop_is_capped() -> None:
    fetcher = make_fetcher(
        lambda _r: httpx.Response(302, headers={"Location": "https://feeds.example.com/p"})
    )
    with pytest.raises(PermanentFetchError, match="redirects"):
        fetcher.fetch("https://feeds.example.com/p")


def test_body_over_limit_is_rejected_while_streaming() -> None:
    fetcher = make_fetcher(lambda _r: httpx.Response(200, content=b"x" * 2048), max_bytes=1024)
    with pytest.raises(PermanentFetchError, match="larger"):
        fetcher.fetch("https://feeds.example.com/p")


def test_parse_retry_after_http_date() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("Thu, 10 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("garbage", now) is None
