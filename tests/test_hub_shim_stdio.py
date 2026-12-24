"""End-to-end tests: the native hub-shim over real stdio against a real hub.

Each test starts a real local hub in a subprocess, then runs the ``hub-shim``
command as another subprocess and talks to it over its stdin and stdout.  The
shim uses no official MCP SDK; the interop test drives it with the SDK client
to prove the two stacks agree on the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from tests.test_hub_shim import (
    _create_hub_key,
    _start_hub,
    _tcp_endpoint,
    _terminate,
    _wait_for_endpoint,
)
from toolregistry_server.gateway import local_hub
from toolregistry_server.gateway.endpoint import HUB_PROTOCOL_MAJOR, write_endpoint

pytestmark = pytest.mark.skipif(os.name == "nt", reason="local hub is POSIX-only")

_SHIM_MAIN = "import sys; from toolregistry_server.cli import main; sys.exit(main())"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep every test out of the real state directory."""
    monkeypatch.setenv("TOOLREGISTRY_HOME", str(tmp_path))
    return tmp_path


def _shim_argv(name: str, key_file: Path, *extra: str) -> list[str]:
    return [
        sys.executable,
        "-c",
        _SHIM_MAIN,
        "hub-shim",
        "--name",
        name,
        "--key-file",
        str(key_file),
        "--no-spawn",
        *extra,
    ]


def _write_key_file(home) -> Path:
    path = Path(home) / "client.key"
    path.write_text(_create_hub_key(home) + "\n", encoding="utf-8")
    return path


