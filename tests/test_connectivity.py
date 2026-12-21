"""Tests for outbound connectivity exposures (tunnel providers)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.connectivity import (
    ConnectivityConfig,
    ConnectivityConflictError,
    ConnectivityError,
    ConnectivityProvider,
    Exposure,
    TunnelLease,
    available_providers,
    cloudflare,
    connectivity_config_from_args,
    connectivity_public_url,
    create_provider,
    lease,
    load_connectivity_section,
    parse_reverse_listen,
    register_provider,
    start_provider,
    unregister_provider,
)
from toolregistry_server.connectivity.settings import (
    connectivity_config_from_args as config_from_args,
)
from toolregistry_server.gateway import GatewayAdapter


@pytest.fixture(autouse=True)
def _never_signal_real_process_groups(monkeypatch):
    """FakeProcess pids can collide with live CI processes; never kill them."""

    def _missing_group(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(cloudflare.os, "getpgid", _missing_group)
    monkeypatch.setattr(cloudflare.os, "killpg", lambda pid, sig: None)


class _Stream:
    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    def __iter__(self):
        return iter(self._lines)


class FakeProcess:
    """A minimal Popen stand-in for cloudflared tests."""

    def __init__(
        self,
        lines: list[str] | None = None,
        *,
        exit_code: int | None = None,
        pid: int = 4242,
        stderr_lines: list[str] | None = None,
    ) -> None:
        self.stdout = _Stream(lines or [])
        self.stderr = _Stream(stderr_lines or [])
        self._exit_code = exit_code
        self.pid = pid
        self.terminated = False
        self.killed = False
        self.wait_calls: list[float | None] = []

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        self._exit_code = -15

    def kill(self) -> None:
        self.killed = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int | None:
        self.wait_calls.append(timeout)
        return self._exit_code


def _binary(tmp_path: Path) -> str:
    path = tmp_path / "cloudflared"
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return str(path)


def _token(tunnel_id: str = "tunnel-123") -> str:
    return base64.b64encode(json.dumps({"t": tunnel_id}).encode()).decode()


def _route_table() -> RouteTable:
    registry = ToolRegistry()

    def ping() -> str:
        """Return pong."""
        return "pong"

    registry.register(ping)
    return RouteTable(registry)


def _ns(**overrides: Any) -> argparse.Namespace:
    values = {
        "connectivity": None,
        "connectivity_fallback": None,
        "cf_token": None,
        "cf_token_file": None,
        "cf_hostname": None,
        "cloudflared_bin": None,
        "cf_timeout": None,
        "cf_proxy": None,
        "cf_ssh_jump": None,
        "cf_ssh_port": None,
        "cf_ssh_key": None,
        "cf_ssh_timeout": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class TestProviderRegistry:
    """The registry is the extension point for future providers."""

    def test_builtin_providers_are_registered(self):
        providers = available_providers()
        assert "none" in providers
        assert "cloudflare_quick" in providers
        assert "cloudflare_auth" in providers

    def test_create_provider_returns_none_when_disabled(self):
        assert create_provider(None) is None
        assert create_provider(ConnectivityConfig(provider="none")) is None

    def test_unknown_provider_lists_supported(self):
        with pytest.raises(ValueError, match="supported"):
            create_provider(ConnectivityConfig(provider="does-not-exist"))

    def test_custom_provider_can_register_and_start(self, tmp_path):
        class DummyProvider(ConnectivityProvider):
            name = "dummy_test"

            def validate(self) -> None:
                self.check_options(frozenset({"origin"}))

            def start(self, *, host: str, port: int) -> Exposure:
                self.status(f"exposing {host}:{port}")
                return Exposure(self.name, str(self.options["origin"]), lambda: None)

        register_provider(DummyProvider)
        try:
            seen: list[str] = []
            provider = create_provider(
                ConnectivityConfig("dummy_test", {"origin": "https://dummy.test"}),
                on_status=seen.append,
            )
            assert provider is not None
            exposure = start_provider(
                provider,
                config=ConnectivityConfig(
                    "dummy_test", {"origin": "https://dummy.test"}
                ),
                host="127.0.0.1",
                port=8000,
            )
            assert exposure.origin == "https://dummy.test"
            assert seen == ["exposing 127.0.0.1:8000"]
        finally:
            unregister_provider("dummy_test")
            assert "dummy_test" not in available_providers()

    def test_provider_rejects_unknown_options(self):
        with pytest.raises(ValueError, match="unknown option"):
            create_provider(ConnectivityConfig("cloudflare_quick", {"bogus": True}))


class TestConnectivitySettings:
    """Configuration file and CLI merge."""

    def test_module_reexports_settings_helpers(self):
        assert config_from_args is connectivity_config_from_args

    def test_missing_config_file_yields_no_section(self, tmp_path):
        assert load_connectivity_section(str(tmp_path / "missing.yaml")) == {}
        assert load_connectivity_section(None) == {}

    def test_section_is_loaded_from_jsonc(self, tmp_path):
        config = tmp_path / "tools.jsonc"
        config.write_text(
            '// comment\n{"connectivity": {"provider": "cloudflare_auth",'
            ' "fallback": true, "options": {"hostname": "tools.example.com"}}}',
            encoding="utf-8",
        )
        section = load_connectivity_section(str(config))
        assert section == {
            "provider": "cloudflare_auth",
            "fallback": True,
            "options": {"hostname": "tools.example.com"},
        }

    @pytest.mark.parametrize(
        ("content", "match"),
        [
            ('{"connectivity": []}', "must be a mapping"),
            ('{"connectivity": {"pardner": "x"}}', "unknown key"),
            ('{"connectivity": {"provider": 3}}', "must be a string"),
            ('{"connectivity": {"fallback": "yes"}}', "must be a boolean"),
            ('{"connectivity": {"options": []}}', "must be a mapping"),
        ],
    )
    def test_invalid_section_is_rejected(self, tmp_path, content, match):
        config = tmp_path / "tools.json"
        config.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            load_connectivity_section(str(config))

    def test_cli_overrides_config_file(self, tmp_path):
        config = tmp_path / "tools.json"
        config.write_text(
            json.dumps(
                {
                    "connectivity": {
                        "provider": "cloudflare_auth",
                        "fallback": False,
                        "options": {
                            "token_file": "/from/file",
                            "hostname": "old.example.com",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        parsed = _ns(
            cf_token="cli-token",
            cf_hostname="new.example.com",
            cf_timeout=12.5,
            cloudflared_bin="/usr/bin/cloudflared",
            connectivity_fallback=True,
        )
        built = connectivity_config_from_args(parsed, str(config))
        assert built == ConnectivityConfig(
            provider="cloudflare_auth",
            options={
                "token": "cli-token",
                "hostname": "new.example.com",
                "timeout": 12.5,
                "binary": "/usr/bin/cloudflared",
            },
            fallback=True,
        )

    def test_explicit_none_overrides_config_file(self, tmp_path):
        config = tmp_path / "tools.json"
        config.write_text(
            json.dumps({"connectivity": {"provider": "cloudflare_quick"}}),
            encoding="utf-8",
        )
        assert (
            connectivity_config_from_args(_ns(connectivity="none"), str(config)) is None
        )

    def test_both_token_and_token_file_are_rejected(self):
        with pytest.raises(ValueError, match="only one"):
            connectivity_config_from_args(_ns(cf_token="a", cf_token_file="b"))

    def test_static_public_url_uses_provider_origin(self, tmp_path):
        config = ConnectivityConfig(
            "cloudflare_auth",
            {
                "binary": _binary(tmp_path),
                "token": _token(),
                "hostname": "tools.example.com",
            },
        )
        assert connectivity_public_url(config) == "https://tools.example.com/mcp"
        assert (
            connectivity_public_url(config, "/sse") == "https://tools.example.com/sse"
        )

    def test_quick_has_no_static_public_url(self, tmp_path):
        config = ConnectivityConfig(
            "cloudflare_quick",
            {"binary": _binary(tmp_path)},
        )
        assert connectivity_public_url(config) is None


class TestCloudflareQuick:
    """cloudflare_quick spawns cloudflared tunnel --url."""

    def _config(self, tmp_path, **extra):
        options = {"binary": _binary(tmp_path), "timeout": 1.0}
        options.update(extra)
        return ConnectivityConfig("cloudflare_quick", options)

    def test_start_parses_origin_and_builds_command(self, tmp_path, monkeypatch):
        commands: list[list[str]] = []

        def fake_spawn(argv):
            commands.append(argv)
            return FakeProcess(
                ["INF starting", "https://abc-def.trycloudflare.com"],
                exit_code=None,
            )

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(self._config(tmp_path))
        exposure = provider.start(host="0.0.0.0", port=8123)

        assert exposure.provider == "cloudflare_quick"
        assert exposure.origin == "https://abc-def.trycloudflare.com"
        assert exposure.as_dict() == {
            "provider": "cloudflare_quick",
            "origin": "https://abc-def.trycloudflare.com",
        }
        assert commands == [
            [
                _binary(tmp_path),
                "tunnel",
                "--url",
                "http://127.0.0.1:8123",
                "--protocol",
                "auto",
                "--no-autoupdate",
            ]
        ]

    def test_stop_terminates_process_once(self, tmp_path, monkeypatch):
        process = FakeProcess(["https://q.trycloudflare.com"], exit_code=None)
        monkeypatch.setattr(cloudflare, "_spawn_process", lambda argv: process)
        provider = create_provider(self._config(tmp_path))
        exposure = provider.start(host="127.0.0.1", port=9000)
        exposure.stop()
        exposure.stop()
        assert process.terminated is True

    def test_protocol_fallbacks_to_http2(self, tmp_path, monkeypatch):
        protocols: list[str] = []

        def fake_spawn(argv):
            protocol = argv[argv.index("--protocol") + 1]
            protocols.append(protocol)
            if protocol == "auto":
                return FakeProcess(["auto failed"], exit_code=1)
            return FakeProcess(["https://ok.trycloudflare.com"], exit_code=None)

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(self._config(tmp_path))
        exposure = provider.start(host="127.0.0.1", port=9000)
        assert exposure.origin == "https://ok.trycloudflare.com"
        assert protocols == ["auto", "http2"]

    def test_rate_limit_does_not_retry(self, tmp_path, monkeypatch):
        calls: list[list[str]] = []

        def fake_spawn(argv):
            calls.append(argv)
            return FakeProcess(["HTTP 429 rate limit"], exit_code=1)

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(self._config(tmp_path))
        with pytest.raises(ConnectivityError, match="exited"):
            provider.start(host="127.0.0.1", port=9000)
        assert len(calls) == 1

    def test_timeout_reports_error_and_terminates(self, tmp_path, monkeypatch):
        processes: list[FakeProcess] = []

        def fake_spawn(argv):
            process = FakeProcess([], exit_code=None)
            processes.append(process)
            return process

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(self._config(tmp_path, timeout=0.05))
        with pytest.raises(ConnectivityError, match="timed out"):
            provider.start(host="127.0.0.1", port=9000)
        assert len(processes) == 2
        assert all(process.terminated for process in processes)

    def test_ipv6_target_is_bracketed_in_url(self, tmp_path, monkeypatch):
        commands: list[list[str]] = []

        def fake_spawn(argv):
            commands.append(argv)
            return FakeProcess(["https://v6.trycloudflare.com"], exit_code=None)

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(self._config(tmp_path))
        exposure = provider.start(host="::1", port=8123)
        url = commands[0][commands[0].index("--url") + 1]
        assert url == "http://[::1]:8123"
        exposure.stop()

    def test_pump_stream_discards_output_after_stop(self):
        lines: queue.Queue = queue.Queue()
        stop = threading.Event()
        stop.set()
        cloudflare._pump_stream(iter(["a\n", "b\n"]), lines, stop)
        assert lines.get_nowait() is None
        assert lines.empty()

    def test_spawn_failure_is_wrapped(self, tmp_path, monkeypatch):
        def failing_spawn(argv):
            raise OSError("exec format error")

        monkeypatch.setattr(cloudflare, "_spawn_process", failing_spawn)
        provider = create_provider(self._config(tmp_path))
        with pytest.raises(ConnectivityError, match="could not start cloudflared"):
            provider.start(host="127.0.0.1", port=9000)


class TestCloudflareJump:
    """Cloudflare through an existing proxy or an SSH SOCKS jump host."""

    def _config(self, tmp_path, **extra):
        options = {"binary": _binary(tmp_path), "timeout": 1.0}
        options.update(extra)
        return ConnectivityConfig("cloudflare_quick", options)

    def test_proxy_option_routes_through_edge_relay(self, tmp_path, monkeypatch):
        seen: dict[str, Any] = {}
        provisioned: dict[str, Any] = {}

        def fake_spawn(argv, *, env=None):
            seen["argv"] = argv
            seen["env"] = env
            return FakeProcess(["Registered tunnel connection"], exit_code=None)

        def fake_provision(transport, timeout):
            provisioned["transport"] = transport
            provisioned["timeout"] = timeout
            return "provisioned-token", "https://proxy.trycloudflare.com"

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        monkeypatch.setattr(cloudflare, "provision_quick_tunnel", fake_provision)
        provider = create_provider(
            self._config(tmp_path, proxy="socks5h://127.0.0.1:1080")
        )
        exposure = provider.start(host="127.0.0.1", port=9000)

        assert exposure.origin == "https://proxy.trycloudflare.com"
        assert provisioned["transport"].active is True
        assert provisioned["timeout"] == 1.0
        argv = seen["argv"]
        assert argv[argv.index("--protocol") + 1] == "http2"
        assert argv.count("--edge") == 4
        assert "--no-prechecks" in argv
        assert argv[argv.index("run") + 1 :] == ["--url", "http://127.0.0.1:9000"]
        env = seen["env"]
        assert env is not None
        assert env["TUNNEL_TOKEN"] == "provisioned-token"
        assert "HTTPS_PROXY" not in env
        edge_ports = [
            int(argv[index + 1].rsplit(":", 1)[1])
            for index, item in enumerate(argv)
            if item == "--edge"
        ]
        exposure.stop()
        assert seen["argv"] is argv
        for port in edge_ports:
            with pytest.raises(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()

    def test_direct_quick_construction_with_proxy(self, tmp_path, monkeypatch):
        seen: dict[str, Any] = {}

        def fake_spawn(argv, *, env=None):
            seen["argv"] = argv
            seen["env"] = env
            return FakeProcess(["Registered tunnel connection"], exit_code=None)

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        monkeypatch.setattr(
            cloudflare,
            "provision_quick_tunnel",
            lambda transport, timeout: (
                "direct-token",
                "https://direct.trycloudflare.com",
            ),
        )
        provider = cloudflare.CloudflareQuickProvider(
            {"binary": _binary(tmp_path), "proxy": "http://127.0.0.1:3128"}
        )
        exposure = provider.start(host="127.0.0.1", port=9000)
        assert exposure.origin == "https://direct.trycloudflare.com"
        assert seen["env"]["TUNNEL_TOKEN"] == "direct-token"
        argv = seen["argv"]
        assert argv[argv.index("--protocol") + 1] == "http2"
        assert "--edge" in argv
        exposure.stop()

    def test_socks_scheme_is_normalised(self):
        assert (
            cloudflare._normalise_proxy_url("socks://127.0.0.1:1080")
            == "socks5h://127.0.0.1:1080"
        )

    def test_ssh_jump_spawns_ssh_socks_and_cloudflared(self, tmp_path, monkeypatch):
        key = tmp_path / "id_ed25519"
        key.write_text("key", encoding="utf-8")
        ssh_calls: list[list[str]] = []
        cloud_calls: list[tuple[list[str], dict[str, str] | None]] = []
        ssh_process = FakeProcess([], exit_code=None, pid=1111)
        cloud_process = FakeProcess(
            ["Registered tunnel connection"], exit_code=None, pid=2222
        )

        def fake_spawn(argv, *, env=None):
            if argv[0] == "/usr/bin/ssh":
                ssh_calls.append(argv)
                return ssh_process
            cloud_calls.append((argv, env))
            return cloud_process

        waited: dict[str, Any] = {}

        def fake_wait_socks(process, port, timeout, provider_name):
            waited.update(
                process=process,
                port=port,
                timeout=timeout,
                provider_name=provider_name,
            )

        monkeypatch.setattr(cloudflare, "resolve_ssh", lambda: "/usr/bin/ssh")
        monkeypatch.setattr(cloudflare, "_wait_for_socks", fake_wait_socks)
        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        monkeypatch.setattr(
            cloudflare,
            "provision_quick_tunnel",
            lambda transport, timeout: (
                "jump-token",
                "https://jump.trycloudflare.com",
            ),
        )
        provider = create_provider(
            self._config(
                tmp_path,
                ssh_jump="user@jump.example.com",
                ssh_port=2222,
                ssh_key=str(key),
                ssh_timeout=5.0,
            )
        )
        exposure = provider.start(host="127.0.0.1", port=9000)

        assert exposure.origin == "https://jump.trycloudflare.com"
        assert len(ssh_calls) == 1
        socks_port = waited["port"]
        assert ssh_calls[0] == [
            "/usr/bin/ssh",
            "-N",
            "-T",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ConnectTimeout=10",
            "-p",
            "2222",
            "-D",
            f"127.0.0.1:{socks_port}",
            "-i",
            str(key),
            "user@jump.example.com",
        ]
        assert waited["process"] is ssh_process
        assert waited["timeout"] == 5.0
        assert waited["provider_name"] == "cloudflare_quick"
        argv, env = cloud_calls[0]
        assert argv[argv.index("--protocol") + 1] == "http2"
        assert argv.count("--edge") == 4
        assert argv[argv.index("run") + 1 :] == ["--url", "http://127.0.0.1:9000"]
        assert env is not None
        assert env["TUNNEL_TOKEN"] == "jump-token"
        assert "HTTPS_PROXY" not in env

        exposure.stop()
        assert cloud_process.terminated is True
        assert ssh_process.terminated is True

    def test_wait_for_socks_succeeds_when_port_accepts(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        try:
            cloudflare._wait_for_socks(
                FakeProcess([], exit_code=None), port, 1.0, "test"
            )
        finally:
            listener.close()

    def test_wait_for_socks_reports_ssh_exit(self):
        process = FakeProcess(
            [],
            exit_code=1,
            stderr_lines=["Permission denied (publickey)."],
        )
        with pytest.raises(ConnectivityError, match="Permission denied"):
            cloudflare._wait_for_socks(process, 65000, 1.0, "cloudflare_quick")

    def test_ssh_jump_failure_stops_ssh_process(self, tmp_path, monkeypatch):
        ssh_process = FakeProcess([], exit_code=None, pid=1111)

        def fake_spawn(argv, *, env=None):
            return ssh_process

        def failing_wait(*args, **kwargs):
            raise ConnectivityError("ssh jump failed")

        monkeypatch.setattr(cloudflare, "resolve_ssh", lambda: "/usr/bin/ssh")
        monkeypatch.setattr(cloudflare, "_wait_for_socks", failing_wait)
        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        provider = create_provider(
            self._config(tmp_path, ssh_jump="user@jump.example.com")
        )
        with pytest.raises(ConnectivityError, match="ssh jump failed"):
            provider.start(host="127.0.0.1", port=9000)
        assert ssh_process.terminated is True

    def test_proxy_and_ssh_jump_are_mutually_exclusive(self, tmp_path):
        with pytest.raises(ValueError, match="only one"):
            create_provider(
                self._config(
                    tmp_path,
                    proxy="socks5h://127.0.0.1:1080",
                    ssh_jump="user@jump.example.com",
                )
            )

    @pytest.mark.parametrize(
        ("extra", "match"),
        [
            ({"proxy": "ftp://127.0.0.1:21"}, "unsupported proxy scheme"),
            ({"ssh_jump": "-oProxyCommand=evil"}, "invalid ssh_jump"),
            ({"ssh_key": "/tmp/key"}, "requires 'ssh_jump'"),
            (
                {"ssh_jump": "user@jump", "ssh_port": 70000},
                "between 1 and 65535",
            ),
            (
                {"ssh_jump": "user@jump", "ssh_timeout": 0},
                "greater than zero",
            ),
        ],
    )
    def test_invalid_transport_options_are_rejected(
        self, tmp_path, monkeypatch, extra, match
    ):
        monkeypatch.setattr(cloudflare, "resolve_ssh", lambda: "/usr/bin/ssh")
        with pytest.raises(ValueError, match=match):
            create_provider(self._config(tmp_path, **extra))

    def test_missing_ssh_key_file_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cloudflare, "resolve_ssh", lambda: "/usr/bin/ssh")
        with pytest.raises(FileNotFoundError, match="ssh key not found"):
            create_provider(
                self._config(
                    tmp_path,
                    ssh_jump="user@jump",
                    ssh_key=str(tmp_path / "missing-key"),
                )
            )

    def test_auth_fallback_preserves_transport_options(self):
        assert {
            "proxy",
            "ssh_jump",
            "ssh_port",
            "ssh_key",
            "ssh_timeout",
        } <= cloudflare.CloudflareAuthProvider.fallback_option_names


class TestCloudflareAuth:
    """cloudflare_auth runs a named tunnel from a token."""

    def _config(self, tmp_path, **extra):
        options = {
            "binary": _binary(tmp_path),
            "token": _token(),
            "hostname": "tools.example.com",
            "timeout": 1.0,
            "coord_dir": str(tmp_path / "leases"),
        }
        options.update(extra)
        return ConnectivityConfig("cloudflare_auth", options)

    def test_extract_tunnel_id(self):
        assert cloudflare.extract_tunnel_id(_token("abc-123")) == "abc-123"
        assert cloudflare.extract_tunnel_id("not-base64!!!") == ""

    def test_token_file_is_read(self, tmp_path):
        token_file = tmp_path / "token"
        token_file.write_text(_token("from-file") + "\n", encoding="utf-8")
        provider = create_provider(
            self._config(tmp_path, token=None, token_file=str(token_file))
        )
        assert provider.public_origin == "https://tools.example.com"

    def test_missing_token_and_hostname_are_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="requires a tunnel token"):
            create_provider(self._config(tmp_path, token=""))
        with pytest.raises(ValueError, match="requires a hostname"):
            create_provider(self._config(tmp_path, hostname=""))

    @pytest.mark.parametrize(
        "hostname",
        [
            "evil.com?x=1",
            "user@evil.com",
            "a..b.example.com",
            "-bad.example.com",
            "bad_host.example.com",
        ],
    )
    def test_invalid_hostnames_are_rejected(self, tmp_path, hostname):
        with pytest.raises(ValueError, match="invalid cloudflare hostname"):
            create_provider(self._config(tmp_path, hostname=hostname))

    def test_both_token_and_token_file_are_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="only one"):
            create_provider(self._config(tmp_path, token_file=str(tmp_path / "token")))

    def test_start_registers_tunnel_and_holds_lease(self, tmp_path, monkeypatch):
        commands: list[tuple[list[str], dict[str, str] | None]] = []
        process = FakeProcess(
            ["Registered tunnel connection"], exit_code=None, pid=5555
        )

        def fake_spawn(argv, *, env=None):
            commands.append((argv, env))
            return process

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        config = self._config(tmp_path)
        provider = create_provider(config)
        assert provider.public_origin == "https://tools.example.com"
        exposure = provider.start(host="127.0.0.1", port=9000)

        assert exposure.provider == "cloudflare_auth"
        assert exposure.origin == "https://tools.example.com"
        token = config.options["token"]
        argv, env = commands[0]
        assert argv == [
            _binary(tmp_path),
            "tunnel",
            "--protocol",
            "auto",
            "--no-autoupdate",
            "run",
        ]
        assert token not in argv
        assert env is not None
        assert env["TUNNEL_TOKEN"] == token
        lease_dir = Path(config.options["coord_dir"])
        lease_files = list(lease_dir.glob("*.json"))
        assert len(lease_files) == 2
        records = [json.loads(path.read_text(encoding="utf-8")) for path in lease_files]
        assert {item["resource_key"] for item in records} == {
            "cf_auth:host:tools.example.com",
            "cf_auth:tunnel:tunnel-123",
        }
        assert all(item["owner_pid"] == os.getpid() for item in records)
        assert all(item["child_pid"] == 5555 for item in records)

        exposure.stop()
        assert process.terminated is True
        assert list(lease_dir.glob("*.json")) == []

    def test_live_lease_conflict_blocks_start(self, tmp_path, monkeypatch):
        config = self._config(tmp_path)
        holder = TunnelLease.acquire(
            keys=["cf_auth:host:tools.example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=config.options["coord_dir"],
        )
        spawned: list[Any] = []
        monkeypatch.setattr(
            cloudflare,
            "_spawn_process",
            lambda argv: spawned.append(argv) or FakeProcess(),
        )
        try:
            provider = create_provider(config)
            with pytest.raises(ConnectivityConflictError, match="already held"):
                provider.start(host="127.0.0.1", port=9000)
            assert spawned == []
        finally:
            holder.release()

    def test_fallback_to_quick_when_configured(self, tmp_path, monkeypatch):
        base = self._config(tmp_path)
        holder = TunnelLease.acquire(
            keys=["cf_auth:host:tools.example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=base.options["coord_dir"],
        )
        commands: list[list[str]] = []

        def fake_spawn(argv):
            commands.append(argv)
            return FakeProcess(["https://fallback.trycloudflare.com"], exit_code=None)

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        config = ConnectivityConfig(
            provider="cloudflare_auth",
            options=base.options,
            fallback=True,
        )
        statuses: list[str] = []
        provider = create_provider(config, on_status=statuses.append)
        try:
            exposure = start_provider(
                provider,
                config=config,
                host="127.0.0.1",
                port=9000,
            )
            assert exposure.provider == "cloudflare_quick"
            assert exposure.origin == "https://fallback.trycloudflare.com"
            assert commands[0][1:3] == ["tunnel", "--url"]
            assert any("falling back" in message for message in statuses)
        finally:
            holder.release()

    def test_auth_with_proxy_releases_lease(self, tmp_path, monkeypatch):
        process = FakeProcess(["Registered tunnel connection"], exit_code=None)
        seen: dict[str, Any] = {}

        def fake_spawn(argv, *, env=None):
            seen["argv"] = argv
            seen["env"] = env
            return process

        monkeypatch.setattr(cloudflare, "_spawn_process", fake_spawn)
        config = self._config(tmp_path, proxy="http://127.0.0.1:3128")
        provider = create_provider(config)
        exposure = provider.start(host="127.0.0.1", port=9000)
        assert seen["env"]["TUNNEL_TOKEN"] == config.options["token"]
        assert "HTTPS_PROXY" not in seen["env"]
        argv = seen["argv"]
        assert argv[argv.index("--protocol") + 1] == "http2"
        assert argv.count("--edge") == 4
        assert "--no-prechecks" in argv
        lease_dir = Path(config.options["coord_dir"])
        assert len(list(lease_dir.glob("*.json"))) == 2
        exposure.stop()
        assert process.terminated is True
        assert list(lease_dir.glob("*.json")) == []


class TestReverseTunnel:
    """reverse_tunnel relays an existing inbound tunnel to the gateway."""

    def _config(self, listen_port: int, **extra):
        options = {
            "listen_host": "127.0.0.1",
            "listen_port": listen_port,
            "public_origin": "https://tools.example.com",
        }
        options.update(extra)
        return ConnectivityConfig("reverse_tunnel", options)

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    @staticmethod
    def _echo_server():
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        port = int(server.getsockname()[1])
        stopped = threading.Event()

        def handle(conn: socket.socket) -> None:
            with conn:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        return
                    conn.sendall(data)

        def loop() -> None:
            server.settimeout(0.2)
            while not stopped.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                threading.Thread(target=handle, args=(conn,), daemon=True).start()

        threading.Thread(target=loop, daemon=True).start()
        return port, server, stopped

    def test_validation(self):
        with pytest.raises(ValueError, match="requires listen_port"):
            create_provider(
                ConnectivityConfig(
                    "reverse_tunnel", {"public_origin": "https://tools.example.com"}
                )
            )
        with pytest.raises(ValueError, match="requires public_origin"):
            create_provider(ConnectivityConfig("reverse_tunnel", {"listen_port": 9000}))
        with pytest.raises(ValueError, match="without path"):
            create_provider(
                ConnectivityConfig(
                    "reverse_tunnel",
                    {"listen_port": 9000, "public_origin": "https://x.test/base"},
                )
            )
        with pytest.raises(ValueError, match="integer"):
            create_provider(
                ConnectivityConfig(
                    "reverse_tunnel",
                    {
                        "listen_port": "9000",
                        "public_origin": "https://x.test",
                    },
                )
            )

    def test_public_origin_is_static(self):
        config = self._config(9000)
        provider = create_provider(config)
        assert provider.public_origin == "https://tools.example.com"
        assert connectivity_public_url(config) == "https://tools.example.com/mcp"

    def test_relays_traffic_and_stops(self):
        echo_port, echo_server, echo_stopped = self._echo_server()
        listen_port = self._free_port()
        provider = create_provider(self._config(listen_port))
        exposure = provider.start(host="0.0.0.0", port=echo_port)
        try:
            assert exposure.provider == "reverse_tunnel"
            assert exposure.origin == "https://tools.example.com"
            assert exposure.alive() is True
            with socket.create_connection(
                ("127.0.0.1", listen_port), timeout=2
            ) as conn:
                conn.sendall(b"hello through tunnel")
                assert conn.recv(4096) == b"hello through tunnel"
        finally:
            exposure.stop()
            exposure.stop()
            echo_stopped.set()
            echo_server.close()
        assert exposure.alive() is False
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", listen_port), timeout=0.5)

    def test_listen_port_must_differ_from_gateway_port(self):
        provider = create_provider(self._config(9000))
        with pytest.raises(ValueError, match="must differ"):
            provider.start(host="127.0.0.1", port=9000)

    def test_bind_conflict_is_reported(self):
        occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        port = int(occupied.getsockname()[1])
        try:
            provider = create_provider(self._config(port))
            with pytest.raises(ConnectivityError, match="could not bind"):
                provider.start(host="127.0.0.1", port=self._free_port())
        finally:
            occupied.close()

    def test_cli_flags_map_to_reverse_tunnel_options(self):
        from toolregistry_server.cli import CLI

        args = (
            CLI()
            .create_parser()
            .parse_args(
                [
                    "gateway",
                    "--connectivity",
                    "reverse_tunnel",
                    "--reverse-listen",
                    "127.0.0.1:9000",
                    "--public-origin",
                    "https://tools.example.com",
                ]
            )
        )
        assert args.connectivity == "reverse_tunnel"
        assert args.reverse_listen == "127.0.0.1:9000"
        assert args.public_origin == "https://tools.example.com"

        built = connectivity_config_from_args(args)
        assert built == ConnectivityConfig(
            provider="reverse_tunnel",
            options={
                "listen_host": "127.0.0.1",
                "listen_port": 9000,
                "public_origin": "https://tools.example.com",
            },
            fallback=False,
        )

    def test_parse_reverse_listen_handles_ipv6_and_rejects_bad_values(self):
        assert parse_reverse_listen("127.0.0.1:9000") == ("127.0.0.1", 9000)
        assert parse_reverse_listen("[::1]:9000") == ("::1", 9000)
        for value in ("", "9000", "127.0.0.1:0", "127.0.0.1:70000", ":9000"):
            with pytest.raises(ValueError):
                parse_reverse_listen(value)

    def test_gateway_derives_server_url_from_reverse_origin(self):
        config = self._config(self._free_port())
        gateway = GatewayAdapter.create(
            _route_table(), tokens=["secret"], connectivity=config
        )
        assert gateway._server_url == "https://tools.example.com/mcp"
        assert gateway.connectivity_status()["provider"] == "reverse_tunnel"


class TestTunnelLease:
    """Lease files protect fixed tunnels from concurrent owners."""

    def test_stale_lease_is_reclaimed(self, tmp_path, monkeypatch):
        directory = tmp_path / "leases"
        holder = TunnelLease.acquire(
            keys=["cf_auth:host:example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=directory,
        )
        record_path = next(directory.glob("*.json"))
        old_token = json.loads(record_path.read_text(encoding="utf-8"))["token"]
        monkeypatch.setattr(lease, "_pid_is_alive", lambda pid: False)

        replacement = TunnelLease.acquire(
            keys=["cf_auth:host:example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=directory,
        )
        new_token = json.loads(record_path.read_text(encoding="utf-8"))["token"]
        assert new_token != old_token
        assert replacement.keys == ("cf_auth:host:example.com",)

        replacement.release()
        assert list(directory.glob("*.json")) == []
        holder.release()

    def test_empty_keys_is_a_noop(self, tmp_path):
        lease = TunnelLease.acquire(keys=[], directory=tmp_path)
        assert lease.keys == ()
        lease.release()

    def test_concurrent_acquire_grants_one_owner(self, tmp_path):
        barrier = threading.Barrier(2)
        results: list[tuple[str, TunnelLease | None]] = []
        guard = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                lease = TunnelLease.acquire(
                    keys=["cf_auth:host:race.example.com"],
                    owner={"provider": "cloudflare_auth", "pid": os.getpid()},
                    directory=tmp_path,
                )
            except ConnectivityConflictError:
                with guard:
                    results.append(("conflict", None))
            else:
                with guard:
                    results.append(("ok", lease))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert sorted(kind for kind, _ in results) == ["conflict", "ok"]
        for kind, lease_obj in results:
            if kind == "ok" and lease_obj is not None:
                lease_obj.release()

    def test_live_owner_conflicts(self, tmp_path):
        first = TunnelLease.acquire(
            keys=["cf_auth:host:example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=tmp_path,
        )
        try:
            with pytest.raises(ConnectivityConflictError, match="already held"):
                TunnelLease.acquire(
                    keys=["cf_auth:host:example.com"],
                    owner={"provider": "cloudflare_auth", "pid": os.getpid()},
                    directory=tmp_path,
                )
        finally:
            first.release()


class TestGatewayConnectivity:
    """Gateway wiring and validation."""

    def _gateway(self, tmp_path, config, **kwargs):
        kwargs.setdefault("tokens", ["secret"])
        return GatewayAdapter.create(_route_table(), connectivity=config, **kwargs)

    def test_requires_authentication(self, tmp_path):
        config = ConnectivityConfig("cloudflare_quick", {"binary": _binary(tmp_path)})
        with pytest.raises(ValueError, match="requires authentication"):
            self._gateway(tmp_path, config, tokens=[])

    def test_requires_asgi_backend(self, tmp_path):
        config = ConnectivityConfig("cloudflare_quick", {"binary": _binary(tmp_path)})
        with pytest.raises(ValueError, match="ASGI backend"):
            self._gateway(
                tmp_path,
                config,
                backend="httpserver",
                mcp_enabled=False,
                sse_enabled=False,
                admin_enabled=False,
            )

    def test_quick_tunnel_rejects_oauth(self, tmp_path):
        from toolregistry_server.oauth.verifier import OAuthSettings

        config = ConnectivityConfig("cloudflare_quick", {"binary": _binary(tmp_path)})
        oauth = OAuthSettings(
            issuer="https://idp.example.com",
            audience="https://tools.example.com/mcp",
        )
        with pytest.raises(ValueError, match="dynamic public URL"):
            self._gateway(tmp_path, config, oauth=oauth)

    def test_auth_fallback_with_oauth_is_rejected(self, tmp_path):
        from toolregistry_server.oauth.verifier import OAuthSettings

        config = ConnectivityConfig(
            "cloudflare_auth",
            {
                "binary": _binary(tmp_path),
                "token": _token(),
                "hostname": "tools.example.com",
                "coord_dir": str(tmp_path / "leases"),
            },
            fallback=True,
        )
        oauth = OAuthSettings(
            issuer="https://idp.example.com",
            audience="https://tools.example.com/mcp",
        )
        with pytest.raises(ValueError, match="dynamic public URL"):
            self._gateway(tmp_path, config, oauth=oauth)

    def test_auth_tunnel_derives_server_url(self, tmp_path):
        config = ConnectivityConfig(
            "cloudflare_auth",
            {
                "binary": _binary(tmp_path),
                "token": _token(),
                "hostname": "tools.example.com",
                "coord_dir": str(tmp_path / "leases"),
            },
        )
        gateway = self._gateway(tmp_path, config)
        assert gateway._server_url == "https://tools.example.com/mcp"
        assert gateway.exposure is None

    def test_socket_listener_is_rejected(self, tmp_path):
        config = ConnectivityConfig("cloudflare_quick", {"binary": _binary(tmp_path)})
        with pytest.raises(ValueError, match="Unix domain socket"):
            self._gateway(tmp_path, config, socket_path=str(tmp_path / "hub.sock"))

    def test_run_async_starts_and_stops_exposure(self, tmp_path, monkeypatch):
        process = FakeProcess(["https://live.trycloudflare.com"], exit_code=None)
        monkeypatch.setattr(cloudflare, "_spawn_process", lambda argv: process)
        config = ConnectivityConfig(
            "cloudflare_quick",
            {"binary": _binary(tmp_path), "timeout": 1.0},
        )
        gateway = self._gateway(tmp_path, config)
        started: queue.Queue = queue.Queue()

        import asyncio

        def on_started(server, bound):
            started.put((server, bound, gateway.exposure))

        thread = threading.Thread(
            target=asyncio.run,
            args=(gateway.run_async(host="127.0.0.1", port=0, on_started=on_started),),
            daemon=True,
        )
        thread.start()
        server, bound, exposure = started.get(timeout=30)
        try:
            assert bound is not None
            assert exposure is not None
            assert exposure.origin == "https://live.trycloudflare.com"
            assert gateway.exposure is exposure
            assert gateway.connectivity_status() == {
                "provider": "cloudflare_quick",
                "status": "active",
                "origin": "https://live.trycloudflare.com",
                "error": None,
            }
            assert gateway._server_url == "https://live.trycloudflare.com/mcp"
        finally:
            server.should_exit = True
            thread.join(timeout=30)
        assert process.terminated is True
        assert gateway.exposure is None
        assert gateway._server_url is None
        assert gateway.connectivity_status() == {
            "provider": "cloudflare_quick",
            "status": "stopped",
            "origin": None,
            "error": None,
        }


class TestConnectivityCLI:
    """CLI flags, parser validation and gateway option wiring."""

    def test_gateway_parser_accepts_exposure_flags(self):
        from toolregistry_server.cli import CLI

        args = (
            CLI()
            .create_parser()
            .parse_args(
                [
                    "gateway",
                    "--connectivity",
                    "cloudflare_auth",
                    "--cf-token-file",
                    "token.txt",
                    "--cf-hostname",
                    "tools.example.com",
                    "--cloudflared-bin",
                    "/usr/bin/cloudflared",
                    "--cf-timeout",
                    "12.5",
                    "--connectivity-fallback",
                ]
            )
        )
        assert args.connectivity == "cloudflare_auth"
        assert args.cf_token_file == "token.txt"
        assert args.cf_hostname == "tools.example.com"
        assert args.cloudflared_bin == "/usr/bin/cloudflared"
        assert args.cf_timeout == 12.5
        assert args.connectivity_fallback is True

    def test_gateway_parser_accepts_jump_flags(self):
        from toolregistry_server.cli import CLI

        args = (
            CLI()
            .create_parser()
            .parse_args(
                [
                    "gateway",
                    "--connectivity",
                    "cloudflare_quick",
                    "--cf-ssh-jump",
                    "user@jump.example.com",
                    "--cf-ssh-port",
                    "2222",
                    "--cf-ssh-key",
                    "/tmp/key",
                    "--cf-ssh-timeout",
                    "5.5",
                ]
            )
        )
        assert args.cf_ssh_jump == "user@jump.example.com"
        assert args.cf_ssh_port == 2222
        assert args.cf_ssh_key == "/tmp/key"
        assert args.cf_ssh_timeout == 5.5

    def test_proxy_and_ssh_jump_flags_are_mutually_exclusive(self):
        from toolregistry_server.cli import CLI

        with pytest.raises(SystemExit) as exc:
            CLI().create_parser().parse_args(
                [
                    "gateway",
                    "--cf-proxy",
                    "socks5h://127.0.0.1:1080",
                    "--cf-ssh-jump",
                    "user@jump.example.com",
                ]
            )
        assert exc.value.code == 2

    def test_jump_flags_map_to_provider_options(self):
        ssh = connectivity_config_from_args(
            _ns(
                connectivity="cloudflare_quick",
                cf_ssh_jump="user@jump.example.com",
                cf_ssh_port=2222,
                cf_ssh_key="/tmp/key",
                cf_ssh_timeout=7.5,
            ),
            None,
        )
        assert ssh is not None
        assert ssh.options == {
            "ssh_jump": "user@jump.example.com",
            "ssh_port": 2222,
            "ssh_key": "/tmp/key",
            "ssh_timeout": 7.5,
        }
        proxy = connectivity_config_from_args(
            _ns(
                connectivity="cloudflare_quick",
                cf_proxy="socks5h://127.0.0.1:1080",
            ),
            None,
        )
        assert proxy is not None
        assert proxy.options == {"proxy": "socks5h://127.0.0.1:1080"}

    def test_token_flags_are_mutually_exclusive(self):
        from toolregistry_server.cli import CLI

        with pytest.raises(SystemExit) as exc:
            CLI().create_parser().parse_args(
                ["gateway", "--cf-token", "a", "--cf-token-file", "b"]
            )
        assert exc.value.code == 2

    def test_gateway_options_derive_oauth_audience_from_tunnel(self, tmp_path):
        from toolregistry_server.cli import CLI

        config = tmp_path / "tools.json"
        config.write_text("{}", encoding="utf-8")
        token_file = tmp_path / "token"
        token_file.write_text(_token(), encoding="utf-8")
        binary = _binary(tmp_path)
        parsed = _ns(
            command="gateway",
            config=str(config),
            host="127.0.0.1",
            port=8000,
            connectivity="cloudflare_auth",
            cf_token_file=str(token_file),
            cf_hostname="tools.example.com",
            cloudflared_bin=binary,
            mcp_path="/rpc",
            server_url=None,
            socket_path=None,
        )
        parsed = argparse.Namespace(
            **{
                **vars(parsed),
                "connectivity_fallback": None,
                "cf_token": None,
                "cf_timeout": None,
                "profile": None,
                "oauth_issuer": "https://idp.example.com",
                "oauth_audience": None,
                "oauth_jwks": None,
                "oauth_scope": [],
                "oauth_scopes": None,
                "oauth_authorization_url": None,
                "oauth_token_url": None,
                "oauth_refresh_url": None,
                "oauth_introspection_url": None,
                "oauth_introspection_client_id": None,
                "oauth_introspection_client_secret": None,
                "oauth_introspection_cache_ttl": None,
                "oauth_introspection_optional": None,
                "oauth_allow_private_hosts": None,
                "oauth_concurrency_claim": None,
                "oauth_client_concurrency": [],
                "backend": "fastapi",
                "max_body_size": 1_048_576,
                "stream_max_body_size": 0,
                "regex_timeout": 0.05,
                "regex_budget": 0.25,
                "strict_spec_regex": False,
                "tools_list_ttl_ms": None,
                "tools_list_cache_scope": None,
                "openapi_path": None,
                "sse_path": None,
                "admin_path": None,
                "openapi": None,
                "mcp": None,
                "sse": None,
                "admin": None,
                "admin_token": None,
                "admin_token_file": None,
                "admin_allow_private_hosts": False,
                "client_concurrency": 8,
                "concurrency_timeout": 30.0,
                "allow_operator_token": False,
                "execution_log": None,
                "config_reload": False,
                "config_write": True,
                "tokens": None,
                "keys_db": None,
            }
        )
        options = CLI._gateway_options(str(config), parsed)
        connectivity = options["connectivity"]
        assert connectivity is not None
        assert connectivity.provider == "cloudflare_auth"
        assert connectivity.options["hostname"] == "tools.example.com"
        assert options["oauth"].audience == "https://tools.example.com/rpc"
        assert options["server_url"] is None

    def test_gateway_dispatch_forwards_connectivity(self, tmp_path):
        from unittest.mock import patch

        from toolregistry_server.cli import main

        config = tmp_path / "tools.json"
        config.write_text("{}", encoding="utf-8")
        token_file = tmp_path / "token"
        token_file.write_text(_token(), encoding="utf-8")
        binary = _binary(tmp_path)
        with patch("toolregistry_server.app.App.serve_gateway") as serve:
            main(
                [
                    "--no-banner",
                    "gateway",
                    "--config",
                    str(config),
                    "--tokens",
                    str(tmp_path / "tokens.txt"),
                    "--connectivity",
                    "cloudflare_quick",
                    "--cloudflared-bin",
                    binary,
                ]
            )
        connectivity = serve.call_args.kwargs["connectivity"]
        assert connectivity.provider == "cloudflare_quick"
        assert connectivity.options["binary"] == binary

    def test_explicit_none_forwards_no_connectivity(self, tmp_path):
        from unittest.mock import patch

        from toolregistry_server.cli import main

        config = tmp_path / "tools.json"
        config.write_text(
            json.dumps({"connectivity": {"provider": "cloudflare_quick"}}),
            encoding="utf-8",
        )
        with patch("toolregistry_server.app.App.serve_gateway") as serve:
            main(
                [
                    "--no-banner",
                    "gateway",
                    "--config",
                    str(config),
                    "--connectivity",
                    "none",
                ]
            )
        assert serve.call_args.kwargs["connectivity"] is None


class TestConnectivityStatus:
    """Read-only status, child-exit monitoring and cleanup."""

    def _gateway(self, tmp_path, config):
        return GatewayAdapter.create(
            _route_table(), tokens=["secret"], connectivity=config
        )

    @staticmethod
    def _wait_for_status(gateway, expected: str, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if gateway.connectivity_status()["status"] == expected:
                return
            time.sleep(0.05)
        raise AssertionError(
            f"status stayed {gateway.connectivity_status()['status']!r}, "
            f"expected {expected!r}"
        )

    def test_fallback_updates_status_provider(self, tmp_path, monkeypatch):
        coord_dir = tmp_path / "leases"
        holder = TunnelLease.acquire(
            keys=["cf_auth:host:tools.example.com"],
            owner={"provider": "cloudflare_auth", "pid": os.getpid()},
            directory=coord_dir,
        )
        monkeypatch.setattr(
            cloudflare,
            "_spawn_process",
            lambda argv, *, env=None: FakeProcess(
                ["https://fallback.trycloudflare.com"], exit_code=None
            ),
        )
        config = ConnectivityConfig(
            "cloudflare_auth",
            {
                "binary": _binary(tmp_path),
                "token": _token(),
                "hostname": "tools.example.com",
                "timeout": 1.0,
                "coord_dir": str(coord_dir),
            },
            fallback=True,
        )
        gateway = self._gateway(tmp_path, config)
        try:
            gateway._start_connectivity(("127.0.0.1", 9000))
            status = gateway.connectivity_status()
            assert status["provider"] == "cloudflare_quick"
            assert status["status"] == "active"
            assert status["origin"] == "https://fallback.trycloudflare.com"
            assert gateway._server_url == "https://fallback.trycloudflare.com/mcp"
        finally:
            gateway._stop_connectivity()
            holder.release()

    def test_disabled_when_not_configured(self):
        gateway = GatewayAdapter.create(_route_table(), tokens=["secret"])
        assert gateway.connectivity_status() == {
            "provider": "none",
            "status": "disabled",
            "origin": None,
            "error": None,
        }

    def test_configured_but_not_started_is_stopped(self, tmp_path):
        config = ConnectivityConfig("cloudflare_quick", {"binary": _binary(tmp_path)})
        gateway = self._gateway(tmp_path, config)
        assert gateway.connectivity_status() == {
            "provider": "cloudflare_quick",
            "status": "stopped",
            "origin": None,
            "error": None,
        }

    def test_start_failure_is_recorded(self, tmp_path, monkeypatch):
        def failing_spawn(argv):
            raise OSError("exec format error")

        monkeypatch.setattr(cloudflare, "_spawn_process", failing_spawn)
        config = ConnectivityConfig(
            "cloudflare_quick", {"binary": _binary(tmp_path), "timeout": 0.5}
        )
        gateway = self._gateway(tmp_path, config)
        with pytest.raises(ConnectivityError):
            gateway._start_connectivity(("127.0.0.1", 8000))
        status = gateway.connectivity_status()
        assert status["provider"] == "cloudflare_quick"
        assert status["status"] == "failed"
        assert status["origin"] is None
        assert "could not start cloudflared" in status["error"]

    def test_child_exit_marks_failed_and_releases_lease(self, tmp_path, monkeypatch):
        process = FakeProcess(["Registered tunnel connection"], exit_code=None)
        monkeypatch.setattr(
            cloudflare, "_spawn_process", lambda argv, *, env=None: process
        )
        coord_dir = tmp_path / "leases"
        config = ConnectivityConfig(
            "cloudflare_auth",
            {
                "binary": _binary(tmp_path),
                "token": _token(),
                "hostname": "tools.example.com",
                "timeout": 1.0,
                "coord_dir": str(coord_dir),
            },
        )
        gateway = self._gateway(tmp_path, config)
        gateway._start_connectivity(("127.0.0.1", 8000))
        assert gateway.connectivity_status()["status"] == "active"
        assert len(list(coord_dir.glob("*.json"))) == 2

        process._exit_code = 7
        self._wait_for_status(gateway, "failed")

        status = gateway.connectivity_status()
        assert status == {
            "provider": "cloudflare_auth",
            "status": "failed",
            "origin": None,
            "error": "cloudflare_auth process exited",
        }
        assert gateway.exposure is None
        assert list(coord_dir.glob("*.json")) == []


class TestSigtermAbsorber:
    """The gateway absorbs uvicorn's SIGTERM re-raise to finish cleanup."""

    def test_install_is_skipped_when_disabled(self):
        from toolregistry_server.gateway.app import _SigtermAbsorber

        assert _SigtermAbsorber.install(False) is None

    def test_absorbs_signal_and_restores_previous_handler(self):
        import signal

        from toolregistry_server.gateway.app import _SigtermAbsorber

        before = signal.getsignal(signal.SIGTERM)
        absorber = _SigtermAbsorber.install(True)
        assert absorber is not None
        try:
            server = type("Server", (), {"should_exit": False})()
            absorber.attach(server)
            absorber(signal.SIGTERM, None)
            assert absorber.requested is True
            assert server.should_exit is True
        finally:
            absorber.restore()
        assert signal.getsignal(signal.SIGTERM) == before
