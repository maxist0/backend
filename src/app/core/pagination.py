"""Keyset pagination for list routes: `Pagination`, `paginate`, `Page` (ADR 0017).

A route may opt into sorting and a total count: `sorted_pagination(...)`,
`paginate_sorted` and `CountedPage` (ADR 0017 amendment of 2026-12-19).
Usage: documentation/module-features.md#listing-with-pagination. The cursor is
not signed: the caller's filters run on every page, so a forged one reaches nothing.
"""

import base64
import json
import re
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Final, NoReturn

from fastapi import Depends, Query
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, Select, and_, func, or_, select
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


# Sorted pagination: a route opts in with `sorted_pagination(...)`, its crud
# calls `paginate_sorted`, and it may answer with `CountedPage`.

SORT_MAX_KEYS: Final = 3
# The hard cap of `sorted_pagination(max_page_size=...)`: one page with a count
# stays a bounded query (OWASP API4).
SORTED_MAX_PAGE_SIZE: Final = 200
# The cursor carries the last row's sort values: three keys of 255 characters
# take up to 3 * 255 * 4 UTF-8 bytes, about 4,100 base64url characters.
SORTED_CURSOR_MAX_LENGTH: Final = 4400
_SORT_MAX_LENGTH: Final = 200
_SORT_FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SORT_KEY = re.compile(r"([a-z][a-z0-9_]{0,63}):(asc|desc)")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_KEY_HEX = re.compile(r"[0-9a-f]{32}")
_SORTED_CURSOR_PARTS: Final = 3
_TAGGED_VALUE_PARTS: Final = 2

# A sort value in a cursor: the column's value of the last row.
type CursorValue = str | int | datetime | None


class CountedPage[T](Page[T]):
    """One page of a list, with the number of rows that match the filters."""

    total: int = Field(
        description="Rows that match the filters, counted again on every page."
    )


@dataclass(frozen=True)
class SortKey:
    """One key of a `sort` parameter: a field of the route's allow-list."""

    field: str
    descending: bool

    def __str__(self) -> str:
        """The key as written in `sort`: `field:asc` or `field:desc`."""
        return f"{self.field}:{'desc' if self.descending else 'asc'}"


@dataclass(frozen=True)
class SortedPageParams:
    """The validated `limit`, `sort` and decoded `cursor` of a sorted list request.

    Attributes:
        limit: Items per page.
        sort: The sort keys; empty for the default order (newest first).
        after: The last row's sort values and key, from the cursor; None on
            the first page.
    """

    limit: int
    sort: tuple[SortKey, ...]
    after: tuple[tuple[CursorValue, ...], uuid.UUID] | None


@dataclass(frozen=True)
class SortColumn:
    """How crud sorts by one field of the allow-list.

    Attributes:
        column: The model's column.
        case_insensitive: Sort by `lower(column)`, as a case-insensitive
            search compares.
    """

    # Any: a column of any type.
    column: InstrumentedAttribute[Any]
    case_insensitive: bool = False

    def expression(self) -> ColumnElement[Any]:
        """The expression `ORDER BY` and the keyset predicate use."""
        if self.case_insensitive:
            return func.lower(self.column, type_=self.column.type)
        return self.column


@dataclass(frozen=True)
class PageRows[M]:
    """What `paginate_sorted` returns: the rows, the next cursor, the count."""

    rows: list[M]
    next_cursor: str | None
    # Only when the caller asked for it.
    total: int | None


def _sort_text(sort: Sequence[SortKey]) -> str:
    return ",".join(str(key) for key in sort)


def _invalid(field: str, message: str) -> NoReturn:
    # Rendered by the validation handler as a 422 at `query.<field>`; the
    # input is never echoed.
    raise RequestValidationError(
        [{"type": "value_error", "loc": ("query", field), "msg": message}]
    )


def parse_sort(
    text: str, allowed: Collection[str], max_keys: int = SORT_MAX_KEYS
) -> tuple[SortKey, ...]:
    """Parse a `sort` parameter: up to `max_keys` comma-separated `field:dir`.

    Raises:
        RequestValidationError: A malformed key, a field outside `allowed`,
            a field twice or too many keys; a 422 at `query.sort`.
    """
    parts = text.split(",")
    if len(parts) > max_keys:
        _invalid("sort", f"At most {max_keys} sort keys")
    keys: list[SortKey] = []
    for part in parts:
        match = _SORT_KEY.fullmatch(part)
        if match is None:
            _invalid("sort", "A sort key is `field:asc` or `field:desc`")
        field, direction = match.groups()
        if field not in allowed:
            _invalid("sort", f"Sortable fields: {', '.join(sorted(allowed))}")
        if any(key.field == field for key in keys):
            _invalid("sort", "Each field may appear once")
        keys.append(SortKey(field, descending=direction == "desc"))
    return tuple(keys)


