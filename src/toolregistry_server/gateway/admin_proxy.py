"""Native HTTP reverse proxy for the gateway's loopback admin panel.

The returned :class:`~toolregistry_server._vendor.httpserver.App` is mounted at,
or directly dispatched with, the admin frontend path already stripped.  It
streams both request and response bodies over ``asyncio`` streams.  Operator
authentication remains entirely in the upstream ``AdminApp``; this proxy only
forwards the operator's headers and sanitizes forwarding metadata.

Native ``StreamingResponse`` owns downstream framing.  Consequently an
upstream Content-Length or chunked response is parsed incrementally and then
re-chunked for the client instead of retaining its original framing.  Status,
end-to-end headers, repeated Set-Cookie fields, and body bytes are preserved.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeAlias, cast
from urllib.parse import quote, unquote

from .._vendor.httpserver import (
    _REJECT_DRAIN_FACTOR,
    _REJECT_DRAIN_TIMEOUT,
    App,
    Headers,
    HTTPException,
    JSONResponse,
    Request,
    Response,
    StreamingResponse,
    _BadRequest,
    _BodyStream,
    _discard_chunked,
)
from .._vendor.structlog import get_logger
from .admin import MAX_PROXY_BYTES, PROXY_TIMEOUT

if TYPE_CHECKING:
    from .admin import GatewayAdminHost

logger = get_logger()
HttpResponse: TypeAlias = Response | StreamingResponse

_LOOPBACK_HOST = "127.0.0.1"
_READ_SIZE = 64 * 1024
_MAX_RESPONSE_HEAD_BYTES = 64 * 1024
_MAX_RESPONSE_HEADERS = 100
_MAX_INTERIM_RESPONSES = 5

_PROXY_CONNECTION_STATE: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("admin_proxy_connection_state", default=None)
)

_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_CHUNK_SIZE = re.compile(b"[0-9A-Fa-f]+")
_PATH_SAFE = "/:@!$&'()*+,;=-._~"

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)
_FORWARDED = frozenset(
    {"forwarded", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host"}
)


class _RequestError(Exception):
    """A client request cannot be forwarded safely."""

    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        self.detail = detail
        super().__init__(detail)


class _RequestTooLarge(Exception):
    """The streamed request crossed the configured byte cap."""


class _IncompleteRequest(Exception):
    """The client stopped before its declared request body was complete."""


class _UpstreamError(Exception):
    """The panel failed or produced an invalid HTTP response."""


class _ResponseTooLarge(_UpstreamError):
    """The panel response crossed the configured byte cap."""


def _header_items(headers: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return every request header field, including repeated fields."""
    items_multi = getattr(headers, "items_multi", None)
    if items_multi is not None:
        return [(str(name), str(value)) for name, value in items_multi()]
    return [(str(name), str(value)) for name, value in headers.items()]


def _values(items: Sequence[tuple[str, str]], name: str) -> list[str]:
    """Return all values for one case-insensitive request header."""
    return [value for key, value in items if key.lower() == name]


def _connection_tokens(items: Sequence[tuple[str, str]]) -> set[str]:
    """Return header names nominated by Connection fields."""
    return {
        token.strip().lower()
        for value in _values(items, "connection")
        for token in value.split(",")
        if token.strip()
    }


def _decimal_size(value: str, cap: int) -> int:
    """Parse an ASCII decimal size, raising OverflowError above *cap*."""
    if not (value.isascii() and value.isdigit()):
        raise ValueError("invalid decimal size")
    significant = value.lstrip("0") or "0"
    limit = str(cap)
    if len(significant) > len(limit) or (
        len(significant) == len(limit) and significant > limit
    ):
        raise OverflowError("size exceeds cap")
    return int(significant)


def _chunk_size(value: bytes, cap: int) -> int:
    """Parse a hexadecimal chunk size, raising OverflowError above *cap*."""
    if not _CHUNK_SIZE.fullmatch(value):
        raise ValueError("invalid chunk size")
    significant = value.lstrip(b"0") or b"0"
    limit = f"{cap:X}".encode("ascii")
    if len(significant) > len(limit) or (
        len(significant) == len(limit) and significant > limit
    ):
        raise OverflowError("chunk exceeds cap")
    return int(significant, 16)


def _strip_raw_root(raw_path: str, root_path: str, decoded_path: str) -> str:
    """Remove a decoded mount root while retaining the raw suffix encoding."""
    raw_parts = raw_path.split("/")
    root_parts = root_path.split("/")
    if len(raw_parts) >= len(root_parts):
        candidate = "/".join(raw_parts[: len(root_parts)])
        if unquote(candidate) == root_path:
            remainder = "/".join(raw_parts[len(root_parts) :])
            remainder = "/" + remainder if remainder else "/"
            if unquote(remainder) == decoded_path:
                return remainder
    # A before-request hook may have rewritten the decoded path.  Routing must
    # still use that final path; percent-encoding cannot be recovered then.
    return quote(decoded_path, safe=_PATH_SAFE)


def _request_target(request: Request) -> bytes:
    """Build the stripped origin-form target without normalizing its query."""
    path = request.path if request.path.startswith("/") else "/" + request.path
    raw_path = request.raw_path or path
    root_path = request.root_path.rstrip("/")
    if root_path and unquote(raw_path) != path:
        # App.mount preserves raw_path, while NativeGatewayApp deliberately
        # supplies an already-stripped raw_path.  Comparing decoded paths
        # distinguishes those cases even when the stripped path itself starts
        # with the same text as the mount prefix.
        raw_path = _strip_raw_root(raw_path, root_path, path)
    target = raw_path.encode("latin-1")
    query = request.query_string.encode("latin-1")
    if query:
        target += b"?" + query
    if not target.startswith(b"/") or any(byte <= 32 or byte == 127 for byte in target):
        raise _RequestError(400, "invalid request target")
    if b"?" in raw_path.encode("latin-1") or b"#" in target:
        raise _RequestError(400, "invalid request target")
    return target


