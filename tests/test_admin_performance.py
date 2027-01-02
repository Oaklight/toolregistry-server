"""Performance contracts for the admin panel responses.

Static assets and JSON API responses are compressed on request and cached
with strong ETags so a browser revalidates with a 304 instead of downloading
the bundle again.  The asset body cache keeps repeated requests off disk.
"""

from __future__ import annotations

import gzip
import http.client
import json
from importlib.resources import files

import pytest
from toolregistry import ToolRegistry

from toolregistry_server.admin import AdminServer
from toolregistry_server.admin.handlers import _accepts_gzip
from toolregistry_server.admin.static import read_asset, read_asset_entry

pytestmark = pytest.mark.usefixtures("stub_outbound_dns")


def _start_server(registry: ToolRegistry) -> tuple[AdminServer, int]:
    port = AdminServer.find_available_port("127.0.0.1", 18300)
    server = AdminServer(registry, port=port)
    info = server.start()
    return server, info.port


def _get(port: int, path: str, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def test_asset_sends_gzip_and_etag_then_304() -> None:
    """A large stylesheet is gzipped once, tagged, and revalidated as 304."""
    server, port = _start_server(ToolRegistry())
    try:
        path = "/assets/css/components.css"
        status, headers, body = _get(port, path, {"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers["Content-Encoding"] == "gzip"
        assert "Accept-Encoding" in headers["Vary"]
        assert headers["Cache-Control"] == "no-cache"
        expected = read_asset("css/components.css")
        assert expected is not None
        assert gzip.decompress(body).decode("utf-8") == expected[0]
        etag = headers["ETag"]

        status, headers, body = _get(
            port, path, {"Accept-Encoding": "gzip", "If-None-Match": etag}
        )
        assert status == 304
        assert body == b""
        assert headers["ETag"] == etag
    finally:
        server.stop()


def test_asset_without_accept_encoding_is_identity() -> None:
    """Clients without gzip support still get the plain body."""
    server, port = _start_server(ToolRegistry())
    try:
        status, headers, body = _get(port, "/assets/js/core/theme.js")
        assert status == 200
        assert "Content-Encoding" not in headers
        expected = read_asset("js/core/theme.js")
        assert expected is not None
        assert body.decode("utf-8") == expected[0]
    finally:
        server.stop()


def test_asset_etag_is_cached_by_path_and_stable() -> None:
    """The asset cache returns the same ETag across reads of one file."""
    first = read_asset_entry("css/base.css")
    second = read_asset_entry("css/base.css")
    assert first is not None and second is not None
    assert first[2] == second[2]
    assert first[0] == second[0]


def test_root_shell_supports_gzip_and_etag() -> None:
    """The UI shell is compressed and revalidates with its ETag."""
    server, port = _start_server(ToolRegistry())
    try:
        status, headers, body = _get(port, "/", {"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers["Content-Encoding"] == "gzip"
        shell = gzip.decompress(body).decode("utf-8")
        assert "assets/js/core/init.js" in shell
        etag = headers["ETag"]
        status, _, body = _get(port, "/", {"If-None-Match": etag})
        assert status == 304
        assert body == b""
    finally:
        server.stop()


def test_large_json_response_is_gzipped() -> None:
    """/api/tools compresses above the size threshold."""
    registry = ToolRegistry()

    for index in range(25):

        def big_tool(query: str = "x", _index: int = index) -> str:
            """A tool that pushes the JSON list over the gzip threshold."""
            return query

        big_tool.__name__ = f"big_tool_{index}"
        registry.register(big_tool, namespace="perf")
    server, port = _start_server(registry)
    try:
        status, headers, body = _get(port, "/api/tools", {"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers["Content-Encoding"] == "gzip"
        data = json.loads(gzip.decompress(body))
        assert len(data["tools"]) == 25
        assert "Accept-Encoding" in headers.get("Vary", "")
    finally:
        server.stop()


def test_small_json_response_stays_identity() -> None:
    """Small JSON bodies are not compressed."""
    server, port = _start_server(ToolRegistry())
    try:
        status, headers, body = _get(port, "/api/info", {"Accept-Encoding": "gzip"})
        assert status == 200
        assert "Content-Encoding" not in headers
        assert "toolregistry" in json.loads(body)
    finally:
        server.stop()


def test_accepts_gzip_honours_quality_values() -> None:
    """q=0 refuses gzip and q>0 accepts it."""

    class _Req:
        def __init__(self, value: str) -> None:
            self.headers = {"accept-encoding": value}

    assert _accepts_gzip(_Req("gzip, deflate, br"))  # type: ignore[arg-type]
    assert _accepts_gzip(_Req("br;q=1.0, gzip;q=0.5"))  # type: ignore[arg-type]
    assert not _accepts_gzip(_Req("gzip;q=0"))  # type: ignore[arg-type]
    assert not _accepts_gzip(_Req("identity"))  # type: ignore[arg-type]
    assert not _accepts_gzip(_Req(""))  # type: ignore[arg-type]


def test_static_asset_files_are_packaged() -> None:
    """The cached asset paths exist in the installed package."""
    admin = files("toolregistry_server.admin")
    assert admin.joinpath("css/base.css").is_file()
