"""The admin's lookup of organizations: `GET /admin/organizations` and one by id.

Both need an admin access token and `organizations:organization.read`
(admin, support), member or not. Organizations are written as the owner
(`insert_organization`); the table has no row-level security.
"""

import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    bearer,
    forge_access_token,
    forge_admin_access_token,
    insert_organization,
    insert_platform_role,
    jwt_secret,
    register_ok,
    user_id_of,
)

ADMIN_ORGS = "/api/v1/admin/organizations"


@dataclass(frozen=True)
class Staff:
    """A registered user with an admin token of a fresh step-up."""

    id: str
    token: str


def _staff(client: TestClient, db: Db, username: str, role: str | None) -> Staff:
    register_ok(client, username=username)
    user_id = user_id_of(db, username)
    if role is not None:
        insert_platform_role(db, user_id, role)
    return Staff(user_id, forge_admin_access_token(user_id))


@pytest.fixture
def admin(client: TestClient, db: Db) -> Staff:
    return _staff(client, db, "root", "admin")


def _get(
    client: TestClient,
    who: Staff,
    path: str = ADMIN_ORGS,
    **params: Any,  # noqa: ANN401 - query values of any type
) -> Response:
    return client.get(path, params=params, headers=bearer(who.token))


def _names(r: Response) -> list[str]:
    assert r.status_code == 200, r.text
    return [item["name"] for item in r.json()["items"]]


class TestList:
    def test_it_lists_every_organization_newest_first_with_a_total(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        first = insert_organization(db, admin.id, "Acme")
        insert_organization(db, admin.id, "Globex")

        r = _get(client, admin)

        assert _names(r) == ["Globex", "Acme"]
        body = r.json()
        assert (body["total"], body["next_cursor"]) == (2, None)
        item = body["items"][1]
        assert set(item) == {"id", "name", "created_at", "updated_at"}
        assert item["id"] == first

    def test_q_finds_a_part_of_the_name_without_case(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        for name in ("Acme Corp", "ACME Labs", "Globex", "100% Real"):
            insert_organization(db, admin.id, name)

        assert sorted(_names(_get(client, admin, q="acme"))) == [
            "ACME Labs",
            "Acme Corp",
        ]
        assert _names(_get(client, admin, q="%")) == ["100% Real"]
        assert _get(client, admin, q="me l").json()["total"] == 1
        assert _names(_get(client, admin, q="nothing")) == []

    def test_the_admin_need_not_be_a_member(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        other = _staff(client, db, "founder", None)
        insert_organization(db, other.id, "Theirs")

        assert _names(_get(client, admin)) == ["Theirs"]

    def test_pages_follow_the_cursor_in_the_requested_sort(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        for name in ("delta", "Alpha", "charlie", "Bravo", "echo"):
            insert_organization(db, admin.id, name)

        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            params: dict[str, Any] = {"limit": 2, "sort": "name:asc"}
            if cursor:
                params["cursor"] = cursor
            r = _get(client, admin, **params)
            seen += _names(r)
            pages += 1
            assert r.json()["total"] == 5
            cursor = r.json()["next_cursor"]
            if cursor is None:
                break

        assert (seen, pages) == (["Alpha", "Bravo", "charlie", "delta", "echo"], 3)

    @pytest.mark.parametrize(
        "params",
        [
            {"q": ""},
            {"q": "x" * 101},
            {"limit": 0},
            {"limit": 201},
            {"sort": "member_count:asc"},
            {"cursor": "forged"},
        ],
        ids=["q-empty", "q-long", "limit-low", "limit-high", "sort", "cursor"],
    )
    def test_a_bad_query_is_a_422(
        self, client: TestClient, admin: Staff, params: dict[str, Any]
    ) -> None:
        assert_problem(_get(client, admin, **params), 422, "validation_error")


class TestDetail:
    def test_it_shows_one_organization(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        org = insert_organization(db, admin.id, "Acme")

        r = _get(client, admin, f"{ADMIN_ORGS}/{org}")

        assert r.status_code == 200, r.text
        assert (r.json()["id"], r.json()["name"]) == (org, "Acme")
        assert r.json() == _get(client, admin).json()["items"][0]

    def test_an_unknown_organization_is_a_404(
        self, client: TestClient, admin: Staff
    ) -> None:
        r = _get(client, admin, f"{ADMIN_ORGS}/{uuid.uuid4()}")

        assert_problem(r, 404, "organization_not_found")

    def test_an_id_that_is_no_uuid_is_a_422(
        self, client: TestClient, admin: Staff
    ) -> None:
        assert_problem(
            _get(client, admin, f"{ADMIN_ORGS}/nope"), 422, "validation_error"
        )


class TestAccess:
    @pytest.fixture
    def paths(self, db: Db, admin: Staff) -> list[str]:
        return [ADMIN_ORGS, f"{ADMIN_ORGS}/{insert_organization(db, admin.id)}"]

    def test_without_a_token_it_is_a_401(
        self, client: TestClient, paths: list[str]
    ) -> None:
        for path in paths:
            assert_problem(client.get(path), 401, "unauthorized")

    def test_a_token_of_the_public_api_is_a_401(
        self, client: TestClient, admin: Staff, paths: list[str]
    ) -> None:
        public = forge_access_token(admin.id, secret=jwt_secret(), amr=["pwd", "mfa"])

        for path in paths:
            assert client.get(path, headers=bearer(public)).status_code == 401

    def test_without_a_platform_role_it_is_a_403(
        self, client: TestClient, db: Db, paths: list[str]
    ) -> None:
        nobody = _staff(client, db, "nobody", None)

        for path in paths:
            assert_problem(_get(client, nobody, path), 403, "permission_denied")

    def test_support_may_look_up(
        self, client: TestClient, db: Db, paths: list[str]
    ) -> None:
        helper = _staff(client, db, "helper", "support")

        for path in paths:
            assert _get(client, helper, path).status_code == 200
