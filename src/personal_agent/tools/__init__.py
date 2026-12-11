"""Tools exposed to the model."""

from __future__ import annotations

from typing import Any

from .bash import BASH_TOOL_SPEC, BashTool
from .edit import EDIT_TOOL_SPEC, EditTool
from .pwsh import PWSH_TOOL_SPEC, PwshTool
from .read import READ_TOOL_SPEC, ReadTool
from .web_fetch import WEB_FETCH_TOOL_SPEC, WebFetchTool
from .web_search import WEB_SEARCH_TOOL_SPEC, WebSearchTool
from .write import WRITE_TOOL_SPEC, WriteTool

BASE_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    BASH_TOOL_SPEC,
    PWSH_TOOL_SPEC,
    READ_TOOL_SPEC,
    WRITE_TOOL_SPEC,
    EDIT_TOOL_SPEC,
)

WEB_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    WEB_SEARCH_TOOL_SPEC,
    WEB_FETCH_TOOL_SPEC,
)

TOOL_SPECS: tuple[dict[str, Any], ...] = BASE_TOOL_SPECS + WEB_TOOL_SPECS


def get_tool_specs(web_enabled: bool = True) -> tuple[dict[str, Any], ...]:
    """Return active tool specifications for online or offline mode."""
    return TOOL_SPECS if web_enabled else BASE_TOOL_SPECS


__all__ = [
    "BASE_TOOL_SPECS",
    "BASH_TOOL_SPEC",
    "EDIT_TOOL_SPEC",
    "PWSH_TOOL_SPEC",
    "READ_TOOL_SPEC",
    "TOOL_SPECS",
    "WEB_FETCH_TOOL_SPEC",
    "WEB_SEARCH_TOOL_SPEC",
    "WEB_TOOL_SPECS",
    "WRITE_TOOL_SPEC",
    "BashTool",
    "EditTool",
    "PwshTool",
    "ReadTool",
    "WebFetchTool",
    "WebSearchTool",
    "WriteTool",
    "get_tool_specs",
]
