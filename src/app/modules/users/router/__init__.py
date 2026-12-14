"""HTTP routes of the users module: everything under `/users/me`.

One file per route; this package only combines them. Sign-in flows are under
`/auth` (auth module); see ADR 0032.
"""

from fastapi import APIRouter

from app.modules.users.router import email, me, mfa, password, sessions

router = APIRouter(prefix="/users", tags=["users"])
router.include_router(me.router)
router.include_router(password.router)
router.include_router(email.router)
router.include_router(mfa.router)
router.include_router(sessions.router)

__all__ = ["router"]
