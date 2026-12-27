"""Managed virtual-environment provisioning for isolated Python packages.

Server side of the environment execution contract (Core #547, V3).  A
provisioning request is resolved to a generation directory at its final unique
path, because virtual-environment scripts embed absolute interpreter paths.
The environment is created without ``pip``, requirements are installed by the
selected resolver, the target interpreter is probed with ``-I`` before the
build can be activated, and the installed distribution inventory plus probe
evidence are recorded in ``manifest.json`` alongside the venv.  Any failure
removes the generation directory so a failed install never survives.

Resolver policy (``vseries/resolver/decision.md``): ``pip --python`` is the
baseline and the default; ``uv pip`` is optional and used only when explicitly
selected.  A selected resolver that is unavailable fails explicitly and never
falls back to another resolver.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_SCHEMA_VERSION = 1
SUPPORTED_RESOLVERS = ("pip", "uv")

_MIN_PIP_VERSION = (23, 1)
_VERSION_TIMEOUT = 15.0
_OUTPUT_TAIL_LINES = 12
_OUTPUT_TAIL_CHARS = 2000

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CANONICAL_NAME = re.compile(r"[-_.]+")
_VERSION_NUMBER = re.compile(r"^(\d+)\.(\d+)")
_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s]+)@")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ProvisioningError(RuntimeError):
    """Base error for staged environment provisioning."""


class InvalidProvisioningRequest(ProvisioningError, ValueError):
    """The provisioning request is malformed or names unusable inputs."""


class ResolverUnavailableError(ProvisioningError):
    """The selected package resolver cannot be used."""


class InstallationError(ProvisioningError):
    """The resolver failed to install the requested requirements."""

    def __init__(
        self,
        message: str,
        *,
        resolver: str = "",
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.resolver = resolver
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class ProbeError(ProvisioningError):
    """The staged environment failed target-interpreter validation."""


# ---------------------------------------------------------------------------
# Identifiers and helpers
# ---------------------------------------------------------------------------


def _validate_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_PATTERN.match(value):
        raise InvalidProvisioningRequest(
            f"{label} must match {_ID_PATTERN.pattern}, got {value!r}"
        )
    return value


def validate_environment_id(value: str) -> str:
    """Return *value* if it is a safe environment identifier."""
    return _validate_identifier(value, "environment_id")


def validate_generation_id(value: str) -> str:
    """Return *value* if it is a safe generation identifier."""
    return _validate_identifier(value, "generation_id")


def new_environment_id() -> str:
    """Return a fresh opaque environment identifier."""
    return f"env-{uuid.uuid4().hex}"


def new_generation_id() -> str:
    """Return a fresh opaque generation identifier."""
    return f"gen-{uuid.uuid4().hex}"


def canonicalize_distribution_name(name: str) -> str:
    """Return the PEP 503 normalized distribution name."""
    return _CANONICAL_NAME.sub("-", name).lower()


def _absolute_path(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _string_tuple(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    items = (value,) if isinstance(value, str) else value
    try:
        collected = tuple(items)
    except TypeError as exc:
        raise InvalidProvisioningRequest(
            f"{label} must be a sequence of strings, got {value!r}"
        ) from exc
    result: list[str] = []
    for item in collected:
        if not isinstance(item, str):
            raise InvalidProvisioningRequest(
                f"{label} entries must be strings, got {item!r}"
            )
        text = item.strip()
        if not text:
            raise InvalidProvisioningRequest(f"{label} entries must not be empty")
        result.append(text)
    return tuple(result)


def _required_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidProvisioningRequest(f"{label} must be a non-empty string")
    return value.strip()


def _optional_string(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _required_string(value, label)


def _positive_seconds(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidProvisioningRequest(
            f"{label} must be a positive number of seconds, got {value!r}"
        )
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise InvalidProvisioningRequest(
            f"{label} must be a positive finite number of seconds, got {value!r}"
        )
    return seconds


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProvisioningRequest:
    """Description of one managed environment generation to stage.

    Attributes:
        requirements: Requirement specifiers or local package paths.  An empty
            sequence stages an empty environment.
        constraints: Constraint files passed to the resolver.
        find_links: Local wheelhouse directories or index URLs; offline
            requests accept only local directories.
        index_url: Primary package index URL (online requests only).
        extra_index_urls: Additional package index URLs.
        offline: Disable index and network access.  The resolver must satisfy
            every requirement from local packages or ``find_links``.
        no_deps: Install requirements without resolving their dependencies.
        resolver: ``"pip"`` (default baseline) or ``"uv"`` (explicit opt-in).
        resolver_path: Explicit resolver executable.  For pip this is a
            ``pip`` executable with ``--python`` support (pip >= 23.1).
        base_python: Interpreter used to create the managed venv.
        environment_id: Stable environment identifier; generated when omitted.
        generation_id: Immutable build identifier; generated when omitted.
        probe_imports: Modules imported in the target interpreter before the
            staged generation is accepted.
        install_timeout: Seconds allowed for the resolver invocation.
        probe_timeout: Seconds allowed for the target probe.
        venv_timeout: Seconds allowed for venv creation.
    """

    requirements: Sequence[str] = ()
    constraints: Sequence[str] = ()
    find_links: Sequence[str] = ()
    index_url: str | None = None
    extra_index_urls: Sequence[str] = ()
    offline: bool = False
    no_deps: bool = False
    resolver: str = "pip"
    resolver_path: str | None = None
    base_python: str = field(default_factory=lambda: os.path.abspath(sys.executable))
    environment_id: str | None = None
    generation_id: str | None = None
    probe_imports: Sequence[str] = ()
    install_timeout: float = 300.0
    probe_timeout: float = 30.0
    venv_timeout: float = 60.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "requirements", _string_tuple(self.requirements, "requirements")
        )
        object.__setattr__(
            self, "constraints", _string_tuple(self.constraints, "constraints")
        )
        object.__setattr__(
            self, "find_links", _string_tuple(self.find_links, "find_links")
        )
        object.__setattr__(
            self,
            "extra_index_urls",
            _string_tuple(self.extra_index_urls, "extra_index_urls"),
        )
        object.__setattr__(
            self, "probe_imports", _string_tuple(self.probe_imports, "probe_imports")
        )
        for requirement in self.requirements:
            if requirement.startswith("-"):
                raise InvalidProvisioningRequest(
                    f"requirements entries must not start with '-': {requirement!r}"
                )
        object.__setattr__(
            self, "index_url", _optional_string(self.index_url, "index_url")
        )
        object.__setattr__(
            self,
            "resolver_path",
            _optional_string(self.resolver_path, "resolver_path"),
        )
        base_python = _required_string(self.base_python, "base_python")
        object.__setattr__(self, "base_python", os.path.abspath(base_python))
        if (
            not isinstance(self.resolver, str)
            or self.resolver not in SUPPORTED_RESOLVERS
        ):
            raise InvalidProvisioningRequest(
                "resolver must be one of "
                f"{', '.join(SUPPORTED_RESOLVERS)}; got {self.resolver!r}"
            )
        if not isinstance(self.offline, bool):
            raise InvalidProvisioningRequest("offline must be a boolean")
        if not isinstance(self.no_deps, bool):
            raise InvalidProvisioningRequest("no_deps must be a boolean")
        if self.environment_id is not None:
            validate_environment_id(self.environment_id)
        if self.generation_id is not None:
            validate_generation_id(self.generation_id)
        object.__setattr__(
            self,
            "install_timeout",
            _positive_seconds(self.install_timeout, "install_timeout"),
        )
        object.__setattr__(
            self,
            "probe_timeout",
            _positive_seconds(self.probe_timeout, "probe_timeout"),
        )
        object.__setattr__(
            self,
            "venv_timeout",
            _positive_seconds(self.venv_timeout, "venv_timeout"),
        )
        _validate_offline_shape(self)


def _validate_offline_shape(request: ProvisioningRequest) -> None:
    if not request.offline:
        return
    if request.index_url is not None:
        raise InvalidProvisioningRequest("offline provisioning cannot use index_url")
    if request.extra_index_urls:
        raise InvalidProvisioningRequest(
            "offline provisioning cannot use extra_index_urls"
        )
    groups = (
        ("requirements", request.requirements),
        ("constraints", request.constraints),
        ("find_links", request.find_links),
    )
    for label, values in groups:
        for value in values:
            if "://" in value:
                raise InvalidProvisioningRequest(
                    f"offline {label} entries must be local paths, got {value!r}"
                )


def _validate_request_paths(request: ProvisioningRequest) -> None:
    base = Path(request.base_python)
    if not base.is_file() or not os.access(base, os.X_OK):
        raise InvalidProvisioningRequest(
            f"base_python is not an executable interpreter: {request.base_python}"
        )
    for link in request.find_links:
        if "://" in link:
            continue
        if not Path(link).is_dir():
            raise InvalidProvisioningRequest(
                f"find_links directory does not exist: {link}"
            )
    for constraint in request.constraints:
        if "://" in constraint:
            continue
        if not Path(constraint).is_file():
            raise InvalidProvisioningRequest(
                f"constraint file does not exist: {constraint}"
            )


# ---------------------------------------------------------------------------
# Layout and manifests
# ---------------------------------------------------------------------------


class EnvironmentStore:
    """Fixed managed-environment layout under a single root directory."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        if not isinstance(root, (str, os.PathLike)):
            raise InvalidProvisioningRequest("store root must be a path")
        raw = os.fspath(root)
        if not isinstance(raw, str) or not raw.strip():
            raise InvalidProvisioningRequest("store root must not be empty")
        self.root = _absolute_path(raw)

    def environment_dir(self, environment_id: str) -> Path:
        """Return the directory holding one environment's generations."""
        return self.root / validate_environment_id(environment_id)

    def generation_dir(self, environment_id: str, generation_id: str) -> Path:
        """Return the final unique staging directory for one generation."""
        return self.environment_dir(environment_id) / validate_generation_id(
            generation_id
        )

    def venv_dir(self, environment_id: str, generation_id: str) -> Path:
        """Return the managed virtual environment path."""
        return self.generation_dir(environment_id, generation_id) / "venv"

    def manifest_path(self, environment_id: str, generation_id: str) -> Path:
        """Return the manifest path for one staged generation."""
        return self.generation_dir(environment_id, generation_id) / "manifest.json"

    def create_generation_dir(self, environment_id: str, generation_id: str) -> Path:
        """Create the final generation directory exclusively."""
        env_dir = self.environment_dir(environment_id)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            env_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProvisioningError(
                f"could not prepare environment directory {env_dir}: {exc}"
            ) from exc
        gen_dir = self.generation_dir(environment_id, generation_id)
        try:
            gen_dir.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise ProvisioningError(
                f"generation '{generation_id}' already exists for environment "
                f"'{environment_id}'"
            ) from exc
        except OSError as exc:
            raise ProvisioningError(
                f"could not create staging directory {gen_dir}: {exc}"
            ) from exc
        return gen_dir


