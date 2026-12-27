"""OpenAPI app served by the vendored ``httpserver``.

This is the zero-dependency server behind the standalone
``toolregistry-server openapi`` command and the httpserver gateway backend.
The gateway composes this app with the MCP, legacy SSE, and admin frontends.

Routes:

* ``POST {route.path}`` — one per :class:`~toolregistry_server.RouteEntry`
* ``GET /tools`` — tool listing with ETag validation
* ``GET /openapi.json`` — the document from
  :func:`~toolregistry_server.adapters.openapi.spec.build_openapi_schema`
* ``GET /events`` — tool change events over Server-Sent Events
* ``GET /docs`` — Swagger UI, loaded from the CDN
* ``GET /redoc`` — ReDoc, loaded from the CDN

A tool registered after the app is built is reachable without a restart:
the route table's change listener appends one POST route to the vendored
app's plain route list.  A removed tool keeps its route and answers 503.

Example:
    ```python
    from toolregistry_server.adapters.openapi.server_app import (
        create_httpserver_app,
    )

    app = create_httpserver_app(route_table)
    app.run(host="127.0.0.1", port=8000)
    ```
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import re
import tempfile
import threading
import traceback
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from ..._vendor.httpserver import (
    _REJECT_DRAIN_TIMEOUT,
    DEFAULT_MAX_BODY_SIZE,
    App,
    HTTPException,
    Response,
    StreamingResponse,
)
from ..._vendor.structlog import get_logger
from ...argument_validation import resolve_deferred_target
from ...auth import verify_token
from ...environments.route import RouteAdmissionError
from ...execution import RouteTimeout, execute_route
from ...isolation import (
    ClientBusyTimeout,
    ClientLimiter,
    identity_header,
    policy_refusal,
    principal_key,
    record_tool_call,
)
from ...oauth.redirect import (
    OAUTH2_REDIRECT_PATH,
    OAUTH2_REDIRECT_URL,
    oauth2_redirect_html,
)
from ...regex_guard import (
    DEFAULT_REGEX_BUDGET,
    DEFAULT_REGEX_TIMEOUT,
    PatternMatcher,
    build_matcher_factory,
    log_status,
)
from ...scoped_discovery import (
    DISCOVERY_TOOL_NAME,
    filter_discovery_result,
    refusing_target,
)
from .adapter import (
    DEFAULT_MAX_SSE_SUBSCRIBERS,
    RequestValidationError,
    _validate_arguments,
    _validate_deferred_arguments,
)
from .serialisation import encode_tool_result

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...route_table import RouteTable

logger = get_logger()

#: Shared mutable rejection state for one streamed request.  The dispatch
#: child task inherits the cell from its connection task; mutating the cell
#: crosses that task boundary, while a ContextVar assignment would not.
_STREAM_BODY_REJECTED: ContextVar[list[bool] | None] = ContextVar(
    "toolregistry_stream_body_rejected", default=None
)

#: Swagger UI release served to ``/docs``.  Pinned, not a floating major
#: range: the CDN copy must be the exact asset whose integrity hash is below.
SWAGGER_UI_VERSION = "5.34.1"
SWAGGER_UI_CSS_URL = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}/swagger-ui.css"
)
SWAGGER_UI_CSS_INTEGRITY = (
    "sha384-4c3vsE5f+trhFyHrFrLM1fFGUn531NIaC7dcqEWIJdoRQJ5CkJbSuSCwXLpaS1KF"
)
SWAGGER_UI_BUNDLE_URL = (
    f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{SWAGGER_UI_VERSION}"
    "/swagger-ui-bundle.js"
)
SWAGGER_UI_BUNDLE_INTEGRITY = (
    "sha384-XFYN47VzPiDY6qPtxYKg0nqUeW/upo20xf1j2SUE7gT/i35FJB4cuS/71Iegzk8Z"
)

#: ReDoc release served to ``/redoc``.  Pinned and integrity-checked for the
#: same reason as the Swagger UI assets above.
REDOC_VERSION = "2.5.0"
REDOC_BUNDLE_URL = (
    f"https://cdn.jsdelivr.net/npm/redoc@{REDOC_VERSION}/bundles/redoc.standalone.js"
)
REDOC_BUNDLE_INTEGRITY = (
    "sha384-4vOjrBu7SuDWXcAw1qFznVLA/sKL+0l4nn+J1HY8w7cpa6twQEYuh4b0Cwuo7CyX"
)


def _json_response(data: Any, status: int = 200, headers: dict | None = None):
    """Serialize *data* the way FastAPI's ``JSONResponse`` does."""
    return Response(
        encode_tool_result(data),
        status_code=status,
        headers=headers,
        content_type="application/json",
    )


def _error(status: int, detail: Any) -> Response:
    """Build the ``{"detail": ...}`` envelope FastAPI clients expect."""
    return _json_response({"detail": detail}, status=status)


def _request_etag(route_table: RouteTable, principal_resolver: Any, request) -> str:
    """Return the ETag for one request.

    A scoped request folds a digest of its credential into the tag so two
    keys that see different tool sets cannot share a cached document.  The
    header value is a digest, never the token.
    """
    if principal_resolver is None:
        return route_table.etag
    credential = request.headers.get("authorization", "")
    suffix = hashlib.sha256(credential.encode("utf-8")).hexdigest()[:16]
    return f'"{route_table.version}:{suffix}"'


def _scope_headers(principal_resolver: Any) -> dict[str, str]:
    """Return the privacy headers required when the view is per-caller."""
    if principal_resolver is None:
        return {}
    return {"Cache-Control": "private", "Vary": "Authorization"}


