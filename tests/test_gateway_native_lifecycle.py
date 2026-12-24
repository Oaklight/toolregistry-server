"""Lifecycle and Unix-socket tests for the native gateway."""

from __future__ import annotations

import asyncio
import stat
import urllib.request

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.gateway.app import GatewayAdapter
from toolregistry_server.keystore import ApiKeyStore


@pytest.mark.asyncio
async def test_two_serve_generations_rebuild_closed_transports():
    registry = ToolRegistry()
    registry.register(lambda text: text, name="echo", description="Echo")
    gateway = GatewayAdapter.create(
        RouteTable(registry), host="127.0.0.1", port=0, admin_token="operator"
    )

    for _ in range(2):
        task = asyncio.create_task(gateway.run_async(host="127.0.0.1", port=0))
        for _ in range(100):
            if gateway.app.port is not None:
                break
            await asyncio.sleep(0.01)
        assert gateway.app.port is not None

        def read():
            with urllib.request.urlopen(
                f"http://127.0.0.1:{gateway.app.port}/openapi/tools", timeout=5
            ) as response:
                return response.status

        assert await asyncio.to_thread(read) == 200
        gateway.app.shutdown()
        await task
        gateway.app.port = None


@pytest.mark.asyncio
async def test_unix_socket_permissions_and_cleanup(tmp_path):
    registry = ToolRegistry()
    registry.register(lambda text: text, name="echo", description="Echo")
    socket_path = tmp_path / "gateway.sock"
    gateway = GatewayAdapter.create(
        RouteTable(registry), socket_path=str(socket_path), admin_token="operator"
    )
    task = asyncio.create_task(
        gateway.run_async(host="127.0.0.1", port=0, socket_path=str(socket_path))
    )
    for _ in range(100):
        if socket_path.exists():
            break
        await asyncio.sleep(0.01)
    try:
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        writer.write(
            b"GET /openapi/tools HTTP/1.1\r\n"
            b"Host: localhost\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.read(65536), 5)
        assert response.startswith(b"HTTP/1.1 200")
        writer.close()
    finally:
        gateway.app.shutdown()
        await task
    assert not socket_path.exists()


@pytest.mark.asyncio
async def test_restart_reopens_owned_key_store_without_listener_leaks(tmp_path):
    registry = ToolRegistry()
    registry.register(lambda text: text, name="echo", description="Echo")
    database_path = tmp_path / "keys.db"
    store = ApiKeyStore(database_path)
    created = store.create("reader", {})
    store.close()
    gateway = GatewayAdapter.create(
        RouteTable(registry),
        keys_db=str(database_path),
        host="127.0.0.1",
        port=0,
        admin_token="operator",
    )
    baseline_listeners = len(gateway._route_table._listeners)

    for _ in range(3):
        task = asyncio.create_task(gateway.run_async(host="127.0.0.1", port=0))
        for _ in range(100):
            if gateway.app.port is not None:
                break
            await asyncio.sleep(0.01)
        assert gateway.app.port is not None

        def read():
            request = urllib.request.Request(
                f"http://127.0.0.1:{gateway.app.port}/openapi/tools",
                headers={"Authorization": f"Bearer {created.secret}"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status

        assert await asyncio.to_thread(read) == 200
        gateway.app.shutdown()
        await task
        gateway.app.port = None
        assert len(gateway._route_table._listeners) == 0

    assert baseline_listeners >= 0


@pytest.mark.asyncio
async def test_startup_failure_after_shutdown_can_be_retried(tmp_path):
    registry = ToolRegistry()
    registry.register(lambda text: text, name="echo", description="Echo")
    gateway = GatewayAdapter.create(
        RouteTable(registry),
        keys_db=str(tmp_path / "keys.db"),
        host="127.0.0.1",
        port=0,
        admin_token="operator",
    )
    task = asyncio.create_task(gateway.run_async(host="127.0.0.1", port=0))
    for _ in range(100):
        if gateway.app.port is not None:
            break
        await asyncio.sleep(0.01)
    assert gateway.app.port is not None
    gateway.app.shutdown()
    await task
    gateway.app.port = None

    original_builder = gateway._build_openapi_app

    def fail_rebuild():
        raise RuntimeError("injected rebuild failure")

    gateway._build_openapi_app = fail_rebuild
    with pytest.raises(RuntimeError, match="injected rebuild failure"):
        await gateway.run_async(host="127.0.0.1", port=0)
    assert gateway._key_store is None
    assert gateway._route_table._listeners == []

    gateway._build_openapi_app = original_builder
    task = asyncio.create_task(gateway.run_async(host="127.0.0.1", port=0))
    for _ in range(100):
        if gateway.app.port is not None:
            break
        await asyncio.sleep(0.01)
    assert gateway.app.port is not None
    gateway.app.shutdown()
    await task
