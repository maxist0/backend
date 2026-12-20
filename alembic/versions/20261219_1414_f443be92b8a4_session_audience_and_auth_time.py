"""add the audience of sessions and login challenges, and sessions.auth_time

The admin session (roadmap M2.6): a session and a login challenge belong to
the public sign-in (`user`) or to the admin sign-in (`admin`), and the flows
of one never accept a token of the other. `sessions.auth_time` is the last
proof of authentication of a session's family (the login, or the latest
step-up with a second factor); the access token carries it as `auth_time`.

Expand step of an expand/contract change: code of the previous release
runs against this schema during a rolling update, so every new column has a
server default (`'user'`, `now()`) and old inserts keep working.

Locks and duration, in the application's lock order (`login_challenges`
before `sessions`):

1. One transaction under ACCESS EXCLUSIVE on both tables (`LOCK TABLE`
   first, `lock_timeout` 5 s): the two `audience` columns with a constant
   default and `auth_time` nullable, all catalog-only (no table rewrite);
   the value CHECKs (ADR 0012) `NOT VALID`; then the default `now()` for
   `auth_time`, which fills only rows inserted from then on.
2. In autocommit, one short transaction per statement, so logins and
   refreshes go on: the CHECKs are validated (SHARE UPDATE EXCLUSIVE);
   existing rows get `auth_time` in batches of `_BATCH` rows along the
   primary key, each the first `created_at` of its family (the login; a
   rotated row's own `created_at` is its rotation); then `auth_time` becomes
   NOT NULL through a validated `CHECK (auth_time IS NOT NULL)`, so `SET NOT
   NULL` skips the table scan and holds its ACCESS EXCLUSIVE lock only
   briefly. The connection's `lock_timeout` (5 s, `alembic/env.py`) bounds
   every wait. Expected: well under a second per batch; a few seconds per
   million `sessions` rows in total.

The steps after the first commit are idempotent and step 1 uses `IF NOT
EXISTS`, so a run that stops halfway (a lock timeout) succeeds when run
again. Rows that code of the previous release rotates while this release
rolls out get `now()` instead of the family's login; they are `user`
sessions, to which no step-up applies.

The downgrade first ends what the old schema cannot tell apart, under
ACCESS EXCLUSIVE on both tables (a scan of each, so it is slower than the
upgrade): it deletes the admin login challenges and revokes the live admin
sessions, which would otherwise turn into public ones; then it drops the
three columns with their CHECKs.

Revision ID: f443be92b8a4
Revises: 9d8a2544c68c
Create Date: 2026-12-19 14:14:36.765847+00:00
"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f443be92b8a4"
down_revision: str | Sequence[str] | None = "9d8a2544c68c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Used through op.f(): the final names, which the naming convention would
# otherwise prefix a second time.
_CHALLENGES_CHECK = "ck_login_challenges_sessionaudience"
_SESSIONS_CHECK = "ck_sessions_sessionaudience"
# Exists only while this revision runs.
_AUTH_TIME_CHECK = "ck_sessions_auth_time_not_null"
_AUDIENCE_VALUES = "audience IN ('user', 'admin')"
_BATCH = 2000


def _audience_column() -> sa.Column:
    return sa.Column(
        "audience", sa.String(length=16), server_default="user", nullable=False
    )


def _backfill_auth_time() -> None:
    """Give every existing session its family's first `created_at`, in batches."""
    bind = op.get_bind()
    after = uuid.UUID(int=0)
    while True:
        ids = (
            bind.execute(
                sa.text(
                    "SELECT id FROM sessions WHERE auth_time IS NULL AND id > :after "
                    "ORDER BY id LIMIT :limit"
                ),
                {"after": after, "limit": _BATCH},
            )
            .scalars()
            .all()
        )
        if not ids:
            return
        bind.execute(
            sa.text(
                "UPDATE sessions AS s SET auth_time = ("
                "SELECT min(f.created_at) FROM sessions AS f "
                "WHERE f.family_id = s.family_id"
                ") WHERE s.id = ANY(:ids) AND s.auth_time IS NULL"
            ),
            {"ids": list(ids)},
        )
        after = ids[-1]


def upgrade() -> None:
    """Add the audience columns and `sessions.auth_time`."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE login_challenges, sessions IN ACCESS EXCLUSIVE MODE")
    op.add_column("login_challenges", _audience_column(), if_not_exists=True)
    op.execute(
        f"ALTER TABLE login_challenges DROP CONSTRAINT IF EXISTS {_CHALLENGES_CHECK}"
    )
    op.create_check_constraint(
        op.f(_CHALLENGES_CHECK),
        "login_challenges",
        _AUDIENCE_VALUES,
        postgresql_not_valid=True,
    )
    op.add_column("sessions", _audience_column(), if_not_exists=True)
    op.execute(f"ALTER TABLE sessions DROP CONSTRAINT IF EXISTS {_SESSIONS_CHECK}")
    op.create_check_constraint(
        op.f(_SESSIONS_CHECK),
        "sessions",
        _AUDIENCE_VALUES,
        postgresql_not_valid=True,
    )
    # Without a default first, so the existing rows stay NULL for the backfill
    # instead of all getting the time of this migration.
    op.add_column(
        "sessions",
        sa.Column("auth_time", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.alter_column("sessions", "auth_time", server_default=sa.text("now()"))

    with op.get_context().autocommit_block():
        op.execute(
            f"ALTER TABLE login_challenges VALIDATE CONSTRAINT {_CHALLENGES_CHECK}"
        )
        op.execute(f"ALTER TABLE sessions VALIDATE CONSTRAINT {_SESSIONS_CHECK}")
        _backfill_auth_time()
        # Added only now: a NOT VALID CHECK still applies to every UPDATE, so
        # earlier it would have failed the rotation of an unfilled row.
        op.execute(f"ALTER TABLE sessions DROP CONSTRAINT IF EXISTS {_AUTH_TIME_CHECK}")
        op.execute(
            f"ALTER TABLE sessions ADD CONSTRAINT {_AUTH_TIME_CHECK} "
            "CHECK (auth_time IS NOT NULL) NOT VALID"
        )
        op.execute(f"ALTER TABLE sessions VALIDATE CONSTRAINT {_AUTH_TIME_CHECK}")
        # The validated CHECK proves the column has no NULL: no table scan.
        op.execute("ALTER TABLE sessions ALTER COLUMN auth_time SET NOT NULL")
        op.execute(f"ALTER TABLE sessions DROP CONSTRAINT {_AUTH_TIME_CHECK}")


def downgrade() -> None:
    """End admin challenges and sessions, then drop the three columns."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE login_challenges, sessions IN ACCESS EXCLUSIVE MODE")
    op.execute("DELETE FROM login_challenges WHERE audience = 'admin'")
    op.execute(
        "UPDATE sessions SET is_revoked = true, "
        "revoke_reason = 'admin_sessions_removed', revoked_at = now() "
        "WHERE audience = 'admin' AND is_revoked = false"
    )
    op.drop_column("login_challenges", "audience")
    op.drop_column("sessions", "auth_time")
    op.drop_column("sessions", "audience")
