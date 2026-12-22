"""Reads of the core's runtime tables for the config admin API; never writes.

The writes are the core's (`set_flag`, `set_setting`, ...), which check,
audit and announce every change.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    FlagOverride,
    FlagValue,
    Pagination,
    SettingValue,
    SubjectType,
    paginate,
)


async def stored_flags(db: AsyncSession) -> dict[str, FlagValue]:
    """Every switched flag by name, kill switches included."""
    return {row.name: row for row in await db.scalars(select(FlagValue))}


async def stored_flag(db: AsyncSession, name: str) -> FlagValue | None:
    """The switched value of one flag, or None while it has its default."""
    return await db.get(FlagValue, name, populate_existing=True)


async def override_counts(
    db: AsyncSession, names: list[str] | None = None
) -> dict[str, int]:
    """The number of overrides of each flag that has one; only `names` if given."""
    statement = select(FlagOverride.flag, func.count()).group_by(FlagOverride.flag)
    if names is not None:
        statement = statement.where(FlagOverride.flag.in_(names))
    return dict((await db.execute(statement)).all())


async def list_overrides(
    db: AsyncSession,
    flag: str,
    page: Pagination,
    subject_type: SubjectType | None,
) -> tuple[list[FlagOverride], str | None]:
    """One page of a flag's overrides, by subject id descending.

    The subject id is the page key: user and organization ids are random
    UUIDs from different tables, so within one flag they do not repeat.
    """
    statement = select(FlagOverride).where(FlagOverride.flag == flag)
    if subject_type is not None:
        statement = statement.where(FlagOverride.subject_type == subject_type)
    return await paginate(db, statement, key=FlagOverride.subject_id, page=page)


async def get_override(
    db: AsyncSession, flag: str, subject_type: SubjectType, subject_id: uuid.UUID
) -> FlagOverride | None:
    """One override, read again from the database."""
    return await db.get(
        FlagOverride, (flag, subject_type, subject_id), populate_existing=True
    )


async def stored_settings(db: AsyncSession) -> dict[str, SettingValue]:
    """Every changed setting by name."""
    return {row.name: row for row in await db.scalars(select(SettingValue))}


async def stored_setting(db: AsyncSession, name: str) -> SettingValue | None:
    """The changed value of one setting, or None while it has its default."""
    return await db.get(SettingValue, name, populate_existing=True)
