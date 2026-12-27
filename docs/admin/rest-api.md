# REST API Reference

The Admin Panel exposes a RESTful API for programmatic access.

## Authentication

When authentication is enabled (remote mode or custom token), include the token in the `Authorization` header:

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8081/api/tools
```

## API Endpoints

### Tools

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/tools` | List all tools with status |
| `GET` | `/api/tools/{name}` | Get single tool details |
| `POST` | `/api/tools/{name}/enable` | Enable a tool |
| `POST` | `/api/tools/{name}/disable` | Disable a tool |
| `GET` | `/api/tools/{name}/permissions` | Evaluate permission policy for a tool |
| `PATCH` | `/api/tools/{name}/metadata` | Update tool metadata (`think_augment`, `defer`) |
| `POST` | `/api/tools/{name}/override` | Override description, title, tags and execution hints |
| `DELETE` | `/api/tools/{name}/override` | Restore the original definition |

### Agent Skills

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/skills` | List discovered skills, roots, and exposed tool names |
| `GET` | `/api/skills/{name}` | Get metadata, instructions, and resources |
| `POST` | `/api/skills/{name}/activate` | Return the activation prompt |
| `GET` | `/api/skills/{name}/resources/{path}` | Read one bundled text resource |

### Namespaces

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/namespaces` | List all namespaces |
| `POST` | `/api/namespaces/{ns}/enable` | Enable all tools in namespace |
| `POST` | `/api/namespaces/{ns}/disable` | Disable all tools in namespace |
| `PATCH` | `/api/namespaces/{ns}/metadata` | Update metadata for all tools in namespace |

### Execution Logs

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/logs` | Get execution logs |
| `GET` | `/api/logs/stats` | Get execution statistics |
| `DELETE` | `/api/logs` | Clear all logs |

### State Management

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/state` | Export current state |
| `POST` | `/api/state` | Import/restore state |

### Configuration

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/config` | Get the loaded configuration, with source secrets masked |
| `PUT` | `/api/config` | Update `mode`, `disabled` or `enabled`, persist when a config file is known, and return the masked result |

Source secrets are never returned in full. In both responses, every `env`,
`headers` and `kwargs` value is `***`, URL userinfo is removed, and a stdio
`command` keeps only its executable — `["mcp-server", "***", "***"]`. Writing
the configuration still stores the real values. A `name_sep` update applies to
the running registry only and returns `{"name_sep": ..., "saved": false}`.

### Managed Environments

All environment routes inherit the admin panel's Host, same-origin/CSRF,
JSON-media-type and auth middleware. Without an attached lifecycle,
`GET /api/environments` returns `200` with `available: false` and
`environment_lifecycle_unbound`; other environment routes return `503`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/environments` | Lifecycle overview, diagnostics, active revision, environments, packages, sources, tools and capabilities |
| `GET` | `/api/environments/packages` | Distribution inventory per generation and aggregated installs |
| `GET` | `/api/environments/sources` | Active bindings grouped by source |
| `GET` | `/api/environments/tools` | Active bindings per tool |
| `GET` | `/api/environments/revisions` | Committed revision history |
| `GET` | `/api/environments/revisions/{revision_id}` | Revision detail |
| `GET` | `/api/environments/recovery` | Restart recovery report and diagnostics |
| `GET` | `/api/environments/{environment_id}` | Environment detail with active snapshot, rollback pins, generations, packages, sources and tools |
| `GET` | `/api/environments/{environment_id}/generations/{generation_id}` | Generation view, manifest/inventory/probe diagnostics, drain status and bindings |
| `GET` | `/api/environments/{environment_id}/generations/{generation_id}/drain` | Drain observation; optional `?wait=<seconds>` (0–300) |
| `POST` | `/api/environments/stage` | Stage a provisioning request without activation (requires admin auth) |
| `POST` | `/api/environments/{environment_id}/commit` | CAS commit of a staged generation and bindings |
| `POST` | `/api/environments/{environment_id}/upgrade` | Stage and commit transactionally (requires admin auth) |
| `POST` | `/api/environments/{environment_id}/rollback` | CAS rollback to a retained rollback pin or `target_generation` |
| `POST` | `/api/environments/{environment_id}/uninstall` | Stop admission and remove active bindings (idempotent) |
| `POST` | `/api/environments/{environment_id}/generations/{generation_id}/quarantine` | Quarantine a generation (`reason` required) |
| `POST` | `/api/environments/{environment_id}/generations/{generation_id}/clear-quarantine` | Revalidate and clear quarantine |
| `POST` | `/api/environments/gc` | `{"dry_run": true}` preview (default) or `{"dry_run": false}` collect |

