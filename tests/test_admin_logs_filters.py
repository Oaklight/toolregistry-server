"""Tests for the principal-aware filters on the built-in ``/api/logs`` routes."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from toolregistry import ExecutionLogEntry, ExecutionStatus, ToolRegistry

from toolregistry_server.admin import AdminServer


def _get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


@pytest.fixture
def panel():
    registry = ToolRegistry()
    log = registry.enable_logging(max_entries=50)
    for tool, status, metadata in (
        ("a-one", ExecutionStatus.SUCCESS, {"key_id": "key_1", "client_id": "bot"}),
        ("a-two", ExecutionStatus.ERROR, {"key_id": "key_2", "client_id": "human"}),
        (
            "a-two",
            ExecutionStatus.ERROR,
            {"key_id": "key_2", "client_id": "human", "outcome": "denied"},
        ),
    ):
        log.add(
            ExecutionLogEntry.create(
                tool_name=tool,
                status=status,
                arguments={},
                duration_ms=1.0,
                metadata=metadata,
            )
        )
    server = AdminServer(registry, port=0)
    info = server.start()
    yield info.url
    server.stop()


def test_entries_carry_a_principal(panel) -> None:
    _, data = _get(f"{panel}/api/logs")
    assert {e["principal"]["label"] for e in data["entries"]} == {"bot", "human"}


def test_filter_by_key_label_and_outcome(panel) -> None:
    _, data = _get(f"{panel}/api/logs?key_label=human&outcome=denied")
    assert data["count"] == 1
    _, stats = _get(f"{panel}/api/logs/stats?key_id=key_2")
    assert stats["total_entries"] == 2
    assert stats["by_key"] == {"human": 2}


def test_bad_filter_is_a_400(panel) -> None:
    status, _ = _get(f"{panel}/api/logs?outcome=nonsense")
    assert status == 400


def test_stats_count_by_outcome(panel) -> None:
    """A denied call has status error; the outcome count must still separate it."""
    _, stats = _get(f"{panel}/api/logs/stats")
    assert stats["by_status"] == {"success": 1, "error": 2}
    assert stats["by_outcome"] == {"ok": 1, "error": 1, "denied": 1}


def test_entries_carry_their_outcome(panel) -> None:
    _, data = _get(f"{panel}/api/logs?outcome=denied")
    assert [e["outcome"] for e in data["entries"]] == ["denied"]


def test_warnings_filter_is_tri_state(panel) -> None:
    _, any_ = _get(f"{panel}/api/logs")
    _, only = _get(f"{panel}/api/logs?has_warnings=true")
    _, none = _get(f"{panel}/api/logs?has_warnings=false")
    assert any_["count"] == 3
    assert only["count"] == 0
    assert none["count"] == 3
    status, _ = _get(f"{panel}/api/logs?has_warnings=maybe")
    assert status == 400
