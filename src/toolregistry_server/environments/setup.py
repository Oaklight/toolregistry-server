"""Startup wiring for durable managed environments and Core bindings."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .._vendor.structlog import get_logger
from .binding import CoreEnvironmentBindingAdapter
from .lifecycle import EnvironmentLifecycle

logger = get_logger()


def read_environment_config(
    config_path: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Read the server-owned environment settings from a config file.

    Core's config loader ignores unknown top-level keys, so ``environments``
    (root/rollback settings) and ``environment_sources`` (declarative bound
    sources) travel alongside the standard ``tools`` section.  This reader
    keeps the server-specific parsing isolated and tolerant of a missing file
    or section.
    """
    if config_path is None:
        return {}
    try:
        from .._config_file import read_config_mapping

        data = read_config_mapping(Path(config_path))
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(data, Mapping):
        return {}
    settings = _parse_environment_section(data.get("environments"), Path(config_path))
    raw_sources = data.get("environment_sources")
    if raw_sources is not None:
        settings["sources"] = _parse_environment_sources(raw_sources)
    return settings


def _parse_environment_section(section: Any, config_file: Path) -> dict[str, Any]:
    """Parse the ``environments`` config section into lifecycle settings."""
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ValueError("'environments' config section must be a mapping")
    settings: dict[str, Any] = {}
    root = section.get("root")
    if isinstance(root, str) and root.strip():
        path = Path(root)
        if not path.is_absolute():
            path = (config_file.parent / path).resolve()
        settings["root"] = str(path)
    retention = section.get("rollback_retention")
    if _is_int_at_least(retention, 0):
        settings["rollback_retention"] = retention
    max_workers = section.get("max_workers")
    if _is_int_at_least(max_workers, 1):
        settings["max_workers"] = max_workers
    if isinstance(section.get("takeover"), bool):
        settings["takeover"] = bool(section["takeover"])
    return settings


def _is_int_at_least(value: Any, minimum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _parse_environment_sources(raw_sources: Any) -> list[dict[str, Any]]:
    """Validate and copy the ``environment_sources`` config list."""
    if not isinstance(raw_sources, list) or not all(
        isinstance(item, Mapping) for item in raw_sources
    ):
        raise ValueError("'environment_sources' must be a list of mappings")
    return [dict(item) for item in raw_sources]


def attach_environment_integration(
    registry: Any,
    root: str | os.PathLike[str],
    *,
    rollback_retention: int = 2,
    takeover: bool = False,
    max_workers: int = 1,
    lifecycle: EnvironmentLifecycle | None = None,
    adapter: Any | None = None,
) -> tuple[EnvironmentLifecycle, Any]:
    """Create the lifecycle + Core binding adapter and attach to *registry*.

    The lifecycle constructor replays the committed revision through the
    adapter (``reason="restart"``), so a restarted server rebuilds live
    bindings from durable state and reconciles leases/quarantine.
    """
    if adapter is None:
        adapter = CoreEnvironmentBindingAdapter(
            registry, root=Path(root), max_workers=max_workers
        )
    if lifecycle is None:
        lifecycle = EnvironmentLifecycle(
            root,
            adapter=adapter,
            rollback_retention=rollback_retention,
            takeover=takeover,
        )
    else:
        if not callable(getattr(lifecycle, "admit_tool", None)):
            raise TypeError("lifecycle must be an EnvironmentLifecycle")
    attach = getattr(adapter, "attach_lifecycle", None)
    if callable(attach):
        attach(lifecycle)
    _bind_registry(registry, lifecycle, adapter)
    return lifecycle, adapter


def _bind_registry(
    registry: Any, lifecycle: EnvironmentLifecycle, adapter: Any
) -> None:
    """Expose the lifecycle on the registry/route table for route admission."""
    try:
        registry._environment_lifecycle = lifecycle  # noqa: SLF001
        registry._environment_adapter = adapter  # noqa: SLF001
    except Exception:  # pragma: no cover - defensive for slotted registries
        pass


def apply_environment_sources(
    lifecycle: EnvironmentLifecycle,
    registry: Any,
    entries: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Apply declarative ``environment_sources`` config entries.

    Existing active bindings with the same identity are idempotent no-ops so
    restart recovery does not reinstall or upgrade already committed sources.
    Per-entry failures are logged and reported instead of aborting startup,
    matching embedded source registration behavior.
    """
    if not entries:
        return []
    from .discovery import apply_environment_source_entry

    results: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        try:
            outcome = apply_environment_source_entry(lifecycle, registry, entry)
            results.append(outcome)
        except Exception as exc:  # noqa: BLE001 - config sources are best effort
            logger.warning(f"Failed to apply environment source {index}: {exc}")
            results.append(
                {
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "environment_id": entry.get("environment_id"),
                    "module": entry.get("module"),
                }
            )
    return results


__all__ = [
    "apply_environment_sources",
    "attach_environment_integration",
    "read_environment_config",
]
