"""Access tokens under generated input: issued tokens decode, nothing else does."""

import string
import uuid
from datetime import timedelta

from hypothesis import given
from hypothesis import strategies as st

from app.core import create_access_token, decode_token, get_settings

_AMR = st.lists(
    st.text(string.ascii_lowercase, min_size=1, max_size=16), min_size=1, max_size=8
)
_BASE64URL = string.ascii_letters + string.digits + "-_"
# 2001-09-09 to 2286-11-20 in seconds since the epoch.
_AUTH_TIME = st.integers(min_value=1_000_000_000, max_value=9_999_999_999)


def _issue(user_id: str, session_id: str, amr: list[str], auth_time: int) -> str:
    return create_access_token(
        user_id,
        session_id,
        timedelta(minutes=15),
        amr=amr,
        audience=get_settings().JWT_AUDIENCE,
        auth_time=auth_time,
    )


def _decode(token: str) -> object:
    return decode_token(token, audience=get_settings().JWT_AUDIENCE)


@given(st.uuids(), st.uuids(), _AMR, _AUTH_TIME)
def test_every_issued_token_decodes_to_its_claims(
    user_id: uuid.UUID, session_id: uuid.UUID, amr: list[str], auth_time: int
) -> None:
    token = _issue(str(user_id), str(session_id), amr, auth_time)

    decoded = decode_token(token, audience=get_settings().JWT_AUDIENCE)

    assert decoded is not None
    assert (
        decoded.user_id,
        decoded.session_id,
        decoded.amr,
        decoded.auth_time,
    ) == (str(user_id), str(session_id), tuple(amr), auth_time)


@given(st.text(max_size=2048))
def test_any_text_is_refused_without_raising(token: str) -> None:
    assert _decode(token) is None


@given(st.data())
def test_a_token_with_one_character_changed_is_refused(data: st.DataObject) -> None:
    token = _issue(str(uuid.uuid7()), str(uuid.uuid7()), ["pwd"], 1_700_000_000)
    # The last character of a base64url segment carries spare bits that
    # decoding drops, so changing it may leave the bytes as they were.
    positions = [i for i in range(len(token) - 1) if "." not in token[i : i + 2]]
    i = data.draw(st.sampled_from(positions))
    replacement = data.draw(st.sampled_from(_BASE64URL.replace(token[i], "")))

    assert _decode(token[:i] + replacement + token[i + 1 :]) is None