def _tool_listing(
    route_table: RouteTable,
    etag: str,
    principal_resolver: Any | None = None,
    principal: Any | None = None,
) -> dict[str, Any]:
    """Build the ``/tools`` payload, filtered by the caller's key scope."""
    routes = route_table.list_routes(enabled_only=True, include_deferred=False)
    if principal_resolver is not None:
        routes = principal_resolver.filter_routes(principal, routes)
    tools: list[dict[str, Any]] = []
    for route in routes:
        info: dict[str, Any] = {
            "name": route.tool_name,
            "namespace": route.namespace,
            "method": route.method_name,
            "path": route.path,
            "description": route.description,
        }
        if route.schema_hash:
            info["schema_hash"] = route.schema_hash
        if route.last_refreshed_at:
            info["last_refreshed_at"] = route.last_refreshed_at
        tools.append(info)
    return {"tools": tools, "etag": etag}


def _scope_refusal(
    request: Any,
    current: Any,
    tool_name: str,
    principal_resolver: Any | None,
    registry: Any,
) -> Response | None:
    """Return the ``403`` response when the route is outside the scope."""
    if principal_resolver is None:
        return None
    principal = getattr(request.state, "principal", None)
    if principal_resolver.allows_route(principal, current):
        return None
    message = f"Tool '{tool_name}' is not permitted for this credential"
    _record_denial(registry, tool_name, {}, principal, message)
    return _error(403, message)


def _proxy_refusal(
    request: Any,
    tool_name: str,
    arguments: Any,
    registry: Any,
    principal_resolver: Any | None,
) -> Response | None:
    """Return the ``403`` response when a proxy's target is out of scope.

    The detail names the target, exactly as a direct out-of-scope call to
    that tool does, so the two paths are indistinguishable to a client.
    The refusal is recorded against the target too: ``call_deferred``
    itself is permitted, and blaming it would log a false statement.
    """
    principal = getattr(request.state, "principal", None)
    target = refusing_target(
        tool_name, arguments, registry, principal_resolver, principal
    )
    if target is None:
        return None
    message = f"Tool '{target}' is not permitted for this credential"
    _record_denial(registry, target, arguments, principal, message)
    return _error(403, message)


def _record_denial(
    registry: Any,
    tool_name: str,
    arguments: Any,
    principal: Any,
    message: str,
) -> None:
    """Record one refused call so the key's usage counts it."""
    record_tool_call(
        registry,
        tool_name,
        arguments,
        principal=principal,
        error=ValueError(message),
        outcome="denied",
    )


async def _authorisation_refusal(
    request: Any,
    tool_name: str,
    arguments: Any,
    registry: Any,
    principal_resolver: Any,
    route: Any,
) -> Response | None:
    """Return the response for a call the scope or the process policy refuses."""
    principal = getattr(request.state, "principal", None)
    refusal = _proxy_refusal(
        request, tool_name, arguments, registry, principal_resolver
    )
    if refusal is not None:
        # ``_proxy_refusal`` already recorded the refused target; recording
        # again would blame ``call_deferred`` instead of the target.
        return refusal
    message = await policy_refusal(registry, route, arguments)
    if message is None:
        return None
    _record_denial(registry, tool_name, arguments, principal, message)
    return _error(403, message)


def _filtered_result(
    request: Any,
    tool_name: str,
    result: Any,
    principal_resolver: Any | None,
) -> Any:
    """Apply the discovery scope filter when the call was ``discover_tools``."""
    if tool_name != DISCOVERY_TOOL_NAME:
        return result
    principal = getattr(request.state, "principal", None)
    return filter_discovery_result(result, principal_resolver, principal)


class _BodyTooLarge(Exception):
    """A streamed request body crossed the configured cap."""


class _IncompleteBody(Exception):
    """The client stopped sending before ``Content-Length`` was satisfied."""


async def _read_json_payload(request: Any, buffered_limit: int) -> Any:
    """Read the JSON body of a ``stream_body=True`` route.

    The vendored server leaves the body on the wire for such a route, so the
    handler reads it here one chunk at a time.  A body up to *buffered_limit*
    is parsed with :func:`json.loads`, exactly as ``request.json()`` did on
    the buffered path.  A larger body is spooled to a temporary file and
    parsed from that file, so the raw bytes are not kept in memory while the
    decoded object is built.

    Args:
        request: The :class:`~httpserver.Request` the handler received.
        buffered_limit: Largest body kept and parsed in memory.

    Returns:
        The decoded JSON value.

    Raises:
        _BodyTooLarge: The stream crossed the app's body cap.
        _IncompleteBody: The client stopped before the declared length.
        ValueError: The body is not valid JSON.
    """
    total = 0
    with tempfile.SpooledTemporaryFile(max_size=buffered_limit) as spooled:
        try:
            async for chunk in request.body_stream():
                total += len(chunk)
                spooled.write(chunk)
        except HTTPException as exc:
            if exc.status_code == 413:
                # The transport raised from inside the body generator, which
                # terminates it: the vendored server can no longer resume the
                # stream to drain the unread tail.  Record the rejection so
                # ``_DetailEnvelopeApp`` drains the HTTP body after the 413 is
                # written; otherwise closing sends RST and newer http.client
                # versions surface that instead of the response.
                rejected = _STREAM_BODY_REJECTED.get()
                if rejected is not None:
                    rejected[0] = True
                gateway_state = getattr(request.state, "gateway_state", None)
                if gateway_state is not None:
                    # NativeGatewayApp owns the connection finalizer and shares
                    # this dictionary with the mounted child request.  Its
                    # ContextVar alone cannot cross the dispatch task boundary.
                    gateway_state["stream_body_rejected"] = True
                raise _BodyTooLarge from None
            raise
        except asyncio.IncompleteReadError:
            raise _IncompleteBody from None

        spooled.seek(0)
        if total <= buffered_limit:
            return json.loads(spooled.read())
        # Parsing is CPU-bound; keep the loop free while it runs, matching
        # the validation step below.
        return await asyncio.to_thread(json.load, spooled)


