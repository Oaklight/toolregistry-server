"""Native replacements for removed ASGI assembly checks."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.adapters.openapi.server_app import create_httpserver_app


def _serve(app):
    thread = threading.Thread(
        target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
    )
    thread.start()
    for _ in range(200):
        if getattr(app, "port", None):
            return f"http://127.0.0.1:{app.port}"
        time.sleep(0.01)
    raise RuntimeError("native app did not start")


def _get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_openapi_document_tracks_disable_and_enable():
    registry = ToolRegistry()

    @registry.register
    def greet(name: str) -> str:
        """Greet someone."""
        return f"Hello, {name}!"

    table = RouteTable(registry)
    app = create_httpserver_app(table)
    url = _serve(app)
    try:
        status, document = _get(url + "/openapi.json")
        assert status == 200
        assert "/tools/default/greet" in document["paths"]

        table.disable("greet")
        _, disabled = _get(url + "/openapi.json")
        assert "/tools/default/greet" not in disabled["paths"]

        table.enable("greet")
        _, enabled = _get(url + "/openapi.json")
        assert "/tools/default/greet" in enabled["paths"]
    finally:
        app.shutdown()
