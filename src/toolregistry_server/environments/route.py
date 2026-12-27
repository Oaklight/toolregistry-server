"""Route admission lease wiring for environment-bound tools.

``execute_route`` calls :func:`admit_environment_binding` before dispatching
an environment-bound tool handler.  The returned lease pins the immutable
generation snapshot for the whole call (including streaming, disconnect, error
and cancellation) and is always released by the execution layer when the call
reaches terminal completion.
"""

from __future__ import annotations

from typing import Any

from .errors import (
    AdmissionStoppedError,
    BindingNotFoundError,
    EnvironmentLifecycleError,
    EnvironmentNotFoundError,
    GenerationNotActiveError,
    GenerationQuarantinedError,
    InvalidBindingError,
    LifecycleAdapterError,
    LifecycleStateError,
    RevisionConflictError,
)


class RouteAdmissionError(RuntimeError):
    """Actionable failure admitting an environment-bound route call.

    Attributes:
        code: Stable machine-readable error code.
        status_code: Suggested HTTP status code for OpenAPI transports.
        message: Human-readable explanation.
        hint: Operator/client remediation hint.
        details: Optional structured details.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "environment_admission_failed",
        status_code: int = 409,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message
        self.hint = hint
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        """Return the JSON-friendly structured error body."""
        payload: dict[str, Any] = {
            "error": self.code,
            "detail": self.message,
            "message": self.message,
        }
        if self.hint is not None:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    def mcp_text(self) -> str:
        """Return an MCP tool-error text carrying code, message and hint."""
        parts = [f"{self.code}: {self.message}"]
        if self.hint:
            parts.append(f"Hint: {self.hint}")
        return " ".join(parts)


def _binding_fields(binding: Any) -> dict[str, Any]:
    return {
        "tool_id": getattr(binding, "tool_id", None),
        "environment_id": getattr(binding, "environment_id", None),
        "generation_id": getattr(binding, "generation_id", None),
    }


def map_admission_error(exc: BaseException, binding: Any = None) -> RouteAdmissionError:
    """Map a lifecycle error from admission to an actionable route error."""
    fields = _binding_fields(binding)
    if isinstance(exc, GenerationQuarantinedError):
        return RouteAdmissionError(
            str(exc),
            code="generation_quarantined",
            status_code=423,
            hint=(
                "The generation is quarantined because its state is uncertain. "
                "Inspect GET /api/environments and clear quarantine explicitly "
                "after validating the generation."
            ),
            details={
                **fields,
                "environment_id": exc.environment_id,
                "generation_id": exc.generation_id,
                "reason": exc.reason,
            },
        )
    if isinstance(exc, GenerationNotActiveError):
        return RouteAdmissionError(
            str(exc),
            code="generation_not_active",
            status_code=409,
            hint=(
                "This route binding targets an older generation that is no "
                "longer active; queued handles are never retargeted. Reload "
                "tools/routes and retry against the active generation."
            ),
            details={
                **fields,
                "expected_generation": exc.expected_generation,
                "active_generation": exc.active_generation,
            },
        )
    if isinstance(exc, BindingNotFoundError):
        return RouteAdmissionError(
            str(exc),
            code="binding_not_found",
            status_code=404,
            hint=(
                "The tool has no binding in the active revision; inspect "
                "GET /api/environments/tools and the active revision."
            ),
            details=fields,
        )
    if isinstance(exc, AdmissionStoppedError):
        return RouteAdmissionError(
            str(exc),
            code="admission_stopped",
            status_code=409,
            hint=(
                "Admission is stopped for this environment or generation "
                "(uninstalled, draining or not active). Inspect "
                "GET /api/environments for active state."
            ),
            details=fields,
        )
    if isinstance(exc, EnvironmentNotFoundError):
        return RouteAdmissionError(
            str(exc),
            code="environment_not_found",
            status_code=404,
            hint="List known environments with GET /api/environments.",
            details=fields,
        )
    if isinstance(exc, InvalidBindingError):
        return RouteAdmissionError(
            str(exc),
            code="invalid_binding",
            status_code=400,
            hint="The persisted binding is malformed; inspect the active revision.",
            details=fields,
        )
    if isinstance(exc, RevisionConflictError):
        return RouteAdmissionError(
            str(exc),
            code="revision_conflict",
            status_code=409,
            hint="Reload the active revision and retry.",
            details={
                **fields,
                "expected_revision": exc.expected_revision,
                "current_revision": exc.current_revision,
                "expected_generation": exc.expected_generation,
                "current_generation": exc.current_generation,
            },
        )
    if isinstance(exc, LifecycleAdapterError):
        return RouteAdmissionError(
            str(exc),
            code="lifecycle_adapter_error",
            status_code=503,
            hint=(
                "Durable state committed but live binding synchronization "
                "failed; reload state or restart the server to resync."
            ),
            details={
                **fields,
                "committed": True,
                "revision_id": exc.revision_id,
                "reason": exc.reason,
            },
        )
    if isinstance(exc, LifecycleStateError):
        return RouteAdmissionError(
            str(exc),
            code="lifecycle_state_error",
            status_code=503,
            hint="Inspect the managed environment lifecycle state.",
            details=fields,
        )
    if isinstance(exc, EnvironmentLifecycleError):
        return RouteAdmissionError(
            str(exc),
            code="environment_admission_failed",
            status_code=503,
            hint="Inspect GET /api/environments diagnostics.",
            details=fields,
        )
    return RouteAdmissionError(
        f"Could not admit environment-bound tool call: {exc}",
        code="environment_admission_failed",
        status_code=503,
        hint="Inspect server logs and GET /api/environments diagnostics.",
        details=fields,
    )


def map_environment_execution_error(
    exc: BaseException, binding: Any = None
) -> RouteAdmissionError | None:
    """Map a Core environment boundary error to an actionable route error.

    Returns ``None`` when *exc* is not an environment boundary error so the
    caller can preserve existing embedded handler exception behavior.
    """
    try:
        import toolregistry.environment as environment
    except ImportError:
        return None
    fields = _binding_fields(binding)
    if isinstance(exc, environment.EnvironmentUnknownOutcome):
        return RouteAdmissionError(
            str(exc),
            code="environment_unknown_outcome",
            status_code=503,
            hint=(
                "The target worker was lost after dispatch, so side effects "
                "are unknown and the call was not replayed. Inspect the "
                "target worker diagnostics and retry explicitly only if safe."
            ),
            details={**fields, "outcome_unknown": True, "replayed": False},
        )
    if isinstance(exc, environment.EnvironmentWorkerLost):
        return RouteAdmissionError(
            str(exc),
            code="environment_worker_lost",
            status_code=503,
            hint=(
                "The target worker was lost before dispatch completed; the "
                "call was not replayed. A replacement worker starts on demand."
            ),
            details={**fields, "outcome_unknown": False, "replayed": False},
        )
    if isinstance(exc, environment.EnvironmentQueueFull):
        return RouteAdmissionError(
            str(exc),
            code="environment_capacity_exhausted",
            status_code=503,
            hint=(
                "Environment worker capacity is exhausted; retry after an "
                "in-flight call completes or raise the worker budget."
            ),
            details=fields,
        )
    if isinstance(exc, environment.EnvironmentCallError):
        return RouteAdmissionError(
            str(exc),
            code="environment_call_error",
            status_code=500,
            hint=(
                "The target callable raised an error in its environment; "
                "inspect the target exception type/message and call arguments."
            ),
            details={
                **fields,
                "exception_type": exc.exception_type,
                "target_code": exc.code,
                "target_message": exc.message,
                "path": exc.path,
            },
        )
    if isinstance(
        exc,
        (
            environment.EnvironmentHandshakeError,
            environment.EnvironmentProtocolError,
            environment.EnvironmentValueError,
            environment.EnvironmentError,
        ),
    ):
        return RouteAdmissionError(
            str(exc),
            code="environment_worker_error",
            status_code=503,
            hint=(
                "The target worker boundary failed; inspect server logs and "
                "environment diagnostics. The call was not replayed."
            ),
            details={
                **fields,
                "error_type": type(exc).__name__,
                "outcome_unknown": bool(getattr(exc, "outcome_unknown", False)),
            },
        )
    return None


def admit_environment_binding(lifecycle: Any, binding: Any) -> Any:
    """Atomically admit one call and return its pinned lease.

    Args:
        lifecycle: Configured :class:`EnvironmentLifecycle`.
        binding: Environment binding metadata (``tool_id``, ``environment_id``,
            ``generation_id``) from the route's tool.

    Returns:
        ``EnvironmentLease`` whose snapshot/binding pins the generation.

    Raises:
        RouteAdmissionError: Mapped from lifecycle admission failures with an
            actionable code, message, hint and details.
    """
    tool_id = getattr(binding, "tool_id", None)
    environment_id = getattr(binding, "environment_id", None)
    generation_id = getattr(binding, "generation_id", None)
    if lifecycle is None:
        raise RouteAdmissionError(
            "No environment lifecycle is configured for this server; "
            "environment-bound tools cannot be admitted.",
            code="environment_lifecycle_unbound",
            status_code=503,
            hint=(
                "Start the server with an environments root (for example "
                "--environments-root PATH or AdminServer(registry, "
                "environment_lifecycle=...)) so durable bindings can be "
                "resolved and leased."
            ),
            details={
                "tool_id": tool_id,
                "environment_id": environment_id,
                "generation_id": generation_id,
            },
        )
    if not isinstance(tool_id, str) or not tool_id:
        raise RouteAdmissionError(
            "Environment-bound route is missing a stable tool_id.",
            code="invalid_environment_binding",
            status_code=500,
            hint="Re-run environment source registration to persist tool identities.",
            details={
                "environment_id": environment_id,
                "generation_id": generation_id,
            },
        )
    try:
        lease = lifecycle.admit_tool(
            tool_id, expected_generation=generation_id if generation_id else None
        )
    except Exception as exc:  # noqa: BLE001 - mapped into structured error
        raise map_admission_error(exc, binding) from exc
    if lease.binding is None:
        raise map_admission_error(
            BindingNotFoundError(f"tool '{tool_id}' has no active binding"),
            binding,
        )
    return lease


__all__ = [
    "RouteAdmissionError",
    "admit_environment_binding",
    "map_admission_error",
    "map_environment_execution_error",
]
