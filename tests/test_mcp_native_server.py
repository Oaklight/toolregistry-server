"""Protocol tests for the SDK-free native MCP RouteTable adapter."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server._vendor.httpserver import Request
from toolregistry_server.adapters.mcp.native_server import (
    MCPError,
    _content_blocks,
    create_native_mcp_server,
    extract_http_session_owner,
    mcp_server,
)
from toolregistry_server.isolation import BUSY_ERROR_CODE, ClientBusyTimeout


def _table_with_output():
    registry = ToolRegistry()

    def stats() -> dict:
        return {"count": 2}

    registry.register(stats, name="stats", description="Stats")
    table = RouteTable(registry)
    table.get_route("stats").output_schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
    }
    return table


@pytest.mark.asyncio
async def test_native_dispatch_without_official_sdk():
    server = create_native_mcp_server(_table_with_output(), version="1")
    try:
        listed = await server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            protocol_version="2025-11-25",
            session_id="native-test",
        )
        tool = listed["result"]["tools"][0]
        assert tool["name"] == "stats"
        assert tool["outputSchema"]["required"] == ["count"]
        assert listed["result"]["ttlMs"] == 300000
        assert listed["result"]["cacheScope"] == "private"

        called = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "stats", "arguments": {}},
            },
            protocol_version="2025-11-25",
            session_id="native-test",
        )
        result = called["result"]
        assert result["isError"] is False
        assert result["structuredContent"] == {"count": 2}
        assert result["content"][0]["text"] == '{"count": 2}'
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_validation_error_is_llm_visible_not_protocol_error():
    registry = ToolRegistry()
    registry.register(lambda a, b: a + b, name="add", description="Add")
    server = create_native_mcp_server(RouteTable(registry))
    try:
        response = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "add", "arguments": {"a": "bad"}},
            },
            protocol_version="2025-11-25",
            session_id="native-test",
        )
        assert "error" not in response
        assert response["result"]["isError"] is True
        assert response["result"]["content"][0]["type"] == "text"
    finally:
        await server.aclose()


def test_native_import_does_not_require_official_sdk():
    """The native adapter imports in an interpreter without the official SDK."""
    source_root = Path(__file__).resolve().parents[1] / "src"
    code = f"""
import importlib.abc
import sys

class BlockOfficialMCP(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "mcp" or fullname.startswith("mcp."):
            raise ModuleNotFoundError("official MCP SDK blocked for test")

sys.meta_path.insert(0, BlockOfficialMCP())
sys.path.insert(0, {str(source_root)!r})
from toolregistry_server.adapters.mcp.native_server import create_native_mcp_server

assert not any(
    name == "mcp" or name.startswith("mcp.") for name in sys.modules
)
print(create_native_mcp_server.__name__)
"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "create_native_mcp_server"


_MODERN_VERSION = "2026-07-28"
_HANDSHAKE_VERSION = "2025-11-25"
_MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": _MODERN_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
}


def _server_with_session_tool(*, resolver: Any | None = None, limiter: Any = None):
    registry = ToolRegistry()

    def stateful(_session) -> int:
        count = _session.get("calls", 0) + 1
        _session.set("calls", count)
        return count

    registry.register(stateful, name="stateful")
    table = RouteTable(registry)
    server = create_native_mcp_server(
        table, version="1", principal_resolver=resolver, client_limiter=limiter
    )
    return table, server


def _request(
    message: dict[str, Any] | None = None,
    *,
    method: str = "POST",
    session_id: str | None = None,
    owner: Any = "alice",
    query: str = "",
    port: int = 1234,
    accept: str = "application/json, text/event-stream",
) -> Request:
    headers = {"content-type": "application/json", "accept": accept}
    if session_id is not None:
        headers["mcp-session-id"] = session_id
    request = Request(
        method,
        "/",
        query,
        headers,
        json.dumps(message).encode() if message is not None else b"",
        ("127.0.0.1", port),
    )
    request.state.principal = owner
    return request


def _initialize_message(version: str = _HANDSHAKE_VERSION) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }


def _call_message(name: str = "stateful", request_id: int = 2) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }


async def _initialize_http(transport: Any, *, owner: Any = "alice") -> str:
    response = await transport.handle(_request(_initialize_message(), owner=owner))
    assert response.status_code == 200
    session_id = response.headers["mcp-session-id"]
    initialized = await transport.handle(
        _request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session_id=session_id,
            owner=owner,
        )
    )
    assert initialized.status_code == 202
    return session_id


