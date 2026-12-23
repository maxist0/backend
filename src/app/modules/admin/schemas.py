"""Response models of the admin manifest."""

from pydantic import BaseModel, Field


class AdminNavItemResponse(BaseModel):
    """One entry of the admin sidebar."""

    label_key: str = Field(description="Translation key of the label.")
    route: str = Field(description="Route of the page in the admin panel.")
    icon: str = Field(description="Icon name of the frontend's icon set.")
    permission: str = Field(description="The platform permission the entry needs.")
    badge: str | None = Field(
        description="Path of a GET route below the API prefix that answers "
        "`{count, tone}`; the panel polls it and shows the count. `null`: no badge."
    )


class AdminToolResponse(BaseModel):
    """An external tool the admin panel links to and embeds."""

    key: str = Field(description="Stable key; names the tool's page.")
    label: str = Field(description="Display name.")
    url: str = Field(description="Absolute http(s) URL of the tool, as declared.")
    icon: str = Field(description="Icon name of the frontend's icon set.")


class AdminManifestResponse(BaseModel):
    """What the admin panel shows the caller right now."""

    modules: list[str] = Field(
        description="Registered modules that are switched on, in registration order."
    )
    nav: list[AdminNavItemResponse] = Field(
        description="Sidebar entries of those modules the caller may see."
    )
    tools: list[AdminToolResponse] = Field(
        description="External tools; empty without `admin:tool.read`."
    )
