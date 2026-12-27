"""Durable models for environment bindings, snapshots and revisions."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import InvalidBindingError
from .provisioning import (
    InstalledDistribution,
    InvalidProvisioningRequest,
    validate_environment_id,
    validate_generation_id,
)

GENERATION_STAGED = "staged"
GENERATION_ACTIVE = "active"
GENERATION_DRAINING = "draining"
GENERATION_RETIRED = "retired"
GENERATION_QUARANTINED = "quarantined"
GENERATION_STATUSES = (
    GENERATION_STAGED,
    GENERATION_ACTIVE,
    GENERATION_DRAINING,
    GENERATION_RETIRED,
    GENERATION_QUARANTINED,
)

ENVIRONMENT_STAGED = "staged"
ENVIRONMENT_INSTALLED = "installed"
ENVIRONMENT_UNINSTALLED = "uninstalled"

REVISION_KINDS = ("commit", "rollback", "uninstall")


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidBindingError(f"{label} must be a non-empty string")
    return value


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, label)


def _require_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidBindingError(f"{label} must be a positive integer, got {value!r}")
    return value


def _optional_positive_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _require_positive_int(value, label)


def _environment_id(value: Any, label: str = "environment_id") -> str:
    if not isinstance(value, str):
        raise InvalidBindingError(f"{label} must be a string, got {value!r}")
    try:
        return validate_environment_id(value)
    except InvalidProvisioningRequest as exc:
        raise InvalidBindingError(f"{label}: {exc}") from exc


def _generation_id(value: Any, label: str = "generation_id") -> str:
    if not isinstance(value, str):
        raise InvalidBindingError(f"{label} must be a string, got {value!r}")
    try:
        return validate_generation_id(value)
    except InvalidProvisioningRequest as exc:
        raise InvalidBindingError(f"{label}: {exc}") from exc


def _copy_json_value(value: Any, path: str, active: set[int]) -> Any:
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidBindingError(f"{path}: non-finite numbers are not allowed")
        return value
    if isinstance(value, list):
        identifier = id(value)
        if identifier in active:
            raise InvalidBindingError(f"{path}: cycle detected")
        active.add(identifier)
        try:
            return [
                _copy_json_value(item, f"{path}[{index}]", active)
                for index, item in enumerate(value)
            ]
        finally:
            active.discard(identifier)
    if isinstance(value, dict):
        identifier = id(value)
        if identifier in active:
            raise InvalidBindingError(f"{path}: cycle detected")
        active.add(identifier)
        try:
            copied: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise InvalidBindingError(
                        f"{path}: object keys must be strings, got {key!r}"
                    )
                copied[key] = _copy_json_value(item, f"{path}.{key}", active)
            return copied
        finally:
            active.discard(identifier)
    raise InvalidBindingError(
        f"{path}: unsupported JSON value type {type(value).__name__}"
    )


def _normalize_schema(schema: Any) -> dict[str, Any] | None:
    if schema is None:
        return None
    if not isinstance(schema, dict):
        raise InvalidBindingError(
            f"schema must be a JSON object, got {type(schema).__name__}"
        )
    copied = _copy_json_value(schema, "schema", set())
    if not isinstance(copied, dict):  # pragma: no cover - guarded above
        raise InvalidBindingError("schema must be a JSON object")
    return copied


def _check_keys(
    data: Mapping[str, Any], allowed: set[str], required: set[str], label: str
) -> None:
    missing = sorted(required - set(data))
    if missing:
        raise InvalidBindingError(f"{label} is missing fields: {', '.join(missing)}")
    unexpected = sorted(set(data) - allowed)
    if unexpected:
        raise InvalidBindingError(
            f"{label} has unexpected fields: {', '.join(unexpected)}"
        )


@dataclass(frozen=True)
class Binding:
    """One durable binding of a tool to an environment generation snapshot.

    Attributes:
        tool_id: Stable tool identity across generations.
        environment_id: Stable managed environment identifier.
        generation_id: Immutable generation selected for this binding.
        source_id: Stable source identity (module, selection and environment).
        module: Target module path imported by discovery/workers.
        interpreter_path: Absolute target interpreter path (symlinks preserved).
        qualname: Optional qualified path within *module*.
        schema: Optional JSON-compatible tool schema snapshot.
        package_id: Optional installation/package identity.
    """

    tool_id: str
    environment_id: str
    generation_id: str
    source_id: str
    module: str
    interpreter_path: str
    qualname: str | None = None
    schema: dict[str, Any] | None = None
    package_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_id", _require_text(self.tool_id, "tool_id"))
        object.__setattr__(self, "environment_id", _environment_id(self.environment_id))
        object.__setattr__(self, "generation_id", _generation_id(self.generation_id))
        object.__setattr__(
            self, "source_id", _require_text(self.source_id, "source_id")
        )
        object.__setattr__(self, "module", _require_text(self.module, "module"))
        interpreter = _require_text(self.interpreter_path, "interpreter_path")
        if not os.path.isabs(interpreter):
            raise InvalidBindingError(
                f"interpreter_path must be absolute, got {interpreter!r}"
            )
        object.__setattr__(self, "interpreter_path", interpreter)
        object.__setattr__(self, "qualname", _optional_text(self.qualname, "qualname"))
        object.__setattr__(
            self, "package_id", _optional_text(self.package_id, "package_id")
        )
        object.__setattr__(self, "schema", _normalize_schema(self.schema))

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "tool_id": self.tool_id,
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "source_id": self.source_id,
            "module": self.module,
            "interpreter_path": self.interpreter_path,
            "qualname": self.qualname,
            "schema": self.schema,
            "package_id": self.package_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Binding:
        """Validate and construct a binding from its JSON representation."""
        if not isinstance(data, Mapping):
            raise InvalidBindingError("binding must be an object")
        allowed = {
            "tool_id",
            "environment_id",
            "generation_id",
            "source_id",
            "module",
            "interpreter_path",
            "qualname",
            "schema",
            "package_id",
        }
        required = {
            "tool_id",
            "environment_id",
            "generation_id",
            "source_id",
            "module",
            "interpreter_path",
        }
        _check_keys(data, allowed, required, "binding")
        return cls(
            tool_id=data["tool_id"],
            environment_id=data["environment_id"],
            generation_id=data["generation_id"],
            source_id=data["source_id"],
            module=data["module"],
            interpreter_path=data["interpreter_path"],
            qualname=data.get("qualname"),
            schema=data.get("schema"),
            package_id=data.get("package_id"),
        )


def _canonical_bindings(
    bindings: Sequence[Binding],
    *,
    environment_id: str | None = None,
    generation_id: str | None = None,
) -> tuple[Binding, ...]:
    seen: set[str] = set()
    result: list[Binding] = []
    for binding in bindings:
        if not isinstance(binding, Binding):
            raise InvalidBindingError(
                f"bindings entries must be Binding objects, got {type(binding).__name__}"
            )
        if environment_id is not None and binding.environment_id != environment_id:
            raise InvalidBindingError(
                f"binding {binding.tool_id!r} targets environment "
                f"{binding.environment_id!r}, expected {environment_id!r}"
            )
        if generation_id is not None and binding.generation_id != generation_id:
            raise InvalidBindingError(
                f"binding {binding.tool_id!r} targets generation "
                f"{binding.generation_id!r}, expected {generation_id!r}"
            )
        if binding.tool_id in seen:
            raise InvalidBindingError(
                f"duplicate tool_id in bindings: {binding.tool_id!r}"
            )
        seen.add(binding.tool_id)
        result.append(binding)
    result.sort(key=lambda item: item.tool_id)
    return tuple(result)


def _distribution_from_dict(data: Any) -> InstalledDistribution:
    if not isinstance(data, Mapping):
        raise InvalidBindingError("inventory entries must be objects")
    _check_keys(data, {"name", "version"}, {"name", "version"}, "inventory entry")
    return InstalledDistribution(
        name=_require_text(data["name"], "inventory name"),
        version=_require_text(data["version"], "inventory version"),
    )


@dataclass(frozen=True)
class EnvironmentSnapshot:
    """Validated, immutable snapshot of one environment generation."""

    environment_id: str
    generation_id: str
    interpreter_path: str
    python_version: str
    manifest_path: str
    inventory: tuple[InstalledDistribution, ...]
    bindings: tuple[Binding, ...]
    validated_revision: int
    validated_at: str

    def __post_init__(self) -> None:
        environment_id = _environment_id(self.environment_id)
        generation_id = _generation_id(self.generation_id)
        object.__setattr__(self, "environment_id", environment_id)
        object.__setattr__(self, "generation_id", generation_id)
        interpreter = _require_text(self.interpreter_path, "interpreter_path")
        if not os.path.isabs(interpreter):
            raise InvalidBindingError(
                f"interpreter_path must be absolute, got {interpreter!r}"
            )
        object.__setattr__(self, "interpreter_path", interpreter)
        object.__setattr__(
            self, "python_version", _require_text(self.python_version, "python_version")
        )
        manifest = _require_text(self.manifest_path, "manifest_path")
        if not os.path.isabs(manifest):
            raise InvalidBindingError(
                f"manifest_path must be absolute, got {manifest!r}"
            )
        object.__setattr__(self, "manifest_path", manifest)
        inventory = tuple(self.inventory)
        for item in inventory:
            if not isinstance(item, InstalledDistribution):
                raise InvalidBindingError(
                    "inventory entries must be InstalledDistribution objects"
                )
        names = [item.name for item in inventory]
        if len(names) != len(set(names)):
            raise InvalidBindingError("inventory has duplicate distribution names")
        object.__setattr__(
            self, "inventory", tuple(sorted(inventory, key=lambda item: item.name))
        )
        object.__setattr__(
            self,
            "bindings",
            _canonical_bindings(
                tuple(self.bindings),
                environment_id=environment_id,
                generation_id=generation_id,
            ),
        )
        object.__setattr__(
            self,
            "validated_revision",
            _require_positive_int(self.validated_revision, "validated_revision"),
        )
        object.__setattr__(
            self, "validated_at", _require_text(self.validated_at, "validated_at")
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "interpreter_path": self.interpreter_path,
            "python_version": self.python_version,
            "manifest_path": self.manifest_path,
            "inventory": [item.to_dict() for item in self.inventory],
            "bindings": [item.to_dict() for item in self.bindings],
            "validated_revision": self.validated_revision,
            "validated_at": self.validated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvironmentSnapshot:
        """Validate and construct a snapshot from its JSON representation."""
        if not isinstance(data, Mapping):
            raise InvalidBindingError("environment snapshot must be an object")
        required = {
            "environment_id",
            "generation_id",
            "interpreter_path",
            "python_version",
            "manifest_path",
            "inventory",
            "bindings",
            "validated_revision",
            "validated_at",
        }
        _check_keys(data, required, required, "environment snapshot")
        inventory_raw = data["inventory"]
        bindings_raw = data["bindings"]
        if not isinstance(inventory_raw, list):
            raise InvalidBindingError("environment snapshot inventory must be a list")
        if not isinstance(bindings_raw, list):
            raise InvalidBindingError("environment snapshot bindings must be a list")
        return cls(
            environment_id=data["environment_id"],
            generation_id=data["generation_id"],
            interpreter_path=data["interpreter_path"],
            python_version=data["python_version"],
            manifest_path=data["manifest_path"],
            inventory=tuple(_distribution_from_dict(item) for item in inventory_raw),
            bindings=tuple(Binding.from_dict(item) for item in bindings_raw),
            validated_revision=data["validated_revision"],
            validated_at=data["validated_at"],
        )


@dataclass(frozen=True)
class Revision:
    """Immutable committed configuration snapshot (generations and bindings).

    Attributes:
        revision_id: Monotonic committed revision number.
        created_at: UTC timestamp when the revision committed.
        kind: ``"commit"``, ``"rollback"`` or ``"uninstall"``.
        parent_revision: Previously active revision number, if any.
        environment_id: Environment targeted by this revision, if any.
        generation_id: Generation activated/removed by this revision.
        previous_generation_id: Previously active generation for the target.
        republished_from: Original validated revision for a rollback snapshot.
        environments: Active environment snapshots sorted by environment id.
    """

    revision_id: int
    created_at: str
    kind: str
    parent_revision: int | None
    environment_id: str | None
    generation_id: str | None
    previous_generation_id: str | None
    republished_from: int | None
    environments: tuple[EnvironmentSnapshot, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "revision_id", _require_positive_int(self.revision_id, "revision_id")
        )
        object.__setattr__(
            self, "created_at", _require_text(self.created_at, "created_at")
        )
        if self.kind not in REVISION_KINDS:
            raise InvalidBindingError(f"revision kind must be one of {REVISION_KINDS}")
        object.__setattr__(
            self,
            "parent_revision",
            _optional_positive_int(self.parent_revision, "parent_revision"),
        )
        environment_id = self.environment_id
        if environment_id is not None:
            environment_id = _environment_id(environment_id)
        object.__setattr__(self, "environment_id", environment_id)
        generation_id = self.generation_id
        if generation_id is not None:
            generation_id = _generation_id(generation_id)
        object.__setattr__(self, "generation_id", generation_id)
        previous = self.previous_generation_id
        if previous is not None:
            previous = _generation_id(previous, "previous_generation_id")
        object.__setattr__(self, "previous_generation_id", previous)
        object.__setattr__(
            self,
            "republished_from",
            _optional_positive_int(self.republished_from, "republished_from"),
        )
        environments = tuple(self.environments)
        seen_envs: set[str] = set()
        seen_tools: set[str] = set()
        for snapshot in environments:
            if not isinstance(snapshot, EnvironmentSnapshot):
                raise InvalidBindingError(
                    "revision environments must be EnvironmentSnapshot objects"
                )
            if snapshot.environment_id in seen_envs:
                raise InvalidBindingError(
                    f"duplicate environment in revision: {snapshot.environment_id!r}"
                )
            seen_envs.add(snapshot.environment_id)
            for binding in snapshot.bindings:
                if binding.tool_id in seen_tools:
                    raise InvalidBindingError(
                        f"duplicate tool binding across environments: {binding.tool_id!r}"
                    )
                seen_tools.add(binding.tool_id)
        environments = tuple(sorted(environments, key=lambda item: item.environment_id))
        object.__setattr__(self, "environments", environments)

    def snapshot_for(self, environment_id: str) -> EnvironmentSnapshot | None:
        """Return the active snapshot for *environment_id*, when present."""
        for snapshot in self.environments:
            if snapshot.environment_id == environment_id:
                return snapshot
        return None

    @property
    def bindings(self) -> tuple[Binding, ...]:
        """Return every active binding sorted by tool identifier."""
        items = [
            binding for snapshot in self.environments for binding in snapshot.bindings
        ]
        items.sort(key=lambda item: item.tool_id)
        return tuple(items)

    def binding_for(self, tool_id: str) -> Binding | None:
        """Return the active binding for *tool_id*, when present."""
        for binding in self.bindings:
            if binding.tool_id == tool_id:
                return binding
        return None

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "revision_id": self.revision_id,
            "created_at": self.created_at,
            "kind": self.kind,
            "parent_revision": self.parent_revision,
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "previous_generation_id": self.previous_generation_id,
            "republished_from": self.republished_from,
            "environments": [snapshot.to_dict() for snapshot in self.environments],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Revision:
        """Validate and construct a revision from its JSON representation."""
        if not isinstance(data, Mapping):
            raise InvalidBindingError("revision must be an object")
        required = {
            "revision_id",
            "created_at",
            "kind",
            "parent_revision",
            "environment_id",
            "generation_id",
            "previous_generation_id",
            "republished_from",
            "environments",
        }
        _check_keys(data, required, required, "revision")
        environments_raw = data["environments"]
        if not isinstance(environments_raw, list):
            raise InvalidBindingError("revision environments must be a list")
        return cls(
            revision_id=data["revision_id"],
            created_at=data["created_at"],
            kind=data["kind"],
            parent_revision=data["parent_revision"],
            environment_id=data["environment_id"],
            generation_id=data["generation_id"],
            previous_generation_id=data["previous_generation_id"],
            republished_from=data["republished_from"],
            environments=tuple(
                EnvironmentSnapshot.from_dict(item) for item in environments_raw
            ),
        )


@dataclass(frozen=True, order=True)
class GenerationRef:
    """Identifier pair for one environment generation."""

    environment_id: str
    generation_id: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment_id", _environment_id(self.environment_id))
        object.__setattr__(self, "generation_id", _generation_id(self.generation_id))

    def __str__(self) -> str:
        return f"{self.environment_id}/{self.generation_id}"

    def to_dict(self) -> dict[str, str]:
        """Return the JSON-compatible representation."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
        }