async def _call_http(transport: Any, session_id: str, *, owner: Any = "alice") -> Any:
    return await transport.handle(
        _request(_call_message(), session_id=session_id, owner=owner)
    )


async def _open_initialized_sse(
    transport: Any, *, owner: Any = "alice"
) -> tuple[Any, str]:
    stream = await transport.handle_sse(
        _request(method="GET", owner=owner, accept="text/event-stream")
    )
    session_id = next(iter(transport._sessions))
    query = f"session_id={session_id}"
    await transport.handle_message(
        _request(_initialize_message("2024-11-05"), owner=owner, query=query)
    )
    await transport.handle_message(
        _request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            owner=owner,
            query=query,
        )
    )
    await transport.handle_message(_request(_call_message(), owner=owner, query=query))
    return stream, session_id


def _assert_context_stored(server: Any, session_id: str) -> None:
    assert session_id in server._session_contexts
    assert server.session_manager.active_session_count == 1


def _assert_context_removed(server: Any, session_id: str) -> None:
    assert session_id not in server._session_contexts
    assert server.session_manager.active_session_count == 0


@pytest.mark.asyncio
async def test_modern_stateless_calls_have_isolated_and_cleaned_up_contexts():
    _, server = _server_with_session_tool()
    try:
        first, second = await asyncio.gather(
            server.handle_message(
                {
                    **_call_message(request_id=1),
                    "params": {
                        "name": "stateful",
                        "arguments": {},
                        "_meta": _MODERN_META,
                    },
                },
                protocol_version=_MODERN_VERSION,
            ),
            server.handle_message(
                {
                    **_call_message(request_id=2),
                    "params": {
                        "name": "stateful",
                        "arguments": {},
                        "_meta": _MODERN_META,
                    },
                },
                protocol_version=_MODERN_VERSION,
            ),
        )
        assert first["result"]["content"][0]["text"] == "1"
        assert second["result"]["content"][0]["text"] == "1"
        assert server.session_manager.active_session_count == 0
        assert server._session_contexts == {}
        assert not any(key == ("http", "") for key in server.session_manager._sessions)
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_stateful_handshake_preserves_one_context_across_calls():
    _, server = _server_with_session_tool()
    transport = server.create_streamable_http_transport(
        json_response=True, session_owner=lambda request: request.state.principal
    )
    try:
        session_id = await _initialize_http(transport)
        await _call_http(transport, session_id)
        first = server._session_contexts[session_id][1]
        await _call_http(transport, session_id)
        assert server._session_contexts[session_id][1] is first
        assert first.get("calls") == 2
        assert server.session_manager.active_session_count == 1
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_streamable_delete_preserves_other_owners_state():
    _, server = _server_with_session_tool()
    transport = server.create_streamable_http_transport(
        json_response=True, session_owner=lambda request: request.state.principal
    )
    try:
        session_id = await _initialize_http(transport)
        await _call_http(transport, session_id)
        _assert_context_stored(server, session_id)

        unknown = await transport.handle(
            _request(method="DELETE", session_id="unknown", owner="mallory")
        )
        wrong_owner = await transport.handle(
            _request(method="DELETE", session_id=session_id, owner="mallory")
        )
        assert unknown.status_code == wrong_owner.status_code == 404
        assert session_id in transport._http_sessions
        _assert_context_stored(server, session_id)

        accepted = await transport.handle(
            _request(method="DELETE", session_id=session_id)
        )
        assert accepted.status_code == 200
        assert session_id not in transport._http_sessions
        _assert_context_removed(server, session_id)
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_legacy_delete_preserves_other_owners_state():
    _, server = _server_with_session_tool()
    app = server.create_legacy_sse_app(
        public_path_provider=lambda: "/sse",
        session_owner=lambda request: request.state.principal,
    )
    transport = app._native_transport
    try:
        _, session_id = await _open_initialized_sse(transport)
        query = f"session_id={session_id}"
        _assert_context_stored(server, session_id)

        wrong_owner = await transport.handle_message(
            _request(method="DELETE", owner="mallory", query=query)
        )
        assert wrong_owner.status_code == 404
        assert session_id in transport._sessions
        _assert_context_stored(server, session_id)

        accepted = await transport.handle_message(
            _request(method="DELETE", query=query)
        )
        assert accepted.status_code == 200
        assert session_id not in transport._sessions
        _assert_context_removed(server, session_id)
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_failed_initialization_cleans_transport_and_toolregistry_state():
    _, server = _server_with_session_tool()
    transport = server.create_streamable_http_transport(
        json_response=True, session_owner=lambda request: request.state.principal
    )
    original_dispatch = server._dispatch_request

    async def fail_initialize(context: Any, *, allowed_versions: Any = None) -> Any:
        if context.method == "initialize":
            server.session_context(context)
            raise MCPError(mcp_server.INVALID_PARAMS, "injected initialize failure")
        return await original_dispatch(context, allowed_versions=allowed_versions)

    server._dispatch_request = fail_initialize
    try:
        response = await transport.handle(_request(_initialize_message()))
        assert response.status_code == 400
        assert transport._http_sessions == {}
        assert server.session_manager.active_session_count == 0
        assert server._session_contexts == {}
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_preinitialization_call_rejects_without_creating_context():
    _, server = _server_with_session_tool()
    transport = server.create_streamable_http_transport(
        json_response=True, session_owner=lambda request: request.state.principal
    )
    try:
        response = await transport.handle(_request(_initialize_message()))
        session_id = response.headers["mcp-session-id"]
        rejected = await _call_http(transport, session_id)
        assert rejected.status_code == 400
        assert session_id in transport._http_sessions
        assert server.session_manager.active_session_count == 0
        assert server._session_contexts == {}
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_idle_expiration_cleans_only_the_expired_owner_context():
    _, server = _server_with_session_tool()
    transport = server.create_streamable_http_transport(
        json_response=True,
        session_owner=lambda request: request.state.principal,
        session_idle_timeout=60.0,
    )
    try:
        expired_id = await _initialize_http(transport, owner="alice")
        await _call_http(transport, expired_id, owner="alice")
        live_id = await _initialize_http(transport, owner="bob")
        await _call_http(transport, live_id, owner="bob")
        transport._http_sessions[expired_id].last_used -= 120

        transport._expire_sessions()

        assert expired_id not in transport._http_sessions
        assert expired_id not in server._session_contexts
        assert live_id in transport._http_sessions
        assert live_id in server._session_contexts
        assert server.session_manager.active_session_count == 1
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_sse_disconnect_cleans_its_own_context():
    _, server = _server_with_session_tool()
    app = server.create_legacy_sse_app(
        public_path_provider=lambda: "/sse",
        session_owner=lambda request: request.state.principal,
    )
    transport = app._native_transport
    try:
        stream, session_id = await _open_initialized_sse(transport)
        _assert_context_stored(server, session_id)
        await anext(stream._generator)

        await stream._generator.aclose()

        assert session_id not in transport._sessions
        _assert_context_removed(server, session_id)
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_legacy_only_shutdown_closes_dispatcher_listener_and_contexts():
    table, server = _server_with_session_tool()
    app = server.create_legacy_sse_app(
        public_path_provider=lambda: "/sse",
        session_owner=lambda request: request.state.principal,
    )
    transport = app._native_transport
    _, session_id = await _open_initialized_sse(transport)
    listener = server._route_change_listener
    assert listener is not None

    await app._run_shutdown_hooks()

    assert server._closed is True
    assert server._route_table is None
    assert server._route_change_listener is None
    assert session_id not in transport._sessions
    _assert_context_removed(server, session_id)
    assert listener not in table._listeners


