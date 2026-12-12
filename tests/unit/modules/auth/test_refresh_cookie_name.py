"""The refresh cookie's name follows the transport of the environment."""

import pytest

from app.modules.auth.dependencies import refresh_cookie_name
from tests.helpers import STRONG_TOTP_ENCRYPTION_KEY, SettingsFactory

GUARDED = {
    "JWT_SECRET_KEY": "k" * 48,
    "FRONTEND_URL": "https://app.example.com",
    "CORS_ORIGINS": ["https://app.example.com"],
    "JWT_ISSUER": "https://api.example.com",
    "JWT_AUDIENCE": "https://api.example.com",
    "TOTP_ENCRYPTION_KEY": STRONG_TOTP_ENCRYPTION_KEY,
    "ADMIN_ENABLED": False,
}


@pytest.mark.parametrize("environment", ["dev", "unittest"])
def test_plain_http_environments_keep_the_plain_name(
    settings_factory: SettingsFactory, environment: str
) -> None:
    settings = settings_factory(ENVIRONMENT=environment)

    assert settings.plain_http_allowed is True
    assert refresh_cookie_name(settings) == "refresh_token"


@pytest.mark.parametrize("environment", ["test", "stage", "prod"])
def test_https_environments_use_the_secure_prefix(
    settings_factory: SettingsFactory, environment: str
) -> None:
    settings = settings_factory(ENVIRONMENT=environment, **GUARDED)

    assert settings.plain_http_allowed is False
    assert refresh_cookie_name(settings) == "__Secure-refresh_token"
