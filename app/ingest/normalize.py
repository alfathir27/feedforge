"""Partner record -> canonical product, plus the canonical JSON used for hashing.

canonical_json rules (the hash is only as stable as these):
* object keys sorted; keys must be strings
* keys in VOLATILE_FIELDS dropped at every level (timestamps partners bump on
  every export without the product changing)
* numbers: int and Decimal are emitted as the shortest plain decimal
  (Decimal("1.10") == Decimal("1.1") == "1.1"; Decimal("10") == 10 == "10");
  floats are rejected (binary floats are how 19.99 becomes 1998 cents)
* strings NFC-normalised, emitted with json.dumps(ensure_ascii=False)
* no insignificant whitespace
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.ingest.base import RawRecord
from app.ingest.errors import RowValidationError

VOLATILE_FIELDS = frozenset({"fetched_at", "updated_at", "last_seen", "scraped_at", "generated_at"})

_PRICE_JUNK = re.compile(r"[^\d,.\-]")
_CURRENCY = re.compile(r"[A-Z]{3}")
_WS = re.compile(r"\s+")
_TRUE = frozenset({"true", "1", "yes", "y", "in stock", "instock", "in_stock", "available"})
_FALSE = frozenset(
    {"false", "0", "no", "n", "out of stock", "outofstock", "out_of_stock", "unavailable"}
)


@dataclass(frozen=True)
class FieldMap:
    """Which partner field feeds which canonical field. Configured per feed."""

    external_id: str = "id"
    title: str = "title"
    price: str = "price"
    currency: str = "currency"
    in_stock: str = "in_stock"

    @classmethod
    def from_mapping(cls, data: Mapping[str, str]) -> FieldMap:
        allowed = {f.name for f in fields(cls)}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError(f"unknown canonical fields in field_map: {sorted(unknown)}")
        for key, value in data.items():
            if not isinstance(value, str) or not value:
                raise ValueError(f"field_map[{key!r}] must be a non-empty string")
        return cls(**dict(data))


@dataclass(frozen=True)
class CanonicalProduct:
    external_id: str
    title: str
    price_cents: int
    currency: str
    in_stock: bool

    def hash_payload(self) -> dict[str, object]:
        return {
            "external_id": self.external_id,
            "title": self.title,
            "price_cents": self.price_cents,
            "currency": self.currency,
            "in_stock": self.in_stock,
        }


def _canonical_number(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("non-finite numbers are not canonicalisable")
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _canon(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return _canonical_number(value)
    if isinstance(value, float):
        raise TypeError("floats are not allowed in canonical JSON; use Decimal")
    if isinstance(value, str):
        return json.dumps(unicodedata.normalize("NFC", value), ensure_ascii=False)
    if isinstance(value, Mapping):
        parts = []
        for key in sorted(value):
            if not isinstance(key, str):
                raise TypeError("canonical JSON object keys must be strings")
            if key in VOLATILE_FIELDS:
                continue
            parts.append(f"{_canon(unicodedata.normalize('NFC', key))}:{_canon(value[key])}")
        return "{" + ",".join(parts) + "}"
    if isinstance(value, list | tuple):
        return "[" + ",".join(_canon(item) for item in value) + "]"
    raise TypeError(f"cannot canonicalise {type(value).__name__}")


def canonical_json(value: object) -> str:
    return _canon(value)


def content_hash(product: CanonicalProduct) -> str:
    return hashlib.sha256(canonical_json(product.hash_payload()).encode("utf-8")).hexdigest()


def parse_price_cents(value: object) -> int:
    """Parse a partner price into integer cents. Never goes through float."""
    if value is None or isinstance(value, bool):
        raise RowValidationError("price is missing")
    if isinstance(value, float):
        raise RowValidationError("float prices are not accepted")
    if isinstance(value, int):
        amount = Decimal(value)
    elif isinstance(value, Decimal):
        amount = value
    elif isinstance(value, str):
        amount = _parse_price_text(value)
    else:
        raise RowValidationError(f"unsupported price type {type(value).__name__}")
    if not amount.is_finite():
        raise RowValidationError("price is not a finite number")
    if amount < 0:
        raise RowValidationError("price is negative")
    cents = (amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(cents)


def _parse_price_text(text: str) -> Decimal:
    cleaned = _PRICE_JUNK.sub("", text.strip())
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        raise RowValidationError(f"unparseable price {text!r}")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):  # 1.234,56
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:  # 1,234.56
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        head, _, tail = cleaned.rpartition(",")
        if cleaned.count(",") == 1 and len(tail) in (1, 2):  # 12,99
            cleaned = f"{head}.{tail}"
        elif all(len(group) == 3 for group in cleaned.split(",")[1:]):  # 1,234
            cleaned = cleaned.replace(",", "")
        else:
            raise RowValidationError(f"ambiguous price {text!r}")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise RowValidationError(f"unparseable price {text!r}") from exc


def parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token.startswith(("http://schema.org/", "https://schema.org/")):
            token = token.rsplit("/", 1)[-1]
        if token in _TRUE:
            return True
        if token in _FALSE:
            return False
    raise RowValidationError(f"cannot read availability from {value!r}")


def _text(value: object, *, field: str, max_len: int) -> str:
    if value is None:
        raise RowValidationError(f"{field} is missing")
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise RowValidationError(f"{field} must be text")
    cleaned = _WS.sub(" ", unicodedata.normalize("NFC", str(value))).strip()
    if not cleaned:
        raise RowValidationError(f"{field} is empty")
    if len(cleaned) > max_len:
        raise RowValidationError(f"{field} longer than {max_len} characters")
    return cleaned


def normalize_record(
    raw: RawRecord, field_map: FieldMap, default_currency: str
) -> CanonicalProduct:
    external_id = _text(raw.get(field_map.external_id), field="external_id", max_len=255)
    title = _text(raw.get(field_map.title), field="title", max_len=1000)
    price_cents = parse_price_cents(raw.get(field_map.price))

    currency_raw = raw.get(field_map.currency)
    if currency_raw is None or currency_raw == "":
        currency_raw = default_currency
    if not isinstance(currency_raw, str):
        raise RowValidationError("currency must be text")
    currency = currency_raw.strip().upper()
    if not _CURRENCY.fullmatch(currency):
        raise RowValidationError(f"invalid currency {currency_raw!r}")

    in_stock = parse_bool(raw.get(field_map.in_stock))
    return CanonicalProduct(external_id, title, price_cents, currency, in_stock)
