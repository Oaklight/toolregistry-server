---
title: 首页
author: Oaklight
hide:
  - navigation
---

<section class="tr-hero" markdown>
<p class="tr-kicker">将注册表作为 API 服务</p>

# 一个应用，多种协议。

<p class="tr-hero__desc">将标准化的 ToolRegistry 暴露为多种 API 端点，并围绕可组合的 App 编排层提供认证、配置与部署基础能力。</p>

<p class="tr-badges">
  <a href="https://pypi.org/project/toolregistry-server/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/toolregistry-server?labelColor=475569&color=166534"></a>
  <a href="https://test.pypi.org/project/toolregistry-server/"><img alt="TestPyPI version" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Ftest.pypi.org%2Fpypi%2Ftoolregistry-server%2Fjson&query=%24.info.version&label=TestPyPI&labelColor=475569&color=c2410c"></a>
  <a href="https://github.com/Oaklight/toolregistry-server/actions"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Oaklight/toolregistry-server/ci.yml?branch=master&label=CI&labelColor=475569&color=14532d"></a>
  <a href="https://opensource.org/licenses/MIT"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-14532d?labelColor=475569"></a>
</p>

<div class="tr-actions" markdown>
[快速开始](get-started/quickstart.md){ .tr-button .tr-button--primary }
[OpenAPI 指南](guides/openapi.md){ .tr-button .tr-button--secondary }
[MCP 指南](guides/mcp.md){ .tr-button .tr-button--secondary }
</div>
</section>

## 选择你的路径

<div class="grid cards" markdown>

-   :material-api:{ .lg .middle } **OpenAPI 适配器**

    ---

    将工具作为 RESTful HTTP 端点提供服务，自动生成 schema。

    [:octicons-arrow-right-24: OpenAPI 指南](guides/openapi.md)

-   :material-robot:{ .lg .middle } **MCP 适配器**

    ---

    通过 Model Context Protocol 暴露工具，用于 LLM 集成。

    [:octicons-arrow-right-24: MCP 指南](guides/mcp.md)

-   :material-cog:{ .lg .middle } **配置**

    ---

    认证、路由和生产部署的运行时选项。

    [:octicons-arrow-right-24: 配置指南](guides/configuration.md)

-   :material-puzzle-edit:{ .lg .middle } **扩展与自定义**

    ---

    子类化 `App` 和 `CLI`，构建你自己的品牌工具服务器。

    [:octicons-arrow-right-24: 扩展指南](guides/extending.md)

</div>

## 快速开始

```bash
pip install toolregistry-server[all]
```

```python
from toolregistry import ToolRegistry
from toolregistry_server import App

registry = ToolRegistry()

@registry.register
def greet(name: str) -> str:
    """按名字问候某人。"""
    return f"Hello, {name}!"

App().serve_openapi(registry=registry, host="0.0.0.0", port=8000)
```

[安装 →](get-started/installation.md) · [快速开始 →](get-started/quickstart.md) · [示例 →](examples/)

## 核心特性

- **App 编排层** — 规范的入口点，将 `ToolRegistry` → `RouteTable` → 适配器串联在一个可组合对象中；可重写 `prepare_registry()` 以使用自定义注册表
- **OpenAPI 适配器** — 自动生成 schema 的 RESTful HTTP 端点
- **MCP 适配器** — 通过原生内置传输提供用于 LLM 集成的 [Model Context Protocol](https://modelcontextprotocol.io/)
- **Gateway 适配器** — 同一个原生监听器提供 OpenAPI、MCP streamable HTTP、旧版 SSE，以及使用独立运维令牌的可选管理面板
- **可扩展 CLI** — 子类化 `CLI` 并重写 `configure_subparsers()` 以添加标志；使用 `ServerIdentity` 自定义品牌标识
- **认证** — 通过 `auth.load_tokens()` 内置 Bearer 令牌支持
- **路由表** — 连接注册表和适配器的内部路由层（`RouteEntry` 对象）
- **动态启用/禁用** — 运行时切换工具状态，无需重启
- **托管环境** — 置备隔离 venv、持久代生命周期修订，并以租约固定执行目标环境工具，无需宿主导入
- **ETag 缓存** — 通过 ETag 头实现高效 HTTP 缓存

## 架构

```mermaid
graph TD
    CLI[CLI<br/><i>子类化 · configure_subparsers</i>]
    APP[App<br/><i>serve_openapi · serve_mcp · prepare_registry</i>]
    RT[RouteTable<br/><i>内部路由层<br/>RouteEntry · RouteEntry · ...</i>]
    OA[OpenAPIAdapter<br/>内置 httpserver · REST]
    MA[MCPAdapter<br/>原生 MCP · LLM 集成]
    GW[GatewayAdapter<br/>OpenAPI · MCP · SSE · 可选管理面板]
    GA[gRPC 适配器<br/>规划中]
    TR[ToolRegistry<br/>工具定义]

    CLI --> APP
    TR --> APP
    APP --> RT
    RT --> OA
    RT --> MA
    RT --> GW
    RT -.-> GA
```

## 许可证

ToolRegistry Server 使用 **MIT 许可证**。
