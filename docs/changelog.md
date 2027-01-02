# 更新日志

本项目的所有重要变更都将记录在此文件中。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，并在需要时保留项目自身的分类方式。

## [未发布]

### 新增

- **管理面板响应压缩与缓存**：客户端支持时，返回的 UI shell、CSS/JS 静态资源及可压缩的 JSON API 响应使用 gzip 编码；静态资源与 shell 带强 ETag，对 `If-None-Match` 返回 304 Not Modified；资源内容按文件 mtime 与大小缓存在内存中，不再每次请求读盘。

- **从配置文件读取注册表级设置**：服务器构建注册表时会应用 `toolregistry` core `ToolConfig` 的 `think_augment` 与 `tool_discovery` 字段，覆盖 `App.prepare_registry` 与 `registry_from_config` 两条路径。`think_augment: true` 启用思维增强调用；`tool_discovery: true` 启用工具发现并固定为开启，`false` 固定为关闭，未设置则保持注册表默认模式不变。字段通过 `getattr` 读取，因此旧版 core 仍可工作。新增的 `apply_registry_config(registry, config)` 向嵌入方暴露同一操作。
- **未配置工具自动禁用**：新增通用注册后钩子 `unconfigured_tool_hook`，当 Python 类工具的提供方实例实现 `_is_configured()` 且返回 false 时自动禁用该工具；声明了 `_required_envs` 时原因文本为 `Missing env: ...`，否则为 `Not configured`。`App.prepare_registry` 与 `registry_from_config` 构建的注册表会自动安装该钩子，覆盖启动来源与之后的运行时新增工具，可替代 Hub 的 `configurable_hook` 等提供方专用钩子。详见[配置](guides/configuration.md)。

- **管理面板品牌**：新增 `AdminServer(..., branding={title, subtitle, version, links, attribution}, custom_head=...)`、`GatewayAdapter(..., admin_branding=..., admin_custom_head=...)` 以及配置节 `admin.branding` / `admin.custom_head`，可自定义登录页、头部、浏览器标题与关于卡片。品牌信息以 `window.__branding` 注入返回的 shell（转义 `</`），网关默认将标题设为 `ServerIdentity.name`，使 bashtool、polyseek、filewright、toolregistry-hub 显示各自名称。
- **Docker 镜像**：Docker Hub 上的 `oaklight/toolregistry-server`，支持 `linux/amd64` 与 `linux/arm64`，由 `.github/workflows/docker.yml` 在发布与测试发布工作流中构建。镜像在端口 8000 运行 `toolregistry-server gateway`，以 `/config` 作为配置与状态卷（默认 `/config/config.yaml`、`XDG_STATE_HOME=/config/state`），以 `appuser`（uid 10001）运行并保留 `pip`，下游工具服务（`toolregistry-hub`、`bashtool`、`filewright`、`polyseek`）可继承该镜像并安装自己的包。新增 `docker/Dockerfile`、`docker/compose.yaml`、`docker/compose.dev.yaml`、`.dockerignore`、Makefile 的 `build-docker`/`push-docker`/`clean-docker` 目标以及 Docker 部署指南。

### 变更

- **管理面板前端效率**：工具视图只请求一次工具列表、覆盖记录和 `/api/info`（共享进行中的请求并缓存 info），统计卡片复用工具数据，搜索过滤按动画帧合并，隐藏标签页不再执行 30 秒连接轮询。

## [0.13.0] - 2026-12-27

### 新增

- **托管环境置备**（#318）：新增 `toolregistry_server.environments` 包，包含 `EnvironmentStore`、`EnvironmentProvisioner`、`ProvisioningRequest`、`StagedEnvironment`、`EnvironmentManifest`（schema 版本 1）与置备异常。代以独占方式置备在 `<root>/<environment_id>/<generation_id>/venv`，通过 `<base_python> -I -m venv --without-pip` 创建，由选定解析器安装，使用纯标准库引导脚本以 `-I` 在目标中探测（导入、`sys.prefix`、可执行文件与规范化发行版 inventory），原子写入 manifest，失败时清理目录。解析器策略：`pip --python` 基线（pip >= 23.1；自动发现先 `PATH` 上的 `pip`，再 `sys.executable -m pip`）与显式 `uv`（`uv pip --python`），**不会静默回退**；离线模式使用 `--no-index`（`uv` 另加 `--offline`/`UV_OFFLINE=1`）；输出尾部会移除 URL 凭据。
- **持久环境生命周期**（#319）：`EnvironmentLifecycle` 每次变更都在单个原子 compare-and-swap 持久状态事务中完成（`.state/state.json` + 咨询锁），包含不可变的已校验快照与绑定、修订（`commit`、`rollback`、`uninstall`）、回滚保留（默认 2；0 禁用固定）、固定代的租约（`EnvironmentLease`、`admit_tool`、`acquire_lease`、`release`、上下文管理器）、排空观察（`drain_status`、`wait_for_drain`）、回滚到保留的已校验快照、卸载、带重新校验的隔离/清除隔离、重启协调（所有权/租约协调、孤儿租约隔离、活动修订重建、manifest 重新校验、不重放）、`StateOwnershipError`/`takeover`、支持 `dry_run` 的安全 GC 以及结构化生命周期异常。
- **管理环境 API 与界面**（#320）：`/api/environments` 检查路由（概览、包、来源、工具、修订、恢复、环境/代详情、排空观察）与操作路由（置备、提交、升级、回滚、卸载、隔离、清除隔离、GC），结构化 `error`/`message`/`hint`/`details` 响应（409 冲突/准入、423 隔离、404 绑定/资源、502 `lifecycle_adapter_error` 含 `committed: true`、422 置备错误），保留管理面板鉴权/CSRF/Host 保护，未鉴权置备被拒绝，并新增 **环境** 标签页（英文/中文），包含诊断、置备表单、恢复/GC 控制、环境操作以及包/来源/工具/修订面板。未挂载生命周期时，`GET /api/environments` 报告 `available: false` / `environment_lifecycle_unbound`，其余环境路由返回 `503`。
- **服务器实时环境接线**（Oaklight/toolregistry#552）：`CoreEnvironmentBindingAdapter` 通过 Core 公开的 `toolregistry.environment` API 注册持久环境绑定，宿主导入为零——提交/回滚时重新绑定、解绑被移除的工具（含已禁用工具）、排空期间保留旧代组、清除隔离时恢复、重启幂等接管、保留嵌入式工具/来源并进行冲突命名空间处理。`--environments-root PATH`（`openapi`、`mcp`、`gateway` 与 `local-hub`）以及配置 `environments.root` / `environment_sources` 挂载生命周期与适配器，幂等应用声明式来源，并暴露 `App.environment_lifecycle` / `environment_adapter` / `environment_source_results` 与 `close_environment_lifecycle()`。环境绑定路由通过生命周期租约准入，租约保持到终态完成（包括 SSE 流式、断开、超时与取消，取消后有界等待 2 秒稳定），通过 Core V8 桥接进度/取消/截止时间，并返回结构化 OpenAPI JSON 或 MCP `isError` 响应；worker 丢失报告为 `environment_unknown_outcome` / `environment_worker_lost`，绝不重放。管理面板的来源预览/注册对环境绑定来源（`kind: "python"` 带 `environment_id`，或 `kind: "environment"`）在宿主 Python 导入前分支，通过 Core 目标发现在目标解释器中以有界超时运行，报告结构化签名/注解/默认值诊断，计算 Core `source_id`/`tool_id`，并通过生命周期提交/升级而不是走来源持久化钩子。通过服务器路由的 PTC 可以跨环境组合工具，目标无需 SDK。未配置实时适配器时诊断如实报告 `adapter_unbound` / `execution_unbound`，否则报告 `execution.wired: true` 并附带 `adapter_status`。

### 变更

- **管理/网关生命周期发现**：未传入 `environment_lifecycle=` 时，`AdminServer` 回退到注册表上挂载的生命周期；`GatewayAdapter` 将其转发给管理宿主，并在需要时从路由表/注册表推导。环境绑定的管理来源注册报告 `persistence: "environment_lifecycle"` 并跳过来源持久化钩子。环境绑定工具作为异步路由提供服务，使进度/取消/截止时间桥接保持事件循环响应。
- Server 0.13.0 要求 `toolregistry>=0.24.0,<1.0.0`，托管环境使用公开的 `toolregistry.environment` API。兼容性测试覆盖该接口。

## [0.12.0] - 2026-12-25

### 新增

- **共享路由观察**：`execute_route(..., on_progress=...)` 观察 Core 的进度与部分结果，并在完成、错误、超时或传输取消时取消订阅。
- **可选的 OpenAPI 执行 SSE**：工具 `POST` 的 `Accept` 头包含 `text/event-stream` 时，返回 `progress`、`result` 事件、有界队列丢事件时的 `gap` 通知，以及唯一的终止 `final` 或 `error` 事件。未包含该头的请求仍返回普通 JSON。
- **MCP 进度通知**：客户端提供有效 `progressToken` 且会话可投递时，将 Core 的分数进度映射为 `notifications/progress`，保留原 token 并使用 `total: 1`；完成前尽力排空投递。
- **验收覆盖**：真实 HTTP 断连取消、有界队列溢出/gap 行为和唯一终止结果（#315、#316）。

### 变更

- **Core 下限提高到 `toolregistry>=0.23.0,<1.0.0`**，以获得完整的渐进结果契约。传输观察器与路由执行隔离；MCP 通过所属会话/传输投递，OpenAPI JSON 序列化仍是独立路径。

### 兼容性与限制

- 没有进度 token 的 MCP 调用行为不变。任意部分结果不是标准 MCP 通知；不确定进度（`fraction=None`）和部分结果报告不会映射为 MCP 进度。
- HTTP 执行观察使用 64 条目有界队列，不是字节预算。部分结果不是持久或无损日志。断连会取消路由任务并请求协作取消；无法终止的同步工具会保留 worker/槽位直到返回。
- 认证、授权、多租户、协议帧、单客户端限制和超时策略仍由 Server 负责。

### 验证

- lambda10 针对 Core master `e63d325`：**2380 通过，57 跳过**；Core-master canary **278 通过，4 跳过**；断连/进度/异步/取消定向测试五次重复共 **35/35 通过**。已发布 Core 0.23.0 wheel 独立通过 **2606 项测试，16 跳过**。


## [0.11.0] - 2026-12-24

### 变更

- **运行时不再使用官方 MCP SDK**：所有 MCP 路径都运行在内置的 zerodep `mcp_server` 与 `mcp` 模块上，包括 `hub-shim`（stdio 服务端与连接 hub 的客户端，支持 TCP 与 Unix socket）。移除 `adapters/mcp/adapter.py`、`token_verifier.py` 和 `_compat.py`。`route_table_to_mcp_server`、`MCPAdapter` 以及 `run_stdio` / `run_sse` / `run_streamable_http` 的签名不变。
- **extras**：`mcp`、`openapi`、`gateway` 和 `all` 均为空的兼容 extra，不安装任何第三方包。新增 `mcp-sdk` extra，为需要的用户安装官方 `mcp>=1.22,<3`；SDK 仅用于互操作测试。Core 自带的 MCP 客户端（`register(..., source="mcp")`、管理面板的“注册 MCP 源”预览）仍需要 SDK，使用 MCP 源时请安装 `toolregistry-server[mcp-sdk]`。
- **Core 下限提高到 `toolregistry>=0.22.2,<1.0.0`**：0.22.1 会在工具 schema 中隐藏 `_ctx`，并在所有入口注入执行上下文。
- **共享执行入口**：原生 MCP 与 OpenAPI HTTP 都通过 `toolregistry_server.execution.execute_route` 执行工具：统一的单客户端并发槽位、`_session` 与 Core `_ctx` 注入、一条执行日志与带身份的 `tool call` 日志。同步工具现在运行在专用工作线程池，而不是事件循环中。忙碌调用的日志条目以 `ClientBusyTimeout` 作为异常类型。
- **OpenAPI 并发限制与超时**：独立的 `openapi` 命令和网关的 OpenAPI 前端现在执行单客户端并发限制（默认 8 个并发、等待 30 秒后返回 `429`），可用 `--client-concurrency` 与 `--concurrency-timeout` 调整。`--tool-timeout 秒数`（`mcp` 命令同样支持）限制单次调用时长：OpenAPI 返回 `504`，MCP 返回错误结果。超时的同步工具会继续占用其工作线程直到返回，并通过其 `ExecutionContext` 收到停止请求。
- **未安装 SDK 时给出明确提示**：官方 MCP SDK 未安装时，管理面板的来源预览与注册接口返回 `400` 和安装提示（`toolregistry-server[mcp-sdk]`），而不是 `500`；OAuth 凭据探测给出相同提示。

### 新增

- **原生 `hub-shim`**：在真实 stdio 上对接真实本地 hub，TCP 与 Unix socket 均做了端到端测试。shim 以现代协议连接 hub，将 hub 响应限制为 128 MiB，并在每次调用前检查 hub 端点，以便重新发现重启后的 hub。
- **SDK 互操作测试**：在独立的 CI 任务中（`mcp` 1.x 与 2.x），通过 stdio 与 streamable HTTP 对原生服务器运行；主测试矩阵不安装 SDK。
- **内置 zerodep 更新**：`httpclient` 0.9.0 与 `mcp` 0.5.0 新增 Unix domain socket（`uds=`）支持；`sse` 0.4.3。

## [0.10.0] - 2026-12-23

### 变更

