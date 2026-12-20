"""`paginate_sorted` on PostgreSQL: every sort pages through every row exactly once.

The admin user list is the real caller (`crud.list_users`, all five sortable
fields). Hypothesis draws the rows (NULLs and ties included) and the sort.

Two properties:

* Paging with a small `limit` along the cursors returns exactly the rows of
  one unpaged query, in its order: the keyset predicate is correct for any
  mix of directions and NULLs.
* That order is the documented one, computed in Python: each key with its
  direction and NULLs last, text without case, then `id` descending. The
  database sorts text by its collation (`en_US.utf8` ignores punctuation at
  the first level), so the generated text compares the same in both:
  fixed-length prefixes of lower-case letters.
"""

import functools
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.core import SortedPageParams, SortKey
from app.core.pagination import decode_sorted_cursor
from app.modules.users import crud
from app.modules.users.schemas import ADMIN_USER_SORT_FIELDS, AdminUserFilters
from tests.helpers import Db, app_of, call_in_app

BASE = datetime(2026, 12, 1, tzinfo=UTC)
NAMES = [a + b for a in "abc" for b in "abc"]


@dataclass(frozen=True)
class Row:
    id: uuid.UUID
    username: str
    email: str
    display_name: str | None
    created_at: datetime
    last_login_at: datetime | None


@st.composite
def rows(draw: st.DrawFn) -> list[Row]:
    names = draw(st.lists(st.sampled_from(NAMES), unique=True, max_size=9))
    result = []
    for name in names:
        upper = draw(st.lists(st.booleans(), min_size=2, max_size=2))
        username = "".join(
            c.upper() if u else c for c, u in zip(name, upper, strict=True)
        )
        result.append(
            Row(
                id=uuid.uuid7(),
                username=username,
                email=f"{name}@t.example",
                display_name=draw(
                    st.sampled_from([None, "aa", "Aa", "ab", "Ba", "bb"])
                ),
                created_at=BASE + timedelta(hours=draw(st.integers(0, 2))),
                last_login_at=draw(
                    st.sampled_from([None, BASE, BASE + timedelta(hours=1)])
                ),
            )
        )
    return result


SORTS = st.lists(
    st.builds(SortKey, st.sampled_from(ADMIN_USER_SORT_FIELDS), st.booleans()),
    max_size=3,
    unique_by=lambda key: key.field,
)


def _value(row: Row, field: str) -> str | datetime | None:
    value: str | datetime | None = getattr(row, field)
    if field in {"username", "display_name"} and isinstance(value, str):
        return value.lower()
    return value


def expected_order(data: Sequence[Row], sort: Sequence[SortKey]) -> list[uuid.UUID]:
    def compare(a: Row, b: Row) -> int:
        for key in sort:
            x, y = _value(a, key.field), _value(b, key.field)
            if x == y:
                continue
            if x is None:
                return 1
            if y is None:
                return -1
            smaller = x < y  # ty: ignore[unsupported-operator]  # same field, same type
            return (1 if smaller else -1) if key.descending else (-1 if smaller else 1)
        return -1 if a.id > b.id else 1

    return [row.id for row in sorted(data, key=functools.cmp_to_key(compare))]


def _insert(db: Db, data: Sequence[Row]) -> None:
    db.execute("DELETE FROM users")
    for row in data:
        db.execute(
            "INSERT INTO users (id, username, email, display_name, is_active, "
            "is_email_verified, is_locked, failed_login_attempts, created_at, "
            "last_login_at) VALUES (:id, :username, :email, :display_name, true, "
            "false, false, 0, :created_at, :last_login_at)",
            id=row.id,
            username=row.username,
            email=row.email,
            display_name=row.display_name,
            created_at=row.created_at,
            last_login_at=row.last_login_at,
        )


def _list(
    client: TestClient, page: SortedPageParams
) -> tuple[list[uuid.UUID], str | None, int | None]:
    factory = app_of(client).state.session_factory

    async def run() -> tuple[list[uuid.UUID], str | None, int | None]:
        async with factory() as db:
            found = await crud.list_users(db, page, AdminUserFilters())
            return [user.id for user in found.rows], found.next_cursor, found.total

    return call_in_app(client, run)


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(data=rows(), sort=SORTS, limit=st.integers(1, 4))
def test_paging_returns_every_row_once_in_the_documented_order(
    client: TestClient, db: Db, data: list[Row], sort: list[SortKey], limit: int
) -> None:
    _insert(db, data)
    keys = tuple(sort)
    everything, last_cursor, total = _list(client, SortedPageParams(1000, keys, None))
    assert last_cursor is None
    assert total == len(data)
    assert everything == expected_order(data, keys)

    paged: list[uuid.UUID] = []
    after = None
    for _ in range(len(data) + 1):
        ids, cursor, page_total = _list(client, SortedPageParams(limit, keys, after))
        assert page_total == len(data)
        assert len(ids) <= limit
        paged.extend(ids)
        if cursor is None:
            break
        decoded = decode_sorted_cursor(cursor, keys)
        assert not isinstance(decoded, str), decoded
        after = decoded

    assert paged == everything
