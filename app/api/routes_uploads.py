"""Presigned multipart upload tickets (stub; see app/uploads.py)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.deps import Principal, SessionDep, SettingsDep, require_roles
from app.models import Upload
from app.schemas import PartUrl, UploadCreate, UploadOut, UploadTicket
from app.uploads import (
    ALLOWED_CONTENT_TYPES,
    MAX_PARTS,
    PART_SIZE,
    URL_TTL,
    object_key,
    part_count,
    presign_part,
)

router = APIRouter(prefix="/uploads", tags=["uploads"])

Uploader = Annotated[Principal, Depends(require_roles("owner", "admin", "member", "portal"))]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=UploadTicket)
def create_upload(
    body: UploadCreate, session: SessionDep, settings: SettingsDep, _principal: Uploader
) -> UploadTicket:
    content_type = body.content_type.split(";", 1)[0].strip().lower()
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "unsupported content type")
    if body.size_bytes > settings.max_upload_bytes:
        raise HTTPException(413, "file too large")
    parts = part_count(body.size_bytes)
    if parts > MAX_PARTS:
        raise HTTPException(413, "too many parts")

    upload_id = uuid.uuid4()
    key = object_key(session.tenant_id, upload_id, body.filename)
    expires_at = datetime.now(UTC) + URL_TTL
    session.add(
        Upload(
            id=upload_id,
            tenant_id=session.tenant_id,
            object_key=key,
            filename=body.filename,
            content_type=content_type,
            size_bytes=body.size_bytes,
            status="pending",
            expires_at=expires_at,
        )
    )
    session.commit()

    secret = settings.secret_key.get_secret_value().encode()
    urls = [
        PartUrl(
            part_number=n,
            url=presign_part(
                base_url=settings.storage_base_url,
                key=key,
                upload_id=upload_id,
                part_number=n,
                expires_at=expires_at,
                secret=secret,
            ),
        )
        for n in range(1, parts + 1)
    ]
    return UploadTicket(
        upload_id=upload_id, object_key=key, part_size=PART_SIZE, parts=urls, expires_at=expires_at
    )


@router.post("/{upload_id}/complete", response_model=UploadOut)
def complete_upload(upload_id: uuid.UUID, session: SessionDep, _principal: Uploader) -> Upload:
    upload = session.get(Upload, upload_id)
    if upload is None or upload.tenant_id != session.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
    if upload.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, f"upload is {upload.status}")
    # Production: CompleteMultipartUpload with the client's part ETags, then
    # HEAD the object to verify size/type before marking it completed.
    upload.status = "completed"
    upload.completed_at = datetime.now(UTC)
    session.commit()
    return upload
