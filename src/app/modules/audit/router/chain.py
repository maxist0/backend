"""Admin route `GET /chain`: the state of the hash chain."""

from fastapi import APIRouter, status

from app.core import DbSession, SettingsDep, problem_responses
from app.modules.audit import service
from app.modules.audit.router._shared import READ_DEPENDENCIES, READ_ERRORS
from app.modules.audit.schemas import ChainStatusResponse

router = APIRouter()


@router.get(
    "/chain",
    status_code=status.HTTP_200_OK,
    summary="Show the state of the audit chain",
    dependencies=READ_DEPENDENCIES,
    responses=problem_responses(*READ_ERRORS),
)
async def get_audit_chain(db: DbSession, settings: SettingsDep) -> ChainStatusResponse:
    """Show the open chain, the sealer's backlog and the newest verification.

    The verification is the newest `core.chain_verified` event, written by
    the sealer for each day it closes and by `POST /verifications`. It
    proves that the chains are consistent with themselves; the comparison
    with heads outside the database is open decision D15. Needs
    `audit:event.read`.
    """
    return await service.chain_status(db, settings.AUDIT_RETENTION_DAYS)
