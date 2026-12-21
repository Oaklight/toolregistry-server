"""Contract tests between the Gateway admin extension and the core shell.

The core package owns the admin extension contract (``ADMIN_EXTENSION_API``),
the shell markup, the language-switch event and the CSS custom properties.
The gateway extension ships its own JavaScript and CSS, so a core release can
change any of those seams without touching this repository.  These tests pin
the seams the extension relies on, so a core change fails here instead of
silently leaving the Gateway pages with the old language or undefined styles.

The three contracts checked are:

* the extension manifest the server advertises at ``GET /api/extensions``;
* the shell language event (core #490 replaced the ``#langSwitcher`` select
  with a toggle that dispatches ``toolregistry:lang``);
* the CSS custom properties the extension reads from the core stylesheets.

On a core that predates the extension contract the module skips, as the
gateway admin tests already do.  The CSS check additionally skips only when
the installed core ships no stylesheet at all; a missing token in a stylesheet
that does exist is still a failure.
"""

from __future__ import annotations

import importlib.resources as resources
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("toolregistry_server.admin.extensions")

from toolregistry_server.admin import ADMIN_EXTENSION_API
from toolregistry_server.admin.extensions import prepare_extensions
from toolregistry_server.ext.gateway import (
    REQUIRES_API,
    GatewayAdminExtension,
)

#: Extension names and nav group keys share the documented core rule
#: (``toolregistry_server.admin.extensions._NAME_RE``).
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")

#: URL prefix of every extension asset, relative to the panel root.
ASSET_PREFIX = "assets/ext"

#: Stylesheet names the core shell serves.  Core ships them under ``css/`` and
#: serves them at ``assets/css/``; accept either layout.
_CORE_CSS_NAMES = ("base.css", "components.css")

#: Token declarations and ``var()`` calls, parsed instead of hard-coded so a
#: new token is covered the moment it appears in either stylesheet.
_DECLARATION_RE = re.compile(r"(?<![-\w])(--[A-Za-z0-9_-]+)\s*:")
_VAR_CALL_RE = re.compile(r"var\(")
_VAR_NAME_RE = re.compile(r"\s*(--[A-Za-z0-9_-]+)")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)

#: The shell dispatches this on ``document``; a listener on any other node
#: would miss it, so the test requires the document-level form.
_LANG_EVENT_RE = re.compile(
    r"document\.addEventListener\(\s*['\"]toolregistry:lang['\"]"
)


def _admin_resource(relative: str) -> str | None:
    """Return a shipped core admin file, or ``None`` when it is absent."""
    resource = resources.files("toolregistry_server.admin")
    for part in relative.split("/"):
        resource = resource.joinpath(part)
    return resource.read_text(encoding="utf-8") if resource.is_file() else None


def _read_core_css() -> tuple[list[str], str] | None:
    """Return the core stylesheet names and their combined text.

    ``None`` means the installed core ships no stylesheet at all, so the CSS
    token contract did not exist when that core was released.

    Returns:
        The names found and the concatenated CSS text, or ``None``.
    """
    found: list[str] = []
    chunks: list[str] = []
    for directory in ("css", "assets/css"):
        for name in _CORE_CSS_NAMES:
            relative = f"{directory}/{name}"
            text = _admin_resource(relative)
            if text is not None:
                found.append(relative)
                chunks.append(text)
    if not found:
        return None
    return found, "\n".join(chunks)


def _read_gateway_asset(name: str) -> str:
    """Return a shipped Gateway extension asset."""
    resource = resources.files("toolregistry_server.ext.gateway")
    for part in ("assets", name):
        resource = resource.joinpath(part)
    return resource.read_text(encoding="utf-8")


def _normalise_token(name: str) -> str:
    """Return a canonical ``--name`` custom-property spelling."""
    core = name.strip()
    if not core.startswith("--"):
        core = "--" + core.lstrip("-")
    return core


def _strip_comments(text: str) -> str:
    """Remove CSS comments so prose in them is not parsed as code."""
    return _COMMENT_RE.sub("", text)


