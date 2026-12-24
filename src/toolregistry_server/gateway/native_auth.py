"""Shared native HTTP authentication for gateway frontends.

The gateway resolves a bearer credential before dispatch and stores the
resulting principal on ``request.state``.  Scoped frontends resolve the
credential again at call time so revocation and expiry remain immediate.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

from .._vendor.httpserver import JSONResponse, Request, Response
from .._vendor.structlog import get_logger
from ..auth import verify_token
from ..isolation import identity_header, principal_key

logger = get_logger()


def json_error(
    status: int, detail: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    """Return the gateway's stable JSON error envelope."""
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


async def authenticate_request(
    request: Request,
    *,
    tokens: Sequence[str],
    principal_resolver: Any | None,
    challenge: Callable[[], str],
) -> Response | None:
    """Authenticate one request or return its rejection response.

    Static tokens retain their historical unscoped behavior.  A configured
    resolver handles both static operator tokens and scoped API keys.
    """
    if not tokens and principal_resolver is None:
        return None
    header = request.headers.get("authorization", "")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "bearer" or not credential:
        return json_error(401, "Not authenticated", {"WWW-Authenticate": challenge()})
    principal = None
    if principal_resolver is not None:
        principal = await asyncio.to_thread(principal_resolver.resolve, credential)
        valid = principal is not None
    else:
        valid = verify_token(credential, tokens)
    if not valid:
        return json_error(
            401, "Invalid authentication token", {"WWW-Authenticate": challenge()}
        )
    claimed = identity_header(request.headers)
    if claimed is not None:
        logger.warning(
            "refused a reserved client header",
            header=claimed,
            client_key=(
                principal_key(principal) if principal is not None else "static-token"
            ),
            path=request.path,
        )
        return json_error(
            400,
            f"{claimed} is not accepted: identity comes from the bearer credential",
        )
    request.state.principal = principal  # ty: ignore[unresolved-attribute]
    request.state.authenticated = True  # ty: ignore[unresolved-attribute]
    return None


def session_owner(request: Request) -> Any:
    """Bind an MCP session to the authenticated principal, not a bearer secret."""
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        return ("principal", principal_key(principal))
    if getattr(request.state, "authenticated", False):
        return ("static-token",)
    return ("anonymous", request.client_addr)


__all__ = ["authenticate_request", "json_error", "session_owner"]
