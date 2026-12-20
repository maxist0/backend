"""HTTP routes of the users module: everything under `/users/me`.

One file per route; this package only combines them. Sign-in flows are under
`/auth` (auth module); see ADR 0032. `admin_router` is the module's admin
API, which `create_app()` mounts under `<API_PREFIX>/admin/users` behind
`admin_access` (ADR 0021).
"""

from fastapi import APIRouter

from app.modules.users.router import (
    admin_activation,
    admin_force_password_change,
    admin_lock,
    admin_me,
    admin_mfa,
    admin_password_reset,
    admin_user,
    admin_user_session,
    admin_user_sessions,
    admin_users,
    admin_verify_email,
    email,
    me,
    mfa,
    password,
    sessions,
)

router = APIRouter(prefix="/users", tags=["users"])
router.include_router(me.router)
router.include_router(password.router)
router.include_router(email.router)
router.include_router(mfa.router)
router.include_router(sessions.router)

# The list route's path is empty, which FastAPI cannot include into another
# router without a prefix, so its router is the base of the admin router.
admin_router = admin_users.router
# `/me` before `/{user_id}`, which would otherwise take the path.
admin_router.include_router(admin_me.router)
admin_router.include_router(admin_user.router)
admin_router.include_router(admin_user_sessions.router)
admin_router.include_router(admin_user_session.router)
admin_router.include_router(admin_lock.router)
admin_router.include_router(admin_activation.router)
admin_router.include_router(admin_force_password_change.router)
admin_router.include_router(admin_verify_email.router)
admin_router.include_router(admin_password_reset.router)
admin_router.include_router(admin_mfa.router)

__all__ = ["admin_router", "router"]
