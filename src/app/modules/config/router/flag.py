"""`PUT /flags/{name}` and `POST /flags/{name}/reset`."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.errors import (
    FlagAlreadyDefaultError,
    FlagNotFoundError,
    RuntimeChangeRefusedError,
)
from app.modules.config.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    FlagName,
    client_ip,
)
from app.modules.config.schemas import FlagResponse, ResetRequest, SetFlagRequest
from app.modules.users import AdminUser

router = APIRouter()


@router.put(
    "/flags/{name}",
    status_code=status.HTTP_200_OK,
    summary="Switch a feature flag",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, FlagNotFoundError, RuntimeChangeRefusedError
    ),
)
async def set_flag(
    name: FlagName,
    body: Annotated[SetFlagRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> FlagResponse:
    """Switch the flag for everyone, optionally with a percentage rollout.

    Overrides of single users and organizations still win. Recorded as
    `core.flag_changed` with the reason. 404 `flag_not_found` for an
    undeclared flag or a kill switch. Needs `config:runtime.manage` and a
    recent second factor.
    """
    return await service.change_flag(
        db, registry, name, body, admin_id=admin.id, ip_address=client_ip(request)
    )


@router.post(
    "/flags/{name}/reset",
    status_code=status.HTTP_200_OK,
    summary="Reset a feature flag to its default",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        FlagNotFoundError,
        FlagAlreadyDefaultError,
        RuntimeChangeRefusedError,
    ),
)
async def reset_flag(
    name: FlagName,
    body: Annotated[ResetRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> FlagResponse:
    """Return the flag to its declared default; its overrides stay.

    Recorded as `core.flag_changed` with the reason. 409
    `flag_already_default` if it was not switched; 404 `flag_not_found`.
    Needs `config:runtime.manage` and a recent second factor.
    """
    return await service.reset_flag(
        db, registry, name, body, admin_id=admin.id, ip_address=client_ip(request)
    )
