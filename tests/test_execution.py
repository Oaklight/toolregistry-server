"""Tests for the shared ``execute_route`` entry (MCP and OpenAPI frontends)."""

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from toolregistry import ExecutionContext, ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.adapters.openapi.server_app import create_httpserver_app
from toolregistry_server.execution import RouteTimeout, execute_route
from toolregistry_server.isolation import ClientBusyTimeout, ClientLimiter


class _Log:
    def __init__(self):
        self.entries = []

    def add(self, entry):
        self.entries.append(entry)


class _Registry:
    def __init__(self):
        self.log = _Log()

    def get_execution_log(self):
        return self.log


def _route(handler, *, is_async=False):
    return SimpleNamespace(
        handler=handler,
        handler_factory=None,
        is_async=is_async,
        tool_name="t",
        tool=None,
    )


def run(coro):
    return asyncio.run(coro)


def test_sync_handler_runs_off_the_loop_thread():
    seen = {}

    def handler(x):
        seen["thread"] = threading.current_thread().name
        return x + 1

    out = run(execute_route(_route(handler), {"x": 1}, registry=_Registry()))
    assert out.result == 2
    assert seen["thread"].startswith("trs-tool")


def test_async_handler_is_awaited():
    async def handler(x):
        return x * 2

    out = run(
        execute_route(_route(handler, is_async=True), {"x": 4}, registry=_Registry())
    )
    assert out.result == 8


def test_context_injected_and_client_ctx_stripped():
    got = {}

    def handler(x, _ctx=None):
        got["ctx"] = _ctx
        return x

    run(execute_route(_route(handler), {"x": 1, "_ctx": "spoof"}, registry=_Registry()))
    assert isinstance(got["ctx"], ExecutionContext)


def test_plain_handler_gets_no_ctx():
    def handler(x):
        return x

    assert (
        run(
            execute_route(_route(handler), {"x": 1, "_ctx": 1}, registry=_Registry())
        ).result
        == 1
    )


def test_prepare_runs_inside_and_errors_are_logged():
    registry = _Registry()

    def prepare(handler, arguments, needs_session):
        raise ValueError("bad")

    with pytest.raises(ValueError):
        run(execute_route(_route(lambda: 1), {}, registry=registry, prepare=prepare))
    assert registry.log.entries[0].status.value == "error"


def test_busy_client_never_runs_the_handler():
    registry = _Registry()
    ran = []
    limiter = ClientLimiter(1, 0.05)

    async def scenario():
        release = asyncio.Event()

        async def slow():
            await release.wait()

        async def quick():
            ran.append(1)

        first = asyncio.ensure_future(
            execute_route(
                _route(slow, is_async=True), {}, registry=registry, limiter=limiter
            )
        )
        await asyncio.sleep(0.02)
        with pytest.raises(ClientBusyTimeout):
            await execute_route(
                _route(quick, is_async=True), {}, registry=registry, limiter=limiter
            )
        release.set()
        await first

    run(scenario())
    assert ran == []
    outcomes = [e.metadata.get("outcome") for e in registry.log.entries]
    assert "busy" in outcomes


def test_timeout_cancels_the_context_of_a_sync_tool():
    state = {}

    def handler(_ctx=None):
        for _ in range(100):
            if _ctx.cancelled:
                state["cancelled"] = True
                return
            time.sleep(0.02)

    with pytest.raises(RouteTimeout):
        run(execute_route(_route(handler), {}, registry=_Registry(), timeout=0.1))
    time.sleep(0.3)
    assert state.get("cancelled") is True


def test_tool_raised_timeout_is_not_a_route_timeout():
    def handler():
        raise TimeoutError("upstream")

    with pytest.raises(TimeoutError):
        run(execute_route(_route(handler), {}, registry=_Registry(), timeout=5))


def test_a_timed_out_sync_tool_keeps_its_slot_until_the_thread_returns():
    release = threading.Event()

    def blocker():
        release.wait(5)

    def quick():
        return "ok"

    async def scenario():
        limiter = ClientLimiter(1, 0.1)
        registry = _Registry()
        with pytest.raises(RouteTimeout):
            await execute_route(
                _route(blocker), {}, registry=registry, limiter=limiter, timeout=0.05
            )
        # The thread is still blocked, so the single slot is still taken.
        with pytest.raises(ClientBusyTimeout):
            await execute_route(_route(quick), {}, registry=registry, limiter=limiter)
        release.set()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if limiter.snapshot() == [] or all(
                row.get("active") == 0 for row in limiter.snapshot()
            ):
                break
        done = await execute_route(
            _route(quick), {}, registry=registry, limiter=ClientLimiter(1, 1.0)
        )
        assert done.result == "ok"
        assert all(row.get("active") == 0 for row in limiter.snapshot())

    run(scenario())


def test_outer_cancellation_cancels_the_handler_when_a_timeout_is_set():
    state = {"cancelled": False}

    async def handler():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def scenario():
        call = asyncio.ensure_future(
            execute_route(
                _route(handler, is_async=True), {}, registry=_Registry(), timeout=60
            )
        )
        await asyncio.sleep(0.05)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.sleep(0.05)

    run(scenario())
    assert state["cancelled"] is True


