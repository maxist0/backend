"""Built-in auth module: credentials, sessions, email tokens and the audit log.

It depends on the users module; see `documentation/authentication.md`.
"""

from app.core import AdminContribution, Module
from app.modules.auth import models, tasks
from app.modules.auth.admin import VIEWS
from app.modules.auth.router import router

module = Module(
    name="auth",
    router=router,
    models=models,
    tasks=tasks,
    # Without it no one can sign in, the admin included.
    can_disable=False,
    admin=AdminContribution(views=VIEWS),
)

__all__ = ["module"]
