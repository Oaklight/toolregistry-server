"""Lazy access to the public Core environment integration API.

Server environment integration targets the public ``toolregistry.environment``
facade (see ``vseries/v8-interface.md``).  Imports stay lazy and
feature-detected so the base server remains usable with a released Core that
predates these symbols; the admin panel reports honest unbound diagnostics
instead of failing to import.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

#: Capabilities the Server worker boundary requires for discovery.
DISCOVERY_CAPABILITIES: tuple[str, ...] = ("call", "discover")

#: Public symbols the Server integration requires from Core V8.
_REQUIRED_PUBLIC_SYMBOLS = (
    "EnvironmentWorker",
    "EnvironmentTarget",
    "discover",
    "select_tools",
    "build_discovery_payload",
    "parse_discovery_payload",
    "compute_source_id",
    "compute_tool_id",
    "register_discovered_tools",
    "environment_binding_for_tool",
    "unregister_environment_tools",
    "remove_environment_group",
)


def core_environment_available() -> bool:
    """Return whether the installed Core exposes the V8 environment facade."""
    try:
        import toolregistry.environment as environment
    except ImportError:
        return False
    return all(hasattr(environment, name) for name in _REQUIRED_PUBLIC_SYMBOLS)


def require_core_environment() -> Any:
    """Import and return the public ``toolregistry.environment`` module.

    Raises:
        RuntimeError: When the installed Core predates the V8 public facade.
    """
    try:
        import toolregistry.environment as environment
    except ImportError as exc:  # pragma: no cover - depends on core floor
        raise RuntimeError(
            "the installed toolregistry does not provide the public "
            "toolregistry.environment API required for managed environments"
        ) from exc
    missing = [
        name for name in _REQUIRED_PUBLIC_SYMBOLS if not hasattr(environment, name)
    ]
    if missing:
        raise RuntimeError(
            "the installed toolregistry lacks required public environment "
            f"symbols: {', '.join(missing)}"
        )
    return environment


def open_environment_worker(
    interpreter: str,
    *,
    generation_id: str,
    expected_prefix: str | None = None,
    expected_python_version: str | None = None,
    required_capabilities: Sequence[str] = DISCOVERY_CAPABILITIES,
    handshake_timeout: float = 10.0,
    cancel_grace: float = 1.0,
    shutdown_grace: float = 1.0,
) -> Any:
    """Create the public host-side ``EnvironmentWorker`` for *interpreter*.

    The interpreter path must be absolute and keeps its venv symlink path.
    """
    environment = require_core_environment()
    return environment.EnvironmentWorker(
        interpreter,
        generation_id=generation_id,
        expected_prefix=expected_prefix,
        expected_python_version=expected_python_version,
        required_capabilities=tuple(required_capabilities),
        handshake_timeout=handshake_timeout,
        cancel_grace=cancel_grace,
        shutdown_grace=shutdown_grace,
    )


def close_environment_worker(worker: Any) -> None:
    """Close *worker*, preferring its ``close()`` method when present."""
    close = getattr(worker, "close", None)
    if callable(close):
        close(wait=True)
        return
    exit_fn = getattr(worker, "__exit__", None)
    if callable(exit_fn):
        exit_fn(None, None, None)


def worker_diagnostics(worker: Any) -> dict[str, Any]:
    """Return bounded worker-loss diagnostics when the worker exposes them."""
    info: dict[str, Any] = {}
    for name in ("lost_detail", "stderr_tail", "stdout_tail"):
        try:
            value = getattr(worker, name, None)
        except Exception:  # pragma: no cover - defensive
            continue
        if value:
            info[name] = str(value)
    diagnostics = getattr(worker, "diagnostics", None)
    if callable(diagnostics):
        try:
            text = diagnostics()
        except Exception:  # pragma: no cover - defensive
            text = ""
        if text:
            info["diagnostics"] = str(text)
    return info


def environment_binding_for_tool(tool: Any) -> Any | None:
    """Return Core's public immutable binding for *tool*, or ``None``."""
    try:
        from toolregistry.environment import environment_binding_for_tool as helper
    except ImportError:
        return None
    try:
        return helper(tool)
    except Exception:  # pragma: no cover - defensive against odd tool objects
        return None


def normalize_tool_name(name: str) -> str:
    """Normalize a tool name using Core's public naming rules."""
    try:
        from toolregistry.tools.names import normalize_tool_name as helper
    except ImportError:  # pragma: no cover - older core layout
        from toolregistry.utils import normalize_tool_name as helper
    return helper(name)


def registration_api() -> Any:
    """Return the public environment module for registration calls."""
    return require_core_environment()


__all__ = [
    "DISCOVERY_CAPABILITIES",
    "close_environment_worker",
    "core_environment_available",
    "environment_binding_for_tool",
    "normalize_tool_name",
    "open_environment_worker",
    "registration_api",
    "require_core_environment",
    "worker_diagnostics",
]
