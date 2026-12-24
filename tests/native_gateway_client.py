"""Real-socket harness for the native gateway.

The gateway no longer exposes an ASGI callable, so tests run it on an
ephemeral loopback listener and talk to it with a normal HTTP client.  The
helper keeps the ``async with _client(gateway) as client`` shape the suite
used with ``httpx.ASGITransport`` while exercising the real HTTP transport.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from typing import Any

import httpx


async def _stop_gateway(gateway: Any) -> None:
    """Stop the serving task started by :func:`native_gateway_client`."""
    task = getattr(gateway, "_test_serving_task", None)
    native_app = getattr(gateway, "_native_app", None)
    if native_app is not None:
        native_app.shutdown()
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    gateway._test_serving_task = None
    gateway._test_started_event = None
    gateway._test_bound = None


@asynccontextmanager
async def native_gateway_client(
    gateway: Any,
    *,
    base_url: str | None = None,
    local_address: str | None = None,
    preserve_advertised_address: bool = False,
):
    """Run *gateway* on an ephemeral loopback port and yield an HTTP client.

    Args:
        gateway: The native gateway adapter.
        base_url: Optional base URL override.
        local_address: Optional local source address for the client socket.
        preserve_advertised_address: Keep the configured ``host``/``port``
            for metadata and challenge URLs instead of the ephemeral bind.
    """
    configured = (gateway._host, gateway._port)
    task = getattr(gateway, "_test_serving_task", None)
    started = getattr(gateway, "_test_started_event", None)
    if task is None or started is None or task.done():
        started = asyncio.Event()
        gateway._test_started_event = started

        def _on_started(_app: Any, bound: tuple[str, int] | None) -> None:
            if bound is not None:
                gateway._test_bound = bound
            if preserve_advertised_address:
                gateway._host, gateway._port = configured
            started.set()

        task = asyncio.create_task(
            gateway.run_async(host="127.0.0.1", port=0, on_started=_on_started)
        )
        gateway._test_serving_task = task

    try:
        await asyncio.wait_for(started.wait(), timeout=10.0)
        port = getattr(gateway, "_test_bound", (None, None))[1]
        if not port:
            raise RuntimeError("gateway did not bind a TCP port")
        transport = (
            httpx.AsyncHTTPTransport(local_address=local_address)
            if local_address is not None
            else None
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url=base_url or f"http://127.0.0.1:{port}",
            timeout=10.0,
        ) as client:
            yield client
    finally:
        await _stop_gateway(gateway)
