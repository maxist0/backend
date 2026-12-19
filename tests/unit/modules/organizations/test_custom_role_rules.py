"""The pure rules of custom roles, groups, the transfer guard and explain.

A probe module declares a permission with an `.own` variant and an
implication chain, so the closure rules are visible; the built-in modules
declare no `.own` permission of their own.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import APIRouter
from sqlalchemy.dialects.postgresql import Range

from app.core import Module, OrgRole, Permission, Registry
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.organizations.errors import (
    BuiltinRoleImmutableError,
    GroupExceedsOwnPermissionsError,
    OwnRoleEditError,
    RoleExceedsOwnPermissionsError,
    UnknownPermissionError,
)
from app.modules.organizations.models import (
    OrganizationRole,
    OrgGroupMember,
    OrgRoleAssignment,
    OrgRolePermission,
    PrincipalType,
)
from app.modules.organizations.schemas import PermissionSourceKind
from app.modules.organizations.service._shared import (
    Access,
    assignment_response,
    check_group_within,
    check_known_permissions,
    group_member_response,
    permissions_of,
    role_permissions,
)
from app.modules.organizations.service.custom_roles import check_role_edit
from app.modules.organizations.service.explain import base_permissions, role_source
from app.modules.organizations.service.transfer import may_transfer
from app.modules.permissions.schemas import AssignmentStatus

EDIT = "probe:photo.edit"
EDIT_OWN = "probe:photo.edit.own"
VIEW = "probe:photo.view"
PLATFORM = "probe:system.inspect"
ROLE_READ = "organizations:role.read"
ROLE_ASSIGN = "organizations:role.assign"
MEMBER_READ = "organizations:member.read"
NOW = datetime(2031, 6, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture(scope="module")
def registry() -> Registry:
    probe = Module(
        name="probe",
        router=APIRouter(),
        permissions=(
            Permission(
                name=VIEW,
                scope="organization",
                description="See photos",
                default_roles=("member",),
            ),
            Permission(
                name=EDIT,
                scope="organization",
                description="Edit photos",
                implies=(VIEW,),
                own=True,
                default_roles=("admin",),
                default_roles_own=("member",),
            ),
            Permission(name=PLATFORM, scope="platform", description="Inspect"),
        ),
    )
    return build_registry((*MODULES, probe))


def _custom(*names: str) -> OrganizationRole:
    return OrganizationRole(
        id=uuid.uuid4(),
        name="Custom",
        permission_rows=[OrgRolePermission(permission=name) for name in names],
    )


def _builtin(key: OrgRole) -> OrganizationRole:
    return OrganizationRole(id=uuid.uuid4(), builtin_key=key, name=key.value)


def _caller(
    *permissions: str, owner: bool = False, roles: frozenset[uuid.UUID] = frozenset()
) -> Access:
    return Access(role_ids=roles, permissions=frozenset(permissions), owner=owner)


class TestPermissionsOf:
    def test_a_custom_role_holds_the_closure_of_its_ticked_names(
        self, registry: Registry
    ) -> None:
        assert role_permissions(registry, _custom(EDIT)) == {EDIT, EDIT_OWN, VIEW}

    def test_an_own_variant_alone_implies_nothing_else(
        self, registry: Registry
    ) -> None:
        assert role_permissions(registry, _custom(EDIT_OWN)) == {EDIT_OWN}

    def test_a_name_no_module_declares_is_ignored(self, registry: Registry) -> None:
        assert role_permissions(registry, _custom("gone:thing.use", VIEW)) == {VIEW}

    def test_a_platform_permission_is_ignored(self, registry: Registry) -> None:
        assert role_permissions(registry, _custom(PLATFORM)) == frozenset()

    @pytest.mark.parametrize("key", list(OrgRole))
    def test_a_default_role_ignores_stored_names(
        self, registry: Registry, key: OrgRole
    ) -> None:
        assert (
            permissions_of(registry, key, [EDIT]) == registry.org_role_permissions[key]
        )


class TestKnownPermissions:
    def test_declared_names_and_own_variants_pass_deduplicated(
        self, registry: Registry
    ) -> None:
        assert check_known_permissions(registry, [EDIT_OWN, VIEW, VIEW]) == {
            EDIT_OWN,
            VIEW,
        }

    def test_unknown_and_platform_names_are_listed(self, registry: Registry) -> None:
        with pytest.raises(UnknownPermissionError) as caught:
            check_known_permissions(registry, [VIEW, "x:y.z", PLATFORM])

        assert caught.value.extensions == {"permissions": [PLATFORM, "x:y.z"]}

    def test_an_empty_list_is_allowed(self, registry: Registry) -> None:
        assert check_known_permissions(registry, []) == frozenset()


class TestRoleEdit:
    @pytest.mark.parametrize("key", list(OrgRole))
    def test_a_default_role_is_never_edited_even_by_an_owner(
        self, registry: Registry, key: OrgRole
    ) -> None:
        with pytest.raises(BuiltinRoleImmutableError):
            check_role_edit(registry, _caller(owner=True), _builtin(key))

    def test_an_owner_edits_a_role_they_hold_and_one_that_holds_more(
        self, registry: Registry
    ) -> None:
        role = _custom(EDIT)

        check_role_edit(
            registry, _caller(owner=True, roles=frozenset({role.id})), role, [EDIT]
        )

    def test_a_holder_who_is_no_owner_may_not_edit_the_role(
        self, registry: Registry
    ) -> None:
        role = _custom(VIEW)

        with pytest.raises(OwnRoleEditError):
            check_role_edit(
                registry, _caller(VIEW, EDIT, roles=frozenset({role.id})), role
            )

    def test_the_role_as_it_is_must_be_within_the_callers_permissions(
        self, registry: Registry
    ) -> None:
        with pytest.raises(RoleExceedsOwnPermissionsError):
            check_role_edit(registry, _caller(VIEW), _custom(EDIT), [VIEW])

    def test_the_role_as_it_would_be_must_be_within_them(
        self, registry: Registry
    ) -> None:
        with pytest.raises(RoleExceedsOwnPermissionsError):
            check_role_edit(registry, _caller(VIEW), _custom(VIEW), [EDIT])

    def test_the_implications_of_the_new_names_count(self, registry: Registry) -> None:
        """`edit` implies `view`: a caller without `view` cannot tick `edit`."""
        with pytest.raises(RoleExceedsOwnPermissionsError):
            check_role_edit(registry, _caller(EDIT, EDIT_OWN), _custom(), [EDIT])

    def test_a_change_within_the_callers_permissions_passes(
        self, registry: Registry
    ) -> None:
        check_role_edit(registry, _caller(VIEW, EDIT, EDIT_OWN), _custom(VIEW), [EDIT])

    def test_a_change_without_new_permissions_checks_the_old_set_only(
        self, registry: Registry
    ) -> None:
        check_role_edit(registry, _caller(VIEW), _custom(VIEW))


class TestGroupWithin:
    def test_an_owner_changes_any_group(self, registry: Registry) -> None:
        check_group_within(registry, _caller(owner=True), [_custom(EDIT)])

    def test_a_group_role_that_holds_more_is_refused(self, registry: Registry) -> None:
        with pytest.raises(GroupExceedsOwnPermissionsError):
            check_group_within(registry, _caller(VIEW), [_custom(VIEW), _custom(EDIT)])

    def test_group_roles_within_the_callers_permissions_pass(
        self, registry: Registry
    ) -> None:
        check_group_within(registry, _caller(VIEW), [_custom(VIEW), _custom()])


class TestMayTransfer:
    def test_the_holder_hands_over_without_role_assign(self) -> None:
        me = uuid.uuid4()

        assert may_transfer(me, _caller(), me)

    def test_a_manager_needs_role_assign(self) -> None:
        assert may_transfer(uuid.uuid4(), _caller(ROLE_ASSIGN), uuid.uuid4())

    def test_anyone_else_may_not(self) -> None:
        assert not may_transfer(uuid.uuid4(), _caller(ROLE_READ), uuid.uuid4())


class TestExplainSources:
    def test_the_base_of_a_default_role_is_what_names_it(
        self, registry: Registry
    ) -> None:
        member = base_permissions(registry, _builtin(OrgRole.MEMBER))

        assert {VIEW, EDIT_OWN, MEMBER_READ} <= member
        assert EDIT not in member

    def test_the_base_of_a_custom_role_is_its_known_ticked_names(
        self, registry: Registry
    ) -> None:
        role = _custom(EDIT, "gone:thing.use", PLATFORM)

        assert base_permissions(registry, role) == {EDIT}

    def test_an_implied_permission_names_the_permission_that_implies_it(
        self, registry: Registry
    ) -> None:
        role = _custom(EDIT, VIEW)

        source = role_source(registry, role, None, VIEW)

        assert source is not None
        assert (source.kind, source.via) == (PermissionSourceKind.ROLE, [EDIT, VIEW])

    def test_an_own_variant_is_given_by_the_full_permission(
        self, registry: Registry
    ) -> None:
        source = role_source(registry, _custom(EDIT), None, EDIT_OWN)

        assert source is not None
        assert source.via == [EDIT]

    def test_a_role_through_a_group_names_the_group(self, registry: Registry) -> None:
        group_id = uuid.uuid4()

        source = role_source(registry, _custom(VIEW), group_id, VIEW)

        assert source is not None
        assert (source.kind, source.group_id) == (
            PermissionSourceKind.GROUP_ROLE,
            group_id,
        )

    def test_the_owner_role_is_ownership_without_via(self, registry: Registry) -> None:
        source = role_source(registry, _builtin(OrgRole.OWNER), None, VIEW)

        assert source is not None
        assert (source.kind, source.via) == (PermissionSourceKind.OWNERSHIP, [])

    def test_a_role_without_the_permission_is_no_source(
        self, registry: Registry
    ) -> None:
        assert role_source(registry, _custom(VIEW), None, EDIT) is None


class TestHistoryRows:
    def test_an_assignment_to_a_group_shows_the_group_not_a_user(self) -> None:
        group_id = uuid.uuid4()
        row = OrgRoleAssignment(
            id=uuid.uuid4(),
            role_id=uuid.uuid4(),
            principal_type=PrincipalType.GROUP,
            principal_id=group_id,
            valid=Range(NOW - HOUR, None, bounds="[)"),
            created_at=NOW - HOUR,
        )

        response = assignment_response(row, NOW)

        assert (response.principal_type, response.user_id, response.group_id) == (
            PrincipalType.GROUP,
            None,
            group_id,
        )

    @pytest.mark.parametrize(
        ("valid", "removed", "status"),
        [
            (Range(NOW - HOUR, None, bounds="[)"), False, AssignmentStatus.ACTIVE),
            (Range(NOW + HOUR, None, bounds="[)"), False, AssignmentStatus.SCHEDULED),
            (Range(NOW - 2 * HOUR, NOW, bounds="[)"), False, AssignmentStatus.ENDED),
            (Range(NOW - HOUR, None, bounds="[)"), True, AssignmentStatus.REVOKED),
        ],
        ids=["active", "scheduled", "ended", "removed"],
    )
    def test_a_group_member_row_has_the_status_of_its_range(
        self, *, valid: Range[datetime], removed: bool, status: AssignmentStatus
    ) -> None:
        row = OrgGroupMember(
            id=uuid.uuid4(),
            group_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            valid=valid,
            created_at=NOW - 2 * HOUR,
            removed_at=NOW if removed else None,
        )

        assert group_member_response(row, NOW).status is status
