"""Reading flags and settings from the process snapshot, and checking setting values."""

import uuid
from typing import cast

import pytest
from fastapi import APIRouter

from app.core import Flag, Module, RuntimeSetting, flag_enabled, runtime_setting
from app.core.registry import Registry, build_registry, kill_switch_name
from app.core.runtime import (
    FlagRule,
    RuntimeNotReadyError,
    RuntimeSnapshot,
    SubjectType,
    install_runtime,
    module_enabled,
    rollout_bucket,
)
from tests.helpers import reset_runtime

USER = uuid.UUID("01900000-0000-7000-8000-000000000001")
ORG = uuid.UUID("01900000-0000-7000-8000-000000000002")


def _registry() -> Registry:
    return build_registry(
        [
            Module(
                name="notes",
                router=APIRouter(),
                flags=(
                    Flag(name="notes.pinning", description="probe"),
                    Flag(name="notes.sharing", description="probe", default=True),
                ),
                runtime_settings=(
                    RuntimeSetting(
                        name="notes.max_length",
                        description="probe",
                        default=500,
                        minimum=1,
                        maximum=10_000,
                    ),
                    RuntimeSetting(
                        name="notes.ratio", description="probe", default=0.5
                    ),
                    RuntimeSetting(
                        name="notes.sort",
                        description="probe",
                        default="newest",
                        choices=("newest", "oldest"),
                    ),
                    RuntimeSetting(
                        name="notes.public", description="probe", default=False
                    ),
                ),
            ),
            Module(name="core_like", router=APIRouter(), can_disable=False),
        ]
    )