- **原生 zerodep 网关**：`GatewayAdapter` 与独立 HTTP 服务器现在只使用内置 zerodep `httpserver` 与原生 MCP 传输。FastAPI/Starlette/Uvicorn 网关后端与 `gateway/openapi_asgi.py` 已移除；网关 `--backend` 只接受 `httpserver`。
- **网关前端与密钥**：同一个监听器提供 `/openapi`、`/mcp` 上的 MCP streamable HTTP、`/sse` 上的旧版 SSE，以及使用独立运维令牌的可选 `/admin` 前端。前端路径与启用变更按请求生效。通过 `--keys-db` 使用的 SQLite `ApiKeyStore` 持久化限定作用域的客户端密钥；创建响应包含名称、作用域、id 与一次性 secret，前端更新使用 `PATCH`，撤销使用 `POST .../revoke`。原生网关没有 `/health` 路由；启用管理前端时，可将 `/admin/api/info` 的预期 `401` 或实际前端响应用作就绪检查。示例使用 `GatewayAdapter`、SQLite `keys.db`，其 walkthrough 覆盖全部四个前端与持久旧版 SSE。
- **依赖兼容边界**：基础依赖为 `toolregistry>=0.22.0,<1.0.0`。`openapi` 与 `gateway` extras 保留为空兼容 extra，`all` 只包含 `mcp` extra。官方 `mcp>=1.22,<3` 仍供独立的客户端与 hub 兼容路径使用，原生网关服务器不需要它。
- **内置 `jsonschema` 0.4.7**：内置校验器现在保留布尔 `$ref` 目标（`true`/`false`），并正确合并 `allOf`/`anyOf`/`oneOf` 中的布尔子 schema；无公开 API 变化。工具参数校验现在会拒绝此前被指向 `false` 的 `$ref` 放行的数据。

- **管理相关导入适配移出 core**：`toolregistry_server.admin` 从顶层 `toolregistry` 包导入 `ExecutionLog`、`ExecutionLogEntry` 与 `ExecutionStatus`，并以回退方式读取 `warning_collector`（没有管理面板的 core 用 `toolregistry.execution_log`，0.21.0 用 `toolregistry.admin.execution_log`），因此 server 在 core 删除面板前后都能工作。测试只使用公开的 core 名称。
- **core 版本下限提高到 `toolregistry>=0.22.0,<1.0.0`**：server 使用调整后的 core 模块路径、`ToolConfig.tool_parameters` 与网关管理契约。此前管理面板迁入本包时需要 `first_server_url` 与 `ToolMetadata.max_result_tokens`，0.20.1 没有它们。CI 现在只从 PyPI 安装 core，不再使用 Test PyPI 索引，因为那里有一个与正式版内容不同的 `0.21.0` 构建。
- **`/api/logs` 比被它取代的 core 处理器更严格、信息更多**：`limit` 必须是 1 到 1000 的整数（0、超过 1000 或非数字返回 400）；`has_warnings` 必须是 `true` 或 `false`（其他值返回 400）；未知的 `status` 返回空列表，而不是返回全部。`/api/logs/stats` 不再报告 `total_added` 与 `max_entries`，改为报告 `by_key` 与 `by_outcome`，接受与表格相同的筛选条件，并按结果而不是状态统计被拒绝和繁忙的调用。日志条目新增 `principal`、`outcome` 与 ISO 格式的 `timestamp`。
- **技能路由在没有 Agent Skills 的 core 上降级**：已安装的 `toolregistry` 不含 Agent Skills（已发布的 0.21.0 及更早版本）时，`GET /api/skills` 返回空列表并带 `available: false`，单个技能路由返回 404，Skills 标签页会说明原因。
- **管理面板迁入 `toolregistry-server`**：面板服务、处理器、认证、扩展契约（`ADMIN_EXTENSION_API`，仍为版本 1）、来源注册与 Web UI 现位于 `toolregistry_server.admin`。网关的 admin 前端改用该模块，不再使用 `toolregistry.admin`。`ExecutionLog` 保留在核心库。来源注册从 `toolregistry.netpolicy` 导入出站策略。
- **来源、工具、日志只保留一套标签页**：网关扩展不再提供自己的来源、工具、日志标签页，只保留密钥、客户端、前端、隧道。来源卡片新增编辑、测试、重试、刷新、授权、移除和工具列表操作；工具详情对话框新增操作员调用测试。`/ext/gateway/{sources,tools,logs}` 路由不变。
- **内置日志标签页的筛选**：`GET /api/logs` 与 `/api/logs/stats` 支持 `outcome`、`key_id`、`key_label`、`since`、`until`，条目带 `principal`。日志页新增“主体”列，并在未启用执行日志时给出提示。
- **网关面板样式**：扩展页面使用面板的设计令牌、分组三列表单（控件高 36px）和紧凑的表内按钮。

### 修复

- **拒绝请求体的排空**：可解析且超过上限的声明式 `Content-Length` 上传现在会在现有两秒超时内排空声明的剩余请求体，不再因超过配置上限的倍数而直接拒绝排空。Chunked 拒绝会排空至完整帧与 trailer 边界。超出 Python 整数转换限制的声明会立即拒绝，不转换、不排空；在此记录的残余边界继续上传可能收到连接重置。

### 移除

- **ASGI 网关依赖与模块**：FastAPI/Starlette/Uvicorn 网关后端与 `gateway/openapi_asgi.py` 已移除。现有的 `openapi` 与 `gateway` extras 仅保留以便继续接受显式安装这些 extra 的命令，它们不安装服务器包。

### 新增

- **网关连通性暴露**：`toolregistry-server gateway`（以及 `local-hub`）接受 `--connectivity {none,cloudflare_quick,cloudflare_auth,reverse_tunnel}`，配合 `--cf-token`/`--cf-token-file`、`--cf-hostname`、`--cloudflared-bin`、`--cf-timeout` 与 `--connectivity-fallback`，也支持 `connectivity` 配置段。隧道在 TCP 监听器绑定后启动，在关闭时停止；要求原生 `httpserver` 后端与认证。`cloudflare_quick` 从 `cloudflared tunnel --url` 的输出解析临时 `trycloudflare.com` URL；`cloudflare_auth` 执行 `cloudflared tunnel run --token`，按 hostname 与 tunnel id 持有本地租约，根据固定主机名推导 `--server-url`，动态 quick 提供者不能与 OAuth 同时使用。提供者通过 `ConnectivityProvider`/`register_provider` 注册，因此后续添加 Tailscale Funnel 与登录类提供者无需改动网关。见[连通性暴露](guides/connectivity.md)。
- **连通性状态与隧道页面**：`GatewayAdapter.connectivity_status()` 返回 `provider`、`status`、`origin` 与 `error`；隧道就绪时网关记录公开源，并监控隧道子进程，意外退出时把暴露标记为 `failed`、清空公开源并释放固定隧道租约。管理扩展提供只读路由 `GET /ext/gateway/connectivity`，面板新增 **隧道** 标签页显示同一条记录，不提供启停操作。
- **反向隧道暴露**：`--connectivity reverse_tunnel`（以及 `reverse_tunnel` 提供者）在 `--reverse-listen HOST:PORT` 监听并把 TCP 连接转发到网关实际绑定端口，用于暴露已经转发到部署机的入站隧道。`--public-origin URL` 提供静态源，用于推导 `--server-url` 与 OAuth audience；配置键为 `listen_host`、`listen_port` 与 `public_origin`。绑定失败会导致启动失败；关闭时关闭监听器与所有转发连接。
- **连通性审查加固**：Cloudflare 隧道令牌改为通过 `TUNNEL_TOKEN` 传给 `cloudflared` 而非命令行参数；启动输出匹配成功后停止入队；陈旧固定隧道租约在逐键咨询锁下回收；动态源提供者及启用回退的固定隧道不能与 OAuth 共用；quick 隧道源在运行期更新 `server_url`，主机名/IPv6 校验拒绝非法值。
- **通过 SSH/SOCKS 跳板暴露 Cloudflare**：`cloudflare_quick` 与 `cloudflare_auth` 支持 `proxy`（`--cf-proxy`）使用已有 HTTP/SOCKS 代理，或 `ssh_jump`（`--cf-ssh-jump`，配合 `--cf-ssh-port`、`--cf-ssh-key`、`--cf-ssh-timeout`）启动 `ssh -N -T -o BatchMode=yes -D 127.0.0.1:<端口>` 作为本地 SOCKS5 代理。由于 `cloudflared` 连接边缘时忽略代理环境变量，其 quick 隧道申请也不支持代理，提供者会在本机启动 TCP 中继，通过该传输连接 `region1`/`region2.v2.argotunnel.com:7844`，用 `--edge` 传入中继地址，强制 `--protocol http2` 并添加 `--no-prechecks`；`cloudflare_quick` 通过同一传输申请隧道后以 `TUNNEL_TOKEN` 运行。两种选项互斥；中继与 SSH 进程随隧道停止，SSH 退出会把暴露标记为失败；auth 回退到 quick 时保留传输选项。
- **在面板中为受保护的 MCP 来源授权**（#254，第 2 阶段）：`POST /ext/gateway/sources/<id>/authorize` 启动授权码 + PKCE 流程，只返回授权 URL；`GET /ext/gateway/oauth/callback` 完成流程、重试该来源，并返回经过转义、既不回显授权码也不回显令牌的 HTML 页面。来源页面会在带有 `reauth_required` 的来源上显示 **授权** 按钮。
- **回调白名单**（#273）：`oauth.clients` 条目新增 `redirect_uris`，在开始与完成时都按精确匹配比对；列表为空时拒绝所有流程。
- **后台重新校验在线 OAuth 来源**（#267）：每 300 秒为每个已应用、受 OAuth 保护的 MCP 来源重新解析请求头；确定性拒绝或探测会话收到的 HTTP 401/403 会将其标记为 `failed` 与 `reauth_required`，令牌轮换后会重新连接。
- **OAuth 出站地址筛查**（#264）：发现、JWKS、内省与上游令牌 POST 均经过 `toolregistry.netpolicy`；回环、链路本地或私有主机默认被拒绝，可用 `--oauth-allow-private-hosts`、`oauth.allow_private_hosts` 或逐条目的 `allow_private_hosts` 开启。
- **服务器可以向受保护的 MCP 来源提交自己的 OAuth 凭据**（#254，第 1 阶段）：`oauth.clients` 声明本服务器向上游提交的凭据，与资源服务器相关的键同处一个 `oauth` 段，因为一个进程同时承担两个方向。每个条目用 `namespace:<name>` 或 `url:<url>` 选定一个 HTTP(S) MCP 来源（末尾斜杠忽略）；选不中来源、选中多个来源、选中 stdio 来源，或与另一个条目选中同一来源（包括一个用 `namespace:`、另一个用 `url:`）都会使加载失败；未知键、相对路径的 `token_store`、未设置的 `client_secret_env`，以及已设置 `Authorization` 头的来源同样会失败。`grant` 为 `client_credentials`（默认）或 `authorization_code`，后者是带 PKCE 的 start/complete 流程，其 verifier 只保存在存储中，从不返回。令牌保存在 SQLite 中，路径为 `$XDG_STATE_HOME/toolregistry/oauth-clients.db` 或 `~/.local/state/toolregistry/oauth-clients.db`，文件创建为 `0600`，WAL 附属文件为 `0600`，服务器创建的目录为 `0700`；客户端密钥本身从不写入其中（写入的是加盐的 PBKDF2 指纹），令牌必须原样重放，因此保护手段是文件权限。确定性拒绝（`invalid_grant`、`invalid_client` 等 4xx）会清除已存的访问令牌、保留刷新令牌，并记录脱敏后的原因；暂时性失败保留已存凭据——包括 3xx（不会跟随重定向，因此令牌 POST 无法把客户端密钥重放到 `Location` 指定的主机）、429、5xx、超时、传输错误与截断的响应。`client_credentials` 的拒绝会在下一次连接时重试，因为该授权方式没有交互路径；`authorization_code` 的拒绝则一直锁定，直到运维重新授权或修正文件中的客户端凭据。重新授权判定不再丢弃刷新令牌，因此修正客户端密钥后只需一次请求即可恢复；若刷新令牌本身已失效，则会重新锁定并停止重试。MCP 来源在连接时返回的 HTTP 401/403 走同一套处理：丢弃已存的访问令牌并累计拒绝次数，下一次连接在仍有刷新令牌时刷新，`client_credentials` 立即重新获取，否则报告 `reauth_required`；连续第二次拒绝会锁定 `authorization_code` 来源，计数仅在连接端到端成功后才清零。响应中没有 `expires_in` 的令牌按该行 `updated_at` 起一小时计算寿命，因此省略该字段的 IdP 会使每个来源每小时发起一次令牌请求，而不是得到一个永不刷新的令牌。来自发现文档的令牌端点若返回 404/410，会先重新发现一次，再对失败分类。来源条目新增 `reauth_required`，由令牌端点的确定性拒绝以及 MCP 服务器自身返回的 HTTP 401/403 置位。为另一个 `issuer`、`client_id` 或来源 URL 签发的已存令牌会被丢弃；在提供程序运行期间，声明从文件中移除时其令牌行也一并删除；由已停止进程遗留的行会在下一次启动时删除——其声明已不在文件中，包括整个 `clients` 段被移除的情况——依据是存储中记录的"选择器→`token_store`"清单；清单中未出现的行会被保留。通过面板重新加入来源无法复用声明已被移除的凭据。仅当发现文档的 `issuer` 与配置一致（只给出 `discovery_url` 时则必须声明 issuer）且端点均为绝对的 `http`/`https` URL 时才被接受；不完整的文档不会被缓存，缓存的文档在 300 秒后重新获取，因此授权服务器的变更无需重启即可生效（重新获取失败时沿用缓存文档直到下一次尝试）。确定性授权拒绝会一直锁定，直到运维重新授权或修正文件中的凭据；而 408、425、3xx、429、5xx，以及显式端点上的 404/410 属于暂时性失败。存储的凭据指纹使用带有逐行随机盐的 PBKDF2-HMAC-SHA256，因此仅凭数据库无法廉价地离线恢复客户端密钥。本版本不含：DCR/CIMD。