def _iter_var_usages(text: str) -> Iterator[tuple[str, bool]]:
    """Yield ``(token, has_fallback)`` for every ``var()`` call in *text*.

    A fallback is a top-level comma inside the call.  Nested ``var()`` calls
    are yielded on their own pass, so a token in a fallback expression is not
    hidden by the outer call.

    Args:
        text: Stylesheet text with comments already stripped.

    Yields:
        The referenced token and whether the call supplies a fallback.
    """
    for match in _VAR_CALL_RE.finditer(text):
        depth = 1
        index = match.end()
        while index < len(text) and depth:
            char = text[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        inner = text[match.end() : index - 1]
        name_match = _VAR_NAME_RE.match(inner)
        if name_match is None:
            continue
        rest = inner[name_match.end() :]
        yield _normalise_token(name_match.group(1)), rest.lstrip().startswith(",")


def _core_nav_groups() -> set[str]:
    """Return the console group keys the core shell knows.

    The shell renders a group as ``group.<key>`` when a dictionary defines it,
    falls back to ``nav.<key>`` for the built-in vocabulary, and otherwise
    prints the key itself.  Both sources are read so a renamed built-in group
    is visible here.
    """
    groups: set[str] = set()
    shell = _admin_resource("admin.html")
    if shell is not None:
        groups.update(re.findall(r'data-nav-group=["\']([^"\']+)["\']', shell))
    i18n = _admin_resource("js/core/i18n.js")
    if i18n is not None:
        groups.update(re.findall(r"['\"](?:group|nav)\.([a-z0-9_-]+)['\"]", i18n))
    return groups


def test_extension_targets_the_core_contract() -> None:
    """The extension pins the contract version the installed core provides."""
    assert GatewayAdminExtension.requires_api == ADMIN_EXTENSION_API
    assert REQUIRES_API == ADMIN_EXTENSION_API


def test_extension_manifest_matches_the_core_shell() -> None:
    """The manifest the server advertises follows the core shell's rules."""
    extension = GatewayAdminExtension()

    # The same validation the server runs before it advertises
    # ``GET /api/extensions``.  A violation raises AdminExtensionError and
    # names the extension and the offending field.
    prepare_extensions([extension])

    assert NAME_RE.match(extension.name)
    prefix = f"{ASSET_PREFIX}/{extension.name}/"

    assert extension.entry is not None
    assert extension.entry.startswith(prefix)
    assert extension.entry.endswith(".js")
    entry_file = Path(extension.assets).joinpath(*extension.entry.split("/")[3:])
    assert entry_file.is_file(), f"entry module is missing: {entry_file}"

    for style in extension.styles:
        assert style.startswith(prefix)
        assert style.endswith(".css")
        style_file = Path(extension.assets).joinpath(*style.split("/")[3:])
        assert style_file.is_file(), f"stylesheet is missing: {style_file}"

    nav = extension.nav
    assert set(nav) <= {"group", "order"}
    assert isinstance(nav.get("order"), int)
    group = nav.get("group")
    assert isinstance(group, str) and NAME_RE.match(group)

    known = _core_nav_groups()
    if group not in known:
        # A custom group is valid: the shell prints the key itself.  It must
        # still be a distinct key, because the shell matches group names
        # exactly and a case variant would render as the raw key.
        collisions = {name for name in known if name.lower() == group.lower()}
        assert not collisions, (
            f"nav group {group!r} differs only in case from core group(s) "
            f"{sorted(collisions)}; the shell matches group keys exactly"
        )


def test_gateway_js_listens_for_the_shell_language_event() -> None:
    """The module follows the shell's ``toolregistry:lang`` event.

    Core #490 removed the ``#langSwitcher`` select from the shell and
    dispatches ``toolregistry:lang`` from its toggle instead.  A module that
    only binds the old select keeps rendering the language it started with.
    Supporting the legacy select as well is fine; the event is required.
    """
    main_js = _read_gateway_asset("main.js")

    assert _LANG_EVENT_RE.search(main_js), (
        "gateway main.js does not listen for the shell's 'toolregistry:lang' "
        "event on document; core #490 replaced the #langSwitcher select with "
        "a toggle that dispatches this event, so the panel would keep the "
        "language it started with"
    )


def test_gateway_css_uses_only_tokens_core_defines() -> None:
    """Every dependency token is defined by the extension or by core.

    Tokens declared in ``gateway.css`` itself (``--gw-*``) belong to the
    extension.  A token used only with a fallback keeps working when core
    omits it, so it is not a dependency.  A bare ``var(--token)`` has no
    fallback: it must resolve, otherwise the declaration is invalid and the
    browser drops it.
    """
    css_text = _strip_comments(_read_gateway_asset("gateway.css"))
    core_css = _read_core_css()
    if core_css is None:
        pytest.skip(
            "installed toolregistry-server ships no css/ or assets/css/; "
            "the core CSS token contract postdates this core"
        )
    assert core_css is not None  # narrowed for type checkers

    core_files, core_text = core_css
    local_tokens = {
        _normalise_token(name) for name in _DECLARATION_RE.findall(css_text)
    }
    core_tokens = {
        _normalise_token(name)
        for name in _DECLARATION_RE.findall(_strip_comments(core_text))
    }

    missing: set[str] = set()
    for token, has_fallback in _iter_var_usages(css_text):
        if token in local_tokens or token in core_tokens:
            continue
        if has_fallback:
            continue
        missing.add(token)

    assert not missing, (
        "gateway.css uses bare var() tokens the installed core does not "
        f"define in {', '.join(core_files)}: {sorted(missing)}. "
        "Add the token to core, or give the gateway declaration a fallback."
    )


def test_gateway_js_ships_the_tunnel_tab() -> None:
    """The panel exposes the read-only Tunnel page backed by /connectivity."""
    main_js = _read_gateway_asset("main.js")

    assert "'gw.tab.tunnel'" in main_js
    assert "'/connectivity'" in main_js
    assert "gw.tunnel.readOnly" in main_js
