"""Native multi-frontend HTTP composition for the gateway.

Public frontend paths are matched for every request. Child applications use
stable internal routes, so changing a public path never rebuilds MCP session
state. This module contains transport composition only; configuration and
listener ownership remain in :class:`GatewayAdapter`.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeAlias

from .._vendor.httpserver import (
    _REJECT_DRAIN_FACTOR,
    _REJECT_DRAIN_TIMEOUT,
    App,
    HTTPException,
    JSONResponse,
    Request,
    Response,
    StreamingResponse,
    _discard_chunked,
    _DispatchContext,
    _StreamingCleanup,
)
from .._vendor.structlog import get_logger
from ..adapters.openapi.server_app import _drain_rejected_stream
from ..oauth.redirect import OAUTH2_REDIRECT_PATH, oauth2_redirect_html
from .frontends import FrontendRegistry
from .native_auth import authenticate_request, json_error

logger = get_logger()
HttpResponse: TypeAlias = Response | StreamingResponse
_CONNECTION_STATE: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("native_gateway_connection_state", default=None)
)


class NativeGatewayApp(App):
    """Root native app with dynamic public frontend dispatch."""

    def __init__(
        self,
        *,
        registry: FrontendRegistry,
        children: Mapping[str, App],
        child_factory: Callable[[str], App | None] | None = None,
        tokens: tuple[str, ...] = (),
        principal_resolver: Any | None = None,
        challenge: Callable[[], str] = lambda: "Bearer",
        activity_hook: Callable[[], None] | None = None,
        active_requests: Callable[[], Any] | None = None,
        metadata: Callable[[Request], Awaitable[HttpResponse | None]] | None = None,
        max_body_size: int,
        child_max_body_sizes: Mapping[str, int] | None = None,
    ) -> None:
        super().__init__(max_body_size=max_body_size)
        self.frontend_registry = registry
        self.children = dict(children)
        self._tokens = tokens
        self._principal_resolver = principal_resolver
        self._challenge = challenge
        self._activity_hook = activity_hook
        self._active_requests = active_requests
        self._metadata = metadata
        self._child_max_body_sizes = dict(child_max_body_sizes or {})
        self._child_factory = child_factory
        self._started_children: set[int] = set()
        self._closed_children: set[int] = set()

    async def startup_children(self) -> None:
        """Run child startup hooks; root serving does not do this automatically."""
        for child in self.children.values():
            if id(child) not in self._started_children:
                self._started_children.add(id(child))
                self._closed_children.discard(id(child))
                await child._run_startup_hooks()

    async def shutdown_children(self) -> None:
        """Run child shutdown hooks in reverse order, including listener cleanup."""
        for child in reversed(list(self.children.values())):
            if id(child) not in self._closed_children:
                self._closed_children.add(id(child))
                await child._run_shutdown_hooks()

    def reset_child_lifecycle(self) -> None:
        """Forget child hook state before constructing a new serve generation."""
        self._started_children.clear()
        self._closed_children.clear()

    def set_activity_hook(self, hook: Callable[[], None] | None) -> None:
        """Set the local-hub activity callback used before authentication."""
        self._activity_hook = hook

    def _frontend(self, path: str) -> Any | None:
        """Return the currently enabled frontend containing *path*."""
        frontend = self.frontend_registry.match(path)
        return frontend if frontend is not None and frontend.enabled else None

    def _child(self, name: str) -> App | None:
        """Return a child, constructing an enabled lazy transport once."""
        child = self.children.get(name)
        if child is None and self._child_factory is not None:
            child = self._child_factory(name)
            if child is not None:
                self.children[name] = child
        return child

    def prepare_request(self, method: str, path: str, body_state: Any) -> Any:
        """Apply the effective frontend cap before any body byte is read.

        The root and child share one ``_RequestBody``. Its cap must therefore
        be reduced before the connection's buffered preload, not afterward in
        the dispatcher. The returned route also selects streaming policy.
        """
        frontend = self._frontend(path)
        cap = self._child_max_body_sizes.get(frontend.name) if frontend else None
        if cap is not None:
            body_state.max_body_size = min(body_state.max_body_size, cap)
        return self._initial_route(method, path)

    def _drain_short_circuit(self, request: Request) -> None:
        """Mark an unread body for bounded draining after the response.

        Authentication and routing rejections must not preload an upload. The
        connection task drains the wire framing after writing the response.
        Marking the body as streaming also prevents keep-alive reuse when the
        bounded drain cannot finish.
        """
        body_state = request._body_state
        if body_state is None or body_state.loaded:
            return
        body_state.drain_attempted = True
        body_state.streaming = True
        state = getattr(request.state, "gateway_state", None)
        if state is not None:
            state["drain_after_response"] = True
        body_state.state.content_length = _declared_content_length(request.headers)

    def _reject_declared_body(self, request: Request) -> Response | None:
        """Reject a declared over-cap body without reading it into memory."""
        body_state = request._body_state
        if body_state is None:
            return None
        length = _declared_content_length(request.headers)
        if length is None or length <= body_state.max_body_size:
            return None
        body_state.state.content_length = length
        return json_error(413, "Request body too large")

    async def _route_request(
        self, request: Request, context: Any | None = None
    ) -> HttpResponse:
        """Match the current public path and dispatch to its child app."""
        state = getattr(request.state, "gateway_state", None)
        if state is None:
            state = {}
            request.state.gateway_state = state  # ty: ignore[unresolved-attribute]
        hook = self._activity_hook
        if hook is not None:
            hook()
        if self._metadata is not None:
            response = await self._metadata(request)
            if response is not None:
                self._drain_short_circuit(request)
                return response
        frontend = self.frontend_registry.match(request.path)
        if frontend is None:
            self._drain_short_circuit(request)
            return json_error(404, "Not Found")
        if not frontend.enabled:
            self._drain_short_circuit(request)
            return json_error(404, f"frontend {frontend.name!r} is disabled")
        if frontend.name == "admin" and request.path == frontend.path:
            location = frontend.path + "/"
            if request.query_string:
                location += "?" + request.query_string
            self._drain_short_circuit(request)
            return Response(status_code=308, headers={"Location": location})
        if (
            frontend.name == "openapi"
            and request.path == frontend.path + OAUTH2_REDIRECT_PATH
        ):
            self._drain_short_circuit(request)
            return Response(
                oauth2_redirect_html(), content_type="text/html; charset=utf-8"
            )

        rejection = None
        if frontend.name != "admin":
            rejection = await authenticate_request(
                request,
                tokens=self._tokens,
                principal_resolver=self._principal_resolver,
                challenge=self._challenge,
            )
        if rejection is None:
            rejection = self._reject_declared_body(request)
        if rejection is not None:
            self._drain_short_circuit(request)
            return rejection
        child = self._child(frontend.name)
        if child is None:
            self._drain_short_circuit(request)
            return json_error(503, f"frontend {frontend.name!r} is unavailable")
        child_path = request.path[len(frontend.path) :] or "/"
        child_request = request._for_mount(
            child,
            child_path,
            request.root_path.rstrip("/") + frontend.path,
        )
        child_request.raw_path = _strip_raw_prefix(
            request.raw_path, frontend.path, child_path
        )
        request.state.frontend = frontend.name  # ty: ignore[unresolved-attribute]
        child_request.state.frontend = frontend.name  # ty: ignore[unresolved-attribute]
        child_request.state.gateway_state = state  # ty: ignore[unresolved-attribute]
        return await self._dispatch_child(child, child_request, context, state)

    async def _dispatch_child(
        self, child: App, request: Request, context: Any | None, state: dict[str, Any]
    ) -> HttpResponse:
        """Dispatch through a child while retaining streams before after-hooks."""
        if context is None:
            context = _DispatchContext()
        context.entries.append((child, request))
        response = await child._route_request(request, context)
        self._track_stream(state, response)
        response = await child._run_after_hooks(request, response)
        self._track_stream(state, response)
        return response

    @staticmethod
    def _track_stream(state: dict[str, Any], response: HttpResponse) -> None:
        """Share one background cleanup task between writer and finalizer.

        Registration happens before after-request hooks can replace a stream.
        The native writer and the connection finalizer may both call cleanup
        after cancellation; they await the same task rather than running the
        producer's callback twice. No user generator is started for cleanup.
        """
        if not isinstance(response, StreamingResponse):
            return
        records = state.setdefault("stream_cleanups", {})
        if id(response) in records:
            return
        original_background = response.background

        async def run_background() -> None:
            if original_background is not None:
                result = original_background()
                if inspect.isawaitable(result):
                    await result

        task: asyncio.Task[None] | None = None

        async def cleanup() -> None:
            nonlocal task
            if task is None:
                task = asyncio.create_task(run_background())
            # Cancellation of one caller must not cancel the shared producer
            # cleanup before the connection finalizer can await it.
            await asyncio.shield(task)

        response.background = cleanup
        records[id(response)] = (response, cleanup, lambda: task)

    def _initial_route(self, method: str, path: str) -> Any:
        """Resolve body/disconnect policy through the current public frontend."""
        frontend = self._frontend(path)
        if frontend is None:
            return None
        child = self._child(frontend.name)
        if child is None:
            return None
        child_path = path[len(frontend.path) :] or "/"
        return child._initial_route(method, child_path)

    async def _dispatch(self, request: Request, context: Any | None = None):
        """Copy connection-owned state and retain the final response."""
        state = _CONNECTION_STATE.get()
        if state is not None:
            request.state.gateway_state = state  # ty: ignore[unresolved-attribute]
        if state is None:
            return await super()._dispatch(request, context)
        if context is None:
            context = _DispatchContext()
        context.entries.append((self, request))
        response = await self._route_request(request, context)
        self._track_stream(state, response)
        response = await self._run_after_hooks(request, response)
        self._track_stream(state, response)
        state["final_response"] = response
        return response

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
        *,
        body_source=None,
        body_state=None,
        disconnect_on_eof=False,
        disconnect_check_interval=0.1,
        disconnect_cleanup_timeout=1.0,
    ) -> bool:
        """Own cap selection, activity accounting, and rejection draining.

        This runs in the connection task. Activity accounting covers response
        writing as well as dispatch, and stream-rejection state is not hidden
        in a dispatch child task's ``ContextVar``. Streaming response cleanup
        remains owned by the response producer's background callback.
        """
        counter = self._active_requests() if self._active_requests is not None else None
        if counter is not None:
            counter.__enter__()
        state: dict[str, Any] = {}
        token = _CONNECTION_STATE.set(state)
        try:
            if body_state is not None:
                route = self.prepare_request(method, path, body_state)
                body_state.preload_required = route is None or not route.stream_body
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
                body_source=body_source,
                body_state=body_state,
                disconnect_on_eof=disconnect_on_eof,
                disconnect_check_interval=disconnect_check_interval,
                disconnect_cleanup_timeout=disconnect_cleanup_timeout,
            )
        finally:
            _CONNECTION_STATE.reset(token)
            try:
                if body_state is not None:
                    await self._finish_request_body(
                        body_state,
                        headers,
                        reader,
                        state,
                        disconnect_cleanup_timeout,
                    )
            finally:
                if counter is not None:
                    counter.__exit__(None, None, None)

    async def _finish_request_body(
        self,
        body_state: Any,
        headers: Any,
        reader: asyncio.StreamReader | None,
        state: dict[str, Any],
        cleanup_timeout: float,
    ) -> None:
        """Clean up abandoned streams and drain a rejected request body."""
        try:
            for _response, cleanup_callback, task_getter in state.get(
                "stream_cleanups", {}
            ).values():
                task = task_getter()
                if task is not None and task.done():
                    # The native writer already ran and finished this exact
                    # shared cleanup. Calling it again cannot make it idempotent
                    # if the producer installed a new callback after tracking.
                    continue
                cleanup = _StreamingCleanup(max(0.0, cleanup_timeout))
                try:
                    await cleanup.run(cleanup_callback(), "abandoned stream background")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Abandoned stream cleanup failed", exc_info=True)
        finally:
            should_drain = reader is not None and (
                state.get("drain_after_response", False)
                or body_state.state.pending_chunk_size is not None
            )
            if state.get("stream_body_rejected", False) and reader is not None:
                # A mounted OpenAPI handler rejected its stream in the dispatch
                # child.  The connection task owns the socket and consumes the
                # HTTP frames, leaving socket closure to the normal finalizer.
                await _drain_rejected_stream(reader, body_state)
            elif should_drain and reader is not None:
                pending = body_state.state.pending_chunk_size
                try:
                    await _drain_unread_body(
                        reader,
                        headers,
                        body_state.state,
                        body_state.max_body_size,
                    )
                finally:
                    if pending is not None:
                        body_state.state.pending_chunk_size = None

    async def _send_error_and_close(
        self, writer, response, reader=None, exc=None, state=None
    ) -> None:
        """Preserve the OpenAPI envelope and record native rejection draining."""
        if getattr(response, "status_code", None) == 413:
            response.body = b'{"detail":"Request body too large"}'
            response.headers["Content-Type"] = "application/json"
        await super()._send_error_and_close(writer, response, reader, exc, state)
        if (
            state is not None
            and isinstance(exc, HTTPException)
            and exc.status_code == 413
        ):
            # The native error path has already attempted to drain the pending frame.
            state.pending_chunk_size = None


def _declared_content_length(headers: Any) -> int | None:
    """Return a valid declared length for cap checks and drain accounting."""
    value = headers.get("content-length")
    if value is None or not (value.isascii() and value.isdigit()):
        return None
    try:
        return int(value.lstrip("0") or "0")
    except ValueError:
        return None


async def _drain_unread_body(
    reader: asyncio.StreamReader,
    headers: Any,
    state: Any,
    max_body_size: int,
) -> None:
    """Drain one unread request body within the native rejection budgets."""
    length = state.content_length
    chunked = headers.get("transfer-encoding", "").lower() == "chunked"
    try:
        if length is not None:
            remaining = max(0, length - state.bytes_received)
            if remaining > 0:
                await asyncio.wait_for(
                    _discard_exact(reader, remaining), timeout=_REJECT_DRAIN_TIMEOUT
                )
        elif chunked:
            budget = _REJECT_DRAIN_FACTOR * max_body_size
            if budget <= 0:
                return
            await asyncio.wait_for(
                _drain_chunked_frames(reader, state.pending_chunk_size or 0, budget),
                timeout=_REJECT_DRAIN_TIMEOUT,
            )
    except (
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        OSError,
        ValueError,
        HTTPException,
    ):
        pass


_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]+")


async def _discard_exact(reader: asyncio.StreamReader, length: int) -> bool:
    """Discard exactly *length* bytes; return false on premature EOF."""
    remaining = length
    while remaining:
        chunk = await reader.read(min(65536, remaining))
        if not chunk:
            return False
        remaining -= len(chunk)
    return True


async def _drain_chunked_frames(
    reader: asyncio.StreamReader, pending_size: int, budget: int
) -> None:
    """Discard a rejected chunked body using the vendored bounded parser."""
    await _discard_chunked(reader, pending_size, budget)


def _strip_raw_prefix(raw_path: str, prefix: str, decoded_remainder: str) -> str:
    """Strip a public prefix from a raw target without cutting UTF-8 incorrectly."""
    encoded = prefix.encode("utf-8")
    raw = raw_path.encode("latin-1")
    if raw.startswith(encoded):
        return (raw[len(encoded) :] or b"/").decode("latin-1")
    return decoded_remainder


def protected_resource_metadata(
    request: Request,
    *,
    registry: FrontendRegistry,
    enabled: bool,
    socket_path: str | None,
    server_url: str | None,
    host: str,
    port: int,
    oauth_issuer: str | None,
    oauth_scopes: Any | None,
) -> HttpResponse | None:
    """Answer the current RFC 9728 metadata route when authentication is on."""
    if not enabled:
        return None
    if socket_path is not None and server_url is None:
        return None
    mcp = registry.get("mcp")
    expected = "/.well-known/oauth-protected-resource" + mcp.path
    if request.path != expected:
        return None
    if not mcp.enabled:
        return json_error(404, "frontend 'mcp' is disabled")
    resource = server_url or f"http://{host}:{port}{mcp.path}"
    if not server_url and host in {"0.0.0.0", "::", "[::]", ""}:
        logger.warning(
            "OAuth protected-resource metadata advertises an unreachable bind "
            "address; set --server-url to the public URL",
            resource=resource,
        )
    issuer = oauth_issuer or (resource.rsplit(mcp.path, 1)[0] or resource)
    metadata: dict[str, Any] = {
        "resource": resource,
        "authorization_servers": [issuer],
        "bearer_methods_supported": ["header"],
    }
    if oauth_issuer is not None:
        if oauth_scopes:
            metadata["scopes_supported"] = list(oauth_scopes)
    else:
        metadata["scopes_supported"] = ["mcp"]
    return JSONResponse(
        metadata,
        headers={"Cache-Control": "public, max-age=3600"},
    )


__all__ = ["NativeGatewayApp", "protected_resource_metadata"]