def _json_error() -> Response:
    """Return the 422 envelope used for an undecodable request body."""
    return _error(
        422,
        [
            {
                "loc": ["body", 1],
                "msg": "JSON decode error",
                "type": "json_invalid",
            }
        ],
    )


async def _read_tool_payload(
    request: Any, stream_body: bool, buffered_limit: int
) -> tuple[Any, Response | None]:
    """Read the JSON call arguments, or return the response that refuses them.

    Args:
        request: The request the handler received.
        stream_body: Whether the route registered ``stream_body=True``.
        buffered_limit: In-memory parse threshold for a streamed body.

    Returns:
        ``(payload, None)`` on success, or ``(None, response)`` when the body
        is too large, incomplete or not JSON.
    """
    if stream_body:
        try:
            return await _read_json_payload(request, buffered_limit), None
        except _BodyTooLarge:
            return None, _error(413, "Request body too large")
        except _IncompleteBody:
            return None, _error(400, "Bad Request")
        except ValueError:
            return None, _json_error()
    try:
        return request.json(), None
    except ValueError:
        return None, _json_error()


async def _validate_deferred(
    route_table: RouteTable,
    route: Any,
    arguments: dict[str, Any],
    matcher: PatternMatcher | None,
) -> tuple[dict[str, Any], Response | None]:
    """Validate a ``call_deferred`` target's arguments, off the event loop.

    Returns:
        ``(arguments, None)`` on success, ``(arguments, response)`` on a
        validation failure.
    """
    resolved_target = resolve_deferred_target(
        route, arguments, registry=route_table.registry
    )
    if resolved_target is None:
        return arguments, None
    try:
        arguments = await asyncio.to_thread(
            _validate_deferred_arguments,
            route,
            arguments,
            registry=route_table.registry,
            pattern_matcher=matcher,
            resolved_target=resolved_target,
        )
    except RequestValidationError as exc:
        return arguments, _error(exc.status_code, exc.detail)
    return arguments, None


async def _execute_http(
    route_table: RouteTable,
    route: Any,
    tool_name: str,
    arguments: dict[str, Any],
    request: Any,
    client_limiter: ClientLimiter | None,
    tool_timeout: float | None,
    on_progress: Callable[[Any], None] | None = None,
) -> tuple[Any, Response | None]:
    """Run one route through ``execute_route`` and map failures to HTTP.

    Returns:
        ``(result, None)`` on success, ``(None, response)`` on failure.
    """
    try:
        execution = await execute_route(
            route,
            arguments,
            registry=route_table.registry,
            tool_name=tool_name,
            principal=getattr(request.state, "principal", None),
            limiter=client_limiter,
            timeout=tool_timeout,
            on_progress=on_progress,
        )
    except RouteAdmissionError as exc:
        return None, _json_response(exc.to_payload(), status=exc.status_code)
    except ClientBusyTimeout as exc:
        return None, _error(429, str(exc))
    except RouteTimeout as exc:
        return None, _error(504, str(exc))
    except Exception:
        # Keep the exception text in the log; it can carry connection
        # strings, paths and upstream URLs.  The client only needs the
        # tool name.
        logger.error(
            "Tool execution failed",
            tool=tool_name,
            exception=traceback.format_exc(),
        )
        return None, _error(500, f"Tool '{tool_name}' execution failed")
    return execution.result, None


def _terminal_frame(result, failure):
    if failure is not None:
        return (
            "event: error\ndata: "
            + json.dumps({"status": failure.status_code})
            + "\n\n"
        )
    try:
        return "event: final\ndata: " + encode_tool_result(result) + "\n\n"
    except (TypeError, ValueError):
        return 'event: error\ndata: {"status":500}\n\n'


def _wants_stream(request, tool_name):
    return (
        "text/event-stream" in request.headers.get("accept", "").lower()
        and tool_name != DISCOVERY_TOOL_NAME
    )


def _progress_frame(report):
    try:
        frame = json.dumps(
            {
                "fraction": report.fraction,
                "message": report.message,
                "detail": report.detail,
            },
            ensure_ascii=False,
        )
    except (TypeError, ValueError):
        return None
    return getattr(report, "kind", "progress"), frame


