"""Feature flags: switch a flag for everyone, and its overrides per subject."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    FlagValue,
    Page,
    Pagination,
    Registry,
    RuntimeConfigError,
    SubjectType,
    clear_flag,
    clear_flag_override,
    get_logger,
    set_flag,
    set_flag_override,
)
from app.modules.config import crud
from app.modules.config.errors import (
    FlagAlreadyDefaultError,
    FlagNotFoundError,
    FlagOverrideNotFoundError,
    RuntimeChangeRefusedError,
)
from app.modules.config.schemas import (
    FlagListResponse,
    FlagOverrideResponse,
    FlagResponse,
    ResetRequest,
    SetFlagOverrideRequest,
    SetFlagRequest,
)
from app.modules.config.service._shared import change_by

logger = get_logger(__name__)


def _declared_flag(registry: Registry, name: str) -> None:
    """Kill switches are not flags here: the modules page switches them."""
    if name not in registry.flags or name in registry.kill_switches:
        raise FlagNotFoundError


def _flag(
    registry: Registry, name: str, row: FlagValue | None, overrides: int
) -> FlagResponse:
    flag = registry.flags[name]
    return FlagResponse(
        name=name,
        module=name.partition(".")[0],
        description=flag.description,
        public=flag.public,
        default=flag.default,
        enabled=flag.default if row is None else row.enabled,
        rollout_percent=None if row is None else row.rollout_percent,
        switched=row is not None,
        override_count=overrides,
        updated_at=None if row is None else row.updated_at,
    )


async def flags_overview(db: AsyncSession, registry: Registry) -> FlagListResponse:
    """Every declared flag with its stored value; kill switches are left out.

    Args:
        db: The request's session.
        registry: The app's registry.

    Returns:
        The flags sorted by name.
    """
    stored = await crud.stored_flags(db)
    counts = await crud.override_counts(db)
    return FlagListResponse(
        items=[
            _flag(registry, name, stored.get(name), counts.get(name, 0))
            for name in sorted(registry.flags)
            if name not in registry.kill_switches
        ]
    )


async def _flag_now(db: AsyncSession, registry: Registry, name: str) -> FlagResponse:
    row = await crud.stored_flag(db, name)
    counts = await crud.override_counts(db, [name])
    return _flag(registry, name, row, counts.get(name, 0))


async def change_flag(
    db: AsyncSession,
    registry: Registry,
    name: str,
    body: SetFlagRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> FlagResponse:
    """Switch a flag for everyone, optionally with a percentage rollout.

    Raises:
        FlagNotFoundError: An undeclared flag, or a kill switch.
        RuntimeChangeRefusedError: The core refused the change.
    """
    _declared_flag(registry, name)
    actor, reason = change_by(admin_id, body.reason)
    try:
        await set_flag(
            db,
            name,
            enabled=body.enabled,
            rollout_percent=body.rollout_percent,
            actor=actor,
            reason=reason,
            ip_address=ip_address,
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    logger.info("config.flag_changed", user_id=str(admin_id), flag=name)
    return await _flag_now(db, registry, name)


async def reset_flag(
    db: AsyncSession,
    registry: Registry,
    name: str,
    body: ResetRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> FlagResponse:
    """Return a flag to its declared default; its overrides stay.

    Raises:
        FlagNotFoundError: An undeclared flag, or a kill switch.
        FlagAlreadyDefaultError: The flag was not switched.
        RuntimeChangeRefusedError: The core refused the change.
    """
    _declared_flag(registry, name)
    actor, reason = change_by(admin_id, body.reason)
    try:
        changed = await clear_flag(
            db, name, actor=actor, reason=reason, ip_address=ip_address
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    if not changed:
        raise FlagAlreadyDefaultError
    logger.info("config.flag_reset", user_id=str(admin_id), flag=name)
    return await _flag_now(db, registry, name)


async def list_flag_overrides(
    db: AsyncSession,
    registry: Registry,
    name: str,
    page: Pagination,
    subject_type: SubjectType | None,
) -> Page[FlagOverrideResponse]:
    """One page of a flag's overrides.

    Raises:
        FlagNotFoundError: An undeclared flag, or a kill switch.
    """
    _declared_flag(registry, name)
    rows, next_cursor = await crud.list_overrides(db, name, page, subject_type)
    return Page(
        items=[
            FlagOverrideResponse(
                flag=row.flag,
                subject_type=row.subject_type,
                subject_id=row.subject_id,
                enabled=row.enabled,
                created_at=row.created_at,
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )


async def change_flag_override(
    db: AsyncSession,
    registry: Registry,
    name: str,
    subject: tuple[SubjectType, uuid.UUID],
    body: SetFlagOverrideRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> FlagOverrideResponse:
    """Set a flag's value for one user or one organization.

    The subject is not looked up: an override of an id that names no one
    has no effect, and the account deletion removes a user's overrides.

    Raises:
        FlagNotFoundError: An undeclared flag, or a kill switch.
        RuntimeChangeRefusedError: The core refused the change.
    """
    _declared_flag(registry, name)
    subject_type, subject_id = subject
    actor, reason = change_by(admin_id, body.reason)
    try:
        await set_flag_override(
            db,
            name,
            subject_type,
            subject_id,
            enabled=body.enabled,
            actor=actor,
            reason=reason,
            ip_address=ip_address,
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    logger.info(
        "config.flag_override_changed",
        user_id=str(admin_id),
        flag=name,
        subject_type=subject_type.value,
    )
    row = await crud.get_override(db, name, subject_type, subject_id)
    if row is None:  # pragma: no cover - a parallel reset in between
        raise FlagOverrideNotFoundError
    return FlagOverrideResponse(
        flag=row.flag,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        enabled=row.enabled,
        created_at=row.created_at,
    )


async def reset_flag_override(
    db: AsyncSession,
    registry: Registry,
    name: str,
    subject: tuple[SubjectType, uuid.UUID],
    body: ResetRequest,
    *,
    admin_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    """Remove a flag's override for one user or one organization.

    Raises:
        FlagNotFoundError: An undeclared flag, or a kill switch.
        FlagOverrideNotFoundError: The flag has no override for the subject.
        RuntimeChangeRefusedError: The core refused the change.
    """
    _declared_flag(registry, name)
    subject_type, subject_id = subject
    actor, reason = change_by(admin_id, body.reason)
    try:
        changed = await clear_flag_override(
            db,
            name,
            subject_type,
            subject_id,
            actor=actor,
            reason=reason,
            ip_address=ip_address,
        )
    except RuntimeConfigError as exc:
        raise RuntimeChangeRefusedError(str(exc)) from None
    if not changed:
        raise FlagOverrideNotFoundError
    logger.info(
        "config.flag_override_reset",
        user_id=str(admin_id),
        flag=name,
        subject_type=subject_type.value,
    )
