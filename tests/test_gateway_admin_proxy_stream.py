"""The gateway admin proxy streams both directions.

The proxy sits between the gateway's ASGI application and the core admin
panel on loopback.  Buffering a request or a response there makes the
gateway's memory follow an upload or a state export.  These tests use a fake
panel that synchronises with the proxy: a buffered proxy deadlocks because
the panel never sees the first chunk in time.
"""

from __future__ import annotations

import asyncio
from typing import Any

from toolregistry_server.gateway.admin import _forward, _proxy_request


def _scope(
    method: str = "POST",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> dict[str, Any]:
    """Build the slice of an ASGI scope the proxy reads."""
    return {
        "type": "http",
        "method": method,
        "path": "/admin/api/state",
        "raw_path": b"/admin/api/state",
        "query_string": b"",
        "scheme": "https",
        "client": ("198.51.100.7", 443),
        "headers": headers or [(b"host", b"panel.example")],
    }


def _send_capture() -> tuple[list[dict[str, Any]], Any]:
    """Return a list and an ASGI ``send`` that fills it."""
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    return messages, send


def _status(messages: list[dict[str, Any]]) -> int:
    """Return the response status the proxy sent."""
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


def _headers(messages: list[dict[str, Any]]) -> list[tuple[bytes, bytes]]:
    """Return the response headers the proxy sent."""
    return list(
        next(m["headers"] for m in messages if m["type"] == "http.response.start")
    )


def _body(messages: list[dict[str, Any]]) -> bytes:
    """Join the response body messages the proxy sent."""
    return b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )


async def _serve_panel(handler: Any) -> tuple[asyncio.base_events.Server, int]:
    """Start *handler* on an ephemeral loopback port."""
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    sockets = server.sockets or []
    return server, sockets[0].getsockname()[1]


async def _stop_panel(server: asyncio.base_events.Server) -> None:
    """Close a fake panel listener."""
    server.close()
    await server.wait_closed()


class TestStreamedUpload:
    async def test_the_first_chunk_reaches_the_panel_before_the_last_arrives(self):
        first = b"a" * 4096
        second = b"b" * 4096
        seen = bytearray()
        first_received = asyncio.Event()

        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readuntil(b"\r\n\r\n")
            seen.extend(await reader.readexactly(len(first)))
            first_received.set()
            seen.extend(await reader.readexactly(len(second)))
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        step = 0

        async def receive() -> dict[str, Any]:
            nonlocal step
            if step == 0:
                step = 1
                return {"type": "http.request", "body": first, "more_body": True}
            # A buffering proxy asks for the second chunk before writing the
            # first, so this wait would time out and the test would fail.
            await asyncio.wait_for(first_received.wait(), timeout=2)
            step = 2
            return {"type": "http.request", "body": second, "more_body": False}

        messages, send = _send_capture()
        scope = _scope(
            headers=[
                (b"host", b"panel.example"),
                (b"content-length", str(len(first) + len(second)).encode()),
                (b"content-type", b"application/octet-stream"),
            ]
        )
        try:
            await _proxy_request(port, scope, receive, send)
        finally:
            await _stop_panel(server)

        assert bytes(seen) == first + second
        assert _status(messages) == 200
        assert _body(messages) == b"ok"

    async def test_a_chunked_upload_is_framed_for_the_panel(self):
        chunks = [b"one", b"two", b"three"]
        seen = bytearray()

        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readuntil(b"\r\n\r\n")
            while True:
                size_line = await reader.readline()
                size = int(size_line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    await reader.readline()
                    break
                seen.extend(await reader.readexactly(size))
                await reader.readexactly(2)
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        messages = list(chunks)

        async def receive() -> dict[str, Any]:
            if messages:
                return {
                    "type": "http.request",
                    "body": messages.pop(0),
                    "more_body": bool(messages),
                }
            return {"type": "http.disconnect"}

        sent, send = _send_capture()
        try:
            await _proxy_request(port, _scope(headers=[]), receive, send)
        finally:
            await _stop_panel(server)

        assert bytes(seen) == b"".join(chunks)
        assert _status(sent) == 200


class TestStreamedDownload:
    async def test_a_chunk_reaches_the_client_before_the_panel_finishes(self):
        first = b"first chunk"
        second = b"second chunk"
        client_saw_first = asyncio.Event()

        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"transfer-encoding: chunked\r\n"
                b"content-type: application/octet-stream\r\n\r\n"
            )
            writer.write(f"{len(first):X}\r\n".encode() + first + b"\r\n")
            await writer.drain()
            # A buffering proxy would not deliver the first chunk until this
            # event fires, so the wait would time out.
            await asyncio.wait_for(client_saw_first.wait(), timeout=2)
            writer.write(f"{len(second):X}\r\n".encode() + second + b"\r\n")
            writer.write(b"0\r\n\r\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        messages: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)
            if message["type"] == "http.response.body" and message.get("body"):
                client_saw_first.set()

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        try:
            await _proxy_request(port, _scope(method="GET", headers=[]), receive, send)
        finally:
            await _stop_panel(server)

        assert _status(messages) == 200
        assert _body(messages) == first + second
        content_type = dict(_headers(messages)).get(b"content-type")
        assert content_type == b"application/octet-stream"

    async def test_a_declared_length_is_preserved(self):
        body = b'{"ok": true}'

        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"content-type: application/json\r\n"
                + f"content-length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        messages, send = _send_capture()

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        try:
            await _proxy_request(port, _scope(method="GET", headers=[]), receive, send)
        finally:
            await _stop_panel(server)

        headers = dict(_headers(messages))
        assert _status(messages) == 200
        assert _body(messages) == body
        assert headers[b"content-length"] == str(len(body)).encode()


class TestOneShotBody:
    async def test_a_panel_that_closes_before_responding_is_a_clear_502(self):
        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readuntil(b"\r\n\r\n")
            assert await reader.readexactly(4) == b"body"
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        messages, send = _send_capture()

        consumed: list[bytes] = []

        async def receive() -> dict[str, Any]:
            consumed.append(b"body")
            return {"type": "http.request", "body": b"body", "more_body": False}

        try:
            await _proxy_request(
                port,
                _scope(headers=[(b"content-length", b"4")]),
                receive,
                send,
            )
        finally:
            await _stop_panel(server)

        assert _status(messages) == 502
        assert b"proxy failed" in _body(messages)
        # The body was consumed once, and no retry replayed it.
        assert consumed == [b"body"]


class TestBufferedCompatibility:
    async def test_a_small_json_exchange_is_unchanged(self):
        body = b'{"ok": true}'

        async def panel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            head = await reader.readuntil(b"\r\n\r\n")
            assert b"content-length: 4" in head
            assert await reader.readexactly(4) == b"ping"
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"content-type: application/json\r\n"
                + f"content-length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server, port = await _serve_panel(panel)
        try:
            status, headers, response = await _forward(
                port, _scope(headers=[]), b"ping"
            )
        finally:
            await _stop_panel(server)

        assert status == 200
        assert dict(headers)[b"content-type"] == b"application/json"
        assert response == body
