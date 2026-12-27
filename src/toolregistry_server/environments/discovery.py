"""Environment-bound source discovery and registration.

Discovery runs in the target interpreter through Core's public
``EnvironmentWorker``; the Server host never imports the target module.  The
resulting callables are converted to durable :class:`Binding` objects with
Core's deterministic source/tool identities and committed through the
lifecycle so the binding adapter publishes live routes only after the
transaction succeeds.
"""

from __future__ import annotations

import copy
import dataclasses
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .core_api import (
    DISCOVERY_CAPABILITIES,
    close_environment_worker,
    open_environment_worker,
    require_core_environment,
    worker_diagnostics,
)
from .errors import (
    EnvironmentLifecycleError,
    GenerationStateError,
)
from .models import Binding
from .provisioning import (
    EnvironmentManifest,
    InstallationError,
    InvalidProvisioningRequest,
    ProbeError,
    ProvisioningError,
    ProvisioningRequest,
    ResolverUnavailableError,
    load_manifest,
    new_generation_id,
)

#: Character set the strict model APIs accept.
_STRICT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: Provisioning request fields persisted in a generation manifest.
_MANIFEST_REQUEST_DEFAULTS: dict[str, Any] = {
    "requirements": (),
    "constraints": (),
    "find_links": (),
    "index_url": None,
    "extra_index_urls": (),
    "offline": False,
    "no_deps": False,
    "resolver": "pip",
    "probe_imports": (),
}