- **Sources 页面可以编辑、测试来源并查看其工具**（#250）：`GET /ext/gateway/sources/<id>` 返回状态记录与可编辑的声明；同一路径的 `PUT` 现在会合并已保存的凭据，并带入表单不渲染的字段（`tags`、`include`、`exclude`，以及 MCP 的 `persistent` 与 OpenAPI 的 `base_url`），因为该路由会整体替换声明。`POST /ext/gateway/sources/test` 测试表单中的声明，`POST /ext/gateway/sources/<id>/test` 测试已保存的来源，两者都不注册任何内容：MCP 在一次性会话中执行 `initialize` 与 `tools/list`，报告工具数量以及服务器名称与版本；OpenAPI 拉取并解析文档并统计操作数；失败时原样返回错误及其异常类型。`GET /ext/gateway/sources/<id>/tools` 列出来源注册的工具、简短描述与启用状态。凭据只写不读：任何 GET 都不返回 MCP 请求头、Python `kwargs` 的值或 OpenAPI 的 `auth.token`；响应在 `secret_fields` 中列出这些名称，`url`/`base_url` 中的凭据同样脱敏并按此列出，保存时凭据留空会保留已保存的值，除非发送 `clear_secrets: true`。表单中的 MCP 凭据按配置文件的方式存为请求头（`Authorization: Bearer …` 或指定的头名称）。连接测试遵循声明自身的 `allow_private_hosts`，与注册时使用的策略一致。

- **面板新增 Tools 页面与受保护的调用测试器**（#251）：`GET /ext/gateway/tools` 列出所有已注册工具（含已禁用），`GET /ext/gateway/tools/<name>` 返回描述、对外发布的输入 schema、输出 schema、标签、命名空间、启用状态及禁用原因、来源及脱敏后的来源详情，以及执行提示。`POST /ext/gateway/tools/<name>/call` 走客户端执行路径——共享的参数校验器、进程权限策略、路由处理器，以及以运维 principal 记录的带归属日志——而不是另一条路径。调用需要 `confirm: true`；已禁用的工具在执行前以 `409` 拒绝，参数不合法时返回 `400` 并附带校验器详情，权限策略拒绝时返回 `403`，处理器失败时以 `ok: false` 返回原样错误，同时仍按对应结果写入日志。没有面板的运维会话时该路由返回 `401`。

- **执行日志可按 principal、密钥、结果、工具与时间筛选**（#252）：`GET /ext/gateway/logs` 与 `GET /ext/gateway/logs/stats` 共用一组筛选条件——`key_id`（`operator` 只选出运维 principal，绝不包含匿名行）、`key_label`、`outcome`（`ok`、`error`、`busy`、`denied`、`timeout`、`disabled`）、`tool_name`、`has_warnings`、`since`、`until` 与 `limit`——统计基于同一批筛选后的行计算，因此计数始终与表格一致。结果筛选优先读取 `metadata` 中记录的结果，缺失时回退到条目状态，因此只要后端记录了，`denied` 与 `busy` 行就能被筛出。每个条目携带 `principal: {key_id, label}`，label 是记录下来的客户端身份：密钥名称、OAuth 客户端 id、测试器调用的 `operator`，或没有归属时的 `anonymous`。该视图由扩展自己的 Logs 标签页提供，补充而不是取代 core 的 `/api/logs` 页面，因为 core 的处理器位于已安装的 `toolregistry` 包中。

- **密钥可以在不改变身份的前提下轮换与编辑**（#248）：`ApiKeyStore.rotate(key_id)` 为已有密钥签发新密钥值，并保留 id、名称、作用域、过期时间、并发上限与用量历史；新的摘要与哈希在一条语句中写入，因此并发校验只会看到旧的一对或新的一对，旧密钥值在下一个请求即被拒绝。已撤销或已过期的密钥不能轮换。`ApiKeyStore.update(key_id, label=..., scopes=..., expires_at=..., max_concurrency=...)` 只修改指定字段；已撤销的密钥会被拒绝，过去的时间与 `create` 一样会被拒绝。`toolregistry-server keys rotate KEY_ID` 与 `keys update KEY_ID` 暴露这两个操作，选项包括 `--label`、`--namespace`、`--allow-tool`、`--deny-tool`、`--expires`/`--clear-expiry` 与 `--concurrency`/`--clear-concurrency`。作用域选项按类别合并：`--namespace` 只替换命名空间列表，工具选项只替换按工具覆盖表，因此未给出选项的类别保留原值。退出码：成功为 `0`，密钥不存在为 `1`，存储拒绝该修改或 `update` 未指定任何字段为 `2`。Keys 页面新增 **轮换** 动作，新密钥值只显示一次并带 `Cache-Control: no-store`，并新增相同字段的 **编辑** 表单。它们背后的路由是 `PATCH /ext/gateway/keys/<key_id>` 与 `POST /ext/gateway/keys/<key_id>/rotate`。

- **按密钥的用量在命令行与 Keys 页面可见**（#249）：`ApiKeyStore` 在 `api_key_usage` 表中为每个密钥保留一行计数——`calls`、`ok`、`error`、`busy`、`denied` 与 `last_success_at`——每次调用用一条 `INSERT ... ON CONFLICT` 语句递增，因此并发调用不会丢失更新。`keys list --usage` 为每条记录附加该对象，`keys get` 总是包含它，`GET /ext/gateway/keys` 与 `GET /ext/gateway/keys/<key_id>` 随每个密钥返回它。Keys 页面把调用、成功、错误、繁忙、拒绝与最近成功显示为列，并在 **详情** 视图中重复全部计数。被拒绝的调用现在也会计数：MCP 的 `INVALID_PARAMS` 拒绝、OpenAPI 由作用域检查、代理目标检查或进程策略返回的 `403`，以及被并发上限拒绝的调用，分别递增 `denied` 或 `busy`。计数保存在密钥数据库而不是执行日志中，因此重启后仍在，密钥被撤销或过期后也仍然可见；日志仍是每进程 1000 条的内存环，因此两个视图只在该窗口内一致。用量记录从不包含密钥值，用量写入失败也不会让它所统计的工具调用失败。

- **OpenAPI 前端提供 Swagger UI 的 OAuth2 重定向页**（#245）：`GET /oauth2-redirect.html` 由独立 `openapi` 服务在监听器根路径提供，gateway 则在挂载路径之下提供，因此默认 gateway 应答 `/openapi/oauth2-redirect.html`。页面跟随 `--openapi-path`，是静态页且不加载任何外部资源，`/docs` 页面现在会把匹配的 `oauth2RedirectUrl` 传给它——独立服务器为相对路径，gateway 带上挂载路径前缀，同时修正了挂载下的文档 URL。该路由有意不做鉴权：授权服务器重定向浏览器时不带 Bearer 令牌，gateway 在 Bearer 包装之前应答该路径。页面与上游 `swagger-ui-dist` 重定向脚本一致：对每个回调参数做百分号解码，接受带前导 `?` 的 hash 回调（`#?code=...`），并识别 `accessCode`、`authorizationCode` 与 `authorization_code` 三种流程名。在 AS 注册 `<公开源><openapi 路径>/oauth2-redirect.html` 后，内置 Swagger UI 即可完成授权码流程。

- **OAuth 令牌映射为完整的 Principal**（#239）：`--oauth-scope` 的条目语法改为 `SCOPE=ENTRY[,ENTRY]`，条目可以是命名空间模式、`+tool-name`（允许单个工具）或 `-tool-name`（拒绝单个工具）；命名空间写法不变，两个被授予的作用域意见不一致时拒绝优先。作用域从 `scope` 读取，缺失时回退到 `scp`（字符串或数组）。principal 名称取 `sub`，否则 `client_id`/`azp`，否则 `oauth`；OAuth 客户端保存在新的 `Principal.client_id` 中而不再折叠进名称，因此同一用户的两个客户端拥有各自的作用域、执行日志行与计数（记账键为 `oauth:<client_id>:<label>`）。客户端的在途上限来自 `--oauth-concurrency-claim`（默认声明 `max_concurrency`；非正整数值会被忽略）或可重复的 `--oauth-client-concurrency CLIENT=LIMIT`，两者都只能收紧 `--client-concurrency`。并发预算按 OAuth 客户端持有，键为 `oauth:<client_id>`，由该客户端代表的所有 `sub` 共享，因此配置的上限不会随用户数量成倍放大；预算单调不增，声明值宽于当前生效的上限时不会提高它。工具列表与调用拒绝在两个前端上都与限定作用域的 API 密钥一致，执行日志记录 `client_id` 与 `outcome`（`ok`/`error`/`busy`/`denied`），并且配置 issuer 现在会像配置密钥存储一样默认开启执行日志。拒绝通过新的 `record_refused_call` 记录，状态为 `ERROR`，精确结果放在 metadata 中，参数为空。

- **可选的 RFC 7662 令牌内省**（#253）：`--oauth-introspection-url` 在本地 JWT 校验之后向 AS 发起确认调用，`--oauth-introspection-client-id` / `--oauth-introspection-client-secret` 以 HTTP Basic 发送。只有 `active: true` 的应答才接受令牌；端点失败时拒绝令牌，除非用 `--oauth-introspection-optional` 回退到本地结果。应答按令牌缓存 `--oauth-introspection-cache-ttl`（默认 5 秒，`0` 关闭缓存），它决定被撤销的令牌还会被接受多久；失败的探测同样按 TTL 缓存，因此一次故障每个 TTL 只探测一次，而不是每个请求都等一次超时；缓存有上限并以 SHA-256 摘要为键，从不保存令牌本身，令牌与请求体都不写入日志。不透明令牌仍不受支持，因为本地 JWT 校验仍先执行。同样的设置可以来自配置文件的 `oauth` 段（`introspection_url`、`introspection_client_id`、`introspection_client_secret`、`introspection_cache_ttl`、`introspection_optional`、`concurrency_claim` 与 `client_concurrency`）；命令行选项优先于文件，段中未知的键会导致启动失败，非法的按客户端上限会指明 `oauth.client_concurrency[...]`。不设置 URL 则只做本地校验，这是默认行为。

- **常驻 hub 可以由启动器拉起**：`local-hub ensure` 与 stdio shim 在 `TOOLREGISTRY_LOCAL_HUB_COMMAND` 包含非空白文本时，按 shell 命令拆分并用它替代 `toolregistry-server` 拉起 hub。Hub 部署把它指向 `toolregistry-hub`，按需启动的 hub 因此保留 Hub 启动器的注册表策略（预设默认值、configurable 钩子、管理面板）。未设置或为空白时沿用原有查找顺序：`PATH` 上的 `toolregistry-server`，然后是当前解释器执行包内引导代码。被拉起的 hub 会继承该变量；只有 shim 的密钥会从环境中移除。

- **OAuth 2.0 资源服务器基础**（#234）：`openapi`、`mcp`（HTTP 传输）、`gateway` 与 `local-hub` 接受 `--oauth-issuer`、`--oauth-audience`、`--oauth-jwks` 以及可重复的 `--oauth-scope SCOPE=NAMESPACE[,NAMESPACE]`。由外部授权服务器签发的 Bearer 令牌在本地用该服务器的 JWKS 校验（仅 RS256/ES256、精确 `iss`、`aud`/RFC 8707 `resource`、`exp`/`nbf` 允许 60 秒偏差；JWKS 端点优先取 `--oauth-jwks`，否则依次从 RFC 8414/OIDC 元数据、`<issuer>/.well-known/jwks.json` 获取，并缓存 5 分钟；未知 `kid` 最多每 30 秒触发一次重新拉取）。作用域映射显式且遵循最小权限：未映射的作用域不授予任何权限。先尝试 API 密钥和静态令牌，再尝试 OAuth，因此省略 `--oauth-issuer` 时行为不变。MCP 受保护资源元数据在 `authorization_servers` 中公布配置的 issuer；被拒绝的请求在独立服务器与 gateway 上都携带 `WWW-Authenticate: Bearer resource_metadata="<元数据 URL>"`（跟随当前 MCP 路径）；绑定 Unix socket 的 hub 必须显式提供 `--oauth-audience`。令牌内省（RFC 7662）是可选项，默认关闭；见下方 #253 条目。令牌校验使用随包内置的 `zerodep` JWS 模块，因此没有任何 extra 会引入第三方加密依赖。配置外部 issuer 后，受保护资源元数据不再公布 `scopes_supported`，因为授权服务器可能在 authorize 阶段拒绝通用的 `mcp` 作用域：`--oauth-scopes "openid profile email offline_access"` 指定要公布的作用域，空值则省略该字段，未配置 OAuth 的服务器保持原来的 `["mcp"]`。配置的 issuer 会逐字节用于 `iss` 比较，因此公布带末尾斜杠的授权服务器也能被接受；仅在拼接元数据与 JWKS URL 时去掉斜杠。带路径的 issuer 会先尝试 RFC 8414 的路径前置形式，再尝试后缀形式，最后是 OIDC。设置 issuer 后，`local-hub` 必须提供 audience，即使没有 `--socket`，因为临时的回环绑定永远不是公开 audience。独立 `openapi` 命令因此可在基础安装上使用 OAuth。
- **OpenAPI 文档描述 OAuth2 流程**（#235）：配置 `--oauth-issuer` 后，对外文档新增 `components.securitySchemes.OAuth2`，使用 `authorizationCode` 流程。`authorizationUrl` 与 `tokenUrl` 来自 issuer 的 RFC 8414 或 OIDC 元数据，可用 `--oauth-authorization-url` / `--oauth-token-url` 覆盖；`--oauth-refresh-url` 可添加可选的 `refreshUrl`。`scopes` 即 `--oauth-scopes` 列表（允许为空）。同时接受 API 密钥或静态令牌时，文档级 `security` 为 `[{"OAuth2": []}, {"HTTPBearer": []}]`，表示「或」；仅 OAuth 的部署只列出 OAuth2；未配置 OAuth 时文档不变。端点无法确定时省略该方案并记录警告。独立服务器与 gateway 的两套 OpenAPI 组装共用同一个构建器。即使没有密钥存储，静态 `--tokens` 现在也会与 OAuth 并存。

- **OAuth 部署与客户端文档**（#240）：新增页面完整覆盖资源服务器——[OAuth 参考](reference/oauth.md) 列出全部选项、优先级与各命令推导的 audience；[部署指南](guides/oauth-deployment.md) 说明发现链、反向代理、最小权限作用域映射与故障排查；[客户端配置](guides/oauth-clients.md) 覆盖 Gemini 自定义连接应用（机密客户端、Google 托管重定向 URI）、Claude 与 ChatGPT 连接器（CIMD、DCR 或手动注册）以及 Swagger UI。对 #234 与 #235 的条目只做交叉引用，不再重复。这些页面也记录了当时的缺口——不支持内省、没有内置授权服务器，以及内置 Swagger UI 页面缺少 `oauth2-redirect.html`；其中第一项与最后一项已由下方 #253 与 #245 补上。

