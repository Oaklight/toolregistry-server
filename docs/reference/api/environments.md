# 环境

`toolregistry_server.environments` 提供托管虚拟环境置备、持久代生命周期状态、实时
Core 绑定适配器、路由准入租约以及环境绑定来源发现。端到端流程见
[托管环境指南](../../guides/environments.md)。

## 模块

| 模块 | 职责 |
|------|------|
| `provisioning` | `EnvironmentStore`、`EnvironmentProvisioner`、`ProvisioningRequest`、`StagedEnvironment`、`EnvironmentManifest`、解析器策略、目标探测与置备异常 |
| `models` | 持久化 `Binding`、`EnvironmentSnapshot`、`Revision`、代/排空/恢复/GC 视图与状态常量 |
| `errors` | 生命周期、准入、冲突、隔离、所有权与适配器同步异常 |
| `lifecycle` | `EnvironmentLifecycle`、`EnvironmentLease`、修订/CAS、排空、回滚、卸载、恢复与 GC |
| `adapter` | `EnvironmentBindingAdapter` 协议、`NullEnvironmentBindingAdapter` 与适配器原因常量 |
| `binding` | `CoreEnvironmentBindingAdapter`，把生命周期修订桥接到 Core 注册表/引擎绑定 |
| `discovery` | `EnvironmentDiscovery`、`EnvironmentSourceError`、`discover_environment_source`、`preview_environment_source`、`register_environment_source`、`apply_environment_source_entry` |
| `route` | `RouteAdmissionError`、`admit_environment_binding`、`map_admission_error` |
| `core_api` | 惰性访问公开 Core 环境 API 与特性检测 —— `core_environment_available`、`require_core_environment`、`open_environment_worker`、`environment_binding_for_tool` |
| `setup` | `read_environment_config`、`attach_environment_integration`、`apply_environment_sources` |

目标发现与实时注册需要提供公开 `toolregistry.environment` API 的 Core；
`core_environment_available()` 报告已安装的 Core 是否提供所需公开符号（已发布下限早于
这些符号，服务器会惰性做特性检测）。

## 常量

| 常量 | 值 |
|------|----|
| `SUPPORTED_RESOLVERS` | `("pip", "uv")` |
| `PROTOCOL_VERSION`（Core） | `1` |
| `MANIFEST_SCHEMA_VERSION` | `1` |
| `STATE_SCHEMA_VERSION` | `1` |
| `ADAPTER_REASON_COMMIT` / `ADAPTER_REASON_ROLLBACK` / `ADAPTER_REASON_UNINSTALL` / `ADAPTER_REASON_RESTART` | `"commit"` / `"rollback"` / `"uninstall"` / `"restart"` |
| `GENERATION_STATUSES` | `staged`、`active`、`draining`、`retired`、`quarantined` |
| `ENVIRONMENT_STAGED` / `ENVIRONMENT_INSTALLED` / `ENVIRONMENT_UNINSTALLED` | `"staged"` / `"installed"` / `"uninstalled"` |
| `REVISION_KINDS` | `("commit", "rollback", "uninstall")` |

## 置备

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

### 置备异常

`ProvisioningError` 是基类；子类为 `InvalidProvisioningRequest`、
`ResolverUnavailableError`、`InstallationError`（`resolver`、`returncode`、脱敏后的
`stdout`/`stderr`）与 `ProbeError`。

## 持久生命周期

### `EnvironmentLifecycle`

::: toolregistry_server.environments.EnvironmentLifecycle
    options:
        show_source: false

### `EnvironmentLease`

::: toolregistry_server.environments.EnvironmentLease
    options:
        show_source: false

### 模型

| 模型 | 字段 |
|------|------|
| `Binding` | `tool_id`、`environment_id`、`generation_id`、`source_id`、`module`、`interpreter_path`、`qualname`、`schema`、`package_id` |
| `EnvironmentSnapshot` | `environment_id`、`generation_id`、`interpreter_path`、`python_version`、`manifest_path`、`inventory`、`bindings`、`validated_revision`、`validated_at` |
| `Revision` | `revision_id`、`created_at`、`kind`、`parent_revision`、`environment_id`、`generation_id`、`previous_generation_id`、`republished_from`、`environments`；辅助 `bindings`、`snapshot_for()`、`binding_for()` |
| `GenerationRef` | `environment_id`、`generation_id` |
| `GenerationView` | `environment_id`、`generation_id`、`status`、`active_leases`、`manifest_path`、`quarantine_reason` |
| `DrainStatus` | `environment_id`、`generation_id`、`status`、`active_leases`、`drained` |
| `RecoveryReport` | `restarted`、`rebuilt_revision`、`orphaned_leases`、`quarantined`、`retired_drains`、`replayed` |
| `GarbageCollectionResult` | `collected`、`preserved`、`errors`、`dry_run` |

### 生命周期异常

`EnvironmentLifecycleError`；`InvalidBindingError`；`RevisionConflictError`；
`EnvironmentNotFoundError`；`GenerationNotFoundError`；`RevisionNotFoundError`；
`GenerationStateError`；`AdmissionStoppedError`；`GenerationNotActiveError`；
`BindingNotFoundError`；`GenerationQuarantinedError`；`LifecycleStateError`；
`StateOwnershipError`；`LifecycleAdapterError`（`committed=True`）。

## 实时绑定适配器

### `CoreEnvironmentBindingAdapter`

::: toolregistry_server.environments.CoreEnvironmentBindingAdapter
    options:
        show_source: false

### `EnvironmentBindingAdapter` 协议

每次持久状态转换提交后（在状态锁之外）以及重启时以重建的已提交修订调用
`apply_revision(revision, previous, *, reason)`；可选的
`on_generation_state(environment_id, generation_id, status, *, reason=None)` 观察者
用于同步代状态转换。`NullEnvironmentBindingAdapter` 是默认的空操作实现。

## 路由准入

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

## 环境绑定来源发现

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

## 启动接线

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
