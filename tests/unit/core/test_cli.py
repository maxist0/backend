"""`python -m app.cli`: the environment choice and the `db` password rules."""

import os

import pytest

from app import cli
from app.cli.db import refuse_public_passwords
from app.cli.setting import parse_value
from app.core import RuntimeSetting
from app.core.config import ConfigurationError, DatabaseSettings
from app.core.runtime import RuntimeConfigError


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


_INT = RuntimeSetting(name="notes.days", description="probe", default=7)
_FLOAT = RuntimeSetting(name="notes.ratio", description="probe", default=0.5)
_BOOL = RuntimeSetting(name="notes.public", description="probe", default=False)
_STR = RuntimeSetting(name="notes.sort", description="probe", default="newest")


@pytest.mark.parametrize(
    ("declaration", "text", "expected"),
    [
        (_INT, "42", 42),
        (_FLOAT, "2", 2.0),
        (_BOOL, "On", True),
        (_BOOL, "0", False),
        (_STR, "oldest", "oldest"),
    ],
)
def test_a_setting_value_is_read_as_the_declared_type(
    declaration: RuntimeSetting, text: str, expected: object
) -> None:
    value = parse_value(declaration, text)

    assert value == expected
    assert type(value) is type(expected)


@pytest.mark.parametrize(
    ("declaration", "text"),
    [(_INT, "4.5"), (_FLOAT, "half"), (_BOOL, "maybe")],
)
def test_a_value_of_another_type_names_the_setting(
    declaration: RuntimeSetting, text: str
) -> None:
    with pytest.raises(RuntimeConfigError, match=f"{declaration.name} takes"):
        parse_value(declaration, text)


@pytest.mark.parametrize(
    "args",
    [
        ["log-level", "set", "audit", "DEBUG", "--reason", "why"],
        ["flag", "clear", "notes.pinning", "--reason", "why"],
        ["setting", "reset", "notes.max_length", "--reason", "why"],
        ["flag", "set", "notes.pinning", "on", "--reason-category", "curiosity"],
    ],
    ids=["text-without-category", "flag", "setting", "unknown-category"],
)
def test_a_reason_needs_a_known_category(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A usage error before any connection, so no database is needed."""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--env", "unittest", *args])

    assert stopped.value.code == 2
    assert "--reason" in capsys.readouterr().err


def test_the_superadmin_reason_needs_no_category() -> None:
    """`superadmin` has its own `--reason`, stored in the role's history."""
    args = cli._parser().parse_args(  # noqa: SLF001 - the parser alone, without running
        ["superadmin", "set", "a@example.com", "--reason", "why"]
    )

    assert args.reason == "why"
    assert not hasattr(args, "reason_category")
