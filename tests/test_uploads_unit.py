from __future__ import annotations

import uuid

from app.uploads import object_key, part_count, safe_filename


def test_upload_keys_are_tenant_prefixed_and_sanitised() -> None:
    tenant, upload = uuid.uuid4(), uuid.uuid4()
    key = object_key(tenant, upload, "../../etc/pass wd.mp4")
    assert key == f"tenants/{tenant}/uploads/{upload}/pass_wd.mp4"
    assert safe_filename("...") == "upload"


def test_part_count() -> None:
    assert part_count(1) == 1
    assert part_count(64 * 1024 * 1024) == 1
    assert part_count(64 * 1024 * 1024 + 1) == 2
