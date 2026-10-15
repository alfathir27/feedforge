from __future__ import annotations

from decimal import Decimal

import pytest

from app.ingest.errors import RowValidationError
from app.ingest.normalize import (
    CanonicalProduct,
    FieldMap,
    canonical_json,
    content_hash,
    normalize_record,
    parse_bool,
    parse_price_cents,
)


@pytest.mark.parametrize(
    ("raw", "cents"),
    [
        ("12.99", 1299),
        ("12,99", 1299),
        ("1,234.50", 123450),
        ("1.234,50", 123450),
        ("1,234", 123400),
        ("EUR 5", 500),
        ("€ 0.10", 10),
        ("$19.995", 2000),  # half-up at the cent
        (Decimal("19.99"), 1999),
        (7, 700),
        ("0", 0),
    ],
)
def test_parse_price_cents(raw: object, cents: int) -> None:
    assert parse_price_cents(raw) == cents


@pytest.mark.parametrize("raw", ["", "abc", "-1", "1,23,4", None, True, 19.99, "NaN", "1-2"])
def test_parse_price_rejects(raw: object) -> None:
    with pytest.raises(RowValidationError):
        parse_price_cents(raw)


def test_float_is_rejected_explicitly() -> None:
    with pytest.raises(RowValidationError, match="float"):
        parse_price_cents(0.1 + 0.2)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True), ("In Stock", True), ("https://schema.org/InStock", True), (1, True),
        ("no", False), ("out_of_stock", False), ("http://schema.org/OutOfStock", False),
        (False, False),
    ],
)
def test_parse_bool(raw: object, expected: bool) -> None:
    assert parse_bool(raw) is expected


def test_parse_bool_rejects_garbage() -> None:
    with pytest.raises(RowValidationError):
        parse_bool("maybe")


def test_canonical_json_sorts_keys_and_drops_volatile_fields() -> None:
    a = {"b": 1, "a": "x", "fetched_at": "2026-12-10T00:00:00Z"}
    b = {"a": "x", "b": 1, "fetched_at": "2026-12-11T00:00:00Z"}
    assert canonical_json(a) == canonical_json(b) == '{"a":"x","b":1}'


def test_canonical_json_normalises_numbers() -> None:
    assert canonical_json({"p": Decimal("1.10")}) == canonical_json({"p": Decimal("1.1")})
    assert canonical_json({"p": Decimal("10")}) == canonical_json({"p": 10}) == '{"p":10}'
    assert canonical_json({"p": Decimal("-0.00")}) == '{"p":0}'


def test_canonical_json_rejects_floats() -> None:
    with pytest.raises(TypeError):
        canonical_json({"p": 1.5})


def test_canonical_json_nfc_and_nesting() -> None:
    composed = {"t": "café", "n": [{"z": 1, "a": None}]}
    decomposed = {"n": [{"a": None, "z": 1}], "t": "café"}
    assert canonical_json(composed) == canonical_json(decomposed)
    assert canonical_json(composed) == '{"n":[{"a":null,"z":1}],"t":"café"}'


def test_content_hash_is_stable_and_sensitive() -> None:
    p = CanonicalProduct("sku-1", "Mug", 999, "EUR", True)
    assert content_hash(p) == content_hash(CanonicalProduct("sku-1", "Mug", 999, "EUR", True))
    assert content_hash(p) != content_hash(CanonicalProduct("sku-1", "Mug", 998, "EUR", True))
    assert len(content_hash(p)) == 64


def test_normalize_record_with_field_map() -> None:
    fmap = FieldMap.from_mapping({"external_id": "sku", "title": "name", "in_stock": "avail"})
    raw = {"sku": 42, "name": "  Blue   mug ", "price": "4,50", "avail": "yes"}
    assert normalize_record(raw, fmap, "eur".upper()) == CanonicalProduct(
        "42", "Blue mug", 450, "EUR", True
    )


def test_normalize_record_errors_are_row_errors() -> None:
    with pytest.raises(RowValidationError, match="title"):
        normalize_record({"id": "1", "price": "1", "in_stock": "1"}, FieldMap(), "USD")
    with pytest.raises(RowValidationError, match="currency"):
        normalize_record(
            {"id": "1", "title": "t", "price": "1", "in_stock": "1", "currency": "euro"},
            FieldMap(),
            "USD",
        )


def test_field_map_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError, match="unknown"):
        FieldMap.from_mapping({"colour": "c"})
