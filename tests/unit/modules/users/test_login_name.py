"""`parse_login_name`: a login names the account by username or by email address.

A username never contains `@`, so the kinds never overlap; an address is
normalized as at registration; anything else names no account.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import TypeAdapter

from app.modules.users.models import LoginMethod
from app.modules.users.schemas import (
    LoginName,
    NormalizedEmail,
    is_username,
    parse_login_name,
)

_REGISTERED = TypeAdapter(NormalizedEmail)


@pytest.mark.parametrize("name", ["alice", "Alice", "bob_42", "x-y"])
def test_a_username_is_looked_up_as_submitted(name: str) -> None:
    assert parse_login_name(name) == LoginName(LoginMethod.USERNAME, name)


@pytest.mark.parametrize(
    ("submitted", "looked_up"),
    [
        ("alice@example.com", "alice@example.com"),
        ("Alice@Example.COM", "alice@example.com"),
        ("ALICE@EXAMPLE.COM", "alice@example.com"),
    ],
)
def test_an_address_is_looked_up_in_lower_case(submitted: str, looked_up: str) -> None:
    assert parse_login_name(submitted) == LoginName(LoginMethod.EMAIL, looked_up)


def test_an_address_is_normalized_like_at_registration() -> None:
    # "é" as e + combining accent: registration stores the composed form.
    decomposed = "rené@example.com"

    parsed = parse_login_name(decomposed)

    assert parsed is not None
    assert parsed.value == _REGISTERED.validate_python(decomposed)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "has space",
        "名前",
        "@",
        "no-domain@",
        "@example.com",
        "two@@example.com",
        "alice@example.com\n",
        " alice@example.com",
        "Alice <alice@example.com>",
        "a" * 250 + "@example.com",
    ],
)
def test_anything_else_names_no_account(name: str) -> None:
    assert parse_login_name(name) is None


@given(st.text(max_size=80))
def test_every_input_is_a_username_an_address_or_nothing(name: str) -> None:
    parsed = parse_login_name(name)

    if is_username(name):
        assert parsed == LoginName(LoginMethod.USERNAME, name)
    elif parsed is not None:
        assert parsed.method is LoginMethod.EMAIL
        assert "@" in name
        assert parsed.value == parsed.value.lower()
        assert parsed.value == _REGISTERED.validate_python(name)
