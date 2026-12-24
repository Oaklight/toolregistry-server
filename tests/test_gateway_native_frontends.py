"""Real-socket behavior tests for the native multi-frontend gateway."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import urllib.error
import urllib.request

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server._vendor.httpserver import App, StreamingResponse
from toolregistry_server.gateway import native_app
from toolregistry_server.gateway.app import GatewayAdapter


@pytest.fixture
def route_table() -> RouteTable:
    registry = ToolRegistry(name="native-frontends")
    registry.register(lambda a, b: a + b, name="add", description="Add")
    return RouteTable(registry)


async def _running(gateway: GatewayAdapter):
    task = asyncio.create_task(gateway.run_async(host="127.0.0.1", port=0))
    for _ in range(100):
        if gateway.app.port is not None:
            return task, gateway.app.port
        await asyncio.sleep(0.01)
    task.cancel()
    raise RuntimeError("native gateway did not start")


def _call(port: int, path: str, *, method: str = "GET", payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method=method,
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


@pytest.mark.asyncio
async def test_lazy_transports_and_dynamic_public_paths(route_table):
    gateway = GatewayAdapter.create(
        route_table, host="127.0.0.1", port=0, admin_token="operator"
    )
    assert gateway._mcp_server is None
    assert gateway._mcp_app is None
    task, port = await _running(gateway)
    try:
        status, _, _ = await asyncio.to_thread(_call, port, "/openapi/tools")
        assert status == 200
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
        status, headers, body = await asyncio.to_thread(
            _call,
            port,
            "/mcp",
            method="POST",
            payload=initialize,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert status == 200
        assert "mcp-session-id" in {key.lower() for key in headers}
        assert b'"protocolVersion":"2025-11-25"' in body

        gateway.update_frontend("openapi", path="/api")
        assert (await asyncio.to_thread(_call, port, "/openapi/tools"))[0] == 404
        assert (await asyncio.to_thread(_call, port, "/api/tools"))[0] == 200
        gateway.update_frontend("openapi", enabled=False)
        assert (await asyncio.to_thread(_call, port, "/api/tools"))[0] == 404
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_bearer_challenge_and_admin_operator_separation(route_table):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        tokens=["service"],
        admin_token="operator",
        admin_enabled=True,
    )
    task, port = await _running(gateway)
    try:
        status, headers, _ = await asyncio.to_thread(_call, port, "/openapi/tools")
        assert status == 401
        assert headers["WWW-Authenticate"].startswith("Bearer resource_metadata=")
        assert (
            await asyncio.to_thread(
                _call,
                port,
                "/openapi/tools",
                headers={"Authorization": "Bearer service"},
            )
        )[0] == 200

        # The UI shell is public by design; API data always requires the operator token.
        assert (await asyncio.to_thread(_call, port, "/admin/"))[0] == 200
        assert (await asyncio.to_thread(_call, port, "/admin/api/tools"))[0] == 401
        assert (
            await asyncio.to_thread(
                _call,
                port,
                "/admin/api/tools",
                headers={"Authorization": "Bearer service"},
            )
        )[0] == 401
        assert (
            await asyncio.to_thread(
                _call,
                port,
                "/admin/api/tools",
                headers={"Authorization": "Bearer operator"},
            )
        )[0] == 200
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_openapi_body_cap_precedes_tool_execution(route_table):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=16,
        admin_token="operator",
    )
    task, port = await _running(gateway)
    try:
        status, _, body = await asyncio.to_thread(
            _call,
            port,
            "/openapi/tools/default/add",
            method="POST",
            payload={"a": 1, "b": 2, "padding": "x" * 64},
            headers={"Content-Type": "application/json"},
        )
        assert status == 413
        assert b"Request body too large" in body
    finally:
        gateway.app.shutdown()
        await task


async def _raw_exchange(port: int, request: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(65536), 5)
    finally:
        writer.close()
        await writer.wait_closed()


async def _read_raw_response(
    reader: asyncio.StreamReader,
) -> tuple[bytes, dict[str, str], bytes]:
    status = await asyncio.wait_for(reader.readline(), 5)
    headers = {}
    while True:
        line = await asyncio.wait_for(reader.readline(), 5)
        if line == b"\r\n":
            break
        assert line, "EOF in response headers"
        key, value = line.decode("latin-1").split(":", 1)
        headers[key.lower()] = value.strip()
    body = await asyncio.wait_for(reader.readexactly(int(headers["content-length"])), 5)
    return status, headers, body


async def _wait_for_active_requests(
    gateway: GatewayAdapter, expected: int, *, timeout: float = 5
) -> None:
    """Wait for the connection finalizer after the client sees a response."""

    async def wait() -> None:
        while gateway._active_requests != expected:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=timeout)


def _chunked_request(path: str, payload: bytes) -> bytes:
    chunks = [payload[:5], payload[5:]]
    wire = (
        b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" for chunk in chunks)
        + b"0\r\n\r\n"
    )
    return (
        f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
        "Content-Type: application/json\r\n"
        "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
    ).encode() + wire


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_max_body_size", [0, 64])
async def test_chunked_body_cap_returns_readable_413(route_table, stream_max_body_size):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=16,
        stream_max_body_size=stream_max_body_size,
        admin_token="operator",
    )
    task, port = await _running(gateway)
    try:
        payload = json.dumps({"a": 1, "b": 2, "padding": "x" * 64}).encode()
        response = await _raw_exchange(
            port, _chunked_request("/openapi/tools/default/add", payload)
        )
        assert response.startswith(b"HTTP/1.1 413")
        assert b'{"detail":"Request body too large"}' in response
        await _wait_for_active_requests(gateway, 0)
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_max_body_size", [0, 4096])
async def test_streamed_mib_chunked_body_cap_returns_readable_413(
    route_table, stream_max_body_size
):
    """Drain an iterator-rejected upload through its HTTP body boundary.

    Zero retains the buffered read-phase control; it does not enter the
    iterator-raised branch.  The 4096 case keeps the client write side open
    and requires prompt final EOF and connection-finalizer cleanup.
    """
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=1024,
        stream_max_body_size=stream_max_body_size,
        admin_token="operator",
        write_config=False,
    )
    task, port = await _running(gateway)
    try:
        if stream_max_body_size == 0:
            payload = json.dumps({"a": 1, "b": 2, "padding": "x" * 2048}).encode()
            response = await _raw_exchange(
                port, _chunked_request("/openapi/tools/default/add", payload)
            )
            assert response.startswith(b"HTTP/1.1 413")
            assert b'{"detail":"Request body too large"}' in response
            await _wait_for_active_requests(gateway, 0, timeout=1.5)
            return

        for size in (100_000, 1_048_576, 4_000_000):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                prefix = b'{"a": 1, "b": 2, "padding": "'
                suffix = b'"}'
                payload = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
                assert len(payload) == size
                writer.write(
                    b"POST /openapi/tools/default/add HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                writer.write(f"{len(prefix):x}\r\n".encode() + prefix + b"\r\n")
                # Cross the iterator cap with the size line alone.  Its data
                # remains pending when the exact 413 response arrives.
                writer.write(f"{size - len(prefix):x};rejected=yes\r\n".encode())
                await writer.drain()

                status = await asyncio.wait_for(reader.readline(), 5)
                headers = {}
                while line := await asyncio.wait_for(reader.readline(), 5):
                    if line == b"\r\n":
                        break
                    key, value = line.decode("latin-1").split(":", 1)
                    headers[key.lower()] = value.strip()
                body = await asyncio.wait_for(
                    reader.readexactly(int(headers["content-length"])), 5
                )
                assert status.startswith(b"HTTP/1.1 413 "), size
                assert json.loads(body) == {"detail": "Request body too large"}, size

                # A cancelled StreamReader read is safe to retry.  The broken
                # half-close patch returns b"" here instead of timing out.
                try:
                    early = await asyncio.wait_for(reader.read(1), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
                else:
                    raise AssertionError(
                        f"server sent data or EOF before the upload completed: {early!r}"
                    )

                following = b"after"
                remaining = (
                    payload[len(prefix) :]
                    + b"\r\n"
                    + f"{len(following):x};part=two\r\n".encode()
                    + following
                    + b"\r\n0;done=yes\r\nX-Test: complete\r\n\r\n"
                )
                for offset in range(0, len(remaining), 65536):
                    writer.write(remaining[offset : offset + 65536])
                    await writer.drain()
                # Deliberately no writer.write_eof(): the complete zero chunk
                # and trailer section must be sufficient for the server close.
                started = time.monotonic()
                assert await asyncio.wait_for(reader.read(), timeout=1.5) == b"", size
                assert time.monotonic() - started < 1.5, size
                await _wait_for_active_requests(gateway, 0, timeout=1.5)
                assert time.monotonic() - started < 1.5, size
            finally:
                writer.close()
                await writer.wait_closed()
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [100_000, 1_048_576, 4_000_000])
async def test_declared_content_length_cap_drains_remainder(
    route_table, size, monkeypatch
):
    """Drain the declared remainder after the gateway short-circuit, not chunks."""
    sentinel = b"GET /openapi/tools HTTP/1.1\r\nHost: localhost\r\n\r\n"
    buffered_after_drain = []
    snapshot_ready = asyncio.Event()
    sentinel_arrived = asyncio.Event()
    discard_exact = native_app._discard_exact

    async def record_buffer_after_drain(reader, length):
        arrival = bytes(reader._buffer)
        if sentinel in arrival:
            sentinel_arrived.set()
        feed_data = reader.feed_data

        def observe_arrival(data):
            nonlocal arrival
            feed_data(data)
            arrival += data
            if sentinel in arrival:
                sentinel_arrived.set()

        monkeypatch.setattr(reader, "feed_data", observe_arrival)
        result = await discard_exact(reader, length)
        await asyncio.wait_for(sentinel_arrived.wait(), 1.5)
        buffered_after_drain.append(bytes(reader._buffer))
        snapshot_ready.set()
        return result

    monkeypatch.setattr(native_app, "_discard_exact", record_buffer_after_drain)
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=1024,
        stream_max_body_size=4096,
        admin_token="operator",
        write_config=False,
    )
    task, port = await _running(gateway)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        prefix = b'{"a": 1, "b": 2, "padding": "'
        suffix = b'"}'
        payload = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
        writer.write(
            b"POST /openapi/tools/default/add HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            b"Connection: close\r\n"
            + f"Content-Length: {size}\r\n\r\n".encode()
            + prefix
        )
        await writer.drain()

        status, headers, body = await _read_raw_response(reader)
        assert status.startswith(b"HTTP/1.1 413 "), size
        assert headers["connection"].lower() == "close", size
        assert json.loads(body) == {"detail": "Request body too large"}, size

        remaining = payload[len(prefix) :]
        for offset in range(0, len(remaining), 65536):
            writer.write(remaining[offset : offset + 65536])
            await writer.drain()
        # The observer waits for sentinel arrival before taking a
        # non-consuming snapshot, so drain completion cannot race the send.
        writer.write(sentinel)
        await writer.drain()
        await asyncio.wait_for(snapshot_ready.wait(), 1.5)
        assert buffered_after_drain == [sentinel], size
        # Keep the client write side open: the declared boundary alone must
        # let the server finish draining, close normally, and release cleanup.
        started = time.monotonic()
        assert await asyncio.wait_for(reader.read(), 1.5) == b"", size
        await _wait_for_active_requests(gateway, 0, timeout=1.5)
        assert time.monotonic() - started < 1.5, size
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_declared_content_length_cap_stalled_drain_is_bounded(
    route_table, monkeypatch
):
    """Bound a stalled declared-length drain and release the active request."""
    monkeypatch.setattr(native_app, "_REJECT_DRAIN_TIMEOUT", 0.05)
    drain_started = asyncio.Event()
    drain_cancelled = asyncio.Event()
    discard_exact = native_app._discard_exact

    async def observe_discard(reader, length):
        drain_started.set()
        try:
            return await discard_exact(reader, length)
        except asyncio.CancelledError:
            drain_cancelled.set()
            raise

    monkeypatch.setattr(native_app, "_discard_exact", observe_discard)
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=1024,
        stream_max_body_size=4096,
        admin_token="operator",
        write_config=False,
    )
    task, port = await _running(gateway)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(
            b"POST /openapi/tools/default/add HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 100000\r\n\r\n"
            b'{"a": 1, "b": 2, "padding": "'
        )
        await writer.drain()
        status, _headers, body = await _read_raw_response(reader)
        assert status.startswith(b"HTTP/1.1 413 ")
        assert json.loads(body) == {"detail": "Request body too large"}

        await asyncio.wait_for(drain_started.wait(), 1)
        await asyncio.wait_for(drain_cancelled.wait(), 1)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        await _wait_for_active_requests(gateway, 0, timeout=1)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_unauthenticated_upload_is_not_preloaded(route_table):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        max_body_size=16,
        tokens=["service"],
        admin_token="operator",
    )
    task, port = await _running(gateway)
    try:
        payload = b"x" * 64
        request = (
            b"POST /openapi/tools/default/add HTTP/1.1\r\nHost: localhost\r\n"
            + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload
        )
        response = await _raw_exchange(port, request)
        assert response.startswith(b"HTTP/1.1 401")
        assert gateway._active_requests == 0
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_mode", ["raise", "replace"])
async def test_replaced_stream_runs_explicit_background(route_table, hook_mode):
    gateway = GatewayAdapter.create(
        route_table, host="127.0.0.1", port=0, admin_token="operator"
    )
    cleaned = []

    async def generate():
        try:
            await asyncio.Event().wait()
            yield b"never"
        finally:
            cleaned.append("generator")

    async def background():
        cleaned.append("background")

    child = App()

    @child.get("/stream")
    async def stream(request):
        return StreamingResponse(generate(), background=background)

    gateway._native_app.children["openapi"] = child
    if hook_mode == "raise":

        async def after(request, response):
            raise RuntimeError("after failed")

    else:

        async def after(request, response):
            return {"replacement": True}

    gateway.app.after_request(after)
    task, port = await _running(gateway)
    try:
        response = await _raw_exchange(
            port,
            b"GET /openapi/stream HTTP/1.1\r\nHost: localhost\r\n"
            b"Connection: close\r\n\r\n",
        )
        expected = b"500" if hook_mode == "raise" else b"200"
        assert expected in response.split(b"\r\n", 1)[0]
        assert cleaned == ["background"]
        await _wait_for_active_requests(gateway, 0)
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_child_replacement_discards_openapi_subscriber(route_table):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        admin_token="operator",
        max_sse_subscribers=2,
    )
    endpoint = next(
        route.handler
        for route in gateway._openapi_app._routes
        if route.pattern.pattern == "^/events$"
    )
    subscribers = next(
        cell.cell_contents
        for cell in endpoint.__closure__
        if isinstance(cell.cell_contents, set)
    )

    async def replace(request, response):
        if isinstance(response, StreamingResponse):
            return {"replacement": True}

    gateway._openapi_app.after_request(replace)
    task, port = await _running(gateway)
    try:
        response = await _raw_exchange(
            port,
            b"GET /openapi/events HTTP/1.1\r\nHost: localhost\r\n"
            b"Accept: text/event-stream\r\nConnection: close\r\n\r\n",
        )
        assert response.startswith(b"HTTP/1.1 200")
        assert subscribers == set()
        await _wait_for_active_requests(gateway, 0)
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_dynamic_rpc_metadata_and_challenge(route_table):
    gateway = GatewayAdapter.create(
        route_table,
        host="127.0.0.1",
        port=0,
        tokens=["service"],
        admin_token="operator",
        write_config=False,
    )
    task, port = await _running(gateway)
    try:
        gateway.update_frontend("mcp", path="/rpc")
        status, headers, _ = await asyncio.to_thread(_call, port, "/openapi/tools")
        assert status == 401
        assert (
            f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource/rpc"
            in headers["WWW-Authenticate"]
        )

        status, _, body = await asyncio.to_thread(
            _call, port, "/.well-known/oauth-protected-resource/rpc"
        )
        assert status == 200
        assert json.loads(body)["resource"] == f"http://127.0.0.1:{port}/rpc"
        assert (
            await asyncio.to_thread(
                _call, port, "/.well-known/oauth-protected-resource/mcp"
            )
        )[0] == 404
    finally:
        gateway.app.shutdown()
        await task


@pytest.mark.asyncio
async def test_disconnect_cleans_stream_background_exactly_once(route_table):
    gateway = GatewayAdapter.create(
        route_table, host="127.0.0.1", port=0, admin_token="operator"
    )
    cleaned = []
    started = asyncio.Event()

    async def generate():
        try:
            started.set()
            await asyncio.Event().wait()
            yield b"never"
        finally:
            cleaned.append("generator")

    async def background():
        cleaned.append("background")

    child = App()

    @child.get("/stream")
    async def stream(request):
        return StreamingResponse(
            generate(),
            background=background,
            disconnect_on_eof=True,
            disconnect_check_interval=0.01,
            disconnect_cleanup_timeout=0.2,
        )

    gateway._native_app.children["openapi"] = child
    task, port = await _running(gateway)
    reader = writer = None
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /openapi/stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        await asyncio.wait_for(started.wait(), 2)
        writer.write_eof()
        await writer.drain()
        for _ in range(200):
            if cleaned == ["generator", "background"]:
                break
            await asyncio.sleep(0.01)
        assert cleaned == ["generator", "background"]
        assert gateway._active_requests == 0
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        gateway.app.shutdown()
        await task
