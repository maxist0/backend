"""The pure rules of the organizations module.

What a role holds (default and custom), the no-escalation checks of
assigning, editing roles and changing groups, the transfer guard, the explain
sources and the status of a history row. The checks at request time are in
`tests/integration/modules/organizations/`.
"""

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects.postgresql import Range

from app.core import InvalidValidityRangeError, OrgRole, Registry
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.organizations.errors import (
    OwnerOnlyError,
    RoleExceedsOwnPermissionsError,
)
from app.modules.organizations.models import (
    OrganizationRole,
    OrgRoleAssignment,
    PrincipalType,
)
from app.modules.organizations.service._shared import (
    Access,
    assignment_response,
    check_may_manage,
    end_now,
    role_permissions,
    validity,
)
from app.modules.permissions.schemas import AssignmentStatus

MEMBER_READ = "organizations:member.read"
ROLE_READ = "organizations:role.read"
NOW = datetime(2031, 6, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture(scope="module")
def registry() -> Registry:
    return build_registry(MODULES)


def _role(key: OrgRole | None) -> OrganizationRole:
    return OrganizationRole(builtin_key=key, name="role")


def _access(registry: Registry, key: OrgRole | None) -> Access:
    """What the holder of a default role has; `None`: a member with no role."""
    held = registry.org_role_permissions[key] if key else frozenset()
    return Access(role_ids=frozenset(), permissions=held, owner=key is OrgRole.OWNER)


class TestMayManage:
    @pytest.mark.parametrize("role", list(OrgRole))
    def test_an_owner_handles_every_default_role(
        self, registry: Registry, role: OrgRole
    ) -> None:
        check_may_manage(registry, _access(registry, OrgRole.OWNER), _role(role))

    @pytest.mark.parametrize(
        "caller", [OrgRole.ADMIN, OrgRole.MEMBER, OrgRole.GUEST, None]
    )
    def test_nobody_but_an_owner_handles_the_owner_role(
        self, registry: Registry, caller: OrgRole | None
    ) -> None:
        with pytest.raises(OwnerOnlyError):
            check_may_manage(registry, _access(registry, caller), _role(OrgRole.OWNER))

    @pytest.mark.parametrize("role", [OrgRole.ADMIN, OrgRole.MEMBER, OrgRole.GUEST])
    def test_an_admin_handles_roles_that_hold_no_more_than_the_admin(
        self, registry: Registry, role: OrgRole
    ) -> None:
        check_may_manage(registry, _access(registry, OrgRole.ADMIN), _role(role))

    @pytest.mark.parametrize(
        ("caller", "role"),
        [
            (OrgRole.MEMBER, OrgRole.ADMIN),
            (OrgRole.GUEST, OrgRole.ADMIN),
            (OrgRole.GUEST, OrgRole.MEMBER),
            (None, OrgRole.MEMBER),
        ],
    )
    def test_a_caller_may_not_hand_out_permissions_they_do_not_hold(
        self, registry: Registry, caller: OrgRole | None, role: OrgRole
    ) -> None:
        with pytest.raises(RoleExceedsOwnPermissionsError):
            check_may_manage(registry, _access(registry, caller), _role(role))

    @pytest.mark.parametrize(
        ("caller", "role"),
        [
            (OrgRole.MEMBER, OrgRole.MEMBER),
            (OrgRole.MEMBER, OrgRole.GUEST),
            (OrgRole.GUEST, OrgRole.GUEST),
            (None, OrgRole.GUEST),
        ],
    )
    def test_a_role_with_no_more_than_the_caller_holds_is_allowed(
        self, registry: Registry, caller: OrgRole | None, role: OrgRole
    ) -> None:
        check_may_manage(registry, _access(registry, caller), _role(role))

    def test_a_custom_role_without_ticked_permissions_holds_nothing(
        self, registry: Registry
    ) -> None:
        custom = _role(None)

        assert role_permissions(registry, custom) == frozenset()
        check_may_manage(registry, _access(registry, None), custom)

    def test_the_owner_check_comes_before_the_permission_check(
        self, registry: Registry
    ) -> None:
        """A member assigning `owner` is told `owner_only`, not `exceeds`."""
        with pytest.raises(OwnerOnlyError):
            check_may_manage(
                registry, _access(registry, OrgRole.MEMBER), _role(OrgRole.OWNER)
            )


class TestRolePermissions:
    @pytest.mark.parametrize("key", list(OrgRole))
    def test_a_default_role_holds_what_the_registry_says(
        self, registry: Registry, key: OrgRole
    ) -> None:
        assert (
            role_permissions(registry, _role(key)) == registry.org_role_permissions[key]
        )


class TestValidity:
    """`validity` takes the database clock as `now` (see `database_now`)."""

    def test_without_dates_the_role_starts_now_and_has_no_end(self) -> None:
        valid = validity(NOW, None, None)

        assert (valid.lower, valid.upper, valid.bounds) == (NOW, None, "[)")

    def test_a_start_in_the_past_is_clamped_to_now(self) -> None:
        valid = validity(NOW, NOW - timedelta(days=30), None)

        assert valid.lower == NOW

    def test_a_start_in_the_future_is_kept(self) -> None:
        start = NOW + timedelta(days=3)

        valid = validity(NOW, start, start + timedelta(days=1))

        assert (valid.lower, valid.upper) == (start, start + timedelta(days=1))

    def test_an_end_in_the_future_without_a_start_is_kept(self) -> None:
        assert validity(NOW, None, NOW + HOUR).upper == NOW + HOUR

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            (timedelta(days=2), timedelta(days=1)),
            (timedelta(days=1), timedelta(days=1)),
            (None, timedelta(days=-1)),
            (timedelta(days=-5), timedelta(days=-1)),
        ],
        ids=["end-before-start", "end-equals-start", "past-end", "past-range"],
    )
    def test_an_end_that_is_not_after_the_start_is_refused(
        self, start: timedelta | None, end: timedelta
    ) -> None:
        with pytest.raises(InvalidValidityRangeError):
            validity(NOW, NOW + start if start else None, NOW + end)

    def test_a_zone_other_than_utc_is_compared_by_the_instant(self) -> None:
        start = NOW + timedelta(days=1)
        plus_two = start.astimezone(timezone(timedelta(hours=2)))

        valid = validity(NOW, plus_two, start + HOUR)

        assert valid.lower == start


