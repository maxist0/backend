"""The tamper-evident audit trail: events written by requests, chained by the sealer.

Importing the package registers the audit models and the retention task.
Design: ADR 0025, documentation/audit.md.
"""

from app.core.audit.chain import (
    GENESIS_HASH,
    ChainProblem,
    SealReport,
    SealRound,
    chain_verified_details,
    forget_audit_subject,
    oldest_unsealed_age,
    prune_chains,
    purge_pii,
    record_chain_verified,
    seal_pending,
    seal_round,
    verify_chains,
)
from app.core.audit.cleanup import audit_retention_task
from app.core.audit.models import (
    AUDIT_REASON_MAX_LENGTH,
    CORE_EVENT_PREFIX,
    ActorType,
    AuditCheckpoint,
    AuditEvent,
    AuditEventPii,
    AuditSubject,
    AuditValue,
    CoreAuditEvent,
    ReasonCategory,
)
from app.core.audit.write import (
    REASON_CATEGORY_KEY,
    SYSTEM_ACTOR,
    USER_TARGET,
    Actor,
    AuditReason,
    audit_pseudonym,
    find_audit_pseudonym,
    record_audit,
)

__all__ = [
    "AUDIT_REASON_MAX_LENGTH",
    "CORE_EVENT_PREFIX",
    "GENESIS_HASH",
    "REASON_CATEGORY_KEY",
    "SYSTEM_ACTOR",
    "USER_TARGET",
    "Actor",
    "ActorType",
    "AuditCheckpoint",
    "AuditEvent",
    "AuditEventPii",
    "AuditReason",
    "AuditSubject",
    "AuditValue",
    "ChainProblem",
    "CoreAuditEvent",
    "ReasonCategory",
    "SealReport",
    "SealRound",
    "audit_pseudonym",
    "audit_retention_task",
    "chain_verified_details",
    "find_audit_pseudonym",
    "forget_audit_subject",
    "oldest_unsealed_age",
    "prune_chains",
    "purge_pii",
    "record_audit",
    "record_chain_verified",
    "seal_pending",
    "seal_round",
    "verify_chains",
]
