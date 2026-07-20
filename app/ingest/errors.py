"""Error taxonomy. The split decides retry vs. dead-letter vs. per-row DLQ.

* FetchError (whole fetch)
    RetryableFetchError   timeouts, connection errors, 5xx, 429 (+Retry-After)
    PermanentFetchError   other 4xx, oversized body, SSRF block, bad redirects
* ParseError              the document itself is unusable (malformed XML,
                          unsafe XML, undecodable CSV). Not retried: the same
                          bytes will fail the same way.
* RowValidationError      one record is bad. The run continues; the row goes
                          to the DLQ with kind='row'.
"""

from __future__ import annotations


class FetchError(Exception):
    retryable: bool = False

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RetryableFetchError(FetchError):
    retryable = True


class PermanentFetchError(FetchError):
    retryable = False


class SsrfBlockedError(PermanentFetchError):
    """The URL points somewhere a tenant-supplied URL must never reach."""


class ParseError(Exception):
    """The feed document cannot be parsed as a whole."""


class RowValidationError(ValueError):
    """A single record failed validation/normalisation."""
