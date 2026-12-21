"""`build_registry`: the declarations of every module, checked at startup."""

import re
import time
import uuid
from enum import StrEnum
from types import ModuleType

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import main
from app.core import (
    AdminContribution,
    AdminJob,
    AdminNavItem,
    Flag,
    Module,
    NotificationType,
    Permission,
    RuntimeSetting,
    Subscription,
    create_access_token,
    get_settings,
    task,
)
from app.core.audit import CoreAuditEvent
from app.core.registry import RegistryError, build_registry, kill_switch_name
from app.modules import MODULES
from tests.helpers import SettingsFactory, new_test_client


@task(task_name="registry_probe.ping")
async def ping_task(item_id: str) -> None:
    """A task for the registry checks; never runs."""


def _tasks_module(*tasks: object) -> ModuleType:
    """A stand-in for a module's `tasks.py` that defines `tasks`."""
    tasks_module = ModuleType(__name__)  # the tasks' functions live in this file
    for index, value in enumerate(tasks):
        setattr(tasks_module, f"task_{index}", value)
    return tasks_module


def _module(name: str, **declarations: object) -> Module:
    return Module(name=name, router=APIRouter(), **declarations)  # ty: ignore[invalid-argument-type]  # test helper: each test passes the fields it checks


def _permission(name: str) -> Permission:
    return Permission(name=name, scope="platform", description="probe")


class TestBuiltInModules:
    def test_the_registered_modules_build(self) -> None:
        registry = build_registry(MODULES)

        assert [module.name for module in registry.modules] == [
            "users",
            "auth",
            "permissions",
            "organizations",
            "audit",
            "admin",
        ]
        assert registry.task_modules["auth.cleanup"] == "auth"
        assert registry.task_modules["auth.send_token_email"] == "auth"
        assert registry.task_modules["users.send_token_email"] == "users"
        assert registry.admin_views

    def test_users_and_auth_have_no_kill_switch(self) -> None:
        """Without them nobody can sign in, the admin included."""
        flags = build_registry(MODULES).flags

        assert kill_switch_name("users") not in flags
        assert kill_switch_name("auth") not in flags


class TestCollection:
    def test_declarations_are_collected_by_name(self) -> None:
        class Events(StrEnum):
            CREATED = "note_created"

        registry = build_registry(
            [
                _module(
                    "notes",
                    permissions=(_permission("notes:note.read"),),
                    flags=(Flag(name="notes.pinning", description="probe"),),
                    runtime_settings=(
                        RuntimeSetting(
                            name="notes.max_length", description="probe", default=500
                        ),
                    ),
                    notifications=(
                        NotificationType(name="notes.shared", description="probe"),
                    ),
                    topics=("notes.created",),
                    subscriptions=(
                        Subscription(topic="notes.created", task=ping_task),
                    ),
                    audit_events=Events,
                )
            ]
        )

        assert set(registry.permissions) == {"notes:note.read"}
        assert set(registry.flags) == {"notes.pinning", kill_switch_name("notes")}
        assert set(registry.runtime_settings) == {"notes.max_length"}
        assert set(registry.notifications) == {"notes.shared"}
        assert registry.topics == {"notes.created": "notes"}
        assert registry.subscriptions["notes.created"][0].task is ping_task
        assert registry.audit_event_types == {"notes.note_created"} | {
            event.event_type for event in CoreAuditEvent
        }

    def test_the_core_event_types_are_always_there(self) -> None:
        """The core writes them itself (flag, setting and log-level changes)."""
        types = build_registry([]).audit_event_types

        assert "core.flag_changed" in types
        assert "core.setting_changed" in types
        assert "core.log_level_changed" in types

    def test_a_module_that_can_be_disabled_gets_a_kill_switch_on_by_default(
        self,
    ) -> None:
        registry = build_registry([_module("notes")])
        flag = registry.flags[kill_switch_name("notes")]

        assert flag.default is True
        assert registry.kill_switches == {kill_switch_name("notes"): "notes"}


