"""The kill switch at the edges of a module: its routes and its tasks.

`create_app()` puts `module_guard` on the public router of every module that
can be disabled; the task side is `task_enabled` in `state`, which
`install_runtime` hands to `app.core.task`. A module writes nothing for
either. See documentation/runtime-config.md#kill-switches.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends

from app.core.errors import AppError
from app.core.runtime.state import module_enabled


class ModuleDisabledError(AppError):
    """503: an operator switched the module off; it may come back any time."""

    status = 503
    code = "module_disabled"
    detail = "This part of the service is switched off for now."


def module_guard(module: str) -> Any:  # noqa: ANN401 - FastAPI's `Depends()` returns Any
    """A router dependency that answers 503 `module_disabled` while `module` is off.

    A router-level dependency runs before the route's own, so a switched-off
    module counts no rate limit and replays no idempotent response.
    """
    return Depends(_check(module))


def _check(module: str) -> Callable[[], Awaitable[None]]:
    async def module_is_enabled() -> None:
        if not module_enabled(module):
            raise ModuleDisabledError

    return module_is_enabled
