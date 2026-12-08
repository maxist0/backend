"""Keyset pagination for list routes: `Pagination`, `paginate`, `Page`.

A list route takes `page: Pagination` (query `limit` and `cursor`), its crud
function runs `paginate(db, statement, key=Model.id, page=page)`, and the
route returns `Page[XResponse]`. Pages run newest first along one unique,
immutable UUID column, normally the UUIDv7 primary key, so rows inserted or
deleted between two requests never shift a page: no duplicates, no gaps.

The cursor is the last row's key, base64url-encoded without padding. It is
opaque to clients and not signed: it only says where to continue, and the
crud query applies the caller's own filters (ownership) on every page, so a
forged cursor cannot reach rows the caller may not see.
"""

import base64
import re
import uuid
from dataclasses import dataclass
from typing import Annotated, Final

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

DEFAULT_PAGE_SIZE: Final = 20
MAX_PAGE_SIZE: Final = 100
# A cursor is 22 characters; the bound only keeps junk short.
_CURSOR_MAX_LENGTH: Final = 64
# 16 bytes in base64url without padding.
_CURSOR = re.compile(r"[A-Za-z0-9_-]{22}")


class Page[T](BaseModel):
    """One page of a list, newest first."""

    items: list[T]
    next_cursor: str | None = Field(
        description=(
            "Opaque; pass it as `cursor` to get the next page. `null` on the last page."
        )
    )


@dataclass(frozen=True)
class PageParams:
    """The validated `limit` and the decoded `cursor` of a list request."""

    limit: int
    after: uuid.UUID | None


def encode_cursor(key: uuid.UUID) -> str:
    """Return the cursor that continues after the row with `key`."""
    return base64.urlsafe_b64encode(key.bytes).rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str) -> uuid.UUID | None:
    """Return the key a cursor names, or None if it is not one we issued.

    Only the canonical form is accepted: 22 base64url characters whose
    re-encoding is the same string (the last character carries spare bits).
    """
    if not _CURSOR.fullmatch(cursor):
        return None
    # 22 base64url characters always decode to exactly 16 bytes.
    key = uuid.UUID(bytes=base64.urlsafe_b64decode(cursor + "=="))
    return key if encode_cursor(key) == cursor else None


def page_params(
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_PAGE_SIZE,
            description=f"Items per page, 1 to {MAX_PAGE_SIZE}.",
        ),
    ] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[
        str | None,
        Query(
            max_length=_CURSOR_MAX_LENGTH,
            description="`next_cursor` of the previous page; omit it for the first.",
        ),
    ] = None,
) -> PageParams:
    """FastAPI dependency behind `Pagination`.

    Raises:
        RequestValidationError: The cursor is not one this API issued; a
            422 `validation_error` at `query.cursor`, without the input.
    """
    after = None
    if cursor is not None:
        after = decode_cursor(cursor)
        if after is None:
            raise RequestValidationError(
                [
                    {
                        "type": "value_error",
                        "loc": ("query", "cursor"),
                        "msg": "Invalid cursor",
                    }
                ]
            )
    return PageParams(limit=limit, after=after)


# The `limit` and `cursor` query parameters of a list route.
Pagination = Annotated[PageParams, Depends(page_params)]


async def paginate[M](
    db: AsyncSession,
    statement: Select[M],
    *,
    key: InstrumentedAttribute[uuid.UUID],
    page: PageParams,
) -> tuple[list[M], str | None]:
    """Run one page of `statement`, newest first along `key`.

    Args:
        db: The request's session.
        statement: `select(Model)` with the caller's filters; any ordering
            or limit of its own is replaced.
        key: A unique, immutable UUID column of `Model`, normally its
            UUIDv7 primary key (`Model.id`); index it together with the
            filter columns, for example `(owner_id, id)`.
        page: The route's `Pagination`.

    Returns:
        The page's rows and the cursor of the next page, or None after the
        last page.
    """
    if page.after is not None:
        statement = statement.where(key < page.after)
    # One row more than the page tells whether another page follows.
    statement = statement.order_by(None).order_by(key.desc()).limit(page.limit + 1)
    rows = list((await db.scalars(statement)).all())
    if len(rows) <= page.limit:
        return rows, None
    rows = rows[: page.limit]
    last_key: uuid.UUID = getattr(rows[-1], key.key)
    return rows, encode_cursor(last_key)