class EnvironmentSourceError(ValueError):
    """Raised when an environment-bound source cannot be discovered or bound.

    Attributes:
        code: Stable machine-readable error code.
        diagnostics: Structured discovery diagnostics, when available.
        details: Optional extra details.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "environment_source_error",
        diagnostics: Sequence[Mapping[str, Any]] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.diagnostics = tuple(dict(item) for item in diagnostics)
        self.details = dict(details or {})


@dataclass(frozen=True)
class EnvironmentDiscovery:
    """Result of one target-interpreter discovery request."""

    environment_id: str
    generation_id: str
    interpreter_path: str
    python_version: str
    manifest_path: str
    module: str
    qualname: str | None
    manifest: EnvironmentManifest
    result: Any


def _invalid_names(names: Sequence[str]) -> list[str]:
    return sorted(name for name in names if not _STRICT_NAME.match(name))


def _diagnostics_to_dicts(diagnostics: Sequence[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for diagnostic in diagnostics:
        to_dict = getattr(diagnostic, "to_dict", None)
        if callable(to_dict):
            result.append(to_dict())
        elif isinstance(diagnostic, Mapping):
            result.append(dict(diagnostic))
    return result


def _diagnostic_summary(diagnostics: Sequence[Mapping[str, Any]]) -> str:
    parts: list[str] = []
    for item in diagnostics:
        code = item.get("code", "diagnostic")
        message = item.get("message", "")
        path = item.get("path") or []
        where = ".".join(str(part) for part in path) if path else ""
        parts.append(f"{code}: {message}" + (f" [{where}]" if where else ""))
    return "; ".join(parts)


def _resolve_generation(
    lifecycle: Any,
    environment_id: str,
    generation_id: str | None,
) -> tuple[str, str, EnvironmentManifest, dict[str, Any]]:
    """Resolve a staged/active generation manifest for discovery."""
    if not isinstance(environment_id, str) or not environment_id.strip():
        raise EnvironmentSourceError(
            "'environment_id' is required for an environment-bound source",
            code="invalid_environment_source",
        )
    try:
        env_status = lifecycle.environment_status(environment_id)
    except EnvironmentLifecycleError as exc:
        raise EnvironmentSourceError(str(exc), code="environment_not_found") from exc
    generations = list(env_status.get("generations", []))
    by_id = {
        str(item.get("generation_id")): item
        for item in generations
        if isinstance(item, Mapping) and item.get("generation_id")
    }
    chosen = generation_id
    if chosen is None:
        active = env_status.get("active_generation")
        if active:
            chosen = str(active)
        else:
            staged = [
                str(item.get("generation_id"))
                for item in generations
                if isinstance(item, Mapping)
                and item.get("status") == "staged"
                and item.get("generation_id")
            ]
            if len(staged) == 1:
                chosen = staged[0]
            elif len(staged) > 1:
                raise EnvironmentSourceError(
                    "multiple staged generations exist; pass 'generation_id' "
                    f"to choose one of: {', '.join(sorted(staged))}",
                    code="generation_required",
                    details={"staged_generations": sorted(staged)},
                )
            else:
                raise EnvironmentSourceError(
                    f"environment '{environment_id}' has no active or staged "
                    "generation to discover in; stage a generation first",
                    code="no_generation",
                )
    chosen = str(chosen)
    view = by_id.get(chosen)
    if view is None:
        try:
            view = lifecycle.generation_status(environment_id, chosen).to_dict()
        except EnvironmentLifecycleError as exc:
            raise EnvironmentSourceError(str(exc), code="generation_not_found") from exc
    status = str(view.get("status", ""))
    if status == "quarantined":
        raise EnvironmentSourceError(
            f"generation '{chosen}' of environment '{environment_id}' is "
            "quarantined; clear quarantine before discovering or binding sources",
            code="generation_quarantined",
        )
    if status not in ("active", "staged"):
        raise EnvironmentSourceError(
            f"generation '{chosen}' of environment '{environment_id}' is "
            f"{status}; only active or staged generations can be discovered",
            code="generation_not_discoverable",
        )
    manifest_path = lifecycle.store.manifest_path(environment_id, chosen)
    try:
        manifest = load_manifest(manifest_path)
    except ProvisioningError as exc:
        raise EnvironmentSourceError(
            f"manifest for {environment_id}/{chosen} is unavailable: {exc}",
            code="manifest_unavailable",
        ) from exc
    if manifest.environment_id != environment_id:
        raise EnvironmentSourceError(
            f"manifest environment_id '{manifest.environment_id}' does not "
            f"match '{environment_id}'",
            code="manifest_identity_mismatch",
        )
    if manifest.generation_id != chosen:
        raise EnvironmentSourceError(
            f"manifest generation_id '{manifest.generation_id}' does not "
            f"match '{chosen}'",
            code="manifest_identity_mismatch",
        )
    return chosen, str(manifest_path), manifest, env_status


def _validate_discovery_inputs(module: Any, qualname: Any, timeout: Any) -> None:
    if not isinstance(module, str) or not module.strip():
        raise EnvironmentSourceError(
            "'module' is required for an environment-bound source",
            code="invalid_environment_source",
            diagnostics=(),
        )
    if qualname is not None and (not isinstance(qualname, str) or not qualname.strip()):
        raise EnvironmentSourceError(
            "'qualname'/'object' must be a non-empty string when provided",
            code="invalid_environment_source",
        )
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise EnvironmentSourceError(
            "'timeout' must be a positive finite number of seconds",
            code="invalid_environment_source",
        )


def _discover_in_worker(
    environment: Any,
    worker: Any,
    *,
    module: str,
    qualname: str | None,
    deadline: float | None,
) -> Any:
    payload = environment.build_discovery_payload(
        module, qualname=qualname or None, selection=None
    )
    remaining = None
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("environment discovery exceeded timeout after handshake")
    raw = worker.discover(payload, timeout=remaining)
    return environment.parse_discovery_payload(raw)


def _raise_discovery_error(
    exc: Exception,
    worker: Any,
    *,
    environment_id: str,
    generation_id: str,
    manifest: EnvironmentManifest,
    timeout: float | None,
) -> None:
    diagnostics_payload = worker_diagnostics(worker)
    error_type = type(exc).__name__
    code = getattr(exc, "code", None)
    message = str(exc) or error_type
    is_timeout = isinstance(exc, TimeoutError)
    error_code = (
        "discovery_timeout"
        if is_timeout
        else str(code)
        if isinstance(code, str) and code
        else "worker_discovery_failed"
    )
    raise EnvironmentSourceError(
        f"target discovery failed in {environment_id}/{generation_id}: "
        f"{error_type}: {message}",
        code=error_code,
        details={
            "environment_id": environment_id,
            "generation_id": generation_id,
            "interpreter_path": manifest.interpreter_path,
            "error_type": error_type,
            "timeout": timeout,
            **diagnostics_payload,
        },
    ) from exc


def discover_environment_source(
    lifecycle: Any,
    *,
    environment_id: str,
    generation_id: str | None = None,
    module: str,
    qualname: str | None = None,
    timeout: float | None = None,
) -> EnvironmentDiscovery:
    """Discover callables in a managed generation's target interpreter.

    Args:
        lifecycle: Configured :class:`EnvironmentLifecycle`.
        environment_id: Environment owning the generation.
        generation_id: Optional explicit generation; defaults to the active
            generation or a uniquely staged generation.
        module: Dotted target module name.
        qualname: Optional qualified path relative to *module*.
        timeout: Optional total discovery timeout in seconds, bounding the
            worker handshake and the target discovery request.

    Returns:
        The validated Core discovery result with manifest evidence.

    Raises:
        EnvironmentSourceError: For invalid inputs, missing generations,
            unavailable manifests, worker loss, handshake mismatch or target
            import errors.
    """
    _validate_discovery_inputs(module, qualname, timeout)
    environment = require_core_environment()
    chosen_gen, manifest_path, manifest, _ = _resolve_generation(
        lifecycle, environment_id, generation_id
    )
    deadline = time.monotonic() + float(timeout) if timeout is not None else None
    worker = open_environment_worker(
        manifest.interpreter_path,
        generation_id=chosen_gen,
        expected_prefix=getattr(manifest.probe, "sys_prefix", None),
        expected_python_version=manifest.python_version,
        required_capabilities=DISCOVERY_CAPABILITIES,
        handshake_timeout=(float(timeout) if timeout is not None else 10.0),
    )
    try:
        enter = getattr(worker, "__enter__", None)
        exit_fn = getattr(worker, "__exit__", None)
        entered = False
        try:
            if callable(enter):
                worker = enter()
                entered = True
            result = _discover_in_worker(
                environment,
                worker,
                module=module,
                qualname=qualname,
                deadline=deadline,
            )
        finally:
            if entered and callable(exit_fn):
                exit_fn(None, None, None)
            elif not entered:
                close_environment_worker(worker)
    except EnvironmentSourceError:
        raise
    except Exception as exc:
        _raise_discovery_error(
            exc,
            worker,
            environment_id=environment_id,
            generation_id=chosen_gen,
            manifest=manifest,
            timeout=timeout,
        )
    return EnvironmentDiscovery(
        environment_id=environment_id,
        generation_id=chosen_gen,
        interpreter_path=manifest.interpreter_path,
        python_version=manifest.python_version,
        manifest_path=manifest_path,
        module=module,
        qualname=qualname or None,
        manifest=manifest,
        result=result,
    )


def _payload_qualname(payload: Mapping[str, Any]) -> str | None:
    object_path = payload.get("object")
    qualname = payload.get("qualname")
    if object_path is not None and not isinstance(object_path, str):
        raise EnvironmentSourceError(
            "'object' must be a string", code="invalid_environment_source"
        )
    if qualname is not None and not isinstance(qualname, str):
        raise EnvironmentSourceError(
            "'qualname' must be a string", code="invalid_environment_source"
        )
    if object_path and qualname and object_path != qualname:
        raise EnvironmentSourceError(
            "'object' and 'qualname' disagree; pass only one",
            code="invalid_environment_source",
        )
    return qualname or object_path


def _payload_selected(payload: Mapping[str, Any]) -> list[str] | None:
    selected = payload.get("selected")
    if selected is None:
        return None
    if isinstance(selected, (str, bytes)) or not isinstance(selected, Sequence):
        raise EnvironmentSourceError(
            "'selected' must be a list of callable names",
            code="invalid_environment_source",
        )
    names: list[str] = []
    for item in selected:
        if not isinstance(item, str) or not item:
            raise EnvironmentSourceError(
                "'selected' entries must be non-empty strings",
                code="invalid_environment_source",
            )
        names.append(item)
    return names


def _distribution_for_module(manifest: EnvironmentManifest, module: str) -> str | None:
    root = module.split(".", 1)[0].lower().replace("-", "_")
    for distribution in manifest.inventory:
        name = str(getattr(distribution, "name", ""))
        if name.lower().replace("-", "_") == root:
            version = getattr(distribution, "version", "")
            return f"{name}=={version}" if version else name
    return None


def _compute_source_id(
    environment: Any,
    *,
    environment_id: str,
    module: str,
    qualname: str | None,
    selection: Sequence[str] | None,
) -> str:
    if selection is None:
        return environment.compute_source_id(
            environment_id=environment_id,
            module=module,
            qualname=qualname,
        )
    return environment.compute_source_id(
        environment_id=environment_id,
        module=module,
        qualname=qualname,
        selection=list(selection),
    )


def _preview_tools(
    environment: Any,
    registry: Any,
    discovery: EnvironmentDiscovery,
    *,
    selected: list[str] | None,
) -> tuple[list[dict[str, Any]], str]:
    result = discovery.result
    module_diagnostics = _diagnostics_to_dicts(result.diagnostics)
    module_errors = [
        item for item in module_diagnostics if item.get("severity") == "error"
    ]
    if module_errors:
        raise EnvironmentSourceError(
            "target module discovery failed: " + _diagnostic_summary(module_errors),
            code=str(module_errors[0].get("code", "discovery_error")),
            diagnostics=module_diagnostics,
            details={
                "environment_id": discovery.environment_id,
                "generation_id": discovery.generation_id,
                "module": discovery.module,
            },
        )
    tools = list(result.tools)
    all_supported_names = [tool.name for tool in tools if tool.supported]
    effective_selection = selected if selected is not None else all_supported_names
    source_id = _compute_source_id(
        environment,
        environment_id=discovery.environment_id,
        module=discovery.module,
        qualname=discovery.qualname,
        selection=effective_selection,
    )
    known_names = set()
    known_tool_ids = set()
    try:
        known_names = set(registry.list_tools(include_disabled=True))
    except Exception:  # pragma: no cover - defensive
        known_names = set()
    for name in known_names:
        tool = registry.get_tool(name)
        extra = getattr(getattr(tool, "metadata", None), "extra", {}) or {}
        if isinstance(extra, dict) and isinstance(extra.get("tool_id"), str):
            known_tool_ids.add(extra["tool_id"])
    entries: list[dict[str, Any]] = []
    for tool in tools:
        diagnostics = _diagnostics_to_dicts(tool.diagnostics)
        tool_id = environment.compute_tool_id(source_id, tool.qualname)
        base_name = tool.name
        entries.append(
            {
                "name": tool.name,
                "qualname": tool.qualname,
                "kind": tool.kind,
                "resolution": tool.resolution,
                "description": tool.description or "",
                "is_async": bool(tool.is_async),
                "parameter_count": len(
                    (tool.parameters or {}).get("properties", {}) or {}
                ),
                "parameters": copy.deepcopy(tool.parameters),
                "output_schema": copy.deepcopy(tool.output_schema),
                "supported": bool(tool.supported),
                "diagnostics": diagnostics,
                "tool_id": tool_id,
                "source_id": source_id,
                "registered": (base_name in known_names) or (tool_id in known_tool_ids),
            }
        )
    return entries, source_id


def _payload_timeout(payload: Mapping[str, Any]) -> float | None:
    raw = payload.get("timeout")
    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw <= 0
    ):
        raise EnvironmentSourceError(
            "'timeout' must be a positive finite number of seconds",
            code="invalid_environment_source",
            diagnostics=(),
            details={"timeout": raw},
        )
    return float(raw)


def preview_environment_source(
    lifecycle: Any,
    registry: Any,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Preview an environment-bound Python source without mutating state."""
    environment = require_core_environment()
    environment_id = payload.get("environment_id")
    if not isinstance(environment_id, str) or not environment_id.strip():
        raise EnvironmentSourceError(
            "'environment_id' is required for an environment-bound source",
            code="invalid_environment_source",
        )
    generation_id = payload.get("generation_id")
    if generation_id is not None and not isinstance(generation_id, str):
        raise EnvironmentSourceError(
            "'generation_id' must be a string", code="invalid_environment_source"
        )
    module = payload.get("module")
    if not isinstance(module, str) or not module.strip():
        raise EnvironmentSourceError(
            "'module' is required for an environment-bound source",
            code="invalid_environment_source",
        )
    qualname = _payload_qualname(payload)
    selected = _payload_selected(payload)
    discovery = discover_environment_source(
        lifecycle,
        environment_id=environment_id,
        generation_id=generation_id,
        module=module,
        qualname=qualname,
        timeout=_payload_timeout(payload),
    )
    entries, source_id = _preview_tools(
        environment, registry, discovery, selected=selected
    )
    module_diagnostics = _diagnostics_to_dicts(discovery.result.diagnostics)
    return {
        "kind": "python",
        "tools": entries,
        "count": len(entries),
        "already_registered": sum(1 for item in entries if item["registered"]),
        "invalid_names": _invalid_names([item["name"] for item in entries]),
        "diagnostics": module_diagnostics,
        "info": {
            "module": module,
            "object": qualname,
            "qualname": qualname,
            "environment_id": environment_id,
            "generation_id": discovery.generation_id,
            "interpreter_path": discovery.interpreter_path,
            "python_version": discovery.python_version,
            "manifest_path": discovery.manifest_path,
            "source_id": source_id,
            "distributions": [
                {"name": item.name, "version": item.version}
                for item in discovery.result.distributions
            ],
        },
    }


