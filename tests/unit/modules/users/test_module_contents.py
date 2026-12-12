"""The users module is registered and declares its tables and tasks."""

from app.modules import MODULES
from app.modules.users import module
from tests.helpers import declared_tasks, module_tables

# Queued messages carry these names; renaming one strands messages in Redis.
TASK_NAMES = [
    "users.cleanup",
    "users.send_account_locked_notice",
    "users.send_email_change_requested_notice",
    "users.send_mfa_disabled_notice",
    "users.send_mfa_enabled_notice",
    "users.send_token_email",
]


def test_the_module_is_registered() -> None:
    assert module in MODULES


def test_declares_its_tables() -> None:
    assert module_tables(module) == {
        "email_tokens",
        "mfa_methods",
        "mfa_recovery_codes",
        "password_credentials",
        "sessions",
        "users",
    }


def test_declares_its_tasks_under_stable_names() -> None:
    assert sorted(t.task_name for t in declared_tasks(module.tasks)) == TASK_NAMES
