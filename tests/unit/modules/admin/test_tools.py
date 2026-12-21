"""The declared external tools: every entry is one the admin panel can show."""

import re
from collections.abc import Sequence
from urllib.parse import urlsplit

import pytest

from app.modules.admin.admin import TOOLS, AdminTool

_KEY = re.compile(r"[a-z][a-z0-9-]{0,31}")
_ICON = re.compile(r"[a-z0-9-]{1,40}")
_LABEL_MAX = 64
# Plain http only to the developer's own machine; anything else is framed
# in the panel and must not be open to a network attacker.
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


def tool_problems(tools: Sequence[AdminTool]) -> list[str]:
    """What is wrong with the declarations, by key and field, never the URL."""
    problems: list[str] = []
    seen: set[str] = set()
    for index, tool in enumerate(tools):
        name = f"tool {index}"
        if not _KEY.fullmatch(tool.key):
            problems.append(f"{name}: key")
        elif tool.key in seen:
            problems.append(f"{name}: repeated key {tool.key}")
        seen.add(tool.key)
        if not 1 <= len(tool.label) <= _LABEL_MAX:
            problems.append(f"{name}: label")
        if not _ICON.fullmatch(tool.icon):
            problems.append(f"{name}: icon")
        parts = urlsplit(tool.url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or any(char.isspace() for char in tool.url)
            or (parts.scheme == "http" and parts.hostname not in _LOOPBACK)
        ):
            problems.append(f"{name}: url")
    return problems


GOOD = AdminTool(key="grafana", label="Grafana", url="https://grafana.example.com")


def test_the_declared_tools_are_valid() -> None:
    assert tool_problems(TOOLS) == []


def test_valid_samples_pass() -> None:
    """Control: the checker accepts what the panel can show."""
    tools = (
        GOOD,
        AdminTool(
            key="a" + "b" * 31,
            label="x" * _LABEL_MAX,
            url="http://localhost:3000/d/home?orgId=1",
            icon="logo-grafana",
        ),
        AdminTool(key="s-1", label="S", url="https://[::1]:8443/"),
        AdminTool(key="local-v4", label="L", url="http://127.0.0.1:9090/graph"),
        AdminTool(key="local-v6", label="L", url="http://[::1]:3000"),
    )

    assert tool_problems(tools) == []


@pytest.mark.parametrize(
    ("tool", "problem"),
    [
        (AdminTool(key="", label="G", url=GOOD.url), "key"),
        (AdminTool(key="Grafana", label="G", url=GOOD.url), "key"),
        (AdminTool(key="1grafana", label="G", url=GOOD.url), "key"),
        (AdminTool(key="-grafana", label="G", url=GOOD.url), "key"),
        (AdminTool(key="gra/fana", label="G", url=GOOD.url), "key"),
        (AdminTool(key="a" * 33, label="G", url=GOOD.url), "key"),
        (AdminTool(key="g", label="", url=GOOD.url), "label"),
        (AdminTool(key="g", label="x" * 65, url=GOOD.url), "label"),
        (AdminTool(key="g", label="G", url=GOOD.url, icon=""), "icon"),
        (AdminTool(key="g", label="G", url=GOOD.url, icon="Logo"), "icon"),
        (AdminTool(key="g", label="G", url=GOOD.url, icon="a" * 41), "icon"),
        (AdminTool(key="g", label="G", url="grafana.example.com"), "url"),
        (AdminTool(key="g", label="G", url="/grafana"), "url"),
        (AdminTool(key="g", label="G", url="ftp://g.example.com"), "url"),
        (AdminTool(key="g", label="G", url="javascript:alert(1)"), "url"),
        (AdminTool(key="g", label="G", url="https://"), "url"),
        (AdminTool(key="g", label="G", url="https://u:p@g.example.com"), "url"),
        (AdminTool(key="g", label="G", url="https://g.example.com/a b"), "url"),
        (AdminTool(key="g", label="G", url="http://g.example.com"), "url"),
        (AdminTool(key="g", label="G", url="http://10.0.0.5:3000/"), "url"),
        (AdminTool(key="g", label="G", url="http://localhost.example.com"), "url"),
    ],
)
def test_a_bad_field_is_reported(tool: AdminTool, problem: str) -> None:
    assert tool_problems((tool,)) == [f"tool 0: {problem}"]


def test_a_repeated_key_is_reported() -> None:
    other = AdminTool(key="grafana", label="Other", url="https://other.example.com")

    assert tool_problems((GOOD, other)) == ["tool 1: repeated key grafana"]


def test_a_tool_cannot_be_changed() -> None:
    with pytest.raises(AttributeError):
        GOOD.label = "Other"  # ty: ignore[invalid-assignment]  # frozen on purpose


def test_the_icon_defaults_to_an_external_link() -> None:
    assert GOOD.icon == "external-link"
