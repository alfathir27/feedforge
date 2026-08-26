"""Read access to the tenant's canonical products.

GET /products pages by keyset: ?after=<external_id>. The body stays a plain
JSON list (backwards compatible). The cursor for the next page is in the
`X-Next-Cursor` header (percent-encoded, ready to append as `?after=`) and a
`Link: <...>; rel="next"` header. Both are absent on the last page.

`offset` was removed, not deprecated: FastAPI ignores unknown query
parameters, so a client still sending ?offset=N would silently get the first
page forever. It is rejected with 400 instead.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from app.deps import PrincipalDep, SessionDep
from app.models import Product
from app.repo import products as repo
from app.schemas import ProductOut

router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[ProductOut])
def list_products(
    request: Request,
    response: Response,
    session: SessionDep,
    _principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    after: Annotated[
        str | None,
        Query(min_length=1, max_length=255, description="X-Next-Cursor of the previous page"),
    ] = None,
    include_deleted: bool = False,
) -> list[Product]:
    if "offset" in request.query_params:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "offset pagination was removed; follow the X-Next-Cursor header with ?after=",
        )
    page, next_cursor = repo.list_products(
        session, limit=limit, after=after, include_deleted=include_deleted
    )
    if next_cursor is not None:
        params = {"limit": str(limit), "after": next_cursor}
        if include_deleted:
            params["include_deleted"] = "true"
        # Percent-encoded: headers are latin-1 and external_id is free text.
        response.headers["X-Next-Cursor"] = quote(next_cursor, safe="")
        response.headers["Link"] = f'<{request.url.path}?{urlencode(params)}>; rel="next"'
    return page


@router.get("/{external_id}", response_model=ProductOut)
def get_product(external_id: str, session: SessionDep, _principal: PrincipalDep) -> Product:
    product = repo.get_product(session, external_id)
    if product is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
    return product