Environment errors return `{"error": code, "message": ..., "hint": ..., "details": ...}`.
Common codes include `revision_conflict` (409), `admission_stopped` (409),
`generation_not_active` (409), `generation_quarantined` (423),
`binding_not_found` (404), `lifecycle_adapter_error` (502, with
`committed: true`, `revision_id`, `reason`), `probe_failed` /
`installation_failed` / `resolver_unavailable` (422) and
`invalid_provisioning_request` / `invalid_binding` (400). Commit, upgrade and
rollback require `expected_generation` (null when not installed) and accept an
optional `expected_revision`. See the
[Managed Environments guide](../guides/environments.md)
for full request fields, error details and status mapping.

## API Examples

=== "List Tools"

    ```bash
    curl http://localhost:8081/api/tools
    ```

    Response:
    ```json
    {
      "tools": [
        {
          "name": "calculator_add",
          "enabled": true,
          "reason": null,
          "namespace": "calculator"
        }
      ]
    }
    ```

=== "Get Tool Details"

    ```bash
    curl http://localhost:8081/api/tools/calculator_add
    ```

    Response:
    ```json
    {
      "name": "calculator_add",
      "namespace": "calculator",
      "method_name": "add",
      "description": "Add two numbers",
      "enabled": true,
      "reason": null,
      "schema": {
        "type": "function",
        "function": {
          "name": "calculator_add",
          "description": "Add two numbers",
          "parameters": {...}
        }
      }
    }
    ```

=== "Disable Tool"

    ```bash
    curl -X POST http://localhost:8081/api/tools/calculator_add/disable \
      -H "Content-Type: application/json" \
      -d '{"reason": "Under maintenance"}'
    ```

    Response:
    ```json
    {
      "success": true,
      "message": "Tool 'calculator_add' disabled",
      "reason": "Under maintenance"
    }
    ```

=== "Get Logs"

    ```bash
    curl "http://localhost:8081/api/logs?limit=10&status=success"
    ```

    Response:
    ```json
    {
      "entries": [
        {
          "id": "550e8400-e29b-41d4-a716-446655440000",
          "tool_name": "calculator_add",
          "timestamp": "2024-01-15T10:30:00",
          "status": "success",
          "duration_ms": 1.5,
          "arguments": {"a": 1, "b": 2},
          "result": "3",
          "error": null,
          "metadata": {}
        }
      ],
      "count": 1
    }
    ```

=== "Export State"

    ```bash
    curl http://localhost:8081/api/state
    ```

    Response:
    ```json
    {
      "disabled": {
        "calculator_add": "Under maintenance"
      },
      "tools": ["calculator_add", "calculator_subtract"]
    }
    ```

=== "Update Tool Metadata"

    ```bash
    curl -X PATCH http://localhost:8081/api/tools/calculator_add/metadata \
      -H "Content-Type: application/json" \
      -d '{"think_augment": true}'
    ```

    Response:
    ```json
    {
      "success": true,
      "message": "Metadata updated for tool 'calculator_add'",
      "updated": {"think_augment": true}
    }
    ```

=== "Update Namespace Metadata"

    ```bash
    curl -X PATCH http://localhost:8081/api/namespaces/calculator/metadata \
      -H "Content-Type: application/json" \
      -d '{"defer": true}'
    ```

    Response:
    ```json
    {
      "success": true,
      "message": "Metadata updated for namespace 'calculator'",
      "tools_updated": 3,
      "updated": {"defer": true}
    }
    ```
