"""The admin module's admin-plane declarations: the external tools.

The tools are code, not configuration: they change with a release, rarely,
and a change goes through review like any other.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AdminTool:
    """An external tool the admin panel lists and embeds in an iframe.

    Attributes:
        key: Stable key, `^[a-z][a-z0-9-]{0,31}$`; names the tool's page
            (`/admin/integrations/<key>`) and is unique in `TOOLS`.
        label: Display name, 1 to 64 characters.
        url: Absolute URL the panel embeds: https, or plain http to a
            loopback host only (`localhost`, `127.0.0.1`, `::1`).
        icon: Icon name of the frontend's icon set, `^[a-z0-9-]{1,40}$`.
    """

    key: str
    label: str
    url: str
    icon: str = "external-link"


TOOLS: tuple[AdminTool, ...] = ()
"""The tools holders of `admin:tool.read` see, in display order.

An app adds a tool as one more `AdminTool(key=..., label=..., url=...)`
entry. `tests/unit/modules/admin/test_tools.py` checks every entry.
"""