- **`oauth` 配置段承载全部 Track A 设置**（#240）：该段此前只读取内省相关键与静态客户端上限，因此 issuer、audience、JWKS 端点、OpenAPI 流程端点与作用域映射只能通过选项设置。现在每个键都是对应选项去掉 `oauth_` 前缀（`issuer`、`audience`、`jwks`、`authorization_url`、`token_url`、`refresh_url`、`scope`、`scopes`，以及原有的 `introspection_*` 与 `concurrency_claim`）。`scope` 接受从作用域到其条目的映射，也接受选项的 `SCOPE=ENTRY[,ENTRY]` 列表；`scopes` 接受字符串列表或空格分隔的字符串。选项仍然优先，文件只在对应选项缺席时生效；可重复的 `--oauth-scope` 选项空默认值会回退到文件，因此文件中的 `scope` 无法在命令行上覆盖为空。类型错误的值会以 `oauth.<key>` 指明键名；仅凭文件中的 `issuer` 即可像 `--oauth-issuer` 一样开启 OAuth。issuer/audience 的检查现在针对合并后的值：仅由文件配置的 `local-hub` 部署仍需要显式 audience，而 `openapi` 在通配符绑定上使用文件提供的 issuer 时仍会给出反向代理警告。CLI 参考补齐了 `local-hub` 缺失的 `--oauth-*` 行，OAuth 参考记录了完整的配置段并删除了对应的缺口条目。

- **`oauth` 段会校验其值的类型**（#240）：`issuer`、`audience`、`jwks`、`authorization_url`、`token_url`、`refresh_url`、`scope`、`scopes` 与凭据相关键现在都可从配置文件提供，且每个值都在启动时校验。带引号的数字（`introspection_cache_ttl: "5"`）会被拒绝——此前会用 `float()` 转换；非有限数字（`introspection_cache_ttl: .nan`）直接拒绝；需要字符串却给出数字时（`introspection_client_secret: 9182736450`）会以「quote a numeric secret」拒绝——若把它转成字符串会发出错误的凭据，因为 YAML 解析器会改写 `0123`、`0x1f` 与 `1_000`。作用域映射按键与条目分别解析，因此含 `=` 的作用域名（RFC 6749 允许）会按原文授予。错误信息以 `oauth.<key>` 指明键名，且从不回显凭据的值。

### 变更

- **OAuth 令牌校验不再依赖 PyJWT**：资源服务器校验器改用随包内置的 `zerodep` `jwt` 模块（0.2.0），因此 `openapi` 与 `gateway` 不再安装任何第三方加密包；`openapi` 现在是为兼容保留的空 extra，`pyjwt[crypto]` 移入 `dev` extra，测试用它签发 RS256 令牌。支持 RS256/384/512、PS256/384/512 与 ES256/384，默认白名单不变（`RS256`、`ES256`），`exp`/`iss` 仍为必需。两处边界行为发生变化。`iat` 位于未来的令牌现在会被视为"过早"而拒绝，容忍范围由配置的偏差决定（默认 60 秒）；PyJWT 只检查 `iat` 是否为数字。短于 2048 位的 RSA 签名密钥现在会被拒绝：该 JWK 会从 JWKS 缓存中丢弃，因此用 1024 位身份提供方密钥签发的令牌全部无法校验。PyJWT 2.13 对此只发出 `InsecureKeyLengthWarning`，除非传入`options={"enforce_minimum_key_length": True}` 才会拒绝；PyJWT 2.12 及更早版本完全不检查密钥长度。

### 修复

- **边缘中继加固**：`--cf-proxy` / `--cf-ssh-jump` 使用的本地中继限制并发处理数（32），本机连接洪泛不会再创建无限线程或无限拨号代理；改用 `selectors` 代替 `select`，停止时不再因传输中而抛出 `ValueError`，且支持大于 1023 的描述符；为 `https://` 代理读取 TLS 缓冲字节；把 EOF 作为半关闭转发，不再丢掉另一个方向的数据；`stop()` 之后到达的连接直接拒绝；中继监听线程退出时把暴露标记为失败。申请响应里仅包含"rate limit"字样不再被当作限流，除非状态码是错误。

- **代理与 SSH 跳板传输真正经过代理**：`cloudflared` 连接 Cloudflare 边缘时不会使用 `HTTP_PROXY`/`ALL_PROXY`，其 quick 隧道申请也不支持代理，因此提供者现在会启动本地边缘中继，通过配置的 HTTP/SOCKS 代理（或 SSH SOCKS 转发）连接 Cloudflare 边缘，传入 `--edge`，强制使用 `--protocol http2`（此前的 `auto` 尝试可能选择 UDP 上的 QUIC），并通过同一传输申请 quick 隧道。`cloudflared` 仍通过环境变量 `TUNNEL_TOKEN` 接收令牌。
- **优雅关闭释放连通性资源**：原生网关在关闭时停止当前连通性暴露，从而在进程退出前终止隧道子进程并释放固定隧道租约，而不是留下陈旧租约。
- **MCP 返回参数校验错误，而不是笼统的执行失败**（#291）：缺少参数或参数类型错误的调用现在返回 `isError` 工具结果，列出失败字段和校验器的原因；工具函数体抛出的异常仍隐藏为稳定的 `Tool '<name>' execution failed` 文案。没有校验模型的代理工具现在按其 JSON Schema 校验，与 OpenAPI 适配器一致；`call_deferred` 也会校验转发给延迟工具的参数（OpenAPI 将同样的失败返回为 422）。两个适配器共用参数校验模块，避免规则漂移。
- **#278 审查引出的 OAuth 后续修复**：校验器的发现、JWKS 与内省拒绝重定向（3xx 不再能把已筛查的请求改指到另一台主机）；已存在的锁文件或 `.locks` 目录会被收紧为 `0600`/`0700`，符号链接的目录会被拒绝；授权请求遇到暂时性失败时返回 503；OAuth 回调始终返回 HTML（包括意外错误），其返回链接改为相对路径，因此在挂载前缀下也能用；diff 移除或更改来源时会关闭它打开的 MCP 连接；OAuth 参考文档补充了 DNS rebinding 与回调 URL 规范化的说明。
- **一次性 `apply_config` 不再忽略 `oauth.clients`**（#275）：`apply_config` 与 `registry_from_config` 接受 `oauth_provider`；未提供时，含有 `oauth.clients` 条目的配置会抛出 `ConfigError`，而不是以未认证方式连接受保护来源。
- **网络 I/O 不再占用来源管理器的状态锁**（#265），启动时并发解析受保护来源的令牌（#277），因此状态读取保持响应，N 个受保护来源只需约一次 IdP 往返。
- **共享令牌存储的多个进程不再重复刷新同一令牌**（#266）：令牌获取持有 `<token_store>.locks/` 中的逐来源 `flock`，等待方复用持有方的令牌。
- **末尾带斜杠的 issuer 不再产生双斜杠的 JWKS 回退地址**（#246）：最后的回退改用与 `OAuthSettings.jwks_url` 相同的拼接方式，会去掉末尾斜杠，因此以 `https://auth.example.com/` 公布且元数据不可达的 issuer 会请求 `https://auth.example.com/.well-known/jwks.json`，而不是 `https://auth.example.com//.well-known/jwks.json`。`iss` 仍逐字节比较。

## [0.9.0] - 2026-11-09

### 新增

- **每次对外调用都连同客户端身份被记录**（#224）：配置 `--keys-db` 的部署同时开启注册表执行日志，每个到达处理器的调用——MCP，以及两个后端上的 OpenAPI——写入一条记录，包含结果或错误，并用 `metadata={"key_id": ..., "client_id": ...}` 标明调用方。被密钥作用域、代理目标检查或进程策略拒绝的调用从未到达处理器，不会进入日志；MCP 的拒绝仍会写一条带归属的结构化日志，而 OpenAPI 的拒绝不在服务端留下记录。`--execution-log` / `--no-execution-log` 可在 `gateway`、`mcp` 与 `openapi` 上覆盖默认值。日志是每进程 1000 条的内存环，由管理面板 Logs 页读取；除非此前已以 `full_record` 开启，条目遵循 core 的脱敏规则。

- **gateway 管理前端**：`gateway` 可在可配置路径（默认 `/admin`，默认禁用）托管 core 管理面板。面板由回环地址上的 `AdminServer` 通过唯一对外监听器反向代理提供，使用 core 面板自己的运维令牌/会话而不是 gateway 的 Bearer 令牌，并用实时密钥存储、前端注册表与来源管理器加载 gateway 管理扩展。新增选项：`--admin`、`--admin-path`、`--admin-token`、`--admin-token-file` 与 `--admin-allow-private-hosts`。缺少运维令牌或扩展契约冲突会导致启动失败。
- **运行期工具来源**（#185）：`SourceManager` 把 Hub 的热重载 diff 移入服务器。`add`、`remove`、`replace`、`retry` 与 `list` 无需重启即可变更对外提供的工具集合，并为每个来源保留 `applied` / `excluded` / `failed` 状态、脱敏后的最近错误以及稳定的 `src_<16 hex>` id（`to_dicts()` 返回可直接序列化的列表）。由 API 发起的变更会在复制 `<path>.bak` 后重写配置文件，并报告 `persisted` / `persist_error`；JSONC 注释不会被保留，只读路径会被报告而不是静默忽略，`--no-config-write` 让变更只保留在内存中。`--config-reload` 的 watcher 成为同一管理器的薄驱动，并忽略管理器自身的写入。diff 注册的工具会应用部署配置过滤；一次 diff 只触发一次路由重建：`RouteTable.batch_changes()` 合并逐个事件的 `refresh_all`，`_rebuild` 以一次赋值安装新建的映射，而不是清空正在使用的映射。
- **gateway 模式在同一进程提供 OpenAPI 与 MCP**（#184）：`toolregistry-server gateway` 构建一个 ASGI 应用，默认把 OpenAPI 挂载在 `/openapi`、MCP streamable-HTTP 挂载在 `/mcp`、MCP SSE 挂载在 `/sse`，路径均可配置。每个前端的启用标记按请求读取，因此禁用后的前端立即返回 404，不会触达注册表，也不会重建 MCP session manager；修改路径也会在下一个请求生效。`--tokens` 的 Bearer 令牌保护所有前端，`/.well-known/oauth-protected-resource<MCP 路径>` 按当前 MCP 路径生成。前端路径与启用标记保存在配置文件的 `gateway.frontends` 下；`GatewayAdapter.update_frontend()` 在复制 `<path>.bak` 后写回配置，并报告 `persisted` / `warning`，`--no-config-write` 只改内存。多个前端必须使用 ASGI（`fastapi`）后端：启用第二个前端时 `--backend httpserver` 会被拒绝，且该后端只能提供 openapi 前端。streamable-HTTP 的 session manager 在 lifespan 启动时创建、关闭时释放。`GatewayAdapter.list_frontends()` 与 `update_frontend()` 是供管理扩展在进程内调用的 API。
- **可运行的 gateway 演示**（#188）：`examples/gateway-demo/` 在同一进程、同一来源上提供 `/openapi`、`/mcp` 与小型 `/ext/gateway` 管理面；客户端密钥保存在静态 JSON 文件中（只存 SHA-256 摘要，仅在创建时返回一次，可撤销），前端可关闭并返回 404。安装了 `toolregistry-hub` 时使用其工具，否则使用三个本地工具。`Dockerfile` 从仓库根目录构建镜像，`walkthrough.sh` 在 `Gateway demo` CI 工作流中对运行中的服务复跑 README 步骤。示例位于 `src` 之外，不进入 wheel 或 sdist。
- **限定作用域的入站 API 密钥**（#186）：`openapi` 与 `mcp` 新增可选的 `--keys-db PATH`，打开基于标准库 SQLite 的密钥存储。密钥包含标签、作用域（命名空间允许列表加单工具允许/拒绝覆盖）、可选过期时间、吊销时间和 `last_used_at`。密钥只由 `keys create` 打印一次，存储中只保留带每密钥独立盐的 scrypt 哈希，因此记录、列表和数据库转储都不包含明文。同一个 principal 解析器在四个入口执行作用域——MCP `tools/list`、MCP `tools/call`、`/openapi.json` 和 OpenAPI 工具路由——过滤 `RouteTable` 视图，并拒绝作用域外的调用（OpenAPI 返回 `403`，MCP 返回 `INVALID_PARAMS`）。每次请求都会读取密钥行，因此吊销和过期在下一个请求生效。`toolregistry-server keys create|list|get|revoke` 是同一 Python API（`ApiKeyStore`、`PrincipalResolver`）的无界面封装，供管理扩展使用；`list` 分页并按最近使用时间排序。静态 `--tokens` 令牌保持完整、不受限的访问权限，属于引导/兼容路径；不传 `--keys-db` 时行为不变，MCP `stdio` 传输会忽略该参数。启用密钥后，`/tools` 与 `/openapi.json` 的 ETag 按凭据区分，并带有 `Cache-Control: private` 与 `Vary: Authorization`。限定作用域的密钥保留 `discover_tools` / `call_deferred` 代理工具对，且两者都执行密钥作用域（详见下方 #195）。
- **gateway 前端支持限定作用域的密钥**（#200）：`toolregistry-server gateway` 接受 `--keys-db PATH`。每个进程只构建一个 `PrincipalResolver`，并传给 OpenAPI 应用、streamable-HTTP 服务器和 SSE 应用，因此 MCP `tools/list`、MCP `tools/call`、OpenAPI 文档和 OpenAPI 工具路由在每个前端都执行密钥作用域，httpserver 后端同样适用。静态 `--tokens` 令牌保持完整、不受限的访问权限；只要配置了任一凭据来源，就会提供 RFC 9728 元数据路由；不传 `--keys-db` 时行为不变，网关关闭时会关闭密钥存储。
- **限定作用域的密钥保留发现代理，且两者都执行作用域**（#195）：`discover_tools` 与 `call_deferred` 不再对限定作用域的密钥移除。发现结果只保留密钥可调用的名称——MCP、FastAPI OpenAPI 应用与 httpserver 后端皆如此——`call_deferred` 在派发前校验 `_target_tool`，作用域外的目标会得到与直接调用完全相同的信息并被拒绝。目标在实时注册表中解析（先精确名，再按注册表顺序取第一个归一化匹配），因为那正是 core 实际调用的对象，因此在配置 diff 推迟路由重建期间注册的工具同样会被判定。无论密钥的命名空间是什么，这对代理都可见——它们注册在 default 命名空间并自行执行目标的作用域——而针对任一名称的显式单工具覆盖仍然生效，声明拒绝的密钥既看不到也无法调用。

