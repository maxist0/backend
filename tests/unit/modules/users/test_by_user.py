"""`by_user` resolves the strict `CurrentUser`, so a restricted session is refused.

A route whose only use of the user is its rate-limit key must still answer
a pending forced password change with 403, before the count and before a
replay of the idempotency guard.
"""

from collections.abc import Callable, Iterator

from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant

from app.modules.users import by_user
from app.modules.users.dependencies import (
    by_user_allow_password_change,
    get_current_user,
    get_current_user_allow_password_change,
)


def _calls(dependant: Dependant) -> Iterator[Callable[..., object]]:
    for sub in dependant.dependencies:
        if sub.call is not None:
            yield sub.call
        yield from _calls(sub)


def test_by_user_depends_on_the_strict_current_user() -> None:
    calls = set(_calls(get_dependant(path="", call=by_user)))

    assert get_current_user in calls


def test_the_password_change_key_skips_the_restriction() -> None:
    calls = set(_calls(get_dependant(path="", call=by_user_allow_password_change)))

    assert get_current_user_allow_password_change in calls
    assert get_current_user not in calls
