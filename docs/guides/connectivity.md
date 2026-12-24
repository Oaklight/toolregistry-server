---
title: 连通性暴露
---

# 连通性暴露

网关可以通过出站隧道把本地 TCP 监听暴露到公网，而不改变 OpenAPI、MCP
或管理面板前端的运行方式。隧道在监听器绑定后启动，在网关关闭时停止。

暴露功能默认关闭（`none`），要求使用原生 `httpserver` 后端（唯一的 `--backend`
选项）、TCP 监听（不能使用 `--socket`），以及至少一种认证方式（`--tokens`、
`--keys-db` 或 OAuth）。未配置认证时网关会拒绝暴露。

## 提供者

| 提供者 | 公开源 | 说明 |
|--------|--------|------|
| `none` | - | 默认；仅本地监听 |
| `cloudflare_quick` | 临时的 `https://*.trycloudflare.com` | 执行 `cloudflared tunnel --url`；每次启动 URL 都会变化。由于绑定前无法得知源，不能与 OAuth 同时使用。启用 `--connectivity-fallback` 的 `cloudflare_auth` 同样不能使用 OAuth，因为租约冲突可能切换到动态的 quick 源 |
| `cloudflare_auth` | 固定的 `https://<hostname>` | 执行 `cloudflared tunnel run --token`；hostname 路由在 Cloudflare 控制台配置。绑定前即可得知源，因此 `--server-url` 与 OAuth audience 可据此推导 |
| `reverse_tunnel` | 配置的 `public_origin` | 把已有入站隧道的本地入口端口转发到网关实际绑定端口；外部隧道本身不由本服务器管理 |

两个 Cloudflare 提供者都需要 `cloudflared` 可执行文件。查找顺序为
`--cloudflared-bin`、`CLOUDFLARED_BIN`、`PATH` 以及常见安装目录。
Ubuntu/Debian 用户可以从 Cloudflare 的软件源安装；macOS 用户可以用
Homebrew 安装。

### Cloudflare 临时隧道

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick
```

启动日志会打印分配的 `https://<随机>.trycloudflare.com` 源。需要稳定
客户端 URL 时请使用 `cloudflare_auth`。

### Cloudflare 命名隧道

在 Cloudflare Zero Trust 控制台创建隧道，添加指向
`http://127.0.0.1:<网关端口>` 的公开主机名路由，并把隧道令牌保存到只有
服务用户可读的文件中。

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_auth \
  --cf-token-file /etc/toolregistry/cloudflare-token \
  --cf-hostname tools.example.com
```

隧道令牌标识隧道本身，公开主机名路由保存在 Cloudflare 配置中。网关用
`--cf-hostname` 作为对外公布的源、受保护资源元数据以及本地租约键。两个
存活进程不能同时持有同一 hostname 或 tunnel-id 租约：请为每个实例分配
不同的 hostname，或者传入 `--connectivity-fallback`，让冲突的
`cloudflare_auth` 启动回退到 `cloudflare_quick`。

## 反向隧道（已有入站隧道）

部署机上已经存在从外部连入并转发到本机端口的隧道时，使用 `reverse_tunnel`。
网关在入口端口监听，并把每个连接转发到自身绑定的 TCP 端口；它不管理外部隧道。

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity reverse_tunnel \
  --reverse-listen 127.0.0.1:9000 \
  --public-origin https://tools.example.com
```

也可以在配置文件中设置：

```yaml
connectivity:
  provider: reverse_tunnel
  options:
    listen_host: 127.0.0.1
    listen_port: 9000
    public_origin: https://tools.example.com
```

`listen_host` 默认 `127.0.0.1`。`listen_port` 必须与网关绑定端口不同；如果网关
可以直接绑定入口端口，改用 `--port <port> --server-url <public_origin>` 即可。
`public_origin` 是静态源（只含协议与主机），因此与 `cloudflare_auth` 一样可用于
推导 `--server-url` 与 OAuth audience。`listen_port` 绑定失败会让启动失败并报告
系统错误；网关停止时关闭监听器与所有转发连接。

## SSH / SOCKS 跳板

服务器无法直连 Cloudflare 时，可以让 `cloudflared` 通过已有代理或 SSH
跳板主机访问 Cloudflare。

使用已有 HTTP 或 SOCKS 代理：

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick \
  --cf-proxy socks5h://127.0.0.1:1080
```

或者由提供者启动 SSH 动态 SOCKS 转发：

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick \
  --cf-ssh-jump user@jump.example.com \
  --cf-ssh-key ~/.ssh/id_ed25519
```

SSH 模式会执行 `ssh -N -T -o BatchMode=yes -D 127.0.0.1:<空闲端口>`
连接跳板主机，并等待本地 SOCKS5 监听就绪。SSH 客户端必须免密认证（密钥
或 agent），且跳板主机必须已在 `known_hosts` 中受信任。

