"""What the config module declares, its admin routes' guards and its schemas.

The routes at request time are tested in `tests/integration/modules/config/`.
"""

import pytest
from fastapi.routing import RouteContext, iter_route_contexts
from pydantic import ValidationError

from app.core import (
    AUDIT_REASON_MAX_LENGTH,
    LogLevelOverride,
    PlatformRole,
    ReasonCategory,
    RequiredPermission,
)
from app.core.log_levels import LEVELS, MAX_TTL_SECONDS
from app.core.registry import build_registry
from app.modules import MODULES
from app.modules.config import module
from app.modules.config.router import admin_router
from app.modules.config.schemas import (
    LOG_LEVEL_MAX_TTL_SECONDS,
    ChangeReason,
    LogLevel,
    SetSettingRequest,
)
from app.modules.config.service import MANAGE, READ
from app.modules.config.service.log_levels import target_state

OVERRIDE = "/flags/{name}/overrides/{subject_type}/{subject_id}"
WRITES = {
    ("PUT", "/log-levels/{target}"),
    ("POST", "/log-levels/{target}/reset"),
    ("PUT", "/kill-switches/{module}"),
    ("PUT", "/flags/{name}"),
    ("POST", "/flags/{name}/reset"),
    ("PUT", OVERRIDE),
    ("POST", f"{OVERRIDE}/reset"),
    ("PUT", "/settings/{name}"),
    ("POST", "/settings/{name}/reset"),
}
READS = {
    ("GET", "/modules"),
    ("GET", "/flags"),
    ("GET", "/flags/{name}/overrides"),
    ("GET", "/settings"),
}


def _routes() -> dict[tuple[str, str], RouteContext]:
    return {
        (method, str(context.path)): context
        for context in iter_route_contexts(admin_router.routes)
        for method in context.methods or ()
    }


def _required(context: RouteContext) -> set[str]:
    return {
        required.name
        for dependency in context.dependant.dependencies
        if isinstance(
            required := getattr(dependency.call, "required_permission", None),
            RequiredPermission,
        )
    }


def test_the_module_is_registered_after_audit_and_before_admin() -> None:
    names = [m.name for m in MODULES]

    assert names.index("audit") < names.index("config") < names.index("admin")


def test_it_has_no_kill_switch_tables_or_tasks() -> None:
    """Switching it off would take away the switches themselves."""
    assert module.can_disable is False
    assert module.models is None
    assert module.tasks is None
    assert module.audit_events is None or not list(module.audit_events)


def test_its_only_public_route_is_the_rate_limited_configuration() -> None:
    (route,) = list(iter_route_contexts(module.router.routes))

    assert (route.path_format, route.methods) == ("/config", {"GET"})
    calls = [d.call for d in route.dependant.dependencies]
    assert len(calls) >= 2, "two rate limits"


def test_it_declares_the_two_public_frontend_settings() -> None:
    settings = {s.name: s for s in module.runtime_settings}

    assert {name: (s.default, s.public) for name, s in settings.items()} == {
        "config.frontend_analytics_enabled": (False, True),
        "config.frontend_log_level": ("warn", True),
    }
    assert settings["config.frontend_log_level"].choices == (
        "debug",
        "info",
        "warn",
        "error",
        "silent",
    )


def test_it_declares_a_read_and_a_sensitive_manage_permission() -> None:
    declared = {permission.name: permission for permission in module.permissions}

    assert set(declared) == {READ, MANAGE}
    assert (READ, MANAGE) == ("config:runtime.read", "config:runtime.manage")
    assert all(permission.scope == "platform" for permission in declared.values())
    assert declared[READ].sensitive is False
    assert declared[READ].default_roles == ("admin", "support")
    assert declared[MANAGE].sensitive is True
    assert declared[MANAGE].implies == (READ,)
    assert declared[MANAGE].default_roles == ("admin",)


def test_support_reads_and_only_admins_change() -> None:
    held = build_registry(MODULES).platform_role_permissions

    assert [role for role in PlatformRole if READ in held[role]] == list(PlatformRole)
    assert PlatformRole.SUPPORT not in {
        role for role in PlatformRole if MANAGE in held[role]
    }
    assert MANAGE in held[PlatformRole.ADMIN]


