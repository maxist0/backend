"""Security primitives: access tokens (JWT), password hashing, token hashing.

Access tokens are HS256 JWTs with the algorithm pinned in code. Passwords are
hashed with Argon2id in worker threads, bounded per event loop. Opaque tokens
(refresh, email) are stored only as SHA-256 hashes.
"""

import hashlib
import hmac
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Final

import anyio
import jwt
from anyio.lowlevel import RunVar
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class TokenData(BaseModel):
    """Decoded and validated JWT access-token payload."""

    user_id: str  # canonical UUID string (claim `sub`)
    jti: str
    # Refresh-token family id (claim `sid`), canonical UUID string.
    session_id: str
    # Claim `iat` in whole seconds since the epoch (JWT NumericDate).
    issued_at: int
    # Claim `amr` (RFC 8176): how the session's login was authenticated,
    # for example `("pwd",)` or `("pwd", "otp", "mfa")`.
    amr: tuple[str, ...]
    # Claim `auth_time` (OpenID Connect Core 1.0 section 2) in whole seconds
    # since the epoch: the session's last proof of authentication, the login
    # or the latest step-up with a second factor.
    auth_time: int


# Pinned in code, never taken from configuration or from the token header
# (RFC 8725 section 3.1, OWASP JWT cheat sheet).
JWT_ALGORITHM: Final = "HS256"
# Claims every access token must carry; PyJWT rejects tokens without them.
_REQUIRED_CLAIMS: Final = [
    "exp",
    "iat",
    "nbf",
    "sub",
    "jti",
    "sid",
    "iss",
    "aud",
    "amr",
    "auth_time",
]
# Bounds of the `amr` claim: a few short method names (RFC 8176 section 2).
_MAX_AMR_VALUES: Final = 8
_MAX_AMR_VALUE_LENGTH: Final = 16
# Explicit typing (RFC 8725 section 3.11, RFC 9068 section 2.1): another kind
# of JWT signed with the same key is never taken for an access token.
ACCESS_TOKEN_TYPE: Final = "at+jwt"  # noqa: S105 - the `typ` header value, not a secret


def create_access_token(
    user_id: str,
    session_id: str,
    expires_delta: timedelta | None = None,
    *,
    amr: Sequence[str],
    audience: str,
    auth_time: int,
) -> str:
    """Create a JWT access token.

    Args:
        user_id: The user's id (claim `sub`).
        session_id: The refresh-token family id (claim `sid`). It stays
            stable across refresh rotation and identifies the caller's
            session.
        expires_delta: Lifetime; `ACCESS_TOKEN_EXPIRE_MINUTES` by default.
        amr: The authentication methods of the session's login (claim
            `amr`, RFC 8176), at least one.
        audience: Claim `aud`: `JWT_AUDIENCE` for the public API,
            `Settings.admin_audience` for the admin API.
        auth_time: The session's last proof of authentication, in seconds
            since the epoch (claim `auth_time`).

    Returns:
        The signed token with the `typ` header `at+jwt`.
    """
    settings = get_settings()
    if expires_delta is None:
        expires_delta = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    now = datetime.now(UTC)
    to_encode = {
        "iss": settings.JWT_ISSUER,
        "aud": audience,
        "sub": user_id,
        "sid": session_id,
        "jti": str(uuid.uuid4()),
        "exp": now + expires_delta,
        "iat": now,
        "nbf": now,
        "amr": list(amr),
        "auth_time": auth_time,
    }

    return jwt.encode(
        to_encode,
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=JWT_ALGORITHM,
        headers={"typ": ACCESS_TOKEN_TYPE},
    )


