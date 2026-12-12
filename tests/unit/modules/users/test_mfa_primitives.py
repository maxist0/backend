"""TOTP codes, the encryption of TOTP secrets, and recovery codes."""

import re
import uuid
from datetime import UTC, datetime

import pytest
from cryptography.exceptions import InvalidTag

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


class TestSecretEncryption:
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
