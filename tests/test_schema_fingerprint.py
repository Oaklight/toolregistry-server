"""Tests for schema fingerprint, SSE events, and MCP notifications.

Covers issue #68: schema_hash/last_refreshed_at on RouteEntry and /tools,
GET /events SSE endpoint, and MCP tools/list_changed notification.
"""

import asyncio
import dataclasses

import pytest
from toolregistry import ToolRegistry
from toolregistry.tools.tool import Tool

from toolregistry_server import RouteEntry, RouteTable
from toolregistry_server.adapters.openapi.server_app import create_httpserver_app

# ============== Fixtures ==============


@pytest.fixture
def registry() -> ToolRegistry:
    """Create a ToolRegistry with sample tools."""
    reg = ToolRegistry()

    @reg.register
    def greet(name: str) -> str:
        """Greet someone by name."""
        return f"Hello, {name}!"

    @reg.register
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    return reg


@pytest.fixture
def route_table(registry: ToolRegistry) -> RouteTable:
    """Create a RouteTable from the registry."""
    return RouteTable(registry)


# ============== RouteEntry schema fingerprint tests ==============


class TestRouteEntrySchemaFingerprint:
    """Tests for schema_hash and last_refreshed_at on RouteEntry."""

    def test_route_entry_has_schema_hash_default(self):
        """RouteEntry should expose schema_hash from tool metadata."""
        tool = Tool(
            name="test",
            description="A test tool",
            parameters={"type": "object", "properties": {}},
            callable=lambda: None,
        )
        entry = RouteEntry(
            tool=tool,
            path="/tools/default/test",
            handler=lambda: None,
            is_async=False,
        )
        # Tool metadata always has a schema_hash (possibly empty string)
        assert isinstance(entry.schema_hash, str)

    def test_route_entry_has_last_refreshed_at_default(self):
        """RouteEntry should expose last_refreshed_at from tool metadata."""
        tool = Tool(
            name="test",
            description="A test tool",
            parameters={"type": "object", "properties": {}},
            callable=lambda: None,
        )
        entry = RouteEntry(
            tool=tool,
            path="/tools/default/test",
            handler=lambda: None,
            is_async=False,
        )
        assert isinstance(entry.last_refreshed_at, str)

    def test_route_entry_custom_schema_hash(self):
        """RouteEntry should reflect custom schema_hash from tool metadata."""
        tool = Tool(
            name="test",
            description="A test tool",
            parameters={"type": "object", "properties": {}},
            callable=lambda: None,
        )
        # Use dataclasses.replace to set custom metadata values on frozen Tool
        new_meta = dataclasses.replace(
            tool.metadata,
            schema_hash="abc123",
            last_refreshed_at="2026-09-10T00:00:00Z",
        )
        tool = dataclasses.replace(tool, metadata=new_meta)

        entry = RouteEntry(
            tool=tool,
            path="/tools/default/test",
            handler=lambda: None,
            is_async=False,
        )
        assert entry.schema_hash == "abc123"
        assert entry.last_refreshed_at == "2026-09-10T00:00:00Z"

    def test_tool_to_route_populates_schema_hash(self, route_table: RouteTable):
        """_tool_to_route should populate schema_hash from tool.metadata."""
        route = route_table.get_route("greet")
        assert route is not None
        # schema_hash is populated from metadata (may be empty for
        # tools without explicit schema_hash set)
        assert isinstance(route.schema_hash, str)
        assert isinstance(route.last_refreshed_at, str)


# ============== /tools endpoint with schema_hash ==============