def _request_framing(
    request: Request, items: Sequence[tuple[str, str]], cap: int
) -> tuple[str, int | None, bool, bool]:
    """Return method, declared length, body presence, and chunked framing."""
    method = request.method.upper()
    if not _HEADER_NAME.fullmatch(method):
        raise _RequestError(400, "invalid request method")
    lengths = _values(items, "content-length")
    encodings = _values(items, "transfer-encoding")
    if len(lengths) > 1 or (lengths and encodings):
        raise _RequestError(400, "ambiguous request framing")
    if encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "chunked"):
        raise _RequestError(400, "unsupported request Transfer-Encoding")
    declared: int | None = None
    if lengths:
        try:
            declared = _decimal_size(lengths[0].strip(), cap)
        except OverflowError:
            raise _RequestError(413, "request body too large") from None
        except ValueError:
            raise _RequestError(400, "invalid Content-Length") from None
    chunked = declared is None and (bool(encodings) or method not in ("GET", "HEAD"))
    has_body = declared is not None or chunked
    return method, declared, has_body, chunked


def _valid_header(name: str, value: str) -> bool:
    """Return whether a field can be serialized without injection."""
    return bool(_HEADER_NAME.fullmatch(name)) and not any(
        (ord(char) < 32 and char != "	") or ord(char) == 127 for char in value
    )


def _request_headers(
    request: Request,
    items: Sequence[tuple[str, str]],
    declared: int | None,
    chunked: bool,
    scheme: str | None,
) -> list[tuple[str, str]]:
    """Return sanitized end-to-end and proxy-owned request headers."""
    excluded = _HOP_BY_HOP | _FORWARDED | _connection_tokens(items) | {"host"}
    headers: list[tuple[str, str]] = []
    for name, value in items:
        if name.lower() in excluded:
            continue
        if not _valid_header(name, value):
            raise _RequestError(400, "invalid request header")
        headers.append((name, value))

    client = getattr(request, "client_addr", None)
    if client and client[0] and client[0] != "unknown":
        headers.append(("x-forwarded-for", str(client[0])))
    hosts = _values(items, "host")
    if hosts:
        # Normalize repeated Host fields to one value.  The public Host is kept
        # for the panel and repeated as proxy-owned X-Forwarded-Host metadata.
        headers.append(("host", hosts[0]))
        headers.append(("x-forwarded-host", hosts[0]))
    if scheme is not None:
        headers.append(("x-forwarded-proto", scheme))
    headers.append(("connection", "close"))
    if declared is not None:
        headers.append(("content-length", str(declared)))
    elif chunked:
        headers.append(("transfer-encoding", "chunked"))
    for name, value in headers:
        if not _valid_header(name, value):
            raise _RequestError(400, "invalid request header")
        try:
            name.encode("latin-1")
            value.encode("latin-1")
        except UnicodeEncodeError:
            raise _RequestError(400, "invalid request header") from None
    return headers


async def _write_upstream(
    writer: asyncio.StreamWriter, data: bytes, timeout: float
) -> None:
    """Write and drain upstream data, translating failures to a safe error."""
    try:
        writer.write(data)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
    except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
        raise _UpstreamError("upload failed") from exc


def _request_state(request: Request) -> dict[str, Any]:
    """Return connection-owned state shared with the composition root."""
    state = getattr(request.state, "gateway_state", None)
    if state is None:
        state = _PROXY_CONNECTION_STATE.get()
    if state is None:
        state = {}
    request.state.gateway_state = state  # ty: ignore[unresolved-attribute]
    return state


def _mark_drain_after_response(request: Request) -> None:
    """Transfer an unfinished body drain to the connection-task finalizer.

    The generic iterator drain must not resume after the proxy stops reading:
    its parser can raise a new exception after the response was selected.  The
    composition root and the direct-app ``_serve_one`` wrapper perform the
    bounded wire drain after writing that response instead.
    """
    state = _request_state(request)
    if state.get("replay_buffered_body"):
        _mark_request_body_complete(request)
        return
    body_state = request._body_state
    if body_state is not None:
        body_state.drain_attempted = True
        body_state.streaming = True
        state["drain_after_response"] = True
    elif request._body_source is not None:
        # Legacy direct dispatch can supply a source without shared body state.
        request._body_source.exhausted = True


def _mark_request_body_complete(request: Request) -> None:
    """Record that no downstream bytes remain for a rejection finalizer."""
    _request_state(request)["request_body_complete"] = True


async def _replay_buffered_body(body: bytes) -> AsyncIterator[bytes]:
    """Replay a body buffered before direct dispatch selected this route."""
    if body:
        yield body


def _has_buffered_body_source(request: Request) -> bool:
    """Return whether no streaming source exists and ``request.body`` replays."""
    body_state = request._body_state
    if body_state is not None and body_state.source is not None:
        return False
    return request._body_source is None


