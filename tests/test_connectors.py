from __future__ import annotations

import io
from decimal import Decimal

import pytest

from app.ingest.base import BadRecord, FeedOptions
from app.ingest.connectors import connector_for
from app.ingest.errors import ParseError


def parse(kind: str, data: bytes, **options: object) -> list[object]:
    connector = connector_for(kind, FeedOptions.from_mapping(options))
    return list(connector.records(io.BytesIO(data)))


def test_json_array_parses_prices_as_decimal() -> None:
    records = parse("json", b'[{"id": "1", "price": 19.99}, {"id": "2", "price": 5}]')
    assert records == [{"id": "1", "price": Decimal("19.99")}, {"id": "2", "price": 5}]


def test_json_object_with_records_key_and_bom() -> None:
    data = b'\xef\xbb\xbf  {"items": [{"id": "1"}]}'
    assert parse("json", data, records_key="items") == [{"id": "1"}]


def test_json_non_object_items_become_bad_records() -> None:
    records = parse("json", b'[{"id": "1"}, 3]')
    assert records[0] == {"id": "1"}
    assert isinstance(records[1], BadRecord)


def test_json_invalid_document_is_parse_error() -> None:
    with pytest.raises(ParseError):
        parse("json", b'[{"id": "1"},')


def test_ndjson_bad_line_is_row_level() -> None:
    data = b'{"id": "1"}\n\n{broken\n{"id": "3", "price": NaN}\n{"id": "4"}\n'
    records = parse("json", data)
    assert records[0] == {"id": "1"}
    assert isinstance(records[1], BadRecord) and "line 3" in records[1].error
    assert isinstance(records[2], BadRecord)  # NaN rejected
    assert records[3] == {"id": "4"}


def test_xml_streams_records_with_attributes_and_namespaces() -> None:
    data = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="urn:x"><product id="1"><title>Mug</title><price>4.50</price></product>
    <product id="2"><title> Cup </title><price>3</price></product></feed>"""
    assert parse("xml", data) == [
        {"id": "1", "title": "Mug", "price": "4.50"},
        {"id": "2", "title": "Cup", "price": "3"},
    ]


def test_xml_custom_record_tag_and_declared_encoding() -> None:
    data = '<?xml version="1.0" encoding="ISO-8859-1"?><r><item><t>Café</t></item></r>'
    assert parse("xml", data.encode("iso-8859-1"), record_tag="item") == [{"t": "Café"}]


def test_xml_xxe_is_rejected() -> None:
    data = b"""<?xml version="1.0"?>
    <!DOCTYPE feed [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
    <feed><product><title>&xxe;</title></product></feed>"""
    with pytest.raises(ParseError, match="unsafe XML"):
        parse("xml", data)


def test_xml_billion_laughs_is_rejected() -> None:
    data = b"""<?xml version="1.0"?>
    <!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]>
    <feed><product><title>&lol2;</title></product></feed>"""
    with pytest.raises(ParseError, match="unsafe XML"):
        parse("xml", data)


def test_xml_malformed_is_parse_error() -> None:
    with pytest.raises(ParseError, match="malformed"):
        parse("xml", b"<feed><product></feed>")


def test_csv_with_bom_delimiter_and_short_row() -> None:
    data = "﻿id;title;price\n1;Mug;4,50\n2;Cup\n3;Bowl;7\n".encode()
    records = parse("csv", data, delimiter=";")
    assert records[0] == {"id": "1", "title": "Mug", "price": "4,50"}
    assert isinstance(records[1], BadRecord) and "line 3" in records[1].error
    assert records[2] == {"id": "3", "title": "Bowl", "price": "7"}


def test_csv_configured_legacy_encoding() -> None:
    data = "id,title\n1,Café\n".encode("cp1252")
    assert parse("csv", data, encoding="cp1252") == [{"id": "1", "title": "Café"}]


def test_csv_wrong_encoding_is_parse_error() -> None:
    data = "id,title\n1,Café\n".encode("cp1252")
    with pytest.raises(ParseError, match="decode"):
        parse("csv", data)


def test_feed_options_validation() -> None:
    with pytest.raises(LookupError):
        FeedOptions.from_mapping({"encoding": "not-a-codec"})
    with pytest.raises(ValueError, match="unknown"):
        FeedOptions.from_mapping({"bogus": 1})
    with pytest.raises(ValueError, match="delimiter"):
        FeedOptions.from_mapping({"delimiter": ";;"})
