"""Helpers shared by the test modules.

Both suites use the paths, the event loop helpers, `build_settings`, the
log readers and the module content readers (`module_tables`,
`declared_tasks`). The rest serves the integration tests: HTTP flows, captured
mails, the SQL helper, admin requests, Redis dumps and parallel runners.
"""

import asyncio
import html
import json
import os
import re
import sys
import threading
import traceback
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, NoReturn, cast
from urllib.parse import parse_qs, urlsplit

import jwt
import pyotp
import pytest
import redis as redis_sync
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_mail import MessageSchema
from httpx2 import Response
from sqlalchemy import Engine, RowMapping, Table, make_url, text
from starlette.types import ASGIApp, Receive, Scope, Send
from taskiq import AsyncTaskiqDecoratedTask, AsyncTaskiqTask, BrokerMessage
from testcontainers.community.postgres import PostgresContainer
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core import Base, Module, hash_token
from app.core.config import (
    DB_PASSWORD_VARIABLES,
    DatabaseRole,
    DatabaseSettings,
    Settings,
    get_settings,
)
from app.core.contract import RuntimeValue
from app.core.jobs import relay_dispatches
from app.core.log_levels import LOG_LEVELS_KEY, decode_override
from app.core.outbox import relay_pending
from app.core.registry import CORE_RUNTIME_SETTINGS
from app.core.runtime import RuntimeSnapshot, reload_runtime
from app.modules import MODULES

BACKEND_DIR = Path(__file__).resolve().parents[1]

# Same pins as compose.dev.yaml (tests/unit/core/test_dev_compose_parity.py
# fails when they drift): same major as production.
POSTGRES_IMAGE = (
    "postgres:18.7-alpine3.24"
    "@sha256:b6972e1115a4ff8eba5d7f7d19184926d1e16d7d1136ae1e1a7ebf286da0f015"
)
REDIS_IMAGE = (
    "redis:7.4.12-alpine3.22"
    "@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe"
)


def container_database(container: PostgresContainer) -> dict[str, str]:
    """The `DB_*` variables of the container.

    The passwords are not the public defaults: the variables stay set for the
    whole session, and settings built for "prod" in a unit test must pass the
    startup guard.
    """
    url = make_url(container.get_connection_url())
    return {
        "DB_HOST": str(url.host),
        "DB_PORT": str(url.port),
        "DB_NAME": str(url.database),
        **{DB_PASSWORD_VARIABLES[role]: f"{role.value}-pw" for role in DatabaseRole},
    }


def container_database_settings(container: PostgresContainer) -> DatabaseSettings:
    """`DatabaseSettings` of the container only, without the process environment."""
    return DatabaseSettings.model_validate(container_database(container))


PASSWORD = "Password123!"
NEW_PASSWORD = "NewPassword456!"

# Marker values that must never reach a log line or Redis.
PII_USERNAME = "zebra_user_91"
PII_EMAIL = "zebra.mail91@example.com"
# A valid TOTP_ENCRYPTION_KEY other than the public default (base64 of 32
# bytes), for settings outside dev and unittest.
STRONG_TOTP_ENCRYPTION_KEY = "dHR0dHR0dHR0dHR0dHR0dHR0dHR0dHR0dHR0dHR0dHQ="


def declared_default(name: str) -> RuntimeValue:
    """The code default of a runtime setting of the core or a built-in module."""
    declared = [
        *CORE_RUNTIME_SETTINGS,
        *(setting for module in MODULES for setting in module.runtime_settings),
    ]
    for setting in declared:
        if setting.name == name:
            return setting.default
    raise LookupError(name)


def _int_default(name: str) -> int:
    value = declared_default(name)
    assert type(value) is int
    return value


# The lockout defaults the suite runs with (code defaults; no test sets a
# `RUNTIME_*` variable for them).
MAXIMUM_LOGIN_ATTEMPTS = _int_default("users.login_max_attempts")
LOGIN_LOCKOUT_SECONDS = _int_default("users.login_lockout_seconds")

# psycopg's async mode cannot run on Windows' default ProactorEventLoop (the app
# refuses to start on it, see app.core.database.ensure_supported_event_loop).
# Event loops are therefore created through this factory instead of the
# deprecated `WindowsSelectorEventLoopPolicy`; `None` means the platform
# default.
LOOP_FACTORY: Callable[[], asyncio.AbstractEventLoop] | None = (
    asyncio.SelectorEventLoop if sys.platform == "win32" else None
)

type SettingsFactory = Callable[..., Settings]


def build_settings(**overrides: object) -> Settings:
    """Settings for one test: `unittest`, no admin panel.

    `Settings` reads no dotenv file (only `get_settings` adds `.env.local`
    in dev), so the result depends on the arguments and the environment.

    The admin stays off unless overridden: sqladmin keeps the session factory
    on its view classes, so a second admin-enabled app would rebind the
    shared views. Every default can be overridden, `None` included.
    """
    # Any: `Settings` validates every field value itself, also wrong ones on
    # purpose; a precise type would have to repeat the field list.
    values: dict[str, Any] = {
        "ENVIRONMENT": "unittest",
        "ADMIN_ENABLED": False,
        **overrides,
    }
    return Settings(**values)


def new_test_client(
    app: ASGIApp,
    *,
    raise_server_exceptions: bool = True,
    follow_redirects: bool = True,
) -> TestClient:
    """`TestClient` whose anyio portal runs on `LOOP_FACTORY`.

    Starlette passes `backend_options` to `anyio.from_thread.start_blocking_portal`,
    and anyio's asyncio backend forwards `loop_factory` to `asyncio.Runner`.
    """
    return TestClient(
        app,
        backend_options={"loop_factory": LOOP_FACTORY},
        raise_server_exceptions=raise_server_exceptions,
        follow_redirects=follow_redirects,
    )


class RelayAfterRequest:
    """Test-only ASGI middleware: after each HTTP request the relay runs once.

    In production the relay process sends the outbox after the commit. Here
    the real relay code (`relay_pending`) runs right after the response, on
    the app's loop, before the TestClient call returns: a test sees the mails
    of a request as soon as the request is done. Like the relay process, a
    failed round leaves the messages in the outbox; the error is kept in
    `app.state.relay_errors`, and the `client` fixture fails a test that
    leaves one there.
    """

    def __init__(self, app: ASGIApp, *, owner: FastAPI) -> None:
        self.app = app
        self.owner = owner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve the request, then send what it wrote to the outbox."""
        await self.app(scope, receive, send)
        if scope["type"] == "http":
            try:
                await relay_now(self.owner)
            except Exception as exc:  # noqa: BLE001 - kept for the test, as the relay logs and retries
                self.owner.state.relay_errors.append(exc)


async def relay_now(app: FastAPI) -> int:
    """Send every unpublished outbox message of `app`'s database now."""
    return await relay_pending(
        app.state.session_factory, app.state.registry, batch_size=100
    )


