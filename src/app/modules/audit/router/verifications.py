"""Admin route `POST /verifications`: verify the chain on demand."""

from typing import Annotated

from fastapi import APIRouter, Body, status

from app.core import DbSession, problem_responses, rate_limit
from app.modules.audit import service
from app.modules.audit.router._shared import READ_ERRORS
from app.modules.audit.schemas import CreateVerificationRequest, VerificationResponse
from app.modules.users import (
    AdminIdempotent,
    AdminUser,
    by_admin_user,
    require_platform_permission,
)

router = APIRouter()


@router.post(
    "/verifications",
    status_code=status.HTTP_201_CREATED,
    summary="Verify the audit chain",
    dependencies=[
        # A year of chains is one long query: few per admin.
        rate_limit("audit.verify.user", "6/minute", key=by_admin_user),
        require_platform_permission(service.CHAIN_VERIFY),
        AdminIdempotent,
    ],
    responses=problem_responses(*READ_ERRORS),
)
async def create_audit_verification(
    body: Annotated[CreateVerificationRequest, Body()],
    db: DbSession,
    admin: AdminUser,
) -> VerificationResponse:
    """Recompute the hash chains of the days `from` to `to` and report what is broken.

    At most 366 days, none in the future. The result is recorded as a
    `core.chain_verified` event with the admin as actor; `GET /chain` and
    `GET /chain/days` read it back. The answer lists the first 1,000
    problems. It proves internal consistency only: the comparison with
    heads outside the database is open decision D15. Needs
    `audit:chain.verify`.
    """
    return await service.verify(db, admin.id, body)
