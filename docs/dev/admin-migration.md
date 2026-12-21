# Admin panel migration: core to toolregistry-server

Status: phase 1 audit (read-only on `toolregistry` and `toolregistry-hub`) and
phase 2 step 1 (copy plus Logs merge). Core is unchanged.

## 1. Core `src/toolregistry/admin/` inventory

Python (7,100 lines):

| File | Lines | Role | Destination |
|---|---:|---|---|
| `__init__.py` | 47 | Re-exports (`AdminServer`, `ADMIN_EXTENSION_API`, `ExecutionLog`, ...) | copied; re-exports `ExecutionLog*` from core |
| `server.py` | 655 | `AdminServer` / `AdminApp` / `AdminInfo`, listener, TLS, lifecycle | moves |
| `handlers.py` | 2109 | All `/api/*` routes, CORS, host/CSRF guards, auth hook | moves |
| `auth.py` | 481 | `TokenAuth`, `SessionCookie`, `AuthFailureLimiter` | moves |
| `extensions.py` | 607 | Extension contract v1 (`ADMIN_EXTENSION_API`, `AdminContext`) | moves |
| `registration.py` | 975 | Source preview/registration (OpenAPI, MCP) for the Sources tab | moves |
| `source_hook.py` | 126 | `SourcePersistenceHook`, `SourceChange` protocol | moves |
| `metrics.py` | 118 | `RequestMetrics` for the panel's own HTTP | moves |
| `static.py` | 128 | Asset and shell loading via `importlib.resources` | moves |
| `execution_log.py` | 560 | `ExecutionLog`, `ExecutionLogEntry`, `ExecutionStatus`, `warning_collector` | **STAYS in core** |

UI (12,700 lines): `admin.html` 605; `css/base.css` 286, `css/components.css`
2378; `js/core/` api 286, auth 283, extensions 276, i18n 622, init 38, state
17, theme 75, ui 91; `js/components/overlay.js` 92; `js/tabs/` logs 144,
permissions 69, register 491, schema 117, skills 181, sources 360, state 221,
tools 961. All move.

## 2. Core modules outside `admin/` that import admin

| Module | Imports | Needs to stay in core? |
|---|---|---|
| `__init__.py` | `AdminServer`, `ADMIN_EXTENSION_API`, `ExecutionLog`, `ExecutionLogEntry`, ... (lines 1-9, 71-84) | admin exports leave; `ExecutionLog*` stay |
| `_mixins/logging.py` | `ExecutionLog` | yes |
| `tool_registry.py` | `ExecutionStatus` (4x), `ExecutionLogEntry`, `warning_collector` (7x) | yes |
| `_mixins/admin.py` | `AdminServer`, `AdminInfo`, ... defines `enable_admin` / `disable_admin` / `get_admin_info` | decision D1 |
| `_mixins/__init__.py`, `tool_registry.py:66,159` | `AdminMixin` | follows D1 |

`metrics.py`, `registration.py`, `source_hook.py`, `extensions.py` are imported
only from inside `admin/`. Nothing else in core depends on them. Comment-only
mentions of "admin" elsewhere (`_http.py`, `_netpolicy.py`, `skills/_store.py`,
`integrations/openapi/integration.py`, `_mixins/skills.py`) are not imports.

Admin code imports these core internals, which therefore stay importable from
`toolregistry`: `_vendor.httpserver`, `utils` (`ToolResultJSONEncoder`,
`HttpClientConfig`, `OpenAPIPathError`), `permissions`, `config`, `skills`,
`tool.ToolTag`, `llm.tool_calls.API_FORMATS`, `_netpolicy`, `_names`,
`_async_runtime`, `integrations.openapi.{utils,integration}`,
`integrations.mcp.client`. Several are private (`_netpolicy`, `_names`,
`_async_runtime`, `_operation_id`); see D3.

## 3. Does ExecutionLog stay in core?

Yes. `ExecutionLoggingMixin` (`enable_logging`, `get_execution_log`) is part of
`ToolRegistry`, and `tool_registry.py` writes entries on every execution path
and wraps calls in `warning_collector`. `toolregistry_server/isolation.py` and
server tests also create entries. It is a registry feature with no HTTP or UI
dependency (stdlib only). Only its location, `toolregistry.admin.execution_log`,
is a misnomer. Moving the file to e.g. `toolregistry/execution_log.py` with a
re-export from `toolregistry.admin` is an open decision (D2). This step imports
it from its current path.

## 4. External callers

toolregistry-server (before this change):
- `gateway/admin.py`: `AdminServer`, `SourcePersistenceError`, extension import check. Now points at `toolregistry_server.admin`.
- `ext/gateway/extension.py`, `panel_logs.py`: contract v1 duck-typed, no import of admin classes.
- `isolation.py:675`: `ExecutionLogEntry`, `ExecutionStatus` (stays core).
- tests: `test_gateway_admin.py`, `test_gateway_panel.py`, `test_gateway_admin_host.py` (use core `AdminServer`), `test_gateway_keys.py`, `test_key_enforcement.py`, `test_isolation.py` (`ExecutionStatus`).

