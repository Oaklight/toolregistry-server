"""The skills routes degrade cleanly on a core without Agent Skills."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest
from toolregistry import ToolRegistry

from toolregistry_server.admin import AdminServer


class _NoSkillsRegistry(ToolRegistry):
    """A registry that looks like a core release without skills."""

    @property
    def skill_status(self):  # type: ignore[override]
        raise AttributeError("skill_status")


def _get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


@pytest.fixture
def panel():
    server = AdminServer(_NoSkillsRegistry(), port=0)
    info = server.start()
    yield info.url
    server.stop()


def test_listing_is_empty_and_marked_unavailable(panel) -> None:
    status, data = _get(f"{panel}/api/skills")
    assert status == 200
    assert data["skills"] == []
    assert data["available"] is False


@pytest.mark.parametrize(
    "path", ["/api/skills/alpha", "/api/skills/alpha/resources/a.txt"]
)
def test_per_skill_routes_answer_404(panel, path) -> None:
    status, _ = _get(panel + path)
    assert status == 404


def test_importing_the_admin_module_needs_no_skills() -> None:
    import toolregistry_server.admin.handlers as handlers

    assert handlers._skills_supported(_NoSkillsRegistry()) is False