- **OpenAPI 源可就地刷新规范文档**（#182）：`SourceManager.refresh(ref)` 会带着 ETag 重新拉取来源保存的 `spec_url`，并把文档交给 core 的 `OpenAPIIntegration.refresh()`。`304` 不做任何改动——不更新 `last_refreshed_at`，不重建路由。文档变化时会对新增、移除与更新的工具做 diff，保持手动禁用的工具仍被禁用，并重新应用命名空间标签、部署 profile 与 `tool_metadata`；spec 正则无法编译的工具会被丢弃并在 diff 中报告。当保存的 base URL 本就来自文档时，移动后的 `servers[0]` 会被采纳，且只有该候选地址接受出站地址策略检查。每次拉取都在 I/O 前重新校验规范 URL；失败时注册表与上一份有效文档保持不变。通过 `POST /ext/gateway/sources/<id>/refresh` 与 OpenAPI 源行上的 **刷新规范** 动作暴露。见[OpenAPI API](guides/openapi.md)。

- **httpserver 版 OpenAPI 应用补齐 FastAPI 组装中剩余的表面**（epic #101）：`/redoc` 从 CDN 提供 ReDoc，版本固定并带 SRI 哈希，运维配置的标题像 `/docs` 一样经过 HTML 转义。应用构建之后注册的工具通过 `RouteTable` 变更监听器即时可调用，无需重启；被移除的工具保留其路由并返回 503，与 FastAPI 的快照行为一致。关闭时会等待进行中的请求完成并移除监听器。默认后端不变；移除 FastAPI 是下一阶段。见[配置](guides/configuration.md)。

- **配置中的按路由参数覆盖会真正生效**（#165）：顶层 `tool_parameters` 块按精确的已注册工具名索引，替换某条路由对外发布并据以校验的 schema，不修改已注册的工具本身。服务器在构建路由表时应用该块，并在注册表每次变化时再次应用：配置热重载会应用、修改或清除条目；source 重试成功后会为它带回的工具应用条目；OpenAPI 刷新会为它新增的工具应用条目。兼容性沿用既有守卫按工具自身的模型判断，因此比模型更严格的覆盖会记日志并跳过，更宽松的会记警告并应用，未注册工具的条目会记日志并跳过；单条条目不会让启动或重载失败。清除条目时即使路由已不存在也会丢弃存储的覆盖，同名工具之后不会再继承它。该块需要 `toolregistry` 0.21.0 或更高版本。见[配置](guides/configuration.md)。

- **网关可绑定 Unix 域套接字并发布 hub endpoint**（#145）：`gateway --socket PATH` 改为绑定 Unix 套接字而不是 TCP 地址（仅 POSIX，优先于 `--host`/`--port`）。两个后端都会在绑定前校验路径——过长 `sun_path`（Linux 107 字节、macOS 103 字节）、非 socket 文件与仍在监听的实例都会被拒绝，崩溃服务器遗留的 socket 会被清除，父目录以 0700 创建。uvicorn 后端在启动完成后立即把 socket 收紧为 0600，因为 uvicorn 自身会把它改成 0666。`toolregistry_server.gateway.endpoint` 定义了常驻 hub 将发布的文档 `<状态根>/hub/<name>.json`——名称、协议主版本、pid、版本、传输方式与地址、`started_at` 及前端路径——原子替换、位于 0700 目录中的 0600 文件，且仅在文件属主为调用者、无组/其他用户权限位、不是符号链接且写入进程仍存活时可读。状态根依次为 `$TOOLREGISTRY_HOME`、`$XDG_RUNTIME_DIR/toolregistry`、`~/.local/state/toolregistry`（Windows 为 `%LOCALAPPDATA%\toolregistry`）。

- **本机 MCP 客户端可共享一个常驻 hub**（#145）：`toolregistry-server local-hub [run|ensure|stop|status]` 把网关作为每机一个进程提供服务，默认绑定 `127.0.0.1` 的随机端口（或用 `--socket PATH`），并以 `--name` 命名（默认 `default`），因此不同名字的 hub 可共存。`run` 前台运行；`ensure` 复用已运行的 hub，或拉起 detached 进程并打印 endpoint；`stop` 向属主发送信号；`status` 报告状态并以 0 或 3 退出。所有权是 `hub/<name>.lock` 上的独占锁，锁文件永不删除，属主 pid 写在 `hub/<name>.pid`，因此陈旧文档不会让 `stop` 误杀无关进程：必须锁、pid 文件与 endpoint pid 三者一致，且公布的地址确实接受连接。文档与日志位于 0700 目录下的 0600 文件；endpoint 文档原子替换并携带协议主版本；读取方会拒绝非常规文件、符号链接、他人所有或组/其他用户可读的文件。`--idle-timeout`（默认 0，即常驻）在指定秒数内既无请求也无打开的 MCP/SSE 会话时退出。收到 SIGTERM 时 hub 会先清理 endpoint 与 pid 文件再退出。`local-hub` 目前仅支持 POSIX；Windows 上动作会被拒绝并提示改用 `gateway`。

- **shim 让单个 stdio 客户端在 hub 重启后仍可用**（#145）：`toolregistry-server hub-shim` 对客户端使用 stdio 的 MCP，并通过 streamable HTTP 转发到指定 hub。hub 不在线时 `initialize` 由本地应答、`tools/list` 为空，因此即使没有任何服务在运行客户端也能启动；调用会先失败一次并返回 MCP 错误 `-32000`，随后 shim 在后台重连（0.25 秒起步倍增到 5 秒，单次尝试受 `--connect-timeout` 限制，默认 5 秒）。重连后 shim 会比较 hub 的工具列表与客户端最近一次拿到的列表（名称、描述与输入 schema），仅在两者不同时发送 `notifications/tools/list_changed`。地址无人接受连接的文档按「没有 hub」处理，shim 会经 `local-hub ensure` 拉起一个（除非给出 `--no-spawn`）；拉起需要 `--config`，且每分钟最多一次。协议主版本不匹配会在开始服务前被拒绝。传输与会话由同一个长生命周期任务持有，因此 hub 死亡不会取消 stdio 服务器；Unix 套接字通过 SDK 自带的 HTTP 客户端访问。

- **共享 hub 上的客户端按密钥隔离**（#145、#223）：声称身份、工作目录或环境的请求头（`x-client-id`、`x-client-identity`、`x-client-cwd`、`x-client-env`、`x-client-environment`、`x-forwarded-user`、`x-remote-user`）会在认证之后以 `400` 拒绝，并连同调用方密钥记录日志，因此身份只能来自凭据。每次调用都按 principal 计数：`--client-concurrency`（默认 8）限制在途调用，`--concurrency-timeout`（默认 30 秒）限制等待时间；密钥上可空的 `max_concurrency`（用 `keys create --concurrency` 设置、`keys set-concurrency` 修改）只能收紧进程值；等待超过超时的调用返回 MCP `-32000`「too many concurrent calls」。每次调用都会记录 `key_id` 与 `client_id`，`/ext/gateway/clients`（面板的 Clients 页）按客户端报告实时计数。`hub-shim` 新增 `--key-file` / `TOOLREGISTRY_HUB_KEY` 与 `--keys-db`，用于拉起需要密钥的 hub。

- **独立 MCP 服务器拥有同样的按客户端配额**（#223 后续）：`mcp` 在 `sse` 与 `streamable-http` 上接受 `--client-concurrency`（默认 8）与 `--concurrency-timeout`（默认 30 秒），按密钥收紧的规则与 gateway 相同，繁忙时同样返回 `-32000`。`stdio` 会校验这两个值但不限流，因为它只服务一个客户端且没有按客户端的凭据。管理面板的 Keys 表单也接受 `max_concurrency`，与 `keys create --concurrency` 一致。

### 变更

- **独立 OpenAPI 服务器变为零依赖，FastAPI 移至 `gateway` extra**（epic #101）：`toolregistry-server openapi` 现在只运行在内联的 `httpserver` 上，因此 `pip install toolregistry-server` 即可提供完整的 OpenAPI 契约，无需任何第三方包。FastAPI 组装移至 gateway 私有的 `toolregistry_server.gateway.openapi_asgi`，只由 gateway 的 ASGI 后端使用；`create_openapi_app` 与 ETag/请求体上限中间件不再能从 `adapters.openapi` 导入。`pyproject.toml` 新增 `gateway = [fastapi, uvicorn]`，`openapi = []` 作为空别名保留；`all` 改为拉取 `[gateway]` 与 `[mcp]`。**破坏性变更**：`openapi` 命令移除 `--backend` 与 `--reload`（两者都只属于 uvicorn；gateway 保留 `--backend`），`OpenAPIAdapter(..., backend=...)` 被移除，`OpenAPIAdapter.app` 现在返回内联的 `httpserver.App` 而不是 ASGI 应用。未安装该 extra 时启动 gateway 会抛出指明 `toolregistry-server[gateway]` 的 `ImportError`。见[OpenAPI API](guides/openapi.md)与[安装](get-started/installation.md)。

- **需要密钥的部署在 MCP 上只接受客户端密钥**（#145、#223）：配置了 `--keys-db` 或在 `local-hub` 模式下，携带静态运维令牌的 MCP 请求会在整条路径上被拒绝（包括 `tools/list`），因为共享凭据无法标识客户端；`--allow-operator-token`（gateway、mcp 与 local-hub）可以显式放行。OpenAPI 与管理面板继续接受运维令牌。`local-hub` 现在要求 `--keys-db`，`hub-shim` 访问需要密钥的 hub 时必须提供密钥文件。

### 修复

- **启动来源现在也会触发 `on_registered`**（#203）：`SourceManager.apply_initial()` 会注册配置中的来源，但从不调用 `on_registered`，因此依赖该钩子做注册后处理的下游——例如 Hub 的 `output_schema` 处理——在启动时不会执行，工具要等到后续一次 diff 才获得这些元数据。现在启动过程会在注册循环结束后以本次注册的全部名称调用一次钩子，位置与一次 diff 相同：在 `tool_metadata` 与部署配置过滤之前。没有任何名称注册时（空配置或全部来源被排除）不调用；钩子抛异常时记录日志，工具保持注册。
- **同名替换会被复查非法 spec 正则，部分丢弃也可见**（#171）：加载时的检查比较的是工具名快照，因此当 source 用同名工具替换已存在的工具时，不会产生*新*名字，替换后的 schema 也就不会被编译——替换引入的坏 `pattern` 会留在注册表中，直到第一次调用才失败。现在改为比较工具对象：本次注册创建或替换的每个名字都会被检查，带非法正则的替换与新工具一样被丢弃。source 的汇总行会报告丢弃数量与工具名（例如 `Loaded OpenAPI tools from '…': dropped 2 tool(s) with an invalid regex: ['a', 'b']`），全部丢弃时的日志也带上数量与列表。`--strict-spec-regex` 与 hub 的 source 失败语义（只有全部丢弃才为 false）不变。
- **httpserver 后端上报真正提供服务的 OpenAPI 路径，注释丢失警告同时覆盖两种格式**（#196）：gateway 之前上报配置的 `/openapi`，但该后端实际上把 OpenAPI 服务在监听根（`/tools`、`/openapi.json`、`/docs`、`/events`）。现在 `list_frontends()` 返回 `path: "/"` 并用 `note` 列出这些路由，`update_frontend()` 返回同样的结构；提交 `"/"` 会被视为「无变更」，因此保存未改动的记录也能成功，其他路径仍会得到「运行期不可修改」的拒绝。持久化仍写入配置中的路径，文件可正常重新加载。`COMMENTS_WARNING` 现在写「注释不会被保留」，而不是只提 JSONC——对 YAML writer 而言旧措辞本就不准确。

- **托管面板按真实客户端计节流键**（#205）：gateway 之前原样转发入站请求头到回环面板，客户端自带的 `X-Forwarded-For` 会原样到达，所有请求看起来都来自 127.0.0.1。现在会丢弃 `Forwarded`、`X-Forwarded-For`、`X-Forwarded-Proto` 与 `X-Forwarded-Host`，改为声明 socket 对端、scheme 以及它看到的 `Host`。当面板绑定回环地址时，gateway 还会把该地址作为受信代理传给面板（`trusted_proxies`，core#431），于是面板的认证节流按转发来的客户端计键：单个客户端耗尽配额不再锁死所有面板用户，不可信对端的伪造请求头也无法换桶。非回环绑定不受信任何人；单租户假设——能连到面板端口的本机进程都是受信对端——记录在常量旁边。该受信代理接线在 `toolregistry` 0.21.0 上生效，在 0.20.1 下限上是无操作。
- **无变更的前端保存不再重写配置**（#209）：httpserver 后端把 openapi 前端上报为 `path: "/"`，而管理界面提交的正是它显示的那条记录，因此一次无变更保存会把路径映射回 `None`，重写文件（丢失注释）并报告 `COMMENTS_WARNING`。现在更新会比较前后记录，当路径与启用标记都没有变化时跳过持久化，返回 `persisted: false, warning: null`；真正的变更仍会写回并仍会报告警告。`path` 的文档字符串说明上报的 `"/"` 表示「不改变路径」。
- **进程权限策略在对外的两个前端上被绕过**（#145、#223）：MCP 与 OpenAPI 的调用路径都直接执行路由处理器，配置好的 `PermissionPolicy` 在那里从未被评估——只有进程内 API 遵守规则。现在两种后端都通过同一个助手解析策略：`ASK` 由配置的处理器应答，否则落到回退结果（默认拒绝）；`call_deferred` 既按自身、也按它将要调用的工具判定。未配置策略的注册表行为不变。
- **SDK v2 上限定作用域的 `tools/list` 返回空**（#145、#223）：v2 的列表处理器在请求上下文之外运行，principal 无法解析，因此作用域内的路由列表为空，而 `tools/call` 正常。处理器现在会在列出之前发布请求上下文。
- **不是 `PermissionPolicy` 的策略此前被静默忽略**（#223 后续）：core 的 `set_permission_policy` 接受任意对象，其进程内路径会调用 `evaluate`，而服务器只执行 `PermissionPolicy` 实例。现在这类鸭子类型策略会按类型各记一次警告，而不是毫无痕迹地被忽略；类型契约本身见 Oaklight/ToolRegistry#467。
- **shim 拉起的 hub 继承了客户端密钥**（#223 后续）：`TOOLREGISTRY_HUB_KEY` 曾被传给 shim 拉起的 hub，使 hub 启动的每个进程都带着它用不到的凭据。子进程环境现在会移除该变量。

