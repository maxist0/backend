"""Access tokens under generated input: issued tokens decode, nothing else does."""

import string
import uuid

from hypothesis import given
from hypothesis import strategies as st

from app.core import create_access_token, decode_token

_AMR = st.lists(
    st.text(string.ascii_lowercase, min_size=1, max_size=16), min_size=1, max_size=8
)
_BASE64URL = string.ascii_letters + string.digits + "-_"


@given(st.uuids(), st.uuids(), _AMR)
def test_every_issued_token_decodes_to_its_claims(
    user_id: uuid.UUID, session_id: uuid.UUID, amr: list[str]
) -> None:
    token = create_access_token(str(user_id), str(session_id), amr=amr)

    decoded = decode_token(token)

    assert decoded is not None
    assert (decoded.user_id, decoded.session_id, decoded.amr) == (
        str(user_id),
        str(session_id),
        tuple(amr),
    )


@given(st.text(max_size=2048))
def test_any_text_is_refused_without_raising(token: str) -> None:
    assert decode_token(token) is None


@given(st.data())
def test_a_token_with_one_character_changed_is_refused(data: st.DataObject) -> None:
    token = create_access_token(str(uuid.uuid7()), str(uuid.uuid7()), amr=["pwd"])
    # The last character of a base64url segment carries spare bits that
    # decoding drops, so changing it may leave the bytes as they were.
    positions = [i for i in range(len(token) - 1) if "." not in token[i : i + 2]]
    i = data.draw(st.sampled_from(positions))
    replacement = data.draw(st.sampled_from(_BASE64URL.replace(token[i], "")))

    assert decode_token(token[:i] + replacement + token[i + 1 :]) is None
