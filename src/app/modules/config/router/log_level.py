"""`PUT /log-levels/{target}` and `POST /log-levels/{target}/reset`."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RedisDep, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.errors import (
    LogLevelAlreadyDefaultError,
    LogLevelsUnavailableError,
    LogTargetNotFoundError,
    RuntimeChangeRefusedError,
)
from app.modules.config.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    LogTarget,
    client_ip,
)
from app.modules.config.schemas import (
    LogTargetResponse,
    ResetRequest,
    SetLogLevelRequest,
)
from app.modules.users import AdminUser

router = APIRouter()


@router.put(
    "/log-levels/{target}",
    status_code=status.HTTP_200_OK,
    summary="Set a log level for a while",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        LogTargetNotFoundError,
        RuntimeChangeRefusedError,
        LogLevelsUnavailableError,
    ),
)
async def set_log_level(
    target: LogTarget,
    body: Annotated[SetLogLevelRequest, Body()],
    request: Request,
    db: DbSession,
    client: RedisDep,
    registry: RegistryDep,
    admin: AdminUser,
) -> LogTargetResponse:
    """Set the target's level in every API, worker and relay process.

    The level reverts on its own after `ttl_seconds` (at most an hour).
    Recorded as `core.log_level_changed` with the reason. Needs
    `config:runtime.manage` and a recent second factor (403
    `step_up_required`). 404 `log_target_not_found`; 503
    `log_levels_unavailable` while Redis is unreachable (nothing changed).
    """
    return await service.change_log_level(
        db,
        client,
        registry,
        target,
        body,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )


@router.post(
    "/log-levels/{target}/reset",
    status_code=status.HTTP_200_OK,
    summary="Reset a log level",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        LogTargetNotFoundError,
        LogLevelAlreadyDefaultError,
        RuntimeChangeRefusedError,
        LogLevelsUnavailableError,
    ),
)
async def reset_log_level(
    target: LogTarget,
    body: Annotated[ResetRequest, Body()],
    request: Request,
    db: DbSession,
    client: RedisDep,
    registry: RegistryDep,
    admin: AdminUser,
) -> LogTargetResponse:
    """Return the target to `LOG_LEVEL` in every process now.

    Recorded as `core.log_level_changed` with the reason. 409
    `log_level_already_default` if it has no override; 404
    `log_target_not_found`; 503 `log_levels_unavailable` while Redis is
    unreachable. Needs `config:runtime.manage` and a recent second factor.
    """
    return await service.reset_log_level(
        db,
        client,
        registry,
        target,
        body,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
