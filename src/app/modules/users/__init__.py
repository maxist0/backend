"""Built-in users module: the `User` entity, profile and the current user.

Other modules use the names in `__all__`; it depends on no other module.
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
