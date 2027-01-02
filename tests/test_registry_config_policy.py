"""Tests for registry-level config settings and unconfigured-provider hook."""

from __future__ import annotations

import dataclasses
import textwrap
from pathlib import Path

import pytest
from toolregistry.config import PythonSource, ToolConfig, load_config

from toolregistry_server import App
from toolregistry_server.registry_builder import (
    apply_registry_config,
    registry_from_config,
    unconfigured_tool_hook,
)

_CORE_SUPPORTS_REGISTRY_SETTINGS = {
    "think_augment",
    "tool_discovery",
} <= {f.name for f in dataclasses.fields(ToolConfig)}


def _write_module(tmp_path: Path, name: str, source: str) -> None:
    (tmp_path / f"{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")


def _write_config(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "tools.yaml"
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


class TestUnconfiguredToolHook:
    def test_unconfigured_provider_is_disabled_with_env_reason(self) -> None:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.add_post_register_hook(unconfigured_tool_hook)

        class NeedsKey:
            _required_envs = ["NEEDS_KEY_API_KEY"]

            def _is_configured(self) -> bool:
                return False

            def work(self) -> str:
                """Do work."""
                return "ok"

        registry.register(NeedsKey, namespace="needs")

        assert registry.is_enabled("needs-work") is False
        assert registry.get_disable_reason("needs-work") == (
            "Missing env: NEEDS_KEY_API_KEY"
        )

    def test_unconfigured_provider_without_envs_uses_generic_reason(self) -> None:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.add_post_register_hook(unconfigured_tool_hook)

        class NeedsSetup:
            def _is_configured(self) -> bool:
                return False

            def work(self) -> str:
                """Do work."""
                return "ok"

        registry.register(NeedsSetup, namespace="setup")

        assert registry.get_disable_reason("setup-work") == "Not configured"

    def test_configured_provider_stays_enabled(self) -> None:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.add_post_register_hook(unconfigured_tool_hook)

        class Ready:
            _required_envs = ["NOT_NEEDED"]

            def _is_configured(self) -> bool:
                return True

            def work(self) -> str:
                """Do work."""
                return "ok"

        registry.register(Ready, namespace="ready")

        assert registry.is_enabled("ready-work") is True

    def test_plain_tools_are_untouched(self) -> None:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        registry.add_post_register_hook(unconfigured_tool_hook)

        def plain() -> str:
            """A plain function."""
            return "ok"

        registry.register(plain)
        assert registry.is_enabled("plain") is True

    def test_registry_from_config_installs_the_hook(
        self, tmp_path, monkeypatch
    ) -> None:
        _write_module(
            tmp_path,
            "unconfigured_tools",
            """
            class NeedsKey:
                _required_envs = ["MISSING_KEY"]

                def _is_configured(self) -> bool:
                    return False

                def work(self) -> str:
                    \"\"\"Do work.\"\"\"
                    return "ok"
            """,
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        config = ToolConfig(
            tools=(
                PythonSource(class_path="unconfigured_tools.NeedsKey", namespace="x"),
            )
        )
        registry = registry_from_config(config)
        assert registry.is_enabled("x-work") is False
        assert registry.get_disable_reason("x-work") == "Missing env: MISSING_KEY"

    def test_app_prepare_registry_installs_the_hook(
        self, tmp_path, monkeypatch
    ) -> None:
        _write_module(
            tmp_path,
            "app_unconfigured_tools",
            """
            class NeedsKey:
                _required_envs = ["APP_MISSING_KEY"]

                def _is_configured(self) -> bool:
                    return False

                def work(self) -> str:
                    \"\"\"Do work.\"\"\"
                    return "ok"
            """,
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        path = _write_config(
            tmp_path,
            """
            tools:
              - type: python
                class: app_unconfigured_tools.NeedsKey
                namespace: x
            """,
        )
        registry = App().prepare_registry(config_path=str(path))
        assert registry.is_enabled("x-work") is False
        assert registry.get_disable_reason("x-work") == "Missing env: APP_MISSING_KEY"


@pytest.mark.skipif(
    not _CORE_SUPPORTS_REGISTRY_SETTINGS,
    reason="installed toolregistry predates ToolConfig registry settings",
)
class TestRegistrySettings:
    def test_think_augment_from_config_file(self, tmp_path) -> None:
        path = _write_config(tmp_path, "think_augment: true\ntools: []\n")
        registry = registry_from_config(load_config(path))
        assert registry._think_augment is True

    def test_think_augment_default_is_off(self, tmp_path) -> None:
        path = _write_config(tmp_path, "tools: []\n")
        registry = registry_from_config(load_config(path))
        assert registry._think_augment is False

    def test_tool_discovery_true_registers_helpers(self, tmp_path) -> None:
        path = _write_config(tmp_path, "tool_discovery: true\ntools: []\n")
        registry = registry_from_config(load_config(path))
        assert "discover_tools" in registry._tools
        assert "call_deferred" in registry._tools

    def test_tool_discovery_false_pins_discovery_off(
        self, tmp_path, monkeypatch
    ) -> None:
        _write_module(
            tmp_path,
            "deferred_tools",
            """
            from toolregistry import tool_metadata

            @tool_metadata(defer=True)
            def hidden() -> str:
                \"\"\"A deferred tool.\"\"\"
                return "ok"
            """,
        )
        monkeypatch.syspath_prepend(str(tmp_path))
        path = _write_config(
            tmp_path,
            """
            tool_discovery: false
            tools:
              - type: python
                module: deferred_tools
                namespace: d
            """,
        )
        registry = registry_from_config(load_config(path))
        assert "discover_tools" not in registry._tools
        assert "call_deferred" not in registry._tools

    def test_tool_discovery_unset_keeps_core_default(self, tmp_path) -> None:
        path = _write_config(tmp_path, "tools: []\n")
        registry = registry_from_config(load_config(path))
        assert registry.tool_discovery_mode == "auto"

    def test_app_prepare_registry_applies_settings(self, tmp_path) -> None:
        path = _write_config(
            tmp_path,
            "think_augment: true\ntool_discovery: true\ntools: []\n",
        )
        registry = App().prepare_registry(config_path=str(path))
        assert registry._think_augment is True
        assert "discover_tools" in registry._tools
        assert "call_deferred" in registry._tools

    def test_apply_registry_config_installs_hook_once(self) -> None:
        from toolregistry import ToolRegistry

        registry = ToolRegistry()
        config = ToolConfig(tools=())
        apply_registry_config(registry, config)
        apply_registry_config(registry, config)
        hooks = registry._post_register_hooks
        assert hooks.count(unconfigured_tool_hook) == 1
