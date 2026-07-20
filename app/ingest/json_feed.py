"""JSON feeds: NDJSON (streamed line by line) or a single JSON document.

A single JSON document (`[...]` or `{"products": [...]}`) is loaded in one go;
the fetcher caps its size (Settings.max_feed_bytes). Partners with very large
catalogues should be asked for NDJSON, which is parsed one line at a time.
Floats are parsed as Decimal so prices never pass through binary floating point.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from typing import IO

from app.ingest.base import BadRecord, FeedOptions, RawRecord
from app.ingest.errors import ParseError

_BOM = b"\xef\xbb\xbf"


def _reject_constant(name: str) -> object:
    raise ValueError(f"non-finite number {name} is not valid in a feed")


def _loads(text: str) -> object:
    return json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)


class JsonConnector:
    def __init__(self, options: FeedOptions) -> None:
        self._options = options

    def records(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        if self._is_document(stream):
            yield from self._document(stream)
        else:
            yield from self._ndjson(stream)

    def _is_document(self, stream: IO[bytes]) -> bool:
        """'[' -> array document. '{' -> NDJSON if the first line is a complete
        object that is not the {records_key: [...]} wrapper, else a document."""
        first_line = stream.readline(1024 * 1024).removeprefix(_BOM).strip()
        stream.seek(0)
        if first_line.startswith(b"["):
            return True
        if not first_line.startswith(b"{"):
            return False
        try:
            obj = _loads(first_line.decode(self._encoding()))
        except ValueError:
            return True  # e.g. a pretty-printed document: line 1 is just "{"
        return isinstance(obj, dict) and isinstance(obj.get(self._options.records_key), list)

    def _encoding(self) -> str:
        return self._options.encoding or "utf-8-sig"

    def _document(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        try:
            doc = _loads(stream.read().decode(self._encoding()))
        except ValueError as exc:  # includes JSONDecodeError and UnicodeDecodeError
            raise ParseError(f"invalid JSON document: {exc}") from exc
        if isinstance(doc, dict):
            doc = doc.get(self._options.records_key)
        if not isinstance(doc, list):
            raise ParseError(
                f"expected a JSON array or an object with a {self._options.records_key!r} array"
            )
        for item in doc:
            if isinstance(item, dict):
                yield item
            else:
                yield BadRecord(raw=json.dumps(item, default=str)[:1000], error="not an object")

    def _ndjson(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        encoding = self._encoding()
        for lineno, line in enumerate(stream, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = _loads(stripped.decode(encoding))
            except ValueError as exc:
                raw = stripped[:1000].decode(encoding, errors="replace")
                yield BadRecord(raw=raw, error=f"line {lineno}: {exc}")
                continue
            if isinstance(item, dict):
                yield item
            else:
                yield BadRecord(raw=stripped[:1000].decode(encoding, "replace"),
                                error=f"line {lineno}: not an object")
