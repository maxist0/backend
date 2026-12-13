"""Bounds of the request models of the organizations module.

Names are stripped and then 1 to 100 characters; reasons are at most 500;
unknown fields are refused (mass assignment); times need a zone; text that
PostgreSQL cannot store (NUL, a lone surrogate) is refused instead of failing
in the database.
"""

import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core import REASON_MAX_LENGTH
from app.modules.organizations.schemas import (
    CreateOrganizationRequest,
    CreateRoleAssignmentRequest,
    RevokeRequest,
    UpdateOrganizationRequest,
)

USER = str(uuid.UUID(int=1))
ROLE = str(uuid.UUID(int=2))
NAME_MODELS = [CreateOrganizationRequest, UpdateOrganizationRequest]
# Letters, digits and the whitespace every `strip` agrees on.
NAME_ALPHABET = st.sampled_from(" \t\nabcXYZ0123äöü")
# PostgreSQL cannot store NUL, and a lone surrogate is no UTF-8.
UNSTORABLE = ["a\x00b", "\x00", "a\ud800b"]


def _assignment(**extra: object) -> CreateRoleAssignmentRequest:
    return CreateRoleAssignmentRequest.model_validate(
        {"user_id": USER, "role_id": ROLE, **extra}
    )


def test_the_reason_limit_is_500() -> None:
    assert REASON_MAX_LENGTH == 500


@pytest.mark.parametrize("model", NAME_MODELS)
class TestName:
    def test_surrounding_whitespace_is_stripped(
        self, model: type[CreateOrganizationRequest]
    ) -> None:
        assert model(name="  Acme GmbH \t\n").name == "Acme GmbH"

    @pytest.mark.parametrize("length", [1, 100])
    def test_the_allowed_lengths_pass(
        self, model: type[CreateOrganizationRequest], length: int
    ) -> None:
        assert len(model(name="n" * length).name) == length

    def test_the_length_counts_after_stripping(
        self, model: type[CreateOrganizationRequest]
    ) -> None:
        assert len(model(name="  " + "n" * 100 + "  ").name) == 100

    @pytest.mark.parametrize("name", ["", " ", "\t\n", "n" * 101, " " + "n" * 101])
    def test_an_empty_blank_or_long_name_is_refused(
        self, model: type[CreateOrganizationRequest], name: str
    ) -> None:
        with pytest.raises(ValidationError):
            model(name=name)

    @pytest.mark.parametrize("name", [None, 7, ["Acme"], {"a": 1}, True])
    def test_a_name_that_is_not_a_string_is_refused(
        self, model: type[CreateOrganizationRequest], name: object
    ) -> None:
        with pytest.raises(ValidationError):
            model.model_validate({"name": name})

    @pytest.mark.parametrize("name", UNSTORABLE)
    def test_a_name_the_database_cannot_store_is_refused(
        self, model: type[CreateOrganizationRequest], name: str
    ) -> None:
        with pytest.raises(ValidationError):
            model(name=name)

    def test_the_name_is_required(self, model: type[CreateOrganizationRequest]) -> None:
        with pytest.raises(ValidationError):
            model.model_validate({})

    @pytest.mark.parametrize("field", ["id", "created_by", "org_id", "role"])
    def test_an_unknown_field_is_refused(
        self, model: type[CreateOrganizationRequest], field: str
    ) -> None:
        with pytest.raises(ValidationError) as caught:
            model.model_validate({"name": "Acme", field: "x"})

        assert caught.value.errors()[0]["type"] == "extra_forbidden"

    @given(name=st.text(alphabet=NAME_ALPHABET, max_size=130))
    def test_a_name_is_accepted_exactly_when_it_has_1_to_100_characters_stripped(
        self, model: type[CreateOrganizationRequest], name: str
    ) -> None:
        """Surrounding whitespace is stripped; a tab or line break inside is refused."""
        stripped = name.strip()
        inner_control = any(ch in stripped for ch in "\t\n")
        if 1 <= len(stripped) <= 100 and not inner_control:
            assert model(name=name).name == stripped
        else:
            with pytest.raises(ValidationError):
                model(name=name)


class TestCreateRoleAssignmentRequest:
    def test_only_the_member_and_the_role_are_required(self) -> None:
        body = _assignment()

        assert (body.starts_at, body.ends_at, body.reason) == (None, None, None)
        assert (str(body.user_id), str(body.role_id)) == (USER, ROLE)

    @pytest.mark.parametrize("missing", ["user_id", "role_id"])
    def test_the_ids_are_required(self, missing: str) -> None:
        data = {"user_id": USER, "role_id": ROLE}
        del data[missing]

        with pytest.raises(ValidationError):
            CreateRoleAssignmentRequest.model_validate(data)

    @pytest.mark.parametrize("field", ["user_id", "role_id"])
    @pytest.mark.parametrize("value", ["not-a-uuid", "", 7, None])
    def test_an_id_must_be_a_uuid(self, field: str, value: object) -> None:
        with pytest.raises(ValidationError):
            _assignment(**{field: value})

    @pytest.mark.parametrize("length", [0, 1, REASON_MAX_LENGTH])
    def test_a_reason_up_to_500_characters_passes(self, length: int) -> None:
        assert _assignment(reason="r" * length).reason == "r" * length

    def test_a_reason_of_501_characters_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            _assignment(reason="r" * (REASON_MAX_LENGTH + 1))

    @pytest.mark.parametrize("reason", UNSTORABLE)
    def test_a_reason_the_database_cannot_store_is_refused(self, reason: str) -> None:
        with pytest.raises(ValidationError):
            _assignment(reason=reason)

    @pytest.mark.parametrize("field", ["starts_at", "ends_at"])
    def test_a_time_with_a_zone_passes(self, field: str) -> None:
        body = _assignment(**{field: "2031-01-01T10:00:00+02:00"})

        assert getattr(body, field).utcoffset() is not None

    @pytest.mark.parametrize("field", ["starts_at", "ends_at"])
    @pytest.mark.parametrize(
        "value", ["2031-01-01T10:00:00", "2031-01-01", "soon", [1]]
    )
    def test_a_time_without_a_zone_or_not_a_time_is_refused(
        self, field: str, value: object
    ) -> None:
        with pytest.raises(ValidationError):
            _assignment(**{field: value})

    @pytest.mark.parametrize(
        "field", ["org_id", "granted_by", "principal_id", "status", "id", "valid"]
    )
    def test_an_unknown_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError) as caught:
            _assignment(**{field: "x"})

        assert caught.value.errors()[0]["type"] == "extra_forbidden"


class TestRevokeRequest:
    def test_an_empty_body_is_fine(self) -> None:
        assert RevokeRequest().reason is None

    def test_the_reason_is_bounded(self) -> None:
        assert RevokeRequest(reason="r" * REASON_MAX_LENGTH).reason

        with pytest.raises(ValidationError):
            RevokeRequest(reason="r" * (REASON_MAX_LENGTH + 1))

    @pytest.mark.parametrize("reason", UNSTORABLE)
    def test_a_reason_the_database_cannot_store_is_refused(self, reason: str) -> None:
        with pytest.raises(ValidationError):
            RevokeRequest(reason=reason)

    @pytest.mark.parametrize("field", ["revoked_by", "revoked_at", "status"])
    def test_an_unknown_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError):
            RevokeRequest.model_validate({field: "x"})
