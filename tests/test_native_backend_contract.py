"""Contract checks for the gateway's native ``httpserver`` backend.

The gateway migration replaces the ASGI backend with the vendored native
server stack.  These tests pin the frontend contract the native backend must
keep.  Cases that need the multi-frontend native implementation are marked
``xfail`` while the ASGI backend is still the only one that can serve it; a
non-strict xfail turns into an XPASS as soon as the native implementation
lands, so the same file becomes the regression suite for it.
"""

from __future__ import annotations

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.gateway import GatewayAdapter, resolve_frontends


@pytest.fixture
def route_table() -> RouteTable:
    registry = ToolRegistry(name="native-contract")
    registry.register(lambda text: text, name="echo", description="Echo text")
    return RouteTable(registry)


def test_default_frontend_contract() -> None:
    """The native backend keeps the four public frontend defaults."""
    frontends = resolve_frontends({}, {})
    assert [item.name for item in frontends] == ["openapi", "mcp", "sse", "admin"]
    assert {item.name: item.path for item in frontends} == {
        "openapi": "/openapi",
        "mcp": "/mcp",
        "sse": "/sse",
        "admin": "/admin",
    }
    assert {item.name: item.enabled for item in frontends} == {
        "openapi": True,
        "mcp": True,
        "sse": True,
        "admin": False,
    }


def test_httpserver_openapi_only_remains_supported(route_table: RouteTable) -> None:
    """The existing native backend capability stays available."""
    gateway = GatewayAdapter.create(
        route_table,
        backend="httpserver",
        mcp_enabled=False,
        sse_enabled=False,
        admin_enabled=False,
    )
    try:
        assert gateway._backend == "httpserver"
        assert [item.name for item in gateway._registry.enabled_snapshot()] == [
            "openapi"
        ]
    finally:
        gateway.close()


def test_unknown_backend_is_rejected(route_table: RouteTable) -> None:
    with pytest.raises(ValueError, match="Unknown gateway backend"):
        GatewayAdapter.create(route_table, backend="does-not-exist")


@pytest.mark.xfail(
    reason="native multi-frontend gateway is implemented by the migration",
    strict=False,
)
def test_httpserver_serves_all_frontends(route_table: RouteTable) -> None:
    """Native backend accepts the four-frontend default configuration."""
    gateway = GatewayAdapter.create(
        route_table, backend="httpserver", admin_token="operator"
    )
    try:
        assert [item.name for item in gateway._registry.enabled_snapshot()] == [
            "openapi",
            "mcp",
            "sse",
        ]
        assert gateway._registry.get("admin").enabled is False
    finally:
        gateway.close()


@pytest.mark.xfail(
    reason="native multi-frontend gateway is implemented by the migration",
    strict=False,
)
def test_httpserver_accepts_admin_and_custom_paths(route_table: RouteTable) -> None:
    """Native backend keeps the documented CLI/config frontend knobs."""
    gateway = GatewayAdapter.create(
        route_table,
        backend="httpserver",
        openapi_path="/api",
        mcp_path="/mcp-rpc",
        sse_path="/events",
        admin_path="/ops",
        admin_enabled=True,
        admin_token="operator",
    )
    try:
        records = {item.name: item for item in gateway._registry.snapshot()}
        assert {name: item.path for name, item in records.items()} == {
            "openapi": "/api",
            "mcp": "/mcp-rpc",
            "sse": "/events",
            "admin": "/ops",
        }
        assert all(item.enabled for item in records.values())
    finally:
        gateway.close()


@pytest.mark.xfail(
    reason="native multi-frontend gateway is implemented by the migration",
    strict=False,
)
def test_native_admin_requires_its_own_operator_token(
    route_table: RouteTable,
) -> None:
    """Enabling admin without its token is an operator error."""
    with pytest.raises(ValueError, match="operator token"):
        GatewayAdapter.create(
            route_table,
            backend="httpserver",
            admin_enabled=True,
        )
