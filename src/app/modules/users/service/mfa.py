"""MFA: TOTP and recovery codes, their setup, removal and checks.

See `documentation/authentication.md#mfa`.
"""

import base64
import hmac
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

import pyotp
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Request
from prometheus_client import Counter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    ActorType,
    get_logger,
    get_settings,
    hash_token,
    holds_platform_role,
    publish,
    utcnow,
)
from app.modules.users import crud
from app.modules.users.errors import (
    MfaMethodExistsError,
    MfaMethodNotFoundError,
    MfaNotEnabledError,
    NoPendingMfaMethodError,
    PlatformRoleRequiresMfaError,
    WrongMfaCodeError,
    WrongPasswordError,
)
from app.modules.users.models import MfaMethod, MfaMethodType, User
from app.modules.users.schemas import MfaCodeMethod
from app.modules.users.service._shared import (
    MFA_DISABLED,
    MFA_ENABLED,
    AuditEventType,
    audit,
)
from app.modules.users.service.credentials import confirm_password, count_wrong_mfa_code

logger = get_logger(__name__)

MFA_CODE_FAILURES = Counter(
    "mfa_code_failures_total",
    "Refused MFA codes by method.",
    ["method"],
)
for _method in MfaCodeMethod:
    # Export every method from the start, so rate() sees the first failure.
    MFA_CODE_FAILURES.labels(method=_method.value)
MFA_RECOVERY_CODES_USED = Counter(
    "mfa_recovery_codes_used_total", "Recovery codes redeemed at sign-in."
)

# Stored ciphertext: `<version>:<base64(nonce ‖ ciphertext ‖ tag)>`. The version
# names the key, so a key rotation can tell old rows from new ones.
_CIPHERTEXT_VERSION: Final = "v1"
_NONCE_BYTES: Final = 12
# Codes of the steps before and after the current one count too (RFC 6238
# section 5.2): clock drift and a code typed at the end of its 30 s.
_TOTP_WINDOW: Final = 1
_TOTP_DIGITS: Final = 6
RECOVERY_CODE_COUNT: Final = 10
# Crockford base32: no I, L, O, U, so codes read back without confusion.
_RECOVERY_ALPHABET: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# 16 characters of 5 bits: 80 bits, enough for an unsalted SHA-256 at rest.
_RECOVERY_CODE_LENGTH: Final = 16
_RECOVERY_GROUP: Final = 4
_RECOVERY_READS_AS = str.maketrans({"I": "1", "L": "1", "O": "0"})


def _aad(user_id: uuid.UUID, method_id: uuid.UUID) -> bytes:
    # Binds a ciphertext to its row: copied onto another row it fails.
    return f"{user_id}:{method_id}".encode()


def encrypt_secret(secret: str, *, user_id: uuid.UUID, method_id: uuid.UUID) -> str:
    """Encrypt a TOTP secret for storage with AES-256-GCM.

    Args:
        secret: The base32 secret.
        user_id: The method's owner, bound into the ciphertext.
        method_id: The method's id, bound into the ciphertext.

    Returns:
        `v1:<base64>` of a random nonce, the ciphertext and the tag.
    """
    nonce = secrets.token_bytes(_NONCE_BYTES)
    sealed = AESGCM(get_settings().totp_encryption_key).encrypt(
        nonce, secret.encode(), _aad(user_id, method_id)
    )
    return f"{_CIPHERTEXT_VERSION}:{base64.b64encode(nonce + sealed).decode()}"


def decrypt_secret(stored: str, *, user_id: uuid.UUID, method_id: uuid.UUID) -> str:
    """Decrypt a stored TOTP secret.

    Raises:
        ValueError: Unknown version or not base64.
        cryptography.exceptions.InvalidTag: Another key, another row, or
            changed bytes.
    """
    version, _, payload = stored.partition(":")
    if version != _CIPHERTEXT_VERSION:
        raise ValueError("unknown TOTP secret version")
    raw = base64.b64decode(payload, validate=True)
    plain = AESGCM(get_settings().totp_encryption_key).decrypt(
        raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _aad(user_id, method_id)
    )
    return plain.decode()


