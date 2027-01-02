<p align="center">
  <h1 align="center">toolregistry-server</h1>
</p>

<p align="center">
  <a href="https://pypi.org/project/toolregistry-server/"><img src="https://img.shields.io/pypi/v/toolregistry-server?color=green" alt="PyPI version"></a>
  <a href="https://hub.docker.com/r/oaklight/toolregistry-server"><img src="https://img.shields.io/docker/v/oaklight/toolregistry-server?label=Docker&logo=docker&color=2496ed" alt="Docker Image Version"></a>
  <a href="https://test.pypi.org/project/toolregistry-server/"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ftoolregistry-server%2Fjson&query=%24.info.version&label=TestPyPI&color=orange" alt="TestPyPI version"></a>
  <a href="https://github.com/Oaklight/toolregistry-server/actions/workflows/ci.yml"><img src="https://github.com/Oaklight/toolregistry-server/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
</p>

Define custom tools and serve them via OpenAPI or MCP interfaces. Built on [ToolRegistry](https://github.com/Oaklight/ToolRegistry).

## Overview

`toolregistry-server` lets you register Python functions as tools and expose them as services through multiple protocols. It provides:

- **Registry Builder**: Protocol-agnostic config loading and source registration (`registry_builder`)
- **Protocol Adapters**: `OpenAPIAdapter` (native HTTP/REST) and `MCPAdapter` (Model Context Protocol)
- **App Orchestration**: `App` class for building registries and dispatching to any adapter; subclass `prepare_registry()` for custom registries
- **Authentication**: Unified Bearer token support (`auth.load_tokens`)
- **CLI**: `toolregistry-server openapi` / `toolregistry-server mcp` / `toolregistry-server gateway` with `--config`, `--profile`, and more

## Ecosystem

| Package | Description | PyPI | TestPyPI | Docs |
|---------|-------------|------|----------|------|
| [**toolregistry**](https://github.com/Oaklight/ToolRegistry) | Core library — tool registration, schema generation, execution | [![PyPI](https://img.shields.io/pypi/v/toolregistry?color=green)](https://pypi.org/project/toolregistry/) | [![TestPyPI](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ftoolregistry%2Fjson&query=%24.info.version&label=TestPyPI&color=orange)](https://test.pypi.org/project/toolregistry/) | [Docs](https://toolregistry.readthedocs.io/) |
| [**toolregistry-server**](https://github.com/Oaklight/toolregistry-server) | Server adapters — expose tools via OpenAPI & MCP | [![PyPI](https://img.shields.io/pypi/v/toolregistry-server?color=green)](https://pypi.org/project/toolregistry-server/) | [![TestPyPI](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ftoolregistry-server%2Fjson&query=%24.info.version&label=TestPyPI&color=orange)](https://test.pypi.org/project/toolregistry-server/) | [Docs](https://toolregistry-server.readthedocs.io/) |
| [**toolregistry-hub**](https://github.com/Oaklight/toolregistry-hub) | Ready-to-use tools — calculator, web search, file ops, etc. | [![PyPI](https://img.shields.io/pypi/v/toolregistry-hub?color=green)](https://pypi.org/project/toolregistry-hub/) | [![TestPyPI](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ftoolregistry-hub%2Fjson&query=%24.info.version&label=TestPyPI&color=orange)](https://test.pypi.org/project/toolregistry-hub/) | [Docs](https://toolregistry-hub.readthedocs.io/) |

```
toolregistry (core)
       ↓
toolregistry-server (tool server)
       ↓
toolregistry-hub (tool collection + server config)
```

## Installation

```bash
# Base (RouteTable, registry_builder, auth)
pip install toolregistry-server

# OpenAPI server (vendored httpserver, no extra needed)
pip install toolregistry-server
# The compatibility extra installs no additional packages:
pip install toolregistry-server[openapi]

# Gateway (native zerodep HTTP; base install is sufficient)
pip install toolregistry-server
# The compatibility extra installs no additional packages:
pip install toolregistry-server[gateway]

# MCP server: native, no extra package needed
pip install toolregistry-server
# The compatibility extra installs no additional packages:
pip install toolregistry-server[mcp]

# Official MCP Python SDK, only for interoperability checks or the SDK-based
# stdio hub shim (explicit opt-in)
pip install toolregistry-server[mcp-sdk]

# With bounded execution of spec-supplied regexes (optional)
pip install toolregistry-server[regex]

# Full
pip install toolregistry-server[all]
```

The base dependency is `toolregistry>=0.24.0,<1.0.0`. The `openapi`,
`gateway` and `mcp` extras are empty compatibility extras, and `all` installs
no third-party package: the MCP server runs on the vendored native
implementation. The `mcp-sdk` extra installs the official `mcp>=1.22,<3`
package and is never pulled in by another extra. The `regex` extra is not part of `all`. Without it, spec-supplied
`pattern` / `patternProperties` are not executed during request validation;
with it, every match is bounded (50 ms per match, 250 ms per request by
default) and a timeout answers `500`. See the OpenAPI guide.

## Quick Start

### Programmatic — OpenAPI server

```python
from toolregistry import ToolRegistry
from toolregistry_server import RouteTable
from toolregistry_server.adapters.openapi import OpenAPIAdapter

registry = ToolRegistry()

@registry.register
def greet(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}!"

route_table = RouteTable(registry)
adapter = OpenAPIAdapter(route_table)
adapter.run(host="0.0.0.0", port=8000)
```

### Programmatic — MCP server

```python
import asyncio
from toolregistry import ToolRegistry
from toolregistry_server import RouteTable
from toolregistry_server.adapters.mcp import MCPAdapter

registry = ToolRegistry()
# ... register tools ...
route_table = RouteTable(registry)

adapter = MCPAdapter(route_table)
adapter.run(transport="stdio")                        # blocking
# or: asyncio.run(adapter.run_async(transport="sse", host="0.0.0.0", port=8000))
```

### High-level — `App` class

```python
from toolregistry_server.app import App

# From a config file
App().serve_openapi(config_path="tools.yaml", host="0.0.0.0", port=8000)
App().serve_mcp(config_path="tools.yaml", transport="stdio")

# From a pre-built registry
from toolregistry import ToolRegistry
registry = ToolRegistry()
# ... register tools ...
App().serve_openapi(registry=registry, port=9000)
```

### Custom App subclass

Override `prepare_registry` to add built-in tools, hooks, or metadata:

```python
from toolregistry_server.app import App

class MyApp(App):
    def prepare_registry(self, **kwargs):
        from toolregistry import ToolRegistry
        registry = ToolRegistry()
        registry.register(my_builtin_tool)
        # optionally apply user config on top
        if kwargs.get("config_path"):
            from toolregistry_server import apply_config, load_config
            apply_config(registry, load_config(kwargs["config_path"]))
        return registry

MyApp().serve_openapi(host="0.0.0.0", port=8000)
```

### CLI

```bash
# OpenAPI server from config file
toolregistry-server openapi --config tools.yaml --port 8000

# MCP server (stdio)
toolregistry-server mcp --config tools.yaml --transport stdio

# MCP server (SSE)
toolregistry-server mcp --config tools.yaml --transport sse --port 8000

# With deployment profile (disables network/filesystem tools)
toolregistry-server openapi --config tools.yaml --profile remote

# With Bearer token auth
toolregistry-server openapi --config tools.yaml --tokens /path/to/tokens.txt
```

## Config File

JSONC and YAML are both supported. Three source types: `python`, `mcp`, `openapi`.

```yaml
mode: denylist     # or "allowlist"
disabled: []       # namespaces to exclude (denylist mode)

tools:
  # Python module — all public functions
  - type: python
    module: my_package.tools
    namespace: my_tools

  # Python class
  - type: python
    class: my_package.Calculator
    namespace: calculator

  # MCP server (stdio subprocess)
  - type: mcp
    transport: stdio
    command: ["python", "-m", "my_mcp_server"]
    namespace: mcp_tools

  # MCP server (SSE / streamable-http)
  - type: mcp
    transport: http
    url: http://localhost:8080/mcp
    namespace: remote_mcp

  # OpenAPI endpoint
  - type: openapi
    url: https://api.example.com/openapi.json
    namespace: external_api
    auth:
      type: bearer
      token_env: EXTERNAL_API_TOKEN
```

See [`examples/config.yaml`](examples/config.yaml) and [`examples/config.jsonc`](examples/config.jsonc) for full examples.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    registry_builder                         │
│   load_config · apply_config · register_*_source            │
│   apply_profile · PROFILE_DISABLE_TAGS                      │
└─────────────────────────┬───────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────────────┐
│                       RouteTable                            │
│              (central routing layer)                        │
└─────────────────────────┬───────────────────────────────────┘
                          │
          ┌───────────────┼───────────────┐
          ▼               ▼               ▼
┌─────────────────┐ ┌─────────────────┐ ┌─────────────────┐
│  OpenAPIAdapter │ │   MCPAdapter    │ │  GatewayAdapter │
│  (httpserver)   │ │  stdio/sse/http │ │  four frontends │
└─────────────────┘ └─────────────────┘ └─────────────────┘
          │               │                    │
          ▼               ▼                    ▼
┌─────────────────┐ ┌─────────────────┐ ┌─────────────────┐
│  HTTP Clients   │ │   MCP Clients   │ │ OpenAPI/MCP/SSE │
│                 │ │                 │ │ + optional admin│
└─────────────────┘ └─────────────────┘ └─────────────────┘
```

The standalone OpenAPI and MCP servers and `GatewayAdapter` use the vendored
zerodep `httpserver`; the gateway does not use FastAPI, Starlette, Uvicorn, or
ASGI. Its default frontends are `/openapi`, `/mcp` (streamable HTTP), and `/sse`
(legacy SSE). `/admin` is opt-in and uses a separate operator token. Client keys
are stored in SQLite via `--keys-db`.

### Adding a New Adapter

1. Subclass `Adapter` from `toolregistry_server.adapters`
2. Implement `run(**kwargs)` and `create_and_run(cls, route_table, **kwargs)`
3. Optionally implement `add_cli_arguments(parser)` for CLI integration
4. Call `App().serve(MyAdapter, ...)` — no changes to `App` needed

## Deployment Profiles

`--profile` applies tag-based tool filtering at startup:

| Profile | Disables |
|---------|----------|
| `remote` | `FILE_SYSTEM`, `DESTRUCTIVE`, `PRIVILEGED` tagged tools |
| `local` | `NETWORK` tagged tools |

## Documentation

- [Full Documentation](https://toolregistry-server.readthedocs.io)
- [Configuration Guide](https://toolregistry-server.readthedocs.io/guides/configuration/)
- [Authentication & OAuth](https://toolregistry-server.readthedocs.io/guides/authentication/)
- [Deploying with an External Authorization Server](https://toolregistry-server.readthedocs.io/guides/oauth-deployment/)
- [Connecting OAuth Clients](https://toolregistry-server.readthedocs.io/guides/oauth-clients/)
- [OAuth Reference](https://toolregistry-server.readthedocs.io/reference/oauth/)
- [API Reference](https://toolregistry-server.readthedocs.io/reference/)

## Contributing

Contributions are welcome! Please see our [Contributing Guide](CONTRIBUTING.md) for details.

## License

MIT — see [LICENSE](LICENSE).

## Related Projects

- [ToolRegistry](https://github.com/Oaklight/ToolRegistry) — Core library
- [toolregistry-hub](https://github.com/Oaklight/toolregistry-hub) — Built-in tool collection
- [Model Context Protocol](https://modelcontextprotocol.io/) — MCP specification
