# Managed Environments

`toolregistry-server` can provision and manage isolated Python virtual
environments, persist versioned tool bindings, and execute environment-bound
tools through Core's target-interpreter workers. Packages installed in one
environment never enter the server process, and packages with conflicting
dependencies can run side by side in separate environments.

The server owns the durable state; Core owns discovery, the worker boundary,
tool registration and PTC. See the Core
[Managed Target Environments](https://toolregistry.readthedocs.io/en/latest/usage/environments/)
guide for the worker protocol, strict JSON value contract and PTC boundary.

## Concepts and identity

| Concept | Meaning |
|---------|---------|
| **Package** | Installed distribution recorded in a generation's manifest inventory |
| **Environment** | Stable execution location (`environment_id`), holding one or more generations |
| **Generation** | Unique immutable build (`generation_id`) with its own venv and manifest |
| **Source** | Module, optional qualified path, explicit selection and environment (`source_id`) |
| **Tool** | One selected callable export of a source (`tool_id`) |

Core's deterministic `compute_source_id()` and `compute_tool_id()` algorithms
are shared with the server. Packages and environments are many-to-many through
generation inventories. A new generation never retargets a queued or active
call: bindings pin the generation snapshot.

### Core requirement

Target discovery and live environment execution require a Core package that
exposes the public `toolregistry.environment` API (the V8 Core seams). The
server keeps its released dependency floor (`toolregistry>=0.23.0,<1.0.0`,
which predates that facade) and feature-detects the public API lazily through
`core_environment_available()`: on a Core without it, discovery and registration
fail with an explicit error naming the missing public API instead of importing
private modules. The environment integration tests skip on the released floor;
a dedicated CI lane runs them against core master (with `codecell` installed for
the PTC test).

## Provisioning and the store

`toolregistry_server.environments` contains the provisioning API:

- `EnvironmentStore(root)` defines the fixed layout
  `<root>/<environment_id>/<generation_id>/venv` plus `manifest.json` in the
  generation directory. Generation directories are created exclusively
  (`exist_ok=False`) and existing directories are never reused or deleted by
  staging.
- `EnvironmentProvisioner(root).provision(request) -> StagedEnvironment`
  stages a validated generation at its final unique path. The generation is
  created with `<base_python> -I -m venv --without-pip`, requirements are
  installed by the selected resolver, and the target interpreter is probed with
  `-I` before the manifest is written atomically. Any failure after the
  generation directory is created removes that directory.
- `StagedEnvironment` exposes `environment_id`, `generation_id`, `venv_path`,
  `interpreter_path` (absolute, venv symlinks preserved), `python_version`,
  `inventory`, `probe`, `staged_path`, `manifest_path` and `to_dict()`.
- `EnvironmentManifest` schema version 1 records identity, status (`"staged"`),
  timestamps, resolver name/version, base interpreter, absolute venv and
  interpreter paths, Python version, the provisioning request fields, the
  canonicalized distribution inventory and target probe evidence.
  `load_manifest(path)` and `load_staged_environment(manifest_path)` re-read
  durable records.

### `ProvisioningRequest`

| Field | Default | Meaning |
|-------|---------|---------|
| `requirements` | `()` | Requirement specifiers or local package paths; empty stages an empty environment |
| `constraints` | `()` | Constraint files passed to the resolver |
| `find_links` | `()` | Local wheelhouse directories or index URLs; offline requests accept only local directories |
| `index_url` | `None` | Primary package index URL (online requests only) |
| `extra_index_urls` | `()` | Additional index URLs |
| `offline` | `False` | Disable index/network access; requirements must come from local packages or `find_links` |
| `no_deps` | `False` | Install requirements without resolving dependencies |
| `resolver` | `"pip"` | `"pip"` baseline or explicit `"uv"` opt-in |
| `resolver_path` | `None` | Explicit resolver executable |
| `base_python` | absolute `sys.executable` | Interpreter used to create the managed venv |
| `environment_id` | generated (`env-<hex>`) | Stable environment identifier |
| `generation_id` | generated (`gen-<hex>`) | Unique generation identifier |
| `probe_imports` | `()` | Modules imported in the target before the staged generation is accepted |
| `install_timeout` | `300.0` | Seconds allowed for the resolver invocation |
| `probe_timeout` | `30.0` | Seconds allowed for the target probe |
| `venv_timeout` | `60.0` | Seconds allowed for venv creation |

Structural validation rejects unsafe IDs, non-finite/non-positive timeouts,
unknown resolvers, requirement entries starting with `-` (positional option
injection), missing local files/directories, and offline requests containing
index URLs or remote (`://`) requirements/constraints/find_links.

### Resolver policy

| Resolver | Invocation | Notes |
|----------|------------|-------|
| `pip` (default) | `pip --isolated --no-input --disable-pip-version-check --python <venv python> install ...` | Baseline; requires pip >= 23.1 for `--python`. Auto-discovery tries `pip` on `PATH` then `sys.executable -m pip` |
| `uv` (explicit) | `uv pip install --python <venv python> ...` | Used only when `resolver="uv"` or an explicit `uv` resolver path is configured |

Both accept `--find-links`, constraints, `--no-deps`, `--index-url` and
`--extra-index-url`. Offline mode passes `--no-index` (and for `uv` also
`--offline` with `UV_OFFLINE=1`). There is **no silent resolver fallback**: a
selected resolver that is missing or too old raises `ResolverUnavailableError`.
Failed installs raise `InstallationError` with resolver, return code and
redacted output tails (URL userinfo is removed); probe failures raise
`ProbeError`; invalid requests raise `InvalidProvisioningRequest`; a failure
after staging begins cleans up the generation directory.

### Target probe

The probe runs the staged interpreter with `-I` and the stdlib-only absolute
`_probe_bootstrap.py` (`{"imports": [...]}` on stdin). The host verifies the
exit code and payload, that `sys.prefix` equals the staged venv (realpath), that
`sys.executable` equals the staged interpreter path, that every requested
import succeeded, and parses the canonicalized distribution inventory. Nothing
is imported into the server process during provisioning.

```python
from toolregistry_server.environments import (
    EnvironmentProvisioner,
    EnvironmentStore,
    ProvisioningRequest,
)

store = EnvironmentStore("/var/lib/toolregistry/environments")
provisioner = EnvironmentProvisioner(store.root)
staged = provisioner.provision(
    ProvisioningRequest(
        requirements=("left==1.0",),
        find_links=("/opt/wheelhouse",),
        offline=True,
        environment_id="env-left",
        generation_id="gen-1",
        probe_imports=("left",),
    ),
)
print(staged.interpreter_path)  # absolute, symlinks preserved
```

## Durable lifecycle

`EnvironmentLifecycle` owns the server-side persisted binding configuration.
Every mutation reloads a single durable state document under an advisory
cross-process file lock, checks compare-and-swap expectations against the
freshly loaded active revision and generation, and writes one atomic
temp+fsync+replace file. The revision snapshot (active environment generations
and bindings) and the active revision pointer commit in one transaction.

- Control state lives in hidden `<root>/.state/state.json` (schema version 1)
  with lock `<root>/.state/state.lock`. V3 `manifest.json` remains the
  immutable staging/validation record; lifecycle state is authoritative for
  activation, draining and quarantine.
- `Binding(tool_id, environment_id, generation_id, source_id, module,
  interpreter_path, qualname=None, schema=None, package_id=None)` describes one
  bound tool. `interpreter_path` must be absolute; `schema` is validated as
  strict JSON; `tool_id` is unique across active environments; bindings for a
  committed generation must match its environment/generation/interpreter path.
- `EnvironmentSnapshot` captures a validated generation (interpreter, Python
  version, manifest path, inventory, bindings, validated revision/time).
  `Revision` is an immutable committed configuration snapshot with
  `revision_id`, `created_at`, `kind` (`commit`, `rollback`, `uninstall`),
  `parent_revision`, environment/generation fields and sorted `environments`
  snapshots; `bindings` flattens active bindings by `tool_id`.

Statuses:

| Value | States |
|-------|--------|
| Generation | `staged`, `active`, `draining`, `retired`, `quarantined` |
| Environment | `staged`, `installed`, `uninstalled` |
| Revision kind | `commit`, `rollback`, `uninstall` |

### `EnvironmentLifecycle`

```python
from toolregistry_server.environments import (
    EnvironmentLifecycle,
    ProvisioningRequest,
)

lifecycle = EnvironmentLifecycle(
    "/var/lib/toolregistry/environments",
    adapter=my_adapter,       # optional; defaults to a no-op adapter
    rollback_retention=2,     # retained superseded snapshots per environment; 0 disables pins
    takeover=False,           # force reconciliation even if the recorded owner pid is alive
)
```

Constructor reconciliation runs automatically: it rebuilds the active revision
from committed snapshots, reconciles ownership and leases, retires completed
drains, quarantines uncertain generations and **never replays work**. Another
live owner pid raises `StateOwnershipError` unless `takeover=True`.
`lifecycle.recovery_report` records `restarted`, `rebuilt_revision`,
`orphaned_leases`, `quarantined`, `retired_drains` and `replayed=False`.
`close()` relinquishes recorded ownership without releasing live leases.

Key operations:

| Method | Behavior |
|--------|----------|
| `stage(request)` | Provision a generation and record it durably as `staged` (no activation) |
| `commit(environment_id, generation_id, bindings, *, expected_generation, expected_revision=None)` | Activate a staged generation and bindings in one CAS transaction; mismatch raises `RevisionConflictError` and leaves active state and staged generation unchanged |
| `upgrade(request, bindings_or_callable, *, expected_generation, expected_revision=None)` | Stage a new generation, then commit transactionally; provisioning or validation failure leaves the active revision intact |
| `rollback(environment_id, *, expected_generation, expected_revision=None, target_generation=None)` | Republish a retained validated snapshot (default most recent unquarantined pin); current generation drains without interruption |
| `uninstall(environment_id, *, expected_generation, expected_revision=None)` | Stop admission immediately, remove active bindings/revision entry, clear rollback pins, drain active leases; idempotent |
| `acquire_lease(environment_id, *, generation_id=None, tool_id=None)` / `admit_tool(tool_id, *, expected_generation=None)` | Atomically resolve and lease the active binding/generation; a different expected generation raises `GenerationNotActiveError` instead of retargeting |
| `EnvironmentLease` | Pins `lease_id`, `environment_id`, `generation_id`, `interpreter_path`, `snapshot`, `bindings`, `binding`, `tool_id`, `acquired_at`; `release()` is idempotent and a context manager is provided |
| `drain_status(environment_id, generation_id)` / `wait_for_drain(..., timeout=None, poll_interval=0.05)` | Observe `status`, `active_leases`, `drained`; waiting never interrupts active leases |
| `quarantine(environment_id, generation_id, reason)` / `clear_quarantine(...)` | Stop admission and protect an uncertain generation from GC; clearing revalidates the manifest/snapshot before restoring active/retired/draining |
| `collect_garbage(*, dry_run=False)` | Preserve active, staged, draining, quarantined, leased, rollback-pinned, cleanup-failed and unknown/staged-build on-disk generations; collect only retired, lease-free, unpinned generations and clean empty uninstalled environment records; `dry_run=True` deletes nothing |
| `active_revision()`, `get_revision(id)`, `list_revisions()`, `active_bindings()`, `bindings_for(environment_id)`, `generation_status(env, gen)`, `environment_status(env)`, `is_quarantined(...)`, `list_environments()` | Read-only inspection |
| `recovery_report`, `close()` | Restart diagnostics and ownership release |

A new generation cannot retarget a queued handle: `admit_tool(...,
expected_generation=old)` raises `GenerationNotActiveError`; uninstalled or
stopped environments raise `AdmissionStoppedError`; quarantined generations
raise `GenerationQuarantinedError`. Active leases are pinned through
activation, rollback and uninstall and are not interrupted.

Errors exported from `toolregistry_server.environments`:
`EnvironmentLifecycleError`, `InvalidBindingError`, `RevisionConflictError`
(`expected_revision`, `current_revision`, `expected_generation`,
`current_generation`), `EnvironmentNotFoundError`, `GenerationNotFoundError`,
`RevisionNotFoundError`, `GenerationStateError`, `AdmissionStoppedError`,
`GenerationNotActiveError` (`expected_generation`, `active_generation`),
`BindingNotFoundError`, `GenerationQuarantinedError` (`environment_id`,
`generation_id`, `reason`), `LifecycleStateError`, `StateOwnershipError`
(`owner_pid`), and `LifecycleAdapterError` (`committed=True`, `revision_id`,
`reason`).

## Admin API: `/api/environments`

All routes are registered by `setup_environment_routes` and inherit the admin
panel's Host allowlist, same-origin/CSRF checks, JSON-only media type, auth and
CORS/frame protections. Manifests are read as JSON; the panel never imports a
target package.

When no `EnvironmentLifecycle` is attached, `GET /api/environments` returns
`200` with `available: false`, error `environment_lifecycle_unbound`, a hint to
attach one, and `capabilities: []`; all other environment routes return `503`
with the same diagnostic. Existing admin routes continue to work.

### Inspection

| Method | Endpoint | Returns |
|--------|----------|---------|
| `GET` | `/api/environments` | Overview: lifecycle summary, recovery report, active revision, revision summaries, environments with manifest/inventory/probe/runtime diagnostics, packages, package generations, active sources, active tools, aggregated diagnostics, capabilities |
| `GET` | `/api/environments/packages` | Distribution inventory per generation and aggregated package installs |
| `GET` | `/api/environments/sources` | Active bindings grouped by source (`source_id`, module/qualname, environment/generation, package id, interpreter, tools, generation status/quarantine diagnostics) |
| `GET` | `/api/environments/tools` | Active bindings per tool (`tool_id`, source/environment/generation, schema, diagnostics, execution status) |
| `GET` | `/api/environments/revisions` | Committed revision history |
| `GET` | `/api/environments/revisions/<int:revision_id>` | Revision detail |
| `GET` | `/api/environments/recovery` | Restart recovery report and diagnostics |
| `GET` | `/api/environments/<environment_id>` | Environment detail: active snapshot, rollback pins, generations, packages, sources, tools |
| `GET` | `/api/environments/<environment_id>/generations/<generation_id>` | Generation view, manifest/inventory/probe diagnostics, drain status, active bindings |
| `GET` | `/api/environments/<environment_id>/generations/<generation_id>/drain` | Immediate drain observation; optional `?wait=<seconds>` (0–300) observes without interrupting leases |

### Actions

| Method | Endpoint | Body / notes |
|--------|----------|--------------|
| `POST` | `/api/environments/stage` | Provisioning request fields (`requirements`, `constraints`, `find_links`, `index_url`, `extra_index_urls`, `offline`, `no_deps`, `resolver`, `resolver_path`, `base_python`, `environment_id`, `generation_id`, `probe_imports`, timeouts); stages without activation |
| `POST` | `/api/environments/<env>/commit` | `generation_id`, `expected_generation` (required, `null` when not installed), optional `expected_revision`, `bindings` (minimal binding objects need `tool_id`, `source_id`, `module`; `environment_id`, `generation_id` and `interpreter_path` fill from the target generation when omitted) |
| `POST` | `/api/environments/<env>/upgrade` | Provisioning fields plus `bindings`, `expected_generation`, optional `expected_revision`; stages and commits transactionally |
| `POST` | `/api/environments/<env>/rollback` | `expected_generation`, optional `expected_revision`, optional `target_generation` from rollback pins |
| `POST` | `/api/environments/<env>/uninstall` | `expected_generation`, optional `expected_revision`; idempotent |
| `POST` | `/api/environments/<env>/generations/<gen>/quarantine` | `reason` required |
| `POST` | `/api/environments/<env>/generations/<gen>/clear-quarantine` | Revalidates before clearing |
| `POST` | `/api/environments/gc` | `{"dry_run": true}` (default) previews; `{"dry_run": false}` collects |

`stage` and `upgrade` run local interpreter, resolver and probe commands and
are refused on an unauthenticated admin panel with `403`
`forbidden_environment_provisioning`.

### Error payloads

Errors return a JSON object with `error` (stable code), `message`, and
optional `hint` / `details`:

```json
{
  "error": "revision_conflict",
  "message": "expected generation 'gen-1' but active generation is 'gen-2'",
  "hint": "Reload current revision/generation from GET /api/environments ...",
  "details": {
    "expected_generation": "gen-1",
    "current_generation": "gen-2"
  }
}
```

| Status | Code | Trigger |
|--------|------|---------|
| 400 | `invalid_request` | Malformed JSON, missing fields, bad `expected_*` or drain wait |
| 400 | `invalid_provisioning_request`, `invalid_binding` | Invalid request/binding field |
| 403 | `forbidden_environment_provisioning` | Unauthenticated stage/upgrade |
| 404 | `environment_not_found`, `generation_not_found`, `revision_not_found`, `binding_not_found` | Unknown resource |
| 409 | `revision_conflict`, `admission_stopped`, `generation_not_active`, `generation_state_error`, `state_ownership` | CAS mismatch, stopped admission, invalid transition, live owner pid |
| 422 | `probe_failed`, `installation_failed`, `resolver_unavailable`, `provisioning_failed` | Provisioning/probe failure; install failures include resolver/returncode/redacted output |
| 423 | `generation_quarantined` | Quarantined generation (`environment_id`, `generation_id`, `reason`) |
| 500 | `lifecycle_state_error` | Corrupt/unreadable durable state |
| 502 | `lifecycle_adapter_error` | Durable transaction committed (`committed: true`, `revision_id`, `reason`) but the live adapter sync failed; durable state changed and needs resync/restart |
| 503 | `environment_lifecycle_unbound` | Lifecycle not attached |

## Admin UI: Environments tab

The admin web UI adds an **Environments** tab (bilingual English/Chinese):

- Lifecycle status banner with adapter/execution wired diagnostics.
- **Stage / Upgrade (Provision)** form: environment/generation ids,
  requirements, constraints, find links, probe imports, index/extra index URLs,
  resolver and resolver path, base python, timeouts, offline/no-deps, expected
  generation/revision and bindings JSON.
- Structured action result/detail panel showing error code, message, hint,
  details and a committed-adapter warning when applicable.
- Recovery report, GC dry-run/collect buttons (with confirmation) and result.
- Environment cards with generations, leases and quarantine diagnostics, plus
  Observe drain, Inspect, Rollback (latest or pin), Uninstall, Quarantine and
  Clear quarantine actions.
- Independent panels for packages/probe diagnostics, active sources, active
  tools and committed revision history.

## Wiring managed environments at runtime

### CLI and configuration

`--environments-root PATH` is accepted by `openapi`, `mcp`, `gateway` and
`local-hub`. It enables the durable environment lifecycle and route lease
admission. The config file can instead declare:

```yaml
environments:
  root: ./environments        # relative paths resolve against the config file directory
  rollback_retention: 2       # default 2; 0 disables rollback pins
  max_workers: 1              # worker capacity hint per generation group (default 1)
  takeover: false             # force reconciliation over another recorded owner pid

environment_sources:
  - environment_id: env-left
    module: left
    selected: [version, add]
    # optional: generation_id, qualname (or object; not both)
```

`read_environment_config()` reads the server-owned `environments` and
`environment_sources` sections alongside the standard `tools` section. When a
root is configured (CLI flag or `environments.root`), `App.prepare_registry()`
attaches the lifecycle and live binding adapter, records them on
`app.environment_lifecycle` / `app.environment_adapter`, and applies
`environment_sources` through `apply_environment_sources()`. Entries already
bound by the active revision with the same source identity and tool set are
idempotent no-ops (restart recovery does not reinstall or upgrade them);
per-entry failures are logged and returned in `app.environment_source_results`
without aborting startup. If `environment_sources` is configured without a
root, a warning is logged and the bound sources are not applied.
`app.close_environment_lifecycle()` relinquishes lifecycle ownership.

`AdminServer(..., environment_lifecycle=...)` and `AdminApp.environment_lifecycle`
accept an explicit lifecycle; when omitted the admin server falls back to the
lifecycle attached to the registry. `GatewayAdapter` forwards the lifecycle to
its admin host and derives it from the route table/registry when not passed
explicitly. `attach_environment_integration(registry, root, ...)` constructs
the lifecycle and adapter directly for embedding.

### Live binding adapter

`CoreEnvironmentBindingAdapter(registry, *, engine=None, root=None,
lifecycle=None, max_workers=1)` implements `EnvironmentBindingAdapter`
(`apply_revision` plus the optional `on_generation_state` observer) using only
the public `toolregistry.environment` API:

- Registers active bindings from persisted binding snapshots with
  `register_discovered_tools(...)` (persisted schema, diagnostics and manifest
  handshake expectations); the server host never imports target packages.
- Rebinds on commit and rollback; unbinds tools dropped from the revision;
  keeps old generation worker groups while draining; removes a group on
  `retired` or `quarantined` and restores it when quarantine is cleared.
- Adopts already-registered matching environment tools on restart (idempotent
  replay) and never replaces or removes embedded tools/sources. Colliding
  environment tool names get an environment-id namespace (and a tool-id suffix
  if still taken).
- Reports `wires_execution = True`, `status()` (wired, class, revision,
  reason, apply count, last error, tools, groups), `bound_tool_names` and
  `bound_bindings`. Admin diagnostics report `execution.wired: true` and omit
  `execution_unbound` when this adapter is attached; a null/no-op adapter
  reports `adapter_unbound` and `execution_unbound`.

### Route admission and execution

`RouteTable` recognizes an environment-bound tool from
`metadata.extra` (`tool_id`, `environment_id`, `generation_id`). For these
routes `execute_route` (and the streaming path) atomically admits before
dispatch:

1. `admit_environment_binding(lifecycle, binding)` calls
   `lifecycle.admit_tool(tool_id, expected_generation=pinned)` to resolve and
   lease the active generation; the lease pins the snapshot for the whole call.
2. The handler runs with Core's V8 `_ctx`/`ExecutionContext` bridging:
   progress and streaming report to the host context, client cancel/disconnect
   and server timeouts request cooperative cancellation, deadlines are mapped,
   and the route is treated as async so the event loop stays responsive.
3. The lease is released only at terminal completion — result, error, timeout,
   cancellation or transport disconnect (including SSE streaming). On timeout
   or cancellation the server requests cooperative cancel and waits up to 2
   seconds for the call to settle before releasing the lease.

Admission failures raise structured errors. OpenAPI responds with JSON
`status_code` and body `{error, detail, message, hint?, details?}`; MCP returns
`isError: true` with text `"<code>: <message> Hint: <hint>"`.

| Code | HTTP | Meaning |
|------|------|---------|
| `environment_lifecycle_unbound` | 503 | No lifecycle configured; start with `--environments-root` or attach one |
| `invalid_environment_binding` | 500 | Environment route missing a stable `tool_id` |
| `generation_quarantined` | 423 | Generation is quarantined |
| `generation_not_active` | 409 | Route pinned to an older generation; never retargeted |
| `binding_not_found` | 404 | Tool has no binding in the active revision |
| `admission_stopped` | 409 | Environment/generation is uninstalled, draining or not active |
| `environment_not_found` | 404 | Unknown environment |
| `invalid_binding` | 400 | Persisted binding malformed |
| `revision_conflict` | 409 | Admission CAS mismatch |
| `lifecycle_adapter_error` | 503 | Committed state could not be synced to live bindings |
| `lifecycle_state_error`, `environment_admission_failed` | 503 | Lifecycle state or admission failure |
| `environment_unknown_outcome` | 503 | Worker lost after dispatch; `outcome_unknown: true`, `replayed: false` |
| `environment_worker_lost` | 503 | Worker lost before dispatch completed; `replayed: false` |
| `environment_capacity_exhausted` | 503 | Core environment worker capacity exhausted |
| `environment_call_error` | 500 | Target callable raised; includes target `exception_type`, `code`, `message`, `path` |
| `environment_worker_error` | 503 | Handshake/protocol/value/other worker boundary failure |

Worker loss is never replayed implicitly: the first call fails with
`environment_unknown_outcome` or `environment_worker_lost`, and the next call
starts a replacement worker on demand.

### Environment-bound source preview and register

`POST /api/sources/preview` and `POST /api/sources/register` branch before the
host Python import path when the payload has a non-empty `environment_id` or
`kind: "environment"`. Discovery runs in the target generation's interpreter
through Core's `EnvironmentWorker` (expected prefix/Python version handshake,
bounded total timeout); the server never imports the target module.