def _encode_value(value: CursorValue) -> list[Any] | None:
    # Any: a JSON array of a type tag and the value.
    if value is None:
        return None
    if isinstance(value, datetime):
        return ["d", value.isoformat()]
    if isinstance(value, bool):
        raise TypeError("a boolean cannot be a sort value")
    if isinstance(value, int):
        return ["i", value]
    return ["s", value]


def encode_sorted_cursor(
    sort: Sequence[SortKey], values: Sequence[CursorValue], key: uuid.UUID
) -> str:
    """Return the cursor that continues after a row, bound to its sort.

    Raises:
        ValueError: The values make the cursor longer than
            `SORTED_CURSOR_MAX_LENGTH`; sort only by bounded columns.
    """
    payload = json.dumps(
        [_sort_text(sort), [_encode_value(value) for value in values], key.hex],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    cursor = base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode("ascii")
    if len(cursor) > SORTED_CURSOR_MAX_LENGTH:
        raise ValueError("the sort values do not fit into a cursor")
    return cursor


def _decode_value(raw: object) -> tuple[bool, CursorValue]:  # noqa: PLR0911 - one exit per tag
    """Return (valid, value) for one encoded sort value."""
    if raw is None:
        return True, None
    if not isinstance(raw, list) or len(raw) != _TAGGED_VALUE_PARTS:
        return False, None
    tag, value = raw
    if tag == "s" and isinstance(value, str):
        return True, value
    if tag == "i" and isinstance(value, int) and not isinstance(value, bool):
        return True, value
    if tag == "d" and isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return False, None
        return moment.tzinfo is not None, moment
    return False, None


def decode_sorted_cursor(  # noqa: PLR0911 - one exit per refusal
    cursor: str, sort: Sequence[SortKey]
) -> tuple[tuple[CursorValue, ...], uuid.UUID] | str:
    """Decode a sorted cursor this API issued for `sort`.

    Returns:
        The last row's sort values and key, or the reason the cursor is
        refused: not one we issued, or one of another sort.
    """
    invalid = "Invalid cursor"
    if not _BASE64URL.fullmatch(cursor):
        return invalid
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        )
    except ValueError:  # binascii.Error, UnicodeDecodeError, JSONDecodeError
        return invalid
    if not isinstance(payload, list) or len(payload) != _SORTED_CURSOR_PARTS:
        return invalid
    spec, raw_values, raw_key = payload
    if not isinstance(spec, str) or not isinstance(raw_values, list):
        return invalid
    if not isinstance(raw_key, str) or not _KEY_HEX.fullmatch(raw_key):
        return invalid
    if spec != _sort_text(sort):
        return "The cursor belongs to another sort"
    if len(raw_values) != len(sort):
        return invalid
    values: list[CursorValue] = []
    for raw in raw_values:
        valid, value = _decode_value(raw)
        if not valid:
            return invalid
        values.append(value)
    key = uuid.UUID(hex=raw_key)
    # Only the canonical form, so a cursor names exactly one position.
    if encode_sorted_cursor(sort, values, key) != cursor:
        return invalid
    return tuple(values), key


def sorted_pagination(
    *fields: str, max_keys: int = SORT_MAX_KEYS, max_page_size: int = MAX_PAGE_SIZE
) -> Callable[..., SortedPageParams]:
    """A route dependency: `limit`, `cursor` and `sort` over an allow-list.

    Use it as `Annotated[SortedPageParams, Depends(sorted_pagination(...))]`.
    Without `sort` the order is the default of `Pagination`: newest first.
    See documentation/module-features.md#sorting-and-counting.

    Args:
        fields: The fields a client may sort by; crud maps each to a
            `SortColumn`.
        max_keys: How many keys one `sort` may have.
        max_page_size: The largest `limit`, at most `SORTED_MAX_PAGE_SIZE`;
            raise it only for admin lists, where a client asks for big pages.

    Returns:
        The dependency.

    Raises:
        ValueError: A field name that is not lower snake case, or a
            `max_page_size` outside 1 to `SORTED_MAX_PAGE_SIZE`.
    """
    if not 1 <= max_page_size <= SORTED_MAX_PAGE_SIZE:
        raise ValueError(
            f"max_page_size must be 1 to {SORTED_MAX_PAGE_SIZE}, got {max_page_size}"
        )
    for field in fields:
        if not _SORT_FIELD.fullmatch(field):
            raise ValueError(f"sort field {field!r} is not lower snake case")
    allowed = frozenset(fields)
    names = ", ".join(f"`{field}`" for field in fields)
    sort_description = (
        f"Up to {max_keys} comma-separated keys `field:asc` or `field:desc`, "
        f"the first sorting first; fields: {names}. Empty values sort last in "
        "both directions; text sorts ignore case. Without it, newest first. "
        "A cursor works only with the `sort` it came with."
    )

    def sorted_page_params(
        limit: Annotated[
            int,
            Query(
                ge=1,
                le=max_page_size,
                description=f"Items per page, 1 to {max_page_size}.",
            ),
        ] = DEFAULT_PAGE_SIZE,
        cursor: Annotated[
            str | None,
            Query(
                max_length=SORTED_CURSOR_MAX_LENGTH,
                description=(
                    "`next_cursor` of the previous page; omit it for the first."
                ),
            ),
        ] = None,
        sort: Annotated[
            str | None,
            Query(
                min_length=1, max_length=_SORT_MAX_LENGTH, description=sort_description
            ),
        ] = None,
    ) -> SortedPageParams:
        keys = parse_sort(sort, allowed, max_keys) if sort is not None else ()
        after = None
        if cursor is not None:
            decoded = decode_sorted_cursor(cursor, keys)
            if isinstance(decoded, str):
                _invalid("cursor", decoded)
            after = decoded
        return SortedPageParams(limit=limit, sort=keys, after=after)

    return sorted_page_params


