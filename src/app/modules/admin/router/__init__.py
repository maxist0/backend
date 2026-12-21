"""HTTP routes of the admin module: only admin routes.

`router` is the public router (empty). `admin_router` holds the manifest,
which `create_app()` mounts under `<API_PREFIX>/admin` behind `admin_access`
(ADR 0021). One file per route (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.admin.router import manifest

router = APIRouter(prefix="/admin", tags=["admin"])

admin_router = APIRouter(tags=["admin: admin"])
admin_router.include_router(manifest.router)

__all__ = ["admin_router", "router"]