@dataclass(frozen=True)
class InstalledDistribution:
    """One distribution found in the target environment."""

    name: str
    version: str

    def to_dict(self) -> dict[str, str]:
        """Return the JSON form."""
        return {"name": self.name, "version": self.version}


@dataclass(frozen=True)
class ImportProbe:
    """Result of importing one requested module in the target interpreter."""

    module: str
    ok: bool
    version: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON form."""
        return {
            "module": self.module,
            "ok": self.ok,
            "version": self.version,
            "error": self.error,
        }


@dataclass(frozen=True)
class EnvironmentProbe:
    """Target-interpreter validation evidence for a staged generation."""

    ok: bool
    python_version: str
    sys_prefix: str
    executable: str
    imports: tuple[ImportProbe, ...]
    distributions: tuple[InstalledDistribution, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON form."""
        return {
            "ok": self.ok,
            "python_version": self.python_version,
            "sys_prefix": self.sys_prefix,
            "executable": self.executable,
            "imports": [item.to_dict() for item in self.imports],
            "distributions": [item.to_dict() for item in self.distributions],
        }


@dataclass(frozen=True)
class EnvironmentManifest:
    """Immutable record of a staged generation and its resolved inventory."""

    schema_version: int
    environment_id: str
    generation_id: str
    status: str
    created_at: str
    resolver: str
    resolver_version: str
    base_interpreter: str
    venv_path: str
    interpreter_path: str
    python_version: str
    requirements: tuple[str, ...]
    constraints: tuple[str, ...]
    find_links: tuple[str, ...]
    index_url: str | None
    extra_index_urls: tuple[str, ...]
    offline: bool
    no_deps: bool
    probe_imports: tuple[str, ...]
    inventory: tuple[InstalledDistribution, ...]
    probe: EnvironmentProbe

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible manifest representation."""
        return {
            "schema_version": self.schema_version,
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "status": self.status,
            "created_at": self.created_at,
            "resolver": self.resolver,
            "resolver_version": self.resolver_version,
            "base_interpreter": self.base_interpreter,
            "venv_path": self.venv_path,
            "interpreter_path": self.interpreter_path,
            "python_version": self.python_version,
            "request": {
                "requirements": list(self.requirements),
                "constraints": list(self.constraints),
                "find_links": list(self.find_links),
                "index_url": self.index_url,
                "extra_index_urls": list(self.extra_index_urls),
                "offline": self.offline,
                "no_deps": self.no_deps,
                "probe_imports": list(self.probe_imports),
            },
            "inventory": [item.to_dict() for item in self.inventory],
            "probe": self.probe.to_dict(),
        }


@dataclass(frozen=True)
class StagedEnvironment:
    """Result of provisioning one validated, not-yet-activated generation."""

    manifest: EnvironmentManifest
    manifest_path: Path

    @property
    def environment_id(self) -> str:
        """Stable environment identifier."""
        return self.manifest.environment_id

    @property
    def generation_id(self) -> str:
        """Unique generation identifier."""
        return self.manifest.generation_id

    @property
    def venv_path(self) -> Path:
        """Absolute managed virtual environment directory."""
        return Path(self.manifest.venv_path)

    @property
    def interpreter_path(self) -> Path:
        """Absolute target interpreter path (venv symlinks preserved)."""
        return Path(self.manifest.interpreter_path)

    @property
    def python_version(self) -> str:
        """Python version reported by the target interpreter."""
        return self.manifest.python_version

    @property
    def inventory(self) -> tuple[InstalledDistribution, ...]:
        """Installed distributions resolved in the target environment."""
        return self.manifest.inventory

    @property
    def probe(self) -> EnvironmentProbe:
        """Target probe evidence collected before activation."""
        return self.manifest.probe

    @property
    def staged_path(self) -> Path:
        """Final unique generation staging directory."""
        return self.venv_path.parent

    def to_dict(self) -> dict[str, Any]:
        """Return the manifest plus its on-disk path."""
        return {
            **self.manifest.to_dict(),
            "manifest_path": str(self.manifest_path),
        }


def _write_manifest(path: Path, manifest: EnvironmentManifest, directory: Path) -> None:
    text = json.dumps(manifest.to_dict(), indent=2, sort_keys=True, allow_nan=False)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".manifest-", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def load_manifest(path: str | os.PathLike[str]) -> EnvironmentManifest:
    """Load and validate a persisted generation manifest."""
    manifest_path = Path(path)
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProvisioningError(
            f"could not read manifest {manifest_path}: {exc}"
        ) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProvisioningError(
            f"invalid manifest JSON in {manifest_path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ProvisioningError(f"manifest must be a JSON object: {manifest_path}")
    return _manifest_from_dict(data)


def load_staged_environment(manifest_path: str | os.PathLike[str]) -> StagedEnvironment:
    """Load a staged environment result from its manifest path."""
    path = Path(manifest_path)
    return StagedEnvironment(manifest=load_manifest(path), manifest_path=path)


def _manifest_required_string(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ProvisioningError(f"invalid manifest: '{key}' must be a string")
    return value


def _manifest_string_tuple(data: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProvisioningError(f"invalid manifest: '{key}' must be a list of strings")
    return tuple(value)


def _manifest_optional_string(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProvisioningError(f"invalid manifest: '{key}' must be a string or null")
    return value


def _manifest_bool(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ProvisioningError(f"invalid manifest: '{key}' must be a boolean")
    return value


def _distribution_from_dict(value: Any) -> InstalledDistribution:
    if not isinstance(value, dict):
        raise ProvisioningError("invalid manifest: inventory entries must be objects")
    return InstalledDistribution(
        name=_manifest_required_string(value, "name"),
        version=_manifest_required_string(value, "version"),
    )


def _import_probe_from_dict(value: Any) -> ImportProbe:
    if not isinstance(value, dict):
        raise ProvisioningError(
            "invalid manifest: import probe entries must be objects"
        )
    ok = value.get("ok")
    if not isinstance(ok, bool):
        raise ProvisioningError("invalid manifest: import probe 'ok' must be boolean")
    return ImportProbe(
        module=_manifest_required_string(value, "module"),
        ok=ok,
        version=_manifest_optional_string(value, "version"),
        error=_manifest_optional_string(value, "error"),
    )


def _probe_from_dict(value: Any) -> EnvironmentProbe:
    if not isinstance(value, dict):
        raise ProvisioningError("invalid manifest: 'probe' must be an object")
    imports = value.get("imports")
    distributions = value.get("distributions")
    if not isinstance(imports, list):
        raise ProvisioningError("invalid manifest: probe imports must be a list")
    if not isinstance(distributions, list):
        raise ProvisioningError("invalid manifest: probe distributions must be a list")
    return EnvironmentProbe(
        ok=_manifest_bool(value, "ok"),
        python_version=_manifest_required_string(value, "python_version"),
        sys_prefix=_manifest_required_string(value, "sys_prefix"),
        executable=_manifest_required_string(value, "executable"),
        imports=tuple(_import_probe_from_dict(item) for item in imports),
        distributions=tuple(_distribution_from_dict(item) for item in distributions),
    )


def _manifest_from_dict(data: Mapping[str, Any]) -> EnvironmentManifest:
    schema_version = data.get("schema_version")
    if schema_version != MANIFEST_SCHEMA_VERSION:
        raise ProvisioningError(
            f"unsupported manifest schema_version: {schema_version!r}"
        )
    request = data.get("request")
    if not isinstance(request, dict):
        raise ProvisioningError("invalid manifest: 'request' must be an object")
    inventory = data.get("inventory")
    if not isinstance(inventory, list):
        raise ProvisioningError("invalid manifest: 'inventory' must be a list")
    return EnvironmentManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        environment_id=validate_environment_id(
            _manifest_required_string(data, "environment_id")
        ),
        generation_id=validate_generation_id(
            _manifest_required_string(data, "generation_id")
        ),
        status=_manifest_required_string(data, "status"),
        created_at=_manifest_required_string(data, "created_at"),
        resolver=_manifest_required_string(data, "resolver"),
        resolver_version=_manifest_required_string(data, "resolver_version"),
        base_interpreter=_manifest_required_string(data, "base_interpreter"),
        venv_path=_manifest_required_string(data, "venv_path"),
        interpreter_path=_manifest_required_string(data, "interpreter_path"),
        python_version=_manifest_required_string(data, "python_version"),
        requirements=_manifest_string_tuple(request, "requirements"),
        constraints=_manifest_string_tuple(request, "constraints"),
        find_links=_manifest_string_tuple(request, "find_links"),
        index_url=_manifest_optional_string(request, "index_url"),
        extra_index_urls=_manifest_string_tuple(request, "extra_index_urls"),
        offline=_manifest_bool(request, "offline"),
        no_deps=_manifest_bool(request, "no_deps"),
        probe_imports=_manifest_string_tuple(request, "probe_imports"),
        inventory=tuple(_distribution_from_dict(item) for item in inventory),
        probe=_probe_from_dict(data.get("probe")),
    )


# ---------------------------------------------------------------------------
# Resolver selection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ResolverCommand:
    name: str
    version: str
    prefix: tuple[str, ...]


def _explicit_executable(value: str, label: str) -> str:
    if os.sep in value or (os.altsep is not None and os.altsep in value):
        path = os.path.abspath(value)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise ResolverUnavailableError(
                f"{label} resolver is not an executable file: {value}"
            )
        return path
    found = shutil.which(value)
    if found is None:
        raise ResolverUnavailableError(f"{label} resolver '{value}' was not found")
    return found


def _resolver_version(
    prefix: tuple[str, ...], name: str
) -> tuple[str, tuple[int, int]]:
    try:
        completed = subprocess.run(
            [*prefix, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_VERSION_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResolverUnavailableError(
            f"could not run {name} --version: {exc}"
        ) from exc
    output = completed.stdout.strip() or completed.stderr.strip()
    if completed.returncode != 0:
        raise ResolverUnavailableError(
            f"{name} --version exited {completed.returncode}: "
            f"{_redact_url_credentials(_tail(output))}"
        )
    first = output.splitlines()[0] if output else ""
    parts = first.split()
    if len(parts) < 2 or parts[0].lower() != name:
        raise ResolverUnavailableError(
            f"unexpected {name} version output: {first[:200]}"
        )
    version = parts[1]
    match = _VERSION_NUMBER.match(version)
    if match is None:
        raise ResolverUnavailableError(f"could not parse {name} version: {version}")
    return version, (int(match.group(1)), int(match.group(2)))


def _resolve_pip(path: str | None) -> _ResolverCommand:
    if path is not None:
        executable = _explicit_executable(path, "pip")
        version, parsed = _resolver_version((executable,), "pip")
        _require_pip_baseline(parsed, version, executable)
        return _ResolverCommand("pip", version, (executable,))
    errors: list[str] = []
    candidates: list[str] = []
    discovered = shutil.which("pip")
    if discovered is not None:
        candidates.append(discovered)
    module_prefix = (sys.executable, "-m", "pip")
    for executable in candidates:
        prefix = (executable,)
        try:
            version, parsed = _resolver_version(prefix, "pip")
        except ResolverUnavailableError as exc:
            errors.append(str(exc))
            continue
        if parsed < _MIN_PIP_VERSION:
            errors.append(f"pip {version} at {executable} is too old")
            continue
        return _ResolverCommand("pip", version, prefix)
    try:
        version, parsed = _resolver_version(module_prefix, "pip")
    except ResolverUnavailableError as exc:
        errors.append(str(exc))
    else:
        if parsed >= _MIN_PIP_VERSION:
            return _ResolverCommand("pip", version, module_prefix)
        errors.append(f"pip {version} at {sys.executable} -m pip is too old")
    raise ResolverUnavailableError(
        "pip resolver is unavailable (needs pip>=23.1 with --python support): "
        + "; ".join(errors)
    )


def _require_pip_baseline(parsed: tuple[int, int], version: str, source: str) -> None:
    if parsed < _MIN_PIP_VERSION:
        raise ResolverUnavailableError(
            f"pip {version} at {source} is too old; pip>=23.1 is required for --python"
        )


def _resolve_uv(path: str | None) -> _ResolverCommand:
    if path is not None:
        executable = _explicit_executable(path, "uv")
    else:
        executable = shutil.which("uv")
        if executable is None:
            raise ResolverUnavailableError(
                "uv resolver was selected explicitly but no 'uv' executable was found; "
                "install uv or select resolver='pip'"
            )
    version, _parsed = _resolver_version((executable,), "uv")
    return _ResolverCommand("uv", version, (executable,))


def _resolve_resolver(request: ProvisioningRequest) -> _ResolverCommand:
    if request.resolver == "uv":
        return _resolve_uv(request.resolver_path)
    return _resolve_pip(request.resolver_path)


# ---------------------------------------------------------------------------
# Commands and probe
# ---------------------------------------------------------------------------


def _venv_interpreter(venv_path: Path) -> Path:
    relative = (
        Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
    )
    return _absolute_path(venv_path / relative)


def _run_process(
    command: Sequence[str],
    *,
    timeout: float,
    label: str,
    error_cls: type[ProvisioningError],
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise error_cls(f"{label} timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise error_cls(f"could not start {label}: {exc}") from exc


def _tail(text: str) -> str:
    lines = [line.rstrip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-_OUTPUT_TAIL_LINES:])[-_OUTPUT_TAIL_CHARS:]


def _redact_url_credentials(text: str) -> str:
    return _URL_USERINFO.sub(r"\1***@", text)


def _output_tail(stderr: str, stdout: str) -> str:
    for text in (stderr, stdout):
        detail = _tail(text)
        if detail:
            return _redact_url_credentials(detail)
    return "(no output)"


def _create_venv(request: ProvisioningRequest, venv_path: Path) -> Path:
    command = [
        request.base_python,
        "-I",
        "-m",
        "venv",
        "--without-pip",
        str(venv_path),
    ]
    completed = _run_process(
        command,
        timeout=request.venv_timeout,
        label="venv creation",
        error_cls=ProvisioningError,
    )
    if completed.returncode != 0:
        detail = _output_tail(completed.stderr, completed.stdout)
        raise ProvisioningError(
            f"venv creation failed (exit {completed.returncode}): {detail}"
        )
    interpreter = _venv_interpreter(venv_path)
    if not interpreter.is_file():
        raise ProvisioningError(f"venv did not provide an interpreter at {interpreter}")
    return interpreter


def _build_install_command(
    request: ProvisioningRequest,
    resolution: _ResolverCommand,
    interpreter: Path,
) -> list[str]:
    if resolution.name == "pip":
        command = [
            *resolution.prefix,
            "--isolated",
            "--no-input",
            "--disable-pip-version-check",
            "--python",
            str(interpreter),
            "install",
        ]
    else:
        command = [
            *resolution.prefix,
            "pip",
            "install",
            "--python",
            str(interpreter),
            "--no-progress",
        ]
        if request.offline:
            command.append("--offline")
    if request.offline:
        command.append("--no-index")
    else:
        if request.index_url is not None:
            command.extend(["--index-url", request.index_url])
        for url in request.extra_index_urls:
            command.extend(["--extra-index-url", url])
    for link in request.find_links:
        command.extend(["--find-links", link])
    constraint_flag = "--constraints" if resolution.name == "uv" else "--constraint"
    for constraint in request.constraints:
        command.extend([constraint_flag, constraint])
    if request.no_deps:
        command.append("--no-deps")
    command.extend(request.requirements)
    return command


def _install_environment_vars(
    request: ProvisioningRequest, resolution: _ResolverCommand
) -> dict[str, str]:
    env = os.environ.copy()
    if resolution.name == "uv":
        env["UV_NO_PROGRESS"] = "1"
        env["UV_PYTHON_DOWNLOADS"] = "never"
        if request.offline:
            env["UV_OFFLINE"] = "1"
    else:
        for name in [key for key in env if key.startswith("PIP_")]:
            env.pop(name, None)
    return env


def _install_requirements(
    request: ProvisioningRequest,
    resolution: _ResolverCommand,
    interpreter: Path,
    venv_path: Path,
) -> None:
    command = _build_install_command(request, resolution, interpreter)
    env = _install_environment_vars(request, resolution)
    completed = _run_process(
        command,
        timeout=request.install_timeout,
        label=f"{resolution.name} install",
        error_cls=InstallationError,
        env=env,
    )
    if completed.returncode != 0:
        detail = _output_tail(completed.stderr, completed.stdout)
        raise InstallationError(
            f"{resolution.name} could not install requirements into {venv_path} "
            f"(exit {completed.returncode}): {detail}",
            resolver=resolution.name,
            returncode=completed.returncode,
            stdout=_redact_url_credentials(completed.stdout),
            stderr=_redact_url_credentials(completed.stderr),
        )


def _probe_bootstrap_path() -> Path:
    return Path(__file__).with_name("_probe_bootstrap.py").resolve()


def _probe_environment(
    request: ProvisioningRequest, venv_path: Path, interpreter: Path
) -> EnvironmentProbe:
    bootstrap = _probe_bootstrap_path()
    if not bootstrap.is_file():
        raise ProbeError(f"probe bootstrap is missing: {bootstrap}")
    payload = json.dumps({"imports": list(request.probe_imports)}, allow_nan=False)
    try:
        completed = subprocess.run(
            [str(interpreter), "-I", str(bootstrap)],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=request.probe_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(
            f"target probe timed out after {request.probe_timeout:g}s"
        ) from exc
    except OSError as exc:
        raise ProbeError(f"could not start target probe: {exc}") from exc
    raw = completed.stdout.strip()
    try:
        data = json.loads(raw) if raw else None
    except json.JSONDecodeError as exc:
        detail = _output_tail(completed.stderr, completed.stdout)
        raise ProbeError(
            f"target probe returned invalid JSON (exit {completed.returncode}): {detail}"
        ) from exc
    if not isinstance(data, dict):
        detail = _output_tail(completed.stderr, completed.stdout)
        raise ProbeError(
            f"target probe returned no result (exit {completed.returncode}): {detail}"
        )
    return _validate_probe(data, completed, venv_path, interpreter, request)


def _probe_failure_message(
    data: Mapping[str, Any], completed: subprocess.CompletedProcess[str]
) -> str:
    error = data.get("error")
    pieces: list[str] = []
    if isinstance(error, str) and error:
        pieces.append(error)
    imports = data.get("imports")
    if isinstance(imports, list):
        for item in imports:
            if isinstance(item, dict) and item.get("ok") is False:
                name = item.get("module", "<unknown>")
                reason = item.get("error") or "import failed"
                pieces.append(f"import {name!r} failed: {reason}")
    detail = _output_tail(completed.stderr, completed.stdout)
    if detail != "(no output)":
        pieces.append(detail)
    if not pieces:
        pieces.append(f"probe exited {completed.returncode}")
    return "; ".join(pieces)


def _parse_import_probes(value: Any) -> tuple[ImportProbe, ...]:
    if not isinstance(value, list):
        raise ProbeError("target probe returned invalid imports field")
    result: list[ImportProbe] = []
    for item in value:
        if not isinstance(item, dict):
            raise ProbeError("target probe returned malformed import entry")
        module = item.get("module")
        ok = item.get("ok")
        version = item.get("version")
        error = item.get("error")
        if not isinstance(module, str) or not isinstance(ok, bool):
            raise ProbeError("target probe returned malformed import entry")
        if version is not None and not isinstance(version, str):
            raise ProbeError("target probe returned malformed import version")
        if error is not None and not isinstance(error, str):
            raise ProbeError("target probe returned malformed import error")
        result.append(ImportProbe(module=module, ok=ok, version=version, error=error))
    return tuple(result)


def _parse_distributions(value: Any) -> tuple[InstalledDistribution, ...]:
    if not isinstance(value, list):
        raise ProbeError("target probe returned invalid distributions field")
    found: dict[str, str] = {}
    for item in value:
        if not isinstance(item, dict):
            raise ProbeError("target probe returned malformed distribution entry")
        name = item.get("name")
        version = item.get("version")
        if not isinstance(name, str) or not name or not isinstance(version, str):
            raise ProbeError("target probe returned malformed distribution entry")
        found[canonicalize_distribution_name(name)] = version
    return tuple(
        InstalledDistribution(name=name, version=found[name]) for name in sorted(found)
    )


def _require_probe_string(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ProbeError(f"target probe is missing '{key}'")
    return value


def _validate_probe(
    data: Mapping[str, Any],
    completed: subprocess.CompletedProcess[str],
    venv_path: Path,
    interpreter: Path,
    request: ProvisioningRequest,
) -> EnvironmentProbe:
    if data.get("ok") is not True or completed.returncode != 0:
        raise ProbeError(
            "target probe rejected staged environment: "
            + _probe_failure_message(data, completed)
        )
    python_version = _require_probe_string(data, "python_version")
    sys_prefix = _require_probe_string(data, "sys_prefix")
    executable = _require_probe_string(data, "executable")
    if os.path.realpath(sys_prefix) != os.path.realpath(venv_path):
        raise ProbeError(
            "target probe ran outside the staged environment: "
            f"sys.prefix={sys_prefix!r}, expected {venv_path}"
        )
    if os.path.abspath(executable) != os.path.abspath(interpreter):
        raise ProbeError(
            "target probe used a different interpreter: "
            f"sys.executable={executable!r}, expected {interpreter}"
        )
    imports = _parse_import_probes(data.get("imports"))
    failed = [
        f"{item.module}: {item.error or 'import failed'}"
        for item in imports
        if not item.ok
    ]
    if failed:
        raise ProbeError("target probe failed imports: " + "; ".join(failed))
    imported = {item.module for item in imports if item.ok}
    missing = [name for name in request.probe_imports if name not in imported]
    if missing:
        raise ProbeError("target probe did not run imports: " + ", ".join(missing))
    distributions = _parse_distributions(data.get("distributions"))
    return EnvironmentProbe(
        ok=True,
        python_version=python_version,
        sys_prefix=sys_prefix,
        executable=executable,
        imports=imports,
        distributions=distributions,
    )


# ---------------------------------------------------------------------------
# Provisioning lifecycle
# ---------------------------------------------------------------------------


def _build_manifest(
    request: ProvisioningRequest,
    environment_id: str,
    generation_id: str,
    resolution: _ResolverCommand,
    venv_path: Path,
    interpreter: Path,
    probe: EnvironmentProbe,
) -> EnvironmentManifest:
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return EnvironmentManifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        environment_id=environment_id,
        generation_id=generation_id,
        status="staged",
        created_at=created_at,
        resolver=resolution.name,
        resolver_version=resolution.version,
        base_interpreter=request.base_python,
        venv_path=str(venv_path),
        interpreter_path=str(interpreter),
        python_version=probe.python_version,
        requirements=tuple(request.requirements),
        constraints=tuple(request.constraints),
        find_links=tuple(request.find_links),
        index_url=request.index_url,
        extra_index_urls=tuple(request.extra_index_urls),
        offline=request.offline,
        no_deps=request.no_deps,
        probe_imports=tuple(request.probe_imports),
        inventory=probe.distributions,
        probe=probe,
    )


def _remove_tree(path: Path) -> str | None:
    if not path.exists() and not path.is_symlink():
        return None
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return str(exc)
    return None


class EnvironmentProvisioner:
    """Stage managed virtual environments under an :class:`EnvironmentStore`."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.store = EnvironmentStore(root)

    def provision(self, request: ProvisioningRequest) -> StagedEnvironment:
        """Stage one generation at its final path and validate it in target.

        The generation directory is created exclusively; an existing
        directory is never reused.  Any failure after staging begins removes
        the generation directory.  Successful staging records the manifest
        with status ``"staged"``; activation is a separate transaction owned
        by the caller.

        Args:
            request: Provisioning description.

        Returns:
            The staged generation with its manifest and probe evidence.

        Raises:
            InvalidProvisioningRequest: The request is malformed or its local
                inputs do not exist.
            ResolverUnavailableError: The selected resolver is missing or
                lacks ``--python`` support.
            InstallationError: The resolver rejected the requirements.
            ProbeError: The target interpreter failed validation.
            ProvisioningError: Staging I/O or cleanup failed.
        """
        if not isinstance(request, ProvisioningRequest):
            raise InvalidProvisioningRequest("request must be a ProvisioningRequest")
        _validate_request_paths(request)
        environment_id = request.environment_id or new_environment_id()
        generation_id = request.generation_id or new_generation_id()
        resolution = _resolve_resolver(request)
        generation_dir = self.store.create_generation_dir(environment_id, generation_id)
        venv_path = self.store.venv_dir(environment_id, generation_id)
        try:
            interpreter = _create_venv(request, venv_path)
            if request.requirements:
                _install_requirements(request, resolution, interpreter, venv_path)
            probe = _probe_environment(request, venv_path, interpreter)
            manifest = _build_manifest(
                request,
                environment_id,
                generation_id,
                resolution,
                venv_path,
                interpreter,
                probe,
            )
            manifest_path = self.store.manifest_path(environment_id, generation_id)
            _write_manifest(manifest_path, manifest, generation_dir)
            return StagedEnvironment(manifest=manifest, manifest_path=manifest_path)
        except BaseException as exc:
            cleanup_error = _remove_tree(generation_dir)
            if cleanup_error is not None and isinstance(exc, Exception):
                raise ProvisioningError(
                    f"{exc} (failed to clean staging directory: {cleanup_error})"
                ) from exc
            raise