toolregistry-hub:
- `server/app.py:43-50`: `registry.enable_admin(host=, port=)` behind `--admin-port`.
- `server/admin_cli.py:209-240`: `registry.enable_admin(...)` with `GatewayAdminExtension` and `BoardAdminExtension`.
- `board/admin.py`: `BoardAdminExtension` follows contract v1 (duck-typed).
- `tests/test_board_admin_ui_contract.py`: imports `toolregistry.admin.ADMIN_EXTENSION_API`, `toolregistry.admin.extensions.prepare_extensions`, and reads `resources.files("toolregistry.admin")` assets (css/base.css etc.). These break when core drops the panel.

core examples: `examples/admin_demo.py` uses `enable_admin`.

## 5. Core tests

Move (copied into `tests/` here, import paths rewritten, 386 pass): `test_admin_auth_limiter` (262), `test_admin_extensions` (504), `test_admin_js` (907), `test_admin_registration` (1352), `test_admin_server` (2571), `test_admin_skills` (199), `test_admin_source_hook` (310), `test_admin_theme` (181), `test_admin_trusted_proxies` (206), `test_admin_typography` (117), `test_session_cookie` (149).
Stay: `test_execution_log` (826), and the `ExecutionStatus` use in `test_tool_registry.py:904`.
Split: `test_openapi_path_security.py` imports `toolregistry.admin.registration` (lines 14, 147); its admin-specific cases move with `registration.py`.
`test_admin_server.py::TestToolRegistryAdminIntegration` tests core's `enable_admin` and asserts core's `AdminInfo`; kept as is until D1.
Core's autouse DNS stub (`conftest._stub_outbound_dns`) was ported as the opt-in `stub_outbound_dns` fixture.

## 6. Duplicated tabs

### Logs (merged in this change)
| | Core `/api/logs` (before) | Gateway `/ext/gateway/logs` |
|---|---|---|
| Filters | tool, status, has_warnings, limit | tool, status, **outcome (ok/error/busy/denied)**, has_warnings, **key_id, key_label, since, until**, limit |
| Stats | global, unfiltered | computed from the same filtered entries; adds `by_key` |
| Row | expandable: arguments, result, warnings, error, exception, traceback | table only, principal column |
| Extra | clear logs (DELETE), localised messages | none |

Result: `admin/log_query.py` (moved from `ext/gateway/panel_logs.py`) now backs
the built-in `/api/logs` and `/api/logs/stats`. The core Logs tab gained outcome,
key id, key label, since/until filters and a Principal column; the Gateway Logs
tab is removed from `main.js`. `/ext/gateway/logs*` routes stay for contract
compatibility (they use the same module). Entries in `/api/logs` now include
`principal` and an ISO `timestamp`.

### Sources (NOT merged yet)
| | Core Sources tab | Gateway Sources tab |
|---|---|---|
| Data | tool-derived groups by (kind, detail, namespace) plus hook records via `SourcePersistenceHook` | declarations from `SourceManager` |
| Actions | preview and register OpenAPI/MCP, enable/disable namespace, jump to tools, filters | add/edit/replace/remove declaration, retry, refresh, test connection, test unsaved declaration, list source tools, OAuth authorize + callback |
| Secrets | URL userinfo redacted | secret fields merged and restored on edit |

Both already reach one backing store through `SourceManagerHook`. Proposed
merge: keep the core card list as the single view, join gateway declarations
by record id (the hook's `source_status`), and move add/edit/test/retry/refresh/
authorize into card actions and the register dialog. The `/ext/gateway/sources*`
endpoints and `panel_sources.py` are reusable unchanged.

### Tools (NOT merged yet)
| | Core Tools tab | Gateway Tools tab |
|---|---|---|
| List | namespace groups, enable/disable per tool and namespace, tags, permissions, think/defer flags, overrides, discovery card, filters | flat table from the route table |
| Detail | modal with metadata, overrides | served schema and execution hints |
| Call | none | **call tool** form with schema skeleton, dangerous-tag refusal, validation |

Proposed merge: add the call form and served-schema block to the core detail
modal; drop the Gateway table. `panel_tools.py` (`tool_detail`, `call_tool`) is
reusable.

## 7. Open decisions

- D1: what `enable_admin` / `disable_admin` / `get_admin_info` do in core after the move: (a) remove, hub calls server instead; (b) keep as a lazy shim that imports `toolregistry_server.admin` and raises a clear ImportError without it; (c) keep core's copy for one deprecation cycle. Recommendation: (b), then (a) one minor release later.
- D2: move `execution_log.py` out of `toolregistry.admin` (recommended: `toolregistry/execution_log.py`, keep a re-export).
- D3: server's admin imports private core modules (`_netpolicy`, `_names`, `_async_runtime`, `_operation_id`); either promote them to public API or accept the coupling with the version floor.
- D4: version floors and release order: core release (removal) must follow a server release that ships `toolregistry_server.admin`; hub tests need new import paths.
- D5: the vendored `httpserver.py` is now duplicated in both packages (identical today, 2951 lines); core may drop its copy only if nothing else uses it.
- D6: the two drift-prone copies of the admin code exist until core removes its own.