def test_the_two_pages_need_the_read_permission() -> None:
    assert module.admin is not None
    assert [
        (item.route, item.label_key, item.permission) for item in module.admin.nav
    ] == [
        ("/admin/config/modules", "admin.config.modules", READ),
        ("/admin/config/flags", "admin.config.flags", READ),
    ]


def test_every_admin_route_names_the_permission_it_needs() -> None:
    """Deny by default: a route added without a check shows up here."""
    needed = {key: _required(context) for key, context in _routes().items()}

    assert needed == {
        **{key: {READ} for key in READS},
        **{key: {MANAGE} for key in WRITES},
    }


@pytest.mark.parametrize("key", sorted(WRITES))
def test_the_permission_is_checked_before_the_idempotency_key(
    key: tuple[str, str],
) -> None:
    """A replay skips what follows the marker, so the check must come first."""
    calls = [d.call for d in _routes()[key].dependant.dependencies]
    names = [getattr(call, "__name__", "") for call in calls]
    checked = next(
        i for i, call in enumerate(calls) if hasattr(call, "required_permission")
    )

    assert names.index("check_rate_limit") < checked < names.index("idempotency_guard")


def test_the_request_bounds_are_the_cores() -> None:
    assert [level.value for level in LogLevel] == list(LEVELS)
    assert LOG_LEVEL_MAX_TTL_SECONDS == MAX_TTL_SECONDS


class TestChangeReason:
    def test_the_text_is_trimmed(self) -> None:
        reason = ChangeReason(category=ReasonCategory.INCIDENT, text="  why  ")

        assert reason.text == "why"

    @pytest.mark.parametrize(
        "text", ["", "ab", "   ab   ", "x" * (AUDIT_REASON_MAX_LENGTH + 1)]
    )
    def test_a_text_out_of_bounds_is_refused(self, text: str) -> None:
        with pytest.raises(ValidationError):
            ChangeReason(category=ReasonCategory.OTHER, text=text)

    def test_the_categories_are_the_cores(self) -> None:
        assert {c.value for c in ReasonCategory} == {
            "incident",
            "incident_resolved",
            "debugging",
            "maintenance",
            "rollout",
            "support",
            "other",
        }

    @pytest.mark.parametrize("category", ["incident_resolved", "support"])
    def test_the_resolved_incident_and_support_are_categories(
        self, category: str
    ) -> None:
        reason = ChangeReason.model_validate({"category": category, "text": "why"})

        assert reason.category == category

    def test_unknown_fields_are_refused(self) -> None:
        with pytest.raises(ValidationError):
            ChangeReason.model_validate(
                {"category": "other", "text": "why not", "by": "me"}
            )


@pytest.mark.parametrize(
    ("raw", "kind"),
    [("true", bool), ("1", int), ("1.5", float), ('"1"', str)],
)
def test_a_setting_value_keeps_its_json_type(raw: str, kind: type) -> None:
    body = SetSettingRequest.model_validate_json(
        f'{{"value": {raw}, "reason": {{"category": "other", "text": "why"}}}}'
    )

    assert type(body.value) is kind


class TestTargetState:
    def test_an_own_override_wins_and_rounds_the_time_up(self) -> None:
        overrides = {"core": LogLevelOverride("core", "app.core", "ERROR", 9.2)}

        state = target_state("core", overrides, "INFO")

        assert state.override is not None
        assert state.override.ttl_seconds == 10
        assert (state.effective_level, state.source) == ("ERROR", "override")

    def test_a_core_area_inherits_core(self) -> None:
        overrides = {"core": LogLevelOverride("core", "app.core", "ERROR", 60)}

        state = target_state("core.outbox", overrides, "INFO")

        assert state.override is None
        assert (state.effective_level, state.source) == ("ERROR", "core")

    def test_a_module_does_not_inherit_core(self) -> None:
        overrides = {"core": LogLevelOverride("core", "app.core", "ERROR", 60)}

        state = target_state("users", overrides, "INFO")

        assert (state.effective_level, state.source) == ("INFO", "default")
