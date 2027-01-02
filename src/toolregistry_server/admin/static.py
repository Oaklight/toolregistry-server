"""Static assets for the admin panel.

The UI is a shell (``admin.html``) plus the stylesheets under ``css/`` and the
scripts under ``js/``, all shipped as package data and served from the
``assets/`` URL prefix.  They are read from the package rather than embedded so
there is one source of truth: an earlier embedded copy drifted from
``admin.html``, and fixes (for example the runtime warnings UI) never reached
the panel the server actually served.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path, PurePosixPath

_ADMIN_PACKAGE = files("toolregistry_server.admin")

#: The shell document served at ``/``.
ADMIN_HTML: str = _ADMIN_PACKAGE.joinpath("admin.html").read_text(encoding="utf-8")


def read_shell() -> str:
    """Return the shell document as it is on disk right now.

    The panel is edited live during development; reading per request keeps a
    running server in step with the file, the same way the css/ and js/ assets
    are served.  ``ADMIN_HTML`` remains the import-time snapshot for callers
    that only need the text.
    """
    return _ADMIN_PACKAGE.joinpath("admin.html").read_text(encoding="utf-8")


#: Directories a request may read from.  Anything else is not an asset.
_ASSET_DIRS = ("css", "js")

#: Cached asset bodies keyed by filesystem path.  Each entry stores
#: ``(mtime_ns, size, body, etag)`` so a changed file is re-read on the next
#: request while unchanged assets skip disk and hashing work.
_ASSET_CACHE: dict[str, tuple[int, int, bytes, str]] = {}

#: Bound on cached asset entries, so mounted extensions cannot grow it
#: without limit.
_ASSET_CACHE_LIMIT = 256


def _etag_for(data: bytes) -> str:
    """Return a strong ETag for an asset body."""
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


def _cache_store(key: str, mtime_ns: int, size: int, data: bytes) -> str:
    """Store a loaded body in the asset cache and return its ETag."""
    etag = _etag_for(data)
    if len(_ASSET_CACHE) >= _ASSET_CACHE_LIMIT:
        _ASSET_CACHE.clear()
    _ASSET_CACHE[key] = (mtime_ns, size, data, etag)
    return etag


def _cached_traversable(resource: Traversable) -> tuple[bytes, str] | None:
    """Read a package resource as bytes with an mtime/size-keyed cache."""
    key = str(resource)
    try:
        path = Path(key)
        stat = path.stat()
        cached = _ASSET_CACHE.get(key)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2], cached[3]
        data = path.read_bytes()
    except OSError:
        # A zipped package has no filesystem path to stat; read it directly.
        try:
            data = resource.read_bytes()
        except (OSError, AttributeError):
            return None
        return data, _etag_for(data)
    return data, _cache_store(key, stat.st_mtime_ns, stat.st_size, data)


def _cached_path(path: Path) -> tuple[bytes, str] | None:
    """Read a filesystem asset with an mtime/size-keyed cache."""
    key = str(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    cached = _ASSET_CACHE.get(key)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2], cached[3]
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data, _cache_store(key, stat.st_mtime_ns, stat.st_size, data)


#: Suffix → media type.  The whitelist doubles as the traversal guard: a name
#: with any other suffix is rejected before the filesystem is consulted.
_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}


def content_type_for(suffix: str) -> str | None:
    """Return the media type served for *suffix*, or ``None``.

    Args:
        suffix: A file suffix including the leading dot, such as ``.js``.

    Returns:
        The media type when the suffix is on the asset whitelist.
    """
    return _CONTENT_TYPES.get(suffix)


def read_asset_entry(
    relative: str,
    extension_assets: Mapping[str, Path] | None = None,
) -> tuple[bytes, str, str] | None:
    """Read an asset with its ETag.

    Args:
        relative: Path such as ``css/base.css`` or ``js/core/theme.js``.
        extension_assets: Extension name → resolved asset directory.

    Returns:
        ``(body, content_type, etag)`` or ``None`` when the asset is absent or
        the path is outside the allowed directories.  The body is cached by
        file mtime and size; the returned ETag is a strong validator over the
        bytes.
    """
    if not relative or "\\" in relative or relative.startswith("/"):
        return None
    path = PurePosixPath(relative)
    if path.is_absolute() or any(part in ("..", ".") for part in path.parts):
        return None

    if path.parts[:1] == ("ext",):
        return _read_extension_asset_entry(path, extension_assets or {})

    if len(path.parts) < 2 or path.parts[0] not in _ASSET_DIRS:
        return None
    content_type = content_type_for(path.suffix)
    if content_type is None:
        return None

    resource = _ADMIN_PACKAGE.joinpath(*path.parts)
    if not resource.is_file():
        return None
    loaded = _cached_traversable(resource)
    if loaded is None:
        return None
    body, etag = loaded
    return body, content_type, etag


def read_asset(
    relative: str,
    extension_assets: Mapping[str, Path] | None = None,
) -> tuple[str, str] | None:
    """Read an asset by its ``assets/``-relative path.

    Library assets live under ``css/`` and ``js/`` inside the package.
    Extension assets live under ``ext/<name>/`` in the directory the extension
    declared; *extension_assets* maps a name to that directory.

    Args:
        relative: Path such as ``css/base.css``, ``js/core/theme.js`` or
            ``ext/clock/main.js``.
        extension_assets: Extension name → resolved asset directory.  Names
            absent from the mapping are refused.

    Returns:
        ``(text, content_type)`` when *relative* names a file that ships with
        the package or belongs to a mounted extension, otherwise ``None``.
        Requests that try to leave the asset directories (``..``, absolute
        paths, backslashes) return ``None`` rather than raising.
    """
    entry = read_asset_entry(relative, extension_assets)
    if entry is None:
        return None
    body, content_type, _etag = entry
    return body.decode("utf-8"), content_type


def _read_extension_asset_entry(
    path: PurePosixPath,
    extension_assets: Mapping[str, Path],
) -> tuple[bytes, str, str] | None:
    """Read an extension asset with its ETag."""
    if len(path.parts) < 3:
        return None
    root = extension_assets.get(path.parts[1])
    if root is None:
        return None
    content_type = content_type_for(path.suffix)
    if content_type is None:
        return None

    resolved_root = Path(root).resolve()
    candidate = resolved_root.joinpath(*path.parts[2:]).resolve()
    if not candidate.is_relative_to(resolved_root):
        return None
    loaded = _cached_path(candidate)
    if loaded is None:
        return None
    body, etag = loaded
    return body, content_type, etag


def _read_extension_asset(
    path: PurePosixPath,
    extension_assets: Mapping[str, Path],
) -> tuple[str, str] | None:
    """Read ``ext/<name>/...`` from the extension's asset directory.

    Args:
        path: The parsed asset path; its first part is ``ext``.
        extension_assets: Extension name → resolved asset directory.

    Returns:
        ``(text, content_type)`` for a file inside the extension directory,
        otherwise ``None``.  The resolved candidate must stay inside the
        directory, so a symlink cannot escape it.
    """
    entry = _read_extension_asset_entry(path, extension_assets)
    if entry is None:
        return None
    body, content_type, _etag = entry
    return body.decode("utf-8"), content_type