@pytest.mark.asyncio
async def test_legacy_shutdown_leaves_shared_dispatcher_to_streamable_owner():
    _, server = _server_with_session_tool()
    streamable = server.create_streamable_http_transport(json_response=True)
    app = server.create_legacy_sse_app(public_path_provider=lambda: "/sse")

    await app._run_shutdown_hooks()

    assert server._closed is False
    assert server._route_table is not None
    await streamable.shutdown()
    assert server._closed is True


@pytest.mark.asyncio
async def test_terminate_session_checks_owner_for_http_and_sse():
    _, server = _server_with_session_tool()
    http = server.create_streamable_http_transport(
        json_response=True, session_owner=lambda request: request.state.principal
    )
    http_id = await _initialize_http(http)
    await _call_http(http, http_id)
    app = server.create_legacy_sse_app(
        public_path_provider=lambda: "/sse",
        session_owner=lambda request: request.state.principal,
    )
    sse = app._native_transport
    _, sse_id = await _open_initialized_sse(sse)
    try:
        assert server.terminate_session(http_id, owner="mallory") is False
        assert server.terminate_session(sse_id, owner="mallory") is False
        assert http_id in http._http_sessions
        assert sse_id in sse._sessions
        assert server.session_manager.active_session_count == 2

        assert server.terminate_session(http_id, owner="alice") is True
        assert server.terminate_session(sse_id, owner="alice") is True
        assert http_id not in http._http_sessions
        assert sse_id not in sse._sessions
        assert server.session_manager.active_session_count == 0
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_collected_transport_finalizer_cannot_remove_reused_id_context():
    _, server = _server_with_session_tool()

    class TransportSession:
        pass

    def context_for(session: Any) -> Any:
        return mcp_server.RequestContext(
            1,
            "tools/call",
            _HANDSHAKE_VERSION,
            session_id="shared",
            request=_request(session_id="shared"),
            session=session,
        )

    try:
        original = TransportSession()
        original_context = server.session_context(context_for(original))
        original_key = id(original)
        del original
        gc.collect()
        assert server.session_manager.active_session_count == 0
        assert server._session_contexts == {}

        replacement = TransportSession()
        replacement_context = server.session_context(context_for(replacement))
        assert replacement_context is not original_context
        assert server.session_manager.active_session_count == 1

        # A stale callback for an older object must not remove a replacement
        # even when CPython reuses the same numeric object ID.
        server._session_contexts["shared"] = (original_key, replacement_context)
        server._finalize_context("shared", original_key, id(original_context))
        assert server._session_contexts["shared"][1] is replacement_context
        assert server.session_manager.active_session_count == 1
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_stdio_terminate_session_checks_owner_and_cleans_context():
    _, server = _server_with_session_tool()
    try:
        session_id = server.create_session(_HANDSHAKE_VERSION, owner="stdio-owner")
        session = server.get_session(session_id, owner="stdio-owner")
        assert session is not None
        await server.handle_message(
            _call_message(),
            protocol_version=_HANDSHAKE_VERSION,
            session_id=session_id,
            session=session,
        )
        assert server.session_manager.active_session_count == 1

        assert server.terminate_session(session_id, owner="mallory") is False
        assert server.session_manager.active_session_count == 1
        assert server.terminate_session(session_id, owner="stdio-owner") is True
        assert server.session_manager.active_session_count == 0
        assert server._session_contexts == {}
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_route_change_notifies_dispatcher_owned_stdio_session():
    _, server = _server_with_session_tool()
    try:
        session_id = server.create_session(_HANDSHAKE_VERSION, owner="stdio-owner")
        session = server.get_session(session_id, owner="stdio-owner")
        assert session is not None
        delivered: list[dict[str, Any]] = []
        session.stdio_delivery = lambda message: delivered.append(message) or True

        await server.notify_route_change()

        assert delivered == [
            {
                "jsonrpc": "2.0",
                "method": "notifications/tools/list_changed",
            }
        ]
    finally:
        await server.aclose()


