"""Tests for the MCP adapter that bridges RouteTable to MCP Server.

Uses the MCP SDK's in-memory transport (create_test_client)
for end-to-end testing of list_tools and call_tool handlers.
"""

import asyncio
import contextlib
import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from mcp.types import INVALID_PARAMS
from toolregistry.tools.tool import Tool

from tests.native_test_client import create_native_test_client as create_test_client
from toolregistry_server import RouteEntry, RouteTable
from toolregistry_server.adapters.mcp import route_table_to_mcp_server
from toolregistry_server.adapters.mcp._compat import (
    MCP_VERSION,
    CompatProxy,
    McpErrorClass,
    get_field,
)

# ---------------------------------------------------------------------------
# Test helper functions
# ---------------------------------------------------------------------------


def add(a: int, b: int) -> int:
    """Add two integers.

    Args:
        a: First operand.
        b: Second operand.

    Returns:
        Sum of a and b.
    """
    return a + b


def multiply(a: int, b: int) -> int:
    """Multiply two integers.

    Args:
        a: First operand.
        b: Second operand.

    Returns:
        Product of a and b.
    """
    return a * b


def greet(name: str) -> str:
    """Return a greeting string.

    Args:
        name: Name to greet.

    Returns:
        A greeting message.
    """
    return f"Hello, {name}!"


def get_info() -> dict:
    """Return a sample info dict.

    Returns:
        A dictionary with sample data.
    """
    return {"status": "ok", "count": 42}


def get_pi() -> float:
    """Return the value of pi.

    Returns:
        Pi approximation.
    """
    return 3.14159


def get_answer() -> int:
    """Return the answer to everything.

    Returns:
        The number 42.
    """
    return 42


def failing_tool() -> str:
    """A tool that always raises an exception.

    Returns:
        Never returns normally.

    Raises:
        ValueError: Always.
    """
    raise ValueError("intentional error for testing")


async def async_add(a: int, b: int) -> int:
    """Asynchronously add two integers.

    Args:
        a: First operand.
        b: Second operand.

    Returns:
        Sum of a and b.
    """
    return a + b


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_registry() -> MagicMock:
    """Create a mock ToolRegistry."""
    registry = MagicMock()
    registry._tools = {}
    registry.is_enabled = MagicMock(return_value=True)
    registry.get_disable_reason = MagicMock(return_value=None)
    return registry


@pytest.fixture
def route_table_with_tools(mock_registry: MagicMock) -> RouteTable:
    """Create a RouteTable with add and multiply tools."""
    # Create mock tools
    add_tool = MagicMock()
    add_tool.name = "add"
    add_tool.namespace = "default"
    add_tool.method_name = "add"
    add_tool.description = "Add two integers."
    add_tool.parameters = {
        "type": "object",
        "properties": {
            "a": {"type": "integer", "description": "First operand."},
            "b": {"type": "integer", "description": "Second operand."},
        },
        "required": ["a", "b"],
    }
    add_tool.callable = add
    add_tool.is_async = False
    add_tool.execution_hints = {}
    add_tool.declared_execution_hints = {}
    add_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

    multiply_tool = MagicMock()
    multiply_tool.name = "multiply"
    multiply_tool.namespace = "default"
    multiply_tool.method_name = "multiply"
    multiply_tool.description = "Multiply two integers."
    multiply_tool.parameters = {
        "type": "object",
        "properties": {
            "a": {"type": "integer", "description": "First operand."},
            "b": {"type": "integer", "description": "Second operand."},
        },
        "required": ["a", "b"],
    }
    multiply_tool.callable = multiply
    multiply_tool.is_async = False
    multiply_tool.execution_hints = {}
    multiply_tool.declared_execution_hints = {}
    multiply_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

    mock_registry._tools = {"add": add_tool, "multiply": multiply_tool}

    return RouteTable(mock_registry)


# ---------------------------------------------------------------------------
# 1. route_table_to_mcp_server() basic functionality
# ---------------------------------------------------------------------------


class TestRouteTableToMcpServer:
    """Tests for route_table_to_mcp_server() basic creation."""

    def test_returns_server_instance(self, route_table_with_tools: RouteTable) -> None:
        """Verify that route_table_to_mcp_server returns a native MCP server."""
        server = route_table_to_mcp_server(route_table_with_tools)
        assert hasattr(server, "handle_message")

    def test_server_has_correct_name(self, route_table_with_tools: RouteTable) -> None:
        """Verify the server name is set correctly."""
        server = route_table_to_mcp_server(route_table_with_tools)
        assert server.name == "ToolRegistry-Server"

    def test_server_custom_name(self, route_table_with_tools: RouteTable) -> None:
        """Verify custom server name is used."""
        server = route_table_to_mcp_server(route_table_with_tools, name="Custom-Server")
        assert server.name == "Custom-Server"


