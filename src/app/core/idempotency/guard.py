"""The route guard of `Idempotency-Key`: claim the key, then store or replay.

Contract: documentation/api.md#idempotency-keys. Flow and storage rules:
documentation/adr/0014-idempotency-keys-in-postgres-same-transaction.md
"""

import hashlib
import hmac
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import timedelta
from http import HTTPStatus
from typing import Annotated, NoReturn

from fastapi import Depends, Request, Response, params
from prometheus_client import Counter
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message

from app.core.config import get_settings
from app.core.database import DbSession
from app.core.errors import (
    RateLimitedError,
    log_unexpected_error,
    render_handled_error,
    sqlstate,
)
from app.core.idempotency.errors import (
    IdempotencyKeyInUseError,
    IdempotencyKeyInvalidError,
    IdempotencyKeyReusedError,
    IdempotencyOutcomeUnknownError,
    IdempotentReplayError,
)
from app.core.idempotency.models import IdempotencyKey
from app.core.logging import get_logger
from app.core.middleware import RESPONSE_RECORDER, route_template
from app.core.security import derive_key

logger = get_logger(__name__)

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"

# Visible ASCII without quotes, backslash, comma or space, so the value is the
# same as a bare token and inside a Structured Field string. At least 16
# characters: in a route scope all anonymous clients share the key space,
# and a short key could be guessed (draft section 5). A UUID has 36.
_KEY = re.compile(r"[A-Za-z0-9+/=_.:~-]{16,255}")
_FINGERPRINT_LABEL = b"idempotency fingerprint key v1"

# How long a request waits for a parallel one with the same key before it
# gets 409. Longer waits rarely end in a replay (the first request stores its
# response only after its commit) but keep a pooled connection busy.
_SET_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '500ms'")
# Back to the session's value (server, role or connection options), so the
# service's own lock waits are not cut short.
_RESET_LOCK_TIMEOUT = text("SET LOCAL lock_timeout TO DEFAULT")
_LOCK_NOT_AVAILABLE = "55P03"

# A committed row without response older than this belongs to a request that
# will not finish: no request runs that long between its first commit and
# storing its response.
_IN_FLIGHT_SECONDS = 60
_MAX_STORED_BODY = 64 * 1024
# Response headers a replay repeats; everything else is per response (the
# middleware's headers) or must never be repeated (`Set-Cookie`).
_STORED_HEADERS = frozenset({b"content-type", b"location", b"www-authenticate"})

REQUESTS = Counter(
    "idempotency_requests_total",
    "Requests with an Idempotency-Key, by outcome.",
    ["outcome"],
)
for _outcome in (
    "stored",
    "not_stored",
    "replayed",
    "in_use",
    "outcome_unknown",
    "reused",
    "invalid",
):
    REQUESTS.labels(outcome=_outcome)


def parse_key(values: Sequence[str]) -> str | None:
    """The key of an `Idempotency-Key` header, bare or quoted; None without one.

    Args:
        values: Every value of the header in the request.

    Raises:
        IdempotencyKeyInvalidError: The header is repeated, empty or not a
            key of the documented format.
    """
    if not values:
        return None
    if len(values) > 1:
        raise IdempotencyKeyInvalidError()
    value = values[0]
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':  # noqa: PLR2004 - the two quotes
        value = value[1:-1]
    if not _KEY.fullmatch(value):
        raise IdempotencyKeyInvalidError()
    return value


def request_fingerprint(
    secret: str, method: str, path: str, query: bytes, body: bytes
) -> bytes:
    """HMAC-SHA256 of a request, to tell a retry from another request.

    Args:
        secret: `JWT_SECRET_KEY`; the HMAC key is derived from it for this
            purpose only.
        method: The request method.
        path: The request path; the same key on another object is another
            request.
        query: The raw query string.
        body: The raw body.

    Returns:
        The 32-byte digest.
    """
    # A derived key: without the secret, a stored fingerprint cannot be
    # tested against guessed passwords.
    mac = hmac.new(derive_key(secret, _FINGERPRINT_LABEL), digestmod=hashlib.sha256)
    # Length-prefixed, so no two different requests share an input.
    for part in (method.encode(), path.encode(errors="surrogateescape"), query, body):
        mac.update(len(part).to_bytes(8, "big"))
        mac.update(part)
    return mac.digest()


class RecordedResponse:
    """Copies the response messages the request middleware passes on.

    Keeps the status, the headers and up to `_MAX_STORED_BODY` of body; a
    larger body is dropped and marked `too_large`.
    """

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: list[tuple[bytes, bytes]] = []
        self.body = b""
        self.complete = False
        self.too_large = False

    def record(self, message: Message) -> None:
        """Take one `http.response.*` message."""
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = list(message.get("headers", ()))
        elif message["type"] == "http.response.body" and not self.complete:
            if not self.too_large:
                self.body += message.get("body", b"")
                if len(self.body) > _MAX_STORED_BODY:
                    self.too_large = True
                    self.body = b""
            self.complete = not message.get("more_body", False)


