"""Native MCP server construction for :class:`RouteTable`.

This adapter keeps ToolRegistry authorization, execution, logging and session
behavior while emitting plain MCP wire mappings through zerodep ``mcp_server``.
It does not import the official MCP SDK; existing SDK stdio/client paths remain
separate until their own migration is proven.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import hashlib
import json
import threading
import time
import traceback
import weakref
from collections import deque
from collections.abc import Mapping
from typing import Any, Literal

from ..._vendor.structlog import get_logger
from ..._vendor_loader import import_vendored_module
from ...argument_validation import (
    ArgumentValidationError,
)
from ...environments.route import RouteAdmissionError
from ...execution import RouteTimeout, execute_route
from ...isolation import (
    BUSY_ERROR_CODE,
    ClientBusyTimeout,
    ClientLimiter,
    operator_refusal,
    policy_refusal,
    principal_key,
    record_refused_call,
)
from ...keystore import bearer_credential
from ...scoped_discovery import (
    DISCOVERY_TOOL_NAME,
    filter_discovery_result,
    refusing_target,
)
from ...session import (
    SessionContext,
    SessionManager,
    session_context_var,
)
from ._native_helpers import (
    DEFAULT_TOOLS_LIST_CACHE_SCOPE,
    DEFAULT_TOOLS_LIST_TTL_MS,
    _json_default,
    _log_attributed_call,
    _resolve_server_info,
    _serialize_result,
    make_mcp_prepare,
)

mcp_server = import_vendored_module("mcp_server", ("httpserver", "jsonrpc", "sse"))
MCPError = mcp_server.MCPError
MCPServer = mcp_server.MCPServer
RequestContext = mcp_server.RequestContext
INVALID_PARAMS = mcp_server.INVALID_PARAMS

logger = get_logger()
_STDIO_SESSION_KEY = "stdio-singleton"
_transport_session_var: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "native_transport_session", default=None
)
_ANNOTATION_NAMES = {
    "read_only_hint": "readOnlyHint",
    "destructive_hint": "destructiveHint",
    "idempotent_hint": "idempotentHint",
    "open_world_hint": "openWorldHint",
}


def _protocol_error(code: int, message: str) -> MCPError:
    """Create a native JSON-RPC protocol error."""
    return MCPError(code, message)


def _wire_value(value: Any) -> Any:
    """Convert SDK-shaped or core values to plain JSON wire values."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _wire_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_value(item) for item in value]
    if hasattr(value, "model_dump"):
        return _wire_value(value.model_dump(by_alias=True, exclude_none=True))
    if hasattr(value, "dict"):
        return _wire_value(value.dict(by_alias=True, exclude_none=True))
    return _json_default(value)


def _tool_annotations(hints: Mapping[str, bool]) -> dict[str, Any] | None:
    """Convert resolved execution hints to MCP wire annotations."""
    values = {
        wire: hints[core]
        for core, wire in _ANNOTATION_NAMES.items()
        if hints.get(core) is not None
    }
    return values or None


def _tool_definition(route: Any) -> dict[str, Any]:
    """Build one tool definition without official SDK model objects."""
    definition: dict[str, Any] = {
        "name": route.tool_name,
        "description": route.description or "",
        "inputSchema": _wire_value(route.served_parameters_schema),
    }
    if route.output_schema is not None:
        definition["outputSchema"] = _wire_value(route.output_schema)
    if route.title is not None:
        definition["title"] = route.title
    annotations = _tool_annotations(route.served_execution_hints)
    if annotations is not None:
        definition["annotations"] = annotations
    return definition


