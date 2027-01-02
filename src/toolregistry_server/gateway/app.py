"""Native single-process OpenAPI, MCP streamable HTTP, SSE, and admin gateway.

Four frontends are matched on every request. Path and enable changes apply to
the next request without rebuilding MCP session state. Admin remains opt-in,
uses a separate operator token, and is reverse-proxied from a loopback listener.
"""

from __future__ import annotations

import argparse
import asyncio
import threading
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from .._vendor.httpserver import DEFAULT_MAX_BODY_SIZE
from .._vendor.structlog import get_logger
from ..adapters import Adapter
from ..adapters.openapi.adapter import DEFAULT_MAX_SSE_SUBSCRIBERS
from ..auth import load_tokens
from ..identity import ServerIdentity
from ..isolation import (
    DEFAULT_CLIENT_CONCURRENCY,
    DEFAULT_CONCURRENCY_TIMEOUT,
    ClientLimiter,
    configure_execution_log,
)
from ..regex_guard import DEFAULT_REGEX_BUDGET, DEFAULT_REGEX_TIMEOUT
from .admin import GatewayAdminHost
from .frontends import (
    DEFAULT_ENABLED,
    DEFAULT_PATHS,
    FRONTEND_NAMES,
    TRANSPORTS,
    Frontend,
    FrontendRegistry,
    normalize_path,
)
from .persistence import load_frontend_settings, persist_frontend_settings
from .unix import prepare_unix_socket

if TYPE_CHECKING:
    from ..route_table import RouteTable

logger = get_logger()
_CONNECTIVITY_POLL_INTERVAL = 0.25


