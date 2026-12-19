"""Bounds of the request models of custom roles, groups, transfers and principals."""

import uuid

import pytest
from pydantic import ValidationError

from app.modules.organizations.models import PERMISSION_MAX_LENGTH
from app.modules.organizations.schemas import (
    MAX_HOLDERS_LIMIT,
    PERMISSIONS_PER_REQUEST_MAX,
    AddGroupMemberRequest,
    CreateGroupRequest,
    CreateRoleAssignmentRequest,
    CreateRoleRequest,
    PreviewRoleRequest,
    TransferRoleRequest,
    UpdateGroupRequest,
    UpdateRoleRequest,
)

ID = str(uuid.UUID(int=1))
OTHER = str(uuid.UUID(int=2))
PERMISSION = "organizations:role.read"
UNSTORABLE = ["a\x00b", "a\ud800b"]


class TestPrincipal:
    def test_a_member_or_a_group_passes(self) -> None:
        by_user = CreateRoleAssignmentRequest.model_validate(
            {"user_id": ID, "role_id": OTHER}
        )
        by_group = CreateRoleAssignmentRequest.model_validate(
            {"group_id": ID, "role_id": OTHER}
        )

        assert (by_user.user_id, by_user.group_id) == (uuid.UUID(ID), None)
        assert (by_group.user_id, by_group.group_id) == (None, uuid.UUID(ID))

    @pytest.mark.parametrize(
        "principal",
        [{}, {"user_id": ID, "group_id": OTHER}, {"user_id": None, "group_id": None}],
        ids=["none", "both", "both-null"],
    )
    def test_exactly_one_principal_is_needed(
        self, principal: dict[str, object]
    ) -> None:
        with pytest.raises(ValidationError, match="exactly one"):
            CreateRoleAssignmentRequest.model_validate({"role_id": OTHER, **principal})


class TestCreateRoleRequest:
    def test_only_the_name_is_required(self) -> None:
        body = CreateRoleRequest(name=" Auditor ")

        assert (body.name, body.permissions, body.max_holders) == ("Auditor", [], None)

    @pytest.mark.parametrize("limit", [1, MAX_HOLDERS_LIMIT])
    def test_the_holder_limit_bounds_pass(self, limit: int) -> None:
        assert CreateRoleRequest(name="r", max_holders=limit).max_holders == limit

    @pytest.mark.parametrize("limit", [0, -1, MAX_HOLDERS_LIMIT + 1])
    def test_a_holder_limit_out_of_bounds_is_refused(self, limit: int) -> None:
        with pytest.raises(ValidationError):
            CreateRoleRequest(name="r", max_holders=limit)

    def test_the_permission_list_is_bounded(self) -> None:
        CreateRoleRequest(
            name="r", permissions=[PERMISSION] * PERMISSIONS_PER_REQUEST_MAX
        )
        with pytest.raises(ValidationError):
            CreateRoleRequest(
                name="r", permissions=[PERMISSION] * (PERMISSIONS_PER_REQUEST_MAX + 1)
            )

    @pytest.mark.parametrize(
        "name", ["", "p" * (PERMISSION_MAX_LENGTH + 1), *UNSTORABLE]
    )
    def test_a_bad_permission_name_is_refused(self, name: str) -> None:
        with pytest.raises(ValidationError):
            CreateRoleRequest(name="r", permissions=[name])

    def test_the_description_is_bounded(self) -> None:
        CreateRoleRequest(name="r", description="d" * 500)
        with pytest.raises(ValidationError):
            CreateRoleRequest(name="r", description="d" * 501)

    @pytest.mark.parametrize("field", ["key", "builtin", "org_id", "deleted_at"])
    def test_an_unknown_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError):
            CreateRoleRequest.model_validate({"name": "r", field: "x"})


class TestUpdateRoleRequest:
    def test_an_empty_body_changes_nothing(self) -> None:
        assert UpdateRoleRequest().model_fields_set == set()

    def test_null_clears_the_description_and_the_limit(self) -> None:
        body = UpdateRoleRequest.model_validate(
            {"description": None, "max_holders": None}
        )

        assert body.model_fields_set == {"description", "max_holders"}

    @pytest.mark.parametrize("field", ["name", "permissions"])
    def test_null_is_refused_for_the_name_and_the_list(self, field: str) -> None:
        with pytest.raises(ValidationError, match="must not be null"):
            UpdateRoleRequest.model_validate({field: None})

    def test_an_empty_list_unticks_everything(self) -> None:
        assert UpdateRoleRequest(permissions=[]).permissions == []


class TestPreviewRoleRequest:
    def test_the_list_is_required(self) -> None:
        with pytest.raises(ValidationError):
            PreviewRoleRequest.model_validate({})


class TestTransferRoleRequest:
    def test_giver_and_receiver_are_required(self) -> None:
        with pytest.raises(ValidationError):
            TransferRoleRequest.model_validate({"from_user_id": ID})

    def test_a_time_needs_a_zone(self) -> None:
        with pytest.raises(ValidationError):
            TransferRoleRequest.model_validate(
                {"from_user_id": ID, "to_user_id": OTHER, "at": "2031-01-01T00:00:00"}
            )

    def test_an_unknown_field_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            TransferRoleRequest.model_validate(
                {"from_user_id": ID, "to_user_id": OTHER, "role_id": ID}
            )


class TestGroupRequests:
    def test_a_group_name_is_stripped_and_bounded(self) -> None:
        assert CreateGroupRequest(name="  Team B ").name == "Team B"
        with pytest.raises(ValidationError):
            CreateGroupRequest(name=" ")

    def test_a_patch_refuses_a_null_name(self) -> None:
        with pytest.raises(ValidationError, match="must not be null"):
            UpdateGroupRequest.model_validate({"name": None})

    def test_a_patch_may_clear_the_description(self) -> None:
        body = UpdateGroupRequest.model_validate({"description": None})

        assert body.model_fields_set == {"description"}

    def test_a_member_needs_a_user_and_times_need_a_zone(self) -> None:
        with pytest.raises(ValidationError):
            AddGroupMemberRequest.model_validate({})
        with pytest.raises(ValidationError):
            AddGroupMemberRequest.model_validate(
                {"user_id": ID, "ends_at": "2031-01-01T00:00:00"}
            )