def _content_blocks(result: Any) -> tuple[list[dict[str, Any]], bool]:
    """Convert a tool result to MCP content mappings and multimodality flag."""
    try:
        from toolregistry.llm.content_blocks import is_content_block_list
    except ImportError:

        def is_content_block_list(value: Any) -> bool:
            return False

    if not (isinstance(result, list) and is_content_block_list(result)):
        return [{"type": "text", "text": _serialize_result(result)}], False
    content: list[dict[str, Any]] = []
    for block in result:
        kind = block["type"]
        if kind == "text":
            content.append({"type": "text", "text": block["text"]})
        elif kind == "image":
            source = block["source"]
            item = {
                "type": "image",
                "data": source["data"],
                "mimeType": source.get("mimeType", source.get("media_type")),
            }
            content.append(
                {key: value for key, value in item.items() if value is not None}
            )
        elif kind == "audio":
            item = {"type": "audio", "data": block["data"]}
            mime = block.get("mimeType", block.get("media_type"))
            if mime is not None:
                item["mimeType"] = mime
            content.append(item)
        elif kind == "resource_link":
            item = {
                "type": "resource_link",
                "uri": block["uri"],
                "name": block["name"],
            }
            mime = block.get("mimeType", block.get("media_type"))
            if mime is not None:
                item["mimeType"] = mime
            content.append(item)
        elif kind == "resource":
            content.append(
                {"type": "resource", "resource": _wire_value(block["resource"])}
            )
        else:
            logger.warning("Unhandled content block type; using text", block_type=kind)
            content.append(
                {
                    "type": "text",
                    "text": json.dumps(
                        block, ensure_ascii=False, default=_json_default
                    ),
                }
            )
    return content or [{"type": "text", "text": _serialize_result(result)}], True


def extract_http_session_owner(
    request: Any, principal_resolver: Any | None = None
) -> Any:
    """Return a stable session owner without retaining the raw bearer token.

    Authenticated requests use the principal accounting identity.  In the
    absence of a resolver, a credential fingerprint prevents two static tokens
    from sharing one MCP session while avoiding raw-secret retention.
    """
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        return ("principal", principal_key(principal))
    if principal_resolver is not None:
        # A resolver-backed frontend must authenticate before creating a
        # stateful session.  Never fall back to a shared anonymous owner or a
        # client port, which changes between initialize and later requests.
        raise _protocol_error(INVALID_PARAMS, "Authentication is required")
    credential = bearer_credential(getattr(request, "headers", None))
    if credential:
        digest = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        return ("credential", digest)
    return ("anonymous",)


def _session_owner_factory(principal_resolver: Any | None) -> Any:
    """Bind the owner policy to the server's authentication configuration."""
    if principal_resolver is None:
        return extract_http_session_owner

    def owner(request: Any) -> Any:
        return extract_http_session_owner(request, principal_resolver)

    return owner


class _NativeStreamableHTTPServer(mcp_server.StreamableHTTPServer):
    """Release ToolRegistry state when vendored initialization fails."""

    def _cleanup_removed_session(self, session: Any) -> None:
        if self._http_sessions.get(session.id) is not session:
            self.server._remove_transport_session_context(session)

    def _post_gate_error(
        self, session: Any, decoded: Mapping[str, Any], creating: bool
    ) -> Any:
        response = super()._post_gate_error(session, decoded, creating)
        self._cleanup_removed_session(session)
        return response

    def _finish_initialize(self, session: Any, response: Any) -> Any | None:
        result = super()._finish_initialize(session, response)
        self._cleanup_removed_session(session)
        return result


class _NativeLegacySSEServer(mcp_server.LegacySSEServer):
    """Close the dispatcher after shutdown when legacy SSE is standalone."""

    async def handle_sse(self, request: Any) -> Any:
        try:
            return await super().handle_sse(request)
        except MCPError as exc:
            return mcp_server._http_error(None, exc.code, exc.message, data=exc.data)

    async def shutdown(self) -> None:
        try:
            await super().shutdown()
        finally:
            has_streamable_http = any(
                hasattr(transport, "_http_sessions")
                for transport in self.server._native_transports
            )
            if not has_streamable_http:
                await self.server.aclose()