def _positive_int(text: str) -> int:
    """Parse a byte count that must be greater than zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not a positive integer.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of bytes")
    return value


def _port_number(text: str) -> int:
    """Parse a TCP port number.

    Args:
        text: Command-line value.

    Returns:
        The port number between 1 and 65535.

    Raises:
        argparse.ArgumentTypeError: If the value is not a valid port.
    """
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"invalid port: {text!r}") from exc
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"port must be between 1 and 65535: {text!r}")
    return value


def _non_negative_int(text: str) -> int:
    """Parse an integer that may be zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not an integer >= 0.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _non_negative_float(text: str) -> float:
    """Parse a finite, non-negative number of seconds.

    Args:
        text: Command-line value.

    Returns:
        The parsed float.  ``0`` disables the bound.

    Raises:
        argparse.ArgumentTypeError: If the value is negative or not finite.
    """
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number of seconds")
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def _positive_count(text: str) -> int:
    """Parse an integer that must be at least one.

    Args:
        text: Command-line value.

    Returns:
        The parsed integer.

    Raises:
        argparse.ArgumentTypeError: If the value is not an integer >= 1.
    """
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {text!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _positive_seconds(text: str) -> float:
    """Parse a finite number of seconds that must be greater than zero.

    Args:
        text: Command-line value.

    Returns:
        The parsed float.

    Raises:
        argparse.ArgumentTypeError: If the value is not finite and positive.
    """
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {text!r}") from exc
    if value != value or value in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError("must be a finite number of seconds")
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def resolve_frontends(
    stored: dict[str, dict[str, Any]], overrides: dict[str, Any]
) -> list[Frontend]:
    """Merge stored frontend settings with explicit CLI overrides.

    Args:
        stored: Settings read by :func:`load_frontend_settings`.
        overrides: Keyword arguments that may contain ``<name>_path`` and
            ``<name>_enabled`` for each frontend.  ``None`` means "no
            override".

    Returns:
        One resolved :class:`Frontend` per name, in stable order.

    Raises:
        ValueError: If a path or enable override is invalid.
    """
    records: list[Frontend] = []
    for name in FRONTEND_NAMES:
        entry = stored.get(name, {})
        path_override = overrides.get(f"{name}_path")
        enabled_override = overrides.get(f"{name}_enabled")
        path = (
            path_override
            if path_override is not None
            else entry.get("path", DEFAULT_PATHS[name])
        )
        if enabled_override is None:
            enabled = entry.get("enabled", DEFAULT_ENABLED[name])
        else:
            if not isinstance(enabled_override, bool):
                raise ValueError(
                    f"{name} enable override must be a boolean, got {type(enabled_override).__name__}"
                )
            enabled = enabled_override
        records.append(
            Frontend(
                name=name,
                path=normalize_path(path),
                enabled=bool(enabled),
                transport=TRANSPORTS[name],
            )
        )
    return records


def _resolve_admin_token(
    admin_token: str | None, admin_token_file: str | None
) -> str | None:
    """Resolve the operator token from an inline value or a file.

    Args:
        admin_token: Inline token, or ``None``.
        admin_token_file: Path to a token file, or ``None``.

    Returns:
        The token with surrounding whitespace removed, or ``None``.

    Raises:
        ValueError: If both sources are given or the file is empty.
    """
    if admin_token is not None and admin_token_file is not None:
        raise ValueError("pass either admin_token or admin_token_file, not both")
    if admin_token_file is not None:
        from pathlib import Path

        try:
            text = Path(admin_token_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"could not read the admin token file: {exc}") from exc
        admin_token = text.strip()
        if not admin_token:
            raise ValueError(f"the admin token file is empty: {admin_token_file!r}")
    if admin_token is not None and (not admin_token.strip()):
        raise ValueError("the admin token must not be empty")
    return admin_token.strip() if admin_token is not None else None


class GatewayAdapter(Adapter):
    """Serve all configured frontends through zerodep httpserver."""

    def __init__(
        self,
        route_table: RouteTable,
        *,
        identity: ServerIdentity | None = None,
        frontends: list[Frontend] | None = None,
        tokens: list[str] | tuple[str, ...] | None = None,
        keys_db: str | None = None,
        principal_resolver: Any | None = None,
        oauth: Any | None = None,
        client_concurrency: int = DEFAULT_CLIENT_CONCURRENCY,
        concurrency_timeout: float = DEFAULT_CONCURRENCY_TIMEOUT,
        allow_operator_token: bool = False,
        execution_log: bool | None = None,
        backend: str = "httpserver",
        config_path: str | None = None,
        write_config: bool = True,
        server_url: str | None = None,
        host: str = "0.0.0.0",
        port: int = 8000,
        socket_path: str | None = None,
        max_body_size: int = DEFAULT_MAX_BODY_SIZE,
        stream_max_body_size: int = 0,
        max_sse_subscribers: int = DEFAULT_MAX_SSE_SUBSCRIBERS,
        regex_timeout: float = DEFAULT_REGEX_TIMEOUT,
        regex_budget: float = DEFAULT_REGEX_BUDGET,
        tools_list_ttl_ms: int | None = None,
        tools_list_cache_scope: Literal["public", "private"] | None = None,
        instructions: str | None = None,
        admin_token: str | None = None,
        admin_token_file: str | None = None,
        source_manager: Any = None,
        registry: Any = None,
        admin_allow_private_hosts: bool = False,
        admin_branding: Mapping[str, Any] | None = None,
        admin_custom_head: str | None = None,
        connectivity: Any = None,
        environment_lifecycle: Any = None,
    ) -> None:
        super().__init__(route_table)
        if backend != "httpserver":
            raise ValueError(
                f"Unknown gateway backend {backend!r}; choose 'httpserver'"
            )
        self._identity = identity or ServerIdentity()
        self._backend = backend
        self._config_path = config_path
        self._write_config = write_config
        self._tokens = tuple(tokens or ())
        self._keys_db = keys_db
        self._oauth = oauth
        self._provided_principal_resolver = principal_resolver
        self._principal_resolver = principal_resolver
        self._key_store: Any = None
        if self._principal_resolver is None and (keys_db or oauth is not None):
            from ..keystore import ApiKeyStore
            from ..oauth import build_resolver

            if keys_db:
                self._key_store = ApiKeyStore(keys_db)
            self._principal_resolver = build_resolver(
                keys_db, self._tokens, oauth, store=self._key_store
            )
        self._oauth_issuer = oauth.issuer if oauth is not None else None
        self._oauth_scopes = oauth.scopes_supported if oauth is not None else None
        self._openapi_auth = None
        if oauth is not None:
            from ..oauth import OpenAPIAuth

            self._openapi_auth = OpenAPIAuth(
                oauth,
                bearer_accepted=bool(self._tokens)
                or bool(
                    self._principal_resolver is not None
                    and getattr(self._principal_resolver, "has_keys", False)
                ),
            )
        self._client_limiter = ClientLimiter(client_concurrency, concurrency_timeout)
        self._allow_operator_token = bool(allow_operator_token)
        self._has_key_store = bool(
            self._principal_resolver is not None
            and getattr(self._principal_resolver, "has_keys", False)
        )
        self._refuse_operator_token = bool(
            not self._allow_operator_token and self._has_key_store
        )
        configure_execution_log(
            route_table.registry,
            enabled=execution_log,
            has_keys=self._has_key_store or oauth is not None,
        )
        self._server_url = server_url
        self._host = host
        self._port = port
        self._socket_path = socket_path
        self._max_body_size = max_body_size
        self._stream_max_body_size = stream_max_body_size
        self._max_sse_subscribers = max_sse_subscribers
        self._regex_timeout = regex_timeout
        self._regex_budget = regex_budget
        self._tools_list_ttl_ms = tools_list_ttl_ms
        self._tools_list_cache_scope = tools_list_cache_scope
        self._instructions = instructions
        self._admin_token = _resolve_admin_token(admin_token, admin_token_file)
        self._admin_allow_private_hosts = admin_allow_private_hosts
        self._admin_branding, self._admin_custom_head = self._resolve_admin_branding(
            config_path, admin_branding, admin_custom_head
        )
        self._source_manager = source_manager
        self._registry_obj = registry
        self._init_connectivity(connectivity)
        self._registry = FrontendRegistry(frontends)
        self._update_lock = threading.RLock()
        self._validate_backend()
        self._validate_admin()
        self._apply_connectivity(oauth)
        self._openapi_app = self._build_openapi_app()
        self._mcp_server = None
        self._session_manager: Any = None
        self._children_started = False
        self._children_closed = False
        self._owner_closed = False
        self._active_requests = 0
        self._activity_hook: Callable[[], None] | None = None
        panel_registry = (
            self._registry_obj
            if self._registry_obj is not None
            else route_table.registry
        )
        panel_key_store = self._key_store
        if panel_key_store is None and self._principal_resolver is not None:
            panel_key_store = getattr(self._principal_resolver, "store", None)
        if environment_lifecycle is None:
            environment_lifecycle = getattr(
                self._route_table, "environment_lifecycle", None
            )
            if environment_lifecycle is None:
                environment_lifecycle = getattr(
                    panel_registry, "_environment_lifecycle", None
                )
        self._environment_lifecycle = environment_lifecycle
        self._admin_host = GatewayAdminHost(
            registry=panel_registry,
            frontends=self,
            source_manager=self._source_manager,
            admin_token=self._admin_token or "",
            key_store=panel_key_store,
            allow_private_hosts=self._admin_allow_private_hosts,
            client_limiter=self._client_limiter,
            route_table=self._route_table,
            operator_tokens=self._tokens,
            environment_lifecycle=self._environment_lifecycle,
            branding=self._admin_branding,
            custom_head=self._admin_custom_head,
        )
        from .admin_proxy import create_admin_proxy
        from .native_app import NativeGatewayApp

        self._admin_proxy = create_admin_proxy(self._admin_host, scheme="http")
        self._native_app: Any = None
        self._mcp_app = None
        self._sse_app = None
        self._sse_transport = None
        self._mcp_transport = None
        self._native_app = NativeGatewayApp(
            registry=self._registry,
            children={
                "openapi": self._openapi_app,
                "admin": self._admin_proxy,
            },
            child_factory=self._child_factory,
            tokens=self._tokens,
            principal_resolver=self._principal_resolver,
            challenge=self._auth_challenge,
            active_requests=self._request_activity,
            metadata=self._serve_native_metadata,
            max_body_size=max(
                self._max_body_size, self._stream_max_body_size, 64 * 1024 * 1024
            ),
            child_max_body_sizes={
                "openapi": max(self._max_body_size, self._stream_max_body_size),
                "mcp": 64 * 1024 * 1024,
                "sse": 64 * 1024 * 1024,
                "admin": 64 * 1024 * 1024,
            },
        )
        self._native_app.on_startup(self.startup)
        self._native_app.on_shutdown(self.shutdown)
        logger.info(
            "Gateway frontends: "
            + ", ".join(
                f"{record.name}={record.path} ({('on' if record.enabled else 'off')})"
                for record in self._registry.snapshot()
            )
        )

    def _child_factory(self, name: str) -> Any:
        """Build one enabled native child on first use."""
        if name not in ("mcp", "sse") or not self._registry.get(name).enabled:
            return None
        if self._mcp_server is None:
            self._mcp_server = self._build_mcp_server()
        if name == "mcp":
            if self._mcp_app is None:
                self._mcp_app = self._build_mcp_app()
            return self._mcp_app
        if self._sse_app is None:
            self._sse_app, self._sse_transport = self._build_sse_app()
        return self._sse_app

    def _ensure_native_transports(self) -> None:
        """Prebuild currently enabled MCP children for startup and accounting."""
        for name in ("mcp", "sse"):
            child = self._child_factory(name)
            if child is not None and self._native_app is not None:
                self._native_app.children[name] = child

    def _validate_backend(self) -> None:
        """Validate the exclusively native backend selector."""
        if self._backend != "httpserver":
            raise ValueError("unsupported gateway backend")

    def _resolve_admin_branding(
        self,
        config_path: str | None,
        admin_branding: Mapping[str, Any] | None,
        admin_custom_head: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve admin branding and custom head from arguments and config.

        The identity name is the default admin title so every downstream
        server (bashtool, polyseek, filewright, hub) shows its own name
        without further wiring.  An explicit ``title`` wins.
        """
        from ..admin.branding import load_admin_section, normalize_branding

        if admin_branding is None or admin_custom_head is None:
            section = load_admin_section(config_path)
            admin_branding = admin_branding or section.get("branding")
            admin_custom_head = admin_custom_head or section.get("custom_head")
        merged = dict(admin_branding) if admin_branding else {}
        if not merged.get("title"):
            merged["title"] = self._identity.name
        if admin_custom_head is not None and not isinstance(admin_custom_head, str):
            raise ValueError("'admin_custom_head' must be a string")
        return normalize_branding(merged), admin_custom_head

    def _validate_admin(self) -> None:
        """Require an operator token when the admin frontend is enabled.

        Raises:
            ValueError: If the admin frontend is enabled without a token.
                Serving tokens and the operator token are different
                credentials; the panel must never be reachable with a token
                that merely grants tool access.
        """
        if not self._registry.get("admin").enabled:
            return
        if not self._admin_token:
            raise ValueError(
                "the admin frontend requires an operator token; pass --admin-token or --admin-token-file"
            )

    def _init_connectivity(self, connectivity: Any) -> None:
        """Build the configured provider, if any.

        Args:
            connectivity: Connectivity configuration passed by the caller.
        """
        self._connectivity_config = connectivity
        self._connectivity_provider: Any = None
        self._exposure: Any = None
        self._connectivity_lock = threading.RLock()
        self._connectivity_state = "disabled"
        self._connectivity_provider_name = "none"
        self._connectivity_origin: str | None = None
        self._connectivity_error: str | None = None
        self._server_url_source = "explicit" if self._server_url else None
        if connectivity is None or not connectivity.enabled:
            return
        from ..connectivity import create_provider

        provider = create_provider(
            connectivity, on_status=lambda message: logger.info(message)
        )
        if provider is None:
            return
        self._connectivity_provider = provider
        self._connectivity_provider_name = provider.name
        self._connectivity_state = "stopped"

    def _apply_connectivity(self, oauth: Any | None) -> None:
        """Validate connectivity and derive a static public server URL.

        Args:
            oauth: The OAuth settings object, if any.
        """
        if self._connectivity_provider is None:
            return
        self._validate_connectivity(oauth)
        origin = self._connectivity_provider.public_origin
        if origin and self._server_url is None:
            mcp = self._registry.get("mcp")
            self._server_url = f"{origin.rstrip('/')}{mcp.path}"
            self._server_url_source = "connectivity"

    def _validate_connectivity(self, oauth: Any | None) -> None:
        """Reject connectivity settings this server cannot honour.

        Args:
            oauth: The OAuth settings object, if any.

        Raises:
            ValueError: If the backend cannot report a bound TCP port, the
                listener is a Unix socket, no authentication is configured,
                or a dynamic-origin provider is combined with OAuth.
        """
        if self._backend != "httpserver":
            raise ValueError("connectivity exposure requires the native backend")
        if self._socket_path is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot expose a Unix domain socket"
            )
        if not self._tokens and self._principal_resolver is None:
            raise ValueError(
                "connectivity exposure requires authentication; configure --tokens, --keys-db or OAuth before exposing the gateway"
            )
        provider = self._connectivity_provider
        oauth_enabled = oauth is not None and bool(getattr(oauth, "issuer", None))
        if provider is not None and oauth_enabled:
            config = self._connectivity_config
            fallback = (
                config is not None
                and bool(getattr(config, "fallback", False))
                and (provider.fallback_provider is not None)
            )
            if provider.public_origin is None or fallback:
                raise ValueError(
                    "a dynamic public URL (cloudflare_quick, a provider without a fixed origin, or a fallback-enabled fixed tunnel) cannot be combined with OAuth; configure cloudflare_auth with --cf-hostname and disable fallback, or remove OAuth"
                )

    def _rebuild_owned_authentication(self) -> None:
        """Reopen gateway-owned authentication after a serve generation closes.

        A caller-provided resolver remains caller-owned and is never replaced.
        For ``keys_db``/OAuth construction, the resolver, OpenAPI document auth,
        admin host, and native dispatcher must all reference the new store.
        """
        if self._provided_principal_resolver is not None:
            return
        if not (self._keys_db or self._oauth is not None):
            return
        from ..keystore import ApiKeyStore
        from ..oauth import OpenAPIAuth, build_resolver

        self._key_store = ApiKeyStore(self._keys_db) if self._keys_db else None
        self._principal_resolver = build_resolver(
            self._keys_db,
            self._tokens,
            self._oauth,
            store=self._key_store,
        )
        self._openapi_auth = None
        if self._oauth is not None:
            self._openapi_auth = OpenAPIAuth(
                self._oauth,
                bearer_accepted=bool(self._tokens)
                or bool(
                    self._principal_resolver is not None
                    and getattr(self._principal_resolver, "has_keys", False)
                ),
            )
        self._has_key_store = bool(
            self._principal_resolver is not None
            and getattr(self._principal_resolver, "has_keys", False)
        )
        self._refuse_operator_token = bool(
            not self._allow_operator_token and self._has_key_store
        )
        self._admin_host._key_store = self._key_store or getattr(
            self._principal_resolver, "store", None
        )
        self._native_app._principal_resolver = self._principal_resolver

    async def _prepare_serve_generation(self) -> None:
        """Rebuild every closed child and owned resource for a new listener."""
        if not self._children_closed:
            return
        try:
            self._rebuild_owned_authentication()
            self._mcp_server = None
            self._mcp_app = None
            self._mcp_transport = None
            self._session_manager = None
            self._sse_app = None
            self._sse_transport = None
            self._openapi_app = self._build_openapi_app()
            self._native_app.children.clear()
            self._native_app.children.update(
                {"openapi": self._openapi_app, "admin": self._admin_proxy}
            )
            self._native_app.reset_child_lifecycle()
            self._children_started = False
            self._children_closed = False
            self._owner_closed = False
        except BaseException:
            # A failed rebuild may already have opened a replacement key store
            # or registered child listeners. Close this partial generation
            # before allowing a later retry.
            self._children_closed = False
            self._owner_closed = False
            await self.shutdown()
            raise

    def _build_openapi_app(self) -> Any:
        """Build the shared native OpenAPI child application."""
        from ..adapters.openapi.server_app import create_httpserver_app

        identity = self._identity
        return create_httpserver_app(
            self._route_table,
            title=identity.name,
            version=identity.version,
            description=identity.description,
            tokens=None,
            max_body_size=self._max_body_size,
            stream_max_body_size=self._stream_max_body_size,
            max_sse_subscribers=self._max_sse_subscribers,
            regex_timeout=self._regex_timeout,
            regex_budget=self._regex_budget,
            principal_resolver=self._principal_resolver,
            openapi_auth=self._openapi_auth,
            install_auth=False,
            client_limiter=self._client_limiter,
        )

    def _build_mcp_server(self) -> Any:
        """Build one native MCP dispatcher shared by both HTTP transports."""
        from ..adapters.mcp.native_server import create_native_mcp_server

        return create_native_mcp_server(
            self._route_table,
            self._identity.name,
            list_tools_ttl_ms=self._tools_list_ttl_ms,
            list_tools_cache_scope=self._tools_list_cache_scope,
            version=self._identity.version,
            instructions=self._instructions,
            principal_resolver=self._principal_resolver,
            refuse_operator_token=self._refuse_operator_token,
            client_limiter=self._client_limiter,
        )

    def _build_mcp_app(self) -> Any:
        """Build the internal root streamable HTTP child application."""
        from .._vendor.httpserver import App

        app = App(max_body_size=max(self._max_body_size, 64 * 1024 * 1024))
        server = self._mcp_server
        assert server is not None
        transport = server.create_streamable_http_transport(json_response=False)
        transport.register(app)
        self._mcp_transport = transport
        self._session_manager = transport
        return app

    def _build_sse_app(self) -> tuple[Any, Any]:
        """Build legacy SSE and retain its transport for activity accounting."""
        server = self._mcp_server
        assert server is not None
        app = server.create_legacy_sse_app(
            public_path_provider=lambda: self._registry.get("sse").path
        )
        return app, app._native_transport

    def _prm_url(self) -> str | None:
        """Return the current protected-resource metadata URL, or ``None``.

        Mirrors :meth:`_serve_metadata`: a Unix-socket hub without a public
        URL publishes no metadata, so its challenge advertises no URL either.
        """
        if self._socket_path is not None and self._server_url is None:
            return None
        mcp = self._registry.get("mcp")
        resource = self._server_url or f"http://{self._host}:{self._port}{mcp.path}"
        parsed = urlparse(resource)
        return f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource{parsed.path}"

    def _auth_challenge(self) -> str:
        """Return the ``WWW-Authenticate`` value for a rejected request."""
        prm = self._prm_url()
        if prm is None:
            return "Bearer"
        return f'Bearer resource_metadata="{prm}"'

    @property
    def app(self) -> Any:
        """Return the composed native root application."""
        return self._native_app

    def _public_frontend(self, record: Frontend) -> dict[str, Any]:
        """Return the public record served by the native dispatcher."""
        return record.as_dict()

    def list_frontends(self) -> list[dict[str, Any]]:
        """Return the current frontend configuration.

        Returns:
            A list of records with ``name``, ``path``, ``enabled`` and
            ``transport`` keys, in stable order.
        """
        return [self._public_frontend(record) for record in self._registry.snapshot()]

    def set_activity_hook(self, hook: Callable[[], None] | None) -> None:
        """Call *hook* for every HTTP request that reaches the dispatcher.

        A local hub uses this to measure idle time.  The hook runs before
        authentication, must return quickly and must not raise.

        Args:
            hook: The callback, or ``None`` to remove it.
        """
        self._activity_hook = hook
        self._native_app.set_activity_hook(hook)

    def _request_activity(self) -> Any:
        """Return a context manager counting one in-flight HTTP request."""
        gateway = self

        class Activity:
            def __enter__(self) -> None:
                gateway._active_requests += 1

            def __exit__(self, *args: Any) -> None:
                gateway._active_requests -= 1

        return Activity()

    def open_session_count(self) -> int:
        """Return open native MCP sessions plus in-flight HTTP requests."""
        sessions = 0
        transport = getattr(self, "_mcp_transport", None)
        if transport is not None:
            sessions += len(getattr(transport, "_http_sessions", {}))
        transport = getattr(self, "_sse_transport", None)
        if transport is not None:
            sessions += len(getattr(transport, "_sessions", {}))
        return sessions + self._active_requests

    def update_frontend(
        self, name: str, *, enabled: bool | None = None, path: str | None = None
    ) -> dict[str, Any]:
        """Change one frontend and optionally persist the change.

        The change applies to the next request.  The MCP session manager is
        never rebuilt.  When the configuration file cannot be written, the
        in-memory change still applies and the result carries a warning.  A
        request that changes nothing leaves the file untouched and reports
        no warning.

        Args:
            name: Frontend name.
            enabled: New enable flag, or ``None`` to keep the current value.
            path: New mount path, or ``None`` to keep the current value.

        Returns:
            The updated record plus ``persisted`` and ``warning``.
            ``persisted`` is true only when the file was rewritten.

        Raises:
            ValueError: If *name* is unknown, no change is requested, a value
                is invalid, or the backend cannot apply the change.
        """
        if enabled is None and path is None:
            raise ValueError("update_frontend requires 'enabled' or 'path'")
        if name == "admin" and enabled is True and (not self._admin_token):
            raise ValueError(
                "the admin frontend requires an operator token; pass --admin-token or --admin-token-file"
            )
        with self._update_lock:
            current = self._registry.get(name)
            record = self._registry.update(name, enabled=enabled, path=path)
            self._ensure_native_transports()
            if record == current:
                persisted, warning = (False, None)
            else:
                persisted, warning = persist_frontend_settings(
                    self._config_path,
                    name=record.name,
                    path=record.path,
                    enabled=record.enabled,
                    write_config=self._write_config,
                )
        result = self._public_frontend(record)
        result["persisted"] = persisted
        result["warning"] = warning
        return result

    async def _serve_native_metadata(self, request: Any) -> Any:
        """Answer protected-resource metadata for the current MCP path."""
        from .native_app import protected_resource_metadata

        return protected_resource_metadata(
            request,
            registry=self._registry,
            enabled=bool(self._tokens) or self._principal_resolver is not None,
            socket_path=self._socket_path,
            server_url=self._server_url,
            host=self._host,
            port=self._port,
            oauth_issuer=self._oauth_issuer,
            oauth_scopes=self._oauth_scopes,
        )

    async def startup(self) -> None:
        """Start child hooks and the admin listener for this serve generation."""
        if self._children_started and not self._children_closed:
            return
        self._children_started = True
        self._children_closed = False
        self._owner_closed = False
        try:
            self._ensure_native_transports()
            await self._native_app.startup_children()
            self._start_admin_if_enabled()
        except BaseException:
            await self.shutdown()
            raise

    def _start_admin_if_enabled(self) -> None:
        """Start the loopback admin panel only when explicitly enabled."""
        if self._registry.get("admin").enabled:
            self._admin_host.ensure_started()

    async def shutdown(self) -> None:
        """Close child transports and gateway-owned resources exactly once."""
        if self._children_closed and self._owner_closed:
            return
        try:
            if not self._children_closed:
                self._children_closed = True
                await self._native_app.shutdown_children()
                if self._mcp_server is not None and self._mcp_transport is None:
                    # Streamable HTTP closes its dispatcher itself. Legacy SSE
                    # does not, so the owner must cover SSE-only configurations.
                    await self._mcp_server.aclose()
        finally:
            if not self._owner_closed:
                self._owner_closed = True
                self._admin_host.stop()
                self._session_manager = None
                self.close()

    def close(self) -> None:
        """Close the API key store opened for ``keys_db``, if any."""
        store = self._key_store
        self._key_store = None
        if store is not None:
            store.close()

    @property
    def exposure(self) -> Any:
        """The active connectivity exposure, while the gateway is running."""
        return self._exposure

    def connectivity_status(self) -> dict[str, Any]:
        """Return the read-only connectivity exposure status.

        Returns:
            A dict with ``provider``, ``status`` (``disabled``, ``stopped``,
            ``starting``, ``active`` or ``failed``), ``origin`` and
            ``error``.  The admin panel renders this record and has no
            start or stop control.
        """
        with self._connectivity_lock:
            return {
                "provider": self._connectivity_provider_name,
                "status": self._connectivity_state,
                "origin": self._connectivity_origin,
                "error": self._connectivity_error,
            }

    def _start_connectivity(self, bound: tuple[str, int] | None) -> Any:
        """Start the configured connectivity exposure on the bound port.

        Args:
            bound: The bound TCP ``(host, port)`` pair.

        Returns:
            The started exposure, or ``None`` when no exposure is configured.

        Raises:
            ValueError: If the listener is not a TCP listener.
            ConnectivityError: If the provider fails to start.
        """
        provider = self._connectivity_provider
        if provider is None:
            return None
        if bound is None or self._socket_path is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot expose a Unix domain socket"
            )
        from ..connectivity import start_provider

        with self._connectivity_lock:
            self._connectivity_state = "starting"
            self._connectivity_origin = None
            self._connectivity_error = None
        try:
            exposure = start_provider(
                provider,
                config=self._connectivity_config,
                host=bound[0],
                port=bound[1],
                on_status=lambda message: logger.info(message),
            )
        except Exception as exc:
            with self._connectivity_lock:
                self._connectivity_state = "failed"
                self._connectivity_error = str(exc)
                if self._server_url_source == "connectivity":
                    self._server_url = None
                    self._server_url_source = None
            logger.error(f"Connectivity exposure failed: {exc}")
            raise
        with self._connectivity_lock:
            self._exposure = exposure
            self._connectivity_provider_name = exposure.provider
            self._connectivity_state = "active"
            self._connectivity_origin = exposure.origin
            self._connectivity_error = None
            if self._server_url_source != "explicit":
                mcp = self._registry.get("mcp")
                self._server_url = f"{exposure.origin.rstrip('/')}{mcp.path}"
                self._server_url_source = "connectivity"
        logger.info(
            f"Connectivity exposure ready: {exposure.origin} ({exposure.provider})"
        )
        self._watch_exposure(exposure)
        return exposure

    def _watch_exposure(self, exposure: Any) -> None:
        """Watch *exposure* and mark it failed if its child process exits."""

        def watch() -> None:
            while True:
                time.sleep(_CONNECTIVITY_POLL_INTERVAL)
                with self._connectivity_lock:
                    if self._exposure is not exposure:
                        return
                if not exposure.alive():
                    self._mark_exposure_exited(exposure)
                    return

        threading.Thread(target=watch, name="connectivity-monitor", daemon=True).start()

    def _mark_exposure_exited(self, exposure: Any) -> None:
        """Record an unexpected tunnel exit and release its resources."""
        reason = getattr(exposure, "exit_reason", "process exited")
        error = f"{exposure.provider} {reason}"
        with self._connectivity_lock:
            if self._exposure is not exposure:
                return
            self._exposure = None
        try:
            exposure.stop()
        except Exception as exc:
            logger.warning(f"Could not clean up exited connectivity exposure: {exc}")
        with self._connectivity_lock:
            self._connectivity_state = "failed"
            self._connectivity_origin = None
            self._connectivity_error = error
            if self._server_url_source == "connectivity":
                self._server_url = None
                self._server_url_source = None
        logger.warning(f"Connectivity exposure stopped unexpectedly: {error}")

    def _stop_connectivity(self) -> None:
        """Stop the active exposure during gateway shutdown."""
        with self._connectivity_lock:
            exposure = self._exposure
            self._exposure = None
            if exposure is not None and self._connectivity_state == "active":
                self._connectivity_state = "stopped"
                self._connectivity_origin = None
                if self._server_url_source == "connectivity":
                    self._server_url = None
                    self._server_url_source = None
        if exposure is None:
            return
        try:
            exposure.stop()
        except Exception as exc:
            logger.warning(f"Could not stop connectivity exposure: {exc}")
            with self._connectivity_lock:
                self._connectivity_state = "failed"
                self._connectivity_error = str(exc)

    def run(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 8000,
        reload: bool = False,
        socket_path: str | None = None,
        on_started: Callable[[Any, tuple[str, int] | None], None] | None = None,
        **kwargs: Any,
    ) -> None:
        """Run the native listener, optionally on a Unix domain socket."""
        if reload:
            logger.warning("--reload is not supported in gateway mode; it is ignored")
        asyncio.run(
            self.run_async(
                host=host,
                port=port,
                socket_path=socket_path,
                on_started=on_started,
            )
        )

    async def run_async(self, **kwargs: Any) -> None:
        """Serve the native app in the current event loop."""
        host = kwargs.get("host", "0.0.0.0")
        port = kwargs.get("port", 8000)
        target = kwargs.get("socket_path")
        if target is None:
            target = self._socket_path
        on_started = kwargs.get("on_started")
        if self._connectivity_provider is not None and target is not None:
            raise ValueError(
                "connectivity exposure requires a TCP listener; it cannot "
                "expose a Unix domain socket"
            )
        self._host = host
        self._port = port
        self._socket_path = target
        if target is not None:
            prepare_unix_socket(target)
            if self._server_url is None and (
                self._tokens or self._principal_resolver is not None
            ):
                logger.warning(
                    "A gateway on a Unix socket publishes no protected-resource "
                    "metadata unless --server-url is configured"
                )
        user_on_started = on_started

        def started(app: Any) -> None:
            bound = None if target is not None else (app.host, app.port)
            self._host = app.host or host
            self._port = app.port or port
            if self._connectivity_provider is not None:
                self._start_connectivity(bound)
            if user_on_started is not None:
                user_on_started(app, bound)

        try:
            await self._prepare_serve_generation()
            await self._native_app.serve(host, port, socket=target, on_started=started)
        except KeyboardInterrupt:
            logger.info("Gateway shutdown requested")
            self._native_app.shutdown()
            if self._native_app._shutdown_event is not None:
                await self._native_app._shutdown_event.wait()
        finally:
            self._stop_connectivity()
            await self.shutdown()

    @staticmethod
    def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
        """Add gateway-specific CLI arguments.

        Args:
            parser: The ``gateway`` subparser.
        """
        Adapter.add_cli_arguments(parser)
        parser.add_argument(
            "--host",
            type=str,
            default="0.0.0.0",
            help="Host to bind the gateway to (default: 0.0.0.0)",
        )
        parser.add_argument(
            "--port",
            type=int,
            default=8000,
            help="Port to bind the gateway to (default: 8000)",
        )
        parser.add_argument(
            "--socket",
            dest="socket_path",
            type=str,
            default=None,
            metavar="PATH",
            help="Unix domain socket to bind instead of --host/--port (POSIX only; not usable by clients without a UDS transport)",
        )
        parser.add_argument(
            "--tokens",
            type=str,
            default=None,
            metavar="PATH",
            help="Path to a file of Bearer tokens (one per line). The same tokens protect every frontend",
        )
        parser.add_argument(
            "--keys-db",
            type=str,
            default=None,
            metavar="PATH",
            help="SQLite database of inbound API keys. Client keys are scoped; --tokens stay unscoped operator credentials",
        )
        parser.add_argument(
            "--client-concurrency",
            type=_positive_count,
            default=DEFAULT_CLIENT_CONCURRENCY,
            metavar="N",
            help=f"In-flight calls one client may run at once, unless its key sets a lower concurrency (default: {DEFAULT_CLIENT_CONCURRENCY})",
        )
        parser.add_argument(
            "--concurrency-timeout",
            type=_positive_seconds,
            default=DEFAULT_CONCURRENCY_TIMEOUT,
            metavar="SECONDS",
            help=f"How long a call waits for its client's slot before it is refused (default: {DEFAULT_CONCURRENCY_TIMEOUT:g})",
        )
        parser.add_argument(
            "--allow-operator-token",
            action="store_true",
            help="Accept static --tokens credentials on MCP when --keys-db is set. Without this flag a key-scoped MCP endpoint refuses them",
        )
        parser.add_argument(
            "--execution-log",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Record every tool call in the registry execution log (default: on when --keys-db is set; the admin Logs page shows the entries)",
        )
        parser.add_argument(
            "--server-url",
            type=str,
            default=None,
            metavar="URL",
            help="Public URL of the MCP endpoint, used for protected-resource metadata (e.g. https://tools.example.com/mcp)",
        )
        parser.add_argument(
            "--backend",
            choices=("httpserver",),
            default="httpserver",
            help="Native zerodep HTTP backend (default and only backend)",
        )
        parser.add_argument(
            "--max-body-size",
            type=_positive_int,
            default=DEFAULT_MAX_BODY_SIZE,
            metavar="BYTES",
            help=f"Largest request body accepted by the OpenAPI frontend, in bytes (default: {DEFAULT_MAX_BODY_SIZE})",
        )
        parser.add_argument(
            "--stream-max-body-size",
            type=_non_negative_int,
            default=0,
            metavar="BYTES",
            help="Stream large tool-call bodies on the OpenAPI frontend; tool routes then accept up to BYTES without buffering the whole body. Must exceed --max-body-size. 0 disables streaming (default)",
        )
        parser.add_argument(
            "--regex-timeout",
            type=_non_negative_float,
            default=DEFAULT_REGEX_TIMEOUT,
            metavar="SECONDS",
            help=f"Per-match ceiling for spec-supplied regexes (default: {DEFAULT_REGEX_TIMEOUT:g}); 0 disables execution",
        )
        parser.add_argument(
            "--regex-budget",
            type=_non_negative_float,
            default=DEFAULT_REGEX_BUDGET,
            metavar="SECONDS",
            help=f"Per-request ceiling for spec-supplied regex matches (default: {DEFAULT_REGEX_BUDGET:g}); 0 disables execution",
        )
        parser.add_argument(
            "--strict-spec-regex",
            action="store_true",
            help="Abort startup when an OpenAPI source contains an invalid regex; by default that source is skipped and logged",
        )
        parser.add_argument(
            "--tools-list-ttl-ms",
            type=int,
            default=None,
            metavar="MS",
            help="ttlMs cache hint for MCP tools/list (default: 300000)",
        )
        parser.add_argument(
            "--tools-list-cache-scope",
            choices=("public", "private"),
            default=None,
            help="cacheScope hint for MCP tools/list (default: private)",
        )
        paths = parser.add_argument_group("frontend paths")
        paths.add_argument(
            "--openapi-path",
            default=None,
            metavar="PATH",
            help="Mount path for the OpenAPI frontend (default: /openapi)",
        )
        paths.add_argument(
            "--mcp-path",
            default=None,
            metavar="PATH",
            help="Mount path for MCP streamable-HTTP (default: /mcp)",
        )
        paths.add_argument(
            "--sse-path",
            default=None,
            metavar="PATH",
            help="Mount path for MCP SSE (default: /sse)",
        )
        paths.add_argument(
            "--admin-path",
            default=None,
            metavar="PATH",
            help="Mount path for the admin panel (default: /admin)",
        )
        switches = parser.add_argument_group("frontend switches")
        switches.add_argument(
            "--openapi",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable the OpenAPI frontend (default: enabled)",
        )
        switches.add_argument(
            "--mcp",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable MCP streamable-HTTP (default: enabled)",
        )
        switches.add_argument(
            "--sse",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable MCP SSE (default: enabled)",
        )
        switches.add_argument(
            "--admin",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Enable or disable the admin panel (default: disabled)",
        )
        admin = parser.add_argument_group("admin panel")
        admin.add_argument(
            "--admin-token",
            type=str,
            default=None,
            metavar="TOKEN",
            help="Operator token accepted by the admin panel. Required when the admin frontend is enabled. Prefer --admin-token-file so the secret does not appear in the process list",
        )
        admin.add_argument(
            "--admin-token-file",
            type=str,
            default=None,
            metavar="PATH",
            help="Read the admin operator token from PATH",
        )
        admin.add_argument(
            "--admin-allow-private-hosts",
            action="store_true",
            help="Allow the admin panel to fetch a source URL that resolves to a loopback, link-local or private address",
        )
        from ..connectivity import available_providers

        exposure = parser.add_argument_group("connectivity exposure")
        exposure.add_argument(
            "--connectivity",
            choices=available_providers(),
            default=None,
            help="Expose the local listener through a tunnel (default: none). cloudflare_quick assigns a temporary trycloudflare.com URL; cloudflare_auth runs a named tunnel with --cf-token/--cf-token-file and --cf-hostname; reverse_tunnel relays an existing inbound tunnel with --reverse-listen and --public-origin",
        )
        exposure.add_argument(
            "--connectivity-fallback",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="When a fixed tunnel is held by another live process, fall back to cloudflare_quick instead of failing (default: off)",
        )
        token_source = exposure.add_mutually_exclusive_group()
        token_source.add_argument(
            "--cf-token",
            default=None,
            metavar="TOKEN",
            help="Cloudflare tunnel token for cloudflare_auth. Prefer --cf-token-file so the secret does not appear in the process list",
        )
        token_source.add_argument(
            "--cf-token-file",
            default=None,
            metavar="PATH",
            help="Read the Cloudflare tunnel token from PATH",
        )
        exposure.add_argument(
            "--cf-hostname",
            default=None,
            metavar="HOST",
            help="Public hostname routed to this tunnel in the Cloudflare dashboard (required for cloudflare_auth)",
        )
        exposure.add_argument(
            "--cloudflared-bin",
            default=None,
            metavar="PATH",
            help="cloudflared executable or command name (default: search PATH and conventional install locations)",
        )
        exposure.add_argument(
            "--cf-timeout",
            type=_positive_seconds,
            default=None,
            metavar="SECONDS",
            help="Seconds to wait for cloudflared to report a URL or tunnel registration (default: 30 quick, 25 auth)",
        )
        route = exposure.add_mutually_exclusive_group()
        route.add_argument(
            "--cf-proxy",
            default=None,
            metavar="URL",
            help="Send cloudflared traffic through an existing HTTP or SOCKS proxy (http://, https://, socks5://, socks5h://). Mutually exclusive with --cf-ssh-jump",
        )
        route.add_argument(
            "--cf-ssh-jump",
            default=None,
            metavar="USER@HOST",
            help="Reach Cloudflare through an SSH jump host: starts 'ssh -N -D' as a local SOCKS5 proxy and points cloudflared at it. Requires key/agent authentication and known_hosts",
        )
        exposure.add_argument(
            "--cf-ssh-port",
            type=_port_number,
            default=None,
            metavar="PORT",
            help="SSH jump host port (default: 22)",
        )
        exposure.add_argument(
            "--cf-ssh-key",
            default=None,
            metavar="PATH",
            help="Private key file passed to the SSH jump host (-i)",
        )
        exposure.add_argument(
            "--cf-ssh-timeout",
            type=_positive_seconds,
            default=None,
            metavar="SECONDS",
            help="Seconds to wait for the SSH jump host to open its local SOCKS5 listener (default: 15)",
        )
        exposure.add_argument(
            "--reverse-listen",
            default=None,
            metavar="HOST:PORT",
            help="Local ingress address an existing inbound tunnel forwards to (reverse_tunnel); the gateway relays it to its own bound port",
        )
        exposure.add_argument(
            "--public-origin",
            default=None,
            metavar="URL",
            help="Public origin served by the existing tunnel (required for reverse_tunnel, e.g. https://tools.example.com)",
        )

    @classmethod
    def create(cls, route_table: RouteTable, **kwargs) -> GatewayAdapter:
        """Build a gateway adapter without starting the listener.

        Args:
            route_table: The shared RouteTable.
            **kwargs: Adapter construction and transport options.

        Returns:
            A configured adapter.
        """
        identity = kwargs.get("identity") or ServerIdentity()
        tokens = kwargs.get("tokens")
        if tokens is None:
            tokens = load_tokens(kwargs.get("tokens_path"))
        stored = load_frontend_settings(kwargs.get("config_path"))
        frontends = resolve_frontends(stored, kwargs)
        admin_branding = kwargs.get("admin_branding")
        admin_custom_head = kwargs.get("admin_custom_head")
        if "connectivity" in kwargs:
            connectivity = kwargs.get("connectivity")
        elif kwargs.get("config_path"):
            from ..connectivity.settings import connectivity_config_from_args

            connectivity = connectivity_config_from_args(
                argparse.Namespace(), kwargs.get("config_path")
            )
        else:
            connectivity = None
        return cls(
            route_table,
            identity=identity,
            frontends=frontends,
            tokens=tokens or None,
            keys_db=kwargs.get("keys_db"),
            principal_resolver=kwargs.get("principal_resolver"),
            oauth=kwargs.get("oauth"),
            client_concurrency=kwargs.get(
                "client_concurrency", DEFAULT_CLIENT_CONCURRENCY
            ),
            concurrency_timeout=kwargs.get(
                "concurrency_timeout", DEFAULT_CONCURRENCY_TIMEOUT
            ),
            allow_operator_token=kwargs.get("allow_operator_token", False),
            execution_log=kwargs.get("execution_log"),
            backend=kwargs.get("backend", "httpserver"),
            config_path=kwargs.get("config_path"),
            write_config=kwargs.get("write_config", True),
            socket_path=kwargs.get("socket_path"),
            server_url=kwargs.get("server_url"),
            host=kwargs.get("host", "0.0.0.0"),
            port=kwargs.get("port", 8000),
            max_body_size=kwargs.get("max_body_size", DEFAULT_MAX_BODY_SIZE),
            stream_max_body_size=kwargs.get("stream_max_body_size", 0),
            max_sse_subscribers=kwargs.get(
                "max_sse_subscribers", DEFAULT_MAX_SSE_SUBSCRIBERS
            ),
            regex_timeout=kwargs.get("regex_timeout", DEFAULT_REGEX_TIMEOUT),
            regex_budget=kwargs.get("regex_budget", DEFAULT_REGEX_BUDGET),
            tools_list_ttl_ms=kwargs.get("tools_list_ttl_ms"),
            tools_list_cache_scope=kwargs.get("tools_list_cache_scope"),
            instructions=kwargs.get("instructions"),
            admin_token=kwargs.get("admin_token"),
            admin_token_file=kwargs.get("admin_token_file"),
            source_manager=kwargs.get("source_manager"),
            registry=kwargs.get("registry"),
            admin_allow_private_hosts=kwargs.get("admin_allow_private_hosts", False),
            admin_branding=admin_branding,
            admin_custom_head=admin_custom_head,
            connectivity=connectivity,
            environment_lifecycle=kwargs.get("environment_lifecycle"),
        )

    @classmethod
    def create_and_run(cls, route_table: RouteTable, **kwargs) -> None:
        """Construct and run a gateway in one step.

        Args:
            route_table: The shared RouteTable.
            **kwargs: Adapter construction and transport options.
        """
        gateway = cls.create(route_table, **kwargs)
        gateway.run(
            host=kwargs.get("host", "0.0.0.0"),
            port=kwargs.get("port", 8000),
            reload=kwargs.get("reload", False),
        )


def create_gateway_app(route_table: RouteTable, **kwargs: Any) -> Any:
    """Build the native gateway application without starting a listener."""
    return GatewayAdapter.create(route_table, **kwargs).app


__all__ = ["GatewayAdapter", "create_gateway_app", "resolve_frontends"]