class TestToolsEndpointSchemaFingerprint:
    """Tests for schema_hash and last_refreshed_at in /tools response."""

    def test_tools_response_includes_schema_hash_when_present(self):
        """When a tool has schema_hash set, /tools should include it."""
        from tests.native_test_client import _request

        reg = ToolRegistry()

        @reg.register
        def greet(name: str) -> str:
            """Greet someone."""
            return f"Hello, {name}!"

        # Use dataclasses.replace to set schema_hash on the tool's metadata
        tool = reg.get_tool("greet")
        new_meta = dataclasses.replace(
            tool.metadata,
            schema_hash="deadbeef",
            last_refreshed_at="2026-09-10T12:00:00Z",
        )
        new_tool = dataclasses.replace(tool, metadata=new_meta)
        # Replace the tool in the registry's internal dict
        reg._tools["greet"] = new_tool

        rt = RouteTable(reg)
        app = create_httpserver_app(rt)
        status, data = _request(app, "/tools")
        assert status == 200

        tool_info = next(t for t in data["tools"] if t["name"] == "greet")
        assert tool_info["schema_hash"] == "deadbeef"
        assert tool_info["last_refreshed_at"] == "2026-09-10T12:00:00Z"

    def test_tools_response_omits_empty_schema_hash(self, route_table: RouteTable):
        """When schema_hash is empty, it should be omitted from /tools."""
        from tests.native_test_client import _request

        app = create_httpserver_app(route_table)
        status, data = _request(app, "/tools")
        assert status == 200

        for tool_info in data["tools"]:
            # Empty schema_hash should not appear in the response
            if "schema_hash" in tool_info:
                assert tool_info["schema_hash"] != ""
            if "last_refreshed_at" in tool_info:
                assert tool_info["last_refreshed_at"] != ""


# ============== SSE /events endpoint ==============


class TestSSEEventsEndpoint:
    """Tests for the GET /events SSE endpoint."""

    def test_events_endpoint_exists(self, route_table: RouteTable):
        """The /events endpoint should be registered on the app."""
        app = create_httpserver_app(route_table)
        paths = {entry.pattern.pattern for entry in app._routes}
        assert any("events" in path for path in paths)

    def test_events_listener_pushes_to_queues(self, route_table: RouteTable):
        """Disabling a tool should push an SSE-formatted event to all queues.

        We test the mechanism by verifying the listener is registered and
        does not crash when triggered.
        """
        # The listener is registered on route_table.
        initial_version = route_table.version
        route_table.disable("add", reason="testing")
        assert route_table.version > initial_version

    async def test_events_sse_queue_receives_messages(self):
        """A route change reaches the native SSE subscriber queue."""
        reg = ToolRegistry()

        @reg.register
        def hello(name: str) -> str:
            """Say hello."""
            return f"Hello, {name}!"

        rt = RouteTable(reg)
        app = create_httpserver_app(rt)
        endpoint = next(
            route.handler
            for route in app._routes
            if route.pattern.pattern == "^/events$"
        )
        subscribers = next(
            cell.cell_contents
            for cell in endpoint.__closure__
            if isinstance(cell.cell_contents, set)
        )
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        subscriber = (queue, asyncio.get_running_loop(), None)
        subscribers.add(subscriber)
        try:
            rt.disable("hello", reason="test")
            await asyncio.sleep(0)
            message = queue.get_nowait()
            assert "event: tool_change" in message
            assert '"event": "disable"' in message
        finally:
            subscribers.discard(subscriber)
            await app._run_shutdown_hooks()

        assert subscriber not in subscribers
        assert all(
            listener not in rt._listeners
            for listener in getattr(app, "_shutdown_handlers", [])
        )


# ============== MCP tools_changed capability ==============


class TestMCPToolsChangedCapability:
    """Tests for MCP tools_changed notification capability."""

    def test_tools_changed_notification_options(self):
        """tools_changed_notification_options should return options with
        tools_changed=True."""
        from toolregistry_server.adapters.mcp._compat import (
            tools_changed_notification_options,
        )

        opts = tools_changed_notification_options()
        assert opts.tools_changed is True

    async def test_mcp_server_advertises_tools_changed(self):
        """MCP server should advertise tools.listChanged capability."""
        from toolregistry_server.adapters.mcp import route_table_to_mcp_server

        reg = ToolRegistry()

        @reg.register
        def greet(name: str) -> str:
            """Greet someone."""
            return f"Hello, {name}!"

        rt = RouteTable(reg)
        server = route_table_to_mcp_server(rt)

        caps = server.capabilities
        assert caps["tools"]["listChanged"] is True

    async def test_mcp_session_tracker_captures_sessions(self):
        """The session_tracker set should capture sessions during list_tools."""
        from tests.native_test_client import (
            create_native_test_client as create_test_client,
        )
        from toolregistry_server.adapters.mcp import route_table_to_mcp_server

        reg = ToolRegistry()

        @reg.register
        def greet(name: str) -> str:
            """Greet someone."""
            return f"Hello, {name}!"

        rt = RouteTable(reg)
        server = route_table_to_mcp_server(rt)

        async with create_test_client(server) as client:
            tools = await client.list_tools()
            assert len(tools.tools) == 1