def _parse_uuid(value: object) -> str | None:
    """Return the canonical string form of a UUID claim, or None if invalid."""
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def decode_token(token: str, *, audience: str) -> TokenData | None:  # noqa: PLR0911 - one exit per rejected claim, each logged
    """Decode and validate a JWT access token.

    Args:
        token: The raw bearer token.
        audience: The `aud` the token must carry: `JWT_AUDIENCE` for the
            public API, `Settings.admin_audience` for the admin API. A token
            of the other audience is refused.

    Returns:
        The payload, or None for any invalid, expired or malformed token.
    """
    settings = get_settings()
    try:
        # PyJWT checks the signature, `exp`, `nbf`, `iss` and `aud`; `aud`
        # must equal the given string (`strict_aud`): this API issues every
        # token itself.
        decoded = jwt.decode_complete(
            token,
            settings.JWT_SECRET_KEY.get_secret_value(),
            algorithms=[JWT_ALGORITHM],
            issuer=settings.JWT_ISSUER,
            audience=audience,
            options={"require": _REQUIRED_CLAIMS, "strict_aud": True},
        )
    except jwt.ExpiredSignatureError:
        logger.info("jwt.token_expired")
        return None
    except jwt.PyJWTError as e:
        logger.warning("jwt.decode_error", error_type=type(e).__name__)
        return None

    if decoded["header"].get("typ") != ACCESS_TOKEN_TYPE:
        logger.warning("jwt.invalid_token", reason="wrong_type")
        return None
    payload = decoded["payload"]

    user_id = _parse_uuid(payload.get("sub"))
    if user_id is None:
        logger.warning("jwt.invalid_token", reason="sub_not_uuid")
        return None

    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti:
        logger.warning("jwt.invalid_token", reason="invalid_jti")
        return None

    session_id = _parse_uuid(payload.get("sid"))
    if session_id is None:
        logger.warning("jwt.invalid_token", reason="sid_not_uuid")
        return None

    amr = _parse_amr(payload.get("amr"))
    if amr is None:
        logger.warning("jwt.invalid_token", reason="invalid_amr")
        return None

    auth_time = payload.get("auth_time")
    # bool is an int subclass; `true` is no time.
    if not isinstance(auth_time, int) or isinstance(auth_time, bool) or auth_time <= 0:
        logger.warning("jwt.invalid_token", reason="invalid_auth_time")
        return None

    return TokenData(
        user_id=user_id,
        jti=jti,
        session_id=session_id,
        # PyJWT has already checked that `iat` converts with int().
        issued_at=int(payload["iat"]),
        amr=amr,
        auth_time=auth_time,
    )


def _parse_amr(value: object) -> tuple[str, ...] | None:
    """Return the `amr` claim as a tuple, or None unless a short list of names."""
    if not isinstance(value, list) or not 0 < len(value) <= _MAX_AMR_VALUES:
        return None
    if not all(
        isinstance(item, str) and 0 < len(item) <= _MAX_AMR_VALUE_LENGTH
        for item in value
    ):
        return None
    return tuple(value)


# One limiter per event loop (RunVar), like anyio's own default thread limiter.
_password_hash_limiter_var: RunVar[anyio.CapacityLimiter] = RunVar(
    "password_hash_limiter"
)


def _password_hash_limiter() -> anyio.CapacityLimiter:
    """Bound concurrent Argon2 work: each operation needs ARGON2_MEMORY_KIB."""
    try:
        return _password_hash_limiter_var.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(get_settings().PASSWORD_HASH_CONCURRENCY)
        _password_hash_limiter_var.set(limiter)
        return limiter


_login_admission_limiter_var: RunVar[anyio.CapacityLimiter] = RunVar(
    "login_admission_limiter"
)


def login_admission_limiter() -> anyio.CapacityLimiter:
    """Bound concurrent login credential checks (lock re-check + verify).

    Same capacity as the Argon2 limiter, but a separate one: `verify_password`
    takes an Argon2 slot itself, and a task cannot hold two tokens of one
    limiter. Admission holders wait for Argon2 slots, never the other way
    round, so there is no deadlock. See
    documentation/authentication.md#password-checks.
    """
    try:
        return _login_admission_limiter_var.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(get_settings().PASSWORD_HASH_CONCURRENCY)
        _login_admission_limiter_var.set(limiter)
        return limiter


@lru_cache(maxsize=1)
def _password_hasher() -> PasswordHasher:
    """Argon2id hasher configured from Settings (created on first use)."""
    settings = get_settings()
    return PasswordHasher(
        time_cost=settings.ARGON2_TIME_COST,
        memory_cost=settings.ARGON2_MEMORY_KIB,
        parallelism=settings.ARGON2_PARALLELISM,
    )


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    """Hash of a random password, used to equalise timing for unknown users."""
    return _password_hasher().hash(secrets.token_urlsafe(16))


