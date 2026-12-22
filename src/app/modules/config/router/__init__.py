"""HTTP routes of the config module.

`router` is the public router: `GET /config`, the frontend's configuration.
`admin_router` is the module's admin API, which
`create_app()` mounts under `<API_PREFIX>/admin/config` behind
`admin_access` (ADR 0021). One file per route (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.config.router import (
    flag,
    flag_override,
    flag_overrides,
    flags,
    kill_switch,
    log_level,
    modules,
    public_config,
    setting,
    settings,
)

router = APIRouter(tags=["config"])
# The route's path is "", so the prefix goes here (FastAPI refuses an empty
# path on a router without one).
router.include_router(public_config.router, prefix="/config")

admin_router = APIRouter(tags=["admin: config"])
admin_router.include_router(modules.router)
admin_router.include_router(log_level.router)
admin_router.include_router(kill_switch.router)
admin_router.include_router(flags.router)
admin_router.include_router(flag.router)
admin_router.include_router(flag_overrides.router)
admin_router.include_router(flag_override.router)
admin_router.include_router(settings.router)
admin_router.include_router(setting.router)

__all__ = ["admin_router", "router"]
