"""Who may call the admin routes of the permissions module.

Every route needs an admin access token (`admin_access`, ADR 0021): the
admin audience and `mfa` in `amr`; a token of the public API is refused with
401. Every route but `/me` also needs a platform permission held right now.
The routes that grant and revoke check the sensitive permission
`permissions:platform_role.assign` and so also need a step-up: a second
factor shown within `STEP_UP_MAX_AGE_MINUTES`.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import get_settings
from tests.helpers import (
    PERMISSIONS_ADMIN,
    PLATFORM_ROLE_ASSIGNMENTS,
    CapturedEmails,
    Db,
    admin_sign_in,
    assert_problem,
    bearer,
    enrol_totp,
    forge_access_token,
    forge_admin_access_token,
    forge_mfa_access_token,
    insert_platform_role,
    mfa_step,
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
# Every route that checks a permission; `/me` only needs a signed-in admin.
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


def _stale() -> datetime:
    """An `auth_time` just older than the step-up window."""
    minutes = get_settings().STEP_UP_MAX_AGE_MINUTES
    return datetime.now(UTC) - timedelta(minutes=minutes, seconds=5)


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
    def test_a_public_token_is_refused_even_for_a_superadmin(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        """The audience is checked first: a public token never reaches a route."""
        root = person("root", "superadmin")

        r = _call(client, route, forge_mfa_access_token(root.id))

        assert r.status_code == 401, r.text
        assert r.json()["code"] == "unauthorized"
        assert r.headers["www-authenticate"].startswith("Bearer")

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_an_expired_token_is_refused_even_for_a_role_holder(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        past = datetime.now(UTC) - timedelta(hours=1)
        token = forge_admin_access_token(
            root.id, iat=past, nbf=past, exp=past + timedelta(minutes=5)
        )

        assert _call(client, route, token).status_code == 401

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_a_token_signed_with_another_key_is_refused(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        token = forge_access_token(
            root.id,
            secret="x" * 64,
            aud=get_settings().admin_audience,
            amr=["pwd", "otp", "mfa"],
        )

        assert _call(client, route, token).status_code == 401

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    def test_a_token_of_an_unknown_user_is_refused(
        self, client: TestClient, route: Route
    ) -> None:
        assert (
            _call(
                client, route, forge_admin_access_token(str(uuid.uuid4()))
            ).status_code
            == 401
        )

    @pytest.mark.parametrize("route", ALL_ROUTES, ids=_ids(ALL_ROUTES))
    @pytest.mark.parametrize("role", ["superadmin", None])
    def test_an_admin_token_without_a_second_factor_is_refused(
        self, client: TestClient, person: PersonFactory, route: Route, role: str | None
    ) -> None:
        """Every admin session showed a second factor; a token without one is forged.

        The same 401 with or without a role, so the answer tells nothing.
        """
        holder = person("holder", role)
        password_only = forge_admin_access_token(holder.id, amr=["pwd"])

        r = _call(client, route, password_only)

        assert r.status_code == 401, r.text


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


class TestStepUp:
    """`permissions:platform_role.assign` is sensitive: it needs a recent factor."""

    @pytest.mark.parametrize("route", ASSIGN_ROUTES, ids=_ids(ASSIGN_ROUTES))
    def test_a_stale_second_factor_is_refused_with_step_up_required(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        stale = forge_admin_access_token(root.id, auth_time=_stale())

        r = _call(client, route, stale)

        assert_problem(r, 403, "step_up_required")
        assert r.headers["content-type"] == "application/problem+json"

    @pytest.mark.parametrize("route", ASSIGN_ROUTES, ids=_ids(ASSIGN_ROUTES))
    def test_the_permission_is_checked_before_the_step_up(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        """A caller without the permission learns nothing about the step-up."""
        staff = person("staff", "admin")
        stale = forge_admin_access_token(staff.id, auth_time=_stale())

        assert_problem(_call(client, route, stale), 403, "permission_denied")

    @pytest.mark.parametrize("route", [ALL_ROUTES[0], *READ_ROUTES])
    def test_a_route_without_a_sensitive_permission_needs_no_step_up(
        self, client: TestClient, person: PersonFactory, route: Route
    ) -> None:
        root = person("root", "superadmin")
        stale = forge_admin_access_token(root.id, auth_time=_stale())

        assert _call(client, route, stale).status_code == 200

    def test_a_second_factor_inside_the_window_passes(
        self, client: TestClient, person: PersonFactory
    ) -> None:
        root = person("root", "superadmin")
        minutes = get_settings().STEP_UP_MAX_AGE_MINUTES
        recent = forge_admin_access_token(
            root.id,
            auth_time=datetime.now(UTC) - timedelta(minutes=minutes, seconds=-30),
        )

        assert_problem(_call(client, ASSIGN_ROUTES[0], recent), 404, "user_not_found")


def test_a_real_admin_sign_in_with_a_second_factor_opens_the_routes(
    client: TestClient, db: Db, captured_emails: CapturedEmails
) -> None:
    """The same chain without forged claims: the admin sign-in, then a route."""
    register_verified(client, captured_emails)
    enrolled = enrol_totp(client)
    insert_platform_role(db, user_id_of(db, "alice"), "support")
    # A public session with a second factor does not open the admin. A
    # recovery code here: the admin sign-in below spends the next TOTP step.
    challenge = password_step(client)
    r = mfa_step(client, challenge, enrolled.recovery_codes[0], "recovery_code")
    assert r.status_code == 200, r.text
    client.cookies.clear()
    assert client.get(
        CATALOGUE, headers=bearer(r.json()["access_token"])
    ).status_code == (401)

    admin = admin_sign_in(client, "alice", enrolled.secret)
    r = client.get(CATALOGUE, headers=bearer(admin.access))

    assert r.status_code == 200, r.text
