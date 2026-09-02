"""Large video uploads: presigned multipart, never through this process.

This is a stub of the control plane only. The URLs are HMAC-signed against a
placeholder host so the flow and the tenant-prefixed keys can be tested
without object storage; production would call S3 CreateMultipartUpload and
presign UploadPart with SigV4 (see ARCHITECTURE.md, "Large uploads").
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import uuid
from datetime import datetime, timedelta
from urllib.parse import quote, urlencode

ALLOWED_CONTENT_TYPES = frozenset(
    {"video/mp4", "video/quicktime", "video/webm", "video/x-matroska"}
)
PART_SIZE = 64 * 1024 * 1024  # S3: 5 MiB..5 GiB per part, max 10,000 parts
MAX_PARTS = 10_000
URL_TTL = timedelta(hours=1)
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_filename(name: str) -> str:
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UNSAFE.sub("_", base).lstrip(".")[-100:]
    return cleaned or "upload"


def object_key(tenant_id: uuid.UUID, upload_id: uuid.UUID, filename: str) -> str:
    return f"tenants/{tenant_id}/uploads/{upload_id}/{safe_filename(filename)}"


def part_count(size_bytes: int) -> int:
    return max(1, math.ceil(size_bytes / PART_SIZE))


def presign_part(
    *,
    base_url: str,
    key: str,
    upload_id: uuid.UUID,
    part_number: int,
    expires_at: datetime,
    secret: bytes,
) -> str:
    query = urlencode(
        {
            "uploadId": str(upload_id),
            "partNumber": part_number,
            "expires": int(expires_at.timestamp()),
        }
    )
    signature = hmac.new(secret, f"PUT\n{key}\n{query}".encode(), hashlib.sha256).hexdigest()
    return f"{base_url.rstrip('/')}/{quote(key)}?{query}&signature={signature}"
