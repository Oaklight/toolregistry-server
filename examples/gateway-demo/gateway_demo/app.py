"""Build the native four-frontend gateway demo.

The demo uses :class:`toolregistry_server.gateway.GatewayAdapter` directly:
OpenAPI, MCP streamable HTTP, legacy MCP SSE, and the operator admin panel
share one listener and one route table. No ASGI server is involved.
"""

from __future__ import annotations

import os
from typing import Any

from toolregistry_server import RouteTable
from toolregistry_server.gateway import GatewayAdapter

from . import __version__
from .registry import build_registry


def create_app(**overrides: Any) -> GatewayAdapter:
    """Build a configured native gateway without starting its listener.

    Args:
        **overrides: Gateway constructor options. Environment variables supply
            the demo defaults for host, port, key database, and operator token.

    Returns:
        The configured gateway adapter. Call ``run()`` or ``run_async()`` to
        serve OpenAPI, MCP streamable HTTP, MCP SSE, and admin.
    """
    registry, _tool_source = build_registry()
    options: dict[str, Any] = {
        "host": os.environ.get("GATEWAY_HOST", "0.0.0.0"),
        "port": int(os.environ.get("GATEWAY_PORT", "8000")),
        "keys_db": os.environ.get("GATEWAY_KEYS_FILE", "keys.db"),
        "admin_token": os.environ.get("GATEWAY_ADMIN_TOKEN") or None,
        "admin_enabled": True,
        "write_config": False,
    }
    options.update(overrides)
    return GatewayAdapter.create(RouteTable(registry), **options)


__all__ = ["create_app", "__version__"]
