---
title: Docker 部署
---

# Docker 部署

预构建镜像包含 `toolregistry-server`、Python 和 `toolregistry` 核心库。单个
进程在同一端口上提供 OpenAPI 前端、MCP streamable HTTP、旧版 SSE 以及可选的
管理面板。

该镜像同时是建立在服务器层之上的工具服务的基镜像：
[`toolregistry-hub`](https://toolregistry-hub.readthedocs.io/)、`bashtool`、
`filewright`、`polyseek` 以及其他依赖 `toolregistry-server` 的包。下游项目只需在本镜像
之上安装自己的包，不必重复打包 Python 运行时。

## 镜像

| 属性 | 值 |
|------|-----|
| 镜像 | `oaklight/toolregistry-server:<version>`、`oaklight/toolregistry-server:latest` |
| 架构 | `linux/amd64`、`linux/arm64` |
| Python | 3.12（可通过构建参数 `PYTHON_VERSION` 修改） |
| 用户 | `appuser`，uid `10001` |
| 端口 | `8000` |
| 默认命令 | `toolregistry-server gateway --config /config/config.yaml --host=0.0.0.0 --port=8000` |
| 卷 | `/config` —— 配置与可写状态 |

镜像保留 `pip`，下游镜像可以在其上安装自己的包。镜像默认以 `appuser` 运行，
没有入口脚本，容器命令可以替换为任意 CLI 命令。

`gateway` 命令在一个监听器上提供全部前端：

| 路径 | 前端 |
|------|------|
| `/openapi/docs` | OpenAPI 交互式文档 |
| `/openapi/openapi.json` | OpenAPI 文档 |
| `/mcp` | MCP streamable HTTP |
| `/sse` | 旧版 MCP SSE |
| `/admin` | 管理面板（需显式启用，见下文） |

## 快速开始

容器读取 `/config/config.yaml`。挂载包含该文件的目录，或使用命名卷，首次启动
时会复制镜像中的默认配置：

```bash
docker run -d --name toolregistry-server \
  -p 8000:8000 \
  -v toolregistry-config:/config \
  oaklight/toolregistry-server:latest
```

使用自己的配置时，创建目录和 `config.yaml`：

```bash
mkdir -p config
cp docker/config.example.yaml config/config.yaml
# 编辑 config/config.yaml，在 `tools` 下列出工具源。
docker run -d --name toolregistry-server \
  -p 8000:8000 \
  -v "$PWD/config:/config" \
  oaklight/toolregistry-server:latest
```

绑定挂载的目录必须对 uid `10001` 可写，因为服务器要在其中保存密钥库和
OAuth 客户端状态：

```bash
chown -R 10001:10001 config
```

`config.yaml` 的全部字段见[配置指南](configuration.md)。

### 启用管理面板

管理面板默认关闭。使用 `--admin` 和运维令牌文件启用：

```bash
printf '%s' 'change-me' > config/admin-token
chmod 600 config/admin-token
docker run -d --name toolregistry-server \
  -p 8000:8000 \
  -v "$PWD/config:/config" \
  oaklight/toolregistry-server:latest \
  toolregistry-server gateway \
  --config=/config/config.yaml \
  --host=0.0.0.0 --port=8000 \
  --admin --admin-token-file=/config/admin-token
```

## Docker Compose

仓库在 `docker/` 下提供两个 Compose 文件：

- [`compose.yaml`](https://github.com/Oaklight/toolregistry-server/blob/master/docker/compose.yaml)
  —— 运行已发布镜像
- [`compose.dev.yaml`](https://github.com/Oaklight/toolregistry-server/blob/master/docker/compose.dev.yaml)
  —— 从当前检出构建镜像

在 `docker/` 目录中执行：

```bash
cd docker
cp .env.sample .env
mkdir -p config
cp config.example.yaml config/config.yaml
chmod 644 config/config.yaml
docker compose up -d
```

`config/` 目录挂载到 `/config`。设置 `PORT` 修改发布端口（默认 `8000`），
设置 `IMAGE_TAG` 固定镜像版本（默认 `latest`）。

从源码构建时，先创建 `dist/` 目录（Dockerfile 从中复制本地 wheel），然后启动
开发栈：

```bash
mkdir -p dist
cd docker
docker compose -f compose.dev.yaml up -d --build
```

## 环境变量与状态

| 变量 | 用途 |
|------|------|
| `API_BEARER_TOKEN` | 服务器读取的 Bearer 令牌，逗号分隔 |
| `XDG_STATE_HOME` | 镜像中设为 `/config/state`，保存 OAuth 客户端令牌 |
| `PORT` | Compose 文件发布的主机端口（默认 `8000`） |
| `IMAGE_TAG` | `compose.yaml` 使用的镜像标签（默认 `latest`） |

`/config` 下的文件：

- `config.yaml` —— 服务器配置
- `keys.db` —— 设置 `--keys-db /config/keys.db` 时的 SQLite 密钥库
- `state/toolregistry/` —— OAuth 客户端令牌及其他状态
- `environments/` —— 设置 `--environments-root /config/environments` 时的托管环境

管理令牌等秘密请写入文件并用 `--admin-token-file` 传入，不要放在命令行上。

## 构建镜像

在仓库根目录使用 `make` 构建：

```bash
make build-docker
```

该命令从 PyPI 构建 `oaklight/toolregistry-server:<version>` 与 `:latest`。
从本地 wheel 构建时，先构建包并指定 wheel 名称：

```bash
make build
cd docker && make build WHEEL=toolregistry_server-0.13.0-py3-none-any.whl
```

使用本地 wheel 时，`dist/` 中的其他 wheel 会先被安装，因此可以把未发布的依赖
wheel 与包 wheel 放在一起。

也可以直接调用 Docker：

```bash
mkdir -p dist
docker build -f docker/Dockerfile -t oaklight/toolregistry-server:dev .
```

### 构建参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `PACKAGE_VERSION` | PyPI 最新版 | 安装的 `toolregistry-server` 版本 |
| `LOCAL_WHEEL` | — | 从 `dist/` 安装的本地 wheel 文件名，替代 PyPI |
| `PYTHON_VERSION` | `3.12` | Python 基础镜像版本 |
| `PYPI_MIRROR` | — | PyPI 索引地址（`pip -i`） |
| `EXTRA_INDEX_URL` | — | 附加索引（如 Test PyPI）；包本身以 `--no-deps` 从该索引安装，依赖从 PyPI 安装 |
| `REGISTRY_MIRROR` | `docker.io` | Python 基础镜像的镜像仓库镜像 |
| `UID` | `10001` | 非特权用户 `appuser` 的 uid |

## 构建下游镜像

建立在 `toolregistry-server` 之上的工具服务继承本镜像，只添加自己的包：

```dockerfile
FROM oaklight/toolregistry-server:0.13.0

# 基础镜像以 appuser 运行；安装软件包前切换到 root。
USER root
RUN pip install --no-cache-dir "toolregistry-hub[server]==0.14.0"
USER appuser

CMD ["toolregistry-hub", "gateway", "--config", "/config/config.yaml", \
     "--host=0.0.0.0", "--port=8000"]
```

注意事项：

- 将基础镜像标签固定为下游包要求的 `toolregistry-server` 版本。
- 以 `root` 安装，再切回 `USER appuser`。
- 基础镜像包含 `pip`，但不含编译工具链。依赖需要系统包时，在 `USER root`
  下用 `apt-get` 安装。
- 为下游 CLI 设置 `CMD`（必要时设置 `ENTRYPOINT`）。基础镜像没有入口脚本需要
  覆盖。
- 保留 `/config` 作为配置与状态卷；除非下游服务绑定其他端口，否则保留
  `EXPOSE 8000`。

`toolregistry-hub`（`oaklight/toolregistry-hub-server`）、`bashtool`、
`filewright` 与 `polyseek` 都可以用这种小型 Dockerfile 取代独立的 Python 镜像。

## 持续集成

- `.github/workflows/docker.yml` 构建并推送多架构镜像。它由 `release.yml`
  在发布到 PyPI 之后调用，也由 `test-release.yml` 以 `testpypi: true` 调用。
  正式版本会移动 `latest`；预发布版本和手动触发只发布版本标签。
- `.github/workflows/docker-safety.yml` 检查 `.dockerignore` 是否存在并排除
  秘密文件，并对宽泛的 `COPY .` 指令发出警告。
