"""Bounds of the request models of the organizations module.

Names are stripped and then 1 to 100 characters; reasons are at most 500;
unknown fields are refused (mass assignment); times need a zone; text that
PostgreSQL cannot store (NUL, a lone surrogate) is refused instead of failing
in the database.
"""

import secrets
import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core import REASON_MAX_LENGTH
from app.modules.organizations.schemas import (
    TOKEN_MAX_LENGTH,
    CreateInvitationRequest,
    CreateOrganizationRequest,
    CreateRoleAssignmentRequest,
    InvitationTokenRequest,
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

    def test_the_length_bound_counts_the_raw_input(
        self, model: type[CreateOrganizationRequest]
    ) -> None:
        # The OpenAPI schema states maxLength for the raw input.
        with pytest.raises(ValidationError):
            model(name="\r" + "n" * 100)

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


class TestCreateInvitationRequest:
    def test_the_address_is_stored_in_lower_case(self) -> None:
        body = CreateInvitationRequest(email="New.Hire@Example.COM", role_id=ROLE)

        assert body.email == "new.hire@example.com"
        assert str(body.role_id) == ROLE

    def test_an_address_of_the_longest_allowed_length_passes(self) -> None:
        # 64 characters local part, 255 in all (RFC 5321 allows 254, the
        # model's bound is 255).
        email = "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * 57 + ".com"
        assert len(email) <= 255

        assert CreateInvitationRequest(email=email, role_id=ROLE).email == email

    def test_an_address_over_255_characters_is_refused(self) -> None:
        email = "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * 63 + ".example"

        with pytest.raises(ValidationError):
            CreateInvitationRequest(email=email, role_id=ROLE)

    @pytest.mark.parametrize(
        "email",
        [
            "",
            "plain",
            "no-at.example.com",
            "a@",
            "@example.com",
            "a b@example.com",
            " a@example.com",
            "a@example.com ",
            "a@example.com\n",
            "a@example.com\x00",
            "Name <a@example.com>",
            "a@@example.com",
        ],
    )
    def test_a_malformed_address_is_refused(self, email: str) -> None:
        with pytest.raises(ValidationError):
            CreateInvitationRequest(email=email, role_id=ROLE)

    @pytest.mark.parametrize("email", [None, 7, ["a@example.com"], {"a": 1}, True])
    def test_an_address_that_is_not_a_string_is_refused(self, email: object) -> None:
        with pytest.raises(ValidationError):
            CreateInvitationRequest.model_validate({"email": email, "role_id": ROLE})

    @pytest.mark.parametrize("missing", ["email", "role_id"])
    def test_both_fields_are_required(self, missing: str) -> None:
        data = {"email": "a@example.com", "role_id": ROLE}
        del data[missing]

        with pytest.raises(ValidationError):
            CreateInvitationRequest.model_validate(data)

    @pytest.mark.parametrize("value", ["not-a-uuid", "", 7, None])
    def test_the_role_must_be_a_uuid(self, value: object) -> None:
        with pytest.raises(ValidationError):
            CreateInvitationRequest.model_validate(
                {"email": "a@example.com", "role_id": value}
            )

    @pytest.mark.parametrize(
        "field",
        ["org_id", "invited_by", "status", "token", "token_hash", "expires_at", "id"],
    )
    def test_an_unknown_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError) as caught:
            CreateInvitationRequest.model_validate(
                {"email": "a@example.com", "role_id": ROLE, field: "x"}
            )

        assert caught.value.errors()[0]["type"] == "extra_forbidden"


class TestInvitationTokenRequest:
    def test_a_token_as_the_app_issues_it_passes(self) -> None:
        token = "A" * 43

        assert InvitationTokenRequest(token=token).token == token

    @pytest.mark.parametrize("length", [1, TOKEN_MAX_LENGTH])
    def test_the_allowed_lengths_pass(self, length: int) -> None:
        assert len(InvitationTokenRequest(token="t" * length).token) == length

    @pytest.mark.parametrize("token", ["", "t" * (TOKEN_MAX_LENGTH + 1), "t" * 100_000])
    def test_an_empty_or_oversized_token_is_refused(self, token: str) -> None:
        with pytest.raises(ValidationError):
            InvitationTokenRequest(token=token)

    @pytest.mark.parametrize("token", [None, 7, ["t"], {"t": 1}, True])
    def test_a_token_that_is_not_a_string_is_refused(self, token: object) -> None:
        with pytest.raises(ValidationError):
            InvitationTokenRequest.model_validate({"token": token})

    def test_the_token_is_required(self) -> None:
        with pytest.raises(ValidationError):
            InvitationTokenRequest.model_validate({})

    @pytest.mark.parametrize("field", ["email", "org_id", "id"])
    def test_an_unknown_field_is_refused(self, field: str) -> None:
        with pytest.raises(ValidationError) as caught:
            InvitationTokenRequest.model_validate({"token": "t", field: "x"})

        assert caught.value.errors()[0]["type"] == "extra_forbidden"

    def test_the_bound_is_not_a_token_secret_check(self) -> None:
        """`secrets.token_urlsafe(32)` is 43 characters, far below the bound."""
        assert len(secrets.token_urlsafe(32)) <= TOKEN_MAX_LENGTH
