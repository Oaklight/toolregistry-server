"""Real-socket regressions for native admin proxy framing and cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from toolregistry_server._vendor.httpserver import Headers
from toolregistry_server.gateway import admin_proxy, native_app
from toolregistry_server.gateway.admin_proxy import (
    GatewayAdminProxyApp,
    _read_final_response_head,
    _response_header_data,
    _UpstreamError,
    _UpstreamOwner,
)
from toolregistry_server.gateway.frontends import Frontend, FrontendRegistry
from toolregistry_server.gateway.native_app import NativeGatewayApp

_TIMEOUT = 3.0
_HeadHandler = Callable[
    [asyncio.StreamReader, asyncio.StreamWriter, "_Exchange"],
    Awaitable[None],
]


async def _await(event: asyncio.Event) -> None:
    """Wait for a test event with a bounded timeout."""
    await asyncio.wait_for(event.wait(), timeout=_TIMEOUT)


async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
    """Close a test socket and suppress an already-reset peer."""
    if writer is None:
        return
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), timeout=_TIMEOUT)


@dataclass
class _Exchange:
    """Bytes and EOF observed on one controlled upstream connection."""

    head: bytes = b""
    wire: bytes = b""
    eof: bool = False
    eof_event: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def body(self) -> bytes:
        """Return the recorded request bytes after the head."""
        return self.wire[len(self.head) :]


class _RecordingReader:
    """Delegate stream reads while recording bytes consumed by a drain."""

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self.data = bytearray()

    async def read(self, size: int = -1) -> bytes:
        """Read and record up to *size* bytes."""
        data = await self._reader.read(size)
        self.data.extend(data)
        return data

    async def readline(self) -> bytes:
        """Read and record one line."""
        data = await self._reader.readline()
        self.data.extend(data)
        return data

    async def readexactly(self, size: int) -> bytes:
        """Read and record exactly *size* bytes."""
        data = await self._reader.readexactly(size)
        self.data.extend(data)
        return data

    def __getattr__(self, name: str) -> Any:
        """Delegate stream state such as ``at_eof`` to the real reader."""
        return getattr(self._reader, name)


class _ControlledUpstream:
    """Run a scripted async handler on an ephemeral loopback listener."""

    def __init__(self, handler: _HeadHandler) -> None:
        self._handler = handler
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self.exchanges: list[_Exchange] = []
        self.errors: list[Exception] = []
        self.port = 0

    async def start(self) -> None:
        """Bind the controlled upstream to an ephemeral port."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Close the listener and any connections left by a script."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for writer in list(self._writers):
            await _close_writer(writer)
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        if tasks:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=_TIMEOUT
            )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        exchange = _Exchange()
        self.exchanges.append(exchange)
        self._writers.add(writer)
        try:
            await self._handler(reader, writer, exchange)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self._writers.discard(writer)
            if task is not None:
                self._tasks.discard(task)
            await _close_writer(writer)
            exchange.closed.set()


@asynccontextmanager
async def _upstream(handler: _HeadHandler):
    """Yield a running controlled upstream."""
    server = _ControlledUpstream(handler)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _read_head(
    reader: asyncio.StreamReader, exchange: _Exchange | None = None
) -> bytes:
    """Read one CRLF-terminated HTTP head and optionally record it."""
    data = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=_TIMEOUT)
    if exchange is not None:
        exchange.head = data
        exchange.wire += data
    return data


async def _read_exact(
    reader: asyncio.StreamReader, size: int, exchange: _Exchange
) -> bytes:
    """Read and record an exact upstream request byte count."""
    data = await asyncio.wait_for(reader.readexactly(size), timeout=_TIMEOUT)
    exchange.wire += data
    return data


async def _read_line(reader: asyncio.StreamReader, exchange: _Exchange) -> bytes:
    """Read and record one upstream request line."""
    data = await asyncio.wait_for(reader.readline(), timeout=_TIMEOUT)
    exchange.wire += data
    return data


async def _read_to_eof(reader: asyncio.StreamReader, exchange: _Exchange) -> bytes:
    """Record all remaining upstream bytes through EOF."""
    data = await asyncio.wait_for(reader.read(), timeout=_TIMEOUT)
    exchange.wire += data
    exchange.eof = True
    exchange.eof_event.set()
    return data