async def _request_line(reader: asyncio.StreamReader, timeout: float) -> bytes:
    """Read one strict CRLF-terminated line from a chunked request."""
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise _RequestError(408, "request body read timed out") from exc
    except ValueError as exc:
        raise _RequestError(400, "malformed chunked request body") from exc
    except OSError as exc:
        raise _IncompleteRequest from exc
    if not line:
        raise _IncompleteRequest
    if not line.endswith(b"\r\n"):
        raise _RequestError(400, "malformed chunked request body")
    if any(byte < 32 and byte != 9 or byte == 127 for byte in line[:-2]):
        raise _RequestError(400, "malformed chunked request body")
    return line


async def _request_exact(
    reader: asyncio.StreamReader, size: int, timeout: float
) -> bytes:
    """Read exactly *size* request bytes without accepting premature EOF."""
    try:
        return await asyncio.wait_for(reader.readexactly(size), timeout=timeout)
    except asyncio.IncompleteReadError as exc:
        raise _IncompleteRequest from exc
    except asyncio.TimeoutError as exc:
        raise _RequestError(408, "request body read timed out") from exc
    except OSError as exc:
        raise _IncompleteRequest from exc


async def _iter_strict_chunked_body(
    reader: asyncio.StreamReader,
    state: Any,
    cap: int,
    timeout: float,
) -> AsyncIterator[bytes]:
    """Validate downstream chunk framing before yielding any frame data.

    The vendored iterator intentionally accepts EOF and missing terminators as
    normal completion.  This proxy must not turn either into an upstream
    terminal chunk, so it owns the raw reader for chunked streaming requests.
    """
    total = 0
    while True:
        line = await _request_line(reader, timeout)
        size_text = line[:-2].split(b";", 1)[0].strip()
        try:
            size = _chunk_size(size_text, cap)
        except OverflowError:
            # Retain the actual pending frame size for the bounded 413 drain.
            state.pending_chunk_size = int(size_text, 16)
            raise _RequestTooLarge from None
        except ValueError:
            raise _RequestError(400, "malformed chunked request body") from None
        if size == 0:
            while True:
                trailer = await _request_line(reader, timeout)
                if trailer == b"\r\n":
                    state.pending_chunk_size = None
                    return
        if total + size > cap:
            # The rejected frame's data has not been read.  The connection
            # finalizer starts here, then consumes later frames and trailers.
            state.pending_chunk_size = size
            raise _RequestTooLarge
        data = await _request_exact(reader, size, timeout)
        if await _request_exact(reader, 2, timeout) != b"\r\n":
            raise _RequestError(400, "malformed chunked request body")
        total += size
        state.bytes_received = total
        yield data


def _request_chunks(
    request: Request,
    *,
    strict_chunked: bool,
    cap: int,
    timeout: float,
) -> AsyncIterator[bytes]:
    """Select strict wire parsing or replay for the native request body."""
    body_state = request._body_state
    state = _request_state(request)
    if strict_chunked:
        if state.get("replay_buffered_body") or body_state is None:
            raise _RequestError(400, "unvalidated chunked request body")
        reader = body_state.reader
        source = body_state.source
        if (
            not body_state.streaming
            or reader is None
            or body_state.state.bytes_received != 0
            or source is None
            or source.exhausted
        ):
            raise _RequestError(400, "chunked request body was already consumed")
        # Replace the lenient iterator before either parser consumes a byte.
        # Only this strict parser may authorize the upstream terminal chunk.
        strict = _iter_strict_chunked_body(reader, body_state.state, cap, timeout)
        body_state.source = _BodyStream(cast(Any, strict))
        request._body_source = body_state.source
        body_state.drain_attempted = True
        return body_state.source
    if state.get("replay_buffered_body"):
        return _replay_buffered_body(state["buffered_body"])
    if _has_buffered_body_source(request):
        return _replay_buffered_body(request.body)
    return request.body_stream()


def _request_head(
    method: str, target: bytes, headers: Sequence[tuple[str, str]]
) -> bytes:
    """Encode one upstream request head or reject invalid header text."""
    try:
        head = method.encode("latin-1") + b" " + target + b" HTTP/1.1\r\n"
        head += b"".join(
            name.encode("latin-1") + b": " + value.encode("latin-1") + b"\r\n"
            for name, value in headers
        )
    except UnicodeEncodeError:
        raise _RequestError(400, "invalid request header") from None
    return head + b"\r\n"


async def _write_request_chunk(
    writer: asyncio.StreamWriter,
    chunk: bytes,
    *,
    chunked: bool,
    total: int,
    declared: int | None,
    cap: int,
    timeout: float,
) -> None:
    """Validate and write one request body chunk."""
    if total > cap:
        raise _RequestTooLarge
    if declared is not None and total > declared:
        raise _RequestError(400, "request body exceeds Content-Length")
    if not chunk:
        return
    frame = (
        f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n" if chunked else chunk
    )
    await _write_upstream(writer, frame, timeout)


def _translate_request_read_error(exc: Exception) -> Exception:
    """Map native body iterator failures to the proxy's public errors."""
    if isinstance(exc, HTTPException) and exc.status_code == 413:
        return _RequestTooLarge()
    if isinstance(exc, _BadRequest):
        return _RequestError(400, "malformed request body")
    if isinstance(exc, asyncio.IncompleteReadError | OSError):
        return _IncompleteRequest()
    if isinstance(exc, asyncio.TimeoutError):
        return _RequestError(408, "request body read timed out")
    return exc