def _provisioning_request_from_manifest(
    manifest: EnvironmentManifest,
    *,
    environment_id: str,
    generation_id: str,
) -> ProvisioningRequest:
    return ProvisioningRequest(
        requirements=tuple(manifest.requirements),
        constraints=tuple(manifest.constraints),
        find_links=tuple(manifest.find_links),
        index_url=manifest.index_url,
        extra_index_urls=tuple(manifest.extra_index_urls),
        offline=bool(manifest.offline),
        no_deps=bool(manifest.no_deps),
        resolver=str(manifest.resolver),
        base_python=str(manifest.base_interpreter),
        environment_id=environment_id,
        generation_id=generation_id,
        probe_imports=tuple(manifest.probe_imports),
    )


def _bindings_for_discovery(
    environment: Any,
    discovery: EnvironmentDiscovery,
    chosen_tools: Sequence[Any],
    *,
    selection: Sequence[str] | None,
) -> tuple[str, list[Binding]]:
    source_id = _compute_source_id(
        environment,
        environment_id=discovery.environment_id,
        module=discovery.module,
        qualname=discovery.qualname,
        selection=selection,
    )
    package_id = _distribution_for_module(discovery.manifest, discovery.module)
    bindings: list[Binding] = []
    for tool in chosen_tools:
        tool_id = environment.compute_tool_id(source_id, tool.qualname)
        bindings.append(
            Binding(
                tool_id=tool_id,
                environment_id=discovery.environment_id,
                generation_id=discovery.generation_id,
                source_id=source_id,
                module=discovery.module,
                interpreter_path=discovery.interpreter_path,
                qualname=tool.qualname,
                schema=copy.deepcopy(tool.parameters),
                package_id=package_id,
            )
        )
    return source_id, bindings


