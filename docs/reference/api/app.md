# App

`App` 是编排入口：构建 `ToolRegistry`、包装为 `RouteTable`，再分派给 OpenAPI 或 MCP 适配器。`serve_gateway()` 构建 `GatewayAdapter`，在同一个原生 zerodep `httpserver` 监听器上提供 OpenAPI、两种 MCP HTTP 传输，并在启用时托管管理面板；`create_gateway()` 只构建适配器、不启动监听，便于进程内管理扩展调用 `list_frontends()` 与 `update_frontend()`。

传入 `admin_enabled=True` 与 `admin_token=`（或 `admin_token_file=`）即可托管管理面板。`keys_db=` 提供面板的密钥存储；加载配置文件时会自动接入运行期来源管理器。面板随网关在启用该前端时启动，管理扩展契约不满足时启动失败，并由 `GatewayAdapter.shutdown()` 停止。运维令牌与 gateway 的 Bearer `tokens` 相互独立，对外令牌永远不能通过面板鉴权。继承并重写 `prepare_registry()` 可提供自定义注册表；参见[扩展应用](../../guides/extending.md)。传入 `environments_root=`（或配置 `environments.root`）可挂载持久环境生命周期与实时 Core 绑定适配器；`app.environment_lifecycle`、`app.environment_adapter` 与 `app.environment_source_results` 暴露它们，`close_environment_lifecycle()` 放弃所有权。

::: toolregistry_server.app.App
