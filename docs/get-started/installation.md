# Installation

## Basic Installation

Install the core package:

```bash
pip install toolregistry-server
```

This installs the core routing layer (`RouteTable`, `RouteEntry`), the
dependency-free `httpserver` OpenAPI server, and the native gateway. The
standalone `openapi`, `mcp`, and `gateway` servers use vendored zerodep modules.
The official MCP SDK is a separate compatibility extra for client and hub paths.

## With Protocol Support

!!! tip
    **zsh users** (default on macOS): wrap the package name in quotes, e.g. `pip install 'toolregistry-server[gateway]'` — zsh treats `[]` as glob patterns.

### Native Gateway

The gateway serves OpenAPI, MCP streamable HTTP, legacy MCP SSE, and the opt-in
admin panel from one native zerodep `httpserver` listener. It needs no extra
and does not use FastAPI, Starlette, Uvicorn, or ASGI:

```bash
pip install toolregistry-server
```

The compatibility extra installs no additional packages:

```bash
pip install toolregistry-server[gateway]
```

The standalone `openapi` command also needs no extra. Its OAuth resource
server verifies tokens with the vendored `zerodep` JWS module, so the command
works with no third-party package beyond `toolregistry` itself:

```bash
pip install toolregistry-server[openapi]
```

The extra is kept for compatibility and installs nothing. Without any extra,
the base install remains free of third-party packages.

### MCP Support

For exposing tools via the [Model Context Protocol](https://modelcontextprotocol.io/):

```bash
pip install toolregistry-server[mcp]
```

This installs the official `mcp` SDK (>=1.22.0,<3) for separate client and
hub compatibility paths. The native gateway and standalone MCP server do not
require it.

### Full Installation

Install all protocol adapters:

```bash
pip install toolregistry-server[all]
```

`all` includes only the `mcp` extra. The empty `openapi` and `gateway`
compatibility extras install nothing. Bounded spec-regex support is a separate
opt-in:

### Bounded Spec-Regex Validation (optional)

```bash
pip install 'toolregistry-server[regex]'
```

This installs `regex` (>=2024.4.16). Without it, a `pattern` or `patternProperties` that came from an OpenAPI document is not executed during request validation; with it, every match runs under the per-match timeout and per-request budget (`--regex-timeout`, `--regex-budget`). See the [OpenAPI guide](../guides/openapi.md#spec-supplied-regexes).

## Docker Installation

A pre-built image bundles `toolregistry-server` and the Python runtime:

```bash
docker run -d -p 8000:8000 \
  -v toolregistry-config:/config \
  oaklight/toolregistry-server:latest
```

Mount `/config` with a `config.yaml` to declare tool sources, or enable
the admin panel with `--admin --admin-token-file`. The same image is the
base for `toolregistry-hub`, `bashtool` and other downstream tool servers.
See [Docker Deployment](../guides/docker.md) for Compose, volumes,
building from source and extending the image.

## Development Installation

For contributing or development:

```bash
git clone https://github.com/Oaklight/toolregistry-server.git
cd toolregistry-server
pip install -e ".[all,dev]"
```

The `dev` extra includes:

- `pytest`, `pytest-asyncio` - Testing
- `httpx` - HTTP test client
- `ruff` - Linting and formatting
- `build`, `twine` - Package building and publishing

## Requirements

- **Python**: 3.10 or higher (tested on 3.10–3.14)
- **Core dependency**: [`toolregistry`](https://toolregistry.readthedocs.io/) >= 0.22.0,<1.0.0

## Verify Installation

```python
from toolregistry_server import RouteTable, RouteEntry
print("toolregistry-server installed successfully!")
```