@dataclass(frozen=True)
class GenerationView:
    """Observed lifecycle state of one generation, including leases."""

    environment_id: str
    generation_id: str
    status: str
    active_leases: int
    manifest_path: str
    quarantine_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "status": self.status,
            "active_leases": self.active_leases,
            "manifest_path": self.manifest_path,
            "quarantine_reason": self.quarantine_reason,
        }


@dataclass(frozen=True)
class DrainStatus:
    """Lease-aware drain observation for one generation."""

    environment_id: str
    generation_id: str
    status: str
    active_leases: int
    drained: bool

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "status": self.status,
            "active_leases": self.active_leases,
            "drained": self.drained,
        }


@dataclass(frozen=True)
class RecoveryReport:
    """Outcome of reconciling durable state after a restart."""

    restarted: bool
    rebuilt_revision: int | None
    orphaned_leases: int
    quarantined: tuple[GenerationRef, ...]
    retired_drains: tuple[GenerationRef, ...]
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "restarted": self.restarted,
            "rebuilt_revision": self.rebuilt_revision,
            "orphaned_leases": self.orphaned_leases,
            "quarantined": [item.to_dict() for item in self.quarantined],
            "retired_drains": [item.to_dict() for item in self.retired_drains],
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class PreservedGeneration:
    """One generation retained by garbage collection with reasons."""

    environment_id: str
    generation_id: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class GarbageCollectionResult:
    """Outcome of one safe garbage-collection pass."""

    collected: tuple[GenerationRef, ...]
    preserved: tuple[PreservedGeneration, ...]
    errors: tuple[str, ...]
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible representation."""
        return {
            "collected": [item.to_dict() for item in self.collected],
            "preserved": [item.to_dict() for item in self.preserved],
            "errors": list(self.errors),
            "dry_run": self.dry_run,
        }


__all__ = [
    "ENVIRONMENT_INSTALLED",
    "ENVIRONMENT_STAGED",
    "ENVIRONMENT_UNINSTALLED",
    "GENERATION_ACTIVE",
    "GENERATION_DRAINING",
    "GENERATION_QUARANTINED",
    "GENERATION_RETIRED",
    "GENERATION_STAGED",
    "GENERATION_STATUSES",
    "REVISION_KINDS",
    "Binding",
    "DrainStatus",
    "EnvironmentSnapshot",
    "GarbageCollectionResult",
    "GenerationRef",
    "GenerationView",
    "PreservedGeneration",
    "RecoveryReport",
    "Revision",
]