def with_relay(app: FastAPI) -> FastAPI:
    """Add `RelayAfterRequest` to an app that has not served yet."""
    app.state.relay_errors = []
    app.add_middleware(RelayAfterRequest, owner=app)
    return app


def break_broker(client: TestClient) -> Callable[[], list[BaseException]]:
    """Make every send of the client app's broker fail, as in a Redis outage.

    Returns:
        A function that repairs the broker and returns (and clears) the
        relay errors of the outage.
    """
    broker = app_of(client).state.broker
    original = broker.kick

    async def _kick(_message: BrokerMessage) -> NoReturn:
        raise ConnectionError("broker down")

    broker.kick = _kick

    def repair() -> list[BaseException]:
        broker.kick = original
        errors: list[BaseException] = app_of(client).state.relay_errors
        seen = list(errors)
        errors.clear()
        return seen

    return repair


def unpublished_topics(db: Db) -> list[str]:
    """The topics of the outbox messages not yet sent, oldest first."""
    rows = db.rows("SELECT topic FROM outbox WHERE published_at IS NULL ORDER BY id")
    return [str(row["topic"]) for row in rows]


def app_of(client: TestClient) -> FastAPI:
    """The FastAPI app behind `client`."""
    assert isinstance(client.app, FastAPI)
    return client.app


