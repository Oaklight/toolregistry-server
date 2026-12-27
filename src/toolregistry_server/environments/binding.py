"""Core-backed implementation of the environment binding adapter.

Bridges durable :class:`EnvironmentLifecycle` revisions to live Core
``ToolRegistry``/``ExecutionEngine`` environment tool bindings using only the
public ``toolregistry.environment`` API (V8 interface).  The Server host never
imports target packages; target discovery happens in the target interpreter
through :class:`EnvironmentWorker`.
"""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._vendor.structlog import get_logger
from .core_api import (
    environment_binding_for_tool,
    normalize_tool_name,
    require_core_environment,
)
from .models import (
    GENERATION_ACTIVE,
    GENERATION_QUARANTINED,
    GENERATION_RETIRED,
)

logger = get_logger()

#: Adapter reasons handled specially during synchronization.
_RETIRE_STATUSES = frozenset({GENERATION_RETIRED, GENERATION_QUARANTINED})


def _engine_for_registry(registry: Any) -> Any:
    """Return the registry's execution engine across Core layouts."""
    for attr in ("execution_engine", "engine", "_engine"):
        engine = getattr(registry, attr, None)
        if engine is not None:
            return engine
    return None


@dataclass
class _RegisteredBinding:
    """One live registry tool registered for a durable binding."""

    binding: Any
    tool_name: str
    tool: Any
    environment_id: str
    generation_id: str


def _binding_tool_base_name(binding: Any) -> str:
    """Derive the callable's base tool name from a durable binding."""
    qualname = getattr(binding, "qualname", None)
    if isinstance(qualname, str) and qualname.strip():
        tail = qualname.rsplit(".", 1)[-1]
        if tail:
            return tail
    module = str(getattr(binding, "module", "") or "")
    tail = module.rsplit(".", 1)[-1] if module else ""
    return tail or "tool"


def _same_binding(left: Any, right: Any) -> bool:
    """Compare two durable bindings including their JSON schema snapshot."""
    fields = (
        "tool_id",
        "environment_id",
        "generation_id",
        "source_id",
        "module",
        "interpreter_path",
        "qualname",
        "schema",
        "package_id",
    )
    return all(
        getattr(left, name, None) == getattr(right, name, None) for name in fields
    )