def totp_step(secret: str, code: str, now: datetime) -> int | None:
    """Return the time step whose TOTP code is `code`, within the window.

    Every step of the window is compared in constant time, so the answer
    time does not tell which step matched.

    Args:
        secret: The base32 secret.
        code: The submitted code.
        now: The current time, timezone-aware.

    Returns:
        The matching step (the latest if several match), or None.
    """
    if len(code) != _TOTP_DIGITS or not (code.isascii() and code.isdigit()):
        return None
    totp = pyotp.TOTP(secret, digits=_TOTP_DIGITS)
    current = totp.timecode(now)
    matched: int | None = None
    for step in range(current - _TOTP_WINDOW, current + _TOTP_WINDOW + 1):
        if hmac.compare_digest(totp.generate_otp(step), code):
            matched = step
    return matched


def new_recovery_codes() -> list[str]:
    """Return `RECOVERY_CODE_COUNT` fresh codes, formatted `xxxx-xxxx-xxxx-xxxx`."""
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "".join(
            secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_CODE_LENGTH)
        )
        codes.append(
            "-".join(
                raw[i : i + _RECOVERY_GROUP]
                for i in range(0, _RECOVERY_CODE_LENGTH, _RECOVERY_GROUP)
            )
        )
    return codes


def normalize_recovery_code(code: str) -> str | None:
    """Return a recovery code in its stored form, or None if it cannot be one.

    Case, hyphens and spaces do not matter; I and L read as 1, O as 0.
    """
    compact = code.upper().replace("-", "").replace(" ", "")
    compact = compact.translate(_RECOVERY_READS_AS)
    if len(compact) != _RECOVERY_CODE_LENGTH or not all(
        ch in _RECOVERY_ALPHABET for ch in compact
    ):
        return None
    return compact


def recovery_code_hash(normalized: str) -> str:
    """The stored SHA-256 hash of a normalised recovery code."""
    return hash_token(normalized)


async def check_code(
    db: AsyncSession,
    user_id: uuid.UUID,
    method: MfaCodeMethod,
    code: str,
) -> bool:
    """Check and spend one MFA code; the caller holds the user lock.

    A TOTP code passes only for a step after the last accepted one; a
    recovery code only once. No commit.

    Returns:
        True if the code counts; False if it is wrong, replayed or used.
    """
    if method is MfaCodeMethod.RECOVERY_CODE:
        normalized = normalize_recovery_code(code)
        valid = normalized is not None and await crud.use_recovery_code(
            db, user_id, recovery_code_hash(normalized)
        )
        if valid:
            MFA_RECOVERY_CODES_USED.inc()
    else:
        valid = await _check_method_code(db, user_id, MfaMethodType(method.value), code)
    if not valid:
        MFA_CODE_FAILURES.labels(method=method.value).inc()
    return valid


async def _check_method_code(
    db: AsyncSession, user_id: uuid.UUID, method_type: MfaMethodType, code: str
) -> bool:
    method = await crud.get_mfa_method(db, user_id, method_type)
    if method is None or method.confirmed_at is None or method.secret_encrypted is None:
        return False
    secret = decrypt_secret(
        method.secret_encrypted, user_id=user_id, method_id=method.id
    )
    step = totp_step(secret, code, utcnow())
    return step is not None and await crud.accept_totp_step(db, method.id, step)


async def _require_code(
    db: AsyncSession,
    user_id: uuid.UUID,
    method: MfaCodeMethod,
    code: str,
    request: Request | None,
) -> None:
    """Spend a code to confirm a change; count and refuse a wrong one.

    A right code resets the failure counter, unless a lock was committed
    meanwhile: that refuses the change like a locked password confirmation.
    """
    if not await check_code(db, user_id, method, code):
        await count_wrong_mfa_code(
            db, user_id, request, actor=ActorType.USER, context="mfa_confirmation"
        )
        raise WrongMfaCodeError
    if not await crud.reset_failed_logins(db, user_id):
        await db.rollback()
        raise WrongPasswordError


@dataclass(frozen=True)
class MfaOverview:
    """The user's confirmed MFA methods, unused recovery codes, what can be added."""

    methods: Sequence[MfaMethod]
    recovery_codes_remaining: int
    enrollable_methods: tuple[MfaMethodType, ...]


