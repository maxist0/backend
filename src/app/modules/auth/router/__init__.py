"""HTTP routes of the auth module: the sign-in flows under `/auth`.

One file per route (or group of one route's steps); this package only
combines them. What a signed-in user manages is under `/users/me` (users
module); see ADR 0032. The admin sign-in lives under `/admin/auth`
(ADR 0021): `admin_sign_in_router` starts and ends the admin session and is
mounted without `admin_access`; `admin_router` needs an admin access token.
"""

from fastapi import APIRouter

from app.modules.auth.router import (
    admin_login,
    admin_logout,
    admin_refresh,
    admin_step_up,
    email,
    login,
    logout,
    password,
    refresh,
    register,
)

router = APIRouter(prefix="/auth", tags=["authentication"])
router.include_router(register.router)
router.include_router(login.router)
router.include_router(logout.router)
router.include_router(refresh.router)
router.include_router(password.router)
router.include_router(email.router)

admin_sign_in_router = APIRouter(tags=["admin: authentication"])
admin_sign_in_router.include_router(admin_login.router)
admin_sign_in_router.include_router(admin_refresh.router)
admin_sign_in_router.include_router(admin_logout.router)

admin_router = APIRouter(tags=["admin: authentication"])
admin_router.include_router(admin_step_up.router)

__all__ = ["admin_router", "admin_sign_in_router", "router"]
