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

## 7. Decisions taken (supersede section 7 of the first audit)

1. Final state has no second admin copy. Core keeps only `ExecutionLog`, `ExecutionLogEntry`, `ExecutionStatus`, `warning_collector`, in a new top-level `toolregistry/execution_log.py`. `toolregistry.ExecutionLog` stays public. Core's `enable_admin` becomes a lazy shim.
2. Core makes `qualified_tool_name` and `AsyncRuntime` public.
3. Server imports the outbound policy from `toolregistry.netpolicy`.
4. Core's vendored `httpserver.py` goes away with admin. Server uses only `toolregistry_server._vendor.httpserver`.

## 8. Core-side change list (to apply in `toolregistry`; not done here)

### Delete
- `src/toolregistry/admin/` entirely, except what moves to `execution_log.py`: `__init__.py`, `auth.py`, `extensions.py`, `handlers.py`, `metrics.py`, `registration.py`, `server.py`, `source_hook.py`, `static.py`, `admin.html`, `css/`, `js/`.
- `src/toolregistry/_vendor/httpserver.py` and its entry in `_vendor/zerodep.lock.json`. Check first: the only non-admin hit for `httpserver` in `src` is a comment in `_vendor/httpclient.py:3742`; the only test hit is the admin test `test_admin_trusted_proxies.py`. Nothing else imports it.
- Tests that move to server (already copied here): `test_admin_auth_limiter`, `test_admin_extensions`, `test_admin_js`, `test_admin_registration`, `test_admin_server`, `test_admin_skills`, `test_admin_source_hook`, `test_admin_theme`, `test_admin_trusted_proxies`, `test_admin_typography`, `test_session_cookie`.
- `examples/admin_demo.py` (or rewrite against `toolregistry_server.admin`).
- Core docs for the panel in the `docs_en`/`docs_zh` worktrees (`docs/admin/*`, mentions of `enable_admin`) move to the server docs. Changelog entry in both languages.

### Add
- `src/toolregistry/execution_log.py`: the content of `admin/execution_log.py` unchanged (stdlib only).
- Public names, exported from `toolregistry/__init__.py` and listed in `__all__`. These are the exact paths the server code assumes (see `src/toolregistry_server/admin/_core_api.py`, which falls back to the private modules until core ships them):
  - `toolregistry.qualified_tool_name` (today `toolregistry._names.qualified_tool_name`)
  - `toolregistry.AsyncRuntime` (today `toolregistry._async_runtime.AsyncRuntime`)
  - `toolregistry.integrations.openapi.operation_id` (today private `_operation_id` in `integrations/openapi/integration.py`). This one was not in the decision list; the registration code calls it, so core needs to export it or the server keeps a private import. Needs confirmation.
- `toolregistry.netpolicy` already exports every name the server uses: `PrivateAddressError`, `UnsafeAddressError`, `validate_outbound_url` (verified in `netpolicy.py` `__all__`).
- Other core modules the server admin imports, all already public paths: `toolregistry.utils` (`ToolResultJSONEncoder`, `HttpClientConfig`, `OpenAPIPathError`), `toolregistry.permissions`, `toolregistry.config`, `toolregistry.skills`, `toolregistry.tool.ToolTag`, `toolregistry.llm.tool_calls.API_FORMATS`, `toolregistry.integrations.openapi.utils`, `toolregistry.integrations.mcp.client.MCPClient`.

### The lazy shim (`_mixins/admin.py`)
Keep `enable_admin`, `disable_admin`, `get_admin_info` with the same signatures. `enable_admin` imports `toolregistry_server.admin.AdminServer` inside the function and raises `ImportError("The admin panel moved to toolregistry-server; install it with: pip install toolregistry-server")` when missing. Type hints become `TYPE_CHECKING`-only `Any`. `AdminMixin` stays in `ToolRegistry`'s bases. Remove `AdminServer`, `AdminInfo`, `AdminExtension`, `ADMIN_EXTENSION_API`, `SourcePersistenceHook`, `TokenAuth`, `SessionCookie` and the other admin names from `toolregistry/__init__.py`; keep `ExecutionLog`, `ExecutionLogEntry`, `ExecutionStatus`, `warning_collector`.
Consequence to confirm: `toolregistry.AdminServer` and friends disappear from the core namespace, a breaking change for any caller that imports them (the server tests did, and are already moved).

### ExecutionLog move: import sites to repoint to `toolregistry.execution_log`
- `_mixins/logging.py`: lines 8 and 52 (`from ..admin import ExecutionLog`).
- `tool_registry.py`: `from .admin import ExecutionStatus` at 1088, 1145, 1409; `from .admin.execution_log import warning_collector` at 1263, 1354, 1514, 2035, 2064, 2135; `from .admin import ExecutionLogEntry` at 1843 (10 sites).
- `__init__.py` lines 1-9 and 83-84.
- Keep `toolregistry.admin.execution_log` only if a compatibility alias is wanted; the decision says no second copy, so drop it.
- Tests: `test_execution_log.py` (lines 595-638) and `test_tool_registry.py:904` change import path; `test_openapi_path_security.py` lines 14 and 147 import `toolregistry.admin.registration` and must move to server.
- Server code and tests that import `toolregistry.admin` for the log (`isolation.py:675`, `test_gateway_keys.py`, `test_key_enforcement.py`, `test_isolation.py`, `test_gateway_panel.py`, `test_admin_*`) can use `toolregistry.ExecutionLogEntry` / `ExecutionStatus` from the top-level package, which works today. Switch them once core ships `toolregistry.execution_log`; until then `toolregistry.admin.execution_log` is the only path.

