"""Core names the admin panel needs, imported from their public paths.

Core is making these public (see ``docs/dev/admin-migration.md``).  Until a
release ships them, the private modules answer, so the panel works against
both.  Drop the fallbacks when the version floor reaches that release.

Assumed public names:

* ``toolregistry.qualified_tool_name``
* ``toolregistry.AsyncRuntime``
* ``toolregistry.integrations.openapi.operation_id``
"""

from __future__ import annotations

try:
    from toolregistry import AsyncRuntime, qualified_tool_name
except ImportError:  # core predates the public names
    from toolregistry._async_runtime import AsyncRuntime
    from toolregistry._names import qualified_tool_name

try:
    from toolregistry.integrations.openapi import operation_id
except ImportError:  # core predates the public name
    from toolregistry.integrations.openapi.integration import (
        _operation_id as operation_id,
    )

try:
    from toolregistry.execution_log import warning_collector
except ImportError:  # core predates the top-level execution_log module
    from toolregistry.admin.execution_log import warning_collector

__all__ = [
    "AsyncRuntime",
    "operation_id",
    "qualified_tool_name",
    "warning_collector",
]