async def get_mfa_overview(db: AsyncSession, user_id: uuid.UUID) -> MfaOverview:
    """Return the user's confirmed MFA methods and the methods still available.

    Args:
        db: The request's session; only reads.
        user_id: The signed-in user.

    Returns:
        The overview.
    """
    methods = await crud.get_confirmed_mfa_methods(db, user_id)
    enrolled = {method.method for method in methods}
    return MfaOverview(
        methods=methods,
        recovery_codes_remaining=await crud.count_unused_recovery_codes(db, user_id),
        enrollable_methods=tuple(m for m in MfaMethodType if m not in enrolled),
    )


@dataclass(frozen=True)
class TotpEnrollment:
    """A pending TOTP method and the secret to show once."""

    method_id: uuid.UUID
    secret: str
    otpauth_uri: str


async def start_totp_enrollment(
    db: AsyncSession,
    user: User,
    current_password: str,
    label: str | None,
    request: Request | None,
) -> TotpEnrollment:
    """Create a pending TOTP method, replacing an earlier pending one.

    Args:
        db: The request's session; committed here.
        user: The signed-in user.
        current_password: Confirmed like a login.
        label: The user's name for the authenticator.
        request: For the audit rows.

    Returns:
        The method id, the base32 secret and its `otpauth://` URI.

    Raises:
        MfaMethodExistsError: TOTP is confirmed already.
        WrongPasswordError: The password is wrong or the account locked.
    """
    if await _confirmed_totp(db, user.id) is not None:
        raise MfaMethodExistsError
    await confirm_password(db, user.id, current_password, request)
    await crud.lock_user(db, user.id)
    # Again under the lock: a parallel confirmation may have committed.
    if await _confirmed_totp(db, user.id) is not None:
        await db.rollback()
        raise MfaMethodExistsError

    secret = pyotp.random_base32()
    method_id = uuid.uuid7()
    await crud.replace_pending_mfa_method(
        db,
        MfaMethod(
            id=method_id,
            user_id=user.id,
            method=MfaMethodType.TOTP,
            secret_encrypted=encrypt_secret(
                secret, user_id=user.id, method_id=method_id
            ),
            label=label,
        ),
    )
    await db.commit()
    logger.info("auth.totp_enrollment_started", user_id=str(user.id))
    settings = get_settings()
    uri = pyotp.TOTP(secret, digits=_TOTP_DIGITS).provisioning_uri(
        name=user.username, issuer_name=settings.TOTP_ISSUER or settings.APP_NAME
    )
    return TotpEnrollment(method_id=method_id, secret=secret, otpauth_uri=uri)


async def _confirmed_totp(db: AsyncSession, user_id: uuid.UUID) -> MfaMethod | None:
    method = await crud.get_mfa_method(db, user_id, MfaMethodType.TOTP)
    return method if method is not None and method.confirmed_at is not None else None


async def confirm_totp_enrollment(
    db: AsyncSession,
    user_id: uuid.UUID,
    code: str,
    keep_session_family: uuid.UUID,
    request: Request | None,
) -> list[str]:
    """Activate the pending TOTP method with one of its codes.

    Signs out every other session of the user, and creates recovery codes
    unless unused ones exist.

    Args:
        db: The request's session; committed here.
        user_id: The signed-in user.
        code: A current code of the authenticator.
        keep_session_family: The caller's session family (`sid`), kept.
        request: For the audit rows.

    Returns:
        The new recovery codes, or an empty list if the user kept codes.

    Raises:
        NoPendingMfaMethodError: No TOTP setup waits for confirmation.
        WrongMfaCodeError: The code does not match.
    """
    await crud.lock_user(db, user_id)
    method = await crud.get_mfa_method(db, user_id, MfaMethodType.TOTP)
    if method is None or method.confirmed_at is not None or not method.secret_encrypted:
        await db.rollback()
        raise NoPendingMfaMethodError
    secret = decrypt_secret(
        method.secret_encrypted, user_id=user_id, method_id=method.id
    )
    step = totp_step(secret, code, utcnow())
    if step is None:
        await db.rollback()
        MFA_CODE_FAILURES.labels(method=MfaCodeMethod.TOTP.value).inc()
        logger.info("auth.totp_enrollment_wrong_code", user_id=str(user_id))
        raise WrongMfaCodeError

    # Lock order: sessions before mfa_methods and mfa_recovery_codes.
    revoked = await crud.revoke_user_sessions(
        db, user_id, reason="mfa_enabled", except_family=keep_session_family
    )
    if not await crud.confirm_mfa_method(db, method.id, step):
        await db.rollback()
        raise NoPendingMfaMethodError
    codes: list[str] = []
    if await crud.count_unused_recovery_codes(db, user_id) == 0:
        codes = new_recovery_codes()
        await _store_recovery_codes(db, user_id, codes)
    await audit(
        db,
        AuditEventType.MFA_ENABLED,
        user_id,
        request,
        {"method": MfaMethodType.TOTP.value, "revoked_sessions": revoked},
    )
    await publish(db, MFA_ENABLED, user_id=str(user_id))
    await db.commit()
    logger.info("auth.mfa_enabled", user_id=str(user_id), method="totp")
    return codes


