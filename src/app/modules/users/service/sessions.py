"""The signed-in user's sessions: list them, end one.

A session is one login's rotation family; see
`documentation/authentication.md#managing-sessions`.
"""

import uuid

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import Page, Pagination, get_logger
from app.modules.users import crud
from app.modules.users.errors import SessionNotFoundError
from app.modules.users.models import SessionAudience
from app.modules.users.schemas import SessionResponse
from app.modules.users.service._shared import AuditEventType, audit

logger = get_logger(__name__)


async def list_my_sessions(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_family: uuid.UUID,
    page: Pagination,
) -> Page[SessionResponse]:
    """One page of the user's live sessions, newest login first.

    Admin sessions are not listed: they belong to the admin API.

    Args:
        db: The request's session; only reads.
        user_id: The signed-in user.
        current_family: The family of the request's access token (`sid`).
        page: The route's pagination.

    Returns:
        The page; the live session of each family carries the device data
        and the last activity, the family's first session the sign-in time.
    """
    rows, next_cursor = await crud.list_active_session_families(
        db, user_id, page, SessionAudience.USER
    )
    signed_in = await crud.get_family_sign_in_times(
        db, user_id, [row.family_id for row in rows]
    )
    return Page(
        items=[
            SessionResponse(
                id=row.family_id,
                signed_in_at=signed_in[row.family_id],
                last_active_at=row.created_at,
                expires_at=row.family_expires_at,
                ip_address=row.ip_address,
                user_agent=row.user_agent,
                device_name=row.device_name,
                amr=list(row.amr),
                current=row.family_id == current_family,
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )


async def revoke_my_session(
    db: AsyncSession,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    request: Request | None = None,
) -> None:
    """End one of the user's sessions: revoke its family under the user lock.

    The calling session may end itself; its next refresh then fails.

    Args:
        db: The request's session; the service commits.
        user_id: The signed-in user.
        family_id: The session to end, as `SessionResponse.id`.
        request: For the audit row's client address and user agent.

    Raises:
        SessionNotFoundError: The user has no live session with this id:
            another user's, unknown, revoked or expired alike.
    """
    revoked = await crud.revoke_family(
        db, user_id, family_id, reason="user_revoked", skip_expired=True
    )
    if not revoked:
        await db.rollback()  # releases the user lock
        raise SessionNotFoundError
    await audit(
        db,
        AuditEventType.SESSION_REVOKED,
        user_id,
        request,
        {"reason": "user_revoked", "family_id": str(family_id)},
    )
    await db.commit()
    logger.info("users.session_revoked", user_id=str(user_id))
