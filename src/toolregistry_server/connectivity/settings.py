"""Read connectivity settings from CLI arguments and configuration files.

The configuration file stores the section as::

    connectivity:
      provider: cloudflare_auth
      fallback: false
      options:
        token_file: /path/to/tunnel-token
        hostname: tools.example.com

Command-line flags override the file.  Provider-specific option keys live
under ``options`` so a new provider adds its own keys without changing this
module.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .models import ConnectivityConfig
from .service import public_url

#: Top-level configuration section that holds connectivity settings.
CONNECTIVITY_SECTION = "connectivity"

#: Keys accepted inside the section.
_SECTION_KEYS = frozenset({"provider", "fallback", "options"})

#: CLI argument name -> canonical provider option name.
_ARG_OPTION_MAP: dict[str, str] = {
    "cf_token": "token",
    "cf_token_file": "token_file",
    "cf_hostname": "hostname",
    "cloudflared_bin": "binary",
    "cf_timeout": "timeout",
    "cf_proxy": "proxy",
    "cf_ssh_jump": "ssh_jump",
    "cf_ssh_port": "ssh_port",
    "cf_ssh_key": "ssh_key",
    "cf_ssh_timeout": "ssh_timeout",
    "public_origin": "public_origin",
}


def load_connectivity_section(config_path: str | None) -> dict[str, Any]:
    """Return the ``connectivity`` mapping from *config_path*.

    A missing or unsupported file yields an empty mapping, and a file that
    cannot be parsed is left for the registry loader to report, matching the
    ``oauth`` section reader.

    Args:
        config_path: Path to a JSONC or YAML configuration file, or ``None``.

    Returns:
        A copy of the section with ``provider``, ``fallback`` and ``options``
        keys.

    Raises:
        ValueError: If the section is not a mapping, has an unknown key, or
            has a field with the wrong type.
    """
    if not config_path:
        return {}
    path = Path(config_path)
    if not path.is_file() or path.suffix.lower() not in {
        ".json",
        ".jsonc",
        ".yaml",
        ".yml",
    }:
        return {}
    try:
        from .._config_file import read_config_mapping

        data = read_config_mapping(path)
    except Exception:
        return {}
    section = data.get(CONNECTIVITY_SECTION)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(f"'{CONNECTIVITY_SECTION}' must be a mapping")
    unknown = sorted(set(section) - _SECTION_KEYS)
    if unknown:
        names = ", ".join(repr(key) for key in unknown)
        known = ", ".join(sorted(_SECTION_KEYS))
        raise ValueError(
            f"unknown key(s) in the '{CONNECTIVITY_SECTION}' section: "
            f"{names}; expected one of {known}"
        )
    provider = section.get("provider")
    if provider is not None and not isinstance(provider, str):
        raise ValueError(f"'{CONNECTIVITY_SECTION}.provider' must be a string")
    fallback = section.get("fallback", False)
    if not isinstance(fallback, bool):
        raise ValueError(f"'{CONNECTIVITY_SECTION}.fallback' must be a boolean")
    options = section.get("options", {})
    if options is None:
        options = {}
    if not isinstance(options, Mapping):
        raise ValueError(f"'{CONNECTIVITY_SECTION}.options' must be a mapping")
    return {
        "provider": provider,
        "fallback": fallback,
        "options": dict(options),
    }


def parse_reverse_listen(raw: Any) -> tuple[str, int]:
    """Parse a ``HOST:PORT`` ingress address for ``reverse_tunnel``.

    Args:
        raw: Command-line value.

    Returns:
        ``(listen_host, listen_port)``.

    Raises:
        ValueError: If the value is not ``HOST:PORT`` with a valid port.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("reverse_listen requires HOST:PORT")
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or end + 1 >= len(text) or text[end + 1] != ":":
            raise ValueError(f"invalid reverse_listen address: {raw!r}")
        host = text[1:end]
        port_text = text[end + 2 :]
    else:
        if ":" not in text:
            raise ValueError("reverse_listen requires HOST:PORT")
        host, port_text = text.rsplit(":", 1)
    host = host.strip()
    if not host or any(character.isspace() for character in host):
        raise ValueError(f"invalid reverse_listen host: {raw!r}")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError(f"invalid reverse_listen port: {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError("reverse_listen port must be between 1 and 65535")
    return host, port


def connectivity_config_from_args(
    parsed: Any,
    config_path: str | None = None,
) -> ConnectivityConfig | None:
    """Merge CLI connectivity flags over the configuration file section.

    Args:
        parsed: Parsed argparse namespace.
        config_path: Configuration file path, if any.

    Returns:
        The merged configuration, or ``None`` when exposure is disabled.

    Raises:
        ValueError: If both token and token file are configured.
    """
    section = load_connectivity_section(config_path)
    if (
        getattr(parsed, "cf_token", None) is not None
        and getattr(parsed, "cf_token_file", None) is not None
    ):
        raise ValueError(
            "connectivity options may set only one of 'token' and 'token_file'"
        )
    provider = getattr(parsed, "connectivity", None)
    if provider is None:
        provider = section.get("provider")
    provider_name = str(provider or "none").strip().lower()
    if provider_name in {"", "none"}:
        return None

    fallback = getattr(parsed, "connectivity_fallback", None)
    if fallback is None:
        fallback = bool(section.get("fallback", False))

    options = dict(section.get("options", {}))
    reverse_listen = getattr(parsed, "reverse_listen", None)
    if reverse_listen is not None:
        listen_host, listen_port = parse_reverse_listen(reverse_listen)
        options["listen_host"] = listen_host
        options["listen_port"] = listen_port
    for attr, key in _ARG_OPTION_MAP.items():
        value = getattr(parsed, attr, None)
        if value is None:
            continue
        if key == "token":
            options.pop("token_file", None)
        elif key == "token_file":
            options.pop("token", None)
        options[key] = value

    if options.get("token") not in (None, "") and options.get("token_file") not in (
        None,
        "",
    ):
        raise ValueError(
            "connectivity options may set only one of 'token' and 'token_file'"
        )
    return ConnectivityConfig(
        provider=provider_name,
        options=options,
        fallback=bool(fallback),
    )


def connectivity_public_url(
    config: ConnectivityConfig | None,
    path: str = "/mcp",
    *,
    on_status: Any = None,
) -> str | None:
    """Return the public MCP URL for a static-origin provider, if any."""
    return public_url(config, path, on_status=on_status)


__all__ = [
    "CONNECTIVITY_SECTION",
    "connectivity_config_from_args",
    "connectivity_public_url",
    "load_connectivity_section",
    "parse_reverse_listen",
]
