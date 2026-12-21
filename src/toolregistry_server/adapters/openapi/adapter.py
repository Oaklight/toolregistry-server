"""Backend-neutral request validation and route metadata.

This module is the shared half of the two OpenAPI servers.  The vendored
``httpserver`` backend and the gateway's FastAPI assembly both call
:func:`_validate_arguments` and :func:`_openapi_extensions`, so neither
implementation depends on the other's framework.  The errors raised here
carry a status code and a JSON-ready detail; each backend renders its own
wire envelope.

The FastAPI assembly itself lives in
:mod:`toolregistry_server.gateway.openapi_asgi` and requires the ``gateway``
extra.
"""

from collections.abc import Callable
from typing import Any

from ..._vendor.structlog import get_logger
from ...argument_validation import (
    ArgumentValidationError,
    validate_arguments,
    validate_deferred_arguments,
)
from ...regex_guard import PatternMatcher, SpecPatternError
from ...route_table import RouteEntry

logger = get_logger(__name__)

#: Default ceiling on concurrent ``/events`` streams, shared by both
#: OpenAPI backends.  Each stream holds a queue and a task until the client
#: disconnects, so an unbounded set is a memory and file-descriptor leak.
DEFAULT_MAX_SSE_SUBSCRIBERS = 64


class RequestValidationError(Exception):
    """A request rejected before the tool runs.

    The exception is framework-neutral: it carries the HTTP status and the
    JSON-ready ``detail`` each server renders.  The httpserver backend wraps
    it in its ``{"detail": ...}`` envelope; the FastAPI assembly maps it with
    an exception handler.

    Args:
        status_code: HTTP status to answer with.
        detail: JSON-ready detail payload.
    """

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------


def _run_validation(
    route: RouteEntry, operation: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Run one validation step and map failures onto the HTTP error shape.

    Args:
        route: The route whose validation is running.
        operation: Callable that returns the validated arguments.

    Returns:
        The validated arguments.

    Raises:
        RequestValidationError: 422 when validation fails; 500 when a
            spec-supplied regex times out or does not compile.
    """
    try:
        return operation()
    except ArgumentValidationError as exc:
        raise RequestValidationError(422, detail=exc.details) from exc
    except TimeoutError as exc:
        # Exception text names the bounds, never the pattern.
        logger.warning(
            "Spec regex timed out during request validation",
            tool=route.tool_name,
            error=str(exc),
        )
        raise RequestValidationError(
            500,
            detail=f"Tool '{route.tool_name}' validation timed out",
        ) from exc
    except SpecPatternError as exc:
        # The message carries the pattern for troubleshooting; the client
        # only sees the stable reason below.
        logger.error(
            "Spec regex in a served schema is invalid",
            tool=route.tool_name,
            error=str(exc),
        )
        raise RequestValidationError(
            500,
            detail=f"Tool '{route.tool_name}' validation failed",
        ) from exc


def _validate_arguments(
    route: RouteEntry,
    raw: Any,
    *,
    pattern_matcher: PatternMatcher | None = None,
) -> dict[str, Any]:
    """Validate a request body and return the arguments for the tool call.

    Delegates the protocol-neutral rules to
    :func:`toolregistry_server.argument_validation.validate_arguments` and
    maps the result onto this backend's HTTP error shape.

    Args:
        route: The route being called.
        raw: The decoded JSON request body.
        pattern_matcher: Optional bounded matcher, built once per request.

    Returns:
        Arguments to pass to the handler.

    Raises:
        RequestValidationError: 422 when validation fails; 500 when a
            spec-supplied regex times out or does not compile.
    """
    return _run_validation(
        route,
        lambda: validate_arguments(route, raw, pattern_matcher=pattern_matcher),
    )


def _validate_deferred_arguments(
    route: RouteEntry,
    arguments: dict[str, Any],
    *,
    registry: Any,
    pattern_matcher: PatternMatcher | None = None,
    resolved_target: tuple[str, RouteEntry] | None = None,
) -> dict[str, Any]:
    """Validate a ``call_deferred`` target's arguments after authorization.

    Pass ``resolved_target`` when it was resolved on the request loop, so
    this step does not read the registry and can run in a worker thread.

    Args:
        route: The ``call_deferred`` route being called.
        arguments: The validated outer arguments.
        registry: The live ``ToolRegistry``.
        pattern_matcher: Optional bounded matcher, built once per request.
        resolved_target: Pre-resolved ``(target_name, target_route)`` pair.

    Returns:
        Arguments to pass to the handler, with target arguments validated.

    Raises:
        RequestValidationError: 422 when validation fails; 500 when a
            spec-supplied regex times out or does not compile.
    """
    return _run_validation(
        route,
        lambda: validate_deferred_arguments(
            route,
            arguments,
            registry=registry,
            pattern_matcher=pattern_matcher,
            resolved_target=resolved_target,
        ),
    )


# ---------------------------------------------------------------------------
# Route generation
# ---------------------------------------------------------------------------


def _openapi_extensions(route: RouteEntry) -> dict[str, Any] | None:
    """Map a tool's execution hints onto ``x-`` operation extensions.

    MCP carries these claims as ``annotations``; OpenAPI has no standard
    slot, so the same resolved, transport-neutral hints are exposed as
    vendor extensions (``x-read-only``, ``x-destructive``,
    ``x-idempotent``, ``x-open-world``), plus ``x-title`` for a declared
    display title.  Returns ``None`` when the tool declares nothing, so
    unannotated operations keep their schema byte-for-byte.

    Args:
        route: The route whose tool metadata should be serialized.

    Returns:
        Extension mapping, or ``None`` when there is nothing to add.
    """
    extensions: dict[str, Any] = {
        f"x-{hint.removesuffix('_hint').replace('_', '-')}": value
        for hint, value in route.served_execution_hints.items()
    }
    if route.title is not None:
        extensions["x-title"] = route.title
    return extensions or None
