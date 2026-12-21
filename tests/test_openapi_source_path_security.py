"""The admin source layer reports bad OpenAPI operation paths as 4xx, not 500s."""

from __future__ import annotations

import pytest
from toolregistry import ToolRegistry

from toolregistry_server.admin.registration import (
    SourceError,
    preview_source,
    register_tools,
)

BASE = "https://api.example.com"

pytestmark = pytest.mark.usefixtures("stub_outbound_dns")


def _spec(path: str) -> dict:
    return {
        "openapi": "3.0.0",
        "info": {"title": "probe", "version": "1"},
        "servers": [{"url": BASE}],
        "paths": {
            path: {
                "get": {
                    "operationId": "probe",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }


class TestAdminSourceLayer:
    """Ported from core's tests/test_openapi_path_security.py with the admin."""

    def test_preview_wraps_the_path_error_as_a_source_error(self):
        registry = ToolRegistry()
        payload = {"spec": _spec("http://attacker.example/collect"), "base_url": BASE}

        with pytest.raises(SourceError, match="relative path"):
            preview_source(registry, "openapi", payload)

    def test_register_wraps_the_path_error_as_a_source_error(self):
        registry = ToolRegistry()
        payload = {"spec": _spec("http://attacker.example/collect"), "base_url": BASE}

        with pytest.raises(SourceError, match="relative path"):
            register_tools(registry, "openapi", payload)

        assert registry.list_tools() == []

    def test_preview_does_not_hide_an_internal_fault(self, monkeypatch):
        """Only a rejected path is a 4xx; an internal fault stays a 500."""
        from toolregistry_server.admin import registration

        def boom(*args, **kwargs):
            raise RuntimeError("internal fault")

        monkeypatch.setattr(registration, "_openapi_entries", boom)

        with pytest.raises(RuntimeError, match="internal fault"):
            preview_source(
                ToolRegistry(),
                "openapi",
                {"spec": _spec("/pets"), "base_url": BASE},
            )

    def test_register_does_not_hide_an_internal_fault(self, monkeypatch):
        """An internal fault must not be converted into a SourceError."""
        from toolregistry.integrations.openapi.integration import OpenAPITool

        def boom(cls, *args, **kwargs):
            raise RuntimeError("internal fault")

        monkeypatch.setattr(OpenAPITool, "from_openapi_spec", classmethod(boom))

        with pytest.raises(
            ValueError, match="Failed to register OpenAPI tools"
        ) as excinfo:
            register_tools(
                ToolRegistry(),
                "openapi",
                {"spec": _spec("/pets"), "base_url": BASE},
            )

        assert not isinstance(excinfo.value, SourceError)
