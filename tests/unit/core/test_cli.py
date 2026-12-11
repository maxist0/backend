"""`python -m app.cli`: the environment choice and the `db` password rules."""

import os

import pytest

from app import cli
from app.cli.db import refuse_public_passwords
from app.core.config import ConfigurationError, DatabaseSettings


@pytest.fixture(autouse=True)
def _public_role_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner and read-only on their public defaults; the harness may set others."""
    monkeypatch.delenv("DB_OWNER_PASSWORD", raising=False)
    monkeypatch.delenv("DB_READONLY_PASSWORD", raising=False)


def test_without_an_environment_the_cli_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ENVIRONMENT")

    with pytest.raises(SystemExit) as stopped:
        cli.main(["db", "check"])

    assert stopped.value.code == 2
    assert "pass --env" in capsys.readouterr().err


def test_an_unknown_env_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--env", "staging", "db", "check"])

    assert stopped.value.code == 2


def test_env_sets_the_environment_and_prod_refuses_public_passwords(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stops before any connection, so no database is needed."""
    monkeypatch.setenv("ENVIRONMENT", "unittest")

    assert cli.main(["--env", "prod", "db", "bootstrap"]) == 2

    assert os.environ["ENVIRONMENT"] == "prod"
    assert (
        "DB_OWNER_PASSWORD, DB_READONLY_PASSWORD: the public dev password"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("environment", ["dev", "unittest"])
def test_dev_environments_allow_the_public_passwords(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setenv("ENVIRONMENT", environment)

    refuse_public_passwords(
        DatabaseSettings.model_validate({"DB_APP_PASSWORD": "app_rw"})
    )


def test_strong_passwords_pass_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "prod")
    settings = DatabaseSettings.model_validate(
        {
            "DB_APP_PASSWORD": "a" * 32,
            "DB_OWNER_PASSWORD": "o" * 32,
            "DB_READONLY_PASSWORD": "r" * 32,
        }
    )

    refuse_public_passwords(settings)


def test_an_empty_password_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DB_READONLY_PASSWORD", "")

    assert cli.main(["db", "check"]) == 2
    assert "DB_READONLY_PASSWORD is empty" in capsys.readouterr().err


def test_refusal_names_only_the_public_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "stage")
    settings = DatabaseSettings.model_validate(
        {"DB_APP_PASSWORD": "app_rw", "DB_OWNER_PASSWORD": "o" * 32}
    )

    with pytest.raises(
        ConfigurationError, match=r"^DB_APP_PASSWORD, DB_READONLY_PASSWORD:"
    ):
        refuse_public_passwords(settings)
