"""Tests for the RouteTable module."""

from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from toolregistry import ToolRegistry
from toolregistry.events import ChangeEvent, ChangeEventType
from toolregistry.tools.tool import Tool

from toolregistry_server import RouteEntry, RouteTable
from toolregistry_server.route_table import normalize_parameters_schema


class TestRouteEntry:
    """Tests for the RouteEntry dataclass."""

    def test_route_entry_creation(self) -> None:
        """Test creating a RouteEntry with a Tool reference."""
        handler = lambda x: x  # noqa: E731

        tool = Tool(
            name="calculator-evaluate",
            description="Evaluate a math expression",
            parameters={"type": "object", "properties": {}},
            callable=handler,
            namespace="calculator",
            method_name="evaluate",
        )

        entry = RouteEntry(
            tool=tool,
            path="/tools/calculator/evaluate",
            handler=handler,
            is_async=False,
            enabled=True,
            disable_reason=None,
        )

        assert entry.tool_name == "calculator-evaluate"
        assert entry.namespace == "calculator"
        assert entry.method_name == "evaluate"
        assert entry.path == "/tools/calculator/evaluate"
        assert entry.description == "Evaluate a math expression"
        # Schema is normalized from the tool's parameters (which may
        # include framework-injected fields like toolcall_reason)
        schema = entry.parameters_schema
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert entry.handler is handler
        assert entry.is_async is False
        assert entry.enabled is True
        assert entry.disable_reason is None
        assert entry.tool is tool

    def test_route_entry_disabled(self) -> None:
        """Test creating a disabled RouteEntry."""
        tool = Tool(
            name="test-tool",
            description="A test tool",
            parameters={"type": "object", "properties": {}},
            callable=lambda: None,
            namespace="test",
            method_name="tool",
        )

        entry = RouteEntry(
            tool=tool,
            path="/tools/test/tool",
            handler=lambda: None,
            is_async=False,
            enabled=False,
            disable_reason="Under maintenance",
        )

        assert entry.enabled is False
        assert entry.disable_reason == "Under maintenance"


class TestNormalizeParametersSchema:
    """Tests for canonical server parameter schema normalization."""

    def test_normalizes_empty_schema(self) -> None:
        """Empty schemas become object schemas with properties."""
        assert normalize_parameters_schema({}) == {"type": "object", "properties": {}}

    def test_normalizes_non_object_schema(self) -> None:
        """Non-object parameter schemas become empty object schemas."""
        assert normalize_parameters_schema({"type": "string"}) == {
            "type": "object",
            "properties": {},
        }

    def test_normalizes_missing_properties(self) -> None:
        """Object schemas with missing properties get an empty properties map."""
        assert normalize_parameters_schema({"type": "object"}) == {
            "type": "object",
            "properties": {},
        }

    def test_preserves_valid_schema(self) -> None:
        """Valid object schemas are preserved."""
        schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
        assert normalize_parameters_schema(schema) == schema


def _make_mock_registry() -> MagicMock:
    """Create a mock ToolRegistry that simulates on_change callback behavior."""
    registry = MagicMock()
    registry._tools = {}
    registry.is_enabled = MagicMock(return_value=True)
    registry.get_disable_reason = MagicMock(return_value=None)

    callbacks: list = []

    def mock_on_change(cb):
        callbacks.append(cb)

    def mock_enable(tool_name):
        for cb in callbacks:
            cb(ChangeEvent(event_type=ChangeEventType.ENABLE, tool_name=tool_name))

    def mock_disable(tool_name, reason=""):
        for cb in callbacks:
            cb(
                ChangeEvent(
                    event_type=ChangeEventType.DISABLE,
                    tool_name=tool_name,
                    reason=reason,
                )
            )

    registry.on_change = mock_on_change
    registry.enable = mock_enable
    registry.disable = mock_disable

    return registry