def reset_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget this process's runtime registry and snapshot until the test ends.

    The state is process-wide (`install_runtime`); monkeypatch restores it.
    """
    for attribute, value in (
        ("registry", None),
        ("snapshot", RuntimeSnapshot()),
        ("env_defaults", {}),
        ("notify", None),
    ):
        monkeypatch.setattr(f"app.core.runtime.state._runtime.{attribute}", value)


def set_runtime_setting(client: TestClient, db: Db, name: str, value: object) -> None:
    """Store a runtime setting for the running app, as an admin would.

    The app reloads its snapshot before this returns. The next test starts
    from the truncated table, so nothing leaks.
    """
    db.execute(
        "INSERT INTO runtime_settings (name, value) VALUES (:n, CAST(:v AS jsonb)) "
        "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value",
        n=name,
        v=json.dumps(value),
    )
    call_in_app(client, lambda: reload_runtime(app_of(client).state.session_factory))


def run_async[T](coro: Awaitable[T]) -> T:
    """Run `coro` to completion on a fresh loop made by `LOOP_FACTORY`.

    For tests that call async code outside the TestClient (own engines only,
    never the app engine, which lives on the TestClient's loop).
    """

    async def _wrapper() -> T:
        return await coro

    return asyncio.run(_wrapper(), loop_factory=LOOP_FACTORY)


def call_in_app[T](client: TestClient, func: Callable[[], Awaitable[T]]) -> T:
    """Run `func` on the event loop of an entered `client`.

    The app's engine, session factory and Redis pools live on that loop.
    """
    assert client.portal is not None, "enter the TestClient as a context manager"
    return client.portal.call(func)


def run_task[**P, R](
    client: TestClient,
    # Any: the send and yield types of the task's coroutine are irrelevant.
    task: AsyncTaskiqDecoratedTask[P, Coroutine[Any, Any, R]],
    *args: P.args,
    **kwargs: P.kwargs,
) -> AsyncTaskiqTask[R]:
    """Enqueue `task` on the client app's broker and return once it ran.

    With the `app` fixture's inline broker the task runs before this
    returns, on the app's event loop, with the app's task database.
    """

    async def _kiq() -> AsyncTaskiqTask[R]:
        return await task.kiq(*args, **kwargs)

    return call_in_app(client, _kiq)


def log_text(caplog: pytest.LogCaptureFixture) -> str:
    """Every captured record as text, formatted tracebacks included.

    Tracebacks carry exception messages, which must not leak data either.
    """
    parts: list[str] = []
    for record in caplog.records:
        parts.append(f"{record.name} {record.msg} {record.getMessage()}")
        if record.exc_text:
            parts.append(record.exc_text)
        if record.exc_info:
            parts.append("".join(traceback.format_exception(*record.exc_info)))
    return "\n".join(parts)


def log_events(
    caplog: pytest.LogCaptureFixture, name: str | None = None
) -> list[dict[str, Any]]:
    """The structlog event dicts captured, optionally only the event `name`.

    Any: the values of a structlog event are whatever the call site logged.
    """
    events: list[dict[str, Any]] = []
    for record in caplog.records:
        msg = record.msg
        if isinstance(msg, dict):
            event = cast("dict[str, Any]", msg)
            if name is None or event.get("event") == name:
                events.append(event)
    return events


def module_tables(module: Module) -> set[str]:
    """Names of the tables that `module.models` defines.

    These are the tables of the mapped classes defined in that file plus the
    plain `Table` objects at its top level (an association table, say).
    Models imported from another file do not count.
    """
    models = module.models
    if models is None:
        return set()
    tables = [
        mapper.local_table
        for mapper in Base.registry.mappers
        if mapper.class_.__module__ == models.__name__
    ]
    tables += [value for value in vars(models).values() if isinstance(value, Table)]
    return {table.name for table in tables if isinstance(table, Table)}


def declared_tasks(
    tasks: ModuleType | None,
) -> list[AsyncTaskiqDecoratedTask[..., object]]:
    """The taskiq tasks defined in `tasks`, not the ones imported into it.

    `app.core.task` keeps the function's `__module__` (`functools.wraps`),
    which tells where a task is defined.
    """
    if tasks is None:
        return []
    return [
        value
        for value in vars(tasks).values()
        if isinstance(value, AsyncTaskiqDecoratedTask)
        and value.original_func.__module__ == tasks.__name__
    ]


def register(
    client: TestClient,
    *,
    username: str,
    email: str | None = None,
    password: str = PASSWORD,
    display_name: str | None = None,
) -> Response:
    """POST /auth/register; the email defaults to `<username>@example.com`."""
    payload = {
        "username": username,
        "email": email or f"{username}@example.com",
        "password": password,
    }
    if display_name is not None:
        payload["display_name"] = display_name
    return client.post("/api/v1/auth/register", json=payload)


def register_ok(
    client: TestClient,
    *,
    username: str,
    email: str | None = None,
    password: str = PASSWORD,
    display_name: str | None = None,
) -> Response:
    """`register` that fails loudly unless the API answered 201.

    Callers that need the verification token use the `captured_emails`
    fixture: without it mail is not configured and nothing is sent.
    """
    r = register(
        client,
        username=username,
        email=email,
        password=password,
        display_name=display_name,
    )
    assert r.status_code == 201, f"register failed: {r.status_code} {r.text[:200]}"
    return r


def login(
    client: TestClient,
    *,
    username: str,
    password: str = PASSWORD,
    headers: dict[str, str] | None = None,
) -> Response:
    """POST /auth/login with the OAuth2 password form."""
    return client.post(
        "/api/v1/auth/login",
        data={"username": username, "password": password},
        headers=headers or {},
    )


def bearer(access_token: str) -> dict[str, str]:
    """The `Authorization` header for an access token."""
    return {"Authorization": f"Bearer {access_token}"}


def register_and_login(
    client: TestClient,
    *,
    username: str = "alice",
    email: str | None = None,
    display_name: str | None = None,
) -> str:
    """Register a user, log in, and return the access token."""
    register_ok(client, username=username, email=email, display_name=display_name)
    r = login(client, username=username)
    assert r.status_code == 200, f"login failed: {r.text}"
    token: str = r.json()["access_token"]
    return token


@dataclass(frozen=True)
class Tokens:
    access: str
    refresh: str


def login_tokens(client: TestClient, username: str, password: str = PASSWORD) -> Tokens:
    """Log in and return the tokens, leaving the client's cookie jar EMPTY.

    Tests that juggle several sessions send the refresh token explicitly via
    `refresh_with`, so the shared jar can never hide which token was used.
    """
    r = login(client, username=username, password=password)
    assert r.status_code == 200, r.text
    refresh = r.cookies.get("refresh_token")
    assert refresh
    client.cookies.clear()
    return Tokens(access=r.json()["access_token"], refresh=refresh)


def refresh_with(
    client: TestClient, refresh_token: str
) -> tuple[Response, Tokens | None]:
    """POST /auth/refresh with an explicit refresh cookie.

    Returns the response and the new tokens (None unless 200). The jar is
    cleared afterwards.
    """
    r = client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"refresh_token={refresh_token}"}
    )
    # From this response's Set-Cookie, not the client's jar: parallel calls
    # (`run_parallel`) share the jar, and another thread may clear it first.
    new_refresh = r.cookies.get("refresh_token")
    client.cookies.clear()
    if r.status_code != 200:
        return r, None
    assert new_refresh
    return r, Tokens(access=r.json()["access_token"], refresh=new_refresh)


def change_password(
    client: TestClient,
    access: str | None,
    current: str = PASSWORD,
    new: str = "NewSecure456!",
) -> Response:
    """PUT /users/me/password; no `Authorization` header without a token."""
    return client.put(
        "/api/v1/users/me/password",
        json={"current_password": current, "new_password": new},
        headers=bearer(access) if access else {},
    )


def change_email(
    client: TestClient,
    access: str | None,
    new_email: str,
    password: str = PASSWORD,
) -> Response:
    """PUT /users/me/email; no `Authorization` header without a token."""
    return client.put(
        "/api/v1/users/me/email",
        json={"current_password": password, "new_email": new_email},
        headers=bearer(access) if access else {},
    )


def verify_email(client: TestClient, token: str) -> Response:
    """POST /auth/email/verify: redeem a verification or email-change token."""
    return client.post("/api/v1/auth/email/verify", json={"token": token})


def request_reset(
    client: TestClient,
    captured_emails: CapturedEmails,
    email: str = "alice@example.com",
) -> str:
    """POST /auth/password/forgot and return the mailed reset token."""
    r = client.post("/api/v1/auth/password/forgot", json={"email": email})
    assert r.status_code == 202, r.text
    return captured_emails.latest_token(email, "reset")


def reset_password(
    client: TestClient, token: str, new_password: str = NEW_PASSWORD
) -> Response:
    """POST /auth/password/reset with a mailed token."""
    return client.post(
        "/api/v1/auth/password/reset",
        json={"token": token, "new_password": new_password},
    )


class Db:
    """Synchronous SQL for fixtures and assertions (the `db` fixture).

    It uses the session's sync psycopg 3 engine and never touches the app's
    event loop or its async engine.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def rows(self, sql: str, **params: object) -> Sequence[RowMapping]:
        """All rows of `sql` as mappings."""
        with self._engine.connect() as conn:
            return conn.execute(text(sql), params).mappings().all()

    def one(self, sql: str, **params: object) -> RowMapping:
        """The single row of `sql`; fails the test on any other count."""
        rows = self.rows(sql, **params)
        assert len(rows) == 1, f"expected 1 row, got {len(rows)}: {sql}"
        return rows[0]

    def scalar(self, sql: str, **params: object) -> Any:  # noqa: ANN401 - the column type depends on the query
        """The first column of the first row, or None."""
        with self._engine.connect() as conn:
            return conn.execute(text(sql), params).scalar()

    def execute(self, sql: str, **params: object) -> None:
        """Run `sql` in its own committed transaction."""
        with self._engine.begin() as conn:
            conn.execute(text(sql), params)


def user_id_of(db: Db, username: str) -> str:
    """The id of the user `username`, as a string."""
    return str(db.scalar("SELECT id FROM users WHERE username = :u", u=username))


def active_session_count(db: Db, username: str) -> int:
    """Number of sessions of `username` that are not revoked."""
    return int(
        db.scalar(
            "SELECT count(*) FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE u.username = :u AND NOT s.is_revoked",
            u=username,
        )
    )


# Audit events of one type about one user (its pseudonym as target).
_AUDIT_EVENTS = (
    "SELECT e.event_type, e.actor_type, e.actor_pseudonym, e.target_ref, "
    "e.details, p.ip_address, p.user_agent "
    "FROM audit_events e LEFT JOIN audit_event_pii p ON p.event_id = e.id "
    "WHERE e.event_type = :e"
)
_AUDIT_TARGET = (
    " AND e.target_type = 'user' AND e.target_ref = ("
    "SELECT s.pseudonym::text FROM audit_subjects s "
    "JOIN users u ON u.id = s.user_id WHERE u.username = :u)"
)


def audit_events(
    db: Db, event: str, username: str | None = None
) -> Sequence[RowMapping]:
    """The audit events of type `event`, optionally about one user, oldest first.

    `event` is the stored type with its module: `users.login_failed`,
    `auth.login_success`.

    Each row has `event_type`, `actor_type`, `actor_pseudonym`, `target_ref`,
    `details` (a dict), `ip_address` and `user_agent`.
    """
    sql = _AUDIT_EVENTS
    params: dict[str, object] = {"e": event}
    if username:
        sql += _AUDIT_TARGET
        params["u"] = username
    return db.rows(sql + " ORDER BY e.id", **params)


def audit_count(db: Db, event: str, username: str | None = None) -> int:
    """Number of audit events of type `event`, optionally about one user."""
    return len(audit_events(db, event, username))


# The subject tells the mails apart (`app.modules.users.service.mail`).
_KIND_BY_SUBJECT = {
    "Verify your email address": "verify",
    "Reset your password": "reset",
    "Confirm your new email address": "change_email",
    "Your account has been locked": "account_locked",
    "A change of your email address was requested": "email_change_requested",
    "Your email address was changed": "email_change_completed",
    "Two-step verification was turned on": "mfa_enabled",
    "Two-step verification was turned off": "mfa_disabled",
    "A recovery code was used to sign in": "recovery_code_used",
    "You have been invited to an organization": "invitation",
}
_LINK = re.compile(r'href="([^"]+)"')


@dataclass(frozen=True)
class CapturedEmail:
    """One mail handed to the mailer, as the tests read it."""

    to: str
    # A token mail: verify, reset, change_email, invitation. A notice: account_locked,
    # email_change_requested, email_change_completed, mfa_enabled,
    # mfa_disabled, recovery_code_used.
    kind: str
    token: str | None  # read from the link in the body; None in a notice
    username: str
    link: str
    html: str

    @classmethod
    def from_message(cls, message: MessageSchema) -> CapturedEmail:
        """Read recipient, kind, link and token from a rendered message."""
        [recipient] = message.recipients
        body = message.body
        assert isinstance(body, str)
        match = _LINK.search(body)
        assert match, "the mail has no link"
        link = html.unescape(match.group(1))
        tokens = parse_qs(urlsplit(link).query).get("token")
        return cls(
            to=str(recipient.email),
            kind=_KIND_BY_SUBJECT[message.subject],
            token=tokens[0] if tokens else None,
            username=recipient.name or "",
            link=link,
            html=body,
        )


class CapturedEmails(list[CapturedEmail]):
    """Every dispatched mail, in order, so tests can assert "no mail" too."""

    def to(self, address: str) -> list[CapturedEmail]:
        """The mails to `address`, case-insensitive."""
        return [m for m in self if m.to.lower() == address.lower()]

    def of_kind(self, kind: str) -> list[CapturedEmail]:
        """The mails of one kind."""
        return [m for m in self if m.kind == kind]

    def latest_token(self, address: str, kind: str | None = None) -> str:
        """The token of the latest token mail to `address`; notices are skipped."""
        tokens = [
            m.token
            for m in self.to(address)
            if m.token is not None and (kind is None or m.kind == kind)
        ]
        if not tokens:
            raise KeyError(address)
        return tokens[-1]


class CapturingMailer:
    """Stands in for fastapi-mail's `FastMail`; records instead of sending."""

    def __init__(self, emails: CapturedEmails) -> None:
        self.emails = emails

    async def send_message(self, message: MessageSchema) -> None:
        """Record `message`."""
        self.emails.append(CapturedEmail.from_message(message))


SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


def admin_login(client: TestClient) -> None:
    """Log in to the admin panel; the client sends `Sec-Fetch-Site` from now on.

    The panel refuses state changes unless the browser marks them
    same-origin, as it does on the panel's own pages.
    """
    settings = get_settings()
    client.headers.update(SAME_ORIGIN)

    r = client.post(
        "/admin/login",
        data={
            "username": settings.ADMIN_USERNAME,
            "password": settings.ADMIN_PASSWORD.get_secret_value(),
        },
        follow_redirects=False,
    )
    assert r.status_code == 302, f"admin login failed: {r.status_code} {r.text[:200]}"


def run_action(
    client: TestClient,
    identity: str,
    slug: str,
    pks: list[str],
    *,
    headers: dict[str, str] | None = None,
) -> Response:
    """GET /admin/<identity>/action/<slug> for the rows `pks`, as the browser does."""
    return client.get(
        f"/admin/{identity}/action/{slug}",
        params={"pks": ",".join(pks)},
        headers=headers,
        follow_redirects=False,
    )


def redis_from_env(variable: str) -> redis_sync.Redis:
    """A sync client for the Redis URL in the environment `variable`.

    For example `TASKIQ_BROKER_URL`, the database that holds the task stream.
    """
    url = os.environ[variable]
    return redis_sync.Redis.from_url(url)


def redis_keys(r: redis_sync.Redis, pattern: str) -> list[bytes]:
    """The keys matching `pattern` (KEYS is fine on a test database)."""
    return cast("list[bytes]", r.keys(pattern))


def redis_dump() -> bytes:
    """Every key and value in every Redis database the app uses."""
    port = int(os.environ["CACHE_PORT"])
    # redis-py types replies as `bytes | str` (it depends on decode_responses).
    chunks: list[bytes | str] = []
    for db_index in range(16):
        with redis_sync.Redis(port=port, db=db_index) as r:
            keys = cast("Iterator[bytes]", r.scan_iter())
            for key in keys:
                chunks.append(key)
                kind = r.type(key)
                if kind == b"string":
                    chunks.append(r.get(key) or b"")
                elif kind == b"list":
                    chunks.extend(r.lrange(key, 0, -1))
                elif kind == b"stream":
                    for _id, fields in r.xrange(key) or []:
                        chunks.extend((fields or {}).values())
                elif kind == b"hash":
                    chunks.extend(r.hgetall(key).values())
                elif kind == b"set":
                    chunks.extend(r.smembers(key))
                elif kind == b"zset":
                    chunks.extend(cast("list[bytes]", r.zrange(key, 0, -1)))
                else:
                    raise AssertionError(f"unexpected Redis type {kind!r}")
    return b"\n".join(c if isinstance(c, bytes) else c.encode() for c in chunks)


def redis_from_cache_env() -> redis_sync.Redis:
    """A sync client for the cache database of the test environment."""
    port = int(os.environ["CACHE_PORT"])
    return redis_sync.Redis(port=port, db=int(os.environ.get("CACHE_DB", "0")))


def stored_log_levels() -> tuple[dict[str, tuple[str, int]], int]:
    """The runtime log-level overrides in Redis and the hash's own TTL.

    Returns:
        Target to (level, milliseconds left on the Redis clock), and the
        key's TTL in seconds (-2 when the hash does not exist).
    """
    with redis_from_cache_env() as r:
        seconds, microseconds = r.time()
        now_ms = int(seconds) * 1000 + int(microseconds) // 1000
        fields = r.hgetall(LOG_LEVELS_KEY)
        key_ttl = int(r.ttl(LOG_LEVELS_KEY))
    overrides: dict[str, tuple[str, int]] = {}
    for field, value in fields.items():
        level, expires_at_ms = decode_override(value)
        overrides[field.decode()] = (level, expires_at_ms - now_ms)
    return overrides, key_ttl


def set_cache_redis_config(name: str, value: int | str) -> None:
    """`CONFIG SET` on the cache's Redis (the session container)."""
    with redis_from_cache_env() as r:
        r.config_set(name, value)


def replace_with_string(key: bytes) -> None:
    """Overwrite `key` in the cache database with a plain string value."""
    with redis_from_cache_env() as r:
        r.set(key, b"not a sorted set")


def rate_limit_keys() -> list[bytes]:
    """The rate-limit keys in the cache database (`rate_limit:*`)."""
    with redis_from_cache_env() as r:
        return redis_keys(r, "rate_limit:*")


def behind_proxy(app: ASGIApp) -> ASGIApp:
    """`app` behind uvicorn's proxy-header middleware, as `run.py` serves it.

    The test client is the trusted proxy, so each request chooses its client
    address with `forwarded_for(ip)`; without the header it is `testclient`.
    """
    # uvicorn types its middleware with its own ASGI protocol classes; at
    # run time both sides are plain ASGI callables.
    return cast("ASGIApp", ProxyHeadersMiddleware(cast("Any", app), trusted_hosts="*"))


def forwarded_for(ip: str) -> dict[str, str]:
    """The header that makes `behind_proxy` use `ip` as the client address."""
    return {"X-Forwarded-For": ip}


def assert_rate_limited(r: Response, *, window: int) -> None:
    """`r` is a 429 problem `rate_limited` with a `Retry-After` within `window`."""
    assert r.status_code == 429, f"{r.status_code} {r.text[:200]}"
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["code"] == "rate_limited"
    retry_after = r.headers["retry-after"]
    assert retry_after.isdigit(), retry_after
    assert 1 <= int(retry_after) <= window, retry_after


def assert_nothing_personal_in_redis(*secrets: str) -> None:
    """No PII marker and none of `secrets` is stored in any Redis database."""
    dump = redis_dump()
    for secret in (PII_USERNAME, PII_EMAIL, *secrets):
        assert secret.encode() not in dump, secret
        assert secret.lower().encode() not in dump.lower(), secret


def run_parallel[T](n: int, fn: Callable[[int], T]) -> list[T]:
    """Run `fn(i)` in n threads released simultaneously by a barrier.

    With one shared `TestClient` (entered as a context manager) all requests are
    scheduled on the same portal event loop, so they interleave at every await,
    which is exactly the interleaving a real server produces.
    """
    barrier = threading.Barrier(n)

    def _task(i: int) -> T:
        barrier.wait(timeout=30)
        return fn(i)

    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(_task, i) for i in range(n)]
        return [f.result(timeout=120) for f in futures]


