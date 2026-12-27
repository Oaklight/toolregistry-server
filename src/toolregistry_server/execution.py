"""Shared route execution entry for every frontend.

``execute_route`` is the one place that runs a tool handler for a served
route.  Native MCP, HTTP OpenAPI and the gateway frontends call it, so they
share the same:

* per-client concurrency slot (:class:`~toolregistry_server.isolation.ClientLimiter`),
* handler resolution and ``_session`` injection,
* Core ``ExecutionContext`` injection for tools that declare ``_ctx``,
* thread offload for synchronous handlers, so a blocking tool cannot stall
  the event loop,
* optional wall-clock timeout with cooperative cancellation, and
* execution-log entry plus attributed ``tool call`` log line.

Transport-specific work stays in the caller: authentication, authorisation,
wire parsing and wire serialisation.  Argument validation differs by
transport, so the caller supplies it through ``prepare``; it runs inside the
slot, like the handler itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from ._vendor.structlog import get_logger
from .isolation import (
    ClientBusyTimeout,
    ClientLimiter,
    principal_client_id,
    record_tool_call,
)
from .session import SessionContext, SessionManager, should_inject_session

logger = get_logger()

#: Argument name a tool declares to receive Core's ``ExecutionContext``.
CONTEXT_PARAM = "_ctx"

#: Worker threads for synchronous tool handlers.  A dedicated pool keeps
#: blocking tools off the loop's default executor, which authentication and
#: argument validation also use.
TOOL_THREADS = 32

Prepare = Callable[[Any, dict[str, Any], bool], dict[str, Any]]

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()
#: Releases scheduled for slots whose worker thread outlived its call.
_pending_releases: set[asyncio.Task[Any]] = set()


def _tool_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=TOOL_THREADS, thread_name_prefix="trs-tool"
            )
        return _executor


@dataclass
class _Flight:
    """Bookkeeping for one call: the worker thread, once a sync tool started."""

    worker: Future[Any] | None = None


class RouteTimeout(RuntimeError):
    """A tool call ran longer than the configured wall-clock timeout."""

    def __init__(self, tool_name: str, timeout: float) -> None:
        self.tool_name = tool_name
        self.timeout = timeout
        super().__init__(f"tool {tool_name!r} did not finish within {timeout:g}s")


@dataclass(frozen=True)
class RouteExecution:
    """Result of one executed route call.

    Attributes:
        result: The handler's return value.
        started: ``time.monotonic()`` when the handler started, after any
            wait for a concurrency slot.
    """

    result: Any
    started: float


def _new_context() -> Any | None:
    try:
        from toolregistry import ExecutionContext
    except ImportError:  # pragma: no cover - Core floor guarantees it
        return None
    return ExecutionContext()


def _wants_context(handler: Callable[..., Any]) -> bool:
    try:
        from toolregistry.executor._helpers import should_inject_context
    except ImportError:  # pragma: no cover - Core floor guarantees it
        return False
    try:
        return bool(should_inject_context(getattr(handler, "fn", handler)))
    except (TypeError, ValueError):
        return False


def _request_cancel(ctx: Any) -> None:
    """Ask a running tool to stop at its next cooperative check."""
    cancel = getattr(ctx, "cancel", None) or getattr(ctx, "_request_cancel", None)
    if callable(cancel):
        cancel()


def _route_environment_binding(route: Any) -> Any | None:
    """Return environment binding metadata for an environment-bound route."""
    tool = getattr(route, "tool", None)
    if tool is None:
        return None
    metadata = getattr(tool, "metadata", None)
    extra = getattr(metadata, "extra", None)
    marked = isinstance(extra, dict) and all(
        isinstance(extra.get(key), str)
        for key in ("tool_id", "environment_id", "generation_id")
    )
    if not marked:
        # Preserve the embedded fast path with no Core environment lookup.
        return None
    core_api: Any = None
    try:
        import importlib

        core_api = importlib.import_module("toolregistry_server.environments.core_api")
    except ImportError:  # pragma: no cover - defensive
        core_api = None
    if core_api is not None:
        binding = core_api.environment_binding_for_tool(tool)
        if binding is not None:
            return binding
    metadata = getattr(tool, "metadata", None)
    extra = getattr(metadata, "extra", None)
    if isinstance(extra, dict):
        tool_id = extra.get("tool_id")
        environment_id = extra.get("environment_id")
        generation_id = extra.get("generation_id")
        if (
            isinstance(tool_id, str)
            and isinstance(environment_id, str)
            and isinstance(generation_id, str)
        ):
            from types import SimpleNamespace

            return SimpleNamespace(
                tool_id=tool_id,
                environment_id=environment_id,
                generation_id=generation_id,
                interpreter=extra.get("interpreter"),
                source_id=extra.get("source_id"),
                module=extra.get("module"),
                qualname=extra.get("qualname"),
                schema=extra.get("schema"),
            )
    return None


def _environment_lifecycle(registry: Any, route: Any) -> Any | None:
    """Locate the configured EnvironmentLifecycle for a route call."""
    for holder in (registry, getattr(route, "_table_ref", None)):
        if holder is None:
            continue
        lifecycle = getattr(holder, "_environment_lifecycle", None)
        if lifecycle is None:
            lifecycle = getattr(holder, "environment_lifecycle", None)
        if lifecycle is not None:
            return lifecycle
    return None


#: Bounded wait for a cancelled environment call to reach terminal completion
#: before its pinned generation lease is released.
ENVIRONMENT_CANCEL_SETTLE_SECONDS = 2.0


async def _await_environment_cancel(task: asyncio.Future[Any], ctx: Any) -> None:
    """Cancel an environment call and wait for it to reach terminal state."""
    _request_cancel(ctx)
    if not task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({task}, timeout=ENVIRONMENT_CANCEL_SETTLE_SECONDS)
    if not task.done():
        task.cancel()
        _request_cancel(ctx)
        with contextlib.suppress(BaseException):
            await asyncio.gather(task, return_exceptions=True)
    if task.done() and not task.cancelled():
        with contextlib.suppress(BaseException):
            task.exception()


async def _run_environment(
    route: Any,
    tool_name: str,
    handler: Callable[..., Any],
    arguments: dict[str, Any],
    ctx: Any,
    timeout: float | None,
    binding: Any,
    registry: Any,
) -> Any:
    """Admit, lease and execute one environment-bound route call.

    The lease pins the generation through terminal completion (result, error,
    timeout cancellation or transport disconnect) and is always released.
    """
    from .environments.route import (
        admit_environment_binding,
        map_environment_execution_error,
    )

    lifecycle = _environment_lifecycle(registry, route)
    lease = admit_environment_binding(lifecycle, binding)
    call_arguments = dict(arguments)
    if ctx is not None and (
        _wants_context(handler) or bool(getattr(handler, "_accepts_ctx", False))
    ):
        call_arguments[CONTEXT_PARAM] = ctx
    elif ctx is not None:
        # Environment callables accept a host ExecutionContext for progress
        # and cancellation even when signature introspection is unavailable.
        call_arguments[CONTEXT_PARAM] = ctx

    async def invoke() -> Any:
        result = handler(**call_arguments)
        if inspect.isawaitable(result):
            return await result
        return result

    task = asyncio.ensure_future(invoke())
    try:
        if timeout is None:
            try:
                return await task
            except Exception as exc:
                mapped = map_environment_execution_error(exc, binding)
                if mapped is not None:
                    raise mapped from exc
                raise
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            await _await_environment_cancel(task, ctx)
            raise RouteTimeout(tool_name, timeout)
        try:
            return task.result()
        except Exception as exc:
            mapped = map_environment_execution_error(exc, binding)
            if mapped is not None:
                raise mapped from exc
            raise
    except asyncio.CancelledError:
        await _await_environment_cancel(task, ctx)
        raise
    finally:
        lease.release()


def _resolve(
    route: Any,
    arguments: dict[str, Any],
    session_ctx: SessionContext | None,
    sessions: SessionManager | None,
    prepare: Prepare | None,
) -> tuple[Callable[..., Any], dict[str, Any]]:
    """Pick the handler and finish the arguments, synchronously."""
    handler = route.handler
    if route.handler_factory and session_ctx is not None and sessions is not None:
        handler = sessions.get_session_handler(session_ctx.session_id, route)
    needs_session = session_ctx is not None and should_inject_session(handler)
    arguments = dict(arguments)
    if prepare is not None:
        arguments = prepare(handler, arguments, needs_session)
    # Context and session are the server's to inject, never the client's.
    arguments.pop(CONTEXT_PARAM, None)
    if needs_session:
        arguments["_session"] = session_ctx
    return handler, arguments


async def _call(
    route: Any,
    handler: Callable[..., Any],
    arguments: dict[str, Any],
    ctx: Any,
    flight: _Flight,
) -> Any:
    """Run the handler: awaited when async, on a worker thread otherwise."""
    if ctx is not None and _wants_context(handler):
        arguments[CONTEXT_PARAM] = ctx
    if route.is_async:
        return await handler(**arguments)
    run = contextvars.copy_context().run
    flight.worker = _tool_executor().submit(
        functools.partial(run, handler, **arguments)
    )
    result = await asyncio.wrap_future(flight.worker)
    # A wrapper can hand back a coroutine for a sync function when it sees a
    # loop; await it so the caller always gets the value.
    if inspect.isawaitable(result):
        return await result
    return result


async def _run(
    route: Any,
    tool_name: str,
    arguments: dict[str, Any],
    session_ctx: SessionContext | None,
    sessions: SessionManager | None,
    prepare: Prepare | None,
    timeout: float | None,
    flight: _Flight,
    on_progress: Callable[[Any], None] | None = None,
    *,
    registry: Any = None,
) -> Any:
    handler, arguments = _resolve(route, arguments, session_ctx, sessions, prepare)
    ctx = _new_context()
    unsubscribe = None
    if ctx is not None and on_progress is not None:
        unsubscribe = ctx._add_progress_listener(on_progress)
    environment_binding = _route_environment_binding(route)
    try:
        if environment_binding is not None:
            return await _run_environment(
                route,
                tool_name,
                handler,
                arguments,
                ctx,
                timeout,
                environment_binding,
                registry,
            )
        task = asyncio.ensure_future(_call(route, handler, arguments, ctx, flight))
        try:
            if timeout is None:
                return await task
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                task.cancel()
                _request_cancel(ctx)
                await asyncio.gather(task, return_exceptions=True)
                raise RouteTimeout(tool_name, timeout)
            return task.result()
        except asyncio.CancelledError:
            # The transport dropped the call (client gone, session closed).
            task.cancel()
            _request_cancel(ctx)
            raise
    finally:
        if callable(unsubscribe):
            unsubscribe()


def _defer_release(stack: contextlib.AsyncExitStack, worker: Future[Any]) -> None:
    """Free the client's slot only when an abandoned worker thread returns.

    A synchronous tool cannot be killed.  Releasing its slot at the timeout
    would let one client pile up blocked threads without limit and starve
    the shared pool.
    """
    loop = asyncio.get_running_loop()

    def release() -> None:
        task = loop.create_task(stack.aclose())
        _pending_releases.add(task)
        task.add_done_callback(_pending_releases.discard)

    def on_done(_future: Future[Any]) -> None:
        with contextlib.suppress(RuntimeError):  # loop already closed
            loop.call_soon_threadsafe(release)

    worker.add_done_callback(on_done)


async def _release_slot(
    stack: contextlib.AsyncExitStack, flight: _Flight, exc: BaseException | None
) -> None:
    worker = flight.worker
    if worker is not None and not worker.done():
        _defer_release(stack, worker)
        return
    if exc is None:
        await stack.aclose()
        return
    try:
        await stack.__aexit__(type(exc), exc, exc.__traceback__)
    except BaseException as raised:
        if raised is not exc:
            raise


async def execute_route(
    route: Any,
    arguments: dict[str, Any],
    *,
    registry: Any,
    tool_name: str | None = None,
    principal: Any = None,
    session_ctx: SessionContext | None = None,
    sessions: SessionManager | None = None,
    limiter: ClientLimiter | None = None,
    timeout: float | None = None,
    prepare: Prepare | None = None,
    on_progress: Callable[[Any], None] | None = None,
) -> RouteExecution:
    """Execute one tool route and record the call.

    Args:
        route: The enabled ``RouteEntry`` to run.
        arguments: Call arguments; the caller has already authorised them.
        registry: The live ``ToolRegistry``; owns the execution log.
        tool_name: Name used in logs; defaults to ``route.tool_name``.
        principal: Authenticated caller, or ``None`` when anonymous.
        session_ctx: Transport session, for ``_session`` injection and
            session-scoped handlers.
        sessions: Session manager that caches session-scoped handlers.
        limiter: Per-client concurrency budget; ``None`` runs unbounded.
        timeout: Wall-clock limit in seconds; ``None`` waits.
        prepare: ``prepare(handler, arguments, needs_session)`` returns the
            arguments to call with.  It is the transport's validation hook
            and may raise.

    Returns:
        The handler result and its start time.

    Raises:
        ClientBusyTimeout: No slot opened in time; the handler did not run.
        RouteTimeout: The handler exceeded *timeout*.  A synchronous handler
            keeps its worker thread until it returns and is asked to stop
            through its ``ExecutionContext``.
        Exception: Whatever *prepare* or the handler raised, unchanged.
    """
    name = tool_name or getattr(route, "tool_name", None) or "<unknown>"
    logged = {k: v for k, v in arguments.items() if k != CONTEXT_PARAM}
    entered = started = time.monotonic()
    executed = False
    outcome = "ok"
    error: BaseException | None = None
    result: Any = None
    flight = _Flight()
    stack = contextlib.AsyncExitStack()
    try:
        if limiter is not None:
            await stack.enter_async_context(limiter.slot(principal))
            started = time.monotonic()
        executed = True
        result = await _run(
            route,
            name,
            arguments,
            session_ctx,
            sessions,
            prepare,
            timeout,
            flight,
            on_progress,
            registry=registry,
        )
        return RouteExecution(result, started)
    except BaseException as exc:
        error = exc
        busy = isinstance(exc, ClientBusyTimeout) and not executed
        outcome = "busy" if busy else "error"
        raise
    finally:
        await _release_slot(stack, flight, error)
        _log_call(
            registry,
            name,
            logged,
            principal,
            outcome,
            entered,
            started,
            executed=executed,
            result=result,
            error=error,
        )


def _log_call(
    registry: Any,
    tool_name: str,
    arguments: dict[str, Any],
    principal: Any,
    outcome: str,
    entered: float,
    started: float,
    *,
    executed: bool,
    result: Any,
    error: BaseException | None,
) -> None:
    now = time.monotonic()
    logger.info(
        "tool call",
        tool=tool_name,
        key_id=getattr(principal, "key_id", None),
        client_id=principal_client_id(principal),
        outcome=outcome,
        reason=None if error is None else str(error),
        duration_ms=round((now - entered) * 1000, 3),
    )
    # A busy call never reached the handler but still counts, or a client's
    # quota pressure would be invisible on the Keys page.
    if not executed and outcome != "busy":
        return
    record_tool_call(
        registry,
        tool_name,
        arguments,
        principal=principal,
        result=result,
        error=error,
        duration_ms=(now - started) * 1000,
        outcome=outcome,
    )


__all__ = ["CONTEXT_PARAM", "RouteExecution", "RouteTimeout", "execute_route"]
