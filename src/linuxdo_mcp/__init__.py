"""The MCP server and its version.

``mcp`` is exported lazily: the CLI has to write ``LINUXDO_SITE`` before
``server.py`` is imported, because that module resolves the site at import time and
builds every tool description from it. An eager re-export here would freeze the
site before the command line is parsed.
"""

from __future__ import annotations

from typing import Any

from linuxdo_mcp.version import __version__

__all__ = ["__version__", "mcp"]


def __getattr__(name: str) -> Any:
    if name == "mcp":
        from linuxdo_mcp.server import mcp

        return mcp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
