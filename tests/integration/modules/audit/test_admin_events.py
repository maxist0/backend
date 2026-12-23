"""The audit search: `GET /events`, `/events/histogram`, `/events/{id}`, client data.

Reads need `audit:event.read` (admin, support); user ids need
`audit:subject.read` (admin), client data `audit:pii.read` (admin, with a
recent step-up). Events are written as the owner (`insert_event`) so each
test controls `occurred_at` and the chain.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.helpers import (
    Db,
    assert_problem,
    audit_events,
    bearer,
    forge_access_token,
    forge_admin_access_token,
    insert_organization,
    jwt_secret,
    pseudonym_of,
)
from tests.integration.modules.audit.conftest import (
    AUDIT_ADMIN,
    EVENTS,
    Staff,
    StaffFactory,
    insert_event,
    seal_at,
    subject,
)

T0 = datetime(2020, 3, 1, 12, tzinfo=UTC)
READ_EVENT = "audit.client_data_read"
HISTOGRAM = f"{EVENTS}/histogram"
# Every probe event is in March 2020, before anything the requests write.
MARCH = {
    "occurred_from": T0.isoformat(),
    "occurred_to": (T0 + timedelta(days=30)).isoformat(),
}


def _get(client: TestClient, who: Staff, path: str = EVENTS, **params: Any) -> Response:  # noqa: ANN401 - query values of any type
    return client.get(path, params=params, headers=bearer(who.token))


def _types(r: Response) -> list[str]:
    assert r.status_code == 200, r.text
    return [item["event_type"] for item in r.json()["items"]]


def _ids(r: Response) -> list[str]:
    assert r.status_code == 200, r.text
    return [item["id"] for item in r.json()["items"]]


@pytest.fixture
def admin(staff: StaffFactory) -> Staff:
    return staff("root", "admin")


@pytest.fixture
def support(staff: StaffFactory) -> Staff:
    return staff("helper", "support")


class TestAccess:
    def test_without_a_token_it_is_a_401(self, client: TestClient) -> None:
        assert_problem(client.get(EVENTS), 401, "unauthorized")

    def test_a_token_of_the_public_api_is_a_401(
        self, client: TestClient, admin: Staff
    ) -> None:
        public = forge_access_token(admin.id, secret=jwt_secret(), amr=["pwd", "mfa"])

        r = client.get(EVENTS, headers=bearer(public))

        assert r.status_code == 401, r.text

    def test_without_a_platform_role_it_is_a_403(
        self, client: TestClient, staff: StaffFactory
    ) -> None:
        nobody = staff("nobody")

        for path in (EVENTS, f"{AUDIT_ADMIN}/event-types", f"{AUDIT_ADMIN}/chain"):
            assert_problem(_get(client, nobody, path), 403, "permission_denied")

    def test_support_may_search(self, client: TestClient, support: Staff) -> None:
        assert _get(client, support).status_code == 200


class TestFilters:
    def test_each_filter_narrows_the_list(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        org = insert_organization(db, admin.id)
        login = insert_event(
            db, "users.login_failed", occurred_at=T0, actor_type="anonymous"
        )
        granted = insert_event(
            db, "core.platform_role_granted", occurred_at=T0 + timedelta(hours=1)
        )
        role = insert_event(
            db,
            "organizations.role_assigned",
            occurred_at=T0 + timedelta(hours=2),
            actor_type="user",
            org_id=org,
            request_id="req-1",
        )

        def ids(**params: Any) -> set[str]:  # noqa: ANN401 - query values of any type
            return set(_ids(_get(client, admin, **MARCH, **params)))

        assert ids() == {login, granted, role}
        assert ids(event_type="users.login_failed") == {login}
        assert ids(event_type=["users.login_failed", "core.platform_role_granted"]) == {
            login,
            granted,
        }
        assert ids(module="core") == {granted}
        assert ids(module=["core", "organizations"]) == {granted, role}
        assert ids(actor_type="anonymous") == {login}
        assert ids(actor_type=["user", "system"]) == {granted, role}
        assert ids(outcome="failure") == {login}
        assert ids(outcome="success") == {granted, role}
        assert ids(outcome=["success", "failure"]) == {login, granted, role}
        assert ids(org_id=org) == {role}
        assert ids(request_id="req-1") == {role}
        assert ids(request_id="other") == set()

    def test_the_time_range_is_half_open(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        first = insert_event(db, "probe.happened", occurred_at=T0)
        insert_event(db, "probe.happened", occurred_at=T0 + timedelta(hours=1))

        r = _get(
            client,
            admin,
            occurred_from=T0.isoformat(),
            occurred_to=(T0 + timedelta(hours=1)).isoformat(),
        )

        assert _ids(r) == [first]

    def test_an_empty_time_range_is_a_422_at_occurred_to(
        self, client: TestClient, admin: Staff
    ) -> None:
        r = _get(
            client, admin, occurred_from=T0.isoformat(), occurred_to=T0.isoformat()
        )

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == "query.occurred_to"

    @pytest.mark.parametrize(
        "params",
        [
            {"event_type": "Not A Type"},
            {"module": "x.y"},
            {"actor_type": "robot"},
            {"outcome": "maybe"},
            {"occurred_from": "2020-03-01T12:00:00"},
            {"limit": 201},
            {"sort": "event_type:asc"},
        ],
        ids=["event-type", "module", "actor-type", "outcome", "naive", "limit", "sort"],
    )
    def test_malformed_parameters_are_a_422(
        self, client: TestClient, admin: Staff, params: dict[str, Any]
    ) -> None:
        assert_problem(_get(client, admin, **params), 422, "validation_error")

    def test_a_failed_verification_is_a_failure_and_a_clean_one_is_not(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        broken = insert_event(
            db, "core.chain_verified", occurred_at=T0, details={"problems": 2}
        )
        insert_event(
            db,
            "core.chain_verified",
            occurred_at=T0 + timedelta(minutes=1),
            details={"problems": 0},
        )

        r = _get(client, admin, **MARCH, outcome="failure")

        assert _ids(r) == [broken]
        assert r.json()["items"][0]["outcome"] == "failure"


class TestSealedFilter:
    def test_sealed_selects_the_chained_events_and_false_the_others(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        chained = insert_event(db, "probe.happened", occurred_at=T0)
        seal_at(db, T0.date())
        waiting = insert_event(db, "probe.happened", occurred_at=T0)

        def ids(**params: Any) -> set[str]:  # noqa: ANN401 - query values of any type
            return set(_ids(_get(client, admin, **MARCH, **params)))

        assert ids() == {chained, waiting}
        assert ids(sealed="true") == {chained}
        assert ids(sealed="false") == {waiting}

    def test_the_histogram_takes_the_same_filter(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        insert_event(db, "probe.happened", occurred_at=T0)
        insert_event(db, "probe.happened", occurred_at=T0)
        seal_at(db, T0.date())
        insert_event(db, "probe.happened", occurred_at=T0)

        def counted(**params: Any) -> int:  # noqa: ANN401 - query values of any type
            r = _get(client, admin, HISTOGRAM, **MARCH, bucket="1d", **params)
            assert r.status_code == 200, r.text
            return sum(b["count"] for b in r.json()["buckets"])

        assert (counted(), counted(sealed="true"), counted(sealed="false")) == (3, 2, 1)

    def test_a_value_that_is_no_boolean_is_a_422(
        self, client: TestClient, admin: Staff
    ) -> None:
        assert_problem(_get(client, admin, sealed="perhaps"), 422, "validation_error")


class TestUserFilters:
    def test_actor_and_target_find_the_users_events(
        self, client: TestClient, db: Db, admin: Staff, staff: StaffFactory
    ) -> None:
        bob = staff("bob")
        carol = staff("carol")
        by_bob = insert_event(
            db, "probe.happened", occurred_at=T0, actor=subject(db, bob.id)
        )
        about_bob = insert_event(
            db, "probe.happened", occurred_at=T0, target=subject(db, bob.id)
        )
        insert_event(db, "probe.happened", occurred_at=T0, actor=subject(db, carol.id))

        assert _ids(_get(client, admin, **MARCH, actor=bob.id)) == [by_bob]
        assert _ids(_get(client, admin, **MARCH, target=bob.id)) == [about_bob]

    def test_a_user_without_a_pseudonym_finds_nothing_and_gets_none(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        stranger = str(uuid.uuid4())

        r = _get(client, admin, actor=stranger)

        assert r.json() == {
            "items": [],
            "next_cursor": None,
            "total": 0,
            "total_capped": False,
        }
        assert (
            db.scalar(
                "SELECT count(*) FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
                u=stranger,
            )
            == 0
        )

    @pytest.mark.parametrize("field", ["actor", "target"])
    def test_support_may_not_search_by_user(
        self, client: TestClient, support: Staff, field: str
    ) -> None:
        r = _get(client, support, **{field: support.id})

        assert_problem(r, 403, "permission_denied")
        assert_problem(
            _get(
                client, support, HISTOGRAM, **MARCH, bucket="1d", **{field: support.id}
            ),
            403,
            "permission_denied",
        )


class TestPaging:
    @pytest.fixture
    def five(self, db: Db) -> list[str]:
        """Five events a minute apart, oldest first."""
        return [
            insert_event(db, "probe.happened", occurred_at=T0 + timedelta(minutes=i))
            for i in range(5)
        ]

    def _walk(self, client: TestClient, admin: Staff, **params: Any) -> list[list[str]]:  # noqa: ANN401 - query values of any type
        pages: list[list[str]] = []
        cursor = None
        while True:
            extra = {"cursor": cursor} if cursor else {}
            r = _get(client, admin, **MARCH, limit=2, **params, **extra)
            pages.append(_ids(r))
            assert r.json()["total"] == 5
            cursor = r.json()["next_cursor"]
            if cursor is None:
                return pages

    def test_newest_first_by_default(
        self, client: TestClient, admin: Staff, five: list[str]
    ) -> None:
        newest = five[::-1]

        assert self._walk(client, admin) == [newest[:2], newest[2:4], newest[4:]]

    def test_oldest_first_on_request(
        self, client: TestClient, admin: Staff, five: list[str]
    ) -> None:
        assert self._walk(client, admin, sort="occurred_at:asc") == [
            five[:2],
            five[2:4],
            five[4:],
        ]

    @pytest.mark.usefixtures("five")
    def test_a_cursor_works_only_with_its_sort(
        self, client: TestClient, admin: Staff
    ) -> None:
        cursor = _get(client, admin, **MARCH, limit=2).json()["next_cursor"]

        r = _get(client, admin, **MARCH, limit=2, cursor=cursor, sort="occurred_at:asc")

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == "query.cursor"

    def test_the_default_page_has_50_items(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        db.execute(
            "INSERT INTO audit_events (id, occurred_at, actor_type, event_type) "
            "SELECT gen_random_uuid(), :t, 'system', 'probe.happened' "
            "FROM generate_series(1, 60)",
            t=T0,
        )

        r = _get(client, admin, **MARCH)

        assert len(r.json()["items"]) == 50
        assert r.json()["total"] == 60


def test_the_total_stops_counting_at_10000(
    client: TestClient, db: Db, admin: Staff
) -> None:
    db.execute(
        "INSERT INTO audit_events (id, occurred_at, actor_type, event_type) "
        "SELECT gen_random_uuid(), :t, 'system', 'probe.happened' "
        "FROM generate_series(1, 10001)",
        t=T0,
    )

    r = _get(client, admin, **MARCH, limit=1)

    assert (r.json()["total"], r.json()["total_capped"]) == (10_000, True)
    exact = _get(client, admin, **MARCH, limit=1, request_id="none")
    assert (exact.json()["total"], exact.json()["total_capped"]) == (0, False)


class TestRefs:
    @pytest.fixture
    def event(self, db: Db, staff: StaffFactory) -> dict[str, str]:
        bob = staff("bob", display_name="Bob Builder")
        carol = staff("carol")
        org = insert_organization(db, bob.id, name="Acme")
        session_id = str(uuid.uuid7())
        insert_event(
            db,
            "users.session_revoked",
            occurred_at=T0,
            actor_type="user",
            actor=subject(db, bob.id),
            target=subject(db, carol.id),
            org_id=org,
            details={"session_id": session_id, "reason": "admin"},
        )
        return {
            "bob": bob.id,
            "bob_pseudonym": subject(db, bob.id),
            "carol": carol.id,
            "carol_pseudonym": subject(db, carol.id),
            "org": org,
            "session": session_id,
        }

    def _refs(self, client: TestClient, who: Staff) -> list[dict[str, Any]]:
        r = _get(client, who, **MARCH, event_type="users.session_revoked")
        assert r.status_code == 200, r.text
        refs: list[dict[str, Any]] = r.json()["items"][0]["refs"]
        return refs

    def test_an_admin_sees_the_users_and_every_label(
        self, client: TestClient, admin: Staff, event: dict[str, str]
    ) -> None:
        assert self._refs(client, admin) == [
            {
                "role": "actor",
                "key": None,
                "kind": "users.user",
                "id": event["bob"],
                "pseudonym": event["bob_pseudonym"],
                "label": "Bob Builder",
                "description": "bob@example.com",
                "gone": False,
            },
            {
                "role": "target",
                "key": None,
                "kind": "users.user",
                "id": event["carol"],
                "pseudonym": event["carol_pseudonym"],
                "label": "carol",
                "description": "carol@example.com",
                "gone": False,
            },
            {
                "role": "org",
                "key": None,
                "kind": "organizations.organization",
                "id": event["org"],
                "pseudonym": None,
                "label": "Acme",
                "description": None,
                "gone": False,
            },
            {
                "role": "detail",
                "key": "session_id",
                "kind": "users.session",
                "id": event["session"],
                "pseudonym": None,
                "label": None,
                "description": None,
                "gone": False,
            },
        ]

    def test_without_subject_read_users_stay_pseudonyms(
        self, client: TestClient, support: Staff, event: dict[str, str]
    ) -> None:
        refs = self._refs(client, support)

        actor, target, org = refs[0], refs[1], refs[2]
        assert (actor["id"], actor["label"], actor["pseudonym"]) == (
            None,
            None,
            event["bob_pseudonym"],
        )
        assert (target["id"], target["label"], target["description"]) == (
            None,
            None,
            None,
        )
        # The organization's label needs `organizations:organization.read`,
        # which support holds.
        assert org["label"] == "Acme"

    def test_labels_need_the_permission_of_their_kind(
        self,
        client: TestClient,
        admin: Staff,
        event: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An admin who may see users' ids, but neither users nor organizations."""

        async def only_audit(*_: object) -> frozenset[str]:
            return frozenset({"audit:event.read", "audit:subject.read"})

        monkeypatch.setattr(
            "app.modules.audit.service.platform_permissions", only_audit
        )

        refs = self._refs(client, admin)

        assert [(ref["id"], ref["label"]) for ref in refs[:3]] == [
            (event["bob"], None),
            (event["carol"], None),
            (event["org"], None),
        ]

    def test_a_readable_kind_whose_entity_is_gone_says_so(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        insert_event(
            db,
            "users.session_revoked",
            occurred_at=T0,
            actor_type="system",
            org_id=str(uuid.uuid7()),
            details={"session_id": str(uuid.uuid7())},
        )

        refs = {ref["role"]: ref for ref in self._refs(client, admin)}
        org, session = refs["org"], refs["detail"]

        assert (org["role"], org["label"], org["gone"]) == ("org", None, True)
        # `users.session` has no resolver: unknown is not the same as gone.
        assert (session["label"], session["gone"]) == (None, False)

    def test_gone_needs_the_permission_of_its_kind(
        self,
        client: TestClient,
        db: Db,
        admin: Staff,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def only_audit(*_: object) -> frozenset[str]:
            return frozenset({"audit:event.read", "audit:subject.read"})

        monkeypatch.setattr(
            "app.modules.audit.service.platform_permissions", only_audit
        )
        insert_event(
            db,
            "users.session_revoked",
            occurred_at=T0,
            actor_type="system",
            org_id=str(uuid.uuid7()),
            details={},
        )

        refs = {ref["role"]: ref for ref in self._refs(client, admin)}
        assert (refs["org"]["label"], refs["org"]["gone"]) == (None, False)

    def test_a_forgotten_user_has_no_id(
        self, client: TestClient, db: Db, admin: Staff, event: dict[str, str]
    ) -> None:
        db.execute(
            "DELETE FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
            u=event["bob"],
        )

        actor = self._refs(client, admin)[0]

        assert (actor["id"], actor["label"], actor["pseudonym"]) == (
            None,
            None,
            event["bob_pseudonym"],
        )

    def test_the_item_carries_the_event_fields(
        self, client: TestClient, admin: Staff, event: dict[str, str]
    ) -> None:
        item = _get(client, admin, **MARCH, event_type="users.session_revoked").json()[
            "items"
        ][0]

        assert {k: v for k, v in item.items() if k not in {"id", "refs"}} == {
            "occurred_at": "2020-03-01T12:00:00Z",
            "event_type": "users.session_revoked",
            "module": "users",
            "outcome": "success",
            "actor_type": "user",
            "org_id": event["org"],
            "request_id": None,
            "sealed": False,
            "details": {"session_id": event["session"], "reason": "admin"},
        }


class TestHistogram:
    def test_counts_per_bucket_failures_and_modules(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        insert_event(db, "users.login_failed", occurred_at=T0)
        insert_event(db, "users.login_failed", occurred_at=T0 + timedelta(minutes=10))
        insert_event(db, "core.flag_changed", occurred_at=T0 + timedelta(minutes=59))
        insert_event(db, "core.flag_changed", occurred_at=T0 + timedelta(hours=3))

        r = _get(
            client,
            admin,
            HISTOGRAM,
            occurred_from=T0.isoformat(),
            occurred_to=(T0 + timedelta(days=1)).isoformat(),
            bucket="1h",
        )

        assert r.status_code == 200, r.text
        assert r.json() == {
            "bucket": "1h",
            "buckets": [
                {
                    "start": "2020-03-01T12:00:00Z",
                    "count": 3,
                    "failures": 2,
                    "by_module": {"core": 1, "users": 2},
                },
                {
                    "start": "2020-03-01T15:00:00Z",
                    "count": 1,
                    "failures": 0,
                    "by_module": {"core": 1},
                },
            ],
        }

    def test_the_filters_apply(self, client: TestClient, db: Db, admin: Staff) -> None:
        insert_event(db, "users.login_failed", occurred_at=T0)
        insert_event(db, "core.flag_changed", occurred_at=T0)

        r = _get(client, admin, HISTOGRAM, **MARCH, bucket="1d", module="core")

        assert [b["by_module"] for b in r.json()["buckets"]] == [{"core": 1}]

    def test_more_than_500_buckets_is_a_422_at_bucket(
        self, client: TestClient, admin: Staff
    ) -> None:
        r = _get(
            client,
            admin,
            HISTOGRAM,
            occurred_from=T0.isoformat(),
            occurred_to=(T0 + timedelta(minutes=501)).isoformat(),
            bucket="1m",
        )

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == "query.bucket"

    @pytest.mark.parametrize("missing", ["occurred_from", "occurred_to"])
    def test_the_range_is_required(
        self, client: TestClient, admin: Staff, missing: str
    ) -> None:
        params = {k: v for k, v in MARCH.items() if k != missing}

        r = _get(client, admin, HISTOGRAM, **params, bucket="1d")

        assert_problem(r, 422, "validation_error")
        assert r.json()["errors"][0]["field"] == f"query.{missing}"


class TestOneEvent:
    def test_an_unsealed_event(self, client: TestClient, db: Db, admin: Staff) -> None:
        event_id = insert_event(db, "probe.happened", occurred_at=T0)

        r = _get(client, admin, f"{EVENTS}/{event_id}")

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == event_id
        assert (body["integrity"], body["sealed"], body["chain"], body["seq"]) == (
            "unsealed",
            False,
            None,
            None,
        )
        assert body["has_client_data"] is False

    def test_a_sealed_event_verifies_and_a_changed_one_does_not(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        event_id = insert_event(db, "probe.happened", occurred_at=T0)
        seal_at(db, date(2020, 3, 1))

        sealed = _get(client, admin, f"{EVENTS}/{event_id}").json()
        db.execute(
            "UPDATE audit_events SET details = jsonb_build_object('n', 1) "
            "WHERE id = CAST(:i AS uuid)",
            i=event_id,
        )
        changed = _get(client, admin, f"{EVENTS}/{event_id}").json()

        assert (sealed["integrity"], sealed["sealed"], sealed["chain"]) == (
            "ok",
            True,
            "2020-03-01",
        )
        assert sealed["row_hash"]
        assert sealed["prev_hash"]
        assert sealed["sealed_at"]
        assert changed["integrity"] == "mismatch"

    def test_an_unknown_event_is_a_404(self, client: TestClient, admin: Staff) -> None:
        r = _get(client, admin, f"{EVENTS}/{uuid.uuid4()}")

        assert_problem(r, 404, "audit_event_not_found")


class TestClientData:
    @pytest.fixture
    def event_id(self, db: Db) -> str:
        event_id = insert_event(db, "probe.happened", occurred_at=T0)
        db.execute(
            "INSERT INTO audit_event_pii (event_id, ip_address, user_agent) "
            "VALUES (CAST(:i AS uuid), '203.0.113.7', 'probe-agent')",
            i=event_id,
        )
        return event_id

    def test_an_admin_with_a_fresh_step_up_sees_it(
        self, client: TestClient, admin: Staff, event_id: str
    ) -> None:
        detail = _get(client, admin, f"{EVENTS}/{event_id}").json()
        r = _get(client, admin, f"{EVENTS}/{event_id}/client-data")

        assert detail["has_client_data"] is True
        assert r.status_code == 200, r.text
        assert r.json() == {
            "ip_address": "203.0.113.7",
            "user_agent": "probe-agent",
            "reason": None,
        }

    def test_it_holds_the_reason_text_of_a_change(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        """The text of an `AuditReason` is client data; its category is in `details`."""
        event_id = insert_event(db, "probe.happened", occurred_at=T0)
        db.execute(
            "INSERT INTO audit_event_pii (event_id, reason) "
            "VALUES (CAST(:i AS uuid), 'ticket from Carla Nordmann')",
            i=event_id,
        )

        detail = _get(client, admin, f"{EVENTS}/{event_id}").json()
        r = _get(client, admin, f"{EVENTS}/{event_id}/client-data")

        assert detail["has_client_data"] is True
        assert r.json() == {
            "ip_address": None,
            "user_agent": None,
            "reason": "ticket from Carla Nordmann",
        }

    def test_a_stale_step_up_is_a_403(
        self, client: TestClient, admin: Staff, event_id: str
    ) -> None:
        stale = forge_admin_access_token(
            admin.id, auth_time=datetime.now(UTC) - timedelta(hours=1)
        )

        r = client.get(f"{EVENTS}/{event_id}/client-data", headers=bearer(stale))

        assert_problem(r, 403, "step_up_required")

    def test_support_may_not_see_it(
        self, client: TestClient, support: Staff, event_id: str
    ) -> None:
        r = _get(client, support, f"{EVENTS}/{event_id}/client-data")

        assert_problem(r, 403, "permission_denied")

    def test_an_event_without_client_data_is_a_404(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        event_id = insert_event(db, "probe.happened", occurred_at=T0)

        r = _get(client, admin, f"{EVENTS}/{event_id}/client-data")

        assert_problem(r, 404, "audit_client_data_not_found")

    def test_a_read_is_recorded_once_with_the_admin_and_the_target(
        self, client: TestClient, db: Db, admin: Staff, staff: StaffFactory
    ) -> None:
        bob = staff("bob")
        about_bob = insert_event(
            db, "probe.happened", occurred_at=T0, target=subject(db, bob.id)
        )
        db.execute(
            "INSERT INTO audit_event_pii (event_id, ip_address) "
            "VALUES (CAST(:i AS uuid), '203.0.113.8')",
            i=about_bob,
        )

        r = _get(client, admin, f"{EVENTS}/{about_bob}/client-data")

        assert r.status_code == 200, r.text
        [read] = audit_events(db, READ_EVENT)
        assert read["actor_type"] == "admin"
        assert str(read["actor_pseudonym"]) == pseudonym_of(db, admin.id)
        assert read["target_ref"] == pseudonym_of(db, bob.id)
        assert read["details"] == {"event_id": about_bob}

    def test_a_read_of_an_event_without_a_user_has_no_target(
        self, client: TestClient, db: Db, admin: Staff, event_id: str
    ) -> None:
        assert (
            _get(client, admin, f"{EVENTS}/{event_id}/client-data").status_code == 200
        )

        [read] = audit_events(db, READ_EVENT)
        assert read["target_ref"] is None
        assert read["details"] == {"event_id": event_id}

    def test_a_404_records_nothing(
        self, client: TestClient, db: Db, admin: Staff
    ) -> None:
        event_id = insert_event(db, "probe.happened", occurred_at=T0)

        _get(client, admin, f"{EVENTS}/{event_id}/client-data")

        assert audit_events(db, READ_EVENT) == []

    def test_a_refused_step_up_records_nothing(
        self, client: TestClient, db: Db, admin: Staff, event_id: str
    ) -> None:
        stale = forge_admin_access_token(
            admin.id, auth_time=datetime.now(UTC) - timedelta(hours=1)
        )

        r = client.get(f"{EVENTS}/{event_id}/client-data", headers=bearer(stale))

        assert r.status_code == 403
        assert audit_events(db, READ_EVENT) == []

    def test_the_read_event_links_the_event_it_read(
        self, client: TestClient, admin: Staff, event_id: str
    ) -> None:
        _get(client, admin, f"{EVENTS}/{event_id}/client-data")

        r = _get(client, admin, event_type=READ_EVENT)

        [item] = r.json()["items"]
        [detail] = [ref for ref in item["refs"] if ref["role"] == "detail"]
        assert (detail["key"], detail["kind"], detail["id"]) == (
            "event_id",
            "audit.event",
            event_id,
        )


def test_the_event_types_come_from_the_registry(
    client: TestClient, support: Staff
) -> None:
    r = _get(client, support, f"{AUDIT_ADMIN}/event-types")

    assert r.status_code == 200, r.text
    modules = {entry["module"]: entry["types"] for entry in r.json()["modules"]}
    assert next(iter(modules)) == "core"
    assert {"users", "auth", "organizations"} <= set(modules)
    users = {t["event_type"]: t for t in modules["users"]}
    assert users["users.login_failed"] == {
        "event_type": "users.login_failed",
        "value": "login_failed",
        "failure": True,
    }
    assert users["users.password_changed"]["failure"] is False
    core = {t["event_type"] for t in modules["core"]}
    assert "core.chain_verified" in core
