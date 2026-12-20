"""Application settings: `get_settings()`, the only source, and `SettingsDep`.

Sources, `ENVIRONMENT` and the startup guard: documentation/environment.md.
"""

import base64
import ipaddress
import os
import re
from enum import StrEnum
from functools import lru_cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Annotated, Self

from fastapi import Depends
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SecretsSettingsSource,
    SettingsConfigDict,
)
from sqlalchemy.engine import URL

# Public code defaults. They are fine for local development and the test suite,
# but the startup guard (Settings._refuse_insecure_defaults) refuses them in
# every other environment.
_DEFAULT_JWT_SECRET_KEY = "your-super-secret-jwt-key-change-in-production"  # noqa: S105 - public dev default, refused by the guard
_DEFAULT_ADMIN_PASSWORD = "admin"  # noqa: S105 - public dev default, refused by the guard
_DEFAULT_ADMIN_SECRET_KEY = "admin-secret-key-change-in-production"  # noqa: S105 - public dev default, refused by the guard
# Public defaults of the access tokens' `iss` and `aud`. They separate
# deployments only when each sets its own values, so the guard refuses them.
_DEFAULT_JWT_ISSUER = "api"
_DEFAULT_JWT_AUDIENCE = "api"
# RFC 7519 StringOrURI, bounded and without whitespace.
_JWT_IDENTIFIER = r"^\S{1,255}$"
# RFC 7518 section 3.2: an HS256 key must have at least 256 bits.
_MIN_JWT_SECRET_LENGTH = 32
# The admin password guards every account; ADMIN_SECRET_KEY signs the admin
# session (HMAC), so it gets the same floor as the JWT key.
_MIN_ADMIN_SECRET_LENGTH = 32
# Public dev default of TOTP_ENCRYPTION_KEY (base64 of 32 bytes), refused by
# the guard. A key change makes every stored TOTP secret unreadable.
_DEFAULT_TOTP_ENCRYPTION_KEY = "ZGV2LW9ubHktdG90cC1rZXktMzItYnl0ZXMtbG9uZyE="
# AES-256-GCM key length in bytes.
_TOTP_KEY_BYTES = 32