class NativeMCPServer(MCPServer):
    """MCP dispatcher with ToolRegistry session and notification ownership."""

    def __init__(
        self, *args: Any, session_manager: SessionManager, **kwargs: Any
    ) -> None:
        self.session_manager = session_manager
        self._route_table: Any | None = None
        self._route_change_listener: Any | None = None
        self._native_transports: weakref.WeakSet[Any] = weakref.WeakSet()
        self._session_contexts: dict[str, tuple[Any, SessionContext]] = {}
        self._context_finalizers: dict[Any, weakref.finalize] = {}
        self._session_owner_factory = extract_http_session_owner
        super().__init__(*args, **kwargs)

    def _context(self, message: Mapping[str, Any], **kwargs: Any) -> RequestContext:
        """Attach the owner-checked transport session omitted by HTTP dispatch."""
        if kwargs.get("session") is None:
            kwargs["session"] = _transport_session_var.get()
        return super()._context(message, **kwargs)

    async def _handle_session_message(
        self, session: Any, message: Mapping[str, Any], **kwargs: Any
    ) -> tuple[dict[str, Any] | None, bool]:
        """Preserve transport identity while vendored code dispatches a call."""
        token = _transport_session_var.set(session)
        try:
            return await super()._handle_session_message(session, message, **kwargs)
        finally:
            _transport_session_var.reset(token)

    def _capabilities(self, *, modern: bool) -> dict[str, Any]:
        """Advertise tool changes for handshake and modern subscriptions."""
        capabilities = super()._capabilities(modern=modern)
        if self.list_tools is not None or "tools/list" in self._handlers:
            capabilities.setdefault("tools", {})["listChanged"] = True
        return capabilities

    def register_native_transport(self, transport: Any) -> Any:
        """Track a transport for route-change notifications and cleanup."""
        self._native_transports.add(transport)
        return transport

    def create_stdio_transport(self, *, modern: bool = False, **kwargs: Any) -> Any:
        """Create a native stdio transport bound to this dispatcher."""
        if self._closed:
            raise RuntimeError("MCP server is closed")
        return self.register_native_transport(
            mcp_server.StdioServer(self, modern=modern, **kwargs)
        )

    def create_streamable_http_transport(self, **kwargs: Any) -> Any:
        """Create a streamable HTTP transport with internal root path."""
        if self._closed:
            raise RuntimeError("MCP server is closed")
        kwargs.setdefault("path", "/")
        kwargs.setdefault("session_owner", self._session_owner_factory)
        transport = _NativeStreamableHTTPServer(self, **kwargs)
        return self.register_native_transport(transport)

    def create_legacy_sse_app(self, **kwargs: Any) -> Any:
        """Build an App whose SSE endpoint advertises the current public path."""
        if self._closed:
            raise RuntimeError("MCP server is closed")
        from ..._vendor.httpserver import App

        public_path_provider = kwargs.pop("public_path_provider")
        kwargs.setdefault("path", "/")
        kwargs.setdefault("session_owner", self._session_owner_factory)
        transport = _NativeLegacySSEServer(self, **kwargs)
        self.register_native_transport(transport)
        app = App()

        async def handle_sse(request: Any) -> Any:
            public = public_path_provider().rstrip("/")
            # Clone only the per-request path configuration.  The session map,
            # dispatcher, owner policy, and shutdown state remain shared, while
            # concurrent streams never mutate a shared messages_path.
            scoped = copy.copy(transport)
            scoped.messages_path = f"{public}/messages/"
            return await scoped.handle_sse(request)

        app.get("/")(handle_sse)
        app.route("/messages/", methods=["DELETE"])(transport.handle_message)
        app.route(
            "/messages/",
            methods=["POST"],
            disconnect_on_eof=True,
            disconnect_check_interval=0.05,
        )(transport.handle_message)
        app.on_shutdown(transport.shutdown)
        app._native_transport = transport  # ty: ignore[unresolved-attribute]
        return app

    @staticmethod
    def _is_stateless_request(context: RequestContext) -> bool:
        return (
            context.protocol_version in mcp_server.MODERN_PROTOCOL_VERSIONS
            and not context.session_id
            and context.session is None
        )

    @staticmethod
    def _stateless_session_key(context: RequestContext) -> Any:
        return ("modern-request", id(context))

    async def _dispatch_request(
        self,
        context: RequestContext,
        *,
        allowed_versions: tuple[str, ...] | None = None,
    ) -> Any:
        """Scope modern stateless ToolRegistry state to one dispatch."""
        try:
            return await super()._dispatch_request(
                context, allowed_versions=allowed_versions
            )
        finally:
            if self._is_stateless_request(context):
                self.session_manager.remove_session(
                    self._stateless_session_key(context)
                )

    def session_context(self, context: RequestContext) -> SessionContext:
        """Return stable ToolRegistry session state for one native request."""
        request = context.request
        if self._is_stateless_request(context):
            key = self._stateless_session_key(context)
            transport_name = "streamable-http" if request is not None else "stdio"

            def stateless_factory() -> SessionContext:
                return SessionContext(
                    session_id=SessionManager.new_session_id(),
                    transport=transport_name,
                )

            return self.session_manager.get_or_create(key, stateless_factory)

        session_id = context.session_id or _STDIO_SESSION_KEY
        key: Any
        if context.session is not None:
            key = id(context.session)
        elif request is None:
            key = ("dispatch", session_id) if context.session_id else _STDIO_SESSION_KEY
        else:
            key = ("http", session_id)
        if request is None:
            transport_name = "stdio"
        else:
            headers = getattr(request, "headers", {})
            transport_name = (
                "streamable-http" if headers.get("mcp-session-id") else "sse"
            )
        tracked = self._session_contexts.get(session_id)
        if tracked is not None and tracked[0] == key:
            return tracked[1]

        def factory() -> SessionContext:
            return SessionContext(
                session_id=SessionManager.new_session_id(),
                transport=transport_name,
            )

        ctx = self.session_manager.get_or_create(key, factory)
        self._session_contexts[session_id] = (key, ctx)
        if context.session is not None and request is not None:
            self.session_manager.register_finalizer(context.session, key)
            previous = self._context_finalizers.pop(key, None)
            if previous is not None:
                previous.detach()
            self._context_finalizers[key] = weakref.finalize(
                context.session, self._finalize_context, session_id, key, id(ctx)
            )
        return ctx

    def _finalize_context(self, session_id: str, key: Any, context_id: int) -> None:
        """Drop lookup state only for the exact collected context generation."""
        tracked = self._session_contexts.get(session_id)
        if tracked is not None and tracked[0] == key and id(tracked[1]) == context_id:
            self._session_contexts.pop(session_id, None)
            self._context_finalizers.pop(key, None)

    def _remove_transport_session_context(self, session: Any) -> None:
        """Remove state only if it still belongs to this transport object."""
        session_id = getattr(session, "id", None)
        tracked = self._session_contexts.get(session_id)
        if tracked is not None and tracked[0] == id(session):
            self.remove_session_context(session_id)

    def _cancel_session_work(
        self, session: Any, *, graceful_subscriptions: bool = False
    ) -> None:
        """Mirror vendored transport termination into ToolRegistry cleanup."""
        super()._cancel_session_work(
            session, graceful_subscriptions=graceful_subscriptions
        )
        self._remove_transport_session_context(session)

    def remove_session_context(self, session_id: str | None) -> None:
        """Release ToolRegistry state when a native transport session ends."""
        if not session_id:
            return
        tracked = self._session_contexts.pop(session_id, None)
        if tracked is not None:
            key = tracked[0]
            finalizer = self._context_finalizers.pop(key, None)
            if finalizer is not None:
                finalizer.detach()
            self.session_manager.remove_session(key)

    def terminate_session(self, session_id: str, *, owner: Any = None) -> bool:
        """Terminate an owner-matched dispatcher or HTTP transport session."""
        terminated = super().terminate_session(session_id, owner=owner)
        # super() already routes dispatcher cleanup through our exact-object
        # hook.  Do not remove by ID again: a reused ID may belong to another
        # owner or transport.
        for transport in list(self._native_transports):
            sessions = getattr(transport, "_http_sessions", None)
            if sessions is None:
                sessions = getattr(transport, "_sessions", None)
            if sessions is None:
                continue
            session = sessions.get(session_id)
            if session is None or session.owner != owner:
                continue
            sessions.pop(session_id, None)
            self._cancel_session_work(session)
            mcp_server._close_queue(session.queue)
            terminated = True
        return terminated

    async def notify_route_change(self) -> None:
        """Publish a tool-list change to modern streams and handshake sessions."""
        notification = {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
        }
        if self.subscription_bus is not None:
            await self.subscription_bus.publish(notification)
        for session_id, session in list(self._sessions.items()):
            try:
                await self.notify_session(session_id, notification, owner=session.owner)
            except Exception:
                logger.warning("failed to notify MCP session", exc_info=True)
        for transport in list(self._native_transports):
            sessions = getattr(transport, "_http_sessions", None)
            if sessions is None:
                sessions = getattr(transport, "_sessions", None)
            if not sessions:
                continue
            for session_id, session in list(sessions.items()):
                owner = session.owner
                notify = getattr(transport, "notify_session", None)
                if notify is None:
                    continue
                try:
                    await notify(session_id, notification, owner=owner)
                except Exception:
                    logger.warning("failed to notify MCP session", exc_info=True)

    async def aclose(self) -> None:
        """Close dispatcher and release all ToolRegistry session state."""
        try:
            await super().aclose()
        finally:
            listener = self._route_change_listener
            self._route_change_listener = None
            if listener is not None and self._route_table is not None:
                with contextlib.suppress(ValueError):
                    self._route_table.remove_listener(listener)
            self._route_table = None
            for finalizer in list(self._context_finalizers.values()):
                finalizer.detach()
            self._context_finalizers.clear()
            for session_id in list(self._session_contexts):
                self.remove_session_context(session_id)