def jwt_secret() -> str:
    """The signing key the app under test uses."""
    return get_settings().JWT_SECRET_KEY.get_secret_value()


def forge_access_token(
    user_id: str,
    *,
    secret: str,
    drop: tuple[str, ...] = (),
    algorithm: str = "HS256",
    typ: str = "at+jwt",
    **overrides: object,
) -> str:
    """Build a signed access token; `drop` removes claims, `overrides` replaces them.

    `typ` is the header value; an empty string leaves the header out.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    claims: dict[str, object] = {
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "sub": user_id,
        "sid": str(uuid.uuid7()),
        "jti": str(uuid.uuid4()),
        "exp": now + timedelta(minutes=5),
        "iat": now,
        "nbf": now,
        "amr": ["pwd"],
        "auth_time": int(now.timestamp()),
    }
    claims.update(overrides)
    for name in drop:
        claims.pop(name, None)
    return jwt.encode(claims, secret, algorithm=algorithm, headers={"typ": typ})


def forge_expired_access_token(user_id: str) -> str:
    """A correctly signed access token of `user_id` that ran out an hour ago."""
    past = datetime.now(UTC) - timedelta(hours=1)
    return forge_access_token(
        user_id,
        secret=jwt_secret(),
        iat=past,
        nbf=past,
        exp=past + timedelta(minutes=5),
    )


def new_idempotency_key() -> str:
    """A fresh key as the frontend makes one: a UUIDv7 string."""
    return str(uuid.uuid7())


def keyed(key: str, headers: dict[str, str] | None = None) -> dict[str, str]:
    """`headers` plus `Idempotency-Key: <key>`."""
    return {**(headers or {}), "Idempotency-Key": key}


def idempotency_rows(db: Db, key: str | None = None) -> Sequence[RowMapping]:
    """The `idempotency_keys` rows, all or those of one key, oldest first."""
    if key is None:
        return db.rows("SELECT * FROM idempotency_keys ORDER BY created_at, id")
    return db.rows(
        "SELECT * FROM idempotency_keys WHERE key = :k ORDER BY created_at, id", k=key
    )


def assert_replayed(first: Response, retry: Response) -> None:
    """`retry` repeats `first` byte for byte, marked as a replay."""
    assert retry.status_code == first.status_code, retry.text
    assert retry.content == first.content
    assert retry.headers.get("content-type") == first.headers.get("content-type")
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert retry.headers["X-Request-ID"] != first.headers["X-Request-ID"]
    assert "set-cookie" not in retry.headers


MFA = "/api/v1/users/me/mfa"
MFA_TOTP = f"{MFA}/totp"
MFA_TOTP_CONFIRM = f"{MFA_TOTP}/confirm"
MFA_RECOVERY_CODES = f"{MFA}/recovery-codes"
LOGIN_MFA = "/api/v1/auth/login/mfa"


def register_verified(
    client: TestClient, captured_emails: CapturedEmails, username: str = "alice"
) -> None:
    """Register `username` and verify its address (notices go to verified ones)."""
    register_ok(client, username=username)
    r = verify_email(
        client, captured_emails.latest_token(f"{username}@example.com", "verify")
    )
    assert r.status_code == 204, r.text


@dataclass(frozen=True)
class Enrolled:
    """A signed-in user with TOTP turned on."""

    access: str
    refresh: str
    secret: str
    recovery_codes: list[str]


def enrol_totp(client: TestClient, username: str = "alice") -> Enrolled:
    """Sign in with the password and turn TOTP on; the cookie jar stays empty."""
    tokens = login_tokens(client, username)
    r = client.post(
        MFA_TOTP, json={"current_password": PASSWORD}, headers=bearer(tokens.access)
    )
    assert r.status_code == 201, r.text
    secret = r.json()["secret"]
    r = client.post(
        MFA_TOTP_CONFIRM,
        json={"code": pyotp.TOTP(secret).now()},
        headers=bearer(tokens.access),
    )
    assert r.status_code == 200, r.text
    return Enrolled(tokens.access, tokens.refresh, secret, r.json()["recovery_codes"])


def next_totp_code(secret: str) -> str:
    """The code of the next step: newer than the setup's, inside the window."""
    return pyotp.TOTP(secret).at(datetime.now(UTC) + timedelta(seconds=30))


