"""The core tables of runtime flags and settings.

A row exists only while a value differs from the declared default; deleting
it restores the default. See documentation/runtime-config.md#tables.
"""

import uuid
from enum import StrEnum

from sqlalchemy import Boolean, CheckConstraint, Index, SmallInteger, String, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.contract import RuntimeValue
from app.core.database import Base, CreatedAt, Timestamps, value_enum


class SubjectType(StrEnum):
    """What a flag override applies to; the column stores the values."""

    USER = "user"
    ORG = "org"


class FlagValue(Timestamps, Base):
    """The switched value of a flag, with an optional percentage rollout."""

    __tablename__ = "runtime_flags"
    __table_args__ = (
        CheckConstraint(
            "rollout_percent BETWEEN 0 AND 100", name="rollout_percent_range"
        ),
    )

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    # The value for everyone without an override, and for anonymous callers
    # while a rollout is set.
    enabled: Mapped[bool] = mapped_column(Boolean)
    rollout_percent: Mapped[int | None] = mapped_column(SmallInteger)


class FlagOverride(CreatedAt, Base):
    """A flag's value for one user or one organization."""

    __tablename__ = "runtime_flag_overrides"
    # The account deletion (roadmap M1.4) deletes a user's overrides by subject.
    __table_args__ = (
        Index("ix_runtime_flag_overrides_subject", "subject_type", "subject_id"),
    )

    flag: Mapped[str] = mapped_column(String(128), primary_key=True)
    subject_type: Mapped[SubjectType] = mapped_column(
        value_enum(SubjectType, length=16), primary_key=True
    )
    # No foreign key: the core does not depend on the users or organizations
    # module.
    subject_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)


class SettingValue(Timestamps, Base):
    """The changed value of a runtime setting, as a JSON scalar."""

    __tablename__ = "runtime_settings"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[RuntimeValue] = mapped_column(JSONB)
