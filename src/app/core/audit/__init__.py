"""The tamper-evident audit trail: events written by requests, chained by the sealer.

Importing the package registers the audit models and the retention task.
Design: ADR 0025, documentation/audit.md.
"""

from app.core.audit.chain import (
    GENESIS_HASH,
    ChainProblem,
    SealReport,
    SealRound,
    forget_audit_subject,
    oldest_unsealed_age,
    prune_chains,
    purge_pii,
    seal_pending,
    seal_round,
    verify_chains,
)
from app.core.audit.cleanup import audit_retention_task
from app.core.audit.models import (
    ActorType,
    AuditCheckpoint,
    AuditEvent,
    AuditEventPii,
    AuditSubject,
    AuditValue,
)
from app.core.audit.write import USER_TARGET, audit_pseudonym, record_audit

__all__ = [
    "GENESIS_HASH",
    "USER_TARGET",
    "ActorType",
    "AuditCheckpoint",
    "AuditEvent",
    "AuditEventPii",
    "AuditSubject",
    "AuditValue",
    "ChainProblem",
    "SealReport",
    "SealRound",
    "audit_pseudonym",
    "audit_retention_task",
    "forget_audit_subject",
    "oldest_unsealed_age",
    "prune_chains",
    "purge_pii",
    "record_audit",
    "seal_pending",
    "seal_round",
    "verify_chains",
]
