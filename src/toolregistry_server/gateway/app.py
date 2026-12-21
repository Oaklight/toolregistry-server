"""One ASGI process serving OpenAPI, MCP streamable-HTTP, MCP SSE and admin.

The gateway mounts four frontends on distinct, configurable paths.  Each
request is matched against the current frontend paths, and the frontend's
enable flag is read at that moment.  A disabled frontend returns ``404``
before its ASGI application runs, so it cannot reach the registry or execute
a tool.  Updating a flag takes effect on the next request; the MCP session
manager is not rebuilt.

The ``admin`` frontend is the core admin panel, hosted on a loopback
ephemeral port and reverse-proxied under the frontend path.  It is disabled
by default and requires an operator token (``--admin-token`` or
``--admin-token-file``); the gateway bearer tokens do not open it.

The MCP streamable-HTTP transport owns one session manager.  It is created
when the ASGI lifespan starts and closed when the lifespan exits (or when
:meth:`GatewayAdapter.shutdown` runs after an interrupted serve call).

Example:
    ```python
    from toolregistry_server import App

    app = App()
    gateway = app.create_gateway(config_path="tools.yaml")
    gateway.update_frontend("sse", enabled=False)
    gateway.run(host="127.0.0.1", port=8000)
    ```
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import threading
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from .._vendor.httpserver import DEFAULT_MAX_BODY_SIZE
from .._vendor.structlog import get_logger
from ..adapters import Adapter
from ..adapters.openapi.adapter import DEFAULT_MAX_SSE_SUBSCRIBERS
from ..auth import load_tokens, verify_token
from ..identity import ServerIdentity
from ..isolation import (
    DEFAULT_CLIENT_CONCURRENCY,
    DEFAULT_CONCURRENCY_TIMEOUT,
    ClientLimiter,
    configure_execution_log,
    identity_header,
    principal_key,
)
from ..oauth.redirect import OAUTH2_REDIRECT_PATH, oauth2_redirect_html
from ..regex_guard import DEFAULT_REGEX_BUDGET, DEFAULT_REGEX_TIMEOUT
from .admin import GatewayAdminHost, GatewayAdminProxyASGI
from .frontends import (
    DEFAULT_ENABLED,
    DEFAULT_PATHS,
    FRONTEND_NAMES,
    TRANSPORTS,
    Frontend,
    FrontendRegistry,
    normalize_path,
)
from .persistence import load_frontend_settings, persist_frontend_settings
from .unix import prepare_unix_socket

logger = get_logger()

#: Seconds between checks that a provider's tunnel child is still running.
_CONNECTIVITY_POLL_INTERVAL = 0.25


class _SigtermAbsorber:
    """Absorb uvicorn's SIGTERM re-raise so exposure cleanup runs.

    uvicorn restores the previous handler and re-raises a captured signal at
    the end of ``serve()``.  With the default handler the process would die
    before the gateway stops its connectivity exposure and releases leases.
    """

    def __init__(self) -> None:
        self.requested = False
        self._server: Any = None
        self._previous: Any = None

    @classmethod
    def install(cls, enabled: bool) -> _SigtermAbsorber | None:
        """Install the absorber when *enabled* and on the main thread."""
        if not enabled or threading.current_thread() is not threading.main_thread():
            return None
        absorber = cls()
        absorber._previous = signal.signal(signal.SIGTERM, absorber)
        return absorber

    def __call__(self, signum: int, frame: Any) -> None:
        """Remember the request and stop the server if it is attached."""
        self.requested = True
        if self._server is not None:
            self._server.should_exit = True

    def attach(self, server: Any) -> None:
        """Remember *server* and apply a signal that arrived earlier."""
        self._server = server
        if self.requested:
            server.should_exit = True

    def restore(self) -> None:
        """Restore the handler that was installed before this one."""
        if self._previous is not None:
            signal.signal(signal.SIGTERM, self._previous)
            self._previous = None


def _instrumented_server(
    uvicorn_module: Any,
    config: Any,
    *,
    chmod_path: str | None = None,
    on_started: Callable[[Any, tuple[str, int] | None], None] | None = None,
) -> Any:
    """Build a uvicorn server with the post-bind hooks a local hub needs.

    uvicorn chmods a Unix socket to ``0o666`` in ``Server.startup`` after the
    listener exists, which overrides the process umask; *chmod_path* tightens
    it to ``0o600`` before ``startup()`` returns.  The parent directory is
    created ``0700``, so no other user can reach the socket during that
    window either.

    *on_started* receives the server and, for a TCP listener, the bound
    ``(host, port)``.  A hub uses it to publish an endpoint document with the
    port of a ``port=0`` bind, once the listener is actually ready.

    Args:
        uvicorn_module: The imported ``uvicorn`` module.
        config: A ``uvicorn.Config`` bound to the gateway ASGI app.
        chmod_path: Unix socket to tighten to ``0o600`` after the bind.
        on_started: Callback invoked after a successful startup.

    Returns:
        A ``uvicorn.Server`` instance that runs the hooks on startup.
    """

    class _InstrumentedServer(uvicorn_module.Server):
        async def startup(self, sockets: list[Any] | None = None) -> None:
            await super().startup(sockets=sockets)
            if self.should_exit:
                return
            if chmod_path is not None:
                os.chmod(chmod_path, 0o600)
            if on_started is not None:
                on_started(self, _bound_tcp_address(self))

    return _InstrumentedServer(config)


def _bound_tcp_address(server: Any) -> tuple[str, int] | None:
    """Return the bound ``(host, port)`` of a uvicorn server, if TCP."""
    for listener in getattr(server, "servers", None) or ():
        for sock in getattr(listener, "sockets", None) or ():
            address = sock.getsockname()
            if isinstance(address, tuple) and len(address) >= 2:
                return str(address[0]), int(address[1])
    return None


if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

    from ..route_table import RouteTable


def _positive_int(text: str) -> int:
    """Parse a byte count that must be greater than zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not a positive integer.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of bytes")
    return value


def _port_number(text: str) -> int:
    """Parse a TCP port number.

    Args:
        text: Command-line value.

    Returns:
        The port number between 1 and 65535.

    Raises:
        argparse.ArgumentTypeError: If the value is not a valid port.
    """
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r}") from exc
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 1 and 65535: {text!r}")
    return value


def _non_negative_int(text: str) -> int:
    """Parse an integer that may be zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not an integer >= 0.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _non_negative_float(text: str) -> float:
    """Parse a finite, non-negative number of seconds.

    Args:
        text: Command-line value.

    Returns:
        The parsed float.  ``0`` disables the bound.

    Raises:
        argparse.ArgumentTypeError: If the value is negative or not finite.
    """
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number of seconds")
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _positive_count(text: str) -> int:
    """Parse an integer that must be at least one.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not an integer >= 1.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _positive_seconds(text: str) -> float:
    """Parse a finite number of seconds that must be greater than zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed float.

    Raises:
        argparse.ArgumentTypeError: If the value is not finite and positive.
    """
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number of seconds")
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def resolve_frontends(
    stored: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
) -> list[Frontend]:
    """Merge stored frontend settings with explicit CLI overrides.

    Args:
        stored: Settings read by :func:`load_frontend_settings`.
        overrides: Keyword arguments that may contain ``<name>_path`` and
            ``<name>_enabled`` for each frontend.  ``None`` means "no
            override".

    Returns:
        One resolved :class:`Frontend` per name, in stable order.

    Raises:
        ValueError: If a path or enable override is invalid.
    """
    records: list[Frontend] = []
    for name in FRONTEND_NAMES:
        entry = stored.get(name, {})
        path_override = overrides.get(f"{name}_path")
        enabled_override = overrides.get(f"{name}_enabled")

        path = (
            path_override
            if path_override is not None
            else entry.get("path", DEFAULT_PATHS[name])
        )
        if enabled_override is None:
            enabled = entry.get("enabled", DEFAULT_ENABLED[name])
        else:
            if not isinstance(enabled_override, bool):
                raise ValueError(
                    f"{name} enable override must be a boolean, "
                    f"got {type(enabled_override).__name__}"
                )
            enabled = enabled_override

        records.append(
            Frontend(
                name=name,
                path=normalize_path(path),
                enabled=bool(enabled),
                transport=TRANSPORTS[name],
            )
        )
    return records


