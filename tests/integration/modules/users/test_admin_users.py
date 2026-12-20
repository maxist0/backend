"""The users admin API under `/admin/users`: list, detail, sessions, actions.

Reads need `users:user.read` (admin, support), actions `users:user.manage`
(admin; sensitive, so a recent step-up). The guard rules: never the own
account, never a `superadmin`, an account with another platform role only by
a superadmin. Callers carry forged admin tokens (`forge_admin_access_token`);
the admin sign-in itself is tested in `tests/integration/modules/auth`.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import get_settings
from tests.helpers import (
    CapturedEmails,
    Db,
    active_session_count,
    assert_problem,
    audit_events,
    bearer,
    enrol_totp,
    forge_admin_access_token,
    forge_mfa_access_token,
    insert_platform_role,
    keyed,
    login,
    new_idempotency_key,
    pseudonym_of,
    register_ok,
    register_verified,
    user_id_of,
)

USERS = "/api/v1/admin/users"


@dataclass(frozen=True)
class Admin:
    """A registered user with a platform role and a fresh admin token."""

    id: str
    token: str


type AdminFactory = Callable[[str, str | None], Admin]


@pytest.fixture
def admin_of(client: TestClient, db: Db) -> AdminFactory:
    """Register `username`; with `role` it holds that platform role now."""

    def make(username: str, role: str | None) -> Admin:
        register_ok(client, username=username)
        user_id = user_id_of(db, username)
        if role is not None:
            insert_platform_role(db, user_id, role)
        return Admin(user_id, forge_admin_access_token(user_id))

    return make


@pytest.fixture
def root(admin_of: AdminFactory) -> Admin:
    return admin_of("root", "superadmin")


@pytest.fixture
def staff(admin_of: AdminFactory) -> Admin:
    return admin_of("staff", "admin")


@pytest.fixture
def bob(client: TestClient, db: Db) -> str:
    """A plain account without a role; returns its id."""
    register_ok(client, username="bob", display_name="Bob Builder")
    return user_id_of(db, "bob")


def act(
    client: TestClient,
    admin: Admin,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> Response:
    return client.request(
        method, f"{USERS}{path}", headers={**bearer(admin.token), **(headers or {})}
    )


def items(r: Response) -> list[dict[str, Any]]:
    assert r.status_code == 200, r.text
    result: list[dict[str, Any]] = r.json()["items"]
    return result


def usernames(r: Response) -> list[str]:
    return [item["username"] for item in items(r)]


ACTIONS = [
    ("POST", "lock"),
    ("POST", "unlock"),
    ("POST", "deactivate"),
    ("POST", "reactivate"),
    ("POST", "force-password-change"),
    ("POST", "verify-email"),
    ("POST", "password-reset"),
    ("DELETE", "mfa"),
    ("DELETE", "sessions"),
]


class TestAccess:
    @pytest.mark.parametrize(
        "path", ["", "/{id}", "/{id}/sessions"], ids=["list", "detail", "sessions"]
    )
    def test_reads_need_an_admin_token(
        self, client: TestClient, bob: str, root: Admin, path: str
    ) -> None:
        url = f"{USERS}{path.format(id=bob)}"
        past = datetime.now(UTC) - timedelta(hours=1)
        expired = forge_admin_access_token(
            root.id, iat=past, nbf=past, exp=past + timedelta(minutes=5)
        )

        for headers in ({}, bearer(forge_mfa_access_token(root.id)), bearer(expired)):
            r = client.get(url, headers=headers)
            assert r.status_code == 401, (headers, r.text)
            assert r.headers["www-authenticate"].startswith("Bearer")

    def test_a_user_without_a_role_is_refused(
        self, client: TestClient, admin_of: AdminFactory, bob: str
    ) -> None:
        nobody = admin_of("nobody", None)

        assert_problem(act(client, nobody, "GET", ""), 403, "permission_denied")
        assert_problem(
            act(client, nobody, "POST", f"/{bob}/lock"), 403, ("permission_denied")
        )

    def test_support_reads_but_does_not_manage(
        self, client: TestClient, admin_of: AdminFactory, bob: str
    ) -> None:
        support = admin_of("helper", "support")

        assert act(client, support, "GET", "").status_code == 200
        assert act(client, support, "GET", f"/{bob}").status_code == 200
        assert act(client, support, "GET", f"/{bob}/sessions").status_code == 200
        for method, action in ACTIONS:
            assert_problem(
                act(client, support, method, f"/{bob}/{action}"),
                403,
                "permission_denied",
            )

    @pytest.mark.parametrize(("method", "action"), ACTIONS)
    def test_every_action_needs_a_recent_step_up(
        self, client: TestClient, staff: Admin, bob: str, method: str, action: str
    ) -> None:
        minutes = get_settings().STEP_UP_MAX_AGE_MINUTES
        stale = Admin(
            staff.id,
            forge_admin_access_token(
                staff.id,
                auth_time=datetime.now(UTC) - timedelta(minutes=minutes, seconds=5),
            ),
        )

        assert_problem(
            act(client, stale, method, f"/{bob}/{action}"), 403, "step_up_required"
        )

    def test_after_the_step_up_the_same_key_succeeds(
        self, client: TestClient, staff: Admin, bob: str
    ) -> None:
        key = new_idempotency_key()
        stale = Admin(
            staff.id,
            forge_admin_access_token(
                staff.id, auth_time=datetime.now(UTC) - timedelta(hours=1)
            ),
        )

        refused = act(client, stale, "POST", f"/{bob}/lock", keyed(key))
        r = act(client, staff, "POST", f"/{bob}/lock", keyed(key))

        assert_problem(refused, 403, "step_up_required")
        assert r.status_code == 200, r.text
        assert r.json()["is_locked"] is True

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/not-a-uuid"),
            ("POST", "/not-a-uuid/lock"),
            ("GET", "?q="),
            ("GET", "?q=" + "x" * 101),
            ("GET", "?status=sleeping"),
            ("GET", "?mfa=maybe"),
            ("GET", "?limit=201"),
        ],
    )
    def test_invalid_input_is_422(
        self, client: TestClient, staff: Admin, method: str, path: str
    ) -> None:
        assert_problem(act(client, staff, method, path), 422, "validation_error")

    def test_a_page_may_hold_200_accounts(
        self, client: TestClient, staff: Admin
    ) -> None:
        assert act(client, staff, "GET", "?limit=200").status_code == 200

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/{id}"),
            ("GET", "/{id}/sessions"),
            *[(method, f"/{{id}}/{action}") for method, action in ACTIONS],
        ],
    )
    def test_an_unknown_user_is_404(
        self, client: TestClient, staff: Admin, method: str, path: str
    ) -> None:
        r = act(client, staff, method, path.format(id=uuid.uuid4()))

        assert_problem(r, 404, "user_not_found")


class TestGuardRules:
    @pytest.mark.parametrize(("method", "action"), ACTIONS)
    def test_never_the_own_account(
        self, client: TestClient, root: Admin, method: str, action: str
    ) -> None:
        r = act(client, root, method, f"/{root.id}/{action}")

        assert_problem(r, 403, "own_account")

    def test_never_a_superadmin_even_by_a_superadmin(
        self, client: TestClient, db: Db, root: Admin, admin_of: AdminFactory
    ) -> None:
        other = admin_of("other_root", "superadmin")

        assert_problem(
            act(client, root, "POST", f"/{other.id}/lock"),
            403,
            "platform_account_protected",
        )
        assert (
            db.scalar(
                "SELECT is_locked FROM users WHERE id = CAST(:u AS uuid)", u=other.id
            )
            is False
        )

    @pytest.mark.parametrize("starts", ["-1 hour", "1 hour"], ids=["now", "scheduled"])
    def test_a_role_holder_only_by_a_superadmin(
        self,
        client: TestClient,
        db: Db,
        root: Admin,
        staff: Admin,
        bob: str,
        starts: str,
    ) -> None:
        insert_platform_role(db, bob, "support", starts=starts)

        refused = act(client, staff, "POST", f"/{bob}/lock")
        allowed = act(client, root, "POST", f"/{bob}/lock")

        assert_problem(refused, 403, "platform_account_protected")
        assert allowed.status_code == 200, allowed.text

    def test_the_detail_tells_the_block_for_the_caller(
        self, client: TestClient, db: Db, root: Admin, staff: Admin, bob: str
    ) -> None:
        def block(admin: Admin, user_id: str) -> object:
            return act(client, admin, "GET", f"/{user_id}").json()["manage_block"]

        assert block(staff, staff.id) == "own_account"
        assert block(staff, root.id) == "platform_account_protected"
        assert block(root, root.id) == "own_account"
        assert block(root, staff.id) is None
        assert block(staff, bob) is None
        insert_platform_role(db, bob, "support", starts="1 hour")
        assert block(staff, bob) == "platform_account_protected"


class TestActions:
    def test_lock_and_unlock(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        login(client, username="bob")
        assert active_session_count(db, "bob") == 1

        locked = act(client, staff, "POST", f"/{bob}/lock")
        again = act(client, staff, "POST", f"/{bob}/lock")

        assert locked.status_code == 200, locked.text
        assert locked.json()["is_locked"] is True
        assert locked.json()["locked_until"] is None
        assert again.status_code == 200
        assert active_session_count(db, "bob") == 0
        events = audit_events(db, "users.account_locked", "bob")
        assert {e["actor_type"] for e in events} == {"admin"}
        assert {str(e["actor_pseudonym"]) for e in events} == {
            pseudonym_of(db, staff.id)
        }
        unlocked = act(client, staff, "POST", f"/{bob}/unlock")
        assert unlocked.json()["is_locked"] is False
        assert unlocked.json()["failed_login_attempts"] == 0

    def test_deactivate_and_reactivate(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        r = act(client, staff, "POST", f"/{bob}/deactivate")
        assert r.json()["is_active"] is False
        [event] = audit_events(db, "users.account_deactivated", "bob")
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, staff.id)

        r = act(client, staff, "POST", f"/{bob}/reactivate")

        assert r.json()["is_active"] is True

    def test_force_password_change(
        self, client: TestClient, staff: Admin, bob: str
    ) -> None:
        r = act(client, staff, "POST", f"/{bob}/force-password-change")

        assert r.status_code == 200, r.text
        assert r.json()["password_change_required"] is True

    def test_verify_email_twice_is_200_both_times(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        first = act(client, staff, "POST", f"/{bob}/verify-email")
        second = act(client, staff, "POST", f"/{bob}/verify-email")

        assert first.json()["is_email_verified"] is True
        assert second.status_code == 200
        assert len(audit_events(db, "users.email_verified", "bob")) == 1

    def test_password_reset_mails_a_link(
        self,
        client: TestClient,
        db: Db,
        staff: Admin,
        captured_emails: CapturedEmails,
    ) -> None:
        register_verified(client, captured_emails, "carol")
        carol = user_id_of(db, "carol")

        r = act(client, staff, "POST", f"/{carol}/password-reset")

        assert r.status_code == 202, r.text
        assert r.content == b""
        [mail] = [
            m for m in captured_emails.to("carol@example.com") if m.kind == "reset"
        ]
        assert mail.token
        [event] = audit_events(db, "users.password_reset_sent", "carol")
        assert event["actor_type"] == "admin"
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, staff.id)

    def test_a_timed_lock_does_not_refuse_the_reset(
        self,
        client: TestClient,
        db: Db,
        staff: Admin,
        captured_emails: CapturedEmails,
    ) -> None:
        """Failed sign-ins lock for a while; the reset mail is the way out."""
        register_verified(client, captured_emails, "carol")
        carol = user_id_of(db, "carol")
        db.execute(
            "UPDATE users SET is_locked = true, failed_login_attempts = 5, "
            "locked_until = now() + interval '10 minutes' WHERE username = 'carol'"
        )

        r = act(client, staff, "POST", f"/{carol}/password-reset")

        assert r.status_code == 202, r.text
        [mail] = [
            m for m in captured_emails.to("carol@example.com") if m.kind == "reset"
        ]
        assert mail.token
        assert len(audit_events(db, "users.password_reset_sent", "carol")) == 1

    @pytest.mark.parametrize("state", ["lock", "deactivate"])
    def test_no_reset_for_a_blocked_account(
        self,
        client: TestClient,
        db: Db,
        root: Admin,
        bob: str,
        captured_emails: CapturedEmails,
        state: str,
    ) -> None:
        act(client, root, "POST", f"/{bob}/{state}")

        r = act(client, root, "POST", f"/{bob}/password-reset")

        assert_problem(r, 409, "account_unavailable")
        assert captured_emails.of_kind("reset") == []
        assert audit_events(db, "users.password_reset_sent", "bob") == []

    def test_remove_mfa(
        self, client: TestClient, db: Db, staff: Admin, captured_emails: CapturedEmails
    ) -> None:
        register_verified(client, captured_emails, "carol")
        enrol_totp(client, "carol")
        client.cookies.clear()
        carol = user_id_of(db, "carol")
        assert act(client, staff, "GET", f"/{carol}").json()["has_mfa"] is True

        r = act(client, staff, "DELETE", f"/{carol}/mfa")
        again = act(client, staff, "DELETE", f"/{carol}/mfa")

        assert r.status_code == 204, r.text
        assert again.status_code == 204
        detail = act(client, staff, "GET", f"/{carol}").json()
        assert (detail["has_mfa"], detail["mfa_methods"]) == (False, [])
        [event] = audit_events(db, "users.mfa_disabled", "carol")[-1:]
        assert str(event["actor_pseudonym"]) == pseudonym_of(db, staff.id)


class TestSessions:
    def test_both_audiences_are_listed_and_one_ends(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        login(client, username="bob")
        login(client, username="bob")
        client.cookies.clear()
        db.execute(
            "UPDATE sessions SET audience = 'admin' WHERE id = ("
            "SELECT id FROM sessions WHERE user_id = CAST(:u AS uuid) "
            "ORDER BY id LIMIT 1)",
            u=bob,
        )

        listed = items(act(client, staff, "GET", f"/{bob}/sessions"))

        assert sorted(item["audience"] for item in listed) == ["admin", "user"]
        assert {item["current"] for item in listed} == {False}
        assert set(listed[0]) >= {
            "id",
            "signed_in_at",
            "last_active_at",
            "expires_at",
            "ip_address",
            "user_agent",
            "device_name",
            "amr",
            "current",
            "audience",
        }
        r = act(client, staff, "DELETE", f"/{bob}/sessions/{listed[0]['id']}")
        assert r.status_code == 204, r.text
        assert len(items(act(client, staff, "GET", f"/{bob}/sessions"))) == 1
        [event] = audit_events(db, "users.session_revoked", "bob")
        assert event["details"] == {"reason": "admin", "family_id": listed[0]["id"]}

    def test_a_session_of_another_user_is_404(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        register_ok(client, username="carol")
        login(client, username="carol")
        client.cookies.clear()
        carol = user_id_of(db, "carol")
        [session] = items(act(client, staff, "GET", f"/{carol}/sessions"))

        r = act(client, staff, "DELETE", f"/{bob}/sessions/{session['id']}")

        assert_problem(r, 404, "session_not_found")
        assert active_session_count(db, "carol") == 1

    def test_all_sessions_end(
        self, client: TestClient, db: Db, staff: Admin, bob: str
    ) -> None:
        login(client, username="bob")
        login(client, username="bob")
        client.cookies.clear()

        r = act(client, staff, "DELETE", f"/{bob}/sessions")

        assert r.status_code == 204, r.text
        assert active_session_count(db, "bob") == 0
        [event] = audit_events(db, "users.session_revoked", "bob")
        assert event["details"] == {"reason": "admin", "revoked_sessions": 2}


# Six registrations from one address pass the register limit (5 an hour).
@pytest.mark.usefixtures("without_rate_limits")
class TestList:
    @pytest.fixture
    def people(self, client: TestClient, db: Db) -> dict[str, str]:
        for name, display in [
            ("alpha_one", "Ann Smith"),
            ("alphaxone", None),
            ("Bravo", "Percent 100%"),
            ("charlie", None),
        ]:
            register_ok(client, username=name, display_name=display)
        return {
            name: user_id_of(db, name)
            for name in ("alpha_one", "alphaxone", "Bravo", "charlie")
        }

    def test_items_carry_the_contract_fields(
        self, client: TestClient, staff: Admin, people: dict[str, str]
    ) -> None:
        [item] = items(act(client, staff, "GET", "?q=charlie"))

        assert set(item) == {
            "id",
            "username",
            "email",
            "display_name",
            "is_active",
            "is_locked",
            "is_email_verified",
            "password_change_required",
            "has_mfa",
            "platform_roles",
            "created_at",
            "last_login_at",
        }
        assert item["id"] == people["charlie"]
        assert item["display_name"] is None

    def test_newest_first_with_a_cursor(
        self, client: TestClient, staff: Admin, people: dict[str, str]
    ) -> None:
        first = act(client, staff, "GET", "?limit=2")
        cursor = first.json()["next_cursor"]
        second = act(client, staff, "GET", f"?limit=2&cursor={cursor}")

        # staff registered first, then the four people.
        assert [item["id"] for item in items(first)] == [
            people["charlie"],
            people["Bravo"],
        ]
        assert usernames(second) == ["alphaxone", "alpha_one"]

    @pytest.mark.parametrize(
        ("q", "expected"),
        [
            ("ALPHA", ["alphaxone", "alpha_one"]),
            ("a_o", ["alpha_one"]),
            ("ann smi", ["alpha_one"]),
            ("100%", ["Bravo"]),
            ("%", ["Bravo"]),
            ("bravo@EXAMPLE", ["Bravo"]),
            ("!", []),
        ],
    )
    @pytest.mark.usefixtures("people")
    def test_the_search_is_a_literal_case_insensitive_contains(
        self,
        client: TestClient,
        staff: Admin,
        q: str,
        expected: list[str],
    ) -> None:
        r = client.get(USERS, params={"q": q}, headers=bearer(staff.token))

        assert usernames(r) == expected

    def test_the_filters(
        self,
        client: TestClient,
        db: Db,
        root: Admin,
        staff: Admin,
        people: dict[str, str],
    ) -> None:
        act(client, root, "POST", f"/{people['alpha_one']}/deactivate")
        act(client, root, "POST", f"/{people['alphaxone']}/lock")
        db.execute(
            "UPDATE users SET is_locked = true, "
            "locked_until = now() + interval '5 minutes' WHERE username = 'Bravo'"
        )
        act(client, root, "POST", f"/{people['charlie']}/force-password-change")
        db.execute(
            "UPDATE users SET is_email_verified = true WHERE username = 'charlie'"
        )

        def listed(query: str) -> list[str]:
            return usernames(act(client, root, "GET", f"?limit=100&{query}"))

        assert listed("status=deactivated") == ["alpha_one"]
        assert listed("status=locked") == ["Bravo", "alphaxone"]
        assert "charlie" in listed("status=active")
        assert not {"alpha_one", "alphaxone", "Bravo"} & set(listed("status=active"))
        assert listed("status=password_change_required") == ["charlie"]
        assert "charlie" not in listed("status=unverified")
        assert set(listed("platform_role=true")) == {"staff", "root"}
        assert set(listed("platform_role=false")) == set(people)
        assert listed("mfa=true") == []
        locked = act(client, root, "GET", "?q=bravo").json()["items"][0]
        assert locked["is_locked"] is True
        staff_item = act(client, root, "GET", "?q=staff").json()["items"][0]
        assert (staff_item["id"], staff_item["platform_roles"]) == (staff.id, ["admin"])


@pytest.mark.usefixtures("without_rate_limits")
class TestSortAndTotal:
    @pytest.fixture
    def people(self, client: TestClient, db: Db) -> None:
        for name, display in [
            ("delta", "zed"),
            ("Alpha", None),
            ("charlie", "Amy"),
            ("bravo", "bob"),
        ]:
            register_ok(client, username=name, display_name=display)
        db.execute(
            "UPDATE users SET last_login_at = now() - interval '1 hour' "
            "WHERE username = 'bravo'"
        )
        db.execute("UPDATE users SET last_login_at = now() WHERE username = 'charlie'")

    def _list(self, client: TestClient, admin: Admin, **query: str) -> Response:
        return client.get(USERS, params=query, headers=bearer(admin.token))

    @pytest.mark.usefixtures("people")
    @pytest.mark.parametrize(
        ("sort", "expected"),
        [
            ("username:asc", ["Alpha", "bravo", "charlie", "delta", "staff"]),
            ("username:desc", ["staff", "delta", "charlie", "bravo", "Alpha"]),
            # NULLs last in both directions; ties (no login) newest first.
            ("last_login_at:desc", ["charlie", "bravo", "staff", "Alpha", "delta"]),
            ("last_login_at:asc", ["bravo", "charlie", "staff", "Alpha", "delta"]),
            ("display_name:asc", ["charlie", "bravo", "delta", "staff", "Alpha"]),
            (
                "display_name:desc,username:asc",
                ["delta", "bravo", "charlie", "Alpha", "staff"],
            ),
        ],
    )
    def test_the_sort_orders(
        self, client: TestClient, staff: Admin, sort: str, expected: list[str]
    ) -> None:
        assert usernames(self._list(client, staff, sort=sort)) == expected

    @pytest.mark.usefixtures("people")
    def test_pages_follow_the_sort_and_count_the_filtered_rows(
        self, client: TestClient, staff: Admin
    ) -> None:
        query = {"sort": "username:asc", "limit": "2", "status": "unverified"}
        first = self._list(client, staff, **query)
        second = self._list(client, staff, **query, cursor=first.json()["next_cursor"])
        third = self._list(client, staff, **query, cursor=second.json()["next_cursor"])

        assert usernames(first) + usernames(second) + usernames(third) == [
            "Alpha",
            "bravo",
            "charlie",
            "delta",
            "staff",
        ]
        assert {r.json()["total"] for r in (first, second, third)} == {5}
        assert third.json()["next_cursor"] is None
        assert self._list(client, staff, q="alph").json()["total"] == 1

    @pytest.mark.usefixtures("people")
    def test_a_cursor_of_another_sort_is_422_at_query_cursor(
        self, client: TestClient, staff: Admin
    ) -> None:
        cursor = self._list(client, staff, sort="username:asc", limit="1").json()[
            "next_cursor"
        ]

        for sort in ("username:desc", None):
            query = {"cursor": cursor, **({"sort": sort} if sort else {})}
            r = self._list(client, staff, **query)
            assert_problem(r, 422, "validation_error")
            assert [e["field"] for e in r.json()["errors"]] == ["query.cursor"]

    @pytest.mark.parametrize(
        "sort",
        ["password:asc", "username", "username:asc,username:desc", "id:desc"],
    )
    def test_a_sort_outside_the_allow_list_is_422_at_query_sort(
        self, client: TestClient, staff: Admin, sort: str
    ) -> None:
        r = self._list(client, staff, sort=sort)

        assert_problem(r, 422, "validation_error")
        assert [e["field"] for e in r.json()["errors"]] == ["query.sort"]


# Fixed times, so the bounds hit rows exactly.
JAN, FEB, MAR, APR = (f"2026-0{month}-01T00:00:00Z" for month in (1, 2, 3, 4))
MID_MAR = "2026-03-15T12:00:00Z"


@pytest.mark.usefixtures("without_rate_limits")
class TestFilters:
    """`status` and `role` repeatable, the time ranges, `never_logged_in`."""

    @pytest.fixture
    def people(self, client: TestClient, db: Db, staff: Admin) -> dict[str, str]:
        """ann: unverified; ben: locked; cat: support; dan: off, superadmin."""
        rows = [
            ("ann", JAN, MAR),
            ("ben", FEB, None),
            ("cat", MAR, MID_MAR),
            ("dan", APR, None),
        ]
        for name, _, _ in rows:
            register_ok(client, username=name)
        db.execute("UPDATE users SET is_email_verified = true WHERE username <> 'ann'")
        db.execute(
            "UPDATE users SET created_at = '2025-12-01T00:00:00Z' "
            "WHERE id = CAST(:id AS uuid)",
            id=staff.id,
        )
        for name, created, last_login in rows:
            db.execute(
                "UPDATE users SET created_at = CAST(:created AS timestamptz), "
                "last_login_at = CAST(:last_login AS timestamptz) "
                "WHERE username = :name",
                created=created,
                last_login=last_login,
                name=name,
            )
        db.execute("UPDATE users SET is_locked = true WHERE username = 'ben'")
        db.execute("UPDATE users SET is_active = false WHERE username = 'dan'")
        ids = {name: user_id_of(db, name) for name, _, _ in rows}
        insert_platform_role(db, ids["cat"], "support")
        insert_platform_role(db, ids["dan"], "superadmin")
        # Not held now: scheduled, ended, revoked.
        insert_platform_role(db, ids["ann"], "support", starts="1 hour")
        insert_platform_role(db, ids["ben"], "support", ends="-1 minute")
        insert_platform_role(db, ids["ben"], "admin", revoked=True)
        return ids

    def _list(
        self, client: TestClient, admin: Admin, query: list[tuple[str, str]]
    ) -> Response:
        # Every person fits on one page unless the test pages itself.
        limit = [] if any(name == "limit" for name, _ in query) else [("limit", "100")]
        return client.get(USERS, params=(*limit, *query), headers=bearer(admin.token))

    @pytest.mark.usefixtures("people")
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            # `from` inclusive, `to` exclusive.
            ([("created_from", FEB), ("created_to", APR)], ["cat", "ben"]),
            ([("created_from", "2026-02-01T01:00:00+01:00")], ["dan", "cat", "ben"]),
            ([("created_to", FEB)], ["ann", "staff"]),
            # NULL never meets a bound.
            ([("last_login_from", MAR)], ["cat", "ann"]),
            ([("last_login_to", MAR)], []),
            ([("last_login_to", "2026-03-01T00:00:00.000001Z")], ["ann"]),
            ([("last_login_from", JAN), ("last_login_to", APR)], ["cat", "ann"]),
            ([("never_logged_in", "true")], ["dan", "ben", "staff"]),
            ([("never_logged_in", "false")], ["cat", "ann"]),
            ([("never_logged_in", "false"), ("last_login_from", MID_MAR)], ["cat"]),
            # Held now only; any of the roles given.
            ([("role", "support")], ["cat"]),
            ([("role", "support"), ("role", "superadmin")], ["dan", "cat"]),
            ([("role", "admin")], ["staff"]),
            ([("role", "support"), ("platform_role", "true")], ["cat"]),
            ([("role", "support"), ("platform_role", "false")], []),
            # Any of the states given; a value twice counts once.
            ([("status", "unverified")], ["ann"]),
            ([("status", "locked"), ("status", "deactivated")], ["dan", "ben"]),
            ([("status", "locked"), ("status", "locked")], ["ben"]),
            (
                [
                    ("status", "locked"),
                    ("status", "deactivated"),
                    ("role", "superadmin"),
                ],
                ["dan"],
            ),
            ([("status", "active"), ("never_logged_in", "true")], ["staff"]),
            # `n` is in ann, ben, dan and in no address (`@example.com`).
            (
                [("q", "n"), ("status", "unverified"), ("status", "locked")],
                ["ben", "ann"],
            ),
        ],
    )
    def test_each_filter_narrows_the_list(
        self,
        client: TestClient,
        staff: Admin,
        query: list[tuple[str, str]],
        expected: list[str],
    ) -> None:
        r = self._list(client, staff, query)

        assert usernames(r) == expected
        assert r.json()["total"] == len(expected)

    @pytest.mark.usefixtures("people")
    def test_combined_filters_page_in_the_sort_and_count_every_page(
        self, client: TestClient, staff: Admin
    ) -> None:
        query = [
            ("status", "unverified"),
            ("status", "locked"),
            ("status", "deactivated"),
            ("created_from", JAN),
            ("sort", "username:desc"),
            ("limit", "2"),
        ]
        first = self._list(client, staff, query)
        second = self._list(
            client, staff, [*query, ("cursor", first.json()["next_cursor"])]
        )

        assert usernames(first) + usernames(second) == ["dan", "ben", "ann"]
        assert {r.json()["total"] for r in (first, second)} == {3}
        assert second.json()["next_cursor"] is None

    @pytest.mark.usefixtures("people")
    def test_a_cursor_continues_after_its_row_under_other_filters(
        self, client: TestClient, staff: Admin
    ) -> None:
        first = self._list(client, staff, [("limit", "1")])
        assert usernames(first) == ["dan"]

        r = self._list(
            client,
            staff,
            [("never_logged_in", "true"), ("cursor", first.json()["next_cursor"])],
        )

        assert usernames(r) == ["ben", "staff"]
        assert r.json()["total"] == 3

    @pytest.mark.parametrize(
        ("query", "field"),
        [
            ([("created_from", "2026-01-01T00:00:00")], "query.created_from"),
            ([("last_login_to", "2026-01-01T00:00:00")], "query.last_login_to"),
            ([("created_to", "2026-01-01")], "query.created_to"),
            ([("created_from", FEB), ("created_to", JAN)], "query.created_to"),
            ([("created_from", FEB), ("created_to", FEB)], "query.created_to"),
            ([("last_login_from", MAR), ("last_login_to", FEB)], "query.last_login_to"),
            (
                [("never_logged_in", "true"), ("last_login_from", JAN)],
                "query.never_logged_in",
            ),
            (
                [("never_logged_in", "true"), ("last_login_to", JAN)],
                "query.never_logged_in",
            ),
            ([("role", "owner")], "query.role.0"),
            ([("role", "admin")] * 4, "query.role"),
            ([("status", "sleeping")], "query.status.0"),
            ([("status", "active")] * 6, "query.status"),
        ],
    )
    def test_a_contradiction_or_bad_value_is_422_at_its_parameter(
        self,
        client: TestClient,
        staff: Admin,
        query: list[tuple[str, str]],
        field: str,
    ) -> None:
        r = self._list(client, staff, query)

        assert_problem(r, 422, "validation_error")
        assert [e["field"] for e in r.json()["errors"]] == [field]

    def test_two_empty_ranges_are_two_errors(
        self, client: TestClient, staff: Admin
    ) -> None:
        r = self._list(
            client,
            staff,
            [
                ("created_from", FEB),
                ("created_to", JAN),
                ("last_login_from", FEB),
                ("last_login_to", FEB),
            ],
        )

        assert_problem(r, 422, "validation_error")
        assert [e["field"] for e in r.json()["errors"]] == [
            "query.created_to",
            "query.last_login_to",
        ]
