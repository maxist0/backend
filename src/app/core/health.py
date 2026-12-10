"""Liveness, startup, readiness and the Prometheus endpoint (without the API prefix).

One process per container is assumed: documentation/monitoring.md#api-metrics.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

from alembic.script import ScriptDirectory
from fastapi import APIRouter, FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Info, generate_latest
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.cache import RedisDep
from app.core.config import Settings, SettingsDep
from app.core.logging import get_logger

logger = get_logger(__name__)

METRICS_PATH = "/metrics"
# Relative to the working directory, like `alembic.ini`'s `script_location`:
# the image installs the package outside the source tree.
ALEMBIC_DIR = Path("alembic")

APP_INFO = Info("app", "Name, version and environment of the running API.")

CheckStatus = Literal["ok", "error"]


class LivenessResponse(BaseModel):
    """Answer of `GET /health`."""

    status: Literal["ok"]


class ReadinessResponse(BaseModel):
    """Answer of `GET /health/ready` and `/health/startup`: status and each check."""

    status: CheckStatus
    checks: dict[str, CheckStatus]


router = APIRouter(tags=["health"])


@router.get(
    "/health",
    status_code=200,
    summary="Liveness",
    description="Answers while the process serves requests. Checks no dependency.",
)
async def liveness() -> LivenessResponse:
    """Report that the process is alive."""
    return LivenessResponse(status="ok")


async def _check(
    name: str, probe: Callable[[], Awaitable[object]], seconds: float
) -> CheckStatus:
    """Run one readiness probe with a timeout; log a failure by type only."""
    try:
        async with asyncio.timeout(seconds):
            await probe()
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready" (503)
        logger.warning("health.check_failed", check=name, error_type=type(exc).__name__)
        return "error"
    return "ok"


async def _ping_database(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


@router.get(
    "/health/ready",
    status_code=200,
    summary="Readiness",
    description="Pings PostgreSQL and Redis. Answers 503 while one of them "
    "fails; `checks` names the failed dependency.",
    responses={503: {"model": ReadinessResponse, "description": "Not ready"}},
)
async def readiness(
    request: Request, response: Response, redis: RedisDep, settings: SettingsDep
) -> ReadinessResponse:
    """Report whether the database and Redis answer within the timeout."""
    engine: AsyncEngine = request.app.state.engine
    timeout = settings.READINESS_TIMEOUT_SECONDS
    checks: dict[str, CheckStatus] = {
        "database": await _check("database", lambda: _ping_database(engine), timeout),
        "redis": await _check("redis", redis.ping, timeout),  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType] - redis-py leaves `**kwargs` of ping() unannotated
    }
    ready = all(status == "ok" for status in checks.values())
    if not ready:
        response.status_code = 503
    return ReadinessResponse(status="ok" if ready else "error", checks=checks)


SchemaState = Literal["current", "ahead", "behind"]


class SchemaBehindError(RuntimeError):
    """The database lacks a migration of this image, or is not migrated at all."""


@dataclass(frozen=True, slots=True)
class MigrationScripts:
    """The revisions this image ships: its heads and every revision it knows."""

    heads: frozenset[str]
    known: frozenset[str]


@cache
def migration_scripts() -> MigrationScripts:
    """Read the migration scripts once per process (Alembic imports each file).

    A failure (no `alembic/` in the working directory) is not cached.
    """
    script = ScriptDirectory(str(ALEMBIC_DIR))
    return MigrationScripts(
        heads=frozenset(script.get_heads()),
        known=frozenset(revision.revision for revision in script.walk_revisions()),
    )


def schema_state(applied: frozenset[str], scripts: MigrationScripts) -> SchemaState:
    """Compare the database's revisions with the image's scripts.

    `ahead` is a revision the image does not know: a newer image migrated the
    database. Expand/contract migrations keep an older image working then
    (a rollback, an old replica during a rolling update).
    """
    if not applied:
        return "behind"
    if applied == scripts.heads:
        return "current"
    if applied - scripts.known:
        return "ahead"
    return "behind"


async def _check_schema(engine: AsyncEngine) -> None:
    """Raise unless the database is at or ahead of the image's migration head."""
    scripts = await asyncio.to_thread(migration_scripts)
    async with engine.connect() as connection:
        result = await connection.execute(
            text("SELECT version_num FROM alembic_version")
        )
        applied = frozenset(result.scalars())
    state = schema_state(applied, scripts)
    if state == "behind":
        raise SchemaBehindError
    if state == "ahead":
        logger.warning(
            "health.schema_ahead",
            applied=sorted(applied),
            heads=sorted(scripts.heads),
        )


@router.get(
    "/health/startup",
    status_code=200,
    summary="Startup",
    description="Answers 200 once the database schema is at the head of this "
    "image's migration scripts or ahead of it (migrated by a newer image), 503 "
    "while a migration is missing. A startup probe: once it succeeded, use "
    "`/health` and `/health/ready`.",
    responses={503: {"model": ReadinessResponse, "description": "Not started"}},
)
async def startup(
    request: Request, response: Response, settings: SettingsDep
) -> ReadinessResponse:
    """Report whether the process may start serving: no migration is missing."""
    state = request.app.state
    if not getattr(state, "schema_ready", False):
        engine: AsyncEngine = state.engine
        status = await _check(
            "schema",
            lambda: _check_schema(engine),
            settings.READINESS_TIMEOUT_SECONDS,
        )
        # The schema does not move back under a running process; check once.
        state.schema_ready = status == "ok"
    if not state.schema_ready:
        response.status_code = 503
        return ReadinessResponse(status="error", checks={"schema": "error"})
    return ReadinessResponse(status="ok", checks={"schema": "ok"})


metrics_router = APIRouter()


@metrics_router.get(METRICS_PATH, include_in_schema=False)
async def metrics() -> Response:
    """Expose the default registry in the Prometheus text format."""
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


def include_health_routes(app: FastAPI, settings: Settings) -> None:
    """Mount the health endpoints and, with `METRICS_ENABLED`, `/metrics`."""
    app.include_router(router)
    if settings.METRICS_ENABLED:
        APP_INFO.info(
            {
                "name": settings.APP_NAME,
                "version": settings.APP_VERSION,
                "environment": settings.ENVIRONMENT.value,
            }
        )
        app.include_router(metrics_router)