class _Shim:
    """The shim subprocess, driven with newline-delimited JSON-RPC."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self._next_id = 0
        self.notifications: list[dict] = []

    @classmethod
    async def start(cls, argv: list[str]) -> _Shim:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(os.environ),
        )
        return cls(process)

    def send(self, message: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message).encode() + b"\n")

    async def _read(self, timeout: float) -> dict:
        assert self.process.stdout is not None
        line = await asyncio.wait_for(self.process.stdout.readline(), timeout)
        assert line, "the shim closed stdout"
        return json.loads(line)

    async def request(
        self, method: str, params: dict | None = None, timeout: float = 60
    ) -> dict:
        self._next_id += 1
        request_id = self._next_id
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            }
        )
        while True:
            message = await self._read(timeout)
            if message.get("id") == request_id:
                return message
            self.notifications.append(message)

    async def initialize(self) -> dict:
        reply = await self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "e2e", "version": "0"},
            },
        )
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply["result"]

    async def wait_for_notification(self, method: str, timeout: float = 60) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            for index, message in enumerate(self.notifications):
                if message.get("method") == method:
                    return self.notifications.pop(index)
            remaining = deadline - asyncio.get_running_loop().time()
            self.notifications.append(await self._read(max(remaining, 0.1)))

    async def close(self) -> int:
        """Close stdin as a client does, and return the exit code."""
        assert self.process.stdin is not None
        if not self.process.stdin.is_closing():
            self.process.stdin.close()
        try:
            return await asyncio.wait_for(self.process.wait(), 30)
        except asyncio.TimeoutError:
            self.process.kill()
            await self.process.wait()
            raise

    async def stderr(self) -> str:
        assert self.process.stderr is not None
        return (await self.process.stderr.read()).decode(errors="replace")


def _text(result: dict) -> str:
    return "".join(block.get("text", "") for block in result["content"])


@contextlib.asynccontextmanager
async def _hub(name: str, home, socket_path: str | None = None):
    process = _start_hub(name, socket_path)
    try:
        endpoint = await asyncio.to_thread(_wait_for_endpoint, name, process)
        yield process, endpoint
    finally:
        _terminate(process)


@pytest.fixture(params=["tcp", "unix"])
def transport(request, tmp_path):
    """Hub transport: ``None`` for TCP, or a socket path for a Unix socket."""
    return None if request.param == "tcp" else str(tmp_path / "hub.sock")


class TestNativeShimOverStdio:
    async def test_the_shim_serves_a_real_hub_end_to_end(
        self, transport, isolated_home
    ):
        name = "e2e-shim"
        key_file = _write_key_file(isolated_home)
        async with _hub(name, isolated_home, transport) as (_process, endpoint):
            assert endpoint.transport == ("unix" if transport else "tcp")
            shim = await _Shim.start(_shim_argv(name, key_file))
            try:
                info = await shim.initialize()
                assert info["serverInfo"]["name"] == "toolregistry-hub-shim"
                assert info["capabilities"]["tools"] == {"listChanged": True}

                listed = await shim.request("tools/list")
                assert [t["name"] for t in listed["result"]["tools"]] == ["add"]
                schema = listed["result"]["tools"][0]["inputSchema"]
                assert set(schema["properties"]) == {"a", "b"}

                called = await shim.request(
                    "tools/call", {"name": "add", "arguments": {"a": 2, "b": 3}}
                )
                assert called["result"].get("isError", False) is False
                assert "5" in _text(called["result"])
            finally:
                code = await shim.close()
            assert code == 0, await shim.stderr()

    async def test_a_hub_that_stops_and_returns_is_announced(self, isolated_home):
        name = "e2e-restart"
        key_file = _write_key_file(isolated_home)
        shim = None
        async with _hub(name, isolated_home) as (process, _endpoint):
            shim = await _Shim.start(_shim_argv(name, key_file))
            try:
                await shim.initialize()
                listed = await shim.request("tools/list")
                assert len(listed["result"]["tools"]) == 1

                assert local_hub.stop_hub(name, timeout=10) == 0
                await asyncio.to_thread(process.wait, 10)

                failed = await shim.request(
                    "tools/call", {"name": "add", "arguments": {"a": 1, "b": 1}}
                )
                assert failed["result"]["isError"] is True
                assert f"hub {name!r} is unavailable" in _text(failed["result"])
                empty = await shim.request("tools/list")
                assert empty["result"]["tools"] == []

                restarted = _start_hub(name)
                try:
                    await asyncio.to_thread(_wait_for_endpoint, name, restarted)
                    note = await shim.wait_for_notification(
                        "notifications/tools/list_changed", timeout=60
                    )
                    assert note["method"] == "notifications/tools/list_changed"

                    again = await shim.request("tools/list")
                    assert [t["name"] for t in again["result"]["tools"]] == ["add"]
                    ok = await shim.request(
                        "tools/call", {"name": "add", "arguments": {"a": 4, "b": 4}}
                    )
                    assert "8" in _text(ok["result"])
                finally:
                    _terminate(restarted)
            finally:
                await shim.close()

    async def test_a_protocol_major_mismatch_exits_one_before_serving(
        self, isolated_home
    ):
        name = "e2e-mismatch"
        key_file = _write_key_file(isolated_home)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        try:
            write_endpoint(
                _tcp_endpoint(
                    name=name,
                    port=int(listener.getsockname()[1]),
                    protocol=HUB_PROTOCOL_MAJOR + 1,
                )
            )
            shim = await _Shim.start(_shim_argv(name, key_file))
            code = await shim.close()
            assert code == 1
            assert "protocol" in await shim.stderr()
        finally:
            listener.close()

    async def test_without_a_hub_the_shim_starts_and_stays_usable(self, isolated_home):
        key_file = _write_key_file(isolated_home)
        shim = await _Shim.start(_shim_argv("e2e-absent", key_file))
        try:
            await shim.initialize()
            assert (await shim.request("tools/list"))["result"]["tools"] == []
            failed = await shim.request("tools/call", {"name": "add", "arguments": {}})
            assert failed["result"]["isError"] is True
        finally:
            assert await shim.close() == 0


def _either(item, snake: str, camel: str):
    """Read a field from an SDK model: v2 spells it snake_case, v1 camelCase."""
    return getattr(item, snake) if hasattr(item, snake) else getattr(item, camel)


class TestSdkClientInterop:
    """The official SDK client drives the native shim."""

    async def test_an_sdk_client_lists_and_calls_through_the_shim(
        self, transport, isolated_home
    ):
        pytest.importorskip("mcp")
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        name = "e2e-sdk"
        key_file = _write_key_file(isolated_home)
        argv = _shim_argv(name, key_file)
        async with _hub(name, isolated_home, transport):
            params = StdioServerParameters(
                command=argv[0], args=argv[1:], env=dict(os.environ)
            )
            async with (
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                init = await session.initialize()
                assert (
                    _either(init, "server_info", "serverInfo").name
                    == "toolregistry-hub-shim"
                )
                assert (
                    _either(init.capabilities.tools, "list_changed", "listChanged")
                    is True
                )

                tools = await session.list_tools()
                assert [tool.name for tool in tools.tools] == ["add"]

                result = await session.call_tool("add", {"a": 2, "b": 3})
                assert _either(result, "is_error", "isError") is False
                assert "5" in "".join(b.text for b in result.content)