@pytest.fixture(autouse=True)
def _no_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts like a process that has not installed anything."""
    reset_runtime(monkeypatch)


def _install(snapshot: RuntimeSnapshot | None = None) -> None:
    install_runtime(_registry(), snapshot)


class TestFlags:
    def test_without_a_stored_value_the_default_applies(self) -> None:
        _install()

        assert flag_enabled("notes.pinning") is False
        assert flag_enabled("notes.sharing") is True

    def test_the_switched_value_wins_over_the_default(self) -> None:
        _install(RuntimeSnapshot(flags={"notes.pinning": FlagRule(enabled=True)}))

        assert flag_enabled("notes.pinning") is True

    def test_overrides_come_first_user_before_org(self) -> None:
        _install(
            RuntimeSnapshot(
                flags={"notes.pinning": FlagRule(enabled=True)},
                overrides={
                    ("notes.pinning", SubjectType.ORG, ORG): False,
                    ("notes.pinning", SubjectType.USER, USER): True,
                },
            )
        )

        assert flag_enabled("notes.pinning", user_id=USER, org_id=ORG) is True
        assert flag_enabled("notes.pinning", user_id=uuid.uuid4(), org_id=ORG) is False
        assert flag_enabled("notes.pinning", org_id=uuid.uuid4()) is True

    def test_a_rollout_decides_for_signed_in_users_only(self) -> None:
        _install(
            RuntimeSnapshot(
                flags={"notes.pinning": FlagRule(enabled=False, rollout_percent=30)}
            )
        )
        users = [uuid.UUID(int=i) for i in range(2000)]

        share = sum(flag_enabled("notes.pinning", user_id=u) for u in users) / len(
            users
        )

        assert 0.25 < share < 0.35
        assert flag_enabled("notes.pinning") is False
        assert all(
            flag_enabled("notes.pinning", user_id=u)
            == (rollout_bucket("notes.pinning", u) < 30)
            for u in users[:50]
        )

    def test_rollout_extremes(self) -> None:
        users = [uuid.UUID(int=i) for i in range(200)]
        _install(
            RuntimeSnapshot(
                flags={
                    "notes.pinning": FlagRule(enabled=True, rollout_percent=0),
                    "notes.sharing": FlagRule(enabled=False, rollout_percent=100),
                }
            )
        )

        assert not any(flag_enabled("notes.pinning", user_id=u) for u in users)
        assert all(flag_enabled("notes.sharing", user_id=u) for u in users)

    def test_buckets_differ_per_flag(self) -> None:
        """Otherwise the same users would get every new feature first."""
        users = [uuid.UUID(int=i) for i in range(100)]

        first = [rollout_bucket("notes.pinning", u) for u in users]
        second = [rollout_bucket("notes.sharing", u) for u in users]

        assert first != second
        assert first == [rollout_bucket("notes.pinning", u) for u in users]
        assert all(0 <= bucket < 100 for bucket in first)

    def test_an_undeclared_flag_is_a_programming_error(self) -> None:
        _install()

        with pytest.raises(LookupError, match=r"notes\.unknown"):
            flag_enabled("notes.unknown")

    def test_reading_before_install_names_the_cause(self) -> None:
        with pytest.raises(RuntimeNotReadyError, match="install_runtime"):
            flag_enabled("notes.pinning")


class TestKillSwitches:
    def test_a_module_is_on_until_switched_off(self) -> None:
        _install()
        assert module_enabled("notes") is True

        _install(
            RuntimeSnapshot(flags={kill_switch_name("notes"): FlagRule(enabled=False)})
        )
        assert module_enabled("notes") is False

    def test_a_module_without_kill_switch_is_always_on(self) -> None:
        _install(
            RuntimeSnapshot(
                flags={kill_switch_name("core_like"): FlagRule(enabled=False)}
            )
        )

        assert module_enabled("core_like") is True
        assert module_enabled("not_registered") is True


class TestSettings:
    def test_default_and_stored_value(self) -> None:
        _install()
        assert runtime_setting("notes.max_length", int) == 500

        _install(RuntimeSnapshot(settings={"notes.max_length": 42}))
        assert runtime_setting("notes.max_length", int) == 42

    @pytest.mark.parametrize(
        ("name", "kind"),
        [("notes.max_length", str), ("notes.public", int), ("notes.max_length", bool)],
        ids=["int-as-str", "bool-as-int", "int-as-bool"],
    )
    def test_asking_for_another_type_fails(
        self, name: str, kind: type[bool | int | float | str]
    ) -> None:
        _install()

        with pytest.raises(TypeError, match=name.replace(".", r"\.")):
            runtime_setting(name, cast("type[int]", kind))

    def test_an_undeclared_setting(self) -> None:
        _install()

        with pytest.raises(LookupError, match=r"notes\.unknown"):
            runtime_setting("notes.unknown", int)


class TestSettingCheck:
    @pytest.fixture
    def registry(self) -> Registry:
        return _registry()

    def _setting(self, registry: Registry, name: str) -> RuntimeSetting:
        return registry.runtime_settings[name]

    @pytest.mark.parametrize(
        ("name", "value", "expected"),
        [
            ("notes.max_length", 1, 1),
            ("notes.max_length", 10_000, 10_000),
            ("notes.ratio", 2, 2.0),
            ("notes.ratio", 0.25, 0.25),
            ("notes.sort", "oldest", "oldest"),
            ("notes.public", True, True),
        ],
    )
    def test_allowed_values(
        self, registry: Registry, name: str, value: object, expected: object
    ) -> None:
        checked = self._setting(registry, name).check(value)

        assert checked == expected
        assert type(checked) is type(expected)

    @pytest.mark.parametrize(
        ("name", "value", "message"),
        [
            ("notes.max_length", 0, "at least 1"),
            ("notes.max_length", 10_001, "at most 10000"),
            ("notes.max_length", "5", "takes int, not str"),
            ("notes.max_length", True, "takes int, not bool"),
            ("notes.max_length", 5.0, "takes int, not float"),
            ("notes.ratio", False, "takes float, not bool"),
            ("notes.public", 1, "takes bool, not int"),
            ("notes.sort", "random", "must be one of"),
        ],
    )
    def test_refused_values(
        self, registry: Registry, name: str, value: object, message: str
    ) -> None:
        with pytest.raises(ValueError, match=message):
            self._setting(registry, name).check(value)
