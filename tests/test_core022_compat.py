"""Core compatibility surfaces used by the server.

Core 0.22 moved its implementation modules into ``tools``, ``executor`` and
``transport``.  The old top-level modules still import as deprecated aliases
for one release, so a green suite alone does not prove that the server or its
tests exercise the new paths.  These checks pin the canonical homes.
"""

from __future__ import annotations

import re
from pathlib import Path

import toolregistry
import toolregistry.utils
from toolregistry.config import ToolConfig
from toolregistry.executor.execution_log import ExecutionLog
from toolregistry.executor.result_store import ResultScope, ResultStore
from toolregistry.executor.serialisation import (
    ToolResultJSONEncoder,
    encode_tool_result,
)
from toolregistry.tools.names import qualified_tool_name
from toolregistry.tools.tool import Tool, ToolMetadata, ToolTag
from toolregistry.transport.http import HttpClientConfig, OpenAPIPathError
from toolregistry.transport.netpolicy import (
    UnsafeAddressError,
    validate_outbound_url,
)


def test_canonical_core_modules_are_importable() -> None:
    """Every canonical 0.22 module used by the server imports cleanly."""
    modules = [
        "toolregistry.tools.names",
        "toolregistry.tools.tool",
        "toolregistry.tools.parameter_models",
        "toolregistry.tools.schema_diff",
        "toolregistry.executor.execution_log",
        "toolregistry.executor.result_store",
        "toolregistry.executor.serialisation",
        "toolregistry.transport.http",
        "toolregistry.transport.netpolicy",
    ]
    for name in modules:
        __import__(name)


def test_public_core_exports_match_canonical_modules() -> None:
    """The top-level and compatibility exports point at the same objects."""
    assert toolregistry.Tool is Tool
    assert toolregistry.ToolMetadata is ToolMetadata
    assert toolregistry.ToolTag is ToolTag
    assert toolregistry.qualified_tool_name is qualified_tool_name
    assert toolregistry.ExecutionLog is ExecutionLog
    assert toolregistry.utils.HttpClientConfig is HttpClientConfig
    assert toolregistry.utils.ToolResultJSONEncoder is ToolResultJSONEncoder
    assert toolregistry.utils.encode_tool_result is encode_tool_result
    assert toolregistry.utils.OpenAPIPathError is OpenAPIPathError
    assert toolregistry.llm.truncation.ResultStore is ResultStore
    assert toolregistry.llm.truncation.ResultScope is ResultScope
    assert callable(validate_outbound_url)
    assert issubclass(UnsafeAddressError, Exception)


def test_tool_config_has_route_parameter_overrides() -> None:
    """The server relies on ``ToolConfig.tool_parameters`` from core 0.22."""
    assert "tool_parameters" in ToolConfig.__dataclass_fields__
    assert ToolConfig().tool_parameters == {}


def test_server_declares_core_023_floor() -> None:
    """The declared dependency floor matches the Core APIs the server uses."""
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    match = re.search(
        r'^dependencies\s*=\s*\["toolregistry>=([^"]+)"\]',
        pyproject.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert match is not None, "toolregistry dependency declaration not found"
    assert match.group(1) == "0.23.0,<1.0.0"

    from toolregistry import ExecutionContext
    from toolregistry.api import ExecutionEngine

    assert callable(ExecutionContext.report_result)
    assert callable(ExecutionContext._add_progress_listener)
    assert ExecutionEngine is not None
