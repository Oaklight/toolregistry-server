# OpenAPI Adapter

The OpenAPI adapter exposes `ToolRegistry` tools as RESTful HTTP endpoints using the vendored zero-dependency `httpserver` backend.

## Overview

The adapter automatically:

- Creates POST endpoints for each registered tool
- Validates each request body against the route's served JSON Schema (or, for signature-derived tools, the tool's own validation model), including the arguments a `call_deferred` call forwards to its deferred target
- Produces an OpenAPI schema (accessible at `/openapi.json`)
- Provides a `/tools` metadata endpoint listing available tools
- Supports runtime enable/disable of individual tools
- Implements ETag-based HTTP caching
- Supports schemas that permit extra properties (`additionalProperties` absent, `true`, or `{}`), such as `call_deferred`'s `**kwargs`

## Building the document directly

`RouteTable` already owns the API contract, so the OpenAPI document can be built from it directly:

```python
from toolregistry_server import RouteTable
from toolregistry_server.adapters.openapi.spec import build_openapi_schema

document = build_openapi_schema(RouteTable(registry), title="My Tools", version="2.0.0")
```

The output matches what the served `/openapi.json` publishes for enabled tools — the same `operationId`, summary, namespace tag, parameter schema and `x-*` execution-hint extensions — and a disabled tool is simply absent, with no post-filtering. `include_meta=False` omits the `/tools` and `/events` operations when only the tool routes are wanted.

## Quick Start

### Via `App` (recommended)

```python
from toolregistry_server.app import App

# From a config file
App().serve_openapi(config_path="tools.yaml", host="0.0.0.0", port=8000)

# From a pre-built registry
from toolregistry import ToolRegistry
registry = ToolRegistry()
# ... register tools ...
App().serve_openapi(registry=registry, port=9000)
```

### Via `OpenAPIAdapter` directly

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

adapter = OpenAPIAdapter(
    route_table,
    title="My Tool Server",
    version="1.0.0",
    tokens=["secret-token"],   # optional Bearer auth
)
adapter.run(host="0.0.0.0", port=8000)
```

### One-shot classmethod

```python
from toolregistry_server.adapters.openapi import OpenAPIAdapter

OpenAPIAdapter.create_and_run(
    route_table,
    host="0.0.0.0",
    port=8000,
    tokens_path="/etc/myapp/tokens.txt",
)
```

## Endpoint Structure

Each tool is exposed as a POST endpoint at its route path:

```
POST /{namespace}/{tool_name}
```

For example, a tool `evaluate` in namespace `calculator` becomes:

```
POST /calculator/evaluate
```

### Private addresses

A spec URL that resolves to a loopback, link-local or private address is
refused before it is fetched. The base URL the tools use — `servers[0]` or the
configured `base_url` — is validated before each request, and a redirect is
refused by default because the next hop cannot be validated
(`follow_redirects=False`). Allow a local or private API per source:

```yaml
tools:
  - type: openapi
    url: http://127.0.0.1:8000/openapi.json
    namespace: local_api
    allow_private_hosts: true
```

The same flag is accepted by `load_openapi_spec(..., allow_private_hosts=True)`, `validate_spec_url()` and `HttpClientConfig` for callers that build the client themselves. See [Configuration](../guides/configuration.md#private-addresses).

### Spec loading and refresh

An OpenAPI source loads its document when the source is registered.
`SourceManager.refresh(ref)` re-reads that document later without
re-registering the source: the stored `spec_url` is fetched with its ETag, and
a `304` changes nothing — no `last_refreshed_at` bump, no route rebuild, no
renames. A changed document is diffed against the live tools, so an added path
appears, a removed path disappears, a tool whose definition did not change
keeps its state, and a tool an operator disabled by hand stays disabled. A
source registered from a local file has no ETag; the file is re-read on every
refresh. Refreshed tools pass the same post-registration steps as a config
reload: namespace tags, the deployment profile and `tool_metadata` are applied,
and a tool whose spec `pattern` the regex guard cannot compile is dropped and
reported in the diff.

The base URL follows the document within the limit core enforces: a moved
`servers[0]` is adopted only when the stored base URL came from the document (a
configured `base_url` is kept), only that adopted candidate is checked against
the outbound address policy, and adoption rebuilds every tool wrapper, which
the diff reports as `base_url_changed` rather than as updates. Every fetch
re-validates the spec URL before I/O, so a source whose URL now resolves to a
refused address fails with the registry and the last good document intact.

The gateway exposes the operation as `POST /admin/ext/gateway/sources/<id>/refresh` when the admin frontend uses its default mount,
which returns the diff, and as a **Refresh spec** action on an OpenAPI source
row. A route refresh — `RouteTable.refresh()`, `refresh_all()`, and the
`last_refreshed_at` field on `/tools` — only rebuilds routes from the tools
already in the registry.

The source's `allow_private_hosts` reaches every check: the spec URL is
validated before it is fetched, and the client validates the base URL it
actually uses (`servers[0]` or the configured `base_url`) before each request.

### Request Format

Parameters are passed as a JSON body:

```bash
curl -X POST http://localhost:8000/calculator/evaluate \
  -H "Content-Type: application/json" \
  -d '{"expression": "2 + 3 * 4"}'
