"""Admin API and UI tests for managed environment lifecycle (V7).

Lifecycle tests drive a real :class:`EnvironmentLifecycle` through the admin
HTTP server.  Provisioning uses an offline in-process wheelhouse so the suite
needs no package index.  Tests assert the durable lifecycle state, actionable
error mapping (including ``LifecycleAdapterError.committed=True``), preserved
admin protections, the absence of target-package host imports, and the shell
asset wiring.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest
from toolregistry import ToolRegistry

from toolregistry_server.admin import AdminServer
from toolregistry_server.admin.environments import _lifecycle_error_response
from toolregistry_server.admin.static import read_asset
from toolregistry_server.environments import (
    AdmissionStoppedError,
    BindingNotFoundError,
    EnvironmentLifecycle,
    GenerationNotActiveError,
    GenerationQuarantinedError,
    LifecycleAdapterError,
    RevisionConflictError,
    StateOwnershipError,
)

TOKEN = "env-admin-token"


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
    files_map = {
        f"{name}.py": code,
        f"{dist_info}/METADATA": "\n".join(metadata_lines) + "\n",
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\n"
            "Generator: tests\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ),
    }
    record = "".join(f"{path},,\n" for path in files_map) + f"{dist_info}/RECORD,,\n"
    files_map[f"{dist_info}/RECORD"] = record
    target = wheelhouse / filename
    with zipfile.ZipFile(target, "w") as archive:
        for relative, content in files_map.items():
            archive.writestr(relative, content)
    return target


@pytest.fixture(scope="module")
def wheelhouse(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("v7-wheelhouse")
    _make_wheel(root, "dep", "1.0", code="VERSION = '1.0'\n")
    _make_wheel(root, "dep", "2.0", code="VERSION = '2.0'\n")
    _make_wheel(
        root,
        "left",
        "1.0",
        requires=("dep==1.0",),
        code="import dep\nDEP_VERSION = dep.VERSION\n",
    )
    _make_wheel(
        root,
        "right",
        "1.0",
        requires=("dep==2.0",),
        code="import dep\nDEP_VERSION = dep.VERSION\n",
    )
    return root


def _request(
    url: str,
    method: str = "GET",
    data: dict | None = None,
    *,
    token: str | None = TOKEN,
    headers: dict[str, str] | None = None,
    content_type: str | None = "application/json",
) -> tuple[int, dict, dict[str, str]]:
    all_headers: dict[str, str] = {}
    if content_type is not None:
        all_headers["Content-Type"] = content_type
    if token is not None:
        all_headers["Authorization"] = f"Bearer {token}"
    if headers:
        all_headers.update(headers)
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers=all_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
            payload = json.loads(raw.decode()) if raw else {}
            return response.status, payload, dict(response.headers)
    except urllib.error.HTTPError as error:
        raw = error.read()
        payload = json.loads(raw.decode()) if raw else {}
        return error.code, payload, dict(error.headers)


def _start(lifecycle: EnvironmentLifecycle | None, *, token: str | None = TOKEN):
    admin = AdminServer(
        ToolRegistry(),
        port=0,
        auth_token=token,
        environment_lifecycle=lifecycle,
    )
    info = admin.start()
    time.sleep(0.05)
    return admin, info


def _stop(admin: AdminServer, lifecycle: EnvironmentLifecycle | None) -> None:
    admin.stop()
    if lifecycle is not None:
        lifecycle.close()


def _stage_empty(url: str, env: str, gen: str) -> dict:
    status, body, _ = _request(
        f"{url}/api/environments/stage",
        method="POST",
        data={"environment_id": env, "generation_id": gen},
    )
    assert status == 200, body
    return body


def _binding(
    tool_id: str = "tool-a", source_id: str = "src-a", module: str = "pkg_mod"
):
    return {
        "tool_id": tool_id,
        "source_id": source_id,
        "module": module,
        "qualname": "run",
        "schema": {"type": "object"},
    }


def _commit(
    url: str,
    env: str,
    gen: str,
    *,
    bindings: list[dict] | None = None,
    expected_generation: str | None,
    expected_revision: int | None = None,
) -> tuple[int, dict]:
    payload: dict = {
        "generation_id": gen,
        "bindings": bindings if bindings is not None else [_binding()],
        "expected_generation": expected_generation,
    }
    if expected_revision is not None:
        payload["expected_revision"] = expected_revision
    status, body, _ = _request(
        f"{url}/api/environments/{env}/commit", method="POST", data=payload
    )
    return status, body


class TestUnboundAndExistingAdmin:
    """Without a lifecycle the panel reports diagnostics and keeps old routes."""

    def test_unbound_diagnostics_and_existing_admin_routes(
        self, tmp_path: Path
    ) -> None:
        admin, info = _start(None)
        try:
            status, body, _ = _request(f"{info.url}/api/environments")
            assert status == 200
            assert body["available"] is False
            assert body["error"] == "environment_lifecycle_unbound"
            assert "EnvironmentLifecycle" in body["hint"]

            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a"},
            )
            assert status == 503
            assert body["error"] == "environment_lifecycle_unbound"
            assert "hint" in body

            for path in (
                "/api/environments/packages",
                "/api/environments/sources",
                "/api/environments/tools",
                "/api/environments/revisions",
                "/api/environments/recovery",
                "/api/environments/env-a",
            ):
                status, body, _ = _request(f"{info.url}{path}")
                assert status == 503, (path, body)
                assert body["error"] == "environment_lifecycle_unbound"

            # Existing admin endpoints keep working unchanged.
            status, body, _ = _request(f"{info.url}/api/tools")
            assert status == 200
            status, body, _ = _request(f"{info.url}/api/sources")
            assert status == 200
            status, body, _ = _request(f"{info.url}/api/info")
            assert status == 200
        finally:
            _stop(admin, None)


class TestEnvironmentDiagnostics:
    """Staged packages, probes, bindings, sources, tools and revisions."""

    def test_stage_inspect_commit_and_tool_source_separation(
        self, tmp_path: Path, wheelhouse: Path
    ) -> None:
        lifecycle = EnvironmentLifecycle(tmp_path / "envs")
        admin, info = _start(lifecycle)

        class NoHostImport:
            def __init__(self) -> None:
                self.seen: list[str] = []

            def find_spec(self, fullname, path=None, target=None):
                if fullname == "v7_poison_pkg" or fullname.startswith("v7_poison_pkg."):
                    self.seen.append(fullname)
                    raise AssertionError(f"host imported target module {fullname}")
                return None

        guard = NoHostImport()
        sys.meta_path.insert(0, guard)
        try:
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={
                    "environment_id": "env-a",
                    "generation_id": "gen-1",
                    "requirements": ["left"],
                    "find_links": [str(wheelhouse)],
                    "offline": True,
                    "probe_imports": ["left", "dep"],
                },
            )
            assert status == 200, body
            assert body["staged"]["environment_id"] == "env-a"
            assert body["staged"]["generation_id"] == "gen-1"
            inventory = {
                item["name"]: item["version"] for item in body["staged"]["inventory"]
            }
            assert inventory["left"] == "1.0"
            assert inventory["dep"] == "1.0"
            assert body["environment"]["status"] == "staged"
            gen = body["environment"]["generations"][0]
            assert gen["status"] == "staged"
            assert gen["probe"]["ok"] is True
            assert all(item["ok"] for item in gen["probe"]["imports"])
            assert gen["requirements"] == ["left"]
            assert gen["offline"] is True
            assert gen["manifest_error"] is None
            assert gen["runtime"]["interpreter_exists"] is True
            assert gen["runtime"]["venv_exists"] is True

            status, overview, _ = _request(f"{info.url}/api/environments")
            assert status == 200, overview
            assert overview["available"] is True
            assert overview["active_revision"] is None
            assert overview["lifecycle"]["adapter"]["bound"] is False
            assert overview["lifecycle"]["execution"]["wired"] is False
            diag_codes = {item["code"] for item in overview["diagnostics"]}
            assert "adapter_unbound" in diag_codes
            assert "execution_unbound" in diag_codes
            assert overview["recovery_report"]["replayed"] is False
            assert [item["environment_id"] for item in overview["environments"]] == [
                "env-a"
            ]
            assert {item["name"] for item in overview["packages"]} >= {"dep", "left"}
            assert overview["sources"] == []
            assert overview["tools"] == []
            assert overview["revisions"] == []
            assert "stage" in overview["capabilities"]
            assert "gc_collect" in overview["capabilities"]

            status, packages, _ = _request(f"{info.url}/api/environments/packages")
            assert status == 200
            names = {item["name"] for item in packages["packages"]}
            assert {"dep", "left"} <= names
            assert packages["generations"][0]["generation_id"] == "gen-1"
            assert packages["generations"][0]["probe"]["ok"] is True

            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1"
            )
            assert status == 200, body
            assert body["generation"]["generation_id"] == "gen-1"
            assert body["drain"]["status"] == "staged"
            assert body["bindings"] == []

            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/drain"
            )
            assert status == 200
            assert body["waited"] is False
            assert body["drain"]["active_leases"] == 0
            assert body["drain"]["status"] == "staged"

            bindings = [_binding(module="v7_poison_pkg", source_id="src-a")]
            status, committed = _commit(
                info.url,
                "env-a",
                "gen-1",
                bindings=bindings,
                expected_generation=None,
            )
            assert status == 200, committed
            assert committed["revision"]["revision_id"] == 1
            assert committed["revision"]["kind"] == "commit"
            assert committed["environment"]["status"] == "installed"
            assert committed["environment"]["active_generation"] == "gen-1"

            status, tools, _ = _request(f"{info.url}/api/environments/tools")
            assert status == 200, tools
            assert tools["active_revision"] == 1
            assert tools["count"] == 1
            tool = tools["tools"][0]
            assert tool["tool_id"] == "tool-a"
            assert tool["source_id"] == "src-a"
            assert tool["module"] == "v7_poison_pkg"
            assert tool["environment_id"] == "env-a"
            assert tool["generation_id"] == "gen-1"
            assert tool["schema"] == {"type": "object"}
            assert tool["execution_wired"] is False
            assert "execution_unbound" in {item["code"] for item in tool["diagnostics"]}

            status, sources, _ = _request(f"{info.url}/api/environments/sources")
            assert status == 200, sources
            assert sources["count"] == 1
            source = sources["sources"][0]
            assert source["source_id"] == "src-a"
            assert source["module"] == "v7_poison_pkg"
            assert source["qualname"] == "run"
            assert source["tool_ids"] == ["tool-a"]
            assert source["execution_wired"] is False
            assert source["generation_status"] == "active"

            status, revisions, _ = _request(f"{info.url}/api/environments/revisions")
            assert status == 200
            assert revisions["active_revision"] == 1
            assert revisions["count"] == 1
            assert revisions["revisions"][0]["kind"] == "commit"
            status, rev, _ = _request(f"{info.url}/api/environments/revisions/1")
            assert status == 200
            assert rev["revision"]["revision_id"] == 1
            revision_bindings = rev["revision"]["environments"][0]["bindings"]
            assert revision_bindings[0]["tool_id"] == "tool-a"
            status, missing, _ = _request(f"{info.url}/api/environments/revisions/99")
            assert status == 404
            assert missing["error"] == "revision_not_found"

            status, env, _ = _request(f"{info.url}/api/environments/env-a")
            assert status == 200
            assert env["environment"]["active_snapshot"]["inventory"]
            assert env["environment"]["active_leases"] == 0
            assert env["sources"][0]["source_id"] == "src-a"
            assert env["tools"][0]["tool_id"] == "tool-a"

            status, recovery, _ = _request(f"{info.url}/api/environments/recovery")
            assert status == 200
            assert recovery["recovery_report"]["replayed"] is False

            assert guard.seen == [], "admin imported a target-package module in host"
        finally:
            sys.meta_path.remove(guard)
            _stop(admin, lifecycle)


class TestProvisioningErrorsAndConflict:
    """Invalid requests, probe/install failures, CAS conflicts and hints."""

    def test_errors_keep_active_revision_and_map_actionably(
        self, tmp_path: Path, wheelhouse: Path
    ) -> None:
        lifecycle = EnvironmentLifecycle(tmp_path / "envs")
        admin, info = _start(lifecycle)
        try:
            _stage_empty(info.url, "env-a", "gen-1")
            status, committed = _commit(
                info.url,
                "env-a",
                "gen-1",
                bindings=[],
                expected_generation=None,
            )
            assert status == 200, committed
            assert committed["revision"]["revision_id"] == 1

            # Invalid offline provisioning request (index URL forbidden).
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={
                    "environment_id": "env-a",
                    "generation_id": "bad",
                    "offline": True,
                    "index_url": "https://example.invalid/simple",
                },
            )
            assert status == 400
            assert body["error"] == "invalid_provisioning_request"
            assert body["hint"]

            # Unknown provisioning field is rejected, not ignored.
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a", "not_a_field": 1},
            )
            assert status == 400
            assert body["error"] == "invalid_provisioning_request"
            assert "not_a_field" in body["message"]

            # Probe failure in target: 422, diagnostic hint, cleaned staging dir.
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={
                    "environment_id": "env-a",
                    "generation_id": "probe-fail",
                    "probe_imports": ["v7_missing_module_xyz"],
                },
            )
            assert status == 422, body
            assert body["error"] == "probe_failed"
            assert "probe" in body["hint"].lower()
            assert not lifecycle.store.generation_dir("env-a", "probe-fail").exists()

            # Installer conflict failure: 422 with resolver evidence, active intact.
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/upgrade",
                method="POST",
                data={
                    "generation_id": "conflict",
                    "requirements": ["left", "right"],
                    "find_links": [str(wheelhouse)],
                    "offline": True,
                    "bindings": [],
                    "expected_generation": "gen-1",
                    "expected_revision": 1,
                },
            )
            assert status == 422, body
            assert body["error"] == "installation_failed"
            assert body["details"]["resolver"]
            assert body["details"]["returncode"] != 0
            assert (
                "dep" in (body["details"]["stderr"] + body["message"]).lower()
                or (body["details"]["stdout"])
            )

            status, overview, _ = _request(f"{info.url}/api/environments")
            assert overview["active_revision"] == 1
            assert overview["environments"][0]["active_generation"] == "gen-1"
            assert overview["environments"][0]["generations"] == [
                overview["environments"][0]["generations"][0]
            ]

            # CAS conflict on a freshly staged generation leaves state intact.
            _stage_empty(info.url, "env-a", "gen-2")
            status, body = _commit(
                info.url,
                "env-a",
                "gen-2",
                bindings=[],
                expected_generation=None,
            )
            assert status == 409, body
            assert body["error"] == "revision_conflict"
            assert body["details"]["current_generation"] == "gen-1"
            assert body["details"]["expected_generation"] is None
            assert body["details"]["current_revision"] == 1
            assert "reload" in body["hint"].lower()
            status, overview, _ = _request(f"{info.url}/api/environments")
            assert overview["active_revision"] == 1

            # Missing CAS field is a 400 with an actionable hint.
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/rollback",
                method="POST",
                data={},
            )
            assert status == 400
            assert body["error"] == "invalid_request"
            assert "expected_generation" in body["message"]

            # Invalid binding field is mapped to 400 with context.
            status, body = _commit(
                info.url,
                "env-a",
                "gen-2",
                bindings=[{"tool_id": "tool-x", "module": "m"}],
                expected_generation="gen-1",
            )
            assert status == 400
            assert body["error"] == "invalid_binding"
            assert body["message"].startswith("bindings[0]:")
        finally:
            _stop(admin, lifecycle)


class TestDrainRollbackQuarantineUninstallGc:
    """Drain observation, rollback, quarantine, uninstall and GC actions."""

    def test_lifecycle_actions_end_to_end(self, tmp_path: Path) -> None:
        lifecycle = EnvironmentLifecycle(tmp_path / "envs")
        admin, info = _start(lifecycle)
        try:
            _stage_empty(info.url, "env-a", "gen-1")
            status, body = _commit(
                info.url,
                "env-a",
                "gen-1",
                bindings=[_binding()],
                expected_generation=None,
            )
            assert status == 200, body

            lease = lifecycle.acquire_lease("env-a")
            _stage_empty(info.url, "env-a", "gen-2")
            status, body = _commit(
                info.url,
                "env-a",
                "gen-2",
                bindings=[_binding()],
                expected_generation="gen-1",
                expected_revision=1,
            )
            assert status == 200, body
            assert body["revision"]["kind"] == "commit"
            assert body["revision"]["previous_generation_id"] == "gen-1"
            assert body["environment"]["active_generation"] == "gen-2"
            gen1 = next(
                item
                for item in body["environment"]["generations"]
                if item["generation_id"] == "gen-1"
            )
            assert gen1["status"] == "draining"
            assert gen1["active_leases"] == 1
            assert "gen-1" in body["environment"]["rollback_pins"]

            status, drain, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/drain"
            )
            assert status == 200
            assert drain["drain"]["status"] == "draining"
            assert drain["drain"]["active_leases"] == 1
            assert drain["drain"]["drained"] is False

            status, drain, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/drain?wait=0.05"
            )
            assert status == 200
            assert drain["waited"] is True
            assert drain["observed_drained"] is False
            assert drain["drain"]["active_leases"] == 1
            assert not lease.released
            lease.release()

            status, drain, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/drain?wait=1"
            )
            assert status == 200
            assert drain["observed_drained"] is True
            assert drain["drain"]["status"] == "retired"
            assert drain["drain"]["drained"] is True

            status, bad_wait, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/drain?wait=-1"
            )
            assert status == 400
            assert bad_wait["error"] == "invalid_request"

            # Rollback to retained gen-1 while gen-2 becomes a new pin.
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/rollback",
                method="POST",
                data={
                    "expected_generation": "gen-2",
                    "expected_revision": 2,
                    "target_generation": "gen-1",
                },
            )
            assert status == 200, body
            assert body["revision"]["kind"] == "rollback"
            assert body["revision"]["generation_id"] == "gen-1"
            assert body["revision"]["republished_from"] == 1
            assert body["environment"]["active_generation"] == "gen-1"
            assert body["environment"]["rollback_pins"] == ["gen-2"]

            # Quarantine active generation, verify diagnostics, then clear.
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/quarantine",
                method="POST",
                data={"reason": "operator uncertainty"},
            )
            assert status == 200, body
            assert body["generation"]["status"] == "quarantined"
            assert body["generation"]["quarantine_reason"] == "operator uncertainty"
            assert "generation_quarantined" in {
                item["code"] for item in body["generation"]["diagnostics"]
            }
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/quarantine",
                method="POST",
                data={},
            )
            assert status == 400
            assert body["error"] == "invalid_request"
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/clear-quarantine",
                method="POST",
                data={},
            )
            assert status == 200, body
            assert body["generation"]["status"] == "active"
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/generations/gen-1/clear-quarantine",
                method="POST",
                data={},
            )
            assert status == 409
            assert body["error"] == "generation_state_error"

            # Uninstall stops admission, is idempotent, clears rollback pins.
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/uninstall",
                method="POST",
                data={"expected_generation": "gen-1", "expected_revision": 3},
            )
            assert status == 200, body
            assert body["revision"]["kind"] == "uninstall"
            assert body["revision"]["previous_generation_id"] == "gen-1"
            assert body["environment"]["status"] == "uninstalled"
            assert body["environment"]["active_generation"] is None
            assert body["environment"]["bindings"] == []
            assert body["environment"]["rollback_pins"] == []
            status, body, _ = _request(
                f"{info.url}/api/environments/env-a/uninstall",
                method="POST",
                data={"expected_generation": None, "expected_revision": 4},
            )
            assert status == 200, body
            assert body["revision"]["revision_id"] == 4

            # GC dry run reports candidates and deletes nothing.
            gen1_dir = lifecycle.store.generation_dir("env-a", "gen-1")
            gen2_dir = lifecycle.store.generation_dir("env-a", "gen-2")
            status, dry, _ = _request(
                f"{info.url}/api/environments/gc",
                method="POST",
                data={"dry_run": True},
            )
            assert status == 200, dry
            assert dry["dry_run"] is True
            assert dry["collect"] is False
            collected = {
                (item["environment_id"], item["generation_id"])
                for item in dry["result"]["collected"]
            }
            assert ("env-a", "gen-1") in collected
            assert ("env-a", "gen-2") in collected
            assert gen1_dir.exists()
            assert gen2_dir.exists()

            status, collected_body, _ = _request(
                f"{info.url}/api/environments/gc",
                method="POST",
                data={"dry_run": False},
            )
            assert status == 200, collected_body
            assert collected_body["dry_run"] is False
            assert collected_body["collect"] is True
            assert not gen1_dir.exists()
            assert not gen2_dir.exists()
            status, overview, _ = _request(f"{info.url}/api/environments")
            assert overview["environments"] == []
            assert overview["active_revision"] == 4

            status, bad_gc, _ = _request(
                f"{info.url}/api/environments/gc",
                method="POST",
                data={"dry_run": "yes"},
            )
            assert status == 400
            assert bad_gc["error"] == "invalid_request"
        finally:
            _stop(admin, lifecycle)


class FailingAdapter:
    """Raises on revision sync after the durable transaction has committed."""

    def apply_revision(self, revision, previous, *, reason: str) -> None:
        raise RuntimeError(f"adapter down during {reason}")


class TestAdapterFailureHonesty:
    """LifecycleAdapterError.committed=True must not look like a rollback."""

    def test_committed_adapter_error_reports_true_and_state_is_committed(
        self, tmp_path: Path
    ) -> None:
        lifecycle = EnvironmentLifecycle(tmp_path / "envs", adapter=FailingAdapter())
        admin, info = _start(lifecycle)
        try:
            _stage_empty(info.url, "env-a", "gen-1")
            status, body = _commit(
                info.url,
                "env-a",
                "gen-1",
                bindings=[_binding()],
                expected_generation=None,
            )
            assert status == 502, body
            assert body["error"] == "lifecycle_adapter_error"
            assert body["committed"] is True
            assert body["details"]["committed"] is True
            assert body["revision_id"] == 1
            assert body["reason"] == "commit"
            assert "committed successfully" in body["hint"]

            # The durable revision committed even though the adapter failed.
            status, overview, _ = _request(f"{info.url}/api/environments")
            assert status == 200
            assert overview["active_revision"] == 1
            assert overview["environments"][0]["active_generation"] == "gen-1"
            assert overview["tools"][0]["tool_id"] == "tool-a"
        finally:
            _stop(admin, lifecycle)


class TestAdminProtections:
    """Auth, CSRF/same-origin, Host and local-command refusal still apply."""

    def test_security_protections_and_unauthenticated_provisioning(
        self, tmp_path: Path
    ) -> None:
        lifecycle = EnvironmentLifecycle(tmp_path / "envs")
        admin, info = _start(lifecycle)
        try:
            status, body, _ = _request(f"{info.url}/api/environments", token=None)
            assert status == 401

            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a"},
                token=None,
            )
            assert status == 401

            # Cross-origin POST is refused even with a valid token.
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a"},
                headers={"Origin": "https://evil.example"},
            )
            assert status == 403
            assert body["message"] == "Cross-origin request rejected"

            # Cross-site metadata header is refused.
            status, body, _ = _request(
                f"{info.url}/api/environments/gc",
                method="POST",
                data={"dry_run": True},
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            assert status == 403

            # Non-JSON media type is refused before the handler runs.
            status, body, _ = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a"},
                content_type="text/plain",
            )
            assert status == 415

            # Forged Host is refused.
            status, body, _ = _request(
                f"{info.url}/api/environments",
                headers={"Host": f"rebind.attacker:{info.port}"},
            )
            assert status == 421
            assert body["error"] == "Misdirected Request"

            # Same-origin request reaches the handler and maps invalid input.
            status, body, headers = _request(
                f"{info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a", "resolver": "bogus"},
                headers={"Origin": info.url},
            )
            assert status == 400
            assert body["error"] == "invalid_provisioning_request"
            assert headers.get("X-Frame-Options") == "DENY"
            assert headers.get("Access-Control-Allow-Origin") == info.url
        finally:
            _stop(admin, lifecycle)

        # An unauthenticated panel refuses to launch a caller-selected
        # interpreter/resolver, mirroring the python/stdio source rule.
        open_lifecycle = EnvironmentLifecycle(tmp_path / "open-envs")
        open_admin, open_info = _start(open_lifecycle, token=None)
        try:
            status, body, _ = _request(
                f"{open_info.url}/api/environments/stage",
                method="POST",
                data={"environment_id": "env-a"},
                token=None,
            )
            assert status == 403
            assert body["error"] == "forbidden_environment_provisioning"
            assert "auth_token" in body["hint"]
            assert not open_lifecycle.store.environment_dir("env-a").exists()
        finally:
            _stop(open_admin, open_lifecycle)


class TestErrorMapping:
    """Explicit mapping for lifecycle errors named by the issue."""

    def _payload(self, exc: Exception) -> tuple[int, dict]:
        response = _lifecycle_error_response(exc)
        assert response is not None, exc
        return response.status_code, json.loads(response.body.decode())

    def test_mapping_covers_conflict_admission_and_quarantine(self) -> None:
        status, body = self._payload(
            RevisionConflictError(
                "active generation is 'g2', expected 'g1'",
                expected_revision=2,
                current_revision=3,
                expected_generation="g1",
                current_generation="g2",
            )
        )
        assert status == 409
        assert body["error"] == "revision_conflict"
        assert body["details"]["current_generation"] == "g2"
        assert body["details"]["expected_revision"] == 2
        assert body["hint"]

        status, body = self._payload(AdmissionStoppedError("admission stopped"))
        assert status == 409
        assert body["error"] == "admission_stopped"
        assert body["hint"]

        status, body = self._payload(
            GenerationNotActiveError(
                "generation is not active",
                expected_generation="g1",
                active_generation="g2",
            )
        )
        assert status == 409
        assert body["error"] == "generation_not_active"
        assert body["details"] == {
            "expected_generation": "g1",
            "active_generation": "g2",
        }

        status, body = self._payload(BindingNotFoundError("no binding for tool-x"))
        assert status == 404
        assert body["error"] == "binding_not_found"
        assert "tools" in body["hint"]

        status, body = self._payload(
            GenerationQuarantinedError(
                "generation is quarantined",
                environment_id="env-a",
                generation_id="gen-1",
                reason="orphaned lease",
            )
        )
        assert status == 423
        assert body["error"] == "generation_quarantined"
        assert body["details"]["reason"] == "orphaned lease"
        assert "clear-quarantine" in body["hint"]

        status, body = self._payload(
            LifecycleAdapterError("sync failed", revision_id=7, reason="commit")
        )
        assert status == 502
        assert body["error"] == "lifecycle_adapter_error"
        assert body["committed"] is True
        assert body["details"]["committed"] is True
        assert body["revision_id"] == 7
        assert body["reason"] == "commit"

        status, body = self._payload(
            StateOwnershipError("owned elsewhere", owner_pid=4242)
        )
        assert status == 409
        assert body["error"] == "state_ownership"
        assert body["details"]["owner_pid"] == 4242


class TestAdminEnvironmentsUI:
    """The Environments tab is wired to the API and passes JS syntax checks."""

    def test_ui_assets_and_contract(self) -> None:
        admin = files("toolregistry_server.admin")
        shell = admin.joinpath("admin.html").read_text(encoding="utf-8")
        env_js = admin.joinpath("js/tabs/environments.js").read_text(encoding="utf-8")
        api_js = admin.joinpath("js/core/api.js").read_text(encoding="utf-8")
        ui_js = admin.joinpath("js/core/ui.js").read_text(encoding="utf-8")

        assert 'data-tab="environments"' in shell
        assert 'id="tab-environments"' in shell
        assert "assets/js/tabs/environments.js" in shell
        assert read_asset("js/tabs/environments.js") is not None

        for endpoint in (
            "/api/environments",
            "/api/environments/stage",
            "/api/environments/gc",
            "/clear-quarantine",
            "/rollback",
            "/uninstall",
            "/drain",
            "/revisions",
        ):
            assert endpoint in api_js
        assert "refreshEnvironments" in ui_js
        for symbol in (
            "function refreshEnvironments",
            "function submitEnvStage",
            "function submitEnvUpgrade",
            "function observeDrain",
            "function quarantineGeneration",
            "function clearQuarantine",
            "function rollbackEnvironment",
            "function uninstallEnvironment",
            "function runGcDryRun",
            "function runGcCollect",
            "function inspectRevision",
            "env.executionUnbound",
            "env.committedNotice",
        ):
            assert symbol in env_js

        # Both dictionaries define the new diagnostic copy.
        assert env_js.count("'env.unbound':") == 2
        assert env_js.count("'env.executionUnbound':") == 2
        assert env_js.count("'env.committedNotice':") == 2

    def test_ui_javascript_parses_when_node_is_available(self, tmp_path: Path) -> None:
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js is required for the syntax check")
        admin = files("toolregistry_server.admin")
        for relative in (
            "js/core/api.js",
            "js/core/ui.js",
            "js/core/i18n.js",
            "js/tabs/environments.js",
        ):
            source = admin.joinpath(relative).read_text(encoding="utf-8")
            target = tmp_path / Path(relative).name
            target.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(target)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert result.returncode == 0, (relative, result.stderr)
