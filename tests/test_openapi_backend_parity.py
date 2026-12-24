"""Native OpenAPI backend contract matrix.

The gateway no longer has a FastAPI backend to compare against.  These tests
keep the former differential matrix as direct native-server assertions over
real loopback sockets: result shapes, non-finite and core projections, meta
routes, auth, disabled tools and error envelopes.
"""

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import pytest
from pydantic import BaseModel
from toolregistry import ToolRegistry

from toolregistry_server import RouteTable
from toolregistry_server.adapters.openapi.serialisation import encode_tool_result
from toolregistry_server.adapters.openapi.server_app import create_httpserver_app

TOKENS = ["secret"]


@dataclass
class Point:
    x: int
    y: int


@dataclass
class Metric:
    """A dataclass whose Decimal field can be non-finite."""

    label: str
    value: Decimal


class Reading(BaseModel):
    """A Pydantic model whose float field can be non-finite."""

    label: str
    value: float


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


def greet(name: str = "world") -> str:
    """Greet someone."""
    return f"hello {name}"


def point() -> Point:
    """Return a dataclass."""
    return Point(1, 2)


def points() -> list[Point]:
    """Return a list of dataclasses."""
    return [Point(1, 2), Point(3, 4)]


def moment() -> datetime:
    """Return a datetime."""
    return datetime(2026, 10, 23, 12, 0)


def nan_dict() -> dict:
    """Return a mapping with a NaN value."""
    return {"x": float("nan")}


def inf_value() -> float:
    """Return a positive infinity."""
    return float("inf")


def nan_in_list() -> dict:
    """Return a nested list with a NaN value."""
    return {"a": [1.0, float("nan")]}


def decimal_nan() -> Decimal:
    """Return a non-finite Decimal."""
    return Decimal("NaN")


def decimal_finite() -> Decimal:
    """Return a finite Decimal, encoded as a string."""
    return Decimal("1.5")


def decimal_neg_inf() -> Decimal:
    """Return a negative infinity Decimal."""
    return Decimal("-Infinity")


def dataclass_neg_inf() -> Metric:
    """Return a dataclass carrying a negative-infinity Decimal."""
    return Metric("temp", Decimal("-Infinity"))


def model_nan() -> Reading:
    """Return a Pydantic model carrying a NaN float."""
    return Reading(label="temp", value=float("nan"))


def blob() -> bytes:
    """Return bytes, which core encodes as base64."""
    return b"hello"


def unordered() -> set:
    """Return a set, which core orders by ``repr``."""
    return {"b", "a"}


def boom() -> str:
    """Always raise."""
    raise RuntimeError("exploded")


def unserialisable():
    """Return a value neither encoder can project to JSON."""
    return object()


def _reject_json_constant(value: str) -> None:
    """Fail when ``json.loads`` meets a non-standard constant."""
    raise AssertionError(f"non-standard JSON constant: {value}")


def build_table() -> RouteTable:
    registry = ToolRegistry()
    for tool in (
        add,
        greet,
        point,
        points,
        moment,
        nan_dict,
        inf_value,
        nan_in_list,
        decimal_nan,
        decimal_finite,
        decimal_neg_inf,
        dataclass_neg_inf,
        model_nan,
        blob,
        unordered,
        boom,
        unserialisable,
    ):
        registry.register(tool)
    table = RouteTable(registry)
    table.refresh_all()
    return table


def _wait_for_port(get_port, timeout: float = 5.0) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        port = get_port()
        if port:
            return port
        time.sleep(0.05)
    raise RuntimeError("server did not start")


@pytest.fixture(scope="module")
def table() -> RouteTable:
    return build_table()


@pytest.fixture(scope="module")
def base(table):
    app = create_httpserver_app(table)
    thread = threading.Thread(
        target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
    )
    thread.start()
    port = _wait_for_port(lambda: app.port)
    yield f"http://127.0.0.1:{port}"
    app.shutdown()


