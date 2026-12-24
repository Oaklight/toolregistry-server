"""Controlled imports for flat vendored modules with sibling dependencies.

Zerodep's flat modules discover siblings through top-level imports.  Importing
one through a package can otherwise load a second copy of a shared dependency.
This loader temporarily aligns those import names with the package modules and
restores the interpreter's module registry immediately afterwards.  Imported
classes therefore retain one identity across OpenAPI and MCP frontends.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from typing import cast


def import_vendored_module(name: str, siblings: tuple[str, ...] = ()) -> ModuleType:
    """Import ``toolregistry_server._vendor.<name>`` with shared siblings.

    The complete import, including explicitly requested siblings, is isolated:
    flat zerodep modules add their directories to ``sys.path`` and top-level
    sibling names to ``sys.modules``.  Both are restored afterwards so vendored
    ``jwt``/``jsonschema`` cannot shadow the reference packages used by tests or
    embedders.  Package-qualified modules and their class identities remain.

    Args:
        name: Vendored module basename.
        siblings: Flat dependency basenames that must share package identity.

    Returns:
        The imported package module.

    Raises:
        ImportError: If the module or one of its siblings cannot be imported.
    """
    package = "toolregistry_server._vendor"
    saved_path = sys.path[:]
    before_modules = set(sys.modules)
    missing = object()
    saved = {sibling: sys.modules.get(sibling, missing) for sibling in siblings}
    try:
        modules = {
            sibling: importlib.import_module(f"{package}.{sibling}")
            for sibling in siblings
        }
        sys.modules.update(modules)
        return importlib.import_module(f"{package}.{name}")
    finally:
        sys.path[:] = saved_path
        for loaded_name in set(sys.modules) - before_modules:
            if loaded_name == f"{package}.{name}" or loaded_name.startswith(
                f"{package}."
            ):
                continue
            sys.modules.pop(loaded_name, None)
        for sibling, previous in saved.items():
            if previous is missing:
                sys.modules.pop(sibling, None)
            else:
                sys.modules[sibling] = cast(ModuleType, previous)


__all__ = ["import_vendored_module"]
