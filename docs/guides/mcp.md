# MCP Adapter

The MCP adapter exposes `ToolRegistry` tools via the [Model Context Protocol](https://modelcontextprotocol.io/) for LLM integration. Its server and stdio, SSE, and streamable HTTP transports use native vendored zerodep modules; the official MCP SDK is not required by these serving paths.

## Overview

The official `mcp>=1.22,<3` extra remains for separate client and hub-shim
compatibility paths. Install `toolregistry-server[mcp]` only when one of those
paths needs it; the native gateway server does not.

The adapter:

- Registers `list_tools` and `call_tool` MCP handlers that read from `RouteTable` at request time
- Supports stdio, SSE, and Streamable HTTP transports
- Handles async and sync tools transparently
- Provides both blocking (`run`) and async (`run_async`) entry points

## Execution Progress

When a client supplies a valid `progressToken` and its session can deliver notifications, fractional Core progress is sent as `notifications/progress` with the original token, `total: 1`, and the report message. Delivery is drained before completion on a best-effort basis.

Calls without a progress token behave as before. Indeterminate progress (`fraction=None`) and arbitrary partial-result reports are not mapped to standard MCP progress notifications.

## Server Identity and Instructions

`initialize` reports `serverInfo.version` as the installed `toolregistry-server` version. Embedders that brand the server keep their own version instead: `App` and the CLI forward `ServerIdentity.version`, so the Hub advertises the Hub version.

When `discover_tools` is served (see below), the `initialize` response also carries `instructions` describing the two-step deferred-tool flow, so a client does not have to infer it from tool descriptions. Both fields can be set directly:

```python
from toolregistry_server.adapters.mcp import MCPAdapter

adapter = MCPAdapter(
    route_table,
    version="1.2.3",
    instructions="Use the math tools; other tools are deferred.",
)
```

## Deferred Tools and `call_deferred`

When the underlying `ToolRegistry` has tool discovery enabled (via `enable_tool_discovery()`), two infrastructure tools are automatically exposed through the MCP adapter:

- **`discover_tools`** — BM25 fuzzy search over all registered tools. Returns full schema for deferred tools.
- **`call_deferred`** — Proxy tool for invoking deferred tools by name. Accepts `_target_tool` and forwards `**kwargs` to the target.

Deferred tools (those with `metadata.defer=True`) are excluded from `tools/list` but remain callable via `call_deferred` after the LLM discovers their schema. This enables progressive disclosure of large tool catalogs without overwhelming the initial tool listing.

## Live Tool Updates

The MCP adapter advertises `tools_changed` capability and notifies clients when the route table changes (tools registered, unregistered, enabled, or disabled).

How the notification travels depends on the protocol era:

- **Handshake-era clients** (through `2025-11-25`): the adapter sends `notifications/tools/list_changed` on every connected session. Clients that handle it can re-fetch `tools/list`.
- **Modern-era clients** (`2026-07-28`, SDK v2): the wire has no standing server→client channel, so a notification sent on the connection is dropped. Instead the adapter serves `subscriptions/listen` (SEP-2575); a client opens a listen stream requesting `tools_list_changed` and receives the event there.

A modern-era client that wants to see live updates should therefore open a listen stream once, and refetch `tools/list` when the event arrives:

```python
from mcp.client.subscriptions import listen

async with listen(session, tools_list_changed=True) as sub:
    async for event in sub:
        tools = await session.list_tools()
```

### Caching the tool list

On SDK v2 (MCP spec 2026-07-28) `tools/list` carries cache hints. The default is `ttlMs: 300000` — five minutes — with `cacheScope: "private"`, because the served set depends on the deployment's profile and the caller's authorization.

A modern-era client that opens a `subscriptions/listen` stream gets the cache invalidated on every change (the SDK client evicts `tools/list` on the event), so it always sees the current set. A client that does **not** listen keeps the list for up to the TTL — that is the trade-off the default makes, and it is why the value is bounded rather than unlimited.

```bash
# turn caching off for clients that never listen
toolregistry-server mcp --config tools.yaml --transport http --tools-list-ttl-ms 0

# a shorter, still per-caller cache
toolregistry-server mcp --config tools.yaml --transport http \
  --tools-list-ttl-ms 60000 --tools-list-cache-scope private
```

## Quick Start

### Via `App` (recommended)

```python
from toolregistry_server.app import App

# From a config file
App().serve_mcp(config_path="tools.yaml", transport="stdio")
App().serve_mcp(config_path="tools.yaml", transport="sse", host="0.0.0.0", port=8000)
App().serve_mcp(config_path="tools.yaml", transport="http", host="0.0.0.0", port=8000)
```

### Via `MCPAdapter` directly

```python
from toolregistry import ToolRegistry
from toolregistry_server import RouteTable
from toolregistry_server.adapters.mcp import MCPAdapter

registry = ToolRegistry()

@registry.register
def greet(name: str) -> str:
    """Greet someone by name."""
    return f"Hello, {name}!"

route_table = RouteTable(registry)
adapter = MCPAdapter(route_table)

# Blocking (suitable for scripts / CLI)
adapter.run(transport="stdio")
adapter.run(transport="sse", host="0.0.0.0", port=8000)
adapter.run(transport="http", host="0.0.0.0", port=8000)
```

### Async entry point

Use `run_async` when you're already inside an event loop:

```python
import asyncio
from toolregistry_server.adapters.mcp import MCPAdapter

adapter = MCPAdapter(route_table)
asyncio.run(adapter.run_async(transport="sse", host="0.0.0.0", port=8000))

# or within an existing loop:
await adapter.run_async(transport="stdio")
```

### Accessing the underlying MCP server

```python
from toolregistry_server.adapters.mcp import MCPAdapter, run_stdio

adapter = MCPAdapter(route_table)
server = adapter.server   # native vendored MCP server instance
asyncio.run(run_stdio(server))
```

## Transport Comparison

| Transport | Alias | Use Case |
|-----------|-------|----------|
| `stdio` | — | Subprocess model (Claude Desktop, IDE plugins) |
| `sse` | — | SSE-based HTTP clients |
| `streamable-http` | `http` | Production HTTP deployments |

`http` is accepted as an alias for `streamable-http` and is normalized internally.

### Private addresses

The URL transports (SSE, streamable HTTP, WebSocket) use core's outbound address policy: a host that resolves to a loopback, link-local or private address is refused before a connection is opened. Allow it per source:

```yaml
tools:
  - type: mcp
    transport: sse
    url: http://192.168.1.20:8080/sse
    namespace: lan_mcp
    allow_private_hosts: true
```

`stdio` starts a subprocess and has no URL, so the flag does not apply. See [Configuration](configuration.md#private-addresses).

## Authentication (Streamable HTTP)

Pass a Bearer tokens file via `tokens_path`, or set the `API_BEARER_TOKEN` environment variable (comma-separated):

```python
adapter.run(
    transport="http",
    host="0.0.0.0",
    port=8000,
    tokens_path="/etc/myapp/tokens.txt",
    server_url="https://tools.example.com/mcp",
)
```

```bash
# CLI equivalent
toolregistry-server mcp --config tools.yaml --transport http \
  --tokens /etc/myapp/tokens.txt \
  --server-url https://tools.example.com/mcp
```

### Behind a reverse proxy

When token auth is enabled the server publishes RFC 9728 protected-resource metadata, and points clients at it from the `WWW-Authenticate` header of a 401. That URL has to be one clients can reach, so it must be the public origin, not the bind address:

```bash
toolregistry-server mcp --config tools.yaml --transport http \
  --host 0.0.0.0 --port 8000 \
  --server-url https://tools.example.com/mcp
```

Without `--server-url` the URL is derived from `--host`/`--port`. That is correct only when clients reach the server directly: binding `0.0.0.0` (the usual container/proxy setup) advertises `http://0.0.0.0:8000/...`, which no client can resolve — and which tells unauthenticated callers how the server is bound. The server logs a warning at startup when that is what would be advertised.

The reverse proxy also has to forward the discovery paths, since clients fetch them from the same origin: `/.well-known/oauth-protected-resource/mcp` alongside `/mcp`.

## MCP Client Configuration

### Claude Desktop (stdio)

```json
{
  "mcpServers": {
    "my-tools": {
      "command": "toolregistry-server",
      "args": ["mcp", "--config", "/path/to/tools.yaml"]
    }
  }
}
```

### HTTP-based clients

Connect to:

```
http://localhost:8000/mcp       # streamable-http
http://localhost:8000/sse       # SSE
```

## Tool Annotations

When a tool's metadata declares a display title or execution hints, `tools/list` carries them as MCP `title` and `annotations`:

- `ToolMetadata.title` → `title`
- `Tool.declared_execution_hints` → `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`)

Unset hints stay absent: a tool that declares nothing keeps the minimal `{name, description, inputSchema}` definition, so hosts apply their protocol defaults. Only explicit declarations are published by default: `execution_hints` also derives values from `read_only` / `destructive` tags, and those tags may have been chosen for local permission policy rather than as a client-facing safety claim. Opt in with `RouteTable(..., emit_derived_execution_hints=True)` if you want the tag-derived values published too. Set explicit hints in code or in the config file:

```yaml
tool_metadata:
  datetime-now:
    title: Current Date and Time
    read_only_hint: true
    idempotent_hint: true
    open_world_hint: false
```

!!! note "Tags and hints are different layers"
    Tags (`read_only`, `file_system`, `network`, …) drive local permission rules and deployment profiles: the `remote` profile disables `file_system`, `destructive` and `privileged` tools. Hints describe a single call to an MCP host. A method-level hint does not change profile exposure — a read-only file tool is still hidden from a `remote` deployment.

## Error Semantics

`tools/call` draws the line at what the model can repair. A name the server cannot dispatch is a request error; anything the model could fix or learn from stays a tool result:

| Situation | What the client sees |
|-----------|----------------------|
| Tool name unknown, or the tool is disabled | JSON-RPC error `-32602` (Invalid params) |
| Arguments invalid (missing required field, wrong type) | `CallToolResult` with `isError: true` and the error text as content |
| Tool raises while executing | `CallToolResult` with `isError: true` and a stable message naming the tool; the exception stays in the server log |
| `call_deferred` with an unknown `_target_tool` | `CallToolResult` with `isError: true` |

A protocol error means the call itself was invalid, so it should not be fed back to the model as a tool result. An execution error is model-visible: the LLM reads the message and can retry or change approach. That message is a stable `Tool '<name>' execution failed`; the exception text — which can carry connection strings, internal paths and upstream URLs — stays in the server log. Disabled tools report the disable reason in the error message.

Bad arguments are deliberately *not* a protocol error even though they are also a request problem: the text (`Expected int at 'a', got str`) is what lets the model correct itself. Validation applies to signature-derived tools, proxy tools checked against their served JSON Schema, and the arguments a `call_deferred` call forwards to its deferred target; the message names the tool whose arguments failed. The same reasoning keeps the `call_deferred` dispatcher's answer a tool result — its text is guidance ("tool 'ghost' not found in registry. Did you mean: …") aimed at the model. A host that switches on `-32602` therefore sees one shape for "that name is not a tool here" when calling directly, and another when dispatching through `call_deferred`.

## API Reference

See the [MCP API Reference](../reference/api/mcp.md) for detailed documentation.
