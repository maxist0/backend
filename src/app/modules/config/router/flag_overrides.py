"""`GET /flags/{name}/overrides`: a flag's overrides per user and organization."""

from typing import Annotated

from fastapi import APIRouter, Query, status

from app.core import (
    DbSession,
    Page,
    Pagination,
    RegistryDep,
    SubjectType,
    problem_responses,
)
from app.modules.config import service
from app.modules.config.errors import FlagNotFoundError
from app.modules.config.router._shared import (
    READ_DEPENDENCIES,
    READ_ERRORS,
    FlagName,
)
from app.modules.config.schemas import FlagOverrideResponse

router = APIRouter()


@router.get(
    "/flags/{name}/overrides",
    status_code=status.HTTP_200_OK,
    summary="List a feature flag's overrides",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS, FlagNotFoundError, 422),
)
async def list_flag_overrides(
    name: FlagName,
    db: DbSession,
    registry: RegistryDep,
    page: Pagination,
    subject_type: Annotated[SubjectType | None, Query()] = None,
) -> Page[FlagOverrideResponse]:
    """Return one page of the flag's overrides, optionally of one subject type.

    Ordered by subject id, descending. 404 `flag_not_found` for an
    undeclared flag or a kill switch. Needs `config:runtime.read`.
    """
    return await service.list_flag_overrides(db, registry, name, page, subject_type)