def _enabled_route(route_table: Any, tool_name: str) -> Any:
    """Return an enabled route or raise the public protocol error."""
    route = route_table.get_route(tool_name)
    if route is None:
        raise _protocol_error(INVALID_PARAMS, f"Tool '{tool_name}' not found")
    if not route.enabled:
        reason = route.disable_reason or "unknown reason"
        raise _protocol_error(
            INVALID_PARAMS, f"Tool '{tool_name}' is disabled: {reason}"
        )
    return route


async def _request_principal(
    context: RequestContext,
    principal_resolver: Any | None,
    refuse_operator_token: bool,
) -> Any:
    """Resolve the request credential and enforce operator-token policy."""
    if principal_resolver is None:
        return None
    request = context.request
    credential = bearer_credential(getattr(request, "headers", None))
    principal = await asyncio.to_thread(principal_resolver.resolve, credential)
    if refuse_operator_token:
        message = operator_refusal(principal, allow_operator=False)
        if message is not None:
            raise _protocol_error(INVALID_PARAMS, message)
    return principal


async def _authorize_call(
    route_table: Any,
    route: Any,
    tool_name: str,
    arguments: Mapping[str, Any],
    principal_resolver: Any | None,
    principal: Any,
) -> None:
    """Enforce route, deferred-target, and process-policy authorization."""
    if principal_resolver is not None and not principal_resolver.allows_route(
        principal, route
    ):
        raise _protocol_error(
            INVALID_PARAMS,
            f"Tool '{tool_name}' is not permitted for this credential",
        )
    target = refusing_target(
        tool_name,
        arguments,
        route_table.registry,
        principal_resolver,
        principal,
    )
    if target is not None:
        raise _protocol_error(
            INVALID_PARAMS,
            f"Tool '{target}' is not permitted for this credential",
        )
    policy_message = await policy_refusal(route_table.registry, route, arguments)
    if policy_message is not None:
        raise _protocol_error(INVALID_PARAMS, policy_message)