def _resolve_admin_token(
    admin_token: str | None, admin_token_file: str | None
) -> str | None:
    """Resolve the operator token from an inline value or a file.

    Args:
        admin_token: Inline token, or ``None``.
        admin_token_file: Path to a token file, or ``None``.

    Returns:
        The token with surrounding whitespace removed, or ``None``.

    Raises:
        ValueError: If both sources are given or the file is empty.
    """
    if admin_token is not None and admin_token_file is not None:
        raise ValueError("pass either admin_token or admin_token_file, not both")
    if admin_token_file is not None:
        from pathlib import Path

        try:
            text = Path(admin_token_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"could not read the admin token file: {exc}") from exc
        admin_token = text.strip()
        if not admin_token:
            raise ValueError(f"the admin token file is empty: {admin_token_file!r}")
    if admin_token is not None and not admin_token.strip():
        raise ValueError("the admin token must not be empty")
    return admin_token.strip() if admin_token is not None else None


def _sub_scope(scope: Scope, prefix: str) -> Scope:
    """Return a copy of *scope* with *prefix* removed from the path.

    The mounted application sees the path below its mount point, the same
    way Starlette's ``Mount`` rewrites the scope.  ``root_path`` keeps the
    prefix so generated URLs still point at the public path.

    Args:
        scope: Incoming ASGI scope.
        prefix: Matched frontend path.

    Returns:
        A new scope mapping.
    """
    rewritten = dict(scope)
    path = scope.get("path", "")
    rewritten["path"] = path[len(prefix) :] or "/"
    raw_path = scope.get("raw_path")
    if raw_path is not None:
        prefix_bytes = prefix.encode("utf-8")
        if raw_path.startswith(prefix_bytes):
            rewritten["raw_path"] = raw_path[len(prefix_bytes) :] or b"/"
        else:
            # A decoded path and its raw form can differ in length (for
            # example a non-ASCII mount path); fall back to the decoded
            # remainder rather than slicing the wrong number of bytes.
            rewritten["raw_path"] = rewritten["path"].encode("utf-8")
    root_path = scope.get("root_path", "")
    rewritten["root_path"] = root_path + prefix
    return rewritten


async def _send_json(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    payload: Any,
    headers: dict[str, str] | None = None,
) -> None:
    """Send a JSON response.

    Args:
        scope: ASGI scope.
        receive: ASGI receive callable.
        send: ASGI send callable.
        status: HTTP status code.
        payload: JSON-serialisable response body.
        headers: Extra response headers.
    """
    from starlette.responses import JSONResponse

    response = JSONResponse(payload, status_code=status, headers=headers)
    await response(scope, receive, send)


