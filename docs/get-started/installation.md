# 安装

## 基本安装

安装核心包：

```bash
pip install toolregistry-server
```

这会安装核心路由层（`RouteTable`、`RouteEntry`）、零依赖的 `httpserver`
OpenAPI 服务器与原生网关。独立 `openapi`、`mcp` 和 `gateway` 服务器都使用内置的
zerodep 模块。官方 MCP SDK 是供客户端与 hub 路径使用的独立兼容 extra。

## 协议支持

!!! tip
    **zsh 用户**（macOS 默认 shell）：需要用引号包裹包名，例如 `pip install 'toolregistry-server[gateway]'` — zsh 会将 `[]` 解释为通配符。

### 原生 Gateway

gateway 在同一个原生 zerodep `httpserver` 监听器上提供 OpenAPI、MCP streamable HTTP、
旧版 MCP SSE 与可选管理面板。它不需要 extra，也不使用 FastAPI、Starlette、Uvicorn 或 ASGI：

```bash
pip install toolregistry-server
```

兼容 extra 不会安装任何额外包：

```bash
pip install toolregistry-server[gateway]
```

独立 `openapi` 命令同样不需要 extra。它的 OAuth 资源服务器使用随包内置的 `zerodep`
JWS 模块校验令牌，因此除 `toolregistry` 本身外不需要任何第三方包：

```bash
pip install toolregistry-server[openapi]
```

该 extra 仅为兼容保留，不再安装任何依赖。不安装任何 extra 时，基础安装仍不包含第三方包。

### MCP 支持

通过 [模型上下文协议](https://modelcontextprotocol.io/) 暴露工具：

```bash
pip install toolregistry-server[mcp]
```

这会安装官方 `mcp` SDK (>=1.22.0,<3)，供独立的客户端与 hub 兼容路径使用。
原生网关与独立 MCP 服务器不需要它。

### 完整安装

安装所有协议适配器：

```bash
pip install toolregistry-server[all]
```

`all` 只包含 `mcp` extra。空的 `openapi` 与 `gateway` 兼容 extra 不安装任何依赖。
有界的 spec 正则校验是单独的可选项：

### 有界的 Spec 正则校验（可选）

```bash
pip install 'toolregistry-server[regex]'
```

这会安装 `regex` (>=2024.4.16)。未安装时，OpenAPI 文档提供的 `pattern` 与 `patternProperties` 不会在请求校验中执行；安装后，每次匹配都受单次超时与每请求预算（`--regex-timeout`、`--regex-budget`）约束。参见 [OpenAPI 指南](../guides/openapi.md#来自-spec-的正则)。

## Docker 安装

预构建镜像包含 `toolregistry-server` 与 Python 运行时：

```bash
docker run -d -p 8000:8000 \
  -v toolregistry-config:/config \
  oaklight/toolregistry-server:latest
```

挂载包含 `config.yaml` 的 `/config` 目录来声明工具源，或用
`--admin --admin-token-file` 启用管理面板。该镜像也是
`toolregistry-hub`、`bashtool` 等下游工具服务的基镜像。Compose、卷、
源码构建与镜像扩展见 [Docker 部署](../guides/docker.md)。

## 开发安装

用于贡献或开发：

```bash
git clone https://github.com/Oaklight/toolregistry-server.git
cd toolregistry-server
pip install -e ".[all,dev]"
```

`dev` 扩展包括：

- `pytest`、`pytest-asyncio` - 测试
- `httpx` - HTTP 测试客户端
- `ruff` - 代码检查和格式化
- `build`、`twine` - 包构建和发布

## 系统要求

- **Python**: 3.10 或更高版本（已在 3.10–3.14 上测试）
- **核心依赖**: [`toolregistry`](https://toolregistry.readthedocs.io/) >= 0.22.0,<1.0.0

## 验证安装

```python
from toolregistry_server import RouteTable, RouteEntry
print("toolregistry-server 安装成功！")
```
