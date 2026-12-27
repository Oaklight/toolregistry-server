# 托管环境

`toolregistry-server` 可以置备与管理隔离的 Python 虚拟环境、持久化带版本的绑定配置，
并通过 Core 的目标解释器 worker 执行环境绑定工具。安装在一个环境中的包绝不会进入
服务器进程，依赖互相冲突的包也可以在各自独立的环境中并排运行。

服务器负责持久状态；Core 负责发现、worker 边界、工具注册与 PTC。worker 协议、严格
JSON 值契约与 PTC 边界见 Core 的
[托管目标环境](https://toolregistry.readthedocs.io/zh-cn/latest/usage/environments/)
指南。

## 概念与标识

| 概念 | 含义 |
|------|------|
| **包（Package）** | 记录在代清单 inventory 中的已安装发行版 |
| **环境（Environment）** | 稳定的执行位置（`environment_id`），包含一个或多个代 |
| **代（Generation）** | 唯一且不可变的构建（`generation_id`），拥有独立的 venv 与 manifest |
| **来源（Source）** | 模块、可选限定路径、显式选择与环境（`source_id`） |
| **工具（Tool）** | 来源中一个被选中的 callable 导出（`tool_id`） |

服务器的 `compute_source_id()` 与 `compute_tool_id()` 算法与 Core 的确定性算法一致。
包与环境通过代的 inventory 形成多对多关系。新代绝不会把已排队或正在进行的调用重定向
到新代：绑定会固定代快照。

### Core 要求

目标发现与实时环境执行需要提供公开 `toolregistry.environment` API 的 Core 包（V8 Core
接缝）。服务器保持已发布的依赖下限（`toolregistry>=0.23.0,<1.0.0`，早于该门面），并通过
`core_environment_available()` 惰性特性检测公开 API：Core 不含该 API 时，发现与注册会以
指出缺失公开 API 的明确错误失败，而不是导入私有模块。环境集成测试在已发布下限上跳过；
CI 有专门任务针对 core master 运行它们（并为 PTC 测试安装 `codecell`）。

## 置备与存储

`toolregistry_server.environments` 提供置备 API：

- `EnvironmentStore(root)` 定义固定布局
  `<root>/<environment_id>/<generation_id>/venv`，并在代目录中放置
  `manifest.json`。代目录以独占方式创建（`exist_ok=False`），置备过程绝不复用或删除
  已有目录。
- `EnvironmentProvisioner(root).provision(request) -> StagedEnvironment` 在最终唯一
  路径上置备一个已校验的代。该代通过
  `<base_python> -I -m venv --without-pip` 创建，需求由选定解析器安装，并在原子写入
  manifest 之前以 `-I` 在目标解释器中探测。代目录创建后的任何失败都会删除该目录。
- `StagedEnvironment` 暴露 `environment_id`、`generation_id`、`venv_path`、
  `interpreter_path`（绝对路径，保留 venv 符号链接）、`python_version`、
  `inventory`、`probe`、`staged_path`、`manifest_path` 与 `to_dict()`。
- `EnvironmentManifest` schema 版本 1 记录标识、状态（`"staged"`）、时间戳、解析器
  名称/版本、基础解释器、绝对 venv 与解释器路径、Python 版本、置备请求字段、规范化
  发行版 inventory 与目标探测证据。`load_manifest(path)` 与
  `load_staged_environment(manifest_path)` 可重新读取持久记录。

### `ProvisioningRequest`

| 字段 | 默认值 | 含义 |
|------|--------|------|
| `requirements` | `()` | 需求说明符或本地包路径；为空时置备空环境 |
| `constraints` | `()` | 传给解析器的约束文件 |
| `find_links` | `()` | 本地 wheelhouse 目录或索引 URL；离线请求只接受本地目录 |
| `index_url` | `None` | 主包索引 URL（仅在线请求） |
| `extra_index_urls` | `()` | 额外索引 URL |
| `offline` | `False` | 禁用索引/网络访问；需求必须来自本地包或 `find_links` |
| `no_deps` | `False` | 安装需求但不解析依赖 |
| `resolver` | `"pip"` | `"pip"` 基线或显式 `"uv"` |
| `resolver_path` | `None` | 显式解析器可执行文件 |
| `base_python` | 绝对路径 `sys.executable` | 用于创建托管 venv 的解释器 |
| `environment_id` | 生成（`env-<hex>`） | 稳定环境标识 |
| `generation_id` | 生成（`gen-<hex>`） | 唯一代标识 |
| `probe_imports` | `()` | 接受该已置备代前在目标中导入的模块 |
| `install_timeout` | `300.0` | 解析器调用的秒数上限 |
| `probe_timeout` | `30.0` | 目标探测的秒数上限 |
| `venv_timeout` | `60.0` | 创建 venv 的秒数上限 |

结构校验会拒绝不安全的 ID、非有限/非正超时、未知解析器、以 `-` 开头的需求条目
（防止位置参数注入）、缺失的本地文件/目录，以及包含索引 URL 或远程（`://`）需求/
约束/`find_links` 的离线请求。

### 解析器策略

| 解析器 | 调用 | 说明 |
|--------|------|------|
| `pip`（默认） | `pip --isolated --no-input --disable-pip-version-check --python <venv python> install ...` | 基线；使用 `--python` 需要 pip >= 23.1。自动发现先尝试 `PATH` 上的 `pip`，再尝试 `sys.executable -m pip` |
| `uv`（显式） | `uv pip install --python <venv python> ...` | 仅在 `resolver="uv"` 或显式配置 `uv` 解析器路径时使用 |

两者都接受 `--find-links`、约束、`--no-deps`、`--index-url` 与
`--extra-index-url`。离线模式传入 `--no-index`（`uv` 还传入 `--offline` 与
`UV_OFFLINE=1`）。**不会静默回退解析器**：所选解析器缺失或版本过旧会抛出
`ResolverUnavailableError`。安装失败抛出 `InstallationError`，包含解析器、返回码与
脱敏后的输出尾部（移除 URL userinfo）；探测失败抛出 `ProbeError`；非法请求抛出
`InvalidProvisioningRequest`；开始置备后的任何失败都会清理代目录。

### 目标探测

探测以 `-I` 与纯标准库的绝对路径 `_probe_bootstrap.py` 运行已置备解释器（stdin 为
`{"imports": [...]}`）。宿主验证退出码与 payload、`sys.prefix` 等于已置备 venv
（realpath）、`sys.executable` 等于已置备解释器路径、每个请求的导入均成功，并解析
规范化发行版 inventory。置备过程中不会向服务器进程导入任何目标包。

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
print(staged.interpreter_path)  # 绝对路径，保留符号链接
```

## 持久生命周期

`EnvironmentLifecycle` 负责服务器侧持久化的绑定配置。每次变更都会在跨进程咨询文件锁下
重新加载单个持久状态文档，对刚加载的活动修订与代检查 compare-and-swap 期望，并以
temp+fsync+replace 原子写入一个文件。修订快照（活动环境代与绑定）和活动修订指针在
同一事务中提交。

- 控制状态位于隐藏目录 `<root>/.state/state.json`（schema 版本 1），锁文件为
  `<root>/.state/state.lock`。V3 的 `manifest.json` 仍是不可变的置备/校验记录；
  生命周期状态是激活、排空与隔离的权威来源。
- `Binding(tool_id, environment_id, generation_id, source_id, module,
  interpreter_path, qualname=None, schema=None, package_id=None)` 描述一个绑定工具。
  `interpreter_path` 必须是绝对路径；`schema` 按严格 JSON 校验；`tool_id` 在活动
  环境间唯一；已提交代的绑定必须与其环境/代/解释器路径一致。
- `EnvironmentSnapshot` 记录一个已校验的代（解释器、Python 版本、manifest 路径、
  inventory、绑定、校验修订/时间）。`Revision` 是不可变的已提交配置快照，包含
  `revision_id`、`created_at`、`kind`（`commit`、`rollback`、`uninstall`）、
  `parent_revision`、环境/代字段与排序后的 `environments` 快照；`bindings` 按
  `tool_id` 展平活动绑定。

状态：

| 值 | 状态 |
|----|------|
| 代 | `staged`、`active`、`draining`、`retired`、`quarantined` |
| 环境 | `staged`、`installed`、`uninstalled` |
| 修订类型 | `commit`、`rollback`、`uninstall` |

### `EnvironmentLifecycle`

```python
from toolregistry_server.environments import (
    EnvironmentLifecycle,
    ProvisioningRequest,
)

lifecycle = EnvironmentLifecycle(
    "/var/lib/toolregistry/environments",
    adapter=my_adapter,       # 可选；默认使用空操作适配器
    rollback_retention=2,     # 每个环境保留的被取代快照数；0 禁用回滚固定
    takeover=False,           # 即使记录的属主 pid 仍存活也强制协调
)
```

构造时会自动执行协调：从已提交快照重建活动修订，协调所有权与租约，结束已完成的排空，
隔离状态不确定的代，且**绝不重放工作**。若另一个属主 pid 仍存活会抛出
`StateOwnershipError`，除非 `takeover=True`。`lifecycle.recovery_report` 记录
`restarted`、`rebuilt_revision`、`orphaned_leases`、`quarantined`、`retired_drains`
与 `replayed=False`。`close()` 会放弃记录的所有权，但不会释放存活租约。

主要操作：

| 方法 | 行为 |
|------|------|
| `stage(request)` | 置备一个代并持久记录为 `staged`（不激活） |
| `commit(environment_id, generation_id, bindings, *, expected_generation, expected_revision=None)` | 在单个 CAS 事务中激活已置备的代与绑定；不匹配抛出 `RevisionConflictError`，活动状态与已置备代保持不变 |
| `upgrade(request, bindings_or_callable, *, expected_generation, expected_revision=None)` | 先置备新代，再事务性提交；置备或校验失败不会改动活动修订 |
| `rollback(environment_id, *, expected_generation, expected_revision=None, target_generation=None)` | 重新发布保留的已校验快照（默认最近一个未隔离的回滚固定）；当前代在不中断调用的情况下排空 |
| `uninstall(environment_id, *, expected_generation, expected_revision=None)` | 立即停止准入，移除活动绑定/修订条目，清除回滚固定，排空活动租约；幂等 |
| `acquire_lease(environment_id, *, generation_id=None, tool_id=None)` / `admit_tool(tool_id, *, expected_generation=None)` | 原子解析并租用活动绑定/代；不同的期望代会抛出 `GenerationNotActiveError`，而不是重定向 |
| `EnvironmentLease` | 固定 `lease_id`、`environment_id`、`generation_id`、`interpreter_path`、`snapshot`、`bindings`、`binding`、`tool_id`、`acquired_at`；`release()` 幂等，并支持上下文管理器 |
| `drain_status(environment_id, generation_id)` / `wait_for_drain(..., timeout=None, poll_interval=0.05)` | 观察 `status`、`active_leases`、`drained`；等待绝不中断活动租约 |
| `quarantine(environment_id, generation_id, reason)` / `clear_quarantine(...)` | 停止准入并保护状态不确定的代不被 GC；清除前会重新校验 manifest/快照，再恢复 active/retired/draining |
| `collect_garbage(*, dry_run=False)` | 保留活动、已置备、排空中、已隔离、有租约、被回滚固定、清理失败以及磁盘上未知/staged 构建的代；只回收已 retired、无租约且未被固定的代，并清理空的已卸载环境记录；`dry_run=True` 不删除任何内容 |
| `active_revision()`、`get_revision(id)`、`list_revisions()`、`active_bindings()`、`bindings_for(environment_id)`、`generation_status(env, gen)`、`environment_status(env)`、`is_quarantined(...)`、`list_environments()` | 只读检查 |
| `recovery_report`、`close()` | 重启诊断与所有权释放 |

新代无法重定向已排队句柄：`admit_tool(..., expected_generation=old)` 抛出
`GenerationNotActiveError`；已卸载或已停止的环境抛出 `AdmissionStoppedError`；已隔离
代抛出 `GenerationQuarantinedError`。活动租约在激活、回滚与卸载期间保持固定，不会被
中断。

`toolregistry_server.environments` 导出的异常：`EnvironmentLifecycleError`、
`InvalidBindingError`、`RevisionConflictError`（`expected_revision`、
`current_revision`、`expected_generation`、`current_generation`）、
`EnvironmentNotFoundError`、`GenerationNotFoundError`、`RevisionNotFoundError`、
`GenerationStateError`、`AdmissionStoppedError`、`GenerationNotActiveError`
（`expected_generation`、`active_generation`）、`BindingNotFoundError`、
`GenerationQuarantinedError`（`environment_id`、`generation_id`、`reason`）、
`LifecycleStateError`、`StateOwnershipError`（`owner_pid`）以及
`LifecycleAdapterError`（`committed=True`、`revision_id`、`reason`）。

## 管理 API：`/api/environments`

所有路由由 `setup_environment_routes` 注册，并继承管理面板的 Host 白名单、同源/CSRF
检查、仅 JSON 媒体类型、鉴权以及 CORS/frame 保护。manifest 只按 JSON 读取；面板绝不
导入目标包。

未挂载 `EnvironmentLifecycle` 时，`GET /api/environments` 返回 `200`，其中
`available: false`、错误码 `environment_lifecycle_unbound`、附带挂载提示，并返回
`capabilities: []`；其余环境路由返回 `503` 与同一诊断。现有管理路由继续正常工作。

### 检查类接口

| 方法 | 端点 | 返回 |
|------|------|------|
| `GET` | `/api/environments` | 概览：生命周期摘要、恢复报告、活动修订、修订摘要、带 manifest/inventory/probe/运行时诊断的环境、包、包代、活动来源、活动工具、聚合诊断、能力 |
| `GET` | `/api/environments/packages` | 每个代的发行版 inventory 与聚合的包安装记录 |
| `GET` | `/api/environments/sources` | 按来源分组的活动绑定（`source_id`、module/qualname、环境/代、package id、解释器、工具、代状态/隔离诊断） |
| `GET` | `/api/environments/tools` | 每个工具的活动绑定（`tool_id`、来源/环境/代、schema、诊断、执行状态） |
| `GET` | `/api/environments/revisions` | 已提交修订历史 |
| `GET` | `/api/environments/revisions/<int:revision_id>` | 修订详情 |
| `GET` | `/api/environments/recovery` | 重启恢复报告与诊断 |
| `GET` | `/api/environments/<environment_id>` | 环境详情：活动快照、回滚固定、代、包、来源、工具 |
| `GET` | `/api/environments/<environment_id>/generations/<generation_id>` | 代视图、manifest/inventory/probe 诊断、排空状态、活动绑定 |
| `GET` | `/api/environments/<environment_id>/generations/<generation_id>/drain` | 立即排空观察；可选 `?wait=<秒>`（0–300）在不中断租约的前提下观察 |

### 操作类接口

| 方法 | 端点 | 请求体 / 说明 |
|------|------|----------------|
| `POST` | `/api/environments/stage` | 置备请求字段（`requirements`、`constraints`、`find_links`、`index_url`、`extra_index_urls`、`offline`、`no_deps`、`resolver`、`resolver_path`、`base_python`、`environment_id`、`generation_id`、`probe_imports`、超时）；只置备不激活 |
| `POST` | `/api/environments/<env>/commit` | `generation_id`、`expected_generation`（必需，未安装时为 `null`）、可选 `expected_revision`、`bindings`（最小绑定对象需要 `tool_id`、`source_id`、`module`；省略的 `environment_id`、`generation_id` 与 `interpreter_path` 从目标代替补） |
| `POST` | `/api/environments/<env>/upgrade` | 置备字段加上 `bindings`、`expected_generation`、可选 `expected_revision`；事务性置备并提交 |
| `POST` | `/api/environments/<env>/rollback` | `expected_generation`、可选 `expected_revision`、可选来自回滚固定的 `target_generation` |
| `POST` | `/api/environments/<env>/uninstall` | `expected_generation`、可选 `expected_revision`；幂等 |
| `POST` | `/api/environments/<env>/generations/<gen>/quarantine` | 必须提供 `reason` |
| `POST` | `/api/environments/<env>/generations/<gen>/clear-quarantine` | 清除前重新校验 |
| `POST` | `/api/environments/gc` | `{"dry_run": true}`（默认）预览；`{"dry_run": false}` 执行回收 |

`stage` 与 `upgrade` 会运行本地解释器、解析器与探测命令，在未鉴权的管理面板上会被拒绝，
返回 `403 forbidden_environment_provisioning`。

### 错误响应

错误返回 JSON 对象，包含 `error`（稳定错误码）、`message` 以及可选的 `hint` /
`details`：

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

| 状态码 | 错误码 | 触发场景 |
|--------|--------|----------|
| 400 | `invalid_request` | JSON 格式错误、缺少字段、`expected_*` 或排空等待非法 |
| 400 | `invalid_provisioning_request`、`invalid_binding` | 请求或绑定字段非法 |
| 403 | `forbidden_environment_provisioning` | 未鉴权的 stage/upgrade |
| 404 | `environment_not_found`、`generation_not_found`、`revision_not_found`、`binding_not_found` | 未知资源 |
| 409 | `revision_conflict`、`admission_stopped`、`generation_not_active`、`generation_state_error`、`state_ownership` | CAS 不匹配、准入已停止、非法状态转换、仍存活的属主 pid |
| 422 | `probe_failed`、`installation_failed`、`resolver_unavailable`、`provisioning_failed` | 置备/探测失败；安装失败包含解析器/返回码/脱敏输出 |
| 423 | `generation_quarantined` | 代已隔离（`environment_id`、`generation_id`、`reason`） |
| 500 | `lifecycle_state_error` | 持久状态损坏或不可读 |
| 502 | `lifecycle_adapter_error` | 持久事务已提交（`committed: true`、`revision_id`、`reason`），但实时适配器同步失败；持久状态已改变，需要重新同步或重启 |
| 503 | `environment_lifecycle_unbound` | 未挂载生命周期 |

## 管理界面：环境标签页

管理 Web UI 新增 **环境（Environments）** 标签页（支持英文/中文）：

- 生命周期状态横幅，显示适配器/执行是否已接线诊断。
- **置备/升级（Stage / Upgrade）** 表单：环境/代 id、requirements、constraints、
  find links、探测导入、index/extra index URL、解析器与解析器路径、基础 python、
  超时、offline/no-deps、期望代/修订以及 bindings JSON。
- 结构化操作结果/详情面板，显示错误码、消息、提示、详情，以及适用时的已提交适配器
  警告。
- 恢复报告、GC 预览/回收按钮（带确认）及结果。
- 环境卡片，显示代、租约与隔离诊断，并提供观察排空、检查、回滚（最新或指定固定）、
  卸载、隔离与清除隔离操作。
- 独立面板显示包/探测诊断、活动来源、活动工具与已提交修订历史。

## 在运行期接入托管环境

### 命令行与配置

`openapi`、`mcp`、`gateway` 与 `local-hub` 都接受 `--environments-root PATH`。它启用
持久环境生命周期与路由租约准入。也可以在配置文件中声明：

```yaml
environments:
  root: ./environments        # 相对路径相对于配置文件所在目录解析
  rollback_retention: 2       # 默认 2；0 禁用回滚固定
  max_workers: 1              # 每个代组的 worker 容量提示（默认 1）
  takeover: false             # 强制协调，忽略另一个已记录的属主 pid

environment_sources:
  - environment_id: env-left
    module: left
    selected: [version, add]
    # 可选：generation_id、qualname（或 object；不可同时提供）
```

`read_environment_config()` 在标准 `tools` 段旁读取服务器自有的 `environments` 与
`environment_sources` 段。配置了 root（命令行参数或 `environments.root`）时，
`App.prepare_registry()` 会挂载生命周期与实时绑定适配器，记录到
`app.environment_lifecycle` / `app.environment_adapter`，并通过
`apply_environment_sources()` 应用 `environment_sources`。若活动修订已以相同来源标识
与工具集合绑定某条目，该条目是幂等的空操作（重启恢复不会重新安装或升级它们）；单条
失败会被记录并返回到 `app.environment_source_results`，不会中止启动。若配置了
`environment_sources` 但没有 root，会记录警告且不应用绑定来源。
`app.close_environment_lifecycle()` 放弃生命周期所有权。

`AdminServer(..., environment_lifecycle=...)` 与 `AdminApp.environment_lifecycle` 可
显式接收生命周期；省略时管理服务器回退到注册表上挂载的生命周期。`GatewayAdapter`
把生命周期转发给其管理宿主，未显式传入时会从路由表/注册表推导。
`attach_environment_integration(registry, root, ...)` 可直接为嵌入应用构造生命周期与
适配器。

### 实时绑定适配器

`CoreEnvironmentBindingAdapter(registry, *, engine=None, root=None,
lifecycle=None, max_workers=1)` 实现 `EnvironmentBindingAdapter`
（`apply_revision` 以及可选的 `on_generation_state` 观察者），只使用公开的
`toolregistry.environment` API：

- 从持久绑定快照用 `register_discovered_tools(...)` 注册活动绑定（持久 schema、诊断与
  manifest 握手期望）；服务器宿主绝不导入目标包。
- 在提交与回滚时重新绑定；解绑修订中被移除的工具；在排空期间保留旧代 worker 组；
  在代进入 `retired` 或 `quarantined` 时移除该组，清除隔离时恢复。
- 重启时接管已注册且匹配的环境工具（幂等重放），绝不替换或移除嵌入式工具/来源。
  名称冲突的环境工具会获得基于环境 id 的命名空间（仍冲突时再加 tool-id 后缀）。
- 报告 `wires_execution = True`、`status()`（wired、class、revision、reason、
  apply count、last error、tools、groups）、`bound_tool_names` 与
  `bound_bindings`。挂载此适配器时管理诊断显示 `execution.wired: true` 且不包含
  `execution_unbound`；空操作适配器会报告 `adapter_unbound` 与
  `execution_unbound`。

### 路由准入与执行

`RouteTable` 通过 `metadata.extra`（`tool_id`、`environment_id`、`generation_id`）
识别环境绑定工具。对于这些路由，`execute_route`（以及流式路径）会在派发前原子准入：

1. `admit_environment_binding(lifecycle, binding)` 调用
   `lifecycle.admit_tool(tool_id, expected_generation=pinned)` 解析并租用活动代；
   该租约在整次调用期间固定快照。
2. 处理函数通过 Core V8 的 `_ctx`/`ExecutionContext` 桥接执行：进度与流式输出报告给
   宿主上下文，客户端取消/断开与服务器超时请求协作式取消，截止时间被映射，路由被视为
   异步以保持事件循环响应。
3. 租约只在终态完成时释放——结果、错误、超时、取消或传输断开（包括 SSE 流式）。
   超时或取消时服务器会请求协作式取消，并等待最多 2 秒让调用稳定后再释放租约。

准入失败会抛出结构化错误。OpenAPI 以 JSON `status_code` 和响应体
`{error, detail, message, hint?, details?}` 返回；MCP 返回 `isError: true`，文本为
`"<code>: <message> Hint: <hint>"`。

| 错误码 | HTTP | 含义 |
|--------|------|------|
| `environment_lifecycle_unbound` | 503 | 未配置生命周期；使用 `--environments-root` 启动或挂载一个 |
| `invalid_environment_binding` | 500 | 环境路由缺少稳定的 `tool_id` |
| `generation_quarantined` | 423 | 代已隔离 |
| `generation_not_active` | 409 | 路由固定到较旧的代；绝不重定向 |
| `binding_not_found` | 404 | 工具在活动修订中没有绑定 |
| `admission_stopped` | 409 | 环境/代已卸载、正在排空或未激活 |
| `environment_not_found` | 404 | 未知环境 |
| `invalid_binding` | 400 | 持久绑定格式错误 |
| `revision_conflict` | 409 | 准入 CAS 不匹配 |
| `lifecycle_adapter_error` | 503 | 已提交状态无法同步到实时绑定 |
| `lifecycle_state_error`、`environment_admission_failed` | 503 | 生命周期状态或准入失败 |
| `environment_unknown_outcome` | 503 | 派发后 worker 丢失；`outcome_unknown: true`、`replayed: false` |
| `environment_worker_lost` | 503 | 派发完成前 worker 丢失；`replayed: false` |
| `environment_capacity_exhausted` | 503 | Core 环境 worker 容量耗尽 |
| `environment_call_error` | 500 | 目标 callable 抛出异常；包含目标 `exception_type`、`code`、`message`、`path` |
| `environment_worker_error` | 503 | 握手/协议/值/其他 worker 边界失败 |

worker 丢失绝不隐式重放：首次调用以 `environment_unknown_outcome` 或
`environment_worker_lost` 失败，后续调用按需启动替代 worker。

### 环境绑定来源的预览与注册

当 payload 含非空 `environment_id` 或 `kind: "environment"` 时，`POST /api/sources/preview`
与 `POST /api/sources/register` 会在宿主 Python 导入路径之前分支。发现通过 Core 的
`EnvironmentWorker` 在目标代的解释器中运行（校验期望 prefix/Python 版本握手、有界总
超时）；服务器绝不导入目标模块。

来源 payload 字段：

| 字段 | 必填 | 含义 |
|------|------|------|
| `kind` | 是 | `"python"`（带 `environment_id`）或 `"environment"` |
| `environment_id` | 是 | 要绑定来源的托管环境 |
| `module` | 是 | 点分目标模块 |
| `generation_id` | 否 | 显式代；默认使用活动代或唯一已置备代 |
| `object` 或 `qualname` | 否 | 相对于模块的限定属性路径（不可同时提供） |
| `selected` | 否 | 要保留的显式 callable 名称列表（省略时为所有受支持 callable） |
| `timeout` | 否 | 正的发现总超时秒数（握手 + 发现） |

预览返回工具条目：`name`、`qualname`、`description`、`supported`、`diagnostics`
（含 `tool_id`）与 `registered`；`info` 包含 `source_id`、`environment_id`、
`generation_id`、`interpreter_path`、`python_version`、`manifest_path` 与
`distributions`。不支持的签名、注解与默认值会在注册前给出结构化诊断，并阻止选择不受
支持的 callable。

注册通过 Core 的 `select_tools` 选择受支持 callable，计算 `source_id`/`tool_id`，
再通过生命周期持久化绑定：已置备代被事务性提交；向已激活代添加来源时会置备并升级一个新
代，避免直接改动活动修订。响应包含 `persisted: true`、
`persistence: "environment_lifecycle"`、`execution_wired`、`revision`、
`revision_id`、`transition`、`source_id`、`bindings` 与 `tools`。环境持久化归生命周期
所有，因此这些注册会跳过来源持久化钩子。未鉴权面板会拒绝环境绑定来源请求，返回 `403`
（与 `python` 来源一致）。未配置生命周期时请求以 `400` 来源错误失败，并提示缺失的
生命周期。`registry_builder.register_python_source()` 同样拒绝为环境绑定来源对象执行
宿主导入，并要求生命周期已配置。

### 通过服务器使用程序化工具调用

安装 `codecell` 并调用 `registry.ptc.enable()` 后，服务器的 `programmatic_tool_call`
路由会经 `execute_route` 与 Core 的跨环境 PTC 路径执行。PTC 程序可以调用来自多个环境
的目标工具（包括依赖互相冲突的包）；目标环境不需要 SDK。环境绑定调用适用严格 JSON
值边界（codecell 带标签值会被拒绝），嵌入式工具保留 codecell 值集合。限制与错误行为
见 Core 的
[程序化工具调用](https://toolregistry.readthedocs.io/zh-cn/latest/usage/programmatic_tool_calling.md)
文档。

### 如实报告未绑定诊断

服务器会如实报告缺失配置，而不是假装绑定工具可调用：

- 未挂载生命周期：管理接口 `GET /api/environments` 返回 `available: false`
  （`environment_lifecycle_unbound`）；详情/操作路由返回 `503`；环境绑定路由调用以
  `503 environment_lifecycle_unbound` 失败。
- 生命周期使用空操作适配器：管理诊断包含 `adapter_unbound` 与 `execution_unbound`，
  `lifecycle.execution.wired` 为 `false`。
- 挂载实时 `CoreEnvironmentBindingAdapter`：`lifecycle.execution.wired` 为 `true`，
  不再包含 `execution_unbound`，工具/来源行报告 `execution_wired: true`，并包含
  `adapter_status`。Core V8 的公开环境 API 通过 `core_environment_available()` 做
  特性检测；若已安装的 Core 不含该 API，发现与注册会以明确错误指出缺失的公开 API，
  而不是导入私有模块。

## 安全说明

- 目标模块只在目标解释器中被发现和执行；服务器宿主绝不导入它们（管理接口只按 JSON
  读取 manifest）。
- 置备与升级会运行本地解释器、解析器与探测进程，在管理面板上需要管理鉴权。
- 绑定固定不可变的代快照；已排队/旧句柄绝不重定向；提交、回滚或卸载不会中断活动租约。
- 重启会隔离状态不确定的代与孤儿租约；不重放任何工作。
- 解析器输出尾部会移除 URL 凭据。

## 相关文档

- [配置](configuration.md) —— `environments` 与 `environment_sources` 配置段
- [REST API 参考](../admin/rest-api.md) —— `/api/environments` 端点
- [管理 Web UI 指南](../admin/web-ui.md) —— 环境标签页与添加来源
- [命令行参考](../reference/cli/index.md) —— `--environments-root`
- [Core：托管目标环境](https://toolregistry.readthedocs.io/zh-cn/latest/usage/environments/) ——
  发现、worker 协议与 PTC 边界