```

### Response Format

```json
{"result": 14}
```

### Execution progress over SSE

A tool `POST` normally returns JSON. To observe execution, send `Accept: text/event-stream` with the same JSON request:

```bash
curl -N -X POST http://localhost:8000/calculator/evaluate \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -d '{"expression": "2 + 3 * 4"}'
```

The stream can contain `progress` and `result` events, a `gap` event reporting how many events were dropped, and exactly one terminal `final` or `error` event. The observation queue holds 64 entries, not a byte budget; partial results are not durable or lossless. Requests without the SSE `Accept` header keep the existing JSON behavior.

Disconnecting cancels the route task and requests cooperative `_ctx` cancellation. A synchronous tool that cannot be killed keeps its worker and concurrency slot until it returns. Authentication, authorization, per-client limits and timeout policy are unchanged.

## Tools Metadata Endpoint

`GET /tools` returns all available tools with their schemas:

```bash
curl http://localhost:8000/tools
```

Each tool entry includes `schema_hash` (SHA-256 fingerprint of the tool's parameter schema) and `last_refreshed_at` (ISO 8601 timestamp of the last schema refresh) when available. These fields enable clients to detect schema changes without re-fetching full tool definitions.

## Real-time Events

`GET /events` provides a Server-Sent Events (SSE) stream of tool change events:

```bash
curl -N http://localhost:8000/events
```

Events are emitted when tools are registered, unregistered, enabled, or disabled. Each event contains the tool name and event type as JSON.

## HTTP Backend

The standalone `openapi` command and the gateway's OpenAPI frontend serve on
the vendored `httpserver` and need no third-party server package:

| Command | Backend | Server | Third-party server packages |
|---|---|---|---|
| `openapi` | `httpserver` (only) | vendored `httpserver` | none |
| `gateway` | `httpserver` (only) | vendored `httpserver` | none |

```bash
toolregistry-server openapi --config tools.yaml
toolregistry-server gateway --config tools.yaml --backend httpserver
```

```python
OpenAPIAdapter(route_table)                    # standalone, always httpserver
App().serve_openapi(config_path="tools.yaml")  # same, through the app façade
```

`httpserver` serves the tool routes, the 422 `{"detail": [...]}` envelope,
ETag/`304` behaviour on `/tools` and `/openapi.json`, and `/events` over
Server-Sent Events. The gateway composes this app with MCP streamable HTTP,
legacy SSE, and the optional admin frontend. `--backend` accepts only
`httpserver`; the standalone `openapi` command has no `--backend` and no
`--reload`, and passing `reload=True` to a gateway run is ignored with a warning.

The standalone server and gateway encode tool results with the same helper,
which uses core's `ToolResultJSONEncoder`: a `bytes` result is base64, and
non-finite floats and `Decimal` values (`NaN`, `Infinity`) become `null`
instead of a bare `NaN` or the string `"NaN"`.

### Request body limit

The standalone server and gateway share `--max-body-size` (default `1048576`, one MiB):

```bash
toolregistry-server openapi --config tools.yaml --max-body-size 4194304
```

```python
OpenAPIAdapter(route_table, max_body_size=4 * 1024 * 1024)
```

The value must be a positive integer: the CLI rejects zero or a negative value at parse time, and `OpenAPIAdapter` raises `ValueError`. A body over the limit returns HTTP `413` with a JSON `{"detail": "Request body too large"}` envelope on both serving paths.

For a parseable declared `Content-Length`, the server drains the declared remainder after the rejection, up to a two-second total timeout, so the client can finish its upload and read the `413`. Chunked rejections drain complete HTTP frames through the trailers, subject to the same timeout and the chunked byte budget. A declaration with more than 4300 significant decimal digits exceeds Python's integer-conversion limit. The server rejects it immediately without converting the value or draining an unknown remainder; a reset during a follow-up upload is possible at this boundary.

## Spec-supplied regexes

Proxied OpenAPI tools publish `pattern` and `patternProperties` from the
upstream document. Python's `re` has no timeout, so a schema-supplied
expression can backtrack catastrophically.

Without the optional `regex` extra the server does **not** execute them:
validation uses a copy without `pattern` and `patternProperties`, and an
`additionalProperties: false` at a level that carried patterns is relaxed.
Clients still see the full schema; the upstream API stays the authority for
the format.

Install the extra to enforce them under a bound:

```bash
pip install toolregistry-server[regex]
```

Every match then runs through `regex.search(..., timeout=...)`: 50 ms per
match and 250 ms per request by default. `patternProperties` calls the
matcher once per pattern (to compile it, even for an empty object) and once
per (pattern, key), so 10 patterns over a 200-key object is 2 010 calls
sharing the 250 ms budget. A match or budget timeout answers `500` with
`{"detail": "Tool '<name>' validation timed out"}`; the pattern is never
echoed to the client.

```bash
toolregistry-server openapi --config tools.yaml \
  --regex-timeout 0.05 --regex-budget 0.25