Source payload fields:

| Field | Required | Meaning |
|-------|----------|---------|
| `kind` | Yes | `"python"` with `environment_id`, or `"environment"` |
| `environment_id` | Yes | Managed environment to bind from |
| `module` | Yes | Dotted target module |
| `generation_id` | No | Explicit generation; defaults to the active or uniquely staged generation |
| `object` or `qualname` | No | Qualified attribute path relative to the module (not both) |
| `selected` | No | Explicit list of callable names to keep (all supported callables when omitted) |
| `timeout` | No | Positive total discovery timeout in seconds (handshake + discovery) |

Preview returns tool entries with `name`, `qualname`, `description`,
`supported`, `diagnostics` (including `tool_id`) and `registered`, plus `info`
with `source_id`, `environment_id`, `generation_id`, `interpreter_path`,
`python_version`, `manifest_path` and `distributions`. Unsupported signatures,
annotations and defaults report structured diagnostics before registration and
block selecting an unsupported callable.

Register selects supported callables through Core's `select_tools`, computes
`source_id`/`tool_id`, and persists bindings through the lifecycle: a staged
generation is committed transactionally; adding a source to an already active
generation stages and upgrades a new generation so the active revision is
never mutated out of band. The response includes `persisted: true`,
`persistence: "environment_lifecycle"`, `execution_wired`, `revision`,
`revision_id`, `transition`, `source_id`, `bindings` and `tools`. Environment
persistence is lifecycle-owned, so the source persistence hook is skipped for
these registrations. Unauthenticated panels refuse environment-bound source
requests with `403` (like `python` sources). Without a configured lifecycle
the request fails with a `400` source error naming the missing lifecycle.
`registry_builder.register_python_source()` likewise refuses host import for
environment-bound source objects and requires a lifecycle.