# [project].name in pyproject.toml; [project].version is the only version source.
_DISTRIBUTION_NAME = "api"
# PEP 440 local version: marks a build that runs without installed metadata.
_UNKNOWN_VERSION = "0.0.0+unknown"
# A browser `Origin` value: scheme and host with an optional port, no path.
_ORIGIN = re.compile(r"https?://[^/\s]+")
# An absolute URL path of non-empty segments of RFC 3986 `pchar`s: no scheme,
# no host (`//host` has an empty first segment), no query or fragment.
_FRONTEND_PATH = r"^(/[A-Za-z0-9._~!$&'()*+,;=:@%-]+)+$"
# The base of the email links: http(s), a host name (ASCII, IDNs in punycode)
# or a bracketed IPv6 address, an optional port and an optional path of RFC
# 3986 `pchar`s. Nothing else: no userinfo (`user@host` disguises the real
# host), no query or fragment (the link appends `?token=`).
_FRONTEND_URL = (
    r"^https?://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?"
    r"(/[A-Za-z0-9._~!$&'()*+,;=:@%-]*)*$"
)
_DEFAULT_FRONTEND_URL = "http://localhost:5173"
# RFC 1123 hostname: dot-separated labels of letters, digits and inner hyphens.
_HOSTNAME = re.compile(
    r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def _trusts_every_proxy(forwarded_allow_ips: str) -> bool:
    """Whether the value trusts every peer (`*` or a catch-all network).

    Then any client sets its own address through `X-Forwarded-For`; see
    documentation/environment.md#startup-guard.
    """
    for raw in forwarded_allow_ips.split(","):
        entry = raw.strip()
        if entry == "*":
            return True
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if network.prefixlen == 0:
            return True
    return False


def _installed_version() -> str:
    """Return the installed distribution version, or a visible sentinel."""
    try:
        return distribution_version(_DISTRIBUTION_NAME)
    except PackageNotFoundError:
        return _UNKNOWN_VERSION


# The only supported database driver: psycopg 3 (async).
DATABASE_DRIVER = "postgresql+psycopg"


class DatabaseRole(StrEnum):
    """The login roles of the database (documentation/database.md#roles).

    The names are fixed: the migrations grant to them.
    """

    OWNER = "app_owner"
    APP = "app_rw"
    READONLY = "app_ro"


# The public dev password of `app_rw`; the startup guard refuses it.
_DEFAULT_DB_APP_PASSWORD = DatabaseRole.APP.value


# The variable that holds each role's password.
DB_PASSWORD_VARIABLES = {
    DatabaseRole.OWNER: "DB_OWNER_PASSWORD",
    DatabaseRole.APP: "DB_APP_PASSWORD",
    DatabaseRole.READONLY: "DB_READONLY_PASSWORD",
}


class ConfigurationError(RuntimeError):
    """The process environment does not allow building the settings.

    Messages never contain secret values.
    """


class Environment(StrEnum):
    """Deployment environment, set through `ENVIRONMENT`."""

    DEV = "dev"
    TEST = "test"
    STAGE = "stage"
    PROD = "prod"
    UNITTEST = "unittest"


class DatabaseSettings(BaseSettings):
    """Where the database is and the passwords of its roles.

    Alembic and the `db` commands of the CLI build only this part, so they
    need no application secrets (`database_settings`). Each process gets only
    the password it uses: the API, worker and relay `DB_APP_PASSWORD`, the
    migrate job `DB_OWNER_PASSWORD`, `db bootstrap` all three.
    """

    DB_HOST: str = "localhost"
    DB_PORT: int = Field(default=5432, ge=1, le=65_535)
    DB_NAME: str = Field(default="api", min_length=1, max_length=63)
    # The public dev passwords are the role names. The startup guard refuses
    # the application's outside dev and unittest, `db bootstrap` all three.
    DB_APP_PASSWORD: SecretStr = SecretStr(_DEFAULT_DB_APP_PASSWORD)
    DB_OWNER_PASSWORD: SecretStr = SecretStr(DatabaseRole.OWNER.value)
    DB_READONLY_PASSWORD: SecretStr = SecretStr(DatabaseRole.READONLY.value)

    def database_url(self, role: DatabaseRole = DatabaseRole.APP) -> URL:
        """The psycopg URL that logs in as `role`.

        Raises:
            ConfigurationError: The role's password is empty.
        """
        password = {
            DatabaseRole.OWNER: self.DB_OWNER_PASSWORD,
            DatabaseRole.APP: self.DB_APP_PASSWORD,
            DatabaseRole.READONLY: self.DB_READONLY_PASSWORD,
        }[role].get_secret_value()
        if not password:
            raise ConfigurationError(f"{DB_PASSWORD_VARIABLES[role]} is empty")
        return URL.create(
            DATABASE_DRIVER,
            username=role.value,
            password=password,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
        )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,  # noqa: ARG003 - pydantic-settings passes it by name; replaced by the source below
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Add the Docker secrets in `SECRETS_DIR` below every other source.

        Only an existing directory: pydantic-settings warns about a missing
        one, and most hosts (dev, CI) have none.
        """
        sources = (init_settings, env_settings, dotenv_settings)
        if not SECRETS_DIR.is_dir():
            return sources
        return (*sources, SecretsSettingsSource(settings_cls, secrets_dir=SECRETS_DIR))

    model_config = SettingsConfigDict(
        # No dotenv file by default: `.env` is only the tracked template (a copy
        # as .env.local keeps every default). get_settings() and
        # database_settings() read .env.local for ENVIRONMENT=dev only.
        env_file=None,
        env_file_encoding="utf-8",
        extra="ignore",
        # Validation errors must not echo input values: they contain secrets.
        hide_input_in_errors=True,
    )


class Settings(DatabaseSettings):
    """Process configuration from environment variables; see `get_settings`."""

    # Required, never defaulted: no silent fallback to dev.
    ENVIRONMENT: Environment

    # Seconds to establish one connection (psycopg's own default is 130).
    # libpq treats values below 2 as 2.
    DB_CONNECT_TIMEOUT: int = Field(default=10, ge=2)

    # Connection pool
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: int = 30  # seconds to wait for a connection
    DB_POOL_RECYCLE: int = 1800  # recycle connections after 30 min

    # Cache
    CACHE_HOST: str = "localhost"
    CACHE_PORT: int = 6379
    CACHE_DB: int = 0
    CACHE_PASSWORD: str | None = None
    CACHE_MAX_CONNECTIONS: int = 10

    # Taskiq (DB 1 = broker queue, DB 2 = result backend, keeps app cache on DB 0)
    TASKIQ_BROKER_URL: str = "redis://localhost:6379/1"
    TASKIQ_RESULT_BACKEND_URL: str = "redis://localhost:6379/2"
    # Worker processes of `taskiq worker` (one on Windows dev, see run.py).
    TASKIQ_WORKERS: int = Field(default=2, ge=1, le=64)
    # Address and port of the worker's Prometheus endpoint (worker processes
    # only). Loopback by default; a container sets 0.0.0.0 so the scraper on
    # the monitoring network can reach it.
    TASKIQ_METRICS_HOST: str = "127.0.0.1"
    TASKIQ_METRICS_PORT: int = Field(default=9000, ge=1, le=65_535)
    # Retries of a task that fails with TransientTaskError, after the first
    # run; each waits TASKIQ_RETRY_DELAY_SECONDS (plus up to 1 s jitter and
    # the scheduler's update interval).
    TASKIQ_RETRY_COUNT: int = Field(default=3, ge=0, le=10)
    # At least 30 s: a shorter delay retries into the same outage and turns
    # a brief SMTP or network problem into a burst of failed attempts.
    TASKIQ_RETRY_DELAY_SECONDS: int = Field(default=60, ge=30, le=3_600)

    # Outbox relay (`python -m app.relay`). A NOTIFY wakes it at once; it also
    # checks every OUTBOX_POLL_SECONDS in case a notification was missed.
    OUTBOX_POLL_SECONDS: float = Field(default=5.0, ge=0.1, le=60)
    OUTBOX_BATCH_SIZE: int = Field(default=100, ge=1, le=1_000)
    # Published outbox rows and inbox rows older than this are deleted daily.
    OUTBOX_RETENTION_HOURS: int = Field(default=168, ge=24, le=8_760)
    # The relay's Prometheus endpoint; a container sets 0.0.0.0.
    RELAY_METRICS_HOST: str = "127.0.0.1"
    RELAY_METRICS_PORT: int = Field(default=9001, ge=1, le=65_535)

    # Runtime flags and settings. Every process reloads them on an announced
    # change and at least this often, in case an announcement was lost.
    RUNTIME_RELOAD_SECONDS: float = Field(default=30.0, ge=1, le=300)

    # Audit trail. The relay's sealer chains new events this often.
    AUDIT_SEAL_SECONDS: float = Field(default=5.0, ge=0.5, le=60)
    # Closed chains older than this are deleted daily. The SQL function
    # audit_prune() refuses less than 365, so only a migration can lower it.
    AUDIT_RETENTION_DAYS: int = Field(default=365, ge=365, le=3_650)
    # Client address and user agent of an event are deleted after this.
    AUDIT_PII_RETENTION_DAYS: int = Field(default=90, ge=1, le=365)

    # JWT Authentication (the algorithm is pinned in code: app.core.security)
    JWT_SECRET_KEY: SecretStr = SecretStr(_DEFAULT_JWT_SECRET_KEY)
    # Claims `iss` and `aud` of every access token, required and compared
    # exactly on decode (RFC 9068 section 4): a token issued for another
    # deployment or service is refused even if it shares the key.
    JWT_ISSUER: str = Field(default=_DEFAULT_JWT_ISSUER, pattern=_JWT_IDENTIFIER)
    JWT_AUDIENCE: str = Field(default=_DEFAULT_JWT_AUDIENCE, pattern=_JWT_IDENTIFIER)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    # Seconds in which the most recently rotated refresh token of a family
    # may be presented once more and gets a fresh pair instead of the
    # family's revocation (a refresh response lost in transit). 0 switches
    # it off. A stolen previous token is usable for this long, so a minute
    # at most (RFC 9700 section 4.14.2).
    REFRESH_TOKEN_REUSE_INTERVAL_SECONDS: int = Field(default=15, ge=0, le=60)
    # Absolute lifetime of a login's refresh-token family: rotation never
    # extends a session past it, so a stolen family cannot be kept alive
    # for good, and the cleanup can rely on it. At least the refresh
    # lifetime (validated below).
    SESSION_MAX_LIFETIME_DAYS: int = Field(default=90, ge=1, le=365)
    # Absolute lifetime of an admin sign-in (the admin's refresh-token
    # family); rotation never extends it. The OWASP Session Management Cheat
    # Sheet suggests 4 to 8 hours for a working day; at most 24, the NIST
    # SP 800-63B bound for AAL2, so a typo cannot make it a normal session.
    ADMIN_SESSION_MAX_HOURS: int = Field(default=8, ge=1, le=24)
    # A `sensitive` platform permission needs a second factor shown within
    # this many minutes (step-up, claim `auth_time`); at most half an hour,
    # so a typo cannot switch the step-up off.
    STEP_UP_MAX_AGE_MINUTES: int = Field(default=5, ge=1, le=30)
    # An admin session that issued no token (sign-in, refresh, step-up) for
    # this long is ended at its next refresh. OWASP's Session Management
    # Cheat Sheet suggests 2 to 5 minutes for high-value applications and
    # NIST SP 800-63B-4 at most 15 for AAL3; the owner chose 10 (2026-12-19).
    ADMIN_SESSION_IDLE_MINUTES: int = Field(default=10, ge=2, le=60)
    # Lifetime of an admin access token. Shorter than the idle timeout
    # (validated below): a client refreshes before the idle window closes,
    # and an idle admin's token runs out first.
    ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=5, ge=1, le=15)

    # Password hashing (Argon2id). Defaults equal argon2-cffi's defaults
    # (RFC 9106 "second recommended option"), so existing hashes stay valid.
    # Lower bounds = OWASP Password Storage Cheat Sheet minimum for Argon2id
    # (m=19 MiB, t=2, p=1); enforced in every environment.
    ARGON2_TIME_COST: int = Field(default=3, ge=2)
    ARGON2_MEMORY_KIB: int = Field(default=65536, ge=19456)
    ARGON2_PARALLELISM: int = Field(default=4, ge=1)
    # Max. concurrent hash/verify operations per process (each needs
    # ARGON2_MEMORY_KIB of RAM); further requests wait for a free slot.
    PASSWORD_HASH_CONCURRENCY: int = Field(default=4, ge=1)

    # Login lockout: this many failed password logins lock the account for
    # LOGIN_LOCKOUT_SECONDS. NIST SP 800-63B-4 (3.2.2) allows at most 100
    # consecutive failures; a lock longer than a day hands anyone who knows a
    # username a long denial of service.
    LOGIN_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=100)
    LOGIN_LOCKOUT_SECONDS: int = Field(default=900, ge=1, le=86_400)

    # MFA. The TOTP secrets are stored encrypted with AES-256-GCM
    # under this key (base64 of 32 bytes, `openssl rand -base64 32`).
    TOTP_ENCRYPTION_KEY: SecretStr = SecretStr(_DEFAULT_TOTP_ENCRYPTION_KEY)
    # Issuer shown in the authenticator app; APP_NAME when unset.
    TOTP_ISSUER: str | None = Field(default=None, min_length=1, max_length=64)
    # A login whose password matched waits this long for its MFA code,
    # with at most this many codes, before the client must sign in again.
    LOGIN_CHALLENGE_TTL_SECONDS: int = Field(default=300, ge=30, le=900)
    LOGIN_CHALLENGE_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=10)

    # Rate limits of the routes (policies are in code next to the routes).
    # Off only for diagnosis: the limits are the main control against
    # credential guessing and mail flooding.
    RATE_LIMIT_ENABLED: bool = True

    # Days that ended refresh sessions and closed email tokens are kept
    # before the nightly cleanup task deletes them. They hold IP addresses,
    # user agents and old or requested email addresses, so they are not
    # kept for good; at least a day, so a recent incident can be inspected.
    AUTH_CLEANUP_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)

    # Hours an `Idempotency-Key` and the stored response are kept; the hourly
    # cleanup deletes them within the next hour. Stored responses can hold
    # personal data (a registration's user), so the window stays short; a
    # week at most.
    IDEMPOTENCY_RETENTION_HOURS: int = Field(default=24, ge=1, le=168)

    # Logging (stdout only)
    LOG_LEVEL: str = "INFO"
    ACCESS_LOG_ENABLED: bool = True

    # Mail Server
    MAIL_USERNAME: str | None = None
    MAIL_PASSWORD: SecretStr | None = None
    MAIL_FROM: str | None = None
    MAIL_PORT: int = 587
    MAIL_SERVER: str | None = None
    MAIL_STARTTLS: bool = True

    # Admin panel. ADMIN_ENABLED unset means: enabled only in dev.
    ADMIN_ENABLED: bool | None = None
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: SecretStr = SecretStr(_DEFAULT_ADMIN_PASSWORD)
    ADMIN_SECRET_KEY: SecretStr = SecretStr(_DEFAULT_ADMIN_SECRET_KEY)

    # Metrics and health
    METRICS_ENABLED: bool = True
    # Per dependency check of `GET /health/ready`.
    READINESS_TIMEOUT_SECONDS: float = Field(default=2.0, gt=0, le=30)

    # App
    APP_NAME: str = "api"
    APP_DESCRIPTION: str = "API Description"
    APP_VERSION: str = Field(default_factory=_installed_version)
    # Path prefix of every module router (API version). `/`, `/metrics` and
    # the health endpoints stay unprefixed. Empty, or segments without a
    # trailing slash.
    API_PREFIX: str = Field(default="/api/v1", pattern=r"^(/[A-Za-z0-9._~-]+)*$")
    # Base of the links in emails (scheme, host, optional port and path);
    # the default is the frontend's dev server. The startup guard requires an
    # https value other than the default outside dev and unittest.
    FRONTEND_URL: str = Field(default=_DEFAULT_FRONTEND_URL, pattern=_FRONTEND_URL)
    # Frontend pages the email links open, appended to FRONTEND_URL: absolute
    # paths only, so a value cannot point the link at another host.
    FRONTEND_VERIFY_EMAIL_PATH: str = Field(
        default="/user/email-bestaetigen", pattern=_FRONTEND_PATH
    )
    FRONTEND_RESET_PASSWORD_PATH: str = Field(
        default="/user/passwort-zuruecksetzen", pattern=_FRONTEND_PATH
    )
    FRONTEND_INVITATION_PATH: str = Field(
        default="/user/einladung", pattern=_FRONTEND_PATH
    )

    # Browser origins allowed to call the API with credentials (CORS). A JSON
    # list in the environment: CORS_ORIGINS='["https://app.example.com"]'.
    CORS_ORIGINS: list[str] = ["http://localhost:5173"]

    # Largest accepted request body (413 above it). The API takes JSON and
    # forms of a few kilobytes; 1 KiB still fits every built-in request, and
    # 100 MiB keeps a typo from switching the limit off. Large uploads belong
    # in object storage, not in a request body.
    MAX_REQUEST_BODY_BYTES: int = Field(default=1_048_576, ge=1_024, le=104_857_600)

    # Server
    HOST: str = "0.0.0.0"  # noqa: S104 - a container must accept the proxy's connections
    PORT: int = 8000
    # Proxy addresses whose X-Forwarded-For/-Proto uvicorn trusts for the
    # client address and scheme (comma-separated). Set it to the reverse
    # proxy's addresses, otherwise every client IP is the proxy's.
    FORWARDED_ALLOW_IPS: str = "127.0.0.1"
    # After SIGTERM uvicorn stops accepting connections, waits this long for
    # running requests, then cancels them. Keep it below the orchestrator's
    # kill delay (Swarm `stop_grace_period`, default 10 s; Kubernetes
    # `terminationGracePeriodSeconds`, default 30 s).
    GRACEFUL_SHUTDOWN_SECONDS: int = Field(default=8, ge=1, le=300)

    @property
    def is_development(self) -> bool:
        """Check if the application is running in development mode."""
        return self.ENVIRONMENT == Environment.DEV

    @property
    def is_production(self) -> bool:
        """Check if the application is running in production mode."""
        return self.ENVIRONMENT == Environment.PROD

    @property
    def plain_http_allowed(self) -> bool:
        """Whether browsers may reach the app over plain http (dev and unittest).

        Everywhere else cookies are `Secure`.
        """
        return self.ENVIRONMENT in (Environment.DEV, Environment.UNITTEST)

    @property
    def admin_audience(self) -> str:
        """Claim `aud` of the admin API's access tokens: `<JWT_AUDIENCE>-admin`.

        Derived, so a deployment cannot give both APIs the same audience.
        """
        return f"{self.JWT_AUDIENCE}-admin"

    @property
    def admin_enabled(self) -> bool:
        """Whether the admin panel is mounted (opt-in outside dev)."""
        if self.ADMIN_ENABLED is None:
            return self.is_development
        return self.ADMIN_ENABLED

    @field_validator("TASKIQ_METRICS_HOST")
    @classmethod
    def _require_host(cls, value: str) -> str:
        """Accept an IP address or a hostname, nothing else."""
        try:
            ipaddress.ip_address(value)
        except ValueError:
            if not _HOSTNAME.fullmatch(value):
                raise ValueError(
                    f"TASKIQ_METRICS_HOST {value!r} is neither an IP address "
                    "nor a hostname."
                ) from None
        return value

    @field_validator("TOTP_ENCRYPTION_KEY")
    @classmethod
    def _require_aes_256_key(cls, value: SecretStr) -> SecretStr:
        """Accept only the base64 encoding of exactly 32 bytes."""
        try:
            key = base64.b64decode(value.get_secret_value(), validate=True)
        except ValueError:  # binascii.Error, a subclass
            key = b""
        if len(key) != _TOTP_KEY_BYTES:
            raise ValueError(
                "TOTP_ENCRYPTION_KEY must be the base64 encoding of 32 bytes "
                "(openssl rand -base64 32)."
            )
        return value

    @property
    def totp_encryption_key(self) -> bytes:
        """The decoded AES-256 key of the TOTP secrets."""
        return base64.b64decode(self.TOTP_ENCRYPTION_KEY.get_secret_value())

    @field_validator("CORS_ORIGINS")
    @classmethod
    def _require_explicit_origins(cls, origins: list[str]) -> list[str]:
        """Refuse `*` and anything that is not an origin, in every environment."""
        # Credentials are allowed, and with `*` Starlette answers every origin
        # with credentials: any website could call the API as the user.
        for origin in origins:
            if origin == "*":
                raise ValueError(
                    "CORS_ORIGINS must not contain '*': credentials are allowed, "
                    "so list the allowed origins explicitly."
                )
            if not _ORIGIN.fullmatch(origin):
                raise ValueError(
                    f"CORS_ORIGINS entry {origin!r} is not an origin "
                    "(scheme://host[:port], no path or trailing slash)."
                )
        return origins

    @model_validator(mode="after")
    def _require_admin_token_inside_the_idle_window(self) -> Self:
        """An admin access token must run out before the admin idle timeout."""
        if self.ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES >= self.ADMIN_SESSION_IDLE_MINUTES:
            raise ValueError(
                "ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES must be less than "
                "ADMIN_SESSION_IDLE_MINUTES: an active admin refreshes when the "
                "token runs out, which must happen inside the idle window."
            )
        return self

    @model_validator(mode="after")
    def _require_family_outlasting_a_session(self) -> Self:
        """`SESSION_MAX_LIFETIME_DAYS` may not cut `REFRESH_TOKEN_EXPIRE_DAYS` short."""
        if self.SESSION_MAX_LIFETIME_DAYS < self.REFRESH_TOKEN_EXPIRE_DAYS:
            raise ValueError(
                "SESSION_MAX_LIFETIME_DAYS must be at least "
                "REFRESH_TOKEN_EXPIRE_DAYS: a login's session family cannot "
                "end before its first session."
            )
        return self

    @model_validator(mode="after")
    def _refuse_insecure_defaults(self) -> Self:
        """Startup guard: no public defaults outside dev and unittest.

        The rules and their reasons: documentation/environment.md#startup-guard.
        """
        if self.ENVIRONMENT in (Environment.DEV, Environment.UNITTEST):
            return self

        problems: list[str] = []
        jwt_secret = self.JWT_SECRET_KEY.get_secret_value()
        if jwt_secret == _DEFAULT_JWT_SECRET_KEY:
            problems.append("JWT_SECRET_KEY is the public default")
        elif len(jwt_secret) < _MIN_JWT_SECRET_LENGTH:
            problems.append(
                f"JWT_SECRET_KEY is shorter than {_MIN_JWT_SECRET_LENGTH} characters"
            )
        problems.extend(
            f"{name} is the public default"
            for name, value, default in (
                (
                    "DB_APP_PASSWORD",
                    self.DB_APP_PASSWORD.get_secret_value(),
                    _DEFAULT_DB_APP_PASSWORD,
                ),
                ("JWT_ISSUER", self.JWT_ISSUER, _DEFAULT_JWT_ISSUER),
                ("JWT_AUDIENCE", self.JWT_AUDIENCE, _DEFAULT_JWT_AUDIENCE),
                (
                    "TOTP_ENCRYPTION_KEY",
                    self.TOTP_ENCRYPTION_KEY.get_secret_value(),
                    _DEFAULT_TOTP_ENCRYPTION_KEY,
                ),
            )
            if value == default
        )
        if self.FRONTEND_URL == _DEFAULT_FRONTEND_URL:
            problems.append("FRONTEND_URL is the development default")
        elif not self.FRONTEND_URL.startswith("https://"):
            problems.append("FRONTEND_URL must use https")
        # A listed origin passes CORS and the login CSRF guard; over http any
        # network attacker can inject script into it.
        if any(not origin.startswith("https://") for origin in self.CORS_ORIGINS):
            problems.append("CORS_ORIGINS must list https origins only")
        if _trusts_every_proxy(self.FORWARDED_ALLOW_IPS):
            problems.append(
                "FORWARDED_ALLOW_IPS trusts every address ('*', 0.0.0.0/0 or ::/0); "
                "list the reverse proxy's addresses"
            )
        if self.admin_enabled:
            admin_secrets = (
                ("ADMIN_PASSWORD", self.ADMIN_PASSWORD, _DEFAULT_ADMIN_PASSWORD),
                ("ADMIN_SECRET_KEY", self.ADMIN_SECRET_KEY, _DEFAULT_ADMIN_SECRET_KEY),
            )
            for name, secret, default in admin_secrets:
                value = secret.get_secret_value()
                if value == default:
                    problems.append(f"{name} is the public default")
                elif len(value) < _MIN_ADMIN_SECRET_LENGTH:
                    problems.append(
                        f"{name} is shorter than {_MIN_ADMIN_SECRET_LENGTH} characters"
                    )

        if problems:
            raise ValueError(
                f"Refusing to start with ENVIRONMENT={self.ENVIRONMENT.value}: "
                + "; ".join(problems)
                + ". Set strong values via environment variables."
            )
        return self


# Read by get_settings() and database_settings() for ENVIRONMENT=dev only
# (relative to the working directory, i.e. backend/ when started via run.py
# or uv run).
LOCAL_ENV_FILE = Path(".env.local")
# Where Docker (and a Kubernetes volume mount) places secrets: one file per
# variable, named like it. Environment variables win over these files.
SECRETS_DIR = Path("/run/secrets")
_ENVIRONMENT_VARIABLE = "ENVIRONMENT"


def environment_from_os() -> Environment:
    """Return `ENVIRONMENT` from the process environment, never from `.env.local`.

    Raises:
        ConfigurationError: It is missing, empty or unknown.
    """
    raw = os.environ.get(_ENVIRONMENT_VARIABLE, "").strip()
    allowed = ", ".join(e.value for e in Environment)
    if not raw:
        raise ConfigurationError(
            f"ENVIRONMENT is not set. Set it to one of: {allowed} "
            "(for local development: 'python run.py dev')."
        )
    try:
        return Environment(raw)
    except ValueError:
        raise ConfigurationError(
            f"ENVIRONMENT={raw!r} is not valid. Expected one of: {allowed}."
        ) from None


class _DevDatabaseSettings(DatabaseSettings):
    """`DatabaseSettings` for ENVIRONMENT=dev: additionally read `.env.local`."""

    model_config = SettingsConfigDict(env_file=LOCAL_ENV_FILE)


def database_settings() -> DatabaseSettings:
    """Build only the database part of the settings, for Alembic and the CLI.

    Same sources in the same order as `get_settings`, `.env.local` with
    `ENVIRONMENT=dev` only. `ENVIRONMENT` itself is optional here: a
    migrate job needs nothing but the database variables.
    """
    is_dev = os.environ.get(_ENVIRONMENT_VARIABLE, "").strip() == Environment.DEV.value
    return _DevDatabaseSettings() if is_dev else DatabaseSettings()


class _DevSettings(Settings):
    """Settings for ENVIRONMENT=dev: additionally read `.env.local` if it exists."""

    model_config = SettingsConfigDict(env_file=LOCAL_ENV_FILE)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process settings, built once from the environment.

    Priority: documentation/environment.md#where-configuration-comes-from.
    Tests that change the environment call `get_settings.cache_clear()`.

    Raises:
        ConfigurationError: `ENVIRONMENT` is missing, empty or unknown.
    """
    environment = environment_from_os()
    settings_class = _DevSettings if environment is Environment.DEV else Settings
    return settings_class(ENVIRONMENT=environment)


# Tests override `get_settings` via `app.dependency_overrides` or
# `get_settings.cache_clear()`.
SettingsDep = Annotated[Settings, Depends(get_settings)]
