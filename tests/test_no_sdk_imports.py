"""The server imports and builds its CLIs without the official MCP SDK.

The official ``mcp`` package is an optional interoperability dependency.  Each
check runs in a fresh interpreter with ``sys.modules["mcp"] = None``, which
makes every ``import mcp`` (and ``import mcp.x``) raise ``ImportError`` even
when the package is installed.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"

#: Modules that still import the SDK on purpose.  ``gateway.shim`` builds its
#: stdio proxy on the SDK until it is rewritten on the native transport, and
#: ``_compat`` exists only for it.
#: TODO(mcp-sdk-removal): empty this set when the shim rewrite lands.
_SDK_BACKED_MODULES = {
    "toolregistry_server.gateway.shim",
    "toolregistry_server.adapters.mcp._compat",
}

_PRELUDE = f"""
import sys
sys.modules["mcp"] = None
sys.path.insert(0, {str(_SRC)!r})
"""


def _run(body: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", _PRELUDE + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_block_really_blocks_the_sdk():
    result = _run(
        """
        try:
            import mcp
        except ImportError:
            print("blocked")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "blocked"


def test_every_module_imports_without_the_sdk():
    result = _run(
        f"""
        import importlib
        import pkgutil

        import toolregistry_server

        skip = {sorted(_SDK_BACKED_MODULES)!r}
        failures = []
        for info in pkgutil.walk_packages(
            toolregistry_server.__path__, "toolregistry_server."
        ):
            if info.name in skip:
                continue
            try:
                importlib.import_module(info.name)
            except Exception as exc:  # report every failure at once
                failures.append(f"{{info.name}}: {{type(exc).__name__}}: {{exc}}")
        assert not failures, "\\n".join(failures)
        leaked = [
            name
            for name, module in sys.modules.items()
            if (name == "mcp" or name.startswith("mcp.")) and module is not None
        ]
        assert not leaked, leaked
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


def test_adapters_import_and_construct_without_the_sdk():
    result = _run(
        """
        from toolregistry import ToolRegistry

        from toolregistry_server import RouteTable
        from toolregistry_server.adapters.mcp import (
            MCPAdapter,
            route_table_to_mcp_server,
            run_sse,
            run_stdio,
            run_streamable_http,
        )
        from toolregistry_server.adapters.openapi import OpenAPIAdapter
        from toolregistry_server.gateway import GatewayAdapter

        registry = ToolRegistry()

        @registry.register
        def add(a: int, b: int) -> int:
            \"\"\"Add two integers.\"\"\"
            return a + b

        table = RouteTable(registry)
        assert MCPAdapter(table).server is not None
        assert route_table_to_mcp_server(table) is not None
        assert OpenAPIAdapter is not None and GatewayAdapter is not None
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


@pytest.mark.parametrize("command", ["mcp", "openapi", "gateway"])
def test_cli_commands_parse_without_the_sdk(command):
    result = _run(
        f"""
        from toolregistry_server.cli import CLI

        parser = CLI().create_parser()
        try:
            parser.parse_args([{command!r}, "--help"])
        except SystemExit as exit_:
            assert exit_.code == 0, exit_.code
        print("ok")
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")