## [0.8.0] - 2026-11-08

### 新增

- **来自 spec 的正则可在时间上限内执行**（#160）：新增可选的 `regex` extra（不属于 `all`），为请求校验提供 `pattern_matcher`，代理 OpenAPI 工具的 `pattern` 与 `patternProperties` 得以执行，默认单次 50 ms、每请求 250 ms。`patternProperties` 先对每个 pattern 调用一次（空对象也校验），再对每个 (pattern, key) 调用一次。超时返回 `500`，detail 为 `{"detail": "Tool '<name>' validation timed out"}`；正则无法编译时返回 `500` 与 `"validation failed"`，两者都不回显 pattern。未安装 extra 时行为不变：不执行 spec 正则，含 pattern 的层级继续放宽 `additionalProperties`。安装 extra 会收紧校验，此前因正则被忽略而通过的请求现在可能被拒绝。`--regex-timeout` / `--regex-budget` 配置上限（`0` 关闭执行）；`--strict-spec-regex` 让非法正则终止启动，而不是跳过该 source。
- **路由级覆盖：发布用的参数 schema 与执行提示**（#137）：`RouteTable.override_parameters(name, schema)` 与 `override_execution_hints(name, hints)` 可改变单个路由发布的内容，而不改动注册表中的 `Tool` 或其 `schema_hash`。`RouteEntry` 通过 `served_parameters_schema` / `served_execution_hints` 暴露结果，两个适配器都读取该视图，因此 MCP 的 `inputSchema` / `annotations` 与 OpenAPI 的请求 schema / `x-` 扩展保持一致。`{}` 会抑制所有注解/扩展；`None` 清除覆盖。覆盖在 `refresh()` 与 `refresh_all()` 后仍然保留，并会通知监听者，因此 ETag 与 `tools/list_changed` 能反映变化。这取代了包裹私有 `tools/list` handler 的做法。
- **OpenAPI 适配器新增零依赖 HTTP 后端**（#127、#128，epic #101）：`--backend httpserver`（或 `OpenAPIAdapter(..., backend="httpserver")`）在内联的 `httpserver` 上提供完全相同的线上契约——工具路由、带 ETag/`304` 的 `/tools` 与 `/openapi.json`、`/docs`，以及 SSE 的 `/events`——且无需安装 FastAPI/uvicorn。默认仍是 `fastapi`；`--reload` 在新后端上会明确提示不支持。返回值统一用 core 的 `ToolResultJSONEncoder` 序列化，dataclass、pydantic 模型、集合、日期时间与嵌套容器都与 FastAPI 路径产出相同的 JSON 形状；`bytes` 依旧按设计使用 base64。
- **两种后端的差分比对测试**（#129）：同时启动两个实现并通过真实 socket 发送同一批请求，断言状态码、`ETag` 与响应体字节完全一致，覆盖工具调用、错误结构、条件请求、404/405、禁用工具的 503 以及三种鉴权情形。

### 变更

- **core 下限提升到 0.20.1，兼容层已移除**（#159、#154）：`toolregistry>=0.20.1,<1.0.0`。`register_openapi_source()` 直接传入 `allow_local_files=True`，不再探测加载器签名；OpenAPI 后端直接使用 core 的 `ToolResultJSONEncoder`：非有限兜底编码器与能力探测已删除，工具结果中的 `NaN`、`Infinity` 与非有限 `Decimal` 在两个后端上都输出 `null`。最低 core 版本由安装依赖强制；早于 0.20.1 的 core 不再支持。0.20.1 是本轮补丁基线：包含 netpolicy 特殊网段修复（#425）与 discovery 再入修复（#428），因此 0.8.0 不支持 0.20.0。
- **配置中的 OpenAPI source 现在会遵循 `allow_private_hosts`**（#176）：配置加载器接受该键，但 `register_openapi_source()` 从未把它传下去，因此指向回环或私网地址的 spec／服务器 URL 仍会被拒绝。现在该标记同时传给 `load_openapi_spec()`（spec 拉取）和工具使用的 `HttpClientConfig`；客户端在请求前校验实际使用的 base URL（`servers[0]` 或配置的 `base_url`）。它只作用于该 source；不设置或为 `false` 时仍保持默认拒绝。
- **配置中的 MCP source 可以访问私网地址**（#168）：`register_mcp_source()` 此前没有传递 `MCPSource.allow_private_hosts`，因此配置里写了 `allow_private_hosts: true` 仍会被 core 的出站地址检查拒绝。现在该标记随注册调用一起传递。它只作用于该 source 的 HTTP、SSE 与 WebSocket 传输；不设置或设为 `false` 时仍保持默认拒绝。该拒绝信息会点名 `allow_private_hosts`，且不会打印解析出的地址，地址只保留在异常的 `addresses` 属性上。该字段需要 core 0.20.0，现已由安装下限强制。
- **非法 spec 正则现在只丢弃受影响的工具**（#171）：加载期会编译 OpenAPI source 工具 schema 中的每个 `pattern` 与 `patternProperties` 键。此前一条非法正则会移除该 source 的全部工具；现在只丢弃自身 schema 含该正则的工具，每个都记录错误日志（工具名、schema 路径、pattern），只有没有任何工具存活时才把 source 报为失败。`--strict-spec-regex` 保留整源失败语义并终止启动。加载期 walker 也不再把这些映射中**名为** `default`、`example`、`enum`、`const` 的属性或定义当作数据关键字，因此 `{"properties": {"default": {"pattern": "("}}}` 这类 schema 会被检出。
- **默认只发布显式声明的执行提示**（#136）：`READ_ONLY` / `DESTRUCTIVE` 标签可能是为本地权限策略选择的，发布解析后的映射会让该标签变成面向客户端的自动批准声明。`served_execution_hints` 现在优先使用 `Tool.declared_execution_hints`；只有 `RouteTable` 通过 `emit_derived_execution_hints=True` 或 `set_emit_derived_execution_hints(True)` 显式选择加入时，才会发布由标签推导的提示。显式声明的提示不受影响；由于两个适配器读取同一视图，MCP 与 OpenAPI 遵循相同策略。在尚未提供 `declared_execution_hints` 的 core 上，服务端会从 `ToolMetadata` 的提示字段重建相同映射（这些字段在 0.19.x 下限中已存在），因此无需等待 core 发布即可生效；更旧的 core 则不发布任何声明。
- **比工具模型更严格的参数覆盖会被拒绝**（core #384）：对 model-backed 工具，`override_parameters` 现在拒绝新增 `required`、收紧 `minimum`/`maximum`/`minLength`/`maxLength`、修改 `pattern`、收窄或改变 `enum`、或收窄或改变属性类型的覆盖，因为工具的校验模型不会执行更严格的契约。更宽松的覆盖会保存并发出 `UserWarning`。现有的更严格覆盖需要放宽或改用代理工具；代理工具按发布的 schema 校验，不受影响。拒绝由程序化的 `override_parameters` 调用抛出。`toolregistry-server` 自身不会从配置应用路由参数覆盖，因此升级不会仅因此导致启动失败；下游加载器若确实应用这些覆盖，应捕获 `ValueError`、记录工具名与原因、跳过该条覆盖，使服务仍能启动。
- **OpenAPI 请求校验不再依赖 pydantic 模型**（#123，epic #101）：`_schema_to_pydantic`、`_resolve_type` 以及 `__annotations__` 的修补全部移除。请求体现在改走两条路径：由函数签名生成的工具直接调用 `Tool.validate_parameters()`——与 `invoke` 相同的类型转换与未声明键过滤；代理工具（MCP / OpenAPI / LangChain，没有 `parameters_model`）则使用内联的 `jsonschema.schema_validate()`。两者都沿用既有的 422 `{"detail": [...]}` 结构（含 `loc` / `msg` / `type`），客户端错误处理无需改动。非 JSON 对象（数组、字符串、数字、`null`、表单提交）现在返回 422，而不是在参数处理阶段失败。
- **`/openapi.json` 由 `RouteTable` 构建器生成**（#124，epic #101）：文档改由 `build_openapi_schema(route_table)` 生成，而不再通过 FastAPI 的 `get_openapi()` 遍历生成的 pydantic 模型，应用发布的文档与独立构建器输出的文档不会再出现偏差。被禁用的路由天然不在文档中。
- **内联 jsonschema 更新到 0.4.4**：内置校验器升级到 zerodep 0.4.4，公开 API 不变。

### 修复

- **请求校验不再阻塞 httpserver 的事件循环**（#161）：`_validate_arguments` 过去在 async handler 中同步执行，请求体或 schema 较大时会卡住 SSE 流与同进程的其他请求。两个 OpenAPI 后端现在都在工作线程中校验：httpserver handler 与 FastAPI 异步端点使用 `asyncio.to_thread`，FastAPI 同步端点本来就在其线程池中运行。`HTTPException` 仍以相同的 422 结构返回客户端。
- **OpenAPI 后端的工具失败日志重新包含堆栈**（#162）：内联 `structlog` 的处理器链没有 `format_exc_info`，`logger.exception()` 到达 `ConsoleRenderer` 时只剩 `exc_info=True`，堆栈被丢弃。两个后端现在与 MCP 路径一样显式传入 `exception=traceback.format_exc()`；FastAPI 适配器改用内联 logger，不再使用标准库 `logging`，以便接受该关键字。返回给客户端的 500 响应体不变。
- **OpenAPI 请求校验不再执行来自 spec 的正则**（core #384）：OpenAPI 文档中的 `pattern` 或 `patternProperties` 可能发生灾难性回溯并卡住工具调用，因为 Python 的 `re` 没有超时。代理工具现在使用去掉这些关键字的副本校验（移除 `patternProperties` 时同层 `additionalProperties: false` 会放宽），而 `/openapi.json`、MCP 的 `inputSchema` 与路由 ETag 仍发布原始约束。覆盖保留其正则；字段格式以上游 API 为准。同一批修复中，`additionalProperties: {}` 不再被当作 `False`：空 schema 现在允许额外字段，与 override 路径一致，而不是在校验中接受、随后又被过滤掉。
- **operator 配置中的本地 OpenAPI 路径现在可以加载**（core #376）：core #376 让 `load_openapi_spec()` 默认拒绝本地路径，除非调用方显式开启，而 `register_openapi_source()` 没有开启，因此指向本地文件的 `openapi` 源不会注册任何工具，只记录一条警告。现在服务端会传入 `allow_local_files=True`；面板输入仍然只接受 http(s)。
- **httpserver 后端的请求体上限可配置**（#134）：内联后端此前继承 1 MiB 上限，参数超过该值的工具调用在 FastAPI 后端可用，在 httpserver 后端却返回 413。现在可用 `--max-body-size BYTES` 与 `OpenAPIAdapter(max_body_size=...)` 设置该上限；默认仍为 1 MiB，非正值会抛出 `ValueError`，超限请求返回不含 traceback 的 JSON `413`。如果请求体大到服务端拒绝时客户端仍在写入，仍可能表现为连接重置——排空未读请求体必须在内部服务端中完成。
- **核心层覆写现在会传达到所有对外发布的 schema**：`ToolRegistry.override()` 会替换
  `Tool`，而 `RouteEntry` 持有它的直接引用，但 `RouteTable._on_registry_change()` 忽略了
  `ChangeEventType.OVERRIDE`。因此 MCP 的 `tools/list` 与 OpenAPI 路由仍保留被替换的描述、
  标题与注解。现在 `OVERRIDE` 与 `METADATA_UPDATE` 同等处理：按名称从已安装的工具重建该路由，
  描述与 `title` 一并更新，并通知监听者。订阅变更的客户端会收到 `tools/list_changed`，
  其余客户端在下一次 `tools/list` 时看到新定义。由
  `tests/test_route_table.py::TestRouteTable::test_override_replaces_the_route_and_notifies`
  （override、restore）与
  `tests/test_mcp_session.py::TestBackwardCompatibility::test_override_reaches_list_tools_title`
  （MCP `tools/list`）固定。
