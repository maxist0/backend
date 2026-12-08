"""Built-in users module: the `User` entity, profile and the current user.

Other modules depend on it through `CurrentUser`, `OptionalUser`, `User`,
the rate-limit key `by_user`, the route marker `Idempotent` and the error
`PasswordChangeRequiredError`, which routes with `CurrentUser` list in their
responses. It depends on no other module.
"""

from app.core import Module
from app.modules.users import models
from app.modules.users.dependencies import (
    CurrentUser,
    Idempotent,
    OptionalUser,
    by_user,
)
from app.modules.users.errors import PasswordChangeRequiredError
from app.modules.users.models import User
from app.modules.users.router import router

module = Module(name="users", router=router, models=models)

__all__ = [
    "CurrentUser",
    "Idempotent",
    "OptionalUser",
    "PasswordChangeRequiredError",
    "User",
    "by_user",
    "module",
]
