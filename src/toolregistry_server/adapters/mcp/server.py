"""Native MCP transport runners.

The official SDK remains in separate client and hub-shim compatibility paths.
These runners use the vendored stdlib-only MCP server and httpserver stack.
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
from typing import TYPE_CHECKING, Any, TypeAlias
from urllib.parse import urlparse

from ..._vendor.httpserver import (
    App,
    JSONResponse,
    Request,
    Response,
    StreamingResponse,
)
from ..._vendor.structlog import get_logger
from ..._vendor_loader import import_vendored_module
from ...gateway.native_app import _drain_unread_body, _strip_raw_prefix
from ...gateway.native_auth import authenticate_request, json_error

if TYPE_CHECKING:
    from ...keystore import PrincipalResolver

logger = get_logger()
HttpResponse: TypeAlias = Response | StreamingResponse
mcp_server = import_vendored_module("mcp_server", ("httpserver", "jsonrpc", "sse"))
_STANDALONE_STATE: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("native_standalone_http_state", default=None)
)


def _prm_scopes(
    authorization_servers: list[str] | None,
    scopes_supported: list[str] | tuple[str, ...] | None,
) -> list[str] | None:
    """Return the scopes to advertise in protected-resource metadata.

    External issuers make this field opt-in; without one the historical
    generic ``mcp`` scope is retained.
    """
    if authorization_servers:
        return list(scopes_supported) if scopes_supported else None
    return list(scopes_supported) if scopes_supported else ["mcp"]


def _make_http_exception_handlers() -> dict[int, Any]:
    """Return native JSON error handlers for unmatched routes and methods.

    The payload deliberately uses ``detail`` rather than OAuth error fields so
    discovery probes interpret the response as "no OAuth required".
    """

    async def _json_http_error(request: Request, exc: Any) -> JSONResponse:
        detail = (
            getattr(exc, "detail", None) or getattr(exc, "message", None) or str(exc)
        )
        return JSONResponse(
            {"detail": detail},
            status_code=getattr(exc, "status_code", 500),
        )

    return {404: _json_http_error, 405: _json_http_error}


class _PublicPathApp(App):
    """Expose one internal app at a public path with metadata and auth."""

    def __init__(
        self,
        internal: App,
        path: str,
        *,
        route_path: str | None = None,
        on_startup=None,
        on_shutdown=None,
    ):
        super().__init__(max_body_size=64 * 1024 * 1024)
        self._internal = internal
        self._path = path.rstrip("/") or "/"
        self._route_path = (route_path or path).rstrip("/") or "/"
        if on_startup is not None:
            self.on_startup(on_startup)
        if on_shutdown is not None:
            self.on_shutdown(on_shutdown)

    def _internal_path(self, path: str) -> str | None:
        prefix = self._route_path
        if prefix == "/":
            return path
        if path == prefix:
            return "/"
        if path.startswith(prefix + "/"):
            return path[len(prefix) :] or "/"
        return None

    async def _dispatch(self, request: Request, context: Any | None = None):
        """Copy connection-local drain state onto the request."""
        state = _STANDALONE_STATE.get()
        if state is not None:
            request.state.standalone_state = state  # ty: ignore[unresolved-attribute]
        return await super()._dispatch(request, context)

    async def _route_request(
        self, request: Request, context: Any | None = None
    ) -> HttpResponse:
        internal_path = self._internal_path(request.path)
        if internal_path is None:
            return json_error(404, "Not Found")
        child = request._for_mount(
            self._internal,
            internal_path,
            request.root_path.rstrip("/") + self._path,
        )
        child.raw_path = _strip_raw_prefix(
            request.raw_path, self._route_path, internal_path
        )
        if hasattr(request.state, "standalone_state"):
            child.state.standalone_state = request.state.standalone_state  # ty: ignore[unresolved-attribute]
        return await self._internal._dispatch(child, context)

    def _initial_route(self, method: str, path: str) -> Any:
        internal_path = self._internal_path(path)
        if internal_path is None:
            return None
        return self._internal._initial_route(method, internal_path)


async def run_stdio(server: Any) -> None:
    """Run a native MCP server over newline-delimited stdio."""
    transport = server.create_stdio_transport()
    reader = asyncio.StreamReader()
    loop = asyncio.get_running_loop()
    reader_protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: reader_protocol, sys.stdin)
    writer_transport, writer_protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(writer_transport, writer_protocol, None, loop)
    await transport.serve(reader, writer)


def build_sse_app(
    server: Any, *, path: str = "/sse", route_path: str | None = None
) -> App:
    """Build a native legacy SSE app at its public path.

    ``route_path`` remains accepted for API compatibility.  Native dispatch
    strips the frontend prefix before the internal routes, so the returned app
    is wrapped at *path* when it differs from the internal root.
    """
    internal = server.create_legacy_sse_app(public_path_provider=lambda: path)
    internal_path = path if route_path is None else route_path
    if internal_path == "/":
        return internal
    app = _PublicPathApp(
        internal,
        path,
        route_path=internal_path,
        on_startup=internal._run_startup_hooks,
        on_shutdown=internal._run_shutdown_hooks,
    )
    for status, handler in _make_http_exception_handlers().items():
        internal.errorhandler(status)(handler)
    return app


async def run_sse(
    server: Any, host: str = "127.0.0.1", port: int = 8000, path: str = "/sse"
) -> None:
    """Run native legacy SSE on a TCP listener."""
    app = build_sse_app(server, path=path)
    await app.serve(host, port)


def resolve_public_url(
    server_url: str | None,
    host: str,
    port: int,
    path: str,
) -> str:
    """Return the URL to advertise in Protected Resource Metadata.

    The advertised URL has to be reachable from the client side.  Falling
    back to the bind address only works when the server is reached
    directly: a deployment behind a reverse proxy binds ``0.0.0.0`` (or
    ``::``) and is published under some other origin, so the bind address
    is neither routable nor a valid client origin — and it leaks internal
    topology to unauthenticated callers (#78).  When that is what would be
    advertised, say so loudly rather than shipping a URL no client can
    follow.

    Args:
        server_url: Public URL configured by the operator, if any.
        host: Host address the server binds to.
        port: Port the server binds to.
        path: URL path of the MCP endpoint.

    Returns:
        The URL to advertise.
    """
    if server_url:
        return server_url

    advertised = f"http://{host}:{port}{path}"
    if host in {"0.0.0.0", "::", "[::]", ""}:  # noqa: S104 - comparing, not binding
        logger.warning(
            f"OAuth protected-resource metadata will advertise {advertised}, "
            "which no client can reach. Set --server-url to the public URL "
            "(e.g. https://tools.example.com/mcp)."
        )
    return advertised


class _StandaloneStreamableApp(_PublicPathApp):
    """Public-path streamable HTTP app with metadata and bearer auth."""

    def __init__(
        self,
        internal: App,
        path: str,
        *,
        tokens: tuple[str, ...],
        principal_resolver: PrincipalResolver | None,
        resource: str,
        issuers: list[str],
        scopes: list[str] | None,
        metadata_path: str,
        metadata_url: str,
    ) -> None:
        self._tokens = tokens
        self._principal_resolver = principal_resolver
        self._resource = resource
        self._issuers = issuers
        self._scopes = scopes
        self._metadata_path = metadata_path
        self._metadata_url = metadata_url
        super().__init__(
            internal,
            path,
            on_startup=internal._run_startup_hooks,
            on_shutdown=internal._run_shutdown_hooks,
        )

    def _metadata_response(self, request: Request) -> Response | None:
        """Answer protected-resource metadata when authentication is enabled."""
        if request.path != self._metadata_path or not (
            self._tokens or self._principal_resolver is not None
        ):
            return None
        payload: dict[str, Any] = {
            "resource": self._resource,
            "authorization_servers": list(self._issuers),
            "bearer_methods_supported": ["header"],
        }
        if self._scopes:
            payload["scopes_supported"] = list(self._scopes)
        return JSONResponse(payload, headers={"Cache-Control": "public, max-age=3600"})

    def _mark_rejected_body(self, request: Request) -> None:
        """Transfer an authentication-rejected upload to the connection drain."""
        body_state = request._body_state
        if body_state is None or body_state.loaded:
            return
        body_state.drain_attempted = True
        body_state.streaming = True
        state = getattr(request.state, "standalone_state", None)
        if state is not None:
            state["drain_after_response"] = True
        declared = request.headers.get("content-length", "")
        body_state.state.content_length = (
            int(declared) if declared.isascii() and declared.isdigit() else None
        )

    async def _route_request(
        self, request: Request, context: Any | None = None
    ) -> HttpResponse:
        metadata = self._metadata_response(request)
        if metadata is not None:
            return metadata
        rejection = await authenticate_request(
            request,
            tokens=self._tokens,
            principal_resolver=self._principal_resolver,
            challenge=lambda: (
                f'Bearer resource_metadata="{self._metadata_url}"'
                if self._tokens or self._principal_resolver is not None
                else "Bearer"
            ),
        )
        if rejection is not None:
            self._mark_rejected_body(request)
            return rejection
        return await super()._route_request(request, context)

    async def _serve_one(
        self,
        method,
        path,
        raw_path,
        qs,
        headers,
        body,
        client_addr,
        writer,
        keep_alive,
        reader=None,
        **kwargs: Any,
    ) -> bool:
        """Drain an authentication-rejected upload after its response."""
        state: dict[str, Any] = {}
        token = _STANDALONE_STATE.set(state)
        body_state = kwargs.get("body_state")
        try:
            return await super()._serve_one(
                method,
                path,
                raw_path,
                qs,
                headers,
                body,
                client_addr,
                writer,
                keep_alive,
                reader,
                **kwargs,
            )
        finally:
            _STANDALONE_STATE.reset(token)
            if (
                reader is not None
                and body_state is not None
                and state.get("drain_after_response")
            ):
                await _drain_unread_body(
                    reader, headers, body_state.state, body_state.max_body_size
                )


def _build_standalone_streamable_app(
    server: Any,
    *,
    path: str,
    tokens: tuple[str, ...],
    principal_resolver: PrincipalResolver | None,
    resource: str,
    issuers: list[str],
    scopes: list[str] | None,
) -> _StandaloneStreamableApp:
    """Build the internal transport and its public-path wrapper."""
    metadata_path = "/.well-known/oauth-protected-resource" + path
    parsed_resource = urlparse(resource)
    metadata_url = f"{parsed_resource.scheme}://{parsed_resource.netloc}{metadata_path}"
    internal = App(max_body_size=64 * 1024 * 1024)
    transport = server.create_streamable_http_transport(json_response=False)
    transport.register(internal)
    handlers = _make_http_exception_handlers()
    for status, handler in handlers.items():
        internal.errorhandler(status)(handler)
    app = _StandaloneStreamableApp(
        internal,
        path,
        tokens=tokens,
        principal_resolver=principal_resolver,
        resource=resource,
        issuers=issuers,
        scopes=scopes,
        metadata_path=metadata_path,
        metadata_url=metadata_url,
    )
    for status, handler in handlers.items():
        app.errorhandler(status)(handler)
    return app


async def run_streamable_http(
    server: Any,
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
    valid_tokens: set[str] | None = None,
    server_url: str | None = None,
    principal_resolver: PrincipalResolver | None = None,
    authorization_servers: list[str] | None = None,
    scopes_supported: list[str] | tuple[str, ...] | None = None,
) -> None:
    """Run native streamable HTTP with bearer auth and RFC 9728 metadata."""
    tokens = tuple(valid_tokens or ())
    resource = resolve_public_url(server_url, host, port, path)
    issuers = authorization_servers or [resource.rsplit(path, 1)[0] or resource]
    scopes = _prm_scopes(authorization_servers, scopes_supported)
    app = _build_standalone_streamable_app(
        server,
        path=path,
        tokens=tokens,
        principal_resolver=principal_resolver,
        resource=resource,
        issuers=issuers,
        scopes=scopes,
    )
    await app.serve(host, port)


__all__ = [
    "run_stdio",
    "build_sse_app",
    "run_sse",
    "run_streamable_http",
    "resolve_public_url",
    "_prm_scopes",
    "_make_http_exception_handlers",
]
