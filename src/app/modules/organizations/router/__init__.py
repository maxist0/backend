"""HTTP routes of the organizations module: `/orgs` and `/invitations`.

One file per route; this package only combines them (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.organizations.router import (
    accept,
    catalogue,
    decline,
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
    role_assignments,
    roles,
)

# The prefix goes on each include: FastAPI refuses a route whose prefix and
# path are both empty, and `GET /orgs` and `GET /invitations` have the path "".
PREFIX = "/orgs"
INVITATIONS_PREFIX = "/invitations"

router = APIRouter()
for _routes in (
    orgs,
    org,
    members,
    leave,
    my_permissions,
    roles,
    role_assignments,
    revoke,
    catalogue,
    invitations,
    invitation_revoke,
):
    router.include_router(_routes.router, prefix=PREFIX, tags=["organizations"])
for _routes in (lookup, accept, decline, my_invitations):
    router.include_router(
        _routes.router, prefix=INVITATIONS_PREFIX, tags=["invitations"]
    )

__all__ = ["router"]
