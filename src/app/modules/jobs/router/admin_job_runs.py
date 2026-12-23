"""`POST /admin-jobs/{name}/runs`: start a manual job."""

from typing import Annotated

from fastapi import APIRouter, Body, Depends, Request, status

from app.core import DbSession, RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.dependencies import TaskNamePath, require_admin_job_permission
from app.modules.jobs.errors import AdminJobNotFoundError
from app.modules.jobs.router._shared import WRITE_ERRORS, WRITE_RATE_LIMIT, client_ip
from app.modules.jobs.schemas import DispatchAcceptedResponse, StartAdminJobRequest
from app.modules.users import AdminIdempotent, AdminUser, require_platform_permission

router = APIRouter()


@router.post(
    "/admin-jobs/{name}/runs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a manual job",
    # Both permissions before the marker: a replay skips what follows it.
    dependencies=[
        WRITE_RATE_LIMIT,
        require_platform_permission(service.MANAGE),
        Depends(require_admin_job_permission),
        AdminIdempotent,
    ],
    responses=problem_responses(*WRITE_ERRORS, AdminJobNotFoundError),
)
async def start_admin_job(
    name: TaskNamePath,
    body: Annotated[StartAdminJobRequest, Body()],
    request: Request,
    db: DbSession,
    registry: RegistryDep,
    admin: AdminUser,
) -> DispatchAcceptedResponse:
    """Queue one run of the job with the given parameters.

    The parameters must fit the job's `params_schema` (422 at
    `body.params.<name>` otherwise). Recorded as `jobs.job_started` with the
    reason; the parameters are not recorded. Needs `jobs:job.manage`, the
    job's own permission and a recent second factor.
    """
    return await service.start_admin_job(
        db, registry, name, body, admin_id=admin.id, ip_address=client_ip(request)
    )
