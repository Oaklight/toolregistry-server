"""Admin API for managed environments, packages, sources and lifecycle actions.

All state comes from the durable :class:`EnvironmentLifecycle` attached to the
admin app.  The panel never imports a target package; manifests are read as
JSON and diagnostics report stored evidence or the absence of it.  Every route
inherits the admin panel's Host, same-origin/CSRF, JSON media type and auth
middleware from ``setup_routes``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeVar, cast

from toolregistry.utils import ToolResultJSONEncoder

from .._vendor.httpserver import Request, Response
from ..environments import (
    AdmissionStoppedError,
    Binding,
    BindingNotFoundError,
    EnvironmentLifecycleError,
    EnvironmentNotFoundError,
    GenerationNotActiveError,
    GenerationNotFoundError,
    GenerationQuarantinedError,
    GenerationStateError,
    InstallationError,
    InvalidBindingError,
    InvalidProvisioningRequest,
    LifecycleAdapterError,
    LifecycleStateError,
    NullEnvironmentBindingAdapter,
    ProbeError,
    ProvisioningError,
    ProvisioningRequest,
    ResolverUnavailableError,
    RevisionConflictError,
    RevisionNotFoundError,
    StateOwnershipError,
    load_manifest,
)

if TYPE_CHECKING:
    from ..environments import EnvironmentLifecycle, Revision
    from ..environments.models import EnvironmentSnapshot
    from .server import AdminApp

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: Provisioning request fields accepted by stage/upgrade JSON bodies.
_PROVISIONING_FIELDS = frozenset(
    {
        "requirements",
        "constraints",
        "find_links",
        "index_url",
        "extra_index_urls",
        "offline",
        "no_deps",
        "resolver",
        "resolver_path",
        "base_python",
        "environment_id",
        "generation_id",
        "probe_imports",
        "install_timeout",
        "probe_timeout",
        "venv_timeout",
    }
)

_UNBOUND_MESSAGE = "No environment lifecycle is attached to this admin server."
_UNBOUND_HINT = (
    "Construct AdminServer(..., environment_lifecycle=EnvironmentLifecycle(root, "
    "adapter=...)) or set AdminApp.environment_lifecycle to enable the "
    "Environments tab and lifecycle API."
)
_EXECUTION_MESSAGE = (
    "Committed bindings are durable lifecycle configuration only. This server "
    "build does not register discovered target tools or route live tool calls "
    "through lifecycle bindings from the admin panel."
)
_EXECUTION_HINT = (
    "Install a binding adapter and a server execution integration (Core "
    "environment workers and route lease wiring) before expecting bound tools "
    "to be callable."
)

_MAX_DRAIN_WAIT = 300.0


# ============== Response and request helpers ==============


def _app(request: Request) -> AdminApp:
    from .server import AdminApp

    return cast(AdminApp, request.app)


def _json_response(data: Any, status_code: int = 200) -> Response:
    body = json.dumps(data, cls=ToolResultJSONEncoder, allow_nan=False)
    return Response(
        body=body,
        status_code=status_code,
        content_type="application/json; charset=utf-8",
    )


def _error_response(
    status: int,
    code: str,
    message: str,
    *,
    hint: str | None = None,
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> Response:
    payload: dict[str, Any] = {"error": code, "message": message}
    if hint is not None:
        payload["hint"] = hint
    if details is not None:
        payload["details"] = dict(details)
    if extra is not None:
        payload.update(extra)
    return _json_response(payload, status)


def _unbound_payload() -> dict[str, Any]:
    return {
        "available": False,
        "error": "environment_lifecycle_unbound",
        "message": _UNBOUND_MESSAGE,
        "hint": _UNBOUND_HINT,
        "capabilities": [],
    }


def _require_lifecycle(
    request: Request,
) -> tuple[EnvironmentLifecycle | None, Response | None]:
    lifecycle = getattr(_app(request), "environment_lifecycle", None)
    if lifecycle is None:
        return None, _error_response(
            503, "environment_lifecycle_unbound", _UNBOUND_MESSAGE, hint=_UNBOUND_HINT
        )
    return cast("EnvironmentLifecycle", lifecycle), None


def _parse_body(
    request: Request, *, required: bool = True
) -> tuple[dict[str, Any] | None, Response | None]:
    if not request.body:
        if not required:
            return {}, None
        return None, _error_response(
            400,
            "invalid_request",
            "Request body is required",
            hint="Send a JSON object with Content-Type: application/json.",
        )
    try:
        data = request.json()
    except (json.JSONDecodeError, ValueError) as exc:
        return None, _error_response(
            400, "invalid_request", f"Invalid JSON: {exc}", hint="Send a JSON object."
        )
    if not isinstance(data, dict):
        return None, _error_response(
            400,
            "invalid_request",
            "Body must be a JSON object",
            hint="Send a JSON object.",
        )
    return data, None


def _parse_expected_state(
    data: Mapping[str, Any],
) -> tuple[tuple[str | None, int | None] | None, Response | None]:
    if "expected_generation" not in data:
        return None, _error_response(
            400,
            "invalid_request",
            "'expected_generation' is required",
            hint=(
                "Send the active generation you expect, or null when the "
                "environment is not installed. Reload GET /api/environments first."
            ),
        )
    expected_generation = data["expected_generation"]
    if expected_generation is not None and not isinstance(expected_generation, str):
        return None, _error_response(
            400,
            "invalid_request",
            "'expected_generation' must be a string or null",
            hint="Use null when the environment is not installed yet.",
        )
    expected_revision = data.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 1
    ):
        return None, _error_response(
            400,
            "invalid_request",
            "'expected_revision' must be a positive integer or null",
            hint="Use the active revision number from GET /api/environments.",
        )
    return (expected_generation, expected_revision), None


def _parse_provisioning_request(
    data: Mapping[str, Any],
    *,
    environment_id: str | None = None,
    action_fields: frozenset[str] = frozenset(),
) -> ProvisioningRequest:
    allowed = _PROVISIONING_FIELDS | action_fields
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise InvalidProvisioningRequest(
            "unexpected provisioning field(s): " + ", ".join(unknown)
        )
    kwargs = {key: data[key] for key in data if key in _PROVISIONING_FIELDS}
    if environment_id is not None:
        supplied = kwargs.get("environment_id")
        if supplied is not None and supplied != environment_id:
            raise InvalidProvisioningRequest(
                "environment_id in body must match the URL environment id"
            )
        kwargs["environment_id"] = environment_id
    return ProvisioningRequest(**kwargs)


def _parse_bindings(
    data: Mapping[str, Any],
    *,
    environment_id: str,
    generation_id: str,
    interpreter_path: str | None = None,
    lifecycle: EnvironmentLifecycle | None = None,
) -> list[Binding]:
    raw = data.get("bindings", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise InvalidBindingError("bindings must be a JSON array of binding objects")
    items: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise InvalidBindingError(f"bindings[{index}] must be an object")
        items.append(dict(item))
    if interpreter_path is None and any(
        item.get("interpreter_path") is None for item in items
    ):
        if lifecycle is None:
            raise InvalidBindingError(
                "bindings entries need interpreter_path when no staged generation "
                "is available"
            )
        try:
            manifest = load_manifest(
                lifecycle.store.manifest_path(environment_id, generation_id)
            )
        except ProvisioningError as exc:
            raise InvalidBindingError(
                f"bindings need interpreter_path because the generation manifest "
                f"is unavailable: {exc}"
            ) from exc
        interpreter_path = manifest.interpreter_path
    result: list[Binding] = []
    for index, item in enumerate(items):
        item.setdefault("environment_id", environment_id)
        item.setdefault("generation_id", generation_id)
        if item.get("interpreter_path") is None and interpreter_path is not None:
            item["interpreter_path"] = interpreter_path
        try:
            result.append(Binding.from_dict(item))
        except InvalidBindingError as exc:
            raise InvalidBindingError(f"bindings[{index}]: {exc}") from exc
    return result


def _refuse_unauthenticated_provisioning(request: Request) -> Response | None:
    if getattr(_app(request), "auth", None) is not None:
        return None
    return _error_response(
        403,
        "forbidden_environment_provisioning",
        "Refusing to provision an environment from an unauthenticated admin panel.",
        hint=(
            "Staging and upgrading run the selected base interpreter, resolver and "
            "target probe. Start the server with auth_token=... to allow these "
            "actions."
        ),
    )


# ============== Error mapping ==============


def _lifecycle_error_response(exc: Exception) -> Response | None:
    if isinstance(exc, InvalidProvisioningRequest):
        return _error_response(
            400,
            "invalid_provisioning_request",
            str(exc),
            hint=(
                "Check provisioning fields: requirements/constraints/find_links "
                "must be non-empty strings; offline requests cannot use index URLs "
                "or remote URLs; timeouts must be positive finite seconds."
            ),
        )
    if isinstance(exc, ResolverUnavailableError):
        return _error_response(
            422,
            "resolver_unavailable",
            str(exc),
            hint=(
                "Install the selected resolver (pip >= 23.1 with --python support "
                "or uv), or point resolver_path at a usable executable. No automatic "
                "resolver fallback is attempted."
            ),
        )
    if isinstance(exc, InstallationError):
        return _error_response(
            422,
            "installation_failed",
            str(exc),
            hint=(
                "Inspect resolver output and requirement/constraint/index inputs. "
                "The failed generation was cleaned up and the active revision was "
                "left unchanged."
            ),
            details={
                "resolver": exc.resolver,
                "returncode": exc.returncode,
                "stdout": exc.stdout,
                "stderr": exc.stderr,
            },
        )
    if isinstance(exc, ProbeError):
        return _error_response(
            422,
            "probe_failed",
            str(exc),
            hint=(
                "Target probe validation failed in the staged interpreter. The "
                "generation was cleaned up; check probe_imports and inventory or "
                "inspect server logs for the failed probe."
            ),
        )
    if isinstance(exc, ProvisioningError):
        return _error_response(
            422,
            "provisioning_failed",
            str(exc),
            hint=(
                "Staging failed and cleanup was attempted; the active revision was "
                "left unchanged."
            ),
        )
    return _lifecycle_state_error(exc)


def _lifecycle_state_error(exc: Exception) -> Response | None:
    if isinstance(exc, LifecycleAdapterError):
        return _error_response(
            502,
            "lifecycle_adapter_error",
            str(exc),
            hint=(
                "Durable state committed successfully; live binding adapter sync "
                "failed. Refresh state and re-apply the active revision or restart "
                "the server to resync; do not assume the transaction was rolled back."
            ),
            details={
                "committed": True,
                "revision_id": exc.revision_id,
                "reason": exc.reason,
            },
            extra={
                "committed": True,
                "revision_id": exc.revision_id,
                "reason": exc.reason,
            },
        )
    if isinstance(exc, RevisionConflictError):
        return _error_response(
            409,
            "revision_conflict",
            str(exc),
            hint=(
                "Reload current revision/generation from GET /api/environments and "
                "retry with matching expected_generation/expected_revision. The "
                "active revision was not changed."
            ),
            details={
                "expected_revision": exc.expected_revision,
                "current_revision": exc.current_revision,
                "expected_generation": exc.expected_generation,
                "current_generation": exc.current_generation,
            },
        )
    if isinstance(exc, GenerationNotActiveError):
        return _error_response(
            409,
            "generation_not_active",
            str(exc),
            hint=(
                "Reload the active generation; queued or old generation handles "
                "cannot be retargeted. The active revision was not changed."
            ),
            details={
                "expected_generation": exc.expected_generation,
                "active_generation": exc.active_generation,
            },
        )
    if isinstance(exc, BindingNotFoundError):
        return _error_response(
            404,
            "binding_not_found",
            str(exc),
            hint=(
                "The tool has no binding in the active revision. Inspect "
                "GET /api/environments/tools and the active revision."
            ),
        )
    if isinstance(exc, GenerationQuarantinedError):
        return _error_response(
            423,
            "generation_quarantined",
            str(exc),
            hint=(
                "Resolve the uncertainty (inspect manifest/probe diagnostics), then "
                "clear quarantine explicitly with the clear-quarantine action."
            ),
            details={
                "environment_id": exc.environment_id,
                "generation_id": exc.generation_id,
                "reason": exc.reason,
            },
        )
    if isinstance(exc, AdmissionStoppedError):
        return _error_response(
            409,
            "admission_stopped",
            str(exc),
            hint=(
                "Admission is stopped for this environment or generation. Inspect "
                "GET /api/environments for active/draining/quarantined state."
            ),
        )
    if isinstance(exc, InvalidBindingError):
        return _error_response(
            400,
            "invalid_binding",
            str(exc),
            hint=(
                "Bindings must include tool_id, source_id and module; "
                "environment_id, generation_id and interpreter_path are filled "
                "from the target generation when omitted. Fix the named field. If "
                "an upgrade already staged a generation, it remains staged and "
                "protected from GC."
            ),
        )
    if isinstance(exc, EnvironmentNotFoundError):
        return _error_response(
            404,
            "environment_not_found",
            str(exc),
            hint="List known environments with GET /api/environments.",
        )
    if isinstance(exc, GenerationNotFoundError):
        return _error_response(
            404,
            "generation_not_found",
            str(exc),
            hint="Inspect generations in GET /api/environments/<environment>.",
        )
    if isinstance(exc, RevisionNotFoundError):
        return _error_response(
            404,
            "revision_not_found",
            str(exc),
            hint="List committed revisions with GET /api/environments/revisions.",
        )
    if isinstance(exc, GenerationStateError):
        return _error_response(
            409,
            "generation_state_error",
            str(exc),
            hint=(
                "Inspect the generation status and perform the transition from the "
                "required state; see GET /api/environments/<environment>."
            ),
        )
    if isinstance(exc, StateOwnershipError):
        return _error_response(
            409,
            "state_ownership",
            str(exc),
            hint=(
                "Another live process owns the lifecycle state root. Stop it, or "
                "reopen EnvironmentLifecycle with takeover=True only after "
                "confirming no active work remains."
            ),
            details={"owner_pid": exc.owner_pid},
        )
    if isinstance(exc, LifecycleStateError):
        return _error_response(
            500,
            "lifecycle_state_error",
            str(exc),
            hint=(
                "Lifecycle state is corrupt or unreadable. Inspect .state/state.json "
                "without deleting generation directories."
            ),
        )
    if isinstance(exc, EnvironmentLifecycleError):
        return _error_response(
            500,
            "lifecycle_error",
            str(exc),
            hint="Inspect lifecycle state and server logs.",
        )
    return None


def _call_lifecycle(
    operation: Callable[[], _T],
) -> tuple[_T | None, Response | None]:
    try:
        return operation(), None
    except (EnvironmentLifecycleError, ProvisioningError) as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return None, response


# ============== Diagnostics builders ==============


def _adapter_for_lifecycle(lifecycle: EnvironmentLifecycle) -> Any:
    adapter = getattr(lifecycle, "binding_adapter", None)
    if adapter is None:
        adapter = getattr(lifecycle, "_adapter", None)
    return adapter


def _execution_wired(lifecycle: EnvironmentLifecycle) -> bool:
    adapter = _adapter_for_lifecycle(lifecycle)
    return bool(getattr(adapter, "wires_execution", False))


def _lifecycle_summary(lifecycle: EnvironmentLifecycle) -> dict[str, Any]:
    adapter = _adapter_for_lifecycle(lifecycle)
    is_null = adapter is None or isinstance(adapter, NullEnvironmentBindingAdapter)
    adapter_class = type(adapter).__name__ if adapter is not None else None
    wired = _execution_wired(lifecycle)
    diagnostics: list[dict[str, Any]] = []
    if is_null:
        diagnostics.append(
            {
                "code": "adapter_unbound",
                "severity": "warning",
                "message": "No environment binding adapter is installed.",
                "hint": (
                    "Bindings commit to durable state but no adapter reconciles "
                    "live tool routing. Pass adapter=... to EnvironmentLifecycle."
                ),
            }
        )
    if not wired:
        diagnostics.append(
            {
                "code": "execution_unbound",
                "severity": "warning",
                "message": _EXECUTION_MESSAGE,
                "hint": _EXECUTION_HINT,
            }
        )
    summary = {
        "available": True,
        "root": str(lifecycle.store.root),
        "adapter": {
            "bound": not is_null,
            "class": adapter_class,
            "null_adapter": is_null,
        },
        "execution": {
            "wired": wired,
            "adapter_bound": not is_null,
            "diagnostic": None if wired else "execution_unbound",
        },
        "diagnostics": diagnostics,
    }
    status_fn = getattr(adapter, "status", None)
    if wired and callable(status_fn):
        with contextlib.suppress(Exception):
            summary["adapter_status"] = status_fn()
    return summary


def _diagnostic(
    code: str,
    message: str,
    hint: str,
    *,
    severity: str = "error",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "code": code,
        "severity": severity,
        "message": message,
        "hint": hint,
    }
    payload.update(extra)
    return payload


def _file_probe_diagnostics(
    manifest: Any, environment_id: str, generation_id: str
) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    interpreter = manifest.interpreter_path
    try:
        interpreter_ok = os.path.isfile(interpreter) and os.access(interpreter, os.X_OK)
    except OSError:
        interpreter_ok = False
    if not interpreter_ok:
        diagnostics.append(
            _diagnostic(
                "interpreter_missing",
                f"Target interpreter is missing or not executable: {interpreter}",
                "The generation directory or venv is incomplete. Quarantine it, "
                "collect garbage when safe, and reinstall the generation.",
                environment_id=environment_id,
                generation_id=generation_id,
            )
        )
    if not os.path.isdir(manifest.venv_path):
        diagnostics.append(
            _diagnostic(
                "venv_missing",
                f"Managed virtual environment directory is missing: {manifest.venv_path}",
                "The generation directory is incomplete; inspect the filesystem "
                "before clearing quarantine or rolling back to this generation.",
                environment_id=environment_id,
                generation_id=generation_id,
            )
        )
    if manifest.probe.ok is not True:
        diagnostics.append(
            _diagnostic(
                "probe_not_ok",
                "Stored target probe evidence reports ok=false.",
                "Re-stage the generation and inspect the probe diagnostics.",
                environment_id=environment_id,
                generation_id=generation_id,
            )
        )
    for item in manifest.probe.imports:
        if not item.ok:
            diagnostics.append(
                _diagnostic(
                    "import_failed",
                    f"Probe import '{item.module}' failed in the target interpreter: "
                    f"{item.error or 'unknown error'}",
                    "Install the distribution that provides the module or remove it "
                    "from probe_imports and re-stage.",
                    environment_id=environment_id,
                    generation_id=generation_id,
                    module=item.module,
                )
            )
    return diagnostics


def _generation_manifest_diagnostics(
    lifecycle: EnvironmentLifecycle, generation_id: str, manifest_path: str | None
) -> dict[str, Any]:
    environment_id = ""
    result: dict[str, Any] = {
        "manifest": None,
        "manifest_error": None,
        "requirements": [],
        "constraints": [],
        "find_links": [],
        "index_url": None,
        "extra_index_urls": [],
        "offline": None,
        "no_deps": None,
        "resolver": None,
        "resolver_version": None,
        "python_version": None,
        "interpreter_path": None,
        "venv_path": None,
        "inventory": [],
        "probe": None,
        "diagnostics": [],
        "runtime": {
            "python_version": None,
            "interpreter_path": None,
            "venv_path": None,
            "interpreter_exists": False,
            "venv_exists": False,
        },
    }
    if not manifest_path:
        result["manifest_error"] = {
            "code": "manifest_path_missing",
            "message": "No manifest path is recorded for this generation.",
            "hint": "Inspect the lifecycle state and quarantine the generation.",
        }
        return result
    try:
        manifest = load_manifest(manifest_path)
    except Exception as exc:  # corrupt/missing manifests are diagnostics, not 500s
        result["manifest_error"] = {
            "code": "manifest_unavailable",
            "message": str(exc),
            "hint": (
                "Generation manifest is missing or invalid. Inspect the generation "
                "directory, quarantine the generation if uncertain, and reinstall "
                "before rollback."
            ),
        }
        return result
    environment_id = manifest.environment_id
    try:
        interpreter_ok = os.path.isfile(manifest.interpreter_path) and os.access(
            manifest.interpreter_path, os.X_OK
        )
    except OSError:
        interpreter_ok = False
    venv_ok = os.path.isdir(manifest.venv_path)
    result.update(
        {
            "manifest": manifest.to_dict(),
            "requirements": list(manifest.requirements),
            "constraints": list(manifest.constraints),
            "find_links": list(manifest.find_links),
            "index_url": manifest.index_url,
            "extra_index_urls": list(manifest.extra_index_urls),
            "offline": manifest.offline,
            "no_deps": manifest.no_deps,
            "resolver": manifest.resolver,
            "resolver_version": manifest.resolver_version,
            "python_version": manifest.python_version,
            "interpreter_path": manifest.interpreter_path,
            "venv_path": manifest.venv_path,
            "inventory": [item.to_dict() for item in manifest.inventory],
            "probe": manifest.probe.to_dict(),
            "diagnostics": _file_probe_diagnostics(
                manifest, environment_id, manifest.generation_id
            ),
            "runtime": {
                "python_version": manifest.python_version,
                "interpreter_path": manifest.interpreter_path,
                "venv_path": manifest.venv_path,
                "interpreter_exists": interpreter_ok,
                "venv_exists": venv_ok,
            },
        }
    )
    return result


def _augment_generation(
    lifecycle: EnvironmentLifecycle, view: Mapping[str, Any]
) -> dict[str, Any]:
    environment_id = str(view.get("environment_id", ""))
    generation_id = str(view.get("generation_id", ""))
    manifest_path = view.get("manifest_path")
    diagnostics = _generation_manifest_diagnostics(
        lifecycle,
        generation_id,
        str(manifest_path) if manifest_path else None,
    )
    merged = {**view, **diagnostics}
    if environment_id and manifest_path:
        # Add context to diagnostics that originate from the manifest loader.
        for item in merged.get("diagnostics", []):
            item.setdefault("environment_id", environment_id)
            item.setdefault("generation_id", generation_id)
    quarantine_reason = view.get("quarantine_reason")
    if quarantine_reason:
        merged["diagnostics"] = [
            _diagnostic(
                "generation_quarantined",
                f"Generation is quarantined: {quarantine_reason}",
                "Inspect manifest/probe diagnostics and the recovery report, then "
                "clear quarantine explicitly once the state is understood.",
                environment_id=environment_id,
                generation_id=generation_id,
            ),
            *merged.get("diagnostics", []),
        ]
    return merged


def _environment_detail(
    lifecycle: EnvironmentLifecycle, environment_id: str
) -> dict[str, Any]:
    status = lifecycle.environment_status(environment_id)
    generations = status.get("generations", [])
    status = {
        **status,
        "generations": [_augment_generation(lifecycle, item) for item in generations],
    }
    return status


def _all_environment_details(lifecycle: EnvironmentLifecycle) -> list[dict[str, Any]]:
    return [
        _environment_detail(lifecycle, env_id)
        for env_id in lifecycle.list_environments()
    ]


def _recovery_diagnostics(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    if report.get("restarted"):
        diagnostics.append(
            _diagnostic(
                "restart_reconciled",
                f"Restart reconciliation ran; rebuilt revision "
                f"{report.get('rebuilt_revision')}.",
                "Review quarantined generations and orphaned lease counts before "
                "resuming admission.",
                severity="info",
            )
        )
    orphaned = report.get("orphaned_leases", 0)
    if orphaned:
        diagnostics.append(
            _diagnostic(
                "orphaned_leases",
                f"{orphaned} orphaned in-flight lease(s) were cleared on restart; "
                "work was never replayed.",
                "Inspect executions that were in flight and re-submit only when safe.",
                severity="warning",
            )
        )
    quarantined = report.get("quarantined", [])
    if quarantined:
        diagnostics.append(
            _diagnostic(
                "quarantined_generations",
                f"{len(quarantined)} generation(s) are quarantined after restart.",
                "Inspect each generation's manifest/probe diagnostics, validate the "
                "filesystem, then clear quarantine explicitly.",
                severity="warning",
                quarantined=list(quarantined),
            )
        )
    retired = report.get("retired_drains", [])
    if retired:
        diagnostics.append(
            _diagnostic(
                "drains_retired",
                f"{len(retired)} completed drain(s) were retired on restart.",
                "No action required; these generations are eligible for GC once "
                "unpinned.",
                severity="info",
            )
        )
    if report.get("replayed"):
        diagnostics.append(
            _diagnostic(
                "replay_reported",
                "Recovery reported replayed=true, which is unexpected.",
                "Inspect server logs; environment work must never be replayed.",
            )
        )
    return diagnostics


def _active_revision_and_bindings(
    lifecycle: EnvironmentLifecycle,
) -> tuple[Revision | None, list[Binding]]:
    revision = lifecycle.active_revision()
    if revision is None:
        return None, []
    return revision, list(revision.bindings)


def _generation_status_fields(
    lifecycle: EnvironmentLifecycle, environment_id: str, generation_id: str
) -> dict[str, Any]:
    try:
        view = lifecycle.generation_status(environment_id, generation_id)
    except EnvironmentLifecycleError as exc:
        return {
            "generation_status": None,
            "active_leases": None,
            "generation_diagnostics": [
                _diagnostic(
                    "generation_status_unavailable",
                    str(exc),
                    "Reload environments; the active revision may reference a "
                    "generation removed from lifecycle state.",
                    severity="warning",
                )
            ],
        }
    diagnostics: list[dict[str, Any]] = []
    if view.status == "quarantined":
        diagnostics.append(
            _diagnostic(
                "generation_quarantined",
                f"Generation is quarantined: {view.quarantine_reason or 'unknown'}",
                "Inspect diagnostics and clear quarantine explicitly after review.",
                severity="warning",
            )
        )
    return {
        "generation_status": view.status,
        "active_leases": view.active_leases,
        "quarantine_reason": view.quarantine_reason,
        "generation_diagnostics": diagnostics,
    }


def _source_diagnostics(
    lifecycle: EnvironmentLifecycle,
    bindings: Sequence[Binding],
    revision_id: int | None,
) -> list[dict[str, Any]]:
    wired = _execution_wired(lifecycle)
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for binding in bindings:
        key = (
            binding.source_id,
            binding.environment_id,
            binding.generation_id,
            binding.module,
            binding.interpreter_path,
            binding.package_id or "",
        )
        group = groups.get(key)
        if group is None:
            group = {
                "source_id": binding.source_id,
                "environment_id": binding.environment_id,
                "generation_id": binding.generation_id,
                "module": binding.module,
                "qualname": binding.qualname,
                "interpreter_path": binding.interpreter_path,
                "package_id": binding.package_id,
                "active_revision": revision_id,
                "execution_wired": wired,
                "tool_ids": [],
                "bindings": [],
                "diagnostics": [],
            }
            groups[key] = group
        elif group["qualname"] != binding.qualname:
            # A source may export several callables with distinct qualnames;
            # source-level qualname is then not a single value.
            group["qualname"] = None
        cast(list[str], group["tool_ids"]).append(binding.tool_id)
        cast(list[dict[str, Any]], group["bindings"]).append(binding.to_dict())
    result: list[dict[str, Any]] = []
    for group in groups.values():
        group["tool_ids"].sort()
        group["bindings"].sort(key=lambda item: item["tool_id"])
        group.update(
            _generation_status_fields(
                lifecycle, group["environment_id"], group["generation_id"]
            )
        )
        if group["generation_diagnostics"]:
            group["diagnostics"].extend(group.pop("generation_diagnostics"))
        else:
            group.pop("generation_diagnostics")
        result.append(group)
    result.sort(
        key=lambda item: (
            item["source_id"],
            item["environment_id"],
            item["module"],
            item["qualname"] or "",
        )
    )
    return result


def _tool_diagnostics(
    lifecycle: EnvironmentLifecycle,
    bindings: Sequence[Binding],
    revision_id: int | None,
) -> list[dict[str, Any]]:
    wired = _execution_wired(lifecycle)
    result: list[dict[str, Any]] = []
    for binding in bindings:
        row = binding.to_dict()
        row["active_revision"] = revision_id
        row["execution_wired"] = wired
        row.update(
            _generation_status_fields(
                lifecycle, binding.environment_id, binding.generation_id
            )
        )
        diagnostics = list(row.pop("generation_diagnostics", []))
        if binding.schema is None:
            diagnostics.append(
                _diagnostic(
                    "schema_missing",
                    "Binding has no stored schema snapshot.",
                    "Commit a binding with a schema once target discovery provides "
                    "one; the tool metadata may be incomplete.",
                    severity="warning",
                )
            )
        if not row.get("execution_wired"):
            diagnostics.append(
                _diagnostic(
                    "execution_unbound",
                    _EXECUTION_MESSAGE,
                    _EXECUTION_HINT,
                    severity="info",
                )
            )
        row["diagnostics"] = diagnostics
        result.append(row)
    result.sort(key=lambda item: item["tool_id"])
    return result


def _package_diagnostics_from_details(
    details: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    generations: list[dict[str, Any]] = []
    package_map: dict[str, list[dict[str, Any]]] = {}
    for detail in details:
        environment_id = detail.get("environment_id")
        for generation in detail.get("generations", []):
            inventory = list(generation.get("inventory", []))
            entry = {
                "environment_id": environment_id,
                "generation_id": generation.get("generation_id"),
                "status": generation.get("status"),
                "manifest_path": generation.get("manifest_path"),
                "manifest_error": generation.get("manifest_error"),
                "requirements": list(generation.get("requirements", [])),
                "constraints": list(generation.get("constraints", [])),
                "find_links": list(generation.get("find_links", [])),
                "index_url": generation.get("index_url"),
                "offline": generation.get("offline"),
                "no_deps": generation.get("no_deps"),
                "resolver": generation.get("resolver"),
                "resolver_version": generation.get("resolver_version"),
                "python_version": generation.get("python_version"),
                "interpreter_path": generation.get("interpreter_path"),
                "inventory": inventory,
                "probe": generation.get("probe"),
                "diagnostics": list(generation.get("diagnostics", [])),
            }
            generations.append(entry)
            for dist in inventory:
                name = str(dist.get("name", ""))
                package_map.setdefault(name, []).append(
                    {
                        "environment_id": environment_id,
                        "generation_id": generation.get("generation_id"),
                        "version": dist.get("version"),
                        "status": generation.get("status"),
                    }
                )
    packages = [
        {
            "name": name,
            "installs": sorted(
                package_map[name],
                key=lambda item: (
                    str(item["environment_id"]),
                    str(item["generation_id"]),
                ),
            ),
        }
        for name in sorted(package_map)
    ]
    return {"packages": packages, "generations": generations, "count": len(packages)}


def _revision_summary(revision: Revision) -> dict[str, Any]:
    return {
        "revision_id": revision.revision_id,
        "created_at": revision.created_at,
        "kind": revision.kind,
        "parent_revision": revision.parent_revision,
        "environment_id": revision.environment_id,
        "generation_id": revision.generation_id,
        "previous_generation_id": revision.previous_generation_id,
        "republished_from": revision.republished_from,
        "binding_count": len(revision.bindings),
        "environments": [
            {
                "environment_id": snapshot.environment_id,
                "generation_id": snapshot.generation_id,
                "python_version": snapshot.python_version,
                "binding_count": len(snapshot.bindings),
                "inventory_count": len(snapshot.inventory),
            }
            for snapshot in revision.environments
        ],
    }


def _snapshot_for_generation(
    revision: Revision | None, environment_id: str, generation_id: str
) -> EnvironmentSnapshot | None:
    if revision is None:
        return None
    snapshot = revision.snapshot_for(environment_id)
    if snapshot is None or snapshot.generation_id != generation_id:
        return None
    return snapshot


def _build_overview(lifecycle: EnvironmentLifecycle) -> dict[str, Any]:
    details = _all_environment_details(lifecycle)
    revision, bindings = _active_revision_and_bindings(lifecycle)
    packages = _package_diagnostics_from_details(details)
    sources = _source_diagnostics(
        lifecycle, bindings, revision.revision_id if revision else None
    )
    tools = _tool_diagnostics(
        lifecycle, bindings, revision.revision_id if revision else None
    )
    summary = _lifecycle_summary(lifecycle)
    recovery = lifecycle.recovery_report.to_dict()
    revisions = [_revision_summary(item) for item in lifecycle.list_revisions()]
    diagnostics = list(summary["diagnostics"])
    diagnostics.extend(_recovery_diagnostics(recovery))
    for detail in details:
        for generation in detail.get("generations", []):
            diagnostics.extend(generation.get("diagnostics", []))
    return {
        "available": True,
        "lifecycle": summary,
        "recovery_report": recovery,
        "recovery_diagnostics": _recovery_diagnostics(recovery),
        "active_revision": revision.revision_id if revision is not None else None,
        "active_revision_detail": (
            _revision_summary(revision) if revision is not None else None
        ),
        "revisions": revisions,
        "environments": details,
        "packages": packages["packages"],
        "package_generations": packages["generations"],
        "sources": sources,
        "tools": tools,
        "diagnostics": diagnostics,
        "capabilities": [
            "stage",
            "commit",
            "upgrade",
            "rollback",
            "uninstall",
            "quarantine",
            "clear_quarantine",
            "drain_observe",
            "gc_dry_run",
            "gc_collect",
            "inspect",
        ],
    }


def _revision_action_response(
    lifecycle: EnvironmentLifecycle, environment_id: str, revision: Revision
) -> Response:
    try:
        detail = _environment_detail(lifecycle, environment_id)
    except EnvironmentLifecycleError:
        detail = None
    return _json_response(
        {
            "revision": revision.to_dict(),
            "active_revision": revision.revision_id,
            "environment": detail,
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


def _generation_response(
    lifecycle: EnvironmentLifecycle, environment_id: str, generation_id: str
) -> Response:
    try:
        view = lifecycle.generation_status(environment_id, generation_id)
        drain = lifecycle.drain_status(environment_id, generation_id)
    except EnvironmentLifecycleError as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return response
    revision, _ = _active_revision_and_bindings(lifecycle)
    snapshot = _snapshot_for_generation(revision, environment_id, generation_id)
    payload = _augment_generation(lifecycle, view.to_dict())
    return _json_response(
        {
            "available": True,
            "lifecycle": _lifecycle_summary(lifecycle),
            "generation": payload,
            "drain": drain.to_dict(),
            "bindings": (
                [binding.to_dict() for binding in snapshot.bindings]
                if snapshot is not None
                else []
            ),
        }
    )


# ============== Read handlers ==============


def _get_environments(request: Request) -> Response:
    lifecycle = getattr(_app(request), "environment_lifecycle", None)
    if lifecycle is None:
        return _json_response(_unbound_payload())
    result, error = _call_lifecycle(lambda: _build_overview(lifecycle))
    return error if error is not None else _json_response(result)


def _get_environment_packages(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None

    def build() -> dict[str, Any]:
        details = _all_environment_details(lifecycle)
        payload = _package_diagnostics_from_details(details)
        return {
            "available": True,
            **payload,
            "lifecycle": _lifecycle_summary(lifecycle),
        }

    result, failure = _call_lifecycle(build)
    return failure if failure is not None else _json_response(result)


def _get_environment_sources(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None

    def build() -> dict[str, Any]:
        revision, bindings = _active_revision_and_bindings(lifecycle)
        sources = _source_diagnostics(
            lifecycle, bindings, revision.revision_id if revision is not None else None
        )
        return {
            "available": True,
            "active_revision": revision.revision_id if revision is not None else None,
            "sources": sources,
            "count": len(sources),
            "lifecycle": _lifecycle_summary(lifecycle),
        }

    result, failure = _call_lifecycle(build)
    return failure if failure is not None else _json_response(result)


def _get_environment_tools(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None

    def build() -> dict[str, Any]:
        revision, bindings = _active_revision_and_bindings(lifecycle)
        tools = _tool_diagnostics(
            lifecycle, bindings, revision.revision_id if revision is not None else None
        )
        return {
            "available": True,
            "active_revision": revision.revision_id if revision is not None else None,
            "tools": tools,
            "count": len(tools),
            "lifecycle": _lifecycle_summary(lifecycle),
        }

    result, failure = _call_lifecycle(build)
    return failure if failure is not None else _json_response(result)


def _get_environment_revisions(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None

    def build() -> dict[str, Any]:
        revisions = [item.to_dict() for item in lifecycle.list_revisions()]
        active = lifecycle.active_revision()
        return {
            "available": True,
            "active_revision": active.revision_id if active is not None else None,
            "revisions": revisions,
            "count": len(revisions),
            "lifecycle": _lifecycle_summary(lifecycle),
        }

    result, failure = _call_lifecycle(build)
    return failure if failure is not None else _json_response(result)


def _get_environment_revision(request: Request, revision_id: int) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    result, failure = _call_lifecycle(lambda: lifecycle.get_revision(revision_id))
    if failure is not None:
        return failure
    assert result is not None
    return _json_response(
        {
            "available": True,
            "revision": result.to_dict(),
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


def _get_environment_recovery(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    report = lifecycle.recovery_report.to_dict()
    return _json_response(
        {
            "available": True,
            "recovery_report": report,
            "diagnostics": _recovery_diagnostics(report),
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


def _unwrap_environment_id(environment_id: str) -> Response | str:
    decoded = urllib.parse.unquote(environment_id)
    if not decoded:
        return _error_response(
            400, "invalid_request", "environment_id must not be empty"
        )
    return decoded


def _get_environment(request: Request, environment_id: str) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    decoded = _unwrap_environment_id(environment_id)
    if isinstance(decoded, Response):
        return decoded
    result, failure = _call_lifecycle(lambda: _environment_detail(lifecycle, decoded))
    if failure is not None:
        return failure
    assert result is not None
    revision, bindings = _active_revision_and_bindings(lifecycle)
    env_bindings = [
        binding for binding in bindings if binding.environment_id == decoded
    ]
    packages = _package_diagnostics_from_details([result])
    sources = _source_diagnostics(
        lifecycle,
        env_bindings,
        revision.revision_id if revision is not None else None,
    )
    tools = _tool_diagnostics(
        lifecycle,
        env_bindings,
        revision.revision_id if revision is not None else None,
    )
    return _json_response(
        {
            "available": True,
            "lifecycle": _lifecycle_summary(lifecycle),
            "environment": result,
            "packages": packages["packages"],
            "package_generations": packages["generations"],
            "sources": sources,
            "tools": tools,
        }
    )


def _get_environment_generation(
    request: Request, environment_id: str, generation_id: str
) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    gen = urllib.parse.unquote(generation_id)
    if not gen:
        return _error_response(
            400, "invalid_request", "generation_id must not be empty"
        )
    return _generation_response(lifecycle, env, gen)


def _get_generation_drain(
    request: Request, environment_id: str, generation_id: str
) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    gen = urllib.parse.unquote(generation_id)
    raw_wait = (request.query_params.get("wait") or [None])[0]
    wait: float | None = None
    if raw_wait is not None:
        if not isinstance(raw_wait, str) or not raw_wait.strip():
            return _error_response(
                400,
                "invalid_request",
                "'wait' must be a finite number of seconds between 0 and 300",
                hint="Omit wait for an immediate observation, or pass wait=5.",
            )
        try:
            wait = float(raw_wait)
        except ValueError:
            return _error_response(
                400,
                "invalid_request",
                "'wait' must be a finite number of seconds between 0 and 300",
                hint="Omit wait for an immediate observation, or pass wait=5.",
            )
        if not math.isfinite(wait) or wait < 0 or wait > _MAX_DRAIN_WAIT:
            return _error_response(
                400,
                "invalid_request",
                "'wait' must be a finite number of seconds between 0 and 300",
                hint="Drain observation never interrupts active leases.",
            )
    try:
        if wait is None:
            status = lifecycle.drain_status(env, gen)
            observed = status.drained
        else:
            observed = lifecycle.wait_for_drain(env, gen, timeout=wait)
            status = lifecycle.drain_status(env, gen)
    except (EnvironmentLifecycleError, ProvisioningError) as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return response
    return _json_response(
        {
            "available": True,
            "drain": status.to_dict(),
            "waited": wait is not None,
            "wait_seconds": wait,
            "observed_drained": observed,
            "drained": status.drained,
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


# ============== Mutation handlers ==============


def _stage_environment(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    refusal = _refuse_unauthenticated_provisioning(request)
    if refusal is not None:
        return refusal
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    try:
        provisioning = _parse_provisioning_request(data)
    except ProvisioningError as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return response
    staged, failure = _call_lifecycle(lambda: lifecycle.stage(provisioning))
    if failure is not None:
        return failure
    assert staged is not None
    detail, detail_failure = _call_lifecycle(
        lambda: _environment_detail(lifecycle, staged.environment_id)
    )
    if detail_failure is not None:
        return detail_failure
    assert detail is not None
    return _json_response(
        {
            "staged": staged.to_dict(),
            "environment": detail,
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


def _commit_environment(request: Request, environment_id: str) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    generation_id = data.get("generation_id")
    if not isinstance(generation_id, str) or not generation_id.strip():
        return _error_response(
            400,
            "invalid_request",
            "'generation_id' is required",
            hint="Stage a generation first, then commit it with its generation id.",
        )
    generation_id = generation_id.strip()
    cas, cas_error = _parse_expected_state(data)
    if cas_error is not None:
        return cas_error
    assert cas is not None
    expected_generation, expected_revision = cas
    try:
        bindings = _parse_bindings(
            data,
            environment_id=env,
            generation_id=generation_id,
            lifecycle=lifecycle,
        )
    except InvalidBindingError as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return response
    revision, failure = _call_lifecycle(
        lambda: lifecycle.commit(
            env,
            generation_id,
            bindings,
            expected_generation=expected_generation,
            expected_revision=expected_revision,
        )
    )
    if failure is not None:
        return failure
    assert revision is not None
    return _revision_action_response(lifecycle, env, revision)


def _upgrade_environment(request: Request, environment_id: str) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    refusal = _refuse_unauthenticated_provisioning(request)
    if refusal is not None:
        return refusal
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    cas, cas_error = _parse_expected_state(data)
    if cas_error is not None:
        return cas_error
    assert cas is not None
    expected_generation, expected_revision = cas

    def resolve_bindings(staged: Any) -> list[Binding]:
        return _parse_bindings(
            data,
            environment_id=staged.environment_id,
            generation_id=staged.generation_id,
            interpreter_path=str(staged.interpreter_path),
        )

    try:
        provisioning = _parse_provisioning_request(
            data,
            environment_id=env,
            action_fields=frozenset(
                {"bindings", "expected_generation", "expected_revision"}
            ),
        )
        revision, failure = _call_lifecycle(
            lambda: lifecycle.upgrade(
                provisioning,
                resolve_bindings,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
        )
    except ProvisioningError as exc:
        response = _lifecycle_error_response(exc)
        if response is None:  # pragma: no cover - defensive fallback
            raise
        return response
    if failure is not None:
        return failure
    assert revision is not None
    return _revision_action_response(lifecycle, env, revision)


def _rollback_environment(request: Request, environment_id: str) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    cas, cas_error = _parse_expected_state(data)
    if cas_error is not None:
        return cas_error
    assert cas is not None
    expected_generation, expected_revision = cas
    target_generation = data.get("target_generation")
    if target_generation is not None and not isinstance(target_generation, str):
        return _error_response(
            400,
            "invalid_request",
            "'target_generation' must be a string or null",
            hint="Choose a generation from rollback_pins or omit it for the newest pin.",
        )
    revision, failure = _call_lifecycle(
        lambda: lifecycle.rollback(
            env,
            expected_generation=expected_generation,
            expected_revision=expected_revision,
            target_generation=target_generation,
        )
    )
    if failure is not None:
        return failure
    assert revision is not None
    return _revision_action_response(lifecycle, env, revision)


def _uninstall_environment(request: Request, environment_id: str) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    cas, cas_error = _parse_expected_state(data)
    if cas_error is not None:
        return cas_error
    assert cas is not None
    expected_generation, expected_revision = cas
    revision, failure = _call_lifecycle(
        lambda: lifecycle.uninstall(
            env,
            expected_generation=expected_generation,
            expected_revision=expected_revision,
        )
    )
    if failure is not None:
        return failure
    assert revision is not None
    return _revision_action_response(lifecycle, env, revision)


def _quarantine_generation(
    request: Request, environment_id: str, generation_id: str
) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    gen = urllib.parse.unquote(generation_id)
    data, body_error = _parse_body(request)
    if body_error is not None:
        return body_error
    assert data is not None
    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return _error_response(
            400,
            "invalid_request",
            "'reason' is required",
            hint="Explain why the generation is uncertain; the reason is stored "
            "with the quarantine.",
        )
    _, failure = _call_lifecycle(lambda: lifecycle.quarantine(env, gen, reason.strip()))
    if failure is not None:
        return failure
    return _generation_response(lifecycle, env, gen)


def _clear_generation_quarantine(
    request: Request, environment_id: str, generation_id: str
) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    env = _unwrap_environment_id(environment_id)
    if isinstance(env, Response):
        return env
    gen = urllib.parse.unquote(generation_id)
    _, body_error = _parse_body(request, required=False)
    if body_error is not None:
        return body_error
    _, failure = _call_lifecycle(lambda: lifecycle.clear_quarantine(env, gen))
    if failure is not None:
        return failure
    return _generation_response(lifecycle, env, gen)


def _collect_garbage(request: Request) -> Response:
    lifecycle, error = _require_lifecycle(request)
    if error is not None:
        return error
    assert lifecycle is not None
    data, body_error = _parse_body(request, required=False)
    if body_error is not None:
        return body_error
    assert data is not None
    unknown = sorted(set(data) - {"dry_run"})
    if unknown:
        return _error_response(
            400,
            "invalid_request",
            "unexpected garbage-collection field(s): " + ", ".join(unknown),
            hint="Send {'dry_run': true} to preview or {'dry_run': false} to collect.",
        )
    dry_run = data.get("dry_run", True)
    if not isinstance(dry_run, bool):
        return _error_response(
            400,
            "invalid_request",
            "'dry_run' must be a boolean",
            hint="Use true to preview and false to collect retired generations.",
        )
    result, failure = _call_lifecycle(
        lambda: lifecycle.collect_garbage(dry_run=dry_run)
    )
    if failure is not None:
        return failure
    assert result is not None
    return _json_response(
        {
            "result": result.to_dict(),
            "dry_run": result.dry_run,
            "collect": not result.dry_run,
            "lifecycle": _lifecycle_summary(lifecycle),
        }
    )


def setup_environment_routes(app: AdminApp) -> None:
    """Register environment admin routes on *app*.

    Static routes are registered before the ``<environment_id>`` routes because
    the vendored router selects the first matching route in declaration order.
    """
    app.get("/api/environments")(_get_environments)
    app.get("/api/environments/packages")(_get_environment_packages)
    app.get("/api/environments/sources")(_get_environment_sources)
    app.get("/api/environments/tools")(_get_environment_tools)
    app.get("/api/environments/revisions")(_get_environment_revisions)
    app.get("/api/environments/revisions/<int:revision_id>")(_get_environment_revision)
    app.get("/api/environments/recovery")(_get_environment_recovery)
    app.post("/api/environments/stage")(_stage_environment)
    app.post("/api/environments/gc")(_collect_garbage)
    app.get("/api/environments/<environment_id>")(_get_environment)
    app.get("/api/environments/<environment_id>/generations/<generation_id>")(
        _get_environment_generation
    )
    app.get("/api/environments/<environment_id>/generations/<generation_id>/drain")(
        _get_generation_drain
    )
    app.post("/api/environments/<environment_id>/commit")(_commit_environment)
    app.post("/api/environments/<environment_id>/upgrade")(_upgrade_environment)
    app.post("/api/environments/<environment_id>/rollback")(_rollback_environment)
    app.post("/api/environments/<environment_id>/uninstall")(_uninstall_environment)
    app.post(
        "/api/environments/<environment_id>/generations/<generation_id>/quarantine"
    )(_quarantine_generation)
    app.post(
        "/api/environments/<environment_id>/generations/"
        "<generation_id>/clear-quarantine"
    )(_clear_generation_quarantine)


__all__ = ["setup_environment_routes"]
