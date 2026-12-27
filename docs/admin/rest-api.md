# REST API 参考

管理面板提供 RESTful API 用于编程访问。

## 认证

当启用认证时（远程模式或自定义令牌），需要在 `Authorization` 头中包含令牌：

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" http://localhost:8081/api/tools
```

## API 端点

### 工具

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/tools` | 列出所有工具及状态 |
| `GET` | `/api/tools/{name}` | 获取单个工具详情 |
| `POST` | `/api/tools/{name}/enable` | 启用工具 |
| `POST` | `/api/tools/{name}/disable` | 禁用工具 |
| `GET` | `/api/tools/{name}/permissions` | 评估工具的权限策略 |
| `PATCH` | `/api/tools/{name}/metadata` | 更新工具元数据（`think_augment`、`defer`） |
| `POST` | `/api/tools/{name}/override` | 覆写描述、标题、标签与执行提示 |
| `DELETE` | `/api/tools/{name}/override` | 恢复原始定义 |

### Agent 技能

| 方法 | 端点 | 说明 |
|------|------|------|
| `GET` | `/api/skills` | 列出已发现技能、根目录与已暴露工具名 |
| `GET` | `/api/skills/{name}` | 获取元数据、指令与资源 |
| `POST` | `/api/skills/{name}/activate` | 返回激活提示词 |
| `GET` | `/api/skills/{name}/resources/{path}` | 读取一个捆绑的文本资源 |

### 命名空间

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/namespaces` | 列出所有命名空间 |
| `POST` | `/api/namespaces/{ns}/enable` | 启用命名空间中的所有工具 |
| `POST` | `/api/namespaces/{ns}/disable` | 禁用命名空间中的所有工具 |
| `PATCH` | `/api/namespaces/{ns}/metadata` | 更新命名空间中所有工具的元数据 |

### 执行日志

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/logs` | 获取执行日志 |
| `GET` | `/api/logs/stats` | 获取执行统计 |
| `DELETE` | `/api/logs` | 清除所有日志 |

### 状态管理

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/state` | 导出当前状态 |
| `POST` | `/api/state` | 导入/恢复状态 |

### 配置

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/config` | 获取已加载的配置，来源凭据已脱敏 |
| `PUT` | `/api/config` | 更新 `mode`、`disabled` 或 `enabled`，在已知配置文件时持久化，返回脱敏后的结果 |

来源凭据不会完整返回。两个响应中，`env`、`headers` 与 `kwargs` 的每个值都是
`***`，URL userinfo 会被移除，stdio `command` 只保留可执行文件——
`["mcp-server", "***", "***"]`。写入配置时仍保存真实值。`name_sep` 更新只作用于
运行中的注册表，并返回 `{"name_sep": ..., "saved": false}`。

### 托管环境

所有环境路由继承管理面板的 Host、同源/CSRF、仅 JSON 媒体类型与鉴权中间件。未挂载
生命周期时，`GET /api/environments` 返回 `200`，其中 `available: false` 与
`environment_lifecycle_unbound`；其他环境路由返回 `503`。

