"""Who may call the admin routes of the permissions module.

Every route needs a valid access token. Every route but `/me` also needs a
platform permission held right now, and a session that signed in with a second
factor (`amr` contains `mfa`). Until the admin session exists (Roadmap M2.6)
the routes sit behind `admin_access`, which refuses everything with 404.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    PERMISSIONS_ADMIN,
    PLATFORM_ROLE_ASSIGNMENTS,
    CapturedEmails,
    Db,
    assert_problem,
    bearer,
    enrol_totp,
    forge_access_token,
    forge_mfa_access_token,
    insert_platform_role,
    jwt_secret,
    mfa_step,
    next_totp_code,
    password_step,
    register_verified,
    user_id_of,
)
from tests.integration.modules.permissions.conftest import PersonFactory

ME = f"{PERMISSIONS_ADMIN}/me"
CATALOGUE = f"{PERMISSIONS_ADMIN}/catalogue"
LIST = PLATFORM_ROLE_ASSIGNMENTS
GRANT_BODY = {"user_id": str(uuid.uuid4()), "role": "admin"}
REVOKE = f"{PLATFORM_ROLE_ASSIGNMENTS}/{uuid.uuid4()}/revoke"

type Route = tuple[str, str, dict[str, object] | None]

ALL_ROUTES: list[Route] = [
    ("GET", ME, None),
    ("GET", CATALOGUE, None),
    ("GET", LIST, None),
    ("POST", LIST, GRANT_BODY),
    ("POST", REVOKE, {}),
]
# Every route that checks a permission; `/me` only needs a signed-in user.
GUARDED: list[Route] = ALL_ROUTES[1:]
READ_ROUTES: list[Route] = GUARDED[:2]
ASSIGN_ROUTES: list[Route] = GUARDED[2:]


def _call(client: TestClient, route: Route, token: str | None) -> Response:
    method, path, body = route
    return client.request(
        method, path, json=body, headers=bearer(token) if token else {}
    )


def _ids(routes: list[Route]) -> list[str]:
    names = {ME: "me", CATALOGUE: "catalogue", LIST: "list", REVOKE: "revoke"}
    return [
        "grant" if method == "POST" and path == LIST else names[path]
        for method, path, _ in routes
    ]


@pytest.mark.usefixtures("open_admin")
class TestAuthentication:
    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_no_token_is_refused(self, client: TestClient, route: Route) -> None:
        r = _call(client, route, None)

        assert r.status_code == 401, r.text
        assert r.headers["content-type"] == "application/problem+json"
        assert r.headers["www-authenticate"].startswith("Bearer")

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    @pytest.mark.parametrize("token", ["garbage", "a.b.c", "Bearer"])
    def test_an_invalid_token_is_refused(
        self, client: TestClient, route: Route, token: str
    ) -> None:
        assert _call(client, route, token).status_code == 401

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_an_expired_token_is_refused_even_for_a_role_holder(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        past = datetime.now(UTC) - timedelta(hours=1)
        token = forge_access_token(
            root.id,
            secret=jwt_secret(),
            amr=["pwd", "otp", "mfa"],
            iat=past,
            nbf=past,
            exp=past + timedelta(minutes=5),
        )

        assert _call(client, route, token).status_code == 401

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_a_token_signed_with_another_key_is_refused(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        token = forge_access_token(root.id, secret="x" * 64, amr=["pwd", "otp", "mfa"])

        assert _call(client, route, token).status_code == 401

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_a_token_of_an_unknown_user_is_refused(
        self, client: TestClient, route: Route
    ) -> None:
        assert (
            _call(client, route, forge_mfa_access_token(str(uuid.uuid4()))).status_code
            == 401
        )


@pytest.mark.usefixtures("open_admin")
class TestPermission:
    @pytest.mark.parametrize("route", GUARDED, ids=_ids(GUARDED))
    def test_a_user_without_a_role_is_refused(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        nobody = person("nobody")

        r = _call(client, route, nobody.token)

        assert_problem(r, 403, "permission_denied")
        assert r.headers["content-type"] == "application/problem+json"
        assert r.json()["request_id"] == r.headers["X-Request-ID"]

    @pytest.mark.parametrize("route", GUARDED, ids=_ids(GUARDED))
    def test_without_a_role_the_answer_does_not_depend_on_the_second_factor(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        """Whoever holds nothing learns nothing about MFA from the answer."""
        nobody = person("nobody")
        password_only = forge_access_token(nobody.id, secret=jwt_secret(), amr=["pwd"])

        r = _call(client, route, password_only)

        assert_problem(r, 403, "permission_denied")

    @pytest.mark.parametrize("route", GUARDED, ids=_ids(GUARDED))
    @pytest.mark.parametrize("role", ["superadmin", "admin", "support"])
    def test_a_holder_without_a_second_factor_is_refused(
        self, client: TestClient, person: PersonFactory, route: Route, role: str
    ) -> None:
        """Platform permissions count only in a session that proved a second factor."""
        holder = person("holder", role)
        password_only = forge_access_token(holder.id, secret=jwt_secret(), amr=["pwd"])

        r = _call(client, route, password_only)

        # `assign` routes: a role without it is refused on the permission first.
        if route in ASSIGN_ROUTES and role != "superadmin":
            assert_problem(r, 403, "permission_denied")
        else:
            assert_problem(r, 403, "mfa_required")
        assert r.headers["content-type"] == "application/problem+json"
        assert r.json()["request_id"] == r.headers["X-Request-ID"]

    @pytest.mark.parametrize(
        "shape",
        [
            ("1 hour", None, False),
            ("-2 hours", "-1 hour", False),
            ("-1 hour", None, True),
        ],
        ids=["scheduled", "ended", "revoked"],
    )
    @pytest.mark.parametrize(
        "route", [READ_ROUTES[0], ASSIGN_ROUTES[0]], ids=["read", "assign"]
    )
    def test_a_role_that_does_not_count_now_grants_nothing(
        self,
        client: TestClient,
        db: Db,
        person: PersonFactory,
        route: Route,
        shape: tuple[str, str | None, bool],
    ) -> None:
        """`shape` is start, end (database intervals from now) and revoked."""
        starts, ends, revoked = shape
        holder = person("holder")
        insert_platform_role(
            db, holder.id, "superadmin", starts=starts, ends=ends, revoked=revoked
        )

        assert_problem(_call(client, route, holder.token), 403, "permission_denied")

    @pytest.mark.parametrize("role", ["admin", "support"])
    def test_the_staff_roles_read_but_do_not_assign(
        self, client: TestClient, person: PersonFactory, role: str
    ) -> None:
        staff = person("staff", role)

        for route in READ_ROUTES:
            assert _call(client, route, staff.token).status_code == 200, route
        for route in ASSIGN_ROUTES:
            assert_problem(_call(client, route, staff.token), 403, "permission_denied")

    def test_the_superadmin_passes_every_check(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")

        for route in READ_ROUTES:
            assert _call(client, route, root.token).status_code == 200, route
        # Past the checks: an unknown assignment and an unknown user.
        assert_problem(
            _call(client, ASSIGN_ROUTES[1], root.token),
            404,
            "platform_role_assignment_not_found",
        )
        assert_problem(
            _call(client, ASSIGN_ROUTES[0], root.token), 404, "user_not_found"
        )

    def test_an_ended_role_stops_at_its_end_without_a_new_login(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        """Database clock: the range's end moves into the past under the same token."""
        holder = person("holder")
        insert_platform_role(db, holder.id, "support", starts="-1 hour", ends="1 hour")
        assert _call(client, READ_ROUTES[0], holder.token).status_code == 200

        db.execute(
            "UPDATE platform_role_assignments "
            "SET valid = tstzrange(lower(valid), now() - interval '1 second', '[)')"
        )

        assert_problem(
            _call(client, READ_ROUTES[0], holder.token), 403, "permission_denied"
        )

    def test_a_scheduled_role_starts_without_a_new_login(
        self, client: TestClient, db: Db, person: PersonFactory
    ) -> None:
        holder = person("holder")
        insert_platform_role(db, holder.id, "support", starts="1 hour")
        assert _call(client, READ_ROUTES[0], holder.token).status_code == 403

        db.execute(
            "UPDATE platform_role_assignments "
            "SET valid = tstzrange(now() - interval '1 second', NULL, '[)')"
        )

        assert _call(client, READ_ROUTES[0], holder.token).status_code == 200

    def test_a_revoked_role_takes_effect_on_the_next_request(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")
        staff = person("staff", "support")
        assert _call(client, READ_ROUTES[0], staff.token).status_code == 200
        [assignment] = [
            row
            for row in client.get(LIST, headers=bearer(root.token)).json()["items"]
            if row["user_id"] == staff.id
        ]

        r = client.post(
            f"{LIST}/{assignment['id']}/revoke", json={}, headers=bearer(root.token)
        )

        assert r.status_code == 200, r.text
        assert_problem(
            _call(client, READ_ROUTES[0], staff.token), 403, "permission_denied"
        )

    def test_the_refusal_is_counted_per_permission(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        from prometheus_client import REGISTRY

        name = "permissions:platform_role.assign"

        def counted() -> float:
            return (
                REGISTRY.get_sample_value("authz_denied_total", {"permission": name})
                or 0
            )

        before = counted()
        nobody = person("nobody")

        _call(client, ASSIGN_ROUTES[1], nobody.token)

        assert counted() == before + 1


@pytest.mark.usefixtures("open_admin")
def test_a_real_login_with_a_second_factor_opens_the_routes(
    client: TestClient, db: Db, captured_emails: CapturedEmails
) -> None:
    """The same chain without forged claims: password step, TOTP step, token."""
    register_verified(client, captured_emails)
    enrolled = enrol_totp(client)
    insert_platform_role(db, user_id_of(db, "alice"), "support")

    # The setup's own session signed in with the password only.
    r = client.get(CATALOGUE, headers=bearer(enrolled.access))
    assert_problem(r, 403, "mfa_required")

    challenge = password_step(client)
    r = mfa_step(client, challenge, next_totp_code(enrolled.secret))
    assert r.status_code == 200, r.text
    r = client.get(CATALOGUE, headers=bearer(r.json()["access_token"]))

    assert r.status_code == 200, r.text


class TestAdminSessionStillMissing:
    """Without `admin_access` replaced (no `open_admin`): the real state."""

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_every_route_answers_404_even_for_a_superadmin(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")

        r = _call(client, route, root.token)

        assert_problem(r, 404, "not_found")

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_and_the_answer_is_the_same_without_a_token(
        self, client: TestClient, route: Route
    ) -> None:
        """Nothing about the routes or the caller leaks while the panel is closed."""
        r = _call(client, route, None)

        assert r.status_code == 404, r.text
