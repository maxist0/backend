"""Read-only sqladmin views of organizations and memberships.

The role tables are isolated by row-level security; the admin session is
not bound to an organization, so they get no view here.
"""

from typing import ClassVar

from sqladmin import ModelView

from app.modules.organizations.models import Membership, Organization


class OrganizationAdmin(ModelView, model=Organization):
    """Organizations, read-only."""

    name = "Organization"
    name_plural = "Organizations"
    icon = "fa-solid fa-building"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        Organization.id,
        Organization.name,
        Organization.created_by,
        Organization.created_at,
    ]
    column_searchable_list: ClassVar = [Organization.name]
    column_sortable_list: ClassVar = [Organization.created_at, Organization.name]
    column_default_sort = (Organization.created_at, True)
    page_size = 50


class MembershipAdmin(ModelView, model=Membership):
    """Memberships with their history columns, read-only."""

    name = "Membership"
    name_plural = "Memberships"
    icon = "fa-solid fa-people-group"

    can_create = False
    can_edit = False
    can_delete = False

    column_list: ClassVar = [
        Membership.id,
        Membership.org_id,
        Membership.user_id,
        Membership.valid,
        Membership.ended_at,
        Membership.created_at,
    ]
    column_sortable_list: ClassVar = [Membership.created_at]
    column_default_sort = (Membership.created_at, True)
    page_size = 50


VIEWS = (OrganizationAdmin, MembershipAdmin)
