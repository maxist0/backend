"""The `amr` claim of access tokens (RFC 8176): required, a short list of names."""

import uuid
from datetime import timedelta

import pytest

from app.core import create_access_token, decode_token, get_settings
from tests.helpers import forge_access_token, jwt_secret


def _decode(token: str) -> object:
    return decode_token(token, audience=get_settings().JWT_AUDIENCE)


def test_the_claim_round_trips() -> None:
    token = create_access_token(
        str(uuid.uuid7()),
        str(uuid.uuid7()),
        timedelta(minutes=15),
        amr=("pwd", "otp", "mfa"),
        audience=get_settings().JWT_AUDIENCE,
        auth_time=1_700_000_000,
    )

    decoded = decode_token(token, audience=get_settings().JWT_AUDIENCE)

    assert decoded is not None
    assert decoded.amr == ("pwd", "otp", "mfa")


def test_a_token_without_the_claim_is_refused() -> None:
    token = forge_access_token(str(uuid.uuid7()), secret=jwt_secret(), drop=("amr",))

    assert _decode(token) is None


@pytest.mark.parametrize(
    "amr",
    [[], "pwd", ["pwd", 1], [""], ["x" * 17], ["pwd"] * 9, {"pwd": True}],
)
def test_a_malformed_claim_is_refused(amr: object) -> None:
    token = forge_access_token(str(uuid.uuid7()), secret=jwt_secret(), amr=amr)

    assert _decode(token) is None