async def _send_request(
    request: Request,
    writer: asyncio.StreamWriter,
    *,
    method: str,
    target: bytes,
    headers: Sequence[tuple[str, str]],
    declared: int | None,
    has_body: bool,
    chunked: bool,
    strict_chunked: bool,
    cap: int,
    timeout: float,
) -> None:
    """Send one head and consume the native request body exactly once."""
    chunks = (
        _request_chunks(
            request,
            strict_chunked=strict_chunked,
            cap=cap,
            timeout=timeout,
        )
        if has_body
        else None
    )
    await _write_upstream(writer, _request_head(method, target, headers), timeout)
    if not has_body:
        return

    total = 0
    try:
        assert chunks is not None
        async for chunk in chunks:
            total += len(chunk)
            await _write_request_chunk(
                writer,
                chunk,
                chunked=chunked,
                total=total,
                declared=declared,
                cap=cap,
                timeout=timeout,
            )
    except (
        HTTPException,
        _BadRequest,
        asyncio.IncompleteReadError,
        OSError,
        asyncio.TimeoutError,
    ) as exc:
        raise _translate_request_read_error(exc) from exc

    if declared is not None and total != declared:
        raise _IncompleteRequest
    if chunked:
        # Explicit chunked input reaches this line only after the strict parser
        # consumed its zero chunk and trailers.  An implicit empty body has no
        # downstream frames to validate.
        await _write_upstream(writer, b"0\r\n\r\n", timeout)


async def _response_line(reader: asyncio.StreamReader, timeout: float) -> bytes:
    """Read one upstream line with a bounded wait and safe failure."""
    try:
        return await asyncio.wait_for(reader.readline(), timeout=timeout)
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        raise _UpstreamError("panel response read failed") from exc


async def _response_exact(
    reader: asyncio.StreamReader, size: int, timeout: float
) -> bytes:
    """Read exactly *size* upstream bytes or report a truncated response."""
    try:
        return await asyncio.wait_for(reader.readexactly(size), timeout=timeout)
    except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError) as exc:
        raise _UpstreamError("panel response ended early") from exc


async def _read_response_head(
    reader: asyncio.StreamReader, timeout: float
) -> tuple[int, list[tuple[bytes, bytes]]]:
    """Read and validate one upstream status line and header section."""
    status_line = await _response_line(reader, timeout)
    parts = status_line.split()
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        raise _UpstreamError("malformed status line")
    try:
        status = int(parts[1])
    except ValueError:
        raise _UpstreamError("malformed status line") from None
    if not 100 <= status <= 599:
        raise _UpstreamError("invalid response status")

    headers: list[tuple[bytes, bytes]] = []
    total = len(status_line)
    while True:
        line = await _response_line(reader, timeout)
        if line in (b"\r\n", b"\n"):
            return status, headers
        if not line:
            raise _UpstreamError("panel closed in response headers")
        total += len(line)
        if total > _MAX_RESPONSE_HEAD_BYTES or len(headers) >= _MAX_RESPONSE_HEADERS:
            raise _UpstreamError("response headers are too large")
        name, separator, value = line.partition(b":")
        if not separator:
            raise _UpstreamError("malformed response header")
        name = name.strip().lower()
        value = value.strip()
        try:
            decoded_name = name.decode("latin-1")
            decoded_value = value.decode("latin-1")
        except UnicodeDecodeError:
            raise _UpstreamError("malformed response header") from None
        if not _valid_header(decoded_name, decoded_value):
            raise _UpstreamError("malformed response header")
        headers.append((name, value))


async def _read_final_response_head(
    reader: asyncio.StreamReader, timeout: float
) -> tuple[int, list[tuple[bytes, bytes]]]:
    """Skip a bounded number of interim responses before the final head."""
    for _ in range(_MAX_INTERIM_RESPONSES + 1):
        status, headers = await _read_response_head(reader, timeout)
        if not 100 <= status < 200 or status == 101:
            return status, headers
    raise _UpstreamError("too many interim responses")


def _raw_values(headers: Sequence[tuple[bytes, bytes]], name: bytes) -> list[bytes]:
    """Return every upstream value for *name*."""
    return [value for key, value in headers if key == name]


def _raw_connection_tokens(headers: Sequence[tuple[bytes, bytes]]) -> set[bytes]:
    """Return upstream Connection-nominated header names."""
    return {
        token.strip().lower()
        for value in _raw_values(headers, b"connection")
        for token in value.split(b",")
        if token.strip()
    }


def _valid_content_length(values: Sequence[bytes]) -> bool:
    """Return whether one upstream Content-Length is syntactically valid."""
    if len(values) != 1:
        return False
    try:
        value = values[0].decode("ascii").strip()
    except UnicodeDecodeError:
        return False
    return value.isascii() and value.isdigit()


def _validate_transfer_encoding(encodings: Sequence[bytes]) -> None:
    """Accept only one chunked response transfer coding."""
    if len(encodings) != 1 or encodings[0].strip().lower() != b"chunked":
        raise _UpstreamError("unsupported response Transfer-Encoding")


def _declared_response_length(lengths: Sequence[bytes], cap: int) -> int:
    """Parse one bounded response Content-Length."""
    if not _valid_content_length(lengths):
        raise _UpstreamError("invalid response Content-Length")
    try:
        value = lengths[0].decode("ascii").strip()
        return _decimal_size(value, cap)
    except OverflowError:
        raise _ResponseTooLarge("admin panel response is too large") from None
    except (ValueError, UnicodeDecodeError):
        raise _UpstreamError("invalid response Content-Length") from None


