"""Optional-dependency helpers.

The server runs without the official MCP SDK.  Core's own MCP client (used to
register or preview an MCP *source*) still imports it, so those paths check
for it first and say how to install it.
"""

from __future__ import annotations

import importlib.util
from typing import Any

MCP_SDK_HINT = (
    "MCP sources need the official MCP SDK, which is an optional dependency: "
    "install it with `pip install 'toolregistry-server[mcp-sdk]'`"
)


class MissingOptionalDependency(ImportError):
    """An optional dependency a feature needs is not installed."""


def import_mcp_client() -> Any:
    """Return Core's ``MCPClient``.

    Raises:
        MissingOptionalDependency: When the official MCP SDK is not installed.
    """
    # Core's client module imports without the SDK and loads it only when it
    # connects, so test for the package itself.
    if importlib.util.find_spec("mcp") is None:
        raise MissingOptionalDependency(MCP_SDK_HINT)
    try:
        from toolregistry.integrations.mcp.client import MCPClient
    except ImportError as exc:
        raise MissingOptionalDependency(MCP_SDK_HINT) from exc
    return MCPClient