def _fields(head: bytes) -> tuple[bytes, list[tuple[str, str]]]:
    """Return a start line and case-normalized fields from an HTTP head."""
    lines = head[:-4].split(b"\r\n")
    headers = []
    for line in lines[1:]:
        name, value = line.split(b":", 1)
        headers.append((name.decode().lower(), value.strip().decode()))
    return lines[0], headers


async def _read_chunked_request(
    reader: asyncio.StreamReader, exchange: _Exchange
) -> None:
    """Consume a valid chunked request, including its trailer section."""
    while True:
        line = await _read_line(reader, exchange)
        size = int(line[:-2].split(b";", 1)[0], 16)
        if size:
            await _read_exact(reader, size + 2, exchange)
            continue
        while await _read_line(reader, exchange) not in (b"\r\n", b"\n"):
            pass
        return


async def _read_request(reader: asyncio.StreamReader, exchange: _Exchange) -> None:
    """Read one complete request head and its declared or chunked body."""
    head = await _read_head(reader, exchange)
    _, headers = _fields(head)
    lengths = [value for name, value in headers if name == "content-length"]
    encodings = [value for name, value in headers if name == "transfer-encoding"]
    if lengths:
        await _read_exact(reader, int(lengths[0]), exchange)
    elif encodings:
        await _read_chunked_request(reader, exchange)


