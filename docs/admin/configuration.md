# Configuration

The `enable_admin()` method accepts the following parameters:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `host` | `str` | `"127.0.0.1"` | The host address to bind to |
| `port` | `int` | `8081` | The port number to listen on |
| `serve_ui` | `bool` | `True` | Whether to serve the web UI at root path |
| `remote` | `bool` | `False` | Whether to allow remote connections |
| `auth_token` | `str \| None` | `None` | Authentication token for API access |
| `allow_private_hosts` | `bool` | `False` | Allow the panel to fetch an OpenAPI spec from, and register tools on, a loopback, link-local or private address |

## Configuration Examples

=== "Local Development"

    ```python
    # Default: local access only, no authentication
    info = registry.enable_admin()
    print(f"Admin panel: {info.url}")
    ```

=== "Remote Access"

    ```python
    # Remote access with auto-generated token
    info = registry.enable_admin(remote=True)
    print(f"Admin panel: {info.url}")
    print(f"Token: {info.token}")  # Auto-generated secure token
    ```

=== "Custom Token"

    ```python
    # Remote access with custom token
    info = registry.enable_admin(
        remote=True,
        auth_token="my-secure-token-123"
    )
    ```

=== "API Only"

    ```python
    # Disable web UI, serve API only
    info = registry.enable_admin(serve_ui=False)
    ```

=== "Local API Sources"

    ```python
    # The panel refuses loopback, link-local and private addresses by default
    # (#370).  Opt in to register tools from an API on this machine:
    info = registry.enable_admin(allow_private_hosts=True)
    ```

## Branding and Custom Head

`AdminServer` accepts `branding` and `custom_head` to customise the admin
panel identity without editing the UI. The dictionary follows the same shape
as the llm-rosetta gateway admin panel:

| Key | Where it appears | Default |
|-----|------------------|---------|
| `title` | Login screen, header, browser tab | deployment identity name |
| `subtitle` | Login screen and header (after the title) | localized "Console" / "Panel" |
| `version` | About card | none |
| `links` | About card links | ToolRegistry project links |
| `attribution` | About card footer line | none |

`links` is a list of `{"label", "url", "icon"}` entries; `icon` is optional and
one of `github`, `pypi`, `docker`, `docs`.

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

The branding mapping is serialised as `window.__branding` in the served shell
(escaping `</` so values cannot break out of the script element) and
`custom_head` is inserted before `</head>`. Values are validated when the
server is constructed; an unknown key or wrong type raises `ValueError`.

`GatewayAdapter` / the `gateway` command set the title to `ServerIdentity.name`
automatically, so downstream deployments (bashtool, polyseek, filewright,
toolregistry-hub) show their own name without extra wiring. Explicit
`admin_branding` / `admin_custom_head` arguments override it. The same values
can be declared in the tool configuration file:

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

## OpenAPI Spec Checks

Preview (`POST /api/sources/preview`) and registration
(`POST /api/sources/register`) compile every schema pattern in the document
before listing or registering a tool.

- A `pattern` keyword and every `patternProperties` key in an operation the
  integration turns into a tool (`get`, `post`, `put`, `delete`) are compiled.
  Only `parameters[].schema` and the `application/json` request body are
  inspected — the parts that become published tool parameters.
- A pattern that does not compile is refused with `400 Bad Request`. The
  message names the tool and the schema path (for example
  `tool 'api_get_item' parameters['id'].schema.pattern: ...`), and the
  registry is left untouched.
- The engine is `regex` when that optional package is installed — the same
  engine request-time validation uses — and the standard library `re`
  otherwise. The fallback is stricter: a pattern that only `regex` accepts,
  such as a variable-length lookbehind or `\p{...}`, is rejected at
  registration instead of being silently ignored later.
- Property names that happen to be data keywords (`default`, `enum`,
  `example`, ...) are walked as schemas, so a bad pattern under them is still
  caught. Data values on a schema object are not patterns and are not
  compiled.

This check exists because the failure used to arrive later: with `regex`
installed every call to the tool failed with a 500, and without it the
constraint was silently dropped.

## Managed Environments

A managed environment lifecycle is attached to the admin panel in one of two ways:

- `AdminServer(..., environment_lifecycle=lifecycle)` (or set `AdminApp.environment_lifecycle`) for an explicit lifecycle;
- otherwise the admin server uses the lifecycle attached to the registry (for example by `App` when started with `--environments-root PATH` or `environments.root`).

Without a lifecycle, `GET /api/environments` reports `available: false`
(`environment_lifecycle_unbound`) and the other environment routes return
`503`; the **Environments** tab explains that no lifecycle is attached.
`stage` and `upgrade` run local interpreter, resolver and probe commands and
require admin authentication (`403 forbidden_environment_provisioning` on an
unauthenticated panel). Environment-bound source preview/register requests also
require authentication, like `python` sources. See the
[Managed Environments guide](../guides/environments.md) for lifecycle, API and
UI details.

## AdminInfo Object

The `enable_admin()` method returns an `AdminInfo` object with the following attributes:

| Attribute | Type | Description |
|-----------|------|-------------|
| `host` | `str` | The host address the server is bound to |
| `port` | `int` | The port number the server is listening on |
| `url` | `str` | The full URL to access the admin panel |
| `token` | `str \| None` | The authentication token (if auth is enabled) |
