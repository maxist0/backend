"""HTTP routes of the audit module: only admin routes.

`router` is the public router (empty). `admin_router` is the search and
chain API, which `create_app()` mounts under `<API_PREFIX>/admin/audit`
behind `admin_access` (ADR 0021). One file per route (ADR 0032).
"""

from fastapi import APIRouter

from app.modules.audit.router import (
    chain,
    chain_days,
    client_data,
    event,
    event_types,
    events,
    histogram,
    verifications,
)

router = APIRouter(prefix="/audit", tags=["audit"])

admin_router = APIRouter(tags=["admin: audit"])
admin_router.include_router(events.router)
# Before `/events/{event_id}`, which would take `histogram` for an id.
admin_router.include_router(histogram.router)
admin_router.include_router(event.router)
admin_router.include_router(client_data.router)
admin_router.include_router(event_types.router)
admin_router.include_router(chain.router)
admin_router.include_router(chain_days.router)
admin_router.include_router(verifications.router)

__all__ = ["admin_router", "router"]