def wrong_totp_code(secret: str) -> str:
    """A six-digit code that no step near now accepts."""
    totp = pyotp.TOTP(secret)
    now = datetime.now(UTC).timestamp()
    near = {totp.at(now + offset) for offset in (-60, -30, 0, 30, 60)}
    return next(c for c in (f"{i:06d}" for i in range(1_000_000)) if c not in near)


def amr_of(access_token: str) -> list[str]:
    """The `amr` claim of an access token (not verified)."""
    claims: dict[str, Any] = jwt.decode(
        access_token, options={"verify_signature": False}
    )
    return claims["amr"]


def password_step(client: TestClient, username: str = "alice") -> dict[str, Any]:
    """The password step of a login with MFA: the challenge."""
    r = login(client, username=username)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    assert body["mfa_required"] is True, body
    return body


def mfa_step(
    client: TestClient, challenge: dict[str, Any], code: str, method: str = "totp"
) -> Response:
    """POST /auth/login/mfa with the challenge of `password_step`."""
    return client.post(
        LOGIN_MFA,
        json={
            "challenge_token": challenge["challenge_token"],
            "method": method,
            "code": code,
        },
    )


def assert_problem(r: Response, status: int, code: str) -> None:
    """The response is a problem document with this status and code."""
    assert r.status_code == status, r.text
    assert r.json()["code"] == code


