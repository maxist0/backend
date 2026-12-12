"""HTTP routes of the auth module: the sign-in flows under `/auth`.

One file per route (or group of one route's steps); this package only
combines them. What a signed-in user manages is under `/users/me` (users
module); see ADR 0032.
"""

from fastapi import APIRouter

from app.modules.auth.router import email, login, logout, password, refresh, register

router = APIRouter(prefix="/auth", tags=["authentication"])
router.include_router(register.router)
router.include_router(login.router)
router.include_router(logout.router)
router.include_router(refresh.router)
router.include_router(password.router)
router.include_router(email.router)

__all__ = ["router"]