async def _store_recovery_codes(
    db: AsyncSession, user_id: uuid.UUID, codes: Sequence[str]
) -> None:
    # A new code without its hyphens is already in the stored form.
    hashes = [recovery_code_hash(code.replace("-", "")) for code in codes]
    await crud.replace_recovery_codes(db, user_id, hashes)


async def remove_totp(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_password: str,
    method: MfaCodeMethod,
    code: str,
    request: Request | None,
) -> None:
    """Remove the TOTP method; the last MFA method takes the recovery codes along.

    Args:
        db: The request's session; committed here.
        user_id: The signed-in user.
        current_password: Confirmed like a login.
        method: What `code` is.
        code: A code of any of the user's MFA methods, or a recovery code.
        request: For the audit rows.

    Raises:
        WrongPasswordError: The password is wrong or the account locked.
        MfaMethodNotFoundError: TOTP is not set up.
        PlatformRoleRequiresMfaError: TOTP is the last method and the user
            holds a platform role, now or scheduled.
        WrongMfaCodeError: The code is wrong or used (counted).
    """
    await confirm_password(db, user_id, current_password, request)
    await crud.lock_user(db, user_id)
    totp = await _confirmed_totp(db, user_id)
    if totp is None:
        await db.rollback()
        raise MfaMethodNotFoundError
    totp_id = totp.id
    # Under the user lock, which a grant takes too: no role can appear
    # between this check and the delete.
    others = [
        m for m in await crud.get_confirmed_mfa_methods(db, user_id) if m.id != totp_id
    ]
    if not others and await holds_platform_role(db, user_id):
        await db.rollback()
        raise PlatformRoleRequiresMfaError
    await _require_code(db, user_id, method, code, request)
    await crud.delete_mfa_method(db, totp_id)
    if not await crud.has_mfa(db, user_id):
        await crud.delete_recovery_codes(db, user_id)
    await audit(
        db,
        AuditEventType.MFA_DISABLED,
        user_id,
        request,
        {"method": MfaMethodType.TOTP.value, "reason": "user"},
    )
    await publish(db, MFA_DISABLED, user_id=str(user_id))
    await db.commit()
    logger.info("auth.mfa_disabled", user_id=str(user_id), method="totp")


async def regenerate_recovery_codes(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_password: str,
    method: MfaCodeMethod,
    code: str,
    request: Request | None,
) -> list[str]:
    """Replace every recovery code of the user by new ones.

    Args:
        db: The request's session; committed here.
        user_id: The signed-in user.
        current_password: Confirmed like a login.
        method: What `code` is.
        code: A code of an MFA method, or a recovery code.
        request: For the audit rows.

    Returns:
        The new recovery codes.

    Raises:
        WrongPasswordError: The password is wrong or the account locked.
        MfaNotEnabledError: The user has no confirmed MFA method.
        WrongMfaCodeError: The code is wrong or used (counted).
    """
    await confirm_password(db, user_id, current_password, request)
    await crud.lock_user(db, user_id)
    if not await crud.has_mfa(db, user_id):
        await db.rollback()
        raise MfaNotEnabledError
    await _require_code(db, user_id, method, code, request)
    codes = new_recovery_codes()
    await _store_recovery_codes(db, user_id, codes)
    await audit(db, AuditEventType.RECOVERY_CODES_REGENERATED, user_id, request)
    await db.commit()
    logger.info("auth.recovery_codes_regenerated", user_id=str(user_id))
    return codes
