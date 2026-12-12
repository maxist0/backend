"""The `superadmin` command group of the CLI: its arguments and their refusals."""

import pytest

from app.cli import _parser
from app.cli import superadmin as commands


def test_set_takes_an_email_and_an_optional_reason() -> None:
    args = _parser().parse_args(
        ["superadmin", "set", "alice@example.com", "--reason", "first operator"]
    )

    assert (args.email, args.reason) == ("alice@example.com", "first operator")
    assert args.run is commands._set  # noqa: SLF001 - the command the group binds


def test_unset_takes_an_email_and_an_optional_reason() -> None:
    args = _parser().parse_args(["superadmin", "unset", "alice@example.com"])

    assert (args.email, args.reason) == ("alice@example.com", None)
    assert args.run is commands._unset  # noqa: SLF001 - the command the group binds


@pytest.mark.parametrize(
    "argv",
    [
        ["superadmin"],
        ["superadmin", "set"],
        ["superadmin", "unset"],
        ["superadmin", "grant", "a@b.c"],
    ],
    ids=["no-command", "set-without-email", "unset-without-email", "unknown-command"],
)
def test_an_incomplete_command_is_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_:
        _parser().parse_args(argv)

    assert exit_.value.code == 2
    assert capsys.readouterr().err
