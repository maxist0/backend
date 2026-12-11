"""The audit module: the admin views of the audit trail.

The trail itself (tables, writer, sealer, retention) is core
(`app.core.audit`), because every module writes to it. This module adds what
people look at: today the sqladmin views, with roadmap M2.3 the search API
and the chain status. See documentation/audit.md.
"""

from app.core import AdminContribution, Module
from app.modules.audit.admin import VIEWS
from app.modules.audit.router import router

module = Module(
    name="audit",
    router=router,
    admin=AdminContribution(views=VIEWS),
)

__all__ = ["module"]
