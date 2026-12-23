"""`build_registry`: entity kinds, audit references and failure types (ADR 0034)."""

import re
from collections.abc import Mapping, Sequence
from enum import StrEnum

import pytest
from fastapi import APIRouter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import (
    AuditRef,
    EntityKind,
    EntityLabel,
    Module,
    Permission,
)
from app.core.registry import RegistryError, build_registry
from app.modules import MODULES

READ = "notes:note.read"


class NoteEvents(StrEnum):
    CREATED = "note_created"
    FAILED = "note_failed"


class OtherEvents(StrEnum):
    FAILED = "note_failed"


async def _labels(db: AsyncSession, ids: Sequence[str]) -> Mapping[str, EntityLabel]:  # noqa: ARG001 - the resolver signature
    """A resolver for the declarations; never called here."""
    return {}


def _module(name: str = "notes", **declarations: object) -> Module:
    declarations.setdefault(
        "permissions",
        (Permission(name=READ, scope="platform", description="probe"),),
    )
    return Module(name=name, router=APIRouter(), **declarations)  # ty: ignore[invalid-argument-type]  # test helper: each test passes the fields it checks


def _kind(name: str = "notes.note", **fields: object) -> EntityKind:
    fields.setdefault("read_permission", READ)
    return EntityKind(name=name, **fields)  # ty: ignore[invalid-argument-type]  # test helper: each test passes the fields it checks


class TestCollection:
    def test_kinds_refs_and_failures_are_collected(self) -> None:
        kind = _kind(resolve=_labels, audit_columns=("target",))
        registry = build_registry(
            [
                _module(
                    entities=(kind,),
                    audit_events=NoteEvents,
                    audit_failures=(NoteEvents.FAILED,),
                    audit_refs=(
                        AuditRef(key="note_id", kind="notes.note"),
                        AuditRef(key="note_id", kind="notes.note", event_module="core"),
                    ),
                )
            ]
        )

        assert registry.entities == {"notes.note": kind}
        assert registry.audit_columns == {"target": kind}
        assert registry.audit_failure_types == {"notes.note_failed"}
        assert registry.audit_refs == {
            ("notes", "note_id"): AuditRef("note_id", "notes.note", "notes"),
            ("core", "note_id"): AuditRef("note_id", "notes.note", "core"),
        }

    def test_a_reference_may_name_a_kind_of_an_earlier_module(self) -> None:
        notes = _module(entities=(_kind(),))
        tags = _module(
            "tags",
            permissions=(),
            audit_refs=(AuditRef(key="note_id", kind="notes.note"),),
        )

        registry = build_registry([notes, tags])

        assert registry.audit_refs[("tags", "note_id")].kind == "notes.note"


class TestBuiltInModules:
    def test_the_audit_columns_point_at_users_and_organizations(self) -> None:
        registry = build_registry(MODULES)

        assert {
            column: kind.name for column, kind in registry.audit_columns.items()
        } == {
            "actor": "users.user",
            "target": "users.user",
            "org": "organizations.organization",
        }

    def test_assignment_id_means_different_kinds_by_event_module(self) -> None:
        """The core's platform role events and the organizations' role events."""
        refs = build_registry(MODULES).audit_refs

        assert refs[("core", "assignment_id")].kind == (
            "permissions.platform_role_assignment"
        )
        assert refs[("organizations", "assignment_id")].kind == (
            "organizations.role_assignment"
        )
        assert refs[("auth", "session_id")].kind == "users.session"
        assert refs[("users", "family_id")].kind == "users.session_family"

    def test_the_failed_logins_are_failures(self) -> None:
        assert build_registry(MODULES).audit_failure_types == {
            "users.login_failed",
            "auth.admin_login_failed",
        }

    def test_every_kind_with_a_label_is_gated_by_a_platform_permission(
        self,
    ) -> None:
        registry = build_registry(MODULES)

        labelled = {
            name: kind.read_permission
            for name, kind in registry.entities.items()
            if kind.resolve is not None
        }

        assert labelled == {
            "users.user": "users:user.read",
            "organizations.organization": "organizations:organization.read",
            "permissions.platform_role_assignment": "permissions:platform_role.read",
            "jobs.dead_letter": "jobs:job.read",
            "jobs.task": "jobs:job.read",
            "jobs.dispatch": "jobs:job.read",
        }


class TestRefusals:
    def test_a_kind_without_its_module_prefix(self) -> None:
        with pytest.raises(RegistryError, match=re.escape("must start with 'notes.'")):
            build_registry([_module(entities=(_kind("other.note"),))])

    def test_a_kind_named_twice(self) -> None:
        with pytest.raises(
            RegistryError, match=re.escape("'notes.note' is declared twice")
        ):
            build_registry([_module(entities=(_kind(), _kind()))])

    def test_an_undeclared_read_permission(self) -> None:
        with pytest.raises(RegistryError, match="needs a declared platform permission"):
            build_registry(
                [_module(entities=(_kind(read_permission="notes:note.write"),))]
            )

    def test_a_read_permission_of_the_organization_scope(self) -> None:
        org_read = Permission(
            name="notes:note.read", scope="organization", description="probe"
        )

        with pytest.raises(RegistryError, match="needs a declared platform permission"):
            build_registry([_module(permissions=(org_read,), entities=(_kind(),))])

    def test_an_unknown_audit_column(self) -> None:
        kind = _kind(audit_columns=("request_id",))

        with pytest.raises(RegistryError, match="unknown audit column 'request_id'"):
            build_registry([_module(entities=(kind,))])

    def test_an_audit_column_claimed_by_two_kinds(self) -> None:
        first = _kind(audit_columns=("org",))
        second = _kind("notes.folder", audit_columns=("org",))

        with pytest.raises(RegistryError, match="audit column 'org' is claimed"):
            build_registry([_module(entities=(first, second))])

    def test_a_reference_to_an_undeclared_kind(self) -> None:
        ref = AuditRef(key="note_id", kind="notes.note")

        with pytest.raises(
            RegistryError, match=re.escape("undeclared entity kind 'notes.note'")
        ):
            build_registry([_module(audit_refs=(ref,))])

    def test_a_reference_for_the_events_of_an_unknown_module(self) -> None:
        ref = AuditRef(key="note_id", kind="notes.note", event_module="todos")

        with pytest.raises(RegistryError, match="unknown module 'todos'"):
            build_registry([_module(entities=(_kind(),), audit_refs=(ref,))])

    def test_the_same_key_of_one_event_module_twice(self) -> None:
        """Two modules may not give one key of the same events two meanings."""
        notes = _module(
            entities=(_kind(),),
            audit_refs=(AuditRef(key="id", kind="notes.note", event_module="core"),),
        )
        tags = _module(
            "tags",
            permissions=(),
            audit_refs=(AuditRef(key="id", kind="notes.note", event_module="core"),),
        )

        with pytest.raises(RegistryError, match="of the 'core' events is declared"):
            build_registry([notes, tags])

    def test_an_empty_key(self) -> None:
        ref = AuditRef(key="", kind="notes.note")

        with pytest.raises(RegistryError, match="empty key"):
            build_registry([_module(entities=(_kind(),), audit_refs=(ref,))])

    def test_a_failure_without_audit_events(self) -> None:
        with pytest.raises(RegistryError, match="not one of its audit_events"):
            build_registry([_module(audit_failures=(NoteEvents.FAILED,))])

    def test_a_failure_of_another_enum_with_an_equal_value(self) -> None:
        with pytest.raises(RegistryError, match="not one of its audit_events"):
            build_registry(
                [_module(audit_events=NoteEvents, audit_failures=(OtherEvents.FAILED,))]
            )
