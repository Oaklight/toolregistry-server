"""Tests for durable environment generation lifecycle and bindings (V6)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from toolregistry_server.environments import (
    AdmissionStoppedError,
    Binding,
    BindingNotFoundError,
    EnvironmentLifecycle,
    EnvironmentNotFoundError,
    GenerationNotActiveError,
    GenerationNotFoundError,
    GenerationQuarantinedError,
    GenerationRef,
    GenerationStateError,
    InstallationError,
    InvalidBindingError,
    ProvisioningRequest,
    RevisionConflictError,
    StateOwnershipError,
)

TOOL_ID = "tool-a"
ENV_ID = "env-a"


class RecordingAdapter:
    """Records revision syncs and optional generation state transitions."""

    def __init__(self) -> None:
        self.revisions: list[tuple[object, object, str]] = []
        self.events: list[tuple[str, str, str, str | None]] = []

    def apply_revision(self, revision, previous, *, reason: str) -> None:
        self.revisions.append((revision, previous, reason))

    def on_generation_state(
        self, environment_id: str, generation_id: str, status: str, *, reason=None
    ) -> None:
        self.events.append((environment_id, generation_id, status, reason))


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
    root = tmp_path_factory.mktemp("v6-wheelhouse")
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


def _stage(lifecycle: EnvironmentLifecycle, env: str, gen: str, **kwargs):
    return lifecycle.stage(
        ProvisioningRequest(environment_id=env, generation_id=gen, **kwargs)
    )


def _binding(
    staged,
    tool_id: str,
    *,
    module: str = "pkg_mod",
    source_id: str = "src-default",
    qualname: str | None = None,
    schema: dict | None = None,
) -> Binding:
    return Binding(
        tool_id=tool_id,
        environment_id=staged.environment_id,
        generation_id=staged.generation_id,
        source_id=source_id,
        module=module,
        interpreter_path=str(staged.interpreter_path),
        qualname=qualname,
        schema=schema,
    )


def _reason_map(result) -> dict[tuple[str, str], tuple[str, ...]]:
    return {
        (item.environment_id, item.generation_id): item.reasons
        for item in result.preserved
    }


def test_commit_upgrade_and_rollback_restores_validated_snapshot(
    tmp_path: Path,
) -> None:
    root = tmp_path / "envs"
    adapter = RecordingAdapter()
    lifecycle = EnvironmentLifecycle(root, adapter=adapter)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(
        gen1,
        TOOL_ID,
        module="pkg_a",
        source_id="src-a",
        schema={"type": "object", "properties": {}},
    )
    rev1 = lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)
    assert rev1.revision_id == 1
    assert rev1.kind == "commit"
    assert rev1.parent_revision is None
    assert rev1.previous_generation_id is None
    assert rev1.republished_from is None
    assert rev1.snapshot_for(ENV_ID).bindings == (binding1,)
    assert lifecycle.active_revision() == rev1
    assert lifecycle.active_bindings() == (binding1,)
    assert lifecycle.bindings_for(ENV_ID) == (binding1,)
    assert adapter.revisions[-1] == (rev1, None, "commit")

    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    binding2 = _binding(
        gen2,
        "tool-b",
        module="pkg_b",
        source_id="src-b",
        qualname="run",
    )
    rev2 = lifecycle.commit(ENV_ID, "gen-2", [binding2], expected_generation="gen-1")
    assert rev2.revision_id == 2
    assert rev2.parent_revision == 1
    assert rev2.previous_generation_id == "gen-1"
    assert rev2.bindings == (binding2,)
    assert lifecycle.generation_status(ENV_ID, "gen-1").status == "retired"
    status = lifecycle.environment_status(ENV_ID)
    assert status["status"] == "installed"
    assert status["active_generation"] == "gen-2"
    assert status["rollback_pins"] == ["gen-1"]
    assert adapter.revisions[-1] == (rev2, rev1, "commit")

    rev3 = lifecycle.rollback(ENV_ID, expected_generation="gen-2", expected_revision=2)
    assert rev3.revision_id == 3
    assert rev3.kind == "rollback"
    assert rev3.parent_revision == 2
    assert rev3.generation_id == "gen-1"
    assert rev3.previous_generation_id == "gen-2"
    assert rev3.republished_from == 1
    assert rev3.snapshot_for(ENV_ID) == rev1.snapshot_for(ENV_ID)
    assert lifecycle.active_bindings() == (binding1,)
    assert lifecycle.generation_status(ENV_ID, "gen-1").status == "active"
    assert lifecycle.generation_status(ENV_ID, "gen-2").status == "retired"
    assert lifecycle.environment_status(ENV_ID)["rollback_pins"] == ["gen-2"]
    assert adapter.revisions[-1] == (rev3, rev2, "rollback")

    rev4 = lifecycle.rollback(
        ENV_ID,
        expected_generation="gen-1",
        target_generation="gen-2",
    )
    assert rev4.revision_id == 4
    assert rev4.generation_id == "gen-2"
    assert rev4.republished_from == 2
    assert lifecycle.active_bindings() == (binding2,)
    assert lifecycle.environment_status(ENV_ID)["rollback_pins"] == ["gen-1"]
    lifecycle.close()

    adapter2 = RecordingAdapter()
    restarted = EnvironmentLifecycle(root, adapter=adapter2)
    report = restarted.recovery_report
    assert report.restarted is True
    assert report.rebuilt_revision == 4
    assert report.orphaned_leases == 0
    assert report.quarantined == ()
    assert report.replayed is False
    assert restarted.active_bindings() == (binding2,)
    assert restarted.active_revision() == rev4
    assert adapter2.revisions[-1] == (rev4, None, "restart")
    assert [item.revision_id for item in restarted.list_revisions()] == [1, 2, 3, 4]
    assert restarted.get_revision(1) == rev1
    restarted.close()


def test_commit_cas_conflict_leaves_active_revision_intact(tmp_path: Path) -> None:
    lifecycle = EnvironmentLifecycle(tmp_path / "envs")
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(gen1, TOOL_ID)
    rev1 = lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)
    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    binding2 = _binding(gen2, TOOL_ID)

    with pytest.raises(RevisionConflictError) as conflict:
        lifecycle.commit(ENV_ID, "gen-2", [binding2], expected_generation="gen-other")
    assert conflict.value.current_generation == "gen-1"
    assert conflict.value.expected_generation == "gen-other"
    assert conflict.value.current_revision == 1
    assert lifecycle.active_revision() == rev1
    assert lifecycle.generation_status(ENV_ID, "gen-2").status == "staged"

    with pytest.raises(RevisionConflictError) as stale_revision:
        lifecycle.commit(
            ENV_ID,
            "gen-2",
            [binding2],
            expected_generation="gen-1",
            expected_revision=99,
        )
    assert stale_revision.value.current_revision == 1
    assert stale_revision.value.expected_revision == 99
    assert lifecycle.active_revision() == rev1
    assert lifecycle.generation_status(ENV_ID, "gen-2").status == "staged"

    rev2 = lifecycle.commit(
        ENV_ID,
        "gen-2",
        [binding2],
        expected_generation="gen-1",
        expected_revision=1,
    )
    assert rev2.revision_id == 2
    gen3 = _stage(lifecycle, ENV_ID, "gen-3")
    binding3 = _binding(gen3, TOOL_ID)
    with pytest.raises(RevisionConflictError):
        lifecycle.commit(ENV_ID, "gen-3", [binding3], expected_generation="gen-1")
    with pytest.raises(RevisionConflictError):
        lifecycle.commit(
            ENV_ID,
            "gen-3",
            [binding3],
            expected_generation="gen-2",
            expected_revision=1,
        )
    assert lifecycle.active_revision() == rev2
    assert lifecycle.generation_status(ENV_ID, "gen-3").status == "staged"

    with pytest.raises(GenerationNotFoundError):
        lifecycle.commit(ENV_ID, "gen-missing", [binding3], expected_generation="gen-2")
    with pytest.raises(GenerationStateError):
        lifecycle.commit(ENV_ID, "gen-2", [binding2], expected_generation="gen-2")
    lifecycle.close()


def test_concurrent_commits_compare_and_swap(tmp_path: Path) -> None:
    root = tmp_path / "envs"
    adapter = RecordingAdapter()
    first = EnvironmentLifecycle(root, adapter=adapter)
    gen1 = _stage(first, ENV_ID, "gen-1")
    first.commit(
        ENV_ID,
        "gen-1",
        [_binding(gen1, TOOL_ID)],
        expected_generation=None,
    )
    gen2 = _stage(first, ENV_ID, "gen-2")
    gen3 = _stage(first, ENV_ID, "gen-3")
    binding2 = _binding(gen2, "tool-two")
    binding3 = _binding(gen3, "tool-three")
    second = EnvironmentLifecycle(root, adapter=adapter)
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    results: list = []
    conflicts: list = []

    def worker(lifecycle, gen_id, binding) -> None:
        barrier.wait(timeout=30)
        try:
            revision = lifecycle.commit(
                ENV_ID,
                gen_id,
                [binding],
                expected_generation="gen-1",
                expected_revision=1,
            )
        except RevisionConflictError as exc:
            with lock:
                conflicts.append(exc)
        else:
            with lock:
                results.append(revision)

    threads = [
        threading.Thread(target=worker, args=(first, "gen-2", binding2)),
        threading.Thread(target=worker, args=(second, "gen-3", binding3)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert all(not thread.is_alive() for thread in threads)
    assert len(results) == 1
    assert len(conflicts) == 1
    winner = results[0]
    active = first.active_revision()
    assert active == winner
    assert active.revision_id == 2
    assert active.generation_id == winner.generation_id
    loser_generation = "gen-3" if winner.generation_id == "gen-2" else "gen-2"
    assert first.generation_status(ENV_ID, loser_generation).status == "staged"
    expected_binding = binding2 if winner.generation_id == "gen-2" else binding3
    assert first.active_bindings() == (expected_binding,)
    first.close()
    second.close()


def test_upgrade_and_rollback_during_active_calls(tmp_path: Path) -> None:
    adapter = RecordingAdapter()
    lifecycle = EnvironmentLifecycle(tmp_path / "envs", adapter=adapter)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(gen1, TOOL_ID, module="pkg_a", source_id="src-a")
    lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)

    lease1 = lifecycle.admit_tool(TOOL_ID)
    assert lease1.generation_id == "gen-1"
    assert lease1.environment_id == ENV_ID
    assert lease1.interpreter_path == str(gen1.interpreter_path)
    assert lease1.binding == binding1
    assert lease1.released is False

    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    binding2 = _binding(gen2, "tool-b", module="pkg_b", source_id="src-b")
    lifecycle.commit(ENV_ID, "gen-2", [binding2], expected_generation="gen-1")
    assert lease1.generation_id == "gen-1"
    assert lease1.binding == binding1
    assert lease1.released is False

    status = lifecycle.drain_status(ENV_ID, "gen-1")
    assert status.status == "draining"
    assert status.active_leases == 1
    assert status.drained is False
    assert lifecycle.generation_status(ENV_ID, "gen-1").active_leases == 1
    assert (
        lifecycle.wait_for_drain(ENV_ID, "gen-1", timeout=0.05, poll_interval=0.01)
        is False
    )

    lease2 = lifecycle.acquire_lease(ENV_ID, tool_id="tool-b")
    assert lease2.generation_id == "gen-2"
    with pytest.raises(BindingNotFoundError):
        lifecycle.admit_tool(TOOL_ID)
    with pytest.raises(GenerationNotActiveError) as not_active:
        lifecycle.acquire_lease(ENV_ID, generation_id="gen-1")
    assert not_active.value.active_generation == "gen-2"
    with pytest.raises(GenerationNotActiveError):
        lifecycle.admit_tool("tool-b", expected_generation="gen-1")

    lease1.release()
    lease1.release()
    drained = lifecycle.drain_status(ENV_ID, "gen-1")
    assert drained.status == "retired"
    assert drained.active_leases == 0
    assert drained.drained is True
    assert lifecycle.wait_for_drain(ENV_ID, "gen-1", timeout=0.1) is True

    rev3 = lifecycle.rollback(ENV_ID, expected_generation="gen-2", expected_revision=2)
    assert rev3.generation_id == "gen-1"
    assert lifecycle.active_bindings() == (binding1,)
    assert lease2.generation_id == "gen-2"
    assert lease2.binding == binding2
    assert lease2.released is False
    gen2_drain = lifecycle.drain_status(ENV_ID, "gen-2")
    assert gen2_drain.status == "draining"
    assert gen2_drain.active_leases == 1
    assert gen2_drain.drained is False

    lease3 = lifecycle.admit_tool(TOOL_ID)
    assert lease3.generation_id == "gen-1"
    with pytest.raises(GenerationNotActiveError):
        lifecycle.admit_tool(TOOL_ID, expected_generation="gen-2")
    lease2.release()
    lease3.release()
    assert lifecycle.generation_status(ENV_ID, "gen-2").status == "retired"
    assert lifecycle.generation_status(ENV_ID, "gen-1").status == "active"
    lifecycle.close()


def test_uninstall_stops_admission_and_drains_active_calls(tmp_path: Path) -> None:
    adapter = RecordingAdapter()
    lifecycle = EnvironmentLifecycle(tmp_path / "envs", adapter=adapter)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(gen1, TOOL_ID)
    rev1 = lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)
    lease = lifecycle.acquire_lease(ENV_ID, tool_id=TOOL_ID)

    rev2 = lifecycle.uninstall(ENV_ID, expected_generation="gen-1", expected_revision=1)
    assert rev2.kind == "uninstall"
    assert rev2.generation_id is None
    assert rev2.previous_generation_id == "gen-1"
    assert rev2.environments == ()
    assert adapter.revisions[-1] == (rev2, rev1, "uninstall")
    status = lifecycle.environment_status(ENV_ID)
    assert status["status"] == "uninstalled"
    assert status["active_generation"] is None
    assert status["bindings"] == []
    assert status["rollback_pins"] == []
    with pytest.raises(EnvironmentNotFoundError):
        lifecycle.bindings_for("env-missing")
    with pytest.raises(AdmissionStoppedError):
        lifecycle.acquire_lease("env-missing")
    with pytest.raises(BindingNotFoundError):
        lifecycle.admit_tool(TOOL_ID)
    with pytest.raises(AdmissionStoppedError):
        lifecycle.acquire_lease(ENV_ID)
    assert lifecycle.active_bindings() == ()

    assert lease.generation_id == "gen-1"
    assert lease.released is False
    drain = lifecycle.drain_status(ENV_ID, "gen-1")
    assert drain.status == "draining"
    assert drain.active_leases == 1
    assert drain.drained is False
    lease.release()
    assert lifecycle.drain_status(ENV_ID, "gen-1").drained is True

    again = lifecycle.uninstall(ENV_ID, expected_generation=None, expected_revision=2)
    assert again == rev2
    assert lifecycle.active_revision() == rev2

    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    binding2 = _binding(gen2, "tool-b")
    rev3 = lifecycle.commit(ENV_ID, "gen-2", [binding2], expected_generation=None)
    assert rev3.revision_id == 3
    assert lifecycle.environment_status(ENV_ID)["status"] == "installed"
    assert lifecycle.active_bindings() == (binding2,)
    lifecycle.close()


def test_upgrade_failure_and_bad_manifest_leave_active_revision(
    tmp_path: Path, wheelhouse: Path
) -> None:
    lifecycle = EnvironmentLifecycle(tmp_path / "envs")
    gen0 = _stage(lifecycle, ENV_ID, "gen-0")
    binding0 = _binding(gen0, TOOL_ID)
    rev1 = lifecycle.commit(ENV_ID, "gen-0", [binding0], expected_generation=None)

    with pytest.raises(InstallationError):
        lifecycle.upgrade(
            ProvisioningRequest(
                environment_id=ENV_ID,
                generation_id="gen-conflict",
                requirements=("left", "right"),
                find_links=(str(wheelhouse),),
                offline=True,
            ),
            lambda staged: [],
            expected_generation="gen-0",
            expected_revision=1,
        )
    assert lifecycle.active_revision() == rev1
    assert [item.revision_id for item in lifecycle.list_revisions()] == [1]
    with pytest.raises(GenerationNotFoundError):
        lifecycle.generation_status(ENV_ID, "gen-conflict")
    assert not lifecycle.store.generation_dir(ENV_ID, "gen-conflict").exists()

    def make_bindings(staged) -> list[Binding]:
        return [
            _binding(
                staged,
                "tool-left",
                module="left",
                source_id="src-left",
                schema={"type": "object"},
            )
        ]

    rev2 = lifecycle.upgrade(
        ProvisioningRequest(
            environment_id=ENV_ID,
            generation_id="gen-1",
            requirements=("left",),
            find_links=(str(wheelhouse),),
            offline=True,
            probe_imports=("left",),
        ),
        make_bindings,
        expected_generation="gen-0",
        expected_revision=1,
    )
    assert rev2.revision_id == 2
    assert rev2.generation_id == "gen-1"
    snapshot = rev2.snapshot_for(ENV_ID)
    assert snapshot is not None
    assert {item.name: item.version for item in snapshot.inventory} == {
        "dep": "1.0",
        "left": "1.0",
    }
    assert lifecycle.active_bindings()[0].tool_id == "tool-left"

    gen_bad = _stage(lifecycle, ENV_ID, "gen-bad")
    gen_bad.manifest_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(GenerationStateError):
        lifecycle.commit(
            ENV_ID,
            "gen-bad",
            [_binding(gen_bad, "tool-bad")],
            expected_generation="gen-1",
        )
    assert lifecycle.active_revision() == rev2
    assert lifecycle.generation_status(ENV_ID, "gen-bad").status == "staged"

    # A retained snapshot whose generation was tampered cannot roll back.
    gen0_snapshot = rev1.snapshot_for(ENV_ID)
    assert gen0_snapshot is not None
    Path(gen0_snapshot.manifest_path).write_text("broken", encoding="utf-8")
    with pytest.raises(GenerationStateError):
        lifecycle.rollback(ENV_ID, expected_generation="gen-1")
    assert lifecycle.active_revision() == rev2
    assert lifecycle.generation_status(ENV_ID, "gen-1").status == "active"
    lifecycle.close()


def test_stage_failure_cleans_and_duplicate_generation_rejected(
    tmp_path: Path, wheelhouse: Path
) -> None:
    lifecycle = EnvironmentLifecycle(tmp_path / "envs")
    staged = _stage(lifecycle, "env-stage", "gen-1")
    sentinel = staged.staged_path / "keep.txt"
    sentinel.write_text("active", encoding="utf-8")
    with pytest.raises(GenerationStateError):
        _stage(lifecycle, "env-stage", "gen-1")
    assert sentinel.read_text(encoding="utf-8") == "active"
    assert lifecycle.generation_status("env-stage", "gen-1").status == "staged"

    with pytest.raises(InstallationError):
        _stage(
            lifecycle,
            "env-fail",
            "gen-fail",
            requirements=("left", "right"),
            find_links=(str(wheelhouse),),
            offline=True,
        )
    with pytest.raises(EnvironmentNotFoundError):
        lifecycle.environment_status("env-fail")
    assert not lifecycle.store.generation_dir("env-fail", "gen-fail").exists()
    lifecycle.close()


def test_restart_rebuilds_revision_and_quarantines_orphaned_lease(
    tmp_path: Path,
) -> None:
    root = tmp_path / "envs"
    adapter1 = RecordingAdapter()
    lifecycle = EnvironmentLifecycle(root, adapter=adapter1)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(gen1, TOOL_ID)
    rev1 = lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)
    lease = lifecycle.acquire_lease(ENV_ID, tool_id=TOOL_ID)
    assert lease.released is False

    adapter2 = RecordingAdapter()
    restarted = EnvironmentLifecycle(root, adapter=adapter2)
    report = restarted.recovery_report
    assert report.restarted is True
    assert report.rebuilt_revision == 1
    assert report.orphaned_leases == 1
    assert report.quarantined == (GenerationRef(ENV_ID, "gen-1"),)
    assert report.replayed is False
    assert adapter2.revisions[-1] == (rev1, None, "restart")
    assert restarted.active_bindings() == (binding1,)
    status = restarted.generation_status(ENV_ID, "gen-1")
    assert status.status == "quarantined"
    assert status.active_leases == 0
    assert status.quarantine_reason is not None
    assert "outcome unknown" in status.quarantine_reason
    with pytest.raises(GenerationQuarantinedError):
        restarted.acquire_lease(ENV_ID)
    with pytest.raises(GenerationQuarantinedError):
        restarted.admit_tool(TOOL_ID)

    lease.release()
    lifecycle.close()
    assert restarted.active_revision() == rev1

    view = restarted.clear_quarantine(ENV_ID, "gen-1")
    assert view.status == "active"
    assert view.quarantine_reason is None
    lease2 = restarted.admit_tool(TOOL_ID)
    assert lease2.generation_id == "gen-1"
    lease2.release()
    restarted.close()


def test_graceful_restart_and_corrupt_generation_quarantine(
    tmp_path: Path,
) -> None:
    root = tmp_path / "graceful"
    lifecycle = EnvironmentLifecycle(root)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    binding1 = _binding(gen1, TOOL_ID)
    lifecycle.commit(ENV_ID, "gen-1", [binding1], expected_generation=None)
    lifecycle.close()

    adapter = RecordingAdapter()
    restarted = EnvironmentLifecycle(root, adapter=adapter)
    report = restarted.recovery_report
    assert report.restarted is True
    assert report.rebuilt_revision == 1
    assert report.orphaned_leases == 0
    assert report.quarantined == ()
    assert restarted.active_bindings() == (binding1,)
    lease = restarted.admit_tool(TOOL_ID)
    lease.release()
    restarted.close()

    corrupt_root = tmp_path / "corrupt"
    lifecycle2 = EnvironmentLifecycle(corrupt_root)
    gen_bad = _stage(lifecycle2, ENV_ID, "gen-1")
    binding_bad = _binding(gen_bad, TOOL_ID)
    lifecycle2.commit(ENV_ID, "gen-1", [binding_bad], expected_generation=None)
    lifecycle2.close()
    shutil.rmtree(gen_bad.staged_path)

    restarted2 = EnvironmentLifecycle(corrupt_root)
    report2 = restarted2.recovery_report
    assert report2.restarted is True
    assert report2.rebuilt_revision == 1
    assert report2.quarantined == (GenerationRef(ENV_ID, "gen-1"),)
    status = restarted2.generation_status(ENV_ID, "gen-1")
    assert status.status == "quarantined"
    assert status.quarantine_reason is not None
    assert "restart validation failed" in status.quarantine_reason
    with pytest.raises(GenerationQuarantinedError):
        restarted2.admit_tool(TOOL_ID)
    gc = restarted2.collect_garbage()
    reasons = _reason_map(gc)
    assert (ENV_ID, "gen-1") in reasons
    assert "quarantined" in reasons[(ENV_ID, "gen-1")]
    restarted2.close()


def test_subprocess_crash_recovery_and_live_owner(tmp_path: Path) -> None:
    crash_root = tmp_path / "crash"
    script = (
        "import os, sys\n"
        "from toolregistry_server.environments import (\n"
        "    Binding, EnvironmentLifecycle, ProvisioningRequest,\n"
        ")\n"
        "root = sys.argv[1]\n"
        "lifecycle = EnvironmentLifecycle(root)\n"
        "staged = lifecycle.stage(ProvisioningRequest(\n"
        "    environment_id='crash-env', generation_id='gen-1'))\n"
        "binding = Binding(\n"
        "    tool_id='crash-tool', environment_id='crash-env',\n"
        "    generation_id='gen-1', source_id='crash-src',\n"
        "    module='crash_mod',\n"
        "    interpreter_path=str(staged.interpreter_path))\n"
        "lifecycle.commit('crash-env', 'gen-1', [binding],\n"
        "    expected_generation=None)\n"
        "lease = lifecycle.admit_tool('crash-tool')\n"
        "print('ADMITTED', lease.generation_id, flush=True)\n"
        "os._exit(1)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(crash_root)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 1, completed.stderr
    assert "ADMITTED gen-1" in completed.stdout

    adapter = RecordingAdapter()
    recovered = EnvironmentLifecycle(crash_root, adapter=adapter)
    report = recovered.recovery_report
    assert report.restarted is True
    assert report.rebuilt_revision == 1
    assert report.orphaned_leases == 1
    assert report.quarantined == (GenerationRef("crash-env", "gen-1"),)
    assert report.replayed is False
    assert adapter.revisions[-1][2] == "restart"
    assert adapter.revisions[-1][0].revision_id == 1
    assert [binding.tool_id for binding in recovered.active_bindings()] == [
        "crash-tool"
    ]
    with pytest.raises(GenerationQuarantinedError):
        recovered.admit_tool("crash-tool")
    recovered.close()

    owner_root = tmp_path / "owner"
    owner_script = (
        "import sys\n"
        "from toolregistry_server.environments import EnvironmentLifecycle\n"
        "lifecycle = EnvironmentLifecycle(sys.argv[1])\n"
        "print('READY', flush=True)\n"
        "sys.stdin.readline()\n"
        "lifecycle.close()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", owner_script, str(owner_root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdin is not None
        ready = process.stdout.readline()
        assert ready.strip() == "READY", (
            process.stderr.read()
            if process.poll() is not None and process.stderr
            else ""
        )
        with pytest.raises(StateOwnershipError) as owned:
            EnvironmentLifecycle(str(owner_root))
        assert owned.value.owner_pid == process.pid
        process.stdin.write("done\n")
        process.stdin.flush()
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    reopened = EnvironmentLifecycle(owner_root)
    assert reopened.active_revision() is None
    reopened.close()


def test_safe_gc_preserves_pins_staged_quarantined_and_unknown(
    tmp_path: Path,
) -> None:
    root = tmp_path / "envs"
    lifecycle = EnvironmentLifecycle(root, rollback_retention=1)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    lifecycle.commit(
        ENV_ID, "gen-1", [_binding(gen1, "tool-1")], expected_generation=None
    )
    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    lifecycle.commit(
        ENV_ID, "gen-2", [_binding(gen2, "tool-2")], expected_generation="gen-1"
    )
    gen3 = _stage(lifecycle, ENV_ID, "gen-3")
    lifecycle.commit(
        ENV_ID, "gen-3", [_binding(gen3, "tool-3")], expected_generation="gen-2"
    )
    gen4 = _stage(lifecycle, ENV_ID, "gen-4")
    gen5 = _stage(lifecycle, ENV_ID, "gen-5")
    lifecycle.commit(
        ENV_ID, "gen-5", [_binding(gen5, "tool-5")], expected_generation="gen-3"
    )
    lifecycle.quarantine(ENV_ID, "gen-2", "uncertain test generation")

    unknown_dir = root / "env-unknown" / "gen-unknown"
    unknown_dir.mkdir(parents=True)
    (unknown_dir / "marker.txt").write_text("keep", encoding="utf-8")
    external_staged = root / "env-external" / "gen-staged"
    external_staged.mkdir(parents=True)
    shutil.copy(gen4.manifest_path, external_staged / "manifest.json")

    dry = lifecycle.collect_garbage(dry_run=True)
    assert dry.dry_run is True
    assert dry.collected == (GenerationRef(ENV_ID, "gen-1"),)
    dry_reasons = _reason_map(dry)
    assert "quarantined" in dry_reasons[(ENV_ID, "gen-2")]
    assert "rollback_pin" in dry_reasons[(ENV_ID, "gen-3")]
    assert "staged" in dry_reasons[(ENV_ID, "gen-4")]
    assert "active" in dry_reasons[(ENV_ID, "gen-5")]
    assert dry_reasons[("env-unknown", "gen-unknown")] == ("unknown",)
    assert dry_reasons[("env-external", "gen-staged")] == ("staged_build",)
    assert gen1.staged_path.exists()

    result = lifecycle.collect_garbage()
    assert result.collected == (GenerationRef(ENV_ID, "gen-1"),)
    assert result.errors == ()
    assert not gen1.staged_path.exists()
    assert gen2.staged_path.exists()
    assert gen3.staged_path.exists()
    assert gen4.staged_path.exists()
    assert gen5.staged_path.exists()
    assert unknown_dir.exists()
    assert external_staged.exists()
    reasons = _reason_map(result)
    assert (ENV_ID, "gen-1") not in reasons
    assert "quarantined" in reasons[(ENV_ID, "gen-2")]
    assert "rollback_pin" in reasons[(ENV_ID, "gen-3")]
    assert "staged" in reasons[(ENV_ID, "gen-4")]
    assert "active" in reasons[(ENV_ID, "gen-5")]
    with pytest.raises(GenerationNotFoundError):
        lifecycle.generation_status(ENV_ID, "gen-1")
    lifecycle.close()


def test_gc_preserves_draining_until_lease_released(tmp_path: Path) -> None:
    lifecycle = EnvironmentLifecycle(tmp_path / "envs", rollback_retention=0)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    lifecycle.commit(
        ENV_ID, "gen-1", [_binding(gen1, TOOL_ID)], expected_generation=None
    )
    lease = lifecycle.acquire_lease(ENV_ID, tool_id=TOOL_ID)
    gen2 = _stage(lifecycle, ENV_ID, "gen-2")
    lifecycle.commit(
        ENV_ID, "gen-2", [_binding(gen2, "tool-b")], expected_generation="gen-1"
    )
    first = lifecycle.collect_garbage()
    assert first.collected == ()
    reasons = _reason_map(first)
    assert "draining" in reasons[(ENV_ID, "gen-1")]
    assert "leases" in reasons[(ENV_ID, "gen-1")]
    assert "active" in reasons[(ENV_ID, "gen-2")]
    assert gen1.staged_path.exists()

    lease.release()
    second = lifecycle.collect_garbage()
    assert second.collected == (GenerationRef(ENV_ID, "gen-1"),)
    assert not gen1.staged_path.exists()
    assert gen2.staged_path.exists()
    assert "active" in _reason_map(second)[(ENV_ID, "gen-2")]
    lifecycle.close()


def test_uninstall_gc_collects_and_removes_state(tmp_path: Path) -> None:
    root = tmp_path / "envs"
    lifecycle = EnvironmentLifecycle(root)
    gen1 = _stage(lifecycle, ENV_ID, "gen-1")
    lifecycle.commit(
        ENV_ID, "gen-1", [_binding(gen1, TOOL_ID)], expected_generation=None
    )
    lifecycle.uninstall(ENV_ID, expected_generation="gen-1")
    result = lifecycle.collect_garbage()
    assert result.collected == (GenerationRef(ENV_ID, "gen-1"),)
    assert not gen1.staged_path.exists()
    assert not lifecycle.store.environment_dir(ENV_ID).exists()
    with pytest.raises(EnvironmentNotFoundError):
        lifecycle.environment_status(ENV_ID)
    assert lifecycle.list_environments() == ()
    lifecycle.close()

    staged_root = tmp_path / "staged"
    lifecycle2 = EnvironmentLifecycle(staged_root)
    active = _stage(lifecycle2, ENV_ID, "gen-1")
    lifecycle2.commit(
        ENV_ID, "gen-1", [_binding(active, TOOL_ID)], expected_generation=None
    )
    staged = _stage(lifecycle2, ENV_ID, "gen-2")
    lifecycle2.uninstall(ENV_ID, expected_generation="gen-1")
    result2 = lifecycle2.collect_garbage()
    assert result2.collected == (GenerationRef(ENV_ID, "gen-1"),)
    assert not active.staged_path.exists()
    assert staged.staged_path.exists()
    assert "staged" in _reason_map(result2)[(ENV_ID, "gen-2")]
    status = lifecycle2.environment_status(ENV_ID)
    assert status["status"] == "uninstalled"
    assert status["active_generation"] is None
    lifecycle2.close()


def test_binding_validation_and_multi_environment_revisions(
    tmp_path: Path,
) -> None:
    lifecycle = EnvironmentLifecycle(tmp_path / "envs")
    gen_a = _stage(lifecycle, "env-a", "gen-1")
    gen_b = _stage(lifecycle, "env-b", "gen-1")

    cyclic: dict = {}
    cyclic["self"] = cyclic
    invalid_schemas = (
        {"value": float("nan")},
        {1: "not-string-key"},
        cyclic,
    )
    for schema in invalid_schemas:
        with pytest.raises(InvalidBindingError):
            Binding(
                tool_id="tool-x",
                environment_id="env-a",
                generation_id="gen-1",
                source_id="src-x",
                module="mod",
                interpreter_path=str(gen_a.interpreter_path),
                schema=schema,
            )
    with pytest.raises(InvalidBindingError):
        Binding(
            tool_id="tool-x",
            environment_id="env-a",
            generation_id="gen-1",
            source_id="src-x",
            module="mod",
            interpreter_path="relative/python",
        )
    with pytest.raises(InvalidBindingError):
        Binding.from_dict({"tool_id": "tool-x"})
    with pytest.raises(InvalidBindingError):
        Binding.from_dict(
            {
                **(_binding(gen_a, "tool-x").to_dict()),
                "unexpected": "field",
            }
        )

    mismatched_env = _binding(gen_b, "tool-x")
    with pytest.raises(InvalidBindingError):
        lifecycle.commit("env-a", "gen-1", [mismatched_env], expected_generation=None)
    wrong_gen = Binding(
        tool_id="tool-x",
        environment_id="env-a",
        generation_id="gen-other",
        source_id="src-x",
        module="mod",
        interpreter_path=str(gen_a.interpreter_path),
    )
    with pytest.raises(InvalidBindingError):
        lifecycle.commit("env-a", "gen-1", [wrong_gen], expected_generation=None)
    wrong_interpreter = Binding(
        tool_id="tool-x",
        environment_id="env-a",
        generation_id="gen-1",
        source_id="src-x",
        module="mod",
        interpreter_path=str(tmp_path / "fake" / "python"),
    )
    with pytest.raises(InvalidBindingError):
        lifecycle.commit(
            "env-a", "gen-1", [wrong_interpreter], expected_generation=None
        )
    duplicate = [_binding(gen_a, "tool-x"), _binding(gen_a, "tool-x")]
    with pytest.raises(InvalidBindingError):
        lifecycle.commit("env-a", "gen-1", duplicate, expected_generation=None)
    assert lifecycle.active_revision() is None
    assert lifecycle.generation_status("env-a", "gen-1").status == "staged"

    binding_a = _binding(gen_a, "tool-shared", module="pkg_a", source_id="src-a")
    rev1 = lifecycle.commit("env-a", "gen-1", [binding_a], expected_generation=None)
    binding_b_collision = _binding(
        gen_b, "tool-shared", module="pkg_b", source_id="src-b"
    )
    with pytest.raises(InvalidBindingError):
        lifecycle.commit(
            "env-b", "gen-1", [binding_b_collision], expected_generation=None
        )
    assert lifecycle.active_revision() == rev1
    binding_b = _binding(gen_b, "tool-shared-b", module="pkg_b", source_id="src-b")
    rev2 = lifecycle.commit("env-b", "gen-1", [binding_b], expected_generation=None)
    assert rev2.revision_id == 2
    assert [snap.environment_id for snap in rev2.environments] == [
        "env-a",
        "env-b",
    ]
    assert [binding.tool_id for binding in lifecycle.active_bindings()] == [
        "tool-shared",
        "tool-shared-b",
    ]
    assert lifecycle.bindings_for("env-a") == (binding_a,)
    assert lifecycle.bindings_for("env-b") == (binding_b,)

    gen_a2 = _stage(lifecycle, "env-a", "gen-2")
    binding_a2 = _binding(gen_a2, "tool-shared", module="pkg_a", source_id="src-a")
    rev3 = lifecycle.commit("env-a", "gen-2", [binding_a2], expected_generation="gen-1")
    assert rev3.snapshot_for("env-b") == rev2.snapshot_for("env-b")
    assert lifecycle.bindings_for("env-a") == (binding_a2,)
    assert lifecycle.bindings_for("env-b") == (binding_b,)
    restored = Binding.from_dict(binding_a2.to_dict())
    assert restored == binding_a2

    rev4 = lifecycle.rollback("env-a", expected_generation="gen-2")
    assert rev4.snapshot_for("env-b") == rev2.snapshot_for("env-b")
    assert lifecycle.bindings_for("env-a") == (binding_a,)
    lifecycle.close()
