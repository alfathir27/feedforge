"""CSV feeds, streamed through a TextIOWrapper (never read() whole).

Encoding: per-feed option, default UTF-8 with an optional BOM. A decode error
is a whole-document ParseError (the configured encoding is wrong; retrying
will not help). A row with the wrong number of fields is a BadRecord.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from typing import IO

from app.ingest.base import BadRecord, FeedOptions, RawRecord
from app.ingest.errors import ParseError


class CsvConnector:
    def __init__(self, options: FeedOptions) -> None:
        self._options = options

    def records(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        encoding = self._options.encoding or "utf-8-sig"
        text = io.TextIOWrapper(stream, encoding=encoding, newline="")
        try:
            reader = csv.DictReader(text, delimiter=self._options.delimiter)
            if reader.fieldnames is None:
                return
            expected = len(reader.fieldnames)
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raw = json.dumps({str(k): v for k, v in row.items()}, default=str)
                    yield BadRecord(
                        raw=raw[:1000],
                        error=f"line {reader.line_num}: expected {expected} fields",
                    )
                    continue
                yield {str(k).strip(): str(v).strip() for k, v in row.items()}
        except UnicodeDecodeError as exc:
            raise ParseError(f"cannot decode CSV as {encoding}: {exc}") from exc
        except csv.Error as exc:
            raise ParseError(f"malformed CSV: {exc}") from exc
        finally:
            # Hand the byte stream back to the caller, who owns and closes it.
            text.detach()
