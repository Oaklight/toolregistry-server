# 配置

`enable_admin()` 方法接受以下参数：

| 参数 | 类型 | 默认值 | 描述 |
|------|------|--------|------|
| `host` | `str` | `"127.0.0.1"` | 绑定的主机地址 |
| `port` | `int` | `8081` | 监听的端口号 |
| `serve_ui` | `bool` | `True` | 是否在根路径提供 Web UI |
| `remote` | `bool` | `False` | 是否允许远程连接 |
| `auth_token` | `str \| None` | `None` | API 访问的认证令牌 |
| `allow_private_hosts` | `bool` | `False` | 允许面板从回环、链路本地或私有地址拉取 OpenAPI 规范并注册其工具 |

## 配置示例

=== "本地开发"

    ```python
    # 默认：仅本地访问，无需认证
    info = registry.enable_admin()
    print(f"管理面板: {info.url}")
    ```

=== "远程访问"

    ```python
    # 远程访问，自动生成令牌
    info = registry.enable_admin(remote=True)
    print(f"管理面板: {info.url}")
    print(f"令牌: {info.token}")  # 自动生成的安全令牌
    ```

=== "自定义令牌"

    ```python
    # 远程访问，使用自定义令牌
    info = registry.enable_admin(
        remote=True,
        auth_token="my-secure-token-123"
    )
    ```

=== "仅 API"

    ```python
    # 禁用 Web UI，仅提供 API
    info = registry.enable_admin(serve_ui=False)
    ```

=== "本地 API 源"

    ```python
    # 面板默认拒绝回环、链路本地与私有地址（#370）。
    # 需要从本机 API 注册工具时显式开启：
    info = registry.enable_admin(allow_private_hosts=True)
    ```

## 品牌与自定义 head

`AdminServer` 接受 `branding` 与 `custom_head`，无需修改 UI 即可自定义管理面板
的展示身份。字典结构与 llm-rosetta 网关管理面板一致：

| 键 | 显示位置 | 默认值 |
|----|----------|--------|
| `title` | 登录页、头部、浏览器标签页 | 部署的 identity 名称 |
| `subtitle` | 登录页与头部（标题之后） | 本地化的“控制台”/“面板” |
| `version` | 关于卡片 | 无 |
| `links` | 关于卡片链接 | ToolRegistry 项目链接 |
| `attribution` | 关于卡片页脚 | 无 |

`links` 是 `{"label", "url", "icon"}` 条目列表；`icon` 可选，取值
`github`、`pypi`、`docker`、`docs`。

```python
from toolregistry_server.admin import AdminServer

server = AdminServer(
    registry,
    port=0,
    branding={
        "title": "bashtool",
        "subtitle": "Admin Console",
        "version": "0.4.0",
        "links": [
            {"label": "GitHub", "url": "https://github.com/Oaklight/bashtool", "icon": "github"},
            {"label": "Docker", "url": "https://hub.docker.com/r/oaklight/bashtool", "icon": "docker"},
        ],
        "attribution": "Powered by ToolRegistry",
    },
    custom_head="<style>.auth-title { letter-spacing: 0; }</style>",
)
```

`branding` 映射会以 `window.__branding` 序列化进返回的 shell（转义 `</`，
避免值提前结束脚本元素），`custom_head` 插入到 `</head>` 之前。构造服务器
时会校验这些值；未知键或类型错误会抛出 `ValueError`。

`GatewayAdapter` / `gateway` 命令会自动将标题设为 `ServerIdentity.name`，因此
下游部署（bashtool、polyseek、filewright、toolregistry-hub）无需额外接线即可
显示各自名称；显式传入 `admin_branding` / `admin_custom_head` 可覆盖。相同配置
也可写在工具配置文件中：

```yaml
admin:
  branding:
    title: bashtool
    subtitle: Admin Console
    version: 0.4.0
    links:
      - label: GitHub
        url: https://github.com/Oaklight/bashtool
        icon: github
  custom_head: |
    <style>.auth-title { letter-spacing: 0; }</style>
```

## OpenAPI 规范检查

预览（`POST /api/sources/preview`）与注册（`POST /api/sources/register`）在列出
或注册工具之前，会编译文档中的每一个 schema 正则。

- 集成会转成工具的操作（`get`、`post`、`put`、`delete`）中的 `pattern` 关键字和
  每个 `patternProperties` 键都会被编译。只检查 `parameters[].schema` 与
  `application/json` 请求体——也就是会变成已发布工具参数的部分。
- 无法编译的正则会被拒绝，返回 `400 Bad Request`。消息会指出工具名与 schema
  路径（例如 `tool 'api_get_item' parameters['id'].schema.pattern: ...`），并且
  注册表保持不变。
- 安装了可选的 `regex` 包时使用它（请求时校验用的同一引擎），否则使用标准库
  `re`。回退更严格：只有 `regex` 才接受的正则（如变长后行断言或 `\p{...}`）会在
  注册时被拒绝，而不是之后被静默忽略。
- 名称恰好是数据关键字（`default`、`enum`、`example` 等）的属性仍会作为 schema
  遍历，因此其下的错误正则仍会被发现。schema 对象上的数据值不是正则，不会被
  编译。

需要这项检查，是因为失败过去出现得更晚：安装 `regex` 时每次调用都会返回 500，
未安装时约束则被静默丢弃。

## 托管环境

管理面板通过以下两种方式之一挂载托管环境生命周期：

- 显式传入 `AdminServer(..., environment_lifecycle=lifecycle)`（或设置 `AdminApp.environment_lifecycle`）；
- 否则管理服务器使用注册表上挂载的生命周期（例如 `App` 以 `--environments-root PATH` 或 `environments.root` 启动时挂载）。

未挂载生命周期时，`GET /api/environments` 报告 `available: false`
（`environment_lifecycle_unbound`），其余环境路由返回 `503`；**环境** 标签页会说明
尚未挂载生命周期。`stage` 与 `upgrade` 会运行本地解释器、解析器与探测命令，需要管理
鉴权（未鉴权面板返回 `403 forbidden_environment_provisioning`）。环境绑定来源的预览/
注册请求也与 `python` 来源一样需要鉴权。生命周期、API 与界面细节见
[托管环境指南](../guides/environments.md)。

## AdminInfo 对象

`enable_admin()` 方法返回一个 `AdminInfo` 对象，包含以下属性：

| 属性 | 类型 | 描述 |
|------|------|------|
| `host` | `str` | 服务器绑定的主机地址 |
| `port` | `int` | 服务器监听的端口号 |
| `url` | `str` | 访问管理面板的完整 URL |
| `token` | `str \| None` | 认证令牌（如果启用了认证） |