MFA_AMR = ["pwd", "otp", "mfa"]


def forge_mfa_access_token(user_id: str) -> str:
    """An access token of the public API whose session showed a second factor."""
    return forge_access_token(user_id, secret=jwt_secret(), amr=MFA_AMR)


def forge_admin_access_token(
    user_id: str, *, auth_time: datetime | None = None, **overrides: object
) -> str:
    """An admin access token (admin audience, `mfa` in `amr`).

    The admin routes read the token's claims and the account only, so a role
    holder in a test needs no TOTP enrolment and no admin sign-in; one test
    per flow signs in for real (`admin_sign_in`). `auth_time` defaults to
    now, a fresh step-up; an older one makes `sensitive` permissions answer
    403 `step_up_required`.
    """
    shown = auth_time if auth_time is not None else datetime.now(UTC)
    # Any: claim values of any JSON type, passed on as keyword overrides.
    claims: dict[str, Any] = {
        "aud": get_settings().admin_audience,
        "amr": MFA_AMR,
        "auth_time": int(shown.timestamp()),
        **overrides,
    }
    return forge_access_token(user_id, secret=jwt_secret(), **claims)


ADMIN_AUTH = "/api/v1/admin/auth"
ADMIN_REFRESH_COOKIE = "admin_refresh_token"


def admin_password_step(
    client: TestClient,
    username: str = "alice",
    password: str = PASSWORD,
    headers: dict[str, str] | None = None,
) -> Response:
    """POST /admin/auth/login with the OAuth2 password form."""
    return client.post(
        f"{ADMIN_AUTH}/login",
        data={"username": username, "password": password},
        headers=headers or {},
    )


def admin_mfa_step(
    client: TestClient, challenge: dict[str, Any], code: str, method: str = "totp"
) -> Response:
    """POST /admin/auth/login/mfa with the challenge of `admin_password_step`."""
    return client.post(
        f"{ADMIN_AUTH}/login/mfa",
        json={
            "challenge_token": challenge["challenge_token"],
            "method": method,
            "code": code,
        },
    )


def admin_sign_in(client: TestClient, username: str, secret: str) -> Tokens:
    """Sign in to the admin with the password and the next TOTP code.

    Returns the admin access token and the admin refresh token; the cookie
    jar is left empty.
    """
    r = admin_password_step(client, username)
    assert r.status_code == 200, r.text
    r = admin_mfa_step(client, r.json(), next_totp_code(secret))
    assert r.status_code == 200, r.text
    refresh = r.cookies.get(ADMIN_REFRESH_COOKIE)
    assert refresh
    client.cookies.clear()
    return Tokens(access=r.json()["access_token"], refresh=refresh)


def claims_of(access_token: str) -> dict[str, Any]:
    """The claims of an access token (not verified)."""
    claims: dict[str, Any] = jwt.decode(
        access_token, options={"verify_signature": False}
    )
    return claims


def insert_platform_role(
    db: Db,
    user_id: str,
    role: str = "admin",
    *,
    starts: str = "-1 hour",
    ends: str | None = None,
    revoked: bool = False,
) -> str:
    """Write a platform role assignment as the owner; returns its id.

    The range is `[now() + starts, now() + ends)` as PostgreSQL intervals
    (`"-2 hours"`), so a test makes an active, scheduled or ended assignment
    with the database clock and without sleeping. `ends=None` is open-ended.
    `revoked=True` sets `revoked_at`, as a revocation does.
    """
    assignment_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO platform_role_assignments (id, user_id, role, valid, revoked_at) "
        "VALUES (CAST(:id AS uuid), CAST(:user_id AS uuid), :role, "
        "tstzrange(now() + CAST(:starts AS interval), "
        "now() + CAST(:ends AS interval), '[)'), "
        "CASE WHEN CAST(:revoked AS boolean) THEN now() END)",
        id=assignment_id,
        user_id=user_id,
        role=role,
        starts=starts,
        ends=ends,
        revoked=revoked,
    )
    return assignment_id


