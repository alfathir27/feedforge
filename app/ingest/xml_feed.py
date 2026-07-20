"""XML feeds, streamed with defusedxml's iterparse.

Partner XML is untrusted input. defusedxml blocks entity expansion (billion
laughs), external entities (XXE: file:// and http:// reads), and with
forbid_dtd=True any DOCTYPE at all; no legitimate product feed needs one.

Each `<record_tag>` element becomes one record: its attributes plus the text
of its direct children. Elements are cleared after use so memory stays flat.
Encoding comes from the XML declaration, as the XML spec requires.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import IO
from xml.etree.ElementTree import ParseError as XmlSyntaxError

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from app.ingest.base import BadRecord, FeedOptions, RawRecord
from app.ingest.errors import ParseError


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class XmlConnector:
    def __init__(self, options: FeedOptions) -> None:
        self._options = options

    def records(self, stream: IO[bytes]) -> Iterator[RawRecord | BadRecord]:
        tag = self._options.record_tag
        try:
            for _event, elem in SafeET.iterparse(stream, events=("end",), forbid_dtd=True):
                if _local(elem.tag) != tag:
                    continue
                record: dict[str, object] = {_local(k): v for k, v in elem.attrib.items()}
                for child in elem:
                    if len(child) == 0:
                        record[_local(child.tag)] = (child.text or "").strip()
                yield record
                elem.clear()
        except DefusedXmlException as exc:
            raise ParseError(f"unsafe XML rejected ({type(exc).__name__})") from exc
        except XmlSyntaxError as exc:
            raise ParseError(f"malformed XML: {exc}") from exc