- **路由级覆盖会被校验并具有权威性**（#138）：覆盖现在是一份经校验的副本。`override_parameters` 要求对象 schema（接受 `["object", "null"]`），把省略的 `additionalProperties` 规范化为 `false`，从工具的校验模型补齐 `required`，当覆盖缺少模型必填字段时发出警告，并拒绝模型型工具无法执行的带类型 `additionalProperties`。OpenAPI 适配器在走校验模型之前先检查实际发布的 schema，因此覆盖未声明的键会以 `extra_forbidden` 被拒绝，而不会静默传给可调用对象。
- **两个 OpenAPI 后端的非有限工具结果现在都是严格 JSON**（#130、#135）：FastAPI 通过 pydantic 序列化工具结果，把非有限 `Decimal` 写成字符串 `"NaN"`，而 httpserver 则写出裸 `NaN`。两个后端现在都用 `adapters.openapi.serialisation.encode_tool_result()` 编码结果，非有限浮点数与 `Decimal` 一律输出 `null`。编码器就是 core 的 `ToolResultJSONEncoder`，因此默认矩阵与 `core-master` 任务上的投影一致（#159）。由于共用同一个编码器，`bytes` 结果在两个后端上都是 base64（FastAPI 此前按 UTF-8 解码），集合按 `repr` 排序，工具响应的 `Content-Type` 在两个后端上都是 `application/json; charset=utf-8`。
- **500 响应不再回显异常文本**（#147、#150）：两个后端此前都把 `str(exc)` 作为执行错误 detail 返回，其中可能含连接串、内部路径与上游 URL。现在执行错误返回点名工具的稳定消息，完整异常只写入服务端日志，不可序列化的结果同样处理。FastAPI 后端遇到意外的 500 时改为返回与 httpserver 相同的 JSON `{"detail": ...}` 结构，而不是纯文本。
- **MCP 工具失败不再泄漏异常文本**（#153）：此前工具异常会以 `str(e)` 作为 `isError` 结果返回客户端。现在客户端只会收到稳定的 `Tool '<name>' execution failed` 消息，完整异常与堆栈只写入服务端日志。`INVALID_PARAMS` 等协议级错误不变。

### 安全

- **OpenAPI 后端加固凭据比较与 `/docs` 页面**（#149）：两个后端（FastAPI 依赖与 httpserver）都用 SHA-256 摘要配合 `secrets.compare_digest` 比较 bearer 凭据，并逐一比较所有已配置 token，因此匹配位置不会泄漏。operator 提供的 `/docs` 标题会做 HTML 转义，Swagger UI 固定为 5.34.1，两个 CDN 资源都带 SRI 哈希。`/events` 默认最多 64 个并发订阅者（`0` 关闭该端点，负值报错）；超出返回 503，不再无限增长队列集合。

## [0.7.0] - 2026-10-23

### 新增

- **不依赖 FastAPI 的 OpenAPI 文档构建器**：`toolregistry_server.adapters.openapi.spec.build_openapi_schema(route_table)` 直接从 `RouteTable` 生成 OpenAPI 3.1 文档，为每个启用路由输出一个 `POST` operation，其 `operationId`、`summary`（描述截断到 120 字符）、命名空间标签、内联参数 schema、`x-*` 执行提示扩展，以及 `/tools` 与 `/events` 两个 meta operation 均与 FastAPI 应用发布的一致。被禁用的路由直接不出现，因此无需事后再过滤。每个 operation 还包含响应契约——`200` 携带工具声明的 `outputSchema`（未声明时为空 schema），`422` 内联 `{"detail": [...]}` 校验错误结构——并可通过 `security_schemes` / `security` 参数输出 `components.securitySchemes` 与文档级的鉴权要求，使 Bearer 鉴权在移植后依然被描述。这是从适配器中移除 FastAPI 的文档生成部分（epic #101）；在移植完成前 `/openapi.json` 仍由 FastAPI 提供。逐路径比对的测试会解析 FastAPI 的 `$ref`、去掉 pydantic 的 `title` 键，并比较请求体与响应体。
- **MCP 工具注解与标题**（#280）：`tools/list` 现在会带上 `Tool.metadata.title` 对应的 `title`，以及来自 `Tool.execution_hints` 的 `annotations`（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint`）。未声明的提示保持缺省，因此没有做出任何声明的工具仍保持最小的 `{name, description, inputSchema}` 定义。MCP SDK v1（camelCase）与 v2（snake_case）的 Python 字段拼写不同，但两者序列化后都是规范中的 camelCase JSON 键。
- **OpenAPI 操作扩展与路由访问器**（#280）：生成的 operation 会带上 `x-read-only`、`x-destructive`、`x-idempotent`、`x-open-world` 与 `x-title`，与 MCP 的 `annotations` 保持一致；未声明的提示不会输出。`RouteEntry` 新增 `title` 与 `execution_hints` 属性，使两个适配器读取同一份元数据，而不再直接访问 `route.tool`。
- **MCP 子命令新增 `--server-url`**（#78）：用于设置 OAuth protected-resource 元数据中的公网 URL。此前只能通过 `adapter.run(server_url=...)` 传入，因此用 CLI 部署在反向代理之后的实例无法声明一个客户端可访问的源，只能退回监听地址。此外，当即将声明的 URL 来自通配监听地址（`0.0.0.0`、`::`）时，服务器会在启动时输出警告。
- **MCP 子命令新增 `--tokens`**（#99）：适配器本来就接受 `tokens_path`，文档也写明了该参数，但只有 `openapi` 子命令定义了它，导致 `mcp --transport http --tokens tokens.txt` 在 argparse 阶段直接失败。`API_BEARER_TOKEN` 环境变量的用法保持不变。
- **MCP `serverInfo` 带上版本号与使用说明**（#79）：`initialize` 返回的 `serverInfo.version` 一直是空的，因为适配器从未向 SDK 传入版本。现在会填入当前安装的 `toolregistry-server` 版本，嵌入方也可以传入自己的版本——`App` 与 CLI 会转发 `ServerIdentity.version`，因此 Hub 声明的是 Hub 的版本而非 server 库的版本。当服务提供 `discover_tools` 时，响应还会带上 `instructions`，说明「先 `discover_tools` 再 `call_deferred`」的两步延迟工具流程——此前客户端只能从工具描述中自行推断。
- **MCP SDK v2 上开始提供 `subscriptions/listen`**（#107）：2026-07-28 协议没有常驻通知通道，SDK 会丢弃在连接上发送的 `notifications/tools/list_changed`，因此 modern era 客户端永远不知道工具列表发生了变化。适配器现在注册 SDK 的监听 handler 并挂接进程内总线，每次路由表变更都会发布 tools-list-changed 事件，打开监听流（SEP-2575）的客户端即可收到并重新拉取 `tools/list`。旧版协议客户端仍走原有的 session 通知路径；没有监听钩子的 SDK 版本不受影响。

### 变更