def _registered_names_for_bindings(
    registry: Any, bindings: Sequence[Binding]
) -> list[str]:
    wanted = {binding.tool_id for binding in bindings}
    names: list[str] = []
    try:
        all_names = list(registry.list_tools(include_disabled=True))
    except Exception:  # pragma: no cover - defensive
        return names
    for name in all_names:
        tool = registry.get_tool(name)
        extra = getattr(getattr(tool, "metadata", None), "extra", {}) or {}
        if isinstance(extra, dict) and extra.get("tool_id") in wanted:
            names.append(name)
    return sorted(names)


def _execution_wired(lifecycle: Any, registry: Any) -> bool:
    adapter = getattr(lifecycle, "binding_adapter", None)
    if adapter is None:
        adapter = getattr(lifecycle, "_adapter", None)
    if not bool(getattr(adapter, "wires_execution", False)):
        return False
    adapter_registry = getattr(adapter, "registry", None)
    return adapter_registry is None or adapter_registry is registry


_BINDING_ERROR_TYPES = (
    EnvironmentLifecycleError,
    ProvisioningError,
    InstallationError,
    ProbeError,
    ResolverUnavailableError,
    InvalidProvisioningRequest,
    GenerationStateError,
    KeyError,
    TypeError,
    ValueError,
)

