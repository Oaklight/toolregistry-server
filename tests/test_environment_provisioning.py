"""Tests for staged managed-environment provisioning (V3).

Offline wheelhouses are built in-process so the suite needs no package index;
the uv resolver cases run only when ``uv`` is installed on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from toolregistry_server.environments import (
    MANIFEST_SCHEMA_VERSION,
    EnvironmentProvisioner,
    InstallationError,
    InvalidProvisioningRequest,
    ProbeError,
    ProvisioningError,
    ProvisioningRequest,
    ResolverUnavailableError,
    canonicalize_distribution_name,
    load_manifest,
    load_staged_environment,
    new_environment_id,
    new_generation_id,
    validate_environment_id,
    validate_generation_id,
)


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
    root = tmp_path_factory.mktemp("wheelhouse")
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
    _make_wheel(
        root,
        "plain",
        "1.0",
        requires=("dep>=1.0",),
        code="print('plain import banner')\nimport dep\n",
    )
    return root


def _require_resolver(resolver: str) -> None:
    if resolver == "uv" and shutil.which("uv") is None:
        pytest.skip("uv executable is not installed")


def _inventory(staged) -> dict[str, str]:
    return {item.name: item.version for item in staged.inventory}


@pytest.mark.parametrize("resolver", ["pip", "uv"])
def test_conflicting_dependencies_stage_in_separate_environments(
    tmp_path: Path, wheelhouse: Path, resolver: str
) -> None:
    _require_resolver(resolver)
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    left = provisioner.provision(
        ProvisioningRequest(
            requirements=("left",),
            find_links=(str(wheelhouse),),
            offline=True,
            resolver=resolver,
            environment_id=f"left-{resolver}",
            generation_id="gen-1",
            probe_imports=("left", "dep"),
        )
    )
    right = provisioner.provision(
        ProvisioningRequest(
            requirements=("right",),
            find_links=(str(wheelhouse),),
            offline=True,
            resolver=resolver,
            environment_id=f"right-{resolver}",
            generation_id="gen-1",
            probe_imports=("right", "dep"),
        )
    )

    assert left.environment_id != right.environment_id
    assert left.interpreter_path.is_absolute()
    relative = (
        Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
    )
    assert left.interpreter_path == left.venv_path / relative
    assert left.staged_path == provisioner.store.generation_dir(
        left.environment_id, left.generation_id
    )
    assert left.manifest.resolver == resolver
    assert left.manifest.offline is True
    assert left.manifest.interpreter_path == str(left.interpreter_path)
    assert Path(left.manifest.base_interpreter).is_absolute()
    assert _inventory(left) == {"dep": "1.0", "left": "1.0"}
    assert _inventory(right) == {"dep": "2.0", "right": "1.0"}
    assert [(item.module, item.ok) for item in left.probe.imports] == [
        ("left", True),
        ("dep", True),
    ]
    assert left.manifest_path == left.staged_path / "manifest.json"
    assert left.manifest_path.is_file()

    for staged, expected in ((left, "1.0"), (right, "2.0")):
        completed = subprocess.run(
            [
                str(staged.interpreter_path),
                "-I",
                "-c",
                "import dep; print(dep.VERSION)",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert completed.stdout.strip() == expected


@pytest.mark.parametrize("resolver", ["pip", "uv"])
def test_conflicting_dependencies_fail_and_clean_staging(
    tmp_path: Path, wheelhouse: Path, resolver: str
) -> None:
    _require_resolver(resolver)
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    with pytest.raises(InstallationError) as caught:
        provisioner.provision(
            ProvisioningRequest(
                requirements=("left", "right"),
                find_links=(str(wheelhouse),),
                offline=True,
                resolver=resolver,
                environment_id=f"conflict-{resolver}",
                generation_id="gen-conflict",
            )
        )

    assert "dep" in str(caught.value).lower()
    assert caught.value.resolver == resolver
    assert caught.value.returncode not in (None, 0)
    generation_dir = provisioner.store.generation_dir(
        f"conflict-{resolver}", "gen-conflict"
    )
    assert not generation_dir.exists()
    environment_dir = provisioner.store.environment_dir(f"conflict-{resolver}")
    assert not environment_dir.exists() or list(environment_dir.iterdir()) == []


def test_probe_failure_cleans_staged_generation(
    tmp_path: Path, wheelhouse: Path
) -> None:
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    with pytest.raises(ProbeError) as caught:
        provisioner.provision(
            ProvisioningRequest(
                requirements=("left",),
                find_links=(str(wheelhouse),),
                offline=True,
                probe_imports=("missing_probe_module_xyz",),
                environment_id="probe-env",
                generation_id="gen-probe",
            )
        )

    assert "missing_probe_module_xyz" in str(caught.value)
    assert not provisioner.store.generation_dir("probe-env", "gen-probe").exists()


@pytest.mark.parametrize("resolver", ["pip", "uv"])
def test_constraints_are_applied_from_local_file(
    tmp_path: Path, wheelhouse: Path, resolver: str
) -> None:
    _require_resolver(resolver)
    constraint = tmp_path / "constraints.txt"
    constraint.write_text("dep==2.0\n", encoding="utf-8")
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    staged = provisioner.provision(
        ProvisioningRequest(
            requirements=("plain",),
            constraints=(str(constraint),),
            find_links=(str(wheelhouse),),
            offline=True,
            resolver=resolver,
            environment_id=f"constrained-{resolver}",
            generation_id="gen-1",
            probe_imports=("plain", "dep"),
        )
    )

    assert _inventory(staged) == {"dep": "2.0", "plain": "1.0"}
    assert staged.manifest.constraints == (str(constraint),)


def test_default_resolver_is_pip() -> None:
    assert ProvisioningRequest().resolver == "pip"


def test_explicit_resolver_unavailable_fails_without_fallback(
    tmp_path: Path, wheelhouse: Path
) -> None:
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    missing = tmp_path / "missing-resolver"
    for resolver in ("pip", "uv"):
        with pytest.raises(ResolverUnavailableError) as caught:
            provisioner.provision(
                ProvisioningRequest(
                    requirements=("left",),
                    find_links=(str(wheelhouse),),
                    offline=True,
                    resolver=resolver,
                    resolver_path=str(missing),
                    environment_id=f"missing-{resolver}",
                    generation_id="gen-1",
                )
            )
        assert resolver in str(caught.value)
        assert not provisioner.store.environment_dir(f"missing-{resolver}").exists()


def test_invalid_requests_rejected() -> None:
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(resolver="conda")
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(offline=True, index_url="https://example.invalid/simple")
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(
            offline=True, extra_index_urls=("https://example.invalid/simple",)
        )
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(
            offline=True, find_links=("https://example.invalid/wheels",)
        )
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(
            offline=True,
            requirements=("left @ https://example.invalid/left-1.0.whl",),
        )
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(environment_id="../escape")
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(generation_id="a/b")
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(environment_id=".hidden")
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(install_timeout=0)
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(probe_timeout=-1.0)
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(venv_timeout=float("inf"))
    with pytest.raises(InvalidProvisioningRequest):
        ProvisioningRequest(requirements=("-r", "requirements.txt"))


def test_missing_local_inputs_fail_before_staging(tmp_path: Path) -> None:
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    cases = (
        ProvisioningRequest(base_python=str(tmp_path / "no-such-python")),
        ProvisioningRequest(find_links=(str(tmp_path / "no-such-dir"),)),
        ProvisioningRequest(constraints=(str(tmp_path / "no-such.txt"),)),
    )
    for request in cases:
        with pytest.raises(InvalidProvisioningRequest):
            provisioner.provision(request)
    assert not (tmp_path / "envs").exists()


def test_existing_generation_directory_is_not_reused(tmp_path: Path) -> None:
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    generation_dir = provisioner.store.generation_dir("env-one", "gen-one")
    generation_dir.mkdir(parents=True)
    sentinel = generation_dir / "keep.txt"
    sentinel.write_text("active", encoding="utf-8")

    with pytest.raises(ProvisioningError):
        provisioner.provision(
            ProvisioningRequest(environment_id="env-one", generation_id="gen-one")
        )

    assert sentinel.read_text(encoding="utf-8") == "active"


def test_empty_environment_and_manifest_roundtrip(tmp_path: Path) -> None:
    provisioner = EnvironmentProvisioner(tmp_path / "envs")
    staged = provisioner.provision(
        ProvisioningRequest(environment_id="empty-env", generation_id="gen-empty")
    )

    assert staged.inventory == ()
    assert staged.manifest.status == "staged"
    assert staged.manifest.requirements == ()
    assert staged.probe.ok is True
    assert staged.python_version.startswith("3.")
    loaded = load_staged_environment(staged.manifest_path)
    assert loaded.manifest == staged.manifest
    assert loaded.manifest_path == staged.manifest_path
    raw = json.loads(staged.manifest_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert raw["request"]["offline"] is False
    assert raw["interpreter_path"] == str(staged.interpreter_path)

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ProvisioningError):
        load_manifest(bad)
    wrong = dict(raw)
    wrong["schema_version"] = MANIFEST_SCHEMA_VERSION + 1
    other = tmp_path / "wrong.json"
    other.write_text(json.dumps(wrong), encoding="utf-8")
    with pytest.raises(ProvisioningError):
        load_manifest(other)


def test_identifier_helpers() -> None:
    assert validate_environment_id("env-1") == "env-1"
    assert validate_generation_id("gen_1.2") == "gen_1.2"
    assert new_environment_id().startswith("env-")
    assert new_generation_id().startswith("gen-")
    assert canonicalize_distribution_name("My_Pkg.Ext") == "my-pkg-ext"
