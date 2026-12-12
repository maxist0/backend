"""Read-only sqladmin view of the platform role assignments.

Grants and revocations go through the service, which writes the audit
events; the view only shows the table, the history included.
"""

from typing import ClassVar

from sqladmin import ModelView

from app.core import PlatformRoleAssignment


class PlatformRoleAssignmentAdmin(ModelView, model=PlatformRoleAssignment):
    """Platform role assignments with their history columns, read-only."""

    name = "Platform Role"
    name_plural = "Platform Roles"
    icon = "fa-solid fa-user-shield"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        PlatformRoleAssignment.id,
        PlatformRoleAssignment.user_id,
        PlatformRoleAssignment.role,
        PlatformRoleAssignment.valid,
        PlatformRoleAssignment.granted_by,
        PlatformRoleAssignment.revoked_at,
        PlatformRoleAssignment.revoked_by,
        PlatformRoleAssignment.created_at,
    ]
    column_searchable_list: ClassVar = [PlatformRoleAssignment.role]
    column_sortable_list: ClassVar = [PlatformRoleAssignment.created_at]
    column_default_sort = (PlatformRoleAssignment.created_at, True)
    page_size = 50


VIEWS = (PlatformRoleAssignmentAdmin,)
