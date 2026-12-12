"""TOTP codes, the encryption of TOTP secrets, and recovery codes."""

import re
import uuid
from datetime import UTC, datetime

import pyotp
import pytest
from cryptography.exceptions import InvalidTag
from hypothesis import assume, given
from hypothesis import strategies as st

from app.modules.users.service import (
    RECOVERY_CODE_COUNT,
    decrypt_secret,
    encrypt_secret,
    new_recovery_codes,
    normalize_recovery_code,
    totp_step,
)

# RFC 6238 Appendix B: the SHA-1 seed "12345678901234567890" in base32. The
# 6-digit code is the last six digits of the RFC's 8-digit value.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
RFC_VECTORS = [
    (59, "287082"),
    (1_111_111_109, "081804"),
    (1_111_111_111, "050471"),
    (1_234_567_890, "005924"),
    (2_000_000_000, "279037"),
]
# Crockford base32, the documented alphabet of recovery codes.
RECOVERY_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


class TestTotpStep:
    @pytest.mark.parametrize(("seconds", "code"), RFC_VECTORS)
    def test_rfc_6238_vectors_match_their_step(self, seconds: int, code: str) -> None:
        assert totp_step(RFC_SECRET, code, _at(seconds)) == seconds // 30

    def test_the_previous_and_the_next_step_count(self) -> None:
        seconds, code = RFC_VECTORS[3]

        assert totp_step(RFC_SECRET, code, _at(seconds + 30)) == seconds // 30
        assert totp_step(RFC_SECRET, code, _at(seconds - 30)) == seconds // 30

    def test_two_steps_away_is_refused(self) -> None:
        seconds, code = RFC_VECTORS[3]

        assert totp_step(RFC_SECRET, code, _at(seconds + 60)) is None
        assert totp_step(RFC_SECRET, code, _at(seconds - 60)) is None

    @pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef", "٠٠٥٩٢٤"])
    def test_anything_but_six_ascii_digits_is_refused(self, code: str) -> None:
        assert totp_step(RFC_SECRET, code, _at(RFC_VECTORS[3][0])) is None

    # From the second step on: in the first 30 s after the epoch the window
    # would reach step -1, which pyotp refuses; `now` is never that early.
    @given(st.integers(min_value=30, max_value=2**33))
    def test_the_code_of_any_moment_matches_its_step(self, seconds: int) -> None:
        totp = pyotp.TOTP(RFC_SECRET)
        code = totp.at(seconds)
        # The latest matching step wins; skip the rare next step with the same code.
        assume(totp.at(seconds + 30) != code)

        assert totp_step(RFC_SECRET, code, _at(seconds)) == seconds // 30

    @given(st.text(max_size=12))
    def test_only_six_ascii_digits_can_match(self, code: str) -> None:
        assume(not (len(code) == 6 and code.isascii() and code.isdigit()))

        assert totp_step(RFC_SECRET, code, _at(RFC_VECTORS[3][0])) is None


class TestSecretEncryption:
    @given(st.text(max_size=64), st.uuids(), st.uuids())
    def test_any_secret_round_trips_on_its_row(
        self, secret: str, user_id: uuid.UUID, method_id: uuid.UUID
    ) -> None:
        stored = encrypt_secret(secret, user_id=user_id, method_id=method_id)

        assert decrypt_secret(stored, user_id=user_id, method_id=method_id) == secret

    def test_round_trip(self) -> None:
        user_id, method_id = uuid.uuid7(), uuid.uuid7()

        stored = encrypt_secret(RFC_SECRET, user_id=user_id, method_id=method_id)

        assert stored.startswith("v1:")
        assert RFC_SECRET not in stored
        assert (
            decrypt_secret(stored, user_id=user_id, method_id=method_id) == RFC_SECRET
        )

    def test_each_encryption_uses_a_fresh_nonce(self) -> None:
        ids = {"user_id": uuid.uuid7(), "method_id": uuid.uuid7()}

        assert encrypt_secret(RFC_SECRET, **ids) != encrypt_secret(RFC_SECRET, **ids)

    def test_a_ciphertext_moved_to_another_row_does_not_decrypt(self) -> None:
        user_id, method_id = uuid.uuid7(), uuid.uuid7()
        stored = encrypt_secret(RFC_SECRET, user_id=user_id, method_id=method_id)

        with pytest.raises(InvalidTag):
            decrypt_secret(stored, user_id=uuid.uuid7(), method_id=method_id)
        with pytest.raises(InvalidTag):
            decrypt_secret(stored, user_id=user_id, method_id=uuid.uuid7())

    def test_an_unknown_version_is_refused(self) -> None:
        user_id, method_id = uuid.uuid7(), uuid.uuid7()
        stored = encrypt_secret(RFC_SECRET, user_id=user_id, method_id=method_id)

        with pytest.raises(ValueError, match="version"):
            decrypt_secret(
                "v2:" + stored.removeprefix("v1:"), user_id=user_id, method_id=method_id
            )


class TestRecoveryCodes:
    def test_ten_distinct_codes_in_groups_of_four(self) -> None:
        codes = new_recovery_codes()

        assert len(codes) == RECOVERY_CODE_COUNT == 10
        assert len(set(codes)) == len(codes)
        for code in codes:
            assert re.fullmatch(
                r"[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){3}", code
            )

    def test_a_code_is_its_own_stored_form_without_hyphens(self) -> None:
        code = new_recovery_codes()[0]

        assert normalize_recovery_code(code) == code.replace("-", "")

    @pytest.mark.parametrize(
        ("typed", "stored"),
        [
            ("abcd-efgh-jkmn-pqrs", "ABCDEFGHJKMNPQRS"),
            ("ABCD EFGH JKMN PQRS", "ABCDEFGHJKMNPQRS"),
            ("ABCDEFGHJKMNPQRS", "ABCDEFGHJKMNPQRS"),
            ("OOOO-IIII-LLLL-0000", "0000111111110000"),
        ],
    )
    def test_case_separators_and_look_alikes_do_not_matter(
        self, typed: str, stored: str
    ) -> None:
        assert normalize_recovery_code(typed) == stored

    @pytest.mark.parametrize(
        "typed", ["", "ABCD-EFGH-JKMN", "ABCD-EFGH-JKMN-PQRS-T", "UUUU-UUUU-UUUU-UUUU"]
    )
    def test_anything_else_is_no_code(self, typed: str) -> None:
        assert normalize_recovery_code(typed) is None

    @given(st.text(RECOVERY_ALPHABET, min_size=16, max_size=16), st.data())
    def test_any_spelling_of_a_code_gives_its_stored_form(
        self, stored: str, data: st.DataObject
    ) -> None:
        separators = st.sampled_from(["", "", "-", " "])
        typed = "".join(
            data.draw(separators) + (ch.lower() if data.draw(st.booleans()) else ch)
            for ch in stored
        )

        assert normalize_recovery_code(typed) == stored

    @given(st.text(max_size=40))
    def test_any_text_gives_no_code_or_a_stored_form(self, typed: str) -> None:
        stored = normalize_recovery_code(typed)

        if stored is not None:
            assert len(stored) == 16
            assert set(stored) <= set(RECOVERY_ALPHABET)
            assert normalize_recovery_code(stored) == stored
