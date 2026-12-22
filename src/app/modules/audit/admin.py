"""Read-only sqladmin views of the core audit tables."""

from typing import ClassVar

from sqladmin import ModelView

from app.core import AuditEvent, AuditEventPii, AuditSubject


class AuditEventAdmin(ModelView, model=AuditEvent):
    """Audit events with their chain columns, read-only."""

    name = "Audit Event"
    name_plural = "Audit Events"
    icon = "fa-solid fa-clipboard-list"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        AuditEvent.id,
        AuditEvent.occurred_at,
        AuditEvent.event_type,
        AuditEvent.actor_type,
        AuditEvent.actor_pseudonym,
        AuditEvent.target_type,
        AuditEvent.target_ref,
        AuditEvent.details,
        AuditEvent.chain,
        AuditEvent.seq,
    ]
    column_searchable_list: ClassVar = [
        AuditEvent.event_type,
        AuditEvent.actor_pseudonym,
        AuditEvent.target_ref,
        AuditEvent.request_id,
    ]
    column_sortable_list: ClassVar = [AuditEvent.occurred_at, AuditEvent.event_type]
    column_default_sort = (AuditEvent.occurred_at, True)
    page_size = 50
    page_size_options: ClassVar = [25, 50, 100, 200]


class AuditSubjectAdmin(ModelView, model=AuditSubject):
    """Pseudonym to user id, to find a user's events; read-only."""

    name = "Audit Subject"
    name_plural = "Audit Subjects"
    icon = "fa-solid fa-user-secret"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        AuditSubject.pseudonym,
        AuditSubject.user_id,
        AuditSubject.created_at,
    ]
    column_searchable_list: ClassVar = [AuditSubject.pseudonym, AuditSubject.user_id]
    column_default_sort = (AuditSubject.created_at, True)
    page_size = 50
    page_size_options: ClassVar = [25, 50, 100, 200]


class AuditEventPiiAdmin(ModelView, model=AuditEventPii):
    """Client address, user agent, reason text per event (kept 90 days); read-only."""

    name = "Audit Client Data"
    name_plural = "Audit Client Data"
    icon = "fa-solid fa-network-wired"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        AuditEventPii.event_id,
        AuditEventPii.ip_address,
        AuditEventPii.user_agent,
        AuditEventPii.reason,
    ]
    column_searchable_list: ClassVar = [
        AuditEventPii.event_id,
        AuditEventPii.ip_address,
    ]
    page_size = 50
    page_size_options: ClassVar = [25, 50, 100, 200]


VIEWS: tuple[type[ModelView], ...] = (
    AuditEventAdmin,
    AuditSubjectAdmin,
    AuditEventPiiAdmin,
)