_BINDING_ERROR_DETAIL_FIELDS = (
    "expected_generation",
    "active_generation",
    "expected_revision",
    "current_revision",
    "current_generation",
    "returncode",
    "resolver",
)


def _binding_error_details(
    exc: BaseException, environment_id: str, generation_id: str
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "environment_id": environment_id,
        "generation_id": generation_id,
    }
    for attr in _BINDING_ERROR_DETAIL_FIELDS:
        value = getattr(exc, attr, None)
        if value is not None:
            details[attr] = value
    return details


def _commit_staged_bindings(
    lifecycle: Any,
    environment_id: str,
    generation_id: str,
    bindings: Sequence[Binding],
    *,
    expected_generation: str | None,
    expected_revision: int | None,
) -> tuple[str, Any, list[Binding]]:
    active_generation = lifecycle.environment_status(environment_id).get(
        "active_generation"
    )
    expected = (
        expected_generation if expected_generation is not None else active_generation
    )
    revision = lifecycle.commit(
        environment_id,
        generation_id,
        list(bindings),
        expected_generation=expected,
        expected_revision=expected_revision,
    )
    return "commit", revision, list(bindings)


def _map_binding_to_staged(binding: Binding, staged: Any) -> Binding:
    return dataclasses.replace(
        binding,
        generation_id=staged.generation_id,
        interpreter_path=str(staged.interpreter_path),
    )


