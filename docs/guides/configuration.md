# Configuration

The CLI loads tool sources from JSONC or YAML configuration files. Three source types are supported: Python classes/modules, MCP servers, and OpenAPI endpoints. Managed target environments add server-owned `environments` and `environment_sources` sections alongside the standard `tools` section.

Configuration parsing is powered by `toolregistry.config.load_config()` from the [ToolRegistry](https://toolregistry.readthedocs.io/en/latest/usage/configuration/) core library.

## Quick Start

```bash
# JSONC config
toolregistry-server openapi --config tools.jsonc

# YAML config
toolregistry-server mcp --config tools.yaml
```

## Config File Format

Both JSONC (`.json`, `.jsonc`) and YAML (`.yaml`, `.yml`) formats are supported. The format is auto-detected from the file extension.

### YAML Example

```yaml
mode: denylist
disabled:
  - filesystem

tools:
  # Python class
  - type: python
    class: toolregistry_hub.calculator.Calculator
    namespace: calculator

  # Python module (all public functions)
  - type: python
    module: my_package.tools
    namespace: custom

  # MCP server (stdio)
  - type: mcp
    transport: stdio
    command: ["python", "-m", "mcp_server"]
    namespace: mcp_tools

  # MCP server (SSE)
  - type: mcp
    transport: sse
    url: http://localhost:8080/sse
    namespace: remote_mcp

  # MCP server (streamable-http, alias "http")
  - type: mcp
    transport: http
    url: http://localhost:8080/mcp
    namespace: remote_http

  # OpenAPI endpoint
  - type: openapi
    url: https://api.example.com/openapi.json
    namespace: external_api
    auth:
      type: bearer
      token_env: EXTERNAL_API_TOKEN
```

### JSONC Example

```jsonc
{
  "mode": "denylist",
  "disabled": ["filesystem"],
  "tools": [
    {
      "type": "python",
      "class": "toolregistry_hub.calculator.Calculator",
      "namespace": "calculator"
    },
    {
      // MCP server via SSE
      "type": "mcp",
      "transport": "sse",
      "url": "http://localhost:8080/sse",
      "namespace": "remote_mcp"
    }
  ]
}
```

## Tool Source Types

### `python` — Python Class or Module

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | `"python"` | Yes | Source type identifier |
| `class` | string | One of `class`/`module` | Fully-qualified class path (e.g. `"pkg.Calculator"`) |
| `module` | string | One of `class`/`module` | Fully-qualified module path (e.g. `"pkg.tools"`) |
| `namespace` | string | No | Namespace for registered tools |
| `enabled` | bool | No | Per-source enable/disable (default: `true`) |

When `class` is specified, the server instantiates the class and calls `register_from_class()`. When `module` is specified, the server registers all public callables from the module.

!!! note "Legacy Format"
    The legacy format `{"module": "pkg", "class": "Cls"}` (without `type` field) is still supported. The type is inferred as `"python"` and `class_path` is combined as `"pkg.Cls"`.

### `mcp` — MCP Server

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | `"mcp"` | Yes | Source type identifier |
| `transport` | string | Yes | `"stdio"`, `"sse"`, `"streamable-http"`, or `"http"` |
| `command` | string or list | stdio only | Command to start the server |
| `url` | string | sse/http only | Server URL |
| `env` | dict | No | Environment variables for stdio subprocess |
| `headers` | dict | No | HTTP headers for network transports |
| `namespace` | string | No | Namespace for registered tools |
| `persistent` | bool | No | Keep connection alive (default: `true`) |
| `include` | list | No | Name or glob patterns to keep. Mutually exclusive with `exclude` |
| `exclude` | list | No | Name or glob patterns to drop. Mutually exclusive with `include` |
| `allow_private_hosts` | bool | No | Allow this source's URL transport to reach a loopback, link-local or private address (default: `false`) |
| `enabled` | bool | No | Per-source enable/disable (default: `true`) |

!!! tip "`http` Alias"
    `transport: "http"` is a shorthand for `"streamable-http"` and is normalized internally.

!!! warning "Error Handling"
    If an MCP server is unreachable at startup, the server logs a warning and continues loading other sources. The tools from that source will not be available.

### `openapi` — OpenAPI Endpoint

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | `"openapi"` | Yes | Source type identifier |
| `url` | string | Yes | URL to the OpenAPI spec. May be a local path; local paths are read only from operator configuration, and the admin panel input still rejects them |
| `namespace` | string | No | Namespace for registered tools |
| `auth` | object | No | Authentication configuration |
| `base_url` | string | No | Override `servers[0].url` from spec |
| `include` | list | No | Name or glob patterns to keep. Mutually exclusive with `exclude` |
| `exclude` | list | No | Name or glob patterns to drop. Mutually exclusive with `include` |
| `allow_private_hosts` | bool | No | Allow the spec URL and the base URL the tools use to reach a loopback, link-local or private address (default: `false`) |
| `enabled` | bool | No | Per-source enable/disable (default: `true`) |

#### Auth Configuration

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `type` | string | `"bearer"` | `"bearer"` or `"header"` |
| `token` | string | — | Literal token value |
| `token_env` | string | — | Environment variable name (resolved at parse time) |
| `header_name` | string | `"Authorization"` | Custom header name (for `type: "header"`) |

If both `token_env` and `token` are specified, `token_env` takes precedence.

### Private Addresses

Both `mcp` and `openapi` sources refuse a URL whose host resolves to a loopback, link-local or private address. The check runs before any connection is opened and fails closed when the name does not resolve. Set `allow_private_hosts: true` on the individual source to allow it:

```yaml
tools:
  - type: openapi
    url: http://127.0.0.1:8000/openapi.json
    namespace: local_api
    allow_private_hosts: true

  - type: mcp
    transport: sse
    url: http://192.168.1.20:8080/sse
    namespace: lan_mcp
    allow_private_hosts: true
```

The flag applies to that source only. For `mcp` it covers the URL transports (SSE, streamable HTTP, WebSocket); a `stdio` source has no URL and is unaffected. For `openapi` it covers the spec URL and the base URL the tools use (`servers[0]` or the configured `base_url`). The admin panel has its own switch: `enable_admin(allow_private_hosts=True)`.

## Managed Environments

A managed environment root enables durable environment bindings and route
lifecycle leases. Set it with `--environments-root PATH` or the `environments`
config section; relative `root` paths resolve against the config file
directory:

```yaml
environments:
  root: ./environments        # default: disabled
  rollback_retention: 2       # retained rollback snapshots per environment (default 2; 0 disables pins)
  max_workers: 1              # worker capacity hint per generation group (default 1)
  takeover: false             # force reconciliation over another recorded owner pid (default false)

environment_sources:
  - environment_id: env-left
    module: left
    selected: [version, add]
    # optional: generation_id, qualname (or object; not both)
```

`environment_sources` binds callables from managed generations through the
durable lifecycle; the server host never imports the target module. Each entry
requires `environment_id` and `module`, and accepts optional `generation_id`,
`qualname` (or `object`, not both) and `selected`. Entries already bound by the
active revision with the same source identity and tool set are idempotent
no-ops on restart; per-entry failures are logged and reported on
`App.environment_source_results`. If `environment_sources` is configured
without an environments root, a warning is logged and the sources are not
applied. See [Managed Environments](environments.md) for provisioning,
lifecycle and Admin API details.

## Filtering Modes

### Denylist (Default)

All sources are loaded **except** those whose namespace matches a pattern in `disabled`:

```yaml
mode: denylist
disabled:
  - filesystem
  - web/dangerous
```

### Allowlist

**Only** sources whose namespace matches a pattern in `enabled` are loaded:

```yaml
mode: allowlist
enabled:
  - calculator
  - api
```

Namespace matching is hierarchical: pattern `"web"` matches `"web/brave_search"`.

### Per-Source Enable/Disable

Individual sources can be temporarily disabled with `enabled: false`, regardless of the filtering mode. This is useful for debugging or temporarily taking a source offline without removing it from the config:

```yaml
tools:
  - type: python
    class: toolregistry_hub.calculator.Calculator
    namespace: calculator

  - type: mcp
    transport: sse
    url: http://localhost:8080/sse
    namespace: remote_mcp
    enabled: false  # temporarily disabled

  - type: openapi
    url: https://api.example.com/openapi.json
    namespace: external_api
    enabled: false  # skip until API key is configured
```

## Registry Settings

Two top-level fields configure the registry the server builds from the config
file rather than an individual tool:

```yaml
think_augment: true    # expose toolcall_reason in tool schemas
tool_discovery: true   # enable discovery and pin its mode to "on"
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `think_augment` | bool | `false` | Enable thought-augmented tool calling for the registry (`ToolRegistry(think_augment=...)`) |
| `tool_discovery` | bool or null | unset | `true` enables tool discovery and pins its mode to `on`; `false` disables it and pins its mode to `off`; unset leaves the registry default mode unchanged |

The server applies these settings on both startup paths: `App.prepare_registry`
(the CLI/server path built on `SourceManager`) and `registry_from_config`.
`apply_registry_config(registry, config)` exposes the same operation for
embedders. The fields require a `toolregistry` release that models them in
`ToolConfig`; against an older core they are ignored.

## Unconfigured Tools

A Python-class tool whose provider reports itself unconfigured is disabled
automatically after registration. The server installs the generic
`unconfigured_tool_hook` post-register hook on registries it builds. A
provider opts in structurally — no base class is required:

```python
class SearchTool:
    _required_envs = ["SEARCH_API_KEY"]   # optional, for the reason text

    def _is_configured(self) -> bool:
        return bool(os.environ.get("SEARCH_API_KEY"))

    def search(self, query: str) -> str:
        """Search the web."""
        ...
```

Each registered method of an instance whose `_is_configured()` returns false is
disabled with reason `Missing env: SEARCH_API_KEY` (the names from
`_required_envs`, comma-separated), or `Not configured` when the provider
declares no required environment names. Tools without `_is_configured()` are
left enabled. The hook runs on startup and for tools added later through runtime
source changes. `unconfigured_tool_hook` is exported from
`toolregistry_server` for callers that build a registry themselves.

## Route Parameter Overrides

`tool_parameters` replaces the parameter schema a route publishes and
validates against, without touching the registered tool. It is a top-level
block keyed by the exact registered tool name, the same keying as
`tool_metadata`:

```yaml
tool_parameters:
  calculator-evaluate:
    type: object
    properties:
      expression:
        type: string
      precision:
        type: integer
    required: [expression]
```

Every value must be a JSON Schema object. `type` may be omitted, be `"object"`,
or be a list containing `"object"`; `properties`, when present, must be a
mapping.

The server applies the block after registration, where the route table is
built, and again whenever the registry changes: a config reload applies,
changes or clears entries; a successful source retry applies the entry for the
tool it brings back; an OpenAPI refresh applies the entry for a tool it adds.
Compatibility is judged against the tool's own model, so an override that is
stricter than the model is logged and skipped, one that is looser is applied
with a warning, and an entry for a tool that is not registered is logged and
skipped. Startup never fails because of one entry.

!!! note
    The block requires `toolregistry` 0.21.0 or newer. An older core does not
    model the key, so the block has no effect there.

## Deployment Profiles

`--profile` applies a named filter after all sources are registered. A config file can override the built-in defaults under `profiles:`:

```yaml
profiles:
  staging:
    disable_tags: [destructive, privileged]
    enable: [calculator]      # namespace patterns force-enabled after tag filtering
    disable: [internal/]      # namespace patterns force-disabled after tag filtering
```

| Key | Description |
|-----|-------------|
| `disable_tags` | Tag names whose tools are disabled. Replaces the built-in set for this profile |
| `enable` | Namespace patterns force-enabled after tag filtering (highest priority) |
| `disable` | Namespace patterns force-disabled after tag filtering (applied after `enable`) |

Without a `profiles:` entry the built-in sets apply: `remote` disables `file_system`, `destructive` and `privileged`; `local` disables `network`. An unknown profile name is logged as a warning and ignored.

## Runtime Source Changes

The server can change its source list without a restart. `App.prepare_registry`
builds a `SourceManager` over the loaded config and keeps it on
`app.source_manager`; an admin extension or an embedding application calls it
directly.

```python
from toolregistry.config import PythonSource

manager = app.source_manager
manager.list()                      # SourceEntry per declaration
manager.to_dicts()                  # JSON-ready status list

added = manager.add(PythonSource(class_path="my_tools.Extra", namespace="extra"))
source_id = added.entry.to_dict()["id"]
removed = manager.remove(source_id)
manager.replace(source_id, PythonSource(class_path="my_tools.Other"))
manager.retry(failed_entry.to_dict()["id"])   # re-run a failed registration
```

Each entry reports one of three statuses:

| Status | Meaning |
|--------|---------|
| `applied` | Registration succeeded. A source that produced no tools is still `applied` and is not registered again on an unrelated change. |
| `excluded` | The declaration is in the config but out of scope (`enabled: false`, or filtered by `mode` / `disabled` / `enabled`). Its tools are disabled, not unregistered, and are re-enabled when the source enters scope. |
| `failed` | Registration raised. `error` carries the redacted message; the source is retried on the next diff. A partial registration is rolled back. |

A source is identified by its declaration, so reordering `tools` is not a
change. `to_dict()` exposes only an opaque `src_<16 hex>` id derived from the
full declaration — two sources with the same target and different credentials
get different ids — plus the redacted detail, namespace, tool names,
enabled/total counts and `last_error`. The raw declaration and the internal
identity stay inside the manager; `get`, `remove`, `replace` and `retry` take
that id. `MutationResult.removed` is `True` for a removal, whose entry status
still describes the last apply attempt.

Tools registered by a change go through the deployment profile that was
applied at startup. A change is applied under one manager lock and wrapped in
`RouteTable.batch_changes()` when a route table is attached, so N tool
registrations produce one route rebuild instead of N; requests never take the
lock.

### Persistence

An add, remove or replace writes the configuration back to the file the server
was started with, so a restart reproduces the state. The previous file is
copied to `<path>.bak` first, and comments are lost because the parsed model
does not keep them — this holds for JSONC and YAML alike.
`MutationResult.persisted` and `persist_error` report the outcome: a read-only
path is reported, never silently ignored, and the runtime change still applies.
`--no-config-write` (or `write_config=False`) keeps every change in memory only.

### Watching the file

`--config-reload` starts a watcher that polls the config file and applies the
same source-level diff when it changes. The manager's own writes are
recognised by content hash, so a runtime mutation does not trigger a reload;
the watcher itself never writes. A malformed edit is logged and ignored, and
the running registry is untouched. The watcher is per process and has no
cross-process coordination.

## Gateway Frontends

The `gateway` subcommand serves the OpenAPI adapter, both MCP HTTP transports
and the optional operator admin panel from one native zerodep `httpserver`
process and listener:

```bash
toolregistry-server gateway --config tools.yaml --port 8000
```

The default mounts are `/openapi` (OpenAPI), `/mcp` (MCP streamable-HTTP),
`/sse` (MCP SSE) and `/admin` (admin panel). A config file can change the
paths and enable flags under `gateway.frontends`:

```yaml
gateway:
  frontends:
    openapi:
      path: /api
      enabled: true
    mcp:
      path: /rpc
      enabled: true
    sse:
      path: /events
      enabled: false
    admin:
      path: /admin
      enabled: false
```

| Frontend | Default path | Transport | Default |
|----------|--------------|-----------|---------|
| `openapi` | `/openapi` | HTTP | enabled |
| `mcp` | `/mcp` | `streamable-http` | enabled |
| `sse` | `/sse` | SSE | enabled |
| `admin` | `/admin` | HTTP | disabled |

CLI options `--openapi-path`, `--mcp-path`, `--sse-path`, `--admin-path`,
`--openapi`, `--mcp`, `--sse` and `--admin` override the file for one
process. The enable flag is read on every request: disabling a frontend makes
its path answer `404` immediately, without a restart and without affecting the
other frontends. Changing a path also applies to the next request.

The native MCP dispatcher and its session manager start with the gateway and
close on shutdown. Enabling or disabling an MCP frontend does not rebuild them.
All four frontends share the same native application. `--backend` accepts only
`httpserver`; the former FastAPI/Starlette/Uvicorn ASGI backend and
`gateway/openapi_asgi.py` are removed.

`--tokens` (and `API_BEARER_TOKEN`) protect the OpenAPI and MCP frontends
with the same token set. The admin panel is deliberately outside that set:
see [Admin panel](#admin-panel). When tokens or `--keys-db` are configured,
the MCP protected-resource metadata is served at
`/.well-known/oauth-protected-resource<mcp path>` and follows the current MCP
path.

### Admin panel

`--admin` enables the panel and `--admin-path` changes its mount. The panel is
the ToolRegistry admin UI shipped in `toolregistry_server.admin`, so it uses
that panel's own token and session authentication, not the gateway bearer tokens. Configure its operator
token with `--admin-token TOKEN` or, preferably, `--admin-token-file PATH`:

```bash
toolregistry-server gateway \
  --config tools.yaml \
  --tokens serving-tokens.txt \
  --admin \
  --admin-token-file operator-token.txt
```

The panel is disabled by default. Enabling it without an operator token is a
startup error, and a gateway serving token does not open the panel: a request
to `/admin/api/info` that carries only a serving token gets `401`.

The gateway listens on one external port. Internally it starts the
`toolregistry_server.admin.AdminServer` on a loopback ephemeral port and forwards
the admin frontend to it, preserving the public `Host` header so the panel's
same-origin checks keep working. The internal listener never accepts a non-loopback connection.
The panel starts with the gateway when the frontend is enabled; while the
frontend is disabled, its path answers `404` and no admin request reaches the
panel.

The panel loads the gateway admin extension with the process's live objects:

- **Keys** uses the store from `--keys-db PATH`. Without it, the page answers
  `503`. The store is the scoped inbound key store; creating and revoking a
  key takes effect on the next request to the tool frontends as well.
- **Frontends** lists and changes the same frontend registry as
  `gateway.list_frontends()` / `gateway.update_frontend()`; a change applies
  to the next request and is persisted under the normal write policy.
- **Sources** uses the runtime source manager. The panel's own source
  registration also persists through that manager.

The extension routes live under the panel mount, for example
`/admin/ext/gateway/keys`. The shell loads the extension assets through the
panel's asset handler; no asset contains a secret. Disabling the admin
frontend makes the panel root and every extension route under it answer
`404`.

Hosting the panel requires the admin extension contract
(`ADMIN_EXTENSION_API == 1`) provided by `toolregistry_server.admin`. A contract
violation prevents the panel from starting; the default configuration does not
enable the frontend.

`--keys-db` is the gateway's scoped-key option; its enforcement rules are
documented under [Authentication](authentication.md#scoped-api-keys). The
panel shares that store, so a key created or revoked there applies on the next
tool request.

The panel pages and their actions are described in the
[Gateway Admin Panel guide](gateway-admin.md).

### Runtime frontend API

The gateway object is available in-process as `App.gateway` after
`App.create_gateway()` or `App.serve_gateway()`:

```python
gateway = app.create_gateway(config_path="tools.yaml")

gateway.list_frontends()
# [{"name": "openapi", "path": "/openapi", "enabled": True, "transport": "http"},
#  ..., {"name": "admin", "path": "/admin", "enabled": False, "transport": "http"}]

result = gateway.update_frontend("mcp", enabled=False)
# {"name": "mcp", "path": "/mcp", "enabled": False, ...,
#  "persisted": True,
#  "warning": "the config file was rewritten; comments are not preserved"}

gateway.update_frontend("sse", path="/events")
```

An update writes the new path and flag back to the config file after copying
the previous file to `<path>.bak`, so a restart keeps the change.

`result["persisted"]` says whether the write succeeded. `result["warning"]`
explains a skipped or failed write; a successful write carries the same
comment-loss warning as runtime source management, because comments are not
preserved. The runtime change still applies when the write fails.
`--no-config-write` (or `write_config=False`) disables the write and reports it
in `warning`.

The OpenAPI frontend keeps its configured mount prefix, `/openapi` by default.
A tool registered after the app is built is callable immediately, and a removed
tool keeps its route and answers `503`. Frontend paths and enable flags are
matched on every request by the native dispatcher.

## Environment Variables

The CLI supports loading environment variables from `.env` files:

```bash
# .env
BRAVE_API_KEY=your-key-here
EXTERNAL_API_TOKEN=your-token-here
```

```bash
# Load from default .env file
toolregistry-server openapi --config config.yaml

# Load from custom .env file
toolregistry-server openapi --config config.yaml --env /path/to/.env

# Skip .env loading
toolregistry-server openapi --config config.yaml --no-env
```

## Error Handling

- **File not found** — the server exits with an error message
- **Invalid config** (bad mode, missing fields, unknown type) — the server exits with a descriptive error
- **Unreachable MCP/OpenAPI source** — the server logs a warning and continues loading other sources
- **Invalid Python module/class** — the server logs a warning and continues