`cloudflared` 不会在连接 Cloudflare 边缘时使用 `HTTP_PROXY` 或
`ALL_PROXY`，其 quick 隧道申请请求也会忽略代理设置。因此配置代理或 SSH
跳板时，提供者会在本机启动 TCP 中继，通过该传输连接
`region1.v2.argotunnel.com:7844` 与 `region2.v2.argotunnel.com:7844`，
并用 `--edge` 把每个中继地址传给 `cloudflared`。同时强制使用
`--protocol http2`（QUIC 使用 UDP，无法经过该传输）并添加
`--no-prechecks`。`cloudflare_quick` 会先通过同一传输申请隧道，随后以
令牌模式运行 `cloudflared`，令牌放在环境变量 `TUNNEL_TOKEN` 中；
`cloudflare_auth` 也以同样方式传递给定的令牌。

`--cf-proxy` 与 `--cf-ssh-jump` 互斥。中继与 SSH 进程随隧道一起停止；
如果 `cloudflared` 或 SSH 进程退出，暴露状态会标记为 `failed`。

## 配置文件

同样的设置也可以写在工具配置文件的 `connectivity` 段中：

```yaml
connectivity:
  provider: cloudflare_auth
  fallback: false
  options:
    token_file: /etc/toolregistry/cloudflare-token
    hostname: tools.example.com
    timeout: 25
```

命令行选项优先于配置文件。`token` 与 `token_file` 互斥；推荐使用
`token_file`，避免密钥出现在进程列表中。各提供者的选项：

| 选项 | 提供者 | 说明 |
|------|--------|------|
| `binary` | 两者 | `cloudflared` 可执行文件或命令名 |
| `timeout` | 两者 | 等待隧道 URL/注册成功的秒数（默认 quick 30、auth 25） |
| `token` | `cloudflare_auth` | 隧道令牌（推荐改用 `token_file`） |
| `token_file` | `cloudflare_auth` | 保存隧道令牌的文件 |
| `hostname` | `cloudflare_auth` | 路由到隧道的公开主机名 |
| `coord_dir` | `cloudflare_auth` | 本地租约文件目录（默认：`$TOOLREGISTRY_COORD_DIR`，否则 `$TOOLREGISTRY_HOME/tunnels`，再否则用户状态目录） |
| `proxy` | 两者 | 本地边缘中继与 quick 隧道申请使用的已有 HTTP/SOCKS 代理 URL（`http://`、`https://`、`socks5://`、`socks5h://`） |
| `ssh_jump` | 两者 | 用于为边缘中继启动本地 SOCKS5 转发的 SSH 目标（`user@host`） |
| `ssh_port` | 两者 | SSH 跳板主机端口（默认 22；需配合 `ssh_jump`） |
| `ssh_key` | 两者 | 作为 `-i` 传入的私钥文件（需配合 `ssh_jump`） |
| `ssh_timeout` | 两者 | 等待 SSH SOCKS5 监听就绪的秒数（默认 15；需配合 `ssh_jump`） |

租约文件名由资源键的哈希生成，正常关闭时删除；owner pid 已不存在的
租约会在下次启动时被回收。

## 生命周期

1. 网关绑定 `host:port`（允许端口 `0`；使用实际绑定的端口）。
2. 连通性提供者启动并报告公开源。
3. 如果是 `cloudflare_auth` 且未指定 `--server-url`，用该源填充它。
4. 关闭时终止隧道子进程并释放租约。

如果隧道进程无法启动，或超时前没有报告源，网关启动失败。Cloudflare
启动先尝试 `--protocol auto`，再尝试 `--protocol http2`；使用代理或 SSH
跳板传输时只尝试 `--protocol http2`；遇到 `429`/限流错误不会重试。

## 可观测性

`GatewayAdapter.connectivity_status()` 返回只读的暴露状态记录：

```json
{
  "provider": "cloudflare_quick",
  "status": "active",
  "origin": "https://example.trycloudflare.com",
  "error": null
}
```

`status` 取值为 `disabled`、`stopped`（已配置但尚未启动）、`starting`、
`active` 或 `failed`。管理面板的 **隧道** 页面通过
`GET /admin/ext/gateway/connectivity`（默认管理挂载）显示同一条记录；该接口只读，没有启停路由。
隧道就绪时网关会记录公开源；如果隧道子进程意外退出，状态会标记为
`failed`（清空公开源并释放租约）。

## 添加新提供者

提供者通过包内注册表注册，而不是硬编码在网关里。新提供者（例如
Tailscale Funnel 或交互式登录流程）继承 `ConnectivityProvider`，校验
自己的选项，实现 `start(host, port) -> Exposure` 并注册：

```python
from toolregistry_server.connectivity import (
    Exposure,
    ConnectivityProvider,
    register_provider,
)

@register_provider
class TailscaleProvider(ConnectivityProvider):
    name = "tailscale_funnel"

    def validate(self) -> None:
        self.check_options(frozenset({"hostname", "auth_key"}))

    def start(self, *, host: str, port: int) -> Exposure:
        # 启动提供者客户端并等待公开源。
        ...
```

在 `toolregistry_server.connectivity.__init__` 中导入该模块，使包导入时
完成注册。为提供者编写自己的选项校验；如果它有固定源，覆盖
`public_origin`。`fallback_provider` 与 `fallback_option_names` 声明冲突
回退。
