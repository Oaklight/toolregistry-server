"""Tests for admin panel branding and custom head support."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable, ServerIdentity
from toolregistry_server.admin import AdminServer
from toolregistry_server.admin.branding import (
    load_admin_section,
    normalize_branding,
    render_shell,
)
from toolregistry_server.gateway import GatewayAdapter


class TestNormalizeBranding:
    def test_none_and_empty(self) -> None:
        assert normalize_branding(None) is None
        assert normalize_branding({}) is None

    def test_full_mapping(self) -> None:
        value = {
            "title": "bashtool",
            "subtitle": "Admin Console",
            "version": "0.4.0",
            "attribution": "Powered by ToolRegistry",
            "links": [
                {"label": "GitHub", "url": "https://example.com", "icon": "github"},
                {"label": "Docs", "url": "https://docs.example.com"},
            ],
        }
        assert normalize_branding(value) == value

    @pytest.mark.parametrize(
        "value",
        [
            "not-a-mapping",
            {"unknown": "x"},
            {"title": 3},
            {"links": "not-a-list"},
            {"links": [{"label": "x"}]},
            {"links": [{"label": "x", "url": "u", "icon": "nope"}]},
            {"links": [{"label": "", "url": "u"}]},
            {"links": [{"label": "x", "url": "u", "extra": 1}]},
        ],
    )
    def test_invalid_values_raise(self, value) -> None:
        with pytest.raises(ValueError):
            normalize_branding(value)


class TestRenderShell:
    def test_no_branding_returns_shell_unchanged(self) -> None:
        shell = "<html><head></head><body></body></html>"
        assert render_shell(shell) == shell

    def test_injects_branding_and_custom_head_before_head_end(self) -> None:
        shell = "<html><head><title>x</title></head><body></body></html>"
        rendered = render_shell(
            shell,
            branding={"title": "bashtool", "subtitle": "Console"},
            custom_head="<style>.x{}</style>",
        )
        head_end = rendered.index("</head>")
        assert "<style>.x{}</style>" in rendered[:head_end]
        assert "<script>window.__branding=" in rendered[:head_end]
        payload = rendered.split("window.__branding=", 1)[1].split(";</script>", 1)[0]
        assert json.loads(payload) == {"title": "bashtool", "subtitle": "Console"}

    def test_escapes_script_breakout(self) -> None:
        shell = "<html><head></head><body></body></html>"
        rendered = render_shell(shell, branding={"title": "</script><script>alert(1)"})
        assert "</script><script>alert(1)" not in rendered
        assert r"<\/script>" in rendered


class TestLoadAdminSection:
    def test_reads_yaml_section(self, tmp_path: Path) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(
            "tools: []\n"
            "admin:\n"
            "  branding:\n"
            "    title: bashtool\n"
            "    subtitle: Console\n"
            '  custom_head: \'<meta name="x" content="y">\'\n'
        )
        section = load_admin_section(str(path))
        assert section == {
            "branding": {"title": "bashtool", "subtitle": "Console"},
            "custom_head": '<meta name="x" content="y">',
        }

    def test_reads_jsonc_section_and_rejects_unknown_keys(self, tmp_path: Path) -> None:
        good = tmp_path / "good.jsonc"
        good.write_text('{"tools": [], "admin": {"branding": {"title": "x"}}}')
        assert load_admin_section(str(good)) == {"branding": {"title": "x"}}

        bad = tmp_path / "bad.jsonc"
        bad.write_text('{"tools": [], "admin": {"branding": {"nope": "x"}}}')
        with pytest.raises(ValueError, match="unknown key"):
            load_admin_section(str(bad))

    def test_missing_file_or_section_is_empty(self, tmp_path: Path) -> None:
        assert load_admin_section(None) == {}
        assert load_admin_section(str(tmp_path / "missing.yaml")) == {}
        path = tmp_path / "plain.yaml"
        path.write_text("tools: []\n")
        assert load_admin_section(str(path)) == {}


class TestAdminServerBranding:
    def test_serves_branding_and_custom_head(self) -> None:
        server = AdminServer(
            ToolRegistry(),
            port=0,
            serve_ui=True,
            branding={"title": "bashtool", "subtitle": "Console"},
            custom_head='<meta name="brand-test" content="1">',
        )
        info = server.start()
        try:
            with urllib.request.urlopen(f"{info.url}/", timeout=5) as response:
                body = response.read().decode()
            assert '<meta name="brand-test" content="1">' in body
            assert (
                'window.__branding={"title": "bashtool", "subtitle": "Console"}' in body
            )
        finally:
            server.stop()

    def test_invalid_branding_refused_at_init(self) -> None:
        with pytest.raises(ValueError):
            AdminServer(ToolRegistry(), branding={"title": 1})
        with pytest.raises(ValueError):
            AdminServer(ToolRegistry(), custom_head=1)  # type: ignore[arg-type]


class TestGatewayAdminBranding:
    def _gateway(self, **kwargs) -> GatewayAdapter:
        registry = ToolRegistry()
        return GatewayAdapter(
            RouteTable(registry),
            tokens=["serving-token"],
            admin_token="admin-token",
            **kwargs,
        )

    def test_identity_name_is_default_admin_title(self) -> None:
        gateway = self._gateway(identity=ServerIdentity(name="bashtool"))
        panel = gateway._admin_host._build_server()
        assert panel.branding == {"title": "bashtool"}

    def test_explicit_branding_overrides_identity_title(self) -> None:
        gateway = self._gateway(
            identity=ServerIdentity(name="bashtool"),
            admin_branding={"title": "Custom Shell", "subtitle": "Ops"},
        )
        panel = gateway._admin_host._build_server()
        assert panel.branding == {"title": "Custom Shell", "subtitle": "Ops"}

    def test_config_section_supplies_branding_and_custom_head(
        self, tmp_path: Path
    ) -> None:
        config = tmp_path / "tools.yaml"
        config.write_text(
            "tools: []\n"
            "admin:\n"
            "  branding:\n"
            "    title: From Config\n"
            "    attribution: Powered by ToolRegistry\n"
            '  custom_head: \'<meta name="cfg" content="1">\'\n'
        )
        registry = ToolRegistry()
        gateway = GatewayAdapter.create(
            RouteTable(registry),
            identity=ServerIdentity(name="bashtool"),
            config_path=str(config),
            tokens=["serving-token"],
            admin_enabled=True,
            admin_token="admin-token",
        )
        panel = gateway._admin_host._build_server()
        assert panel.branding == {
            "title": "From Config",
            "attribution": "Powered by ToolRegistry",
        }
        assert panel.custom_head == '<meta name="cfg" content="1">'
