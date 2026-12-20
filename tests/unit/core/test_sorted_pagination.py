"""Sorted pagination without a database: `sort`, the sorted cursor, 422 locations.

The keyset query (`paginate_sorted`) runs on PostgreSQL in
`tests/integration/core/test_sorted_pagination.py`.
"""

import base64
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any

import pytest
from fastapi import APIRouter, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st

from app import main
from app.core import (
    CountedPage,
    SortedPageParams,
    SortKey,
    sorted_pagination,
)
from app.core.pagination import (
    SORTED_CURSOR_MAX_LENGTH,
    CursorValue,
    decode_sorted_cursor,
    encode_sorted_cursor,
    parse_sort,
)
from app.modules.users.crud.users import ADMIN_USER_SORT_COLUMNS
from app.modules.users.schemas import ADMIN_USER_SORT_FIELDS
from tests.helpers import SettingsFactory, new_test_client

URL = "/probe-sorted-pages"
FIELDS = ("name", "seen_at", "rank")
KEY = uuid.UUID("019abcde-f012-7345-8678-9abcdef01234")


def _probe_router() -> APIRouter:
    router = APIRouter()
    probe_pagination = Annotated[SortedPageParams, Depends(sorted_pagination(*FIELDS))]

    @router.get(URL, summary="Echo the sorted pagination")
    async def echo(page: probe_pagination) -> CountedPage[str]:
        return CountedPage[str](
            items=[str(key) for key in page.sort],
            next_cursor=None,
            total=page.limit,
        )

    return router


@pytest.fixture
def probe_client(settings_factory: SettingsFactory) -> TestClient:
    app = main.create_app(settings_factory())
    app.include_router(_probe_router())
    return new_test_client(app, raise_server_exceptions=False)


def _loc(client: TestClient, **query: str) -> list[Any]:
    r = client.get(URL, params=query)
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "validation_error"
    return [error["field"] for error in r.json()["errors"]]


class TestParseSort:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("name:asc", [SortKey("name", descending=False)]),
            (
                "seen_at:desc,name:asc",
                [
                    SortKey("seen_at", descending=True),
                    SortKey("name", descending=False),
                ],
            ),
            (
                "rank:desc,seen_at:asc,name:desc",
                ["rank:desc", "seen_at:asc", "name:desc"],
            ),
        ],
    )
    def test_valid_keys(self, text: str, expected: list[object]) -> None:
        keys = parse_sort(text, FIELDS)

        assert [str(key) for key in keys] == [str(item) for item in expected]

    @pytest.mark.parametrize(
        "text",
        [
            "name",
            "name:up",
            "name:ASC",
            "Name:asc",
            "secret:asc",
            "name:asc,",
            ",name:asc",
            "name:asc,name:desc",
            "name:asc,seen_at:asc,rank:asc,name:desc",
            "name:asc rank:asc",
        ],
    )
    def test_invalid_keys_are_422_at_query_sort(self, text: str) -> None:
        with pytest.raises(RequestValidationError) as raised:
            parse_sort(text, FIELDS)

        [error] = raised.value.errors()
        assert error["loc"] == ("query", "sort")

    def test_a_field_name_outside_snake_case_is_a_programming_error(self) -> None:
        with pytest.raises(ValueError, match="snake case"):
            sorted_pagination("Name")


_VALUES = st.one_of(
    st.none(),
    st.text(max_size=40),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.datetimes(
        min_value=datetime(1970, 1, 2),  # noqa: DTZ001 - made aware by `timezones`
        timezones=st.sampled_from([UTC, timezone(timedelta(hours=2))]),
    ),
)
_SORTS = st.lists(
    st.builds(SortKey, st.sampled_from(FIELDS), st.booleans()),
    max_size=3,
    unique_by=lambda key: key.field,
)


