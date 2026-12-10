"""Idempotency keys: a retried request with the same key is answered, not repeated.

Importing the package registers the `idempotency_keys` model and the cleanup
task. Design: ADR 0014; contract: documentation/api.md#idempotency-keys.
"""

from app.core.idempotency.cleanup import (
    CLEANUP_BATCH_SIZE,
    CLEANUP_CAPPED,
    CLEANUP_MAX_BATCHES,
    delete_expired_keys,
    idempotency_cleanup_task,
)
from app.core.idempotency.errors import (
    IdempotencyKeyInUseError,
    IdempotencyKeyInvalidError,
    IdempotencyKeyReusedError,
    IdempotencyOutcomeUnknownError,
    IdempotentReplayError,
)
from app.core.idempotency.guard import (
    IDEMPOTENCY_KEY_HEADER,
    REPLAYED_HEADER,
    REQUESTS,
    RecordedResponse,
    idempotent,
    is_storable_status,
    parse_key,
    replayed_headers,
    request_fingerprint,
    sets_cookie,
)
from app.core.idempotency.models import IdempotencyKey
from app.core.idempotency.openapi import (
    document_idempotent_routes,
    marks_idempotent,
    merge_error_responses,
    register_idempotency,
)

__all__ = [
    "CLEANUP_BATCH_SIZE",
    "CLEANUP_CAPPED",
    "CLEANUP_MAX_BATCHES",
    "IDEMPOTENCY_KEY_HEADER",
    "REPLAYED_HEADER",
    "REQUESTS",
    "IdempotencyKey",
    "IdempotencyKeyInUseError",
    "IdempotencyKeyInvalidError",
    "IdempotencyKeyReusedError",
    "IdempotencyOutcomeUnknownError",
    "IdempotentReplayError",
    "RecordedResponse",
    "delete_expired_keys",
    "document_idempotent_routes",
    "idempotency_cleanup_task",
    "idempotent",
    "is_storable_status",
    "marks_idempotent",
    "merge_error_responses",
    "parse_key",
    "register_idempotency",
    "replayed_headers",
    "request_fingerprint",
    "sets_cookie",
]