def _record_denied_call(
    route_table: Any,
    tool_name: str,
    principal: Any,
    started: float,
    exc: MCPError,
) -> None:
    """Log and persist one authorization refusal."""
    _log_attributed_call(tool_name, principal, "denied", started, reason=str(exc))
    record_refused_call(
        route_table.registry,
        tool_name,
        principal=principal,
        outcome="denied",
        reason=str(exc),
        duration_ms=(time.monotonic() - started) * 1000,
    )


def _tool_response(
    route: Any,
    tool_name: str,
    result: Any,
    principal_resolver: Any | None,
    principal: Any,
) -> dict[str, Any]:
    """Serialize one successful tool result to its MCP wire mapping."""
    if tool_name == DISCOVERY_TOOL_NAME:
        result = filter_discovery_result(result, principal_resolver, principal)
    content, multimodal = _content_blocks(result)
    structured = (
        _wire_value(result)
        if route.output_schema and isinstance(result, (dict, list)) and not multimodal
        else None
    )
    response: dict[str, Any] = {"content": content, "isError": False}
    if structured is not None:
        response["structuredContent"] = structured
    return response


def _validation_error_response(exc: ArgumentValidationError) -> dict[str, Any]:
    """Return the LLM-visible argument validation error."""
    return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def _timeout_error_response(tool_name: str, exc: RouteTimeout) -> dict[str, Any]:
    """Return the LLM-visible timeout error."""
    return {
        "content": [
            {
                "type": "text",
                "text": f"Tool '{tool_name}' timed out after {exc.timeout:g}s",
            }
        ],
        "isError": True,
    }


