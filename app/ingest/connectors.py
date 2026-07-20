"""Connector registry."""

from __future__ import annotations

from app.ingest.base import Connector, FeedOptions
from app.ingest.csv_feed import CsvConnector
from app.ingest.json_feed import JsonConnector
from app.ingest.xml_feed import XmlConnector

FEED_KINDS = ("json", "xml", "csv")


def connector_for(kind: str, options: FeedOptions) -> Connector:
    if kind == "json":
        return JsonConnector(options)
    if kind == "xml":
        return XmlConnector(options)
    if kind == "csv":
        return CsvConnector(options)
    raise ValueError(f"unknown feed kind {kind!r}")
