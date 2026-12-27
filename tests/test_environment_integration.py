"""End-to-end Server integration tests for managed target environments (V8).

These tests exercise the public Core environment seam (``toolregistry.environment``)
through the Server: binding adapter synchronization, route admission leases,
OpenAPI/MCP execution, streaming progress/cancel, lifecycle upgrade/rollback
with draining and GC, restart recovery and admin source discovery.

They require a Core that exposes the V8 public environment facade and are
skipped on the released Core floor.  All provisioning uses an offline
in-process wheelhouse, so no package index or network is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from toolregistry_server.environments.core_api import core_environment_available

if not core_environment_available():
    pytest.skip(
        "installed toolregistry lacks the public V8 environment API",
        allow_module_level=True,
    )

import toolregistry.environment as core_environment  # noqa: E402
from toolregistry import ToolRegistry  # noqa: E402
from toolregistry.api import ExecutionEngine  # noqa: E402

from toolregistry_server import App, RouteTable  # noqa: E402
from toolregistry_server.adapters.mcp.native_server import (  # noqa: E402
    create_native_mcp_server,
)
from toolregistry_server.adapters.openapi.server_app import (  # noqa: E402
    create_httpserver_app,
)
from toolregistry_server.admin import AdminServer  # noqa: E402
from toolregistry_server.environments import (  # noqa: E402
    EnvironmentLifecycle,
    ProvisioningRequest,
    RouteAdmissionError,
    attach_environment_integration,
    register_environment_source,
)
from toolregistry_server.execution import RouteTimeout, execute_route  # noqa: E402

TOKEN = "v8-env-admin-token"

_LEFT_CODE = """
import os
import time

import dep

VERSION = "{version}"


class Config:
    pass


def version() -> str:
    return VERSION


def add(a: int, b: int) -> int:
    return a + b


def echo(value: str) -> str:
    return value


def progress(steps: int = 3, _ctx=None) -> str:
    for index in range(steps):
        if _ctx is not None:
            _ctx.check_cancelled()
            _ctx.report_progress(
                (index + 1) / steps,
                f"step {{index + 1}}",
                {{"index": index}},
            )
    return VERSION


def slow(seconds: float = 2.0, _ctx=None) -> str:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if _ctx is not None and _ctx.cancelled:
            return "cancelled:" + VERSION
        time.sleep(0.02)
    return "slept:" + VERSION


def unresponsive(seconds: float = 3.0) -> str:
    time.sleep(seconds)
    return "late:" + VERSION


def fail() -> str:
    raise ValueError("target boom")


def crash() -> str:
    os._exit(1)


def worker_pid() -> int:
    return os.getpid()


def bad_signature(*args: int) -> int:
    return len(args)


def bad_annotation(value: Config) -> str:
    return str(value)


def bad_default(value: object = object()) -> str:
    return "x"
"""

_RIGHT_CODE = """
import dep

VERSION = dep.VERSION


def version() -> str:
    return VERSION


def add(a: int, b: int) -> int:
    return a + b


def echo(value: str) -> str:
    return "right:" + value
