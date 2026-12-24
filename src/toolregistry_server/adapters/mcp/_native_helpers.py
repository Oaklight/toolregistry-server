"""SDK-free helpers shared by official and native MCP adapters."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import inspect
import json
import pathlib
import time
from typing import TYPE_CHECKING, Any

from toolregistry.tools.tool import Tool as _Tool

from ..._vendor.structlog import get_logger
from ...argument_validation import validate_arguments, validate_deferred_arguments
from ...isolation import principal_client_id, record_tool_call
from ...session import SessionContext, SessionManager, should_inject_session

if TYPE_CHECKING:
    from ...route_table import RouteTable

logger = get_logger()

#: Default instructions when deferred discovery is available.
DEFAULT_INSTRUCTIONS = (
    "This server exposes tools through ToolRegistry. "
    "`discover_tools` returns schemas for tools that are not listed by "
    "`tools/list` (deferred tools); invoke them with `call_deferred`, "
    "passing the tool name as `_target_tool` and its parameters as keyword "
    "arguments."
)

#: Default tools/list cache lifetime and scope.
DEFAULT_TOOLS_LIST_TTL_MS = 300_000
DEFAULT_TOOLS_LIST_CACHE_SCOPE = "private"
_DISCOVERY_TOOL = "discover_tools"
_CALL_DEFERRED_TOOL = "call_deferred"


def _json_default(value: Any) -> Any:
    """Encode a tool-result value that ``json.dumps`` does not know.

    ``default=str`` turns a dataclass into its ``repr``, so
    ``list[SearchResult]`` reached the model as a JSON array of Python repr
    strings — not machine-readable, and impossible for a client to index by
    field (#187, #192).  Structured values are encoded structurally; ``str``
    remains only the last resort.

    Args:
        value: A value the standard JSON encoder rejected.

    Returns:
        A JSON-encodable representation of *value*.
    """
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, (datetime.date, datetime.time)):
        # ``datetime.datetime`` is a ``date`` subclass; isoformat covers all.
        return value.isoformat()
    if isinstance(value, pathlib.PurePath):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _serialize_result(result: Any) -> str:
    """Convert tool result to a string for MCP TextContent.

    Handles:
    - str → returned directly
    - dict/list/Pydantic model/dataclass → JSON-serialized
    - Other types → str() fallback

    Args:
        result: The tool execution result.

    Returns:
        A string representation of the result.
    """
    if isinstance(result, str):
        return result

    # Try JSON serialization for structured data
    try:
        if hasattr(result, "model_dump"):
            # Pydantic model
            return json.dumps(
                result.model_dump(), ensure_ascii=False, default=_json_default
            )
        elif dataclasses.is_dataclass(result) and not isinstance(result, type):
            return json.dumps(
                dataclasses.asdict(result), ensure_ascii=False, default=_json_default
            )
        elif isinstance(result, (dict, list)):
            return json.dumps(result, ensure_ascii=False, default=_json_default)
        else:
            return str(result)
    except (TypeError, ValueError):
        return str(result)


def _get_mime_type(d: dict) -> str | None:
    """Read MIME type from a content block dict, accepting both key conventions."""
    return d.get("mimeType", d.get("media_type"))


async def _execute_tool(
    route: Any,
    arguments: dict,
    session_ctx: SessionContext | None,
    session_mgr: SessionManager,
    registry: Any | None = None,
) -> Any:
    """Resolve the handler for a route and execute it with the given arguments.

    Handles session-scoped handler resolution, parameter validation/coercion
    via the shared argument validator, optional session injection, and
    async/sync dispatch.

    Args:
        route: The RouteEntry for the tool being invoked.
        arguments: The input arguments for the tool.
        session_ctx: The current session context, or None.
        session_mgr: The SessionManager for handler caching.
        registry: Live registry used to resolve a ``call_deferred`` target.

    Returns:
        The raw result from the tool handler.

    Raises:
        ArgumentValidationError: When the arguments fail validation.
    """
    # Resolve handler (possibly session-scoped)
    handler = route.handler
    if route.handler_factory and session_ctx:
        handler = session_mgr.get_session_handler(session_ctx.session_id, route)

    # Validate and coerce parameter types using the Tool's built-in
    # validator.  Coerces string values to their declared types
    # (e.g. string "8" → int 8 for MCP clients that send all values
    # as strings).  Also strips toolcall_reason — tool.parameters is
    # a clean schema, but get_schema() injects toolcall_reason when
    # think_augment is enabled, so clients may still send it.
    needs_session = session_ctx is not None and should_inject_session(handler)

    if isinstance(route.tool, _Tool) and not needs_session:
        # Shared validation handles model-backed coercion and stripping, proxy
        # JSON Schema checks, and the deferred target's arguments.  Pre-coerce
        # string booleans because MCP clients send every value as a string.
        arguments = validate_arguments(route, arguments, pre_coerce_bools=True)
        arguments = validate_deferred_arguments(
            route, arguments, registry=registry, pre_coerce_bools=True
        )
    else:
        # Session-injected tools skip validate_parameters because _session
        # is a required schema field that MCP clients never send — validation
        # would reject the missing field.  Session tools must accept string
        # params or handle coercion internally.
        # Non-Tool objects (mocks) also fall through here; strip
        # toolcall_reason manually.
        arguments = {k: v for k, v in arguments.items() if k != "toolcall_reason"}

    # Inject session if handler requests it
    if needs_session:
        arguments["_session"] = session_ctx

    # Execute the tool handler.
    # Always check for awaitable results: _FunctionToolWrapper.__call__
    # returns a coroutine when a running event loop is detected, even for
    # sync functions (is_async=False).
    if route.is_async:
        return await handler(**arguments)
    result = handler(**arguments)
    if inspect.isawaitable(result):
        return await result
    return result


def _resolve_server_info(
    route_table: RouteTable,
    version: str | None,
    instructions: str | None,
) -> tuple[str, str | None]:
    """Fill in the ``serverInfo`` defaults (#79).

    Args:
        route_table: The routes being served.
        version: Caller-supplied version, or ``None`` for the default.
        instructions: Caller-supplied instructions, or ``None`` for the
            default.

    Returns:
        The effective ``(version, instructions)`` pair.  The version falls
        back to this package's version; the instructions fall back to
        :data:`DEFAULT_INSTRUCTIONS` only when ``discover_tools`` is served,
        because that is the one thing a client cannot infer from
        ``tools/list`` alone.
    """
    if version is None:
        from ... import __version__ as server_version

        version = server_version
    if instructions is None and _discovery_available(route_table):
        instructions = DEFAULT_INSTRUCTIONS
    return version, instructions


def _discovery_available(route_table: RouteTable) -> bool:
    """Whether the deferred-tool flow the default instructions describe works.

    ``get_route`` returns disabled routes too, so checking presence alone told
    clients to use ``discover_tools``/``call_deferred`` even when the profile
    had disabled them — advice that leads straight to a ``-32602`` (#112).

    Args:
        route_table: The routes being served.

    Returns:
        True only when both tools the guidance names exist and are enabled.
    """
    for name in (_DISCOVERY_TOOL, _CALL_DEFERRED_TOOL):
        route = route_table.get_route(name)
        if route is None or not route.enabled:
            return False
    return True


def _record_outcome(
    registry: Any,
    tool_name: str,
    arguments: dict,
    principal: Any,
    outcome: str,
    *,
    executed: bool,
    result: Any,
    error: BaseException | None,
    duration_ms: float,
) -> None:
    """Write one execution-log entry and usage increment for a call.

    An executed call records its own outcome.  A busy call never reached the
    handler but still counts, or the client's quota pressure would be
    invisible on the Keys page.  A denied call is recorded where it is
    refused, before this point.
    """
    if not executed and outcome != "busy":
        return
    record_tool_call(
        registry,
        tool_name,
        arguments,
        principal=principal,
        result=result,
        error=error,
        duration_ms=duration_ms,
        outcome=outcome,
    )


def _log_attributed_call(
    tool_name: str,
    principal: Any,
    outcome: str,
    started: float,
    *,
    reason: str | None = None,
) -> None:
    """Record one call, or one refusal, with the credential's identity.

    *outcome* is ``"ok"``, ``"error"``, ``"busy"`` or ``"denied"``.  A
    denied or busy call carries *reason*, so the operator can tell why the
    attempt did not run; the execution log records only executed calls.
    """
    logger.info(
        "tool call",
        tool=tool_name,
        key_id=getattr(principal, "key_id", None),
        client_id=principal_client_id(principal),
        outcome=outcome,
        reason=reason,
        duration_ms=round((time.monotonic() - started) * 1000, 3),
    )