class TestRouteTable:
    """Tests for the RouteTable class."""

    @pytest.fixture
    def mock_registry(self) -> MagicMock:
        """Create a mock ToolRegistry."""
        return _make_mock_registry()

    @pytest.fixture
    def mock_tool(self) -> MagicMock:
        """Create a mock Tool."""
        tool = MagicMock()
        tool.name = "greet"
        tool.namespace = "default"
        tool.method_name = "greet"
        tool.description = "Greet someone"
        tool.parameters = {"type": "object", "properties": {"name": {"type": "string"}}}
        tool.callable = lambda name: f"Hello, {name}!"
        tool.is_async = False
        return tool

    def test_route_table_initialization(self, mock_registry: MagicMock) -> None:
        """Test RouteTable initialization with empty registry."""
        route_table = RouteTable(mock_registry)
        assert route_table.list_routes() == []
        assert route_table.version == 0
        assert route_table.etag == '"0"'

    def test_route_table_with_tools(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test RouteTable initialization with tools."""
        mock_registry._tools = {"greet": mock_tool}
        route_table = RouteTable(mock_registry)
        routes = route_table.list_routes()
        assert len(routes) == 1
        assert routes[0].tool_name == "greet"
        assert routes[0].path == "/tools/default/greet"
        assert routes[0].description == "Greet someone"

    def test_get_route(self, mock_registry: MagicMock, mock_tool: MagicMock) -> None:
        """Test getting a specific route by name."""
        mock_registry._tools = {"greet": mock_tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("greet")
        assert route is not None
        assert route.tool_name == "greet"
        assert route_table.get_route("nonexistent") is None

    def test_route_table_normalizes_tool_parameters_schema(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Route entries should store canonical object parameter schemas."""
        mock_tool.parameters = {"type": "string"}
        mock_registry._tools = {"greet": mock_tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("greet")
        assert route is not None
        assert route.parameters_schema == {"type": "object", "properties": {}}

    def test_route_refresh_normalizes_tool_parameters_schema(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Route refresh should keep parameter schemas canonical."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        mock_tool.parameters = {}
        route_table.refresh("greet")
        route = route_table.get_route("greet")
        assert route is not None
        assert route.parameters_schema == {"type": "object", "properties": {}}

    def test_list_routes_enabled_only(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test listing routes with enabled_only filter."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.is_enabled = MagicMock(return_value=False)
        mock_registry.get_disable_reason = MagicMock(
            return_value="Disabled for testing"
        )
        route_table = RouteTable(mock_registry)
        assert route_table.list_routes(enabled_only=True) == []
        routes = route_table.list_routes(enabled_only=False)
        assert len(routes) == 1
        assert routes[0].enabled is False

    def test_enable_tool(self, mock_registry: MagicMock, mock_tool: MagicMock) -> None:
        """Test enabling a tool."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        initial_version = route_table.version
        route_table.enable("greet")
        assert route_table.version == initial_version + 1

    def test_disable_tool(self, mock_registry: MagicMock, mock_tool: MagicMock) -> None:
        """Test disabling a tool."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        initial_version = route_table.version
        route_table.disable("greet", reason="Under maintenance")
        assert route_table.version == initial_version + 1

    def test_refresh_single_route(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test refreshing a single route."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        mock_tool.description = "Updated description"
        route_table.refresh("greet")
        route = route_table.get_route("greet")
        assert route is not None
        assert route.description == "Updated description"

    def test_refresh_all_routes(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test refreshing all routes."""
        mock_registry._tools = {"greet": mock_tool}
        route_table = RouteTable(mock_registry)
        initial_version = route_table.version
        route_table.refresh_all()
        assert route_table.version == initial_version + 1

    def test_add_listener(self, mock_registry: MagicMock, mock_tool: MagicMock) -> None:
        """Test adding a listener for route changes."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        events: list[tuple[str, str]] = []

        def listener(tool_name: str, event: str) -> None:
            events.append((tool_name, event))

        route_table.add_listener(listener)
        route_table.enable("greet")
        assert len(events) == 1
        assert events[0] == ("greet", "enable")

    def test_remove_listener(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test removing a listener."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        events: list[tuple[str, str]] = []

        def listener(tool_name: str, event: str) -> None:
            events.append((tool_name, event))

        route_table.add_listener(listener)
        route_table.remove_listener(listener)
        route_table.enable("greet")
        assert len(events) == 0

    def test_remove_nonexistent_listener(self, mock_registry: MagicMock) -> None:
        """Test removing a listener that doesn't exist."""
        route_table = RouteTable(mock_registry)

        def listener(tool_name: str, event: str) -> None:
            pass

        with pytest.raises(ValueError):
            route_table.remove_listener(listener)

    def test_etag_changes_on_modification(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test that ETag changes when routes are modified."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        initial_etag = route_table.etag
        route_table.enable("greet")
        assert route_table.etag != initial_etag

    def test_namespace_handling(self, mock_registry: MagicMock) -> None:
        """Test handling of tools with different namespaces."""
        tool1 = MagicMock()
        tool1.name = "calculator-add"
        tool1.namespace = "calculator"
        tool1.method_name = "add"
        tool1.description = "Add numbers"
        tool1.parameters = {}
        tool1.callable = lambda a, b: a + b
        tool1.is_async = False

        tool2 = MagicMock()
        tool2.name = "datetime-now"
        tool2.namespace = "datetime"
        tool2.method_name = "now"
        tool2.description = "Get current time"
        tool2.parameters = {}
        tool2.callable = lambda: "now"
        tool2.is_async = False

        mock_registry._tools = {"calculator-add": tool1, "datetime-now": tool2}
        route_table = RouteTable(mock_registry)
        routes = route_table.list_routes()
        assert len(routes) == 2

        calc_route = route_table.get_route("calculator-add")
        assert calc_route is not None
        assert calc_route.namespace == "calculator"
        assert calc_route.path == "/tools/calculator/add"

        dt_route = route_table.get_route("datetime-now")
        assert dt_route is not None
        assert dt_route.namespace == "datetime"
        assert dt_route.path == "/tools/datetime/now"

    def test_default_namespace(self, mock_registry: MagicMock) -> None:
        """Test that tools without namespace get 'default' namespace."""
        tool = MagicMock()
        tool.name = "simple_tool"
        tool.namespace = None
        tool.method_name = None
        tool.description = "A simple tool"
        tool.parameters = {}
        tool.callable = lambda: "result"
        tool.is_async = False
        mock_registry._tools = {"simple_tool": tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("simple_tool")
        assert route is not None
        assert route.namespace == "default"
        assert route.method_name == "simple_tool"
        assert route.path == "/tools/default/simple_tool"

    def test_async_handler_detection(self, mock_registry: MagicMock) -> None:
        """Test that async handlers are correctly detected."""
        async_tool = MagicMock()
        async_tool.name = "async_tool"
        async_tool.namespace = "test"
        async_tool.method_name = "async_tool"
        async_tool.description = "An async tool"
        async_tool.parameters = {}
        async_tool.callable = lambda: "result"
        async_tool.is_async = True
        mock_registry._tools = {"async_tool": async_tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("async_tool")
        assert route is not None
        assert route.is_async is True

    def test_multiple_listeners(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test that multiple listeners are all notified."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        events1: list[tuple[str, str]] = []
        events2: list[tuple[str, str]] = []

        def listener1(tool_name: str, event: str) -> None:
            events1.append((tool_name, event))

        def listener2(tool_name: str, event: str) -> None:
            events2.append((tool_name, event))

        route_table.add_listener(listener1)
        route_table.add_listener(listener2)
        route_table.enable("greet")
        assert len(events1) == 1
        assert len(events2) == 1
        assert events1[0] == ("greet", "enable")
        assert events2[0] == ("greet", "enable")

    def test_refresh_all_notifies_listeners(self, mock_registry: MagicMock) -> None:
        """Test that refresh_all notifies listeners with '*' tool name."""
        route_table = RouteTable(mock_registry)
        events: list[tuple[str, str]] = []

        def listener(tool_name: str, event: str) -> None:
            events.append((tool_name, event))

        route_table.add_listener(listener)
        route_table.refresh_all()
        assert len(events) == 1
        assert events[0] == ("*", "refresh_all")

    def test_external_registry_change_syncs(
        self, mock_registry: MagicMock, mock_tool: MagicMock
    ) -> None:
        """Test that changes made directly on registry are reflected."""
        mock_registry._tools = {"greet": mock_tool}
        mock_registry.get_tool = MagicMock(return_value=mock_tool)
        route_table = RouteTable(mock_registry)
        initial_version = route_table.version
        events: list[tuple[str, str]] = []

        def listener(tool_name: str, event: str) -> None:
            events.append((tool_name, event))

        route_table.add_listener(listener)
        route_table._on_registry_change(
            ChangeEvent(
                event_type=ChangeEventType.DISABLE,
                tool_name="greet",
                reason="admin disabled",
            )
        )
        assert route_table.version == initial_version + 1
        assert len(events) == 1
        assert events[0] == ("greet", "disable")

    def test_override_replaces_the_route_and_notifies(self) -> None:
        """An override swaps the tool, so the route must carry the new text.

        A route holds a direct ``Tool`` reference.  Ignoring ``OVERRIDE`` left
        MCP and OpenAPI clients on the displaced definition, which is exactly
        the bug the admin panel's override made visible.
        """
        registry = ToolRegistry()

        @registry.register
        def greet(name: str = "World") -> str:
            """Say hello."""
            return f"Hello, {name}!"

        route_table = RouteTable(registry)
        events: list[tuple[str, str]] = []
        route_table.add_listener(lambda name, event: events.append((name, event)))

        current = registry.get_tool("greet")
        assert current is not None
        metadata = replace(current.metadata, title="Greeting")
        replacement = replace(
            current, description="Say hello, loudly.", metadata=metadata
        )
        registry.override("greet", replacement)

        route = route_table.get_route("greet")
        assert route is not None
        # The registry normalises the replacement into its own Tool; the route
        # must reference that installed instance, not the displaced one.
        assert route.tool is registry.get_tool("greet")
        assert route.tool is not current
        assert route.description == "Say hello, loudly."
        assert route.title == "Greeting"
        assert events == [("greet", "override")]

    def test_restore_override_restores_the_route_and_notifies(self) -> None:
        """Undoing an override restores the served text and notifies listeners.

        ``restore_override`` emits the same ``OVERRIDE`` event, so the route
        must be rebuilt from the displaced tool just like a fresh override.
        """
        registry = ToolRegistry()

        @registry.register
        def greet(name: str = "World") -> str:
            """Say hello."""
            return f"Hello, {name}!"

        route_table = RouteTable(registry)
        events: list[tuple[str, str]] = []
        route_table.add_listener(lambda name, event: events.append((name, event)))

        current = registry.get_tool("greet")
        assert current is not None
        metadata = replace(current.metadata, title="Greeting")
        replacement = replace(
            current, description="Say hello, loudly.", metadata=metadata
        )
        registry.override("greet", replacement)
        registry.restore_override("greet")

        route = route_table.get_route("greet")
        assert route is not None
        assert route.tool is registry.get_tool("greet")
        assert route.tool is current
        assert route.description == "Say hello."
        assert route.title is None
        assert events == [("greet", "override"), ("greet", "override")]

    def test_namespace_disable_syncs_all_tools(self, mock_registry: MagicMock) -> None:
        """Test that disabling a namespace refreshes all tools in that namespace."""
        tool1 = MagicMock()
        tool1.name = "calculator-add"
        tool1.namespace = "calculator"
        tool1.method_name = "add"
        tool1.description = "Add numbers"
        tool1.parameters = {}
        tool1.callable = lambda a, b: a + b
        tool1.is_async = False

        tool2 = MagicMock()
        tool2.name = "calculator-sub"
        tool2.namespace = "calculator"
        tool2.method_name = "sub"
        tool2.description = "Subtract numbers"
        tool2.parameters = {}
        tool2.callable = lambda a, b: a - b
        tool2.is_async = False

        tool3 = MagicMock()
        tool3.name = "datetime-now"
        tool3.namespace = "datetime"
        tool3.method_name = "now"
        tool3.description = "Get current time"
        tool3.parameters = {}
        tool3.callable = lambda: "now"
        tool3.is_async = False

        mock_registry._tools = {
            "calculator-add": tool1,
            "calculator-sub": tool2,
            "datetime-now": tool3,
        }
        mock_registry.get_tool = MagicMock(
            side_effect=lambda n: mock_registry._tools.get(n)
        )

        def mock_is_enabled(name):
            return name not in ("calculator-add", "calculator-sub")

        mock_registry.is_enabled = MagicMock(side_effect=mock_is_enabled)
        mock_registry.get_disable_reason = MagicMock(return_value=None)
        route_table = RouteTable(mock_registry)
        events: list[tuple[str, str]] = []

        def listener(tool_name: str, event: str) -> None:
            events.append((tool_name, event))

        route_table.add_listener(listener)
        route_table._on_registry_change(
            ChangeEvent(
                event_type=ChangeEventType.DISABLE,
                tool_name="calculator",
                reason="namespace disabled",
            )
        )
        add_route = route_table.get_route("calculator-add")
        sub_route = route_table.get_route("calculator-sub")
        dt_route = route_table.get_route("datetime-now")
        assert add_route is not None and add_route.enabled is False
        assert sub_route is not None and sub_route.enabled is False
        assert dt_route is not None and dt_route.enabled is True
        assert len(events) == 1
        assert events[0] == ("calculator", "disable")

    def test_parameters_model_carried_through(self, mock_registry: MagicMock) -> None:
        """Test that parameters_model from Tool is carried into RouteEntry."""

        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        tool = Tool.from_function(add)
        mock_registry._tools = {"add": tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("add")
        assert route is not None
        assert route.parameters_model is not None
        result = route.parameters_model(a=3, b=4)
        assert isinstance(result, dict)
        assert result["a"] == 3
        assert result["b"] == 4

    def test_parameters_model_none_when_tool_lacks_it(
        self, mock_registry: MagicMock
    ) -> None:
        """Test that parameters_model is None when tool lacks the attribute."""
        tool = MagicMock(
            spec=[
                "name",
                "namespace",
                "method_name",
                "description",
                "parameters",
                "callable",
                "is_async",
            ]
        )
        tool.name = "greet"
        tool.namespace = "default"
        tool.method_name = "greet"
        tool.description = "Greet someone"
        tool.parameters = {}
        tool.callable = lambda name: f"Hello, {name}!"
        tool.is_async = False
        mock_registry._tools = {"greet": tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("greet")
        assert route is not None
        assert route.parameters_model is None

    def test_route_entry_tool_reference(self, mock_registry: MagicMock) -> None:
        """Test that RouteEntry holds a direct reference to the Tool."""

        def greet(name: str) -> str:
            """Greet someone."""
            return f"Hello, {name}!"

        tool = Tool.from_function(greet)
        mock_registry._tools = {"greet": tool}
        route_table = RouteTable(mock_registry)
        route = route_table.get_route("greet")
        assert route is not None
        assert route.tool is tool
        assert route.tool.name == "greet"


class TestRouteOverrides:
    """Route-level overrides change the served payload, not the Tool (#137)."""

    @staticmethod
    def _table() -> RouteTable:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()

        @registry.register
        def greet(name: str) -> str:
            """Greet someone."""
            return f"Hello, {name}!"

        return RouteTable(registry)

    def test_parameter_override_is_served_without_touching_the_tool(self) -> None:
        table = self._table()
        route = table.get_route("greet")
        assert route is not None
        original = dict(route.tool.parameters)

        override = {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Display name"}},
            "required": ["name"],
        }
        table.override_parameters("greet", override)

        assert (
            route.served_parameters_schema["properties"]["name"]["description"]
            == "Display name"
        )
        assert route.tool.parameters == original

    def test_clearing_the_parameter_override_restores_the_tool_schema(self) -> None:
        table = self._table()
        route = table.get_route("greet")
        table.override_parameters(
            "greet", {"type": "object", "properties": {"name": {"type": "string"}}}
        )
        table.override_parameters("greet", None)
        assert route.served_parameters_schema == route.parameters_schema

    def test_clear_without_a_stored_override_is_silent(self) -> None:
        table = self._table()
        events: list[tuple[str, str]] = []
        table.add_listener(lambda name, event: events.append((name, event)))
        version = table.version

        table.clear_parameter_override("greet")

        assert table.version == version
        assert events == []
        assert table.get_route("greet").parameter_schema_override is None

    def test_clear_with_a_stored_override_notifies_once(self) -> None:
        table = self._table()
        table.override_parameters(
            "greet", {"type": "object", "properties": {"name": {"type": "string"}}}
        )
        events: list[tuple[str, str]] = []
        table.add_listener(lambda name, event: events.append((name, event)))
        version = table.version

        table.clear_parameter_override("greet")

        assert table.version == version + 1
        assert events == [("greet", ChangeEventType.METADATA_UPDATE.value)]
        assert table.get_route("greet").parameter_schema_override is None

    def test_hint_override_can_suppress_every_claim(self) -> None:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata

        registry = ToolRegistry()
        registry.register(
            Tool.from_function(
                lambda: "x",  # noqa: E731
                name="reader",
                metadata=ToolMetadata(read_only_hint=True),
            )
        )
        table = RouteTable(registry)
        assert table.get_route("reader").served_execution_hints == {
            "read_only_hint": True,
            "destructive_hint": False,
        }

        table.override_execution_hints("reader", {})
        assert table.get_route("reader").served_execution_hints == {}

        table.override_execution_hints("reader", {"read_only_hint": False})
        assert table.get_route("reader").served_execution_hints == {
            "read_only_hint": False
        }

        table.override_execution_hints("reader", None)
        assert table.get_route("reader").served_execution_hints == {
            "read_only_hint": True,
            "destructive_hint": False,
        }

    def test_overrides_survive_refresh_and_refresh_all(self) -> None:
        table = self._table()
        table.override_parameters(
            "greet",
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Display name"}
                },
            },
        )
        table.override_execution_hints("greet", {})

        table.refresh("greet")
        route = table.get_route("greet")
        assert (
            route.served_parameters_schema["properties"]["name"]["description"]
            == "Display name"
        )
        assert route.served_execution_hints == {}

        table.refresh_all()
        route = table.get_route("greet")
        assert (
            route.served_parameters_schema["properties"]["name"]["description"]
            == "Display name"
        )
        assert route.served_execution_hints == {}

    def test_unknown_route_raises(self) -> None:
        table = self._table()
        with pytest.raises(KeyError):
            table.override_parameters("missing", {"type": "object", "properties": {}})
        with pytest.raises(KeyError):
            table.override_execution_hints("missing", {})


class TestRouteOverrideValidationAndIsolation:
    """The override is a copy, and a bad one fails loudly (#138 review)."""

    @staticmethod
    def _table() -> RouteTable:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()

        @registry.register
        def search(query: str) -> str:
            """Search."""
            return query

        return RouteTable(registry)

    def test_override_is_copied_from_the_caller(self) -> None:
        table = self._table()
        shape = {"type": "object", "properties": {"query": {"type": "string"}}}
        table.override_parameters("search", shape)
        shape["properties"]["query"]["type"] = "integer"

        served = table.get_route("search").served_parameters_schema
        assert served["properties"]["query"]["type"] == "string"

    def test_served_schema_is_independent_of_the_route(self) -> None:
        table = self._table()
        table.override_parameters(
            "search", {"type": "object", "properties": {"query": {"type": "string"}}}
        )
        route = table.get_route("search")
        route.served_parameters_schema["properties"]["query"]["type"] = "integer"
        assert route.served_parameters_schema["properties"]["query"]["type"] == "string"

    def test_served_hash_tracks_the_override(self) -> None:
        from toolregistry.utils import compute_schema_hash

        table = self._table()
        route = table.get_route("search")
        tool_hash = route.tool.metadata.schema_hash

        table.override_parameters(
            "search",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        )
        assert route.schema_hash == compute_schema_hash(route.served_parameters_schema)
        assert route.schema_hash != tool_hash
        # The registry tool is untouched.
        assert route.tool.metadata.schema_hash == tool_hash

    def test_invalid_parameter_override_raises(self) -> None:
        table = self._table()
        with pytest.raises(ValueError):
            table.override_parameters("search", {"type": "array"})
        with pytest.raises(ValueError):
            table.override_parameters(
                "search", {"type": "object", "properties": ["query"]}
            )
        with pytest.raises(TypeError):
            table.override_parameters("search", "not a schema")

    def test_invalid_hint_override_raises(self) -> None:
        table = self._table()
        with pytest.raises(ValueError, match="unknown execution hint"):
            table.override_execution_hints("search", {"readOnlyHint": True})
        with pytest.raises(ValueError, match="must be booleans"):
            table.override_execution_hints("search", {"read_only_hint": "yes"})
        with pytest.raises(TypeError):
            table.override_execution_hints("search", ["read_only_hint"])

    def test_reapplying_an_identical_override_does_not_notify(self) -> None:
        table = self._table()
        events: list[tuple[str, str]] = []
        table.add_listener(lambda name, event: events.append((name, event)))

        schema = {"type": "object", "properties": {"query": {"type": "string"}}}
        table.override_parameters("search", schema)
        table.override_parameters("search", schema)
        table.override_execution_hints("search", {"read_only_hint": True})
        table.override_execution_hints("search", {"read_only_hint": True})

        assert events == [
            ("search", "metadata_update"),
            ("search", "metadata_update"),
        ]


class TestOverrideSchemaEdgeCases:
    """JSON Schema edge cases the override must not collapse (#138 review)."""

    @staticmethod
    def _table() -> RouteTable:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()

        @registry.register
        def add(a: int, b: int) -> int:
            """Add."""
            return a + b

        return RouteTable(registry)

    def test_nullable_object_type_list_is_accepted(self) -> None:
        table = self._table()
        table.override_parameters(
            "add",
            {
                "type": ["object", "null"],
                "properties": {"a": {"type": "integer"}},
            },
        )
        served = table.get_route("add").served_parameters_schema
        assert served["type"] == "object"
        assert "a" in served["properties"]

    def test_override_omitting_a_required_field_warns(self) -> None:
        table = self._table()
        with pytest.warns(UserWarning, match="omits required field"):
            table.override_parameters(
                "add", {"type": "object", "properties": {"a": {"type": "integer"}}}
            )

    def test_additional_properties_is_explicit_in_the_served_schema(self) -> None:
        table = self._table()
        table.override_parameters(
            "add", {"type": "object", "properties": {"a": {"type": "integer"}}}
        )
        served = table.get_route("add").served_parameters_schema
        assert served["additionalProperties"] is False

    def test_override_without_required_fills_it_from_the_model(self) -> None:
        table = self._table()
        table.override_parameters(
            "add",
            {
                "type": "object",
                "properties": {
                    "a": {"type": "integer"},
                    "b": {"type": "integer"},
                },
            },
        )
        served = table.get_route("add").served_parameters_schema
        assert served["required"] == ["a", "b"]

    def test_typed_additional_properties_is_rejected_for_a_model(self) -> None:
        table = self._table()
        with pytest.raises(ValueError, match="typed additionalProperties"):
            table.override_parameters(
                "add",
                {
                    "type": "object",
                    "properties": {"a": {"type": "integer"}},
                    "additionalProperties": {"type": "integer"},
                },
            )

    @staticmethod
    def _bounded_table() -> RouteTable:
        from typing import Annotated

        from pydantic import Field
        from toolregistry import ToolRegistry

        registry = ToolRegistry()

        @registry.register
        def bounded(x: Annotated[int, Field(ge=0, le=100)]) -> int:
            """Bounded."""
            return x

        return RouteTable(registry)

    def test_override_adding_required_is_rejected(self) -> None:
        table = self._table()
        with pytest.raises(ValueError, match="required"):
            table.override_parameters(
                "add",
                {
                    "type": "object",
                    "properties": {
                        "a": {"type": "integer"},
                        "b": {"type": "integer"},
                        "c": {"type": "integer"},
                    },
                    "required": ["a", "b", "c"],
                },
            )

    def test_override_tightening_maximum_is_rejected(self) -> None:
        table = self._bounded_table()
        with pytest.raises(ValueError, match="maximum"):
            table.override_parameters(
                "bounded",
                {
                    "type": "object",
                    "properties": {"x": {"type": "integer", "maximum": 10}},
                    "required": ["x"],
                },
            )

    def test_override_loosening_a_bound_is_allowed_with_a_warning(self) -> None:
        table = self._bounded_table()
        with pytest.warns(UserWarning, match="maximum"):
            table.override_parameters(
                "bounded",
                {
                    "type": "object",
                    "properties": {"x": {"type": "integer", "maximum": 200}},
                    "required": ["x"],
                },
            )
        served = table.get_route("bounded").served_parameters_schema
        assert served["properties"]["x"]["maximum"] == 200

    def test_proxy_tool_override_is_not_constrained(self) -> None:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import Tool

        def proxy(**kwargs):
            return kwargs

        registry = ToolRegistry()
        registry.register(
            Tool(
                name="proxy",
                description="proxy tool",
                parameters={"type": "object", "properties": {}},
                callable=proxy,
            )
        )
        table = RouteTable(registry)
        table.override_parameters(
            "proxy",
            {
                "type": "object",
                "properties": {"x": {"type": "integer", "maximum": 10}},
                "required": ["x"],
            },
        )
        served = table.get_route("proxy").served_parameters_schema
        assert served["properties"]["x"]["maximum"] == 10


def _core_has_declared_hints() -> bool:
    """Whether the installed core separates declared from resolved hints."""
    from toolregistry.tools.tool import ToolMetadata

    return hasattr(ToolMetadata, "declared_execution_hints")


class TestDeclaredHintPublication:
    """A policy tag alone must not become a client-facing claim (#136)."""

    @staticmethod
    def _entry(declared: dict[str, bool], resolved: dict[str, bool]) -> RouteEntry:
        tool = MagicMock()
        tool.name = "probe"
        tool.namespace = None
        tool.method_name = None
        tool.description = ""
        tool.parameters = {"type": "object", "properties": {}}
        tool.callable = lambda: None
        tool.is_async = False
        tool.metadata = MagicMock(defer=False)
        tool.execution_hints = resolved
        tool.declared_execution_hints = declared
        return RouteEntry(
            tool=tool, path="/probe", handler=tool.callable, is_async=False
        )

    def test_default_publishes_declared_only(self) -> None:
        resolved = {"read_only_hint": True, "destructive_hint": False}
        entry = self._entry({}, resolved)
        assert entry.served_execution_hints == {}
        entry.include_derived_hints = True
        assert entry.served_execution_hints == resolved

    def test_explicit_hints_publish_without_opt_in(self) -> None:
        declared = {"read_only_hint": True, "destructive_hint": False}
        entry = self._entry(declared, declared)
        assert entry.served_execution_hints == declared

    def test_explicit_override_still_wins(self) -> None:
        entry = self._entry({"read_only_hint": True}, {"read_only_hint": True})
        entry.execution_hints_override = {}
        assert entry.served_execution_hints == {}

    def test_table_default_and_opt_in(self) -> None:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata, ToolTag

        registry = ToolRegistry()

        def reader(value: int) -> int:
            """Read a value."""
            return value

        registry.register(
            Tool.from_function(reader, metadata=ToolMetadata(tags={ToolTag.READ_ONLY}))
        )

        default = RouteTable(registry)
        assert default.get_route("reader").served_execution_hints == {}

        opted_in = RouteTable(registry, emit_derived_execution_hints=True)
        assert opted_in.get_route("reader").served_execution_hints == {
            "read_only_hint": True,
            "destructive_hint": False,
        }

        opted_in.set_emit_derived_execution_hints(False)
        assert opted_in.get_route("reader").served_execution_hints == {}


class TestLiveDerivedHintFlag:
    """Direct assignment to the documented flag must take effect (#139 review)."""

    @staticmethod
    def _table() -> RouteTable:
        from toolregistry import ToolRegistry
        from toolregistry.tools.tool import ToolMetadata, ToolTag

        registry = ToolRegistry()

        def reader(value: int) -> int:
            """Read a value."""
            return value

        registry.register(
            Tool.from_function(reader, metadata=ToolMetadata(tags={ToolTag.READ_ONLY}))
        )
        return RouteTable(registry)

    def test_direct_field_assignment_takes_effect(self) -> None:
        table = self._table()
        route = table.get_route("reader")
        assert route.served_execution_hints == {}

        table.emit_derived_execution_hints = True
        assert route.served_execution_hints == {
            "read_only_hint": True,
            "destructive_hint": False,
        }

        table.emit_derived_execution_hints = False
        assert route.served_execution_hints == {}

    def test_setter_is_idempotent(self) -> None:
        table = self._table()
        events: list[tuple[str, str]] = []
        table.add_listener(lambda name, event: events.append((name, event)))

        table.set_emit_derived_execution_hints(False)  # already the default
        assert events == []

        table.set_emit_derived_execution_hints(True)
        assert len(events) == 1


class TestRefreshEvent:
    """A per-tool REFRESH must replace the route's Tool reference."""

    def test_refresh_event_replaces_the_route(self) -> None:
        registry = ToolRegistry()

        def add(a: int) -> int:
            """Add one."""
            return a

        registry.register(add, namespace="calc")
        table = RouteTable(registry)
        assert table.get_route("calc-add") is not None

        refreshed = replace(registry._tools["calc-add"], description="Changed")
        registry._tools["calc-add"] = refreshed
        registry._emit_change(
            ChangeEvent(event_type=ChangeEventType.REFRESH, tool_name="calc-add")
        )

        route = table.get_route("calc-add")
        assert route is not None
        assert route.tool is refreshed
        assert route.description == "Changed"
