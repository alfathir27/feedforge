"""Connector protocol and per-feed parser options."""

from __future__ import annotations

import codecs
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import IO, Any, Protocol

RawRecord = Mapping[str, object]


@dataclass(frozen=True)
class BadRecord:
    """A record the parser could split out but not decode (kept for the DLQ)."""

    raw: str
    error: str


class Connector(Protocol):
    def records(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        """Yield records one at a time; never read the whole feed if avoidable."""
        ...


@dataclass(frozen=True)
class FeedOptions:
    encoding: str | None = None  # None: UTF-8 with optional BOM (XML: per declaration)
    record_tag: str = "product"  # XML element that is one record
    records_key: str = "products"  # JSON object key holding the record list
    delimiter: str = ","  # CSV
    default_currency: str = "USD"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> FeedOptions:
        known = {"encoding", "record_tag", "records_key", "delimiter", "default_currency"}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown feed options: {sorted(unknown)}")
        options = cls(**{k: data[k] for k in known if k in data})
        if options.encoding is not None:
            codecs.lookup(options.encoding)  # raises LookupError for junk
        if len(options.delimiter) != 1:
            raise ValueError("delimiter must be a single character")
        if not (len(options.default_currency) == 3 and options.default_currency.isalpha()):
            raise ValueError("default_currency must be a 3-letter code")
        if not options.record_tag or not options.records_key:
            raise ValueError("record_tag/records_key must not be empty")
        return options