def is_storable_status(status: int) -> bool:
    """Whether a response with `status` may be stored for replay."""
    # A 5xx has an unknown outcome, and its replay would claim a failure that
    # may not be one. A 429 refuses before the work, so the retry must run.
    return status < HTTPStatus.INTERNAL_SERVER_ERROR and (
        status != HTTPStatus.TOO_MANY_REQUESTS
    )


def replayed_headers(raw: Sequence[tuple[bytes, bytes]]) -> list[list[str]]:
    """The headers of `raw` a replay repeats (`_STORED_HEADERS`), as strings."""
    return [
        [name.decode("latin-1"), value.decode("latin-1")]
        for name, value in raw
        if name.lower() in _STORED_HEADERS
    ]


def sets_cookie(raw: Sequence[tuple[bytes, bytes]]) -> bool:
    """Whether `raw` holds a `Set-Cookie`; such a response is never stored."""
    return any(name.lower() == b"set-cookie" for name, _ in raw)


async def _claim(
    db: AsyncSession, scope: str, key: str, fingerprint: bytes
) -> uuid.UUID | None:
    """Insert the key row; None if the key exists already (committed).

    Raises:
        IdempotencyKeyInUseError: A parallel request holds the key longer
            than the lock timeout.
    """
    statement = (
        pg_insert(IdempotencyKey)
        .values(id=uuid.uuid7(), scope=scope, key=key, fingerprint=fingerprint)
        .on_conflict_do_nothing(index_elements=["scope", "key"])
        .returning(IdempotencyKey.id)
    )
    await db.execute(_SET_LOCK_TIMEOUT)
    try:
        row_id = (await db.execute(statement)).scalar_one_or_none()
    except DBAPIError as exc:
        if sqlstate(exc) != _LOCK_NOT_AVAILABLE:
            raise
        # Also undoes the SET LOCAL.
        await db.rollback()
        REQUESTS.labels(outcome="in_use").inc()
        raise IdempotencyKeyInUseError() from None
    await db.execute(_RESET_LOCK_TIMEOUT)
    return row_id


async def _answer_existing(
    db: AsyncSession, scope: str, key: str, fingerprint: bytes
) -> NoReturn:
    """Answer a request whose key is taken: replay, 422 or 409."""
    recent = IdempotencyKey.created_at > func.statement_timestamp() - timedelta(
        seconds=_IN_FLIGHT_SECONDS
    )
    result = await db.execute(
        select(
            IdempotencyKey.fingerprint,
            IdempotencyKey.response_status,
            IdempotencyKey.response_headers,
            IdempotencyKey.response_body,
            recent,
        ).where(IdempotencyKey.scope == scope, IdempotencyKey.key == key)
    )
    row = result.one_or_none()
    if row is None:
        # Deleted since the insert saw it (cleanup, or a 429 of the first).
        REQUESTS.labels(outcome="in_use").inc()
        raise IdempotencyKeyInUseError()
    stored_fingerprint, status, headers, body, is_recent = row
    if not hmac.compare_digest(stored_fingerprint, fingerprint):
        REQUESTS.labels(outcome="reused").inc()
        raise IdempotencyKeyReusedError()
    if status is not None and headers is not None and body is not None:
        REQUESTS.labels(outcome="replayed").inc()
        logger.info("idempotency.replayed", status=status)
        response = Response(content=body, status_code=status)
        for name, value in headers:
            response.headers.append(name, value)
        response.headers[REPLAYED_HEADER] = "true"
        raise IdempotentReplayError(response)
    if is_recent:
        REQUESTS.labels(outcome="in_use").inc()
        raise IdempotencyKeyInUseError()
    REQUESTS.labels(outcome="outcome_unknown").inc()
    logger.warning("idempotency.outcome_unknown")
    raise IdempotencyOutcomeUnknownError()


async def _store(
    db: AsyncSession,
    row_id: uuid.UUID,
    status: int,
    headers: list[list[str]],
    body: bytes,
) -> bool:
    """Store the response on the row and commit; False if the row is gone."""
    result = await db.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.id == row_id)
        .values(response_status=status, response_headers=headers, response_body=body)
        .returning(IdempotencyKey.id)
        .execution_options(synchronize_session=False)
    )
    stored = result.scalar_one_or_none() is not None
    await db.commit()
    return stored