class VerifyDurationAverage:
    """Moving average (EWMA) of this process's real password-verify durations.

    The first sample replaces the cold-start value; with the default
    `weight` roughly the last ten verifies dominate, not a single outlier.

    Args:
        cold_start_seconds: Value until the first verify was measured.
        weight: Share of each new sample in the average (0 < weight <= 1).
    """

    def __init__(self, cold_start_seconds: float, weight: float = 0.2) -> None:
        self.seconds = cold_start_seconds
        self._weight = weight
        self._measured = False

    def observe(self, seconds: float) -> None:
        """Add one measured verify duration."""
        if not self._measured:
            self.seconds = seconds
            self._measured = True
            return
        self.seconds += self._weight * (seconds - self.seconds)


# Cold start only (until the process has run its first verify): the order of
# magnitude of one verify with the default parameters (t=3, 64 MiB, p=4),
# measured at 40-60 ms on a developer machine on 2026-11-17.
_COLD_START_VERIFY_SECONDS: Final = 0.05
password_verify_seconds = VerifyDurationAverage(_COLD_START_VERIFY_SECONDS)


def _timed_verify_sync(password: str, password_hash: str) -> tuple[bool, float]:
    start = time.perf_counter()
    try:
        valid: bool = _password_hasher().verify(password_hash, password)
    except VerificationError, InvalidHashError:
        valid = False
    return valid, time.perf_counter() - start


def _burn_verify_sync(password: str) -> float:
    return _timed_verify_sync(password, _dummy_password_hash())[1]


async def hash_password(password: str) -> str:
    """Return an argon2id hash of `password` (computed in a worker thread)."""
    return await anyio.to_thread.run_sync(
        _password_hasher().hash, password, limiter=_password_hash_limiter()
    )


async def verify_password(password: str, password_hash: str) -> bool:
    """Return True if `password` matches `password_hash` (worker thread)."""
    valid, seconds = await anyio.to_thread.run_sync(
        _timed_verify_sync,
        password,
        password_hash,
        limiter=_password_hash_limiter(),
    )
    password_verify_seconds.observe(seconds)
    return valid


def password_needs_rehash(password_hash: str) -> bool:
    """True if `password_hash` was made with other parameters than configured."""
    return _password_hasher().check_needs_rehash(password_hash)


async def equalize_password_timing(password: str) -> None:
    """Spend one verify when no real verify happens (unknown/inactive user).

    Timing then does not reveal whether an account exists; see
    documentation/authentication.md#timing.
    """
    seconds = await anyio.to_thread.run_sync(
        _burn_verify_sync, password, limiter=_password_hash_limiter()
    )
    password_verify_seconds.observe(seconds)


async def wait_like_password_verify(
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> None:
    """Wait as long as a password verify takes, without computing one.

    For a locked account, whose guesses are refused without Argon2 but not
    faster than a wrong password. Call it outside the login admission
    limiter, so the wait holds no slot.

    Args:
        sleep: Async sleep function; tests inject a recorder.
    """
    await sleep(password_verify_seconds.seconds)


def hash_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of a raw token, for storage at rest.

    Args:
        raw_token: The token as handed to the client.

    Returns:
        The 64-character hex digest.
    """
    return hashlib.sha256(raw_token.encode()).hexdigest()


def derive_key(secret: str, label: bytes) -> bytes:
    """Derive a purpose-bound HMAC key from a secret (domain separation).

    HMAC-SHA256 of a fixed, versioned `label` under `secret`: each purpose
    gets its own key, never the secret itself. A JWT signature is an HMAC
    over `<header>.<payload>`, which a label cannot be.

    Args:
        secret: `JWT_SECRET_KEY`.
        label: The purpose, for example `b"rate-limit identifier key v1"`.

    Returns:
        The 32-byte key.
    """
    return hmac.new(secret.encode(), label, hashlib.sha256).digest()