def test_resolver_backed_anonymous_owner_is_rejected_without_port_binding():
    request = _request(owner=None)
    try:
        extract_http_session_owner(request, principal_resolver=object())
    except MCPError as exc:
        assert exc.code == mcp_server.INVALID_PARAMS
        assert str(exc) == "Authentication is required"
    else:
        raise AssertionError("anonymous resolver-backed session owner was accepted")

    anonymous = _request(owner=None)
    other_port = _request(owner=None, port=5678)
    assert extract_http_session_owner(anonymous) == ("anonymous",)
    assert extract_http_session_owner(other_port) == ("anonymous",)


@pytest.mark.asyncio
async def test_resolver_backed_http_and_sse_reject_unauthenticated_sessions():
    class Resolver:
        def resolve(self, credential: Any) -> Any:
            return None

        def filter_routes(self, principal: Any, routes: Any) -> Any:
            return routes

        def allows_route(self, principal: Any, route: Any) -> bool:
            return False

    _, server = _server_with_session_tool(resolver=Resolver())
    http = server.create_streamable_http_transport(json_response=True)
    app = server.create_legacy_sse_app(public_path_provider=lambda: "/sse")
    sse = app._native_transport
    try:
        http_response = await http.handle(_request(_initialize_message(), owner=None))
        sse_response = await sse.handle_sse(
            _request(method="GET", owner=None, accept="text/event-stream")
        )
        assert http_response.status_code == sse_response.status_code == 400
        assert http._http_sessions == {}
        assert sse._sessions == {}
        assert server.session_manager.active_session_count == 0
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_authenticated_owner_survives_client_port_changes():
    principal = SimpleNamespace(key_id="key-1", label="bot")

    class Resolver:
        def resolve(self, credential: Any) -> Any:
            return principal

        def filter_routes(self, principal: Any, routes: Any) -> Any:
            return routes

        def allows_route(self, principal: Any, route: Any) -> bool:
            return True

    _, server = _server_with_session_tool(resolver=Resolver())
    transport = server.create_streamable_http_transport(json_response=True)
    try:
        session_id = await _initialize_http(transport, owner=principal)
        response = await transport.handle(
            _request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                session_id=session_id,
                owner=principal,
                port=5678,
            )
        )
        assert response.status_code == 200
        assert session_id in transport._http_sessions
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_busy_limiter_records_busy_reason_and_call_error(monkeypatch):
    class BusyLimiter:
        @asynccontextmanager
        async def slot(self, principal: Any):
            raise ClientBusyTimeout("client-1", 1, 0.01)
            yield  # pragma: no cover - always raises

    table, server = _server_with_session_tool(limiter=BusyLimiter())
    table.registry.enable_logging()
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "toolregistry_server.execution.logger",
        SimpleNamespace(
            info=lambda message, **fields: records.append(
                {"outcome": fields["outcome"], "reason": fields["reason"]}
            )
        ),
    )
    try:
        response = await server.handle_message(
            {
                **_call_message(),
                "params": {"name": "stateful", "arguments": {}, "_meta": _MODERN_META},
            },
            protocol_version=_MODERN_VERSION,
        )
        assert response["error"]["code"] == BUSY_ERROR_CODE
        [entry] = table.registry.get_execution_log().get_entries()
        assert entry.metadata["outcome"] == "busy"
        assert entry.error == response["error"]["message"]
        assert entry.exception_type == "ClientBusyTimeout"
        assert records == [{"outcome": "busy", "reason": entry.error}]
        assert server.session_manager.active_session_count == 0
    finally:
        await server.aclose()


