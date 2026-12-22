"""The refresh cookie: name, attributes and lifetime, set and deleted alike.

Behind https (every environment but dev and unittest) the cookie is
`__Secure-refresh_token` with `Secure`; a deletion must carry the same
attributes, or the browser keeps the cookie. `Max-Age` is the remaining
life of the refresh token's session, capped by its family's end.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.core import Settings, get_settings
from app.core.config import Environment
from tests.helpers import Db, app_of, declared_default, login, register_ok

REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
SECURE_NAME = "__Secure-refresh_token"


def _cookie(response: Response) -> tuple[str, str, dict[str, str]]:
    """Name, value and lower-case attributes of the response's `Set-Cookie`."""
    first, *attributes = response.headers["set-cookie"].split(";")
    name, _, value = first.strip().partition("=")
    parsed: dict[str, str] = {}
    for attribute in attributes:
        key, _, attribute_value = attribute.strip().partition("=")
        parsed[key.lower()] = attribute_value.lower()
    return name, value, parsed


def _attributes_without_lifetime(attributes: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in attributes.items() if k not in {"max-age", "expires"}}


@pytest.fixture
def behind_https(client: TestClient) -> Iterator[TestClient]:
    """The client as a browser on an https page of a `stage` deployment.

    The routes read `ENVIRONMENT` through `SettingsDep`; `model_copy` skips
    the startup guard, which is not under test here.
    """
    stage: Settings = get_settings().model_copy(
        update={"ENVIRONMENT": Environment.STAGE}
    )
    app_of(client).dependency_overrides[get_settings] = lambda: stage
    client.base_url = "https://testserver"
    try:
        yield client
    finally:
        app_of(client).dependency_overrides.clear()
        client.base_url = "http://testserver"


@pytest.mark.usefixtures("captured_emails")
class TestOverPlainHttp:
    def test_login_sets_a_strict_http_only_cookie_living_as_long_as_its_token(
        self, client: TestClient
    ) -> None:
        register_ok(client, username="alice")

        name, value, attributes = _cookie(login(client, username="alice"))

        assert name == "refresh_token"
        assert value
        assert attributes["path"] == "/api/v1/auth"
        assert attributes["samesite"] == "strict"
        assert "httponly" in attributes
        assert "secure" not in attributes, "plain http in dev and unittest"
        days = declared_default("auth.refresh_token_expire_days")
        assert type(days) is int
        lifetime = days * 86_400
        assert lifetime - 5 <= int(attributes["max-age"]) <= lifetime

    def test_max_age_ends_with_the_session_family(
        self, client: TestClient, db: Db
    ) -> None:
        register_ok(client, username="alice")
        login(client, username="alice")
        db.execute(
            "UPDATE sessions SET expires_at = now() + interval '1 hour', "
            "family_expires_at = now() + interval '1 hour'"
        )

        r = client.post(REFRESH)

        assert r.status_code == 200
        _, _, attributes = _cookie(r)
        assert 3_590 <= int(attributes["max-age"]) <= 3_600

    def test_logout_deletes_with_the_attributes_of_the_set_cookie(
        self, client: TestClient
    ) -> None:
        register_ok(client, username="alice")
        _, _, set_attributes = _cookie(login(client, username="alice"))

        name, value, attributes = _cookie(client.post(LOGOUT))

        assert (name, value) == ("refresh_token", '""')
        assert attributes["max-age"] == "0"
        assert _attributes_without_lifetime(attributes) == (
            _attributes_without_lifetime(set_attributes)
        )

    def test_a_refused_refresh_deletes_with_the_same_attributes(
        self, client: TestClient
    ) -> None:
        register_ok(client, username="alice")
        _, _, set_attributes = _cookie(login(client, username="alice"))

        r = client.post(REFRESH, headers={"Cookie": "refresh_token=unknown"})

        assert r.status_code == 401
        name, _, attributes = _cookie(r)
        assert name == "refresh_token"
        assert _attributes_without_lifetime(attributes) == (
            _attributes_without_lifetime(set_attributes)
        )


@pytest.mark.usefixtures("captured_emails")
class TestBehindHttps:
    def test_the_cookie_is_prefixed_and_secure_through_login_refresh_and_logout(
        self, behind_https: TestClient
    ) -> None:
        client = behind_https
        register_ok(client, username="alice")

        name, _, attributes = _cookie(login(client, username="alice"))
        assert name == SECURE_NAME
        assert "secure" in attributes
        assert attributes["samesite"] == "strict"

        refreshed = client.post(REFRESH)
        assert refreshed.status_code == 200, refreshed.text
        assert _cookie(refreshed)[0] == SECURE_NAME

        name, value, deleted = _cookie(client.post(LOGOUT))
        assert (name, value) == (SECURE_NAME, '""')
        assert _attributes_without_lifetime(deleted) == (
            _attributes_without_lifetime(attributes)
        )

    def test_the_plain_cookie_name_is_ignored(self, behind_https: TestClient) -> None:
        """No transition: a cookie under the old name is never read."""
        client = behind_https
        register_ok(client, username="alice")
        login(client, username="alice")
        token = client.cookies.get(SECURE_NAME)
        client.cookies.clear()

        r = client.post(REFRESH, headers={"Cookie": f"refresh_token={token}"})

        assert r.status_code == 401
        assert r.json()["code"] == "invalid_refresh_token"

    def test_a_refused_refresh_deletes_the_prefixed_cookie_securely(
        self, behind_https: TestClient
    ) -> None:
        r = behind_https.post(REFRESH, headers={"Cookie": f"{SECURE_NAME}=unknown"})

        assert r.status_code == 401
        name, _, attributes = _cookie(r)
        assert name == SECURE_NAME
        assert "secure" in attributes
