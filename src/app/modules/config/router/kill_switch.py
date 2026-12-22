"""`PUT /kill-switches/{module}`: switch a module off or on."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.errors import KillSwitchNotFoundError, RuntimeChangeRefusedError
from app.modules.config.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    ModuleName,
    client_ip,
)
from app.modules.config.schemas import KillSwitchResponse, SetKillSwitchRequest
from app.modules.users import AdminUser

router = APIRouter()


@router.put(
    "/kill-switches/{module}",
    status_code=status.HTTP_200_OK,
    summary="Switch a module off or on",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, KillSwitchNotFoundError, RuntimeChangeRefusedError
    ),
)
async def set_kill_switch(
    module: ModuleName,
    body: Annotated[SetKillSwitchRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> KillSwitchResponse:
    """Switch the module off (`enabled: false`) or on in every process.

    While it is off, its public routes answer 503 `module_disabled` and its
    tasks are skipped. Recorded as `core.flag_changed` with the reason.
    404 `kill_switch_not_found` for an unknown module or one that cannot be
    switched off. Needs `config:runtime.manage` and a recent second factor.
    """
    return await service.change_kill_switch(
        db,
        registry,
        module,
        body,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
