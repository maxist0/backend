"""`PUT /settings/{name}` and `POST /settings/{name}/reset`."""

from typing import Annotated

from fastapi import APIRouter, Body, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.config import service
from app.modules.config.errors import (
    InvalidSettingValueError,
    RuntimeChangeRefusedError,
    SettingAlreadyDefaultError,
    SettingNotFoundError,
)
from app.modules.config.router._shared import (
    WRITE_DEPENDENCIES,
    WRITE_ERRORS,
    SettingName,
    client_ip,
)
from app.modules.config.schemas import ResetRequest, SetSettingRequest, SettingResponse
from app.modules.users import AdminUser

router = APIRouter()


@router.put(
    "/settings/{name}",
    status_code=status.HTTP_200_OK,
    summary="Change a runtime setting",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS, SettingNotFoundError, InvalidSettingValueError
    ),
)
async def set_setting(
    name: SettingName,
    body: Annotated[SetSettingRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> SettingResponse:
    """Change the setting in every process.

    400 `invalid_setting_value` when the value does not fit the declaration
    (type, `minimum`, `maximum`, `choices`); the detail names the rule. 404
    `setting_not_found`. Recorded as `core.setting_changed` with the reason.
    Needs `config:runtime.manage` and a recent second factor.
    """
    return await service.change_setting(
        db, registry, name, body, admin_id=admin.id, ip_address=client_ip(request)
    )


@router.post(
    "/settings/{name}/reset",
    status_code=status.HTTP_200_OK,
    summary="Reset a runtime setting to its default",
    dependencies=WRITE_DEPENDENCIES,
    responses=problem_responses(
        *WRITE_ERRORS,
        SettingNotFoundError,
        SettingAlreadyDefaultError,
        RuntimeChangeRefusedError,
    ),
)
async def reset_setting(
    name: SettingName,
    body: Annotated[ResetRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> SettingResponse:
    """Return the setting to its declared default in every process.

    409 `setting_already_default` if it was not changed; 404
    `setting_not_found`. Recorded as `core.setting_changed` with the
    reason. Needs `config:runtime.manage` and a recent second factor.
    """
    return await service.reset_setting_to_default(
        db, registry, name, body, admin_id=admin.id, ip_address=client_ip(request)
    )
