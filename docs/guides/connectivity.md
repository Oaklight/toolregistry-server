---
title: Connectivity Exposure
---

# Connectivity Exposure

The gateway can expose its local TCP listener through an outbound tunnel
without changing how the OpenAPI, MCP or admin frontends work. The tunnel
starts after the listener binds and stops when the gateway shuts down.

Exposure is optional (default `none`) and requires the native `httpserver`
backend (the only `--backend` choice), a TCP listener (not `--socket`), and at
least one authentication mechanism (`--tokens`, `--keys-db` or OAuth). The gateway
refuses to expose an unauthenticated listener.

## Providers

| Provider | Public origin | Notes |
|----------|---------------|-------|
| `none` | - | Default; local listener only |
| `cloudflare_quick` | Temporary `https://*.trycloudflare.com` | Uses `cloudflared tunnel --url`; the URL changes on every start. Cannot be combined with OAuth because the origin is not known until after binding. A `cloudflare_auth` tunnel with `--connectivity-fallback` also cannot use OAuth, since a lease conflict could switch to the dynamic quick origin |
| `cloudflare_auth` | Fixed `https://<hostname>` | Uses `cloudflared tunnel run --token`; the hostname route is configured in the Cloudflare dashboard. The origin is known before binding, so `--server-url` and OAuth audiences derive from it |
| `reverse_tunnel` | Configured `public_origin` | Relays an existing inbound tunnel's local ingress port to the gateway's bound port; the external tunnel itself is managed outside this server |

Both Cloudflare providers require the `cloudflared` executable. It is looked
up from `--cloudflared-bin`, `CLOUDFLARED_BIN`, `PATH`, and conventional
install locations. Ubuntu/Debian users can install the Cloudflare package
from Cloudflare's repository; macOS users can install it with Homebrew.

### Cloudflare quick tunnel

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick
```

The startup log prints the assigned `https://<random>.trycloudflare.com`
origin. Prefer `cloudflare_auth` for a stable client URL.

### Cloudflare named tunnel

Create a tunnel in the Cloudflare Zero Trust dashboard, add a public
hostname route to `http://127.0.0.1:<gateway port>`, and copy the tunnel
token into a file readable only by the server user.

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_auth \
  --cf-token-file /etc/toolregistry/cloudflare-token \
  --cf-hostname tools.example.com
```

The tunnel token identifies the tunnel, but the public-hostname route lives
in Cloudflare's configuration. The gateway uses `--cf-hostname` for the
advertised origin, protected-resource metadata, and a local lease. Two live
processes cannot hold the same hostname or tunnel-id lease: give each one
its own hostname, or pass `--connectivity-fallback` to let a conflicting
`cloudflare_auth` start fall back to `cloudflare_quick`.

## Reverse tunnel (existing inbound tunnel)

When the deployment host already has a tunnel that accepts connections from
outside and forwards them to a local port, use `reverse_tunnel`. The gateway
listens on the ingress port and relays each connection to its own bound TCP
port; it does not manage the external tunnel.

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity reverse_tunnel \
  --reverse-listen 127.0.0.1:9000 \
  --public-origin https://tools.example.com
```

Or in the configuration file:

```yaml
connectivity:
  provider: reverse_tunnel
  options:
    listen_host: 127.0.0.1
    listen_port: 9000
    public_origin: https://tools.example.com
```

`listen_host` defaults to `127.0.0.1`. `listen_port` must differ from the
gateway's bound port; if the gateway can bind the ingress port directly, use
`--port <port> --server-url <public_origin>` instead. `public_origin` is a
static origin (scheme and host only), so it feeds `--server-url` and OAuth
audiences like `cloudflare_auth`. Binding failure on `listen_port` fails
startup with the OS error; stopping the gateway closes the listener and all
relayed connections.

## SSH / SOCKS jump host

When the server cannot reach Cloudflare directly, route `cloudflared` through
an existing proxy or an SSH jump host.

Use an existing HTTP or SOCKS proxy:

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick \
  --cf-proxy socks5h://127.0.0.1:1080
```

Or let the provider start an SSH dynamic SOCKS forward:

```bash
toolregistry-server gateway \
  --config config.yaml \
  --tokens tokens.txt \
  --connectivity cloudflare_quick \
  --cf-ssh-jump user@jump.example.com \
  --cf-ssh-key ~/.ssh/id_ed25519