PERMISSIONS_ADMIN = "/api/v1/admin/permissions"
PLATFORM_ROLE_ASSIGNMENTS = f"{PERMISSIONS_ADMIN}/assignments"


def audit_events_mentioning(db: Db, fragment: str) -> int:
    """Number of audit events whose `details` contain `fragment` (a PII probe)."""
    return int(
        db.scalar(
            "SELECT count(*) FROM audit_events WHERE details::text LIKE :p",
            p=f"%{fragment}%",
        )
    )


def remove_totp(
    client: TestClient, access: str, code: str, *, method: str = "totp"
) -> Response:
    """DELETE /users/me/mfa/totp with the password and a code of `method`."""
    return client.request(
        "DELETE",
        MFA_TOTP,
        json={"current_password": PASSWORD, "method": method, "code": code},
        headers=bearer(access),
    )


ORGS = "/api/v1/orgs"
DEFAULT_ORG_ROLES = ("owner", "admin", "member", "guest")


def insert_organization(db: Db, created_by: str, name: str = "Acme") -> str:
    """Write an organization with its four default roles as the owner; returns its id.

    Nobody is a member yet: add them with `insert_membership` and
    `insert_org_role_assignment`.
    """
    org_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO organizations (id, name, created_by) "
        "VALUES (CAST(:id AS uuid), :name, CAST(:by AS uuid))",
        id=org_id,
        name=name,
        by=created_by,
    )
    for key in DEFAULT_ORG_ROLES:
        db.execute(
            "INSERT INTO org_roles (id, org_id, builtin_key, name) "
            "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), :key, :name)",
            id=str(uuid.uuid7()),
            org=org_id,
            key=key,
            name=key.capitalize(),
        )
    return org_id


def org_role_id(db: Db, org_id: str, key: str) -> str:
    """The id of the default role `key` of an organization."""
    return str(
        db.scalar(
            "SELECT id FROM org_roles "
            "WHERE org_id = CAST(:o AS uuid) AND builtin_key = :k",
            o=org_id,
            k=key,
        )
    )


def insert_membership(
    db: Db,
    org_id: str,
    user_id: str,
    *,
    starts: str = "-1 hour",
    ends: str | None = None,
    ended: bool = False,
) -> str:
    """Write a membership as the owner; returns its id.

    The range is `[now() + starts, now() + ends)` as PostgreSQL intervals, so a
    test makes an active, scheduled or ended membership with the database
    clock. `ended=True` fills `ended_at`, as leaving or a removal does.
    """
    membership_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO memberships (id, org_id, user_id, valid, ended_at) "
        "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), CAST(:user AS uuid), "
        "tstzrange(now() + CAST(:starts AS interval), "
        "now() + CAST(:ends AS interval), '[)'), "
        "CASE WHEN CAST(:ended AS boolean) THEN now() END)",
        id=membership_id,
        org=org_id,
        user=user_id,
        starts=starts,
        ends=ends,
        ended=ended,
    )
    return membership_id


def insert_org_role_assignment(  # noqa: PLR0913 - one column each
    db: Db,
    org_id: str,
    role_id: str,
    user_id: str,
    *,
    starts: str = "-1 hour",
    ends: str | None = None,
    revoked: bool = False,
    principal_type: str = "user",
) -> str:
    """Write a role assignment as the owner (RLS does not apply); returns its id.

    The range is `[now() + starts, now() + ends)` as PostgreSQL intervals.
    `revoked=True` sets `revoked_at`, as a revocation does.
    `principal_type="group"` makes `user_id` a group's id.
    """
    assignment_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO org_role_assignments "
        "(id, org_id, role_id, principal_type, principal_id, valid, revoked_at) "
        "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), CAST(:role AS uuid), "
        ":kind, CAST(:user AS uuid), "
        "tstzrange(now() + CAST(:starts AS interval), "
        "now() + CAST(:ends AS interval), '[)'), "
        "CASE WHEN CAST(:revoked AS boolean) THEN now() END)",
        id=assignment_id,
        org=org_id,
        role=role_id,
        kind=principal_type,
        user=user_id,
        starts=starts,
        ends=ends,
        revoked=revoked,
    )
    return assignment_id


def insert_group(db: Db, org_id: str, name: str = "Team") -> str:
    """Write a group of an organization as the owner; returns its id."""
    group_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO org_groups (id, org_id, name) "
        "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), :name)",
        id=group_id,
        org=org_id,
        name=name,
    )
    return group_id


def insert_group_member(
    db: Db,
    org_id: str,
    group_id: str,
    user_id: str,
    *,
    starts: str = "-1 hour",
    ends: str | None = None,
    removed: bool = False,
) -> str:
    """Write a group member row as the owner; returns its id.

    The range is `[now() + starts, now() + ends)` as PostgreSQL intervals;
    `removed=True` fills `removed_at`, as a removal does.
    """
    member_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO org_group_members "
        "(id, org_id, group_id, user_id, valid, removed_at) "
        "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), CAST(:grp AS uuid), "
        "CAST(:user AS uuid), tstzrange(now() + CAST(:starts AS interval), "
        "now() + CAST(:ends AS interval), '[)'), "
        "CASE WHEN CAST(:removed AS boolean) THEN now() END)",
        id=member_id,
        org=org_id,
        grp=group_id,
        user=user_id,
        starts=starts,
        ends=ends,
        removed=removed,
    )
    return member_id


def org_audit_events(db: Db, event: str, org_id: str) -> Sequence[RowMapping]:
    """The audit events of type `event` of one organization, oldest first.

    Each row has `actor_type`, `actor_pseudonym`, `target_ref`, `org_id`,
    `details` and `ip_address`.
    """
    return db.rows(
        "SELECT e.actor_type, e.actor_pseudonym, e.target_ref, e.org_id, "
        "e.details, p.ip_address "
        "FROM audit_events e LEFT JOIN audit_event_pii p ON p.event_id = e.id "
        "WHERE e.event_type = :e AND e.org_id = CAST(:o AS uuid) ORDER BY e.id",
        e=event,
        o=org_id,
    )


def pseudonym_of(db: Db, user_id: str) -> str:
    """The audit pseudonym of a user, as a string."""
    return str(
        db.scalar(
            "SELECT pseudonym FROM audit_subjects WHERE user_id = CAST(:u AS uuid)",
            u=user_id,
        )
    )


