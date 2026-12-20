"""HTTP routes of the permissions module: only admin routes so far.

`router` is the public router (empty). `admin_router` is the module's admin
API, which `create_app()` mounts under `<API_PREFIX>/admin/permissions`
behind `admin_access` (ADR 0021). One file per route (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.permissions.router import (
    assignment,
    assignments,
    catalogue,
    me,
    revoke,
)

router = APIRouter(prefix="/permissions", tags=["permissions"])

admin_router = APIRouter(tags=["admin: permissions"])
admin_router.include_router(me.router)
admin_router.include_router(catalogue.router)
admin_router.include_router(assignments.router)
admin_router.include_router(assignment.router)
admin_router.include_router(revoke.router)

__all__ = ["admin_router", "router"]
