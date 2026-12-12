"""psycopg 3 as the only driver: URLs, engine options and the event-loop guard.

The guard refuses Windows' default Proactor loop.
"""

import asyncio
import sys

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.core import database
from app.core.config import ConfigurationError, DatabaseRole, DatabaseSettings
from tests.helpers import LOOP_FACTORY, SettingsFactory

SECRET = "pw-must-not-leak"


class TestDatabaseUrl:
    """The URLs are built from DB_HOST, DB_PORT, DB_NAME and the role's password."""

    @pytest.mark.parametrize("role", list(DatabaseRole))
    def test_each_role_logs_in_under_its_fixed_name(self, role: DatabaseRole) -> None:
        settings = DatabaseSettings.model_validate(
            {
                "DB_HOST": "db",
                "DB_PORT": 6432,
                "DB_NAME": "shop",
                "DB_APP_PASSWORD": SECRET,
                "DB_OWNER_PASSWORD": SECRET,
                "DB_READONLY_PASSWORD": SECRET,
            }
        )

        url = settings.database_url(role)

        assert url.render_as_string(hide_password=True) == (
            f"postgresql+psycopg://{role.value}:***@db:6432/shop"
        )

    def test_a_password_with_url_characters_needs_no_escaping(self) -> None:
        password = "p@ss:w/rd#?%&"
        url = DatabaseSettings.model_validate(
            {"DB_APP_PASSWORD": password}
        ).database_url()

        rendered = url.render_as_string(hide_password=False)

        assert make_url(rendered).password == password

    def test_an_empty_password_names_its_variable(self) -> None:
        settings = DatabaseSettings.model_validate({"DB_OWNER_PASSWORD": ""})

        with pytest.raises(ConfigurationError, match=r"^DB_OWNER_PASSWORD is empty$"):
            settings.database_url(DatabaseRole.OWNER)

    def test_an_invalid_port_is_refused_without_echoing_secrets(self) -> None:
        with pytest.raises(ValidationError, match="DB_PORT") as excinfo:
            DatabaseSettings.model_validate(
                {"DB_PORT": 70_000, "DB_APP_PASSWORD": SECRET}
            )

        assert SECRET not in str(excinfo.value)


class TestEngineOptions:
    def test_engine_uses_psycopg_async(self, settings_factory: SettingsFactory) -> None:
        engine = database.build_engine(settings_factory())
        try:
            assert engine.dialect.name == "postgresql"
            assert engine.dialect.driver == "psycopg"
            assert engine.dialect.is_async
        finally:
            engine.sync_engine.dispose()

    def test_connect_timeout_comes_from_settings(
        self, monkeypatch: pytest.MonkeyPatch, settings_factory: SettingsFactory
    ) -> None:
        captured: dict[str, object] = {}

        def _capture(_url: str, **kwargs: object) -> str:
            captured.update(kwargs)
            return "engine"

        monkeypatch.setattr(database, "create_async_engine", _capture)

        database.build_engine(settings_factory(DB_CONNECT_TIMEOUT=7))

        assert captured["connect_args"] == {"connect_timeout": 7}
        assert captured["pool_pre_ping"] is True
        assert captured["hide_parameters"] is True

    def test_connect_timeout_has_a_floor(
        self, settings_factory: SettingsFactory
    ) -> None:
        with pytest.raises(ValidationError):
            settings_factory(DB_CONNECT_TIMEOUT=0)


class TestEventLoopGuard:
    def test_selector_loop_is_accepted(self) -> None:
        async def _check() -> None:
            database.ensure_supported_event_loop()

        asyncio.run(_check(), loop_factory=LOOP_FACTORY)

    def test_proactor_loop_is_refused_with_launch_hints(self) -> None:
        # A check in the body, not `skipif`: ty narrows on `sys.platform` and
        # so does not look for the Windows-only loop on other platforms.
        if sys.platform != "win32":
            pytest.skip("ProactorEventLoop is Windows-only")

        async def _check() -> None:
            database.ensure_supported_event_loop()

        with pytest.raises(database.UnsupportedEventLoopError) as excinfo:
            asyncio.run(_check(), loop_factory=asyncio.ProactorEventLoop)

        message = str(excinfo.value)
        assert "python run.py dev" in message
        assert "fastapi dev" in message