def _response_parts(wire: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    """Split one complete downstream response into status, fields, and body."""
    head, separator, body = wire.partition(b"\r\n\r\n")
    assert separator
    start, headers = _fields(head + b"\r\n\r\n")
    return int(start.split()[1]), headers, body


def _header_values(headers: list[tuple[str, str]], name: str) -> list[str]:
    """Return all values for one case-normalized response field."""
    return [value for key, value in headers if key == name]


def _request(
    path: str = "/resource",
    *,
    method: str = "GET",
    headers: bytes = b"",
    body: bytes = b"",
    composed: bool = False,
) -> bytes:
    """Build a raw HTTP/1.1 request with an explicit close policy."""
    if composed:
        path = "/admin" + path
    return (
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n".encode()
        + headers
        + b"Connection: close\r\n\r\n"
        + body
    )


def _fixed_response(
    status: int = 200, *, headers: bytes = b"", body: bytes = b""
) -> bytes:
    """Build one controlled final response with explicit wire framing."""
    reason = {200: "OK", 204: "No Content", 304: "Not Modified"}[status]
    return f"HTTP/1.1 {status} {reason}\r\n".encode() + headers + b"\r\n" + body


@dataclass
class _ProxyTarget:
    """Running public listener and its direct or composed applications."""

    port: int
    proxy: GatewayAdminProxyApp
    app: Any


@asynccontextmanager
async def _proxy_server(app: Any):
    """Serve a native app on an ephemeral loopback port."""
    started = asyncio.Event()

    def on_started(_app: Any) -> None:
        started.set()

    task = asyncio.create_task(app.serve("127.0.0.1", 0, on_started=on_started))
    try:
        await _await(started)
        assert app.port is not None
        yield app.port
    finally:
        app.shutdown()
        await asyncio.wait_for(task, timeout=_TIMEOUT)


def _composed_app(proxy: GatewayAdminProxyApp, max_body_size: int) -> NativeGatewayApp:
    """Mount a proxy as the admin child of a native composition root."""
    registry = FrontendRegistry([Frontend("admin", "/admin", True, "http")])
    return NativeGatewayApp(
        registry=registry,
        children={"admin": proxy},
        max_body_size=max_body_size,
        child_max_body_sizes={"admin": proxy._max_bytes},
    )


@asynccontextmanager
async def _running_proxy(
    upstream: _ControlledUpstream,
    *,
    composed: bool = False,
    max_bytes: int = 1024,
):
    """Yield a real direct proxy or a proxy below ``NativeGatewayApp``."""
    proxy = GatewayAdminProxyApp(
        port_provider=lambda: upstream.port,
        max_bytes=max_bytes,
        timeout=1.0,
    )
    app = _composed_app(proxy, max_bytes) if composed else proxy
    async with _proxy_server(app) as port:
        yield _ProxyTarget(port, proxy, app)


async def _exchange(port: int, request: bytes, *, half_close: bool = False) -> bytes:
    """Send one request and collect the complete response through EOF."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(request)
        await writer.drain()
        if half_close:
            writer.write_eof()
            await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=_TIMEOUT)
    finally:
        await _close_writer(writer)


def _empty_response_headers(status: int, length: int) -> bytes:
    """Build special, repeated, hop-by-hop, and nominated response fields."""
    fields = [
        b"Content-Type: application/x-admin-test\r\n",
        b"Date: Wed, 23 Dec 2026 10:00:00 GMT\r\n",
        b"Set-Cookie: first=one; Path=/\r\n",
        b"Set-Cookie: second=two; HttpOnly\r\n",
        b"X-End-To-End: retained\r\n",
        b"Connection: close, X-Nominated\r\n",
        b"X-Nominated: remove-me\r\n",
        b"Keep-Alive: timeout=5\r\n",
        b"TE: trailers\r\n",
        b"Upgrade: test-protocol\r\n",
    ]
    if status == 204:
        fields.extend(
            [
                f"Content-Length: {length}\r\n".encode(),
                b"Transfer-Encoding: chunked\r\n",
            ]
        )
    else:
        fields.append(f"Content-Length: {length}\r\n".encode())
    return b"".join(fields)


def _assert_empty_response(
    wire: bytes, status: int, expected_length: str | None
) -> None:
    """Check preserved fields, repeated cookies, filtering, and empty body."""
    actual_status, headers, body = _response_parts(wire)
    assert actual_status == status
    assert _header_values(headers, "content-type") == ["application/x-admin-test"]
    assert _header_values(headers, "date") == ["Wed, 23 Dec 2026 10:00:00 GMT"]
    assert _header_values(headers, "set-cookie") == [
        "first=one; Path=/",
        "second=two; HttpOnly",
    ]
    assert _header_values(headers, "x-end-to-end") == ["retained"]
    assert _header_values(headers, "content-length") == (
        [] if expected_length is None else [expected_length]
    )
    for name in ("keep-alive", "te", "upgrade", "transfer-encoding", "x-nominated"):
        assert _header_values(headers, name) == []
    assert _header_values(headers, "connection") == ["close"]
    assert body == b""


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize(
    ("method", "status", "length", "expected_length"),
    [
        ("HEAD", 200, 123, "123"),
        ("GET", 204, 99, None),
        ("GET", 304, 456, "456"),
    ],
)
async def test_empty_responses_preserve_headers_and_close_upstream(
    composed: bool,
    method: str,
    status: int,
    length: int,
    expected_length: str | None,
) -> None:
    """HEAD, 204, and 304 retain legal fields and close their upstream."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_head(reader, exchange)
        writer.write(
            _fixed_response(status, headers=_empty_response_headers(status, length))
        )
        await writer.drain()
        await _read_to_eof(reader, exchange)

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(
                target.port, _request(method=method, composed=composed)
            )
        _assert_empty_response(wire, status, expected_length)
        assert len(upstream.exchanges) == 1
        exchange = upstream.exchanges[0]
        await _await(exchange.eof_event)
        assert exchange.eof
        assert exchange.head.startswith(f"{method} /resource HTTP/1.1".encode())
        assert upstream.errors == []


def test_response_header_data_preserves_special_and_repeated_fields() -> None:
    """Header conversion retains special fields and filters connection fields."""
    raw = [
        (b"content-type", b"text/plain"),
        (b"date", b"Wed, 23 Dec 2026 10:00:00 GMT"),
        (b"set-cookie", b"a=1"),
        (b"set-cookie", b"b=2"),
        (b"connection", b"close, x-remove"),
        (b"x-remove", b"secret"),
        (b"keep-alive", b"timeout=5"),
        (b"transfer-encoding", b"chunked"),
        (b"content-length", b"12"),
        (b"x-keep", b"yes"),
    ]
    headers, cookies, content_type = _response_header_data(raw)
    assert headers == {"Date": "Wed, 23 Dec 2026 10:00:00 GMT", "x-keep": "yes"}
    assert cookies == ["a=1", "b=2"]
    assert content_type == "text/plain"
    headers, _, _ = _response_header_data(raw, preserve_length=True)
    assert headers["Content-Length"] == "12"


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize("interim_count", [5, 6])
async def test_real_proxy_enforces_interim_response_limit(
    composed: bool, interim_count: int
) -> None:
    """Five interim heads relay a final response; six produce the exact 502."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_head(reader, exchange)
        interim = b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>\r\n\r\n"
        writer.write(
            interim * interim_count
            + _fixed_response(200, headers=b"Content-Length: 2\r\n", body=b"ok")
        )
        await writer.drain()

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(target.port, _request(composed=composed))
        status, _, body = _response_parts(wire)
        if interim_count == 5:
            assert status == 200
            assert b"ok" in body
        else:
            assert status == 502
            assert json.loads(body) == {
                "detail": "admin panel proxy failed: too many interim responses"
            }
        assert upstream.errors == []


@pytest.mark.asyncio
async def test_six_interim_heads_raise_exact_upstream_error() -> None:
    """The response-head parser exposes the stable error after six interims."""
    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 103 Early Hints\r\n\r\n" * 6)
    reader.feed_data(_fixed_response(200, headers=b"Content-Length: 0\r\n"))
    reader.feed_eof()
    with pytest.raises(_UpstreamError) as caught:
        await _read_final_response_head(reader, timeout=1.0)
    assert str(caught.value) == "too many interim responses"


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize(
    ("expect", "message"),
    [
        ("strict-transport", "unsupported Expect header"),
        ("100-continue", "Expect: 100-continue is not supported"),
    ],
)
async def test_expect_rejections_never_connect_upstream(
    composed: bool, expect: str, message: str
) -> None:
    """Unsupported Expect fields return exact 417 details without connecting."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_request(reader, exchange)

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(
                target.port,
                _request(
                    method="POST",
                    headers=(f"Expect: {expect}\r\nContent-Length: 4\r\n".encode()),
                    body=b"data",
                    composed=composed,
                ),
            )
        status, _, body = _response_parts(wire)
        assert status == 417
        assert json.loads(body) == {"detail": message}
        assert upstream.exchanges == []
        assert upstream.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
async def test_valid_chunked_upload_is_reframed_once(composed: bool) -> None:
    """A valid chunked upload reaches upstream with one legal terminal chunk."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_request(reader, exchange)
        writer.write(_fixed_response(200, headers=b"Content-Length: 2\r\n", body=b"ok"))
        await writer.drain()

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(
                target.port,
                _request(
                    method="POST",
                    headers=b"Transfer-Encoding: chunked\r\n",
                    body=(b"3\r\nabc\r\n2\r\nde\r\n0\r\nX-Trailer: yes\r\n\r\n"),
                    composed=composed,
                ),
            )
        assert _response_parts(wire)[0] == 200
        assert len(upstream.exchanges) == 1
        exchange = upstream.exchanges[0]
        await _await(exchange.closed)
        assert exchange.head.startswith(b"POST /resource HTTP/1.1\r\n")
        assert exchange.body == b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"
        assert exchange.body.count(b"0\r\n\r\n") == 1
        assert upstream.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize(
    ("body", "half_close", "detail"),
    [
        (b"3\r\nabc\r\n5\r\nxy", True, "incomplete request body"),
        (b"3\r\nabc\r\nnot-hex\r\n", False, "malformed chunked request body"),
    ],
)
async def test_bad_chunked_upload_never_writes_terminal_chunk(
    composed: bool, body: bytes, half_close: bool, detail: str
) -> None:
    """Truncated and malformed uploads preserve prior frames but no terminator."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_head(reader, exchange)
        await _read_to_eof(reader, exchange)

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(
                target.port,
                _request(
                    method="POST",
                    headers=b"Transfer-Encoding: chunked\r\n",
                    body=body,
                    composed=composed,
                ),
                half_close=half_close,
            )
        status, _, response_body = _response_parts(wire)
        assert status == 400
        assert json.loads(response_body) == {"detail": detail}
        assert len(upstream.exchanges) == 1
        exchange = upstream.exchanges[0]
        await _await(exchange.eof_event)
        assert exchange.body == b"3\r\nabc\r\n"
        assert b"0\r\n\r\n" not in exchange.body
        assert upstream.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
async def test_rejected_chunked_upload_has_exactly_one_drain_owner(
    composed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the active finalizer drains the pending chunk and all trailers."""
    calls: list[tuple[str, int | None, _RecordingReader, Any]] = []
    proxy_original = admin_proxy.drain_rejected_request_body
    native_original = native_app._drain_unread_body

    async def proxy_spy(reader, headers, state, max_body_size):
        recording = _RecordingReader(reader)
        calls.append(("proxy", state.pending_chunk_size, recording, state))
        await proxy_original(recording, headers, state, max_body_size)

    async def native_spy(reader, headers, state, max_body_size):
        recording = _RecordingReader(reader)
        calls.append(("native", state.pending_chunk_size, recording, state))
        await native_original(recording, headers, state, max_body_size)

    monkeypatch.setattr(admin_proxy, "drain_rejected_request_body", proxy_spy)
    monkeypatch.setattr(native_app, "_drain_unread_body", native_spy)

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_head(reader, exchange)
        await _read_to_eof(reader, exchange)

    pending_wire = b"abcde\r\n2\r\nxy\r\n0\r\nX-Trailer: done\r\n\r\n"
    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed, max_bytes=4) as target:
            wire = await _exchange(
                target.port,
                _request(
                    method="POST",
                    headers=b"Transfer-Encoding: chunked\r\n",
                    body=b"5\r\n" + pending_wire,
                    composed=composed,
                ),
            )
        status, _, body = _response_parts(wire)
        assert status == 413
        assert json.loads(body) == {"detail": "request body too large"}
        expected = "native" if composed else "proxy"
        assert [call[0] for call in calls] == [expected]
        _, pending, recording, state = calls[0]
        assert pending == 5
        assert bytes(recording.data) == pending_wire
        assert state.pending_chunk_size is None
        assert upstream.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
async def test_successful_upload_has_no_rejection_drain(
    composed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completely relayed upload invokes neither rejection finalizer."""
    calls: list[str] = []
    proxy_original = admin_proxy.drain_rejected_request_body
    native_original = native_app._drain_unread_body

    async def proxy_spy(*args):
        calls.append("proxy")
        await proxy_original(*args)

    async def native_spy(*args):
        calls.append("native")
        await native_original(*args)

    monkeypatch.setattr(admin_proxy, "drain_rejected_request_body", proxy_spy)
    monkeypatch.setattr(native_app, "_drain_unread_body", native_spy)

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_request(reader, exchange)
        writer.write(_fixed_response(200, headers=b"Content-Length: 0\r\n"))
        await writer.drain()

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            wire = await _exchange(
                target.port,
                _request(
                    method="POST",
                    headers=b"Content-Length: 4\r\n",
                    body=b"data",
                    composed=composed,
                ),
            )
        assert _response_parts(wire)[0] == 200
        assert calls == []
        assert upstream.exchanges[0].body == b"data"
        assert upstream.errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("composed", [False, True])
@pytest.mark.parametrize("disconnect", ["eof", "close", "cancel"])
async def test_stream_disconnect_closes_upstream(
    composed: bool,
    disconnect: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client EOF, closure, or task cancellation releases upstream once."""
    close_calls: list[asyncio.StreamWriter] = []
    close_called = asyncio.Event()
    original_close = admin_proxy._close_writer

    async def close_spy(writer, timeout):
        close_calls.append(writer)
        await original_close(writer, timeout)
        close_called.set()

    monkeypatch.setattr(admin_proxy, "_close_writer", close_spy)

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_head(reader, exchange)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n5\r\nfirst\r\n"
        )
        await writer.drain()
        await _read_to_eof(reader, exchange)

    async with _upstream(handle) as upstream:
        async with _running_proxy(upstream, composed=composed) as target:
            reader, writer = await asyncio.open_connection("127.0.0.1", target.port)
            try:
                writer.write(_request(composed=composed))
                await writer.drain()
                await _read_head(reader)
                first = await asyncio.wait_for(
                    reader.readexactly(len(b"5\r\nfirst\r\n")), timeout=_TIMEOUT
                )
                assert first == b"5\r\nfirst\r\n"
                if disconnect == "eof":
                    writer.write_eof()
                    await writer.drain()
                elif disconnect == "close":
                    await _close_writer(writer)
                else:
                    connections = [
                        task
                        for task in target.app._tasks
                        if task is not asyncio.current_task() and not task.done()
                    ]
                    assert len(connections) == 1
                    connections[0].cancel()
                assert len(upstream.exchanges) == 1
                exchange = upstream.exchanges[0]
                await _await(exchange.eof_event)
                await _await(close_called)
                assert exchange.eof
                assert len(close_calls) == 1
            finally:
                await _close_writer(writer)
        assert upstream.errors == []


@pytest.mark.asyncio
async def test_upstream_owner_close_is_idempotent() -> None:
    """Concurrent and repeated owner cleanup closes the writer only once."""

    class CountingWriter:
        """Minimal writer that counts close calls for the owner guard."""

        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            """Record one requested close."""
            self.close_calls += 1

        async def wait_closed(self) -> None:
            """Complete like an already-closed asyncio writer."""
            await asyncio.sleep(0)

    writer = CountingWriter()
    owner = _UpstreamOwner(writer, timeout=1.0)
    await asyncio.gather(owner.close(), owner.close(), owner.close())
    await owner.close()
    assert writer.close_calls == 1


@dataclass
class _DirectDispatch:
    """Observation from a real-socket direct ``_serve_one`` dispatch."""

    extra_reads: bytes | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


@asynccontextmanager
async def _buffered_direct_server(proxy: GatewayAdminProxyApp, buffered_body: bytes):
    """Dispatch an already-buffered body through the real direct app method."""
    observed = _DirectDispatch()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await _read_head(reader)
            wire_body = await asyncio.wait_for(
                reader.readexactly(len(buffered_body)), timeout=_TIMEOUT
            )
            assert wire_body == buffered_body
            start, fields = _fields(head)
            method, target, _ = start.decode().split(" ", 2)
            path, _, query = target.partition("?")
            recording = _RecordingReader(reader)
            peer = writer.get_extra_info("peername")
            await proxy._serve_one(
                method,
                path,
                path,
                query,
                Headers(fields),
                buffered_body,
                peer,
                writer,
                False,
                recording,
            )
            observed.extra_reads = bytes(recording.data)
        finally:
            await _close_writer(writer)
            observed.done.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], observed
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_buffered_direct_dispatch_replays_once_without_wire_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy buffered direct dispatch sends one body and performs no wire drain."""
    drains: list[str] = []
    original_drain = admin_proxy.drain_rejected_request_body

    async def drain_spy(*args):
        drains.append("called")
        await original_drain(*args)

    monkeypatch.setattr(admin_proxy, "drain_rejected_request_body", drain_spy)

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_request(reader, exchange)
        writer.write(_fixed_response(200, headers=b"Content-Length: 2\r\n", body=b"ok"))
        await writer.drain()

    async with _upstream(handle) as upstream:
        proxy = GatewayAdminProxyApp(
            port_provider=lambda: upstream.port, max_bytes=1024, timeout=1.0
        )
        async with _buffered_direct_server(proxy, b"data") as (port, observed):
            request = _request(
                method="POST", headers=b"Content-Length: 4\r\n", body=b"data"
            )
            wire = await _exchange(port, request)
        assert _response_parts(wire)[0] == 200
        await _await(observed.done)
        assert observed.extra_reads == b""
        assert drains == []
        assert upstream.exchanges[0].body == b"data"
        assert upstream.exchanges[0].wire.count(b"data") == 1
        assert upstream.errors == []


@pytest.mark.asyncio
async def test_buffered_direct_content_length_mismatch_returns_400() -> None:
    """A buffered body that differs from Content-Length is rejected pre-connect."""

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        exchange: _Exchange,
    ) -> None:
        await _read_request(reader, exchange)

    async with _upstream(handle) as upstream:
        proxy = GatewayAdminProxyApp(
            port_provider=lambda: upstream.port, max_bytes=1024, timeout=1.0
        )
        async with _buffered_direct_server(proxy, b"data") as (port, observed):
            request = _request(
                method="POST", headers=b"Content-Length: 3\r\n", body=b"data"
            )
            wire = await _exchange(port, request)
        status, _, body = _response_parts(wire)
        assert status == 400
        assert json.loads(body) == {
            "detail": "buffered body does not match Content-Length"
        }
        await _await(observed.done)
        assert observed.extra_reads == b""
        assert upstream.exchanges == []
        assert upstream.errors == []
