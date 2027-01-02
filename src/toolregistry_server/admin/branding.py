"""Branding and custom head support for the admin panel.

A deployment can customise the admin panel identity without editing the
shipped UI.  The ``branding`` mapping follows the same shape as the
llm-rosetta gateway admin panel::

    branding = {
        "title": "bashtool",
        "subtitle": "Admin Console",
        "version": "0.4.0",
        "links": [
            {"label": "GitHub", "url": "https://github.com/...", "icon": "github"},
        ],
        "attribution": "Powered by ToolRegistry",
    }

The server serialises the mapping as ``window.__branding`` in the served
shell and the client applies it to the login screen, header, browser title
and About card.  ``custom_head`` injects raw HTML (styles or scripts) before
``</head>`` for deeper UI changes.

Deployments can also set the same values in a configuration file::

    admin:
      branding:
        title: bashtool
        subtitle: Admin Console
      custom_head: |
        <style>.auth-title { letter-spacing: 0; }</style>
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: Top-level configuration section holding admin panel settings.
ADMIN_SECTION = "admin"

#: Keys accepted inside the ``admin`` section.
ADMIN_SECTION_KEYS = frozenset({"branding", "custom_head"})

#: Keys accepted inside the ``branding`` mapping.
BRANDING_KEYS = frozenset({"title", "subtitle", "version", "links", "attribution"})

#: Keys accepted inside each ``links`` entry.
_LINK_KEYS = frozenset({"label", "url", "icon"})

#: Icon names the About card knows how to draw.
LINK_ICONS = frozenset({"github", "pypi", "docker", "docs"})

_JSON_SUFFIXES = frozenset({".json", ".jsonc"})
_YAML_SUFFIXES = frozenset({".yaml", ".yml"})


def _check_unknown_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], where: str
) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        names = ", ".join(repr(key) for key in unknown)
        known = ", ".join(sorted(allowed))
        raise ValueError(f"unknown key(s) in {where}: {names}; expected one of {known}")


def _normalize_text(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value or None


def _normalize_link(entry: Any, index: int) -> dict[str, str]:
    where = f"'branding.links[{index}]'"
    if not isinstance(entry, Mapping):
        raise ValueError(f"{where} must be a mapping")
    _check_unknown_keys(entry, _LINK_KEYS, where)
    label = _normalize_text(entry.get("label"), f"{where}.label")
    url = _normalize_text(entry.get("url"), f"{where}.url")
    if label is None:
        raise ValueError(f"{where}.label must be a non-empty string")
    if url is None:
        raise ValueError(f"{where}.url must be a non-empty string")
    item = {"label": label, "url": url}
    icon = entry.get("icon")
    if icon is not None:
        if not isinstance(icon, str) or icon not in LINK_ICONS:
            allowed = ", ".join(sorted(LINK_ICONS))
            raise ValueError(f"{where}.icon must be one of {allowed}")
        item["icon"] = icon
    return item


def _normalize_links(links: Any) -> list[dict[str, str]]:
    if not isinstance(links, (list, tuple)):
        raise ValueError("'branding.links' must be a list")
    return [_normalize_link(entry, index) for index, entry in enumerate(links)]


def normalize_branding(value: Any) -> dict[str, Any] | None:
    """Validate and copy a branding mapping.

    Args:
        value: The ``branding`` mapping, or ``None``.

    Returns:
        A JSON-serialisable copy containing only the supplied keys, or
        ``None`` when no key is set.

    Raises:
        ValueError: If the value is not a mapping, names an unknown key, or
            has a field with the wrong type.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"'branding' must be a mapping, got {type(value).__name__}")
    _check_unknown_keys(value, BRANDING_KEYS, "'branding'")
    result: dict[str, Any] = {}
    for key in ("title", "subtitle", "version", "attribution"):
        text = _normalize_text(value.get(key), f"'branding.{key}'")
        if text is not None:
            result[key] = text
    if value.get("links") is not None:
        links = _normalize_links(value["links"])
        if links:
            result["links"] = links
    return result or None


def render_shell(
    shell: str,
    branding: Mapping[str, Any] | None = None,
    custom_head: str | None = None,
) -> str:
    """Inject ``custom_head`` and the branding script into the admin shell.

    Args:
        shell: The HTML shell document.
        branding: Optional branding mapping (validated here).
        custom_head: Optional raw HTML inserted before ``</head>``.

    Returns:
        The shell with the injections before ``</head>``.

    Raises:
        ValueError: If *branding* is invalid or *custom_head* is not a string.
    """
    normalized = normalize_branding(branding)
    if custom_head is not None and not isinstance(custom_head, str):
        raise ValueError("'custom_head' must be a string")
    parts: list[str] = []
    if custom_head:
        parts.append(custom_head)
    if normalized:
        # Escape ``</`` so a value cannot close the script element.
        serialized = json.dumps(normalized).replace("</", r"<\/")
        parts.append(f"<script>window.__branding={serialized};</script>")
    if not parts:
        return shell
    injection = "\n".join(parts) + "\n"
    index = shell.lower().find("</head>")
    if index == -1:
        return shell + "\n" + injection
    return shell[:index] + injection + shell[index:]


def load_admin_section(config_path: str | None) -> dict[str, Any]:
    """Return the ``admin`` mapping from *config_path*, or an empty mapping.

    A missing path, an unsupported extension or a file without the section
    yields ``{}`` so deployments that configure admin settings entirely
    programmatically keep working.  A file that cannot be parsed is the
    registry loader's error to report.

    Args:
        config_path: Path to the JSONC or YAML configuration file, or
            ``None``.

    Returns:
        A mapping with the optional ``branding`` and ``custom_head`` keys.

    Raises:
        ValueError: If the section, branding or custom_head is invalid.
    """
    if not config_path:
        return {}
    path = Path(config_path)
    if not path.is_file():
        return {}
    suffix = path.suffix.lower()
    if suffix not in _JSON_SUFFIXES | _YAML_SUFFIXES:
        return {}
    try:
        from .._config_file import read_config_mapping

        data = read_config_mapping(path)
    except Exception:
        return {}
    section = data.get(ADMIN_SECTION)
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise ValueError(f"'{ADMIN_SECTION}' must be a mapping")
    _check_unknown_keys(section, ADMIN_SECTION_KEYS, f"'{ADMIN_SECTION}' section")
    result: dict[str, Any] = {}
    branding = normalize_branding(section.get("branding"))
    if branding is not None:
        result["branding"] = branding
    custom_head = section.get("custom_head")
    if custom_head is not None:
        if not isinstance(custom_head, str):
            raise ValueError(f"'{ADMIN_SECTION}.custom_head' must be a string")
        if custom_head:
            result["custom_head"] = custom_head
    return result


__all__ = [
    "ADMIN_SECTION",
    "ADMIN_SECTION_KEYS",
    "BRANDING_KEYS",
    "LINK_ICONS",
    "load_admin_section",
    "normalize_branding",
    "render_shell",
]