def test_a_client_supplied_ctx_is_not_written_to_the_execution_log():
    registry = _Registry()
    run(
        execute_route(_route(lambda x: x), {"x": 1, "_ctx": "spoof"}, registry=registry)
    )
    assert "_ctx" not in registry.log.entries[0].arguments


# -- OpenAPI frontend, over a real socket ----------------------------------


def ctx_tool(_ctx: ExecutionContext) -> str:
    """Report whether the server injected a context."""
    return "ctx" if isinstance(_ctx, ExecutionContext) else "none"


def nap(seconds: float) -> str:
    """Sleep for *seconds*."""
    time.sleep(seconds)
    return "done"


@pytest.fixture(autouse=True)
def _no_signal_handlers(monkeypatch):
    loops = [asyncio.BaseEventLoop]
    unix = getattr(asyncio, "unix_events", None)
    if unix is not None:
        loops.append(unix._UnixSelectorEventLoop)
    for cls in loops:
        monkeypatch.setattr(cls, "add_signal_handler", lambda *a, **k: None)


def progressive_tool(_ctx: ExecutionContext) -> str:
    """Emit progress and return a final value."""
    _ctx.report_progress(0.5, "working")
    time.sleep(0.15)
    return "final"


def _serve(*, extra_tool=None, **kwargs):
    registry = ToolRegistry()
    registry.register(ctx_tool)
    registry.register(nap)
    registry.register(progressive_tool)
    if extra_tool is not None:
        registry.register(extra_tool)
    table = RouteTable(registry)
    table.refresh_all()
    app = create_httpserver_app(table, **kwargs)
    thread = threading.Thread(
        target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
    )
    thread.start()
    for _ in range(100):
        if getattr(app, "port", None):
            return app, f"http://127.0.0.1:{app.port}", table
        time.sleep(0.05)
    raise RuntimeError("server did not start")


def _post(url, path, payload):
    req = urllib.request.Request(
        url + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def test_openapi_hides_ctx_from_schema_and_injects_it():
    app, url, table = _serve()
    try:
        route = table.get_route("ctx_tool")
        assert "_ctx" not in json.dumps(route.served_parameters_schema)
        status, body = _post(url, route.path, {})
        assert status == 200 and json.loads(body) == "ctx"
    finally:
        app.shutdown()


def test_openapi_tool_timeout_is_504():
    app, url, table = _serve(tool_timeout=0.1)
    try:
        status, _ = _post(url, table.get_route("nap").path, {"seconds": 1})
        assert status == 504
    finally:
        app.shutdown()


def test_openapi_busy_client_is_429():
    app, url, table = _serve(client_limiter=ClientLimiter(1, 0.1))
    path = table.get_route("nap").path
    try:
        results = []
        first = threading.Thread(
            target=lambda: results.append(_post(url, path, {"seconds": 0.6})[0])
        )
        first.start()
        time.sleep(0.15)
        status, _ = _post(url, path, {"seconds": 0})
        first.join()
        assert status == 429
        assert results == [200]
    finally:
        app.shutdown()


def test_route_progress_observer():
    events = []

    def handler(_ctx: ExecutionContext):
        _ctx.report_progress(0.5, "working")
        if hasattr(_ctx, "report_result"):
            _ctx.report_result("partial")
        return "final"

    out = run(
        execute_route(
            _route(handler), {}, registry=_Registry(), on_progress=events.append
        )
    )
    assert out.result == "final"
    assert getattr(events[0], "kind", "progress") == "progress"
    if hasattr(ExecutionContext, "report_result"):
        assert events[1].kind == "result"
        assert events[1].detail == "partial"


def test_openapi_progress_stream():
    app, url, table = _serve()
    try:
        req = urllib.request.Request(
            url + table.get_route("progressive_tool").path,
            data=b"{}",
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers.get_content_type() == "text/event-stream"
            body = resp.read().decode()
        assert "event: progress" in body
        assert "event: final" in body
        assert body.index("event: progress") < body.index("event: final")
        assert '"final"' in body
    finally:
        app.shutdown()


def test_stream_disconnect_cancels_tool():
    cancelled = threading.Event()

    def streaming(_ctx: ExecutionContext) -> str:
        """Report progress until the client disconnects."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if _ctx.cancelled:
                cancelled.set()
                return "cancelled"
            _ctx.report_progress(0.5, "working")
            time.sleep(0.03)
        return "expired"

    app, url, table = _serve(extra_tool=streaming)
    try:
        req = urllib.request.Request(
            url + table.get_route("streaming").path,
            data=b"{}",
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            assert response.readline() == b"event: progress\n"
        assert cancelled.wait(3), "disconnect did not cancel execution"
    finally:
        app.shutdown()


def test_stream_overflow_and_terminal():
    def burst(_ctx: ExecutionContext) -> str:
        """Produce more events than the observation buffer."""
        for i in range(500):
            _ctx.report_progress(i / 500, str(i))
        return "done"

    app, url, table = _serve(extra_tool=burst)
    try:
        req = urllib.request.Request(
            url + table.get_route("burst").path,
            data=b"{}",
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            body = response.read().decode()
        assert "event: gap" in body
        assert body.count("event: final") == 1
        assert body.endswith('data: "done"\n\n')
    finally:
        app.shutdown()
