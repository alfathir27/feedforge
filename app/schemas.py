"""Pydantic DTOs for the HTTP API."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Orm(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ProductOut(_Orm):
    external_id: str
    title: str
    price_cents: int
    currency: str
    in_stock: bool
    deleted_at: datetime | None


class FeedCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["json", "xml", "csv"]
    url: str = Field(min_length=8, max_length=2000)
    field_map: dict[str, str] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
    full_feed: bool = True
    interval_seconds: int = Field(default=3600, ge=60, le=7 * 24 * 3600)


class FeedOut(_Orm):
    id: uuid.UUID
    name: str
    kind: str
    url: str
    field_map: dict[str, str]
    options: dict[str, Any]
    full_feed: bool
    interval_seconds: int
    active: bool
    last_run_at: datetime | None


class JobOut(BaseModel):
    queued: bool
    job_id: uuid.UUID | None


class IngestRunOut(_Orm):
    id: uuid.UUID
    status: str
    started_at: datetime
    finished_at: datetime | None
    fetched: int
    inserted: int
    updated: int
    skipped: int
    failed: int
    tombstoned: int
    error: str | None


class DeadLetterOut(_Orm):
    id: uuid.UUID
    ingest_run_id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    error: str
    attempts: int
    next_attempt_at: datetime | None
    created_at: datetime


class ReplayOut(BaseModel):
    dead_letter_id: uuid.UUID
    kind: str
    feed_source_id: uuid.UUID
    queued: bool | None = Field(None, description="fetch/parse: a new job was inserted")
    job_id: uuid.UUID | None = Field(None, description="fetch/parse: new or already active job")
    external_id: str | None = Field(None, description="row: the product that was written")


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - token *type*, not a secret
    expires_in: int


class UploadCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=3, max_length=100)
    size_bytes: int = Field(gt=0)


class PartUrl(BaseModel):
    part_number: int
    url: str


class UploadTicket(BaseModel):
    upload_id: uuid.UUID
    object_key: str
    part_size: int
    parts: list[PartUrl]
    expires_at: datetime


class UploadOut(_Orm):
    id: uuid.UUID
    object_key: str
    status: str
    size_bytes: int
    completed_at: datetime | None


class TenantCreate(BaseModel):
    slug: str = Field(min_length=1, max_length=63)
    name: str = Field(min_length=1, max_length=200)


class TenantOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str


class MemberCreate(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=1024)
    role: Literal["owner", "admin", "member"] = "member"

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        value = value.strip().lower()
        local, _, domain = value.partition("@")
        if not local or "." not in domain:
            raise ValueError("invalid email address")
        return value


class MemberOut(BaseModel):
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    role: str


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: Literal["ingest", "portal"]


class ApiKeyOut(BaseModel):
    id: uuid.UUID
    prefix: str
    key: str = Field(description="shown once; only a hash is stored")


class ApiKeyRevokedOut(BaseModel):
    id: uuid.UUID
    prefix: str
    revoked_at: datetime


class AuditEntryOut(_Orm):
    id: int
    actor_kind: str
    actor_id: str | None
    action: str
    resource_type: str
    resource_id: str | None
    detail: dict[str, Any]
    created_at: datetime


class AuditPage(BaseModel):
    items: list[AuditEntryOut]
    next_cursor: str | None = Field(
        description="pass as ?before= to get the next (older) page; null on the last page"
    )