def _execution_error_response(tool_name: str) -> dict[str, Any]:
    """Return a stable error without leaking handler exception details."""
    logger.error(
        "Tool execution failed", tool=tool_name, exception=traceback.format_exc()
    )
    return {
        "content": [{"type": "text", "text": f"Tool '{tool_name}' execution failed"}],
        "isError": True,
    }


@contextlib.asynccontextmanager
async def _progress_observer(server, context, tool_name):
    token = context.meta.get("progressToken")
    if (
        not isinstance(token, (str, int))
        or isinstance(token, bool)
        or context.session_id is None
        or context.session is None
        or tool_name == DISCOVERY_TOOL_NAME
    ):
        yield None
        return
    pending = deque(maxlen=64)
    lock = threading.Lock()
    finished = asyncio.Event()

    def observe(report):
        if getattr(report, "kind", "progress") != "progress":
            return
        if report.fraction is None:
            return
        with lock:
            pending.append(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": report.fraction,
                        "total": 1,
                        "message": report.message,
                    },
                }
            )

    async def publish():
        while True:
            with lock:
                batch = list(pending)
                pending.clear()
            for notification in batch:
                await _deliver_progress(server, context, notification)
            if finished.is_set():
                with lock:
                    if not pending:
                        return
            await asyncio.sleep(0.01)

    publisher = asyncio.create_task(publish())
    try:
        yield observe
    finally:
        finished.set()
        try:
            await asyncio.wait_for(publisher, timeout=1)
        except Exception:
            logger.warning("MCP progress delivery failed", exc_info=True)


async def _deliver_progress(server, context, notification):
    owner = context.session.owner
    if await server.notify_session(context.session_id, notification, owner=owner):
        return
    for transport in server._native_transports:
        if await transport.notify_session(
            context.session_id, notification, owner=owner
        ):
            return