@pytest.mark.asyncio
async def test_execution_mcp_error_records_error_reason_and_call_error(monkeypatch):
    registry = ToolRegistry()

    def fail() -> None:
        raise MCPError(-32001, "execution refused")

    registry.register(fail, name="stateful")
    table = RouteTable(registry)
    table.registry.enable_logging()
    server = create_native_mcp_server(table)
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "toolregistry_server.execution.logger",
        SimpleNamespace(
            info=lambda message, **fields: records.append(
                {"outcome": fields["outcome"], "reason": fields["reason"]}
            )
        ),
    )
    try:
        response = await server.handle_message(
            {
                **_call_message(),
                "params": {"name": "stateful", "arguments": {}, "_meta": _MODERN_META},
            },
            protocol_version=_MODERN_VERSION,
        )
        assert response["error"]["message"] == "execution refused"
        [entry] = table.registry.get_execution_log().get_entries()
        assert entry.error == "execution refused"
        assert entry.exception_type == "MCPError"
        assert "outcome" not in entry.metadata
        assert records == [{"outcome": "error", "reason": "execution refused"}]
        assert server.session_manager.active_session_count == 0
    finally:
        await server.aclose()


def test_unknown_content_block_degrades_to_text_without_logger_error():
    content, multimodal = _content_blocks(
        [{"type": "video", "url": "https://example.invalid/video.mp4"}]
    )
    assert multimodal is False
    assert content[0]["type"] == "text"
    assert "video" in content[0]["text"]


@pytest.mark.asyncio
async def test_progress_observer_drains_before_return():
    from types import SimpleNamespace

    from toolregistry_server.adapters.mcp.native_server import _progress_observer

    _, server = _server_with_session_tool()
    try:
        sid = server.create_session(_HANDSHAKE_VERSION, owner="stdio-owner")
        session = server.get_session(sid, owner="stdio-owner")
        delivered = []
        session.stdio_delivery = lambda message: delivered.append(message) or True
        context = SimpleNamespace(
            meta={"progressToken": "p"}, session_id=sid, session=session
        )
        async with _progress_observer(server, context, "tool") as observe:
            observe(SimpleNamespace(fraction=0.5, message="working", kind="progress"))
        assert delivered == [
            {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": "p",
                    "progress": 0.5,
                    "total": 1,
                    "message": "working",
                },
            }
        ]
    finally:
        await server.aclose()