class TestCursor:
    @given(_SORTS, st.data(), st.uuids())
    def test_every_cursor_decodes_to_its_values(
        self, sort: list[SortKey], data: st.DataObject, key: uuid.UUID
    ) -> None:
        values = data.draw(st.lists(_VALUES, min_size=len(sort), max_size=len(sort)))

        cursor = encode_sorted_cursor(sort, values, key)

        assert decode_sorted_cursor(cursor, sort) == (tuple(values), key)

    def test_a_cursor_of_another_sort_is_refused(self) -> None:
        cursor = encode_sorted_cursor([SortKey("name", descending=False)], ["x"], KEY)

        assert decode_sorted_cursor(cursor, [SortKey("name", descending=True)]) == (
            "The cursor belongs to another sort"
        )
        assert decode_sorted_cursor(cursor, []) == "The cursor belongs to another sort"

    @given(st.text(max_size=200))
    def test_any_text_is_refused_or_canonical(self, text: str) -> None:
        decoded = decode_sorted_cursor(text, [SortKey("name", descending=False)])

        if not isinstance(decoded, str):
            values, key = decoded
            assert (
                encode_sorted_cursor([SortKey("name", descending=False)], values, key)
                == text
            )

    @pytest.mark.parametrize(
        "payload",
        [
            '["name:asc",[["s","x"]],"019abcde"]',
            f'["name:asc",[["b",true]],"{KEY.hex}"]',
            f'["name:asc",[["i",true]],"{KEY.hex}"]',
            f'["name:asc",[["d","2026-01-01T00:00:00"]],"{KEY.hex}"]',
            f'["name:asc",[["d","yesterday"]],"{KEY.hex}"]',
            f'["name:asc",[],"{KEY.hex}"]',
            f'["name:asc",[["s","x"]],"{KEY.hex.upper()}"]',
            '{"s":"name:asc"}',
            "[1,2,3]",
        ],
        ids=[
            "short-key",
            "unknown-tag",
            "boolean",
            "naive-time",
            "no-time",
            "no-values",
            "upper-hex",
            "object",
            "numbers",
        ],
    )
    def test_malformed_payloads_are_refused(self, payload: str) -> None:
        cursor = base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode()

        assert (
            decode_sorted_cursor(cursor, [SortKey("name", descending=False)])
            == "Invalid cursor"
        )

    def test_a_padded_cursor_is_refused(self) -> None:
        cursor = encode_sorted_cursor([SortKey("name", descending=False)], ["x"], KEY)

        assert decode_sorted_cursor(
            cursor + "==", [SortKey("name", descending=False)]
        ) == ("Invalid cursor")

    def test_three_long_values_fit_into_the_bound(self) -> None:
        """Three keys of 255 four-byte characters, the longest a route allows."""
        values: list[CursorValue] = ["\U0001f600" * 255] * 3
        sort = [SortKey(field, descending=True) for field in FIELDS]

        cursor = encode_sorted_cursor(sort, values, KEY)

        assert len(cursor) <= SORTED_CURSOR_MAX_LENGTH
        assert decode_sorted_cursor(cursor, sort) == (tuple(values), KEY)

    def test_a_boolean_is_no_sort_value(self) -> None:
        with pytest.raises(TypeError):
            encode_sorted_cursor([SortKey("name", descending=False)], [True], KEY)


class TestRoute:
    def test_without_sort_the_default_order(self, probe_client: TestClient) -> None:
        r = probe_client.get(URL)

        assert r.status_code == 200
        assert r.json() == {"items": [], "next_cursor": None, "total": 20}

    def test_the_sort_reaches_the_route(self, probe_client: TestClient) -> None:
        r = probe_client.get(URL, params={"sort": "seen_at:desc,name:asc"})

        assert r.json()["items"] == ["seen_at:desc", "name:asc"]

    @pytest.mark.parametrize("sort", ["", "secret:asc", "name", "x" * 201])
    def test_a_bad_sort_is_422_at_query_sort(
        self, probe_client: TestClient, sort: str
    ) -> None:
        assert _loc(probe_client, sort=sort) == ["query.sort"]

    def test_a_cursor_of_another_sort_is_422_at_query_cursor(
        self, probe_client: TestClient
    ) -> None:
        cursor = encode_sorted_cursor([SortKey("name", descending=False)], ["x"], KEY)

        assert _loc(probe_client, sort="name:desc", cursor=cursor) == ["query.cursor"]
        assert _loc(probe_client, cursor=cursor) == ["query.cursor"]

    def test_a_matching_cursor_passes(self, probe_client: TestClient) -> None:
        cursor = encode_sorted_cursor([SortKey("name", descending=False)], ["x"], KEY)

        r = probe_client.get(URL, params={"sort": "name:asc", "cursor": cursor})

        assert r.status_code == 200, r.text

    def test_the_input_is_never_echoed(self, probe_client: TestClient) -> None:
        r = probe_client.get(URL, params={"sort": "leak_me:asc"})

        assert "leak_me" not in r.text


class TestMaxPageSize:
    def test_the_default_limit_cap_is_the_global_one(
        self, probe_client: TestClient
    ) -> None:
        assert probe_client.get(URL, params={"limit": "100"}).status_code == 200
        assert _loc(probe_client, limit="101") == ["query.limit"]

    def test_a_route_can_raise_the_cap(self, settings_factory: SettingsFactory) -> None:
        router = APIRouter()
        big = Annotated[
            SortedPageParams, Depends(sorted_pagination(*FIELDS, max_page_size=200))
        ]

        @router.get(URL, summary="Echo the limit")
        async def echo(page: big) -> CountedPage[str]:
            return CountedPage[str](items=[], next_cursor=None, total=page.limit)

        app = main.create_app(settings_factory())
        app.include_router(router)
        client = new_test_client(app, raise_server_exceptions=False)

        assert client.get(URL, params={"limit": "200"}).json()["total"] == 200
        assert _loc(client, limit="201") == ["query.limit"]

    @pytest.mark.parametrize("size", [0, 201])
    def test_a_cap_outside_the_hard_bound_is_refused(self, size: int) -> None:
        with pytest.raises(ValueError, match="max_page_size"):
            sorted_pagination(*FIELDS, max_page_size=size)


def test_the_admin_user_list_maps_every_sort_field_to_a_column() -> None:
    assert set(ADMIN_USER_SORT_COLUMNS) == set(ADMIN_USER_SORT_FIELDS)