```

The SSH mode runs `ssh -N -T -o BatchMode=yes -D 127.0.0.1:<free-port>` to
the jump host and waits for the local SOCKS5 listener. The SSH client must
authenticate without a password prompt (key or agent) and the jump host must
already be trusted in `known_hosts`.

`cloudflared` does not honour `HTTP_PROXY` or `ALL_PROXY` for its Cloudflare
edge connections, and its quick-tunnel provisioning call ignores proxy
settings too. With a proxy or SSH jump configured, the provider therefore
starts loopback TCP relays that dial `region1.v2.argotunnel.com:7844` and
`region2.v2.argotunnel.com:7844` through the transport, and passes each
relay address to `cloudflared` with `--edge`. It also forces
`--protocol http2` (QUIC uses UDP and cannot traverse the transport) and
adds `--no-prechecks`. For `cloudflare_quick`, the tunnel is provisioned
through the same transport first; `cloudflared` then runs in token mode with
`TUNNEL_TOKEN` in its environment. For `cloudflare_auth`, the supplied token
is passed the same way.

`--cf-proxy` and `--cf-ssh-jump` are mutually exclusive. The relays and the
SSH process are stopped with the tunnel, and if `cloudflared` or the SSH
process exits the exposure is marked `failed`.

## Configuration file

The same settings can live in the `connectivity` section of the tool
configuration file:

```yaml
connectivity:
  provider: cloudflare_auth
  fallback: false
  options:
    token_file: /etc/toolregistry/cloudflare-token
    hostname: tools.example.com
    timeout: 25
```

Command-line flags override the file. `token` and `token_file` are mutually
exclusive; prefer `token_file` so the secret does not appear in the process
list. Provider-specific options:

| Option | Providers | Description |
|--------|-----------|-------------|
| `binary` | both | `cloudflared` executable or command name |
| `timeout` | both | Seconds to wait for the tunnel URL/registration (default 30 quick, 25 auth) |
| `token` | `cloudflare_auth` | Tunnel token (prefer `token_file`) |
| `token_file` | `cloudflare_auth` | File containing the tunnel token |
| `hostname` | `cloudflare_auth` | Public hostname routed to the tunnel |
| `coord_dir` | `cloudflare_auth` | Directory for local lease files (default: `$TOOLREGISTRY_COORD_DIR`, else `$TOOLREGISTRY_HOME/tunnels`, else a per-user state directory) |
| `proxy` | both | Existing HTTP/SOCKS proxy URL (`http://`, `https://`, `socks5://`, `socks5h://`) used by the local edge relays and quick-tunnel provisioning |
| `ssh_jump` | both | SSH destination (`user@host`) used to start a local SOCKS5 forward for the edge relays |
| `ssh_port` | both | SSH jump host port (default 22; requires `ssh_jump`) |
| `ssh_key` | both | Private key file passed as `-i` (requires `ssh_jump`) |
| `ssh_timeout` | both | Seconds to wait for the SSH SOCKS5 listener (default 15; requires `ssh_jump`) |

Lease files are named by a hash of the resource key and are removed on clean
shutdown; a lease whose owner pid is gone is reclaimed on the next start.

## Lifecycle

1. The gateway binds `host:port` (port `0` is allowed; the actual bound port
   is used).
2. The connectivity provider starts and reports its public origin.
3. If `cloudflare_auth`, the origin fills `--server-url` when none was given.
4. On shutdown, the tunnel child process is terminated and the lease released.

If the tunnel process cannot be started or reports no origin within the
timeout, the gateway fails startup. Cloudflare start first tries
`--protocol auto`, then `--protocol http2`; with a proxy or SSH jump transport
only `--protocol http2` is tried; a `429`/rate-limit failure is not retried.

## Observability

`GatewayAdapter.connectivity_status()` returns the read-only exposure record:

```json
{
  "provider": "cloudflare_quick",
  "status": "active",
  "origin": "https://example.trycloudflare.com",
  "error": null
}
```

`status` is `disabled`, `stopped` (configured, not yet started), `starting`,
`active`, or `failed`. The admin panel's **Tunnel** page renders the same
record through `GET /admin/ext/gateway/connectivity` with the default admin mount, which is read-only: it has
no start or stop route. The gateway logs the public origin when the tunnel
becomes ready, and marks the status `failed` (clearing the origin and
releasing the lease) if the tunnel child exits unexpectedly.

## Extending with new providers

Providers are registered through the package registry rather than hard-coded
in the gateway. A new provider (for example Tailscale Funnel or an
interactive login flow) subclasses `ConnectivityProvider`, validates its own
options, implements `start(host, port) -> Exposure`, and registers itself:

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
        # Spawn the provider client and wait for its public origin.
        ...
```

Import the module from `toolregistry_server.connectivity.__init__` so the
registration runs when the package is imported. Add the provider name to
its own option validation and, if it has a fixed origin, override
`public_origin`. `fallback_provider` and `fallback_option_names` declare the
conflict fallback.