def db_clock(db: Db) -> datetime:
    """The database's current time (`clock_timestamp()`).

    Bracket what the application wrote with the database clock (`now()`),
    not with `datetime.now(UTC)`: the host and the database container can
    differ by 100 ms and more.
    """
    value = db.scalar("SELECT clock_timestamp()")
    assert isinstance(value, datetime)
    return value


def backdate_starts(db: Db, org_id: str) -> None:
    """Move the starts the API wrote just now to an hour ago, by the database clock.

    The API writes "starts now" with the database's `now()`, which is right.
    But the Docker Desktop VM steps its clock back by about a second every 30
    seconds (measured 2026-12-13: -1.05 s every 31 s), so for the next second a
    range that started "now" has not started yet and the new owner is a
    stranger. A fixture that founds an organization and then works for a while
    shields itself with this. Starts further away than a minute (scheduled
    ranges) stay.
    """
    for table in ("memberships", "org_role_assignments", "org_group_members"):
        db.execute(
            f"UPDATE {table} SET valid = tstzrange(now() - interval '1 hour', "
            "upper(valid), '[)') WHERE org_id = CAST(:o AS uuid) "
            "AND lower(valid) BETWEEN now() - interval '1 minute' "
            "AND now() + interval '1 minute'",
            o=org_id,
        )


INVITATIONS = "/api/v1/invitations"


def insert_invitation(  # noqa: PLR0913 - one column each
    db: Db,
    org_id: str,
    email: str,
    role_id: str,
    invited_by: str | None,
    *,
    token: str | None = None,
    expires: str = "7 days",
    ended: str | None = None,
    reason: str | None = None,
    accepted_user_id: str | None = None,
) -> str:
    """Write an invitation as the owner; returns its id.

    `token` is stored hashed, so the test can use it in a link; without one a
    random hash is stored. `expires` and `ended` are PostgreSQL intervals
    from `now()` (`"-1 hour"` for one that has run out); `ended` with a
    `reason` (`accepted`, `declined`, `revoked`, `superseded`) writes an
    invitation that is closed. Use margins of minutes at least: the database
    clock steps in Docker Desktop.
    """
    invitation_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO invitations (id, org_id, email, role_id, invited_by, token_hash, "
        "expires_at, ended_at, end_reason, ended_by, accepted_user_id) "
        "VALUES (CAST(:id AS uuid), CAST(:org AS uuid), :email, CAST(:role AS uuid), "
        "CAST(:by AS uuid), :hash, now() + CAST(:expires AS interval), "
        "now() + CAST(:ended AS interval), :reason, "
        "CASE WHEN CAST(:ended AS interval) IS NULL THEN NULL "
        "ELSE CAST(:by AS uuid) END, CAST(:accepted AS uuid))",
        id=invitation_id,
        org=org_id,
        email=email,
        role=role_id,
        by=invited_by,
        hash=hash_token(token or str(uuid.uuid4())),
        expires=expires,
        ended=ended,
        reason=reason,
        accepted=accepted_user_id,
    )
    return invitation_id


JOBS = "/api/v1/admin/jobs"


async def relay_dispatches_now(app: FastAPI) -> int:
    """Send every pending admin dispatch (replay, run now, start) of `app`."""
    return await relay_dispatches(app.state.session_factory, batch_size=100)


def insert_job_run(  # noqa: PLR0913 - one column each
    db: Db,
    *,
    task_id: str | None = None,
    task_name: str = "users.cleanup",
    module: str = "users",
    status: str = "succeeded",
    attempt: int = 1,
    started: str = "-1 minute",
    summary: dict[str, int] | None = None,
) -> str:
    """Write a run record as the owner; returns its id.

    `started` is a PostgreSQL interval from `now()` (`"-2 hours"`); the run
    lasted 120 ms.
    """
    run_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO job_runs (id, task_id, task_name, module, status, attempt, "
        "delivery, worker_id, started_at, finished_at, duration_ms, summary) "
        "VALUES (CAST(:id AS uuid), :task_id, :task_name, :module, :status, "
        ":attempt, 1, 'w1', now() + CAST(:started AS interval), "
        "now() + CAST(:started AS interval) + interval '120 milliseconds', 120, "
        "CAST(:summary AS jsonb))",
        id=run_id,
        task_id=task_id or uuid.uuid4().hex,
        task_name=task_name,
        module=module,
        status=status,
        attempt=attempt,
        started=started,
        summary=json.dumps(summary) if summary is not None else None,
    )
    return run_id


def insert_dead_letter(
    db: Db,
    *,
    task_name: str = "users.send_token_email",
    kwargs: dict[str, object] | None = None,
    labels: dict[str, str] | None = None,
    reason: str = "retries_exhausted",
    status: str = "open",
    created: str = "-1 minute",
) -> str:
    """Write a dead letter as the owner; returns its id.

    `created` is a PostgreSQL interval from `now()` (`"-91 days"`).
    """
    letter_id = str(uuid.uuid7())
    db.execute(
        "INSERT INTO dead_letters (id, task_id, task_name, kwargs, labels, reason, "
        "error_type, attempts, status, created_at, updated_at) "
        "VALUES (CAST(:id AS uuid), :task_id, :task_name, CAST(:kwargs AS jsonb), "
        "CAST(:labels AS jsonb), :reason, 'TransientTaskError', 4, :status, "
        "now() + CAST(:created AS interval), now() + CAST(:created AS interval))",
        id=letter_id,
        task_id=uuid.uuid4().hex,
        task_name=task_name,
        kwargs=json.dumps(kwargs if kwargs is not None else {"token_id": "t-1"}),
        labels=json.dumps(labels or {}),
        reason=reason,
        status=status,
        created=created,
    )
    return letter_id


def audit_changes(db: Db, event_type: str) -> list[dict[str, Any]]:
    """The audit events of `event_type`, oldest first, with the reason text and address.

    Each dict has `actor_type`, `details`, `reason` (the free text, stored
    beside the event as personal data) and `ip_address`.
    """
    return [
        dict(row)
        for row in db.rows(
            "SELECT e.actor_type, e.details, p.reason, p.ip_address "
            "FROM audit_events e LEFT JOIN audit_event_pii p ON p.event_id = e.id "
            "WHERE e.event_type = :t ORDER BY e.id",
            t=event_type,
        )
    ]