- **核心依赖下限提升到 `toolregistry>=0.19.0`，discovery/profile 回归测试转为强制执行** (#115)：服务端现在要求会在禁用事件时使发现索引失效的那条 core 版本线，因此 `apply_profile()` 之后不会再留下仍可被发现的已禁用工具。测试不再探测已安装的 core 版本、也不再在旧版本上跳过，而是无条件运行。
- **`tools/list` 默认缓存五分钟**（#114，**行为变更**）：服务器已提供 `subscriptions/listen`（#110），监听变更的客户端会在每次变更时使缓存失效，因此 `ttlMs` 默认值改为规范示例中的 `300000`，而不再是 `0`。不监听变更的客户端会在最多五分钟内使用缓存列表；`--tools-list-ttl-ms 0` 可恢复为每次重新获取。`cacheScope` 仍为 `private`。
- **`tools/list` 缓存提示可配置**（#83）：新增的 `--tools-list-ttl-ms` 与 `--tools-list-cache-scope` 用于设置 `tools/list`（SDK v2）的 `ttlMs` / `cacheScope` 提示，此前只能通过适配器参数传入且从未有人传过。默认仍为 `ttlMs: 0`（「永不缓存」），直到 `notifications/tools/list_changed` 在 SDK v2 上得到验证（#107）——在失效通知不可用时启用缓存，会让客户端在缓存期内一直显示已不存在的工具。`cacheScope` 默认为 `private`，因为实际提供的工具集合取决于 profile 与授权。
- **未知或已禁用的工具属于协议错误**（#81，对 MCP 客户端而言是**行为变更**）：当 `tools/call` 调用的工具不存在或当前处于禁用状态时，现在返回 JSON-RPC 错误 `-32602`（Invalid params），而不再是带 `isError: true` 的 `CallToolResult`。此时请求本身无效，宿主不应把它当作工具结果回传给模型。工具执行失败仍返回 `isError: true`，以便模型读取错误信息并调整做法。该行为在 MCP SDK v1 与 v2 上一致。

### 修复

- **dataclass 工具结果按结构化形式序列化**（#187、#192）：`_serialize_result` 原先使用 `json.dumps(..., default=str)`，返回 `list[SearchResult]` 的工具因此把 Python `repr` 字符串数组交给模型——既不可机器解析，也无法按字段索引。现在 dataclass（顶层或嵌套）、datetime、enum、Path、bytes 与 set 都会编码为对应的 JSON 形式，`str` 仅作为最后兜底。
- **一次 `tools/call` 只解析一次路由**（#97）：此前路由被解析两次——一次在 SDK v1 的预分发钩子中，一次在 handler 中。若两次解析之间工具被禁用，两代 SDK 会对同一请求给出不同答案：v1 返回 `isError` 结果，v2 返回 `-32602` 协议错误。现在钩子解析出的路由会传递给 handler。
- **工具列表变更通知改为跟踪连接而非单次请求**（#108）：在 MCP SDK v2 上，每个请求都会得到一个新的 `ServerSession`，因此 `list_tools` 登记的 session 在任何变更事件发生前就已被回收，跟踪集合始终为空。现在记录的是底层连接，其生命周期与客户端一致。面向 modern era 连接的推送仍需要回传通道（#107），所以这是前置修复而非完整修复。
- **只跟踪真正能收到变更事件的连接**（#111）：自 #108 起 `tools/list` handler 跟踪 `session._connection`，但在 2026-07-28 路径上该对象是每个请求新建的，且没有变更通知通道，因此每次 `tools/list` 都会留下一条永远不会释放的死记录。现在会跳过 modern era 连接（单次交换 HTTP 与 modern duplex 均是如此）；这些客户端由 `subscriptions/listen` 服务（#110）。握手时代客户端仍会被跟踪。
- **事件循环之外的路由变更不再遗留未等待的协程**（#117）：通知调度器在检查是否存在运行中的事件循环之前就创建了协程，因此在同步代码中构建服务器或修改路由表会触发 `RuntimeWarning: coroutine ... was never awaited`。现在只有存在可运行的事件循环时才会创建协程。
- **`initialize` 不再宣传已禁用的发现工具链**（#112、#113）：只要路由表中存在 `discover_tools` 就会附带默认 `instructions`，即使某个 profile 已将其禁用，客户端因此被告知去调用一个会返回 `-32602` 的工具。现在要求 `discover_tools` 与 `call_deferred` 均处于启用状态。
- **源级 `include`/`exclude` 过滤会下传**（#88）：配置加载器会解析这两个字段，但 `register_mcp_source()` 与 `register_openapi_source()` 从未把它们传下去，导致配置了过滤的远程源仍会注册全部工具。现在原样下传（显式空元组仍表示「什么都不匹配」）。生效前提是所安装的 `toolregistry` 提供这些字段；在旧版 core 上服务器行为保持不变。
- **MCP extra 的下限提高到 `mcp>=1.22.0`**（#95）：低于 1.22 的 SDK 版本会导入一个 pydantic 2.12+ 已移除的内部符号（`eval_type_backport`），因此依赖解析落在 1.17–1.21 时，安装出来的包在执行 `import mcp.server.lowlevel` 时会直接失败。1.21 失败、1.22 可导入，因此下限取在该边界上。`test-mcp-v1` CI 任务现在安装声明的下限版本，并打印实际测试到的版本。
- **启动横幅不再污染 stdio 数据流**（#80）：`print_banner()` 原先写入 stdout，而在 MCP stdio 传输下 stdout 就是 JSON-RPC 通道——客户端会在消息之间读到横幅字符画，有时甚至出现在首批响应之后。现在横幅改写到 stderr，与日志同流，并且 `print_banner()` 新增可选的 `file` 参数。`--no-banner` 仍可完全关闭横幅。Hub 调用的是同一辅助函数，因此无需改动 Hub 代码即可修复——但要等它安装的 `toolregistry-server` 升到包含该修复的版本之后才会生效。

### 安全

- **禁用原因不再泄露部署 profile**（#84）：`apply_profile()` 原先把 `Disabled by profile 'remote'` 作为工具的禁用原因存储，而该字符串会经由 MCP 的 `tools/call` 错误以及 core 抛出的 `RuntimeError` 传到调用方。现在存储的原因是中性的 `"not available on this server"`，profile 名称只在服务端日志中记录。

## [0.6.0] - 2026-09-15

### 新增

- **`call_deferred` 集成**：`toolregistry` core 的 `call_deferred` 代理工具可通过 MCP 和 OpenAPI 适配器透明暴露（需启用工具发现）。MCP 客户端可在通过 `discover_tools` 发现 schema 后调用延迟工具。
- **OpenAPI 适配器支持 `additionalProperties`**：当 JSON Schema 声明 `additionalProperties: true` 时，`_schema_to_pydantic` 生成带 `extra="allow"` 的 Pydantic 模型，支持 `call_deferred` 等接受 `**kwargs` 的代理工具。
- **下划线前缀字段处理**：`_schema_to_pydantic` 通过 Pydantic 别名映射 `_` 前缀字段名（Pydantic 禁止前导下划线）。别名冲突检测支持双向检查，冲突时抛出 `ValueError`。
- **`CompatProxy` MCP SDK 兼容层**：透明包装器，自动解析 MCP SDK 对象上的 snake_case 和 camelCase 属性名。`create_test_client` 自动包装结果，测试代码在 MCP SDK v1（camelCase）和 v2（snake_case）间无缝运行。
- **MCP 和 OpenAPI 源注册测试**：为 `registry_builder` 的 `register_mcp_source` 和 `register_openapi_source` 增加测试覆盖。
- **Schema 指纹和通知**：`/tools` 端点暴露 `schema_hash` 和 `last_refreshed_at`。路由表变更时向已连接的 MCP 会话推送 `tools/list_changed` 通知。
- **测试发布工作流**：新增向 Test PyPI 发布开发版本的 CI 工作流。

### 变更

- **冻结数据类兼容** （对直接修改 `Tool`/`ToolMetadata` 的下游代码为**破坏性变更**）：`_apply_ns_tags` 使用 `_replace_tool_metadata()` 替代直接属性赋值。`RouteEntry` 直接引用冻结的 `Tool` 而非复制字段，`parameters_schema` 作为 `cached_property`。
- **两层 Schema 模型注释更新**：MCP 和 OpenAPI 适配器中的 `toolcall_reason` 剥离注释已更新，反映 `tool.parameters` 现在是干净 schema，`get_schema()` 按需注入 `toolcall_reason`。
- OpenAPI 端点使用 `model_dump(by_alias=True)` 保留原始 JSON 键名。
- `toolregistry` 最低版本要求提升至 `>=0.18.0`。

### 修复

- SSE 队列溢出改为 debug 级别日志，不再静默丢弃。
- 修复所有测试中 MCP SDK snake_case/camelCase 字段访问兼容性。

## [0.5.0] - 2026-08-25

### 新增

- **原生多模态内容支持**（#58、#59）：MCP 适配器现在将内容块列表转换为原生 MCP 类型，而非 JSON 转储为文本。返回图片、音频、资源链接或嵌入资源的工具现以实际的 `ImageContent`、`AudioContent`、`ResourceLink` 和 `EmbeddedResource` 类型传递。
- **`outputSchema` / `structuredContent`**（#61、#65）：工具可通过 `metadata.extra['output_schema']` 声明输出 schema。schema 在 `tools/list` 中作为 `outputSchema` 发布，工具结果在文本内容块之外以 `structuredContent` 返回——按 MCP spec 2026-07-28 支持客户端验证。
- **`tools/list` 缓存提示**（#62、#64）：`route_table_to_mcp_server()` 和 `MCPAdapter` 接受 `list_tools_ttl_ms` 和 `list_tools_cache_scope` 参数。客户端可缓存工具目录以减少重复获取，提高 LLM prompt 缓存命中率。
- **音频、resource_link 和嵌入资源内容类型**（#59）：完整的 MCP 2026-07-28 内容类型覆盖——全部五种类型（`text`、`image`、`audio`、`resource_link`、`resource`）均原生支持。未知的未来类型优雅降级为 JSON `TextContent` 并附带警告。

### 变更

- `CallToolHandler` 返回类型使用 `mcp.types.ContentBlock` 联合类型替代 `list[Any]`。
- MIME 类型提取通过 `_get_mime_type()` 辅助函数在所有内容块类型间统一。
- `toolregistry` 最低版本要求提升至 `>=0.16.0`。

### 修复

- 对多模态内容块结果跳过 `structuredContent` 以避免 spec 违规。
- 将未知内容块类型降级为 `TextContent` 而非静默丢弃。
- 对齐返回类型注解与 `MCPContentBlock` 类型别名。

## [0.4.3] - 2026-08-06

### 新增

- **MCP SDK v2 兼容**（#56）：服务端适配器同时支持 MCP SDK v1 (1.x) 和 v2 (2.x)。依赖 pin 放宽至 `mcp>=1.17,<3`。新增 `_compat.py` 兼容层透明处理 API 差异。

### 变更

- `toolregistry` 最低版本要求提升至 `>=0.15.0`。

## [0.4.2] - 2026-07-16

### 修复

- **将 `headers` 从 MCPSource 配置传递至 `register_from_mcp`**：`MCPSource.headers` 被配置加载器解析但从未转发至 `register_from_mcp()`，导致配置文件中的 MCP 服务器 header 认证无效。
- **`_FunctionToolWrapper` 中 await 协程**：修复工具 wrapper 在 OpenAPI/MCP 端点中返回协程而非普通值时的 session 注入崩溃。

### 变更

- `toolregistry` 最低版本要求提升至 `>=0.14.0`。

## [0.4.1] - 2026-06-26

### 修复

- 捕获 OpenAPI 端点中的工具异常，返回结构化 HTTP 500 而非未处理错误（#49）。
- 在 CI lint 中安装完整依赖，移除过时的 `ty: ignore` 注释。

### 变更

- 固定开发工具版本：ruff==0.15.20、ty==0.0.54、complexipy==5.6.1。

## [0.4.0] - 2026-06-22

### 新增

- **`ServerIdentity` + `CLI` 类**：下游包现可通过子类化 `CLI` 构建完全自定义的命令行入口，无需重新实现参数解析逻辑（[#39](https://github.com/Oaklight/toolregistry-server/pull/39)）。
- **`configure_subparsers()` 钩子**：`CLI.create_parser()` 在构建 `openapi`/`mcp` 子命令后调用 `configure_subparsers(subparsers)`，为子类提供干净的扩展点，无需访问 argparse 私有 API（[#47](https://github.com/Oaklight/toolregistry-server/pull/47)）。
- **`run_cli()` 可复用主循环**：独立的 `run_cli()` 辅助函数封装了完整的解析-分发生命周期，下游可直接嵌入 CLI 循环而无需子类化。
- **CLI 参数构建器作为公开 API**：`OpenAPIAdapter.add_cli_arguments()` 和 `MCPAdapter.add_cli_arguments()` 现已纳入公开接口，下游 CLI 可直接复用标准参数集。
- **Streamable HTTP 传输的 Bearer 令牌认证**：MCP 适配器现对 `streamable-http` 传输强制执行 Bearer 令牌认证，与既有的 SSE 认证行为保持一致。

### 变更

- **`App` 类 + `Adapter.create_and_run()`**：`App` 类现为编程使用的标准入口；`Adapter.create_and_run()` 提供单次调用的通用分发路径（[#42](https://github.com/Oaklight/toolregistry-server/pull/42)）。
- **默认 `App` 延迟初始化**：模块级 `serve_openapi` / `serve_mcp` 便捷函数现在首次调用时才创建默认 `App` 实例，避免仅使用 CLI 路径时产生冗余实例（[#47](https://github.com/Oaklight/toolregistry-server/pull/47)）。
- **适配器与 CLI 内部重构**：Banner 逻辑已提取，CLI 参数移入各适配器，`cli`/`auth` 模块结构扁平化，包布局更整洁（[#42](https://github.com/Oaklight/toolregistry-server/pull/42)）。

### 修复

- 对令牌集合进行显式的 list-to-set 转换，避免有序可迭代对象静默去重导致的问题。

## [0.3.3] - 2026-05-31

### 修复

- 在 `RouteTable` 边界规范化路由参数 schema，使所有服务适配器都收到标准 object schema。
- 确保 MCP `tools/list` 响应始终输出 object 形态的 `inputSchema`。
- 增强 OpenAPI 请求模型生成逻辑，兼容空 schema 或非 object 参数 schema。
- 将 `toolregistry` 最低版本要求提升至 `>=0.11.1`，以获得 core 包中的 schema 生成修复。

## [0.3.2] - 2026-05-28

### 变更

- `toolregistry` 最低版本要求提升至 `>=0.11.0`，下游包可依赖最新的 `ToolConfig` 元数据字段。
- 将 complexipy pre-commit 钩子切换为官方 `complexipy-pre-commit`，并使用明确的文件过滤。

## [0.3.1] - 2026-05-19

### 新增

- 路由列表现在会过滤 deferred 工具，与服务端注册表的渐进式披露行为保持一致。
- 部署 profile 过滤现在支持通过配置文件覆盖。

### 变更

- `toolregistry` 最低版本要求提升至 `>=0.10.2`。

## [0.3.0] - 2026-05-18

### 新增

- **`--profile` CLI 标志**：基于部署场景的标签过滤。`--profile remote` 通过 `ToolRegistry.disable_by_tags()` 禁用带 `file_system`、`destructive` 或 `privileged` 标签的工具；`--profile local` 不做任何过滤。`profile` 参数同样在 `run_openapi_server()` 和 `run_mcp_server()` 中以编程方式暴露（[#30](https://github.com/Oaklight/toolregistry-server/issues/30)）。
- **`create_registry_from_config()` 支持 post-register hook**：函数新增可选参数 `post_register_hooks: list[PostRegisterHook] | None`。hooks 在任何 source 加载前注册到 `ToolRegistry`；hook 返回非空字符串时自动 disable 对应工具（[#31](https://github.com/Oaklight/toolregistry-server/issues/31)）。
- **`apply_profile(registry, profile)`**：新增公开辅助函数，可对任意 `ToolRegistry` 应用命名的 profile 过滤。profile→tag 映射通过 `PROFILE_DISABLE_TAGS` 字典管理，便于扩展。

### 变更

- `toolregistry` 最低版本要求提升至 `>=0.10.1`，以获取 `disable_by_tags()` 和 `add_post_register_hook()`。

## [0.2.2] - 2026-05-18

### 变更

- **`run_openapi_server()` 和 `run_mcp_server()` 支持传入预构建的 registry**：两个函数新增可选参数 `registry: ToolRegistry | None`。当提供该参数时，`config_path` 将被忽略，`create_registry_from_config` 不会被调用，下游包可直接注入自定义 registry 而无需重新实现完整的启动流程（[#28](https://github.com/Oaklight/toolregistry-server/issues/28)）。

## [0.2.1] - 2026-05-10

### 变更

- 将零依赖 vendored 模块重组至 `_vendor/` 子包，结构更清晰。
- 将 `loguru` 替换为轻量级 vendored structlog shim，消除外部日志依赖。
- 将 `complexipy` 切换为本地 pre-commit 钩子。

### 修复

- 将 `_vendor/` 目录从 `ruff` 检查中排除，避免对 vendored 代码产生误报。

## [0.2.0] - 2026-05-06

### 新增

- **统一配置系统**：`run_openapi_server()` 和 `run_mcp_server()` 现支持通过 `--config` 参数从 JSONC/YAML 配置文件加载工具，支持 Python 类/模块、MCP 服务器和 OpenAPI 端点三种来源，以及拒绝列表/允许列表过滤（[#24](https://github.com/Oaklight/toolregistry-server/issues/24)）。

### 变更

- 适配 `toolregistry >= 0.9.1` API 变更（废弃的 `toolregistry.openapi` 导入路径已迁移至 `toolregistry.integrations.openapi`）。

## [0.1.3] - 2026-04-15

### 新增

- **MCP 会话上下文透传**：工具处理函数现可接收 MCP 会话上下文对象，支持有状态的工具实现。

### 修复

- 在 OpenAPI 适配器将输入传递给处理函数前，剔除框架注入的字段（如 `__mcp_session__`），避免意外的关键字参数错误。
- 将 `python-dotenv` 替换为零依赖的 vendored dotenv 加载器，消除外部依赖。
- 现要求 `toolregistry >= 0.6.1` 以获取 kwargs JSON Schema 修复。

## [0.1.2] - 2026-03-22

### 新增

- **MCP 适配器参数校验**：`RouteEntry` 现在携带来自 `Tool` 的 `parameters_model`，在调用处理程序前通过 Pydantic 进行类型强转（例如字符串 `"8"` → `int(8)`）。修复了与将所有参数序列化为字符串的 MCP 客户端（如 Codex）的兼容性问题。

### 变更

- MCP `call_tool` 处理程序现使用 `validate_input=False` 绕过 MCP SDK 的严格 JSON Schema 校验，将类型验证委托给 Pydantic 更宽松的类型强转机制。

## [0.1.1] - 2026-03-18

### 修复

- **RouteTable 与 ToolRegistry 同步**：RouteTable 现在能正确同步 ToolRegistry 的外部状态变更（例如在适配器层之外添加/移除/切换工具）。
- **命名空间级别的启用/禁用**：修复了 RouteTable 同步中命名空间级别启用/禁用操作的处理，确保批量切换正确传播到命名空间内的所有工具。

### 变更

- 要求 `toolregistry >= 0.6.0` 以支持 RouteTable 同步所使用的 `on_change` 回调。

## [0.1.0] - 2026-03-14

`toolregistry-server` 作为独立包的首次发布，从 [toolregistry-hub](https://github.com/Oaklight/toolregistry-hub) 中分离。

### 新增

- **中央路由表**（`RouteTable`、`RouteEntry`）：统一的路由层，桥接 `ToolRegistry` 和协议适配器，支持 ETag 版本控制、观察者模式和动态启用/禁用（[#2](https://github.com/Oaklight/toolregistry-server/issues/2)、[PR #7](https://github.com/Oaklight/toolregistry-server/pull/7)）
- **OpenAPI 适配器**：基于 FastAPI 的 REST API 适配器，自动从 JSON Schema 生成 Pydantic 模型、动态 OpenAPI 模式、按命名空间分组工具（[#3](https://github.com/Oaklight/toolregistry-server/issues/3)、[PR #8](https://github.com/Oaklight/toolregistry-server/pull/8)）
- **MCP 适配器**：模型上下文协议适配器，包含 `list_tools`/`call_tool` 处理程序，支持 stdio、SSE 和可流式 HTTP 传输（[#4](https://github.com/Oaklight/toolregistry-server/issues/4)、[PR #9](https://github.com/Oaklight/toolregistry-server/pull/9)）
- **ETag 缓存**：为 `/tools` 和 `/openapi.json` 端点提供 HTTP 缓存中间件，支持 `If-None-Match` 条件请求（[#5](https://github.com/Oaklight/toolregistry-server/issues/5)、[PR #10](https://github.com/Oaklight/toolregistry-server/pull/10)）
- **命令行工具**：包含 `openapi` 和 `mcp` 子命令的 CLI，支持 JSON/JSONC 配置、可自定义的启动横幅（[#6](https://github.com/Oaklight/toolregistry-server/issues/6)、[PR #11](https://github.com/Oaklight/toolregistry-server/pull/11)、[PR #13](https://github.com/Oaklight/toolregistry-server/pull/13)）
- **认证**：Bearer 令牌认证模块，支持多令牌、运行时令牌管理和动态启用/禁用
- **.env 文件加载**：支持从 `.env` 文件加载环境变量，提供 `--env-file` 和 `--no-env` CLI 选项（[PR #14](https://github.com/Oaklight/toolregistry-server/pull/14)）

### 修复

- MCP 可流式 HTTP 和 SSE 传输问题（[PR #12](https://github.com/Oaklight/toolregistry-server/pull/12)）
- 禁用工具在横幅显示和运行时的处理（[PR #13](https://github.com/Oaklight/toolregistry-server/pull/13)）
- 配置解析中的拒绝列表/允许列表模式支持（[PR #15](https://github.com/Oaklight/toolregistry-server/pull/15)）
