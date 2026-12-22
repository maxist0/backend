"""`GET /config`: the public configuration of the frontend."""

from fastapi import APIRouter, status

from app.core import (
    RateLimitedError,
    RegistryDep,
    SettingsDep,
    by_ip,
    by_ipv6_48,
    problem_responses,
    rate_limit,
)
from app.modules.config import service
from app.modules.config.schemas import PublicConfigResponse

router = APIRouter()


@router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="Get the public configuration",
    dependencies=[
        rate_limit("config.public.ip", "120/minute", key=by_ip),
        rate_limit("config.public.ipv6_48", "600/minute", key=by_ipv6_48),
    ],
    responses=problem_responses(RateLimitedError),
)
async def get_public_config(
    registry: RegistryDep, settings: SettingsDep
) -> PublicConfigResponse:
    """Return the API version and the public feature flags and settings.

    No sign-in needed; the answer is the same for every caller. A flag has
    its global value here: overrides for a user or an organization and
    percentage rollouts apply only where the backend checks the flag for a
    signed-in caller. A change made in the admin panel shows within a
    second.
    """
    return service.public_config(registry, settings.APP_VERSION)