def _after(
    expressions: Sequence[tuple[ColumnElement[Any], bool]],
    values: Sequence[CursorValue],
    key: InstrumentedAttribute[uuid.UUID],
    after_key: uuid.UUID,
) -> ColumnElement[bool]:
    """The rows after the cursor's row in `ORDER BY expr NULLS LAST..., key DESC`.

    An OR chain, one branch per key: the earlier keys equal (`IS NULL` for a
    NULL), this one beyond. NULLs sort last in both directions, so after a
    NULL no value of that key follows, and after a value the larger (for a
    descending key the smaller) values and the NULLs do. A row comparison
    `(a, b) > (x, y)` would be shorter, but it is wrong for mixed directions
    and for NULLs.
    """
    branches: list[ColumnElement[bool]] = []
    equal: list[ColumnElement[bool]] = []
    for (expression, descending), value in zip(expressions, values, strict=True):
        if value is None:
            equal.append(expression.is_(None))
            continue
        beyond = expression < value if descending else expression > value
        branches.append(and_(*equal, or_(beyond, expression.is_(None))))
        equal.append(expression == value)
    branches.append(and_(*equal, key < after_key))
    return or_(*branches)


async def paginate_sorted[M](
    db: AsyncSession,
    statement: Select[M],
    *,
    key: InstrumentedAttribute[uuid.UUID],
    page: SortedPageParams,
    columns: Mapping[str, SortColumn],
    count: bool = False,
) -> PageRows[M]:
    """Run one page of `statement` in the requested sort, keyset only.

    `ORDER BY` the sort keys, each `NULLS LAST`, then `key DESC` as the
    unique tiebreaker; without sort keys `key DESC` alone (newest first).
    See documentation/module-features.md#sorting-and-counting.

    Args:
        db: The request's session.
        statement: `select(Model)` with the caller's filters; any ordering
            or limit of its own is replaced.
        key: A unique, immutable UUID column of `Model`, normally `Model.id`.
        page: The route's `sorted_pagination` parameters.
        columns: Every field of the route's allow-list to its `SortColumn`.
        count: Also count the rows that match the filters (one more query).

    Returns:
        The page's rows, the next cursor (None after the last page) and the
        count (None unless asked for).

    Raises:
        ValueError: A sort field without a `SortColumn` (a programming error).
        RequestValidationError: A cursor value of the wrong type for its
            column; a 422 at `query.cursor`.
    """
    missing = {sort_key.field for sort_key in page.sort} - columns.keys()
    if missing:
        raise ValueError(f"no SortColumn for {sorted(missing)}")
    sort_columns = [columns[sort_key.field] for sort_key in page.sort]
    expressions = [
        (column.expression(), sort_key.descending)
        for column, sort_key in zip(sort_columns, page.sort, strict=True)
    ]
    total = None
    if count:
        counted = select(func.count()).select_from(statement.order_by(None).subquery())
        total = int(await db.scalar(counted) or 0)
    if page.after is not None:
        values, after_key = page.after
        for column, value in zip(sort_columns, values, strict=True):
            python_type = column.column.type.python_type
            if value is not None and not isinstance(value, python_type):
                _invalid("cursor", "Invalid cursor")
        statement = statement.where(_after(expressions, values, key, after_key))
    order = [
        expression.desc().nulls_last() if descending else expression.asc().nulls_last()
        for expression, descending in expressions
    ]
    # Any: the model plus one column per sort key.
    ordered: Select[Any] = (
        statement.add_columns(*(expression for expression, _ in expressions))
        .order_by(None)
        .order_by(*order, key.desc())
        .limit(page.limit + 1)
    )
    result = (await db.execute(ordered)).all()
    rows: list[M] = [row[0] for row in result]
    if len(result) <= page.limit:
        return PageRows(rows, None, total)
    last = result[page.limit - 1]
    last_key: uuid.UUID = getattr(last[0], key.key)
    cursor = encode_sorted_cursor(page.sort, tuple(last[1:]), last_key)
    return PageRows(rows[: page.limit], cursor, total)
