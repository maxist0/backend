"""Changing flags and settings: checked against the registry, audited, committed.

Each function is one use case: it locks the current row, writes, records a
`core.*` audit event, commits and then announces the change to every process.
The declarations come from the registry `install_runtime` set. The CLI calls
them, and the `config` module's admin API. See
documentation/runtime-config.md#changing-values.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit.models import AuditValue, CoreAuditEvent
from app.core.audit.write import Actor, AuditReason, record_audit
from app.core.contract import Flag, RuntimeSetting, RuntimeValue
from app.core.runtime.models import FlagOverride, FlagValue, SettingValue, SubjectType
from app.core.runtime.state import announce_change, installed_registry


class RuntimeConfigError(ValueError):
    """A change the declarations do not allow; the message names the reason."""


@dataclass(frozen=True, slots=True)
class _Change:
    """Who makes a change, why, and from where."""

    actor: Actor
    reason: AuditReason | None
    ip_address: str | None


async def set_flag(
    db: AsyncSession,
    name: str,
    *,
    enabled: bool,
    rollout_percent: int | None = None,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> None:
    """Switch a flag for everyone, optionally with a percentage rollout.

    Args:
        db: A session without an open transaction; committed here.
        name: A declared flag.
        enabled: The value for callers outside the rollout and overrides.
        rollout_percent: 0 to 100; that share of signed-in users gets the
            flag on, the rest off. Not allowed on a kill switch.
        actor: Who changes it.
        reason: Why, for the audit event.
        ip_address: The client address of an admin request, for the audit
            event.

    Raises:
        RuntimeConfigError: An undeclared flag, a percentage outside 0 to 100,
            or a rollout on a kill switch.
        RuntimeNotReadyError: `install_runtime` has not run in this process.
    """
    _declared_flag(name)
    if rollout_percent is not None:
        if name in installed_registry().kill_switches:
            raise RuntimeConfigError(f"kill switch {name!r} takes no rollout")
        if not 0 <= rollout_percent <= 100:  # noqa: PLR2004 - a percentage
            raise RuntimeConfigError("rollout_percent must be between 0 and 100")
    old = await _locked_flag(db, name)
    insert = pg_insert(FlagValue).values(
        name=name, enabled=enabled, rollout_percent=rollout_percent
    )
    await db.execute(
        insert.on_conflict_do_update(
            index_elements=[FlagValue.name],
            set_={
                "enabled": insert.excluded.enabled,
                "rollout_percent": insert.excluded.rollout_percent,
                "updated_at": func.now(),
            },
        )
    )
    await _audit_flag(
        db, name, old, (enabled, rollout_percent), _Change(actor, reason, ip_address)
    )
    await db.commit()
    await announce_change()


async def clear_flag(
    db: AsyncSession,
    name: str,
    *,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> bool:
    """Return a flag to its declared default; overrides stay.

    `reason` and `ip_address` go into the audit event, as in `set_flag`.

    Returns:
        False when the flag was not switched (nothing to do, no audit event).

    Raises:
        RuntimeConfigError: An undeclared flag.
    """
    _declared_flag(name)
    old = (
        await db.execute(
            delete(FlagValue)
            .where(FlagValue.name == name)
            .returning(FlagValue.enabled, FlagValue.rollout_percent)
        )
    ).one_or_none()
    if old is None:
        await db.rollback()
        return False
    await _audit_flag(
        db,
        name,
        (old.enabled, old.rollout_percent),
        None,
        _Change(actor, reason, ip_address),
    )
    await db.commit()
    await announce_change()
    return True


async def set_flag_override(  # noqa: PLR0913 - the change, who made it, why and from where
    db: AsyncSession,
    name: str,
    subject_type: SubjectType,
    subject_id: uuid.UUID,
    *,
    enabled: bool,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> None:
    """Set a flag's value for one user or one organization.

    `reason` and `ip_address` go into the audit event, as in `set_flag`.

    Raises:
        RuntimeConfigError: An undeclared flag or a kill switch.
    """
    _overridable_flag(name)
    key = (
        (FlagOverride.flag == name)
        & (FlagOverride.subject_type == subject_type)
        & (FlagOverride.subject_id == subject_id)
    )
    old = await db.scalar(select(FlagOverride.enabled).where(key).with_for_update())
    insert = pg_insert(FlagOverride).values(
        flag=name, subject_type=subject_type, subject_id=subject_id, enabled=enabled
    )
    await db.execute(
        insert.on_conflict_do_update(
            index_elements=[
                FlagOverride.flag,
                FlagOverride.subject_type,
                FlagOverride.subject_id,
            ],
            set_={"enabled": insert.excluded.enabled},
        )
    )
    await _audit_override(
        db,
        name,
        (subject_type, subject_id),
        (old, enabled),
        _Change(actor, reason, ip_address),
    )
    await db.commit()
    await announce_change()


async def clear_flag_override(
    db: AsyncSession,
    name: str,
    subject_type: SubjectType,
    subject_id: uuid.UUID,
    *,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> bool:
    """Remove a flag's override for one user or one organization.

    `reason` and `ip_address` go into the audit event, as in `set_flag`.

    Returns:
        False when there was no override (no audit event).

    Raises:
        RuntimeConfigError: An undeclared flag or a kill switch.
    """
    _overridable_flag(name)
    old = await db.scalar(
        delete(FlagOverride)
        .where(
            FlagOverride.flag == name,
            FlagOverride.subject_type == subject_type,
            FlagOverride.subject_id == subject_id,
        )
        .returning(FlagOverride.enabled)
    )
    if old is None:
        await db.rollback()
        return False
    await _audit_override(
        db,
        name,
        (subject_type, subject_id),
        (old, None),
        _Change(actor, reason, ip_address),
    )
    await db.commit()
    await announce_change()
    return True


async def set_setting(
    db: AsyncSession,
    name: str,
    value: object,
    *,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> RuntimeValue:
    """Change a runtime setting.

    `reason` and `ip_address` go into the audit event, as in `set_flag`.

    Returns:
        The stored value, converted to the declared type.

    Raises:
        RuntimeConfigError: An undeclared setting, or a value the
            declaration does not allow (type, bounds, choices).
    """
    declaration = _declared_setting(name)
    try:
        checked = declaration.check(value)
    except ValueError as exc:
        raise RuntimeConfigError(str(exc)) from None
    old = await db.scalar(
        select(SettingValue.value).where(SettingValue.name == name).with_for_update()
    )
    insert = pg_insert(SettingValue).values(name=name, value=checked)
    await db.execute(
        insert.on_conflict_do_update(
            index_elements=[SettingValue.name],
            set_={"value": insert.excluded.value, "updated_at": func.now()},
        )
    )
    await _audit_setting(db, name, old, checked, _Change(actor, reason, ip_address))
    await db.commit()
    await announce_change()
    return checked


async def reset_setting(
    db: AsyncSession,
    name: str,
    *,
    actor: Actor,
    reason: AuditReason | None = None,
    ip_address: str | None = None,
) -> bool:
    """Return a runtime setting to its declared default.

    `reason` and `ip_address` go into the audit event, as in `set_flag`.

    Returns:
        False when the setting was not changed (no audit event).

    Raises:
        RuntimeConfigError: An undeclared setting.
    """
    _declared_setting(name)
    old = await db.scalar(
        delete(SettingValue)
        .where(SettingValue.name == name)
        .returning(SettingValue.value)
    )
    if old is None:
        await db.rollback()
        return False
    await _audit_setting(db, name, old, None, _Change(actor, reason, ip_address))
    await db.commit()
    await announce_change()
    return True


def _declared_flag(name: str) -> Flag:
    flag = installed_registry().flags.get(name)
    if flag is None:
        raise RuntimeConfigError(f"flag {name!r} is not declared")
    return flag


def _overridable_flag(name: str) -> Flag:
    flag = _declared_flag(name)
    if name in installed_registry().kill_switches:
        raise RuntimeConfigError(f"kill switch {name!r} takes no overrides")
    return flag


def _declared_setting(name: str) -> RuntimeSetting:
    setting = installed_registry().runtime_settings.get(name)
    if setting is None:
        raise RuntimeConfigError(f"runtime setting {name!r} is not declared")
    return setting


async def _locked_flag(db: AsyncSession, name: str) -> tuple[bool, int | None] | None:
    row = (
        await db.execute(
            select(FlagValue.enabled, FlagValue.rollout_percent)
            .where(FlagValue.name == name)
            .with_for_update()
        )
    ).one_or_none()
    return None if row is None else (row.enabled, row.rollout_percent)


async def _audit_flag(
    db: AsyncSession,
    name: str,
    old: tuple[bool, int | None] | None,
    new: tuple[bool, int | None] | None,
    change: _Change,
) -> None:
    """None for `old` or `new` means the declared default."""
    await _record(
        db,
        CoreAuditEvent.FLAG_CHANGED,
        change,
        {
            "flag": name,
            "old_enabled": None if old is None else old[0],
            "old_rollout_percent": None if old is None else old[1],
            "new_enabled": None if new is None else new[0],
            "new_rollout_percent": None if new is None else new[1],
        },
    )


async def _audit_override(
    db: AsyncSession,
    name: str,
    subject: tuple[SubjectType, uuid.UUID],
    values: tuple[bool | None, bool | None],
    change: _Change,
) -> None:
    """The subject is the event's target: a user as pseudonym, an org by id."""
    subject_type, subject_id = subject
    user = subject_id if subject_type is SubjectType.USER else None
    org = subject_id if subject_type is SubjectType.ORG else None
    await _record(
        db,
        CoreAuditEvent.FLAG_OVERRIDE_CHANGED,
        change,
        {
            "flag": name,
            "subject_type": subject_type.value,
            "old": values[0],
            "new": values[1],
        },
        target_user_id=user,
        org_id=org,
    )


async def _audit_setting(
    db: AsyncSession,
    name: str,
    old: RuntimeValue | None,
    new: RuntimeValue | None,
    change: _Change,
) -> None:
    """None means the declared default; a float is stored as its text."""
    await _record(
        db,
        CoreAuditEvent.SETTING_CHANGED,
        change,
        {"setting": name, "old": _audit_value(old), "new": _audit_value(new)},
    )


def _audit_value(value: RuntimeValue | None) -> AuditValue:
    return repr(value) if isinstance(value, float) else value


async def _record(
    db: AsyncSession,
    event: CoreAuditEvent,
    change: _Change,
    details: Mapping[str, AuditValue],
    *,
    target_user_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
) -> None:
    await record_audit(
        db,
        event.event_type,
        actor_type=change.actor.actor_type,
        actor_user_id=change.actor.user_id,
        target_user_id=target_user_id,
        org_id=org_id,
        details=details,
        ip_address=change.ip_address,
        reason=change.reason,
    )
