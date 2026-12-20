"""`get_settings()`: ENVIRONMENT, .env.local in dev only, Docker secrets, caching."""

import warnings
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import (
    ConfigurationError,
    DatabaseRole,
    Environment,
    Settings,
    database_settings,
    get_settings,
)
from tests.helpers import STRONG_TOTP_ENCRYPTION_KEY, SettingsFactory


class TestExplicitEnvironment:
    def test_missing_environment_is_refused(
        self, fresh_settings: pytest.MonkeyPatch
    ) -> None:
        fresh_settings.delenv("ENVIRONMENT")

        with pytest.raises(ConfigurationError, match="ENVIRONMENT is not set"):
            get_settings()

    def test_blank_environment_is_refused(
        self, fresh_settings: pytest.MonkeyPatch
    ) -> None:
        fresh_settings.setenv("ENVIRONMENT", "  ")

        with pytest.raises(ConfigurationError, match="ENVIRONMENT is not set"):
            get_settings()

    def test_unknown_environment_is_refused(
        self, fresh_settings: pytest.MonkeyPatch
    ) -> None:
        fresh_settings.setenv("ENVIRONMENT", "production")

        with pytest.raises(ConfigurationError, match="not valid"):
            get_settings()

    def test_settings_model_has_no_environment_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ENVIRONMENT")

        with pytest.raises(ValidationError):
            Settings()

    @pytest.mark.usefixtures("fresh_settings")
    def test_environment_comes_from_the_process(self) -> None:
        """The harness value is used and cached."""
        first = get_settings()

        assert first.ENVIRONMENT is Environment.UNITTEST
        assert get_settings() is first