def request(base: str, path: str, payload=..., headers=None):
    """Return ``(status, headers, body)`` for a GET or POST."""
    if payload is ...:
        req = urllib.request.Request(base + path, headers=headers or {})
    else:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, _lower(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, _lower(error.headers), error.read()


def _lower(headers) -> dict:
    return {key.lower(): value for key, value in headers.items()}


def call(base, path, payload=..., headers=None, *, compare_body=True):
    """Request one native route and return ``(status, body)``."""
    status, response_headers, body = request(base, path, payload, headers)
    assert status is not None
    return status, body


class TestToolRoutes:
    def test_valid_call(self, base, table):
        _, body = call(base, table.get_route("add").path, {"a": 2, "b": 3})
        assert json.loads(body) == 5

    def test_default_argument(self, base, table):
        call(base, table.get_route("greet").path, {})

    def test_unknown_keys_are_dropped(self, base, table):
        _, body = call(
            base, table.get_route("add").path, {"a": 1, "b": 2, "junk": True}
        )
        assert json.loads(body) == 3

    def test_missing_required_field(self, base, table):
        status, _ = call(base, table.get_route("add").path, {"a": 1})
        assert status == 422

    @pytest.mark.parametrize("payload", [[], "text", 123, True], ids=str)
    def test_non_object_body(self, base, table, payload):
        status, _ = call(base, table.get_route("add").path, payload)
        assert status == 422

    def test_bad_argument_type(self, base, table):
        status, _ = call(base, table.get_route("add").path, {"a": "x", "b": 1})
        assert status == 422

    def test_tool_exception(self, base, table):
        status, body = call(base, table.get_route("boom").path, {})
        assert status == 500
        detail = json.loads(body)["detail"]
        assert detail == "Tool 'boom' execution failed"
        assert "exploded" not in detail

    def test_unserialisable_result(self, base, table):
        status, body = call(base, table.get_route("unserialisable").path, {})
        assert status == 500
        assert json.loads(body) == {
            "detail": "Tool 'unserialisable' result is not serialisable"
        }

    @pytest.mark.parametrize(
        ("tool_name", "expected"),
        [
            ("nan_dict", {"x": None}),
            ("inf_value", None),
            ("nan_in_list", {"a": [1.0, None]}),
            ("decimal_nan", None),
            ("decimal_finite", "1.5"),
            ("decimal_neg_inf", None),
            ("dataclass_neg_inf", {"label": "temp", "value": None}),
            ("model_nan", {"label": "temp", "value": None}),
        ],
    )
    def test_non_finite_results_are_strict_json(self, base, table, tool_name, expected):
        """Non-finite values project to null (#130, #135)."""
        status, body = call(base, table.get_route(tool_name).path, {})
        assert status == 200
        text = body.decode("utf-8")
        assert "NaN" not in text
        assert "Infinity" not in text
        assert json.loads(text, parse_constant=_reject_json_constant) == expected

    @pytest.mark.parametrize(
        ("tool_name", "expected"),
        [("blob", "aGVsbG8="), ("unordered", ["a", "b"])],
    )
    def test_core_projections_agree(self, base, table, tool_name, expected):
        """``bytes`` and sets use core's projection."""
        status, body = call(base, table.get_route(tool_name).path, {})
        assert status == 200
        assert json.loads(body) == expected

    def test_tool_response_content_type(self, base, table):
        _, headers, _ = request(base, table.get_route("add").path, {"a": 1, "b": 2})
        assert headers["content-type"] == "application/json; charset=utf-8"

    def test_unknown_path(self, base):
        status, body = call(base, "/nope")
        assert status == 404
        assert json.loads(body) == {"detail": "Not Found"}

    def test_wrong_method(self, base):
        status, body = call(base, "/tools", {"unexpected": True})
        assert status == 405
        assert json.loads(body) == {"detail": "Method Not Allowed"}


class TestResultShapes:
    @pytest.mark.parametrize(
        ("tool", "expected"),
        [
            ("point", {"x": 1, "y": 2}),
            ("points", [{"x": 1, "y": 2}, {"x": 3, "y": 4}]),
            ("moment", "2026-10-23T12:00:00"),
        ],
    )
    def test_results_match(self, base, table, tool, expected):
        status, body = call(base, table.get_route(tool).path, {})
        assert status == 200
        assert json.loads(body) == expected


class TestToolResultEncoding:
    """The shared encoder keeps the wire contract strict."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ({"x": float("nan")}, {"x": None}),
            (float("inf"), None),
            ([1.0, float("-inf")], [1.0, None]),
            (Decimal("NaN"), None),
            (Decimal("sNaN"), None),
            (Decimal("-Infinity"), None),
            (Decimal("1.5"), "1.5"),
            (b"hello", "aGVsbG8="),
            ({"b", "a"}, ["a", "b"]),
        ],
    )
    def test_non_finite_and_core_projections(self, value, expected):
        text = encode_tool_result(value)
        assert "NaN" not in text
        assert "Infinity" not in text
        assert json.loads(text, parse_constant=_reject_json_constant) == expected

    def test_nested_containers_are_walked(self):
        text = encode_tool_result(
            {
                "a": [float("nan"), {"b": Decimal("Infinity")}],
                "c": (float("-inf"),),
            }
        )
        assert json.loads(text, parse_constant=_reject_json_constant) == {
            "a": [None, {"b": None}],
            "c": [None],
        }

    def test_non_finite_inside_dataclass_and_model(self):
        text = encode_tool_result(
            {
                "metric": Metric("temp", Decimal("-Infinity")),
                "reading": Reading(label="temp", value=float("nan")),
            }
        )
        assert "NaN" not in text
        assert "Infinity" not in text
        assert json.loads(text, parse_constant=_reject_json_constant) == {
            "metric": {"label": "temp", "value": None},
            "reading": {"label": "temp", "value": None},
        }

    def test_shared_values_that_are_not_cyclic_survive(self):
        shared = [float("nan")]
        text = encode_tool_result({"a": shared, "b": shared})
        assert json.loads(text) == {"a": [None], "b": [None]}

    def test_cycles_raise_value_error(self):
        cyclic: dict = {}
        cyclic["self"] = cyclic
        with pytest.raises(ValueError, match="Circular reference detected"):
            encode_tool_result(cyclic)


class TestMetaRoutes:
    def test_tools_listing(self, base):
        status, body = call(base, "/tools")
        assert status == 200
        assert {tool["name"] for tool in json.loads(body)["tools"]} >= {"add", "greet"}

    def test_tools_conditional_get(self, base):
        status, headers, _ = request(base, "/tools")
        assert status == 200
        etag = headers["etag"]
        assert etag
        again, _, _ = request(base, "/tools", headers={"If-None-Match": etag})
        assert again == 304

    def test_openapi_document(self, base):
        status, body = call(base, "/openapi.json")
        assert status == 200
        assert json.loads(body)["openapi"] == "3.1.0"

    def test_openapi_conditional_get(self, base):
        _, headers, _ = request(base, "/openapi.json")
        etag = headers["etag"]
        assert etag
        again, _, _ = request(base, "/openapi.json", headers={"If-None-Match": etag})
        assert again == 304

    def test_docs_page(self, base):
        status, headers, _ = request(base, "/docs")
        assert status == 200
        assert "text/html" in headers["content-type"]

    def test_redoc_page(self, base):
        status, headers, body = request(base, "/redoc")
        assert status == 200
        assert "text/html" in headers["content-type"]
        assert b'spec-url="/openapi.json"' in body


class TestDisabledTool:
    def test_disabled_tool_is_a_503(self, base, table):
        route = table.get_route("greet")
        table.disable("greet", reason="native contract test")
        try:
            status, body = call(base, route.path, {})
            assert status == 503
            assert "disabled" in json.loads(body)["detail"]
        finally:
            table.enable("greet")


class TestAuth:
    @pytest.fixture(scope="class")
    def secured(self, table):
        app = create_httpserver_app(table, tokens=TOKENS)
        thread = threading.Thread(
            target=app.run, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True
        )
        thread.start()
        port = _wait_for_port(lambda: app.port)
        yield f"http://127.0.0.1:{port}"
        app.shutdown()

    def test_missing_token(self, secured):
        status, headers, body = request(secured, "/tools")
        assert status == 401
        assert json.loads(body) == {"detail": "Not authenticated"}
        assert headers["www-authenticate"] == "Bearer"

    def test_wrong_token(self, secured):
        status, _, body = request(
            secured, "/tools", headers={"Authorization": "Bearer nope"}
        )
        assert status == 401
        assert json.loads(body) == {"detail": "Invalid authentication token"}

    def test_valid_token(self, secured):
        status, _, _ = request(
            secured, "/tools", headers={"Authorization": "Bearer secret"}
        )
        assert status == 200
