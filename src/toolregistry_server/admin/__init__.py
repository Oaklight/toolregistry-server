"""Admin panel service for toolregistry-server.

Copied from ``toolregistry.admin``; the execution log stays in core.

This module provides administrative functionality for the ToolRegistry,
including execution logging, monitoring capabilities, and an HTTP admin panel.
"""

from toolregistry.admin.execution_log import (
    ExecutionLog,
    ExecutionLogEntry,
    ExecutionStatus,
    warning_collector,
)

from .auth import SessionCookie, TokenAuth
from .extensions import (
    ADMIN_EXTENSION_API,
    AdminContext,
    AdminExtension,
    AdminExtensionError,
    MountedExtension,
)
from .metrics import RequestMetrics
from .server import AdminInfo, AdminServer
from .source_hook import (
    SourceChange,
    SourcePersistenceError,
    SourcePersistenceHook,
)

__all__ = [
    "ADMIN_EXTENSION_API",
    "AdminContext",
    "AdminExtension",
    "AdminExtensionError",
    "AdminInfo",
    "AdminServer",
    "ExecutionLog",
    "ExecutionLogEntry",
    "ExecutionStatus",
    "MountedExtension",
    "RequestMetrics",
    "SessionCookie",
    "SourceChange",
    "SourcePersistenceError",
    "SourcePersistenceHook",
    "TokenAuth",
    "warning_collector",
]
