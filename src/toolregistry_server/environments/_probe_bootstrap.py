"""Isolated target-interpreter probe for staged environments.

The host runs ``<venv interpreter> -I <absolute path to this file>`` and
feeds one JSON object on stdin::

    {"imports": ["module.to.check", ...]}

Standard library only, no ToolRegistry imports.  The result is written as one
JSON object to stdout.  Any requested import that fails is reported inside the
object and makes the process exit non-zero.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.metadata
import json
import re
import sys

_CANONICAL_NAME = re.compile(r"[-_.]+")
_ERROR_LIMIT = 500


def _canonical_name(name: str) -> str:
    return _CANONICAL_NAME.sub("-", name).lower()


def _probe_import(module_name: str) -> dict[str, object]:
    try:
        # An imported module may print to stdout; keep the probe channel clean.
        with contextlib.redirect_stdout(sys.stderr):
            module = importlib.import_module(module_name)
    except BaseException as exc:  # noqa: BLE001 - reported to the host
        error = f"{type(exc).__name__}: {exc}"
        return {"module": module_name, "ok": False, "error": error[:_ERROR_LIMIT]}
    version = getattr(module, "__version__", None)
    return {
        "module": module_name,
        "ok": True,
        "version": version if isinstance(version, str) else None,
    }


def _inventory() -> list[dict[str, str]]:
    found: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        try:
            metadata = dist.metadata
            name = metadata["Name"] if metadata is not None else None
            version = dist.version
        except Exception:  # noqa: BLE001 - skip unreadable metadata
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(version, str):
            continue
        found.setdefault(_canonical_name(name.strip()), version)
    return [{"name": name, "version": found[name]} for name in sorted(found)]


def _parse_request(raw: str) -> list[str]:
    if not raw.strip():
        return []
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ValueError("probe request must be a JSON object")
    imports = request.get("imports", [])
    if not isinstance(imports, list) or not all(isinstance(i, str) for i in imports):
        raise ValueError("probe request 'imports' must be a list of strings")
    return imports


def _run(raw: str) -> dict[str, object]:
    try:
        imports = _parse_request(raw)
    except Exception as exc:  # noqa: BLE001 - reported to the host
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    results = [_probe_import(name) for name in imports]
    payload: dict[str, object] = {
        "ok": all(bool(item["ok"]) for item in results),
        "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
        "sys_prefix": sys.prefix,
        "sys_base_prefix": sys.base_prefix,
        "executable": sys.executable,
        "imports": results,
    }
    try:
        payload["distributions"] = _inventory()
    except Exception as exc:  # noqa: BLE001 - reported to the host
        payload["ok"] = False
        payload["error"] = f"inventory failed: {type(exc).__name__}: {exc}"
    return payload


def main() -> None:
    result = _run(sys.stdin.read())
    sys.stdout.write(json.dumps(result, allow_nan=False) + "\n")
    sys.stdout.flush()
    if not result.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
