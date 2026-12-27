# Environments

`toolregistry_server.environments` provides managed virtual-environment
provisioning, durable generation lifecycle state, the live Core binding
adapter, route admission leases and environment-bound source discovery. The
end-to-end workflow is documented in the
[Managed Environments guide](../../guides/environments.md).

## Modules

| Module | Responsibility |
|--------|----------------|
| `provisioning` | `EnvironmentStore`, `EnvironmentProvisioner`, `ProvisioningRequest`, `StagedEnvironment`, `EnvironmentManifest`, resolver policy, target probe and provisioning errors |
| `models` | Durable `Binding`, `EnvironmentSnapshot`, `Revision`, generation/drain/recovery/GC views and status constants |
| `errors` | Lifecycle, admission, conflict, quarantine, ownership and adapter-sync errors |
| `lifecycle` | `EnvironmentLifecycle`, `EnvironmentLease`, revisions/CAS, draining, rollback, uninstall, recovery and GC |
| `adapter` | `EnvironmentBindingAdapter` protocol, `NullEnvironmentBindingAdapter` and adapter reason constants |
| `binding` | `CoreEnvironmentBindingAdapter` bridging lifecycle revisions to Core registry/engine bindings |
| `discovery` | `EnvironmentDiscovery`, `EnvironmentSourceError`, `discover_environment_source`, `preview_environment_source`, `register_environment_source`, `apply_environment_source_entry` |
| `route` | `RouteAdmissionError`, `admit_environment_binding`, `map_admission_error` |
| `core_api` | Lazy public Core environment API access and feature detection — `core_environment_available`, `require_core_environment`, `open_environment_worker`, `environment_binding_for_tool` |
| `setup` | `read_environment_config`, `attach_environment_integration`, `apply_environment_sources` |

Target discovery and live registration require a Core exposing the public
`toolregistry.environment` API; `core_environment_available()` reports whether
the installed Core provides the required public symbols (the released floor
predates them and the server feature-detects them lazily).

## Constants

| Constant | Value |
|----------|-------|
| `SUPPORTED_RESOLVERS` | `("pip", "uv")` |
| `PROTOCOL_VERSION` (Core) | `1` |
| `MANIFEST_SCHEMA_VERSION` | `1` |
| `STATE_SCHEMA_VERSION` | `1` |
| `ADAPTER_REASON_COMMIT` / `ADAPTER_REASON_ROLLBACK` / `ADAPTER_REASON_UNINSTALL` / `ADAPTER_REASON_RESTART` | `"commit"` / `"rollback"` / `"uninstall"` / `"restart"` |
| `GENERATION_STATUSES` | `staged`, `active`, `draining`, `retired`, `quarantined` |
| `ENVIRONMENT_STAGED` / `ENVIRONMENT_INSTALLED` / `ENVIRONMENT_UNINSTALLED` | `"staged"` / `"installed"` / `"uninstalled"` |
| `REVISION_KINDS` | `("commit", "rollback", "uninstall")` |

## Provisioning

### `EnvironmentStore`

::: toolregistry_server.environments.EnvironmentStore
    options:
        show_source: false

### `EnvironmentProvisioner`

::: toolregistry_server.environments.EnvironmentProvisioner
    options:
        show_source: false

### `ProvisioningRequest`

::: toolregistry_server.environments.ProvisioningRequest
    options:
        show_source: false

### `StagedEnvironment`

::: toolregistry_server.environments.StagedEnvironment
    options:
        show_source: false

### `EnvironmentManifest`

::: toolregistry_server.environments.EnvironmentManifest
    options:
        show_source: false

### Provisioning errors

`ProvisioningError` is the base; subclasses are
`InvalidProvisioningRequest`, `ResolverUnavailableError`, `InstallationError`
(`resolver`, `returncode`, redacted `stdout`/`stderr`) and `ProbeError`.

## Durable lifecycle

### `EnvironmentLifecycle`

::: toolregistry_server.environments.EnvironmentLifecycle
    options:
        show_source: false

### `EnvironmentLease`

::: toolregistry_server.environments.EnvironmentLease
    options:
        show_source: false

### Models

| Model | Fields |
|-------|--------|
| `Binding` | `tool_id`, `environment_id`, `generation_id`, `source_id`, `module`, `interpreter_path`, `qualname`, `schema`, `package_id` |
| `EnvironmentSnapshot` | `environment_id`, `generation_id`, `interpreter_path`, `python_version`, `manifest_path`, `inventory`, `bindings`, `validated_revision`, `validated_at` |
| `Revision` | `revision_id`, `created_at`, `kind`, `parent_revision`, `environment_id`, `generation_id`, `previous_generation_id`, `republished_from`, `environments`; helpers `bindings`, `snapshot_for()`, `binding_for()` |
| `GenerationRef` | `environment_id`, `generation_id` |
| `GenerationView` | `environment_id`, `generation_id`, `status`, `active_leases`, `manifest_path`, `quarantine_reason` |
| `DrainStatus` | `environment_id`, `generation_id`, `status`, `active_leases`, `drained` |
| `RecoveryReport` | `restarted`, `rebuilt_revision`, `orphaned_leases`, `quarantined`, `retired_drains`, `replayed` |
| `GarbageCollectionResult` | `collected`, `preserved`, `errors`, `dry_run` |

### Lifecycle errors

`EnvironmentLifecycleError`; `InvalidBindingError`; `RevisionConflictError`;
`EnvironmentNotFoundError`; `GenerationNotFoundError`; `RevisionNotFoundError`;
`GenerationStateError`; `AdmissionStoppedError`; `GenerationNotActiveError`;
`BindingNotFoundError`; `GenerationQuarantinedError`; `LifecycleStateError`;
`StateOwnershipError`; `LifecycleAdapterError` (`committed=True`).

## Live binding adapter

### `CoreEnvironmentBindingAdapter`

::: toolregistry_server.environments.CoreEnvironmentBindingAdapter
    options:
        show_source: false

### `EnvironmentBindingAdapter` protocol

`apply_revision(revision, previous, *, reason)` is called after each committed
durable transition (outside the state lock) and on restart with the rebuilt
committed revision; an optional `on_generation_state(environment_id,
generation_id, status, *, reason=None)` observer mirrors generation
transitions. `NullEnvironmentBindingAdapter` is the no-op default.

## Route admission

### `RouteAdmissionError`

::: toolregistry_server.environments.RouteAdmissionError
    options:
        show_source: false

### `admit_environment_binding`

::: toolregistry_server.environments.admit_environment_binding
    options:
        show_source: false

### `map_admission_error`

::: toolregistry_server.environments.map_admission_error
    options:
        show_source: false

## Environment-bound source discovery

### `EnvironmentDiscovery`

::: toolregistry_server.environments.EnvironmentDiscovery
    options:
        show_source: false

### `EnvironmentSourceError`

::: toolregistry_server.environments.EnvironmentSourceError
    options:
        show_source: false

### `discover_environment_source`

::: toolregistry_server.environments.discover_environment_source
    options:
        show_source: false

### `preview_environment_source`

::: toolregistry_server.environments.preview_environment_source
    options:
        show_source: false

### `register_environment_source`

::: toolregistry_server.environments.register_environment_source
    options:
        show_source: false

## Startup wiring

### `read_environment_config`

::: toolregistry_server.environments.read_environment_config
    options:
        show_source: false

### `attach_environment_integration`

::: toolregistry_server.environments.attach_environment_integration
    options:
        show_source: false

### `apply_environment_sources`

::: toolregistry_server.environments.apply_environment_sources
    options:
        show_source: false
