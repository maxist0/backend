"""`paginate`: keyset pages on PostgreSQL, newest first, stable under writes.

The probe route lists rows of the existing `users` table with a filter (the
email domain), as a module's crud function would with its ownership filter.
It uses only the public interface: `Pagination`, `paginate`, `Page`.
"""

import uuid
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import APIRouter, FastAPI, Query
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import select

from app.core import DbSession, Page, Pagination, get_settings, paginate
from app.modules.users import User
from tests.helpers import Db, new_test_client

URL = "/api/v1/probe-pages/users"
DOMAIN = "listed.example"
OTHER_DOMAIN = "other.example"


class ProbeUser(BaseModel):
    """A listed user."""

    id: str
    username: str


probe = APIRouter(prefix="/probe-pages", tags=["probe"])


@probe.get("/users", summary="List users of one email domain")
async def list_users(
    db: DbSession, page: Pagination, domain: Annotated[str, Query(max_length=64)]
) -> Page[ProbeUser]:
    """The users whose address ends with `@<domain>`, newest first."""
    users, next_cursor = await paginate(
        db,
        select(User).where(User.email.endswith(f"@{domain}")),
        key=User.id,
        page=page,
    )
    return Page[ProbeUser](
        items=[ProbeUser(id=str(u.id), username=u.username) for u in users],
        next_cursor=next_cursor,
    )


@pytest.fixture
def probe_client(app: FastAPI) -> Iterator[TestClient]:
    app.include_router(probe, prefix=get_settings().API_PREFIX)
    with new_test_client(app) as client:
        yield client


def _insert_users(db: Db, count: int, domain: str = DOMAIN) -> list[str]:
    """Insert `count` users with UUIDv7 ids; return the ids, oldest first."""
    ids = [str(uuid.uuid7()) for _ in range(count)]
    for user_id in ids:
        name = f"u{user_id.replace('-', '')}"
        db.execute(
            "INSERT INTO users (id, username, email, is_active, is_email_verified, "
            "is_locked, failed_login_attempts) "
            "VALUES (:id, :name, :email, true, false, false, 0)",
            id=user_id,
            name=name,
            email=f"{name}@{domain}",
        )
    return ids


def _page(
    client: TestClient, cursor: str | None = None, limit: int | None = None
) -> tuple[list[str], str | None]:
    params: dict[str, str | int] = {"domain": DOMAIN}
    if cursor is not None:
        params["cursor"] = cursor
    if limit is not None:
        params["limit"] = limit
    r = client.get(URL, params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    return [item["id"] for item in body["items"]], body["next_cursor"]


def _all_pages(client: TestClient, limit: int | None = None) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        ids, cursor = _page(client, cursor, limit)
        pages.append(ids)
        if cursor is None:
            return pages


def test_45_rows_come_in_pages_of_20_20_and_5_newest_first(
    probe_client: TestClient, db: Db
) -> None:
    ids = _insert_users(db, 45)

    pages = _all_pages(probe_client)

    assert [len(page) for page in pages] == [20, 20, 5]
    assert [i for page in pages for i in page] == ids[::-1]


def test_an_exact_multiple_ends_without_an_empty_page(
    probe_client: TestClient, db: Db
) -> None:
    _insert_users(db, 40)

    assert [len(page) for page in _all_pages(probe_client)] == [20, 20]


def test_the_limit_sets_the_page_size(probe_client: TestClient, db: Db) -> None:
    _insert_users(db, 10)

    assert [len(page) for page in _all_pages(probe_client, limit=4)] == [4, 4, 2]


def test_an_empty_list_is_one_empty_page(probe_client: TestClient) -> None:
    assert _page(probe_client) == ([], None)


def test_rows_inserted_between_pages_cause_no_duplicates_or_gaps(
    probe_client: TestClient, db: Db
) -> None:
    ids = _insert_users(db, 45)
    first, cursor = _page(probe_client)

    _insert_users(db, 5)  # newer than every listed row
    rest: list[str] = []
    while cursor is not None:
        ids_page, cursor = _page(probe_client, cursor)
        rest.extend(ids_page)

    assert first + rest == ids[::-1]


def test_deleting_the_cursor_row_between_pages_still_continues(
    probe_client: TestClient, db: Db
) -> None:
    ids = _insert_users(db, 45)
    first, cursor = _page(probe_client)

    db.execute("DELETE FROM users WHERE id = :id", id=first[-1])
    second, _ = _page(probe_client, cursor)

    assert second == ids[::-1][20:40]


def test_the_statements_filter_holds_on_every_page(
    probe_client: TestClient, db: Db
) -> None:
    """Rows outside the filter never appear, whatever the cursor says."""
    listed: list[str] = []
    for _ in range(5):
        listed += _insert_users(db, 5)
        _insert_users(db, 3, domain=OTHER_DOMAIN)

    pages = _all_pages(probe_client, limit=10)

    assert [i for page in pages for i in page] == listed[::-1]
