"""Durable generation lifecycle: activation, draining, rollback and GC.

The lifecycle owns the server-side persisted binding configuration.  Every
mutation reloads a single durable state document under an advisory file lock,
checks compare-and-swap expectations against the freshly loaded active revision
and generation, and commits the complete revision snapshot (active generations
and bindings) with one atomic replace.  Provisioning remains in
:mod:`toolregistry_server.environments.provisioning`; this module activates
staged generations, leases generation snapshots at admission, drains superseded
generations without interrupting active leases, republishes retained validated
snapshots on rollback, stops admission on uninstall, reconciles ownership and
orphaned leases on restart (quarantining uncertain generations and never
replaying work), and collects only retired, unpinned, undrained-safe
generations.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from .adapter import (
    ADAPTER_REASON_COMMIT,
    ADAPTER_REASON_RESTART,
    ADAPTER_REASON_ROLLBACK,
    ADAPTER_REASON_UNINSTALL,
    NullEnvironmentBindingAdapter,
)
from .errors import (
    AdmissionStoppedError,
    BindingNotFoundError,
    EnvironmentLifecycleError,
    EnvironmentNotFoundError,
    GenerationNotActiveError,
    GenerationNotFoundError,
    GenerationQuarantinedError,
    GenerationStateError,
    InvalidBindingError,
    LifecycleAdapterError,
    LifecycleStateError,
    RevisionConflictError,
    RevisionNotFoundError,
    StateOwnershipError,
)
from .models import (
    ENVIRONMENT_INSTALLED,
    ENVIRONMENT_STAGED,
    ENVIRONMENT_UNINSTALLED,
    GENERATION_ACTIVE,
    GENERATION_DRAINING,
    GENERATION_QUARANTINED,
    GENERATION_RETIRED,
    GENERATION_STAGED,
    GENERATION_STATUSES,
    Binding,
    DrainStatus,
    EnvironmentSnapshot,
    GarbageCollectionResult,
    GenerationRef,
    GenerationView,
    PreservedGeneration,
    RecoveryReport,
    Revision,
)
from .provisioning import (
    EnvironmentManifest,
    EnvironmentProvisioner,
    EnvironmentStore,
    InstalledDistribution,
    InvalidProvisioningRequest,
    ProvisioningError,
    ProvisioningRequest,
    StagedEnvironment,
    load_manifest,
    validate_environment_id,
    validate_generation_id,
)

STATE_SCHEMA_VERSION = 1
_STATE_DIR_NAME = ".state"
_STATE_FILE_NAME = "state.json"
_LOCK_FILE_NAME = "state.lock"
_DEFAULT_ROLLBACK_RETENTION = 2


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gen_key(environment_id: str, generation_id: str) -> str:
    return f"{environment_id}/{generation_id}"


def _ref_from_key(key: str) -> GenerationRef:
    environment_id, _, generation_id = key.partition("/")
    return GenerationRef(environment_id, generation_id)


def _validated_environment_id(value: Any, label: str = "environment_id") -> str:
    if not isinstance(value, str):
        raise InvalidBindingError(f"{label} must be a string, got {value!r}")
    try:
        return validate_environment_id(value)
    except InvalidProvisioningRequest as exc:
        raise InvalidBindingError(f"{label}: {exc}") from exc


def _validated_generation_id(value: Any, label: str = "generation_id") -> str:
    if not isinstance(value, str):
        raise InvalidBindingError(f"{label} must be a string, got {value!r}")
    try:
        return validate_generation_id(value)
    except InvalidProvisioningRequest as exc:
        raise InvalidBindingError(f"{label}: {exc}") from exc


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidBindingError(f"{label} must be a non-empty string")
    return value


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, label)


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidBindingError(f"{label} must be a positive integer, got {value!r}")
    return value


def _optional_positive_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _positive_int(value, label)


def _owner_pid(owner: Mapping[str, Any] | None) -> int:
    if not owner:
        return 0
    try:
        return int(owner.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _pid_is_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            process_query_limited_information, False, pid
        )
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() == 5
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _remove_tree(path: Path) -> str | None:
    if not path.exists() and not path.is_symlink():
        return None
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return str(exc)
    return None


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    """Hold an advisory cross-process lock for one lifecycle state root."""
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _write_state_atomic(path: Path, state: _State) -> None:
    text = json.dumps(state.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
    descriptor, temporary = tempfile.mkstemp(
        prefix=".state-", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _read_state_file(path: Path) -> _State | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LifecycleStateError(
            f"could not read lifecycle state {path}: {exc}"
        ) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LifecycleStateError(
            f"invalid lifecycle state JSON in {path}: {exc}"
        ) from exc
    if not isinstance(data, Mapping):
        raise LifecycleStateError(f"lifecycle state must be a JSON object: {path}")
    return _state_from_dict(data)


# ---------------------------------------------------------------------------
# Internal state records
# ---------------------------------------------------------------------------


@dataclass
class _GenerationRecord:
    environment_id: str
    generation_id: str
    status: str
    manifest_path: str
    staged_at: str | None = None
    activated_at: str | None = None
    retired_at: str | None = None
    quarantined_at: str | None = None
    quarantine_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "status": self.status,
            "manifest_path": self.manifest_path,
            "staged_at": self.staged_at,
            "activated_at": self.activated_at,
            "retired_at": self.retired_at,
            "quarantined_at": self.quarantined_at,
            "quarantine_reason": self.quarantine_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _GenerationRecord:
        if not isinstance(data, Mapping):
            raise InvalidBindingError("generation record must be an object")
        expected = {
            "environment_id",
            "generation_id",
            "status",
            "manifest_path",
            "staged_at",
            "activated_at",
            "retired_at",
            "quarantined_at",
            "quarantine_reason",
        }
        if set(data) != expected:
            raise InvalidBindingError("generation record has invalid fields")
        status = _require_text(data["status"], "generation status")
        if status not in GENERATION_STATUSES:
            raise InvalidBindingError(f"invalid generation status {status!r}")
        manifest_path = _require_text(data["manifest_path"], "manifest_path")
        if not os.path.isabs(manifest_path):
            raise InvalidBindingError("generation manifest_path must be absolute")
        return cls(
            environment_id=_validated_environment_id(data["environment_id"]),
            generation_id=_validated_generation_id(data["generation_id"]),
            status=status,
            manifest_path=manifest_path,
            staged_at=_optional_text(data["staged_at"], "staged_at"),
            activated_at=_optional_text(data["activated_at"], "activated_at"),
            retired_at=_optional_text(data["retired_at"], "retired_at"),
            quarantined_at=_optional_text(data["quarantined_at"], "quarantined_at"),
            quarantine_reason=_optional_text(
                data["quarantine_reason"], "quarantine_reason"
            ),
        )


@dataclass
class _EnvironmentRecord:
    status: str
    active: EnvironmentSnapshot | None = None
    rollback: list[EnvironmentSnapshot] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "active": self.active.to_dict() if self.active is not None else None,
            "rollback": [snapshot.to_dict() for snapshot in self.rollback],
        }

    @classmethod
    def from_dict(
        cls, environment_id: str, data: Mapping[str, Any]
    ) -> _EnvironmentRecord:
        if not isinstance(data, Mapping):
            raise InvalidBindingError("environment record must be an object")
        if set(data) != {"status", "active", "rollback"}:
            raise InvalidBindingError("environment record has invalid fields")
        status = _require_text(data["status"], "environment status")
        if status not in (
            ENVIRONMENT_STAGED,
            ENVIRONMENT_INSTALLED,
            ENVIRONMENT_UNINSTALLED,
        ):
            raise InvalidBindingError(f"invalid environment status {status!r}")
        active_raw = data["active"]
        active = (
            None if active_raw is None else EnvironmentSnapshot.from_dict(active_raw)
        )
        if active is not None and active.environment_id != environment_id:
            raise InvalidBindingError("active snapshot belongs to another environment")
        rollback_raw = data["rollback"]
        if not isinstance(rollback_raw, list):
            raise InvalidBindingError("environment rollback must be a list")
        rollback = [EnvironmentSnapshot.from_dict(item) for item in rollback_raw]
        seen_generations: set[str] = set()
        for snapshot in rollback:
            if snapshot.environment_id != environment_id:
                raise InvalidBindingError(
                    "rollback snapshot belongs to another environment"
                )
            if snapshot.generation_id in seen_generations:
                raise InvalidBindingError("duplicate rollback snapshot generation")
            seen_generations.add(snapshot.generation_id)
        if active is not None and active.generation_id in seen_generations:
            raise InvalidBindingError("active snapshot duplicates a rollback snapshot")
        return cls(status=status, active=active, rollback=rollback)


@dataclass
class _LeaseRecord:
    lease_id: str
    environment_id: str
    generation_id: str
    tool_id: str | None
    owner_instance: str
    owner_pid: int
    acquired_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "tool_id": self.tool_id,
            "owner_instance": self.owner_instance,
            "owner_pid": self.owner_pid,
            "acquired_at": self.acquired_at,
        }

    @classmethod
    def from_dict(cls, lease_id: str, data: Mapping[str, Any]) -> _LeaseRecord:
        if not isinstance(data, Mapping):
            raise InvalidBindingError("lease record must be an object")
        expected = {
            "lease_id",
            "environment_id",
            "generation_id",
            "tool_id",
            "owner_instance",
            "owner_pid",
            "acquired_at",
        }
        if set(data) != expected:
            raise InvalidBindingError("lease record has invalid fields")
        recorded_id = _require_text(data["lease_id"], "lease_id")
        if recorded_id != lease_id:
            raise InvalidBindingError("lease record id does not match its key")
        owner_pid = data["owner_pid"]
        if (
            isinstance(owner_pid, bool)
            or not isinstance(owner_pid, int)
            or owner_pid <= 0
        ):
            raise InvalidBindingError("lease owner_pid must be a positive integer")
        return cls(
            lease_id=recorded_id,
            environment_id=_validated_environment_id(data["environment_id"]),
            generation_id=_validated_generation_id(data["generation_id"]),
            tool_id=_optional_text(data["tool_id"], "tool_id"),
            owner_instance=_require_text(data["owner_instance"], "owner_instance"),
            owner_pid=owner_pid,
            acquired_at=_require_text(data["acquired_at"], "acquired_at"),
        )


@dataclass
class _State:
    schema_version: int
    revision_counter: int
    active_revision: int | None
    owner: dict[str, Any] | None
    environments: dict[str, _EnvironmentRecord]
    generations: dict[str, _GenerationRecord]
    leases: dict[str, _LeaseRecord]
    revisions: dict[int, Revision]

    @classmethod
    def initial(cls, owner: dict[str, Any]) -> _State:
        return cls(
            schema_version=STATE_SCHEMA_VERSION,
            revision_counter=0,
            active_revision=None,
            owner=owner,
            environments={},
            generations={},
            leases={},
            revisions={},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "revision_counter": self.revision_counter,
            "active_revision": self.active_revision,
            "owner": self.owner,
            "environments": {
                env_id: record.to_dict()
                for env_id, record in sorted(self.environments.items())
            },
            "generations": {
                key: record.to_dict()
                for key, record in sorted(self.generations.items())
            },
            "leases": {
                lease_id: record.to_dict()
                for lease_id, record in sorted(self.leases.items())
            },
            "revisions": {
                str(revision_id): revision.to_dict()
                for revision_id, revision in sorted(self.revisions.items())
            },
        }


def _parse_owner(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise InvalidBindingError("owner must be an object or null")
    return {
        "instance": _require_text(raw.get("instance"), "owner.instance"),
        "pid": _positive_int(raw.get("pid"), "owner.pid"),
        "started_at": _require_text(raw.get("started_at"), "owner.started_at"),
    }


def _parse_environments(raw: Any) -> dict[str, _EnvironmentRecord]:
    if not isinstance(raw, Mapping):
        raise InvalidBindingError("environments must be an object")
    environments: dict[str, _EnvironmentRecord] = {}
    for env_id, record_raw in raw.items():
        if not isinstance(env_id, str):
            raise InvalidBindingError("environment keys must be strings")
        validated = _validated_environment_id(env_id)
        environments[validated] = _EnvironmentRecord.from_dict(validated, record_raw)
    return environments


def _parse_generations(raw: Any) -> dict[str, _GenerationRecord]:
    if not isinstance(raw, Mapping):
        raise InvalidBindingError("generations must be an object")
    generations: dict[str, _GenerationRecord] = {}
    for key, record_raw in raw.items():
        if not isinstance(key, str):
            raise InvalidBindingError("generation keys must be strings")
        record = _GenerationRecord.from_dict(record_raw)
        if key != _gen_key(record.environment_id, record.generation_id):
            raise InvalidBindingError("generation key does not match record")
        generations[key] = record
    return generations


def _parse_leases(raw: Any) -> dict[str, _LeaseRecord]:
    if not isinstance(raw, Mapping):
        raise InvalidBindingError("leases must be an object")
    leases: dict[str, _LeaseRecord] = {}
    for lease_id, record_raw in raw.items():
        if not isinstance(lease_id, str):
            raise InvalidBindingError("lease keys must be strings")
        leases[lease_id] = _LeaseRecord.from_dict(lease_id, record_raw)
    return leases


def _parse_revisions(raw: Any) -> dict[int, Revision]:
    if not isinstance(raw, Mapping):
        raise InvalidBindingError("revisions must be an object")
    revisions: dict[int, Revision] = {}
    for revision_key, revision_raw in raw.items():
        try:
            revision_id = int(revision_key)
        except (TypeError, ValueError) as exc:
            raise InvalidBindingError(
                f"revision key must be an integer string: {revision_key!r}"
            ) from exc
        revision = Revision.from_dict(revision_raw)
        if revision.revision_id != revision_id:
            raise InvalidBindingError("revision key does not match revision_id")
        revisions[revision_id] = revision
    return revisions


def _state_from_dict(data: Mapping[str, Any]) -> _State:
    try:
        required = {
            "schema_version",
            "revision_counter",
            "active_revision",
            "owner",
            "environments",
            "generations",
            "leases",
            "revisions",
        }
        if set(data) != required:
            raise InvalidBindingError("lifecycle state has invalid top-level fields")
        schema_version = data["schema_version"]
        if schema_version != STATE_SCHEMA_VERSION:
            raise InvalidBindingError(
                f"unsupported lifecycle state schema_version: {schema_version!r}"
            )
        counter = data["revision_counter"]
        if isinstance(counter, bool) or not isinstance(counter, int) or counter < 0:
            raise InvalidBindingError("revision_counter must be a non-negative integer")
        active_revision = _optional_positive_int(
            data["active_revision"], "active_revision"
        )
        owner = _parse_owner(data["owner"])
        environments = _parse_environments(data["environments"])
        generations = _parse_generations(data["generations"])
        leases = _parse_leases(data["leases"])
        revisions = _parse_revisions(data["revisions"])
        if revisions and counter < max(revisions):
            raise InvalidBindingError("revision_counter is behind stored revisions")
        if active_revision is not None and active_revision not in revisions:
            raise InvalidBindingError(
                f"active revision {active_revision} is not stored in state"
            )
        return _State(
            schema_version=STATE_SCHEMA_VERSION,
            revision_counter=counter,
            active_revision=active_revision,
            owner=owner,
            environments=environments,
            generations=generations,
            leases=leases,
            revisions=revisions,
        )
    except LifecycleStateError:
        raise
    except (
        InvalidBindingError,
        InvalidProvisioningRequest,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        raise LifecycleStateError(f"invalid lifecycle state: {exc}") from exc


# ---------------------------------------------------------------------------
# Leases
# ---------------------------------------------------------------------------


class EnvironmentLease:
    """Lease pinning one admitted call to an immutable generation snapshot.

    The lease is created by :meth:`EnvironmentLifecycle.acquire_lease` or
    :meth:`EnvironmentLifecycle.admit_tool`.  It pins the generation through
    terminal cleanup and is never retargeted by a later activation.  Call
    :meth:`release` (or use the context manager) when the call finishes.
    """

    def __init__(
        self,
        lifecycle: EnvironmentLifecycle,
        lease_id: str,
        snapshot: EnvironmentSnapshot,
        binding: Binding | None,
        acquired_at: str,
    ) -> None:
        self._lifecycle = lifecycle
        self.lease_id = lease_id
        self.snapshot = snapshot
        self.environment_id = snapshot.environment_id
        self.generation_id = snapshot.generation_id
        self.interpreter_path = snapshot.interpreter_path
        self.bindings = snapshot.bindings
        self.binding = binding
        self.tool_id = binding.tool_id if binding is not None else None
        self.acquired_at = acquired_at
        self._released = False

    @property
    def released(self) -> bool:
        """Whether this lease has been released."""
        return self._released

    def release(self) -> None:
        """Release the lease.  Idempotent; releasing after recovery is a no-op."""
        if self._released:
            return
        self._released = True
        self._lifecycle._release_lease(self.lease_id)

    def __enter__(self) -> EnvironmentLease:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Lifecycle manager
# ---------------------------------------------------------------------------


class EnvironmentLifecycle:
    """Durable generation activation, draining, rollback, uninstall and GC.

    Args:
        root: Managed environment store root (same root as
            :class:`EnvironmentStore`, which also holds a hidden ``.state``
            control directory).
        adapter: Optional binding adapter implementing
            :class:`EnvironmentBindingAdapter`; defaults to a no-op adapter.
        rollback_retention: Number of superseded validated snapshots retained
            per environment as rollback pins.  ``0`` disables rollback pins.
        takeover: Force reconciliation even when the recorded owner pid is
            still alive in another process.
        provisioner: Optional :class:`EnvironmentProvisioner` sharing *root*.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        adapter: Any = None,
        rollback_retention: int = _DEFAULT_ROLLBACK_RETENTION,
        takeover: bool = False,
        provisioner: EnvironmentProvisioner | None = None,
    ) -> None:
        self.store = EnvironmentStore(root)
        if (
            isinstance(rollback_retention, bool)
            or not isinstance(rollback_retention, int)
            or rollback_retention < 0
        ):
            raise InvalidBindingError(
                "rollback_retention must be a non-negative integer, "
                f"got {rollback_retention!r}"
            )
        self._rollback_retention = rollback_retention
        if provisioner is not None:
            if not isinstance(provisioner, EnvironmentProvisioner):
                raise TypeError("provisioner must be an EnvironmentProvisioner")
            if provisioner.store.root != self.store.root:
                raise EnvironmentLifecycleError(
                    "provisioner store root must match the lifecycle root"
                )
            self.provisioner = provisioner
        else:
            self.provisioner = EnvironmentProvisioner(self.store.root)
        if adapter is None:
            adapter = NullEnvironmentBindingAdapter()
        if not callable(getattr(adapter, "apply_revision", None)):
            raise TypeError("adapter must implement apply_revision")
        self._adapter = adapter
        self._state_dir = self.store.root / _STATE_DIR_NAME
        self._state_path = self._state_dir / _STATE_FILE_NAME
        self._lock_path = self._state_dir / _LOCK_FILE_NAME
        self._thread_lock = threading.RLock()
        self._instance_id = f"inst-{uuid.uuid4().hex}"
        self.recovery_report = RecoveryReport(False, None, 0, (), (), False)
        self._initialize(takeover)

    @property
    def binding_adapter(self) -> Any:
        """Return the binding adapter configured for this lifecycle."""
        return self._adapter

    # -- initialization and recovery -------------------------------------

    def _owner_record(self) -> dict[str, Any]:
        return {
            "instance": self._instance_id,
            "pid": os.getpid(),
            "started_at": _utc_now(),
        }

    def _initialize(self, takeover: bool) -> None:
        self.store.root.mkdir(parents=True, exist_ok=True)
        self._state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(self._state_dir, 0o700)
        report: RecoveryReport
        events: list[tuple[str, str, str, str]] = []
        active: Revision | None = None
        with self._thread_lock, _file_lock(self._lock_path):
            existing = _read_state_file(self._state_path)
            if existing is None:
                state = _State.initial(self._owner_record())
                _write_state_atomic(self._state_path, state)
                self.recovery_report = RecoveryReport(False, None, 0, (), (), False)
                return
            owner = existing.owner
            if owner is not None and owner.get("instance") != self._instance_id:
                pid = _owner_pid(owner)
                if not takeover and pid != os.getpid() and _pid_is_alive(pid):
                    raise StateOwnershipError(
                        f"lifecycle state {self._state_dir} is owned by live pid {pid}",
                        owner_pid=pid,
                    )
            report, events = self._recover_locked(existing)
            _write_state_atomic(self._state_path, existing)
            if existing.active_revision is not None:
                active = existing.revisions.get(existing.active_revision)
        self.recovery_report = report
        if active is not None:
            self._sync_adapter(active, None, ADAPTER_REASON_RESTART)
        for event in events:
            self._notify_generation_state(event)

    def _quarantine_orphaned_leases(
        self,
        state: _State,
        orphaned: list[_LeaseRecord],
        now: str,
    ) -> tuple[list[tuple[str, str, str, str]], dict[str, GenerationRef]]:
        events: list[tuple[str, str, str, str]] = []
        quarantined: dict[str, GenerationRef] = {}
        orphan_counts: dict[str, int] = {}
        for lease in orphaned:
            key = _gen_key(lease.environment_id, lease.generation_id)
            orphan_counts[key] = orphan_counts.get(key, 0) + 1
        for key in sorted(orphan_counts):
            record = state.generations.get(key)
            if record is None or record.status == GENERATION_QUARANTINED:
                continue
            reason = (
                f"{orphan_counts[key]} orphaned in-flight lease(s) after "
                "restart: outcome unknown"
            )
            self._set_quarantine(record, reason, now)
            events.append(
                (
                    record.environment_id,
                    record.generation_id,
                    GENERATION_QUARANTINED,
                    "orphaned_lease",
                )
            )
            quarantined[key] = GenerationRef(
                record.environment_id, record.generation_id
            )
        return events, quarantined

    def _retire_draining_on_restart(
        self, state: _State, now: str
    ) -> tuple[list[tuple[str, str, str, str]], list[GenerationRef]]:
        events: list[tuple[str, str, str, str]] = []
        retired: list[GenerationRef] = []
        for key in sorted(state.generations):
            record = state.generations[key]
            if record.status != GENERATION_DRAINING:
                continue
            record.status = GENERATION_RETIRED
            record.retired_at = now
            retired.append(GenerationRef(record.environment_id, record.generation_id))
            events.append(
                (
                    record.environment_id,
                    record.generation_id,
                    GENERATION_RETIRED,
                    "restart_drain_complete",
                )
            )
        return events, retired

    def _rebuild_environment_snapshot(
        self,
        state: _State,
        snapshot: EnvironmentSnapshot,
        targets: dict[str, tuple[str, str, EnvironmentSnapshot | None]],
    ) -> None:
        env_id = snapshot.environment_id
        env_record = state.environments.get(env_id)
        if env_record is None:
            env_record = _EnvironmentRecord(
                status=ENVIRONMENT_INSTALLED, active=snapshot, rollback=[]
            )
            state.environments[env_id] = env_record
        else:
            env_record.status = ENVIRONMENT_INSTALLED
            env_record.active = snapshot
        key = _gen_key(env_id, snapshot.generation_id)
        record = state.generations.get(key)
        if record is None:
            record = _GenerationRecord(
                environment_id=env_id,
                generation_id=snapshot.generation_id,
                status=GENERATION_ACTIVE,
                manifest_path=snapshot.manifest_path,
                activated_at=snapshot.validated_at,
            )
            state.generations[key] = record
        elif record.status != GENERATION_QUARANTINED:
            record.status = GENERATION_ACTIVE
            if record.activated_at is None:
                record.activated_at = snapshot.validated_at
        if record.status != GENERATION_QUARANTINED:
            targets[key] = (env_id, snapshot.generation_id, snapshot)

    def _mark_revision_omitted_environment(
        self, env_record: _EnvironmentRecord
    ) -> None:
        if env_record.active is not None:
            env_record.active = None
            env_record.rollback = []
        if env_record.status == ENVIRONMENT_INSTALLED:
            env_record.status = ENVIRONMENT_UNINSTALLED

    def _rebuild_active_revision(
        self, state: _State
    ) -> tuple[int | None, dict[str, tuple[str, str, EnvironmentSnapshot | None]]]:
        rebuilt_revision = state.active_revision
        targets: dict[str, tuple[str, str, EnvironmentSnapshot | None]] = {}
        if rebuilt_revision is None:
            return None, targets
        revision = state.revisions.get(rebuilt_revision)
        if revision is None:
            raise LifecycleStateError(
                f"active revision {rebuilt_revision} is missing from state"
            )
        installed_ids = {snapshot.environment_id for snapshot in revision.environments}
        for snapshot in revision.environments:
            self._rebuild_environment_snapshot(state, snapshot, targets)
        for env_id, env_record in state.environments.items():
            if env_id not in installed_ids:
                self._mark_revision_omitted_environment(env_record)
        return rebuilt_revision, targets

    def _add_rollback_validation_targets(
        self,
        state: _State,
        targets: dict[str, tuple[str, str, EnvironmentSnapshot | None]],
    ) -> None:
        for env_id, env_record in state.environments.items():
            for snapshot in env_record.rollback:
                key = _gen_key(env_id, snapshot.generation_id)
                record = state.generations.get(key)
                if record is None:
                    record = _GenerationRecord(
                        environment_id=env_id,
                        generation_id=snapshot.generation_id,
                        status=GENERATION_RETIRED,
                        manifest_path=snapshot.manifest_path,
                    )
                    state.generations[key] = record
                if record.status == GENERATION_QUARANTINED:
                    continue
                targets.setdefault(key, (env_id, snapshot.generation_id, snapshot))

    def _validate_recovery_targets(
        self,
        state: _State,
        targets: dict[str, tuple[str, str, EnvironmentSnapshot | None]],
        now: str,
    ) -> tuple[list[tuple[str, str, str, str]], dict[str, GenerationRef]]:
        events: list[tuple[str, str, str, str]] = []
        quarantined: dict[str, GenerationRef] = {}
        for key in sorted(targets):
            env_id, gen_id, snapshot = targets[key]
            record = state.generations[key]
            try:
                if snapshot is not None:
                    self._validate_snapshot(snapshot)
                else:  # pragma: no cover - active/rollback targets carry snapshots
                    self._load_generation_manifest(env_id, gen_id, record.manifest_path)
            except Exception as exc:
                self._set_quarantine(record, f"restart validation failed: {exc}", now)
                events.append(
                    (
                        env_id,
                        gen_id,
                        GENERATION_QUARANTINED,
                        "restart_validation_failed",
                    )
                )
                quarantined[key] = GenerationRef(env_id, gen_id)
        return events, quarantined

    def _recover_locked(
        self, state: _State
    ) -> tuple[RecoveryReport, list[tuple[str, str, str, str]]]:
        now = _utc_now()
        orphaned = list(state.leases.values())
        state.leases.clear()
        orphan_events, quarantined = self._quarantine_orphaned_leases(
            state, orphaned, now
        )
        drain_events, retired_drains = self._retire_draining_on_restart(state, now)
        rebuilt_revision, validation_targets = self._rebuild_active_revision(state)
        self._add_rollback_validation_targets(state, validation_targets)
        validation_events, validation_quarantined = self._validate_recovery_targets(
            state, validation_targets, now
        )
        quarantined.update(validation_quarantined)
        state.owner = self._owner_record()
        report = RecoveryReport(
            restarted=True,
            rebuilt_revision=rebuilt_revision,
            orphaned_leases=len(orphaned),
            quarantined=tuple(sorted(quarantined.values())),
            retired_drains=tuple(sorted(retired_drains)),
            replayed=False,
        )
        return report, orphan_events + drain_events + validation_events

    def _set_quarantine(self, record: _GenerationRecord, reason: str, now: str) -> None:
        record.status = GENERATION_QUARANTINED
        record.quarantined_at = now
        record.quarantine_reason = reason

    # -- manifest validation ---------------------------------------------

    def _load_generation_manifest(
        self, environment_id: str, generation_id: str, manifest_path: str
    ) -> EnvironmentManifest:
        expected_path = self.store.manifest_path(environment_id, generation_id)
        if os.path.abspath(manifest_path) != str(expected_path):
            raise GenerationStateError(
                f"manifest path {manifest_path!r} does not match managed layout "
                f"{expected_path}"
            )
        try:
            manifest = load_manifest(expected_path)
        except ProvisioningError as exc:
            raise GenerationStateError(str(exc)) from exc
        if (
            manifest.environment_id != environment_id
            or manifest.generation_id != generation_id
        ):
            raise GenerationStateError(
                f"manifest identity does not match {environment_id!r}/{generation_id!r}"
            )
        if manifest.probe.ok is not True:
            raise GenerationStateError("manifest probe is not ok")
        venv_dir = self.store.venv_dir(environment_id, generation_id)
        if os.path.abspath(manifest.venv_path) != os.path.abspath(venv_dir):
            raise GenerationStateError(
                f"manifest venv_path {manifest.venv_path!r} does not match {venv_dir}"
            )
        relative = (
            Path("Scripts") / "python.exe"
            if os.name == "nt"
            else Path("bin") / "python"
        )
        expected_interpreter = os.path.abspath(venv_dir / relative)
        if os.path.abspath(manifest.interpreter_path) != expected_interpreter:
            raise GenerationStateError(
                f"manifest interpreter_path {manifest.interpreter_path!r} does not "
                f"match {expected_interpreter!r}"
            )
        interpreter = Path(manifest.interpreter_path)
        if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
            raise GenerationStateError(
                f"target interpreter is missing or not executable: {interpreter}"
            )
        return manifest

    def _validate_snapshot(self, snapshot: EnvironmentSnapshot) -> EnvironmentManifest:
        manifest = self._load_generation_manifest(
            snapshot.environment_id,
            snapshot.generation_id,
            snapshot.manifest_path,
        )
        if os.path.abspath(manifest.interpreter_path) != os.path.abspath(
            snapshot.interpreter_path
        ):
            raise GenerationStateError(
                "retained snapshot interpreter does not match the generation manifest"
            )
        if manifest.python_version != snapshot.python_version:
            raise GenerationStateError(
                "retained snapshot python_version does not match the generation manifest"
            )
        manifest_inventory = {item.name: item.version for item in manifest.inventory}
        snapshot_inventory = {item.name: item.version for item in snapshot.inventory}
        if manifest_inventory != snapshot_inventory:
            raise GenerationStateError(
                "retained snapshot inventory does not match the generation manifest"
            )
        return manifest

    def _make_snapshot(
        self,
        environment_id: str,
        generation_id: str,
        manifest: EnvironmentManifest,
        bindings: tuple[Binding, ...],
        revision_id: int,
        now: str,
    ) -> EnvironmentSnapshot:
        return EnvironmentSnapshot(
            environment_id=environment_id,
            generation_id=generation_id,
            interpreter_path=manifest.interpreter_path,
            python_version=manifest.python_version,
            manifest_path=str(self.store.manifest_path(environment_id, generation_id)),
            inventory=tuple(
                InstalledDistribution(name=item.name, version=item.version)
                for item in manifest.inventory
            ),
            bindings=bindings,
            validated_revision=revision_id,
            validated_at=now,
        )

    def _validate_binding_for_generation(
        self,
        item: Any,
        environment_id: str,
        generation_id: str,
        expected_interpreter: str,
        seen: set[str],
    ) -> Binding:
        if not isinstance(item, Binding):
            raise InvalidBindingError(
                f"bindings entries must be Binding objects, got {type(item).__name__}"
            )
        if item.environment_id != environment_id:
            raise InvalidBindingError(
                f"binding {item.tool_id!r} targets environment "
                f"{item.environment_id!r}, expected {environment_id!r}"
            )
        if item.generation_id != generation_id:
            raise InvalidBindingError(
                f"binding {item.tool_id!r} targets generation "
                f"{item.generation_id!r}, expected {generation_id!r}"
            )
        if os.path.abspath(item.interpreter_path) != expected_interpreter:
            raise InvalidBindingError(
                f"binding {item.tool_id!r} interpreter_path does not match "
                "the generation manifest interpreter"
            )
        if item.tool_id in seen:
            raise InvalidBindingError(
                f"duplicate tool_id in bindings: {item.tool_id!r}"
            )
        seen.add(item.tool_id)
        return item

    def _check_tool_id_collisions(
        self, state: _State, environment_id: str, tool_ids: set[str]
    ) -> None:
        for other_env_id, other_record in state.environments.items():
            if other_env_id == environment_id:
                continue
            if (
                other_record.status != ENVIRONMENT_INSTALLED
                or other_record.active is None
            ):
                continue
            for other_binding in other_record.active.bindings:
                if other_binding.tool_id in tool_ids:
                    raise InvalidBindingError(
                        f"tool_id {other_binding.tool_id!r} is already bound in "
                        f"environment {other_env_id!r}"
                    )

    def _check_commit_bindings(
        self,
        state: _State,
        environment_id: str,
        generation_id: str,
        manifest: EnvironmentManifest,
        raw_bindings: Any,
    ) -> tuple[Binding, ...]:
        if isinstance(raw_bindings, (str, bytes)) or not isinstance(
            raw_bindings, Sequence
        ):
            raise InvalidBindingError("bindings must be a sequence of Binding objects")
        seen: set[str] = set()
        result: list[Binding] = []
        expected_interpreter = os.path.abspath(manifest.interpreter_path)
        for item in raw_bindings:
            result.append(
                self._validate_binding_for_generation(
                    item, environment_id, generation_id, expected_interpreter, seen
                )
            )
        self._check_tool_id_collisions(state, environment_id, seen)
        result.sort(key=lambda entry: entry.tool_id)
        return tuple(result)

    # -- state transactions ----------------------------------------------

    def _load_state_locked(self) -> _State:
        state = _read_state_file(self._state_path)
        if state is None:
            raise LifecycleStateError(
                f"lifecycle state file is missing: {self._state_path}"
            )
        return state

    def _write_state_locked(self, state: _State) -> None:
        _write_state_atomic(self._state_path, state)

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[_State]:
        with self._thread_lock, _file_lock(self._lock_path):
            state = self._load_state_locked()
            try:
                yield state
            except BaseException:
                raise
            else:
                self._write_state_locked(state)

    def _read_state(self) -> _State:
        with self._thread_lock, _file_lock(self._lock_path):
            return self._load_state_locked()

    # -- lease helpers ----------------------------------------------------

    def _lease_counts(self, state: _State) -> dict[str, int]:
        counts: dict[str, int] = {}
        for lease in state.leases.values():
            key = _gen_key(lease.environment_id, lease.generation_id)
            counts[key] = counts.get(key, 0) + 1
        return counts

    def _lease_count(
        self, state: _State, environment_id: str, generation_id: str
    ) -> int:
        return sum(
            1
            for lease in state.leases.values()
            if lease.environment_id == environment_id
            and lease.generation_id == generation_id
        )

    def _supersede_generation(
        self,
        state: _State,
        environment_id: str,
        generation_id: str,
        record: _GenerationRecord,
        now: str,
        reason: str,
    ) -> tuple[str, str, str, str] | None:
        if record.status == GENERATION_QUARANTINED:
            return None
        count = self._lease_count(state, environment_id, generation_id)
        new_status = GENERATION_DRAINING if count > 0 else GENERATION_RETIRED
        if record.status == new_status:
            return None
        record.status = new_status
        if new_status == GENERATION_RETIRED:
            record.retired_at = now
        return (environment_id, generation_id, new_status, reason)

    def _push_rollback(
        self,
        current: Sequence[EnvironmentSnapshot],
        snapshot: EnvironmentSnapshot,
        retention: int,
    ) -> list[EnvironmentSnapshot]:
        if retention <= 0:
            return []
        items = [
            item for item in current if item.generation_id != snapshot.generation_id
        ]
        items.insert(0, snapshot)
        return items[:retention]

    def _create_lease_locked(
        self,
        state: _State,
        snapshot: EnvironmentSnapshot,
        tool_id: str | None,
        binding: Binding | None,
    ) -> EnvironmentLease:
        key = _gen_key(snapshot.environment_id, snapshot.generation_id)
        record = state.generations.get(key)
        if record is None:
            raise LifecycleStateError(
                f"active generation record is missing: {snapshot.environment_id}/"
                f"{snapshot.generation_id}"
            )
        if record.status == GENERATION_QUARANTINED:
            raise GenerationQuarantinedError(
                f"generation '{snapshot.generation_id}' is quarantined: "
                f"{record.quarantine_reason or 'state uncertain'}",
                environment_id=snapshot.environment_id,
                generation_id=snapshot.generation_id,
                reason=record.quarantine_reason,
            )
        if record.status != GENERATION_ACTIVE:
            raise AdmissionStoppedError(
                f"generation '{snapshot.generation_id}' is {record.status}; "
                "admission is stopped"
            )
        now = _utc_now()
        lease_id = f"lease-{uuid.uuid4().hex}"
        state.leases[lease_id] = _LeaseRecord(
            lease_id=lease_id,
            environment_id=snapshot.environment_id,
            generation_id=snapshot.generation_id,
            tool_id=tool_id,
            owner_instance=self._instance_id,
            owner_pid=os.getpid(),
            acquired_at=now,
        )
        return EnvironmentLease(self, lease_id, snapshot, binding, now)

    # -- adapter notifications -------------------------------------------

    def _sync_adapter(
        self, revision: Revision | None, previous: Revision | None, reason: str
    ) -> None:
        try:
            self._adapter.apply_revision(revision, previous, reason=reason)
        except Exception as exc:
            revision_id = revision.revision_id if revision is not None else None
            raise LifecycleAdapterError(
                f"binding adapter failed during {reason}: {exc}",
                revision_id=revision_id,
                reason=reason,
            ) from exc

    def _notify_generation_state(self, event: tuple[str, str, str, str]) -> None:
        environment_id, generation_id, status, reason = event
        callback = getattr(self._adapter, "on_generation_state", None)
        if not callable(callback):
            return
        try:
            callback(environment_id, generation_id, status, reason=reason)
        except Exception as exc:
            raise LifecycleAdapterError(
                f"binding adapter state observer failed: {exc}",
                revision_id=None,
                reason=status,
            ) from exc

    def _active_state(
        self, state: _State, environment_id: str
    ) -> tuple[int | None, str | None, _EnvironmentRecord | None]:
        environment_record = state.environments.get(environment_id)
        current_revision = state.active_revision
        current_generation = (
            environment_record.active.generation_id
            if environment_record is not None
            and environment_record.status == ENVIRONMENT_INSTALLED
            and environment_record.active is not None
            else None
        )
        return current_revision, current_generation, environment_record

    def _validate_commit_target(
        self, state: _State, environment_id: str, generation_id: str
    ) -> tuple[_GenerationRecord, EnvironmentManifest]:
        key = _gen_key(environment_id, generation_id)
        record = state.generations.get(key)
        if record is None:
            raise GenerationNotFoundError(
                f"generation '{generation_id}' not found for environment "
                f"'{environment_id}'"
            )
        if record.status != GENERATION_STAGED:
            raise GenerationStateError(
                f"generation '{generation_id}' is {record.status}; only staged "
                "generations can be committed"
            )
        manifest = self._load_generation_manifest(
            environment_id, generation_id, record.manifest_path
        )
        return record, manifest

    def _retire_previous(
        self,
        state: _State,
        environment_id: str,
        old_generation: str | None,
        old_snapshot: EnvironmentSnapshot | None,
        now: str,
        reason: str,
    ) -> tuple[list[tuple[str, str, str, str]], bool]:
        if old_generation is None:
            return [], False
        old_record = state.generations.get(_gen_key(environment_id, old_generation))
        if old_record is None:
            raise LifecycleStateError(
                f"active generation record is missing: {old_generation}"
            )
        if old_record.status == GENERATION_QUARANTINED:
            return [], False
        event = self._supersede_generation(
            state, environment_id, old_generation, old_record, now, reason
        )
        events = [] if event is None else [event]
        return events, old_snapshot is not None

    def _active_snapshots(
        self, state: _State, excluded_environment: str | None = None
    ) -> tuple[EnvironmentSnapshot, ...]:
        return tuple(
            item.active
            for env_id, item in state.environments.items()
            if env_id != excluded_environment
            and item.status == ENVIRONMENT_INSTALLED
            and item.active is not None
        )

    def _record_revision(
        self,
        state: _State,
        *,
        revision_id: int,
        created_at: str,
        kind: str,
        parent_revision: int | None,
        environment_id: str | None,
        generation_id: str | None,
        previous_generation_id: str | None,
        republished_from: int | None,
        environments: tuple[EnvironmentSnapshot, ...],
    ) -> Revision:
        revision = Revision(
            revision_id=revision_id,
            created_at=created_at,
            kind=kind,
            parent_revision=parent_revision,
            environment_id=environment_id,
            generation_id=generation_id,
            previous_generation_id=previous_generation_id,
            republished_from=republished_from,
            environments=environments,
        )
        state.revisions[revision_id] = revision
        state.revision_counter = revision_id
        state.active_revision = revision_id
        return revision

    # -- staging and activation ------------------------------------------

    def stage(self, request: ProvisioningRequest) -> StagedEnvironment:
        """Provision one generation and record it durably as staged.

        The generation directory is created by :class:`EnvironmentProvisioner`
        at its final unique path; a failure removes it and leaves lifecycle
        state untouched.

        Args:
            request: Provisioning request for the new generation.

        Returns:
            The staged environment result.

        Raises:
            InvalidProvisioningRequest: The request is invalid.
            GenerationStateError: The environment/generation already exists.
            ProvisioningError: Staging failed and cleaned up.
        """
        if not isinstance(request, ProvisioningRequest):
            raise InvalidProvisioningRequest("request must be a ProvisioningRequest")
        if request.environment_id is not None and request.generation_id is not None:
            state = self._read_state()
            key = _gen_key(request.environment_id, request.generation_id)
            if key in state.generations:
                raise GenerationStateError(
                    f"generation '{request.generation_id}' already exists for "
                    f"environment '{request.environment_id}'"
                )
        staged = self.provisioner.provision(request)
        event = (
            staged.environment_id,
            staged.generation_id,
            GENERATION_STAGED,
            "staged",
        )
        try:
            with self._transaction() as state:
                key = _gen_key(staged.environment_id, staged.generation_id)
                if key in state.generations:
                    raise GenerationStateError(
                        f"generation '{staged.generation_id}' already exists for "
                        f"environment '{staged.environment_id}'"
                    )
                environment_record = state.environments.get(staged.environment_id)
                if environment_record is None:
                    environment_record = _EnvironmentRecord(
                        status=ENVIRONMENT_STAGED, active=None, rollback=[]
                    )
                    state.environments[staged.environment_id] = environment_record
                state.generations[key] = _GenerationRecord(
                    environment_id=staged.environment_id,
                    generation_id=staged.generation_id,
                    status=GENERATION_STAGED,
                    manifest_path=str(staged.manifest_path),
                    staged_at=_utc_now(),
                )
        except BaseException as exc:
            cleanup_error = _remove_tree(staged.staged_path)
            if cleanup_error is not None and isinstance(exc, Exception):
                raise ProvisioningError(
                    f"{exc} (failed to clean staged directory: {cleanup_error})"
                ) from exc
            raise
        self._notify_generation_state(event)
        return staged

    def upgrade(
        self,
        request: ProvisioningRequest,
        bindings: Sequence[Binding] | Callable[[StagedEnvironment], Sequence[Binding]],
        *,
        expected_generation: str | None,
        expected_revision: int | None = None,
    ) -> Revision:
        """Stage a new generation and activate it transactionally.

        Provisioning happens first; if it fails the active revision is intact.
        If the subsequent commit fails (for example a compare-and-swap
        conflict), the new generation stays staged and protected from GC.

        Args:
            request: Provisioning request; ``environment_id`` is required.
            bindings: Bindings for the new generation, or a callable mapping
                the staged environment to bindings.
            expected_generation: Compare-and-swap active generation expectation.
            expected_revision: Optional compare-and-swap revision expectation.

        Returns:
            The committed revision.
        """
        if not isinstance(request, ProvisioningRequest):
            raise InvalidProvisioningRequest("request must be a ProvisioningRequest")
        if request.environment_id is None:
            raise InvalidProvisioningRequest(
                "upgrade requires ProvisioningRequest.environment_id"
            )
        environment_id = _validated_environment_id(request.environment_id)
        staged = self.stage(request)
        if callable(bindings):
            resolver = cast(Callable[[StagedEnvironment], Sequence[Binding]], bindings)
            resolved: Any = resolver(staged)
        else:
            resolved = cast(Sequence[Binding], bindings)
        if isinstance(resolved, (str, bytes)) or not isinstance(resolved, Sequence):
            raise InvalidBindingError("bindings must be a sequence of Binding objects")
        return self.commit(
            environment_id,
            staged.generation_id,
            resolved,
            expected_generation=expected_generation,
            expected_revision=expected_revision,
        )

    def commit(
        self,
        environment_id: str,
        generation_id: str,
        bindings: Sequence[Binding],
        *,
        expected_generation: str | None,
        expected_revision: int | None = None,
    ) -> Revision:
        """Activate a staged generation and bindings in one CAS transaction.

        The new revision snapshot, active generation and bindings commit
        atomically in the state document.  A superseded generation drains its
        existing leases and stays pinned for rollback according to
        ``rollback_retention``; it is never interrupted.

        Args:
            environment_id: Target environment identifier.
            generation_id: Staged generation to activate.
            bindings: Bindings owned by the new generation snapshot.
            expected_generation: Active generation expected before activation
                (``None`` when the environment is not installed).
            expected_revision: Optional active revision expectation.

        Returns:
            The newly committed revision.

        Raises:
            RevisionConflictError: A compare-and-swap precondition failed.
            GenerationStateError: The generation is not staged or invalid.
            InvalidBindingError: A binding is malformed or collides.
        """
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        if expected_generation is not None:
            expected_generation = _validated_generation_id(
                expected_generation, "expected_generation"
            )
        expected_revision = _optional_positive_int(
            expected_revision, "expected_revision"
        )
        result_revision: Revision | None = None
        previous_revision: Revision | None = None
        events: list[tuple[str, str, str, str]] = []
        with self._transaction() as state:
            record, manifest = self._validate_commit_target(
                state, environment_id, generation_id
            )
            current_revision, current_generation, environment_record = (
                self._active_state(state, environment_id)
            )
            self._check_cas(
                current_generation=current_generation,
                current_revision=current_revision,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
            checked_bindings = self._check_commit_bindings(
                state, environment_id, generation_id, manifest, bindings
            )
            now = _utc_now()
            revision_id = state.revision_counter + 1
            snapshot = self._make_snapshot(
                environment_id,
                generation_id,
                manifest,
                checked_bindings,
                revision_id,
                now,
            )
            if current_revision is not None:
                previous_revision = state.revisions.get(current_revision)
            if environment_record is None:
                environment_record = _EnvironmentRecord(
                    status=ENVIRONMENT_INSTALLED, active=None, rollback=[]
                )
                state.environments[environment_id] = environment_record
            old_snapshot = environment_record.active
            old_generation = (
                old_snapshot.generation_id
                if old_snapshot is not None
                else current_generation
            )
            if old_generation is not None and old_generation != generation_id:
                previous_events, should_pin = self._retire_previous(
                    state,
                    environment_id,
                    old_generation,
                    old_snapshot,
                    now,
                    "commit",
                )
                events.extend(previous_events)
                if should_pin and old_snapshot is not None:
                    environment_record.rollback = self._push_rollback(
                        environment_record.rollback,
                        old_snapshot,
                        self._rollback_retention,
                    )
            environment_record.status = ENVIRONMENT_INSTALLED
            environment_record.active = snapshot
            record.status = GENERATION_ACTIVE
            record.activated_at = now
            record.manifest_path = snapshot.manifest_path
            revision = self._record_revision(
                state,
                revision_id=revision_id,
                created_at=now,
                kind="commit",
                parent_revision=current_revision,
                environment_id=environment_id,
                generation_id=generation_id,
                previous_generation_id=old_generation,
                republished_from=None,
                environments=self._active_snapshots(state),
            )
            result_revision = revision
            events.append((environment_id, generation_id, GENERATION_ACTIVE, "commit"))
        if result_revision is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("commit produced no revision")
        self._sync_adapter(result_revision, previous_revision, ADAPTER_REASON_COMMIT)
        for event in events:
            self._notify_generation_state(event)
        return result_revision

    def _check_cas(
        self,
        *,
        current_generation: str | None,
        current_revision: int | None,
        expected_generation: str | None,
        expected_revision: int | None,
    ) -> None:
        if current_generation != expected_generation:
            raise RevisionConflictError(
                f"active generation is {current_generation!r}, expected "
                f"{expected_generation!r}",
                expected_revision=expected_revision,
                current_revision=current_revision,
                expected_generation=expected_generation,
                current_generation=current_generation,
            )
        if expected_revision is not None and current_revision != expected_revision:
            raise RevisionConflictError(
                f"active revision is {current_revision!r}, expected "
                f"{expected_revision!r}",
                expected_revision=expected_revision,
                current_revision=current_revision,
                expected_generation=expected_generation,
                current_generation=current_generation,
            )

    def rollback(
        self,
        environment_id: str,
        *,
        expected_generation: str | None,
        expected_revision: int | None = None,
        target_generation: str | None = None,
    ) -> Revision:
        """Republish a retained validated snapshot for an environment.

        The current active generation drains active leases; the retained target
        generation becomes active with the bindings captured in its validated
        snapshot.  A new revision records the republish transactionally.

        Args:
            environment_id: Environment to roll back.
            expected_generation: Compare-and-swap active generation expectation.
            expected_revision: Optional compare-and-swap revision expectation.
            target_generation: Optional retained rollback generation to restore;
                defaults to the most recent unquarantined retained snapshot.

        Returns:
            The rolled-back committed revision.
        """
        environment_id = _validated_environment_id(environment_id)
        if expected_generation is not None:
            expected_generation = _validated_generation_id(
                expected_generation, "expected_generation"
            )
        expected_revision = _optional_positive_int(
            expected_revision, "expected_revision"
        )
        if target_generation is not None:
            target_generation = _validated_generation_id(
                target_generation, "target_generation"
            )
        result_revision: Revision | None = None
        previous_revision: Revision | None = None
        events: list[tuple[str, str, str, str]] = []
        with self._transaction() as state:
            environment_record = state.environments.get(environment_id)
            if environment_record is None:
                raise EnvironmentNotFoundError(
                    f"environment '{environment_id}' not found"
                )
            current_revision, current_generation, _ = self._active_state(
                state, environment_id
            )
            self._check_cas(
                current_generation=current_generation,
                current_revision=current_revision,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
            if (
                environment_record.status != ENVIRONMENT_INSTALLED
                or environment_record.active is None
            ):
                raise GenerationStateError(
                    f"environment '{environment_id}' is not installed"
                )
            target = self._select_rollback_target(
                state, environment_id, environment_record, target_generation
            )
            if target.generation_id == current_generation:
                raise GenerationStateError(
                    "rollback target is already the active generation"
                )
            target_record = state.generations.get(
                _gen_key(environment_id, target.generation_id)
            )
            if target_record is None:
                raise GenerationStateError(
                    f"rollback target generation '{target.generation_id}' is missing"
                )
            self._validate_snapshot(target)
            now = _utc_now()
            revision_id = state.revision_counter + 1
            old_snapshot = environment_record.active
            old_generation = old_snapshot.generation_id
            remaining = [
                snapshot
                for snapshot in environment_record.rollback
                if snapshot.generation_id != target.generation_id
            ]
            previous_events, should_pin = self._retire_previous(
                state,
                environment_id,
                old_generation,
                old_snapshot,
                now,
                "rollback",
            )
            events.extend(previous_events)
            if should_pin and old_snapshot is not None:
                remaining = self._push_rollback(
                    remaining, old_snapshot, self._rollback_retention
                )
            environment_record.rollback = remaining
            environment_record.active = target
            target_record.status = GENERATION_ACTIVE
            target_record.activated_at = now
            target_record.manifest_path = target.manifest_path
            if current_revision is not None:
                previous_revision = state.revisions.get(current_revision)
            revision = self._record_revision(
                state,
                revision_id=revision_id,
                created_at=now,
                kind="rollback",
                parent_revision=current_revision,
                environment_id=environment_id,
                generation_id=target.generation_id,
                previous_generation_id=old_generation,
                republished_from=target.validated_revision,
                environments=self._active_snapshots(state),
            )
            result_revision = revision
            events.append(
                (environment_id, target.generation_id, GENERATION_ACTIVE, "rollback")
            )
        if result_revision is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("rollback produced no revision")
        self._sync_adapter(result_revision, previous_revision, ADAPTER_REASON_ROLLBACK)
        for event in events:
            self._notify_generation_state(event)
        return result_revision

    def _select_rollback_target(
        self,
        state: _State,
        environment_id: str,
        environment_record: _EnvironmentRecord,
        target_generation: str | None,
    ) -> EnvironmentSnapshot:
        if not environment_record.rollback:
            raise GenerationStateError(
                f"environment '{environment_id}' has no retained rollback snapshot"
            )
        if target_generation is not None:
            for snapshot in environment_record.rollback:
                if snapshot.generation_id != target_generation:
                    continue
                record = state.generations.get(
                    _gen_key(environment_id, snapshot.generation_id)
                )
                if record is not None and record.status == GENERATION_QUARANTINED:
                    raise GenerationStateError(
                        f"rollback target generation '{target_generation}' is "
                        "quarantined"
                    )
                return snapshot
            raise GenerationStateError(
                f"generation '{target_generation}' is not a retained rollback "
                f"snapshot for environment '{environment_id}'"
            )
        for snapshot in environment_record.rollback:
            record = state.generations.get(
                _gen_key(environment_id, snapshot.generation_id)
            )
            if record is not None and record.status == GENERATION_QUARANTINED:
                continue
            return snapshot
        raise GenerationStateError(
            f"environment '{environment_id}' has no unquarantined retained "
            "rollback snapshot"
        )

    def _uninstall_already(
        self, state: _State, environment_id: str, current_revision: int | None
    ) -> Revision:
        if current_revision is not None:
            existing = state.revisions.get(current_revision)
            if existing is None:
                raise LifecycleStateError(
                    f"active revision {current_revision} is missing"
                )
            return existing
        now = _utc_now()
        revision_id = state.revision_counter + 1
        revision = self._record_revision(
            state,
            revision_id=revision_id,
            created_at=now,
            kind="uninstall",
            parent_revision=None,
            environment_id=environment_id,
            generation_id=None,
            previous_generation_id=None,
            republished_from=None,
            environments=(),
        )
        return revision

    def uninstall(
        self,
        environment_id: str,
        *,
        expected_generation: str | None,
        expected_revision: int | None = None,
    ) -> Revision:
        """Stop admission and remove an environment's active revision bindings.

        New admission is rejected immediately.  Active calls already holding
        leases continue uninterrupted while the old generation drains; its
        directory is collected later once unpinned and lease-free.  Rollback
        pins for the environment are cleared.

        Args:
            environment_id: Environment to uninstall.
            expected_generation: Compare-and-swap active generation expectation.
            expected_revision: Optional compare-and-swap revision expectation.

        Returns:
            The committed uninstall revision (or the current revision when the
            environment is already uninstalled).
        """
        environment_id = _validated_environment_id(environment_id)
        if expected_generation is not None:
            expected_generation = _validated_generation_id(
                expected_generation, "expected_generation"
            )
        expected_revision = _optional_positive_int(
            expected_revision, "expected_revision"
        )
        result_revision: Revision | None = None
        adapter_sync: tuple[Revision, Revision | None, str] | None = None
        events: list[tuple[str, str, str, str]] = []
        with self._transaction() as state:
            current_revision, current_generation, environment_record = (
                self._active_state(state, environment_id)
            )
            if environment_record is None:
                raise EnvironmentNotFoundError(
                    f"environment '{environment_id}' not found"
                )
            self._check_cas(
                current_generation=current_generation,
                current_revision=current_revision,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
            )
            if (
                environment_record.status == ENVIRONMENT_UNINSTALLED
                and environment_record.active is None
            ):
                result_revision = self._uninstall_already(
                    state, environment_id, current_revision
                )
            else:
                now = _utc_now()
                revision_id = state.revision_counter + 1
                old_snapshot = environment_record.active
                old_generation = (
                    old_snapshot.generation_id if old_snapshot is not None else None
                )
                previous_events, _ = self._retire_previous(
                    state,
                    environment_id,
                    old_generation,
                    old_snapshot,
                    now,
                    "uninstall",
                )
                events.extend(previous_events)
                previous_revision = (
                    state.revisions.get(current_revision)
                    if current_revision is not None
                    else None
                )
                environment_record.status = ENVIRONMENT_UNINSTALLED
                environment_record.active = None
                environment_record.rollback = []
                revision = self._record_revision(
                    state,
                    revision_id=revision_id,
                    created_at=now,
                    kind="uninstall",
                    parent_revision=current_revision,
                    environment_id=environment_id,
                    generation_id=None,
                    previous_generation_id=old_generation,
                    republished_from=None,
                    environments=self._active_snapshots(
                        state, excluded_environment=environment_id
                    ),
                )
                result_revision = revision
                adapter_sync = (
                    revision,
                    previous_revision,
                    ADAPTER_REASON_UNINSTALL,
                )
        if result_revision is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("uninstall produced no revision")
        if adapter_sync is not None:
            self._sync_adapter(*adapter_sync)
        for event in events:
            self._notify_generation_state(event)
        return result_revision

    # -- admission leases and draining -----------------------------------

    def acquire_lease(
        self,
        environment_id: str,
        *,
        generation_id: str | None = None,
        tool_id: str | None = None,
    ) -> EnvironmentLease:
        """Atomically resolve the active generation and lease it.

        Args:
            environment_id: Environment to admit a call into.
            generation_id: Optional expected generation; a mismatch (for
                example a new generation activated after a handle was queued)
                raises :class:`GenerationNotActiveError` instead of retargeting.
            tool_id: Optional bound tool identifier to validate and attach.

        Returns:
            A lease pinning the admitted generation snapshot.

        Raises:
            AdmissionStoppedError: The environment is uninstalled/not active.
            GenerationQuarantinedError: The active generation is quarantined.
        """
        environment_id = _validated_environment_id(environment_id)
        if generation_id is not None:
            generation_id = _validated_generation_id(generation_id)
        if tool_id is not None:
            tool_id = _require_text(tool_id, "tool_id")
        lease: EnvironmentLease | None = None
        with self._transaction() as state:
            environment_record = state.environments.get(environment_id)
            if (
                environment_record is None
                or environment_record.status != ENVIRONMENT_INSTALLED
                or environment_record.active is None
            ):
                status = (
                    environment_record.status
                    if environment_record is not None
                    else "unknown"
                )
                raise AdmissionStoppedError(
                    f"environment '{environment_id}' is not admitting calls "
                    f"(status {status})"
                )
            snapshot = environment_record.active
            if generation_id is not None and generation_id != snapshot.generation_id:
                raise GenerationNotActiveError(
                    f"generation '{generation_id}' is not active for environment "
                    f"'{environment_id}'; active generation is "
                    f"'{snapshot.generation_id}'",
                    expected_generation=generation_id,
                    active_generation=snapshot.generation_id,
                )
            binding: Binding | None = None
            if tool_id is not None:
                binding = self._binding_in_snapshot(snapshot, tool_id)
            lease = self._create_lease_locked(state, snapshot, tool_id, binding)
        if lease is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("lease acquisition produced no lease")
        return lease

    @staticmethod
    def _binding_in_snapshot(snapshot: EnvironmentSnapshot, tool_id: str) -> Binding:
        for binding in snapshot.bindings:
            if binding.tool_id == tool_id:
                return binding
        raise BindingNotFoundError(
            f"tool '{tool_id}' is not bound in active generation "
            f"'{snapshot.generation_id}' of environment "
            f"'{snapshot.environment_id}'"
        )

    def _resolve_active_binding(
        self, state: _State, tool_id: str
    ) -> tuple[EnvironmentSnapshot, Binding]:
        found: tuple[EnvironmentSnapshot, Binding] | None = None
        for environment_record in state.environments.values():
            if (
                environment_record.status != ENVIRONMENT_INSTALLED
                or environment_record.active is None
            ):
                continue
            snapshot = environment_record.active
            for binding in snapshot.bindings:
                if binding.tool_id != tool_id:
                    continue
                if found is not None:
                    raise LifecycleStateError(
                        f"tool '{tool_id}' is bound in multiple active environments"
                    )
                found = (snapshot, binding)
        if found is None:
            raise BindingNotFoundError(f"no active binding for tool '{tool_id}'")
        return found

    def admit_tool(
        self,
        tool_id: str,
        *,
        expected_generation: str | None = None,
    ) -> EnvironmentLease:
        """Resolve a durable tool binding and lease its generation atomically.

        Args:
            tool_id: Bound tool identifier.
            expected_generation: Optional generation expectation; a new
                generation cannot retarget a queued handle.

        Returns:
            A lease whose ``binding`` is the resolved immutable snapshot.
        """
        tool_id = _require_text(tool_id, "tool_id")
        if expected_generation is not None:
            expected_generation = _validated_generation_id(
                expected_generation, "expected_generation"
            )
        lease: EnvironmentLease | None = None
        with self._transaction() as state:
            snapshot, binding = self._resolve_active_binding(state, tool_id)
            if (
                expected_generation is not None
                and binding.generation_id != expected_generation
            ):
                raise GenerationNotActiveError(
                    f"tool '{tool_id}' is bound to generation "
                    f"'{binding.generation_id}', not expected generation "
                    f"'{expected_generation}'",
                    expected_generation=expected_generation,
                    active_generation=binding.generation_id,
                )
            lease = self._create_lease_locked(state, snapshot, tool_id, binding)
        if lease is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("tool admission produced no lease")
        return lease

    def _release_lease(self, lease_id: str) -> bool:
        event: tuple[str, str, str, str] | None = None
        released = False
        with self._transaction() as state:
            record = state.leases.pop(lease_id, None)
            if record is None:
                return False
            released = True
            generation = state.generations.get(
                _gen_key(record.environment_id, record.generation_id)
            )
            if generation is None or generation.status != GENERATION_DRAINING:
                return released
            if (
                self._lease_count(state, record.environment_id, record.generation_id)
                == 0
            ):
                generation.status = GENERATION_RETIRED
                generation.retired_at = _utc_now()
                event = (
                    record.environment_id,
                    record.generation_id,
                    GENERATION_RETIRED,
                    "drained",
                )
        if event is not None:
            self._notify_generation_state(event)
        return released

    def drain_status(self, environment_id: str, generation_id: str) -> DrainStatus:
        """Return the lease-aware drain state of one generation."""
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        state = self._read_state()
        record = state.generations.get(_gen_key(environment_id, generation_id))
        if record is None:
            raise GenerationNotFoundError(
                f"generation '{generation_id}' not found for environment "
                f"'{environment_id}'"
            )
        count = self._lease_count(state, environment_id, generation_id)
        drained = count == 0 and record.status in (
            GENERATION_RETIRED,
            GENERATION_QUARANTINED,
        )
        return DrainStatus(
            environment_id=environment_id,
            generation_id=generation_id,
            status=record.status,
            active_leases=count,
            drained=drained,
        )

    def wait_for_drain(
        self,
        environment_id: str,
        generation_id: str,
        *,
        timeout: float | None = None,
        poll_interval: float = 0.05,
    ) -> bool:
        """Wait for a generation's active leases to drain without interrupting.

        Args:
            environment_id: Environment identifier.
            generation_id: Generation to observe.
            timeout: Maximum seconds to wait, or ``None`` to wait indefinitely.
            poll_interval: Poll interval in seconds.

        Returns:
            ``True`` when the generation is drained, ``False`` on timeout.
        """
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise InvalidBindingError("timeout must be a number or None")
            if not math.isfinite(float(timeout)) or timeout < 0:
                raise InvalidBindingError(
                    "timeout must be a finite non-negative number"
                )
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or not math.isfinite(float(poll_interval))
            or poll_interval <= 0
        ):
            raise InvalidBindingError("poll_interval must be a positive finite number")
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            status = self.drain_status(environment_id, generation_id)
            if status.drained:
                return True
            now = time.monotonic()
            if deadline is not None:
                remaining = deadline - now
                if remaining <= 0:
                    return False
                sleep_for = min(float(poll_interval), remaining)
            else:
                sleep_for = float(poll_interval)
            time.sleep(sleep_for)

    # -- quarantine -------------------------------------------------------

    def quarantine(
        self,
        environment_id: str,
        generation_id: str,
        reason: str,
    ) -> GenerationView:
        """Mark a generation uncertain: stop admission and protect from GC."""
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        reason = _require_text(reason, "reason")
        view: GenerationView | None = None
        event: tuple[str, str, str, str] | None = None
        with self._transaction() as state:
            record = state.generations.get(_gen_key(environment_id, generation_id))
            if record is None:
                raise GenerationNotFoundError(
                    f"generation '{generation_id}' not found for environment "
                    f"'{environment_id}'"
                )
            if record.status != GENERATION_QUARANTINED:
                self._set_quarantine(record, reason, _utc_now())
                event = (
                    environment_id,
                    generation_id,
                    GENERATION_QUARANTINED,
                    "quarantined",
                )
            view = GenerationView(
                environment_id=environment_id,
                generation_id=generation_id,
                status=record.status,
                active_leases=self._lease_count(state, environment_id, generation_id),
                manifest_path=record.manifest_path,
                quarantine_reason=record.quarantine_reason,
            )
        if event is not None:
            self._notify_generation_state(event)
        if view is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("quarantine produced no view")
        return view

    def clear_quarantine(
        self, environment_id: str, generation_id: str
    ) -> GenerationView:
        """Revalidate and clear a quarantine after operator acknowledgement."""
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        view: GenerationView | None = None
        event: tuple[str, str, str, str] | None = None
        with self._transaction() as state:
            record = state.generations.get(_gen_key(environment_id, generation_id))
            if record is None:
                raise GenerationNotFoundError(
                    f"generation '{generation_id}' not found for environment "
                    f"'{environment_id}'"
                )
            if record.status != GENERATION_QUARANTINED:
                raise GenerationStateError(
                    f"generation '{generation_id}' is {record.status}, not quarantined"
                )
            environment_record = state.environments.get(environment_id)
            is_active = (
                environment_record is not None
                and environment_record.status == ENVIRONMENT_INSTALLED
                and environment_record.active is not None
                and environment_record.active.generation_id == generation_id
            )
            if is_active:
                snapshot = environment_record.active
                assert snapshot is not None
                self._validate_snapshot(snapshot)
            else:
                self._load_generation_manifest(
                    environment_id, generation_id, record.manifest_path
                )
            now = _utc_now()
            if is_active:
                record.status = GENERATION_ACTIVE
                if record.activated_at is None:
                    record.activated_at = now
            elif self._lease_count(state, environment_id, generation_id) > 0:
                record.status = GENERATION_DRAINING
            else:
                record.status = GENERATION_RETIRED
                record.retired_at = record.retired_at or now
            record.quarantined_at = None
            record.quarantine_reason = None
            event = (
                environment_id,
                generation_id,
                record.status,
                "quarantine_cleared",
            )
            view = GenerationView(
                environment_id=environment_id,
                generation_id=generation_id,
                status=record.status,
                active_leases=self._lease_count(state, environment_id, generation_id),
                manifest_path=record.manifest_path,
                quarantine_reason=None,
            )
        if event is not None:
            self._notify_generation_state(event)
        if view is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("clear_quarantine produced no view")
        return view

    # -- inspection -------------------------------------------------------

    def active_revision(self) -> Revision | None:
        """Return the active committed revision, or ``None`` before any commit."""
        state = self._read_state()
        if state.active_revision is None:
            return None
        revision = state.revisions.get(state.active_revision)
        if revision is None:
            raise LifecycleStateError(
                f"active revision {state.active_revision} is missing"
            )
        return revision

    def get_revision(self, revision_id: int) -> Revision:
        """Return one committed revision by identifier."""
        revision_id = _positive_int(revision_id, "revision_id")
        state = self._read_state()
        revision = state.revisions.get(revision_id)
        if revision is None:
            raise RevisionNotFoundError(f"revision {revision_id} not found")
        return revision

    def list_revisions(self) -> tuple[Revision, ...]:
        """Return all committed revisions in ascending revision order."""
        state = self._read_state()
        return tuple(
            state.revisions[revision_id] for revision_id in sorted(state.revisions)
        )

    def active_bindings(self) -> tuple[Binding, ...]:
        """Return all durable bindings in the active committed revision."""
        revision = self.active_revision()
        return () if revision is None else revision.bindings

    def bindings_for(self, environment_id: str) -> tuple[Binding, ...]:
        """Return the active bindings for one environment (empty if uninstalled)."""
        environment_id = _validated_environment_id(environment_id)
        state = self._read_state()
        record = state.environments.get(environment_id)
        if record is None:
            raise EnvironmentNotFoundError(f"environment '{environment_id}' not found")
        if record.status != ENVIRONMENT_INSTALLED or record.active is None:
            return ()
        return record.active.bindings

    def generation_status(
        self, environment_id: str, generation_id: str
    ) -> GenerationView:
        """Return one generation's lifecycle status and active lease count."""
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        state = self._read_state()
        record = state.generations.get(_gen_key(environment_id, generation_id))
        if record is None:
            raise GenerationNotFoundError(
                f"generation '{generation_id}' not found for environment "
                f"'{environment_id}'"
            )
        return GenerationView(
            environment_id=environment_id,
            generation_id=generation_id,
            status=record.status,
            active_leases=self._lease_count(state, environment_id, generation_id),
            manifest_path=record.manifest_path,
            quarantine_reason=record.quarantine_reason,
        )

    def is_quarantined(self, environment_id: str, generation_id: str) -> bool:
        """Return whether a generation is currently quarantined."""
        environment_id = _validated_environment_id(environment_id)
        generation_id = _validated_generation_id(generation_id)
        state = self._read_state()
        record = state.generations.get(_gen_key(environment_id, generation_id))
        return record is not None and record.status == GENERATION_QUARANTINED

    def list_environments(self) -> tuple[str, ...]:
        """Return all managed environment identifiers in sorted order."""
        state = self._read_state()
        return tuple(sorted(state.environments))

    def environment_status(self, environment_id: str) -> dict[str, Any]:
        """Return a JSON-friendly lifecycle status summary for one environment."""
        environment_id = _validated_environment_id(environment_id)
        state = self._read_state()
        record = state.environments.get(environment_id)
        if record is None:
            raise EnvironmentNotFoundError(f"environment '{environment_id}' not found")
        lease_counts = self._lease_counts(state)
        generations: list[dict[str, Any]] = []
        for key in sorted(state.generations):
            generation = state.generations[key]
            if generation.environment_id != environment_id:
                continue
            generations.append(
                GenerationView(
                    environment_id=environment_id,
                    generation_id=generation.generation_id,
                    status=generation.status,
                    active_leases=lease_counts.get(key, 0),
                    manifest_path=generation.manifest_path,
                    quarantine_reason=generation.quarantine_reason,
                ).to_dict()
            )
        active = record.active
        active_key = (
            _gen_key(environment_id, active.generation_id)
            if active is not None
            else None
        )
        return {
            "environment_id": environment_id,
            "status": record.status,
            "active_revision": state.active_revision,
            "active_generation": active.generation_id if active is not None else None,
            "active_leases": (
                lease_counts.get(active_key, 0) if active_key is not None else 0
            ),
            "active_snapshot": active.to_dict() if active is not None else None,
            "bindings": (
                [binding.to_dict() for binding in active.bindings]
                if active is not None
                else []
            ),
            "rollback_pins": [snapshot.generation_id for snapshot in record.rollback],
            "generations": generations,
        }

    # -- garbage collection ----------------------------------------------

    def _normalize_draining(
        self,
        state: _State,
        lease_counts: dict[str, int],
        now: str,
    ) -> list[tuple[str, str, str, str]]:
        events: list[tuple[str, str, str, str]] = []
        for key in sorted(state.generations):
            record = state.generations[key]
            if record.status == GENERATION_DRAINING and lease_counts.get(key, 0) == 0:
                record.status = GENERATION_RETIRED
                record.retired_at = record.retired_at or now
                events.append(
                    (
                        record.environment_id,
                        record.generation_id,
                        GENERATION_RETIRED,
                        "drained",
                    )
                )
        return events

    def _initial_protection(self, state: _State) -> dict[str, set[str]]:
        protected: dict[str, set[str]] = {}
        for environment_record in state.environments.values():
            if environment_record.active is not None:
                snapshot = environment_record.active
                protected.setdefault(
                    _gen_key(snapshot.environment_id, snapshot.generation_id),
                    set(),
                ).add("active")
            for snapshot in environment_record.rollback:
                protected.setdefault(
                    _gen_key(snapshot.environment_id, snapshot.generation_id),
                    set(),
                ).add("rollback_pin")
        return protected

    def _classify_generations(
        self,
        state: _State,
        lease_counts: dict[str, int],
        protected: dict[str, set[str]],
    ) -> list[str]:
        candidates: list[str] = []
        for key in sorted(state.generations):
            record = state.generations[key]
            reason: str | None = None
            if record.status == GENERATION_STAGED:
                reason = "staged"
            elif record.status == GENERATION_QUARANTINED:
                reason = "quarantined"
            elif record.status == GENERATION_DRAINING:
                reason = "draining"
            elif record.status == GENERATION_ACTIVE:
                reason = "active"
            elif record.status not in (GENERATION_RETIRED,):
                reason = "uncertain"
            if reason is not None:
                protected.setdefault(key, set()).add(reason)
            if lease_counts.get(key, 0) > 0:
                protected.setdefault(key, set()).add("leases")
            if record.status == GENERATION_RETIRED and key not in protected:
                candidates.append(key)
        return candidates

    def _collect_candidates(
        self,
        state: _State,
        candidates: list[str],
        protected: dict[str, set[str]],
        dry_run: bool,
    ) -> tuple[list[GenerationRef], set[str], list[str]]:
        collected_refs: list[GenerationRef] = []
        collected_keys: set[str] = set()
        errors: list[str] = []
        for key in candidates:
            if key in protected:
                continue
            record = state.generations[key]
            ref = GenerationRef(record.environment_id, record.generation_id)
            path = self.store.generation_dir(
                record.environment_id, record.generation_id
            )
            if dry_run:
                collected_refs.append(ref)
                collected_keys.add(key)
                continue
            cleanup_error = _remove_tree(path)
            if cleanup_error is not None:
                errors.append(f"could not remove {path}: {cleanup_error}")
                protected.setdefault(key, set()).add("cleanup_failed")
                continue
            state.generations.pop(key, None)
            collected_refs.append(ref)
            collected_keys.add(key)
            with contextlib.suppress(OSError):
                path.parent.rmdir()
        return collected_refs, collected_keys, errors

    def _cleanup_uninstalled_environments(self, state: _State) -> None:
        for env_id in sorted(state.environments):
            environment_record = state.environments[env_id]
            if (
                environment_record.status != ENVIRONMENT_UNINSTALLED
                or environment_record.active is not None
                or environment_record.rollback
            ):
                continue
            has_generations = any(
                record.environment_id == env_id for record in state.generations.values()
            )
            if has_generations:
                continue
            state.environments.pop(env_id, None)
            with contextlib.suppress(OSError):
                self.store.environment_dir(env_id).rmdir()

    def _build_preserved(
        self,
        state: _State,
        collected_keys: set[str],
        protected: dict[str, set[str]],
    ) -> list[PreservedGeneration]:
        preserved: list[PreservedGeneration] = []
        for key in sorted(state.generations):
            if key in collected_keys:
                continue
            record = state.generations[key]
            reasons = tuple(sorted(protected.get(key, {"uncertain"})))
            preserved.append(
                PreservedGeneration(
                    environment_id=record.environment_id,
                    generation_id=record.generation_id,
                    reasons=reasons,
                )
            )
        return preserved

    def collect_garbage(self, *, dry_run: bool = False) -> GarbageCollectionResult:
        """Collect retired, unpinned, lease-free generations safely.

        Active, staged, draining, quarantined, leased, rollback-pinned and
        unknown on-disk generations are preserved.  Empty uninstalled
        environment records are removed alongside their collected directories.

        Args:
            dry_run: Report candidates and preserved generations without
                deleting directories or mutating state.

        Returns:
            Collection report with collected/preserved generations and errors.
        """
        if not isinstance(dry_run, bool):
            raise InvalidBindingError("dry_run must be a boolean")
        events: list[tuple[str, str, str, str]] = []
        result: GarbageCollectionResult | None = None
        with self._transaction() as state:
            now = _utc_now()
            lease_counts = self._lease_counts(state)
            if not dry_run:
                events = self._normalize_draining(state, lease_counts, now)
            protected = self._initial_protection(state)
            candidates = self._classify_generations(state, lease_counts, protected)
            original_keys = set(state.generations)
            collected_refs, collected_keys, errors = self._collect_candidates(
                state, candidates, protected, dry_run
            )
            if not dry_run:
                self._cleanup_uninstalled_environments(state)
            preserved_unknown = self._scan_unknown_generations(original_keys)
            preserved = self._build_preserved(state, collected_keys, protected)
            preserved.extend(preserved_unknown)
            preserved.sort(key=lambda item: (item.environment_id, item.generation_id))
            result = GarbageCollectionResult(
                collected=tuple(sorted(collected_refs)),
                preserved=tuple(preserved),
                errors=tuple(errors),
                dry_run=dry_run,
            )
        for event in events:
            self._notify_generation_state(event)
        if result is None:  # pragma: no cover - compiler guard
            raise LifecycleStateError("garbage collection produced no result")
        return result

    def _unknown_generation_reasons(self, gen_entry: Path) -> tuple[str, ...]:
        try:
            manifest = load_manifest(gen_entry / "manifest.json")
        except Exception:
            return ("unknown",)
        if manifest.status == GENERATION_STAGED:
            return ("staged_build",)
        return ("unknown",)

    def _scan_unknown_generations(
        self, original_keys: set[str]
    ) -> list[PreservedGeneration]:
        preserved: list[PreservedGeneration] = []
        if not self.store.root.is_dir():
            return preserved
        for env_entry in sorted(self.store.root.iterdir()):
            if not env_entry.is_dir() or env_entry.name.startswith("."):
                continue
            try:
                env_id = validate_environment_id(env_entry.name)
            except InvalidProvisioningRequest:
                continue
            for gen_entry in sorted(env_entry.iterdir()):
                if not gen_entry.is_dir():
                    continue
                try:
                    gen_id = validate_generation_id(gen_entry.name)
                except InvalidProvisioningRequest:
                    continue
                key = _gen_key(env_id, gen_id)
                if key in original_keys:
                    continue
                preserved.append(
                    PreservedGeneration(
                        environment_id=env_id,
                        generation_id=gen_id,
                        reasons=self._unknown_generation_reasons(gen_entry),
                    )
                )
        return preserved

    # -- lifecycle close --------------------------------------------------

    def close(self) -> None:
        """Relinquish recorded state ownership without releasing live leases."""
        with self._thread_lock, _file_lock(self._lock_path):
            if not self._state_path.exists():
                return
            state = _read_state_file(self._state_path)
            if state is None:
                return
            if (
                state.owner is not None
                and state.owner.get("instance") == self._instance_id
            ):
                state.owner = None
                _write_state_atomic(self._state_path, state)

    def __enter__(self) -> EnvironmentLifecycle:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


__all__ = ["EnvironmentLease", "EnvironmentLifecycle", "STATE_SCHEMA_VERSION"]