class TestEndNow:
    def test_a_range_that_started_ends_now_and_keeps_its_start(self) -> None:
        valid = Range(NOW - HOUR, None, bounds="[)")

        ended = end_now(valid, NOW)

        assert (ended.lower, ended.upper, ended.bounds) == (NOW - HOUR, NOW, "[)")

    def test_a_range_with_a_later_end_is_cut_to_now(self) -> None:
        valid = Range(NOW - HOUR, NOW + HOUR, bounds="[)")

        assert end_now(valid, NOW).upper == NOW

    def test_a_range_that_has_not_started_is_left_alone(self) -> None:
        valid = Range(NOW + HOUR, NOW + 2 * HOUR, bounds="[)")

        assert end_now(valid, NOW) == valid

    def test_a_range_that_starts_exactly_now_is_left_alone(self) -> None:
        """An empty range `[now, now)` would be invalid state; the start stays."""
        valid = Range(NOW, None, bounds="[)")

        assert end_now(valid, NOW) == valid


class TestAssignmentStatus:
    @staticmethod
    def _status(
        valid: Range[datetime], *, revoked: bool = False, now: datetime = NOW
    ) -> AssignmentStatus:
        row = OrgRoleAssignment(
            id=uuid.uuid4(),
            role_id=uuid.uuid4(),
            principal_type=PrincipalType.USER,
            principal_id=uuid.uuid4(),
            valid=valid,
            created_at=NOW - 2 * HOUR,
            revoked_at=NOW - HOUR if revoked else None,
        )
        return assignment_response(row, now).status

    def test_a_range_that_contains_now_is_active(self) -> None:
        assert (
            self._status(Range(NOW - HOUR, None, bounds="[)"))
            is AssignmentStatus.ACTIVE
        )
        assert (
            self._status(Range(NOW - HOUR, NOW + HOUR, bounds="[)"))
            is AssignmentStatus.ACTIVE
        )

    def test_the_start_is_inclusive(self) -> None:
        assert self._status(Range(NOW, None, bounds="[)")) is AssignmentStatus.ACTIVE

    def test_a_range_that_starts_later_is_scheduled(self) -> None:
        assert (
            self._status(Range(NOW + HOUR, None, bounds="[)"))
            is AssignmentStatus.SCHEDULED
        )

    def test_the_end_is_exclusive(self) -> None:
        assert (
            self._status(Range(NOW - HOUR, NOW, bounds="[)")) is AssignmentStatus.ENDED
        )

    def test_a_range_that_ended_before_is_ended(self) -> None:
        assert (
            self._status(Range(NOW - 2 * HOUR, NOW - HOUR, bounds="[)"))
            is AssignmentStatus.ENDED
        )

    @pytest.mark.parametrize(
        "valid",
        [
            Range(NOW - HOUR, None, bounds="[)"),
            Range(NOW + HOUR, None, bounds="[)"),
            Range(NOW - 2 * HOUR, NOW - HOUR, bounds="[)"),
        ],
        ids=["active", "scheduled", "ended"],
    )
    def test_a_revocation_wins_over_the_range(self, valid: Range[datetime]) -> None:
        assert self._status(valid, revoked=True) is AssignmentStatus.REVOKED