### Programmatic Tool Calling through the server

With `codecell` installed and `registry.ptc.enable()` called, the server's
`programmatic_tool_call` route runs through `execute_route` and Core's
cross-environment PTC path. A PTC program can call environment-bound tools from
multiple environments (including packages with conflicting dependencies);
target environments need no SDK. The strict JSON value boundary applies to
environment-bound calls (codecell tagged values are rejected), while embedded
tools keep the codecell value set. See the Core
[Programmatic Tool Calling](https://toolregistry.readthedocs.io/en/latest/usage/programmatic_tool_calling.md)
docs for limits and error behavior.

### Honest unbound diagnostics

The server reports missing configuration instead of pretending bound tools are
callable:

- No lifecycle attached: admin `GET /api/environments` returns `available:
  false` (`environment_lifecycle_unbound`); detail/action routes return `503`;
  environment-bound route calls fail with `503 environment_lifecycle_unbound`.
- Lifecycle with no-op/null adapter: admin diagnostics include
  `adapter_unbound` and `execution_unbound`, and `lifecycle.execution.wired` is
  `false`.
- Live `CoreEnvironmentBindingAdapter` attached: `lifecycle.execution.wired`
  is `true`, `execution_unbound` is omitted, tool/source rows report
  `execution_wired: true`, and `adapter_status` is included. The Core V8
  public environment API is feature-detected by `core_environment_available()`;
  on a Core without it, discovery and registration fail with an explicit error
  naming the missing public API instead of importing private modules.

## Security notes

- Target modules are discovered and executed only in the target interpreter;
  the server host never imports them (admin manifests are read as JSON).
- Provisioning and upgrade run local interpreter, resolver and probe
  processes and require admin authentication on the admin panel.
- Bindings pin immutable generation snapshots; queued/old handles are never
  retargeted; active leases are not interrupted by commit, rollback or
  uninstall.
- Restart quarantines uncertain generations and orphaned leases; no work is
  replayed.
- Resolver output tails redact URL credentials.

## Related

- [Configuration](configuration.md) — `environments` and
  `environment_sources` config sections
- [REST API Reference](../admin/rest-api.md) — `/api/environments` endpoints
- [Admin Web UI Guide](../admin/web-ui.md) — Environments tab and Add source
- [CLI Reference](../reference/cli/index.md) — `--environments-root`
- [Core: Managed Target Environments](https://toolregistry.readthedocs.io/en/latest/usage/environments/) —
  discovery, worker protocol and PTC boundary
