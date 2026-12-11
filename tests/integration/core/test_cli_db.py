"""`python -m app.cli db ...`: bootstrap, migrate, check and setup.

The harness itself runs `bootstrap` (conftest `postgres_container`), so every
integration test already depends on it; these tests cover what the harness
does not: a new database, a password change, drift, the superuser's password
and the real command line.
"""

import getpass
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import OperationalError
from testcontainers.community.postgres import PostgresContainer

from app import cli
from app.cli.db import bootstrap, superuser_url
from app.core.health import migration_scripts
from tests.helpers import (
    BACKEND_DIR,
    container_database,
    container_database_settings,
)


class _Terminal:
    """A stdin that is a terminal, so the CLI may prompt."""

    def isatty(self) -> bool:
        return True


def _superuser(container: PostgresContainer) -> URL:
    return make_url(container.get_connection_url())


@pytest.fixture
def new_database(superuser_engine: Engine) -> Iterator[str]:
    """A database name nobody has created; dropped after the test if it was."""
    name = f"setup_{uuid.uuid4().hex[:12]}"
    yield name
    with superuser_engine.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def test_check_passes_after_bootstrap_and_migrate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["db", "check"]) == 0

    out = capsys.readouterr().out
    assert "FAIL" not in out
    assert "OK   role app_rw" in out
    assert f"OK   revision {next(iter(migration_scripts().heads))} is the head" in out


def test_check_names_a_lost_role_setting(
    superuser_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    with superuser_engine.connect() as conn:
        conn.execute(text("ALTER ROLE app_rw RESET statement_timeout"))
    try:
        assert cli.main(["db", "check"]) == 1
    finally:
        with superuser_engine.connect() as conn:
            conn.execute(text("ALTER ROLE app_rw SET statement_timeout = '30s'"))

    assert "FAIL role app_rw lacks statement_timeout=30s" in capsys.readouterr().out


def test_check_names_tables_of_another_owner_without_crashing(
    superuser_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    """A database migrated as the superuser, before the roles existed."""
    with superuser_engine.connect() as conn:
        conn.execute(text("CREATE TABLE public.legacy_probe (id int)"))
        conn.execute(text("ALTER TABLE alembic_version OWNER TO CURRENT_USER"))
        conn.execute(text("REVOKE ALL ON alembic_version FROM app_owner"))
    try:
        assert cli.main(["db", "check"]) == 1
    finally:
        with superuser_engine.connect() as conn:
            conn.execute(text("DROP TABLE public.legacy_probe"))
            conn.execute(text("ALTER TABLE alembic_version OWNER TO app_owner"))

    out = capsys.readouterr().out
    assert "FAIL objects in public owned by others (2 by " in out
    assert "FAIL revision unreadable: app_owner may not read alembic_version" in out


def test_check_names_a_login_that_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DB_READONLY_PASSWORD", "wrong")

    assert cli.main(["db", "check"]) == 1
    assert "FAIL login app_ro:" in capsys.readouterr().out


def test_bootstrap_sets_a_changed_password_as_scram_verifier(
    postgres_container: PostgresContainer, superuser_engine: Engine
) -> None:
    harness = container_database_settings(postgres_container)
    rotated = harness.model_copy(update={"DB_APP_PASSWORD": SecretStr("rotated-pw")})
    new = create_engine(rotated.database_url())
    old = create_engine(harness.database_url())
    try:
        bootstrap(_superuser(postgres_container), rotated)

        with superuser_engine.connect() as conn:
            stored = str(
                conn.execute(
                    text("SELECT rolpassword FROM pg_authid WHERE rolname = 'app_rw'")
                ).scalar_one()
            )
        assert stored.startswith("SCRAM-SHA-256$")
        assert "rotated-pw" not in stored
        with new.connect() as conn:
            assert conn.execute(text("SELECT current_user")).scalar() == "app_rw"
        with (
            pytest.raises(OperationalError, match="password authentication failed"),
            old.connect(),
        ):
            pass
    finally:
        new.dispose()
        old.dispose()
        bootstrap(_superuser(postgres_container), harness)


def test_setup_creates_and_migrates_a_new_database(
    postgres_container: PostgresContainer,
    new_database: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real command line: `--env`, `--superuser`, PGPASSWORD, Alembic's ini."""
    superuser = _superuser(postgres_container)
    variables = {
        **container_database(postgres_container),
        "DB_NAME": new_database,
        "PGPASSWORD": str(superuser.password),
    }
    environment = {**os.environ, **variables}
    del environment["ENVIRONMENT"]

    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli",
            "--env",
            "unittest",
            "db",
            "setup",
            "--superuser",
            str(superuser.username),
        ],
        cwd=BACKEND_DIR,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.returncode == 0, done.stderr
    assert f"OK database {new_database} created, owner app_owner" in done.stdout
    assert "OK migrated to head" in done.stdout
    assert f"unittest: bootstrap as postgresql+psycopg://{superuser.username}@" in (
        done.stdout
    )
    assert "unittest: migrate as postgresql+psycopg://app_owner:***@" in done.stdout
    for name, value in variables.items():
        if name.endswith("_PASSWORD"):
            assert value not in done.stdout + done.stderr, name

    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["db", "check"]) == 0
    capsys.readouterr()
    # Again on a set-up database: nothing to create, nothing fails.
    assert cli.main(["db", "bootstrap", "--superuser", str(superuser.username)]) == 0
    assert f"OK database {new_database} exists" in capsys.readouterr().out


def test_the_superuser_password_is_asked_for_on_a_terminal(
    postgres_container: PostgresContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    superuser = _superuser(postgres_container)
    settings = container_database_settings(postgres_container)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    prompts: list[str] = []

    def _typed(prompt: str) -> str:
        prompts.append(prompt)
        return str(superuser.password)

    monkeypatch.setattr(getpass, "getpass", _typed)

    with pytest.raises(psycopg.OperationalError, match="password"):
        superuser_url(str(superuser.username), settings)
    assert prompts == [], "no prompt without a terminal"

    monkeypatch.setattr(sys, "stdin", _Terminal())
    url = superuser_url(str(superuser.username), settings)

    assert prompts == [f"Password of {superuser.username}: "]
    assert url.password == superuser.password
    assert url.database == "postgres"