| 方法 | 端点 | 描述 |
|------|------|------|
| `GET` | `/api/environments` | 生命周期概览、诊断、活动修订、环境、包、来源、工具与能力 |
| `GET` | `/api/environments/packages` | 每个代的发行版 inventory 与聚合安装记录 |
| `GET` | `/api/environments/sources` | 按来源分组的活动绑定 |
| `GET` | `/api/environments/tools` | 每个工具的活动绑定 |
| `GET` | `/api/environments/revisions` | 已提交修订历史 |
| `GET` | `/api/environments/revisions/{revision_id}` | 修订详情 |
| `GET` | `/api/environments/recovery` | 重启恢复报告与诊断 |
| `GET` | `/api/environments/{environment_id}` | 环境详情：活动快照、回滚固定、代、包、来源与工具 |
| `GET` | `/api/environments/{environment_id}/generations/{generation_id}` | 代视图、manifest/inventory/probe 诊断、排空状态与绑定 |
| `GET` | `/api/environments/{environment_id}/generations/{generation_id}/drain` | 排空观察；可选 `?wait=<秒>`（0–300） |
| `POST` | `/api/environments/stage` | 置备请求但不激活（需要管理鉴权） |
| `POST` | `/api/environments/{environment_id}/commit` | 对已置备代与绑定执行 CAS 提交 |
| `POST` | `/api/environments/{environment_id}/upgrade` | 事务性置备并提交（需要管理鉴权） |
| `POST` | `/api/environments/{environment_id}/rollback` | CAS 回滚到保留的回滚固定或 `target_generation` |
| `POST` | `/api/environments/{environment_id}/uninstall` | 停止准入并移除活动绑定（幂等） |
| `POST` | `/api/environments/{environment_id}/generations/{generation_id}/quarantine` | 隔离一个代（必须提供 `reason`） |
| `POST` | `/api/environments/{environment_id}/generations/{generation_id}/clear-quarantine` | 重新校验并清除隔离 |
| `POST` | `/api/environments/gc` | `{"dry_run": true}` 预览（默认）或 `{"dry_run": false}` 回收 |

环境错误返回 `{"error": code, "message": ..., "hint": ..., "details": ...}`。
常见错误码包括 `revision_conflict`（409）、`admission_stopped`（409）、
`generation_not_active`（409）、`generation_quarantined`（423）、
`binding_not_found`（404）、`lifecycle_adapter_error`（502，包含
`committed: true`、`revision_id`、`reason`）、`probe_failed` /
`installation_failed` / `resolver_unavailable`（422）以及
`invalid_provisioning_request` / `invalid_binding`（400）。commit、upgrade 与
rollback 需要 `expected_generation`（未安装时为 null），并接受可选的
`expected_revision`。完整请求字段、错误详情与状态映射见
[托管环境指南](../guides/environments.md)。

## API 示例

=== "列出工具"

    ```bash
    curl http://localhost:8081/api/tools
    ```

    响应：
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

=== "获取工具详情"

    ```bash
    curl http://localhost:8081/api/tools/calculator_add
    ```

    响应：
    ```json
    {
      "name": "calculator_add",
      "namespace": "calculator",
      "method_name": "add",
      "description": "两数相加",
      "enabled": true,
      "reason": null,
      "schema": {
        "type": "function",
        "function": {
          "name": "calculator_add",
          "description": "两数相加",
          "parameters": {...}
        }
      }
    }
    ```

=== "禁用工具"

    ```bash
    curl -X POST http://localhost:8081/api/tools/calculator_add/disable \
      -H "Content-Type: application/json" \
      -d '{"reason": "维护中"}'
    ```

    响应：
    ```json
    {
      "success": true,
      "message": "Tool 'calculator_add' disabled",
      "reason": "维护中"
    }
    ```

=== "获取日志"

    ```bash
    curl "http://localhost:8081/api/logs?limit=10&status=success"
    ```

    响应：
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

=== "导出状态"

    ```bash
    curl http://localhost:8081/api/state
    ```

    响应：
    ```json
    {
      "disabled": {
        "calculator_add": "维护中"
      },
      "tools": ["calculator_add", "calculator_subtract"]
    }
    ```

=== "更新工具元数据"

    ```bash
    curl -X PATCH http://localhost:8081/api/tools/calculator_add/metadata \
      -H "Content-Type: application/json" \
      -d '{"think_augment": true}'
    ```

    响应：
    ```json
    {
      "success": true,
      "message": "Metadata updated for tool 'calculator_add'",
      "updated": {"think_augment": true}
    }
    ```

=== "更新命名空间元数据"

    ```bash
    curl -X PATCH http://localhost:8081/api/namespaces/calculator/metadata \
      -H "Content-Type: application/json" \
      -d '{"defer": true}'
    ```

    响应：
    ```json
    {
      "success": true,
      "message": "Metadata updated for namespace 'calculator'",
      "tools_updated": 3,
      "updated": {"defer": true}
    }
    ```