async def _send_html(scope: Scope, send: Send, body: str) -> None:
    """Send an HTML response.

    Args:
        scope: ASGI scope.
        send: ASGI send callable.
        body: The HTML document.
    """
    payload = body.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/html; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def _redirect(scope: Scope, send: Send, location: str) -> None:
    """Send a permanent redirect that keeps the query string.

    Args:
        scope: ASGI scope.
        send: ASGI send callable.
        location: Absolute path to redirect to.
    """
    query = scope.get("query_string", b"")
    if query:
        location = location + "?" + query.decode("latin-1")
    await send(
        {
            "type": "http.response.start",
            "status": 308,
            "headers": [
                (b"location", location.encode("latin-1")),
                (b"content-length", b"0"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})


class _BearerAuthASGI:
    """ASGI wrapper that enforces one bearer-token set.

    The same wrapper protects every frontend, which is what makes the
    gateway's auth configuration shared.  When a key resolver is set, the
    credential is resolved through the API key store instead of the static
    token list; the scoped frontends then re-resolve it per request to
    enforce the key's scope.

    Args:
        app: The wrapped ASGI application.
        tokens: Accepted static bearer tokens.
        principal_resolver: API key resolver.  ``None`` keeps the static
            token check.
        challenge: Callable returning the ``WWW-Authenticate`` value.  It is
            evaluated per rejection because the advertised MCP path is
            mutable.
    """

    def __init__(
        self,
        app: Any,
        tokens: tuple[str, ...],
        principal_resolver: Any | None = None,
        challenge: Any | None = None,
    ) -> None:
        self._app = app
        self._tokens = tokens
        self._principal_resolver = principal_resolver
        self._challenge = challenge or (lambda: "Bearer")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        header = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                header = value.decode("latin-1")
                break
        scheme, _, credential = header.partition(" ")
        if scheme.lower() != "bearer" or not credential:
            await _send_json(
                scope,
                receive,
                send,
                401,
                {"detail": "Not authenticated"},
                {"WWW-Authenticate": self._challenge()},
            )
            return
        if self._principal_resolver is not None:
            principal = await asyncio.to_thread(
                self._principal_resolver.resolve, credential
            )
            valid = principal is not None
        else:
            principal = None
            valid = verify_token(credential, self._tokens)
        if not valid:
            await _send_json(
                scope,
                receive,
                send,
                401,
                {"detail": "Invalid authentication token"},
                {"WWW-Authenticate": self._challenge()},
            )
            return
        claimed = identity_header(scope.get("headers") or ())
        if claimed is not None:
            # Identity comes only from the credential.  The shim connects
            # without the hub's lock, so a header a client sends cannot be
            # checked against any local state and is refused outright.
            logger.warning(
                "refused a reserved client header",
                header=claimed,
                client_key=(
                    principal_key(principal)
                    if principal is not None
                    else "static-token"
                ),
                path=scope.get("path", ""),
            )
            await _send_json(
                scope,
                receive,
                send,
                400,
                {
                    "detail": (
                        f"{claimed} is not accepted: identity comes from the "
                        "bearer credential"
                    )
                },
            )
            return
        await self._app(scope, receive, send)


class _McpStreamableASGI:
    """ASGI wrapper around the current streamable-HTTP session manager.

    The manager is created at lifespan startup, so the wrapper looks it up
    per request instead of holding a reference from construction time.

    Args:
        gateway: The owning gateway adapter.
    """

    def __init__(self, gateway: GatewayAdapter) -> None:
        self._gateway = gateway

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        manager = self._gateway._session_manager
        if manager is None:
            await _send_json(
                scope,
                receive,
                send,
                503,
                {"detail": "MCP session manager is not running"},
            )
            return
        await manager.handle_request(scope, receive, send)


class _SseSessionCounter:
    """Count one SSE stream as an open session for its whole lifetime.

    The request stays in flight while the stream is open, so bracketing the
    call with a counter is enough to report a connected-but-quiet client.

    Args:
        app: The SSE ASGI application.
        gateway: The owning gateway adapter.
    """

    def __init__(self, app: Any, gateway: GatewayAdapter) -> None:
        self._app = app
        self._gateway = gateway

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        self._gateway._sse_connections += 1
        try:
            await self._app(scope, receive, send)
        finally:
            self._gateway._sse_connections -= 1


class _GatewayASGI:
    """ASGI application that dispatches requests to gateway frontends.

    Args:
        gateway: The owning gateway adapter.
    """

    def __init__(self, gateway: GatewayAdapter) -> None:
        self._gateway = gateway

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
        elif scope["type"] == "http":
            # An in-flight request counts as activity for the idle clock,
            # even when it runs longer than the idle timeout.
            self._gateway._active_requests += 1
            try:
                await self._http(scope, receive, send)
            finally:
                self._gateway._active_requests -= 1
        else:
            # No websocket frontend is hosted.
            await send({"type": "websocket.close", "code": 1000})

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the gateway startup and shutdown hooks."""
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self._gateway.startup()
                except Exception as exc:
                    logger.error(
                        "Gateway startup failed",
                        exception=str(exc),
                    )
                    await send(
                        {
                            "type": "lifespan.startup.failed",
                            "message": str(exc),
                        }
                    )
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                try:
                    await self._gateway.shutdown()
                except Exception as exc:
                    logger.error(
                        "Gateway shutdown failed",
                        exception=str(exc),
                    )
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Dispatch one HTTP request to its frontend."""
        gateway = self._gateway
        hook = gateway._activity_hook
        if hook is not None:
            hook()
        path = scope.get("path", "")

        if await gateway._serve_metadata(scope, receive, send):
            return

        frontend = gateway._registry.match(path)
        if frontend is None:
            await _send_json(scope, receive, send, 404, {"detail": "Not Found"})
            return
        if not frontend.enabled:
            await _send_json(
                scope,
                receive,
                send,
                404,
                {"detail": f"frontend {frontend.name!r} is disabled"},
            )
            return

        if frontend.name == "admin" and path == frontend.path:
            # The panel shell uses document-relative asset URLs, so the
            # browser must see the trailing slash.
            await _redirect(scope, send, frontend.path + "/")
            return

        if frontend.name == "openapi" and path == frontend.path + OAUTH2_REDIRECT_PATH:
            # The authorization server redirects the browser here without a
            # bearer token, so the page is answered before the frontend's
            # auth wrapper and its app-level dependency (#245).
            await _send_html(scope, send, oauth2_redirect_html())
            return

        app = gateway._frontend_app(frontend.name)
        await app(_sub_scope(scope, frontend.path), receive, send)


class GatewayAdapter(Adapter):
    """Serve the OpenAPI, MCP and admin frontends from one ASGI application.

    Args:
        route_table: The RouteTable shared by every frontend.
        identity: Server identity used for the OpenAPI title and MCP name.
        frontends: Resolved frontend records.
        tokens: Bearer tokens accepted by every frontend.  ``None`` or an
            empty sequence disables authentication.  They stay unscoped
            operator credentials when a key store is configured.
        keys_db: Path to the SQLite API key store.  When set, every frontend
            authenticates scoped client keys from it as well.  Static
            ``tokens`` keep full, unscoped access.  The same store feeds the
            admin panel's Keys page.
        principal_resolver: Pre-built API key resolver.  Takes precedence
            over ``keys_db``; used by embedders and tests.
        client_concurrency: In-flight calls one client may run at once when
            its key sets no ``max_concurrency``.  Must be at least 1.
        concurrency_timeout: Seconds a call waits for its client's slot
            before it is refused.  Must be greater than zero.
        allow_operator_token: Accept static ``--tokens`` credentials on MCP
            when a key store is configured.  Without it, a key-scoped MCP
            endpoint refuses them: every client holding the same operator
            token would be one principal.  OpenAPI and admin are unaffected.
        execution_log: Record tool calls in the registry execution log.
            ``None`` enables it when a key store is configured, ``True``
            forces it on and ``False`` leaves it off.  The server calls route
            handlers directly, so core writes nothing without this switch.
        backend: ``"fastapi"`` (ASGI) or ``"httpserver"``.  The httpserver
            backend can serve only the openapi frontend.
        config_path: Configuration file used to persist frontend settings.
        write_config: Whether :meth:`update_frontend` may write the config
            file.
        server_url: Public URL of the MCP endpoint, used in protected
            resource metadata.
        host: Bind host, also used to derive metadata URLs.
        port: Bind port, also used to derive metadata URLs.
        socket_path: Unix domain socket to bind instead of a TCP address.
            POSIX only; takes precedence over ``host`` and ``port``.
        max_body_size: Largest request body accepted by the OpenAPI
            frontend.  On the FastAPI backend this remains the cap on
            non-POST routes; on the httpserver backend it becomes the
            in-memory parse threshold when streaming is enabled.
        stream_max_body_size: Opt in to streaming large tool-call bodies.
            ``0`` (the default) keeps the buffered path.  A positive value
            must exceed *max_body_size*; tool routes then accept up to this
            many bytes without buffering the whole body.
        max_sse_subscribers: Largest number of concurrent OpenAPI
            ``/events`` streams.
        regex_timeout: Per-match ceiling for spec-supplied regexes.
        regex_budget: Per-request ceiling for spec-supplied regexes.
        tools_list_ttl_ms: ``ttlMs`` hint for MCP ``tools/list``.
        tools_list_cache_scope: ``cacheScope`` hint for MCP ``tools/list``.
        instructions: MCP ``initialize`` instructions.
        admin_token: Operator token accepted by the admin panel.  Required
            when the admin frontend is enabled.
        admin_token_file: Read the operator token from this file instead.
            Mutually exclusive with *admin_token*.
        source_manager: Runtime source manager the panel's Sources page and
            source hook mutate.
        registry: The live registry the panel manages.  Defaults to the
            registry behind *route_table*.
        admin_allow_private_hosts: Permit the panel to fetch a source URL
            that resolves to a private address.
        connectivity: Optional outbound exposure configuration.  When set,
            the gateway starts it once the TCP listener is bound and stops
            it on shutdown.  Requires the ASGI backend, a TCP listener and
            at least one authentication mechanism.

    Raises:
        ValueError: If a frontend path is invalid, two frontends share a
            path, or the backend cannot serve the enabled frontend set.
    """

    def __init__(
        self,
        route_table: RouteTable,
        *,
        identity: ServerIdentity | None = None,
        frontends: list[Frontend] | None = None,
        tokens: list[str] | tuple[str, ...] | None = None,
        keys_db: str | None = None,
        principal_resolver: Any | None = None,
        oauth: Any | None = None,
        client_concurrency: int = DEFAULT_CLIENT_CONCURRENCY,
        concurrency_timeout: float = DEFAULT_CONCURRENCY_TIMEOUT,
        allow_operator_token: bool = False,
        execution_log: bool | None = None,
        backend: str = "fastapi",
        config_path: str | None = None,
        write_config: bool = True,
        server_url: str | None = None,
        host: str = "0.0.0.0",
        port: int = 8000,
        socket_path: str | None = None,
        max_body_size: int = DEFAULT_MAX_BODY_SIZE,
        stream_max_body_size: int = 0,
        max_sse_subscribers: int = DEFAULT_MAX_SSE_SUBSCRIBERS,
        regex_timeout: float = DEFAULT_REGEX_TIMEOUT,
        regex_budget: float = DEFAULT_REGEX_BUDGET,
        tools_list_ttl_ms: int | None = None,
        tools_list_cache_scope: Literal["public", "private"] | None = None,
        instructions: str | None = None,
        admin_token: str | None = None,
        admin_token_file: str | None = None,
        source_manager: Any = None,
        registry: Any = None,
        admin_allow_private_hosts: bool = False,
        connectivity: Any = None,
    ) -> None:
        super().__init__(route_table)
        if backend not in ("fastapi", "httpserver"):
            raise ValueError(
                f"Unknown gateway backend {backend!r}; "
                "choose from ('fastapi', 'httpserver')"
            )
        self._identity = identity or ServerIdentity()
        self._backend = backend
        self._config_path = config_path
        self._write_config = write_config
        self._tokens = tuple(tokens or ())
        self._principal_resolver = principal_resolver
        self._key_store: Any = None
        if self._principal_resolver is None and (keys_db or oauth is not None):
            from ..keystore import ApiKeyStore
            from ..oauth import build_resolver

            if keys_db:
                self._key_store = ApiKeyStore(keys_db)
            self._principal_resolver = build_resolver(
                keys_db, self._tokens, oauth, store=self._key_store
            )
        self._oauth_issuer = oauth.issuer if oauth is not None else None
        self._oauth_scopes = oauth.scopes_supported if oauth is not None else None
        self._openapi_auth = None
        if oauth is not None:
            from ..oauth import OpenAPIAuth

            self._openapi_auth = OpenAPIAuth(
                oauth,
                bearer_accepted=bool(self._tokens)
                or bool(
                    self._principal_resolver is not None
                    and getattr(self._principal_resolver, "has_keys", False)
                ),
            )
        # Validating here keeps a bad knob out of the listener: uvicorn binds
        # only after the adapter is fully constructed.
        self._client_limiter = ClientLimiter(client_concurrency, concurrency_timeout)
        self._allow_operator_token = bool(allow_operator_token)
        self._has_key_store = bool(
            self._principal_resolver is not None
            and getattr(self._principal_resolver, "has_keys", False)
        )
        self._refuse_operator_token = bool(
            not self._allow_operator_token and self._has_key_store
        )
        # The frontends call route handlers directly, so core's log records
        # nothing unless it is turned on here (#224).
        configure_execution_log(
            route_table.registry,
            enabled=execution_log,
            has_keys=self._has_key_store or oauth is not None,
        )
        self._server_url = server_url
        self._host = host
        self._port = port
        self._socket_path = socket_path
        self._max_body_size = max_body_size
        self._stream_max_body_size = stream_max_body_size
        self._max_sse_subscribers = max_sse_subscribers
        self._regex_timeout = regex_timeout
        self._regex_budget = regex_budget
        self._tools_list_ttl_ms = tools_list_ttl_ms
        self._tools_list_cache_scope = tools_list_cache_scope
        self._instructions = instructions
        self._admin_token = _resolve_admin_token(admin_token, admin_token_file)
        self._admin_allow_private_hosts = admin_allow_private_hosts
        self._source_manager = source_manager
        self._registry_obj = registry
        self._init_connectivity(connectivity)

        locked = frozenset({"openapi"}) if backend == "httpserver" else frozenset()
        self._registry = FrontendRegistry(frontends, locked_names=locked)
        self._update_lock = threading.RLock()
        self._validate_backend()
        self._validate_admin()
        self._apply_connectivity(oauth)

        self._openapi_app = self._build_openapi_app()
        self._mcp_server: Any = (
            None if backend == "httpserver" else self._build_mcp_server()
        )

        self._session_manager: Any = None
        self._exit_stack: AsyncExitStack | None = None
        self._http_openapi_app = self._wrap_auth(self._openapi_app)
        self._mcp_asgi = _McpStreamableASGI(self)
        self._http_mcp_app = self._wrap_auth(self._mcp_asgi)
        self._sse_app: Any = None
        self._sse_path: str | None = None
        self._sse_wrapped: Any = None
        self._sse_connections = 0
        self._active_requests = 0
        self._activity_hook: Callable[[], None] | None = None
        panel_registry = (
            self._registry_obj
            if self._registry_obj is not None
            else route_table.registry
        )
        panel_key_store = self._key_store
        if panel_key_store is None and self._principal_resolver is not None:
            panel_key_store = getattr(self._principal_resolver, "store", None)
        self._admin_host = GatewayAdminHost(
            registry=panel_registry,
            frontends=self,
            source_manager=self._source_manager,
            admin_token=self._admin_token or "",
            key_store=panel_key_store,
            allow_private_hosts=self._admin_allow_private_hosts,
            client_limiter=self._client_limiter,
            route_table=self._route_table,
            operator_tokens=self._tokens,
        )
        self._admin_proxy = GatewayAdminProxyASGI(self._admin_host)
        self._asgi = _GatewayASGI(self)

        logger.info(
            "Gateway frontends: "
            + ", ".join(
                f"{record.name}={record.path} ({'on' if record.enabled else 'off'})"
                for record in self._registry.snapshot()
            )
        )

    def _validate_backend(self) -> None:
        """Reject a backend that cannot serve the enabled frontends.

        Raises:
            ValueError: If the httpserver backend is asked to serve anything
                other than the openapi frontend alone.
        """
        if self._backend != "httpserver":
            return
        enabled = [record.name for record in self._registry.enabled_snapshot()]
        if len(enabled) > 1:
            raise ValueError(
                "gateway mode requires the ASGI backend when more than one "
                "frontend is enabled; the httpserver backend cannot mount "
                "multiple frontends. Use --backend fastapi."
            )
        if enabled != ["openapi"]:
            raise ValueError(
                "the httpserver backend can serve only the openapi frontend; "
                f"enabled frontend(s): {enabled or ['<none>']}. "
                "Use --backend fastapi to serve MCP transports."
            )
        openapi = self._registry.get("openapi")
        if openapi.path != DEFAULT_PATHS["openapi"]:
            raise ValueError(
                "the httpserver backend serves the openapi frontend at the "
                "listener root, not at a mount path; remove the openapi path "
                f"override (got {openapi.path!r})"
            )

    def _validate_admin(self) -> None:
        """Require an operator token when the admin frontend is enabled.

        Raises:
            ValueError: If the admin frontend is enabled without a token.
                Serving tokens and the operator token are different
                credentials; the panel must never be reachable with a token
                that merely grants tool access.
        """
        if not self._registry.get("admin").enabled:
            return
        if not self._admin_token:
            raise ValueError(
                "the admin frontend requires an operator token; pass "
                "--admin-token or --admin-token-file"
            )

    def _init_connectivity(self, connectivity: Any) -> None:
        """Build the configured provider, if any.

        Args:
            connectivity: Connectivity configuration passed by the caller.
        """
        self._connectivity_config = connectivity
        self._connectivity_provider: Any = None
        self._exposure: Any = None
        self._connectivity_lock = threading.RLock()
        self._connectivity_state = "disabled"
        self._connectivity_provider_name = "none"
        self._connectivity_origin: str | None = None
        self._connectivity_error: str | None = None
        self._server_url_source = "explicit" if self._server_url else None
        if connectivity is None or not connectivity.enabled:
            return
        from ..connectivity import create_provider

        provider = create_provider(
            connectivity,
            on_status=lambda message: logger.info(message),
        )
        if provider is None:  # pragma: no cover - enabled config has a provider
            return
        self._connectivity_provider = provider
        self._connectivity_provider_name = provider.name
        self._connectivity_state = "stopped"

    def _apply_connectivity(self, oauth: Any | None) -> None:
        """Validate connectivity and derive a static public server URL.

        Args:
            oauth: The OAuth settings object, if any.
        """
        if self._connectivity_provider is None:
            return
        self._validate_connectivity(oauth)
        origin = self._connectivity_provider.public_origin
        if origin and self._server_url is None:
            mcp = self._registry.get("mcp")
            self._server_url = f"{origin.rstrip('/')}{mcp.path}"
            self._server_url_source = "connectivity"

    def _validate_connectivity(self, oauth: Any | None) -> None:
        """Reject connectivity settings this server cannot honour.

        Args:
            oauth: The OAuth settings object, if any.

        Raises:
            ValueError: If the backend cannot report a bound TCP port, the
                listener is a Unix socket, no authentication is configured,
                or a dynamic-origin provider is combined with OAuth.
        """
        if self._backend != "fastapi":
            raise ValueError(
                "connectivity exposure requires the ASGI backend; use --backend fastapi"
            )
        if self._socket_path is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot "
                "expose a Unix domain socket"
            )
        if not self._tokens and self._principal_resolver is None:
            raise ValueError(
                "connectivity exposure requires authentication; configure "
                "--tokens, --keys-db or OAuth before exposing the gateway"
            )
        provider = self._connectivity_provider
        oauth_enabled = oauth is not None and bool(getattr(oauth, "issuer", None))
        if provider is not None and oauth_enabled:
            config = self._connectivity_config
            fallback = (
                config is not None
                and bool(getattr(config, "fallback", False))
                and provider.fallback_provider is not None
            )
            if provider.public_origin is None or fallback:
                raise ValueError(
                    "a dynamic public URL (cloudflare_quick, a provider "
                    "without a fixed origin, or a fallback-enabled fixed "
                    "tunnel) cannot be combined with OAuth; configure "
                    "cloudflare_auth with --cf-hostname and disable "
                    "fallback, or remove OAuth"
                )

    def _build_openapi_app(self) -> Any:
        """Build the OpenAPI application for the configured backend."""
        identity = self._identity
        resolver = self._principal_resolver
        if self._backend == "httpserver":
            from ..adapters.openapi.server_app import create_httpserver_app

            return create_httpserver_app(
                self._route_table,
                title=identity.name,
                version=identity.version,
                description=identity.description,
                tokens=self._tokens or None,
                max_body_size=self._max_body_size,
                stream_max_body_size=self._stream_max_body_size,
                max_sse_subscribers=self._max_sse_subscribers,
                regex_timeout=self._regex_timeout,
                regex_budget=self._regex_budget,
                principal_resolver=resolver,
                openapi_auth=self._openapi_auth,
            )

        try:
            from fastapi import Depends

            from .openapi_asgi import create_openapi_app
        except ImportError as exc:
            raise ImportError(
                "The ASGI gateway backend requires FastAPI and uvicorn. "
                "Install with: pip install toolregistry-server[gateway]"
            ) from exc

        dependencies = None
        if resolver is not None:
            from ..auth import create_scoped_bearer_dependency

            dependencies = [Depends(create_scoped_bearer_dependency(resolver))]
        return create_openapi_app(
            self._route_table,
            title=identity.name,
            version=identity.version,
            description=identity.description,
            max_sse_subscribers=self._max_sse_subscribers,
            max_body_size=self._max_body_size,
            stream_max_body_size=self._stream_max_body_size,
            regex_timeout=self._regex_timeout,
            regex_budget=self._regex_budget,
            principal_resolver=resolver,
            dependencies=dependencies,
            openapi_auth=self._openapi_auth,
        )

    def _build_mcp_server(self) -> Any:
        """Build the MCP low-level server shared by both MCP frontends."""
        from ..adapters.mcp.adapter import route_table_to_mcp_server

        return route_table_to_mcp_server(
            self._route_table,
            self._identity.name,
            list_tools_ttl_ms=self._tools_list_ttl_ms,
            list_tools_cache_scope=self._tools_list_cache_scope,
            version=self._identity.version,
            instructions=self._instructions,
            principal_resolver=self._principal_resolver,
            refuse_operator_token=self._refuse_operator_token,
            client_limiter=self._client_limiter,
        )

    def _wrap_auth(self, app: Any) -> Any:
        """Wrap *app* with the shared bearer-token check when configured."""
        if not self._tokens and self._principal_resolver is None:
            return app
        return _BearerAuthASGI(
            app, self._tokens, self._principal_resolver, self._auth_challenge
        )

    def _prm_url(self) -> str | None:
        """Return the current protected-resource metadata URL, or ``None``.

        Mirrors :meth:`_serve_metadata`: a Unix-socket hub without a public
        URL publishes no metadata, so its challenge advertises no URL either.
        """
        if self._socket_path is not None and self._server_url is None:
            return None
        mcp = self._registry.get("mcp")
        resource = self._server_url or f"http://{self._host}:{self._port}{mcp.path}"
        parsed = urlparse(resource)
        return (
            f"{parsed.scheme}://{parsed.netloc}"
            f"/.well-known/oauth-protected-resource{parsed.path}"
        )

    def _auth_challenge(self) -> str:
        """Return the ``WWW-Authenticate`` value for a rejected request."""
        prm = self._prm_url()
        if prm is None:
            return "Bearer"
        return f'Bearer resource_metadata="{prm}"'

    @property
    def app(self) -> Any:
        """The application instance for the configured backend.

        For the ASGI backend this is the gateway dispatcher; for the
        httpserver backend it is the vendored OpenAPI application.
        """
        if self._backend == "httpserver":
            return self._openapi_app
        return self._asgi

    def _public_frontend(self, record: Frontend) -> dict[str, Any]:
        """Return the frontend record the listener actually serves.

        The httpserver backend has no mount prefix: its OpenAPI routes are
        served at the listener root, so the configured ``/openapi`` path
        names nothing a client can request.  Report the root and say why.

        Args:
            record: One registry record.

        Returns:
            The record with ``path`` describing the served prefix.
        """
        data = record.as_dict()
        if self._backend == "httpserver" and record.name == "openapi":
            data["path"] = "/"
            data["note"] = (
                "served at the listener root: /tools, /openapi.json, /docs, "
                "/events and one POST route per tool"
            )
        return data

    def list_frontends(self) -> list[dict[str, Any]]:
        """Return the current frontend configuration.

        Returns:
            A list of records with ``name``, ``path``, ``enabled`` and
            ``transport`` keys, in stable order.  On the httpserver backend
            the openapi record also carries a ``note`` explaining that its
            path is the listener root.
        """
        return [self._public_frontend(record) for record in self._registry.snapshot()]

    def set_activity_hook(self, hook: Callable[[], None] | None) -> None:
        """Call *hook* for every HTTP request that reaches the dispatcher.

        A local hub uses this to measure idle time.  The hook runs before
        authentication, must return quickly and must not raise.

        Args:
            hook: The callback, or ``None`` to remove it.
        """
        self._activity_hook = hook

    def open_session_count(self) -> int:
        """Return the number of sessions or requests that are in flight.

        Streamable-HTTP sessions are counted from the session manager; an SSE
        stream counts as one session while its request is in flight, and any
        other in-flight request counts once.  A hub with an idle timeout
        treats a non-zero count as activity, so a connected but quiet client,
        or a request that outlives the timeout, keeps it alive.

        Returns:
            The number of open sessions and in-flight requests.
        """
        manager = self._session_manager
        sessions = len(getattr(manager, "_server_instances", None) or ())
        return sessions + self._sse_connections + self._active_requests

    def update_frontend(
        self,
        name: str,
        *,
        enabled: bool | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        """Change one frontend and optionally persist the change.

        The change applies to the next request.  The MCP session manager is
        never rebuilt.  When the configuration file cannot be written, the
        in-memory change still applies and the result carries a warning.  A
        request that changes nothing leaves the file untouched and reports
        no warning.

        Args:
            name: Frontend name.
            enabled: New enable flag, or ``None`` to keep the current value.
            path: New mount path, or ``None`` to keep the current value.
                On the httpserver backend, ``"/"`` is also accepted as
                "no path change": that backend serves the openapi listener
                at the root and ``list_frontends`` reports that root, so an
                unchanged save would otherwise look like a move to ``"/"``.

        Returns:
            The updated record plus ``persisted`` and ``warning``.  The
            record describes what the listener serves: on the httpserver
            backend the openapi ``path`` is ``"/"`` and a ``note`` explains
            it.  ``persisted`` is true only when the file was rewritten.

        Raises:
            ValueError: If *name* is unknown, no change is requested, a value
                is invalid, or the backend cannot apply the change.
        """
        if enabled is None and path is None:
            raise ValueError("update_frontend requires 'enabled' or 'path'")
        if self._backend == "httpserver":
            if name != "openapi":
                raise ValueError(
                    "the httpserver backend serves only the openapi frontend"
                )
            if enabled is False:
                raise ValueError(
                    "the httpserver backend cannot disable the openapi "
                    "frontend at runtime"
                )
            if path == "/":
                # ``list_frontends`` reports the listener root, which the
                # registry does not accept as a mount path.  Saving the
                # record unchanged must not fail.
                path = None

        if name == "admin" and enabled is True and not self._admin_token:
            raise ValueError(
                "the admin frontend requires an operator token; pass "
                "--admin-token or --admin-token-file"
            )

        with self._update_lock:
            current = self._registry.get(name)
            record = self._registry.update(name, enabled=enabled, path=path)
            if record == current:
                # Nothing changed.  Rewriting the file would drop its
                # comments to record the values it already holds, so leave
                # it alone and report no warning.
                persisted, warning = False, None
            else:
                persisted, warning = persist_frontend_settings(
                    self._config_path,
                    name=record.name,
                    path=record.path,
                    enabled=record.enabled,
                    write_config=self._write_config,
                )

        result = self._public_frontend(record)
        result["persisted"] = persisted
        result["warning"] = warning
        return result

    def _frontend_app(self, name: str) -> Any:
        """Return the ASGI application for *name*.

        Args:
            name: Frontend name.

        Returns:
            The application, wrapped with the shared auth check when tokens
            are configured.
        """
        if name == "openapi":
            return self._http_openapi_app
        if name == "mcp":
            return self._http_mcp_app
        if name == "sse":
            return self._sse_frontend_app()
        if name == "admin":
            return self._admin_proxy
        raise ValueError(f"unknown frontend {name!r}")

    def _sse_frontend_app(self) -> Any:
        """Return the SSE application for the current SSE path.

        The SSE transport bakes the advertised message endpoint into its
        transport object, so a path change rebuilds this frontend only.  The
        streamable-HTTP session manager is unaffected.
        """
        from ..adapters.mcp.server import build_sse_app

        with self._update_lock:
            sse_path = self._registry.get("sse").path
            if self._sse_app is None or self._sse_path != sse_path:
                self._sse_app = build_sse_app(
                    self._mcp_server,
                    path=sse_path,
                    route_path="/",
                )
                self._sse_wrapped = _SseSessionCounter(
                    self._wrap_auth(self._sse_app), self
                )
                self._sse_path = sse_path
            return self._sse_wrapped

    async def _serve_metadata(self, scope: Scope, receive: Receive, send: Send) -> bool:
        """Serve RFC 9728 protected-resource metadata when it applies.

        Clients discover bearer auth at
        ``/.well-known/oauth-protected-resource<mcp path>``.  The route is
        derived from the current MCP path, so a path change is reflected
        without a restart.

        Args:
            scope: ASGI scope.
            receive: ASGI receive callable.
            send: ASGI send callable.

        Returns:
            ``True`` when the request was answered here.
        """
        if not self._tokens and self._principal_resolver is None:
            return False
        if self._socket_path is not None and self._server_url is None:
            # A Unix-socket hub has no TCP address to advertise; its endpoint
            # file is the discovery channel, so the derived host/port route
            # would be a lie.
            return False
        mcp = self._registry.get("mcp")
        expected = "/.well-known/oauth-protected-resource" + mcp.path
        if scope.get("path", "") != expected:
            return False
        if not mcp.enabled:
            await _send_json(
                scope,
                receive,
                send,
                404,
                {"detail": "frontend 'mcp' is disabled"},
            )
            return True

        from ..adapters.mcp.server import resolve_public_url

        resource = resolve_public_url(
            self._server_url, self._host, self._port, mcp.path
        )
        issuer = self._oauth_issuer or (resource.rsplit(mcp.path, 1)[0] or resource)
        metadata: dict[str, Any] = {
            "resource": resource,
            "authorization_servers": [issuer],
            "bearer_methods_supported": ["header"],
        }
        if self._oauth_issuer is not None:
            # An external authorization server may reject the generic "mcp"
            # scope at authorize time, so advertising it is opt-in.
            if self._oauth_scopes:
                metadata["scopes_supported"] = list(self._oauth_scopes)
        else:
            metadata["scopes_supported"] = ["mcp"]
        await _send_json(
            scope,
            receive,
            send,
            200,
            metadata,
            {"Cache-Control": "public, max-age=3600"},
        )
        return True

    async def startup(self) -> None:
        """Start the MCP session manager and, when enabled, the admin panel.

        The manager is created once per lifespan.  It is not rebuilt when a
        frontend's enable flag or path changes.

        Raises:
            Exception: If the admin panel fails to start, including a core
                admin extension contract violation.  The MCP manager opened
                earlier in this call is closed before the error propagates.
        """
        if self._backend == "httpserver":
            return
        try:
            if self._exit_stack is None:
                await self._start_session_manager()
            self._start_admin_if_enabled()
        except BaseException:
            await self.shutdown()
            raise

    async def _start_session_manager(self) -> None:
        """Create and start the MCP streamable-HTTP session manager."""
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        stack = AsyncExitStack()
        manager = StreamableHTTPSessionManager(
            app=self._mcp_server,
            json_response=False,
            stateless=False,
        )
        try:
            await stack.enter_async_context(manager.run())
        except BaseException:
            await stack.aclose()
            raise
        self._session_manager = manager
        self._exit_stack = stack
        logger.info("Gateway MCP streamable-HTTP session manager started")

    def _start_admin_if_enabled(self) -> None:
        """Start the admin panel listener when the frontend is enabled.

        A disabled admin frontend never loads the extension.  An enabled one
        fails startup here, before the listener or any frontend accepts a
        request, if the extension violates the core contract.
        """
        if not self._registry.get("admin").enabled:
            return
        self._admin_host.ensure_started()

    async def shutdown(self) -> None:
        """Close the admin panel, the session manager and the key store."""
        self._admin_host.stop()
        stack = self._exit_stack
        self._exit_stack = None
        try:
            if stack is not None:
                await stack.aclose()
                logger.info("Gateway MCP streamable-HTTP session manager closed")
        finally:
            self._session_manager = None
            self.close()

    def close(self) -> None:
        """Close the API key store opened for ``keys_db``, if any."""
        store = self._key_store
        self._key_store = None
        if store is not None:
            store.close()

    @property
    def exposure(self) -> Any:
        """The active connectivity exposure, while the gateway is running."""
        return self._exposure

    def connectivity_status(self) -> dict[str, Any]:
        """Return the read-only connectivity exposure status.

        Returns:
            A dict with ``provider``, ``status`` (``disabled``, ``stopped``,
            ``starting``, ``active`` or ``failed``), ``origin`` and
            ``error``.  The admin panel renders this record and has no
            start or stop control.
        """
        with self._connectivity_lock:
            return {
                "provider": self._connectivity_provider_name,
                "status": self._connectivity_state,
                "origin": self._connectivity_origin,
                "error": self._connectivity_error,
            }

    def _start_connectivity(self, bound: tuple[str, int] | None) -> Any:
        """Start the configured connectivity exposure on the bound port.

        Args:
            bound: The bound TCP ``(host, port)`` pair.

        Returns:
            The started exposure, or ``None`` when no exposure is configured.

        Raises:
            ValueError: If the listener is not a TCP listener.
            ConnectivityError: If the provider fails to start.
        """
        provider = self._connectivity_provider
        if provider is None:
            return None
        if bound is None or self._socket_path is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot "
                "expose a Unix domain socket"
            )
        from ..connectivity import start_provider

        with self._connectivity_lock:
            self._connectivity_state = "starting"
            self._connectivity_origin = None
            self._connectivity_error = None
        try:
            exposure = start_provider(
                provider,
                config=self._connectivity_config,
                host=bound[0],
                port=bound[1],
                on_status=lambda message: logger.info(message),
            )
        except Exception as exc:
            with self._connectivity_lock:
                self._connectivity_state = "failed"
                self._connectivity_error = str(exc)
                if self._server_url_source == "connectivity":
                    self._server_url = None
                    self._server_url_source = None
            logger.error(f"Connectivity exposure failed: {exc}")
            raise
        with self._connectivity_lock:
            self._exposure = exposure
            self._connectivity_provider_name = exposure.provider
            self._connectivity_state = "active"
            self._connectivity_origin = exposure.origin
            self._connectivity_error = None
            if self._server_url_source != "explicit":
                mcp = self._registry.get("mcp")
                self._server_url = f"{exposure.origin.rstrip('/')}{mcp.path}"
                self._server_url_source = "connectivity"
        logger.info(
            f"Connectivity exposure ready: {exposure.origin} ({exposure.provider})"
        )
        self._watch_exposure(exposure)
        return exposure

    def _watch_exposure(self, exposure: Any) -> None:
        """Watch *exposure* and mark it failed if its child process exits."""

        def watch() -> None:
            while True:
                time.sleep(_CONNECTIVITY_POLL_INTERVAL)
                with self._connectivity_lock:
                    if self._exposure is not exposure:
                        return
                if not exposure.alive():
                    self._mark_exposure_exited(exposure)
                    return

        threading.Thread(target=watch, name="connectivity-monitor", daemon=True).start()

    def _mark_exposure_exited(self, exposure: Any) -> None:
        """Record an unexpected tunnel exit and release its resources."""
        reason = getattr(exposure, "exit_reason", "process exited")
        error = f"{exposure.provider} {reason}"
        with self._connectivity_lock:
            if self._exposure is not exposure:
                return
            self._exposure = None
        try:
            exposure.stop()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Could not clean up exited connectivity exposure: {exc}")
        with self._connectivity_lock:
            self._connectivity_state = "failed"
            self._connectivity_origin = None
            self._connectivity_error = error
            if self._server_url_source == "connectivity":
                self._server_url = None
                self._server_url_source = None
        logger.warning(f"Connectivity exposure stopped unexpectedly: {error}")

    def _stop_connectivity(self) -> None:
        """Stop the active exposure during gateway shutdown."""
        with self._connectivity_lock:
            exposure = self._exposure
            self._exposure = None
            if exposure is not None and self._connectivity_state == "active":
                self._connectivity_state = "stopped"
                self._connectivity_origin = None
                if self._server_url_source == "connectivity":
                    self._server_url = None
                    self._server_url_source = None
        if exposure is None:
            return
        try:
            exposure.stop()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Could not stop connectivity exposure: {exc}")
            with self._connectivity_lock:
                self._connectivity_state = "failed"
                self._connectivity_error = str(exc)

    def run(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 8000,
        reload: bool = False,
        socket_path: str | None = None,
        on_started: Callable[[Any, tuple[str, int] | None], None] | None = None,
        **kwargs,
    ) -> None:
        """Start the gateway server (blocking).

        Args:
            host: Host to bind to.
            port: Port to bind to.
            reload: Accepted for CLI parity; ignored in gateway mode.
            socket_path: Unix socket to bind instead of *host*/*port*.
                ``None`` keeps the socket configured at construction, if any.
            on_started: Callback invoked once the listener is bound, with the
                server and its TCP ``(host, port)`` address (``None`` for a
                Unix socket).
        """
        if reload:
            logger.warning("--reload is not supported in gateway mode; it is ignored")
        target = socket_path if socket_path is not None else self._socket_path
        self._host = host
        self._port = port
        self._socket_path = target
        if target is not None:
            # Validate before either backend sees the path.  The httpserver
            # backend unlinks an existing socket without probing it, so a
            # live listener must be refused here.
            prepare_unix_socket(target)
        where = f"unix:{target}" if target else f"{host}:{port}"

        if self._backend == "httpserver":
            if self._connectivity_provider is not None:
                raise ValueError(
                    "connectivity exposure requires the ASGI backend; use "
                    "--backend fastapi"
                )
            if on_started is not None:
                raise ValueError(
                    "on_started requires the ASGI backend; the httpserver "
                    "backend cannot report the bound address"
                )
            logger.info(f"Starting gateway (openapi only, httpserver) on {where}")
            try:
                self._openapi_app.run(host=host, port=port, socket=target)
            finally:
                self.close()
            return

        logger.info(f"Starting gateway on {where}")
        asyncio.run(
            self.run_async(
                host=host,
                port=port,
                socket_path=target,
                on_started=on_started,
            )
        )

    async def run_async(self, **kwargs) -> None:
        """Start the gateway server in the current event loop.

        Args:
            **kwargs: ``host``, ``port``, ``socket_path`` bind options and an
                optional ``on_started`` callback.  Other keywords are accepted
                for parity with :meth:`Adapter.run_async`.
        """
        import uvicorn

        host = kwargs.get("host", "0.0.0.0")
        port = kwargs.get("port", 8000)
        target: str | None = kwargs.get("socket_path")
        on_started: Callable[[Any, tuple[str, int] | None], None] | None = kwargs.get(
            "on_started"
        )
        if self._connectivity_provider is not None and target is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot "
                "expose a Unix domain socket"
            )
        self._host = host
        self._port = port
        self._socket_path = target
        user_on_started = on_started
        if self._connectivity_provider is not None:

            def on_started(server: Any, bound: tuple[str, int] | None) -> None:
                self._start_connectivity(bound)
                if user_on_started is not None:
                    user_on_started(server, bound)

        config: dict[str, Any] = {"log_level": "info"}
        if target is not None:
            prepare_unix_socket(target)
            config["uds"] = target
            if self._server_url is None and (
                self._tokens or self._principal_resolver is not None
            ):
                logger.warning(
                    "A gateway on a Unix socket publishes no protected-resource "
                    "metadata: a host/port URL would advertise an address that "
                    "is not listening. Pass --server-url to publish it"
                )
        else:
            config["host"] = host
            config["port"] = port
        if target is not None or on_started is not None:
            config_obj = uvicorn.Config(self._asgi, **config)
            server = _instrumented_server(
                uvicorn,
                config_obj,
                chmod_path=target,
                on_started=on_started,
            )
        else:
            server = uvicorn.Server(uvicorn.Config(self._asgi, **config))
        sigterm = _SigtermAbsorber.install(self._connectivity_provider is not None)
        if sigterm is not None:
            sigterm.attach(server)
        try:
            await server.serve()
        except KeyboardInterrupt:
            logger.info("Gateway shutdown requested (KeyboardInterrupt)")
        except asyncio.CancelledError:
            logger.info("Gateway shutdown requested (CancelledError)")
        finally:
            await self._finish_run(sigterm)

    async def _finish_run(self, sigterm: _SigtermAbsorber | None) -> None:
        """Stop exposure, close the gateway and restore the signal handler."""
        try:
            self._stop_connectivity()
            # uvicorn closes the listener and the lifespan on its own graceful
            # path; this covers an interrupted serve(), where it may not.
            await self.shutdown()
        finally:
            if sigterm is not None:
                sigterm.restore()

    @staticmethod
    def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
        """Add gateway-specific CLI arguments.

        Args:
            parser: The ``gateway`` subparser.
        """
        Adapter.add_cli_arguments(parser)
        parser.add_argument(
            "--host",
            type=str,
            default="0.0.0.0",
            help="Host to bind the gateway to (default: 0.0.0.0)",
        )
        parser.add_argument(
            "--port",
            type=int,
            default=8000,
            help="Port to bind the gateway to (default: 8000)",
        )
        parser.add_argument(
            "--socket",
            dest="socket_path",
            type=str,
            default=None,
            metavar="PATH",
            help=(
                "Unix domain socket to bind instead of --host/--port "
                "(POSIX only; not usable by clients without a UDS transport)"
            ),
        )
        parser.add_argument(
            "--tokens",
            type=str,
            default=None,
            metavar="PATH",
            help=(
                "Path to a file of Bearer tokens (one per line). "
                "The same tokens protect every frontend"
            ),
        )
        parser.add_argument(
            "--keys-db",
            type=str,
            default=None,
            metavar="PATH",
            help=(
                "SQLite database of inbound API keys. Client keys are scoped; "
                "--tokens stay unscoped operator credentials"
            ),
        )
        parser.add_argument(
            "--client-concurrency",
            type=_positive_count,
            default=DEFAULT_CLIENT_CONCURRENCY,
            metavar="N",
            help=(
                "In-flight calls one client may run at once, unless its key "
                f"sets a lower concurrency (default: {DEFAULT_CLIENT_CONCURRENCY})"
            ),
        )
        parser.add_argument(
            "--concurrency-timeout",
            type=_positive_seconds,
            default=DEFAULT_CONCURRENCY_TIMEOUT,
            metavar="SECONDS",
            help=(
                "How long a call waits for its client's slot before it is "
                f"refused (default: {DEFAULT_CONCURRENCY_TIMEOUT:g})"
            ),
        )
        parser.add_argument(
            "--allow-operator-token",
            action="store_true",
            help=(
                "Accept static --tokens credentials on MCP when --keys-db is "
                "set. Without this flag a key-scoped MCP endpoint refuses them"
            ),
        )
        parser.add_argument(
            "--execution-log",
            action=argparse.BooleanOptionalAction,
            default=None,
            help=(
                "Record every tool call in the registry execution log "
                "(default: on when --keys-db is set; the admin Logs page "
                "shows the entries)"
            ),
        )
        parser.add_argument(
            "--server-url",
            type=str,
            default=None,
            metavar="URL",
            help=(
                "Public URL of the MCP endpoint, used for protected-resource "
                "metadata (e.g. https://tools.example.com/mcp)"
            ),
        )
        parser.add_argument(
            "--backend",
            choices=("fastapi", "httpserver"),
            default="fastapi",
            help=(
                "HTTP backend. The httpserver backend can serve only the "
                "openapi frontend; multiple frontends need fastapi"
            ),
        )
        parser.add_argument(
            "--max-body-size",
            type=_positive_int,
            default=DEFAULT_MAX_BODY_SIZE,
            metavar="BYTES",
            help=(
                "Largest request body accepted by the OpenAPI frontend, in "
                f"bytes (default: {DEFAULT_MAX_BODY_SIZE})"
            ),
        )
        parser.add_argument(
            "--stream-max-body-size",
            type=_non_negative_int,
            default=0,
            metavar="BYTES",
            help=(
                "Stream large tool-call bodies on the OpenAPI frontend; tool "
                "routes then accept up to BYTES without buffering the whole "
                "body. Must exceed --max-body-size. "
                "0 disables streaming (default)"
            ),
        )
        parser.add_argument(
            "--regex-timeout",
            type=_non_negative_float,
            default=DEFAULT_REGEX_TIMEOUT,
            metavar="SECONDS",
            help=(
                "Per-match ceiling for spec-supplied regexes "
                f"(default: {DEFAULT_REGEX_TIMEOUT:g}); 0 disables execution"
            ),
        )
        parser.add_argument(
            "--regex-budget",
            type=_non_negative_float,
            default=DEFAULT_REGEX_BUDGET,
            metavar="SECONDS",
            help=(
                "Per-request ceiling for spec-supplied regex matches "
                f"(default: {DEFAULT_REGEX_BUDGET:g}); 0 disables execution"
            ),
        )
        parser.add_argument(
            "--strict-spec-regex",
            action="store_true",
            help=(
                "Abort startup when an OpenAPI source contains an invalid "
                "regex; by default that source is skipped and logged"
            ),
        )
        parser.add_argument(
            "--tools-list-ttl-ms",
            type=int,
            default=None,
            metavar="MS",
            help="ttlMs cache hint for MCP tools/list (default: 300000)",
        )
        parser.add_argument(
            "--tools-list-cache-scope",
            choices=("public", "private"),
            default=None,
            help="cacheScope hint for MCP tools/list (default: private)",
        )

        paths = parser.add_argument_group("frontend paths")
        paths.add_argument(
            "--openapi-path",
            default=None,
            metavar="PATH",
            help="Mount path for the OpenAPI frontend (default: /openapi)",
        )
        paths.add_argument(
            "--mcp-path",
            default=None,
            metavar="PATH",
            help="Mount path for MCP streamable-HTTP (default: /mcp)",
        )
        paths.add_argument(
            "--sse-path",
            default=None,
            metavar="PATH",
            help="Mount path for MCP SSE (default: /sse)",
        )
        paths.add_argument(
            "--admin-path",
            default=None,
            metavar="PATH",
            help="Mount path for the admin panel (default: /admin)",
        )

        switches = parser.add_argument_group("frontend switches")
        switches.add_argument(
            "--openapi",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable the OpenAPI frontend (default: enabled)",
        )
        switches.add_argument(
            "--mcp",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable MCP streamable-HTTP (default: enabled)",
        )
        switches.add_argument(
            "--sse",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable MCP SSE (default: enabled)",
        )
        switches.add_argument(
            "--admin",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable the admin panel (default: disabled)",
        )

        admin = parser.add_argument_group("admin panel")
        admin.add_argument(
            "--admin-token",
            type=str,
            default=None,
            metavar="TOKEN",
            help=(
                "Operator token accepted by the admin panel. Required when "
                "the admin frontend is enabled. Prefer --admin-token-file "
                "so the secret does not appear in the process list"
            ),
        )
        admin.add_argument(
            "--admin-token-file",
            type=str,
            default=None,
            metavar="PATH",
            help="Read the admin operator token from PATH",
        )
        admin.add_argument(
            "--admin-allow-private-hosts",
            action="store_true",
            help=(
                "Allow the admin panel to fetch a source URL that resolves "
                "to a loopback, link-local or private address"
            ),
        )

        from ..connectivity import available_providers

        exposure = parser.add_argument_group("connectivity exposure")
        exposure.add_argument(
            "--connectivity",
            choices=available_providers(),
            default=None,
            help=(
                "Expose the local listener through a tunnel (default: "
                "none). cloudflare_quick assigns a temporary "
                "trycloudflare.com URL; cloudflare_auth runs a named tunnel "
                "with --cf-token/--cf-token-file and --cf-hostname; "
                "reverse_tunnel relays an existing inbound tunnel with "
                "--reverse-listen and --public-origin"
            ),
        )
        exposure.add_argument(
            "--connectivity-fallback",
            action=argparse.BooleanOptionalAction,
            default=None,
            help=(
                "When a fixed tunnel is held by another live process, fall "
                "back to cloudflare_quick instead of failing (default: off)"
            ),
        )
        token_source = exposure.add_mutually_exclusive_group()
        token_source.add_argument(
            "--cf-token",
            default=None,
            metavar="TOKEN",
            help=(
                "Cloudflare tunnel token for cloudflare_auth. Prefer "
                "--cf-token-file so the secret does not appear in the "
                "process list"
            ),
        )
        token_source.add_argument(
            "--cf-token-file",
            default=None,
            metavar="PATH",
            help="Read the Cloudflare tunnel token from PATH",
        )
        exposure.add_argument(
            "--cf-hostname",
            default=None,
            metavar="HOST",
            help=(
                "Public hostname routed to this tunnel in the Cloudflare "
                "dashboard (required for cloudflare_auth)"
            ),
        )
        exposure.add_argument(
            "--cloudflared-bin",
            default=None,
            metavar="PATH",
            help=(
                "cloudflared executable or command name (default: search "
                "PATH and conventional install locations)"
            ),
        )
        exposure.add_argument(
            "--cf-timeout",
            type=_positive_seconds,
            default=None,
            metavar="SECONDS",
            help=(
                "Seconds to wait for cloudflared to report a URL or tunnel "
                "registration (default: 30 quick, 25 auth)"
            ),
        )
        route = exposure.add_mutually_exclusive_group()
        route.add_argument(
            "--cf-proxy",
            default=None,
            metavar="URL",
            help=(
                "Send cloudflared traffic through an existing HTTP or SOCKS "
                "proxy (http://, https://, socks5://, socks5h://). Mutually "
                "exclusive with --cf-ssh-jump"
            ),
        )
        route.add_argument(
            "--cf-ssh-jump",
            default=None,
            metavar="USER@HOST",
            help=(
                "Reach Cloudflare through an SSH jump host: starts "
                "'ssh -N -D' as a local SOCKS5 proxy and points cloudflared "
                "at it. Requires key/agent authentication and known_hosts"
            ),
        )
        exposure.add_argument(
            "--cf-ssh-port",
            type=_port_number,
            default=None,
            metavar="PORT",
            help="SSH jump host port (default: 22)",
        )
        exposure.add_argument(
            "--cf-ssh-key",
            default=None,
            metavar="PATH",
            help="Private key file passed to the SSH jump host (-i)",
        )
        exposure.add_argument(
            "--cf-ssh-timeout",
            type=_positive_seconds,
            default=None,
            metavar="SECONDS",
            help=(
                "Seconds to wait for the SSH jump host to open its local "
                "SOCKS5 listener (default: 15)"
            ),
        )
        exposure.add_argument(
            "--reverse-listen",
            default=None,
            metavar="HOST:PORT",
            help=(
                "Local ingress address an existing inbound tunnel forwards "
                "to (reverse_tunnel); the gateway relays it to its own "
                "bound port"
            ),
        )
        exposure.add_argument(
            "--public-origin",
            default=None,
            metavar="URL",
            help=(
                "Public origin served by the existing tunnel (required for "
                "reverse_tunnel, e.g. https://tools.example.com)"
            ),
        )

    @classmethod
    def create(cls, route_table: RouteTable, **kwargs) -> GatewayAdapter:
        """Build a gateway adapter without starting the listener.

        Args:
            route_table: The shared RouteTable.
            **kwargs: Adapter construction and transport options.

        Returns:
            A configured adapter.
        """
        identity = kwargs.get("identity") or ServerIdentity()
        tokens = kwargs.get("tokens")
        if tokens is None:
            tokens = load_tokens(kwargs.get("tokens_path"))
        stored = load_frontend_settings(kwargs.get("config_path"))
        frontends = resolve_frontends(stored, kwargs)
        if "connectivity" in kwargs:
            connectivity = kwargs.get("connectivity")
        elif kwargs.get("config_path"):
            from ..connectivity.settings import connectivity_config_from_args

            connectivity = connectivity_config_from_args(
                argparse.Namespace(), kwargs.get("config_path")
            )
        else:
            connectivity = None
        return cls(
            route_table,
            identity=identity,
            frontends=frontends,
            tokens=tokens or None,
            keys_db=kwargs.get("keys_db"),
            principal_resolver=kwargs.get("principal_resolver"),
            oauth=kwargs.get("oauth"),
            client_concurrency=kwargs.get(
                "client_concurrency", DEFAULT_CLIENT_CONCURRENCY
            ),
            concurrency_timeout=kwargs.get(
                "concurrency_timeout", DEFAULT_CONCURRENCY_TIMEOUT
            ),
            allow_operator_token=kwargs.get("allow_operator_token", False),
            execution_log=kwargs.get("execution_log"),
            backend=kwargs.get("backend", "fastapi"),
            config_path=kwargs.get("config_path"),
            write_config=kwargs.get("write_config", True),
            socket_path=kwargs.get("socket_path"),
            server_url=kwargs.get("server_url"),
            host=kwargs.get("host", "0.0.0.0"),
            port=kwargs.get("port", 8000),
            max_body_size=kwargs.get("max_body_size", DEFAULT_MAX_BODY_SIZE),
            stream_max_body_size=kwargs.get("stream_max_body_size", 0),
            max_sse_subscribers=kwargs.get(
                "max_sse_subscribers", DEFAULT_MAX_SSE_SUBSCRIBERS
            ),
            regex_timeout=kwargs.get("regex_timeout", DEFAULT_REGEX_TIMEOUT),
            regex_budget=kwargs.get("regex_budget", DEFAULT_REGEX_BUDGET),
            tools_list_ttl_ms=kwargs.get("tools_list_ttl_ms"),
            tools_list_cache_scope=kwargs.get("tools_list_cache_scope"),
            instructions=kwargs.get("instructions"),
            admin_token=kwargs.get("admin_token"),
            admin_token_file=kwargs.get("admin_token_file"),
            source_manager=kwargs.get("source_manager"),
            registry=kwargs.get("registry"),
            admin_allow_private_hosts=kwargs.get("admin_allow_private_hosts", False),
            connectivity=connectivity,
        )

    @classmethod
    def create_and_run(cls, route_table: RouteTable, **kwargs) -> None:
        """Construct and run a gateway in one step.

        Args:
            route_table: The shared RouteTable.
            **kwargs: Adapter construction and transport options.
        """
        gateway = cls.create(route_table, **kwargs)
        gateway.run(
            host=kwargs.get("host", "0.0.0.0"),
            port=kwargs.get("port", 8000),
            reload=kwargs.get("reload", False),
        )


def create_gateway_app(route_table: RouteTable, **kwargs) -> Any:
    """Build the gateway application without starting a listener.

    Args:
        route_table: The shared RouteTable.
        **kwargs: Gateway construction options.

    Returns:
        The ASGI dispatcher, or the vendored OpenAPI application when the
        httpserver backend serves the sole frontend.
    """
    return GatewayAdapter.create(route_table, **kwargs).app


__all__ = [
    "GatewayAdapter",
    "create_gateway_app",
    "resolve_frontends",
]