async def _finish_after_error(
    db: AsyncSession, row_id: uuid.UUID, exc: Exception
) -> None:
    """Store the error response if the row was committed before the error."""
    try:
        # Discards what the error left uncommitted, as `get_db` would. The
        # row is still found only if an earlier commit of the request (a
        # refusal's counters, say) wrote it: that request must not run again.
        await db.rollback()
        if isinstance(exc, RateLimitedError):
            # Delete a committed row, so the retry runs again.
            await db.execute(
                delete(IdempotencyKey)
                .where(IdempotencyKey.id == row_id)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            REQUESTS.labels(outcome="not_stored").inc()
            return
        response = render_handled_error(exc)
        if response is None or not is_storable_status(response.status_code):
            REQUESTS.labels(outcome="not_stored").inc()
            return
        stored = await _store(
            db,
            row_id,
            response.status_code,
            replayed_headers(response.raw_headers),
            bytes(response.body),
        )
        REQUESTS.labels(outcome="stored" if stored else "not_stored").inc()
    except DBAPIError as store_exc:
        # The caller re-raises the original error; this one is only logged.
        log_unexpected_error(logger, "idempotency.store_failed", store_exc)
        await db.rollback()
        REQUESTS.labels(outcome="not_stored").inc()


def _unstorable(db: AsyncSession, recorder: RecordedResponse) -> str | None:
    """Why a recorded response must not be stored, or None."""
    if recorder.too_large:
        return "too_large"
    if recorder.status is None or not recorder.complete:
        return "incomplete"
    if sets_cookie(recorder.headers):
        return "set_cookie"
    if db.new or db.dirty or db.deleted:
        # The guard's commit would write them although the route did not.
        return "uncommitted_changes"
    return None


async def _finish_after_success(
    db: AsyncSession, row_id: uuid.UUID, recorder: RecordedResponse
) -> None:
    """Store the recorded response and commit (the row too, if still open)."""
    reason = _unstorable(db, recorder)
    if reason is not None:
        logger.error("idempotency.response_not_stored", reason=reason)
    status = recorder.status
    if reason is not None or status is None or not is_storable_status(status):
        # A row the service committed stays without response (outcome
        # unknown); one it did not commit disappears, and a retry runs again.
        await db.rollback()
        REQUESTS.labels(outcome="not_stored").inc()
        return
    try:
        stored = await _store(
            db, row_id, status, replayed_headers(recorder.headers), recorder.body
        )
        if not stored:
            # The service rolled back the request's transaction on its success
            # path and with it the key row; this request was not protected.
            logger.error("idempotency.key_row_lost")
    except DBAPIError as exc:
        # The response is on its way already; a retry gets 409.
        log_unexpected_error(logger, "idempotency.store_failed", exc)
        await db.rollback()
        stored = False
    REQUESTS.labels(outcome="stored" if stored else "not_stored").inc()


# The guard functions `idempotent` created; the OpenAPI step and the tests
# find marked routes by them.
GUARDS: set[Callable[..., object]] = set()


def idempotent(
    *, scope: Callable[..., str | Awaitable[str | None] | None]
) -> params.Depends:
    """A route dependency that makes a route accept `Idempotency-Key`.

    Modules use the bound marker `Idempotent` from `app.modules.users`, last
    in `dependencies` after the rate limits; the rules for the service behind
    it are in documentation/module-features.md#making-a-route-idempotent.

    Args:
        scope: A FastAPI dependency returning the caller's scope id (the
            user id), or None for an anonymous request, which is scoped by
            route.

    Returns:
        The dependency for the route's `dependencies=[...]`.
    """

    async def idempotency_guard(
        request: Request,
        db: DbSession,
        owner: Annotated[str | None, Depends(scope)],
    ) -> AsyncIterator[None]:
        try:
            key = parse_key(request.headers.getlist(IDEMPOTENCY_KEY_HEADER))
        except IdempotencyKeyInvalidError:
            REQUESTS.labels(outcome="invalid").inc()
            raise
        if key is None:
            yield
            return
        if owner is not None:
            key_scope = f"user:{owner}"
        else:
            template = route_template(request.app, request.scope.get("route"))
            key_scope = f"route:{request.method} {template}"
        fingerprint = request_fingerprint(
            get_settings().JWT_SECRET_KEY.get_secret_value(),
            request.method,
            request.scope["path"],
            request.scope.get("query_string", b""),
            await request.body(),
        )
        row_id = await _claim(db, key_scope, key, fingerprint)
        if row_id is None:
            await _answer_existing(db, key_scope, key, fingerprint)
        recorder = RecordedResponse()
        request.scope[RESPONSE_RECORDER] = recorder
        try:
            yield
        except Exception as exc:
            await _finish_after_error(db, row_id, exc)
            raise
        await _finish_after_success(db, row_id, recorder)

    GUARDS.add(idempotency_guard)
    dependency: params.Depends = Depends(idempotency_guard)
    return dependency
