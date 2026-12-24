"""Native MCP test clients.

Two transports are provided:

* :func:`create_native_test_client` drives ``NativeMCPServer.handle_message``
  directly.  It is the fast replacement for the official SDK's in-memory
  client and returns light result models with the same attribute names the SDK used.
* :func:`native_mcp_http_client` performs a real streamable-HTTP initialize
  handshake against a running native server or gateway.  It is used where a
  test must prove session ownership, headers, or transport lifecycle.

Neither helper needs the official MCP SDK; the SDK is exercised only by
``tests/interop/test_sdk_interop.py``.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx

from toolregistry_server.adapters.mcp.native_server import MCPError

_PROTOCOL_VERSION = "2025-06-18"


_MISSING = object()


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def _camel_to_snake(name: str) -> str:
    import re

    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()


class _Model:
    """A wire mapping with attribute access.

    Keys keep the spec's camelCase spelling.  An attribute is looked up under
    the requested name first, then under the opposite snake_case/camelCase
    spelling.  A field the wire omitted reads as ``None``, like an unset
    optional field on a typed model.
    """

    def __init__(self, **wire: Any) -> None:
        object.__setattr__(self, "_wire", wire)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        wire = object.__getattribute__(self, "_wire")
        if name in wire:
            return wire[name]
        alt = _snake_to_camel(name) if "_" in name else _camel_to_snake(name)
        if alt in wire:
            return wire[alt]
        return None

    def model_dump(self, by_alias: bool = True, exclude_none: bool = True) -> Any:
        """Return the wire mapping (the only spelling this model keeps)."""

        def dump(value: Any) -> Any:
            if isinstance(value, _Model):
                return value.model_dump()
            if isinstance(value, list):
                return [dump(item) for item in value]
            if isinstance(value, dict):
                return {k: dump(v) for k, v in value.items()}
            return value

        return {
            key: dump(value)
            for key, value in self._wire.items()
            if value is not None or not exclude_none
        }

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Model):
            return self.model_dump() == other.model_dump()
        return NotImplemented

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._wire!r})"


class TextContent(_Model):
    """A ``text`` content block."""


class ImageContent(_Model):
    """An ``image`` content block."""


class AudioContent(_Model):
    """An ``audio`` content block."""


class ResourceLink(_Model):
    """A ``resource_link`` content block."""


class EmbeddedResource(_Model):
    """A ``resource`` content block."""


class ResourceContents(_Model):
    """The ``resource`` payload of an embedded resource."""


class ToolAnnotations(_Model):
    """Tool behaviour hints."""


class Tool(_Model):
    """A tool definition from ``tools/list``."""


class CallToolResult(_Model):
    """A ``tools/call`` result."""


class ListToolsResult(_Model):
    """A ``tools/list`` result."""


_CONTENT_TYPES = {
    "text": TextContent,
    "image": ImageContent,
    "audio": AudioContent,
    "resource_link": ResourceLink,
}


def _content(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    if kind == "resource":
        wire = dict(item)
        wire["resource"] = ResourceContents(**(item.get("resource") or {}))
        return EmbeddedResource(**wire)
    model = _CONTENT_TYPES.get(kind)
    return model(**item) if model is not None else item


def _tool(item: dict[str, Any]) -> Any:
    wire = dict(item)
    if isinstance(wire.get("annotations"), dict):
        wire["annotations"] = ToolAnnotations(**wire["annotations"])
    return Tool(**wire)


class CompatProxy:
    """Resolve snake_case and camelCase attribute access on a wrapped object."""

    __slots__ = ("_obj",)

    def __init__(self, obj: Any) -> None:
        object.__setattr__(self, "_obj", obj)

    def __getattr__(self, name: str) -> Any:
        obj = object.__getattribute__(self, "_obj")
        val = getattr(obj, name, _MISSING)
        if val is not _MISSING:
            return val
        alt = _snake_to_camel(name) if "_" in name else _camel_to_snake(name)
        val = getattr(obj, alt, _MISSING)
        if val is not _MISSING:
            return val
        raise AttributeError(
            f"{type(obj).__name__!r} has no attribute {name!r} or {alt!r}"
        )

    def __repr__(self) -> str:
        return f"CompatProxy({object.__getattribute__(self, '_obj')!r})"

    def __iter__(self):
        return iter(object.__getattribute__(self, "_obj"))

    def __len__(self):
        return len(object.__getattribute__(self, "_obj"))

    def __getitem__(self, key: Any) -> Any:
        return object.__getattribute__(self, "_obj")[key]

    def __eq__(self, other):
        return object.__getattribute__(self, "_obj") == other

    def __bool__(self):
        return bool(object.__getattribute__(self, "_obj"))


def get_field(obj: Any, snake_name: str, camel_name: str, default: Any = None) -> Any:
    """Read a field that may be spelled snake_case or camelCase."""
    val = getattr(obj, snake_name, _MISSING)
    if val is not _MISSING:
        return val
    return getattr(obj, camel_name, default)


#: The native protocol error, raised for JSON-RPC error responses.
McpErrorClass = MCPError


def make_mcp_error(code: int, message: str) -> Exception:
    """Create the protocol error a JSON-RPC error response becomes."""
    return MCPError(code, message)


def _call_result(result: dict[str, Any]) -> CompatProxy:
    wire = dict(result)
    wire["content"] = [_content(item) for item in result.get("content", [])]
    wire.setdefault("isError", False)
    return CompatProxy(CallToolResult(**wire))


def _raise_protocol_error(response: dict[str, Any]) -> None:
    error = response["error"]
    raise make_mcp_error(error.get("code", -32603), error.get("message", ""))


class _Client:
    """Translate native JSON-RPC responses into light result models."""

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
    """Yield a client for a native MCP server.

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