class TestRefusals:
    def test_duplicate_module_names(self) -> None:
        with pytest.raises(RegistryError, match="module 'notes' is declared twice"):
            build_registry([_module("notes"), _module("notes")])

    def test_duplicate_permission_names_stop_the_startup(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        """Roadmap M0.1 acceptance: the app does not start."""
        twice = _permission("notes:note.read")
        monkeypatch.setattr(
            main,
            "MODULES",
            (*MODULES, _module("notes", permissions=(twice, twice))),
        )

        with pytest.raises(
            RegistryError, match=re.escape("permission 'notes:note.read'")
        ):
            main.create_app(settings_factory())

    @pytest.mark.parametrize(
        ("field", "declaration", "prefix"),
        [
            ("permissions", _permission("other:note.read"), "notes:"),
            ("permissions", _permission("notes.note.read"), "notes:"),
            ("flags", Flag(name="pinning", description="probe"), "notes."),
            ("topics", "other.created", "notes."),
            (
                "notifications",
                NotificationType(name="notes.", description="probe"),
                "notes.",
            ),
        ],
        ids=["other-module", "wrong-separator", "no-prefix", "topic", "empty-name"],
    )
    def test_a_name_without_its_module_prefix(
        self, field: str, declaration: object, prefix: str
    ) -> None:
        with pytest.raises(RegistryError, match=f"must start with '{prefix}'"):
            build_registry([_module("notes", **{field: (declaration,)})])

    def test_a_flag_in_the_kill_switch_namespace(self) -> None:
        """A module named `module` could otherwise shadow another's kill switch."""
        notes = _module("notes")
        shadow = _module(
            "module",
            flags=(Flag(name=kill_switch_name("notes"), description="probe"),),
        )

        with pytest.raises(RegistryError, match="reserved for the kill switch"):
            build_registry([shadow, notes])

    def test_the_module_name_core_is_reserved(self) -> None:
        """`core.*` audit event types belong to the core."""
        with pytest.raises(RegistryError, match="'core' is reserved"):
            build_registry([_module("core")])

    @pytest.mark.parametrize(
        ("setting", "message"),
        [
            (
                RuntimeSetting(
                    name="notes.sort", description="probe", default="new", minimum=1
                ),
                "has bounds but is not a number",
            ),
            (
                RuntimeSetting(
                    name="notes.days",
                    description="probe",
                    default=5,
                    minimum=10,
                    maximum=1,
                ),
                "minimum > maximum",
            ),
            (
                RuntimeSetting(
                    name="notes.days", description="probe", default=0, minimum=1
                ),
                "at least 1",
            ),
            (
                RuntimeSetting(
                    name="notes.sort",
                    description="probe",
                    default="new",
                    choices=("old",),
                ),
                "must be one of",
            ),
            (
                RuntimeSetting(
                    name="notes.days", description="probe", default=1, choices=(1, "2")
                ),
                "takes int, not str",
            ),
        ],
        ids=[
            "bounds-on-str",
            "min-above-max",
            "default-below-min",
            "default-not-a-choice",
            "choice-type",
        ],
    )
    def test_a_runtime_setting_against_its_own_rules(
        self, setting: RuntimeSetting, message: str
    ) -> None:
        with pytest.raises(RegistryError, match=message):
            build_registry([_module("notes", runtime_settings=(setting,))])

    def test_a_subscription_to_an_undeclared_topic(self) -> None:
        listener = _module(
            "mail", subscriptions=(Subscription(topic="notes.created", task=ping_task),)
        )

        with pytest.raises(
            RegistryError, match=re.escape("undeclared topic 'notes.created'")
        ):
            build_registry([listener])

    @pytest.mark.parametrize("place", ["nav", "jobs"])
    def test_an_admin_contribution_naming_an_undeclared_permission(
        self, place: str
    ) -> None:
        class Params(BaseModel):
            pass

        admin = (
            AdminContribution(
                nav=(
                    AdminNavItem(
                        label_key="notes",
                        route="/notes",
                        icon="note",
                        permission="notes:x",
                    ),
                )
            )
            if place == "nav"
            else AdminContribution(
                jobs=(
                    AdminJob(
                        task=ping_task,
                        params=Params,
                        permission="notes:x",
                        label_key="x",
                    ),
                )
            )
        )

        with pytest.raises(RegistryError, match="undeclared permission 'notes:x'"):
            build_registry([_module("notes", admin=admin)])

    def test_the_same_task_name_in_two_modules(self) -> None:
        first = _module("notes", tasks=_tasks_module(ping_task))
        second = _module("todos", tasks=_tasks_module(ping_task))

        with pytest.raises(
            RegistryError, match=re.escape("task 'registry_probe.ping'")
        ):
            build_registry([first, second])


class TestAdminRoutes:
    def _client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        settings_factory: SettingsFactory,
        admin: AdminContribution,
    ) -> tuple[FastAPI, TestClient]:
        module = _module("notes", admin=admin)
        monkeypatch.setattr(main, "MODULES", (*MODULES, module))
        app = main.create_app(settings_factory())
        return app, new_test_client(app)

    def test_a_module_admin_router_needs_an_admin_access_token(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        admin_router = APIRouter(prefix="/notes")

        @admin_router.get("/")
        async def list_notes() -> list[str]:
            return ["secret"]

        app, client = self._client(
            monkeypatch, settings_factory, AdminContribution(router=admin_router)
        )
        settings = get_settings()

        def token(audience: str) -> dict[str, str]:
            issued = create_access_token(
                str(uuid.uuid7()),
                str(uuid.uuid7()),
                amr=("pwd", "otp", "mfa"),
                audience=audience,
                auth_time=int(time.time()),
            )
            return {"Authorization": f"Bearer {issued}"}

        for headers in ({}, token(settings.JWT_AUDIENCE)):
            r = client.get("/api/v1/admin/notes/notes/", headers=headers)
            assert r.status_code == 401, r.text
            assert r.headers["www-authenticate"] == "Bearer"
            assert "secret" not in r.text
        r = client.get(
            "/api/v1/admin/notes/notes/", headers=token(settings.admin_audience)
        )
        assert r.json() == ["secret"]
        assert not any(
            path.startswith("/api/v1/admin") for path in app.openapi()["paths"]
        )

    def test_a_sign_in_router_is_mounted_without_the_guard(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        sign_in_router = APIRouter()

        @sign_in_router.post("/hello")
        async def hello() -> list[str]:
            return ["hi"]

        app, client = self._client(
            monkeypatch,
            settings_factory,
            AdminContribution(sign_in_router=sign_in_router),
        )

        assert client.post("/api/v1/admin/notes/hello").json() == ["hi"]
        assert "/api/v1/admin/notes/hello" not in app.openapi()["paths"]