"""


def _make_wheel(
    wheelhouse: Path,
    name: str,
    version: str,
    *,
    requires: tuple[str, ...] = (),
    code: str = "",
) -> Path:
    filename = f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name}-{version}.dist-info"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    metadata_lines.extend(f"Requires-Dist: {item}" for item in requires)
    files = {
        f"{name}.py": code,
        f"{dist_info}/METADATA": "\n".join(metadata_lines) + "\n",
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: tests\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
    }
    record = "".join(f"{path},,\n" for path in files) + f"{dist_info}/RECORD,,\n"
    files[f"{dist_info}/RECORD"] = record
    target = wheelhouse / filename
    with zipfile.ZipFile(target, "w") as archive:
        for relative, content in files.items():
            archive.writestr(relative, content)
    return target


@pytest.fixture(scope="module")
def wheelhouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("v8-wheelhouse")
    _make_wheel(root, "dep", "1.0", code="VERSION = '1.0'\n")
    _make_wheel(root, "dep", "2.0", code="VERSION = '2.0'\n")
    _make_wheel(
        root,
        "left",
        "1.0",
        requires=("dep==1.0",),
        code=_LEFT_CODE.format(version="1.0"),
    )
    _make_wheel(
        root,
        "left",
        "2.0",
        requires=("dep==1.0",),
        code=_LEFT_CODE.format(version="2.0"),
    )
    _make_wheel(
        root,
        "right",
        "1.0",
        requires=("dep==2.0",),
        code=_RIGHT_CODE,
    )
    _make_wheel(
        root,
        "slowpkg",
        "1.0",
        code="import time\n\ntime.sleep(30)\n\ndef version() -> str:\n    return 'slow'\n",
    )
    return root


@pytest.fixture(autouse=True)
def _no_signal_handlers(monkeypatch):
    loop_classes = [asyncio.BaseEventLoop]
    unix = getattr(asyncio, "unix_events", None)
    if unix is not None:
        loop_classes.append(unix._UnixSelectorEventLoop)  # noqa: SLF001
    for loop_class in loop_classes:
        monkeypatch.setattr(loop_class, "add_signal_handler", lambda *a, **k: None)


class _PoisonFinder:
    def __init__(self, names: set[str]) -> None:
        self.names = names
        self.attempts: list[str] = []

    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split(".", 1)[0]
        if root in self.names:
            self.attempts.append(fullname)
            raise ImportError(f"host import of target package {fullname!r} was blocked")
        return None


@contextmanager
def _no_host_imports(*names: str):
    finder = _PoisonFinder(set(names))
    sys.meta_path.insert(0, finder)
    try:
        yield finder
    finally:
        with contextlib.suppress(ValueError):
            sys.meta_path.remove(finder)


def _stage(
    lifecycle: EnvironmentLifecycle,
    wheelhouse: Path,
    environment_id: str,
    generation_id: str,
    package: str,
    *,
    probe_imports: tuple[str, ...] | None = None,
) -> None:
    lifecycle.stage(
        ProvisioningRequest(
            environment_id=environment_id,
            generation_id=generation_id,
            requirements=(package,),
            find_links=(str(wheelhouse),),
            offline=True,
            base_python=sys.executable,
            probe_imports=(
                probe_imports
                if probe_imports is not None
                else (package.split("==", 1)[0],)
            ),
        )
    )


def _make_environment(
    tmp_path: Path,
    wheelhouse: Path,
    *,
    environment_id: str = "env-left",
    generation_id: str = "gen-1",
    package: str = "left==1.0",
    module: str = "left",
    selected: list[str] | None = None,
    engine: ExecutionEngine | None = None,
    registry: ToolRegistry | None = None,
    lifecycle_root: Path | None = None,
    embedded: bool = True,
) -> tuple[EnvironmentLifecycle, object, ToolRegistry]:
    if lifecycle_root is None:
        lifecycle_root = tmp_path / "envs"
    if registry is None:
        registry = ToolRegistry(engine=engine)
    if embedded and "embedded_tool" not in registry.list_tools(include_disabled=True):
        registry.register(lambda value: value * 2, name="embedded_tool")
    lifecycle, adapter = attach_environment_integration(registry, lifecycle_root)
    _stage(lifecycle, wheelhouse, environment_id, generation_id, package)
    result = register_environment_source(
        lifecycle,
        registry,
        environment_id=environment_id,
        generation_id=generation_id,
        module=module,
        selected=selected,
    )
    assert result["execution_wired"] is True
    return lifecycle, adapter, registry


def _ptc_alias(name: str) -> str:
    alias = re.sub(r"\W", "_", name)
    if not alias or alias[0].isdigit():
        alias = f"_{alias}"
    return alias


def _tool_name(registry: ToolRegistry, module: str, qualname: str | None = None) -> str:
    matches = []
    for name in registry.list_tools(include_disabled=True):
        tool = registry.get_tool(name)
        extra = getattr(getattr(tool, "metadata", None), "extra", {}) or {}
        if extra.get("module") != module:
            continue
        if qualname is not None and extra.get("qualname") != qualname:
            continue
        matches.append(name)
    assert len(matches) == 1, (
        f"expected one tool for {module}/{qualname}, got {matches}"
    )
    return matches[0]


def _environment_tools(registry: ToolRegistry) -> dict[str, tuple[str, str, str]]:
    result = {}
    for name in registry.list_tools(include_disabled=True):
        tool = registry.get_tool(name)
        binding = core_environment.environment_binding_for_tool(tool)
        if binding is not None:
            result[name] = (
                binding.environment_id,
                binding.generation_id,
                binding.tool_id,
            )
    return result


def _serve_openapi(route_table: RouteTable, **kwargs) -> tuple[str, object]:
    app = create_httpserver_app(route_table, **kwargs)
    thread = threading.Thread(
        target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
    )
    thread.start()
    for _ in range(100):
        if getattr(app, "port", None):
            return f"http://127.0.0.1:{app.port}", app
        time.sleep(0.05)
    raise RuntimeError("server did not start")


def _http(
    url: str,
    path: str,
    payload: object | None = None,
    *,
    headers: dict[str, str] | None = None,
    method: str | None = None,
    timeout: float = 15,
):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url + path,
        data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
        method=method or ("POST" if payload is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


async def _mcp_call(server, name: str, arguments: dict) -> dict:
    return await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        protocol_version="2025-11-25",
        session_id="v8-env-test",
    )


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_conflicting_packages_execute_via_openapi_mcp_without_host_import(
    tmp_path: Path, wheelhouse: Path
) -> None:
    with _no_host_imports("left", "right", "dep") as guard:
        engine = ExecutionEngine(max_environment_workers=4)
        lifecycle, adapter, registry = _make_environment(
            tmp_path,
            wheelhouse,
            environment_id="env-left",
            generation_id="gen-1",
            package="left==1.0",
            module="left",
            selected=["version", "add", "echo"],
            engine=engine,
        )
        _stage(lifecycle, wheelhouse, "env-right", "gen-1", "right==1.0")
        result = register_environment_source(
            lifecycle,
            registry,
            environment_id="env-right",
            generation_id="gen-1",
            module="right",
            selected=["version", "add", "echo"],
        )
        assert result["execution_wired"] is True
        assert "embedded_tool" in registry.list_tools()
        assert "left" not in sys.modules and "right" not in sys.modules
        assert "dep" not in sys.modules
        assert guard.attempts == []

        left_version = _tool_name(registry, "left", "version")
        right_version = _tool_name(registry, "right", "version")
        assert left_version != right_version
        left_add = _tool_name(registry, "left", "add")
        right_add = _tool_name(registry, "right", "add")
        assert left_add != right_add
        # Both conflicting-dependency packages are bound to their own env.
        for name, env_id, module in (
            (left_version, "env-left", "left"),
            (right_version, "env-right", "right"),
        ):
            tool = registry.get_tool(name)
            extra = tool.metadata.extra
            assert extra["environment_id"] == env_id
            assert extra["generation_id"] == "gen-1"
            assert extra["module"] == module
            assert extra["tool_id"]
            assert tool.metadata.source == "environment"
            binding = core_environment.environment_binding_for_tool(tool)
            assert binding is not None and binding.tool_id == extra["tool_id"]

        route_table = RouteTable(registry)
        assert route_table.get_route(left_version).is_async is True
        url, app = _serve_openapi(route_table)
        try:
            for name, expected in (
                (left_version, "1.0"),
                (right_version, "2.0"),
                (left_add, "5"),
                (right_add, "5"),
            ):
                route = route_table.get_route(name)
                payload = {} if "version" in name else {"a": 2, "b": 3}
                status, body = _http(url, route.path, payload)
                assert status == 200, body
                data = json.loads(body)
                value = (
                    data["result"]
                    if isinstance(data, dict) and "result" in data
                    else data
                )
                assert str(value) == expected, (name, data)
            embedded_route = route_table.get_route("embedded_tool")
            status, body = _http(url, embedded_route.path, {"value": 21})
            assert status == 200
            assert "42" in body
        finally:
            app.shutdown()

        async def _mcp() -> None:
            server = create_native_mcp_server(route_table, version="v8")
            try:
                response = await _mcp_call(server, left_version, {})
                assert response["result"]["isError"] is False
                assert response["result"]["content"][0]["text"] == "1.0"
                response = await _mcp_call(server, right_version, {})
                assert response["result"]["isError"] is False
                assert response["result"]["content"][0]["text"] == "2.0"
                response = await _mcp_call(server, right_add, {"a": 4, "b": 6})
                assert response["result"]["isError"] is False
                assert response["result"]["content"][0]["text"] == "10"
            finally:
                await server.aclose()

        asyncio.run(_mcp())
        for env_id in ("env-left", "env-right"):
            assert lifecycle.environment_status(env_id)["active_leases"] == 0
        assert "left" not in sys.modules and "right" not in sys.modules
        assert "dep" not in sys.modules
        assert guard.attempts == []
        status = adapter.status()
        assert status["wired"] is True
        assert len(status["groups"]) == 2
    lifecycle.close()


def test_multi_tool_ptc_program_executes_environment_tools_without_sdk(
    tmp_path: Path, wheelhouse: Path
) -> None:
    if importlib.util.find_spec("codecell") is None:
        pytest.skip("codecell (toolregistry[ptc]) is not installed")
    with _no_host_imports("left", "right", "dep"):
        lifecycle, _adapter, registry = _make_environment(
            tmp_path,
            wheelhouse,
            environment_id="env-left",
            generation_id="gen-1",
            package="left==1.0",
            module="left",
            selected=["version", "add"],
        )
        _stage(lifecycle, wheelhouse, "env-right", "gen-1", "right==1.0")
        register_environment_source(
            lifecycle,
            registry,
            environment_id="env-right",
            generation_id="gen-1",
            module="right",
            selected=["version", "add"],
        )
        left_version = _tool_name(registry, "left", "version")
        right_version = _tool_name(registry, "right", "version")
        left_add = _tool_name(registry, "left", "add")
        right_add = _tool_name(registry, "right", "add")
        registry.ptc.enable(timeout=30)
        route_table = RouteTable(registry)
        route = route_table.get_route("programmatic_tool_call")
        assert route is not None
        code = (
            f"left_v = {_ptc_alias(left_version)}()\n"
            f"right_v = {_ptc_alias(right_version)}()\n"
            f"total = {_ptc_alias(left_add)}(a=2, b=3) + "
            f"{_ptc_alias(right_add)}(a=4, b=5)\n"
            "print('|'.join([left_v, right_v, str(total)]))\n"
        )
        execution = asyncio.run(execute_route(route, {"code": code}, registry=registry))
        assert "1.0|2.0|14" in str(execution.result), execution.result
        assert lifecycle.environment_status("env-left")["active_leases"] == 0
        assert lifecycle.environment_status("env-right")["active_leases"] == 0
        assert "left" not in sys.modules and "right" not in sys.modules
        assert "dep" not in sys.modules
    lifecycle.close()


def _admin_request(
    url: str,
    method: str,
    path: str,
    data: dict | None = None,
    *,
    token: str | None = TOKEN,
) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(
        url + path, data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else {}


def test_admin_bound_source_preview_register_diagnostics_and_lifecycle_state(
    tmp_path: Path, wheelhouse: Path
) -> None:
    with _no_host_imports("left", "dep") as guard:
        registry = ToolRegistry()
        lifecycle, adapter = attach_environment_integration(registry, tmp_path / "envs")
        _stage(lifecycle, wheelhouse, "env-left", "gen-1", "left==1.0")
        admin = AdminServer(
            registry,
            port=0,
            auth_token=TOKEN,
            environment_lifecycle=lifecycle,
        )
        info = admin.start()
        try:
            preview_payload = {
                "kind": "python",
                "environment_id": "env-left",
                "generation_id": "gen-1",
                "module": "left",
            }
            status, preview = _admin_request(
                info.url, "POST", "/api/sources/preview", preview_payload
            )
            assert status == 200, preview
            tools = {item["name"]: item for item in preview["tools"]}
            assert tools["version"]["supported"] is True
            assert tools["version"]["tool_id"].startswith("tool_")
            assert preview["info"]["source_id"].startswith("src_")
            assert preview["info"]["environment_id"] == "env-left"
            assert preview["info"]["generation_id"] == "gen-1"
            assert tools["version"]["registered"] is False
            codes = {
                diagnostic["code"]
                for diagnostic in tools["bad_signature"]["diagnostics"]
            }
            assert "unsupported_parameter_kind" in codes
            assert tools["bad_signature"]["supported"] is False
            codes = {
                diagnostic["code"]
                for diagnostic in tools["bad_annotation"]["diagnostics"]
            }
            assert any(
                code
                in {
                    "unsupported_annotation",
                    "unresolved_annotation",
                    "unsupported_callable",
                }
                for code in codes
            )
            codes = {
                diagnostic["code"] for diagnostic in tools["bad_default"]["diagnostics"]
            }
            assert "unsupported_default" in codes
            assert "left" not in sys.modules

            # Unsupported selected callable is refused with clear diagnostics.
            status, error = _admin_request(
                info.url,
                "POST",
                "/api/sources/register",
                {
                    **preview_payload,
                    "selected": ["bad_signature"],
                },
            )
            assert status == 400, error
            assert "unsupported_parameter_kind" in error["message"]
            assert lifecycle.active_revision() is None

            status, registered = _admin_request(
                info.url,
                "POST",
                "/api/sources/register",
                {**preview_payload, "selected": ["version", "add"]},
            )
            assert status == 200, registered
            assert registered["persisted"] is True
            assert registered["persistence"] == "environment_lifecycle"
            assert registered["execution_wired"] is True
            assert registered["revision_id"] == 1
            assert registered["count"] == 2
            assert sorted(registered["registered"]) == ["add", "version"]
            assert "left" not in sys.modules

            status, overview = _admin_request(info.url, "GET", "/api/environments")
            assert status == 200
            assert overview["available"] is True
            assert overview["lifecycle"]["execution"]["wired"] is True
            assert overview["lifecycle"]["adapter"]["bound"] is True
            assert "execution_unbound" not in {
                item["code"] for item in overview["diagnostics"]
            }
            assert overview["active_revision"] == 1
            assert len(overview["tools"]) == 2
            assert all(item["execution_wired"] is True for item in overview["tools"])
            assert "execution_unbound" not in {
                diagnostic["code"]
                for item in overview["tools"]
                for diagnostic in item["diagnostics"]
            }
            status, sources = _admin_request(
                info.url, "GET", "/api/environments/sources"
            )
            assert status == 200
            assert sources["count"] == 1
            assert sources["sources"][0]["environment_id"] == "env-left"

            # The committed bindings are live in the registry right away.
            assert "version" in registry.list_tools()
            route_table = RouteTable(registry)
            execution = asyncio.run(
                execute_route(route_table.get_route("version"), {}, registry=registry)
            )
            assert execution.result == "1.0"
            assert lifecycle.environment_status("env-left")["active_leases"] == 0
            assert "left" not in sys.modules and "dep" not in sys.modules
            assert guard.attempts == []
        finally:
            admin.stop()
        assert set(adapter.bound_tool_names) == {"add", "version"}
        lifecycle.close()


def test_progress_streaming_cancel_deadline_and_lease_lifetime(
    tmp_path: Path, wheelhouse: Path
) -> None:
    lifecycle, _adapter, registry = _make_environment(
        tmp_path,
        wheelhouse,
        environment_id="env-left",
        generation_id="gen-1",
        package="left==1.0",
        module="left",
        selected=["version", "add", "progress", "slow", "unresponsive"],
    )
    route_table = RouteTable(registry)

    # Direct progress forwarding into the server ExecutionContext listener.
    events: list[tuple] = []

    def observe(report) -> None:
        events.append((report.fraction, report.message, report.detail))

    execution = asyncio.run(
        execute_route(
            route_table.get_route("progress"),
            {"steps": 3},
            registry=registry,
            on_progress=observe,
        )
    )
    assert execution.result == "1.0"
    assert [item[1] for item in events] == ["step 1", "step 2", "step 3"]
    assert events[0][2] == {"index": 0}

    # Streaming SSE delivers progress frames and a final frame; the lease is
    # held through terminal completion and released afterwards.
    url, app = _serve_openapi(route_table)
    try:
        progress_route = route_table.get_route("progress")
        request = urllib.request.Request(
            url + progress_route.path,
            data=json.dumps({"steps": 3}).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode()
        assert "event: progress" in body
        assert "event: final" in body
        assert '"1.0"' in body or "1.0" in body
        assert lifecycle.environment_status("env-left")["active_leases"] == 0

        # Deadline: the server timeout cancels the target cooperatively and
        # still releases the generation lease.
        slow_route = route_table.get_route("slow")
        started = time.monotonic()
        with pytest.raises(RouteTimeout):
            asyncio.run(
                execute_route(
                    slow_route,
                    {"seconds": 5},
                    registry=registry,
                    timeout=0.25,
                )
            )
        assert time.monotonic() - started < 2.5
        assert lifecycle.environment_status("env-left")["active_leases"] == 0

        # Client disconnect: closing the stream cancels the in-flight call
        # and releases the lease before the generation can drain.
        request = urllib.request.Request(
            url + slow_route.path,
            data=json.dumps({"seconds": 5}).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        response = urllib.request.urlopen(request, timeout=10)
        # Read a little to ensure the request is in flight, then disconnect.
        with contextlib.suppress(Exception):
            response.read(64)
        response.close()
        assert _wait_until(
            lambda: lifecycle.environment_status("env-left")["active_leases"] == 0,
            timeout=4.0,
        )
        # The worker is still usable after the cancelled call.
        execution = asyncio.run(
            execute_route(
                route_table.get_route("add"),
                {"a": 1, "b": 2},
                registry=registry,
            )
        )
        assert execution.result == 3

        # An unresponsive target is retired after the bounded cancel grace;
        # the lease is still released and a replacement worker serves later
        # calls.
        with pytest.raises(RouteTimeout):
            asyncio.run(
                execute_route(
                    route_table.get_route("unresponsive"),
                    {"seconds": 4},
                    registry=registry,
                    timeout=0.2,
                )
            )
        assert lifecycle.environment_status("env-left")["active_leases"] == 0
        execution = asyncio.run(
            execute_route(route_table.get_route("version"), {}, registry=registry)
        )
        assert execution.result == "1.0"
        assert lifecycle.environment_status("env-left")["active_leases"] == 0
    finally:
        app.shutdown()
    lifecycle.close()


def test_worker_loss_fault_injection_and_bounded_admission(
    tmp_path: Path, wheelhouse: Path
) -> None:
    engine = ExecutionEngine(
        max_environment_workers=1, max_environment_workers_per_environment=1
    )
    lifecycle, _adapter, registry = _make_environment(
        tmp_path,
        wheelhouse,
        environment_id="env-left",
        generation_id="gen-1",
        package="left==1.0",
        module="left",
        selected=["version", "add", "slow", "fail", "crash", "worker_pid"],
        engine=engine,
    )
    route_table = RouteTable(registry)

    # A target exception is mapped to an actionable structured error and the
    # lease is released.
    with pytest.raises(RouteAdmissionError) as failure:
        asyncio.run(execute_route(route_table.get_route("fail"), {}, registry=registry))
    assert failure.value.code == "environment_call_error"
    assert failure.value.details["exception_type"] == "ValueError"
    assert lifecycle.environment_status("env-left")["active_leases"] == 0

    # Worker loss after dispatch reports unknown outcome, never replays, and
    # the next call transparently starts a replacement worker.
    with pytest.raises(RouteAdmissionError) as failure:
        asyncio.run(
            execute_route(route_table.get_route("crash"), {}, registry=registry)
        )
    assert failure.value.code == "environment_unknown_outcome"
    assert failure.value.details["outcome_unknown"] is True
    assert failure.value.details["replayed"] is False
    assert failure.value.status_code == 503
    assert lifecycle.environment_status("env-left")["active_leases"] == 0
    execution = asyncio.run(
        execute_route(route_table.get_route("version"), {}, registry=registry)
    )
    assert execution.result == "1.0"

    # Bounded admission: global budget 1 and one worker per generation
    # serialize concurrent calls instead of starting unbounded workers.
    async def _concurrent() -> list:
        add_route = route_table.get_route("add")
        slow_route = route_table.get_route("slow")
        results = await asyncio.gather(
            execute_route(add_route, {"a": 2, "b": 3}, registry=registry),
            execute_route(slow_route, {"seconds": 0.3}, registry=registry),
        )
        return results

    started = time.monotonic()
    results = asyncio.run(_concurrent())
    elapsed = time.monotonic() - started
    assert results[0].result == 5
    assert results[1].result == "slept:1.0"
    assert elapsed >= 0.25
    assert lifecycle.environment_status("env-left")["active_leases"] == 0

    # MCP surfaces the same actionable error and leases stay clean.
    async def _mcp_faults() -> None:
        server = create_native_mcp_server(route_table, version="v8")
        try:
            crashed = await _mcp_call(server, "crash", {})
            assert crashed["result"]["isError"] is True
            text = crashed["result"]["content"][0]["text"]
            assert "environment_unknown_outcome" in text
            assert "not replayed" in text
            failed = await _mcp_call(server, "fail", {})
            assert failed["result"]["isError"] is True
            assert "environment_call_error" in failed["result"]["content"][0]["text"]
        finally:
            await server.aclose()

    asyncio.run(_mcp_faults())
    assert lifecycle.environment_status("env-left")["active_leases"] == 0
    lifecycle.close()


def test_upgrade_rollback_during_active_call_drain_gc_and_coherent_bindings(
    tmp_path: Path, wheelhouse: Path
) -> None:
    lifecycle, adapter, registry = _make_environment(
        tmp_path,
        wheelhouse,
        environment_id="env-left",
        generation_id="gen-1",
        package="left==1.0",
        module="left",
        selected=["version", "add", "slow"],
    )
    route_table = RouteTable(registry)
    old_version_route = route_table.get_route("version")
    old_slow_route = route_table.get_route("slow")
    assert (
        core_environment.environment_binding_for_tool(
            old_version_route.tool
        ).generation_id
        == "gen-1"
    )

    async def _run_upgrade() -> str:
        long_task = asyncio.create_task(
            execute_route(old_slow_route, {"seconds": 0.7}, registry=registry)
        )
        assert await asyncio.to_thread(
            lambda: _wait_until(
                lambda: lifecycle.environment_status("env-left")["active_leases"] == 1,
                timeout=3.0,
            )
        )
        # Stage and commit gen-2 while the gen-1 call holds its lease.
        _stage(lifecycle, wheelhouse, "env-left", "gen-2", "left==2.0")
        result = register_environment_source(
            lifecycle,
            registry,
            environment_id="env-left",
            generation_id="gen-2",
            module="left",
            selected=["version", "add", "slow"],
        )
        assert result["transition"] == "commit"
        env_status = lifecycle.environment_status("env-left")
        assert env_status["active_generation"] == "gen-2"
        assert env_status["active_leases"] == 0  # gen-2 lease count
        gen1 = next(
            item
            for item in env_status["generations"]
            if item["generation_id"] == "gen-1"
        )
        assert gen1["status"] == "draining"
        assert gen1["active_leases"] == 1
        assert not lifecycle.wait_for_drain("env-left", "gen-1", timeout=0.05)

        # Registry bindings are coherently moved to gen-2.
        new_version_route = route_table.get_route("version")
        assert new_version_route is not old_version_route
        binding = core_environment.environment_binding_for_tool(new_version_route.tool)
        assert binding.generation_id == "gen-2"
        assert binding.interpreter.endswith("gen-2/venv/bin/python") or (
            "gen-2" in binding.interpreter
        )
        execution = await execute_route(new_version_route, {}, registry=registry)
        assert execution.result == "2.0"
        # The old captured route cannot be retargeted to the new generation.
        with pytest.raises(RouteAdmissionError) as failure:
            await execute_route(old_version_route, {}, registry=registry)
        assert failure.value.code == "generation_not_active"
        assert failure.value.details["expected_generation"] == "gen-1"
        assert failure.value.details["active_generation"] == "gen-2"

        # GC dry-run must preserve the draining/leased and pinned gen-1.
        gc_preview = lifecycle.collect_garbage(dry_run=True)
        collected = {(r.environment_id, r.generation_id) for r in gc_preview.collected}
        assert ("env-left", "gen-1") not in collected
        preserved = {
            (item.environment_id, item.generation_id): item.reasons
            for item in gc_preview.preserved
        }
        assert ("env-left", "gen-1") in preserved
        assert ("env-left", "gen-2") in preserved

        # The long call completes with the pinned gen-1 result and releases
        # its lease; gen-1 retires and the adapter removes its worker group.
        result = await long_task
        assert result.result == "slept:1.0"
        assert await asyncio.to_thread(
            lambda: _wait_until(
                lambda: (
                    lifecycle.generation_status("env-left", "gen-1").status == "retired"
                ),
                timeout=3.0,
            )
        )
        assert lifecycle.environment_status("env-left")["active_leases"] == 0
        status = adapter.status()
        assert ("env-left", "gen-1") not in {
            (group["environment_id"], group["generation_id"])
            for group in status["groups"]
        }
        assert ("env-left", "gen-2") in {
            (group["environment_id"], group["generation_id"])
            for group in status["groups"]
        }

        # Rollback republishes the validated gen-1 snapshot and rebinds the
        # registry tools to gen-1; gen-2 drains/retires without active calls.
        revision = lifecycle.rollback("env-left", expected_generation="gen-2")
        assert revision.generation_id == "gen-1"
        rolled_route = route_table.get_route("version")
        rolled_binding = core_environment.environment_binding_for_tool(
            rolled_route.tool
        )
        assert rolled_binding.generation_id == "gen-1"
        execution = await execute_route(rolled_route, {}, registry=registry)
        assert execution.result == "1.0"
        with pytest.raises(RouteAdmissionError) as failure:
            await execute_route(new_version_route, {}, registry=registry)
        assert failure.value.code == "generation_not_active"
        assert lifecycle.generation_status("env-left", "gen-2").status == "retired"
        assert ("env-left", "gen-2") not in {
            (group["environment_id"], group["generation_id"])
            for group in adapter.status()["groups"]
        }
        return "ok"

    assert asyncio.run(_run_upgrade()) == "ok"

    # Uninstall stops admission and clears pins; GC collects retired dirs and
    # the adapter unbinds all environment tools while preserving embedded ones.
    lifecycle.uninstall("env-left", expected_generation="gen-1")
    assert adapter.bound_tool_names == ()
    assert "embedded_tool" in registry.list_tools()
    assert lifecycle.environment_status("env-left")["status"] == "uninstalled"
    captured_route = route_table.get_route("version")
    if captured_route is not None:
        with pytest.raises(RouteAdmissionError) as failure:
            asyncio.run(execute_route(captured_route, {}, registry=registry))
        assert failure.value.code in {"binding_not_found", "admission_stopped"}
        assert failure.value.status_code in {404, 409}
    collected = lifecycle.collect_garbage(dry_run=False)
    collected_refs = {
        (item.environment_id, item.generation_id) for item in collected.collected
    }
    assert {("env-left", "gen-1"), ("env-left", "gen-2")} <= collected_refs
    assert "env-left" not in lifecycle.list_environments()
    assert adapter.status()["groups"] == []
    lifecycle.close()


def test_restart_recovery_rebuilds_bindings_quarantine_and_config_wiring(
    tmp_path: Path, wheelhouse: Path
) -> None:
    root = tmp_path / "envs"
    lifecycle, _adapter, registry = _make_environment(
        tmp_path,
        wheelhouse,
        environment_id="env-left",
        generation_id="gen-1",
        package="left==1.0",
        module="left",
        selected=["version", "add"],
        lifecycle_root=root,
    )
    revision_id = lifecycle.active_revision().revision_id
    lifecycle.close()

    # Graceful restart through App with a fresh registry: embedded tools are
    # preserved and durable bindings are rebuilt by the adapter replay.
    fresh = ToolRegistry()
    fresh.register(lambda value: value + 1, name="embedded_tool")
    app = App()
    restarted = app.prepare_registry(registry=fresh, environments_root=root)
    restarted_lifecycle = app.environment_lifecycle
    assert restarted_lifecycle is not None
    assert getattr(restarted, "_environment_lifecycle", None) is restarted_lifecycle
    assert "embedded_tool" in restarted.list_tools()
    assert "version" in restarted.list_tools()
    binding = core_environment.environment_binding_for_tool(
        restarted.get_tool("version")
    )
    assert binding is not None and binding.tool_id is not None
    assert binding.generation_id == "gen-1"
    route_table = RouteTable(restarted)
    execution = asyncio.run(
        execute_route(route_table.get_route("version"), {}, registry=restarted)
    )
    assert execution.result == "1.0"
    assert restarted_lifecycle.environment_status("env-left")["active_leases"] == 0
    restarted_lifecycle.close()
    app.close_environment_lifecycle()

    # Declarative config wiring: environments.root and environment_sources
    # recover idempotently without host import and expose the lifecycle to
    # AdminServer via the registry fallback.
    config_path = tmp_path / "tools.json"
    config_path.write_text(
        json.dumps(
            {
                "tools": [],
                "environments": {"root": str(root)},
                "environment_sources": [
                    {
                        "environment_id": "env-left",
                        "module": "left",
                        "selected": ["version", "add"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with _no_host_imports("left", "dep"):
        app2 = App()
        config_registry = app2.prepare_registry(config_path=str(config_path))
        assert app2.environment_lifecycle is not None
        assert app2.environment_source_results
        outcome = app2.environment_source_results[0]
        assert outcome.get("skipped") is True
        assert outcome.get("transition") == "unchanged"
        assert outcome["revision_id"] == revision_id
        assert "left" not in sys.modules
        admin = AdminServer(config_registry, port=0, auth_token=TOKEN)
        info = admin.start()
        try:
            status, overview = _admin_request(info.url, "GET", "/api/environments")
            assert status == 200
            assert overview["available"] is True
            assert overview["lifecycle"]["execution"]["wired"] is True
            assert overview["active_revision"] == revision_id
        finally:
            admin.stop()
        config_registry2 = RouteTable(config_registry)
        execution = asyncio.run(
            execute_route(
                config_registry2.get_route("version"),
                {},
                registry=config_registry,
            )
        )
        assert execution.result == "1.0"
        app2.close_environment_lifecycle()

    # Restart reconciliation after an orphaned in-flight lease quarantines the
    # generation; admission returns an actionable quarantined error, and
    # clearing quarantine restores the worker group for the bound tools.
    config_root = tmp_path / "recovery-envs"
    recovery_lifecycle, _adapter2, recovery_registry = _make_environment(
        tmp_path,
        wheelhouse,
        environment_id="env-left",
        generation_id="gen-1",
        package="left==1.0",
        module="left",
        selected=["version"],
        lifecycle_root=config_root,
    )
    recovery_tool_id = recovery_lifecycle.active_bindings()[0].tool_id
    recovery_lifecycle.close()
    child = (
        "import os, sys\n"
        "from toolregistry_server.environments import EnvironmentLifecycle\n"
        "lifecycle = EnvironmentLifecycle(sys.argv[1])\n"
        "lease = lifecycle.admit_tool(sys.argv[2])\n"
        "os._exit(1)\n"
    )
    script = tmp_path / "crash_holder.py"
    script.write_text(child, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), str(config_root), recovery_tool_id],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1, proc.stderr
    new_registry = ToolRegistry()
    new_lifecycle, _new_adapter = attach_environment_integration(
        new_registry, config_root
    )
    assert new_lifecycle.recovery_report.orphaned_leases == 1
    assert new_lifecycle.recovery_report.replayed is False
    assert new_lifecycle.generation_status("env-left", "gen-1").status == "quarantined"
    quarantine_route = RouteTable(new_registry).get_route("version")
    with pytest.raises(RouteAdmissionError) as failure:
        asyncio.run(execute_route(quarantine_route, {}, registry=new_registry))
    assert failure.value.code == "generation_quarantined"
    assert failure.value.status_code == 423
    new_lifecycle.clear_quarantine("env-left", "gen-1")
    assert new_lifecycle.generation_status("env-left", "gen-1").status == "active"
    route_table = RouteTable(new_registry)
    execution = asyncio.run(
        execute_route(route_table.get_route("version"), {}, registry=new_registry)
    )
    assert execution.result == "1.0"
    assert new_lifecycle.environment_status("env-left")["active_leases"] == 0
    new_lifecycle.close()
    recovery_lifecycle.close()


def test_discovery_timeout_bounds_blocked_target_import(
    tmp_path: Path, wheelhouse: Path
) -> None:
    from toolregistry_server.environments import (
        EnvironmentSourceError,
        discover_environment_source,
    )

    registry = ToolRegistry()
    lifecycle, _adapter = attach_environment_integration(registry, tmp_path / "envs")
    _stage(
        lifecycle,
        wheelhouse,
        "env-slow",
        "gen-1",
        "slowpkg==1.0",
        probe_imports=(),
    )
    started = time.monotonic()
    with pytest.raises(EnvironmentSourceError) as failure:
        discover_environment_source(
            lifecycle,
            environment_id="env-slow",
            generation_id="gen-1",
            module="slowpkg",
            timeout=0.3,
        )
    elapsed = time.monotonic() - started
    assert failure.value.code == "discovery_timeout"
    assert failure.value.details["timeout"] == 0.3
    assert elapsed < 4.0
    # Admin preview accepts the same bounded timeout and reports it cleanly.
    admin = AdminServer(
        registry, port=0, auth_token=TOKEN, environment_lifecycle=lifecycle
    )
    info = admin.start()
    try:
        status, error = _admin_request(
            info.url,
            "POST",
            "/api/sources/preview",
            {
                "kind": "python",
                "environment_id": "env-slow",
                "generation_id": "gen-1",
                "module": "slowpkg",
                "timeout": 0.3,
            },
        )
        assert status == 400
        assert (
            "discovery_timeout" in error["message"] or "timed out" in error["message"]
        )
        status, error = _admin_request(
            info.url,
            "POST",
            "/api/sources/preview",
            {
                "kind": "python",
                "environment_id": "env-slow",
                "generation_id": "gen-1",
                "module": "slowpkg",
                "timeout": -1,
            },
        )
        assert status == 400
        assert "timeout" in error["message"]
    finally:
        admin.stop()
    lifecycle.close()


def test_cli_and_gateway_wire_environments_root(monkeypatch) -> None:
    from toolregistry_server.cli import CLI

    parser = CLI().create_parser()
    for command in ("openapi", "mcp", "gateway"):
        args = parser.parse_args(
            [command, "--config", "tools.json", "--environments-root", "/tmp/envs"]
        )
        assert args.environments_root == "/tmp/envs"
        if command == "gateway":
            options = CLI._gateway_options("tools.json", args)
            assert options["environments_root"] == "/tmp/envs"

    # Gateway derives the lifecycle from the registry when not passed
    # explicitly, and its admin host receives the same object.
    from toolregistry_server.gateway.app import GatewayAdapter

    registry = ToolRegistry()
    route_table = RouteTable(registry)
    sentinel = object()
    registry._environment_lifecycle = sentinel
    gateway = GatewayAdapter(route_table, registry=registry)
    assert gateway._environment_lifecycle is sentinel
    assert gateway._admin_host._environment_lifecycle is sentinel