class TestEnvLocal:
    """.env.local is read in dev only; real environment variables win."""

    def _write_env_local(self, directory: Path, **values: str) -> None:
        lines = [f"{key}={value}" for key, value in values.items()]
        (directory / ".env.local").write_text("\n".join(lines), encoding="utf-8")

    def test_dev_reads_env_local(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._write_env_local(tmp_path, APP_NAME="from-env-local")
        fresh_settings.chdir(tmp_path)
        fresh_settings.setenv("ENVIRONMENT", "dev")

        assert get_settings().APP_NAME == "from-env-local"

    def test_environment_variables_win_over_env_local(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._write_env_local(tmp_path, APP_NAME="from-env-local")
        fresh_settings.chdir(tmp_path)
        fresh_settings.setenv("ENVIRONMENT", "dev")
        fresh_settings.setenv("APP_NAME", "from-process")

        assert get_settings().APP_NAME == "from-process"

    def test_env_local_cannot_change_the_environment(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._write_env_local(tmp_path, ENVIRONMENT="prod")
        fresh_settings.chdir(tmp_path)
        fresh_settings.setenv("ENVIRONMENT", "dev")

        assert get_settings().ENVIRONMENT is Environment.DEV

    @pytest.mark.parametrize("environment", ["unittest", "test"])
    def test_other_environments_ignore_env_local(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path, environment: str
    ) -> None:
        self._write_env_local(tmp_path, APP_NAME="from-env-local")
        fresh_settings.chdir(tmp_path)
        fresh_settings.setenv("ENVIRONMENT", environment)
        # "test" is guarded: strong secrets, https frontend, admin off.
        fresh_settings.setenv("JWT_SECRET_KEY", "k" * 48)
        fresh_settings.setenv("FRONTEND_URL", "https://app.example.com")
        fresh_settings.setenv("CORS_ORIGINS", '["https://app.example.com"]')
        fresh_settings.setenv("JWT_ISSUER", "https://api.example.com")
        fresh_settings.setenv("JWT_AUDIENCE", "https://api.example.com")
        fresh_settings.setenv("TOTP_ENCRYPTION_KEY", STRONG_TOTP_ENCRYPTION_KEY)
        fresh_settings.setenv("ADMIN_ENABLED", "false")

        assert get_settings().APP_NAME == "api"

    def test_template_env_file_is_never_read(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`.env` is a template: Settings itself reads no dotenv file."""
        (tmp_path / ".env").write_text("APP_NAME=from-template\n", encoding="utf-8")
        fresh_settings.chdir(tmp_path)

        assert get_settings().APP_NAME == "api"


class TestDockerSecrets:
    """Files in the secrets directory are a source below the environment."""

    _KEY = "s" * 48

    def _use_secrets_dir(
        self, monkeypatch: pytest.MonkeyPatch, directory: Path, **values: str
    ) -> None:
        for name, value in values.items():
            # Docker writes the value as given; a trailing newline is common.
            (directory / name).write_text(f"{value}\n", encoding="utf-8")
        monkeypatch.setattr("app.core.config.SECRETS_DIR", directory)

    def test_a_secret_file_sets_the_variable(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._use_secrets_dir(fresh_settings, tmp_path, JWT_SECRET_KEY=self._KEY)
        fresh_settings.delenv("JWT_SECRET_KEY", raising=False)

        assert get_settings().JWT_SECRET_KEY.get_secret_value() == self._KEY

    def test_environment_variables_win_over_secret_files(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._use_secrets_dir(fresh_settings, tmp_path, APP_NAME="from-secret")
        fresh_settings.setenv("APP_NAME", "from-process")

        assert get_settings().APP_NAME == "from-process"

    def test_env_local_wins_over_secret_files(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        secrets = tmp_path / "secrets"
        secrets.mkdir()
        self._use_secrets_dir(fresh_settings, secrets, APP_NAME="from-secret")
        (tmp_path / ".env.local").write_text(
            "APP_NAME=from-env-local\n", encoding="utf-8"
        )
        fresh_settings.chdir(tmp_path)
        fresh_settings.setenv("ENVIRONMENT", "dev")

        assert get_settings().APP_NAME == "from-env-local"

    def test_a_missing_secrets_dir_is_skipped_without_a_warning(
        self, fresh_settings: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fresh_settings.setattr("app.core.config.SECRETS_DIR", tmp_path / "missing")

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert get_settings().APP_NAME == "api"


class TestDatabaseSettings:
    """`database_settings()`: what Alembic and the CLI read, without `Settings`.

    The same sources as `get_settings`: environment, .env.local (dev), secret.
    """

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """No DB variable from the process; the integration harness may set them."""
        for name in ("DB_NAME", "DB_OWNER_PASSWORD"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr("app.core.config.SECRETS_DIR", tmp_path / "secrets")
        (tmp_path / "secrets").mkdir()
        (tmp_path / ".env.local").write_text(
            "DB_NAME=from-env-local\nDB_OWNER_PASSWORD=from-env-local\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)

    def test_needs_no_environment_and_no_application_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A migrate job gets the DB variables only."""
        monkeypatch.delenv("ENVIRONMENT")
        monkeypatch.setenv("DB_OWNER_PASSWORD", "owner-pw")

        url = database_settings().database_url(DatabaseRole.OWNER)

        assert url.username == "app_owner"
        assert url.password == "owner-pw"

    def test_dev_reads_env_local(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENVIRONMENT", "dev")

        settings = database_settings()

        assert settings.DB_NAME == "from-env-local"
        assert settings.DB_OWNER_PASSWORD is not None

    def test_other_environments_ignore_env_local(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ENVIRONMENT", "prod")

        settings = database_settings()

        assert settings.DB_NAME == "api"
        assert settings.DB_OWNER_PASSWORD.get_secret_value() == "app_owner"

    def test_a_secret_file_holds_a_password(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ENVIRONMENT", "prod")
        (tmp_path / "secrets" / "DB_OWNER_PASSWORD").write_text(
            "from-secret\n", encoding="utf-8"
        )

        url = database_settings().database_url(DatabaseRole.OWNER)

        assert url.password == "from-secret"

    def test_the_environment_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ENVIRONMENT", "dev")
        monkeypatch.setenv("DB_NAME", "from-process")

        assert database_settings().DB_NAME == "from-process"


class TestCorsOrigins:
    def test_default_is_the_local_frontend(
        self, settings_factory: SettingsFactory
    ) -> None:
        assert settings_factory().CORS_ORIGINS == ["http://localhost:5173"]

    def test_read_from_the_environment_as_a_json_list(
        self, fresh_settings: pytest.MonkeyPatch
    ) -> None:
        fresh_settings.setenv(
            "CORS_ORIGINS", '["https://app.example.com", "http://localhost:3000"]'
        )

        assert get_settings().CORS_ORIGINS == [
            "https://app.example.com",
            "http://localhost:3000",
        ]

    @pytest.mark.parametrize("environment", ["dev", "unittest", "prod"])
    def test_wildcard_is_refused_in_every_environment(
        self, settings_factory: SettingsFactory, environment: str
    ) -> None:
        with pytest.raises(ValidationError, match="must not contain"):
            settings_factory(
                ENVIRONMENT=environment,
                JWT_SECRET_KEY="k" * 48,
                CORS_ORIGINS=["https://app.example.com", "*"],
            )

    @pytest.mark.parametrize(
        "origin",
        ["https://app.example.com/", "https://app.example.com/path", "null", "app"],
    )
    def test_values_that_are_not_origins_are_refused(
        self, settings_factory: SettingsFactory, origin: str
    ) -> None:
        with pytest.raises(ValidationError, match="is not an origin"):
            settings_factory(CORS_ORIGINS=[origin])

    def test_the_app_uses_the_configured_origins(
        self, settings_factory: SettingsFactory
    ) -> None:
        from app.main import create_app
        from tests.helpers import new_test_client

        app = create_app(settings_factory(CORS_ORIGINS=["https://app.example.com"]))
        client = new_test_client(app)

        allowed = client.get("/health", headers={"Origin": "https://app.example.com"})
        other = client.get("/health", headers={"Origin": "http://localhost:5173"})
        preflight = client.options(
            "/api/v1/auth/login",
            headers={
                "Origin": "https://app.example.com",
                "Access-Control-Request-Method": "POST",
            },
        )

        assert allowed.headers["access-control-allow-origin"] == (
            "https://app.example.com"
        )
        assert allowed.headers["access-control-allow-credentials"] == "true"
        assert "access-control-allow-origin" not in other.headers
        assert preflight.status_code == 200

    @pytest.mark.parametrize(
        ("method", "header", "allowed"),
        [
            ("POST", "Idempotency-Key", True),
            ("PATCH", "Authorization", True),
            ("DELETE", "X-Request-ID", True),
            ("PUT", "X-Custom-Header", False),
            ("TRACE", "Content-Type", False),
        ],
    )
    def test_preflight_allows_only_the_listed_methods_and_headers(
        self, method: str, header: str, *, allowed: bool
    ) -> None:
        """A wildcard would let a page send any header the API never reads."""
        from app.main import create_app
        from tests.helpers import build_settings, new_test_client

        client = new_test_client(create_app(build_settings()))

        r = client.options(
            "/api/v1/auth/login",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": header,
            },
        )

        assert (r.status_code == 200) is allowed


class TestProxyAndLockoutSettings:
    def test_forwarded_allow_ips_defaults_to_localhost(
        self, settings_factory: SettingsFactory
    ) -> None:
        assert settings_factory().FORWARDED_ALLOW_IPS == "127.0.0.1"

    def test_lockout_defaults(self, settings_factory: SettingsFactory) -> None:
        settings = settings_factory()

        assert (settings.LOGIN_MAX_ATTEMPTS, settings.LOGIN_LOCKOUT_SECONDS) == (5, 900)

    @pytest.mark.parametrize(
        "override",
        [
            {"LOGIN_MAX_ATTEMPTS": 0},
            {"LOGIN_MAX_ATTEMPTS": 101},
            {"LOGIN_LOCKOUT_SECONDS": 0},
            {"LOGIN_LOCKOUT_SECONDS": 86_401},
        ],
        ids=lambda o: "-".join(f"{k}={v}" for k, v in o.items()),
    )
    def test_values_outside_the_bounds_are_rejected(
        self, settings_factory: SettingsFactory, override: dict[str, int]
    ) -> None:
        with pytest.raises(ValidationError):
            settings_factory(**override)

    def test_the_bounds_themselves_are_accepted(
        self, settings_factory: SettingsFactory
    ) -> None:
        """Control: the rejections above are caused by the bound only."""
        low = settings_factory(LOGIN_MAX_ATTEMPTS=1, LOGIN_LOCKOUT_SECONDS=1)
        high = settings_factory(LOGIN_MAX_ATTEMPTS=100, LOGIN_LOCKOUT_SECONDS=86_400)

        assert (low.LOGIN_MAX_ATTEMPTS, high.LOGIN_LOCKOUT_SECONDS) == (1, 86_400)

    def test_removed_settings_are_gone(self) -> None:
        for name in ("DEBUG", "ROUTE_CACHE_ENABLED", "OTLP_LOGS_ENABLED"):
            assert name not in Settings.model_fields


class TestCleanupRetention:
    def test_default_is_thirty_days(self, settings_factory: SettingsFactory) -> None:
        assert settings_factory().AUTH_CLEANUP_RETENTION_DAYS == 30

    @pytest.mark.parametrize("days", [0, 366, -1])
    def test_values_outside_the_bounds_are_rejected(
        self, settings_factory: SettingsFactory, days: int
    ) -> None:
        with pytest.raises(ValidationError):
            settings_factory(AUTH_CLEANUP_RETENTION_DAYS=days)

    @pytest.mark.parametrize("days", [1, 365])
    def test_the_bounds_themselves_are_accepted(
        self, settings_factory: SettingsFactory, days: int
    ) -> None:
        """Control: the rejections above are caused by the bound only."""
        assert (
            days
            == settings_factory(
                AUTH_CLEANUP_RETENTION_DAYS=days
            ).AUTH_CLEANUP_RETENTION_DAYS
        )


class TestAdminSessionSettings:
    def test_defaults(self, settings_factory: SettingsFactory) -> None:
        settings = settings_factory()

        assert (
            settings.ADMIN_SESSION_MAX_HOURS,
            settings.STEP_UP_MAX_AGE_MINUTES,
            settings.ADMIN_SESSION_IDLE_MINUTES,
            settings.ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES,
        ) == (8, 5, 10, 5)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("ADMIN_SESSION_MAX_HOURS", 0),
            ("ADMIN_SESSION_MAX_HOURS", 25),
            ("STEP_UP_MAX_AGE_MINUTES", 0),
            ("STEP_UP_MAX_AGE_MINUTES", 31),
        ],
    )
    def test_values_outside_the_bounds_are_rejected(
        self, settings_factory: SettingsFactory, name: str, value: int
    ) -> None:
        with pytest.raises(ValidationError, match=name):
            settings_factory(**{name: value})

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("ADMIN_SESSION_MAX_HOURS", 1),
            ("ADMIN_SESSION_MAX_HOURS", 24),
            ("STEP_UP_MAX_AGE_MINUTES", 1),
            ("STEP_UP_MAX_AGE_MINUTES", 30),
        ],
    )
    def test_the_bounds_themselves_are_accepted(
        self, settings_factory: SettingsFactory, name: str, value: int
    ) -> None:
        """Control: the rejections above are caused by the bound only."""
        assert getattr(settings_factory(**{name: value}), name) == value

    @pytest.mark.parametrize(("access", "idle"), [(5, 5), (10, 5)])
    def test_an_admin_token_outliving_the_idle_window_is_rejected(
        self, settings_factory: SettingsFactory, access: int, idle: int
    ) -> None:
        with pytest.raises(ValidationError, match="ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES"):
            settings_factory(
                ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES=access,
                ADMIN_SESSION_IDLE_MINUTES=idle,
            )

    def test_an_admin_token_just_inside_the_idle_window_is_accepted(
        self, settings_factory: SettingsFactory
    ) -> None:
        settings = settings_factory(
            ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES=4, ADMIN_SESSION_IDLE_MINUTES=5
        )

        assert settings.ADMIN_ACCESS_TOKEN_EXPIRE_MINUTES == 4

    def test_the_admin_audience_follows_jwt_audience(
        self, settings_factory: SettingsFactory
    ) -> None:
        assert settings_factory(JWT_AUDIENCE="shop-api").admin_audience == (
            "shop-api-admin"
        )


class TestSessionMaxLifetime:
    def test_default_is_ninety_days(self, settings_factory: SettingsFactory) -> None:
        assert settings_factory().SESSION_MAX_LIFETIME_DAYS == 90

    @pytest.mark.parametrize("days", [0, 366, -1])
    def test_values_outside_the_bounds_are_rejected(
        self, settings_factory: SettingsFactory, days: int
    ) -> None:
        with pytest.raises(ValidationError):
            settings_factory(
                SESSION_MAX_LIFETIME_DAYS=days, REFRESH_TOKEN_EXPIRE_DAYS=1
            )

    @pytest.mark.parametrize("days", [1, 365])
    def test_the_bounds_themselves_are_accepted(
        self, settings_factory: SettingsFactory, days: int
    ) -> None:
        """Control: the rejections above are caused by the bound only."""
        settings = settings_factory(
            SESSION_MAX_LIFETIME_DAYS=days, REFRESH_TOKEN_EXPIRE_DAYS=1
        )

        assert days == settings.SESSION_MAX_LIFETIME_DAYS

    def test_a_family_shorter_than_one_session_is_rejected(
        self, settings_factory: SettingsFactory
    ) -> None:
        with pytest.raises(ValidationError, match="SESSION_MAX_LIFETIME_DAYS"):
            settings_factory(SESSION_MAX_LIFETIME_DAYS=29, REFRESH_TOKEN_EXPIRE_DAYS=30)

    def test_a_family_as_long_as_one_session_is_accepted(
        self, settings_factory: SettingsFactory
    ) -> None:
        settings = settings_factory(
            SESSION_MAX_LIFETIME_DAYS=30, REFRESH_TOKEN_EXPIRE_DAYS=30
        )

        assert settings.SESSION_MAX_LIFETIME_DAYS == settings.REFRESH_TOKEN_EXPIRE_DAYS
