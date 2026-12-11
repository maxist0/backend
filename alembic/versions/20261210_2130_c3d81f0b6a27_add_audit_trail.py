"""add the tamper-evident audit trail, drop auth_audit_log

The core tables of the audit trail (ADR 0025, documentation/audit.md):

* `audit_events`: one row per event, pseudonymised; the sealer fills the
  chain columns `chain`, `seq`, `prev_hash`, `row_hash` and `sealed_at` once.
* `audit_subjects`: pseudonym -> user id, deleted with the account.
* `audit_event_pii`: client address and user agent, outside the hash.
* `audit_checkpoints`: the head of every closed chain (one UTC day).

The SQL functions do what `app_rw` may not do itself:

* `audit_row_hash(prev, event)`: SHA-256 over the previous hash and the
  canonical row (format `v1`, timestamps as explicit UTC text).
* `audit_seal_at(limit, day)`: closes the days before `day` with a
  checkpoint and chains up to `limit` unsealed rows into the chain of `day`;
  one sealer at a time (`pg_try_advisory_xact_lock`). Owner only: tests
  call it with a past day.
* `audit_seal(limit)`: `audit_seal_at` for the current UTC day; the sealer's
  entry point.
* `audit_verify(first, last)`: recomputes the chains and lists every problem.
* `audit_prune(keep_days)`: deletes closed chains; refuses fewer than 365 days.
* `audit_purge_pii(keep_days)`: deletes old client data.
* `audit_forget_subject(user_id)`: deletes the pseudonym and the client data
  of the events the user caused.

`app_rw` may insert events only into the columns a request sets, never the
chain columns, and may not update or delete any audit row; the definer
functions run as the owner. `EXECUTE` is revoked from `PUBLIC`.

`auth_audit_log` is dropped with its rows, and `users.lock_notice_sent_at`
replaces the audit rows that throttled the account-locked mail: no database
outside development exists yet (roadmap section 4). The downgrade restores an
empty `auth_audit_log`.

Revision ID: c3d81f0b6a27
Revises: a88f0eec0caa
Create Date: 2026-12-10 21:30:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c3d81f0b6a27"
down_revision: str | Sequence[str] | None = "a88f0eec0caa"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Columns a request sets; `occurred_at` and the chain columns are not among them.
_INSERT_COLUMNS = (
    "id, actor_type, actor_pseudonym, org_id, event_type, target_type, "
    "target_ref, request_id, details"
)
_FUNCTIONS = (
    "audit_row_hash(text, audit_events)",
    "audit_seal_at(integer, date)",
    "audit_seal(integer)",
    "audit_verify(date, date)",
    "audit_prune(integer)",
    "audit_purge_pii(integer)",
    "audit_forget_subject(uuid)",
)

_ROW_HASH = """
CREATE FUNCTION audit_row_hash(p_prev text, p_event audit_events)
RETURNS text
LANGUAGE sql STABLE
SET search_path = pg_catalog, public
SET timezone = 'UTC'
AS $$
  SELECT encode(sha256(convert_to(
    p_prev || '|v1|' || to_char(p_event.chain, 'YYYY-MM-DD') || '|'
    || p_event.seq::text || '|'
    || jsonb_build_object(
      'id', p_event.id,
      'occurred_at', to_char(p_event.occurred_at AT TIME ZONE 'UTC',
                             'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
      'actor_type', p_event.actor_type,
      'actor_pseudonym', p_event.actor_pseudonym,
      'org_id', p_event.org_id,
      'event_type', p_event.event_type,
      'target_type', p_event.target_type,
      'target_ref', p_event.target_ref,
      'request_id', p_event.request_id,
      'details', p_event.details
    )::text,
    'UTF8')), 'hex')
$$
"""

_SEAL_AT = """
CREATE FUNCTION audit_seal_at(p_limit integer, p_today date)
RETURNS TABLE (
  sealed_count integer,
  open_chain date,
  open_seq bigint,
  open_head text,
  closed_chains date[]
)
LANGUAGE plpgsql
SET search_path = pg_catalog, public
SET timezone = 'UTC'
AS $$
DECLARE
  v_today date := p_today;
  v_day date;
  v_prev text;
  v_seq bigint;
  v_hash text;
  v_closed date[] := '{}';
  v_count integer := 0;
  r audit_events;
BEGIN
  -- The key is any fixed bigint; this one spells "auditsea" in ASCII.
  IF NOT pg_try_advisory_xact_lock(x'6175646974736561'::bigint) THEN
    RETURN QUERY SELECT 0, NULL::date, NULL::bigint, NULL::text, v_closed;
    RETURN;
  END IF;

  -- Close every past day without a checkpoint, a day without events too:
  -- its checkpoint carries the previous head, so the link stays unbroken.
  SELECT c.chain + 1, c.head_hash INTO v_day, v_prev
    FROM audit_checkpoints c ORDER BY c.chain DESC LIMIT 1;
  IF NOT FOUND THEN
    SELECT min(e.chain) INTO v_day FROM audit_events e WHERE e.chain IS NOT NULL;
    v_prev := repeat('0', 64);
  END IF;
  WHILE v_day IS NOT NULL AND v_day < v_today LOOP
    SELECT e.seq, e.row_hash INTO v_seq, v_hash
      FROM audit_events e WHERE e.chain = v_day ORDER BY e.seq DESC LIMIT 1;
    IF FOUND THEN
      v_prev := v_hash;
    ELSE
      v_seq := 0;
    END IF;
    INSERT INTO audit_checkpoints (chain, last_seq, head_hash)
      VALUES (v_day, v_seq, v_prev);
    v_closed := v_closed || v_day;
    v_day := v_day + 1;
  END LOOP;

  -- Continue today's chain, or start it from the last checkpoint's head.
  SELECT e.seq, e.row_hash INTO v_seq, v_hash
    FROM audit_events e WHERE e.chain = v_today ORDER BY e.seq DESC LIMIT 1;
  IF FOUND THEN
    v_prev := v_hash;
  ELSE
    v_seq := 0;
    SELECT c.head_hash INTO v_prev
      FROM audit_checkpoints c ORDER BY c.chain DESC LIMIT 1;
    v_prev := coalesce(v_prev, repeat('0', 64));
  END IF;

  FOR r IN
    SELECT * FROM audit_events e WHERE e.seq IS NULL
    ORDER BY e.id LIMIT p_limit FOR UPDATE
  LOOP
    v_seq := v_seq + 1;
    r.chain := v_today;
    r.seq := v_seq;
    v_hash := audit_row_hash(v_prev, r);
    UPDATE audit_events
       SET chain = v_today, seq = v_seq, prev_hash = v_prev,
           row_hash = v_hash, sealed_at = now()
     WHERE id = r.id;
    v_prev := v_hash;
    v_count := v_count + 1;
  END LOOP;

  IF v_seq = 0 THEN
    RETURN QUERY SELECT v_count, NULL::date, NULL::bigint, NULL::text, v_closed;
  ELSE
    RETURN QUERY SELECT v_count, v_today, v_seq, v_prev, v_closed;
  END IF;
END
$$
"""

_SEAL = """
CREATE FUNCTION audit_seal(p_limit integer)
RETURNS TABLE (
  sealed_count integer,
  open_chain date,
  open_seq bigint,
  open_head text,
  closed_chains date[]
)
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET timezone = 'UTC'
AS $$
  SELECT * FROM audit_seal_at(p_limit, (now() AT TIME ZONE 'UTC')::date)
$$
"""

_VERIFY = """
CREATE FUNCTION audit_verify(p_first date, p_last date)
RETURNS TABLE (bad_chain date, bad_seq bigint, problem text)
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, public
SET timezone = 'UTC'
AS $$
DECLARE
  v_day date := p_first;
  v_prev text;
  v_expect bigint;
  v_last_closed date;
  v_cp audit_checkpoints;
  r audit_events;
BEGIN
  SELECT max(c.chain) INTO v_last_closed FROM audit_checkpoints c;
  SELECT c.head_hash INTO v_prev
    FROM audit_checkpoints c WHERE c.chain < p_first ORDER BY c.chain DESC LIMIT 1;
  v_prev := coalesce(v_prev, repeat('0', 64));

  WHILE v_day <= p_last LOOP
    v_expect := 1;
    FOR r IN SELECT * FROM audit_events e WHERE e.chain = v_day ORDER BY e.seq LOOP
      IF r.seq <> v_expect THEN
        RETURN QUERY SELECT v_day, v_expect, 'missing_rows'::text;
      END IF;
      IF r.prev_hash <> v_prev THEN
        RETURN QUERY SELECT v_day, r.seq, 'prev_hash_mismatch'::text;
      END IF;
      IF audit_row_hash(r.prev_hash, r) <> r.row_hash THEN
        RETURN QUERY SELECT v_day, r.seq, 'hash_mismatch'::text;
      END IF;
      v_prev := r.row_hash;
      v_expect := r.seq + 1;
    END LOOP;

    SELECT * INTO v_cp FROM audit_checkpoints c WHERE c.chain = v_day;
    IF FOUND THEN
      IF v_cp.last_seq <> v_expect - 1 OR v_cp.head_hash <> v_prev THEN
        RETURN QUERY SELECT v_day, v_cp.last_seq, 'checkpoint_mismatch'::text;
      END IF;
      -- Go on from the checkpoint, so one break is reported once.
      v_prev := v_cp.head_hash;
    ELSIF v_day < v_last_closed THEN
      RETURN QUERY SELECT v_day, NULL::bigint, 'checkpoint_missing'::text;
    END IF;
    v_day := v_day + 1;
  END LOOP;
END
$$
"""

_PRUNE = """
CREATE FUNCTION audit_prune(p_keep_days integer)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
SET timezone = 'UTC'
AS $$
DECLARE
  v_deleted bigint;
BEGIN
  -- The floor; only a new revision of this function can lower it.
  IF p_keep_days IS NULL OR p_keep_days < 365 THEN
    RAISE EXCEPTION USING MESSAGE =
      'audit retention must be at least 365 days, got '
      || coalesce(p_keep_days::text, 'NULL');
  END IF;
  -- Closed chains only; client data goes with them (ON DELETE CASCADE).
  DELETE FROM audit_events e
   WHERE e.chain < (now() AT TIME ZONE 'UTC')::date - p_keep_days
     AND EXISTS (SELECT 1 FROM audit_checkpoints c WHERE c.chain = e.chain);
  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN v_deleted;
END
$$
"""

_PURGE_PII = """
CREATE FUNCTION audit_purge_pii(p_keep_days integer)
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  v_deleted bigint;
BEGIN
  IF p_keep_days IS NULL OR p_keep_days < 1 THEN
    RAISE EXCEPTION USING MESSAGE =
      'audit client data retention must be at least 1 day, got '
      || coalesce(p_keep_days::text, 'NULL');
  END IF;
  DELETE FROM audit_event_pii p
   USING audit_events e
   WHERE e.id = p.event_id
     AND e.occurred_at < now() - make_interval(days => p_keep_days);
  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN v_deleted;
END
$$
"""

_FORGET = """
CREATE FUNCTION audit_forget_subject(p_user_id uuid)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  v_pseudonym uuid;
BEGIN
  SELECT s.pseudonym INTO v_pseudonym
    FROM audit_subjects s WHERE s.user_id = p_user_id;
  IF NOT FOUND THEN
    RETURN false;
  END IF;
  -- The client data of events the user caused; that of events about the
  -- user (a stranger's failed login) is the stranger's and ages out.
  DELETE FROM audit_event_pii p
   USING audit_events e
   WHERE e.id = p.event_id AND e.actor_pseudonym = v_pseudonym;
  DELETE FROM audit_subjects s WHERE s.pseudonym = v_pseudonym;
  RETURN true;
END
$$
"""


def upgrade() -> None:
    """Create the audit tables and functions; drop `auth_audit_log`."""
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_pseudonym", sa.Uuid(), nullable=True),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=True),
        sa.Column("target_ref", sa.String(length=64), nullable=True),
        sa.Column("request_id", sa.String(length=128), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("chain", sa.Date(), nullable=True),
        sa.Column("seq", sa.BigInteger(), nullable=True),
        sa.Column("prev_hash", sa.String(length=64), nullable=True),
        sa.Column("row_hash", sa.String(length=64), nullable=True),
        sa.Column("sealed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "actor_type IN ('user', 'admin', 'system', 'anonymous', 'api_key')",
            name=op.f("ck_audit_events_actortype"),
        ),
        sa.CheckConstraint(
            "(chain IS NULL) = (seq IS NULL) "
            "AND (seq IS NULL) = (prev_hash IS NULL) "
            "AND (prev_hash IS NULL) = (row_hash IS NULL) "
            "AND (row_hash IS NULL) = (sealed_at IS NULL)",
            name=op.f("ck_audit_events_sealed_together"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
        sa.UniqueConstraint("chain", "seq", name="uq_audit_events_chain_seq"),
    )
    op.create_index(
        "ix_audit_events_unsealed",
        "audit_events",
        ["id"],
        unique=False,
        postgresql_where=sa.text("seq IS NULL"),
    )
    op.create_index(
        "ix_audit_events_occurred_at", "audit_events", ["occurred_at"], unique=False
    )
    op.create_index(
        "ix_audit_events_event_type", "audit_events", ["event_type"], unique=False
    )
    op.create_index(
        "ix_audit_events_actor_pseudonym",
        "audit_events",
        ["actor_pseudonym"],
        unique=False,
    )
    op.create_index(
        "ix_audit_events_target",
        "audit_events",
        ["target_type", "target_ref"],
        unique=False,
    )
    op.create_table(
        "audit_subjects",
        sa.Column("pseudonym", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("pseudonym", name=op.f("pk_audit_subjects")),
        sa.UniqueConstraint("user_id", name=op.f("uq_audit_subjects_user_id")),
    )
    op.create_table(
        "audit_event_pii",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["audit_events.id"],
            name=op.f("fk_audit_event_pii_event_id_audit_events"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_audit_event_pii")),
    )
    op.create_table(
        "audit_checkpoints",
        sa.Column("chain", sa.Date(), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), nullable=False),
        sa.Column("head_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "closed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("chain", name=op.f("pk_audit_checkpoints")),
    )

    for function in (
        _ROW_HASH,
        _SEAL_AT,
        _SEAL,
        _VERIFY,
        _PRUNE,
        _PURGE_PII,
        _FORGET,
    ):
        op.execute(function)
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(_FUNCTIONS)} FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION audit_seal(integer), audit_prune(integer), "
        "audit_purge_pii(integer), audit_forget_subject(uuid) TO app_rw"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION audit_row_hash(text, audit_events), "
        "audit_verify(date, date) TO app_rw, app_ro"
    )

    # The default privileges of `grant_app_roles` gave `app_rw` full DML.
    op.execute("REVOKE INSERT, UPDATE, DELETE ON audit_events FROM app_rw")
    op.execute(f"GRANT INSERT ({_INSERT_COLUMNS}) ON audit_events TO app_rw")
    op.execute("REVOKE UPDATE, DELETE ON audit_subjects, audit_event_pii FROM app_rw")
    op.execute("REVOKE INSERT, UPDATE, DELETE ON audit_checkpoints FROM app_rw")

    op.add_column(
        "users",
        sa.Column("lock_notice_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_index("ix_audit_log_user_id", table_name="auth_audit_log")
    op.drop_index("ix_audit_log_event_type", table_name="auth_audit_log")
    op.drop_index("ix_audit_log_created_at", table_name="auth_audit_log")
    op.drop_table("auth_audit_log")


def downgrade() -> None:
    """Restore an empty `auth_audit_log`; drop the audit tables and functions."""
    op.create_table(
        "auth_audit_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ("
            "'register', 'login_success', 'login_failed', 'account_locked', "
            "'account_unlocked', 'email_verification_sent', 'email_verified', "
            "'email_changed', 'password_changed', 'password_reset_requested', "
            "'password_reset_completed', 'session_revoked', "
            "'account_deactivated', 'account_reactivated', "
            "'password_change_forced', 'account_locked_notice_sent', "
            "'refresh_reuse_tolerated')",
            name=op.f("ck_auth_audit_log_auditeventtype"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_auth_audit_log_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_auth_audit_log")),
    )
    op.create_index(
        "ix_audit_log_created_at", "auth_audit_log", ["created_at"], unique=False
    )
    op.create_index(
        "ix_audit_log_event_type", "auth_audit_log", ["event_type"], unique=False
    )
    op.create_index("ix_audit_log_user_id", "auth_audit_log", ["user_id"], unique=False)
    op.drop_column("users", "lock_notice_sent_at")

    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
    op.drop_table("audit_checkpoints")
    op.drop_table("audit_event_pii")
    op.drop_table("audit_subjects")
    op.drop_index("ix_audit_events_target", table_name="audit_events")
    op.drop_index("ix_audit_events_actor_pseudonym", table_name="audit_events")
    op.drop_index("ix_audit_events_event_type", table_name="audit_events")
    op.drop_index("ix_audit_events_occurred_at", table_name="audit_events")
    op.drop_index(
        "ix_audit_events_unsealed",
        table_name="audit_events",
        postgresql_where=sa.text("seq IS NULL"),
    )
    op.drop_table("audit_events")