### Packaging
- `pyproject.toml:111` `[tool.setuptools.package-data] "toolregistry.admin"`: remove. No `MANIFEST.in` exists.
- `pyproject.toml` ruff/ty/complexipy excludes and `vendor-dir = "src/toolregistry/_vendor"` stay (other vendored modules remain).
- Server `pyproject.toml` now ships `toolregistry_server.admin` assets (`admin.html`, `css/*.css`, `js/*.js`, `js/*/*.js`); done here.
- Server version floor: `toolregistry>=0.20.1`. The server works against released core 0.21.0 and core master. Agent Skills exist only on unreleased core master (tag v0.21.0 has no `toolregistry.skills` and no skills mixin), so the skills routes are gated: `GET /api/skills` answers 200 with an empty list and `available: false` (the Skills tab shows an explanatory empty state), and the per-skill routes answer 404. `tests/test_admin_skills.py` is skipped when the registry has no `skill_status`. Once core ships the public names, raise the floor and delete `_core_api.py` fallbacks.

### Hub changes (not done; hub must not be edited from here)
- `src/toolregistry_hub/server/app.py:43-50`: `registry.enable_admin(...)` keeps working through the shim as long as `toolregistry-server` is installed (it already is a hub dependency). Preferably call `toolregistry_server.admin.AdminServer` directly.
- `src/toolregistry_hub/server/admin_cli.py:209-240`: imports `toolregistry_server.ext.gateway.GatewayAdminExtension` and calls `registry.enable_admin(extensions=[...])`; same remark. Its `BoardAdminExtension` is unaffected (contract v1).
- `tests/test_board_admin_ui_contract.py`: lines 32-35 import `toolregistry.admin` and `toolregistry.admin.extensions.prepare_extensions`; lines 85, 160 read `resources.files("toolregistry.admin")`; message at 249. Repoint to `toolregistry_server.admin`. Same applies to the server-side twin `tests/test_gateway_admin_ui_contract.py`, already repointed here.
- Hub's `board/assets` CSS depends on the panel's `css/base.css` tokens, which now ship from `toolregistry_server.admin`.
- Gateway Sources/Tools tabs no longer exist; any hub doc or test that names them needs updating.

## 9. State of the server branch after the merge

- Built-in Sources cards carry the declaration actions (edit, test, retry, refresh spec, authorize, remove, list tools) when the gateway extension is mounted; the editor is a modal with grouped 3-column fields and 36px controls. Code: `admin/js/tabs/declarations.js`.
- Built-in tool detail modal gains the call tester (arguments, confirm, result, dangerous-tag warning).
- Built-in Logs tab has outcome, key id, key label, since/until filters, a Principal column and the "execution logging is not enabled" message.
- Gateway extension keeps only Keys, Clients, Frontends, Tunnel. Its `/ext/gateway/{sources,tools,logs}*` routes stay (the built-in UI calls them), so contract v1 is unchanged.
- `panel_sources.py` and `panel_tools.py` changed in one line each: they take `AsyncRuntime` from `toolregistry_server.admin._core_api`, so one module owns the fallback. `panel_logs.py` became `admin/log_query.py`.
- Design-token CSS and grouped forms from the main checkout were re-applied to `ext/gateway/assets/gateway.css` and `main.js` (Keys, Frontends, Clients, Tunnel).

## 10. `/api/logs` behaviour drift versus core's handler

Intended, listed so release notes can carry it:
- `limit` must be an integer from 1 to 1000; 0, above 1000 or non-numeric is a 400 (core accepted any value and 0 meant none).
- An unknown `status` returns an empty list (core ignored it and returned everything).
- `has_warnings` must be `true` or `false`; anything else is a 400 (core treated unknown text as false).
- `/api/logs/stats` lost `total_added` and `max_entries`, and gained `by_key`, `by_outcome`, and filters (`tool_name`, `status`, `outcome`, `has_warnings`, `key_id`, `key_label`, `since`, `until`) so it matches the filtered table.
- Entries now carry `principal` (`key_id`, `label`), `outcome` and an ISO `timestamp`.
- The UI counts Successful/Errors/Denied/Busy by outcome, because a denied call has status `error` and a busy call status `success`. The per-key breakdown (`by_key`) is returned but not rendered; the key id appears in each row's Principal cell. The warnings filter is a tri-state select (any, with, without).

## 11. Open question: adding sources after the Gateway Sources tab went away

The old Gateway form could POST `/ext/gateway/sources` to add any kind. The new cards only edit (PUT). Adding goes through the built-in Register tab (`/api/sources/register`, then `SourceManagerHook.persist` when a hook is set). Evidence from reading the code, not from a run (未验证):
- Kinds: Register offers openapi, mcp and python, the same three kinds.
- MCP stdio: supported (a `command` string; the hook turns it into a stdio declaration). Needs an authenticated panel; an anonymous panel refuses it (403).
- MCP auth: bearer, basic and free-form headers are supported.
- Gaps against the old form: no transport choice (a URL always becomes streamable-http, so SSE cannot be selected); no `enabled` toggle at creation; no custom-header auth type with a header name (extra headers cover it); no env or args fields (args only inside the command string; whether that string is split the way the old form split it is unchecked); python is `module` plus `object`, the old form took `class`.
- Persistence: the same `SourceManager` through the hook, but only when the panel was started with a source hook; the registration itself happens first and a persist failure is reported as `persisted: false`.
Needs a real add-then-restart check for each kind before the old POST path is considered replaced.