class TestServerInfo:
    """Tests for serverInfo.version and initialize instructions (#79)."""

    def test_version_defaults_to_package_version(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """serverInfo.version is filled instead of left empty."""
        import toolregistry_server

        server = route_table_to_mcp_server(route_table_with_tools)
        assert server.version == toolregistry_server.__version__
        assert server.version

    def test_version_is_overridable(self, route_table_with_tools: RouteTable) -> None:
        """Hub and other embedders can report their own version."""
        server = route_table_to_mcp_server(
            route_table_with_tools, version="2.3.4-custom"
        )
        assert server.version == "2.3.4-custom"

    def test_empty_version_stays_empty(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """An explicit empty string suppresses the default."""
        server = route_table_to_mcp_server(route_table_with_tools, version="")
        assert not server.version

    def test_no_instructions_without_discovery(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Without discover_tools there is nothing extra to explain."""
        server = route_table_to_mcp_server(route_table_with_tools)
        assert server.instructions is None

    def test_instructions_explain_deferred_tools(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Serving discovery adds the call_deferred hint to initialize."""
        from toolregistry_server.adapters.mcp.adapter import DEFAULT_INSTRUCTIONS

        route = route_table_with_tools.get_route("add")
        assert route is not None
        for name in ("discover_tools", "call_deferred"):
            route_table_with_tools._routes[name] = RouteEntry(
                tool=route.tool,
                path=f"/tools/{name}",
                handler=route.handler,
                is_async=route.is_async,
            )

        server = route_table_to_mcp_server(route_table_with_tools)
        assert server.instructions == DEFAULT_INSTRUCTIONS
        assert "discover_tools" in DEFAULT_INSTRUCTIONS
        assert "call_deferred" in DEFAULT_INSTRUCTIONS

    def test_instructions_are_overridable(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """An embedder can replace the default guidance."""
        server = route_table_to_mcp_server(
            route_table_with_tools, instructions="Use the math tools."
        )
        assert server.instructions == "Use the math tools."

    def _discovery_route_table(self) -> RouteTable:
        """A real registry with tool discovery enabled."""
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.register(add)
        registry.enable_tool_discovery()
        return RouteTable(registry)

    def test_instructions_hidden_when_discovery_is_disabled(self) -> None:
        """Disabling the tool must retract the guidance that names it (#112)."""
        route_table = self._discovery_route_table()
        route_table.disable("discover_tools", "probe")

        server = route_table_to_mcp_server(route_table)
        assert server.instructions is None

    def test_instructions_hidden_when_call_deferred_is_disabled(self) -> None:
        """The guidance names call_deferred too; it must be callable as well."""
        route_table = self._discovery_route_table()
        route_table.disable("call_deferred", "probe")

        server = route_table_to_mcp_server(route_table)
        assert server.instructions is None

    def test_instructions_present_for_an_enabled_discovery_stack(self) -> None:
        """The control case: both tools enabled ⇒ guidance is sent."""
        from toolregistry_server.adapters.mcp.adapter import DEFAULT_INSTRUCTIONS

        server = route_table_to_mcp_server(self._discovery_route_table())
        assert server.instructions == DEFAULT_INSTRUCTIONS

    def test_adapter_accepts_version_and_instructions(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """MCPAdapter forwards both fields to the underlying server."""
        from toolregistry_server.adapters.mcp import MCPAdapter

        adapter = MCPAdapter(
            route_table_with_tools, version="9.9.9", instructions="Hello."
        )
        assert adapter.server.version == "9.9.9"
        assert adapter.server.instructions == "Hello."

    def test_adapter_defaults_version_to_identity(self) -> None:
        """create_and_run reports the identity version (#79)."""
        from toolregistry_server.adapters.mcp import MCPAdapter
        from toolregistry_server.identity import ServerIdentity

        registry = MagicMock()
        registry._tools = {}
        registry.is_enabled = MagicMock(return_value=True)
        registry.get_disable_reason = MagicMock(return_value=None)
        route_table = RouteTable(registry)

        captured = {}

        def fake_run(self, **kwargs):  # noqa: ANN001
            captured["server"] = self.server

        original_run = MCPAdapter.run
        MCPAdapter.run = fake_run
        try:
            MCPAdapter.create_and_run(
                route_table, identity=ServerIdentity(name="X", version="4.5.6")
            )
        finally:
            MCPAdapter.run = original_run

        assert captured["server"].name == "X"
        assert captured["server"].version == "4.5.6"


# ---------------------------------------------------------------------------
# 2. list_tools handler
# ---------------------------------------------------------------------------


class TestListTools:
    """Tests for the list_tools MCP handler."""

    @pytest.mark.asyncio
    async def test_list_tools_returns_registered_tools(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Verify list_tools returns all enabled tools from the route table."""
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            tool_names = {t.name for t in result.tools}
            assert tool_names == {"add", "multiply"}

    @pytest.mark.asyncio
    async def test_list_tools_name_and_description(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Verify tool name and description are correctly mapped."""
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            tools_by_name = {t.name: t for t in result.tools}

            assert "add" in tools_by_name
            assert tools_by_name["add"].description == "Add two integers."

            assert "multiply" in tools_by_name
            assert tools_by_name["multiply"].description == "Multiply two integers."

    @pytest.mark.asyncio
    async def test_list_tools_input_schema(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Verify inputSchema contains correct parameter definitions."""
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            tools_by_name = {t.name: t for t in result.tools}

            schema = get_field(tools_by_name["add"], "input_schema", "inputSchema")
            assert schema["type"] == "object"
            assert "a" in schema["properties"]
            assert "b" in schema["properties"]
            assert schema["properties"]["a"]["type"] == "integer"
            assert schema["properties"]["b"]["type"] == "integer"
            assert set(schema["required"]) == {"a", "b"}

    @pytest.mark.asyncio
    async def test_list_tools_emits_title_and_annotations(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Hints and title on the tool are carried onto the MCP definition.

        Uses the mock tools so the mapping is exercised regardless of which
        ``toolregistry`` release is installed (the hint fields themselves
        only exist from the release that adds them).
        """
        add_tool = route_table_with_tools.get_route("add").tool
        hints = {
            "read_only_hint": True,
            "destructive_hint": False,
            "open_world_hint": False,
        }
        add_tool.execution_hints = hints
        add_tool.declared_execution_hints = hints
        add_tool.metadata.title = "Add Numbers"

        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.list_tools()
        tools_by_name = {t.name: t for t in result.tools}

        assert get_field(tools_by_name["add"], "title", "title") == "Add Numbers"
        annotations = tools_by_name["add"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is True
        assert get_field(annotations, "destructive_hint", "destructiveHint") is False
        assert get_field(annotations, "open_world_hint", "openWorldHint") is False
        # A tool that declares nothing keeps the minimal shape.
        assert tools_by_name["multiply"].annotations is None

    @pytest.mark.asyncio
    async def test_list_tools_normalizes_invalid_input_schema(
        self, mock_registry: MagicMock
    ) -> None:
        """Invalid route schemas are normalized at the MCP boundary."""
        bad_tool = MagicMock()
        bad_tool.name = "bad"
        bad_tool.namespace = "default"
        bad_tool.method_name = "bad"
        bad_tool.description = "Bad schema."
        bad_tool.parameters = {}
        bad_tool.callable = get_info
        bad_tool.is_async = False
        bad_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

        mock_registry._tools = {"bad": bad_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            assert get_field(result.tools[0], "input_schema", "inputSchema") == {
                "type": "object",
                "properties": {},
            }


# ---------------------------------------------------------------------------
# 3. enable/disable dynamic reflection (key test)
# ---------------------------------------------------------------------------


class TestEnableDisable:
    """Tests for dynamic enable/disable reflection in list_tools."""

    @pytest.mark.asyncio
    async def test_disable_removes_tool_from_list(
        self, mock_registry: MagicMock
    ) -> None:
        """Disabling a tool should remove it from list_tools results."""
        # Create tools
        add_tool = MagicMock()
        add_tool.name = "add"
        add_tool.namespace = "default"
        add_tool.method_name = "add"
        add_tool.description = "Add two integers."
        add_tool.parameters = {"type": "object", "properties": {}}
        add_tool.callable = add
        add_tool.is_async = False
        add_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

        multiply_tool = MagicMock()
        multiply_tool.name = "multiply"
        multiply_tool.namespace = "default"
        multiply_tool.method_name = "multiply"
        multiply_tool.description = "Multiply two integers."
        multiply_tool.parameters = {"type": "object", "properties": {}}
        multiply_tool.callable = multiply
        multiply_tool.is_async = False
        multiply_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

        mock_registry._tools = {"add": add_tool, "multiply": multiply_tool}
        mock_registry.get_tool = MagicMock(
            side_effect=lambda n: mock_registry._tools.get(n)
        )

        route_table = RouteTable(mock_registry)
        # Pin ttlMs=0: this test mutates the route table without emitting a
        # change event, so a cacheable list would be served from the client's
        # cache.  Pinning it keeps the test correct if the default moves.
        # Caching itself is covered by TestListToolsCacheHints.
        server = route_table_to_mcp_server(route_table, list_tools_ttl_ms=0)

        async with create_test_client(server) as client:
            # Initially both tools are listed
            result = await client.list_tools()
            assert {t.name for t in result.tools} == {"add", "multiply"}

            # Disable 'add' by modifying the route entry
            route = route_table.get_route("add")
            assert route is not None
            # Manually update the route entry to simulate disable
            route_table._routes["add"] = RouteEntry(
                tool=route.tool,
                path=route.path,
                handler=route.handler,
                is_async=route.is_async,
                enabled=False,
                disable_reason="maintenance",
            )

            result = await client.list_tools()
            assert {t.name for t in result.tools} == {"multiply"}

    @pytest.mark.asyncio
    async def test_enable_restores_tool_to_list(self, mock_registry: MagicMock) -> None:
        """Re-enabling a tool should restore it in list_tools results."""
        add_tool = MagicMock()
        add_tool.name = "add"
        add_tool.namespace = "default"
        add_tool.method_name = "add"
        add_tool.description = "Add two integers."
        add_tool.parameters = {"type": "object", "properties": {}}
        add_tool.callable = add
        add_tool.is_async = False
        add_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

        mock_registry._tools = {"add": add_tool}
        mock_registry.get_tool = MagicMock(return_value=add_tool)

        route_table = RouteTable(mock_registry)
        # ttlMs=0 for the same reason as the test above: no change event is
        # emitted, so a cached list would hide the mutation.
        server = route_table_to_mcp_server(route_table, list_tools_ttl_ms=0)

        async with create_test_client(server) as client:
            # Disable then re-enable
            route = route_table.get_route("add")
            assert route is not None

            # Disable
            route_table._routes["add"] = RouteEntry(
                tool=route.tool,
                path=route.path,
                handler=route.handler,
                is_async=route.is_async,
                enabled=False,
                disable_reason="maintenance",
            )

            result = await client.list_tools()
            assert {t.name for t in result.tools} == set()

            # Re-enable
            route_table._routes["add"] = RouteEntry(
                tool=route.tool,
                path=route.path,
                handler=route.handler,
                is_async=route.is_async,
                enabled=True,
                disable_reason=None,
            )

            result = await client.list_tools()
            assert {t.name for t in result.tools} == {"add"}


# ---------------------------------------------------------------------------
# 4. call_tool handler
# ---------------------------------------------------------------------------


class TestCallTool:
    """Tests for the call_tool MCP handler."""

    @pytest.mark.asyncio
    async def test_call_enabled_tool(self, route_table_with_tools: RouteTable) -> None:
        """Calling an enabled tool should return the correct result."""
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": 3, "b": 4})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 1
            assert result.content[0].text == "7"

    @pytest.mark.asyncio
    async def test_call_disabled_tool_raises_invalid_params(
        self, mock_registry: MagicMock
    ) -> None:
        """Calling a disabled tool raises a -32602 protocol error."""
        add_tool = MagicMock()
        add_tool.name = "add"
        add_tool.namespace = "default"
        add_tool.method_name = "add"
        add_tool.description = "Add two integers."
        add_tool.parameters = {"type": "object", "properties": {}}
        add_tool.callable = add
        add_tool.is_async = False

        mock_registry._tools = {"add": add_tool}
        mock_registry.is_enabled = MagicMock(return_value=False)
        mock_registry.get_disable_reason = MagicMock(return_value="maintenance")

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            with pytest.raises(McpErrorClass) as exc_info:
                await client.call_tool("add", {"a": 1, "b": 2})

        error_data = getattr(exc_info.value, "error", exc_info.value)
        assert getattr(error_data, "code", None) == INVALID_PARAMS
        assert "disabled" in str(exc_info.value).lower()
        assert "maintenance" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_call_nonexistent_tool_raises_invalid_params(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Calling a non-existent tool raises a -32602 protocol error."""
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            with pytest.raises(McpErrorClass) as exc_info:
                await client.call_tool("nonexistent", {})

        error_data = getattr(exc_info.value, "error", exc_info.value)
        assert getattr(error_data, "code", None) == INVALID_PARAMS
        assert "not found" in str(exc_info.value).lower()


# ---------------------------------------------------------------------------
# 5. sync/async tool tests
# ---------------------------------------------------------------------------


class TestSingleRouteResolution:
    """A call resolves its route once (#97).

    With two lookups, a disable landing between them produced an ``isError``
    result on SDK v1 (the second lookup raises inside the decorator) and a
    ``-32602`` protocol error on v2.  Carrying the resolved route down makes
    both generations see the same state.
    """

    async def test_disable_between_lookups_does_not_change_the_answer(
        self, route_table_with_tools: RouteTable, monkeypatch
    ) -> None:
        import inspect

        server = route_table_to_mcp_server(route_table_with_tools)

        reads = {"n": 0}

        def _on_call_path() -> bool:
            # tools/list reads the same field; only the call path is under
            # test here.
            return any(
                frame.function in {"get_enabled_route", "call_tool"}
                for frame in inspect.stack()
            )

        def flaky_enabled(self) -> bool:
            if not _on_call_path():
                return True
            reads["n"] += 1
            return reads["n"] == 1

        # Patch after the server is built: only call-path reads count.
        monkeypatch.setattr(RouteEntry, "enabled", property(flaky_enabled))

        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": 1, "b": 2})

        assert reads["n"] == 1, "the route was resolved more than once"
        assert get_field(result, "is_error", "isError") is False
        assert result.content[0].text == "3"


class TestSyncAsyncTools:
    """Tests for both synchronous and asynchronous tool execution."""

    @pytest.mark.asyncio
    async def test_sync_tool_execution(self, mock_registry: MagicMock) -> None:
        """A synchronous tool should execute correctly via call_tool."""
        add_tool = MagicMock()
        add_tool.name = "add"
        add_tool.namespace = "default"
        add_tool.method_name = "add"
        add_tool.description = "Add two integers."
        add_tool.parameters = {"type": "object", "properties": {}}
        add_tool.callable = add
        add_tool.is_async = False

        mock_registry._tools = {"add": add_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": 10, "b": 20})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "30"

    @pytest.mark.asyncio
    async def test_async_tool_execution(self, mock_registry: MagicMock) -> None:
        """An asynchronous tool should execute correctly via call_tool."""
        async_add_tool = MagicMock()
        async_add_tool.name = "async_add"
        async_add_tool.namespace = "default"
        async_add_tool.method_name = "async_add"
        async_add_tool.description = "Asynchronously add two integers."
        async_add_tool.parameters = {"type": "object", "properties": {}}
        async_add_tool.callable = async_add
        async_add_tool.is_async = True

        mock_registry._tools = {"async_add": async_add_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("async_add", {"a": 5, "b": 7})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "12"

    @pytest.mark.asyncio
    async def test_mixed_sync_async_tools(self, mock_registry: MagicMock) -> None:
        """Both sync and async tools should coexist and work correctly."""
        add_tool = MagicMock()
        add_tool.name = "add"
        add_tool.namespace = "default"
        add_tool.method_name = "add"
        add_tool.description = "Add two integers."
        add_tool.parameters = {"type": "object", "properties": {}}
        add_tool.callable = add
        add_tool.is_async = False
        add_tool.metadata.defer = False  # MagicMock bypasses frozen semantics

        async_add_tool = MagicMock()
        async_add_tool.name = "async_add"
        async_add_tool.namespace = "default"
        async_add_tool.method_name = "async_add"
        async_add_tool.description = "Asynchronously add two integers."
        async_add_tool.parameters = {"type": "object", "properties": {}}
        async_add_tool.callable = async_add
        async_add_tool.is_async = True
        async_add_tool.metadata.defer = False  # MagicMock bypasses frozen semantics  # MagicMock bypasses frozen semantics

        mock_registry._tools = {"add": add_tool, "async_add": async_add_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            # Verify both are listed
            tools_result = await client.list_tools()
            tool_names = {t.name for t in tools_result.tools}
            assert tool_names == {"add", "async_add"}

            # Call sync tool
            r1 = await client.call_tool("add", {"a": 1, "b": 2})
            assert r1.content[0].text == "3"

            # Call async tool
            r2 = await client.call_tool("async_add", {"a": 3, "b": 4})
            assert r2.content[0].text == "7"


# ---------------------------------------------------------------------------
# 6. Result serialization tests
# ---------------------------------------------------------------------------


class TestResultSerialization:
    """Tests for result serialization in call_tool responses."""

    @pytest.mark.asyncio
    async def test_dict_result_json_serialized(self, mock_registry: MagicMock) -> None:
        """A dict result should be JSON-serialized."""
        info_tool = MagicMock()
        info_tool.name = "get_info"
        info_tool.namespace = "default"
        info_tool.method_name = "get_info"
        info_tool.description = "Return a sample info dict."
        info_tool.parameters = {"type": "object", "properties": {}}
        info_tool.callable = get_info
        info_tool.is_async = False

        mock_registry._tools = {"get_info": info_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("get_info", {})
            assert get_field(result, "is_error", "isError") is False
            parsed = json.loads(result.content[0].text)
            assert parsed == {"status": "ok", "count": 42}

    @pytest.mark.asyncio
    async def test_str_result_direct_string(self, mock_registry: MagicMock) -> None:
        """A str result should be returned as-is."""
        greet_tool = MagicMock()
        greet_tool.name = "greet"
        greet_tool.namespace = "default"
        greet_tool.method_name = "greet"
        greet_tool.description = "Return a greeting string."
        greet_tool.parameters = {"type": "object", "properties": {}}
        greet_tool.callable = greet
        greet_tool.is_async = False

        mock_registry._tools = {"greet": greet_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("greet", {"name": "World"})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "Hello, World!"

    @pytest.mark.asyncio
    async def test_int_result_str_conversion(self, mock_registry: MagicMock) -> None:
        """An int result should be converted via str()."""
        answer_tool = MagicMock()
        answer_tool.name = "get_answer"
        answer_tool.namespace = "default"
        answer_tool.method_name = "get_answer"
        answer_tool.description = "Return the answer to everything."
        answer_tool.parameters = {"type": "object", "properties": {}}
        answer_tool.callable = get_answer
        answer_tool.is_async = False

        mock_registry._tools = {"get_answer": answer_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("get_answer", {})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "42"

    @pytest.mark.asyncio
    async def test_float_result_str_conversion(self, mock_registry: MagicMock) -> None:
        """A float result should be converted via str()."""
        pi_tool = MagicMock()
        pi_tool.name = "get_pi"
        pi_tool.namespace = "default"
        pi_tool.method_name = "get_pi"
        pi_tool.description = "Return the value of pi."
        pi_tool.parameters = {"type": "object", "properties": {}}
        pi_tool.callable = get_pi
        pi_tool.is_async = False

        mock_registry._tools = {"get_pi": pi_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("get_pi", {})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "3.14159"

    @pytest.mark.asyncio
    async def test_list_result_json_serialized(self, mock_registry: MagicMock) -> None:
        """A list result should be JSON-serialized."""

        def get_items() -> list:
            """Return a sample list."""
            return [1, "two", 3.0]

        items_tool = MagicMock()
        items_tool.name = "get_items"
        items_tool.namespace = "default"
        items_tool.method_name = "get_items"
        items_tool.description = "Return a sample list."
        items_tool.parameters = {"type": "object", "properties": {}}
        items_tool.callable = get_items
        items_tool.is_async = False

        mock_registry._tools = {"get_items": items_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("get_items", {})
            assert get_field(result, "is_error", "isError") is False
            parsed = json.loads(result.content[0].text)
            assert parsed == [1, "two", 3.0]

    @pytest.mark.asyncio
    async def test_content_block_list_returns_image_content(
        self, mock_registry: MagicMock
    ) -> None:
        """A content block list with an image should return MCP ImageContent."""
        from mcp.types import ImageContent

        def read_image() -> list:
            """Return a mock content block list with text and image."""
            return [
                {"type": "text", "text": "[Image: test.png (image/png, 100 bytes)]"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "iVBORw0KGgoAAAANSUhEUg==",
                    },
                },
            ]

        img_tool = MagicMock()
        img_tool.name = "read_image"
        img_tool.namespace = "default"
        img_tool.method_name = "read_image"
        img_tool.description = "Read an image file."
        img_tool.parameters = {"type": "object", "properties": {}}
        img_tool.callable = read_image
        img_tool.is_async = False

        mock_registry._tools = {"read_image": img_tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("read_image", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 2
            assert result.content[0].type == "text"
            assert "test.png" in result.content[0].text
            assert isinstance(result.content[1], ImageContent)
            assert result.content[1].type == "image"
            assert result.content[1].data == "iVBORw0KGgoAAAANSUhEUg=="
            assert get_field(result.content[1], "mime_type", "mimeType") == "image/png"

    @pytest.mark.asyncio
    async def test_text_only_content_blocks_returns_text_content(
        self, mock_registry: MagicMock
    ) -> None:
        """A content block list with only text blocks should return TextContent."""
        from mcp.types import TextContent

        def text_blocks() -> list:
            """Return text-only content blocks."""
            return [
                {"type": "text", "text": "Line one"},
                {"type": "text", "text": "Line two"},
            ]

        tool = MagicMock()
        tool.name = "text_blocks"
        tool.namespace = "default"
        tool.method_name = "text_blocks"
        tool.description = "Return text blocks."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = text_blocks
        tool.is_async = False

        mock_registry._tools = {"text_blocks": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("text_blocks", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 2
            assert all(isinstance(c, TextContent) for c in result.content)
            assert result.content[0].text == "Line one"
            assert result.content[1].text == "Line two"

    @pytest.mark.asyncio
    async def test_unknown_block_type_degrades_to_text(
        self, mock_registry: MagicMock
    ) -> None:
        """Unknown content block types should degrade to JSON TextContent."""
        from unittest.mock import patch

        from mcp.types import ImageContent, TextContent

        def mixed_blocks() -> list:
            """Return content blocks including a future unknown type."""
            return [
                {"type": "text", "text": "Known text"},
                {"type": "video", "url": "https://example.com/v.mp4"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "iVBORw0KGgo=",
                    },
                },
            ]

        tool = MagicMock()
        tool.name = "mixed_blocks"
        tool.namespace = "default"
        tool.method_name = "mixed_blocks"
        tool.description = "Return mixed blocks."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = mixed_blocks
        tool.is_async = False

        mock_registry._tools = {"mixed_blocks": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        # Simulate core library recognizing "audio" before adapter does.
        # The native adapter resolves the helper from the core module.
        with patch(
            "toolregistry.llm.content_blocks.is_content_block_list",
            return_value=True,
        ):
            async with create_test_client(server) as client:
                result = await client.call_tool("mixed_blocks", {})
                assert get_field(result, "is_error", "isError") is False
                assert len(result.content) == 3
                # Known text block
                assert isinstance(result.content[0], TextContent)
                assert result.content[0].text == "Known text"
                # Unknown "video" block degraded to TextContent (JSON)
                assert isinstance(result.content[1], TextContent)
                degraded = json.loads(result.content[1].text)
                assert degraded["type"] == "video"
                # Known image block
                assert isinstance(result.content[2], ImageContent)

    @pytest.mark.asyncio
    async def test_plain_list_not_content_blocks_json_serialized(
        self, mock_registry: MagicMock
    ) -> None:
        """A plain list (not content blocks) should still be JSON-serialized."""

        def get_numbers() -> list:
            """Return a plain list of numbers."""
            return [1, 2, 3]

        tool = MagicMock()
        tool.name = "get_numbers"
        tool.namespace = "default"
        tool.method_name = "get_numbers"
        tool.description = "Return numbers."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = get_numbers
        tool.is_async = False

        mock_registry._tools = {"get_numbers": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("get_numbers", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 1
            parsed = json.loads(result.content[0].text)
            assert parsed == [1, 2, 3]

    # ---------------------------------------------------------------------------
    # 7. Exception handling tests
    @pytest.mark.asyncio
    async def test_dataclass_list_is_serialized_as_objects(
        self, mock_registry: MagicMock
    ) -> None:
        """Dataclass results must not degrade to repr strings (#187, #192)."""
        import dataclasses

        @dataclasses.dataclass
        class SearchResult:
            title: str
            url: str
            content: str
            score: float = 1.0

        def search(query: str) -> list:
            """Return dataclass results."""
            return [
                SearchResult("A", "https://a.example", "alpha", 0.9),
                SearchResult("B", "https://b.example", "beta"),
            ]

        tool = MagicMock()
        tool.name = "search"
        tool.namespace = "default"
        tool.method_name = "search"
        tool.description = "Search."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = search
        tool.is_async = False
        mock_registry._tools = {"search": tool}

        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("search", {"query": "q"})

        parsed = json.loads(result.content[0].text)
        assert parsed == [
            {
                "title": "A",
                "url": "https://a.example",
                "content": "alpha",
                "score": 0.9,
            },
            {
                "title": "B",
                "url": "https://b.example",
                "content": "beta",
                "score": 1.0,
            },
        ]
        assert "SearchResult(" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_nested_dataclass_and_common_types(
        self, mock_registry: MagicMock
    ) -> None:
        """Nested dataclasses, datetimes, enums, paths and sets stay structured."""
        import dataclasses
        import datetime
        import enum
        import pathlib

        class Colour(enum.Enum):
            RED = "red"

        @dataclasses.dataclass
        class Inner:
            when: datetime.datetime
            colour: Colour
            path: pathlib.Path

        @dataclasses.dataclass
        class Outer:
            inner: Inner
            tags: set

        def build() -> Outer:
            """Return a nested dataclass."""
            return Outer(
                inner=Inner(
                    when=datetime.datetime(2026, 10, 22, 1, 2, 3),
                    colour=Colour.RED,
                    path=pathlib.Path("/tmp/x"),
                ),
                tags={"b", "a"},
            )

        tool = MagicMock()
        tool.name = "build"
        tool.namespace = "default"
        tool.method_name = "build"
        tool.description = "Build."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = build
        tool.is_async = False
        mock_registry._tools = {"build": tool}

        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("build", {})

        parsed = json.loads(result.content[0].text)
        assert parsed == {
            "inner": {
                "when": "2026-10-22T01:02:03",
                "colour": "red",
                "path": "/tmp/x",
            },
            "tags": ["a", "b"],
        }


# ---------------------------------------------------------------------------


class TestExceptionHandling:
    """Tests for exception handling in call_tool."""

    @pytest.mark.asyncio
    async def test_tool_execution_error_returns_error(
        self, mock_registry: MagicMock
    ) -> None:
        """When a tool raises an exception, it should return isError=True."""
        failing = MagicMock()
        failing.name = "failing_tool"
        failing.namespace = "default"
        failing.method_name = "failing_tool"
        failing.description = "A tool that always raises an exception."
        failing.parameters = {"type": "object", "properties": {}}
        failing.callable = failing_tool
        failing.is_async = False

        mock_registry._tools = {"failing_tool": failing}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("failing_tool", {})
            assert get_field(result, "is_error", "isError") is True
            assert "Tool 'failing_tool' execution failed" in result.content[0].text
            assert "intentional error for testing" not in result.content[0].text

    @pytest.mark.asyncio
    async def test_tool_execution_error_does_not_leak_exception_text(
        self, mock_registry: MagicMock
    ) -> None:
        """A DSN in the exception stays out of the client text and in the log."""
        from unittest.mock import patch

        from toolregistry_server.adapters.mcp import native_server as adapter_module

        def leaky_tool() -> str:
            """Raise an error carrying a database DSN."""
            raise RuntimeError("postgres://user:pass@db.internal/app")

        leaky = MagicMock()
        leaky.name = "leaky_tool"
        leaky.namespace = "default"
        leaky.method_name = "leaky_tool"
        leaky.description = "A tool whose exception carries a DSN."
        leaky.parameters = {"type": "object", "properties": {}}
        leaky.callable = leaky_tool
        leaky.is_async = False
        mock_registry._tools = {"leaky_tool": leaky}

        server = route_table_to_mcp_server(RouteTable(mock_registry))

        with patch.object(adapter_module, "logger") as mock_logger:
            async with create_test_client(server) as client:
                result = await client.call_tool("leaky_tool", {})

        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Tool 'leaky_tool' execution failed" in text
        assert "user:pass" not in text
        assert "db.internal" not in text

        mock_logger.error.assert_called_once()
        logged = mock_logger.error.call_args.kwargs["exception"]
        assert "postgres://user:pass@db.internal/app" in logged
        assert "Traceback (most recent call last)" in logged


# ---------------------------------------------------------------------------
# 8. Parameter validation / type coercion tests
# ---------------------------------------------------------------------------


def search(query: str, *, max_results: int = 5, timeout: float = 10.0) -> str:
    """Search with typed parameters.

    Args:
        query: Search query.
        max_results: Maximum results.
        timeout: Request timeout.

    Returns:
        A summary string.
    """
    return f"query={query} max_results={max_results}({type(max_results).__name__}) timeout={timeout}({type(timeout).__name__})"


class TestParameterValidation:
    """Tests for parameter validation and type coercion in call_tool."""

    @pytest.fixture
    def route_table_with_validated_tool(self, mock_registry: MagicMock) -> RouteTable:
        """Create a RouteTable with a tool that has a parameters_model."""
        tool = Tool.from_function(add)
        mock_registry._tools = {"add": tool}
        return RouteTable(mock_registry)

    @pytest.fixture
    def route_table_with_search_tool(self, mock_registry: MagicMock) -> RouteTable:
        """Create a RouteTable with a search tool that has optional typed params."""
        tool = Tool.from_function(search)
        mock_registry._tools = {"search": tool}
        return RouteTable(mock_registry)

    @pytest.mark.asyncio
    async def test_string_args_coerced_to_int(
        self, route_table_with_validated_tool: RouteTable
    ) -> None:
        """String arguments should be coerced to int when parameters_model is present."""
        server = route_table_to_mcp_server(route_table_with_validated_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": "3", "b": "4"})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "7"

    @pytest.mark.asyncio
    async def test_string_args_coerced_for_optional_params(
        self, route_table_with_search_tool: RouteTable
    ) -> None:
        """String values for optional int/float params should be coerced."""
        server = route_table_to_mcp_server(route_table_with_search_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "search",
                {"query": "test", "max_results": "8", "timeout": "15.5"},
            )
            assert get_field(result, "is_error", "isError") is False
            text = result.content[0].text
            assert "max_results=8(int)" in text
            assert "timeout=15.5(float)" in text

    @pytest.mark.asyncio
    async def test_default_params_used_when_omitted(
        self, route_table_with_search_tool: RouteTable
    ) -> None:
        """Default values should be used when optional params are omitted."""
        server = route_table_to_mcp_server(route_table_with_search_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool("search", {"query": "hello"})
            assert get_field(result, "is_error", "isError") is False
            text = result.content[0].text
            assert "max_results=5(int)" in text
            assert "timeout=10.0(float)" in text

    @pytest.mark.asyncio
    async def test_correct_types_pass_through(
        self, route_table_with_validated_tool: RouteTable
    ) -> None:
        """Correctly typed arguments should pass through without issue."""
        server = route_table_to_mcp_server(route_table_with_validated_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": 10, "b": 20})
            assert get_field(result, "is_error", "isError") is False
            assert result.content[0].text == "30"

    @pytest.mark.asyncio
    async def test_all_params_as_strings(
        self, route_table_with_search_tool: RouteTable
    ) -> None:
        """All params as strings (Codex-like behavior) should be coerced."""
        server = route_table_to_mcp_server(route_table_with_search_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "search",
                {"query": "test query", "max_results": "3", "timeout": "5.0"},
            )
            assert get_field(result, "is_error", "isError") is False
            text = result.content[0].text
            assert "query=test query" in text
            assert "max_results=3(int)" in text
            assert "timeout=5.0(float)" in text

    @pytest.mark.asyncio
    async def test_invalid_string_coercion_returns_error(
        self, route_table_with_validated_tool: RouteTable
    ) -> None:
        """Non-numeric string for int param should return an error."""
        server = route_table_to_mcp_server(route_table_with_validated_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool("add", {"a": "abc", "b": "4"})
            assert get_field(result, "is_error", "isError") is True

    @pytest.mark.asyncio
    async def test_bool_param_coerced_from_string(
        self, mock_registry: MagicMock
    ) -> None:
        """String 'true'/'false' should be coerced to bool."""

        def check(query: str, *, verbose: bool = False) -> str:
            """Check with bool param.

            Args:
                query: Query string.
                verbose: Verbose flag.

            Returns:
                Result string.
            """
            return f"verbose={verbose}({type(verbose).__name__})"

        tool = Tool.from_function(check)
        mock_registry._tools = {"check": tool}
        route_table = RouteTable(mock_registry)

        server = route_table_to_mcp_server(route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "check", {"query": "test", "verbose": "true"}
            )
            assert get_field(result, "is_error", "isError") is False
            assert "verbose=True(bool)" in result.content[0].text

    @pytest.mark.asyncio
    async def test_missing_required_arg_names_field(
        self, route_table_with_search_tool: RouteTable
    ) -> None:
        """A missing required argument is reported to the client by name."""
        server = route_table_to_mcp_server(route_table_with_search_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool("search", {})
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'search'" in text
        assert "Missing required field 'query'" in text
        assert "execution failed" not in text

    @pytest.mark.asyncio
    async def test_wrong_type_arg_names_field(
        self, route_table_with_search_tool: RouteTable
    ) -> None:
        """A wrongly typed argument is reported to the client by name."""
        server = route_table_to_mcp_server(route_table_with_search_tool)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "search", {"query": "x", "max_results": "lots"}
            )
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'search'" in text
        assert "max_results" in text
        assert "Expected int" in text
        assert "execution failed" not in text

    @pytest.mark.asyncio
    async def test_tool_body_error_still_hidden_after_validation(
        self, mock_registry: MagicMock
    ) -> None:
        """Valid arguments reaching a raising tool body keep the stable message."""

        def leaky(path: str) -> str:
            """Raise an error carrying an internal path.

            Args:
                path: Any string.

            Returns:
                Never returns.
            """
            raise RuntimeError("/srv/secret/config.yaml unreadable")

        mock_registry._tools = {"leaky": Tool.from_function(leaky)}
        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("leaky", {"path": "x"})
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Tool 'leaky' execution failed" in text
        assert "/srv/secret" not in text
        assert "Invalid arguments" not in text

    @pytest.mark.asyncio
    async def test_proxy_tool_missing_arg_names_field(
        self, mock_registry: MagicMock
    ) -> None:
        """A proxy tool's schema validation reaches the client like a model's."""

        def proxy(**kwargs: Any) -> dict[str, Any]:
            """Echo the received arguments."""
            return kwargs

        tool = Tool(
            name="proxy",
            description="proxy tool",
            parameters={
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
                "additionalProperties": False,
            },
            callable=proxy,
        )
        mock_registry._tools = {"proxy": tool}
        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("proxy", {})
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'proxy'" in text
        assert "Required property 'q' is missing" in text
        assert "execution failed" not in text

    @pytest.mark.asyncio
    async def test_proxy_generic_object_schema_keeps_args(
        self, mock_registry: MagicMock
    ) -> None:
        """A schema with no declared properties must not drop every argument."""

        def proxy(**kwargs: Any) -> dict[str, Any]:
            """Echo the received arguments."""
            return kwargs

        tool = Tool(
            name="proxy",
            description="generic proxy tool",
            parameters={"type": "object"},
            callable=proxy,
        )
        mock_registry._tools = {"proxy": tool}
        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("proxy", {"x": 1})
        assert get_field(result, "is_error", "isError") is False
        assert json.loads(result.content[0].text) == {"x": 1}

    @pytest.mark.asyncio
    async def test_proxy_tool_rejects_undeclared_args(
        self, mock_registry: MagicMock
    ) -> None:
        """A proxy schema with additionalProperties false rejects unknown keys."""

        def proxy(**kwargs: Any) -> dict[str, Any]:
            """Echo the received arguments."""
            return kwargs

        tool = Tool(
            name="proxy",
            description="proxy tool",
            parameters={
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
                "additionalProperties": False,
            },
            callable=proxy,
        )
        mock_registry._tools = {"proxy": tool}
        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("proxy", {"q": "ok", "junk": 1})
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'proxy'" in text
        assert "junk" in text
        assert "not allowed" in text

    @pytest.mark.asyncio
    async def test_proxy_tool_bool_string_coerced(
        self, mock_registry: MagicMock
    ) -> None:
        """MCP's string-boolean coercion also applies to proxy schemas."""

        def proxy(**kwargs: Any) -> dict[str, Any]:
            """Echo the received arguments."""
            return kwargs

        tool = Tool(
            name="proxy",
            description="proxy tool",
            parameters={
                "type": "object",
                "properties": {
                    "q": {"type": "string"},
                    "verbose": {"type": "boolean"},
                },
                "required": ["q"],
            },
            callable=proxy,
        )
        mock_registry._tools = {"proxy": tool}
        server = route_table_to_mcp_server(RouteTable(mock_registry))
        async with create_test_client(server) as client:
            result = await client.call_tool("proxy", {"q": "ok", "verbose": "true"})
        assert get_field(result, "is_error", "isError") is False
        assert json.loads(result.content[0].text)["verbose"] is True


# ---------------------------------------------------------------------------
# 9. tools/list cache hints (MCP spec 2026-07-28)
# ---------------------------------------------------------------------------


class TestListToolsCacheHints:
    """Tests for ttlMs / cacheScope hints on tools/list responses."""

    @pytest.mark.asyncio
    async def test_cache_hints_forwarded_when_supported(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Cache hints should appear in list_tools response on supported SDKs."""
        from toolregistry_server.adapters.mcp._compat import supports_list_tools_cache

        server = route_table_to_mcp_server(
            route_table_with_tools,
            list_tools_ttl_ms=60000,
            list_tools_cache_scope="public",
        )
        async with create_test_client(server) as client:
            result = await client.list_tools()
            assert len(result.tools) > 0
            if supports_list_tools_cache():
                assert get_field(result, "ttl_ms", "ttlMs") == 60000
                assert get_field(result, "cache_scope", "cacheScope") == "public"

    @pytest.mark.asyncio
    async def test_default_cache_hints_allow_five_minutes(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """listen streams can invalidate the cache, so the default is non-zero."""
        from toolregistry_server.adapters.mcp._compat import supports_list_tools_cache
        from toolregistry_server.adapters.mcp.adapter import (
            DEFAULT_TOOLS_LIST_TTL_MS,
        )

        assert DEFAULT_TOOLS_LIST_TTL_MS == 300_000
        server = route_table_to_mcp_server(route_table_with_tools)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            assert len(result.tools) > 0
            if supports_list_tools_cache():
                assert get_field(result, "ttl_ms", "ttlMs") == 300_000
                assert get_field(result, "cache_scope", "cacheScope") == "private"

    @pytest.mark.asyncio
    async def test_ttl_is_configurable(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """An operator can opt into caching once invalidation is trusted."""
        from toolregistry_server.adapters.mcp._compat import supports_list_tools_cache

        server = route_table_to_mcp_server(
            route_table_with_tools, list_tools_ttl_ms=120_000
        )
        async with create_test_client(server) as client:
            result = await client.list_tools()
            if supports_list_tools_cache():
                assert get_field(result, "ttl_ms", "ttlMs") == 120_000
                assert get_field(result, "cache_scope", "cacheScope") == "private"

    @pytest.mark.asyncio
    async def test_zero_ttl_still_means_never_cache(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """An explicit 0 is honoured rather than replaced by the default."""
        from toolregistry_server.adapters.mcp._compat import supports_list_tools_cache

        server = route_table_to_mcp_server(route_table_with_tools, list_tools_ttl_ms=0)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            if supports_list_tools_cache():
                assert get_field(result, "ttl_ms", "ttlMs") == 0


# ---------------------------------------------------------------------------
# 9b. subscriptions/listen (MCP spec 2026-07-28, SEP-2575)
# ---------------------------------------------------------------------------


class TestSubscriptionsListen:
    """Modern-era clients learn about route changes over a listen stream.

    The 2026-07-28 wire has no standing notification channel, so a
    ``tools/list_changed`` sent on ``Connection`` is dropped.  The event
    must instead reach the client through the ``subscriptions/listen``
    request whose response is the stream (#107).  The native server owns
    that transport, so these tests drive its real dispatcher rather than an
    official SDK in-memory session.
    """

    @staticmethod
    def _subscription_request():
        from toolregistry_server.adapters.mcp.native_server import mcp_server

        from toolregistry_server._vendor.httpserver import Request

        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "subscriptions/listen",
            "params": {
                "notifications": {"toolsListChanged": True},
                "_meta": {
                    mcp_server.PROTOCOL_VERSION_META_KEY: "2026-07-28",
                    mcp_server.CLIENT_CAPABILITIES_META_KEY: {},
                },
            },
        }
        return Request(
            "POST",
            "/",
            "",
            {
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2026-07-28",
                "mcp-method": "subscriptions/listen",
            },
            json.dumps(message).encode(),
            ("127.0.0.1", 1234),
        )

    @staticmethod
    async def _next_event(stream, timeout: float = 2.0):
        async def read():
            async for chunk in stream._generator:
                if chunk.startswith("event: message"):
                    payload = chunk.split("data: ", 1)[1].strip()
                    return json.loads(payload)
            return None

        return await asyncio.wait_for(read(), timeout)

    @pytest.mark.asyncio
    async def test_route_change_reaches_listen_stream(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """A change published for the route table arrives on the stream."""
        server = route_table_to_mcp_server(route_table_with_tools)
        transport = server.create_streamable_http_transport(json_response=False)
        stream = await transport.handle(self._subscription_request())
        assert stream.status_code == 200
        try:
            ack = await self._next_event(stream)
            assert ack["method"] == "notifications/subscriptions/acknowledged"
            assert ack["params"]["notifications"] == {"toolsListChanged": True}

            route_table_with_tools.refresh_all()
            event = await self._next_event(stream)
            assert event["method"] == "notifications/tools/list_changed"
        finally:
            await transport.shutdown()

    @pytest.mark.asyncio
    async def test_default_ttl_is_stale_for_a_client_that_does_not_listen(
        self,
    ) -> None:
        """The server serves current state and a non-zero cache TTL.

        The removed SDK client cached this response for ``ttlMs``; that is a
        client behaviour.  The native contract is that the server emits the
        TTL and always answers from the live route table, so a client that
        does not listen is the one that can go stale.
        """
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.register(add)
        registry.register(multiply)
        route_table = RouteTable(registry)
        server = route_table_to_mcp_server(route_table)
        transport = server.create_streamable_http_transport(json_response=True)
        from toolregistry_server._vendor.httpserver import Request

        async def list_tools():
            request = Request(
                "POST",
                "/",
                "",
                {
                    "content-type": "application/json",
                    "accept": "application/json, text/event-stream",
                    "mcp-protocol-version": "2026-07-28",
                    "mcp-method": "tools/list",
                },
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/list",
                        "params": {
                            "_meta": {
                                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                "io.modelcontextprotocol/clientCapabilities": {},
                            }
                        },
                    }
                ).encode(),
                ("127.0.0.1", 1234),
            )
            response = await transport.handle(request)
            return response

        try:
            first = await list_tools()
            assert first.status_code == 200
            body = json.loads(first.body)
            assert {t["name"] for t in body["result"]["tools"]} == {
                "add",
                "multiply",
            }
            assert body["result"]["ttlMs"] == 300000

            route_table.disable("add", "probe")
            # The server is never stale; a non-listening client is, because
            # it may reuse the response for the advertised ttlMs.
            second = await list_tools()
            assert {t["name"] for t in json.loads(second.body)["result"]["tools"]} == {
                "multiply"
            }
        finally:
            await transport.shutdown()

    @pytest.mark.asyncio
    async def test_listen_event_invalidates_a_cached_tool_list(self) -> None:
        """A listening client can drop the cached list on the event."""
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.register(add)
        registry.register(multiply)
        route_table = RouteTable(registry)
        server = route_table_to_mcp_server(route_table)
        transport = server.create_streamable_http_transport(json_response=False)
        stream = await transport.handle(self._subscription_request())
        try:
            await self._next_event(stream)
            route_table.disable("add", "probe")
            event = await self._next_event(stream)
            assert event["method"] == "notifications/tools/list_changed"

            listed = await server.handle_message(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                protocol_version="2025-11-25",
                session_id="native-listen-test",
            )
            assert {t["name"] for t in listed["result"]["tools"]} == {"multiply"}
        finally:
            await transport.shutdown()

    @pytest.mark.asyncio
    async def test_no_event_without_a_change(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """The stream stays quiet until something actually changes."""
        server = route_table_to_mcp_server(route_table_with_tools)
        transport = server.create_streamable_http_transport(json_response=False)
        stream = await transport.handle(self._subscription_request())
        try:
            await self._next_event(stream)
            pending = asyncio.create_task(self._next_event(stream))
            await asyncio.sleep(0.2)
            assert not pending.done(), "an unchanged route table emitted an event"
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending
        finally:
            await transport.shutdown()


class TestRouteChangeOutsideLoop:
    """A route change with no running loop must not leave a coroutine behind."""

    def test_no_unawaited_coroutine_warning(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """Building or mutating a server from sync code is normal (#110)."""
        import gc
        import warnings

        route_table_to_mcp_server(route_table_with_tools)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            route_table_with_tools.refresh_all()
            gc.collect()

        never_awaited = [w for w in caught if "was never awaited" in str(w.message)]
        assert not never_awaited, never_awaited


# ---------------------------------------------------------------------------
# 10. outputSchema / structuredContent (MCP spec 2026-07-28)
# ---------------------------------------------------------------------------

_STATS_SCHEMA = {
    "type": "object",
    "properties": {"count": {"type": "integer"}},
    "required": ["count"],
}


def _route_table_with_output_schema(
    func, tool_name: str, output_schema: dict | None = None
) -> RouteTable:
    """Build a RouteTable from a real Tool, optionally with output_schema."""
    tool = Tool.from_function(func, name=tool_name)
    if output_schema is not None:
        tool.metadata.extra["output_schema"] = output_schema
    registry = MagicMock()
    registry._tools = {tool_name: tool}
    registry.is_enabled = MagicMock(return_value=True)
    registry.get_disable_reason = MagicMock(return_value=None)
    return RouteTable(registry)


def stats() -> dict:
    """Return a small stats object.

    Returns:
        A dict with a count.
    """
    return {"count": 2}


class TestOutputSchema:
    """outputSchema advertisement and structuredContent emission."""

    def test_route_entry_picks_up_output_schema(self) -> None:
        """metadata.extra['output_schema'] should populate RouteEntry."""
        rt = _route_table_with_output_schema(stats, "stats", _STATS_SCHEMA)
        assert rt.get_route("stats").output_schema == _STATS_SCHEMA

    def test_route_entry_defaults_to_none(self) -> None:
        """No output_schema in extra should default to None."""
        rt = _route_table_with_output_schema(stats, "stats")
        assert rt.get_route("stats").output_schema is None

    @pytest.mark.asyncio
    async def test_list_tools_advertises_output_schema(self) -> None:
        """tools/list should include outputSchema when declared."""
        rt = _route_table_with_output_schema(stats, "stats", _STATS_SCHEMA)
        server = route_table_to_mcp_server(rt)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            tool = result.tools[0]
            assert get_field(tool, "output_schema", "outputSchema") == _STATS_SCHEMA

    @pytest.mark.asyncio
    async def test_list_tools_omits_output_schema_when_absent(self) -> None:
        """tools/list should not include outputSchema when not declared."""
        rt = _route_table_with_output_schema(stats, "stats")
        server = route_table_to_mcp_server(rt)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            tool = result.tools[0]
            assert get_field(tool, "output_schema", "outputSchema") is None

    @pytest.mark.asyncio
    async def test_call_tool_returns_structured_content(self) -> None:
        """tools/call should return structuredContent when outputSchema is declared."""
        rt = _route_table_with_output_schema(stats, "stats", _STATS_SCHEMA)
        server = route_table_to_mcp_server(rt)
        async with create_test_client(server) as client:
            result = await client.call_tool("stats", {})
            assert get_field(result, "is_error", "isError") is False
            structured = get_field(result, "structured_content", "structuredContent")
            assert structured == {"count": 2}
            assert json.loads(result.content[0].text) == {"count": 2}

    @pytest.mark.asyncio
    async def test_no_structured_content_without_output_schema(self) -> None:
        """tools/call should not return structuredContent without outputSchema."""
        rt = _route_table_with_output_schema(stats, "stats")
        server = route_table_to_mcp_server(rt)
        async with create_test_client(server) as client:
            result = await client.call_tool("stats", {})
            assert get_field(result, "structured_content", "structuredContent") is None
            assert json.loads(result.content[0].text) == {"count": 2}


# ---------------------------------------------------------------------------
# 11. Extended content types: audio, resource_link, resource (MCP 2026-07-28)
# ---------------------------------------------------------------------------


class TestExtendedContentTypes:
    """Tests for audio, resource_link, and embedded resource content blocks."""

    @pytest.mark.asyncio
    async def test_audio_content_block(self, mock_registry: MagicMock) -> None:
        """Audio content blocks should become MCP AudioContent."""
        from mcp.types import AudioContent

        def audio_tool() -> list:
            """Return an audio content block."""
            return [
                {"type": "audio", "data": "base64audio", "mimeType": "audio/wav"},
            ]

        tool = MagicMock()
        tool.name = "audio_tool"
        tool.namespace = "default"
        tool.method_name = "audio_tool"
        tool.description = "Return audio."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = audio_tool
        tool.is_async = False

        mock_registry._tools = {"audio_tool": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("audio_tool", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 1
            assert isinstance(result.content[0], AudioContent)
            assert result.content[0].data == "base64audio"
            assert get_field(result.content[0], "mime_type", "mimeType") == "audio/wav"

    @pytest.mark.asyncio
    async def test_resource_link_content_block(self, mock_registry: MagicMock) -> None:
        """Resource link content blocks should become MCP ResourceLink."""
        from mcp.types import ResourceLink

        def link_tool() -> list:
            """Return a resource link."""
            return [
                {
                    "type": "resource_link",
                    "uri": "file:///tmp/report.json",
                    "name": "report.json",
                    "mimeType": "application/json",
                },
            ]

        tool = MagicMock()
        tool.name = "link_tool"
        tool.namespace = "default"
        tool.method_name = "link_tool"
        tool.description = "Return a link."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = link_tool
        tool.is_async = False

        mock_registry._tools = {"link_tool": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("link_tool", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 1
            assert isinstance(result.content[0], ResourceLink)
            assert str(result.content[0].uri) == "file:///tmp/report.json"
            assert result.content[0].name == "report.json"

    @pytest.mark.asyncio
    async def test_embedded_resource_content_block(
        self, mock_registry: MagicMock
    ) -> None:
        """Embedded resource content blocks should become MCP EmbeddedResource."""
        from mcp.types import EmbeddedResource

        def embed_tool() -> list:
            """Return an embedded resource."""
            return [
                {
                    "type": "resource",
                    "resource": {
                        "uri": "file:///main.rs",
                        "text": "fn main() {}",
                        "mimeType": "text/x-rust",
                    },
                },
            ]

        tool = MagicMock()
        tool.name = "embed_tool"
        tool.namespace = "default"
        tool.method_name = "embed_tool"
        tool.description = "Return embedded resource."
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = embed_tool
        tool.is_async = False

        mock_registry._tools = {"embed_tool": tool}

        route_table = RouteTable(mock_registry)
        server = route_table_to_mcp_server(route_table)

        async with create_test_client(server) as client:
            result = await client.call_tool("embed_tool", {})
            assert get_field(result, "is_error", "isError") is False
            assert len(result.content) == 1
            assert isinstance(result.content[0], EmbeddedResource)
            assert result.content[0].resource.text == "fn main() {}"


# ---------------------------------------------------------------------------
# call_deferred integration
# ---------------------------------------------------------------------------


class TestCallDeferred:
    """Tests for call_deferred proxy tool via MCP adapter."""

    @pytest.fixture
    def discovery_route_table(self) -> RouteTable:
        """RouteTable with tool discovery enabled and a deferred tool."""
        import dataclasses

        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import Tool

        registry = ToolRegistry(tool_discovery=True)

        def search(query: str, limit: int = 10) -> str:
            """Search for items."""
            return f"results for '{query}' (limit={limit})"

        tool = Tool.from_function(search)
        tool = dataclasses.replace(
            tool,
            metadata=dataclasses.replace(tool.metadata, defer=True),
        )
        registry.register(tool)

        return RouteTable(registry)

    async def test_call_deferred_in_list_tools(
        self, discovery_route_table: RouteTable
    ) -> None:
        """call_deferred appears in tools/list as a non-deferred tool."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            names = [t.name for t in result.tools]
            assert "call_deferred" in names
            assert "discover_tools" in names
            assert "search" not in names

    async def test_call_deferred_invokes_deferred_tool(
        self, discovery_route_table: RouteTable
    ) -> None:
        """call_deferred can invoke a deferred tool by name."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred",
                {"_target_tool": "search", "query": "hello", "limit": 5},
            )
            text = result.content[0].text
            assert "hello" in text
            assert "limit=5" in text

    async def test_deferred_tool_can_be_called_by_name(
        self, discovery_route_table: RouteTable
    ) -> None:
        """Deferred tools remain callable after they are discovered."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool("search", {"query": "hello"})

        assert get_field(result, "is_error", "isError") is False
        assert "results for 'hello'" in result.content[0].text

    async def test_call_deferred_rejects_non_deferred(
        self, discovery_route_table: RouteTable
    ) -> None:
        """call_deferred raises when targeting a non-deferred tool."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred",
                {"_target_tool": "discover_tools"},
            )
            assert get_field(result, "is_error", "isError")

    async def test_call_deferred_target_argument_error_names_target(
        self, discovery_route_table: RouteTable
    ) -> None:
        """Missing arguments for the deferred target reach the client by name."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred",
                {"_target_tool": "search"},
            )
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'search'" in text
        assert "Missing required field 'query'" in text
        assert "execution failed" not in text

    async def test_call_deferred_target_wrong_type_names_field(
        self, discovery_route_table: RouteTable
    ) -> None:
        """A wrongly typed deferred target argument is reported to the client."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred",
                {"_target_tool": "search", "query": "x", "limit": "many"},
            )
        assert get_field(result, "is_error", "isError") is True
        text = result.content[0].text
        assert "Invalid arguments for tool 'search'" in text
        assert "limit" in text
        assert "Expected int" in text
        assert "execution failed" not in text

    async def test_call_deferred_target_bool_string_coerced(self) -> None:
        """MCP string-boolean coercion reaches a deferred target's schema."""
        import dataclasses

        from toolregistry import ToolRegistry

        registry = ToolRegistry(tool_discovery=True)

        def check(query: str, flag: bool = False) -> str:
            """Check with a bool parameter."""
            return f"flag={flag}({type(flag).__name__})"

        tool = Tool.from_function(check)
        tool = dataclasses.replace(
            tool,
            metadata=dataclasses.replace(tool.metadata, defer=True),
        )
        registry.register(tool)
        server = route_table_to_mcp_server(RouteTable(registry))
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred",
                {"_target_tool": "check", "query": "x", "flag": "true"},
            )
        assert get_field(result, "is_error", "isError") is False
        assert "flag=True(bool)" in result.content[0].text

    async def test_call_deferred_model_target_transforms_once(self) -> None:
        """A transforming validator runs once, not once per validation pass."""
        import dataclasses
        from typing import Annotated

        from toolregistry import ToolRegistry
        from toolregistry._vendor.validate import FieldValidator

        registry = ToolRegistry(tool_discovery=True)

        def show(v: Annotated[str, FieldValidator(lambda value: value + "!")]) -> str:
            """Return the transformed value."""
            return v

        tool = Tool.from_function(show)
        tool = dataclasses.replace(
            tool,
            metadata=dataclasses.replace(tool.metadata, defer=True),
        )
        registry.register(tool)
        server = route_table_to_mcp_server(RouteTable(registry))
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "call_deferred", {"_target_tool": "show", "v": "x"}
            )
        assert get_field(result, "is_error", "isError") is False
        assert result.content[0].text == "x!"

    async def test_disabled_deferred_target_does_not_disclose_schema(
        self, discovery_route_table: RouteTable
    ) -> None:
        """A disabled target is not validated, so its fields are not named."""
        discovery_route_table.disable("search", "maintenance")
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool("call_deferred", {"_target_tool": "search"})
        assert get_field(result, "is_error", "isError") is True
        assert "Missing required field 'query'" not in result.content[0].text

    async def test_discover_tools_returns_deferred_schema(
        self, discovery_route_table: RouteTable
    ) -> None:
        """discover_tools returns full schema for deferred tools."""
        server = route_table_to_mcp_server(discovery_route_table)
        async with create_test_client(server) as client:
            result = await client.call_tool(
                "discover_tools",
                {"query": "search"},
            )
            data = json.loads(result.content[0].text)
            assert len(data) >= 1
            assert data[0]["name"] == "search"
            assert data[0]["deferred"] is True
            assert "schema" in data[0]


# ---------------------------------------------------------------------------
# CompatProxy unit tests
# ---------------------------------------------------------------------------


class TestCompatProxy:
    """Unit tests for CompatProxy snake/camelCase resolution."""

    def test_snake_to_camel_fallback(self):
        """Resolves snake_case when object only has camelCase."""

        class FakeResult:
            isError = False
            inputSchema = {"type": "object"}

        proxy = CompatProxy(FakeResult())
        assert proxy.is_error is False
        assert proxy.input_schema == {"type": "object"}

    def test_camel_to_snake_fallback(self):
        """Resolves camelCase when object only has snake_case."""

        class FakeResult:
            is_error = True
            input_schema = {"type": "object"}

        proxy = CompatProxy(FakeResult())
        assert proxy.isError is True
        assert proxy.inputSchema == {"type": "object"}

    def test_direct_name_preferred(self):
        """When both conventions exist, the requested name wins."""

        class FakeResult:
            is_error = "snake"
            isError = "camel"

        proxy = CompatProxy(FakeResult())
        assert proxy.is_error == "snake"
        assert proxy.isError == "camel"

    def test_missing_attr_raises(self):
        """Truly missing attributes raise AttributeError."""

        class FakeResult:
            pass

        proxy = CompatProxy(FakeResult())
        with pytest.raises(AttributeError):
            _ = proxy.nonexistent_field

    def test_iter_delegation(self):
        """__iter__ delegates to the wrapped object."""
        proxy = CompatProxy([1, 2, 3])
        assert list(proxy) == [1, 2, 3]

    def test_len_delegation(self):
        """__len__ delegates to the wrapped object."""
        proxy = CompatProxy([1, 2, 3])
        assert len(proxy) == 3

    def test_getitem_delegation(self):
        """__getitem__ delegates to the wrapped object."""
        proxy = CompatProxy(["a", "b", "c"])
        assert proxy[1] == "b"

    def test_bool_delegation(self):
        """__bool__ delegates to the wrapped object."""
        assert bool(CompatProxy([1]))
        assert not bool(CompatProxy([]))


# ---------------------------------------------------------------------------
# 9. Tool annotations and title
# ---------------------------------------------------------------------------


def _core_has_execution_hints() -> bool:
    """Whether the installed toolregistry defines the hint metadata fields.

    CI installs ``toolregistry`` from PyPI, which can predate the fields
    this test class exercises; the adapter degrades to no annotations
    there, so the tests are skipped instead of constructing an invalid
    ``ToolMetadata``.
    """
    from dataclasses import fields

    from toolregistry.tools.tool import ToolMetadata

    return "read_only_hint" in {f.name for f in fields(ToolMetadata)}


@pytest.mark.skipif(
    not _core_has_execution_hints(),
    reason="installed toolregistry predates execution hints",
)
class TestToolAnnotations:
    """MCP ``title`` / ``annotations`` derived from ToolMetadata (#280)."""

    @pytest.fixture
    def annotated_table(self) -> RouteTable:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata, ToolTag

        registry = ToolRegistry()

        def current_time() -> str:
            """Return the current time."""
            return "now"

        def remove_file(path: str) -> str:
            """Remove a file."""
            return path

        def tagged_reader() -> str:
            """Read state declared through tags only."""
            return "state"

        def plain(value: int) -> int:
            """Echo a value."""
            return value

        registry.register(
            Tool.from_function(
                current_time,
                metadata=ToolMetadata(title="Current Time", read_only_hint=True),
            )
        )
        registry.register(
            Tool.from_function(
                remove_file,
                metadata=ToolMetadata(destructive_hint=True, idempotent_hint=False),
            )
        )
        registry.register(
            Tool.from_function(
                tagged_reader, metadata=ToolMetadata(tags={ToolTag.READ_ONLY})
            )
        )
        registry.register(Tool.from_function(plain))
        return RouteTable(registry)

    @staticmethod
    async def _tools_by_name(table: RouteTable) -> dict:
        server = route_table_to_mcp_server(table)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            return {t.name: t for t in result.tools}

    @pytest.mark.asyncio
    async def test_title_is_exported(self, annotated_table: RouteTable) -> None:
        tools = await self._tools_by_name(annotated_table)
        assert get_field(tools["current_time"], "title", "title") == "Current Time"

    @pytest.mark.asyncio
    async def test_read_only_hint(self, annotated_table: RouteTable) -> None:
        tools = await self._tools_by_name(annotated_table)
        annotations = tools["current_time"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is True
        # A read-only tool that declared no destructive signal resolves to
        # destructiveHint=false rather than the protocol default.
        assert get_field(annotations, "destructive_hint", "destructiveHint") is False

    @pytest.mark.asyncio
    async def test_destructive_and_idempotent_hints(
        self, annotated_table: RouteTable
    ) -> None:
        tools = await self._tools_by_name(annotated_table)
        annotations = tools["remove_file"].annotations
        assert get_field(annotations, "destructive_hint", "destructiveHint") is True
        assert get_field(annotations, "idempotent_hint", "idempotentHint") is False
        # Unset stays unset; the adapter must not fabricate a default.
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is None

    @pytest.mark.asyncio
    async def test_tag_derived_hints_need_opt_in(
        self, annotated_table: RouteTable
    ) -> None:
        # A policy tag alone publishes nothing (#136).
        tools = await self._tools_by_name(annotated_table)
        assert tools["tagged_reader"].annotations is None

        opted_in = RouteTable(
            annotated_table._registry, emit_derived_execution_hints=True
        )
        tools = await self._tools_by_name(opted_in)
        annotations = tools["tagged_reader"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is True
        assert get_field(annotations, "destructive_hint", "destructiveHint") is False

    @pytest.mark.asyncio
    async def test_unannotated_tool_keeps_minimal_shape(
        self, annotated_table: RouteTable
    ) -> None:
        tools = await self._tools_by_name(annotated_table)
        plain = tools["plain"]
        assert plain.annotations is None
        assert get_field(plain, "title", "title") is None
        assert plain.description == "Echo a value."

    def test_make_tool_annotations_returns_none_without_hints(self) -> None:
        from toolregistry_server.adapters.mcp._compat import make_tool_annotations

        assert make_tool_annotations({}) is None


def test_annotation_serialization_uses_camel_case() -> None:
    """Annotations serialize to the spec's camelCase keys on both SDKs.

    The Python field spelling differs between SDK generations, but the wire
    format does not; a host only ever sees the serialized form. Asserting on
    ``model_dump`` catches a mapping that builds a model with unrecognised
    snake_case fields, which the v1 SDK silently accepts.
    """
    from toolregistry_server.adapters.mcp._compat import make_tool_annotations

    annotations = make_tool_annotations(
        {
            "read_only_hint": True,
            "destructive_hint": False,
            "idempotent_hint": True,
            "open_world_hint": True,
        }
    )
    dumped = annotations.model_dump(by_alias=True, exclude_none=True)
    assert dumped == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


# ---------------------------------------------------------------------------
# Session tracking for tools/list_changed (#107)
# ---------------------------------------------------------------------------


class TestTrackableSession:
    """v2 handlers see a per-request session; notifications need the connection."""

    def test_prefers_the_connection(self):
        from types import SimpleNamespace

        from toolregistry_server.adapters.mcp._compat import trackable_session

        connection = object()
        ctx = SimpleNamespace(session=SimpleNamespace(_connection=connection))

        assert trackable_session(ctx) is connection

    def test_falls_back_to_the_session(self):
        from types import SimpleNamespace

        from toolregistry_server.adapters.mcp._compat import trackable_session

        session = SimpleNamespace()
        ctx = SimpleNamespace(session=session)

        assert trackable_session(ctx) is session

    def test_skips_a_connection_without_a_channel(self):
        """A connection that cannot push is not tracked (#111)."""
        from types import SimpleNamespace

        from toolregistry_server.adapters.mcp._compat import trackable_session

        connection = SimpleNamespace(has_standalone_channel=False)
        ctx = SimpleNamespace(session=SimpleNamespace(_connection=connection))

        assert trackable_session(ctx) is None

    @pytest.mark.skipif(MCP_VERSION < 2, reason="modern era is SDK v2 only")
    def test_skips_a_modern_connection_even_with_a_channel(self):
        """Modern-era change notifications only ride listen streams (#110)."""
        from types import SimpleNamespace

        from toolregistry_server.adapters.mcp._compat import trackable_session

        connection = SimpleNamespace(
            has_standalone_channel=True, protocol_version="2026-07-28"
        )
        ctx = SimpleNamespace(session=SimpleNamespace(_connection=connection))

        assert trackable_session(ctx) is None

    @pytest.mark.skipif(MCP_VERSION < 2, reason="modern era is SDK v2 only")
    def test_tracks_a_handshake_connection(self):
        """Handshake-era clients still receive the notification (#107)."""
        from types import SimpleNamespace

        from toolregistry_server.adapters.mcp._compat import trackable_session

        connection = SimpleNamespace(
            has_standalone_channel=True, protocol_version="2025-11-25"
        )
        ctx = SimpleNamespace(session=SimpleNamespace(_connection=connection))

        assert trackable_session(ctx) is connection

    @pytest.mark.asyncio
    async def test_native_handshake_tracks_the_transport_context(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """A handshake call gets the native transport context."""
        server = route_table_to_mcp_server(route_table_with_tools)
        transport = server.create_streamable_http_transport(
            json_response=True,
            session_owner=lambda request: getattr(request.state, "principal", None),
        )
        from toolregistry_server._vendor.httpserver import Request

        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "native-test", "version": "1"},
            },
        }
        request = Request(
            "POST",
            "/",
            "",
            {
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
            },
            json.dumps(initialize).encode(),
            ("127.0.0.1", 1234),
        )
        response = await transport.handle(request)
        session_id = response.headers["mcp-session-id"]
        initialized = await transport.handle(
            Request(
                "POST",
                "/",
                "",
                {
                    "content-type": "application/json",
                    "accept": "application/json, text/event-stream",
                    "mcp-session-id": session_id,
                },
                json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                ).encode(),
                ("127.0.0.1", 1234),
            )
        )
        assert initialized.status_code == 202
        listed = await transport.handle(
            Request(
                "POST",
                "/",
                "",
                {
                    "content-type": "application/json",
                    "accept": "application/json, text/event-stream",
                    "mcp-session-id": session_id,
                },
                json.dumps(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
                ).encode(),
                ("127.0.0.1", 1234),
            )
        )
        assert listed.status_code == 200
        # The handshake transport owns the logical session, and a route change
        # is queued on that session even though no ToolRegistry state is
        # created until a tool actually needs a session context.
        assert session_id in transport._http_sessions
        await server.notify_route_change()
        notification = transport._http_sessions[session_id].queue.get_nowait()
        assert notification == {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
        }
        await transport.shutdown()
        assert transport._http_sessions == {}
        assert server._session_contexts == {}

    @pytest.mark.asyncio
    async def test_modern_requests_do_not_leave_transport_context(
        self, route_table_with_tools: RouteTable
    ) -> None:
        """A modern stateless call has no persistent native context."""
        server = route_table_to_mcp_server(route_table_with_tools)
        try:
            response = await server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/list",
                    "params": {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    },
                },
                protocol_version="2026-07-28",
            )
            assert "result" in response
            assert server._session_contexts == {}
            assert server.session_manager.active_session_count == 0
        finally:
            await server.aclose()


# ---------------------------------------------------------------------------
# 9c. Route-level overrides
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _core_has_execution_hints(),
    reason="installed toolregistry predates execution hints",
)
class TestRouteOverridesOnMCP:
    """A route override changes the served payload and nothing else (#137)."""

    @pytest.fixture
    def table(self) -> RouteTable:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata

        registry = ToolRegistry()

        def reader() -> str:
            """Read state."""
            return "state"

        registry.register(
            Tool.from_function(reader, metadata=ToolMetadata(read_only_hint=True))
        )
        return RouteTable(registry)

    @pytest.mark.asyncio
    async def test_parameter_override_reaches_input_schema(self) -> None:
        """A proxy tool has no validation model, so the override is free."""
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import Tool

        registry = ToolRegistry()
        registry.register(
            Tool(
                name="proxy",
                description="Proxy.",
                parameters={"type": "object", "properties": {}},
                callable=lambda **kwargs: kwargs,
            )
        )
        table = RouteTable(registry)
        table.override_parameters(
            "proxy",
            {
                "type": "object",
                "properties": {"q": {"type": "number"}},
                "required": ["q"],
            },
        )
        server = route_table_to_mcp_server(table)
        async with create_test_client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}

        schema = get_field(tools["proxy"], "input_schema", "inputSchema")
        assert schema["properties"]["q"]["type"] == "number"
        assert schema["required"] == ["q"]

    @pytest.mark.asyncio
    async def test_hint_override_can_suppress_annotations(
        self, table: RouteTable
    ) -> None:
        table.override_execution_hints("reader", {})
        server = route_table_to_mcp_server(table)
        async with create_test_client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}

        assert tools["reader"].annotations is None

    @pytest.mark.asyncio
    async def test_hint_override_can_replace_annotations(
        self, table: RouteTable
    ) -> None:
        table.override_execution_hints("reader", {"read_only_hint": False})
        server = route_table_to_mcp_server(table)
        async with create_test_client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}

        annotations = tools["reader"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is False


# ---------------------------------------------------------------------------
# 9d. Declared hints are the default
# ---------------------------------------------------------------------------


class TestDeclaredHintsAreTheDefault:
    """A policy tag alone must not reach a client as an auto-approve claim."""

    @staticmethod
    def _table(emit_derived: bool = False) -> RouteTable:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata, ToolTag

        registry = ToolRegistry()

        def tagged_reader() -> str:
            """Read state declared through tags only."""
            return "state"

        def explicit_reader() -> str:
            """Read state declared explicitly."""
            return "state"

        registry.register(
            Tool.from_function(
                tagged_reader, metadata=ToolMetadata(tags={ToolTag.READ_ONLY})
            )
        )
        registry.register(
            Tool.from_function(
                explicit_reader, metadata=ToolMetadata(read_only_hint=True)
            )
        )
        return RouteTable(registry, emit_derived_execution_hints=emit_derived)

    @staticmethod
    async def _tools(table: RouteTable) -> dict:
        server = route_table_to_mcp_server(table)
        async with create_test_client(server) as client:
            result = await client.list_tools()
            return {t.name: t for t in result.tools}

    @pytest.mark.asyncio
    async def test_tag_only_tool_makes_no_claim(self) -> None:
        tools = await self._tools(self._table())
        assert tools["tagged_reader"].annotations is None

    @pytest.mark.asyncio
    async def test_explicit_hint_is_still_published(self) -> None:
        tools = await self._tools(self._table())
        annotations = tools["explicit_reader"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is True

    @pytest.mark.asyncio
    async def test_opt_in_restores_tag_derived_hints(self) -> None:
        tools = await self._tools(self._table(emit_derived=True))
        annotations = tools["tagged_reader"].annotations
        assert get_field(annotations, "read_only_hint", "readOnlyHint") is True
        assert get_field(annotations, "destructive_hint", "destructiveHint") is False


# ---------------------------------------------------------------------------
# Per-client concurrency wiring (#145)
# ---------------------------------------------------------------------------


class TestClientQuotaWiring:
    """The standalone server throttles a network transport per client."""

    @staticmethod
    def _adapter(monkeypatch, table, **kwargs):
        from toolregistry_server.adapters.mcp import MCPAdapter

        captured = {}
        monkeypatch.setattr(
            MCPAdapter, "run", lambda self, **run_kwargs: captured.update(adapter=self)
        )
        MCPAdapter.create_and_run(table, **kwargs)
        return captured["adapter"]

    def test_a_network_transport_gets_a_limiter(
        self, route_table_with_tools, monkeypatch
    ):
        adapter = self._adapter(
            monkeypatch,
            route_table_with_tools,
            transport="streamable-http",
            client_concurrency=3,
            concurrency_timeout=5,
        )

        assert adapter._client_limiter.default_limit == 3  # noqa: SLF001
        assert adapter._client_limiter.timeout == 5.0  # noqa: SLF001

    def test_stdio_runs_unthrottled(self, route_table_with_tools, monkeypatch):
        adapter = self._adapter(
            monkeypatch, route_table_with_tools, transport="stdio", client_concurrency=3
        )

        assert adapter._client_limiter is None  # noqa: SLF001

    def test_a_bad_limit_fails_at_startup(self, route_table_with_tools, monkeypatch):
        with pytest.raises(ValueError):
            self._adapter(
                monkeypatch,
                route_table_with_tools,
                transport="streamable-http",
                client_concurrency=0,
            )
