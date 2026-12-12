"""`Pagination` and the cursor: bounds, opaque cursors, 422 at `query.cursor`.

The probe route reads `Pagination` and echoes it; no database is needed.
The keyset query itself (`paginate`) is tested in
`tests/integration/core/test_pagination.py`.
"""

import uuid
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from app import main
from app.core import Page, Pagination
from app.core.pagination import decode_cursor, encode_cursor
from tests.helpers import SettingsFactory, new_test_client

URL = "/probe-pages"


class ProbeItem(BaseModel):
    """One echoed value."""

    limit: int
    after: str | None


def _probe_router() -> APIRouter:
    router = APIRouter()

    @router.get(URL, summary="Echo the pagination")
    async def echo(page: Pagination) -> Page[ProbeItem]:
        after = str(page.after) if page.after is not None else None
        return Page[ProbeItem](
            items=[ProbeItem(limit=page.limit, after=after)], next_cursor=None
        )

    return router


@pytest.fixture
def probe_client(settings_factory: SettingsFactory) -> TestClient:
    app = main.create_app(settings_factory())
    app.include_router(_probe_router())
    return new_test_client(app, raise_server_exceptions=False)


def _echo(client: TestClient, **query: str) -> dict[str, Any]:
    r = client.get(URL, params=query)
    assert r.status_code == 200, r.text
    item: dict[str, Any] = r.json()["items"][0]
    return item


class TestCursor:
    @pytest.mark.parametrize("key", [uuid.uuid7(), uuid.uuid4(), uuid.UUID(int=0)])
    def test_round_trip(self, key: uuid.UUID) -> None:
        cursor = encode_cursor(key)

        assert len(cursor) == 22
        assert decode_cursor(cursor) == key

    @pytest.mark.parametrize(
        "cursor",
        [
            "!" * 22,
            "A" * 21,
            "A" * 23,
            "A" * 22 + "==",
            encode_cursor(uuid.UUID(int=0))[:-1] + "B",
            "",
        ],
        ids=[
            "not_base64url",
            "too_short",
            "too_long",
            "padding",
            "not_canonical",
            "empty",
        ],
    )
    def test_anything_else_is_no_cursor(self, cursor: str) -> None:
        assert decode_cursor(cursor) is None

    @given(st.uuids())
    def test_every_key_round_trips(self, key: uuid.UUID) -> None:
        assert decode_cursor(encode_cursor(key)) == key

    @given(st.text(max_size=64) | st.from_regex(r"[A-Za-z0-9_-]{22}", fullmatch=True))
    def test_any_text_is_a_canonical_cursor_or_none(self, cursor: str) -> None:
        """Never raises; whatever it accepts is exactly the cursor we issue."""
        key = decode_cursor(cursor)

        assert key is None or encode_cursor(key) == cursor


class TestParameters:
    def test_defaults_to_the_first_page_of_20(self, probe_client: TestClient) -> None:
        assert _echo(probe_client) == {"limit": 20, "after": None}

    def test_a_cursor_names_the_row_to_continue_after(
        self, probe_client: TestClient
    ) -> None:
        key = uuid.uuid7()

        echoed = _echo(probe_client, cursor=encode_cursor(key), limit="100")

        assert echoed == {"limit": 100, "after": str(key)}

    @pytest.mark.parametrize("limit", ["0", "101", "x"])
    def test_a_limit_out_of_bounds_is_422_at_query_limit(
        self, probe_client: TestClient, limit: str
    ) -> None:
        r = probe_client.get(URL, params={"limit": limit})

        assert r.status_code == 422
        assert [e["field"] for e in r.json()["errors"]] == ["query.limit"]

    @pytest.mark.parametrize(
        "cursor",
        ["!" * 22, "A" * 21, "A" * 22 + "==", "secret-looking-value-1"],
        ids=["not_base64url", "too_short", "padding", "wrong_value"],
    )
    def test_a_malformed_cursor_is_422_at_query_cursor_without_the_input(
        self, probe_client: TestClient, cursor: str
    ) -> None:
        """Raised in the dependency, rendered like FastAPI's own 422."""
        r = probe_client.get(URL, params={"cursor": cursor})

        assert r.status_code == 422
        body = r.json()
        assert body["code"] == "validation_error"
        assert body["errors"] == [
            {
                "field": "query.cursor",
                "code": "value_error",
                "message": "Invalid cursor",
            }
        ]
        assert cursor not in r.text

    def test_an_overlong_cursor_is_422_at_query_cursor(
        self, probe_client: TestClient
    ) -> None:
        r = probe_client.get(URL, params={"cursor": "A" * 65})

        assert r.status_code == 422
        assert [e["field"] for e in r.json()["errors"]] == ["query.cursor"]


class TestOpenApi:
    def test_the_route_documents_both_parameters_and_the_page(
        self, probe_client: TestClient
    ) -> None:
        doc = probe_client.get("/openapi.json").json()
        operation = doc["paths"][URL]["get"]
        params = {p["name"]: p for p in operation["parameters"]}

        assert set(params) == {"limit", "cursor"}
        assert all(p["in"] == "query" and not p["required"] for p in params.values())
        limit = params["limit"]["schema"]
        assert (limit["type"], limit["minimum"], limit["maximum"]) == (
            "integer",
            1,
            100,
        )
        assert limit["default"] == 20
        assert params["cursor"]["schema"]["anyOf"] == [
            {"type": "string", "maxLength": 64},
            {"type": "null"},
        ]
        response = operation["responses"]["200"]["content"]["application/json"]
        assert response["schema"]["$ref"] == "#/components/schemas/Page_ProbeItem_"
        page = doc["components"]["schemas"]["Page_ProbeItem_"]
        assert set(page["properties"]) == {"items", "next_cursor"}
        assert set(page["required"]) == {"items", "next_cursor"}