def _stream_execution(
    route_table, current, tool_name, arguments, request, client_limiter, tool_timeout
):
    async def generate():
        pending = deque(maxlen=64)
        lock = threading.Lock()
        dropped = 0

        def observe(report):
            nonlocal dropped
            frame = _progress_frame(report)
            if frame is None:
                return
            with lock:
                dropped += int(len(pending) == pending.maxlen)
                pending.append(frame)

        task = asyncio.create_task(
            _execute_http(
                route_table,
                current,
                tool_name,
                arguments,
                request,
                client_limiter,
                tool_timeout,
                observe,
            )
        )
        try:
            while True:
                with lock:
                    batch = list(pending)
                    pending.clear()
                    lost, dropped = dropped, 0
                if lost:
                    yield f"event: gap\ndata: {lost}\n\n"
                for kind, frame in batch:
                    yield f"event: {kind}\ndata: {frame}\n\n"
                if task.done():
                    with lock:
                        if not pending:
                            break
                await asyncio.sleep(0.01)
            result, failure = await task
            yield _terminal_frame(result, failure)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(
        generate(),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _json_execution(
    route_table,
    current,
    tool_name,
    arguments,
    request,
    client_limiter,
    tool_timeout,
    principal_resolver,
):
    result, failure = await _execute_http(
        route_table,
        current,
        tool_name,
        arguments,
        request,
        client_limiter,
        tool_timeout,
    )
    if failure is not None:
        return failure

    result = _filtered_result(request, tool_name, result, principal_resolver)

    try:
        # Compact separators and no ASCII escaping match FastAPI's
        # JSONResponse byte for byte.
        body = encode_tool_result(result)
    except (TypeError, ValueError):
        # ``json.dumps`` raises TypeError for a value with no JSON
        # projection and ValueError for a circular reference.  Keep the
        # exception text in the log; a custom ``to_dict`` / ``model_dump``
        # may raise with data in the message.  The client gets a stable
        # reason.
        logger.error(
            "Tool result is not serialisable",
            tool=tool_name,
            exception=traceback.format_exc(),
        )
        return _error(500, f"Tool '{tool_name}' result is not serialisable")
    return Response(body, content_type="application/json; charset=utf-8")


def _make_tool_handler(
    route_table: RouteTable,
    tool_name: str,
    matcher_factory: Callable[[], PatternMatcher] | None = None,
    principal_resolver: Any | None = None,
    *,
    stream_body: bool = False,
    buffered_limit: int = DEFAULT_MAX_BODY_SIZE,
    client_limiter: ClientLimiter | None = None,
    tool_timeout: float | None = None,
):
    """Build the POST handler for one tool route.

    Args:
        route_table: The live routing table.
        tool_name: Tool this route calls.
        matcher_factory: Optional bounded pattern matcher factory.
        principal_resolver: Optional API key resolver.
        stream_body: Read the body through ``request.body_stream()`` instead
            of the pre-buffered ``request.body``.  The route must have been
            registered with ``stream_body=True``.
        buffered_limit: Size, in bytes, below which a streamed body stays in
            memory and is parsed exactly like the buffered path.
        client_limiter: Per-client concurrency budget shared with every
            other route; ``None`` runs unbounded.
        tool_timeout: Wall-clock limit for one call, in seconds.
    """

    async def _handler(request) -> Any:
        current = route_table.get_route(tool_name)
        if current is None or not current.enabled:
            return _error(503, f"Tool '{tool_name}' is currently disabled")

        refusal = _scope_refusal(
            request, current, tool_name, principal_resolver, route_table.registry
        )
        if refusal is not None:
            return refusal

        payload, error = await _read_tool_payload(request, stream_body, buffered_limit)
        if error is not None:
            return error

        matcher = matcher_factory() if matcher_factory is not None else None
        try:
            # Validation is synchronous and CPU-bound; a large body or schema
            # would otherwise stall every request, SSE stream and meta route
            # on this loop. The default executor is enough for a short CPU
            # task, so no custom executor is installed.
            arguments = await asyncio.to_thread(
                _validate_arguments, current, payload, pattern_matcher=matcher
            )
        except Exception as exc:  # RequestValidationError carries them
            status = getattr(exc, "status_code", None)
            if status is not None:
                return _error(status, getattr(exc, "detail", str(exc)))
            raise

        refusal = await _authorisation_refusal(
            request,
            tool_name,
            arguments,
            route_table.registry,
            principal_resolver,
            current,
        )
        if refusal is not None:
            return refusal

        arguments, failure = await _validate_deferred(
            route_table, current, arguments, matcher
        )
        if failure is not None:
            return failure

        if _wants_stream(request, tool_name):
            return _stream_execution(
                route_table,
                current,
                tool_name,
                arguments,
                request,
                client_limiter,
                tool_timeout,
            )

        return await _json_execution(
            route_table,
            current,
            tool_name,
            arguments,
            request,
            client_limiter,
            tool_timeout,
            principal_resolver,
        )

    return _handler


def _add_tools_route(
    app: App, route_table: RouteTable, principal_resolver: Any | None = None
) -> None:
    """Register ``GET /tools`` with the same ETag semantics as FastAPI."""

    @app.get("/tools")
    async def _tools(request) -> Response:
        etag = _request_etag(route_table, principal_resolver, request)
        headers = {"ETag": etag, **_scope_headers(principal_resolver)}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        principal = getattr(request.state, "principal", None)
        return _json_response(
            _tool_listing(route_table, etag, principal_resolver, principal),
            headers=headers,
        )


def _add_openapi_route(
    app: App,
    route_table: RouteTable,
    title: str,
    version: str,
    description: str,
    principal_resolver: Any | None = None,
    openapi_auth: Any | None = None,
) -> None:
    """Register ``GET /openapi.json`` from the RouteTable builder."""
    from .spec import build_openapi_schema

    @app.get("/openapi.json")
    async def _schema(request) -> Response:
        etag = _request_etag(route_table, principal_resolver, request)
        headers = {"ETag": etag, **_scope_headers(principal_resolver)}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        principal = getattr(request.state, "principal", None)
        security_schemes: dict[str, Any] | None = None
        security: list[dict[str, list[str]]] | None = None
        if openapi_auth is not None:
            security_schemes, security = openapi_auth.build()
        elif principal_resolver is not None:
            security_schemes = {"HTTPBearer": {"type": "http", "scheme": "bearer"}}
            security = [{"HTTPBearer": []}]
        document = build_openapi_schema(
            route_table,
            title=title,
            version=version,
            description=description,
            security_schemes=security_schemes,
            security=security,
            route_filter=(
                None
                if principal_resolver is None
                else lambda route: principal_resolver.allows_route(principal, route)
            ),
        )
        return _json_response(document, headers=headers)


def _add_docs_route(app: App, title: str) -> None:
    """Register ``GET /docs`` serving Swagger UI from the CDN.

    The release is pinned and both assets carry an integrity hash, so a
    changed CDN response is refused by the browser instead of executed.
    The title is operator configuration and is HTML-escaped.
    """
    safe_title = html.escape(title)
    html_page = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>{safe_title} - Swagger UI</title>
  <link rel="stylesheet"
        href="{SWAGGER_UI_CSS_URL}"
        integrity="{SWAGGER_UI_CSS_INTEGRITY}"
        crossorigin="anonymous">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="{SWAGGER_UI_BUNDLE_URL}"
          integrity="{SWAGGER_UI_BUNDLE_INTEGRITY}"
          crossorigin="anonymous"></script>
  <script>
    window.ui = SwaggerUIBundle({{url: "/openapi.json",
                                  oauth2RedirectUrl: "{OAUTH2_REDIRECT_URL}",
                                  dom_id: "#swagger-ui"}});
  </script>
</body>
</html>"""

    @app.get("/docs")
    async def _docs(request) -> Response:
        return Response(html_page, content_type="text/html; charset=utf-8")


def _add_oauth2_redirect_route(app: App) -> None:
    """Register ``GET /oauth2-redirect.html`` for the Swagger UI OAuth flow.

    Swagger UI derives this location from the ``/docs`` page URL, so the
    page is served at the listener root here and at the same relative path
    under a gateway mount.  The route is unauthenticated: the authorization
    server redirects the browser without a bearer token (#245).
    """

    @app.get(OAUTH2_REDIRECT_PATH)
    async def _oauth2_redirect(request) -> Response:
        return Response(oauth2_redirect_html(), content_type="text/html; charset=utf-8")


def _add_redoc_route(app: App, title: str) -> None:
    """Register ``GET /redoc`` serving ReDoc from the CDN.

    Mirrors FastAPI's default ``redoc_url``: the page points at
    ``/openapi.json``.  The release is pinned and the bundle carries an
    integrity hash, so a changed CDN response is refused by the browser
    instead of executed.  The title is operator configuration and is
    HTML-escaped.
    """
    safe_title = html.escape(title)
    html_page = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title} - ReDoc</title>
</head>
<body>
  <redoc spec-url="/openapi.json"></redoc>
  <script src="{REDOC_BUNDLE_URL}"
          integrity="{REDOC_BUNDLE_INTEGRITY}"
          crossorigin="anonymous"></script>
</body>
</html>"""

    @app.get("/redoc")
    async def _redoc(request) -> Response:
        return Response(html_page, content_type="text/html; charset=utf-8")


def _httpserver_sse_listener(
    subscribers: set[tuple[asyncio.Queue[str], asyncio.AbstractEventLoop, Any]],
    route_table: RouteTable,
    principal_resolver: Any | None,
) -> Callable[[str, str], None]:
    """Return the RouteTable listener that fans change events out as SSE."""

    def _deliver(queue: asyncio.Queue[str], message: str) -> None:
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            logger.debug("SSE client queue full, dropping an event")

    def _on_change(tool_name: str, event: str) -> None:
        payload = json.dumps({"tool": tool_name, "event": event})
        message = f"event: tool_change\ndata: {payload}\n\n"
        for queue, loop, principal in list(subscribers):
            if principal_resolver is not None and tool_name != "*":
                route = route_table.get_route(tool_name)
                if route is None or not principal_resolver.allows_route(
                    principal, route
                ):
                    continue
            try:
                loop.call_soon_threadsafe(_deliver, queue, message)
            except RuntimeError:  # loop already closed
                subscribers.discard((queue, loop, principal))

    return _on_change


def _httpserver_sse_endpoint(
    subscribers: set[tuple[asyncio.Queue[str], asyncio.AbstractEventLoop, Any]],
    max_subscribers: int,
    principal_resolver: Any | None,
):
    """Return the ``/events`` handler for the configured subscriber set."""
    keepalive_interval = 30.0

    async def _generate(
        queue: asyncio.Queue[str],
        loop: asyncio.AbstractEventLoop,
        principal: Any,
    ) -> AsyncIterator[str]:
        try:
            while True:
                try:
                    yield await asyncio.wait_for(
                        queue.get(), timeout=keepalive_interval
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    # SSE comment keeps proxies from closing an idle stream.
                    yield ": keepalive\n\n"
        finally:
            subscribers.discard((queue, loop, principal))

    async def _events(request) -> Response | StreamingResponse:
        if len(subscribers) >= max_subscribers:
            logger.warning(
                "SSE subscriber limit reached, rejecting a connection",
                subscribers=len(subscribers),
                limit=max_subscribers,
            )
            return _error(503, "Too many event subscribers")
        principal = getattr(request.state, "principal", None)
        if principal_resolver is not None and principal is None:
            return _error(403, "Not authenticated")
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        subscribers.add((queue, loop, principal))
        subscriber = (queue, loop, principal)

        def cleanup() -> None:
            # Generator finally cannot run when an after-request hook replaces
            # this response before its first iteration. The explicit background
            # is idempotent and covers both that path and normal disconnects.
            subscribers.discard(subscriber)

        return StreamingResponse(
            _generate(queue, loop, principal),
            content_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            background=cleanup,
        )

    return _events


def _remove_listener(route_table: RouteTable, listener: Any) -> None:
    """Remove a route listener once, including repeated app shutdown."""
    with contextlib.suppress(ValueError):
        route_table.remove_listener(listener)


def _add_events_route(
    app: App,
    route_table: RouteTable,
    max_subscribers: int = DEFAULT_MAX_SSE_SUBSCRIBERS,
    principal_resolver: Any | None = None,
) -> None:
    """Register ``GET /events`` streaming tool change events as SSE.

    At most *max_subscribers* clients may stream at once; further requests
    get a ``503`` instead of growing the subscriber set without bound.  When
    a resolver is configured, a stream receives events only for tools its
    key may call; ``"*"`` (a full refresh) carries no name and goes to all.
    """
    # RouteTable listeners may fire on any thread (an admin request, a
    # background refresh), so each subscriber pairs its queue with the loop
    # that reads it and wakes that loop explicitly.
    subscribers: set[tuple[asyncio.Queue[str], asyncio.AbstractEventLoop, Any]] = set()
    listener = _httpserver_sse_listener(subscribers, route_table, principal_resolver)
    route_table.add_listener(listener)
    app.on_shutdown(lambda: _remove_listener(route_table, listener))
    app.get("/events")(
        _httpserver_sse_endpoint(subscribers, max_subscribers, principal_resolver)
    )


def _add_auth(
    app: App,
    tokens: Sequence[str],
    principal_resolver: Any | None = None,
) -> None:
    """Reject requests whose ``Authorization`` header carries no known token.

    The credential is compared against every configured token in constant
    time (see :func:`toolregistry_server.auth.verify_token`).  When a
    principal resolver is configured, the token is resolved through the API
    key store instead, and the caller's principal is stored on the request
    for the route and document handlers.
    """

    @app.before_request
    async def _require_token(request) -> Response | None:
        if getattr(request, "path", "") == OAUTH2_REDIRECT_PATH:
            # The authorization server redirects the browser here without a
            # bearer token; requiring one would break the flow (#245).
            return None
        header = request.headers.get("authorization", "")
        scheme, _, credential = header.partition(" ")
        principal = None
        if scheme.lower() != "bearer" or not credential:
            response = _error(401, "Not authenticated")
        elif principal_resolver is not None:
            principal = await asyncio.to_thread(principal_resolver.resolve, credential)
            response = (
                None
                if principal is not None
                else _error(401, "Invalid authentication token")
            )
        elif not verify_token(credential, tokens):
            response = _error(401, "Invalid authentication token")
        else:
            response = None
        if response is not None:
            response.headers["WWW-Authenticate"] = "Bearer"
            return response
        if principal_resolver is not None:
            request.state.principal = principal
        claimed = identity_header(getattr(request, "headers", None))
        if claimed is not None:
            # Identity comes only from the credential; a shared server must
            # not let a client name itself, its cwd or its environment.
            logger.warning(
                "refused a reserved client header",
                header=claimed,
                client_key=(
                    principal_key(principal)
                    if principal is not None
                    else "static-token"
                ),
                path=getattr(request, "path", ""),
            )
            return _error(
                400,
                f"{claimed} is not accepted: identity comes from the bearer credential",
            )
        return None


_ETAG_PATHS = frozenset({"/tools", "/openapi.json"})


def _add_etag(
    app: App, route_table: RouteTable, principal_resolver: Any | None = None
) -> None:
    """Tenant the ETag on the two cacheable GETs, as the FastAPI middleware did."""

    @app.after_request
    async def _etag(request, response):
        if (
            request.method == "GET"
            and request.path in _ETAG_PATHS
            and response.status_code == 200
            and "ETag" not in response.headers
        ):
            response.headers["ETag"] = _request_etag(
                route_table, principal_resolver, request
            )
        for name, value in _scope_headers(principal_resolver).items():
            response.headers.setdefault(name, value)
        return response


def _add_framework_errors(app: App) -> None:
    """Answer unmatched routes and methods with FastAPI's envelope."""

    @app.errorhandler(404)
    async def _not_found(request, exc):
        return _error(404, "Not Found")

    @app.errorhandler(405)
    async def _not_allowed(request, exc):
        return _error(405, "Method Not Allowed")


_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]+")
_MAX_DRAIN_LINE = 8192


async def _read_drain_line(reader: Any) -> bytes:
    """Read one bounded HTTP control line without consuming the next frame."""
    # StreamReader bounds this read by its configured line limit and leaves
    # bytes after the LF buffered.  Enforce a smaller drain bound.
    line = await reader.readline()
    if len(line) > _MAX_DRAIN_LINE:
        raise ValueError("HTTP drain line exceeds its bound")
    return line


async def _discard_drain_bytes(reader: Any, length: int) -> None:
    """Discard exactly *length* bytes or raise on premature EOF."""
    remaining = length
    while remaining:
        data = await reader.read(min(65536, remaining))
        if not data:
            raise asyncio.IncompleteReadError(data, remaining)
        remaining -= len(data)


def _parse_drain_chunk_size(size_line: bytes) -> int:
    """Parse a chunk size line, allowing extensions but no invalid digits."""
    if not size_line:
        raise asyncio.IncompleteReadError(size_line, 1)
    size_text = size_line.split(b";", 1)[0].strip()
    if not _CHUNK_SIZE.fullmatch(size_text):
        raise ValueError("Invalid chunk size")
    return int(size_text, 16)


async def _discard_drain_trailers(reader: Any) -> None:
    """Consume trailers through their terminating blank line."""
    while True:
        trailer = await _read_drain_line(reader)
        if not trailer:
            raise asyncio.IncompleteReadError(trailer, 1)
        if trailer in (b"\r\n", b"\n"):
            return


async def _discard_rejected_chunks(reader: Any, pending: int) -> None:
    """Consume the pending chunk and all frames through the final trailer."""
    size = pending
    while True:
        if size:
            await _discard_drain_bytes(reader, size)
            ending = await _read_drain_line(reader)
            if ending not in (b"\r\n", b"\n"):
                raise ValueError("Invalid chunk data ending")
        size = _parse_drain_chunk_size(await _read_drain_line(reader))
        if size == 0:
            await _discard_drain_trailers(reader)
            return


async def _drain_rejected_stream(reader: Any, body_state: Any) -> None:
    """Discard an iterator-rejected chunked body through its trailer section.

    The body iterator raised ``413`` after reading the over-cap chunk's size
    line.  Its generator cannot be resumed, so consume that chunk's data and
    CRLF, then later chunk frames, and stop after the zero chunk's complete
    trailer section.  This is an HTTP framing boundary, not TCP EOF: the
    client may keep its write side open after finishing the upload.

    Args:
        reader: Client stream, positioned at the pending chunk's data.
        body_state: Shared request state containing ``pending_chunk_size``.
    """
    pending = body_state.state.pending_chunk_size
    if pending is None:
        return
    try:
        with contextlib.suppress(
            asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, ValueError
        ):
            await asyncio.wait_for(
                _discard_rejected_chunks(reader, pending),
                timeout=_REJECT_DRAIN_TIMEOUT,
            )
    finally:
        body_state.state.pending_chunk_size = None


class _DetailEnvelopeApp(App):
    """An :class:`App` that renders read-phase ``413`` bodies as ``detail``.

    The vendored server rejects an oversized body while reading it, before
    dispatch, so :meth:`App.errorhandler` never sees the ``413``.  Rewriting
    the body just before it is written keeps the vendored drain and close
    logic untouched and gives transport errors the same top-level key as the
    adapter's ``404`` and ``405`` (issue #146).
    """

    async def _send_error_and_close(
        self,
        writer,
        response,
        reader=None,
        exc=None,
        state=None,
    ) -> None:
        if getattr(response, "status_code", None) == 413:
            response.body = json.dumps(
                {"detail": "Request body too large"},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            response.headers["Content-Type"] = "application/json"
        await super()._send_error_and_close(writer, response, reader, exc, state)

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
        """Serve one request with the current vendored body-state contract.

        A streamed route that crosses the transport cap has already lost its
        resumable body source (see :func:`_drain_rejected_stream`), so the
        remaining HTTP body is drained here after the ``413`` is on the wire
        and before the connection closes.  Each request gets a new cell, and resetting
        the ``ContextVar`` restores the enclosing connection context.
        """
        streaming = body_source is not None or (
            body_state is not None and body_state.preload_required is False
        )
        if not streaming:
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
        rejected = [False]
        token = _STREAM_BODY_REJECTED.set(rejected)
        try:
            keep = await super()._serve_one(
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
            _STREAM_BODY_REJECTED.reset(token)
        if rejected[0] and reader is not None and body_state is not None:
            await _drain_rejected_stream(reader, body_state)
        return keep


def _add_tool_routes(
    app: App,
    route_table: RouteTable,
    matcher_factory: Callable[[], PatternMatcher] | None,
    principal_resolver: Any | None,
    *,
    stream_body: bool = False,
    buffered_limit: int = DEFAULT_MAX_BODY_SIZE,
    client_limiter: ClientLimiter | None = None,
    tool_timeout: float | None = None,
) -> None:
    """Register one POST route per tool, including tools registered later.

    The vendored app keeps its routes in a plain list, so a tool the
    registry gains after startup is one append rather than a rebuild.  The
    change listener may fire on any thread; a lock keeps two concurrent
    registrations from adding the same path twice.  A removed tool keeps its
    route and answers ``503``, the same as FastAPI's stale route.
    """
    lock = threading.Lock()
    registered: set[str] = set()

    def _register(tool_name: str) -> None:
        with lock:
            if tool_name in registered:
                return
            route = route_table.get_route(tool_name)
            if route is None:
                return
            app.route(route.path, methods=["POST"], stream_body=stream_body)(
                _make_tool_handler(
                    route_table,
                    tool_name,
                    matcher_factory,
                    principal_resolver,
                    stream_body=stream_body,
                    buffered_limit=buffered_limit,
                    client_limiter=client_limiter,
                    tool_timeout=tool_timeout,
                )
            )
            registered.add(tool_name)

    def _on_change(tool_name: str, event: str) -> None:
        if tool_name == "*":
            for route in route_table.list_routes(enabled_only=False):
                _register(route.tool_name)
            return
        _register(tool_name)

    # Subscribe before the seed loop: a change that lands between the loop
    # and the subscription would otherwise miss its route.  ``_register`` is
    # idempotent, so the overlap is harmless.
    route_table.add_listener(_on_change)
    for route in route_table.list_routes(enabled_only=False):
        _register(route.tool_name)

    def _remove_listener() -> None:
        with contextlib.suppress(ValueError):  # removed by a second shutdown
            route_table.remove_listener(_on_change)

    app.on_shutdown(_remove_listener)


def create_httpserver_app(
    route_table: RouteTable,
    *,
    title: str = "ToolRegistry Server",
    version: str = "1.0.0",
    description: str = "OpenAPI server for ToolRegistry tools",
    tokens: Sequence[str] | None = None,
    enable_etag: bool = True,
    max_body_size: int = DEFAULT_MAX_BODY_SIZE,
    stream_max_body_size: int = 0,
    max_sse_subscribers: int = DEFAULT_MAX_SSE_SUBSCRIBERS,
    regex_timeout: float = DEFAULT_REGEX_TIMEOUT,
    regex_budget: float = DEFAULT_REGEX_BUDGET,
    principal_resolver: Any | None = None,
    openapi_auth: Any | None = None,
    install_auth: bool = True,
    client_limiter: ClientLimiter | None = None,
    tool_timeout: float | None = None,
) -> App:
    """Build a :class:`~httpserver.App` exposing the RouteTable.

    Args:
        route_table: The RouteTable to expose.
        title: API title in the OpenAPI document.
        version: API version in the OpenAPI document.
        description: API description in the OpenAPI document.
        tokens: Bearer tokens accepted by the server. ``None`` or an empty
            sequence disables authentication.
        enable_etag: Add a content ETag to successful responses.
        max_body_size: Largest request body accepted, in bytes. A body above
            this returns ``413`` with a JSON body. Defaults to 1 MiB.  When
            streaming is disabled this is the transport cap; when it is
            enabled it is the threshold below which a tool-call body stays
            in memory.
        stream_max_body_size: Opt in to reading large tool-call bodies as a
            stream instead of buffering them.  ``0`` (the default) keeps the
            previous buffered behaviour and the *max_body_size* refusal.
            A positive value must exceed *max_body_size*; tool routes then
            read ``request.body_stream()`` and accept up to this many bytes,
            spooling a body over *max_body_size* to a temporary file.  The
            vendored server applies this larger cap at the transport layer
            for every route; only the tool routes read a request body.
        max_sse_subscribers: Largest number of concurrent ``/events``
            streams. Further connections get ``503``. ``0`` disables the
            endpoint. Defaults to 64.
        regex_timeout: Per-match ceiling for spec-supplied regexes, in
            seconds. Requires the optional ``regex`` extra; ``0`` disables
            execution and keeps spec patterns out of validation.
        regex_budget: Per-request ceiling for all spec-supplied regex
            matches, in seconds. ``0`` disables execution.
        principal_resolver: Optional API key resolver. When set, key
            authentication runs through the SQLite store and the caller's
            scope filters tool routes, ``/tools``, ``/openapi.json`` and
            ``/events``. Static *tokens* keep full, unscoped access.
        openapi_auth: Optional document-security builder (an
            :class:`~toolregistry_server.oauth.OpenAPIAuth`).  When set, its
            schemes and requirements replace the legacy bearer-only
            document; ``None`` keeps the previous behaviour.
        install_auth: Install this app's bearer authentication hook.  A
            composing gateway sets this to ``False`` when its root dispatcher
            owns authentication and dynamic challenges; principal-based scope
            filtering remains active.

    Returns:
        An :class:`~httpserver.App` with the tool routes, ``/tools``,
        ``/openapi.json``, ``/docs``, ``/redoc`` and ``/events``
        registered.  A tool registered after this call is reachable through
        a route the change listener appends.

    Raises:
        ValueError: If *max_body_size* is not positive, *stream_max_body_size*
            is negative or not larger than *max_body_size* when set, or
            either regex bound is negative or not finite, or
            *max_sse_subscribers* is negative.
    """
    if max_body_size <= 0:
        raise ValueError(f"max_body_size must be positive, got {max_body_size}")
    if stream_max_body_size < 0:
        raise ValueError(
            f"stream_max_body_size must not be negative, got {stream_max_body_size}"
        )
    if 0 < stream_max_body_size <= max_body_size:
        raise ValueError(
            "stream_max_body_size must be larger than max_body_size "
            f"({stream_max_body_size} <= {max_body_size})"
        )
    if max_sse_subscribers < 0:
        raise ValueError(
            f"max_sse_subscribers must not be negative, got {max_sse_subscribers}"
        )

    matcher_factory = build_matcher_factory(regex_timeout, regex_budget)
    log_status(logger, regex_timeout, regex_budget, matcher_factory is not None)

    streaming = stream_max_body_size > max_body_size
    app = _DetailEnvelopeApp(
        max_body_size=stream_max_body_size if streaming else max_body_size
    )

    _add_tool_routes(
        app,
        route_table,
        matcher_factory,
        principal_resolver,
        stream_body=streaming,
        buffered_limit=max_body_size,
        client_limiter=client_limiter,
        tool_timeout=tool_timeout,
    )

    _add_tools_route(app, route_table, principal_resolver)
    _add_openapi_route(
        app,
        route_table,
        title,
        version,
        description,
        principal_resolver,
        openapi_auth,
    )
    _add_docs_route(app, title)
    _add_oauth2_redirect_route(app)
    _add_redoc_route(app, title)
    _add_events_route(app, route_table, max_sse_subscribers, principal_resolver)
    _add_framework_errors(app)

    if enable_etag:
        _add_etag(app, route_table, principal_resolver)
    if install_auth and (tokens or principal_resolver is not None):
        _add_auth(app, tokens or (), principal_resolver)
        if principal_resolver is not None:
            logger.info("API key scoping enabled; static tokens keep full access")
        else:
            logger.info(f"Authentication enabled with {len(tokens or ())} token(s)")

    return app


__all__ = ["create_httpserver_app"]
