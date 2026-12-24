"""stdio shim that connects one MCP client to a local hub (#145).

A hub is one resident gateway; each MCP client gets its own stdio shim that
proxies to it.  The shim owns the stdio side and keeps the client usable
while the hub is down:

* ``initialize`` is answered locally, and ``tools/list`` returns an empty
  list until a hub answers;
* a tool call made while the hub is unavailable fails once with a clear MCP
  error, and a background reconnect (0.25 s to 5 s backoff) restores service;
* after a reconnect, a changed tool fingerprint notifies the client with
  ``notifications/tools/list_changed``.  The comparison is against the list
  actually served -- empty while the hub was down -- so a hub that returns
  with the same tools it served before an outage is still announced.

The endpoint document is discovery, not proof of life: the shim cannot hold
the hub's lock, so "a document exists but nothing answers on its address" is
treated as "no hub" and the shim starts one through the ``ensure`` path.

The shim needs no official MCP SDK.  The stdio side is the vendored
``mcp_server`` dispatcher; the hub side is the vendored ``mcp`` client, which
reaches the hub over TCP or a Unix socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from .._vendor.structlog import get_logger
from .._vendor_loader import import_vendored_module
from . import local_hub
from .endpoint import DEFAULT_NAME, EndpointError, HubEndpoint, read_live_endpoint

mcp_client = import_vendored_module("mcp", ("jsonrpc", "httpclient", "sse"))
mcp_server = import_vendored_module("mcp_server", ("httpserver", "jsonrpc", "sse"))
MCPError = mcp_server.MCPError

logger = get_logger()

#: Connect + initialize budget for one hub attempt.
DEFAULT_CONNECT_TIMEOUT = 5.0
#: First reconnect delay and the ceiling it doubles towards.
INITIAL_BACKOFF = 0.25
MAX_BACKOFF = 5.0
#: JSON-RPC server-error code used for "hub unavailable".
HUB_ERROR_CODE = -32000
#: Minimum seconds between two spawned hubs from one shim.
SPAWN_COOLDOWN = 60.0
#: Seconds a session cleanup may take before its task is abandoned.
CLEANUP_TIMEOUT = 10.0
#: Seconds one hub read may stay silent before the transport gives up.  A tool
#: call has no overall limit of its own (``CALL_TIMEOUT`` is only a backstop).
READ_TIMEOUT = 300.0
#: Backstop for one hub request, in seconds.
CALL_TIMEOUT = 86400.0
#: Largest hub response the shim buffers.
MAX_RESPONSE_SIZE = 128 * 1024 * 1024

Notifier = Callable[[], Awaitable[None]]


class ShimError(RuntimeError):
    """The shim cannot serve this hub, and a retry will not fix it."""


@dataclass(frozen=True)
class ShimConfig:
    """How the shim finds, authenticates to and (optionally) starts its hub.

    Attributes:
        name: Hub name; keeps hubs apart.
        config_path: Config the shim hands to a hub it starts.
        socket_path: Unix socket the hub listens on, when opting out of TCP.
        connect_timeout: Seconds allowed for one connect + initialize.
        spawn: Whether the shim may start a hub that is not running.
        keys_db: Key store a hub the shim starts must use.  Hub mode
            requires one, so a shim that spawns without it cannot connect.
        key: Bearer key this shim presents to the hub.
        key_file: File holding the key; read once, at startup.
    """

    name: str = DEFAULT_NAME
    config_path: str | None = None
    socket_path: str | None = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    spawn: bool = True
    keys_db: str | None = None
    key: str | None = None
    key_file: str | None = None

    def credential(self) -> str | None:
        """Return the bearer key this shim presents, if one is configured.

        Raises:
            ShimError: When the key file cannot be read, or is empty.
        """
        if self.key:
            return self.key
        if not self.key_file:
            return None
        try:
            secret = Path(self.key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ShimError(f"cannot read the hub key file: {exc}") from exc
        if not secret:
            raise ShimError("the hub key file is empty")
        return secret


def open_hub_client(
    url: str,
    socket_path: str | None = None,
    credential: str | None = None,
) -> Any:
    """Build the (not yet connected) MCP client for a hub.

    Args:
        url: MCP endpoint URL (``http://host:port/mcp`` or a placeholder for
            a Unix socket).
        socket_path: Unix socket to connect through, or ``None`` for TCP.
        credential: Bearer key the hub requires, or ``None`` when the hub is
            not key-scoped.  The key is only ever sent to the hub's address.

    Returns:
        An ``MCPClient``; entering it as an async context manager connects
        and initializes it.
    """
    headers = {"Authorization": f"Bearer {credential}"} if credential else None
    return mcp_client.MCPClient(
        url,
        headers=headers,
        uds=socket_path,
        timeout=CALL_TIMEOUT,
        io_timeout=READ_TIMEOUT,
        max_response_size=MAX_RESPONSE_SIZE,
        client_info=mcp_client.Implementation(
            name="toolregistry-hub-shim", version=__version__
        ),
    )


def endpoint_url(endpoint: HubEndpoint) -> str:
    """Return the MCP endpoint URL for *endpoint*.

    Args:
        endpoint: The hub endpoint document.

    Returns:
        The URL to hand to the streamable-HTTP client.
    """
    path = dict(endpoint.frontends).get("mcp", "/mcp")
    if endpoint.transport == "unix":
        return f"http://localhost{path}"
    return f"{endpoint.url or 'http://127.0.0.1'}{path}"


def _field(item: Any, snake: str, camel: str) -> Any:
    """Read a field from an object or mapping, in either spelling."""
    if isinstance(item, Mapping):
        return item[snake] if snake in item else item.get(camel)
    value = getattr(item, snake, None)
    return value if value is not None else getattr(item, camel, None)


def tool_fingerprint(tools: list[Any]) -> str:
    """Return a stable digest of the tool names, descriptions and schemas."""
    signature = [
        {
            "name": _field(tool, "name", "name"),
            "description": _field(tool, "description", "description"),
            "schema": _field(tool, "input_schema", "inputSchema"),
        }
        for tool in tools
    ]
    payload = json.dumps(signature, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _unavailable(config: ShimConfig, detail: str | None = None) -> Exception:
    message = f"hub {config.name!r} is unavailable"
    if detail:
        message = f"{message}: {detail}"
    return MCPError(HUB_ERROR_CODE, message)


def _describe_exception(exc: BaseException) -> str:
    """Return *exc* and the exceptions nested inside it, in one line."""
    children = getattr(exc, "exceptions", None)
    text = _as_exception_text(exc)
    if not children:
        return text
    detail = "; ".join(_describe_exception(child) for child in children)
    return f"{text}: {detail}" if text else detail


class HubConnection:
    """The shim's side of the hub: discovery, connection and reconnection.

    Args:
        config: Hub discovery and spawn options.
    """

    def __init__(self, config: ShimConfig) -> None:
        self._config = config
        self._credential = config.credential()
        self._session: Any = None
        self._stack: AsyncExitStack | None = None
        self._endpoint: HubEndpoint | None = None
        self._tools: list[Any] = []
        self._fingerprint: str | None = None
        # Fingerprint of the list the client was last served, empty answers
        # included.  Comparing against it (not against the previous
        # connection) is what makes a hub returning with the same tools
        # after an outage announce itself.
        self._served: str | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task | None = None
        self._notify_tasks: set[asyncio.Task] = set()
        self._notifier: Notifier | None = None
        self._last_spawn = float("-inf")

    def set_notifier(self, notifier: Notifier | None) -> None:
        """Register the callback that tells clients the tool list moved."""
        self._notifier = notifier

    @property
    def connected(self) -> bool:
        """Whether a hub session is open right now."""
        return self._session is not None

    @property
    def tools(self) -> list[Any]:
        """The last tool list fetched from the hub."""
        return self._tools

    async def start(self) -> None:
        """Make the first connection attempt and retry in the background.

        Raises:
            ShimError: When the hub speaks another endpoint protocol; that
                cannot be fixed by reconnecting.
        """
        self._closed = False
        await self.ensure(spawn=False)
        if not self.connected:
            self._schedule_reconnect()

    async def close(self) -> None:
        """Close the session and stop reconnecting."""
        self._closed = True
        task = self._reconnect_task
        self._reconnect_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._drop()

    async def ensure(self, *, spawn: bool = True) -> bool:
        """Connect if needed; return whether a hub session is open.

        Args:
            spawn: Whether a missing hub may be started.  Startup uses
                ``False`` so ``initialize`` never waits for a spawn.

        Returns:
            ``True`` when the connection is ready.

        Raises:
            ShimError: On a protocol-major mismatch.
        """
        async with self._lock:
            if self._session is not None:
                if await asyncio.to_thread(self._is_current):
                    return True
                # The hub that served this session is gone or was replaced
                # while the shim was idle; reconnect before the call.
                await self._drop()
            try:
                endpoint = await asyncio.to_thread(self._discover)
            except EndpointError as exc:
                raise ShimError(str(exc)) from exc
            if endpoint is None and spawn:
                await asyncio.to_thread(self._ensure_hub)
                try:
                    endpoint = await asyncio.to_thread(self._discover)
                except EndpointError as exc:
                    raise ShimError(str(exc)) from exc
            if endpoint is None:
                return False
            return await self._connect(endpoint)

    async def list_tools(self) -> list[Any]:
        """Return the hub's tools, or an empty list while it is down."""
        if not await self.ensure():
            self._served = tool_fingerprint([])
            return []
        session = self._session
        try:
            tools = await asyncio.wait_for(
                session.list_tools(), self._config.connect_timeout
            )
        except Exception as exc:
            logger.warning(f"hub tools/list failed: {_describe_exception(exc)}")
            await self._drop_if_current(session)
            self._schedule_reconnect()
            self._served = tool_fingerprint([])
            return []
        self._update_tools(list(tools))
        self._served = self._fingerprint
        return self._tools

    async def call_tool(self, name: str, arguments: Mapping[str, Any] | None) -> Any:
        """Call one tool on the hub.

        Args:
            name: Tool name.
            arguments: Tool arguments.

        Returns:
            The hub's ``CallToolResult``.

        Raises:
            MCPError: Carrying :data:`HUB_ERROR_CODE` when the hub cannot
                serve this call.  The stdio side turns it into an ``isError``
                tool result with the message; the next request may succeed
                once the background reconnect finishes.
        """
        if not await self.ensure():
            self._schedule_reconnect()
            raise _unavailable(self._config)
        session = self._session
        try:
            return await self._call(session, name, dict(arguments or {}))
        except mcp_client.MCPJSONRPCError as exc:
            # The hub answered; the session is healthy.  Hand the hub's own
            # error to the client instead of tearing down a session that
            # other in-flight calls share.
            logger.warning(f"hub call {name!r} refused: {_describe_exception(exc)}")
            raise MCPError(exc.code, str(exc)) from exc
        except mcp_client.MCPHTTPError as exc:
            if isinstance(exc, mcp_client.MCPSessionExpired):
                await self._drop_if_current(session)
                self._schedule_reconnect()
                raise _unavailable(self._config, str(exc)) from exc
            logger.warning(f"hub call {name!r} refused: {_describe_exception(exc)}")
            raise MCPError(HUB_ERROR_CODE, f"hub refused the call: {exc}") from exc
        except Exception as exc:
            logger.warning(f"hub call {name!r} failed: {_describe_exception(exc)}")
            await self._drop_if_current(session)
            self._schedule_reconnect()
            raise _unavailable(self._config, str(exc)) from exc

    async def _drop_if_current(self, session: Any) -> None:
        """Drop *session* unless a reconnect already replaced it."""
        async with self._lock:
            if self._session is session:
                await self._drop()

    @staticmethod
    async def _call(session: Any, name: str, arguments: dict[str, Any]) -> Any:
        """Run one call on *session*.

        The hub transport is one HTTP request per call, so a hub that dies
        mid-call fails that request at once; no extra liveness signal is
        needed.
        """
        return await session.call_tool(name, arguments)

    def _is_current(self) -> bool:
        """Return whether the connected hub is still the one the document names."""
        try:
            endpoint = read_live_endpoint(self._config.name)
        except EndpointError:
            return False
        connected = self._endpoint
        if endpoint is None or connected is None:
            return False
        return _endpoint_key(endpoint) == _endpoint_key(connected)

    def _discover(self) -> HubEndpoint | None:
        """Return a live, answerable endpoint, or ``None`` for "no hub"."""
        try:
            endpoint = read_live_endpoint(self._config.name)
        except EndpointError as exc:
            # A malformed or unsafe document is not proof of a hub either.
            logger.warning(f"ignoring the hub endpoint: {exc}")
            return None
        if endpoint is None:
            return None
        if not local_hub._endpoint_accepts(endpoint):
            # A document with nothing answering on its address is stale; a
            # stale document must not block a start with a protocol refusal.
            return None
        endpoint.check_protocol()
        return endpoint

    def _ensure_hub(self) -> None:
        """Start a hub through ``local-hub ensure``, at most once a minute."""
        if not self._config.spawn:
            return
        if self._config.config_path is None:
            # A hub needs a config file to build its tool registry; without
            # one the shim can only wait for an operator-started hub.
            return
        now = time.monotonic()
        if now - self._last_spawn < SPAWN_COOLDOWN:
            return
        self._last_spawn = now
        argv = ["local-hub", "run", "--name", self._config.name]
        if self._config.config_path is not None:
            argv += ["--config", self._config.config_path]
        if self._config.socket_path is not None:
            argv += ["--socket", self._config.socket_path]
        options: dict[str, Any] = {
            "config_path": self._config.config_path,
            "socket_path": self._config.socket_path,
        }
        if self._config.keys_db is not None:
            argv += ["--keys-db", self._config.keys_db]
            options["keys_db"] = self._config.keys_db
        # stdout is the MCP channel; quiet keeps the endpoint JSON off it.
        local_hub.ensure_hub(
            None,
            options,
            name=self._config.name,
            timeout=local_hub.DEFAULT_ENSURE_TIMEOUT,
            argv=argv,
            quiet=True,
        )

    async def _connect(self, endpoint: HubEndpoint) -> bool:
        """Open and initialize one hub session, bounded by the timeout."""
        try:
            stack, session, tools = await asyncio.wait_for(
                self._open(endpoint), self._config.connect_timeout
            )
        except Exception as exc:
            logger.warning(f"hub connect failed: {_describe_exception(exc)}")
            return False
        self._stack = stack
        self._session = session
        self._endpoint = endpoint
        self._update_tools(tools)
        if (
            self._served is not None
            and self._served != self._fingerprint
            and self._notifier is not None
        ):
            # The client's served list is now the new one; an unchanged
            # reconnect must stay quiet until the client lists again.
            self._served = self._fingerprint
            self._schedule_notify()
        return True

    async def _open(
        self, endpoint: HubEndpoint
    ) -> tuple[AsyncExitStack, Any, list[Any]]:
        socket = endpoint.socket if endpoint.transport == "unix" else None
        stack = AsyncExitStack()
        try:
            session = await stack.enter_async_context(
                open_hub_client(endpoint_url(endpoint), socket, self._credential)
            )
            tools = list(await session.list_tools())
        except BaseException:
            await stack.aclose()
            raise
        return stack, session, tools

    def _update_tools(self, tools: list[Any]) -> None:
        self._tools = tools
        self._fingerprint = tool_fingerprint(tools)

    async def _drop(self) -> None:
        stack, self._stack = self._stack, None
        self._session = None
        self._endpoint = None
        if stack is None:
            return
        # Closing is bounded: an unresponsive hub must not stall a reconnect.
        try:
            await asyncio.wait_for(stack.aclose(), CLEANUP_TIMEOUT)
        except Exception as exc:
            logger.warning(
                f"closing the hub session failed: {_describe_exception(exc)}"
            )

    def _schedule_reconnect(self) -> None:
        if self._closed:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reconnect_task = loop.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        delay = INITIAL_BACKOFF
        while not self._closed:
            try:
                if await self.ensure():
                    return
            except ShimError as exc:
                logger.warning(f"hub reconnect refused: {exc}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_BACKOFF)

    def _schedule_notify(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - always called from a loop
            return
        task = loop.create_task(self._notify())
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _notify(self) -> None:
        if self._notifier is not None:
            await self._notifier()


def _as_exception_text(exc: BaseException) -> str:
    return str(exc) or exc.__class__.__name__


def _endpoint_key(endpoint: HubEndpoint) -> tuple[Any, ...]:
    """Identify one running hub: a restarted hub never shares this key."""
    return (
        endpoint.pid,
        endpoint.started_at,
        endpoint.transport,
        endpoint.host,
        endpoint.port,
        endpoint.socket,
    )


def _tool_wire(tool: Any) -> dict[str, Any]:
    """Return one hub tool as an MCP wire mapping."""
    if isinstance(tool, Mapping):
        return dict(tool)
    return dict(tool.to_dict())


class ShimServer(mcp_server.MCPServer):
    """The stdio-side MCP dispatcher: it advertises ``tools.listChanged``."""

    def _capabilities(self, *, modern: bool) -> dict[str, Any]:
        capabilities = super()._capabilities(modern=modern)
        capabilities.setdefault("tools", {})["listChanged"] = True
        return capabilities

    async def notify_tools_changed(self) -> None:
        """Tell every connected client the tool list moved."""
        notification = {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
        }
        for session_id, session in list(self._sessions.items()):
            try:
                await self.notify_session(session_id, notification, owner=session.owner)
            except Exception as exc:
                logger.warning(f"tools/list_changed failed: {_as_exception_text(exc)}")


def build_server(connection: HubConnection) -> ShimServer:
    """Build the stdio-side MCP server that proxies to the hub.

    The server also becomes the connection's notifier, so a changed tool
    fingerprint after a reconnect reaches the client.
    """

    async def list_tools(_context: Any, _params: Mapping[str, Any]) -> dict[str, Any]:
        return {"tools": [_tool_wire(tool) for tool in await connection.list_tools()]}

    async def call_tool(
        _context: Any, name: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        try:
            result = await connection.call_tool(name, arguments)
        except Exception as exc:
            # A failed call is an ``isError`` tool result carrying the
            # message, not a protocol error: the client's model can read it.
            return {
                "content": [{"type": "text", "text": _as_exception_text(exc)}],
                "isError": True,
            }
        return dict(result.to_dict())

    server = ShimServer(
        "toolregistry-hub-shim",
        version=__version__,
        instructions=(
            "Tools are served by a local ToolRegistry hub; the shim keeps "
            "this connection alive while the hub restarts."
        ),
        list_tools=list_tools,
        call_tool=call_tool,
    )
    connection.set_notifier(server.notify_tools_changed)
    return server


async def _serve_stdio(server: ShimServer) -> None:
    """Serve *server* over newline-delimited JSON-RPC on stdin and stdout."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(transport, protocol, None, loop)
    await mcp_server.StdioServer(server).serve(reader, writer)


async def run_shim(config: ShimConfig) -> int:
    """Serve one MCP client over stdio, proxying to the configured hub.

    Args:
        config: Hub discovery and spawn options.

    Returns:
        ``0`` when the client closes the connection.

    Raises:
        ShimError: On a protocol-major mismatch, before serving.
    """
    local_hub._require_posix("hub-shim")
    connection = HubConnection(config)
    server = build_server(connection)
    try:
        await connection.start()
        await _serve_stdio(server)
    finally:
        await connection.close()
        await server.aclose()
    return 0


def run_stdio(config: ShimConfig) -> int:
    """Run the shim to completion in a fresh event loop."""
    return asyncio.run(run_shim(config))


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT",
    "HubConnection",
    "ShimConfig",
    "ShimError",
    "ShimServer",
    "build_server",
    "endpoint_url",
    "open_hub_client",
    "run_shim",
    "run_stdio",
    "tool_fingerprint",
]
