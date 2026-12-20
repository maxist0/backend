"""Error codes of the audit module."""

from app.core import NotFound


class AuditEventNotFoundError(NotFound):
    """No audit event has this id (or its day was pruned)."""

    code = "audit_event_not_found"
    detail = "Audit event not found"


class ClientDataNotFoundError(NotFound):
    """The event has no client data: none was stored, or it aged out."""

    code = "audit_client_data_not_found"
    detail = "No client data is stored for this event"
