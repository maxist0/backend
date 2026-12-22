"""`PUT` and `POST .../reset` of one override of a feature flag.

The path is `/flags/{name}/overrides/{subject_type}/{subject_id}`.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Request, Response, status

from app.core import DbSession, RegistryDep, SubjectType, problem_responses
from app.modules.config import service
from app.modules.config.errors import (
    FlagNotFoundError,
    FlagOverrideNotFoundError,
    RuntimeChangeRefusedError,
)
from app.modules.config.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    FlagName,
    client_ip,
)
from app.modules.config.schemas import (
    FlagOverrideResponse,
    ResetRequest,
    SetFlagOverrideRequest,
)
from app.modules.users import AdminUser

router = APIRouter()

_PATH = "/flags/{name}/overrides/{subject_type}/{subject_id}"


@router.put(
    _PATH,
    status_code=status.HTTP_200_OK,
    summary="Set a feature flag for one user or organization",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, FlagNotFoundError, RuntimeChangeRefusedError
    ),
)
async def set_flag_override(  # noqa: PLR0913 - path, body and the request's resources
    *,
    name: FlagName,
    subject_type: SubjectType,
    subject_id: uuid.UUID,
    body: Annotated[SetFlagOverrideRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> FlagOverrideResponse:
    """Set the flag's value for one user (`user`) or organization (`org`).

    It wins over the global value and the rollout; a user's override wins
    over their organization's. The subject is not looked up. Recorded as
    `core.flag_override_changed` with the reason. 404 `flag_not_found` for
    an undeclared flag or a kill switch. Needs `config:runtime.manage` and
    a recent second factor.
    """
    return await service.change_flag_override(
        db,
        registry,
        name,
        (subject_type, subject_id),
        body,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )


@router.post(
    f"{_PATH}/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove a feature flag's override",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        FlagNotFoundError,
        FlagOverrideNotFoundError,
        RuntimeChangeRefusedError,
    ),
)
async def reset_flag_override(  # noqa: PLR0913 - path, body and the request's resources
    *,
    name: FlagName,
    subject_type: SubjectType,
    subject_id: uuid.UUID,
    body: Annotated[ResetRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> None:
    """Remove the flag's override for the user or organization.

    Recorded as `core.flag_override_changed` with the reason. 404
    `flag_override_not_found` if there is none, `flag_not_found` for an
    undeclared flag or a kill switch. Needs `config:runtime.manage` and a
    recent second factor.
    """
    await service.reset_flag_override(
        db,
        registry,
        name,
        (subject_type, subject_id),
        body,
        admin_id=admin.id,
        ip_address=client_ip(request),
    )