def _upgrade_active_bindings(
    lifecycle: Any,
    environment_id: str,
    generation_id: str,
    manifest: EnvironmentManifest,
    bindings: Sequence[Binding],
    *,
    expected_generation: str | None,
    expected_revision: int | None,
) -> tuple[str, Any, list[Binding]]:
    request = _provisioning_request_from_manifest(
        manifest,
        environment_id=environment_id,
        generation_id=new_generation_id(),
    )
    existing = list(lifecycle.bindings_for(environment_id))

    def resolver(staged: Any) -> list[Binding]:
        merged = {
            mapped.tool_id: mapped
            for mapped in (
                _map_binding_to_staged(binding, staged) for binding in existing
            )
        }
        for binding in bindings:
            mapped = _map_binding_to_staged(binding, staged)
            merged[mapped.tool_id] = mapped
        return [merged[key] for key in sorted(merged)]

    expected = expected_generation if expected_generation is not None else generation_id
    revision = lifecycle.upgrade(
        request,
        resolver,
        expected_generation=expected,
        expected_revision=expected_revision,
    )
    snapshot = revision.snapshot_for(environment_id)
    result_bindings = list(snapshot.bindings) if snapshot is not None else []
    return "upgrade", revision, result_bindings


def _persist_bindings(
    lifecycle: Any,
    environment_id: str,
    generation_id: str,
    manifest: EnvironmentManifest,
    bindings: Sequence[Binding],
    *,
    expected_generation: str | None,
    expected_revision: int | None,
) -> tuple[str, Any, list[Binding]]:
    try:
        view = lifecycle.generation_status(environment_id, generation_id)
    except EnvironmentLifecycleError as exc:
        raise EnvironmentSourceError(str(exc), code="generation_not_found") from exc
    status = view.status
    try:
        if status == "staged":
            return _commit_staged_bindings(
                lifecycle,
                environment_id,
                generation_id,
                bindings,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
        if status == "active":
            return _upgrade_active_bindings(
                lifecycle,
                environment_id,
                generation_id,
                manifest,
                bindings,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
    except _BINDING_ERROR_TYPES as exc:
        raise EnvironmentSourceError(
            f"{type(exc).__name__}: {exc}",
            code=getattr(exc, "code", None) or "environment_binding_failed",
            details=_binding_error_details(exc, environment_id, generation_id),
        ) from exc
    raise EnvironmentSourceError(
        f"generation '{generation_id}' is {status}; cannot bind sources",
        code="generation_not_bindable",
    )


def register_environment_source(
    lifecycle: Any,
    registry: Any,
    *,
    environment_id: str,
    generation_id: str | None = None,
    module: str,
    qualname: str | None = None,
    selected: Sequence[str] | None = None,
    expected_generation: str | None = None,
    expected_revision: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Discover, persist and bind an environment-bound source.

    A staged generation is committed transactionally; adding a source to an
    already active generation stages and upgrades a new generation through the
    lifecycle so the active revision is never mutated out of band.
    """
    environment = require_core_environment()
    if not isinstance(module, str) or not module.strip():
        raise EnvironmentSourceError(
            "'module' is required for an environment-bound source",
            code="invalid_environment_source",
        )
    selected_list = list(selected) if selected is not None else None
    discovery = discover_environment_source(
        lifecycle,
        environment_id=environment_id,
        generation_id=generation_id,
        module=module,
        qualname=qualname,
        timeout=timeout,
    )
    try:
        if selected_list is not None:
            chosen = environment.select_tools(discovery.result, selected_list)
        else:
            chosen = environment.select_tools(discovery.result, None)
    except environment.DiscoveryError as exc:
        diagnostics = _diagnostics_to_dicts(exc.diagnostics)
        raise EnvironmentSourceError(
            f"{exc.code}: {exc}",
            code=str(getattr(exc, "code", "discovery_error")),
            diagnostics=diagnostics,
            details={
                "environment_id": environment_id,
                "generation_id": discovery.generation_id,
                "module": module,
                "qualname": qualname,
            },
        ) from exc
    selection = selected_list if selected_list is not None else [t.name for t in chosen]
    source_id, bindings = _bindings_for_discovery(
        environment,
        discovery,
        chosen,
        selection=selection,
    )
    kind, revision, result_bindings = _persist_bindings(
        lifecycle,
        environment_id,
        discovery.generation_id,
        discovery.manifest,
        bindings,
        expected_generation=expected_generation,
        expected_revision=expected_revision,
    )
    registered_names = _registered_names_for_bindings(registry, bindings)
    return {
        "kind": "python",
        "registered": registered_names,
        "count": len(registered_names),
        "namespace": None,
        "invalid_names": _invalid_names(registered_names),
        "preserved_overrides": [],
        "environment_id": environment_id,
        "generation_id": revision.generation_id,
        "revision": revision.to_dict(),
        "revision_id": revision.revision_id,
        "transition": kind,
        "source_id": source_id,
        "bindings": [binding.to_dict() for binding in result_bindings],
        "tools": [
            {
                "name": tool.name,
                "qualname": tool.qualname,
                "description": tool.description or "",
                "supported": bool(tool.supported),
                "diagnostics": _diagnostics_to_dicts(tool.diagnostics),
            }
            for tool in chosen
        ],
        "persisted": True,
        "persistence": "environment_lifecycle",
        "execution_wired": _execution_wired(lifecycle, registry),
    }


def apply_environment_source_entry(
    lifecycle: Any,
    registry: Any,
    entry: Mapping[str, Any],
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Apply one declarative ``environment_sources`` config entry.

    If the active revision already binds the requested source with the same
    identity and tool set, the entry is a no-op so restart recovery stays
    idempotent.  Otherwise the source is discovered and committed through the
    lifecycle.
    """
    (
        environment_id,
        module,
        qualname,
        selected,
        generation_id,
    ) = _validate_source_entry(entry)
    environment = require_core_environment()
    revision = lifecycle.active_revision()
    if revision is not None:
        snapshot = revision.snapshot_for(environment_id)
        if snapshot is not None:
            existing = _find_existing_source_bindings(
                environment,
                snapshot,
                environment_id=environment_id,
                module=module,
                qualname=qualname,
                selected=selected,
            )
            if existing:
                return _unchanged_source_result(
                    lifecycle,
                    registry,
                    snapshot,
                    revision,
                    existing,
                    environment_id,
                )
    return register_environment_source(
        lifecycle,
        registry,
        environment_id=environment_id,
        generation_id=generation_id,
        module=module,
        qualname=qualname,
        selected=selected,
        timeout=timeout,
    )


def _validate_source_entry(
    entry: Mapping[str, Any],
) -> tuple[str, str, str | None, list[str] | None, str | None]:
    if not isinstance(entry, Mapping):
        raise EnvironmentSourceError(
            "environment_sources entries must be mappings",
            code="invalid_environment_source",
        )
    environment_id = entry.get("environment_id")
    if not isinstance(environment_id, str) or not environment_id.strip():
        raise EnvironmentSourceError(
            "environment_sources entries require 'environment_id'",
            code="invalid_environment_source",
        )
    module = entry.get("module")
    if not isinstance(module, str) or not module.strip():
        raise EnvironmentSourceError(
            "environment_sources entries require 'module'",
            code="invalid_environment_source",
        )
    qualname = _payload_qualname(entry)
    selected = _payload_selected(entry)
    generation_id = entry.get("generation_id")
    if generation_id is not None and not isinstance(generation_id, str):
        raise EnvironmentSourceError(
            "'generation_id' must be a string", code="invalid_environment_source"
        )
    return environment_id, module, qualname, selected, generation_id


def _find_existing_source_bindings(
    environment: Any,
    snapshot: Any,
    *,
    environment_id: str,
    module: str,
    qualname: str | None,
    selected: list[str] | None,
) -> list[Binding]:
    if selected is not None:
        expected_source_id = _compute_source_id(
            environment,
            environment_id=environment_id,
            module=module,
            qualname=qualname,
            selection=selected,
        )
        return [b for b in snapshot.bindings if b.source_id == expected_source_id]
    groups: dict[str, list[Binding]] = {}
    for binding in snapshot.bindings:
        groups.setdefault(binding.source_id, []).append(binding)
    for source_id, group in groups.items():
        if any(binding.module != module for binding in group):
            continue
        names = sorted(
            {
                (binding.qualname or binding.module).rsplit(".", 1)[-1]
                for binding in group
            }
        )
        candidate = _compute_source_id(
            environment,
            environment_id=environment_id,
            module=module,
            qualname=qualname,
            selection=names,
        )
        if candidate == source_id:
            return group
    return []


def _unchanged_source_result(
    lifecycle: Any,
    registry: Any,
    snapshot: Any,
    revision: Any,
    existing: Sequence[Binding],
    environment_id: str,
) -> dict[str, Any]:
    names = _registered_names_for_bindings(registry, existing)
    return {
        "kind": "python",
        "registered": names,
        "count": len(names),
        "source_id": existing[0].source_id,
        "environment_id": environment_id,
        "generation_id": snapshot.generation_id,
        "revision_id": revision.revision_id,
        "transition": "unchanged",
        "persisted": True,
        "persistence": "environment_lifecycle",
        "execution_wired": _execution_wired(lifecycle, registry),
        "skipped": True,
    }


__all__ = [
    "EnvironmentDiscovery",
    "EnvironmentSourceError",
    "apply_environment_source_entry",
    "discover_environment_source",
    "preview_environment_source",
    "register_environment_source",
]