class CoreEnvironmentBindingAdapter:
    """EnvironmentBindingAdapter that drives Core environment tool bindings.

    Args:
        registry: Live Core ``ToolRegistry`` served by the server.
        engine: Shared Core ``ExecutionEngine``; defaults to the registry's
            engine.
        root: Managed environment store root, used to read generation
            manifests for worker handshake expectations during restart before
            a lifecycle reference is attached.
        lifecycle: Optional lifecycle reference; :meth:`attach_lifecycle` can
            supply it after construction.
        max_workers: Worker capacity hint forwarded to Core environment groups.
    """

    #: Honest integration capability read by the admin diagnostics summary.
    wires_execution = True

    def __init__(
        self,
        registry: Any,
        *,
        engine: Any = None,
        root: str | Path | None = None,
        lifecycle: Any | None = None,
        max_workers: int = 1,
    ) -> None:
        if not isinstance(max_workers, int) or isinstance(max_workers, bool):
            raise ValueError("max_workers must be a positive integer")
        if max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self.registry = registry
        self.engine = engine if engine is not None else _engine_for_registry(registry)
        if self.engine is None:
            raise RuntimeError(
                "registry does not expose an ExecutionEngine for environment tools"
            )
        self.root = Path(root) if root is not None else None
        self.lifecycle = lifecycle
        self._max_workers = max_workers
        self._lock = threading.RLock()
        self._registered: dict[str, _RegisteredBinding] = {}
        self._bindings: dict[str, Any] = {}
        self._groups_present: set[tuple[str, str]] = set()
        self._last_revision_id: int | None = None
        self._last_reason: str | None = None
        self._apply_count = 0
        self._last_error: str | None = None

    # -- lifecycle wiring --------------------------------------------------

    def attach_lifecycle(self, lifecycle: Any) -> None:
        """Attach the owning lifecycle so manifest paths resolve."""
        self.lifecycle = lifecycle

    @property
    def bound_tool_names(self) -> tuple[str, ...]:
        """Registry names of environment tools currently registered."""
        with self._lock:
            return tuple(item.tool_name for item in self._registered.values())

    def bound_bindings(self) -> tuple[Any, ...]:
        """Durable bindings currently published by the adapter."""
        with self._lock:
            return tuple(self._bindings.values())

    def status(self) -> dict[str, Any]:
        """Return a JSON-friendly adapter state summary for diagnostics."""
        with self._lock:
            return {
                "wired": True,
                "class": type(self).__name__,
                "revision_id": self._last_revision_id,
                "last_reason": self._last_reason,
                "apply_count": self._apply_count,
                "last_error": self._last_error,
                "tool_count": len(self._registered),
                "tools": [
                    {
                        "tool_id": item.binding.tool_id,
                        "name": item.tool_name,
                        "environment_id": item.environment_id,
                        "generation_id": item.generation_id,
                    }
                    for item in self._registered.values()
                ],
                "groups": [
                    {"environment_id": env, "generation_id": gen}
                    for env, gen in sorted(self._groups_present)
                ],
            }

    # -- manifest expectations --------------------------------------------

    def _manifest_expectations(
        self, environment_id: str, generation_id: str
    ) -> tuple[str | None, str | None]:
        """Return ``(expected_prefix, expected_python_version)`` from manifest."""
        from .provisioning import EnvironmentStore, load_manifest

        store = getattr(self.lifecycle, "store", None)
        if store is None and self.root is not None:
            store = EnvironmentStore(self.root)
        if store is None:
            return None, None
        try:
            manifest = load_manifest(store.manifest_path(environment_id, generation_id))
        except Exception:  # noqa: BLE001 - expectations are best-effort
            return None, None
        prefix = getattr(getattr(manifest, "probe", None), "sys_prefix", None)
        version = getattr(manifest, "python_version", None)
        return prefix, version

    # -- revision synchronization -----------------------------------------

    def apply_revision(
        self,
        revision: Any | None,
        previous: Any | None,
        *,
        reason: str,
    ) -> None:
        """Reconcile live registry bindings to *revision*.

        Idempotent: a restart replays the committed revision and unchanged
        bindings are left untouched.  Embedded (non-environment) tools are
        never replaced or removed.
        """
        del previous
        desired = {
            binding.tool_id: binding
            for binding in (revision.bindings if revision is not None else ())
        }
        with self._lock:
            try:
                self._bindings = dict(desired)
                self._unbind_stale(desired)
                self._bind_desired(desired)
                self._last_revision_id = (
                    revision.revision_id if revision is not None else None
                )
                self._last_reason = reason
                self._apply_count += 1
                self._last_error = None
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                raise

    def _unbind_stale(self, desired: dict[str, Any]) -> None:
        """Unbind tools removed from the revision or whose binding changed."""
        for tool_id, reg in list(self._registered.items()):
            binding = desired.get(tool_id)
            if binding is None or not _same_binding(reg.binding, binding):
                self._unregister_binding(tool_id)

    def _bind_desired(self, desired: dict[str, Any]) -> None:
        """Register or rebind desired bindings in stable tool-id order."""
        for tool_id in sorted(desired):
            binding = desired[tool_id]
            existing = self._registered.get(tool_id)
            if existing is not None and _same_binding(existing.binding, binding):
                continue
            if self._adopt_existing_tool(binding) is not None:
                continue
            self._register_binding(binding)

    def on_generation_state(
        self,
        environment_id: str,
        generation_id: str,
        status: str,
        *,
        reason: str | None = None,
    ) -> None:
        """React to lifecycle generation transitions.

        Retired or quarantined generations lose their Core worker group.
        Clearing quarantine (back to ``active``) restores the group for the
        still-bound tools without changing the durable revision.
        """
        del reason
        with self._lock:
            if status in _RETIRE_STATUSES:
                self._remove_group(environment_id, generation_id)
                if status == GENERATION_RETIRED:
                    for tool_id, reg in list(self._registered.items()):
                        if (
                            reg.environment_id == environment_id
                            and reg.generation_id == generation_id
                        ):
                            self._unregister_binding(tool_id)
                    self._sweep_generation_tools(environment_id, generation_id)
            elif status == GENERATION_ACTIVE:
                self._restore_group_if_missing(environment_id, generation_id)

    def _adopt_existing_tool(self, binding: Any) -> _RegisteredBinding | None:
        """Adopt an already-registered matching environment tool (idempotency)."""
        try:
            names = list(self.registry.list_tools(include_disabled=True))
        except Exception:  # pragma: no cover - defensive
            return None
        for name in names:
            if name in {item.tool_name for item in self._registered.values()}:
                continue
            tool = self.registry.get_tool(name)
            if tool is None:
                continue
            core_binding = environment_binding_for_tool(tool)
            if core_binding is None:
                continue
            if (
                core_binding.tool_id == binding.tool_id
                and core_binding.environment_id == binding.environment_id
                and core_binding.generation_id == binding.generation_id
                and core_binding.interpreter == binding.interpreter_path
                and core_binding.source_id == binding.source_id
                and core_binding.module == binding.module
                and core_binding.qualname == binding.qualname
            ):
                registered = _RegisteredBinding(
                    binding=binding,
                    tool_name=name,
                    tool=tool,
                    environment_id=binding.environment_id,
                    generation_id=binding.generation_id,
                )
                self._registered[binding.tool_id] = registered
                self._groups_present.add(
                    (binding.environment_id, binding.generation_id)
                )
                return registered
        return None

    def _choose_name(self, binding: Any) -> tuple[str, str | None, str]:
        """Return ``(base_name, namespace, predicted_registry_name)``."""
        base = normalize_tool_name(_binding_tool_base_name(binding)) or "tool"
        sep = str(getattr(self.registry, "name_sep", "-"))
        # Every currently registered name is taken: embedded tools must never
        # be replaced, and other environment bindings keep their names.
        taken = set(self.registry.list_tools(include_disabled=True))
        if base not in taken:
            return base, None, base
        namespace = normalize_tool_name(str(binding.environment_id)) or "env"
        candidate = f"{namespace}{sep}{base}"
        if candidate in taken:
            suffix = normalize_tool_name(binding.tool_id[-10:]) or "binding"
            namespace = f"{namespace}-{suffix}"
            candidate = f"{normalize_tool_name(namespace)}{sep}{base}"
            counter = 1
            while candidate in taken:
                namespace = f"{namespace}-{counter}"
                candidate = f"{normalize_tool_name(namespace)}{sep}{base}"
                counter += 1
        return base, namespace, candidate

    def _register_binding(self, binding: Any) -> None:
        environment = require_core_environment()
        base_name, namespace, predicted_name = self._choose_name(binding)
        schema = copy.deepcopy(binding.schema) if binding.schema else {}
        if not isinstance(schema, dict):
            schema = {}
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        qualname = binding.qualname or base_name
        descriptor = environment.DiscoveredTool(
            name=base_name,
            qualname=qualname,
            kind="function",
            resolution="attribute",
            description="",
            is_async=False,
            parameters=schema,
            output_schema=None,
            diagnostics=(),
        )
        expected_prefix, expected_python_version = self._manifest_expectations(
            binding.environment_id, binding.generation_id
        )
        tools = environment.register_discovered_tools(
            self.registry,
            self.engine,
            [descriptor],
            environment_id=binding.environment_id,
            generation_id=binding.generation_id,
            interpreter=binding.interpreter_path,
            module=binding.module,
            qualname=binding.qualname,
            source_id=binding.source_id,
            namespace=namespace,
            allow_replace=False,
            max_workers=self._max_workers,
            expected_prefix=expected_prefix,
            expected_python_version=expected_python_version,
            required_capabilities=("call",),
        )
        registered = tools[0]
        actual_name = getattr(registered, "name", predicted_name)
        self._registered[binding.tool_id] = _RegisteredBinding(
            binding=binding,
            tool_name=actual_name,
            tool=registered,
            environment_id=binding.environment_id,
            generation_id=binding.generation_id,
        )
        self._groups_present.add((binding.environment_id, binding.generation_id))
        logger.info(
            "Registered environment tool binding",
            tool_id=binding.tool_id,
            tool_name=actual_name,
            environment_id=binding.environment_id,
            generation_id=binding.generation_id,
        )

    def _unregister_binding(self, tool_id: str) -> tuple[str, ...]:
        reg = self._registered.pop(tool_id, None)
        if reg is None:
            return ()
        removed: tuple[str, ...] = ()
        try:
            environment = require_core_environment()
            removed = tuple(
                environment.unregister_environment_tools(
                    self.registry, tool_names=[reg.tool_name]
                )
            )
        except Exception:  # noqa: BLE001 - cleanup must not lose state
            logger.warning(
                "Failed to unregister environment tool",
                tool_name=reg.tool_name,
                exc_info=True,
            )
        # Core's helper only scans enabled tools; a disabled environment tool
        # still has to be unbound when its binding is dropped.
        if not removed:
            try:
                tool = self.registry.get_tool(reg.tool_name)
                binding = (
                    environment_binding_for_tool(tool) if tool is not None else None
                )
                if binding is not None and binding.tool_id == tool_id:
                    remover = getattr(self.registry, "unregister", None) or getattr(
                        self.registry, "_unregister", None
                    )
                    if callable(remover) and remover(reg.tool_name):
                        removed = (reg.tool_name,)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Fallback unregister of environment tool failed",
                    tool_name=reg.tool_name,
                    exc_info=True,
                )
        return removed if removed else (reg.tool_name,)

    def _sweep_generation_tools(self, environment_id: str, generation_id: str) -> None:
        try:
            environment = require_core_environment()
            environment.unregister_environment_tools(
                self.registry,
                environment_id=environment_id,
                generation_id=generation_id,
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to sweep environment tools for retired generation",
                environment_id=environment_id,
                generation_id=generation_id,
                exc_info=True,
            )

    def _remove_group(self, environment_id: str, generation_id: str) -> None:
        try:
            environment = require_core_environment()
            environment.remove_environment_group(
                self.engine, environment_id, generation_id, wait=False
            )
        except Exception:  # noqa: BLE001 - removal is best-effort cleanup
            logger.warning(
                "Failed to remove environment worker group",
                environment_id=environment_id,
                generation_id=generation_id,
                exc_info=True,
            )
        self._groups_present.discard((environment_id, generation_id))

    def _restore_group_if_missing(
        self, environment_id: str, generation_id: str
    ) -> None:
        """Re-register bound tools for a generation whose group was removed."""
        key = (environment_id, generation_id)
        if key in self._groups_present:
            return
        for tool_id, binding in list(self._bindings.items()):
            if (
                binding.environment_id != environment_id
                or binding.generation_id != generation_id
            ):
                continue
            reg = self._registered.pop(tool_id, None)
            if reg is not None:
                try:
                    environment = require_core_environment()
                    environment.unregister_environment_tools(
                        self.registry, tool_names=[reg.tool_name]
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "Failed to remove quarantined tool before restore",
                        tool_name=reg.tool_name,
                        exc_info=True,
                    )
            try:
                self._register_binding(binding)
            except Exception as exc:  # noqa: BLE001 - report through diagnostics
                self._last_error = (
                    f"restore failed for {environment_id}/{generation_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                logger.warning(
                    "Failed to restore environment binding after quarantine clear",
                    tool_id=tool_id,
                    exc_info=True,
                )


__all__ = ["CoreEnvironmentBindingAdapter"]
