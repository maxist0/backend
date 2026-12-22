"""The audience and the `auth_time` claim of access tokens (ADR 0021).

A token of the public API is never accepted as an admin token and the other
way round; `auth_time` is required, a positive whole number of seconds.
"""

import uuid
from datetime import timedelta

import pytest

from app.core import create_access_token, decode_token, get_settings
from tests.helpers import forge_access_token, jwt_secret


def _issue(audience: str, auth_time: int = 1_700_000_000) -> str:
    return create_access_token(
        str(uuid.uuid7()),
        str(uuid.uuid7()),
        timedelta(minutes=15),
        amr=("pwd", "otp", "mfa"),
        audience=audience,
        auth_time=auth_time,
    )


def test_the_admin_audience_is_derived_from_the_public_one() -> None:
    settings = get_settings()

    assert settings.admin_audience == f"{settings.JWT_AUDIENCE}-admin"


def test_a_public_token_is_refused_as_an_admin_token() -> None:
    settings = get_settings()
    token = _issue(settings.JWT_AUDIENCE)

    assert decode_token(token, audience=settings.JWT_AUDIENCE) is not None
    assert decode_token(token, audience=settings.admin_audience) is None


def test_an_admin_token_is_refused_as_a_public_token() -> None:
    settings = get_settings()
    token = _issue(settings.admin_audience)

    assert decode_token(token, audience=settings.admin_audience) is not None
    assert decode_token(token, audience=settings.JWT_AUDIENCE) is None


def test_the_auth_time_round_trips() -> None:
    settings = get_settings()

    decoded = decode_token(
        _issue(settings.JWT_AUDIENCE, auth_time=1_765_000_123),
        audience=settings.JWT_AUDIENCE,
    )

    assert decoded is not None
    assert decoded.auth_time == 1_765_000_123


def test_a_token_without_auth_time_is_refused() -> None:
    token = forge_access_token(
        str(uuid.uuid7()), secret=jwt_secret(), drop=("auth_time",)
    )

    assert decode_token(token, audience=get_settings().JWT_AUDIENCE) is None


@pytest.mark.parametrize("auth_time", [0, -5, True, "1700000000", 1.7e9, None])
def test_a_malformed_auth_time_is_refused(auth_time: object) -> None:
    token = forge_access_token(
        str(uuid.uuid7()), secret=jwt_secret(), auth_time=auth_time
    )

    assert decode_token(token, audience=get_settings().JWT_AUDIENCE) is None
