"""Interoperability: the official MCP Python SDK as a client of the native server.

The server runtime does not depend on the SDK.  These tests run a real SDK
client against the native server over stdio and streamable HTTP, which is the
only place the SDK is required.  Install it with
``pip install toolregistry-server[mcp-sdk]``; without it the module skips.
"""

from __future__ import annotations

import asyncio
import contextlib
import queue
import sys
import textwrap
import threading
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from toolregistry import ToolRegistry  # noqa: E402

from toolregistry_server import App  # noqa: E402

pytestmark = pytest.mark.asyncio

_SRC = Path(__file__).resolve().parents[2] / "src"


def _is_error(result) -> bool:
    return bool(getattr(result, "is_error", getattr(result, "isError", False)))


def _client_session():
    from mcp.client.session import ClientSession

    return ClientSession


def _http_client(url: str):
    streamable_http = pytest.importorskip("mcp.client.streamable_http")
    # 1.22..1.2x name the factory streamablehttp_client, later releases
    # streamable_http_client.
    factory = getattr(streamable_http, "streamablehttp_client", None)
    if factory is None:
        factory = streamable_http.streamable_http_client
    return factory(url)


def _registry() -> ToolRegistry:
    def add(a: int, b: int) -> int:
        """Add two integers."""
        return a + b

    def boom() -> str:
        """Always fail."""
        raise RuntimeError("kaboom")

    registry = ToolRegistry()
    registry.register(add)
    registry.register(boom)
    return registry


@contextlib.asynccontextmanager
async def _running_gateway(registry: ToolRegistry):
    gateway = App().create_gateway(registry=registry, host="127.0.0.1", port=0)
    started: queue.Queue = queue.Queue()
    thread = threading.Thread(
        target=asyncio.run,
        args=(
            gateway.run_async(
                host="127.0.0.1",
                port=0,
                on_started=lambda server, bound: started.put((server, bound)),
            ),
        ),
        daemon=True,
    )
    thread.start()
    server, bound = await asyncio.to_thread(started.get, True, 60)
    try:
        yield gateway, f"http://{bound[0]}:{bound[1]}/mcp"
    finally:
        server.shutdown()
        await asyncio.to_thread(thread.join, 30)


async def _exercise(session) -> None:
    await session.initialize()

    listed = await session.list_tools()
    assert {tool.name for tool in listed.tools} >= {"add", "boom"}

    added = await session.call_tool("add", {"a": 2, "b": 3})
    assert not _is_error(added)
    assert added.content[0].text == "5"

    failed = await session.call_tool("boom", {})
    assert _is_error(failed)


async def test_sdk_client_over_streamable_http():
    client_session = _client_session()
    async with (
        _running_gateway(_registry()) as (_gateway, url),
        _http_client(url) as streams,
        client_session(streams[0], streams[1]) as session,
    ):
        await _exercise(session)


async def test_open_session_count_sees_a_streamable_http_session():
    """A real SDK session is counted while the client holds it open."""
    client_session = _client_session()
    async with (
        _running_gateway(_registry()) as (gateway, url),
        _http_client(url) as streams,
        client_session(streams[0], streams[1]) as session,
    ):
        await session.initialize()

        assert gateway.open_session_count() >= 1

    assert gateway.open_session_count() == 0


def _stdio_params(tmp_path):
    from mcp.client.stdio import StdioServerParameters

    script = tmp_path / "serve_stdio.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys

            sys.path.insert(0, {str(_SRC)!r})

            from toolregistry import ToolRegistry

            from toolregistry_server import RouteTable
            from toolregistry_server.adapters.mcp import MCPAdapter

            def add(a: int, b: int) -> int:
                \"\"\"Add two integers.\"\"\"
                return a + b

            def boom() -> str:
                \"\"\"Always fail.\"\"\"
                raise RuntimeError("kaboom")

            registry = ToolRegistry()
            registry.register(add)
            registry.register(boom)
            MCPAdapter(RouteTable(registry)).run(transport="stdio")
            """
        )
    )
    return StdioServerParameters(command=sys.executable, args=[str(script)])


def _protocol_error_types() -> tuple[type[BaseException], ...]:
    from mcp.shared import exceptions

    return tuple(
        getattr(exceptions, name)
        for name in ("MCPError", "McpError")
        if hasattr(exceptions, name)
    )


async def test_sdk_client_over_stdio(tmp_path):
    from mcp.client.stdio import stdio_client

    client_session = _client_session()
    async with (
        stdio_client(_stdio_params(tmp_path)) as streams,
        client_session(streams[0], streams[1]) as session,
    ):
        await _exercise(session)


async def test_sdk_client_gets_a_protocol_error_for_an_unknown_tool_over_stdio(
    tmp_path,
):
    from mcp.client.stdio import stdio_client

    client_session = _client_session()
    async with (
        stdio_client(_stdio_params(tmp_path)) as streams,
        client_session(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        with pytest.raises(_protocol_error_types()):
            await session.call_tool("does_not_exist", {})


async def test_sdk_client_gets_a_protocol_error_for_an_unknown_tool_over_http():
    """The native server answers ``-32602`` with HTTP 400 (spec 2026-07-28).

    SDK 1.x raises that status from its transport task instead of surfacing
    the JSON-RPC error, so this case only holds for SDK 2.x.
    """
    from mcp.shared import exceptions

    if not hasattr(exceptions, "MCPError"):
        pytest.skip("SDK 1.x does not surface JSON-RPC errors sent with HTTP 400")
    client_session = _client_session()
    async with (
        _running_gateway(_registry()) as (_gateway, url),
        _http_client(url) as streams,
        client_session(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        with pytest.raises(_protocol_error_types()):
            await session.call_tool("does_not_exist", {})
