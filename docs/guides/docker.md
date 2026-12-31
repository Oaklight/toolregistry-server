---
title: Docker Deployment
summary: Run toolregistry-server and tool servers built on it from a Docker image
description: Use the toolregistry-server Docker image directly, with Compose, or as the base image for toolregistry-hub, bashtool, filewright and other tool servers.
keywords: docker, compose, deployment, container, base image, toolregistry-hub
author: Oaklight
---

# Docker Deployment

Pre-built images package `toolregistry-server` with Python and the
`toolregistry` core. One process serves the OpenAPI frontend, MCP
streamable HTTP, legacy SSE and the opt-in admin panel on one port.

The image is also the base image for tool servers built on the server layer:
[`toolregistry-hub`](https://toolregistry-hub.readthedocs.io/), `bashtool`,
`filewright`, `polyseek` and other packages that depend on `toolregistry-server`. Each
downstream project adds its own package on top of this image instead of
packaging the Python runtime again.

## Image

| Property | Value |
|----------|-------|
| Image | `oaklight/toolregistry-server:<version>`, `oaklight/toolregistry-server:latest` |
| Architectures | `linux/amd64`, `linux/arm64` |
| Python | 3.12 (`PYTHON_VERSION` build arg changes it) |
| User | `appuser`, uid `10001` |
| Port | `8000` |
| Default command | `toolregistry-server gateway --config /config/config.yaml --host=0.0.0.0 --port=8000` |
| Volume | `/config` — configuration and writable state |

The image keeps `pip` so a downstream image can install its own package. It
runs as `appuser` by default and has no entrypoint, so the container command
can be replaced with any CLI command.

The `gateway` command serves every frontend from one listener:

| Path | Frontend |
|------|----------|
| `/openapi/docs` | OpenAPI interactive documentation |
| `/openapi/openapi.json` | OpenAPI document |
| `/mcp` | MCP streamable HTTP |
| `/sse` | Legacy MCP SSE |
| `/admin` | Admin panel (opt-in, see below) |

## Quick Start

The container reads `/config/config.yaml`. Mount a directory that contains
it, or use a named volume so the default configuration from the image is
copied in on first start:

```bash
docker run -d --name toolregistry-server \
  -p 8000:8000 \
  -v toolregistry-config:/config \
  oaklight/toolregistry-server:latest
```

To use your own configuration, create a directory and a `config.yaml`:

```bash
mkdir -p config
cp docker/config.example.yaml config/config.yaml
# Edit config/config.yaml and list your tool sources under `tools`.
docker run -d --name toolregistry-server \
  -p 8000:8000 \
  -v "$PWD/config:/config" \
  oaklight/toolregistry-server:latest
```

The bind-mounted directory must be writable by uid `10001`, because the
server keeps the key store and OAuth client state there:

```bash
chown -R 10001:10001 config
```

See the [Configuration guide](configuration.md) for every field in
`config.yaml`.

### Enable the Admin Panel

The admin panel is disabled by default. Enable it with `--admin` and an
operator token file:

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

The repository provides two Compose files under `docker/`:

- [`compose.yaml`](https://github.com/Oaklight/toolregistry-server/blob/master/docker/compose.yaml)
  — runs the published image
- [`compose.dev.yaml`](https://github.com/Oaklight/toolregistry-server/blob/master/docker/compose.dev.yaml)
  — builds the image from the checkout

From the `docker/` directory:

```bash
cd docker
cp .env.sample .env
mkdir -p config
cp config.example.yaml config/config.yaml
chmod 644 config/config.yaml
docker compose up -d
```

The `config/` directory is mounted at `/config`. Set `PORT` to change the
published port (default `8000`) and `IMAGE_TAG` to pin the image version
(default `latest`).

To build from source, create the `dist/` directory first (the Dockerfile
copies local wheels from it) and start the development stack:

```bash
mkdir -p dist
cd docker
docker compose -f compose.dev.yaml up -d --build
```

## Environment Variables and State

| Variable | Purpose |
|----------|---------|
| `API_BEARER_TOKEN` | Comma-separated Bearer tokens read by the server |
| `XDG_STATE_HOME` | Set to `/config/state` in the image; holds OAuth client tokens |
| `PORT` | Host port published by the Compose files (default `8000`) |
| `IMAGE_TAG` | Image tag used by `compose.yaml` (default `latest`) |

Files under `/config`:

- `config.yaml` — server configuration
- `keys.db` — SQLite key store when `--keys-db /config/keys.db` is set
- `state/toolregistry/` — OAuth client tokens and other state
- `environments/` — managed environments when `--environments-root /config/environments` is set

Put secrets such as the admin token in a file and pass it with
`--admin-token-file` rather than on the command line.

## Building the Image

Build with `make` from the repository root:

```bash
make build-docker
```

This builds `oaklight/toolregistry-server:<version>` and `:latest` from
PyPI. To build from a local wheel, build the package first and name the
wheel:

```bash
make build
cd docker && make build WHEEL=toolregistry_server-0.13.0-py3-none-any.whl
```

Other wheels in `dist/` are installed first when a local wheel is used, so
an unreleased dependency wheel can be placed beside the package wheel.

Or call Docker directly:

```bash
mkdir -p dist
docker build -f docker/Dockerfile -t oaklight/toolregistry-server:dev .
```

### Build Arguments

| Argument | Default | Description |
|----------|---------|-------------|
| `PACKAGE_VERSION` | latest on PyPI | Version of `toolregistry-server` to install |
| `LOCAL_WHEEL` | — | File name of a wheel in `dist/` to install instead of PyPI |
| `PYTHON_VERSION` | `3.12` | Python base image version |
| `PYPI_MIRROR` | — | PyPI index URL (`pip -i`) |
| `EXTRA_INDEX_URL` | — | Extra index such as Test PyPI; the package is installed with `--no-deps` from it and its dependencies from PyPI |
| `REGISTRY_MIRROR` | `docker.io` | Registry mirror for the Python base image |
| `UID` | `10001` | uid of the unprivileged `appuser` |

## Building Downstream Images

Tool servers built on `toolregistry-server` inherit from this image and add
only their own package:

```dockerfile
FROM oaklight/toolregistry-server:0.13.0

# The base image runs as appuser; switch to root to install packages.
USER root
RUN pip install --no-cache-dir "toolregistry-hub[server]==0.14.0"
USER appuser

CMD ["toolregistry-hub", "gateway", "--config", "/config/config.yaml", \
     "--host=0.0.0.0", "--port=8000"]
```

Guidelines:

- Pin the base image tag to the `toolregistry-server` version the downstream
  package requires.
- Install as `root`, then switch back to `USER appuser`.
- The base image contains `pip` but no compiler toolchain. Install system
  packages with `apt-get` while `USER root` if a dependency needs them.
- Set `CMD` (and `ENTRYPOINT` if needed) for the downstream CLI. The base
  image has no entrypoint to override.
- Keep `/config` as the configuration and state volume, and keep `EXPOSE
  8000` unless the downstream server binds another port.

`toolregistry-hub` (`oaklight/toolregistry-hub-server`), `bashtool`,
`filewright` and `polyseek` can each ship a small Dockerfile of this shape instead of a
standalone Python image.

## Continuous Integration

- `.github/workflows/docker.yml` builds and pushes multi-architecture images.
  It runs from `release.yml` after the PyPI publish, and from
  `test-release.yml` with `testpypi: true`. A final release moves `latest`;
  pre-release versions and manual dispatches publish only the version tag.
- `.github/workflows/docker-safety.yml` checks that `.dockerignore` exists
  and excludes secrets, and warns about broad `COPY .` instructions.
