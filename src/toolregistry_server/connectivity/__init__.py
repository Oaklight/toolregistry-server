"""Expose a local gateway listener through an outbound connectivity provider.

Providers are pluggable through :class:`ConnectivityProvider` and
:func:`register_provider`.  Built-in providers cover Cloudflare quick
tunnels (``cloudflare_quick``), named tunnels (``cloudflare_auth``), and
relaying an existing inbound tunnel (``reverse_tunnel``); additional
providers (Tailscale Funnel, login-based flows) register themselves without
touching the gateway or CLI.

Example:
    ```python
    from toolregistry_server import App
    from toolregistry_server.connectivity import ConnectivityConfig

    gateway = App().create_gateway(
        config_path="tools.yaml",
        tokens=["secret"],
        connectivity=ConnectivityConfig(
            provider="cloudflare_auth",
            options={
                "token_file": "/path/to/token",
                "hostname": "tools.example.com",
            },
        ),
    )
    gateway.run(host="127.0.0.1", port=8000)
    ```
"""

from .cloudflare import CloudflareAuthProvider, CloudflareQuickProvider
from .errors import ConnectivityConflictError, ConnectivityError
from .lease import TunnelLease, default_lease_dir
from .models import ConnectivityConfig, Exposure
from .provider import (
    ConnectivityProvider,
    available_providers,
    create_provider,
    register_provider,
    unregister_provider,
)
from .reverse_tunnel import ReverseTunnelProvider
from .service import public_origin, public_url, start_provider
from .settings import (
    CONNECTIVITY_SECTION,
    connectivity_config_from_args,
    connectivity_public_url,
    load_connectivity_section,
    parse_reverse_listen,
)

__all__ = [
    "CONNECTIVITY_SECTION",
    "CloudflareAuthProvider",
    "CloudflareQuickProvider",
    "ConnectivityConfig",
    "ConnectivityConflictError",
    "ConnectivityError",
    "ConnectivityProvider",
    "Exposure",
    "ReverseTunnelProvider",
    "TunnelLease",
    "available_providers",
    "connectivity_config_from_args",
    "connectivity_public_url",
    "create_provider",
    "default_lease_dir",
    "load_connectivity_section",
    "parse_reverse_listen",
    "public_origin",
    "public_url",
    "register_provider",
    "start_provider",
    "unregister_provider",
]