def _response_framing(
    headers: Sequence[tuple[bytes, bytes]],
    method: str,
    status: int,
    cap: int,
) -> tuple[str, int | None]:
    """Return ``empty``, ``length``, ``chunked`` or ``eof`` and a length."""
    lengths = _raw_values(headers, b"content-length")
    encodings = _raw_values(headers, b"transfer-encoding")
    if status == 204 or 100 <= status < 200:
        # These statuses forbid Content-Length.  It is removed downstream.
        return "empty", None
    if lengths and encodings:
        raise _UpstreamError("ambiguous response framing")
    if method == "HEAD" or status == 304:
        if lengths and not _valid_content_length(lengths):
            raise _UpstreamError("invalid response Content-Length")
        if encodings:
            _validate_transfer_encoding(encodings)
        return "empty", None
    if encodings:
        _validate_transfer_encoding(encodings)
        return "chunked", None
    if lengths:
        return "length", _declared_response_length(lengths, cap)
    return "eof", None


def _append_header(headers: dict[str, str], name: str, value: str) -> None:
    """Combine repeated fields except those handled separately below."""
    if name in headers:
        headers[name] += ", " + value
    else:
        headers[name] = value


def _response_header_data(
    raw_headers: Sequence[tuple[bytes, bytes]],
    *,
    preserve_length: bool = False,
) -> tuple[dict[str, str], list[str], str | None]:
    """Return safe headers, repeated cookies, and the upstream content type."""
    excluded = {
        name.encode("ascii") for name in _HOP_BY_HOP if name != "content-length"
    } | _raw_connection_tokens(raw_headers)
    headers: dict[str, str] = {}
    cookies: list[str] = []
    content_type: str | None = None
    for raw_name, raw_value in raw_headers:
        if raw_name in excluded:
            continue
        name = raw_name.decode("latin-1")
        value = raw_value.decode("latin-1")
        if raw_name == b"content-length" and not preserve_length:
            continue
        if raw_name == b"set-cookie":
            cookies.append(value)
        elif raw_name == b"content-length":
            headers["Content-Length"] = value
        elif raw_name == b"content-type":
            content_type = value
        elif raw_name == b"date":
            headers["Date"] = value
        else:
            _append_header(headers, name, value)
    return headers, cookies, content_type


class _ProxyHeaders(dict[str, str]):
    """Response fields whose native writer must not invent body framing."""

    def __init__(self, values: Mapping[str, str], omit_length: bool) -> None:
        super().__init__(values)
        self._omit_length = omit_length

    def setdefault(self, key: str, default: str) -> str:
        if key.lower() == "content-length" and self._omit_length:
            return self.get(key, default)
        return super().setdefault(key, default)


class _ProxyResponse(Response):
    """Fixed empty response retaining upstream framing and repeated cookies."""

    def __init__(
        self,
        status: int,
        headers: Mapping[str, str],
        content_type: str | None,
        cookies: Sequence[str],
        *,
        omit_length: bool,
    ) -> None:
        super().__init__(
            b"",
            status_code=status,
            headers=dict(headers),
            content_type=content_type,
        )
        # Response copies its input to a plain dict.  Restore the local mapping
        # so both App._serve_one and Response._write honor forbidden lengths.
        self.headers = _ProxyHeaders(self.headers, omit_length)
        self._cookie_headers.extend(cookies)