```

```python
OpenAPIAdapter(route_table, regex_timeout=0.05, regex_budget=0.25)
```

`0` disables execution and restores the default behaviour. A negative or
non-numeric bound fails at startup. Installing the extra tightens
validation: a payload that used to pass because its pattern was ignored can
now be rejected, and `additionalProperties` is no longer relaxed.

At load time every `pattern` and `patternProperties` key in a newly
registered source is compiled. By default only the tools whose own schema
contains an invalid pattern are dropped — each with an error log naming the
tool, the schema path and the pattern — and the rest of the source stays
registered; the source counts as failed only when no tool survives.
`--strict-spec-regex` restores all-or-nothing behaviour: every tool from
the source is removed and startup aborts.

## Authentication

Pass Bearer tokens via a file or `API_BEARER_TOKEN` env var:

```python
from toolregistry_server.adapters.openapi import OpenAPIAdapter
from toolregistry_server.auth import load_tokens

tokens = load_tokens(tokens_path="/etc/myapp/tokens.txt")
adapter = OpenAPIAdapter(route_table, tokens=tokens or None)
adapter.run(host="0.0.0.0", port=8000)
```

```bash
# CLI
toolregistry-server openapi --config tools.yaml --tokens tokens.txt
```

## Disabled Tools

When a tool is disabled at runtime, its endpoint returns `503 Service Unavailable`:

```json
{"detail": "Tool 'calculator_evaluate' is currently disabled"}
```

Disabled tools are also excluded from the dynamic OpenAPI schema.

## ETag Caching

The adapter includes `ETagMiddleware` for HTTP caching on `/tools` and `/openapi.json`:

- Each response includes an `ETag` header
- Clients can send `If-None-Match` for conditional requests
- Returns `304 Not Modified` when ETag matches

## Operation Extensions

OpenAPI has no standard slot for execution hints, so the same served hints that MCP emits as `annotations` are exposed as `x-` extensions on each generated operation:

| Extension | Source |
|---|---|
| `x-read-only` | `read_only_hint` |
| `x-destructive` | `destructive_hint` |
| `x-idempotent` | `idempotent_hint` |
| `x-open-world` | `open_world_hint` |
| `x-title` | `ToolMetadata.title` |

Only declared hints appear by default: an operation for a tool that declares nothing keeps its previous shape, and tag-derived values are omitted unless the `RouteTable` enables `emit_derived_execution_hints`. As on the MCP side, tags gate deployment exposure and hints describe a call, so a method-level hint does not change which tools a profile exposes.

## API Reference

See the [OpenAPI API Reference](../reference/api/openapi.md) for detailed documentation.
