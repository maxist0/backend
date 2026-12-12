"""add mfa_methods, mfa_recovery_codes, login_challenges and sessions.amr

Roadmap M1.0 (documentation/authentication.md#mfa, ADR 0031). The module
`users` owns `mfa_methods` and `mfa_recovery_codes`, the module `auth` owns
`login_challenges` (ADR 0032). `mfa_methods` holds one row per user and
method; only `totp` exists, and a new method replaces the CHECK constraint
`ck_mfa_methods_mfamethodtype` (value enums, ADR 0012). The TOTP secret is
stored AES-256-GCM encrypted. `mfa_recovery_codes` and `login_challenges`
store SHA-256 hashes only.

`sessions.amr` holds the `amr` claim of the login, copied on every
rotation. Existing sessions were all password logins, so the server default
`{pwd}` fills them; adding a column with a constant default is a catalog
change under a short ACCESS EXCLUSIVE lock, without a table rewrite.

The new tables' foreign keys lock `users` briefly (SHARE ROW EXCLUSIVE), so
the revision takes `users` before `sessions`, the application's lock order,
and every lock wait gives up after 5 s (`lock_timeout`). The default
privileges of `grant_app_roles` give `app_rw` access to the new tables.

The downgrade drops the tables with their rows: every account signs in with
the password alone again, and the recovery codes are gone.

Revision ID: ecf8e367073d
Revises: 391827d7d636
Create Date: 2026-12-11 23:53:29.416698+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "ecf8e367073d"
down_revision: str | Sequence[str] | None = "391827d7d636"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the MFA tables and the login challenges; add `sessions.amr`."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "login_challenges",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_login_challenges_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_login_challenges")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_login_challenges_token_hash")),
    )
    op.create_index(
        "ix_login_challenges_expires_at",
        "login_challenges",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_login_challenges_user_id", "login_challenges", ["user_id"], unique=False
    )
    op.create_table(
        "mfa_methods",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("method", sa.String(length=64), nullable=False),
        sa.Column("secret_encrypted", sa.Text(), nullable=True),
        sa.Column("target", sa.String(length=255), nullable=True),
        sa.Column("label", sa.String(length=64), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_step", sa.BigInteger(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method IN ('totp')",
            name=op.f("ck_mfa_methods_mfamethodtype"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_mfa_methods_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mfa_methods")),
        sa.UniqueConstraint("user_id", "method", name="uq_mfa_methods_user_id_method"),
    )
    op.create_index(
        "ix_mfa_methods_created_at", "mfa_methods", ["created_at"], unique=False
    )
    op.create_table(
        "mfa_recovery_codes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_mfa_recovery_codes_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mfa_recovery_codes")),
    )
    op.create_index(
        "ix_mfa_recovery_codes_user_id_code_hash",
        "mfa_recovery_codes",
        ["user_id", "code_hash"],
        unique=False,
    )
    op.add_column(
        "sessions",
        sa.Column(
            "amr",
            postgresql.ARRAY(sa.String(length=16)),
            server_default=sa.text("'{pwd}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop `sessions.amr` and the new tables with their rows."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(
        "ix_mfa_recovery_codes_user_id_code_hash", table_name="mfa_recovery_codes"
    )
    op.drop_table("mfa_recovery_codes")
    op.drop_index("ix_mfa_methods_created_at", table_name="mfa_methods")
    op.drop_table("mfa_methods")
    op.drop_index("ix_login_challenges_user_id", table_name="login_challenges")
    op.drop_index("ix_login_challenges_expires_at", table_name="login_challenges")
    op.drop_table("login_challenges")
    op.drop_column("sessions", "amr")