class _ProxyStreamingResponse(StreamingResponse):
    """Streaming response with repeated cookies and prompt disconnect checks."""

    def __init__(
        self,
        generator: AsyncIterator[bytes],
        status: int,
        headers: dict[str, str],
        content_type: str | None,
        cookies: Sequence[str],
        timeout: float,
        background: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(
            generator,
            status_code=status,
            headers=headers,
            content_type=content_type or "application/octet-stream",
            background=background,
            disconnect_check_interval=0.1,
            disconnect_on_eof=True,
            disconnect_cleanup_timeout=min(1.0, timeout),
        )
        # The pinned native writer serializes this list as repeated Set-Cookie
        # fields after the ordinary mapping, avoiding comma-joined cookies.
        self._cookie_headers.extend(cookies)


async def _read_response_chunk(
    reader: asyncio.StreamReader, size: int, timeout: float
) -> bytes:
    """Read one response chunk and validate its CRLF terminator."""
    data = await _response_exact(reader, size, timeout)
    if await _response_exact(reader, 2, timeout) != b"\r\n":
        raise _UpstreamError("invalid response chunk terminator")
    return data


async def _iter_length_response(
    reader: asyncio.StreamReader, declared: int | None, cap: int, timeout: float
) -> AsyncIterator[bytes]:
    """Yield a fixed-length upstream response within the byte cap."""
    remaining = declared or 0
    total = 0
    while remaining:
        try:
            data = await asyncio.wait_for(
                reader.read(min(remaining, _READ_SIZE)), timeout=timeout
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise _UpstreamError("panel response read failed") from exc
        if not data:
            raise _UpstreamError("panel response ended early")
        remaining -= len(data)
        total += len(data)
        if total > cap:
            raise _ResponseTooLarge("admin panel response is too large")
        yield data


async def _iter_chunked_response(
    reader: asyncio.StreamReader, cap: int, timeout: float
) -> AsyncIterator[bytes]:
    """Yield a chunked upstream response within the byte cap."""
    total = 0
    while True:
        line = await _response_line(reader, timeout)
        try:
            size = _chunk_size(line.split(b";", 1)[0].strip(), cap)
        except OverflowError:
            raise _ResponseTooLarge("admin panel response is too large") from None
        except ValueError:
            raise _UpstreamError("invalid response chunk size") from None
        if size == 0:
            while True:
                trailer = await _response_line(reader, timeout)
                if trailer in (b"\r\n", b"\n"):
                    return
                if not trailer:
                    raise _UpstreamError("panel response ended in trailers")
        total += size
        if total > cap:
            raise _ResponseTooLarge("admin panel response is too large")
        yield await _read_response_chunk(reader, size, timeout)


async def _iter_eof_response(
    reader: asyncio.StreamReader, cap: int, timeout: float
) -> AsyncIterator[bytes]:
    """Yield an EOF-delimited upstream response within the byte cap."""
    total = 0
    while True:
        try:
            data = await asyncio.wait_for(reader.read(_READ_SIZE), timeout=timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            raise _UpstreamError("panel response read failed") from exc
        if not data:
            return
        total += len(data)
        if total > cap:
            raise _ResponseTooLarge("admin panel response is too large")
        yield data


async def _iter_response_body(
    reader: asyncio.StreamReader,
    kind: str,
    declared: int | None,
    cap: int,
    timeout: float,
) -> AsyncIterator[bytes]:
    """Yield upstream response bytes as they arrive, enforcing the byte cap."""
    if kind == "length":
        async for chunk in _iter_length_response(reader, declared, cap, timeout):
            yield chunk
        return
    if kind == "chunked":
        async for chunk in _iter_chunked_response(reader, cap, timeout):
            yield chunk
        return
    async for chunk in _iter_eof_response(reader, cap, timeout):
        yield chunk


async def _close_writer(writer: asyncio.StreamWriter, timeout: float) -> None:
    """Close an upstream writer without masking the request's outcome."""
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), timeout=timeout)


class _UpstreamOwner:
    """Close an upstream connection exactly once on every response path."""

    def __init__(self, writer: asyncio.StreamWriter, timeout: float) -> None:
        self._writer = writer
        self._timeout = timeout
        self._closed = False
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
        await _close_writer(self._writer, self._timeout)


async def _relay_response(
    reader: asyncio.StreamReader,
    owner: _UpstreamOwner,
    kind: str,
    declared: int | None,
    cap: int,
    timeout: float,
) -> AsyncIterator[bytes]:
    """Relay a response and always release its upstream connection."""
    try:
        async for chunk in _iter_response_body(reader, kind, declared, cap, timeout):
            yield chunk
    except Exception as exc:
        # Raising prevents StreamingResponse from writing a terminating chunk;
        # EOF therefore tells the client that the relayed body is incomplete.
        logger.warning(
            "Gateway admin response ended early", exception=type(exc).__name__
        )
        raise
    finally:
        await owner.close()


def _json_error(status: int, detail: str) -> JSONResponse:
    """Return the proxy's stable JSON error envelope."""
    return JSONResponse({"detail": detail}, status_code=status)


async def drain_rejected_request_body(
    reader: asyncio.StreamReader,
    headers: Mapping[str, str],
    state: Any,
    max_body_size: int,
) -> None:
    """Drain a rejected body within the native byte and time budgets.

    The direct proxy app's ``_serve_one`` calls this after writing a
    proxy-selected error.  A composed ``NativeGatewayApp`` owns the equivalent
    drain in its own connection finalizer.  This starts at
    ``state.pending_chunk_size`` when a chunked 413 rejected a frame,
    then consumes subsequent frames, the zero chunk, and all trailers.  Malformed
    or truncated input ends the best-effort drain without replacing the response.
    """
    budget = _REJECT_DRAIN_FACTOR * max_body_size
    if budget <= 0:
        return
    length = state.content_length
    encodings = headers.get("transfer-encoding", "")
    chunked = encodings.strip().lower() == "chunked"
    try:
        if length is not None:
            remaining = max(0, length - state.bytes_received)
            if 0 < remaining <= budget:
                await asyncio.wait_for(
                    _discard_request_exact(reader, remaining),
                    timeout=_REJECT_DRAIN_TIMEOUT,
                )
        elif chunked:
            await asyncio.wait_for(
                _drain_request_chunks(reader, state.pending_chunk_size or 0, budget),
                timeout=_REJECT_DRAIN_TIMEOUT,
            )
    except (
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        OSError,
        ValueError,
        HTTPException,
    ):
        pass
    finally:
        # Record that this finalizer attempted the pending frame even when
        # the bounded or malformed drain could not consume it.
        state.pending_chunk_size = None


async def _discard_request_exact(reader: asyncio.StreamReader, length: int) -> bool:
    """Discard exactly *length* bytes; return false on premature EOF."""
    remaining = length
    while remaining:
        data = await reader.read(min(_READ_SIZE, remaining))
        if not data:
            return False
        remaining -= len(data)
    return True


async def _drain_request_chunks(
    reader: asyncio.StreamReader, pending_size: int, budget: int
) -> None:
    """Drain rejected chunk framing with the shared bounded parser."""
    await _discard_chunked(reader, pending_size, budget)


def _expect_error(items: Sequence[tuple[str, str]]) -> str | None:
    """Return the public rejection for an unsupported Expect header."""
    expects = _values(items, "expect")
    if expects and not (
        len(expects) == 1 and expects[0].strip().lower() == "100-continue"
    ):
        return "unsupported Expect header"
    if expects:
        # Concurrent interim/final relay needs protocol support beyond this
        # adapter. Refuse rather than deadlock or hide an early auth response.
        return "Expect: 100-continue is not supported"
    return None


class GatewayAdminProxyApp(App):
    """Native app reverse-proxying one loopback ``GatewayAdminHost`` panel.

    Args:
        host: Panel lifecycle owner whose ``ensure_started()`` returns its port.
        port_provider: Explicit loopback port provider, instead of *host*.
        max_bytes: Largest request or response body accepted in either direction.
        timeout: Timeout for each upstream connect, read, or write operation.
        scheme: Public scheme for X-Forwarded-Proto.  ``None`` omits that field;
            inbound forwarding headers are always discarded.

    Raises:
        ValueError: If host/port provider selection or a limit is invalid.

    The app registers only ``/`` and ``/<path:proxy_path>`` catch-all routes.
    It does not register an internal mount.  A parent may use ``App.mount`` or
    dispatch directly with stripped ``path`` and ``raw_path`` values.
    """

    def __init__(
        self,
        host: GatewayAdminHost | None = None,
        *,
        port_provider: Callable[[], int] | None = None,
        max_bytes: int = MAX_PROXY_BYTES,
        timeout: float = PROXY_TIMEOUT,
        scheme: str | None = None,
    ) -> None:
        if (host is None) == (port_provider is None):
            raise ValueError("pass exactly one of host or port_provider")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes <= 0
        ):
            raise ValueError("max_bytes must be a positive integer")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise ValueError("timeout must be positive")
        if scheme is not None:
            scheme = scheme.lower()
            if scheme not in ("http", "https"):
                raise ValueError("scheme must be 'http', 'https', or None")
        super().__init__(max_body_size=max_bytes, read_timeout=float(timeout))
        self._host = host
        self._port_provider = port_provider
        self._max_bytes = max_bytes
        self._timeout = float(timeout)
        self._scheme = scheme
        methods = ["*"]
        route_options = {
            "methods": methods,
            "stream_body": True,
            "disconnect_on_eof": True,
            "disconnect_check_interval": 0.1,
            "disconnect_cleanup_timeout": min(1.0, self._timeout),
        }
        self.route("/", **route_options)(self._proxy)
        self.route("/<path:proxy_path>", **route_options)(self._proxy)

    def _resolve_port(self) -> int:
        """Resolve and validate the loopback upstream port."""
        if self._port_provider is not None:
            port = self._port_provider()
        else:
            assert self._host is not None
            port = self._host.ensure_started()
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise RuntimeError("invalid admin panel port")
        return port

    async def _run_after_hooks(
        self, request: Request, response: Response | StreamingResponse
    ) -> Response | StreamingResponse:
        """Release a proxy stream replaced before the native writer starts it."""
        final = await super()._run_after_hooks(request, response)
        if final is not response and isinstance(response, _ProxyStreamingResponse):
            background = response.background
            if background is not None:
                result = background()
                if inspect.isawaitable(result):
                    await result
        return final

    def _request_error(self, request: Request, exc: _RequestError) -> Response:
        _mark_drain_after_response(request)
        return _json_error(exc.status, exc.detail)

    def _reject_request_body(self, request: Request) -> None:
        _mark_drain_after_response(request)

    def _prepare_proxy_request(
        self, request: Request
    ) -> (
        tuple[str, int | None, bool, bool, bool, bytes, Sequence[tuple[str, str]]]
        | Response
    ):
        """Validate framing and build the upstream request, or return an error."""
        state = _request_state(request)
        body_state = request._body_state
        if body_state is not None and body_state.loaded and not body_state.streaming:
            state["replay_buffered_body"] = True
            state["buffered_body"] = request.body
        items = _header_items(request.headers)
        try:
            method, declared, has_body, chunked = _request_framing(
                request, items, self._max_bytes
            )
            expect_error = _expect_error(items)
            if expect_error is not None:
                self._reject_request_body(request)
                return _json_error(417, expect_error)
            strict_chunked = bool(_values(items, "transfer-encoding")) and chunked
            buffered = state.get("replay_buffered_body", False) or (
                _has_buffered_body_source(request) and request._body_state is None
            )
            if buffered:
                buffered = state.get("buffered_body", request.body)
                if len(buffered) > self._max_bytes:
                    raise _RequestError(413, "request body too large")
                if declared is not None and len(buffered) != declared:
                    raise _RequestError(
                        400, "buffered body does not match Content-Length"
                    )
            target = _request_target(request)
            headers = _request_headers(request, items, declared, chunked, self._scheme)
        except _RequestError as exc:
            return self._request_error(request, exc)
        return method, declared, has_body, chunked, strict_chunked, target, headers

    async def _open_upstream(
        self, request: Request
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | Response:
        """Connect to the loopback panel or return the public 502 response."""
        try:
            port = await asyncio.wait_for(
                asyncio.to_thread(self._resolve_port), timeout=self._timeout
            )
            return await asyncio.wait_for(
                asyncio.open_connection(_LOOPBACK_HOST, port), timeout=self._timeout
            )
        except Exception as exc:
            logger.error(
                "Gateway admin panel is unavailable", exception=type(exc).__name__
            )
            self._reject_request_body(request)
            return _json_error(502, "admin panel unavailable")

    def _upload_error_response(
        self, request: Request, exc: Exception
    ) -> Response | None:
        """Map one upload failure to its public response, if it is handled."""
        if isinstance(exc, _RequestTooLarge):
            self._reject_request_body(request)
            return _json_error(413, "request body too large")
        if isinstance(exc, _IncompleteRequest | asyncio.IncompleteReadError):
            self._reject_request_body(request)
            return _json_error(400, "incomplete request body")
        if isinstance(exc, _RequestError):
            self._reject_request_body(request)
            return _json_error(exc.status, exc.detail)
        if isinstance(exc, HTTPException):
            self._reject_request_body(request)
            if exc.status_code == 413:
                return _json_error(413, "request body too large")
            return None
        if isinstance(exc, _UpstreamError):
            self._reject_request_body(request)
            return _json_error(502, f"admin panel proxy failed: {exc}")
        return None

    async def _upstream_response(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        method: str,
        status: int,
        raw_headers: Sequence[tuple[bytes, bytes]],
    ) -> HttpResponse:
        """Build the fixed or streaming downstream response."""
        kind, response_length = _response_framing(
            raw_headers, method, status, self._max_bytes
        )
        empty = kind == "empty"
        preserve_length = empty and (method == "HEAD" or status == 304)
        response_headers, cookies, content_type = _response_header_data(
            raw_headers, preserve_length=preserve_length
        )
        owner = _UpstreamOwner(writer, self._timeout)
        if empty:
            # No response body will be relayed. Release the upstream before
            # handing off the fixed response so every exit path is covered.
            await owner.close()
            return _ProxyResponse(
                status,
                response_headers,
                content_type,
                cookies,
                omit_length=(
                    status == 204
                    or 100 <= status < 200
                    or (method == "HEAD" or status == 304)
                    and "Content-Length" not in response_headers
                ),
            )

        return _ProxyStreamingResponse(
            _relay_response(
                reader,
                owner,
                kind,
                response_length,
                self._max_bytes,
                self._timeout,
            ),
            status,
            response_headers,
            content_type,
            cookies,
            self._timeout,
            background=owner.close,
        )

    async def _proxy(self, request: Request, proxy_path: str = "") -> HttpResponse:
        """Forward one native request and return a fixed or streaming response."""
        del proxy_path
        prepared = self._prepare_proxy_request(request)
        if isinstance(prepared, Response):
            return prepared
        method, declared, has_body, chunked, strict_chunked, target, headers = prepared
        opened = await self._open_upstream(request)
        if isinstance(opened, Response):
            return opened
        reader, writer = opened

        handed_off = False
        try:
            try:
                await _send_request(
                    request,
                    writer,
                    method=method,
                    target=target,
                    headers=headers,
                    declared=declared,
                    has_body=has_body,
                    chunked=chunked,
                    strict_chunked=strict_chunked,
                    cap=self._max_bytes,
                    timeout=self._timeout,
                )
                _mark_request_body_complete(request)
            except (
                _RequestTooLarge,
                _IncompleteRequest,
                _RequestError,
                HTTPException,
                asyncio.IncompleteReadError,
                _UpstreamError,
            ) as exc:
                response = self._upload_error_response(request, exc)
                if response is not None:
                    return response
                raise

            try:
                status, raw_headers = await _read_final_response_head(
                    reader, self._timeout
                )
                response = await self._upstream_response(
                    writer, reader, method, status, raw_headers
                )
            except _ResponseTooLarge:
                return _json_error(502, "admin panel response is too large")
            except _UpstreamError as exc:
                return _json_error(502, f"admin panel proxy failed: {exc}")
            handed_off = True
            return response
        finally:
            if not handed_off:
                await _close_writer(writer, self._timeout)

    async def _serve_one(
        self,
        method: str,
        path: str,
        raw_path: str,
        qs: str,
        headers: Headers,
        body: bytes,
        client_addr: tuple[str, int],
        writer: asyncio.StreamWriter,
        keep_alive: bool,
        reader: asyncio.StreamReader | None = None,
        *,
        body_source: Any = None,
        body_state: Any = None,
        disconnect_on_eof: bool = False,
        disconnect_check_interval: float = 0.1,
        disconnect_cleanup_timeout: float = 1.0,
    ) -> bool:
        """Drain a rejected direct-app body after its selected response."""
        request_state: dict[str, Any] = {}
        token = _PROXY_CONNECTION_STATE.set(request_state)
        try:
            return await super()._serve_one(
                method,
                path,
                raw_path,
                qs,
                headers,
                body,
                client_addr,
                writer,
                keep_alive,
                reader,
                body_source=body_source,
                body_state=body_state,
                disconnect_on_eof=disconnect_on_eof,
                disconnect_check_interval=disconnect_check_interval,
                disconnect_cleanup_timeout=disconnect_cleanup_timeout,
            )
        finally:
            _PROXY_CONNECTION_STATE.reset(token)
            if (
                body_state is not None
                and reader is not None
                and request_state.get("drain_after_response")
                and not request_state.get("request_body_complete")
            ):
                await drain_rejected_request_body(
                    reader,
                    headers,
                    body_state.state,
                    body_state.max_body_size,
                )


def create_admin_proxy(
    host: GatewayAdminHost | None = None,
    *,
    port_provider: Callable[[], int] | None = None,
    max_bytes: int = MAX_PROXY_BYTES,
    timeout: float = PROXY_TIMEOUT,
    scheme: str | None = None,
) -> App:
    """Create a native admin proxy app for a stripped frontend path.

    Args:
        host: Existing ``GatewayAdminHost``; its listener stays loopback-only.
        port_provider: Explicit loopback port provider, mutually exclusive with
            *host*.  Useful for composition and focused socket tests.
        max_bytes: Request and response body cap; defaults to 64 MiB.
        timeout: Per-operation upstream timeout in seconds.
        scheme: Optional public HTTP scheme used for X-Forwarded-Proto.

    Returns:
        A native ``App`` accepting every HTTP method at ``/`` and below.  The
        caller owns mounting/dispatch and the upstream listener lifecycle.
    """
    return GatewayAdminProxyApp(
        host,
        port_provider=port_provider,
        max_bytes=max_bytes,
        timeout=timeout,
        scheme=scheme,
    )


__all__ = [
    "GatewayAdminProxyApp",
    "create_admin_proxy",
    "drain_rejected_request_body",
]
