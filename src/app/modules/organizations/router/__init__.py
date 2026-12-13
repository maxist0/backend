"""HTTP routes of the organizations module: everything under `/orgs`.

One file per route; this package only combines them (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.organizations.router import (
    catalogue,
    leave,
    members,
    my_permissions,
    org,
    orgs,
    revoke,
    role_assignments,
    roles,
)

# The prefix goes on each include: FastAPI refuses a route whose prefix and
# path are both empty, and `GET /orgs` has the path "".
PREFIX = "/orgs"

router = APIRouter(tags=["organizations"])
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
):
    router.include_router(_routes.router, prefix=PREFIX)

__all__ = ["router"]
