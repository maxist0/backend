"""`GET /admin-jobs`: the tasks an admin may start by hand."""

from fastapi import APIRouter, status

from app.core import RegistryDep, problem_responses
from app.modules.jobs import service
from app.modules.jobs.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.jobs.schemas import AdminJobResponse

router = APIRouter()


@router.get(
    "/admin-jobs",
    status_code=status.HTTP_200_OK,
    summary="List the manual jobs",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def list_admin_jobs(registry: RegistryDep) -> list[AdminJobResponse]:
    """Return every job the modules let an admin start, with its parameters' schema.

    A start needs the job's own `permission` besides `jobs:job.manage`. Not
    paginated: the list is the modules' declarations. Needs `jobs:job.read`.
    """
    return service.list_admin_jobs(registry)