def create_native_mcp_server(
    route_table: Any,
    name: str = "ToolRegistry-Server",
    *,
    list_tools_ttl_ms: int | None = None,
    list_tools_cache_scope: Literal["public", "private"] | None = None,
    version: str | None = None,
    instructions: str | None = None,
    principal_resolver: Any | None = None,
    refuse_operator_token: bool = False,
    client_limiter: ClientLimiter | None = None,
    session_manager: SessionManager | None = None,
    tool_timeout: float | None = None,
) -> NativeMCPServer:
    """Create a native MCP dispatcher backed by a live RouteTable."""
    sessions = session_manager or SessionManager()
    subscription_bus = mcp_server.InMemorySubscriptionBus()
    version, instructions = _resolve_server_info(route_table, version, instructions)
    ttl = DEFAULT_TOOLS_LIST_TTL_MS if list_tools_ttl_ms is None else list_tools_ttl_ms
    cache_scope = (
        DEFAULT_TOOLS_LIST_CACHE_SCOPE
        if list_tools_cache_scope is None
        else list_tools_cache_scope
    )

    async def principal_for(context: RequestContext) -> Any:
        return await _request_principal(
            context, principal_resolver, refuse_operator_token
        )

    async def list_tools(
        context: RequestContext, params: Mapping[str, Any]
    ) -> dict[str, Any]:
        del params
        principal = await principal_for(context)
        routes = route_table.list_routes(enabled_only=True, include_deferred=False)
        if principal_resolver is not None:
            routes = principal_resolver.filter_routes(principal, routes)
        return {
            "tools": [_tool_definition(route) for route in routes],
            "ttlMs": ttl,
            "cacheScope": cache_scope,
        }

    async def call_tool(
        context: RequestContext, tool_name: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        route = _enabled_route(route_table, tool_name)
        principal = await principal_for(context)
        started = time.monotonic()
        arguments = dict(arguments)
        try:
            await _authorize_call(
                route_table, route, tool_name, arguments, principal_resolver, principal
            )
        except MCPError as exc:
            _record_denied_call(route_table, tool_name, principal, started, exc)
            raise

        session_ctx = server.session_context(context)
        token = session_context_var.set(session_ctx)
        try:
            try:
                async with _progress_observer(server, context, tool_name) as observe:
                    execution = await execute_route(
                        route,
                        arguments,
                        registry=route_table.registry,
                        tool_name=tool_name,
                        principal=principal,
                        session_ctx=session_ctx,
                        sessions=sessions,
                        limiter=client_limiter,
                        timeout=tool_timeout,
                        prepare=make_mcp_prepare(route, route_table.registry),
                        on_progress=observe,
                    )
                return _tool_response(
                    route, tool_name, execution.result, principal_resolver, principal
                )
            except ArgumentValidationError as exc:
                return _validation_error_response(exc)
            except ClientBusyTimeout as exc:
                raise _protocol_error(BUSY_ERROR_CODE, str(exc)) from exc
            except MCPError:
                raise
            except RouteAdmissionError as exc:
                logger.warning(
                    "Environment route admission failed",
                    tool=tool_name,
                    code=exc.code,
                    reason=exc.message,
                )
                return {
                    "content": [{"type": "text", "text": exc.mcp_text()}],
                    "isError": True,
                }
            except RouteTimeout as exc:
                return _timeout_error_response(tool_name, exc)
            except Exception:
                return _execution_error_response(tool_name)
        finally:
            session_context_var.reset(token)

    server = NativeMCPServer(
        name,
        version=version,
        instructions=instructions,
        list_tools=list_tools,
        call_tool=call_tool,
        get_tool_input_schema=lambda tool_name: (
            _enabled_route(route_table, tool_name).served_parameters_schema
        ),
        subscription_bus=subscription_bus,
        session_manager=sessions,
    )

    def on_route_change(tool_name: str, event: str) -> None:
        del tool_name, event
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(server.notify_route_change())
        task.add_done_callback(_consume_task)

    def _consume_task(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        with contextlib.suppress(Exception):
            task.exception()

    server._session_owner_factory = _session_owner_factory(principal_resolver)
    route_table.add_listener(on_route_change)
    server._route_table = route_table
    server._route_change_listener = on_route_change
    logger.info(f"Native MCP server {name!r} created for RouteTable")
    return server


__all__ = [
    "NativeMCPServer",
    "create_native_mcp_server",
    "extract_http_session_owner",
]
