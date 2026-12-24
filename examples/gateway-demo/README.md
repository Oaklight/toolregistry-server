# Gateway demo

One native `GatewayAdapter` process, one origin, four frontends:

| Path | What it serves |
| --- | --- |
| `/openapi` | Tools over OpenAPI: `/tools`, `/tools/{namespace}/{tool}`, `/openapi.json`, `/docs` |
| `/mcp` | The same tools over MCP streamable HTTP |
| `/sse` | The same tools over legacy MCP SSE, using a persistent event stream |
| `/admin` | The opt-in operator panel and API, protected by a separate operator token |

The three tool frontends accept client keys from the SQLite `ApiKeyStore`.
The admin frontend is enabled by this demo and uses `GATEWAY_ADMIN_TOKEN`, not a
client key. The server uses the vendored zerodep `httpserver`; it does not use
FastAPI, Uvicorn, or ASGI.

This directory is an example, not a published package: the wheel and sdist
only include `src/toolregistry_server`.

## Quick start with Docker

Build from the repository root:

```bash
docker build -f examples/gateway-demo/Dockerfile -t gateway-demo:local .
docker run --rm -p 8000:8000 \
  -e GATEWAY_ADMIN_TOKEN=demo-admin \
  gateway-demo:local
```

The image contains `toolregistry-server` from this checkout and the three
local demo tools (`echo`, `add`, `server_time`). Run the scripted walkthrough
from another terminal:

```bash
examples/gateway-demo/walkthrough.sh http://127.0.0.1:8000 demo-admin
```

It waits for readiness through the expected `401` from `/admin/api/info`, then
checks authentication, SQLite key creation, all three tool frontends, frontend
disable/re-enable, and key revocation. It prints `PASS` on success. The native
gateway has no `/health` route.

## Run without Docker

```bash
pip install -e .
cd examples/gateway-demo
GATEWAY_ADMIN_TOKEN=demo-admin GATEWAY_TOOL_SOURCE=local \
  PYTHONPATH=. python -m gateway_demo
```

The base install is sufficient. The `gateway` extra is an empty compatibility
extra; `all` includes only the separate `mcp` client/hub compatibility extra.

In another terminal, run:

```bash
examples/gateway-demo/walkthrough.sh http://127.0.0.1:8000 demo-admin
```

Use the walkthrough as the reference client for MCP as well as OpenAPI.
Streamable HTTP responses can be SSE-framed, so a JSON-RPC result is not
necessarily a plain JSON response body. Legacy SSE keeps `GET /sse` open:
each message POST to the endpoint advertised by its `endpoint` event returns
`202`, and the corresponding JSON-RPC result arrives on that persistent stream.
The script handles session headers, SSE parsing, and stream cleanup.

## Admin API examples

Create a key with a label and namespace scopes. The response contains the key
`id` and its one-time `secret`; SQLite `keys.db` stores a salted scrypt hash,
not the plaintext secret.

```bash
curl -s -X POST http://127.0.0.1:8000/admin/ext/gateway/keys \
  -H 'Authorization: Bearer demo-admin' \
  -H 'Content-Type: application/json' \
  -d '{"label":"demo","scopes":["default"]}'
```

List and call tools over OpenAPI with the returned secret:

```bash
curl -s -H "Authorization: Bearer $KEY" \
  http://127.0.0.1:8000/openapi/tools

curl -s -X POST -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"text":"hello"}' \
  http://127.0.0.1:8000/openapi/tools/default/echo
```

Disable and re-enable a frontend with `PATCH`; the change applies to the next
request without rebuilding MCP sessions:

```bash
curl -s -X PATCH http://127.0.0.1:8000/admin/ext/gateway/frontends/openapi \
  -H 'Authorization: Bearer demo-admin' \
  -H 'Content-Type: application/json' -d '{"enabled":false}'
```

Revoke by key id, not by label. The next request using that secret is refused:

```bash
curl -s -X POST "http://127.0.0.1:8000/admin/ext/gateway/keys/$KEY_ID/revoke" \
  -H 'Authorization: Bearer demo-admin' \
  -H 'Content-Type: application/json' -d '{}'
```

`GET /admin/api/info` describes the panel and requires the operator token.
Other gateway extension routes live under `/admin/ext/gateway/*`.

## Tool source

`GATEWAY_TOOL_SOURCE` selects where tools come from:

| Value | Behaviour |
| --- | --- |
| `auto` (default) | Use [`toolregistry-hub`](https://pypi.org/project/toolregistry-hub/) tools when importable, otherwise the local tools |
| `hub` | Require `toolregistry-hub`; fail at startup if it is missing |
| `local` | Always use `echo`, `add` and `server_time` |

`pip install toolregistry-hub` inside the environment and run with
`GATEWAY_TOOL_SOURCE=hub` to see the hub's tool set in place of the three
local tools. Tool names then follow the hub namespaces, so adjust the
`/openapi/tools/...` paths in the walkthrough.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `GATEWAY_ADMIN_TOKEN` | unset | Operator token for `/admin`; required because this demo enables the admin frontend |
| `GATEWAY_KEYS_FILE` | `keys.db` | SQLite `ApiKeyStore` database; despite the variable name, this is not a JSON file |
| `GATEWAY_TOOL_SOURCE` | `auto` | `auto`, `hub` or `local` |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `0.0.0.0` / `8000` | Bind address |
| `GATEWAY_LOG_LEVEL` | `info` | Python logging level |

## Security scope

The demo is single-operator and single-process. It is not a template for a
public deployment: the operator token is static, there is no TLS and no
rate limiting. Keep `keys.db` and the operator token private. Client secrets
are shown once at creation or rotation; revocation takes effect on the next
request.
