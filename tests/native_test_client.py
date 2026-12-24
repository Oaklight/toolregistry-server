"""Native MCP test clients.

Two transports are provided:

* :func:`create_native_test_client` drives ``NativeMCPServer.handle_message``
  directly.  It is the fast replacement for the official SDK's in-memory
  client and keeps the SDK result models used by existing assertions.
* :func:`native_mcp_http_client` performs a real streamable-HTTP initialize
  handshake against a running native server or gateway.  It is used where a
  test must prove session ownership, headers, or transport lifecycle.

Neither helper needs the official MCP SDK server implementation.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    ListToolsResult,
    ResourceLink,
    TextContent,
    TextResourceContents,
    Tool,
)

from toolregistry_server.adapters.mcp._compat import CompatProxy, make_mcp_error

_PROTOCOL_VERSION = "2025-06-18"


def _text_content(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def _content(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    if kind == "text":
        return _text_content(item.get("text", ""))
    if kind == "image":
        return ImageContent(
            type="image",
            data=item.get("data", ""),
            mimeType=item.get("mimeType", ""),
        )
    if kind == "audio":
        return AudioContent(
            type="audio",
            data=item.get("data", ""),
            mimeType=item.get("mimeType", ""),
        )
    if kind == "resource_link":
        return ResourceLink(
            type="resource_link",
            uri=item.get("uri", ""),
            name=item.get("name", ""),
            mimeType=item.get("mimeType"),
        )
    if kind == "resource":
        resource = item.get("resource") or {}
        if "text" in resource:
            resource = TextResourceContents(
                uri=resource.get("uri", ""),
                text=resource.get("text", ""),
                mimeType=resource.get("mimeType"),
            )
        elif "blob" in resource:
            resource = BlobResourceContents(
                uri=resource.get("uri", ""),
                blob=resource.get("blob", ""),
                mimeType=resource.get("mimeType"),
            )
        return EmbeddedResource(type="resource", resource=resource)
    return item


def _tool(item: dict[str, Any]) -> Any:
    kwargs: dict[str, Any] = {
        "name": item.get("name", ""),
        "description": item.get("description"),
        "inputSchema": item.get("inputSchema", {}),
        "outputSchema": item.get("outputSchema"),
        "title": item.get("title"),
        "annotations": item.get("annotations"),
    }
    return Tool(**{key: value for key, value in kwargs.items() if value is not None})


def _call_result(result: dict[str, Any]) -> CompatProxy:
    return CompatProxy(
        CallToolResult(
            content=[_content(item) for item in result.get("content", [])],
            isError=result.get("isError", False),
            structuredContent=result.get("structuredContent"),
        )
    )


def _raise_protocol_error(response: dict[str, Any]) -> None:
    error = response["error"]
    raise make_mcp_error(error.get("code", -32603), error.get("message", ""))


class _Client:
    """Translate native JSON-RPC responses into SDK-shaped result models."""

    def __init__(
        self,
        server: Any,
        headers: dict[str, str] | None = None,
        *,
        close_server: bool = False,
    ) -> None:
        self._server = server
        self._next_id = 0
        self._session_id = uuid.uuid4().hex
        self._headers = dict(headers or {})
        self._close_server = close_server

    def _request(self) -> Any:
        return SimpleNamespace(
            headers={"mcp-session-id": self._session_id, **self._headers},
            path="/",
            method="POST",
        )

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        self._next_id += 1
        response = await self._server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": method,
                "params": params,
            },
            protocol_version=_PROTOCOL_VERSION,
            session_id=self._session_id,
            request=self._request(),
        )
        if response is None:
            return None
        if "error" in response:
            _raise_protocol_error(response)
        return response.get("result", {})

    async def list_tools(self) -> Any:
        result = await self._call("tools/list", {})
        tools = [_tool(item) for item in result.get("tools", [])]
        kwargs: dict[str, Any] = {"tools": tools}
        for key in ("ttlMs", "cacheScope", "nextCursor"):
            if key in result:
                kwargs[key] = result[key]
        return CompatProxy(ListToolsResult(**kwargs))

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        result = await self._call("tools/call", {"name": name, "arguments": arguments})
        return _call_result(result)

    async def aclose(self) -> None:
        if self._close_server:
            await self._server.aclose()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)


@asynccontextmanager
async def create_native_test_client(
    server: Any,
    headers: dict[str, str] | None = None,
    *,
    credential: str | None = None,
    close_server: bool = False,
):
    """Yield an SDK-shaped client for a native MCP server.

    Args:
        server: A native MCP server with ``handle_message``.
        headers: Extra request headers.
        credential: Convenience bearer token merged into *headers*.
        close_server: Close the server when the context exits.
    """
    if isinstance(headers, str):
        credential = credential or headers
        headers = None
    merged = dict(headers or {})
    if credential is not None:
        merged.setdefault("Authorization", f"Bearer {credential}")
    client = _Client(server, merged, close_server=close_server)
    try:
        yield client
    finally:
        await client.aclose()


class NativeMCPHttpClient:
    """A real streamable-HTTP MCP session against a native server."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        path: str = "/",
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._client = client
        self._path = path
        self._headers = {
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        }
        self._next_id = 0
        self.session_id: str | None = None

    async def __aenter__(self) -> NativeMCPHttpClient:
        response = await self._post(
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "native-test", "version": "1"},
            },
            with_session=False,
        )
        self.session_id = response.headers.get("mcp-session-id")
        if not self.session_id:
            raise AssertionError("initialize returned no Mcp-Session-Id")
        await self._post(
            "notifications/initialized",
            {},
            notification=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.session_id is None:
            return
        with contextlib.suppress(Exception):
            await self._client.delete(
                self._path,
                headers={**self._headers, "Mcp-Session-Id": self.session_id},
            )
        self.session_id = None

    async def _post(
        self,
        method: str,
        params: dict[str, Any],
        *,
        with_session: bool = True,
        notification: bool = False,
    ) -> httpx.Response:
        headers = dict(self._headers)
        if with_session and self.session_id is not None:
            headers["Mcp-Session-Id"] = self.session_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            message["params"] = params
        if not notification:
            self._next_id += 1
            message["id"] = self._next_id
        response = await self._client.post(self._path, json=message, headers=headers)
        if response.status_code >= 400:
            raise AssertionError(
                f"{method} failed: {response.status_code} {response.text}"
            )
        return response

    async def _result(self, method: str, params: dict[str, Any]) -> Any:
        response = await self._post(method, params)
        payload = response.json()
        if "error" in payload:
            _raise_protocol_error(payload)
        return payload.get("result", {})

    async def list_tools(self) -> Any:
        result = await self._result("tools/list", {})
        tools = [_tool(item) for item in result.get("tools", [])]
        kwargs: dict[str, Any] = {"tools": tools}
        for key in ("ttlMs", "cacheScope", "nextCursor"):
            if key in result:
                kwargs[key] = result[key]
        return CompatProxy(ListToolsResult(**kwargs))

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        result = await self._result(
            "tools/call", {"name": name, "arguments": arguments}
        )
        return _call_result(result)


class _NativeRequestResult:
    """A synchronous response helper for native apps used by tests."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status = status
        self.body = body
        self.headers = headers

    def json(self):
        return json.loads(self.body)


def _request(app: Any, path: str, *, method: str = "GET") -> tuple[int, Any]:
    """Serve *app* briefly and make one synchronous HTTP request."""
    import threading
    import time
    import urllib.error
    import urllib.request

    thread = threading.Thread(
        target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
    )
    thread.start()
    try:
        for _ in range(200):
            if getattr(app, "port", None):
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("native app did not start")
        request = urllib.request.Request(
            f"http://127.0.0.1:{app.port}{path}", method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())
    finally:
        app.shutdown()
        thread.join(timeout=5)
