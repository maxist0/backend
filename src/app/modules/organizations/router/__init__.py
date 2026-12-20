"""HTTP routes of the organizations module: `/orgs` and `/invitations`.

One file per route; this package only combines them (ADR 0032) and reports
stored permission names the registry no longer knows when the API starts.
`admin_router` is the admin's lookup of organizations, which `create_app()`
mounts under `<API_PREFIX>/admin/organizations` behind `admin_access`
(ADR 0021).
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from sqlalchemy.exc import SQLAlchemyError

from app.core import get_logger, log_unexpected_error
from app.modules.organizations import service
from app.modules.organizations.router import (
    accept,
    admin_organization,
    admin_organizations,
    catalogue,
    decline,
    explain,
    group,
    group_member,
    group_members,
    groups,
    invitation_revoke,
    invitations,
    leave,
    lookup,
    members,
    my_invitations,
    my_permissions,
    org,
    orgs,
    revoke,
    role,
    role_assignments,
    role_changes,
    role_preview,
    role_transfer,
    roles,
)

logger = get_logger(__name__)

# The prefix goes on each include: FastAPI refuses a route whose prefix and
# path are both empty, and `GET /orgs` and `GET /invitations` have the path "".
PREFIX = "/orgs"
INVITATIONS_PREFIX = "/invitations"


@asynccontextmanager
async def _report_unknown_permissions(app: FastAPI) -> AsyncGenerator[None]:
    """At API startup, warn about ticked permission names no module declares.

    FastAPI runs a router's lifespan inside the app's, after the database is
    bound. A failed report is logged and does not stop the start: it only
    informs (documentation/organizations.md#stored-names-the-registry-no-longer-knows).
    """
    try:
        async with app.state.session_factory() as db:
            await service.report_unknown_permissions(db, app.state.registry)
    except SQLAlchemyError as exc:
        log_unexpected_error(logger, "organizations.unknown_permissions_failed", exc)
    yield


router = APIRouter(lifespan=_report_unknown_permissions)
for _routes in (
    orgs,
    org,
    members,
    leave,
    my_permissions,
    explain,
    roles,
    role,
    role_changes,
    role_preview,
    role_transfer,
    role_assignments,
    revoke,
    groups,
    group,
    group_members,
    group_member,
    catalogue,
    invitations,
    invitation_revoke,
):
    router.include_router(_routes.router, prefix=PREFIX, tags=["organizations"])
for _routes in (lookup, accept, decline, my_invitations):
    router.include_router(
        _routes.router, prefix=INVITATIONS_PREFIX, tags=["invitations"]
    )

# The list route's path is empty, which FastAPI cannot include into another
# router without a prefix, so its router is the base of the admin router.
admin_router = admin_organizations.router
admin_router.include_router(admin_organization.router)

__all__ = ["admin_router", "router"]
